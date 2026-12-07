"""Publication advances check currency when another rota reads its inputs."""
from datetime import date

import pytest

from apps.api import models as m, snapshots
from apps.api.db import transaction
from apps.api.errors import Problem
from apps.api.services import fairness
from packages.domain.validation import evaluate
from tests.governance_support import identity
from tests.test_block_quotas import quota, rule as quota_rule
from tests.test_fairness import ledger
from tests.test_later_month_submit_currency import DATABASES, attention, input_revision, month
from tests.test_organisation_isolation import create_sibling_department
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
