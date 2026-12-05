"""Decision history: server-side filters span all history, and the CSV export carries the same filters safely."""
from packages.domain.time import now as clock_now
import csv
import io
import json
import pytest
from uuid import uuid4
from datetime import datetime, timedelta, timezone
from urllib.parse import quote_plus
from zoneinfo import ZoneInfo
from sqlalchemy import select, true
from apps.api import main
from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import home
from .clock_support import freeze_clock
from .governance_support import identity
from .test_bulk_collection_permissions import bulk_ids


pytestmark = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)


def events(h, query, role='auditor'):
    return h.get(role, '/api/audit?' + query)['events']


def export(h, query='', role='auditor', status=200):
    response = h.client(role).get('/api/audit.csv?' + query)
    assert response.status_code == status, response.text
    return response


@pytest.mark.parametrize('category', ['sick', None])
def test_absence_report_audit_uses_fixed_reason_and_optional_category(h, category):
    from .test_published_changes import issued
    identity(h, 'audit_admin', ['admin', 'auditor'])
    pub, shifts = issued(h)
    payload = {'kind': 'absence_report', 'publication_id': pub,
        'assignment_id': shifts[0]['participants'][0]['id'], 'reason': 'Private health explanation',
        'note': 'Private note', **({'category': category} if category is not None else {})}
    reply = h.command('staff', 'request.create', payload)
    with transaction(h.app.state.engine) as db:
        stored = db.scalar(select(m.AuditEvent).where(m.AuditEvent.detail['receipt_id'].as_string() == reply['receipt_id']))
        assert stored.reason == 'Absence reported'
    for role in ('auditor', 'audit_admin', 'operator'):
        event = next(event for event in h.get(role, '/api/audit?people=false')['events']
                     if event['action'] == 'request.create' and event['detail'].get('receipt_id') == reply['receipt_id'])
        assert event['reason'] == ''
        assert event['detail'].get('absence_category') == category
        assert 'Private health explanation' not in str(event) and 'Private note' not in str(event)


def test_old_and_new_absence_audit_reasons_are_masked_on_every_read_path(h):
    identity_id = h.seed['identities']['coordinator']
    with transaction(h.app.state.engine, write=True) as db:
        db.add_all([
            m.AuditEvent(department_id=h.seed['department_id'], actor_id=identity_id, action='request.create',
                reason='Old hidden health reason', target_id=None, correlation_id=str(uuid4()),
                detail={'payload_fields': ['kind', 'assignment_id', 'publication_id']}),
            m.AuditEvent(department_id=h.seed['department_id'], actor_id=identity_id, action='request.create',
                reason='Absence reported', target_id=None, correlation_id=str(uuid4()),
                detail={'payload_fields': ['kind', 'assignment_id', 'publication_id'], 'absence_category': 'sick'}),
            m.AuditEvent(department_id=h.seed['department_id'], actor_id=identity_id, action='request.create',
                reason='Ordinary leave request', target_id=None, correlation_id=str(uuid4()),
                detail={'payload_fields': ['kind', 'start', 'end']}),
        ])
    for role in ('auditor', 'operator'):
        raw = h.get(role, '/api/audit?people=false')['events']
        hidden = [event for event in raw if event['action'] == 'request.create' and event['detail'].get('payload_fields') ==
                  ['kind', 'assignment_id', 'publication_id']]
        assert hidden and all(event['reason'] == '' for event in hidden)
        folded = h.get(role, '/api/audit?people=false&fold=true')['events']
        assert all(event['reason'] == '' for event in folded
                   if event['action'] == 'request.create' and event['detail'].get('payload_fields') ==
                   ['kind', 'assignment_id', 'publication_id'])
        csv_text = export(h, role=role).text
        assert 'Old hidden health reason' not in csv_text
        assert 'Absence reported' not in csv_text
        assert 'Ordinary leave request' in csv_text
        assert not h.get(role, '/api/audit?q=Old+hidden+health+reason&people=false')['events']


def test_absence_audit_search_and_collection_reason_use_the_masked_reason(h):
    actor_id = h.seed['identities']['coordinator']
    secret = 'Confidential absence secret'
    with transaction(h.app.state.engine, write=True) as db:
        db.add_all([
            m.AuditEvent(department_id=h.seed['department_id'], actor_id=actor_id, action='request.create',
                reason=secret, target_id=None, correlation_id=str(uuid4()),
                detail={'target_label': 'privacy-absence', 'payload_fields': ['kind', 'assignment_id', 'publication_id']}),
            m.AuditEvent(department_id=h.seed['department_id'], actor_id=actor_id, action='request.create',
                reason='Null payload reason', target_id=None, correlation_id=str(uuid4()),
                detail={'target_label': 'privacy-null', 'payload_fields': None}),
            m.AuditEvent(department_id=h.seed['department_id'], actor_id=actor_id, action='request.create',
                reason='AAA visible reason', target_id=None, correlation_id=str(uuid4()),
                detail={'target_label': 'privacy-visible', 'payload_fields': ['kind']}),
        ])
    name = next(person['display_name'] for person in h.get('auditor', '/api/audit')['people'] if person['id'] == actor_id)
    by_actor = h.get('auditor', '/api/audit?people=false&q=' + quote_plus(name))['events']
    absence = next(event for event in by_actor if event['detail'].get('target_label') == 'privacy-absence')
    assert absence['reason'] == ''
    by_null_reason = h.get('auditor', '/api/audit?people=false&q=' + quote_plus('Null payload reason'))['events']
    assert next(event for event in by_null_reason if event['detail'].get('target_label') == 'privacy-null')['reason'] == 'Null payload reason'

    contains_secret = quote_plus(json.dumps({'conditions': {'conditions': [
        {'field': 'reason', 'op': 'contains', 'value': secret}]}}))
    filtered = h.get('auditor', '/api/audit?people=false&filter=' + contains_secret)['events']
    assert not any(event['detail'].get('target_label') == 'privacy-absence' for event in filtered)

    sorted_rows = h.get('auditor', '/api/audit?people=false&filter=' + quote_plus(json.dumps({
        'sort': ['reason', 'asc']})))['events']
    privacy_rows = [event['detail'].get('target_label') for event in sorted_rows
                    if event['detail'].get('target_label', '').startswith('privacy-')]
    assert privacy_rows[:2] == ['privacy-absence', 'privacy-visible']


def test_withdrawn_absence_audit_uses_a_fixed_reason_and_is_masked(h):
    from .test_published_changes import issued
    pub, shifts = issued(h)
    request = h.command('staff', 'request.create', {'kind': 'absence_report', 'publication_id': pub,
        'assignment_id': shifts[0]['participants'][0]['id'], 'reason': 'Synthetic absence report'})['record']
    note = 'Private withdrawal explanation'
    withdrawn = h.command('staff', 'request.decide', {'decision': 'withdraw', 'reason': note},
                          target=request['id'], revision=request['revision'])['record']
    with transaction(h.app.state.engine) as db:
        event = db.scalar(select(m.AuditEvent).where(m.AuditEvent.target_id == request['id'],
            m.AuditEvent.action == 'request.decide'))
        assert event.reason == 'Absence withdrawn'
        assert db.get(m.RequestRecord, request['id']).decision_reason == withdrawn['decision_reason'] == event.reason
    event = next(event for event in h.get('auditor', '/api/audit?people=false')['events']
                 if event['target_id'] == request['id'] and event['action'] == 'request.decide')
    assert event['reason'] == ''
    undone = h.command('staff', 'request.undo', {'reason': 'Undo synthetic withdrawal'},
                       target=request['id'], revision=withdrawn['revision'])['record']
    assert undone['status'] == 'submitted' and undone['decision_reason'] is None


def test_legacy_absence_withdrawal_text_is_private_in_request_and_bulk_reads(h):
    from .test_published_changes import issued
    pub, shifts = issued(h)
    request = h.command('staff', 'request.create', {'kind': 'absence_report', 'publication_id': pub,
        'assignment_id': shifts[0]['participants'][0]['id'], 'reason': 'Synthetic absence report'})['record']
    request_id = request['id']
    h.command('staff', 'request.decide', {'decision': 'withdraw', 'reason': 'Synthetic withdrawal'},
              target=request_id, revision=request['revision'])
    note = 'legacy withdrawal sentinel'
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.RequestRecord, request_id).decision_reason = note

    def bulk_rows(role, **where):
        query = {'selection': {'collection': 'requests', **({'where': where} if where else {})},
                 'columns': ['decision_reason']}
        response = h.client(role).get('/api/bulk/rows', params={'query': json.dumps(query)})
        assert response.status_code == (403 if role == 'auditor' else 200), response.text
        assert (note in response.text) == (role == 'staff')
        return response.json()

    for role, reason in [('staff', note), ('approver', None)]:
        listed = h.get(role, '/api/requests?status=withdrawn')['requests']
        unified = h.get(role, '/api/requests/all?status=withdrawn')['items']
        panel = h.get(role, f'/api/requests/all?id={request_id}')
        rows = bulk_rows(role)['rows']
        for records in (listed, unified, [panel['item']], rows):
            assert next(row for row in records if row['id'] == request_id)['decision_reason'] == reason
        assert (note in json.dumps(panel)) == (role == 'staff')
        assert bulk_rows(role, q=note, search_options={'scope': 'self'})['count'] == int(role == 'staff')
        assert bulk_rows(role, filters={'decision_reason': [note]})['count'] == int(role == 'staff')

    h.get('auditor', '/api/requests?status=withdrawn', status=403)
    assert h.get('auditor', '/api/requests/all?status=withdrawn')['items'] == []
    h.get('auditor', f'/api/requests/all?id={request_id}', status=404)
    bulk_rows('auditor')
    bulk_rows('auditor', q=note, search_options={'scope': 'self'})
    assert events(h, 'people=false&q=' + quote_plus(note)) == []
    with transaction(h.app.state.engine) as db:
        assert db.get(m.RequestRecord, request_id).decision_reason == note


def _save_old_bulk_withdrawal(h, request, note, *, manifest):
    request_id = request['id']
    batch_id = m.uid()
    actor_id, department_id = h.seed['identities']['staff'], h.seed['department_id']
    child = {'record': {**request, 'status': 'withdrawn', 'revision': request['revision'] + 1,
                        'decision_reason': note, 'details': {**request['details'], 'withdrawn_by': actor_id}}}
    if manifest:
        child['authorization_command'] = {'kind': 'request.decide', 'payload': {'decision': 'withdraw'}}
    inverse = {'items': [{'item_kind': 'request.undo', 'target_id': request_id,
                         'expected_revision': child['record']['revision'], 'payload': {'reason': note}}],
               'undo_of': batch_id, 'resolutions': {}, 'reason': 'Undo: ' + note}
    original = {'items': [{'target_id': request_id, 'before': {'status': request['status']},
                           'after': {'status': 'withdrawn'}, 'record': child['record'], 'results': [child]}],
                'undo': {'kind': 'bulk.apply', 'payload': inverse}}
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.RequestRecord, request_id)
        row.status, row.decision_reason, row.decided_at = 'withdrawn', note, m.now()
        row.revision += 1
        row.details = child['record']['details']
        db.add(m.CommandReceipt(id=batch_id, department_id=department_id, actor_id=actor_id,
            command_kind='bulk.apply', required_roles=['staff'], key=m.uid(), payload_hash='0' * 64,
            result=original))
        for action, target_id in [('bulk.apply', None), ('request.decide', request_id)]:
            db.add(m.AuditEvent(department_id=department_id, actor_id=actor_id, action=action,
                target_id=target_id, reason=note, correlation_id=batch_id,
                detail={'receipt_id': batch_id, 'batch_id': batch_id}))
    return batch_id, original, inverse


@pytest.mark.parametrize('legacy', [False, True])
def test_bulk_withdrawal_reason_stays_private_in_audit_and_request_history(h, legacy):
    from .test_published_changes import issued

    pub, shifts = issued(h)
    request = h.command('staff', 'request.create', {'kind': 'absence_report', 'publication_id': pub,
        'assignment_id': shifts[0]['participants'][0]['id'], 'reason': 'Synthetic absence report'})['record']
    request_id = request['id']
    note = 'Synthetic withdrawal wording'
    if legacy:
        batch_id, original, inverse = _save_old_bulk_withdrawal(h, request, note, manifest=True)
    else:
        change = {'item_kind': 'request.decide', 'reason': note, 'items': [{'target_id': request_id,
            'expected_revision': request['revision'], 'payload': {'decision': 'withdraw'}}]}
        reply = h.command('staff', 'bulk.apply', change)
        batch_id = reply['receipt_id']
        assert note not in json.dumps(reply)
        assert reply['items'][0]['record']['decision_reason'] == 'Absence withdrawn'

    assert events(h, 'people=false&q=' + quote_plus(note)) == []
    filtered = quote_plus(json.dumps({'conditions': {'conditions': [
        {'field': 'reason', 'op': 'contains', 'value': note}]}}))
    assert events(h, 'people=false&filter=' + filtered) == []
    for mode in ('', '&fold=true'):
        reason_by_action = {event['action']: event['reason'] for event in events(h, 'people=false' + mode)
                            if event['detail'].get('receipt_id') == batch_id}
        assert reason_by_action == {'bulk.apply': 'Requests withdrawn',
                                    'request.decide': 'Absence withdrawn' if legacy else ''}
    assert note not in export(h).text
    assert 'Requests withdrawn' in export(h).text
    for role, expected in [('staff', note if legacy else 'Absence withdrawn'), ('approver', 'Absence withdrawn')]:
        panel = h.get(role, '/api/requests/all?id=' + request_id)
        assert [entry['reason'] for entry in panel['history'] if entry['action'] == 'request.decide'] == [expected]
    with transaction(h.app.state.engine) as db:
        stored = {event.action: event.reason for event in db.scalars(select(m.AuditEvent).where(
            m.AuditEvent.detail['receipt_id'].as_string() == batch_id))}
        expected = {'bulk.apply': note, 'request.decide': note} if legacy else {
            'bulk.apply': 'Requests withdrawn', 'request.decide': 'Absence withdrawn'}
        assert stored == expected

    def history(**where):
        response = h.client('auditor').post('/api/bulk/rows', json={
            'selection': {'collection': 'history', 'where': where},
            'columns': ['action', 'reason'], 'group': 'reason'})
        assert response.status_code == 200, response.text
        assert note not in response.text
        return response.json()

    assert {'Requests withdrawn'} <= {row['reason'] for row in history()['rows']}
    assert history(filters={'reason': [note]})['count'] == 0
    assert history(q=note)['count'] == 0
    assert history(q=note, search_options={'scope': 'self'})['count'] == 0
    if legacy:
        assert history(filters={'reason': ['Absence withdrawn']})['count'] == 1
        assert history(q='Requests withdrawn', search_options={'scope': 'self'})['count'] == 1
        restored = h.command('staff', 'bulk.apply', inverse)
        assert restored['items'][0]['record']['status'] == 'submitted'
        assert note not in json.dumps(restored['undo'])
        with transaction(h.app.state.engine) as db:
            assert db.get(m.CommandReceipt, batch_id).result == original
            action_reasons = dict(db.execute(select(m.AuditEvent.action, m.AuditEvent.reason).where(
                m.AuditEvent.detail['receipt_id'].as_string() == restored['receipt_id'])).all())
            assert action_reasons == {'bulk.apply': 'Undo: Requests withdrawn', 'request.undo': 'Undo: Requests withdrawn'}
        shown = [event for event in events(h, 'people=false') if event['detail'].get('receipt_id') == restored['receipt_id']]
        assert {event['action']: event['reason'] for event in shown} == action_reasons
        assert events(h, 'people=false&q=' + quote_plus(note)) == []
        assert history(q=note)['count'] == 0
        assert note not in export(h).text


def test_fresh_undo_of_old_bulk_withdrawal_without_child_manifest(h):
    from .test_published_changes import issued

    pub, shifts = issued(h)
    author = h.seed['identities']['staff']
    request = h.command('staff', 'request.create', {'kind': 'absence_report', 'publication_id': pub,
        'assignment_id': shifts[0]['participants'][0]['id'], 'reason': 'Synthetic absence report'})['record']
    batch, original, inverse = _save_old_bulk_withdrawal(h, request, 'Synthetic withdrawal wording', manifest=False)
    restored = h.command('staff', 'bulk.apply', inverse)
    assert restored['items'][0]['record']['status'] == 'submitted'
    assert 'Synthetic withdrawal wording' not in json.dumps(restored['undo'])
    with transaction(h.app.state.engine) as db:
        assert db.get(m.CommandReceipt, batch).result == original
        persisted = {event.action: (event.actor_id, event.reason) for event in db.scalars(select(m.AuditEvent).where(
            m.AuditEvent.detail['receipt_id'].as_string() == restored['receipt_id']))}
    expected = {action: (author, 'Undo: Requests withdrawn') for action in ('bulk.apply', 'request.undo')}
    assert persisted == expected
    shown = {event['action']: (event['actor_id'], event['reason']) for event in events(h, 'people=false')
             if event['detail'].get('receipt_id') == restored['receipt_id']}
    assert shown == expected


def test_filters_by_action_group_person_text_and_dates(h):
    w = h.shift(h.workspace('Filter check'))['workspace']
    h.command('coordinator', 'workspace.submit', {'reason': '=Ready for the lead'}, w['id'], w['revision'])
    everything = events(h, 'offset=0')
    assert {'workspace.create', 'workspace.submit'} <= {e['action'] for e in everything}
    coordinator = h.seed['identities']['coordinator']
    assert any(p['id'] == coordinator for p in h.get('auditor', '/api/audit')['people'])
    only = events(h, 'action=workspace&action=availability_pattern')
    assert only and all(e['action'].startswith(('workspace.', 'availability_pattern.')) for e in only)
    assert all(e['actor_id'] == coordinator for e in events(h, f'actor_id={coordinator}'))
    assert [e['action'] for e in events(h, 'q=ready+for+THE')] == ['workspace.submit']
    assert events(h, 'q=100%25') == []  # wildcards are literal
    assert events(h, 'self_approved=true') == []
    today = clock_now().astimezone(ZoneInfo(h.get('auditor', '/api/me')['organisation']['timezone'])).date()
    assert len(events(h, f'from={today}&to={today}')) == len(everything)
    assert events(h, f'to={today - timedelta(days=1)}') == []
    assert events(h, f'from={today + timedelta(days=1)}') == []
    # Newest first, with a stable tie-break.
    stamps = [e['created_at'] for e in everything]
    assert stamps == sorted(stamps, reverse=True)


def test_upgrade_grant_uses_its_source_in_raw_folded_filtered_and_exported_history(h):
    holder_id = h.seed['identities']['coordinator']
    upgrade_reference = 'synthetic-upgrade-grant'
    manual_reference = 'synthetic-manual-grant'
    with transaction(h.app.state.engine, write=True) as db:
        holder_name = db.get(m.Identity, holder_id).display_name
        fields = dict(department_id=h.seed['department_id'], actor_id=holder_id, action='role.grant',
                      target_id=str(uuid4()), created_at=datetime(2026, 10, 4, 9, tzinfo=timezone.utc),
                      reason='Grant the installation role')
        db.add_all([
            m.AuditEvent(**fields, correlation_id=upgrade_reference, detail={'source': 'migration'}),
            m.AuditEvent(**fields, correlation_id=manual_reference, detail={}),
        ])

    expected = {upgrade_reference: 'The upgrade', manual_reference: holder_name}
    for query in ('action=role', 'action=role&fold=true'):
        rows = events(h, query)
        assert {row['correlation_id']: row['actor_display_name'] for row in rows} == expected
        assert all(row.get('count', 1) == 1 for row in rows)
    filters = {
        'q=The+upgrade': upgrade_reference,
        'q=The+upgrade&filter=' + quote_plus(json.dumps({'search_options': {'scope': 'self'}})): upgrade_reference,
        'actor_id=' + holder_id: manual_reference,
        'q=' + quote_plus(holder_name): manual_reference,
    }
    for filter_query, reference in filters.items():
        query = 'action=role&' + filter_query
        assert [row['correlation_id'] for row in events(h, query)] == [reference]
        assert [(row['reference'], row['person'])
                for row in csv.DictReader(io.StringIO(export(h, query).text))] == [(reference, expected[reference])]
    assert {row['reference']: row['person']
            for row in csv.DictReader(io.StringIO(export(h, 'action=role').text))} == expected
    with transaction(h.app.state.engine) as db:
        stored = db.scalars(select(m.AuditEvent).where(m.AuditEvent.correlation_id == upgrade_reference)).one()
        assert stored.actor_id == holder_id and stored.detail == {'source': 'migration'}


def test_target_filter_includes_rule_proposal_and_decline(h):
    policy = h.command('coordinator', 'rule.propose', {'catalogue_id': 'duties_per_week',
        'lines': [{'id': str(uuid4()), 'numbers': {'max': {'value': 5}}}], 'reason': 'Weekly duty limit'})['record']
    h.command('approver', 'policy.decline', {'reason': 'Keep the current rules'}, policy['id'], policy['revision'])

    rows = events(h, f"target_id={policy['id']}")
    assert {(row['action'], row['target_id'], row['actor_id']) for row in rows} == {
        ('rule.propose', policy['id'], h.seed['identities']['coordinator']),
        ('policy.decline', policy['id'], h.seed['identities']['approver']),
    }


def test_invalid_filters_are_refused(h):
    for query in ('from=2026-10-05&to=2026-10-01', 'from=1999-12-31', 'to=not-a-date', 'action=Workspace', 'action=a.b',
                  'self_approved=maybe', 'q=' + 'x' * 201, 'actor_id=' + 'x' * 37, 'offset=-1'):
        assert h.client('auditor').get('/api/audit?' + query).status_code == 422, query
        assert query == 'offset=-1' or h.client('auditor').get('/api/audit.csv?' + query).status_code == 422, query


def test_only_auditors_and_developers_read_or_export(h):
    for role in ('staff', 'coordinator', 'approver', 'admin'):
        export(h, role=role, status=403)
        h.get(role, '/api/audit', status=403)
    export(h, role='operator')


@pytest.mark.parametrize('role,auth_visible', [
    ('operator', False), ('auditor', True), ('admin_operator', True), ('operator_auditor', True),
])
def test_staff_authentication_is_scoped_before_audit_filters_and_paging(h, monkeypatch, role, auth_visible):
    if role in ('admin_operator', 'operator_auditor'):
        identity(h, role, role.split('_'))
    ids = h.seed['identities']
    target = str(uuid4())
    stamp = datetime(2026, 10, 3, 7, tzinfo=timezone.utc)
    actions = ('auth.config.update', 'account.first_sign_in', 'auth.sign_in', 'auth.sign_in',
               'auth.sign_out', 'auth.session_revoke', 'account.invite')
    other_actions = {'auth.config.update', 'account.invite'}
    rows = []
    with transaction(h.app.state.engine, write=True) as db:
        for action in actions:
            authentication = action not in other_actions
            ident = str(uuid4())
            rows.append((ident, action))
            db.add(m.AuditEvent(id=ident, department_id=h.seed['department_id'], created_at=stamp,
                actor_id=ids['staff' if authentication else 'coordinator'], action=action, target_id=target,
                reason='Synthetic session activity' if authentication else 'Synthetic access change',
                detail={'device_label': 'Synthetic device', 'network_label': 'Synthetic network'} if authentication else {},
                correlation_id=ident))
            db.flush()

    visible = [(ident, action) for ident, action in reversed(rows) if auth_visible or action in other_actions]
    query = f'target_id={target}'
    page = h.get(role, '/api/audit?' + query)
    assert [(row['id'], row['action']) for row in page['events']] == visible
    people = {actor['id'] for actor in page['people']}
    assert ids['coordinator'] in people
    assert (ids['staff'] in people) == auth_visible
    assert any(row['detail'].get('device_label') == 'Synthetic device' for row in page['events']) == auth_visible

    auth_ids = [ident for ident, action in rows if action not in other_actions]
    expected_auth_ids = set(auth_ids) if auth_visible else set()
    conditions = quote_plus(json.dumps({'conditions': {'conditions': [{'field': 'id', 'values': auth_ids}]}}))
    for matching_auth in (query + f"&actor_id={ids['staff']}", query + '&q=Synthetic+session+activity',
                          query + '&filter=' + conditions):
        assert {row['id'] for row in events(h, matching_auth, role)} == expected_auth_ids
        matching_csv = list(csv.reader(io.StringIO(export(h, matching_auth, role).text)))
        assert {row[6] for row in matching_csv[1:]} == expected_auth_ids
    assert bulk_ids(h, role, 'history', include=[ident for ident, _ in rows]) == {ident for ident, _ in visible}

    first = h.get(role, '/api/audit?limit=1&' + query)
    assert first['next_cursor']['before_id'] == visible[0][0]
    cursor = first['next_cursor']
    after = query + f"&before_at={quote_plus(cursor['before_at'])}&before_id={cursor['before_id']}"
    assert [row['id'] for row in events(h, after, role)] == [ident for ident, _ in visible[1:]]
    assert [row['id'] for row in events(h, query + '&offset=1', role)] == [ident for ident, _ in visible[1:]]
    if not auth_visible:
        before = query + '&before_at=' + quote_plus(stamp.isoformat()) + '&before_id='
        assert events(h, before + auth_ids[0], role) == events(h, before + str(uuid4()), role) == []

    folded = h.get(role, '/api/audit?fold=true&' + query)
    assert folded['changes'] == len(visible) and not folded['has_more']
    assert [row['action'] for row in folded['events']] == list(dict.fromkeys(action for _, action in visible))
    for run in folded['events']:
        expanded = events(h, query + '&run_id=' + run['run_id'], role)
        assert [row['id'] for row in expanded] == [ident for ident, action in visible if action == run['action']]
    exported = list(csv.reader(io.StringIO(export(h, query, role).text)))
    assert [(row[6], row[2]) for row in exported[1:]] == visible
    monkeypatch.setattr(main, 'AUDIT_EXPORT_MAX', len(other_actions))
    assert ('x-export-truncated' in export(h, query, role).headers) == auth_visible


def test_csv_columns_escaping_filename_and_truncation(h, monkeypatch):
    w = h.shift(h.workspace('CSV check'))['workspace']
    h.command('coordinator', 'workspace.submit', {'reason': '=HYPERLINK("x")'}, w['id'], w['revision'])
    response = export(h, 'from=2026-01-01&to=2099-12-31&action=workspace')
    assert response.headers['content-type'].startswith('text/csv')
    disposition = response.headers['content-disposition']
    assert 'decision-history-' in disposition and '2026-01-01-to-2099-12-31.csv' in disposition
    rows = list(csv.reader(io.StringIO(response.text)))
    assert rows[0] == ['time', 'person', 'action', 'what_changed', 'reason', 'self_approved', 'reference']
    submit = next(r for r in rows[1:] if r[2] == 'workspace.submit')
    api = next(e for e in events(h, 'action=workspace') if e['action'] == 'workspace.submit')
    # SW3-D-22: what_changed is the sentence the screen shows, not an internal id.
    assert submit[4] == '\'=HYPERLINK("x")' and submit[3] == api['summary'] == 'submitted a rota' and submit[5] == 'no' and submit[6]
    zone = ZoneInfo(h.get('auditor', '/api/me')['organisation']['timezone'])
    local = datetime.fromisoformat(api['created_at'].replace('Z', '+00:00'))
    local = (local if local.tzinfo else local.replace(tzinfo=timezone.utc)).astimezone(zone)
    assert submit[0] == local.strftime('%Y-%m-%d %H:%M:%S') and submit[1] == api['actor_display_name']
    assert all(r[2].startswith('workspace.') for r in rows[1:])
    monkeypatch.setattr(main, 'AUDIT_EXPORT_MAX', 1)
    truncated = export(h, 'action=workspace')
    assert truncated.headers['x-export-truncated'] == '1'
    rows = list(csv.reader(io.StringIO(truncated.text)))
    assert rows[0][0].startswith('Note: only the newest 1') and rows[1][0] == 'time' and len(rows) == 3


def test_summary_reads_a_short_page_without_the_people_list(h):
    w = h.workspace('Limit check')
    for _ in range(3):
        w = h.shift(w)['workspace']
    page = h.get('auditor', '/api/audit?limit=2&people=false')
    assert len(page['events']) == 2 and page['limit'] == 2 and page['people'] == []
    assert page['events'] == h.get('auditor', '/api/audit')['events'][:2]
    assert h.get('auditor', '/api/audit')['people']
    h.get('auditor', '/api/audit?limit=0', status=422)
    h.get('auditor', '/api/audit?limit=101', status=422)


def test_a_configuration_change_names_its_list_and_a_create_names_its_record(h):
    made = h.configure('location_types', {'name': 'Procedure room', 'description': '', 'starts_on': '2026-10-03', 'active': True})['record']
    h.configure('location_types', {'name': 'Procedure room B', 'description': '', 'starts_on': '2026-10-03', 'active': True}, made['id'], made['revision'])
    changed, created = events(h, 'action=catalogue')[:2]
    assert (created['action'], created['target_id'], created['detail']['catalogue']) == ('catalogue.create', made['id'], 'location_types')
    assert (changed['action'], changed['target_id'], changed['detail']['catalogue']) == ('catalogue.update', made['id'], 'location_types')


@pytest.mark.parametrize('withdrawer', ['staff', 'coordinator'])
def test_on_behalf_legacy_withdrawal_wording_belongs_to_author(h, withdrawer):
    from .test_leave_types import request_leave

    request = request_leave(h, role='coordinator', person_id=h.seed['people'][0])['record']
    note = 'Synthetic on-behalf withdrawal wording'
    author = h.seed['identities'][withdrawer]
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.RequestRecord, request['id'])
        row.status, row.decision_reason, row.decided_at = 'withdrawn', note, m.now()
        row.details = {'withdrawn_by': author}
        row.revision += 1
    for role in ('staff', 'coordinator'):
        expected = note if role == withdrawer else None
        listed = h.get(role, '/api/requests?status=withdrawn')['requests']
        assert next(row for row in listed if row['id'] == request['id'])['decision_reason'] == expected
        panel = h.get(role, '/api/requests/all?id=' + request['id'])
        assert panel['item']['decision_reason'] == expected
        response = h.client(role).post('/api/bulk/rows', json={
            'selection': {'collection': 'requests', 'where': {'filters': {'id': [request['id']]}}},
            'columns': ['decision_reason']})
        assert response.status_code == 200, response.text
        assert response.json()['rows'][0]['decision_reason'] == expected


@pytest.mark.parametrize('pick', [0, 1, 'together', 'together-staged', 'ready-only'])
def test_bulk_withdrawal_separates_current_and_deferred_decision_reasons(h, pick):
    from .governance_support import identity
    from .test_bulk import preview
    from .test_leave_types import request_leave

    role = 'staff_approver'
    identity(h, role, ['staff', 'approver'], person=h.seed['people'][0])
    identity(h, 'other_staff', ['staff'], person=h.seed['people'][1])
    own = request_leave(h, role=role)['record']
    other = request_leave(h, role='other_staff', person_id=h.seed['people'][1])['record']
    reason = 'Synthetic independent rejection reason'
    outcomes = [
        (own, 'withdraw', 'withdrawn', 'Request withdrawn', 'Requests withdrawn'),
        (other, 'reject', 'rejected', reason, reason),
    ]
    change = {'item_kind': 'request.decide', 'reason': reason, 'items': [
        {'target_id': row['id'], 'expected_revision': row['revision'], 'payload': {'decision': decision}}
        for row, decision, *_ in outcomes]}
    if pick == 'ready-only':
        rejected = change['items'][1]
        rejected['expected_revision'] += 1
        rejected['payload']['reason'] = reason
        key = m.uid()
        applied = h.command(role, 'bulk.apply', {**change, 'apply_ready_only': True}, key=key)
        assert [row['result'] for row in applied['items']] == ['changed', 'staged']
        stage = applied['staged']
        fixed = 'Bulk changes including withdrawals'
        assert stage['payload']['reason'] == fixed
        assert stage['payload']['items'][0]['payload']['reason'] == fixed
        assert reason not in json.dumps(applied)
        assert reason not in json.dumps(h.committed(role, key))
        with transaction(h.app.state.engine) as db:
            assert db.get(m.RequestRecord, own['id']).status == 'withdrawn'
            assert db.get(m.RequestRecord, other['id']).status == 'submitted'
            assert reason not in json.dumps(db.get(m.BulkStaged, stage['id']).payload)
            audit_reasons = dict(db.execute(select(m.AuditEvent.action, m.AuditEvent.reason).where(
                m.AuditEvent.detail['receipt_id'].as_string() == applied['receipt_id'])).all())
            assert audit_reasons == {'bulk.apply': fixed, 'request.decide': 'Request withdrawn'}
        return
    if pick in {'together', 'together-staged'}:
        fixed = 'Bulk changes including withdrawals'
        assert preview(h, role, change)['items'][1]['after']['decision_reason'] == fixed
        if pick == 'together-staged':
            staged = h.command(role, 'bulk.apply', {**change, 'only': []})['staged']
            with transaction(h.app.state.engine) as db:
                saved = db.get(m.BulkStaged, staged['id']).payload
                assert saved['reason'] == fixed and reason not in json.dumps(saved)
            assert staged['payload']['reason'] == fixed and reason not in json.dumps(staged)
            change = {**staged['payload'], 'staged_id': staged['id']}
        key = m.uid()
        applied = h.command(role, 'bulk.apply', change, key=key)
        assert reason not in json.dumps(applied)
        assert reason not in json.dumps(h.committed(role, key))
        with transaction(h.app.state.engine) as db:
            for request, _, status, record_reason, _ in outcomes:
                stored = db.get(m.RequestRecord, request['id'])
                assert (stored.status, stored.decision_reason) == (
                    status, record_reason if status == 'withdrawn' else fixed)
            audit_reasons = {event.target_id: event.reason for event in db.scalars(select(m.AuditEvent).where(
                m.AuditEvent.detail['receipt_id'].as_string() == applied['receipt_id']))}
            assert audit_reasons == {None: fixed, own['id']: 'Request withdrawn', other['id']: fixed}
            assert reason not in json.dumps(db.get(m.CommandReceipt, applied['receipt_id']).result)
        restored = h.command(role, 'bulk.apply', applied['undo']['payload'])
        assert [item['record']['status'] for item in restored['items']] == ['submitted', 'submitted']
        assert reason not in json.dumps(restored)
        assert events(h, 'people=false&q=' + quote_plus(reason)) == []
        assert fixed in export(h).text and reason not in export(h).text
        return
    current, deferred = outcomes[pick], outcomes[1 - pick]
    selected = {**change, 'only': [pick]}
    assert preview(h, role, selected)['items'][0]['after']['decision_reason'] == current[3]
    applied = h.command(role, 'bulk.apply', selected)
    stage = applied['staged']
    assert stage['payload']['reason'] == deferred[4]
    with transaction(h.app.state.engine) as db:
        pending = db.get(m.RequestRecord, deferred[0]['id'])
        assert pending.status == 'submitted' and pending.decision_reason is None
        stage_evidence = db.get(m.BulkStaged, stage['id']).payload
        assert stage_evidence['reason'] == deferred[4]
    later = h.command(role, 'bulk.apply', {**stage['payload'], 'staged_id': stage['id']})
    with transaction(h.app.state.engine) as db:
        for reply, (request, _, status, record_reason, batch_reason) in zip((applied, later), (current, deferred), strict=True):
            stored = db.get(m.RequestRecord, request['id'])
            assert (stored.status, stored.decision_reason) == (status, record_reason)
            event_reasons = dict(db.execute(select(m.AuditEvent.action, m.AuditEvent.reason).where(
                m.AuditEvent.detail['receipt_id'].as_string() == reply['receipt_id'])).all())
            assert event_reasons == {'bulk.apply': batch_reason, 'request.decide': record_reason}


@pytest.mark.parametrize('partition', [{'only': []}, {'resolutions': {'0': 'skip'}}], ids=['unselected', 'skipped'])
def test_bulk_withdrawal_only_staging_hides_its_shared_reason(h, partition):
    from .test_leave_types import request_leave

    request = request_leave(h)['record']
    private = 'Synthetic deferred withdrawal wording'
    key = m.uid()
    value = {'item_kind': 'request.decide', 'reason': private, 'items': [
        {'target_id': request['id'], 'expected_revision': request['revision'], 'payload': {'decision': 'withdraw'}}],
        **partition}
    result = h.command('staff', 'bulk.apply', value, key=key)
    assert result['staged']['payload']['reason'] == 'Requests withdrawn'
    assert private not in json.dumps(result)
    assert private not in json.dumps(h.committed('staff', key))
    with transaction(h.app.state.engine) as db:
        stored = db.get(m.RequestRecord, request['id'])
        assert stored.status == 'submitted' and stored.decision_reason is None
        audit, = db.scalars(select(m.AuditEvent).where(
            m.AuditEvent.detail['receipt_id'].as_string() == result['receipt_id'])).all()
        assert (audit.action, audit.reason) == ('bulk.apply', 'No bulk changes applied')
        stage = db.get(m.BulkStaged, result['staged']['id'])
        assert private not in json.dumps(stage.payload)
    assert events(h, 'people=false&q=' + quote_plus(private)) == []
    assert events(h, 'people=false&q=No+bulk+changes+applied')
    assert private not in export(h).text


@pytest.mark.parametrize('role,visible', [('operator', False), ('auditor', True)])
def test_home_recent_changes_follow_the_audit_sign_in_scope(h, role, visible):
    ident = str(uuid4())
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.AuditEvent(id=ident, department_id=h.seed['department_id'], created_at=clock_now(),
            actor_id=h.seed['identities']['staff'], action='account.first_sign_in', target_id=str(uuid4()),
            reason='Synthetic first sign-in', detail={}, correlation_id=ident))
    recent = h.get(role, '/api/home')['recent_changes']
    assert any(row['id'] == ident for row in recent) is visible


def test_home_rebuilds_the_operator_projection_on_the_first_read_after_upgrade(h, monkeypatch):
    now = freeze_clock(monkeypatch)
    h.workspace()  # Department projections need a workspace for storage.
    h.client('operator')
    own, other = str(uuid4()), str(uuid4())
    with transaction(h.app.state.engine, write=True) as db:
        for ident, role in ((own, 'operator'), (other, 'staff')):
            db.add(m.AuditEvent(id=ident, department_id=h.seed['department_id'], created_at=now,
                actor_id=h.seed['identities'][role], action='account.first_sign_in', target_id=str(uuid4()),
                reason='Synthetic first sign-in', detail={}, correlation_id=ident))

    with monkeypatch.context() as before_upgrade:
        before_upgrade.setattr(home, '_HOME_PROJECTION_VERSION', 5)
        before_upgrade.setattr(home.audit_log, 'authentication_read_scope', lambda actor: true())
        h.get('operator', '/api/home')
    with transaction(h.app.state.engine) as db:
        stored = db.scalars(select(m.WorkspaceReadProjection).where(m.WorkspaceReadProjection.kind == 'home')).one()
        assert {own, other} <= {row['id'] for row in stored.value['recent_changes']}

    recent = {row['id'] for row in h.get('operator', '/api/home')['recent_changes']}
    assert own in recent
    assert other not in recent


@pytest.mark.parametrize('role', ['operator', 'auditor'])
def test_operator_reads_its_own_sign_ins_but_no_one_elses(h, role):
    ids = h.seed['identities']
    target = str(uuid4())
    stamp = datetime(2026, 10, 4, 7, tzinfo=timezone.utc)
    # (actor, session owner or None, action, owned by the operator)
    rows = [(ids['operator'], ids['operator'], 'auth.sign_in', True),
            (ids['operator'], None, 'account.first_sign_in', True),
            (ids['admin'], ids['operator'], 'auth.session_revoke', True),
            (ids['staff'], ids['staff'], 'auth.sign_in', False),
            (ids['staff'], None, 'account.first_sign_in', False),
            (ids['operator'], ids['staff'], 'auth.session_revoke', False)]
    made = []
    with transaction(h.app.state.engine, write=True) as db:
        for actor, owner, action, own in rows:
            ident = str(uuid4())
            made.append((ident, own))
            db.add(m.AuditEvent(id=ident, department_id=h.seed['department_id'], created_at=stamp, actor_id=actor,
                action=action, target_id=target, reason='Synthetic sign-in activity',
                detail={'identity_id': owner} if owner else {}, correlation_id=ident))
            db.flush()
    expected = {ident for ident, own in made if own or role == 'auditor'}
    assert {row['id'] for row in events(h, f'target_id={target}', role)} == expected
    exported = list(csv.reader(io.StringIO(export(h, f'target_id={target}', role).text)))
    assert {row[6] for row in exported[1:]} == expected
