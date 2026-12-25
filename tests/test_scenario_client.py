"""Scenario editor round trips through the shipped JavaScript and server schema."""

import shutil
import subprocess
from pathlib import Path
from unittest import skipUnless

from app.schemas.scenario_json import ScenarioDefinition

ROOT = Path(__file__).resolve().parents[1]
EDITOR_SETUP = """
    global.document = { addEventListener: (name, callback) => callback() };
    global.Alpine = { data(name, factory) {
      if (name === 'scenarioEditor') global.editor = factory(null);
    }};
    global.DT = { uiHelpers: {} };
    require('./static/js/pages/scenarios.js');
"""


@skipUnless(shutil.which("node") is not None, "Node.js is required to exercise the scenario editor")
def test_editor_preserves_imported_ids_and_release_times():
    definition = ScenarioDefinition.model_validate({
        "title": "Payment review",
        "tags": ["Finance, accounts", "Review"],
        "participant_teams": [{"id": "Finance-Desk", "label": "Finance"}],
        "start_inject_id": "Review-Now",
        "injects": [
            {
                "id": "follow-up",
                "title": "Record outcome",
                "content": "Confirm payment status.",
                "sequence_order": 1,
                "release_at_minutes": 15,
            },
            {
                "id": "Review-Now",
                "title": "Review invoice",
                "content": "Choose the next step.",
                "sequence_order": 2,
                "release_at_minutes": 0,
                "target_teams": ["Finance-Desk"],
                "options": [
                    {"id": "Check-Status", "label": "Check", "next_inject_id": "follow-up"},
                ],
            },
        ],
    })
    script = EDITOR_SETUP + """
        editor.applyDefinition(JSON.parse(require('node:fs').readFileSync(0, 'utf8')));
        console.log(JSON.stringify(editor.buildPayload()));
        editor.tagsInput = ' Finance, review, ';
        const assert = require('node:assert/strict');
        assert.deepEqual(editor.buildPayload().tags, ['Finance', 'review']);
    """
    result = subprocess.run(
        ["node", "-e", script],
        cwd=ROOT,
        input=definition.model_dump_json(),
        check=True,
        capture_output=True,
        text=True,
    )
    saved = ScenarioDefinition.model_validate_json(result.stdout)
    assert saved.tags == definition.tags
    assert saved.start_inject_id == definition.start_inject_id
    assert saved.participant_teams == definition.participant_teams
    assert saved.injects == definition.injects


@skipUnless(shutil.which("node") is not None, "Node.js is required to exercise the scenario editor")
def test_option_id_edit_uses_component_handler():
    template = (ROOT / "app/templates/scenarios/editor.html").read_text(encoding="utf-8")
    option_field = template.split('x-model="opt.id"', 1)[1].split(">", 1)[0]
    assert '@change="commitOptionId(activeInject, opt)"' in option_field
    script = EDITOR_SETUP + """
        const assert = require('node:assert/strict');
        editor.addInject();
        const inj = editor.activeInject;
        editor.addOption(inj);
        editor.addOption(inj);
        const opt = inj.options[1];
        opt.id = ' Check Status ';
        editor.commitOptionId(inj, opt);
        assert.equal(editor.buildPayload().injects[0].options[1].id, 'check_status');
        opt.id = '';
        editor.commitOptionId(inj, opt);
        assert.equal(opt.id, 'opt_02');
    """
    subprocess.run(["node", "-e", script], cwd=ROOT, check=True)
