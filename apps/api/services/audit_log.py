"""Bounded audit runs; raw history and export retain every immutable event."""
import base64
import re
from copy import deepcopy
import json
from datetime import datetime
from uuid import UUID

from sqlalchemy import Date, and_, case, cast, func, literal, or_, select, true

from apps.api import models as m
from apps.api.auth import SESSION_EVENT_REASONS, can_read_rules
from apps.api.errors import require
from apps.api.serialization import json_array_rows, json_value, record
from packages.contracts.audit import AUDIT_ACTION_CATALOGUE, SYSTEM_ROLE_GRANT_LABELS, audit_summary
from packages.contracts import schemas as s
from packages.domain.time import aware


ABSENCE_WITHDRAWAL_REASON = 'Absence withdrawn'
REQUEST_WITHDRAWAL_REASON = 'Request withdrawn'
BULK_WITHDRAWAL_REASON = 'Requests withdrawn'
BULK_MIXED_WITHDRAWAL_REASON = 'Bulk changes including withdrawals'


def authentication_read_scope(actor):
    """An operator without an admin or auditor role reads only its own sign-in activity."""
    if actor.permits('operator') and not actor.permits('admin', 'auditor'):
        e = m.AuditEvent
        # Session events name their session's owner; a first sign-in's actor is the person signing in.
        owner = func.coalesce(e.detail['identity_id'].as_string(), e.actor_id)
        return or_(e.action.not_in((*SESSION_EVENT_REASONS, 'account.first_sign_in')), owner == actor.identity_id)
    return true()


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


def hidden_bulk_withdrawal_reason(db, actor, event):
    """Identify written bulk withdrawals from committed child results, including after Undo."""
    receipt, request = m.CommandReceipt.__table__, m.RequestRecord.__table__
    items = json_array_rows(db, receipt.c.result['items'], 'withdrawal_items')
    replies = json_array_rows(db, items.c.value['results'], 'withdrawal_replies')
    reply = replies.c.value
    saved = reply['record']
    row = request.c
    outer = m.AuditEvent.__table__.alias('withdrawal_batch_event')
    shared = select(outer.c.id).where(outer.c.department_id == event.department_id,
        outer.c.action == 'bulk.apply', outer.c.detail['receipt_id'].as_string() == receipt.c.id,
        outer.c.actor_id == event.actor_id, outer.c.reason == event.reason).correlate(event, receipt).exists()
    child = and_(event.action == 'request.decide', saved['id'].as_string() == event.target_id)
    # A linked child can name its request type. The enclosing batch has one shared reason.
    category = case((child, case((saved['kind'].as_string() == 'absence_report', 1), else_=2)), else_=3)
    visible = select(func.min(category)).select_from(
        receipt.join(items, true()).join(replies, true()).outerjoin(request,
            and_(row.id == saved['id'].as_string(), row.department_id == receipt.c.department_id))
    ).where(receipt.c.id == event.detail['receipt_id'].as_string(), receipt.c.command_kind == 'bulk.apply',
        receipt.c.department_id == event.department_id, receipt.c.actor_id == event.actor_id,
        or_(event.action == 'bulk.apply', child, shared),
        reply['authorization_command']['kind'].as_string() == 'request.decide',
        reply['authorization_command']['payload']['decision'].as_string() == 'withdraw',
        saved['status'].as_string() == 'withdrawn',
        or_(row.id.is_(None), receipt.c.actor_id != actor.identity_id)
    ).correlate(event).scalar_subquery()
    categories = {1: ABSENCE_WITHDRAWAL_REASON, 2: REQUEST_WITHDRAWAL_REASON, 3: BULK_WITHDRAWAL_REASON}
    return case((and_(event.detail['batch_id'].as_string().is_not(None),
                      event.reason.not_in((*categories.values(), BULK_MIXED_WITHDRAWAL_REASON))),
                 case(categories, value=visible)))


def withdrawal_inverse(result):
    """Return the generated inverse with its shared withdrawal wording replaced."""
    reverse = result.get('undo') or {}
    payload = reverse.get('payload') or {}
    reason = payload.get('reason') or ''
    if (reverse.get('kind') != 'bulk.apply' or not reason.startswith('Undo: ')
            or reason == 'Undo: ' + BULK_MIXED_WITHDRAWAL_REASON):
        return None
    withdrawn = set()
    for item in result.get('items', []):
        for reply in item.get('results', []):
            saved = reply.get('record') or {}
            ident = saved.get('id')
            if not ident or saved.get('status') != 'withdrawn':
                continue
            command = reply.get('authorization_command')
            if command is None:
                # Older receipts bind the transition through the item and its matching inverse.
                before = (item.get('before') or {}).get('status')
                if item.get('target_id') == ident and before in {None, 'submitted', 'approved'}:
                    withdrawn.add(ident)
            elif command.get('kind') == 'request.decide' and (command.get('payload') or {}).get('decision') == 'withdraw':
                withdrawn.add(ident)
    items = payload.get('items', [])
    if not any(item.get('item_kind') == 'request.undo' and item.get('target_id') and item['target_id'] in withdrawn for item in items):
        return None
    projected = deepcopy(payload)
    generated_reason = reason.removeprefix('Undo: ')
    projected['reason'] = 'Undo: ' + BULK_WITHDRAWAL_REASON
    for item in projected['items']:
        part = item.get('payload') or {}
        # The envelope may truncate the source reason. Inverses retain the complete shared reason.
        if isinstance(text := part.get('reason'), str) and text[:490] == generated_reason:
            part['reason'] = BULK_WITHDRAWAL_REASON
    return projected


def displayed_reason(db, actor, event):
    return masked_reason(event, hidden_bulk_withdrawal_reason(db, actor, event))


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


def actor_display_name(event):
    return case(SYSTEM_ROLE_GRANT_LABELS, value=system_role_grant_source(event), else_=m.Identity.display_name)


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


def folded(db, query, zone, limit, cursor=None, *, reason=None):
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
    page = (select(e, actor_display_name(e), groups.c.count, groups.c.first_at, groups.c.last_at, oldest.c.id, groups.c.reason)
        .select_from(groups).join(newest, newest.c.position == groups.c.newest)
        .join(oldest, oldest.c.position == groups.c.oldest).join(e, e.id == newest.c.id)
        .outerjoin(m.Identity, m.Identity.id == e.actor_id)
        .order_by(e.created_at.desc(), e.seq.desc()))
    if cursor:
        page = page.where(_older(query, *_bounds(cursor, 2)))
    rows = list(db.execute(page.limit(limit + 1)))
    events = []
    for event, name, count, first, last, oldest_id, visible_reason in rows[:limit]:
        events.append({**record(event), 'reason': visible_reason,
            'kind': event.action.split('.', 1)[0], 'actor_display_name': name,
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
        label = value.get("display_name") or value.get("username") or identity_id or "Account"
        return {"target_label": f"{label} · {', '.join(s.ROLE_LABELS.get(role, role) for role in roles)}" if roles else label,
                "roles": roles}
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
