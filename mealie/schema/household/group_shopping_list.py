from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from uuid import UUID

from pydantic import UUID4, ConfigDict, field_validator, model_validator
from sqlalchemy.orm import joinedload, selectinload
from sqlalchemy.orm.interfaces import LoaderOption

from mealie.db.models.household import (
    ArchivedShoppingListItem,
    ShoppingList,
    ShoppingListCleanupBatch,
    ShoppingListItem,
    ShoppingListMultiPurposeLabel,
    ShoppingListRecipeReference,
)
from mealie.db.models.users.users import User
from mealie.schema._mealie import MealieModel
from mealie.schema._mealie.mealie_model import MealieOutModel, UpdatedAtField
from mealie.schema._mealie.types import NoneFloat
from mealie.schema.labels.multi_purpose_label import MultiPurposeLabelSummary
from mealie.schema.recipe.recipe import RecipeSummary
from mealie.schema.recipe.recipe_ingredient import (
    IngredientFoodOut,
    IngredientUnitOut,
    RecipeIngredient,
    RecipeIngredientBase,
)
from mealie.schema.response.pagination import PaginationBase


class ShoppingListItemRecipeRefCreate(MealieModel):
    recipe_id: UUID4
    recipe_quantity: float = 0
    """the quantity of this item in a single recipe (scale == 1)"""

    recipe_scale: NoneFloat = 1
    """the number of times this recipe has been added"""

    recipe_note: str | None = None
    """the original note from the recipe"""

    @field_validator("recipe_quantity", mode="before")
    @classmethod
    def default_none_to_zero(cls, v):
        return 0 if v is None else v


class ShoppingListItemRecipeRefUpdate(ShoppingListItemRecipeRefCreate):
    id: UUID4
    shopping_list_item_id: UUID4


class ShoppingListItemRecipeRefOut(ShoppingListItemRecipeRefUpdate, MealieOutModel):
    model_config = ConfigDict(from_attributes=True)


class ShoppingListItemBase(RecipeIngredientBase):
    shopping_list_id: UUID4
    checked: bool = False
    position: int = 0

    quantity: float = 1

    food_id: UUID4 | None = None
    label_id: UUID4 | None = None
    unit_id: UUID4 | None = None

    extras: dict | None = {}

    @field_validator("extras", mode="before")
    def convert_extras_to_dict(cls, v):
        if isinstance(v, dict):
            return v

        return {x.key_name: x.value for x in v} if v else {}


class ShoppingListItemCreate(ShoppingListItemBase):
    id: UUID4 | None = None
    """The unique id of the item to create. If not supplied, one will be generated."""
    recipe_references: list[ShoppingListItemRecipeRefCreate] = []

    @field_validator("id", mode="before")
    def validate_id(cls, v):
        v = v or None
        if not v or isinstance(v, UUID):
            return v

        try:
            return UUID(v)
        except Exception:
            return None


class ShoppingListItemUpdate(ShoppingListItemBase):
    recipe_references: list[ShoppingListItemRecipeRefCreate | ShoppingListItemRecipeRefUpdate] = []


class ShoppingListItemUpdateBulk(ShoppingListItemUpdate):
    """Only used for bulk update operations where the shopping list item id isn't already supplied"""

    id: UUID4


class ShoppingListItemOut(ShoppingListItemBase, MealieOutModel):
    id: UUID4
    group_id: UUID4
    household_id: UUID4

    food: IngredientFoodOut | None = None
    label: MultiPurposeLabelSummary | None = None
    unit: IngredientUnitOut | None = None

    recipe_references: list[ShoppingListItemRecipeRefOut] = []

    created_at: datetime | None = None
    updated_at: datetime | None = UpdatedAtField(None)

    @model_validator(mode="after")
    def populate_missing_label(self):
        # if we're missing a label, but the food has a label, use that as the label
        if (not self.label) and (self.food and self.food.label):
            self.label = self.food.label
            self.label_id = self.label.id

        return self

    model_config = ConfigDict(from_attributes=True)

    @classmethod
    def loader_options(cls) -> list[LoaderOption]:
        return [
            selectinload(ShoppingListItem.extras),
            selectinload(ShoppingListItem.food).options(*IngredientFoodOut.loader_options()),
            joinedload(ShoppingListItem.label),
            joinedload(ShoppingListItem.unit).options(*IngredientUnitOut.loader_options()),
            selectinload(ShoppingListItem.recipe_references),
            joinedload(ShoppingListItem.shopping_list)
            .joinedload(ShoppingList.user)
            .load_only(User.household_id, User.group_id),
        ]


class ShoppingListItemsCollectionOut(MealieOutModel):
    """Container for bulk shopping list item changes"""

    created_items: list[ShoppingListItemOut] = []
    updated_items: list[ShoppingListItemOut] = []
    deleted_items: list[ShoppingListItemOut] = []


class ShoppingListMultiPurposeLabelCreate(MealieModel):
    shopping_list_id: UUID4
    label_id: UUID4
    position: int = 0


class ShoppingListMultiPurposeLabelUpdate(ShoppingListMultiPurposeLabelCreate):
    id: UUID4


class ShoppingListMultiPurposeLabelOut(ShoppingListMultiPurposeLabelUpdate, MealieOutModel):
    label: MultiPurposeLabelSummary
    model_config = ConfigDict(from_attributes=True)

    @classmethod
    def loader_options(cls) -> list[LoaderOption]:
        return [joinedload(ShoppingListMultiPurposeLabel.label)]


class ShoppingListItemPagination(PaginationBase):
    items: list[ShoppingListItemOut]


class ShoppingListCreate(MealieModel):
    name: str | None = None
    extras: dict | None = {}

    created_at: datetime | None = None
    updated_at: datetime | None = UpdatedAtField(None)

    @field_validator("extras", mode="before")
    def convert_extras_to_dict(cls, v):
        if isinstance(v, dict):
            return v

        return {x.key_name: x.value for x in v} if v else {}


class ShoppingListRecipeRefOut(MealieOutModel):
    id: UUID4
    shopping_list_id: UUID4
    recipe_id: UUID4
    recipe_quantity: float
    """the number of times this recipe has been added"""

    recipe: RecipeSummary
    model_config = ConfigDict(from_attributes=True)

    @classmethod
    def loader_options(cls) -> list[LoaderOption]:
        return [
            selectinload(ShoppingListRecipeReference.recipe).options(*RecipeSummary.loader_options()),
        ]


class ShoppingListSave(ShoppingListCreate):
    group_id: UUID4
    user_id: UUID4


class ShoppingListSummary(ShoppingListSave, MealieOutModel):
    id: UUID4
    household_id: UUID4
    recipe_references: list[ShoppingListRecipeRefOut]
    label_settings: list[ShoppingListMultiPurposeLabelOut]
    model_config = ConfigDict(from_attributes=True)

    @classmethod
    def loader_options(cls) -> list[LoaderOption]:
        return [
            selectinload(ShoppingList.extras),
            selectinload(ShoppingList.recipe_references).options(*ShoppingListRecipeRefOut.loader_options()),
            selectinload(ShoppingList.label_settings).joinedload(ShoppingListMultiPurposeLabel.label),
            joinedload(ShoppingList.user).load_only(User.household_id, User.group_id),
        ]


class ShoppingListPagination(PaginationBase):
    items: list[ShoppingListSummary]


class ShoppingListUpdate(ShoppingListSave):
    id: UUID4
    list_items: list[ShoppingListItemOut] = []


class ShoppingListOut(ShoppingListUpdate, MealieOutModel):
    household_id: UUID4
    recipe_references: list[ShoppingListRecipeRefOut] = []
    label_settings: list[ShoppingListMultiPurposeLabelOut] = []
    model_config = ConfigDict(from_attributes=True)

    @field_validator("recipe_references", "label_settings", mode="before")
    def default_none_to_empty_list(cls, v):
        return v or []

    @classmethod
    def loader_options(cls) -> list[LoaderOption]:
        return [
            selectinload(ShoppingList.extras),
            selectinload(ShoppingList.list_items).options(*ShoppingListItemOut.loader_options()),
            selectinload(ShoppingList.recipe_references).options(*ShoppingListRecipeRefOut.loader_options()),
            selectinload(ShoppingList.label_settings).joinedload(ShoppingListMultiPurposeLabel.label),
            joinedload(ShoppingList.user).load_only(User.household_id, User.group_id),
        ]


class ShoppingListAddRecipeParams(MealieModel):
    recipe_increment_quantity: float = 1
    recipe_ingredients: list[RecipeIngredient] | None = None
    """optionally override which ingredients are added from the recipe"""


class ShoppingListAddRecipeParamsBulk(ShoppingListAddRecipeParams):
    recipe_id: UUID4


class ShoppingListRemoveRecipeParams(MealieModel):
    recipe_decrement_quantity: float = 1


class ShoppingListCleanupSource(StrEnum):
    manual = "manual"
    scheduled = "scheduled"


class ShoppingListCleanupBatchStatusOut(StrEnum):
    pending = "pending"
    restored = "restored"
    purged = "purged"


class ArchivedShoppingListItemStatusOut(StrEnum):
    archived = "archived"
    restored = "restored"
    skipped_conflict = "skipped_conflict"


class ArchivedShoppingListItemOut(ShoppingListItemBase, MealieOutModel):
    """A shopping list item held inside a cleanup batch's undo window."""

    id: UUID4
    """the archived row's own id (distinct from the original item id)"""

    original_item_id: UUID4
    """the id the item had when it lived on the shopping list"""

    # nullable: the original list may have been deleted while the batch was inside the undo window
    shopping_list_id: UUID4 | None = None  # type: ignore[assignment]

    group_id: UUID4
    household_id: UUID4
    batch_id: UUID4

    food: IngredientFoodOut | None = None
    label: MultiPurposeLabelSummary | None = None
    unit: IngredientUnitOut | None = None

    recipe_references: list[ShoppingListItemRecipeRefOut] = []
    status: ArchivedShoppingListItemStatusOut

    created_at: datetime | None = None
    updated_at: datetime | None = UpdatedAtField(None)

    model_config = ConfigDict(from_attributes=True)

    @classmethod
    def loader_options(cls) -> list[LoaderOption]:
        return [
            selectinload(ArchivedShoppingListItem.extras),
            selectinload(ArchivedShoppingListItem.food).options(*IngredientFoodOut.loader_options()),
            joinedload(ArchivedShoppingListItem.label),
            joinedload(ArchivedShoppingListItem.unit).options(*IngredientUnitOut.loader_options()),
            selectinload(ArchivedShoppingListItem.recipe_references),
        ]


class ShoppingListCleanupBatchSummary(MealieOutModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID4
    group_id: UUID4
    household_id: UUID4
    shopping_list_id: UUID4 | None
    shopping_list_name: str | None
    source: ShoppingListCleanupSource
    status: ShoppingListCleanupBatchStatusOut
    item_count: int
    expires_at: datetime
    restored_at: datetime | None = None
    purged_at: datetime | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = UpdatedAtField(None)

    @classmethod
    def loader_options(cls) -> list[LoaderOption]:
        # item_count is derived from the relationship, so it has to be loaded for summaries too
        return [selectinload(ShoppingListCleanupBatch.archived_items)]


class ShoppingListCleanupBatchPagination(PaginationBase):
    items: list[ShoppingListCleanupBatchSummary]


class ShoppingListCleanupBatchOut(ShoppingListCleanupBatchSummary):
    archived_items: list[ArchivedShoppingListItemOut]

    model_config = ConfigDict(from_attributes=True)

    @classmethod
    def loader_options(cls) -> list[LoaderOption]:
        return [
            selectinload(ShoppingListCleanupBatch.archived_items).options(
                *ArchivedShoppingListItemOut.loader_options()
            ),
        ]


class ShoppingListCleanupBatchRestoreOut(MealieOutModel):
    """Result of restoring one cleanup batch."""

    batch: ShoppingListCleanupBatchOut
    restored_items: list[ArchivedShoppingListItemOut]
    skipped_items: list[ArchivedShoppingListItemOut]
