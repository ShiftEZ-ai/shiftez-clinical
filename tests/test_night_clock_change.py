"""#4621: a duty keeps its times on the wall when the clocks change. Hours, rest and limits per week count what is real."""
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from packages.domain import time as clocks
from packages.domain.time import duration_hours, duration_refusal, local_stamp, within_duty_duration_limit

DAY = timedelta(days=1)
# Zone, the evening before the change, real hours of 20:00 to 08:00.
NIGHTS = [('Europe/London', date(2027, 3, 27), 11), ('Europe/London', date(2027, 10, 30), 13), ('Europe/London', date(2027, 6, 5), 12),
          ('America/New_York', date(2027, 3, 13), 11), ('America/New_York', date(2027, 11, 6), 13),
          ('Asia/Dubai', date(2027, 3, 27), 12), ('Asia/Dubai', date(2027, 10, 30), 12)]


@pytest.mark.parametrize('zone,day,real', NIGHTS)
def test_a_night_within_its_limit_by_the_wall_fits_on_every_date(zone, day, real):
    start, end = local_stamp(day, '20:00', zone), local_stamp(day + DAY, '08:00', zone)
    assert duration_hours(start, end) == real
    assert within_duty_duration_limit(start, end, 720, zone)
    # Longer by the wall and in real time: refused. In spring a real 12 hours still fits, as before.
    assert within_duty_duration_limit(start, local_stamp(day + DAY, '09:00', zone), 720, zone) is (real == 11)
    assert not within_duty_duration_limit(start, local_stamp(day + DAY, '09:01', zone), 720, zone)


@pytest.mark.parametrize('order', [(0, 1), (1, 0)])
def test_the_two_moments_of_a_time_that_comes_twice_keep_their_own_answer(order):
    """Python calls them equal in one zone, so a remembered answer for one must never be given for the other."""
    zone, clocks_back = ZoneInfo('Europe/London'), datetime(2027, 10, 31, 1, 30)
    first, second = (clocks_back.replace(tzinfo=zone, fold=fold) for fold in (0, 1))
    assert first == second
    clocks._repeated_time.cache_clear()
    end = datetime(2027, 10, 31, 8, tzinfo=zone)
    said = {fold: clocks.repeated_time((first, second)[fold], end, 'Europe/London') for fold in order}
    assert said == {0: timedelta(hours=1), 1: timedelta(0)}


def test_the_refusal_names_the_limit_the_type_and_the_clock_change():
    zone, day = 'Europe/London', date(2027, 10, 30)
    said = duration_refusal('Night', local_stamp(day, '20:00', zone), local_stamp(day + DAY, '09:00', zone), 720, zone)
    assert said == ('This session lasts 14 hours, because the clocks go back during it. '
                    'The duty type Night allows 12 (Configuration › Duty types).')
    plain = duration_refusal('Night', local_stamp(date(2027, 6, 5), '20:00', zone), local_stamp(date(2027, 6, 6), '09:30', zone), 720, zone)
    assert plain.startswith('This session lasts 13.5 hours. The duty type Night allows 12 ')


@pytest.fixture
def new_york(h):
    from apps.api import models as m
    from apps.api.db import transaction
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).timezone = 'America/New_York'
    return h


@pytest.fixture
def london(h):
    from apps.api import models as m
    from apps.api.db import transaction
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).timezone = 'Europe/London'
    return h


def nights(h, **definition):
    typ = h.configure('assignment_types', {'name': 'Night', 'starts_on': '2020-01-01',
        'definition': {'default_timing': {'start_time': '20:00', 'end_time': '08:00'},
                       'requirements': [{'minimum': 0}], **definition}})['record']
    from .test_series_reconciliation import template
    return typ, template(h, name='Every night', starts_on='2027-01-01', ends_on='2028-01-01', assignment_type_id=typ['id'],
        definition={'timezone': 'Europe/London', 'anchor': '2027-01-01', 'service_ids': [h.seed['services'][0]],
                    'days': [{'weekday': d, 'start_time': '20:00', 'end_time': '08:00'} for d in range(7)]})


@pytest.mark.parametrize('first,last,change,hours', [('2027-10-25', '2027-11-08', '2027-10-30', 13), ('2027-03-22', '2027-04-05', '2027-03-27', 11)])
def test_a_nightly_session_over_a_year_is_saved_added_and_checked(london, first, last, change, hours):
    h = london
    _, series = nights(h)
    # Until #4620 the last night stays outside: the recurring session is added up to the day before it.
    w = h.workspace(start=first, end=last)
    from .test_series_overlap_api import value_of
    value = {**value_of(series), 'ends_on': str(date.fromisoformat(last) - DAY)}
    series = h.configure('recurring_series', value, series['id'], series['revision'])['record']
    h.command('coordinator', 'series.expand', {'workspace_id': w['id'], 'series_id': series['id']}, revision=w['revision'])
    detail = h.detail(w)
    night = next(r for r in detail['shifts'] if r['occurrence_on'] == change)
    assert duration_hours(night['start'], night['end']) == hours
    assert 'DURATION_LIMIT' not in {f['code'] for f in detail['workspace']['validation']['findings']}


@pytest.mark.parametrize('limit,refused', [(48, True), (49, False)])
def test_a_night_that_fits_by_the_wall_still_counts_thirteen_hours_for_a_weekly_limit(london, limit, refused):
    """Three ordinary nights of 12 hours and the night of the change, 13: 49 hours. Safety counts what is worked."""
    h = london
    own = h.seed['people'][0]
    typ, _ = nights(h)
    h.policy({'kind': 'max_hours', 'hours': limit, 'window': 'rolling', 'window_days': 7})
    w = h.workspace(start='2027-10-25', end='2027-11-08')
    for start, end in (('2027-10-26T20:00:00+01:00', '2027-10-27T08:00:00+01:00'), ('2027-10-27T20:00:00+01:00', '2027-10-28T08:00:00+01:00'),
                       ('2027-10-28T20:00:00+01:00', '2027-10-29T08:00:00+01:00'), ('2027-10-30T20:00:00+01:00', '2027-10-31T08:00:00+00:00')):
        w = h.shift(w, start, end, people=[own], typ=typ['id'], seed_restricted=True)['workspace']
    codes = {f['code'] for f in h.detail(w)['workspace']['validation']['findings'] if f.get('person_id') == own and f['severity'] == 'error'}
    assert ('MAX_HOURS' in codes) is refused and 'DURATION_LIMIT' not in codes
    if refused:
        assert h.lifecycle(w, 'submit', status=422)['error']['code'] == 'VALIDATION_FAILED'


def test_a_date_that_breaks_the_limit_says_which_and_why(new_york):
    """20:00 to 09:00 is 13 hours on the wall and 14 in autumn: over 12 on every date. The preview names the date of the change."""
    from .test_series_overlap_api import preview
    h = new_york
    typ = h.configure('assignment_types', {'name': 'Night', 'starts_on': '2020-01-01', 'definition': {'maximum_duration_minutes': 720}})['record']
    value = {'name': 'Every night', 'starts_on': '2027-11-01', 'ends_on': '2027-11-15', 'assignment_type_id': typ['id'],
             'location_id': h.seed['locations'][0], 'definition': {'timezone': 'America/New_York', 'anchor': '2027-11-01',
             'service_ids': [h.seed['services'][0]], 'days': [{'weekday': 5, 'start_time': '20:00', 'end_time': '09:00'}]}}
    shown = preview(h, value)
    assert shown['invalid_duration_dates'] == ['2027-11-06']
    assert shown['invalid_duration_reasons'] == {'2027-11-06': 'This session lasts 14 hours, because the clocks go back during it. '
                                                               'The duty type Night allows 12 (Configuration › Duty types).'}


def test_a_recurring_session_that_is_too_long_is_left_out_with_its_limit(h):
    from apps.api import models as m
    from apps.api.db import transaction
    from .test_series_reconciliation import template
    typ = h.configure('assignment_types', {'name': 'Short duty', 'starts_on': '2020-01-01', 'definition': {'maximum_duration_minutes': 240}})['record']
    long, good = template(h, days=(0,), assignment_type_id=typ['id']), template(h, days=(2,))
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.AssignmentType, typ['id'])
        row.definition = {**row.definition, 'maximum_duration_minutes': 180}
    w = h.workspace()
    saved = h.command('coordinator', 'series.expand', {'workspace_id': w['id'], 'series_ids': [long['id'], good['id']]}, revision=w['revision'])
    from packages.domain.time import day_words
    first = day_words(min(day for n in range(7) for day in [date.fromisoformat(w['starts_on']) + n * DAY] if day.weekday() == 0)) + ': '
    assert saved['created_count'] == 1 and [(row['name'], row['message']) for row in saved['left_out']] == [
        (long['name'], first + 'This session lasts 4 hours. The duty type Short duty allows 3 (Configuration › Duty types).')]


TOO_LONG = ('This session lasts 14 hours, because the clocks go back during it. '
            'The duty type Night allows 12 (Configuration › Duty types).')


def night_shift(h, w, typ, first, person, **more):
    """20:00 to 08:00 in London, starting on `first`."""
    day = date.fromisoformat(first)
    start, end = local_stamp(day, '20:00', 'Europe/London'), local_stamp(day + DAY, '08:00', 'Europe/London')
    return h.shift(w, start.isoformat(), end.isoformat(), people=[person], typ=typ['id'], seed_restricted=True, **more)['workspace']


def findings(h, w, person=None):
    return [f for f in h.detail(w)['workspace']['validation']['findings'] if person is None or f.get('person_id') == person]


def test_saving_a_recurring_session_is_refused_in_the_words_of_its_preview(london):
    """The reviewer's example: 20:00 to 09:00 over 30 October 2027, at most 12 hours."""
    from .test_series_overlap_api import preview
    h = london
    typ = h.configure('assignment_types', {'name': 'Night', 'starts_on': '2020-01-01', 'definition': {'maximum_duration_minutes': 720}})['record']
    value = {'name': 'Long nights', 'starts_on': '2027-10-25', 'ends_on': '2027-11-05', 'assignment_type_id': typ['id'],
             'location_id': h.seed['locations'][0], 'definition': {'timezone': 'Europe/London', 'anchor': '2027-10-25',
             'service_ids': [h.seed['services'][0]], 'days': [{'weekday': 5, 'start_time': '20:00', 'end_time': '09:00'}]}}
    shown = preview(h, value)
    refused = h.configure('recurring_series', value, status=422)['error']
    assert refused['code'] == 'SERIES_DURATION_INVALID'
    assert refused['message'] == f'Sat 30 Oct 2027: {TOO_LONG} Change the weekly hours or exclude this date.'
    assert refused['details']['invalid_duration_dates'] == ['2027-10-30']
    assert refused['details']['invalid_duration_reasons'] == shown['invalid_duration_reasons'] == {'2027-10-30': TOO_LONG}


def test_several_refused_dates_name_the_first_and_count_the_others():
    from apps.api.errors import Problem
    from apps.api.services.time_resolution import require_series_times
    for dates, said in ((['2027-10-30', '2028-10-28'], ' 1 more date does not fit.'), (['2027-10-30', '2028-10-28', '2029-10-27'], ' 2 more dates do not fit.')):
        with pytest.raises(Problem) as refused:
            require_series_times([], dates, dict.fromkeys(dates, TOO_LONG))
        assert refused.value.message == f'Sat 30 Oct 2027: {TOO_LONG}{said} Change the weekly hours or exclude these dates.'
    require_series_times([], [], {})


def test_the_rota_check_and_the_client_say_the_same_sentence(london, client_modules):
    import json
    import subprocess
    from packages.domain.validation import evaluate
    h = london
    typ = h.configure('assignment_types', {'name': 'Night', 'starts_on': '2020-01-01', 'definition': {'maximum_duration_minutes': 900}})['record']
    w = h.shift(h.workspace(start='2027-10-25', end='2027-11-08'), '2027-10-30T20:00:00+01:00', '2027-10-31T09:00:00+00:00',
                people=[h.seed['people'][0]], typ=typ['id'], seed_restricted=True)['workspace']
    data = h.snapshot(w)
    for holder in (data['types'][typ['id']], data['shifts'][0]['type_snapshot']):
        holder['definition']['maximum_duration_minutes'] = 720
    found, = [f for f in evaluate(data)['findings'] if f['code'] == 'DURATION_LIMIT']
    assert found['message'] == TOO_LONG and found['severity'] == 'error'
    shown = subprocess.run(['node', '--input-type=module', '-e', """
        globalThis.document={cookie:''};
        const {plainFindings,findingMessage}=await import(process.argv[1]),f=JSON.parse(process.argv[2]);
        console.log(JSON.stringify([findingMessage(f),plainFindings(f).message]));""",
        (client_modules / 'findings.js').as_uri(), json.dumps(found)], capture_output=True, text=True, check=True, timeout=15)
    assert json.loads(shown.stdout) == [TOO_LONG, TOO_LONG]


@pytest.mark.parametrize('starts,ends,rest,refused', [
    ('2027-10-31T07:00:00+00:00', '2027-10-31T11:00:00+00:00', 12, False),  # 11 hours on the wall, 12 real ones
    ('2027-10-31T06:59:00+00:00', '2027-10-31T11:00:00+00:00', 12, True)])
def test_rest_over_the_change_counts_real_hours(london, starts, ends, rest, refused):
    """A day until 20:00 on Saturday, then Sunday morning: the hour that comes twice is an hour of rest."""
    h = london
    own = h.seed['people'][0]
    h.policy({'kind': 'min_rest', 'hours': rest})
    w = h.workspace(start='2027-10-25', end='2027-11-08')
    w = h.shift(w, '2027-10-30T16:00:00+01:00', '2027-10-30T20:00:00+01:00', people=[own])['workspace']
    w = h.shift(w, starts, ends, people=[own], seed_restricted=True)['workspace']
    assert ('MIN_REST' in {f['code'] for f in findings(h, w, own)}) is refused


@pytest.mark.parametrize('rest,refused', [(11, False), (12, True)])
def test_rest_after_the_night_begins_at_its_real_end(london, rest, refused):
    h = london
    own = h.seed['people'][0]
    typ, _ = nights(h)
    h.policy({'kind': 'min_rest', 'hours': rest})
    w = night_shift(h, h.workspace(start='2027-10-25', end='2027-11-08'), typ, '2027-10-30', own)
    w = h.shift(w, '2027-10-31T19:00:00+00:00', '2027-10-31T22:00:00+00:00', people=[own], seed_restricted=True)['workspace']
    assert ('MIN_REST' in {f['code'] for f in findings(h, w, own)}) is refused


@pytest.mark.parametrize('rule,code,refused', [
    ({'kind': 'max_consecutive_duty_days', 'maximum': 3}, 'CONSECUTIVE_DUTY_DAYS', False),
    ({'kind': 'max_consecutive_duty_days', 'maximum': 2}, 'CONSECUTIVE_DUTY_DAYS', True),
    ({'kind': 'rest_after_duty_run', 'run_days': 3, 'hours': 11}, 'REST_AFTER_DUTY_RUN', False),
    ({'kind': 'rest_after_duty_run', 'run_days': 3, 'hours': 12}, 'REST_AFTER_DUTY_RUN', True)])
def test_a_run_of_nights_counts_the_night_of_the_change_like_the_others(london, rule, code, refused):
    """Three nights, the last one over the change, then a clinic 11 real hours after it."""
    h = london
    own = h.seed['people'][0]
    typ, _ = nights(h)
    h.policy({**rule, 'assignment_type_ids': [typ['id']]})
    w = h.workspace(start='2027-10-25', end='2027-11-08')
    for first in ('2027-10-28', '2027-10-29', '2027-10-30'):
        w = night_shift(h, w, typ, first, own)
    w = h.shift(w, '2027-10-31T19:00:00+00:00', '2027-10-31T22:00:00+00:00', people=[own], seed_restricted=True)['workspace']
    assert (code in {f['code'] for f in findings(h, w, own)}) is refused


@pytest.mark.parametrize('engine', ['cp_sat', 'generation'])
@pytest.mark.parametrize('limit,filled', [(48, 0), (49, 1)])
def test_auto_schedule_counts_thirteen_hours_for_the_night(london, engine, limit, filled):
    """The only person has three nights of 12 hours: the night of the change makes 49 hours, not 48."""
    from importlib import import_module
    h = london
    own = h.seed['people'][0]
    typ, _ = nights(h, requirements=[{'minimum': 0, 'target': 1}])
    h.policy({'kind': 'max_hours', 'hours': limit, 'window': 'rolling', 'window_days': 7})
    w = h.workspace(start='2027-10-25', end='2027-11-08')
    for first in ('2027-10-26', '2027-10-27', '2027-10-28'):
        w = night_shift(h, w, typ, first, own)
    w = h.shift(w, '2027-10-30T20:00:00+01:00', '2027-10-31T08:00:00+00:00', people=[], typ=typ['id'])['workspace']
    data = h.snapshot(w)
    data['people'] = {own: data['people'][own]}
    result = import_module('packages.domain.' + engine).generate(data, 5)
    assert result['validation']['valid'] and len(result['additions']) == filled, result['status']


@pytest.mark.parametrize('limit', [15, 30, 59, 720])
def test_the_clash_preview_reaches_the_longest_duty_a_short_type_allows(limit):
    """From each moment that comes twice, the latest end is found by asking for every minute of the day."""
    from packages.contracts.schemas import DutySeriesDefinition
    from apps.api.services.series_conflicts import possible_peer_intervals
    zone, day, asked = 'Europe/London', date(2027, 10, 31), 0
    ends = [local_stamp(day, '00:00', zone) + n * timedelta(minutes=1) for n in range(25 * 60)]
    for minute in range(0, 60, 7):
        definition = DutySeriesDefinition.model_validate({'timezone': zone, 'anchor': '2027-10-31', 'service_ids': [],
            'days': [{'weekday': 6, 'start_time': f'01:{minute:02}', 'end_time': '02:30'}]})
        for start, end in possible_peer_intervals(definition, day, {'maximum_duration_minutes': limit}, zone):
            asked += 1
            assert end == max(e for e in ends if start < e and within_duty_duration_limit(start, e, limit, zone)), (start, limit)
    assert asked == 18
