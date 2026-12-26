"""#4620: a session belongs to the rota it starts in, so a rota can hold its last night. That night is planned once, and
rest, overlap and hours of the two rotas count it once. Rota A is 4 to 10 Oct (Sunday first), rota B the week after."""
import pytest

from .test_series_reconciliation import REASON, template

A, B = ('2026-10-04', '2026-10-11'), ('2026-10-11', '2026-10-18')
LAST_NIGHT = ('2026-10-10T20:00:00+02:00', '2026-10-11T08:00:00+02:00')


def nightly(h, people=(), **definition):
    return template(h, starts_on='2026-10-01', ends_on='2026-12-01', definition={'timezone': 'Etc/GMT-2', 'anchor': '2026-10-04',
        'service_ids': [h.seed['services'][0]], 'default_person_ids': list(people), 'usual_assignees_fixed': False,
        'days': [{'weekday': d, 'start_time': '20:00', 'end_time': '08:00'} for d in range(7)], **definition})


def expand(h, w, series):
    return h.command('coordinator', 'series.expand', {'workspace_id': w['id'], 'series_ids': [series['id']]}, revision=w['revision'])


def starts(h, w):
    return sorted(r['start'][:13] for r in h.detail(w)['shifts'])


def codes(h, w, person):
    return {f['code'] for f in h.detail(w)['workspace']['validation']['findings'] if f.get('person_id') == person and f['severity'] == 'error'}


def test_a_week_of_nights_is_added_whole_undone_and_redone(h):
    series = nightly(h)
    w = h.workspace('Rota A', *A)
    saved = expand(h, w, series)
    nights = [f'2026-10-{day:02}T18' for day in range(4, 11)]
    assert saved['created_count'] == 7 and starts(h, w) == nights
    undone = h.command('coordinator', 'workspace.undo', {'reason': REASON}, w['id'], saved['workspace']['revision'])['workspace']
    assert starts(h, w) == []
    redone = h.command('coordinator', 'workspace.redo', {'reason': REASON}, w['id'], undone['revision'])['workspace']
    assert starts(h, w) == nights
    # Undo of a later edit restores sessions across the end as well.
    last = next(r for r in h.detail(w)['shifts'] if r['start'].startswith('2026-10-10'))
    closed = h.command('coordinator', 'shift.action', {'workspace_id': w['id'], 'shift_ids': [last['id']], 'action': 'remove',
                                                       'reason': REASON}, revision=redone['revision'])['workspace']
    h.command('coordinator', 'workspace.undo', {'reason': REASON}, w['id'], closed['revision'])
    assert starts(h, w) == nights


def test_two_rotas_in_a_row_hold_each_night_once(h):
    series = nightly(h)
    dates = []
    for name, period in (('Rota A', A), ('Rota B', B)):
        made = h.command('coordinator', 'workspace.create', {'name': name, 'starts_on': period[0], 'ends_on': period[1],
                                                             'series_ids': [series['id']]})
        assert made['setup']['created'] == 7
        dates += [r['occurrence_on'] for r in h.detail(made['workspace'])['shifts']]
    assert sorted(dates) == [f'2026-10-{day:02}' for day in range(4, 18)]


def test_the_last_night_by_hand_by_copy_and_in_a_change_to_a_published_rota(h):
    own = h.seed['people'][0]
    w = h.shift(h.workspace('Rota A', *A), *LAST_NIGHT, people=[own])['workspace']
    for start, end in (('2026-10-11T00:00:00+02:00', '2026-10-11T04:00:00+02:00'), ('2026-10-03T20:00:00+02:00', '2026-10-04T08:00:00+02:00')):
        refused = h.shift(w, start, end, status=422)['error']
        assert (refused['code'], refused['message']) == ('OUTSIDE_WORKSPACE', 'A session must start on a day of its rota: Sun 4 Oct to Sat 10 Oct')
    copied = h.command('coordinator', 'workspace.create', {'name': 'Rota B', 'starts_on': B[0], 'ends_on': B[1],
        'source_workspace_id': w['id'], 'source_revision': w['revision'], 'copy_people': True})
    assert copied['setup'] == {'created': 1, 'skipped': 0} and starts(h, copied['workspace']) == ['2026-10-17T18']
    first = h.shift(h.workspace('Rota C', '2026-10-18', '2026-10-25'), '2026-10-18T20:00:00+02:00', '2026-10-19T08:00:00+02:00')
    moved = h.command('coordinator', 'shift.copy', {'workspace_id': first['workspace']['id'], 'shift_ids': [first['shift_id']],
                                                    'offset_days': 6, 'reason': REASON}, revision=first['workspace']['revision'])['workspace']
    assert starts(h, moved) == ['2026-10-18T18', '2026-10-24T18']
    pub = h.publish(w)['publication_id']
    change = h.workspace('Change A', *A, base=pub)
    assert starts(h, change) == ['2026-10-10T18']
    change = h.shift(change, *LAST_NIGHT, people=[h.seed['people'][1]], service=1)['workspace']
    assert starts(h, change) == ['2026-10-10T18'] * 2


@pytest.mark.parametrize('first', ['A', 'B', 'context'])
def test_rest_and_overlap_hold_over_the_boundary_whichever_rota_comes_first(h, first):
    own = h.seed['people'][0]
    h.policy({'kind': 'min_rest', 'hours': 11})
    morning = {'MIN_REST': ('2026-10-11T18:00:00+02:00', '2026-10-11T22:00:00+02:00'),
               'TIME_OVERLAP': ('2026-10-11T06:00:00+02:00', '2026-10-11T10:00:00+02:00'),
               None: ('2026-10-11T19:00:00+02:00', '2026-10-11T23:00:00+02:00')}
    if first != 'B':
        a = h.shift(h.workspace('Rota A', *A), *LAST_NIGHT, people=[own])['workspace']
        if first == 'A':
            h.publish(a)
        for code, duty in morning.items():
            b = h.command('coordinator', 'workspace.create', {'name': f'Rota B {code}', 'starts_on': B[0], 'ends_on': B[1],
                **({'context_draft_id': a['id']} if first == 'context' else {})})['workspace']
            b = h.shift(b, *duty, people=[own], seed_restricted=True)['workspace']
            assert codes(h, b, own) & {'MIN_REST', 'TIME_OVERLAP'} >= ({code} if code else set())
            assert code or not codes(h, b, own) & {'MIN_REST', 'TIME_OVERLAP'}
            # The finding names the night of the other rota: its rota, day and times.
            named = [f['detail'].get('other_duty') for f in h.detail(b)['workspace']['validation']['findings']
                     if f['code'] == code and f.get('person_id') == own]
            assert all(o and (o['rota'], o['workspace_id'], o['start'][:16], o['end'][:16])
                       == ('Rota A', a['id'], '2026-10-10T18:00', '2026-10-11T06:00') for o in named) and bool(named) is bool(code)
        return
    b = h.shift(h.workspace('Rota B', *B), *morning['MIN_REST'], people=[own])['workspace']
    h.publish(b)
    a = h.shift(h.workspace('Rota A', *A), *LAST_NIGHT, people=[own], seed_restricted=True)['workspace']
    assert 'MIN_REST' in codes(h, a, own)
    assert h.lifecycle(a, 'submit', status=422)['error']['code'] == 'VALIDATION_FAILED'


@pytest.mark.parametrize('limit,breaks', [(11, True), (12, False)])
def test_the_hours_of_the_night_count_once_in_the_week_they_fall_in(h, limit, breaks):
    """Four hours before the week's midnight, eight after it: with four more in rota B the second week has twelve."""
    own = h.seed['people'][0]
    h.policy({'kind': 'max_hours', 'hours': limit, 'window': 'week'})
    a = h.shift(h.workspace('Rota A', *A), *LAST_NIGHT, people=[own])['workspace']
    assert 'MAX_HOURS' not in codes(h, a, own)
    h.publish(a)
    b = h.shift(h.workspace('Rota B', *B), '2026-10-14T08:00:00+02:00', '2026-10-14T12:00:00+02:00', people=[own], seed_restricted=True)['workspace']
    assert ('MAX_HOURS' in codes(h, b, own)) is breaks


def test_a_usual_assignee_booked_on_the_morning_after_is_left_out_and_named(h):
    """template_bookings ended at the rota's last midnight: it did not see a duty that only the last night's end meets."""
    own = h.seed['people'][0]
    series = nightly(h, people=[own], excluded_dates=[f'2026-10-{day:02}' for day in range(4, 10)])
    h.publish(h.shift(h.workspace('Rota B', *B), '2026-10-11T06:00:00+02:00', '2026-10-11T10:00:00+02:00', people=[own], service=1)['workspace'])
    w = h.workspace('Rota A', *A)
    saved = expand(h, w, series)
    [night] = h.detail(w)['shifts']
    assert night['occurrence_on'] == '2026-10-10' and night['participants'] == []
    assert [(r['person_id'], r['code']) for r in saved['template_skipped']] == [(own, 'TIME_OVERLAP')]


@pytest.mark.parametrize('duty,breaks', [(('2026-10-12T20:00:00+02:00', '2026-10-12T23:00:00+02:00'), True),
                                         (('2026-10-13T08:00:00+02:00', '2026-10-13T12:00:00+02:00'), False)])
def test_rest_after_a_run_of_nights_holds_into_the_next_rota(h, duty, breaks):
    """The run is in rota A, its last night the last of the rota; the next duty is in rota B, 36 or 48 hours later."""
    own = h.seed['people'][0]
    night = h.configure('assignment_types', {'name': 'Night', 'starts_on': '2020-01-01', 'definition': {'requirements': [{'minimum': 1}]}})['record']['id']
    h.policy({'kind': 'rest_after_duty_run', 'assignment_type_ids': [night], 'run_days': 2, 'hours': 48})
    a = h.shift(h.workspace('Rota A', *A), '2026-10-09T20:00:00+02:00', '2026-10-10T08:00:00+02:00', people=[own], typ=night)['workspace']
    h.publish(h.shift(a, *LAST_NIGHT, people=[own], typ=night)['workspace'])
    b = h.shift(h.workspace('Rota B', *B), *duty, people=[own], seed_restricted=True)['workspace']
    assert ('REST_AFTER_DUTY_RUN' in codes(h, b, own)) is breaks


def test_auto_schedule_fills_the_last_night_with_someone_rested(h):
    own, *others = h.seed['people']
    h.policy({'kind': 'min_rest', 'hours': 11})
    h.publish(h.shift(h.workspace('Rota B', *B), '2026-10-11T16:00:00+02:00', '2026-10-11T20:00:00+02:00', people=[own])['workspace'])
    w = h.shift(h.workspace('Rota A', *A), *LAST_NIGHT, people=[])['workspace']
    job = h.command('coordinator', 'job.create', {'workspace_id': w['id'], 'kind': 'generation'}, w['id'], w['revision'])['job']
    assert h.process_jobs(solver_workers=1)
    finished = h.get('coordinator', '/api/jobs/' + job['id'])['job']
    assert finished['status'] == 'succeeded' and finished['result']['validation']['valid'], finished
    chosen = [row['participant']['person_id'] for row in finished['result']['additions']]
    assert len(chosen) == 1 and chosen[0] in others


@pytest.mark.parametrize('limit,duty,filled', [
    ({'kind': 'max_hours', 'hours': 11, 'window': 'week'}, ('2026-10-14T08:00:00+02:00', '2026-10-14T12:00:00+02:00'), False),
    ({'kind': 'max_hours', 'hours': 12, 'window': 'week'}, ('2026-10-14T08:00:00+02:00', '2026-10-14T12:00:00+02:00'), True),
    ({'kind': 'min_rest', 'hours': 11}, ('2026-10-11T18:00:00+02:00', '2026-10-11T22:00:00+02:00'), False),
    ({'kind': 'min_rest', 'hours': 11}, ('2026-10-11T19:00:00+02:00', '2026-10-11T23:00:00+02:00'), True)],
    ids=['11 hours a week', '12 hours a week', '10 hours of rest', '11 hours of rest'])
def test_auto_schedule_in_the_next_rota_counts_the_last_night(h, limit, duty, filled):
    """Eight hours of the night fall in the next rota's week, and its rest begins at 08:00. Both schedulers, one person."""
    from copy import deepcopy
    from .test_cross_rota_scoped_rest_safety import alone, bounded_greedy, cp_sat, proposed
    own = h.seed['people'][0]
    h.policy(limit)
    h.publish(h.shift(h.workspace('Rota A', *A), *LAST_NIGHT, people=[own])['workspace'])
    data = alone(h.snapshot(h.shift(h.workspace('Rota B', *B), *duty, people=[])['workspace']), own)
    [place] = data['focus_ids']
    without_the_night = {**data, 'shifts': [row for row in data['shifts'] if row['id'] == place]}
    for scheduler in (cp_sat, bounded_greedy):
        assert proposed(scheduler(deepcopy(data), 5, deterministic=True)) == ({place} if filled else set()), scheduler.__module__
        assert proposed(scheduler(deepcopy(without_the_night), 5, deterministic=True)) == {place}


@pytest.fixture
def published_night(h):
    from .governance_support import identity
    identity(h, 'staff_two', ['staff'], h.seed['people'][1])
    w = h.shift(h.workspace('Rota A', *A), *LAST_NIGHT, people=[h.seed['people'][0]])['workspace']
    first = h.publish(w)['publication_id']
    h.publish(h.shift(h.workspace('Rota B', *B), '2026-10-14T08:00:00+02:00', '2026-10-14T12:00:00+02:00',
                      people=[h.seed['people'][1]])['workspace'])
    [night] = h.get('coordinator', f'/api/publications/{first}')['snapshot']['shifts']
    return first, night


def test_giving_the_last_night_away_changes_the_first_rota_only(h, published_night):
    from .governance_support import swap_automation, transition
    from .test_staff_swaps import offered
    first, night = published_night
    swap_automation(h, prepare=False, publish=False)
    row = offered(h, first, night['participants'][0]['id'], kind='give')
    row = transition(h, row, 'accept', 'staff_two')['swap']
    row = transition(h, row, 'confirm')['swap']
    prepared = transition(h, row, 'prepare', 'coordinator')
    change = prepared['workspace']
    assert prepared['validation']['valid'] and change['base_publication_id'] == first
    [moved] = h.detail(change)['shifts']
    assert [p['person_id'] for p in moved['participants']] == [h.seed['people'][1]] and moved['end'].startswith('2026-10-11T06')


def test_an_absence_and_a_cover_alert_for_the_last_night_belong_to_the_first_rota(h, published_night):
    import json
    from apps.api.db import transaction
    from apps.api.services.published_cover_alerts import current_duties
    first, night = published_night
    h.command('staff', 'request.create', {'kind': 'absence_report', 'publication_id': first,
        'assignment_id': night['participants'][0]['id'], 'reason': 'Synthetic report', 'category': 'sick'})
    [item] = [i for i in h.get('coordinator', '/api/home')['attention'] if i['key'] == 'absence_reported']
    assert item['count'] == 1 and first in json.dumps(item)
    with transaction(h.app.state.engine) as db:
        found = current_duties(db, h.seed['department_id'], {(first, night['id'])})
    assert [duty.publication_id for duty in found.values()] == [first]


def test_an_imported_and_a_moved_night_may_end_after_the_rota(h):
    from .test_operations import batch, csv_source, mappings
    w = h.workspace('Rota A', *A)
    source = batch(h, w, csv_source([['type', 'location', 'service', 'person', *LAST_NIGHT, 'false']]))
    w = h.command('coordinator', 'import.apply', {'workspace_id': w['id'], 'batch_id': source['id'], 'reason': REASON,
        'mappings': mappings(h, [h.seed['people'][0]])}, revision=w['revision'])['workspace']
    assert starts(h, w) == ['2026-10-10T18']
    other = h.shift(h.workspace('Rota C', '2026-10-18', '2026-10-25'), '2026-10-18T20:00:00+02:00', '2026-10-19T08:00:00+02:00')
    row, = h.detail(other['workspace'])['shifts']
    moved = h.command('coordinator', 'shift.update', {'workspace_id': other['workspace']['id'], 'shift_id': row['id'],
        'assignment_type_id': row['assignment_type_id'], 'location_id': row['location_id'], 'service_ids': row['service_ids'],
        'attributes': {}, 'participants': [], 'start': '2026-10-24T20:00:00+02:00', 'end': '2026-10-25T08:00:00+02:00'},
        revision=other['workspace']['revision'])['workspace']
    assert starts(h, moved) == ['2026-10-24T18']


def test_replacing_the_person_on_the_published_last_night_is_a_change_to_the_first_rota(h, published_night):
    first, night = published_night
    reply = h.command('coordinator', 'publication.change', {'kind': 'replace', 'shift_id': night['id'],
        'assignment_id': night['participants'][0]['id'], 'person_id': h.seed['people'][2], 'reason': REASON}, target=first)
    assert reply['workspace']['base_publication_id'] == first
    [changed] = h.detail(reply['workspace'])['shifts']
    assert [p['person_id'] for p in changed['participants']] == [h.seed['people'][2]]


@pytest.mark.parametrize('limit', ['rest after a night', 'rest before a day duty', 'no day duty after a night'])
@pytest.mark.parametrize('rotas', ['one', 'two', 'two, the later published first', 'replaced from the morning'])
def test_a_limit_that_names_duty_types_holds_over_the_boundary(h, limit, rotas):
    """A limit for all duties holds between two rotas (above). One that names the night, or the day duty, must do so too:
    the same two duties are refused within one rota, and nobody is safer for a border between them."""
    own = h.seed['people'][0]
    night, day = (h.configure('assignment_types', {'name': name, 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1}]}})['record']['id'] for name in ('Night', 'Day'))
    rule, scope, code = {
        'rest after a night': ({'kind': 'min_rest', 'hours': 11}, {'assignment_type_id': night}, 'MIN_REST'),
        'rest before a day duty': ({'kind': 'min_rest', 'hours': 11}, {'assignment_type_id': day}, 'MIN_REST'),
        'no day duty after a night': ({'kind': 'forbidden_transition', 'from_type_ids': [night], 'to_type_ids': [day]}, {}, 'FORBIDDEN_TRANSITION'),
    }[limit]
    h.policy(rule, scope)
    # The night ends at 08:00 on 11 Oct; four hours later the day duty begins.
    morning = ('2026-10-11T12:00:00+02:00', '2026-10-11T16:00:00+02:00')
    if rotas == 'one':
        w = h.shift(h.workspace('One rota', '2026-10-04', '2026-10-18'), *LAST_NIGHT, people=[own], typ=night)['workspace']
        w = h.shift(w, *morning, people=[own], typ=day, seed_restricted=True)['workspace']
    elif rotas == 'replaced from the morning':
        w = h.shift(h.workspace('Rota A', '2026-10-04', '2026-10-18'), *LAST_NIGHT, people=[own], typ=night)['workspace']
        w = h.command('coordinator', 'workspace.create', {'name': 'Rota B', 'starts_on': B[0], 'ends_on': B[1],
                                                          'replaces_publication_id': h.publish(w)['publication_id']})['workspace']
        w = h.shift(w, *morning, people=[own], typ=day, seed_restricted=True)['workspace']
    else:
        order = [('Rota A', A, LAST_NIGHT, night), ('Rota B', B, morning, day)]
        first, second = order if rotas == 'two' else order[::-1]
        h.publish(h.shift(h.workspace(first[0], *first[1]), *first[2], people=[own], typ=first[3])['workspace'])
        w = h.shift(h.workspace(second[0], *second[1]), *second[2], people=[own], typ=second[3], seed_restricted=True)['workspace']
    assert code in codes(h, w, own)
    assert h.lifecycle(w, 'submit', status=422)['error']['code'] == 'VALIDATION_FAILED'


def test_the_person_card_shows_a_drafts_last_night_until_it_ends(h):
    """On the morning after a rota's last day its last night still counts for today: published duties were read, drafts not."""
    from datetime import timedelta, timezone
    from packages.domain.time import now
    own, zone = h.seed['people'][0], timezone(timedelta(hours=2))
    today = now().astimezone(zone).date()
    yesterday = today - timedelta(days=1)
    h.shift(h.workspace('Rota that ended', str(today - timedelta(days=7)), str(today)),
            f'{yesterday}T20:00:00+02:00', f'{today}T08:00:00+02:00', people=[own])
    card = h.get('coordinator', f'/api/people/{own}/card')
    assert [(duty['start'][:13], duty['end'][:13]) for duty in card['today']] == [(f'{yesterday}T18', f'{today}T06')]


@pytest.mark.parametrize('ends,rows', [
    ('2026-10-11', [('2026-10-04', '2026-10-11', 4, 1), ('2026-10-11', '2026-10-12', 8, 0)]),  # the next week has a row of its own
    ('2026-10-10', [('2026-10-04', '2026-10-11', 12, 1)])], ids=['at the end of a week', 'within a week'])
def test_every_hour_of_the_last_night_is_in_a_week_and_in_a_month(h, ends, rows):
    """The report's total had 12 hours, its weeks and its months 4."""
    day = int(ends[-2:]) - 1
    w = h.shift(h.workspace('Rota', '2026-10-04', ends), f'2026-10-{day:02}T20:00:00+02:00', f'2026-10-{day + 1:02}T08:00:00+02:00',
                people=h.seed['people'][:1])['workspace']
    url = f"/api/reports/{h.publish(w)['publication_id']}"
    total = h.get('coordinator', url)['rows'][0]
    assert (total['scheduled_hours'], total['assignments']) == (12, 1)
    weeks, months = (h.get('coordinator', f'{url}?grouping={by}')['rows'] for by in ('week', 'month'))
    assert [(r['period_start'], r['period_end'], r['scheduled_hours'], r['assignments']) for r in weeks] == rows
    for period in (weeks, months):
        for key in ('scheduled_hours', 'assignments', 'reserved_hours', 'overtime_offered_hours', 'workload_credit'):
            assert sum(r[key] for r in period) == pytest.approx(total[key]), key


def test_a_month_that_begins_after_the_rota_has_its_hours_once_on_screen_and_in_the_file(h):
    """The night of 31 October: four hours in October, eight in November, all in the report of its own rota."""
    import csv
    import io
    own, other = h.seed['people'][:2]
    a = h.shift(h.workspace('Rota A', '2026-10-25', '2026-11-01'), '2026-10-31T20:00:00+02:00', '2026-11-01T08:00:00+02:00', people=[own])['workspace']
    first = f"/api/reports/{h.publish(a)['publication_id']}?grouping="
    b = h.shift(h.workspace('Rota B', '2026-11-01', '2026-11-08'), '2026-11-04T08:00:00+02:00', '2026-11-04T12:00:00+02:00', people=[other])['workspace']
    following = f"/api/reports/{h.publish(b)['publication_id']}?grouping="
    for grouping, begins in (('month', ['2026-10-25', '2026-11-01']), ('week', ['2026-10-25', '2026-11-01'])):
        rows = h.get('coordinator', first + grouping)['rows']
        assert [(r['person_id'], r['period_start'], r['scheduled_hours']) for r in rows] == [(own, begins[0], 4), (own, begins[1], 8)]
        assert {r['person_id'] for r in h.get('coordinator', following + grouping)['rows']} == {other}
        assert h.get('staff', first + grouping)['rows'] == rows
        text = h.client('coordinator').get(first + grouping + '&format=csv').text
        table = csv.DictReader(io.StringIO(text.split('\n', 1)[1]))  # the first line describes the file
        assert [(r['period_start'], float(r['scheduled_hours'])) for r in table] == list(zip(begins, (4, 8)))


def test_a_gap_after_midnight_of_the_last_night_is_not_outside_the_rota(h):
    """It is a gap in this rota's own duty. The weekly limit that reaches into the days after the rota still says so."""
    own = h.seed['people'][0]
    h.policy({'kind': 'minimum_cover', 'minimum': 2})
    h.policy({'kind': 'max_hours', 'hours': 7, 'window': 'week'})
    w = h.shift(h.workspace('Rota A', *A), *LAST_NIGHT, people=[own], seed_restricted=True)['workspace']
    check = h.detail(w)['workspace']['validation']
    marks = lambda code: {f['outside_rota'] for f in check['findings'] if f['code'] == code}
    assert marks('SCOPED_COVERAGE_GAP') == {False}
    assert marks('MAX_HOURS') == {True}
    causes = h.get('coordinator', f"/api/workspaces/{w['id']}/fix-list")['causes']
    evidence = [row for cause in causes for row in cause['evidence'] if row['code'] == 'SCOPED_COVERAGE_GAP']
    assert evidence and not any(row['outside_rota'] for row in evidence)


def test_overtime_offered_is_not_counted_in_the_hours_after_the_rota():
    """A long duty can run over the start of one more week. The offer ends with the rota, and no row goes below nothing."""
    from packages.domain.reports import METRIC_VERSION, workload, workload_breakdown
    person = 'synthetic'
    snapshot = {'metric_version': METRIC_VERSION, 'timezone': 'Etc/GMT-2', 'week_start': 6, 'input_revision': 1, 'availability_revision': 1,
                'workspace': {'starts_on': '2026-10-04', 'ends_on': '2026-10-10', 'status': 'published'}, 'people': {person: {'display_name': 'Synthetic'}},
                'overtime_offered_intervals': {person: [('2026-10-09T00:00:00+02:00', '2026-10-20T00:00:00+02:00')]},
                'shifts': [{'id': 'long', 'cancelled': False, 'type_snapshot': {'definition': {}}, 'participants': [
                    {'person_id': person, 'start': '2026-10-09T22:00:00+02:00', 'end': '2026-10-11T10:00:00+02:00'}]}]}
    total, weeks = workload(snapshot)['rows'][0], workload_breakdown(snapshot)['rows']
    assert (total['scheduled_hours'], total['overtime_offered_hours']) == (36, 24)
    assert [(r['period_start'], r['scheduled_hours'], r['overtime_offered_hours']) for r in weeks] == [('2026-10-04', 26, 24), ('2026-10-11', 10, 0)]


def test_the_person_card_shows_a_duty_of_36_hours_that_began_two_days_ago(h):
    """A rota that ended a day earlier than yesterday can still have a duty running, as a draft and once published."""
    from datetime import timedelta, timezone
    from packages.domain.time import now
    own, today = h.seed['people'][0], now().astimezone(timezone(timedelta(hours=2))).date()
    began, over = today - timedelta(days=2), today - timedelta(days=1)
    typ = h.configure('assignment_types', {'name': 'Long call', 'starts_on': '2020-01-01',
        'definition': {'maximum_duration_minutes': 2160, 'requirements': [{'minimum': 1}]}})['record']
    w = h.shift(h.workspace('Rota that ended', str(today - timedelta(days=8)), str(over)),
                f'{began}T23:00:00+02:00', f'{today}T11:00:00+02:00', people=[own], typ=typ['id'])['workspace']
    seen = lambda: [(duty['status'], duty['start'][:13]) for duty in h.get('coordinator', f'/api/people/{own}/card')['today']]
    assert seen() == [('draft', f'{began}T21')]
    h.publish(w)
    assert seen() == [('published', f'{began}T21')]
