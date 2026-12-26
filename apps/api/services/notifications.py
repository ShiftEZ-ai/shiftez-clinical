"""Opening inbox items and explicitly acknowledging required messages are separate commands."""
from contextvars import ContextVar
from datetime import datetime

from sqlalchemy import and_, case, func, or_, select, update
from apps.api import models as m
from apps.api.errors import require
from apps.api.serialization import json_value, record
from packages.contracts import schemas as s
from . import audiences, duty_reminders, event_delivery, former_staff, published_cover_alerts
from .common import expected


def _scope(db, actor):
    from .notification_audience import notice_sources, source_visibility, valid_notice_source
    content_id = m.Outbox.payload["content_id"].as_string()
    event_id = m.Outbox.payload["event_id"].as_string()
    _, occurrence_id = notice_sources(m.Notification, m.Outbox)
    roles = getattr(actor, 'roles', None)
    coordinator_only = (m.Outbox.kind.not_in(('generation_finished', published_cover_alerts.KIND)),) if (
        roles is not None and 'coordinator' not in roles) else ()
    person = getattr(actor, 'person_id', None)
    own_reminder = (m.Outbox.payload['person_id'].as_string() == person
                    if person and roles and 'staff' in roles else False)
    # Legacy announcement envelopes without a source ID must still fail closed.
    return (m.Notification.identity_id == actor.identity_id, m.Outbox.department_id == actor.department_id,
        valid_notice_source(db, m.Notification, m.Outbox),
        ((m.Outbox.kind != "announcement") & content_id.is_(None))
            | source_visibility(db, actor, m.DepartmentContent, content_id),
        ((m.Outbox.kind != "event") & event_id.is_(None))
            | source_visibility(db, actor, m.Event, event_id),
        ((m.Outbox.kind != "event") & occurrence_id.is_(None))
            | source_visibility(db, actor, m.EventOccurrence, occurrence_id),
        (m.Outbox.kind != duty_reminders.KIND) | own_reminder,
        *coordinator_only)


# The kinds the calling tab can project safely, from NOTICE_KINDS_HEADER (set per request by the API middleware).
# Outside a request (the worker) it is empty: the predecessor view.
NOTICE_KINDS: ContextVar[frozenset] = ContextVar('notice_kinds', default=frozenset())


def shown(notice_kinds=None):
    """A predecessor tab would put an Inbox row's text on a lock screen unchecked, so it never receives a kind it
    cannot project safely. Current tabs name such kinds in NOTICE_KINDS_HEADER. Every list, count, badge and
    mark-all-read a tab sees uses this one filter, so they agree; ownership checks by ID ignore it."""
    kinds = NOTICE_KINDS.get() if notice_kinds is None else notice_kinds
    return () if duty_reminders.KIND in kinds else (m.Outbox.kind != duty_reminders.KIND,)


def notice_kinds(header):
    return frozenset(part.strip() for part in (header or '').split(',') if part.strip())


def _kind():
    return case((m.Outbox.payload["request_id"].as_string().is_not(None), "request"), else_=m.Outbox.kind)


def _rows(db, actor, *filters, limit=100, offset=0):
    N, O = m.Notification, m.Outbox
    rows = db.execute(select(N, _kind(), O.payload, m.DepartmentContent.importance,
        m.EventOccurrence.data, m.EventOccurrence.cancelled, m.AnnouncementReceipt.acknowledged_at,
        m.SwapRequest.proposer_person_id, m.SwapRequest.recipient_person_id, m.SwapRequest.kind.label("swap_kind"),
        O.event_key, m.RequestRecord.person_id.label("request_person_id"), m.Identity.person_id.label("actor_person_id"))
        .join(O, O.id == N.outbox_id)
        .outerjoin(m.RequestRecord, m.RequestRecord.id == O.payload["request_id"].as_string())
        .outerjoin(m.Identity, m.Identity.id == O.payload["actor_id"].as_string())
        .outerjoin(m.SwapRequest, m.SwapRequest.id == O.payload["swap_id"].as_string())
        .outerjoin(m.EventOccurrence, (N.source_kind == "event") & (m.EventOccurrence.id == N.source_id))
        .outerjoin(m.DepartmentContent, (N.source_kind == "department_content")
            & (m.DepartmentContent.id == N.source_id) & (m.DepartmentContent.kind == "announcement"))
        .outerjoin(m.AnnouncementReceipt, ((m.AnnouncementReceipt.content_id == m.DepartmentContent.id)
            | (m.AnnouncementReceipt.event_occurrence_id == m.EventOccurrence.id))
            & (m.AnnouncementReceipt.identity_id == N.identity_id))
        .where(*_scope(db, actor), *filters).order_by(N.created_at.desc(), N.seq.desc()).limit(limit).offset(offset)).all()
    about_duty = lambda kind, payload: kind == published_cover_alerts.KIND or (payload or {}).get("notice") == "ended_earlier"
    cover_refs = {published_cover_alerts.duty_reference(payload) for _, kind, payload, *_ in rows if about_duty(kind, payload)}
    cover_links = {}
    if cover_refs:
        from .notification_audience import source_visibility
        duties = published_cover_alerts.current_duties(db, actor.department_id, cover_refs,
            publication_visible=source_visibility(db, actor, m.Publication))
        cover_links = {ref: duty.link() for ref, duty in duties.items()}
    reminder_duties = duty_reminders.resolve(db, actor.department_id,
        {note.id: payload for note, kind, payload, *_ in rows if kind == duty_reminders.KIND}, viewer=actor)
    rule_policy_ids = {(payload or {}).get("policy_id") for _, kind, payload, *_ in rows
                       if kind == "rule" and (payload or {}).get("policy_id")}
    rule_policies = (dict(db.execute(select(m.Policy.id, m.Policy.name).where(
        m.Policy.department_id == actor.department_id, m.Policy.id.in_(rule_policy_ids))).all())
        if rule_policy_ids and actor.permits("admin", "coordinator", "approver") else {})
    links = ("workspace_id", "publication_id", "request_id", "swap_id", "feedback_report_id", "event_id", "staged_id")
    from .notification_names import current_labels
    from .swaps import stored_audience_reason
    labels = current_labels(db, rows, actor.person_id)
    result = [{**record(row), "kind": kind,
        **({"message": stored_audience_reason(row.message)}
           if kind == "swap" and payload.get("notice") == "no_recipients" else {}),
        **labels.get(row.id, {}),
        "acknowledged_at": json_value(acknowledged_at if row.source_kind in {"department_content", "event"}
                                      else row.acknowledged_at),
        "acknowledgement_required": importance == "must_acknowledge" or bool(
            data and not cancelled and data.get("type", {}).get("attendance") == "must_acknowledge"),
        'replace_action': (payload or {}).get('replace_action') if actor.permits('coordinator') else None,
        'duty_changes': ((payload or {}).get('person_changes') or {}).get(actor.person_id),
        'published_impact': {'count': payload['count'], 'sessions': payload.get('sessions', [])}
            if kind == 'credential_impact' and actor.permits('coordinator', 'approver', 'credentialer') else None,
        "link": (reminder_duties[row.id].link() if row.id in reminder_duties else {}) if kind == duty_reminders.KIND
            else cover_links.get(published_cover_alerts.duty_reference(payload), {})
            if about_duty(kind, payload) else {
                **{key: (payload or {}).get(key) for key in links if (payload or {}).get(key)
                   and not (key == "swap_id" and (payload or {}).get("open_offer_step")
                       and not ((payload or {}).get("open_offer_step") == "taken" and actor.person_id is not None
                                and actor.person_id in {proposer, recipient}))},
                **({"policy_id": (payload or {}).get("policy_id"),
                    **({"policy_name": rule_policies[(payload or {}).get("policy_id")]}
                       if rule_policies[(payload or {}).get("policy_id")] else {})}
                   if kind == "rule" and (payload or {}).get("policy_id") in rule_policies else {})}}
        for row, kind, payload, importance, data, cancelled, acknowledged_at, proposer, recipient, *_ in rows]
    # The historical link stays as issued. Only the Replace button follows a still-approved duty.
    actionable = [item for item in result if item['replace_action']]
    if actionable:
        from .published_changes import current_absence_replacements
        ids = {item['link'].get('request_id') for item in actionable}
        actions = current_absence_replacements(db, actor, ids)
        for item in actionable:
            item['replace_action'] = actions.get(item['link'].get('request_id'))
    # Titles stored before SW3-C-07 named both swappers for every recipient; the swap row says who may keep them.
    from .common import SWAP_SUFFIX, may_name_swap, neutral_notification_title
    named = [item for item in result if item["kind"] == "publication" and SWAP_SUFFIX in (item["title"] or "")]
    ids = {item["link"].get("publication_id") for item in named} - {None}
    swappers = {pid: {a, b} for pid, a, b in db.execute(
        select(m.Publication.id, m.SwapRequest.proposer_person_id, m.SwapRequest.recipient_person_id)
        .join(m.SwapRequest, m.SwapRequest.workspace_id == m.Publication.workspace_id).where(m.Publication.id.in_(ids)))} if ids else {}
    left = former_staff.left(db, set().union(*swappers.values()) - {None}) if swappers else {}
    for item in named:
        pair = swappers.get(item["link"].get("publication_id"), set())
        if pair & left.keys() or not may_name_swap(actor.roles, actor.person_id, pair):
            item["title"] = neutral_notification_title(item["title"])
    return result


def unread_snapshot(db, actor, *, kinds=None):
    count, revision = db.execute(select(func.count().filter(m.Notification.read_at.is_(None)),
        func.coalesce(func.sum(m.Notification.revision), 0) + func.count()).select_from(m.Notification).join(m.Outbox)
        .where(*_scope(db, actor), *shown(kinds))).one()
    return {'count': count, 'revision': revision, 'scope': 'department', 'department_id': actor.department_id}


def unread_total(db, actor):
    return unread_snapshot(db, actor)['count']


def list_all(db, actor, *, limit=100, offset=0, unread=False, kind=None, search="", search_options=None,
             kinds=None):
    filters = []
    if unread:
        filters.append(m.Notification.read_at.is_(None))
    if kind:
        filters.append(_kind() == kind)
    if search_options is not None:
        from .search import predicate
        filters.append(predicate(db, actor, 'notifications', search, search_options))
    elif search:
        filters.append(m.Notification.title.icontains(search, autoescape=True)
                       | m.Notification.message.icontains(search, autoescape=True))
    total, unread_count = db.execute(select(func.count().filter(*filters),
        func.count().filter(m.Notification.read_at.is_(None))).select_from(m.Notification)
        .join(m.Outbox).where(*_scope(db, actor), *shown(kinds))).one()
    return {"notifications": _rows(db, actor, *filters, *shown(kinds), limit=limit, offset=offset),
            "total": total, "unread_total": unread_count, "limit": limit, "offset": offset,
            "has_more": offset + limit < total}


def command(db, actor, value):
    if value.kind == "notification.unack":
        return unack(db, actor, s.NotificationUnack.model_validate(value.payload))
    schema = s.Decision if value.kind == "notification.acknowledge" else s.NotificationRead
    schema.model_validate(value.payload)
    N, R = m.Notification, m.AnnouncementReceipt
    receipt_sources = ("department_content", "event")
    owned = select(N.id).join(m.Outbox, m.Outbox.id == N.outbox_id).where(*_scope(db, actor))
    at = m.now()
    if value.kind == "notification.ack_all":
        # Mark all as read covers what this tab lists: a predecessor tab never reads a reminder it was not shown.
        owned = owned.where(*shown())
        routine = N.source_kind.is_(None) | N.source_kind.not_in(receipt_sources)
        previous = [dict(row) for row in db.execute(select(N.id, N.read_at, N.acknowledged_at, N.revision)
            .where(N.id.in_(owned), N.read_at.is_(None) | (routine & N.acknowledged_at.is_(None)))
            .order_by(N.id).limit(s.NOTIFICATION_UNDO_LIMIT + 1)).mappings()]
        require(len(previous) <= s.NOTIFICATION_UNDO_LIMIT, "NOTIFICATION_UNDO_LIMIT",
                f"Mark all as read supports up to {s.NOTIFICATION_UNDO_LIMIT:,} changed notifications at once", 409)
        sources = select(N.source_id).where(N.id.in_(owned), N.source_kind == "department_content")
        events = select(N.source_id).where(N.id.in_(owned), N.source_kind == "event")
        receipts = [dict(row) for row in db.execute(select(R.id, R.revision).where(
            R.identity_id == actor.identity_id, R.content_id.in_(sources) | R.event_occurrence_id.in_(events),
            R.read_at.is_(None)).limit(s.NOTIFICATION_UNDO_LIMIT + 1)).mappings()]
        require(len(receipts) <= s.NOTIFICATION_UNDO_LIMIT, "NOTIFICATION_UNDO_LIMIT",
                f"Mark all as read supports up to {s.NOTIFICATION_UNDO_LIMIT:,} changed receipts at once", 409)
        # Exactly the selected set changes, at the revisions read, or nothing does.
        if receipts:
            receipt_guard = or_(*(and_(R.id == row["id"], R.revision == row["revision"]) for row in receipts))
            changed_receipts = db.execute(update(R).where(receipt_guard, R.read_at.is_(None))
                                          .values(read_at=at, revision=R.revision + 1)).rowcount
            require(changed_receipts == len(receipts), "STALE_REVISION",
                    "Another session changed this record; reload and reconcile", 409)
        changed = 0
        if previous:
            notice_guard = or_(*(and_(N.id == row["id"], N.revision == row["revision"]) for row in previous))
            changed = db.execute(update(N).where(notice_guard,
                N.read_at.is_(None) | (routine & N.acknowledged_at.is_(None))).values(
                    read_at=func.coalesce(N.read_at, at),
                    acknowledged_at=case((routine, func.coalesce(N.acknowledged_at, at)), else_=N.acknowledged_at),
                    revision=N.revision + 1)).rowcount
            require(changed == len(previous), "STALE_REVISION",
                    "Another session changed this record; reload and reconcile", 409)
        # Keep the old reply key for existing callers; it now counts items marked read.
        ids = [row["id"] for row in previous]
        return {"acknowledged": changed, "read": changed, "notification_ids": ids,
                "previous_notifications": previous, "previous_receipts": receipts,
                "unread_total": unread_total(db, actor),
                "undo": {"kind": "notification.unack", "payload": {"notification_ids": ids,
                    "undo_of": db.info["receipt_id"], "reason": "Undo mark all as read"}} if ids or receipts else None}
    note = db.scalar(select(N).where(N.id.in_(owned), N.id == value.target_id))
    receipt = None
    acknowledging = value.kind == "notification.acknowledge"
    if note is None and value.kind == "notification.acknowledge":
        receipt = db.scalar(select(R).join(m.DepartmentContent, m.DepartmentContent.id == R.content_id).where(
            R.id == value.target_id, R.identity_id == actor.identity_id,
            m.DepartmentContent.department_id == actor.department_id))
    if note is None and receipt is None:
        receipt = db.scalar(select(R).join(m.EventOccurrence, m.EventOccurrence.id == R.event_occurrence_id).where(
            R.id == value.target_id, R.identity_id == actor.identity_id,
            m.EventOccurrence.department_id == actor.department_id))
    occurrence = None
    if note is None and receipt is None:
        occurrence = db.scalar(select(m.EventOccurrence).where(m.EventOccurrence.id == value.target_id,
            m.EventOccurrence.department_id == actor.department_id))
        require(occurrence is not None and audiences.reaches(db, actor, occurrence.data.get("audience"),
                event_delivery.local_day(db, occurrence)), "NOT_FOUND", "Notification not found", 404)
    expected(note if note is not None else receipt if receipt is not None else occurrence, value.expected_revision)
    if note is not None and note.source_kind == "department_content":
        receipt = db.scalar(select(R).where(R.content_id == note.source_id, R.identity_id == actor.identity_id))
    elif note is not None and note.source_kind == "event":
        receipt = db.scalar(select(R).where(R.event_occurrence_id == note.source_id, R.identity_id == actor.identity_id))
    occurrence_id = receipt.event_occurrence_id if receipt is not None else (
        note.source_id if note is not None and note.source_kind == "event" else None)
    if occurrence is not None:
        occurrence_id = occurrence.id
    if occurrence_id:
        if occurrence is None:
            occurrence = db.get(m.EventOccurrence, occurrence_id)
            if acknowledging or note is None or receipt is None:
                require(occurrence is not None and occurrence.department_id == actor.department_id
                        and audiences.reaches(db, actor, occurrence.data.get("audience"), event_delivery.local_day(db, occurrence)),
                        "NOT_FOUND", "Notification not found", 404)
        if acknowledging:
            require(not occurrence.cancelled and occurrence.data.get("type", {}).get("attendance") == "must_acknowledge",
                    "ACKNOWLEDGEMENT_NOT_REQUIRED", "This notification does not require acknowledgement", 409)
        if receipt is None:
            event_delivery.sync_receipts(db, occurrence, identity_id=actor.identity_id)
            receipt = db.scalar(select(R).where(R.event_occurrence_id == occurrence_id, R.identity_id == actor.identity_id))
            require(receipt is not None, "NOT_FOUND", "Notification not found", 404)
    elif acknowledging:
        content_id = receipt.content_id if receipt is not None else (note.source_id if note is not None else None)
        content = db.get(m.DepartmentContent, content_id) if content_id else None
        required = content is not None and content.department_id == actor.department_id and content.importance == "must_acknowledge"
        require(required, "ACKNOWLEDGEMENT_NOT_REQUIRED", "This notification does not require acknowledgement", 409)
    sibling_rows = []
    if receipt is not None:
        source_kind = "event" if receipt.event_occurrence_id else "department_content"
        source_id = receipt.event_occurrence_id or receipt.content_id
        sibling_rows = list(db.execute(select(N.id, N.revision, N.read_at, N.acknowledged_at).where(
            N.id.in_(owned), N.source_kind == source_kind, N.source_id == source_id)))
    for row, model in ((note, N), (receipt, R)):
        if row is None:
            continue
        # Routine reads also populate legacy acknowledged_at; announcement/event acknowledgement stays explicit.
        acknowledge_row = acknowledging or (row is note and note.source_kind not in receipt_sources)
        changed = row.read_at is None or (acknowledge_row and row.acknowledged_at is None)
        if changed:
            values = {"read_at": row.read_at or at, "revision": row.revision + 1}
            if acknowledge_row:
                values["acknowledged_at"] = row.acknowledged_at or at
            changed_row = db.execute(update(model).where(model.id == row.id, model.revision == row.revision)
                                     .values(**values)).rowcount
            require(changed_row == 1, "STALE_REVISION", "Another session changed this record; reload and reconcile", 409)
            db.expire(row)
    if receipt is not None:
        # All reminders point to the same receipt; reading/acknowledging one updates its siblings in a set.
        values = {"read_at": func.coalesce(N.read_at, receipt.read_at), "revision": N.revision + 1}
        pending = N.read_at.is_(None)
        if acknowledging:
            values["acknowledged_at"] = func.coalesce(N.acknowledged_at, receipt.acknowledged_at)
            pending = pending | N.acknowledged_at.is_(None)
        pending_siblings = [row for row in sibling_rows if row.id != getattr(note, "id", None)
                            and (row.read_at is None or (acknowledging and row.acknowledged_at is None))]
        if pending_siblings:
            sibling_guard = or_(*(and_(N.id == row.id, N.revision == row.revision) for row in pending_siblings))
            changed_siblings = db.execute(update(N).where(sibling_guard, pending).values(**values)).rowcount
            require(changed_siblings == len(pending_siblings), "STALE_REVISION",
                    "Another session changed this record; reload and reconcile", 409)
    db.flush()
    projected = _rows(db, actor, N.id == note.id) if note is not None else []
    return {**({"notification": projected[0]} if projected else {}),
            **({"receipt": record(receipt)} if receipt is not None else {}),
            "notifications": projected,
            "unread_total": unread_total(db, actor)}


def read_command_result(db, actor, result):
    note = result.get('notification')
    if not isinstance(note, dict) or not note.get('id'):
        return result
    projected = _rows(db, actor, m.Notification.id == note['id'])
    if not projected:
        return {**{key: value for key, value in result.items() if key != 'notification'}, 'notifications': []}
    [row] = projected
    # Keep the original read and acknowledgement outcome while applying current visibility.
    original = next((item for item in (result.get('notifications') or ()) if item.get('id') == note['id']), note)
    row.update({key: original[key] for key in ('revision', 'read_at', 'acknowledged_at') if key in original})
    return {**result, 'notification': row, 'notifications': projected}


def unack(db, actor, value):
    source = db.scalar(select(m.CommandReceipt).where(m.CommandReceipt.id == value.undo_of,
        m.CommandReceipt.department_id == actor.department_id, m.CommandReceipt.actor_id == actor.identity_id,
        m.CommandReceipt.command_kind == "notification.ack_all"))
    require(source is not None, "NOT_FOUND", "Mark-all-read command not found", 404)
    previous = source.result.get("previous_notifications", [])
    require(set(value.notification_ids) == {row["id"] for row in previous}, "NOTIFICATION_UNDO_MISMATCH",
            "Undo must restore the notifications changed by this command", 409)
    # A fresh idempotency key must not reapply an old Undo after the inbox was read again.
    undone = db.scalar(select(m.CommandReceipt.id).where(m.CommandReceipt.department_id == actor.department_id,
        m.CommandReceipt.actor_id == actor.identity_id, m.CommandReceipt.command_kind == "notification.unack",
        m.CommandReceipt.result["undo_of"].as_string() == source.id).limit(1))
    if undone:
        return {"undo_of": source.id, "notification_ids": [], "unread": 0, "unread_total": unread_total(db, actor)}
    N, R = m.Notification, m.AnnouncementReceipt
    notes = {row.id: row for row in db.scalars(select(N).join(m.Outbox).where(
        *_scope(db, actor), N.id.in_(value.notification_ids)))}
    receipt_before = source.result.get("previous_receipts", [])
    receipts = {row.id: row for row in db.scalars(select(R).where(R.identity_id == actor.identity_id,
        R.id.in_([item["id"] for item in receipt_before])))}
    require(len(notes) == len(previous) and len(receipts) == len(receipt_before),
            "NOT_FOUND", "Notification not found", 404)
    for before, rows in ((previous, notes), (receipt_before, receipts)):
        for item in before:
            expected(rows[item["id"]], item["revision"] + 1)
    for item in previous:
        restored = db.execute(update(N).where(N.id == item["id"], N.revision == item["revision"] + 1).values(
            read_at=datetime.fromisoformat(item["read_at"]) if item["read_at"] else None,
            acknowledged_at=datetime.fromisoformat(item["acknowledged_at"]) if item["acknowledged_at"] else None,
            revision=N.revision + 1)).rowcount
        require(restored == 1, "STALE_REVISION", "Another session changed this record; reload and reconcile", 409)
    for item in receipt_before:
        restored = db.execute(update(R).where(R.id == item["id"], R.revision == item["revision"] + 1,
                                              R.identity_id == actor.identity_id)
                              .values(read_at=None, revision=R.revision + 1)).rowcount
        require(restored == 1, "STALE_REVISION", "Another session changed this record; reload and reconcile", 409)
    return {"undo_of": source.id, "notification_ids": value.notification_ids,
            "unread": sum(item["read_at"] is None for item in previous), "unread_total": unread_total(db, actor)}
