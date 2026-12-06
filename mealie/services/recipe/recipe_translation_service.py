from mealie.schema.recipe.recipe import RecipeDraft
from mealie.schema.recipe.recipe_translation import (
    RecipeTranslationResult,
    TranslationIssueOut,
)
from mealie.services.household_services.household_glossary_service import HouseholdGlossaryService
from mealie.services.openai import OpenAINotEnabledException, OpenAIService
from mealie.services.recipe.import_workflow.translation_core import execute_translation
from mealie.services.recipe.recipe_service import RecipeService


class RecipeTranslationService(RecipeService):
    """
    Translates a recipe draft/record through the same validated, glossary-aware core the
    import workflow's TranslateRecipeStep uses.

    Unlike the import flow this returns the result envelope directly instead of raising on
    validation failure: a rejected translation comes back with ``status="validation_error"``
    and the untouched original recipe as the recoverable draft. Nothing here persists a
    recipe, so the stored original can never be overwritten by a bad model response.
    """

    async def translate_draft(self, recipe: RecipeDraft, target_language: str) -> RecipeTranslationResult:
        glossary = HouseholdGlossaryService(self.repos).get_snapshot()

        ai_service = OpenAIService(self.repos)
        if not (ai_service.provider_settings and ai_service.provider_settings.ai_enabled):
            raise OpenAINotEnabledException(self.t("recipe.import-errors.ai-not-enabled"))

        outcome = await execute_translation(
            recipe=recipe,
            target_language=target_language,
            glossary=glossary,
            ai=ai_service,
            translator=self.translator,
        )

        if outcome.status == "translated" and outcome.recipe is not None:
            return RecipeTranslationResult(
                status="translated",
                target_language=target_language,
                glossary_version=outcome.report.glossary_version,
                recipe=outcome.recipe,
                issues=[],
            )

        return RecipeTranslationResult(
            status="validation_error",
            target_language=target_language,
            glossary_version=outcome.report.glossary_version,
            # The original record is the recoverable draft: it carries every id, quantity,
            # unit and reference the model was asked to preserve.
            recipe=recipe,
            issues=[TranslationIssueOut(**issue.model_dump()) for issue in outcome.report.issues],
        )
