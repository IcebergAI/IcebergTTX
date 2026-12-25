"""Exercise soft navigation while Alpine page initialisation is still awaiting data."""

import shutil
import subprocess
from pathlib import Path
from unittest import skipUnless


@skipUnless(shutil.which("node") is not None, "Node.js is required for the page lifecycle test")
def test_detached_pages_do_not_restart_live_resources():
    script = """
        const assert = require('node:assert/strict');
        const pages = {};
        const timers = new Set();
        let connections = 0;
        global.document = { addEventListener: (name, callback) => callback() };
        global.Alpine = { data: (name, factory) => { pages[name] = factory; } };
        global.DT = { connectExerciseWs: () => { connections++; } };
        global.window = {
            matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
        };
        global.setInterval = global.setTimeout = fn => { timers.add(fn); return fn; };
        global.clearInterval = global.clearTimeout = fn => timers.delete(fn);
        for (const file of ['exercises', 'comms', 'report']) {
            require('./static/js/pages/' + file + '.js');
        }

        async function check(name, action, expectedTimers) {
            let resume;
            const pending = new Promise(resolve => { resume = resolve; });
            global.apiFetch = () => pending;
            global.readJson = response => response.json();
            const page = pages[name](1);
            connections = 0;
            const loading = page[action]();
            page.destroy();
            resume({ ok: true, json: async () => [] });
            await loading;
            // A late state transition can also ask the console to restart its clock.
            if (name === 'facilitatorConsole') page._startClock();
            assert.equal(timers.size, 0, name + ' created a timer after teardown');
            assert.equal(connections, 0, name + ' connected after teardown');

            const live = pages[name](1);
            await live[action]();
            assert.equal(connections, action === 'init' ? 1 : 0, name);
            assert.equal(timers.size, expectedTimers, name);
            live.destroy();
            assert.equal(timers.size, 0, name + ' left timers running');
        }

        (async () => {
            await check('participantView', 'init', 1);
            await check('facilitatorConsole', 'init', 1);
            await check('commsInbox', 'init', 0);
            await check('afterActionReport', 'init', 0);
            await check('afterActionReport', 'saveSummary', 1);
        })().catch(err => { console.error(err); process.exitCode = 1; });
    """
    subprocess.run(["node", "-e", script], cwd=Path(__file__).resolve().parents[1], check=True)
