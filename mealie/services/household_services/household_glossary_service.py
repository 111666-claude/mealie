from uuid import UUID, uuid4

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from mealie.core.exceptions import NoEntryFound
from mealie.db.models.household.glossary import HouseholdGlossary, HouseholdGlossaryEntry
from mealie.repos.repository_factory import AllRepositories
from mealie.schema.household.household_glossary import (
    GlossaryEntryCreate,
    GlossaryEntryOut,
    GlossarySnapshot,
    GlossaryTerm,
    HouseholdGlossaryOut,
    HouseholdGlossaryUpdate,
)
from mealie.services._base_service import BaseService


class HouseholdGlossaryService(BaseService):
    """
    Owns the household terminology glossary: the document editors and the read-only
    snapshot the AI translation flow consumes.

    Every write bumps the glossary's monotonic `version`, so a translation run can see
    which revision it applied and the next run after an edit always loads the new one.
    The service is constructed from a repository factory already scoped to the caller's
    group and household; direct queries repeat the scope filters so an entry id belonging
    to another household is invisible and raises NoEntryFound.
    """

    def __init__(self, repos: AllRepositories, *, group_id: UUID | None = None, household_id: UUID | None = None):
        super().__init__()
        self.repos = repos
        self.group_id = group_id or self._coerce_id(repos.group_id)
        self.household_id = household_id or self._coerce_id(repos.household_id)

    @staticmethod
    def _coerce_id(value: object) -> UUID | None:
        return value if isinstance(value, UUID) else None

    # ------------------------------------------------------------------ reads

    def get_document(self) -> HouseholdGlossaryOut:
        """Returns the household's glossary, or an unsaved empty document when none exists."""

        if self.household_id is None:
            return self._empty_document(uuid4(), version=0)

        document = self.repos.household_glossary.get_one(self.household_id, key="household_id")
        if document is not None:
            return document

        return self._empty_document(uuid4(), version=0)

    def get_snapshot(self) -> GlossarySnapshot:
        """
        Read-only view for the translation flow. Never creates a row: a household that
        never configured a glossary has version 0 and no terms.
        """

        if self.household_id is None:
            return GlossarySnapshot(version=0, terms=[])

        document = self.repos.household_glossary.get_one(self.household_id, key="household_id")
        if document is None:
            return GlossarySnapshot(household_id=self.household_id, version=0, terms=[])

        return GlossarySnapshot(
            household_id=document.household_id,
            version=document.version,
            terms=[
                GlossaryTerm(
                    id=entry.id,
                    source_term=entry.source_term,
                    target_term=entry.target_term,
                    language=entry.language,
                    note=entry.note,
                )
                for entry in document.entries
            ],
        )

    def get_entry(self, entry_id: UUID) -> GlossaryEntryOut:
        entry = self._get_entry_model(self.repos.session, entry_id)
        return GlossaryEntryOut.model_validate(entry)

    # ------------------------------------------------------------------ writes

    def replace_document(self, data: HouseholdGlossaryUpdate) -> HouseholdGlossaryOut:
        """Replaces every entry with `data.entries` and advances the glossary version."""

        session = self._require_scoped_session()
        header = self._get_header_model(session)
        if header is None:
            header = self._new_header(session, version=0)
            session.add(header)
            session.flush()

        session.execute(delete(HouseholdGlossaryEntry).where(HouseholdGlossaryEntry.glossary_id == header.id))

        for position, entry in enumerate(data.entries):
            session.add(self._new_entry(session, header.id, entry, position))

        header.version += 1
        session.commit()

        return self.get_document()

    def add_entry(self, data: GlossaryEntryCreate) -> GlossaryEntryOut:
        session = self._require_scoped_session()
        header = self._get_header_model(session)
        if header is None:
            header = self._new_header(session, version=0)
            session.add(header)
            session.flush()

        position = session.scalar(
            select(HouseholdGlossaryEntry.position)
            .where(HouseholdGlossaryEntry.glossary_id == header.id)
            .order_by(HouseholdGlossaryEntry.position.desc())
            .limit(1)
        )
        entry = self._new_entry(session, header.id, data, (position or -1) + 1)
        session.add(entry)
        header.version += 1
        session.commit()
        session.refresh(entry)

        return GlossaryEntryOut.model_validate(entry)

    def update_entry(self, entry_id: UUID, data: GlossaryEntryCreate) -> GlossaryEntryOut:
        session = self._require_scoped_session()
        entry = self._get_entry_model(session, entry_id)
        entry.source_term = data.source_term
        entry.source_term_normalized = HouseholdGlossaryEntry.normalize(data.source_term)
        entry.target_term = data.target_term
        entry.language = data.language
        entry.note = data.note

        header = self._get_header_model(session, entry.glossary_id)
        if header is not None:
            header.version += 1

        session.commit()
        session.refresh(entry)
        return GlossaryEntryOut.model_validate(entry)

    def delete_entry(self, entry_id: UUID) -> GlossaryEntryOut:
        session = self._require_scoped_session()
        entry = self._get_entry_model(session, entry_id)
        deleted = GlossaryEntryOut.model_validate(entry)

        header = self._get_header_model(session, entry.glossary_id)
        session.delete(entry)
        if header is not None:
            header.version += 1
        session.commit()

        return deleted

    # ------------------------------------------------------------------ helpers

    def _require_scoped_session(self) -> Session:
        if self.household_id is None or self.group_id is None:
            raise ValueError("A group- and household-scoped repository is required to write a glossary")
        return self.repos.session

    def _empty_document(self, document_id: UUID, *, version: int) -> HouseholdGlossaryOut:
        return HouseholdGlossaryOut(
            id=document_id,
            group_id=self.group_id or uuid4(),
            household_id=self.household_id or uuid4(),
            version=version,
            entries=[],
        )

    def _new_header(self, session: Session, *, version: int) -> HouseholdGlossary:
        return HouseholdGlossary(
            session=session,
            group_id=self.group_id,
            household_id=self.household_id,
            version=version,
        )

    def _new_entry(
        self,
        session: Session,
        glossary_id: UUID,
        entry: GlossaryEntryCreate,
        position: int,
    ) -> HouseholdGlossaryEntry:
        return HouseholdGlossaryEntry(
            session=session,
            glossary_id=glossary_id,
            group_id=self.group_id,
            household_id=self.household_id,
            source_term=entry.source_term,
            source_term_normalized=HouseholdGlossaryEntry.normalize(entry.source_term),
            target_term=entry.target_term,
            language=entry.language,
            note=entry.note,
            position=position,
        )

    def _get_header_model(self, session: Session, glossary_id: UUID | None = None) -> HouseholdGlossary | None:
        stmt = select(HouseholdGlossary)
        if glossary_id is not None:
            stmt = stmt.where(HouseholdGlossary.id == glossary_id)
        else:
            stmt = stmt.where(HouseholdGlossary.household_id == self.household_id)
        if self.group_id is not None:
            stmt = stmt.where(HouseholdGlossary.group_id == self.group_id)
        return session.scalar(stmt)

    def _get_entry_model(self, session: Session, entry_id: UUID) -> HouseholdGlossaryEntry:
        stmt = select(HouseholdGlossaryEntry).where(HouseholdGlossaryEntry.id == entry_id)
        if self.household_id is not None:
            stmt = stmt.where(HouseholdGlossaryEntry.household_id == self.household_id)
        if self.group_id is not None:
            stmt = stmt.where(HouseholdGlossaryEntry.group_id == self.group_id)
        entry = session.scalar(stmt)
        if entry is None:
            raise NoEntryFound("Glossary entry not found")
        return entry
