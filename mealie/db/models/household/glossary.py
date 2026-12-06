from typing import TYPE_CHECKING

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .._model_base import BaseMixins, FilterableColumn, SqlAlchemyBase
from .._model_utils.auto_init import AutoInitOptions, auto_init
from .._model_utils.guid import GUID

if TYPE_CHECKING:
    from ..group import Group
    from .household import Household


class HouseholdGlossary(SqlAlchemyBase, BaseMixins):
    """
    One terminology glossary per household.

    The header carries a monotonic `version` that increments on every entry write, so a
    translation run can record which revision it applied and a household that edits its
    glossary knows the next translation uses the new version rather than a cached one.
    """

    __tablename__ = "household_glossaries"
    __table_args__ = (sa.UniqueConstraint("household_id", name="household_glossaries_household_id_key"),)

    id: FilterableColumn[GUID] = mapped_column(GUID, primary_key=True, default=GUID.generate)
    group_id: FilterableColumn[GUID] = mapped_column(GUID, sa.ForeignKey("groups.id"), nullable=False, index=True)
    household_id: FilterableColumn[GUID] = mapped_column(
        GUID, sa.ForeignKey("households.id"), nullable=False, index=True
    )

    version: FilterableColumn[int] = mapped_column(sa.Integer, nullable=False, default=1, server_default="1")

    group: Mapped[Group] = relationship("Group", back_populates="household_glossaries", single_parent=True)
    household: Mapped[Household] = relationship("Household", back_populates="glossary")

    entries: Mapped[list[HouseholdGlossaryEntry]] = relationship(
        "HouseholdGlossaryEntry",
        back_populates="glossary",
        cascade="all, delete-orphan",
        order_by="HouseholdGlossaryEntry.position",
    )

    model_config = AutoInitOptions(exclude={"entries", "group", "household"})

    @auto_init()
    def __init__(self, **_) -> None:
        pass


class HouseholdGlossaryEntry(SqlAlchemyBase, BaseMixins):
    """One source-term -> target-term mapping scoped to a household glossary."""

    __tablename__ = "household_glossary_entries"
    __table_args__ = (
        sa.UniqueConstraint(
            "household_id",
            "source_term_normalized",
            "language",
            name="household_glossary_entries_term_language_key",
        ),
    )

    id: FilterableColumn[GUID] = mapped_column(GUID, primary_key=True, default=GUID.generate)
    glossary_id: FilterableColumn[GUID] = mapped_column(
        GUID, sa.ForeignKey("household_glossaries.id", ondelete="CASCADE"), nullable=False, index=True
    )
    group_id: FilterableColumn[GUID] = mapped_column(GUID, sa.ForeignKey("groups.id"), nullable=False, index=True)
    household_id: FilterableColumn[GUID] = mapped_column(
        GUID, sa.ForeignKey("households.id"), nullable=False, index=True
    )

    source_term: FilterableColumn[str] = mapped_column(sa.String(255), nullable=False)
    source_term_normalized: FilterableColumn[str] = mapped_column(sa.String(255), nullable=False, index=True)
    target_term: FilterableColumn[str] = mapped_column(sa.String(255), nullable=False)
    language: FilterableColumn[str] = mapped_column(sa.String(35), nullable=False, default="", server_default="")
    note: Mapped[str | None] = mapped_column(sa.String(500), nullable=True)
    position: FilterableColumn[int] = mapped_column(sa.Integer, nullable=False, default=0, server_default="0")

    glossary: Mapped[HouseholdGlossary] = relationship("HouseholdGlossary", back_populates="entries")

    model_config = AutoInitOptions(exclude={"glossary"})

    @auto_init()
    def __init__(self, **_) -> None:
        pass
