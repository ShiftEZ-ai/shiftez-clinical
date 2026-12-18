"""Bounded audit runs; raw history and export retain every immutable event."""
import base64
import re
from copy import deepcopy
import json
from datetime import date, datetime
from uuid import UUID

from sqlalchemy import Date, and_, case, cast, func, literal, or_, select, true, tuple_
from sqlalchemy.dialects.postgresql import JSONB, JSONPATH
from sqlalchemy.orm import aliased

from apps.api import models as m
from apps.api.auth import SESSION_EVENT_REASONS, can_read_rules, department_person
from apps.api.errors import require
from apps.api.serialization import bulk_result_rows, json_array_rows, json_value, record
from packages.contracts.audit import AUDIT_ACTION_CATALOGUE, SYSTEM_ROLE_GRANT_LABELS, audit_summary
from packages.contracts import schemas as s
from packages.domain.time import aware


def validate_dates(start: date | None, end: date | None):
    for day in (start, end):
        require(day is None or date(2000, 1, 1) <= day <= date(2100, 12, 31),
                "INVALID_DATE", "Choose dates between 2000 and 2100")
    require(not (start and end) or start <= end, "INVALID_RANGE", "The start date must be on or before the end date")


ABSENCE_WITHDRAWAL_REASON = 'Absence withdrawn'
REQUEST_WITHDRAWAL_REASON = 'Request withdrawn'
BULK_WITHDRAWAL_REASON = 'Requests withdrawn'
# Every character str.strip() removes (as reason validation does), for the same trim in SQL.
_TRAILING = ''.join(chr(code) for code in range(0x3001) if chr(code).isspace())
BULK_MIXED_WITHDRAWAL_REASON = 'Bulk changes including withdrawals'
NO_BULK_CHANGES_REASON = 'No bulk changes applied'
AMBIGUOUS_DECISION_REASON = 'Request decision recorded'
SHARED_DECISION_STATES = {'approved', 'rejected', 'withdrawn'}
_OVERTIME_WITHDRAWAL_FIELDS = {'withdrawn_from', 'withdrawn_facts', 'previous_decision_reason', 'previous_decided_at'}


def authentication_read_scope(actor):
    """An operator without an admin or auditor role reads only its own sign-in activity."""
    if actor.permits('operator') and not actor.permits('admin', 'auditor'):
        e = m.AuditEvent
        # Session events name their session's owner; a first sign-in's actor is the person signing in.
        owner = func.coalesce(e.detail['identity_id'].as_string(), e.actor_id)
        return or_(e.action.not_in((*SESSION_EVENT_REASONS, 'account.first_sign_in')), owner == actor.identity_id)
    return true()


def without_overtime_withdrawal(overtime):
    return {key: value for key, value in overtime.items() if key not in _OVERTIME_WITHDRAWAL_FIELDS}


def withdrawal_wording(kind):
    return ABSENCE_WITHDRAWAL_REASON if kind == 'absence_report' else REQUEST_WITHDRAWAL_REASON


def erased_people(organisation_id, person_ids=None):
    """A leaver's audited erasure is the disclosure boundary across their departments."""
    event = aliased(m.AuditEvent)
    departments = select(m.Department.id).where(m.Department.organisation_id == organisation_id)
    query = select(event.target_id).where(event.action == 'person.anonymise', event.target_id.is_not(None),
                                         event.department_id.in_(departments))
    return query if person_ids is None else query.where(event.target_id.in_(person_ids))


def can_read_withdrawal(actor, request, author):
    return and_(func.coalesce(author == actor.identity_id, False),
                ~request.person_id.in_(erased_people(actor.organisation_id)))


def bulk_request_events(db, receipt, targets, *, patterns=False):
    event = m.AuditEvent
    if not targets:
        return set()
    actions = ('request.decide', 'request.undo')
    if patterns:
        actions += ('availability_pattern.decide', 'availability_pattern.undo', 'availability_pattern.propose',
                    'availability_pattern.end', 'availability_pattern.restore')
    return set(db.execute(select(event.target_id, event.action).where(event.department_id == receipt.department_id,
        event.actor_id == receipt.actor_id, event.detail['receipt_id'].as_string() == receipt.id,
        event.action.in_(actions), event.target_id.in_(targets))))


def withdrawal_inverse(db, source, targets=None):
    """Replace the shared wording in a withdrawal-derived saved inverse."""
    if source.command_kind != 'bulk.apply':
        return None
    result = source.result
    reverse = result.get('undo') or {}
    payload = reverse.get('payload') or {}
    reason = payload.get('reason') or ''
    if (reverse.get('kind') != 'bulk.apply' or payload.get('undo_of') != source.id
            or not reason.startswith('Undo: ')
            or reason == 'Undo: ' + BULK_MIXED_WITHDRAWAL_REASON):
        return None
    # A cut can end in a space, stripped on newer receipts only: compare without trailing space.
    generated = reason.removeprefix('Undo: ').rstrip()
    inverses = {(item.get('item_kind'), item.get('target_id')): item
                for item in reversed(payload.get('items', []))}
    withdrawals, undone = set(), set()
    for item in bulk_result_rows(result):
        before = item.get('before') or {}
        for reply in item.get('results', []):
            saved = reply.get('record') or {}
            ident, status = saved.get('id'), saved.get('status')
            if not ident or targets is not None and ident not in targets:
                continue
            command = reply.get('authorization_command')
            kind = command.get('kind') if command is not None else None
            inverse = inverses.get(('request.undo', ident)) or {}
            if status == 'withdrawn' and inverse and inverse.get('expected_revision') == saved.get('revision'):
                if command is None:
                    # Older results bind their transition to the retained child audit event.
                    if item.get('target_id') == ident and before.get('status') in {None, 'submitted', 'approved'}:
                        withdrawals.add((ident, saved.get('person_id'), saved.get('kind')))
                elif kind == 'request.decide' and (command.get('payload') or {}).get('decision') == 'withdraw':
                    withdrawals.add((ident, saved.get('person_id'), saved.get('kind')))
            if before.get('status') != 'withdrawn' or status not in {'submitted', 'approved'}:
                continue
            redo = inverses.get(('request.decide', ident)) or {}
            if ((kind == 'request.undo' or command is None and item.get('target_id') == ident)
                    and saved.get('revision') is not None and redo.get('expected_revision') == saved['revision']
                    and (redo.get('payload') or {}).get('decision') == 'withdraw'):
                undone.add(ident)
    event = m.AuditEvent
    event_scope = (event.department_id == source.department_id, event.actor_id == source.actor_id,
                   event.detail['receipt_id'].as_string() == source.id)
    request = m.RequestRecord
    matched = bool(withdrawals and db.scalar(select(event.id).join(request, event.target_id == request.id)
        .where(*event_scope, event.action == 'request.decide',
               tuple_(request.id, request.person_id, request.kind).in_(withdrawals),
               request.department_id == source.department_id).limit(1)))
    if not matched and undone:
        # The old delta can omit an unchanged approval reason. The earlier withdrawal and inverse prove the wording.
        matched = bool(db.scalar(select(_historical_withdrawal_undo(db, event, targets=undone)).where(
            *event_scope, event.action == 'bulk.apply', func.rtrim(func.substr(event.reason, 1, 490), _TRAILING) == generated).limit(1)))
    if not matched:
        return None
    projected = deepcopy(payload)
    projected['reason'] = 'Undo: ' + BULK_WITHDRAWAL_REASON
    for item in projected.get('items', []):
        part = item.get('payload') or {}
        if isinstance(text := part.get('reason'), str) and text[:490].rstrip() == generated:
            part['reason'] = BULK_WITHDRAWAL_REASON
    return projected


def _withdrawal_transition(item, reply, linked):
    saved, command = reply['record'], reply['authorization_command']
    kind = command['kind'].as_string()
    before = item['before']['status'].as_string()
    # Old results omitted the command context but retained the request and linked decision event.
    legacy = and_(kind.is_(None), item['target_id'].as_string() == saved['id'].as_string(),
                  or_(before.is_(None), before.in_(('submitted', 'approved'))))
    return and_(linked, saved['status'].as_string() == 'withdrawn',
                or_(and_(kind == 'request.decide', command['payload']['decision'].as_string() == 'withdraw'), legacy))


def _shares_bulk_reason(event):
    # All callers bind their receipt to this event. Keep this check independent of the JSON reply rows.
    outer = m.AuditEvent.__table__.alias('withdrawal_batch_event')
    return select(outer.c.id).where(outer.c.department_id == event.department_id,
        outer.c.action == 'bulk.apply', outer.c.detail['receipt_id'].as_string() == event.detail['receipt_id'].as_string(),
        outer.c.actor_id == event.actor_id, outer.c.reason == event.reason).correlate(event).exists()


def _result_aliases(name, *aliases):
    # The planner can count these literals without estimating rows from JSON.
    first, *rest = (select(literal(alias).label('value')) for alias in aliases)
    return first.union_all(*rest).subquery(name)


def _bulk_arrays(db, result, name):
    aliases = _result_aliases(name + '_aliases', 'items', 'rows')
    array = case((aliases.c.value == 'items', result['items']), else_=result['rows'])
    return aliases, json_array_rows(db, array, name)


def _one_json(db, value):
    return (func.json_array(func.json(value)) if db.bind.dialect.name == 'sqlite' else func.json_build_array(value))


def _decision_states(db, source, item, reply, name, *, fallback=None):
    """Normalize the old single and request.decide_many result envelopes."""
    command = reply['authorization_command']
    kind = command['kind'].as_string()
    if fallback is not None:
        kind = func.coalesce(kind, fallback)
    singular = reply['record']['id'].as_string().is_not(None)
    rows = json_array_rows(db, case((singular, _one_json(db, reply['record'])), else_=reply['records']), name)
    state = rows.c.value
    decision = command['payload']['decision'].as_string()
    single_request = and_(singular, or_(kind == 'request.decide',
        and_(kind.is_(None), item['target_id'].as_string() == state['id'].as_string())))
    plural_request = and_(~singular, state['source'].as_string() == 'request',
        or_(kind == 'request.decide_many', kind.is_(None)))
    expected = case({'approved': 'approve', 'rejected': 'reject', 'withdrawn': 'withdraw'},
                    value=state['status'].as_string())
    return source.join(rows, true()), state, and_(or_(single_request, plural_request),
        or_(decision.is_(None), decision == expected))


def _request_state_matches(state, request):
    return and_(state['id'].as_string() == request.id, state['person_id'].as_string() == request.person_id,
                state['kind'].as_string() == request.kind)


def _linked_decision(event, receipt, target):
    return and_(event.c.action == 'request.decide', event.c.target_id == target,
        event.c.actor_id == receipt.c.actor_id, event.c.department_id == receipt.c.department_id,
        event.c.detail['receipt_id'].as_string() == receipt.c.id)


def _next_decision_revision(db, request, approved):
    """Find the next executed decision, across ordinary receipts and bulk result aliases."""
    receipt = m.CommandReceipt.__table__.alias('later_decision_receipt')
    event = m.AuditEvent.__table__.alias('later_decision_event')
    result = receipt.c.result
    bulk = receipt.c.command_kind == 'bulk.apply'
    aliases = _result_aliases('later_decision_aliases', 'items', 'rows', 'single')
    items = json_array_rows(db, case((aliases.c.value == 'single', _one_json(db, result)),
        (aliases.c.value == 'items', result['items']), else_=result['rows']), 'later_decision_items')
    replies = json_array_rows(db, case((bulk, items.c.value['results']),
        else_=_one_json(db, items.c.value)), 'later_decision_replies')
    source = receipt.join(aliases, true()).join(items, true()).join(replies, true())
    source, state, executed = _decision_states(db, source, items.c.value, replies.c.value, 'later_decision_states',
        fallback=case((~bulk, receipt.c.command_kind)))
    after = state['revision'].as_integer()
    return select(func.min(after)).select_from(source.join(event, _linked_decision(event, receipt, state['id'].as_string()))).where(
        receipt.c.department_id == request.department_id,
        or_(and_(bulk, aliases.c.value != 'single'), and_(receipt.c.command_kind.in_(('request.decide', 'request.decide_many')),
                                                        aliases.c.value == 'single')),
        executed, _request_state_matches(state, request), state['status'].as_string().in_(('approved', 'rejected')),
        after > approved['revision'].as_integer()).correlate(request, approved.table).scalar_subquery()


def shared_decision_evidence(db, *, lifecycle=False, erased_subject=None):
    """Bind copied wording to the executed decision and its source withdrawal."""
    receipt = m.CommandReceipt.__table__.alias('shared_approval_receipt')
    outer = m.AuditEvent.__table__.alias('shared_approval_outer')
    approving = m.AuditEvent.__table__.alias('shared_approval_event')
    withdrawing = m.AuditEvent.__table__.alias('shared_withdrawal_event')
    subject = m.RequestRecord.__table__.alias('shared_withdrawal_subject')
    request = m.RequestRecord
    aliases, items = _bulk_arrays(db, receipt.c.result, 'shared_approval_items')
    replies = json_array_rows(db, items.c.value['results'], 'shared_approval_replies')
    source, approved, executed = _decision_states(db, receipt.join(aliases, true()).join(items, true()).join(replies, true()),
        items.c.value, replies.c.value, 'shared_approval_states')
    revision = approved['revision'].as_integer()
    source = source.join(outer, and_(outer.c.action == 'bulk.apply', outer.c.actor_id == receipt.c.actor_id,
        outer.c.department_id == receipt.c.department_id, outer.c.detail['receipt_id'].as_string() == receipt.c.id))
    source = source.join(approving, _linked_decision(approving, receipt, approved['id'].as_string()))

    aliases, items = _bulk_arrays(db, receipt.c.result, 'shared_withdrawal_items')
    replies = json_array_rows(db, items.c.value['results'], 'shared_withdrawal_replies')
    withdrawn = replies.c.value['record']
    subject_scope = (true() if erased_subject is None else
                     or_(request.person_id == erased_subject, subject.c.person_id == erased_subject))
    withdrawal = select(withdrawing.c.id).select_from(aliases.join(items, true()).join(replies, true())
        .join(subject, and_(subject.c.id == withdrawn['id'].as_string(), subject.c.department_id == receipt.c.department_id))
        .join(withdrawing, _linked_decision(withdrawing, receipt, subject.c.id))).where(
            _request_state_matches(withdrawn, subject.c), _withdrawal_transition(items.c.value, replies.c.value, true()),
            withdrawing.c.reason == outer.c.reason, withdrawing.c.id != approving.c.id, subject_scope,
            or_(subject.c.id != approved['id'].as_string(), withdrawn['revision'].as_integer() > revision)
        ).correlate(receipt, outer, approving, approved.table, request).exists()
    status = approved['status'].as_string()
    columns = [request.id.label('target_id'), revision.label('decision_revision'), outer.c.reason,
               receipt.c.id.label('receipt_id'), status.label('decision_status')]
    if lifecycle:
        columns.append(_next_decision_revision(db, request, approved).label('next_decision_revision'))
    return select(*columns).select_from(source, request).where(
        receipt.c.command_kind == 'bulk.apply', receipt.c.department_id == request.department_id,
        executed, _request_state_matches(approved, request), status.in_(('approved', 'rejected')),
        approved['decision_reason'].as_string() == outer.c.reason, approving.c.reason == outer.c.reason,
        outer.c.reason.not_in((ABSENCE_WITHDRAWAL_REASON, REQUEST_WITHDRAWAL_REASON,
                              BULK_WITHDRAWAL_REASON, BULK_MIXED_WITHDRAWAL_REASON)),
        withdrawal).correlate(request)


def shared_overtime_fact(db, fact, *, erased_subject=None):
    """The immutable creation version binds an offer to the approval that produced it."""
    evidence = shared_decision_evidence(db, erased_subject=erased_subject)
    receipt_id = evidence.selected_columns.receipt_id
    origin = m.DefinitionHistory.__table__.alias('shared_overtime_origin')
    bound = select(origin.c.id).where(
        origin.c.kind == 'scheduling_fact', origin.c.object_revision == 1, origin.c.object_id == fact.id,
        origin.c.department_id == fact.department_id, origin.c.actor_id == fact.approved_by,
        origin.c.batch_id == receipt_id, origin.c.reason == fact.reason,
        origin.c.snapshot['reason'].as_string() == fact.reason,
        origin.c.snapshot['request_id'].as_string() == fact.request_id,
        origin.c.snapshot['person_id'].as_string() == fact.person_id
    ).correlate(fact, receipt_id.element.table).exists()
    request = m.RequestRecord
    return and_(fact.kind == 'overtime_offer', fact.request_id.is_not(None),
        evidence.with_only_columns(literal(1), maintain_column_froms=True).where(
            request.id == fact.request_id, request.person_id == fact.person_id, request.department_id == fact.department_id,
            evidence.selected_columns.decision_status == 'approved',
            evidence.selected_columns.reason == fact.reason, bound).correlate(fact).exists())


def shared_decision_narratives(db, targets=None, *, erased_subject=None):
    if not targets and erased_subject is None:
        return {}
    query = shared_decision_evidence(db, lifecycle=True, erased_subject=erased_subject)
    if targets is not None:
        query = query.where(m.RequestRecord.id.in_(targets))
    proof = {}
    for target, revision, wording, _, status, end in db.execute(query.distinct()):
        proof.setdefault(target, set()).add((revision, wording, end, status))
    return proof


def is_shared_decision(proof, revision, wording, *, status='approved'):
    return bool(proof and type(revision) is int and any(
        start <= revision and (end is None or revision < end) and wording == reason and status == outcome
        for start, reason, end, outcome in proof))


def project_shared_decision(record, proof, *, revision=None, status=None, source=None):
    """Keep decision provenance through non-decision edits and lawful restores."""
    revision = revision if revision is not None else record.get('revision')
    status = status or record.get('status')
    result = dict(record)
    overtime = record.get('overtime') or {}
    if status in {'submitted', 'approved', 'rejected'} and _OVERTIME_WITHDRAWAL_FIELDS.intersection(overtime):
        result['overtime'] = without_overtime_withdrawal(overtime)
    if not proof or type(revision) is not int or status not in SHARED_DECISION_STATES:
        return result
    if status in {'approved', 'rejected'}:
        reason = result.get('decision_reason')
        if is_shared_decision(proof, revision, reason, status=status):
            result['decision_reason'] = AMBIGUOUS_DECISION_REASON
    origin = revision - 1
    if status == 'withdrawn' and is_shared_decision(proof, origin, overtime.get('previous_decision_reason')):
        result['overtime'] = {**overtime, 'previous_decision_reason': AMBIGUOUS_DECISION_REASON}
    details = record.get('details') or {}
    source_details = (source or {}).get('details') or {}
    approval = details.get('withdrawn_approval', source_details.get('withdrawn_approval'))
    if status == 'withdrawn' and isinstance(approval, dict):
        if 'decision_reason' in approval:
            if 'withdrawn_approval' in details and is_shared_decision(proof, origin, approval['decision_reason']):
                result['details'] = {**details, 'withdrawn_approval': {**approval, 'decision_reason': AMBIGUOUS_DECISION_REASON}}
        elif (record.get('kind', (source or {}).get('kind')) == 'leave' and 'absences' in approval
              and 'decision_reason' in record and is_shared_decision(proof, origin, record['decision_reason'])):
            # The original leave writer retained the approval in the main column for Undo.
            result['decision_reason'] = AMBIGUOUS_DECISION_REASON
    return result


def _withdrawal_child_category(db, receipt, replies, event, saved, linked, event_binding):
    """Attribute a saved transition to one child audit event, using a complete chronology."""
    aliases, items = _bulk_arrays(db, receipt.c.result, 'decision_evidence_items')
    children = json_array_rows(db, items.c.value['results'], 'decision_evidence_replies')
    reply = children.c.value
    source, state, executed = _decision_states(db, aliases.join(items, true()).join(children, true()),
        items.c.value, reply, 'decision_evidence_states')
    status = state['status'].as_string()
    single_target = reply['record']['id'].as_string()
    revision = state['revision'].as_integer()
    version = func.coalesce(state['revision'].as_string(), '') + ':' + status
    states = select(
        func.count(func.distinct(version)).label('versions'),
        func.count(func.distinct(revision)).label('revisions'),
        func.count(func.distinct(case((revision < saved['revision'].as_integer(), revision)))).label('earlier'),
    ).select_from(source).where(
        # Prune unrelated replies before expanding their singular or plural request states.
        or_(single_target == saved['id'].as_string(),
            and_(single_target.is_(None), reply['records'].as_string().is_not(None))),
        state['id'].as_string() == saved['id'].as_string(),
        state['person_id'].as_string() == saved['person_id'].as_string(),
        state['kind'].as_string() == saved['kind'].as_string(),
        status.in_(('approved', 'rejected', 'withdrawn')), executed,
    ).correlate(receipt, replies).subquery()
    chronology = select(
        func.count().label('children'),
        func.count(func.distinct(linked.c.created_at)).label('times'),
        func.count().filter(linked.c.created_at < event.created_at).label('earlier'),
        func.count().filter(linked.c.reason == event.reason).label('same_words'),
    ).where(*event_binding).correlate(receipt, replies, event).subquery()
    counts, versions = chronology.c, states.c
    shared = and_(counts.same_words >= 2, _shares_bulk_reason(event))
    fixed = case((saved['kind'].as_string() == 'absence_report', 1), else_=2)
    complete = and_(counts.children == counts.times, counts.children == versions.revisions,
                    versions.revisions == versions.versions)
    category = case((and_(counts.children == 1, versions.versions == 1), fixed),
                    (complete, case((counts.earlier == versions.earlier, fixed), (shared, 4))),
                    else_=4)
    return select(category).select_from(chronology.join(states, true())).correlate(receipt, replies, event).scalar_subquery()


def _historical_withdrawal_undo(db, event, *, actor=None, targets=None):
    """Bind the recorded Undo to the earlier withdrawal by target, revision and saved inverse."""
    current = m.CommandReceipt.__table__.alias('withdrawal_undo_receipt')
    current_aliases, current_items = _bulk_arrays(db, current.c.result, 'withdrawal_undo_items')
    current_replies = json_array_rows(db, current_items.c.value['results'], 'withdrawal_undo_replies')
    reply = current_replies.c.value
    undone = reply['record']

    origin = m.CommandReceipt.__table__.alias('withdrawal_origin_receipt')
    origin_event = m.AuditEvent.__table__.alias('withdrawal_origin_event')
    origin_aliases, origin_items = _bulk_arrays(db, origin.c.result, 'withdrawal_origin_items')
    origin_replies = json_array_rows(db, origin_items.c.value['results'], 'withdrawal_origin_replies')
    previous = origin_replies.c.value
    saved = previous['record']
    inverse = origin.c.result['undo']
    operations = json_array_rows(db, inverse['payload']['items'], 'withdrawal_origin_operations')
    operation = operations.c.value
    row = m.RequestRecord.__table__.c
    ident = undone['id'].as_string()
    child = m.AuditEvent.__table__.alias('historical_undo_child')
    linked = select(child.c.id).where(child.c.department_id == current.c.department_id,
        child.c.actor_id == current.c.actor_id, child.c.action == 'request.undo',
        child.c.detail['receipt_id'].as_string() == current.c.id, child.c.target_id == ident,
        child.c.reason == event.reason).correlate(current, current_replies, event).exists()
    kind = reply['authorization_command']['kind'].as_string()
    before = current_items.c.value['before']['status'].as_string()
    legacy = and_(kind.is_(None), before == 'withdrawn', current_items.c.value['target_id'].as_string() == ident)

    source = (current.join(current_aliases, true()).join(current_items, true()).join(current_replies, true())
        .join(origin_event, and_(origin_event.c.department_id == current.c.department_id,
            origin_event.c.actor_id == current.c.actor_id, origin_event.c.action == 'request.decide',
            origin_event.c.target_id == ident))
        .join(origin, and_(origin.c.id == origin_event.c.detail['receipt_id'].as_string(),
            origin.c.department_id == current.c.department_id, origin.c.actor_id == origin_event.c.actor_id))
        .join(origin_aliases, true()).join(origin_items, true()).join(origin_replies, true()).join(operations, true())
        .join(row.id.table, and_(row.id == ident, row.department_id == current.c.department_id)))
    ordinal = select(m.RecordInsertion.seq).where(m.RecordInsertion.table_name == m.AuditEvent.__tablename__,
        m.RecordInsertion.record_id == origin_event.c.id).correlate(origin_event).scalar_subquery()
    reason = select(literal('Undo: ' + BULK_WITHDRAWAL_REASON)).select_from(source).where(
        current.c.id == event.detail['receipt_id'].as_string(), current.c.department_id == event.department_id,
        current.c.actor_id == event.actor_id, current.c.command_kind == 'bulk.apply',
        or_(event.action == 'bulk.apply', and_(event.action == 'request.undo', event.target_id == ident),
            _shares_bulk_reason(event)),
        linked, or_(kind == 'request.undo', legacy), undone['status'].as_string().in_(('submitted', 'approved')),
        ordinal < event.seq, origin.c.command_kind == 'bulk.apply',
        inverse['kind'].as_string() == 'bulk.apply', func.rtrim(inverse['payload']['reason'].as_string(), _TRAILING) == func.rtrim(event.reason, _TRAILING),
        inverse['payload']['undo_of'].as_string() == origin.c.id,
        operation['item_kind'].as_string() == 'request.undo', operation['target_id'].as_string() == ident,
        operation['expected_revision'].as_integer() == saved['revision'].as_integer(),
        saved['id'].as_string() == ident, saved['revision'].as_integer() + 1 == undone['revision'].as_integer(),
        row.person_id == saved['person_id'].as_string(), row.kind == saved['kind'].as_string(),
        row.person_id == undone['person_id'].as_string(), row.kind == undone['kind'].as_string(),
        _withdrawal_transition(origin_items.c.value, previous, true()),
        *([~can_read_withdrawal(actor, row, origin.c.actor_id)] if actor is not None else []),
        *([ident.in_(targets)] if targets is not None else [])).correlate(event).limit(1).scalar_subquery()
    return case((event.reason.startswith('Undo: ') & event.reason.not_in(
        ('Undo: ' + BULK_WITHDRAWAL_REASON, 'Undo: ' + BULK_MIXED_WITHDRAWAL_REASON)), reason))


def hidden_withdrawal_reason(db, actor, event):
    """Identify the private wording on historic decisions and their generated inverses."""
    receipt, request = m.CommandReceipt.__table__, m.RequestRecord.__table__
    row = request.c
    fixed = case((row.kind == 'absence_report', ABSENCE_WITHDRAWAL_REASON), else_=REQUEST_WITHDRAWAL_REASON)
    single = receipt.c.result['record']
    single_reason = select(fixed).select_from(receipt.join(request, row.id == single['id'].as_string())).where(
        receipt.c.id == event.detail['receipt_id'].as_string(), receipt.c.department_id == event.department_id,
        receipt.c.actor_id == event.actor_id, row.department_id == event.department_id,
        receipt.c.command_kind == 'request.decide', event.action == 'request.decide', row.id == event.target_id,
        single['status'].as_string() == 'withdrawn', ~can_read_withdrawal(actor, row, receipt.c.actor_id)
    ).correlate(event).scalar_subquery()

    aliases, items = _bulk_arrays(db, receipt.c.result, 'withdrawal_items')
    replies = json_array_rows(db, items.c.value['results'], 'withdrawal_replies')
    reply = replies.c.value
    saved = reply['record']
    linked = m.AuditEvent.__table__.alias('withdrawal_decision_event')
    event_binding = (linked.c.department_id == receipt.c.department_id,
        linked.c.action == 'request.decide', linked.c.detail['receipt_id'].as_string() == receipt.c.id,
        linked.c.actor_id == receipt.c.actor_id, linked.c.target_id == saved['id'].as_string())
    decided = select(linked.c.id).where(*event_binding).correlate(receipt, replies).exists()
    child = and_(event.action == 'request.decide', saved['id'].as_string() == event.target_id)
    child_category = _withdrawal_child_category(db, receipt, replies, event, saved, linked, event_binding)
    category = case((child, child_category), else_=3)
    bulk = select(func.min(category)).select_from(
        receipt.join(aliases, true()).join(items, true()).join(replies, true()).outerjoin(request,
            and_(row.id == saved['id'].as_string(), row.department_id == receipt.c.department_id))
    ).where(receipt.c.id == event.detail['receipt_id'].as_string(), receipt.c.command_kind == 'bulk.apply',
        receipt.c.department_id == event.department_id, receipt.c.actor_id == event.actor_id,
        or_(event.action == 'bulk.apply', child, _shares_bulk_reason(event)),
        _withdrawal_transition(items.c.value, reply, decided),
        or_(row.id.is_(None), and_(row.person_id == saved['person_id'].as_string(),
                                  row.kind == saved['kind'].as_string(), ~can_read_withdrawal(actor, row, receipt.c.actor_id)))
    ).correlate(event).scalar_subquery()
    # The old count includes skipped (and waiting) rows. Only actual executions carry commands.
    commands = json_array_rows(db, receipt.c.result['authorization_commands'], 'staged_execution_commands')
    executed_aliases, executed_items = _bulk_arrays(db, receipt.c.result, 'staged_result_items')
    executed = json_array_rows(db, executed_items.c.value['results'], 'staged_result_replies')
    legacy_execution = select(literal(1)).select_from(
        executed_aliases.join(executed_items, true()).join(executed, true())
    ).where(executed.c.value.is_not(None)).correlate(receipt).exists()
    no_executions = ~select(commands.c.value).where(commands.c.value.is_not(None)).correlate(receipt).exists() & ~legacy_execution
    staged = select(literal(NO_BULK_CHANGES_REASON)).select_from(receipt.join(aliases, true()).join(items, true())).where(
        event.action == 'bulk.apply', receipt.c.id == event.detail['receipt_id'].as_string(),
        receipt.c.command_kind == 'bulk.apply', receipt.c.department_id == event.department_id,
        receipt.c.actor_id == event.actor_id, receipt.c.result['staged_count'].as_integer() > 0,
        items.c.value['result'].as_string().in_(('staged', 'skipped')), no_executions,
        or_(receipt.c.result['count'].as_integer() == 0,
            receipt.c.result['authorization_commands'].as_string().is_not(None))
    ).correlate(event).limit(1).scalar_subquery()
    categories = {1: ABSENCE_WITHDRAWAL_REASON, 2: REQUEST_WITHDRAWAL_REASON,
                  3: BULK_WITHDRAWAL_REASON, 4: AMBIGUOUS_DECISION_REASON}
    linked_receipt = event.detail['receipt_id'].as_string().is_not(None)
    return case((and_(linked_receipt, event.reason.not_in((*categories.values(), BULK_MIXED_WITHDRAWAL_REASON, NO_BULK_CHANGES_REASON))), func.coalesce(
        staged, _historical_withdrawal_undo(db, event, actor=actor), single_reason, case(categories, value=bulk))))


def displayed_reason(db, actor, event):
    return masked_reason(event, hidden_withdrawal_reason(db, actor, event))


def with_displayed_reason(db, actor, query):
    """Project historical overrides once for the scoped audit query."""
    event = m.AuditEvent
    if db.bind.dialect.name != 'postgresql':
        return query, displayed_reason(db, actor, event)

    receipt = m.CommandReceipt
    linked = and_(receipt.id == event.detail['receipt_id'].as_string(),
                  receipt.department_id == event.department_id, receipt.actor_id == event.actor_id)
    result = cast(receipt.result, JSONB)
    # The path is a prefilter for the retained result envelopes. The projection below still
    # checks the exact aliases, transitions, execution events and viewer permissions.
    transitions = result.path_exists(cast(literal(
        'lax $.*[*] ? (@.before.status == "withdrawn" || exists(@.results[*] ? ('
        '@.record.status == "withdrawn" || @.authorization_command.kind == "request.undo")))'), JSONPATH))
    relevant = or_(
        and_(receipt.command_kind == 'request.decide', event.action == 'request.decide',
             receipt.result['record']['status'].as_string() == 'withdrawn'),
        and_(receipt.command_kind == 'bulk.apply', or_(transitions,
            and_(result.has_key('staged_count'), receipt.result['staged_count'].as_integer() > 0))))
    # Keep PostgreSQL from expanding the receipt subqueries separately in search, sort and output.
    overrides = (query.order_by(None).join(receipt, linked).where(relevant)
        .with_only_columns(event.id, hidden_withdrawal_reason(db, actor, event).label('reason'))
        .cte('audit_reason_overrides').prefix_with('MATERIALIZED'))
    return query.outerjoin(overrides, overrides.c.id == event.id), masked_reason(event, overrides.c.reason)


def read_scope(actor):
    """Apply privacy before audit paging, folding, search and export counts."""
    scope = authentication_read_scope(actor)
    if can_read_rules(actor):
        return scope
    e = m.AuditEvent
    kinds = func.coalesce(e.detail['item_kinds'].as_string(), '')
    rule_events = or_(*(or_(e.action.startswith(prefix + '.', autoescape=True),
                            kinds.like('%"' + prefix + '.%')) for prefix in ('policy', 'rule', 'exception')))
    return and_(scope, ~rule_events)


def _token(values):
    return base64.urlsafe_b64encode(json.dumps(values, separators=(',', ':')).encode()).decode().rstrip('=')


def _bounds(token, size):
    try:
        values = json.loads(base64.b64decode(token + '=' * (-len(token) % 4), altchars=b'-_', validate=True))
        if not isinstance(values, list) or len(values) != size or not all(isinstance(value, str) for value in values):
            raise ValueError
        for i in range(0, size, 2):
            values[i] = aware(datetime.fromisoformat(values[i]))
            UUID(values[i + 1])
        return values
    except (TypeError, ValueError, UnicodeError):
        require(False, 'INVALID_CURSOR', 'Reload the audit log to continue paging')


def _older(query, stamp, ident):
    e = m.AuditEvent
    # A cursor supplied by the caller must use a visible row's insertion order.
    seq = query.order_by(None).with_only_columns(e.seq).where(e.id == ident).correlate(None).scalar_subquery()
    return or_(e.created_at < stamp, and_(e.created_at == stamp, e.seq < seq))


def expand(query, run_id):
    newest, newest_id, oldest, oldest_id = _bounds(run_id, 4)
    return query.where(~_older(query, oldest, oldest_id),
        or_(_older(query, newest, newest_id), m.AuditEvent.id == newest_id))


def masked_reason(event, withdrawal=None):
    """Use the displayed reason for audit rows, grouping, searches and export."""
    fields = func.coalesce(event.detail['payload_fields'].as_string(), '')
    absence = or_(and_(event.action == 'request.create', or_(
        event.reason == 'Absence reported', event.detail['absence_category'].as_string().is_not(None),
        and_(fields.like('%"assignment_id"%'), fields.like('%"publication_id"%')))),
        and_(event.action == 'request.decide', event.reason == ABSENCE_WITHDRAWAL_REASON))
    reason = case((absence, literal('')), else_=event.reason)
    return reason if withdrawal is None else func.coalesce(withdrawal, reason)


def system_role_grant_source(event):
    source = event.detail['source'].as_string()
    return case((and_(event.action == 'role.grant', source.in_(SYSTEM_ROLE_GRANT_LABELS)), source))


def actor_display_name(event, person=None):
    actor_name = func.coalesce(person.display_name, m.Identity.display_name) if person is not None else m.Identity.display_name
    return case(SYSTEM_ROLE_GRANT_LABELS, value=system_role_grant_source(event), else_=actor_name)


def actor_person_id(event, person):
    return case((system_role_grant_source(event).is_not(None), literal(None)), else_=person.id)


def mask_balance_details(db, actor, events):
    """Apply request balance visibility to the audit projection without changing stored events."""
    from .availability import readable_request_balance_ids

    marked = []
    for event in events:
        detail = event.get('detail') or {}
        if 'leave_balance_overdrawn' in detail or 'balance_confirmation' in (detail.get('payload_fields') or ()):
            marked.append((event, event.get('target_id') if event['action'] == 'request.decide' else None))
    visible = readable_request_balance_ids(db, actor, {target for _, target in marked if target})
    for event, target in marked:
        if target not in visible:
            detail = dict(event['detail'])
            detail.pop('leave_balance_overdrawn', None)
            if 'balance_confirmation' in (detail.get('payload_fields') or ()):
                detail['payload_fields'] = [key for key in detail['payload_fields'] if key != 'balance_confirmation']
            event['detail'] = detail


def folded(db, query, zone, limit, cursor=None, *, reason=None, actor=None):
    """Find consecutive islands in SQL, then hydrate only one representative per returned run."""
    e = m.AuditEvent
    if db.bind.dialect.name == 'sqlite':
        # SQLite is the local harness backend; production uses PostgreSQL's native timezone conversion.
        db.connection().connection.driver_connection.create_function('audit_local_day', 1,
            lambda value: aware(datetime.fromisoformat(value)).astimezone(zone).date().isoformat(), deterministic=True)
        day = func.audit_local_day(e.created_at)
    else:
        day = cast(func.timezone(zone.key, e.created_at), Date)
    source = query.order_by(None).with_only_columns(e.id, e.seq, e.created_at, e.action, e.actor_id,
        system_role_grant_source(e).label('actor_source'),
        (masked_reason(e) if reason is None else reason).label('reason'),
        func.coalesce(e.detail['catalogue'].as_string(), '').label('catalogue'), day.label('day'),
        case((or_(e.detail['leave_allowance_changes'].as_string().is_not(None),
                  e.action.in_(RULE_SUBJECT_ACTIONS)), e.id), else_='').label('separate_event')).subquery()
    order = (source.c.created_at.desc(), source.c.seq.desc())
    signature = [source.c[key] for key in ('action', 'actor_id', 'actor_source', 'reason', 'catalogue', 'day', 'separate_event')]
    position = func.row_number().over(order_by=order)
    ranked = select(source, position.label('position'),
        (position - func.row_number().over(partition_by=signature, order_by=order)).label('island')).cte()
    keys = [ranked.c[column.key] for column in signature] + [ranked.c.island]
    groups = select(*keys, func.count().label('count'),
        func.min(ranked.c.position).label('newest'), func.max(ranked.c.position).label('oldest'),
        func.min(ranked.c.created_at).label('first_at'), func.max(ranked.c.created_at).label('last_at')).group_by(*keys).subquery()
    newest, oldest = ranked.alias('newest'), ranked.alias('oldest')
    actor_person = aliased(m.Person) if actor is not None else None
    person_id_col = actor_person_id(e, actor_person) if actor_person is not None else literal(None)
    page = (select(e, actor_display_name(e, actor_person), person_id_col, groups.c.count, groups.c.first_at, groups.c.last_at, oldest.c.id, groups.c.reason)
        .select_from(groups).join(newest, newest.c.position == groups.c.newest)
        .join(oldest, oldest.c.position == groups.c.oldest).join(e, e.id == newest.c.id)
        .outerjoin(m.Identity, m.Identity.id == e.actor_id))
    if actor_person is not None:
        page = page.outerjoin(actor_person, and_(
            actor_person.id == m.Identity.person_id,
            department_person(actor.organisation_id, actor.department_id, person=actor_person)))
    page = page.order_by(e.created_at.desc(), e.seq.desc())
    if cursor:
        page = page.where(_older(query, *_bounds(cursor, 2)))
    rows = list(db.execute(page.limit(limit + 1)))
    events = []
    for event, name, person_id, count, first, last, oldest_id, visible_reason in rows[:limit]:
        events.append({**record(event), 'reason': visible_reason,
            'kind': event.action.split('.', 1)[0], 'actor_display_name': name, 'actor_person_id': person_id,
            'count': count, 'first_at': aware(first).isoformat(), 'last_at': aware(last).isoformat(),
            'first_id': oldest_id, 'last_id': event.id,
            'run_id': _token([aware(last).isoformat(), event.id, aware(first).isoformat(), oldest_id])})
    return {'events': events, 'has_more': len(rows) > limit,
        'next_cursor': _token([events[-1]['last_at'], events[-1]['last_id']]) if len(rows) > limit else None,
        'changes': sum(event['count'] for event in events)}


def _subject(kind, value, names):
    def name(ident):
        return names.get(ident, ident or 'Everyone')

    def span(start='starts_on', end='ends_on'):
        return (f" from {value[start]}" if value.get(start) else '') + (f" until {value[end]}" if value.get(end) else '')

    if kind == 'role':
        return f"{s.ROLE_LABELS.get(value.get('role'), value.get('role', 'Role'))} to {name(value.get('identity_id'))}" + span()
    if kind == 'self_approval':
        who = name(value['identity_id']) if value.get('identity_id') else s.ROLE_LABELS.get(value.get('role'), value.get('role', 'Everyone'))
        return f"{who}: {', '.join(value.get('actions', []))}" + span()
    if kind == 'review_route':
        return value.get('name')
    if kind == 'review_delegation':
        return f"{name(value.get('delegator_id'))} to {name(value.get('delegate_id'))}" + span('starts_at', 'expires_at')
    if kind in RELATIONSHIP_ITEMS:
        item = value.get(RELATIONSHIP_ITEMS[kind])
        return f"{names.get(value.get('person_id'), 'Former staff member')}: {names.get(item, 'removed item')}" + span()
    return value.get('display_name') or names.get(value.get('identity_id'))


SUBJECT_MODELS = {'role': m.RoleBinding, 'self_approval': m.SelfApprovalPermission,
    'review_route': m.ReviewRoute, 'review_delegation': m.ReviewDelegation,
    'identity': m.Identity, 'account': m.Identity,
    'membership': m.Membership, 'eligibility': m.Eligibility, 'grant': m.CapabilityGrant,
    'programme_membership': m.ProgrammeMembership}
# A person's dated record names the person and its item. Only ids are stored with the event; names are read when the
# log is shown, so a person whose details were removed is never named again by their history.
RELATIONSHIP_ITEMS = {'membership': 'category_id', 'eligibility': 'service_id', 'grant': 'capability_id',
                      'programme_membership': 'programme_id'}
SUBJECT_FIELDS = ('person_id', 'category_id', 'service_id', 'capability_id', 'programme_id', 'starts_on', 'ends_on')


def _names(db, department_id, values):
    """Display names for every account, person and catalogue item these subjects mention, one query per table."""
    ids = {value[key] for value in values if value for key in
           ('identity_id', 'delegator_id', 'delegate_id', 'person_id', *RELATIONSHIP_ITEMS.values()) if value.get(key)}
    if not ids:
        return {}
    names = dict(db.execute(select(m.Identity.id, m.Identity.display_name).where(m.Identity.id.in_(ids))).all())
    for model, label in ((m.Person, m.Person.display_name), (m.Category, m.Category.name),
                         (m.Service, m.Service.name), (m.Capability, m.Capability.name), (m.Programme, m.Programme.name)):
        query = select(model.id, label).where(model.id.in_(ids))
        query = query.where(model.organisation_id == db.get(m.Department, department_id).organisation_id) \
            if model is m.Person else query.where(model.department_id == department_id)
        names.update(db.execute(query).all())
    return names


def _result_value(result):
    return next((result[key] for key in ('record', 'permission', 'route', 'delegation', 'identity')
        if isinstance(result.get(key), dict)), {'identity_id': result['identity_id']} if result.get('identity_id') else None)


def _stored(event):
    detail = event.get('detail') or {}
    return detail.get('subject') if event['kind'] in RELATIONSHIP_ITEMS else None


RULE_SUBJECT_ACTIONS = {action for action in AUDIT_ACTION_CATALOGUE if action.startswith('policy.')} | {
    'rule.propose', 'rule.migrate_to_catalogue',
}


def _rule_label(name, revision):
    if name:
        return f'{name} v{revision}' if revision else name
    return None


def _rule_result_label(result, target=None):
    rows = [result['record']] if result.get('record') else result.get('records', [])
    if target and all(row.get('id') != target for row in rows):
        return None
    return ', '.join(_rule_label(row['name'], row['revision']) for row in rows
                     if row.get('name') and row.get('revision')) or None


def _bulk_rule_labels(result):
    labels = {}
    for item in result.get('items', []):
        for reply in item.get('results', []):
            command = (reply.get('authorization_command') or {}).get('kind')
            if command in RULE_SUBJECT_ACTIONS and (label := _rule_result_label(reply)):
                action = event_action(command, reply)
                row = reply.get('record') or {}
                for target in {row.get('id'), item.get('target_id')} - {None}:
                    key = (action, target)
                    # Legacy bulk proposals could point at the previous rule. A repeated target needs other evidence.
                    labels[key] = label if labels.get(key, label) == label else None
    return labels


def _rule_history_labels(db, department_id, event_ids):
    if not event_ids:
        return {}
    e, h, p = m.AuditEvent, m.DefinitionHistory, m.Policy
    history = select(h.id).where(h.department_id == e.department_id, h.kind == 'policy',
        h.object_id == e.target_id, h.created_at <= e.created_at
    ).order_by(h.object_revision.desc()).limit(1).correlate(e).scalar_subquery()
    rows = db.execute(select(e.id, h.snapshot['name'].as_string(), h.object_revision, p.name,
        case((p.revision == 1, p.revision))).select_from(e).outerjoin(h, h.id == history).outerjoin(p,
        and_(p.department_id == e.department_id, p.id == e.target_id, p.created_at <= e.created_at)
    ).where(e.department_id == department_id, e.id.in_(event_ids)))
    return {ident: _rule_label(old_name or name, revision or initial_revision)
            for ident, old_name, revision, name, initial_revision in rows}


def _historical_rule_labels(db, department_id, events):
    """Resolve event-time names in page-sized batches. A current record alone cannot prove a past revision."""
    receipt_ids = {event['detail']['receipt_id'] for event in events if (event.get('detail') or {}).get('receipt_id')}
    r = m.CommandReceipt
    receipts = {(ident, actor_id): (result, kind) for ident, actor_id, result, kind in db.execute(
        select(r.id, r.actor_id, r.result, r.command_kind).where(r.department_id == department_id,
            r.id.in_(receipt_ids)))} if receipt_ids else {}
    bulk_labels = {key: _bulk_rule_labels(result) for key, (result, kind) in receipts.items() if kind == 'bulk.apply'}
    labels, unresolved = {}, set()
    for event in events:
        key = ((event.get('detail') or {}).get('receipt_id'), event.get('actor_id'))
        result, kind = receipts.get(key, ({}, None))
        action, target = event['action'], event.get('target_id')
        if kind == 'bulk.apply':
            label = bulk_labels[key].get((action, target))
        else:
            label = _rule_result_label(result, target) if kind and event_action(kind, result) == action else None
        if label:
            labels[event['id']] = label
        elif target:
            unresolved.add(event['id'])
    return {**_rule_history_labels(db, department_id, unresolved), **labels}


def subjects(db, department_id, events):
    """Resolve historical targets in bounded batches, preferring the event-time snapshot."""
    pending = [event for event in events if not (event.get('detail') or {}).get('target_label') and not _stored(event)]
    rule_labels = _historical_rule_labels(db, department_id, [event for event in pending
        if event['action'] in RULE_SUBJECT_ACTIONS])
    receipt_ids = {(event.get('detail') or {}).get('receipt_id') for event in pending if event['kind'] in SUBJECT_MODELS}
    receipt_ids.discard(None)
    receipts = {ident: _result_value(result) for ident, result in db.execute(
        select(m.CommandReceipt.id, m.CommandReceipt.result).where(m.CommandReceipt.department_id == department_id,
            m.CommandReceipt.id.in_(receipt_ids)))} if receipt_ids else {}
    records = {}
    for kind, model in SUBJECT_MODELS.items():
        ids = {event['target_id'] for event in pending if event['kind'] == kind and event.get('target_id')
            and not receipts.get((event.get('detail') or {}).get('receipt_id'))}
        if not ids:
            continue
        query = select(model).where(model.id.in_(ids))
        if model is m.Identity:
            query = query.where(model.id.in_(select(m.RoleBinding.identity_id).where(m.RoleBinding.department_id == department_id)))
        else:
            query = query.where(model.department_id == department_id)
        for row in db.scalars(query):
            records[kind, row.id] = record(row, exclude=('password_hash',))
    values = {id(event): _stored(event) or receipts.get((event.get('detail') or {}).get('receipt_id'))
              or records.get((event['kind'], event.get('target_id'))) for event in events}
    names = _names(db, department_id, values.values())
    for event in events:
        value = values[id(event)]
        event['target_label'] = ((event.get('detail') or {}).get('target_label') or rule_labels.get(event.get('id'))
                                 or (_subject(event['kind'], value, names) if value else None))
        event['summary'] = audit_summary(event['action'], event.get('count') or 1, event['target_label'])
    return events


def event_action(kind, result):
    if result.get('staffing_proposal'):
        return 'rule.propose'
    approval = result.get("approval")
    return f"{kind}_pending" if kind in {"policy.retire", "policy.restore"} and approval and not approval["complete"] else kind


def subject_detail(db, kind, result, *, department_id=None):
    """Persist only the subject and selected evidence needed to describe the change, never account credentials or private request text."""
    for key in ('staffing_proposal', 'staffing_decision', 'staffing_proposals'):
        if value := result.get(key):
            entries = value if isinstance(value, list) else [value]
            return {key: [{k: v for k, v in entry.items() if k != 'reason'} for entry in entries]}
    if kind == 'department.leave_balance_settings' and result.get('leave_allowance_changes'):
        return {'leave_allowance_changes': result['leave_allowance_changes']}
    if kind == 'department.create':
        return {'target_label': result['department']['name'],
                'first_admin_binding_id': result['first_admin_binding']['id'], 'created': result['created']}
    if kind.startswith('workspace.') and any(result.get(k) for k in ('review_items', 'gap_acknowledgements', 'rejected_review_items', 'review_item_decisions')):
        return {k: result[k] for k in ('review_items', 'gap_acknowledgements', 'rejected_review_items', 'review_item_decisions') if k in result}
    if kind in RULE_SUBJECT_ACTIONS:
        detail = {'approval': result['approval']} if kind in {'policy.retire', 'policy.restore'} and result.get('approval') else {}
        if label := _rule_result_label(result):
            detail['target_label'] = label
        return detail
    head = kind.split('.', 1)[0]
    if head not in SUBJECT_MODELS:
        return {}
    value = _result_value(result)
    if not value:
        return {}
    if kind == "account.invite":
        identity_id = value.get("id")
        query = select(m.RoleBinding.role).where(m.RoleBinding.identity_id == identity_id)
        if department_id:
            query = query.where(m.RoleBinding.department_id == department_id)
        roles = sorted(db.scalars(query)) if identity_id else []
        person_name = None
        if department_id and value.get("person_id"):
            dept = db.get(m.Department, department_id)
            if dept is not None:
                person_name = db.scalar(select(m.Person.display_name).where(
                    m.Person.id == value["person_id"], department_person(dept.organisation_id, department_id)))
        label = person_name or (value.get("display_name") or "").strip() or "Account"
        return {"target_label": f"{label} · {', '.join(s.ROLE_LABELS.get(role, role) for role in roles)}" if roles else label,
                "roles": roles, "is_test": value.get("is_test", False)}
    if kind == "account.test_classification":
        return {'target_label': _subject(head, value, {}), 'is_test': value['is_test'],
                'previous_is_test': result['previous_is_test']}
    if kind == "identity.bind":
        return {'target_label': _subject(head, value, {}), 'is_test': value.get('is_test', False)}
    if kind == "identity.link_person":
        return {'target_label': _subject(head, value, {}), 'person_id': value.get('person_id'),
                'previous_person_id': result.get('previous_person_id')}
    if head in RELATIONSHIP_ITEMS:
        return {'subject': {key: json_value(value[key]) for key in SUBJECT_FIELDS if value.get(key) is not None}}
    ids = {value[key] for key in ('identity_id', 'delegator_id', 'delegate_id') if value.get(key)}
    names = dict(db.execute(select(m.Identity.id, m.Identity.display_name).where(m.Identity.id.in_(ids))).all()) if ids else {}
    return {'target_label': _subject(head, value, names)}


def command_event(db, kind, result, *, department_id, actor_id, target_id, reason, correlation_id, detail):
    return m.AuditEvent(department_id=department_id, actor_id=actor_id, action=event_action(kind, result),
        target_id=target_id, reason=reason, correlation_id=correlation_id,
        detail={**subject_detail(db, kind, result, department_id=department_id), **detail})


def summary_match(db, actor, q):
    """Search clauses for what an entry shows besides its reason and actor: its sentence and its subject."""
    from sqlalchemy import false
    from packages.contracts.audit import summary_actions
    e = m.AuditEvent
    like, escape = "%" + re.sub(r"([\\%_])", r"\\\1", q.strip()) + "%", "\\"
    actions = summary_actions(q)
    people = select(m.Person.id).where(m.Person.organisation_id == actor.organisation_id,
                                       m.Person.display_name.ilike(like, escape=escape))
    items = {key: select(model.id).where(model.department_id == actor.department_id, model.name.ilike(like, escape=escape))
             for key, model in (('category_id', m.Category), ('service_id', m.Service), ('capability_id', m.Capability))}
    return [e.action.in_(actions) if actions else false(),
            e.detail[('subject', 'person_id')].as_string().in_(people),
            *(e.detail[('subject', key)].as_string().in_(ids) for key, ids in items.items()),
            e.detail['target_label'].as_string().ilike(like, escape=escape)]
