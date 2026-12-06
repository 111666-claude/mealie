"""
Integration tests for the household terminology glossary API and the translation endpoint
envelope. The unit tests in ``test_household_glossary_translation.py`` replay the recorded
correct / mistranslated / missing-field responses through the workflow core; these tests
cover the HTTP surface, versioning, tenant scoping and permissions.
"""

import json
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from mealie.repos.all_repositories import get_repositories
from mealie.schema.household.household_glossary import HouseholdGlossaryOut
from mealie.schema.recipe.recipe_translation import RecipeTranslationResult, TranslationIssueOut
from mealie.services.recipe.recipe_translation_service import RecipeTranslationService
from tests import utils
from tests.utils import api_routes, assert_deserialize
from tests.utils.factories import random_string
from tests.utils.fixture_schemas import TestUser

RECORDINGS_DIR = Path(__file__).resolve().parents[2] / "data" / "translation_recordings"


@pytest.fixture(scope="module")
def other_household_manager(session, api_client: TestClient, admin_token: str, unique_user: TestUser) -> TestUser:
    """A manager of a brand-new household in `unique_user`'s group (same group, other household)."""

    group = api_client.get(api_routes.groups_self, headers=unique_user.token).json()
    household_name = random_string(12)
    response = api_client.post(
        api_routes.admin_households,
        json={"name": household_name, "groupId": group["id"]},
        headers=admin_token,
    )
    assert response.status_code == 201

    email = utils.random_email()
    user_data = {
        "fullName": random_string(),
        "username": random_string(),
        "email": email,
        "password": "useruser",
        "group": group["name"],
        "household": household_name,
        "admin": False,
        "canInvite": True,
        "canManage": True,
        "canManageHousehold": True,
        "canOrganize": True,
        "tokens": [],
    }
    response = api_client.post(api_routes.admin_users, json=user_data, headers=admin_token)
    assert response.status_code == 201

    token = utils.login({"username": email, "password": "useruser"}, api_client)
    self_data = api_client.get(api_routes.users_self, headers=token).json()
    group_id = UUID(self_data["groupId"])
    household_id = UUID(self_data["householdId"])

    return TestUser(
        user_id=UUID(self_data["id"]),
        _group_id=group_id,
        _household_id=household_id,
        token=token,
        email=email,
        username=user_data["username"],
        full_name=user_data["fullName"],
        password="useruser",
        repos=get_repositories(session, group_id=group_id, household_id=household_id),
    )


def _term(source: str | None = None, target: str | None = None, language: str = "zh") -> dict:
    return {
        "sourceTerm": source or f"Sojajoghurt-{random_string(8)}",
        "targetTerm": target or f"大豆酸奶-{random_string(8)}",
        "language": language,
    }


def _load_original_recipe() -> dict:
    return json.loads((RECORDINGS_DIR / "original-recipe.json").read_text(encoding="utf-8"))


def test_glossary_get_returns_empty_revision_for_a_new_household(api_client: TestClient, unique_user: TestUser):
    response = api_client.get(api_routes.households_glossary, headers=unique_user.token)
    data = assert_deserialize(response, 200)

    glossary = HouseholdGlossaryOut.model_validate(data)
    assert glossary.version == 0
    assert glossary.entries == []
    assert str(glossary.household_id) == unique_user.household_id
    assert str(glossary.group_id) == unique_user.group_id


def test_glossary_put_replaces_document_and_bumps_version(api_client: TestClient, unique_user: TestUser):
    first_entries = [_term(source="Sojajoghurt", target="大豆酸奶"), _term(source="Honig", target="蜂蜜")]

    response = api_client.put(
        api_routes.households_glossary,
        json={"entries": first_entries},
        headers=unique_user.token,
    )
    data = assert_deserialize(response, 200)
    glossary = HouseholdGlossaryOut.model_validate(data)

    assert glossary.version == 1
    assert len(glossary.entries) == 2
    assert [entry.source_term for entry in glossary.entries] == ["Sojajoghurt", "Honig"]
    assert [entry.target_term for entry in glossary.entries] == ["大豆酸奶", "蜂蜜"]
    assert all(str(entry.household_id) == unique_user.household_id for entry in glossary.entries)

    # The next save is a new revision with the updated terms.
    updated_entries = [_term(source="Sojajoghurt", target="发酵大豆酸奶")]
    response = api_client.put(
        api_routes.households_glossary,
        json={"entries": updated_entries},
        headers=unique_user.token,
    )
    data = assert_deserialize(response, 200)
    glossary = HouseholdGlossaryOut.model_validate(data)

    assert glossary.version == 2
    assert len(glossary.entries) == 1
    assert glossary.entries[0].target_term == "发酵大豆酸奶"

    # GET reads the current version, not a cached one.
    response = api_client.get(api_routes.households_glossary, headers=unique_user.token)
    fetched = HouseholdGlossaryOut.model_validate(assert_deserialize(response, 200))
    assert fetched.version == 2
    assert fetched.entries[0].target_term == "发酵大豆酸奶"


def test_glossary_entry_crud_bumps_version_and_validates_duplicates(api_client: TestClient, unique_user: TestUser):
    # This module's unique_user household is shared by the tests above, so reset the
    # document and track version increments relative to the reset revision.
    reset = HouseholdGlossaryOut.model_validate(
        assert_deserialize(
            api_client.put(api_routes.households_glossary, json={"entries": []}, headers=unique_user.token),
            200,
        )
    )
    base_version = reset.version

    entry_in = _term(source=f"Eintrag-{random_string(8)}", target="术语目标")
    response = api_client.post(api_routes.households_glossary_entries, json=entry_in, headers=unique_user.token)
    entry = assert_deserialize(response, 201)
    entry_id = entry["id"]
    assert entry["sourceTerm"] == entry_in["sourceTerm"]
    assert entry["targetTerm"] == "术语目标"
    assert entry["language"] == "zh"

    document = HouseholdGlossaryOut.model_validate(
        assert_deserialize(api_client.get(api_routes.households_glossary, headers=unique_user.token), 200)
    )
    assert document.version == base_version + 1
    assert len(document.entries) == 1
    assert str(document.entries[0].id) == entry_id

    updated = dict(entry_in, targetTerm="更新后的目标词", note="household note")
    response = api_client.put(
        api_routes.households_glossary_entries_entry_id(entry_id),
        json=updated,
        headers=unique_user.token,
    )
    updated_out = assert_deserialize(response, 200)
    assert updated_out["targetTerm"] == "更新后的目标词"
    assert updated_out["note"] == "household note"

    document = HouseholdGlossaryOut.model_validate(
        assert_deserialize(api_client.get(api_routes.households_glossary, headers=unique_user.token), 200)
    )
    assert document.version == base_version + 2

    # Duplicate source term + language within one document is rejected at request validation.
    duplicate = [_term(source="DuplicateTerm", target="一"), _term(source="DuplicateTerm", target="二")]
    response = api_client.put(api_routes.households_glossary, json={"entries": duplicate}, headers=unique_user.token)
    assert response.status_code == 422

    response = api_client.delete(api_routes.households_glossary_entries_entry_id(entry_id), headers=unique_user.token)
    assert_deserialize(response, 200)

    document = HouseholdGlossaryOut.model_validate(
        assert_deserialize(api_client.get(api_routes.households_glossary, headers=unique_user.token), 200)
    )
    assert document.version == base_version + 3
    assert document.entries == []

    # Unknown ids are 404, never silent.
    response = api_client.put(
        api_routes.households_glossary_entries_entry_id(str(uuid4())),
        json=_term(),
        headers=unique_user.token,
    )
    assert response.status_code == 404

    response = api_client.delete(
        api_routes.households_glossary_entries_entry_id(str(uuid4())), headers=unique_user.token
    )
    assert response.status_code == 404


def test_glossary_is_scoped_to_the_owning_household(
    api_client: TestClient, unique_user: TestUser, other_household_manager: TestUser
):
    term = _term(source=f"HouseholdOnly-{random_string(8)}", target="家庭专属术语")
    response = api_client.put(api_routes.households_glossary, json={"entries": [term]}, headers=unique_user.token)
    own_doc = HouseholdGlossaryOut.model_validate(assert_deserialize(response, 200))
    own_entry_id = str(own_doc.entries[0].id)

    # The other manager is in the SAME group but a DIFFERENT household: the glossary is
    # invisible and its entry ids are not addressable.
    other = other_household_manager
    response = api_client.get(api_routes.households_glossary, headers=other.token)
    other_doc = HouseholdGlossaryOut.model_validate(assert_deserialize(response, 200))
    assert other_doc.version == 0
    assert other_doc.entries == []

    response = api_client.put(
        api_routes.households_glossary_entries_entry_id(own_entry_id),
        json=_term(target="不应生效"),
        headers=other.token,
    )
    assert response.status_code == 404

    response = api_client.delete(api_routes.households_glossary_entries_entry_id(own_entry_id), headers=other.token)
    assert response.status_code == 404

    # The other household can write its own glossary without touching the first one.
    other_term = _term(source=f"OtherHousehold-{random_string(8)}", target="另一个家庭")
    response = api_client.put(api_routes.households_glossary, json={"entries": [other_term]}, headers=other.token)
    assert_deserialize(response, 200)

    own_after = HouseholdGlossaryOut.model_validate(
        assert_deserialize(api_client.get(api_routes.households_glossary, headers=unique_user.token), 200)
    )
    assert len(own_after.entries) == 1
    assert own_after.entries[0].source_term == term["sourceTerm"]
    assert own_after.entries[0].target_term == term["targetTerm"]

    # The scoped repository snapshot the translation flow consumes sees the same boundary.
    from mealie.services.household_services.household_glossary_service import HouseholdGlossaryService

    own_snapshot = HouseholdGlossaryService(unique_user.repos).get_snapshot()
    assert own_snapshot.version == own_after.version
    assert [t.source_term for t in own_snapshot.terms] == [term["sourceTerm"]]

    other_snapshot = HouseholdGlossaryService(other.repos).get_snapshot()
    assert [t.source_term for t in other_snapshot.terms] == [other_term["sourceTerm"]]


def test_glossary_writes_require_household_manage_permission(
    api_client: TestClient, unique_user: TestUser, unprivileged_user: TestUser
):
    assert_deserialize(
        api_client.put(api_routes.households_glossary, json={"entries": [_term()]}, headers=unique_user.token),
        200,
    )

    # Reading is open to any member of the household.
    response = api_client.get(api_routes.households_glossary, headers=unprivileged_user.token)
    assert response.status_code == 200

    response = api_client.put(
        api_routes.households_glossary, json={"entries": [_term()]}, headers=unprivileged_user.token
    )
    assert response.status_code == 403

    response = api_client.post(api_routes.households_glossary_entries, json=_term(), headers=unprivileged_user.token)
    assert response.status_code == 403


def test_translate_endpoint_returns_recoverable_error_envelope(
    api_client: TestClient, unique_user: TestUser, monkeypatch: pytest.MonkeyPatch
):
    original = _load_original_recipe()

    async def fake_translate(self: RecipeTranslationService, recipe, target_language: str) -> RecipeTranslationResult:
        return RecipeTranslationResult(
            status="validation_error",
            target_language=target_language,
            glossary_version=2,
            recipe=recipe,
            issues=[
                TranslationIssueOut(
                    code="terminology_violation",
                    message="Glossary term 'Sojajoghurt' must translate to '大豆酸奶'",
                    kind="ingredient",
                    item_id="aaaaaaaa-0001-4000-8000-000000000001",
                    expected="大豆酸奶",
                    actual="豆奶",
                    term="Sojajoghurt -> 大豆酸奶",
                )
            ],
        )

    monkeypatch.setattr(RecipeTranslationService, "translate_draft", fake_translate)

    response = api_client.post(
        api_routes.recipes_translate,
        json={"recipe": original, "targetLanguage": "zh"},
        headers=unique_user.token,
    )
    data = assert_deserialize(response, 200)

    result = RecipeTranslationResult.model_validate(data)
    assert result.status == "validation_error"
    assert result.target_language == "zh"
    assert result.glossary_version == 2
    # The recoverable draft is the untouched original record.
    assert result.recipe is not None
    assert result.recipe.name == original["name"]
    assert str(result.recipe.recipe_ingredient[0].reference_id) == ("aaaaaaaa-0001-4000-8000-000000000001")
    assert len(result.issues) == 1
    assert result.issues[0].code == "terminology_violation"
    assert result.issues[0].expected == "大豆酸奶"
