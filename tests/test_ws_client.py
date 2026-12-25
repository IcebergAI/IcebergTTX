"""Exercise real browser components with a controllable socket and offline snapshots."""

import shutil
import subprocess
from pathlib import Path
from unittest import skipUnless

ROOT = Path(__file__).resolve().parents[1]
SETUP = """
    const assert = require('node:assert/strict');
    const pages = {}, data = {}, timers = new Map();
    global.window = global;
    global.location = { protocol: 'https:', host: 'example.test', pathname: '/' };
    global.localStorage = { getItem() {}, removeItem() {} };
    global.addEventListener = () => {};
    global.matchMedia = () => ({ addEventListener() {}, removeEventListener() {} });
    global.document = {
      cookie: "",
      addEventListener(name, callback) { if (name === 'alpine:init') callback(); },
      dispatchEvent() {},
    };
    global.CustomEvent = class {};
    global.Alpine = { data(name, factory) { pages[name] = factory; } };
    global.setTimeout = global.setInterval = (fn, delay) => { timers.set(fn, delay); return fn; };
    global.clearTimeout = global.clearInterval = fn => timers.delete(fn);
    global.WebSocket = class {
      close() {}
      frame(type, payload) { this.onmessage({ data: JSON.stringify({ type, payload }) }); }
    };
    global.fetch = async path => {
      const value = data[path.replace(/^[/]api/, '')] ?? [];
      return { ok: true, json: async () => value };
    };
    require('./static/js/app.js');
    global.apiFetch = DT.apiFetch;
    global.readJson = DT.readJson;
    for (const name of ['exercises', 'comms', 'report']) require('./static/js/pages/' + name);
"""


def run_client(script: str) -> None:
    subprocess.run(
        ["node", "-e", SETUP + "(async () => {" + script + "})().catch(e => {throw e})"],
        cwd=ROOT,
        check=True,
        timeout=10,
    )


@skipUnless(shutil.which("node"), "Node.js required")
def test_open_and_reconnect_refresh_without_clobbering_frames_or_drafts():
    run_client("""
        const page = pages.participantView(7);
        data['/exercises/7'] = { state: 'active' };
        await page.init();
        page.freeText[1] = 'unfinished';
        page.commentDraft[1] = 'question';
        page.selectedOption[1] = 'a';
        data['/exercises/7/injects'] = [{ id: 1, state: 'released', options: [{ id: 'a' }] }];
        await page.ws.onopen();
        assert.equal(page.currentBriefId, 1);
        assert.ok(page.hasValidSelectedOption(page.injects[0]));

        page.ws.onclose({ code: 1006 });
        page.reconnectTimeout();
        let finish;
        data['/exercises/7/injects'] = new Promise(resolve => { finish = resolve; });
        const pending = page.ws.onopen();
        const next = { id: 2, state: 'released' };
        page.ws.frame('inject_released', next);
        assert.ok(page.injects.some(i => i.id === 2));
        data['/exercises/7/injects'] = [next];
        data['/exercises/7/responses'] = [{ inject_id: 1 }];
        data['/exercises/7'] = { state: 'paused' };
        finish([]);
        await pending;
        assert.deepEqual(page.injects.map(i => i.id), [2]);
        assert.equal(page.submitted[1], true);
        assert.equal(page.exercise.state, 'paused');
        page.ws.frame('exercise_state_change', { transition_id: 21, new_state: 'active' });
        page.ws.frame('exercise_state_change', { transition_id: 20, new_state: 'paused' });
        assert.equal(page.exercise.state, 'active');
        page.ws.onclose({ code: 1012 });
        page.reconnectTimeout();
        data['/exercises/7'] = { state: 'active' };
        await page.ws.onopen();
        page.ws.frame('exercise_state_change', { transition_id: 20, new_state: 'paused' });
        assert.equal(page.exercise.state, 'active');
        page.ws.frame('exercise_state_change', { transition_id: 22, new_state: 'completed' });
        assert.equal(page.exercise.state, 'completed');
        assert.equal(page.freeText[1], 'unfinished');
        assert.equal(page.commentDraft[1], 'question');
        page.destroy();
        assert.equal(timers.size, 0);
    """)


@skipUnless(shutil.which("node"), "Node.js required")
def test_console_inbox_and_report_reconcile_on_open():
    run_client("""
        // Alpine assigns undeclared properties to an enclosing component.
        for (const scope of [pages.sidebarNav(), pages.facilitatorConsole(7),
            pages.participantView(7), pages.commsInbox(7), pages.afterActionReport(7)]) {
            for (const key of ['disconnectWs', 'wsTransition', 'wsAccessDenied']) {
                assert.ok(Object.hasOwn(scope, key), key);
            }
        }
        const consolePage = pages.facilitatorConsole(7);
        await consolePage.init();
        consolePage.scheduleDraft[1] = '15';
        data['/exercises/7/responses'] = [{ id: 8, assessment_id: 12 }];
        data['/exercises/7/responses/8/assessment'] = { id: 12 };
        data['/exercises/7/suggested-injects'] = [{ id: 3 }];
        await consolePage.ws.onopen();
        consolePage.ws.frame('response_submitted', { response: { id: 8 } });
        consolePage.ws.frame('inject_suggested', { id: 3 });
        assert.deepEqual(consolePage.responses.map(r => r.id), [8]);
        assert.deepEqual(consolePage.suggestedInjects.map(r => r.id), [3]);
        assert.equal(consolePage.scheduleDraft[1], '15');
        assert.equal(consolePage.assessments[8].id, 12);
        consolePage.destroy();

        const rail = pages.sidebarNav();
        data['/exercises'] = [{ id: 7, state: 'active' }];
        await rail.init();
        data['/exercises/7/communications/unread-count'] = { unread: 2 };
        await rail.ws.onopen();
        assert.equal(rail.unread, 2);
        rail.destroy();
        assert.ok(rail.listeners.signal.aborted);

        const inbox = pages.commsInbox(7);
        await inbox.init();
        inbox.compose.body = 'draft';
        data['/exercises/7/communications'] = [{ id: 9 }];
        await inbox.ws.onopen();
        assert.equal(inbox.comms[0].id, 9);
        assert.equal(inbox.compose.body, 'draft');
        inbox.destroy();

        const report = pages.afterActionReport(7);
        data['/exercises/7/report/summary'] = { summary: { summary_text: 'original' } };
        await report.init();
        report.summaryText = 'local edits';
        data['/exercises/7/report/summary'] = { summary: { summary_text: 'latest' } };
        await report.ws.onopen();
        assert.equal(report.summary.summary_text, 'latest');
        assert.equal(report.summaryText, 'local edits');
        report.destroy();
        assert.equal(timers.size, 0);
    """)


@skipUnless(shutil.which("node"), "Node.js required")
def test_retries_are_bounded_and_detached_sockets_cannot_publish():
    run_client("""
        const page = pages.commsInbox(7);
        await page.init();
        let finish;
        data['/exercises/7/communications'] = new Promise(resolve => { finish = resolve; });
        const stale = page.ws.onopen();
        const old = page.ws;
        Math.random = () => 0.5;
        for (const delay of [750, 1500, 3000, 6000, 12000, 22500, 22500]) {
          page.ws.onclose({ code: 1006 });
          assert.equal(timers.get(page.reconnectTimeout), delay);
          page.reconnectTimeout();
        }
        assert.equal(old.onmessage, null);
        data['/exercises/7/communications'] = [{ id: 10 }];
        await page.ws.onopen();
        finish([{ id: 1 }]);
        await stale;
        assert.equal(page.comms[0].id, 10);
        page.ws.onclose({ code: 4003 });
        assert.equal(page.wsAccessDenied, true);
        assert.equal(timers.size, 0);
        page.destroy();
        assert.equal(page.ws, null);

        const detached = pages.commsInbox(7);
        await detached.init();
        const ws = detached.ws;
        data['/exercises/7/communications'] = new Promise(resolve => { finish = resolve; });
        const pending = ws.onopen();
        detached.destroy();
        finish([{ id: 11 }]);
        await pending;
        assert.equal(detached.comms[0].id, 10);
        assert.equal(ws.onmessage, null);
        assert.equal(ws.onclose, null);
        assert.equal(timers.size, 0);
    """)


@skipUnless(shutil.which("node"), "Node.js required")
def test_reconnect_keeps_confirmed_inbox_receipt_and_refreshes_visibility():
    run_client("""
        const inbox = pages.commsInbox(7);
        inbox.$nextTick = () => {};
        const url = '/exercises/7/communications';
        const unread = { id: 9, is_read: false, read_at: null };
        const receipt = { ...unread, is_read: true, read_at: '2026-12-25T01:00:00+00:00' };
        data[url] = [unread, { id: 8 }];
        await inbox.init();
        await inbox.ws.onopen();
        inbox.ws.onclose({ code: 1006 });
        inbox.reconnectTimeout();

        let finish;
        data[url] = new Promise(resolve => { finish = resolve; });
        const pending = inbox.ws.onopen();
        data[url + '/9'] = unread;
        data[url + '/9/read'] = receipt;
        await inbox.open(unread);
        assert.deepEqual(inbox.selected, receipt);
        finish([{ id: 10 }, { ...unread, subject: 'refreshed' }]);
        await pending;
        assert.deepEqual(inbox.comms, [{ id: 10 }, { ...receipt, subject: 'refreshed' }]);
        assert.equal(inbox.selected, inbox.comms[1]);

        data[url] = [{ id: 10 }];
        await inbox.load();
        assert.equal(inbox.selected, null);
        assert.deepEqual(inbox.comms, [{ id: 10 }]);
        inbox.destroy();
    """)


def test_console_inject_creation_racing_reconnect():
    run_client("""
        const page = pages.facilitatorConsole(7);
        page.$refs = {};
        const path = '/exercises/7/injects';
        data[path] = [{ id: 1 }];
        await page.init();
        await page.ws.onopen();
        const reconnect = () => {
            page.ws.onclose({ code: 1006 });
            page.reconnectTimeout();
            return page.ws.onopen();
        };

        // The POST completes before a stale GET. Still accept other server changes.
        let finishRead;
        data[path] = new Promise(resolve => { finishRead = resolve; });
        const refresh = reconnect();
        page.newTitle = page.newContent = 'first';
        data[path] = { id: 3, state: 'pending' };
        await page.addInject();
        finishRead([{ id: 2 }]);
        await refresh;
        assert.deepEqual(page.injects.map(row => row.id), [2, 3]);

        // The server has already released the new inject before the POST body arrives.
        let finishPost;
        data[path] = new Promise(resolve => { finishPost = resolve; });
        page.newTitle = page.newContent = 'second';
        const creation = page.addInject();
        data[path] = [...page.injects, { id: 4, state: 'released' }];
        await reconnect();
        finishPost({ id: 4, state: 'pending' });
        await creation;
        assert.deepEqual(page.injects.map(row => row.id), [2, 3, 4]);
        assert.equal(page.injectById(4).state, 'released');
        page.destroy();
    """)
