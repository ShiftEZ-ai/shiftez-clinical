"""Authoring, snapshot history and elapsed-time boundaries for mandatory duty runs."""
from uuid import uuid4

import pytest
from pydantic import ValidationError

from packages.contracts.schemas import PolicyDefinition
from packages.domain.conditions import active_rules
from packages.domain.duty_runs import evaluate_duty_run
from packages.domain.time import aware
from tests.test_conversion_safety_kinds import store_level
from tests.test_rule_catalogue_api import approve, line, propose


@pytest.mark.parametrize('entry,kind,key,value,settings', [
    ('consecutive_duty_days', 'max_consecutive_duty_days', 'max', 2, {}),
    ('rest_after_duty_run', 'rest_after_duty_run', 'min', 12.5, {'run_days': 2}),
])
def test_catalogue_admits_only_mandatory_duty_runs(h, entry, kind, key, value, settings):
    settings = {kind: {'assignment_type_ids': [h.seed['type']], **settings}}
    mandatory = line(numbers={key: {'value': value, 'level': 'mandatory'}}, settings=settings)
    advisory = {**mandatory, 'numbers': {key: {'value': value, 'level': 'medium'}}}
    advisory_rule = {'kind': 'catalogue', 'catalogue_version': 2, 'id': entry, 'lines': [advisory]}
    with pytest.raises(ValidationError, match='Safety rules are always mandatory'):
        PolicyDefinition.model_validate({'rule': advisory_rule})
    missing = {**mandatory, 'settings': {kind: {}}}
    propose(h, entry, [missing], status=422, catalogue_version=2)
    foreign = {**mandatory, 'settings': {kind: {**settings[kind], 'assignment_type_ids': [str(uuid4())]}}}
    propose(h, entry, [foreign], status=404, catalogue_version=2)
    record = approve(h, propose(h, entry, [mandatory], catalogue_version=2)['record'])
    store_level(h, record, 0, key)
    data = h.snapshot(h.workspace())
    [effective] = [p['definition'] for p in active_rules(data) if p['id'] == record['id']]
    assert effective['severity'] == 'mandatory'
    assert effective['rule'] == {'kind': kind, **settings[kind], ('maximum' if key == 'max' else 'hours'): value}


def test_rest_rule_loads_published_context_beyond_the_default_snapshot_window(h):
    type_id = h.configure('assignment_types', {'name': 'Synthetic overnight duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 1}]}})['record']['id']
    h.policy({'kind': 'rest_after_duty_run', 'assignment_type_ids': [type_id], 'run_days': 31, 'hours': 168})
    prior = h.workspace(start='2026-10-04', end='2026-10-05')
    duty = h.shift(prior, typ=type_id)
    publication = h.publish(duty['workspace'])
    draft = h.workspace(start='2026-11-10', end='2026-11-11')
    data = h.snapshot(draft)
    assert any(row['workspace_id'] == publication['workspace']['id']
               and row['id'] not in data['focus_ids'] for row in data['shifts'])


def test_rest_uses_elapsed_time_across_dst_and_counts_external_work():
    person = 'person'
    a, b = aware('2027-03-13T20:00:00-05:00'), aware('2027-03-13T23:00:00-05:00')
    shift = {'id': 'night', 'assignment_type_id': 'night', 'service_ids': []}
    data = {'organisation': {'timezone': 'America/New_York', 'week_start': 0},
            'types': {'night': {'department_id': 'department'}},
            'availability': [{'person_id': person, 'kind': 'external_commitment',
                              'start': '2027-03-14T11:00:00-04:00', 'end': '2027-03-14T14:00:00-04:00'}]}
    policy = {'id': 'rest', 'status': 'active', 'name': 'Duty run rest', 'department_id': 'department',
              'definition': {'scope': {}, 'rule': {'kind': 'rest_after_duty_run', 'assignment_type_ids': ['night'],
                                                  'run_days': 1, 'hours': 12}}}
    findings = []

    def record(*row):
        findings.append(row)

    evaluate_duty_run(data, policy, person, [(shift, {}, a, b)], {'night'}, record)
    [violation] = findings
    assert violation[0] == 'REST_AFTER_DUTY_RUN' and violation[-1]['actual_hours'] == 11
    findings.clear()
    next_day = ({**shift, 'id': 'continuation'}, {},
                aware('2027-03-14T20:00:00-04:00'), aware('2027-03-15T08:00:00-04:00'))
    evaluate_duty_run(data, policy, person, [(shift, {}, a, b), next_day], {'night'}, record)
    assert not findings
    data['availability'][0]['start'] = '2027-03-14T12:00:00-04:00'
    evaluate_duty_run(data, policy, person, [(shift, {}, a, b)], {'night'}, record)
    assert not findings
