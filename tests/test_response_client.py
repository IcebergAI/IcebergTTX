"""Participant response form semantics, exercised against the shipped JavaScript."""

import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_participant_client_enforces_response_matrix_and_submits_option_only_payload():
    if not shutil.which("node"):
        pytest.skip("Node.js is required to exercise the participant response component")

    script = textwrap.dedent(
        """
        const assert = require('node:assert/strict');
        const callbacks = [];
        const components = {};
        const requests = [];

        global.document = {
          addEventListener(name, callback) {
            if (name === 'alpine:init') callbacks.push(callback);
          },
        };
        global.Alpine = {
          data(name, factory) { components[name] = factory; },
        };
        global.DT = { uiHelpers: {} };
        global.apiFetch = async (url, options) => {
          requests.push({ url, body: JSON.parse(options.body) });
          return { ok: true, status: 201 };
        };
        global.readJson = async () => ({});

        require('./static/js/pages/exercises.js');
        callbacks.forEach(callback => callback());

        (async () => {
          const view = components.participantView(42);
          view.exercise = { state: 'active' };

          const combined = {
            id: 1,
            _options: [{ id: 'approve', label: 'Approve' }],
            free_text_response: true,
          };
          assert.equal(view.canSubmit(combined), false);
          assert.equal(view.responseValidationMessage(combined), 'Select a decision to continue.');
          view.selectedOption[1] = 'stale-option';
          assert.equal(view.canSubmit(combined), false);
          view.selectedOption[1] = 'approve';
          assert.equal(
            view.responseValidationMessage(combined),
            'Explain the reasoning for your decision.',
          );
          view.freeText[1] = 'This contains the incident.';
          assert.equal(view.canSubmit(combined), true);

          const optionOnly = {
            id: 2,
            _options: [{ id: 'ack', label: 'Acknowledge' }],
            free_text_response: false,
          };
          assert.equal(view.requiresFreeText(optionOnly), false);
          assert.equal(view.canSubmit(optionOnly), false);
          view.selectedOption[2] = 'ack';
          assert.equal(view.canSubmit(optionOnly), true);
          await view.submitResponse(optionOnly);
          assert.deepEqual(requests[0], {
            url: '/exercises/42/responses',
            body: { inject_id: 2, content: '', selected_option: 'ack' },
          });

          const linear = { id: 3, _options: [], free_text_response: false };
          assert.equal(view.requiresFreeText(linear), true);
          assert.equal(view.canSubmit(linear), false);
          view.freeText[3] = 'We will isolate the host.';
          assert.equal(view.canSubmit(linear), true);

          view.exercise.state = 'paused';
          assert.equal(view.canSubmit(linear), false);
        })().catch(error => {
          console.error(error);
          process.exitCode = 1;
        });
        """
    )
    result = subprocess.run(
        ["node", "-e", script],
        cwd=REPO_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def test_team_completion_advances_the_form_live_and_after_reload():
    if not shutil.which("node"):
        pytest.skip("Node.js is required to exercise the participant response component")

    script = """
        const assert = require('node:assert/strict');
        const components = {};
        global.document = { addEventListener: (_, fn) => fn() };
        global.Alpine = { data: (name, factory) => { components[name] = factory; } };
        global.DT = { uiHelpers: {}, connectExerciseWs: (_, page, handlers) => {
          page.receive = handlers.onMessage;
        }};
        global.readJson = r => r.json();
        global.setInterval = () => null;
        let resolved = false;
        global.apiFetch = async (url, options) => {
          if (options?.method === 'POST') {
            return {ok: false, status: 409, json: async () => ({detail: 'Brief closed'})};
          }
          const values = {
            me: {role: 'participant'}, 42: {state: 'active'}, responses: [],
            'inject-comments': [],
            injects: [1, 2].map(id => ({id, state: 'released', sequence_order: id})),
            progression: {resolutions: [
              {inject_id: 1, state: resolved ? 'resolved' : 'released'},
              {inject_id: 2, state: 'released'},
            ]},
          };
          return {ok: true, json: async () => values[url.split('/').pop()]};
        };
        require('./static/js/pages/exercises.js');
        async function open() {
          const view = components.participantView(42);
          await view.init();
          return view;
        }
        (async () => {
          const live = await open();
          const stale = await open();
          assert.equal(live.currentBriefId, 1);
          await live.receive({type: 'brief_resolved', payload: {inject_id: 1}});
          assert.equal(live.currentBriefId, 2);
          assert.equal(live.briefLabel(live.injects[0]), 'Completed brief');
          assert.deepEqual(live.submitted, {});
          await live.refreshTeamResolutions();
          assert.equal(live.currentBriefId, 2);
          resolved = true;
          const reloaded = await open();
          assert.equal(reloaded.currentBriefId, 2);
          assert.deepEqual(reloaded.submitted, {});
          stale.freeText[1] = 'Late attempt';
          await stale.submitResponse(stale.injects[0]);
          assert.equal(stale.currentBriefId, 2);
          assert.deepEqual(stale.submitted, {});

          const consoleView = components.facilitatorConsole(42);
          consoleView.injects = [{id: 1, state: 'released'}];
          consoleView.connectWs();
          for (const state of ['released', 'resolved']) {
            consoleView.receive({type: 'response_submitted', payload: {
              response: {inject_id: 1}, inject_state: state,
            }});
            assert.equal(consoleView.injects[0].state, state);
          }
        })().catch(err => { console.error(err); process.exitCode = 1; });
    """
    subprocess.run(["node", "-e", script], cwd=REPO_ROOT, check=True)
