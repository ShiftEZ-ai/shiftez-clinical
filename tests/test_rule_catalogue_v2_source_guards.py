"""Preserved defaults and mixed safety remain guarded through the existing authoring API."""
import copy
import uuid

import pytest

from .clock_support import freeze_clock
from .conftest import sqlite_harness
from .test_rule_catalogue_v2_api import proposed


CATALOGUE = '/api/rules/catalogue?version=2&include_hidden=true'


def line(**more):
    return {'id': str(uuid.uuid4()), 'numbers': {'max': {'value': 5}}, **more}


def propose(h, lines, current=None, **more):
    status = more.pop('status', 200)
    return h.command('coordinator', 'rule.propose', {
        'catalogue_id': 'workload_limit', 'catalogue_version': 2,
        'expected_policy_id': current['id'] if current else None,
        'expected_revision': current['revision'] if current else None,
        'lines': lines, 'reason': 'Review a workload change', **more,
    }, status=status)


def convert(h):
    conversion = proposed(h)
    h.command('approver', 'rule.catalogue.activate', {'reason': 'Independent department review'},
        conversion['id'], conversion['revision'])


def activate_inherited_default(h):
    # The category row really inherits its default. Explicit listed rows no longer
    # preserve an unused default, but stored default carriers retain these guards.
    source = h.command('coordinator', 'policy.create', {
        'name': 'Synthetic rank cap with inherited default', 'owner': 'Synthetic department',
        'source': 'Synthetic source default fixture', 'starts_on': '2020-01-01',
        'definition': {'rule': {'kind': 'max_duties', 'maximum': 5, 'window': 'week'},
                       'listed_only': True, 'per_person': [{'category_ids': [h.seed['category']], 'amount': None}]},
    })['record']
    h.command('approver', 'policy.activate', {'reason': 'Independent source review'}, source['id'], source['revision'])
    convert(h)


def workload_policy(page):
    return next(e['rule'] for e in page['entries'] if e['id'] == 'workload_limit')


def converted_default(h):
    activate_inherited_default(h)
    current = workload_policy(h.get('coordinator', CATALOGUE))
    assert any(row.get('source_default') for row in current['definition']['rule']['lines'])
    return current


def converted_general(h):
    h.policy({'kind': 'max_duties', 'maximum': 5, 'window': 'week'})
    convert(h)
    return workload_policy(h.get('coordinator', CATALOGUE))


@pytest.fixture
def catalogue_clone(tmp_path_factory, database_template):
    yield from sqlite_harness(tmp_path_factory.mktemp('catalogue-clone'), database_template)


def test_converted_catalogue_cache_isolated_between_clones(h, catalogue_clone, monkeypatch):
    freeze_clock(monkeypatch)
    policies, etags = [], []
    for clone in (h, catalogue_clone):
        activate_inherited_default(clone)
        response = clone.client('coordinator').get(CATALOGUE)
        assert response.status_code == 200, response.text
        policies.append(workload_policy(response.json()))
        etags.append(response.headers['etag'])

    # Equal validators show the read stamps match despite independent policy identities.
    assert etags[0] == etags[1]
    first, current = policies
    active = catalogue_clone.get('coordinator', '/api/policies?status=active')['policies']
    expected = next(row for row in active if row['definition']['rule'].get('id') == 'workload_limit'
                    and row['definition']['rule'].get('catalogue_version') == 2)
    assert current['id'] == expected['id'] != first['id']
    lines = current['definition']['rule']['lines']
    defaults = {row['id']: row['source_default'] for row in lines if row.get('source_default')}
    assert defaults
    assert defaults == {row['id']: row['source_default'] for row in expected['definition']['rule']['lines']
                        if row.get('source_default')}
    assert propose(catalogue_clone, lines, current)['record']['status'] == 'proposed'


def test_migrated_sources_that_both_apply_report_no_line_replacement(h):
    everyone = h.policy({'kind': 'max_duties', 'maximum': 5, 'window': 'week'})
    ranked = h.policy({'kind': 'max_duties', 'maximum': 3, 'window': 'week'},
                      scope={'category_ids': [h.seed['category']]})
    convert(h)
    entry = next(e for e in h.get('coordinator', '/api/rules/catalogue?version=2')['entries'] if e['id'] == 'workload_limit')
    lines = entry['rule']['definition']['rule']['lines']
    sources = [row for row in lines if (row.get('source_bindings', {}).get('max') or {}).get('policy_id') in {everyone['id'], ranked['id']}]
    assert len(sources) == 2
    assert len({row['source_bindings']['max']['precedence_partition'] for row in sources}) == 2
    assert entry['line_replaces'] == {} and entry['line_overlaps'] == {}
    from packages.domain.rule_lines import expand
    expanded = expand(entry['rule'])
    assert {row['definition']['rule']['maximum'] for row in expanded if row['definition']['rule']['kind'] == 'max_duties'} == {3, 5}
    checked = h.client('coordinator').post('/api/rules/catalogue/workload_limit/check', json={
        'catalogue_version': 2, 'lines': lines}).json()
    assert checked['issues'] == []
    assert checked['line_replaces'] == {} and checked['overlaps'] == []
    expected = {row['id']: {'max': ['mandatory']} for row in sources}
    assert checked['applied_strengths'] == entry['applied_strengths']
    assert {line_id: checked['applied_strengths'][line_id] for line_id in expected} == expected
    # The waiting version is a different selection from the in-force entry in the same detail response.
    edited = copy.deepcopy(lines)
    edited[0]['note'] = 'Review note'
    waiting = propose(h, edited, entry['rule'])['record']
    detail = h.get('coordinator', f'/api/rules/catalogue/workload_limit/detail?version=2&policy_id={waiting["id"]}')
    assert (detail['check']['applied_strengths'] == detail['entry']['proposed']['check']['applied_strengths']
            == checked['applied_strengths'])


def test_converted_obligation_cannot_acquire_an_unmapped_numeric_slot(h):
    current = converted_general(h)
    lines = copy.deepcopy(current['definition']['rule']['lines'])
    lines[0]['numbers']['min'] = {'value': 1}
    response = propose(h, lines, current, status=409)
    assert response['error']['code'] == 'SOURCE_NUMBER_IMMUTABLE'


def test_converted_obligation_keeps_its_editable_existing_number(h):
    current = converted_general(h)
    lines = copy.deepcopy(current['definition']['rule']['lines'])
    lines[0]['numbers']['max']['value'] = 8
    waiting = propose(h, lines, current)['record']
    assert waiting['definition']['rule']['lines'][0]['numbers']['max']['value'] == 8
    assert waiting['definition']['rule']['lines'][0]['source_bindings'] == lines[0]['source_bindings']


def test_ordinary_authoring_cannot_invent_a_source_default(h):
    convert(h)
    response = propose(h, [line(source_default=line())], status=409)
    assert response['error']['code'] == 'SOURCE_BINDING_IMMUTABLE'


@pytest.mark.parametrize('change', ['edit_default', 'delete_default', 'delete_carrier'])
def test_converted_inherited_default_cannot_be_changed_or_lost(h, change):
    current = converted_default(h)
    lines = copy.deepcopy(current['definition']['rule']['lines'])
    carrier = next(row for row in lines if row.get('source_default'))
    if change == 'edit_default':
        carrier['source_default']['numbers']['max']['value'] = 8
    elif change == 'delete_default':
        carrier.pop('source_default')
    elif change == 'delete_carrier':
        lines = [row for row in lines if row['id'] != carrier['id']]
    response = propose(h, lines, current, status=409)
    assert response['error']['code'] == 'SOURCE_BINDING_IMMUTABLE'


@pytest.mark.parametrize('on', [True, False])
def test_unchanged_source_default_roundtrips_through_existing_proposal(h, on):
    current = converted_default(h)
    lines = copy.deepcopy(current['definition']['rule']['lines'])
    waiting = propose(h, lines, current, on=on)['record']
    # The typed editor fields are projections; every stored field and preserved baseline must survive unchanged.
    assert waiting['definition']['rule']['lines'] == [{k: v for k, v in row.items() if k not in {'mode', 'measure', 'period'}}
                                                    for row in lines]
    assert waiting['definition']['rule']['on'] is on
    assert waiting['status'] == 'proposed'


def test_person_rule_read_classifies_each_mixed_v2_obligation(h):
    convert(h)
    rows = [line(settings={'max_duties': {'window': 'week'}}),
            line(numbers={'apply': {'value': None}}, settings={'restriction': {}})]
    waiting = propose(h, rows)['record']
    h.command('approver', 'policy.activate', {'reason': 'Independent mixed-rule review'}, waiting['id'], waiting['revision'])
    data = h.get('coordinator', '/api/policies/applies?person_id=' + h.seed['people'][0] + '&day=2026-10-04')
    matched = {row['kind']: row for row in data['rules'] if row['policy_id'] == waiting['id']}
    assert set(matched) == {'max_duties', 'restriction'}
    assert 'safety: every line that holds applies' in matched['restriction']['why']
    assert 'most specific line that sets it' in matched['max_duties']['why']
