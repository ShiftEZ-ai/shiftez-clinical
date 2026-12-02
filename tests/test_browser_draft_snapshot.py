"""Draft Snapshot UI coverage: choose a dependency-closed scope, reload it, and review refresh."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, expect_loaded, live_server, navigate, new_draft, planner_tool, save_dialog, sign_in  # noqa: F401
from .test_publish_revised_mandatory import revise
from .test_workspace_baselines import legacy_display_draft

pytestmark = pytest.mark.browser


def is_baseline_apply(request):
    return (request.url.endswith("/api/commands")
            and (request.post_data_json or {}).get("kind") == "workspace.baseline.refresh.apply")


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
            expect(refresh.get_by_role("columnheader", name="Decision")).to_have_count(1 if preview["conflicts"] else 0)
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
        address = f"schedule/week/{draft['starts_on']}?edit={draft['id']}"
        page.goto(f"{live_server}/#{address}", wait_until="domcontentloaded")
        if width == 390:
            page.get_by_role("button", name="Continue anyway", exact=True).click()
        expect_loaded(page, address)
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

        reason.fill("Record the starting values for future comparisons")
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
    check_stale_review(browser, live_server, h, "STALE_BASELINE")


def test_changed_workspace_revision_requires_a_new_baseline_review(browser, live_server, h):
    check_stale_review(browser, live_server, h, "STALE_REVISION")


def check_stale_review(browser, live_server, h, stale_code):
    draft = legacy_display_draft(h)
    path = f"/api/workspaces/{draft['id']}/baseline/refresh-preview"
    current = h.get("coordinator", path)
    reviewed = {
        **current, "unknown_omitted_sources": ["auto"], "unknown_sources": ["auto", "display"],
        "ready": False, "conflicts": ["display", "rules"],
        "changes": [{"source": "display", "status": "conflict", "safety": False},
                    {"source": "rules", "status": "conflict", "safety": True, "mandatory": True}],
    }
    if stale_code == "STALE_REVISION":
        reviewed["revision"] -= 1
    else:
        reviewed["comparison_hash"] = "0" * 64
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
            "Use department · mandatory safety rules stay with the department")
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
        assert refused.value.status == 409 and refused.value.json()["error"]["code"] == stale_code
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
