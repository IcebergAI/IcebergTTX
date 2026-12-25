"""Provider-only prompt limits leave exercise evidence intact."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.models.inject import Inject, InjectState
from app.services import llm_service as llm


def test_short_prompts_retain_original_text():
    definition = SimpleNamespace(
        title="Trial", description=None, participant_teams=[], injects=[]
    )
    inject = SimpleNamespace(title="Brief", content="What now?", scenario_node_id=None)
    response = SimpleNamespace(selected_option="wait")
    assert llm._build_context(inject, definition, response) == (
        "Scenario: Trial\n\nParticipant teams: []\n\nInject: Brief\nWhat now?",
        "\nSelected option: wait",
    )
    assert llm._build_summary_context({
        "scenario": {"title": "Trial", "description": None},
        "teams": [], "injects": [], "communications": [], "debrief": {"debrief_notes": ""},
    }) == (
        "Scenario: Trial\n\nParticipant teams: All participants",
        "Write the executive summary for this exercise.\n\nDecisions:\nNone recorded\n\n"
        "Communications:\nNone\n\nFacilitator observations:\nNone",
    )


@pytest.mark.parametrize("suggest", [False, True])
async def test_response_prompt_preserves_selection_and_instructions(monkeypatch, suggest):
    long = "界" * 40_000
    node = SimpleNamespace(
        id="a", options=[SimpleNamespace(id="wait", label=long)], expected_actions=[long]
    )
    definition = SimpleNamespace(
        title=long, description=long, injects=[node],
        participant_teams=[SimpleNamespace(id="ops", label="Operations")] * 500,
    )
    inject = Inject(
        exercise_id=1,
        title=long,
        content=long,
        scenario_node_id="a",
        state=InjectState.released,
    )
    original = "Reasoning " + long + " Conclusion"
    response = SimpleNamespace(id=1, assessment_id=None, content=original, selected_option="wait")

    # Stop at the provider boundary, before any persistence.
    result = Mock()
    result.first.return_value = result.one_or_none.return_value = None
    session = SimpleNamespace(exec=AsyncMock(return_value=result))
    monkeypatch.setattr(llm, "active_provider", lambda: object())
    call = AsyncMock(side_effect=RuntimeError("prompt captured"))
    monkeypatch.setattr(llm, "_call", call)
    with pytest.raises(RuntimeError, match="prompt captured"):
        if suggest:
            await llm._suggest_inject_result(session, response, inject, None, definition)
        else:
            await llm._assess_response_result(session, response, inject, definition)

    _, system, cached, prompt = call.await_args.args
    assert len(system + cached + prompt) < 32_000
    assert json.loads(cached.split("Participant teams: ")[1].splitlines()[0])[0]["id"] == "ops"
    assert "Reasoning " in prompt and "[omitted]" in prompt and " Conclusion" in prompt
    assert "Selected option: wait" in prompt
    assert ("target_teams" if suggest else "recommended_branch_option_id") in prompt
    assert response.content == original


def test_summary_bounds_each_section_and_stops_reading_full_sections():
    long = "🚦" * 40_000
    row = {"author": "Ops", "decision_quality": "good", "content": long}

    def responses():
        yield from [row] * 10
        raise AssertionError("continued reading after filling the decisions section")

    report = {
        "scenario": {"title": long, "description": long},
        "teams": [{"label": long}],
        "injects": [{"title": long, "responses": responses()}],
        "communications": [{"direction": "inbound", "subject": long}] * 100,
        "debrief": {"debrief_notes": "Debrief " + long + " end"},
    }
    cached, prompt = llm._build_summary_context(report)
    assert len(llm._SUMMARY_SYSTEM + cached + prompt) < 32_000
    assert "Decisions:\nInject" in prompt and "Ops [good]" in prompt
    assert "Communications:\n- [inbound]" in prompt
    assert "Facilitator observations:\nDebrief " in prompt and prompt.endswith(" end")
    assert "[omitted]" in prompt
    assert row["content"] == long
