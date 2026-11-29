"""Companion cover's Who triggers cover in the rule editor (rule_catalogue.ts), from the real compiled client in Node:
the fields the contract allows, the trigger a new rule needs, and conditions replacing a named trigger."""
import json
import subprocess

from packages.contracts import schemas as s
from packages.contracts.rule_catalogue import catalogue_entry

PEOPLE = [{'key': 'person_ids', 'label': 'Person', 'choices': []}, {'key': 'category_ids', 'label': 'Rank', 'choices': []},
          {'key': 'tags', 'label': 'Tag', 'choices': []}]
TREE = {'match': 'all', 'conditions': [{'field': 'roles', 'op': 'any', 'values': ['credentialer']}]}


def run(client_modules, body, expression):
    script = (f"const m=await import({json.dumps((client_modules/'rule_catalogue.js').as_uri())});const i=JSON.parse(process.argv[1]);"
              f"console.log(JSON.stringify({expression}));")
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(body, default=list)],
                         capture_output=True, text=True, check=True, timeout=15)
    return json.loads(out.stdout)


def needs(client_modules, settings, lines=(), version=2):
    body = {'entry': catalogue_entry('companion_cover', version), 'settings': settings, 'lines': list(lines)}
    return run(client_modules, body, 'm.missingNeeds(i.entry,i.settings,i.lines)')


def test_who_triggers_cover_offers_the_contracts_fields_with_its_roles(client_modules):
    only = s.MinimumCover.model_json_schema()['properties']['when_conditions']['x-condition-fields']
    fields = run(client_modules, {'fields': PEOPLE, 'only': only}, 'm.limitedFields(i.fields,i.only)')
    assert [f['key'] for f in fields] == only == sorted(only)
    assert 'person_ids' not in [f['key'] for f in fields]
    role = next(f for f in fields if f['key'] == 'roles')
    assert role['label'] == next(d['label'] for d in s.CONDITION_FIELD_DEFINITIONS if d['key'] == 'roles')
    assert role['choices'] == [{'value': r, 'label': s.ROLE_LABELS[r]} for r in s.ROLE_NAMES]
    assert run(client_modules, {'fields': PEOPLE}, 'm.limitedFields(i.fields,i.only)') is None  # no limit: every field


def test_a_new_companion_rule_needs_a_trigger_from_either_form(client_modules):
    asked = ['Who triggers cover']
    assert needs(client_modules, {}) == asked
    assert needs(client_modules, {'minimum_cover': {'when_conditions': TREE}}) == []
    assert needs(client_modules, {'minimum_cover': {'when_person_ids': ['p1']}}) == []  # a named rule stays valid
    named = {'id': 'l1', 'settings': {'minimum_cover': {'when_person_ids': ['p1']}}}
    bare = {'id': 'l2', 'settings': {}}
    assert needs(client_modules, {}, [named, {**named, 'id': 'l3'}]) == []  # every line carries its own
    assert needs(client_modules, {}, [named, bare]) == asked
    # The older catalogue already needs its named people: said once, by its own need.
    assert needs(client_modules, {}, version=1) == ['Only when these people are on duty']


def test_other_rules_ask_for_no_trigger(client_modules):
    body = {'entry': catalogue_entry('people_per_session', 2), 'settings': {}}
    assert 'Who triggers cover' not in run(client_modules, body, 'm.missingNeeds(i.entry,i.settings,[])')


def test_conditions_replace_a_named_trigger(client_modules):
    def cleared(out, inherited):
        return run(client_modules, {'out': out, 'inherited': inherited}, 'm.clearNamedTrigger(i.out,i.inherited)')
    switched = {'minimum_cover': {'when_conditions': TREE, 'when_person_ids': ['p1'], 'companion_count': 'supervisor'}}
    assert cleared(switched, {}) == {'minimum_cover': {'when_conditions': TREE, 'companion_count': 'supervisor'}}
    line = {'minimum_cover': {'when_conditions': TREE}}
    assert cleared(line, {'minimum_cover': {'when_person_ids': ['p1']}}) == {
        'minimum_cover': {'when_conditions': TREE, 'when_person_ids': []}}  # left out, the line would inherit them
    named = {'minimum_cover': {'when_person_ids': ['p1']}}
    assert cleared(named, {}) == named  # a date-only renewal keeps its named people


def test_a_role_in_a_trigger_reads_as_its_label(client_modules):
    said = run(client_modules, {}, "m.namer({catalogues:{}}).label('roles','credentialer')")
    assert said == s.ROLE_LABELS['credentialer']
