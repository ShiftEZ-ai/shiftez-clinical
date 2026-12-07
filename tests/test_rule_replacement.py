"""Activation replaces compatible copies and defers any weaker optional safety retirement."""
import pytest

from .governance_support import identity


def scoped_rest_proposal(h):
    return h.command('coordinator', 'policy.create', {
        'name': 'Scoped rest standard', 'owner': 'Rule coordinator', 'source': 'Review rest requirements',
        'starts_on': '2020-01-01',
        'definition': {'scope': {'person_ids': [h.seed['people'][0]]},
                       'rule': {'kind': 'min_rest', 'hours': 12}}})['record']


def test_activation_retires_the_copies_it_replaces(h):
    old = [h.policy({'kind': 'min_rest', 'hours': 10}) for _ in range(2)]
    other = h.policy({'kind': 'max_consecutive_days', 'maximum': 5})
    new = h.command('coordinator', 'policy.create', {'name': 'Rest · rebuilt', 'owner': 'Dept', 'source': 'Rebuilt rule', 'starts_on': '2020-01-01',
        'definition': {'severity': 'mandatory', 'exception_allowed': False, 'scope': {}, 'rule': {'kind': 'min_rest', 'hours': 11}}})['record']
    # A different rule type cannot be swept away by mistake.
    h.command('approver', 'policy.activate', {'reason': 'Replace', 'replaces_ids': [other['id']]}, new['id'], new['revision'], status=422)
    h.command('approver', 'policy.activate', {'reason': 'Replace weekly copies', 'replaces_ids': [o['id'] for o in old]}, new['id'], new['revision'])
    status = {p['id']: p['status'] for p in [p for state in ('active', 'proposed', 'retired')
        for p in h.get('coordinator', '/api/policies?status=' + state)['policies']]}
    assert status[new['id']] == 'active' and all(status[o['id']] == 'retired' for o in old) and status[other['id']] == 'active'


@pytest.mark.parametrize('already_waiting', [False, True])
def test_narrower_activation_keeps_wider_safety_until_retirement_is_approved(h, already_waiting):
    wide = h.policy({'kind': 'min_rest', 'hours': 11})
    narrow = scoped_rest_proposal(h)
    reviewer = 'second_retirement_reviewer'
    reviewer_id = identity(h, reviewer, ['approver'])
    reason = {'reason': 'Independent rest review'}
    if already_waiting:
        first = h.command(reviewer, 'policy.retire', reason, wide['id'], wide['revision'])
        assert first['approval']['approved_by'] == [reviewer_id]

    activated = h.command('approver', 'policy.activate', {**reason, 'replaces_ids': [wide['id']]},
                          narrow['id'], narrow['revision'])
    assert activated['record']['status'] == 'active' and not activated['replaced']
    [waiting] = activated['pending_retirements']
    assert waiting['record'] == wide
    assert waiting['approval']['approvals_required'] == 2 and waiting['approval']['approvals_received'] == 1
    assert not waiting['approval']['complete']
    first_reviewer = reviewer if already_waiting else 'approver'
    second_reviewer = 'approver' if already_waiting else reviewer
    assert waiting['approval']['approved_by'] == [h.seed['identities'][first_reviewer]]
    active = h.get('approver', '/api/policies?status=active')['policies']
    assert {wide['id'], narrow['id']} <= {p['id'] for p in active}
    duplicate = h.command(first_reviewer, 'policy.retire', reason, wide['id'], wide['revision'], status=409)
    assert duplicate['error']['code'] == 'DUPLICATE_REVIEWER'
    retired = h.command(second_reviewer, 'policy.retire', reason, wide['id'], wide['revision'])
    assert retired['record']['status'] == 'retired' and retired['approval']['complete']
    assert set(retired['approval']['approved_by']) == {reviewer_id, h.seed['identities']['approver']}


@pytest.mark.parametrize('kind', ['policy.activate', 'policy.activate_many', 'bulk.apply'])
def test_activation_undo_withdraws_each_deferred_retirement_vote(h, kind):
    wider = [h.policy({'kind': 'min_rest', 'hours': hours}) for hours in (10, 11)]
    narrow = scoped_rest_proposal(h)
    reason = {'reason': 'Independent rest review'}
    decision = {**reason, 'replaces_ids': [row['id'] for row in wider]}
    if kind == 'policy.activate_many':
        activated = result = h.command('approver', kind, {**decision, 'items': [
            {'policy_id': narrow['id'], 'expected_revision': narrow['revision']}]})
    elif kind == 'bulk.apply':
        activated = h.command('approver', kind, {**reason, 'item_kind': 'policy.activate', 'items': [
            {'target_id': narrow['id'], 'expected_revision': narrow['revision'], 'payload': decision}]})
        result = activated['items'][0]['results'][0]
    else:
        activated = result = h.command('approver', kind, decision, narrow['id'], narrow['revision'])
    assert len(result['pending_retirements']) == len(wider)
    reviewer = 'second_retirement_reviewer'
    reviewer_id = identity(h, reviewer, ['approver'])

    undo = activated['undo']
    pending = h.command('approver', **undo)
    assert pending['items'][0]['result'] == 'waiting'
    assert pending['items'][0]['record'] == result['records'][0]
    completed = h.command(reviewer, **undo, key='complete-activation-undo')
    assert completed['items'][0]['record']['status'] == 'retired'
    assert h.command(reviewer, **undo, key='complete-activation-undo') == completed

    for row in wider:
        retirement = h.command(reviewer, 'policy.retire', reason, row['id'], row['revision'])
        assert retirement['record'] == row
        assert retirement['approval']['approved_by'] == [reviewer_id]
        assert not retirement['approval']['complete']
        events = h.get('auditor', f"/api/audit?target_id={row['id']}")['events']
        [withdrawal] = [event for event in events if event['action'] == 'policy.withdraw_approval']
        assert withdrawal['actor_id'] == reviewer_id
        assert withdrawal['detail']['activation_receipt_id'] == activated['receipt_id']


@pytest.mark.parametrize('case', ['preexisting', 'withdrawn', 'revoted', 'pending', 'applied'])
def test_activation_undo_leaves_other_retirement_decisions_intact(h, case):
    from .test_policy_transition_approvals import settings

    wide = h.policy({'kind': 'min_rest', 'hours': 11})
    narrow = scoped_rest_proposal(h)
    activator = h.seed['identities']['approver']
    second = identity(h, 'second_approver', ['approver'])
    third = identity(h, 'third_approver', ['approver'])
    reason = {'reason': 'Independent rest review'}
    if case == 'pending':
        settings(h, 3)
    if case == 'preexisting':
        h.command('approver', 'policy.retire', reason, wide['id'], wide['revision'])

    activation = h.command('approver', 'bulk.apply', {**reason, 'item_kind': 'policy.activate', 'items': [{
        'target_id': narrow['id'], 'expected_revision': narrow['revision'],
        'payload': {**reason, 'replaces_ids': [wide['id']]}}]})
    if case in {'withdrawn', 'revoted'}:
        h.command('approver', 'policy.withdraw_approval', reason, wide['id'], wide['revision'])
        if case == 'revoted':
            h.command('approver', 'policy.retire', reason, wide['id'], wide['revision'])
    if case in {'pending', 'applied'}:
        retirement = h.command('second_approver', 'policy.retire', reason, wide['id'], wide['revision'])
        assert retirement['approval']['complete'] is (case == 'applied')

    undo = activation['undo']
    assert h.command('approver', **undo)['items'][0]['result'] == 'waiting'
    completed = h.command('second_approver', **undo)
    if case == 'pending':
        assert completed['items'][0]['result'] == 'waiting'
        completed = h.command('third_approver', **undo)
    assert completed['items'][0]['record']['status'] == 'retired'

    if case == 'applied':
        assert retirement['record']['id'] in {row['id'] for row in h.get('approver', '/api/policies?status=retired')['policies']}
    else:
        later = h.command('third_approver', 'policy.retire', reason, wide['id'], wide['revision'])
        preserved = {'preexisting': {activator}, 'revoted': {activator}, 'pending': {second}}
        assert set(later['approval']['approved_by']) == {third} | preserved.get(case, set())
        assert later['approval']['complete'] is (case in {'preexisting', 'revoted'})
