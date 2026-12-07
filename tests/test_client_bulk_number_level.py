"""Bulk Numbers strength (issue 396): Advisory keeps each number's own advisory level, and a safety number stays mandatory.

The entries are the served catalogue shape: the contracts' v2 entries with the API's safety annotation, so the client
reads the same `mandatory_reason` the server derives from ALWAYS_MANDATORY_KINDS."""
import json
import subprocess

import pytest

from apps.api.services.rule_catalogue import _display_safety_slots
from packages.contracts.rule_catalogue import RULE_CATALOGUE_V2

ADVISORY = ('critical', 'high', 'medium', 'low')


def _served(entry_id):
    entry = next(e for e in RULE_CATALOGUE_V2 if e['id'] == entry_id)
    return {'id': entry['id'], 'levels': list(entry['levels']), 'numbers': _display_safety_slots(entry['numbers'])}


def _levels(client_modules, cases):
    """bulkNumberLevel for each [entry, key, current, choice, line?] case, in one Node process."""
    script = (
        f"const m=await import({json.dumps((client_modules / 'rule_catalogue.js').as_uri())});"
        "const cases=JSON.parse(process.argv[1]);"
        "console.log(JSON.stringify(cases.map(([e,k,current,choice,line])=>m.bulkNumberLevel(e,k,current,choice,line??undefined))));"
    )
    result = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(cases)],
                            capture_output=True, text=True, check=True, timeout=15)
    return json.loads(result.stdout)


def test_advisory_keeps_each_numbers_own_advisory_level(client_modules):
    workload = _served('workload_limit')
    current = [*ADVISORY, 'mandatory', None, 'off']
    out = _levels(client_modules, [[workload, 'max', level, 'medium'] for level in current])
    # An advisory level is kept as it is; mandatory, inherited and off become the default advisory level.
    assert out == [*ADVISORY, 'medium', 'medium', 'medium'], out


def test_keep_mandatory_and_inherit_choices(client_modules):
    workload = _served('workload_limit')
    out = _levels(client_modules, [
        [workload, 'max', 'high', ''],
        [workload, 'max', None, ''],
        [workload, 'max', 'low', 'mandatory'],
        [workload, 'max', 'mandatory', 'inherit'],
        [workload, 'max', 'critical', 'inherit'],
    ])
    assert out == ['high', None, 'mandatory', None, None], out


def test_mandatory_on_a_preference_number_keeps_it_advisory(client_modules):
    """A number whose slots are all advisory can never become mandatory; its own advisory level is kept."""
    entry = {'id': 'preference_fixture', 'levels': ['mandatory', *ADVISORY],
             'numbers': {'target': [{'kind': 'fixture_target', 'advisory': True}]}}
    out = _levels(client_modules, [[entry, 'target', 'high', 'mandatory'], [entry, 'target', None, 'mandatory']])
    assert out == ['high', 'medium'], out


@pytest.mark.parametrize('entry_id,key', [
    ('rest_after_duty_run', 'min'),
    ('consecutive_duty_days', 'max'),
    ('duty_spacing', 'min'),
    ('people_per_session', 'min'),
])
def test_safety_numbers_stay_mandatory_whatever_is_chosen(client_modules, entry_id, key):
    """Hard limit 1: a number backed by ALWAYS_MANDATORY_KINDS is mandatory under Advisory and Inherit too."""
    served = _served(entry_id)
    assert all(slot.get('mandatory_reason') for slot in served['numbers'][key]), served['numbers'][key]
    out = _levels(client_modules, [[served, key, current, choice]
                                   for current in ('mandatory', 'high', None) for choice in ('mandatory', 'medium', 'inherit')])
    assert out == ['mandatory'] * 9, out
    # Keep leaves the stored level alone: the server's single effective-severity function still makes it mandatory.
    assert _levels(client_modules, [[served, key, 'mandatory', '']]) == ['mandatory']


def test_a_mixed_number_follows_the_lines_chosen_slot(client_modules):
    """duty_spacing's `apply` holds a safety transition and an advisory succession: the line's settings pick the slot."""
    served = _served('duty_spacing')
    kinds = {slot['kind']: bool(slot.get('mandatory_reason')) for slot in served['numbers']['apply']}
    safety = next(kind for kind, pinned in kinds.items() if pinned)
    other = next(kind for kind, pinned in kinds.items() if not pinned)
    out = _levels(client_modules, [
        [served, 'apply', 'mandatory', 'medium', {'settings': {safety: {}}}],
        [served, 'apply', 'mandatory', 'medium', {'settings': {other: {}}}],
        [served, 'apply', 'high', 'medium', None],
    ])
    assert out == ['mandatory', 'medium', 'high'], out
