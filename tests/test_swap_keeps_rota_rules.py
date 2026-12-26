"""What was approved for one published rota, its rule adjustments and personal targets, holds for a swap on it too."""
from datetime import timedelta

import pytest
from sqlalchemy import event, func, select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import rota_adjustments, swaps
from apps.worker import main as worker
from .clock_support import freeze_clock
from .governance_support import identity, transition
from .test_agreed_swap_continuation import (agreed_by_an_earlier_release, all_hear, done_notices, expiry, newest, notices,
                                            sign_ins_stay, waiting_notices, watched)  # noqa: F401
from .test_block_quotas import quota
from .test_open_swaps import audience_ready
from .test_published_changes import change
from .test_staff_swaps import _w2a_swaps_pg_pool, _w2a_swaps_sqlite_pool, fixed_clock, h, pg  # noqa: F401
from .unit_seed import fast_publish, fast_shift, fast_workspace

SIGN_INS = ("staff", "staff_two", "staff_three")
KINDS = pytest.mark.parametrize("kind", ["give", "exchange"])
SUNDAY, EVENING, MONDAY, WEDNESDAY, THURSDAY = (
    (f"2026-10-{day}T{start}:00+02:00", f"2026-10-{day}T{end}:00+02:00")
    for day, start, end in (("04", "08:00", "12:00"), ("04", "16:00", "20:00"), ("05", "08:00", "12:00"),
                            ("07", "08:00", "12:00"), ("08", "08:00", "12:00")))


@pytest.fixture(params=["h", pytest.param("pg", marks=pytest.mark.postgres)], ids=["sqlite", "postgres"])
def both(request):
    return request.getfixturevalue(request.param)


def adjust(h, w, policy, **values):
    return h.command("coordinator", "workspace.rule_adjust", {"policy_id": policy["id"], "reason": "Agreed for this rota only",
                                                              **values}, w["id"], w["revision"])["workspace"]


def published(h, *, hours=14, target=False, prepare=None):
    """First person: Sunday and Monday mornings. Second: Sunday evening and Wednesday. Third: Thursday. Monday morning is
    12 hours after Sunday evening. The department asks for 11 hours of rest and this rota, with approval, for `hours`."""
    for name, person in zip(SIGN_INS[1:], h.seed["people"][1:]):
        identity(h, name, ["staff"], person)
    rest = h.policy({"kind": "min_rest", "hours": 11})
    goal = quota(h, scope={}, comparison="target", severity="advisory", amount=16, prorate_department_days=True) if target else None
    w, (a, b, c) = fast_workspace(h), h.seed["people"]
    for when, person in ((SUNDAY, a), (EVENING, b), (MONDAY, a), (WEDNESDAY, b), (THURSDAY, c)):
        w = fast_shift(h, w, *when, people=[person])["workspace"]
    if hours:
        w = adjust(h, w, rest, mode="set", amount=hours)
    if target:
        w = h.command("coordinator", "workspace.target_override", {"policy_id": goal["id"], "person_id": b, "amount": 6,
                      "reason": "Agreed for this person"}, w["id"], w["revision"])["workspace"]
    if prepare:
        w = prepare(w)
    return approved_and_published(h, w), rest


def approved_and_published(h, w):
    sent = h.lifecycle(w, "submit")
    done = h.command("approver", "workspace.approve", {"reason": "Accept what this rota needs", "decisions": [
        {"item_id": item["id"], "kind": "adjustment", "accept": True} for item in sent["review_items"]]},
        w["id"], sent["workspace"]["revision"])["workspace"]
    return h.lifecycle(done, "publish")["publication_id"]


def snapshot(h, publication):
    return h.get("coordinator", "/api/publications/" + publication)["snapshot"]


def seat(h, publication, when):
    shift = next(s for s in snapshot(h, publication)["shifts"] if swaps.aware(s["start"]) == swaps.aware(when[0]))
    return shift["participants"][0]


def offer(h, publication, when, to, kind, *, by="staff", status=200):
    return h.command(by, "swap.offer", {"kind": kind, "publication_id": publication, "assignment_id": seat(h, publication, when)["id"],
        "recipient_person_id": h.seed["people"][SIGN_INS.index(to)] if to else None, "reason": "",
        "expires_at": (m.now() + timedelta(days=1)).isoformat()}, status=status)


def agreed(h, publication, when, to, in_return, kind):
    row = offer(h, publication, when, to, kind)["swap"]
    row = (transition(h, row, "accept", to) if kind == "give" else transition(h, row, "counteroffer", to,
           {"assignment_id": seat(h, publication, in_return)["id"], "reason": ""}))["swap"]
    return transition(h, row, "confirm")["swap"]


def approved_values(rows):
    return [{key: value for key, value in row.items() if key != "inherited_from_publication_id"} for row in rows]


@KINDS
def test_a_swap_that_leaves_less_rest_than_this_rota_needs_is_refused_at_the_offer(both, kind):  # noqa: F811
    h = both  # noqa: F811
    publication, _ = published(h)
    options = h.get("staff", f"/api/swaps/options?kind={kind}&assignment_id={seat(h, publication, MONDAY)['id']}")
    choices = {row["id"]: row for row in options["recipients"]}
    second, third = h.seed["people"][1:]
    assert choices[second]["eligible"] is False and "MIN_REST" in {f["code"] for f in choices[second]["findings"]}
    refused = offer(h, publication, MONDAY, "staff_two", kind, status=422)["error"]
    assert refused["code"] == "SWAP_INELIGIBLE" and refused["details"]["findings"][0]["code"] == "MIN_REST"
    assert choices[third]["eligible"] is True


def test_an_open_offer_reaches_only_those_this_rota_allows(both):  # noqa: F811
    h = both  # noqa: F811
    publication, _ = published(h)
    row = offer(h, publication, MONDAY, None, "give")["swap"]
    with transaction(h.app.state.engine) as db:
        assert swaps.compute_audience(db, {"swap_id": row["id"]})["person_ids"] == [h.seed["people"][2]]
    assert transition(h, row, "accept", "staff_two", status=422)["error"]["code"] == "SWAP_INELIGIBLE"


def test_a_duty_in_return_for_an_open_offer_is_refused_the_same_way(both):  # noqa: F811
    h = both  # noqa: F811
    publication, _ = published(h)
    row = offer(h, publication, MONDAY, None, "exchange")["swap"]
    refused = transition(h, row, "counteroffer", "staff_two", {"assignment_id": seat(h, publication, WEDNESDAY)["id"],
                         "reason": ""}, status=422)["error"]
    assert refused["code"] == "SWAP_INELIGIBLE" and refused["details"]["findings"][0]["code"] == "MIN_REST"


@KINDS
def test_the_preparation_refuses_it_by_itself(both, monkeypatch, kind):  # noqa: F811
    """The consent is taken without its check, so that only the rota change that carries the swap can refuse it."""
    h = both  # noqa: F811
    publication, _ = published(h)
    monkeypatch.setattr(swaps, "require_eligible", lambda actor, result: None)
    row = agreed(h, publication, MONDAY, "staff_two", WEDNESDAY, kind)
    refused = transition(h, row, "prepare", "coordinator", status=422)["error"]
    assert refused["code"] == "SWAP_INVALID"
    assert "MIN_REST" in {f["code"] for f in refused["details"]["findings"]}


@pytest.mark.parametrize("step", ["submit", "publish"])
def test_the_checks_before_approval_and_publication_ask_for_the_rest_of_this_rota(both, step):  # noqa: F811
    """After the preparation, another rota puts the third person on the evening before: 12 hours of rest remain."""
    h = both  # noqa: F811
    publication, _ = published(h)
    row = agreed(h, publication, SUNDAY, "staff_three", THURSDAY, "give")
    w = transition(h, row, "prepare", "coordinator")["workspace"]
    if step == "publish":
        w = h.lifecycle(h.lifecycle(w, "submit")["workspace"], "approve", "approver")["workspace"]
    earlier = fast_workspace(h, start="2026-09-28", end="2026-10-04")
    earlier = fast_shift(h, earlier, "2026-10-03T16:00:00+02:00", "2026-10-03T20:00:00+02:00", people=[h.seed["people"][2]])["workspace"]
    fast_publish(h, earlier)
    refused = h.lifecycle(w, step, status=422)["error"]
    assert refused["code"] == "VALIDATION_FAILED"
    assert "MIN_REST" in {f["code"] for f in refused["details"]["findings"]}


@KINDS
def test_a_valid_swap_keeps_what_was_approved_and_the_next_change_is_held_to_it(both, kind):  # noqa: F811
    h = both  # noqa: F811
    publication, rest = published(h, target=True)
    before = snapshot(h, publication)["workspace"]
    assert [row["amount"] for row in before["rule_adjustments"]] == [14] and [row["amount"] for row in before["target_overrides"]] == [6]
    prepared = transition(h, agreed(h, publication, MONDAY, "staff_three", THURSDAY, kind), "prepare", "coordinator")["workspace"]
    assert h.detail(prepared)["review_items"] == []  # approved with the rota: nothing new to decide
    latest = h.publish(prepared)["publication_id"]
    after = snapshot(h, latest)["workspace"]
    for field in ("rule_adjustments", "target_overrides"):
        assert approved_values(after[field]) == approved_values(before[field])
        assert [row["inherited_from_publication_id"] for row in after[field]] == [publication]
    # The third person has Monday now. The second person still may not take it: as a swap, and as a coordinator's change.
    refused = offer(h, latest, MONDAY, "staff_two", "give", by="staff_three", status=422)["error"]
    assert refused["details"]["findings"][0]["code"] == "MIN_REST"
    monday = next(s for s in snapshot(h, latest)["shifts"] if swaps.aware(s["start"]) == swaps.aware(MONDAY[0]))
    changed = change(h, latest, monday, person_id=h.seed["people"][1])
    assert "MIN_REST" in {f["code"] for f in changed["change"]["must_fix"]}


@KINDS
def test_a_limit_switched_off_for_this_rota_refuses_no_swap(both, kind):  # noqa: F811
    h = both  # noqa: F811
    limit = quota(h, scope={"person_id": h.seed["people"][2]}, starts_on="2026-10-04", ends_on="2026-10-06",
                  comparison="maximum", amount=0)
    publication, _ = published(h, hours=None, prepare=lambda w: adjust(h, w, limit, mode="off"))
    row = agreed(h, publication, MONDAY, "staff_three", THURSDAY, kind)
    latest = h.publish(transition(h, row, "prepare", "coordinator")["workspace"])["publication_id"]
    assert [entry["mode"] for entry in snapshot(h, latest)["workspace"]["rule_adjustments"]] == ["off"]
    assert seat(h, latest, MONDAY)["person_id"] == h.seed["people"][2]


@pytest.mark.parametrize("where", ["draft", "submitted", "written later"])
def test_only_what_was_approved_with_the_published_rota_counts(both, where):  # noqa: F811
    h = both  # noqa: F811
    publication, rest = published(h, hours=None)
    if where == "written later":
        with transaction(h.app.state.engine, write=True) as db:
            row = db.get(m.Workspace, db.get(m.Publication, publication).workspace_id)
            row.rule_adjustments = [{"id": m.uid(), "policy_id": rest["id"], "policy_name": rest["name"], "mode": "set",
                                     "policy_revision": rest["revision"], "amount": 14, "reason": "Never approved"}]
    else:
        w = adjust(h, fast_workspace(h, base=publication), rest, mode="set", amount=14)
        if where == "submitted":
            assert h.lifecycle(w, "submit")["review_items"]
    row = agreed(h, publication, MONDAY, "staff_two", None, "give")
    prepared = transition(h, row, "prepare", "coordinator")["workspace"]
    assert prepared["rule_adjustments"] == []


def test_a_rota_without_adjustments_is_checked_and_prepared_as_before(both):  # noqa: F811
    h = both  # noqa: F811
    publication, _ = published(h, hours=None)
    with transaction(h.app.state.engine) as db:
        data = swaps.Eligibility(db, db.get(m.Publication, publication)).data
        assert data["workspace"]["rule_adjustments"] == [] and data["workspace"]["target_overrides"] == []
    prepared = transition(h, agreed(h, publication, MONDAY, "staff_two", None, "give"), "prepare", "coordinator")["workspace"]
    with transaction(h.app.state.engine) as db:
        stored = db.scalar(select(m.Workspace).where(m.Workspace.id == prepared["id"]))
        assert stored.rule_adjustments == [] and stored.target_overrides == []


STEPS = ("submit", "approve", "publish")
STOPPED = ("This swap's change does not hold the limits and targets exactly as they were approved for this rota. "
           "A coordinator or approver can decline it in Requests; then both people can agree again. "
           "Change limits or targets in a change of their own.")


def until(h, w, step):
    """The change of a swap taken through the review up to, not including, `step`."""
    for action in STEPS[:STEPS.index(step)]:
        w = h.lifecycle(w, action, "approver" if action == "approve" else "coordinator")["workspace"]
    return w


def take(h, w, step, status=200):
    return h.lifecycle(w, step, "approver" if step == "approve" else "coordinator", status=status)


def without(h, w, *fields):
    """The change as an earlier release prepared it."""
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Workspace, w["id"])
        for field in fields:
            setattr(row, field, [])


def everything(h, swap_id, workspace_id):
    with transaction(h.app.state.engine) as db:
        rows = db.get(m.SwapRequest, swap_id), db.get(m.Workspace, workspace_id)
        return [{column.name: getattr(row, column.name) for column in row.__table__.columns} for row in rows], [
            db.scalar(select(func.count()).select_from(model)) for model in (m.SwapEvent, m.Outbox, m.Approval, m.ReviewDecision, m.Publication)]


@KINDS
@pytest.mark.parametrize("step", STEPS)
def test_a_swap_prepared_by_an_earlier_release_is_stopped_and_can_be_agreed_again(both, monkeypatch, step, kind):  # noqa: F811
    h = both  # noqa: F811
    publication, _ = published(h, target=True)
    with monkeypatch.context() as earlier:
        earlier.setattr(rota_adjustments, "inherited_adjustments", lambda publication, field: [])
        earlier.setattr(rota_adjustments, "lost_adjustments", lambda workspace, publication: [])
        row = agreed(h, publication, MONDAY, "staff_three", THURSDAY, kind)
        prepared = transition(h, row, "prepare", "coordinator")
        row, w = prepared["swap"], until(h, prepared["workspace"], step)
    before = everything(h, row["id"], w["id"])
    refused = take(h, w, step, status=409)["error"]
    assert refused["code"] == "SWAP_RULES_MISSING"
    assert refused["message"] == STOPPED
    assert everything(h, row["id"], w["id"]) == before
    ended_and_agreed_again(h, publication, row, w, kind)


def ended_and_agreed_again(h, publication, row, w, kind):
    """The way out, to the end."""
    assert transition(h, row, "reject", "coordinator")["swap"]["status"] == "rejected"
    assert h.detail(w)["workspace"]["archived_at"]
    again = transition(h, agreed(h, publication, MONDAY, "staff_three", THURSDAY, kind), "prepare", "coordinator")["workspace"]
    latest = h.publish(again)["publication_id"]
    kept = snapshot(h, latest)
    assert [entry["amount"] for entry in kept["workspace"]["rule_adjustments"]] == [14]
    assert [entry["amount"] for entry in kept["workspace"]["target_overrides"]] == [6]
    assert seat(h, latest, MONDAY)["person_id"] == h.seed["people"][2]


@pytest.mark.parametrize("edit", ["another reason", "16 hours", "limit removed", "another target"])
def test_limits_and_targets_are_not_changed_inside_a_swap(both, edit):  # noqa: F811
    """Prepared as it should be, then edited in the swap's own change: that is a change of its own."""
    h = both  # noqa: F811
    publication, rest = published(h, target=True)
    prepared = transition(h, agreed(h, publication, MONDAY, "staff_three", None, "give"), "prepare", "coordinator")
    row, w = prepared["swap"], prepared["workspace"]
    if edit == "another target":
        goal = w["target_overrides"][0]
        w = h.command("coordinator", "workspace.target_override", {"policy_id": goal["policy_id"], "person_id": goal["person_id"],
                      "amount": 7, "reason": "Another number"}, w["id"], w["revision"])["workspace"]
    else:
        w = adjust(h, w, rest, **{"another reason": {"mode": "set", "amount": 14, "reason": "Said in other words"},
                                  "16 hours": {"mode": "set", "amount": 16}, "limit removed": {"mode": "clear"}}[edit])
    before = everything(h, row["id"], w["id"])
    refused = take(h, w, "submit", status=409)["error"]
    assert (refused["code"], refused["message"]) == ("SWAP_RULES_MISSING", STOPPED)
    assert everything(h, row["id"], w["id"]) == before
    ended_and_agreed_again(h, publication, row, w, "give")


@pytest.mark.parametrize("field", ["rule_adjustments", "target_overrides"])
def test_a_missing_limit_and_a_missing_target_each_stop_it(both, field):  # noqa: F811
    h = both  # noqa: F811
    publication, _ = published(h, target=True)
    w = transition(h, agreed(h, publication, MONDAY, "staff_three", None, "give"), "prepare", "coordinator")["workspace"]
    without(h, w, field)
    assert take(h, w, "submit", status=409)["error"]["code"] == "SWAP_RULES_MISSING"


def test_a_copy_with_other_ids_is_no_loss(both):  # noqa: F811
    h = both  # noqa: F811
    publication, _ = published(h, target=True)
    w = transition(h, agreed(h, publication, MONDAY, "staff_three", None, "give"), "prepare", "coordinator")["workspace"]
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Workspace, w["id"])
        for field in ("rule_adjustments", "target_overrides"):
            setattr(row, field, [{**entry, "id": m.uid(), "inherited_from_publication_id": m.uid()} for entry in getattr(row, field)])
    assert h.publish(w)["publication_id"]


@pytest.mark.parametrize("step", STEPS)
def test_a_rota_published_again_in_between_is_answered_as_before(both, monkeypatch, step):  # noqa: F811
    """The swap is out of date then. The answer is the same with and without the stop, and not that of the stop."""
    h = both  # noqa: F811
    publication, _ = published(h)
    with monkeypatch.context() as earlier:
        earlier.setattr(rota_adjustments, "inherited_adjustments", lambda publication, field: [])
        earlier.setattr(rota_adjustments, "lost_adjustments", lambda workspace, publication: [])
        w = transition(h, agreed(h, publication, MONDAY, "staff_three", None, "give"), "prepare", "coordinator")["workspace"]
        w = until(h, w, step)
    thursday = next(s for s in snapshot(h, publication)["shifts"] if swaps.aware(s["start"]) == swaps.aware(THURSDAY[0]))
    changed = change(h, publication, thursday, person_id=h.seed["people"][0])
    sent = h.command("coordinator", "publication.changes.submit", {"reason": "Another duty"}, target=publication,
                     revision=changed["workspace"]["revision"])
    h.lifecycle(h.lifecycle(sent["workspace"], "approve", "approver")["workspace"], "publish")
    answers = [take(h, w, step, status=(409, 422))["error"]["code"]]
    monkeypatch.setattr(rota_adjustments, "lost_adjustments", lambda workspace, publication: [])
    answers.append(take(h, w, step, status=(409, 422))["error"]["code"])
    assert answers[0] == answers[1] != "SWAP_RULES_MISSING"


def test_the_stop_reads_nothing_more_and_a_rota_without_adjustments_passes(h, monkeypatch):  # noqa: F811
    publication, _ = published(h, hours=None)
    w = transition(h, agreed(h, publication, MONDAY, "staff_two", None, "give"), "prepare", "coordinator")["workspace"]

    def statements():
        seen = []
        note = lambda *args: seen.append(args[2])  # noqa: E731
        event.listen(h.app.state.engine, "before_cursor_execute", note)
        try:
            with transaction(h.app.state.engine) as db:
                assert swaps.validate_publication(db, db.get(m.Workspace, w["id"])) is not None
        finally:
            event.remove(h.app.state.engine, "before_cursor_execute", note)
        return len(seen)
    with_it = statements()
    monkeypatch.setattr(rota_adjustments, "lost_adjustments", lambda workspace, publication: [])
    assert statements() == with_it
    assert h.publish(w)["publication_id"]


@pytest.mark.parametrize("complete", [False, True], ids=["without the limits", "with them"])
def test_an_expired_swap_waits_again_only_if_its_change_holds_what_was_approved(both, monkeypatch, complete):  # noqa: F811
    """Agreed, prepared and expired before the update (issue 4801). Nobody is asked to approve what can only be declined."""
    h = both  # noqa: F811
    publication, _ = published(h, target=True)
    with monkeypatch.context() as earlier:
        agreed_by_an_earlier_release(earlier)
        if not complete:
            earlier.setattr(rota_adjustments, "inherited_adjustments", lambda publication, field: [])
            earlier.setattr(rota_adjustments, "lost_adjustments", lambda workspace, publication: [])
        row = agreed(h, publication, MONDAY, "staff_three", THURSDAY, "give")
        prepared = transition(h, row, "prepare", "coordinator")
        until(h, prepared["workspace"], "approve")
    later = expiry(h, row["id"]) + timedelta(hours=1)
    freeze_clock(monkeypatch, lambda: later)
    before = everything(h, row["id"], prepared["workspace"]["id"])
    assert watched(h) == int(complete)
    state = h.get("staff", "/api/swaps/" + row["id"])["swap"]["effective_status"]
    assert state == ("reviewing" if complete else "expired")
    if not complete:
        assert everything(h, row["id"], prepared["workspace"]["id"]) == before


@pytest.mark.parametrize("swap", ["against the limits", "within the limits", "expired before"])
def test_a_swap_prepared_without_the_limits_meets_them_when_another_change_is_published(both, monkeypatch, swap):  # noqa: F811
    """Prepared by an earlier release, then something else is published. Its old change never goes on: it is prepared anew
    with what was approved for the rota, and ends with the reason where that refuses it."""
    h = both  # noqa: F811
    publication, _ = published(h)
    taker = "staff_two" if swap == "against the limits" else "staff_three"  # 12 or more than 14 hours after the last duty
    with monkeypatch.context() as earlier:
        agreed_by_an_earlier_release(earlier)
        earlier.setattr(rota_adjustments, "inherited_adjustments", lambda publication, field: [])
        earlier.setattr(rota_adjustments, "lost_adjustments", lambda workspace, publication: [])
        row = agreed(h, publication, MONDAY, taker, None, "give")
        prepared = transition(h, row, "prepare", "coordinator")["workspace"]
        until(h, prepared, "approve")
        earlier.setattr(worker, "watch_agreed_swaps", lambda _engine: 0)  # its worker knew nothing of this
        audience_ready(h)
    if swap == "expired before":
        later = expiry(h, row["id"]) + timedelta(hours=1)
        freeze_clock(monkeypatch, lambda: later)
    readers = ("staff", taker, "approver", "coordinator")
    told = {role: len(notices(h, role)) for role in readers}
    thursday = next(s for s in snapshot(h, publication)["shifts"] if swaps.aware(s["start"]) == swaps.aware(THURSDAY[0]))
    changed = change(h, publication, thursday, person_id=h.seed["people"][0])
    sent = h.command("coordinator", "publication.changes.submit", {"reason": "Another duty"}, target=publication,
                     revision=changed["workspace"]["revision"])
    latest = h.lifecycle(h.lifecycle(sent["workspace"], "approve", "approver")["workspace"], "publish")["publication_id"]
    audience_ready(h)
    watched(h)
    now = newest(h, row["id"])
    fresh = {role: len(notices(h, role)) - told[role] for role in readers}
    assert not [notice for role in readers for notice in waiting_notices(h, role) + done_notices(h, role)]
    if swap == "against the limits":
        assert now["status"] == "withdrawn" and set(fresh.values()) == {1}
        all_hear(h, "too little rest", about=taker, roles=readers)
    else:
        assert set(fresh.values()) == {0}
    if swap == "within the limits":
        assert now["status"] == "reviewing" and now["publication_id"] == latest and now["workspace_id"] != prepared["id"]
        with transaction(h.app.state.engine) as db:
            again = db.get(m.Workspace, now["workspace_id"])
            assert [entry["amount"] for entry in again.rule_adjustments] == [14]
            assert not rota_adjustments.lost_adjustments(again, db.get(m.Publication, latest))
        take(h, h.detail(now["workspace_id"])["workspace"], "approve")
    if swap == "expired before":
        assert now["id"] == row["id"] and now["effective_status"] == "expired"


def test_a_running_swap_prepared_without_the_limits_gets_a_change_that_can_be_approved(both, monkeypatch):  # noqa: F811
    """Agreed under an earlier release, its offer still open. No reminder is sent for an approval that nobody can give."""
    h = both  # noqa: F811
    publication, _ = published(h)
    with monkeypatch.context() as earlier:
        agreed_by_an_earlier_release(earlier)
        earlier.setattr(rota_adjustments, "inherited_adjustments", lambda publication, field: [])
        earlier.setattr(rota_adjustments, "lost_adjustments", lambda workspace, publication: [])
        row = agreed(h, publication, MONDAY, "staff_three", None, "give")
        prepared = transition(h, row, "prepare", "coordinator")["workspace"]
        until(h, prepared, "approve")
        earlier.setattr(worker, "watch_agreed_swaps", lambda _engine: 0)  # its worker knew nothing of this
        audience_ready(h)
    told = {role: len(notices(h, role)) for role in ("staff", "staff_three", "approver")}
    assert watched(h) == 1
    audience_ready(h)
    assert watched(h) == 0
    now = newest(h, row["id"])
    assert now["status"] == "reviewing" and now["workspace_id"] != prepared["id"] and now["publication_id"] == publication
    assert {role: len(notices(h, role)) for role in told} == told
    w = take(h, h.detail(now["workspace_id"])["workspace"], "approve")["workspace"]
    take(h, w, "publish")
    assert h.get("staff", "/api/swaps/" + now["id"])["swap"]["status"] == "published"
