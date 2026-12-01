from copy import deepcopy
from datetime import datetime

import pytest
from pydantic import ValidationError

from packages.contracts.schemas import CatalogueRule, StaffingCombinations
from packages.domain.rule_lines import expand
from packages.domain.staffing_combinations import membership_classes, rank_and_shortfall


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
