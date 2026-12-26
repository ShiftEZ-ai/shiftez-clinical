"""The Schedule's other layouts (apps/web/src/schedule_month.ts, _year.ts, _hours.ts, _coverage.ts, _compare.ts): what
stays on a day card, what a day of the year says, where hours fall, what a coverage cell adds up to, and what differs
between two drafts."""
import json

import pytest

from .test_client_autoschedule_live import CLICKS, FAKE_DOM, node
from .test_client_impact_and_drag import run_with_listeners
from .test_client_schedule_facts import gap, session, workspace


def test_a_full_day_keeps_its_trouble_and_says_how_much_is_left_out(client_modules):
    kept = run_with_listeners(client_modules, 'schedule_month.js',
                              "(()=>{const k=m.keepLines(input,4,l=>l.startsWith('!'));return [k.shown,k.hidden];})()",
                              ['a', 'b', 'c', '!d', 'e', '!f'])
    assert kept == [['a', '!d', '!f'], ['b', 'c', 'e']]
    assert run_with_listeners(client_modules, 'schedule_month.js',
                              "m.keepLines(input,4,()=>false).hidden", ['a', 'b', 'c', 'd']) == []


def test_a_month_starts_on_the_chosen_weekday_and_steps_over_hidden_ones(client_modules):
    # 1 March 2027 is a Monday; a week that starts on Sunday (6) leaves one blank before it.
    week = [f'2027-03-{d:02}' for d in range(1, 8)]
    got = run_with_listeners(client_modules, 'schedule_month.js', 'm.monthCells(input,6)', week)
    assert got['heads'][0] == '2027-03-07' and got['cells'][:2] == [None, '2027-03-01'] and len(got['cells']) == 14
    working = run_with_listeners(client_modules, 'schedule_month.js', 'm.monthCells(input,0)', week[:5])
    assert working['cells'] == week[:5]


def test_own_published_duty_notice_words_are_shared_by_week_month_and_day(client_modules):
    # Week, Month and Day all call the same client helper, so an approved leave and a weekly conflict cannot drift.
    got = run_with_listeners(client_modules, 'planner_week.js',
                             "input.map(x=>m.ownDutyNotice(x.s,'p1',true))",
                             [{'s': {'participants': [{'person_id': 'p1'}], 'double_booking_conflicts': [
                                 {'code': 'UNAVAILABLE', 'person_id': 'p1'}], 'approvedLeaveFor': 'p1'}},
                              {'s': {'participants': [{'person_id': 'p1'}], 'double_booking_conflicts': [
                                 {'code': 'UNAVAILABLE', 'person_id': 'p1'}]}},
                              {'s': {'participants': [{'person_id': 'p2'}], 'double_booking_conflicts': [
                                 {'code': 'UNAVAILABLE', 'person_id': 'p2'}]}}])
    assert got == ['Leave approved', 'Your duty overlaps unavailability', '']


@pytest.mark.parametrize(('entry', 'show', 'unchecked', 'said'), [
    ({'errors': 5, 'sessions_to_fix': 2}, 'fix', False, ['bad', 2, '2 to fix']),
    ({'errors': 5}, 'fix', False, ['bad', 3, '3 to fix']),  # an older server counts findings, never more than sessions
    ({'errors': 1, 'sessions_to_fix': 0}, 'fix', False, ['bad', 0, '1 must fix']),  # of the day, on no session
    ({'errors': 0}, 'fix', False, ['ok', 0, 'nothing to fix']),
    ({'errors': 0}, 'fix', True, ['unchecked', 0, 'not checked yet']),
    ({'errors': 0, 'places_needed': 4, 'places_filled': 3}, 'fill', False, ['short', 1, '3 of 4 places filled']),
    ({'errors': 0, 'places_needed': 4, 'places_filled': 4}, 'fill', False, ['ok', 0, '4 of 4 places filled']),
])
def test_a_day_of_the_year_answers_one_question(client_modules, entry, show, unchecked, said):
    got = run_with_listeners(client_modules, 'schedule_year.js',
                             '(()=>{const d=m.yearDay([input.entry],input.show,0,input.unchecked);return [d.tone,d.count,d.words];})()',
                             {'entry': {'source': 'r', 'sessions': 3, 'warnings': 0, **entry}, 'show': show, 'unchecked': unchecked})
    assert got == said


AWAY = {'errors': 0, 'sessions_to_fix': 0, 'places_needed': 3, 'places_filled': 3, 'people_on': 4,
        'away': {'people': 1, 'sessions': 2, 'to_fix': 2, 'places_filled': 2, 'people_on': 2}}


@pytest.mark.parametrize(('entry', 'show', 'said'), [
    # The numbers of a published day are those of the check it was published with: they never say that all is well.
    ({'errors': 0}, 'fix', ['published', 0, '']),
    ({'errors': 0, 'places_needed': 4, 'places_filled': 4}, 'fill', ['published', 0, '4 of 4 places filled when published']),
    ({'errors': 0}, 'fill', ['published', 0, '3 sessions']),
    ({'errors': 2, 'sessions_to_fix': 1}, 'fix', ['bad', 1, '1 to fix']),
    ({'errors': 0, 'places_needed': 4, 'places_filled': 3}, 'fill', ['short', 1, '3 of 4 places filled']),
    # Who is away since adds what is wrong, and never takes anything off.
    (AWAY, 'fix', ['bad', 2, '1 away, 2 to fix']),
    (AWAY, 'fill', ['short', 1, '1 away, 2 of 3 places filled']),
    ({**AWAY, 'sessions_to_fix': 1, 'away': {**AWAY['away'], 'to_fix': 0}}, 'fix', ['bad', 1, '1 away, 1 to fix']),
    # Somebody spare was on: every place is still filled, and still nobody says that it is fine.
    ({**AWAY, 'away': {**AWAY['away'], 'places_filled': 3}}, 'fill', ['published', 0, '1 away, 3 of 3 places filled']),
])
def test_a_published_day_says_what_is_wrong_and_never_that_all_is_well(client_modules, entry, show, said):
    got = run_with_listeners(client_modules, 'schedule_year.js',
                             '(()=>{const d=m.yearDay([input.entry],input.show,0,false,true);return [d.tone,d.count,d.words];})()',
                             {'entry': {'source': 'r', 'sessions': 3, 'warnings': 0, **entry}, 'show': show})
    assert got == said


def test_every_view_of_the_day_numbers_says_who_is_away(client_modules):
    """The day's words and tone (both looks), the day's panel, and what the page counts as needing attention."""
    entry = {'source': 'p', 'sessions': 3, 'warnings': 0, 'issue': None, **AWAY}
    data = {'sources': [{'id': 'p', 'kind': 'published', 'name': 'October rota', 'starts_on': '2026-10-01', 'ends_on': '2026-11-01'}],
            'days': {'2026-10-05': [entry]}}
    got = node(client_modules, 'schedule_year.js', FAKE_DOM + CLICKS + 'const input=' + json.dumps({'data': data, 'schedule': (client_modules / 'schedule.js').as_uri()}) + """;
      const s=await import(input.schedule);
      const e=input.data.days['2026-10-05'][0],source=input.data.sources[0],text=checks=>{const l=m.daySummary(input.data,'2026-10-05',{drafts:[],zone:'UTC',checks,open(){}});
        return l.map(n=>n.textContent).join(' | ');};
      console.log(JSON.stringify([s.describeDayEntry(e,source),s.dayTone([e],new Map([['p',source]])),s.openPlacesOf(e),
        text(true).includes('3 sessions · 1 away · 1 open place'),text(false).includes('away')]));""")
    assert got == ['October rota, published, 3 sessions, 1 away, 1 open place', 'err', 1, True, False]


def test_a_draft_day_never_adds_what_it_replaces(client_modules):
    data = {'sources': [{'id': 'p', 'kind': 'published', 'starts_on': '2027-03-01', 'ends_on': '2027-04-01'},
                        {'id': 'd', 'kind': 'draft', 'starts_on': '2027-03-08', 'ends_on': '2027-03-15'}]}
    said = "['2027-03-07','2027-03-08','2027-03-15'].map(d=>m.counted(input,d,[{source:'p'},{source:'d'}],'d').length)"
    assert run_with_listeners(client_modules, 'schedule_year.js', said, data) == [2, 1, 2]


def test_the_next_rota_starts_in_the_first_month_nobody_has_planned(client_modules):
    months = [f'2027-{n:02}' for n in range(1, 13)]
    assert run_with_listeners(client_modules, 'schedule_year.js',
                              "m.nextToPlan(input,x=>x==='2027-03'||x==='2027-04','2027-03-10')", months) == '2027-05'
    assert run_with_listeners(client_modules, 'schedule_year.js', "m.nextToPlan(input,()=>true,'2027-03-10')", months) == ''


def test_hours_fit_the_day_and_night_work_keeps_its_scale(client_modules):
    axis = '(()=>{const a=m.hourAxis(input);return [a.from,a.to,a.at(a.from),a.at(a.to)];})()'
    assert run_with_listeners(client_modules, 'schedule_hours.js', axis, [[540, 780]]) == [480, 840, 0, 100]
    # Mostly night work: an hour at night is as wide as an hour by day.
    wide = '(()=>{const a=m.hourAxis(input),w=t=>+(a.at(t+60)-a.at(t)).toFixed(3);return [w(600),w(1500)];})()'
    day, night = run_with_listeners(client_modules, 'schedule_hours.js', wide, [[480, 960], [1320, 1920], [0, 360]])
    assert day == night
    # The view's own hours are kept as they are.
    assert run_with_listeners(client_modules, 'schedule_hours.js', 'input.map(w=>{const a=m.hourAxis([[540,780]],w);return [a.from,a.to];})',
                              [{'start': '07:00', 'end': '10:00'}, {'start': '20:00', 'end': '08:00'}]) == [[420, 600], [1200, 1920]]
    # One night beside the day's work, or a long evening: the empty night is drawn shorter so the day keeps its room.
    for spans in ([[480, 960], [1020, 1560]], [[0, 360], [480, 960], [540, 780], [1200, 1800]]):
        day, night = run_with_listeners(client_modules, 'schedule_hours.js', wide, spans)
        assert night < day


def test_a_value_without_its_own_icon_is_told_apart_by_its_initials(client_modules):
    words = ['Heart failure', 'Room 12', 'Kidney', 'Early day clinic north', '']
    assert run_with_listeners(client_modules, 'schedule_layouts.js', 'input.map(m.shortMark)', words) == ['HF', 'R12', 'Ki', 'EDC', '']


def test_people_away_are_counted_once_a_day_and_only_when_leave_stops_duties(client_modules):
    leave = [{'person_id': 'a', 'start': '2027-03-08T00:00:00Z', 'end': '2027-03-10T00:00:00Z', 'counts_as_unavailable': True},
             {'person_id': 'a', 'start': '2027-03-09T08:00:00Z', 'end': '2027-03-09T12:00:00Z'},
             {'person_id': 'b', 'start': '2027-03-09T00:00:00Z', 'end': '2027-03-10T00:00:00Z'},
             {'person_id': 'c', 'start': '2027-03-09T00:00:00Z', 'end': '2027-03-10T00:00:00Z', 'counts_as_unavailable': False},
             {'person_id': 'd', 'start': '2027-03-09T00:00:00Z', 'end': '2027-03-10T00:00:00Z', 'retracted': True}]
    assert run_with_listeners(client_modules, 'schedule_layouts.js', "[...m.awayByDay(input,'UTC')]", leave) == [['2027-03-08', 1], ['2027-03-09', 2]]


def test_sessions_at_the_same_time_never_cover_each_other(client_modules):
    items = [{'from': 480, 'to': 720}, {'from': 540, 'to': 780}, {'from': 720, 'to': 900}]
    assert run_with_listeners(client_modules, 'schedule_hours.js', 'm.packLanes(input).map(l=>l.map(x=>x.from))', items) == [[480, 720], [540]]


def test_a_coverage_cell_never_hides_a_gap(client_modules):
    data = workspace([session('extra', ['p1', 'p2']), session('open'), session('lead', ['p3']), session('fine', ['p4']), session('rest', ['p5'])],
                     [{'code': 'LEAD_GAP', 'message': 'No lead', 'severity': 'error', 'shift_id': 'lead'},
                      {'code': 'REST_SHORT', 'message': 'Rest is 3 h short', 'severity': 'error', 'shift_id': 'rest', 'person_id': 'p5'}],
                     [gap('extra', 1, 1) | {'available_eligible': 2, 'scheduled': 2}, gap('open', 1, 0), gap('lead', 1, 1), gap('fine', 1, 1), gap('rest', 1, 1)])

    def cell(*which):
        got = run_with_listeners(client_modules, 'schedule_coverage.js',
                                 "(()=>{const s=input.data.shifts.filter(x=>input.which.includes(x.id)),c=m.coverSum({data:input.data,zone:'UTC'},s);return [c.tone,c.open,c.words.join(' · ')];})()",
                                 {'data': data, 'which': which})
        return got
    # One session's extra person does not fill the other's open place.
    assert cell('extra', 'open') == ['short', 1, '1 open']
    assert cell('lead') == ['bad', 0, 'Role gap']
    assert cell('fine') == ['ok', 0, '']
    assert cell('rest') == ['bad', 0, 'To fix']
    # More than one problem in a cell: all of them, in the order every layout names them.
    assert cell('lead', 'open') == ['bad', 1, 'Role gap · 1 open']
    assert cell('rest', 'open', 'lead') == ['bad', 1, 'Role gap · 1 open · To fix']
    assert cell('extra')[0] == 'over'


def test_each_draft_marks_only_the_people_it_alone_has(client_modules):
    mine = [session('a', ['p1', 'p2']), session('b', ['p3'])]
    other = [session('a', ['p1', 'p9']), session('b', ['p3']), session('new', ['p4'], start='2027-03-02T08:00:00Z', end='2027-03-02T12:00:00Z')]
    got = run_with_listeners(client_modules, 'schedule_compare.js',
                             "(()=>{const c=m.compareDrafts(input[0],input[1],s=>s.start.slice(0,10)),l=x=>[...x].map(([k,v])=>[k,[...v.people],v.only]);"
                             "return [l(c.mine),l(c.other),c.count(),c.count(d=>d==='2027-03-01')];})()", [mine, other])
    assert got == [[['a', ['p2'], False]], [['a', ['p9'], False], ['new', ['p4'], True]], 2, 1]


def test_one_draft_over_the_other_adds_the_other_ones_people_and_sessions(client_modules):
    tuesday = {'start': '2027-03-02T08:00:00Z', 'end': '2027-03-02T12:00:00Z'}
    mine = [session('a', ['p1', 'p2']), session('b', ['p3']), session('late', ['p5'], **tuesday)]
    other = [session('a', ['p1', 'p9']), session('b', ['p3']), session('new', ['p4'], **tuesday),
             session('late', ['p5'], start='2027-03-02T13:00:00Z', end='2027-03-02T17:00:00Z')]
    got = run_with_listeners(client_modules, 'schedule_compare.js',
                             "(()=>{const [a,b]=input,o=m.overlaid(a,b,m.compareDrafts(a,b,s=>s.start.slice(0,10)));"
                             "return [o.sessions.map(s=>[s.id,s.start.slice(11,13),s.participants.map(p=>p.person_id)]),"
                             "Object.fromEntries([...o.marks].map(([k,v])=>[k,[[...v.people],[...(v.joined||[])],v.only]])),"
                             "a[0].participants.length];})()", [mine, other])
    # A session at another time is drawn at both; the drafts themselves are left as they were.
    assert sorted(got[0]) == sorted([['a', '08', ['p1', 'p2', 'p9']], ['b', '08', ['p3']], ['late', '08', ['p5']],
                                     ['other:late', '13', ['p5']], ['new', '08', ['p4']]])
    assert got[1] == {'a': [['p2'], ['p9'], False], 'late': [[], [], False], 'other:late': [[], ['p5'], False],
                      'new': [[], ['p4'], True]}
    assert got[2] == 2


def test_a_day_names_a_double_booking_the_check_has_no_finding_for(client_modules):
    twice = [{'code': 'TIME_OVERLAP', 'person_id': 'p1', 'person_name': 'Person One'}]
    data = workspace([session('a', ['p1'], double_booking_conflicts=twice), session('b', ['p2'])], [], [gap('a', 1, 1), gap('b', 1, 1)])
    said = run_with_listeners(client_modules, 'schedule_dress.js', """(()=>{
      const b={data:input,zone:'UTC',hooks:{},name:p=>p,fullName:p=>p,duty:()=>({name:'Early'})};
      return [m.dayIssues(b,input.shifts).map(x=>[x.severity,x.words,x.shift]),m.dayIssues(b,input.shifts.slice(1)).length];})()""", data)
    assert said == [[['error', 'p1 in two places', 'a']], 0]
