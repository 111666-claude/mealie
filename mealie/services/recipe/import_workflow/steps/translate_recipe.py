import re
from collections import defaultdict
from functools import cache

from mealie.core.root_logger import get_logger
from mealie.lang.locale_config import LOCALE_CONFIG
from mealie.services.household_services.household_glossary_service import HouseholdGlossaryService
from mealie.services.recipe.import_workflow.translation_core import (
    TranslationDraftError,
    execute_translation,
)

from ..base import WorkflowStep
from ..context import WorkflowContext

TRANSLATE_RECIPE_PROMPT = "recipes.translate-recipe"

logger = get_logger()

MATCH_LANGUAGE_TAG = re.compile(r"^([a-z]{2,3})(?:[-_][a-z0-9]+)*$")
""" Matches ISO 639 codes and BCP 47 tags `de`, `de-DE`, `de_DE` and captures the language """

MATCH_LOCALE_NAME = re.compile(r"^(?P<native>.+?)\s*\((?P<english>.+)\)$")
""" Splits a locale name `Deutsch (German)` into its native and English names """


@cache
def _language_names() -> dict[str, str]:
    """
    Maps the language names known from the locale config, e.g. `deutsch` or `german`, to their
    ISO 639 code.

    Single words are included too, so that `English` matches `American English`, but only where
    they point to one language.
    """

    candidates: defaultdict[str, set[str]] = defaultdict(set)
    for key, config in LOCALE_CONFIG.items():
        code = key.split("-")[0].lower()
        name = config.name.lower()
        match = MATCH_LOCALE_NAME.match(name)
        names = [match["native"], match["english"]] if match else [name]

        for value in names:
            candidates[value].add(code)
            for word in value.split():
                candidates[word].add(code)

    return {name: codes.pop() for name, codes in candidates.items() if len(codes) == 1}


def language_code(language: str | None) -> str | None:
    """
    Normalizes a language to its ISO 639 code, so that a locale like `de-DE` and a name like
    `German` compare equal. Returns None if the language isn't recognized.
    """

    value = (language or "").strip().lower()
    if not value:
        return None

    if match := MATCH_LANGUAGE_TAG.match(value):
        return match[1]

    return _language_names().get(value)


class TranslateRecipeStep(WorkflowStep):
    """
    Translates the draft recipe into the language the caller asked for.

    Translating is its own request rather than a clause bolted onto the build prompt, so that
    neither prompt has to hedge about the other and the recipe being translated is already
    structured: the provider is handed discrete, id-bearing fields to translate instead of
    being asked to extract and translate in one pass.

    The household glossary is loaded fresh for every run (so an update is picked up by the next
    translation) and injected into the prompt. The response is validated against the original
    record: stable ids, quantities, units and step references must survive, and glossary terms
    must be used. A response that violates the glossary or drops fields is rejected: the
    original draft is left untouched and a :class:`TranslationDraftError` carrying the report
    and the recoverable original draft is recorded on the context. The step stays optional so
    the workflow can continue (and log the failure) for callers that don't surface it.
    """

    name = "translate-recipe"
    progress_key = "recipe.create-progress.translating-recipe"
    required = False

    def should_run(self, ctx: WorkflowContext) -> bool:
        language = ctx.options.translate_language
        if not (language and ctx.draft_recipe):
            return False

        # nothing to do when the source is already written in the target language. A source whose
        # language is unknown is still translated, since it may well be written in another one
        source_language = ctx.compiled_source.language if ctx.compiled_source else None
        target_code, source_code = language_code(language), language_code(source_language)
        if target_code and source_code:
            return target_code != source_code

        return language.strip().lower() != (source_language or "").strip().lower()

    def _load_glossary(self, ctx: WorkflowContext):
        """
        Loads the owning household's current glossary revision when the caller didn't supply
        one on the context. Failures here must never block a translation that has no glossary.
        """

        try:
            return HouseholdGlossaryService(ctx.repos).get_snapshot()
        except Exception:
            logger.debug("Unable to load the household glossary for translation", exc_info=True)
            return None

    async def run(self, ctx: WorkflowContext) -> None:
        recipe = ctx.draft_recipe
        if not recipe:
            return

        glossary = ctx.glossary
        if glossary is None:
            glossary = self._load_glossary(ctx)
            ctx.glossary = glossary

        outcome = await execute_translation(
            recipe=recipe,
            target_language=ctx.options.translate_language or "",
            glossary=glossary,
            ai=ctx.ai,
            translator=ctx.translator,
        )

        if outcome.status == "translated" and outcome.recipe is not None:
            ctx.translation_report = outcome.report
            ctx.translation_error = None
            ctx.draft_recipe = outcome.recipe
            logger.info(
                "Translated recipe with household glossary v%s (%d terms applied checks, %d issues)",
                glossary.version if glossary else 0,
                len(glossary.terms) if glossary else 0,
                len(outcome.report.issues),
            )
            return

        # The model violated the glossary or dropped/mismatched structured fields. Keep the
        # original draft in ctx.draft_recipe (we never assign the rejected merge) and attach
        # the recoverable error for the caller.
        error = TranslationDraftError(outcome.report, draft=recipe, attempted=outcome.response)
        ctx.translation_report = outcome.report
        ctx.translation_error = error
        logger.error(
            "Translation rejected by validation (glossary v%s): %s",
            glossary.version if glossary else 0,
            "; ".join(issue.message for issue in outcome.report.issues),
        )
        raise error
