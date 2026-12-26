"""Mandatory limits read today's lists: entries that end or are renamed, exceptions, trials of a rule, other departments."""
import pytest

from apps.worker.main import process_one
from .governance_support import second_department
from .test_mandatory_rule_after_draft import FRIDAY, SATURDAY
from .test_template_scheduler_audit import use_cp_sat
from .test_todays_lists import (HOLIDAY, LIMITS, ORDINARY, YEAR, explained, findings, known_entry, rule_for, step, worked)


def named(field, value):
    return {'conditions': {'match': 'all', 'conditions': [{'field': field, 'op': 'any', 'values': [value]}]}}


def person_entry(h, what):
    """An entry the person holds when the draft is made, its scope, and the later change."""
    person, dated = h.seed['people'][0], {'name': 'Synthetic entry', 'starts_on': '2020-01-01'}

    def change(kind, row, **value):
        now = next(item for item in h.get('admin', f'/api/catalogues?include={kind}')[kind] if item['id'] == row['id'])
        return h.configure(kind, value, now['id'], now['revision'])

    if what in ('rank ends', 'rank is renamed'):
        row = h.configure('categories', dated)['record']
        h.command('coordinator', 'membership.create', {'person_id': person, 'category_id': row['id'], 'starts_on': '2020-01-01'})
        after = {**dated, 'ends_on': '2026-10-01'} if what == 'rank ends' else {**dated, 'name': 'Synthetic new name'}
        return named('category_ids', row['id']), lambda: change('categories', row, **after)
    if what == 'skill ends':
        row = h.configure('capabilities', dated)['record']
        h.command('credentialer', 'grant.create', {'person_id': person, 'capability_id': row['id'],
                                                   'evidence': 'Synthetic evidence', 'starts_on': '2020-01-01'})
        return named('capability_ids', row['id']), lambda: change('capabilities', row, **dated, ends_on='2026-10-01')
    if what == 'programme ends':
        dated = {**dated, 'starts_on': '2026-01-01'}
        row = h.configure('programmes', dated)['record']
        h.configure('programme_memberships', {'person_id': person, 'programme_id': row['id'], **YEAR})
        return named('programme_ids', row['id']), lambda: change('programmes', row, **dated, ends_on='2026-10-01')
    row = h.configure('tags', {'name': 'synthetic-entry', 'labels': ['people']})['record']
    row = h.command('admin', 'tag.members', {'add': [{'kind': 'people', 'id': person}], 'reason': 'Synthetic'},
                    row['id'], row['revision'])['record']
    if what == 'tag is taken away':
        return named('person_ids', row['id']), lambda: h.command('admin', 'tag.members', {
            'remove': [{'kind': 'people', 'id': person}], 'reason': 'Synthetic'}, row['id'], row['revision'])
    return named('person_ids', row['id']), lambda: change('tags', row, name='synthetic-new-name', labels=['people'])


@pytest.mark.parametrize('what', ['rank ends', 'rank is renamed', 'skill ends', 'programme ends', 'tag is taken away', 'tag is renamed'])
def test_an_ended_or_renamed_entry_reads_as_in_a_new_draft(h, what):
    scope, later = person_entry(h, what)
    rules = [h.policy(rule, scope)['id'] for rule in ORDINARY]
    old = worked(h, rota=h.workspace('Old'))
    assert findings(h, old, rules)
    later()
    new = worked(h, rota=h.workspace('New'))
    after = findings(h, old, rules)
    assert after == findings(h, new, rules)
    if what != 'rank is renamed':  # only the name waits for the refresh: a rank's name changes nothing a limit finds
        assert explained(h, old, rules) == explained(h, new, rules)
    assert bool(after) == ('renamed' in what), after


def test_a_granted_exception_still_frees_the_person_it_names(h):
    rule, code = LIMITS['days in a row']
    scope, enter, _ = known_entry(h, 'date set')
    record = rule_for(h, rule, scope, exception_allowed=True)
    first, second = h.seed['people'][:2]
    exempt = h.command('coordinator', 'exception.create', {'policy_id': record['id'], 'person_id': first, 'starts_on': '2026-10-01',
                                                           'ends_on': '2026-10-20', 'reason': 'Synthetic exception'})['record']
    h.command('approver', 'exception.approve', {'reason': 'Independent synthetic review'}, exempt['id'], exempt['revision'])
    rota = h.workspace()
    for day in (FRIDAY, SATURDAY):
        for place, person in enumerate((first, second)):
            rota = h.shift(rota, *day, people=[person], location=place)['workspace']
    enter()
    assert [(row[0], row[2]) for row in findings(h, rota, {record['id']}) if row[3] == 'error'] == [(code, second)]


def proposed(h, rule, scope):
    return h.command('coordinator', 'policy.create', {
        'name': 'Synthetic proposal', 'owner': 'Test policy owner', 'source': 'Constructed fixture', 'starts_on': '2020-01-01',
        'definition': {'rule': rule, 'scope': scope, 'severity': 'mandatory'}})['record']


@pytest.mark.parametrize('limit', ['days in a row', 'duties a week'])
def test_what_a_proposal_would_do_to_an_old_draft_is_what_it_does(h, limit):
    rule, code = LIMITS[limit]
    scope, enter, _ = known_entry(h, 'date set')
    rota = worked(h)
    enter()
    proposal = proposed(h, rule, scope)
    [impact] = [row for row in h.get('approver', f"/api/policies/{proposal['id']}/impact")['impact'] if row['workspace_id'] == rota['id']]
    said = sorted((row['code'], str(row['person_id']), row['start'], row['end']) for row in impact['findings'])
    active = h.command('approver', 'policy.activate', {'reason': 'Independent synthetic review'}, proposal['id'], proposal['revision'])['record']
    assert said and said == [(row[0], row[2], *row[4:]) for row in findings(h, rota, {active['id']})] and said[0][0] == code


@pytest.mark.parametrize('moved', [False, True])
def test_a_trial_of_a_rule_counts_only_while_its_lists_stand(h, moved):
    """The trial found nothing. If a holiday is added before the approval, the rule has to be tried again."""
    use_cp_sat(h)
    scope, enter, _ = known_entry(h, 'date set')
    rota = worked(h)
    proposal = proposed(h, LIMITS['days in a row'][0], scope)
    job = h.command('approver', 'job.create', {'workspace_id': rota['id'], 'kind': 'feasibility', 'rule_changes': [
        {'policy_id': proposal['id'], 'expected_revision': proposal['revision']}]}, revision=h.detail(rota)['workspace']['revision'])['job']
    assert process_one(h.app.state.engine, settings=h.settings)
    if moved:
        enter()
    reply = h.command('approver', 'policy.activate', {'reason': 'Independent synthetic review', 'check_job_ids': [job['id']]},
                      proposal['id'], proposal['revision'], status=(200, 409, 422))
    assert (reply.get('error') or {}).get('code') == ('RULE_CHECK_REQUIRED' if moved else None), reply


def test_another_departments_lists_leave_a_waiting_rota_alone(h):
    scope, _, _ = known_entry(h, 'date set')
    h.policy(LIMITS['days in a row'][0], scope)
    rota = worked(h)
    assert [step(h, rota, 'submit'), step(h, rota, 'approve', 'approver')] == ['accepted'] * 2
    second_department(h)
    h.configure('categories', {'name': 'Synthetic elsewhere rank', 'starts_on': '2020-01-01'}, role='separate-admin')
    h.configure('date_sets', {'name': 'Public holidays', 'entries': [{'name': 'Synthetic holiday', 'first_day': HOLIDAY[0],
                                                                      'last_day': HOLIDAY[1]}]}, role='separate-admin')
    assert '_current_safety_scope_inputs' not in h.snapshot(rota)
    assert step(h, rota, 'publish') == 'accepted'


@pytest.mark.parametrize('first', ['the draft', 'today'])
def test_a_kept_strength_is_not_carried_between_the_lists_of_the_draft_and_of_today(h, first):
    """A person's line leaves its strength blank. By the draft's ranks it stands under advice, by today's under a must."""
    from packages.domain.conditions import INHERITED_LEVEL, _inherited_level, active_rules, safety_scope_inputs
    from packages.domain.time import aware
    from .test_rule_catalogue_api import approve, line, propose
    person, rank = h.seed['people'][0], h.configure('categories', {'name': 'Synthetic rank', 'starts_on': '2020-01-01'})['record']['id']
    h.command('coordinator', 'membership.create', {'person_id': person, 'category_id': rank, 'starts_on': '2020-01-01'})
    week = {'max_duties': {'window': 'week'}}
    lines = [line(numbers={'max': {'value': 6, 'level': 'high'}}, settings=week),
             line(numbers={'max': {'value': 6, 'level': 'mandatory'}}, settings=week, who=named('category_ids', rank)['conditions']),
             line(numbers={'max': {'value': 1, 'level': 'mandatory'}}, settings=week, who=named('person_ids', person)['conditions'])]
    record = approve(h, propose(h, 'workload_limit', lines, catalogue_version=2, acknowledged=[row['id'] for row in lines])['record'])
    snapshot = dict(h.snapshot(worked(h, days=(FRIDAY,))))
    [policy] = [row for row in snapshot['policies'] if row['id'] == record['id']]
    next(row for row in policy['definition']['rule']['lines'] if row['id'] == lines[2]['id'])['numbers']['max']['level'] = None
    today = {**snapshot['categories'], rank: {**snapshot['categories'][rank], 'ends_on': None}}
    snapshot.update(categories={**today, rank: {**today[rank], 'ends_on': '2026-01-01'}}, _current_safety_scope_inputs={'categories': today})
    snapshot['policies'] = active_rules([policy], context=snapshot)

    def selectors(node):
        if isinstance(node, dict):
            if node.get('field') == INHERITED_LEVEL:
                yield from node['values']
            for value in node.values():
                yield from selectors(value)
        elif isinstance(node, list):
            for value in node:
                yield from selectors(value)
    asked = sorted({value for copy in snapshot['policies'] for value in selectors(copy['definition']['scope'])})
    duty = snapshot['shifts'][0]
    start, end = aware(duty['start']), aware(duty['end'])

    def answers(which, data):
        data = safety_scope_inputs(data, {'_current_safety_scope': which == 'today'})
        return [_inherited_level(data, value, person, start, end, shift=duty) for value in asked]
    alone = {which: answers(which, {**snapshot, '_line_index_cache': {}, '_person_dates_cache': {}}) for which in ('the draft', 'today')}
    assert asked and alone['the draft'] != alone['today']
    shared = {**snapshot, '_line_index_cache': {}, '_person_dates_cache': {}}
    for which in (first, *({'the draft', 'today'} - {first}), first):
        assert answers(which, shared) == alone[which], which


@pytest.mark.parametrize('change', ['joins', 'leaves'])
@pytest.mark.parametrize('about', ['place tag', 'duty type tag', 'programme tag'])
def test_a_group_of_places_duty_types_or_programmes_reads_as_in_a_new_draft(h, about, change):
    from .test_todays_lists_published import list_entry
    scope, leave, join = list_entry(h, about)
    rules = [h.policy(rule, scope)['id'] for rule in ORDINARY]
    if change == 'joins':
        leave()
    old = worked(h, rota=h.workspace('Old'))
    before = findings(h, old, rules)
    (leave if change == 'leaves' else join)()
    after = findings(h, old, rules)
    assert after == findings(h, worked(h, rota=h.workspace('New')), rules) != before
    codes = {row[0] for row in after if row[3] == 'error'} - {'QUOTA_BELOW_MINIMUM'}
    assert bool(codes) == (change == 'joins'), codes


@pytest.mark.parametrize('about', ['rank', 'skill', 'programme', 'cohort', 'rotation type', 'clinic tag', 'area', 'date set',
                                   'place tag', 'duty type tag', 'programme tag'])
def test_keep_this_draft_hides_no_limit(h, about):
    """The planner refreshes and keeps the draft's lists. Advice follows them; a mandatory limit reads today's all the same."""
    from .test_todays_lists_published import list_entry
    scope, leave, join = list_entry(h, about)
    rules = [h.policy(rule, scope)['id'] for rule in ORDINARY]
    leave()
    old = worked(h, rota=h.workspace('Old'))
    join()
    preview = h.command('coordinator', 'workspace.baseline.refresh.preview', {}, old['id'], h.detail(old)['workspace']['revision'])
    kept = {row['source']: 'keep_draft' for row in preview['changes'] if row.get('keep_available') and not row['safety']}
    assert kept, preview['changes']
    h.command('coordinator', 'workspace.baseline.refresh.apply', {
        'expected_baseline_hash': preview['baseline']['snapshot_hash'], 'expected_comparison_hash': preview['comparison_hash'],
        'decisions': {**dict.fromkeys(preview['conflicts'], 'use_department'), **kept}, 'reason': 'Synthetic: keep this draft'}, old['id'], preview['revision'])
    after = findings(h, old, rules)
    assert after == findings(h, worked(h, rota=h.workspace('New')), rules)
    assert {row[0] for row in after if row[3] == 'error'} >= {'CONSECUTIVE_DAYS', 'MAX_DUTIES'}
    assert 'refused' in step(h, old, 'submit')
