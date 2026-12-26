"""Every condition that a rule line's editor offers works in the rota check and in both schedulers.

The list is the editor's own: the compiled page builds it, so a field or operator added there is tried here by itself.
"""
import copy
import json

import pytest

from packages.contracts.schemas import PolicyDefinition, SCOPE_FIELDS, SESSION_SCOPE_FIELDS
from packages.domain.conditions import TAG_FIELDS, with_tags
from packages.domain.rule_lines import tier
from packages.domain.solver_resume import pack
from packages.domain.solver_rules import compatibility_issues, definition_issues
from packages.domain.validation import evaluate
from .engine_runs import COMPLETE, LEFT_OPEN, cp_sat_generate, finished_run, greedy_generate
from .test_autoscheduler_audit_precedence import proposal
from .test_client_read_recovery import run
from .test_rule_catalogue_guard import catalogue, line

DAY = '2026-10-05'
EXACT = {'kind': 'absolute', 'value': DAY}
OTHER = '72000000-0000-4000-8000-000000000001'
TAG = '70000000-0000-4000-8000-000000000001'
OFFERED = r"""
const {ruleConditionFields}=await mod('forms.js'),{conditionBuilder,isTyped,SESSION_FIELDS}=await mod('conditions.js'),{writeFileSync}=await import('node:fs');
const given=GIVEN,one=f=>({id:given.own[f]||'none',name:'Synthetic '+f,active:true});
ctx.catalogues={...Object.fromEntries(Object.entries(given.kinds).map(([f,kind])=>[kind,[one(f)]])),
  tags:[{id:given.tag,name:'Synthetic crew',active:true,colour:'violet',labels:given.labels}],tag_members:[]};
const offered=[],fields=ruleConditionFields(ctx);
for(const f of fields){
  const typed=isTyped(f.key),tags=f.choices.map(c=>c.value).filter(v=>v===given.tag),values=typed?[]:[given.own[f.key]||given.tag];
  const b=conditionBuilder(fields,{match:'all',conditions:[{field:f.key,op:typed?'is':'any',values,...(typed?{value:given.day}:{})}]},
    {allOf:true,startEmpty:true,context:'rule',count:()=>true});
  const ops=b.root.querySelectorAll('select').find(s=>s.getAttribute('name')==='Operator').querySelectorAll('option').map(x=>x.value);
  const two=typed?null:conditionBuilder(fields,{match:'all',conditions:[{field:f.key,op:'any',values:['x','y']}]},
    {allOf:true,startEmpty:true,context:'rule',count:keys=>keys.every(k=>SESSION_FIELDS.includes(k))});
  offered.push({field:f.key,typed,ops,tag:!!tags.length,each:!!two?.root.querySelector('.cond-count')});
}
writeFileSync(given.out,JSON.stringify(offered));
"""


@pytest.fixture(scope='module')
def offered(client_modules, tmp_path_factory):
    out = tmp_path_factory.mktemp('offered') / 'conditions.json'
    from packages.contracts.schemas import CONDITION_FIELD_DEFINITIONS
    given = {'out': str(out), 'tag': TAG, 'labels': sorted(set(TAG_FIELDS.values())), 'day': DAY,
             'kinds': {f['key']: f['kind'] for f in CONDITION_FIELD_DEFINITIONS if f['key'] in SCOPE_FIELDS and f['kind']}, 'own': {}}
    run(client_modules, OFFERED.replace('GIVEN', json.dumps(given)))
    return {row['field']: row for row in json.loads(out.read_text())}


def two_sessions(h):
    """Two empty sessions on one day, and one person who has a value of every kind that a condition can name."""
    person = h.seed['people'][0]
    w = h.workspace()
    for start, end in (('08', '12'), ('14', '18')):
        w = h.shift(w, start=f'{DAY}T{start}:00:00+02:00', end=f'{DAY}T{end}:00:00+02:00', people=[])['workspace']
    data = {k: v for k, v in h.snapshot(w).items() if k != '_person_rows'}  # an index of the rows that change below
    session, dated = data['shifts'][0], {'starts_on': '2020-01-01', 'ends_on': '2027-01-01', 'active': True}
    own = {field: [f'71000000-0000-4000-8000-{n:012d}'] for n, field in enumerate(
        ('capability_ids', 'programme_ids', 'rotation_type_ids', 'cohort_ids', 'date_set_ids'))}
    own |= {'person_ids': [person], 'usual_assignee_ids': [person], 'tags': ['audit_group'],
            'category_ids': [next(r['category_id'] for r in data['memberships'] if r['person_id'] == person)],
            'eligible_service_ids': [next(r['service_id'] for r in data['eligibilities'] if r['person_id'] == person)],
            'service_ids': session['service_ids'], 'location_ids': [session['location_id']],
            'assignment_type_ids': [session['assignment_type_id']]}
    skill, programme, rotation, cohort, days = (own[f][0] for f in (
        'capability_ids', 'programme_ids', 'rotation_type_ids', 'cohort_ids', 'date_set_ids'))
    department = data['workspace']['department_id']
    data.update(people={person: {**data['people'][person], 'tags': ['audit_group']}},
                capabilities={**data['capabilities'], skill: {'id': skill, 'name': 'Synthetic skill', **dated}},
                programmes={programme: {'id': programme, 'name': 'Synthetic programme', **dated}},
                rotation_types={rotation: {'id': rotation, 'name': 'Synthetic rotation', **dated}},
                cohorts={cohort: {'id': cohort, 'name': 'Synthetic cohort', 'programme_id': programme, **dated}},
                date_sets={days: {'id': days, 'name': 'Synthetic days', 'active': True, 'entries': [
                    {'id': 'one', 'name': 'One', 'repeat': 'once', 'first_day': DAY, 'last_day': DAY, 'overrides': []}]}},
                grants=[*data['grants'], {'id': 'g', 'person_id': person, 'department_id': department, 'capability_id': skill,
                                          'service_id': None, 'revoked': False, **dated}],
                programme_memberships=[{'id': 'm', 'person_id': person, 'programme_id': programme, **dated}],
                rotations=[{'id': 'r', 'person_id': person, 'rotation_type_id': rotation, 'cohort_id': cohort, **dated}],
                generation_options={'mode': 'fill_gaps', 'shortlist_width': 0})
    for shift in data['shifts']:
        shift['series_snapshot'] = {'definition': {'default_person_ids': [person]}}
    data['tags'] = {TAG: {'name': 'Synthetic crew', 'members': {TAG_FIELDS[f]: own[f] for f in TAG_FIELDS}}}
    return data, person, own


def conditions_of(row, own):
    """Each choice of one field: every operator, with a record's own value and with a tag in its place."""
    for op in row['ops']:
        if op in ('empty', 'not_empty'):
            yield {'field': row['field'], 'op': op, 'values': []}
        elif row['typed']:
            yield {'field': row['field'], 'op': op, 'values': [], 'value': [EXACT, EXACT] if op == 'between' else EXACT}
        else:
            for values in (own[row['field']], *([[TAG]] if row['tag'] else [])):
                yield {'field': row['field'], 'op': op, 'values': values}
                if row['each'] and op != 'none':  # two values, counted for each
                    yield {'field': row['field'], 'op': op, 'values': [*values, OTHER], 'count': 'each'}


def weekly_limits(data, *limits):
    """The snapshot with one rule, "duties per week": a line for each (at most, side, condition), tags read as the server does."""
    policy = catalogue('duties_per_week', *(line(numbers={'max': {'value': most}}, **{side: {'match': 'all', 'conditions': [condition]}})
                                            for most, side, condition in limits))
    policy['department_id'] = data['workspace']['department_id']
    policy['definition'] = PolicyDefinition.model_validate(policy['definition']).model_dump(mode='json')
    return with_tags({**copy.deepcopy(data), 'policies': [policy]}), policy


def test_the_editor_offers_the_fields_that_a_line_can_hold(offered):
    assert offered.keys() == SCOPE_FIELDS
    assert all(row['ops'] for row in offered.values())
    assert {f for f, row in offered.items() if row['tag']} == TAG_FIELDS.keys() | {'tags'}


@pytest.mark.parametrize('field', sorted(SCOPE_FIELDS))
def test_the_check_and_both_schedulers_take_every_condition_of_the_editor(h, offered, field):
    """At most 1 duty a week, for whom or where the condition says. The rota check with the person on both sessions says
    whether the line applies: each scheduler then leaves a session open, else it fills both."""
    data, person, own = two_sessions(h)
    applies = set()
    for condition in conditions_of(offered[field], own):
        side = 'where' if field in SESSION_SCOPE_FIELDS else 'who'
        case, policy = weekly_limits(data, (1, side, condition))
        assert definition_issues(policy['definition']) == [], condition  # what a proposal is checked for
        assert compatibility_issues(case) == [], condition

        def broken(rota):
            return [f['code'] for f in evaluate(rota)['findings'] if f.get('rule_id') == policy['id']]
        both = copy.deepcopy(case)
        for shift in both['shifts']:
            shift['participants'] = [{'id': 'on-' + shift['id'], 'shift_id': shift['id'], 'person_id': person, 'start': shift['start'],
                                      'end': shift['end'], 'participation': 'staff', 'fixed': False, 'overtime': False, 'team_lead': False, 'revision': 1}]
        limited = bool(broken(both))
        applies.add(limited)
        # With a session that must stay open the full scheduler proposes nothing; the basic one fills the other.
        for generate, one in ((greedy_generate, 1), (cp_sat_generate, 0)):
            result = finished_run(generate, case, one if limited else 2, LEFT_OPEN if limited else COMPLETE, str(condition))
            assert not broken(proposal(case, result)), condition
    assert applies == {True, False}, field  # the field's own value and its opposite: the condition is really read


@pytest.mark.parametrize('generate', [greedy_generate, cp_sat_generate], ids=['greedy', 'cp_sat'])
def test_a_persons_own_line_goes_before_the_line_of_a_tag_under_person(h, generate):
    data, person, _ = two_sessions(h)
    group = (1, 'who', {'field': 'person_ids', 'op': 'any', 'values': [TAG]})
    own = (2, 'who', {'field': 'person_ids', 'op': 'any', 'values': [person]})
    finished_run(generate, weekly_limits(data, group)[0], 1 if generate is greedy_generate else 0, LEFT_OPEN)
    finished_run(generate, weekly_limits(data, group, own)[0], 2)


def test_only_the_server_marks_a_line_as_a_group_s(h):
    """A line that names people by a tag is ranked as a group's by the server's own mark. No stored line can say so of itself."""
    data, person, _ = two_sessions(h)
    who = {'field': 'person_ids', 'op': 'any', 'values': [TAG]}
    case, _ = weekly_limits(data, (1, 'who', who))
    [marked] = case['policies'][0]['definition']['rule']['lines']
    assert tier(marked) == 2 and marked['_who_group'] is True and 'who_group' not in marked
    assert compatibility_issues(case) == []
    assert pack(marked)['mapping']['_who_group'] is True  # a search that goes on later reads the same rank
    for values in ([TAG], [person]):
        for foreign in (True, 'imported-foreign', None):
            case, _ = weekly_limits(data, (1, 'who', {**who, 'values': values}))
            [stored] = case['policies'][0]['definition']['rule']['lines']
            stored['who_group'] = foreign
            assert [(i['code'], i['field'].rsplit('.', 1)[-1]) for i in compatibility_issues(case)] == [('INVALID_RULE_DEFINITION', 'who_group')]
            if values == [person]:
                assert tier(stored) == 3  # and it is not read as a group's
