"""A draft captured before a rule conversion checks each converted rule once, never its source and its copy."""
from collections import Counter
from copy import deepcopy
from datetime import datetime, timedelta
import json
import uuid

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.snapshots import domain_snapshot, fingerprint, snapshot_inputs
from apps.api.workspace_baselines import _reviewed_rules, latest, live_safety_inputs, verify
from packages.contracts.schemas import PolicyDefinition
from packages.domain.conditions import active_rules, scope_applies
from packages.domain.input_manifest import manifest
from packages.domain.rule_lines import bound_policies
from packages.domain.score import schedule_score
from packages.domain.validation import evaluate
from .test_rule_catalogue_api import approve, line, person, propose as propose_catalogue
from .test_rule_catalogue_guard import legacy_rules
from .test_rule_catalogue_v2_api import proposed
from .test_rule_templates import activate, propose


def snapshot(h, workspace, **options):
    with transaction(h.app.state.engine) as db:
        return domain_snapshot(db, db.get(m.Workspace, workspace['id']), **options)


def overlay(h, workspace, edit=None):
    """The live overlay of a draft, with an optional edit to a copy of the current department rules."""
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, workspace['id'])
        frozen = verify(latest(db, row.id))
        current = snapshot_inputs(db, db.get(m.Organisation, h.seed['organisation_id']))
        if edit is not None:
            current = deepcopy(current)
            edit(current)
        frozen_before, current_before = deepcopy(frozen), deepcopy(current)
        result = live_safety_inputs(db, row, frozen, current=current, include_mandatory=True)
        # Domain readers never write into the captured or current inputs they were given.
        assert frozen == frozen_before and current == current_before
    return result


def checks(data):
    """One goal report, finding and score contribution per rule: what a draft check shows."""
    data = deepcopy(data)
    validation = evaluate(deepcopy(data))
    score = schedule_score(deepcopy(data), validation, data['generation_options'])
    return {
        'rules': Counter((rule['kind'], rule['definition'].get('severity')) for rule in active_rules(data)),
        'findings': Counter((finding['code'], finding['severity'], finding.get('shift_id'), finding.get('person_id'))
                            for finding in validation['findings']),
        'goals': Counter(row.get('metric') for row in (validation.get('quota_report') or {}).get('rows', ())),
        'contributions': len(score['contributions']),
        'score': (score['score'], score['raw'], score.get('components')),
    }


def converted_world(h):
    """Legacy rules of every common kind, a breached zero weekly maximum and an advisory hours goal."""
    a = h.seed['people'][0]
    rules = legacy_rules(h)
    rules['zero'] = activate(h, propose(h, {'kind': 'max_duties', 'maximum': 0, 'window': 'week'}, {'person_id': a}))
    rules['hours'] = activate(h, propose(h, {'kind': 'balance_goal', 'metric': 'hours'}, severity='advisory'))
    workspace = h.shift(h.workspace(start='2026-10-04', end='2026-10-11'), people=[a])['workspace']
    return rules, workspace


def convert(h, version):
    if version == 1:
        for record in h.command('coordinator', 'rule.migrate_to_catalogue', {'reason': 'Reviewed conversion'})['records']:
            activate(h, record)
        return None
    change = proposed(h)
    return h.command('approver', 'rule.catalogue.activate', {'reason': 'Independent conversion review'},
                     change['id'], change['revision'])['record']


@pytest.mark.parametrize('version', [1, 2])
@pytest.mark.parametrize('basis', ['draft', 'review'])
@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_converted_rules_replace_their_captured_sources_once(h, version, basis):
    options = {'current_mandatory': True} if basis == 'review' else {}
    rules, workspace = converted_world(h)
    before = snapshot(h, workspace, **options)
    assert any(finding['code'] for finding in evaluate(deepcopy(before))['findings']
               if finding['severity'] == 'error' and finding.get('rule_id') == rules['zero']['id'])
    convert(h, version)
    after = snapshot(h, workspace, **options)
    assert checks(after) == checks(before)


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_converted_fingerprint_matches_an_independent_single_set(h):
    a = h.seed['people'][0]
    zero = activate(h, propose(h, {'kind': 'max_duties', 'maximum': 0, 'window': 'week'}, {'person_id': a}))
    goal = activate(h, propose(h, {'kind': 'balance_goal', 'metric': 'hours'}, severity='advisory'))
    workspace = h.shift(h.workspace(), people=[a])['workspace']
    captured = active_rules(snapshot(h, workspace))
    mine = [row for row in captured if row['id'] in {zero['id'], goal['id']}]
    assert Counter(row['kind'] for row in mine) == {'max_duties': 1, 'balance_goal': 1}
    convert(h, 2)
    after = snapshot(h, workspace)
    # After conversion the live copy of the zero is the converted catalogue line, so only that
    # attribution marker changes; every captured rule, including seeded defaults, reads once.
    expected = [{key: value for key, value in row.items() if key != '_live_zero'} for row in captured]
    caps = [row for row in active_rules(after) if row['kind'] == 'max_duties']
    assert [(row['id'], row['definition']['severity'], row['definition']['rule']['maximum'],
             row['definition']['scope']['person_id']) for row in caps] == [(zero['id'], 'mandatory', 0, a)]
    single_set = manifest({**after, 'policies': expected, '_catalogue_v2_materialized': True})
    assert after['input_manifest']['components'] == single_set['components']
    with transaction(h.app.state.engine) as db:
        assert fingerprint(db, db.get(m.Workspace, workspace['id'])) == single_set['token']


@pytest.mark.parametrize('second_version', [1, 2], ids=['v1-then-v1', 'v1-then-v2'])
def test_repeated_conversions_keep_one_mandatory_weekly_cap_per_person(h, second_version):
    first, second = h.seed['people'][:2]
    activate(h, propose(h, {'kind': 'max_duties', 'maximum': 5, 'window': 'week'},
                        {'person_id': first}, name='First weekly cap'))
    before = h.workspace('Captured before both conversions')
    convert(h, 1)
    between = h.workspace('Captured between conversions')
    activate(h, propose(h, {'kind': 'max_duties', 'maximum': 7, 'window': 'week'},
                        {'person_id': second}, name='Second weekly cap'))
    convert(h, second_version)
    after = h.workspace('Captured after both conversions')

    for draft in (between, before, after):
        data = snapshot(h, draft)
        caps = [copy['definition'] for copy in active_rules(data)
                if copy['kind'] == 'max_duties' and copy['definition']['rule']['window'] == 'week']
        assert sorted(cap['rule']['maximum'] for cap in caps) == [5, 7]
        start = datetime.fromisoformat(f"{draft['starts_on']}T08:00:00+00:00")
        end = start + timedelta(hours=1)
        for cap in caps:
            assert cap['severity'] == 'mandatory'
            assert [person for person in (first, second) if scope_applies(data, cap['scope'], person, None, start, end)] == [
                {5: first, 7: second}[cap['rule']['maximum']]]


def test_catalogue_edit_after_conversion_keeps_the_captured_source_beside_its_successor(h):
    rules, workspace = converted_world(h)
    convert(h, 1)
    after_conversion = h.shift(h.workspace('Captured after conversion', start='2026-10-04', end='2026-10-11'),
                               people=[h.seed['people'][0]])['workspace']
    with transaction(h.app.state.engine) as db:
        destination = next(row for row in db.scalars(select(m.Policy).where(m.Policy.status == 'active'))
                           if rules['prefer']['id'] in (row.definition.get('merged_ids') or ()))
        lines = deepcopy(destination.definition['rule']['lines'])
        identity = (destination.id, destination.revision)
    edited = approve(h, propose_catalogue(h, 'preferences', lines, policy_id=identity[0], revision=identity[1])['record'])
    assert edited['id'] != identity[0]

    def bound(data):
        ids = {policy['id'] for policy in data['policies'] if policy['status'] == 'active' and policy.get('active', True)}
        return ids, Counter((rule['kind'], rule['definition'].get('severity')) for rule in active_rules(data)
                            if rule['kind'] == 'allocation_preference')

    # An approved edit is a replacement, not a conversion. The captured source stands in for the
    # converted version the edit replaced, as that version does in a draft captured after the conversion,
    # and the successor binds beside it exactly when it does there.
    (before_ids, before_rules), (after_ids, after_rules) = bound(snapshot(h, workspace)), bound(snapshot(h, after_conversion))
    assert rules['prefer']['id'] in before_ids and identity[0] in after_ids
    assert (edited['id'] in before_ids) == (edited['id'] in after_ids)
    assert before_rules == after_rules


def test_undone_v2_conversion_restores_the_captured_sources(h):
    a, b = h.seed['people'][:2]
    # Undo bumps each restored source's revision; ordinary rules keep one copy (keep-both safety kinds are out of scope).
    activate(h, propose(h, {'kind': 'max_duties', 'maximum': 0, 'window': 'week'}, {'person_id': a}))
    activate(h, propose(h, {'kind': 'max_duties', 'maximum': 3, 'window': 'week'}, per_person=[{'person_id': b, 'amount': 1}]))
    activate(h, propose(h, {'kind': 'balance_goal', 'metric': 'hours'}, severity='advisory'))
    workspace = h.shift(h.workspace(), people=[a])['workspace']
    before = checks(snapshot(h, workspace))
    active = convert(h, 2)
    assert checks(snapshot(h, workspace)) == before
    h.command('approver', 'rule.catalogue.undo', {'reason': 'Restore the original rules'},
              active['id'], active['revision'])
    assert checks(snapshot(h, workspace)) == before


def _loosen(current, source_id, number, value):
    """Loosen the converted copy of one source in the current inputs, as a later approved edit would."""
    bindings = {row.get('data', row)['source_policy_id']: row.get('data', row) for row in current['source_bindings']}
    for destination in bindings[source_id]['destinations']:
        if destination['kind'] == 'policy':
            policy = next(row for row in current['policies'] if row['id'] == destination['id'])
            target = next(item for item in policy['definition']['rule']['lines'] if item['id'] == destination['line_id'])
        else:
            fact = next(row for row in current['scheduling_facts'] if row['id'] == destination['id'])
            target = fact['data']['line']
        target['numbers'][number]['value'] = value


@pytest.mark.parametrize('loosened', [False, True])
def test_v2_conversion_keeps_a_captured_safety_rule_unless_the_copy_is_as_strict(h, loosened):
    source = h.policy({'kind': 'min_rest', 'hours': 12})
    workspace = h.workspace('Frozen rest before conversion')
    convert(h, 2)
    result = overlay(h, workspace, (lambda current: _loosen(current, source['id'], 'min', 11)) if loosened else None)
    retained = [policy for policy in result['policies'] if policy.get('_source_policy_id') == source['id']
                and policy['definition']['rule'].get('kind') == 'min_rest']
    if loosened:
        assert [policy['definition']['rule']['hours'] for policy in retained] == [12]
    else:
        assert retained == []
    rules = [rule for rule in active_rules(bound_policies(result['policies'], result)) if rule['kind'] == 'min_rest']
    assert sorted(rule['definition']['rule']['hours'] for rule in rules) == ([11, 12] if loosened else [12])


@pytest.mark.parametrize('version', [1, 2])
@pytest.mark.parametrize('loosened', [False, True])
def test_conversion_keeps_a_frozen_zero_ceiling_unless_the_copy_still_enforces_it(h, version, loosened):
    a = h.seed['people'][0]
    # A mixed rule: a positive default and one person's zero.
    zero = activate(h, propose(h, {'kind': 'max_duties', 'maximum': 3, 'window': 'week'},
                               per_person=[{'person_id': a, 'amount': 0}]))
    workspace = h.shift(h.workspace('Frozen zero before conversion'), people=[a])['workspace']
    before = checks(snapshot(h, workspace))
    convert(h, version)

    def edit(current):
        if version == 2:
            if loosened:
                _loosen(current, zero['id'], 'max', 2)
            return
        destination = next(row for row in current['policies'] if row['status'] == 'active'
                           and zero['id'] in (row['definition'].get('merged_ids') or ()))
        if loosened:
            for item in destination['definition']['rule']['lines']:
                if item['numbers'].get('max', {}).get('value') == 0:
                    item['numbers']['max']['value'] = 2

    result = overlay(h, workspace, edit)
    rules = [rule for rule in active_rules(bound_policies(result['policies'], result))
             if rule['kind'] == 'max_duties']
    ceilings = sorted(rule['definition']['rule']['maximum'] for rule in rules)
    assert 0 in ceilings
    if not loosened:
        # The positive and zero lines are each checked once.
        assert ceilings == [0, 3]
        assert checks(snapshot(h, workspace)) == before


def test_zero_preservation_compares_meaning_not_scope_spelling():
    from apps.api.workspace_baselines import _zero_limit_destination_preserves_frozen

    def policy(scope, maximum=0, **dates):
        definition = PolicyDefinition.model_validate({'severity': 'mandatory', 'scope': scope, 'rule': {
            'kind': 'max_duties', 'maximum': maximum, 'window': 'week'}}).model_dump(mode='json')
        return {'id': 'synthetic', 'kind': 'max_duties', 'status': 'active', 'active': True,
                'starts_on': '2026-01-01', 'ends_on': None, **dates, 'definition': definition}

    first, second = str(uuid.uuid4()), str(uuid.uuid4())
    source = policy({'person_id': first})
    assert _zero_limit_destination_preserves_frozen(source, policy({'person_ids': [first]}))
    assert not _zero_limit_destination_preserves_frozen(source, policy({'person_ids': [first]}, maximum=2))
    assert not _zero_limit_destination_preserves_frozen(source, policy({'person_ids': [second]}))
    assert not _zero_limit_destination_preserves_frozen(source, policy({'person_id': first}, starts_on='2026-02-01'))
    assert not _zero_limit_destination_preserves_frozen(source, None)


def test_converted_catalogue_quota_lines_bind_once_with_and_without_source_bindings(h):
    a, b = h.seed['people'][:2]
    settings = {'block_quota': {'starts_on': '2026-10-04', 'ends_on': '2026-10-18', 'window_alignment': 'calendar_week'}}
    quota = approve(h, propose_catalogue(h, 'duties_per_period', [
        line(who=person(a), settings=settings, numbers={'max': {'value': 2, 'level': 'mandatory'}}),
        line(who=person(b), settings=settings, numbers={'max': {'value': 1, 'level': 'mandatory'}})])['record'])
    workspace = h.shift(h.workspace(), people=[a])['workspace']
    before = snapshot(h, workspace)
    before_rules = checks(before)['rules']
    convert(h, 2)
    after = snapshot(h, workspace)
    assert checks(after)['rules'] == before_rules
    # The rule map's captured and effective views each keep one copy of every converted line.
    mapped = snapshot(h, workspace, rule_map_bindings=True)
    for policies in mapped.get('_rule_map_policies') or ():
        assert Counter((rule['kind'], rule['definition'].get('severity'))
                       for rule in active_rules({**mapped, 'policies': policies})
                       if rule['kind'] == 'block_quota') == Counter({('block_quota', 'mandatory'): 2})

    # Direct domain callers without source bindings resolve the frozen rule and live facts once.
    with transaction(h.app.state.engine) as db:
        frozen = verify(latest(db, workspace['id']))
        facts = snapshot_inputs(db, db.get(m.Organisation, h.seed['organisation_id']))['scheduling_facts']
    assert any(fact['data']['line'].get('source_bindings') for fact in facts)
    captured = [policy for policy in frozen['policies'] if policy['id'] == quota['id']]
    context = {'scheduling_facts': facts}
    expected = [rule for rule in active_rules(bound_policies(captured, {})) if rule['kind'] == 'block_quota']
    rules = [rule for rule in active_rules(bound_policies(deepcopy(captured), context), context={**context,
             '_catalogue_v2_materialized': True}) if rule['kind'] == 'block_quota']
    assert len(rules) == len(expected) == 2
    assert sorted(json.dumps(rule['definition']['rule'], sort_keys=True) for rule in rules) == sorted(
        json.dumps(rule['definition']['rule'], sort_keys=True) for rule in expected)


def test_rule_map_captured_view_keeps_lines_converted_into_a_department_rule(h):
    a, b = h.seed['people'][:2]
    # The default becomes a line of a converted department rule; the person line becomes a fact.
    activate(h, propose(h, {'kind': 'max_duties', 'maximum': 3, 'window': 'week'}, per_person=[{'person_id': b, 'amount': 1}]))
    workspace = h.shift(h.workspace(), people=[a])['workspace']

    def limits(data, policies):
        return sorted(rule['definition']['rule']['maximum'] for rule in active_rules({**data, 'policies': policies})
                      if rule['kind'] == 'max_duties')

    before = snapshot(h, workspace)
    assert limits(before, before['policies']) == [1, 3]
    convert(h, 2)
    mapped = snapshot(h, workspace, rule_map_bindings=True)
    assert limits(mapped, mapped['policies']) == [1, 3]
    views = mapped['_rule_map_policies']
    assert [limits(mapped, policies) for policies in views] == [[1, 3], [1, 3]]


def test_refresh_preview_reads_an_equivalent_v2_conversion_without_a_rule_conflict(h):
    a, b = h.seed['people'][:2]
    settings = {'block_quota': {'starts_on': '2026-10-04', 'ends_on': '2026-10-18', 'window_alignment': 'calendar_week'}}
    quota = approve(h, propose_catalogue(h, 'duties_per_period', [
        line(who=person(a), settings=settings, numbers={'max': {'value': 2, 'level': 'mandatory'}}),
        line(who=person(b), settings=settings, numbers={'max': {'value': 1, 'level': 'mandatory'}})])['record'])
    workspace = h.shift(h.workspace(), people=[a])['workspace']
    convert(h, 2)
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, workspace['id'])
        saved = verify(latest(db, row.id))
        current = snapshot_inputs(db, db.get(m.Organisation, h.seed['organisation_id']))
        captured, _ = _reviewed_rules(saved, row, live_facts=current, captured=True)
        department, _ = _reviewed_rules(current, row)
    assert len(captured[quota['id']]) == len(department[quota['id']]) == 2
    preview = h.get('coordinator', f"/api/workspaces/{workspace['id']}/baseline/refresh-preview")
    assert 'rules' not in preview['conflicts']
    # The captured rule reads once against its live facts, exactly as the department reads it.
    changes = [change for item in preview['changes'] if item['source'] == 'rules' for change in item['rule_changes']]
    assert changes and all(len(change['baseline']) == 2 and change['baseline'] == change['department'] == change['draft']
                           for change in changes)


def _workload(h):
    return next(entry['rule'] for entry in h.get('coordinator', '/api/rules/catalogue?version=2')['entries']
                if entry['id'] == 'workload_limit')


def _raise_weekly_limit(h, rule, edit, value=9, **numbers):
    """Raise the first line of a catalogue workload limit by an approved successor or an edit of the same row."""
    lines = deepcopy(rule['definition']['rule']['lines'])
    lines[0]['numbers']['max']['value'] = value
    for key, number in numbers.items():
        lines[0]['numbers'][key]['value'] = number
    if edit == 'approved_successor':
        approve(h, h.command('coordinator', 'rule.propose', {
            'catalogue_id': 'workload_limit', 'catalogue_version': 2, 'lines': lines,
            'expected_policy_id': rule['id'], 'expected_revision': rule['revision'],
            'reason': 'Raise the weekly limit'})['record'])
    else:
        with transaction(h.app.state.engine, write=True) as db:
            row = db.get(m.Policy, rule['id'])
            row.definition = {**row.definition, 'rule': {**row.definition['rule'], 'lines': lines}}
            row.revision += 1


def _weekly_maxima(h, draft, own_id, **options):
    """Every weekly maximum a draft binds, and those bound under one rule id."""
    rules = [rule for rule in active_rules(snapshot(h, draft, **options)) if rule['kind'] == 'max_duties']
    return (sorted(rule['definition']['rule']['maximum'] for rule in rules),
            {rule['definition']['rule']['maximum'] for rule in rules if rule['id'] == own_id})


# An ordinary edit cannot raise an existing draft's captured ceiling.
AFTER_A_RAISE = {
    'captured': ([5], {5}), 'draft': ([5], {5}), 'review': ([5], {5}),
}
BASES = {'captured': {'mandatory_rules': False}, 'draft': {}, 'review': {'current_mandatory': True}}


@pytest.mark.parametrize('edit', ['approved_successor', 'same_row'])
@pytest.mark.parametrize('capture_after_conversion', [False, True])
def test_draft_keeps_a_captured_limit_when_the_converted_rule_is_raised_later(h, capture_after_conversion, edit):
    limit = h.policy({'kind': 'max_duties', 'maximum': 5, 'window': 'week'})
    draft = None if capture_after_conversion else h.workspace('Captured before conversion')
    convert(h, 2)
    if capture_after_conversion:
        draft = h.workspace('Captured after conversion')
    _raise_weekly_limit(h, _workload(h), edit)
    # A draft captured before the conversion reads exactly as one captured just after it.
    assert {basis: _weekly_maxima(h, draft, limit['id'], **options)
            for basis, options in BASES.items()} == AFTER_A_RAISE


@pytest.mark.parametrize('edit', ['approved_successor', 'same_row'])
def test_review_reads_a_converted_mixed_quota_target_once_after_live_edits(h, edit):
    h.policy({'kind': 'block_quota', 'starts_on': '2026-10-05', 'ends_on': '2026-10-12', 'metric': 'session_units',
              'comparison': 'range', 'amount': 2, 'maximum_amount': 4, 'target_amount': 3})
    draft = h.workspace(start='2026-10-04', end='2026-10-11')
    convert(h, 2)
    _raise_weekly_limit(h, _workload(h), edit, value=6, target=5)
    quotas = [rule['definition'] for rule in active_rules(snapshot(h, draft, current_mandatory=True))
              if rule['kind'] == 'block_quota']
    # Review reads the live edit's target once, never the captured one beside it,
    # while the stricter captured maximum still binds and the raised one does not.
    assert [d['rule']['amount'] for d in quotas if d['severity'] == 'advisory'] == [5]
    assert {(d['rule']['comparison'], d['rule']['amount']) for d in quotas if d['severity'] == 'mandatory'} == {
        ('maximum', 4), ('minimum', 2)}


def _weekly_obligations(h, draft, people, **options):
    """Per person: every advisory weekly objective, and the strictest mandatory weekly maximum."""
    data = snapshot(h, draft, **options)
    start = datetime.fromisoformat(f"{draft['starts_on']}T08:00:00+00:00")
    end = start + timedelta(hours=1)
    found = {}
    for copy in active_rules(data):
        definition = copy['definition']
        for person in people:
            if not scope_applies(data, definition['scope'], person, None, start, end):
                continue
            objectives, maxima = found.setdefault(person, ([], []))
            rule = definition['rule']
            # A weekly quota keeps its ceiling as the amount of its maximum side.
            limit = (rule.get('amount') if rule.get('comparison') == 'maximum' else None
                     ) if rule['kind'] == 'block_quota' else rule.get('maximum')
            if definition['severity'] == 'advisory':
                objectives.append(json.dumps([copy['kind'], rule], sort_keys=True))
            elif limit is not None:
                maxima.append(limit)
    return {person: (sorted(objectives), min(maxima, default=None)) for person, (objectives, maxima) in found.items()}


@pytest.mark.parametrize('edit', ['approved_successor', 'same_row'])
@pytest.mark.parametrize('capture_after_conversion', [False, True])
def test_review_keeps_a_personal_target_over_the_edited_converted_default(h, capture_after_conversion, edit):
    clinician, colleague = h.seed['people'][:2]
    approve(h, propose_catalogue(h, 'duties_per_week', [
        line(numbers={'min': {'value': 2, 'level': 'mandatory'}, 'max': {'value': 4, 'level': 'mandatory'},
                      'target': {'value': 3, 'level': 'medium'}}),
        line(who=person(clinician), numbers={'max': {'value': 5, 'level': 'mandatory'},
                                             'target': {'value': 4, 'level': 'medium'}})])['record'])
    draft = None if capture_after_conversion else h.workspace(start='2026-10-04', end='2026-10-11')
    convert(h, 2)
    if capture_after_conversion:
        draft = h.workspace(start='2026-10-04', end='2026-10-11')
    _raise_weekly_limit(h, _workload(h), edit, value=6, target=5)
    fresh = h.workspace(start='2026-10-04', end='2026-10-11')
    expected = _weekly_obligations(h, fresh, (clinician, colleague))
    review = _weekly_obligations(h, draft, (clinician, colleague), current_mandatory=True)
    # The personal target still outranks the edited default, exactly as a fresh read shows it.
    assert {person: objectives for person, (objectives, _) in review.items()} == {
        person: objectives for person, (objectives, _) in expected.items()}
    assert expected[clinician][0] and expected[colleague][0] and expected[clinician][0] != expected[colleague][0]
    # Review still binds the captured weekly maxima, not the raised default.
    assert {person: maximum for person, (_, maximum) in review.items()} == {clinician: 5, colleague: 4}


@pytest.mark.parametrize('edit', ['approved_successor', 'same_row'])
@pytest.mark.parametrize('capture_after_conversion', [False, True])
def test_review_reads_a_personal_target_once_beside_a_tightened_converted_maximum(h, capture_after_conversion, edit):
    clinician, colleague = h.seed['people'][:2]
    approve(h, propose_catalogue(h, 'duties_per_week', [
        line(numbers={'max': {'value': 4, 'level': 'mandatory'}}),
        line(who=person(clinician), numbers={'max': {'value': 5, 'level': 'mandatory'},
                                             'target': {'value': 4, 'level': 'medium'}})])['record'])
    draft = None if capture_after_conversion else h.workspace(start='2026-10-04', end='2026-10-11')
    convert(h, 2)
    if capture_after_conversion:
        draft = h.workspace(start='2026-10-04', end='2026-10-11')
    _raise_weekly_limit(h, _workload(h), edit, value=3)
    fresh = h.workspace(start='2026-10-04', end='2026-10-11')
    expected = _weekly_obligations(h, fresh, (clinician, colleague))
    review = _weekly_obligations(h, draft, (clinician, colleague), current_mandatory=True)
    # A captured line left with no numbers still lets the live copy supply the personal target, once.
    assert {person: objectives for person, (objectives, _) in review.items()} == {
        person: objectives for person, (objectives, _) in expected.items()}
    assert sum(json.loads(item)[1].get('comparison') == 'target' for item in review[clinician][0]) == 1
    assert {person: maximum for person, (_, maximum) in review.items()} == {clinician: 5, colleague: 3}


@pytest.mark.parametrize('edit', ['approved_successor', 'same_row'])
def test_captured_catalogue_rule_without_a_conversion_keeps_its_limit_after_a_raise(h, edit):
    convert(h, 2)
    rule = approve(h, h.command('coordinator', 'rule.propose', {
        'catalogue_id': 'workload_limit', 'catalogue_version': 2,
        'lines': [{'id': str(uuid.uuid4()), 'measure': 'duties', 'period': {'kind': 'calendar_week'},
                   'numbers': {'max': {'value': 5}}}],
        'reason': 'Synthetic weekly limit'})['record'])
    draft = h.workspace('Captured catalogue rule')
    _raise_weekly_limit(h, rule, edit)
    # A successor's lines carry its own id, so only the bound values are compared here.
    assert {basis: _weekly_maxima(h, draft, rule['id'], **options)[0] for basis, options in BASES.items()} == {
        basis: maxima for basis, (maxima, _) in AFTER_A_RAISE.items()}


@pytest.mark.parametrize('version', ['missing', 'other_department'])
def test_draft_refuses_a_conversion_whose_approved_version_is_unavailable(h, version):
    from apps.api.errors import Problem

    source = h.policy({'kind': 'max_duties', 'maximum': 5, 'window': 'week'})
    draft = h.workspace('Captured before conversion')
    convert(h, 2)

    def unavailable(current):
        # Rule history is immutable evidence, so these states only arise from damaged inputs.
        binding = next(row.get('data', row) for row in current['source_bindings']
                       if row.get('data', row)['source_policy_id'] == source['id'])
        destination = next(item for item in binding['destinations'] if item['kind'] == 'policy')
        row = next(policy for policy in current['policies'] if policy['id'] == destination['id'])
        if version == 'missing':
            # A later revision of a destination with no recorded approved version.
            destination['id'] = row['id'] = str(uuid.uuid4())
            row['revision'] += 1
        else:
            row['department_id'] = str(uuid.uuid4())

    # The draft never guesses a converted rule's approved version from a later edit or another department.
    with pytest.raises(Problem) as refused:
        overlay(h, draft, unavailable)
    assert (refused.value.status, refused.value.code) == (409, 'BASELINE_CONVERSION_MISSING')


@pytest.mark.parametrize('edit', ['approved_successor', 'same_row'])
@pytest.mark.parametrize('value', [3, 5])
def test_captured_only_map_and_preview_keep_the_saved_limit(h, edit, value):
    convert(h, 2)
    cap = line(numbers={'max': {'value': 5}}, settings={'max_duties': {'window': 'week'}})
    rule = approve(h, propose_catalogue(h, 'workload_limit', [cap], catalogue_version=2)['record'])
    draft = h.workspace('Captured before weekly limit edit')
    _raise_weekly_limit(h, rule, edit, value)
    data = snapshot(h, draft, mandatory_rules=False, rule_map_bindings=True)

    def limits(rows):
        return [row['definition']['rule']['maximum'] for row in active_rules({**data, 'policies': rows})
                if row['kind'] == 'max_duties']

    assert limits(data['policies']) == [5]
    assert [limits(rows) for rows in data['_rule_map_policies']] == [[5], [value]]
    preview = h.get('coordinator', f"/api/workspaces/{draft['id']}/baseline/refresh-preview")
    changes = [change for item in preview['changes'] if item['source'] == 'rules' for change in item['rule_changes']]
    if edit == 'same_row' and value == 5:
        assert not changes
    else:
        assert any(change['baseline'] and change['id'] == rule['id'] for change in changes)
        assert any(change['department'] and change['draft'] == change['department'] for change in changes)


def test_raised_personal_fact_keeps_positive_captured_weekly_limit(h):
    person_id = h.seed['people'][0]
    source = h.policy({'kind': 'max_duties', 'maximum': 5, 'window': 'week'}, {'person_id': person_id})
    draft = h.workspace('Personal weekly limit')
    convert(h, 2)
    data = overlay(h, draft, lambda current: _loosen(current, source['id'], 'max', 9))
    assert sorted(row['definition']['rule']['maximum'] for row in active_rules(data)
                  if row['kind'] == 'max_duties') == [5, 9]


def test_equal_clipped_quota_dates_keep_distinct_counting_anchors(h):
    convert(h, 2)
    block = {'metric': 'duties', 'window_alignment': 'fixed', 'window_days': 7,
             'starts_on': '2026-10-01', 'ends_on': '2026-11-01'}
    cap = line(numbers={'max': {'value': 4, 'level': 'mandatory'}}, starts_on='2026-10-04',
               settings={'block_quota': block})
    original = approve(h, propose_catalogue(h, 'workload_limit', [cap], catalogue_version=2)['record'])
    draft = h.workspace('Clipped quota dates')
    revised = {**cap, 'settings': {'block_quota': {**block, 'starts_on': '2026-10-02'}}}
    approve(h, propose_catalogue(h, 'workload_limit', [revised], catalogue_version=2,
                                policy_id=original['id'], revision=original['revision'])['record'])
    for review in (False, True):
        copies = [row for row in active_rules(snapshot(h, draft, current_mandatory=review))
                  if row['kind'] == 'block_quota' and row['definition']['severity'] == 'mandatory']
        assert [row['definition']['rule']['starts_on'] for row in copies] == ['2026-10-04'] * 2
        assert sorted(row['_quota_full_window'][0] for row in copies) == ['2026-10-01', '2026-10-02']


@pytest.mark.parametrize('reverse', [False, True])
def test_conversion_does_not_adopt_an_unpinned_capture(h, reverse):
    source = h.policy({'kind': 'max_duties', 'maximum': 5, 'window': 'week'})
    draft = h.workspace('Unrelated revisions')
    convert(h, 2)
    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Workspace, draft['id'])
        frozen = deepcopy(verify(latest(db, workspace.id)))
        current = snapshot_inputs(db, db.get(m.Organisation, h.seed['organisation_id']))
        old = next(row for row in frozen['policies'] if row['id'] == source['id'])
        old['revision'] += 1
        old['definition']['rule']['maximum'] = 3
        another = deepcopy(old)
        another['revision'] += 1
        another['definition']['rule']['maximum'] = 4
        frozen['policies'].append(another)
        if reverse:
            frozen['policies'].reverse()
        result = live_safety_inputs(db, workspace, frozen, current=current, include_mandatory=True)
        assert not any(row['source_policy_id'] == source['id'] for row in result['source_bindings'])
        assert sorted(row['definition']['rule']['maximum'] for row in active_rules(result)
                      if row['kind'] == 'max_duties') == [3, 4, 5]
