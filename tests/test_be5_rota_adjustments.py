"""D16 extends the existing rota adjustment path; permanent rules never change."""
import copy
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services.planning import adjusted_rules
from apps.api.services.rota_adjustments import adjustment_review_items, remove_rejected_adjustments
from apps.worker.main import claim_job, prepare_deferred_generation
from packages.contracts import schemas as s
from packages.domain.conditions import active_rules, scope_applies
from packages.domain.rule_map import adjustment_safety_reason, weakens_safety
from packages.domain.time import aware
from .governance_support import identity
from .test_be5_governance import binding_fixture
from .test_rule_catalogue_api import approve, line, propose
from .test_catalogue_preview import state
from tests.legacy_lead import historical_type


def scoped_payload(policy, binding, person, **more):
    return {'policy_id': policy['id'], 'line_id': binding['id'], 'number': 'max', 'person_id': person,
            'mode': 'set', 'amount': 2, 'reason': 'Agreed workload for this rota only', **more}


@pytest.mark.parametrize('database', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_scoped_adjustment_applies_immediately_only_to_person_line_and_dates_and_is_undoable(request, database):
    h = request.getfixturevalue(database)
    binding, policy, rota = binding_fixture(h)
    before = h.snapshot(rota)
    value = scoped_payload(policy, binding, h.seed['people'][0])
    result = h.command('coordinator', 'workspace.rule_adjust', value, rota['id'], rota['revision'])
    rota = result['workspace']
    stored = rota['rule_adjustments'][0]
    assert stored['id'] and stored['reason'] == value['reason']
    assert stored['starts_on'] == rota['starts_on'] and stored['ends_on'] == rota['ends_on']
    assert not [f for f in result['validation']['findings'] if f.get('rule_id') == policy['id']]
    snapshot = h.snapshot(rota)
    resolved = active_rules(snapshot['policies'], context=snapshot)
    for pid, expected in ((h.seed['people'][0], 2), (h.seed['people'][1], 1)):
        a, b = aware('2026-10-04T08:00:00+02:00'), aware('2026-10-04T12:00:00+02:00')
        matches = [p for p in resolved if p['id'] == policy['id'] and p['starts_on'] <= '2026-10-04'
                   and (not p.get('ends_on') or '2026-10-04' < p['ends_on']) and
                   scope_applies(snapshot, p['definition']['scope'], pid, snapshot['shifts'][0], a, b)]
        assert [p['definition']['rule']['maximum'] for p in matches] == [expected]
    mapped = h.get('coordinator', f"/api/workspaces/{rota['id']}/rule-map")
    entry = next(row for row in mapped['rules'] if row['id'] == policy['id'])
    assert entry['scoped_adjustments'][0]['reason'] == value['reason']
    assert entry['lines'][0]['id'] == binding['id']
    job = h.command('coordinator', 'job.create', {'workspace_id': rota['id'], 'kind': 'generation'}, revision=rota['revision'])['job']
    with transaction(h.app.state.engine) as db:
        # 18b89db3e deliberately defers the full generation graph until worker lease;
        # verify the adjustment identity after that bounded preparation step.
        assert db.get(m.Job, job['id']).input_snapshot['_deferred_generation']
        assert 'policies' not in db.get(m.Job, job['id']).input_snapshot
        claim = claim_job(db)
        assert claim and claim['id'] == job['id']
    prepare_deferred_generation(h.app.state.engine, claim, h.settings)
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Job, job['id']).input_snapshot['policies'] == snapshot['policies']
        assert db.get(m.Policy, policy['id']).definition == policy['definition']
        event = db.scalar(select(m.AuditEvent).where(m.AuditEvent.action == 'workspace.rule_adjust', m.AuditEvent.target_id == rota['id']))
        assert event.reason == value['reason']
    undone = h.command('coordinator', 'workspace.undo', {'reason': 'Undo scoped workload'}, rota['id'], rota['revision'])['workspace']
    assert not undone['rule_adjustments'] and h.snapshot(undone)['policies'] == before['policies']


def test_multiple_scopes_coexist_replace_by_scope_and_clear_only_the_selected_scope(h):
    binding, policy, rota = binding_fixture(h)
    first = scoped_payload(policy, binding, h.seed['people'][0], starts_on='2026-10-04', ends_on='2026-10-06')
    second = scoped_payload(policy, binding, h.seed['people'][0], starts_on='2026-10-06', ends_on='2026-10-11', amount=3)
    third = scoped_payload(policy, binding, h.seed['people'][1], amount=4)
    for value in (first, second, third):
        rota = h.command('coordinator', 'workspace.rule_adjust', value, rota['id'], rota['revision'])['workspace']
    original_id = rota['rule_adjustments'][0]['id']
    rota = h.command('coordinator', 'workspace.rule_adjust', {**first, 'amount': 5}, rota['id'], rota['revision'])['workspace']
    assert len(rota['rule_adjustments']) == 3 and rota['rule_adjustments'][-1]['id'] == original_id
    refused = h.command('coordinator', 'workspace.rule_adjust', {**first, 'ends_on': '2026-10-07'}, rota['id'], rota['revision'], status=409)
    assert refused['error']['code'] == 'ADJUSTMENT_OVERLAP'
    rota = h.command('coordinator', 'workspace.rule_adjust', {**first, 'mode': 'clear', 'amount': None}, rota['id'], rota['revision'])['workspace']
    assert len(rota['rule_adjustments']) == 2 and original_id not in {r['id'] for r in rota['rule_adjustments']}


def test_projection_retains_source_strength_precedence_and_dates_without_changing_other_slots():
    _assert_projection_retains_source_strength_precedence_and_dates('max')


def test_projection_retains_source_strength_precedence_and_dates_for_minimum_slot():
    _assert_projection_retains_source_strength_precedence_and_dates('min')


def _assert_projection_retains_source_strength_precedence_and_dates(number):
    person_id, policy_id = str(uuid4()), str(uuid4())
    binding = line(numbers={'min': {'value': 1, 'level': 'mandatory'}, 'max': {'value': 4, 'level': 'high'}},
                   starts_on='2026-10-01', ends_on='2026-11-01')
    policy = {'id': policy_id, 'status': 'active', 'starts_on': '2026-01-01', 'ends_on': None,
              'definition': {'rule': {'kind': 'catalogue', 'id': 'hours_per_week', 'lines': [binding]}}}
    entry = {**scoped_payload(policy, binding, person_id, number=number), 'id': str(uuid4()),
             'starts_on': '2026-10-10', 'ends_on': '2026-10-20'}
    original = copy.deepcopy(policy)
    result = adjusted_rules(policy, [entry])
    assert policy == original
    copies = active_rules([result])
    minimum = [p for p in copies if p['template_line']['slot'] == 'min']
    maximum = [p for p in copies if p['template_line']['slot'] == 'max']
    assert maximum and all(p['definition']['severity'] == 'advisory' and p['definition']['strength'] == 'high' for p in maximum)
    assert minimum and all(p['definition']['severity'] == 'mandatory' for p in minimum)
    measures = ('kind', 'metric', 'assignment_type_ids', 'participation', 'overtime',
                'window_alignment', 'window_days', 'window_anchor_on', 'repeat')
    authored = active_rules([policy])[0]['definition']['rule']
    for bounds, comparison, amount, slot in ((minimum, 'minimum', 1, 'min'), (maximum, 'maximum', 4, 'max')):
        assert {p['definition']['rule']['amount'] for p in bounds} == ({amount, 2} if slot == number else {amount})
        for p in bounds:
            bound = p['definition']['rule']
            assert (bound['kind'], bound['metric'], bound['comparison']) == ('block_quota', 'scheduled_hours', comparison)
            assert {key: bound[key] for key in measures} == {key: authored[key] for key in measures}
            assert (bound['starts_on'], bound['ends_on']) == (p['starts_on'], p['ends_on'])
    assert all(p['template_line']['id'] == binding['id'] and p['template_line']['line'] == 0 for p in copies)
    split, unchanged = (minimum, maximum) if number == 'min' else (maximum, minimum)
    assert sorted((p['starts_on'], p['ends_on']) for p in split) == [
        ('2026-10-01', '2026-10-10'), ('2026-10-10', '2026-10-20'),
        ('2026-10-10', '2026-10-20'), ('2026-10-20', '2026-11-01')]
    assert [(p['starts_on'], p['ends_on']) for p in unchanged] == [('2026-10-01', '2026-11-01')]


@pytest.mark.parametrize('version', [1, 2])
@pytest.mark.parametrize('number', ['min', 'max'])
def test_days_in_a_row_adjustment_preserves_range_kind_and_mandatory_limit(version, number):
    binding = line(numbers={'min': {'value': 2, 'level': 'high'}, 'max': {'value': 4, 'level': 'high'}},
                   starts_on='2026-10-01', ends_on='2026-11-01')
    hard = line(numbers={'max': {'value': 6, 'level': 'mandatory'}})
    policy = {'id': str(uuid4()), 'status': 'active', 'starts_on': '2026-01-01', 'ends_on': None,
              'definition': {'rule': {'kind': 'catalogue', 'catalogue_version': version, 'id': 'days_in_a_row',
                                      'lines': [binding, hard]}}}
    entry = {**scoped_payload(policy, binding, str(uuid4()), number=number, amount=3), 'id': str(uuid4()),
             'starts_on': '2026-10-10', 'ends_on': '2026-10-20'}
    original = copy.deepcopy(policy)
    copies = active_rules([adjusted_rules(policy, [entry])])
    assert policy == original
    runs = [p for p in copies if p['template_line']['id'] == binding['id']]
    assert all((p['kind'], p['definition']['severity'], p['definition']['strength']) == ('run_length', 'advisory', 'high')
               for p in runs)
    field, amounts = ('minimum', [2, 2, 2, 3]) if number == 'min' else ('maximum', [3, 4, 4, 4])
    assert sorted(p['definition']['rule'][field] for p in runs if p['template_line']['slot'] == number) == amounts
    [unchanged] = [p['definition']['rule'] for p in runs if p['template_line']['slot'] != number]
    assert (unchanged['minimum'], unchanged['maximum']) == ((None, 4) if number == 'min' else (2, None))
    [limit] = [p for p in copies if p['template_line']['id'] == hard['id']]
    assert (limit['kind'], limit['definition']['severity'], limit['definition']['rule']['maximum']) == (
        'max_consecutive_days', 'mandatory', 6)


def test_days_in_a_row_minimum_adjustment_keeps_a_mandatory_maximum_on_the_same_line():
    binding = line(numbers={'min': {'value': 2, 'level': 'medium'}, 'max': {'value': 4, 'level': 'mandatory'}},
                   settings={'max_consecutive_days': {'include_overtime': False}})
    policy = {'id': str(uuid4()), 'status': 'active', 'starts_on': '2026-01-01', 'ends_on': None,
              'definition': {'rule': {'kind': 'catalogue', 'catalogue_version': 2, 'id': 'days_in_a_row',
                                      'lines': [binding]}}}
    entry = {**scoped_payload(policy, binding, str(uuid4()), number='min', amount=3), 'id': str(uuid4()),
             'starts_on': '2026-10-10', 'ends_on': '2026-10-20'}
    [before] = [p['definition'] for p in active_rules([policy]) if p['template_line']['slot'] == 'max']
    [after] = [p['definition'] for p in active_rules([adjusted_rules(policy, [entry])]) if p['template_line']['slot'] == 'max']
    assert after == before
    assert after['severity'] == 'mandatory'
    assert after['rule']['kind'] == 'max_consecutive_days'


@pytest.mark.parametrize(('number', 'duties', 'expected_status'), [
    pytest.param('max', (1, 1), 'INFEASIBLE', id='maximum'),
    pytest.param('min', (1, 0, 0), 'OPTIMAL', id='minimum'),
])
def test_cp_sat_enforces_person_scoped_duties_per_month_quota(h, number, duties, expected_status):
    from ortools.sat.python import cp_model

    from packages.domain.cp_sat_quotas import add_quotas
    from packages.domain.validation import evaluate

    people = h.seed['people'][:2]
    adjusted, other = people
    first, last = '2026-10-01', '2026-11-01'
    who = {'conditions': [{'field': 'person_ids', 'values': people}]}
    binding = line(who=who, starts_on=first, ends_on=last, numbers={number: {'value': 1, 'level': 'mandatory'}})
    settings = {'block_quota': {'window_alignment': 'calendar_month'}}
    policy = approve(h, propose(h, 'duties_per_month', [binding], settings=settings)['record'])
    rota = h.workspace(start=first, end=last)
    for day in range(4, 4 + len(duties)):
        rota = h.shift(rota, start=f'2026-10-{day:02}T08:00:00+02:00',
                       end=f'2026-10-{day:02}T12:00:00+02:00', people=[])['workspace']
    rota = h.command('coordinator', 'workspace.rule_adjust', scoped_payload(policy, binding, adjusted, number=number),
                     rota['id'], rota['revision'])['workspace']
    data = h.snapshot(rota)
    data['policies'] = [row for row in data['policies'] if row['id'] == policy['id']]
    report = evaluate(data)['quota_report']
    assert report['complete']
    assert {row['person_id']: row['amount'] for row in report['rows']} == {adjusted: 2, other: 1}

    model = cp_model.CpModel()
    by_person = {person: [] for person in people}
    shifts = sorted(data['shifts'], key=lambda shift: shift['start'])
    for shift, index in zip(shifts, duties, strict=True):
        person = people[index]
        participant = {'person_id': person, 'start': shift['start'], 'end': shift['end'], 'participation': 'staff'}
        by_person[person].append((shift, participant, None, None, model.new_constant(1)))
    assert add_quotas(model, data, by_person, None) == []
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.max_time_in_seconds = 5
    assert solver.status_name(solver.solve(model)) == expected_status


@pytest.mark.parametrize('version', [1, 2])
def test_a_stored_companion_rule_without_a_trigger_still_resolves_with_a_stricter_adjustment(version):
    from packages.domain.solver_rules import definition_issues
    # Rules stored before a trigger was required: snapshots, adjustments and the rule-check job keep reading them.
    binding = line(numbers={'min': {'value': 1, 'level': 'mandatory'}})
    policy = {'id': str(uuid4()), 'status': 'active', 'starts_on': '2026-01-01', 'ends_on': None,
              'definition': {'rule': {'kind': 'catalogue', 'id': 'companion_cover',
                                      'catalogue_version': version, 'lines': [binding]}}}
    assert not definition_issues(policy['definition'])
    whole = {'id': str(uuid4()), 'policy_id': policy['id'], 'mode': 'set', 'amount': 2, 'reason': 'Busier rota'}
    scoped = {'id': str(uuid4()), 'policy_id': policy['id'], 'line_id': binding['id'], 'number': 'min', 'person_id': None,
              'mode': 'set', 'amount': 2, 'starts_on': '2026-10-10', 'ends_on': '2026-10-20', 'reason': 'Busier weeks'}
    # A safety rule is never adjusted as a whole (test_catalogue_safety_rules_refuse_rota_adjustments); a line may tighten.
    assert weakens_safety(policy, whole) and adjusted_rules(copy.deepcopy(policy), [whole]) == policy
    assert not weakens_safety(policy, scoped)
    assert weakens_safety(policy, {**scoped, 'amount': 0}) and weakens_safety(policy, {**scoped, 'mode': 'off'})
    for entry, minimum in ((whole, 1), (scoped, 2)):
        copies = active_rules([adjusted_rules(copy.deepcopy(policy), [entry])])
        assert copies and all(p['kind'] == 'minimum_cover' and p['definition']['severity'] == 'mandatory' for p in copies)
        assert any(p['definition']['rule']['minimum'] == minimum for p in copies)


def catalogue_policy(catalogue_id, version, binding, settings=None):
    rule = {'kind': 'catalogue', 'id': catalogue_id, 'catalogue_version': version, 'lines': [binding], **(
        {'settings': settings} if settings else {})}
    return {'id': str(uuid4()), 'status': 'active', 'starts_on': '2026-01-01', 'ends_on': None, 'definition': {'rule': rule}}


def line_entry(policy, binding, number, amount, person=None):
    return {'id': str(uuid4()), 'policy_id': policy['id'], 'line_id': binding['id'], 'number': number, 'person_id': person,
            'mode': 'set', 'amount': amount, 'starts_on': '2026-10-10', 'ends_on': '2026-10-20', 'reason': 'Busier weeks'}


@pytest.mark.parametrize('catalogue_id,version,number,value,stricter', [
    ('people_per_session', 1, 'max', 2, 1), ('people_per_session', 2, 'max', 2, 1), ('people_per_session', 1, 'min', 1, 2),
    ('companion_cover', 1, 'min', 1, 2), ('companion_cover', 2, 'min', 1, 2), ('spread_evenly', 2, 'max', 2, 1)])
def test_a_count_safety_line_tightens_for_everyone_but_never_for_one_person(catalogue_id, version, number, value, stricter):
    binding = line(numbers={number: {'value': value, 'level': 'mandatory'}})
    policy = catalogue_policy(catalogue_id, version, binding)
    assert not weakens_safety(policy, line_entry(policy, binding, number, stricter))
    # Split by person, everyone else keeps the original number without counting P: max 2, then P max 1, admits 3.
    split = line_entry(policy, binding, number, stricter, person=str(uuid4()))
    assert weakens_safety(policy, split) and adjusted_rules(copy.deepcopy(policy), [split]) == policy


def test_a_scoped_safety_number_compares_only_in_a_known_direction_of_its_own_field(monkeypatch):
    from packages.contracts.rule_catalogue import CATALOGUE_BY_ID

    binding = line(numbers={'max': {'value': 2, 'level': 'mandatory'}})
    cap = catalogue_policy('people_per_session', 1, binding)
    assert not weakens_safety(cap, line_entry(cap, binding, 'max', 1))
    assert weakens_safety(cap, line_entry(cap, binding, 'max', 3))
    rest = line(numbers={'min': {'value': 12}})
    rest_rule = catalogue_policy('rest_between_duties', 1, rest)
    assert not weakens_safety(rest_rule, line_entry(rest_rule, rest, 'min', 14, person=str(uuid4())))
    assert weakens_safety(rest_rule, line_entry(rest_rule, rest, 'min', 10))
    supervisor = line(numbers={'max': {'value': 2}})
    supervision = catalogue_policy('supervision', 1, supervisor, {'supervision_limit': {'mode': 'capacity'}})
    assert not weakens_safety(supervision, line_entry(supervision, supervisor, 'max', 1))
    assert weakens_safety(supervision, line_entry(supervision, supervisor, 'max', 3))
    no_number = line(numbers={'apply': {}})
    restriction = catalogue_policy('keep_off', 1, no_number)
    assert weakens_safety(restriction, line_entry(restriction, no_number, 'apply', 1))
    monkeypatch.setitem(CATALOGUE_BY_ID['people_per_session']['numbers']['max'][0], 'field', 'minimum')
    assert weakens_safety(cap, line_entry(cap, binding, 'max', 1))  # The slot writes another field.


def test_a_person_scoped_cap_on_a_count_safety_rule_is_refused_by_the_command(h):
    binding = line(numbers={'max': {'value': 2}})
    policy = approve(h, propose(h, 'people_per_session', [binding])['record'])
    rota = h.shift(h.workspace())['workspace']
    value = {**scoped_payload(policy, binding, h.seed['people'][0]), 'amount': 1}
    refused = h.command('coordinator', 'workspace.rule_adjust', value, rota['id'], rota['revision'], status=409)
    assert refused['error']['code'] == 'SAFETY_RULE'
    assert h.detail(rota)['workspace']['rule_adjustments'] == []
    rota = h.command('coordinator', 'workspace.rule_adjust', {**value, 'person_id': None}, rota['id'], rota['revision'])['workspace']
    resolved = [p for p in active_rules(h.snapshot(rota)['policies']) if p['id'] == policy['id']]
    assert resolved and any(p['definition']['rule']['maximum'] == 1 for p in resolved)


@pytest.mark.parametrize('version', [1, 2])
def test_companion_cover_refuses_a_person_adjustment_but_applies_it_to_everyone(h, version):
    binding = line(numbers={'min': {'value': 1}}, settings={'minimum_cover': {'when_person_ids': h.seed['people'][:1]}})
    policy = approve(h, propose(h, 'companion_cover', [binding], catalogue_version=version)['record'])
    rota = h.shift(h.workspace())['workspace']
    value = scoped_payload(policy, binding, h.seed['people'][1], number='min')
    refused = h.command('coordinator', 'workspace.rule_adjust', value, rota['id'], rota['revision'], status=409)
    assert refused['error']['code'] == 'SAFETY_RULE'
    assert h.detail(rota)['workspace']['rule_adjustments'] == []
    rota = h.command('coordinator', 'workspace.rule_adjust', {**value, 'person_id': None}, rota['id'], rota['revision'])['workspace']
    resolved = [p for p in active_rules(h.snapshot(rota)['policies']) if p['id'] == policy['id']]
    assert any(p['definition']['rule']['minimum'] == 2 for p in resolved)


def test_rule_map_explains_why_a_stored_person_adjustment_no_longer_applies(h):
    binding = line(numbers={'max': {'value': 1, 'level': 'mandatory'}})
    policy = approve(h, propose(h, 'spread_evenly', [binding], catalogue_version=2)['record'])
    rota = h.workspace()
    value = scoped_payload(policy, binding, None, amount=0)
    rota = h.command('coordinator', 'workspace.rule_adjust', value, rota['id'], rota['revision'])['workspace']
    [saved] = rota['rule_adjustments']
    legacy = {**saved, 'id': str(uuid4()), 'person_id': h.seed['people'][0], 'amount': 1,
              'reason': 'Saved before person adjustments were refused'}
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Workspace, rota['id']).rule_adjustments = [legacy, saved]
    mapped = h.get('coordinator', f"/api/workspaces/{rota['id']}/rule-map")
    entry = next(row for row in mapped['rules'] if row['id'] == policy['id'])
    ignored, applies = entry['scoped_adjustments']
    assert ignored['id'] == legacy['id'] and ignored['reason'] == legacy['reason'] and not ignored['applied']
    assert ignored['unapplied_reason'] == 'This rule counts people together, so an adjustment must apply to everyone on the line.'
    assert applies['id'] == saved['id'] and applies['applied'] and applies['unapplied_reason'] is None
    assert h.detail(rota)['workspace']['rule_adjustments'] == [legacy, saved]


def test_command_adds_a_cap_where_the_safety_line_has_no_limit(h):
    binding = line(numbers={'min': {'value': 1}, 'max': {'value': None}})
    policy = approve(h, propose(h, 'people_per_session', [binding], catalogue_version=2)['record'])
    rota = h.shift(h.workspace(), people=h.seed['people'][:2])['workspace']
    assert not [f for f in rota['validation']['findings'] if f.get('rule_id') == policy['id']]
    result = h.command('coordinator', 'workspace.rule_adjust', scoped_payload(policy, binding, None, amount=1),
                       rota['id'], rota['revision'])
    [limit] = [f for f in result['validation']['findings'] if f.get('rule_id') == policy['id']]
    assert limit['code'] == 'SCOPED_PARTICIPANT_LIMIT' and limit['severity'] == 'error'
    assert limit['detail']['maximum'] == 1


@pytest.mark.parametrize('key,strict,loose', [('min', 2, 0), ('max', 1, 3)])
def test_team_lead_counts_are_never_adjusted_for_a_rota(key, strict, loose):
    for original in ((1 if key == 'min' else 2), None):
        binding = line(numbers={key: {'value': original}})
        policy = catalogue_policy('team_leads', 2, binding)
        for amount in (strict, loose):
            entry = line_entry(policy, binding, key, amount)
            assert adjustment_safety_reason(policy, entry) == 'Change team lead counts in the department rule.'
            assert adjusted_rules(copy.deepcopy(policy), [entry]) == policy


@pytest.mark.parametrize('kind,key,field,base,strict,loose', [
    ('supervision', 'max', 'maximum', 2, 1, 3),
])
def test_safety_adjustment_uses_its_declared_slot_direction(kind, key, field, base, strict, loose):
    for original in (base, None):
        binding = line(numbers={key: {'value': original}})
        policy = catalogue_policy(kind, 2, binding)
        entry = line_entry(policy, binding, key, strict)
        assert not weakens_safety(policy, entry)
        projected = adjusted_rules(policy, [entry])
        assert any(p['definition']['rule'][field] == strict for p in active_rules([projected]))
        assert policy['definition']['rule']['lines'][0]['numbers'][key]['value'] == original
        assert weakens_safety(policy, {**entry, 'mode': 'off'})
        if original is not None:
            assert weakens_safety(policy, {**entry, 'amount': loose})


def test_shared_rejection_helpers_preserve_other_rows_and_support_legacy_ids():
    rota = SimpleNamespace(id=str(uuid4()), rule_adjustments=[{'policy_id': str(uuid4()), 'reason': 'First'},
        {'id': str(uuid4()), 'policy_id': str(uuid4()), 'reason': 'Second'}],
        target_overrides=[{'policy_id': str(uuid4()), 'person_id': str(uuid4()), 'reason': 'Target'}])
    items = adjustment_review_items(rota)
    assert items == adjustment_review_items(rota) and len({i['id'] for i in items}) == 3
    items[0]['source']['reason'] = 'Changed copy'
    assert rota.rule_adjustments[0]['reason'] == 'First'
    assert set(remove_rejected_adjustments(rota, [items[0]['id'], items[2]['id'], str(uuid4())])) == {items[0]['id'], items[2]['id']}
    assert len(rota.rule_adjustments) == 1 and rota.rule_adjustments[0]['reason'] == 'Second' and not rota.target_overrides


def test_department_scale_person_projection_stays_disjoint_with_bounded_conditions():
    people = [str(uuid4()) for _ in range(150)]
    binding = line(numbers={'max': {'value': 1, 'level': 'high'}}, starts_on='2026-10-01', ends_on='2026-11-01')
    policy = {'id': str(uuid4()), 'status': 'active', 'starts_on': '2026-01-01', 'ends_on': None,
              'definition': {'rule': {'kind': 'catalogue', 'id': 'duties_per_week', 'lines': [binding]}}}
    entries = [{**scoped_payload(policy, binding, pid), 'id': str(uuid4()),
                'starts_on': '2026-10-01', 'ends_on': '2026-11-01'} for pid in people]
    result = adjusted_rules(policy, entries)
    copies = active_rules([result])
    assert len(result['definition']['rule']['lines']) == len(copies) == len(people) + 1
    assert all(p['template_line']['id'] == binding['id'] and p['template_line']['line'] == 0
               and p['definition']['strength'] == 'high' for p in copies)
    def depth(tree):
        return 1 + max((depth(row) for row in (tree or {}).get('conditions', [])), default=0)
    assert max(depth(row.get('who')) for row in result['definition']['rule']['lines']) <= 3
    a, b = aware('2026-10-04T08:00:00+02:00'), aware('2026-10-04T12:00:00+02:00')
    for pid, maximum in ((people[0], 2), (people[-1], 2), (str(uuid4()), 1)):
        assert [p['definition']['rule']['maximum'] for p in copies
                if scope_applies({'organisation': {'timezone': 'Etc/GMT-2'}}, p['definition']['scope'], pid, None, a, b)] == [maximum]


def preview(h, rota, adjustment, status=200, **more):
    response = h.client('coordinator').post(f"/api/workspaces/{rota['id']}/adjustment-effect", json={
        'expected_revision': rota['revision'], 'adjustment': adjustment, **more})
    assert response.status_code == status, response.text
    return response.json()


def test_effect_projection_uses_owned_fix_list_hook_without_inventing_a_delta(monkeypatch):
    from apps.api.services.rule_effects import effect_projection
    from packages.domain import rota_summary
    data, validation = {'focus_ids': [], 'shifts': []}, {'findings': []}
    monkeypatch.delattr(rota_summary, 'fix_list_effect_projection', raising=False)
    assert 'fix_list_delta' not in effect_projection(data, validation, data, validation)
    calls = []
    projected = {'before': {'validation': validation, 'summary': {}, 'fix_list': {'causes': [{'id': 'before'}]}},
                 'after': {'validation': validation, 'summary': {}, 'fix_list': {'causes': [{'id': 'after'}]}},
                 'fix_list_delta': {'cleared': ['before'], 'new': ['after']}}
    def hook(*args):
        calls.append(args)
        return projected
    monkeypatch.setattr(rota_summary, 'fix_list_effect_projection', hook, raising=False)
    result = effect_projection(data, validation, data, validation)
    assert calls == [(data, validation, data, validation)]
    assert {key: result[key] for key in projected} == projected
    assert result['cleared_checks'] == result['new_must_checks'] == 0 and result['effect']['status'] == 'ready'


@pytest.mark.parametrize('database', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_adjustment_effect_is_read_only_and_matches_command_then_replacement_and_clear(request, database):
    h = request.getfixturevalue(database)
    binding, policy, rota = binding_fixture(h)
    value = scoped_payload(policy, binding, h.seed['people'][0])
    stored, detail = state(h), h.detail(rota)
    effect = preview(h, rota, value)
    assert effect['preview'] and not effect['committed'] and effect['cleared_checks'] == 1
    assert effect['new_must_checks'] == 0 and effect['effect']['status'] == 'ready'
    assert state(h) == stored and h.detail(rota) == detail
    assert effect['fingerprint'] == h.snapshot(rota)['fingerprint']
    saved = h.command('coordinator', 'workspace.rule_adjust', value, rota['id'], rota['revision'])
    rota = saved['workspace']
    assert saved['validation']['findings'] == effect['after']['validation']['findings']
    replaced = preview(h, rota, {**value, 'amount': 3})
    assert replaced['before']['validation']['findings'] == saved['validation']['findings']
    assert replaced['effect']['effect'] == 'no_change'
    clear = preview(h, rota, {**value, 'mode': 'clear', 'amount': None})
    assert clear['new_must_checks'] == 1 and clear['cleared_checks'] == 0
    assert h.detail(rota)['workspace']['rule_adjustments'] == rota['rule_adjustments']
    preview(h, {**rota, 'revision': rota['revision'] - 1}, value, status=409)
    h.command('coordinator', 'workspace.archive', {'reason': 'Discard preview fixture'}, rota['id'], rota['revision'])
    preview(h, {**rota, 'revision': rota['revision'] + 1}, value, status=409)


def test_cap_fit_uses_eligibility_current_absence_and_joint_overlap_without_saving(h):
    binding, policy, rota = binding_fixture(h)
    for _ in range(2):
        rota = h.shift(rota, start='2026-10-06T08:00:00+02:00', end='2026-10-06T12:00:00+02:00', people=[])['workspace']
    h.command('coordinator', 'availability.record', {'person_id': h.seed['people'][2], 'kind': 'actual_absence',
        'start': '2026-10-06T00:00:00+02:00', 'end': '2026-10-07T00:00:00+02:00',
        'private_reason': 'Private absence must never appear in ranked fit'})
    value = scoped_payload(policy, binding, h.seed['people'][0], amount=3)
    stored, detail = state(h), h.detail(rota)
    result = preview(h, rota, value, fit_person_ids=h.seed['people'])
    fit = result['ranked_fit']
    assert fit['complete'] and not fit['optimal']
    assert {row['person_id'] for row in fit['candidates']} == set(h.seed['people'][:2])
    assert all(row['eligible_open_places'] == len(row['shift_ids']) == 1 and row['new_must_checks'] == 0
               and row['estimated'] for row in fit['candidates'])
    assert fit['candidates'][0]['person_id'] == h.seed['people'][0]
    assert fit['excluded'] == [{'person_id': h.seed['people'][2], 'code': 'NO_ELIGIBLE_OPEN_PLACES'}]
    assert result['after']['summary']['places_open'] == result['before']['summary']['places_open'] == 2
    assert state(h) == stored and h.detail(rota) == detail
    assert 'Private absence' not in str(result)
    preview(h, rota, value, status=422, fit_person_ids=[h.seed['people'][0]] * 2)
    preview(h, rota, value, status=404, fit_person_ids=[str(uuid4())])
    preview(h, rota, {**value, 'mode': 'clear', 'amount': None}, status=422, fit_person_ids=h.seed['people'])


def test_cap_fit_excludes_full_lead_only_sessions_from_open_place_ranking(h):
    binding, policy, rota = binding_fixture(h)
    typ = historical_type(h, {'name': 'Lead-only ranked fit', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 2, 'maximum': 2}],
                       'lead': {'minimum': 1, 'maximum': 1,
                                'capability_ids': [h.seed['supervisor_capability']], 'category_ids': []}}})['id']
    full = h.shift(rota, start='2026-10-07T08:00:00+02:00', end='2026-10-07T12:00:00+02:00',
                   typ=typ, people=h.seed['people'][1:])['workspace']
    lead_shift_id = h.detail(full)['shifts'][-1]['id']
    result = preview(h, full, scoped_payload(policy, binding, h.seed['people'][0], amount=3),
                     fit_person_ids=h.seed['people'])
    fit = result['ranked_fit']
    assert all(lead_shift_id not in row['shift_ids'] for row in fit['candidates'])


def test_mixed_catalogue_classifies_only_the_binding_slot_and_keeps_safety_lines():
    binding = line(numbers={'max': {'value': 1}}, starts_on='2026-10-01', ends_on='2026-11-01')
    protected = line(numbers={'apply': {}}, starts_on='2026-10-01', ends_on='2026-11-01')
    policy = {'id': str(uuid4()), 'status': 'active', 'starts_on': '2026-01-01', 'ends_on': None,
              'definition': {'rule': {'kind': 'catalogue', 'catalogue_version': 2, 'id': 'workload_limit',
                                     'lines': [binding, protected]}}}
    entry = {**scoped_payload(policy, binding, str(uuid4())), 'id': str(uuid4()),
             'starts_on': '2026-10-04', 'ends_on': '2026-10-11'}
    assert not weakens_safety(policy, entry)
    result = adjusted_rules(policy, [entry])
    assert any(p['definition']['rule']['kind'] == 'restriction' for p in active_rules([result]))
    unsafe = {**entry, 'line_id': protected['id'], 'number': 'apply', 'mode': 'off'}
    assert weakens_safety(policy, unsafe) and adjusted_rules(policy, [unsafe]) == policy


def test_spread_adjustment_refuses_a_person_but_allows_the_whole_line(h):
    binding = line(numbers={'max': {'value': 1, 'level': 'mandatory'}})
    policy = approve(h, propose(h, 'spread_evenly', [binding], catalogue_version=2)['record'])
    rota = h.workspace()
    adjustment = scoped_payload(policy, binding, h.seed['people'][0], amount=0)
    refused = h.command('coordinator', 'workspace.rule_adjust', adjustment, rota['id'], rota['revision'], status=409)
    assert refused['error']['code'] == 'SAFETY_RULE'
    assert preview(h, rota, adjustment, status=409)['error']['code'] == 'SAFETY_RULE'
    assert not h.detail(rota)['workspace']['rule_adjustments']

    group = {**adjustment, 'person_id': None}
    saved = h.command('coordinator', 'workspace.rule_adjust', group, rota['id'], rota['revision'])['workspace']
    [row] = saved['rule_adjustments']
    assert row['person_id'] is None and row['amount'] == 0


def test_scopes_cannot_silently_override_whole_rule_pause_or_overlapping_everyone_scope(h):
    binding, policy, rota = binding_fixture(h)
    value = scoped_payload(policy, binding, h.seed['people'][0])
    pause = {'policy_id': policy['id'], 'mode': 'off', 'reason': 'Pause whole rule'}
    rota = h.command('coordinator', 'workspace.rule_adjust', pause, rota['id'], rota['revision'])['workspace']
    h.command('coordinator', 'workspace.rule_adjust', value, rota['id'], rota['revision'], status=409)
    rota = h.command('coordinator', 'workspace.rule_adjust', {**pause, 'mode': 'clear'}, rota['id'], rota['revision'])['workspace']
    rota = h.command('coordinator', 'workspace.rule_adjust', value, rota['id'], rota['revision'])['workspace']
    h.command('coordinator', 'workspace.rule_adjust', pause, rota['id'], rota['revision'], status=409)
    h.command('coordinator', 'workspace.rule_adjust', {**value, 'person_id': None}, rota['id'], rota['revision'], status=409)


def test_scoped_commands_refuse_safety_invalid_scope_and_unprivileged_roles(h):
    binding, policy, rota = binding_fixture(h)
    value = scoped_payload(policy, binding, h.seed['people'][0])
    for role in s.ROLE_NAMES:
        if role not in h.seed['identities']:
            identity(h, role, [role])
        if role not in ('admin', 'coordinator'):
            h.command(role, 'workspace.rule_adjust', value, rota['id'], rota['revision'], status=403)
        response = h.client(role).post(f"/api/workspaces/{rota['id']}/adjustment-effect", json={
            'expected_revision': rota['revision'], 'adjustment': value})
        assert response.status_code == (200 if role in ('admin', 'coordinator') else 403), response.text
    for extra in ({'line_id': str(uuid4())}, {'starts_on': '2026-10-01', 'ends_on': '2026-10-11'},
                  {'starts_on': '2026-10-06'}, {'number': 'apply'}, {'reason': ''}):
        h.command('coordinator', 'workspace.rule_adjust', {**value, **extra}, rota['id'], rota['revision'], status=422)
    safety_line = line(numbers={'min': {'value': 12}})
    safety = approve(h, propose(h, 'rest_between_duties', [safety_line])['record'])
    refused = h.command('coordinator', 'workspace.rule_adjust', {**value, 'policy_id': safety['id'],
        'line_id': safety_line['id'], 'number': 'min', 'amount': 0}, rota['id'], rota['revision'], status=409)
    assert refused['error']['code'] == 'SAFETY_RULE'
    rejected = preview(h, rota, {**value, 'policy_id': safety['id'], 'line_id': safety_line['id'],
        'number': 'min', 'amount': 0}, status=409)
    assert rejected['error']['code'] == 'SAFETY_RULE'


@pytest.mark.parametrize('field,value', [('wish_priority_decay', 0.8), ('wish_granted_credit', 1), ('wish_history_periods', 2)])
def test_wish_priority_policy_cannot_be_overridden_for_a_generation_run(h, field, value):
    rota = h.shift(h.workspace())['workspace']
    refused = h.command('coordinator', 'job.create', {'workspace_id': rota['id'], 'kind': 'generation',
        'generation_options': {'scoring': {field: value}}}, revision=rota['revision'], status=422)
    assert refused['error']['code'] == 'DEPARTMENT_OPTIONS_ONLY'
