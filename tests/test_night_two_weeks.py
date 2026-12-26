"""Hours a week, and a night over the week's end: each part of it is asked under the strength of its own week (#4751).

A blank strength is one strength in each calendar week, so the same line can be a must in one week and an advice in the
next. A night here has twelve hours: from Sunday, four in the week it starts in and eight in the next."""
import copy
import random

import pytest

from packages.domain.conditions import COUNTED
from packages.domain.cp_sat import generate as cp_sat
from packages.domain.generation import generate as greedy
from packages.domain.time import aware
from packages.domain.validation import evaluate, week_parts
from tests.rota_strategies import CLINIC, uid
from tests.test_blank_dated import ADVICE, BLANK, DAYS, MUST, WEEKS, errors, on, rule, world

pytestmark = pytest.mark.unit

ORDER = ['low', 'medium', 'high', 'critical', MUST]


def hours(lines, **how):
    """`lines`: (tier, hours a week, strength, first day, end day)."""
    policy = rule('a limit a week', [(tier, 1, *rest) for tier, _, *rest in lines], **how)
    for line, (_, value, *_) in zip(policy['definition']['rule']['lines'], lines, strict=True):
        line['settings'] = {'max_hours': {'window': 'week'}}
        line['numbers']['max']['value'] = value  # hours can be parts of one, duties cannot
    return policy


SECOND = uid('second-clinic')


def clinics(*ids, **count):
    return {'field': 'service_ids', 'op': 'any', 'values': list(ids), **count}


# "Count: Each" packs all conditions of a line, its strength too, into one: the ways to write it.
EACH = {
    'a condition': [clinics(CLINIC, SECOND, count='each')],
    'a group': [{'match': 'any', 'count': 'each', 'conditions': [clinics(CLINIC), clinics(SECOND)]}],
    'inside a group': [{'match': 'any', 'conditions': [clinics(CLINIC, count='each'), clinics(SECOND, count='each')]}],
}


def each(policy, form):
    for line in policy['definition']['rule']['lines']:
        line['where'] = {'match': 'all', 'conditions': copy.deepcopy(EACH[form])}
    return policy


def two_clinics(days, second=(), placed=True):
    """Nights on these days, those of `second` at the second clinic."""
    data = world(days, placed=placed, duty='night')
    data['services'][SECOND] = {**data['services'][CLINIC], 'id': SECOND, 'name': 'Second synthetic clinic'}
    data['eligibilities'].append({**data['eligibilities'][0], 'id': uid('eligible-second'), 'service_id': SECOND})
    for day, shift in zip(days, data['shifts'], strict=True):
        shift['service_ids'] = [SECOND if day in second else CLINIC]
    return data


def found(data, policy):
    """(line, first day of the week, hours counted, limit) of every error."""
    out = set()

    def add(finding):
        detail = finding.get('detail') or {}
        if finding['severity'] == 'error' and finding['code'] == 'MAX_HOURS':
            out.add((detail.get('line'), str(finding['start'])[:10], detail['actual'], detail['maximum']))
        for other in detail.get('derived_findings') or ():
            add(other)
    for finding in evaluate({**copy.deepcopy(data), 'policies': [policy]})['findings']:
        add(finding)
    return out


# The person's own limit takes the strength of their rank's advice in the first week, and is a must in the second.
LOST = [(2, 12, ADVICE, None, 8), (3, 8, BLANK, None, 10)]
# Everyone's advice begins in the second week: the person's own limit is a must before it, and an advice in the third.
STRICT = [(1, 8, ADVICE, 12, None), (3, 8, BLANK, None, None)]


def test_a_must_of_the_second_week_counts_the_hours_a_night_brings_into_it():
    """Nights on both Sundays: the second week holds eight hours and four, over the person's eight."""
    assert found(world([6, 13], duty='night'), hours(LOST)) == {(1, on(7), 12, 8)}
    written = [LOST[0], (3, 8, MUST, None, 10)]
    assert (1, on(7), 12, 8) in found(world([6, 13], duty='night'), hours(written))
    assert found(world([13], duty='night'), hours(LOST)) == set()


def test_a_week_of_advice_is_no_error_for_a_night_that_began_under_a_must():
    assert found(world([13, 20], duty='night'), hours(STRICT)) == set()
    assert found(world([13, 20], duty='night'), hours([STRICT[0], (3, 8, MUST, None, None)])) == {(1, on(14), 12, 8)}


@pytest.mark.parametrize('form', EACH)
def test_count_each_clinic_divides_a_night_too(form):
    assert found(two_clinics([6, 13]), each(hours(LOST), form)) == {(1, on(7), 12, 8)}
    assert found(two_clinics([6, 13], second=[13]), each(hours(LOST), form)) == set()  # eight hours in one, four in the other
    assert found(two_clinics([13, 20]), each(hours(STRICT), form)) == set()


@pytest.mark.parametrize('form', [None, *EACH])
@pytest.mark.parametrize('schedule', [cp_sat, greedy])
def test_both_schedulers_place_what_the_check_allows(schedule, form):
    for days, lines, placed in (([6, 13], LOST, 1), ([13, 20], STRICT, 2)):
        policy, empty = hours(lines), two_clinics(days, placed=False)
        if form:
            each(policy, form)
        result = schedule({**empty, 'policies': [copy.deepcopy(policy)]}, 5, deterministic=True)
        chosen = {row['shift_id'] for row in result['additions']}
        assert len(chosen) == placed, (days, result['status'])
        kept = [day for day, shift in zip(days, empty['shifts'], strict=True) if shift['id'] in chosen]
        assert errors(world(kept, duty='night'), policy) == set()


def test_only_a_night_over_the_weeks_end_under_a_changing_strength_is_divided():
    data = world([5, 6], duty='night')
    entries = [(s, p, aware(p['start']), aware(p['end'])) for s in data['shifts'] for p in s['participants']]
    scope = {'conditions': {'match': 'all', 'conditions': [{'field': 'inherited_level', 'op': 'any', 'values': ['x']}]}}
    limit = {'kind': 'max_hours', 'window': 'week', 'hours': 8}

    def parts(rule, scope):
        return week_parts(data, {'id': 'limit', 'definition': {'rule': rule, 'scope': scope}}, entries)
    before = copy.deepcopy(entries)
    whole, first, second = parts(limit, scope)
    assert whole is entries[0] and entries == before
    assert [(b - a).total_seconds() / 3600 for _, _, a, b in (first, second)] == [4, 8]
    assert [str(row[0][COUNTED][0]) for row in (first, second)] == [on(6), on(7)]
    assert parts(limit, {}) is entries and parts({**limit, 'window': 'day'}, scope) is entries
    assert parts({'kind': 'max_duties', 'window': 'week', 'maximum': 1}, scope) is entries


# The smallest rota that goes wrong without each safeguard: the first day of a week (0: Monday), the day the person gets the
# rank, the hours of all lines, the lines, the duties from (day, clock) to (day, clock), and what is over a must.
SMALLEST = {
    'a narrower line replaces a part by its strength in that part\'s week': (
        5, None, ('00:00', '24:00'), [(1, 27, ADVICE, None, 26), (2, 6, BLANK, None, None), (3, 23, BLANK, None, None)],
        [((25, '09:00'), (27, '08:00'))], {(2, 26, 32, 23)}),
    'who the line is for is asked at the times of the whole duty': (
        6, 6, ('00:00', '24:00'), [(1, 8, ADVICE, None, 6), (2, 8, BLANK, None, None)],
        [((5, '09:00'), (7, '08:00'))], {(1, -1, 15, 8), (1, 6, 32, 8)}),
    'which hours the line counts is asked at the times of the whole duty': (
        6, None, ('20:00', '23:00'), [(1, 15.75, ADVICE, None, 12), (2, 11.5, BLANK, None, None)],
        [((5, '18:30'), (6, '07:15')), ((12, '18:30'), (13, '08:00'))], {(1, 6, 12.75, 11.5)}),
    'the counted work is divided like the duty asked about': (
        5, None, ('00:00', '24:00'), [(2, 11, BLANK, None, None), (2, 28, ADVICE, None, 20), (3, 19.75, BLANK, None, 26)],
        [((17, '20:00'), (19, '09:00')), ((25, '09:00'), (27, '08:00'))],
        {(0, 12, 28, 11), (0, 19, 15, 11), (0, 26, 32, 11), (2, 19, 24, 19.75), (2, 26, 32, 19.75)}),
    'a written strength is divided where a narrower blank can replace it': (
        3, None, ('00:00', '24:00'), [(1, 1, MUST, None, None), (2, 4, ADVICE, 24, None), (3, 3.75, BLANK, None, None)],
        [((23, '20:00'), (24, '06:00'))], {(0, 24, 6, 1), (2, 17, 4, 3.75)}),
}


@pytest.mark.parametrize('case', SMALLEST)
def test_each_part_is_judged_as_one_part_of_the_whole_duty(case):
    week_start, rank_from, clock, lines, duties, over = SMALLEST[case]
    data = world([first for (first, _), _ in duties], duty='night', rank_from=rank_from)
    data['organisation']['week_start'] = week_start
    for shift, ((first, start), (last, end)) in zip(data['shifts'], duties, strict=True):
        shift['start'], shift['end'] = f'{on(first)}T{start}:00+00:00', f'{on(last)}T{end}:00+00:00'
        for row in shift['participants']:
            row['start'], row['end'] = shift['start'], shift['end']
    assert found(data, hours(lines, clock=clock)) == {(line, on(day), counted, limit) for line, day, counted, limit in over}


def strengths(lines, week):
    """By the meaning: a blank is the strongest it takes on a day of the week within its dates, from the nearest line above."""
    def speaks(line, day):
        return (line[3] or 0) <= day < (DAYS if line[4] is None else line[4])

    def on_day(line, day):
        above = [other for other in lines if other[0] < line[0] and other[2] is not None and speaks(other, day)]
        nearest = max((other[0] for other in above), default=None)
        return max((other[2] for other in above if other[0] == nearest), key=ORDER.index, default=MUST)
    for line in lines:
        taken = [on_day(line, day) for day in range(*week) if speaks(line, day)]
        yield line[2] or (max(taken, key=ORDER.index) if taken else None)


def test_drawn_blanks_equal_the_strength_written_out_for_each_week():
    draw, changing, wrong = random.Random(4751), 0, 0
    while changing < 60:
        lines = []
        for tier in (1, 2, 3):
            a = draw.choice([None, draw.randint(1, 24)])
            b = draw.choice([None, draw.randint(4, 27)]) if a is None else None
            lines.append((tier, draw.randint(1, 5) * 8 + draw.choice([0, 4]), BLANK if tier == 3 else draw.choice([MUST, ADVICE, BLANK, 'high']), a, b))
        weeks = [list(strengths(lines, week)) for week in WEEKS]
        # A week in which a line does not speak names no strength for it: only the dates of nights could count there.
        if any(None in week for week in weeks) or len({week[2] for week in weeks}) < 2:
            continue
        changing += 1
        days = sorted({day for day in (6, 13, 20) if draw.random() < .8} | {day for day in range(DAYS) if draw.random() < .25})
        data = two_clinics(days, second={day for day in days if draw.random() < .4})
        form = draw.choice([None, *EACH])

        def asked(lines, form=form):
            return each(hours(lines), form) if form else hours(lines)
        blank = found(data, asked(lines))
        for (first, _), level in zip(WEEKS, weeks, strict=True):
            written = found(data, asked([(*line[:2], strength, *line[3:]) for line, strength in zip(lines, level, strict=True)]))
            here = {row for row in blank if row[1] == on(first)}
            assert here == {row for row in written if row[1] == on(first)}, (lines, days, form, on(first))
            wrong += bool(here)
    assert wrong > 30
