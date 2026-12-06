from __future__ import annotations

from typing import Literal

from pydantic import UUID4, Field

from mealie.schema._mealie import MealieModel
from mealie.schema._mealie.mealie_model import MealieOutModel
from mealie.schema.household.group_shopping_list import ShoppingListItemOut


class ShoppingListReceiptLine(MealieModel):
    """One recorded OCR/model line from a receipt photo"""

    raw_text: str
    """The source line exactly as recognized, shown back to the user for verification"""

    food_name: str | None = None
    """The food name the model extracted; falls back to `raw_text` when omitted"""

    quantity: float = 1
    unit_text: str | None = None
    """The unit the model extracted, as free text (e.g. "kg", "L")"""


class ShoppingListReceiptMatchRequest(MealieModel):
    lines: list[ShoppingListReceiptLine]
    receipt_id: str | None = None
    """
    A stable id for the receipt, used to make confirmation idempotent.
    When omitted, the server derives one from the line contents, so two identical
    receipts (or a retried request) always produce the same id.
    """


class ShoppingListReceiptUnitConversion(MealieOutModel):
    from_unit: str
    to_unit: str
    from_quantity: float
    to_quantity: float
    """`from_quantity` of `from_unit` expressed in the list item's `to_unit`"""


class ShoppingListReceiptMatchCandidate(MealieOutModel):
    list_item: ShoppingListItemOut
    name_score: float
    """0-100 similarity between the receipt line's food name and the list item"""

    unit_status: Literal[
        "same_unit",
        "converted",
        "no_units",
        "missing_line_unit",
        "unresolved_line_unit",
        "item_has_no_unit",
        "incompatible_units",
    ]
    unit_conversion: ShoppingListReceiptUnitConversion | None = None
    uncertainties: list[str] = []
    """Machine-readable codes explaining why this candidate may be wrong"""


class ShoppingListReceiptLineMatch(MealieOutModel):
    line_index: int
    source_line: ShoppingListReceiptLine
    candidates: list[ShoppingListReceiptMatchCandidate] = []
    uncertainties: list[str] = []


class ShoppingListReceiptMatchOut(MealieOutModel):
    """
    Explainable candidate matches between a receipt and a shopping list.

    This is a read-only preview: nothing on the list changes until the user
    confirms a selection through the confirm endpoint.
    """

    shopping_list_id: UUID4
    receipt_id: str
    lines: list[ShoppingListReceiptLineMatch]


class ShoppingListReceiptConfirmItem(MealieModel):
    line_index: int
    """Which receipt line this decision belongs to (echoed from the match response)"""

    list_item_id: UUID4
    """The list item the user confirmed for that line"""


class ShoppingListReceiptConfirm(MealieModel):
    receipt_id: str = Field(min_length=1)
    """The receipt id from the match response; a receipt is only ever applied once"""

    matches: list[ShoppingListReceiptConfirmItem]


class ShoppingListReceiptConfirmOut(MealieOutModel):
    receipt_id: str
    already_processed: bool
    """True when this receipt was confirmed before; in that case nothing was changed"""

    checked_items: list[ShoppingListItemOut] = []
    skipped_items: list[ShoppingListItemOut] = []
    """Confirmed items that were already checked and therefore left untouched"""
