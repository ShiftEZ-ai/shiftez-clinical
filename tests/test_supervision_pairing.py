import copy

import pytest
from ortools.sat.python import cp_model

from packages.domain.cp_sat import generate as solve
from packages.domain.solver_control import SolverControl
from packages.domain.validation import evaluate


def test_companion_trigger_and_population_share_duty_matches_without_changing_inputs(h, monkeypatch):
    from packages.domain import conditions
    from packages.domain.time import aware
    from packages.domain.validation import companion_population, effective_type_definition, staffing_counts

    trainee, supervisor, other = h.seed['people'][:3]
    supervision = {'trainee_category_ids': [h.seed['trainee_category']], 'capability_id': h.seed['supervisor_capability'],
                   'trainees_per_supervisor': 2, 'require_pairing': False}
    typ = h.configure('assignment_types', {'name': 'Companion pairing', 'starts_on': '2020-01-01',
        'definition': {'supervision': supervision}})['record']
    rota = h.workspace()
    start, end = '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00'
    people = [{'person_id': trainee, 'start': start, 'end': end, 'participation': 'trainee', 'supervisor_person_id': supervisor},
              {'person_id': supervisor, 'start': start, 'end': end, 'participation': 'supervisor'}]
    data = h.snapshot(h.shift(rota, typ=typ['id'], people=people)['workspace'])
    [duty] = data['shifts']
    a, b = aware(start), aware(end)
    tree = {'conditions': [{'field': 'tags', 'values': ['paired-cover']}]}
    for pid in (supervisor, trainee):
        data['people'][pid]['tags'] = ['paired-cover']
    rule = {'kind': 'minimum_cover', 'minimum': 1, 'companion_count': 'supervisor', 'when_conditions': tree}
    original = copy.deepcopy(data)
    calls = []
    real_evaluate = conditions.evaluate

    def track(tree_to_check, *args, **kwargs):
        if tree_to_check is tree:
            calls.append(tree_to_check)
        return real_evaluate(tree_to_check, *args, **kwargs)

    monkeypatch.setattr(conditions, 'evaluate', track)
    prepared = {**data, '_cover_trigger_cache': {}}
    available = {p['person_id']: p for p in duty['participants']}
    definition = effective_type_definition(prepared, duty)
    assert conditions.cover_trigger_ids(prepared, rule, duty, [supervisor, other]) == {supervisor}
    assert companion_population(prepared, rule, duty, a, b, available, definition['supervision']) == ({supervisor}, {trainee})
    assert conditions.cover_trigger_ids(prepared, rule, duty, [other, trainee]) == {trainee}
    assert len(calls) == 3
    assert conditions.cover_trigger_ids(prepared, rule, {**duty, 'id': 'another-duty'}, [supervisor]) == {supervisor}
    assert len(calls) == 4
    assert data == original

    without_supervision = {**duty, 'type_snapshot': {**duty['type_snapshot'], 'definition': {'requirements': []}}}
    policy = {'definition': {'rule': rule, 'scope': {}}}
    [count] = staffing_counts(data, policy, without_supervision, a, b, available=duty['participants'])
    assert count == {'required': 1, 'available': 0, 'supervisor_shortfalls': {supervisor: 1}}


def test_named_supervision_requires_present_qualified_person_and_survives_amendment(h):
    trainee, supervisor = h.seed['people'][:2]
    typ = h.configure('assignment_types', {'name': 'Paired training', 'starts_on': '2020-01-01',
        'definition': {'supervision': {'trainee_category_ids': [h.seed['trainee_category']],
            'capability_id': h.seed['supervisor_capability'], 'trainees_per_supervisor': 1, 'require_pairing': True}}})['record']
    start, end = '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00'
    people = [{'person_id': trainee, 'start': start, 'end': end, 'participation': 'trainee', 'supervisor_person_id': supervisor},
              {'person_id': supervisor, 'start': start, 'end': end, 'participation': 'supervisor', 'team_lead': True}]
    result = h.shift(h.workspace(), typ=typ['id'], people=people)
    assert result['validation']['valid']
    data = h.snapshot(result['workspace'])
    next(p for p in data['shifts'][0]['participants'] if p['person_id'] == trainee)['supervisor_person_id'] = h.seed['people'][2]
    assert 'SUPERVISION_PAIRING' in {f['code'] for f in evaluate(data)['findings']}
    published = h.publish(result['workspace'])
    browse = '/api/schedule/sessions?start=2026-10-04&end=2026-10-05&include_colleagues=true'
    [duty] = h.get('staff', browse)['shifts']
    assert next(p for p in duty['participants'] if p['person_id'] == trainee)['supervisor_person_id'] == supervisor
    # Export formats use the issued relationship: assignments/print show a trainee's own supervisor (no other colleague),
    # while personal ICS exports omit paired people (personal_calendar_description, test_supervision_team_reports.py).
    import csv
    import io
    url = '/api/reports/' + published['publication_id']
    snapshot = h.get('coordinator', '/api/publications/' + published['publication_id'])['snapshot']
    supervisor_name = snapshot['people'][supervisor]['display_name']
    trainee_name = snapshot['people'][trainee]['display_name']
    issued_duty = snapshot['shifts'][0]
    ics_values = (issued_duty['type_snapshot']['name'], snapshot['locations'][issued_duty['location_id']]['name'], 'DTSTART:', 'DTEND:')
    exported = list(csv.DictReader(io.StringIO(h.client('coordinator').get(url + '?format=assignments').text)))
    assert next(r for r in exported if r['participation'] == 'trainee')['supervisor'] == supervisor_name
    assert next(r for r in exported if r['participation'] == 'supervisor')['team_lead'] == 'true'
    for role in ('coordinator', 'staff'):
        for format in ('assignments', 'print', 'ics'):
            response = h.client(role).get(url + '?format=' + format + ('&person_id=' + trainee if format == 'ics' else ''))
            assert response.status_code == 200
            text = response.text.replace('\r\n ', '')  # Unfold iCalendar lines.
            if format in ('assignments', 'print'):
                assert supervisor_name in text  # staff (the trainee here) see who supervises them
            else:
                assert supervisor_name not in text and trainee_name not in text
                assert all(value in text for value in ics_values)
    amended = h.workspace(name='Paired amendment', base=published['publication_id'])
    participants = h.detail(amended)['shifts'][0]['participants']
    assert next(p for p in participants if p['person_id'] == trainee)['supervisor_person_id'] == supervisor
    assert next(p for p in participants if p['person_id'] == supervisor)['team_lead'] is True


def test_supervisor_rank_and_capacity_limits_require_pairing_and_authority(h):
    trainee, supervisor = h.seed['people'][:2]
    rank = h.seed['trainee_category']
    unsafe = {'name': 'Unsafe supervision configuration', 'owner': 'Synthetic owner',
        'source': 'Synthetic safety-boundary check', 'starts_on': '2020-01-01',
        'definition': {'severity': 'advisory', 'rule': {'kind': 'supervision_limit', 'mode': 'capacity', 'maximum': 1}}}
    h.command('coordinator', 'policy.create', unsafe, status=422)
    unsafe['definition'].update(severity='mandatory', exception_allowed=True)
    h.command('coordinator', 'policy.create', unsafe, status=422)
    typ = h.configure('assignment_types', {'name': 'Scoped supervision', 'starts_on': '2020-01-01',
        'definition': {'supervision': {'trainee_category_ids': [rank],
            'capability_id': h.seed['supervisor_capability'], 'trainees_per_supervisor': 3}}})['record']
    h.policy({'kind': 'supervision_limit', 'mode': 'allowed_ranks', 'trainee_category_ids': [rank]},
             {'person_id': supervisor})
    start, end = '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00'
    people = [{'person_id': trainee, 'start': start, 'end': end, 'participation': 'trainee', 'supervisor_person_id': supervisor},
              {'person_id': supervisor, 'start': start, 'end': end, 'participation': 'supervisor'}]
    result = h.shift(h.workspace(), typ=typ['id'], people=people)
    assert 'SUPERVISION_RANK' in {f['code'] for f in result['validation']['findings']}
    h.lifecycle(result['workspace'], 'submit', status=422)
    h.command('coordinator', 'membership.create', {'person_id': trainee, 'category_id': rank, 'starts_on': '2026-10-01'})
    data = h.snapshot(result['workspace'])
    assert evaluate(data)['valid']
    import copy
    missing_pair = copy.deepcopy(data)
    next(p for p in missing_pair['shifts'][0]['participants'] if p['person_id'] == trainee)['supervisor_person_id'] = None
    assert 'SUPERVISION_PAIRING' in {f['code'] for f in evaluate(missing_pair)['findings']}
    missing_authority = copy.deepcopy(data)
    missing_authority['grants'] = [g for g in data['grants'] if g['person_id'] != supervisor]
    assert 'SUPERVISION_GAP' in {f['code'] for f in evaluate(missing_authority)['findings']}
    h.policy({'kind': 'supervision_limit', 'mode': 'capacity', 'maximum': 0, 'trainee_category_ids': [rank]},
             {'person_id': supervisor, 'weekdays': [6], 'start_time': '09:00', 'end_time': '10:00'})
    limited = evaluate(h.snapshot(result['workspace']))
    findings = [f for f in limited['findings'] if f['code'] == 'SUPERVISOR_SCOPED_CAPACITY']
    assert len(findings) == 1 and findings[0]['detail'] == {'maximum': 0, 'scheduled': 1, 'rule_severity': 'mandatory', 'rule_strength': 'medium'}
    from packages.domain.time import aware
    assert aware(findings[0]['start']) == aware('2026-10-04T09:00:00+02:00')
    assert aware(findings[0]['end']) == aware('2026-10-04T10:00:00+02:00')
    h.lifecycle(result['workspace'], 'submit', status=422)


def test_allocation_tries_another_supervisor_when_first_has_a_scoped_limit(h):
    from packages.domain.generation import generate
    trainee = h.seed['people'][0]
    blocked, allowed = sorted(h.seed['people'][1:])[:2]
    h.command('coordinator', 'membership.create', {'person_id': trainee, 'category_id': h.seed['trainee_category'], 'starts_on': '2020-01-01'})
    h.policy({'kind': 'supervision_limit', 'mode': 'capacity', 'maximum': 0}, {'person_id': blocked})
    h.policy({'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
        'metric': 'duties', 'comparison': 'minimum', 'amount': 1}, {'person_id': trainee})
    typ = h.configure('assignment_types', {'name': 'Alternative named supervisors', 'starts_on': '2020-01-01',
        'definition': {'supervision': {'trainee_category_ids': [h.seed['trainee_category']],
            'capability_id': h.seed['supervisor_capability'], 'trainees_per_supervisor': 3}}})['record']
    start, end = '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00'
    people = [{'person_id': pid, 'start': start, 'end': end, 'participation': 'supervisor'} for pid in (blocked, allowed)]
    w = h.shift(h.workspace(), typ=typ['id'], people=people)['workspace']
    candidate = generate(h.snapshot(w))
    assert candidate['status'] == 'candidate_feasible'
    additions = [r['participant'] for r in candidate['additions']]
    assert len(additions) == 1 and additions[0]['person_id'] == trainee
    assert additions[0]['supervisor_person_id'] == allowed
    assert len(h.detail(w)['shifts'][0]['participants']) == 2  # Suggestions do not mutate the draft.


@pytest.mark.parametrize('stop_after_repair', [False, True])
@pytest.mark.parametrize('recovering_checkpoint', [False, True], ids=['repair', 'lease-retry'])
def test_saved_staffing_repairs_trainee_places_and_keeps_a_fixed_supervisor(
        h, monkeypatch, stop_after_repair, recovering_checkpoint):
    first, supervisor, next_trainee = h.seed['people']
    rank = h.seed['trainee_category']
    for trainee in (first, next_trainee):
        h.command('coordinator', 'membership.create', {'person_id': trainee, 'category_id': rank, 'starts_on': '2020-01-01'})
    typ = h.configure('assignment_types', {'name': 'Paired places', 'starts_on': '2020-01-01', 'definition': {
        'requirements': [{'minimum': 2, 'maximum': 2}],
        'supervision': {'trainee_category_ids': [rank], 'capability_id': h.seed['supervisor_capability'],
                        'trainees_per_supervisor': 1, 'require_pairing': True}}})['record']['id']
    start, end = '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00'
    workspace = h.shift(h.workspace(), typ=typ, people=[
        {'person_id': first, 'start': start, 'end': end, 'participation': 'trainee', 'supervisor_person_id': supervisor},
        {'person_id': supervisor, 'start': start, 'end': end, 'participation': 'supervisor', 'fixed': True}])['workspace']
    old = h.snapshot(workspace)
    assert evaluate(old)['valid']
    [shift] = old['shifts']
    saved = {'checkpoint_assignments': [[shift['id'], pid] for pid in (first, supervisor)]}
    h.policy({'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
              'metric': 'duties', 'comparison': 'minimum', 'amount': 1}, {'person_id': next_trainee})
    current = h.snapshot(workspace)
    current['generation_options'] = {'mode': 'rebalance', 'shortlist_width': 0}
    before = copy.deepcopy(current)

    run = SolverControl.solve
    completions, probes = [], []
    controls, checkpoints = {}, []

    def observe(control, solver, model, tier):
        if tier == 'repair' and stop_after_repair:
            native_solve = solver.solve

            def solve_and_stop(*args):
                status = native_solve(*args)
                control.stop_grace_seconds = 0
                controls['stop'] = True
                return status

            monkeypatch.setattr(solver, 'solve', solve_and_stop)
        status = run(control, solver, model, tier)
        if tier is None:
            completions.append(status)
        if tier == 'repair':
            assert solver.parameters.max_deterministic_time == 2.5
            assert solver.parameters.max_time_in_seconds == 110
            probes.append(status)
        return status

    monkeypatch.setattr(SolverControl, 'solve', observe)
    result = solve(current, 5, deterministic=True, resume_state=saved,
                   search_control=lambda: controls, checkpoint=lambda state: checkpoints.append(copy.deepcopy(state)),
                   _recovering_checkpoint=recovering_checkpoint)
    assert completions == ([cp_model.INFEASIBLE] if recovering_checkpoint else [])
    assert len(probes) == 1 and probes[0] in (cp_model.OPTIMAL, cp_model.FEASIBLE)
    if stop_after_repair:
        assert result['status'] == 'needs_more_time' and result['solver_status'] == 'FEASIBLE', result
        assert not result['additions'] and not result['removals']
        checkpoint = checkpoints[-1]
        assert checkpoint['has_solution'] and checkpoint['provisional'] is False
        result = checkpoint['result']
    else:
        assert result['status'] == 'candidate_feasible' and result['validation']['valid'], result
    assert current == before
    assert [row['person_id'] for row in result['removals']] == [first]
    [added] = [row['participant'] for row in result['additions']]
    assert added['person_id'] == next_trainee and added['supervisor_person_id'] == supervisor
    from tests.scheduler_departments import apply
    draft = apply(current, result)
    assert evaluate(draft)['valid']
    [fixed] = [row for row in shift['participants'] if row['person_id'] == supervisor]
    assert fixed in draft['shifts'][0]['participants']


@pytest.mark.postgres
def test_supervisor_limits_postgres(pg):
    test_supervisor_rank_and_capacity_limits_require_pairing_and_authority(pg)


@pytest.mark.postgres
def test_supervisor_overflow_postgres(pg):
    test_supervisor_overflow_is_rank_limited_and_preserves_hard_ratio(pg)


def test_supervisor_overflow_is_rank_limited_and_preserves_hard_ratio(h):
    import copy
    trainee, other, supervisor = h.seed['people']
    rank = h.seed['trainee_category']
    h.command('coordinator', 'membership.create', {'person_id': trainee, 'category_id': rank, 'starts_on': '2020-01-01'})
    typ = h.configure('assignment_types', {'name': 'Explicit extra supervision place', 'starts_on': '2020-01-01',
        'definition': {'supervision': {'trainee_category_ids': [rank],
            'capability_id': h.seed['supervisor_capability'], 'trainees_per_supervisor': 3, 'require_pairing': True}}})['record']
    policy = h.policy({'kind': 'supervision_limit', 'mode': 'capacity', 'maximum': 1,
                       'overflow_maximum': 1, 'overflow_category_ids': [rank]})
    start, end = '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00'
    participants = [{'person_id': pid, 'start': start, 'end': end, 'participation': 'trainee', 'supervisor_person_id': supervisor}
                    for pid in (trainee, other)]
    participants.append({'person_id': supervisor, 'start': start, 'end': end, 'participation': 'supervisor'})
    result = h.shift(h.workspace(), typ=typ['id'], people=participants)
    assert result['validation']['valid']
    warning = next(f for f in result['validation']['findings'] if f['code'] == 'CAPACITY_OVERFLOW')
    assert warning['severity'] == 'warning' and warning['detail']['supervisor_person_id'] == supervisor
    data = h.snapshot(result['workspace'])
    limited = copy.deepcopy(data)
    limited['shifts'][0]['type_snapshot']['definition']['supervision']['trainees_per_supervisor'] = 1
    assert 'SUPERVISOR_CAPACITY' in {f['code'] for f in evaluate(limited)['findings']}
    no_rank = copy.deepcopy(data)
    next(p for p in no_rank['policies'] if p['id'] == policy['id'])['definition']['rule']['overflow_category_ids'] = ['unmatched-rank']
    assert 'SUPERVISOR_SCOPED_CAPACITY' in {f['code'] for f in evaluate(no_rank)['findings']}
    from packages.domain.generation import introduced_overflow
    moved = copy.deepcopy(warning)
    moved['detail']['supervisor_person_id'] = other
    assert introduced_overflow({'findings': [warning]}, {'findings': [moved]}) == [moved]
    h.publish(result['workspace'])


@pytest.mark.parametrize('normal_place', [True, False])
def test_allocation_uses_another_supervisors_normal_place_before_overflow(h, normal_place):
    from packages.domain.generation import generate
    trainee = h.seed['people'][0]
    first, second = sorted(h.seed['people'][1:])
    rank = h.seed['trainee_category']
    h.command('coordinator', 'membership.create', {'person_id': trainee, 'category_id': rank, 'starts_on': '2020-01-01'})
    h.policy({'kind': 'supervision_limit', 'mode': 'capacity', 'maximum': 0,
        'overflow_maximum': 1, 'overflow_category_ids': [rank]}, {'person_id': first})
    h.policy({'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
        'metric': 'duties', 'comparison': 'minimum', 'amount': 1}, {'person_id': trainee})
    typ = h.configure('assignment_types', {'name': 'Prefer normal supervision place', 'starts_on': '2020-01-01',
        'definition': {'supervision': {'trainee_category_ids': [rank],
            'capability_id': h.seed['supervisor_capability'], 'trainees_per_supervisor': 3, 'require_pairing': True}}})['record']
    start, end = '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00'
    people = [{'person_id': pid, 'start': start, 'end': end, 'participation': 'supervisor'} for pid in ((first, second) if normal_place else (first,))]
    result = generate(h.snapshot(h.shift(h.workspace(), typ=typ['id'], people=people)['workspace']))
    assert result['status'] == 'candidate_feasible'
    assert result['additions'][0]['participant']['supervisor_person_id'] == (second if normal_place else first)
    assert any(f['code'] == 'CAPACITY_OVERFLOW' for f in result['validation']['findings']) is not normal_place


def test_supervision_extra_places_require_complete_capacity_configuration():
    from pydantic import ValidationError
    from packages.contracts.schemas import SupervisionLimit
    from uuid import uuid4
    rank = str(uuid4())
    for invalid in ({'overflow_maximum': 1}, {'overflow_category_ids': [rank]},
                    {'overflow_maximum': 1, 'overflow_category_ids': [rank, rank]},
                    {'maximum': 100, 'overflow_maximum': 1, 'overflow_category_ids': [rank]},
                    {'mode': 'allowed_ranks', 'maximum': None, 'trainee_category_ids': [rank],
                     'overflow_maximum': 1, 'overflow_category_ids': [rank]}):
        with pytest.raises(ValidationError):
            SupervisionLimit.model_validate({'kind': 'supervision_limit', 'mode': 'capacity', 'maximum': 1, **invalid})


def test_duty_type_without_trainee_cap_saves_and_keeps_named_qualified_supervision(h):
    import copy
    first, supervisor, second = h.seed['people'][:3]
    supervision = {'trainee_category_ids': [h.seed['trainee_category']], 'capability_id': h.seed['supervisor_capability'],
                   'require_pairing': True}
    # The cap stays required: leaving it out is refused, and only an explicit empty value means no cap.
    h.configure('assignment_types', {'name': 'Omitted cap', 'starts_on': '2020-01-01',
                                     'definition': {'supervision': supervision}}, status=422)
    typ = h.configure('assignment_types', {'name': 'Uncapped training', 'starts_on': '2020-01-01',
        'definition': {'supervision': {**supervision, 'trainees_per_supervisor': None}}})['record']
    assert typ['definition']['supervision']['trainees_per_supervisor'] is None
    stored = next(row for row in h.get('admin', '/api/catalogues')['assignment_types'] if row['id'] == typ['id'])
    assert stored['definition']['supervision']['trainees_per_supervisor'] is None
    start, end = '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00'
    people = [{'person_id': pid, 'start': start, 'end': end, 'participation': 'trainee', 'supervisor_person_id': supervisor}
              for pid in (first, second)]
    people.append({'person_id': supervisor, 'start': start, 'end': end, 'participation': 'supervisor'})
    result = h.shift(h.workspace(), typ=typ['id'], people=people)
    assert result['validation']['valid'], result['validation']
    data = h.snapshot(result['workspace'])
    unpaired = copy.deepcopy(data)
    next(p for p in unpaired['shifts'][0]['participants'] if p['person_id'] == second)['supervisor_person_id'] = None
    assert 'SUPERVISION_PAIRING' in {f['code'] for f in evaluate(unpaired)['findings']}
    unqualified = copy.deepcopy(data)
    unqualified['grants'] = [g for g in data['grants'] if g['person_id'] != supervisor]
    gap = [f for f in evaluate(unqualified)['findings'] if f['code'] == 'SUPERVISION_GAP']
    assert gap and gap[0]['detail']['qualified_supervisors'] == 0
    capped = copy.deepcopy(data)
    for row in (capped['types'][typ['id']], capped['shifts'][0]['type_snapshot']):
        row['definition']['supervision']['trainees_per_supervisor'] = 1
    over = [f for f in evaluate(capped)['findings'] if f['code'] == 'SUPERVISOR_CAPACITY']
    assert over and over[0]['detail']['maximum'] == 1 and over[0]['detail']['scheduled'] == 2
