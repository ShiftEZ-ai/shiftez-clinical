"""Several views and date ranges in one download (apps/web/src/schedule_export.ts bundles, schedule.ts day clipping), run
in Node from the compiled client: each page break chunk is clipped to the dates chosen, every day asked for is
accounted for (shown, or hidden by the view and why), and the ZIP's flat file list is numbered in the dialog's order
with its contents file first."""
import csv
import io

from .test_client_staff_states import node

# A view showing Monday to Friday (weekdays Monday 0 … Sunday 6).
WEEKDAYS = '[0,1,2,3,4]'


def test_chosen_dates_clip_each_week_chunk(client_modules):
    starts, first, last = node(client_modules, 'schedule.js',
                               "(()=>{const d=Array.from({length:31},(_,i)=>`2026-12-${String(i+1).padStart(2,'0')}`),"
                               "s=m.chunkStarts(d,'week',0),week=a=>Array.from({length:7},(_,i)=>new Date(Date.parse(a+'T12:00:00Z')+i*864e5).toISOString().slice(0,10));"
                               "return [s,m.clipDays(week(s[0]),['2026-12-01','2026-12-31']),m.clipDays(week(s.at(-1)),['2026-12-01','2026-12-31'])];})()")
    # Weeks start on Monday: 1 Dec 2026 is a Tuesday, so the first page is Tuesday to Sunday, the last Monday to Thursday.
    assert starts == ['2026-11-30', '2026-12-07', '2026-12-14', '2026-12-21', '2026-12-28']
    assert first == ['2026-12-01', '2026-12-02', '2026-12-03', '2026-12-04', '2026-12-05', '2026-12-06']
    assert last == ['2026-12-28', '2026-12-29', '2026-12-30', '2026-12-31']
    assert node(client_modules, 'schedule.js', "m.chunkStarts(['2026-12-30','2027-01-02'],'month',0)") == ['2026-12-01', '2027-01-01']
    assert node(client_modules, 'schedule.js', "m.clipDays(['2026-12-01'],null)") == ['2026-12-01']


def test_a_long_sessions_read_comes_in_pieces_kept_once(client_modules):
    pieces, whole, joined = node(client_modules, 'schedule.js',
        "(()=>{const w=(a,b,ids,people,inputs,availability)=>({starts_on:a,ends_on:b,timezone:'UTC',sources:[{id:'v1'}],shifts:ids.map(id=>({id})),"
        "coverage:ids.map(id=>({shift_id:id})),findings:[],events:[{id:'shared'},{id:a}],people,locations:{},services:{},summary:{blocking:1},"
        "current_input_revision:inputs,current_availability_revision:availability});"
        "const j=m.joinWindows([w('2026-10-05','2027-01-05',['s1','s2'],{p:{id:'p'}},2,3),w('2027-01-05','2027-02-02',['s2','s3'],{q:{id:'q'}},1,4)]);"
        "return [m.sessionPieces('2026-10-05','2027-02-02',92),m.sessionPieces('2026-10-05','2027-01-05',92),"
        "[j.starts_on,j.ends_on,j.sources.length,j.shifts.map(s=>s.id),j.coverage.length,Object.keys(j.people),'summary' in j,j.timezone,j.events.map(e=>e.id),j.current_input_revision,j.current_availability_revision]];})()")
    # 120 days: 92, then the rest; exactly 92 days is one read.
    assert pieces == [['2026-10-05', '2027-01-05'], ['2027-01-05', '2027-02-02']]
    assert whole == [['2026-10-05', '2027-01-05']]
    # A session across the cut, its coverage and the shared source are kept once; the counts of the pieces are not added.
    assert joined == ['2026-10-05', '2027-02-02', 1, ['s1', 's2', 's3'], 3, ['p', 'q'], False, 'UTC',
                      ['shared', '2026-10-05', '2027-01-05'], 2, 4]


def test_every_day_asked_is_accounted_for(client_modules):
    got = node(client_modules, 'schedule_export.js',
               f"(()=>{{const d=m.daysFrom('2026-12-01','2026-12-31'),s=m.shownDays(d,{WEEKDAYS});"
               f"return [d.length,s.length,m.dayAccount(d,s),m.dayAccount(d,d),m.shownDays(['2026-12-05'],{WEEKDAYS}),"
               f"m.datesLabel('2026-12-01','2026-12-31'),m.datesLabel('2026-12-28','2027-01-03'),m.monthAfter('2026-12-31'),"
               f"m.monthAfter('2026-01-15'),m.daysFrom('2026-01-01','2027-12-31').length];}})()")
    asked, shown, part, whole, weekend_only, label, across, january, february, capped = got
    assert (asked, shown) == (31, 23)  # eight Saturdays and Sundays in December 2026
    assert part == {'text': '23 of 31 days', 'why': 'Saturdays and Sundays hidden by this view'}
    assert whole == {'text': '31 days', 'why': ''}
    assert weekend_only == ['2026-12-05']  # a filter that would hide every day shows them, as the Schedule draws it
    assert label == 'Tue 1 Dec – Thu 31 Dec 2026'
    assert across == 'Mon 28 Dec 2026 – Sun 3 Jan 2027'
    assert january == ['2027-01-01', '2027-01-31'] and february == ['2026-02-01', '2026-02-28']
    assert capped == 367  # one past the 366-day limit, never a run-away list


def test_bundle_files_are_numbered_in_order_with_contents_first(client_modules):
    items = ("[{view:'Week',asked:m.daysFrom('2026-12-01','2026-12-06'),shown:m.daysFrom('2026-12-01','2026-12-06'),page:1,pages:2,draft:false,ext:'png'},"
             f"{{view:'Clinic: team',asked:m.daysFrom('2026-12-07','2026-12-13'),shown:m.shownDays(m.daysFrom('2026-12-07','2026-12-13'),{WEEKDAYS}),page:2,pages:2,draft:true,ext:'png'}},"
             "{view:'List',asked:m.daysFrom('2027-01-01','2027-01-31'),shown:m.daysFrom('2027-01-01','2027-01-31'),page:1,pages:1,draft:false,ext:'csv'}]")
    out = node(client_modules, 'schedule_export.js', f"(()=>{{const it={items};return [m.bundleFiles(it),m.bundleName('Department',it),m.bundleName('Department',[it[0]])];}})()")
    files, name, published = out
    assert files['names'] == ['01 Week · 1–6 Dec 2026 · page 1 of 2.png',
                              '02 Clinic- team · 7–13 Dec 2026 · page 2 of 2 (draft, not published).png',
                              '03 List · 1–31 Jan 2027.csv']
    assert files['contentsName'] == '00 Contents.csv'
    assert name == 'Department · 1 Dec 2026 – 31 Jan 2027 (includes draft).zip'
    assert published == 'Department · 1–6 Dec 2026.zip'
    assert files['contents'].startswith('﻿')
    rows = list(csv.reader(io.StringIO(files['contents'][1:])))
    assert rows[0] == ['File', 'View', 'Group', 'First day', 'Last day', 'Days shown', 'Days not shown', 'Page', 'Pages', 'Status']
    assert [r[0] for r in rows[1:]] == files['names']
    clinic = rows[2]
    assert clinic[1:5] == ['Clinic: team', '', '2026-12-07', '2026-12-13']
    assert clinic[5] == '2026-12-07 2026-12-08 2026-12-09 2026-12-10 2026-12-11'
    assert clinic[6] == '2026-12-12 2026-12-13 hidden by the view'
    assert clinic[7:] == ['2', '2', 'Draft, not published']
    assert rows[1][6] == '' and rows[3][9] == 'Published'


def test_numbers_widen_past_99_files(client_modules):
    out = node(client_modules, 'schedule_export.js',
               "(()=>{const one={view:'Week',asked:['2026-12-01'],shown:['2026-12-01'],page:1,pages:1,draft:false,ext:'png'},"
               "f=m.bundleFiles(Array(100).fill(one));return [f.names[0],f.names[99],f.contentsName];})()")
    assert out == ['001 Week · 1 Dec 2026 · page 1 of 1.png', '100 Week · 1 Dec 2026 · page 1 of 1.png', '000 Contents.csv']


def test_away_days_keep_the_range_and_nothing_else(client_modules):
    out = node(client_modules, 'schedule_export.js',
               "(()=>{const a=m.awayMap([{person_id:'p',first:'2026-11-28',last:'2026-12-02'},"
               "{person_id:'p',first:'2026-12-02',last:'2026-12-03'},"
               "{person_id:'q',first:'2027-01-01',last:'2027-01-05'}],['2026-12-03','2026-12-01','2026-12-02']);"
               "return [[...a.keys()],[...a.get('p')],m.awayMap([{person_id:'p',first:'2026-12-01',last:'2026-12-01'}],[]).size];})()")
    # Outside the days asked nothing is kept; inside, the day alone (a group image says Away, never the type).
    assert out == [['p'], ['2026-12-01', '2026-12-02', '2026-12-03'], 0]


def test_the_saved_toast_names_the_groups_with_no_one(client_modules):
    out = node(client_modules, 'schedule_export.js',
               "[m.groupsSaved(1,[]),m.groupsSaved(6,['Team one']),m.groupsSaved(6,['Team one','Team two']),"
               "m.groupsSaved(6,['Team one','Team two','Team three','Team four'])]")
    assert out == [{'text': '1 image saved in one file.', 'tone': 'success'},
                   {'text': '6 images saved. No one in Team one for these days.', 'tone': 'warning'},
                   {'text': '6 images saved. No one in Team one and Team two for these days.', 'tone': 'warning'},
                   {'text': '6 images saved. No one in Team one, Team two +2 for these days.', 'tone': 'warning'}]


def test_group_files_lead_with_the_group(client_modules):
    out = node(client_modules, 'schedule_export.js',
               "(()=>{const d=m.daysFrom('2026-12-07','2026-12-13'),it=[{view:'People',group:'Team one',asked:d,shown:d,page:1,pages:1,draft:false,ext:'png'},"
               "{view:'People',group:'Everyone else',asked:d,shown:d,page:1,pages:1,draft:false,ext:'png'}];return m.bundleFiles(it);})()")
    assert out['names'] == ['01 Team one · People · 7–13 Dec 2026 · page 1 of 1.png',
                            '02 Everyone else · People · 7–13 Dec 2026 · page 1 of 1.png']
    rows = list(csv.reader(io.StringIO(out['contents'][1:])))
    assert [r[1:3] for r in rows[1:]] == [['People', 'Team one'], ['People', 'Everyone else']]
