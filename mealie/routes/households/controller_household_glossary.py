from functools import cached_property

from fastapi import HTTPException, status
from sqlalchemy.exc import IntegrityError

from mealie.core.exceptions import NoEntryFound
from mealie.routes._base.base_controllers import BaseUserController
from mealie.routes._base.controller import controller
from mealie.routes._base.permissions import Perm, require
from mealie.routes._base.routers import UserAPIRouter
from mealie.schema.household.household_glossary import (
    GlossaryEntryCreate,
    GlossaryEntryOut,
    GlossaryEntryUpdate,
    HouseholdGlossaryOut,
    HouseholdGlossaryUpdate,
)
from mealie.schema.response import ErrorResponse
from mealie.services.household_services.household_glossary_service import HouseholdGlossaryService

router = UserAPIRouter(prefix="/households/glossary", tags=["Households: Glossary"])


@controller(router)
class HouseholdGlossaryController(BaseUserController):
    @cached_property
    def service(self) -> HouseholdGlossaryService:
        # self.repos is scoped to the authenticated user's group and household, so every
        # read and write below stays inside the owning household's tenant boundary.
        return HouseholdGlossaryService(self.repos)

    @router.get("", response_model=HouseholdGlossaryOut)
    def get_glossary(self) -> HouseholdGlossaryOut:
        """Returns the current household terminology glossary and its version."""

        return self.service.get_document()

    @router.put("", response_model=HouseholdGlossaryOut, dependencies=[require(Perm.HOUSEHOLD_MANAGE)])
    def replace_glossary(self, data: HouseholdGlossaryUpdate) -> HouseholdGlossaryOut:
        """
        Replaces the whole glossary document. The version increments, so the next AI
        translation run loads and applies the new revision.
        """

        try:
            return self.service.replace_document(data)
        except IntegrityError as e:
            self.logger.warning(f"Glossary replace hit a uniqueness violation: {e}")
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=ErrorResponse.respond(
                    message="A glossary entry for this source term and language already exists."
                ),
            ) from e

    @router.get("/entries", response_model=list[GlossaryEntryOut])
    def list_entries(self) -> list[GlossaryEntryOut]:
        return self.service.get_document().entries

    @router.post(
        "/entries", response_model=GlossaryEntryOut, status_code=201, dependencies=[require(Perm.HOUSEHOLD_MANAGE)]
    )
    def create_entry(self, data: GlossaryEntryCreate) -> GlossaryEntryOut:
        try:
            return self.service.add_entry(data)
        except IntegrityError as e:
            self.logger.warning(f"Glossary entry create hit a uniqueness violation: {e}")
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=ErrorResponse.respond(
                    message="A glossary entry for this source term and language already exists."
                ),
            ) from e

    @router.put("/entries/{entry_id}", response_model=GlossaryEntryOut, dependencies=[require(Perm.HOUSEHOLD_MANAGE)])
    def update_entry(self, entry_id: str, data: GlossaryEntryUpdate) -> GlossaryEntryOut:
        from uuid import UUID

        try:
            return self.service.update_entry(UUID(entry_id), data)
        except NoEntryFound as e:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=ErrorResponse.respond(message=str(e))
            ) from e
        except IntegrityError as e:
            self.logger.warning(f"Glossary entry update hit a uniqueness violation: {e}")
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=ErrorResponse.respond(
                    message="A glossary entry for this source term and language already exists."
                ),
            ) from e
        except ValueError as e:
            # malformed entry id
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=ErrorResponse.respond(message="Entry not found")
            ) from e

    @router.delete(
        "/entries/{entry_id}", response_model=GlossaryEntryOut, dependencies=[require(Perm.HOUSEHOLD_MANAGE)]
    )
    def delete_entry(self, entry_id: str) -> GlossaryEntryOut:
        from uuid import UUID

        try:
            return self.service.delete_entry(UUID(entry_id))
        except NoEntryFound as e:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=ErrorResponse.respond(message=str(e))
            ) from e
        except ValueError as e:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=ErrorResponse.respond(message="Entry not found")
            ) from e
