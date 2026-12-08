import uuid
from copy import deepcopy
from datetime import datetime

import pytest
from pydantic import ValidationError

from packages.contracts.schemas import CatalogueRule, PolicyDefinition, StaffingCombinations
from packages.domain import generation
from packages.domain.rule_lines import expand
from packages.domain.staffing_combinations import CODE, membership_classes, rank_and_shortfall
from packages.domain.validation import evaluate
from tests.scheduler_departments import apply, department


def person_group(pid):
    return {'conditions': [{'field': 'person_ids', 'values': [pid]}]}


@pytest.mark.parametrize('counts,rank', [({3: [1]}, 1), ({3: [1], 1: [1]}, 0), ({}, 2)])
def test_overlapping_groups_use_distinct_people(counts, rank):
    assert rank_and_shortfall([[1, 1], [1, 0]], counts)[0] == rank


@pytest.mark.parametrize('change', [
    {'groups': 5}, {'combinations': [[1, 0]] * 11}, {'combinations': [[21, 0]]},
    {'combinations': [[True, 1]]}, {'combinations': [[0, 0]]},
    {'combinations': [[1]]}, {'combinations': [[1, 0], [1, 0]]},
])
def test_combination_contract_rejects_invalid_settings(h, change):
    group = person_group(h.seed['people'][0])
    settings = {'kind': 'staffing_combinations', 'groups': [group, group], 'combinations': [[1, 0]], **change}
    if 'groups' in change:
        settings['groups'] = [group] * change['groups']
    with pytest.raises(ValidationError):
        StaffingCombinations.model_validate(settings)


def test_staffing_slots_do_not_share_selection_or_conditional_credit(h):
    a, b = map(person_group, h.seed['people'][:2])
    line = {'id': h.seed['people'][0], 'numbers': {'min': {'value': 1, 'level': 'mandatory'},
            'max': {'value': 2, 'level': 'mandatory'}, 'apply': {'level': 'medium'}},
            'settings': {'minimum_cover': {'selection_order': [b], 'credit_conditions': a, 'credit_minimum_others': 1},
                         'staffing_combinations': {'groups': [a, b], 'combinations': [[1, 1], [1, 0]]}}}
    raw = {'kind': 'catalogue', 'id': 'people_per_session', 'catalogue_version': 2, 'lines': [line]}
    rule = CatalogueRule.model_validate(raw)
    copies = {p['kind']: p['definition'] for p in expand({
        'id': h.seed['people'][0], 'definition': {'rule': rule.model_dump(mode='json')}})}
    assert copies['minimum_cover']['rule']['selection_order']
    assert copies['minimum_cover']['rule']['credit_minimum_others'] == 1
    assert copies['maximum_participants']['severity'] == 'mandatory'
    preference = copies['staffing_combinations']
    assert preference['severity'] == 'advisory'
    assert set(preference['rule']) == {'kind', 'groups', 'combinations'}
    for change in ({'apply': {'level': 'mandatory'}}, {'max': {'value': 1, 'level': 'mandatory'}}):
        invalid = deepcopy(raw)
        invalid['lines'][0]['numbers'].update(change)
        with pytest.raises(ValidationError):
            CatalogueRule.model_validate(invalid)


def test_staffing_group_membership_holds_throughout_its_interval(h):
    w = h.shift(h.workspace(), start='2026-10-05T22:00:00+03:00',
                end='2026-10-06T02:00:00+03:00', people=[])['workspace']
    data = h.snapshot(w)
    [shift] = [s for s in data['shifts'] if s['id'] in data['focus_ids']]
    pid = h.seed['people'][0]
    [membership, *_] = [r for r in data['memberships'] if r['person_id'] == pid and r['category_id'] == h.seed['category']]
    membership['ends_on'] = '2026-10-06'
    group = {'conditions': [{'field': 'category_ids', 'values': [h.seed['category']]}]}
    start, midnight, end = map(datetime.fromisoformat, (
        shift['start'], '2026-10-06T00:00:00+03:00', shift['end']))
    assert membership_classes(data, [group], shift, start, midnight, {pid: 1}) == {1: [1]}
    assert not membership_classes(data, [group], shift, midnight, end, {pid: 1})
    assert not membership_classes(data, [group], shift, start, end, {pid: 1})


def combination_definition(h, *, severity='advisory', exceptions=False, context=None):
    rule = {'kind': 'staffing_combinations', 'groups': [person_group(h.seed['people'][0])], 'combinations': [[1]]}
    return PolicyDefinition.model_validate({'rule': rule, 'scope': {}, 'severity': severity,
                                            'exception_allowed': exceptions}, context=context)


@pytest.mark.parametrize('severity,exceptions,context', [
    ('mandatory', False, {'resolved_catalogue_line': True}),
    ('advisory', True, {'resolved_catalogue_line': True}),
    ('advisory', False, None),
    ('advisory', False, {'resolved_catalogue_line': False}),
], ids=['mandatory', 'person-exceptions', 'outside-a-line', 'unresolved-line'])
def test_policy_contract_keeps_staffing_combinations_an_advisory_line_slot(h, severity, exceptions, context):
    with pytest.raises(ValidationError, match='Set staffing combinations as an advisory slot on a staffing line'):
        combination_definition(h, severity=severity, exceptions=exceptions, context=context)
    for allowed in ({'resolved_catalogue_line': True}, {'historical': True}):
        assert combination_definition(h, context=allowed).severity == 'advisory'


def staffing_line(h, numbers=None, settings=None):
    a, b = map(person_group, h.seed['people'][:2])
    return {'id': h.seed['people'][0], 'numbers': numbers or {
                'min': {'value': 1, 'level': 'mandatory'}, 'max': {'value': 2, 'level': 'mandatory'},
                'apply': {'level': 'medium'}},
            'settings': settings or {'staffing_combinations': {'groups': [a, b], 'combinations': [[1, 1], [1, 0]]}}}


@pytest.mark.parametrize('change,message', [
    (lambda raw, combination: raw.update(settings={'staffing_combinations': combination}),
     'Set staffing combinations on the line they apply to'),
    (lambda raw, combination: raw['lines'][0]['numbers'].pop('apply'),
     'Line 1: turn on staffing combinations to set their groups and counts'),
], ids=['rule-settings', 'line-without-apply'])
def test_catalogue_contract_keeps_staffing_combinations_on_a_switched_on_line(h, change, message):
    raw = {'kind': 'catalogue', 'id': 'people_per_session', 'catalogue_version': 2, 'lines': [staffing_line(h)]}
    CatalogueRule.model_validate(raw)
    change(raw, deepcopy(raw['lines'][0]['settings']['staffing_combinations']))
    with pytest.raises(ValidationError, match=message):
        CatalogueRule.model_validate(raw)


@pytest.mark.parametrize('combinations,met', [([[1, 1], [0, 2], [0, 1]], False), ([[0, 1], [0, 2]], True)],
                         ids=['first-combination-rare', 'first-combination-met-at-once'])
def test_greedy_tries_each_combination_profile_once_at_department_scale(h, monkeypatch, combinations, met):
    """A department-wide preference adds a few trials per session, not one per candidate (150 people)."""
    data, _ = department(h, 2153, people=150, days=2, clinics=3)
    sessions = len(data['shifts'])
    # Group A is one person who can take at most one duty a day; group B is the whole regular rank.
    rare = {'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [h.seed['people'][2]]}]}
    rank = {'conditions': [{'field': 'category_ids', 'op': 'any', 'values': [h.seed['category']]}]}
    definition = PolicyDefinition.model_validate({
        'rule': {'kind': 'staffing_combinations', 'groups': [rare, rank], 'combinations': combinations},
        'scope': {}, 'severity': 'advisory'}, context={'resolved_catalogue_line': True}).model_dump(mode='json')
    preference = {'id': str(uuid.UUID(int=2153)), 'revision': 1, 'name': 'Synthetic staffing combinations',
                  'kind': 'staffing_combinations', 'status': 'active', 'active': True,
                  'department_id': data['workspace']['department_id'], 'starts_on': '2020-01-01', 'ends_on': None,
                  'definition': definition}
    trials = []
    trial = generation.Recheck.trial
    monkeypatch.setattr(generation.Recheck, 'trial', lambda self, *args: trials.append(1) or trial(self, *args))

    def run(snapshot):
        trials.clear()
        original = deepcopy(snapshot)
        result = generation.generate(snapshot, 600, deterministic=True)
        assert snapshot == original
        assert result['status'] == 'candidate_feasible'
        return result, len(trials)

    plain, plain_trials = run(data)
    preferred = {**data, 'policies': [*data['policies'], preference]}
    result, preferred_trials = run(preferred)
    # Before the per-profile scan, each seat tried every candidate: about three times the plain trials here.
    assert preferred_trials <= plain_trials + 4 * sessions, (plain_trials, preferred_trials, sessions)

    def ranks(validation):
        return sum(f['detail']['combination_rank'] for f in validation['findings'] if f['code'] == CODE)

    assert all(f['severity'] == 'warning' for f in result['validation']['findings'] if f['code'] == CODE)
    # An advisory preference never costs mandatory cover or quotas.
    mandatory = slice(0, 2)
    assert all(new <= old for new, old in zip(generation.deficit_score(result['validation'])[mandatory],
                                              generation.deficit_score(plain['validation'])[mandatory]))
    assert result['validation']['valid'] or not plain['validation']['valid']
    # Ordering by the preference never leaves the sessions further from it than a rota that ignores it.
    assert ranks(result['validation']) <= ranks(evaluate(apply(preferred, plain)))
    assert (ranks(result['validation']) == 0) is met


def advisory_combination(department_id, people, combinations, name=2153):
    """One active advisory preference: a single group naming `people`."""
    group = {'conditions': [{'field': 'person_ids', 'op': 'any', 'values': people}]}
    definition = PolicyDefinition.model_validate({
        'rule': {'kind': 'staffing_combinations', 'groups': [group], 'combinations': combinations},
        'scope': {}, 'severity': 'advisory'}, context={'resolved_catalogue_line': True}).model_dump(mode='json')
    return {'id': str(uuid.UUID(int=name)), 'revision': 1, 'name': 'Synthetic staffing combinations',
            'kind': 'staffing_combinations', 'status': 'active', 'active': True, 'department_id': department_id,
            'starts_on': '2020-01-01', 'ends_on': None, 'definition': definition}


def greedy_additions(snapshot, names):
    original = deepcopy(snapshot)
    result = generation.generate(snapshot, 60, deterministic=True)
    assert snapshot == original
    return result, sorted((names.get(r['participant']['shift_id']), names.get(r['participant']['person_id']))
                          for r in result['additions'])


def first_place_beside_a_combination(data, ids, spec):
    """Trainee X is ordered first and holds no first place; Y holds the open first place with the supervisor. Both
    sit in one group whose combination needs two places, more than the session has left."""
    from tests.golden_checks import disabled, place, shift
    from tests.golden_safety import policy

    trial = data
    for key in ('spread', 'weekly', 'prefer_second'):
        trial = disabled(trial, ids[key])
    first, second, supervisor = (ids[key] for key in ('one', 'two', 'p0'))
    x, y = sorted([ids['p2'], ids['p3']])
    policy(trial, ids['prefer_first'])['definition']['scope'].update(weekdays=list(range(7)), person_ids=[x])
    trial['organisation']['week_start'] = 0
    trial['generation_options']['allocation_order'] = 'tiered'
    trial['types'][ids['duty_type']]['definition']['requirements'][0].update(minimum=1, maximum=2)
    for sid in (first, second):
        shift(trial, sid)['type_snapshot']['definition']['requirements'][0].update(minimum=1, maximum=2)
        place(trial, sid, [{'person_id': supervisor, 'participation': 'supervisor', 'fixed': True}])
    lines = policy(trial, ids['order'])['definition']['rule']['lines']
    line, = lines
    line['who'] = {'conditions': [{'field': 'person_ids', 'values': [y]}]}
    line['settings']['allocation_preference'].update(supervisor_ids=[supervisor])
    other = deepcopy(line)
    other['id'] = str(uuid.UUID(int=21531))
    other['who'] = {'conditions': [{'field': 'person_ids', 'values': [x]}]}
    other['settings']['allocation_preference'].update(first_trainee_places=False)
    lines.append(other)
    preference = advisory_combination(trial['workspace']['department_id'], [x, y], [[2]])
    names = {first: 'one', second: 'two', x: 'X', y: 'Y'}
    outcomes = {}
    for label, snapshot in (('without', trial), ('with', {**trial, 'policies': [*trial['policies'], preference]})):
        result, outcomes[label] = greedy_additions(snapshot, names)
        if label == 'with':
            assert {f['shift_id'] for f in result['validation']['findings'] if f['code'] == CODE} == {first, second}
    return outcomes


def test_greedy_still_fills_an_open_first_place_on_a_session_short_of_its_combination(golden_case):
    """A candidate with the same combination profile as one already tried keeps the trial it had without the
    preference: here, the open first trainee place."""
    outcomes = golden_case('A-SPREAD-01', first_place_beside_a_combination)
    assert outcomes['without'] == outcomes['with'] == [('one', 'Y'), ('two', 'Y')]


def test_greedy_uses_an_overflow_place_for_a_combination_after_a_candidate_without_one(h):
    """X and Y meet the combination alike, but only Y may take the limit's overflow place."""
    incumbent, *others = h.seed['people']
    x, y = sorted(others)
    rank = h.configure('categories', {'name': 'Overflow rank (test)', 'starts_on': '2020-01-01'})['record']['id']
    h.command('coordinator', 'membership.create', {'person_id': y, 'category_id': rank, 'starts_on': '2020-01-01'})
    h.policy({'kind': 'maximum_participants', 'maximum': 1, 'overflow_maximum': 1, 'overflow_category_ids': [rank]})
    data = h.snapshot(h.shift(h.workspace(), people=[incumbent])['workspace'])
    [sid] = data['focus_ids']
    names = {sid: 'session', x: 'X', y: 'Y'}
    preference = advisory_combination(data['workspace']['department_id'], [x, y], [[1]])
    assert greedy_additions(data, names)[1] == []
    result, additions = greedy_additions({**data, 'policies': [*data['policies'], preference]}, names)
    assert additions == [('session', 'Y')]
    assert result['validation']['valid']
    assert [f['severity'] for f in result['validation']['findings'] if f['code'] == 'CAPACITY_OVERFLOW'] == ['warning']
    assert not any(f['code'] == CODE for f in result['validation']['findings'])
