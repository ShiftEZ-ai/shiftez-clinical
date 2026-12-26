"""Governed named leadership: safety intersection, cutover and historical preservation."""
import copy
from datetime import date
from types import SimpleNamespace
import uuid

import pytest
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import DBAPIError
from apps.api import models as m
from apps.api.db import transaction
from apps.api.serialization import record
from packages.contracts import schemas as s
from packages.domain import leadership
from packages.domain.conditions import active_rules
from packages.domain.time import aware
from packages.domain.validation import evaluate
from packages.domain.cp_sat import generate
from packages.domain.generation import generate as greedy
from .governance_support import identity, retire_rule, second_department
from .unit_seed import (
    PgTemplatePool,
    SqliteScenarioPool,
    fast_publish,
    fast_shift,
    fast_workspace,
    restore_scenario,
)

pytestmark = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)


def _preauth(harness):
    for role in ('coordinator', 'approver', 'staff', 'admin'):
        harness.client(role)


@pytest.fixture(scope='module')
def _governed_leadership_sqlite_pool(tmp_path_factory, database_template):
    template_path, seed = database_template
    pool = SqliteScenarioPool(
        tmp_path_factory.mktemp('governed-leadership'),
        template_path,
        seed,
        base_setup=_preauth,
    )
    try:
        yield pool
    finally:
        pool.close()


@pytest.fixture
def h(request, _governed_leadership_sqlite_pool):
    if getattr(request, 'param', 'sqlite') == 'postgresql':
        return request.getfixturevalue('pg')
    return _governed_leadership_sqlite_pool.prepare_test()


@pytest.fixture(scope='module')
def _governed_leadership_pg_pool(postgres_worker_url, postgres_template):
    template_url, seed = postgres_template
    pool = PgTemplatePool(postgres_worker_url, template_url, seed, base_setup=_preauth)
    try:
        yield pool
    finally:
        pool.close()


@pytest.fixture
def pg(_governed_leadership_pg_pool):
    with _governed_leadership_pg_pool.test_harness() as harness:
        yield harness

START, END = '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00'


def line(typ, people=(), minimum=1, maximum=1, continuity='whole_duty', **kw):
    return {'id': str(uuid.uuid4()), 'where': {'match': 'all', 'conditions': [
        {'field': 'assignment_type_ids', 'op': 'any', 'values': [typ]}]},
        'who': {'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': list(people)}]} if people else None,
        'numbers': {'min': {'value': minimum, 'level': 'mandatory'},
                    **({'max': {'value': maximum, 'level': 'mandatory'}} if maximum is not None else {})},
        'settings': {'team_lead_requirement': {'continuity': continuity}}, **kw}


def ordered_line(typ, *groups, continuity='whole_duty', count_scope='duty', **kwargs):
    row = line(typ, continuity=continuity, **kwargs)
    row['settings']['team_lead_requirement'].update(count_scope=count_scope, selection_order=[
        {'conditions': [{'field': 'person_ids', 'values': list(group)}]} for group in groups])
    return row


def proposal(h, lines, *, role='coordinator', **kw):
    return h.command(role, 'rule.propose', {'catalogue_id': 'team_leads', 'catalogue_version': 1,
        'lines': lines, 'reason': 'Fictional independently reviewed leadership', **kw})['record']


def activate(h, p, *, role='approver'):
    return h.command(role, 'policy.activate', {'reason': 'Independent fictional review'}, p['id'], p['revision'])['records'][0]


@pytest.fixture(autouse=True)
def refresh_leadership_baseline(h, monkeypatch):
    """These pre-baseline fixtures add reviewed inputs after draft creation; refresh before each read."""
    original = h.snapshot
    def snapshot(workspace):
        with transaction(h.app.state.engine) as db:
            status = db.get(m.Workspace, workspace['id']).status
        if status != 'draft':
            return original(workspace)
        preview = h.command('coordinator', 'workspace.baseline.refresh.preview', {}, workspace['id'], workspace['revision'])
        if preview['changes']:
            refreshed = h.command('coordinator', 'workspace.baseline.refresh.apply', {
                'expected_baseline_hash': preview['baseline']['snapshot_hash'],
                'expected_comparison_hash': preview['comparison_hash'],
                'decisions': {source: 'use_department' for source in preview['conflicts']},
                'reason': 'Refresh the leadership fixture baseline after reviewed input changes'},
                workspace['id'], workspace['revision'])['workspace']
            workspace.update(refreshed)
        return original(workspace)
    monkeypatch.setattr(h, 'snapshot', snapshot)


def current_snapshot(h, workspace):
    from apps.api.snapshots import domain_snapshot
    with transaction(h.app.state.engine) as db:
        return domain_snapshot(db, db.get(m.Workspace, workspace['id']), current_scheduling=True)


def _build_prepared(h, people=()):
    typ = h.configure('assignment_types', {'name': 'Governed duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 2, 'maximum': 3}], 'allow_shared_services': True,
                       'shared_duty_reason': 'Single shared fictional team'}})['record']
    w = fast_shift(h, fast_workspace(h), typ=typ['id'], people=list(people))['workspace']
    return typ, w


def prepared(h, people=()):
    key = ('prepared', tuple(people))
    return restore_scenario(h, key, lambda t: _build_prepared(t, people))


def errors(data):
    return [f for f in evaluate(data)['findings'] if f['severity'] == 'error' and f['code'].startswith('LEAD')]


def test_governed_leader_obligation_and_intersection(h):
    a,b,c = h.seed['people']
    typ,w = prepared(h, [a,b,c])
    active = activate(h, proposal(h, [line(typ['id'], [a,b]), line(typ['id'], [b,c])]))
    data = h.snapshot(w)
    assert len(errors(data)) == 2  # zero flags; both obligations survive
    shift = data['shifts'][0]
    next(p for p in shift['participants'] if p['person_id'] == b)['team_lead'] = True
    assert not errors(data)
    next(p for p in shift['participants'] if p['person_id'] == a)['team_lead'] = True
    assert {f['code'] for f in errors(data)} == {'LEAD_GAP', 'LEAD_NOT_QUALIFIED'}
    assert all(f['rule_id'] == active['id'] for f in errors(data))
    assert all((f.get('detail') or {}).get('lead_sources') for f in errors(data))
    # A qualification-empty person set cannot erase the duty obligation.
    empty = copy.deepcopy(data)
    empty['shifts'][0]['participants'] = []
    empty['people'] = {}
    assert len(errors(empty)) == 2


def test_solver_and_greedy_name_governed_leader(h):
    a,b,c = h.seed['people']
    typ,w = prepared(h)
    activate(h, proposal(h, [line(typ['id'], [c])]))
    data = h.snapshot(w)
    solved = generate(copy.deepcopy(data), 10, workers=1)
    assert solved['status'] == 'candidate_feasible', solved
    assert [r['participant']['person_id'] for r in solved['additions'] if r['participant']['team_lead']] == [c]
    result = greedy(data, 20)
    assert result['validation']['valid'], result['validation']['findings']
    assert [r['participant']['person_id'] for r in result['additions'] if r['participant'].get('team_lead')] == [c]


def _build_legacy_type(h, lead=None):
    """Historical data fixture, deliberately bypassing today's authoring boundary."""
    typ = h.configure('assignment_types', {'name': 'Frozen historical duty', 'starts_on': '2020-01-01',
                        'definition': {'requirements': [{'minimum': 1, 'maximum': 3}]}})['record']
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.AssignmentType, typ['id'])
        row.definition = {**row.definition, 'lead': s.TeamLead.model_validate(lead or {}).model_dump(mode='json')}
        row.revision += 1
        typ = record(row)
    return typ


def legacy_type(h, lead=None):
    """Historical data fixture, deliberately bypassing today's authoring boundary."""
    if lead is None:
        return restore_scenario(h, ('legacy_type', None), _build_legacy_type)
    return _build_legacy_type(h, lead=lead)


def test_type_authoring_cannot_bypass_rules_or_undo(h):
    typ = legacy_type(h)
    base = {key: typ[key] for key in ('name','starts_on','definition')}
    for change in [{'minimum': 0}, {'category_ids': [str(uuid.uuid4())]}]:
        value = copy.deepcopy(base)
        value['definition']['lead'].update(change)
        refusal = h.configure('assignment_types', value, typ['id'], typ['revision'], status=422)
        assert refusal['error']['code'] == 'USE_RULE_CATALOGUE'
    value = copy.deepcopy(base)
    del value['definition']['lead']
    value['name'] = 'Unrelated rename'
    updated = h.configure('assignment_types', value, typ['id'], typ['revision'])['record']
    assert updated['definition']['lead'] == typ['definition']['lead']


def test_conversion_is_equivalent_independent_and_never_resurrects(h):
    from apps.api.services.leadership import conversion_plan
    typ = legacy_type(h)
    a = h.seed['people'][0]
    w = fast_shift(h, fast_workspace(h), typ=typ['id'], people=[{'person_id': a, 'start': START, 'end': END, 'team_lead': True}])['workspace']
    before = current_snapshot(h, w)
    actor = SimpleNamespace(department_id=typ['department_id'])
    with transaction(h.app.state.engine) as db:
        plan = conversion_plan(db, actor, '2026-10-04')
    p = proposal(h, plan['lines'], legacy_lead_conversion=plan['legacy_lead_conversion'])
    # Proposal never claims ownership or changes evaluation.
    assert current_snapshot(h, w)['type_lead_ownership'] == []
    current = activate(h, p)
    after = current_snapshot(h, w)
    assert len(after['type_lead_ownership']) == 1
    assert not errors(before) and not errors(after)
    from packages.domain.rule_migration_proof import leadership_proof
    proof = leadership_proof(before, after)
    assert proof['identical'], {key: value for key, value in proof.items() if isinstance(value, dict) and not value.get('equal')}
    missing = [copy.deepcopy(data) for data in (before, after)]
    for data in missing:
        data['shifts'][0]['participants'][0]['team_lead'] = False
    gap_proof = leadership_proof(*missing, model=False)
    assert all(gap_proof[key]['equal'] for key in ('role_semantics', 'findings', 'quota', 'fairness', 'score')), gap_proof

    assert leadership.summary(after, after['shifts'][0])['continuity'] == 'continuous'
    receipts = copy.deepcopy(after['type_lead_ownership'])
    # Even with no effective rule, the obsolete type cannot regain ownership.
    after['policies'] = [row for row in after['policies'] if row['id'] != current['id']]
    assert leadership.summary(after, after['shifts'][0]) is None
    assert after['type_lead_ownership'] == receipts
    with pytest.raises(DBAPIError, match="immutable leadership evidence"):
        with transaction(h.app.state.engine, write=True) as db:
            db.execute(update(m.TypeLeadOwnership).values(source_lead_hash='rewritten'))


def test_conversion_discovery_tracks_only_unowned_legacy_sources(h):
    def shown():
        page = h.get('coordinator', '/api/rules/catalogue')
        entry = next(row for row in page['entries'] if row['id'] == 'team_leads')
        detail = h.get('coordinator', '/api/rules/catalogue/team_leads/detail')['entry']
        assert entry['legacy_leads'] == detail['legacy_leads']
        assert all('legacy_leads' not in row for row in page['entries'] if row['id'] != 'team_leads')
        return entry['legacy_leads']

    assert shown() == 0
    legacy_type(h)
    with transaction(h.app.state.engine) as db:
        revision = db.scalar(select(m.Organisation.input_revision))
    assert shown() == 1
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(m.Organisation.input_revision)) == revision
    preview = h.client('coordinator').post('/api/rules/catalogue/team_leads/check',
        json={'legacy_effective_on': '2026-10-04'})
    assert preview.status_code == 200, preview.text
    plan = preview.json()
    waiting = proposal(h, plan['lines'], legacy_lead_conversion=plan['legacy_lead_conversion'])
    assert shown() == 0
    current = activate(h, waiting)
    assert shown() == 0
    retire_rule(h, current, 'Retire governed conversion')
    assert shown() == 0


def _build_conflict_ownership(h):
    from apps.api.services.leadership import conversion_plan
    typ = _build_legacy_type(h)
    with transaction(h.app.state.engine) as db:
        plan = conversion_plan(db, SimpleNamespace(department_id=typ['department_id']), '2026-10-04')
    activate(h, proposal(h, plan['lines'], legacy_lead_conversion=plan['legacy_lead_conversion']))
    return typ


@pytest.mark.parametrize('conflict', ['primary_key', 'department_type'])
def test_conflict_cannot_rewrite_approved_ownership(h, conflict):
    restore_scenario(h, 'conflict_ownership', _build_conflict_ownership)
    sqlite = h.app.state.engine.dialect.name == 'sqlite'
    with transaction(h.app.state.engine) as db:
        table = m.TypeLeadOwnership.__table__
        original = dict(db.execute(select(table)).mappings().one())
        if sqlite:
            assert db.connection().exec_driver_sql('PRAGMA recursive_triggers').scalar_one() == 0
    changed = {**original, 'source_lead_hash': 'c' * 64}
    if conflict == 'primary_key':
        other = h.configure('assignment_types', {'name': 'Other provenance source',
            'starts_on': '2020-01-01', 'definition': {}})['record']
        with transaction(h.app.state.engine) as db:
            history_id = db.scalar(select(m.DefinitionHistory.id).where(m.DefinitionHistory.object_id == other['id'],
                m.DefinitionHistory.object_revision == other['revision']))
            assert history_id is not None
        changed.update(assignment_type_id=other['id'], source_history_id=history_id, source_type_revision=other['revision'])
    else:
        changed['id'] = str(uuid.uuid4())
    if sqlite:
        statement = table.insert().prefix_with('OR REPLACE').values(**changed)
    else:
        attempt = pg_insert(table).values(**changed)
        conflict_columns = ('id',) if conflict == 'primary_key' else ('department_id', 'assignment_type_id')
        statement = attempt.on_conflict_do_update(
            index_elements=conflict_columns, set_={column: attempt.excluded[column] for column in changed})
    with pytest.raises(DBAPIError, match='invalid leadership provenance'):
        with transaction(h.app.state.engine, write=True) as db:
            db.execute(statement)
    with transaction(h.app.state.engine) as db:
        assert dict(db.execute(select(table)).mappings().one()) == original


def test_new_whole_duty_requires_same_people_legacy_continuous_allows_handover(h):
    a,b,c = h.seed['people']
    typ,w = prepared(h,[a,b])
    activate(h, proposal(h,[line(typ['id'])]))
    data = h.snapshot(w)
    ps = data['shifts'][0]['participants']
    ps[0].update(end='2026-10-04T10:00:00+02:00',team_lead=True)
    ps[1].update(start='2026-10-04T10:00:00+02:00',team_lead=True)
    assert errors(data)
    for policy in data['policies']:
        if policy['definition']['rule'].get('id') == 'team_leads':
            policy['definition']['rule']['lines'][0]['settings']['team_lead_requirement']['continuity'] = 'continuous'
    assert not errors(data)


def test_cancel_before_resume_decode(h, monkeypatch):
    from packages.domain import solver_resume
    _,w = prepared(h)
    called=[]
    monkeypatch.setattr(solver_resume, 'decompress_state', lambda state, **kw: called.append('decode'))
    result = generate(h.snapshot(w), 10, cancelled=lambda: True, resume_state={'encoding':'invalid'})
    assert result['status'] == 'cancelled' and called == []


def context_actor(h, role='coordinator'):
    from apps.api.auth import Actor
    with transaction(h.app.state.engine) as db:
        department = db.get(m.Department, h.seed['department_id'])
        return Actor(h.seed['identities'][role], department.id, department.organisation_id, 'Fictional reviewer',
                     frozenset({role}), None, str(uuid.uuid4()))


def test_read_only_context_includes_assigned_people_and_is_repeatable(h):
    from apps.api.services.leadership import lead_context
    from apps.api.errors import Problem
    a,b,c = h.seed['people']
    typ,w = prepared(h,[a,b])
    activate(h, proposal(h,[line(typ['id'],[b])]))
    shift = h.snapshot(w)['shifts'][0]
    proposed = {k: shift[k] for k in s.ShiftInput.model_fields if k in shift}
    proposed['participants'] = [{k: p[k] for k in s.ParticipantInput.model_fields if k in p}
                                for p in shift['participants']]
    value = s.LeadContextInput(shift=proposed,
                               shift_id=shift['id'], person_ids=[a,b])
    actor = context_actor(h)
    with transaction(h.app.state.engine) as db:
        before = db.scalar(select(m.Organisation.input_revision))
        result = lead_context(db, actor, w['id'], value)
        again = lead_context(db, actor, w['id'], value)
        assert result == again
        assert {p.person_id:p.can_lead for p in result.people} == {a:False,b:True}
        assert all(seg.enabled and seg.minimum == seg.maximum == 1 for seg in result.segments)
        assert db.scalar(select(m.Organisation.input_revision)) == before
        with pytest.raises(Problem):
            lead_context(db, context_actor(h,'staff'), w['id'], value)
    path = f"/api/workspaces/{w['id']}/lead-context"
    response = h.client('coordinator').post(path, json=value.model_dump(mode='json'))
    assert response.status_code == 200, response.text
    assert s.LeadContext.model_validate(response.json()) == result
    assert h.client('staff').post(path, json=value.model_dump(mode='json')).status_code == 403
    foreign = value.model_dump(mode='json') | {'person_ids': [str(uuid.uuid4())]}
    assert h.client('coordinator').post(path, json=foreign).status_code == 404


def test_planner_lead_context_and_fill_options_use_proposed_attendance(h):
    first, fallback, _ = h.seed['people']
    typ, workspace = prepared(h, [first])
    requirement = ordered_line(typ['id'], [first], [fallback])
    active = activate(h, proposal(h, [requirement]))
    [shift] = h.snapshot(workspace)['shifts']
    [senior] = shift['participants']
    proposed = {key: shift[key] for key in s.ShiftInput.model_fields if key in shift}
    senior_input = {key: senior[key] for key in s.ParticipantInput.model_fields if key in senior}
    junior_input = {'person_id': fallback, 'start': shift['start'], 'end': shift['end']}
    client = h.client('coordinator')
    path = f"/api/workspaces/{workspace['id']}/lead-context"

    for participants, eligible in (([senior_input], False), ([senior_input, junior_input], False), ([junior_input], True)):
        response = client.post(path, json={'shift_id': shift['id'], 'person_ids': [fallback],
                                          'shift': {**proposed, 'participants': participants}})
        assert response.status_code == 200, response.text
        [candidate] = response.json()['people']
        assert candidate['can_lead'] is eligible
        if not eligible:
            [failure] = candidate['failures']
            assert failure['code'] == 'LEAD_NOT_QUALIFIED'
            [source] = failure['sources']
            assert (source['policy_id'], source['line_id']) == (active['id'], requirement['id'])
        else:
            assert not candidate['failures']

    unknown = {**senior_input, 'person_id': str(uuid.uuid4())}
    assert client.post(path, json={'shift_id': shift['id'], 'person_ids': [fallback],
                                   'shift': {**proposed, 'participants': [unknown]}}).status_code == 404

    for replacement, eligible in (({}, False), ({'replace_assignment_id': senior['id']}, True)):
        response = client.post('/api/planner/fill-options', json={
            'workspace_id': workspace['id'], 'shift_id': shift['id'],
            'expected_revision': workspace['revision'], **replacement})
        assert response.status_code == 200, response.text
        [candidate] = [r for r in response.json()['candidates'] if r['person_id'] == fallback]
        assert candidate['can_lead'] is eligible


def _build_lead_picker_base(h):
    first, fallback, _ = h.seed['people']
    typ, workspace = _build_prepared(h, [first, fallback])
    activate(h, proposal(h, [ordered_line(typ['id'], [first], [fallback])]))
    workspace = h.refresh_draft_baseline(workspace)
    return first, fallback, typ, workspace


@pytest.mark.parametrize('blocker', ['UNAVAILABLE', 'NOT_ELIGIBLE'])
def test_lead_picker_reports_actual_attendance_blocker(h, blocker):
    first, fallback, typ, workspace = restore_scenario(h, 'lead_picker_base', _build_lead_picker_base)
    if blocker == 'UNAVAILABLE':
        h.command('coordinator', 'availability.record', {
            'person_id': first, 'start': '2026-10-04T09:00:00+02:00', 'end': '2026-10-04T10:00:00+02:00',
            'kind': 'actual_absence', 'private_reason': 'Synthetic private absence'})
    else:
        with transaction(h.app.state.engine, write=True) as db:
            for membership in db.scalars(select(m.Membership).where(
                    m.Membership.department_id == typ['department_id'], m.Membership.person_id == first)):
                db.delete(membership)
            db.scalar(select(m.Organisation)).input_revision += 1
    data = current_snapshot(h, workspace)
    [shift] = data['shifts']
    proposed = {k: shift[k] for k in s.ShiftInput.model_fields if k in shift}
    proposed['participants'] = [{k: p[k] for k in s.ParticipantInput.model_fields if k in p}
                                for p in shift['participants']]
    path = f"/api/workspaces/{workspace['id']}/lead-context"
    body = {'shift_id': shift['id'], 'person_ids': [first, fallback], 'shift': proposed}
    response = h.client('coordinator').post(path, json=body)
    assert response.status_code == 200, response.text
    people = {row['person_id']: row for row in response.json()['people']}
    assert people[fallback]['can_lead']
    assert not people[first]['can_lead']
    [failure] = people[first]['failures']
    next(p for p in shift['participants'] if p['person_id'] == first)['team_lead'] = True
    [finding] = [f for f in evaluate(data)['findings'] if f['person_id'] == first and f['code'] == blocker]
    assert (failure['code'], failure['message'], failure['sources']) == (finding['code'], finding['message'], [])
    assert (aware(failure['start']), aware(failure['end'])) == (aware(finding['start']), aware(finding['end']))
    assert 'Synthetic private absence' not in response.text

    if blocker == 'NOT_ELIGIBLE':
        # A missing membership is tolerated only for someone already recorded on this duty.
        unknown = h.client('coordinator').post(path, json={**body, 'shift_id': None})
        assert unknown.status_code == 404
    else:
        candidate_workspace = fast_shift(h, fast_workspace(h), typ=typ['id'], people=[fallback])['workspace']
        [candidate_shift] = h.snapshot(candidate_workspace)['shifts']
        for endpoint in ('fill-options', 'staffing-suggestions'):
            options = h.client('coordinator').post(f'/api/planner/{endpoint}', json={
                'workspace_id': candidate_workspace['id'], 'shift_id': candidate_shift['id'],
                'expected_revision': candidate_workspace['revision']})
            assert options.status_code == 200, options.text
            candidate = next(row for row in options.json()['candidates'] if row['person_id'] == first)
            assert not candidate['can_lead']
            [lead_failure] = candidate['lead_failures']
            for key in ('code', 'message', 'sources'):
                assert lead_failure[key] == failure[key]


def test_ordered_nomination_keeps_candidate_presence_boundaries(h):
    first, fallback, outside = h.seed['people']
    typ, workspace = prepared(h)
    activate(h, proposal(h, [ordered_line(typ['id'], [first], [fallback], continuity='continuous', minimum=0)]))
    data = h.snapshot(workspace)
    [shift] = data['shifts']
    segments = [{'start': START, 'end': '2026-10-04T09:00:00+02:00'},
                {'start': '2026-10-04T10:00:00+02:00', 'end': END}]
    participant = {'id': str(uuid.uuid4()), 'person_id': outside, 'start': START, 'end': END,
                   'participation': 'staff', 'segments': segments, 'team_lead': True, 'overtime': False}
    before = copy.deepcopy(data)
    failures = leadership.nomination_failures(data, shift, participant,
        boundaries=leadership.lead_order_boundaries(data, shift))
    assert data == before
    trial = {**data, 'shifts': [{**shift, 'participants': [participant]}]}
    findings = [f for f in evaluate(trial)['findings'] if f['code'] == 'LEAD_NOT_QUALIFIED']
    expected = [(aware(segment['start']), aware(segment['end'])) for segment in segments]
    assert [(aware(f['start']), aware(f['end'])) for f in failures] == expected
    assert [(aware(f['start']), aware(f['end'])) for f in findings] == expected
    assert [f['message'] for f in failures] == [f['message'] for f in findings]


def test_optional_and_null_only_leadership_and_conflicting_safety_lines(h):
    a,b,c = h.seed['people']
    typ,w = prepared(h,[a,b])
    first = line(typ['id'], [a], minimum=0, maximum=None)
    active = activate(h,proposal(h,[first]))
    data=h.snapshot(w)
    assert not errors(data)
    shift=data['shifts'][0]
    next(p for p in shift['participants'] if p['person_id']==b)['team_lead']=True
    assert {f['code'] for f in errors(data)} == {'LEAD_NOT_QUALIFIED'}
    policy=next(p for p in data['policies'] if p['id']==active['id'])
    policy['definition']['rule']['lines'][0]['numbers']['min']['value']=None
    assert leadership.summary(data,shift) is None
    # Individually valid lines can contradict. All constraints remain; no priority/Who winner.
    policy['definition']['rule']['lines']=[line(typ['id'],minimum=2,maximum=None),line(typ['id'],minimum=0,maximum=1)]
    assert leadership.summary(data,shift)['minimum']==2
    assert leadership.summary(data,shift)['maximum']==1
    assert errors(data)
    [conflict] = errors(data)
    assert conflict['code'] == leadership.LEAD_COUNT_CONFLICT
    assert conflict['shift_id'] is None
    assert not conflict['detail']['refresh_baseline']
    [bounds] = conflict['detail']['bounds']
    assert {slot: bound['line_id'] for slot, bound in bounds.items()} == {
        'minimum': policy['definition']['rule']['lines'][0]['id'],
        'maximum': policy['definition']['rule']['lines'][1]['id']}
    for engine in (generate, greedy):
        outcome = engine(data, 10)
        assert outcome['solver_status'] == 'INFEASIBLE'
        assert not outcome['additions'] and not outcome['removals']
        assert outcome['conflict']['causes'][0]['message'] == conflict['message']


def test_draft_lead_count_overlay_keeps_departments_separate(h):
    from apps.api.snapshots import domain_snapshot

    own = h.seed['department_id']
    other = second_department(h)
    identity(h, 'separate-coordinator', ['coordinator'], department=other)
    identity(h, 'separate-approver', ['approver'], department=other)
    typ = h.configure('assignment_types', {'name': 'Fictional shared-scope duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 0, 'maximum': 3}]}})['record']

    def change_leads(count, previous=None, *, coordinator='coordinator', approver='approver'):
        expected = {'expected_policy_id': previous['id'], 'expected_revision': previous['revision']} if previous else {}
        broad = line(typ['id'], minimum=count, maximum=count, where=None)
        return activate(h, proposal(h, [broad], role=coordinator, **expected), role=approver)

    own_old = change_leads(1)
    other_old = change_leads(3, coordinator='separate-coordinator', approver='separate-approver')
    draft = fast_shift(h, fast_workspace(h), typ=typ['id'], people=[])
    own_live = change_leads(2, own_old)
    change_leads(2, other_old, coordinator='separate-coordinator', approver='separate-approver')

    with transaction(h.app.state.engine) as db:
        data = domain_snapshot(db, db.get(m.Workspace, draft['workspace']['id']))
    rules = [p for p in active_rules(data) if p['definition']['rule']['kind'] == 'team_lead_requirement']
    assert {(p['department_id'], p['id'], p['definition']['rule']['minimum'], p['definition']['rule']['maximum'])
            for p in rules} == {(own, own_old['id'], 2, None), (own, own_old['id'], 0, 1),
                                (other, other_old['id'], 3, None), (other, other_old['id'], 0, 2)}
    [conflict] = errors(data)
    assert (conflict['code'], conflict['rule_id']) == (leadership.LEAD_COUNT_CONFLICT, own_live['id'])
    assert conflict['detail']['affected_shift_ids'] == [draft['shift_id']]


@pytest.mark.parametrize('captured,live', [(1, 2), (2, 1)])
def test_draft_lead_count_conflict_offers_current_line_and_refresh(h, captured, live):
    from apps.api.services.planning import scoped_adjusted_rule
    from apps.api.snapshots import domain_snapshot

    typ = h.configure('assignment_types', {'name': 'Leadership revision duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 0, 'maximum': 3}]}})['record']
    old_line = line(typ['id'], minimum=captured, maximum=captured)
    old = activate(h, proposal(h, [old_line]))
    draft = fast_workspace(h)
    first = fast_shift(h, draft, typ=typ['id'], people=[])
    second = fast_shift(h, first['workspace'], typ=typ['id'], people=[],
                        start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00')
    draft = second['workspace']
    new_line = line(typ['id'], minimum=live, maximum=live)
    current = activate(h, proposal(h, [new_line], expected_policy_id=old['id'], expected_revision=old['revision']))
    assert current['id'] != old['id']
    assert current['definition']['merged_ids'] == [old['id']]
    reply = h.lifecycle(draft, 'validate')
    [conflict] = [f for f in reply['validation']['findings'] if f['code'].startswith('LEAD')]
    assert (conflict['code'], conflict['rule_id'], conflict['shift_id']) == (
        leadership.LEAD_COUNT_CONFLICT, current['id'], None)
    assert set(conflict['detail']['affected_shift_ids']) == {first['shift_id'], second['shift_id']}
    [bounds] = conflict['detail']['bounds']
    assert (bounds['minimum']['value'], bounds['maximum']['value']) == (2, 1)
    assert {b['line_id'] for b in bounds.values()} == {old_line['id'], new_line['id']}
    captured_bound, live_bound = (bounds['minimum'], bounds['maximum']) if captured > live else (
        bounds['maximum'], bounds['minimum'])
    assert (captured_bound['policy_id'], captured_bound['revision'], captured_bound['line_id']) == (
        old['id'], old['revision'], old_line['id'])
    assert (live_bound['policy_id'], live_bound['revision'], live_bound['line_id']) == (
        current['id'], current['revision'], new_line['id'])
    assert conflict['detail']['refresh_baseline'] is True
    [cause] = [c for c in reply['fix_list']['causes']
               if any(f['code'] == leadership.LEAD_COUNT_CONFLICT for f in c['evidence'])]
    assert cause['checks'] == 1 and not cause['acknowledgeable']
    assert cause['action']['kind'] == 'open_line'
    [target] = cause['action']['scope']['rule_lines']
    assert (target['rule_id'], target['line_id'], target['href']) == (
        current['id'], new_line['id'], f"#rules?source={current['id']}&line=0")

    adjustment = {'policy_id': current['id'], 'line_id': new_line['id'], 'number': 'min', 'mode': 'set',
                  'amount': live, 'starts_on': '2026-10-05', 'ends_on': '2026-10-06',
                  'reason': 'Check leadership adjustment admission'}
    rejected = h.command('coordinator', 'workspace.rule_adjust', adjustment, draft['id'], draft['revision'], status=409)
    assert rejected['error']['code'] == 'SAFETY_RULE'

    # Team lead adjustments are refused. Exercise projection directly to check that new piece IDs retain conflict evidence.
    with transaction(h.app.state.engine) as db:
        data = domain_snapshot(db, db.get(m.Workspace, draft['id']))
    [merged] = [p for p in data['policies'] if p.get('_lead_count_sources')]
    original = copy.deepcopy(merged)
    split = scoped_adjusted_rule(merged, {**adjustment, 'id': str(uuid.uuid4())})
    assert merged == original
    assert all(piece['id'] != new_line['id'] for piece in split['definition']['rule']['lines'])
    projected = {**data, 'policies': [split if p is merged else p for p in data['policies']]}
    assert errors(projected) == errors(data) == [conflict]

    refused = h.lifecycle(draft, 'submit', status=422)
    assert refused['error']['code'] == 'VALIDATION_FAILED'
    assert refused['error']['details']['refresh_baseline'] is True
    refreshed = h.refresh_draft_baseline(draft)
    findings = h.lifecycle(refreshed, 'validate')['validation']['findings']
    assert not any(f['code'] == leadership.LEAD_COUNT_CONFLICT for f in findings)


def change_leads(h, previous, lines):
    return activate(h, proposal(h, lines, expected_policy_id=previous['id'], expected_revision=previous['revision']))


def draft_snapshot(h, workspace):
    """The draft as it is checked before anyone refreshes its baseline."""
    from apps.api.snapshots import domain_snapshot

    with transaction(h.app.state.engine) as db:
        return domain_snapshot(db, db.get(m.Workspace, workspace['id']))


def leadership_types(h, count):
    return [h.configure('assignment_types', {'name': f'Captured leadership duty {n}', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 3}]}})['record'] for n in range(count)]


def test_draft_keeps_a_captured_lead_line_removed_from_the_department(h):
    a, b, _ = h.seed['people']
    kept_type, removed_type = leadership_types(h, 2)
    kept, removed = line(kept_type['id'], [a]), line(removed_type['id'], [b])
    captured = activate(h, proposal(h, [kept, removed]))
    draft = fast_shift(h, fast_workspace(h), typ=removed_type['id'], people=[b])['workspace']
    current = change_leads(h, captured, [kept])

    findings = h.lifecycle(draft, 'validate')['validation']['findings']
    [gap] = [f for f in findings if f['code'].startswith('LEAD')]
    assert (gap['code'], gap['severity'], gap['rule_id']) == ('LEAD_GAP', 'error', captured['id'])
    [source] = gap['detail']['lead_sources']
    assert (source['line_id'], source['line_index']) == (removed['id'], 1)

    data = draft_snapshot(h, draft)
    for result in (generate(copy.deepcopy(data), 10, workers=1), greedy(copy.deepcopy(data), 20)):
        assert result['validation']['valid'], result['validation']['findings']
        assert [r['participant']['person_id'] for r in result['additions'] if r['participant'].get('team_lead')] == [b]

    refreshed = h.refresh_draft_baseline(draft)
    findings = h.lifecycle(refreshed, 'validate')['validation']['findings']
    assert not [f for f in findings if f['code'].startswith('LEAD')]
    assert current['id'] != captured['id']


def test_draft_keeps_who_may_lead_when_the_department_changes_it(h):
    a, b, _ = h.seed['people']
    [typ] = leadership_types(h, 1)
    # An editor keeps a line's id when only its people change.
    requirement = line(typ['id'], [a])
    captured = activate(h, proposal(h, [requirement]))
    draft = fast_shift(h, fast_workspace(h), typ=typ['id'], people=[a, b])['workspace']
    widened = change_leads(h, captured, [{**line(typ['id'], [a, b]), 'id': requirement['id']}])

    data = draft_snapshot(h, draft)
    solutions = [generate(copy.deepcopy(data), 10, workers=1), greedy(copy.deepcopy(data), 20)]
    for result in solutions:
        assert result['validation']['valid'], result['validation']['findings']
        assert [r['participant']['person_id'] for r in result['additions'] if r['participant'].get('team_lead')] == [a]
    [duty] = data['shifts']
    next(p for p in duty['participants'] if p['person_id'] == b)['team_lead'] = True
    assert {f['code'] for f in errors(data)} == {'LEAD_NOT_QUALIFIED', 'LEAD_GAP'}
    repair = {**data, 'generation_options': {**data.get('generation_options', {}), 'mode': 'rebalance'}}
    for result in (generate(copy.deepcopy(repair), 10, workers=1), greedy(copy.deepcopy(repair), 20)):
        assert result['validation']['valid'], result['validation']['findings']
        assert [r['participant']['person_id'] for r in result['additions'] if r['participant'].get('team_lead')] == [a]

    # Nobody satisfies both people lists, so Auto-schedule must not name a lead that breaks either one.
    change_leads(h, widened, [{**line(typ['id'], [b]), 'id': requirement['id']}])
    data = draft_snapshot(h, draft)
    assert {f['code'] for f in errors(data)} == {'LEAD_GAP'}
    for result in (generate(copy.deepcopy(data), 10, workers=1), greedy(copy.deepcopy(data), 20)):
        assert not [r for r in result['additions'] if r['participant'].get('team_lead')]
        assert not (result.get('validation') or {}).get('valid')


@pytest.mark.parametrize('captured_count,live_count', [(2, 1), (1, 2)])
def test_draft_lead_count_conflict_cites_a_retained_captured_line(h, captured_count, live_count):
    a, b, c = h.seed['people']
    [typ] = leadership_types(h, 1)
    requirement = line(typ['id'], [a, b], minimum=captured_count, maximum=captured_count)
    captured = activate(h, proposal(h, [requirement]))
    draft = fast_shift(h, fast_workspace(h), typ=typ['id'], people=[a, b])
    edited = {**line(typ['id'], [a, b, c], minimum=live_count, maximum=live_count), 'id': requirement['id']}
    current = change_leads(h, captured, [edited])

    reply = h.lifecycle(draft['workspace'], 'validate')
    [conflict] = [f for f in reply['validation']['findings'] if f['code'].startswith('LEAD')]
    assert (conflict['code'], conflict['rule_id']) == (leadership.LEAD_COUNT_CONFLICT, current['id'])
    assert conflict['detail']['refresh_baseline'] is True
    assert conflict['detail']['affected_shift_ids'] == [draft['shift_id']]
    [bounds] = conflict['detail']['bounds']
    assert (bounds['minimum']['value'], bounds['maximum']['value']) == (2, 1)
    old, new = ((bounds['minimum'], bounds['maximum']) if captured_count > live_count else
                (bounds['maximum'], bounds['minimum']))
    assert (old['policy_id'], old['line_id'], old['captured']) == (captured['id'], requirement['id'], True)
    assert (new['line_id'], 'captured' in new) == (edited['id'], False)
    [target] = conflict['detail']['rule_lines']
    assert (target['policy_id'], target['line_id'], target['line_index']) == (current['id'], edited['id'], 0)
    [cause] = [row for row in reply['fix_list']['causes']
               if any(f['code'] == leadership.LEAD_COUNT_CONFLICT for f in row['evidence'])]
    assert cause['action']['kind'] == 'open_line'
    assert [row['href'] for row in cause['action']['scope']['rule_lines']] == [f"#rules?source={current['id']}&line=0"]

    data = draft_snapshot(h, draft['workspace'])
    for result in (generate(copy.deepcopy(data), 10, workers=1), greedy(copy.deepcopy(data), 20)):
        assert result['solver_status'] == 'INFEASIBLE' and not result['additions']


def test_legacy_and_rule_lead_counts_keep_their_own_cutover_intervals(h):
    from apps.api.services.leadership import conversion_plan

    typ = legacy_type(h, {'minimum': 3, 'maximum': 3})
    with transaction(h.app.state.engine) as db:
        plan = conversion_plan(db, SimpleNamespace(department_id=typ['department_id']), '2026-10-05')
    converted = activate(h, proposal(h, plan['lines'], legacy_lead_conversion=plan['legacy_lead_conversion']))
    replacement = line(typ['id'], minimum=1, maximum=1, continuity='continuous')
    current = activate(h, proposal(h, [replacement], expected_policy_id=converted['id'],
                                  expected_revision=converted['revision']))
    start, cutover, end = ('2026-10-04T22:00:00+02:00', '2026-10-05T00:00:00+02:00', '2026-10-05T02:00:00+02:00')
    saved = fast_shift(h, fast_workspace(h), typ=typ['id'], start=start, end=end, people=h.seed['people'][:2])
    data = h.snapshot(saved['workspace'])
    [duty] = data['shifts']
    for participant in duty['participants']:
        participant['team_lead'] = True

    before, after = sorted(errors(data), key=lambda f: aware(f['start']))
    assert (before['code'], before['shift_id'], before['rule_id']) == ('LEAD_GAP', duty['id'], None)
    assert (aware(before['start']), aware(before['end'])) == (aware(start), aware(cutover))
    assert before['detail']['required'] == 3 and before['detail']['available'] == 2
    [legacy_source] = before['detail']['lead_sources']
    assert legacy_source['legacy_type_id'] == typ['id']
    assert (after['code'], after['shift_id'], after['rule_id']) == ('LEAD_GAP', duty['id'], current['id'])
    assert (aware(after['start']), aware(after['end'])) == (aware(cutover), aware(end))
    assert after['detail']['maximum'] == 1 and after['detail']['scheduled'] == 2
    [rule_source] = after['detail']['lead_sources']
    assert rule_source['line_id'] == replacement['id']


def test_draft_lead_order_uses_a_rank_that_ends_after_capture(h):
    from .test_resources_calendars import update as update_catalogue

    first, fallback, _ = h.seed['people']
    rank = h.configure('categories', {'name': 'First lead group rank', 'starts_on': '2026-01-01'})['record']
    h.command('coordinator', 'membership.create', {'person_id': first, 'category_id': rank['id'], 'starts_on': '2026-01-01'})
    typ = h.configure('assignment_types', {'name': 'Ordered leadership duty', 'starts_on': '2026-01-01',
                                          'definition': {'requirements': [{'minimum': 2, 'maximum': 2}]}})['record']
    draft = fast_workspace(h)
    requirement = ordered_line(typ['id'], [first], [fallback])
    requirement['settings']['team_lead_requirement']['selection_order'][0] = {
        'conditions': [{'field': 'category_ids', 'values': [rank['id']]}],
    }
    active = activate(h, proposal(h, [requirement]))
    draft = h.refresh_draft_baseline(draft)
    placed = h.shift(draft, typ=typ['id'], people=[{'person_id': first, 'start': START, 'end': END, 'team_lead': True}, fallback])
    assert placed['validation']['valid']
    baseline_path = f"/api/workspaces/{draft['id']}/baseline"
    baseline_hash = h.get('coordinator', baseline_path)['snapshot_hash']

    update_catalogue(h, 'categories', rank, ends_on=START[:10])
    checked = h.lifecycle(placed['workspace'], 'validate')
    assert {f['code'] for f in checked['validation']['findings'] if f['rule_id'] == active['id']} == {
        'LEAD_NOT_QUALIFIED', 'LEAD_GAP',
    }
    assert h.get('coordinator', baseline_path)['snapshot_hash'] == baseline_hash


def test_leadership_dates_clock_cutover_and_strict_qualification(h):
    a,b,c=h.seed['people']
    typ,w=prepared(h,[a,b])
    rules=[line(typ['id'],[a],start_time='08:00',end_time='10:00'),
           line(typ['id'],[b],start_time='10:00',end_time='12:00')]
    activate(h,proposal(h,rules))
    data=h.snapshot(w);shift=data['shifts'][0]
    rows=leadership.segments(data,shift,START,END)
    assert len(rows)==2 and all(len(r)==1 for _,_,r in rows)
    assert not leadership.qualified(data,a,shift,START,END)
    assert not leadership.qualified(data,b,shift,START,END)
    # New whole-duty min/max binds the same person across both requirement intervals.
    for p in shift['participants']:p['team_lead']=True
    assert errors(data)


def test_shared_duty_counts_one_lead_turn_and_intersects_service_requirements(h):
    from packages.domain.fairness import contribution
    a,b,c=h.seed['people'];typ,w=prepared(h,[a,b])
    # Add a second service to the same existing Shift; one role flag remains factual.
    p=activate(h,proposal(h,[line(typ['id'],[a])]))
    data=h.snapshot(w);shift=data['shifts'][0]
    shift['service_ids']=h.seed['services'][:2]
    lead=next(p for p in shift['participants'] if p['person_id']==a);lead['team_lead']=True
    assert contribution('lead_turns',shift,lead)==1
    assert not errors(data)
    policy=next(row for row in data['policies'] if row['id']==p['id'])
    second=line(typ['id'],[b]);second['where']['conditions'].append(
        {'field':'service_ids','op':'any','values':[shift['service_ids'][1]]})
    policy['definition']['rule']['lines'].append(second)
    assert {f['code'] for f in errors(data)}=={'LEAD_NOT_QUALIFIED','LEAD_GAP'}


def test_concurrent_duties_share_one_named_leader(h):
    a, b, _ = h.seed['people']
    typ = h.configure('assignment_types', {'name': 'Concurrent leadership duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 2}], 'allow_shared_services': True,
                       'shared_duty_reason': 'Synthetic concurrent leadership'}})['record']
    w = fast_workspace(h)
    w = fast_shift(h, w, typ=typ['id'], people=[a])['workspace']
    w = fast_shift(h, w, service=1, typ=typ['id'], people=[b])['workspace']
    requirement = line(typ['id'], [a, b])
    requirement['settings']['team_lead_requirement']['count_scope'] = 'concurrent_duties'
    activate(h, proposal(h, [requirement]))
    data = h.snapshot(w)
    first = next(shift for shift in data['shifts'] if any(p['person_id'] == a for p in shift['participants']))
    second = next(shift for shift in data['shifts'] if any(p['person_id'] == b for p in shift['participants']))
    zero = [f for f in errors(data) if f['code'] == 'LEAD_GAP']
    assert len(zero) == 1 and zero[0]['detail']['available'] == 0
    next(p for p in first['participants'] if p['person_id'] == a)['team_lead'] = True
    assert not errors(data)
    next(p for p in second['participants'] if p['person_id'] == b)['team_lead'] = True
    findings = errors(data)
    assert any(f['code'] == 'LEAD_GAP' and f['detail']['scheduled'] == 2 for f in findings)
    duplicate = copy.deepcopy(data)
    duplicate_second = next(shift for shift in duplicate['shifts'] if shift['id'] == second['id'])
    duplicate_second['participants'][0]['person_id'] = a
    from packages.domain.fairness import ledger_facts
    lead_rows = [row for row in ledger_facts(duplicate) if row[2] == 'lead_turns']
    assert sum(row[4] for row in lead_rows) == 1


def test_concurrent_duties_partial_overlap_counts_each_interval(h):
    a, b, _ = h.seed['people']
    typ = h.configure('assignment_types', {'name': 'Partial concurrent leadership duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 2}], 'allow_shared_services': True,
                       'shared_duty_reason': 'Synthetic concurrent leadership'}})['record']
    w = fast_workspace(h)
    w = fast_shift(h, w, typ=typ['id'], people=[a])['workspace']
    w = fast_shift(h, w, start='2026-10-04T10:00:00+02:00', end='2026-10-04T14:00:00+02:00',
                   typ=typ['id'], people=[b])['workspace']
    w = fast_shift(h, w, start='2026-10-04T11:00:00+02:00', end='2026-10-04T15:00:00+02:00',
                   typ=typ['id'], people=[h.seed['people'][2]])['workspace']
    requirement = line(typ['id'], [a, b])
    requirement['settings']['team_lead_requirement']['count_scope'] = 'concurrent_duties'
    activate(h, proposal(h, [requirement]))
    data = h.snapshot(w)
    first = next(shift for shift in data['shifts'] if any(p['person_id'] == a for p in shift['participants']))
    second = next(shift for shift in data['shifts'] if any(p['person_id'] == b for p in shift['participants']))
    third = next(shift for shift in data['shifts'] if any(p['person_id'] == h.seed['people'][2] for p in shift['participants']))
    next(p for p in first['participants'] if p['person_id'] == a)['team_lead'] = True
    next(p for p in second['participants'] if p['person_id'] == b)['team_lead'] = True
    findings = [f for f in errors(data) if f['code'] == 'LEAD_GAP']
    assert any(f['detail']['scheduled'] == 2 for f in findings)
    assert any(set(f['detail']['affected_shift_ids']) == {first['id'], second['id'], third['id']}
               for f in findings)


def test_solver_concurrent_duties_can_use_one_leader(h):
    a, b, _ = h.seed['people']
    typ = h.configure('assignment_types', {'name': 'Concurrent solver duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 2}]}})['record']
    w = fast_workspace(h)
    w = fast_shift(h, w, typ=typ['id'], people=[a])['workspace']
    w = fast_shift(h, w, typ=typ['id'], people=[b])['workspace']
    requirement = line(typ['id'], [a, b])
    requirement['settings']['team_lead_requirement']['count_scope'] = 'concurrent_duties'
    activate(h, proposal(h, [requirement]))
    result = generate(copy.deepcopy(h.snapshot(w)), 10, workers=1)
    assert result['status'] == 'candidate_feasible', (result['status'], result.get('issues'), result.get('validation', {}).get('findings'))
    assert sum(bool(row['participant'].get('team_lead')) for row in result['additions']) == 1


def test_concurrent_order_counts_invalid_flags_for_the_cap(h):
    first, fallback, peer = h.seed['people']
    typ = h.configure('assignment_types', {'name': 'Ordered concurrent duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 2}]}})['record']
    w = fast_shift(h, fast_workspace(h), typ=typ['id'], people=[])['workspace']
    w = fast_shift(h, w, typ=typ['id'], people=[])['workspace']
    requirement = ordered_line(typ['id'], [first], [fallback, peer], continuity='continuous',
                               count_scope='concurrent_duties')
    approved = activate(h, proposal(h, [requirement]))
    data = h.snapshot(w)
    from tests.golden_checks import place
    editable, locked = sorted(data['shifts'], key=lambda row: row['id'])
    locked['locked'] = True
    place(data, locked['id'], [first, {'person_id': fallback, 'team_lead': True}])
    place(data, editable['id'], [peer])
    data['generation_options'] = {'mode': 'fill_gaps'}
    findings = errors(data)
    assert any(f['code'] == 'LEAD_NOT_QUALIFIED' and f['person_id'] == fallback for f in findings)
    [gap] = [f for f in findings if f['code'] == 'LEAD_GAP']
    assert gap['detail']['available'] == 0
    assert set(gap['detail']['affected_shift_ids']) == {editable['id'], locked['id']}

    [peer_assignment] = editable['participants']
    peer_assignment['team_lead'] = True
    [gap] = [f for f in errors(data) if f['code'] == 'LEAD_GAP']
    assert (gap['detail']['maximum'], gap['detail']['scheduled']) == (1, 2)
    peer_assignment['team_lead'] = False

    capped = generate(data, 10, workers=1, feasibility_only=True)
    assert capped['solver_status'] == 'INFEASIBLE', capped
    policy = next(p for p in data['policies'] if p['id'] == approved['id'])
    policy['definition']['rule']['lines'][0]['numbers']['max']['value'] = 2
    room = generate(data, 10, workers=1, feasibility_only=True)
    assert room['solver_status'] in {'FEASIBLE', 'OPTIMAL'}, room
    assert [(row['shift_id'], row['participant']['person_id']) for row in room['additions']
            if row['participant']['team_lead']] == [(editable['id'], peer)]


def test_conversion_freezes_publication_and_future_cutover_then_retire(h):
    from apps.api.services.leadership import conversion_plan
    typ=legacy_type(h);a=h.seed['people'][0]
    w=fast_shift(h,fast_workspace(h),typ=typ['id'],people=[{'person_id':a,'start':START,'end':END,'team_lead':True}])['workspace']
    published=fast_publish(h,w)
    with transaction(h.app.state.engine) as db:
        pub=db.get(m.Publication,published['publication_id']);frozen=copy.deepcopy(pub.snapshot)
        plan=conversion_plan(db,SimpleNamespace(department_id=typ['department_id']),'2026-10-05')
    p=activate(h,proposal(h,plan['lines'],legacy_lead_conversion=plan['legacy_lead_conversion']))
    historical=h.snapshot(w)
    assert historical['type_lead_ownership']==[]
    assert leadership.summary(historical,historical['shifts'][0])['continuity']=='continuous'
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Publication,published['publication_id']).snapshot==frozen
        from apps.api.snapshots import domain_snapshot
        current=domain_snapshot(db,db.get(m.Workspace,w['id']),current_scheduling=True)
    shift=current['shifts'][0]
    assert 'legacy' in leadership.requirements(current,shift,START,END)[0]
    shifted={**shift,'start':'2026-10-05T08:00:00+02:00','end':'2026-10-05T12:00:00+02:00'}
    assert 'policy' in leadership.requirements(current,shift,shifted['start'],shifted['end'])[0]
    retire_rule(h, p, 'Retire approved leadership with visible review')
    with transaction(h.app.state.engine) as db:
        from apps.api.snapshots import domain_snapshot
        retired=domain_snapshot(db,db.get(m.Workspace,w['id']),current_scheduling=True)
    assert len(retired['type_lead_ownership'])==1
    assert leadership.summary(retired,shift,shifted['start'],shifted['end']) is None


def test_stale_conversion_is_rejected_without_receipt(h):
    from apps.api.services.leadership import conversion_plan
    typ=legacy_type(h)
    with transaction(h.app.state.engine) as db:
        plan=conversion_plan(db,SimpleNamespace(department_id=typ['department_id']),'2026-10-04')
    p=proposal(h,plan['lines'],legacy_lead_conversion=plan['legacy_lead_conversion'])
    h.configure('assignment_types',{k:typ[k] for k in ('name','starts_on','definition')},typ['id'],typ['revision'])
    result=h.command('approver','policy.activate',{'reason':'Review stale proposal'},p['id'],p['revision'],status=409)
    assert result['error']['code']=='STALE_LEAD_CONVERSION'
    with transaction(h.app.state.engine) as db:
        assert list(db.scalars(select(m.TypeLeadOwnership)))==[]


def _build_context_cohort_base(h):
    a, b, _ = h.seed['people']
    typ, w = _build_prepared(h, [a, b])
    programme = h.configure('programmes', {'name': 'Fictional leadership programme', 'starts_on': '2026-01-01'})['record']
    cohort = h.configure('cohorts', {'name': 'Fictional leadership cohort', 'programme_id': programme['id'],
        'starts_on': '2026-01-01', 'ends_on': '2027-01-01'})['record']
    h.configure('programme_memberships', {'person_id': a, 'programme_id': programme['id'],
        'starts_on': '2026-01-01', 'ends_on': '2027-01-01'})
    requirement = line(typ['id'])
    requirement['who'] = {'match': 'all', 'conditions': [{'field': 'cohort_ids', 'op': 'any', 'values': [cohort['id']]}]}
    activate(h, proposal(h, [requirement]))
    return a, typ, w, programme, cohort


@pytest.mark.parametrize('state', ['current', 'ended', 'future', 'parent_inactive'])
def test_context_cohort_qualification_follows_rotation_and_parent_dates(h, state):
    from apps.api.services.leadership import lead_context
    a, typ, w, programme, cohort = restore_scenario(h, 'context_cohort_base', _build_context_cohort_base)
    first, last = {'current': ('2026-10-01', '2026-11-01'), 'ended': ('2026-09-01', '2026-10-04'),
                   'future': ('2026-10-05', '2026-11-01'), 'parent_inactive': ('2026-10-01', '2026-11-01')}[state]
    h.configure('rotations', {'person_id': a, 'cohort_id': cohort['id'], 'service_id': h.seed['services'][0],
        'starts_on': first, 'ends_on': last})
    if state == 'parent_inactive':
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.Programme, programme['id']).active = False
    shift=h.snapshot(w)['shifts'][0]
    proposed={k:shift[k] for k in s.ShiftInput.model_fields if k in shift}
    proposed['participants']=[{k:p[k] for k in s.ParticipantInput.model_fields if k in p} for p in shift['participants']]
    with transaction(h.app.state.engine) as db:
        result=lead_context(db,context_actor(h),w['id'],s.LeadContextInput(shift=proposed,shift_id=shift['id'],person_ids=[a]))
    assert result.people[0].can_lead is (state == 'current')
    assert all(row.enabled and row.minimum == 1 for row in result.segments)


def test_bulk_conversion_materializes_missing_history_and_is_idempotent(h):
    from apps.api.services.leadership import conversion_plan
    from tests.test_bulk import preview
    typ=legacy_type(h)
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(m.DefinitionHistory.id).where(m.DefinitionHistory.object_id==typ['id'],
            m.DefinitionHistory.object_revision==typ['revision'])) is None
        plan=conversion_plan(db,SimpleNamespace(department_id=typ['department_id']),'2026-10-04')
    p=proposal(h,plan['lines'],legacy_lead_conversion=plan['legacy_lead_conversion'])
    payload={'item_kind':'policy.activate','items':[{'target_id':p['id'],'expected_revision':p['revision'],'payload':{}}],
             'reason':'Independent bulk review of fictional legacy leadership'}
    assert preview(h,'approver',payload)['counts']['problem']==0
    key=str(uuid.uuid4())
    first=h.command('approver','bulk.apply',payload,key=key)
    assert first['items'][0]['record']['status']=='active'
    again=h.command('approver','bulk.apply',payload,key=key)
    assert again['items'][0]['record']['id']==p['id']
    with transaction(h.app.state.engine) as db:
        receipts=list(db.scalars(select(m.TypeLeadOwnership)))
        assert len(receipts)==1
        baseline=db.get(m.DefinitionHistory,receipts[0].source_history_id)
        assert baseline.object_revision==typ['revision']
        assert baseline.snapshot['definition']['lead']==typ['definition']['lead']
        assert baseline.batch_id is not None


def test_untracked_primitive_and_inconsistent_history_fail_closed(h):
    from apps.api.errors import Problem
    from apps.api.services.leadership import conversion_plan
    refused=h.command('coordinator','policy.create', {'name':'Untracked leader source','owner':'Fictional owner',
        'source':'Fictional authoring guard','starts_on':'2026-10-01',
        'definition':{'rule':{'kind':'team_lead_requirement','minimum':1,'maximum':1}}},status=422)
    assert refused['error']['code']=='USE_RULE_CATALOGUE'
    typ=h.configure('assignment_types', {'name':'Inconsistent imported history','starts_on':'2020-01-01','definition':{}})['record']
    with transaction(h.app.state.engine,write=True) as db:
        row=db.get(m.AssignmentType,typ['id'])
        row.definition={**row.definition,'lead':s.TeamLead().model_dump(mode='json')}
    with transaction(h.app.state.engine) as db:
        with pytest.raises(Problem) as failure:
            conversion_plan(db,SimpleNamespace(department_id=typ['department_id']),'2026-10-04')
        assert failure.value.code=='LEAD_HISTORY_MISMATCH'
        assert list(db.scalars(select(m.TypeLeadOwnership)))==[]
