"""Cause explanations must use the failing interval and offer fixes that can help."""
import copy

import pytest

from packages.contracts.schemas import SeriesDefinition
from packages.domain.validation import evaluate
from packages.domain.time import aware
from .test_finding_causes import (cause_data, cause_snapshot, finding, policy, quota,
                                 type_definition, uid)


@pytest.mark.parametrize('blocker', ['leave', 'membership'])
def test_coverage_candidates_are_qualified_for_the_observed_interval(cause_data, blocker):
    data, _ = cause_data
    shift = data['shifts'][0]
    if blocker == 'leave':
        type_definition(data, requirements=[{'from_minute': 0, 'to_minute': 120, 'minimum': 1}])
        data['availability'] = [{'id': uid('late-leave-' + pid), 'person_id': pid, 'kind': 'approved_leave',
            'start': '2026-10-04T10:00:00+02:00', 'end': '2026-10-04T12:00:00+02:00'} for pid in data['people']]
    else:
        shift.update(start='2026-10-04T20:00:00+02:00', end='2026-10-05T04:00:00+02:00')
        type_definition(data, requirements=[{'from_minute': 0, 'to_minute': 240, 'minimum': 1}])
        for membership in data['memberships']:
            membership['ends_on'] = '2026-10-05'
    result = finding(data, 'COVERAGE_GAP')
    assert result['cause']['code'] == 'unfilled'
    assert result['cause']['eligible_people'] == len(data['people'])


def test_coverage_candidate_cache_does_not_share_answers_across_intervals(cause_data):
    data, _ = cause_data
    type_definition(data, requirements=[{'minimum': 1}])
    for person in data['people']:
        data['availability'].append({'id': uid('mid-session-' + person), 'person_id': person,
            'kind': 'approved_leave', 'start': '2026-10-04T10:00:00+02:00',
            'end': '2026-10-04T12:00:00+02:00'})
    # A rule clock makes both intervals explicit even without assigned people.
    policy(data, {'kind': 'minimum_cover', 'minimum': 1},
           {'start_time': '08:00', 'end_time': '10:00'}, 'morning-boundary')
    rows = [row for row in evaluate(data)['findings'] if row['code'] == 'COVERAGE_GAP']
    early = next(row for row in rows if aware(row['start']) == aware('2026-10-04T08:00:00+02:00'))
    late = next(row for row in rows if aware(row['start']) == aware('2026-10-04T10:00:00+02:00'))
    assert (early['cause']['code'], early['cause']['eligible_people']) == ('unfilled', len(data['people']))
    assert (late['cause']['code'], late['cause']['eligible_people']) == ('person_unavailable', 0)
    assert [hint['action'] for hint in late['fix_hints']] == ['open_leave']


@pytest.mark.parametrize('irrelevant', ['department', 'future', 'expired'])
def test_unrelated_or_ineffective_maximum_does_not_remove_quota_places(cause_data, irrelevant):
    data, pid = cause_data
    quota(data, pid)
    ceiling = policy(data, {'kind': 'maximum_participants', 'maximum': 0}, name='irrelevant-ceiling')
    if irrelevant == 'department':
        ceiling['department_id'] = uid('other-department')
    elif irrelevant == 'future':
        ceiling['starts_on'] = '2027-01-01'
    else:
        ceiling['ends_on'] = '2026-10-01'
    result = finding(data)
    assert result['cause']['code'] == 'unfilled'
    assert (result['cause']['places_available'], result['cause']['possible']) == (1, 1)


def test_capacity_hint_does_not_suggest_more_seats_for_a_second_personal_duty(cause_data):
    data, pid = cause_data
    type_definition(data, requirements=[{'minimum': 0, 'maximum': 10}])
    quota(data, pid, amount=2)
    result = finding(data)
    assert result['cause']['code'] == 'capacity_short'
    assert [hint['action'] for hint in result['fix_hints']] == ['add_sessions']


@pytest.mark.parametrize('maximum', [None, 10])
def test_coverage_people_shortage_points_to_people_instead_of_more_session_capacity(cause_data, maximum):
    data, _ = cause_data
    type_definition(data, requirements=[{'minimum': len(data['people']) + 1, 'maximum': maximum}])
    result = finding(data, 'COVERAGE_GAP')
    assert result['cause']['code'] == 'capacity_short'
    assert [hint['action'] for hint in result['fix_hints']] == ['open_eligibility']


def test_operational_coverage_uses_current_type_eligibility(cause_data):
    data, _ = cause_data
    shift = data['shifts'][0]
    original = copy.deepcopy(shift['type_snapshot']['definition'])
    type_definition(data, requirements=[{'minimum': 1}], allowed_category_ids=[uid('not-a-held-rank')])
    shift['type_snapshot']['definition'] = original
    data['operational'] = True
    result = finding(data, 'COVERAGE_GAP')
    assert result['cause']['code'] == 'no_eligible_people'
    assert result['cause']['eligible_people'] == 0


def test_explanations_do_not_turn_a_relaxed_coverage_gap_into_a_new_problem(cause_data):
    from packages.domain.feasibility import compare_findings

    data, _ = cause_data
    type_definition(data, requirements=[{'minimum': 2}])
    before = evaluate(data)
    type_definition(data, requirements=[{'minimum': 1}])
    after = evaluate(data)
    phase = lambda checked: {'status': 'requirements_conflict', 'findings': checked['findings'],
                             'diagnostics': [], 'candidate_evidence': []}
    relaxed = compare_findings(phase(before), phase(after))
    assert relaxed['no_new_problems'] and relaxed['comparison_complete']
    assert relaxed['unchanged_existing_count'] == 1 and relaxed['new_or_worse_findings'] == []
    assert not compare_findings(phase(after), phase(before))['no_new_problems']


@pytest.mark.parametrize('change', ['explanation', 'requirement'])
def test_catalogue_impact_ignores_only_explanation_metadata_in_nested_findings(cause_data, monkeypatch, change):
    from apps.api.services import catalogue_preview

    data, _ = cause_data
    before = evaluate(data)
    child = copy.deepcopy(before['findings'][0])
    child.update(code='CAPABILITY_GAP', detail={'required': 2, 'available': 0, 'capability_id': uid('capability')})
    before['findings'][0]['detail']['derived_findings'] = [child]
    after = copy.deepcopy(before)
    if change == 'explanation':
        after['findings'][0]['cause']['possible'] = 1
        nested = after['findings'][0]['detail']['derived_findings'][0]
        nested['cause']['possible'] = 1
        nested['detail'].update(display='0 of 2 (prorated: 1 of 5 days)', proration={'working_days': 1})
        nested['fix_hints'][0]['prefill']['person_id'] = uid('display-person')
    else:
        after['findings'][0]['detail']['derived_findings'][0]['detail']['required'] = 3
    monkeypatch.setattr(catalogue_preview, 'evaluate', lambda snapshot, **kwargs: before if snapshot == 'before' else after)
    result = catalogue_preview.evaluate_preview({'response': {}, 'workspaces': [{
        'workspace_id': uid('preview-workspace'), 'name': 'Synthetic impact', 'status': 'draft',
        'before': 'before', 'after': 'after', 'saved': None}]})['impacts'][0]
    assert bool(result['introduced']) is (change == 'requirement')
    assert bool(result['resolved']) is (change == 'requirement')


def test_summary_retains_cause_hidden_under_an_assigned_person_blocker(cause_data):
    from packages.domain.rota_summary import rota_summary

    data, _ = cause_data
    shift = data['shifts'][0]
    shift['participants'] = [{'id': uid('blocked-assignment-' + pid), 'person_id': pid,
        'start': shift['start'], 'end': shift['end'], 'participation': 'staff', 'overtime': False}
        for pid in data['people']]
    data['availability'] = [{'id': uid('full-leave-' + pid), 'person_id': pid, 'kind': 'approved_leave',
        'start': shift['start'], 'end': shift['end']} for pid in data['people']]
    checked = evaluate(data)
    assert not any(row['code'] == 'COVERAGE_GAP' for row in checked['findings'])
    summary = rota_summary(checked)
    group = next(group for group in summary['cause_groups'] if group['code'] == 'person_unavailable')
    assert group['count'] == 1
    assert set(group['finding_keys']) <= {row['key'] for row in summary['findings']}
    assert summary['issues']['blocking'] == checked['error_count']


@pytest.mark.parametrize('fixed', [None, False, True])
def test_matching_template_keeps_its_usual_assignee_condition_context(cause_data, monkeypatch, fixed):
    from packages.domain import finding_causes

    data, pid = cause_data
    shift = data['shifts'][0]
    quota(data, pid, scope={'conditions': {'conditions': [{'field': 'usual_assignee_ids', 'values': [pid]}]}},
          assignment_type_ids=[shift['assignment_type_id']])
    definition = SeriesDefinition(timezone='Etc/GMT-2', anchor='2026-09-06', service_ids=shift['service_ids'],
        default_person_ids=[pid], usual_assignees_fixed=bool(fixed),
        days=[{'weekday': 6, 'start_time': '08:00', 'end_time': '12:00'}]).model_dump(mode='json')
    if fixed is None:
        definition.pop('usual_assignees_fixed')
    series_id = uid('usual-assignee-series')
    data['recurring_series'] = [{'id': series_id, 'name': 'Matching usual physicians', 'active': True,
        'department_id': data['workspace']['department_id'], 'assignment_type_id': shift['assignment_type_id'],
        'location_id': shift['location_id'], 'revision': 1, 'starts_on': '2026-09-01', 'ends_on': '2026-10-01',
        'definition': definition}]
    source, observed, expand = copy.deepcopy(data['recurring_series']), [], finding_causes.expand_dated

    def expanded(parsed, *args, **kwargs):
        observed.append(parsed.usual_assignees_fixed)
        return expand(parsed, *args, **kwargs)

    monkeypatch.setattr(finding_causes, 'expand_dated', expanded)
    data['shifts'], data['focus_ids'] = [], []
    result = finding(data)
    assert result['cause']['code'] == 'no_candidate_sessions'
    assert [(row['id'], row['action']) for row in result['fix_hints'][0]['matching_series']] == [(series_id, 'extend')]
    assert observed and all(value is bool(fixed) for value in observed)
    assert data['recurring_series'] == source


@pytest.mark.parametrize('maximum,named', [(720, True), (719, False)])
def test_a_night_on_the_date_the_clocks_go_back_is_offered_like_any_other(cause_data, maximum, named):
    """12 hours by the wall and 13 in fact: the session can be saved (#4621), so the hint must name it."""
    from packages.domain.finding_causes import quota_shortfalls

    data, pid = cause_data
    [shift] = data['shifts']
    data['organisation']['timezone'] = 'Europe/London'
    data['workspace'].update(starts_on='2026-10-19', ends_on='2026-10-26')
    type_definition(data, maximum_duration_minutes=maximum)
    data['shifts'], data['focus_ids'] = [], []
    series_id = uid('ended-saturday-night')
    data['recurring_series'] = [{'id': series_id, 'name': 'Saturday night', 'revision': 1, 'active': True,
        'department_id': data['workspace']['department_id'], 'assignment_type_id': shift['assignment_type_id'],
        'location_id': shift['location_id'], 'starts_on': '2026-09-01', 'ends_on': '2026-10-01',
        'definition': SeriesDefinition(timezone='Europe/London', anchor='2026-09-06', service_ids=shift['service_ids'],
            days=[{'weekday': 5, 'start_time': '20:00', 'end_time': '08:00'}]).model_dump(mode='json')}]
    quota(data, pid, starts_on='2026-10-19', ends_on='2026-10-26', overtime='exclude')
    [short] = quota_shortfalls(data)
    assert (short['required'], short['possible'], short['series_ids']) == (1, 0, [series_id] if named else [])


@pytest.mark.parametrize('blocker', [None, 'eligibility', 'restriction', 'occupied', 'cancelled', 'moved'])
def test_personal_extension_needs_a_new_eligible_place(cause_data, blocker):
    from packages.domain.finding_causes import quota_shortfalls

    data, pid = cause_data
    [shift] = data['shifts']
    series_id = uid('ended-sunday')
    definition = SeriesDefinition(timezone='Etc/GMT-2', anchor='2026-09-06', service_ids=shift['service_ids'],
        days=[{'weekday': 6, 'start_time': '08:00', 'end_time': '12:00'}]).model_dump(mode='json')
    data['recurring_series'] = [{'id': series_id, 'name': 'Sunday', 'revision': 1, 'active': True,
        'department_id': data['workspace']['department_id'], 'assignment_type_id': shift['assignment_type_id'],
        'location_id': shift['location_id'], 'starts_on': '2026-09-01', 'ends_on': '2026-10-01',
        'definition': definition}]
    quota(data, pid, overtime='exclude')
    shift['locked'] = True
    if blocker == 'eligibility':
        data['eligibilities'] = [e for e in data['eligibilities'] if e['person_id'] != pid]
    elif blocker == 'restriction':
        policy(data, {'kind': 'restriction', 'weekdays': [6]}, {'person_id': pid}, name='rest-day')
    elif blocker == 'occupied':
        shift['participants'] = [{'id': uid('kept'), 'person_id': pid, 'shift_id': shift['id'],
            'start': shift['start'], 'end': shift['end'], 'participation': 'staff', 'overtime': True}]
    elif blocker in {'cancelled', 'moved'}:
        shift.update(series_id=series_id, occurrence_on='2026-10-04', cancelled=blocker == 'cancelled',
                     series_modified=True, start='2026-10-04T13:00:00+02:00', end='2026-10-04T17:00:00+02:00')
    before = copy.deepcopy(data)
    [short] = quota_shortfalls(data)
    assert (short['required'], short['possible'], short['series_ids']) == (1, 0, [] if blocker else [series_id])
    assert data == before


def ended_monday(h, typ, *, booking='vacant', overtime='include', wednesday=False,
                 metric='duties', amount=1, services=(0,), minimum_types=None):
    from .test_series_reconciliation import template

    who = h.seed['people'][0]
    days = [{'weekday': 0, 'start_time': '08:00', 'end_time': '12:00'}]
    if wednesday:
        days.append({'weekday': 2, 'start_time': '08:00', 'end_time': '11:00'})
    series = template(h, starts_on='2026-09-01', ends_on='2026-10-01', assignment_type_id=typ, definition={
        'timezone': 'Etc/GMT-2', 'anchor': '2026-10-04', 'service_ids': [h.seed['services'][i] for i in services],
        'days': days, 'default_person_ids': [] if booking == 'vacant' else [who],
        'usual_assignees_fixed': booking == 'fixed'})
    if minimum_types == []:
        return h.workspace(), series, None
    minimum = h.policy({'kind': 'block_quota', 'metric': metric, 'comparison': 'minimum', 'amount': amount,
                        'assignment_type_ids': minimum_types or [typ], 'overtime': overtime,
                        'starts_on': '2026-10-04', 'ends_on': '2026-10-11'}, {'person_id': who})
    return h.workspace(), series, minimum


@pytest.mark.parametrize('booking,mode,overtime,offer,outcome', [
    ('fixed', 'rebalance', 'include', False, 'regular'),
    ('movable', 'fill_gaps', 'include', False, 'regular'),
    ('movable', 'rebalance', 'include', False, 'short'),
    ('vacant', 'fill_gaps', 'include', False, 'short'),
    ('fixed', 'rebalance', 'only', False, 'short'),
    ('fixed', 'rebalance', 'only', True, 'short'),
    ('movable', 'rebalance', 'only', True, 'overtime'),
    ('vacant', 'fill_gaps', 'only', True, 'overtime'),
])
def test_extra_cover_hint_distinguishes_kept_work_from_new_overtime(h, booking, mode, overtime, offer, outcome):
    from packages.domain.cp_sat import generate
    from packages.domain.finding_causes import quota_shortfalls
    from packages.domain.validation import finding_observations
    from .test_finding_cause_api import assert_extension, expand_ended
    from .test_mandatory_quota_capacity import structural
    from .test_overtime_extra_cover import extra_type

    who = h.seed['people'][0]
    typ = extra_type(h)['id']
    if offer:
        cap = h.policy({'kind': 'block_quota', 'metric': 'duties', 'comparison': 'maximum', 'amount': 1,
                        'starts_on': '2026-10-04', 'ends_on': '2026-10-11', 'overtime': 'only'})
        permission = h.policy({'kind': 'allocation_overtime', 'required_policy_ids': [cap['id']]},
                              {'person_id': who, 'assignment_type_id': typ}, severity='advisory')
    draft, series, minimum = ended_monday(h, typ, booking=booking, overtime=overtime)
    source = {**h.snapshot(draft), 'generation_options': {'mode': mode}}
    assert_extension(source, series, minimum, who, outcome != 'short')
    if outcome == 'regular':
        # Retention cannot erase a second exclusion alongside the missing offer.
        restricted = copy.deepcopy(source)
        policy(restricted, {'kind': 'restriction', 'weekdays': [0]}, {'person_id': who}, name='monday')
        assert_extension(restricted, series, minimum, who, False)
    saved = {**expand_ended(h, draft, series), 'generation_options': {'mode': mode}}
    assert saved.get('_overtime_current_offers') == source.get('_overtime_current_offers')
    assert saved.get('_overtime_authority') == source.get('_overtime_authority')
    if offer:
        assert any(cap['id'] in row['pins'] for row in source['_overtime_authority'])
        assert any(permission['id'] in row['sources'] for row in source['_overtime_current_offers'])
    [shift] = saved['shifts']
    assert shift['occurrence_on'] == '2026-10-05'
    booked = booking != 'vacant'
    assert [(p['person_id'], p['fixed'], p['overtime']) for p in shift['participants']] == (
        [(who, booking == 'fixed', False)] if booked else [])
    before = copy.deepcopy(saved)
    checked = evaluate(saved)
    warnings = {f['code'] for f in finding_observations(checked)
                if f.get('person_id') == who and f['severity'] == 'warning'}
    assert ('EXTRA_COVER_NOT_OVERTIME' in warnings) == booked
    assert ('OVERTIME_NOT_ALLOWED' in warnings) == (booked and not offer)
    [row] = [r for r in checked['quota_report']['rows'] if r['policy_id'] == minimum['id']]
    assert row['actual'] == int(booked and overtime == 'include')
    assert [(r['possible'], r['series_ids']) for r in quota_shortfalls(saved)] == (
        [(0, [])] if outcome == 'short' else [])
    result = generate(saved, 10, deterministic=True)
    assert saved == before
    if outcome == 'short':
        assert (result['status'], result['solver_status']) == ('requirements_conflict', 'INFEASIBLE')
        [proof] = structural(result)
        assert (proof['rule_id'], proof['person_id'], proof['available_upper_bound']) == (minimum['id'], who, 0)
    else:
        assert result['status'] == 'candidate_feasible' and result['validation']['valid']
        [row] = [r for r in result['validation']['quota_report']['rows'] if r['policy_id'] == minimum['id']]
        assert (row['actual'], row['status']) == (1, 'met')
        if outcome == 'regular':
            assert not result['additions'] and not result['removals']
        else:
            [choice] = result['additions']
            assert choice['shift_id'] == shift['id']
            assert choice['participant']['person_id'] == who and choice['participant']['overtime']


@pytest.mark.parametrize('booking,mode', [('fixed', 'rebalance'), ('movable', 'fill_gaps')])
@pytest.mark.parametrize('metric,amount,credit', [('duties', 2, 1), ('scheduled_hours', 8, 4)])
@pytest.mark.parametrize('overtime', ['include', 'exclude'])
def test_kept_regular_extra_cover_explains_remaining_capacity(h, booking, mode, metric, amount, credit, overtime):
    from packages.domain.cp_sat import generate
    from packages.domain.finding_causes import FindingCauses, quota_shortfalls
    from packages.domain.quotas import period_bounds
    from packages.domain.validation import finding_observations
    from .test_finding_cause_api import expand_ended
    from .test_mandatory_quota_capacity import structural
    from .test_overtime_extra_cover import extra_type

    who, other = h.seed['people'][:2]
    draft, series, minimum = ended_monday(h, extra_type(h)['id'], booking=booking, metric=metric,
                                          amount=amount, overtime=overtime)
    data = {**expand_ended(h, draft, series), 'generation_options': {'mode': mode}}
    before = copy.deepcopy(data)
    [session] = data['shifts']
    [person] = session['participants']
    assert (person['person_id'], person['fixed'], person['overtime']) == (who, booking == 'fixed', False)
    checked = evaluate(data)
    [row] = [r for r in checked['quota_report']['rows'] if r['policy_id'] == minimum['id']]
    assert (row['actual'], row['amount'], row['status']) == (credit, amount, 'below_minimum')
    observations = [f for f in finding_observations(checked) if f.get('person_id') == who]
    assert {'OVERTIME_NOT_ALLOWED', 'EXTRA_COVER_NOT_OVERTIME'} <= {
        f['code'] for f in observations if f['severity'] == 'warning'}
    [gap] = [f for f in observations if f['code'] == 'QUOTA_BELOW_MINIMUM' and f['rule_id'] == minimum['id']]
    cause = gap['cause']
    assert (cause['code'], cause['sessions_found'], cause['eligible_people'], cause['places_available'],
            cause['required'], cause['actual'], cause['possible']) == ('capacity_short', 1, 1, 1, amount, credit, credit)
    [hint] = gap['fix_hints']
    assert (hint['action'], hint['prefill']['shift_ids']) == ('add_sessions', [session['id']])

    # Both people share the same session selector. Only the holder can use the retained form.
    a, b = period_bounds(minimum, data['organisation']['timezone'])
    for order in ((who, other), (other, who)):
        causes = FindingCauses(data)
        for pid in order:
            personal = copy.deepcopy(minimum)
            personal['definition']['scope']['person_id'] = pid
            explanation = causes.quota(personal, pid, a, b, amount)
            facts = explanation['cause']
            expected = [session['id']] if pid == who or overtime == 'include' else []
            assert facts['sessions_found'] == len(expected)
            assert facts['possible'] == (credit if pid == who else 0)
            [suggestion] = explanation['fix_hints']
            assert suggestion['prefill']['shift_ids'] == expected
            if overtime == 'exclude':
                assert facts['code'] == ('capacity_short' if pid == who else 'no_candidate_sessions')
                assert suggestion['action'] == 'add_sessions' and not suggestion['matching_series']
    [short] = quota_shortfalls(data)
    assert (short['required'], short['possible'], short['series_ids']) == (amount, credit, [])
    result = generate(data, 10, deterministic=True)
    assert (result['status'], result['solver_status']) == ('requirements_conflict', 'INFEASIBLE')
    [proof] = structural(result)
    assert (proof['rule_id'], proof['required'], proof['available_upper_bound']) == (minimum['id'], amount, credit)
    assert data == before

    policy(data, {'kind': 'restriction', 'weekdays': [0]}, {'person_id': who}, name='restricted')
    assert finding(data)['cause']['eligible_people'] == 0


@pytest.mark.parametrize('booking', ['vacant', 'movable'])
def test_regular_minimum_cannot_use_new_or_replaced_extra_cover(h, booking):
    from packages.domain.finding_causes import quota_shortfalls
    from .test_finding_cause_api import expand_ended
    from .test_overtime_extra_cover import extra_type

    draft, series, _ = ended_monday(h, extra_type(h)['id'], booking=booking, overtime='exclude', amount=2)
    data = {**expand_ended(h, draft, series), 'generation_options': {'mode': 'rebalance'}}
    before = copy.deepcopy(data)
    gap = finding(data)
    cause = gap['cause']
    assert (cause['code'], cause['actual'], cause['possible'], cause['sessions_found']) == (
        'no_candidate_sessions', int(booking == 'movable'), 0, 0)
    [hint] = gap['fix_hints']
    assert hint['action'] == 'add_sessions' and not hint['prefill']['shift_ids'] and not hint['matching_series']
    [short] = quota_shortfalls(data)
    assert (short['required'], short['possible'], short['series_ids']) == (2, 0, [])
    assert data == before


@pytest.mark.parametrize('services,shared,code', [
    ((), False, 'SERVICE_REQUIRED'), ((0, 1), False, 'UNSUPPORTED_SHARED_DUTY'),
    ((0, 0), True, 'SCHEMA_INVALID'), ((0,), False, None), ((0, 1), True, None),
])
def test_extension_requires_services_that_can_be_materialised(h, services, shared, code):
    from packages.domain.finding_causes import quota_shortfalls
    from .test_finding_cause_api import assert_extension, extend_ended, stored_state
    from .test_overtime_extra_cover import extra_type
    from .test_series_reconciliation import materialise, template

    settings = {'allow_shared_services': True, 'shared_duty_reason': 'Reviewed common duty'} if shared else {}
    typ = extra_type(h, extra_cover=False, **settings)['id']
    draft, series, minimum = ended_monday(h, typ, services=services)
    assert_extension(h.snapshot(draft), series, minimum, h.seed['people'][0], code is None)
    extended = extend_ended(h, draft, series)
    assert extended['definition']['service_ids'] == [h.seed['services'][i] for i in services]
    if code:
        before = stored_state(h, draft)
        failed = h.command('coordinator', 'series.expand', {'workspace_id': draft['id'],
                           'series_ids': [extended['id']]}, revision=draft['revision'], status=422)
        assert failed['error']['code'] == code
        assert not h.detail(draft)['shifts'] and stored_state(h, draft) == before
        # With a writable one: only that one is added, and this one is named with its reason (#4622).
        valid = template(h, days=(2,), assignment_type_id=typ)
        saved = h.command('coordinator', 'series.expand', {'workspace_id': draft['id'],
                          'series_ids': [valid['id'], extended['id']]}, revision=draft['revision'])
        assert [(row['series_id'], row['code']) for row in saved['left_out']] == [(extended['id'], code)]
        assert {row['series_id'] for row in h.detail(draft)['shifts']} == {valid['id']}
    else:
        saved = h.snapshot(materialise(h, extended, draft))
        [shift] = saved['shifts']
        assert sorted(shift['service_ids']) == sorted(extended['definition']['service_ids'])
        assert not quota_shortfalls(saved)


def test_personal_extension_rechecks_stored_attributes_after_a_type_edit(h):
    from packages.domain.finding_causes import quota_shortfalls
    from .test_finding_cause_api import assert_extension, stored_state
    from .test_overtime_extra_cover import extra_type
    from .test_planning_context import post
    from .test_resources_calendars import update
    from .test_series_overlap_api import preview, save, value_of
    from .test_series_reconciliation import materialise, template

    typ = extra_type(h, extra_cover=False)
    original, series, minimum = ended_monday(h, typ['id'])
    value = {**value_of(series), 'ends_on': original['ends_on']}
    assert value['definition']['attributes'] == {}

    def read(draft, writable):
        source = h.snapshot(draft)
        assert not source['shifts']
        before, stored = copy.deepcopy(source), stored_state(h, draft)
        assert_extension(source, series, minimum, h.seed['people'][0], writable)
        assert post(h, draft, 'readiness')['shortfalls'] == quota_shortfalls(source)
        assert source == before and getattr(source, 'read_quality', None) == getattr(before, 'read_quality', None)
        assert stored_state(h, draft) == stored
        return source

    initial = read(original, True)
    preview(h, value, series)
    typ = update(h, 'assignment_types', typ, name='Renamed duty')
    assert read(original, True)['baseline'] == initial['baseline']
    preview(h, value, series)

    field = {'key': 'capacity', 'label': 'Capacity', 'kind': 'number', 'minimum': 0, 'maximum': 10, 'required': True}
    changed = update(h, 'assignment_types', typ, definition={**typ['definition'], 'fields': [field]})
    fresh = h.workspace('After adding a required field')
    for draft in (original, fresh):
        source = read(draft, False)
        if draft is original:
            assert source['baseline'] == initial['baseline']
            assert source['types'][typ['id']] == initial['types'][typ['id']]
        else:
            assert source['types'][typ['id']]['revision'] == changed['revision']
        assert draft['ends_on'] == value['ends_on']
        stored = stored_state(h, draft)
        for request in (preview, save):
            error = request(h, value, series, status=422)['error']
            assert error == {'code': 'VALUE_INVALID', 'message': 'Capacity: value required'}
            assert stored_state(h, draft) == stored
        assert h.snapshot(draft)['baseline'] == source['baseline'] and not h.detail(draft)['shifts']
    # Replay still uses the writer inputs that were available to the original read.
    assert_extension(initial, series, minimum, h.seed['people'][0], True)

    # The stale Monday cannot hide a writable Wednesday or suppress either nominal suggestion.
    attributes = {'capacity': 4}
    valid = template(h, starts_on=series['starts_on'], ends_on=series['ends_on'], assignment_type_id=typ['id'],
                     definition={**series['definition'], 'attributes': attributes,
                                 'days': [{'weekday': 2, 'start_time': '08:00', 'end_time': '12:00'}]})
    mixed = h.workspace('Two ended series')
    source = h.snapshot(mixed)
    source['recurring_series'].sort(key=lambda row: row['id'] != series['id'])
    before = copy.deepcopy(source)
    [short] = quota_shortfalls(source)
    assert (short['code'], short['series_ids']) == ('RECURRING_SESSIONS_ENDED', [valid['id']])
    assert post(h, mixed, 'readiness')['shortfalls'] == [short]
    [hint] = finding(source)['fix_hints']
    assert hint['action'] == 'add_sessions'
    assert [row['id'] for row in hint['matching_series']] == [series['id'], valid['id']]
    assert source == before and getattr(source, 'read_quality', None) == getattr(before, 'read_quality', None)

    value['definition']['attributes'] = attributes
    review = preview(h, value, series)
    extended = save(h, value, series, review['conflict_token'])['record']
    saved = materialise(h, extended, mixed)
    snapshot = h.snapshot(saved)
    [shift] = snapshot['shifts']
    assert (shift['series_id'], shift['occurrence_on'], shift['attributes']) == (series['id'], '2026-10-05', attributes)
    assert not quota_shortfalls(snapshot) and not post(h, saved, 'readiness')['shortfalls']


@pytest.mark.parametrize('shared,change,code', [
    (False, {'maximum_duration_minutes': 180}, 'DURATION_LIMIT'),
    (False, {'default_timing': {'start_time': '08:00', 'end_time': '11:00'}}, 'CONFIGURED_DURATION_REQUIRED'),
    (True, {'allow_shared_services': False, 'shared_duty_reason': ''}, 'UNSUPPORTED_SHARED_DUTY'),
])
def test_existing_empty_draft_checks_current_series_write_limits(h, shared, change, code):
    from .test_finding_cause_api import assert_extension, extend_ended, stored_state
    from .test_overtime_extra_cover import extra_type
    from .test_resources_calendars import update

    settings = {'allow_shared_services': True, 'shared_duty_reason': 'Reviewed common duty'} if shared else {}
    typ = extra_type(h, extra_cover=False, **settings)
    original, series, minimum = ended_monday(h, typ['id'], services=(0, 1) if shared else (0,))
    initial = h.snapshot(original)
    assert_extension(initial, series, minimum, h.seed['people'][0], True)
    requested = {**typ['definition'], **change}
    if code == 'DURATION_LIMIT':
        from .test_duty_staffing_approval import current, decide, edit, save
        pending = save(h, typ, edit(typ, definition=requested))
        assert pending['record'] == current(h, typ) == typ
        assert_extension(h.snapshot(original), series, minimum, h.seed['people'][0], True)
        active = decide(h, pending['staffing_proposal'])['record']
        assert active == current(h, typ) and active['definition']['maximum_duration_minutes'] == 180
    else:
        active = update(h, 'assignment_types', typ, definition=requested)
    assert active['revision'] == typ['revision'] + 1
    source = h.snapshot(original)
    assert source['types'][typ['id']] == initial['types'][typ['id']]
    assert_extension(source, series, minimum, h.seed['people'][0], False)
    fresh = h.workspace('Fresh changed limits')
    assert_extension(h.snapshot(fresh), series, minimum, h.seed['people'][0], False)
    assert_extension(initial, series, minimum, h.seed['people'][0], True)
    extended = extend_ended(h, original, series)
    before = stored_state(h, original)
    failed = h.command('coordinator', 'series.expand', {'workspace_id': original['id'], 'series_id': extended['id']},
                       revision=original['revision'], status=422)
    assert failed['error']['code'] == code
    assert not h.detail(original)['shifts'] and stored_state(h, original) == before


@pytest.mark.parametrize('case', ['extra', 'rank', 'units', 'longer', 'timing_relaxed'])
def test_prospective_personal_credit_matches_current_materialisation(h, case):
    from packages.domain.finding_causes import quota_shortfalls
    from .test_finding_cause_api import assert_extension, extend_ended
    from .test_overtime_extra_cover import extra_type
    from .test_planning_context import post
    from .test_resources_calendars import update
    from .test_series_reconciliation import materialise

    before, change = {}, {}
    if case == 'extra':
        change = {'extra_cover': True, 'extra_cover_unfilled': 'gap'}
    elif case == 'rank':
        other = h.configure('categories', {'name': 'Other category', 'starts_on': '2020-01-01'})['record']
        change = {'allowed_category_ids': [other['id']]}
    elif case == 'units':
        change = {'session_units': 0}
    elif case == 'longer':
        before, change = {'maximum_duration_minutes': 180}, {'maximum_duration_minutes': 240}
    else:
        before = {'default_timing': {'start_time': '08:00', 'end_time': '11:00'}}
        change = {'default_timing': {'start_time': '08:00', 'end_time': '12:00'}}
    typ = extra_type(h, extra_cover=False, **before)
    who = h.seed['people'][0]
    original, series, minimum = ended_monday(h, typ['id'], overtime='exclude',
                                            metric='session_units' if case == 'units' else 'duties')
    frozen = h.snapshot(original)
    old = copy.deepcopy(frozen)
    earns = case in {'longer', 'timing_relaxed'}
    assert_extension(frozen, series, minimum, who, not earns)
    current = update(h, 'assignment_types', typ, definition={**typ['definition'], **change})
    assert current['revision'] == typ['revision'] + 1
    fresh = h.workspace('Fresh prospective definition')
    for draft in (original, fresh):
        source = h.snapshot(draft)
        assert not source['shifts']
        if draft is original:
            assert source['types'][typ['id']]['definition'] == old['types'][typ['id']]['definition']
            assert source['baseline'] == old['baseline']
        else:
            assert source['types'][typ['id']]['revision'] == current['revision']
        # The fresh nominal selector sees extra cover too. Its regular-only pattern no longer matches.
        if case == 'extra' and draft is fresh:
            [short] = quota_shortfalls(source)
            assert (short['code'], short['required'], short['possible'], short['series_ids']) == (
                'PERSON_MINIMUM_SHORTFALL', 1, 0, [])
            [hint] = finding(source)['fix_hints']
            assert hint['action'] == 'add_sessions' and not hint['matching_series']
        else:
            assert_extension(source, series, minimum, who, earns)
        assert post(h, draft, 'readiness')['shortfalls'] == quota_shortfalls(source)

    extended = extend_ended(h, original, series)
    for draft in (original, fresh):
        saved = h.snapshot(materialise(h, extended, draft))
        [shift] = saved['shifts']
        assert shift['type_revision'] == current['revision'] and not shift['participants']
        assert shift['occurrence_on'] == '2026-10-05'
        assert shift['type_snapshot']['definition'] == current['definition']
        shorts = quota_shortfalls(saved)
        if earns:
            assert not shorts
        else:
            [short] = shorts
            assert (short['required'], short['possible'], short['series_ids']) == (1, 0, [])
    assert_extension(frozen, series, minimum, who, not earns)
    assert frozen == old and getattr(frozen, 'read_quality', None) == getattr(old, 'read_quality', None)


def test_previously_materialised_regular_duty_keeps_its_captured_units(h):
    from .test_finding_cause_api import expand_ended
    from .test_overtime_extra_cover import extra_type
    from .test_resources_calendars import update

    typ = extra_type(h, extra_cover=False)
    draft, series, minimum = ended_monday(h, typ['id'], booking='fixed', overtime='exclude', metric='session_units')
    original = expand_ended(h, draft, series)
    changed = update(h, 'assignment_types', typ, definition={
        **typ['definition'], 'extra_cover': True, 'extra_cover_unfilled': 'gap', 'session_units': 0})
    assert changed['revision'] > typ['revision']
    for data in (original, h.snapshot(draft)):
        [shift] = data['shifts']
        assert shift['type_revision'] == typ['revision']
        assert not shift['type_snapshot']['definition']['extra_cover']
        assert not shift['participants'][0]['overtime']
        [row] = [r for r in evaluate(data)['quota_report']['rows'] if r['policy_id'] == minimum['id']]
        assert (row['actual'], row['status']) == (1, 'met')


@pytest.mark.parametrize('wednesday', [False, True])
@pytest.mark.parametrize('settings,code', [
    ({'maximum_duration_minutes': 180}, 'DURATION_LIMIT'),
    ({'default_timing': {'start_time': '08:00', 'end_time': '11:00'}}, 'CONFIGURED_DURATION_REQUIRED'),
])
def test_personal_extension_needs_a_writable_duration(h, settings, code, wednesday):
    from packages.domain.finding_causes import quota_shortfalls
    from .test_finding_cause_api import assert_extension, extend_ended
    from .test_overtime_extra_cover import extra_type
    from .test_series_overlap_api import preview, save, value_of
    from .test_series_reconciliation import materialise

    typ = extra_type(h, extra_cover=False, **settings)['id']
    draft, series, minimum = ended_monday(h, typ, wednesday=wednesday)
    assert_extension(h.snapshot(draft), series, minimum, h.seed['people'][0], wednesday)
    extended = extend_ended(h, draft, series)
    failed = h.command('coordinator', 'series.expand', {'workspace_id': draft['id'], 'series_id': extended['id']},
                       revision=draft['revision'], status=422)
    assert failed['error']['code'] == code and not h.detail(draft)['shifts']
    if wednesday:
        # The full batch fails atomically. Excluding Monday leaves the three-hour witness.
        value = value_of(extended)
        value['definition']['excluded_dates'] = ['2026-10-05']
        review = preview(h, value, extended)
        corrected = save(h, value, extended, review['conflict_token'])['record']
        saved = h.snapshot(materialise(h, corrected, draft))
        assert [s['occurrence_on'] for s in saved['shifts']] == ['2026-10-07']
        assert not quota_shortfalls(saved)


def test_lead_turn_quota_does_not_claim_an_unqualified_person_can_lead(cause_data):
    data, pid = cause_data
    capability = next(iter(data['capabilities']))
    type_definition(data, lead={'minimum': 1, 'capability_ids': [capability]})
    data['grants'] = [row for row in data['grants'] if row['person_id'] != pid]
    quota(data, pid, metric='lead_turns')
    result = finding(data)
    assert result['cause']['code'] == 'no_eligible_people'
    assert result['cause']['eligible_people'] == 0 and result['cause']['possible'] == 0
    assert [hint['action'] for hint in result['fix_hints']] == ['open_eligibility']


@pytest.mark.parametrize('blocker', ['leave', 'rotation'])
def test_unavailable_coverage_pools_share_one_scan_per_interval(cause_data, monkeypatch, blocker):
    from packages.domain import validation

    data, _ = cause_data
    type_definition(data, requirements=[{'minimum': 1, 'maximum': 2}])
    shift = data['shifts'][0]
    data['shifts'] = [{**copy.deepcopy(shift), 'id': uid(f'empty-pool-{blocker}-{n}'),
        **({'start': '2026-10-05T08:00:00+02:00', 'end': '2026-10-05T12:00:00+02:00'} if n == 7 else {})}
        for n in range(8)]
    data['focus_ids'] = [row['id'] for row in data['shifts']]
    if blocker == 'leave':
        data['availability'] = [{'id': uid('empty-pool-leave-' + pid), 'person_id': pid,
            'kind': 'approved_leave', 'start': '2026-10-04T00:00:00+02:00',
            'end': '2026-10-06T00:00:00+02:00'} for pid in data['people']]
    else:
        data['rotations'] = [{'id': uid('empty-pool-rotation-' + pid), 'person_id': pid,
            'department_id': data['workspace']['department_id'], 'starts_on': '2026-10-04',
            'ends_on': '2026-10-06', 'department_available': False} for pid in data['people']]
    scans, synthetic_participants = [], []
    available = validation.available_for_coverage
    participation = validation.participation_for

    def counted_available(snapshot, pid, a, b):
        scans.append((pid, a, b))
        return available(snapshot, pid, a, b)

    def counted_participation(*args):
        synthetic_participants.append(args[1])
        return participation(*args)

    monkeypatch.setattr(validation, 'available_for_coverage', counted_available)
    monkeypatch.setattr(validation, 'participation_for', counted_participation)
    rows = [row for row in evaluate(data)['findings'] if row['code'] == 'COVERAGE_GAP']
    assert len(rows) == len(data['shifts'])
    assert len(scans) == len(set(scans)) == 2 * len(data['people'])
    assert synthetic_participants == []
    assert all(row['cause'] == {'code': 'person_unavailable', 'sessions_found': 1,
        'eligible_people': 0, 'places_available': 2, 'days_in_window': 1, 'days_available': None,
        'required': 1, 'possible': 0, 'actual': 0, 'eligible_people_basis': 'potential_cover_known_records',
        'basis': 'known_records_not_solver_proof',
        'population_people': len(data['people']), 'qualified_people': len(data['people'])} for row in rows)
    assert all([hint['action'] for hint in row['fix_hints']] ==
               (['open_leave'] if blocker == 'leave' else ['open_rotation']) for row in rows)
    assert all(row['fix_hints'][0]['prefill']['shift_ids'] == [row['shift_id']] for row in rows)


def test_empty_coverage_pool_respects_rotation_boundary_and_fresh_evaluation(cause_data):
    data, _ = cause_data
    data['_coverage_availability_cache'] = {}
    type_definition(data, requirements=[{'minimum': 1}])
    first = data['shifts'][0]
    second = {**copy.deepcopy(first), 'id': uid('after-away-boundary'),
              'start': '2026-10-05T08:00:00+02:00', 'end': '2026-10-05T12:00:00+02:00'}
    data['shifts'].append(second)
    data['focus_ids'].append(second['id'])
    data['rotations'] = [{'id': uid('boundary-away-' + pid), 'person_id': pid,
        'department_id': data['workspace']['department_id'], 'starts_on': '2026-10-04',
        'ends_on': '2026-10-05', 'department_available': False} for pid in data['people']]
    original = copy.deepcopy(data)
    before = {row['shift_id']: row['cause'] for row in evaluate(data)['findings'] if row['code'] == 'COVERAGE_GAP'}
    assert data == original
    assert (before[first['id']]['code'], before[first['id']]['eligible_people']) == ('person_unavailable', 0)
    assert (before[second['id']]['code'], before[second['id']]['eligible_people']) == ('unfilled', len(data['people']))
    for rotation in data['rotations']:
        rotation['department_available'] = True
    after = [row['cause'] for row in evaluate(data)['findings'] if row['code'] == 'COVERAGE_GAP']
    assert len(after) == 2 and all(cause['code'] == 'unfilled' and
        cause['eligible_people'] == len(data['people']) for cause in after)


def test_available_coverage_pool_keeps_unavailable_participant_condition_context(cause_data, monkeypatch):
    from packages.domain import validation

    data, pid = cause_data
    type_definition(data, requirements=[{'minimum': 1}])
    shift = data['shifts'][0]
    data['availability'] = [{'id': uid('context-leave-' + other), 'person_id': other,
        'kind': 'approved_leave', 'start': shift['start'], 'end': shift['end']}
        for other in data['people'] if other != pid]
    pools = []
    original = validation.rule_coverage_people

    def contextual(snapshot, peer, a, b, **kwargs):
        if peer['participants']:
            pools.append({person['person_id'] for person in peer['participants']})
        return original(snapshot, peer, a, b, **kwargs)

    monkeypatch.setattr(validation, 'rule_coverage_people', contextual)
    result = finding(data, 'COVERAGE_GAP')
    assert result['cause']['code'] == 'unfilled' and result['cause']['eligible_people'] == 1
    assert pools == [set(data['people'])]


@pytest.mark.parametrize('locked', [False, True])
def test_unfilled_session_fix_uses_its_lock_fact(cause_data, locked):
    from packages.domain.rota_summary import fix_list_context, rota_summary

    data, _ = cause_data
    type_definition(data, requirements=[{'minimum': 1}])
    data['shifts'][0]['locked'] = locked
    original = copy.deepcopy(data)
    checked = {**evaluate(data), 'fix_list_context': fix_list_context(data)}
    cause, = rota_summary(checked)['fix_list']['causes']
    assert cause['action']['kind'] == ('choose_cover' if locked else 'assign')
    assert cause['action']['scope']['shift_ids'] == data['focus_ids']
    assert cause['safety'] and not cause['acknowledgeable']
    historical = copy.deepcopy(checked)
    for session in historical['fix_list_context']['sessions'].values():
        session.pop('locked')
    retained = copy.deepcopy(historical)
    assert rota_summary(historical, data['shifts'])['fix_list']['causes'][0]['action'] == cause['action']
    assert historical == retained
    assert data == original


def test_skill_shortage_fix_names_the_credentialer_without_granting_authority(cause_data):
    from packages.domain.rota_summary import fix_list_context, rota_summary

    data, _ = cause_data
    capability = next(iter(data['capabilities']))
    type_definition(data, requirements=[{'minimum': 1, 'capabilities': [
        {'capability_id': capability, 'minimum': 1}]}])
    data['grants'] = []
    original = copy.deepcopy(data)
    checked = {**evaluate(data), 'fix_list_context': fix_list_context(data)}
    cause, = rota_summary(checked)['fix_list']['causes']
    assert cause['action']['kind'] == 'open_eligibility'
    assert 'A credentialer grants the required skill' in cause['meta']
    assert any(row['code'] == 'CAPABILITY_GAP' for row in cause['evidence'])
    assert cause['safety'] and not cause['acknowledgeable']
    assert data == original





@pytest.mark.parametrize('kind,expected,qualified_count,action', [
    ('empty', 'empty_population', 0, 'open_rotation'),
    ('unqualified', 'no_eligible_people', 0, 'open_eligibility'),
])
def test_coverage_population_and_qualification_remain_distinct(cause_data, kind, expected, qualified_count, action):
    data, _ = cause_data
    type_definition(data, requirements=[{'minimum': 1}])
    if kind == 'empty':
        policy(data, {'kind': 'minimum_cover', 'minimum': 1}, {'person_id': uid('outside-population')}, 'empty-population')
    else:
        data['eligibilities'] = []
    original = copy.deepcopy(data)
    result = finding(data, 'SCOPED_COVERAGE_GAP' if kind == 'empty' else 'COVERAGE_GAP')
    assert result['cause']['code'] == expected
    assert result['cause']['eligible_people'] == result['cause']['possible'] == qualified_count
    assert result['cause']['population_people'] == (0 if kind == 'empty' else len(data['people']))
    assert result['cause']['qualified_people'] == qualified_count
    assert [hint['action'] for hint in result['fix_hints']] == [action]
    assert data == original

@pytest.mark.parametrize('blocker,actions', [
    ('leave', ['open_leave']), ('rotation', ['open_rotation']),
    ('both', ['open_leave', 'open_rotation']), ('split', ['open_leave', 'open_rotation']),
    ('leave-with-unqualified-away', ['open_leave']),
])
def test_coverage_unavailability_actions_use_only_qualified_interval_facts(cause_data, blocker, actions):
    data, _ = cause_data
    type_definition(data, requirements=[{'minimum': 1}])
    shift = data['shifts'][0]
    people = list(data['people'])
    for n, pid in enumerate(people):
        leave = blocker in {'leave', 'both'} or blocker == 'split' and n == 0 or blocker == 'leave-with-unqualified-away' and n > 0
        away = blocker in {'rotation', 'both'} or blocker == 'split' and n > 0 or blocker == 'leave-with-unqualified-away' and n == 0
        if leave:
            data['availability'].append({'id': uid('action-leave-' + pid), 'person_id': pid,
                'kind': 'approved_leave', 'start': shift['start'], 'end': shift['end'],
                'reason': 'PRIVATE_REASON_NOT_FOR_CAUSES', 'category': 'PRIVATE_CATEGORY_NOT_FOR_CAUSES'})
        if away:
            data['rotations'].append({'id': uid('action-away-' + pid), 'person_id': pid,
                'department_id': data['workspace']['department_id'], 'starts_on': '2026-10-04',
                'ends_on': '2026-10-05', 'department_available': False})
    if blocker == 'leave-with-unqualified-away':
        data['eligibilities'] = [r for r in data['eligibilities'] if r['person_id'] != people[0]]
    original = copy.deepcopy(data)
    result = finding(data, 'COVERAGE_GAP')
    assert result['cause']['code'] == 'person_unavailable'
    assert result['cause']['eligible_people'] == result['cause']['possible'] == 0
    assert result['cause']['population_people'] == len(people)
    assert result['cause']['qualified_people'] == len(people) - (blocker == 'leave-with-unqualified-away')
    assert [hint['action'] for hint in result['fix_hints']] == actions
    assert all(hint['prefill']['shift_ids'] == [shift['id']] for hint in result['fix_hints'])
    assert result['severity'] == 'error' and result['shift_id'] == shift['id']
    assert not any('PRIVATE_' in str(value) for value in result.values())
    assert data == original


def test_coverage_absence_actions_reuse_records_once_per_person_interval_and_refresh(cause_data, monkeypatch):
    from packages.domain import candidate_evidence

    data, _ = cause_data
    type_definition(data, requirements=[{'minimum': 1}])
    shift = data['shifts'][0]
    data['shifts'] = [{**copy.deepcopy(shift), 'id': uid(f'absence-record-peer-{n}'),
        **({'start': '2026-10-05T08:00:00+02:00', 'end': '2026-10-05T12:00:00+02:00'} if n == 7 else {})}
        for n in range(8)]
    data['focus_ids'] = [s['id'] for s in data['shifts']]
    data['rotations'] = [{'id': uid('record-away-' + pid), 'person_id': pid,
        'department_id': data['workspace']['department_id'], 'starts_on': '2026-10-04',
        'ends_on': '2026-10-06', 'department_available': False} for pid in data['people']]
    scans, interval = [], []
    original_rows, original_absence = candidate_evidence.person_rows, candidate_evidence._absence_exclusions

    def absence(snapshot, pid, a, b):
        interval[:] = [a, b]
        return original_absence(snapshot, pid, a, b)

    def rows(snapshot, name, pid):
        scans.append((name, pid, *interval))
        return original_rows(snapshot, name, pid)

    monkeypatch.setattr(candidate_evidence, '_absence_exclusions', absence)
    monkeypatch.setattr(candidate_evidence, 'person_rows', rows)
    before = copy.deepcopy(data)
    checked = [r for r in evaluate(data)['findings'] if r['code'] == 'COVERAGE_GAP']
    assert len(checked) == 8 and data == before
    assert all(r['cause']['code'] == 'person_unavailable' and
               [hint['action'] for hint in r['fix_hints']] == ['open_rotation'] for r in checked)
    assert len(scans) == len(set(scans)) <= 4 * len(data['people'])
    changed = copy.deepcopy(data)
    for rotation in changed['rotations']:
        rotation['department_available'] = True
    scans.clear()
    fresh = [r for r in evaluate(changed)['findings'] if r['code'] == 'COVERAGE_GAP']
    assert len(fresh) == 8 and all(r['cause']['code'] == 'unfilled' and
        r['cause']['eligible_people'] == len(data['people']) for r in fresh)
    assert len(scans) == len(set(scans)) <= 4 * len(data['people'])


def test_coverage_facts_do_not_leak_between_evaluations(cause_data):
    data, _ = cause_data
    type_definition(data, requirements=[{'minimum': 1}])
    data['rotations'] = [{'id': uid('evaluation-away-' + pid), 'person_id': pid,
        'department_id': data['workspace']['department_id'], 'starts_on': '2026-10-04',
        'ends_on': '2026-10-06', 'department_available': False} for pid in data['people']]
    first = finding(data, 'COVERAGE_GAP')
    assert first['cause']['code'] == 'person_unavailable'
    assert [hint['action'] for hint in first['fix_hints']] == ['open_rotation']
    data['rotations'] = []
    second = finding(data, 'COVERAGE_GAP')
    assert second['cause']['code'] == 'unfilled'
    assert second['cause']['eligible_people'] == len(data['people'])
    assert all(hint['action'] != 'open_rotation' for hint in second['fix_hints'])


@pytest.mark.parametrize('starts_on,ends_on,blocked', [
    ('2026-10-05', '2026-10-07', True),
    ('2026-10-01', '2026-10-05', True),
    ('2026-10-01', '2026-10-04', False),
])
def test_coverage_rotation_facts_follow_local_midnight_boundaries(cause_data, starts_on, ends_on, blocked):
    from packages.domain.finding_causes import FindingCauses
    from packages.domain.validation import available_for_coverage

    data, _ = cause_data
    type_definition(data, requirements=[{'minimum': 1}])
    shift = data['shifts'][0]
    shift.update(start='2026-10-04T20:00:00+00:00', end='2026-10-05T00:00:00+00:00')
    data['rotations'] = [{'id': uid('boundary-fact-' + pid), 'person_id': pid,
        'department_id': data['workspace']['department_id'], 'starts_on': starts_on,
        'ends_on': ends_on, 'department_available': False} for pid in data['people']]
    cache = {}
    snapshot = {**data, '_coverage_availability_cache': cache}
    start, end = aware(shift['start']), aware(shift['end'])
    for pid in data['people']:
        assert available_for_coverage(snapshot, pid, start, end) is (not blocked)
        assert bool(cache[(pid, start, end)]) is blocked
    result = FindingCauses(data).coverage('COVERAGE_GAP', shift['id'], start, end, {'required': 1})
    assert (result['cause']['code'], result['cause']['eligible_people']) == (
        ('person_unavailable', 0) if blocked else ('unfilled', len(data['people'])))
    assert ([hint['action'] for hint in result['fix_hints']] == ['open_rotation']) is blocked


def test_generation_currency_tracks_writable_extensions_and_preserves_frozen_advice(h):
    from packages.domain.cp_sat import generate
    from packages.domain.input_manifest import feasibility_token, manifest
    from .test_contextual_feasibility import use_checked_activation
    from .test_overtime_extra_cover import extra_type
    from .test_planning_context import post
    from .test_resources_calendars import update
    from .test_solver_search_budget import store_checkpoints

    typ = extra_type(h, extra_cover=False)
    w, _, _ = ended_monday(h, typ['id'])
    w = h.shift(w, people=[])['workspace']
    use_checked_activation(h)
    original = h.snapshot(w)
    ended, short = 'RECURRING_SESSIONS_ENDED', 'PERSON_MINIMUM_SHORTFALL'

    def check_advice(result, code):
        assert {i['code'] for i in result['precheck_issues']} & {ended, short} == {code}

    job = h.command('coordinator', 'job.create', {'kind': 'generation', 'workspace_id': w['id']},
                    revision=w['revision'])['job']
    assert h.process_jobs()

    def historical(stale):
        detail = h.get('coordinator', '/api/jobs/' + job['id'] + '?full=true')['job']
        check_advice(detail['result'], ended)
        assert detail['result_stale'] is stale

    historical(False)
    before = post(h, w, 'readiness')
    assert [i['code'] for i in before['shortfalls']] == [ended]
    saved = []
    check_advice(generate(original, 10, deterministic=True, checkpoint=store_checkpoints(saved)), ended)
    [checkpoint] = saved
    assert checkpoint['model']
    renamed = update(h, 'assignment_types', typ, name='Renamed duty')
    assert h.snapshot(w)['fingerprint'] == original['fingerprint']
    historical(False)
    field = {'key': 'capacity', 'label': 'Capacity', 'kind': 'number', 'minimum': 0, 'maximum': 10, 'required': True}
    changed = update(h, 'assignment_types', renamed, definition={**typ['definition'], 'fields': [field]})
    current = h.snapshot(w)
    after = post(h, w, 'readiness')
    assert feasibility_token(current) == feasibility_token(original)
    assert manifest(current, include_review=True)['review_token'] == manifest(original, include_review=True)['review_token']
    assert [i['code'] for i in after['shortfalls']] == [short]
    assert after['context_fingerprint'] != before['context_fingerprint']
    assert post(h, w, 'readiness', {'expected_fingerprint': before['fingerprint']}, status=409)['error']['code'] == 'STALE_INPUTS'
    historical(True)

    replay = generate(original, 10, deterministic=True, resume_state=copy.deepcopy(checkpoint))
    assert replay['preparation_reused']
    check_advice(replay, ended)
    required = []
    check_advice(generate(current, 10, deterministic=True, checkpoint=store_checkpoints(required)), short)
    [required_checkpoint] = required
    # Isolate the prospective input even when a caller supplies an unchanged outer fingerprint.
    rebuilt = generate({**original, '_series_write_types': current['_series_write_types']}, 10,
                       deterministic=True, resume_state=copy.deepcopy(checkpoint))
    assert not rebuilt['preparation_reused']
    check_advice(rebuilt, short)
    changed = update(h, 'assignment_types', changed, definition={
        **changed['definition'], 'fields': [{**field, 'label': 'Capacity per session'}]})
    assert h.snapshot(w)['fingerprint'] == after['fingerprint']
    update(h, 'assignment_types', changed, definition=typ['definition'])
    restored = post(h, w, 'readiness')
    assert restored['context_fingerprint'] == before['context_fingerprint']
    assert restored['shortfalls'] == before['shortfalls']
    historical(False)
    assert post(h, w, 'readiness', {'expected_fingerprint': after['fingerprint']}, status=409)['error']['code'] == 'STALE_INPUTS'
    replay = generate(current, 10, deterministic=True, resume_state=copy.deepcopy(required_checkpoint))
    assert replay['preparation_reused']
    check_advice(replay, short)
    for reverted in (h.snapshot(w), {**current, '_series_write_types': {}}):
        rebuilt = generate(reverted, 10, deterministic=True, resume_state=copy.deepcopy(required_checkpoint))
        assert not rebuilt['preparation_reused']
        check_advice(rebuilt, ended)


def test_upgrade_rejects_obsolete_duration_advice_without_a_type_edit(h, monkeypatch):
    from packages.contracts.schemas import GenerationOptions
    from packages.domain import input_manifest, solver_resume
    from packages.domain.cp_sat import generate
    from packages.domain.finding_causes import FindingCauses
    from .test_contextual_feasibility import use_checked_activation
    from .test_overtime_extra_cover import extra_type
    from .test_planning_context import post
    from .test_solver_search_budget import store_checkpoints

    ended, short = 'RECURRING_SESSIONS_ENDED', 'PERSON_MINIMUM_SHORTFALL'
    typ = extra_type(h, extra_cover=False, maximum_duration_minutes=180)
    draft, series, _ = ended_monday(h, typ['id'])

    def advice(result):
        return {issue['code'] for issue in result['precheck_issues']} & {ended, short}

    with monkeypatch.context() as old:
        # The earlier reader matched the nominal four-hour Monday without a three-hour write check.
        old.setattr(input_manifest, 'QUOTA_ADVICE_VERSION', None)
        pattern = FindingCauses.pattern
        old.setattr(FindingCauses, 'pattern', lambda self, series, first, last, extension:
                    pattern(self, series, first, last, False))
        w = h.shift(draft, people=[])['workspace']
        use_checked_activation(h)
        original = h.snapshot(w)
        assert not original.get('_series_write_types')
        before = post(h, w, 'readiness')
        [row] = before['shortfalls']
        assert (row['code'], row['series_ids']) == (ended, [series['id']])
        job = h.command('coordinator', 'job.create', {'kind': 'generation', 'workspace_id': w['id']},
                        revision=w['revision'])['job']
        assert h.process_jobs()
        path = '/api/jobs/' + job['id'] + '?full=true'
        historical = h.get('coordinator', path)['job']
        assert historical['result_stale'] is False and advice(historical['result']) == {ended}
        history = '/api/jobs?workspace_id=' + w['id']

        def listed_stale():
            rows = h.get('coordinator', history)['jobs']
            return next(row['result_stale'] for row in rows if row['id'] == job['id'])

        assert listed_stale() is False
        saved = []
        assert advice(generate(original, 10, deterministic=True, checkpoint=store_checkpoints(saved))) == {ended}
        [checkpoint] = saved
        assert checkpoint['model']
        options = GenerationOptions.model_validate(original.get('generation_options', {}))
        old_keys = [solver_resume.resume_key(original, options, False, False, legacy=legacy)
                    for legacy in (False, True)]
        assert checkpoint['key'] == old_keys[0] != old_keys[1]

    current = h.snapshot(w)
    assert not current.get('_series_write_types') and current['types'] == original['types']
    fresh = post(h, w, 'readiness')
    assert [r['code'] for r in fresh['shortfalls']] == [short]
    assert fresh['context_fingerprint'] != before['context_fingerprint']
    assert post(h, w, 'readiness', {'expected_fingerprint': before['fingerprint']}, status=409)['error']['code'] == 'STALE_INPUTS'
    assert listed_stale() is True
    retained = h.get('coordinator', path)['job']
    assert retained['result_stale'] is True
    assert retained['result']['precheck_issues'] == historical['result']['precheck_issues']
    for key in old_keys:
        # Even with the old frozen token, neither the normal nor legacy key may restore obsolete advice.
        result = generate(original, 10, deterministic=True, resume_state={**copy.deepcopy(checkpoint), 'key': key})
        assert not result['preparation_reused'] and advice(result) == {short}
    assert advice(generate(current, 10, deterministic=True)) == {short}


@pytest.mark.parametrize('unrelated_minimum', [False, True])
def test_unbooked_series_edit_preserves_unrelated_generation_and_approval(h, monkeypatch, unrelated_minimum):
    from packages.contracts.schemas import GenerationOptions
    from packages.domain import input_manifest, solver_resume
    from .test_contextual_feasibility import use_checked_activation
    from .test_overtime_extra_cover import extra_type
    from .test_resources_calendars import update

    typ = extra_type(h, extra_cover=False)
    draft, _, _ = ended_monday(h, typ['id'], minimum_types=[h.seed['type']] if unrelated_minimum else [])
    draft = h.shift(draft, people=[])['workspace']
    submitted = h.lifecycle(h.shift(h.workspace('Review ordinary duty'))['workspace'], 'submit')['workspace']
    use_checked_activation(h)
    before, review = h.snapshot(draft), h.snapshot(submitted)
    job = h.command('coordinator', 'job.create', {'kind': 'generation', 'workspace_id': draft['id']},
                    revision=draft['revision'])['job']
    assert h.process_jobs()
    path = '/api/jobs/' + job['id'] + '?full=true'
    assert h.get('coordinator', path)['job']['result_stale'] is False

    def keys(snapshot):
        options = GenerationOptions()
        return (solver_resume.resume_key(snapshot, options, False, False),
                solver_resume.resume_key(snapshot, options, False, False, legacy=True),
                solver_resume.in_memory_preparation_key(snapshot, options, True, False))

    field = {'key': 'capacity', 'label': 'Capacity', 'kind': 'number', 'minimum': 0, 'maximum': 10, 'required': True}
    changed = update(h, 'assignment_types', typ, definition={**typ['definition'], 'fields': [field]})
    edited, submitted_edit = h.snapshot(draft), h.snapshot(submitted)
    assert typ['id'] in edited['_series_write_types']
    assert edited['fingerprint'] == before['fingerprint']
    assert h.get('coordinator', path)['job']['result_stale'] is False
    assert input_manifest.feasibility_token(submitted_edit) == input_manifest.feasibility_token(review)
    assert submitted_edit['input_manifest']['review_token'] == review['input_manifest']['review_token']
    assert submitted_edit['fingerprint'] == review['fingerprint']
    # Hold revisions and outer fingerprints constant, including for a pre-existing type delta on upgrade.
    with_delta = {**before, '_series_write_types': edited['_series_write_types']}
    current = keys(with_delta)
    assert all(current) and current == keys(before)
    with monkeypatch.context() as old:
        old.setattr(input_manifest, 'QUOTA_ADVICE_VERSION', None)
        previous = keys(with_delta)
        assert all(previous) and previous == keys(before)
        assert input_manifest.manifest(with_delta)['token'] == input_manifest.manifest(before)['token']
    assert [a != b for a, b in zip(previous, current)] == [unrelated_minimum] * 3
    assert h.lifecycle(submitted, 'approve', 'approver')['workspace']['status'] == 'approved'
    update(h, 'assignment_types', changed, definition=typ['definition'])
    assert h.snapshot(draft)['fingerprint'] == before['fingerprint']
    assert h.get('coordinator', path)['job']['result_stale'] is False


def test_extension_advice_alone_cannot_reopen_a_satisfied_review(h):
    from packages.domain.input_manifest import feasibility_token
    from .test_overtime_extra_cover import extra_type
    from .test_resources_calendars import update

    typ = extra_type(h, extra_cover=False)
    draft, _, _ = ended_monday(h, typ['id'], minimum_types=[typ['id'], h.seed['type']])
    submitted = h.lifecycle(h.shift(draft)['workspace'], 'submit')['workspace']
    before = h.snapshot(submitted)
    field = {'key': 'capacity', 'label': 'Capacity', 'kind': 'number', 'minimum': 0, 'maximum': 10, 'required': True}
    update(h, 'assignment_types', typ, definition={**typ['definition'], 'fields': [field]})
    after = h.snapshot(submitted)
    assert after['fingerprint'] != before['fingerprint']
    assert feasibility_token(after) == feasibility_token(before)
    assert after['input_manifest']['review_token'] == before['input_manifest']['review_token']
    assert h.lifecycle(submitted, 'approve', 'approver')['workspace']['status'] == 'approved'
