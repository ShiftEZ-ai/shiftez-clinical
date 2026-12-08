"""Decision chronology uses recorded events, never the dates a request is about."""
from .clock_support import freeze_clock
from datetime import date, datetime, timedelta, timezone
import importlib
import json
from itertools import count

from alembic import command
import pytest
from sqlalchemy import MetaData, select

from apps.api import models as m
from apps.api.db import make_engine, transaction
from apps.api.services import availability, availability_patterns
from packages.domain.time import aware
from scripts.manage import alembic_config
from .migration_support import historical_seed, without_installation_admin_backfill
from .test_email_migration import migration_url  # noqa: F401
from .test_overtime_volunteer import offer, offer_rule
from .test_request_decide_many import decide, pattern_row, request_row
from .test_requests_search import both, read  # noqa: F401
from .test_staff_swaps import source_pair


AT = datetime(2026, 10, 3, 9, tzinfo=timezone.utc)


def emitted_clock(monkeypatch, *, tied):
    """Control the shared provider before insertion, including already-bound audit defaults."""
    from packages.domain import time as clock

    fixed, stamps = AT - clock._offset, count()
    class EmittedDatetime(datetime):
        fromisoformat = staticmethod(datetime.fromisoformat)
        combine = staticmethod(datetime.combine)

        @classmethod
        def now(cls, tz=None):
            instant = fixed + timedelta(seconds=0 if tied else next(stamps))
            return instant.astimezone(tz) if tz else instant.replace(tzinfo=None)

    monkeypatch.setattr(clock, "datetime", EmittedDatetime)


@pytest.mark.parametrize("decision,role", [("approve", "approver"), ("reject", "approver"), ("withdraw", "staff")])
def test_request_decision_undo_and_redecision_use_actual_instants(both, monkeypatch, decision, role):
    h = both
    row = request_row(h, kind="meeting")
    assert row["decided_at"] is None
    freeze_clock(monkeypatch, lambda: AT)
    decided = h.command(role, "request.decide", {"decision": decision, "reason": "Reviewed now"},
                        row["id"], row["revision"])["record"]
    assert aware(decided["decided_at"]) == AT
    assert aware(h.get("staff", "/api/requests/all?id=" + row["id"])["item"]["decided_at"]) == AT
    assert aware(h.get("staff", "/api/home")["my_requests"][0]["decided_at"]) == AT
    undone = h.command(role, "request.undo", {"reason": "Return to waiting"}, row["id"], decided["revision"])["record"]
    assert undone["decided_at"] is None
    freeze_clock(monkeypatch, lambda: AT + timedelta(hours=1))
    again = h.command("approver", "request.decide", {"decision": "reject", "reason": "Reviewed again"},
                      row["id"], undone["revision"])["record"]
    assert aware(again["decided_at"]) == AT + timedelta(hours=1)


def test_mixed_batch_and_weekly_end_restore_preserve_decision_chronology(both, monkeypatch):
    h = both
    rows = [request_row(h, kind="meeting"), pattern_row(h)]
    freeze_clock(monkeypatch, lambda: AT)
    reply = decide(h, rows, role="admin")
    assert all(aware(row["decided_at"]) == AT for row in reply["records"])
    weekly = reply["records"][1]
    freeze_clock(monkeypatch, lambda: AT + timedelta(hours=1))
    ended = h.command("staff", "availability_pattern.end", {"reason": "End weekly"},
                      weekly["id"], weekly["revision"])["pattern"]
    assert aware(ended["decided_at"]) == AT + timedelta(hours=1)
    restored = h.command("staff", "availability_pattern.restore", {"reason": "Restore weekly"},
                         ended["id"], ended["revision"])["pattern"]
    assert aware(restored["decided_at"]) == AT
    undone = h.command("admin", "availability_pattern.undo", {"reason": "Undo approval"},
                       restored["id"], restored["revision"])["pattern"]
    assert undone["decided_at"] is None
    direct = h.command("coordinator", "availability_pattern.propose", {
        "person_id": h.seed["people"][1], "weekdays": [1], "start_time": "13:00", "end_time": "17:00",
        "starts_on": "2026-10-01"})["pattern"]
    assert direct["status"] == "active" and aware(direct["decided_at"]) == AT + timedelta(hours=1)
    freeze_clock(monkeypatch, lambda: AT + timedelta(hours=2))
    reapproved = h.command("coordinator", "availability_pattern.decide", {"decision": "approve", "reason": "Fresh weekly decision"},
                          undone["id"], undone["revision"])["pattern"]
    assert aware(reapproved["decided_at"]) == AT + timedelta(hours=2)


@pytest.mark.parametrize("missing_metadata", [False, True])
def test_overtime_undo_withdrawal_restores_original_approval_time(both, monkeypatch, missing_metadata):
    h = both
    offer_rule(h)
    row = offer(h)["record"]
    freeze_clock(monkeypatch, lambda: AT)
    approved = h.command("coordinator", "request.decide", {"decision": "approve", "reason": "Approve offer"},
                         row["id"], row["revision"])["record"]
    freeze_clock(monkeypatch, lambda: AT + timedelta(hours=1))
    withdrawn = h.command("staff", "request.decide", {"decision": "withdraw", "reason": "Withdraw offer"},
                          row["id"], approved["revision"])["record"]
    assert aware(withdrawn["decided_at"]) == AT + timedelta(hours=1)
    expected = aware(approved["decided_at"])
    if missing_metadata:
        with transaction(h.app.state.engine, write=True) as db:
            stored = db.get(m.RequestRecord, row["id"])
            stored.overtime = {key: value for key, value in stored.overtime.items() if key != "previous_decided_at"}
            events = list(db.scalars(select(m.AuditEvent).where(m.AuditEvent.target_id == row["id"],
                m.AuditEvent.action == "request.decide").order_by(m.AuditEvent.created_at)))
            stored.decided_at = events[-1].created_at
    restored = h.command("staff", "request.undo", {"reason": "Restore approved offer"},
                         row["id"], withdrawn["revision"])["record"]
    assert restored["status"] == "approved" and aware(restored["decided_at"]) == expected


@pytest.mark.parametrize("direct", [False, True])
def test_legacy_weekly_restore_recovers_approval_from_before_end_audit(both, direct):
    h = both
    if direct:
        row = h.command("coordinator", "availability_pattern.propose", {"person_id": h.seed["people"][0],
            "weekdays": [1], "start_time": "13:00", "end_time": "17:00", "starts_on": "2026-10-01"})["pattern"]
    else:
        row = pattern_row(h)
        row = h.command("coordinator", "availability_pattern.decide", {"decision": "approve", "reason": "Weekly approved"},
                        row["id"], row["revision"])["pattern"]
    with transaction(h.app.state.engine, write=True) as db:
        event = db.scalar(select(m.AuditEvent).where(m.AuditEvent.action == (
            "availability_pattern.propose" if direct else "availability_pattern.decide")))
        expected = aware(event.created_at)
        stored = db.get(m.AvailabilityPattern, row["id"])
        db.add(m.DefinitionHistory(department_id=h.seed["department_id"], kind="availability_pattern.before_end",
            object_id=row["id"], object_revision=row["revision"], snapshot={"status": "active"},
            actor_id=h.seed["identities"]["staff"], reason="Legacy end", created_at=expected + timedelta(seconds=1)))
        stored.status, stored.revision, stored.decided_at = "ended", row["revision"] + 1, expected + timedelta(seconds=1)
    restored = h.command("staff", "availability_pattern.restore", {"reason": "Restore legacy weekly"},
                         row["id"], row["revision"] + 1)["pattern"]
    assert restored["status"] == "active" and aware(restored["decided_at"]) == expected


@pytest.mark.parametrize("direction", ["asc", "desc"])
def test_decided_sort_pages_complete_history_and_keeps_unknown_last(both, direction):
    h = both
    with transaction(h.app.state.engine, write=True) as db:
        rows = []
        for number in range(205):
            row = m.RequestRecord(department_id=h.seed["department_id"], person_id=h.seed["people"][0],
                kind="meeting", start=AT + timedelta(days=300 - number), end=AT + timedelta(days=301 - number),
                private_reason="Hidden history", created_by=h.seed["identities"]["staff"], status="approved",
                decided_at=AT + timedelta(minutes=number // 2) if number < 203 else None)
            rows.append(row)
        weekly = m.AvailabilityPattern(department_id=h.seed["department_id"], person_id=h.seed["people"][0],
            weekdays=[1], start_time="13:00", end_time="17:00", starts_on=date(2026, 1, 1), status="active",
            created_by=h.seed["identities"]["coordinator"], decided_at=AT + timedelta(minutes=70))
        db.add_all([*rows, weekly])
        db.flush()
        expected = [("request", row.id, row.decided_at) for row in rows] + [("pattern", weekly.id, weekly.decided_at)]
    expected.sort(key=lambda row: (row[0], row[1]))
    known = sorted((row for row in expected if row[2] is not None), key=lambda row: row[2], reverse=direction == "desc")
    expected = known + [row for row in expected if row[2] is None]
    actual = [row for offset in (0, 100, 200)
              for row in read(h, "staff", sort_by="decided", sort_direction=direction, offset=offset)["items"]]
    assert [row["id"] for row in actual] == [row[1] for row in expected]
    assert [row["decided_at"] for row in actual[-2:]] == [None, None]


def test_other_request_kinds_expose_evidence_time_without_request_date_fallback(both):
    h = both
    recorded = h.command("coordinator", "availability.record", {"person_id": h.seed["people"][0],
        "kind": "actual_absence", "start": "2026-11-01T08:00:00+02:00", "end": "2026-11-01T10:00:00+02:00",
        "private_reason": "Synthetic recorded absence"})["record"]
    wish = h.command("staff", "wish.create", {"person_id": h.seed["people"][0], "first_day": "2026-11-03",
        "last_day": "2026-11-03", "kind": "prefer_off", "points": 1, "note": "Synthetic wish"})["wish"]
    assert h.get("staff", "/api/requests/all?id=" + wish["id"])["item"]["decided_at"] is None
    wish = h.command("staff", "wish.withdraw", {"reason": "Withdraw synthetic wish"}, wish["id"], wish["revision"])["wish"]
    with transaction(h.app.state.engine) as db:
        audit = db.scalar(select(m.AuditEvent).where(m.AuditEvent.target_id == wish["id"], m.AuditEvent.action == "wish.withdraw"))
        expected = aware(audit.created_at)
    items = {row["id"]: row for row in read(h, "staff", sort_by="decided", sort_direction="desc")["items"]}
    assert aware(items[recorded["id"]]["decided_at"]) == aware(recorded["created_at"])
    assert aware(items[wish["id"]]["decided_at"]) == expected


def test_swap_and_published_wish_decision_times_use_their_immutable_events(both):
    h = both
    publication, first, _, _ = source_pair(h)
    swap = h.command("staff", "swap.offer", {"kind": "give", "publication_id": publication,
        "assignment_id": first, "recipient_person_id": h.seed["people"][1],
        "expires_at": (m.now() + timedelta(hours=2)).isoformat(), "reason": "Synthetic decision chronology"})["swap"]
    assert h.get("staff", "/api/requests/all?id=" + swap["id"])["item"]["decided_at"] is None
    withdrawn = h.command("staff", "swap.withdraw", {"reason": "Withdraw offer"}, swap["id"], swap["revision"])["swap"]
    with transaction(h.app.state.engine, write=True) as db:
        event = db.scalar(select(m.SwapEvent).where(m.SwapEvent.swap_id == swap["id"], m.SwapEvent.action == "withdraw"))
        withdrawn_at = aware(event.created_at)
        published_at = aware(db.get(m.Publication, publication).created_at)
        wish = m.StaffWish(department_id=h.seed["department_id"], person_id=h.seed["people"][0],
            first_day=date(2026, 11, 3), last_day=date(2026, 11, 3), kind="prefer_off", points=1, note="Synthetic outcome",
            status="open", outcome="declined", publication_id=publication, created_by=h.seed["identities"]["staff"])
        db.add(wish)
        db.flush()
        wish_id = wish.id
    assert aware(h.get("staff", "/api/requests/all?id=" + swap["id"])["item"]["decided_at"]) == withdrawn_at
    assert aware(h.get("staff", "/api/requests/all?id=" + wish_id)["item"]["decided_at"]) == published_at
    reopened = h.command("staff", "swap.undo", {"reason": "Undo withdrawal"}, swap["id"], withdrawn["revision"])["swap"]
    with transaction(h.app.state.engine) as db:
        assert aware(db.scalar(select(availability._decision_time("swap")).where(m.SwapRequest.id == swap["id"]))) == withdrawn_at
    accepted = h.command("staff_two", "swap.accept", {"reason": "Accept transfer"}, reopened["id"], reopened["revision"])["swap"]
    h.command("staff_two", "swap.undo", {"reason": "Undo acceptance"}, accepted["id"], accepted["revision"])
    with transaction(h.app.state.engine) as db:
        event = db.scalar(select(m.SwapEvent).where(m.SwapEvent.swap_id == accepted["id"], m.SwapEvent.action == "undo"))
        assert aware(db.scalar(select(availability._decision_time("swap")).where(m.SwapRequest.id == accepted["id"]))) == aware(event.created_at)


def test_collection_multi_sort_applies_all_keys_before_paging(both):
    h = both
    with transaction(h.app.state.engine, write=True) as db:
        rows = []
        for number in range(205):
            row = m.RequestRecord(department_id=h.seed["department_id"], person_id=h.seed["people"][0],
                kind="meeting" if number % 2 else "leave", start=AT + timedelta(days=number),
                end=AT + timedelta(days=number + 1), private_reason="Synthetic multi sort", status="approved",
                created_by=h.seed["identities"]["staff"], decided_at=AT + timedelta(minutes=number // 3))
            rows.append(row)
        db.add_all(rows)
        db.flush()
        expected = sorted(rows, key=lambda row: row.id)
        expected.sort(key=lambda row: row.start)
        expected.sort(key=lambda row: row.decided_at, reverse=True)
        expected.sort(key=lambda row: "leave" if row.kind == "leave" else "other")
        ids = [row.id for row in expected]
    selection = json.dumps({"sort": ["type", "asc"], "then_sort": [["decided_at", "desc"], ["start", "asc"]]})
    actual = [row for offset in (0, 100, 200)
              for row in read(h, "staff", filter=selection, offset=offset)["items"]]
    assert [row["id"] for row in actual] == ids


def test_migration_backfills_matching_audit_only_and_preserves_existing_evidence(migration_url):
    config = alembic_config(migration_url)
    command.upgrade(config, "0113_department_quota_calendar")
    engine = make_engine(migration_url)
    try:
        before = MetaData()
        before.reflect(engine)
        with transaction(engine, write=True) as db:
            seed = historical_seed(db)
            bind = db.connection()
            requests, patterns, events = (before.tables[key] for key in ("requests", "availability_patterns", "audit_events"))
            common = {"revision": 2, "created_at": AT, "department_id": seed["department_id"]}
            for key, status in (("decided", "approved"), ("waiting", "submitted"), ("unknown", "approved"),
                                ("withdrawn", "withdrawn"), ("restored", "approved"), ("superseded", "approved")):
                bind.execute(requests.insert().values(**common, id=key, person_id=seed["people"][0], kind="meeting",
                    start=AT + timedelta(days=50), end=AT + timedelta(days=51), private_reason="Preserved reason",
                    status=status, created_by=seed["identities"]["staff"],
                    decided_by=seed["identities"]["staff" if key == "restored" else "approver"],
                    decision_reason="Original approval", counts_as_unavailable=True))
            bind.execute(patterns.insert().values(**common, id="weekly", person_id=seed["people"][0],
                weekdays=[1], start_time="13:00", end_time="17:00", starts_on=date(2026, 1, 1), note="Preserved weekly",
                status="active", created_by=seed["identities"]["coordinator"], decided_by=seed["identities"]["coordinator"]))
            for key in ("decided", "waiting"):
                bind.execute(events.insert().values(**common, id="audit-" + key, target_id=key,
                    action="request.decide", actor_id=seed["identities"]["approver"], reason="Original approval",
                    detail={"batch_id": "retained-batch"}, correlation_id="retained-correlation"))
            receipts = before.tables["command_receipts"]
            bind.execute(receipts.insert().values(**common, id="receipt-weekly", command_kind="availability_pattern.propose",
                required_roles=["coordinator"], actor_id=seed["identities"]["coordinator"], key="receipt-weekly",
                payload_hash="f" * 64, result={"pattern": {"id": "weekly", "status": "active"}}))
            bind.execute(events.insert().values(**common, id="audit-weekly", target_id=None,
                action="availability_pattern.propose", actor_id=seed["identities"]["coordinator"], reason="Direct recording",
                detail={"receipt_id": "receipt-weekly"}, correlation_id="retained-correlation"))
            for key, states, decider in (
                    ("withdrawn", ["withdrawn"], "staff"),
                    ("restored", ["approved", "withdrawn", "approved"], "staff"),
                    ("superseded", ["approved", "submitted", "approved"], "approver")):
                for number, status in enumerate(states):
                    action = "request.undo" if (key == "restored" and number == 2 or key == "superseded" and number == 1) else "request.decide"
                    receipt = "receipt-" + key + str(number)
                    stamp = {**common, "created_at": AT + timedelta(hours=number)}
                    result = {"records": [{"id": key, "source": "request", "status": status}]}
                    bind.execute(receipts.insert().values(**stamp, id=receipt, command_kind=action, required_roles=[decider],
                        actor_id=seed["identities"][decider], key=receipt, payload_hash="f" * 64, result=result))
                    bind.execute(events.insert().values(**stamp, id="audit-" + key + str(number), target_id=key,
                        action=action, actor_id=seed["identities"][decider], reason="Original approval",
                        detail={"receipt_id": receipt, "batch_id": receipt}, correlation_id="retained-correlation"))
            original = {table.name: {row["id"]: dict(row) for row in bind.execute(select(table)).mappings()}
                        for table in (requests, patterns, events, receipts, before.tables["role_bindings"])}
        command.upgrade(config, "head")
        after = MetaData()
        after.reflect(engine)
        with engine.connect() as db:
            carried = {name: db.execute(select(*(after.tables[name].c[key] for key in before.tables[name].c.keys())))
                       .mappings().all() for name in original}
            retained = without_installation_admin_backfill(carried)
            assert {name: {row["id"]: dict(row) for row in entries} for name, entries in retained.items()} == original
            rows = {row.id: row.decided_at for row in db.execute(select(after.tables["requests"]))}
            assert aware(rows["decided"]) == AT
            assert rows["waiting"] is None and rows["unknown"] is None
            assert aware(rows["withdrawn"]) == aware(rows["restored"]) == AT
            assert aware(rows["superseded"]) == AT + timedelta(hours=2)
            assert aware(db.execute(select(after.tables["availability_patterns"].c.decided_at)).scalar_one()) == AT
            migration = importlib.import_module("migrations.versions.0114_request_decision_times")
            migration.backfill(db)
            assert {row.id: row.decided_at for row in db.execute(select(after.tables["requests"]))} == rows
    finally:
        engine.dispose()


def _retained_bulk_decisions(h, role, row, reason, *, mixed, tied, aliases, independent,
                                     plural=False, sibling=None, outcome='approve', extra=(), replay=None):
    from apps.api.auth import authenticate
    from apps.api.commands import idempotency_hash_input
    from apps.api.services import bulk, request_batches
    from apps.api.snapshots import snapshot_hash
    from packages.contracts.schemas import Command, RequestDecisionItem
    from packages.domain import time as clock

    author = h.seed["identities"][role]
    department = h.seed["department_id"]
    withdrawal_reason = "Synthetic retained withdrawal wording" if independent else reason
    receipt_id, receipt_key = m.uid(), m.uid()
    token = h.client(role).cookies["rota_session"]
    with transaction(h.app.state.engine, write=True) as db:
        actor = authenticate(db, token)
        db.info["receipt_id"] = receipt_id
        items, current, states = [], row, []
        with bulk._batch(db, actor, receipt_id) as batch:
            for index, decision in enumerate((outcome, "withdraw") if mixed else (outcome,)):
                stamp = AT + timedelta(minutes=0 if tied else index)
                clock.pin_clock(stamp)
                wording = reason if decision != "withdraw" else withdrawal_reason
                if plural and decision != "withdraw":
                    targets = [sibling, *extra] if extra else [row, *([sibling] if sibling else [])]
                    reply, _ = request_batches._apply(db, actor, [
                        RequestDecisionItem(id=target['id'], source=target.get('source', 'request'),
                                            expected_revision=target['revision'])
                        for target in targets], wording, decision, receipt_id)
                    if replay is None:
                        reply['authorization_command'] = {'kind': 'request.decide_many', 'payload': {'decision': decision}}
                    items.append({'index': index, 'results': [reply]})
                    current = reply['records'][0]
                    states.append(current)
                    db.flush()
                    continue
                target = sibling if sibling and decision != 'withdraw' else row
                prior = current if current['id'] == target['id'] else target
                command = Command(kind="request.decide", target_id=target["id"], expected_revision=prior["revision"],
                                  payload={"decision": decision, "reason": wording})
                reply = availability.decide_request(db, actor, command, batch=True)
                saved = reply["record"]
                if decision == "withdraw":
                    stored = db.get(m.RequestRecord, row["id"])
                    stored.decision_reason = saved["decision_reason"] = wording
                    # The old writer also used the outer wording for this fact retirement.
                    batch['history'] = [(kind, fact, wording if saved_version['status'] == 'retired' else text, saved_version)
                                        for kind, fact, text, saved_version in batch['history']]
                items.append({"index": index, "target_id": target["id"],
                              "before": {key: prior[key] for key in ("status", "decision_reason")},
                              "after": {key: saved[key] for key in ("status", "decision_reason")},
                              "record": saved, "results": [reply]})
                current = saved
                states.append(saved)
                db.add(m.AuditEvent(department_id=department, actor_id=author, action="request.decide",
                    target_id=target["id"], reason=wording, created_at=stamp, correlation_id=receipt_id,
                    detail={"batch_id": receipt_id, "receipt_id": receipt_id}))
                db.flush()
        result = {"batch_id": receipt_id, "receipt_id": receipt_id, **dict.fromkeys(aliases, items)}
        payload_hash = (snapshot_hash(idempotency_hash_input(Command(kind='bulk.apply', payload=replay)))
                        if replay is not None else "0" * 64)
        db.add(m.CommandReceipt(id=receipt_id, department_id=department, actor_id=author, command_kind="bulk.apply",
            key=receipt_key, payload_hash=payload_hash, required_roles=["coordinator"], result=result))
        db.add(m.AuditEvent(department_id=department, actor_id=author, action="bulk.apply",
            reason=withdrawal_reason if mixed else reason, correlation_id=receipt_id, created_at=stamp,
            detail={"batch_id": receipt_id, "receipt_id": receipt_id}))
    return receipt_id, receipt_key, states, withdrawal_reason


@pytest.mark.parametrize("plural", [False, True])
def test_retained_bulk_approval_of_another_request_preserves_a_later_independent_decision(both, monkeypatch, plural):
    from .governance_support import identity
    from packages.domain import time as clock

    h = both
    text = "Synthetic narrative shared with another request"
    safe = "Request decision recorded"
    offer_rule(h)
    monkeypatch.setattr(clock, "_offset", clock._offset)
    clock.pin_clock(AT)
    withdrawn = offer(h, role='coordinator')["record"]
    sibling = offer(h, role='coordinator', dates=['2026-10-06'])["record"]
    h.command("admin", "self_approval.grant", {"identity_id": h.seed["identities"]["coordinator"],
        "actions": ["request.decide"], "starts_on": "2026-01-01", "ends_on": "2026-10-12",
        "reason": "Permit the synthetic historical comparison"})
    identity(h, 'independent-overtime-coordinator', ['coordinator'])
    _, key, _, _ = _retained_bulk_decisions(h, 'coordinator', withdrawn, text,
        mixed=True, tied=False, aliases=('rows',) if plural else ('items',), independent=False,
        plural=plural, sibling=sibling)
    route = '/api/requests/all?id=' + sibling['id']
    shown = h.get('approver', route)
    approved = shown['item']
    assert approved['status'] == 'approved' and approved['decision_reason'] == safe
    assert text not in json.dumps(shown) and safe in json.dumps(h.committed('coordinator', key))
    clock.pin_clock(AT + timedelta(hours=1))
    opened = h.command('coordinator', 'request.undo', {'reason': 'Reopen the second synthetic request'},
                       sibling['id'], approved['revision'])['record']
    independently = h.command('independent-overtime-coordinator', 'request.decide', {'decision': 'approve', 'reason': text},
                              sibling['id'], opened['revision'])['record']
    assert independently['decision_reason'] == h.get('coordinator', route)['item']['decision_reason'] == text
    facts = h.get('approver', f"/api/people/{sibling['person_id']}/scheduling-facts")
    assert [row['reason'] for row in facts['active']] == [text]
    assert [row['reason'] for row in facts['history'] if row['request_id'] == sibling['id']] == [safe]


@pytest.mark.parametrize("approval_kind", [
    "single", "batch", "bulk", "bulk_batch", "bulk_rows", "bulk_steps", "bulk_tied", "bulk_steps_rows",
    "bulk_steps_independent", "bulk_steps_plural", "bulk_steps_plural_rows"])
def test_legacy_repeated_overtime_withdrawal_undo_uses_approval_receipt(both, monkeypatch, approval_kind):
    from urllib.parse import quote_plus
    from .governance_support import identity
    from .test_audit_filters import events as audit_events, export
    from packages.domain import time as clock

    h = both
    reason = "Synthetic retained decision narrative"
    plural = approval_kind in {"bulk_steps_plural", "bulk_steps_plural_rows"}
    mixed = plural or approval_kind in {"bulk_steps", "bulk_tied", "bulk_steps_rows", "bulk_steps_independent"}
    tied = approval_kind == "bulk_tied"
    independent = approval_kind == "bulk_steps_independent"
    role = "synthetic_decision_author" if mixed else "coordinator"
    if mixed:
        identity(h, role, ["coordinator", "auditor"])
    offer_rule(h)
    h.command("admin", "self_approval.grant", {"identity_id": h.seed["identities"][role],
        "actions": ["request.decide"], "starts_on": "2026-01-01", "ends_on": "2026-10-12",
        "reason": "Synthetic delegation for the request chronology control"})
    # Move the shared clock so audit defaults and explicit decision times agree, then restore it after this test.
    monkeypatch.setattr(clock, "_offset", clock._offset)
    clock.pin_clock(AT)
    row = offer(h, role=role)["record"]
    first = None
    original_record = availability.record
    def legacy_record(stored, *args, **kwargs):
        result = original_record(stored, *args, **kwargs)
        if isinstance(stored, m.RequestRecord):
            result.pop("decided_at", None)
        return result
    # Emit the old receipt shape directly; immutable audit and receipt rows are never edited.
    with monkeypatch.context() as legacy:
        legacy.setattr(availability, "record", legacy_record)
        if approval_kind == "single":
            approved = h.command(role, "request.decide", {"decision": "approve", "reason": reason},
                                 row["id"], row["revision"])["record"]
        elif approval_kind == "batch":
            approved = h.command(role, "request.decide_many", {"items": [{"id": row["id"],
                "expected_revision": row["revision"], "source": "request"}], "decision": "approve", "reason": reason})["records"][0]
        elif approval_kind == "bulk":
            approved = h.command(role, "bulk.apply", {"items": [{"item_kind": "request.decide",
                "target_id": row["id"], "expected_revision": row["revision"], "payload": {"decision": "approve"}}],
                "reason": reason})["items"][0]["results"][0]["record"]
        elif approval_kind == "bulk_batch":
            approved = h.command(role, "bulk.apply", {"items": [{"item_kind": "request.decide_many",
                "payload": {"decision": "approve", "items": [{"source": "request", "id": row["id"],
                    "expected_revision": row["revision"]}]}}], "reason": reason})["items"][0]["results"][0]["records"][0]
        else:
            aliases = (("rows",) if approval_kind in {"bulk_rows", "bulk_steps_rows", "bulk_steps_plural_rows"}
                       else ("items", "rows") if tied else ("items",))
            receipt_id, receipt_key, states, private = _retained_bulk_decisions(
                h, role, row, reason, mixed=mixed, tied=tied, aliases=aliases, independent=independent, plural=plural)
            approved, *withdrawn = states
            first = next(iter(withdrawn), None)
    assert "decided_at" not in approved
    with transaction(h.app.state.engine) as db:
        events = list(db.scalars(select(m.AuditEvent).where(m.AuditEvent.target_id == row["id"],
            m.AuditEvent.action == "request.decide").order_by(m.AuditEvent.created_at)))
        assert len(events) == (2 if first else 1)
        approval_at = aware(events[0].created_at)
        if first:
            assert (len({aware(event.created_at) for event in events}) == 1) == tied
            event_ids = [event.id for event in events]

    safe_approval = "Request decision recorded" if mixed and not independent else reason
    def audit_assertions(reader):
        expected = [safe_approval, "Request decision recorded" if tied else "Request withdrawn"]
        observed = {event["id"]: event["reason"] for event in audit_events(h, "people=false", role=reader)
                    if event["detail"].get("receipt_id") == receipt_id and event["action"] == "request.decide"}
        assert [observed[ident] for ident in event_ids] == expected
        assert audit_events(h, "people=false&q=" + quote_plus(private), role=reader) == []
        condition = quote_plus(json.dumps({"conditions": {"conditions": [
            {"field": "reason", "op": "contains", "value": private}]}}))
        assert audit_events(h, "people=false&filter=" + condition, role=reader) == []
        csv_text = export(h, role=reader).text
        assert private not in csv_text and safe_approval in csv_text

    if mixed:
        audit_assertions("auditor")
        panel = h.get("approver", "/api/requests/all?id=" + row["id"])
        assert private not in json.dumps(panel)
        assert safe_approval in {event["reason"] for event in panel["history"]}
        assert safe_approval in json.dumps(h.committed(role, receipt_key))
        facts_path = f"/api/people/{row['person_id']}/scheduling-facts"
        [retired] = h.get('approver', facts_path)['history']
        assert retired['reason'] == 'Request withdrawn'

    def legacy_backfill():
        with transaction(h.app.state.engine, write=True) as db:
            stored = db.get(m.RequestRecord, row["id"])
            stored.overtime = {key: value for key, value in stored.overtime.items() if key != "previous_decided_at"}
            stored.decided_at = None
            db.flush()
            importlib.import_module("migrations.versions.0114_request_decision_times").backfill(db.connection())

    def restored_approval(record):
        assert record["status"] == "approved"
        if tied:
            assert record["decided_at"] is None
        else:
            assert aware(record["decided_at"]) == approval_at
        assert record["decision_reason"] == safe_approval

    clock.pin_clock(AT + timedelta(hours=1))
    if first is None:
        first = h.command(role, "request.decide", {"decision": "withdraw", "reason": "Withdraw the synthetic offer"},
                          row["id"], approved["revision"])["record"]
    legacy_backfill()
    restored = h.command(role, "request.undo", {"reason": "Restore the synthetic offer"}, row["id"], first["revision"])["record"]
    restored_approval(restored)
    clock.pin_clock(AT + timedelta(hours=2))
    latest = h.command(role, "request.decide", {"decision": "withdraw", "reason": "Withdraw the synthetic offer again"},
                       row["id"], restored["revision"])["record"]
    legacy_backfill()
    undone = h.command(role, "request.undo", {"reason": "Restore the synthetic offer again"}, row["id"], latest["revision"])["record"]
    restored_approval(undone)
    if mixed:
        [active] = h.get('approver', facts_path)['active']
        assert active['reason'] == safe_approval
        if not independent:
            # Older restores preserved the copied reason, including through later unrelated links.
            with transaction(h.app.state.engine, write=True) as db:
                stored = db.get(m.RequestRecord, row['id'])
                stored.decision_reason = reason
                stored.overtime = {**stored.overtime, 'previous_decision_reason': reason}
            link_key = m.uid()
            linked = h.command(role, 'request.link_rota', {'workspace_id': h.workspace()['id'],
                'reason': 'Link the previously approved synthetic offer'}, row['id'], undone['revision'], key=link_key)['record']
            unlinked = h.command(role, 'request.link_rota', {'workspace_id': None,
                'reason': 'Clear the synthetic rota reference'}, row['id'], linked['revision'])['record']
            assert linked['decision_reason'] == unlinked['decision_reason'] == safe_approval
            assert private not in json.dumps(h.committed(role, link_key))
            assert private not in json.dumps(h.get('approver', '/api/requests/all?id=' + row['id']))
            client = h.client('approver')
            for wording, count in ((private, 0), (safe_approval, 1)):
                response = client.post('/api/bulk/resolve', json={'collection': 'requests',
                    'where': {'filters': {'id': [row['id']], 'decision_reason': [wording]}}})
                assert response.status_code == 200, response.text
                assert response.json()['count'] == count
        person = next(item for item in h.get("admin", "/api/catalogues?include=people")["people"]
                      if item["id"] == row["person_id"])
        left = h.configure("people", {"display_name": person["display_name"], "active": False},
                           person["id"], person["revision"])["record"]
        h.command("admin", "person.anonymise", {"reason": "Remove synthetic former staff details"},
                  left["id"], left["revision"])
        for reader in ("auditor", role):
            audit_assertions(reader)
        recovered = h.committed(role, receipt_key)
        assert private not in json.dumps(recovered) and safe_approval in json.dumps(recovered)
        assert private not in json.dumps(h.get("approver", "/api/requests/all?id=" + row["id"]))
        assert h.get('approver', facts_path)['active'][0]['reason'] == safe_approval
        with transaction(h.app.state.engine) as db:
            assert [db.get(m.AuditEvent, ident).reason for ident in event_ids] == [reason, private]
            assert db.get(m.RequestRecord, row["id"]).decision_reason == safe_approval
            assert db.get(m.SchedulingFact, active['id']).reason == safe_approval
            birth = db.scalar(select(m.DefinitionHistory).where(m.DefinitionHistory.kind == 'scheduling_fact',
                m.DefinitionHistory.object_id == active['id'], m.DefinitionHistory.object_revision == 1))
            assert birth.reason == birth.snapshot['reason'] == reason


@pytest.mark.parametrize("source", ["pattern", "request"])
@pytest.mark.parametrize("tied", [False, True])
def test_migration_correlates_each_bulk_operation_with_its_own_snapshot(both, monkeypatch, source, tied):
    h = both
    reason = "Synthetic complete multi-step receipt evidence"
    if source == "request":
        from packages.domain import time as clock
        monkeypatch.setattr(clock, "_offset", clock._offset)
        clock.pin_clock(AT)
        offer_rule(h)
        h.command("admin", "self_approval.grant", {"identity_id": h.seed["identities"]["coordinator"],
            "actions": ["request.decide"], "starts_on": "2026-01-01", "ends_on": "2026-10-12", "reason": reason})
        row = offer(h, role="coordinator")["record"]
        service, model = availability, m.RequestRecord
        commands = [("request.decide", {"decision": "approve"}), ("request.decide", {"decision": "withdraw"})]
    else:
        row = pattern_row(h)
        service, model = availability_patterns, m.AvailabilityPattern
        commands = [("availability_pattern.decide", {"decision": "approve"}), ("availability_pattern.end", {})]
    original_record = service.record
    def legacy_record(stored, *args, **kwargs):
        return {key: value for key, value in original_record(stored, *args, **kwargs).items() if key != "decided_at"}
    with monkeypatch.context() as legacy:
        legacy.setattr(service, "record", legacy_record)
        if source == "request":
            _retained_bulk_decisions(h, "coordinator", row, reason, mixed=True, tied=tied,
                                              aliases=("items", "rows"), independent=False)
        else:
            emitted_clock(legacy, tied=tied)
            h.command("coordinator", "bulk.apply", {"items": [{"item_kind": kind, "target_id": row["id"],
                "expected_revision": row["revision"], "payload": payload} for kind, payload in commands], "reason": reason})
    with transaction(h.app.state.engine, write=True) as db:
        events = list(db.scalars(select(m.AuditEvent).where(m.AuditEvent.target_id == row["id"],
            m.AuditEvent.action.in_([kind for kind, _ in commands])).order_by(m.AuditEvent.created_at)))
        assert len(events) == 2
        assert (len({aware(event.created_at) for event in events}) == 1) == tied
        expected_at = aware(events[-1].created_at)
        stored = db.get(model, row["id"])
        stored.decided_at = None
        db.flush()
        importlib.import_module("migrations.versions.0114_request_decision_times").backfill(db.connection())
        restored_at = db.scalar(select(model.decided_at).where(model.id == row["id"]))
    if tied and source == "request":
        assert restored_at is None
    else:
        assert aware(restored_at) == expected_at


@pytest.mark.parametrize('outcome', ['approve', 'reject'])
@pytest.mark.parametrize('alias,plural', [('items', False), ('rows', True)])
def test_cross_person_shared_decision_erases_editable_copies_and_requires_current_receipt_authority(
        both, monkeypatch, outcome, alias, plural):
    from urllib.parse import quote_plus
    from apps.api.serialization import record
    from .governance_support import identity
    from .test_audit_filters import events as audit_events, export
    from packages.domain import time as clock

    h = both
    speaker, sibling_person = h.seed['people'][1], h.seed['people'][0]
    author_role = 'synthetic-shared-decision-author'
    author = identity(h, author_role, ['coordinator', 'staff'])
    text = 'Synthetic copied request decision wording'
    safe = 'Request decision recorded'
    monkeypatch.setattr(clock, '_offset', clock._offset)
    clock.pin_clock(AT)
    offer_rule(h)
    withdrawal = request_row(h, role=author_role, person=speaker, kind='meeting')
    sibling = offer(h)['record']
    extra = [offer(h, dates=['2026-10-06'])['record']] if plural else []
    decided = [sibling, *extra]
    steps = [(row, outcome) for row in decided] + [(withdrawal, 'withdraw')]
    replay = {'items': [{'item_kind': 'request.decide', 'target_id': row['id'],
                        'expected_revision': row['revision'], 'payload': {'decision': step}} for row, step in steps],
              'reason': text}
    receipt_id, key, _, _ = _retained_bulk_decisions(h, author_role, withdrawal, text,
        mixed=True, tied=False, aliases=(alias,), independent=False, plural=plural, sibling=sibling,
        outcome=outcome, extra=extra, replay=replay)

    def request_route(row):
        return '/api/requests/all?id=' + row['id']

    facts_path = f'/api/people/{sibling_person}/scheduling-facts'
    with transaction(h.app.state.engine) as db:
        stored = record(db.get(m.CommandReceipt, receipt_id))
        assert all(db.get(m.RequestRecord, row['id']).decision_reason == text for row in decided)
        if outcome == 'approve':
            raw_facts = list(db.scalars(select(m.SchedulingFact).where(
                m.SchedulingFact.request_id.in_({row['id'] for row in decided}))))
            assert {row.request_id for row in raw_facts} == {row['id'] for row in decided}
            assert {row.reason for row in raw_facts} == {text}
    for row in decided:
        for role in ('staff', 'approver'):
            shown = h.get(role, request_route(row))
            assert shown['item']['decision_reason'] == safe and text not in json.dumps(shown)
    for reply in (h.committed(author_role, key), h.command(author_role, 'bulk.apply', replay, key=key)):
        assert safe in json.dumps(reply[alias][0])
        assert text not in json.dumps(reply[alias][0])
    if outcome == 'approve':
        assert {row['reason'] for row in h.get('approver', facts_path)['active']} == {safe}

    person = next(row for row in h.get('admin', '/api/catalogues?include=people')['people'] if row['id'] == speaker)
    left = h.configure('people', {'display_name': person['display_name'], 'active': False},
                       speaker, person['revision'])['record']
    h.command('admin', 'person.anonymise', {'reason': 'Remove the synthetic withdrawing subject'}, speaker, left['revision'])
    for row in decided:
        assert h.get('staff', request_route(row))['item']['decision_reason'] == safe
    for reason, total in ((text, 0), (safe, len(decided))):
        body = h.client('approver').post('/api/bulk/resolve', json={'collection': 'requests',
            'where': {'filters': {'id': [row['id'] for row in decided], 'decision_reason': [reason]}}})
        assert body.status_code == 200, body.text
        assert body.json()['count'] == total
    audit = 'people=false&actor_id=' + author
    assert audit_events(h, audit + '&q=' + quote_plus(text), 'auditor') == []
    assert text not in export(h, audit, 'auditor').text
    assert text not in json.dumps(h.committed(author_role, key))

    with transaction(h.app.state.engine) as db:
        assert record(db.get(m.CommandReceipt, receipt_id)) == stored
        assert all(db.get(m.RequestRecord, row['id']).decision_reason == safe for row in decided)
        for row in db.scalars(select(m.SchedulingFact).where(m.SchedulingFact.request_id.in_({part['id'] for part in decided}))):
            assert row.reason == safe
            birth = db.scalar(select(m.DefinitionHistory).where(m.DefinitionHistory.object_id == row.id,
                m.DefinitionHistory.kind == 'scheduling_fact', m.DefinitionHistory.object_revision == 1))
            assert birth.reason == birth.snapshot['reason'] == text
        binding = db.scalar(select(m.RoleBinding).where(m.RoleBinding.identity_id == author,
            m.RoleBinding.role == 'coordinator'))
        binding_id, binding_revision = binding.id, binding.revision

    shown = h.get('approver', request_route(sibling))['item']
    waiting = h.command(author_role, 'request.undo', {'reason': 'Reopen the independent comparison'},
                        sibling['id'], shown['revision'])['record']
    clock.pin_clock(AT + timedelta(hours=1))
    independent = h.command('coordinator', 'request.decide', {'decision': outcome, 'reason': text},
                            sibling['id'], waiting['revision'])['record']
    assert independent['decision_reason'] == h.get('staff', request_route(sibling))['item']['decision_reason'] == text
    h.command('admin', 'role.revoke', {'reason': 'End synthetic decision authority'}, binding_id, binding_revision)
    h.get(author_role, '/api/commands/' + key, status=403)
    h.command(author_role, 'bulk.apply', replay, key=key, status=403)


@pytest.mark.parametrize('alias', ['items', 'rows'])
def test_retained_withdrawn_leave_uses_proven_approval_wording_after_erasure(both, monkeypatch, alias):
    from apps.api.auth import authenticate
    from apps.api.commands import idempotency_hash_input
    from apps.api.serialization import record
    from apps.api.snapshots import snapshot_hash
    from packages.contracts.schemas import Command
    from packages.domain import time as clock
    from .governance_support import identity

    h = both
    author_role = 'synthetic-leave-reviewer'
    identity(h, author_role, ['approver', 'coordinator'])
    speaker = h.seed['people'][1]
    monkeypatch.setattr(clock, '_offset', clock._offset)
    clock.pin_clock(AT)
    withdrawal = request_row(h, role=author_role, person=speaker, kind='meeting')
    copied = request_row(h)
    independent = request_row(h)
    wording = 'Synthetic shared leave approval'
    safe = 'Request decision recorded'
    _retained_bulk_decisions(h, author_role, withdrawal, wording, mixed=True, tied=False, aliases=(alias,),
                             independent=False, sibling=copied)
    independent = h.command('approver', 'request.decide', {'decision': 'approve', 'reason': wording},
                            independent['id'], independent['revision'])['record']
    token = h.client('staff').cookies['rota_session']

    def retain_withdrawal(ident):
        receipt_id, key = m.uid(), m.uid()
        payload = {'decision': 'withdraw', 'reason': 'Synthetic own withdrawal'}
        with transaction(h.app.state.engine, write=True) as db:
            actor = authenticate(db, token)
            row = db.get(m.RequestRecord, ident)
            assert row.decision_reason == wording
            db.info['receipt_id'] = receipt_id
            operation = Command(kind='request.decide', target_id=ident, expected_revision=row.revision, payload=payload)
            availability.decide_request(db, actor, operation)
            approval = {key: value for key, value in row.details['withdrawn_approval'].items() if key != 'decision_reason'}
            row.details = {**row.details, 'withdrawn_approval': approval}
            row.decision_reason = wording
            saved = {**record(row, exclude=('private_reason',)), 'details': row.details}
            db.add(m.AuditEvent(department_id=actor.department_id, actor_id=actor.identity_id, action=operation.kind,
                target_id=ident, reason=payload['reason'], correlation_id=receipt_id, detail={'receipt_id': receipt_id}))
            db.add(m.CommandReceipt(id=receipt_id, department_id=actor.department_id, actor_id=actor.identity_id,
                command_kind=operation.kind, key=key, payload_hash=snapshot_hash(idempotency_hash_input(operation)),
                required_roles=['staff'], result={'record': saved}))
        return receipt_id, key, operation, saved

    retained = [retain_withdrawal(row['id']) for row in (copied, independent)]
    paths = [f"/api/requests/all?id={row['id']}" for row in (copied, independent)]

    def check_visible_wording():
        for (receipt_id, key, operation, _), path, expected in zip(retained, paths, (safe, wording), strict=True):
            shown = h.get('staff', path)['item']
            assert shown['decision_reason'] == expected
            assert 'withdrawn_approval' not in shown['details']
            assert h.committed('staff', key)['record']['decision_reason'] == expected
            replay = h.command('staff', operation.kind, operation.payload, operation.target_id,
                               operation.expected_revision, key=key)
            assert replay['record']['decision_reason'] == expected
        for reason, expected_id in ((wording, independent['id']), (safe, copied['id'])):
            body = h.client('staff').post('/api/bulk/resolve', json={'collection': 'requests',
                'where': {'filters': {'id': [copied['id'], independent['id']], 'decision_reason': [reason]}}})
            assert body.status_code == 200, body.text
            assert body.json()['count'] == 1 and body.json()['sample'][0]['id'] == expected_id

    check_visible_wording()
    person = next(row for row in h.get('admin', '/api/catalogues?include=people')['people'] if row['id'] == speaker)
    left = h.configure('people', {'display_name': person['display_name'], 'active': False},
                       speaker, person['revision'])['record']
    h.command('admin', 'person.anonymise', {'reason': 'Remove the synthetic withdrawing subject'}, speaker, left['revision'])
    check_visible_wording()
    with transaction(h.app.state.engine) as db:
        assert db.get(m.RequestRecord, copied['id']).decision_reason == safe
        assert db.get(m.RequestRecord, independent['id']).decision_reason == wording
        for receipt_id, _, _, original in retained:
            assert db.get(m.CommandReceipt, receipt_id).result['record'] == original
    for row, (_, _, _, saved), expected in zip((copied, independent), retained, (safe, wording), strict=True):
        restored = h.command('staff', 'request.undo', {'reason': 'Restore the approved leave'},
                             row['id'], saved['revision'])['record']
        assert (restored['status'], restored['decision_reason']) == ('approved', expected)
        assert aware(restored['decided_at']) == aware(saved['details']['withdrawn_approval']['at'])


@pytest.mark.parametrize('alias', ['items', 'rows'])
@pytest.mark.parametrize('authority', ['pattern', 'programme'])
def test_retained_plural_receipt_rechecks_all_current_sources(both, monkeypatch, alias, authority):
    from packages.domain import time as clock
    from .governance_support import identity
    from .test_request_decide_many import item

    h = both
    department = h.seed['department_id']
    author_role = 'synthetic-retained-decider'
    narrowed_role = 'coordinator' if authority == 'pattern' else 'approver'
    author = identity(h, author_role, ['approver', 'coordinator'] if authority == 'pattern'
                      else ['approver', 'programme_lead'])
    monkeypatch.setattr(clock, '_offset', clock._offset)
    clock.pin_clock(AT)
    local = request_row(h)
    if authority == 'pattern':
        batches = [[local, pattern_row(h)]]
    else:
        with transaction(h.app.state.engine, write=True) as db:
            programme = m.Programme(department_id=department, name='Synthetic retained authority',
                owner_identity_id=author, starts_on=date(2026, 1, 1))
            db.add(programme)
            db.flush()
            db.add(m.ProgrammeMembership(department_id=department, programme_id=programme.id,
                person_id=local['person_id'], starts_on=date(2026, 1, 1), ends_on=date(2027, 1, 1)))
        peer = request_row(h, role='coordinator', person=h.seed['people'][1])
        batches = [[local], [peer]]
    saved = []
    wording = 'Synthetic retained plural decision'
    for targets in batches:
        replay = {'items': [{'item_kind': 'request.decide_many', 'payload': {
            'items': [item(row) for row in targets], 'decision': 'approve'}}], 'reason': wording}
        _, key, _, _ = _retained_bulk_decisions(h, author_role, targets[0], wording,
            mixed=False, tied=False, aliases=(alias,), independent=False, plural=True,
            sibling=targets[1] if len(targets) == 2 else None, replay=replay)
        saved.append((key, replay, targets))

    def read_retained(key, replay, targets, status):
        lookup = h.get(author_role, '/api/commands/' + key, status=status)
        repeated = h.command(author_role, 'bulk.apply', replay, key=key, status=status)
        if status == 200:
            for response in (lookup['result'], repeated):
                rows = response[alias][0]['results'][0]['records']
                assert [(row['id'], row['source']) for row in rows] == [(r['id'], r['source']) for r in targets]

    for entry in saved:
        read_retained(*entry, 200)
    with transaction(h.app.state.engine, write=True) as db:
        binding = db.scalar(select(m.RoleBinding).where(m.RoleBinding.identity_id == author, m.RoleBinding.role == narrowed_role))
        binding.revoked = True
    if authority == 'pattern':
        read_retained(*saved[0], 403)
    else:
        read_retained(*saved[0], 200)
        read_retained(*saved[1], 403)


@pytest.mark.parametrize('alias', ['items', 'rows'])
@pytest.mark.parametrize('operation,weekly_status', [('decide', 'active'), ('undo', 'proposed')])
def test_retained_single_weekly_receipt_rechecks_current_authority(both, monkeypatch, alias, operation, weekly_status):
    from .governance_support import identity

    h = both
    role = 'synthetic-weekly-reviewer'
    author = identity(h, role, ['approver', 'coordinator'])
    freeze_clock(monkeypatch, lambda: AT)
    weekly, leave = pattern_row(h), request_row(h)
    reason = 'Review synthetic weekly availability and leave'
    pattern_kind = f'availability_pattern.{operation}'
    if operation == 'undo':
        weekly = h.command(role, 'availability_pattern.decide', {'decision': 'approve', 'reason': reason},
                           weekly['id'], weekly['revision'])['pattern']
    replay = {'items': [
        {'item_kind': pattern_kind, 'target_id': weekly['id'], 'expected_revision': weekly['revision'],
         'payload': {'decision': 'approve'} if operation == 'decide' else {}},
        {'item_kind': 'request.decide', 'target_id': leave['id'], 'expected_revision': leave['revision'],
         'payload': {'decision': 'approve'}},
    ], 'reason': reason}
    applied = h.command(role, 'bulk.apply', replay)
    proven_key, incomplete_key = m.uid(), m.uid()
    with transaction(h.app.state.engine, write=True) as db:
        original = db.get(m.CommandReceipt, applied['receipt_id'])
        rows = [{**row, 'results': [{key: value for key, value in reply.items() if key != 'authorization_command'}
                                    for reply in row['results']]} for row in original.result['items']]
        events = list(db.scalars(select(m.AuditEvent).where(
            m.AuditEvent.detail['receipt_id'].as_string() == original.id,
            m.AuditEvent.action.in_([pattern_kind, 'request.decide']))))
        assert {(event.target_id, event.action) for event in events} == {
            (weekly['id'], pattern_kind), (leave['id'], 'request.decide'),
        }
        for key, complete in ((proven_key, True), (incomplete_key, False)):
            ident = m.uid()
            db.add(m.CommandReceipt(id=ident, department_id=original.department_id, actor_id=author,
                command_kind='bulk.apply', key=key, payload_hash=original.payload_hash,
                required_roles=original.required_roles, result={'batch_id': ident, 'receipt_id': ident, alias: rows}))
            for event in events:
                if complete or event.action == 'request.decide':
                    db.add(m.AuditEvent(department_id=event.department_id, actor_id=event.actor_id,
                        action=event.action, target_id=event.target_id, reason=event.reason, correlation_id=ident,
                        detail={'batch_id': ident, 'receipt_id': ident}, created_at=event.created_at))
        binding = db.scalar(select(m.RoleBinding).where(m.RoleBinding.identity_id == author,
            m.RoleBinding.role == 'coordinator'))
        binding_id, binding_revision = binding.id, binding.revision

    for response in (h.committed(role, proven_key), h.command(role, 'bulk.apply', replay, key=proven_key)):
        children = {row['target_id']: row['results'][0] for row in response[alias]}
        assert children[weekly['id']]['pattern']['status'] == weekly_status
        assert children[leave['id']]['record']['status'] == 'approved'

    def expect_refusal(key):
        responses = (h.get(role, '/api/commands/' + key, status=403),
                     h.command(role, 'bulk.apply', replay, key=key, status=403))
        assert all(response['error']['code'] == 'FORBIDDEN' for response in responses)

    expect_refusal(incomplete_key)
    h.command('admin', 'role.revoke', {'reason': 'End synthetic weekly authority'}, binding_id, binding_revision)
    assert h.get(role, '/api/requests/all?id=' + leave['id'])['item']['status'] == 'approved'
    expect_refusal(proven_key)


def test_overtime_reopening_drops_consumed_retained_reason(both, monkeypatch):
    h = both
    offer_rule(h)
    offer_row = offer(h)['record']
    freeze_clock(monkeypatch, lambda: AT)
    approval = h.command('coordinator', 'request.decide', {'decision': 'approve', 'reason': 'Independent original approval'},
                         offer_row['id'], offer_row['revision'])['record']
    withdrawal = h.command('staff', 'request.decide', {'decision': 'withdraw', 'reason': 'Withdraw synthetic offer'},
                           approval['id'], approval['revision'])['record']
    restored = h.command('staff', 'request.undo', {'reason': 'Restore synthetic offer'},
                         approval['id'], withdrawal['revision'])['record']
    assert restored['decision_reason'] == approval['decision_reason']
    assert 'previous_decision_reason' not in restored['overtime']
    text = 'Synthetic discarded copied overtime narrative'
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.RequestRecord, approval['id'])
        row.overtime = {**row.overtime, 'previous_decision_reason': text, 'withdrawn_from': 'approved'}
    key = m.uid()
    reopened = h.command('coordinator', 'request.undo', {'reason': 'Return the offer for a new decision'},
                         approval['id'], restored['revision'], key=key)['record']
    assert reopened['status'] == 'submitted' and reopened['decision_reason'] is None
    assert text not in json.dumps(reopened) and text not in json.dumps(h.committed('coordinator', key))
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.RequestRecord, approval['id'])
        assert 'previous_decision_reason' not in row.overtime
        row.overtime = {**row.overtime, 'previous_decision_reason': text, 'withdrawn_from': 'approved'}
    detail = '/api/requests/all?id=' + approval['id']
    assert text not in json.dumps(h.get('staff', detail))
    assert text not in json.dumps(h.get('staff', '/api/requests'))
    rejected = h.command('coordinator', 'request.decide', {'decision': 'reject', 'reason': text},
                         approval['id'], reopened['revision'])['record']
    assert rejected['decision_reason'] == text and 'previous_decision_reason' not in rejected['overtime']
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.RequestRecord, approval['id'])
        row.overtime = {**row.overtime, 'previous_decision_reason': 'Synthetic stale overtime copy'}
    shown = h.get('staff', detail)['item']
    assert shown['decision_reason'] == text and 'previous_decision_reason' not in shown['overtime']
