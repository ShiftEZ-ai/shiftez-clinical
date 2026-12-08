"""Extra cover is optional headcount, filled automatically only as permitted overtime."""
from tests.historical_staffing import retained_staffing
import copy
import uuid

import pytest
from ortools.sat.python import cp_model
from pydantic import ValidationError

from apps.api import models as m
from apps.api.db import transaction
from apps.api.serialization import job_outcome, job_result_metadata, record
from apps.api.snapshots import domain_snapshot
from packages.contracts.schemas import TypeDefinition
from packages.domain.cp_sat import generate as cp_sat_generate
from packages.domain.generation import allocation_settings, generate as greedy_generate
from packages.domain.rota_summary import rota_summary
from packages.domain.solver_control import SolverControl
from tests.legacy_lead import version_historical_lead
from packages.domain.validation import evaluate, finding_observations


@pytest.fixture(params=[greedy_generate, cp_sat_generate], ids=['greedy', 'cp_sat'])
def generate(request):
    return request.param


def extra_type(h, unfilled='open', **definition):
    value = {
        'name': 'Synthetic extra-cover duty', 'starts_on': '2020-01-01',
        'definition': {'extra_cover': True, 'extra_cover_unfilled': unfilled,
                       'requirements': [{'minimum': 1, 'maximum': 1}], **definition}}
    lead = value['definition'].pop('lead', None)
    duty_type = h.configure('assignment_types', value)['record']
    if lead is None:
        return duty_type
    # Exercise the duty floor without creating a separate lead-turn fairness rule.
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.AssignmentType, duty_type['id'])
        version_historical_lead(db, row, lead, h.seed['identities']['admin'])
        return record(row)



def test_contract_defaults_and_supported_unfilled_choices():
    definition = TypeDefinition.model_validate({})
    assert definition.extra_cover is False
    assert definition.extra_cover_unfilled == 'open'
    for choice in ('open', 'gap'):
        assert TypeDefinition(extra_cover=True, extra_cover_unfilled=choice).extra_cover_unfilled == choice
    with pytest.raises(ValidationError):
        TypeDefinition(extra_cover_unfilled='ignore')


@pytest.mark.parametrize('recovering_checkpoint', [False, True], ids=['repair', 'lease-retry'])
def test_saved_staffing_reports_actual_shortfalls_when_wider_search_times_out(h, monkeypatch, recovering_checkpoint):
    typ = extra_type(h, requirements=[{'minimum': 1, 'target': 2, 'maximum': 2}])['id']
    person = h.seed['people'][0]
    h.policy({'kind': 'allocation_overtime'}, {'person_id': person, 'assignment_type_id': typ}, severity='advisory')
    data = h.snapshot(h.shift(h.workspace(), typ=typ, people=[])['workspace'])
    [shift] = data['shifts']
    saved = {'checkpoint_assignments': [[shift['id'], person]]}
    run, seed_tiers, timed_out = SolverControl.solve, [], []

    def solve(control, solver, model, tier):
        if tier in ('repair', None):
            seed_tiers.append(tier)
            pressure = model.clone()
            counters = [pressure.get_int_var_from_proto_index(index)
                        for index, variable in enumerate(pressure.proto.variables)
                        if variable.name in {'unfilled_coverage', 'desired_cover'} and list(variable.domain)[-1] > 0]
            assert len(counters) == 2
            # Ask for maximal slack so this test catches any counter that still admits an inflated value.
            pressure.maximize(sum(counters))
            assert run(control, solver, pressure, tier) == cp_model.OPTIMAL
            return cp_model.FEASIBLE
        timed_out.append(control.context['objective_names'][tier])
        return cp_model.UNKNOWN

    monkeypatch.setattr(SolverControl, 'solve', solve)
    result = cp_sat_generate(data, 5, deterministic=True, resume_state=saved,
                             _recovering_checkpoint=recovering_checkpoint)
    assert seed_tiers == [None if recovering_checkpoint else 'repair']
    assert result['status'] == 'candidate_feasible' and result['validation']['valid'], result
    assert [row['participant']['person_id'] for row in result['additions']] == [person]
    rows = {row['name']: row for row in result['objectives']}
    assert rows['coverage']['value'] == 0 and not rows['coverage'].get('solver_inconsistency')
    assert 'desired_coverage' in timed_out
    assert rows['desired_coverage']['search_status'] == 'UNKNOWN'
    assert rows['desired_coverage']['value'] == 240 and not rows['desired_coverage']['proven_optimal']


def test_duty_type_settings_round_trip_through_catalogue_and_session(h):
    duty_type = extra_type(h)
    changed = h.configure('assignment_types', {
        'name': duty_type['name'], 'starts_on': duty_type['starts_on'],
        'definition': {**duty_type['definition'], 'extra_cover_unfilled': 'gap'},
    }, target=duty_type['id'], revision=duty_type['revision'])['record']
    saved = next(t for t in h.get('admin', '/api/catalogues')['assignment_types']
                 if t['id'] == changed['id'])
    assert saved['definition']['extra_cover'] is True
    assert saved['definition']['extra_cover_unfilled'] == 'gap'
    workspace = h.shift(h.workspace(), typ=saved['id'], people=[])['workspace']
    snapshot = h.detail(workspace)['shifts'][0]['type_snapshot']['definition']
    assert snapshot['extra_cover'] is True and snapshot['extra_cover_unfilled'] == 'gap'


@pytest.mark.parametrize('unfilled', ['open', 'gap'])
def test_unfilled_extra_cover_uses_normal_validation_and_publication_lifecycle(h, unfilled):
    duty_type = extra_type(h, unfilled)
    result = h.shift(h.workspace(), typ=duty_type['id'], people=[])
    workspace, validation = result['workspace'], result['validation']
    code = 'OPEN_EXTRA_COVER' if unfilled == 'open' else 'COVERAGE_GAP'
    finding, = [f for f in validation['findings'] if f['code'] == code]
    assert finding['severity'] == ('warning' if unfilled == 'open' else 'error')
    assert finding['detail']['required'] == 1 and finding['detail']['available'] == 0
    assert validation['valid'] is (unfilled == 'open')
    summary = h.get('coordinator', f"/api/workspaces/{workspace['id']}/summary")
    assert summary['places_open'] == 1
    assert summary['extra_cover_places_open'] == int(unfilled == 'open')
    assert summary['sessions_with_open_extra_cover'] == int(unfilled == 'open')
    assert summary['sessions_with_gaps'] == int(unfilled == 'gap')
    assert summary['sessions'][0]['extra_cover_places_open'] == int(unfilled == 'open')
    listed = next(w for w in h.get('coordinator', '/api/workspaces')['workspaces']
                  if w['id'] == workspace['id'])
    assert listed['health']['summary']['extra_cover_places_open'] == int(unfilled == 'open')
    if unfilled == 'gap':
        assert h.lifecycle(workspace, 'submit', status=422)['error']['code'] == 'VALIDATION_FAILED'
    else:
        published = h.publish(workspace)
        publication = h.get('coordinator', '/api/publications/' + published['publication_id'])
        assert publication['snapshot']['shifts'][0]['participants'] == []
        assert publication['snapshot']['shifts'][0]['type_snapshot']['definition']['extra_cover'] is True


@pytest.mark.parametrize('overtime', [False, True])
def test_manual_regular_placement_stays_possible_with_a_plain_advisory(h, overtime):
    duty_type = extra_type(h)
    person = h.seed['people'][0]
    h.policy({'kind': 'allocation_overtime'}, {'person_id': person}, severity='advisory')
    result = h.shift(h.workspace(), typ=duty_type['id'], people=[{
        'person_id': person, 'start': '2026-10-04T08:00:00+02:00',
        'end': '2026-10-04T12:00:00+02:00', 'overtime': overtime,
    }])
    findings = [f for f in result['validation']['findings'] if f['code'] == 'EXTRA_COVER_NOT_OVERTIME']
    assert len(findings) == int(not overtime)
    if findings:
        assert findings[0]['severity'] == 'warning'
        assert findings[0]['person_id'] == person and 'overtime' in findings[0]['message'].lower()
    assert result['validation']['valid']
    assert h.detail(result['workspace'])['shifts'][0]['participants'][0]['overtime'] is overtime
    assert h.publish(result['workspace'])['publication_id']


def test_optional_headcount_respects_requirement_intervals(h):
    duty_type = extra_type(h, requirements=[{'minimum': 1, 'to_minute': 120},
                                          {'minimum': 2, 'from_minute': 120}])
    result = h.shift(h.workspace(), typ=duty_type['id'], people=[{
        'person_id': h.seed['people'][0], 'start': '2026-10-04T08:00:00+02:00',
        'end': '2026-10-04T12:00:00+02:00', 'overtime': True,
    }])
    finding, = [f for f in result['validation']['findings'] if f['code'] == 'OPEN_EXTRA_COVER']
    assert finding['start'] == '2026-10-04T08:00:00+00:00'
    assert finding['end'] == '2026-10-04T10:00:00+00:00'
    assert finding['detail']['required'] == 2 and finding['detail']['available'] == 1
    summary = rota_summary(result['validation'])
    assert summary['places_needed'] == 2 and summary['places_filled'] == 1
    assert summary['extra_cover_places_open'] == 1 and summary['sessions_with_gaps'] == 0


@pytest.mark.parametrize('mode', ['fill_gaps', 'rebalance'])
def test_both_engines_fill_only_whole_duty_overtime_eligible_people(h, generate, mode):
    duty_type = extra_type(h)
    regular, eligible, partial = h.seed['people'][:3]
    h.policy({'kind': 'allocation_overtime'}, {'person_id': eligible,
        'assignment_type_id': duty_type['id']}, severity='advisory')
    h.policy({'kind': 'allocation_overtime'}, {'person_id': regular,
        'service_id': h.seed['services'][1]}, severity='advisory')
    h.policy({'kind': 'allocation_overtime'}, {'person_id': partial,
        'end_time': '10:00'}, severity='advisory')
    workspace = h.shift(h.workspace(), typ=duty_type['id'], people=[])['workspace']
    data = h.snapshot(workspace)
    data['generation_options'] = {'mode': mode}
    shift = data['shifts'][0]
    assert allocation_settings(data, shift, eligible)[1]
    assert not allocation_settings(data, shift, regular)[1]
    assert not allocation_settings(data, shift, partial)[1]
    before = copy.deepcopy(data)
    result = generate(data, 5)
    assert data == before
    assert result['status'] == 'candidate_feasible', result
    participant, = [a['participant'] for a in result['additions']]
    assert participant['person_id'] == eligible and participant['overtime'] is True
    assert result['validation']['valid']
    assert result['summary']['open_extra_cover_places_count'] == 0
    if generate is cp_sat_generate:
        assert result['optimality_proven']


@pytest.mark.parametrize('unfilled', ['open', 'gap'])
def test_no_overtime_eligible_people_never_get_regular_placements(h, generate, unfilled):
    duty_type = extra_type(h, unfilled)
    workspace = h.shift(h.workspace(), typ=duty_type['id'], people=[])['workspace']
    result = generate(h.snapshot(workspace), 5)
    assert result['additions'] == []
    if unfilled == 'open':
        assert result['status'] == 'candidate_feasible', result
        assert result['validation']['valid']
        assert {f['code'] for f in result['validation']['findings']} == {'OPEN_EXTRA_COVER'}
        assert result['summary']['open_places_count'] == 0
        assert result['summary']['open_places'] == []
        assert result['summary']['open_extra_cover_places_count'] == 1
        assert result['summary']['open_extra_cover_session_count'] == 1
        assert len(result['summary']['open_extra_cover']) == 1
        assert result['summary']['open_extra_cover'][0]['shift_id'] == h.snapshot(workspace)['shifts'][0]['id']
        assert job_outcome('succeeded', result) == 'complete'
        metadata = job_result_metadata(result)
        assert metadata['summary']['open_extra_cover_places_count'] == 1
        assert metadata['summary']['open_extra_cover_session_count'] == 1
        assert job_outcome('succeeded', metadata) == 'complete'
    else:
        assert result['status'] == ('requirements_conflict' if generate is cp_sat_generate else 'candidate_with_gaps')
        assert not result.get('optimality_proven', False)


def _draft_check_snapshot(h, workspace):
    with transaction(h.app.state.engine) as db:
        return domain_snapshot(db, db.get(m.Workspace, workspace['id']), mandatory_rules=True)


@pytest.mark.parametrize('safeguard', ['cap', 'rest', 'qualification'])
def test_extra_cover_overtime_does_not_bypass_safety_or_qualifications(h, generate, safeguard):
    duty_type = extra_type(h)
    person = h.seed['people'][0]
    h.policy({'kind': 'allocation_overtime'}, {'person_id': person}, severity='advisory')
    workspace = h.workspace()
    if safeguard == 'cap':
        h.policy({'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
            'metric': 'duties', 'comparison': 'maximum', 'amount': 0, 'overtime': 'only'},
            {'person_id': person})
    elif safeguard == 'rest':
        h.policy({'kind': 'min_rest', 'hours': 24})
        workspace = h.shift(workspace, start='2026-10-04T00:00:00+02:00',
            end='2026-10-04T04:00:00+02:00', people=[person])['workspace']
    workspace = h.shift(workspace, typ=duty_type['id'], people=[])['workspace']
    data = _draft_check_snapshot(h, workspace)
    data['people'] = {person: data['people'][person]}
    if safeguard == 'qualification':
        data['eligibilities'] = []
    result = generate(data, 5)
    assert result['status'] == 'candidate_feasible', result
    assert result['additions'] == [] and result['validation']['valid']
    assert result['summary']['open_extra_cover_places_count'] == 1


def test_validator_reports_late_overtime_only_maximum_on_extra_cover(h):
    duty_type = extra_type(h)
    person = h.seed['people'][0]
    h.policy({'kind': 'allocation_overtime'}, {'person_id': person}, severity='advisory')
    workspace = h.shift(h.workspace(), typ=duty_type['id'], people=[])['workspace']
    cap = h.policy({'kind': 'block_quota', 'starts_on': workspace['starts_on'], 'ends_on': workspace['ends_on'],
                    'metric': 'duties', 'comparison': 'maximum', 'amount': 0, 'overtime': 'only'},
                   {'person_id': person})
    data = _draft_check_snapshot(h, workspace)
    shift, = data['shifts']
    shift['participants'] = [{'id': str(uuid.uuid4()), 'person_id': person, 'shift_id': shift['id'],
                             'start': shift['start'], 'end': shift['end'], 'participation': 'staff',
                             'overtime': True, 'revision': 1}]
    result = evaluate(data)
    breaches = [(f['rule_id'], f['person_id'], f['severity'], f['detail']['actual'], f['detail']['amount'])
                for f in finding_observations(result) if f['code'] == 'QUOTA_ABOVE_MAXIMUM']
    assert (result['valid'], breaches) == (False, [(cap['id'], person, 'error', 1, 0)])


def place_extra_cover(h, draft, duty_type, person, day, status=200):
    duty = {'start': f'{day}T08:00:00+02:00', 'end': f'{day}T12:00:00+02:00'}
    return h.command('coordinator', 'shift.create', {'workspace_id': draft['id'],
        'assignment_type_id': duty_type['id'], 'location_id': h.seed['locations'][0],
        'service_ids': [h.seed['services'][0]], **duty,
        'participants': [{**duty, 'person_id': person, 'overtime': True}]},
        revision=draft['revision'], status=status)


def test_draft_check_reports_placement_after_an_approved_overtime_offer(h):
    from .test_overtime_volunteer import conditions, decide, offer, offer_rule

    duty_type = extra_type(h)
    person = h.seed['people'][0]
    offer_rule(h, where=conditions('assignment_type_ids', duty_type['id']))
    decide(h, offer(h)['record'])
    inside = place_extra_cover(h, h.workspace(), duty_type, person, '2026-10-05')
    outside = place_extra_cover(h, inside['workspace'], duty_type, person, '2026-10-06')
    for validation in (outside['validation'], h.lifecycle(outside['workspace'], 'validate')['validation']):
        findings = [(f['shift_id'], f['person_id'], f['severity']) for f in validation['findings']
                    if f['code'] == 'OVERTIME_NOT_ALLOWED']
        assert findings == [(outside['shift_id'], person, 'warning')]
        assert validation['valid']
    assert all(f['code'] != 'OVERTIME_NOT_ALLOWED' for f in inside['validation']['findings'])


def test_late_mandatory_quotas_bind_a_new_run_and_draft_edit(h):
    from apps.api.workspace_baselines import latest, verify
    from apps.worker.main import process_one

    duty_type = extra_type(h)
    person = h.seed['people'][0]
    h.policy({'kind': 'allocation_overtime'}, {'person_id': person}, severity='advisory')
    starts_on, ends_on = '2026-10-04', '2026-10-11'
    rule = {'kind': 'block_quota', 'starts_on': starts_on, 'ends_on': ends_on,
            'metric': 'duties', 'comparison': 'maximum', 'amount': 2, 'overtime': 'only'}
    advice = h.policy({**rule, 'amount': 4}, {'person_id': person}, severity='advisory')
    draft = h.shift(h.workspace(start=starts_on, end=ends_on), typ=duty_type['id'], people=[])['workspace']
    general = h.policy(rule)
    cap = h.policy({**rule, 'amount': 0}, {'person_id': person})

    job = h.command('coordinator', 'job.create', {'workspace_id': draft['id'], 'kind': 'generation'},
                    revision=draft['revision'])['job']
    assert process_one(h.app.state.engine)
    result = h.get('coordinator', '/api/jobs/' + job['id'])['job']['result']
    assert result['status'] == 'candidate_feasible' and result['additions'] == []
    check = h.lifecycle(draft, 'validate')['validation']
    assert {row['policy_id']: row['amount'] for row in check['quota_report']['rows']
            if row['person_id'] == person} == {general['id']: 2, cap['id']: 0, advice['id']: 4}
    rejected = place_extra_cover(h, draft, duty_type, person, '2026-10-05', status=422)
    assert any(f['code'] == 'QUOTA_ABOVE_MAXIMUM' and f['person_id'] == person
               for f in rejected['error']['details']['findings'])
    submitted = h.lifecycle(draft, 'submit')['workspace']
    # #945 on dev: review reads live zero limits; the recorded baseline stays immutable
    with transaction(h.app.state.engine) as db:
        captured = verify(latest(db, submitted['id']))
    assert not {general['id'], cap['id']} & {p['id'] for p in captured['policies']}
    live_zero, = [p for p in h.snapshot(submitted)['policies'] if p.get('_source_policy_id', p['id']) == cap['id']]
    assert live_zero['_live_zero'] and live_zero['definition']['rule']['amount'] == 0
    approved = h.lifecycle(submitted, 'approve', 'approver')['workspace']
    assert h.lifecycle(approved, 'publish')['publication_id']


def _approved_extra_cover_person_quota(h, monkeypatch, default_maximum):
    from packages.contracts.schemas import safety_rule
    from packages.domain.time import aware
    from tests.clock_support import freeze_clock
    from tests.test_rule_catalogue_v2_api import proposed as propose_conversion

    freeze_clock(monkeypatch, aware('2026-10-04T00:00:00+02:00'))
    duty_type = extra_type(h)
    allowed, capped = h.seed['people'][:2]
    for person in (allowed, capped):
        h.policy({'kind': 'allocation_overtime'}, {'person_id': person}, severity='advisory')
    conversion = propose_conversion(h)
    h.command('approver', 'rule.catalogue.activate', {'reason': 'Independent conversion review'},
              conversion['id'], conversion['revision'])
    draft = h.workspace()
    for day in (4, 5, 6):
        draft = h.shift(draft, typ=duty_type['id'], people=[], start=f'2026-10-{day:02}T08:00:00+02:00',
                        end=f'2026-10-{day:02}T12:00:00+02:00')['workspace']
    settings = {'block_quota': {'metric': 'duties', 'overtime': 'only',
                                 'starts_on': draft['starts_on'], 'ends_on': draft['ends_on']}}
    # Master ruling 19 Nov: for non-safety maxima the most specific approved line wins
    lines = [
        {'id': str(uuid.uuid4()), 'settings': settings, 'numbers': {'max': {'value': default_maximum, 'level': 'mandatory'}}},
        {'id': str(uuid.uuid4()), 'settings': settings, 'numbers': {'max': {'value': 2, 'level': 'mandatory'}},
         'who': {'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [allowed]}]}},
    ]
    proposed = h.command('coordinator', 'rule.propose', {'catalogue_id': 'workload_limit', 'catalogue_version': 2,
        'lines': lines, 'acknowledged_overlaps': [lines[0]['id']], 'reason': 'Synthetic overtime limits'})['record']
    rule = h.command('approver', 'policy.activate', {'reason': 'Independent review'},
                     proposed['id'], proposed['revision'])['record']
    assert not safety_rule(rule['definition'])
    return draft, duty_type, allowed, capped, rule


def test_late_catalogue_quota_allows_the_approved_person_line(h, monkeypatch):
    from apps.worker.main import process_one

    draft, duty_type, allowed, capped, rule = _approved_extra_cover_person_quota(h, monkeypatch, 0)
    job = h.command('coordinator', 'job.create', {'workspace_id': draft['id'], 'kind': 'generation'},
                    revision=draft['revision'])['job']
    assert process_one(h.app.state.engine)
    proposal = h.get('coordinator', '/api/jobs/' + job['id'])['job']['result']
    assert proposal['status'] == 'candidate_feasible'
    assert [a['participant']['person_id'] for a in proposal['additions']] == [allowed, allowed]
    check = h.lifecycle(draft, 'validate')['validation']
    assert {row['person_id']: row['amount'] for row in check['quota_report']['rows']
            if row['policy_id'] == rule['id'] and row['person_id'] in {allowed, capped}} == {allowed: 2, capped: 0}
    denied = place_extra_cover(h, draft, duty_type, capped, '2026-10-07', status=422)
    assert any(f['code'] == 'QUOTA_ABOVE_MAXIMUM' and f['person_id'] == capped
               for f in denied['error']['details']['findings'])
    edited = place_extra_cover(h, draft, duty_type, allowed, '2026-10-07')
    assert edited['validation']['valid']


def test_late_catalogue_quota_allows_an_approved_person_line_above_a_positive_default(h, monkeypatch):
    from .test_generation_superseded_apply import apply, group, run

    draft, _, allowed, capped, rule = _approved_extra_cover_person_quota(h, monkeypatch, 1)
    rows = h.lifecycle(draft, 'validate')['validation']['quota_report']['rows']
    for person, maximum in ((allowed, 2), (capped, 1)):
        assert [row['amount'] for row in rows if row['policy_id'] == rule['id']
                and row['person_id'] == person] == [maximum]

    job = run(h, draft, population=group(allowed))
    assert [row['participant']['person_id'] for row in job['result']['additions']] == [allowed, allowed]
    receipt = apply(h, draft, job)['reconciliation']
    assert receipt['status'] == 'applied' and receipt['addition_indexes'] == [0, 1]


def type_floor_definition(h, floor):
    if floor == 'distinct_capabilities':
        return {'requirements': [{'minimum': 1, 'distinct_capability_seats': True, 'capabilities': [
            {'capability_id': h.seed['capability'], 'minimum': 1},
            {'capability_id': h.seed['supervisor_capability'], 'minimum': 1}]}]}
    skill = h.configure('capabilities', {'name': 'Synthetic ungranted skill', 'starts_on': '2020-01-01'})['record']['id']
    if floor == 'lead':
        return {'lead': {'minimum': 1, 'capability_ids': [skill]}}
    return {'requirements': [{'minimum': 1, 'capabilities': [{'capability_id': skill, 'minimum': 1}]}]}


@pytest.mark.parametrize('floor', ['capability', 'distinct_capabilities', 'lead'])
@pytest.mark.parametrize('unfilled', ['open', 'gap'])
def test_empty_extra_cover_type_floors_follow_unfilled_choice(h, floor, unfilled):
    duty_type = extra_type(h, unfilled, **type_floor_definition(h, floor))
    result = h.shift(h.workspace(), typ=duty_type['id'], people=[])
    workspace, check = result['workspace'], result['validation']
    assert check['valid'] is (unfilled == 'open')
    assert {f['severity'] for f in finding_observations(check)} == ({'warning'} if unfilled == 'open' else {'error'})
    assert any(f['code'] == {'capability': 'CAPABILITY_GAP', 'distinct_capabilities': 'DISTINCT_PERSON_GAP',
                            'lead': 'LEAD_GAP'}[floor] for f in finding_observations(check))
    if unfilled == 'open':
        assert {f['code'] for f in check['findings']} == {'OPEN_EXTRA_COVER'}
        assert h.publish(workspace)['publication_id']
    else:
        assert h.lifecycle(workspace, 'submit', status=422)['error']['code'] == 'VALIDATION_FAILED'


@pytest.mark.parametrize('floor', ['capability', 'distinct_capabilities', 'lead'])
@pytest.mark.parametrize('unfilled,volunteered', [('open', False), ('open', True), ('gap', False)])
def test_empty_extra_cover_type_floors_do_not_block_ordinary_proposals_when_open(h, generate, floor, unfilled, volunteered):
    duty_type = extra_type(h, unfilled, **type_floor_definition(h, floor))
    if volunteered:
        h.policy({'kind': 'allocation_overtime'}, {'person_id': h.seed['people'][0],
            'assignment_type_id': duty_type['id']}, severity='advisory')
    workspace = h.shift(h.workspace(), people=[])['workspace']
    workspace = h.shift(workspace, typ=duty_type['id'], people=[])['workspace']
    data = h.snapshot(workspace)
    ordinary = next(s for s in data['shifts'] if s['assignment_type_id'] == h.seed['type'])
    result = generate(data, 5)
    if unfilled == 'open':
        assert result['status'] == 'candidate_feasible', result
        assert result['validation']['valid']
        assert {a['shift_id'] for a in result['additions']} == {ordinary['id']}
        assert result['summary']['open_extra_cover_places_count'] == 1
        assert result['summary']['open_places_count'] == 0
    else:
        assert result['status'] == ('requirements_conflict' if generate is cp_sat_generate else 'candidate_with_gaps')


@pytest.mark.parametrize('floor', ['capability', 'distinct_capabilities', 'lead'])
def test_staffed_open_extra_cover_type_floors_stay_mandatory(h, generate, floor):
    duty_type = extra_type(h, **type_floor_definition(h, floor))
    person = h.seed['people'][0]
    h.policy({'kind': 'allocation_overtime'}, {'person_id': person}, severity='advisory')
    participants = [{'person_id': person, 'start': '2026-10-04T08:00:00+02:00',
                     'end': '2026-10-04T12:00:00+02:00', 'overtime': True}]
    workspace = h.workspace()
    result = (retained_staffing(h, workspace, typ=duty_type['id'], people=participants) if floor == 'lead'
              else h.shift(workspace, typ=duty_type['id'], people=participants))
    workspace, check = result['workspace'], result['validation']
    assert not check['valid']
    assert any(f['code'] == {'capability': 'CAPABILITY_GAP', 'distinct_capabilities': 'DISTINCT_PERSON_GAP',
                            'lead': 'LEAD_GAP'}[floor] and f['severity'] == 'error' for f in finding_observations(check))
    assert h.lifecycle(workspace, 'submit', status=422)['error']['code'] == 'VALIDATION_FAILED'
    data = h.snapshot(workspace)
    data['people'] = {person: data['people'][person]}
    generated = generate(data, 5)
    assert generated['status'] == ('requirements_conflict' if generate is cp_sat_generate else 'candidate_with_gaps')


@pytest.mark.parametrize('floor', ['capability', 'distinct_capabilities', 'lead'])
def test_empty_open_extra_cover_folds_type_floors_without_a_headcount_gap(h, floor):
    definition = type_floor_definition(h, floor)
    if floor == 'lead':
        definition['requirements'] = []
    else:
        definition['requirements'][0]['minimum'] = 0
    duty_type = extra_type(h, **definition)
    result = h.shift(h.workspace(), typ=duty_type['id'], people=[])
    assert result['validation']['valid']
    assert {f['code'] for f in result['validation']['findings']} == {'OPEN_EXTRA_COVER'}
    summary = rota_summary(result['validation'])
    assert summary['places_open'] == summary['extra_cover_places_open'] == 0
    assert h.publish(result['workspace'])['publication_id']


def test_engines_fill_open_extra_cover_when_the_volunteer_meets_skill_and_lead_floors(h, generate):
    duty_type = extra_type(h, requirements=[{'minimum': 1, 'maximum': 1, 'capabilities': [
        {'capability_id': h.seed['capability'], 'minimum': 1}]}],
        lead={'minimum': 1, 'capability_ids': [h.seed['supervisor_capability']]})
    person = h.seed['people'][0]
    h.policy({'kind': 'allocation_overtime'}, {'person_id': person}, severity='advisory')
    workspace = h.shift(h.workspace(), typ=duty_type['id'], people=[])['workspace']
    result = generate(h.snapshot(workspace), 5)
    assert result['status'] == 'candidate_feasible', result
    participant, = [a['participant'] for a in result['additions']]
    assert participant['person_id'] == person and participant['overtime'] and participant['team_lead']
    assert result['validation']['valid']


@pytest.mark.parametrize('floor', ['capability', 'lead'])
def test_staffed_open_extra_cover_keeps_type_floors_in_unoccupied_intervals(h, generate, floor):
    definition = {'requirements': [{'minimum': 0}]}
    if floor == 'lead':
        definition['lead'] = {'minimum': 1, 'capability_ids': [h.seed['capability']]}
    else:
        definition['requirements'][0].update(from_minute=60, to_minute=180,
            capabilities=[{'capability_id': h.seed['capability'], 'minimum': 1}])
    duty_type = extra_type(h, **definition)
    person = h.seed['people'][0]
    h.policy({'kind': 'allocation_overtime'}, {'person_id': person}, severity='advisory')
    participants = [{'person_id': person, 'start': '2026-10-04T08:00:00+02:00',
        'end': '2026-10-04T12:00:00+02:00', 'overtime': True, 'team_lead': floor == 'lead',
        'segments': [{'start': '2026-10-04T08:00:00+02:00', 'end': '2026-10-04T09:00:00+02:00'},
                     {'start': '2026-10-04T11:00:00+02:00', 'end': '2026-10-04T12:00:00+02:00'}]}]
    workspace = h.workspace()
    result = (retained_staffing(h, workspace, typ=duty_type['id'], people=participants) if floor == 'lead'
              else h.shift(workspace, typ=duty_type['id'], people=participants))
    assert not result['validation']['valid']
    assert any(f['code'] == ('LEAD_GAP' if floor == 'lead' else 'CAPABILITY_GAP')
               and f['severity'] == 'error' and f['start'] == '2026-10-04T07:00:00+00:00'
               for f in finding_observations(result['validation']))
    data = h.snapshot(result['workspace'])
    data['people'] = {person: data['people'][person]}
    generated = generate(data, 5)
    assert generated['status'] == ('requirements_conflict' if generate is cp_sat_generate else 'candidate_with_gaps')


def test_open_extra_cover_never_relaxes_minimum_cover_policies(h, generate):
    duty_type = extra_type(h)
    h.policy({'kind': 'minimum_cover', 'minimum': 1}, {'assignment_type_id': duty_type['id']})
    workspace = h.shift(h.workspace(), typ=duty_type['id'], people=[])['workspace']
    check = evaluate(h.snapshot(workspace))
    assert not check['valid']
    assert any(f['severity'] == 'error' for f in finding_observations(check))
    assert any(f['code'] == 'OPEN_EXTRA_COVER' for f in finding_observations(check))
    assert h.lifecycle(workspace, 'submit', status=422)['error']['code'] == 'VALIDATION_FAILED'
    result = generate(h.snapshot(workspace), 5)
    assert result['status'] == ('requirements_conflict' if generate is cp_sat_generate else 'candidate_with_gaps')
    assert not result.get('optimality_proven', False)


def test_open_extra_cover_never_relaxes_supervision(h, generate):
    duty_type = extra_type(h, requirements=[{'minimum': 0}], supervision={
        'trainee_category_ids': [h.seed['trainee_category']],
        'capability_id': h.seed['supervisor_capability'], 'trainees_per_supervisor': 1})
    person = h.seed['people'][0]
    h.policy({'kind': 'allocation_overtime'}, {'person_id': person}, severity='advisory')
    result = retained_staffing(h, h.workspace(), typ=duty_type['id'], people=[{
        'person_id': person, 'start': '2026-10-04T08:00:00+02:00',
        'end': '2026-10-04T12:00:00+02:00', 'overtime': True, 'participation': 'trainee',
    }])
    workspace = result['workspace']
    assert not result['validation']['valid']
    assert any(f['code'] == 'SUPERVISION_GAP' and f['severity'] == 'error'
               for f in finding_observations(result['validation']))
    assert h.lifecycle(workspace, 'submit', status=422)['error']['code'] == 'VALIDATION_FAILED'
    data = h.snapshot(workspace)
    data['people'] = {person: data['people'][person]}
    generated = generate(data, 5)
    assert generated['status'] == ('requirements_conflict' if generate is cp_sat_generate else 'candidate_with_gaps')


def test_default_false_keeps_existing_validation_and_solver_choices(h, generate):
    h.policy({'kind': 'allocation_overtime'}, severity='advisory')
    workspace = h.shift(h.workspace(), people=[])['workspace']
    explicit = h.snapshot(workspace)
    for duty_type in [*explicit['types'].values(), *(s['type_snapshot'] for s in explicit['shifts'])]:
        duty_type['definition'].update(extra_cover=False, extra_cover_unfilled='open')
    legacy = copy.deepcopy(explicit)
    for duty_type in [*legacy['types'].values(), *(s['type_snapshot'] for s in legacy['shifts'])]:
        duty_type['definition'].pop('extra_cover', None)
        duty_type['definition'].pop('extra_cover_unfilled', None)
    assert evaluate(legacy) == evaluate(explicit)
    options = {'workers': 1, 'deterministic': True} if generate is cp_sat_generate else {}
    old, new = generate(legacy, 5, **options), generate(explicit, 5, **options)
    for field in ('status', 'additions', 'removals', 'validation', 'summary'):
        assert old[field] == new[field]
    assert old['status'] == 'candidate_feasible'
    assert all(not addition['participant']['overtime'] for addition in old['additions'])


def test_job_history_preserves_optional_extra_cover_counts_and_complete_outcome(h):
    duty_type = extra_type(h)
    workspace = h.shift(h.workspace(), typ=duty_type['id'], people=[])['workspace']
    source = h.snapshot(workspace)
    result = {
        'status': 'candidate_feasible',
        'validation': {'valid': True, 'error_count': 0, 'warning_count': 1},
        'summary': {'required_places': 1, 'filled_places': 0, 'open_places_count': 0,
                    'open_extra_cover_places_count': 1, 'open_extra_cover_session_count': 1},
    }
    with transaction(h.app.state.engine, write=True) as db:
        job = m.Job(department_id=h.seed['department_id'], workspace_id=workspace['id'],
            requested_by=h.seed['identities']['coordinator'], kind='generation', status='succeeded',
            input_fingerprint=source['fingerprint'], input_snapshot=source, result=result)
        db.add(job)
        db.flush()
        job_id = job.id
    listed, = h.get('coordinator', '/api/jobs?workspace_id=' + workspace['id'])['jobs']
    assert listed['id'] == job_id and listed['outcome'] == 'complete'
    assert listed['result']['summary']['open_places_count'] == 0
    assert listed['result']['summary']['open_extra_cover_places_count'] == 1
    assert listed['result']['summary']['open_extra_cover_session_count'] == 1
    assert listed['result']['validation']['valid'] is True


@pytest.mark.postgres
def test_job_history_preserves_optional_extra_cover_counts_postgres(pg):
    test_job_history_preserves_optional_extra_cover_counts_and_complete_outcome(pg)


@pytest.mark.postgres
@pytest.mark.parametrize('unfilled', ['open', 'gap'])
def test_empty_extra_cover_lead_floor_follows_unfilled_choice_postgres(pg, unfilled):
    test_empty_extra_cover_type_floors_follow_unfilled_choice(pg, 'lead', unfilled)


LATE_DAY = '2026-10-05'


def _late_extra_cover_draft(h, duty_type=None, offer=None):
    """One open extra-cover duty that only an overtime volunteer can fill."""
    duty_type = duty_type or extra_type(h)
    person = h.seed['people'][0]
    h.policy({'kind': 'allocation_overtime', **(offer or {})}, {'person_id': person}, severity='advisory')
    draft = h.shift(h.workspace('Synthetic late extra-cover limit'), typ=duty_type['id'], people=[],
                    start=f'{LATE_DAY}T08:00:00+02:00', end=f'{LATE_DAY}T12:00:00+02:00')['workspace']
    return draft, person


def _stored_baseline(h, draft):
    from apps.api.workspace_baselines import latest, verify

    with transaction(h.app.state.engine) as db:
        return verify(latest(db, draft['id']))


def _draft_rule_snapshots(h, draft):
    """Generation reads drafts both with and without their draft-rule recheck."""
    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Workspace, draft['id'])
        return {rules: domain_snapshot(db, workspace, mandatory_rules=rules) for rules in (False, True)}


def _assert_volunteer_fills(h, draft, person):
    for data in _draft_rule_snapshots(h, draft).values():
        for engine in (greedy_generate, cp_sat_generate):
            result = engine(copy.deepcopy(data), 2)
            assert [row['participant']['person_id'] for row in result['additions']] == [person], result


def _assert_extra_cover_stays_open(h, draft):
    for rules, data in _draft_rule_snapshots(h, draft).items():
        # A converted source keeps a projection-only carrier under its own id; evaluated rows stay unique.
        ids = [row['id'] for row in data['policies'] if not row.get('_v2_source_projection_only')]
        assert len(ids) == len(set(ids)), rules
        for engine in (greedy_generate, cp_sat_generate):
            result = engine(copy.deepcopy(data), 2)
            assert result['status'] == 'candidate_feasible', (rules, result)
            assert result['additions'] == [] and result['validation']['valid'], (rules, result)
            assert result['summary']['open_extra_cover_places_count'] == 1


def _late_zero_cap(h, person, kind):
    from .test_live_zero_limits import tighten

    scope = {'person_id': person}
    quota = {'starts_on': '2026-10-04', 'ends_on': '2026-10-11', 'metric': 'duties', 'overtime': 'only'}
    if kind == 'quota_maximum':
        return h.policy({'kind': 'block_quota', **quota, 'comparison': 'maximum', 'amount': 0}, scope)
    if kind == 'quota_range':
        return h.policy({'kind': 'block_quota', **quota, 'comparison': 'range', 'amount': 0, 'maximum_amount': 0},
                        scope)
    if kind in {'max_duties', 'max_hours'}:
        return h.policy({'kind': kind, 'hours' if kind == 'max_hours' else 'maximum': 0}, scope)
    if kind == 'workload_limit':
        from .test_rule_catalogue_api import line, person as person_scope
        from .test_rule_catalogue_v2_api import proposed

        conversion = proposed(h)
        h.command('approver', 'rule.catalogue.activate', {'reason': 'Independent conversion review'},
                  conversion['id'], conversion['revision'])
        zero = line(who=person_scope(person), numbers={'max': {'value': 0, 'level': 'mandatory'}},
                    settings={'block_quota': quota})
        waiting = h.command('coordinator', 'rule.propose', {'catalogue_id': 'workload_limit', 'catalogue_version': 2,
            'lines': [zero], 'reason': 'Synthetic overtime prohibition'})['record']
        return h.command('approver', 'policy.activate', {'reason': 'Independent prohibition review'},
                         waiting['id'], waiting['revision'])['record']
    # Consecutive zeros remain stored legacy input; authoring still requires a positive maximum.
    weekend = {'weekend_start': 0, 'weekend_days': 1} if kind == 'max_consecutive_weekends' else {}
    source = h.policy({'kind': kind, 'maximum': 1, **weekend}, scope)
    tighten(h, source, {'kind': kind, 'maximum': 0})
    return source


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize('kind', ['quota_maximum', 'quota_range', 'max_duties', 'max_hours', 'max_consecutive_days',
                                  'max_consecutive_weekends', 'workload_limit'])
def test_late_zero_limit_closes_extra_cover_overtime_with_or_without_draft_rules(h, kind):
    draft, person = _late_extra_cover_draft(h)
    captured = _stored_baseline(h, draft)
    _assert_volunteer_fills(h, draft, person)
    cap = _late_zero_cap(h, person, kind)
    _assert_extra_cover_stays_open(h, draft)
    for data in _draft_rule_snapshots(h, draft).values():
        assert any(row.get('_source_policy_id', row['id']) == cap['id'] for row in data['policies'])
    # The live prohibition binds every read; the stored draft baseline never absorbs it.
    assert _stored_baseline(h, draft) == captured
    assert cap['id'] not in {row['id'] for row in captured['policies']}


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_tightened_required_overtime_cap_keeps_its_lineage_at_zero(h):
    from packages.domain.generation import overtime_cap_ids
    from .test_live_zero_limits import tighten

    person = h.seed['people'][0]
    cap = h.policy({'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11', 'metric': 'duties',
                    'comparison': 'maximum', 'amount': 2, 'overtime': 'only'}, {'person_id': person})
    draft, _ = _late_extra_cover_draft(h, offer={'required_policy_ids': [cap['id']]})
    captured = _stored_baseline(h, draft)
    _assert_volunteer_fills(h, draft, person)
    tighten(h, cap, {'kind': 'block_quota', 'amount': 0})
    _assert_extra_cover_stays_open(h, draft)
    for rules, data in _draft_rule_snapshots(h, draft).items():
        live, = [row for row in data['policies'] if row.get('_live_zero')
                 and row.get('_source_policy_id') == cap['id']]
        assert live['definition']['rule']['amount'] == 0
        caps = overtime_cap_ids(data)
        assert {cap['id'], live['id']} <= caps, rules
        # A live zero copy without its captured positive version still answers for the required cap.
        alone = {**data, 'policies': [row for row in data['policies'] if row['id'] != cap['id']]}
        assert cap['id'] in overtime_cap_ids(alone), rules
    assert _stored_baseline(h, draft) == captured


def _end_credential(h, person, credential):
    from sqlalchemy import select

    reason = {'reason': 'Synthetic credential ended after the draft was captured'}
    with transaction(h.app.state.engine) as db:
        if credential == 'eligibility':
            row = db.scalar(select(m.Eligibility).where(
                m.Eligibility.person_id == person, m.Eligibility.service_id == h.seed['services'][0],
                m.Eligibility.withdrawn.is_(False)).order_by(m.Eligibility.starts_on))
            kind = 'eligibility.end'
        else:
            row = db.scalar(select(m.CapabilityGrant).where(
                m.CapabilityGrant.person_id == person, m.CapabilityGrant.capability_id == h.seed['capability'],
                m.CapabilityGrant.revoked.is_(False)).order_by(m.CapabilityGrant.starts_on))
            kind = 'grant.revoke'
        target, revision = row.id, row.revision
    h.command('credentialer', kind, {'ends_on': '2026-10-04', **reason}, target, revision)


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize('credential', ['eligibility', 'grant'])
def test_live_credential_end_closes_extra_cover_overtime(h, credential):
    duty_type = extra_type(h, requirements=[{'minimum': 1, 'maximum': 1, 'capabilities': [
        {'capability_id': h.seed['capability'], 'minimum': 1}]}])
    draft, person = _late_extra_cover_draft(h, duty_type)
    captured = _stored_baseline(h, draft)
    _assert_volunteer_fills(h, draft, person)
    _end_credential(h, person, credential)
    _assert_extra_cover_stays_open(h, draft)
    assert _stored_baseline(h, draft) == captured


def test_live_overlay_never_writes_its_inputs_or_the_stored_baseline(h):
    from apps.api.snapshots import snapshot_inputs
    from apps.api.workspace_baselines import latest, live_safety_inputs, verify
    from .test_live_zero_limits import tighten

    person = h.seed['people'][0]
    positive = h.policy({'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
                         'metric': 'duties', 'comparison': 'maximum', 'amount': 2, 'overtime': 'only'},
                        {'person_id': person})
    draft, _ = _late_extra_cover_draft(h, offer={'required_policy_ids': [positive['id']]})
    captured = _stored_baseline(h, draft)
    tighten(h, positive, {'kind': 'block_quota', 'amount': 0})
    late = _late_zero_cap(h, person, 'quota_range')
    _end_credential(h, person, 'eligibility')
    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Workspace, draft['id'])
        frozen = verify(latest(db, draft['id']))
        current = snapshot_inputs(db, db.get(m.Organisation, h.seed['organisation_id']))
        before = copy.deepcopy((frozen, current))
        for include, current_rules in ((False, False), (True, False), (True, True)):
            result = live_safety_inputs(db, workspace, frozen, current=current, include_mandatory=include,
                                        current_mandatory=current_rules)
            assert (frozen, current) == before, (include, current_rules)
            sources = {row.get('_source_policy_id') for row in result['policies'] if row.get('_live_zero')}
            assert {positive['id'], late['id']} <= sources, (include, current_rules)
            assert result['eligibilities'] == current['eligibilities']
        foreign = {**current, 'organisation': {**current['organisation'], 'id': str(uuid.uuid4())}}
        with pytest.raises(ValueError, match='another organisation'):
            live_safety_inputs(db, workspace, frozen, current=foreign)
        assert (frozen, current) == before
    assert _stored_baseline(h, draft) == captured
