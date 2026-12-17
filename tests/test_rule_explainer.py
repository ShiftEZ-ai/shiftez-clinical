"""Rules explained reads the same effective line precedence as the checker."""

import copy
from datetime import date
import logging
from uuid import uuid4

import pytest
from pydantic import ValidationError

import packages.domain.rule_explainer as rule_explainer
from packages.domain.rule_explainer import (_condition_text, _number_text, _person_noun, _rank_group,
                                             _period_words, _short_number, _when_text, explain_rules)
from packages.contracts.rule_catalogue import (QUESTION_GROUPS, QUESTION_GROUP_ORDER, RULE_CATALOGUE_V2,
                                                line_comparison, question_group_entry, question_group_for_effective_kind)
from .test_rule_catalogue_api import approve, line, person, propose


def _synthetic_error(error_type):
    if error_type is ValidationError:
        return ValidationError.from_exception_data(
            'SyntheticExplanation',
            [{'type': 'value_error', 'loc': (), 'input': None, 'ctx': {'error': 'synthetic explainer failure'}}],
        )
    return error_type('synthetic explainer failure')


def _catalogue(h):
    rank, alex, clinic = h.seed['category'], h.seed['people'][0], h.seed['services'][0]
    where = {'conditions': [{'field': 'service_ids', 'values': [clinic]}]}
    everyone = line(numbers={'max': {'value': 5}})
    ranked = line(who={'conditions': [{'field': 'category_ids', 'values': [rank]}]}, where=where,
                  numbers={'max': {'value': 4}})
    personal = line(who=person(alex), where=where, numbers={'max': {'value': 3}})
    result = propose(h, 'duties_per_week', [
        everyone, ranked, personal,
    ], acknowledged=[everyone['id'], ranked['id']])
    return approve(h, result['record']), rank, alex, clinic


def test_explainer_resolves_rank_person_clinic_and_specificity(h):
    policy, rank, alex, clinic = _catalogue(h)
    workspace = h.shift(h.workspace('Explainer'), people=[alex], service=0)['workspace']
    data = h.snapshot(workspace)

    person_result = explain_rules(data, who=f'person:{alex}')
    rule = next(row for row in person_result['rules'] if row['rule_id'] == policy['id'])
    assert person_result['workspace_id'] == workspace['id']
    assert person_result['who'] == f'person:{alex}'
    assert any('at most 3 duties' in sentence['text'] for sentence in rule['sentences'])
    assert not any('at most 4 duties' in sentence['text'] for sentence in rule['sentences'])
    assert any(sentence['where'] == data['services'][clinic]['name'] for sentence in rule['sentences'])

    rank_result = explain_rules(data, who=f'rank:{rank}')
    rank_rule = next(row for row in rank_result['rules'] if row['rule_id'] == policy['id'])
    assert rank_result['who'] == f'rank:{rank}'
    assert any('at most 4 duties' in sentence['text'] for sentence in rank_rule['sentences'])
    assert all(sentence['source_line_ids'] for sentence in rank_rule['sentences'])
    assert rank_rule['question_group'] == QUESTION_GROUPS['workload_group']
    assert QUESTION_GROUPS['workload_group'] in {sentence['question_group'] for sentence in rank_rule['sentences']}


def test_explainer_when_text_separates_rule_dates_from_rota_dates():
    workspace = {'starts_on': '2026-11-11', 'ends_on': '2026-11-13'}
    copy = {'starts_on': '2026-11-10', 'ends_on': '2026-11-15', 'definition': {'scope': {
        'weekdays': [2], 'start_time': '23:30', 'end_time': '01:30'}}}

    assert _when_text(copy, workspace, 'Etc/GMT-2', rota=False) == \
        '10 November 2026–14 November 2026, Wednesday, 23:30–01:30'
    assert _when_text(copy, workspace, 'Etc/GMT-2', rota=True) == \
        '11 November 2026–12 November 2026, Wednesday, 23:30–01:30'
    assert _when_text({**copy, 'starts_on': None, 'ends_on': None}, workspace, 'Etc/GMT-2', rota=False) == \
        'Wednesday, 23:30–01:30'


@pytest.mark.parametrize('rule, expected', [
    ({'kind': 'max_duties', 'window': 'week'}, 'a week'),
    ({'kind': 'max_hours', 'window': 'rolling', 'window_days': 3}, 'in any 3 days'),
    ({'kind': 'block_quota', 'window_alignment': 'fixed', 'window_days': 7}, 'per 7-day block'),
    ({'kind': 'block_quota', 'window_alignment': 'rolling', 'window_days': 7}, 'in any 7 days'),
])
def test_legacy_period_words_keep_the_configured_count_window(rule, expected):
    assert _period_words(rule, {}) == expected


def test_v2_catalogue_owns_the_six_rules_explained_question_groups():
    expected = set(QUESTION_GROUPS.values())
    assert {entry['question_group'] for entry in RULE_CATALOGUE_V2} <= expected
    assert QUESTION_GROUP_ORDER == tuple(QUESTION_GROUPS.values())
    assert {entry['question_group'] for entry in RULE_CATALOGUE_V2} == {
        QUESTION_GROUPS[key] for key in ('staffing', 'supervision', 'workload_person', 'preferences')
    }
    workload = next(entry for entry in RULE_CATALOGUE_V2 if entry['id'] == 'workload_limit')
    assert workload['question_group_aliases']['keep_off'] == QUESTION_GROUPS['who_where']
    assert workload['question_group_by_slot']['restriction'] == QUESTION_GROUPS['who_where']
    assert workload['question_group_by_slot_level']['block_quota']['advisory'] == QUESTION_GROUPS['preferences']
    assert workload['question_group_by_scope']['group'] == QUESTION_GROUPS['workload_group']
    assert question_group_entry('protected_time')['question_group_aliases']['protected_time'] == QUESTION_GROUPS['who_where']
    assert question_group_entry('overtime_offers')['question_group_aliases']['overtime_offers'] == QUESTION_GROUPS['preferences']
    assert question_group_for_effective_kind('minimum_cover') == QUESTION_GROUPS['staffing']
    assert question_group_for_effective_kind('block_quota', severity='advisory', scope='person') == QUESTION_GROUPS['preferences']
    assert question_group_for_effective_kind('block_quota', severity='mandatory', scope='group') == QUESTION_GROUPS['workload_group']


def test_rules_explained_endpoint_matches_contract_and_permissions(h):
    policy, rank, alex, _ = _catalogue(h)
    workspace = h.shift(h.workspace('Explainer endpoint'), people=[alex])['workspace']
    result = h.get('coordinator', f'/api/workspaces/{workspace["id"]}/rules-explained?who=rank:{rank}')
    assert result['workspace_id'] == workspace['id']
    assert result['who'] == f'rank:{rank}'
    assert any(row['rule_id'] == policy['id'] for row in result['rules'])
    assert h.get('staff', f'/api/workspaces/{workspace["id"]}/rules-explained', status=403)['error']['code'] == 'FORBIDDEN'


def remove_tag_from_synthetic_history(h, tag):
    from apps.api import models as m
    from apps.api.db import transaction

    # Imported historical rules can still refer to a tag whose row is absent.
    with transaction(h.app.state.engine, write=True) as db:
        db.delete(db.get(m.Tag, tag['id']))
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1


def test_rota_duty_cap_sentence_names_live_and_removed_tags(h):
    live_tag = h.configure('tags', {'name': 'Night', 'labels': ['people']})['record']
    removed_tag = h.configure('tags', {'name': 'Late', 'labels': ['people']})['record']
    policy = h.policy({'kind': 'max_duties', 'maximum': 5, 'window': 'week'}, {'conditions': {
        'match': 'any', 'conditions': [{'field': 'tags', 'values': [removed_tag['id'], live_tag['id']]}],
    }})
    h.command('admin', 'catalogue.undo_create', {'catalogue': 'tags', 'reason': 'Remove a synthetic tag'},
              removed_tag['id'], removed_tag['revision'], status=409)
    remove_tag_from_synthetic_history(h, removed_tag)
    workspace = h.workspace('Tag names in the duty cap')

    result = h.get('coordinator', f'/api/workspaces/{workspace["id"]}/rules-explained')
    rule = next(row for row in result['rules'] if row['rule_id'] == policy['id'])
    [sentence] = rule['sentences']

    assert sentence['who'] == 'a removed tag and Night'
    assert 'tags are a removed tag and Night' in sentence['text']
    assert removed_tag['name'] not in sentence['text']
    assert removed_tag['id'] not in sentence['text']
    assert live_tag['id'] not in sentence['text']


@pytest.mark.parametrize('collection, selector, sentence_field', [
    ('programmes', {'field': 'programme_ids', 'op': 'all'}, 'who'),
    ('services', {'field': 'service_ids', 'op': 'any', 'count': 'each'}, 'where'),
])
def test_rota_selector_sentences_keep_authored_tag_values(h, collection, selector, sentence_field):
    from apps.api import models as m
    from apps.api.db import transaction
    from .test_tags import members

    live = h.configure('tags', {'name': 'Live group', 'labels': [collection]})['record']
    empty = h.configure('tags', {'name': 'Empty group', 'labels': [collection]})['record']
    removed = h.configure('tags', {'name': 'Former group', 'labels': [collection]})['record']
    member = (h.seed['services'][0] if collection == 'services' else
              h.configure('programmes', {'name': 'Synthetic programme', 'starts_on': '2026-01-01'})['record']['id'])
    members(h, live, add=[(collection, member)])
    scope = {'conditions': {'conditions': [{**selector, 'values': [live['id'], empty['id'], removed['id']]}]}}
    policy = h.policy({'kind': 'minimum_cover', 'minimum': 2}, scope)
    with transaction(h.app.state.engine, write=True) as db:
        db.delete(db.get(m.Tag, removed['id']))
        row = db.get(m.Policy, policy['id'])
        missing = str(uuid4())
        row.definition = {**row.definition, 'scope': {'conditions': {'conditions': [
            {**selector, 'values': [live['id'], empty['id'], removed['id'], missing]},
        ]}}}
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    workspace = h.workspace('Authored clinic groups')
    result = h.get('coordinator', f'/api/workspaces/{workspace["id"]}/rules-explained')
    [sentence] = next(row['sentences'] for row in result['rules'] if row['rule_id'] == policy['id'])
    assert sentence[sentence_field] == 'Live group, Empty group, and an unavailable selection'
    for hidden in (removed['name'], live['id'], empty['id'], removed['id'], missing, member):
        assert hidden not in sentence['text']


def test_rota_tag_names_and_people_are_scoped_to_the_department(h):
    from apps.api import models as m
    from apps.api.db import transaction

    own = h.configure('tags', {'name': 'Night', 'labels': ['people']})['record']
    policy = h.policy({'kind': 'max_duties', 'maximum': 5, 'window': 'week'}, {'conditions': {
        'match': 'any', 'conditions': [{'field': 'tags', 'values': ['NIGHT', 'legacy', 'sibling only']}],
    }})
    with transaction(h.app.state.engine, write=True) as db:
        org = h.seed['organisation_id']
        sibling = m.Department(organisation_id=org, name='Synthetic sibling department')
        db.add(sibling)
        db.flush()
        other = m.Tag(department_id=sibling.id, name='NIGHT', labels=['people'])
        shared_tag = m.Tag(department_id=sibling.id, name='Sibling shared group', labels=['people'])
        other_person = m.Person(organisation_id=org, display_name='Synthetic sibling person', tags=['Sibling Only'])
        rank = m.Category(department_id=sibling.id, name='Synthetic sibling rank', starts_on=date(2020, 1, 1))
        db.add_all([other, shared_tag, other_person, rank])
        db.flush()
        local = db.get(m.Person, h.seed['people'][0])
        db.add_all([m.Membership(department_id=sibling.id, person_id=person_id, category_id=rank.id,
                                 starts_on=date(2020, 1, 1)) for person_id in (other_person.id, local.id)])
        db.add(m.TagMember(department_id=sibling.id, tag_id=shared_tag.id, kind='people', member_id=local.id))
        local.tags = ['legacy', 'Legacy']
        row = db.get(m.Policy, policy['id'])
        row.definition = {**row.definition, 'scope': {'conditions': {'match': 'any', 'conditions': [
            {'field': 'tags', 'values': ['NIGHT', 'legacy', 'sibling only', 'sibling shared group', other.id, own['id']]},
            {'field': 'person_ids', 'op': 'none', 'values': [other_person.id]},
        ]}}}
        other_ids = (other.id, other_person.id)
        db.get(m.Organisation, org).input_revision += 1
    workspace = h.workspace('Department tag labels')
    result = h.get('coordinator', f'/api/workspaces/{workspace["id"]}/rules-explained')
    [sentence] = next(row['sentences'] for row in result['rules'] if row['rule_id'] == policy['id'])
    assert sentence['who'] == 'Night, Legacy, and a removed tag'
    for hidden in ('NIGHT', 'Sibling Only', 'Sibling shared group', 'Synthetic sibling person', *other_ids):
        assert hidden not in sentence['text']


@pytest.mark.parametrize('collection, side, field', [
    ('services', 'where', 'service_ids'),
    ('programmes', 'who', 'programme_ids'),
])
def test_rota_catalogue_sentence_keeps_its_tag_when_members_leave(h, collection, side, field):
    from packages.domain.conditions import active_rules, evaluate
    from .test_tags import members

    member = (h.seed['services'][0] if collection == 'services' else
              h.configure('programmes', {'name': 'Synthetic programme', 'starts_on': '2026-01-01'})['record']['id'])
    tag = h.configure('tags', {'name': 'Selected group', 'labels': [collection]})['record']
    tag = members(h, tag, add=[(collection, member)])['record']
    operand = ({'values': [tag['id']], 'count': 'each'} if side == 'where' else
               {'op': 'all', 'value': {'kind': 'absolute', 'value': [tag['id']]}})
    authored = line(**{side: {'conditions': [{'field': field, **operand}]}}, numbers={'max': {'value': 5}})
    policy = approve(h, propose(h, 'duties_per_week', [authored])['record'])
    for populated, name in ((True, 'Populated group'), (False, 'Empty group')):
        if not populated:
            members(h, tag, remove=[(collection, member)])
        workspace = h.workspace(name)
        result = h.get('coordinator', f'/api/workspaces/{workspace["id"]}/rules-explained')
        [sentence] = next(row['sentences'] for row in result['rules'] if row['rule_id'] == policy['id'])
        assert sentence[side] == 'Selected group'
        assert sentence['source_line_ids'] == [authored['id']]
        [copy] = [row for row in active_rules(h.snapshot(workspace)) if row['id'] == policy['id']]
        assert evaluate(copy['definition']['scope']['conditions'], lambda _: {member}) is populated


def test_explainer_renders_authored_rotation_and_restriction_conditions(h):
    rank, _, clinic = h.seed['category'], h.seed['people'][0], h.seed['services'][0]
    duty = h.seed['type']
    rotation = h.configure('rotation_types', {'name': 'Urgent care fixture rotation', 'starts_on': '2026-01-01'})['record']
    policy = propose(h, 'keep_off', [line(
        who={'match': 'all', 'conditions': [
            {'field': 'category_ids', 'values': [rank]},
            {'field': 'rotation_type_ids', 'values': [rotation['id']]},
        ]},
        where={'match': 'any', 'conditions': [
            {'field': 'service_ids', 'op': 'none', 'values': [clinic]},
            {'field': 'assignment_type_ids', 'op': 'none', 'values': [duty]},
        ]},
        numbers={'apply': {}},
    )])
    approve(h, policy['record'])
    workspace = h.shift(h.workspace('Explainer authored conditions'), people=[h.seed['people'][0]])['workspace']
    data = h.snapshot(workspace)
    result = explain_rules(data)
    sentence = next(sentence for rule in result['rules'] for sentence in rule['sentences']
                    if sentence['source_line_ids'] == [policy['record']['definition']['rule']['lines'][0]['id']])
    assert f"may work only {data['services'][clinic]['name']} on {data['types'][duty]['name']}" in sentence['text']
    assert 'otherwise must have no duties' in sentence['text']
    assert 'Urgent care fixture rotation' in sentence['who']
    assert 'all clinics and duties' not in sentence['text'].lower()


def test_explainer_direct_restriction_keeps_rank_and_clinic(h):
    rank, _, clinic = h.seed['category'], h.seed['people'][0], h.seed['services'][0]
    policy = propose(h, 'keep_off', [line(
        who={'conditions': [{'field': 'category_ids', 'values': [rank]}]},
        where={'conditions': [{'field': 'service_ids', 'values': [clinic]}]},
        numbers={'apply': {}},
    )])
    approve(h, policy['record'])
    workspace = h.shift(h.workspace('Explainer direct restriction'), people=[h.seed['people'][0]], seed_restricted=True)['workspace']
    data = h.snapshot(workspace)
    result = explain_rules(data, who=f'rank:{rank}')
    sentence = next(sentence for rule in result['rules'] for sentence in rule['sentences']
                    if sentence['source_line_ids'] == [policy['record']['definition']['rule']['lines'][0]['id']])
    assert f"never work {data['services'][clinic]['name']}" in sentence['text']
    assert 'must have no duties' not in sentence['text']
    assert sentence['who'] == data['categories'][rank]['name']


def test_explainer_plain_rank_group_and_cover_nouns():
    assert _rank_group(['Resident R1', 'Resident R2', 'Resident R3']) == 'Residents (R1–R3)'
    assert _person_noun('Resident R2', singular=True) == 'resident R2'
    assert _person_noun('Residents (R1–R3)', singular=False) == 'residents from R1–R3'


def test_explainer_renders_usual_assignee_condition_without_placeholder(h):
    data = h.snapshot(h.workspace('Explainer usual assignee'))
    person_id = h.seed['people'][0]
    rendered = _condition_text(data, {'match': 'all', 'conditions': [
        {'field': 'usual_assignee_ids', 'op': 'any', 'values': [person_id]},
    ]})
    assert rendered.startswith('usual assignees are ')
    assert 'conditions apply' not in rendered


def test_complete_condition_text_preserves_group_operators_and_redacts_unavailable_people():
    labels = {'_review_rule_labels': True, 'people': {}, 'tags': {'A': {'name': 'First'}, 'B': {'name': 'Second'}}}
    tags = {'field': 'tags', 'op': 'all', 'values': ['A', 'B']}
    other = {'field': 'person_ids', 'op': 'any', 'values': ['outside-scope']}
    tree = {'match': 'all', 'conditions': [
        {'match': 'any', 'conditions': [tags, other]},
        {'field': 'tags', 'op': 'none', 'values': ['B']},
    ]}
    text = _condition_text(labels, tree, complete=True)
    assert '(tags include all of First, Second or people include any of Unavailable person)' in text
    assert 'and tags include none of Second' in text
    assert 'outside-scope' not in text


def test_explainer_names_tag_references_in_scope_lines():
    tag_id = 'tag-reference'
    labels = {'tags': {tag_id: {'name': 'Night'}}, 'people': {'person': {'tags': ['Teaching']}}}
    scope = {'conditions': {'match': 'all', 'conditions': [
        {'field': 'person_ids', 'values': [tag_id]},
        {'field': 'service_ids', 'values': [tag_id]},
        {'field': 'tags', 'values': ['teaching']},
    ]}}

    assert rule_explainer._who_text(labels, scope, set()) == 'Teaching and Night'
    assert rule_explainer._where_text(labels, scope) == 'Night'
    assert _condition_text(labels, scope['conditions'], complete=True) == (
        '(people include any of Night and clinics include any of Night and tags include any of Teaching)'
    )


def test_explainer_collapses_equal_mandatory_minimum_and_advisory_target(h):
    rank, person_id, clinic = h.seed['category'], h.seed['people'][0], h.seed['services'][0]
    policy = propose(h, 'kind_per_session', [line(
        who={'conditions': [{'field': 'category_ids', 'values': [rank]}]},
        where={'conditions': [{'field': 'service_ids', 'values': [clinic]}]},
        numbers={'min': {'value': 2, 'level': 'mandatory'},
                 'target': {'value': 2, 'level': 'medium'}},
    )])
    approve(h, policy['record'])
    workspace = h.shift(h.workspace('Explainer equal target'), people=[person_id], service=0)['workspace']
    result = explain_rules(h.snapshot(workspace), who=f'rank:{rank}')
    rule = next(row for row in result['rules'] if row['rule_id'] == policy['record']['id'])
    source_id = policy['record']['definition']['rule']['lines'][0]['id']
    sentences = [sentence for sentence in rule['sentences'] if sentence['source_line_ids'] == [source_id]]
    assert len(sentences) == 1
    assert sentences[0]['level'] == 'mandatory'
    assert sentences[0]['weight'] is None
    assert '(preference, medium)' not in sentences[0]['text']


def test_explainer_words_equal_mandatory_bounds_as_exact(h):
    person_id = h.seed['people'][0]
    policy = propose(h, 'duties_per_month', [line(
        who=person(person_id),
        numbers={'min': {'value': 16, 'level': 'mandatory'}, 'max': {'value': 16, 'level': 'mandatory'}},
    )])
    approve(h, policy['record'])
    workspace = h.shift(h.workspace('Explainer exact count'), people=[person_id])['workspace']
    rule = next(row for row in explain_rules(h.snapshot(workspace), who=f'person:{person_id}')['rules']
                if row['rule_id'] == policy['record']['id'])
    sentence = rule['sentences'][0]
    assert 'exactly 16 duties' in sentence['text']
    assert sentence['cell'].startswith('exactly 16 duties')
    assert sentence['short'] == '= 16'
    assert 'at most 16' not in sentence['text'] and 'at least 16' not in sentence['text']


def test_explainer_keeps_legacy_per_person_number_in_draft(h):
    person_id = h.seed['people'][0]
    policy = h.command('coordinator', 'policy.create', {
        'name': 'Legacy weekly duty cap', 'owner': 'Test policy owner',
        'source': 'Constructed fixture', 'starts_on': '2020-01-01',
        'definition': {'rule': {'kind': 'max_duties', 'maximum': 5, 'window': 'week'},
                       'scope': {}, 'severity': 'mandatory',
                       'per_person': [{'person_id': person_id, 'amount': 2}]},
    })['record']
    policy = approve(h, policy)
    workspace = h.workspace('Legacy explainer draft')
    rule = next(row for row in explain_rules(h.snapshot(workspace), who=f'person:{person_id}')['rules']
                if row['rule_id'] == policy['id'])
    sentence = rule['sentences'][0]
    assert 'at most 2 duties' in sentence['text']
    assert 'at most 2 duties' in sentence['cell']


def test_line_comparison_and_short_words_cover_all_number_forms():
    forms = [
        ({'min': {'value': 2, 'level': 'mandatory'}}, 'minimum', '≥ 2'),
        ({'min': {'value': 16, 'level': 'mandatory'}, 'max': {'value': 16, 'level': 'mandatory'}}, 'exact', '= 16'),
        ({'max': {'value': 5, 'level': 'mandatory'}}, 'maximum', '≤ 5'),
        ({'min': {'value': 2, 'level': 'mandatory'}, 'max': {'value': 5, 'level': 'mandatory'}}, 'range', '2–5'),
        ({'target': {'value': 4, 'level': 'medium'}}, 'target', 'aim 4'),
    ]
    assert [(line_comparison(numbers), _short_number(numbers)) for numbers, _, _ in forms] == [
        (comparison, short) for _, comparison, short in forms
    ]
    assert _number_text({'kind': 'max_duties', 'maximum': 5}, line_numbers=forms[3][0]) == 'between 2 and 5 duties'


def test_line_comparison_ignores_explicit_null_number_slots():
    target = {'min': {'value': None, 'level': 'mandatory'},
              'target': {'value': 2, 'level': 'medium'}}
    maximum = {'min': {'value': None, 'level': 'mandatory'},
               'max': {'value': 3, 'level': 'mandatory'}}
    empty = {'min': {'value': None, 'level': 'mandatory'},
             'max': {'value': None, 'level': 'mandatory'},
             'target': {'value': None, 'level': 'medium'}}
    assert line_comparison(target) == 'target' and _short_number(target) == 'aim 2'
    assert line_comparison(maximum) == 'maximum' and _short_number(maximum) == '≤ 3'
    assert line_comparison(empty) is None and _short_number(empty) is None


def test_explainer_renders_target_when_minimum_is_explicitly_null(h):
    rank, person_id, clinic = h.seed['category'], h.seed['people'][0], h.seed['services'][0]
    source = line(
        who={'conditions': [{'field': 'category_ids', 'values': [rank]}]},
        where={'conditions': [{'field': 'service_ids', 'values': [clinic]}]},
        numbers={'min': {'value': None, 'level': 'mandatory'},
                 'target': {'value': 2, 'level': 'medium'}},
        settings={'minimum_cover': {'aggregation': 'assignment', 'when_person_ids': []}},
    )
    policy = approve(h, propose(h, 'kind_per_session', [source])['record'])
    workspace = h.shift(h.workspace('Explainer explicit null minimum'), people=[person_id], service=0)['workspace']

    result = explain_rules(h.snapshot(workspace), who=f'rank:{rank}')
    rule = next((row for row in result['rules'] if row['rule_id'] == policy['id']), None)
    assert rule and rule['sentences']
    assert len(rule['sentences']) == 1
    sentence = rule['sentences'][0]
    assert sentence['short'] == 'aim 2'
    assert sentence['source_line_ids'] == [source['id']]
    assert '2' in sentence['text']


def test_explainer_renders_transition_conditions():
    data = {'types': {
        'from': {'name': 'Evening shift'},
        'to': {'name': 'Day shift'},
    }}
    text = _number_text({'kind': 'forbidden_transition', 'from_type_ids': ['from'],
                         'to_type_ids': ['to'], 'overtime_only': False}, data)
    assert text == 'must not schedule Day shift after Evening shift'


def test_explainer_orders_safety_then_must_then_prefer(h):
    rank, _, clinic = h.seed['category'], h.seed['people'][0], h.seed['services'][0]
    ordinary = propose(h, 'duties_per_week', [line(
        who={'conditions': [{'field': 'category_ids', 'values': [rank]}]},
        numbers={'max': {'value': 4}},
    )])
    safety = propose(h, 'keep_off', [line(
        who={'conditions': [{'field': 'category_ids', 'values': [rank]}]},
        where={'conditions': [{'field': 'service_ids', 'values': [clinic]}]},
        numbers={'apply': {}},
    )])
    approve(h, ordinary['record'])
    approve(h, safety['record'])
    workspace = h.shift(h.workspace('Explainer ordering'), people=[h.seed['people'][0]], seed_restricted=True)['workspace']
    rows = explain_rules(h.snapshot(workspace), who=f'rank:{rank}')['rules']
    assert rows and rows[0]['safety']
    levels = [('mandatory' if row['level'] == 'mandatory' else 'advisory') for row in rows]
    assert levels == sorted(levels, key=lambda value: 0 if value == 'mandatory' else 1)



def test_explainer_skips_malformed_line_and_logs_problem(h, monkeypatch, caplog):
    policy, _, alex, _ = _catalogue(h)
    workspace = h.shift(h.workspace('Explainer malformed line'), people=[alex])['workspace']
    data = h.snapshot(workspace)
    valid = next(row for row in data['policies'] if row['id'] == policy['id'])
    broken = copy.deepcopy(valid)
    broken['id'] = 'broken-explanation-policy'
    broken['definition']['rule']['lines'][0]['id'] = 'broken-explanation-line'
    broken['definition']['rule'].pop('id', None)
    broken['template_line'] = broken['definition']['rule']['lines'][0]
    data['policies'].append(broken)
    monkeypatch.setattr(rule_explainer, 'active_rules', lambda *_args, **_kwargs: [valid, broken])

    with caplog.at_level(logging.WARNING, logger='packages.domain.rule_explainer'):
        result = explain_rules(data)

    assert any(row['rule_id'] == policy['id'] for row in result['rules'])
    assert not any(row['rule_id'] == broken['id'] for row in result['rules'])
    assert 'Skipping malformed rule line in explanation' in caplog.text

    problem = next(record for record in caplog.records if getattr(record, 'policy_id', None) == broken['id'])
    assert problem.error_type == 'RuleExplanationInputError'


@pytest.mark.parametrize('failure_point, error_type, message', [
    ('_cell_text', RuntimeError, 'Rule line explanation failed'),
    ('_cell_text', ValueError, 'Rule line explanation failed'),
    ('safety_rule', RuntimeError, 'Rule safety classification failed'),
    ('safety_rule', ValueError, 'Rule safety classification failed'),
    ('safety_rule', rule_explainer.RuleExplanationInputError, 'Rule safety classification failed'),
    ('safety_rule', ValidationError, 'Rule safety classification failed'),
])
def test_explainer_keeps_failed_safety_explanations_visible(h, monkeypatch, caplog,
                                                            failure_point, error_type, message):
    policy = approve(h, propose(h, 'keep_off', [line(numbers={'apply': {}})])['record'])
    workspace = h.workspace('Explainer failure visible')
    data = h.snapshot(workspace)
    original = getattr(rule_explainer, failure_point)

    def fail(value, *args, **kwargs):
        target = ((value.get('rule') or {}).get('kind') == 'restriction'
                  if failure_point == 'safety_rule' else value.get('id') == policy['id'])
        if target:
            raise _synthetic_error(error_type)
        return original(value, *args, **kwargs)

    monkeypatch.setattr(rule_explainer, failure_point, fail)
    with caplog.at_level(logging.ERROR, logger='packages.domain.rule_explainer'):
        result = explain_rules(data)

    row = next(item for item in result['rules'] if item['rule_id'] == policy['id'])
    assert row['title'] == policy['name']
    assert row['level'] == 'mandatory' and row['safety'] is True
    assert row['unexplained'] is True and row['sentences'] == []
    failure = next(record for record in caplog.records if record.message == message)
    assert failure.policy_id == policy['id']
    assert failure.error_type == error_type.__name__ and failure.line_id

    day = h.get('coordinator', '/api/rules/catalogue')['day']
    department = h.get('coordinator', f'/api/rules-explained?at={day}')
    department_row = next(item for item in department['rules'] if item['rule_id'] == policy['id'])
    assert department_row['unexplained'] is True and department_row['safety'] is True


def test_malformed_safety_line_upgrades_an_existing_explained_row(h, monkeypatch):
    policy = approve(h, propose(h, 'keep_off', [line(numbers={'apply': {}})])['record'])
    workspace = h.workspace('Partially explained safety rule')
    data = h.snapshot(workspace)
    source = next(row for row in data['policies'] if row['id'] == policy['id'])
    source['definition']['rule'] = {'kind': 'catalogue', 'id': 'workload_limit', 'catalogue_version': 2, 'lines': [
        line(numbers={'max': {'value': 5, 'level': 'medium'}}, settings={'max_duties': {'window': 'week'}}),
        line(numbers={'apply': {'level': 'mandatory'}}, settings={'restriction': {}}),
    ]}
    original = rule_explainer._cell_text

    def fail_safety_line(copy, *args, **kwargs):
        if copy['id'] == policy['id'] and copy['definition']['rule']['kind'] == 'restriction':
            raise rule_explainer.RuleExplanationInputError('synthetic malformed safety line')
        return original(copy, *args, **kwargs)

    monkeypatch.setattr(rule_explainer, '_cell_text', fail_safety_line)
    result = explain_rules(data)
    row = next(item for item in result['rules'] if item['rule_id'] == policy['id'])
    assert row['sentences'] and all(not sentence['safety'] for sentence in row['sentences'])
    assert row['title'] == policy['name']
    assert row['safety'] is True and row['unexplained'] is True and row['level'] == 'mandatory'


@pytest.mark.parametrize('error_type', [rule_explainer.RuleExplanationInputError, ValidationError])
def test_explainer_skips_same_malformed_errors_for_non_safety_rules(h, monkeypatch, caplog, error_type):
    policy = approve(h, propose(h, 'duties_per_week', [line(numbers={'max': {'value': 4}})])['record'])
    data = h.snapshot(h.workspace('Non-safety malformed explanation'))
    original = rule_explainer._cell_text

    def fail(copy, *args, **kwargs):
        if copy['id'] == policy['id']:
            raise _synthetic_error(error_type)
        return original(copy, *args, **kwargs)

    monkeypatch.setattr(rule_explainer, '_cell_text', fail)
    with caplog.at_level(logging.WARNING, logger='packages.domain.rule_explainer'):
        result = explain_rules(data)

    assert not any(row['rule_id'] == policy['id'] for row in result['rules'])
    warning = next(record for record in caplog.records
                   if record.message == 'Skipping malformed rule line in explanation'
                   and record.policy_id == policy['id'])
    assert warning.error_type == error_type.__name__


def test_explainer_resolves_per_person_binding_value_for_overlapping_safety_lines(h):
    from datetime import date, timedelta
    from .test_rule_catalogue_conflicts import rank

    a, b = h.seed['people'][0], h.seed['people'][1]
    other_rank = h.configure('categories', {'name': 'Other rank', 'short_code': 'OR', 'starts_on': '2020-01-01'})['record']['id']
    c = h.command('admin', 'catalogue.create', {'catalogue': 'people', 'value': {'display_name': 'Dr Other Rank'},
                                                'reason': 'Non-overlapping fixture'})['record']['id']
    h.command('admin', 'membership.create', {'person_id': c, 'category_id': other_rank, 'starts_on': '2020-01-01'})
    day = h.get('coordinator', '/api/rules/catalogue')['day']
    end = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
    lines = [
        line(numbers={'min': {'value': 11}}),
        line(who=rank(h.seed['category']), numbers={'min': {'value': 8}}),
        line(who=person(a), numbers={'min': {'value': 12}}),
    ]
    policy = approve(h, propose(h, 'rest_between_duties', lines)['record'])
    workspace = h.shift(h.workspace('Overlapping rest bindings', day, end),
                        start=f'{day}T08:00:00+02:00', end=f'{day}T10:00:00+02:00', people=[a, b, c])['workspace']
    data = h.snapshot(workspace)
    before = copy.deepcopy(data)

    whole = explain_rules(data)
    assert data == before
    row = next(item for item in whole['rules'] if item['rule_id'] == policy['id'])
    bindings = row['person_bindings']

    assert bindings[a]['winning_line_id'] == lines[2]['id']
    assert bindings[a]['number'] == 'at least 12 hours of rest between duties'
    assert '12 hours' in bindings[a]['sentence']
    assert bindings[a]['line_ids'] == [item['id'] for item in lines]
    assert bindings[a]['line_refs'] == [1, 2, 3]
    assert 'strictest' in bindings[a]['reason'].lower()
    assert bindings[a]['reason'].lower().count('overlap') == 1
    assert '#' not in bindings[a]['sentence'] and '#' not in bindings[a]['reason']

    assert bindings[b]['winning_line_id'] == lines[0]['id']
    assert bindings[b]['number'] == 'at least 11 hours of rest between duties'
    assert '11 hours' in bindings[b]['sentence']
    assert bindings[b]['line_ids'] == [lines[0]['id'], lines[1]['id']]
    assert bindings[b]['line_refs'] == [1, 2]
    assert 'strictest' in bindings[b]['reason'].lower()
    assert bindings[b]['reason'].lower().count('overlap') == 1
    assert c not in bindings

    api_whole = h.get('coordinator', f'/api/workspaces/{workspace["id"]}/rules-explained')
    api_row = next(item for item in api_whole['rules'] if item['rule_id'] == policy['id'])
    assert api_row['person_bindings'][a] == bindings[a]
    assert api_row['person_bindings'][b] == bindings[b]
    assert c not in api_row['person_bindings']

    api_a = h.get('coordinator', f'/api/workspaces/{workspace["id"]}/rules-explained?who=person:{a}')
    row_a = next(item for item in api_a['rules'] if item['rule_id'] == policy['id'])
    assert set(row_a['person_bindings']) == {a}
    assert row_a['person_bindings'][a]['number'] == 'at least 12 hours of rest between duties'

    api_b = h.get('coordinator', f'/api/workspaces/{workspace["id"]}/rules-explained?who=person:{b}')
    row_b = next(item for item in api_b['rules'] if item['rule_id'] == policy['id'])
    assert set(row_b['person_bindings']) == {b}
    assert row_b['person_bindings'][b]['number'] == 'at least 11 hours of rest between duties'


def test_explainer_resolves_per_person_binding_for_non_rest_safety_and_equal_tier_overlaps(h):
    from datetime import date, timedelta
    from packages.domain.rule_lines import binding_strictness
    from .test_rule_catalogue_conflicts import rank, tag_people

    a, b = h.seed['people'][0], h.seed['people'][1]
    tag_id = tag_people(h, 'overlap_binding_tag', [a])
    day = h.get('coordinator', '/api/rules/catalogue')['day']
    end = (date.fromisoformat(day) + timedelta(days=1)).isoformat()

    # Non-rest per-supervisor safety cap (lower maximum is stricter):
    # Everyone 3, Rank 4, Person a 2 -> a binds at 2 trainees, b binds at 3 trainees.
    supervision_lines = [
        line(numbers={'max': {'value': 3, 'level': 'mandatory'}}),
        line(who=rank(h.seed['category']), numbers={'max': {'value': 4, 'level': 'mandatory'}}),
        line(who=person(a), numbers={'max': {'value': 2, 'level': 'mandatory'}}),
    ]
    supervision_policy = approve(h, propose(h, 'supervision', supervision_lines)['record'])

    # Distinct-pool maximum_participants lines count separate pools and must not collapse to one value.
    cap_lines = [
        line(numbers={'max': {'value': 4, 'level': 'mandatory'}}),
        line(who=rank(h.seed['category']), numbers={'max': {'value': 2, 'level': 'mandatory'}}),
        line(who=person(a), numbers={'max': {'value': 3, 'level': 'mandatory'}}),
    ]
    cap_policy = approve(h, propose(h, 'people_per_session', cap_lines)['record'])

    # Equal-tier non-safety overlap (rank + tag, lower maximum is stricter): Tag 3 beats Rank 5 for a only.
    workload_lines = [
        line(who=rank(h.seed['category']), numbers={'max': {'value': 5, 'level': 'mandatory'}}),
        line(who=person(tag_id), numbers={'max': {'value': 3, 'level': 'mandatory'}}),
    ]
    workload_policy = approve(h, propose(h, 'duties_per_week', workload_lines)['record'])

    # Minimum cover lines with different pools count separate requirements and must not collapse to one value.
    cover_lines = [
        line(numbers={'min': {'value': 4, 'level': 'mandatory'}}),
        line(who=rank(h.seed['category']), numbers={'min': {'value': 2, 'level': 'mandatory'}}),
    ]
    cover_policy = approve(h, propose(h, 'kind_per_session', cover_lines)['record'])

    workspace = h.shift(h.workspace('Non-rest overlapping bindings', day, end),
                        start=f'{day}T08:00:00+02:00', end=f'{day}T10:00:00+02:00', people=[a, b])['workspace']
    result = explain_rules(h.snapshot(workspace))
    by_id = {row['rule_id']: row for row in result['rules']}

    sup_bindings = by_id[supervision_policy['id']]['person_bindings']
    assert sup_bindings[a]['winning_line_id'] == supervision_lines[2]['id']
    assert sup_bindings[a]['number'] == 'at most 2 trainees'
    assert sup_bindings[a]['line_refs'] == [1, 2, 3]
    assert sup_bindings[b]['winning_line_id'] == supervision_lines[0]['id']
    assert sup_bindings[b]['number'] == 'at most 3 trainees'
    assert sup_bindings[b]['line_refs'] == [1, 2]

    # Distinct-pool rules (maximum_participants, minimum_cover, spread_evenly) must fail closed.
    assert by_id[cap_policy['id']]['person_bindings'] == {}
    assert by_id[cover_policy['id']]['person_bindings'] == {}
    assert binding_strictness({'definition': {'rule': {'kind': 'maximum_participants', 'maximum': 2}}}) is None
    assert binding_strictness({'definition': {'rule': {'kind': 'spread_evenly', 'maximum_gap': 1}}}) is None

    workload_bindings = by_id[workload_policy['id']]['person_bindings']
    assert workload_bindings[a]['winning_line_id'] == workload_lines[1]['id']
    assert workload_bindings[a]['number'] == 'at most 3 duties a week'
    assert workload_bindings[a]['line_refs'] == [1, 2]
    assert b not in workload_bindings


def test_explainer_and_strictest_copy_fail_closed_on_advisory_overlaps(h):
    from datetime import date, timedelta
    from packages.domain.rule_lines import strictest_copy
    from .test_rule_catalogue_conflicts import rank, tag_people

    a = h.seed['people'][0]
    tag_id = tag_people(h, 'advisory_overlap_tag', [a])
    day = h.get('coordinator', '/api/rules/catalogue')['day']
    end = (date.fromisoformat(day) + timedelta(days=1)).isoformat()

    # Mandatory max=5 + stricter advisory (low) max=3 must NOT let advisory displace mandatory.
    mixed_lines = [
        line(who=rank(h.seed['category']), numbers={'max': {'value': 5, 'level': 'mandatory'}}),
        line(who=person(tag_id), numbers={'max': {'value': 3, 'level': 'low'}}),
    ]
    mixed_policy = approve(h, propose(h, 'duties_per_week', mixed_lines)['record'])

    # Two advisory lines accumulate penalties independently and must NOT collapse to one line.
    advisory_lines = [
        line(who=rank(h.seed['category']), numbers={'max': {'value': 48, 'level': 'medium'}}),
        line(who=person(tag_id), numbers={'max': {'value': 36, 'level': 'low'}}),
    ]
    advisory_policy = approve(h, propose(h, 'hours_per_week', advisory_lines)['record'])

    workspace = h.shift(h.workspace('Advisory overlap bindings', day, end),
                        start=f'{day}T08:00:00+02:00', end=f'{day}T10:00:00+02:00', people=[a])['workspace']
    result = explain_rules(h.snapshot(workspace))
    by_id = {row['rule_id']: row for row in result['rules']}
    assert by_id[mixed_policy['id']]['person_bindings'] == {}
    assert by_id[advisory_policy['id']]['person_bindings'] == {}

    mandatory_copy = {'definition': {'severity': 'mandatory', 'rule': {'kind': 'max_duties', 'maximum': 5, 'window': 'week'}},
                      'template_line': {'id': 'l1', 'line': 0, 'slot': 'max'}}
    advisory_copy = {'definition': {'severity': 'advisory', 'strength': 'low', 'rule': {'kind': 'max_duties', 'maximum': 3, 'window': 'week'}},
                     'template_line': {'id': 'l2', 'line': 1, 'slot': 'max'}}
    advisory_copy_2 = {'definition': {'severity': 'advisory', 'strength': 'medium', 'rule': {'kind': 'max_duties', 'maximum': 5, 'window': 'week'}},
                       'template_line': {'id': 'l3', 'line': 2, 'slot': 'max'}}
    assert strictest_copy([mandatory_copy, advisory_copy]) is None
    assert strictest_copy([advisory_copy_2, advisory_copy]) is None


def test_explainer_checks_mid_rota_rank_change_points_and_active_end(h):
    from .test_rule_catalogue_conflicts import rank

    rank_a = h.seed['category']
    rank_b = h.configure('categories', {'name': 'Second rank', 'short_code': 'SR', 'starts_on': '2020-01-01'})['record']['id']
    p_switch = h.command('admin', 'catalogue.create', {'catalogue': 'people', 'value': {'display_name': 'Dr Mid Switch'},
                                                       'reason': 'Mid-rota rank transition'})['record']['id']
    h.command('admin', 'membership.create', {'person_id': p_switch, 'category_id': rank_a,
                                             'starts_on': '2026-10-04', 'ends_on': '2026-10-11'})
    h.command('admin', 'membership.create', {'person_id': p_switch, 'category_id': rank_b,
                                             'starts_on': '2026-10-11', 'ends_on': '2026-10-18'})

    p_leaver = h.command('admin', 'catalogue.create', {'catalogue': 'people', 'value': {'display_name': 'Dr Mid Leaver'},
                                                       'reason': 'Mid-rota departure'})['record']['id']
    h.command('admin', 'membership.create', {'person_id': p_leaver, 'category_id': rank_a, 'starts_on': '2020-01-01'})
    leaver_row = next(x for x in h.get('admin', '/api/catalogues')['people'] if x['id'] == p_leaver)
    h.configure('people', {k: leaver_row[k] for k in ('display_name', 'title', 'short_code', 'colour')}
                | {'active': False, 'inactive_from': '2026-10-11'}, p_leaver, leaver_row['revision'])

    # Undated overlap: p_switch gets 12h in week 1 and 11h in week 2 (must fail closed);
    # p_leaver is active only week 1 where both 11h and 12h apply (binds at 12h).
    undated_lines = [
        line(numbers={'min': {'value': 11}}),
        line(who=rank(rank_a), numbers={'min': {'value': 12}}),
    ]
    undated_policy = approve(h, propose(h, 'rest_between_duties', undated_lines)['record'])

    workspace = h.shift(h.workspace('Mid-rota transitions', '2026-10-04', '2026-10-18'),
                        start='2026-10-05T08:00:00+02:00', end='2026-10-05T10:00:00+02:00',
                        people=[p_switch, p_leaver])['workspace']
    by_id = {row['rule_id']: row for row in explain_rules(h.snapshot(workspace))['rules']}

    undated_bindings = by_id[undated_policy['id']]['person_bindings']
    assert p_switch not in undated_bindings
    assert undated_bindings[p_leaver]['winning_line_id'] == undated_lines[1]['id']
    assert undated_bindings[p_leaver]['number'] == 'at least 12 hours of rest between duties'

    # Update the same rule so Rank A starts Oct 11 (after p_leaver left): p_leaver now has no overlap.
    late_lines = [
        line(numbers={'min': {'value': 11}}),
        line(who=rank(rank_a), starts_on='2026-10-11', numbers={'min': {'value': 13}}),
    ]
    late_policy = approve(h, propose(h, 'rest_between_duties', late_lines,
                                     policy_id=undated_policy['id'], revision=undated_policy['revision'])['record'])
    by_id_late = {row['rule_id']: row for row in explain_rules(h.snapshot(workspace))['rules']}
    assert p_leaver not in by_id_late[late_policy['id']]['person_bindings']


def test_strictest_copy_and_explainer_fail_closed_for_team_lead_min_max_and_distinct_block_quotas(h):
    from packages.domain.rule_lines import binding_strictness, strictest_copy
    from .test_rule_catalogue_conflicts import rank, tag_people

    a = h.seed['people'][0]
    tag_id = tag_people(h, 'quota_window_tag', [a])

    # 4a: team_lead_requirement with combined min+max (minimum > 0) overlapping max-only must fail closed.
    lead_lines = [
        line(numbers={'min': {'value': 2, 'level': 'mandatory'}, 'max': {'value': 3, 'level': 'mandatory'}}),
        line(who=rank(h.seed['category']), numbers={'max': {'value': 2, 'level': 'mandatory'}}),
    ]
    lead_policy = approve(h, propose(h, 'team_leads', lead_lines)['record'])

    lead_min_max = {'definition': {'severity': 'mandatory', 'rule': {'kind': 'team_lead_requirement', 'minimum': 2, 'maximum': 3}},
                    'template_line': {'id': 'tl1', 'line': 0, 'slot': 'min+max'}}
    lead_min_only_slotless = {'definition': {'severity': 'mandatory', 'rule': {'kind': 'team_lead_requirement', 'minimum': 2, 'maximum': 3}}}
    lead_max_only = {'definition': {'severity': 'mandatory', 'rule': {'kind': 'team_lead_requirement', 'minimum': 0, 'maximum': 2}},
                     'template_line': {'id': 'tl2', 'line': 1, 'slot': 'max'}}
    assert binding_strictness(lead_min_max) is None
    assert binding_strictness(lead_min_only_slotless) is None
    assert binding_strictness(lead_max_only) is None
    assert strictest_copy([lead_min_max, lead_max_only]) is None
    assert binding_strictness({'definition': {'severity': 'mandatory', 'rule': {'kind': 'run_length', 'minimum': 2, 'maximum': 5}},
                               'template_line': {'id': 'rl1', 'line': 0, 'slot': 'min+max'}}) is None

    # 4b: block_quota with distinct counting windows must fail closed; identical counting windows compare.
    quota_lines = [
        line(who=rank(h.seed['category']), starts_on='2026-10-01', ends_on='2026-11-01',
             numbers={'max': {'value': 10, 'level': 'mandatory'}},
             settings={'block_quota': {'starts_on': '2026-10-01', 'ends_on': '2026-11-01'}}),
        line(who=person(tag_id), starts_on='2026-10-01', ends_on='2026-10-15',
             numbers={'max': {'value': 8, 'level': 'mandatory'}},
             settings={'block_quota': {'starts_on': '2026-10-01', 'ends_on': '2026-10-15'}}),
    ]
    quota_policy = approve(h, propose(h, 'duties_per_period', quota_lines)['record'])

    bq_month = {'definition': {'severity': 'mandatory', 'rule': {
        'kind': 'block_quota', 'starts_on': '2026-10-01', 'ends_on': '2026-11-01',
        'metric': 'duties', 'comparison': 'maximum', 'amount': 10, 'window_alignment': 'fixed'}},
        'template_line': {'id': 'bq1', 'line': 0, 'slot': 'max'}}
    bq_fortnight = {'definition': {'severity': 'mandatory', 'rule': {
        'kind': 'block_quota', 'starts_on': '2026-10-01', 'ends_on': '2026-10-15',
        'metric': 'duties', 'comparison': 'maximum', 'amount': 8, 'window_alignment': 'fixed'}},
        'template_line': {'id': 'bq2', 'line': 1, 'slot': 'max'}}
    bq_month_tight = {'definition': {'severity': 'mandatory', 'rule': {
        'kind': 'block_quota', 'starts_on': '2026-10-01', 'ends_on': '2026-11-01',
        'metric': 'duties', 'comparison': 'maximum', 'amount': 7, 'window_alignment': 'fixed'}},
        'template_line': {'id': 'bq3', 'line': 2, 'slot': 'max'}}
    assert strictest_copy([bq_month, bq_fortnight]) is None
    assert strictest_copy([bq_month, bq_month_tight]) is bq_month_tight

    workspace = h.shift(h.workspace('Lead and quota overlaps', '2026-10-04', '2026-10-14'),
                        start='2026-10-05T08:00:00+02:00', end='2026-10-05T10:00:00+02:00', people=[a])['workspace']
    by_id = {row['rule_id']: row for row in explain_rules(h.snapshot(workspace))['rules']}
    assert by_id[lead_policy['id']]['person_bindings'] == {}
    assert by_id[quota_policy['id']]['person_bindings'] == {}


def test_explainer_picks_full_coverage_line_for_dated_equal_value_overlap(h):
    from .test_rule_catalogue_conflicts import rank, tag_people

    a = h.seed['people'][0]
    tag_id = tag_people(h, 'dated_tie_tag', [a])

    # Case A: Everyone 11h spans full rota; higher-tier Rank 11h spans week 1 only.
    # Must select the full-coverage Everyone line so the sentence does not show truncated week-1 dates.
    full_vs_partial = [
        line(numbers={'min': {'value': 11}}),
        line(who=rank(h.seed['category']), starts_on='2026-10-04', ends_on='2026-10-11', numbers={'min': {'value': 11}}),
    ]
    full_policy = approve(h, propose(h, 'rest_between_duties', full_vs_partial)['record'])

    workspace = h.shift(h.workspace('Dated equal-value overlap', '2026-10-04', '2026-10-18'),
                        start='2026-10-05T08:00:00+02:00', end='2026-10-05T10:00:00+02:00', people=[a])['workspace']
    by_id = {row['rule_id']: row for row in explain_rules(h.snapshot(workspace))['rules']}

    binding = by_id[full_policy['id']]['person_bindings'][a]
    assert binding['winning_line_id'] == full_vs_partial[0]['id']
    assert '10 October' not in binding['sentence']
    assert binding['line_refs'] == [1, 2]

    # Case B: Two partial-date lines with equal value; neither covers the whole active span -> fail closed.
    two_partials = [
        line(who=rank(h.seed['category']), starts_on='2026-10-04', ends_on='2026-10-14', numbers={'min': {'value': 11}}),
        line(who=person(tag_id), starts_on='2026-10-10', ends_on='2026-10-18', numbers={'min': {'value': 11}}),
    ]
    partial_policy = approve(h, propose(h, 'rest_between_duties', two_partials,
                                        policy_id=full_policy['id'], revision=full_policy['revision'])['record'])
    by_id_partial = {row['rule_id']: row for row in explain_rules(h.snapshot(workspace))['rules']}
    assert a not in by_id_partial[partial_policy['id']]['person_bindings']


def test_explainer_omits_single_person_binding_when_dated_overlaps_change_value_mid_rota(h):
    a = h.seed['people'][0]
    lines = [
        line(numbers={'min': {'value': 11}}),
        line(who=person(a), starts_on='2026-10-04', ends_on='2026-10-11', numbers={'min': {'value': 12}}),
    ]
    policy = approve(h, propose(h, 'rest_between_duties', lines)['record'])
    workspace = h.shift(h.workspace('Split-date rest', '2026-10-04', '2026-10-18'),
                        start='2026-10-05T08:00:00+02:00', end='2026-10-05T10:00:00+02:00', people=[a])['workspace']
    row = next(item for item in explain_rules(h.snapshot(workspace))['rules'] if item['rule_id'] == policy['id'])
    assert a not in row['person_bindings']
