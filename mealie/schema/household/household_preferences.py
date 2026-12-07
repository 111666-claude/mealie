from datetime import time

from pydantic import UUID4, ConfigDict, Field
from sqlalchemy.orm import joinedload
from sqlalchemy.orm.interfaces import LoaderOption

from mealie.db.models.household.household import Household
from mealie.db.models.household.preferences import DEFAULT_DIGEST_SEND_TIME, HouseholdPreferencesModel
from mealie.schema._mealie import MealieModel
from mealie.schema._mealie.mealie_model import MealieOutModel


class HouseholdPreferencesUpdate(MealieModel):
    private_household: bool = True
    show_announcements: bool = True

    lock_recipe_edits_from_other_households: bool = True
    first_day_of_week: int = 0

    # Daily digest configuration. The send time is a wall-clock time interpreted in each
    # recipient's own timezone; the digest covers the recipient's previous local day.
    daily_digest_enabled: bool = False
    daily_digest_time: time = Field(default=DEFAULT_DIGEST_SEND_TIME)

    # Recipe Defaults
    recipe_public: bool = True
    recipe_show_nutrition: bool = False
    recipe_show_assets: bool = False
    recipe_landscape_view: bool = False
    recipe_disable_comments: bool = False


class HouseholdPreferencesCreate(HouseholdPreferencesUpdate): ...


class HouseholdPreferencesSave(HouseholdPreferencesUpdate):
    household_id: UUID4


class HouseholdPreferencesOut(HouseholdPreferencesCreate, MealieOutModel):
    id: UUID4
    model_config = ConfigDict(from_attributes=True)

    @classmethod
    def loader_options(cls) -> list[LoaderOption]:
        return [
            joinedload(HouseholdPreferencesModel.household).load_only(Household.group_id),
        ]
