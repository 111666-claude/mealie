"""
Household-glossary-aware recipe translation core.

The translate step and the standalone translation endpoint both run through here so the
contract is identical:

* the source recipe is sent as discrete entries carrying stable ids
  (``RecipeIngredient.reference_id`` / ``RecipeStep.id`` / ``RecipeNote.reference_id``)
  plus the original structured quantity and unit;
* the provider returns the same ids and echoes the structured fields;
* the response is validated against the original record: correlation, field preservation
  and the household glossary are all checked;
* a valid response is merged back onto copies of the original records, so ids, quantities,
  units, foods and step references are never taken from the model;
* an invalid response raises :class:`TranslationDraftError` carrying the report and the
  untouched original draft -- callers surface a recoverable draft error instead of
  replacing the original recipe with a bad translation.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from enum import StrEnum
from types import SimpleNamespace
from typing import Any

from pydantic import BaseModel, Field, ValidationError

from mealie.core.root_logger import get_logger
from mealie.schema.household.household_glossary import GlossarySnapshot, GlossaryTerm
from mealie.schema.openai.recipe import OpenAIRecipe
from mealie.schema.openai.translation import (
    OpenAIRecipeTranslation,
    OpenAITranslatedIngredient,
    OpenAITranslatedInstruction,
    OpenAITranslationItem,
)
from mealie.schema.recipe.recipe import RecipeDraft
from mealie.schema.recipe.recipe_ingredient import RecipeIngredient
from mealie.schema.recipe.recipe_notes import RecipeNote
from mealie.schema.recipe.recipe_step import RecipeStep
from mealie.services.openai.openai import OpenAIDataInjection

logger = get_logger()

TRANSLATE_RECIPE_PROMPT = "recipes.translate-recipe"

# Synthetic id prefix used only when a legacy response (no ids) is adapted; such responses
# are correlated by position instead of by stable id.
POSITIONAL_ID_PREFIX = "__positional_"

_WORD_CHAR = re.compile(r"[\w]", re.UNICODE)


class IssueCode(StrEnum):
    EMPTY_RESPONSE = "empty_response"
    EMPTY_NAME = "empty_name"
    COUNT_MISMATCH = "count_mismatch"
    MISSING_ITEM = "missing_item"
    UNKNOWN_ITEM_ID = "unknown_item_id"
    DUPLICATE_ITEM_ID = "duplicate_item_id"
    EMPTY_TEXT = "empty_text"
    FIELD_DROPPED = "field_dropped"
    QUANTITY_CHANGED = "quantity_changed"
    UNIT_CHANGED = "unit_changed"
    REFERENCE_MISSING = "reference_missing"
    TERMINOLOGY_VIOLATION = "terminology_violation"


class TranslationIssue(BaseModel):
    code: IssueCode
    message: str
    kind: str | None = None
    item_id: str | None = None
    field: str | None = None
    expected: str | None = None
    actual: str | None = None
    term: str | None = None


class TranslationValidationReport(BaseModel):
    ok: bool = False
    target_language: str | None = None
    glossary_version: int = 0
    issues: list[TranslationIssue] = Field(default_factory=list)

    @property
    def codes(self) -> list[str]:
        return [issue.code.value for issue in self.issues]

    def add(self, issue: TranslationIssue) -> None:
        self.issues.append(issue)


class TranslationSourceItem(BaseModel):
    id: str
    title: str | None = None
    text: str
    quantity: float | None = None
    unit: str | None = None
    food: str | None = None
    ingredient_reference_ids: list[str] = Field(default_factory=list)
    note_reference_ids: list[str] = Field(default_factory=list)


class TranslationRecipeSource(BaseModel):
    target_language: str
    glossary_version: int = 0
    name: str = ""
    description: str | None = None
    recipe_yield: str | None = None
    total_time: str | None = None
    prep_time: str | None = None
    perform_time: str | None = None
    ingredients: list[TranslationSourceItem] = Field(default_factory=list)
    instructions: list[TranslationSourceItem] = Field(default_factory=list)
    notes: list[TranslationSourceItem] = Field(default_factory=list)


class TranslationOutcome(BaseModel):
    status: str  # "translated" | "validation_error"
    report: TranslationValidationReport
    source: TranslationRecipeSource
    recipe: RecipeDraft | None = None
    response: OpenAIRecipeTranslation | None = None


class TranslationDraftError(Exception):
    """
    Raised when a translation response fails validation.

    `draft` is the original, untouched recipe record -- the recoverable draft the caller
    can hand back for retry or manual correction. `report` lists every problem found,
    including glossary violations and dropped/mismatched fields. `attempted` is the
    provider's parsed response, when one was available.
    """

    def __init__(
        self,
        report: TranslationValidationReport,
        *,
        draft: RecipeDraft,
        attempted: OpenAIRecipeTranslation | None = None,
        message: str | None = None,
    ) -> None:
        self.report = report
        self.draft = draft
        self.attempted = attempted
        codes = ", ".join(report.codes) or "unknown"
        super().__init__(message or f"Translation failed validation ({codes})")


# ---------------------------------------------------------------------------
# Source construction
# ---------------------------------------------------------------------------


def _nullable_number(value: float | int | None) -> float | None:
    if value is None or value == 0:
        return None
    return float(value)


def ingredient_source_id(ingredient: RecipeIngredient, index: int) -> str:
    return str(ingredient.reference_id) if ingredient.reference_id else f"ingredient-{index + 1}"


def step_source_id(step: RecipeStep, index: int) -> str:
    return str(step.id) if step.id else f"step-{index + 1}"


def note_source_id(note: RecipeNote, index: int) -> str:
    return str(note.reference_id) if note.reference_id else f"note-{index + 1}"


def build_translation_source(
    recipe: RecipeDraft,
    target_language: str,
    glossary: GlossarySnapshot | None = None,
) -> TranslationRecipeSource:
    """Projects the draft into the id-bearing document sent to the provider."""

    return TranslationRecipeSource(
        target_language=target_language,
        glossary_version=glossary.version if glossary else 0,
        name=recipe.name or "",
        description=recipe.description,
        recipe_yield=recipe.recipe_yield,
        total_time=recipe.total_time,
        prep_time=recipe.prep_time,
        perform_time=recipe.perform_time,
        ingredients=[
            TranslationSourceItem(
                id=ingredient_source_id(ing, index),
                title=ing.title,
                text=ing.display or ing.note or "",
                quantity=_nullable_number(ing.quantity),
                unit=ing.unit.name if ing.unit else None,
                food=ing.food.name if ing.food else None,
            )
            for index, ing in enumerate(recipe.recipe_ingredient or [])
            if (ing.display or ing.note or "").strip()
        ],
        instructions=[
            TranslationSourceItem(
                id=step_source_id(step, index),
                title=step.title or None,
                text=step.text or "",
                ingredient_reference_ids=[
                    str(ref.reference_id) for ref in (step.ingredient_references or []) if ref.reference_id
                ],
                note_reference_ids=[str(ref.reference_id) for ref in (step.note_references or []) if ref.reference_id],
            )
            for index, step in enumerate(recipe.recipe_instructions or [])
            if (step.text or "").strip()
        ],
        notes=[
            TranslationSourceItem(
                id=note_source_id(note, index),
                title=note.title or None,
                text=note.text or "",
            )
            for index, note in enumerate(recipe.notes or [])
            if (note.text or "").strip()
        ],
    )


# ---------------------------------------------------------------------------
# Glossary matching and prompt section
# ---------------------------------------------------------------------------


def _base_language_tag(tag: str | None) -> str:
    value = (tag or "").strip().lower().replace("_", "-")
    return value.split("-", 1)[0]


def term_applies_to_language(term_language: str | None, target_language: str | None) -> bool:
    """A term with no language scope applies everywhere; otherwise compare base ISO codes."""

    term_tag = (term_language or "").strip()
    if not term_tag:
        return True

    target_tag = (target_language or "").strip()
    if not target_tag:
        return False

    # The locale helper understands native/English names ("Chinese", "Deutsch (German)").
    try:
        from .steps.translate_recipe import language_code

        term_code = language_code(term_tag)
        target_code = language_code(target_tag)
        if term_code and target_code:
            return term_code == target_code
    except Exception:  # pragma: no cover - defensive; the import is stable in production
        logger.debug("language_code lookup failed for glossary matching", exc_info=True)

    return _base_language_tag(term_tag) == _base_language_tag(target_tag)


def applicable_terms(glossary: GlossarySnapshot | None, target_language: str) -> list[GlossaryTerm]:
    if not glossary:
        return []
    return [term for term in glossary.terms if term_applies_to_language(term.language, target_language)]


def build_glossary_injection(glossary: GlossarySnapshot | None, target_language: str) -> str | None:
    """Builds the data-injection body appended to the translate prompt."""

    terms = applicable_terms(glossary, target_language)
    if not terms:
        return None

    lines = [
        f"The household terminology glossary (revision v{glossary.version if glossary else 0}) "
        f"is authoritative for this translation into {target_language}.",
        "Every source term below must be rendered with the exact prescribed target term wherever "
        "it occurs in the recipe name, ingredients, steps, or notes. Do not use a synonym, "
        "transliteration, or another translation for these terms.",
        "",
        "Glossary entries (source term -> required target term):",
    ]
    for term in terms:
        scope = f" [{term.language}]" if term.language else ""
        line = f'- "{term.source_term}" -> "{term.target_term}"{scope}'
        if term.note:
            line += f" — {term.note}"
        lines.append(line)

    lines.extend(
        [
            "",
            "Keep every id, number, quantity and unit exactly as sent; the glossary changes word "
            "choice only, never measurements or structure.",
        ]
    )
    return "\n".join(lines)


def build_translation_prompt(ai: Any, glossary: GlossarySnapshot | None, target_language: str) -> str:
    """Loads the (possibly group-customized) translate prompt and appends the glossary."""

    injection = build_glossary_injection(glossary, target_language)
    injections = (
        [
            OpenAIDataInjection(
                description=f"Household terminology glossary (version {glossary.version if glossary else 0})",
                value=injection,
            )
        ]
        if injection
        else None
    )
    return ai.get_prompt(TRANSLATE_RECIPE_PROMPT, data_injections=injections)


def build_translation_message(source: TranslationRecipeSource, target_language: str) -> str:
    return "\n\n".join(
        [
            f"Translate the recipe below into {target_language}.",
            "Each entry has a stable 'id' and structured 'quantity'/'unit' where available. "
            "Return the same ids and echo the structured values unchanged.",
            source.model_dump_json(exclude_none=True),
        ]
    )


# ---------------------------------------------------------------------------
# Response adaptation (new id-bearing schema; legacy OpenAIRecipe accepted)
# ---------------------------------------------------------------------------


def _adapt_legacy_item(item: Any, kind: str, index: int) -> dict[str, Any]:
    data = item.model_dump() if isinstance(item, BaseModel) else dict(item or {})
    return {
        "id": data.get("id") or f"{POSITIONAL_ID_PREFIX}{kind}-{index + 1}",
        "title": data.get("title"),
        "text": data.get("text") or "",
        "quantity": data.get("quantity"),
        "unit": data.get("unit"),
        "food": data.get("food"),
        "ingredient_reference_ids": data.get("ingredient_reference_ids") or [],
        "note_reference_ids": data.get("note_reference_ids") or [],
    }


def adapt_translation_response(raw: Any) -> OpenAIRecipeTranslation | None:
    """
    Normalizes whatever the provider/mock returned into the id-bearing translation schema.

    Production calls always use ``response_schema=OpenAIRecipeTranslation``. The adapters
    keep recorded responses and older callers built on :class:`OpenAIRecipe` working;
    legacy entries receive positional ids and are correlated by order.
    """

    if raw is None:
        return None

    if isinstance(raw, OpenAIRecipeTranslation):
        return raw

    if isinstance(raw, OpenAIRecipe):
        return OpenAIRecipeTranslation(
            name=raw.name or "",
            description=raw.description,
            recipe_yield=raw.recipe_yield,
            total_time=raw.total_time,
            prep_time=raw.prep_time,
            perform_time=raw.perform_time,
            ingredients=[
                OpenAITranslatedIngredient(**_adapt_legacy_item(item, "ingredient", i))
                for i, item in enumerate(raw.ingredients or [])
            ],
            instructions=[
                OpenAITranslatedInstruction(**_adapt_legacy_item(item, "step", i))
                for i, item in enumerate(raw.instructions or [])
            ],
            notes=[
                OpenAITranslationItem(**_adapt_legacy_item(item, "note", i)) for i, item in enumerate(raw.notes or [])
            ],
        )

    if isinstance(raw, dict):
        try:
            return OpenAIRecipeTranslation.model_validate(raw)
        except ValidationError:
            pass
        # Legacy JSON shape (the original translate schema): list entries only have title/text.
        return OpenAIRecipeTranslation(
            name=raw.get("name") or "",
            description=raw.get("description"),
            recipe_yield=raw.get("recipe_yield"),
            total_time=raw.get("total_time"),
            prep_time=raw.get("prep_time"),
            perform_time=raw.get("perform_time"),
            ingredients=[
                OpenAITranslatedIngredient(**_adapt_legacy_item(item, "ingredient", i))
                for i, item in enumerate(raw.get("ingredients") or [])
            ],
            instructions=[
                OpenAITranslatedInstruction(**_adapt_legacy_item(item, "step", i))
                for i, item in enumerate(raw.get("instructions") or [])
            ],
            notes=[
                OpenAITranslationItem(**_adapt_legacy_item(item, "note", i))
                for i, item in enumerate(raw.get("notes") or [])
            ],
        )

    if isinstance(raw, BaseModel):
        return adapt_translation_response(raw.model_dump())

    return None


def response_uses_positional_ids(response: OpenAIRecipeTranslation) -> bool:
    return any(
        item.id.startswith(POSITIONAL_ID_PREFIX)
        for item in [*response.ingredients, *response.instructions, *response.notes]
    )


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def _normalize_text(value: str | None) -> str:
    return re.sub(r"\s+", " ", (value or "").lower()).strip()


def _contains_term(haystack: str | None, term: str) -> bool:
    """Case-insensitive term presence; word boundaries for script terms, substring for CJK."""

    text = _normalize_text(haystack)
    needle = _normalize_text(term)
    if not needle:
        return False
    if _WORD_CHAR.search(needle) and all(ord(ch) < 0x3000 for ch in needle if ch.isalnum()):
        pattern = r"(?<![\w])" + re.escape(needle) + r"(?![\w])"
        return re.search(pattern, text) is not None
    return needle in text


def _number_equal(expected: float | None, actual: float | None) -> bool:
    if expected is None and actual is None:
        return True
    if expected is None or actual is None:
        return False
    return abs(float(expected) - float(actual)) <= 1e-6 * max(1.0, abs(float(expected)))


def _index_by_id(items: Sequence[Any]) -> tuple[dict[str, Any], list[str]]:
    by_id: dict[str, Any] = {}
    duplicates: list[str] = []
    for item in items:
        if item.id in by_id:
            duplicates.append(item.id)
        else:
            by_id[item.id] = item
    return by_id, duplicates


def _validate_list(
    report: TranslationValidationReport,
    *,
    kind: str,
    source_items: list[TranslationSourceItem],
    response_items: list[Any],
    positional: bool,
) -> None:
    if len(source_items) != len(response_items):
        report.add(
            TranslationIssue(
                code=IssueCode.COUNT_MISMATCH,
                message=f"{kind} count changed: source has {len(source_items)}, response has {len(response_items)}",
                kind=kind,
                expected=str(len(source_items)),
                actual=str(len(response_items)),
            )
        )

    response_by_id, duplicates = _index_by_id(response_items)
    for dup_id in duplicates:
        report.add(
            TranslationIssue(
                code=IssueCode.DUPLICATE_ITEM_ID,
                message=f"Duplicate {kind} id '{dup_id}' in the translation response",
                kind=kind,
                item_id=dup_id,
            )
        )

    source_ids = {item.id for item in source_items}
    for resp_id in response_by_id:
        if not positional and resp_id not in source_ids and not resp_id.startswith(POSITIONAL_ID_PREFIX):
            report.add(
                TranslationIssue(
                    code=IssueCode.UNKNOWN_ITEM_ID,
                    message=f"Translation returned {kind} id '{resp_id}' that does not exist in the source recipe",
                    kind=kind,
                    item_id=resp_id,
                )
            )

    for index, source in enumerate(source_items):
        if positional:
            translated = response_items[index] if index < len(response_items) else None
        else:
            translated = response_by_id.get(source.id)

        if translated is None:
            report.add(
                TranslationIssue(
                    code=IssueCode.MISSING_ITEM,
                    message=f"Translation is missing {kind} '{source.id}'",
                    kind=kind,
                    item_id=source.id,
                )
            )
            continue

        if not (translated.text or "").strip():
            report.add(
                TranslationIssue(
                    code=IssueCode.EMPTY_TEXT,
                    message=f"Translated {kind} '{source.id}' has empty text",
                    kind=kind,
                    item_id=source.id,
                    field="text",
                )
            )

        if kind == "ingredient":
            assert isinstance(translated, OpenAITranslatedIngredient)
            if source.quantity is not None:
                if translated.quantity is None:
                    report.add(
                        TranslationIssue(
                            code=IssueCode.FIELD_DROPPED,
                            message=f"Ingredient '{source.id}' dropped its quantity {source.quantity}",
                            kind=kind,
                            item_id=source.id,
                            field="quantity",
                            expected=str(source.quantity),
                        )
                    )
                elif not _number_equal(source.quantity, translated.quantity):
                    report.add(
                        TranslationIssue(
                            code=IssueCode.QUANTITY_CHANGED,
                            message=(
                                f"Ingredient '{source.id}' quantity changed from {source.quantity} "
                                f"to {translated.quantity}; measurements must be preserved"
                            ),
                            kind=kind,
                            item_id=source.id,
                            field="quantity",
                            expected=str(source.quantity),
                            actual=str(translated.quantity),
                        )
                    )

            if source.unit is not None:
                if not (translated.unit or "").strip():
                    report.add(
                        TranslationIssue(
                            code=IssueCode.FIELD_DROPPED,
                            message=f"Ingredient '{source.id}' dropped its unit '{source.unit}'",
                            kind=kind,
                            item_id=source.id,
                            field="unit",
                            expected=source.unit,
                        )
                    )
                elif _normalize_text(translated.unit) != _normalize_text(source.unit):
                    report.add(
                        TranslationIssue(
                            code=IssueCode.UNIT_CHANGED,
                            message=(
                                f"Ingredient '{source.id}' unit changed from '{source.unit}' to "
                                f"'{translated.unit}'; unit conversion is not allowed"
                            ),
                            kind=kind,
                            item_id=source.id,
                            field="unit",
                            expected=source.unit,
                            actual=translated.unit,
                        )
                    )

        if kind == "instruction":
            assert isinstance(translated, OpenAITranslatedInstruction)
            for ref_id in source.ingredient_reference_ids:
                if ref_id not in [str(ref) for ref in translated.ingredient_reference_ids]:
                    report.add(
                        TranslationIssue(
                            code=IssueCode.REFERENCE_MISSING,
                            message=f"Step '{source.id}' dropped its ingredient reference '{ref_id}'",
                            kind=kind,
                            item_id=source.id,
                            field="ingredient_reference_ids",
                            expected=ref_id,
                        )
                    )
            for ref_id in source.note_reference_ids:
                if ref_id not in [str(ref) for ref in translated.note_reference_ids]:
                    report.add(
                        TranslationIssue(
                            code=IssueCode.REFERENCE_MISSING,
                            message=f"Step '{source.id}' dropped its note reference '{ref_id}'",
                            kind=kind,
                            item_id=source.id,
                            field="note_reference_ids",
                            expected=ref_id,
                        )
                    )


def _validate_terminology(
    report: TranslationValidationReport,
    source: TranslationRecipeSource,
    response: OpenAIRecipeTranslation,
    terms: list[GlossaryTerm],
) -> None:
    if not terms:
        return

    source_lists: list[tuple[str, list[TranslationSourceItem], list[Any]]] = [
        ("ingredient", source.ingredients, response.ingredients),
        ("instruction", source.instructions, response.instructions),
        ("note", source.notes, response.notes),
    ]
    positional = response_uses_positional_ids(response)

    for term in terms:
        for kind, source_items, response_items in source_lists:
            by_id, _ = _index_by_id(response_items)
            for index, source_item in enumerate(source_items):
                if not _contains_term(source_item.text, term.source_term):
                    continue

                translated = (
                    response_items[index] if positional and index < len(response_items) else by_id.get(source_item.id)
                )
                translated_text = getattr(translated, "text", None)
                if translated is None or not _contains_term(translated_text, term.target_term):
                    report.add(
                        TranslationIssue(
                            code=IssueCode.TERMINOLOGY_VIOLATION,
                            message=(
                                f"Glossary term '{term.source_term}' must translate to '{term.target_term}', "
                                f"but {kind} '{source_item.id}' says '{(translated_text or '').strip()[:120]}'"
                            ),
                            kind=kind,
                            item_id=source_item.id,
                            term=f"{term.source_term} -> {term.target_term}",
                            expected=term.target_term,
                            actual=(translated_text or "").strip()[:255] or None,
                        )
                    )

    for term in terms:
        if _contains_term(source.name, term.source_term) and not _contains_term(response.name, term.target_term):
            report.add(
                TranslationIssue(
                    code=IssueCode.TERMINOLOGY_VIOLATION,
                    message=(
                        f"Glossary term '{term.source_term}' must translate to '{term.target_term}' "
                        f"in the recipe name, but the translated name is '{response.name}'"
                    ),
                    kind="recipe",
                    item_id="name",
                    field="name",
                    term=f"{term.source_term} -> {term.target_term}",
                    expected=term.target_term,
                    actual=response.name,
                )
            )


def validate_translation(
    source: TranslationRecipeSource,
    response: OpenAIRecipeTranslation | None,
    glossary: GlossarySnapshot | None = None,
) -> TranslationValidationReport:
    """Checks a provider response against the original record and the household glossary."""

    report = TranslationValidationReport(
        target_language=source.target_language,
        glossary_version=source.glossary_version,
    )

    if response is None or not (response.name or response.ingredients or response.instructions or response.notes):
        report.add(
            TranslationIssue(
                code=IssueCode.EMPTY_RESPONSE,
                message="The translation response was empty",
            )
        )
        report.ok = False
        return report

    if not (response.name or "").strip():
        report.add(
            TranslationIssue(
                code=IssueCode.EMPTY_NAME, message="The translated recipe name is empty", kind="recipe", item_id="name"
            )
        )

    positional = response_uses_positional_ids(response)
    _validate_list(
        report,
        kind="ingredient",
        source_items=source.ingredients,
        response_items=response.ingredients,
        positional=positional,
    )
    _validate_list(
        report,
        kind="instruction",
        source_items=source.instructions,
        response_items=response.instructions,
        positional=positional,
    )
    _validate_list(report, kind="note", source_items=source.notes, response_items=response.notes, positional=positional)

    terms = applicable_terms(glossary, source.target_language)
    _validate_terminology(report, source, response, terms)

    report.ok = not report.issues
    return report


# ---------------------------------------------------------------------------
# Merge back onto the original records
# ---------------------------------------------------------------------------


def _response_map(items: Sequence[Any]) -> dict[str, Any]:
    return {item.id: item for item in items}


def merge_translation(
    recipe: RecipeDraft,
    source: TranslationRecipeSource,
    response: OpenAIRecipeTranslation,
    translator: Any | None = None,
) -> RecipeDraft:
    """
    Returns a copy of `recipe` with only the translated wording replaced.

    Identity and structure are copied from the original records: ingredient
    ``reference_id``, ``quantity``, ``unit``, ``food`` and substitutions; step ``id``,
    duration and ingredient/note references; note ``reference_id``. The model's echoed
    structured values are never written back.
    """

    from .recipe_conversion import resolve_name_and_slug

    ingredient_responses = _response_map(response.ingredients)
    step_responses = _response_map(response.instructions)
    note_responses = _response_map(response.notes)
    positional = response_uses_positional_ids(response)

    new_ingredients: list[RecipeIngredient] = []
    for index, original in enumerate(recipe.recipe_ingredient or []):
        source_id = ingredient_source_id(original, index)
        translated = (
            response.ingredients[index]
            if positional and index < len(response.ingredients)
            else ingredient_responses.get(source_id)
        )
        if translated is None:
            # Validation guarantees a match; keep the original line rather than dropping it.
            new_ingredients.append(original.model_copy())
            continue

        updates: dict[str, Any] = {"note": translated.text, "display": translated.text}
        if translated.title is not None:
            updates["title"] = translated.title
        new_ingredients.append(original.model_copy(update=updates))

    new_steps: list[RecipeStep] = []
    for index, original in enumerate(recipe.recipe_instructions or []):
        source_id = step_source_id(original, index)
        translated = (
            response.instructions[index]
            if positional and index < len(response.instructions)
            else step_responses.get(source_id)
        )
        if translated is None:
            new_steps.append(original.model_copy())
            continue

        updates = {"text": translated.text}
        if translated.title is not None:
            updates["title"] = translated.title
        new_steps.append(original.model_copy(update=updates))

    new_notes: list[RecipeNote] = []
    for index, original in enumerate(recipe.notes or []):
        source_id = note_source_id(original, index)
        translated = (
            response.notes[index] if positional and index < len(response.notes) else note_responses.get(source_id)
        )
        if translated is None:
            new_notes.append(original.model_copy())
            continue

        updates = {"text": translated.text}
        if translated.title is not None:
            updates["title"] = translated.title
        new_notes.append(original.model_copy(update=updates))

    name_source = response.name or recipe.name or ""
    name_ctx = SimpleNamespace(translator=translator or _fallback_translator())
    name, slug = resolve_name_and_slug(name_ctx, name_source)  # type: ignore[arg-type]

    return recipe.model_copy(
        update={
            "name": name,
            "slug": slug,
            "description": response.description if response.description is not None else recipe.description,
            "recipe_yield": response.recipe_yield if response.recipe_yield is not None else recipe.recipe_yield,
            # Structured seconds/servings never round-trip; model_copy keeps the original values.
            # Textual time wording follows the translation when the provider gave it.
            "total_time": response.total_time if response.total_time is not None else recipe.total_time,
            "prep_time": response.prep_time if response.prep_time is not None else recipe.prep_time,
            "perform_time": response.perform_time if response.perform_time is not None else recipe.perform_time,
            "recipe_ingredient": new_ingredients,
            "recipe_instructions": new_steps,
            "notes": new_notes,
        }
    )


def _fallback_translator() -> Any:
    from mealie.lang import get_locale_provider

    return get_locale_provider("en-US")


# ---------------------------------------------------------------------------
# End-to-end execution used by the workflow step and the translation API
# ---------------------------------------------------------------------------


async def execute_translation(
    *,
    recipe: RecipeDraft,
    target_language: str,
    glossary: GlossarySnapshot | None,
    ai: Any,
    translator: Any | None = None,
) -> TranslationOutcome:
    """
    Runs one translation request through validation and (when valid) merging.

    Never raises for a bad model response: a validation failure comes back as a
    ``TranslationOutcome`` with ``status="validation_error"`` and the report. Transport or
    provider errors propagate to the caller, matching the workflow's optional-step policy.
    """

    source = build_translation_source(recipe, target_language, glossary)
    prompt = build_translation_prompt(ai, glossary, target_language)
    message = build_translation_message(source, target_language)

    raw = await ai.get_response(
        prompt,
        message,
        response_schema=OpenAIRecipeTranslation,
    )
    response = adapt_translation_response(raw)
    report = validate_translation(source, response, glossary)

    if not report.ok or response is None:
        return TranslationOutcome(status="validation_error", report=report, source=source, response=response)

    translated = merge_translation(recipe, source, response, translator=translator)

    # Nutrition and structured times never made the round trip; model_copy preserved the
    # seconds fields, but nutrition is a nested model already untouched by the merge.
    return TranslationOutcome(status="translated", report=report, source=source, recipe=translated, response=response)
