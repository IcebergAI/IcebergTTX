"""Exercise the report component with synthetic fetches, socket events and a fake clock."""

import shutil
import subprocess
from pathlib import Path
from unittest import skipUnless


@skipUnless(shutil.which("node") is not None, "Node.js is required for report component tests")
def test_report_drafting_recovers_without_resubmission():
    script = """
        const assert = require('node:assert/strict');
        const timers = new Map();
        let serial = 0, posts = 0, checks = 0, socket;
        const old = { generated_at: '2026-01-01T12:00:00Z', summary_text: 'Saved' };
        const next = { generated_at: '2026-01-01T12:01:00Z', summary_text: 'New' };
        let state = { available: true, summary: old };
        let postResult = { ok: true };
        global.document = { addEventListener: (name, callback) => callback() };
        global.Alpine = { data: (name, factory) => { global.makeReport = factory; } };
        global.DT = { connectExerciseWs: (id, page, events) => { socket = events; } };
        global.setTimeout = fn => { timers.set(++serial, fn); return serial; };
        global.clearTimeout = id => timers.delete(id);
        global.confirm = () => false;
        global.readJson = async r => r?.ok ? r.json() : null;
        global.apiFetch = async (url, opts = {}) => {
            if (opts.method === 'POST') { posts++; return postResult; }
            if (opts.method === 'PATCH') {
                const saved = { ...state.summary, ...JSON.parse(opts.body), edited: true };
                return { ok: true, json: async () => saved };
            }
            if (url.endsWith('/summary')) {
                checks++;
                return { ok: true, json: async () => state };
            }
            return { ok: true, json: async () => ({}) };
        };
        require('./static/js/pages/report.js');

        (async () => {
            const page = makeReport(1);
            await page.init();
            await page.draftSummary();
            await page.draftSummary();
            assert.equal(posts, 1);
            await socket.onOpen(() => true);
            assert.equal(page.summaryDrafting, true, 'same generation is not completion');
            page.summaryText = '';
            const before = checks;
            await timers.get(page.draftTimeout)();
            assert.equal(checks, before + 1);
            assert.equal(timers.size, 0);
            assert.equal(page.summaryDrafting, false);
            assert.match(page.draftNotice, /still be running/);
            assert.equal(page.summaryText, '');
            await page.draftSummary();
            assert.equal(posts, 1, 'no new request without confirmation');

            global.confirm = () => true;
            await page.draftSummary();
            assert.equal(posts, 2);
            state = { available: true, summary: next };
            await timers.get(page.draftTimeout)();
            assert.equal(page.summaryDrafting, false);
            assert.equal(page.summary, next);
            assert.equal(page.summaryText, '', 'keep edits when the socket event was lost');
            assert.equal(page.draftNotice, '');

            await page.draftSummary();
            const late = timers.get(page.draftTimeout)();
            page.summaryText = 'Unsaved edit';
            const latest = { generated_at: '2026-01-01T12:02:00Z', summary_text: 'Latest' };
            socket.onMessage({ type: 'summary_ready', payload: latest });
            await late;
            assert.equal(page.summary, latest);
            assert.equal(page.summaryText, 'Unsaved edit');
            assert.equal(page.draftNotice, '');
            assert.equal(timers.size, 0);

            await page.draftSummary();
            state = { available: true, summary: old };
            await socket.onOpen(() => true);
            assert.equal(page.summaryDrafting, true, 'older generation is not completion');
            assert.equal(page.summary, latest);
            state = { available: true, summary: {
                generated_at: '2026-01-01T12:03:00Z', summary_text: 'Reconnected',
            } };
            await socket.onOpen(() => true);
            assert.equal(page.summaryDrafting, false);
            assert.equal(page.summaryText, 'Unsaved edit');
            assert.equal(timers.size, 0);

            postResult = { ok: false, status: 409 };
            await page.draftSummary();
            assert.equal(page.available, false);
            assert.equal(page.summaryDrafting, false);
            assert.equal(page.summaryText, 'Unsaved edit');
            assert.equal(timers.size, 0);

            postResult = { ok: true };
            const other = makeReport(2);
            await other.init();
            other.summaryText = 'Facilitator revision';
            await other.saveSummary();
            socket.onMessage({
                type: 'summary_ready', payload: { ...state.summary, edited: false },
            });
            assert.equal(other.summary.edited, true);
            assert.equal(other.summaryText, 'Facilitator revision');

            const requests = posts;
            const prompts = [];
            global.confirm = message => { prompts.push(message); return prompts.length > 1; };
            await other.draftSummary();
            assert.equal(posts, requests, 'cancelling a redraft sends no request');
            assert.equal(other.draftTimeout, null);
            assert.match(prompts[0], /replace your saved edits/);
            await other.draftSummary();
            await timers.get(other.draftTimeout)();  // Status still returns the unedited draft.
            assert.equal(other.summaryText, 'Facilitator revision');
            await other.draftSummary();
            assert.equal(prompts.length, 3, 'one combined confirmation per attempt');
            assert.match(prompts[2], /still be running/);
            assert.match(prompts[2], /replace your saved edits/);
            assert.equal(posts, requests + 2);
            other.destroy();
            assert.equal(timers.size, 0);
        })().catch(err => { console.error(err); process.exitCode = 1; });
    """
    subprocess.run(["node", "-e", script], cwd=Path(__file__).resolve().parents[1], check=True)
