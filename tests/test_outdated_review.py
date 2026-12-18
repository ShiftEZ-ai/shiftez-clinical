"""A rota submitted before rules or people changed is marked for resubmission, not offered for approval."""
from datetime import date, datetime, timezone

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.serialization import record
from apps.api.services.people import CONTACT_FIELDS
from apps.api.services.read_projection_warming import warm_all
from apps.api.services.review_inputs import UNKNOWN_REASON
from apps.worker.main import dispatch_pending
from packages.contracts.schemas import PWA_NOTIFICATION_EVENTS, PersonInput
from packages.domain.input_manifest import feasibility_token, manifest
from packages.domain.validation import evaluate
from .test_resources_calendars import update
from .test_rule_catalogue_api import approve, line, propose
from .clock_support import freeze_clock

REVIEW_DAY = datetime(2026, 10, 1, 6, tzinfo=timezone.utc)


def explain(monkeypatch):
    """Freeze the review day and activate the review explanation writers for synthetic records only.

    Production keeps REVIEW_EXPLANATION_WRITES off until writer activation (reader first, DELIVERY.md)."""
    from packages.contracts import schemas
    monkeypatch.setattr(schemas, 'REVIEW_EXPLANATION_WRITES', True, raising=False)
    freeze_clock(monkeypatch, REVIEW_DAY)
MEETING_REASON = 'Approved meeting overlaps a duty on 4 October.'
PRIVATE_REQUEST_NOTE = 'Synthetic confidential request note'


def assert_review_currency(h, workspace, *, stale, fresh):
    ident = workspace['id']
    for endpoint in ('/api/workspaces', '/api/home/rotas?start=2026-10-01&end=2026-11-01'):
        row = next(row for row in h.get('approver', endpoint)['workspaces'] if row['id'] == ident)
        assert (row['outdated'], row['health']['fresh']) == (stale, fresh)
    for view in ('', '?view=compact', '?view=schedule'):
        detail = h.get('approver', f'/api/workspaces/{ident}{view}')
        review = detail['review_progress']
        assert review['stale_inputs'] is stale
        assert review['can_decide'] is (not stale and workspace['status'] == 'submitted')
        assert detail['workspace']['validation_current'] is fresh


def legacy_review_draft(h, name):
    actor_id = h.seed['identities']['coordinator']
    with transaction(h.app.state.engine, write=True) as db:
        workspace = m.Workspace(id=m.uid(), created_at=m.now(), department_id=h.seed['department_id'],
            created_by=actor_id, last_edited_by=actor_id, name=name, starts_on=date(2026, 10, 4),
            ends_on=date(2026, 10, 11), status='draft', revision=1, content_revision=1)
        db.add(workspace)
        db.flush()
        return {'id': workspace.id, 'revision': workspace.revision}


def test_submitted_rota_becomes_outdated_when_inputs_change(h):
    w = h.lifecycle(h.shift(h.workspace('Outdated review'))['workspace'], 'submit')['workspace']
    listed = lambda: next(x for x in h.get('approver', '/api/workspaces?limit=50&offset=0')['workspaces'] if x['id'] == w['id'])
    assert listed()['outdated'] is False
    h.policy({'kind': 'min_rest', 'hours': 11})
    assert listed()['outdated'] is True
    result = h.command('approver', 'workspace.approve', {'reason': 'Too late'}, w['id'], listed()['revision'], status=409)
    assert result['error']['code'] == 'STALE_INPUTS'
    assert 'submit it again before review' in result['error']['message']


@pytest.mark.parametrize('change', ['mandatory', 'stored-safety', 'promotion', 'demotion'])
def test_mandatory_changes_expire_submissions_and_approvals(h, change):
    rule = {'kind': 'max_hours', 'hours': 100, 'window': 'week'}
    if change in {'promotion', 'demotion'}:
        original = h.policy(rule, severity='advisory' if change == 'promotion' else 'mandatory')
    submitted = h.lifecycle(h.shift(h.workspace('Submitted rota'))['workspace'], 'submit')['workspace']
    assert_review_currency(h, submitted, stale=False, fresh=True)
    approved = h.lifecycle(h.lifecycle(h.shift(h.workspace('Approved rota'))['workspace'], 'submit')['workspace'],
                           'approve', 'approver')['workspace']
    if change == 'mandatory':
        h.policy(rule)
    elif change == 'stored-safety':
        h.stored_advisory_safety({'kind': 'min_rest', 'hours': 11})
    else:
        with transaction(h.app.state.engine, write=True) as db:
            row = db.get(m.Policy, original['id'])
            row.definition = {**row.definition, 'severity': 'mandatory' if change == 'promotion' else 'advisory'}
            row.revision += 1
            db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    assert_review_currency(h, submitted, stale=True, fresh=False)
    assert_review_currency(h, approved, stale=True, fresh=False)
    result = h.lifecycle(submitted, 'approve', 'approver', status=409)['error']
    assert result['code'] == 'STALE_INPUTS'
    assert 'submit it again before review' in result['message']
    assert h.lifecycle(approved, 'publish', status=409)['error']['code'] == 'STALE_INPUTS'
    assert not {'reviews', 'to_publish'} & {row['key'] for row in h.get('approver', '/api/home')['attention']}
    assert next(row for row in h.get('coordinator', '/api/home')['attention'] if row['key'] == 'resubmit')['count'] == 2


def test_advisory_changes_keep_review_current_but_require_a_fresh_check(h):
    submitted = h.lifecycle(h.shift(h.workspace('Review with changed scores'))['workspace'], 'submit')['workspace']
    proposal = h.command('coordinator', 'policy.create', {'name': 'Advisory workload target', 'owner': 'Test',
        'source': 'Test fixture', 'starts_on': '2026-01-01',
        'definition': {'rule': {'kind': 'max_hours', 'hours': 100, 'window': 'week'}, 'severity': 'advisory'}})['record']
    assert_review_currency(h, submitted, stale=False, fresh=False)
    h.command('approver', 'policy.activate', {'reason': 'Independent synthetic review'}, proposal['id'], proposal['revision'])
    assert_review_currency(h, submitted, stale=False, fresh=False)
    review, = [row for row in h.get('approver', '/api/home')['attention'] if row['key'] == 'reviews']
    assert review['rota_ids'] == [submitted['id']]
    h.lifecycle(submitted, 'validate')
    assert_review_currency(h, submitted, stale=False, fresh=True)
    approved = h.lifecycle(submitted, 'approve', 'approver')['workspace']
    h.cover_target(2)
    assert_review_currency(h, approved, stale=False, fresh=False)
    assert any(row['key'] == 'to_publish' for row in h.get('coordinator', '/api/home')['attention'])
    published = h.lifecycle(approved, 'publish')
    assert published['publication_id']
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Publication, published['publication_id']).fingerprint != submitted['submitted_fingerprint']


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize('basis', ['live-rules', 'legacy', 'captured-advisory', 'duty'])
def test_skill_dependencies_keep_advisory_changes_out_of_review_currency(h, basis):
    person = h.seed['people'][0]
    skill = h.configure('capabilities', {'name': 'Synthetic review skill', 'starts_on': '2026-01-01'})['record']
    h.command('credentialer', 'grant.create', {'person_id': person, 'capability_id': skill['id'],
        'starts_on': '2026-01-01', 'evidence': 'Synthetic review qualification'})
    scope = {'conditions': {'conditions': [{'field': 'capability_ids', 'op': 'any', 'values': [skill['id']]}]}}
    rule = {'kind': 'max_hours', 'hours': 100, 'window': 'week'}
    if basis == 'captured-advisory':
        h.policy(rule, scope=scope, severity='advisory')

    duty_type = h.seed['type']
    if basis == 'duty':
        duty_type = h.configure('assignment_types', {'name': 'Synthetic qualified duty', 'starts_on': '2026-01-01',
            'definition': {'requirements': [{'minimum': 1, 'capabilities': [
                {'capability_id': skill['id'], 'minimum': 1},
            ]}]}})['record']['id']

    name = 'Review with skill dependencies'
    if basis == 'legacy':
        draft = legacy_review_draft(h, name)
    else:
        draft = h.command('coordinator', 'workspace.create', {
            'name': name, 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
            **({'baseline': {'mode': 'custom', 'sources': ['duties', 'calendars', 'display']}} if basis == 'live-rules' else {}),
        })['workspace']

    submitted = h.lifecycle(h.shift(draft, typ=duty_type, people=[person])['workspace'], 'submit')['workspace']
    assert_review_currency(h, submitted, stale=False, fresh=True)
    before = h.snapshot(submitted)
    if basis in ('live-rules', 'legacy'):
        h.policy(rule, scope=scope, severity='advisory')
    else:
        update(h, 'capabilities', skill, starts_on='2026-02-01')
    after = h.snapshot(submitted)

    mandatory = basis == 'duty'
    assert_review_currency(h, submitted, stale=mandatory, fresh=False)
    assert after['fingerprint'] != before['fingerprint']
    if basis in ('captured-advisory', 'duty'):
        assert (feasibility_token(after) != feasibility_token(before)) is mandatory
    result = h.lifecycle(submitted, 'approve', 'approver', status=409 if mandatory else 200)
    if mandatory:
        assert result['error']['code'] == 'STALE_INPUTS'
    else:
        assert result['workspace']['status'] == 'approved'


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize('basis', ['live', 'legacy'])
@pytest.mark.parametrize('level', ['mandatory', 'medium'])
def test_skill_scoped_limit_removal_binds_the_affected_check(h, basis, level):
    person = h.seed['people'][0]
    skill = h.configure('capabilities', {'name': 'Synthetic workload skill', 'starts_on': '2026-01-01'})['record']
    h.command('credentialer', 'grant.create', {'person_id': person, 'capability_id': skill['id'],
        'starts_on': '2026-01-01', 'evidence': 'Synthetic review qualification'})
    holders = {'conditions': [{'field': 'capability_ids', 'values': [skill['id']]}]}
    mandatory = level == 'mandatory'
    lines = [line(numbers={'max': {'value': 2, 'level': level}}),
             line(who=holders, numbers={'max': {'value': None, 'level': level}})]
    approve(h, propose(h, 'hours_per_week', lines)['record'])

    name = 'Review with a skill-scoped workload limit'
    if basis == 'legacy':
        draft = legacy_review_draft(h, name)
    else:
        draft = h.command('coordinator', 'workspace.create', {
            'name': name, 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
            'baseline': {'mode': 'custom', 'sources': ['calendars', 'display']},
        })['workspace']
    submitted = h.lifecycle(h.shift(draft, people=[person])['workspace'], 'submit')['workspace']
    assert_review_currency(h, submitted, stale=False, fresh=True)
    before = h.snapshot(submitted)
    assert not any(f['code'] == 'MAX_HOURS' for f in evaluate(before)['findings'])

    update(h, 'capabilities', skill, starts_on='2026-12-01')
    after = h.snapshot(submitted)
    checked = evaluate(after)
    assert checked['valid'] is not mandatory
    assert [f['severity'] for f in checked['findings'] if f['code'] == 'MAX_HOURS'] == [
        'error' if mandatory else 'warning']
    assert after['fingerprint'] != before['fingerprint']
    assert (after['input_manifest']['review_token'] != before['input_manifest']['review_token']) is mandatory
    assert (feasibility_token(after) != feasibility_token(before)) is mandatory
    assert_review_currency(h, submitted, stale=mandatory, fresh=False)
    result = h.lifecycle(submitted, 'approve', 'approver', status=409 if mandatory else 200)
    if mandatory:
        assert result['error']['code'] == 'STALE_INPUTS'
    else:
        assert result['workspace']['status'] == 'approved'


def test_skill_used_by_an_inherited_level_binds_mandatory_currency(h):
    from .test_rule_lines_inherit import made, n, person as person_scope

    person = h.seed['people'][0]
    skill = h.configure('capabilities', {'name': 'Synthetic inherited skill', 'starts_on': '2026-01-01'})['record']
    h.command('credentialer', 'grant.create', {'person_id': person, 'capability_id': skill['id'],
        'starts_on': '2026-01-01', 'evidence': 'Synthetic review qualification'})
    draft = h.shift(legacy_review_draft(h, 'Review with inherited strength'), people=[person])['workspace']
    data = h.snapshot(draft)
    # Historical lines can retain a blank level and inherit from the subject who actually matches.
    policy = made('hours_per_week', [
        {'numbers': {'max': n(100)}},
        {'who': {'conditions': [{'field': 'capability_ids', 'values': [skill['id']]}]},
         'numbers': {'max': n(100, 'medium')}},
        {'who': person_scope(person), 'numbers': {'max': n(2, None)}},
    ])
    data = {**data, 'policies': [{**policy, 'department_id': data['workspace']['department_id']}]}
    before = manifest(data, include_review=True)
    assert [(finding['code'], finding['severity']) for finding in evaluate(data)['findings']] == [('MAX_HOURS', 'warning')]

    capabilities = {**data['capabilities'], skill['id']: {**data['capabilities'][skill['id']], 'starts_on': '2026-12-01'}}
    changed = {**data, 'capabilities': capabilities}
    after = manifest(changed, include_review=True)
    assert [(finding['code'], finding['severity']) for finding in evaluate(changed)['findings']] == [('MAX_HOURS', 'error')]
    assert after['review_token'] != before['review_token']
    assert feasibility_token({'input_manifest': after}) != feasibility_token({'input_manifest': before})


def test_duty_with_no_issued_definition_keeps_granted_skills_in_review_currency(h):
    person = h.seed['people'][0]
    skill = h.configure('capabilities', {'name': 'Synthetic legacy duty skill', 'starts_on': '2026-01-01'})['record']
    h.command('credentialer', 'grant.create', {'person_id': person, 'capability_id': skill['id'],
        'starts_on': '2026-01-01', 'evidence': 'Synthetic review qualification'})
    draft = h.shift(legacy_review_draft(h, 'Review with incomplete duty evidence'), people=[person])['workspace']
    data = h.snapshot(draft)
    duty, = data['shifts']
    data = {**data, 'shifts': [{**duty, 'type_snapshot': {}}]}
    before = manifest(data, include_review=True)

    capabilities = {**data['capabilities'], skill['id']: {**data['capabilities'][skill['id']], 'starts_on': '2026-12-01'}}
    after = manifest({**data, 'capabilities': capabilities}, include_review=True)
    assert after['review_token'] != before['review_token']
    assert feasibility_token({'input_manifest': after}) != feasibility_token({'input_manifest': before})


def test_existing_full_fingerprint_submissions_keep_their_review_evidence(h):
    submitted = h.lifecycle(h.shift(h.workspace('Existing submitted rota'))['workspace'], 'submit')['workspace']
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Workspace, submitted['id'])
        row.review_snapshot = {key: value for key, value in row.review_snapshot.items() if key != 'input_fingerprint'}
        manifest = {key: value for key, value in row.validation['input_manifest'].items() if key != 'review_token'}
        row.validation = {**row.validation, 'input_manifest': manifest}
    assert_review_currency(h, submitted, stale=False, fresh=True)
    approved = h.lifecycle(submitted, 'approve', 'approver')['workspace']
    assert h.lifecycle(approved, 'publish')['publication_id']


def test_mandatory_rule_retired_before_submission_stays_out_of_review_currency(h):
    rule = h.policy({'kind': 'max_hours', 'hours': 100, 'window': 'week'})
    draft = h.shift(h.workspace())['workspace']
    retired = h.command('approver', 'policy.retire', {'reason': 'Retire the synthetic workload limit'},
                        rule['id'], rule['revision'])['record']
    assert retired['status'] == 'retired'
    submitted = h.lifecycle(draft, 'submit')['workspace']
    assert_review_currency(h, submitted, stale=False, fresh=True)
    approved = h.lifecycle(submitted, 'approve', 'approver')['workspace']
    assert h.lifecycle(approved, 'publish')['publication_id']


def test_stale_approval_explains_recovery_and_keeps_recorded_evidence(h):
    w = h.lifecycle(h.shift(h.workspace('Recorded approval'))['workspace'], 'submit')['workspace']
    w = h.lifecycle(w, 'approve', 'approver')['workspace']

    def approvals():
        with transaction(h.app.state.engine) as db:
            return {model.__name__: {row.id: record(row) for row in db.scalars(
                select(model).where(model.workspace_id == w['id']))}
                for model in (m.Approval, m.ReviewDecision)}

    before = approvals()
    person = next(p for p in h.get('admin', '/api/catalogues')['people'] if p['id'] == h.seed['people'][-1])
    pager = next(row for row in h.get('admin', '/api/contact-types')['contact_types'] if row['legacy_field'] == 'pager')
    saved = h.command('admin', 'person.contact.set', {'person_id': person['id'], 'contact_type_id': pager['id'],
        'value': '4999', 'reason': 'Synthetic contact change'})['record']
    assert saved['value'] == '4999'
    assert h.detail(w)['current_fingerprint'] == w['submitted_fingerprint']
    person = next(p for p in h.get('admin', '/api/catalogues')['people'] if p['id'] == person['id'])
    h.configure('people', {**{k: person[k] for k in PersonInput.model_fields if k not in CONTACT_FIELDS}, 'active': False},
                person['id'], person['revision'])
    refused = h.lifecycle(w, 'publish', status=409)['error']
    assert refused['code'] == 'STALE_INPUTS'
    assert 'Approval is still recorded' in refused['message']
    assert 'obtain renewed approval before publishing' in refused['message']
    assert h.detail(w)['workspace']['status'] == 'approved'
    assert approvals() == before
    assert h.get('coordinator', '/api/publications')['publications'] == []

    reopened = h.lifecycle(w, 'reopen')['workspace']
    assert h.publish(reopened)['publication_id']
    after = approvals()
    assert all(after[k][key] == row for k, records in before.items() for key, row in records.items())


def approve_request(h, day, *, kind='meeting', leave_type_id=None):
    row = h.command('staff', 'request.create', {
        'person_id': h.seed['people'][0], 'kind': kind,
        'start': f'2026-10-{day:02d}T09:00:00+03:00', 'end': f'2026-10-{day:02d}T10:00:00+03:00',
        'private_reason': PRIVATE_REQUEST_NOTE, **({'leave_type_id': leave_type_id} if leave_type_id else {}),
    })['record']
    return decide_request(h, row)


def decide_request(h, row):
    return h.command('approver', 'request.decide', {'decision': 'approve', 'reason': 'Independent test decision'},
                     row['id'], row['revision'])['record']


def resubmit_notices(h, role='coordinator'):
    return [item for item in h.get(role, '/api/notifications')['notifications'] if item['kind'] == 'review_stale']


def listed_review(h, w):
    return next(row for row in h.get('coordinator', '/api/workspaces')['workspaces'] if row['id'] == w['id'])


def home_attention(h, role):
    return {item['key']: item for item in h.get(role, '/api/home')['attention']}


@pytest.mark.parametrize('state', ['submitted', 'approved'])
def test_in_period_meeting_without_reach_keeps_review_and_publish(h, monkeypatch, state):
    explain(monkeypatch)
    w = h.lifecycle(h.shift(h.workspace('Unaffected meeting'))['workspace'], 'submit')['workspace']
    if state == 'approved':
        w = h.lifecycle(w, 'approve', 'approver')['workspace']
    reviewed = w['submitted_fingerprint']
    request = approve_request(h, 5)
    assert h.get('coordinator', '/api/requests/all?id=' + request['id'])['item']['schedule_impact']['count'] == 0
    with transaction(h.app.state.engine) as db:
        absence = db.scalar(select(m.Availability).where(m.Availability.request_id == request['id']))
        assert absence is not None and absence.counts_as_unavailable and not absence.retracted
    assert 'resubmit' not in home_attention(h, 'coordinator')

    progress = h.detail(w)['review_progress']
    assert progress['stale_inputs'] is False and progress['resubmit_reason'] is None
    assert progress['complete'] is (state == 'approved')
    warm_all(h.app.state.engine)
    listed = listed_review(h, w)
    assert not listed['outdated']
    if state == 'submitted':
        assert home_attention(h, 'approver')['reviews']['rota_id'] == w['id']
        w = h.lifecycle(w, 'approve', 'approver')['workspace']
    else:
        assert home_attention(h, 'coordinator')['to_publish']['rota_id'] == w['id']
    assert w['submitted_fingerprint'] == reviewed
    with transaction(h.app.state.engine) as db:
        decisions = list(db.scalars(select(m.ReviewDecision).where(m.ReviewDecision.workspace_id == w['id'])))
        assert [decision.fingerprint for decision in decisions] == [reviewed]
    dispatch_pending(h.app.state.engine)
    assert resubmit_notices(h) == []
    assert h.lifecycle(w, 'publish')['publication_id']


def test_assignable_leave_without_a_rotation_restriction_keeps_approval(h, monkeypatch):
    explain(monkeypatch)
    leave = h.configure('leave_types', {'name': 'Assignable study', 'short_code': 'ASSTDY',
                                        'counts_as_unavailable': False})['record']
    w = h.lifecycle(h.shift(h.workspace('Assignable leave'))['workspace'], 'submit')['workspace']
    w = h.lifecycle(w, 'approve', 'approver')['workspace']
    approve_request(h, 4, kind='leave', leave_type_id=leave['id'])
    assert h.detail(w)['review_progress']['stale_inputs'] is False
    assert h.lifecycle(w, 'publish')['publication_id']


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_overlapping_approved_meeting_sends_one_named_notice_and_preserves_decision(h, monkeypatch):
    explain(monkeypatch)
    w = h.lifecycle(h.shift(h.workspace('Affected meeting'))['workspace'], 'submit')['workspace']
    w = h.lifecycle(w, 'approve', 'approver')['workspace']
    before = h.detail(w)
    request = approve_request(h, 4)
    detail = h.detail(w)
    assert detail['review_progress']['stale_inputs'] is True
    assert detail['review_progress']['resubmit_reason'] == MEETING_REASON
    assert detail['review_progress']['steps'] == before['review_progress']['steps']
    assert detail['approvals'] == before['approvals']
    assert detail['workspace']['status'] == 'approved'
    refused = h.lifecycle(w, 'publish', status=(409, 422))['error']
    stale = (refused.get('details') or {}).get('stale_approval', refused)
    assert stale['code'] in {'STALE_APPROVAL', 'STALE_INPUTS'} and stale['details']['resubmit_reason'] == MEETING_REASON
    warm_all(h.app.state.engine)
    assert listed_review(h, w)['outdated']
    assert home_attention(h, 'coordinator')['resubmit']['resubmit_reason'] == MEETING_REASON

    # A queued notice says nothing when the request is undone before the worker delivers it.
    undone = h.command('approver', 'request.undo', {'reason': 'Undo the test decision'}, request['id'],
                       request['revision'])['record']
    dispatch_pending(h.app.state.engine)
    assert resubmit_notices(h) == []
    assert_review(h, w, None)
    with transaction(h.app.state.engine) as db:
        event = db.scalar(select(m.Outbox).where(m.Outbox.kind == 'review_stale'))
        assert event.state == 'available_in_app' and 'reason' not in event.payload
    settings = next(row for row in PWA_NOTIFICATION_EVENTS if row['id'] == 'review_stale')
    assert settings['roles'] == ['coordinator'] and not settings['required']

    decide_request(h, undone)
    warm_all(h.app.state.engine)
    dispatch_pending(h.app.state.engine)
    warm_all(h.app.state.engine)
    dispatch_pending(h.app.state.engine)
    notice, = resubmit_notices(h)
    assert notice['message'] == MEETING_REASON and notice['link'] == {'workspace_id': w['id']}
    assert resubmit_notices(h, 'approver') == []
    from .test_organisation_isolation import OTHER, second_organisation
    with transaction(h.app.state.engine, write=True) as db:
        password_hash = db.get(m.Identity, h.seed['identities']['coordinator']).password_hash
        second_organisation(db, password_hash)
    assert resubmit_notices(h, OTHER + 'coordinator') == []
    assert PRIVATE_REQUEST_NOTE not in str(detail) + str(notice)
    assert 'review_input_checkpoint' not in str(h.get('auditor', '/api/audit'))


def assert_review(h, workspace, reason):
    progress = h.detail(workspace)['review_progress']
    assert progress['stale_inputs'] is (reason is not None)
    assert progress['resubmit_reason'] == reason


def record_availability(h, day, *, person=None, kind='actual_absence', hours=('09', '10')):
    return h.command('coordinator', 'availability.record', {
        'person_id': person or h.seed['people'][0], 'kind': kind,
        'start': f'2026-10-{day:02d}T{hours[0]}:00:00+03:00',
        'end': f'2026-10-{day:02d}T{hours[1]}:00:00+03:00',
        'private_reason': PRIVATE_REQUEST_NOTE,
    })['record']


def approve_rota(h, workspace):
    submitted = h.lifecycle(workspace, 'submit')['workspace']
    return h.lifecycle(submitted, 'approve', 'approver')['workspace']


@pytest.mark.parametrize('reaches_duty', [True, False])
def test_advisory_rule_change_keeps_approval_wherever_it_reaches(h, monkeypatch, reaches_duty):
    explain(monkeypatch)
    w = approve_rota(h, h.shift(h.workspace('Advisory rule reach'))['workspace'])
    person = h.seed['people'][0 if reaches_duty else 1]
    h.policy({'kind': 'max_hours', 'hours': 2, 'window': 'week'}, {'person_id': person}, severity='advisory')
    assert h.detail(w)['current_fingerprint'] != w['submitted_fingerprint']
    assert_review(h, w, None)


def test_leave_at_noon_without_duty_overlap_reaches_quota_window(h, monkeypatch):
    explain(monkeypatch)
    h.policy({'kind': 'block_quota', 'metric': 'duties', 'comparison': 'minimum', 'amount': 1,
              'starts_on': '2026-10-04', 'ends_on': '2026-10-11'}, {'person_id': h.seed['people'][0]})
    w = approve_rota(h, h.shift(h.workspace('Quota reach'))['workspace'])
    # Local noon is 10:00 UTC in the fixed test zone, so this leave covers it.
    record_availability(h, 5, kind='recorded_leave', hours=('12', '14'))
    assert_review(h, w, 'Leave affects a quota window on 5 October.')


def staffing_rota(h):
    typ = h.configure('assignment_types', {'name': 'Rule staffed duty', 'starts_on': '2020-01-01',
                                            'definition': {'requirements': []}})['record']['id']
    h.policy({'kind': 'minimum_cover', 'minimum': 1}, {'assignment_type_id': typ})
    return h.shift(h.workspace('Staffing map reach'), typ=typ)['workspace']


def test_absence_of_nonparticipant_reaches_staffing_rule(h, monkeypatch):
    explain(monkeypatch)
    w = approve_rota(h, staffing_rota(h))
    assert len(h.detail(w)['shifts'][0]['participants']) == 1
    record_availability(h, 4, person=h.seed['people'][1])
    assert_review(h, w, 'Absence affects a staffing rule on 4 October.')


def test_absence_of_qualified_nonparticipant_reaches_staffing_requirements(h, monkeypatch):
    explain(monkeypatch)
    typ = h.configure('assignment_types', {'name': 'Requirement staffed duty', 'starts_on': '2020-01-01',
                                           'definition': {'requirements': [{'minimum': 1, 'maximum': 2}]}})['record']['id']
    w = approve_rota(h, h.shift(h.workspace('Requirement reach'), typ=typ)['workspace'])
    assert len(h.detail(w)['shifts'][0]['participants']) == 1
    record_availability(h, 4, person=h.seed['people'][1])
    assert_review(h, w, 'Absence affects staffing requirements on 4 October.')


def test_removing_a_prior_absence_reaches_staffing_rule(h, monkeypatch):
    explain(monkeypatch)
    draft = staffing_rota(h)
    absence = record_availability(h, 4, person=h.seed['people'][1])
    w = approve_rota(h, draft)
    h.command('coordinator', 'availability.retract', {'reason': 'Correct the synthetic absence'},
              absence['id'], absence['revision'])
    assert_review(h, w, 'Absence was removed and affected a staffing rule on 4 October.')


def test_absence_without_a_duty_reaches_rotation_leave_policy(h, monkeypatch):
    from .test_rotation_leave_policy import resident

    explain(monkeypatch)
    resident(h)
    w = approve_rota(h, h.shift(h.workspace('Rotation leave reach'))['workspace'])
    record_availability(h, 5)
    assert_review(h, w, 'Absence affects the rotation leave policy on 5 October.')


def test_external_commitment_has_unknown_review_reach(h, monkeypatch):
    explain(monkeypatch)
    w = approve_rota(h, h.shift(h.workspace('External commitment reach'))['workspace'])
    record_availability(h, 5, kind='external_commitment')
    assert_review(h, w, UNKNOWN_REASON)


@pytest.mark.parametrize('defect', ['unknown kind', 'empty interval', 'retracted interval'])
def test_unusable_prior_availability_has_unknown_review_reach(h, monkeypatch, defect):
    explain(monkeypatch)
    absence = record_availability(h, 5, kind='recorded_leave')
    w = approve_rota(h, h.shift(h.workspace('Unusable prior reach'))['workspace'])
    with transaction(h.app.state.engine, write=True) as db:
        workspace = db.get(m.Workspace, w['id'])
        checkpoint = workspace.review_input_checkpoint
        sources = {}
        for key, row in checkpoint['sources'].items():
            facts = row.get('facts')
            if facts and facts['id'] == absence['id']:
                patch = {'unknown kind': {'kind': 'unrecognised'}, 'empty interval': {'end': facts['start']},
                         'retracted interval': {'retracted': True}}[defect]
                row = {**row, 'facts': {**facts, **patch}}
            sources[key] = row
        workspace.review_input_checkpoint = {**checkpoint, 'sources': sources}
    h.command('coordinator', 'availability.retract', {'reason': 'Correct the synthetic leave'},
              absence['id'], absence['revision'])
    assert_review(h, w, UNKNOWN_REASON)


def test_staffing_rule_for_another_person_keeps_approval(h, monkeypatch):
    explain(monkeypatch)
    typ = h.configure('assignment_types', {'name': 'Named staffed duty', 'starts_on': '2020-01-01',
                                           'definition': {'requirements': []}})['record']['id']
    h.policy({'kind': 'minimum_cover', 'minimum': 1}, {'assignment_type_id': typ, 'person_id': h.seed['people'][0]})
    w = approve_rota(h, h.shift(h.workspace('Named staffing reach'), typ=typ)['workspace'])
    record_availability(h, 4, person=h.seed['people'][1])
    assert h.detail(w)['current_fingerprint'] != w['submitted_fingerprint']
    assert_review(h, w, None)


def test_truncated_quota_reach_sends_approval_back(h, monkeypatch):
    from packages.domain import validation_scope

    explain(monkeypatch)
    w = approve_rota(h, h.shift(h.workspace('Truncated quota reach'))['workspace'])
    record_availability(h, 5, kind='recorded_leave', hours=('11', '13'))
    monkeypatch.setattr(validation_scope, 'applicable_policies', lambda data: [{}] * (validation_scope.MAX_ROWS + 1))
    assert_review(h, w, UNKNOWN_REASON)


def test_amendment_review_follows_the_checked_issued_duties(h, monkeypatch):
    from .test_published_changes import change, issued

    explain(monkeypatch)
    pub, duties = issued(h)
    changed = change(h, pub, duties[0])['workspace']
    sent = h.command('coordinator', 'publication.changes.submit', {'reason': 'Review this published cover'},
                     target=pub, revision=changed['revision'])['workspace']
    w = h.lifecycle(sent, 'approve', 'approver')['workspace']
    person = duties[1]['participants'][0]['person_id']
    record_availability(h, 7, person=person)
    assert h.detail(w)['current_fingerprint'] != w['submitted_fingerprint']
    assert_review(h, w, None)
    # The amendment check takes in an unchanged issued duty once its participant is absent.
    record_availability(h, 5, person=person)
    assert_review(h, w, 'Absence overlaps a duty on 5 October.')


def test_submission_checkpoint_is_private_and_cleared_on_reopen_and_publish(h, monkeypatch):
    explain(monkeypatch)
    absence = record_availability(h, 5, kind='recorded_leave')
    w = h.shift(h.workspace('Private checkpoint'))['workspace']
    w = h.lifecycle(w, 'submit')['workspace']
    with transaction(h.app.state.engine) as db:
        checkpoint = db.get(m.Workspace, w['id']).review_input_checkpoint
        assert checkpoint['sources']['availability:' + absence['id']]['facts']['person_id'] == absence['person_id']
        event = db.scalar(select(m.AuditEvent).where(m.AuditEvent.action == 'workspace.submit',
                                                      m.AuditEvent.target_id == w['id']))
        assert 'review_input_checkpoint' not in event.detail and absence['id'] not in str(event.detail)
    assert 'review_input_checkpoint' not in w and 'review_input_checkpoint' not in str(h.detail(w))

    draft = h.lifecycle(w, 'reopen')['workspace']
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Workspace, w['id']).review_input_checkpoint is None
    record_availability(h, 6, kind='recorded_leave')
    w = approve_rota(h, draft)
    with transaction(h.app.state.engine) as db:
        new_checkpoint = db.get(m.Workspace, w['id']).review_input_checkpoint
        assert new_checkpoint['review_token'] != checkpoint['review_token']
        assert new_checkpoint['review_token'] == db.get(m.Workspace, w['id']).review_snapshot['input_fingerprint']
    h.lifecycle(w, 'publish')
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Workspace, w['id']).review_input_checkpoint is None


def test_leave_next_day_reaches_mandatory_buffer_without_duty_overlap(h, monkeypatch):
    explain(monkeypatch)
    h.policy({'kind': 'restriction', 'weekdays': list(range(7)), 'leave_buffer_days': 1},
             {'person_id': h.seed['people'][0]})
    w = h.lifecycle(h.shift(h.workspace('Leave buffer'))['workspace'], 'submit')['workspace']
    h.command('coordinator', 'availability.record', {
        'person_id': h.seed['people'][0], 'kind': 'recorded_leave',
        'start': '2026-10-05T00:00:00+03:00', 'end': '2026-10-06T00:00:00+03:00',
        'private_reason': PRIVATE_REQUEST_NOTE,
    })
    reason = 'Leave affects a leave-buffer restriction on 4 October.'
    assert h.detail(w)['review_progress']['resubmit_reason'] == reason
    refused = h.lifecycle(w, 'approve', 'approver', status=409)['error']
    assert refused['code'] == 'STALE_INPUTS' and refused['details']['resubmit_reason'] == reason
    warm_all(h.app.state.engine)
    dispatch_pending(h.app.state.engine)
    notice, = resubmit_notices(h)
    assert notice['message'] == reason and notice['link'] == {'workspace_id': w['id']}
