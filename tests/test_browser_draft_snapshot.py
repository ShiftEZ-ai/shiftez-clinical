"""Draft Snapshot UI coverage: choose a dependency-closed scope, reload it, and review refresh."""
import re
from datetime import date

import pytest
from playwright.sync_api import expect
from sqlalchemy import select

from apps.api import models as m
from apps.api.auth import authenticate
from apps.api.db import transaction
from apps.api.services.workspace_access import append_access
from apps.api.workspace_baselines import latest, verify
from .governance_support import identity
from .test_browser import browser, expect_loaded, live_server, navigate, new_draft, open_rota, planner_tool, route_fetch, save_dialog, sign_in  # noqa: F401
from .test_publish_revised_mandatory import revise
from .test_staff_wishes import department_settings
from .test_workspace_baselines import legacy_display_draft

pytestmark = pytest.mark.browser


def is_baseline_apply(request):
    return (request.url.endswith("/api/commands")
            and (request.post_data_json or {}).get("kind") == "workspace.baseline.refresh.apply")


def open_draft(page, origin, draft, width):
    address = f"schedule/week/{draft['starts_on']}?edit={draft['id']}"
    page.goto(f"{origin}/#{address}", wait_until="domcontentloaded")
    if width == 390:
        page.get_by_role("button", name="Continue anyway", exact=True).click()
    expect_loaded(page, address)


def test_custom_draft_baseline_survives_reload_and_opens_refresh_review(browser, live_server, h):
    context, page = sign_in(browser, live_server, "coordinator", viewport={"width": 1440, "height": 900}, color_scheme="light")
    try:
        # D-075: another draft is open first; after Create draft the address names the new draft, not this one.
        shown = h.workspace("Draft open before New rota")
        navigate(page, f"schedule/week/{shown['starts_on']}?edit={shown['id']}")
        expect(page).to_have_url(re.compile(r"edit=" + shown["id"]))
        before = {row["id"] for row in h.get("coordinator", "/api/workspaces?limit=100")["workspaces"]}
        new_draft(page)
        dialog = page.get_by_role("dialog", name="New rota", exact=True)
        # Department baseline by default: the custom scope waits, unticked, under a quiet Advanced after the routine fields.
        expect(dialog.get_by_role("checkbox", name="Score and fairness", exact=True)).to_be_hidden()
        dialog.get_by_text("Advanced", exact=True).click()
        custom = dialog.get_by_role("checkbox", name="Custom scope", exact=True)
        expect(custom).not_to_be_checked()
        custom.check()
        expect(dialog.get_by_role("group", name="Baseline groups")).to_be_visible()
        dialog.get_by_role("checkbox", name="Score and fairness", exact=True).check()
        expect(dialog.get_by_text("1 group, plus what it depends on", exact=True)).to_be_visible()
        save_dialog(dialog, "Create draft")

        created = next(row for row in h.get("coordinator", "/api/workspaces?limit=100")["workspaces"] if row["id"] not in before)
        detail = h.get("coordinator", f"/api/workspaces/{created['id']}")
        baseline = detail["workspace"]["baseline"]
        assert baseline["scope"] == "custom"
        assert {"score", "rules", "people", "receipts"} <= set(baseline["included_sources"])
        snapshot_hash = baseline["snapshot_hash"]
        expect(page.locator(".rota-switcher")).to_have_accessible_name(re.compile(re.escape(created["name"])))
        expect(page).to_have_url(re.compile(r"[?&]edit=" + created["id"] + r"(&|$)"))

        page.reload()
        navigate(page, f"planner/{created['id']}")
        page.get_by_role("button", name="Rota tools", exact=True).click()
        page.get_by_role("menuitem", name="Refresh draft baseline", exact=True).click()
        refresh = page.get_by_role("dialog", name="Refresh draft baseline", exact=True)
        expect(refresh).to_be_visible()
        expect(refresh).not_to_contain_text(snapshot_hash)  # never the raw hash
        rota = h.get("coordinator", f"/api/workspaces/{created['id']}")["workspace"]
        preview = h.command("coordinator", "workspace.baseline.refresh.preview", {}, rota["id"], rota["revision"])
        assert preview["unknown_sources"] == preview["unknown_omitted_sources"] == []
        apply = refresh.get_by_role("button", name="Apply refresh", exact=True)
        if all(c["status"] == "draft" for c in preview["changes"]):  # no department change: nothing to apply
            expect(refresh).to_contain_text("No department changes since this baseline was saved")
            expect(apply).to_have_count(0)
        else:
            expect(refresh.get_by_role("table")).to_be_visible()
            decisions = preview["conflicts"] or any(row["safety"] or row.get("decision_group") or row.get("settings_changes")
                                                     for row in preview["changes"])
            expect(refresh.get_by_role("columnheader", name="Decision")).to_have_count(int(bool(decisions)))
            expect(refresh.get_by_label("Reason", exact=True)).to_have_value("")
            undecided = [c for c in preview["changes"] if c["status"] == "conflict" and not c["safety"]]
            if undecided:  # Apply waits, saying why, until each conflict is decided
                expect(apply).to_be_disabled()
                expect(refresh.get_by_role("status")).to_have_text("Choose an outcome for each conflict")
        for words in ("frozen snapshot", "The preview is read-only", "No source groups", "source group"):
            expect(refresh).not_to_contain_text(words)
    finally:
        context.close()


@pytest.mark.parametrize("width,height", [(1440, 900), (390, 844)], ids=["desktop", "phone"])
def test_refresh_records_the_missing_comparison_for_an_older_draft(browser, live_server, h, width, height):
    draft = legacy_display_draft(h)
    path = f"/api/workspaces/{draft['id']}/baseline/refresh-preview"
    original = h.get("coordinator", path)
    assert original["changes"] == [] and original["unknown_omitted_sources"]
    assert set(original["unknown_sources"]) == set(original["unknown_omitted_sources"])
    context, page = sign_in(browser, live_server, "coordinator", viewport={"width": width, "height": height}, phone_notice=True)
    try:
        open_draft(page, live_server, draft, width)
        incomplete = page.get_by_role("button", name="Comparison incomplete", exact=True)
        expect(incomplete).to_be_visible()
        expect(page.get_by_role("button", name=re.compile(r"^\d+ (confirmed )?department change"))).to_have_count(0)
        with page.expect_response(lambda r: r.url.endswith(path)) as read:
            planner_tool(page, "Refresh draft baseline")
        reviewed = read.value.json()
        assert re.fullmatch(r"[0-9a-f]{64}", reviewed["comparison_hash"])
        dialog = page.get_by_role("dialog", name="Refresh draft baseline", exact=True)
        for group in ("People", "Duties and places", "Calendars", "Rules and adjustments", "Score and fairness",
                      "Auto-schedule settings"):
            expect(dialog).to_contain_text(group)
        for group in ("Display defaults", "Scheduler version"):
            expect(dialog).not_to_contain_text(group)
        expect(dialog).to_contain_text("Applying this refresh records the missing values for future comparisons.")
        expect(dialog).not_to_contain_text("No department changes")
        expect(dialog.get_by_role("table")).to_have_count(0)
        reason = dialog.get_by_label("Reason", exact=True)
        expect(reason).to_have_value("")
        dialog.get_by_role("button", name="Apply refresh", exact=True).click()
        expect(reason).to_be_focused()
        assert h.get("coordinator", path)["baseline"]["id"] == original["baseline"]["id"]

        reason.fill("  Record the starting values for future comparisons  ")
        with page.expect_request(is_baseline_apply) as sent:
            save_dialog(dialog, "Apply refresh")
        body = sent.value.post_data_json
        assert (body["target_id"], body["expected_revision"]) == (draft["id"], reviewed["revision"])
        assert body["payload"] == {
            "reason": "Record the starting values for future comparisons", "decisions": {},
            "expected_baseline_hash": reviewed["baseline"]["snapshot_hash"],
            "expected_comparison_hash": reviewed["comparison_hash"],
        }
        after = h.get("coordinator", path)
        assert after["baseline"]["id"] != original["baseline"]["id"]
        assert after["unknown_sources"] == after["unknown_omitted_sources"] == after["changes"] == []
        expect(incomplete).to_have_count(0)
        planner_tool(page, "Refresh draft baseline")
        expect(dialog).to_contain_text("No department changes since this baseline was saved")
        expect(reason).to_have_count(0)
        expect(dialog.get_by_role("button", name="Apply refresh", exact=True)).to_have_count(0)
    finally:
        context.close()


def test_incomplete_comparison_keeps_confirmed_changes_and_conflict_decisions(browser, live_server, h):
    draft = legacy_display_draft(h)
    path = f"/api/workspaces/{draft['id']}/baseline/refresh-preview"
    current = h.get("coordinator", path)
    reviewed = {
        **current, "unknown_omitted_sources": ["auto"], "unknown_sources": ["auto", "display"],
        "ready": False, "conflicts": ["display", "rules"],
        "comparison_hash": "0" * 64,
        "changes": [{"source": "display", "status": "conflict", "safety": False,
                     "settings_changes": [{"field": "display_settings.autoschedule_animation.mode",
                                           "label": "Auto-schedule animation mode", "baseline_known": True,
                                           "baseline": None, "department": "fly", "draft": "off"},
                                          {"field": "display_settings.person_labels_enabled", "label": "Person labels",
                                           "baseline_known": True, "baseline": False, "department": True, "draft": False}]},
                    {"source": "auto", "status": "department", "safety": False,
                     "settings_changes": [{"field": "generation_defaults.shortlist_width", "label": "People tried first",
                                           "baseline_known": False, "baseline": None, "department": 0, "draft": 0}]},
                    {"source": "rules", "status": "conflict", "safety": True, "mandatory": True,
                     "rule_changes": [{"id": "rule-a", "name": "Weekly limit", "baseline_known": False,
                                       "baseline": None, "department": ["At most 4 duties"], "draft": None}]}],
    }
    context, page = sign_in(browser, live_server, "coordinator")
    try:
        # Only the first review is synthetic. The real Apply refuses it and the next review reads the server.
        page.route("**" + path, lambda route: route.fulfill(json=reviewed))
        sent = []
        page.on("request", lambda request: sent.append(request.post_data_json) if is_baseline_apply(request) else None)
        navigate(page, f"planner/{draft['id']}")
        page.get_by_role("button", name=re.compile(r"^3 confirmed department changes .*comparison incomplete$")).click()
        dialog = page.get_by_role("dialog", name="Refresh draft baseline", exact=True)
        expect(dialog).to_contain_text("Earlier values are missing for Auto-schedule settings, Display defaults.")
        expect(dialog.get_by_role("row").filter(has_text="Rules and adjustments")).to_contain_text(
            "Use department (required)")
        rule = dialog.get_by_role("region", name="Weekly limit")
        expect(rule.get_by_role("definition")).to_have_text(["Unknown", "At most 4 duties", "Not present"])
        expect(dialog.get_by_role("region", name="Auto-schedule animation mode").get_by_role("definition")).to_have_text(
            ["Not set", "Fly", "Off"])
        expect(dialog.get_by_role("region", name="Person labels").get_by_role("definition")).to_have_text(["No", "Yes", "No"])
        expect(dialog.get_by_role("region", name="People tried first").get_by_role("definition")).to_have_text(
            ["Unknown", "0", "0"])
        auto = dialog.get_by_role("row").filter(has_text="Auto-schedule settings")
        expect(auto).to_contain_text("Use department (required)")
        expect(auto.get_by_role("combobox")).to_have_count(0)
        choice = dialog.get_by_label("Decision for Display defaults", exact=True)
        apply = dialog.get_by_role("button", name="Apply refresh", exact=True)
        reason = dialog.get_by_label("Reason", exact=True)
        reason.fill("Review the confirmed changes")
        expect(apply).to_be_disabled()
        expect(dialog.get_by_role("status")).to_have_text("Choose an outcome for each conflict")
        choice.select_option("keep_draft")
        expect(apply).to_be_enabled()
        page.unroute("**" + path)
        with (page.expect_response(lambda r: is_baseline_apply(r.request)) as refused,
              page.expect_response(lambda r: r.url.endswith(path)) as read):
            apply.click()
        assert refused.value.status == 409 and refused.value.json()["error"]["code"] == "STALE_BASELINE"
        assert len(sent) == 1 and sent[0]["expected_revision"] == reviewed["revision"]
        assert sent[0]["payload"] == {
            "expected_baseline_hash": reviewed["baseline"]["snapshot_hash"],
            "expected_comparison_hash": reviewed["comparison_hash"],
            "decisions": {"display": "keep_draft", "rules": "use_department", "auto": "use_department"},
            "reason": "Review the confirmed changes",
        }

        latest = read.value.json()
        assert latest["baseline"]["id"] == current["baseline"]["id"] and latest["unknown_sources"]
        expect(dialog).to_contain_text("The comparison changed. Review it again.")
        expect(dialog.get_by_role("table")).to_have_count(0)
        expect(choice).to_have_count(0)
        expect(reason).to_have_value("Review the confirmed changes")
        expect(apply).to_be_enabled()
        assert len(sent) == 1
        reason.fill("Record the missing values after review")
        save_dialog(dialog, "Apply refresh")
        assert len(sent) == 2 and sent[1]["expected_revision"] == latest["revision"]
        assert sent[1]["payload"] == {
            "expected_baseline_hash": latest["baseline"]["snapshot_hash"],
            "expected_comparison_hash": latest["comparison_hash"],
            "decisions": {}, "reason": "Record the missing values after review",
        }
        after = h.get("coordinator", path)
        assert after["baseline"]["id"] != latest["baseline"]["id"] and not after["unknown_sources"]
    finally:
        context.close()


def test_changed_workspace_revision_requires_a_new_baseline_review(browser, live_server, h):
    check_rule_values_after_stale_revision(browser, live_server, h, 1440, 900)


def test_phone_shows_updated_rule_values_before_a_second_apply(browser, live_server, h):
    check_rule_values_after_stale_revision(browser, live_server, h, 390, 844)


def check_rule_values_after_stale_revision(browser, live_server, h, width, height):
    rule = h.policy({"kind": "max_hours", "hours": 60, "window": "week"}, severity="advisory")
    draft = h.workspace("Reviewed weekly hours")
    path = f"/api/workspaces/{draft['id']}/baseline/refresh-preview"

    def adjust(hours):
        h.command("coordinator", "workspace.rule_adjust", {"policy_id": rule["id"], "mode": "set",
                  "amount": hours, "reason": "Adjust the draft limit"}, draft["id"], h.detail(draft)["workspace"]["revision"])

    adjust(55)
    revise(h, rule, 48, field="hours")
    context, page = sign_in(browser, live_server, "coordinator", viewport={"width": width, "height": height}, phone_notice=True)
    try:
        open_draft(page, live_server, draft, width)
        expect(page.get_by_role("button", name=re.compile(r"^1 department change since this baseline"))).to_be_visible()
        with page.expect_response(lambda r: r.url.endswith(path)) as first:
            planner_tool(page, "Refresh draft baseline")
        preview = first.value.json()
        dialog = page.get_by_role("dialog", name="Refresh draft baseline", exact=True)
        detail = dialog.get_by_role("region", name=rule["name"], exact=True)

        def check_values(hours):
            expect(detail).to_be_visible()
            expect(detail.get_by_role("term")).to_have_text(["Saved baseline", "Department", "This draft"])
            expect(detail.get_by_role("definition")).to_have_text([re.compile(rf"\b{n} hours\b.*week") for n in hours])

        check_values((60, 48, 55))
        expect(dialog).to_contain_text("Conflict · advisory")
        choice = dialog.get_by_label("Decision for Rules and adjustments", exact=True)
        choice.select_option("keep_draft")
        reason = dialog.get_by_label("Reason", exact=True)
        reason.fill("Retain the reviewed draft limit")
        apply = dialog.get_by_role("button", name="Apply refresh", exact=True)
        adjust(52)
        revise(h, rule, 42, field="hours")
        sent, reloads = [], []
        page.on("request", lambda r: sent.append(r.post_data_json) if is_baseline_apply(r) else None)
        page.route("**" + path, lambda route: reloads.append(route))
        with (page.expect_response(lambda r: is_baseline_apply(r.request)) as refused,
              page.expect_request(lambda r: r.url.endswith(path))):
            apply.click()
        assert refused.value.status == 409 and refused.value.json()["error"]["code"] == "STALE_REVISION"
        expect(dialog.get_by_role("status")).to_have_text("The comparison changed. Loading the latest values…")
        expect(apply).to_have_count(0)
        expect(dialog.get_by_role("button", name="Retry")).to_have_count(0)
        assert sent[0]["expected_revision"] == preview["revision"]
        assert sent[0]["payload"]["expected_comparison_hash"] == preview["comparison_hash"]
        assert sent[0]["payload"]["decisions"] == {"rules": "keep_draft"}
        with page.expect_response(lambda r: r.url.endswith(path)) as reread:
            reloads[0].continue_()
        latest = reread.value.json()
        assert latest["revision"] > preview["revision"] and latest["comparison_hash"] != preview["comparison_hash"]
        expect(dialog).to_contain_text("The comparison changed. Review it again.")
        check_values((60, 42, 52))
        expect(choice).to_have_value("")
        expect(apply).to_be_disabled()
        expect(dialog.get_by_role("button", name="Retry")).to_have_count(0)
        expect(reason).to_have_value("Retain the reviewed draft limit")
        choice.select_option("use_department")
        reason.fill("  Adopt the revised weekly limit  ")
        assert len(sent) == len(reloads) == 1
        page.unroute("**" + path)
        save_dialog(dialog, "Apply refresh")
        assert len(sent) == 2 and sent[1]["expected_revision"] == latest["revision"]
        assert sent[1]["payload"] == {
            "reason": "Adopt the revised weekly limit", "decisions": {"rules": "use_department"},
            "expected_comparison_hash": latest["comparison_hash"], "expected_baseline_hash": latest["baseline"]["snapshot_hash"],
        }
        assert h.get("coordinator", path)["baseline"]["id"] != latest["baseline"]["id"]
    finally:
        context.close()


def test_submit_refusal_offers_refresh_for_a_revised_department_limit(browser, live_server, h):
    policy = h.policy({'kind': 'max_duties', 'maximum': 2, 'window': 'week'})
    draft = h.shift(h.workspace('Review after a rule change'))['workspace']
    draft = h.shift(draft, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00')['workspace']
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900})
    try:
        navigate(page, f"planner/{draft['id']}")
        page.get_by_role('button', name='Submit for review…', exact=True).click()
        dialog = page.get_by_role('dialog', name=f"Submit {draft['name']} for review", exact=True)
        submit = dialog.get_by_role('button', name='Submit for review', exact=True)
        expect(submit).to_be_enabled()

        revise(h, policy, 1, field='maximum')
        submit.click()
        expect(dialog).to_contain_text('A department rule changed')
        dialog.get_by_role('button', name='Refresh', exact=True).click()
        expect(page.get_by_role('dialog', name='Refresh draft baseline', exact=True)).to_be_visible()
    finally:
        context.close()


def test_missing_baseline_can_be_reviewed_by_a_peer_and_recorded_by_its_owner(browser, live_server, h):
    identity(h, "other_coordinator", ["coordinator"])
    cookie = h.client("coordinator").cookies.get("rota_session")
    with transaction(h.app.state.engine, write=True) as db:
        actor = authenticate(db, cookie, settings=h.settings)
        workspace = m.Workspace(department_id=actor.department_id, created_by=actor.identity_id,
                                last_edited_by=actor.identity_id, name="Shared draft without a baseline",
                                starts_on=date(2027, 10, 3), ends_on=date(2027, 10, 10),
                                status="draft", revision=1, content_revision=1)
        db.add(workspace)
        db.flush()
        append_access(db, actor, workspace, "shared", "sandbox", "Synthetic shared draft")
        ident = workspace.id
    path = f"/api/workspaces/{ident}/baseline/refresh-preview"
    context, page = sign_in(browser, live_server, "other_coordinator")
    try:
        navigate(page, f"planner/{ident}")
        expect(page.get_by_role("button", name="Capture baseline", exact=True)).to_have_count(0)
        planner_tool(page, "Review draft baseline")
        panel = page.get_by_role("region", name="Review draft baseline", exact=True)
        expect(panel.get_by_role("heading", name="Review draft baseline")).to_be_focused()
        expect(panel).to_contain_text("This draft has no saved baseline.")
        expect(panel).to_contain_text("Rules and adjustments")
        expect(panel.get_by_label("Reason", exact=True)).to_have_count(0)
        expect(panel.get_by_role("button", name="Apply refresh")).to_have_count(0)
        viewport = page.viewport_size
        page.set_viewport_size({"width": 820, "height": 900})
        expect(panel).to_have_css("position", "fixed")
        expect(panel.get_by_role("button", name="Close panel")).to_be_in_viewport()
        page.set_viewport_size(viewport)
        page.keyboard.press("Escape")
        expect(panel).to_have_count(0)
        expect(page.get_by_role("button", name=re.compile(r"^(Rota|Schedule) tools$"))).to_be_focused()
        page.get_by_role("button", name=re.compile(r"^Switch draft · ")).click()
        expect(page.get_by_role("dialog", name="Drafts").get_by_role("button", name=re.compile("^New private draft"))).to_be_visible()
        assert h.get("other_coordinator", path)["baseline"] is None
    finally:
        context.close()
    context, page = sign_in(browser, live_server, "coordinator")
    try:
        navigate(page, f"planner/{ident}")
        expect(page.get_by_role("button", name="Capture baseline", exact=True)).to_be_visible()
        expect(page.get_by_role("button", name="Comparison incomplete", exact=True)).to_be_visible()
        with page.expect_response(lambda r: r.url.endswith(path)) as read:
            planner_tool(page, "Refresh draft baseline")
        preview = read.value.json()
        assert preview["baseline"] is None and preview["unknown_sources"]
        dialog = page.get_by_role("dialog", name="Refresh draft baseline", exact=True)
        expect(dialog).to_contain_text("This draft has no saved baseline.")
        dialog.get_by_label("Reason", exact=True).fill("Record the first reviewed baseline")
        with page.expect_request(is_baseline_apply) as sent:
            save_dialog(dialog, "Apply refresh")
        body = sent.value.post_data_json
        assert body["expected_revision"] == preview["revision"]
        assert body["payload"] == {"expected_comparison_hash": preview["comparison_hash"],
                                   "reason": "Record the first reviewed baseline", "decisions": {}}
        assert h.get("coordinator", path)["baseline"]["id"]
    finally:
        context.close()


def test_background_comparison_retries_the_read_on_the_same_draft(browser, live_server, h):
    draft = legacy_display_draft(h)
    path = f"/api/workspaces/{draft['id']}/baseline/refresh-preview"
    context, page = sign_in(browser, live_server, "coordinator")
    try:
        requests = []
        def drift(route):
            requests.append(route.request.method)
            if len(requests) == 1:
                route.fulfill(status=500, json={"error": {"code": "SERVER_ERROR", "message": "Comparison unavailable."}})
            else:
                route.continue_()

        page.route("**" + path, drift)
        navigate(page, f"planner/{draft['id']}")
        retry = page.get_by_role("button", name="Retry checking department changes", exact=True)
        expect(retry).to_be_visible()
        assert requests == ["GET"]
        retry.click()
        expect(page.get_by_role("button", name="Comparison incomplete", exact=True)).to_be_visible()
        expect(retry).to_have_count(0)
        assert requests == ["GET", "GET"]
    finally:
        context.close()


def set_review_settings(h, mode, cap, animation):
    me = h.get("admin", "/api/me")
    h.command("admin", "department.settings", {**department_settings(h),
              "generation_defaults": {"mode": mode, "scoring": {"wish_debt_cap": cap}},
              "autoschedule_animation": {"mode": animation}}, me["department"]["id"], me["organisation"]["revision"])


@pytest.mark.parametrize("width,height,choice,stored_time", [(1440, 900, "use_department", "10:00"),
    (390, 844, "keep_draft", "08:00")], ids=["desktop-use", "phone-keep"])
def test_second_duty_review_shows_fresh_timing_and_records_the_decision(browser, live_server, h, width, height, choice, stored_time):
    from .test_resources_calendars import update

    def definition(start):
        return {"default_timing": {"start_time": start, "end_time": "12:00"}}

    duty = h.configure("assignment_types", {"name": "Synthetic timing comparison", "starts_on": "2020-01-01",
                      "definition": definition("08:00")})["record"]
    draft = h.workspace("Review saved duty timing")
    revised = update(h, "assignment_types", duty, definition=definition("09:00"))
    path = f"/api/workspaces/{draft['id']}/baseline/refresh-preview"
    context, page = sign_in(browser, live_server, "coordinator", viewport={"width": width, "height": height}, phone_notice=True)
    try:
        open_draft(page, live_server, draft, width)
        expect(page.get_by_role("button", name=re.compile(r"^1 department change since this baseline"))).to_be_visible()
        with page.expect_response(lambda response: response.url.endswith(path)) as opened:
            planner_tool(page, "Refresh draft baseline")
        dialog = page.get_by_role("dialog", name="Refresh draft baseline", exact=True)
        record = dialog.get_by_role("region", name=duty["name"], exact=True)
        sides = record.get_by_role("region", name="Start time", exact=True).get_by_role("definition")
        decision = dialog.get_by_label("Decision for Duties and places", exact=True)
        reason = dialog.get_by_label("Reason", exact=True)
        expect(sides).to_have_text(["08:00", "09:00", "08:00"])
        expect(decision).to_have_value("use_department")
        decision.select_option("keep_draft")
        reason.fill("Review the updated duty start")

        update(h, "assignment_types", revised, definition=definition("10:00"))
        with (page.expect_response(lambda response: is_baseline_apply(response.request)) as refused,
              page.expect_response(lambda response: response.url.endswith(path)) as reloaded):
            dialog.get_by_role("button", name="Apply refresh").click()
        assert refused.value.status == 409 and refused.value.json()["error"]["code"] == "STALE_BASELINE"
        first, fresh = opened.value.json(), reloaded.value.json()
        assert first["comparison_hash"] != fresh["comparison_hash"] and first["revision"] == fresh["revision"]
        expect(dialog).to_contain_text("The comparison changed. Review it again.")
        expect(sides).to_have_text(["08:00", "10:00", "08:00"])
        expect(reason).to_have_value("Review the updated duty start")
        expect(decision).to_have_value("use_department")
        decision.select_option(choice)
        with page.expect_response(lambda response: is_baseline_apply(response.request)) as saved:
            save_dialog(dialog, "Apply refresh")
        assert saved.value.ok and saved.value.json()["decisions"] == {"duties": choice}
        assert saved.value.request.post_data_json["payload"]["expected_comparison_hash"] == fresh["comparison_hash"]
        with transaction(h.app.state.engine) as db:
            original = verify(db.get(m.WorkspaceBaseline, draft["baseline"]["id"]))
            current = verify(latest(db, draft["id"]))
            assert original["types"][duty["id"]]["definition"]["default_timing"]["start_time"] == "08:00"
            assert current["types"][duty["id"]]["definition"]["default_timing"]["start_time"] == stored_time
    finally:
        context.close()


@pytest.mark.parametrize("width,height", [(1440, 900), (390, 844)], ids=["desktop", "phone"])
def test_fresh_review_shows_the_current_personal_target_for_a_paused_goal(browser, live_server, h, width, height):
    from .test_autoschedule_animation import save as save_animation
    from .test_rule_catalogue_v2_fairness import convert, revise_person_target

    person = h.seed["people"][0]
    rule = h.policy({"kind": "balance_goal", "metric": "duties", "aim": "target", "period": "rota",
                     "amount": 10, "person_amounts": {person: 7}}, severity="advisory")
    convert(h)
    save_animation(h, {"mode": "off"})
    goal_rota = h.shift(h.workspace("Current Fair share goal"), people=[person])["workspace"]
    draft = h.workspace("Review a paused goal")
    h.command("coordinator", "workspace.rule_adjust", {"policy_id": rule["id"], "mode": "off",
              "reason": "Pause the goal in this draft"}, draft["id"], draft["revision"])
    save_animation(h, {"mode": "fly"})
    path = f"/api/workspaces/{draft['id']}/baseline/refresh-preview"
    context, page = sign_in(browser, live_server, "coordinator", viewport={"width": width, "height": height}, phone_notice=True)
    try:
        open_draft(page, live_server, draft, width)
        expect(page.get_by_role("button", name=re.compile(r"^1 department change since this baseline"))).to_be_visible()
        with page.expect_response(lambda r: r.url.endswith(path)) as opened:
            planner_tool(page, "Refresh draft baseline")
        first = opened.value.json()
        [rule_row] = [r for c in first["changes"] for r in c.get("rule_changes", []) if r["id"] == rule["id"]]
        dialog = page.get_by_role("dialog", name="Refresh draft baseline", exact=True)
        sides = dialog.get_by_role("region", name=rule_row["name"], exact=True).get_by_role("definition")
        def target(n):
            return re.compile(rf": aim for {n} duties\b")

        expect(sides).to_have_text([target(7), target(7), "Not present"])
        reason = dialog.get_by_label("Reason", exact=True)
        reason.fill("Review the current target")

        revise_person_target(h, person, 9)
        goals = h.get("coordinator", f"/api/fairness/goals?workspace_id={goal_rota['id']}")["goals"]
        [goal] = [g for g in goals if g["policy_id"] == rule["id"]]
        assert next(p["expected"] for p in goal["people"] if p["person_id"] == person) == 9
        requests = []
        page.on("request", lambda r: requests.append(r.post_data_json) if is_baseline_apply(r) else None)
        with (page.expect_response(lambda r: is_baseline_apply(r.request)) as refused,
              page.expect_response(lambda r: r.url.endswith(path)) as fresh):
            dialog.get_by_role("button", name="Apply refresh").click()
        assert refused.value.status == 409 and refused.value.json()["error"]["code"] == "STALE_BASELINE"
        reviewed = fresh.value.json()
        assert first["revision"] == reviewed["revision"] and first["comparison_hash"] != reviewed["comparison_hash"]
        expect(dialog).to_contain_text("The comparison changed. Review it again.")
        expect(sides).to_have_text([target(7), target(9), "Not present"])
        expect(reason).to_have_value("Review the current target")
        assert len(requests) == 1
        reason.fill("Adopt the display change and retain the pause")
        save_dialog(dialog, "Apply refresh")
        assert len(requests) == 2 and requests[1]["expected_revision"] == reviewed["revision"]
        assert requests[1]["payload"] == {
            "expected_baseline_hash": reviewed["baseline"]["snapshot_hash"], "expected_comparison_hash": reviewed["comparison_hash"],
            "decisions": {"display": "use_department"}, "reason": "Adopt the display change and retain the pause",
        }
        [pause] = h.detail(draft)["workspace"]["rule_adjustments"]
        assert pause["policy_id"] == rule["id"] and pause["mode"] == "off"
    finally:
        context.close()


def test_one_decision_keeps_both_shared_defaults_with_the_normalized_reason(browser, live_server, h):
    check_shared_review(browser, live_server, h, 1440, 900)


def test_phone_reviews_settings_and_tag_scopes_before_a_second_apply(browser, live_server, h):
    check_shared_review(browser, live_server, h, 390, 844)


def check_shared_review(browser, live_server, h, width, height):
    tags = [h.configure("tags", {"name": name, "labels": ["people"]})["record"]["id"]
            for name in ("First review tag", "Second review tag")]

    def scope(operator):
        return {"conditions": {"conditions": [{"field": "tags", "op": operator, "values": tags}]}}

    rule = h.policy({"kind": "restriction"}, scope("any"))
    set_review_settings(h, "fill_gaps", 2, "off")
    draft = h.workspace("Shared scheduling defaults")
    set_review_settings(h, "rebalance", 4, "fly")
    path = f"/api/workspaces/{draft['id']}/baseline/refresh-preview"
    context, page = sign_in(browser, live_server, "coordinator", viewport={"width": width, "height": height}, phone_notice=True)
    try:
        open_draft(page, live_server, draft, width)
        expect(page.get_by_role("button", name=re.compile(r"^3 department changes since this baseline"))).to_be_visible()
        with page.expect_response(lambda r: r.url.endswith(path)) as first:
            planner_tool(page, "Refresh draft baseline")
        dialog = page.get_by_role("dialog", name="Refresh draft baseline", exact=True)
        choice = dialog.get_by_label("Decision for score and auto-schedule defaults", exact=True)
        display = dialog.get_by_label("Decision for Display defaults", exact=True)
        shared = dialog.get_by_role("row").filter(has_text="Score and fairness / Auto-schedule settings")
        expect(shared.get_by_role("combobox")).to_have_count(1)
        expect(choice).to_have_value("use_department")
        expect(display).to_have_value("use_department")
        cap = shared.get_by_role("region", name="Preference Debt Cap")
        expect(cap.get_by_role("definition")).to_have_text(["2×", "4×", "2×"])
        choice.select_option("keep_draft")
        display.select_option("keep_draft")
        reason = dialog.get_by_label("Reason", exact=True)
        reason.fill("  x  ")
        apply = dialog.get_by_role("button", name="Apply refresh")
        apply.click()
        expect(dialog).to_contain_text("Give a reason between 3 and 500 characters.")
        reason.fill("Keep the reviewed defaults")

        set_review_settings(h, "rebalance", 7, "fly")
        replacement = h.command("coordinator", "policy.create", {
            "name": rule["name"], "owner": "Rule reviewer", "source": "Synthetic comparison",
            "starts_on": "2020-01-01", "definition": {"rule": {"kind": "restriction"}, "severity": "mandatory",
                                                      "scope": scope("all"), "replaces_id": rule["id"]},
        })["record"]
        h.command("approver", "policy.activate", {"reason": "Review the updated tag scope"},
                  replacement["id"], replacement["revision"])
        sent = []
        page.on("request", lambda r: sent.append(r.post_data_json) if is_baseline_apply(r) else None)
        with (page.expect_response(lambda r: is_baseline_apply(r.request)) as refused,
              page.expect_response(lambda r: r.url.endswith(path)) as fresh):
            apply.click()
        assert refused.value.status == 409 and refused.value.json()["error"]["code"] == "STALE_BASELINE"
        assert sent[0]["payload"]["expected_comparison_hash"] == first.value.json()["comparison_hash"]
        reviewed = fresh.value.json()
        expect(dialog).to_contain_text("The comparison changed. Review it again.")
        expect(reason).to_have_value("Keep the reviewed defaults")
        expect(choice).to_have_value("use_department")
        expect(display).to_have_value("use_department")
        expect(dialog.get_by_role("button", name="Retry")).to_have_count(0)
        expect(cap.get_by_role("definition")).to_have_text(["2×", "7×", "2×"])
        modes = shared.get_by_role("region", name="Scheduling mode")
        expect(modes.get_by_role("definition")).to_have_text(
            ["Keep assignments and fill gaps", "Rebalance unlocked assignments", "Keep assignments and fill gaps"])
        motion = dialog.get_by_role("row").filter(has_text="Display defaults").get_by_role("region", name="Auto-schedule animation mode")
        expect(motion.get_by_role("definition")).to_have_text(["Off", "Fly", "Off"])
        rules = dialog.get_by_role("row").filter(has_text="Rules and adjustments")
        expect(rules).to_contain_text("Use department (required)")
        regions = rules.get_by_role("region", name=rule["name"], exact=True)
        for side, operator in (("Saved baseline", "any"), ("Department", "all")):
            matches = regions.locator("dt", has_text=side).locator("+ dd").filter(
                has_text=f"tags include {operator} of First review tag, Second review tag")
            expect(matches).to_be_visible()
        assert len(sent) == 1
        choice.select_option("keep_draft")
        reason.fill(" " * 501 + "Keep the reviewed defaults" + " ")
        with page.expect_response(lambda r: is_baseline_apply(r.request)) as saved:
            save_dialog(dialog, "Apply refresh")
        assert len(sent) == 2 and sent[1]["expected_revision"] == reviewed["revision"]
        assert sent[1]["payload"] == {
            "expected_baseline_hash": reviewed["baseline"]["snapshot_hash"], "expected_comparison_hash": reviewed["comparison_hash"],
            "decisions": {"rules": "use_department", "score": "keep_draft", "display": "use_department"},
            "reason": "Keep the reviewed defaults",
        }
        normalized = {**sent[1]["payload"]["decisions"], "auto": "keep_draft"}
        assert saved.value.ok and saved.value.json()["decisions"] == normalized
        with transaction(h.app.state.engine) as db:
            stored = verify(latest(db, draft["id"]))["departments"][h.seed["department_id"]]
            assert stored["generation_defaults"]["scoring"]["wish_debt_cap"] == 2
            assert stored["generation_defaults"]["mode"] == "fill_gaps"
            assert stored["display_settings"]["autoschedule_animation"]["mode"] == "fly"
            event = db.scalar(select(m.AuditEvent).where(m.AuditEvent.action == "workspace.baseline.refresh.apply",
                                                         m.AuditEvent.target_id == draft["id"]))
            assert event.reason == "Keep the reviewed defaults" and event.detail["baseline_refresh"]["decisions"] == normalized
        current = h.get("coordinator", path)
        assert current["baseline"]["id"] != draft["baseline"]["id"]
        assert {row["source"] for row in current["changes"]} == {"score", "auto"}
    finally:
        context.close()


def test_earlier_draft_for_checks_can_be_saved_and_cleared(browser, live_server, h):
    earlier = h.workspace('Earlier planning rota', '2026-10-04', '2026-10-11')
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900})
    try:
        page.clock.set_fixed_time('2026-10-03T09:00:00+02:00')
        navigate(page, f"planner/{earlier['id']}")
        new_draft(page)
        dialog = page.get_by_role('dialog', name='New rota', exact=True)
        fields = dialog.get_by_label('Earlier draft for checks', exact=True)
        expect(fields.locator(f"option[value='{earlier['id']}']")).to_have_count(1)
        fields.select_option(earlier['id'])
        save_dialog(dialog, 'Create draft')
        later = next(row for row in h.get('coordinator', '/api/workspaces')['workspaces']
                     if row['context_draft_id'] == earlier['id'])

        page.reload()
        navigate(page, f"planner/{later['id']}")
        page.get_by_role('button', name='Rota tools', exact=True).click()
        page.get_by_role('menuitem', name='Earlier draft for checks…', exact=True).click()
        edit = page.get_by_role('dialog', name='Earlier draft for checks', exact=True)
        field = edit.get_by_label('Earlier draft for checks', exact=True)
        expect(field).to_have_value(earlier['id'])
        field.select_option('')
        save_dialog(edit, 'Save')
        assert h.detail(later)['workspace']['context_draft_id'] is None
    finally:
        context.close()


def test_failed_baseline_drift_check_stays_visible_and_retry_sends_a_fresh_read(browser, live_server, h):
    policy = h.policy({'kind': 'max_duties', 'maximum': 2, 'window': 'week'})
    draft = h.shift(h.workspace('Drift retry draft'))['workspace']
    h.lifecycle(draft, 'validate')
    revise(h, policy, 1, field='maximum')
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900})
    attempts = []

    def drift_route(route):
        attempts.append(route.request.url)
        if len(attempts) == 1:
            return route.fulfill(status=500, json={'error': {'code': 'TEMPORARY_FAILURE', 'message': 'Temporary drift read failure'}})
        response = route_fetch(route)
        return route.fulfill(response=response)

    try:
        page.route(re.compile(r".*/api/workspaces/" + re.escape(draft['id']) + r"/baseline/refresh-preview$"), drift_route)
        open_rota(page, draft['id'])
        bar = page.locator('.planner-bar')
        failure = bar.locator('.baseline-drift.read-failed')
        expect(failure).to_be_visible()
        expect(failure).to_have_attribute('role', 'alert')
        expect(failure).to_contain_text('Couldn’t check department changes.')
        drift_button = bar.get_by_role('button', name=re.compile(r'^\d+ department changes? since this baseline was saved$'))
        expect(drift_button).to_have_count(0)
        assert len(attempts) == 1

        # Redrawing the schedule keeps the explicit failure instead of treating it as no changes.
        page.get_by_role('button', name='Next week', exact=True).click()
        expect(failure).to_be_visible()
        expect(drift_button).to_have_count(0)
        assert len(attempts) == 1

        retry = failure.get_by_role('button', name='Retry checking department changes', exact=True)
        expect(retry).to_be_visible()
        with page.expect_request(re.compile(r".*/api/workspaces/" + re.escape(draft['id']) + r"/baseline/refresh-preview$")):
            retry.click()

        expect(failure).to_have_count(0)
        expect(bar.get_by_role('button', name=re.compile(r'^1 department change since this baseline was saved$'))).to_be_visible()
        assert len(attempts) == 2

        drift_button.click()
        expect(page.get_by_role('dialog', name='Refresh draft baseline', exact=True)).to_be_visible()
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


def test_failed_baseline_drift_retry_clears_error_when_no_department_changes_exist(browser, live_server, h):
    draft = h.shift(h.workspace('Clean drift retry draft'))['workspace']
    h.lifecycle(draft, 'validate')
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900})
    attempts = []

    def drift_route(route):
        attempts.append(route.request.url)
        if len(attempts) == 1:
            return route.fulfill(status=503, json={'error': {'code': 'UNAVAILABLE', 'message': 'Drift service busy'}})
        response = route_fetch(route)
        return route.fulfill(response=response)

    try:
        page.route(re.compile(r".*/api/workspaces/" + re.escape(draft['id']) + r"/baseline/refresh-preview$"), drift_route)
        open_rota(page, draft['id'])
        bar = page.locator('.planner-bar')
        failure = bar.locator('.baseline-drift.read-failed')
        expect(failure).to_be_visible()
        assert len(attempts) == 1

        with page.expect_request(re.compile(r".*/api/workspaces/" + re.escape(draft['id']) + r"/baseline/refresh-preview$")):
            failure.get_by_role('button', name='Retry checking department changes', exact=True).click()

        expect(failure).to_have_count(0)
        expect(bar.get_by_role('button', name=re.compile(r'department change'))).to_have_count(0)
        assert len(attempts) == 2
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()
