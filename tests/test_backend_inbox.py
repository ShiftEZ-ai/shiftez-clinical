"""Inbox paging keeps histories complete and work bounded to the requested page."""
from datetime import timedelta
from time import perf_counter

import pytest
from sqlalchemy import event, select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.serialization import record
from apps.api.services.swaps import AUDIENCE_NOTICE_TITLE, NO_OTHER_STAFF, UNKNOWN_AUDIENCE_REASON
from apps.worker import main as worker
from packages.contracts.schemas import NotificationReadResult, NotificationRow
from .test_request_decide_many import request_row, REASON


@pytest.fixture(scope="module")
def inbox_scale(scale_harness):
    h = scale_harness()
    identity = h.seed["identities"]["staff"]
    with transaction(h.app.state.engine, write=True) as db:
        for n in range(250):
            outbox = m.Outbox(department_id=h.seed["department_id"], event_key=f"inbox-scale:{n}",
                             kind="request" if n % 2 else "swap", payload={})
            db.add(outbox)
            db.flush()
            db.add(m.Notification(outbox_id=outbox.id, identity_id=identity,
                title=f"Synthetic notification {n}", message="A synthetic message.",
                created_at=m.now() - timedelta(seconds=n), read_at=m.now() if n < 100 else None))
    h.client("staff")
    return h


def test_scale_inbox_filters_before_paging_with_two_bounded_queries(inbox_scale):
    statements, loaded = [], []
    def queried(conn, cursor, statement, parameters, context, executemany):
        if "from notifications" in statement.lower():
            statements.append(statement)
    def materialized(row, context):
        loaded.append(row.id)
    event.listen(inbox_scale.app.state.engine, "after_cursor_execute", queried)
    event.listen(m.Notification, "load", materialized)
    started = perf_counter()
    try:
        response = inbox_scale.get("staff", "/api/notifications?offset=25&limit=25&unread=true&kind=request")
    finally:
        event.remove(inbox_scale.app.state.engine, "after_cursor_execute", queried)
        event.remove(m.Notification, "load", materialized)
    elapsed = perf_counter() - started
    assert response["total"] == 75 and response["unread_total"] == 150
    assert response["limit"] == 25 and response["offset"] == 25
    assert len(response["notifications"]) == len(loaded) == 25
    assert all(note["read_at"] is None and note["kind"] == "request" for note in response["notifications"])
    # Deterministic CI budget: only the requested rows materialize and query count never grows with inbox history.
    assert len(statements) == 2
    pages = [inbox_scale.get("staff", f"/api/notifications?offset={offset}") for offset in (0, 100, 200)]
    assert [len(page["notifications"]) for page in pages] == [100, 100, 50]
    assert len({note["id"] for page in pages for note in page["notifications"]}) == 250
    assert inbox_scale.get("staff", "/api/notifications?unread=true&kind=request&offset=75")["notifications"] == []
    assert inbox_scale.get("staff", "/api/notifications?search=%25")["total"] == 0
    assert inbox_scale.get("staff", "/api/notifications?search=notification%20249")["total"] == 1
    measurement = {"returned_rows": len(response["notifications"]), "returned_unread_rows": 25,
        "filtered_total": response["total"], "unread_total": response["unread_total"],
        "notification_queries": len(statements), "materialized_rows": len(loaded), "seconds": elapsed}
    print(measurement)


def test_read_reply_contains_projected_changed_row_and_badge_without_list_reload(h):
    request_id = m.uid()
    with transaction(h.app.state.engine, write=True) as db:
        outbox = m.Outbox(department_id=h.seed["department_id"], event_key="read-reply", kind="request",
                         payload={"request_id": request_id})
        db.add(outbox)
        db.flush()
        note = m.Notification(outbox_id=outbox.id, identity_id=h.seed["identities"]["staff"],
                              title="Synthetic read patch", message="Message")
        db.add(note)
        db.flush()
        note_id = note.id
    reply = h.command("staff", "notification.ack", target=note_id, revision=1)
    NotificationReadResult.model_validate(reply)
    [changed] = reply["notifications"]
    assert reply['notification'] == changed
    assert changed["id"] == note_id and changed["revision"] == 2 and changed["read_at"]
    assert changed["kind"] == "request" and changed["link"]["request_id"] == request_id
    assert reply["unread_total"] == 0
    assert h.get("staff", "/api/notifications")["notifications"] == [
        NotificationRow.model_validate(changed).model_dump(mode="json")]
    h.command("coordinator", "notification.ack", target=note_id, revision=2, status=404)
    all_read = h.command("staff", "notification.ack_all")
    NotificationReadResult.model_validate(all_read)
    assert all_read["unread_total"] == 0


@pytest.mark.parametrize('publication, reader, audience_reason', [
    pytest.param(True, 'staff', None, id='publication-title'),
    pytest.param(True, 'coordinator', None, id='publication-title-authorized'),
    pytest.param(False, 'staff', None, id='swap-message'),
    pytest.param(False, 'staff', NO_OTHER_STAFF, id='swap-stored-reason'),
])
def test_inbox_read_replies_and_receipts_use_the_visible_notification(h, publication, reader, audience_reason):
    kind = 'publication' if publication else 'swap'
    if publication:
        raw_title = 'Rota · swap Staff 02(test) ↔ Staff 03(test) published'
        expected_title = 'Rota published' if reader == 'staff' else raw_title
        expected_message = raw_message = 'The rota is final.'
    else:
        expected_title = raw_title = AUDIENCE_NOTICE_TITLE
        expected_message = audience_reason or UNKNOWN_AUDIENCE_REASON
        raw_message = (f'{raw_title}. {audience_reason}' if audience_reason
                       else 'Earlier synthetic notice wording.')
    payload = {} if publication else {'notice': 'no_recipients'}
    with transaction(h.app.state.engine, write=True) as db:
        event = m.Outbox(department_id=h.seed['department_id'], event_key='inbox-projection-' + kind,
                         kind=kind, payload=payload)
        db.add(event)
        db.flush()
        note = m.Notification(outbox_id=event.id, identity_id=h.seed['identities'][reader],
                              title=raw_title, message=raw_message)
        db.add(note)
        db.flush()
        note_id = note.id

    key = 'inbox-projection-read-' + kind
    reply = h.command(reader, 'notification.ack', target=note_id, revision=1, key=key)
    [changed] = reply['notifications']
    assert reply['notification'] == changed
    assert (changed['title'], changed['message']) == (expected_title, expected_message)
    assert changed['revision'] == 2 and changed['read_at']
    assert changed['acknowledged_at'] == changed['read_at']
    listed = next(row for row in h.get(reader, '/api/notifications')['notifications'] if row['id'] == note_id)
    assert listed == NotificationRow.model_validate(changed).model_dump(mode='json')
    legacy_key, legacy_id = key + '-legacy', m.uid()
    with transaction(h.app.state.engine, write=True) as db:
        receipt = db.scalar(select(m.CommandReceipt).where(m.CommandReceipt.key == key))
        assert receipt.result['notification'] == receipt.result['notifications'][0] == changed
        saved_note = db.get(m.Notification, note_id)
        raw = record(saved_note)
        assert (raw['title'], raw['message']) == (raw_title, raw_message)
        # Seed the old receipt shape as new evidence, since committed receipts are immutable.
        legacy_result = {**receipt.result, 'notification': raw, 'receipt_id': legacy_id}
        db.add(m.CommandReceipt(id=legacy_id, department_id=receipt.department_id, actor_id=receipt.actor_id,
                                private_owner_id=receipt.private_owner_id, command_kind=receipt.command_kind,
                                required_roles=receipt.required_roles, key=legacy_key,
                                payload_hash=receipt.payload_hash, result=legacy_result))
        saved_note.revision += 1

    for operation_key, receipt_id in ((key, reply['receipt_id']), (legacy_key, legacy_id)):
        recovered = h.get(reader, '/api/commands/' + operation_key)['result']
        retried = h.command(reader, 'notification.ack', target=note_id, revision=1, key=operation_key)
        for result in (recovered, retried):
            assert result['receipt_id'] == receipt_id
            assert result['notification'] == result['notifications'][0] == changed
    with transaction(h.app.state.engine) as db:
        assert db.get(m.CommandReceipt, legacy_id).result == legacy_result


@pytest.mark.parametrize("query", ["offset=-1", "limit=101", "limit=0", "kind=" + "x" * 41, "search=" + "x" * 201])
def test_inbox_paging_and_filters_reject_unbounded_inputs(h, query):
    h.get("staff", "/api/notifications?" + query, status=422)


def test_delayed_request_notifications_describe_the_event_not_current_state(h):
    row = request_row(h)
    h.command("approver", "request.decide", {"decision": "approve", "reason": REASON}, row["id"], row["revision"])
    with transaction(h.app.state.engine) as db:
        events = list(db.scalars(select(m.Outbox).where(m.Outbox.payload["request_id"].as_string() == row["id"])
                                .order_by(m.Outbox.created_at, m.Outbox.event_key)))
        recipient = db.get(m.Identity, h.seed["identities"]["coordinator"])
        wording = [worker.describe(db, item, None, recipient) for item in events]
    assert {item[0] for item in wording} == {"New leave request from Staff 01(test)", "Staff 01(test)'s leave request was approved"}
    assert all("Open Requests for the details." not in item[1] for item in wording)
    assert {item.payload["request_status"] for item in events} == {"submitted", "approved"}
