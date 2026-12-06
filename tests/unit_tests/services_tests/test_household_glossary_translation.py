"""
Verification of the household glossary-aware translation flow against recorded provider
responses.

The recordings live in ``tests/data/translation_recordings/``:

* ``original-recipe.json``           -- the original foreign-language record with stable
  ingredient/step/note ids and structured quantity/unit/reference fields;
* ``glossary.json``                  -- the owning household's glossary at revision v2;
* ``correct-response.json``          -- a model response that follows the glossary and keeps
  every id, quantity, unit and step reference;
* ``glossary-violation-response.json`` -- a response that uses an unapproved ingredient name
  (``豆奶`` instead of the prescribed ``大豆酸奶``) and converts ``2 EL`` to ``30 ml``;
* ``missing-fields-response.json``   -- a response that drops an ingredient and a step,
  empties an ingredient text, omits structured echoes and drops step references.

Each recording is replayed through the real ``TranslateRecipeStep`` with a stubbed AI
service, exactly the way the existing translate tests drive the step.
"""

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from mealie.lang import get_locale_provider
from mealie.schema.household.household_glossary import GlossarySnapshot
from mealie.schema.openai.translation import OpenAIRecipeTranslation
from mealie.schema.recipe.recipe import RecipeDraft
from mealie.services.recipe.import_workflow.context import WorkflowContext, WorkflowInput, WorkflowOptions
from mealie.services.recipe.import_workflow.steps.translate_recipe import TranslateRecipeStep
from mealie.services.recipe.import_workflow.translation_core import (
    IssueCode,
    TranslationDraftError,
    adapt_translation_response,
    build_translation_source,
    validate_translation,
)

RECORDINGS_DIR = Path(__file__).resolve().parents[2] / "data" / "translation_recordings"

ING_1 = "aaaaaaaa-0001-4000-8000-000000000001"
ING_2 = "aaaaaaaa-0002-4000-8000-000000000002"
STEP_1 = "bbbbbbbb-0001-4000-8000-000000000001"
STEP_2 = "bbbbbbbb-0002-4000-8000-000000000002"
NOTE_1 = "cccccccc-0001-4000-8000-000000000001"

translator = get_locale_provider("en-US")


def _load(name: str) -> dict:
    return json.loads((RECORDINGS_DIR / name).read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def original_record() -> RecipeDraft:
    return RecipeDraft.model_validate(_load("original-recipe.json"))


@pytest.fixture(scope="module")
def glossary_v2() -> GlossarySnapshot:
    return GlossarySnapshot.model_validate(_load("glossary.json"))


def _recorded_response(filename: str) -> OpenAIRecipeTranslation:
    return OpenAIRecipeTranslation.model_validate(_load(filename))


def _ctx(response: OpenAIRecipeTranslation, glossary: GlossarySnapshot | None, target: str = "zh") -> WorkflowContext:
    ai = MagicMock()
    ai.get_prompt.return_value = "translate the recipe"
    ai.get_response = AsyncMock(return_value=response)

    ctx = WorkflowContext(
        input=WorkflowInput(url="https://example.test/tzatziki"),
        options=WorkflowOptions(translate_language=target),
        repos=MagicMock(),
        translator=translator,
        ai=ai,
        glossary=glossary,
    )
    # Fresh copy per run so the "original stays untouched" assertions are meaningful.
    ctx.draft_recipe = RecipeDraft.model_validate(_load("original-recipe.json"))
    return ctx


# ---------------------------------------------------------------------------
# Recorded-response replay through the pure validation core
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "recording, expected_ok, expected_codes",
    [
        ("correct-response.json", True, set()),
        (
            "glossary-violation-response.json",
            False,
            {
                IssueCode.TERMINOLOGY_VIOLATION.value,
                IssueCode.QUANTITY_CHANGED.value,
                IssueCode.UNIT_CHANGED.value,
            },
        ),
        (
            "missing-fields-response.json",
            False,
            {
                IssueCode.COUNT_MISMATCH.value,
                IssueCode.MISSING_ITEM.value,
                IssueCode.EMPTY_TEXT.value,
                IssueCode.FIELD_DROPPED.value,
                IssueCode.REFERENCE_MISSING.value,
            },
        ),
    ],
)
def test_recorded_responses_are_checked_against_the_original_record(
    original_record: RecipeDraft,
    glossary_v2: GlossarySnapshot,
    recording: str,
    expected_ok: bool,
    expected_codes: set[str],
):
    response = adapt_translation_response(_load(recording))
    assert response is not None

    source = build_translation_source(original_record, "zh", glossary_v2)
    report = validate_translation(source, response, glossary_v2)

    assert report.ok is expected_ok
    assert expected_codes.issubset(set(report.codes))
    assert report.glossary_version == 2


def test_all_three_recordings_parse_as_the_structured_translation_schema():
    for filename in (
        "correct-response.json",
        "glossary-violation-response.json",
        "missing-fields-response.json",
    ):
        # The recordings are captured provider payloads for the id-bearing structured schema.
        OpenAIRecipeTranslation.model_validate(_load(filename))


# ---------------------------------------------------------------------------
# Correct recording: the merged draft keeps every original identity/structure field
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_correct_recording_applies_glossary_and_preserves_ids_quantities_units_and_refs(
    glossary_v2: GlossarySnapshot,
):
    ctx = _ctx(_recorded_response("correct-response.json"), glossary_v2)
    original = ctx.draft_recipe

    await TranslateRecipeStep().run(ctx)

    translated = ctx.draft_recipe
    assert translated is not None and translated is not original
    assert ctx.translation_error is None
    assert ctx.translation_report is not None and ctx.translation_report.ok

    ingredients = {str(ing.reference_id): ing for ing in translated.recipe_ingredient}
    assert set(ingredients) == {ING_1, ING_2}

    soy = ingredients[ING_1]
    assert soy.quantity == 500
    assert soy.unit is not None and soy.unit.name == "g"
    assert soy.food is not None and soy.food.name == "Sojajoghurt"
    assert soy.reference_id is not None and str(soy.reference_id) == ING_1
    assert "500 g 大豆酸奶" in (soy.display or "")
    assert "大豆酸奶" in (soy.note or "")

    honey = ingredients[ING_2]
    assert honey.quantity == 2
    assert honey.unit is not None and honey.unit.name == "EL"
    assert honey.food is not None and honey.food.name == "Honig"
    assert "2 EL 蜂蜜" in (honey.display or "")
    assert "蜂蜜" in (honey.note or "")

    steps = {str(step.id): step for step in translated.recipe_instructions}
    assert set(steps) == {STEP_1, STEP_2}
    first_step = steps[STEP_1]
    assert [str(ref.reference_id) for ref in first_step.ingredient_references] == [ING_1, ING_2]
    assert "大豆酸奶" in first_step.text
    assert "蜂蜜" in first_step.text
    assert "碗" in first_step.text  # Schüssel -> 碗 per the glossary

    notes = {str(note.reference_id): note for note in translated.notes}
    assert set(notes) == {NOTE_1}
    assert "浆果" in notes[NOTE_1].text

    # The request sent to the provider carried the stable ids and structured values, and the
    # prompt carried the current glossary revision with its mandatory terms.
    _prompt_name, _prompt_kwargs = ctx.ai.get_prompt.call_args
    injections = _prompt_kwargs["data_injections"]
    assert injections and len(injections) == 1
    glossary_section = injections[0].value
    assert "revision v2" in glossary_section
    assert '"Sojajoghurt" -> "大豆酸奶"' in glossary_section
    assert '"Honig" -> "蜂蜜"' in glossary_section

    request_message = ctx.ai.get_response.call_args.args[1]
    assert ING_1 in request_message and ING_2 in request_message
    assert STEP_1 in request_message and NOTE_1 in request_message
    assert '"quantity":500' in request_message or '"quantity": 500' in request_message
    assert ctx.ai.get_response.call_args.kwargs["response_schema"] is OpenAIRecipeTranslation


# ---------------------------------------------------------------------------
# Mistranslated recording: recoverable draft error, original record untouched
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mistranslated_recording_raises_recoverable_error_and_keeps_original(glossary_v2):
    ctx = _ctx(_recorded_response("glossary-violation-response.json"), glossary_v2)
    original = ctx.draft_recipe

    with pytest.raises(TranslationDraftError) as exc_info:
        await TranslateRecipeStep().run(ctx)

    error = exc_info.value
    # The error carries the untouched original as the recoverable draft.
    assert error.draft is original
    assert error.attempted is not None
    assert ctx.draft_recipe is original
    assert ctx.translation_error is error
    assert ctx.translation_report is not None and not ctx.translation_report.ok

    codes = set(ctx.translation_report.codes)
    assert IssueCode.TERMINOLOGY_VIOLATION.value in codes
    assert IssueCode.QUANTITY_CHANGED.value in codes
    assert IssueCode.UNIT_CHANGED.value in codes

    terminology = [i for i in ctx.translation_report.issues if i.code == IssueCode.TERMINOLOGY_VIOLATION]
    prescribed = {(i.item_id, i.expected) for i in terminology}
    assert (ING_1, "大豆酸奶") in prescribed
    # The step that mentions Sojajoghurt must also be flagged for the same violation.
    assert any(i.item_id == STEP_1 and i.expected == "大豆酸奶" for i in terminology)

    # The original structured record is exactly as recorded: the model's 30 ml conversion
    # never reached the draft.
    honey = original.recipe_ingredient[1]
    assert str(honey.reference_id) == ING_2
    assert honey.quantity == 2
    assert honey.unit is not None and honey.unit.name == "EL"
    assert honey.food is not None and honey.food.name == "Honig"
    assert "Honig" in (honey.display or "")

    soy = original.recipe_ingredient[0]
    assert soy.quantity == 500
    assert soy.unit is not None and soy.unit.name == "g"
    assert "Sojajoghurt" in (soy.display or "")


# ---------------------------------------------------------------------------
# Missing-fields recording: report every dropped field, never overwrite
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_missing_fields_recording_raises_with_field_codes_and_keeps_original(glossary_v2):
    ctx = _ctx(_recorded_response("missing-fields-response.json"), glossary_v2)
    original = ctx.draft_recipe

    with pytest.raises(TranslationDraftError) as exc_info:
        await TranslateRecipeStep().run(ctx)

    report = exc_info.value.report
    codes = set(report.codes)
    assert IssueCode.COUNT_MISMATCH.value in codes
    assert IssueCode.MISSING_ITEM.value in codes
    assert IssueCode.EMPTY_TEXT.value in codes
    assert IssueCode.FIELD_DROPPED.value in codes
    assert IssueCode.REFERENCE_MISSING.value in codes

    missing_ids = {issue.item_id for issue in report.issues if issue.code == IssueCode.MISSING_ITEM}
    assert {ING_2, STEP_2, NOTE_1}.issubset(missing_ids)

    dropped_fields = {(i.item_id, i.field) for i in report.issues if i.code == IssueCode.FIELD_DROPPED}
    assert (ING_1, "quantity") in dropped_fields
    assert (ING_1, "unit") in dropped_fields

    reference_issues = [i for i in report.issues if i.code == IssueCode.REFERENCE_MISSING]
    assert {(i.field, i.expected) for i in reference_issues} <= {
        ("ingredient_reference_ids", ING_1),
        ("ingredient_reference_ids", ING_2),
    }

    assert ctx.draft_recipe is original
    # Nothing from the incomplete response was merged: the original still has both ingredients.
    assert len(original.recipe_ingredient) == 2
    assert len(original.recipe_instructions) == 2
    assert len(original.notes) == 1


# ---------------------------------------------------------------------------
# Versioning and language scoping of the glossary itself
# ---------------------------------------------------------------------------


def test_glossary_terms_are_scoped_to_target_language(glossary_v2: GlossarySnapshot):
    from mealie.services.recipe.import_workflow.translation_core import applicable_terms

    zh_terms = applicable_terms(glossary_v2, "zh")
    assert {term.source_term for term in zh_terms} == {"Sojajoghurt", "Honig", "Schüssel"}
    assert all(term.language == "zh" for term in zh_terms)

    en_terms = applicable_terms(glossary_v2, "English")
    assert {term.source_term for term in en_terms} == {"Sojajoghurt"}
    assert en_terms[0].target_term == "soy yogurt"

    # A glossary update that changes the prescribed term changes what the next translation
    # is checked against -- there is no cached term set in the step.
    updated = GlossarySnapshot.model_validate(
        {
            "household_id": glossary_v2.household_id,
            "version": 3,
            "terms": [
                {"source_term": "Sojajoghurt", "target_term": "发酵大豆酸奶", "language": "zh"},
            ],
        }
    )
    source = build_translation_source(RecipeDraft.model_validate(_load("original-recipe.json")), "zh", updated)
    stale_recording = _recorded_response("correct-response.json")
    report = validate_translation(source, stale_recording, updated)
    assert not report.ok
    assert any(i.code == IssueCode.TERMINOLOGY_VIOLATION and i.expected == "发酵大豆酸奶" for i in report.issues)
    assert report.glossary_version == 3


def test_a_household_without_a_glossary_still_preserves_structure(original_record: RecipeDraft):
    response = _recorded_response("correct-response.json")
    source = build_translation_source(original_record, "zh", None)
    report = validate_translation(source, response, None)
    # With no glossary there are no terminology rules; structure alone validates the recording.
    assert report.ok
