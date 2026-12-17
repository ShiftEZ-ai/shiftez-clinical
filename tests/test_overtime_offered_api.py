"""Offered-hour projections share the domain basis across insights, workload and exports."""
import csv
import copy
import io
import uuid
from datetime import date, timedelta

import pytest
from sqlalchemy import event, select

from apps.api import models as m
from apps.api.auth import authenticate
from apps.api.db import transaction
from apps.api.services.fairness import department_data
from apps.api.snapshots import scheduling_inputs
from packages.domain.fairness import balance_goals, goal_identity, goal_report, offered_amounts
from packages.domain.generation import overtime_cap_ids
from packages.domain.time import aware
from tests.test_scheduling_facts_api import decide


def offer(h, person, first, last, start, end, previous=None, required_policy_ids=()):
    settings = {'volunteer_required': False}
    if required_policy_ids:
        settings['required_policy_ids'] = list(required_policy_ids)
    row = h.command('coordinator', 'person.overtime.propose', {
        'kind': 'overtime_offer', 'person_id': person, 'catalogue_id': 'overtime_offers',
        'line': {'id': previous['data']['line']['id'] if previous else str(uuid.uuid4()),
                 'starts_on': first, 'ends_on': last, 'start_time': start, 'end_time': end,
                 'numbers': {'apply': {'value': None, 'level': 'medium'}},
                 'settings': {'allocation_overtime': settings}},
        **({'replaces_id': previous['id'], 'expected_revision': previous['revision']} if previous else {}),
        'reason': 'Synthetic dated overtime offer'})['fact']
    return decide(h, row)['fact']


def absence(h, person, start, end, **extra):
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.Availability(department_id=h.seed['department_id'], person_id=person,
            start=aware(start), end=aware(end), kind='recorded_leave',
            private_reason='Synthetic absence', recorded_by=h.seed['identities']['coordinator'], **extra))


def test_workload_limit_version_keeps_offer_pinned_to_the_previous_catalogue_policy(h):
    from tests.test_rule_catalogue_v2_api import proposed

    person = h.seed['people'][0]
    h.policy({'kind': 'block_quota', 'starts_on': '2026-10-01', 'ends_on': '2026-11-01',
              'metric': 'scheduled_hours', 'comparison': 'maximum', 'amount': 40})
    conversion = proposed(h)
    h.command('approver', 'rule.catalogue.activate', {'reason': 'Independent conversion review'},
              conversion['id'], conversion['revision'])
    with transaction(h.app.state.engine) as db:
        current = next(row for row in db.scalars(select(m.Policy))
                       if row.status == 'active' and row.definition['rule'].get('id') == 'workload_limit')
        current_id, current_revision = current.id, current.revision
        lines = copy.deepcopy(current.definition['rule']['lines'])
    offer(h, person, '2026-10-04', '2026-10-05', '08:00', '16:00', required_policy_ids=[current_id])
    lines[0]['numbers']['max']['value'] = 8
    proposal = h.command('coordinator', 'rule.propose', {
        'catalogue_id': 'workload_limit', 'catalogue_version': 2,
        'expected_policy_id': current_id, 'expected_revision': current_revision,
        'lines': lines, 'reason': 'Reviewed workload limit version'})['record']
    h.command('approver', 'policy.activate', {'reason': 'Independent workload version review'},
              proposal['id'], proposal['revision'])
    workspace = h.workspace(start='2026-10-04', end='2026-10-11')
    data = h.snapshot(workspace)
    assert data['source_bindings']
    required_id = next(f for f in data['scheduling_facts'] if f['kind'] == 'overtime_offer')['data']['line']['settings']['allocation_overtime']['required_policy_ids'][0]
    assert required_id in overtime_cap_ids(data)
    assert offered_amounts(data, date(2026, 10, 4), date(2026, 10, 11), [person])[person] == 8


@pytest.mark.parametrize('metric', ['overtime_duties', 'overtime_hours'])
def test_rota_only_personal_target_does_not_break_overtime_distribution(h, metric):
    person = h.seed['people'][0]
    own = h.workspace()
    other = h.workspace(name='Another synthetic rota', start='2026-10-11', end='2026-10-18')
    spec = {'kind': 'balance_goal', 'metric': metric, 'aim': 'target', 'amount': 10,
            'period': 'custom', 'starts_on': own['starts_on'], 'ends_on': own['ends_on']}
    goal = h.policy(spec, severity='advisory', workspace_id=own['id'])
    target = h.command('coordinator', 'person.workload.propose', {
        'kind': 'target', 'person_id': person, 'catalogue_id': 'fair_share',
        'goal_ref': {'policy_id': goal['id'], 'revision': goal['revision']},
        'line': {'id': str(uuid.uuid4()), 'numbers': {'target': {'value': 7, 'level': 'medium'}},
                 'settings': {'balance_goal': {k: v for k, v in spec.items() if k not in ('kind', 'amount')}}},
        'reason': 'Synthetic personal target for one rota'})['fact']
    decide(h, target)
    offer(h, person, own['starts_on'], own['ends_on'], '08:00', '16:00')
    for workspace, expected in ((own, 56), (other, 0)):
        distribution = h.get('coordinator', '/api/fairness/distribution?metric=' + metric
                             + '&starts_on=' + workspace['starts_on'] + '&ends_on=' + workspace['ends_on'])
        if workspace == own:
            assert next(r for r in distribution['people'] if r['person_id'] == person)['overtime_offered_hours'] == expected
        else:
            assert distribution['people'] == []
    first, last = date.fromisoformat(own['starts_on']), date.fromisoformat(own['ends_on'])
    client = h.client('coordinator')
    with transaction(h.app.state.engine) as db:
        actor = authenticate(db, client.cookies['rota_session'])
        for workspace_id in (own['id'], other['id'], None):
            data = department_data(db, actor, first, last, include_offers=True, workspace_id=workspace_id)
            goals = [p for p in balance_goals(data) if p['id'] == goal['id']]
            if workspace_id == own['id']:
                [bound] = goals
                assert bound['definition']['rule']['person_amounts'] == {person: 7}
            else:
                assert not goals


def test_offer_only_distribution_qualifies_offered_people(h):
    eligible, inactive = h.seed['people'][:2]
    offer(h, eligible, '2026-10-04', '2026-10-05', '08:00', '16:00')
    offer(h, inactive, '2026-10-04', '2026-10-05', '08:00', '16:00')
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Person, inactive).active = False
    rows = h.get('coordinator', '/api/fairness/distribution?metric=overtime_hours'
                 '&starts_on=2026-10-01&ends_on=2026-11-01')['people']
    ids = {row['person_id'] for row in rows}
    assert eligible in ids and inactive not in ids


@pytest.mark.parametrize('metric,expected', [('overtime_duties', (1, 2)), ('overtime_hours', (4, 8))])
def test_dashboard_workload_and_csv_use_dated_union_less_unavailability(h, metric, expected):
    a, b, c = h.seed['people']
    offer(h, a, '2026-10-04', '2026-10-05', '08:00', '12:00')
    offer(h, a, '2026-10-04', '2026-10-05', '10:00', '14:00')
    offer(h, b, '2026-10-04', '2026-10-05', '08:00', '16:00')
    offer(h, a, '2026-11-04', '2026-11-05', '00:00', '23:00')
    start, end = '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00'
    workspace = h.shift(h.workspace(), start, end,
        people=[{'person_id': p, 'start': start, 'end': end, 'overtime': True} for p in (a, b, c)])['workspace']
    publication = h.publish(workspace)['publication_id']
    report_url = '/api/reports/' + publication
    issued = h.get('coordinator', report_url)
    assert issued['metric_version'] == 'scheduled-v3'
    absence(h, a, '2026-10-04T10:00:00+02:00', '2026-10-04T12:00:00+02:00')
    absence(h, b, '2026-10-04T08:00:00+02:00', '2026-10-04T16:00:00+02:00', counts_as_unavailable=False)
    absence(h, b, '2026-10-04T08:00:00+02:00', '2026-10-04T16:00:00+02:00', retracted=True)

    url = '/api/fairness/distribution?metric=' + metric + '&starts_on=2026-10-01&ends_on=2026-11-01'
    distribution = h.get('coordinator', url)
    rows = {row['person_id']: row for row in distribution['people']}
    assert distribution['share_by'] == 'offered'
    assert [rows[p]['overtime_offered_hours'] for p in (a, b, c)] == [4, 8, 0]
    assert [rows[p]['expected'] for p in (a, b, c)] == [*expected, 0]
    assert rows[c]['status'] == 'within'
    assert [row['person_id'] for row in h.get('staff', url)['people']] == [a]

    person = h.get('staff', '/api/people/' + a + '/workload?on=2026-10-06')
    assert all(period['totals']['overtime_offered_hours'] == 4 for period in person['periods'])
    report = h.get('coordinator', report_url)
    assert report['rows'] == issued['rows']
    assert {r['person_id']: r['overtime_offered_hours'] for r in report['rows']} == {a: 6, b: 8, c: 0}
    text = h.client('coordinator').get(report_url + '?format=csv').text
    exported = list(csv.DictReader(io.StringIO(text.split('\n', 1)[1])))
    assert {r['person_id']: float(r['overtime_offered_hours']) for r in exported} == {a: 6, b: 8, c: 0}
    own = h.get('staff', report_url)
    assert [(r['person_id'], r['overtime_offered_hours']) for r in own['rows']] == [(a, 6)]
    snapshot = h.get('staff', '/api/publications/' + publication)['snapshot']
    assert set(snapshot['overtime_offered_intervals']) == {a}


@pytest.mark.parametrize('version', ['scheduled-v1', 'scheduled-v2'])
def test_legacy_publications_keep_issued_report_rows_and_csv_columns(h, monkeypatch, version):
    from apps.api.services import planning
    from packages.domain.reports import report_csv, workload, workload_breakdown

    original = planning.publication_snapshot

    def legacy_snapshot(*args, **kwargs):
        snapshot = original(*args, **kwargs)
        snapshot['metric_version'] = version
        del snapshot['overtime_offered_intervals']
        return snapshot

    monkeypatch.setattr(planning, 'publication_snapshot', legacy_snapshot)
    person = h.seed['people'][0]
    offer(h, person, '2026-10-04', '2026-10-05', '08:00', '16:00')
    publication = h.publish(h.shift(h.workspace())['workspace'])['publication_id']
    snapshot = h.get('coordinator', '/api/publications/' + publication)['snapshot']
    for grouping in (None, 'week', 'month'):
        expected = workload_breakdown(snapshot, grouping=grouping) if grouping else workload(snapshot)
        url = '/api/reports/' + publication + ('?grouping=' + grouping if grouping else '')
        for role in ('coordinator', 'staff'):
            report = h.get(role, url)
            assert report['rows'] == expected['rows']
            assert all('overtime_offered_hours' not in row for row in report['rows'])
            csv_text = h.client(role).get(url + ('&' if grouping else '?') + 'format=csv').text
            assert csv_text.splitlines()[1:] == report_csv(expected, publication, 1).splitlines()[1:]
            assert 'overtime_offered_hours' not in csv_text


@pytest.mark.parametrize('grouping,offered_on,period_start', [
    ('week', '2026-10-20', '2026-10-18'),
    ('month', '2026-11-04', '2026-11-01'),
])
def test_grouped_reports_include_offer_only_periods_and_preserve_access(h, grouping, offered_on, period_start):
    a, b = h.seed['people'][:2]
    offer(h, a, '2026-10-04', '2026-10-05', '08:00', '16:00')
    last = (date.fromisoformat(offered_on) + timedelta(days=1)).isoformat()
    offer(h, a, offered_on, last, '08:00', '16:00')
    offer(h, b, offered_on, last, '08:00', '12:00')
    workspace = h.shift(h.workspace(start='2026-10-01', end='2026-12-01'), people=[a, b])['workspace']
    publication = h.publish(workspace)['publication_id']
    url = '/api/reports/' + publication
    measures = ('assignments', 'scheduled_hours', 'workload_credit', 'training_credit',
                'planned_overtime_assignments', 'planned_overtime_hours', 'reserved_hours', 'off_cover_hours', 'lead_turns')
    for role, query, expected in (('coordinator', '?', {a: 16, b: 4}),
                                  ('coordinator', '?person_id=' + a + '&', {a: 16}),
                                  ('staff', '?', {a: 16})):
        total = h.get(role, url + query)
        report = h.get(role, url + query + 'grouping=' + grouping)
        assert {r['person_id']: r['overtime_offered_hours'] for r in total['rows']} == expected
        assert set(r['person_id'] for r in report['rows']) == set(expected)
        assert {pid: sum(r['overtime_offered_hours'] for r in report['rows'] if r['person_id'] == pid)
                for pid in expected} == expected
        offer_only = [r for r in report['rows'] if r['period_start'] == period_start]
        assert {r['person_id']: r['overtime_offered_hours'] for r in offer_only} == {
            pid: 8 if pid == a else 4 for pid in expected}
        assert all(r[key] == 0 for r in offer_only for key in measures)
        response = h.client(role).get(url + query + 'grouping=' + grouping + '&format=csv')
        assert response.status_code == 200
        exported = list(csv.DictReader(io.StringIO(response.text.split('\n', 1)[1])))
        assert {pid: sum(float(r['overtime_offered_hours']) for r in exported if r['person_id'] == pid)
                for pid in expected} == expected
        assert set(r['person_id'] for r in exported) == set(expected)
        assert [(r['period_start'], r['person_id'], float(r['overtime_offered_hours'])) for r in exported] == [
            (r['period_start'], r['person_id'], r['overtime_offered_hours']) for r in report['rows']]
        assert all(float(r[key]) == 0 for r in exported if r['period_start'] == period_start for key in measures)
    h.get('staff', url + '?grouping=' + grouping + '&person_id=' + b, status=403)
    assert h.client('staff').get(url + '?grouping=' + grouping + '&person_id=' + b + '&format=csv').status_code == 403


def test_grouped_exports_clip_offers_at_each_month_boundary(h):
    person = h.seed['people'][0]
    offer(h, person, '2026-10-31', '2026-11-01', '20:00', '04:00')
    workspace = h.shift(h.workspace(start='2026-10-31', end='2026-11-02'),
        '2026-10-31T22:00:00+02:00', '2026-11-01T02:00:00+02:00', people=[person])['workspace']
    publication = h.publish(workspace)['publication_id']
    report = h.get('staff', '/api/reports/' + publication + '?grouping=month')
    # The shared overnight recurrence includes 00-04 and 20-24 on the one valid date.
    assert [r['overtime_offered_hours'] for r in report['rows']] == [8, 0]
    absence(h, person, '2026-10-31T20:00:00+02:00', '2026-11-01T04:00:00+02:00')
    assert h.get('staff', '/api/reports/' + publication + '?grouping=month')['rows'] == report['rows']


def test_replaced_publication_reports_clip_offers_to_in_force_days(h):
    person = h.seed['people'][0]
    for first, last in [('2026-10-04', '2026-10-05'), ('2026-10-20', '2026-10-21')]:
        offer(h, person, first, last, '08:00', '16:00')
    workspace = h.shift(h.workspace(start='2026-10-01', end='2026-11-01'), people=[person])['workspace']
    publication = h.publish(workspace)['publication_id']
    url = '/api/reports/' + publication
    assert h.get('staff', url)['rows'][0]['overtime_offered_hours'] == 16
    with transaction(h.app.state.engine) as db:
        snapshot = db.get(m.Publication, publication).snapshot
    replacement = h.command('coordinator', 'workspace.create', {
        'name': 'Synthetic replacement', 'starts_on': '2026-10-15', 'ends_on': '2026-11-01',
        'replaces_publication_id': publication})['workspace']
    replacement = h.shift(replacement, '2026-10-20T08:00:00+02:00', '2026-10-20T12:00:00+02:00',
                          people=[person])['workspace']
    h.publish(replacement)
    for query in ('', '?grouping=month'):
        report = h.get('staff', url + query)
        assert [(r['person_id'], r['overtime_offered_hours']) for r in report['rows']] == [(person, 8)]
        response = h.client('staff').get(url + query + ('&' if query else '?') + 'format=csv')
        assert response.status_code == 200
        rows = list(csv.DictReader(io.StringIO(response.text.split('\n', 1)[1])))
        assert [(r['person_id'], float(r['overtime_offered_hours'])) for r in rows] == [(person, 8)]
    with transaction(h.app.state.engine) as db:
        stored = db.get(m.Publication, publication)
        assert stored.effective_until == date(2026, 10, 15)
        assert stored.snapshot == snapshot


def test_quarter_history_reads_past_offers_and_past_leave_outside_neighbour_window(h):
    a, b, _ = h.seed['people']
    offer(h, a, '2026-10-04', '2026-10-05', '08:00', '16:00')
    offer(h, b, '2026-10-04', '2026-10-05', '08:00', '12:00')
    offer(h, a, '2026-12-15', '2026-12-16', '08:00', '10:00')
    offer(h, b, '2026-12-15', '2026-12-16', '08:00', '18:00')
    absence(h, a, '2026-10-04T10:00:00+02:00', '2026-10-04T12:00:00+02:00')
    policy = h.policy({'kind': 'balance_goal', 'metric': 'overtime_duties', 'aim': 'equal_share',
                       'period': 'quarter', 'share_by': 'offered'}, scope={'person_ids': [a, b]}, severity='advisory')
    workspace = h.workspace(start='2026-12-14', end='2026-12-21')
    # A matching duty establishes the goal's eligible audience without adding overtime work.
    workspace = h.shift(workspace, '2026-12-15T08:00:00+02:00',
                        '2026-12-15T12:00:00+02:00', people=[])['workspace']
    data = h.snapshot(workspace)
    goal = next(p for p in balance_goals(data) if p['id'] == policy['id'])
    historical = data['fairness_history'][goal_identity(goal)]['people']
    assert {p: historical[p]['offered'] for p in (a, b)} == {a: 6, b: 4}
    report = goal_report(data, goal)
    assert {r['person_id']: r['overtime_offered_hours'] for r in report['people']} == {a: 8, b: 14}
    dashboard = h.get('coordinator', '/api/fairness/goals?workspace_id=' + workspace['id'])
    goal = next(g for g in dashboard['goals'] if g['policy_id'] == policy['id'])
    assert {r['person_id']: r['overtime_offered_hours'] for r in goal['people']} == {a: 8, b: 14}


def test_replaced_offer_keeps_its_old_validity_for_quarter_history_and_exports(h):
    person = h.seed['people'][0]
    old = offer(h, person, '2026-10-04', '2026-10-05', '08:00', '16:00')
    publication = h.publish(h.shift(h.workspace(), people=[person])['workspace'])['publication_id']
    url = '/api/reports/' + publication
    issued = h.get('staff', url)
    csv_text = h.client('staff').get(url + '?format=csv').text
    offer(h, person, '2026-12-15', '2026-12-16', '08:00', '10:00', previous=old)
    policy = h.policy({'kind': 'balance_goal', 'metric': 'overtime_hours', 'period': 'quarter', 'share_by': 'offered'},
                      scope={'person_ids': [person]}, severity='advisory')
    workspace = h.workspace(start='2026-12-14', end='2026-12-21')
    data = h.snapshot(workspace)
    goal = next(p for p in balance_goals(data) if p['id'] == policy['id'])
    assert data['fairness_history'][goal_identity(goal)]['people'][person]['offered'] == 8
    assert goal_report(data, goal)['people'][0]['overtime_offered_hours'] == 10
    report = h.get('staff', '/api/reports/' + publication)
    assert report['rows'] == issued['rows']
    assert h.client('staff').get(url + '?format=csv').text == csv_text
    assert report['rows'][0]['overtime_offered_hours'] == 8


def test_retirement_history_is_opt_in_for_inputs_and_snapshots(h):
    person = h.seed['people'][0]
    row = offer(h, person, '2026-10-04', '2026-10-20', '08:00', '16:00')
    decide(h, row, 'retire')
    workspace = h.workspace(start='2026-10-04', end='2026-10-20')
    history_queries = []

    def queried(_connection, _cursor, statement, _parameters, _context, _many):
        if 'definition_history' in statement.lower():
            history_queries.append(statement)

    event.listen(h.app.state.engine, 'before_cursor_execute', queried)
    try:
        with transaction(h.app.state.engine) as db:
            facts = scheduling_inputs(db, [h.seed['department_id']])['scheduling_facts']
        snapshot = h.snapshot(workspace)
    finally:
        event.remove(h.app.state.engine, 'before_cursor_execute', queried)
    assert not history_queries
    assert 'retired_at' not in next(r for r in facts if r['id'] == row['id'])
    assert 'retired_at' not in next(r for r in snapshot['scheduling_facts'] if r['id'] == row['id'])
    with transaction(h.app.state.engine) as db:
        facts = scheduling_inputs(db, [h.seed['department_id']], include_offer_history=True)['scheduling_facts']
    assert next(r for r in facts if r['id'] == row['id'])['retired_at']


def test_retirement_metadata_uses_latest_transition_and_publication_time(h, monkeypatch):
    from apps.api.services import common
    from packages.domain.fairness import offered_amounts

    person = h.seed['people'][0]
    row = offer(h, person, '2026-10-04', '2026-10-20', '08:00', '16:00')
    h.policy({'kind': 'balance_goal', 'metric': 'overtime_hours', 'share_by': 'offered'},
             scope={'person_ids': [person]}, severity='advisory')
    clock = {'at': aware('2026-10-06T07:00:00+00:00')}
    original = common.history_many

    def record_at(db, actor, entries):
        original(db, actor, entries)
        for pending in db.new:
            if isinstance(pending, m.DefinitionHistory) and pending.kind == 'scheduling_fact':
                pending.created_at = clock['at']

    # Stamp synthetic evidence before INSERT, keeping audit immutability and auth time intact.
    monkeypatch.setattr(common, 'history_many', record_at)
    row = decide(h, row, 'retire')['fact']
    workspace = h.workspace(start='2026-10-04', end='2026-10-20')
    data = h.snapshot(workspace)
    assert offered_amounts(data, date(2026, 10, 4), date(2026, 10, 20), [person])[person] == 17
    dashboard = h.get('coordinator', '/api/fairness/distribution?metric=overtime_hours&starts_on=2026-10-04&ends_on=2026-10-20')
    assert next(r for r in dashboard['people'] if r['person_id'] == person)['overtime_offered_hours'] == 17
    clock['at'] = aware('2026-10-07T07:00:00+00:00')
    row = decide(h, row, 'undo')['fact']
    clock['at'] = aware('2026-10-08T07:00:00+00:00')
    decide(h, row, 'retire')
    with transaction(h.app.state.engine) as db:
        current = scheduling_inputs(db, [h.seed['department_id']], include_offer_history=True)['scheduling_facts']
        historical = scheduling_inputs(db, [h.seed['department_id']], aware('2026-10-06T12:00:00+00:00'),
                                       include_offer_history=True)['scheduling_facts']
    assert next(r for r in current if r['id'] == row['id'])['retired_at'].startswith('2026-10-08')
    assert next(r for r in historical if r['id'] == row['id'])['retired_at'].startswith('2026-10-06')


def _maximum(h, amount, metric="scheduled_hours"):
    return h.policy({"kind": "block_quota", "starts_on": "2026-10-01", "ends_on": "2026-11-01",
                     "metric": metric, "comparison": "maximum", "amount": amount})


def _offer_inputs(h, draft):
    from apps.api.snapshots import domain_snapshot, scheduling_rule_inputs

    first, last = date(2026, 10, 4), date(2026, 10, 11)
    client = h.client("coordinator")
    with transaction(h.app.state.engine) as db:
        actor = authenticate(db, client.cookies["rota_session"])
        department = department_data(db, actor, first, last, include_offers=True)
        rows = scheduling_rule_inputs(db, [actor.department_id])
        review = domain_snapshot(db, db.get(m.Workspace, draft["id"]), current_mandatory=True)
    captured = h.snapshot(draft)
    raw = {k: v for k, v in captured.items() if k not in (
        "_catalogue_v2_materialized", "_overtime_authority", "_overtime_current_offers")}
    return captured, review, department, {**raw, **rows}


@pytest.mark.parametrize("second_role", ["staff", "trainee"])
def test_required_limits_need_one_compatible_duty_in_every_offered_hours_basis(h, second_role):
    from tests.test_overtime_volunteer import eligibility

    ids = [h.policy({"kind": "block_quota", "starts_on": "2026-10-01", "ends_on": "2026-11-01",
                     "metric": "scheduled_hours", "comparison": "maximum", "amount": amount,
                     "participation": [role]})["id"] for amount, role in [(40, "staff"), (30, second_role)]]
    person = h.seed["people"][0]
    offer(h, person, "2026-10-04", "2026-10-05", "08:00", "16:00", required_policy_ids=ids)
    draft = h.workspace(start="2026-10-04", end="2026-10-11")
    allowed = second_role == "staff"
    assert eligibility(h)["eligible"] is allowed
    for inputs in _offer_inputs(h, draft):
        amounts = offered_amounts(inputs, date(2026, 10, 4), date(2026, 10, 5), [person])
        assert amounts[person] == (8 if allowed else 0)


@pytest.mark.parametrize("lead_minimum,extra", [(None, False), (0, False), (1, False), (0, True)],
                         ids=["no-lead", "optional-lead", "required-lead", "grouped-extra-cover"])
def test_overtime_only_uses_a_counted_lead_turn(h, lead_minimum, extra):
    from packages.domain import cp_sat, solver_resume
    from packages.domain.generation import generate
    from packages.domain.validation import evaluate
    from tests.test_overtime_extra_cover import extra_type
    from tests.test_rule_templates import activate, propose
    from tests.test_solver_search_budget import store_checkpoints

    person = h.seed["people"][0]
    h.policy({"kind": "max_hours", "hours": 1, "window": "week", "include_overtime": False})
    limit = {"kind": "block_quota", "starts_on": "2026-10-01", "ends_on": "2026-11-01",
             "metric": "lead_turns", "comparison": "maximum", "amount": 1}
    cap = activate(h, propose(h, limit, {"person_id": person}, name="Lead limit · 1"))
    h.policy({"kind": "allocation_overtime", "required_policy_ids": [cap["id"]]}, {"person_id": person}, severity="advisory")
    if extra:
        peer = activate(h, propose(h, limit, {"person_id": h.seed["people"][1]}, name="Lead limit · 2"))
        grouped, = h.command("coordinator", "policy.group", {"groups": [[cap["id"], peer["id"]]],
                                                             "reason": "Group personal lead limits"})["records"]
        activate(h, grouped)
    lead = None if lead_minimum is None else {"minimum": lead_minimum}
    typ = extra_type(h, extra_cover=extra, lead=lead)
    data = h.snapshot(h.shift(h.workspace(), typ=typ["id"], people=[])["workspace"])
    saved = []
    first = cp_sat.generate(data, 5, deterministic=True, checkpoint=store_checkpoints(saved))
    resumed = cp_sat.generate(data, 5, deterministic=True, resume_state=solver_resume.compress_state(saved[0]))
    assert resumed["preparation_reused"]
    for result in (first, resumed, generate(data, 5)):
        assert [(p["person_id"], p["overtime"], p["team_lead"]) for row in result["additions"]
                for p in [row["participant"]]] == ([] if lead is None else [(person, True, True)])
        if extra:
            participant = result["additions"][0]["participant"]
            duty, = data["shifts"]
            for counted in (True, False):
                trial = {**data, "shifts": [{**duty, "participants": [{**participant, "team_lead": counted}]}]}
                codes = {f["code"] for f in evaluate(trial)["findings"]}
                assert ("OVERTIME_NOT_ALLOWED" in codes) is not counted


@pytest.mark.parametrize("caps_first,wrong_person", [(True, True), (True, False), (False, False)])
def test_activating_groups_preserves_each_persons_overtime_requirements(h, caps_first, wrong_person):
    from packages.domain.conditions import resolved_rule_context
    from packages.domain.generation import allocation_overtime_allowed
    from tests.test_overtime_volunteer import eligibility
    from tests.test_rule_templates import activate, propose

    people = h.seed["people"][:2]
    limit = {"kind": "block_quota", "starts_on": "2026-10-01", "ends_on": "2026-11-01",
             "metric": "duties", "comparison": "maximum", "amount": 3, "overtime": "only"}
    caps = [activate(h, propose(h, limit, {"person_id": p}, name=f"Duty limit · {n}", starts_on="2026-10-01",
                                ends_on="2026-11-01")) for n, p in enumerate(people)]
    for n, person in enumerate(people):
        offer_rule = {"kind": "allocation_overtime", "required_policy_ids": [caps[0 if wrong_person else n]["id"]]}
        activate(h, propose(h, offer_rule, {"person_id": person}, name=f"Duty offer · {n}", severity="advisory"))
    draft = h.shift(h.workspace(), people=[])["workspace"]

    def check():
        for n, person in enumerate(people):
            expected = n == 0 or not wrong_person
            assert eligibility(h, "coordinator", person)["eligible"] is expected
            for data in _offer_inputs(h, draft):
                duty = {"id": "duty", "assignment_type_id": h.seed["type"], "service_ids": h.seed["services"][:1],
                        "participants": [], "start": "2026-10-05T08:00:00+02:00", "end": "2026-10-05T12:00:00+02:00"}
                assert allocation_overtime_allowed(resolved_rule_context(data), duty, person) is expected
                hours = offered_amounts(data, date(2026, 10, 5), date(2026, 10, 6), [person])
                assert hours[person] == (24 if expected else 0)

    check()
    kinds = ["block_quota", "allocation_overtime"]
    for kind in kinds if caps_first else reversed(kinds):
        group, = [g for g in h.get("coordinator", "/api/policies/groups")["groups"] if g["kind"] == kind and "payload" in g]
        record, = h.command("coordinator", "policy.group", {"groups": [group["rule_ids"]],
                                                            "reason": "Equivalent overtime lines"})["records"]
        activate(h, record)
        check()
        draft = h.refresh_draft_baseline(h.detail(draft)["workspace"])
        check()


def _overtime_proposal_line(person, cap):
    return {"id": str(uuid.uuid4()), "who": {"conditions": [{"field": "person_ids", "values": [person]}]},
            "starts_on": "2026-10-04", "ends_on": "2026-10-11",
            "numbers": {"apply": {"level": "medium"}},
            "settings": {"allocation_overtime": {"required_policy_ids": [cap], "volunteer_required": False}}}


@pytest.mark.parametrize("target", ["rule", "person"])
def test_overtime_proposal_cannot_introduce_server_owned_pins(h, target):
    person = h.seed["people"][0]
    own, other = (_maximum(h, amount)["id"] for amount in (5, 9))
    line = _overtime_proposal_line(person, own)
    line["overtime_pins"] = {other: own}
    common = {"catalogue_id": "overtime_offers", "reason": "Synthetic overtime offer"}
    if target == "rule":
        rejected = h.command("coordinator", "rule.propose", {**common, "lines": [line]}, status=409)
    else:
        rejected = h.command("coordinator", "person.overtime.propose",
                             {**common, "kind": "overtime_offer", "person_id": person, "line": line}, status=409)
    assert rejected["error"]["code"] == "SOURCE_BINDING_IMMUTABLE"
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(m.Policy.id).where(m.Policy.kind == "catalogue",
            m.Policy.definition["rule"]["id"].as_string() == "overtime_offers")) is None
        assert db.scalar(select(m.SchedulingFact.id).where(m.SchedulingFact.kind == "overtime_offer")) is None


def converted_overtime(h, destination="rule"):
    from tests.test_overtime_volunteer import eligibility
    from tests.test_rule_templates import activate, propose

    first, second = h.seed["people"][:2]
    limit = {"kind": "block_quota", "starts_on": "2026-10-01", "ends_on": "2026-11-01",
             "metric": "duties", "comparison": "maximum", "amount": 3, "overtime": "only"}
    caps = [activate(h, propose(h, limit, {"person_id": p}, name=f"Duty limit · {n}", starts_on="2026-10-01",
                                ends_on="2026-11-01")) for n, p in enumerate((first, second))]
    for n, (person, cap) in enumerate(zip((first, second), caps)):
        activate(h, propose(h, {"kind": "allocation_overtime", "required_policy_ids": [cap["id"]]},
                            {"person_id": person}, name=f"Duty offer · {n}", severity="advisory",
                            starts_on="2026-10-04", ends_on="2026-10-11"))
    groups = h.get("coordinator", "/api/policies/groups")["groups"]
    selected = [g["rule_ids"] for g in groups if g["kind"] in {"block_quota", "allocation_overtime"} and "payload" in g]
    assert len(selected) == 2
    grouped = h.command("coordinator", "policy.group", {"groups": selected, "reason": "Equivalent overtime lines"})["records"]
    grouped = {row["kind"]: activate(h, row) for row in grouped}
    holder = grouped["block_quota"]
    assert all(eligibility(h, "coordinator", p)["eligible"] for p in (first, second))
    entries = ["overtime_offers"] if destination == "rule" else ["duties_per_period", "overtime_offers"]
    converted = h.command("coordinator", "rule.migrate_to_catalogue", {"catalogue_ids": entries,
                          "reason": "Preserve separate overtime limits"})["records"]
    active_entries = {row["definition"]["rule"]["id"]: activate(h, row) for row in converted}
    original = active_entries["overtime_offers"]
    return original, caps, holder


@pytest.mark.parametrize("destination", ["rule", "person"])
def test_approved_grouped_overtime_pins_survive_catalogue_edits_and_undo(h, destination):
    from packages.domain.conditions import resolved_rule_context
    from packages.domain.generation import allocation_overtime_allowed
    from tests.test_overtime_volunteer import eligibility, facts
    from tests.test_rule_catalogue_api import propose as propose_catalogue
    from tests.test_rule_catalogue_v2_api import proposed
    from tests.test_rule_templates import activate

    first, second = h.seed["people"][:2]
    original, caps, holder = converted_overtime(h, destination)
    lines = original["definition"]["rule"]["lines"]
    pins = {row["id"]: row["overtime_pins"] for row in lines}
    assert {tuple(row.items()) for row in pins.values()} == {((cap["id"], holder["id"]),) for cap in caps}
    original_draft = h.workspace()

    def allowed(draft):
        shift = {"id": "overtime-probe", "assignment_type_id": h.seed["type"], "service_ids": h.seed["services"][:1],
                 "participants": [], "start": "2026-10-05T08:00:00+02:00", "end": "2026-10-05T12:00:00+02:00"}
        return allocation_overtime_allowed(resolved_rule_context(h.snapshot(draft)), shift, first)

    assert allowed(original_draft)
    for replaced_map in ({}, lines[1]["overtime_pins"], {caps[0]["id"]: caps[1]["id"]}):
        changed = [{**lines[0], "overtime_pins": replaced_map}, lines[1]]
        result = propose_catalogue(h, "overtime_offers", changed, status=409, policy_id=original["id"], revision=original["revision"])
        assert result["error"]["code"] == "SOURCE_BINDING_IMMUTABLE"
    transferred = [{**lines[0], "id": str(uuid.uuid4())}, lines[1]]
    result = propose_catalogue(h, "overtime_offers", transferred, status=409, policy_id=original["id"], revision=original["revision"])
    assert result["error"]["code"] == "SOURCE_BINDING_IMMUTABLE"
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Policy, original["id"]).definition["rule"]["lines"] == lines
        assert db.scalar(select(m.Policy.id).where(m.Policy.status == "proposed", m.Policy.kind == "catalogue")) is None

    edit = [copy.deepcopy(row) for row in lines]
    edit[0].pop("overtime_pins")
    edit[0]["note"] = "Reviewed edit with omitted bindings"
    replacement = propose_catalogue(h, "overtime_offers", edit, policy_id=original["id"], revision=original["revision"])["record"]
    assert {row["id"]: row["overtime_pins"] for row in replacement["definition"]["rule"]["lines"]} == pins
    active = activate(h, replacement)
    assert all(eligibility(h, "coordinator", p)["eligible"] for p in (first, second))
    h.command("approver", "policy.retire", {"reason": "Undo the approved catalogue edit"}, active["id"], active["revision"])
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Policy, original["id"]).status == "active"
        assert db.get(m.Policy, original["id"]).definition["rule"]["lines"] == lines
    assert all(eligibility(h, "coordinator", p)["eligible"] for p in (first, second))

    if destination == "rule":
        h.command("approver", "policy.retire", {"reason": "End the grouped limit"}, holder["id"], holder["revision"])
        assert not eligibility(h, "coordinator", first)["eligible"]
        assert not allowed(original_draft)
        return

    conversion = proposed(h)
    conversion = h.command("approver", "rule.catalogue.activate", {"reason": "Approve the department conversion"},
                           conversion["id"], conversion["revision"])["record"]
    fact, = facts(h, first)
    saved = fact["data"]["line"]
    assert saved["overtime_pins"] == {caps[0]["id"]: holder["id"]}
    assert allowed(h.workspace())
    payload = {"kind": "overtime_offer", "person_id": first, "catalogue_id": fact["data"]["catalogue_id"],
               "replaces_id": fact["id"], "expected_revision": fact["revision"], "reason": "Synthetic offer edit"}
    for supplied in ({}, {caps[1]["id"]: holder["id"]}):
        altered = {**saved, "overtime_pins": supplied}
        result = h.command("coordinator", "person.overtime.propose", {**payload, "line": altered}, status=409)
        assert result["error"]["code"] == "SOURCE_BINDING_IMMUTABLE"
    assert facts(h, first) == [fact]
    edit = {key: value for key, value in saved.items() if key != "overtime_pins"}
    edit["note"] = "Approved dates and limits retained"
    row = h.command("coordinator", "person.overtime.propose", {**payload, "line": edit})["fact"]
    assert row["data"]["line"]["overtime_pins"] == saved["overtime_pins"]
    active = decide(h, row)["fact"]
    reread, = facts(h, first)
    assert reread["id"] == active["id"] and reread["data"]["line"]["overtime_pins"] == saved["overtime_pins"]
    assert allowed(h.workspace())
    restored = decide(h, active, action="undo")["restored"]
    assert restored["data"]["line"] == saved
    assert allowed(h.workspace())


@pytest.fixture(params=[False, True], ids=["shared", "service-free"])
def observed_offer(h, request):
    from tests.test_overtime_volunteer import offer_rule

    free = request.param
    person = h.seed["people"][0]
    services = [] if free else h.seed["services"]
    conditions = ([{"field": "service_ids", "op": "none", "values": h.seed["services"]}] if free else
                  [{"field": "service_ids", "op": "any", "values": [sid]} for sid in services])
    with transaction(h.app.state.engine, write=True) as db:
        typ = db.get(m.AssignmentType, h.seed["type"])
        settings = {"purpose": "group"} if free else {"allow_shared_services": True, "shared_duty_reason": "Synthetic shared duty"}
        typ.definition = {**typ.definition, **settings}
    saved, _ = offer_rule(h, volunteer_required=False, where={"match": "all", "conditions": conditions})
    assert all("overtime_pins" not in line for line in saved["definition"]["rule"]["lines"])
    goal = h.policy({"kind": "balance_goal", "metric": "overtime_hours", "aim": "equal_share",
                     "period": "rota", "share_by": "offered"}, severity="advisory")

    def observe(draft, day):
        h.command("coordinator", "shift.create", {"workspace_id": draft["id"], "assignment_type_id": h.seed["type"],
                  "location_id": h.seed["locations"][0], "service_ids": services, "start": f"{day}T08:00:00+02:00",
                  "end": f"{day}T12:00:00+02:00", "participants": []}, revision=draft["revision"])

    return person, services, goal, observe


def test_offered_hours_use_the_same_observed_service_sets_as_discovery(h, observed_offer):
    from apps.api.services.fairness import distribution_etag
    from packages.domain.conditions import resolved_rule_context
    from packages.domain.generation import allocation_overtime_allowed
    from tests.test_overtime_volunteer import eligibility

    person, services, goal, observe = observed_offer
    draft = h.workspace()
    other = h.shift(h.workspace("Other rota"), people=[person])["workspace"]
    initial = h.snapshot(other)
    day, end = date(2026, 10, 5), date(2026, 10, 6)
    client = h.client("coordinator")

    def stamp():
        with transaction(h.app.state.engine) as db:
            actor = authenticate(db, client.cookies["rota_session"])
            return distribution_etag(db, actor, "overtime_duties", starts_on=day, ends_on=end)

    before = stamp()
    assert not eligibility(h)["eligible"]
    assert all(offered_amounts(data, day, end, [person])[person] == 0 for data in _offer_inputs(h, draft))
    observe(draft, day)
    inputs = _offer_inputs(h, draft)
    from apps.api.services.fairness import _eligible_distribution_people, _measured_shifts, metric_rule
    with transaction(h.app.state.engine) as db:
        actor = authenticate(db, client.cookies["rota_session"])
        department = department_data(db, actor, day, end, include_offers=True)
        rule = metric_rule("overtime_hours", None, services[:1])
        shifts = _measured_shifts(department, rule, day, end, [person], [])
        assert shifts and all(set(s["service_ids"]) == set(services) for s in shifts)
        assert _eligible_distribution_people(db, actor, department, rule, day, end, [person]) == {person}
    assert stamp() != before
    duty = next(s for s in inputs[0]["shifts"] if s["id"] in inputs[0]["focus_ids"])
    observation_queries = []

    def queried(_connection, _cursor, statement, _parameters, _context, _many):
        if "shift_services" in statement.lower():
            observation_queries.append(statement)

    event.listen(h.app.state.engine, "before_cursor_execute", queried)
    try:
        discovery = eligibility(h)
    finally:
        event.remove(h.app.state.engine, "before_cursor_execute", queried)
    assert len(observation_queries) == 1
    assert discovery["eligible"]
    assert {row["starts_on"] for row in discovery["offers"]} == {
        (day + timedelta(days=n)).isoformat() for n in range(6)}
    first, last = date(2026, 10, 1), date(2026, 10, 8)
    with transaction(h.app.state.engine) as db:
        actor = authenticate(db, client.cookies["rota_session"])
        whole = department_data(db, actor, first, last, include_offers=True)
        early = department_data(db, actor, first, day, include_offers=True)
        late = department_data(db, actor, day, last, include_offers=True)
    assert offered_amounts(early, first, day, [person])[person] == 0
    assert offered_amounts(late, day, last, [person])[person] == 72
    assert offered_amounts(whole, first, last, [person])[person] == 72
    captured, review, department, raw = _offer_inputs(h, other)
    for data in (*inputs, captured, review, department, raw):
        assert allocation_overtime_allowed(resolved_rule_context(data), duty, person)
        assert offered_amounts(data, day, end, [person])[person] == 24
        assert offered_amounts(data, day - timedelta(days=1), day, [person])[person] == 0
        assert offered_amounts(data, day - timedelta(days=1), last, [person])[person] == 72
    assert offered_amounts(initial, day, end, [person])[person] == 0
    assert initial["fingerprint"] != captured["fingerprint"]
    from apps.api.snapshots import fingerprints
    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Workspace, other["id"])
        assert fingerprints(db, [workspace], checks={workspace.id: initial})[workspace.id] == captured["fingerprint"]
    for data in (captured, review):
        policy = next(p for p in balance_goals(data) if p["id"] == goal["id"])
        row = next(r for r in goal_report(data, policy)["people"] if r["person_id"] == person)
        assert row["overtime_offered_hours"] == 144
    workload = h.get("coordinator", f"/api/people/{person}/workload?on=2026-10-06&workspace_id={other['id']}")
    assert next(p for p in workload["periods"] if p["key"] == "this_rota")["totals"]["overtime_offered_hours"] == 144
    publication = h.publish(other)["publication_id"]
    h.command("coordinator", "shift.action", {"workspace_id": draft["id"], "shift_ids": [duty["id"]],
              "action": "cancel", "reason": "Remove the only observed combination"},
              revision=h.detail(draft)["workspace"]["revision"])
    assert not eligibility(h)["eligible"]
    assert offered_amounts(h.snapshot(draft), day, end, [person])[person] == 0
    report = h.get("coordinator", "/api/reports/" + publication)
    assert next(r for r in report["rows"] if r["person_id"] == person)["overtime_offered_hours"] == 144


def test_prior_rota_observation_expires_during_the_reported_week(h, observed_offer):
    from tests.test_overtime_volunteer import eligibility

    person, _, goal, observe = observed_offer
    observe(h.workspace(start="2025-10-04", end="2025-10-11"), date(2025, 10, 5))
    current = h.shift(h.workspace(), people=[person])["workspace"]
    assert {row["starts_on"] for row in eligibility(h)["offers"]} == {"2026-10-04", "2026-10-05"}
    first, expiry, last = date(2026, 10, 4), date(2026, 10, 6), date(2026, 10, 11)
    captured, review, department, raw = _offer_inputs(h, current)
    for data in (captured, review, department, raw):
        assert offered_amounts(data, first, last, [person])[person] == 48
        assert offered_amounts(data, expiry, last, [person])[person] == 0
    for data in (captured, review):
        policy = next(p for p in balance_goals(data) if p["id"] == goal["id"])
        row = next(r for r in goal_report(data, policy)["people"] if r["person_id"] == person)
        assert row["overtime_offered_hours"] == 48
    workload = h.get("coordinator", f"/api/people/{person}/workload?on=2026-10-06&workspace_id={current['id']}")
    assert next(p for p in workload["periods"] if p["key"] == "this_rota")["totals"]["overtime_offered_hours"] == 48
    publication = h.publish(current)["publication_id"]
    report = h.get("coordinator", "/api/reports/" + publication)
    assert next(r for r in report["rows"] if r["person_id"] == person)["overtime_offered_hours"] == 48


@pytest.mark.parametrize("inactive", ["parent", "type"])
def test_offered_hours_require_a_valid_location_and_ancestors(h, inactive):
    from tests.test_overtime_volunteer import eligibility, offer_rule

    person = h.seed["people"][0]
    offer_rule(h, volunteer_required=False, where=None)
    other = h.seed["people"][1]
    offer(h, other, "2026-10-05", "2026-10-06", "08:00", "16:00")
    assert eligibility(h)["eligible"]
    with transaction(h.app.state.engine, write=True) as db:
        locations = [db.get(m.Location, i) for i in h.seed["locations"]]
        if inactive == "type":
            for loc in locations:
                db.get(m.LocationType, loc.location_type_id).active = False
        else:
            locations[0].active = False
            for loc in locations[1:]:
                loc.parent_id = locations[0].id
    assert not eligibility(h)["eligible"]
    for data in _offer_inputs(h, h.workspace()):
        assert offered_amounts(data, date(2026, 10, 5), date(2026, 10, 6), [person, other]) == {person: 0, other: 0}
