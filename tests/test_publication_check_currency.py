"""Publication advances check currency when another rota reads its inputs."""
import copy
from datetime import date

import pytest
from sqlalchemy import select, update

from apps.api import models as m, snapshots
from apps.api.db import transaction
from apps.api.errors import Problem
from apps.api.services import fairness
from packages.domain.quotas import stored_quota_reach_days
from packages.domain.validation import evaluate
from tests.governance_support import identity
from tests.test_block_quotas import quota, rule as quota_rule
from tests.test_fairness import ledger
from tests.test_later_month_submit_currency import DATABASES, attention, input_revision, month
from tests.test_organisation_isolation import create_sibling_department, tenants  # noqa: F401 (fixture)
from tests.test_postgres_roles import runtime  # noqa: F401 (the Postgres tenants case reads it)
from tests.test_scheduling_facts_api import decide, workload
from tests.test_staff_wishes import wish
from tests.test_standing_wishes import configure


def home_check_current(h, workspace):
    rows = h.get('coordinator', f"/api/home/rotas?start={workspace['starts_on']}&end={workspace['ends_on']}")['workspaces']
    [reader] = [row for row in rows if row['id'] == workspace['id']]
    return reader['health']['checked'] and reader['health']['fresh']


@pytest.mark.parametrize('database', DATABASES)
def test_an_unrelated_publication_keeps_a_review_current_and_writes_its_ledger(database, request):
    h = request.getfixturevalue(database)
    assert any(p['definition']['rule'].get('id') == 'fair_share' and p['status'] == 'active'
               for p in h.get('coordinator', '/api/catalogues')['policies'])
    first = month(h, 'First month', '2026-10-01', '2026-11-01', '2026-10-05')
    later = month(h, 'Later month', '2027-02-01', '2027-03-01', '2027-02-09')
    later = h.lifecycle(h.lifecycle(later, 'submit')['workspace'], 'approve', 'approver')['workspace']
    first = h.lifecycle(first, 'submit')['workspace']
    before, revision = h.snapshot(first)['fingerprint'], input_revision(h)
    assert home_check_current(h, first)

    publication_id = h.lifecycle(later, 'publish')['publication_id']

    assert input_revision(h) == revision
    assert home_check_current(h, first)
    assert h.snapshot(first)['fingerprint'] == before == first['submitted_fingerprint']
    assert 'resubmit' not in attention(h, 'coordinator')
    assert h.lifecycle(first, 'approve', 'approver')['workspace']['status'] == 'approved'
    rows = ledger(h, publication_id=publication_id)
    assert (h.seed['people'][0], None, 'duties', date(2027, 2, 9), 1.0, None) in rows

    revision = input_revision(h)
    with transaction(h.app.state.engine, write=True) as db:
        assert fairness.rebuild(db, db.get(m.Publication, publication_id)) == len(rows)
    assert input_revision(h) == revision + 1


@pytest.mark.parametrize('database', DATABASES)
def test_a_publication_inside_the_snapshot_window_invalidates_its_reader(database, request):
    h = request.getfixturevalue(database)
    first = month(h, 'First month', '2026-10-01', '2026-11-01', '2026-10-05')
    later = month(h, 'Next month', '2026-11-01', '2026-12-01', '2026-11-09')
    later = h.lifecycle(h.lifecycle(later, 'submit')['workspace'], 'approve', 'approver')['workspace']
    first = h.lifecycle(first, 'submit')['workspace']
    before, revision = h.snapshot(first)['fingerprint'], input_revision(h)
    assert home_check_current(h, first)

    h.lifecycle(later, 'publish')

    assert input_revision(h) == revision + 1
    assert not home_check_current(h, first)
    assert h.snapshot(first)['fingerprint'] != before
    assert 'resubmit' in attention(h, 'coordinator')
    refused = h.lifecycle(first, 'approve', 'approver', status=409)
    assert refused['error']['code'] == 'STALE_INPUTS'


def test_a_publication_inside_the_duty_run_window_invalidates_its_reader(h):
    h.policy({'kind': 'rest_after_duty_run', 'assignment_type_ids': [h.seed['type']],
              'run_days': 31, 'hours': 168})
    reader = month(h, 'Earlier reader', '2026-10-01', '2026-11-01', '2026-10-05')
    later = month(h, 'Later duties', '2026-12-07', '2026-12-14', '2026-12-07')
    later = h.lifecycle(h.lifecycle(later, 'submit')['workspace'], 'approve', 'approver')['workspace']
    reader = h.lifecycle(reader, 'submit')['workspace']
    revision = input_revision(h)
    assert home_check_current(h, reader)

    h.lifecycle(later, 'publish')

    assert input_revision(h) == revision + 1
    assert not home_check_current(h, reader)
    assert any(shift['workspace_id'] == later['id'] for shift in h.snapshot(reader)['shifts'])


@pytest.mark.parametrize('database', DATABASES)
@pytest.mark.parametrize('source', ['department-rule', 'person-workload', 'overtime-cap'])
def test_a_publication_outside_the_schedule_window_can_change_a_quota(database, request, source):
    h = request.getfixturevalue(database)
    dates = {'starts_on': '2026-10-01', 'ends_on': '2027-03-01'}
    if source == 'department-rule':
        quota(h, **dates)
    else:
        value = workload(h, maximum=3)
        line = {'id': value['line']['id'], **dates}
        if source == 'person-workload':
            line.update(numbers=value['line']['numbers'], settings={'block_quota': {'metric': 'duties', **dates}})
            value['line'] = line
            fact = h.command('coordinator', 'person.workload.propose', value)['fact']
        else:
            value.update(kind='overtime_offer', catalogue_id='overtime_offers', overtime_duty_cap=3,
                         line={**line, 'numbers': {'apply': {'level': 'medium'}}})
            fact = h.command('coordinator', 'person.overtime.propose', value)['fact']
        assert decide(h, fact)['fact']['status'] == 'active'

    first = month(h, 'First month', '2026-10-01', '2026-11-01', '2026-10-05')
    later = month(h, 'Later month', '2027-02-01', '2027-03-01', '2027-02-09')
    later = h.lifecycle(h.lifecycle(later, 'submit')['workspace'], 'approve', 'approver')['workspace']
    first = h.lifecycle(first, 'submit')['workspace']
    before, revision = h.snapshot(first), input_revision(h)
    assert home_check_current(h, first)

    h.lifecycle(later, 'publish')

    after = h.snapshot(first)
    assert input_revision(h) == revision + 1
    assert not home_check_current(h, first)
    assert after['fingerprint'] != before['fingerprint']
    assert {row['workspace_id'] for row in before['shifts']} == {first['id']}
    assert {row['workspace_id'] for row in after['shifts']} == {first['id'], later['id']}
    if source == 'person-workload':
        for snapshot, actual in [(before, 1), (after, 2)]:
            [count] = evaluate(snapshot)['quota_report']['rows']
            assert count['actual'] == actual
    refused = h.lifecycle(first, 'approve', 'approver', status=409)
    assert refused['error']['code'] == 'STALE_INPUTS'


@pytest.mark.parametrize('database', DATABASES)
def test_publication_outside_the_schedule_window_can_reach_a_frozen_wish_budget(database, request):
    h = request.getfixturevalue(database)
    configure(h, wish_period='quarter', wish_budget_points=10)
    first = month(h, 'First month', '2026-10-01', '2026-11-01', '2026-10-05')
    configure(h, wish_period='month', wish_budget_points=10)
    later = month(h, 'Last week of the quarter', '2026-12-20', '2026-12-27', '2026-12-21')
    later = h.lifecycle(h.lifecycle(later, 'submit')['workspace'], 'approve', 'approver')['workspace']
    first = h.lifecycle(first, 'submit')['workspace']
    before, revision = h.snapshot(first), input_revision(h)
    assert before['generation_options']['scoring']['wish_period'] == 'quarter'
    assert home_check_current(h, first)

    h.lifecycle(later, 'publish')

    assert input_revision(h) == revision + 1
    assert not home_check_current(h, first)


@pytest.mark.parametrize('database', DATABASES)
@pytest.mark.parametrize('wishes', [False, True], ids=['fairness-history', 'wish-debt'])
def test_an_earlier_publication_invalidates_a_later_check_that_reads_history(database, request, wishes):
    h = request.getfixturevalue(database)
    if wishes:
        wish(h, '2026-10-05', points=4)
        wish(h, '2027-02-09', points=2)
    first = month(h, 'First month', '2026-10-01', '2026-11-01', '2026-10-05')
    later = month(h, 'Later month', '2027-02-01', '2027-03-01', '2027-02-09')
    first = h.lifecycle(h.lifecycle(first, 'submit')['workspace'], 'approve', 'approver')['workspace']
    later = h.lifecycle(later, 'submit')['workspace']
    before, revision = h.snapshot(later), input_revision(h)
    assert home_check_current(h, later)

    h.lifecycle(first, 'publish')

    after = h.snapshot(later)
    assert input_revision(h) == revision + 1
    assert not home_check_current(h, later)
    assert after['fingerprint'] != before['fingerprint']
    assert {row['workspace_id'] for row in after['shifts']} == {later['id']}
    if wishes:
        assert [w['multiplier'] for w in before['wishes']] == [1.0]
        assert [w['multiplier'] for w in after['wishes']] == [1.4]
    else:
        assert before['fairness_history_start'] == '2027-02-01'
        assert after['fairness_history_start'] == '2026-10-01'


@pytest.mark.parametrize('database', DATABASES)
@pytest.mark.parametrize('nearby', [True, False], ids=['nearby', 'outside-reach'])
def test_publication_considers_a_reader_in_a_sibling_department(database, request, monkeypatch, nearby):
    h = request.getfixturevalue(database)
    sibling = create_sibling_department(h)
    role = 'sibling_coordinator'
    identity(h, role, ['coordinator'], department=sibling['id'])
    start, end = ('2026-10-01', '2026-11-01') if nearby else ('2028-10-01', '2028-11-01')
    reader = h.command(role, 'workspace.create', {
        'name': 'Sibling reader', 'starts_on': start, 'ends_on': end,
    })['workspace']
    publication = month(h, 'Publishing rota', '2026-11-01', '2026-12-01', '2026-11-09')
    publication = h.lifecycle(h.lifecycle(publication, 'submit')['workspace'], 'approve', 'approver')['workspace']
    revision = input_revision(h)
    seen_starts = set()
    snapshot_window = snapshots.snapshot_window

    def remember_window(workspace, zone, **options):
        seen_starts.add(workspace.starts_on)
        return snapshot_window(workspace, zone, **options)

    monkeypatch.setattr(snapshots, 'snapshot_window', remember_window)
    h.lifecycle(publication, 'publish')

    assert input_revision(h) == revision + int(nearby)
    if not nearby:
        assert date.fromisoformat(start) not in seen_starts
    h.get('coordinator', '/api/workspaces/' + reader['id'], status=404)


@pytest.mark.parametrize('database', DATABASES)
@pytest.mark.parametrize('visibility', ['archived', 'private'])
def test_publication_invalidates_a_hidden_nearby_reader(database, request, visibility):
    h = request.getfixturevalue(database)
    if visibility == 'archived':
        reader = h.workspace('Archived reader', '2026-10-01', '2026-11-01')
        assert h.lifecycle(reader, 'archive')['workspace']['archived_at']
    else:
        role = 'other_coordinator'
        identity(h, role, ['coordinator'])
        reader = h.command(role, 'workspace.create', {
            'name': 'Private reader', 'starts_on': '2026-10-01', 'ends_on': '2026-11-01',
            'visibility': 'private', 'purpose': 'sandbox',
        })['workspace']
        h.get('coordinator', '/api/workspaces/' + reader['id'], status=404)
    publication = month(h, 'Publishing rota', '2026-11-01', '2026-12-01', '2026-11-09')
    publication = h.lifecycle(h.lifecycle(publication, 'submit')['workspace'], 'approve', 'approver')['workspace']
    revision = input_revision(h)

    h.lifecycle(publication, 'publish')

    assert input_revision(h) == revision + 1


@pytest.mark.parametrize('database', DATABASES)
@pytest.mark.parametrize('source', ['history', 'proposal'])
def test_publication_checks_quota_reach_for_retained_versions_and_proposals(database, request, source):
    h = request.getfixturevalue(database)
    dates = {'starts_on': '2026-10-01', 'ends_on': '2027-03-01'}
    if source == 'history':
        active = quota(h, **dates)
        with transaction(h.app.state.engine, write=True) as db:
            # Keep the historical quota as the only quota version of this rule.
            row = db.get(m.Policy, active['id'])
            row.kind = 'min_rest'
            row.definition = {**row.definition, 'rule': {'kind': 'min_rest', 'hours': 11}}
    else:
        # Seed only the proposal row so rule history cannot also trigger invalidation.
        with transaction(h.app.state.engine, write=True) as db:
            db.add(m.Policy(department_id=h.seed['department_id'], name='Quota proposal',
                kind='block_quota', status='proposed', starts_on=date.fromisoformat(dates['starts_on']),
                created_by=h.seed['identities']['coordinator'], owner='Coordinator', source='Synthetic proposal',
                definition={'rule': quota_rule(**dates), 'scope': {'person_id': h.seed['people'][0]},
                            'severity': 'mandatory', 'exception_allowed': False}))
    reader = month(h, 'Earlier reader', '2026-10-01', '2026-11-01', '2026-10-05')
    publication = month(h, 'Publishing rota', '2027-02-01', '2027-03-01', '2027-02-09')
    publication = h.lifecycle(h.lifecycle(publication, 'submit')['workspace'], 'approve', 'approver')['workspace']
    reader = h.lifecycle(reader, 'submit')['workspace']
    revision = input_revision(h)
    assert home_check_current(h, reader)

    h.lifecycle(publication, 'publish')

    assert input_revision(h) == revision + 1
    assert not home_check_current(h, reader)


@pytest.mark.parametrize('database', DATABASES)
@pytest.mark.parametrize('has_baseline', [False, True], ids=['legacy', 'captured'])
def test_publication_checks_for_a_nearby_readers_baseline(database, request, has_baseline):
    h = request.getfixturevalue(database)
    configure(h, wish_period='month', wish_budget_points=10)
    if has_baseline:
        h.workspace('Reader with a baseline', '2026-10-04', '2026-10-11')
    else:
        with transaction(h.app.state.engine, write=True) as db:
            actor = h.seed['identities']['coordinator']
            db.add(m.Workspace(department_id=h.seed['department_id'], name='Legacy reader',
                starts_on=date(2026, 10, 4), ends_on=date(2026, 10, 11), created_by=actor, last_edited_by=actor))
    # Outside the snapshot window and monthly budget, but within the maximum wish-budget reach.
    publication = month(h, 'Publishing rota', '2026-12-01', '2027-01-01', '2026-12-07')
    publication = h.lifecycle(h.lifecycle(publication, 'submit')['workspace'], 'approve', 'approver')['workspace']
    revision = input_revision(h)

    h.lifecycle(publication, 'publish')

    assert input_revision(h) == revision + int(not has_baseline)


@pytest.mark.parametrize('database', DATABASES)
def test_failed_isolated_publication_clears_the_skip_flag(database, request, monkeypatch):
    h = request.getfixturevalue(database)
    publication = month(h, 'Publishing rota', '2026-11-01', '2026-12-01', '2026-11-09')
    publication = h.lifecycle(h.lifecycle(publication, 'submit')['workspace'], 'approve', 'approver')['workspace']
    revision = input_revision(h)
    failed = []

    def refuse_ledger(db, issued, *args, **kwargs):
        assert db.info['_isolated_publication'] == (issued.id, publication['id'])
        failed.append((db, issued.id))
        raise Problem(409, 'PUBLICATION_TEST_FAILURE', 'Synthetic publication failure')

    with monkeypatch.context() as patch:
        patch.setattr(fairness, 'on_publish', refuse_ledger)
        error = h.lifecycle(publication, 'publish', status=409)['error']
        assert error['code'] == 'PUBLICATION_TEST_FAILURE'

    [(session, publication_id)] = failed
    assert '_isolated_publication' not in session.info
    assert input_revision(h) == revision
    assert h.detail(publication)['workspace']['status'] == 'approved'
    h.get('coordinator', '/api/publications/' + publication_id, status=404)
    h.lifecycle(publication, 'publish')
    assert input_revision(h) == revision


WIDE = {'starts_on': '2026-10-01', 'ends_on': '2028-03-01'}  # 517 days, wider than authoring allows
SHAPES = {
    'block': {'rule': WIDE},
    'rolling-window': {'rule': {'window_days': 500, 'repeat': True, 'ends_on': None}},
    'fixed-window': {'rule': {'window_days': 500, 'window_alignment': 'fixed', 'repeat': True, 'ends_on': None}},
    'person-line': {'per_person': [{'person_id': None, 'amount': 1, **WIDE}]},
    'history': {'history': True, 'rule': WIDE},
}
MALFORMED = {
    'unbounded': {'ends_on': None},
    'not-a-date': {'ends_on': 'not-a-date'},
    'text-window': {'window_days': '500', 'repeat': True, 'ends_on': None},
    'overflowing-window': {'window_days': 10 ** 12, 'repeat': True, 'ends_on': None},
}


def widen(engine, policy_id, *, rule=None, **changes):
    """Change a stored quota with plain SQL, past the authoring bound on its width and without stamping inputs."""
    table = m.Policy.__table__
    with transaction(engine, write=True) as db:
        definition = db.scalar(select(table.c.definition).where(table.c.id == policy_id))
        definition = {**definition, 'rule': {**definition['rule'], **(rule or {})}, **changes}
        db.execute(update(table).where(table.c.id == policy_id).values(definition=definition))


def stored_quota(h, shape):
    policy = quota(h, amount=1)
    options = dict(shape)
    if 'per_person' in options:
        options['per_person'] = [{**row, 'person_id': h.seed['people'][0]} for row in options['per_person']]
    if not options.pop('history', False):
        widen(h.app.state.engine, policy['id'], **options)
        return policy
    with transaction(h.app.state.engine, write=True) as db:
        # Recorded versions are immutable: retain a wider later version, then make the live rule no quota at all.
        latest = db.query(m.DefinitionHistory).filter_by(kind='policy', object_id=policy['id']).order_by(
            m.DefinitionHistory.object_revision.desc()).first()
        definition = latest.snapshot['definition']
        db.add(m.DefinitionHistory(department_id=latest.department_id, kind='policy', object_id=policy['id'],
            object_revision=latest.object_revision + 1, actor_id=latest.actor_id, reason='Synthetic import',
            snapshot={**latest.snapshot, 'definition': {**definition, 'rule': {**definition['rule'], **options['rule']}}}))
        row = db.get(m.Policy, policy['id'])
        row.kind = 'min_rest'
        row.definition = {**row.definition, 'rule': {'kind': 'min_rest', 'hours': 11}}
    return policy


@pytest.mark.parametrize('database', DATABASES)
@pytest.mark.parametrize('status', ['submitted', 'approved'])
def test_review_health_requires_current_check_evidence_after_publication(database, request, status):
    from apps.api.services.read_projection_warming import warm_all

    h = request.getfixturevalue(database)
    stored_quota(h, SHAPES['history'])
    reader = month(h, 'First month', '2026-10-01', '2026-11-01', '2026-10-05')
    later = month(h, 'Later month', '2028-02-01', '2028-03-01', '2028-02-09')
    later = h.lifecycle(h.lifecycle(later, 'submit')['workspace'], 'approve', 'approver')['workspace']
    reader = h.lifecycle(reader, 'submit')['workspace']
    if status == 'approved':
        reader = h.lifecycle(reader, 'approve', 'approver')['workspace']
    engine, client = h.app.state.engine, h.client('coordinator')
    saved = h.snapshot(reader)['fingerprint']

    def check(fresh, previous=None):
        response = client.get('/api/workspaces', headers={'If-None-Match': previous} if previous else {})
        assert response.status_code == 200
        row = next(w for w in response.json()['workspaces'] if w['id'] == reader['id'])
        assert row['status'] == status and not row['outdated']
        assert row['health']['checked'] and row['health']['fresh'] is fresh
        assert home_check_current(h, reader) is fresh
        tag = response.headers['etag']
        assert client.get('/api/workspaces', headers={'If-None-Match': tag}).status_code == 304
        return tag

    assert warm_all(engine) > 0
    before = check(True)
    h.lifecycle(later, 'publish')
    # A retained quota prevents isolation but is absent from this reader's evaluation.
    assert h.snapshot(reader)['fingerprint'] == saved
    cold = check(False, before)
    check(False)  # Reading review status alone must not renew the saved check.
    assert warm_all(engine) > 0
    check(True, cold)
    with transaction(engine) as db:
        assert db.get(m.Workspace, reader['id']).validation['fingerprint'] == saved


@pytest.mark.parametrize('database', DATABASES)
@pytest.mark.parametrize('shape', SHAPES)
def test_a_publication_inside_a_stored_over_limit_quota_invalidates_its_reader(database, request, shape):
    h = request.getfixturevalue(database)
    stored_quota(h, SHAPES[shape])
    first = month(h, 'First month', '2026-10-01', '2026-11-01', '2026-10-05')
    # 457 days after the reader: beyond any authored quota, inside the stored one.
    later = month(h, 'Later month', '2028-02-01', '2028-03-01', '2028-02-09')
    later = h.lifecycle(h.lifecycle(later, 'submit')['workspace'], 'approve', 'approver')['workspace']
    first = h.lifecycle(first, 'submit')['workspace']
    before, revision = h.snapshot(first), input_revision(h)
    assert home_check_current(h, first)

    h.lifecycle(later, 'publish')

    assert input_revision(h) == revision + 1
    assert not home_check_current(h, first)
    if shape == 'history':
        return  # A retained version is not this reader's input; the stamp only refuses to prove isolation.
    refused = h.lifecycle(first, 'approve', 'approver', status=409)
    assert refused['error']['code'] == 'STALE_INPUTS'
    if shape == 'block':
        after = h.snapshot(first)
        assert after['fingerprint'] != before['fingerprint']
        assert {row['workspace_id'] for row in after['shifts']} == {first['id'], later['id']}
        for snapshot, actual in [(before, 1), (after, 2)]:
            [count] = evaluate(snapshot)['quota_report']['rows']
            assert count['actual'] == actual
        assert 'QUOTA_ABOVE_MAXIMUM' in {f['code'] for f in evaluate(after)['findings'] if f['severity'] == 'error'}


@pytest.mark.parametrize('database', DATABASES)
@pytest.mark.parametrize('malformed', MALFORMED)
def test_a_stored_quota_without_a_provable_width_keeps_publications_unisolated(database, request, malformed):
    h = request.getfixturevalue(database)
    # In a sibling department, so the publishing rota's own check does not read the malformed rule.
    sibling = create_sibling_department(h)
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.Policy(department_id=sibling['id'], name='Stored quota', kind='block_quota', status='active',
            starts_on=date(2026, 10, 1), created_by=h.seed['identities']['coordinator'], owner='Coordinator',
            source='Synthetic import', definition={'rule': quota_rule(amount=1, **MALFORMED[malformed]),
                'scope': {}, 'severity': 'mandatory', 'exception_allowed': False}))
    later = month(h, 'Later month', '2028-02-01', '2028-03-01', '2028-02-09')
    later = h.lifecycle(h.lifecycle(later, 'submit')['workspace'], 'approve', 'approver')['workspace']
    revision = input_revision(h)

    h.lifecycle(later, 'publish')

    assert input_revision(h) == revision + 1


@pytest.mark.parametrize('database', DATABASES)
def test_a_publication_beyond_a_stored_quota_width_stays_isolated(database, request):
    h = request.getfixturevalue(database)
    stored_quota(h, SHAPES['block'])
    first = month(h, 'First month', '2026-10-01', '2026-11-01', '2026-10-05')
    later = month(h, 'Distant month', '2029-10-01', '2029-11-01', '2029-10-09')
    later = h.lifecycle(h.lifecycle(later, 'submit')['workspace'], 'approve', 'approver')['workspace']
    first = h.lifecycle(first, 'submit')['workspace']
    revision = input_revision(h)

    h.lifecycle(later, 'publish')

    assert input_revision(h) == revision
    assert home_check_current(h, first)


def test_another_organisations_stored_quotas_do_not_reach_a_publication(tenants):
    h, owner, other, _ = tenants
    with transaction(owner, write=True) as db:
        actor = next(iter(other['identities'].values()))
        for ends_on in (WIDE['ends_on'], None):
            db.add(m.Policy(department_id=other['department_id'], name='Stored quota', kind='block_quota',
                status='active', starts_on=date(2026, 10, 1), created_by=actor, owner='Coordinator',
                source='Synthetic import', definition={
                    'rule': quota_rule(amount=1, starts_on=WIDE['starts_on'], ends_on=ends_on),
                    'scope': {'person_id': other['people'][0]}, 'severity': 'mandatory', 'exception_allowed': False}))
        db.add(m.Workspace(department_id=other['department_id'], name='Other reader',
            starts_on=date(2026, 10, 1), ends_on=date(2026, 11, 1), created_by=actor, last_edited_by=actor))

    def revisions():
        with transaction(owner) as db:
            return tuple(db.get(m.Organisation, ident).input_revision
                         for ident in (h.seed['organisation_id'], other['organisation_id']))

    first = month(h, 'First month', '2026-10-01', '2026-11-01', '2026-10-05')
    later = month(h, 'Later month', '2027-02-01', '2027-03-01', '2027-02-09')
    later = h.lifecycle(h.lifecycle(later, 'submit')['workspace'], 'approve', 'approver')['workspace']
    first = h.lifecycle(first, 'submit')['workspace']
    before = revisions()

    h.lifecycle(later, 'publish')

    assert revisions() == before
    assert home_check_current(h, first)


def test_stored_quota_reach_reads_the_evaluated_period_without_changing_it():
    week = quota_rule(starts_on='2000-01-01', ends_on=None, repeat=True, window_alignment='calendar_week')
    cases = [
        ({'rule': quota_rule()}, 31),
        ({'rule': quota_rule(**WIDE)}, 517),
        ({'rule': week}, 7),
        ({'rule': {**week, 'window_alignment': 'calendar_month'}}, 31),
        ({'rule': quota_rule(repeat=True, ends_on=None, window_days=500)}, 500),
        ({'rule': quota_rule(repeat=True, ends_on=None, window_days=28, window_alignment='fixed')}, 28),
        ({'rule': quota_rule(comparison='target', prorate_department_days=True, **WIDE)}, 517),
        ({'rule': quota_rule(), 'per_person': [{'person_id': 'p', 'amount': 1, **WIDE}]}, 517),
        ({'rule': quota_rule(), 'per_person': [{'person_id': 'p', 'settings': {'window_days': 400, 'repeat': True}}]}, 400),
        ({'rule': quota_rule(ends_on=None)}, None),
        ({'rule': quota_rule(ends_on='not-a-date')}, None),
        ({'rule': quota_rule(ends_on='2026-10-01')}, None),
        ({'rule': quota_rule(repeat=True, ends_on=None, window_days='500')}, None),
        ({'rule': quota_rule(repeat=True, ends_on=None, window_days=True)}, None),
        ({'rule': quota_rule(repeat=True, ends_on=None, window_alignment='fixed')}, None),
        ({'rule': quota_rule(), 'per_person': [{'person_id': 'p', 'ends_on': 'not-a-date'}]}, None),
        ({'rule': quota_rule(), 'per_person': 'p'}, None),
        ({'rule': None}, None),
        (None, None),
    ]
    for definition, days in cases:
        before = copy.deepcopy(definition)
        assert stored_quota_reach_days(definition) == days, definition
        assert definition == before


@pytest.mark.parametrize('database', DATABASES)
@pytest.mark.parametrize('wide', ['block', 'window'])
def test_a_converted_quota_line_stored_past_its_bounds_never_checks_a_reader(database, request, wide):
    """A converted quota with a person row is read through its bound catalogue line. Stored past the authoring bound,
    the line was read as a 517-day block or a 500-day window: a reader rota 457 days before a later one captured it and
    its check stayed current, beyond the 366 days isolation reaches. The line is refused instead of read."""
    from tests.test_rule_catalogue_v2_api import proposed
    h = request.getfixturevalue(database)
    shape = {'window_days': 28, 'repeat': True} if wide == 'window' else {}
    proposal = h.command('coordinator', 'policy.create', {'name': 'Synthetic quota', 'owner': 'Test policy owner',
        'source': 'Constructed fixture', 'starts_on': '2020-01-01', 'definition': {
            'rule': quota_rule(amount=1, **shape), 'scope': {}, 'severity': 'mandatory', 'exception_allowed': False,
            'per_person': [{'person_id': h.seed['people'][0], 'amount': 1}]}})['record']
    h.command('approver', 'policy.activate', {'reason': 'Independent synthetic review'}, proposal['id'], proposal['revision'])
    change = proposed(h)
    h.command('approver', 'rule.catalogue.activate', {'reason': 'Independent conversion review'}, change['id'], change['revision'])
    later = month(h, 'Later month', '2028-02-01', '2028-03-01', '2028-02-09')
    later = h.lifecycle(h.lifecycle(later, 'submit')['workspace'], 'approve', 'approver')['workspace']
    table = m.Policy.__table__
    with transaction(h.app.state.engine, write=True) as db:
        [(ident, definition)] = db.execute(select(table.c.id, table.c.definition).where(
            table.c.status == 'active', table.c.definition['rule']['id'].as_string() == 'workload_limit')).all()
        definition['rule']['lines'][0]['settings']['block_quota'].update(
            WIDE if wide == 'block' else {'window_days': 500})
        db.execute(update(table).where(table.c.id == ident).values(definition=definition))
    revision = input_revision(h)

    refused = h.command('coordinator', 'workspace.create', {'name': 'First month', 'starts_on': '2026-10-01',
                                                            'ends_on': '2026-11-01', 'base_publication_id': None}, status=422)

    assert refused['error']['code'] == 'SCHEMA_INVALID' and '366' in refused['error']['details'][0]['message']
    rows = h.get('coordinator', '/api/home/rotas?start=2026-10-01&end=2026-11-01')['workspaces']
    assert 'First month' not in {row['name'] for row in rows}
    assert h.lifecycle(later, 'publish', status=422)['error']['code'] == 'SCHEMA_INVALID'
    assert input_revision(h) == revision
