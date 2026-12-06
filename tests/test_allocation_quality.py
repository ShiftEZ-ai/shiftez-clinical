"""Advisory quota apply limits use the approved line and fail closed."""
from copy import deepcopy
from datetime import datetime

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import planning
from packages.domain.generation_scope import union_population
from packages.domain.proposal_reconciliation import overlay
from packages.domain.quotas import allocation_quality_limits, allocation_quality_receipt
from packages.domain.validation import evaluate
from .clock_support import freeze_clock
from .governance_support import retire_rule
from .test_generation_apply_scale import completed_proposal
from .test_generation_population import apply as apply_population, scope
from .test_rule_catalogue_api import approve, entry, line, person, propose


def target(h, maximum, *, previous=None, **changes):
    fields = {'who': person(h.seed['people'][0]), 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
              'numbers': {'target': {'value': 1, 'level': 'medium'}}, **changes}
    if maximum != 'omitted':
        fields['apply_max_deficit'] = maximum
    if previous is None:
        return propose(h, 'duties_per_period', [line(**fields)])['record']
    ident = previous['definition']['rule']['lines'][0]['id']
    return propose(h, 'duties_per_period', [{'id': ident, **fields}],
                   policy_id=previous['id'], revision=previous['revision'])['record']


@pytest.fixture
def quota(h, monkeypatch):
    freeze_clock(monkeypatch, datetime.fromisoformat('2026-10-01T09:00:00+00:00'))
    return approve(h, target(h, 1))


@pytest.mark.parametrize('catalogue_id,numbers,maximum,message', [
    ('allocation_order', {'session_priority': {'value': 1, 'level': 'medium'}}, 2, 'shared round count'),
    ('people_per_session', {'target': {'value': 1, 'level': 'medium'}}, 1, 'person and period count'),
    ('duties_per_period', {'min': {'value': 1, 'level': 'mandatory'}}, 1, 'must be advisory'),
    ('duties_per_period', {'target': {'level': 'medium'}}, 1, 'person and period count'),
    ('duties_per_period', {'target': {'value': 1, 'level': 'medium'}}, -1, 'greater than or equal to 0'),
    ('duties_per_period', {'target': {'value': 1, 'level': 'medium'}}, True, 'valid number'),
    ('duties_per_period', {'target': {'value': 1, 'level': 'medium'}}, '1', 'valid number'),
])
def test_api_rejects_limits_without_an_advisory_shared_count(h, catalogue_id, numbers, maximum, message):
    rejected = propose(h, catalogue_id, [line(numbers=numbers, apply_max_deficit=maximum)], status=422)
    assert message in str(rejected['error'])
    assert entry(h, catalogue_id)['proposed'] is None


def test_api_adds_limit_to_an_approved_line_without_one(h, monkeypatch):
    freeze_clock(monkeypatch, datetime.fromisoformat('2026-10-01T09:00:00+00:00'))
    original = approve(h, target(h, 'omitted'))
    [original_line] = original['definition']['rule']['lines']
    assert 'apply_max_deficit' not in original_line

    pending = target(h, 0, previous=original)
    assert pending['status'] == 'proposed'
    assert pending['definition']['rule']['lines'][0]['apply_max_deficit'] == 0
    activated = approve(h, pending)
    assert activated['status'] == 'active'
    assert entry(h, 'duties_per_period')['rule']['id'] == activated['id']

    versions = h.get('coordinator', '/api/rules/catalogue/duties_per_period/history')['policies']
    version = next(row for row in versions if row['id'] == activated['id'])
    assert version['revision'] == activated['revision']
    [saved_line] = version['definition']['rule']['lines']
    assert saved_line['id'] == original_line['id']
    assert saved_line['apply_max_deficit'] == 0


def test_resumed_proposal_keeps_its_quota_measurement(h, quota):
    from packages.domain import cp_sat, solver_resume
    from .test_solver_search_budget import store_checkpoints

    data = h.snapshot(h.shift(h.workspace(), people=[])['workspace'])
    saved = []
    first = cp_sat.generate(data, 3, deterministic=True, checkpoint=store_checkpoints(saved))
    assert first['status'] == 'candidate_feasible', first
    limits = allocation_quality_limits(data)
    quality = allocation_quality_receipt(limits, first['validation']['quota_report'])
    assert [(row['policy_id'], row['decision']) for row in quality] == [(quota['id'], 'passed')]

    resumed = cp_sat.generate(data, 3, deterministic=True, resume_state=solver_resume.compress_state(saved[0]))
    assert resumed['status'] == first['status'] and resumed['preparation_reused'], resumed
    assert allocation_quality_receipt(limits, resumed['validation']['quota_report']) == quality


def test_limit_versions_and_undo_preserve_the_approved_value(h, quota):
    def maximum(policy):
        return policy['definition']['rule']['lines'][0]['apply_max_deficit']

    pending = target(h, 0, previous=quota)
    assert maximum(pending) == 0
    assert maximum(entry(h, 'duties_per_period')['rule']) == 1
    approved = approve(h, pending)
    assert maximum(approved) == 0

    retired = retire_rule(h, approved, 'Undo the approved apply limit')
    assert retired['record']['status'] == 'retired'
    restored = entry(h, 'duties_per_period')['rule']
    if restored is None:
        history = h.get('coordinator', '/api/rules/catalogue/duties_per_period/history')['policies']
        prior = next(row for row in history if row['id'] == quota['id'])
        restored = h.command('approver', 'policy.restore', {'reason': 'Undo the approved apply limit'},
                             prior['id'], prior['revision'])['record']
    assert restored['id'] == quota['id'] and maximum(restored) == 1

    omitted = approve(h, target(h, 'omitted', previous=restored))
    assert maximum(omitted) == 1
    cleared = approve(h, target(h, None, previous=omitted))
    assert 'apply_max_deficit' not in cleared['definition']['rule']['lines'][0]


def test_limit_uses_the_worst_person_and_counting_window(h, quota):
    workspace = h.shift(h.workspace())['workspace']
    data = h.snapshot(workspace)
    policy = next(row for row in data['policies'] if row['id'] == quota['id'])
    [configured] = policy['definition']['rule']['lines']
    configured.update(who={'conditions': [{'field': 'person_ids', 'values': h.seed['people'][:2]}]},
                      ends_on='2026-10-06', apply_max_deficit=0.5,
                      settings={'block_quota': {'window_alignment': 'fixed', 'window_days': 1}})
    original = deepcopy(data)
    report = evaluate(data)['quota_report']
    rows = [row for row in report['rows'] if row['policy_id'] == quota['id']]
    assert len({row['person_id'] for row in rows}) == len({row['starts_on'] for row in rows}) == 2
    assert {row['actual'] for row in rows} == {0, 1}
    [receipt] = allocation_quality_receipt(allocation_quality_limits(data), report)
    assert receipt['decision'] == 'over_limit'
    assert receipt['worst_deficit'] == 1
    assert data == original


def test_conversion_keeps_named_apply_limits_on_rule_lines(h, quota):
    from packages.domain.rule_catalogue_migration import after_snapshot, plan_v2

    workspace = h.shift(h.workspace())['workspace']
    data = h.snapshot(workspace)
    data = {**data, 'policies': [row for row in data['policies'] if row['id'] == quota['id']]}
    plan = plan_v2(data['policies'], department_id=workspace['department_id'])
    assert not plan['blocked'] and not plan['scheduling_facts']
    converted = after_snapshot(data, plan)
    limits = allocation_quality_limits(data)
    assert allocation_quality_limits(converted) == limits
    assert allocation_quality_receipt(limits, evaluate(converted)['quota_report']) == (
        allocation_quality_receipt(limits, evaluate(data)['quota_report']))


def pending_apply(h, *, person_index=0, **options):
    workspace = h.shift(h.workspace(), people=[])['workspace']
    [shift] = h.snapshot(workspace)['shifts']
    addition = {'shift_id': shift['id'], 'participant': {
        'person_id': h.seed['people'][person_index], 'start': shift['start'], 'end': shift['end']}}
    job = completed_proposal(h, workspace, [addition], **options)
    return workspace, {'workspace_id': workspace['id'], 'job_id': job['id'], 'reason': 'Apply reviewed suggestions'}


def test_kept_limit_reports_the_number_strength_when_it_becomes_mandatory(h, quota):
    [saved] = quota['definition']['rule']['lines']
    changed = {**saved, 'numbers': {'min': {'value': 1, 'level': 'mandatory'}}}
    changed.pop('apply_max_deficit')
    rejected = propose(h, 'duties_per_period', [changed], status=422,
                       policy_id=quota['id'], revision=quota['revision'])
    assert any(row['field'].endswith('lines.0.numbers.min.level') and 'Clear the limit' in row['message']
               for row in rejected['error']['details'])
    assert entry(h, 'duties_per_period')['proposed'] is None

    proposed = propose(h, 'duties_per_period', [{**changed, 'apply_max_deficit': None}],
                       policy_id=quota['id'], revision=quota['revision'])['record']
    [updated] = proposed['definition']['rule']['lines']
    assert 'apply_max_deficit' not in updated
    assert updated['numbers']['min']['level'] == 'mandatory'


def record_leave(h, person_id, *, end='2026-10-11T00:00:00+03:00'):
    return h.command('coordinator', 'availability.record', {
        'person_id': person_id, 'kind': 'recorded_leave', 'start': '2026-10-04T00:00:00+03:00',
        'end': end, 'private_reason': 'Synthetic leave for quota review'})


@pytest.fixture(params=['outside_population', 'no_duty_in_window', 'no_membership', 'whole_window_leave'])
def without_counted_duties(h, monkeypatch, request):
    freeze_clock(monkeypatch, datetime.fromisoformat('2026-10-01T09:00:00+00:00'))
    case = request.param
    bound = {'ends_on': '2026-10-05', 'weekdays': [2]} if case == 'no_duty_in_window' else {}
    target_policy = approve(h, target(h, 0, **bound))
    pid, other = h.seed['people'][:2]
    if case == 'whole_window_leave':
        record_leave(h, pid)
    if case == 'no_membership':
        with transaction(h.app.state.engine) as db:
            membership = db.scalars(select(m.Membership).where(m.Membership.person_id == pid)).one()
            membership_id, revision = membership.id, membership.revision
        h.command('coordinator', 'membership.end', {'ends_on': '2026-10-03', 'reason': 'Synthetic rank period ended'},
                  membership_id, revision)
    options = {'generation_scope': scope('person_ids', other)} if case == 'outside_population' else {}
    workspace, payload = pending_apply(h, person_index=1, **options)
    return case, target_policy, workspace, payload


def test_resolved_quota_without_counted_duties_passes_in_domain(h, without_counted_duties):
    case, policy, workspace, _ = without_counted_duties
    data = h.snapshot(workspace)
    if case == 'outside_population':
        data['applied_planning_population'] = [h.seed['people'][1]]
    report = evaluate(data)['quota_report']
    assert report['complete'] is True
    [quality] = allocation_quality_receipt(allocation_quality_limits(data), report)
    assert quality['policy_id'] == policy['id']
    assert quality['decision'] == 'passed' and quality['worst_deficit'] == 0
    count_rows = [row for row in report['rows'] if row['policy_id'] == policy['id']]
    if case == 'whole_window_leave':
        assert all(row['actual'] == row['amount'] == 0 for row in count_rows)
    else:
        assert quality['worst_row'] is None and count_rows == []


def test_resolved_quota_without_counted_duties_allows_another_assignment(h, without_counted_duties):
    _, policy, workspace, payload = without_counted_duties
    applied = h.command('coordinator', 'generation.apply', payload, revision=workspace['revision'])
    receipt = applied['reconciliation']
    assert receipt['status'] == 'applied' and receipt['addition_indexes'] == [0]
    [quality] = receipt['allocation_quality']
    assert quality['policy_id'] == policy['id']
    assert quality['decision'] == 'passed' and quality['worst_deficit'] == 0
    [shift] = h.snapshot(workspace)['shifts']
    assert [p['person_id'] for p in shift['participants']] == [h.seed['people'][1]]


@pytest.mark.parametrize('status,limit', [('content_conflict', 0), ('unresolved', 0), ('unresolved', 1)])
def test_apply_keeps_the_reconciliation_reason_when_no_changes_fit(h, monkeypatch, status, limit):
    freeze_clock(monkeypatch, datetime.fromisoformat('2026-10-01T09:00:00+00:00'))
    approve(h, target(h, limit))
    workspace, payload = pending_apply(h)
    if status == 'content_conflict':
        [original] = h.snapshot(workspace)['shifts']
        workspace = h.command('coordinator', 'shift.update', {
            'workspace_id': workspace['id'], 'shift_id': original['id'],
            **{key: original[key] for key in ('assignment_type_id', 'location_id', 'service_ids', 'attributes')},
            'start': '2026-10-08T08:00:00+03:00', 'end': '2026-10-08T12:00:00+03:00', 'participants': []},
            revision=workspace['revision'])['workspace']
    else:
        record_leave(h, h.seed['people'][0], end='2026-10-05T00:00:00+03:00')
        workspace = h.detail(workspace)['workspace']
    before = h.snapshot(workspace)
    limits = allocation_quality_limits(before)
    [quality] = allocation_quality_receipt(limits, evaluate(before)['quota_report'])
    assert quality['decision'] == ('passed' if limit else 'over_limit')
    if limit:
        [session] = before['shifts']
        candidate = overlay(before, {'additions': [{'shift_id': session['id'], 'participant': {
            'person_id': h.seed['people'][0], 'start': session['start'], 'end': session['end']}}]}, [0], [])
        validation = evaluate(candidate)
        [candidate_quality] = allocation_quality_receipt(limits, validation['quota_report'])
        assert not validation['valid'] and candidate_quality['decision'] == 'passed'
    applied = h.command('coordinator', 'generation.apply', payload, revision=workspace['revision'])
    receipt = applied['reconciliation']
    assert applied['proposal_retained'] and receipt['status'] == status
    assert receipt['addition_indexes'] == receipt['removal_indexes'] == []
    assert 'allocation_quality' not in receipt
    if status == 'unresolved':
        assert any(f['code'] == 'UNAVAILABLE' for c in receipt['conflicting_placements'] for f in c['findings'])
    else:
        assert [c['code'] for c in receipt['conflicting_placements']] == ['CONTENT_CONFLICT']
    assert h.snapshot(workspace) == before


def test_apply_can_reduce_a_deficit_that_stays_over_the_limit(h, monkeypatch):
    freeze_clock(monkeypatch, datetime.fromisoformat('2026-10-01T09:00:00+00:00'))
    approve(h, target(h, 0, numbers={'target': {'value': 3, 'level': 'medium'}}))
    workspace, payload = pending_apply(h)
    before = h.snapshot(workspace)
    limits = allocation_quality_limits(before)
    [previous] = allocation_quality_receipt(limits, evaluate(before)['quota_report'])
    assert previous['decision'] == 'over_limit' and previous['worst_deficit'] == 3
    applied = h.command('coordinator', 'generation.apply', payload, revision=workspace['revision'])
    receipt = applied['reconciliation']
    assert receipt['status'] == 'applied' and receipt['addition_indexes'] == [0]
    [quality] = receipt['allocation_quality']
    assert quality['decision'] == 'passed' and quality['worst_deficit'] == 2


@pytest.fixture(params=['improving', 'worsening'])
def later_quota_pass(h, monkeypatch, request):
    freeze_clock(monkeypatch, datetime.fromisoformat('2026-10-01T09:00:00+00:00'))
    approve(h, target(h, 0, numbers={'target': {'value': 3, 'level': 'medium'}}))
    counted, other = h.seed['people'][:2]
    typ = h.configure('assignment_types', {'name': 'Quota review session', 'starts_on': '2026-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 2}]}})['record']
    workspace = h.shift(h.workspace(), typ=typ['id'], people=[counted, other])['workspace']
    workspace = h.shift(workspace, '2026-10-05T08:00:00+03:00', '2026-10-05T12:00:00+03:00',
                        typ=typ['id'], people=[])['workspace']
    day_one, day_two = sorted(h.snapshot(workspace)['shifts'], key=lambda shift: shift['start'])
    first = completed_proposal(h, workspace, [{'shift_id': day_two['id'], 'participant': {
        'person_id': other, 'start': day_two['start'], 'end': day_two['end']}}],
        generation_scope=scope('person_ids', other))
    applied = apply_population(h, workspace, first)
    assert applied['reconciliation']['status'] == 'applied'
    workspace = applied['workspace']
    assert h.snapshot(workspace)['applied_planning_population'] == [other]

    generation_scope = scope('person_ids', counted, protection='rebalance_selected')
    if request.param == 'improving':
        additions = [{'shift_id': day_two['id'], 'participant': {
            'person_id': counted, 'start': day_two['start'], 'end': day_two['end']}}]
        return workspace, generation_scope, additions, [], 1
    old = next(row for row in day_one['participants'] if row['person_id'] == counted)
    removals = [{'shift_id': day_one['id'], 'assignment_id': old['id'], 'person_id': counted}]
    return workspace, generation_scope, [], removals, 3


def test_later_scoped_pass_compares_quota_deficits_over_its_expanded_audience(h, later_quota_pass):
    workspace, generation_scope, additions, removals, expected_deficit = later_quota_pass
    current = h.snapshot(workspace)
    limits = allocation_quality_limits(current)
    [old_audience] = allocation_quality_receipt(limits, evaluate(current)['quota_report'])
    assert old_audience['worst_deficit'] == 0
    population = union_population(current, [{'generation_scope': generation_scope}])
    before = {**current, 'applied_planning_population': population}
    candidate = overlay(before, {'additions': additions, 'removals': removals},
                        range(len(additions)), range(len(removals)))
    baseline = evaluate(before)['quota_report']
    [previous] = allocation_quality_receipt(limits, baseline)
    assert previous['worst_deficit'] == 2
    check = evaluate(candidate)
    assert check['valid']
    [quality] = allocation_quality_receipt(limits, check['quota_report'], baseline_report=baseline)
    assert quality['worst_deficit'] == expected_deficit
    assert quality['decision'] == ('passed' if additions else 'over_limit')


def test_apply_of_later_scoped_pass_admits_improvement_and_holds_worsening(h, later_quota_pass):
    workspace, generation_scope, additions, removals, expected_deficit = later_quota_pass
    job = completed_proposal(h, workspace, additions, removals, generation_scope=generation_scope,
                             generation_options={'mode': 'rebalance'})
    before = h.snapshot(workspace)
    applied = apply_population(h, workspace, job)
    receipt = applied['reconciliation']
    [quality] = receipt['allocation_quality']
    assert quality['worst_deficit'] == expected_deficit
    assert quality['decision'] == ('passed' if additions else 'over_limit')
    if additions:
        assert receipt['status'] == 'applied' and receipt['addition_indexes'] == [0]
        after = h.snapshot(workspace)
        assert after['applied_planning_population'] == sorted(h.seed['people'][:2])
        shift = next(row for row in after['shifts'] if row['id'] == additions[0]['shift_id'])
        assert {row['person_id'] for row in shift['participants']} == set(h.seed['people'][:2])
    else:
        assert receipt['status'] == 'allocation_quality_held' and applied['proposal_retained']
        assert receipt['addition_indexes'] == receipt['removal_indexes'] == []
        assert h.snapshot(workspace) == before


def test_removal_only_can_fix_a_mandatory_problem_without_worsening_the_quota(h, monkeypatch):
    freeze_clock(monkeypatch, datetime.fromisoformat('2026-10-01T09:00:00+00:00'))
    approve(h, target(h, 0))
    other = h.seed['people'][1]
    workspace = h.shift(h.workspace(), people=[other])['workspace']
    record_leave(h, other, end='2026-10-05T00:00:00+03:00')
    workspace = h.detail(workspace)['workspace']
    before = h.snapshot(workspace)
    check = evaluate(before)
    assert any(row['code'] == 'UNAVAILABLE' and row['severity'] == 'error' for row in check['findings'])
    [previous] = allocation_quality_receipt(allocation_quality_limits(before), check['quota_report'])
    assert previous['decision'] == 'over_limit' and previous['worst_deficit'] == 1
    [shift] = before['shifts']
    [old] = shift['participants']
    job = completed_proposal(h, workspace, [], [{'shift_id': shift['id'], 'assignment_id': old['id'], 'person_id': other}])
    applied = h.command('coordinator', 'generation.apply', {
        'workspace_id': workspace['id'], 'job_id': job['id'], 'reason': 'Remove an unavailable assignment'},
        revision=workspace['revision'])
    receipt = applied['reconciliation']
    assert receipt['status'] == 'applied' and receipt['removal_indexes'] == [0]
    assert receipt['allocation_quality'] == [{**previous, 'decision': 'passed'}]
    after = h.snapshot(workspace)
    assert all(row['code'] != 'UNAVAILABLE' for row in evaluate(after)['findings'])
    assert not after['shifts'][0]['participants']


def test_missing_measurement_holds_an_otherwise_applicable_proposal(h, quota, monkeypatch):
    workspace, payload = pending_apply(h)
    before = h.snapshot(workspace)
    limits = allocation_quality_limits(before)
    incomplete = {**before, 'quota_context': {**before['quota_context'], 'complete': False}}
    [receipt] = allocation_quality_receipt(limits, evaluate(incomplete)['quota_report'])
    assert receipt['decision'] == 'missing_measurement'
    assert receipt['apply_max_deficit'] == 1
    assert receipt['worst_deficit'] is receipt['worst_row'] is None
    assert h.snapshot(workspace) == before

    original = planning.evaluate

    def without_measurement(*args, **kwargs):
        return {key: value for key, value in original(*args, **kwargs).items() if key != 'quota_report'}

    monkeypatch.setattr(planning, 'evaluate', without_measurement)
    result = h.command('coordinator', 'generation.apply', payload, revision=workspace['revision'])
    assert result['reconciliation']['status'] == 'allocation_quality_held'
    assert result['reconciliation']['allocation_quality'] == [receipt]
    assert result['proposal_retained']
    assert h.snapshot(workspace) == before


def test_stale_approved_limit_cannot_apply_a_frozen_proposal(h, quota):
    workspace, payload = pending_apply(h)
    approve(h, target(h, 0, previous=quota))
    workspace = h.refresh_draft_baseline(h.detail(workspace)['workspace'])
    before = deepcopy(h.snapshot(workspace))
    result = h.command('coordinator', 'generation.apply', payload, revision=workspace['revision'])
    receipt = result['reconciliation']
    assert receipt['status'] == 'revalidation_required'
    assert receipt['addition_indexes'] == receipt['removal_indexes'] == []
    assert 'allocation_quality' not in receipt
    assert h.snapshot(workspace) == before
