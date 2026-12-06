from pydantic import Field

from ._base import OpenAIBase


class OpenAITranslationItem(OpenAIBase):
    """
    One translated entry correlated to the source by `id`.

    The id is the server-assigned stable reference of the source ingredient or step
    (`RecipeIngredient.reference_id` / `RecipeStep.id`, or a positional fallback). The
    provider must copy it verbatim so the server can merge translations back onto the
    original records without trusting ordering alone.
    """

    id: str = Field(
        ...,
        description=(
            "The exact 'id' value from the input JSON for this entry. Copy it verbatim, never invent or renumber it."
        ),
    )
    title: str | None = Field(
        None,
        description="Translated section title. Only set on the first entry of each section; leave null on the rest.",
    )
    text: str = Field(
        ...,
        description=(
            "The translated text for this entry. Translate only the words; keep every number and measurement as given."
        ),
    )


class OpenAITranslatedIngredient(OpenAITranslationItem):
    quantity: float | None = Field(
        None,
        description=(
            "The original ingredient quantity echoed unchanged (e.g. 500 for '500 g'). Never convert or recalculate it."
        ),
    )
    unit: str | None = Field(
        None,
        description=(
            "The original unit word or abbreviation echoed unchanged (e.g. 'g', 'cup', 'EL'). Never convert units."
        ),
    )
    food: str | None = Field(
        None,
        description=(
            "The original ingredient/food name as sent, for reference. The translated wording belongs in 'text'."
        ),
    )


class OpenAITranslatedInstruction(OpenAITranslationItem):
    ingredient_reference_ids: list[str] = Field(
        default_factory=list,
        description="The ids of the ingredients this step references, copied from the input unchanged.",
    )
    note_reference_ids: list[str] = Field(
        default_factory=list,
        description="The ids of the notes this step references, copied from the input unchanged.",
    )


class OpenAIRecipeTranslation(OpenAIBase):
    """
    The structured translation response.

    Mirrors the source document field by field, and every list entry carries the source
    id it translates. The server treats the original recipe's ids, quantities, units and
    references as authoritative and uses this response only for the translated wording,
    after validating the correlation and the household glossary.
    """

    name: str = Field(..., description="The translated recipe name.")
    description: str | None = Field(None, description="The translated recipe description.")
    recipe_yield: str | None = Field(None, description="The translated yield wording, numbers unchanged.")

    total_time: str | None = Field(
        None, description="Total time as an ISO 8601 duration or plain translated text; numbers unchanged."
    )
    prep_time: str | None = Field(None, description="Prep time wording translated, numbers unchanged.")
    perform_time: str | None = Field(None, description="Cook/perform time wording translated, numbers unchanged.")

    ingredients: list[OpenAITranslatedIngredient] = Field(
        default_factory=list,
        description="One entry per source ingredient, same ids and order.",
    )
    instructions: list[OpenAITranslatedInstruction] = Field(
        default_factory=list,
        description="One entry per source instruction step, same ids, order, and reference ids.",
    )
    notes: list[OpenAITranslationItem] = Field(
        default_factory=list,
        description="One entry per source note, same ids and order.",
    )
