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


def _legacy_overtime_withdrawal(h, note, *, layout=None, unrelated=None):
    from apps.api.commands import idempotency_hash_input
    from apps.api.serialization import record
    from apps.api.snapshots import snapshot_hash
    from packages.contracts import schemas as s
    from .governance_support import identity
    from .test_overtime_volunteer import decide, offer, offer_rule

    author = identity(h, 'withdrawer', ['coordinator', 'auditor'])
    offer_rule(h)
    initial = decide(h, offer(h)['record'])['record']
    template = decide(h, initial, 'withdraw', 'staff')['record']
    request_id, fact_id = m.uid(), m.uid()
    department = h.seed['department_id']
    with transaction(h.app.state.engine, write=True) as db:
        source = db.get(m.RequestRecord, template['id'])
        base = db.scalar(select(m.SchedulingFact).where(m.SchedulingFact.request_id == source.id))
        request = m.RequestRecord(id=request_id, department_id=department, person_id=source.person_id,
            kind=source.kind, start=source.start, end=source.end, status='withdrawn', private_reason='',
            counts_as_unavailable=source.counts_as_unavailable,
            created_by=author, decided_by=source.decided_by, decided_at=source.decided_at, decision_reason=note,
            details={'withdrawn_by': author}, overtime={**source.overtime, 'withdrawn_facts': [fact_id]})
        db.add(request)
        db.flush()
        fact = m.SchedulingFact(id=fact_id, department_id=department, request_id=request_id,
            kind=base.kind, person_id=base.person_id, status='retired', starts_on=base.starts_on, ends_on=base.ends_on,
            proposed_by=author, approved_by=base.approved_by, approved_at=base.approved_at, reason=base.reason,
            data=base.data)
        db.add(fact)
        db.flush()
        history = m.DefinitionHistory(department_id=department, kind='scheduling_fact', object_id=fact_id,
            object_revision=fact.revision, snapshot=record(fact), actor_id=author, reason=note)
        db.add(history)
        withdrawn = record(request, exclude=('private_reason',))

        def receipt(kind, result, who, reason, target, *, ident=None, payload_hash='0' * 64):
            entry = m.CommandReceipt(id=ident or m.uid(), department_id=department, actor_id=who, command_kind=kind,
                key=m.uid(), payload_hash=payload_hash, required_roles=['coordinator'], result=result)
            db.add(entry)
            event = m.AuditEvent(id=m.uid(), department_id=department, actor_id=who, action=kind, target_id=target,
                reason=reason, detail={'receipt_id': entry.id}, correlation_id=m.uid())
            db.add(event)
            return entry, event

        single, single_event = receipt('request.decide', {'record': withdrawn}, author, note, request_id)
        _, approval_event = receipt('request.decide', {'record': {**withdrawn, 'status': 'approved',
            'decision_reason': initial['decision_reason']}}, source.decided_by, initial['decision_reason'], request_id)
        context = {'kind': 'request.decide', 'payload': {'decision': 'withdraw'}}
        item = {'target_id': request_id, 'record': withdrawn, 'after': {'status': 'withdrawn', 'decision_reason': note},
                'results': [{'record': withdrawn, 'authorization_command': context}]}
        bulk_id = m.uid()
        payload = {'items': [{'item_kind': 'request.undo', 'target_id': request_id,
                    'expected_revision': request.revision, 'payload': {'reason': note}}],
                   'undo_of': bulk_id, 'resolutions': {}, 'reason': 'Undo: ' + note}
        result = {'items': [item], 'item_kinds': ['request.decide'], 'authorization_commands': [context],
                  'undo': {'kind': 'bulk.apply', 'payload': payload}}
        if layout:
            item = {**item, 'index': 1, 'results': [{'record': withdrawn}],
                    'before': {'status': 'approved', 'decision_reason': 'Synthetic independent overtime review'}}
            configured = {**withdrawn, 'id': m.uid(), 'decision_reason': unrelated}
            unbound = {'index': 0, 'target_id': configured['id'], 'record': configured,
                       'after': {'status': 'withdrawn', 'decision_reason': unrelated}, 'results': [{'record': configured}]}
            result.update(items=[unbound] if layout == 'divergent' else [], rows=[unbound, item])
            result.pop('authorization_commands')
        payload_hash = snapshot_hash(idempotency_hash_input(s.Command(kind='bulk.apply', payload=payload)))
        bulk, bulk_event = receipt('bulk.apply', result, author, note, None, ident=bulk_id, payload_hash=payload_hash)
        bulk_child = m.AuditEvent(id=m.uid(), department_id=department, actor_id=author, action='request.decide',
            target_id=request_id, reason=note, detail={'receipt_id': bulk.id, 'batch_id': bulk.id}, correlation_id=m.uid())
        db.add(bulk_child)
        db.flush()
        evidence = [(type(row), row.id, record(row)) for row in
                    (single, single_event, approval_event, bulk, bulk_event, bulk_child, history)]
        return request.person_id, request.id, fact.id, author, [single.key, bulk.key], evidence


def test_home_rebuilds_a_legacy_recent_changes_projection_without_reasons(h, monkeypatch):
    from apps.api.services import home
    from .governance_support import second_department

    note = 'Synthetic confidential archived dashboard wording'
    person, request, _, _, _, evidence = _legacy_overtime_withdrawal(h, note)
    other = second_department(h)
    h.workspace('Synthetic Home projection anchor')
    audit = [ident for model, ident, snapshot in evidence if model is m.AuditEvent
             and snapshot['action'] == 'request.decide' and snapshot['reason'] == note]
    build = home._home_uncached

    def old_projection(*args, **kwargs):
        value = build(*args, **kwargs)
        for item in value['recent_changes']:
            if item['id'] in audit:
                item['reason'] = note
        return value

    roles = ('auditor', 'withdrawer')
    # Versions 12 and 13 could store Home with recent_changes[*].reason, and 14 and 15 store counts from before
    # department membership scoping; check the newest first so a missed bump fails on the stale read itself.
    for legacy_version in (15, 14, 13, 12, 5):
        with monkeypatch.context() as old:
            old.setattr(home, '_HOME_PROJECTION_VERSION', legacy_version)
            old.setattr(home, '_home_uncached', old_projection)
            for role in roles:
                assert note in json.dumps(h.get(role, '/api/home'))
        for role in roles:
            recent = h.get(role, '/api/home')['recent_changes']
            assert set(audit) <= {item['id'] for item in recent}
            assert all('reason' not in item for item in recent)
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.AuditEvent(department_id=other, actor_id=h.seed['identities']['separate-admin'],
            action='person.anonymise', target_id=person, reason='Synthetic completed erasure', detail={}, correlation_id=m.uid()))
    for role in roles:
        recent = h.get(role, '/api/home')['recent_changes']
        assert set(audit) <= {item['id'] for item in recent}
        assert note not in json.dumps(recent)
    displayed = h.get('withdrawer', '/api/requests/all?id=' + request)
    assert 'Synthetic independent overtime review' in {event['reason'] for event in displayed['history']}
    with transaction(h.app.state.engine) as db:
        assert all(db.get(m.AuditEvent, ident).reason == note for ident in audit)


@pytest.mark.parametrize('layout', ['rows_only', 'divergent'])
def test_legacy_row_alias_projects_only_a_receipt_bound_withdrawal(h, layout):
    from apps.api.serialization import record
    from .governance_support import second_department

    note = 'Synthetic withdrawn child reason from the prior version'
    unrelated = 'Synthetic configured decision field'
    person, target, _, author, (_, key), evidence = _legacy_overtime_withdrawal(h, note, layout=layout, unrelated=unrelated)
    other = second_department(h)
    bulk_id, stored = next((ident, snapshot) for model, ident, snapshot in evidence
                           if model is m.CommandReceipt and snapshot['command_kind'] == 'bulk.apply')
    payload = stored['result']['undo']['payload']
    unbound = stored['result']['rows'][0]

    assert h.committed('withdrawer', key)['rows'][1]['after']['decision_reason'] == note
    assert note not in export(h, 'people=false&actor_id=' + author, 'auditor').text
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.AuditEvent(department_id=other, actor_id=h.seed['identities']['separate-admin'],
            action='person.anonymise', target_id=person, reason='Synthetic completed erasure', detail={}, correlation_id=m.uid()))
    lookup = h.committed('withdrawer', key)
    for reply in (lookup, h.command('withdrawer', 'bulk.apply', payload, key=key)):
        row = next(item for item in reply['rows'] if item['target_id'] == target)
        assert row['record']['decision_reason'] == row['after']['decision_reason'] == 'Request withdrawn'
        assert row['results'][0]['record']['decision_reason'] == 'Request withdrawn'
        assert row['before']['decision_reason'] == 'Synthetic independent overtime review'
        assert reply['rows'][0] == unbound
        if layout == 'divergent':
            assert reply['items'] == [unbound]
        assert note not in json.dumps(reply)
    for role in ('auditor', 'withdrawer'):
        filters = 'people=false&action=request&action=bulk&actor_id=' + author
        assert events(h, filters + '&q=' + quote_plus(note), role) == []
        assert note not in export(h, filters, role).text
        reasons = {row['action']: row['reason'] for row in events(h, filters, role)}
        assert reasons == {'request.decide': 'Request withdrawn', 'bulk.apply': 'Requests withdrawn'}
    with transaction(h.app.state.engine) as db:
        assert record(db.get(m.CommandReceipt, bulk_id)) == stored


def test_legacy_withdrawal_wording_is_private_and_anonymisation_preserves_evidence(h):
    from apps.api.serialization import record

    note = 'Synthetic confidential withdrawal wording'
    person_id, request_id, fact_id, author, keys, evidence = _legacy_overtime_withdrawal(h, note)
    panel = '/api/requests/all?id=' + request_id
    offer_history = '/api/people/' + person_id + '/scheduling-facts'
    audit = 'people=false&action=request&action=bulk&actor_id=' + author
    search_private = audit + '&q=' + quote_plus(note)
    search_fixed = audit + '&q=Request+withdrawn'
    filter_private = audit + '&filter=' + quote_plus(json.dumps({'conditions': {'conditions': [
        {'field': 'reason', 'op': 'contains', 'value': note}]}}))

    def assert_history(role, reason):
        request = h.get(role, panel)
        assert [event['reason'] for event in request['history'] if event['action'] == 'request.decide'].count(reason) == 2
        assert any(event['reason'] == 'Synthetic independent overtime review' for event in request['history'])
        offers = h.get(role, offer_history)['history']
        assert next(offer for offer in offers if offer['id'] == fact_id)['reason'] == reason
        assert (note in json.dumps([request, offers])) == (reason == note)

    def assert_audit(role, reason):
        assert len(events(h, audit, role)) == 3
        for query in (audit, audit + '&fold=true', search_fixed if reason != note else search_private):
            page = events(h, query, role)
            assert page
            assert all(event['reason'] == ('Requests withdrawn' if reason != note and event['action'] == 'bulk.apply'
                                            else reason) for event in page)
        assert bool(events(h, search_private, role)) == (reason == note)
        assert bool(events(h, filter_private, role)) == (reason == note)
        exported = list(csv.DictReader(io.StringIO(export(h, audit, role).text)))
        assert len(exported) == 3
        assert {row['reason'] for row in exported} == ({reason} if reason == note else {reason, 'Requests withdrawn'})
        assert (note in export(h, filter_private, role).text) == (reason == note)

    assert_history('staff', 'Request withdrawn')
    assert_history('withdrawer', note)
    assert_history('approver', 'Request withdrawn')
    assert h.get('approver', '/api/requests/all?id=' + fact_id)['fact']['reason'] == 'Request withdrawn'
    assert_audit('auditor', 'Request withdrawn')
    assert_audit('withdrawer', note)
    for key in keys:
        assert note in json.dumps(h.committed('withdrawer', key))
        assert h.committed('auditor', key) is None

    person = next(row for row in h.get('admin', '/api/catalogues?include=people')['people'] if row['id'] == person_id)
    person = h.configure('people', {'display_name': person['display_name'], 'active': False},
                         person_id, person['revision'])['record']
    h.command('admin', 'person.anonymise', {'reason': 'Remove former staff details'}, person_id, person['revision'])

    h.get('staff', panel, status=401)
    for role in ('approver', 'withdrawer'):
        assert_history(role, 'Request withdrawn')
    assert h.get('withdrawer', '/api/requests/all?id=' + fact_id)['fact']['reason'] == 'Request withdrawn'
    for role in ('auditor', 'withdrawer'):
        assert_audit(role, 'Request withdrawn')
    single, bulk = [h.committed('withdrawer', key) for key in keys]
    assert single['record']['decision_reason'] == 'Request withdrawn'
    assert bulk['items'][0]['after']['decision_reason'] == 'Request withdrawn'
    assert note not in json.dumps([single, bulk])
    with transaction(h.app.state.engine) as db:
        assert db.get(m.RequestRecord, request_id).decision_reason == 'Request withdrawn'
        for model, ident, stored in evidence:
            assert record(db.get(model, ident)) == stored


def test_completed_legacy_erasure_masks_withdrawal_on_request_reads_and_filters(h):
    from apps.api.serialization import record
    from .governance_support import second_department
    from .test_leave_types import request_leave

    note = 'Synthetic reason retained after an old erasure'
    approval = 'Independent synthetic approval that Undo restores'
    person_id, request_id, _, author, keys, evidence = _legacy_overtime_withdrawal(h, note)
    leave = request_leave(h, role='withdrawer', person_id=person_id,
                         start='2026-10-09T08:00:00+03:00', end='2026-10-09T12:00:00+03:00')['record']
    approved = h.command('approver', 'request.decide', {'decision': 'approve', 'reason': approval},
                         leave['id'], leave['revision'])['record']
    withdrawn = h.command('withdrawer', 'request.decide', {'decision': 'withdraw', 'reason': 'Withdraw synthetic leave'},
                          leave['id'], approved['revision'])['record']
    other_department = second_department(h)
    role = 'withdrawer'

    def bulk_rows(filters):
        response = h.client(role).post('/api/bulk/rows', json={'selection': {'collection': 'requests',
            'where': {'filters': {'id': [request_id], **filters}}}, 'columns': ['decision_reason']})
        assert response.status_code == 200, response.text
        return response.json()['rows']

    assert bulk_rows({'decision_reason': [note]})[0]['decision_reason'] == note
    with transaction(h.app.state.engine, write=True) as db:
        person = db.get(m.Person, person_id)
        person.active, person.display_name = False, 'Former synthetic staff member'
        request = db.get(m.RequestRecord, request_id)
        old_leave = db.get(m.RequestRecord, leave['id'])
        old_leave.private_reason, old_leave.private_undo_note = '', None
        old_leave.decision_reason = approval
        old_leave.details = {**old_leave.details, 'withdrawn_approval': {
            key: value for key, value in old_leave.details['withdrawn_approval'].items() if key != 'decision_reason'}}
        db.add(m.AuditEvent(department_id=other_department, actor_id=h.seed['identities']['separate-admin'],
            action='person.anonymise', target_id=person_id, reason='Synthetic historical erasure', detail={}, correlation_id=m.uid()))
        assert request.decision_reason == note and request.details['withdrawn_by'] == author
    panel = h.get(role, '/api/requests/all?id=' + request_id)
    unified = h.get(role, '/api/requests/all?status=withdrawn')
    basic = h.get(role, '/api/requests?status=withdrawn')
    assert panel['item']['decision_reason'] == 'Request withdrawn'
    assert next(row for row in unified['items'] if row['id'] == request_id)['decision_reason'] == 'Request withdrawn'
    assert next(row for row in basic['requests'] if row['id'] == request_id)['decision_reason'] == 'Request withdrawn'
    assert note not in json.dumps([panel, unified, basic])

    assert bulk_rows({})[0]['decision_reason'] == 'Request withdrawn'
    assert bulk_rows({'decision_reason': [note]}) == []
    assert bulk_rows({'decision_reason': ['Request withdrawn']})[0]['id'] == request_id
    assert events(h, 'people=false&q=' + quote_plus(note), role) == []
    assert note not in export(h, role=role).text
    assert all(note not in json.dumps(h.committed(role, key)) for key in keys)
    assert h.get(role, '/api/requests/all?id=' + leave['id'])['item']['decision_reason'] == 'Request withdrawn'
    restored = h.command(role, 'request.undo', {'reason': 'Restore the independently approved leave'},
                         leave['id'], withdrawn['revision'])['record']
    assert restored['status'] == 'approved' and restored['decision_reason'] == approval
    with transaction(h.app.state.engine) as db:
        assert db.get(m.RequestRecord, request_id).decision_reason == note
        for model, ident, stored in evidence:
            assert record(db.get(model, ident)) == stored


def test_saved_single_absence_decision_and_undo_apply_current_display(h):
    from .test_published_changes import issued, leave_display

    pub, shifts = issued(h)
    leave_display(h, 'details')
    note, document = 'Synthetic confidential report note', 'Synthetic confidential document reference'
    report = h.command('staff', 'request.create', {'kind': 'absence_report', 'publication_id': pub,
        'assignment_id': shifts[0]['participants'][0]['id'], 'category': 'sick',
        'reason': 'Report an absence', 'note': note, 'document_reference': document})['record']
    operations = []
    for kind, payload, status in (
        ('request.decide', {'decision': 'approve', 'reason': 'Approve the reported absence'}, 'approved'),
        ('request.undo', {'reason': 'Undo the absence approval'}, 'submitted'),
    ):
        key, revision = m.uid(), report['revision']
        reply = h.command('approver', kind, payload, report['id'], revision, key=key)
        report = reply['record']
        assert report['status'] == status
        assert report['details']['note'] == note and report['details']['document_reference'] == document
        assert h.committed('approver', key) == reply
        assert h.committed('staff', key) is None and h.committed('auditor', key) is None
        operations.append((kind, payload, status, key, revision, reply['receipt_id']))

    leave_display(h, 'none')
    own_key = m.uid()
    h.command('staff', 'request.decide', {'decision': 'withdraw', 'reason': 'Withdraw the report'},
              report['id'], report['revision'], key=own_key)
    own = h.committed('staff', own_key)['record']['details']
    assert own['note'] == note and own['document_reference'] == document
    assert h.committed('approver', own_key) is None and h.committed('auditor', own_key) is None
    for kind, payload, status, key, revision, receipt_id in operations:
        recovered = h.committed('approver', key)
        replayed = h.command('approver', kind, payload, report['id'], revision, key=key)
        assert recovered == replayed
        assert recovered['receipt_id'] == receipt_id and recovered['record']['status'] == status
        assert not ({'absence_reason', 'note', 'document_reference'} & recovered['record']['details'].keys())
        assert note not in json.dumps(recovered) and document not in json.dumps(recovered)
        with transaction(h.app.state.engine) as db:
            stored = db.get(m.CommandReceipt, receipt_id).result['record']['details']
            assert stored['note'] == note and stored['document_reference'] == document

    leave_display(h, 'type')
    for kind, payload, _, key, revision, _ in operations:
        recovered = h.committed('approver', key)
        assert h.command('approver', kind, payload, report['id'], revision, key=key) == recovered
        assert recovered['record']['details']['absence_reason'] == 'sick'
        assert 'note' not in recovered['record']['details']
        assert 'document_reference' not in recovered['record']['details']

    leave_display(h, 'details')
    for _, _, _, key, _, _ in operations:
        details = h.committed('approver', key)['record']['details']
        assert details['note'] == note and details['document_reference'] == document


def test_saved_absence_rota_link_reapplies_current_report_disclosure(h):
    from apps.api.serialization import record
    from .test_published_changes import issued, leave_display

    pub, shifts = issued(h)
    leave_display(h, 'details')
    note, document = 'Synthetic confidential rota-link note', 'Synthetic confidential rota-link document'
    report = h.command('staff', 'request.create', {'kind': 'absence_report', 'publication_id': pub,
        'assignment_id': shifts[0]['participants'][0]['id'], 'category': 'sick', 'reason': 'Report absence for linking',
        'note': note, 'document_reference': document})['record']
    approved = h.command('approver', 'request.decide', {'decision': 'approve', 'reason': 'Approve the reported absence'},
                         report['id'], report['revision'])['record']
    rota = h.workspace('Synthetic linked rota')
    args = ('coordinator', 'request.link_rota', {'workspace_id': rota['id'], 'reason': 'Link the approved absence'},
            report['id'], approved['revision'])
    key = m.uid()
    linked = h.command(*args, key=key)
    assert linked['record']['workspace_id'] == rota['id']
    assert linked['record']['details']['note'] == note and linked['record']['details']['document_reference'] == document

    with transaction(h.app.state.engine) as db:
        original = record(db.get(m.CommandReceipt, linked['receipt_id']))
    leave_display(h, 'none')
    recovered = h.committed('coordinator', key)
    assert h.command(*args, key=key) == recovered
    assert recovered['receipt_id'] == linked['receipt_id']
    assert recovered['record']['workspace_id'] == rota['id'] and recovered['record']['status'] == 'approved'
    assert not ({'absence_reason', 'note', 'document_reference'} & recovered['record']['details'].keys())
    assert note not in json.dumps(recovered) and document not in json.dumps(recovered)
    own = h.get('staff', '/api/requests/all?id=' + report['id'])['item']['details']
    assert own['note'] == note and own['document_reference'] == document
    assert h.committed('staff', key) is None and h.committed('auditor', key) is None
    with transaction(h.app.state.engine) as db:
        assert db.get(m.RequestRecord, report['id']).workspace_id == rota['id']
        assert record(db.get(m.CommandReceipt, linked['receipt_id'])) == original

    leave_display(h, 'details')
    details = h.committed('coordinator', key)['record']['details']
    assert details['note'] == note and details['document_reference'] == document


def test_saved_rows_only_absence_decision_reapplies_current_report_disclosure(h):
    from copy import deepcopy
    from .test_published_changes import issued, leave_display

    publication, shifts = issued(h)
    leave_display(h, 'details')
    note, document = 'Synthetic rows-only report note', 'Synthetic rows-only report document'
    report = h.command('staff', 'request.create', {'kind': 'absence_report', 'publication_id': publication,
        'assignment_id': shifts[0]['participants'][0]['id'], 'category': 'sick', 'reason': 'Synthetic report',
        'note': note, 'document_reference': document})['record']
    change = {'item_kind': 'request.decide', 'reason': 'Approve the reported absence',
              'items': [{'target_id': report['id'], 'expected_revision': report['revision'],
                         'payload': {'decision': 'approve'}}]}
    key = m.uid()
    applied = h.command('approver', 'bulk.apply', change)
    new_id = m.uid()
    with transaction(h.app.state.engine, write=True) as db:
        receipt = db.get(m.CommandReceipt, applied['receipt_id'])
        saved = deepcopy(receipt.result)
        scoped, = saved.pop('items')
        assert scoped['results'][0]['authorization_command']['kind'] == 'request.decide'
        unbound = {**deepcopy(scoped), 'index': 1, 'target_id': m.uid()}
        unbound['results'][0].pop('authorization_command')
        saved.update(rows=[scoped, unbound], batch_id=new_id, receipt_id=new_id)
        if inverse := saved.get('undo'):
            inverse['payload']['undo_of'] = new_id
        db.add(m.CommandReceipt(id=new_id, key=key, department_id=receipt.department_id, actor_id=receipt.actor_id,
            command_kind=receipt.command_kind, payload_hash=receipt.payload_hash, required_roles=receipt.required_roles,
            result=saved))
        db.add(m.AuditEvent(department_id=receipt.department_id, actor_id=receipt.actor_id,
            action='request.decide', target_id=report['id'], reason=change['reason'], correlation_id=new_id,
            detail={'batch_id': new_id, 'receipt_id': new_id}))
        db.add(m.AuditEvent(department_id=receipt.department_id, actor_id=receipt.actor_id,
            action='bulk.apply', reason=change['reason'], correlation_id=new_id,
            detail={'batch_id': new_id, 'receipt_id': new_id}))

    for mode in ('none', 'details'):
        leave_display(h, mode)
        result = h.get('approver', '/api/commands/' + key)['result']
        assert h.command('approver', 'bulk.apply', change, key=key) == result
        scoped, unbound = result['rows']
        assert scoped['record']['status'] == 'approved'
        for record in (scoped['record'], scoped['results'][0]['record']):
            details = record['details']
            assert (details.get('note'), details.get('document_reference')) == (
                (note, document) if mode == 'details' else (None, None))
        assert note not in json.dumps(unbound) and document not in json.dumps(unbound)
    h.get('auditor', '/api/commands/' + key, status=404)
    with transaction(h.app.state.engine) as db:
        assert db.get(m.CommandReceipt, new_id).result == saved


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


@pytest.mark.parametrize(('already_undone', 'previous_status', 'layout'), [
    (False, 'submitted', 'both'), (True, 'submitted', 'both'), (True, 'approved', 'both'),
    (True, 'approved', 'rows_only')])
def test_old_bulk_undo_reason_follows_withdrawal_erasure(h, already_undone, previous_status, layout):
    from apps.api.commands import idempotency_hash_input
    from apps.api.serialization import record
    from apps.api.snapshots import snapshot_hash
    from packages.contracts import schemas as s
    from .governance_support import identity
    from .test_leave_types import request_leave

    author = identity(h, 'undo_author', ['coordinator', 'auditor'], person=h.seed['people'][2])
    person = h.seed['people'][0]
    request = request_leave(h, role='undo_author', person_id=person)['record']
    target, department = request['id'], h.seed['department_id']
    private = 'Synthetic original withdrawal wording'
    independent = 'Synthetic independent review reason'
    approval = 'Synthetic prior approval reason'
    source_id, source_key, undo_id, undo_key, sibling_target, independent_target = (m.uid() for _ in range(6))
    revision = request['revision'] + 1
    inverse = {'kind': 'bulk.apply', 'payload': {
        'items': [{'item_kind': 'request.undo', 'target_id': target,
                   'expected_revision': revision, 'payload': {'reason': private}}],
        'undo_of': source_id, 'resolutions': {}, 'reason': 'Undo: ' + private}}

    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.RequestRecord, target)
        row.status, row.decision_reason, row.decided_at = 'withdrawn', private, m.now()
        row.details, row.revision = {'withdrawn_by': author}, revision
        if previous_status == 'approved':
            row.decided_by, row.decision_reason = h.seed['identities']['approver'], approval
            row.details = {**row.details, 'withdrawn_approval': {'at': row.decided_at.isoformat(), 'absences': []}}
        saved = record(row, exclude=('private_reason',))
        item = {'index': 0, 'target_id': target, 'before': {'status': previous_status},
                'after': {'status': 'withdrawn', **({'decision_reason': private} if previous_status == 'submitted' else {})},
                'record': saved, 'results': [{'record': saved}]}
        # Older receipts lacked the per-child command context. The linked event and saved transition remain.
        forward = {'batch_id': source_id, 'receipt_id': source_id, 'items': [item] if layout == 'both' else [],
                   'rows': [item], 'undo': inverse}

        def evidence(ident, key, result, action, reason):
            command = s.Command(kind='bulk.apply', payload=inverse['payload'])
            receipt = m.CommandReceipt(id=ident, department_id=department, actor_id=author, command_kind='bulk.apply',
                key=key, payload_hash=snapshot_hash(idempotency_hash_input(command)), required_roles=['coordinator'], result=result)
            child, outer = [m.AuditEvent(department_id=department, actor_id=author, action=kind,
                target_id=object_id, reason=reason, correlation_id=ident,
                detail={'receipt_id': ident, 'batch_id': ident})
                for kind, object_id in [(action, target), ('bulk.apply', None)]]
            db.add_all([receipt, child, outer])
            db.flush()
            return [(type(value), value.id, record(value)) for value in (receipt, child, outer)]

        retained = evidence(source_id, source_key, forward, 'request.decide', private)
        if already_undone:
            before = {'status': 'withdrawn', 'details': row.details}
            after = {'status': previous_status, 'details': {}}
            if previous_status == 'submitted':
                before['decision_reason'], after['decision_reason'] = private, None
                row.decision_reason, row.decided_at = None, None
            row.status = previous_status
            row.details, row.revision = {}, revision + 1
            restored = record(row, exclude=('private_reason',))
            child = {'record': restored}
            item = {'index': 0, 'target_id': target, 'record': restored, 'results': [child],
                    'before': before, 'after': after}
            reverse = {'kind': 'bulk.apply', 'payload': {
                'items': [{'item_kind': 'request.decide', 'target_id': target, 'expected_revision': revision + 1,
                           'payload': {'decision': 'withdraw', 'reason': 'Undo: ' + private}}],
                'undo_of': undo_id, 'resolutions': {}, 'reason': 'Undo: Undo: ' + private}}
            sibling = {'index': 1, 'target_id': sibling_target, 'record': {'id': sibling_target, 'revision': 3},
                       'results': [{'record': {'id': sibling_target, 'revision': 3}}]}
            reverse['payload']['items'].append({'item_kind': 'catalogue.update', 'target_id': sibling_target,
                'expected_revision': 3, 'payload': {'catalogue': 'locations', 'reason': 'Undo: ' + private}})
            retained += evidence(undo_id, undo_key, {'batch_id': undo_id, 'receipt_id': undo_id,
                'items': [item, sibling] if layout == 'both' else [],
                'rows': [item, sibling], 'undo': reverse}, 'request.undo', 'Undo: ' + private)
            for sibling_id, reason in ((sibling_target, 'Undo: ' + private), (independent_target, independent)):
                event = m.AuditEvent(department_id=department, actor_id=author, action='catalogue.update',
                    target_id=sibling_id, reason=reason, correlation_id=undo_id,
                    detail={'receipt_id': undo_id, 'batch_id': undo_id})
                db.add(event)
                db.flush()
                retained.append((m.AuditEvent, event.id, record(event)))
        db.add(m.AuditEvent(department_id=department, actor_id=author, action='request.undo', target_id=target,
            reason=independent, detail={}, correlation_id=m.uid()))

    assert h.committed('undo_author', source_key)['undo'] == inverse
    if already_undone:
        assert private in json.dumps(h.committed('undo_author', undo_key))
    assert private in json.dumps(events(h, 'people=false&q=' + quote_plus(private), 'undo_author'))
    assert events(h, 'people=false&q=' + quote_plus(private)) == []

    employee = next(row for row in h.get('admin', '/api/catalogues?include=people')['people'] if row['id'] == person)
    employee = h.configure('people', {'display_name': employee['display_name'], 'active': False},
                           person, employee['revision'])['record']
    h.command('admin', 'person.anonymise', {'reason': 'Remove former staff details'}, person, employee['revision'])
    for role in ('auditor', 'undo_author'):
        assert events(h, 'people=false&q=' + quote_plus(private), role) == []
        assert private not in export(h, role=role).text
    panel = h.get('undo_author', '/api/requests/all?id=' + target)
    assert private not in json.dumps(panel)
    assert independent in {event['reason'] for event in panel['history']}
    recovered = h.committed('undo_author', source_key)
    assert private not in json.dumps(recovered)
    operation = recovered['undo']['payload']['items'][0]
    assert (operation['target_id'], operation['expected_revision']) == (target, revision)
    if already_undone:
        assert 'Undo: Requests withdrawn' in {event['reason'] for event in panel['history']}
        for role in ('auditor', 'undo_author'):
            # The enclosing event has no request target, so check both actions on the audit surface.
            undo_events = [event for event in events(h, 'people=false', role)
                           if event['detail'].get('receipt_id') == undo_id]
            assert {(event['action'], event['target_id']): event['reason'] for event in undo_events} == {
                ('bulk.apply', None): 'Undo: Requests withdrawn',
                ('request.undo', target): 'Undo: Requests withdrawn',
                ('catalogue.update', sibling_target): 'Undo: Requests withdrawn',
                ('catalogue.update', independent_target): independent}
        redo = h.committed('undo_author', undo_key)
        assert private not in json.dumps(redo)
        assert h.command('undo_author', 'bulk.apply', inverse['payload'], key=undo_key) == redo
        if previous_status == 'approved':
            assert redo['rows'][0]['record']['decision_reason'] == approval
            assert redo['rows'][0]['results'][0]['record']['decision_reason'] == approval
        assert redo['undo']['payload']['reason'] == 'Undo: Requests withdrawn'
        assert [(op['target_id'], op['expected_revision'], op['payload']['reason'])
                for op in redo['undo']['payload']['items']] == [
                    (target, revision + 1, 'Requests withdrawn'), (sibling_target, 3, 'Requests withdrawn')]
    else:
        restored = h.command('undo_author', 'bulk.apply', recovered['undo']['payload'])
        assert restored['items'][0]['record']['status'] == 'submitted'
        assert private not in json.dumps(restored)
    with transaction(h.app.state.engine) as db:
        for model, ident, original in retained:
            assert record(db.get(model, ident)) == original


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


@pytest.mark.parametrize('outcomes', [('staged',), ('skipped',), ('skipped', 'staged'), ('skipped', 'changed')],
    ids=['unselected', 'skipped', 'mixed', 'with-execution'])
def test_historical_stage_only_audit_uses_neutral_reason_even_after_expiry(h, outcomes):
    from .test_leave_types import request_leave

    request = request_leave(h)['record']
    batch = m.uid()
    actor, department = h.seed['identities']['staff'], h.seed['department_id']
    private = 'Synthetic retained staging reason'
    target = request['id']
    reviewed = (request_leave(h, start='2026-10-05T08:00:00+03:00', end='2026-10-05T12:00:00+03:00')['record']['id']
                if 'changed' in outcomes else None)
    with transaction(h.app.state.engine, write=True) as db:
        stage = m.BulkStaged(department_id=department, owner_id=actor, status='expired',
            expires_at=m.now() - timedelta(days=1), payload={})
        db.add(stage)
        db.flush()
        items = [{'index': index, 'target_id': reviewed if outcome == 'changed' else target,
                  'result': outcome, 'before': {}, 'after': {}, 'issues': []}
                 for index, outcome in enumerate(outcomes)]
        executed = [{'kind': 'request.decide', 'payload': {'decision': 'approve'}}] if 'changed' in outcomes else []
        if executed:
            actor = h.seed['identities']['approver']
            stage.owner_id = actor
            row = db.get(m.RequestRecord, reviewed)
            row.status, row.decided_by, row.decision_reason = 'approved', actor, private
            items[-1]['results'] = [{'authorization_command': executed[0],
                'record': {'id': reviewed, 'kind': 'leave', 'status': 'approved'}}]
            db.add(m.AuditEvent(department_id=department, actor_id=actor, action='request.decide',
                target_id=reviewed, reason=private, correlation_id=batch, detail={'receipt_id': batch}))
        saved = {'batch_id': batch, 'receipt_id': batch, 'count': sum(outcome != 'staged' for outcome in outcomes),
                 'staged_count': sum(outcome != 'changed' for outcome in outcomes),
                 'items': items, 'rows': items, 'staged': {'id': stage.id, 'payload': {}},
                 'reviews': [], 'authorization_commands': executed, 'undo': None}
        receipt = m.CommandReceipt(id=batch, actor_id=actor, department_id=department, command_kind='bulk.apply',
            key=m.uid(), required_roles=['approver' if executed else 'staff'], payload_hash='0' * 64, result=saved)
        event = m.AuditEvent(department_id=department, actor_id=actor, action='bulk.apply', reason=private,
            correlation_id=batch, detail={'receipt_id': batch, 'batch_id': batch})
        db.add_all([receipt, event])
        db.flush()
        event_id = event.id
    q = 'people=false&q=' + quote_plus(private)
    neutral = 'No bulk changes applied'
    assert bool(events(h, q)) == bool(executed)
    assert (private in export(h).text) == bool(executed)
    assert (neutral in export(h).text) == (not executed)
    assert {e['id']: e['reason'] for e in events(h, 'people=false')}[event_id] == (private if executed else neutral)
    for search, count in ((private, 2 if executed else 0), (neutral, int(not executed))):
        response = h.client('auditor').post('/api/bulk/rows', json={
            'selection': {'collection': 'history', 'where': {'q': search}}, 'columns': ['reason']})
        assert response.status_code == 200, response.text
        assert response.json()['count'] == count
    with transaction(h.app.state.engine) as db:
        assert db.get(m.AuditEvent, event_id).reason == private
        assert db.get(m.CommandReceipt, batch).result == saved


def test_bulk_shift_receipt_preserves_configured_fields_named_like_request_metadata(h):
    attributes = {'status': 'withdrawn', 'decision_reason': 'Synthetic configured wording',
                  'created_by': 'Synthetic creator', 'person_id': 'Synthetic subject', 'decided_by': 'Synthetic reviewer'}
    typ = h.configure('assignment_types', {'name': 'Configured duty fields', 'starts_on': '2020-01-01',
        'definition': {'fields': [{'key': key, 'label': key, 'kind': 'text'} for key in attributes]}})['record']
    draft = h.shift(h.workspace(), typ=typ['id'], people=[])['workspace']
    shift, = h.detail(draft)['shifts']
    payload = {key: shift[key] for key in ('assignment_type_id', 'location_id', 'service_ids', 'start', 'end')}
    payload.update(workspace_id=draft['id'], shift_id=shift['id'], participants=[], attributes=attributes)
    change = {'reason': 'Edit synthetic configured fields', 'items': [{'item_kind': 'shift.update',
        'target_id': draft['id'], 'expected_revision': draft['revision'], 'payload': payload}]}
    key = m.uid()
    fresh = h.command('coordinator', 'bulk.apply', change, key=key)
    recovered = h.committed('coordinator', key)
    replayed = h.command('coordinator', 'bulk.apply', change, key=key)
    for result in (fresh, recovered, replayed):
        assert next(row for row in result['delta']['shifts'] if row['id'] == shift['id'])['attributes'] == attributes
        for view in ('items', 'rows'):
            child = result[view][0]['results'][0]
            assert next(row for row in child['shifts'] if row['id'] == shift['id'])['attributes'] == attributes
