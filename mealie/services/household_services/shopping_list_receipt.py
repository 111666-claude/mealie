import hashlib
import json
from typing import cast

from pydantic import UUID4
from rapidfuzz import fuzz

from mealie.db.models.recipe.ingredient import IngredientFoodModel
from mealie.repos.repository_factory import AllRepositories
from mealie.routes._base.permissions import not_found
from mealie.schema.household.group_shopping_list import (
    ShoppingListItemOut,
    ShoppingListItemUpdateBulk,
    ShoppingListOut,
)
from mealie.schema.household.shopping_list_receipt import (
    ShoppingListReceiptConfirm,
    ShoppingListReceiptConfirmOut,
    ShoppingListReceiptLine,
    ShoppingListReceiptLineMatch,
    ShoppingListReceiptMatchCandidate,
    ShoppingListReceiptMatchOut,
    ShoppingListReceiptMatchRequest,
    ShoppingListReceiptUnitConversion,
)
from mealie.schema.recipe.recipe_ingredient import IngredientUnitOut
from mealie.services.parser_services._base import DataMatcher
from mealie.services.parser_services.parser_utils import UnitConverter


class ShoppingListReceiptService:
    """
    Matches recorded receipt OCR/model output against a shopping list and checks off
    confirmed items.

    Matching is read-only and explainable: every candidate carries its source line,
    name similarity, unit conversion and uncertainty codes. Only an explicit confirm
    call changes the list, and each receipt id is applied at most once.
    """

    NAME_MATCH_THRESHOLD = 60
    """Minimum 0-100 name similarity for an item to become a candidate"""

    LOW_CONFIDENCE_SCORE = 80
    """Candidates below this score are flagged as uncertain"""

    PROCESSED_RECEIPTS_EXTRA_KEY = "processed_receipt_ids"
    """Shopping list extra holding the comma-separated receipt ids already applied to the list"""

    ITEM_RECEIPT_EXTRA_KEY = "checked_off_by_receipt_id"
    """Item extra recording which receipt caused the item to be checked off"""

    MAX_PROCESSED_RECEIPTS = 100
    """How many receipt ids are remembered per list for idempotency"""

    def __init__(self, repos: AllRepositories):
        self.repos = repos
        self.shopping_lists = repos.group_shopping_lists
        self.list_items = repos.group_shopping_list_item
        self.data_matcher = DataMatcher(self.repos)

    # =======================================================================
    # Matching (read-only)

    @staticmethod
    def derive_receipt_id(lines: list[ShoppingListReceiptLine]) -> str:
        """A deterministic id for a receipt, so identical receipts or retried requests collapse to one id"""

        canonical = json.dumps([line.model_dump() for line in lines], sort_keys=True, separators=(",", ":"))
        return "sha256-" + hashlib.sha256(canonical.encode()).hexdigest()

    def match_receipt(self, list_id: UUID4, request: ShoppingListReceiptMatchRequest) -> ShoppingListReceiptMatchOut:
        shopping_list = self._get_list_in_scope(list_id)
        receipt_id = request.receipt_id or self.derive_receipt_id(request.lines)

        unchecked_items = [item for item in shopping_list.list_items if not item.checked]

        line_matches: list[ShoppingListReceiptLineMatch] = []
        for line_index, line in enumerate(request.lines):
            candidates = self._match_line(line, unchecked_items)

            uncertainties: list[str] = []
            if not candidates:
                uncertainties.append("no-matching-item")
            if len(candidates) > 1:
                uncertainties.append("multiple-candidates")

            line_matches.append(
                ShoppingListReceiptLineMatch(
                    line_index=line_index,
                    source_line=line,
                    candidates=candidates,
                    uncertainties=uncertainties,
                )
            )

        return ShoppingListReceiptMatchOut(
            shopping_list_id=list_id,
            receipt_id=receipt_id,
            lines=line_matches,
        )

    def _match_line(
        self, line: ShoppingListReceiptLine, items: list[ShoppingListItemOut]
    ) -> list[ShoppingListReceiptMatchCandidate]:
        receipt_name = IngredientFoodModel.normalize(line.food_name or line.raw_text)
        receipt_unit = self.data_matcher.find_unit_match(line.unit_text) if line.unit_text else None

        candidates: list[ShoppingListReceiptMatchCandidate] = []
        for item in items:
            name_score = self._name_score(receipt_name, item)
            if name_score < self.NAME_MATCH_THRESHOLD:
                continue

            unit_status, unit_conversion, uncertainties = self._evaluate_unit(line, receipt_unit, item)
            if name_score < self.LOW_CONFIDENCE_SCORE:
                uncertainties.append("low-name-similarity")

            candidates.append(
                ShoppingListReceiptMatchCandidate(
                    list_item=item,
                    name_score=name_score,
                    unit_status=unit_status,
                    unit_conversion=unit_conversion,
                    uncertainties=uncertainties,
                )
            )

        candidates.sort(key=lambda candidate: candidate.name_score, reverse=True)
        return candidates

    @staticmethod
    def _name_score(receipt_name: str, item: ShoppingListItemOut) -> float:
        """Best 0-100 similarity between the receipt name and the item's food name or note"""

        item_names = []
        if item.food and item.food.name:
            item_names.append(IngredientFoodModel.normalize(item.food.name))
        if item.note:
            item_names.append(IngredientFoodModel.normalize(item.note))

        if not item_names:
            return 0

        return max(float(fuzz.ratio(receipt_name, item_name)) for item_name in item_names)

    def _evaluate_unit(
        self,
        line: ShoppingListReceiptLine,
        receipt_unit: IngredientUnitOut | None,
        item: ShoppingListItemOut,
    ) -> tuple[str, ShoppingListReceiptUnitConversion | None, list[str]]:
        item_unit = item.unit or (self.data_matcher.units_by_id.get(item.unit_id) if item.unit_id else None)

        if item_unit is None:
            if line.unit_text:
                return "item_has_no_unit", None, ["item-has-no-unit"]
            return "no_units", None, []

        if receipt_unit is None:
            if line.unit_text:
                return "unresolved_line_unit", None, ["line-unit-not-resolved"]
            return "missing_line_unit", None, ["line-has-no-unit"]

        if receipt_unit.id == item_unit.id:
            return "same_unit", None, []

        converted_quantity = self._convert_quantity(line.quantity, receipt_unit, item_unit)
        if converted_quantity is None:
            return "incompatible_units", None, ["units-not-convertible"]

        conversion = ShoppingListReceiptUnitConversion(
            from_unit=receipt_unit.name,
            to_unit=item_unit.name,
            from_quantity=line.quantity,
            to_quantity=converted_quantity,
        )
        return "converted", conversion, []

    @staticmethod
    def _convert_quantity(quantity: float, from_unit: IngredientUnitOut, to_unit: IngredientUnitOut) -> float | None:
        """Express `quantity` of `from_unit` in `to_unit` using their standardized unit data"""

        if not (
            from_unit.standard_unit
            and from_unit.standard_quantity
            and to_unit.standard_unit
            and to_unit.standard_quantity
        ):
            return None

        uc = UnitConverter(private_registry=True)
        try:
            from_standard = uc.parse(from_unit.standard_unit, strict=True)
            to_standard = uc.parse(to_unit.standard_unit, strict=True)
            from_standard, to_standard = uc._resolve_ounce(from_standard, to_standard)

            # custom unit definitions let pint convert between the two units natively
            uc.ureg.define(f"_mealie_receipt_from = {from_unit.standard_quantity} * {from_standard}")
            uc.ureg.define(f"_mealie_receipt_to = {to_unit.standard_quantity} * {to_standard}")

            converted, _ = uc.convert(quantity, "_mealie_receipt_from", "_mealie_receipt_to")
        except Exception:
            return None

        return converted

    # =======================================================================
    # Confirmation (writes, idempotent per receipt id)

    def confirm_receipt(self, list_id: UUID4, data: ShoppingListReceiptConfirm) -> ShoppingListReceiptConfirmOut:
        shopping_list = self._get_list_in_scope(list_id)
        items_by_id = {item.id: item for item in shopping_list.list_items}

        # every confirmed item must belong to this list; items from other lists or
        # households are rejected rather than silently ignored
        for match in data.matches:
            if match.list_item_id not in items_by_id:
                raise not_found()

        # dedupe repeated confirmations of the same item, first one wins
        confirmed_items: list[ShoppingListItemOut] = []
        seen_item_ids: set[UUID4] = set()
        for match in data.matches:
            if match.list_item_id in seen_item_ids:
                continue
            seen_item_ids.add(match.list_item_id)
            confirmed_items.append(items_by_id[match.list_item_id])

        processed_receipt_ids = self._get_processed_receipt_ids(shopping_list)
        if data.receipt_id in processed_receipt_ids:
            # this receipt was already applied: report the current state, change nothing
            return ShoppingListReceiptConfirmOut(
                receipt_id=data.receipt_id,
                already_processed=True,
                checked_items=[item for item in confirmed_items if item.checked],
                skipped_items=[item for item in confirmed_items if not item.checked],
            )

        items_to_check: list[ShoppingListItemUpdateBulk] = []
        skipped_items: list[ShoppingListItemOut] = []
        for item in confirmed_items:
            if item.checked:
                skipped_items.append(item)
                continue

            update = item.cast(ShoppingListItemUpdateBulk, checked=True)
            update.extras = {**(item.extras or {}), self.ITEM_RECEIPT_EXTRA_KEY: data.receipt_id}
            items_to_check.append(update)

        checked_items = list(self.list_items.update_many(items_to_check)) if items_to_check else []

        self._record_processed_receipt(shopping_list, data.receipt_id, processed_receipt_ids)

        return ShoppingListReceiptConfirmOut(
            receipt_id=data.receipt_id,
            already_processed=False,
            checked_items=checked_items,
            skipped_items=skipped_items,
        )

    def _get_processed_receipt_ids(self, shopping_list: ShoppingListOut) -> list[str]:
        raw_value = (shopping_list.extras or {}).get(self.PROCESSED_RECEIPTS_EXTRA_KEY, "")
        return [receipt_id for receipt_id in str(raw_value).split(",") if receipt_id]

    def _record_processed_receipt(
        self, shopping_list: ShoppingListOut, receipt_id: str, processed_receipt_ids: list[str]
    ) -> None:
        list_data = shopping_list.model_dump()
        extras = dict(shopping_list.extras or {})
        processed_receipt_ids = (processed_receipt_ids + [receipt_id])[-self.MAX_PROCESSED_RECEIPTS :]
        extras[self.PROCESSED_RECEIPTS_EXTRA_KEY] = ",".join(processed_receipt_ids)
        list_data["extras"] = extras
        self.shopping_lists.update(shopping_list.id, list_data)

    # =======================================================================
    # Helpers

    def _get_list_in_scope(self, list_id: UUID4) -> ShoppingListOut:
        """The list, or 404 when it isn't visible to the caller's household"""

        shopping_list = self.shopping_lists.get_one(list_id)
        if shopping_list is None:
            raise not_found()
        return cast(ShoppingListOut, shopping_list)
