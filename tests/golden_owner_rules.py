"""Golden witnesses for preserving assignments and enforcing an exact programme count."""
from copy import deepcopy

import pytest
from pydantic import ValidationError

from packages.contracts.schemas import PolicyDefinition, Scope
from packages.domain.assignment_override import assignment_reason_allowed
from packages.domain.overlap import per_session_overlaps
from packages.domain.validation import evaluate, finding_observations
from tests.golden_checks import feasible, place, register_check, retime, shift, solve
from tests.scheduler_departments import _id, apply


@register_check
def check_kept_assignments(data, ids, spec):
    expected = spec['expect']
    locked, person = ids['locked'], ids[expected['validator']['person']]
    [editable] = [s for s in data['shifts'] if s.get('series_id') == ids['series']]
    sid = editable['id']
    expansion = expected['template_expansion']
    assert editable['participants'] == expansion['participants']
    assert [(r['person_id'], r['code']) for r in editable['template_skipped']] == [
        (ids[expansion['skipped_person']], expansion['code'])]
    assert shift(data, locked)['locked']
    assert data['generation_options']['mode'] == 'fill_gaps'

    broken = deepcopy(data)
    place(broken, sid, [person])

    def clashes(work):
        return [r for r in finding_observations(evaluate(work)) if r['code'] == expected['validator']['overlap']]

    [clash] = clashes(broken)
    bindings = {'overlap': 1}
    assert clash['severity'] == 'error' and clash['person_id'] == person
    assert not assignment_reason_allowed(broken, clash)
    assert {clash['shift_id'], clash['detail']['overlap']['other_shift_id']} == {locked, sid}
    assert {key for key, rows in per_session_overlaps(broken).items() if rows} == {locked, sid}
    for key, count in (('start', 0), ('one_over', 1)):
        edge = deepcopy(broken)
        retime(edge, sid, expected['boundary'][key])
        assert len(clashes(edge)) == count

    open_duty = deepcopy(data)
    open_duty['shifts'] = [shift(open_duty, sid)]
    open_duty['focus_ids'] = [sid]
    open_duty['people'] = {person: data['people'][person]}
    open_duty['generation_options']['mode'] = 'rebalance'
    open_duty.pop('_person_rows', None)
    unavailable = deepcopy(open_duty)
    unavailable['availability'].append({'id': _id('golden-leave', person), 'person_id': person,
        'department_id': data['workspace']['department_id'], 'start': editable['start'], 'end': editable['end'],
        'kind': 'approved_leave'})
    protected = deepcopy(unavailable)
    protected['availability'][-1]['kind'] = 'protected_time'
    away = deepcopy(open_duty)
    away['rotations'].append({'id': _id('golden-away', person), 'person_id': person,
        'department_id': data['workspace']['department_id'], 'department_available': False,
        'starts_on': data['workspace']['starts_on'], 'ends_on': data['workspace']['ends_on']})
    zero = deepcopy(open_duty)
    limit = expected['zero_limit']
    limit_id = _id('golden-zero', person)
    zero['policies'].append({'id': limit_id, 'name': 'At most zero duties', 'active': True,
        'kind': 'max_duties', 'status': 'active', 'revision': 1, 'department_id': data['workspace']['department_id'],
        'starts_on': data['workspace']['starts_on'], 'ends_on': None,
        'definition': {'rule': {'kind': 'max_duties', 'window': 'day', 'maximum': limit['maximum']},
                       'scope': {'person_id': person}, 'severity': 'mandatory'}})
    blockers = (unavailable, protected, away, zero)
    for blocked, code in zip(blockers, expected['manual_reason_findings'], strict=True):
        forced = deepcopy(blocked)
        place(forced, sid, [person])
        [violation] = [r for r in finding_observations(evaluate(forced)) if r['code'] == code]
        assert assignment_reason_allowed(forced, violation)
        if code == limit['finding']:
            assert violation['rule_id'] == limit_id and violation['detail']['maximum'] == limit['maximum']
            bindings['zero_limit'] = 1

    leave_repair = deepcopy(unavailable)
    leave_repair['people'] = data['people']
    place(leave_repair, sid, [person])

    rebalance = deepcopy(broken)
    rebalance['generation_options']['mode'] = 'rebalance'
    outcomes = expected['generation']
    for seed in expected['seed_robustness']['seeds']:
        kept = solve(broken, seed)
        assert kept['status'] == outcomes['keep'] and not kept['removals'], kept
        assert shift(apply(broken, kept), sid)['participants'] == shift(broken, sid)['participants']
        assert clashes(apply(broken, kept))
        for source in (rebalance, leave_repair):
            moved = solve(source, seed)
            assert moved['status'] == outcomes['rebalance'], moved
            repaired = feasible(source, moved)
            assert [r['person_id'] for r in shift(repaired, sid)['participants']] == [ids[outcomes['replacement']]]
            assert moved['summary']['replaced_count'] == 1
            [replacement] = moved['summary']['replacements']
            assert (replacement['person_id'], replacement['shift_id'], replacement['person_name']) == (
                person, sid, data['people'][person]['display_name'])
            assert replacement['reason']
            if source is rebalance:
                assert shift(repaired, locked)['participants'] == shift(data, locked)['participants']
                bindings['lock'] = 1

        control = feasible(open_duty, solve(open_duty, seed, feasibility_only=True))
        assert [r['person_id'] for r in shift(control, sid)['participants']] == [person]
        for blocked in blockers:
            result = solve(blocked, seed, feasibility_only=True)
            assert result['status'] == 'requirements_conflict' and not result['additions'], result

    return {'assertions': {'validator', 'boundary', 'template_expansion', 'generation', 'zero_limit', 'seed_robustness'},
            'bindings': bindings}


@register_check
def check_exact_count(data, ids, spec):
    expected = spec['expect']
    witness, boundary = expected['validator'], expected['boundary']
    rule, person = ids['workload'], ids[witness['person']]
    long, clinic, extra = (ids[key] for key in ('long', 'clinic', 'extra'))

    def result(work):
        validation = evaluate(work)
        report = validation['quota_report']
        assert report['complete'], report
        rows = [r for r in report['rows'] if r['policy_id'] == rule]
        assert len(rows) == 2 and {r['person_id'] for r in rows} == {person}, rows
        assert {r['comparison'] for r in rows} == {'minimum', 'maximum'}, rows
        assert {r['amount'] for r in rows} == {boundary['exact']}, rows
        assert len({r['line_id'] for r in rows}) == 1
        return validation, {r['actual'] for r in rows}

    short = deepcopy(data)
    place(short, long, [person])
    within = deepcopy(short)
    place(within, clinic, [person])
    validation, units = result(within)
    assert validation['valid'] and units == {boundary['exact']}
    outside = deepcopy(within)
    place(outside, extra, [ids[witness['outside_programme']]])
    validation, units = result(outside)
    assert validation['valid'] and units == {boundary['exact']}
    above = deepcopy(within)
    place(above, extra, [person])
    bound = set()
    for work, actual, code in ((short, boundary['one_under'], witness['lower']),
                               (above, boundary['one_over'], witness['upper'])):
        checked, units = result(work)
        assert units == {actual}
        [observation] = [r for r in finding_observations(checked) if r.get('rule_id') == rule]
        assert (observation['code'], observation['person_id'], observation['severity']) == (code, person, 'error')
        bound.add(observation['code'])

    def lines(work):
        return next(p for p in work['policies'] if p['id'] == rule)['definition']['rule']['lines']

    def counts(work):
        return [r for r in evaluate(work)['quota_report']['rows'] if r['policy_id'] == rule]

    inheritance = expected['inheritance']
    inherited = deepcopy(short)
    [broader] = lines(inherited)
    specific = deepcopy(broader)
    specific.update(id=inheritance['person_line'], who={'conditions': [{'field': 'person_ids', 'values': [person]}]},
                    numbers={'max': {'value': boundary['exact'], 'level': None}})
    lines(inherited).append(specific)
    assert {(r['comparison'], r['line_id'], r['severity']) for r in counts(inherited)} == {
        ('minimum', broader['id'], 'mandatory'), ('maximum', specific['id'], 'mandatory')}
    specific['numbers']['min'] = {'value': None, 'level': 'mandatory'}
    assert {(r['comparison'], r['line_id']) for r in counts(inherited)} == {('maximum', specific['id'])}
    assert evaluate(inherited)['valid']

    separate = expected['separate_scope']
    scoped = deepcopy(above)
    [broader] = lines(scoped)
    narrower = deepcopy(broader)
    narrower.update(id=separate['line'],
                    where={'conditions': [{'field': 'assignment_type_ids', 'values': [ids['long_type']]}]},
                    numbers={'max': {'value': separate['maximum'], 'level': 'mandatory'}})
    lines(scoped).append(narrower)
    assert {(r['line_id'], r['amount'], r['actual']) for r in counts(scoped) if r['comparison'] == 'maximum'} == {
        (broader['id'], boundary['exact'], boundary['one_over']),
        (narrower['id'], separate['maximum'], separate['actual'])}

    location_kind = expected['location_kind']
    with pytest.raises(ValidationError, match=location_kind['field']):
        Scope.model_validate({'conditions': {'conditions': [
            {'field': location_kind['field'], 'values': [ids['location_kind']]}]}})

    forbidden = expected['programme_restrictions']
    off_limits = deepcopy(within)
    restriction_ids = set()
    for case in forbidden:
        sid = ids[case['session']]
        retime(off_limits, sid, case['start'])
        rid = _id('golden-programme-restriction', sid)
        restriction_ids.add(rid)
        definition = PolicyDefinition.model_validate({'rule': {'kind': 'restriction', **case['rule']},
            'scope': {'programme_id': ids['programme']}, 'severity': 'mandatory'}).model_dump(mode='json')
        off_limits['policies'].append({'id': rid, 'name': 'Programme duty restriction', 'kind': 'restriction',
            'status': 'active', 'active': True, 'revision': 1, 'department_id': data['workspace']['department_id'],
            'starts_on': data['workspace']['starts_on'], 'ends_on': None, 'definition': definition})

    def restrictions(work):
        return {(r['shift_id'], r['person_id'], r['code']) for r in finding_observations(evaluate(work))
                if r.get('rule_id') in restriction_ids}

    assert restrictions(off_limits) == {(ids[c['session']], person, 'RESTRICTION') for c in forbidden}
    for case in forbidden:
        place(off_limits, ids[case['session']], [ids[witness['outside_programme']]])
    assert not restrictions(off_limits)

    for duty in above['shifts']:
        for participant in duty['participants']:
            participant['fixed'] = True
    uncapped = deepcopy(above)
    [line] = lines(uncapped)
    line['numbers'].pop('max')
    outcomes = expected['counterfactual']
    for seed in expected['seed_robustness']['seeds']:
        planned = feasible(data, solve(data, seed, feasibility_only=True))
        assert result(planned)[1] == {boundary['exact']}
        assert [p['person_id'] for p in shift(planned, long)['participants']] == [person]
        assert solve(above, seed, feasibility_only=True)['status'] == outcomes['with_added_clinic']
        off = solve(uncapped, seed, feasibility_only=True)
        assert off['status'] == outcomes['upper_off'], off
        off_draft = feasible(uncapped, off)
        off_draft['policies'] = above['policies']
        checked, units = result(off_draft)
        assert units == {boundary['one_over']} and not checked['valid']
    return {'assertions': {'validator', 'boundary', 'counterfactual', 'inheritance', 'separate_scope', 'location_kind',
                           'programme_restrictions', 'seed_robustness'}, 'bindings': {'workload': len(bound)}}
