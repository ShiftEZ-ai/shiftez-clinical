"""Fairness goals: one snapshot per cold read, one build per concurrent miss, shared planner bodies, local-day keys."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Event, Lock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from apps.api import models as m, snapshots
from apps.api.db import transaction
from apps.api.services import fairness
from packages.contracts.schemas import ROLE_NAMES
from tests.governance_support import identity, second_department
from tests.test_fairness import goal, session

ROUTE = '/api/fairness/goals'
BACKENDS = ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)]
PLANNERS = tuple(role for role in ROLE_NAMES if role in fairness.READERS)


def published_rota(h, monkeypatch, moment=datetime(2026, 10, 5, 9, tzinfo=timezone.utc)):
    a, b, _ = h.seed['people']
    policy = goal(h, metric='duties', period='month')
    workspace = session(h, session(h, h.workspace(), 4, [a, b]), 6, [a])
    h.publish(workspace)
    monkeypatch.setattr(fairness, 'clock_now', lambda: moment)
    return workspace, policy


def legacy_fresh(h, workspace_id):
    """The freshness verdict as a second full snapshot computed it before the goals read reused its own."""
    from apps.api.services.planning import complete_check
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, workspace_id)
        data = snapshots.domain_snapshot(db, row)
        return complete_check(row.validation, data, data['department'].get('generation_defaults'))


def projection_rows(h, workspace_id):
    with transaction(h.app.state.engine) as db:
        C = m.WorkspaceReadProjection
        return db.execute(select(C.audience, C.stamp, C.value).where(
            C.workspace_id == workspace_id, C.kind == 'fairness_goals')).all()


def counted_builds(monkeypatch):
    builds, original = [], fairness._goals_uncached

    def counted(db, actor, *args):
        builds.append(sorted(actor.roles))
        return original(db, actor, *args)

    monkeypatch.setattr(fairness, '_goals_uncached', counted)
    return builds


def own_client(h, role):
    """A separate client per thread, signed in as `role`."""
    client = TestClient(h.app, base_url=h.settings.public_origin)
    client.headers.update(h.client(role).headers)
    client.cookies.update(h.client(role).cookies)
    return client


@pytest.mark.parametrize('h', BACKENDS, indirect=True)
def test_named_goals_follow_first_baseline_without_a_separate_lookup(h, monkeypatch):
    from apps.api import workspace_baselines
    from tests.test_lifecycle_read_stamp import legacy_draft

    draft = legacy_draft(h)
    path = ROUTE + '?workspace_id=' + draft['id']
    client = h.client('coordinator')
    builds = counted_builds(monkeypatch)
    before = client.get(path)
    assert before.status_code == 200 and len(builds) == 1
    h.command('coordinator', 'workspace.baseline.capture', {'reason': 'Capture the first baseline'},
              draft['id'], draft['revision'], hydrate_validation=False)
    after = client.get(path, headers={'If-None-Match': before.headers['etag']})
    assert after.status_code == 200 and len(builds) == 2
    assert after.headers['etag'] != before.headers['etag']
    assert after.json() == h.get('coordinator', path)
    assert len(builds) == 2
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Workspace, draft['id']).revision == draft['revision']

    def unexpected_lookup(*args, **kwargs):
        pytest.fail('The goals validator already fetched the latest baseline identity')

    monkeypatch.setattr(workspace_baselines, 'latest', unexpected_lookup)
    assert client.get(path, headers={'If-None-Match': after.headers['etag']}).status_code == 304


@pytest.mark.parametrize('h', BACKENDS, indirect=True)
def test_published_goals_build_one_snapshot_with_the_same_schedule_currency(h, monkeypatch):
    workspace, _ = published_rota(h, monkeypatch)
    expected = legacy_fresh(h, workspace['id'])
    acquired, original = [], snapshots._domain_snapshot

    def once(*args, **kwargs):
        acquired.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(snapshots, '_domain_snapshot', once)
    cold = h.get('coordinator', ROUTE)
    assert cold['workspace']['id'] == workspace['id'] and cold['workspace']['status'] == 'published'
    assert acquired == [1]
    assert cold['schedule'] is not None and cold['schedule']['fresh'] is expected
    named = h.get('coordinator', ROUTE + '?workspace_id=' + workspace['id'])
    assert named == cold and acquired == [1]

    draft = session(h, h.workspace('Checked draft', '2026-10-11', '2026-10-18'), 12, [h.seed['people'][0]])
    assert legacy_fresh(h, draft['id']) is True
    acquired.clear()
    checked = h.get('coordinator', ROUTE + '?workspace_id=' + draft['id'])
    assert checked['schedule']['fresh'] is True and acquired == [1]


def test_schedule_currency_matches_the_full_snapshot_verdict_for_uncovered_duties(h):
    a = h.seed['people'][0]
    workspace = session(h, session(h, h.workspace('Draft currency'), 4, [a]), 5, [a])
    path = ROUTE + '?workspace_id=' + workspace['id']
    assert h.get('coordinator', path)['schedule']['fresh'] is True is legacy_fresh(h, workspace['id'])
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Workspace, workspace['id'])
        # A check that no longer covers each of the rota's own duties is not current, whatever its inputs.
        row.validation = {**row.validation, 'coverage': row.validation['coverage'][1:]}
        row.revision += 1
    assert legacy_fresh(h, workspace['id']) is False
    assert h.get('coordinator', path)['schedule']['fresh'] is False


@pytest.mark.parametrize('h', BACKENDS, indirect=True)
def test_concurrent_cold_goal_reads_build_once_and_answer_identically(h, monkeypatch):
    workspace, _ = published_rota(h, monkeypatch)
    paths = [(role, ROUTE + suffix) for role in ('coordinator', 'admin')
             for suffix in ('', '?workspace_id=' + workspace['id'])]
    clients = [own_client(h, role) for role, _ in paths]
    started, release, waiters_ready, mutex = Event(), Event(), Event(), Lock()
    waits, builds, original = [], [], fairness._goals_uncached

    class Flight(fairness._GoalsBuild):
        def __init__(self):
            super().__init__()
            outer = self.event

            class Counted:
                def wait(self, timeout):
                    with mutex:
                        waits.append(True)
                        if len(waits) == len(paths) - 1:
                            waiters_ready.set()
                    return outer.wait(timeout)

                def set(self):
                    outer.set()

            self.event = Counted()

    def gated(*args):
        builds.append(True)
        started.set()
        assert release.wait(60), 'the test must release the owner build'
        return original(*args)

    def read(index):
        response = clients[index].get(paths[index][1])
        assert response.status_code == 200, response.text
        return response.content

    copies, deepcopy = [], fairness.deepcopy

    def copied(value):
        copies.append(value)
        return deepcopy(value)

    monkeypatch.setattr(fairness, '_GoalsBuild', Flight)
    monkeypatch.setattr(fairness, '_goals_uncached', gated)
    monkeypatch.setattr(fairness, 'deepcopy', copied)
    with ThreadPoolExecutor(max_workers=len(paths)) as executor:
        owner = executor.submit(read, 0)
        assert started.wait(60), 'the first cold read must start the build'
        others = [executor.submit(read, index) for index in range(1, len(paths))]
        assert waiters_ready.wait(60), 'every other cold read must join the build in flight'
        release.set()
        bodies = [owner.result(60)] + [future.result(60) for future in others]
    assert builds == [True] and len(waits) == len(paths) - 1
    assert len(set(bodies)) == 1
    # Each waiter serialised its own copy of the owner's body, never the shared object.
    assert len(copies) == len(paths) - 1 and all(value is copies[0] for value in copies)
    [row] = projection_rows(h, workspace['id'])
    assert row.value['workspace']['id'] == workspace['id']
    body = own_client(h, 'coordinator').get(paths[0][1]).json()
    assert row.value == body and all(own_client(h, role).get(path).json() == body for role, path in paths)
    assert builds == [True] and not fairness._goals_building


def test_a_waiter_reads_for_itself_when_the_owner_stalls_or_fails(h, monkeypatch):
    workspace, _ = published_rota(h, monkeypatch)
    started, release, joined = Event(), Event(), Event()
    original = fairness._goals_uncached
    outcome = {'refuse': False}

    class Flight(fairness._GoalsBuild):
        def __init__(self):
            super().__init__()
            outer = self.event

            class Joined:
                def wait(self, timeout):
                    joined.set()
                    return outer.wait(timeout)

                def set(self):
                    outer.set()

            self.event = Joined()

    builds = []

    def gated(*args):
        builds.append(True)
        started.set()
        assert release.wait(60), 'the test must release the owner build'
        if outcome['refuse']:
            fairness.require(False, 'SYNTHETIC_REFUSAL', 'Synthetic refusal', 409)
        return original(*args)

    monkeypatch.setattr(fairness, '_GoalsBuild', Flight)
    monkeypatch.setattr(fairness, '_goals_uncached', gated)
    monkeypatch.setattr(fairness, 'FAIRNESS_BUILD_WAIT_SECONDS', 0)

    def race(role):
        for event in (started, release, joined):
            event.clear()
        with ThreadPoolExecutor(max_workers=2) as executor:
            owner = executor.submit(own_client(h, role).get, ROUTE)
            assert started.wait(60), 'the first cold read must start the build'
            waiter = executor.submit(own_client(h, role).get, ROUTE)
            assert joined.wait(60), 'the second cold read must join the build in flight'
            release.set()
            return owner.result(60), waiter.result(60)

    # A bounded wait that runs out never serves a partial or older body: the waiter computes its own.
    owner, stalled = race('coordinator')
    assert owner.status_code == stalled.status_code == 200
    assert owner.json() == stalled.json() and len(builds) == 2
    assert not fairness._goals_building

    monkeypatch.setattr(fairness, 'FAIRNESS_BUILD_WAIT_SECONDS', 60)
    outcome['refuse'] = True
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    builds.clear()
    owner, waiter = race('admin')
    # A failed owner never leaves its waiters hanging; each gets its own (here equally refused) answer.
    assert owner.status_code == waiter.status_code == 409
    assert owner.json()['error']['code'] == waiter.json()['error']['code'] == 'SYNTHETIC_REFUSAL'
    assert len(builds) == 2 and not fairness._goals_building


def test_planners_share_one_body_and_staff_keep_their_own_rows(h, monkeypatch):
    identity(h, 'programme_lead', ['programme_lead'])
    a, b, c = h.seed['people']
    workspace, policy = published_rota(h, monkeypatch)
    builds = counted_builds(monkeypatch)
    responses = {role: h.client(role).get(ROUTE) for role in PLANNERS}
    assert set(PLANNERS) == {'coordinator', 'approver', 'admin', 'auditor', 'programme_lead'}
    assert all(response.status_code == 200 for response in responses.values())
    bodies = {response.content for response in responses.values()}
    tags = {response.headers['etag'] for response in responses.values()}
    assert len(bodies) == 1 and len(tags) == 1 and len(builds) == 1
    planner = responses['coordinator'].json()
    card = next(report for report in planner['goals'] if report['policy_id'] == policy['id'])
    assert {row['person_id'] for row in card['people']} == {a, b, c}
    assert planner['schedule'] is not None and planner['score_trend']

    staff = h.client('staff').get(ROUTE)
    assert staff.status_code == 200 and staff.headers['etag'] not in tags and len(builds) == 2
    mine = staff.json()
    assert mine['schedule'] is None and mine['score_trend'] == []
    own = next(report for report in mine['goals'] if report['policy_id'] == policy['id'])
    assert own['score'] is None and own['trend'] == []
    assert {row['person_id'] for row in own['people']} == {a}
    assert all(row['person_id'] == a for report in mine['goals'] for row in report['people'] + report['pairs'])
    rows = projection_rows(h, workspace['id'])
    assert len(rows) == 2 and len({row.audience for row in rows}) == 2
    # The body is keyed by the rota it reads, so a named planner read reuses the default read's row.
    named = h.client('approver').get(ROUTE + '?workspace_id=' + workspace['id'])
    assert named.json() == planner and named.headers['etag'] in {row.stamp for row in rows} and len(builds) == 2
    # A planner validator never answers the staff read.
    assert h.client('staff').get(ROUTE, headers={'if-none-match': next(iter(tags))}).status_code == 200
    assert h.client('staff').get(ROUTE + '?workspace_id=' + workspace['id']).status_code == 403

    # A revision bump is a genuinely cold read for each audience, then shared again.
    with transaction(h.app.state.engine, write=True) as db:
        organisation = db.get(m.Organisation, h.seed['organisation_id'])
        before = organisation.input_revision
        organisation.input_revision += 1
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Organisation, h.seed['organisation_id']).input_revision == before + 1
    count = len(builds)
    changed = {role: h.client(role).get(ROUTE, headers={'if-none-match': next(iter(tags))}) for role in PLANNERS}
    assert {response.status_code for response in changed.values()} == {200}
    assert len({response.headers['etag'] for response in changed.values()}) == 1
    assert next(iter(changed.values())).headers['etag'] not in tags
    assert len(builds) == count + 1
    assert len(projection_rows(h, workspace['id'])) == 2


def test_other_departments_and_organisations_never_reach_the_shared_body(h, monkeypatch):
    from apps.api.auth import PASSWORDS
    from tests.conftest import TEST_PASSWORD
    from tests.test_organisation_isolation import second_organisation

    workspace, _ = published_rota(h, monkeypatch)
    builds = counted_builds(monkeypatch)
    shared = h.client('coordinator').get(ROUTE)
    assert shared.status_code == 200 and len(builds) == 1
    second_department(h)
    with transaction(h.app.state.engine, write=True) as db:
        other = second_organisation(db, PASSWORDS.hash(TEST_PASSWORD))
    h.seed['identities'].update(other['identities'])
    for role in ('separate-admin', 'b_coordinator', 'b_admin', 'b_staff'):
        client = h.client(role)
        default = client.get(ROUTE, headers={'if-none-match': shared.headers['etag']})
        assert default.status_code == 200, (role, default.text)
        assert default.json() == {'workspace': None, 'goals': [], 'schedule': None, 'score_trend': []}
        assert default.headers['etag'] != shared.headers['etag']
        assert client.get(ROUTE + '?workspace_id=' + workspace['id']).status_code in {403, 404}
    assert len(builds) == 1 and len(projection_rows(h, workspace['id'])) == 1


@pytest.mark.parametrize('h', BACKENDS, indirect=True)
def test_default_goals_follow_the_organisation_local_day_across_midnight(h, monkeypatch):
    a, b, _ = h.seed['people']
    goal(h, metric='duties', period='month')
    first = session(h, h.workspace('Week one'), 4, [a, b])
    h.publish(first)
    second = session(h, h.workspace('Week two', '2026-10-11', '2026-10-18'), 12, [a])
    h.publish(second)
    # The fixture organisation is two hours ahead of UTC: both moments share one UTC date.
    moment = {'now': datetime(2026, 10, 10, 21, 30, tzinfo=timezone.utc)}
    monkeypatch.setattr(fairness, 'clock_now', lambda: moment['now'])
    client = h.client('coordinator')
    before = client.get(ROUTE)
    assert before.status_code == 200 and before.json()['workspace']['id'] == first['id']
    assert client.get(ROUTE, headers={'if-none-match': before.headers['etag']}).status_code == 304
    moment['now'] = datetime(2026, 10, 10, 22, 30, tzinfo=timezone.utc)
    after = client.get(ROUTE, headers={'if-none-match': before.headers['etag']})
    assert after.status_code == 200 and after.headers['etag'] != before.headers['etag']
    assert after.json()['workspace']['id'] == second['id']
    assert client.get(ROUTE, headers={'if-none-match': after.headers['etag']}).status_code == 304
    with transaction(h.app.state.engine) as db:
        C = m.WorkspaceReadProjection
        stored = db.scalar(select(func.count()).select_from(C).where(C.kind == 'fairness_goals'))
    assert stored == 2
