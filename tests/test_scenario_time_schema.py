"""Narrative time is optional, signed and unrelated to scheduled release."""

import json

import pytest
from pydantic import ValidationError

from app.scenario_time import format_scenario_time
from app.schemas.api import InjectPublic, TimelineEvent
from app.schemas.scenario_json import InjectNode, ScenarioDefinition

FIELD = "scenario_time_offset_minutes"
NODE = {"id": "call", "title": "Call", "content": "Press enquiry", "release_at_minutes": 20}


@pytest.mark.parametrize(
    ("value", "label"),
    [
        (None, None),
        (0, "T+0m"),
        (30, "T+30m"),
        (60, "T+1h"),
        (185, "T+3h 05m"),
        (-5, "T-5m"),
        (-2880, "T-48h"),
    ],
)
def test_relative_scenario_time(value, label):
    assert format_scenario_time(value) == label


@pytest.mark.parametrize("value", [True, False, 1.0, 1.5, "30", -2_147_483_648, 2_147_483_648])
def test_scenario_import_requires_signed_integer_minutes(value):
    with pytest.raises(ValidationError, match=FIELD):
        InjectNode.model_validate_json(json.dumps(NODE | {FIELD: value}))


@pytest.mark.parametrize("value", [-2_147_483_647, 0, 185, 2_147_483_647])
def test_story_time_round_trips_separately_from_schedule(value):
    data = {"title": "Test", "start_inject_id": "call", "injects": [NODE | {FIELD: value}]}
    definition = ScenarioDefinition.model_validate_json(json.dumps(data))
    node = json.loads(definition.model_dump_json())["injects"][0]
    assert node[FIELD] == value
    assert node["release_at_minutes"] == 20


@pytest.mark.parametrize(
    ("model", "data"),
    [
        (InjectNode, NODE),
        (
            InjectPublic,
            {
                "id": 1,
                "exercise_id": 1,
                "title": "Call",
                "content": "Press",
                "sequence_order": 0,
                "state": "pending",
            },
        ),
        (TimelineEvent, {"kind": "inject_released", "at": "2026-12-25T00:20:00+00:00"}),
    ],
)
def test_absent_and_null_preserve_old_payloads_but_zero_is_visible(model, data):
    legacy = model.model_validate(data).model_dump()
    assert FIELD not in legacy
    assert model.model_validate(data | {FIELD: None}).model_dump() == legacy
    assert model.model_validate(data | {FIELD: 0}).model_dump() == legacy | {FIELD: 0}
