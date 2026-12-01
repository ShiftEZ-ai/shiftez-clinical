"""Advisory quota apply limits use the approved line and fail closed."""
from copy import deepcopy
from datetime import datetime

import pytest

from apps.api.services import planning
from packages.domain.quotas import allocation_quality_limits, allocation_quality_receipt
from packages.domain.validation import evaluate
from .clock_support import freeze_clock
from .governance_support import retire_rule
from .test_generation_apply_scale import completed_proposal
from .test_rule_catalogue_api import approve, entry, line, person, propose


def target(h, maximum, *, previous=None):
    fields = {'who': person(h.seed['people'][0]), 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
              'numbers': {'target': {'value': 1, 'level': 'medium'}}}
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


def pending_apply(h):
    workspace = h.shift(h.workspace(), people=[])['workspace']
    [shift] = h.snapshot(workspace)['shifts']
    addition = {'shift_id': shift['id'], 'participant': {
        'person_id': h.seed['people'][0], 'start': shift['start'], 'end': shift['end']}}
    job = completed_proposal(h, workspace, [addition])
    return workspace, {'workspace_id': workspace['id'], 'job_id': job['id'], 'reason': 'Apply reviewed suggestions'}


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
