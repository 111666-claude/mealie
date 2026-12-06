from typing import Literal

from pydantic import Field

from mealie.schema._mealie import MealieModel
from mealie.schema.recipe.recipe import RecipeDraft

TranslationStatus = Literal["translated", "validation_error"]


class RecipeTranslateRequest(MealieModel):
    """A recipe record (typically a saved recipe or the import draft) to translate."""

    recipe: RecipeDraft
    target_language: str = Field(
        ..., min_length=1, description="Target language name or ISO/BCP-47 tag, e.g. 'Chinese' or 'zh-CN'."
    )


class TranslationIssueOut(MealieModel):
    code: str
    message: str
    kind: str | None = None
    item_id: str | None = None
    field: str | None = None
    expected: str | None = None
    actual: str | None = None
    term: str | None = None


class RecipeTranslationResult(MealieModel):
    """
    The outcome of translating one recipe record.

    On success `status="translated"` and `recipe` is the translated draft with the original
    ids, quantities, units and step references preserved. On a validation failure
    `status="validation_error"`, `recipe` is the untouched original record (the recoverable
    draft) and `issues` lists the terminology violations and dropped/mismatched fields.
    The endpoint never persists either draft, so the stored recipe is never overwritten.
    """

    status: TranslationStatus
    target_language: str
    glossary_version: int = 0
    recipe: RecipeDraft | None = None
    issues: list[TranslationIssueOut] = Field(default_factory=list)
