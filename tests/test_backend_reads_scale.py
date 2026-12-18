"""Round-two department reads reuse the persisted scheduling workload and shared outputs."""
from datetime import date, timedelta
import pytest
from sqlalchemy import insert

from apps.api import main, models as m
from apps.api.db import transaction
from apps.api.services import person_fairness
from packages.domain import fairness
from packages.domain.rule_map import rule_map
from tests.test_backend_scale import measure, refresh_baseline_fast, scale_department
from tests.test_performance_budget import python_budget
from tests.test_rule_map import U, rule


@pytest.mark.parametrize('changed', ['input_revision', 'availability_revision', 'content_revision', 'toolchain'])
def test_fingerprint_reuses_issued_manifest_and_rebuilds_after_invalidation(h, monkeypatch, changed):
    from apps.api import snapshots

    w = h.shift(h.workspace())['workspace']
    calls, original = [], snapshots.domain_snapshot

    def counted(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(snapshots, 'domain_snapshot', counted)
    with transaction(h.app.state.engine, write=True) as db:
        workspace = db.get(m.Workspace, w['id'])
        current = workspace.validation['fingerprint']
        assert snapshots.cheap_fingerprints(db, [workspace], checks={workspace.id: workspace.validation}) == {
            workspace.id: current}
        assert snapshots.fingerprints(db, [workspace]) == {workspace.id: current}
        assert calls == []
        assert workspace.id not in db.info.get('read_snapshots', {})
        if changed == 'toolchain':
            limit = snapshots.quota_policy_limit()
            monkeypatch.setattr(snapshots, 'quota_policy_limit', lambda: limit + 1)
        else:
            row = workspace if changed == 'content_revision' else db.get(m.Organisation, h.seed['organisation_id'])
            setattr(row, changed, getattr(row, changed) + 1)
        assert snapshots.cheap_fingerprints(db, [workspace], checks={workspace.id: workspace.validation}) == {}
        assert calls == []
        assert workspace.id not in db.info.get('read_snapshots', {})
        rebuilt = snapshots.fingerprints(db, [workspace])[workspace.id]
        assert calls == [1]
        assert rebuilt == db.info['read_snapshots'][workspace.id]['input_manifest']['token']
        assert (rebuilt != current) == (changed in ('content_revision', 'toolchain'))
        calls.clear()
        assert snapshots.fingerprint(db, workspace) == rebuilt
        assert calls == [1], 'Writer comparisons always acquire authoritative inputs'


def test_rule_map_judges_check_currency_without_rebuilding_the_fix_list(h, monkeypatch):
    """A map read only asks whether the stored check is current; its Fix list summary is not part of that answer."""
    from apps.api import snapshots
    from apps.api.services.workspace_reads import check_projection
    from packages.domain import rota_summary as summaries

    w = h.shift(h.workspace())['workspace']
    path = f'/api/workspaces/{w["id"]}/rule-map'
    summaries_built, summary = [], summaries.rota_summary
    monkeypatch.setattr(summaries, 'rota_summary', lambda *a, **k: summaries_built.append(1) or summary(*a, **k))
    for stale in (False, True):
        if stale:
            with transaction(h.app.state.engine, write=True) as db:
                db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
        result = h.get('coordinator', path)
        assert summaries_built == [], 'A rule-map read must not rebuild the Fix list summary'
        with transaction(h.app.state.engine) as db:
            workspace = db.get(m.Workspace, w['id'])
            projected = check_projection(workspace, workspace.validation)
            current = snapshots.cheap_fingerprints(db, [workspace], checks={workspace.id: projected}).get(workspace.id)
            expected = workspace.validation['fingerprint'] == current
        summaries_built.clear()
        assert result['checked'] and result['fresh'] is expected is (not stale)


def scale_read_quota(h, workspace):
    first = date.fromisoformat(workspace['starts_on'])
    last = date.fromisoformat(workspace['ends_on'])
    # Offset the 14-day blocks so they count across both rota edges.
    period = {'kind': 'fixed', 'days': 14, 'prorate_partial_windows': True,
              'starts_on': (first - timedelta(days=7)).isoformat(),
              'ends_on': (last + timedelta(days=7)).isoformat()}
    audiences = [('category_ids', h.seed['category'], 6, 10),
                 ('category_ids', h.seed['trainee_category'], 4, 8)]
    audiences.extend(('person_ids', person, 4, 6) for person in h.seed['people'])
    lines = [{'id': U(f'Scale duty quota line {n}'), 'measure': 'duties', 'period': period,
              'who': {'conditions': [{'field': field, 'values': [audience]}]},
              'numbers': {'min': {'value': minimum, 'level': 'low'},
                          'target': {'value': target, 'level': 'medium'}}}
             for n, (field, audience, minimum, target) in enumerate(audiences)]
    return rule({'workspace': workspace}, 'Scale duty quota', {
        'kind': 'catalogue', 'catalogue_version': 2, 'id': 'workload_limit', 'lines': lines})


def insert_read_policies(h, policies):
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(insert(m.Policy), [{**{k: v for k, v in p.items() if k in m.Policy.__table__.columns},
            'starts_on': date(2020, 1, 1), 'created_at': m.now(),
            'approved_by': h.seed['identities']['approver'], 'owner': 'Synthetic scale owner',
            'source': 'Synthetic scale fixture', 'created_by': h.seed['identities']['coordinator']}
            for p in policies])
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1


def read_department(h, goals=False, *, quota=False):
    # Write benchmarks share this fixture and require eligible replacements. Read benchmarks opt in to quotas.
    w, data, _, _ = scale_department(h, refresh=not quota)
    people = list(data['people'])
    policies = [rule(data, f'Scale read rule {n}', {'kind': 'max_hours', 'hours': 40 + n % 10},
                     {'person_ids': [people[n % len(people)]]} if n < 850 else
                     {'service_ids': [h.seed['services'][n % 2]]} if n < 930 else {})
                for n in range(1000)]
    if quota:
        policies.append(scale_read_quota(h, data['workspace']))
    if goals:
        policies += [rule(data, f'Scale {period} {metric}', {'kind': 'balance_goal', 'metric': metric,
                     'aim': 'equal_share', 'period': period, **({'period_days': 84} if period == 'rolling' else {})},
                     severity='advisory') for period in ('rota', 'month', 'rolling')
                     for metric in ('duties', 'hours', 'session_units', 'weekends')]
    insert_read_policies(h, policies)
    return refresh_baseline_fast(h, w) if quota else w


def test_full_workspace_does_not_walk_the_projection_in_fastapi(scale_harness, monkeypatch):
    from fastapi import routing

    h = scale_harness()
    workspace, *_ = scale_department(h)
    client = h.client('coordinator')
    full_walks = []
    original = routing.jsonable_encoder

    def count(value):
        if isinstance(value, dict) and 'shifts' in value:
            full_walks.append(len(value['shifts']))
        return original(value)

    monkeypatch.setattr(routing, 'jsonable_encoder', count)
    response = client.get('/api/workspaces/' + workspace['id'], headers={'accept-encoding': 'identity'})
    assert response.status_code == 200
    assert len(response.json()['shifts']) >= 500
    assert full_walks == []


@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_full_workspace_shift_rows_avoid_deep_json_conversion(scale_harness, monkeypatch, backend):
    from apps.api import snapshots
    from apps.api.services.workspace_detail import full_shifts

    h = scale_harness(backend)
    workspace, *_ = scale_department(h)
    converted = []
    original = snapshots.json_value

    def count(value):
        if isinstance(value, dict) and 'type_snapshot' in value:
            converted.append(value['id'])
        return original(value)

    with transaction(h.app.state.engine) as db:
        expected = snapshots.workspace_shifts(db, workspace['id'])
        monkeypatch.setattr(snapshots, 'json_value', count)
        actual = full_shifts(db, workspace['id'])

    assert len(actual) >= 500
    assert actual == expected
    assert len(converted) <= 8, f'{len(converted)} session rows re-walked after SQL projection'


@pytest.fixture(scope='module', params=['h', pytest.param('pg', marks=pytest.mark.postgres)])
def person_fairness_measurement(request, scale_harness):
    h = scale_harness(request.param)
    w = read_department(h, goals=True, quota=True)
    with transaction(h.app.state.engine) as db:
        data = person_fairness.domain_snapshot(db, db.get(m.Workspace, w['id']), current_scheduling=True)
    person = data['shifts'][0]['participants'][0]['person_id']
    h.client('coordinator')
    # Each request rebuilds its snapshot: .69-.83 CPU s locally; one CI sample narrowly crossed 8.75 s at 8.773 s.
    with pytest.MonkeyPatch.context() as monkeypatch:
        samples = [measure(h, 'person-fairness', lambda: h.get('coordinator',
            f'/api/people/{person}/fairness?workspace_id={w["id"]}'), monkeypatch,
            target=(person_fairness, 'standing')) for _ in range(3)]
    return data, person, samples


def test_department_person_fairness(person_fairness_measurement):
    data, person, samples = person_fairness_measurement
    for sampled, measured in samples:
        assert sampled == samples[0][0], 'Repeated reads preserve the complete fairness result'
        assert measured['sql'].get('SELECT', 0) < 60, measured
    result, metrics = min(samples, key=lambda sample: sample[1]['cpu_seconds'])
    balance_goals = fairness.goal_reports(data)
    quota_goals = [report for report in fairness.quota_goal_reports(data)
                   if any(row['person_id'] == person for row in report['people'])]
    assert len(balance_goals) == 13  # twelve authored goals plus seeded workload
    assert quota_goals
    assert len(result['goals']) == len(balance_goals) + len(quota_goals)
    for actual, report in zip(result['goals'], balance_goals + quota_goals):
        for field in ('goal_id', 'metric', 'score', 'history'):
            assert actual[field] == report[field]
        [row] = actual['people']
        original = next(r for r in report['people'] if r['person_id'] == person)
        assert {field: row[field] for field in original} == original
        assert row['peers'] == row['peer_count'] == len(report['people'])
        if not report.get('quota_target'):
            assert row['peer_count'] == 163
        assert row['rank'] == 1 + sum(r['cost'] < row['cost'] for r in report['people'])
        assert actual['trend'] == [] and actual['trend_complete']


@pytest.mark.cpu_budget
def test_department_person_fairness_time(person_fairness_measurement):
    _, _, samples = person_fairness_measurement
    _, metrics = min(samples, key=lambda sample: sample[1]['cpu_seconds'])
    assert metrics['cpu_seconds'] < python_budget(1.25), metrics


@pytest.mark.wall_benchmark
def test_department_person_fairness_wall_benchmark(person_fairness_measurement):
    _, _, samples = person_fairness_measurement
    _, metrics = min(samples, key=lambda sample: sample[1]['cpu_seconds'])
    assert metrics['wall_seconds'] < python_budget(5), metrics


@pytest.fixture(scope='module', params=['h', pytest.param('pg', marks=pytest.mark.postgres)])
def department_rule_map_measurement(request, scale_harness):
    h = scale_harness(request.param)
    w = read_department(h, goals=True, quota=True)
    data = h.snapshot(w)
    approver_id = h.seed['identities']['approver']
    with transaction(h.app.state.engine) as db:
        approver_name = db.get(m.Identity, approver_id).display_name
    h.client('coordinator')
    with pytest.MonkeyPatch.context() as monkeypatch:
        result, metrics = measure(h, 'rule-map', lambda: h.get('coordinator',
            f'/api/workspaces/{w["id"]}/rule-map'), monkeypatch, target=(main, 'domain_snapshot'))
    return (data, approver_id, approver_name, len(h.seed['people'])), result, metrics


def test_department_rule_map(department_rule_map_measurement):
    (data, approver_id, approver_name, person_lines), result, metrics = department_rule_map_measurement
    expected = rule_map(data)
    assert len(result['rules']) == len(expected['rules']) == 1017
    assert sum(row['name'].startswith('Scale read rule ') for row in expected['rules']) == 1000
    assert sum(row['kind'] == 'balance_goal' and row['name'].startswith('Scale ')
               for row in expected['rules']) == 12
    # Refresh clears validation, and all authored policies are active.
    assert result['checked'] is False and result['fresh'] is False
    unchecked = {'state': 'unchecked', 'errors': 0, 'warnings': 0}
    for actual, original in zip(result['rules'], expected['rules'], strict=True):
        assert actual == {**original, 'status': unchecked, 'short_days': [], 'proposal': None}
    assert approver_name and len(expected['markers']) == person_lines == 3
    for marker in expected['markers']:
        assert marker['rule_id'] == U('Scale duty quota')
        assert marker['by'] == approver_id
    assert result['markers'] == [{**marker, 'by_name': approver_name} for marker in expected['markers']]
    for field in expected.keys() - {'rules', 'markers'}:
        assert result[field] == expected[field]
    assert result.keys() == expected.keys() | {'checked', 'fresh', 'elapsed_ms'}
    assert type(result['elapsed_ms']) is int and result['elapsed_ms'] >= 0
    assert metrics['sql'].get('SELECT', 0) < 60


@pytest.mark.cpu_budget
def test_department_rule_map_time(department_rule_map_measurement):
    _, _, metrics = department_rule_map_measurement
    assert metrics['cpu_seconds'] < python_budget(1.5), metrics


@pytest.mark.wall_benchmark
def test_department_rule_map_wall_benchmark(department_rule_map_measurement):
    _, _, metrics = department_rule_map_measurement
    assert metrics['wall_seconds'] < python_budget(6), metrics


@pytest.mark.parametrize('database', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_department_boot_catalogues(database, request):
    h = request.getfixturevalue(database)
    read_department(h, quota=True)
    client = h.client('coordinator')
    boot, metrics = measure(h, 'catalogues-boot', lambda: client.get('/api/catalogues?boot=true'))
    assert boot.status_code == 200
    full = client.get('/api/catalogues')
    assert full.status_code == 200
    compact = boot.json()
    assert len(compact['people']) == 163
    known = ','.join(compact['_versions'].values())
    hydrated = h.get('coordinator', '/api/catalogues?known=' + known)
    assert {**compact, **hydrated} == full.json()
    assert len(boot.content) < 150_000 and len(boot.content) < len(full.content) * .15
    assert metrics['sql'].get('SELECT', 0) < 60


def test_department_scale_reuses_the_mentorship_sql_expression(scale_harness, monkeypatch):
    from apps.api import db

    h = scale_harness()
    workspace, *_ = scale_department(h)
    client = h.client('coordinator')
    predicates = []
    original = db.live_mentorship_clause

    def track():
        predicate = original()
        predicates.append(predicate)
        return predicate

    monkeypatch.setattr(db, 'live_mentorship_clause', track)
    response = client.get('/api/workspaces/' + workspace['id'], headers={'accept-encoding': 'identity'})
    assert response.status_code == 200
    assert len(response.json()['shifts']) >= 500
    assert len(predicates) > 1
    assert len({id(predicate) for predicate in predicates}) == 1
