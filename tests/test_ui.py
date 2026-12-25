"""Run against a dedicated dev server using a disposable test database.

Set DATABASE_URL_OVERRIDE_FOR_TESTS to the server's database URL, then run:
  ICEBERG_TTX_UI_BASE=http://127.0.0.1:8765 pytest -n0 tests/test_ui.py -v
Add --headed to watch the browser.
"""
import json
import os
import re
from contextlib import closing

import pytest

BASE = os.environ.get("ICEBERG_TTX_UI_BASE", "").rstrip("/")
if not BASE:
    pytest.skip("Set ICEBERG_TTX_UI_BASE to run the browser suite", allow_module_level=True)

pytestmark = pytest.mark.usefixtures("seed_playwright_users")

sync_api = pytest.importorskip("playwright.sync_api")
Browser = sync_api.Browser
Page = sync_api.Page
expect = sync_api.expect


# ── Helpers ───────────────────────────────────────────────────────────────────

def login(page: Page, email: str, password: str = "password1234") -> None:
    try:
        page.evaluate(
            "() => { localStorage.removeItem('dt_token');"
            " localStorage.removeItem('dt_view_role');"
            " localStorage.removeItem('dt_view_team'); }"
        )
    except Exception:
        pass
    # Stop authenticated-page work before invalidating its cookie. Otherwise a
    # late API 401 can redirect this page to /login while the explicit login
    # navigation below is starting, which Chromium reports as ERR_ABORTED (#219).
    page.goto("about:blank")
    page.context.clear_cookies()
    page.goto(f"{BASE}/login")
    page.fill("input[type=email]", email)
    page.fill("input[type=password]", password)
    page.click("button[type=submit]")
    page.wait_for_url(f"{BASE}/dashboard", timeout=8000)


def login_facilitator(page: Page) -> None:
    login(page, "facilitator@deep.test")


def login_participant(page: Page) -> None:
    login(page, "participant@deep.test")


def _api_url(path: str) -> str:
    """All JSON API endpoints live under /api/."""
    return f"{BASE}/api{path}" if not path.startswith("/api") else f"{BASE}{path}"


def api_post(page: Page, path: str, body: dict | None = None) -> dict:
    r = page.request.post(
        _api_url(path),
        headers={"Content-Type": "application/json", "Origin": BASE},
        data=json.dumps(body or {}),
    )
    return r


def api_get(page: Page, path: str) -> dict:
    return page.request.get(_api_url(path))


def _make_scenario(page: Page) -> int:
    scenario_def = {
        "schema_version": "1.0",
        "title": "UI Test Scenario",
        "description": "Created by Playwright test",
        "participant_teams": [{"id": "it_ops", "label": "IT Ops"}],
        "injects": [
            {
                "id": "inject_01",
                "title": "Initial Alert",
                "content": "Systems compromised. What do you do?",
                "target_teams": ["it_ops"],
                "options": [{"id": "opt_a", "label": "Isolate", "next_inject_id": "inject_02"}],
                "free_text_response": True,
                "sequence_order": 1,
            },
            {
                "id": "inject_02",
                "title": "Containment",
                "content": "Systems isolated. Next steps?",
                "target_teams": ["it_ops"],
                "options": [],
                "free_text_response": True,
                "sequence_order": 2,
            },
        ],
        "start_inject_id": "inject_01",
    }
    r = api_post(page, "/scenarios/import", {"definition": scenario_def})
    assert r.status == 201, r.text()
    return r.json()["id"]


def _make_exercise(page: Page, scenario_id: int, title: str = "UI Test Exercise") -> int:
    r = api_post(page, "/exercises", {"scenario_id": scenario_id, "title": title})
    assert r.status == 201, r.text()
    return r.json()["id"]


def _enrol_participant(page: Page, exercise_id: int, email: str = "participant@deep.test") -> None:
    users_r = api_get(page, "/users")
    assert users_r.status == 200, users_r.text()
    participant = next(u for u in users_r.json() if u["email"] == email)
    enrol_r = api_post(page, f"/exercises/{exercise_id}/members", {"user_id": participant["id"]})
    assert enrol_r.status == 201, enrol_r.text()


# ── Auth ──────────────────────────────────────────────────────────────────────

def test_login_page_renders(page: Page):
    page.goto(f"{BASE}/login")
    expect(page.locator("input[type=email]")).to_be_visible()
    expect(page.locator("input[type=password]")).to_be_visible()
    expect(page.locator("button[type=submit]")).to_be_visible()
    expect(page.locator("h1")).to_contain_text("Sign in")


def test_login_wrong_password_shows_error(page: Page):
    page.goto(f"{BASE}/login")
    page.fill("input[type=email]", "facilitator@deep.test")
    page.fill("input[type=password]", "wrongpassword")
    page.click("button[type=submit]")
    # Error message appears, no redirect
    expect(page.locator("[x-show=error]")).to_be_visible(timeout=5000)
    expect(page).not_to_have_url(f"{BASE}/dashboard")


def test_login_facilitator_redirects_to_dashboard(page: Page):
    login_facilitator(page)
    expect(page).to_have_url(f"{BASE}/dashboard")
    expect(page.locator("h1")).to_contain_text("Home")


def test_sign_out_returns_to_login(page: Page):
    login_facilitator(page)
    sign_out = page.get_by_role("button", name="Sign out")
    expect(sign_out).to_be_visible(timeout=5000)
    sign_out.click()
    page.wait_for_url(f"{BASE}/login", timeout=8000)
    expect(page.locator("h1")).to_contain_text("Sign in")
    page.goto(f"{BASE}/dashboard")
    expect(page).to_have_url(f"{BASE}/login")


def test_unauthenticated_redirect_to_login(page: Page):
    page.goto(f"{BASE}/dashboard")
    expect(page).to_have_url(f"{BASE}/login")


def test_register_page_renders(page: Page):
    page.goto(f"{BASE}/register")
    expect(page.locator("input[type=email]")).to_be_visible()
    expect(page.locator("input[type=password]")).to_be_visible()
    expect(page.locator("h1")).to_contain_text("Create account")


# ── Dashboard ─────────────────────────────────────────────────────────────────

def test_dashboard_shows_for_facilitator(page: Page):
    login_facilitator(page)
    expect(page.locator("h1")).to_contain_text("Home")


def test_dashboard_shows_for_participant(page: Page):
    login_participant(page)
    expect(page.locator("h1")).to_contain_text("Home")


# ── Scenarios ─────────────────────────────────────────────────────────────────

def test_scenarios_list_page_renders(page: Page):
    login_facilitator(page)
    page.goto(f"{BASE}/scenarios")
    expect(page.locator("body")).not_to_contain_text("Internal Server Error")
    expect(page.locator("body")).not_to_contain_text("500")


def test_scenario_new_page_renders(page: Page):
    login_facilitator(page)
    page.goto(f"{BASE}/scenarios/new")
    expect(page.locator("body")).not_to_contain_text("Internal Server Error")
    expect(page.get_by_test_id("scenario-builder")).to_be_visible()
    expect(page.get_by_test_id("scenario-outline")).to_contain_text("Scenario brief")
    expect(page.get_by_test_id("scenario-readiness")).to_contain_text("Readiness")


def test_scenario_detail_page_renders(page: Page):
    login_facilitator(page)
    scenario_id = _make_scenario(page)
    page.goto(f"{BASE}/scenarios/{scenario_id}")
    expect(page.locator("body")).not_to_contain_text("Internal Server Error")


def test_scenario_editor_preserves_branch_targets(page: Page):
    login_facilitator(page)
    scenario_id = _make_scenario(page)
    page.goto(f"{BASE}/scenarios/{scenario_id}/edit")

    page.get_by_test_id("scenario-outline").get_by_text("Initial Alert").click()
    first_branch_select = page.get_by_test_id("option-next")
    expect(first_branch_select).to_have_value("inject_02")
    page.get_by_test_id("scenario-save-bottom").click()
    expect(page.get_by_text("Saved successfully.")).to_be_visible(timeout=5000)

    scenario_r = api_get(page, f"/scenarios/{scenario_id}")
    assert scenario_r.status == 200, scenario_r.text()
    options = scenario_r.json()["definition"]["injects"][0]["options"]
    assert options[0]["next_inject_id"] == "inject_02"


def test_scenario_time_survives_early_release(page: Page):
    login_facilitator(page)
    scenario_id = _make_scenario(page)
    page.goto(f"{BASE}/scenarios/{scenario_id}/edit")
    first = page.get_by_test_id("scenario-outline").get_by_text("Initial Alert")
    first.click()
    story = page.get_by_test_id("inject-scenario-minutes")
    release = page.get_by_test_id("inject-release-minutes")
    story.fill("180")
    release.fill("20")
    expect(page.get_by_test_id("inject-scenario-preview")).to_have_text("Scenario T+3h")
    expect(page.get_by_test_id("inject-release-preview")).to_have_text("Auto-release at 20 min")
    page.get_by_test_id("scenario-save-top").click()
    expect(page.locator("#scenario-form-success")).to_have_text("Saved successfully.")
    page.reload()
    first.click()
    expect(story).to_have_value("180")
    expect(release).to_have_value("20")

    exercise_id = _make_exercise(page, scenario_id)
    _enrol_participant(page, exercise_id)
    path = f"/exercises/{exercise_id}"
    assert api_post(page, f"{path}/start").ok
    page.goto(f"{BASE}{path}/facilitate")
    row = page.get_by_test_id("facilitator-pane-injects").locator(".node").filter(
        has_text="Initial Alert"
    )
    expect(row.get_by_title("Auto-releases at 20 min")).to_be_visible()
    expect(row.get_by_text("Scenario T+3h", exact=True)).to_be_visible()
    with page.expect_response(_api_url(f"{path}/injects/*/release")) as response:
        row.get_by_role("button", name="Release", exact=True).click()
    assert response.value.ok
    live = response.value.json()
    assert live["scenario_time_offset_minutes"] == 180
    assert live["released_at"]
    # Format the recorded release in the browser's locale, independent of the test host.
    wall_time = page.evaluate(
        "iso => new Date(iso).toLocaleTimeString([], {hour: '2-digit', minute: '2-digit'})",
        live["released_at"],
    )
    expect(row.get_by_text(f"live {wall_time}", exact=True)).to_be_visible()
    expect(row.get_by_text("Scenario T+3h", exact=True)).to_be_visible()

    login_participant(page)
    page.goto(f"{BASE}{path}/participate")
    brief = page.locator("article.briefing").filter(has_text="Initial Alert")
    expect(brief.get_by_text("Scenario T+3h", exact=True)).to_be_visible()
    expect(brief.get_by_text(wall_time)).to_be_visible()


def test_scenario_editing_follows_the_first_revision(page: Page):
    login_facilitator(page)
    original = _make_scenario(page)
    _make_exercise(page, original)
    page.goto(f"{BASE}/scenarios/{original}/edit")
    title = page.get_by_test_id("scenario-title")
    expect(title).to_have_value("UI Test Scenario")
    title.fill("Second run")
    page.get_by_test_id("scenario-save-top").click()
    expect(page.locator("#scenario-form-success")).to_contain_text("new revision")
    revision = int(page.url.split("/")[-2])
    assert revision != original
    title.fill("Revised title")
    page.get_by_test_id("scenario-save-top").click()
    expect(page.locator("#scenario-form-success")).to_have_text("Saved successfully.")
    page.reload()
    expect(title).to_have_value("Revised title")
    initial = api_get(page, f"/scenarios/{original}").json()
    assert initial["definition"]["title"] == "UI Test Scenario"


def test_scenario_save_reports_validation_errors_and_allows_retry(page: Page):
    login_facilitator(page)
    scenario = _make_scenario(page)
    page.goto(f"{BASE}/scenarios/{scenario}/edit")
    title = page.get_by_test_id("scenario-title")
    expect(title).to_have_value("UI Test Scenario")
    title.fill("Keep my draft")
    page.route(
        f"**/api/scenarios/{scenario}",
        lambda route: route.fulfill(
            status=422,
            json={"detail": [{"loc": ["body", "title"], "msg": "Invalid title"}]},
        ),
        times=1,
    )
    save = page.get_by_test_id("scenario-save-top")
    save.click()
    expect(page.locator("#scenario-form-error")).to_have_text("title: Invalid title")
    expect(title).to_have_value("Keep my draft")
    save.click()
    expect(page.locator("#scenario-form-success")).to_have_text("Saved successfully.")
    expect(page.locator("#scenario-form-error")).to_be_hidden()


def test_scenario_removal_and_option_validation(page: Page):
    login_facilitator(page)
    scenario = _make_scenario(page)
    page.goto(f"{BASE}/scenarios/{scenario}/edit")
    outline = page.get_by_test_id("scenario-outline")
    outline.get_by_text("Containment").click()
    title = page.get_by_test_id("inject-title")
    title.fill("Updated containment")
    remove = page.get_by_test_id("remove-inject")
    page.once("dialog", lambda dialog: dialog.dismiss())
    remove.click()
    expect(title).to_have_value("Updated containment")
    outline.get_by_text("Initial Alert").click()
    expect(page.get_by_test_id("option-next")).to_have_value("inject_02")
    outline.get_by_text("Updated containment").click()
    page.once("dialog", lambda dialog: dialog.accept())
    remove.click()
    expect(page.get_by_test_id("inject-outline-row")).to_have_count(1)
    expect(page.get_by_test_id("option-next")).not_to_have_value("inject_02")
    page.get_by_test_id("add-branch-option").click()
    option = page.get_by_test_id("option-id").last
    option.fill("Opt A")
    option.blur()
    expect(option).to_have_value("opt_a")
    expect(page.get_by_test_id("scenario-readiness")).to_contain_text("duplicate option ID")
    expect(page.get_by_test_id("scenario-save-top")).to_be_disabled()


def test_long_scenario_keeps_selected_inject_in_view(page: Page):
    login_facilitator(page)
    definition = {
        "title": "Long exercise",
        "start_inject_id": "step-1",
        "injects": [
            {"id": f"step-{i}", "title": f"Step {i}", "content": "Check in.", "sequence_order": i}
            for i in range(1, 41)
        ],
    }
    response = api_post(page, "/scenarios/import", {"definition": definition})
    assert response.status == 201
    page.set_viewport_size({"width": 1440, "height": 830})
    page.goto(f"{BASE}/scenarios/{response.json()['id']}/edit")
    rows = page.get_by_test_id("inject-outline-row")
    expect(rows).to_have_count(40)
    rows.last.click()
    expect(page.get_by_test_id("inject-id")).to_have_value("step-40")
    expect(page.get_by_test_id("inject-title")).to_be_in_viewport()
    expect(page.get_by_test_id("scenario-save-top")).to_be_in_viewport()
    assert page.get_by_test_id("scenario-outline").evaluate("el => el.scrollTop > 0")
    page.set_viewport_size({"width": 390, "height": 844})
    rows.first.click()
    expect(page.get_by_test_id("inject-id")).to_have_value("step-1")
    expect(page.get_by_test_id("inject-title")).to_be_in_viewport()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_scenario_builder_creates_structured_scenario(page: Page):
    login_facilitator(page)
    page.goto(f"{BASE}/scenarios/new")

    page.get_by_test_id("scenario-title").fill("Ops Builder Scenario")
    page.get_by_test_id("scenario-description").fill(
        "A full authoring flow created in the builder."
    )
    page.get_by_test_id("scenario-author").fill("Exercise Design Team")
    page.get_by_test_id("scenario-duration").fill("60")
    page.get_by_test_id("scenario-tags").fill("cyber, resilience")
    page.get_by_test_id("scenario-debrief").fill("Review branch quality and role coordination.")

    page.get_by_test_id("nav-teams").click()
    page.get_by_test_id("add-team").click()
    page.get_by_test_id("team-id").fill("it_ops")
    page.get_by_test_id("team-label").fill("IT Operations")

    page.get_by_test_id("scenario-outline").get_by_text("Untitled inject").click()
    page.get_by_test_id("inject-title").fill("Initial Alert")
    page.get_by_test_id("inject-content").fill("Service desk reports a suspicious outage.")
    page.get_by_test_id("inject-target-team").check()
    # Enter each digit separately so re-rendering at -0 cannot silently drop the sign.
    page.get_by_test_id("inject-scenario-minutes").press_sequentially("-05")
    expect(page.get_by_test_id("inject-scenario-preview")).to_have_text("Scenario T-5m")

    page.get_by_test_id("scenario-outline").get_by_role("button", name="+ Add").click()
    page.get_by_test_id("inject-title").fill("Containment Decision")
    page.get_by_test_id("inject-content").fill("The team must choose a containment path.")

    page.get_by_test_id("scenario-outline").get_by_text("Initial Alert").click()
    page.get_by_test_id("add-branch-option").click()
    page.get_by_test_id("option-label").fill("Escalate to incident command")
    page.get_by_test_id("option-next").select_option("inject_02")
    page.get_by_test_id("add-expected-action").click()
    page.get_by_test_id("expected-action").fill("Notify the incident commander")

    expect(page.get_by_test_id("scenario-readiness")).to_contain_text("Scenario can be saved")
    page.get_by_test_id("scenario-save-bottom").click()
    page.wait_for_url(re.compile(rf"{BASE}/scenarios/\d+$"), timeout=8000)

    scenario_id = int(page.url.rstrip("/").split("/")[-1])
    scenario_r = api_get(page, f"/scenarios/{scenario_id}")
    assert scenario_r.status == 200, scenario_r.text()
    definition = scenario_r.json()["definition"]
    assert definition["metadata"]["author"] == "Exercise Design Team"
    assert definition["metadata"]["estimated_duration_minutes"] == 60
    assert definition["participant_teams"] == [{"id": "it_ops", "label": "IT Operations"}]
    assert definition["injects"][0]["sequence_order"] == 1
    assert definition["injects"][1]["sequence_order"] == 2
    assert definition["injects"][0]["target_teams"] == ["it_ops"]
    assert definition["injects"][0]["options"][0]["next_inject_id"] == "inject_02"
    assert definition["injects"][0]["expected_actions"] == ["Notify the incident commander"]
    assert definition["injects"][0]["scenario_time_offset_minutes"] == -5


def test_scenario_editor_preserves_hidden_triggered_communications(page: Page):
    login_facilitator(page)
    scenario_def = {
        "schema_version": "1.0",
        "title": "Triggered Comms Scenario",
        "description": "Preserve hidden comm definitions.",
        "participant_teams": [{"id": "it_ops", "label": "IT Ops"}],
        "injects": [
            {
                "id": "inject_01",
                "title": "Initial Alert",
                "content": "A message should be scheduled on release.",
                "target_teams": ["it_ops"],
                "options": [],
                "free_text_response": True,
                "sequence_order": 1,
                "triggers_communications": [
                    {
                        "external_entity": "Media desk",
                        "direction": "inbound",
                        "subject": "Request for comment",
                        "body": "Can you confirm the incident?",
                        "delay_after_release_seconds": 2,
                    }
                ],
            }
        ],
        "start_inject_id": "inject_01",
    }
    r = api_post(page, "/scenarios/import", {"definition": scenario_def})
    assert r.status == 201, r.text()
    scenario_id = r.json()["id"]

    page.goto(f"{BASE}/scenarios/{scenario_id}/edit")
    page.get_by_test_id("scenario-save-bottom").click()
    expect(page.get_by_text("Saved successfully.")).to_be_visible(timeout=5000)

    scenario_r = api_get(page, f"/scenarios/{scenario_id}")
    assert scenario_r.status == 200, scenario_r.text()
    trigger = scenario_r.json()["definition"]["injects"][0]["triggers_communications"][0]
    assert trigger["external_entity"] == "Media desk"
    assert trigger["delay_after_release_seconds"] == 2


# ── Exercises ─────────────────────────────────────────────────────────────────

def test_exercises_list_page_renders(page: Page):
    login_facilitator(page)
    page.goto(f"{BASE}/exercises")
    expect(page.locator("body")).not_to_contain_text("Internal Server Error")


def test_shared_exercise_clock_math_handles_active_paused_and_completed(page: Page):
    login_facilitator(page)
    values = page.evaluate(
        """() => {
          const started_at = '2026-01-01T00:00:00Z';
          return {
            active: DT.uiHelpers.exerciseElapsedSeconds({
              started_at, state: 'active', accumulated_pause_seconds: 120,
            }, Date.parse('2026-01-01T00:10:00Z')),
            paused: DT.uiHelpers.exerciseElapsedSeconds({
              started_at, state: 'paused', paused_at: '2026-01-01T00:05:00Z',
              accumulated_pause_seconds: 60,
            }),
            completed: DT.uiHelpers.exerciseElapsedSeconds({
              started_at, state: 'completed', ended_at: '2026-01-01T00:20:00Z',
              accumulated_pause_seconds: 180,
            }),
          };
        }"""
    )
    assert values == {"active": 480, "paused": 240, "completed": 1020}


def test_arbitrary_team_ids_receive_stable_shared_scents(page: Page):
    login_facilitator(page)
    classes = page.evaluate(
        """() => ({
          known: DT.uiHelpers.teamColor('it_ops'),
          finance: DT.uiHelpers.teamColor('finance'),
          financeAgain: DT.uiHelpers.teamColor('finance'),
          board: DT.uiHelpers.teamColor('board'),
          missing: DT.uiHelpers.teamColor(''),
        })"""
    )
    assert classes["known"] == "team-itops"
    assert classes["finance"].startswith("team-scent-")
    assert classes["finance"] == classes["financeAgain"]
    assert classes["board"].startswith("team-scent-")
    assert classes["missing"] == ""

    rendered = page.evaluate(
        """({ scent }) => {
          const pill = document.createElement('span');
          pill.className = `pill ${scent}`;
          const label = document.createElement('span');
          label.className = `team-label ${scent}`;
          const shared = document.createElement('span');
          shared.className = 'team-label';
          const muted = document.createElement('span');
          muted.className = 'text-muted';
          document.body.append(pill, label, shared, muted);
          const result = {
            pillInk: getComputedStyle(pill).color,
            labelInk: getComputedStyle(label).color,
            pillFill: getComputedStyle(pill).backgroundColor,
            sharedInk: getComputedStyle(shared).color,
            mutedInk: getComputedStyle(muted).color,
          };
          pill.remove();
          label.remove();
          shared.remove();
          muted.remove();
          return result;
        }""",
        {"scent": classes["finance"]},
    )
    assert rendered["pillInk"] == rendered["labelInk"]
    assert rendered["pillFill"] != "rgba(0, 0, 0, 0)"
    assert rendered["sharedInk"] == rendered["mutedInk"]
    assert rendered["sharedInk"] != rendered["labelInk"]


def test_facilitator_console_renders(page: Page):
    login_facilitator(page)
    scenario_id = _make_scenario(page)
    exercise_id = _make_exercise(page, scenario_id)
    api_post(page, f"/exercises/{exercise_id}/start")

    page.goto(f"{BASE}/exercises/{exercise_id}/facilitate")
    expect(page.locator("body")).not_to_contain_text("Internal Server Error")
    expect(page.locator("body")).to_contain_text("Injects")


def test_console_schedule_freeze_and_runtime_retry(page: Page):
    login_facilitator(page)
    exercise_id = _make_exercise(page, _make_scenario(page))
    path = f"/exercises/{exercise_id}"
    page.goto(f"{BASE}{path}/facilitate")
    rows = page.get_by_test_id("facilitator-pane-injects").locator(".node")
    seeded = rows.filter(has_text="Initial Alert")
    clock = "Schedule an automatic release"
    seeded.get_by_role("button", name=clock).click()
    seeded.get_by_role("spinbutton").fill("30")
    seeded.get_by_role("button", name="Set", exact=True).click()
    expect(seeded.get_by_role("button", name="Clear")).to_be_visible()
    page.get_by_role("button", name="Start", exact=True).click()
    expect(seeded.get_by_text("Schedule fixed at launch")).to_be_visible()
    expect(seeded.get_by_role("button", name=clock)).to_be_hidden()
    expect(seeded.get_by_role("button", name="Clear")).to_be_hidden()
    expect(seeded.get_by_role("button", name="Release", exact=True)).to_be_enabled()

    created = api_post(page, f"{path}/injects", {"title": "Runtime update", "content": "News"})
    assert created.status == 201
    page.reload()
    runtime = rows.filter(has_text="Runtime update")
    runtime.get_by_role("button", name=clock).click()
    minutes = runtime.get_by_role("spinbutton")
    minutes.fill("45")
    schedule_url = _api_url(f"{path}/injects/{created.json()['id']}/schedule")
    page.route(
        schedule_url,
        lambda route: route.fulfill(status=409, json={"detail": "Schedule conflict"}),
        times=1,
    )
    save = runtime.get_by_role("button", name="Set", exact=True)
    save.click()
    expect(runtime.get_by_role("alert")).to_contain_text("Schedule conflict")
    expect(minutes).to_have_value("45")
    expect(minutes).to_be_editable()
    with page.expect_response(schedule_url) as retry:
        save.click()
    assert retry.value.ok
    assert retry.value.json()["release_offset_minutes"] == 45
    clear = runtime.get_by_role("button", name="Clear")
    expect(clear).to_be_visible()
    expect(runtime.get_by_role("alert")).to_be_hidden()
    with page.expect_response(schedule_url) as cleared:
        clear.click()
    assert cleared.value.ok
    assert cleared.value.json()["release_offset_minutes"] is None
    expect(clear).to_be_hidden()


def test_launch_survives_real_commits_with_migration_triggers(page: Page):
    """The live UI server runs the full Alembic schema, including deferred triggers."""
    login_facilitator(page)
    exercise_id = _make_exercise(page, _make_scenario(page))
    path = f"/exercises/{exercise_id}"
    digest = None
    for action, expected in (
        ("start", "active"),
        ("pause", "paused"),
        ("resume", "active"),
        ("complete", "completed"),
    ):
        response = api_post(page, f"{path}/{action}")
        assert response.status == 200, action
        stored = api_get(page, path)
        assert stored.status == 200, action
        data = stored.json()
        assert data["state"] == expected
        assert data["launch_provenance"] == "exact"
        if action == "start":
            digest = data["launch_snapshot_digest"]
            assert isinstance(digest, str) and len(digest) == 64
        assert data["launch_snapshot_digest"] == digest


def test_console_navigation_and_live_rail_after_pause(page: Page):
    login_facilitator(page)
    exercise_id = _make_exercise(page, _make_scenario(page))
    assert api_post(page, f"/exercises/{exercise_id}/start").ok
    page.evaluate(f"document.cookie = 'dt_current_exercise={exercise_id}; path=/'")
    page.goto(f"{BASE}/dashboard")
    console = f"/exercises/{exercise_id}/facilitate"
    link = page.locator(f'.rail-live-main[href="{console}"]')
    expect(page.locator(".topbar")).to_be_visible()
    link.click()
    page.wait_for_url(f"{BASE}{console}")
    expect(page.locator(".topbar")).to_have_count(0)
    page.locator('.rail-link[href="/dashboard"]').click()
    page.wait_for_url(f"{BASE}/dashboard")
    expect(page.locator(".topbar")).to_be_visible()
    expect(link).to_be_visible()
    page.wait_for_function("document.querySelector('.app')._x_dataStack[0].wsConnected")
    assert api_post(page, f"/exercises/{exercise_id}/pause").ok
    expect(link).to_have_count(0)


def test_late_navigation_cannot_replace_back_destination(page: Page):
    login_facilitator(page)
    page.locator('.rail-link[href="/scenarios"]').click()
    page.wait_for_url(f"{BASE}/scenarios")
    page.evaluate(
        """async () => {
          const original = window.fetch;
          let release;
          window.fetch = (url, options) => String(url).endsWith('/exercises')
            && options?.headers?.Accept?.includes('text/html')
            ? new Promise(resolve => { release = resolve; })
            : original(url, options);
          try {
            const pending = softNavigate('/exercises');
            const back = new Promise(resolve =>
              document.addEventListener('dt:soft-navigated', resolve, {once: true}));
            history.back();
            await back;
            release(new Response('<header class="topbar"></header><main>Late page</main>', {
              headers: {'Content-Type': 'text/html'},
            }));
            await pending;
          } finally {
            window.fetch = original;
          }
        }"""
    )
    expect(page).to_have_url(f"{BASE}/dashboard")
    expect(page.locator(".crumb-leaf")).to_have_text("Command center")


@pytest.mark.parametrize("width", [320, 390])
def test_mobile_runtime_scenario_time_create_edit_and_clear(page: Page, width: int):
    page.set_viewport_size({"width": width, "height": 844})
    login_facilitator(page)
    exercise_id = _make_exercise(page, _make_scenario(page))
    path = f"/exercises/{exercise_id}"
    page.goto(f"{BASE}{path}/facilitate")
    page.get_by_role("button", name="Start", exact=True).click()
    pane = page.get_by_test_id("facilitator-pane-injects")
    pane.get_by_role("button", name="+ Ad-hoc inject").click()
    pane.get_by_placeholder("Title…").fill("Earlier call")
    pane.get_by_placeholder("Content…").fill("The caller left a message.")
    pane.locator('[name="scenario_time_offset_minutes"]').fill("-65")
    create_url = _api_url(f"{path}/injects")
    with page.expect_response(
        lambda r: r.url == create_url and r.request.method == "POST"
    ) as created:
        pane.get_by_role("button", name="Add", exact=True).click()
    assert created.value.status == 201
    inject = created.value.json()
    assert inject["state"] == "pending" and inject["scenario_time_offset_minutes"] == -65
    row = pane.locator(".node").filter(has_text="Earlier call")
    expect(row.get_by_text("Scenario T-1h 05m", exact=True)).to_be_visible()
    row.get_by_text("Edit scenario time", exact=True).click()
    minutes = row.locator('[name="minutes"]')
    expect(minutes).to_have_value("-65")
    assert pane.evaluate("el => el.scrollWidth <= el.clientWidth")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

    # A second facilitator tab can only learn about these edits from live frames.
    observer = page.context.new_page()
    observer.goto(f"{BASE}{path}/facilitate")
    other = observer.get_by_test_id("facilitator-pane-injects").locator(".node").filter(
        has_text="Earlier call"
    )
    expect(other.get_by_text("Scenario T-1h 05m", exact=True)).to_be_visible()
    url = _api_url(f"{path}/injects/{inject['id']}/scenario-time")
    for value in (0, None):
        minutes.fill("" if value is None else str(value))
        with page.expect_response(url) as saved:
            row.get_by_role("button", name="Save", exact=True).click()
        assert saved.value.ok
        updated = saved.value.json()
        assert updated.get("scenario_time_offset_minutes") == value
        assert updated["release_offset_minutes"] is None
        for view in (row, other):
            if value is None:
                expect(view).to_be_visible()
                expect(view.get_by_text(re.compile(r"^Scenario T"))).to_have_count(0)
            else:
                expect(view.get_by_text("Scenario T+0m", exact=True)).to_be_visible()
    observer.close()


def test_console_and_navigation_process_the_same_transition_independently(page: Page):
    login_facilitator(page)
    eid = _make_exercise(page, _make_scenario(page))
    assert api_post(page, f"/exercises/{eid}/start").ok
    page.evaluate(f"document.cookie = 'dt_current_exercise={eid}; path=/'")
    page.goto(f"{BASE}/exercises/{eid}/facilitate")
    page.wait_for_function(
        """() => ['.app', '.fac-console'].every(
            s => document.querySelector(s)?._x_dataStack?.[0]?.wsConnected)"""
    )

    # Both real sockets subscribe to this exercise. Deliver the same transition
    # to the navigation first, then ensure closing the console leaves it connected.
    result = page.get_by_test_id("facilitator-console").evaluate(
        """el => {
            const nav = document.querySelector('.app')._x_dataStack[0];
            const screen = el._x_dataStack[0];
            const socket = nav.ws, close = nav.disconnectWs;
            const before = nav.exercisesRequestGeneration;
            const data = JSON.stringify({type: 'exercise_state_change',
              exercise_id: nav.wsExerciseId, payload: {transition_id: 901, new_state: 'paused'}});
            for (const target of [nav, screen]) {
              target.ws.dispatchEvent(new MessageEvent('message', {data}));
            }
            screen.disconnectWs?.();
            return [screen.exercise.state, screen.ws === null, nav.ws === socket,
                    nav.disconnectWs === close, socket.readyState === WebSocket.OPEN,
                    nav.exercisesRequestGeneration - before];
        }"""
    )
    assert result == ["paused", True, True, True, True, 1]


def test_reconnect_snapshot_preserves_saved_scenario_time(page: Page):
    login_facilitator(page)
    path = f"/exercises/{_make_exercise(page, _make_scenario(page))}"
    assert api_post(page, f"{path}/start").ok
    created = api_post(
        page,
        f"{path}/injects",
        {
            "title": "Earlier call",
            "content": "Message",
            "scenario_time_offset_minutes": -65,
        },
    )
    assert created.status == 201
    page.goto(f"{BASE}{path}/facilitate")
    rows = page.get_by_test_id("facilitator-pane-injects").locator(".node")
    row = rows.filter(has_text="Earlier call")
    expect(row.get_by_text("Scenario T-1h 05m", exact=True)).to_be_visible()

    # Isolate the reconnect read from socket echoes. A second row known only to the
    # server proves the console still consumes the rest of the delayed snapshot.
    console = page.get_by_test_id("facilitator-console")
    page.wait_for_function("() => !!document.querySelector('.fac-console')._x_dataStack[0].ws")
    console.evaluate("el => el._x_dataStack[0].disconnectWs()")
    assert api_post(page, f"{path}/injects", {"title": "New notice", "content": "Update"}).ok
    refresh = console.evaluate_handle(
        """async (el, path) => {
          const original = window.fetch;
          let release, captured;
          const gate = new Promise(resolve => { release = resolve; });
          window.fetch = (url, options) => {
            const response = original(url, options);
            if (url !== path) return response;
            captured = response;
            return gate.then(() => response);
          };
          try {
            const pending = el._x_dataStack[0].load();
            const snapshot = await (await captured).clone().json();
            return {snapshot, finish() { release(); return pending; }};
          } finally {
            window.fetch = original;
          }
        }""",
        f"/api{path}/injects",
    )
    stale = refresh.evaluate("r => r.snapshot.find(i => i.title === 'Earlier call')")
    assert stale["scenario_time_offset_minutes"] == -65
    notice = rows.filter(has_text="New notice")
    expect(notice).to_have_count(0)
    row.get_by_text("Edit scenario time", exact=True).click()
    minutes = row.locator('[name="minutes"]')
    minutes.fill("0")
    url = _api_url(f"{path}/injects/{created.json()['id']}/scenario-time")
    with page.expect_response(url) as saved:
        row.get_by_role("button", name="Save", exact=True).click()
    assert saved.value.ok
    label = row.get_by_text("Scenario T+0m", exact=True)
    expect(label).to_be_visible()
    refresh.evaluate("r => r.finish()")
    expect(notice).to_be_visible()
    expect(label).to_be_visible()
    expect(minutes).to_have_value("0")


@pytest.mark.parametrize(
    ("endpoint", "field", "first"),
    [
        ("scenario-time", "scenario_time_offset_minutes", 0),
        ("schedule", "release_offset_minutes", 45),
    ],
)
def test_delayed_time_patch_keeps_newer_socket_edit(
    page: Page, endpoint: str, field: str, first: int
):
    login_facilitator(page)
    path = f"/exercises/{_make_exercise(page, _make_scenario(page))}"
    assert api_post(page, f"{path}/start").ok
    created = api_post(page, f"{path}/injects", {"title": "Later call", "content": "Update"})
    assert created.status == 201 and created.json()["state"] == "pending"
    inject_id = created.json()["id"]
    url = _api_url(f"{path}/injects/{inject_id}/{endpoint}")
    page.goto(f"{BASE}{path}/facilitate")
    page.wait_for_function(
        "() => document.querySelector('.fac-console')?._x_dataStack?.[0]?.wsConnected"
    )
    row = (
        page.get_by_test_id("facilitator-pane-injects")
        .locator(".node")
        .filter(has_text="Later call")
    )
    if endpoint == "scenario-time":
        row.get_by_text("Edit scenario time", exact=True).click()
        row.locator('[name="minutes"]').fill(str(first))
        save = row.get_by_role("button", name="Save", exact=True)
        earlier = row.get_by_text("Scenario T+0m", exact=True)
        newer = row.get_by_text("Scenario T+30m", exact=True)
    else:
        row.get_by_role("button", name="Schedule an automatic release").click()
        row.get_by_label("Release at").fill(str(first))
        save = row.get_by_role("button", name="Set", exact=True)
        earlier = row.get_by_title("Auto-releases at 45 min")
        newer = row.get_by_title("Auto-releases at 30 min")

    # Delay only the first HTTP acknowledgement. Both socket updates arrive normally.
    gate = page.evaluate_handle(
        """target => {
          const original = window.fetch;
          let release;
          const held = new Promise(resolve => { release = resolve; });
          window.fetch = async (url, options) => {
            const response = await original(url, options);
            if (options?.method === 'PATCH' && new URL(url, location.href).href === target) {
              await held;
            }
            return response;
          };
          return () => { window.fetch = original; release(); };
        }""",
        url,
    )
    try:
        with page.expect_response(url) as committed:
            save.click()
        assert committed.value.ok and committed.value.json()[field] == first
        expect(save).to_be_disabled()
        expect(earlier).to_be_visible()
        changed = page.request.patch(url, headers={"Origin": BASE}, data={field: 30})
        assert changed.ok and changed.json()["state"] == "pending"
        expect(newer).to_be_visible()
    finally:
        gate.evaluate("release => release()")
    expect(save).to_be_enabled()
    expect(newer).to_be_visible()
    expect(row.get_by_role("button", name="Release", exact=True)).to_be_enabled()


def test_facilitator_console_mobile_panes_are_reachable_without_overflow(page: Page):
    """The phone layout exposes each console pane without a page-wide x-scroll (#135)."""
    page.set_viewport_size({"width": 390, "height": 844})
    login_facilitator(page)
    scenario_id = _make_scenario(page)
    exercise_id = _make_exercise(page, scenario_id, title="Mobile Console Exercise")
    api_post(page, f"/exercises/{exercise_id}/start")

    page.goto(f"{BASE}/exercises/{exercise_id}/facilitate")
    expect(page.locator('[x-text="exTitle"]')).to_have_text("Mobile Console Exercise")

    console = page.get_by_test_id("facilitator-console")
    expect(console).to_be_visible()
    assert page.evaluate(
        "document.documentElement.scrollWidth <= document.documentElement.clientWidth"
    )
    assert console.evaluate("el => el.scrollWidth <= el.clientWidth")

    injects = page.get_by_test_id("facilitator-pane-injects")
    responses = page.get_by_test_id("facilitator-pane-responses")
    ops = page.get_by_test_id("facilitator-pane-ops")
    expect(injects).to_be_visible()
    expect(responses).to_be_hidden()
    expect(ops).to_be_hidden()

    page.get_by_test_id("facilitator-tab-responses").click()
    expect(injects).to_be_hidden()
    expect(responses).to_be_visible()
    expect(responses.get_by_role("heading", name="Responses")).to_be_visible()

    page.get_by_test_id("facilitator-tab-ops").click()
    expect(responses).to_be_hidden()
    expect(ops).to_be_visible()
    expect(ops.get_by_text("Participants", exact=True)).to_be_visible()

    # The new mobile command and tab controls must remain fully inside the viewport.
    assert console.evaluate(
        """el => [...el.querySelectorAll(
          '.fac-console__ticker a, .fac-console__ticker button, .fac-console__mobile-nav button'
        )].filter(node => node.getClientRects().length).every(node => {
          const rect = node.getBoundingClientRect();
          return rect.left >= 0 && rect.right <= document.documentElement.clientWidth;
        })"""
    )

    for width in (320, 390, 768):
        page.set_viewport_size({"width": width, "height": 844})
        page.wait_for_timeout(50)
        assert page.evaluate(
            "document.documentElement.scrollWidth <= document.documentElement.clientWidth"
        )
        assert console.evaluate("el => el.scrollWidth <= el.clientWidth")


def test_mobile_shell_opens_navigation_and_reaches_settings(page: Page):
    """Phone navigation keeps the route visible while preserving all destinations (#137)."""
    page.set_viewport_size({"width": 390, "height": 844})
    login_facilitator(page)

    shell = page.get_by_test_id("mobile-shell")
    expect(shell).to_be_visible()
    menu = page.get_by_role("button", name="Open navigation")
    menu.click()
    nav = page.locator("#primary-navigation")
    expect(nav).to_be_visible()
    close = page.get_by_role("button", name="Close navigation")
    expect(close).to_be_focused()
    expect(nav).to_have_attribute("aria-modal", "true")
    expect(page.locator("[data-app-content]")).to_have_attribute("inert", "")

    page.keyboard.press("Shift+Tab")
    expect(page.get_by_role("button", name="Sign out")).to_be_focused()
    page.keyboard.press("Tab")
    expect(close).to_be_focused()
    page.keyboard.press("Escape")
    expect(nav).to_be_hidden()
    expect(menu).to_be_focused()
    expect(page.locator("[data-app-content]")).not_to_have_attribute("inert", "")

    menu.click()
    page.get_by_role("link", name="Settings").click()
    page.wait_for_url(f"{BASE}/settings", timeout=8000)
    expect(page.locator("h1")).to_contain_text("Settings")


def test_communications_mobile_list_reader_navigation(page: Page):
    """Phone users get one usable comms pane at a time and can return with focus (#202)."""
    page.set_viewport_size({"width": 390, "height": 844})
    login_facilitator(page)
    scenario_id = _make_scenario(page)
    exercise_id = _make_exercise(page, scenario_id, title="Mobile communications")
    api_post(page, f"/exercises/{exercise_id}/start")
    created = api_post(
        page,
        f"/exercises/{exercise_id}/communications/inject",
        {
            "external_entity": "Press office",
            "subject": "Mobile reader proof",
            "body": "This message must remain readable at phone widths.",
            "visible_to_teams": ["it_ops"],
        },
    )
    assert created.status == 201, created.text()

    page.goto(f"{BASE}/exercises/{exercise_id}/communications")
    layout = page.get_by_test_id("communications-layout")
    list_pane = page.get_by_test_id("communications-list-pane")
    reader_pane = page.get_by_test_id("communications-reader-pane")
    expect(list_pane).to_be_visible()
    expect(reader_pane).to_be_hidden()

    row = list_pane.locator('[data-comm-id]').filter(has_text="Mobile reader proof")
    row.click()
    expect(list_pane).to_be_hidden()
    expect(reader_pane).to_be_visible()
    expect(
        reader_pane.get_by_text("This message must remain readable at phone widths.")
    ).to_be_visible()

    back = reader_pane.get_by_role("button", name="Back to messages")
    expect(back).to_be_focused()
    back.click()
    expect(list_pane).to_be_visible()
    expect(reader_pane).to_be_hidden()
    expect(row).to_be_focused()

    for width in (320, 390, 760):
        page.set_viewport_size({"width": width, "height": 844})
        page.wait_for_timeout(50)
        assert page.evaluate(
            "document.documentElement.scrollWidth <= document.documentElement.clientWidth"
        )
        pane_width = list_pane.evaluate("el => el.getBoundingClientRect().width")
        layout_width = layout.evaluate("el => el.getBoundingClientRect().width")
        assert pane_width >= layout_width - 1
        _assert_visible_control_geometry(page, 44)


def _assert_visible_control_geometry(page: Page, minimum: int) -> None:
    """Verify the visible shared controls meet the touch-target baseline."""
    undersized = page.evaluate(
        """minimum => [...document.querySelectorAll(
          'button, a.btn, .rail-link, .rail-live-main, .rail-live-opt, .rail-logout, '
          + 'input:not([type=checkbox]):not([type=radio]):not([type=range]), '
          + 'select, textarea, summary, '
          + '[role=button], [role=tab]'
        )].filter(node => {
          const style = getComputedStyle(node);
          const rect = node.getBoundingClientRect();
          const denseDesktop = minimum === 40 && (
            node.matches('[data-dense-control]')
            || node.matches('.is-dense .fac-console__ticker .btn')
          );
          return style.display !== 'none' && style.visibility !== 'hidden' && rect.width > 0
            && rect.height > 0 && !denseDesktop
            && (rect.width < minimum || rect.height < minimum);
        }).map(node => ({
          tag: node.tagName, text: node.textContent.trim().slice(0, 48),
          width: node.getBoundingClientRect().width, height: node.getBoundingClientRect().height,
        }))""",
        minimum,
    )
    assert not undersized, undersized


def test_touch_target_geometry_across_core_routes(page: Page):
    """Shared controls remain at least 40px desktop / 44px on a phone (#151)."""
    login_facilitator(page)
    scenario_id = _make_scenario(page)
    exercise_id = _make_exercise(page, scenario_id, title="Touch target exercise")
    _enrol_participant(page, exercise_id)
    api_post(page, f"/exercises/{exercise_id}/start")
    first_inject = api_get(page, f"/exercises/{exercise_id}/injects").json()[0]
    api_post(page, f"/exercises/{exercise_id}/injects/{first_inject['id']}/release")

    desktop_routes = [
        "/dashboard",
        f"/exercises/{exercise_id}/facilitate",
        f"/scenarios/{scenario_id}/edit",
        "/settings",
        "/admin/users",
    ]
    page.set_viewport_size({"width": 1440, "height": 1000})
    for route in desktop_routes:
        page.goto(f"{BASE}{route}")
        expect(page.locator("body")).not_to_contain_text("Internal Server Error")
        _assert_visible_control_geometry(page, 40)
        assert page.evaluate(
            "document.documentElement.scrollWidth <= document.documentElement.clientWidth"
        )

    # A real phone interaction: changing facilitator panes is the primary live
    # exercise navigation. Check every specified responsive boundary.
    for width, minimum in ((320, 44), (390, 44), (768, 40)):
        page.set_viewport_size({"width": width, "height": 844})
        page.goto(f"{BASE}/exercises/{exercise_id}/facilitate")
        page.get_by_test_id("facilitator-tab-responses").click()
        expect(page.get_by_test_id("facilitator-pane-responses")).to_be_visible()
        _assert_visible_control_geometry(page, minimum)
        assert page.evaluate(
            "document.documentElement.scrollWidth <= document.documentElement.clientWidth"
        )

    # Comms and settings are core phone surfaces too; neither may silently
    # squeeze an internal pane while the document itself remains overflow-free.
    page.set_viewport_size({"width": 390, "height": 844})
    for route in (f"/exercises/{exercise_id}/communications", "/settings"):
        page.goto(f"{BASE}{route}")
        _assert_visible_control_geometry(page, 44)
        assert page.evaluate(
            "document.documentElement.scrollWidth <= document.documentElement.clientWidth"
        )

    # The participant response controls are a separate touch-first surface and
    # must meet the same 44px phone baseline.
    page.set_viewport_size({"width": 390, "height": 844})
    login_participant(page)
    page.goto(f"{BASE}/exercises/{exercise_id}/participate")
    expect(page.locator("body")).to_contain_text("Initial Alert")
    _assert_visible_control_geometry(page, 44)
    assert page.evaluate(
        "document.documentElement.scrollWidth <= document.documentElement.clientWidth"
    )


def test_facilitator_console_desktop_preserves_split_panes(page: Page):
    page.set_viewport_size({"width": 1440, "height": 1000})
    login_facilitator(page)
    scenario_id = _make_scenario(page)
    exercise_id = _make_exercise(page, scenario_id, title="Desktop Console Exercise")
    api_post(page, f"/exercises/{exercise_id}/start")

    page.goto(f"{BASE}/exercises/{exercise_id}/facilitate")
    expect(page.locator('[x-text="exTitle"]')).to_have_text("Desktop Console Exercise")
    expect(page.locator(".fac-console__mobile-nav")).to_be_hidden()

    ticker_heights = page.locator(".fac-console__ticker .btn:visible").evaluate_all(
        "nodes => nodes.map(node => node.getBoundingClientRect().height)"
    )
    release_heights = page.locator("[data-dense-control]:visible").evaluate_all(
        "nodes => nodes.map(node => node.getBoundingClientRect().height)"
    )
    assert ticker_heights and all(height == 34 for height in ticker_heights)
    assert release_heights and all(height == 28 for height in release_heights)

    # The 761–1120 responsive rule must not make density global. Prove the
    # same controls return to the shared 40px floor without the opt-in class.
    console = page.get_by_test_id("facilitator-console")
    page.set_viewport_size({"width": 900, "height": 1000})
    console.evaluate("node => node.classList.remove('is-dense')")
    non_dense_heights = page.locator(".fac-console__actions > .btn:visible").evaluate_all(
        "nodes => nodes.map(node => node.getBoundingClientRect().height)"
    )
    assert non_dense_heights and all(height >= 40 for height in non_dense_heights)
    console.evaluate("node => node.classList.add('is-dense')")
    page.set_viewport_size({"width": 1440, "height": 1000})

    injects = page.get_by_test_id("facilitator-pane-injects")
    responses = page.get_by_test_id("facilitator-pane-responses")
    ops = page.get_by_test_id("facilitator-pane-ops")
    expect(injects).to_be_visible()
    expect(responses).to_be_visible()
    expect(ops).to_be_hidden()

    page.get_by_role("button", name="Ops panel").click()
    expect(ops).to_be_visible()
    injects_rect = injects.bounding_box()
    responses_rect = responses.bounding_box()
    ops_rect = ops.bounding_box()
    assert injects_rect is not None and responses_rect is not None and ops_rect is not None
    assert injects_rect["x"] + injects_rect["width"] <= responses_rect["x"] + 1
    assert responses_rect["x"] + responses_rect["width"] <= ops_rect["x"] + 1
    assert page.evaluate(
        "document.documentElement.scrollWidth <= document.documentElement.clientWidth"
    )


def test_participant_view_renders(page: Page):
    login_facilitator(page)
    scenario_id = _make_scenario(page)
    exercise_id = _make_exercise(page, scenario_id)
    _enrol_participant(page, exercise_id)
    api_post(page, f"/exercises/{exercise_id}/start")

    login_participant(page)
    page.goto(f"{BASE}/exercises/{exercise_id}/participate")
    expect(page.locator("body")).not_to_contain_text("Internal Server Error")


# ── End-to-end inject flow ────────────────────────────────────────────────────

def test_facilitator_releases_inject_visible_to_participant(page: Page, browser: Browser):
    """Facilitator releases inject → participant page shows inject title."""
    login_facilitator(page)
    scenario_id = _make_scenario(page)
    exercise_id = _make_exercise(page, scenario_id)
    _enrol_participant(page, exercise_id)
    api_post(page, f"/exercises/{exercise_id}/start")

    # Release the first pending inject via API
    injects_r = api_get(page, f"/exercises/{exercise_id}/injects")
    pending = next(i for i in injects_r.json() if i["state"] == "pending")
    api_post(page, f"/exercises/{exercise_id}/injects/{pending['id']}/release")

    # Participant view in a separate browser context
    ctx = browser.new_context()
    p = ctx.new_page()
    login(p, "participant@deep.test")
    p.goto(f"{BASE}/exercises/{exercise_id}/participate")

    # The released inject should be visible (loaded on page init)
    expect(p.locator("body")).to_contain_text("Initial Alert", timeout=6000)
    ctx.close()


@pytest.mark.parametrize("offline", [False, True], ids=["live", "reconnect"])
def test_teammate_advances_after_first_response(page: Page, browser: Browser, offline: bool):
    """A second team member can answer the next brief without reloading (#347, #348)."""
    login_facilitator(page)
    exercise_id = _make_exercise(page, _make_scenario(page))
    path = f"/exercises/{exercise_id}"
    email = f"teammate-{exercise_id}@deep.test"
    registered = api_post(page, "/auth/register", {
        "email": email, "display_name": "Test teammate", "team": "it_ops",
        "password": "password1234",
    })
    assert registered.status == 201, registered.text()
    _enrol_participant(page, exercise_id)
    _enrol_participant(page, exercise_id, email)
    assert api_post(page, f"{path}/start").ok
    ids = {i["scenario_node_id"]: i["id"] for i in api_get(page, f"{path}/injects").json()}
    first, second = ids["inject_01"], ids["inject_02"]
    assert api_post(page, f"{path}/injects/{first}/release").ok

    with (
        closing(browser.new_context()) as sender_ctx,
        closing(browser.new_context()) as peer_ctx,
    ):
        sender, peer = sender_ctx.new_page(), peer_ctx.new_page()
        login_participant(sender)
        login(peer, email)
        for view in (sender, peer):
            view.goto(f"{BASE}{path}/participate")
            expect(view.get_by_text("Connected", exact=True)).to_be_visible()
            expect(view.locator(f"#resp_{first}")).to_be_editable()

        if offline:
            peer_ctx.set_offline(True)
            # Offline emulation can leave an established WebSocket open.
            peer.locator('[x-data^="participantView"]').evaluate(
                "el => el._x_dataStack[0].ws?.close()"
            )
            expect(peer.get_by_text("Disconnected", exact=True)).to_be_visible()

        sender.get_by_role("radio", name="Isolate").check()
        sender.locator(f"#resp_{first}").fill("Review the initial alert.")
        sender.get_by_role("button", name="Submit response").click()
        expect(sender.get_by_text("You submitted a response")).to_be_visible()
        if not offline:
            expect(peer.locator(f"#resp_{first}")).to_have_count(0)
        assert api_post(page, f"{path}/injects/{second}/release").ok
        if offline:
            expect(peer.locator(f"#resp_{second}")).to_have_count(0)
            peer_ctx.set_offline(False)
            expect(peer.get_by_text("Connected", exact=True)).to_be_visible(timeout=12000)

        expect(peer.locator(f"#resp_{second}")).to_be_editable()
        expect(peer.locator(f"#resp_{first}")).to_have_count(0)
        expect(peer.get_by_text("You submitted a response")).to_have_count(0)


# ── Communications ────────────────────────────────────────────────────────────

def test_communications_inbox_renders(page: Page):
    login_facilitator(page)
    scenario_id = _make_scenario(page)
    exercise_id = _make_exercise(page, scenario_id)
    api_post(page, f"/exercises/{exercise_id}/start")

    page.goto(f"{BASE}/exercises/{exercise_id}/communications")
    expect(page.locator("body")).not_to_contain_text("Internal Server Error")


def test_unread_badge_updates_when_message_arrives_outside_inbox(page: Page):
    login_facilitator(page)
    scenario_id = _make_scenario(page)
    exercise_id = _make_exercise(page, scenario_id)
    api_post(page, f"/exercises/{exercise_id}/start")
    page.evaluate(f"document.cookie = 'dt_current_exercise={exercise_id}; path=/'")

    # Reload a non-inbox route so the persistent shell selects the new active
    # exercise and subscribes before the inbound message is injected.
    page.goto(f"{BASE}/dashboard")
    expect(page.get_by_text("Live · EX-", exact=False).first).to_be_visible()
    page.wait_for_function(
        "document.querySelector('.app')?._x_dataStack?.[0]?.wsConnected === true"
    )
    expect(page.get_by_test_id("unread-comms-badge")).to_have_count(0)

    injected = api_post(
        page,
        f"/exercises/{exercise_id}/communications/inject",
        {"external_entity": "NCSC", "subject": "Live advisory", "body": "Act now"},
    )
    assert injected.status == 201, injected.text()
    expect(page.get_by_test_id("unread-comms-badge")).to_have_text("1", timeout=6000)


def test_unread_badge_ignores_superseded_count_response(page: Page):
    login_facilitator(page)
    scenario_id = _make_scenario(page)
    exercise_id = _make_exercise(page, scenario_id)
    api_post(page, f"/exercises/{exercise_id}/start")
    page.evaluate(f"document.cookie = 'dt_current_exercise={exercise_id}; path=/'")
    page.goto(f"{BASE}/dashboard")
    expect(page.get_by_text("Live · EX-", exact=False).first).to_be_visible()

    unread = page.evaluate(
        """async () => {
          const nav = document.querySelector('.app')._x_dataStack[0];
          // The socket's onOpen can finish its exercise refresh between our
          // replies and request a third count. Live updates are tested above.
          nav.disconnectWs?.();
          const originalFetch = window.fetch;
          const pending = [];
          window.fetch = (url, options) => {
            if (String(url).includes('/communications/unread-count')) {
              return new Promise(resolve => pending.push(resolve));
            }
            return originalFetch(url, options);
          };
          try {
            const stale = nav.refreshUnread();
            const current = nav.refreshUnread();
            pending[1](new Response(JSON.stringify({unread: 7}), {
              status: 200, headers: {'Content-Type': 'application/json'},
            }));
            await current;
            pending[0](new Response(JSON.stringify({unread: 2}), {
              status: 200, headers: {'Content-Type': 'application/json'},
            }));
            await stale;
            return nav.unread;
          } finally {
            window.fetch = originalFetch;
          }
        }"""
    )
    assert unread == 7


def test_general_settings_save_on_phone_without_page_overflow(page: Page):
    page.set_viewport_size({"width": 390, "height": 844})
    login_facilitator(page)
    page.goto(f"{BASE}/admin/settings")

    expiry = page.locator("#token-expiry")
    expect(expiry).to_be_visible()
    original = int(expiry.input_value())
    updated = 123 if original != 123 else 124
    expiry.fill(str(updated))
    page.get_by_role("button", name="Save general settings").click()
    expect(page.get_by_role("status")).to_have_text("General settings saved.")
    response = api_get(page, "/general/settings")
    assert response.status == 200
    assert response.json()["access_token_expire_minutes"] == updated
    assert page.evaluate(
        "document.documentElement.scrollWidth <= document.documentElement.clientWidth"
    )

    # Leave the shared rendered test server as it was for later UI tests.
    expiry.fill(str(original))
    page.get_by_role("button", name="Save general settings").click()
    expect(page.get_by_role("status")).to_have_text("General settings saved.")


def test_llm_settings_save_disabled_policy_on_phone(page: Page):
    page.set_viewport_size({"width": 390, "height": 844})
    login_facilitator(page)
    page.goto(f"{BASE}/admin/llm")

    provider = page.locator("#llm-provider")
    expect(provider).to_be_visible()
    provider.select_option("none")
    page.get_by_role("button", name="Save AI settings").click()
    expect(page.get_by_role("status")).to_have_text("AI settings saved.")
    assert page.evaluate(
        "document.documentElement.scrollWidth <= document.documentElement.clientWidth"
    )

    # The UI CI environment intentionally has no provider key, so disabled is
    # the safe state to leave on its shared rendered test server.
    assert provider.input_value() == "none"


def test_oidc_settings_save_on_phone_without_page_overflow(page: Page):
    page.set_viewport_size({"width": 390, "height": 844})
    login_facilitator(page)
    page.goto(f"{BASE}/admin/oidc")

    mode = page.locator("#auth-mode")
    expect(mode).to_be_visible()
    page.get_by_role("button", name="Save SSO settings").click()
    expect(page.get_by_role("status")).to_have_text("SSO settings saved.")
    assert page.evaluate(
        "document.documentElement.scrollWidth <= document.documentElement.clientWidth"
    )


def test_effective_config_filters_redacted_settings_on_phone(page: Page):
    page.set_viewport_size({"width": 390, "height": 844})
    login_facilitator(page)
    page.goto(f"{BASE}/admin/config")

    expect(page.get_by_role("heading", name="Effective configuration")).to_be_visible()
    expect(page.get_by_text("Process and runtime configuration checks pass.")).to_be_visible()
    search = page.get_by_placeholder("Filter settings")
    search.fill("registration_enabled")
    expect(page.get_by_test_id("config-row")).to_have_count(1)
    expect(page.get_by_text("registration_enabled", exact=True)).to_be_visible()
    assert page.evaluate(
        "document.documentElement.scrollWidth <= document.documentElement.clientWidth"
    )


def test_reset_password_dialog_traps_and_restores_focus(page: Page):
    login_facilitator(page)
    page.goto(f"{BASE}/admin/users")
    trigger = page.get_by_role("button", name="Reset password").first
    expect(trigger).to_be_visible()
    trigger.click()

    dialog = page.get_by_role("dialog", name="Reset password")
    expect(dialog).to_be_visible()
    password = page.locator("#reset-password-input")
    expect(password).to_be_focused()
    expect(page.locator("section").first).to_have_attribute("inert", "")
    page.keyboard.press("Shift+Tab")
    expect(dialog.get_by_role("button", name="Cancel")).to_be_focused()
    page.keyboard.press("Tab")
    expect(password).to_be_focused()
    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    expect(trigger).to_be_focused()


def test_admin_sees_disabled_invite_with_email_setup_route(page: Page):
    login_facilitator(page)
    page.goto(f"{BASE}/admin/users")

    invite = page.get_by_role("button", name="Invite participant")
    expect(invite).to_be_visible()
    expect(invite).to_be_disabled()
    expect(page.locator("#invite-disabled-reason")).to_contain_text(
        "Email is not configured"
    )
    setup = page.get_by_role("link", name="set it up in Admin → Email")
    expect(setup).to_have_attribute("href", "/admin/email")
    setup.click()
    expect(page).to_have_url(f"{BASE}/admin/email")


def test_communication_dialog_traps_and_restores_focus(page: Page):
    login_facilitator(page)
    scenario_id = _make_scenario(page)
    exercise_id = _make_exercise(page, scenario_id)
    api_post(page, f"/exercises/{exercise_id}/start")
    page.goto(f"{BASE}/exercises/{exercise_id}/communications")

    trigger = page.get_by_role("button", name="Inject inbound").first
    trigger.click()
    dialog = page.get_by_role("dialog", name="Inject inbound message")
    expect(dialog).to_be_visible()
    first_input = page.locator("#compose-from")
    expect(first_input).to_be_focused()
    page.keyboard.press("Shift+Tab")
    expect(dialog.get_by_role("button", name="Cancel")).to_be_focused()
    page.keyboard.press("Tab")
    expect(first_input).to_be_focused()
    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    expect(trigger).to_be_focused()


def test_non_member_participate_page_shows_error_not_blank_shell(page: Page):
    """A participant outside the roster used to get a permanently blank page —
    no exercise, no spinner, no message (#269)."""
    login_facilitator(page)
    scenario_id = _make_scenario(page)
    # No enrolment: the seeded participant is NOT a member of this exercise.
    exercise_id = _make_exercise(page, scenario_id, title="Members Only Exercise")
    api_post(page, f"/exercises/{exercise_id}/start")

    login_participant(page)
    page.goto(f"{BASE}/exercises/{exercise_id}/participate")
    expect(page.locator("body")).to_contain_text("Exercise unavailable")
    expect(page.locator("body")).to_contain_text("not a member of this exercise")
    expect(page.get_by_role("link", name="Back to dashboard")).to_be_visible()


def test_debrief_action_through_retest_and_report(page: Page):
    """A saved observation becomes owned work, then a separately validated retest."""
    login_facilitator(page)
    scenario = _make_scenario(page)
    source = _make_exercise(page, scenario, "Escalation review")
    _enrol_participant(page, source)
    retest = _make_exercise(page, scenario, "Escalation retest")
    for run in (source, retest):
        for step in ("start", "complete"):
            assert api_post(page, f"/exercises/{run}/{step}").ok

    def button(name: str):
        return page.get_by_role("button", name=name, exact=True)

    def save():
        button("Save action").click()
        expect(button("Save action")).to_be_hidden()

    observation = "The escalation list was missing a backup contact."
    title = "Publish backup contacts"
    evidence = "Runbook revision 7 lists both contacts."
    outcome = "The backup acknowledged the escalation within two minutes."
    page.set_viewport_size({"width": 320, "height": 720})
    page.goto(f"{BASE}/exercises/{source}/review")
    page.get_by_placeholder("What did you observe?").fill(observation)
    button("Save notes").click()
    button("Action from notes").click()
    expect(page.get_by_label("Notes excerpt")).to_have_value(observation)
    expect(page.get_by_label("Notes excerpt")).to_be_focused()
    register = page.get_by_role("region", name="Improvement actions")
    assert register.evaluate("el => el.scrollWidth <= el.clientWidth")
    page.get_by_label("Action title").fill(title)
    page.get_by_label("Owner").select_option(label="Test Participant")
    page.get_by_label("Due date").fill("2000-01-01")
    page.get_by_label("Priority").select_option("high")
    button("Create action").click()
    expect(page.get_by_text("Action created.", exact=True)).to_be_visible()

    button("Overdue").click()
    expect(button("Edit action")).to_be_visible()
    button("Blocked").click()
    expect(button("Edit action")).to_be_hidden()
    button("All").click()
    button("Edit action").click()
    expect(page.locator("#action-owner option:checked")).to_have_text("Test Participant")
    page.get_by_label("Status", exact=True).select_option("in_progress")
    page.get_by_label("Blocker").fill("Waiting for review")
    save()
    button("Blocked").click()
    card = page.locator("article").filter(has_text=title)
    expect(card).to_contain_text("Waiting for review")
    button("Edit action").click()
    page.get_by_label("Blocker").fill("")
    page.get_by_label("Evidence").fill(evidence)
    page.get_by_label("Status", exact=True).select_option("closed")
    save()
    for view in ("Blocked", "Overdue"):
        button(view).click()
        expect(button("Edit action")).to_be_hidden()
    button("All").click()
    button("Edit action").click()
    expect(page.get_by_label("Status", exact=True)).to_have_value("closed")
    page.get_by_label("Status", exact=True).select_option("validated")
    page.get_by_label("Retest exercise").select_option(str(retest))
    page.get_by_label("Retest outcome").fill(outcome)
    save()

    button("Edit action").click()
    expect(page.get_by_label("Retest exercise")).to_have_value(str(retest))
    page.get_by_role("form", name="Improvement action").get_by_role("button", name="Cancel").click()

    page.get_by_role("link", name="Report ↗", exact=True).click()
    expect(page.get_by_role("heading", name="Validated (1)")).to_be_visible()
    card = page.locator(".report-page article").filter(has_text=title)
    expect(card).to_be_visible()
    for detail in ("Test Participant", observation, evidence, f"Retest EX-{retest}", outcome):
        expect(card).to_contain_text(detail)

    assert page.locator(".report-page").evaluate("el => el.scrollWidth <= el.clientWidth")
    page.emulate_media(media="print")
    expect(card).to_contain_text("Validated", use_inner_text=True)
    (action,) = api_get(page, f"/exercises/{source}/export").json()["actions"]
    assert [entry["snapshot"]["status"] for entry in action["history"]] == [
        "identified",
        "in_progress",
        "closed",
        "validated",
    ]


def test_concurrent_action_updates_preserve_stale_review_drafts(page: Page):
    login_facilitator(page)
    run = _make_exercise(page, _make_scenario(page), "Concurrent review")
    assert api_post(page, f"/exercises/{run}/start").ok
    register = f"/exercises/{run}/actions"
    owner = api_get(page, register).json()["owners"][0]
    fields = {"owner_id": owner["id"], "due_date": "2030-05-01"}
    created = api_post(page, register, {**fields, "source": "report", "title": "Original"})
    assert created.status == 201, created.text()
    action = created.json()
    path = f"{register}/{action['id']}"

    page.goto(f"{BASE}/exercises/{run}/review")
    page.get_by_role("button", name="Edit action").click()
    title = page.get_by_label("Action title")
    notes = page.get_by_label("Facilitator debrief notes")
    expect(title).to_be_focused()
    title.fill("Local action draft")
    notes.fill("Unsaved facilitator observation")

    results = page.evaluate(
        """({url, body}) => Promise.all(['First edit', 'Second edit'].map(async title => {
            const response = await fetch(url, {
                method: 'PUT', headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({...body, title}),
            });
            return {title, status: response.status};
        }))""",
        {
            "url": _api_url(path),
            "body": {
                **fields,
                "revision": action["revision"],
                "status": "in_progress",
            },
        },
    )
    assert sorted(row["status"] for row in results) == [200, 409]
    winner = next(row["title"] for row in results if row["status"] == 200)

    with page.expect_response(_api_url(path)) as stale:
        page.get_by_role("button", name="Save action").click()
    assert stale.value.status == 409
    alert = page.get_by_text("Action changed. Your draft is intact.")
    expect(alert).to_be_visible()
    expect(alert).to_be_focused()
    expect(page.get_by_role("heading", name=winner, exact=True)).to_be_visible()
    expect(title).to_have_value("Local action draft")
    expect(notes).to_have_value("Unsaved facilitator observation")
    history = api_get(page, f"{path}/history").json()
    assert [(row["revision"], row["snapshot"]["title"]) for row in history] == [
        (1, "Original"),
        (2, winner),
    ]


def test_prepare_draft_and_launch_on_phone(page: Page):
    login_facilitator(page)
    scenario = _make_scenario(page)
    source = _make_exercise(page, scenario, "Previous shift")
    _enrol_participant(page, source)
    member = api_get(page, f"/exercises/{source}/members").json()[0]["user_id"]
    for step in ("start", "complete"):
        assert api_post(page, f"/exercises/{source}/{step}").ok
    path = f"/exercises/{_make_exercise(page, scenario, 'Next shift')}"
    prep = f"{path}/preparation"

    def button(name: str):
        return page.get_by_role("button", name=name, exact=True)

    page.set_viewport_size({"width": 320, "height": 720})
    page.goto(f"{BASE}{path}/prepare")
    status = page.locator("#prep-status")
    start = page.locator("#prep-start")
    page.locator("#prep-zone").fill("America/New_York")
    start.fill("2030-03-10T02:30")  # Skipped by the spring clock change.
    page.locator("#prep-required-delivery").check()
    with page.expect_response(_api_url(f"{prep}/plan")) as rejected:
        button("Save plan").click()
    assert rejected.value.status == 422
    expect(page.locator("#prep-error")).to_contain_text("does not exist")
    expect(start).to_have_value("2030-03-10T02:30")
    assert api_get(page, prep).json()["plan"]["revision"] == 0

    start.fill("2030-03-10T03:30")
    button("Save plan").click()
    expect(status).to_have_text("Plan saved.")
    page.locator("summary").filter(has_text="People").click()
    page.locator("#prep-source").select_option(str(source))
    pick = page.locator(f"#prep-pick-{member}")
    expect(pick).to_be_visible()
    expect(pick).not_to_be_checked()
    pick.check()
    page.locator(f"#prep-team-{member}").select_option("it_ops")
    assert api_get(page, f"{path}/members").json() == []
    button("Add selected").click()
    expect(status).to_have_text("Added 1 member.")
    (enrolled,) = api_get(page, f"{path}/members").json()
    assert (enrolled["user_id"], enrolled["group_id"]) == (member, "it_ops")

    launch = button("Start exercise")
    expect(launch).to_be_disabled()
    page.locator("summary").filter(has_text="Delivery").click()
    button("Test delivery").click()
    expect(status).to_have_text("Delivery test passed.")
    saved = api_get(page, prep).json()
    assert saved["plan"]["local_start"] == "2030-03-10T03:30"
    (receipt,) = saved["notices"]
    assert receipt["kind"] == "rehearsal" and receipt["outcome"] == "delivered"
    assert receipt["revision"] == saved["plan"]["revision"] == 1
    assert page.evaluate(
        "document.documentElement.scrollWidth <= document.documentElement.clientWidth"
    )
    launch.click()
    page.wait_for_url(f"{BASE}{path}/facilitate")
    assert api_get(page, path).json()["state"] == "active"
