"""A late positive duty cap must survive merging a catalogue with a safety line."""
import json
from copy import deepcopy

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.api.workspace_baselines import _rule_shape
from packages.contracts.schemas import safety_rule
from packages.domain.conditions import active_rules
from packages.domain.cp_sat import generate as cp_sat_generate
from packages.domain.generation import generate as greedy_generate
from packages.domain.solver_provenance import policy_id
from packages.domain.time import aware
from packages.domain.validation import evaluate
from .clock_support import freeze_clock
from .test_assignment_override_reason import payload
from .test_generation_superseded_apply import apply, group, run
from .test_rule_catalogue_api import approve, line, person as person_scope, propose
from .test_rule_catalogue_v2_api import proposed


BACKENDS = ['h', pytest.param('pg', marks=pytest.mark.postgres)]


@pytest.mark.parametrize('backend', BACKENDS)
@pytest.mark.parametrize('amounts', [(2,), (1, 2)], ids=['one_edit', 'two_edits'])
def test_draft_check_keeps_captured_zero_in_mixed_workload_rule(request, backend, monkeypatch, amounts):
    h = request.getfixturevalue(backend)
    freeze_clock(monkeypatch, aware('2026-10-04T00:00:00+02:00'))
    conversion = proposed(h)
    h.command('approver', 'rule.catalogue.activate', {'reason': 'Independent conversion review'},
              conversion['id'], conversion['revision'])
    limited, restricted = h.seed['people'][:2]
    draft = h.shift(h.workspace('Captured mixed zero ceiling'), people=[limited])['workspace']
    draft = h.shift(draft, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00',
                    people=[restricted])['workspace']
    cap = line(who=person_scope(limited), numbers={'max': {'value': 0, 'level': 'mandatory'}},
               settings={'max_duties': {'window': 'week'}})
    keep_off = line(who=person_scope(restricted), numbers={'apply': {}}, settings={'restriction': {}})
    original = approve(h, propose(h, 'workload_limit', [cap, keep_off], catalogue_version=2)['record'])
    draft = h.refresh_draft_baseline(h.detail(draft)['workspace'])

    def check_draft():
        validation = h.lifecycle(h.detail(draft)['workspace'], 'validate')['validation']
        restriction, = [row for row in validation['findings'] if row['code'] == 'RESTRICTION']
        assert (restriction['person_id'], restriction['severity']) == (restricted, 'error')
        caps = [row for row in validation['findings'] if row['code'] == 'MAX_DUTIES']
        assert [(row['person_id'], row['severity'], row['detail']['maximum']) for row in caps] == [
            (limited, 'error', 0)]

    check_draft()
    current = original
    for amount in amounts:
        raised = {**cap, 'numbers': {'max': {'value': amount, 'level': 'mandatory'}}}
        successor = approve(h, propose(h, 'workload_limit', [raised, keep_off], catalogue_version=2,
                                       policy_id=current['id'], revision=current['revision'])['record'])
        assert successor['id'] != current['id']
        current = successor
    check_draft()


@pytest.mark.parametrize('backend', BACKENDS)
@pytest.mark.parametrize(('edits', 'expected'), [([50], 40), ([36, 50], 40), ([32], 32), ([50, 32], 32)])
def test_same_scope_hours_ceiling_uses_the_stricter_captured_or_live_value(request, backend, edits, expected):
    from .unit_seed import fast_shift, fast_workspace

    h = request.getfixturevalue(backend)
    conversion = proposed(h)
    h.command('approver', 'rule.catalogue.activate', {'reason': 'Independent conversion review'},
              conversion['id'], conversion['revision'])
    limited, restricted = h.seed['people'][:2]
    cap = line(who=person_scope(limited), numbers={'max': {'value': 40, 'level': 'mandatory'}},
               settings={'max_hours': {'window': 'week'}})
    keep_off = line(who=person_scope(restricted), numbers={'apply': {}}, settings={'restriction': {}})
    current = approve(h, propose(h, 'workload_limit', [cap, keep_off], catalogue_version=2)['record'])
    captured = fast_workspace(h, 'Synthetic captured forty-hour ceiling')
    for hours in edits:
        changed = {**cap, 'numbers': {'max': {'value': hours, 'level': 'mandatory'}}}
        current = approve(h, propose(h, 'workload_limit', [changed, keep_off], catalogue_version=2,
                                     policy_id=current['id'], revision=current['revision'])['record'])
    fresh = fast_workspace(h, 'Synthetic current ceiling')

    for draft, maximum in ((captured, expected), (fresh, edits[-1])):
        for day in range(5, 10):
            draft = fast_shift(h, draft, f'2026-10-{day:02}T08:00:00+02:00',
                               f'2026-10-{day:02}T16:00:00+02:00', people=[limited])['workspace']
        result = fast_shift(h, draft, '2026-10-10T08:00:00+02:00', '2026-10-10T09:00:00+02:00', people=[])
        data = solver_inputs(h, result['workspace'], limited)
        caps = [copy for copy in active_rules(data) if copy['kind'] == 'max_hours']
        assert [copy['definition']['rule']['hours'] for copy in caps] == [maximum]
        assert len([copy for copy in active_rules(data) if copy['kind'] == 'restriction']) == 1
        findings = [row for row in evaluate(data)['findings'] if row['code'] == 'MAX_HOURS']
        assert [(row['detail']['actual'], row['detail']['maximum']) for row in findings] == (
            [(40, maximum)] if maximum < 40 else [])
        occupied = deepcopy(data)
        target = next(row for row in occupied['shifts'] if row['id'] == result['shift_id'])
        target['participants'] = [{'person_id': limited, 'start': target['start'], 'end': target['end'],
                                  'participation': 'staff'}]
        findings = [row for row in evaluate(occupied)['findings'] if row['code'] == 'MAX_HOURS']
        assert [(row['detail']['actual'], row['detail']['maximum']) for row in findings] == (
            [(41, maximum)] if maximum < 41 else [])
        for generate in (greedy_generate, cp_sat_generate):
            proposal = generate(deepcopy(data), 2)
            assert any(row['shift_id'] == target['id'] for row in proposal['additions']) == (maximum >= 41)


@pytest.mark.parametrize('backend', BACKENDS)
@pytest.mark.parametrize('edit', ['same_where', 'different_where', 'edited_keep_off'])
def test_approved_specific_maximum_in_mixed_rule_applies_to_open_draft(request, backend, monkeypatch, edit):
    h = request.getfixturevalue(backend)
    freeze_clock(monkeypatch, aware('2026-10-04T00:00:00+02:00'))
    conversion = proposed(h)
    h.command('approver', 'rule.catalogue.activate', {'reason': 'Independent conversion review'},
              conversion['id'], conversion['revision'])
    allowed, still_limited, restricted = h.seed['people'][:3]
    draft = h.shift(h.workspace('Captured broad zero ceiling'), people=[allowed])['workspace']
    draft = h.shift(draft, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00',
                    people=[still_limited])['workspace']
    broad = line(numbers={'max': {'value': 0, 'level': 'mandatory'}},
                 settings={'max_duties': {'window': 'week'}})
    keep_off = line(who=person_scope(restricted), numbers={'apply': {}}, settings={'restriction': {}})
    original = approve(h, propose(h, 'workload_limit', [broad, keep_off], catalogue_version=2)['record'])
    draft = h.refresh_draft_baseline(h.detail(draft)['workspace'])

    def capped_people(workspace):
        validation = h.lifecycle(h.detail(workspace)['workspace'], 'validate')['validation']
        return {(row['person_id'], row['severity'], row['detail']['maximum'])
                for row in validation['findings'] if row['code'] == 'MAX_DUTIES'}

    allowed_zero, other_zero = (allowed, 'error', 0), (still_limited, 'error', 0)
    expected = {allowed_zero, other_zero} if edit == 'different_where' else {other_zero}
    assert capped_people(draft) == {allowed_zero, other_zero}
    specific = {**broad, **line(who=person_scope(allowed), numbers={'max': {'value': 2, 'level': 'mandatory'}})}
    if edit == 'different_where':
        specific['weekdays'] = [6]
    if edit == 'edited_keep_off':
        keep_off = {**keep_off, 'weekdays': [6]}
    lines = [broad, keep_off, specific]
    reply = h.client('coordinator').post('/api/rules/catalogue/workload_limit/check', json={
        'catalogue_version': 2, 'lines': lines})
    assert reply.status_code == 200 and reply.json()['issues'] == [], reply.text
    waiting = propose(h, 'workload_limit', lines, catalogue_version=2, policy_id=original['id'],
                      revision=original['revision'], acknowledged=[row['line_id'] for row in reply.json()['overlaps']])['record']
    assert capped_people(draft) == {allowed_zero, other_zero}
    approve(h, waiting)
    assert capped_people(draft) == expected


def mixed_rota(h):
    conversion = proposed(h)
    h.command('approver', 'rule.catalogue.activate', {'reason': 'Independent conversion review'},
              conversion['id'], conversion['revision'])
    person, restricted = h.seed['people'][:2]
    cap = line(numbers={'max': {'value': 5, 'level': 'mandatory'}},
               settings={'max_duties': {'window': 'week'}})
    restriction = line(who=person_scope(restricted), numbers={'apply': {'value': None}},
                       settings={'restriction': {}})
    waiting = h.command('coordinator', 'rule.propose', {
        'catalogue_id': 'workload_limit', 'catalogue_version': 2, 'lines': [cap, restriction],
        'reason': 'Synthetic mixed workload rule'})['record']
    policy = h.command('approver', 'policy.activate', {'reason': 'Independent workload review'},
                       waiting['id'], waiting['revision'])['record']
    assert safety_rule(policy['definition'])
    draft, target = draft_with_duties(h, person)
    return draft, target, person, policy, cap['id']


def draft_with_duties(h, person, *, occupied=False):
    draft = h.workspace('Synthetic mixed duty limits')
    for day in ('04', '05', '06'):
        session = h.shift(draft, f'2026-10-{day}T08:00:00+02:00', f'2026-10-{day}T12:00:00+02:00',
                          people=[] if day == '06' and not occupied else [person])
        draft = session['workspace']
    target = next(shift for shift in h.detail(draft)['shifts'] if shift['id'] == session['shift_id'])
    return draft, target


def revise_cap(h, policy, line_id):
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Policy, policy['id'])
        revised = deepcopy(row.definition)
        maximum = next(line['numbers']['max'] for line in revised['rule']['lines'] if line['id'] == line_id)
        maximum['value'] = 2
        assert _rule_shape({'definition': row.definition}, 'catalogue') == _rule_shape(
            {'definition': revised}, 'catalogue')
        row.definition = revised
        row.revision += 1
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1


def update_placement(h, draft, target, people):
    value = payload(h, draft, target, start=target['start'], end=target['end'], people=people)
    return h.command('coordinator', 'shift.update', value, revision=draft['revision'])['workspace']


def cap_findings(findings, person):
    return [row for row in findings if row['code'] == 'MAX_DUTIES' and row['person_id'] == person]


def assert_cap_finding(findings, person):
    finding, = cap_findings(findings, person)
    assert finding['severity'] == 'error' and finding['detail']['maximum'] == 2


def solver_inputs(h, draft, person):
    data = h.snapshot(draft)
    data['people'] = {person: data['people'][person]}
    data['planning_population'] = {shift['id']: [person] for shift in data['shifts']}
    return data


def assert_apply_refusal(receipt, person):
    assert receipt['status'] == 'unresolved' and receipt['addition_indexes'] == []
    assert_cap_finding([row for placement in receipt['conflicting_placements'] for row in placement['findings']], person)


@pytest.mark.parametrize('backend', BACKENDS)
@pytest.mark.parametrize('path', ['check', 'greedy', 'cp_sat', 'apply'])
def test_late_positive_cap_in_mixed_safety_rule_binds_each_path(request, backend, path):
    h = request.getfixturevalue(backend)
    draft, target, person, policy, line_id = mixed_rota(h)
    job = run(h, draft, sessions=[target['id']], population=group(person)) if path == 'apply' else None
    if path == 'check':
        draft = update_placement(h, draft, target, [person])
    revise_cap(h, policy, line_id)

    if path == 'check':
        assert_cap_finding(h.lifecycle(draft, 'validate')['validation']['findings'], person)
        data = h.snapshot(draft)
        session = next(shift for shift in data['shifts'] if shift['id'] == target['id'])
        restricted = h.seed['people'][1]
        session['participants'].append({**session['participants'][0], 'person_id': restricted})
        findings = evaluate(data)['findings']
        assert_cap_finding(findings, person)
        restriction, = [row for row in findings if row['code'] == 'RESTRICTION' and row['person_id'] == restricted]
        assert restriction['rule_id'] == policy['id'] and restriction['severity'] == 'error'
    elif path == 'apply':
        before = h.snapshot(draft)
        assert_apply_refusal(apply(h, draft, job)['reconciliation'], person)
        assert h.snapshot(draft) == before
    else:
        data = solver_inputs(h, draft, person)
        generate = greedy_generate if path == 'greedy' else cp_sat_generate
        result = generate(deepcopy(data), 2)
        assert result['additions'] == result['removals'] == []
        if path == 'cp_sat':
            models = []
            prepared = generate(data, 2, feasibility_only=True, _on_model=models.append)
            assert prepared['status'] == 'model_ready'
            model, = models
            revised_ids = {row['id'] for row in data['policies']
                           if row.get('_source_policy_id', row['id']) == policy['id']
                           and row['revision'] == policy['revision'] + 1}
            constraints = [constraint for constraint in model.proto.constraints
                           if policy_id(constraint.name) in revised_ids
                           and json.loads(constraint.name.removeprefix('policy:'))['line_id'] == line_id]
            assert len(constraints) == 1


@pytest.mark.parametrize('backend', BACKENDS)
@pytest.mark.parametrize('late', [False, True], ids=['unchanged', 'tightened'])
def test_mixed_safety_cap_stays_consistent_across_check_generation_and_apply(request, backend, late):
    h = request.getfixturevalue(backend)
    draft, target, person, policy, line_id = mixed_rota(h)
    occupied, _ = draft_with_duties(h, person, occupied=True)
    job = run(h, draft, sessions=[target['id']], population=group(person))
    if late:
        revise_cap(h, policy, line_id)

    findings = h.lifecycle(occupied, 'validate')['validation']['findings']
    if late:
        assert_cap_finding(findings, person)
    else:
        assert cap_findings(findings, person) == []

    data = solver_inputs(h, draft, person)
    result = cp_sat_generate(data, 2)
    assert result['removals'] == []
    expected = [] if late else [(target['id'], person)]
    assert [(row['shift_id'], row['participant']['person_id']) for row in result['additions']] == expected

    receipt = apply(h, draft, job)['reconciliation']
    if late:
        assert_apply_refusal(receipt, person)
    else:
        assert receipt['status'] == 'applied' and receipt['addition_indexes'] == [0]


@pytest.mark.parametrize('backend', BACKENDS)
@pytest.mark.parametrize('change,expected', [
    ('removed', (50, 40, 40)), ('added', (60, 40, 40)),
    ('moved', (50, 60, 40)), ('different_where', (40, 40, 40)),
])
def test_draft_hours_follow_effective_personal_precedence(request, backend, change, expected):
    from packages.domain.conditions import scope_applies
    from .test_draft_rule_conversion import convert, snapshot

    h = request.getfixturevalue(backend)
    convert(h, 2)
    first, second, third = h.seed['people'][:3]
    settings = {'max_hours': {'window': 'week'}}
    broad = line(numbers={'max': {'value': 40}}, settings=settings)
    specific = line(who=person_scope(first), numbers={'max': {'value': 60}}, settings=settings)

    def approved(lines, prior=None):
        response = h.client('coordinator').post('/api/rules/catalogue/workload_limit/check', json={
            'catalogue_version': 2, 'lines': lines})
        assert response.status_code == 200 and not response.json()['issues'], response.text
        previous = {'policy_id': prior['id'], 'revision': prior['revision']} if prior else {}
        return approve(h, propose(h, 'workload_limit', lines, catalogue_version=2, **previous,
                                   acknowledged=[row['line_id'] for row in response.json()['overlaps']])['record'])

    original = approved([broad, specific] if change in ('removed', 'moved') else [broad])
    draft = h.workspace('Captured personal precedence')
    live = [{**broad, 'numbers': {'max': {'value': 50}}}]
    if change != 'removed':
        if change == 'moved':
            specific['who'] = person_scope(second)
        if change == 'different_where':
            specific['weekdays'] = [6]
        live.append(specific)
    approved(live, original)
    start = aware('2026-10-04T08:00:00+02:00')
    end = aware('2026-10-04T12:00:00+02:00')
    for review in (False, True):
        data = snapshot(h, draft, current_mandatory=review)
        caps = [row['definition'] for row in active_rules(data) if row['kind'] == 'max_hours']
        assert tuple(min(cap['rule']['hours'] for cap in caps
                         if scope_applies(data, cap['scope'], person, None, start, end))
                     for person in (first, second, third)) == expected
