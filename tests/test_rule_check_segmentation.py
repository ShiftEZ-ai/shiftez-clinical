"""Rule checks read reach on each line's own dates, split at the date boundaries of lines sharing a who.

References here are unsegmented: each line or copy asked alone over its own dates. The segmented readers must match
them exactly across years of overlapping dated lines, people's facts changing inside a span, more specific lines
taking over, ended people, and clock changes."""
import copy
import uuid
from datetime import date, timedelta
from random import Random

import pytest

from apps.api.services import rule_catalogue
from packages.domain import conditions, rule_map, validation
from packages.domain.conditions import scope_applies
from packages.domain.rule_lines import bound_policies, expand
from packages.domain.time import local_midnight
from packages.domain.validation import index_person_rows, scope_intervals, scope_intervals_exist

FIRST, LAST = date(2020, 1, 1), date(2030, 1, 1)


def U(name):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, 'rule-check-segmentation:' + name))


def department(people_n=60, zone='Europe/London', seed=7):
    """Ten years of people: promotions, dated programme and rotation places, and people who leave."""
    rng = Random(seed)
    people = [U(f'person{i}') for i in range(people_n)]
    ranks, programmes = [U(f'rank{i}') for i in range(3)], [U(f'programme{i}') for i in range(3)]
    rotation_types, cohorts = [U(f'rotation{i}') for i in range(2)], [U(f'cohort{i}') for i in range(2)]
    data = {'organisation': {'timezone': zone}, 'exceptions': [], 'eligibilities': [], 'availability': [],
            'types': {}, 'services': {}, 'locations': {}, 'capabilities': {},
            'categories': {r: {'id': r, 'active': True, 'starts_on': '2019-01-01'} for r in ranks},
            'programmes': {p: {'id': p, 'active': True, 'starts_on': '2019-01-01'} for p in programmes},
            'rotation_types': {r: {'id': r, 'active': True, 'starts_on': '2019-01-01'} for r in rotation_types},
            'cohorts': {c: {'id': c, 'active': True, 'starts_on': '2019-01-01', 'programme_id': programmes[0]} for c in cohorts},
            'people': {p: {'id': p, 'active': True, 'tags': rng.sample(['night', 'senior'], rng.randint(0, 2))} for p in people},
            'memberships': [], 'grants': [], 'programme_memberships': [], 'rotations': [], 'policies': []}
    for n, p in enumerate(people):
        if n % 5 == 0:  # promoted inside most lines' dates
            switch = (date(2021, 1, 1) + timedelta(days=61 * n)).isoformat()
            data['memberships'] += [
                {'id': f'm{n}a', 'person_id': p, 'department_id': 'dept', 'category_id': ranks[0], 'starts_on': '2019-01-01', 'ends_on': switch},
                {'id': f'm{n}b', 'person_id': p, 'department_id': 'dept', 'category_id': ranks[1], 'starts_on': switch}]
        else:
            data['memberships'].append({'id': f'm{n}', 'person_id': p, 'department_id': 'dept', 'category_id': ranks[n % 3], 'starts_on': '2019-01-01'})
        if n % 3 == 0:
            start = date(2020, 3, 1) + timedelta(days=89 * n)
            data['programme_memberships'].append({'id': f'pm{n}', 'person_id': p, 'programme_id': programmes[n % 9 // 3],
                                                  'starts_on': start.isoformat(), 'ends_on': (start + timedelta(days=400)).isoformat()})
        if n % 4 == 0:
            start = date(2021, 6, 1) + timedelta(days=59 * n)
            data['rotations'].append({'id': f'r{n}', 'person_id': p, 'rotation_type_id': rotation_types[n % 2], 'cohort_id': cohorts[n % 2],
                                      'department_available': True, 'starts_on': start.isoformat(),
                                      'ends_on': (start + timedelta(days=180)).isoformat()})
        if n % 11 == 0:  # deactivated from a day early in 2024
            data['people'][p].update(active=False, inactive_from=(date(2024, 1, 1) + timedelta(days=n)).isoformat())
    return data, people, ranks, programmes, rotation_types


def catalogue(lines):
    return {'id': U('rule'), 'name': 'Duties per week', 'kind': 'catalogue', 'status': 'active', 'active': True,
            'revision': 1, 'department_id': 'dept', 'starts_on': '2020-01-01', 'ends_on': None,
            'definition': {'rule': {'kind': 'catalogue', 'id': 'duties_per_week', 'lines': lines}}}


def who(field, *values):
    return {'conditions': [{'field': field, 'values': list(values)}]}


def dated_lines(people, ranks, programmes, rotation_types, count=30, seed=3):
    """Overlapping dated lines over ten years sharing six who sides, plus an everyone line and person lines
    that take over from it on part of, or all of, its dates."""
    rng = Random(seed)
    whos = [who('programme_ids', programmes[0]), who('programme_ids', programmes[1]), who('rotation_type_ids', rotation_types[0]),
            who('category_ids', ranks[0]), who('category_ids', ranks[1]), who('tags', 'night')]
    lines = []
    for i in range(count):
        start = FIRST + timedelta(days=rng.randrange(0, 3000))
        end = min(start + timedelta(days=rng.randrange(60, 1500)), LAST)
        lines.append({'id': U(f'line{i}'), 'who': whos[i % len(whos)], 'starts_on': start.isoformat(), 'ends_on': end.isoformat(),
                      'numbers': {'max': {'value': 3 + i % 4}}})
    lines.append({'id': U('everyone'), 'starts_on': '2021-01-01', 'ends_on': '2029-01-01', 'numbers': {'max': {'value': 9}}})
    lines.append({'id': U('one person'), 'who': who('person_ids', people[0]), 'starts_on': '2023-01-01', 'ends_on': '2024-01-01',
                  'numbers': {'max': {'value': 1}}})
    lines.append({'id': U('another person'), 'who': who('person_ids', people[1]), 'starts_on': '2020-06-01', 'ends_on': '2029-06-01',
                  'numbers': {'max': {'value': 2}}})
    return lines


def window(data):
    zone = data['organisation']['timezone']
    return local_midnight(FIRST, zone), local_midnight(LAST, zone)


def per_line_reference(data, row, a, b, *, held):
    """Each copy asked alone, over its own dates, with no shared segments."""
    zone = data['organisation']['timezone']
    [bound] = bound_policies([row], {**data, '_catalogue_v2_materialized': True})
    view = {**data, 'policies': [bound], '_person_rows': index_person_rows(data)}
    out = {}
    for c in (expand(bound) if held else expand(bound, outrank=False)):
        lo = max(a, local_midnight(date.fromisoformat(str(c['starts_on'])), zone)) if c.get('starts_on') else a
        hi = min(b, local_midnight(date.fromisoformat(str(c['ends_on'])), zone)) if c.get('ends_on') else b
        out.setdefault(c['template_line']['id'], set()).update(
            pid for pid in data['people'] if lo < hi and scope_applies(view, c['definition']['scope'], pid, None, lo, hi))
    return out


@pytest.fixture(scope='module')
def ten_years():
    data, people, ranks, programmes, rotation_types = department()
    [row] = rule_catalogue._tagged(data, [catalogue(dated_lines(people, ranks, programmes, rotation_types))])
    return data, row, people


def test_reach_over_ten_years_matches_each_line_alone_on_its_own_dates(ten_years):
    data, row, _ = ten_years
    a, b = window(data)
    snapshot = copy.deepcopy((data, row))
    would, held = rule_catalogue._reach(data, [row], a, b, include_held=True)
    assert (data, row) == snapshot
    assert would == per_line_reference(data, row, a, b, held=False)
    reference = per_line_reference(data, row, a, b, held=True)
    assert {line: held[line] for line in reference} == reference
    assert any(held[line] != would[line] for line in held), 'the fixture must exercise lines taking over from others'
    assert would == rule_catalogue._reach(data, [row], a, b, include_held=False)[0]


def test_lines_sharing_a_who_on_disjoint_dates_reach_only_their_own_people():
    data, people, _, programmes, _ = department(people_n=4)
    early, late = people[1], people[2]
    data['programme_memberships'] = [
        {'id': 'early', 'person_id': early, 'programme_id': programmes[0], 'starts_on': '2020-02-01', 'ends_on': '2021-02-01'},
        {'id': 'late', 'person_id': late, 'programme_id': programmes[0], 'starts_on': '2026-02-01', 'ends_on': '2027-02-01'}]
    shared = who('programme_ids', programmes[0])
    lines = [{'id': U('early line'), 'who': shared, 'starts_on': '2020-01-01', 'ends_on': '2022-01-01', 'numbers': {'max': {'value': 3}}},
             {'id': U('late line'), 'who': shared, 'starts_on': '2026-01-01', 'ends_on': '2028-01-01', 'numbers': {'max': {'value': 4}}},
             {'id': U('whole line'), 'who': shared, 'starts_on': '2020-06-01', 'ends_on': '2027-01-01', 'numbers': {'max': {'value': 5}}}]
    a, b = window(data)
    would, _ = rule_catalogue._reach(data, [catalogue(lines)], a, b, include_held=False)
    assert would == {U('early line'): {early}, U('late line'): {late}, U('whole line'): {early, late}}


def detail_people(found, rule_id):
    out = {}
    for line in found.get(rule_id, {}).get('lines', []):
        for person in line['people']:
            out.setdefault(line['line_id'], {})[person['person_id']] = tuple(person.get('matched_paths') or ())
    return out


def test_rule_preview_details_match_each_copy_alone_including_people_who_leave(ten_years, monkeypatch):
    data, row, people = ten_years
    a, b = window(data)
    snapshot = copy.deepcopy(data)
    segmented = rule_map.reach(data, [row], a, b, details=True)['details']
    assert data == snapshot

    calls = []
    reach_details = rule_map.reach_details

    def one_copy_at_a_time(view, copies, a, b, **kwargs):
        calls.append(len(copies))
        merged = {}
        for c in copies:
            for rule_id, found in reach_details(view, [c], a, b, **kwargs).items():
                merged.setdefault(rule_id, {'lines': []})['lines'].extend(found['lines'])
        return merged
    monkeypatch.setattr(rule_map, 'reach_details', one_copy_at_a_time)
    reference = rule_map.reach(data, [row], a, b, details=True)['details']
    assert calls and calls[0] >= len(row['definition']['rule']['lines'])
    assert detail_people(segmented, row['id']) == detail_people(reference, row['id'])

    # Everyone who leaves has left by the end of March 2024: reached by earlier lines, never by lines from 2025.
    leavers = {pid for pid in people if data['people'][pid].get('inactive_from')}
    assert leavers and max(data['people'][pid]['inactive_from'] for pid in leavers) < '2025-01-01'
    found = detail_people(segmented, row['id'])
    lines = row['definition']['rule']['lines']
    late = {pid for line in lines if line.get('starts_on', '') >= '2025-01-01' for pid in found.get(line['id'], {})}
    early = {pid for line in lines if line.get('starts_on', '') < '2024-01-01' for pid in found.get(line['id'], {})}
    assert late and leavers & early and not leavers & late


@pytest.mark.parametrize('zone', ['Europe/London', 'America/New_York', 'Australia/Lord_Howe', 'Etc/GMT-2'])
def test_all_day_existence_matches_day_windows_across_clock_changes(zone):
    data, people, _, programmes, rotation_types = department(people_n=30, zone=zone)
    checked = 0
    for n, pid in enumerate(people):
        for scope in ({'programme_id': programmes[n % 3]}, {'rotation_type_id': rotation_types[n % 2]}):
            for start, days in ((date(2026, 3, 27), 3), (date(2026, 10, 24), 3), (date(2020, 1, 1) + timedelta(days=97 * n), 150 + n)):
                lo = local_midnight(start, zone)
                hi = local_midnight(start + timedelta(days=days), zone)
                assert scope_intervals_exist(data, scope, pid, lo, hi) == bool(scope_intervals(data, scope, pid, lo, hi))
                checked += 1
    clocks = {'programme_id': programmes[0], 'weekdays': [5], 'start_time': '08:00', 'end_time': '12:00'}
    member = data['programme_memberships'][0]
    lo = local_midnight(date.fromisoformat(member['starts_on']), zone)
    for days in (1, 6, 7):
        hi = lo + timedelta(days=days)
        assert scope_intervals_exist(data, clocks, member['person_id'], lo, hi) == bool(scope_intervals(data, clocks, member['person_id'], lo, hi))
    assert checked == 180


def test_ten_year_reach_builds_no_day_windows_and_asks_each_span_once(ten_years, monkeypatch):
    data, row, _ = ten_years
    a, b = window(data)
    built, asked = [], []
    restricted, applies = validation.restricted_intervals, conditions.scope_applies

    def counted_restricted(*args, **kwargs):
        built.append(args[2:4])
        return restricted(*args, **kwargs)

    def counted_applies(data, scope, pid, shift, lo, hi):
        asked.append((repr(sorted(scope.items())), pid, lo, hi))
        return applies(data, scope, pid, shift, lo, hi)
    monkeypatch.setattr(validation, 'restricted_intervals', counted_restricted)
    monkeypatch.setattr(rule_catalogue, 'scope_applies', counted_applies)
    rule_catalogue._reach(data, [row], a, b, include_held=False)
    assert built == []
    assert len(asked) == len(set(asked)), 'each (who, person, span) is asked once'
    sides = {key for key, *_ in asked}
    spans = {(key, lo, hi) for key, _, lo, hi in asked}
    assert len(asked) <= len(spans) * len(data['people'])
    # Spans come only from the lines' own date boundaries: at most one fewer than a side's boundaries.
    assert len(spans) <= 2 * len(row['definition']['rule']['lines']) + len(sides)
