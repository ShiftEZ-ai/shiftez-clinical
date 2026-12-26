"""#4621, #4981: staffing, rooms and equipment set in minutes keep their times on the wall on the night the clocks go back, so no part of it loses its minimum."""
import ast
import re
from copy import deepcopy
from datetime import date, datetime, timedelta
from pathlib import Path
from random import Random
from zoneinfo import ZoneInfo

import pytest

from apps.api import models as m
from apps.api.db import transaction
from packages.domain.time import aware, duty_minutes, local_stamp, within_duty_duration_limit
from packages.domain.validation import duty_requirements, effective_type_definition, evaluate, on_its_date, weakens_type_staffing
from .test_night_clock_change import london, nights  # noqa: F401 - the fixture

ROOT = Path(__file__).resolve().parents[1]
DAY, MINUTE = timedelta(days=1), timedelta(minutes=1)
SEVEN = '2027-10-31T07:00:00+00:00'
START, END = '2027-10-30T20:00:00+01:00', '2027-10-31T08:00:00+00:00'
AUTUMN = {'Europe/London': date(2027, 10, 30), 'Europe/Berlin': date(2027, 10, 30), 'America/New_York': date(2027, 11, 6)}


at = lambda text: aware(datetime.fromisoformat(text))


def row(first, last, minimum, **more):
    return {'from_minute': first, 'to_minute': last, 'minimum': minimum, 'target': None, 'maximum': None, 'capabilities': [],
            'distinct_capability_seats': False, **more}


def night(zone, day, begins='20:00', ends='08:00'):
    return local_stamp(day, begins, zone), local_stamp(day + DAY, ends, zone)


def floors(rows, start, end, step=5):
    """The minimum of each step of a duty, read as the check reads it."""
    times = [start + i * MINUTE for i in range(0, (end - start) // MINUTE, step)]
    return [max((r['minimum'] for r in duty_requirements({'requirements': rows}, start, end, t, t + step * MINUTE)), default=0) for t in times]


@pytest.mark.parametrize('zone', AUTUMN)
def test_every_part_of_the_night_keeps_its_minimum(zone):
    start, end = night(zone, AUTUMN[zone])
    dated = lambda *rows: [(r['from_minute'], r['to_minute']) for r in duty_minutes(list(rows), start, end, zone, 900)]
    assert dated(row(0, 720, 2)) == [(0, None)]
    assert dated(row(0, 600, 3), row(600, 720, 2)) == [(0, 660), (660, None)]
    # Evening boundaries stay; "until the end" stays.
    assert dated(row(0, 120, 3), row(120, None, 2)) == [(0, 120), (120, None)]
    # A row after the end on the wall was written for the real length of this night: all rows keep their minutes.
    rows = [row(0, 720, 1), row(720, 780, 2)]
    assert duty_minutes(rows, start, end, zone, 780) is rows
    # Up to the real end is until the end. Beyond it a row is outside the session, and stays visible.
    assert dated(row(0, 780, 2), row(0, 900, 2)) == [(0, None), (0, 900)]


def test_a_boundary_that_comes_twice_means_its_first_moment_for_both_rows():
    zone = 'Europe/Berlin'
    start, end = night(zone, AUTUMN[zone])
    rows = duty_minutes([row(0, 390, 3), row(390, 720, 2)], start, end, zone, 720)
    first = datetime(2027, 10, 31, 2, 30, tzinfo=ZoneInfo(zone), fold=0)
    assert start + rows[0]['to_minute'] * MINUTE == start + rows[1]['from_minute'] * MINUTE == aware(first)
    # No gap and nothing counted twice: exactly one row at every moment.
    for t in (start + i * MINUTE for i in range((end - start) // MINUTE)):
        assert len(duty_requirements({'requirements': rows}, start, end, t, t + MINUTE)) == 1
    # A duty that begins in the first of the two hours starts with its first row.
    begins = aware(datetime(2027, 10, 31, 2, 15, tzinfo=ZoneInfo(zone), fold=0))
    assert [(r['from_minute'], r['to_minute']) for r in duty_minutes([row(0, 30, 2), row(30, 345, 1)], begins, end, zone, 720)] == [(0, 30), (30, None)]


def test_generated_patterns_match_the_ordinary_night_and_leave_every_other_duty_alone():
    """The statement is made without the rule: each time on the wall has the minimum it has on an ordinary night. In the
    second of the two equal hours, everything that ends or begins within it has already happened."""
    rng, compared, untouched, old_rule_wrong = Random(4621), 0, 0, 0
    for case in range(400):
        zone = rng.choice(list(AUTUMN))
        cuts = sorted(rng.sample(range(5, 720, 5), rng.randint(0, 4)))
        edges = [0, *cuts, rng.choice((None, 720))]
        rows = [row(a, b, rng.randint(0, 4)) for a, b in zip(edges, edges[1:])]
        if rng.random() < .3:
            rows.append(row(rng.choice((0, 60, 300)), rng.choice((480, 600, 720, None)), rng.randint(1, 5)))
        kept = deepcopy(rows)
        for plain in (AUTUMN[zone] - 7 * DAY, date(2027, 3, 27), date(2027, 3, 13), date(2027, 6, 5)):
            assert duty_minutes(rows, *night(zone, plain), zone, 720) is rows
            untouched += 1
        ordinary = floors(rows, *night(zone, AUTUMN[zone] - 7 * DAY))
        start, end = night(zone, AUTUMN[zone])
        got, was = floors(duty_minutes(rows, start, end, zone, 720), start, end), floors(rows, start, end)
        local = [(start + i * 5 * MINUTE).astimezone(ZoneInfo(zone)) for i in range(len(got))]
        clock = local[0].replace(tzinfo=None)
        twice = [t for t in local if t.fold]
        hour_ends = ((twice[-1].replace(tzinfo=None) - clock) // MINUTE)
        expected = [ordinary[(hour_ends if t.fold else (t.replace(tzinfo=None) - clock) // MINUTE) // 5] for t in local]
        assert got == expected, (zone, rows)
        assert rows == kept
        compared, old_rule_wrong = compared + 1, old_rule_wrong + (was != expected)
    assert compared == 400 and untouched == 1600 and old_rule_wrong > 200


def test_until_the_end_and_up_to_the_maximum_are_equal_so_that_change_is_no_reduction():
    """`weakens_type_staffing` treats both as equal. That is right only while they are: on every duty the maximum admits."""
    whole, upto = ({'maximum_duration_minutes': 720, 'requirements': [row(0, last, 2)]} for last in (None, 720))
    assert not weakens_type_staffing(whole, upto)
    assert weakens_type_staffing(whole, {**upto, 'requirements': [row(0, 719, 2)]})
    rng, seen = Random(4663), 0
    for _ in range(3000):
        zone = rng.choice(list(AUTUMN))
        start = local_stamp(AUTUMN[zone], '12:00', zone) + rng.randint(0, 144) * 5 * MINUTE
        end = start + rng.randint(3, 160) * 5 * MINUTE
        if within_duty_duration_limit(start, end, 720, zone):
            seen += 1
            assert set(floors(duty_minutes(upto['requirements'], start, end, zone, 720), start, end)) == {2}
    assert seen > 1000


def booked(h, rows, people, **definition):
    """The night of the change with these people, saved through the API."""
    typ, _ = nights(h, requirements=rows, **definition)
    w = h.workspace(start='2027-10-25', end='2027-11-08')
    return typ, h.shift(w, START, END, people=people, typ=typ['id'], seed_restricted=True)['workspace']


def gaps(found):
    """Missing people as whole stretches: the check reports a gap in parts, cut at midnight."""
    whole = []
    for start, end, *people in sorted(found):
        if whole and whole[-1][1] == start and whole[-1][2:] == people:
            whole[-1][1] = end
        else:
            whole.append([start, end, *people])
    return [tuple(gap) for gap in whole]


def cover_gaps(findings):
    return gaps((aware(f['start']), aware(f['end']), f['detail']['required'], f['detail']['available'])
                for f in findings if f['code'] == 'COVERAGE_GAP')


@pytest.mark.parametrize('rows,since', [([row(0, 720, 2)], START), ([row(0, 660, 1), row(660, 720, 2)], SEVEN)])
def test_a_missing_person_is_missing_until_the_end_of_the_night(london, rows, since):  # noqa: F811
    """One person where two are needed: at the end of the night the minimum used to stop at 07:00."""
    h = london
    _, w = booked(h, rows, h.seed['people'][:1])
    shown = h.detail(w)['workspace']['validation']
    assert cover_gaps(shown['findings']) == [(at(since), at(END), 2, 1)]
    short = [c for c in shown['coverage'] if c.get('places_open')]
    assert gaps((aware(c['start']), aware(c['end']), c['required'], c['places_open']) for c in short) == [(at(since), at(END), 2, 1)]
    assert h.lifecycle(w, 'submit', status=422)['error']['code'] == 'VALIDATION_FAILED'


def test_the_larger_first_part_lasts_until_its_time_on_the_wall(london):  # noqa: F811
    h = london
    _, w = booked(h, [row(0, 600, 3), row(600, 720, 2)], h.seed['people'][:2])
    found = cover_gaps(h.detail(w)['workspace']['validation']['findings'])
    assert found == [(at(START), at('2027-10-31T06:00:00+00:00'), 3, 2)]


@pytest.mark.parametrize('last,codes', [(780, set()), (781, {'REQUIREMENT_OUTSIDE_SHIFT'})])
def test_a_type_written_for_the_real_length_of_that_night_stays_accepted(london, last, codes):  # noqa: F811
    """At most 13 hours, with a row for the last one. What was accepted before is accepted; beyond the real end is outside."""
    h = london
    _, w = booked(h, [row(0, 720, 1, maximum=1), row(720, last, 1)], h.seed['people'][:1], maximum_duration_minutes=800)
    assert {f['code'] for f in h.detail(w)['workspace']['validation']['findings']} == codes


@pytest.mark.parametrize('starts,ends', [('01:30', '01:30'), ('01:45', '01:15'), ('01:30', '01:45')])
def test_a_duty_inside_the_hour_that_comes_twice_keeps_its_rows(starts, ends):
    """From the first 01:30 to the second 01:45 is 75 real minutes and 15 on the wall: a row from minute 30 is inside, in a
    type that allows 75 minutes."""
    moment = lambda clock, fold: aware(datetime.combine(date(2027, 10, 31), datetime.strptime(clock, '%H:%M').time(), ZoneInfo('Europe/London')).replace(fold=fold))
    rows = [row(0, 30, 1), row(30, None, 2)]
    assert duty_minutes(rows, moment(starts, 0), moment(ends, 1), 'Europe/London', 75) is rows


def test_generated_duties_that_are_longer_than_their_maximum_never_lose_a_minute_silently():
    """A duty that is over its maximum in real time fits by the wall only. It keeps the last minimum it has on the wall until
    its end, and a row beyond the end on the wall is outside. A duty within the maximum does not depend on the maximum."""
    rng, only_by_the_wall, would_lose, kept_as_stored = Random(45), 0, 0, 0
    for _ in range(6000):
        zone = rng.choice(list(AUTUMN))
        local = ZoneInfo(zone)
        turn = local_stamp(AUTUMN[zone] + DAY, '00:00', zone)
        while not turn.astimezone(local).fold:
            turn += 30 * MINUTE
        start = turn - rng.randint(1, rng.choice((12, 12, 90))) * 5 * MINUTE
        end = turn + rng.randint(1, rng.choice((11, 11, 90))) * 5 * MINUTE
        real = (end - start) // MINUTE
        wall = real - 60
        maximum = max(15, rng.choice((wall, wall, wall + 5 * rng.randint(0, 11), real, real + 5 * rng.randint(0, 24))))
        edges = [0, *sorted(rng.sample(range(5, maximum, 5), min(rng.randint(0, 3), len(range(5, maximum, 5))))), rng.choice((None, maximum))]
        rows = [row(a, b, rng.randint(0, 4)) for a, b in zip(edges, edges[1:])]
        if rng.random() < .4:
            rows.append(row(rng.randrange(0, maximum, 5), rng.choice((None, maximum)), rng.randint(1, 5)))
        assert within_duty_duration_limit(start, end, maximum, zone)
        dated = duty_minutes(rows, start, end, zone, maximum)
        if real <= maximum:
            assert dated == duty_minutes(rows, start, end, zone, 2160)
            inside = start.astimezone(local).replace(fold=1).utcoffset() != start.astimezone(local).utcoffset() and end.astimezone(local).fold
            whole = all(not r['from_minute'] and r['to_minute'] is None for r in rows)
            assert (dated is rows) == bool(whole or inside or any(r['from_minute'] >= wall for r in rows))
            if dated is rows:
                kept_as_stored += 1
                continue
        clock = start.astimezone(local).replace(tzinfo=None)
        reached, expected = 0, []
        for i in range(0, real, 5):  # the latest time that the wall has shown so far, up to the end on the wall
            reached = max(reached, ((start + i * MINUTE).astimezone(local).replace(tzinfo=None) - clock) // MINUTE)
            minute = max(0, min(reached, wall - 1))
            expected.append(max((r['minimum'] for r in rows if r['from_minute'] <= minute < (r['to_minute'] or 9999)), default=0))
        assert floors(dated, start, end) == expected, (start, end, maximum, rows)
        assert [r['from_minute'] >= real for r in dated] == [r['from_minute'] >= max(wall, 1) for r in rows]
        if real > maximum:
            only_by_the_wall, would_lose = only_by_the_wall + 1, would_lose + (floors(rows, start, end) != expected)
    assert only_by_the_wall > 2000 and would_lose > 500 and kept_as_stored > 500


def test_a_definition_without_a_maximum_has_the_twelve_hours_of_the_contract():
    from pydantic import ValidationError
    from packages.contracts.schemas import TypeDefinition
    assert TypeDefinition().maximum_duration_minutes == 720
    with pytest.raises(ValidationError):
        TypeDefinition(maximum_duration_minutes=None)
    data, shift = {'organisation': {'timezone': 'Europe/London'}}, {'start': START, 'end': SEVEN}  # 12 real hours, 11 on the wall
    longer = {'start': START, 'end': '2027-10-31T07:30:00+00:00'}
    old = {'requirements': [row(0, 660, 1), row(690, None, 2)]}
    for duty, begins in ((shift, 690), (longer, 750)):  # within the maximum: as stored; beyond it: outside the session
        read = on_its_date(data, duty, old)['requirements']
        assert read == on_its_date(data, duty, {**old, 'maximum_duration_minutes': 720})['requirements']
        assert read[1]['from_minute'] == begins


SHORT = ('2027-10-31T01:00:00+01:00', '2027-10-31T01:45:00+00:00')  # from the first 01:00 to the second 01:45
PLAIN_SHORT = ('2027-11-07T01:00:00+00:00', '2027-11-07T01:45:00+00:00')
LONG = (START, '2027-10-31T07:30:00+00:00')
PLAIN_LONG = ('2027-11-06T20:00:00+00:00', '2027-11-07T07:30:00+00:00')


@pytest.mark.parametrize('maximum,plain,change,parts,since', [
    (45, PLAIN_SHORT, SHORT, [(0, 45)], ('2027-11-07T01:10:00+00:00', '2027-10-31T01:00:00+00:00')),
    (720, PLAIN_LONG, LONG, [(0, 720), (690, 720)], ('2027-11-07T07:00:00+00:00', '2027-10-31T07:00:00+00:00'))])
@pytest.mark.parametrize('kind', ['equipment', 'staffing'])
def test_a_duty_that_fits_by_the_wall_only_is_refused_like_an_ordinary_night(london, kind, maximum, plain, change, parts, since):  # noqa: F811
    """Its equipment is needed again before its end, or everybody is away: no submit, on both dates."""
    from .test_resources_calendars import pool
    h = london
    items = [pool(h, name=f'Equipment {i}') for i in range(len(parts))]
    needs = [{'resource_pool_id': item['id'], 'units': 1, 'from_minute': a, 'to_minute': b} for item, (a, b) in zip(items, parts)]
    timed = {'requirements': [{'minimum': 0}], 'resources': needs} if kind == 'equipment' else {
        'requirements': [row(a, b, 1 if a else 2) for a, b in parts]}
    typ = h.configure('assignment_types', {'name': 'Timed', 'starts_on': '2020-01-01', 'definition': {'maximum_duration_minutes': maximum, **timed}})['record']
    other = h.configure('assignment_types', {'name': 'Other', 'starts_on': '2020-01-01', 'definition': {'requirements': [{'minimum': 0}],
        'resources': [{'resource_pool_id': items[0]['id'], 'units': 1}]}})['record']
    seen = []
    for (start, end), away in zip((plain, change), since):
        w = h.workspace(start='2027-10-25', end='2027-11-15')
        back = (at(end) - MINUTE).isoformat()
        people = [] if kind == 'equipment' else [{'person_id': p, 'start': start, 'end': end, 'segments': [
            {'start': start, 'end': away}, {'start': back, 'end': end}]} for p in h.seed['people'][:2]]
        w = h.shift(w, start, end, people=people, typ=typ['id'], seed_restricted=True)['workspace']
        if kind == 'equipment':
            w = h.shift(w, away, (at(end) + 60 * MINUTE).isoformat(), people=[], typ=other['id'])['workspace']
        findings = h.detail(w)['workspace']['validation']['findings']
        code = 'POOLED_RESOURCE_CAPACITY' if kind == 'equipment' else 'COVERAGE_GAP'
        short = gaps({(aware(f['start']), aware(f['end'])) for f in findings if f['code'] == code})  # equipment: once for each duty
        assert short == [(at(away), at(end) if kind == 'equipment' else at(back))]
        seen.append({f['code'] for f in findings})
        assert h.lifecycle(w, 'submit', status=422)['error']['code'] == 'VALIDATION_FAILED'
    assert seen[0] == seen[1]


def test_a_published_duty_is_read_with_the_maximum_it_was_published_with(london):  # noqa: F811
    """The type allows 12 hours and needs two people since then. The missing second one is missing until the end."""
    h = london
    typ = h.configure('assignment_types', {'name': 'Timed', 'starts_on': '2020-01-01',
        'definition': {'maximum_duration_minutes': 45, 'requirements': [row(0, 45, 1)]}})['record']
    w = h.shift(h.workspace(start='2027-10-25', end='2027-11-08'), *SHORT, people=h.seed['people'][:1], typ=typ['id'], seed_restricted=True)['workspace']
    pub = h.publish(w)['publication_id']
    with transaction(h.app.state.engine, write=True) as db:
        stored = db.get(m.AssignmentType, typ['id'])
        stored.definition = {**stored.definition, 'maximum_duration_minutes': 720, 'requirements': [row(0, 45, 2)]}
        stored.revision += 1
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    found = h.get('coordinator', f'/api/publications/{pub}/coverage')['evaluation']['findings']
    assert cover_gaps(found) == [(at(SHORT[0]), at(SHORT[1]), 2, 1)]


SATURDAYS = [('2027-10-23T20:00:00+01:00', '2027-10-24T08:00:00+01:00'), (START, END)]


def test_a_row_that_begins_in_the_last_hour_of_the_maximum_is_published(london):  # noqa: F811
    """At most 12 hours, "0 to 660 at least 1, then until the end at least 2": the second row begins at 720 real minutes."""
    h = london
    typ, _ = nights(h, requirements=[row(0, 660, 1), row(660, None, 2)])
    w = h.workspace(start='2027-10-18', end='2027-11-08')
    for start, end in SATURDAYS:
        w = h.shift(w, start, end, people=h.seed['people'][:2], typ=typ['id'], seed_restricted=True)['workspace']
    # The second person is one more than the first row needs: a remark on both nights, no error.
    assert {f['code'] for f in h.detail(w)['workspace']['validation']['findings']} <= {'SURPLUS_COVER'}
    assert h.publish(w)['publication_id']


def test_generated_types_with_a_maximum_of_the_duty_length_give_both_nights_the_same_findings(london, monkeypatch):  # noqa: F811
    """Rows and reservations up to the last minute, on a type that allows just that night. The contract sees stored rows only."""
    from packages.domain import validation
    from .test_resources_calendars import pool
    h = london
    item = pool(h, capacity=2)
    typ, _ = nights(h)
    w = h.workspace(start='2027-10-18', end='2027-11-08')
    for start, end in SATURDAYS:
        w = h.shift(w, start, end, people=h.seed['people'][:2], typ=typ['id'], seed_restricted=True)['workspace']
    data, rng, seen = h.snapshot(w), Random(720), set()
    kept, stored = validation._validated_type_definition, []
    monkeypatch.setattr(validation, '_validated_type_definition',
                        lambda authored, **more: (stored.append((authored['requirements'], authored['resources'])), kept(authored, **more))[1])
    for _ in range(60):
        late = rng.randrange(661, 720)
        edges = [0, *sorted(rng.sample(range(30, 660, 30), rng.randint(0, 2))), rng.choice((660, late)), rng.choice((None, 720))]
        rows = [row(x, y, rng.randint(0, 3), maximum=rng.choice((None, 3, 4))) for x, y in zip(edges, edges[1:])]
        need = [{'resource_pool_id': item['id'], 'units': rng.randint(1, 3), 'from_minute': x, 'to_minute': y} for x, y in zip(edges, edges[1:])]
        for holder in (data['types'][typ['id']], *(s['type_snapshot'] for s in data['shifts'])):
            holder['definition'] = {**holder['definition'], 'maximum_duration_minutes': 720, 'requirements': rows, 'resources': need}
        for operational in (False, True):
            found = [f for f in evaluate({**data, 'operational': operational})['findings']]
            clock = lambda text: aware(text).astimezone(ZoneInfo('Europe/London')).strftime('%H:%M') if text else None
            by_night = [sorted((f['code'], clock(f.get('start')), clock(f.get('end')), str((f.get('detail') or {}).get('required'))) for f in found if f['shift_id'] == s['id'])
                        for s in sorted(data['shifts'], key=lambda s: s['start'])]
            assert by_night[0] == by_night[1], rows
            seen |= {code for code, *_ in by_night[1]}
    assert {'COVERAGE_GAP', 'POOLED_RESOURCE_CAPACITY'} <= seen <= {'COVERAGE_GAP', 'POOLED_RESOURCE_CAPACITY', 'SURPLUS_COVER', 'MAXIMUM_PARTICIPANTS'} and stored
    assert all(max(r['from_minute'] for r in [*requirements, *resources]) < 720 for requirements, resources in stored)


@pytest.mark.parametrize('engine', ['cp_sat', 'generation'])
def test_both_schedulers_staff_the_night_as_the_check_reads_it(london, engine):  # noqa: F811
    """The second person is needed for the last hour only, in a type that allows just that night."""
    from importlib import import_module
    h = london
    _, w = booked(h, [row(0, 660, 1), row(660, 720, 2)], [])
    result = import_module('packages.domain.' + engine).generate(h.snapshot(w), 5)
    assert result['validation']['valid'] and len(result['additions']) == 2, result['status']


def test_a_published_night_shows_the_gap_and_names_a_later_minimum(london):  # noqa: F811
    h = london
    typ, w = booked(h, [row(0, 720, 1)], h.seed['people'][:1])
    pub = h.publish(w)['publication_id']
    path = f'/api/publications/{pub}/coverage'
    assert h.get('coordinator', path)['evaluation']['valid']
    with transaction(h.app.state.engine, write=True) as db:
        stored = db.get(m.AssignmentType, typ['id'])
        definition = deepcopy(stored.definition)
        definition['requirements'][0]['minimum'] = 2
        stored.definition, stored.revision = definition, stored.revision + 1
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    found = [f for f in h.get('coordinator', path)['evaluation']['findings'] if f['code'] == 'COVERAGE_GAP']
    assert found and max(aware(f['end']) for f in found) == at(END)
    assert all(f['message'].startswith("Today's requirement:") for f in found)


@pytest.mark.parametrize('people,later', [(0, False), (1, True)])
def test_only_a_gap_that_a_later_minimum_makes_is_called_todays_requirement(london, people, later):  # noqa: F811
    """One person was asked for up to the end on the wall, then two. A night without anybody was short already, in its last
    hour too."""
    h = london
    typ, w = booked(h, [row(0, 720, 1)], h.seed['people'][:people])
    data = {**h.snapshot(w), 'operational': True}
    data['workspace'] = {**data['workspace'], 'status': 'published'}
    changed = data['types'][typ['id']]
    data['types'][typ['id']] = {**changed, 'revision': changed['revision'] + 1,
                                'definition': {**changed['definition'], 'requirements': [row(0, 720, 2)]}}
    found = [f for f in evaluate(data)['findings'] if f['code'] == 'COVERAGE_GAP']
    assert cover_gaps(found) == [(at(START), at(END), 2, people)]
    assert {f['message'].startswith("Today's requirement:") for f in found} == {later}


def test_the_check_and_every_way_to_resolve_a_type_agree(london):  # noqa: F811
    h = london
    _, w = booked(h, [row(0, 600, 1), row(600, 720, 1)], h.seed['people'][:1])
    data = h.snapshot(w)
    shift, = data['shifts']
    stored = shift['type_snapshot']['definition']
    wanted = [(0, 660), (660, None)]
    read = lambda d: [(r['from_minute'], r['to_minute']) for r in d['requirements']]
    for operational in (False, True):
        for cache in ({}, {'_line_index_cache': {}}):
            context = {**data, 'operational': operational, **cache}
            assert [read(effective_type_definition(context, shift)) for _ in range(3)] == [wanted] * 3
    assert read(on_its_date(data, shift, stored)) == wanted and read(stored) == [(0, 600), (600, 720)]
    assert evaluate(data)['valid']


def test_two_copies_may_each_fill_a_place_in_the_last_hour():
    from uuid import uuid4
    from packages.domain.workspace_merge import plan
    ids = {name: str(uuid4()) for name in 'abc'}
    allowed = dict(assignment_allowed=lambda *_: True, adjustment_allowed=lambda *_: True, organisation={'timezone': 'Europe/London'})
    def content(*people):
        return {'workspace': {}, 'shifts': [{'id': 's', 'start': START, 'end': END, 'service_ids': [],
            'type_snapshot': {'definition': {'requirements': [row(0, 600, 1), row(600, 720, 2)]}},
            'participants': [{'person_id': ids[p], 'start': SEVEN, 'end': END} for p in people]}]}
    bundles = plan('copy', content(), content(), content('a'), content('b'), {'s': 's'}, **allowed)
    assert [b['kind'] for b in bundles] == ['fits']
    # A third person has no place there.
    bundles = plan('copy', content('c'), content('c'), content('c', 'a'), content('c', 'b'), {'s': 's'}, **allowed)
    assert [b['kind'] for b in bundles] == ['both_changed']


def equipment(h, zone, last, first=0):
    """One piece of equipment, a night that reserves it, and a morning duty that needs it from 07:00."""
    from .test_resources_calendars import pool
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).timezone = zone
    item = pool(h)
    need = {'resource_pool_id': item['id'], 'units': 1}
    night_typ = h.configure('assignment_types', {'name': 'Night', 'starts_on': '2020-01-01', 'definition': {
        'default_timing': {'start_time': '20:00', 'end_time': '08:00'}, 'requirements': [{'minimum': 0}],
        'resources': [{**need, 'from_minute': first, 'to_minute': last}]}})['record']
    morning = h.configure('assignment_types', {'name': 'Morning', 'starts_on': '2020-01-01', 'definition': {
        'requirements': [{'minimum': 0}], 'resources': [need]}})['record']
    return night_typ, morning


@pytest.mark.parametrize('zone,saturday,last,clash', [
    ('Europe/London', date(2027, 10, 30), 720, ('07:00', '08:00')),   # the night of the change: the case that was silent
    ('Europe/London', date(2027, 10, 30), None, ('07:00', '08:00')),  # without an end minute
    ('Europe/London', date(2027, 10, 30), 660, None),                 # free from 07:00 on the wall, that night too
    ('Europe/London', date(2027, 11, 6), 720, ('07:00', '08:00')),    # an ordinary night
    ('Asia/Dubai', date(2027, 10, 30), 720, ('07:00', '08:00'))])     # a zone without clock changes
def test_equipment_of_the_night_is_not_free_an_hour_too_early(h, zone, saturday, last, clash):
    night_typ, morning = equipment(h, zone, last)
    start, end = night(zone, saturday)
    w = h.workspace(start='2027-10-25', end='2027-11-15')
    w = h.shift(w, start.isoformat(), end.isoformat(), people=[], typ=night_typ['id'])['workspace']
    seven, noon = (local_stamp(saturday + DAY, clock, zone) for clock in ('07:00', '12:00'))
    w = h.shift(w, seven.isoformat(), noon.isoformat(), people=[], typ=morning['id'])['workspace']
    found = {(aware(f['start']), aware(f['end'])) for f in h.detail(w)['workspace']['validation']['findings'] if f['code'] == 'POOLED_RESOURCE_CAPACITY'}
    assert found == ({tuple(local_stamp(saturday + DAY, clock, zone) for clock in clash)} if clash else set())
    if clash:
        assert h.lifecycle(w, 'submit', status=422)['error']['code'] == 'VALIDATION_FAILED'


def published_night(h, saturday, minutes=True):
    """A published night with staffing and equipment in minutes, or without any, for the person who signs in as staff."""
    from .test_resources_calendars import pool
    needs = [{'resource_pool_id': pool(h)['id'], 'units': 1, 'from_minute': 0, 'to_minute': 720}] if minutes else []
    typ, _ = nights(h, resources=needs, requirements=[row(0, 660, 1), row(660, 720, 1)] if minutes else [{'minimum': 0}])
    person = h.get('staff', '/api/me')['person_id']
    start, end = night('Europe/London', saturday)
    w = h.workspace(start='2027-10-25', end='2027-11-15')
    w = h.shift(w, start.isoformat(), end.isoformat(), people=[person], typ=typ['id'], seed_restricted=True)['workspace']
    return h.publish(w)['publication_id'], w['id'], person


def without_time_zone(mapper, connection, publication):
    publication.snapshot = {key: value for key, value in publication.snapshot.items() if key != 'timezone'}


@pytest.mark.parametrize('saturday,minutes,stored_zone,hours', [
    (AUTUMN['Europe/London'], True, True, [13]), (date(2027, 11, 6), True, True, [12]), (AUTUMN['Europe/London'], False, True, []),
    (AUTUMN['Europe/London'], True, False, [13])])
def test_the_report_of_a_published_rota_counts_its_equipment(london, saturday, minutes, stored_zone, hours):  # noqa: F811
    """A stored publication has its zone at the top, an older one has none: then the organisation's zone counts."""
    from sqlalchemy import event
    h = london
    if not stored_zone:
        event.listen(m.Publication, 'before_insert', without_time_zone)
    try:
        publication, _, person = published_night(h, saturday, minutes)
    finally:
        if not stored_zone:
            event.remove(m.Publication, 'before_insert', without_time_zone)
    with transaction(h.app.state.engine) as db:
        assert ('timezone' in db.get(m.Publication, publication).snapshot) == stored_zone
    path = f'/api/reports/{publication}'
    report = h.get('coordinator', path)
    assert [line['unit_hours'] for line in report['resources']['rows']] == hours and report['timezone'] == 'Europe/London'
    assert [line['scheduled_hours'] for line in report['rows']] == [13 if saturday == AUTUMN['Europe/London'] else 12]
    for form, named in (('csv', person), ('assignments', 'Night')):
        export = h.client('coordinator').get(path, params={'format': form})
        assert export.status_code == 200 and named in export.text, export.text


def test_every_page_and_export_of_a_published_night_with_minutes_opens(london, monkeypatch):  # noqa: F811
    """Each of them hands the conversion a time zone, whatever shape of the rota it reads."""
    from packages.contracts import schemas
    from packages.domain import resources, validation
    h = london
    publication, workspace, person = published_night(h, AUTUMN['Europe/London'])
    feed = h.command('staff', 'calendar_feed.create', {})['path']
    zones = []
    for module in (resources, validation):
        monkeypatch.setattr(module, 'duty_minutes', lambda rows, start, end, zone, maximum: (
            zones.append(zone), duty_minutes(rows, start, end, zone, maximum))[1])
    period = {'start': '2027-10-25', 'end': '2027-11-08'}
    span = {'starts_on': '2027-10-01', 'ends_on': '2027-12-01'}
    one, mine = f'/api/publications/{publication}', f'/api/people/{person}'
    pages = [('/api/publications', {}), (one, {}), (one + '/coverage', {}), (one + '/changes', {}), (one + '/pending-changes', {}),
             ('/api/schedule/days', period), ('/api/schedule/sessions', period), ('/api/schedule/overlaps', span), ('/api/calendar', period),
             ('/api/timeline', period), ('/api/home', {}), ('/api/home/rotas', period), ('/api/fairness/goals', span),
             ('/api/fairness/exposure', span), ('/api/fairness/distribution', span),
             (f'/api/workspaces/{workspace}', {}), (f'/api/workspaces/{workspace}/summary', {}),
             (mine + '/timeline', period), (mine + '/card', {}), (mine + '/score', {}), (mine + '/fairness', span), (mine + '/workload', {}),
             *((f'/api/reports/{publication}', params) for params in (
                 {}, {'grouping': 'week'}, {'grouping': 'month'}, {'format': 'csv'}, {'format': 'assignments'}, {'format': 'ics', 'person_id': person},
                 {'format': 'print', 'layout': 'day', 'on': '2027-10-30'}, {'format': 'print', 'layout': 'week', 'on': '2027-10-30'},
                 {'format': 'print', 'layout': 'month', 'on': '2027-10-30'}, {'format': 'diagnostics_csv'}, {'format': 'diagnostics_xlsx'},
                 {'format': 'diagnostics_html'}))]
    monkeypatch.setattr('apps.api.main.asset_url', lambda *_: '/assets/print.css')
    refused = [(path, params, reply.status_code, reply.text[:200]) for path, params in pages
               if (reply := h.client('coordinator').get(path, params=params)).status_code != 200]
    source = h.get('coordinator', one)['publication']
    for form in ({'format': 'csv', 'grouping': 'day'}, {'format': 'xlsx'}):
        reply = h.client('coordinator').post(schemas.SCHEDULE_EXPORT_PATH, json={**form, 'include_findings': True, 'source': {
            'kind': 'published', 'id': publication, 'sequence': source['sequence'], 'current': source['current'],
            'in_force_until': source['effective_until'] or source['ends_on']}})
        refused += [] if reply.status_code == 200 else [(form, reply.status_code, reply.text[:200])]
    calendar = h.client('staff').get(feed)
    assert calendar.status_code == 200 and '20271030T190000Z' in calendar.text and '20271031T080000Z' in calendar.text
    assert not refused and set(zones) == {'Europe/London'}


def test_minutes_without_a_time_zone_are_an_error():
    """A publication's snapshot has no "organisation": read as a draft it must fail, not keep the stored minutes."""
    shift, rows = {'start': START, 'end': END}, [row(0, 660, 1), row(660, 720, 2)]
    for data in ({'timezone': 'Europe/London'}, {'organisation': None}, {'organisation': {}}):
        with pytest.raises(ValueError, match='time zone'):
            on_its_date(data, shift, {'requirements': rows})
        whole = {'requirements': [row(0, None, 1)]}  # the same in every zone
        assert on_its_date(data, shift, whole) is whole


@pytest.mark.parametrize('last,dates', [(1430, ['2027-10-24']), (1380, ['2027-10-24', '2027-10-31'])])
def test_a_recurring_session_is_left_out_when_its_equipment_is_closed_at_the_real_end(london, last, dates):  # noqa: F811
    """Sundays from 00:30 to 00:20 the next day; the equipment is closed on Monday 1 November. On the night of the change
    its last minutes used to end at 23:20 on Sunday."""
    from .test_date_set_calendars import date_set
    from .test_resources_calendars import pool
    from .test_series_overlap_api import preview
    h = london
    closed = date_set(h, '2027-11-01', '2027-11-01')
    calendar = h.configure('operating_calendars', {'name': 'Equipment', 'starts_on': '2020-01-01', 'definition': {'timezone': 'Europe/London',
        'week': [{'weekday': day, 'windows': [{'start_time': '00:00', 'end_time': '24:00'}]} for day in range(7)], 'overrides': [],
        'date_set_rules': [{'date_set_id': closed['id'], 'windows': []}]}})['record']
    item = pool(h, calendar_id=calendar['id'])
    typ = h.configure('assignment_types', {'name': 'Long day', 'starts_on': '2020-01-01', 'definition': {'maximum_duration_minutes': 1430,
        'requirements': [{'minimum': 0}], 'resources': [{'resource_pool_id': item['id'], 'units': 1, 'from_minute': 0, 'to_minute': last}]}})['record']
    value = {'name': 'Sundays', 'starts_on': '2027-10-24', 'ends_on': '2027-11-02', 'assignment_type_id': typ['id'],
             'location_id': h.seed['locations'][0], 'definition': {'timezone': 'Europe/London', 'anchor': '2027-10-24',
             'service_ids': [h.seed['services'][0]], 'days': [{'weekday': 6, 'start_time': '00:30', 'end_time': '00:20'}]}}
    assert [row['occurrence_on'] for row in preview(h, value)['occurrences']] == dates


# Every function that reads the stored minutes, and why it reads the right ones. A new reader takes its rows from
# `effective_type_definition` (or its view), or passes stored rows through `on_its_date` / `staffing_rows`, once.
RESOLVED = 'rows come from effective_type_definition or its view'
SETTING = 'reads the setting itself, not a duty on a date'
READERS = {
    'packages/domain/time.py': {'duty_minutes': 'the rule'},
    'packages/domain/validation.py': {
        'display_only_change.core': SETTING, 'weakens_type_staffing.spans': SETTING,
        'requirement_window': RESOLVED, 'coverage_boundaries': RESOLVED, 'duty_requirements': RESOLVED, 'evaluate': RESOLVED,
        'evaluate.tightening_caused': 'staffing_rows'},
    'packages/domain/cp_sat.py': {'_prepare': RESOLVED},
    'packages/domain/generation.py': {'_generate': 'on_its_date, or resolved'},
    'packages/domain/candidate_evidence.py': {'direct_coverage_shortages': RESOLVED},
    'packages/domain/fill_priority.py': {'_order_cover': RESOLVED, 'mandatory_order_groups': RESOLVED},
    'packages/domain/finding_causes.py': {'FindingCauses.capacity': RESOLVED, 'FindingCauses.coverage': RESOLVED},
    'packages/domain/score_normalization.py': {'workload_normalization': RESOLVED},
    'packages/domain/workspace_merge.py': {'plan': 'staffing_rows'},
    'packages/domain/resources.py': {'resource_intervals': 'duty_minutes, for each of its callers'},
    'packages/contracts/schemas.py': dict.fromkeys(('RequirementSegment', 'RequirementSegment.bounds', 'ResourceRequirement',
                                                    'ResourceRequirement.ordered', 'TypeDefinition.combinations', 'requirement_key'), SETTING)}
# The client edits and names the setting; every figure of a duty comes from the server.
CLIENT = {'duty_staffing.ts', 'forms.ts', 'resource_forms.ts', 'generated.ts'}


# The contract refuses a row beyond the type's maximum, and a converted row may lie there: 660 is 720 on that night. So
# whatever validates a duty type gets it as stored. Each call, by the function it is in: the argument with the definition.
VALIDATES = {'model_validate': 0, 'attribute_finding': 0, '_validated_type_definition': 0, 'validate_session_setup': 3}
STORED = {
    'packages/domain/validation.py': {'_validated_type_definition': {'authored', 'canonical'}, 'attribute_finding': {'authored'},
                                      'validate_session_setup': {'authored'}, 'evaluate': {'_stored_type_definition_view(data, shift)'}},
    'packages/domain/finding_causes.py': {'pattern': {'writer'}},
    'packages/domain/cp_sat.py': {'_prepare': {"shift['type_snapshot']['definition']"}},
    'apps/api/workspace_baselines.py': {'_series_attribute_changes': {"duty.get('definition')"}},
    'apps/api/services/catalogue.py': {'validate_references': {'typ.definition'}},
    'apps/api/services/imports.py': {'parse_custom_fields': {'typ.definition'}},
    'apps/api/services/planning.py': dict.fromkeys(('write_shift', 'series_left_out', 'shift_action'), {'typ.definition'})}


def test_only_stored_settings_are_validated():
    found = {}

    def walk(node, function, calls):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.Call):
                name = getattr(child.func, 'id', getattr(child.func, 'attr', None))
                if name in VALIDATES and (name != 'model_validate' or ast.unparse(child.func.value).endswith('TypeDefinition')):
                    calls.setdefault(function, set()).add(ast.unparse(child.args[VALIDATES[name]]))
            walk(child, child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else function, calls)
    for path in sorted([*ROOT.glob('packages/**/*.py'), *ROOT.glob('apps/**/*.py')]):
        text = path.read_text(encoding='utf-8')
        if 'TypeDefinition' in text or any(name in text for name in VALIDATES if name != 'model_validate'):
            calls = {}
            walk(ast.parse(text), None, calls)
            if calls:
                found[path.relative_to(ROOT).as_posix()] = calls
    assert found == STORED


def test_every_reader_of_the_stored_minutes_is_known():
    minutes, found = {'from_minute', 'to_minute'}, {}

    def walk(node, path, names):
        for child in ast.iter_child_nodes(node):
            inside = [*path, child.name] if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) else path
            if minutes & {getattr(child, 'value', None) if isinstance(child, ast.Constant) else None, getattr(child, 'attr', None),
                          getattr(child, 'arg', None), getattr(child, 'id', None)}:
                names.add('.'.join(inside))
            walk(child, inside, names)
    for path in sorted([*ROOT.glob('packages/**/*.py'), *ROOT.glob('apps/**/*.py')]):
        text = path.read_text(encoding='utf-8')
        if any(name in text for name in minutes):
            walk(ast.parse(text), [], found.setdefault(path.relative_to(ROOT).as_posix(), set()))
    assert {path: names for path, names in found.items() if names} == {path: set(names) for path, names in READERS.items()}
    assert {p.name for p in (ROOT / 'apps/web/src').rglob('*.ts') if re.search('from_minute|to_minute', p.read_text(encoding='utf-8'))} == CLIENT
