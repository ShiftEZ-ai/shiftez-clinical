from apps.api import models as m
import pytest
from apps.api.auth import authenticate
from apps.api.db import transaction
from apps.api.services.job_reads import full_job_result
from apps.api.errors import Problem
from apps.api.services.policies import activate_policies
from apps.worker.main import process_one
from packages.contracts.schemas import Command
from dataclasses import replace
from apps.api.main import create_app


def activate(h, policy, job_id, acknowledge=False):
    client = h.client('approver')
    with transaction(h.app.state.engine, write=True) as db:
        actor = authenticate(db, client.cookies['rota_session'], client.cookies['rota_csrf'], write=True)
        return activate_policies(db, actor, [Command(kind='policy.activate', target_id=policy['id'],
            expected_revision=policy['revision'], payload={'reason': 'Independent contextual review',
            'check_job_ids': [job_id] if job_id else [], 'acknowledge_unresolved': acknowledge})], require_checks=True)


def test_safety_activation_survives_fair_share_read(h):
    """A Fair-share read must not make a complete safety effect check appear incomplete."""
    h.get('approver', '/api/rules/catalogue')
    use_checked_activation(h)
    workspace = h.shift(h.workspace('Fair-share read before safety approval'))['workspace']
    policy = h.command('coordinator', 'policy.create', {
        'name': 'Safety restriction after Fair-share read', 'owner': 'FM coordinator',
        'source': 'Fair-share read bookkeeping regression', 'starts_on': '2026-01-01',
        'definition': {'rule': {'kind': 'min_rest', 'hours': 12}}})['record']
    job = h.command('approver', 'job.create', {'workspace_id': workspace['id'], 'kind': 'feasibility',
        'rule_changes': [{'policy_id': policy['id'], 'expected_revision': policy['revision']}]},
        revision=workspace['revision'])['job']
    assert process_one(h.app.state.engine)
    result = h.get('approver', f"/api/jobs/{job['id']}")['job']['result']
    assert result['comparison_complete'] and result['no_new_problems'], result
    decision = h.command('approver', 'policy.activate', {'reason': 'Approved after Fair-share read',
        'check_job_ids': [job['id']]}, policy['id'], policy['revision'])
    assert decision['record']['status'] == 'active'


def repair_replacement(h, active, rule, *, role='coordinator', name, **definition):
    return h.command(role, 'policy.create', {
        'name': name, 'owner': 'Test policy owner', 'source': 'Synthetic repair evidence',
        'starts_on': active['starts_on'], 'definition': {'rule': rule, 'replaces_id': active['id'], **definition},
    })['record']


def unresolved_explanation(result):
    assert result['solver_status'] == 'INFEASIBLE'
    return {**result, 'diagnostics': [{'code': 'CONFLICT_EXPLANATION_UNRESOLVED', 'strict_status': 'INFEASIBLE',
                                     'solver_status': 'UNKNOWN', 'proven': False}]}


@pytest.mark.parametrize('scenario', ['repair', 'timeout', 'stale', 'contradictory_receipt',
                                      'proposed_timeout', 'new_warning'])
def test_reviewed_repair_requires_a_proven_baseline_and_a_current_receipt(h, monkeypatch, scenario):
    from copy import deepcopy
    from sqlalchemy import select
    from packages.domain import feasibility
    from tests.governance_support import identity
    from tests.test_rule_check_comparison import finding

    rule = {'kind': 'max_duties', 'maximum': 0, 'window': 'week'}
    active = h.policy(rule)
    w = h.shift(h.workspace('Repair an impossible workload cap'), people=[])['workspace']
    proposer = identity(h, 'repair_proposer', ['coordinator', 'approver'])
    h.command('admin', 'self_approval.grant', {'identity_id': proposer, 'actions': ['rule.activate'],
        'starts_on': '2026-01-01', 'ends_on': '2027-01-01', 'reason': 'Synthetic review permission'})
    policy = repair_replacement(h, active, {**rule, 'maximum': 1}, role='repair_proposer',
                                name='Corrected weekly workload cap')
    use_checked_activation(h)
    w = h.detail(w)['workspace']
    before = h.detail(w)['shifts']
    generate = feasibility.generate

    def generate_with_review_evidence(*args, **kwargs):
        result = generate(*args, **kwargs)
        if result['status'] == 'requirements_conflict':
            assert result['solver_status'] == 'INFEASIBLE'
            if scenario == 'timeout':
                return {**result, 'status': 'unknown_time_limit', 'solver_status': 'UNKNOWN', 'diagnostics': []}
            return unresolved_explanation(result)
        assert result['status'] == 'candidate_feasible', result
        if scenario == 'proposed_timeout':
            return {'status': 'unknown_time_limit', 'solver_status': 'UNKNOWN'}
        if scenario == 'new_warning':
            validation = result['validation']
            return {**result, 'validation': {**validation, 'findings': [*validation['findings'], finding(severity='warning')]}}
        return result

    monkeypatch.setattr(feasibility, 'generate', generate_with_review_evidence)
    job = h.command('approver', 'job.create', {'workspace_id': w['id'], 'kind': 'feasibility',
        'rule_changes': [{'policy_id': policy['id'], 'expected_revision': policy['revision']}]},
        revision=w['revision'])['job']
    assert process_one(h.app.state.engine)
    result = h.get('approver', '/api/jobs/' + job['id'])['job']['result']
    baseline, candidate = (result['checks'][phase] for phase in ('baseline', 'proposed'))
    assert baseline['solver_status'] == ('UNKNOWN' if scenario == 'timeout' else 'INFEASIBLE')
    if scenario == 'proposed_timeout':
        assert candidate['solver_status'] == 'UNKNOWN' and not result['full_feasibility_established']
    else:
        assert candidate['validation']['valid'] and candidate['solver_status'] in {'FEASIBLE', 'OPTIMAL'}, result
    payload = {'reason': 'Independent contextual review', 'check_job_ids': [job['id']]}
    review_path = f"/api/policies/{policy['id']}/review"

    if scenario in {'timeout', 'proposed_timeout', 'new_warning'}:
        assert 'repair_evidence' not in result and not result['comparison_complete']
        review = h.get('repair_proposer', review_path)
        [effect] = review['effect']
        assert review['can_decide'] and review['requires_acknowledgement']
        assert effect['activation_blocker'] is None and 'repair_evidence' not in effect
        refused = h.command('approver', 'policy.activate', payload, policy['id'], policy['revision'], status=409)
        assert refused['error']['code'] == 'RULE_CHECK_UNRESOLVED'
        accepted = h.command('repair_proposer', 'policy.activate', {**payload, 'acknowledge_unresolved': True},
                             policy['id'], policy['revision'])
        assert accepted['record']['status'] == 'active' and accepted['unresolved_acknowledged']
        [evidence] = accepted['context_check_evidence']
        assert not evidence['comparison_complete'] and 'repair_evidence' not in evidence
        with transaction(h.app.state.engine) as db:
            audit = db.scalar(select(m.AuditEvent).where(m.AuditEvent.action == 'policy.activate',
                                                       m.AuditEvent.target_id == policy['id']))
            assert audit.reason == payload['reason']
            assert audit.detail['context_check_evidence'] == [evidence]
            assert audit.detail['self_approved'][0]['action'] == 'rule.activate'
        return

    assert baseline['diagnostics'][0]['proven'] is False
    proof = {'kind': 'infeasible_baseline_repair', 'safety': 'preserved',
             'baseline_solver_status': 'INFEASIBLE', 'proposed_solver_status': candidate['solver_status']}
    assert result['repair_evidence'] == proof
    if scenario == 'stale':
        h.shift(w, start='2026-10-05T08:00:00+03:00', end='2026-10-05T12:00:00+03:00', people=[])
        refused = h.command('approver', 'policy.activate', {**payload, 'acknowledge_unresolved': True},
                            policy['id'], policy['revision'], status=409)
        assert refused['error']['code'] == 'RULE_CHECK_REQUIRED'
        return
    if scenario == 'contradictory_receipt':
        with transaction(h.app.state.engine, write=True) as db:
            retained = db.get(m.Job, job['id'])
            incompatible = deepcopy(retained.result_summary)
            incompatible['result']['checks']['proposed'].update(status='requirements_conflict', solver_status='INFEASIBLE')
            db.add(m.Job(department_id=retained.department_id, workspace_id=retained.workspace_id,
                kind='feasibility', status='succeeded', requested_by=retained.requested_by,
                input_fingerprint=retained.input_fingerprint, input_snapshot=retained.input_snapshot,
                read_metadata=retained.read_metadata, result_summary=incompatible))
        refused = h.command('approver', 'policy.activate', {**payload, 'acknowledge_unresolved': True},
                            policy['id'], policy['revision'], status=409)
        assert refused['error']['code'] == 'RULE_INTRODUCES_CONFLICT'
        return
    review = h.get('approver', review_path)
    [effect] = review['effect']
    assert review['can_decide'] and not review['requires_acknowledgement']
    assert effect['repair_evidence'] == proof and effect['job_id'] == job['id']
    own_review = h.get('repair_proposer', review_path)
    assert not own_review['can_decide'] and own_review['effect'][0]['repair_evidence'] == proof
    refused = h.command('approver', 'policy.activate', {**payload, 'check_job_ids': []},
                        policy['id'], policy['revision'], status=409)
    assert refused['error']['code'] == 'RULE_CHECK_REQUIRED'
    refused = h.command('repair_proposer', 'policy.activate', payload, policy['id'], policy['revision'], status=403)
    assert refused['error']['code'] == 'SELF_APPROVAL'
    refused = h.command('repair_proposer', 'bulk.apply', {
        'reason': payload['reason'], 'item_kind': 'policy.activate', 'items': [{'target_id': policy['id'],
            'expected_revision': policy['revision'], 'payload': {'check_job_ids': [job['id']]}}],
    }, status=403)
    assert refused['error']['code'] == 'SELF_APPROVAL'
    decision = h.command('approver', 'policy.activate', payload, policy['id'], policy['revision'])
    assert decision['record']['status'] == 'active' and not decision['unresolved_acknowledged']
    [evidence] = decision['context_check_evidence']
    assert evidence['repair_evidence'] == proof and evidence['check_job_id'] == job['id']
    with transaction(h.app.state.engine) as db:
        audit = db.scalar(select(m.AuditEvent).where(m.AuditEvent.action == 'policy.activate',
                                                   m.AuditEvent.target_id == policy['id']))
        assert audit.detail['context_check_evidence'] == [evidence]
        assert db.get(m.Policy, active['id']).status == 'retired'
    assert h.detail(w)['shifts'] == before


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize('scenario', ['proven', 'proposed_timeout', 'weakens', 'retires_safety'])
def test_repair_with_a_safety_obligation_requires_complete_preserving_evidence(h, monkeypatch, scenario):
    from packages.domain import feasibility

    cap = {'kind': 'max_duties', 'maximum': 0, 'window': 'week'}
    rest = {'kind': 'min_rest', 'hours': 12}
    old_cap, old_rest = h.policy(cap), h.policy(rest)
    workspace = h.shift(h.workspace('Repair with a mandatory rest rule'), people=[])['workspace']
    retirements = {'merged_ids': [old_rest['id']]} if scenario == 'retires_safety' else {}
    policies = [repair_replacement(h, old_cap, {**cap, 'maximum': 1}, name='Corrected cap', **retirements)]
    if scenario != 'retires_safety':
        policies.append(repair_replacement(h, old_rest, {**rest, 'hours': 11 if scenario == 'weakens' else 13},
                                           name='Revised rest requirement'))
    use_checked_activation(h)
    workspace = h.detail(workspace)['workspace']
    generate = feasibility.generate

    def generate_with_review_evidence(*args, **kwargs):
        result = generate(*args, **kwargs)
        if result['status'] == 'requirements_conflict':
            return unresolved_explanation(result)
        assert result['status'] == 'candidate_feasible', result
        if scenario == 'proposed_timeout':
            return {'status': 'unknown_time_limit', 'solver_status': 'UNKNOWN'}
        return result

    monkeypatch.setattr(feasibility, 'generate', generate_with_review_evidence)
    items = [{'policy_id': p['id'], 'expected_revision': p['revision']} for p in policies]
    job = h.command('approver', 'job.create', {'workspace_id': workspace['id'], 'kind': 'feasibility',
        'rule_changes': items}, revision=workspace['revision'])['job']
    assert process_one(h.app.state.engine)
    result = h.get('approver', f"/api/jobs/{job['id']}")['job']['result']
    assert result['checks']['baseline']['solver_status'] == 'INFEASIBLE', result
    proposed_status = result['checks']['proposed']['solver_status']
    expected_statuses = {'UNKNOWN'} if scenario == 'proposed_timeout' else {'FEASIBLE', 'OPTIMAL'}
    assert proposed_status in expected_statuses, result
    proven = scenario == 'proven'
    assert ('repair_evidence' in result) is proven and result['comparison_complete'] is proven
    if scenario == 'retires_safety':
        review = h.get('approver', f"/api/policies/{policies[0]['id']}/review")
        [effect] = review['effect']
        assert not review['can_decide'] and effect['job_id'] == job['id']
        assert effect['activation_blocker'] == 'RULE_CHECK_UNRESOLVED'

    decision = h.command('approver', 'policy.activate_many', {'items': items, 'reason': 'Independent safety review',
        'check_job_ids': [job['id']], 'acknowledge_unresolved': not proven}, status=200 if proven else 409)
    with transaction(h.app.state.engine) as db:
        if proven:
            [evidence] = decision['context_check_evidence']
            assert evidence['repair_evidence'] == result['repair_evidence']
            assert evidence['repair_evidence']['safety'] == 'preserved'
            new_rest = db.get(m.Policy, policies[1]['id'])
            assert new_rest.status == 'active' and new_rest.definition['rule']['hours'] == 13
            assert new_rest.definition['severity'] == 'mandatory'
        else:
            assert decision['error']['code'] == 'RULE_CHECK_UNRESOLVED'
            assert all(db.get(m.Policy, p['id']).status == 'proposed' for p in policies)
        assert db.get(m.Policy, old_rest['id']).status == ('retired' if proven else 'active')
        assert db.get(m.Policy, old_cap['id']).status == ('retired' if proven else 'active')


def test_rule_check_job_list_matches_detail_checked_rules(h):
    workspace = h.shift(h.workspace(), people=[])['workspace']
    policy = h.command('coordinator', 'policy.create', {
        'name': 'Protected clinic day', 'owner': 'FM coordinator', 'source': 'Constructed rule review',
        'starts_on': '2026-01-01', 'definition': {'rule': {'kind': 'restriction', 'weekdays': [0]}}})['record']
    workspace = h.detail(workspace)['workspace']
    job = h.command('coordinator', 'job.create', {
        'workspace_id': workspace['id'], 'kind': 'feasibility',
        'rule_changes': [{'policy_id': policy['id'], 'expected_revision': policy['revision']}]},
        revision=workspace['revision'])['job']

    detail = h.get('coordinator', f"/api/jobs/{job['id']}")['job']
    listed = h.get('coordinator', f"/api/jobs?workspace_id={workspace['id']}")['jobs'][0]

    assert listed['checked_rules'] == detail['checked_rules'] == [
        {'policy_id': policy['id'], 'temporary_change': False}]
    assert 'bindings' not in listed  # the list derives checked_rules; the input snapshot is never echoed


def test_context_check_proves_new_conflict_and_what_if_is_nonmutating(h):
    w = h.shift(h.workspace(), people=[])['workspace']
    policy = h.command('coordinator', 'policy.create', {
        'name': 'Protected clinic day', 'owner': 'FM coordinator', 'source': 'Constructed rule review',
        'starts_on': '2026-01-01', 'definition': {'rule': {'kind': 'restriction'}}})['record']
    before = h.snapshot(w)
    payload = {'workspace_id': w['id'], 'kind': 'feasibility',
               'rule_changes': [{'policy_id': policy['id'], 'expected_revision': policy['revision']}]}
    job = h.command('coordinator', 'job.create', payload, revision=w['revision'])['job']
    process_one(h.app.state.engine)
    checked = h.get('coordinator', '/api/jobs/' + job['id'])['job']
    assert checked['result']['newly_introduced_contradiction']
    assert checked['result']['status'] == 'requirements_conflict'
    assert not checked['check_stale']
    assert h.get('approver', '/api/jobs/' + job['id'])['job']['id'] == job['id']
    assert h.get('approver', '/api/jobs')['jobs'][0]['kind'] == 'feasibility'
    h.get('staff', '/api/jobs/' + job['id'], status=403)
    with pytest.raises(Problem) as error:
        activate(h, policy, job['id'])
    assert error.value.code == 'RULE_INTRODUCES_CONFLICT'
    assert 'additions' not in checked['result']['checks']['proposed']
    h.command('coordinator', 'generation.apply', {'workspace_id': w['id'], 'job_id': job['id'],
              'reason': 'Check results cannot be applied'}, revision=w['revision'], status=409)
    payload['rule_changes'][0]['definition'] = {'rule': {'kind': 'restriction', 'weekdays': [0]}}
    changed = h.command('coordinator', 'job.create', payload, revision=w['revision'])['job']
    process_one(h.app.state.engine)
    result = h.get('coordinator', '/api/jobs/' + changed['id'])['job']['result']
    assert result['full_feasibility_established']
    assert result['bindings'][0]['temporary_change']
    with pytest.raises(Problem) as error:
        activate(h, policy, changed['id'])
    assert error.value.code == 'RULE_CHECK_REQUIRED'  # A changed definition cannot approve the original.
    assert h.snapshot(w) == before
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Policy, policy['id']).status == 'proposed'
    w = h.shift(w, start='2026-10-05T08:00:00+03:00', end='2026-10-05T12:00:00+03:00', people=[])['workspace']
    assert h.get('coordinator', '/api/jobs/' + changed['id'])['job']['check_stale']


def test_rule_check_can_replace_an_editable_assignment_without_changing_the_rota(h):
    w = h.shift(h.workspace())['workspace']
    policy = h.command('coordinator', 'policy.create', {
        'name': 'Person protected time', 'owner': 'FM coordinator', 'source': 'Constructed person rule review',
        'starts_on': '2026-01-01', 'definition': {'scope': {'person_id': h.seed['people'][0]},
            'rule': {'kind': 'restriction'}}})['record']
    before = h.detail(w)['shifts']
    job = h.command('approver', 'job.create', {'workspace_id': w['id'], 'kind': 'feasibility',
        'rule_changes': [{'policy_id': policy['id'], 'expected_revision': policy['revision']}]},
        revision=w['revision'])['job']
    assert process_one(h.app.state.engine)
    checked = h.get('approver', '/api/jobs/' + job['id'])['job']
    result = checked['result']
    assert result['status'] == 'feasible', result
    assert result['full_feasibility_established']
    assert not result['newly_introduced_contradiction']
    assert not checked['check_stale']
    assert all(check['status'] == 'candidate_feasible' and check['validation']['valid']
               and 'additions' not in check and 'removals' not in check
               for check in result['checks'].values())
    assert h.detail(w)['shifts'] == before
    assert not result['no_new_problems']
    assert any(f['code'] == 'FEWER_ELIGIBLE_CANDIDATES' for f in result['new_or_worse_findings'])
    with pytest.raises(Problem) as error:
        activate(h, policy, job['id'])
    assert error.value.code == 'RULE_CHECK_UNRESOLVED'
    decision = activate(h, policy, job['id'], acknowledge=True)
    assert decision['records'][0]['status'] == 'active'
    assert h.detail(w)['shifts'] == before


def test_published_rule_check_reports_exact_protected_rest_gap(h, monkeypatch):
    from packages.domain import feasibility
    evaluations = []
    evaluate = feasibility.evaluate
    def observed(data):
        evaluations.append(data)
        return evaluate(data)
    monkeypatch.setattr(feasibility, 'evaluate', observed)
    w = h.workspace('Published rest evidence')
    w = h.shift(w, start='2026-10-04T16:00:00+03:00', end='2026-10-05T00:00:00+03:00')['workspace']
    w = h.shift(w, start='2026-10-05T16:00:00+03:00', end='2026-10-05T20:00:00+03:00')['workspace']
    published = h.publish(w)['workspace']
    proposed = {'name': '24-hour rest review', 'owner': 'FM coordinator',
                'source': 'Constructed rest review', 'starts_on': '2026-10-04',
                'definition': {'rule': {'kind': 'min_rest', 'hours': 24}}}
    job = h.command('coordinator', 'job.create', {'workspace_id': published['id'],
        'kind': 'feasibility', 'proposed_rule': proposed}, revision=published['revision'])['job']
    process_one(h.app.state.engine)
    result = h.get('coordinator', '/api/jobs/' + job['id'])['job']['result']
    assert len(evaluations) == 2, 'Published conflict evidence reuses the proposed phase check'
    assert result['newly_introduced_contradiction']
    previous, following = sorted(evaluations[-1]['shifts'], key=lambda shift: shift['start'])
    assert [(f['code'], f['person_id'], f['detail']) for f in result['protected_assignment_conflicts']] == [
        ('MIN_REST', h.seed['people'][0], {'required_hours': 24.0, 'actual_hours': 16.0,
         'previous_shift_id': previous['id'], 'next_shift_id': following['id'],
         'rule_severity': 'mandatory', 'rule_strength': 'medium'})]


def test_activation_requires_a_fresh_matching_receipt(h):
    w = h.shift(h.workspace(), people=[])['workspace']
    policy = h.command('coordinator', 'policy.create', {
        'name': 'Monday protection', 'owner': 'FM coordinator', 'source': 'Constructed rule review',
        'starts_on': '2026-01-01', 'definition': {'rule': {'kind': 'restriction', 'weekdays': [0]}}})['record']
    with pytest.raises(Problem) as error:
        activate(h, policy, None)
    assert error.value.code == 'RULE_CHECK_REQUIRED'
    payload = {'workspace_id': w['id'], 'kind': 'feasibility',
               'rule_changes': [{'policy_id': policy['id'], 'expected_revision': policy['revision']}]}
    job = h.command('coordinator', 'job.create', payload, revision=w['revision'])['job']
    process_one(h.app.state.engine)
    w = h.shift(w, start='2026-10-06T08:00:00+03:00', end='2026-10-06T12:00:00+03:00', people=[])['workspace']
    with pytest.raises(Problem) as error:
        activate(h, policy, job['id'], acknowledge=True)
    assert error.value.code == 'RULE_CHECK_REQUIRED'
    job = h.command('coordinator', 'job.create', payload, revision=w['revision'])['job']
    process_one(h.app.state.engine)
    decision = activate(h, policy, job['id'])
    assert decision['records'][0]['status'] == 'active'
    assert decision['context_checks'] == [job['id']]


def test_unproven_check_is_not_reported_as_feasible(monkeypatch):
    from packages.domain import feasibility
    monkeypatch.setattr(feasibility, 'generate', lambda *args, **kwargs: {'status': 'unknown_time_limit'})
    result = feasibility.check({'baseline': {'workspace': {'status': 'draft'}},
        'proposed': {'workspace': {'status': 'draft'}}, 'check_seconds': 10,
        'bindings': [], 'fingerprint': 'frozen'})
    assert result['status'] == 'inconclusive'
    assert not result['newly_introduced_contradiction']
    assert not result['full_feasibility_established']
    assert not result['conflict_resolved']


def test_model_errors_are_not_reported_as_inconclusive_searches(monkeypatch):
    from packages.domain import feasibility
    monkeypatch.setattr(feasibility, 'generate', lambda *args, **kwargs: {'status': 'model_invalid'})
    result = feasibility.check({'baseline': {'workspace': {'status': 'draft'}},
        'proposed': {'workspace': {'status': 'draft'}}, 'check_seconds': 10,
        'bindings': [], 'fingerprint': 'frozen'})
    assert result['status'] == 'implementation_error'
    assert not result['full_feasibility_established']


@pytest.mark.parametrize('outcome', ['unknown_time_limit', 'requirements_conflict', 'invalid_inputs'])
def test_incomplete_safety_checks_refuse_even_explicit_review_acknowledgement(h, monkeypatch, outcome):
    from packages.domain import feasibility
    w = h.shift(h.workspace(), people=[])['workspace']
    policy = h.command('coordinator', 'policy.create', {
        'name': 'Reviewed protection', 'owner': 'FM coordinator', 'source': 'Constructed unresolved review',
        'starts_on': '2026-01-01', 'definition': {'rule': {'kind': 'restriction', 'weekdays': [0]}}})['record']
    monkeypatch.setattr(feasibility, 'generate', lambda *args, **kwargs: {'status': outcome, 'issues': [{'code': 'TYPE_STALE', 'shift_id': 'existing'}]})
    job = h.command('coordinator', 'job.create', {'workspace_id': w['id'], 'kind': 'feasibility',
        'rule_changes': [{'policy_id': policy['id'], 'expected_revision': policy['revision']}]},
        revision=w['revision'])['job']
    process_one(h.app.state.engine)
    with pytest.raises(Problem) as error:
        activate(h, policy, job['id'])
    assert error.value.code == 'RULE_CHECK_UNRESOLVED'
    with pytest.raises(Problem) as error:
        activate(h, policy, job['id'], acknowledge=True)
    assert error.value.code == 'RULE_CHECK_UNRESOLVED'
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Policy, policy['id']).status == 'proposed'


@pytest.mark.parametrize('weekdays, feasible', [([6], False), ([0], True)])
def test_unsaved_rule_checks_context_without_creating_policy_or_receipt_authority(h, weekdays, feasible):
    w = h.shift(h.workspace(), people=[])['workspace']
    before = h.snapshot(w)
    policies = h.get('coordinator', '/api/catalogues')['policies']
    proposed = {'name': 'FM protected clinic time', 'owner': 'FM coordinator',
                'source': 'Unsaved departmental trial', 'starts_on': '2026-01-01',
                'definition': {'rule': {'kind': 'restriction', 'weekdays': weekdays}}}
    payload = {'workspace_id': w['id'], 'kind': 'feasibility', 'proposed_rule': proposed}
    job = h.command('coordinator', 'job.create', payload, revision=w['revision'])['job']
    process_one(h.app.state.engine)
    checked = h.get('coordinator', '/api/jobs/' + job['id'])['job']
    assert checked['result']['full_feasibility_established'] is feasible
    assert checked['result']['newly_introduced_contradiction'] is (not feasible)
    assert not checked['check_stale']
    assert checked['result']['bindings'] == []
    assert h.snapshot(w) == before
    assert h.get('coordinator', '/api/catalogues')['policies'] == policies
    saved = h.command('coordinator', 'policy.create', proposed)['record']
    with pytest.raises(Problem) as error:
        activate(h, saved, job['id'])
    assert error.value.code == 'RULE_CHECK_REQUIRED'
    h.command('coordinator', 'job.create', {**payload, 'kind': 'generation'}, revision=w['revision'], status=422)


@pytest.mark.parametrize('status,issues,expected', [
    ('invalid_inputs', [{'code': 'TYPE_STALE', 'shift_id': 'existing'}], True),
    ('invalid_inputs', [{'code': 'TYPE_STALE', 'shift_id': 'new'}], False),
    ('invalid_inputs', [], False), ('model_invalid', [{'code': 'TYPE_STALE', 'shift_id': 'existing'}], False),
])
def test_only_identical_existing_setup_issues_can_be_acknowledged(status, issues, expected):
    from packages.domain.feasibility import unchanged_input_issues
    assert unchanged_input_issues({
        'baseline': {'status': 'invalid_inputs', 'issues': [{'code': 'TYPE_STALE', 'shift_id': 'existing'}]},
        'proposed': {'status': status, 'issues': issues}}) is expected


def shortage_review(h, *, rule=None, scope=None):
    typ = h.configure('assignment_types', {'name': 'Existing understaffed clinic', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 20, 'maximum': 20}]}})['record']
    w = h.shift(h.workspace('Existing shortage'), typ=typ['id'], people=[])['workspace']
    policy = h.command('coordinator', 'policy.create', {
        'name': 'Rest between clinic duties', 'owner': 'FM coordinator', 'source': 'Constructed activation regression',
        'starts_on': '2026-01-01', 'definition': {'rule': rule or {'kind': 'min_rest', 'hours': 12},
                                               'scope': scope or {}}})['record']
    job = h.command('approver', 'job.create', {'workspace_id': w['id'], 'kind': 'feasibility',
        'rule_changes': [{'policy_id': policy['id'], 'expected_revision': policy['revision']}]},
        revision=w['revision'])['job']
    assert process_one(h.app.state.engine)
    return w, policy, h.get('approver', '/api/jobs/' + job['id'])['job']


def use_checked_activation(h):
    h.settings = replace(h.settings, generation_engine='cp_sat')
    h.app = create_app(h.settings, engine=h.app.state.engine)
    h.clients.clear()  # Cached clients still point at the old app.


@pytest.mark.parametrize('drop_choice', [False, True])
def test_fixed_assignment_check_activates_only_with_all_choosable_pairs(h, monkeypatch, drop_choice):
    from packages.domain import feasibility

    person = h.seed['people'][0]
    w = h.shift(h.workspace(), people=[{'person_id': person,
        'start': '2026-10-04T08:00:00+03:00', 'end': '2026-10-04T12:00:00+03:00', 'fixed': True}])['workspace']
    policy = h.command('coordinator', 'policy.create', {
        'name': 'Rest with protected work', 'owner': 'FM coordinator', 'source': 'Fixed evidence regression',
        'starts_on': '2026-01-01', 'definition': {'rule': {'kind': 'min_rest', 'hours': 1}}})['record']
    use_checked_activation(h)
    before = h.detail(w)['shifts']
    if drop_choice:
        generate = feasibility.generate
        def incomplete(*args, **kwargs):
            result = generate(*args, **kwargs)
            rows = result['candidate_evidence']
            # Omit the same real choice from both phases, defeating an identity-only comparison.
            missing = next(row for row in rows if row['person_id'] != person)
            rows.remove(missing)
            return result
        monkeypatch.setattr(feasibility, 'generate', incomplete)
    job = h.command('approver', 'job.create', {'workspace_id': w['id'], 'kind': 'feasibility',
        'rule_changes': [{'policy_id': policy['id'], 'expected_revision': policy['revision']}]},
        revision=w['revision'])['job']
    assert process_one(h.app.state.engine)
    result = h.get('approver', '/api/jobs/' + job['id'])['job']['result']
    decision = h.command('approver', 'policy.activate', {'reason': 'Reviewed fixed work',
        'check_job_ids': [job['id']]}, policy['id'], policy['revision'], status=409 if drop_choice else 200)
    assert result['comparison_complete'] is (not drop_choice)
    if drop_choice:
        assert decision['error']['code'] == 'RULE_CHECK_UNRESOLVED'
        with transaction(h.app.state.engine) as db:
            assert db.get(m.Policy, policy['id']).status == 'proposed'
    else:
        assert decision['record']['status'] == 'active'
        for phase in ('baseline', 'proposed'):
            rows = h.get('approver', f"/api/jobs/{job['id']}/evidence?phase={phase}")['candidates']
            fixed = next(row for row in rows if row['person_id'] == person)
            assert fixed['fixed'] and fixed['fixed_reason'] == 'ASSIGNMENT_FIXED'
            assert fixed['eligible_and_available'] and not fixed['exclusions']
            assert len(rows) == len(h.seed['people'])
    assert h.detail(w)['shifts'] == before


def test_feasibility_worker_prepares_cp_sat_without_shadowing_inactive(h):
    use_checked_activation(h)
    _, _, checked = shortage_review(h)
    assert checked['result']['checks']['baseline']['status'] == 'requirements_conflict'


def test_existing_shortage_activates_without_override_and_records_audit_evidence(h):
    use_checked_activation(h)
    w, policy, checked = shortage_review(h)
    result = checked['result']
    assert result['pre_existing_conflict'] and not result['full_feasibility_established']
    assert result['comparison_complete'] and result['no_new_problems'], result
    assert result['unchanged_existing_count'] > 0
    assert result['new_or_worse_findings'] == []
    before = h.detail(w)['shifts']
    decision = h.command('approver', 'policy.activate', {'reason': 'Reviewed unchanged existing problems',
        'check_job_ids': [checked['id']]}, policy['id'], policy['revision'])
    assert decision['record']['status'] == 'active'
    assert not decision['unresolved_acknowledged']
    evidence = decision['context_check_evidence'][0]
    assert evidence['summary'] == f"no new problems; {result['unchanged_existing_count']} existing unchanged"
    assert evidence['check_job_id'] == checked['id'] and evidence['workspace_id'] == w['id']
    from sqlalchemy import select
    with transaction(h.app.state.engine) as db:
        audit = db.scalar(select(m.AuditEvent).where(m.AuditEvent.action == 'policy.activate',
                                                   m.AuditEvent.target_id == policy['id']))
        assert audit.detail['context_check_evidence'] == decision['context_check_evidence']
        assert db.get(m.Policy, policy['id']).status == 'active'
    assert h.detail(w)['shifts'] == before


@pytest.mark.parametrize('safety', [False, True])
def test_incomplete_baseline_does_not_claim_partial_differences_are_rule_additions_in_audit(h, monkeypatch, safety):
    import copy
    from sqlalchemy import select
    from packages.domain import feasibility

    use_checked_activation(h)
    _, policy, checked = shortage_review(h, rule=None if safety else {'kind': 'max_duties', 'maximum': 5, 'window': 'week'})
    baseline = copy.deepcopy(checked['result']['checks']['baseline'])
    baseline.update(status='unknown_time_limit', diagnostics=[])
    phases = iter([baseline, copy.deepcopy(baseline), copy.deepcopy(checked['result']['checks']['proposed'])])
    monkeypatch.setattr(feasibility, 'generate', lambda *args, **kwargs: next(phases))
    with transaction(h.app.state.engine, write=True) as db:
        job = db.get(m.Job, checked['id'])
        result = feasibility.check(job.input_snapshot)
        assert result['new_or_worse_findings'] and not result['comparison_complete']
        assert not result['no_new_problems'] and not result['newly_introduced_contradiction']
        job.result = result

    payload = {'reason': 'Baseline comparison remains unresolved', 'check_job_ids': [checked['id']]}
    refused = h.command('approver', 'policy.activate', payload, policy['id'], policy['revision'], status=409)
    assert refused['error']['code'] == 'RULE_CHECK_UNRESOLVED'
    decision = h.command('approver', 'policy.activate', {**payload, 'acknowledge_unresolved': True},
                         policy['id'], policy['revision'], status=409 if safety else 200)
    if safety:
        assert decision['error']['code'] == 'RULE_CHECK_UNRESOLVED'
        with transaction(h.app.state.engine) as db:
            assert db.get(m.Policy, policy['id']).status == 'proposed'
            assert db.scalar(select(m.AuditEvent.id).where(m.AuditEvent.action == 'policy.activate',
                m.AuditEvent.target_id == policy['id'])) is None
        return
    evidence = decision['context_check_evidence'][0]
    assert evidence['summary'] == 'comparison unresolved'
    assert evidence['new_or_worse_count'] > 0 and not evidence['comparison_complete']
    assert decision['unresolved_acknowledged']
    with transaction(h.app.state.engine) as db:
        audit = db.scalar(select(m.AuditEvent).where(m.AuditEvent.action == 'policy.activate',
                                                   m.AuditEvent.target_id == policy['id']))
        assert audit.detail['context_check_evidence'] == decision['context_check_evidence']


def test_worsened_shortage_requires_override_and_does_not_waive_safety(h):
    use_checked_activation(h)
    person = h.seed['people'][0]
    w, policy, checked = shortage_review(h, rule={'kind': 'restriction'}, scope={'person_id': person})
    result = checked['result']
    assert result['comparison_complete'] and not result['no_new_problems'], result
    assert any(f['code'] == 'INSUFFICIENT_WHOLE_DUTY_CANDIDATES' and f['change'] == 'worse'
               for f in result['new_or_worse_findings'])
    assert any(f['code'] == 'FEWER_ELIGIBLE_CANDIDATES' for f in result['new_or_worse_findings'])
    payload = {'reason': 'Reviewed added staffing problem', 'check_job_ids': [checked['id']]}
    refused = h.command('approver', 'policy.activate', payload, policy['id'], policy['revision'], status=409)
    assert refused['error']['code'] == 'RULE_CHECK_UNRESOLVED'
    decision = h.command('approver', 'policy.activate', {**payload, 'acknowledge_unresolved': True},
                         policy['id'], policy['revision'])
    assert decision['unresolved_acknowledged'] and decision['record']['status'] == 'active'
    from packages.domain.validation import evaluate
    data = h.snapshot(w)
    shift = next(s for s in data['shifts'] if s['id'] in data['focus_ids'])
    shift['participants'] = [{'person_id': person, 'start': shift['start'], 'end': shift['end'],
                              'overtime': False, 'supervisor_person_id': None, 'participation': 'full'}]
    assert any(f['rule_id'] == policy['id'] and f['severity'] == 'error' for f in evaluate(data)['findings'])


@pytest.mark.parametrize('invalid', ['failed', 'compiler', 'binding', 'missing_comparison'])
def test_invalid_receipt_cannot_gain_no_new_problems_exemption(h, invalid):
    w, policy, checked = shortage_review(h)
    with transaction(h.app.state.engine, write=True) as db:
        job = db.get(m.Job, checked['id'])
        result = dict(full_job_result(db, job))
        if invalid == 'failed':
            job.status = 'failed'
        elif invalid == 'compiler':
            result['compiler_version'] = 'old-compiler'
        elif invalid == 'binding':
            result['bindings'] = [{**result['bindings'][0], 'checked_hash': 'wrong-definition'}]
        else:
            for field in ('comparison_complete', 'no_new_problems', 'new_or_worse_findings', 'unchanged_existing_count'):
                result.pop(field)
        job.result = result
    with pytest.raises(Problem) as error:
        activate(h, policy, checked['id'])
    assert error.value.code == ('RULE_CHECK_UNRESOLVED' if invalid == 'missing_comparison' else 'RULE_CHECK_REQUIRED')


def test_newly_proven_conflict_is_not_overridden(h):
    w = h.shift(h.workspace(), people=[])['workspace']
    policy = h.command('coordinator', 'policy.create', {
        'name': 'No clinic candidates', 'owner': 'FM coordinator', 'source': 'Constructed safety boundary',
        'starts_on': '2026-01-01', 'definition': {'rule': {'kind': 'restriction'}}})['record']
    job = h.command('approver', 'job.create', {'workspace_id': w['id'], 'kind': 'feasibility',
        'rule_changes': [{'policy_id': policy['id'], 'expected_revision': policy['revision']}]},
        revision=w['revision'])['job']
    assert process_one(h.app.state.engine)
    with pytest.raises(Problem) as error:
        activate(h, policy, job['id'], acknowledge=True)
    assert error.value.code == 'RULE_INTRODUCES_CONFLICT'


@pytest.mark.parametrize('context', [
    {'start': '2026-01-01', 'end': '2027-01-01', 'complete': True},
    {'start': '2025-01-01', 'end': '2028-01-01', 'complete': True},
    {'start': '2026-01-01', 'end': '2027-01-01', 'complete': False},
    {'start': '2026-01-01', 'end': '2027-01-01', 'complete': True, 'limit_exceeded': True},
])
@pytest.mark.parametrize('external_data_changed', [False, True])
def test_quota_metadata_and_changed_external_inputs_are_distinguished(h, monkeypatch, context, external_data_changed):
    import copy
    from packages.domain import feasibility
    from packages.domain.candidate_evidence import candidate_evidence
    w = h.shift(h.workspace())['workspace']
    baseline = h.snapshot(w)
    proposed = copy.deepcopy(baseline)
    proposed['quota_context'] = context
    if external_data_changed:
        proposed['availability'].append({'id': 'external-context', 'person_id': h.seed['people'][0],
            'kind': 'recorded_leave', 'start': '2025-01-01T08:00:00+03:00', 'end': '2025-01-01T16:00:00+03:00'})
    def solved(data, *args, **kwargs):
        return {'status': 'candidate_feasible', 'candidate_evidence': [candidate_evidence(data, pid, shift)
            for shift in data['shifts'] if shift['id'] in data['focus_ids'] for pid in data['people']]}
    monkeypatch.setattr(feasibility, 'generate', solved)
    result = feasibility.check({'baseline': baseline, 'proposed': proposed,
                                'check_seconds': 10, 'bindings': [], 'fingerprint': baseline['fingerprint']})
    assert result['full_feasibility_established']
    expected = [('QUOTA_SCOPE_LIMIT', 'error', None, None)] if context.get('limit_exceeded') else []
    assert [(f['code'], f['severity'], f['person_id'], f['shift_id'])
            for f in result['new_or_worse_findings']] == expected
    complete = context['complete'] and not context.get('limit_exceeded') and not external_data_changed
    assert result['comparison_complete'] is bool(complete)
    assert result['no_new_problems'] is bool(complete)


def test_harmless_block_quota_activates_without_override_when_loaded_inputs_are_identical(h):
    use_checked_activation(h)
    w = h.shift(h.workspace('Harmless block quota'))['workspace']
    policy = h.command('coordinator', 'policy.create', {
        'name': 'Three duties per block', 'owner': 'FM coordinator', 'source': 'Constructed quota metadata regression',
        'starts_on': '2026-01-01', 'definition': {'rule': {'kind': 'block_quota',
            'starts_on': '2026-10-01', 'ends_on': '2026-11-01', 'metric': 'duties',
            'comparison': 'maximum', 'amount': 3}}})['record']
    job = h.command('approver', 'job.create', {'workspace_id': w['id'], 'kind': 'feasibility',
        'rule_changes': [{'policy_id': policy['id'], 'expected_revision': policy['revision']}]},
        revision=w['revision'])['job']
    with transaction(h.app.state.engine) as db:
        frozen = db.get(m.Job, job['id']).input_snapshot
        assert 'quota_context' not in frozen['baseline'] and frozen['proposed']['quota_context']['complete']
        for collection in ('shifts', 'availability', 'people', 'memberships', 'grants'):
            assert frozen['baseline'][collection] == frozen['proposed'][collection]
    assert process_one(h.app.state.engine)
    result = h.get('approver', '/api/jobs/' + job['id'])['job']['result']
    assert result['comparison_complete'] and result['no_new_problems'], result
    assert result['new_or_worse_findings'] == []
    decision = h.command('approver', 'policy.activate', {'reason': 'No new quota problems',
        'check_job_ids': [job['id']]}, policy['id'], policy['revision'])
    assert decision['record']['status'] == 'active' and not decision['unresolved_acknowledged']
