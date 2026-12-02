"""Draft Snapshot UI coverage: choose a dependency-closed scope, reload it, and review refresh."""
import re
from datetime import date

import pytest
from playwright.sync_api import expect

from apps.api import models as m
from apps.api.auth import authenticate
from apps.api.db import transaction
from apps.api.services.workspace_access import append_access
from .governance_support import identity
from .test_browser import browser, expect_loaded, live_server, navigate, new_draft, planner_tool, save_dialog, sign_in  # noqa: F401
from .test_publish_revised_mandatory import revise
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
            paired = {"score", "auto"}
            linked = (paired.intersection(baseline["included_sources"])
                      and paired.issubset({row["source"] for row in preview["changes"]}))
            decisions = preview["conflicts"] or linked or any(row["safety"] for row in preview["changes"])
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
        "changes": [{"source": "display", "status": "conflict", "safety": False},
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
        page.get_by_role("button", name=re.compile(r"^2 confirmed department changes .*comparison incomplete$")).click()
        dialog = page.get_by_role("dialog", name="Refresh draft baseline", exact=True)
        expect(dialog).to_contain_text("Earlier values are missing for Auto-schedule settings, Display defaults.")
        expect(dialog.get_by_role("row").filter(has_text="Rules and adjustments")).to_contain_text(
            "Use department (required)")
        rule = dialog.get_by_role("region", name="Weekly limit")
        expect(rule.get_by_role("definition")).to_have_text(["Unknown", "At most 4 duties", "Not present"])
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
            "decisions": {"display": "keep_draft", "rules": "use_department"}, "reason": "Review the confirmed changes",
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
    draft = h.shift(draft, '2026-10-05T08:00:00+03:00', '2026-10-05T12:00:00+03:00')['workspace']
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
    with transaction(h.app.state.engine, write=True) as db:
        actor = authenticate(db, h.client("coordinator").cookies.get("rota_session"), settings=h.settings)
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
        dialog = page.get_by_role("dialog", name="Review draft baseline", exact=True)
        expect(dialog).to_contain_text("This draft has no saved baseline.")
        expect(dialog).to_contain_text("Rules and adjustments")
        expect(dialog.get_by_label("Reason", exact=True)).to_have_count(0)
        expect(dialog.get_by_role("button", name="Apply refresh")).to_have_count(0)
        dialog.get_by_role("button", name="Close dialog").click()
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


def test_one_decision_keeps_both_shared_defaults_with_the_normalized_reason(browser, live_server, h):
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, h.seed["department_id"]).generation_defaults = {"mode": "fill_gaps", "scoring": {"wish_debt_cap": 2}}
    draft = h.workspace("Shared scheduling defaults")
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, h.seed["department_id"]).generation_defaults = {"mode": "rebalance", "scoring": {"wish_debt_cap": 7}}
    context, page = sign_in(browser, live_server, "coordinator")
    try:
        navigate(page, f"planner/{draft['id']}")
        planner_tool(page, "Refresh draft baseline")
        dialog = page.get_by_role("dialog", name="Refresh draft baseline", exact=True)
        choice = dialog.get_by_label("Decision for score and auto-schedule defaults", exact=True)
        expect(choice).to_have_value("use_department")
        expect(dialog.locator("select")).to_have_count(1)
        choice.select_option("keep_draft")
        reason = dialog.get_by_label("Reason", exact=True)
        reason.fill("  x  ")
        dialog.get_by_role("button", name="Apply refresh").click()
        expect(dialog).to_contain_text("Give a reason between 3 and 500 characters.")
        reason.fill(" " * 501 + "Keep the reviewed defaults" + " ")
        with page.expect_response(lambda r: is_baseline_apply(r.request)) as saved:
            save_dialog(dialog, "Apply refresh")
        body = saved.value.request.post_data_json["payload"]
        assert body["decisions"] == {"score": "keep_draft", "auto": "keep_draft"}
        assert body["reason"] == "Keep the reviewed defaults"
        assert saved.value.ok
        current = h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/refresh-preview")
        assert current["baseline"]["id"] != draft["baseline"]["id"]
        assert {row["source"] for row in current["changes"]} == {"score", "auto"}
    finally:
        context.close()


def test_earlier_draft_for_checks_can_be_saved_and_cleared(browser, live_server, h):
    earlier = h.workspace('Earlier planning rota', '2026-10-04', '2026-10-11')
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900})
    try:
        page.clock.set_fixed_time('2026-10-03T09:00:00+03:00')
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
