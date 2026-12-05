"""Small acceptance witnesses using the canonical solver, validator and score."""
import copy
from datetime import datetime, timedelta
from itertools import combinations
from random import Random
from unittest.mock import patch

from ortools.sat.python import cp_model

from packages.contracts.schemas import ParticipantInput
from packages.domain.cp_sat import generate
from packages.domain.validation import evaluate, finding_observations
from tests.scheduler_departments import apply, _id


def solve(data, seed, *, feasibility_only=False, checkpoint=None, resume_state=None):
    """Vary both input order and the actual CP-SAT seed, with one worker."""
    data = copy.deepcopy(data)
    rng = Random(seed)
    for key in ('shifts', 'policies', 'memberships', 'eligibilities', 'grants', 'availability'):
        rng.shuffle(data[key])
    items = list(data['people'].items())
    rng.shuffle(items)
    data['people'] = dict(items)
    constructor = cp_model.CpSolver

    def seeded_solver():
        solver = constructor()
        solver.parameters.random_seed = seed
        return solver

    # Test-only injection: the production API does not expose a random-seed setting.
    with patch('packages.domain.cp_sat.cp_model.CpSolver', seeded_solver):
        return generate(data, 5, workers=1, feasibility_only=feasibility_only,
                        checkpoint=checkpoint, resume_state=resume_state)


def shift(data, id_):
    return next(row for row in data['shifts'] if row['id'] == id_)


def place(data, sid, people):
    """Hand-built rota, independent of any solver result."""
    row = shift(data, sid)
    row['participants'] = [dict(id=_id('golden-witness', sid, pid), shift_id=sid,
        **ParticipantInput(person_id=pid, start=row['start'], end=row['end']).model_dump(mode='json'))
        for pid in people]


def finding(data, code, sid, pid, rule):
    return [row for row in evaluate(data)['findings'] if
            (row['code'], row['shift_id'], row['person_id'], row.get('rule_id')) == (code, sid, pid, rule)]


def expected_findings(data, ids, expected, rule):
    return finding(data, expected['code'], ids[expected['session']],
                   ids[expected['person']] if expected['person'] else None, ids[rule])


def check_pooled_cover_line(data, ids, spec):
    from packages.domain.score import schedule_score
    from packages.domain.solver_resume import compress_state

    expected = spec['expect']
    rid = ids['cover']

    def gaps(validation, severity):
        return [(f['detail']['required'], f['detail']['available'])
                for f in finding_observations(validation)
                if f['rule_id'] == rid and f['code'] == 'SCOPED_COVERAGE_GAP' and f['severity'] == severity]

    short = copy.deepcopy(data)
    place(short, ids['duty'], [ids['p0']])
    assert gaps(evaluate(short), 'error') == [tuple(expected['validator'])]

    saved, finished = [], []

    def checkpoint(state):
        if 'model' in state:
            saved.append(compress_state(state))
        result = state.get('result')
        if result and not result.get('checkpointed'):
            finished.append(result)

    seeds = expected['seed_robustness']['seeds']
    for seed in seeds:
        result = solve(data, seed, checkpoint=checkpoint if seed == seeds[0] else None)
        candidate = feasible(data, result)
        validation = evaluate(candidate)
        assert gaps(validation, 'warning') == [tuple(expected['boundary'])]
        options = spec['inputs']['generation_options']
        score = schedule_score(candidate, validation, options)['components']['rules']['value']
        assert score < 1
        assert abs(result['compiled_component_values']['rules'] - score) <= 0.000051
        if seed == seeds[0]:
            [state] = saved
            [receipt] = finished
            assert receipt['solver_status'] == result['solver_status']
            assert receipt['generation_outcome'] == result['generation_outcome']
            resumed = solve(data, seed, resume_state=state)
            assert resumed['preparation_reused'], resumed
            assert resumed['status'] == result['status'] == 'candidate_feasible'
            assert resumed['solver_status'] == result['solver_status'] == 'OPTIMAL'
            assert resumed['validation']['valid'] and not gaps(resumed['validation'], 'error')
            assert gaps(resumed['validation'], 'warning') == [tuple(expected['boundary'])]
            coverage = next(row for row in resumed['objectives'] if row['name'] == 'coverage')
            assert coverage['value'] == expected['resume']['coverage_seat_minutes'] and coverage['proven_optimal']
            for field in ('additions', 'removals', 'compiled_component_values'):
                assert resumed[field] == result[field], field
    return {'assertions': {'boundary', 'validator', 'seed_robustness', 'resume'}, 'bindings': {'cover': 1}}


def disabled(data, rid):
    result = copy.deepcopy(data)
    for row in result['policies']:
        if row['id'] == rid:
            row['active'] = False
    return result


def feasible(data, result):
    assert result['status'] == 'candidate_feasible', result
    draft = apply(data, result)
    assert evaluate(draft)['valid'], evaluate(draft)
    return draft


def retime(data, sid, start):
    row = shift(data, sid)
    duration = datetime.fromisoformat(row['end']) - datetime.fromisoformat(row['start'])
    row['start'] = start
    row['end'] = (datetime.fromisoformat(start) + duration).isoformat()
    for participant in row['participants']:
        participant.update(start=row['start'], end=row['end'])


def check_rest(data, ids, spec):
    sid, pid, rid = ids['early'], ids['p0'], ids['rest']
    expected = spec['expect']
    broken = copy.deepcopy(data)
    place(broken, sid, [pid])
    retime(broken, sid, expected['boundary']['one_over_start'])
    assert expected_findings(broken, ids, expected['validator'], 'rest')
    at = copy.deepcopy(broken)
    retime(at, sid, expected['boundary']['at_start'])
    assert evaluate(at)['valid'], evaluate(at)
    assert not finding(at, 'MIN_REST', sid, pid, rid)
    assert (datetime.fromisoformat(shift(at, sid)['start']) -
            datetime.fromisoformat(shift(at, ids['night'])['end'])) == timedelta(hours=expected['boundary']['hours'])
    assert datetime.fromisoformat(shift(at, sid)['start']) - datetime.fromisoformat(shift(broken, sid)['start']) == timedelta(minutes=1)
    bound = set()
    for seed in expected['seed_robustness']['seeds']:
        on = feasible(data, solve(data, seed))
        assert pid not in {p['person_id'] for p in shift(on, sid)['participants']}
        off_data = disabled(data, rid)
        off = feasible(off_data, solve(off_data, seed))
        # Re-enable only for the independent validator, after obtaining the off-rule candidate.
        off['policies'] = copy.deepcopy(data['policies'])
        hits = expected_findings(off, ids, expected['counterfactual'], 'rest')
        assert hits, 'scenario not sensitive'
        bound.update((f['person_id'], f['shift_id']) for f in hits)
        assert shift(on, ids['night'])['participants'] == shift(data, ids['night'])['participants']
    return {'assertions': {'counterfactual', 'boundary', 'validator', 'seed_robustness'},
            'bindings': {'rest': len(bound)}}


def check_cover(data, ids, spec):
    sid, rid = ids['cover_shift'], ids['cover']
    at = copy.deepcopy(data)
    place(at, sid, [ids[key] for key in spec['expect']['boundary']['at_people']])
    assert len(shift(at, sid)['participants']) == spec['expect']['boundary']['minimum']
    assert evaluate(at)['valid'], evaluate(at)
    broken = copy.deepcopy(data)
    place(broken, sid, [ids[key] for key in spec['expect']['boundary']['one_over_people']])
    assert len(shift(at, sid)['participants']) - len(shift(broken, sid)['participants']) == 1
    assert expected_findings(broken, ids, spec['expect']['validator'], 'cover')
    bound = set()
    for seed in spec['expect']['seed_robustness']['seeds']:
        on = feasible(data, solve(data, seed))
        people = {p['person_id'] for p in shift(on, sid)['participants']}
        assert len(people) >= spec['expect']['boundary']['minimum']
        assert people <= {ids['p0'], ids['p1'], ids['p2']}
        off_data = disabled(data, rid)
        off = feasible(off_data, solve(off_data, seed))
        off['policies'] = copy.deepcopy(data['policies'])
        hits = expected_findings(off, ids, spec['expect']['counterfactual'], 'cover')
        assert hits, 'scenario not sensitive'
        bound.update((f['shift_id'], f['start'], f['end']) for f in hits)
    return {'assertions': {'counterfactual', 'boundary', 'validator', 'seed_robustness'},
            'bindings': {'cover': len(bound)}}


def check_interaction(data, ids, spec):
    sid, night = ids['early'], ids['night']
    data = copy.deepcopy(data)
    broken = copy.deepcopy(data)
    place(broken, sid, [ids['p0'], ids['p2']])
    expected = spec['expect']
    assert expected_findings(broken, ids, expected['validator'], 'rest')
    shortage = copy.deepcopy(data)
    place(shortage, sid, [ids['p2']])
    assert finding(shortage, expected['validator']['cover_code'],
                   ids[expected['validator']['session']], expected['validator']['cover_person'], ids['cover'])
    at = copy.deepcopy(broken)
    retime(at, sid, spec['expect']['boundary']['at_start'])
    assert evaluate(at)['valid'], evaluate(at)
    assert len(shift(at, sid)['participants']) == expected['boundary']['cover_at']
    assert len(shift(at, sid)['participants']) - len(shift(shortage, sid)['participants']) == expected['boundary']['cover_one_over_shortage']
    assert (datetime.fromisoformat(shift(at, sid)['start']) -
            datetime.fromisoformat(shift(at, night)['end'])) == timedelta(hours=expected['boundary']['hours'])
    over = copy.deepcopy(at)
    retime(over, sid, spec['expect']['boundary']['one_over_start'])
    assert finding(over, 'MIN_REST', sid, ids['p0'], ids['rest'])
    oracle = expected['oracle']
    audience = [ids[key] for key in oracle['people']]
    all_staffings = {frozenset(people) for size in range(len(audience) + 1)
                     for people in combinations(audience, size)}
    declared = [frozenset(ids[key] for key in case['people']) for case in oracle['cases']]
    assert len(declared) == len(all_staffings) == oracle['enumerated_staffings']
    assert set(declared) == all_staffings
    assert shift(data, ids[oracle['locked_session']])['locked']
    for case in oracle['cases']:
        witness = copy.deepcopy(data)
        place(witness, ids[oracle['session']], [ids[key] for key in case['people']])
        checked = evaluate(witness)
        assert not checked['valid'], (case, checked)
        actual = {(f['code'], f['person_id'], f['shift_id'], f['rule_id'])
                  for f in finding_observations(checked) if f.get('rule_id') in {ids['rest'], ids['cover']}}
        wanted = {(f['code'], ids[f['person']] if f['person'] else None,
                   ids[f['session']], ids[f['rule']]) for f in case['findings']}
        assert actual == wanted, (case, actual, wanted)
        assert shift(witness, ids[oracle['locked_session']]) == shift(data, ids[oracle['locked_session']])
    bound = {'rest': set(), 'cover': set(), 'lock': set()}
    for seed in spec['expect']['seed_robustness']['seeds']:
        frozen = copy.deepcopy(shift(data, night))
        on = solve(data, seed)
        assert on['status'] == expected['counterfactual']['rule_on'], on
        explanation = next(row for row in on['diagnostics'] if row['code'] == expected['explanation']['code'])
        named = {row['rule_id'] for row in explanation['requirements'] if row['kind'] == 'policy'}
        assert {ids[key] for key in expected['explanation']['rules']} <= named
        assert explanation['proven'] and not explanation['implementation_error']
        assert not on['additions'] and not on['removals'], on
        assert shift(data, night) == frozen
        for key in ('rest', 'cover'):
            off_data = disabled(data, ids[key])
            result = solve(off_data, seed)
            assert result['status'] == expected['counterfactual'][key + '_off'], result
            off = feasible(off_data, result)
            assert shift(off, night) == frozen
            off['policies'] = copy.deepcopy(data['policies'])
            hits = [f for f in evaluate(off)['findings'] if f.get('rule_id') == ids[key]]
            assert hits, 'scenario not sensitive'
            bound[key].update((f['shift_id'], f['person_id']) for f in hits)
        unlocked = copy.deepcopy(data)
        shift(unlocked, night)['locked'] = False
        result = solve(unlocked, seed)
        assert result['status'] == expected['counterfactual']['lock_off'], result
        candidate = feasible(unlocked, result)
        before = {p['id'] for p in frozen['participants']}
        after = {p['id'] for p in shift(candidate, night)['participants']}
        assert before - after, 'scenario not sensitive'
        bound['lock'].update(before - after)
    return {'assertions': {'counterfactual', 'boundary', 'validator', 'seed_robustness', 'oracle', 'explanation'},
            'bindings': {key: len(value) for key, value in bound.items()}}


def check_published_eligibility(data, ids, spec):
    from packages.domain.rota_summary import rota_summary
    from tests.test_resources_calendars import calendar, update

    h, expected = spec['_harness'], spec['expect']['publication']
    draft, person = data['workspace'], ids['trainee']
    start, end = expected['starts_at'], expected['ends_at']
    # A bulk import can preserve an existing assignment with a check that must block submission.
    h.command('coordinator', 'bulk.apply', {'reason': 'Import the existing assignment for review', 'items': [{
        'item_kind': 'shift.create', 'target_id': draft['id'], 'expected_revision': draft['revision'], 'payload': {
            'workspace_id': draft['id'], 'assignment_type_id': ids['duty'], 'location_id': ids['room'],
            'service_ids': [ids['clinic']], 'start': start, 'end': end,
            'participants': [{'person_id': person, 'start': start, 'end': end}]}}]})
    detail = h.detail(draft)
    [duty] = detail['shifts']
    errors = h.lifecycle(detail['workspace'], 'submit', status=422)['error']
    assert errors['code'] == 'VALIDATION_FAILED'
    findings = list(finding_observations(errors['details']))
    assert any(f['code'] == 'NOT_ELIGIBLE' and f['person_id'] == person and f['severity'] == 'error' for f in findings)
    bound = [f for f in findings if f['code'] == 'SCOPED_COVERAGE_GAP'
             and f['rule_id'] == ids['cover'] and f['shift_id'] == duty['id'] and f['severity'] == 'error']
    assert bound

    qualification = {'person_id': person, 'starts_on': expected['qualification_starts_on']}
    h.command('admin', 'membership.create', {**qualification, 'category_id': ids['rank']})
    h.command('credentialer', 'eligibility.create', {**qualification, 'service_id': ids['clinic']})
    opening = calendar(h, week=[], overrides=[expected['ancestor_opening']])
    parent = data['locations'][ids['parent']]
    ancestor = h.configure('locations', {'name': 'Publication scenario ancestor', 'location_type_id': ids['room_type'],
        'starts_on': parent['starts_on'], 'calendar_id': opening['id']})['record']
    update(h, 'locations', parent, parent_id=ancestor['id'], name='Renamed publication scenario parent', capacity=1)
    submitted = h.lifecycle(h.detail(draft)['workspace'], 'submit')['workspace']
    approved = h.lifecycle(submitted, 'approve', 'approver')['workspace']
    approval_check = h.detail(approved)['workspace']['validation']
    issued = h.lifecycle(approved, 'publish')
    path = '/api/publications/' + issued['publication_id']
    publication = h.get('coordinator', path)
    window = h.get('coordinator', f"/api/schedule/sessions?start={draft['starts_on']}&end={draft['ends_on']}")
    operational = h.get('coordinator', path + '/coverage')['evaluation']
    assert publication['snapshot']['shifts'][0]['id'] == window['shifts'][0]['id'] == duty['id']
    locations = publication['snapshot']['locations']
    assert locations[parent['id']]['name'] == parent['name']
    assert locations[parent['id']]['parent_id'] == ancestor['id']
    assert locations[parent['id']]['capacity'] == 1 < parent['capacity']
    assert locations[ancestor['id']]['calendar_id'] == opening['id']
    assert publication['snapshot']['operating_calendars'][opening['id']]['definition'] == opening['definition']
    assert window['summary']['must'] == 0
    for check in (approval_check, publication['original_validation'], window, operational):
        summary = rota_summary(check, compact=True)
        assert summary['issues']['blocking'] == 0
        assert summary['places_filled'] == summary['places_needed'] == expected['filled_places']
    return {'assertions': {'publication'}, 'bindings': {'cover': len(bound)}}


def check_published_leave_cover(data, ids, spec):
    h, expected = spec['_harness'], spec['expect']['publication']
    first, second = expected['starts_at']
    end_first, end_second = expected['ends_at']
    present = h.seed['people'][:2]
    rota = h.shift(data['workspace'], first, end_first, people=present, typ=ids['duty'])['workspace']
    rota = h.shift(rota, second, end_second, people=present, typ=ids['duty'])['workspace']
    pub = h.publish(rota)['publication_id']
    pending = f'/api/publications/{pub}/pending-changes'
    issued = h.get('coordinator', f'/api/publications/{pub}')['snapshot']['shifts']
    first_duty, second_duty = sorted(issued, key=lambda row: row['start'])
    staged = h.command('coordinator', 'publication.change', {
        'kind': 'replace', 'shift_id': second_duty['id'], 'assignment_id': second_duty['participants'][0]['id'],
        'person_id': h.seed['people'][2], 'reason': 'Arrange a change on another day'}, target=pub)
    submitted = h.command('coordinator', 'publication.changes.submit', {'reason': 'Review the scheduled change'},
                          target=pub, revision=staged['workspace']['revision'])['workspace']

    request = h.command('staff', 'request.create', {
        'person_id': present[0], 'start': first, 'end': end_first, 'private_reason': 'Synthetic annual leave'})['record']
    h.command('approver', 'request.decide', {'decision': 'approve', 'reason': 'Independent leave decision'},
              request['id'], request['revision'])

    url = f"/api/workspaces/{submitted['id']}"
    review = h.get('approver', url + '/review')
    [changed] = review['change_diff']['sessions']
    assert changed['before']['id'] == second_duty['id'] != first_duty['id']
    for check in (h.get('coordinator', pending)['workspace']['validation'], review['workspace']['validation']):
        findings = [f for f in finding_observations(check) if f['severity'] == 'error']
        assert any(f['code'] == 'UNAVAILABLE' and f['person_id'] == present[0] for f in findings)
        bound = [f for f in findings if f['code'] == 'SCOPED_COVERAGE_GAP' and f['rule_id'] == ids['cover']]
        assert bound
    fix = h.get('approver', url + '/fix-list')
    assert fix['summary']['must'] > 0
    assert (fix['summary']['places_filled'], fix['summary']['places_total']) == (3, 4)
    return {'assertions': {'publication'}, 'bindings': {'cover': len(bound)}}


def check_published_amendment_eligibility(data, ids, spec):
    h, expected = spec['_harness'], spec['expect']['publication']
    draft = data['workspace']
    person, colleague = h.seed['people'][:2]
    rota = h.shift(draft, expected['starts_at'], expected['ends_at'],
                   people=[person, colleague], typ=ids['duty'])['workspace']
    pub = h.publish(rota)['publication_id']
    amendment = h.workspace('Coverage amendment', start=draft['starts_on'], end=draft['ends_on'], base=pub)
    submitted = h.lifecycle(amendment, 'submit')['workspace']
    approved = h.lifecycle(submitted, 'approve', 'approver')['workspace']

    [eligibility] = [row for row in data['eligibilities']
                     if row['person_id'] == person and row['service_id'] == h.seed['services'][0]]
    h.command('credentialer', 'eligibility.end', {'ends_on': expected['eligibility_ends_on'],
        'reason': 'Synthetic credential expires before the issued duty'}, eligibility['id'], eligibility['revision'])

    url = f"/api/workspaces/{approved['id']}"
    detail = h.detail(approved)
    assert detail['change_diff']['sessions'] == []
    refused = h.lifecycle(approved, 'publish', status=422)['error']
    assert refused['code'] == 'VALIDATION_FAILED'
    for check in (detail['workspace']['validation'], refused['details']):
        findings = [row for row in finding_observations(check) if row['severity'] == 'error']
        assert any(row['code'] == 'NOT_ELIGIBLE' and row['person_id'] == person for row in findings)
        bound = [row for row in findings if row['code'] == 'SCOPED_COVERAGE_GAP' and row['rule_id'] == ids['cover']]
        assert bound
    fix = h.get('approver', url + '/fix-list')
    assert (fix['summary']['places_filled'], fix['summary']['places_total']) == (1, 2)
    return {'assertions': {'publication'}, 'bindings': {'cover': len(bound)}}


def check_split_monthly_quota(data, ids, spec):
    expected = spec['expect']
    rule, unadjusted, adjusted = (ids[key] for key in ('quota', 'unadjusted', 'adjusted'))
    cap = expected['boundary']
    report = evaluate(data)['quota_report']
    assert report['complete'], report
    limits = sorted((row['person_id'], row['amount'], row['comparison'], row['severity']) for row in report['rows']
                    if row['policy_id'] == rule and row['person_id'] in {unadjusted, adjusted})
    assert limits == sorted([(unadjusted, cap['base'], 'maximum', 'mandatory'),
                             (adjusted, cap['adjusted'], 'maximum', 'mandatory')])
    counterfactual = expected['counterfactual']
    off_data = disabled(data, rule)
    bound = set()
    for seed in expected['seed_robustness']['seeds']:
        off = solve(off_data, seed, feasibility_only=True)
        assert off['status'] == counterfactual['rule_off'], off
        witness = feasible(off_data, off)
        for name in counterfactual['sessions']:
            assert [p['person_id'] for p in shift(witness, ids[name])['participants']] == [unadjusted]
        witness['policies'] = data['policies']
        findings = [f for f in finding_observations(evaluate(witness)) if f.get('rule_id') == rule]
        assert [(f['code'], f['severity'], f['person_id']) for f in findings] == [
            (expected['validator']['code'], 'error', unadjusted)]
        bound.update(f['person_id'] for f in findings)
        on = solve(data, seed, feasibility_only=True)
        assert on['status'] == counterfactual['rule_on'], on
        assert not on['additions'], on
    return {'assertions': {'counterfactual', 'boundary', 'validator', 'seed_robustness'},
            'bindings': {'quota': len(bound)}}


def check_scenario(data, ids, spec):
    if spec['id'] == 'A-LEAD-01':
        from tests.golden_leadership import check_leadership
        return check_leadership(data, ids, spec)
    if spec['id'] == 'A-PREF-01':
        from tests.golden_preference import check_preference
        return check_preference(data, ids, spec)
    return {'A-REST-01': check_rest, 'A-COVER-01': check_cover,
            'A-POOLED-COVER-LINE-01': check_pooled_cover_line,
            'I-LOCK-REST-COVER-01': check_interaction,
            'I-PUBLISHED-ELIGIBILITY-01': check_published_eligibility,
            'I-PUBLISHED-LEAVE-COVER-01': check_published_leave_cover,
            'I-PUBLISHED-ELIGIBILITY-LOSS-01': check_published_amendment_eligibility,
            'I-SPLIT-MONTHLY-QUOTA-01': check_split_monthly_quota}[spec['id']](data, ids, spec)
