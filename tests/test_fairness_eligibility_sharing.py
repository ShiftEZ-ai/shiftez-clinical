"""Fairness dashboard reads share their department inputs and duty eligibility without changing any answer.

department_data reads its records in one batched statement and only the retired rules still reachable; read-only
requests reuse one build per input revision. Reference distributions share one department-wide eligibility set per
duty filter (in process and in the read projection table), keyed by the dashboard's input stamp and department.
"""
from collections import OrderedDict
from datetime import date, datetime, timezone
from threading import Barrier, Event, Thread

import pytest
from sqlalchemy import event, insert, select

from apps.api import models as m
from apps.api.auth import Actor, authenticate
from apps.api.db import transaction
from apps.api.services import fairness as fairness_service

FIRST, LAST = date(2026, 10, 1), date(2026, 11, 1)
PERIOD = '&starts_on=2026-10-01&ends_on=2026-11-01'
METRICS = ('duties', 'overtime_duties', 'lead_turns', 'hours')


def session(h, w, day, people):
    start, end = f'2026-10-{day:02}T08:00:00+02:00', f'2026-10-{day:02}T12:00:00+02:00'
    return h.shift(w, start=start, end=end,
                   people=[{'person_id': p, 'start': start, 'end': end} for p in people])['workspace']


def statements(engine):
    seen = []

    def listener(_conn, _cursor, statement, *_args):
        seen.append(statement)
    event.listen(engine, 'before_cursor_execute', listener)
    return seen, lambda: event.remove(engine, 'before_cursor_execute', listener)


@pytest.fixture(autouse=True)
def signed_in(request):
    """Sign in before a test opens its own transactions (a sign-in inside a SQLite write would wait on it)."""
    if 'h' in request.fixturenames:
        request.getfixturevalue('h').client('coordinator')


def actor_for(h, db, role='coordinator'):
    return authenticate(db, h.client(role).cookies['rota_session'])


def counting(monkeypatch, name):
    calls = []
    original = getattr(fairness_service, name)

    def wrapped(*args, **kwargs):
        calls.append(args)
        return original(*args, **kwargs)
    monkeypatch.setattr(fairness_service, name, wrapped)
    return calls


def retire_copies(h, count):
    with transaction(h.app.state.engine, write=True) as db:
        sample = db.scalar(select(m.Policy).where(m.Policy.department_id == h.seed['department_id']))
        rows = [dict(department_id=h.seed['department_id'], name=f'Synthetic retired rule {n}', kind=sample.kind,
                     definition=sample.definition, active=False, status='retired', owner=sample.owner,
                     source=sample.source, starts_on=date(2018, 1, 1), ends_on=date(2019, 1, 1),
                     created_by=sample.created_by, approved_by=sample.approved_by) for n in range(count)]
        db.execute(insert(m.Policy), rows)
        return {row for row in db.scalars(select(m.Policy.id).where(m.Policy.status == 'retired',
                                                                    m.Policy.name.startswith('Synthetic retired rule')))}


def test_department_data_batches_reads_and_skips_unreachable_retired_rules(h, monkeypatch):
    retired = retire_copies(h, 220)
    hydrated = []
    original = fairness_service.records_many

    def records(*args, **kwargs):
        result = original(*args, **kwargs)
        hydrated.append(len(result.get('policies', ())))
        return result
    monkeypatch.setattr(fairness_service, 'records_many', records)
    engine = h.app.state.engine
    with transaction(engine, write=True) as db:  # a write rebuilds, so this measures one cold build
        actor = actor_for(h, db)
        seen, stop = statements(engine)
        data = fairness_service.department_data(db, actor, FIRST, LAST, include_offers=True)
        stop()
    # Was ~23 (one read per catalogue, period table, tag table, scheduling source, the rules and availability).
    assert len(seen) <= 12, len(seen)
    assert len(hydrated) == 1 and hydrated[0] < 20, hydrated
    assert not retired & {p['id'] for p in data['policies']}
    assert data['types'] and data['people'] and data['memberships'] and data['scheduling_facts'] is not None
    with transaction(engine) as db:
        actor = actor_for(h, db)
        fairness_service.department_data(db, actor, FIRST, LAST, include_offers=True)
        seen, stop = statements(engine)
        warm = fairness_service.department_data(db, actor, FIRST, LAST, include_offers=True)
        stop()
    assert len(seen) == 1, seen  # the input revision row only
    assert warm == data


def test_department_data_callers_get_their_own_top_level(h):
    a = h.seed['people'][0]
    h.publish(session(h, h.workspace(), 6, [a]))
    engine = h.app.state.engine
    with transaction(engine) as db:
        actor = actor_for(h, db)
        first = fairness_service.department_data(db, actor, FIRST, LAST, include_offers=True)
        expected = {key: value for key, value in first.items()}
        first['workspace'].update(id='synthetic-workspace', status='published')
        first['policies'] = []
        first['exceptions'] = ['synthetic']
        again = fairness_service.department_data(db, actor, FIRST, LAST, include_offers=True)
    assert again['workspace'] == {'department_id': h.seed['department_id'], 'starts_on': FIRST.isoformat(),
                                  'ends_on': LAST.isoformat()}
    assert again['policies'] == expected['policies'] and 'exceptions' not in again
    # The person workload read replaces and adds keys on its copy; the shared build keeps its own.
    before = h.get('coordinator', f'/api/people/{a}/workload?on=2026-10-06')
    assert h.get('coordinator', f'/api/people/{a}/workload?on=2026-10-06') == before
    for shared in fairness_service._department_data_cache.values():
        assert set(shared['workspace']) == {'department_id', 'starts_on', 'ends_on'}
        assert not shared['shifts'] and 'exceptions' not in shared


def test_department_data_reuse_follows_input_revisions_and_bypasses_writes(h, monkeypatch):
    builds = counting(monkeypatch, '_department_data')
    engine = h.app.state.engine
    a = h.seed['people'][0]

    def read():
        with transaction(engine) as db:
            return fairness_service.department_data(db, actor_for(h, db), FIRST, LAST, include_offers=True)

    read(), read()
    assert len(builds) == 1
    with transaction(engine, write=True) as db:
        db.get(m.Person, a).display_name = 'Synthetic renamed colleague'
    assert read()['people'][a]['display_name'] == 'Synthetic renamed colleague' and len(builds) == 2
    with transaction(engine, write=True) as db:
        db.add(m.Availability(department_id=h.seed['department_id'], person_id=a, kind='approved_leave',
                              private_reason='', recorded_by=h.seed['identities']['coordinator'],
                              start=datetime(2026, 10, 5, tzinfo=timezone.utc),
                              end=datetime(2026, 10, 7, tzinfo=timezone.utc)))
    assert any(r['person_id'] == a for r in read()['availability']) and len(builds) == 3
    with transaction(engine, write=True) as db:
        fairness_service.department_data(db, actor_for(h, db), FIRST, LAST, include_offers=True)
    assert len(builds) == 4
    with transaction(engine) as db:
        actor = actor_for(h, db)
        db.get(m.Person, a).display_name = 'Synthetic unsaved name'  # dirty: never filed or served from the cache
        with db.no_autoflush:
            fairness_service.department_data(db, actor, FIRST, LAST, include_offers=True)
        db.rollback()
    assert len(builds) == 5
    assert read()['people'][a]['display_name'] == 'Synthetic renamed colleague' and len(builds) == 5


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_distribution_measures_share_one_eligibility_build(h, monkeypatch):
    a, b, c = h.seed['people']
    h.publish(session(h, h.workspace(), 4, [a, b]))
    with transaction(h.app.state.engine, write=True) as db:
        for row in db.scalars(select(m.Eligibility).where(m.Eligibility.person_id == c)):
            row.ends_on = date(2026, 10, 1)
    loads = counting(monkeypatch, 'published_snapshots')
    engine = h.app.state.engine
    shared = {}
    for metric in METRICS:
        with transaction(engine) as db:
            shared[metric] = fairness_service.distribution(db, actor_for(h, db), metric, starts_on=FIRST, ends_on=LAST)
    assert len(loads) == 1
    assert {r['person_id'] for r in shared['duties']['people']} == {a, b}
    # The per-request calculation (as before sharing) gives byte-identical bodies.
    own = fairness_service._eligible_distribution_people
    with monkeypatch.context() as patch:
        patch.setattr(fairness_service, '_distribution_audience',
                      lambda db, actor, data, rule, first, last, people, _inputs, *, filtered:
                      own(db, actor, data, rule, first, last, people, filtered=filtered))
        for metric in METRICS:
            with transaction(engine) as db:
                assert fairness_service.distribution(db, actor_for(h, db), metric, starts_on=FIRST,
                                                     ends_on=LAST) == shared[metric]
    assert len(loads) == 1 + len(METRICS)
    with transaction(engine, write=True) as db:  # a write never reuses
        assert fairness_service.distribution(db, actor_for(h, db), 'duties', starts_on=FIRST,
                                             ends_on=LAST) == shared['duties']
    assert len(loads) == 2 + len(METRICS)
    # Another API process has none of this process's builds: it reads the stored ids instead.
    fairness_service._eligibility_cache.clear()
    with transaction(engine) as db:
        assert fairness_service.distribution(db, actor_for(h, db), 'hours', starts_on=FIRST,
                                             ends_on=LAST) == shared['hours']
    assert len(loads) == 2 + len(METRICS)
    with transaction(engine) as db:
        stored = db.scalars(select(m.WorkspaceReadProjection.value).where(
            m.WorkspaceReadProjection.kind == 'fairness_eligible')).all()
    assert stored and all(set(value) == {'published', 'has_shifts', 'eligible_ids'} for value in stored)
    assert {pid for value in stored for pid in value['eligible_ids']} <= {a, b}
    # A who filter is answered from the same set as an intersection.
    who = '{"match": "all", "conditions": [{"field": "person_ids", "op": "any", "values": ["%s", "%s"]}]}' % (a, c)
    filtered = h.get('coordinator', '/api/fairness/distribution?metric=duties&who=' + who + PERIOD)
    assert [r['person_id'] for r in filtered['people']] == [a] and len(loads) == 2 + len(METRICS)


def test_shared_eligibility_follows_publications_and_inputs(h, monkeypatch):
    a, b, c = h.seed['people']
    h.publish(session(h, h.workspace(start='2026-10-01', end='2026-10-08'), 4, [a]))
    loads = counting(monkeypatch, 'published_snapshots')
    url = '/api/fairness/distribution?metric=duties' + PERIOD
    before = h.get('coordinator', url)
    h.get('coordinator', '/api/fairness/distribution?metric=hours' + PERIOD)
    assert len(loads) == 1
    h.publish(session(h, h.workspace(start='2026-10-08', end='2026-10-15'), 9, [b]))
    after = h.get('coordinator', url)
    assert len(loads) == 2 and after != before
    with transaction(h.app.state.engine, write=True) as db:
        for row in db.scalars(select(m.Eligibility).where(m.Eligibility.person_id == c)):
            row.ends_on = date(2026, 10, 1)
    narrowed = h.get('coordinator', url)
    assert len(loads) == 3 and c not in {r['person_id'] for r in narrowed['people']}
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.Availability(department_id=h.seed['department_id'], person_id=b, kind='approved_leave',
                              private_reason='', recorded_by=h.seed['identities']['coordinator'],
                              start=datetime(2026, 10, 20, tzinfo=timezone.utc),
                              end=datetime(2026, 10, 22, tzinfo=timezone.utc)))
    h.get('coordinator', url)
    assert len(loads) == 4


def test_shared_reads_keep_departments_organisations_and_staff_apart(h):
    a, b, _ = h.seed['people']
    h.publish(session(h, h.workspace(), 4, [a, b]))
    engine = h.app.state.engine
    with transaction(engine, write=True) as db:
        other_org = m.Organisation(name='Second synthetic organisation', timezone='UTC', week_start=1)
        db.add(other_org)
        db.flush()
        departments = [m.Department(organisation_id=h.seed['organisation_id'], name='Synthetic sibling department'),
                       m.Department(organisation_id=other_org.id, name='Synthetic other organisation department')]
        db.add_all(departments)
        db.flush()
        outsider = m.Person(organisation_id=other_org.id, display_name='Synthetic outside colleague')
        db.add(outsider)
        db.flush()
        targets = [(department.id, department.organisation_id) for department in departments]
        outsider_id = outsider.id
    with transaction(engine) as db:
        home = fairness_service.department_data(db, actor_for(h, db), FIRST, LAST, include_offers=True)
        read = []
        for department_id, organisation_id in targets:
            actor = Actor(h.seed['identities']['coordinator'], department_id, organisation_id, 'Synthetic viewer',
                          frozenset({'coordinator'}), None, '')
            read.append(fairness_service.department_data(db, actor, FIRST, LAST, include_offers=True))
    sibling, foreign = read
    assert home['department']['id'] == h.seed['department_id'] and home['memberships']
    assert sibling['department']['id'] == targets[0][0] and sibling['memberships'] == [] and not sibling['types']
    assert foreign['department']['id'] == targets[1][0] and set(foreign['people']) == {outsider_id}
    assert outsider_id not in home['people'] and not set(home['people']) & set(foreign['people'])
    # Staff still see only their own row of the shared audience.
    url = '/api/fairness/distribution?metric=duties' + PERIOD
    everyone = h.get('coordinator', url)['people']
    own = h.get('staff', url)['people']
    assert own == [row for row in everyone if row['person_id'] == a] and len(everyone) > 1


def test_single_flight_builds_once_for_concurrent_readers_and_recovers_from_failure(monkeypatch):
    cache, building, key = OrderedDict(), {}, ('synthetic', 1)
    release, builds, results = Event(), [], []
    start = Barrier(5)

    def build():
        builds.append(1)
        release.wait(5)
        return {'eligible_ids': ['synthetic-person']}

    def reader():
        start.wait()
        results.append(fairness_service._single_flight(cache, building, key, build))
    threads = [Thread(target=reader) for _ in range(4)]
    for thread in threads:
        thread.start()
    start.wait()
    release.set()
    for thread in threads:
        thread.join(10)
    assert len(builds) == 1 and len(results) == 4 and all(r is results[0] for r in results) and not building

    failing, recovered = Event(), []

    def broken():
        failing.wait(5)
        raise RuntimeError('synthetic build failure')

    def owner():
        with pytest.raises(RuntimeError):
            fairness_service._single_flight(cache, building, ('broken',), broken)
    first = Thread(target=owner)
    first.start()
    while ('broken',) not in building:
        Event().wait(0.01)
    second = Thread(target=lambda: recovered.append(
        fairness_service._single_flight(cache, building, ('broken',), lambda: 'rebuilt')))
    second.start()
    failing.set()
    first.join(10), second.join(10)
    assert recovered == ['rebuilt'] and not building

    monkeypatch.setattr(fairness_service, 'FAIRNESS_CACHE_ENTRIES', 3)
    for n in range(6):
        fairness_service._single_flight(cache, building, ('bounded', n), lambda n=n: n)
    assert len(cache) == 3 and list(cache) == [('bounded', 3), ('bounded', 4), ('bounded', 5)]
