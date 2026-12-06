"""A rota submitted before rules or people changed is marked for resubmission, not offered for approval."""
from datetime import date

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.serialization import record
from apps.api.services.people import CONTACT_FIELDS
from packages.contracts.schemas import PersonInput
from packages.domain.input_manifest import feasibility_token, manifest
from packages.domain.validation import evaluate
from .test_resources_calendars import update
from .test_rule_catalogue_api import approve, line, propose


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
