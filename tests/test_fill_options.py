"""Fill options: every person checked for one open place, with only the problems adding them would create."""
import copy
import pytest
from packages.domain.validation import evaluate, finding_observations
from apps.api.services import staffing
from apps.api.services.issues import issue_key
from packages.contracts import schemas as s
from pydantic import ValidationError
from tests.legacy_lead import historical_type

PATH = '/api/planner/fill-options'


def options(h, w, shift_id, status=200, **extra):
    response = h.client('coordinator').post(PATH, json={'workspace_id': w['id'], 'shift_id': shift_id, 'expected_revision': w['revision'], **extra})
    assert response.status_code == status, response.text
    return response.json()



def test_fill_options_equal_loads_use_per_session_shuffle(h, monkeypatch):
    from apps.api.services.issues import best_replacements
    from tests.test_planner_why import why
    old, *candidates = h.seed['people']
    workspace = h.shift(h.workspace(), people=[old])['workspace']
    source = h.snapshot(workspace)
    for pid, name in zip(sorted(candidates), ('Zulu', 'Alpha')):
        source['people'][pid]['display_name'] = name
    monkeypatch.setattr(staffing, 'domain_snapshot', lambda *_, **__: source)
    shift = source['shifts'][0]
    result = options(h, workspace, shift['id'], replace_assignment_id=shift['participants'][0]['id'])
    ordered = [row['person_id'] for row in result['candidates']]
    assert ordered == sorted(candidates, key=lambda pid: staffing.best_order_key(0, 0, pid, shift['id']))
    assert all(row['status'] == 'ok' and row['week_hours'] == row['rota_hours'] == 0
               for row in result['candidates'])
    plan = best_replacements(source, {(shift['id'], old): ['replace']}, set(source['people']))
    explained = why(h, workspace, [shift['id']])['sessions'][0]['rows']
    assert ordered == [row['person_id'] for row in explained if row['group'] == 'free']
    assert plan[0]['replacement_id'] == ordered[0]


@pytest.mark.parametrize('extra', ['none', 'quotas'])
def test_fill_options_rank_and_explain_and_match_the_full_check(h, extra):
    rest = h.policy({'kind': 'min_rest', 'hours': 12})
    if extra == 'quotas':
        # Rolling and fixed quota windows plus an hours cap: the reduced check must still match exactly.
        h.policy({'kind': 'block_quota', 'starts_on': '2026-10-01', 'ends_on': '2026-11-01', 'metric': 'duties', 'comparison': 'maximum', 'amount': 1, 'window_days': 3})
        h.policy({'kind': 'block_quota', 'starts_on': '2026-10-01', 'ends_on': '2026-11-01', 'metric': 'duties', 'comparison': 'maximum', 'amount': 1})
        h.policy({'kind': 'max_hours', 'hours': 16, 'window': 'week', 'include_overtime': True})
    busy = h.seed['people'][0]
    w = h.workspace('Fill options', '2026-10-04', '2026-10-11')
    w = h.shift(w, '2026-10-04T08:00:00+02:00', '2026-10-04T20:00:00+02:00', people=[busy])['workspace']
    w = h.shift(w, '2026-10-06T08:00:00+02:00', '2026-10-06T16:00:00+02:00', people=h.seed['people'][:2], location=1)['workspace']
    w = h.shift(w, '2026-10-04T22:00:00+02:00', '2026-10-05T06:00:00+02:00', people=[], location=1)['workspace']
    target = next(s for s in h.detail(w)['shifts'] if not s['participants'])
    result = options(h, w, target['id'])
    rows = {r['person_id']: r for r in result['candidates']}
    assert busy in rows and rows[busy]['status'] == 'blocked'
    assert any(f['kind'] == 'REST' and f['rule_id'] == rest['id'] for f in rows[busy]['findings'])
    assert rows[busy]['rest_before_hours'] == 2.0
    statuses = [r['status'] for r in result['candidates']]
    assert statuses == sorted(statuses, key=['ok', 'warn', 'blocked'].index), 'best fit first'

    # The reduced per-person check reports exactly what a full evaluation adds for that person.
    source = h.snapshot(w)
    before = evaluate(source)
    for row in result['candidates']:
        if any(f['kind'] == 'NOT ELIGIBLE' and f['code'] != 'NOT_ELIGIBLE' for f in row['findings']):
            continue
        trial = copy.deepcopy(source)
        shift = next(s for s in trial['shifts'] if s['id'] == target['id'])
        shift['participants'].append({**result['slot'], 'person_id': row['person_id'], 'fixed': False, 'supervisor_person_id': None,
                                      'team_lead': False, 'id': 'x', 'shift_id': target['id']})
        key = lambda res: {(f['code'], f['rule_id'], f['start']) for f in res['findings'] if f['person_id'] == row['person_id']}
        # Candidate findings now retain complete session/global deltas (for example a
        # quota observation with person_id set to the candidate), so they may include
        # more than the candidate-only projection used by this legacy parity check.
        assert {(c, r) for c, r, _ in key(evaluate(trial)) - key(before)} <= {
            (f['code'], f['rule_id']) for f in row['findings']}, row['display_name']


@pytest.mark.parametrize(('service', 'queued'), [(0, False), (1, True)], ids=['improves', 'unchanged'])
def test_fill_options_keep_eligible_candidates_with_existing_quota_targets(h, service, queued):
    person = h.seed['people'][0]
    quota = h.policy({'kind': 'block_quota', 'metric': 'duties', 'comparison': 'target', 'amount': 3,
                      'starts_on': '2026-10-04', 'ends_on': '2026-10-11'},
                     {'person_id': person, 'service_id': h.seed['services'][0]}, severity='advisory')
    w = h.shift(h.workspace(), people=[person])['workspace']
    added = h.shift(w, '2026-10-07T08:00:00+03:00', '2026-10-07T12:00:00+03:00', people=[], service=service)
    w, shift_id = added['workspace'], added['shift_id']
    source = h.snapshot(w)

    def shortfalls():
        return {f['code']: (f['severity'], f['detail']['actual']) for f in finding_observations(evaluate(source))
                if f['rule_id'] == quota['id'] and f['person_id'] == person}

    assert shortfalls() == {'QUOTA_BELOW_TARGET': ('warning', 1), 'BALANCE_GOAL': ('warning', 1)}
    result = options(h, w, shift_id)
    row = next(row for row in result['candidates'] if row['person_id'] == person)
    assert row['status'] == 'ok' and row['findings'] == []
    if queued:
        from apps.worker.main import process_one
        from tests.test_fill_options_async import enqueue

        job_id = enqueue(h, w, shift_id)['job']['id']
        assert process_one(h.app.state.engine)
        job = h.get('coordinator', f'/api/jobs/{job_id}')['job']
        assert job['status'] == 'succeeded'
        assert job['result']['candidates'] == result['candidates']
    trial = next(shift for shift in source['shifts'] if shift['id'] == shift_id)
    trial['participants'].append({**result['slot'], 'person_id': person, 'id': 'trial', 'shift_id': shift_id})
    actual = 2 if service == 0 else 1
    assert shortfalls() == {'QUOTA_BELOW_TARGET': ('warning', actual), 'BALANCE_GOAL': ('warning', actual)}
    assert next(shift for shift in h.detail(w)['shifts'] if shift['id'] == shift_id)['participants'] == []


@pytest.mark.parametrize('blocked', [True, False], ids=['new-travel-error', 'exact-travel-buffer'])
def test_ordinary_replacement_checks_the_outgoing_persons_remaining_duties(h, blocked):
    from apps.api.services.issues import best_replacements
    from tests.test_assignment_override_reason import payload
    from tests.test_fill_options_async import completed_options
    from tests.test_replace_ranking import reference_replacements

    outgoing, incoming = h.seed['people'][:2]
    origin, destination = h.seed['locations']
    middle_location = h.configure('locations', {'name': 'Intermediate room', 'starts_on': '2020-01-01',
        'location_type_id': h.seed['location_type']})['record']['id']
    h.seed['locations'].append(middle_location)
    travel = h.policy({'kind': 'travel_buffer', 'minutes': 90, 'from_location_id': origin,
                       'to_location_id': destination})
    w = h.workspace()
    first = h.shift(w, '2026-10-04T08:00:00+03:00', '2026-10-04T09:00:00+03:00', people=[outgoing])
    middle = h.shift(first['workspace'], '2026-10-04T09:15:00+03:00', '2026-10-04T09:45:00+03:00',
                     people=[outgoing], location=2)
    start = '2026-10-04T10:00:00+03:00' if blocked else '2026-10-04T10:30:00+03:00'
    last = h.shift(middle['workspace'], start, '2026-10-04T12:00:00+03:00', people=[outgoing], location=1)
    w, target = last['workspace'], middle['shift_id']
    source = h.snapshot(w)
    shift = next(s for s in source['shifts'] if s['id'] == target)
    [seat] = shift['participants']
    trial = {**source, 'shifts': [dict(s, participants=[{**seat, 'person_id': incoming}])
                                 if s['id'] == target else s for s in source['shifts']]}

    def travel_evidence(checked):
        return [(f['person_id'], f['severity'], f['rule_id'], f['detail']['previous_shift_id'],
                 f['detail']['next_shift_id'], f['detail']['actual_hours'], f['detail']['required_hours'])
                for f in finding_observations(checked) if f['code'] == 'TRAVEL_BUFFER']

    expected = [(outgoing, 'error', travel['id'], first['shift_id'], last['shift_id'], 1, 1.5)] if blocked else []
    assert travel_evidence(evaluate(source)) == []
    trial_check = evaluate(trial)
    assert travel_evidence(trial_check) == expected
    for response in (options(h, w, target, replace_assignment_id=seat['id']),
                     completed_options(h, w, target, replace_assignment_id=seat['id'])):
        [row] = [r for r in response['candidates'] if r['person_id'] == incoming]
        assert (row['status'], row['fills'], row['override_allowed']) == (
            ('blocked', False, False) if blocked else ('ok', True, True))
        assert travel_evidence(row) == expected

    targets = {(target, outgoing): ['replace']}
    [pick] = best_replacements(source, targets, {incoming})
    assert pick['replacement_id'] == (None if blocked else incoming)
    assert reference_replacements(source, targets, {incoming}) == [pick]
    assert shift['participants'] == [seat] and seat['person_id'] == outgoing
    edit = payload(h, w, shift, start=shift['start'], end=shift['end'], people=[incoming],
                   location_id=middle_location, override_reason='Synthetic travel buffer check')
    result = h.command('coordinator', 'shift.update', edit, revision=w['revision'], status=422 if blocked else 200)
    if blocked:
        assert result['error']['code'] == 'EDIT_INVALID'
        [wanted] = [f for f in finding_observations(trial_check) if f['code'] == 'TRAVEL_BUFFER']
        [refusal] = [f for f in result['error']['details']['findings'] if f['code'] == 'TRAVEL_BUFFER']
        keys = ('code', 'severity', 'rule_id', 'person_id', 'shift_id', 'start', 'end')
        assert {key: refusal[key] for key in keys} == {key: wanted[key] for key in keys}
    else:
        assert result['shift_id'] == target


def clipped_reasons_rota(h):
    candidate, incumbent = h.seed['people'][:2]
    h.policy({'kind': 'block_quota', 'metric': 'duties', 'comparison': 'maximum',
              'amount': 1, 'window_days': 14, 'starts_on': '2026-10-01', 'ends_on': '2026-11-08'},
             {'person_id': candidate}, severity='advisory')
    typ = h.configure('assignment_types', {'name': 'Single seat', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 1}]}})['record']['id']
    w = h.workspace(start='2026-10-04', end='2026-10-25')
    for day in (16, 17):
        w = h.shift(w, f'2026-10-{day}T08:00:00+03:00', f'2026-10-{day}T12:00:00+03:00',
                    people=[candidate])['workspace']
    added = h.shift(w, '2026-10-18T08:00:00+03:00', '2026-10-18T12:00:00+03:00', people=[incumbent], typ=typ)
    return added['workspace'], added['shift_id'], candidate, incumbent, typ


def test_fill_options_keep_the_hard_maximum_visible_after_twelve_quota_warnings(h):
    from apps.worker.main import process_one
    from tests.test_assignment_override_reason import payload
    from tests.test_fill_options_async import enqueue

    w, target, candidate, incumbent, typ = clipped_reasons_rota(h)
    result = options(h, w, target)
    source = h.snapshot(w)
    before = evaluate(source)
    shift = next(shift for shift in source['shifts'] if shift['id'] == target)
    shift['participants'].append({**result['slot'], 'id': 'trial', 'shift_id': target, 'person_id': candidate})
    delta = staffing._new_candidate_findings(before, evaluate(source))
    assert sum(f['code'] == 'QUOTA_ABOVE_MAXIMUM' and f['severity'] == 'warning'
               and f['detail']['actual'] == 3 for f in delta) >= 12
    assert any(f['code'] == 'MAXIMUM_PARTICIPANTS' and f['severity'] == 'error' for f in delta)

    job_id = enqueue(h, w, target)['job']['id']
    assert process_one(h.app.state.engine)
    job = h.get('coordinator', f'/api/jobs/{job_id}')['job']
    assert job['status'] == 'succeeded'
    for response in (result, job['result']):
        row = next(row for row in response['candidates'] if row['person_id'] == candidate)
        assert (row['status'], row['fills'], row['override_allowed']) == ('blocked', False, False)
        assert len(row['findings']) == 12
        assert any(f['code'] == 'MAXIMUM_PARTICIPANTS' and f['severity'] == 'error' for f in row['findings'])
        assert (row['findings'][0]['code'], row['findings'][0]['severity']) == ('MAXIMUM_PARTICIPANTS', 'error')
        assert [f['start'] for f in row['findings'][1:]] == [
            f['start'] for f in delta if f['code'] == 'QUOTA_ABOVE_MAXIMUM'][:11]
    edit = payload(h, w, shift, start=shift['start'], end=shift['end'], people=[incumbent, candidate],
                   assignment_type_id=typ, override_reason='Synthetic check of the fixed headcount limit')
    refused = h.command('coordinator', 'shift.update', edit, revision=w['revision'], status=422)['error']
    assert refused['code'] == 'EDIT_INVALID'
    assert any(f['code'] == 'MAXIMUM_PARTICIPANTS' for f in refused['details']['findings'])


@pytest.mark.parametrize('kind, code, refusal', [
    ('zero_quota', 'QUOTA_ABOVE_MAXIMUM', 'MAXIMUM_PARTICIPANTS'),
    ('approved_leave', 'UNAVAILABLE', 'TIME_OVERLAP'),
])
@pytest.mark.parametrize('has_refusal', [False, True], ids=['override', 'hard-refusal'])
def test_fill_options_complete_safety_checks_before_offering_an_override(h, kind, code, refusal, has_refusal):
    from tests.test_assignment_override_reason import absence, payload
    from tests.test_fill_options_async import completed_options

    candidate, incumbent = h.seed['people'][:2]
    w, typ, occupants = h.workspace(), h.seed['type'], []
    if kind == 'zero_quota':
        typ = h.configure('assignment_types', {'name': 'Single seat', 'starts_on': '2020-01-01',
            'definition': {'requirements': [{'minimum': 1, 'maximum': 1}]}})['record']['id']
        if has_refusal:
            occupants = [incumbent]
    elif has_refusal:
        w = h.shift(w, people=[candidate], location=1)['workspace']
    added = h.shift(w, people=occupants, typ=typ)
    w, target = added['workspace'], added['shift_id']
    shift = next(shift for shift in h.detail(w)['shifts'] if shift['id'] == target)
    assert absence(h, kind) == code

    for response in (options(h, w, target), completed_options(h, w, target)):
        [row] = [row for row in response['candidates'] if row['person_id'] == candidate]
        assert (row['status'], row['fills'], row['override_allowed']) == ('blocked', False, not has_refusal)
        errors = {finding['code'] for finding in row['findings'] if finding['severity'] == 'error'}
        assert code in errors
        assert (refusal in errors) is has_refusal
        assert row['findings'][0]['code'] == (refusal if has_refusal else code)

    edit = payload(h, w, shift, people=[*occupants, candidate], assignment_type_id=typ,
                   override_reason='Synthetic check of reasoned assignment admission')
    result = h.command('coordinator', 'shift.update', edit, revision=w['revision'], status=422 if has_refusal else 200)
    if has_refusal:
        assert result['error']['code'] == 'EDIT_INVALID'
        assert any(f['code'] == refusal for f in result['error']['details']['findings'])
    else:
        assert result['shift_id'] == target


@pytest.mark.parametrize('improves', [False, True], ids=['peer-shortfall', 'candidate-improves'])
def test_ordinary_fill_compares_the_full_fair_share_audience(h, improves):
    from tests.test_fill_options_async import completed_options
    from tests.test_replace_ranking import reference_check_people

    candidate, colleague, outside = h.seed['people']
    goal = h.policy({'kind': 'balance_goal', 'metric': 'duties', 'aim': 'max_min', 'period': 'rota',
                     'tolerance_percent': 0, 'tolerance_units': 0},
                    {'person_ids': [candidate, colleague]}, severity='advisory')
    w = h.workspace()
    for day, pid in ([(day, colleague) for day in (4, 5, 6, 7)] if improves else [(5, candidate)]):
        w = h.shift(w, f'2026-10-{day:02}T08:00:00+03:00', f'2026-10-{day:02}T12:00:00+03:00',
                    people=[pid])['workspace']
    w = h.shift(w, '2026-10-08T08:00:00+03:00', '2026-10-08T16:00:00+03:00',
                people=[outside])['workspace']
    added = h.shift(w, '2026-10-09T08:00:00+03:00', '2026-10-09T12:00:00+03:00', people=[])
    w, sid = added['workspace'], added['shift_id']
    source = h.snapshot(w)
    target = next(shift for shift in source['shifts'] if shift['id'] == sid)
    original = evaluate(source, explain_findings=False)
    result = options(h, w, sid)
    trial = {**source, 'shifts': [dict(shift, participants=[
        {**result['slot'], 'person_id': candidate, 'id': 'trial', 'shift_id': sid}])
        if shift['id'] == sid else shift for shift in source['shifts']]}
    proposed = evaluate(trial, explain_findings=False)

    def shortfalls(checked):
        return [(f['person_id'], f['severity'], f['detail']['expected'], f['detail']['low'], f['detail']['actual'])
                for f in finding_observations(checked) if f['rule_id'] == goal['id'] and f['code'] == 'BALANCE_GOAL']

    if improves:
        assert shortfalls(original) == [(candidate, 'warning', 2, 2, 0)]
        assert shortfalls(proposed) == [(candidate, 'warning', 2.5, 2, 1)]
        assert shortfalls({'findings': staffing._new_candidate_findings(original, proposed)}) == []
        assert shortfalls({'findings': staffing._new_candidate_findings(proposed, original)}) == shortfalls(original)
    else:
        assert shortfalls(original) == []
        assert shortfalls(proposed) == [(colleague, 'warning', 1, 1, 0)]

    for response in (result, completed_options(h, w, sid)):
        rows = {row['person_id']: row for row in response['candidates']}
        assert (rows[candidate]['status'], rows[candidate]['fills']) == ('ok' if improves else 'warn', True)
        assert shortfalls(rows[candidate]) == ([] if improves else shortfalls(proposed))
        assert rows[outside]['status'] == 'ok' and shortfalls(rows[outside]) == []

    actual, _ = staffing.check_people(source, target, None, {candidate, outside}, best=True)
    reference, _ = reference_check_people(source, target, None, {candidate, outside}, best=True)
    assert [(row['person_id'], row['status']) for row in actual] == [(candidate if improves else outside, 'ok')]
    assert actual == reference


def test_pair_fair_share_compares_each_partners_deficit(h):
    candidate, first, second = h.seed['people']
    goal = h.policy({'kind': 'balance_goal', 'metric': 'pair_exposure', 'aim': 'min_per_pair',
                     'amount': 3, 'period': 'rota', 'partners': {'match': 'all', 'conditions': [
                         {'field': 'person_ids', 'op': 'any', 'values': [first, second]}]}},
                    {'person_id': candidate}, severity='advisory')
    anchor = h.shift(h.workspace(), people=[candidate, first])
    w = h.shift(anchor['workspace'], '2026-10-05T08:00:00+03:00', '2026-10-05T12:00:00+03:00',
                people=[candidate, second])['workspace']
    typ = h.configure('assignment_types', {'name': 'Pair exposure session', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 2}]}})['record']['id']
    added = h.shift(w, '2026-10-06T08:00:00+03:00', '2026-10-06T12:00:00+03:00', people=[first], typ=typ)
    w, sid = added['workspace'], added['shift_id']
    source = h.snapshot(w)
    target = next(shift for shift in source['shifts'] if shift['id'] == sid)
    result = options(h, w, sid)
    [row] = [row for row in result['candidates'] if row['person_id'] == candidate]
    assert row['status'] == 'ok'
    trial = copy.deepcopy(source)
    next(shift for shift in trial['shifts'] if shift['id'] == sid)['participants'].append(
        {**result['slot'], 'person_id': candidate, 'id': 'trial', 'shift_id': sid})

    def counts(checked):
        [finding] = [f for f in finding_observations(checked) if f['rule_id'] == goal['id'] and f['code'] == 'BALANCE_PAIR']
        assert (finding['person_id'], finding['severity']) == (candidate, 'warning')
        return {p['partner_id']: (p['actual'], p['expected']) for p in finding['detail']['partners']}

    before, after = evaluate(source), evaluate(trial)
    assert counts(before) == {first: (1, 3), second: (1, 3)}
    assert counts(after) == {first: (2, 3), second: (1, 3)}
    assert not any(f['rule_id'] == goal['id'] for f in staffing._new_candidate_findings(before, after))
    assert counts({'findings': staffing._new_candidate_findings(after, before)}) == counts(before)

    anchor_shift = next(shift for shift in source['shifts'] if shift['id'] == anchor['shift_id'])
    replaced = next(seat for seat in anchor_shift['participants'] if seat['person_id'] == first)
    result = options(h, w, anchor_shift['id'], replace_assignment_id=replaced['id'])
    [row] = [row for row in result['candidates'] if row['person_id'] == second]
    assert row['status'] == 'warn'
    assert counts(row) == {first: (0, 3), second: (2, 3)}


@pytest.mark.parametrize('severity', ['advisory', 'mandatory'])
def test_fill_options_keep_a_worsening_weekly_hours_ceiling(h, severity):
    candidate = h.seed['people'][0]
    w = h.workspace(end='2026-10-18')
    w = h.shift(w, '2026-10-05T08:00:00+03:00', '2026-10-05T14:00:00+03:00', people=[candidate])['workspace']
    near = h.shift(w, '2026-10-06T08:00:00+03:00', '2026-10-06T10:00:00+03:00', people=[])
    distant = h.shift(near['workspace'], '2026-10-13T08:00:00+03:00', '2026-10-13T10:00:00+03:00', people=[])
    w = distant['workspace']
    cap = h.policy({'kind': 'max_hours', 'hours': 4, 'window': 'week', 'include_overtime': True},
                   {'person_id': candidate}, severity=severity)
    w = h.refresh_draft_baseline(w)
    finding_severity = 'warning' if severity == 'advisory' else 'error'

    def hours(findings):
        [finding] = [f for f in findings if f['code'] == 'MAX_HOURS' and f['rule_id'] == cap['id']]
        assert finding['severity'] == finding_severity and finding['detail']['maximum'] == 4
        return (finding['start'], finding['end']), finding['detail']['actual']

    week, actual = hours(finding_observations(evaluate(h.snapshot(w))))
    assert actual == 6
    for saved in (near, distant):
        result = options(h, w, saved['shift_id'])
        [row] = [row for row in result['candidates'] if row['person_id'] == candidate]
        if saved is near:
            assert (row['status'], row['fills'], row['override_allowed']) == (
                ('warn', True, True) if severity == 'advisory' else ('blocked', False, False))
            assert hours(row['findings']) == (week, 8)
        else:
            assert row['status'] == 'ok' and row['fills'] and row['findings'] == []


@pytest.mark.parametrize('counted_type', [False, True], ids=['unchanged', 'worsens'])
def test_fill_and_ranked_replacement_compare_standalone_fair_share(h, counted_type):
    from tests.test_replace_ranking import reference_check_people

    candidate, incumbent = h.seed['people'][:2]
    typ = h.seed['type']
    other_type = h.configure('assignment_types', {'name': 'Separate duty type', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1}]}})['record']['id']
    goal = h.policy({'kind': 'balance_goal', 'metric': 'duties', 'aim': 'target', 'amount': 0, 'period': 'rota',
                     'tolerance_percent': 0, 'tolerance_units': 0, 'assignment_type_ids': [typ]},
                    {'person_id': candidate}, severity='advisory')
    quota = h.policy({'kind': 'block_quota', 'metric': 'duties', 'comparison': 'target', 'amount': 3,
                      'starts_on': '2026-10-04', 'ends_on': '2026-10-11', 'assignment_type_ids': [typ]},
                     {'person_id': candidate}, severity='advisory')
    w = h.shift(h.workspace(), people=[candidate])['workspace']
    added = h.shift(w, '2026-10-07T08:00:00+03:00', '2026-10-07T12:00:00+03:00',
                    people=[incumbent], typ=typ if counted_type else other_type)
    w, shift_id = added['workspace'], added['shift_id']
    source = h.snapshot(w)
    shift = next(shift for shift in source['shifts'] if shift['id'] == shift_id)
    [seat] = shift['participants']
    canonical = evaluate(source)
    assert any(f['code'] == 'BALANCE_GOAL' and f['rule_id'] == quota['id'] for f in finding_observations(canonical))
    trial = {**source, 'shifts': [dict(s, participants=[dict(seat, person_id=candidate)])
                                if s['id'] == shift_id else s for s in source['shifts']]}
    for checked, actual in ((canonical, 1), (evaluate(trial), 2 if counted_type else 1)):
        [finding] = [f for f in finding_observations(checked) if f['code'] == 'BALANCE_GOAL' and f['rule_id'] == goal['id']]
        assert (finding['detail']['actual'], finding['detail']['status']) == (actual, 'above')
    result = options(h, w, shift_id, replace_assignment_id=seat['id'])
    picked = next(row for row in result['candidates'] if row['person_id'] == candidate)
    assert picked['status'] == ('warn' if counted_type else 'ok')
    assert [(f['code'], f['rule_id']) for f in picked['findings']] == (
        [('BALANCE_GOAL', goal['id'])] if counted_type else [])
    actual, _ = staffing.check_people(source, shift, seat, {candidate}, best=True)
    expected, _ = reference_check_people(source, shift, seat, {candidate}, best=True)
    assert actual == expected
    assert [(row['person_id'], row['status']) for row in actual] == [(candidate, picked['status'])]


@pytest.mark.parametrize('dimension', ['service', 'participation'])
@pytest.mark.parametrize('reverse_sources', [False, True])
def test_ordinary_quotas_keep_distinct_bounds_when_counts_converge(h, reverse_sources, dimension):
    from apps.api.services.rule_effects import effect_projection
    from packages.domain.finding_identity import finding_index
    from packages.domain.rule_effects import observed_effect
    from tests.test_rule_map import rule, U

    candidate, incumbent = h.seed['people'][:2]
    w = h.workspace()
    for day, group in ((4, 0), (5, 0), (6, 1), (7, 1), (8, 1)):
        w = h.shift(w, f'2026-10-{day:02}T08:00:00+02:00', f'2026-10-{day:02}T12:00:00+02:00',
                    people=[candidate], service=group if dimension == 'service' else 0)['workspace']
    placed = h.shift(w, '2026-10-09T08:00:00+02:00', '2026-10-09T12:00:00+02:00', people=[incumbent])
    source = h.snapshot(placed['workspace'])
    maximum = {'kind': 'block_quota', 'metric': 'duties', 'comparison': 'maximum', 'amount': 1,
               'starts_on': '2026-10-04', 'ends_on': '2026-10-11', 'participation': ['staff', 'trainee']}
    if dimension == 'participation':
        for shift in source['shifts']:
            if '2026-10-06' <= shift['start'] < '2026-10-09':
                shift['participants'][0]['participation'] = 'trainee'
        a, b = [rule(source, f'Role quota {kind}', {**maximum, 'participation': [kind]}, {'person_id': candidate})
                for kind in ('staff', 'trainee')]
    else:
        a, b = [rule(source, f'Service quota {n}', maximum, {'person_id': candidate, 'service_id': service})
                for n, service in enumerate(h.seed['services'][:2])]
    a['id'], b['id'] = sorted((a['id'], b['id']), reverse=reverse_sources)
    source['policies'] = [a, b]
    source['quota_context'] = {'complete': True, 'start': '2026-10-04T00:00:00+02:00',
                               'end': '2026-10-11T00:00:00+02:00', 'publications': []}
    before = evaluate(source, explain_findings=False)
    session = next(row for row in source['shifts'] if row['id'] == placed['shift_id'])
    [pick], _ = staffing.check_people(source, session, session['participants'][0], {candidate})
    trial = copy.deepcopy(source)
    next(row for row in trial['shifts'] if row['id'] == session['id'])['participants'][0]['person_id'] = candidate
    after = evaluate(trial, explain_findings=False)

    def maxima(checked):
        return {f['rule_id']: (f['severity'], f['detail']['actual']) for f in finding_observations(checked)
                if f['code'] == 'QUOTA_ABOVE_MAXIMUM'}

    assert maxima(before) == {a['id']: ('error', 2), b['id']: ('error', 3)}
    assert maxima(after) == {a['id']: ('error', 3), b['id']: ('error', 3)}
    assert pick['status'] == 'blocked' and maxima(pick) == {a['id']: ('error', 3)}
    assert observed_effect(before, after)['mandatory'] == {'adds': 1, 'clears': 0}
    assert observed_effect(after, before)['mandatory'] == {'adds': 0, 'clears': 0}
    assert effect_projection(source, before, trial, after)['new_must_checks'] == 1
    assert effect_projection(trial, after, source, before)['new_must_checks'] == 0

    def recite(policy, name, participation):
        return {**policy, 'id': U(name), 'definition': {**policy['definition'],
            'rule': {**policy['definition']['rule'], 'participation': participation}}}

    participation_a = a['definition']['rule']['participation']
    participation_b = b['definition']['rule']['participation']
    recited = evaluate({**trial, 'policies': [
        recite(b, 'Recited B', participation_b), recite(a, 'Recited A', participation_a),
        recite(a, 'Equivalent A', participation_a[::-1])]}, explain_findings=False)
    assert len(maxima(recited)) == 3
    assert len([f for f in finding_index(recited).values() if f['code'] == 'QUOTA_ABOVE_MAXIMUM']) == 2
    for old, new in ((after, recited), (recited, after)):
        effect = observed_effect(old, new)
        assert effect['mandatory'] == {'adds': 0, 'clears': 0}
        assert len([f for f in effect['recited'] if f['code'] == 'QUOTA_ABOVE_MAXIMUM']) == 2


@pytest.mark.parametrize('alias', ['all-participation', 'single-service', 'single-rank'])
def test_equivalent_quota_filters_have_no_mandatory_effect(h, alias):
    from apps.api.services.rule_effects import effect_projection
    from packages.domain.rule_effects import observed_effect
    from tests.test_rule_map import rule

    candidate = h.seed['people'][0]
    w = h.shift(h.workspace(), people=[candidate])['workspace']
    w = h.shift(w, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00',
                people=[candidate])['workspace']
    source = h.snapshot(w)
    source['quota_context'] = {'complete': True, 'start': '2026-10-04T00:00:00+02:00',
                               'end': '2026-10-11T00:00:00+02:00', 'publications': []}
    maximum = {'kind': 'block_quota', 'metric': 'duties', 'comparison': 'maximum', 'amount': 1,
               'starts_on': '2026-10-04', 'ends_on': '2026-10-11'}
    scope = {'person_id': candidate}
    service = h.seed['services'][0]
    if alias == 'all-participation':
        original = rule(source, 'Original quota', maximum, scope)
        revised = rule(source, 'Revised quota', {**maximum, 'participation': ['staff', 'trainee', 'supervisor']}, scope)
    elif alias == 'single-service':
        original = rule(source, 'Original quota', maximum, {**scope, 'service_id': service})
        revised = rule(source, 'Revised quota', maximum, {**scope, 'service_ids': [service]})
    else:
        rank = h.seed['category']
        original = rule(source, 'Original quota', maximum, {**scope, 'category_id': rank})
        revised = rule(source, 'Revised quota', maximum, {**scope, 'category_ids': [rank]})
    snapshots = [{**source, 'policies': [p]} for p in (original, revised)]
    validations = [evaluate(data, explain_findings=False) for data in snapshots]
    for checked in validations:
        [finding] = [f for f in finding_observations(checked) if f['code'] == 'QUOTA_ABOVE_MAXIMUM']
        assert (finding['person_id'], finding['severity'], finding['detail']['actual'],
                finding['detail']['amount']) == (candidate, 'error', 2, 1)
    for a, b in ((0, 1), (1, 0)):
        assert observed_effect(validations[a], validations[b])['mandatory'] == {'adds': 0, 'clears': 0}
        assert effect_projection(snapshots[a], validations[a], snapshots[b], validations[b])['new_must_checks'] == 0


def test_rank_quota_bounds_distinguish_dated_membership_changes(h):
    from packages.domain.finding_identity import finding_index
    from tests.test_rule_map import rule

    person = h.seed['people'][0]
    early = h.seed['category']
    late = h.configure('categories', {'name': 'Second rank', 'starts_on': '2020-01-01'})['record']['id']
    w = h.shift(h.workspace(), people=[person])['workspace']
    w = h.shift(w, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00', people=[person])['workspace']
    source = h.snapshot(w)
    member = next(m for m in source['memberships'] if m['person_id'] == person and m['category_id'] == early)
    source['memberships'] = [m for m in source['memberships'] if m is not member] + [
        {**member, 'ends_on': '2026-10-05'}, {**member, 'category_id': late, 'starts_on': '2026-10-05'}]
    source['quota_context'] = {'complete': True, 'start': '2026-10-04T00:00:00+02:00',
                               'end': '2026-10-11T00:00:00+02:00', 'publications': []}
    maximum = {'kind': 'block_quota', 'metric': 'duties', 'comparison': 'maximum', 'amount': 0,
               'starts_on': '2026-10-04', 'ends_on': '2026-10-11'}
    source['policies'] = [
        rule(source, 'First rank quota', maximum, {'person_id': person, 'category_id': early}),
        rule(source, 'Second rank quota', maximum, {'person_id': person, 'category_ids': [late]})]
    findings = [f for f in finding_index(evaluate(source)).values() if f['code'] == 'QUOTA_ABOVE_MAXIMUM']
    assert len(findings) == 2
    assert {(f['rule_id'], f['person_id'], f['detail']['actual'], f['detail']['amount']) for f in findings} == {
        (p['id'], person, 1, 0) for p in source['policies']}


def test_quota_target_metrics_keep_distinct_fair_share_effects(h):
    from apps.api.services.rule_effects import effect_projection
    from packages.domain.finding_identity import finding_index
    from packages.domain.rule_effects import observed_effect
    from tests.test_rule_map import rule

    person = h.seed['people'][0]
    typ = h.configure('assignment_types', {'name': 'One unit duty', 'starts_on': '2020-01-01',
        'definition': {'session_units': 1}})['record']['id']
    source = h.snapshot(h.shift(h.workspace(), people=[person], typ=typ)['workspace'])
    source['quota_context'] = {'complete': True, 'start': '2026-10-04T00:00:00+02:00',
                               'end': '2026-10-11T00:00:00+02:00', 'publications': []}
    target = {'kind': 'block_quota', 'comparison': 'target', 'amount': 3,
              'starts_on': '2026-10-04', 'ends_on': '2026-10-11'}
    duties, units = [rule(source, label, {**target, 'metric': metric}, {'person_id': person},
                          severity='advisory')
                     for label, metric in (('Duty target', 'duties'), ('Unit target', 'session_units'))]
    baseline = {**source, 'policies': [duties]}
    proposal = {**source, 'policies': [duties, units]}
    before, after = evaluate(baseline), evaluate(proposal)
    goals = [f for f in finding_observations(after) if f['code'] == 'BALANCE_GOAL']
    assert len({f['detail']['goal_id'] for f in goals}) == 2
    assert {(f['detail']['metric'], f['detail']['actual'], f['detail']['expected']) for f in goals} == {
        ('duties', 1, 3), ('session_units', 1, 3)}
    assert sum(f['code'] == 'BALANCE_GOAL' for f in finding_index(after).values()) == 2
    assert observed_effect(before, after)['advisory'] == {'adds': 2, 'clears': 0}
    assert observed_effect(after, before)['advisory'] == {'adds': 0, 'clears': 2}
    assert effect_projection(baseline, before, proposal, after)['effect']['advisory']['adds'] == 2
    assert effect_projection(proposal, after, baseline, before)['effect']['advisory']['clears'] == 2


@pytest.mark.parametrize('citation', ['policy-id', 'line-number'])
def test_reciting_quota_target_keeps_the_same_fair_share_obligation(h, citation):
    from packages.domain.rule_effects import observed_effect
    from tests.test_rule_map import rule, U

    candidate = h.seed['people'][0]
    source = h.snapshot(h.shift(h.workspace(), people=[candidate])['workspace'])
    source['quota_context'] = {'complete': True, 'start': '2026-10-04T00:00:00+02:00',
                               'end': '2026-10-11T00:00:00+02:00', 'publications': []}
    target = {'kind': 'block_quota', 'metric': 'duties', 'comparison': 'target', 'amount': 3,
              'starts_on': '2026-10-04', 'ends_on': '2026-10-11'}
    policy = rule(source, 'Quota target', target, {'person_id': candidate},
                  severity='advisory', balance_between_people=citation == 'policy-id')
    if citation == 'line-number':
        policy['template_line'] = {'id': U('Target line'), 'line': 0, 'slot': 'target'}
    recited = copy.deepcopy(policy)
    if citation == 'policy-id':
        recited['id'] = U('Recited target')
    else:
        recited['template_line']['line'] = 2

    def checked(rule):
        return evaluate({**source, 'policies': [rule]}, explain_findings=False)

    before, after = checked(policy), checked(recited)
    goal_ids = []
    for validation in (before, after):
        [goal] = [f for f in finding_observations(validation) if f['code'] == 'BALANCE_GOAL'
                  and f['rule_id'] in {policy['id'], recited['id']}]
        assert (goal['person_id'], goal['detail']['actual'], goal['detail']['expected']) == (candidate, 1, 3)
        goal_ids.append(goal['detail']['goal_id'])
    assert goal_ids[0] != goal_ids[1]
    for old, new in ((before, after), (after, before)):
        assert observed_effect(old, new)['advisory'] == {'adds': 0, 'clears': 0}

    increased = copy.deepcopy(recited)
    increased['definition']['rule']['amount'] = 4
    assert observed_effect(before, checked(increased))['advisory'] == {'adds': 2, 'clears': 0}


@pytest.mark.parametrize(('comparison', 'severity', 'code', 'status'), [
    ('minimum', 'mandatory', 'QUOTA_BELOW_MINIMUM', 'blocked'),
    ('target', 'advisory', 'QUOTA_BELOW_TARGET', 'warn'),
])
@pytest.mark.parametrize('amount', [1, 2], ids=['new', 'worse'])
def test_fill_options_keep_new_and_worse_replacement_quota_findings(h, comparison, severity, code, status, amount):
    outgoing, candidate = h.seed['people'][:2]
    quota = h.policy({'kind': 'block_quota', 'metric': 'duties', 'comparison': comparison, 'amount': amount,
                      'starts_on': '2026-10-04', 'ends_on': '2026-10-11'}, {'person_id': outgoing}, severity=severity)
    w = h.shift(h.workspace(), people=[outgoing])['workspace']
    source = h.snapshot(w)
    shift = source['shifts'][0]

    def shortfalls():
        return [(f['severity'], f['detail']['actual'], f['detail']['amount'])
                for f in finding_observations(evaluate(source))
                if f['rule_id'] == quota['id'] and f['person_id'] == outgoing and f['code'] == code]

    finding_severity = 'error' if severity == 'mandatory' else 'warning'
    assert shortfalls() == ([(finding_severity, 1, amount)] if amount > 1 else [])
    result = options(h, w, shift['id'], replace_assignment_id=shift['participants'][0]['id'])
    row = next(row for row in result['candidates'] if row['person_id'] == candidate)
    assert row['status'] == status
    [finding] = [f for f in row['findings'] if f['code'] == code]
    assert (finding['rule_id'], finding['person_id']) == (quota['id'], outgoing)
    assert (finding['severity'], finding['detail']['actual'], finding['detail']['amount']) == (finding_severity, 0, amount)
    if comparison == 'target':
        [goal] = [f for f in row['findings'] if f['code'] == 'BALANCE_GOAL' and f['rule_id'] == quota['id']]
        assert (goal['severity'], goal['person_id'], goal['detail']['actual']) == ('warning', outgoing, 0)
    shift['participants'][0]['person_id'] = candidate
    assert shortfalls() == [(finding_severity, 0, amount)]


@pytest.mark.parametrize('scope_limit', [True, False], ids=['snapshot-limit', 'audience-recovery'])
def test_fill_options_require_complete_quota_evidence(h, monkeypatch, scope_limit):
    from packages.domain import quotas

    candidate = h.seed['people'][0]
    rule = {'kind': 'block_quota', 'metric': 'duties', 'comparison': 'maximum', 'amount': 1,
            'starts_on': '2026-10-04', 'ends_on': '2026-10-11'}
    h.policy(rule)
    named = h.policy(rule, {'person_id': candidate})
    added = h.shift(h.workspace(), people=[])
    w, shift_id = added['workspace'], added['shift_id']
    if scope_limit:
        monkeypatch.setenv('ROTA_MAX_QUOTA_POLICIES', '1')
    else:
        monkeypatch.setattr(quotas, 'MAX_SUBJECTS', 1)

    source = h.snapshot(w)
    assert source['quota_context']['limit_exceeded'] == scope_limit
    assert not evaluate(source)['quota_report']['complete']
    result = options(h, w, shift_id)
    [row] = [r for r in result['candidates'] if r['person_id'] == candidate]

    data = {**source, 'quota_subjects': {candidate}}
    data['shifts'][0]['participants'].append({**result['slot'], 'person_id': candidate, 'id': 'trial',
                                              'shift_id': shift_id})
    checked = evaluate(data)
    assert checked['quota_report']['complete'] == (not scope_limit)
    if scope_limit:
        assert row['status'] == 'blocked' and not row['fills']
        assert any(f['code'] == 'QUOTA_SCOPE_LIMIT' and f['severity'] == 'error' for f in row['findings'])
    else:
        [observation] = [f for f in checked['quota_report']['rows'] if f['policy_id'] == named['id']]
        assert (observation['status'], observation['actual']) == ('met', 1)
        assert row['status'] == 'ok' and row['fills']


@pytest.mark.parametrize(('scenario', 'amount', 'before', 'after'), [
    ('new', 2, 2, 1),
    ('worse', 3, 2, 1),
    ('unchanged', 2, 1, 1),
    ('improves', 3, 1, 2),
])
def test_fill_options_compare_approved_quota_exception_warnings(h, scenario, amount, before, after):
    outgoing, candidate = h.seed['people'][:2]
    subject = candidate if scenario == 'improves' else outgoing
    window = {'starts_on': '2026-10-04', 'ends_on': '2026-10-11'}
    rule = h.policy({'kind': 'block_quota', 'metric': 'duties', 'comparison': 'minimum',
                     'amount': amount, **window},
                    {'person_id': subject, 'service_id': h.seed['services'][0]}, exception=True)
    exception = h.command('coordinator', 'exception.create', {'policy_id': rule['id'], 'person_id': subject,
        **window, 'reason': 'Reviewed workload exception'})['record']
    h.command('approver', 'exception.approve', {'reason': 'Independent full-block approval'},
              exception['id'], exception['revision'])
    w = h.shift(h.workspace(), people=[subject])['workspace']
    added = h.shift(w, '2026-10-10T08:00:00+03:00', '2026-10-10T12:00:00+03:00',
                    people=[outgoing], service=int(scenario == 'unchanged'))
    w = added['workspace']
    source = h.snapshot(w)
    shift = next(r for r in source['shifts'] if r['id'] == added['shift_id'])

    def warnings():
        return [f for f in finding_observations(evaluate(source))
                if f['code'] == 'RULE_EXCEPTION' and f['rule_id'] == rule['id']]

    def evidence(f):
        return f['severity'], f['person_id'], f['detail']['actual'], f['detail']['amount'], f['detail']['exception_id']

    assert [evidence(f) for f in warnings()] == (
        [('warning', subject, before, amount, exception['id'])] if before < amount else [])
    result = options(h, w, shift['id'], replace_assignment_id=shift['participants'][0]['id'])
    [row] = [r for r in result['candidates'] if r['person_id'] == candidate]
    shift['participants'][0]['person_id'] = candidate
    assert [evidence(f) for f in warnings()] == [('warning', subject, after, amount, exception['id'])]
    assert row['fills']
    if scenario in {'new', 'worse'}:
        assert row['status'] == 'warn'
        [finding] = [f for f in row['findings'] if f['code'] == 'RULE_EXCEPTION' and f['rule_id'] == rule['id']]
        assert evidence(finding) == ('warning', subject, after, amount, exception['id'])
    else:
        assert row['status'] == 'ok' and row['findings'] == []


@pytest.mark.parametrize('supervised', [False, True], ids=['ordinary', 'supervised'])
def test_replacement_rejects_truncated_quota_catalogue_outside_retained_windows(h, monkeypatch, supervised):
    from apps.worker.main import process_one
    from packages.domain import quotas
    from .test_fill_options_async import enqueue

    candidate, supervisor, outgoing = h.seed['people']
    typ = None
    kept = []
    if supervised:
        h.command('coordinator', 'membership.create', {'person_id': candidate,
            'category_id': h.seed['trainee_category'], 'starts_on': '2020-01-01'})
        typ = h.configure('assignment_types', {'name': 'Quota check supervised duty', 'starts_on': '2020-01-01',
            'definition': {'requirements': [{'minimum': 2}], 'supervision': {
                'trainee_category_ids': [h.seed['trainee_category']], 'capability_id': h.seed['supervisor_capability'],
                'trainees_per_supervisor': 2, 'require_pairing': True}}})['record']['id']
        kept = [supervisor]
    rule = {'kind': 'block_quota', 'metric': 'duties', 'comparison': 'maximum', 'amount': 0}
    h.policy({**rule, 'amount': 5, 'starts_on': '2026-10-04', 'ends_on': '2026-10-08', 'window_days': 1})
    cap = h.policy({**rule, 'starts_on': '2026-10-09', 'ends_on': '2026-10-11'}, {'person_id': candidate})
    duty = h.shift(h.workspace(), '2026-10-10T08:00:00+03:00', '2026-10-10T12:00:00+03:00',
                   people=[*kept, outgoing], typ=typ)
    w, shift_id = duty['workspace'], duty['shift_id']
    source = h.snapshot(w)
    seat = next(p for p in source['shifts'][0]['participants'] if p['person_id'] == outgoing)
    trial = copy.deepcopy(source)
    proposed_seat = next(p for p in trial['shifts'][0]['participants'] if p['id'] == seat['id'])
    proposed_seat.update(person_id=candidate)
    if supervised:
        proposed_seat.update(participation='trainee', supervisor_person_id=supervisor)
    assert any(f['code'] == 'QUOTA_ABOVE_MAXIMUM' and f['rule_id'] == cap['id'] and f['person_id'] == candidate
               for f in finding_observations(evaluate(trial)))

    monkeypatch.setattr(quotas, 'MAX_ROWS', 2)
    truncated = h.snapshot(w)
    assert truncated['quota_context']['limit_exceeded']
    prefix = quotas.applicable_policies(truncated)
    assert prefix and all(p['definition']['rule']['ends_on'] <= '2026-10-09' for p in prefix)
    quota_calls, real = [], staffing.evaluate

    def counted(data, **kwargs):
        if kwargs.get('quota_only') and data.get('_staffing_baseline') == 'quota_baseline':
            quota_calls.append(data['quota_subjects'])
        return real(data, **kwargs)

    monkeypatch.setattr(staffing, 'evaluate', counted)
    result = options(h, w, shift_id, replace_assignment_id=seat['id'])
    assert {candidate, outgoing} in quota_calls
    [row] = [r for r in result['candidates'] if r['person_id'] == candidate]
    assert row['status'] == 'blocked' and not row['fills']
    assert [(f['code'], f['severity']) for f in row['findings'] if f['code'].startswith('QUOTA_')] == [
        ('QUOTA_SCOPE_LIMIT', 'error')]
    if supervised:
        assert row['supervision']['proposal']['supervisor_person_id'] == supervisor

    job_id = enqueue(h, w, shift_id, replace_assignment_id=seat['id'])['job']['id']
    assert process_one(h.app.state.engine, kinds={'fill_options'})
    job = h.get('coordinator', f'/api/jobs/{job_id}')['job']
    assert job['status'] == 'succeeded'
    assert job['result']['candidates'] == result['candidates']


@pytest.mark.parametrize('budget', [1, 0], ids=['affected-person-fits', 'unresolved'])
def test_fill_options_spend_witness_budget_on_affected_people(h, monkeypatch, budget):
    from packages.domain import quotas

    candidate = h.seed['people'][0]
    cap = h.policy({'kind': 'block_quota', 'metric': 'duties', 'comparison': 'maximum', 'amount': 1,
                    'starts_on': '2026-10-04', 'ends_on': '2026-10-11'},
                   {'conditions': {'match': 'all', 'conditions': [
                       {'field': 'date', 'op': 'on_or_after', 'value': '2026-10-04'}]}})
    duty = h.shift(h.workspace(), people=[])
    w, shift_id = duty['workspace'], duty['shift_id']
    source = h.snapshot(w)
    assert len([r for r in evaluate(source)['quota_report']['rows'] if r['policy_id'] == cap['id']]) == len(h.seed['people'])
    monkeypatch.setattr(quotas, 'MAX_SUBJECT_CONTEXTS', budget)
    broad = evaluate(source)
    assert not broad['quota_report']['complete']
    assert any(f['code'] == 'QUOTA_SCOPE_LIMIT' for f in broad['findings'])

    result = options(h, w, shift_id)
    [row] = [r for r in result['candidates'] if r['person_id'] == candidate]
    source['shifts'][0]['participants'] = [
        {**result['slot'], 'person_id': candidate, 'id': 'trial', 'shift_id': shift_id}]
    cache = {}
    individual = evaluate({**source, 'quota_subjects': {candidate}, '_quota_cache': cache})
    assert individual['quota_report']['complete'] == bool(budget)
    if budget:
        assert not evaluate({**source, '_quota_cache': cache})['quota_report']['complete']
        [observation] = [r for r in individual['quota_report']['rows'] if r['policy_id'] == cap['id']]
        assert (observation['status'], observation['actual']) == ('met', 1)
        assert row['status'] == 'ok' and row['fills']
    else:
        assert row['status'] == 'blocked' and not row['fills']
        assert any(f['code'] == 'QUOTA_SCOPE_LIMIT' and f['severity'] == 'error' for f in row['findings'])


@pytest.mark.parametrize(('service', 'revised_for_other_person'), [
    pytest.param(0, False, id='worsens-both'),
    pytest.param(1, False, id='unchanged'),
    pytest.param(0, True, id='worsens-captured'),
    pytest.param(1, True, id='unchanged-captured'),
])
def test_replacement_compares_captured_and_revised_quota_bounds(h, service, revised_for_other_person):
    from apps.api import models as m
    from apps.api.db import transaction

    candidate, outgoing, other = h.seed['people']
    scope = {'service_id': h.seed['services'][0]}
    w = h.shift(h.workspace(), people=[candidate])['workspace']
    w = h.shift(w, '2026-10-06T08:00:00+03:00', '2026-10-06T12:00:00+03:00', people=[candidate])['workspace']
    duty = h.shift(w, '2026-10-10T08:00:00+03:00', '2026-10-10T12:00:00+03:00', people=[outgoing], service=service)
    cap = h.policy({'kind': 'block_quota', 'metric': 'duties', 'comparison': 'maximum', 'amount': 0,
                    'starts_on': '2026-10-04', 'ends_on': '2026-10-11'},
                   scope if revised_for_other_person else {**scope, 'person_id': candidate})
    w = h.refresh_draft_baseline(duty['workspace'])
    with transaction(h.app.state.engine, write=True) as db:
        policy = db.get(m.Policy, cap['id'])
        policy.definition = {**policy.definition, 'rule': {**policy.definition['rule'], 'amount': 1},
                             'scope': {**policy.definition['scope'],
                                       'person_id': other if revised_for_other_person else candidate}}
        policy.revision += 1
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    source = h.snapshot(w)
    shift = next(r for r in source['shifts'] if r['id'] == duty['shift_id'])
    seat = shift['participants'][0]

    def bounds(findings):
        return sorted((f['person_id'], f['severity'], f['detail']['amount'], f['detail']['actual'])
                      for f in findings if f['code'] == 'QUOTA_ABOVE_MAXIMUM' and f['rule_id'] == cap['id'])

    limits = (0,) if revised_for_other_person else (0, 1)
    before = {(candidate, 'error', limit, 2) for limit in limits}
    if revised_for_other_person and service == 0:
        before.add((outgoing, 'error', 0, 1))
    assert bounds(finding_observations(evaluate(source))) == sorted(before)
    result = options(h, w, shift['id'], replace_assignment_id=seat['id'])
    [row] = [r for r in result['candidates'] if r['person_id'] == candidate]
    seat['person_id'] = candidate
    after = {(candidate, 'error', limit, 2 + (service == 0)) for limit in limits}
    assert bounds(finding_observations(evaluate(source))) == sorted(after)
    assert bounds(row['findings']) == sorted(after - before)
    assert (row['status'], row['fills']) == (('blocked', False) if service == 0 else ('ok', True))

    if revised_for_other_person:
        from apps.worker.main import process_one
        from .test_fill_options_async import enqueue

        job_id = enqueue(h, w, shift['id'], replace_assignment_id=seat['id'])['job']['id']
        assert process_one(h.app.state.engine, kinds={'fill_options'})
        job = h.get('coordinator', f'/api/jobs/{job_id}')['job']
        assert job['status'] == 'succeeded'
        assert job['result']['candidates'] == result['candidates']



def test_shared_safety_exclusions_keep_finding_detail(h):
    person = h.seed['people'][0]
    rest = h.policy({'kind': 'min_rest', 'hours': 12})
    workspace = h.shift(h.workspace('Safety exclusion details'),
                        start='2026-10-04T08:00:00+02:00', end='2026-10-04T20:00:00+02:00',
                        people=[person])['workspace']
    workspace = h.shift(workspace, start='2026-10-04T22:00:00+02:00', end='2026-10-05T06:00:00+02:00', people=[])['workspace']
    source = h.snapshot(workspace)
    target = next(shift for shift in source['shifts'] if not shift['participants'])
    [row], _ = staffing.check_people(source, target, None, {person})
    finding = next(finding for finding in row['findings'] if finding['code'] == 'MIN_REST')
    assert finding['kind'] == 'REST' and finding['rule_id'] == rest['id']
    assert finding['detail']['required_hours'] == 12 and finding['detail']['actual_hours'] == 2
    assert finding['detail']['previous_shift_id'] == source['shifts'][0]['id']
    assert finding['detail']['next_shift_id'] == target['id']

    transition = h.policy({'kind': 'forbidden_transition', 'from_type_ids': [h.seed['type']],
                           'to_type_ids': [h.seed['type']]})
    workspace = h.shift(h.workspace('Transition exclusion details'),
                        start='2026-10-04T08:00:00+02:00', end='2026-10-04T20:00:00+02:00',
                        people=[person])['workspace']
    workspace = h.shift(workspace, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', people=[])['workspace']
    source = h.snapshot(workspace)
    target = next(shift for shift in source['shifts'] if not shift['participants'])
    [row], _ = staffing.check_people(source, target, None, {person})
    finding = next(finding for finding in row['findings'] if finding['code'] == 'FORBIDDEN_TRANSITION')
    assert finding['kind'] == 'REST' and finding['rule_id'] == transition['id']
    assert finding['detail'] == {'from_shift_id': source['shifts'][0]['id'], 'to_shift_id': target['id']}


def test_late_zero_duty_cap_appears_once_in_fill_options(h):
    person = h.seed['people'][0]
    session = h.shift(h.workspace(), people=[])
    cap = h.policy({'kind': 'max_duties', 'maximum': 0, 'window': 'week'}, {'person_id': person})
    row = next(row for row in options(h, session['workspace'], session['shift_id'])['candidates']
               if row['person_id'] == person)
    finding, = [finding for finding in row['findings'] if finding['rule_id'] == cap['id']]
    assert (row['status'], finding['code'], finding['severity']) == ('blocked', 'MAX_DUTIES', 'error')


def test_late_weekly_hours_cap_blocks_fill_and_save_and_checks_retained_duty(h):
    from tests.test_assignment_override_reason import payload

    retained, candidate = h.seed['people'][:2]
    draft = h.shift(h.workspace(), people=[retained])['workspace']
    draft = h.shift(draft, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00', people=[])['workspace']
    cap = h.policy({'kind': 'max_hours', 'hours': 1, 'window': 'week', 'include_overtime': True},
                   workspace_id=draft['id'])
    draft = h.lifecycle(draft, 'validate')['workspace']
    detail = h.detail(draft)
    target = next(shift for shift in detail['shifts'] if not shift['participants'])
    rows = options(h, draft, target['id'])['candidates']
    value = payload(h, draft, target, start=target['start'], end=target['end'], people=[candidate])
    reply = h.command('coordinator', 'shift.update', value, revision=draft['revision'], status=(200, 422))
    refused = (reply.get('error', {}).get('details') or {}).get('findings', [])
    checked = detail['workspace']['validation']['findings']
    cap_findings = lambda findings: {finding['person_id'] for finding in findings
                                    if finding['code'] == 'MAX_HOURS' and finding['rule_id'] == cap['id']
                                    and finding['severity'] == 'error'}
    assert ([row['status'] for row in rows if row['status'] != 'blocked'],
            cap_findings(refused), cap_findings(checked)) == ([], {candidate}, {retained})
    assert rows and {row['person_id'] for row in rows} >= {candidate}
    assert any(finding['code'] == 'MAX_HOURS' and finding['rule_id'] == cap['id']
               for row in rows if row['person_id'] == candidate for finding in row['findings'])
    assert not next(shift for shift in h.detail(draft)['shifts'] if shift['id'] == target['id'])['participants']


def test_fill_options_need_a_draft_coordinator_and_an_open_session(h):
    w = h.workspace('Fill options access', '2026-10-04', '2026-10-11')
    w = h.shift(w)['workspace']
    sid = h.detail(w)['shifts'][0]['id']
    response = h.client('staff').post(PATH, json={'workspace_id': w['id'], 'shift_id': sid, 'expected_revision': w['revision']})
    assert response.status_code == 403
    options(h, w, '00000000-0000-4000-8000-000000000000', status=404)
    options(h, {**w, 'revision': w['revision'] + 5}, sid, status=409)


def test_fill_options_uses_authoritative_eligibility_and_fails_fast(h, monkeypatch):
    """A clinic/date ineligible person is never presented as a clean fill candidate."""
    w = h.workspace('Fill eligibility proof', '2026-10-04', '2026-10-11')
    w = h.shift(w, people=[])['workspace']
    source = h.snapshot(w)
    shift = source['shifts'][0]
    candidate = h.seed['people'][1]
    service_id = shift['service_ids'][0]
    source['eligibilities'] = [row for row in source['eligibilities']
                               if not (row['person_id'] == candidate and row['service_id'] == service_id)]
    monkeypatch.setattr(staffing, 'evaluate', lambda *args, **kwargs: pytest.fail('ineligible candidates must not enter trial evaluation'))

    [row], _ = staffing.check_people(source, shift, None, {candidate})

    assert row['status'] == 'blocked' and not row['fills']
    assert any(f['kind'] == 'NOT ELIGIBLE' for f in row['findings'])


def test_fill_options_precomputes_mandatory_exclusions_before_trials(h, monkeypatch):
    """An all-ineligible candidate set completes without entering validator trials."""
    w = h.shift(h.workspace('Fill exclusion guard'), people=[])['workspace']
    source = h.snapshot(w)
    shift = source['shifts'][0]
    candidates = set(h.seed['people'])
    source['eligibilities'] = []
    monkeypatch.setattr(staffing, 'evaluate', lambda *args, **kwargs: pytest.fail('mandatory exclusions must skip trials'))

    rows, _ = staffing.check_people(source, shift, None, candidates)

    assert {row['person_id'] for row in rows} == candidates
    assert all(row['status'] == 'blocked' and not row['fills'] for row in rows)


def test_fill_options_diffs_session_global_lead_gap(h):
    """A candidate that leaves the session without a qualified lead is never ranked clean."""
    from .test_team_lead import lead_type

    old, other, candidate = h.seed['people']
    typ = lead_type(h, lead={'minimum': 2, 'maximum': 2, 'capability_ids': [], 'category_ids': [],
                             'conditions': {'match': 'all', 'conditions': [
                                 {'field': 'person_ids', 'op': 'any', 'values': [old, other]}]}})
    attendance = {'start': '2026-10-04T08:00:00+02:00', 'end': '2026-10-04T12:00:00+02:00'}
    w = h.shift(h.workspace('Fill lead proof'), typ=typ,
                people=[{'person_id': old, 'team_lead': True, **attendance},
                        {'person_id': other, 'team_lead': True, **attendance}])['workspace']
    source = h.snapshot(w)
    shift = source['shifts'][0]
    replaced = next(row for row in shift['participants'] if row['person_id'] == old)

    [row], _ = staffing.check_people(source, shift, replaced, {candidate})

    assert row['status'] == 'blocked' and not row['fills']
    assert any(f['code'] == 'LEAD_GAP' for f in row['findings'])


def test_fill_options_demotes_replacement_that_introduces_a_session_lead_gap(h):
    original, candidate = h.seed['people'][:2]
    typ = historical_type(h, {'name': 'QA-079 lead safety', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 1}],
                       'lead': {'minimum': 1, 'maximum': 1, 'capability_ids': [], 'category_ids': []}}})['id']
    w = h.shift(h.workspace('QA-079 lead'), typ=typ,
                start='2026-10-04T08:00:00+02:00', end='2026-10-04T12:00:00+02:00',
                people=[{'person_id': original, 'start': '2026-10-04T08:00:00+02:00',
                         'end': '2026-10-04T12:00:00+02:00', 'team_lead': True}])['workspace']
    shift = h.detail(w)['shifts'][0]
    result = options(h, w, shift['id'], replace_assignment_id=shift['participants'][0]['id'])
    row = next(row for row in result['candidates'] if row['person_id'] == candidate)
    assert row['status'] == 'blocked'
    assert any(f['code'] == 'LEAD_GAP' and f.get('person_id') is None for f in row['findings'])


def test_fill_options_keeps_dated_clinic_not_eligible_explicit(h):
    candidate = h.seed['people'][0]
    service = h.seed['services'][0]
    w = h.shift(h.workspace('QA-079 dated clinic'), service=0, people=[])['workspace']
    data = h.snapshot(w)
    shift = data['shifts'][0]
    records = [row for row in data['eligibilities'] if row['person_id'] == candidate and row['service_id'] == service]
    assert records
    for row in records:
        row['ends_on'] = '2026-10-04'
    [result], _ = staffing.check_people(data, shift, None, {candidate})
    assert result['status'] == 'blocked'
    assert any(f['code'] == 'ELIGIBILITY_MISSING' and f['kind'] == 'NOT ELIGIBLE' for f in result['findings'])


def companion_case(h, *, minimum=1, pooled=False):
    trigger, companion, _ = h.seed['people']
    scope = {**({'person_id': companion} if minimum == 1 else {}),
             **({'service_id': h.seed['services'][0]} if pooled else {})}
    policy = h.cover_target(minimum, scope, settings={'when_person_ids': [trigger],
                             'aggregation': 'service_group' if pooled else 'assignment'})
    typ = h.configure('assignment_types', {'name': 'Companion cover session', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': minimum + 1}]}})['record']['id']
    w = h.shift(h.workspace(), people=[trigger], typ=typ)['workspace']
    shift = h.detail(w)['shifts'][0]
    finding = next(f for f in w['validation']['findings'] if f['rule_id'] == policy['id'])
    return w, shift, finding


def test_targeted_companion_options_match_full_validator_without_more_candidate_work(h, monkeypatch):
    from sqlalchemy import event
    w, shift, finding = companion_case(h)
    # This distant duty belongs to someone already on the target: candidate trials should omit it.
    w = h.shift(w, start='2026-10-06T08:00:00+02:00', end='2026-10-06T12:00:00+02:00')['workspace']
    original = h.detail(w)
    source = h.snapshot(w)
    real, calls, queries = staffing.evaluate, [], []

    def measured(data, **kwargs):
        calls.append(len(data['shifts']))
        return real(data, **kwargs)

    def sql(*args):
        queries.append(1)

    monkeypatch.setattr(staffing, 'evaluate', measured)
    event.listen(h.app.state.engine, 'before_cursor_execute', sql)
    try:
        ordinary = options(h, w, shift['id'])
        ordinary_work, ordinary_sql = calls[:], len(queries)
        calls.clear()
        queries.clear()
        targeted = options(h, w, shift['id'], finding_key=issue_key(finding))
        assert len(queries) == ordinary_sql, 'Targeting must not add per-candidate SQL'
    finally:
        event.remove(h.app.state.engine, 'before_cursor_execute', sql)
    assert calls == ordinary_work, 'A current rota check supplies the finding; only bounded candidate trials run'
    assert set(ordinary_work) == {1, len(source['shifts'])}, \
        'Distant work stays outside reduced candidate trials; the whole quota baseline remains complete'
    assert all('resolves' not in r for r in ordinary['candidates'])
    assert [{k: v for k, v in r.items() if k != 'resolves'} for r in targeted['candidates']] == ordinary['candidates']
    rows = {r['person_id']: r for r in targeted['candidates']}
    assert rows[h.seed['people'][1]]['resolves'] is True
    assert rows[h.seed['people'][2]]['resolves'] is False
    assert all(r['fills'] for r in rows.values()), 'Headcount is already filled; companion cover is a different constraint'
    for row in rows.values():
        trial = copy.deepcopy(source)
        target = next(t for t in trial['shifts'] if t['id'] == shift['id'])
        target['participants'].append({**targeted['slot'], 'person_id': row['person_id'], 'id': 'trial',
                                       'shift_id': shift['id'], 'fixed': False, 'team_lead': False,
                                       'supervisor_person_id': None})
        remains = any(f['rule_id'] == finding['rule_id'] and f['shift_id'] == shift['id'] for f in evaluate(trial)['findings'])
        assert row['resolves'] is (not remains)
    assert h.detail(w) == original, 'Read-only decision support leaves the draft and evidence unchanged'


def test_fill_options_reuses_trial_cache_across_candidates(h, monkeypatch):
    w = h.workspace('Fill option cache', '2026-10-04', '2026-10-11')
    w = h.shift(w, people=[])['workspace']
    shift = h.detail(w)['shifts'][0]
    caches = []
    original = staffing.evaluate

    def measured(data, **kwargs):
        if kwargs.get('trial_cache') is not None:
            caches.append(id(kwargs['trial_cache']))
        return original(data, **kwargs)

    monkeypatch.setattr(staffing, 'evaluate', measured)
    result = options(h, w, shift['id'])
    assert len(result['candidates']) > 1
    assert len(set(caches)) == 1


def test_target_cannot_belong_to_another_session_or_stale_check(h):
    w, shift, finding = companion_case(h)
    w = h.shift(w, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00')['workspace']
    other = next(t for t in h.detail(w)['shifts'] if t['id'] != shift['id'])
    assert options(h, w, other['id'], status=409, finding_key=issue_key(finding))['error']['code'] == 'ISSUE_GONE'
    # A same-session issue from another draft is also foreign.
    other_w = h.shift(h.workspace(), people=h.seed['people'][:1])['workspace']
    other_finding = next(f for f in other_w['validation']['findings'] if f['rule_id'] == finding['rule_id'])
    assert options(h, w, shift['id'], status=409, finding_key=issue_key(other_finding))['error']['code'] == 'ISSUE_GONE'
    # Current rule/fact edits can stale the check even without changing this workspace's revision.
    policy = next(p for p in h.get('approver', '/api/policies?status=active')['policies'] if p['id'] == finding['rule_id'])
    h.command('approver', 'policy.retire', {'reason': 'Synthetic stale finding test'}, policy['id'], policy['revision'])
    assert options(h, w, shift['id'], status=409, finding_key=issue_key(finding))['error']['code'] == 'ISSUE_GONE'


def test_remaining_cover_on_a_later_subinterval_is_not_a_resolution(h):
    w, target, _ = companion_case(h, minimum=2)
    data = h.snapshot(w)
    shift = next(t for t in data['shifts'] if t['id'] == target['id'])
    _, candidate, existing = h.seed['people']
    shift['participants'].append({**shift['participants'][0], 'id': 'existing', 'person_id': existing})
    data['availability'].append({'id': 'synthetic-late-absence', 'person_id': existing, 'kind': 'recorded_leave',
                                'start': '2026-10-04T10:00:00+02:00', 'end': shift['end']})
    before = evaluate(data)
    finding = next(f for f in before['findings'] if f['code'] == 'SCOPED_COVERAGE_GAP')
    [row], slot = staffing.check_people(data, shift, None, {candidate}, finding=finding)
    trial = copy.deepcopy(data)
    trial['shifts'][0]['participants'].append({**slot, 'id': 'candidate', 'shift_id': shift['id'], 'person_id': candidate})
    after = evaluate(trial)
    assert issue_key(finding) not in {issue_key(f) for f in after['findings']}
    assert any(f['code'] == finding['code'] and f['rule_id'] == finding['rule_id'] for f in after['findings'])
    # The later absence belongs to an existing person, not this candidate. The candidate
    # can be clean while the targeted coverage deficit remains unresolved.
    assert row['status'] == 'ok' and row['resolves'] is False


def test_every_grouped_cover_line_must_be_resolved(h):
    from .test_rule_catalogue_guard import catalogue, line
    from .test_rule_catalogue_api import person
    w, target, old = companion_case(h)
    data = h.snapshot(w)
    trigger, candidate, other = h.seed['people']
    rule = catalogue('people_per_session', *[
        line(who=person(pid), numbers={'min': {'value': 1}},
             settings={'minimum_cover': {'when_person_ids': [trigger]}}) for pid in (candidate, other)])
    rule['department_id'] = data['workspace']['department_id']
    data['policies'] = [p for p in data['policies'] if p['id'] != old['rule_id']] + [rule]
    finding = next(f for f in evaluate(data)['findings'] if f['rule_id'] == rule['id'])
    assert len(list(finding_observations({'findings': [finding]}))) == 2
    shift = next(t for t in data['shifts'] if t['id'] == target['id'])
    [row], _ = staffing.check_people(data, shift, None, {candidate}, finding=finding)
    assert row['status'] in {'ok', 'warn'} and row['resolves'] is False


@pytest.mark.parametrize('phase', ['selected', 'trial'])
def test_empty_measure_does_not_certify_targeted_cover_resolution(h, monkeypatch, phase):
    w, target, selected = companion_case(h)
    data = h.snapshot(w)
    shift = next(t for t in data['shifts'] if t['id'] == target['id'])
    candidate = h.seed['people'][1]
    incomplete = {**selected, 'severity': 'error', 'detail': {**selected['detail'], 'available': None}}

    if phase == 'trial':
        def checked(trial, **kwargs):
            result = evaluate(trial, **kwargs)
            if not trial.get('skip_coverage') and any(
                    p['person_id'] == candidate for duty in trial['shifts'] for p in duty['participants']):
                result = {**result, 'findings': [*result['findings'], incomplete]}
            return result

        monkeypatch.setattr(staffing, 'evaluate', checked)
    [row], _ = staffing.check_people(data, shift, None, {candidate},
                                     finding=incomplete if phase == 'selected' else selected)

    assert row['resolves'] is None
    assert row['status'] == ('blocked' if phase == 'trial' else 'ok')


def test_warning_cover_line_in_a_mixed_policy_uses_its_matched_severity(h):
    from .test_rule_catalogue_guard import catalogue, line
    from .test_rule_catalogue_api import person
    w, target, old = companion_case(h)
    data = h.snapshot(w)
    trigger, candidate, other = h.seed['people']
    rule = catalogue('people_per_session',
        # Safety kinds are always mandatory. Score a target alongside the hard maximum.
        line(who=person(candidate), numbers={'target': {'value': 1, 'level': 'medium'}},
             settings={'minimum_cover': {'when_person_ids': [trigger]}}),
        line(numbers={'max': {'value': 10, 'level': 'mandatory'}}))
    rule['department_id'] = data['workspace']['department_id']
    data['policies'] = [p for p in data['policies'] if p['id'] != old['rule_id']] + [rule]
    finding = next(f for f in evaluate(data)['findings'] if f['rule_id'] == rule['id'])
    assert finding['code'] == 'SCOPED_COVERAGE_GAP' and finding['severity'] == 'warning'
    assert finding['detail']['line'] == 0 and finding['detail']['slot'] == 'target'
    shift = next(t for t in data['shifts'] if t['id'] == target['id'])
    rows, _ = staffing.check_people(data, shift, None, {candidate, other}, finding=finding)
    assert {r['person_id']: r['resolves'] for r in rows} == {candidate: True, other: False}


@pytest.mark.parametrize('unknown', ['pooled', 'ordered_population', 'other_kind', 'ineligible', 'blocked', 'replacement'])
def test_unevaluated_target_resolution_is_unknown(h, unknown):
    w, target, finding = companion_case(h, pooled=unknown == 'pooled')
    data = h.snapshot(w)
    shift = next(t for t in data['shifts'] if t['id'] == target['id'])
    candidate = h.seed['people'][1]
    if unknown == 'other_kind':
        finding = {**finding, 'code': 'QUOTA_BELOW_MINIMUM'}
    elif unknown == 'ordered_population':
        policy = next(p for p in data['policies'] if p['id'] == finding['rule_id'])
        target_line = policy['definition']['rule']['lines'][finding['detail']['line']]
        target_line['settings']['minimum_cover']['selection_order'] = [
            {'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [candidate]}]}]
    elif unknown == 'ineligible':
        data['people'][candidate]['active'] = False
    elif unknown == 'blocked':
        data['availability'].append({'id': 'synthetic-blocked-absence', 'person_id': candidate,
                                     'kind': 'recorded_leave', 'start': shift['start'], 'end': shift['end']})
    replaced = shift['participants'][0] if unknown == 'replacement' else None
    [row], _ = staffing.check_people(data, shift, replaced, {candidate}, finding=finding)
    assert row['resolves'] is None


@pytest.mark.parametrize('key', ['xx', 'x' * 401, 123])
def test_target_finding_key_uses_existing_issue_key_bounds(key):
    with pytest.raises(ValidationError):
        s.FillOptionsInput(workspace_id='00000000-0000-4000-8000-000000000000',
                           shift_id='00000000-0000-4000-8000-000000000001', expected_revision=1, finding_key=key)


@pytest.mark.parametrize('kind', ['approved_leave', 'recorded_leave', 'rotation'])
def test_fill_options_offer_reasoned_manual_absence_override_without_waiving_findings(h, kind):
    from .test_assignment_override_reason import absence, payload, REASON
    w = h.shift(h.workspace(), people=[])['workspace']
    shift = h.detail(w)['shifts'][0]
    code = absence(h, kind)
    before = h.detail(w)
    candidate = next(row for row in options(h, w, shift['id'])['candidates']
                     if row['person_id'] == h.seed['people'][0])
    assert candidate['status'] == 'blocked' and candidate['override_allowed']
    assert any(f['code'] == code and f['severity'] == 'error' for f in candidate['findings'])
    assert h.detail(w) == before
    value = payload(h, w, shift)
    refused = h.command('coordinator', 'shift.update', value, revision=w['revision'], status=422)
    assert refused['error']['code'] == 'PERSON_UNAVAILABLE'
    saved = h.command('coordinator', 'shift.update', {**value, 'override_reason': REASON}, revision=w['revision'])
    participant, = h.detail(saved['workspace'])['shifts'][0]['participants']
    assert participant['source'] == 'manual' and participant['override_reason'] == REASON
    assert any(f['code'] == code and f['severity'] == 'error' for f in saved['validation']['findings'])
    assert h.lifecycle(saved['workspace'], 'submit', status=422)['error']['code'] == 'VALIDATION_FAILED'


def test_fill_options_short_reason_summarises_the_hard_refusal(h):
    from .test_assignment_override_reason import absence

    person = h.seed['people'][0]
    rest = h.policy({'kind': 'min_rest', 'hours': 12})
    w = h.shift(h.workspace(), '2026-10-04T04:00:00+03:00', '2026-10-04T07:00:00+03:00', people=[person])['workspace']
    target = h.shift(w, people=[])
    leave_code = absence(h, 'approved_leave')

    candidate = next(row for row in options(h, target['workspace'], target['shift_id'])['candidates']
                     if row['person_id'] == person)
    hard_refusal, leave = candidate['findings']
    assert candidate['status'] == 'blocked' and not candidate['override_allowed']
    assert (hard_refusal['code'], hard_refusal['severity'], hard_refusal['rule_id']) == ('MIN_REST', 'error', rest['id'])
    assert (leave['code'], leave['severity']) == (leave_code, 'error')
    assert candidate['reason_short'] == hard_refusal['message']


@pytest.mark.parametrize('blocker', ['overlap', 'ineligible'])
def test_fill_options_keep_overlap_and_ineligible_overrides_refused(h, blocker):
    from apps.api import models as m
    from apps.api.db import transaction
    w = h.shift(h.workspace(), people=[])['workspace']
    shift = h.detail(w)['shifts'][0]
    person = h.seed['people'][0]
    if blocker == 'overlap':
        w = h.shift(w, people=[person], service=1)['workspace']
    else:
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.Person, person).active = False
            db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    candidate = next(row for row in options(h, w, shift['id'])['candidates'] if row['person_id'] == person)
    assert candidate['status'] == 'blocked' and not candidate['override_allowed']
    assert any(f['code'] == 'TIME_OVERLAP' if blocker == 'overlap' else f['kind'] == 'NOT ELIGIBLE'
               for f in candidate['findings'])
