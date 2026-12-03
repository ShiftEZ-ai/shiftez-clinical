"""Draft Snapshot UI coverage: choose a dependency-closed scope, reload it, and review refresh."""
import re

import pytest
from playwright.sync_api import expect

from apps.api import models as m
from apps.api.db import transaction
from apps.api.workspace_baselines import latest, verify
from .test_browser import browser, live_server, navigate, new_draft, save_dialog, sign_in  # noqa: F401
from .test_condition_count_contracts import condition, tree
from .test_publish_revised_mandatory import revise
from .test_rule_catalogue_v2_fairness import paused_target_draft, revise_personal_target
from .test_workspace_baselines import (conflicting_rule_draft, duty_review_draft, narrow_review_type, refresh_state,
                                       series_review_draft, set_review_time)

pytestmark = pytest.mark.browser
VIEWPORTS = [{"width": 1440, "height": 900}, {"width": 390, "height": 844}]


def open_review(page, draft):
    navigate(page, f"schedule/week/{draft['starts_on']}?edit={draft['id']}")
    page.get_by_role("button", name="Rota tools", exact=True).click()
    page.get_by_role("menuitem", name="Refresh draft baseline", exact=True).click()
    return page.get_by_role("dialog", name="Refresh draft baseline", exact=True)


def visible_value(container, text):
    value = container.get_by_text(text, exact=isinstance(text, str))
    value.scroll_into_view_if_needed()
    expect(value).to_be_visible()
    expect(value).to_be_in_viewport()


def rule_side(dialog, rule, side):
    section = dialog.locator("section").filter(has=dialog.page.get_by_text(rule["name"], exact=True))
    return section.get_by_text(side, exact=True).locator("..")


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
        apply = refresh.get_by_role("button", name="Apply refresh", exact=True)
        if all(c["status"] == "draft" for c in preview["changes"]):  # no department change: nothing to apply
            expect(refresh).to_contain_text("No department changes since this draft was created")
            expect(apply).to_have_count(0)
        else:
            expect(refresh.get_by_role("table")).to_be_visible()
            expect(refresh.get_by_role("columnheader", name="Decision")).to_be_visible()
            expect(refresh.get_by_label("Reason", exact=True)).to_have_value("")
            undecided = [c for c in preview["changes"] if c["status"] != "draft" and not c["safety"]]
            if undecided:
                expect(apply).to_be_disabled()
                expect(refresh.get_by_role("status")).to_have_text("Choose an outcome for each change")
        for words in ("frozen snapshot", "The preview is read-only", "No source groups", "source group"):
            expect(refresh).not_to_contain_text(words)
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


@pytest.mark.parametrize("viewport", VIEWPORTS, ids=["desktop", "phone"])
@pytest.mark.parametrize("stale", ["department", "revision"])
def test_stale_rule_review_requires_reload_and_a_new_apply(browser, live_server, h, viewport, stale):
    mandatory = stale == "department"
    draft, local, department = conflicting_rule_draft(h, mandatory=mandatory)
    context, page = sign_in(browser, live_server, "coordinator", viewport=viewport)
    try:
        dialog = open_review(page, draft)
        rule_row = dialog.get_by_role("row", name=re.compile("Rules and adjustments.*Conflict"))
        expect(rule_row).to_be_visible()
        expect(rule_row.get_by_text(local["name"], exact=True)).to_be_visible()
        expect(rule_row.get_by_text(department["name"], exact=True)).to_be_visible()
        expect(rule_row.get_by_text(re.compile(r"^At most 55 hours .*week"))).to_be_visible()
        choice = rule_row.get_by_label("Decision for Rules and adjustments")
        if mandatory:
            expect(rule_row).to_contain_text("mandatory rule")
            expect(choice).to_have_count(0)
        else:
            expect(choice).to_have_value("")
            choice.select_option("keep_draft")
        reason = dialog.get_by_label("Reason", exact=True)
        reason.fill("Adopt the first reviewed rules")
        if mandatory:
            extra = h.policy({"kind": "max_duties", "maximum": 4, "window": "week"}, severity="advisory")
            expect(rule_row.get_by_text(extra["name"], exact=True)).to_have_count(0)
            edited = draft
        else:
            edited = h.command("coordinator", "workspace.rule_adjust", {
                "policy_id": local["id"], "mode": "set", "amount": 52, "reason": "Revise the local limit independently",
            }, draft["id"], draft["revision"])["workspace"]
        apply = dialog.get_by_role("button", name="Apply refresh", exact=True)
        apply.click()
        expect(dialog).to_contain_text("The comparison changed" if mandatory else "Another session changed")
        expect(apply).to_have_count(0)
        expect(dialog.get_by_role("button", name="Retry", exact=True)).to_have_count(0)
        unchanged = h.detail(draft)["workspace"]
        assert unchanged["revision"] == edited["revision"] and unchanged["baseline"]["id"] == draft["baseline"]["id"]
        assert unchanged["rule_adjustments"] == edited["rule_adjustments"]
        dialog.get_by_role("button", name="Reload comparison", exact=True).click()
        expect(reason).to_have_value("")
        expect(apply).to_be_visible()
        if mandatory:
            expect(rule_row.get_by_text(extra["name"], exact=True)).to_be_visible()
            expect(rule_row.get_by_text(re.compile(r"^At most 4 duties .*week"))).to_be_visible()
        else:
            expect(rule_row.get_by_text(re.compile(r"^At most 52 hours .*week"))).to_be_visible()
            expect(choice).to_have_value("")
            expect(apply).to_be_disabled()
            choice.select_option("use_department")
        before_apply = h.detail(draft)["workspace"]
        assert before_apply["revision"] == edited["revision"] and before_apply["baseline"]["id"] == draft["baseline"]["id"]
        reason.fill("Adopt the updated department rules")
        save_dialog(dialog, "Apply refresh")
        saved = h.detail(draft)["workspace"]
        assert saved["revision"] == edited["revision"] + 1 and saved["baseline"]["id"] != draft["baseline"]["id"]
        assert saved["rule_adjustments"] == edited["rule_adjustments"]
        rules = {p["id"]: p["definition"]["rule"] for p in h.snapshot(saved)["policies"]}
        assert rules[local["id"]]["hours"] == (55 if mandatory else 52)
        assert department["id"] in rules
        if mandatory:
            assert rules[extra["id"]]["maximum"] == 4
    finally:
        context.close()


@pytest.mark.parametrize("viewport", VIEWPORTS, ids=["desktop", "phone"])
def test_review_displays_condition_operators_and_saves_the_selected_defaults(browser, live_server, h, viewport):
    restriction = h.policy({"kind": "restriction"}, {"conditions": tree(condition())})
    ranks = [h.configure("categories", {"name": name, "starts_on": "2020-01-01"})["record"]
             for name in ("Baseline rank A", "Baseline rank B", "Baseline rank C")]
    rank_ids = [r["id"] for r in ranks]
    capacity = h.policy({"kind": "supervision_limit", "mode": "capacity", "maximum": 2,
        "trainee_category_ids": rank_ids[:2], "overflow_maximum": 1, "overflow_category_ids": rank_ids[:2]})

    def defaults(cap, mode, animation):
        with transaction(h.app.state.engine, write=True) as db:
            dept = db.get(m.Department, h.seed["department_id"])
            dept.generation_defaults = {"scoring": {"wish_debt_cap": cap}, "mode": mode}
            dept.display_settings = {"autoschedule_animation": {"mode": animation}}
            dept.revision += 1

    defaults(2, "fill_gaps", "off")
    draft = h.workspace("Review rule scope and department settings")
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Policy, restriction["id"])
        row.definition = {**row.definition, "scope": {**row.definition["scope"], "conditions": tree(condition(op="all"))}}
        row.revision += 1
        row = db.get(m.Policy, capacity["id"])
        row.definition = {**row.definition, "rule": {**row.definition["rule"], "overflow_category_ids": rank_ids}}
        row.revision += 1
        db.get(m.Organisation, h.seed["organisation_id"]).input_revision += 1
    defaults(6, "rebalance", "fly")
    reason = "Adopt the new run defaults and keep the draft display"
    context, page = sign_in(browser, live_server, "coordinator", viewport=viewport)
    try:
        dialog = open_review(page, draft)
        paired = dialog.get_by_label("Decision for Score and fairness / Auto-schedule settings", exact=True)
        display = dialog.get_by_label("Decision for Display defaults", exact=True)
        apply = dialog.get_by_role("button", name="Apply refresh", exact=True)
        for cap in (6, 7):
            for side, operator in (("Saved baseline", "Tag is any of night_capable, senior"),
                                   ("Department", "Tag has all of night_capable + senior")):
                details = rule_side(dialog, restriction, side)
                details.locator("summary").click()
                visible_value(details, re.compile("^" + re.escape(operator) + " · every day"))
                ranks_side = rule_side(dialog, capacity, side)
                ranks_side.locator("summary").click()
                shown = ranks[:2] if side == "Saved baseline" else ranks
                visible_value(ranks_side, "Extra places for · " + "; ".join(r["name"] for r in shown))
                visible_value(ranks_side, "Extra places · 1")
            visible_value(dialog, re.compile("Catch-up for declined wishes"))
            for words in ("Saved baseline · 2", f"Department · {cap}", "Saved baseline · Keep assignments and fill gaps",
                          "Department · Rebalance unlocked assignments", "Saved baseline · off", "Department · fly"):
                visible_value(dialog, words)
            expect(dialog.get_by_role("combobox")).to_have_count(2)
            expect(paired).to_have_value("")
            expect(display).to_have_value("")
            expect(apply).to_be_disabled()
            expect(dialog.get_by_label("Reason", exact=True)).to_have_value("")
            paired.select_option("keep_draft" if cap == 6 else "use_department")
            display.select_option("use_department" if cap == 6 else "keep_draft")
            dialog.get_by_label("Reason", exact=True).fill("  " + reason + "  ")
            if cap == 6:
                defaults(7, "rebalance", "fly")
                before = refresh_state(h, draft)
                apply.click()
                expect(dialog).to_contain_text("The comparison changed")
                expect(apply).to_have_count(0)
                expect(dialog.get_by_role("button", name="Retry", exact=True)).to_have_count(0)
                assert refresh_state(h, draft) == before
                dialog.get_by_role("button", name="Reload comparison", exact=True).click()
        review = h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/refresh-preview")
        assert refresh_state(h, draft) == before
        save_dialog(dialog, "Apply refresh")
        workspace, rows, events = refresh_state(h, draft)
        assert workspace["revision"] == draft["revision"] + 1 and rows[:-1] == before[1]
        assert events[-1].reason == reason
        audit = events[-1].detail["baseline_refresh"]
        assert audit["comparison_hash"] == review["comparison_hash"] and audit["snapshot_hash"] == rows[-1][1]
        assert audit["decisions"] == {"rules": "use_department", "display": "keep_draft",
                                      "score": "use_department", "auto": "use_department"}
        with transaction(h.app.state.engine) as db:
            saved = verify(latest(db, draft["id"]))
            dept = saved["departments"][h.seed["department_id"]]
            assert dept["generation_defaults"] == {"scoring": {"wish_debt_cap": 7}, "mode": "rebalance"}
            assert dept["display_settings"]["autoschedule_animation"]["mode"] == "off"
            rule, = [r for r in saved["policies"] if r["id"] == restriction["id"]]
            assert rule["definition"]["scope"]["conditions"]["conditions"][0]["op"] == "all"
            policy = next(r for r in saved["policies"] if r["id"] == capacity["id"])
            assert policy["definition"]["rule"]["overflow_category_ids"] == rank_ids
    finally:
        context.close()


@pytest.mark.parametrize("viewport", VIEWPORTS, ids=["desktop", "phone"])
def test_review_reloads_personal_target_for_a_locally_paused_goal(browser, live_server, h, viewport):
    draft, source = paused_target_draft(h)
    context, page = sign_in(browser, live_server, "coordinator", viewport=viewport)
    try:
        dialog = open_review(page, draft)
        for amount in (7, 9):
            for side, target in (("Saved baseline", 7), ("Department", amount)):
                section = rule_side(dialog, source, side)
                section.locator("summary").click()
                visible_value(section, re.compile(r"^person amounts · .+ · " + str(target) + "$"))
            expect(rule_side(dialog, source, "This draft")).to_have_text("This draft · No active rule")
            choice = dialog.get_by_label("Decision for Display defaults", exact=True)
            expect(choice).to_have_value("")
            choice.select_option("use_department")
            reason = dialog.get_by_label("Reason", exact=True)
            expect(reason).to_have_value("")
            reason.fill("  Accept the reviewed display setting  ")
            if amount == 7:
                revise_personal_target(h)
                before = refresh_state(h, draft)
                dialog.get_by_role("button", name="Apply refresh", exact=True).click()
                expect(dialog).to_contain_text("The comparison changed")
                assert refresh_state(h, draft) == before
                dialog.get_by_role("button", name="Reload comparison", exact=True).click()
        save_dialog(dialog, "Apply refresh")
        workspace, rows, events = refresh_state(h, draft)
        assert rows[:-1] == before[1] and workspace["rule_adjustments"] == before[0]["rule_adjustments"]
        assert events[-1].reason == "Accept the reviewed display setting"
    finally:
        context.close()


@pytest.mark.parametrize("viewport", VIEWPORTS, ids=["desktop", "phone"])
def test_planner_reviews_fresh_duty_and_place_values_before_saving(browser, live_server, h, viewport):
    draft, duty, room = duty_review_draft(h)
    context, page = sign_in(browser, live_server, "coordinator", viewport=viewport)
    try:
        dialog = open_review(page, draft)
        choice = dialog.get_by_label("Decision for Duties and places", exact=True)
        reason = dialog.get_by_label("Reason", exact=True)
        apply = dialog.get_by_role("button", name="Apply refresh", exact=True)
        for start in ("09:00", "10:00"):
            timed = dialog.locator("section").filter(has=page.get_by_text(re.compile("^Timed duty · ")))
            place = dialog.locator("section").filter(has=page.get_by_text(re.compile("^" + re.escape(room["name"]) + " · ")))
            for label in ("definition › default timing › start time", "Saved baseline · 08:00",
                          "Department · " + start, "This draft · 08:00"):
                visible_value(timed, label)
            for label in ("capacity", "Saved baseline · 4", "Department · 2", "This draft · 2"):
                visible_value(place, label)
            expect(choice).to_have_value("")
            expect(reason).to_have_value("")
            expect(apply).to_be_disabled()
            choice.select_option("keep_draft" if start == "09:00" else "use_department")
            reason.fill("  Adopt the reviewed time and capacity  ")
            if start == "09:00":
                set_review_time(h, duty, "10:00")
                before = refresh_state(h, draft)
                apply.click()
                expect(dialog).to_contain_text("The comparison changed")
                expect(apply).to_have_count(0)
                assert refresh_state(h, draft) == before
                dialog.get_by_role("button", name="Reload comparison", exact=True).click()
        review = h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/refresh-preview")
        assert refresh_state(h, draft) == before
        save_dialog(dialog, "Apply refresh")
        with transaction(h.app.state.engine) as db:
            saved = verify(latest(db, draft["id"]))
            assert saved["types"][duty["id"]]["definition"]["default_timing"]["start_time"] == "10:00"
            assert saved["locations"][room["id"]]["capacity"] == 2
        workspace, rows, events = refresh_state(h, draft)
        assert workspace["revision"] == draft["revision"] + 1 and rows[:-1] == before[1]
        assert events[-1].reason == "Adopt the reviewed time and capacity"
        audit = events[-1].detail["baseline_refresh"]
        assert audit["comparison_hash"] == review["comparison_hash"] and audit["decisions"] == {"duties": "use_department"}
        assert audit["snapshot_hash"] == rows[-1][1]
    finally:
        context.close()


@pytest.mark.parametrize("viewport", VIEWPORTS, ids=["desktop", "phone"])
def test_planner_can_reconcile_saved_series_values_after_a_type_change(browser, live_server, h, viewport):
    draft, duty, series, names = series_review_draft(h)
    context, page = sign_in(browser, live_server, "coordinator", viewport=viewport)
    try:
        dialog = open_review(page, draft)
        section = dialog.locator("section").filter(has=page.get_by_text(re.compile("^" + re.escape(series["name"]) + " · ")))
        choice = dialog.get_by_label("Decision for Duties and places", exact=True)
        reason = dialog.get_by_label("Reason", exact=True)
        for fresh in (False, True):
            for words in ("Saved baseline · Early", "Department · Late", "This draft · Early",
                          "Saved baseline · " + names[0], "Department · " + names[1], "This draft · " + names[0]):
                visible_value(section, words)
            expect(choice).to_have_value("")
            expect(reason).to_have_value("")
            if fresh:
                visible_value(section, "The saved series values do not fit the duty type used in this draft.")
            choice.select_option("use_department" if fresh else "keep_draft")
            reason.fill("  Use the reviewed series  ")
            if not fresh:
                narrow_review_type(h, duty)
                state = refresh_state(h, draft)
                dialog.get_by_role("button", name="Apply refresh", exact=True).click()
                expect(dialog).to_contain_text("The comparison changed")
                assert refresh_state(h, draft) == state
                dialog.get_by_role("button", name="Reload comparison", exact=True).click()
        save_dialog(dialog, "Apply refresh")
        with transaction(h.app.state.engine) as db:
            saved = verify(latest(db, draft["id"]))
            definition = next(r["definition"] for r in saved["recurring_series"] if r["id"] == series["id"])
            assert definition["attributes"] == {"track": "Late"} and definition["default_person_ids"] == [h.seed["people"][1]]
            assert saved["types"][duty["id"]]["definition"]["fields"][0]["options"] == ["Late"]
        _, rows, events = refresh_state(h, draft)
        assert rows[:-1] == state[1] and events[-1].reason == "Use the reviewed series"
        assert events[-1].detail["baseline_refresh"]["decisions"] == {"duties": "use_department"}
    finally:
        context.close()


def test_failed_department_change_read_can_be_retried(browser, live_server, h):
    draft = h.workspace("Retry a comparison")
    h.policy({"kind": "max_hours", "hours": 50, "window": "week"}, severity="advisory")
    context, page = sign_in(browser, live_server, "coordinator")
    try:
        path = f"/api/workspaces/{draft['id']}/baseline/refresh-preview"
        reads = []
        page.on("request", lambda read: reads.append(read.url) if read.url.endswith(path) else None)
        page.route("**" + path, lambda route: route.fulfill(status=500, json={"error": {
            "code": "SERVER_ERROR", "message": "Unable to check changes"}}), times=1)
        navigate(page, f"schedule/week/{draft['starts_on']}?edit={draft['id']}", alert=True)
        retry = page.get_by_role("button", name="Retry checking department changes", exact=True)
        expect(retry).to_be_visible()
        navigate(page, f"schedule/month/{draft['starts_on']}?edit={draft['id']}", alert=True)
        expect(retry).to_be_visible()
        assert len(reads) == 1
        with page.expect_response(lambda reply: reply.url.endswith(path) and reply.status == 200):
            retry.click()
        expect(retry).to_have_count(0)
        expect(page.get_by_role("button", name="1 department change since this draft was created", exact=True)).to_be_visible()
        assert len(reads) == 2
    finally:
        context.close()
