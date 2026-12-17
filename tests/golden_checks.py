"""Small acceptance witnesses using the canonical solver, validator and score."""
import copy
from datetime import datetime, timedelta
from functools import cache
from importlib import import_module
from itertools import combinations
from pathlib import Path
from random import Random
from typing import get_args
from unittest.mock import patch

from ortools.sat.python import cp_model

from packages.contracts import schemas as s
from packages.contracts.schemas import ParticipantInput
from packages.domain.cp_sat import generate
from packages.domain.solver_rules import SUPPORTED_RULES
from packages.domain.validation import evaluate, finding_observations
from tests.scheduler_departments import apply, _id


_checks = {}


def register_check(check):
    name = check.__name__
    if name in _checks:
        raise ValueError(f'Duplicate golden check {name!r}')
    _checks[name] = check
    return check


@cache
def scenario_checks():
    """Discover checks registered by golden modules when the pack is exercised."""
    source = Path(__file__)
    for path in sorted(source.parent.glob('golden_*.py')):
        if path != source:
            import_module(f'{__package__}.{path.stem}')
    return _checks


def coverage_inventory():
    models = get_args(get_args(s.RulePrimitive)[0])
    kinds = {get_args(model.model_fields['kind'].annotation)[0]: model for model in models}
    inventory = {'kind.' + kind for kind in set(kinds) | SUPPORTED_RULES}
    inventory.update('kind.' + kind + '.' + field
                     for kind, model in kinds.items() for field in model.model_fields if field != 'kind')
    inventory.update('dimension.' + field
                     for field in s.SCOPE_FIELDS | (s.Scope.model_fields.keys() - {'conditions'}))
    inventory.update('condition.' + field for field in get_args(s.ConditionField))
    return inventory


def coverage_rows(spec, inventory):
    sid = spec['id']
    rows = []
    assert spec['covers'], (sid, 'scenario has no coverage assertions')
    for item, assertions in spec['covers'].items():
        assert item in inventory, (sid, 'unknown coverage item', item)
        assert assertions and not isinstance(assertions, str), (sid, item, 'name assertion IDs as a list')
        for assertion in assertions:
            assert assertion in spec['expect'], (sid, item, 'missing hand-written expectation', assertion)
            rows.append({'item': item, 'scenario': sid, 'assertion': assertion})
    assert spec['expect']['binding_rules'], (sid, 'scenario has no focal rule')
    return rows


def scenario_coverage(spec, receipt):
    sid = spec['id']
    rows = coverage_rows(spec, coverage_inventory())
    for row in rows:
        assertion = row['assertion']
        assert assertion in receipt['assertions'], (sid, row['item'], 'assertion did not execute', assertion)
    bindings = []
    for rule in spec['expect']['binding_rules']:
        count = receipt['bindings'].get(rule, 0)
        assert isinstance(count, int) and not isinstance(count, bool) and count > 0, (
            sid, rule, 'scenario not sensitive: binding count must be above 0')
        bindings.append({'scenario': sid, 'rule': rule, 'count': count})
    return {'coverage': rows, 'bindings': bindings}


def solve(data, seed, *, feasibility_only=False, diagnostic_proposal=False, checkpoint=None, resume_state=None):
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
        return generate(data, 5, workers=1, feasibility_only=feasibility_only, diagnostic_proposal=diagnostic_proposal,
                        checkpoint=checkpoint, resume_state=resume_state)


def shift(data, id_):
    return next(row for row in data['shifts'] if row['id'] == id_)


def place(data, sid, people):
    """Hand-built rota, independent of any solver result."""
    row = shift(data, sid)
    row['participants'] = []
    for person in people:
        fields = {'person_id': person} if isinstance(person, str) else person
        participant = ParticipantInput.model_validate({'start': row['start'], 'end': row['end'], **fields})
        row['participants'].append(dict(id=_id('golden-witness', sid, participant.person_id),
            shift_id=sid, **participant.model_dump(mode='json')))


def finding(data, code, sid, pid, rule):
    return [row for row in evaluate(data)['findings'] if
            (row['code'], row['shift_id'], row['person_id'], row.get('rule_id')) == (code, sid, pid, rule)]


def expected_findings(data, ids, expected, rule):
    return finding(data, expected['code'], ids[expected['session']],
                   ids[expected['person']] if expected['person'] else None, ids[rule])


@register_check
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
    shortfalls = gaps(evaluate(short), 'error')
    assert shortfalls == [tuple(expected['validator'])]
    assert not gaps(evaluate(disabled(short, rid)), 'error'), 'scenario not sensitive'

    saved = []

    def checkpoint(state):
        if 'model' in state:
            saved.append(compress_state(state))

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
            resumed = solve(data, seed, resume_state=state)
            assert resumed['preparation_reused'], resumed
            assert resumed['status'] == result['status'] == expected['resume']['status']
            for run in (result, resumed):
                assert run['validation']['valid'], run
                assert not gaps(run['validation'], 'error')
                assert gaps(run['validation'], 'warning') == [tuple(expected['boundary'])]
                coverage = next(row for row in run['objectives'] if row['name'] == 'coverage')
                assert coverage['value'] == expected['resume']['coverage_seat_minutes'] and coverage['proven_optimal']
            for field in ('additions', 'removals', 'validation', 'compiled_component_values'):
                assert resumed[field] == result[field], field
    return {'assertions': {'boundary', 'validator', 'seed_robustness', 'resume'}, 'bindings': {'cover': len(shortfalls)}}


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


@register_check
def check_rest(data, ids, spec):
    sid, pid, rid = ids['early'], ids['p0'], ids['rest']
    expected = spec['expect']
    assert ids['rest_tag'] not in data['tags']
    programme, tag = ids['programme'], ids['programme_tag']
    current_scope = data['_current_safety_scope_inputs']
    assert data['tags'][tag] == current_scope['tags'][tag]
    assert data['tags'][tag]['members']['programmes'] == [ids[expected['tag_member_authority']['programme']]]
    assert data['programmes'][programme]['starts_on'] == expected['programme_authority']['captured']
    assert current_scope['programmes'][programme]['starts_on'] == expected['programme_authority']['current']
    programme_data = disabled(data, rid)
    programme_broken = copy.deepcopy(programme_data)
    place(programme_broken, sid, [pid])
    assert expected_findings(programme_broken, ids, expected['validator'], 'programme_rest')
    data = disabled(data, ids['programme_rest'])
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
    rest_bound, programme_bound = set(), set()
    for seed in expected['seed_robustness']['seeds']:
        on = feasible(data, solve(data, seed))
        assert pid not in {p['person_id'] for p in shift(on, sid)['participants']}
        off_data = disabled(data, rid)
        off = feasible(off_data, solve(off_data, seed))
        # Re-enable only for the independent validator, after obtaining the off-rule candidate.
        off['policies'] = copy.deepcopy(data['policies'])
        hits = expected_findings(off, ids, expected['counterfactual'], 'rest')
        assert hits, 'scenario not sensitive'
        rest_bound.update((f['person_id'], f['shift_id']) for f in hits)
        programme_on = feasible(programme_data, solve(programme_data, seed))
        assert pid not in {p['person_id'] for p in shift(programme_on, sid)['participants']}
        programme_off_data = disabled(programme_data, ids['programme_rest'])
        programme_off = feasible(programme_off_data, solve(programme_off_data, seed))
        programme_off['policies'] = copy.deepcopy(programme_data['policies'])
        hits = expected_findings(programme_off, ids, expected['counterfactual'], 'programme_rest')
        assert hits, 'programme authority scenario not sensitive'
        programme_bound.update((f['person_id'], f['shift_id']) for f in hits)
        assert shift(on, ids['night'])['participants'] == shift(data, ids['night'])['participants']
    return {'assertions': {'counterfactual', 'boundary', 'validator', 'seed_robustness',
                           'programme_authority', 'tag_member_authority'},
            'bindings': {'rest': len(rest_bound), 'programme_rest': len(programme_bound)}}


@register_check
def check_cover(data, ids, spec):
    sid, rid = ids['cover_shift'], ids['cover']
    opening = spec['expect']['captured_opening']
    assert finding(spec['_before_refresh'], opening['code'], ids[opening['session']], opening['person'], None)
    assert not finding(data, opening['code'], ids[opening['session']], opening['person'], None)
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
    return {'assertions': {'counterfactual', 'boundary', 'validator', 'captured_opening', 'seed_robustness'},
            'bindings': {'cover': len(bound)}}


@register_check
def check_reparented_location_restrictions(data, ids, spec):
    from scripts.golden_scenarios import command_key

    expected = spec['expect']
    bindings = {rule: 0 for rule in expected['binding_rules']}
    for move, ancestry in expected['counterfactual'].items():
        sid = ids[move]
        room = shift(data, sid)['location_id']
        assert data['_captured_locations'][room]['parent_id'] == ids[ancestry['captured']]
        assert data['_current_locations'][room]['parent_id'] == ids[ancestry['current']]
        for rule in bindings:
            person, rid = ids[rule + '_person'], ids[rule]
            enabled = {**data, 'shifts': [shift(data, sid)], 'focus_ids': [sid],
                       'eligibilities': [row for row in data['eligibilities'] if row['person_id'] == person]}
            copies = {row['id'] for row in data['policies'] if row.get('_source_policy_id', row['id']) == rid}
            disabled_rule = {**enabled, 'policies': [row for row in data['policies'] if row['id'] not in copies]}
            broken = copy.deepcopy(enabled)
            place(broken, sid, [person])
            hits = [row for row in evaluate(broken)['findings']
                    if row['code'] == ancestry['code'] and row['severity'] == 'error'
                    and row['person_id'] == person and row['rule_id'] in copies]
            assert hits, (move, rule)
            bindings[rule] += len(hits)
            for seed in expected['seed_robustness']['seeds']:
                blocked = solve(enabled, seed, feasibility_only=True)
                assert blocked['solver_status'] == 'INFEASIBLE' and not blocked['additions'], blocked
                control = feasible(disabled_rule, solve(disabled_rule, seed, feasibility_only=True))
                assert [row['person_id'] for row in shift(control, sid)['participants']] == [person]
    proof = expected['proposal_review']
    h = spec['_harness']
    saved = h.committed('approver', command_key(spec, proof['activation']))
    assert saved['record']['status'] == 'active'
    [receipt] = saved['context_check_evidence']
    assert receipt['workspace_id'] == ids[proof['workspace']] and receipt['comparison_complete']
    job = h.get('approver', '/api/jobs/' + receipt['check_job_id'] + '?full=true')['job']
    assert job['status'] == 'succeeded'
    assert job['result']['full_feasibility_established']
    assert not job['result']['newly_introduced_contradiction']

    def reached(validation):
        return {row['shift_id'] for row in finding_observations(validation)
                if row['severity'] == 'error' and row['code'] == proof['code'] and row['rule_id'] == ids[proof['policy']]}

    checks = job['result']['checks']
    assert not reached(checks['baseline'])
    assert reached(checks['proposed']) == {ids[proof['blocked']]}
    assert ids[proof['open']] not in reached(checks['proposed'])
    workspace = h.detail(ids[proof['workspace']])['workspace']
    assert reached(evaluate(h.snapshot(workspace))) == reached(checks['proposed'])
    refused = h.lifecycle(workspace, 'submit', status=422)['error']
    assert refused['code'] == 'VALIDATION_FAILED' and reached(refused['details']) == {ids[proof['blocked']]}
    return {'assertions': {'counterfactual', 'seed_robustness', 'proposal_review'}, 'bindings': bindings}


@register_check
def check_skill_seat_order(data, ids, spec):
    from packages.domain.generation import generate as greedy

    expected = spec['expect']
    early, late = (ids[key] for key in expected['duties'])
    first, qualified = sorted(ids[key] for key in expected['people'])
    assert not shift(data, early)['participants']
    # Give the skill to the later ID regardless of which IDs the API allocates.
    [grant] = [row for row in data['grants'] if row['id'] == ids['skill_grant']]
    grant['person_id'] = qualified

    reversed_order = copy.deepcopy(data)
    place(reversed_order, late, [first])
    breaches = finding(reversed_order, expected['validator'], late, None, ids['order'])
    assert breaches
    over_cap = copy.deepcopy(data)
    place(over_cap, early, [first, qualified])
    cap_breaches = finding(over_cap, expected['cap_validator'], early, None, ids['cap'])
    assert cap_breaches

    result = greedy(data, 5, deterministic=True)
    assert 'required_cover_repair' not in result, result
    results = [result, *(solve(data, seed) for seed in expected['seed_robustness']['seeds'])]
    for result in results:
        candidate = feasible(data, result)
        assert [p['person_id'] for p in shift(candidate, early)['participants']] == [qualified]
        assert len(shift(candidate, late)['participants']) == 1
    return {'assertions': {'validator', 'seed_robustness'},
            'bindings': {'order': len(breaches), 'cap': len(cap_breaches)}}


@register_check
def check_duty_skill_validity(data, ids, spec):
    from packages.domain.candidate_evidence import direct_coverage_shortages
    from packages.domain.conditions import scope_matches_throughout
    from packages.domain.time import aware

    expected = spec['expect']
    effective, expired = ids['effective'], ids['expired']
    skill, supervisor, trainee = ids['skill'], ids['supervisor'], ids['trainee']
    assert data['capabilities'][skill]['name'] == expected['captured_skill_name']
    [grant] = [row for row in data['grants'] if row['id'] == ids['grant']]
    assert not grant['ends_on'] and not grant['revoked']

    placed = copy.deepcopy(data)
    for sid in (effective, expired):
        place(placed, sid, [{'person_id': supervisor, 'participation': 'supervisor'},
                            {'person_id': trainee, 'participation': 'trainee', 'supervisor_person_id': supervisor}])
    findings = finding_observations(evaluate(placed))
    gaps = [row for row in findings if row['code'] in expected['validator']]
    assert {(row['shift_id'], row['code'], row['severity']) for row in gaps} == {
        (expired, code, 'error') for code in expected['validator']
    }

    # A captured skill condition retains its original scope even when the skill can no longer authorise cover.
    captured = expected['captured_scope']
    duty = shift(data, ids[captured['session']])
    scope = {'conditions': {'conditions': [{'field': 'capability_ids', 'op': 'any', 'values': [ids[captured['skill']]]}]}}
    assert scope_matches_throughout(data, scope, ids[captured['person']], duty, aware(duty['start']), aware(duty['end']))
    shortages = direct_coverage_shortages({**data, 'focus_ids': [expired]}, [], {expired})
    [capability_gap] = [row for row in shortages if row['capability_id'] == skill]
    assert capability_gap['capability_name'] == expected['diagnostics_skill_name']

    for seed in expected['seed_robustness']['seeds']:
        for sid in (effective, expired):
            single = {**data, 'shifts': [shift(data, sid)], 'focus_ids': [sid]}
            result = solve(single, seed, feasibility_only=sid == expired)
            if sid == effective:
                feasible(single, result)
            else:
                assert result['solver_status'] == 'INFEASIBLE', result
                assert not result['additions'], result
    return {'assertions': {'validator', 'captured_scope', 'diagnostics_skill_name', 'seed_robustness'},
            'bindings': {'duty_type': len(gaps)}}


@register_check
def check_duty_rank_authority(data, ids, spec):
    from packages.domain.conditions import scope_matches_throughout
    from packages.domain.solver_resume import compress_state, decompress_state, restore
    from packages.domain.time import aware
    from packages.domain.validation import categories_for

    person = ids['practitioner']
    placed = copy.deepcopy(data)
    for name in spec['expect']['validator']:
        place(placed, ids[name], [person])
    observations = list(finding_observations(evaluate(placed)))
    for name, codes in spec['expect']['validator'].items():
        actual = {row['code'] for row in observations if row['shift_id'] == ids[name] and row['severity'] == 'error'}
        if codes:
            assert set(codes) <= actual, observations
        else:
            assert not actual, observations

    captured = spec['expect']['captured_scope']
    expired = shift(data, ids[captured['session']])
    scope = {'conditions': {'conditions': [{'field': 'category_ids', 'op': 'any', 'values': [ids[captured['rank']]]}]}}
    assert scope_matches_throughout(data, scope, person, expired, aware(expired['start']), aware(expired['end']))

    seeds = spec['expect']['seed_robustness']['seeds']
    for seed in seeds:
        for name, failures in spec['expect']['validator'].items():
            sid = ids[name]
            single = {**data, 'shifts': [shift(data, sid)], 'focus_ids': [sid]}
            saved = [] if name == spec['expect']['checkpoint_scope'] and seed == seeds[0] else None
            checkpoint = (lambda state: saved.append(state.copy())) if saved is not None else None
            result = solve(single, seed, feasibility_only=bool(failures), checkpoint=checkpoint)
            if failures:
                assert result['solver_status'] == 'INFEASIBLE' and not result['additions'], result
            else:
                candidate = feasible(single, result)
                assert [row['person_id'] for row in shift(candidate, sid)['participants']] == [person]
            if saved is not None:
                prepared = restore(decompress_state(compress_state(saved[0])), saved[0]['key'])
                assert prepared is not None
                for view in (prepared['data'], prepared['before_data']):
                    a, b = aware(expired['start']), aware(expired['end'])
                    assert ids[captured['rank']] in categories_for(view, person, a, b)
                    assert ids[captured['rank']] not in categories_for(view, person, a, b, for_duty=True)
    return {'assertions': {'validator', 'captured_scope', 'checkpoint_scope', 'seed_robustness'},
            'bindings': {'rank_duty': len(spec['expect']['validator']['after_expiry']),
                         'supervised_duty': len(spec['expect']['validator']['after_trainee_start'])}}


@register_check
def check_published_eligibility(data, ids, spec):
    from packages.domain.rota_summary import rota_summary
    from .test_resources_calendars import update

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
    unqualified = h.snapshot(detail['workspace'])
    for seed in spec['expect']['seed_robustness']['seeds']:
        candidate = feasible(unqualified, solve(unqualified, seed))
        assert [p['person_id'] for p in shift(candidate, duty['id'])['participants']] == [ids['reserve']]

    qualification = {'person_id': person, 'starts_on': expected['qualification_starts_on']}
    h.command('admin', 'membership.create', {**qualification, 'category_id': ids['rank']})
    h.command('credentialer', 'eligibility.create', {**qualification, 'service_id': ids['clinic']})
    submitted = h.lifecycle(h.detail(draft)['workspace'], 'submit')['workspace']
    approved = h.lifecycle(submitted, 'approve', 'approver')['workspace']
    closure = spec['expect']['ancestor_closure']
    room = next(row for row in h.get('admin', '/api/catalogues')['locations'] if row['id'] == ids['room'])
    parent = h.configure('locations', {'name': 'Synthetic later parent', 'starts_on': draft['starts_on'],
        'location_type_id': ids['room_type'], 'capacity': 2})['record']
    room = update(h, 'locations', room, parent_id=parent['id'])
    h.command('coordinator', 'closure.create', {
        'location_id': parent['id'], 'start': closure['start'], 'end': closure['end'],
        'reason': 'Close the new parent during the synthetic duty',
    })
    refused = h.lifecycle(approved, 'publish', status=422)['error']
    assert refused['code'] == 'VALIDATION_FAILED'
    assert any(f['code'] == closure['code'] and f['shift_id'] == duty['id'] and f['severity'] == 'error'
               for f in finding_observations(refused['details']))
    assert not h.get('coordinator', '/api/publications')['publications']
    update(h, 'locations', room, parent_id=None)
    reopened = h.lifecycle(approved, 'reopen')['workspace']
    submitted = h.lifecycle(reopened, 'submit')['workspace']
    approved = h.lifecycle(submitted, 'approve', 'approver')['workspace']
    approval_check = h.detail(approved)['workspace']['validation']
    issued = h.lifecycle(approved, 'publish')
    path = '/api/publications/' + issued['publication_id']
    publication = h.get('coordinator', path)
    window = h.get('coordinator', f"/api/schedule/sessions?start={draft['starts_on']}&end={draft['ends_on']}")
    operational = h.get('coordinator', path + '/coverage')['evaluation']
    assert publication['snapshot']['shifts'][0]['id'] == window['shifts'][0]['id'] == duty['id']
    assert window['summary']['must'] == 0
    for check in (approval_check, publication['original_validation'], window, operational):
        summary = rota_summary(check, compact=True)
        assert summary['issues']['blocking'] == 0
        assert summary['places_filled'] == summary['places_needed'] == expected['filled_places']
    return {'assertions': {'publication', 'ancestor_closure', 'seed_robustness'}, 'bindings': {'cover': len(bound)}}


@register_check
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

    request = h.command('coordinator', 'request.create', {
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


@register_check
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


@register_check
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


@register_check
def check_allocation_cover(data, ids, spec):
    from packages.domain.score import schedule_score

    def preference_score(rota):
        validation = evaluate(rota)
        assert validation['valid'], validation
        return schedule_score(rota, validation)['components']['preferences']['value']

    expected = spec['expect']
    original_score = preference_score(data)
    overfilled = copy.deepcopy(data)
    preferred_counts = {}
    for duty in expected['staffing']:
        sid = ids[duty]
        people = [ids['p0'], ids['p1']]
        place(overfilled, sid, people)
        trial = copy.deepcopy(data)
        place(trial, sid, people)
        if preference_score(trial) > original_score:
            preferred_counts[sid] = len(shift(trial, sid)['participants'])
    overfilled_score = preference_score(overfilled)
    assert (overfilled_score > original_score) == expected['pressure']['overfilled_preference_score_is_higher']

    supervision = expected['staffing_with_supervision']
    # Let the solver move the supervisor while the trainee's required pairing stays fixed.
    rebalance = {**data, 'generation_options': {**data['generation_options'], 'mode': 'rebalance'}}
    seeds = expected['seed_robustness']['seeds']
    bound = set()
    for seed in seeds:
        result = solve(data, seed)
        assert result['solver_status'] == 'OPTIMAL', result
        draft = feasible(data, result)
        for duty, people in expected['staffing'].items():
            sid = ids[duty]
            assigned = [p['person_id'] for p in shift(draft, sid)['participants']]
            assert assigned == [ids[p] for p in people]
            if len(assigned) < preferred_counts.get(sid, 0):
                bound.add(sid)
        draft = feasible(rebalance, solve(rebalance, seed))
        for duty, people in expected['staffing'].items():
            assert len(shift(draft, ids[duty])['participants']) == len(people)
        supervised = {p['person_id']: p for p in shift(draft, ids[supervision['duty']])['participants']}
        trainee, supervisor = ids[supervision['trainee']], ids[supervision['supervisor']]
        assert supervised.keys() == {trainee, supervisor}
        assert supervised[trainee]['supervisor_person_id'] == supervisor
    return {'assertions': {'staffing', 'pressure', 'seed_robustness', 'staffing_with_supervision'},
            'bindings': {'balance': len(bound)}}


@register_check
def check_preference_staffing(data, ids, spec):
    expected = spec['expect']
    sid = ids[expected['staffing']['session']]
    without_wishes = disabled(disabled(data, ids['wish']), ids['second_wish'])

    def staffed(rota, mode, seed):
        run = {**rota, 'generation_options': {**rota['generation_options'], 'mode': mode}}
        result = solve(run, seed)
        assert result['solver_status'] == 'OPTIMAL', result
        return [p['person_id'] for p in shift(feasible(run, result), sid)['participants']]

    bound = set()
    for seed in expected['seed_robustness']['seeds']:
        # No maximum and no fair share goal: only the staffing limit stops the wishes adding people.
        chosen = {mode: staffed(data, mode, seed) for mode in expected['staffing']['modes']}
        wanted = {mode: [ids[key] for key in keys] for mode, keys in expected['staffing']['modes'].items()}
        assert chosen == wanted, (seed, chosen, wanted)
        # Without the wishes, stability keeps the existing person, so the wish decides who works.
        unwished = staffed(without_wishes, 'rebalance', seed)
        assert unwished == [ids[key] for key in expected['counterfactual']['without_wishes']]
        if unwished != chosen['rebalance']:
            bound.add(sid)
    return {'assertions': {'staffing', 'counterfactual', 'seed_robustness'}, 'bindings': {'wish': len(bound)}}


@register_check
def check_selected_supervision_spread(data, ids, spec):
    expected = spec['expect']
    staffing = expected['staffing']
    sid, rule_id = ids[staffing['duty']], ids['spread']
    supervisors = [ids[key] for key in staffing['supervisors']]
    trainees = [ids[key] for key in staffing['trainees']]

    def loads(draft):
        placed = {p['person_id']: p for p in shift(draft, sid)['participants']}
        assert placed.keys() & set(supervisors) == set(supervisors)
        pairs = [placed[pid]['supervisor_person_id'] for pid in trainees if pid in placed]
        assert len(pairs) == sum(staffing['balanced']) and set(pairs) <= set(supervisors)
        return sorted(pairs.count(pid) for pid in supervisors)

    without_spread = disabled(data, rule_id)
    for seed in expected['seed_robustness']['seeds']:
        skewed = feasible(without_spread, solve(without_spread, seed))
        assert loads(skewed) == staffing['skewed']
        broken = {**data, 'shifts': skewed['shifts']}
        [finding] = [row for row in finding_observations(evaluate(broken))
                     if row.get('rule_id') == rule_id and row['severity'] == 'error']
        assert (finding['shift_id'], finding['code']) == (sid, expected['validator'])
        assert loads(feasible(data, solve(data, seed))) == staffing['balanced']
    return {'assertions': {'staffing', 'validator', 'seed_robustness'}, 'bindings': {'spread': 1}}


@register_check
def check_supervision_capacity_scope(data, ids, spec):
    expected = spec['expect']
    staffing = expected['staffing']
    capped, emptied = sorted(ids[key] for key in staffing['duties'])
    supervisors = [ids[key] for key in staffing['supervisors']]
    trainees = [ids[key] for key in staffing['trainees']]
    people = set(supervisors + trainees)
    pairs = sorted([ids[duty], ids[person]] for duty, person in expected['checkpoint_assignments'])

    overloaded = copy.deepcopy(data)
    place(overloaded, capped, [{'person_id': person, 'participation': 'supervisor'} for person in supervisors] +
          [{'person_id': person, 'participation': 'trainee', 'supervisor_person_id': supervisors[0]}
           for person in trainees])
    errors = {(row['rule_id'], row['code']) for row in finding_observations(evaluate(overloaded))
              if row['shift_id'] == capped and row['severity'] == 'error'}
    bindings = {rule: int((ids[rule], code) in errors) for rule, code in expected['validator'].items()}

    # Empty the duty after the capped one in model order while leaving both duties chosen.
    blocked = {**data, 'planning_population': {capped: sorted(people), emptied: []}}
    for seed in expected['seed_robustness']['seeds']:
        checkpoints = []
        result = solve(data, seed, checkpoint=checkpoints.append)
        draft = feasible(data, result)
        for sid in (capped, emptied):
            assigned = {row['person_id']: row for row in shift(draft, sid)['participants']}
            assert assigned.keys() == people
            pairings = [assigned[person]['supervisor_person_id'] for person in trainees]
            assert set(pairings) <= set(supervisors)
            assert sorted(pairings.count(person) for person in supervisors) == staffing['loads']
        assert checkpoints and checkpoints[-1]['checkpoint_assignments'] == pairs
        conflict = solve(blocked, seed)
        assert conflict['status'] == expected['strict_staffing'], conflict
    return {'assertions': {'staffing', 'validator', 'checkpoint_assignments', 'strict_staffing', 'seed_robustness'},
            'bindings': bindings}


@register_check
def check_weekly_limit(data, ids, spec):
    from packages.domain.finding_causes import quota_shortfalls
    from packages.domain.validation import prepare_assignment_trials

    expected = spec['expect']
    sid, first, second, rid = ids['s2'], ids['p0'], ids['p1'], ids['workload']
    broken = copy.deepcopy(data)
    place(broken, sid, [first])
    findings = {(row['code'], row['person_id']) for row in finding_observations(evaluate(broken))
                if row.get('rule_id') == rid}
    assert findings == {(expected['validator']['limit'], first), (expected['validator']['missing'], second)}, findings
    missing_minimum = copy.deepcopy(data)
    for session in (ids['s0'], ids['s1']):
        place(missing_minimum, session, [second])
    assert any(row.get('rule_id') == rid and row['code'] == expected['validator']['missing'] and row['person_id'] == first
               for row in finding_observations(evaluate(missing_minimum)))
    adjusted_maximum = copy.deepcopy(missing_minimum)
    place(adjusted_maximum, sid, [second])
    findings = [row for row in finding_observations(evaluate(adjusted_maximum))
                if row.get('rule_id') == rid and row['person_id'] == second]
    assert [(row['code'], row['detail']['actual'], row['detail']['amount']) for row in findings] == [
        (expected['validator']['adjusted_limit'], 3, 2)]

    shortfalls = quota_shortfalls(prepare_assignment_trials(data))
    assert not any(rid in row['rule_ids'] for row in shortfalls), shortfalls
    raised = copy.deepcopy(data)
    readiness = expected['readiness']
    policy = next(p for p in raised['policies'] if p['id'] == rid)
    # Remove the ceilings in this counterfactual so the raised minimum is the only changed obligation.
    policy['definition']['rule']['lines'] = policy['definition']['rule']['lines'][:1]
    # The three-day rota prorates the configured weekly minimum before checking readiness.
    policy['definition']['rule']['lines'][0]['numbers'] = {
        'min': {'value': readiness['raised_minimum'], 'level': 'mandatory'}}
    shortfalls = quota_shortfalls(prepare_assignment_trials(raised))
    observed = {(row['code'], tuple(row['person_ids']), row['required'], row['possible'])
                for row in shortfalls if rid in row['rule_ids']}
    assert observed == {
        (readiness['code'], (person,), readiness['required'], readiness['possible'])
        for person in (first, second)}, shortfalls

    broad_only = copy.deepcopy(data)
    for policy in broad_only['policies']:
        if policy['id'] == rid:
            lines = policy['definition']['rule']['lines']
            policy['definition']['rule']['lines'] = [line for n, line in enumerate(lines) if line.get('_source_index', n) == 0]
    sessions = [ids[f's{index}'] for index in range(len(expected['assignment']))]
    bound = set()
    for seed in expected['seed_robustness']['seeds']:
        candidate = feasible(data, solve(data, seed))
        assignment = [[p['person_id'] for p in shift(candidate, session)['participants']] for session in sessions]
        assert assignment == [[ids[key]] for key in expected['assignment']]
        # A strict probe must enforce the broad cap even against fixed duties.
        contrary = solve(broad_only, seed, feasibility_only=True)
        assert contrary['status'] == expected['counterfactual']['without_person_line'], contrary
        bound.update((session, first) for session in sessions if first in {
            p['person_id'] for p in shift(candidate, session)['participants']})
    return {'assertions': {'validator', 'counterfactual', 'readiness', 'seed_robustness'}, 'bindings': {'workload': len(bound)}}


@register_check
def check_run_length_adjustment(data, ids, spec):
    expected = spec['expect']
    result = evaluate(data)
    assert result['valid'], result['findings']
    [finding] = [f for f in result['findings'] if f['rule_id'] == ids['pattern']]
    warning = expected['validator']
    assert (finding['code'], finding['severity'], finding['person_id']) == (
        warning['code'], warning['severity'], ids[warning['person']])

    for seed in expected['seed_robustness']['seeds']:
        candidate = solve(data, seed)
        assert candidate['solver_status'] == expected['seed_robustness']['status'], candidate
        assert not candidate['additions'] and not candidate['removals']
    return {'assertions': {'validator', 'seed_robustness'}, 'bindings': {'pattern': 1}}


@register_check
def check_overtime_cap(data, ids, spec):
    expected = spec['expect']
    [cap] = [p for p in data['policies'] if p.get('_overtime_cap_fact_id') == ids['offer']]
    assert evaluate(data)['valid']
    excess = copy.deepcopy(data)
    [second] = shift(excess, ids['next'])['participants']
    second['overtime'] = True
    findings = [row for row in finding_observations(evaluate(excess)) if row['rule_id'] == cap['id']]
    assert [(f['code'], f['person_id'], f['detail']['actual'], f['detail']['amount']) for f in findings] == [
        (expected['validator'], ids['p0'], 2, 1)]
    uncapped = disabled(excess, cap['id'])
    assert evaluate(uncapped)['valid']
    for seed in expected['seed_robustness']['seeds']:
        feasible(data, solve(data, seed, feasibility_only=True))
        assert solve(excess, seed, feasibility_only=True)['status'] == expected['counterfactual']
        feasible(uncapped, solve(uncapped, seed, feasibility_only=True))
    return {'assertions': {'validator', 'counterfactual', 'seed_robustness'}, 'bindings': {'offer': len(findings)}}


@register_check
def check_companion_cover(data, ids, spec):
    from apps.api import models as m
    from apps.api.db import transaction
    from apps.api.snapshots import domain_snapshot
    from packages.domain.generation import _generate as basic_generate, pair_attached
    from packages.domain.time import aware
    from packages.domain.validation import staffing_counts

    expected = spec['expect']
    sid, later, rid = ids['duty'], ids['later'], ids['strict']
    trainee, supervisor = ids['p3'], ids['p1']

    def rule_of(draft, rule_id=rid):
        return next(p for p in draft['policies'] if p['id'] == rule_id)

    def gaps(draft, shift_id, rule_id=rid):
        return finding(draft, 'SCOPED_COVERAGE_GAP', shift_id, None, rule_id)

    def check_one_pair(draft, rule_id=rid):
        [gap] = gaps(draft, sid, rule_id)
        detail = gap['detail']
        assert gap['severity'] == 'error'
        assert {key: detail[key] for key in ('required', 'available')} == {
            key: expected['validator'][key] for key in ('required', 'available')}
        assert detail['supervisor_shortfalls'] == {supervisor: 1}
        assert not gaps(draft, later, rule_id)
        duty = shift(draft, later)
        [count] = staffing_counts(draft, rule_of(draft, rule_id), duty, aware(duty['start']), aware(duty['end']))
        assert {key: count[key] for key in ('required', 'available')} == {
            key: expected['date_change'][key] for key in ('required', 'available')}

    check_one_pair(data)
    tags = copy.deepcopy(data)
    for person in (ids['p0'], supervisor):
        tags['people'][person]['tags'] = ['paired-cover']
    rule_of(tags)['definition']['rule']['when_conditions'] = {
        'conditions': [{'field': 'tags', 'values': ['paired-cover']}]}
    assert gaps(tags, sid)[0]['detail']['supervisor_shortfalls'] == {supervisor: 1}
    legacy = copy.deepcopy(data)
    legacy_rule = rule_of(legacy)['definition']['rule']
    legacy_rule.pop('when_conditions')
    legacy_rule.pop('companion_count')
    legacy_rule['when_person_ids'] = [ids['p0'], supervisor]
    assert evaluate(legacy)['valid']

    def check_pair(draft):
        [added] = [p for p in shift(draft, sid)['participants'] if p['person_id'] == trainee]
        assert added['supervisor_person_id'] == supervisor

    wrong_pair = copy.deepcopy(data)
    duty = shift(wrong_pair, sid)
    place(wrong_pair, sid, [
        *[{k: p.get(k) for k in ('person_id', 'participation', 'supervisor_person_id', 'fixed')} for p in duty['participants']],
        {'person_id': trainee, 'participation': 'trainee', 'supervisor_person_id': ids['p0'], 'fixed': True}])
    check_one_pair(wrong_pair)
    blocked = copy.deepcopy(data)
    blocked['eligibilities'] = [r for r in blocked['eligibilities'] if r['person_id'] != trainee]
    for seed in expected['seed_robustness']['seeds']:
        check_pair(feasible(data, solve(data, seed)))
        assert solve(wrong_pair, seed, feasibility_only=True)['status'] == expected['counterfactual']
        assert solve(blocked, seed, feasibility_only=True)['status'] == expected['counterfactual']
    kept_pair = copy.deepcopy(wrong_pair)
    next(p for p in shift(kept_pair, sid)['participants'] if p['person_id'] == trainee)['fixed'] = False
    assert solve(kept_pair, expected['seed_robustness']['seeds'][0], feasibility_only=True)['status'] == expected['counterfactual']
    kept_pair['mentorships'].append({'person_id': trainee, 'mentor_id': supervisor, 'starts_on': '2027-01-01',
                                     'assignment_type_ids': [ids['duty_type']], 'strength': 'preferred'})
    added, removed = [], []
    pair_attached(kept_pair, [shift(kept_pair, sid)], added, removed, kept_pair['workspace'])
    assert not added and not removed
    kept = next(p for p in shift(kept_pair, sid)['participants'] if p['person_id'] == trainee)
    assert kept['supervisor_person_id'] == ids[expected['kept_pair']['supervisor']]
    check_one_pair(kept_pair)

    without_setup = copy.deepcopy(data)
    without_setup['types'][ids['duty_type']]['definition'].pop('supervision')
    for duty_id in (sid, later):
        duty = shift(without_setup, duty_id)
        duty['type_snapshot']['definition'].pop('supervision')
        duty['participants'] = [p for p in duty['participants'] if p['participation'] != 'trainee']
    [setup_gap] = gaps(without_setup, sid)
    assert setup_gap['severity'] == 'error'
    assert {key: setup_gap['detail'][key] for key in ('required', 'available')} == expected['missing_supervision_setup']
    assert 'Set up supervision' in setup_gap['message']
    without_setup_result = solve(without_setup, expected['seed_robustness']['seeds'][0], feasibility_only=True)
    assert without_setup_result['status'] == expected['counterfactual'], (
        without_setup_result['status'], without_setup_result.get('solver_status'))

    # Seed the dated bindings through Access and acquire them through the ordinary scheduling snapshot.
    h = spec['_harness']
    identities = {row['id']: row for row in h.get('admin', '/api/access')['identities']}
    role = expected['role_change']
    for actor, person, ends_on in (('staff', ids['p0'], None), ('auditor', supervisor, role['ends_on'])):
        identity = identities[h.seed['identities'][actor]]
        h.command('admin', 'identity.link_person', {'person_id': person, 'reason': 'Synthetic companion role'},
                  identity['id'], identity['revision'])
        h.command('admin', 'role.grant', {**role, 'identity_id': identity['id'], 'ends_on': ends_on,
                                          'reason': 'Synthetic companion role'})
    definition = rule_of(data)['definition']
    role_rule = {**definition['rule'], 'when_conditions': {'conditions': [{'conditions': [
        {'field': 'roles', 'values': [role['role']]}]}]}}
    role_policy = h.command('coordinator', 'policy.create', {'name': 'Dated companion role', 'owner': 'Scenario coordinator',
        'source': 'Synthetic scenario', 'starts_on': role['starts_on'], 'definition': {**definition, 'rule': role_rule}})['record']
    with transaction(h.app.state.engine) as db:
        roles = domain_snapshot(db, db.get(m.Workspace, data['workspace']['id']),
                                policy_overrides=[{**role_policy, 'status': 'active', 'active': True}])
    roles['policies'] = [p for p in roles['policies'] if p['id'] != rid]
    check_one_pair(roles, role_policy['id'])
    check_pair(feasible(roles, solve(roles, expected['seed_robustness']['seeds'][0])))
    basic = basic_generate(data, 5)
    assert basic['status'] == expected['basic']
    check_pair(feasible(data, basic))
    return {'assertions': {'validator', 'boundary', 'counterfactual', 'seed_robustness', 'basic', 'date_change', 'role_change',
                           'kept_pair', 'missing_supervision_setup'},
            'bindings': {'strict': 1}}


@register_check
def check_archived_history(data, ids, spec):
    expected = spec['expect']
    harness = spec['_harness']
    past = harness.detail(ids[expected['staleness']['publication_rota']])['workspace']
    harness.lifecycle(past, 'restore')
    restored = harness.snapshot(data['workspace'])
    assert data['fingerprint'] != restored['fingerprint']

    for state, snapshot in (('archived', data), ('restored', restored)):
        report = evaluate(snapshot)
        [goal] = [row for row in report['goals'] if row['policy_id'] == ids['share'] and row['metric'] == 'duties']
        assert {row['person_id']: row['prior'] for row in goal['people']} == {
            ids[person]: count for person, count in expected['history'][state].items()}
        assert len(expected_findings(snapshot, ids, expected['rest'], 'rest')) == int(state == 'restored')
        for seed in expected['seed_robustness']['seeds']:
            candidate = feasible(snapshot, solve(snapshot, seed))
            assert [row['person_id'] for row in shift(candidate, ids['early'])['participants']] == [
                ids[expected['assignment'][state]]]
    return {'assertions': {'history', 'rest', 'staleness', 'seed_robustness'}, 'bindings': {'rest': 1, 'share': 1}}


@register_check
def check_overtime_offer_dates(data, ids, spec):
    expected = spec['expect']
    person = ids['p0']
    findings = [(row['shift_id'], row['person_id'], row['severity'])
                for row in finding_observations(evaluate(data)) if row['code'] == expected['validator']]
    assert findings == [(ids['outside'], person, 'warning')]

    empty = copy.deepcopy(data)
    for duty in ('inside', 'outside'):
        place(empty, ids[duty], [])
    for seed in expected['seed_robustness']['seeds']:
        draft = feasible(empty, solve(empty, seed))
        assert [(p['person_id'], p['overtime']) for p in shift(draft, ids['inside'])['participants']] == [(person, True)]
        assert shift(draft, ids['outside'])['participants'] == []
    return {'assertions': {'validator', 'seed_robustness'}, 'bindings': {'offer': len(findings)}}


@register_check
def check_protected_transition(data, ids, spec):
    from packages.domain.generation import generate as basic
    from packages.domain.rule_lines import weakens_safety_rules
    from tests.golden_safety import matching_errors, policy, resolve

    expected = spec['expect']
    rid, earlier, later, second_later, pid = (ids[key] for key in ('transition', 'earlier', 'later', 'second_later', 'person'))
    all_duties = {**data, 'people': {pid: data['people'][pid]}}
    data = {**all_duties, 'shifts': [s for s in all_duties['shifts'] if s['id'] != second_later],
            'focus_ids': [sid for sid in all_duties['focus_ids'] if sid != second_later]}
    both = copy.deepcopy(data)
    place(both, later, [pid])
    errors = matching_errors(both, rid, resolve(expected['validator'], ids))

    unset = copy.deepcopy(data)
    policy(unset, rid)['definition']['rule']['lines'][0]['settings']['forbidden_transition'].pop('protected_side')
    assert not weakens_safety_rules(unset['policies'], data['policies'])
    assert not weakens_safety_rules(data['policies'], unset['policies'])
    explicit_none = copy.deepcopy(unset)
    policy(explicit_none, rid)['definition']['rule']['lines'][0]['settings']['forbidden_transition']['protected_side'] = None

    fixed = copy.deepcopy(both)
    shift(fixed, earlier)['participants'][0]['fixed'] = True

    def require_earlier(source):
        source = copy.deepcopy(source)
        shift(source, earlier)['type_snapshot']['definition']['requirements'][0]['minimum'] = 1
        source['types'][ids['earlier_type']]['definition']['requirements'][0]['minimum'] = 1
        return source

    required = require_earlier(both)
    two_counterparts = require_earlier(all_duties)
    for sid in (later, second_later):
        place(two_counterparts, sid, [pid])
    conflicts = [row for row in finding_observations(evaluate(two_counterparts))
                 if row['rule_id'] == rid and row['code'] == 'FORBIDDEN_TRANSITION']
    assert {row['detail']['to_shift_id'] for row in conflicts} == {later, second_later}

    def assignments(draft, want):
        for key, people in resolve(want, ids).items():
            assert [p['person_id'] for p in shift(draft, ids[key])['participants']] == people

    def check(engine):
        assignments(feasible(both, engine(both)), expected['movable'])
        for source in (fixed, required):
            result = engine(source)
            assert not result['additions']
            assert [row['shift_id'] for row in result['removals']] == [later]
            assignments(feasible(source, result), expected['safe'])
        old, blank, quiet = engine(unset), engine(explicit_none), engine(data)
        for candidate, source in ((old, unset), (blank, explicit_none)):
            assignments(feasible(source, candidate), expected['unset'])
        assert (old['additions'], old['removals'], old['validation']) == (
            blank['additions'], blank['removals'], blank['validation'])
        assignments(feasible(data, quiet), expected['no_conflict'])
        assert (quiet['additions'], quiet['removals']) == (old['additions'], old['removals'])
        assert all(row['name'] != 'transition_protection' for row in quiet.get('objectives', []))
        result = engine(two_counterparts)
        assignments(feasible(two_counterparts, result), expected['two_counterparts']['assignments'])
        if 'objectives' in result:
            [row] = [row for row in result['objectives'] if row['name'] == 'transition_protection']
            assert row['value'] == expected['two_counterparts']['cost']

    check(lambda source: basic(source, 5))
    for seed in expected['seed_robustness']['seeds']:
        check(lambda source: solve(source, seed))
    return {'assertions': {'movable', 'safe', 'unset', 'no_conflict', 'two_counterparts', 'validator', 'seed_robustness'},
            'bindings': {'transition': len(errors)}}


@register_check
def check_lead_count_conflict(data, ids, spec):
    expected = spec['expect']
    outcome = expected['conflict']
    data = {**data, 'generation_options': {**data['generation_options'], **spec['inputs']['generation_options']}}
    check = evaluate(data)
    [conflict] = [f for f in check['findings'] if f['code'].startswith('LEAD')]
    assert (conflict['code'], conflict['severity'], conflict['shift_id']) == (outcome['code'], 'error', None)
    assert conflict['detail']['refresh_baseline'] is True
    [bounds] = conflict['detail']['bounds']
    assert not check['valid']
    assert {slot: bound['line_id'] for slot, bound in bounds.items()} == outcome['lines']
    assert {slot: bound['value'] for slot, bound in bounds.items()} == outcome['values']
    assert set(conflict['detail']['affected_shift_ids']) == {ids[k] for k in outcome['duties']}

    from packages.domain.generation import generate as greedy
    for result in [greedy(data, 5), *(solve(data, seed) for seed in expected['seed_robustness']['seeds'])]:
        assert result['solver_status'] == outcome['status']
        assert not result['additions'] and not result['removals']
        assert result['conflict']['causes'][0]['message'] == conflict['message']

    # Removing either incompatible bound restores a solvable range.
    bindings = {}
    for slot in ('minimum', 'maximum'):
        modified = copy.deepcopy(data)
        [overlay] = [p for p in modified['policies'] if p.get('_lead_count_sources')]
        [line] = overlay['definition']['rule']['lines']
        del line['numbers']['min' if slot == 'minimum' else 'max']
        result = solve(modified, expected['seed_robustness']['seeds'][0])
        assert result['status'] == 'candidate_feasible', result
        bindings[slot] = 1
    return {'assertions': {'conflict', 'seed_robustness'}, 'bindings': bindings}


@register_check
def check_staffing_combinations(data, ids, spec):
    from packages.domain.generation import generate as greedy
    from packages.domain.staffing_combinations import CODE

    expected = spec['expect']
    duty, capped = ids['duty'], ids['capped']
    order = expected['boundary']['people']

    def rank(validation, session):
        hits = [f for f in finding_observations(validation) if f['code'] == CODE and f['shift_id'] == session]
        assert all(f['severity'] == 'warning' for f in hits)
        return max((f['detail']['combination_rank'] for f in hits), default=0)

    for expected_rank, people in zip(expected['validator']['ranks'], order, strict=True):
        saved = copy.deepcopy(data)
        place(saved, duty, [ids[key] for key in people])
        place(saved, capped, [ids['p0']])
        checked = evaluate(saved)
        assert checked['valid']
        assert rank(checked, duty) == expected_rank

    over_cap = copy.deepcopy(data)
    place(over_cap, capped, [ids['p0'], ids['p1']])
    assert rank(evaluate(over_cap), capped) == 0
    assert finding(over_cap, 'MAXIMUM_PARTICIPANTS', capped, None, None)

    def candidate(result):
        draft = feasible(data, result)
        for session, people in expected['basic'].items():
            allowed = {ids[key] for key in people}
            actual = {p['person_id'] for p in shift(draft, ids[session])['participants']}
            assert actual <= allowed
            assert len(actual) == (expected['safety']['maximum'] if session == 'capped' else len(allowed))
        assert [rank(result['validation'], sid) for sid in (duty, capped)] == expected['validator']['scheduled_ranks']
        assert [rank(evaluate(draft), sid) for sid in (duty, capped)] == expected['validator']['scheduled_ranks']
        return draft

    saved = candidate(greedy(data, 5, deterministic=True))
    for seed in expected['seed_robustness']['seeds']:
        result = solve(data, seed)
        candidate(result)
        assert abs(result['compiled_component_values']['rules'] - result['objective_components']['rules']['value']) < 1e-6

    # Preserve the same saved placements in both engines and compare their observations to a fresh check.
    for row in saved['shifts']:
        if row['id'] in {duty, capped}:
            row['locked'] = True
    checked = evaluate(saved)
    for result in (greedy(saved, 5, deterministic=True), solve(saved, expected['seed_robustness']['seeds'][0])):
        assert not result['additions'] and not result['removals']
        assert [rank(result['validation'], sid) for sid in (duty, capped)] == [rank(checked, duty), rank(checked, capped)]
    return {'assertions': {'boundary', 'validator', 'seed_robustness', 'basic', 'safety'},
            'bindings': {'combinations': len(order)}}


def check_scenario(data, ids, spec):
    checks = scenario_checks()
    name = spec.get('check')
    if not isinstance(name, str) or name not in checks:
        raise ValueError(f"Golden scenario {spec['id']!r} needs a registered check, got {name!r}")
    return checks[name](data, ids, spec)
