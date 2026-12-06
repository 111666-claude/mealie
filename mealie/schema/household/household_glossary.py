import re

from pydantic import UUID4, ConfigDict, Field, field_validator

from mealie.schema._mealie import MealieModel
from mealie.schema._mealie.mealie_model import MealieOutModel

GLOSSARY_LANGUAGE_ANY = ""
"""Language tag that marks a term as applying to every target language."""

MAX_GLOSSARY_TERM_LENGTH = 255
MAX_GLOSSARY_LANGUAGE_LENGTH = 35
MAX_GLOSSARY_ENTRY_NOTE_LENGTH = 500
MAX_GLOSSARY_ENTRIES = 500

LANGUAGE_TAG_PATTERN = re.compile(r"^[a-z]{2,3}(?:[-_][a-z0-9]+)*$")


def normalize_language_tag(value: str | None) -> str:
    """
    Normalizes a glossary entry's language scope.

    Empty/whitespace means the term applies to every target language. A tag such as
    `zh-CN` or `de_DE` is lower-cased and underscores become hyphens; the base language
    code is what translation matching compares against, so `zh-CN` and a target of `zh`
    still match.
    """

    tag = (value or "").strip().lower().replace("_", "-")
    if not tag:
        return GLOSSARY_LANGUAGE_ANY

    if not LANGUAGE_TAG_PATTERN.match(tag):
        raise ValueError("Language must be an ISO 639 code or BCP 47 tag, e.g. 'zh' or 'de-DE'")

    return tag


class GlossaryEntryCreate(MealieModel):
    source_term: str = Field(
        ...,
        min_length=1,
        max_length=MAX_GLOSSARY_TERM_LENGTH,
        description="The term as it appears in the source recipe language, e.g. 'Sojajoghurt'.",
    )
    target_term: str = Field(
        ...,
        min_length=1,
        max_length=MAX_GLOSSARY_TERM_LENGTH,
        description="The exact term the translation must use in the target language, e.g. '大豆酸奶'.",
    )
    language: str = Field(
        GLOSSARY_LANGUAGE_ANY,
        max_length=MAX_GLOSSARY_LANGUAGE_LENGTH,
        description="Target language tag this entry applies to. Empty applies to every language.",
    )
    note: str | None = Field(None, max_length=MAX_GLOSSARY_ENTRY_NOTE_LENGTH)

    @field_validator("source_term", "target_term")
    @classmethod
    def strip_required_term(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Term must not be empty")
        return value

    @field_validator("language", mode="before")
    @classmethod
    def validate_language(cls, value: str | None) -> str:
        return normalize_language_tag(value)

    @field_validator("note")
    @classmethod
    def blank_note_to_none(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        return value or None


class GlossaryEntryUpdate(GlossaryEntryCreate): ...


class GlossaryEntrySave(GlossaryEntryCreate):
    group_id: UUID4
    household_id: UUID4
    glossary_id: UUID4
    position: int = 0


class GlossaryEntryOut(GlossaryEntryCreate, MealieOutModel):
    id: UUID4
    glossary_id: UUID4
    household_id: UUID4
    group_id: UUID4

    model_config = ConfigDict(from_attributes=True)


class HouseholdGlossaryUpdate(MealieModel):
    """The whole glossary document for a household: saving replaces every entry."""

    entries: list[GlossaryEntryCreate] = Field(default_factory=list, max_length=MAX_GLOSSARY_ENTRIES)

    @field_validator("entries")
    @classmethod
    def reject_duplicate_terms(cls, entries: list[GlossaryEntryCreate]) -> list[GlossaryEntryCreate]:
        seen: set[tuple[str, str]] = set()
        for entry in entries:
            key = (entry.source_term.casefold(), entry.language)
            if key in seen:
                language_scope = entry.language or "any"
                raise ValueError(
                    f"Duplicate glossary entry for source term '{entry.source_term}' and language '{language_scope}'"
                )
            seen.add(key)
        return entries


class HouseholdGlossaryOut(MealieOutModel):
    id: UUID4
    group_id: UUID4
    household_id: UUID4
    version: int = Field(
        0,
        ge=0,
        description="Monotonic revision number. 0 means no glossary has been saved yet; "
        "every create/update of entries bumps it and the next translation reads the current version.",
    )
    entries: list[GlossaryEntryOut] = Field(default_factory=list)

    model_config = ConfigDict(from_attributes=True)

    @classmethod
    def loader_options(cls) -> list:
        from sqlalchemy.orm import selectinload

        from mealie.db.models.household.glossary import HouseholdGlossary

        return [selectinload(HouseholdGlossary.entries)]


class GlossaryTerm(MealieModel):
    """A flattened entry handed to the translation flow, independent of the persisted row."""

    id: UUID4 | None = None
    source_term: str
    target_term: str
    language: str = GLOSSARY_LANGUAGE_ANY
    note: str | None = None


class GlossarySnapshot(MealieModel):
    """
    The household glossary as the translation step consumes it.

    `version` is 0 when the household has no glossary row yet (no terms); once the
    settings page saves, the row exists and versions start at 1 and increment per write.
    """

    household_id: UUID4 | None = None
    version: int = 0
    terms: list[GlossaryTerm] = Field(default_factory=list)

    @property
    def is_empty(self) -> bool:
        return not self.terms
