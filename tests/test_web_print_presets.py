"""Print presets ⇄ settings (apps/web/src/print_presets.ts) and the page plan (schedule_export.ts `plan`), run in Node
from the compiled client: stored settings come back complete and valid, a dialog opens with the saved view's last
print, else the session's, else the defaults (personal → department → Standard), and rows go to pages with repeated
headers, kept groups and group breaks."""
import csv
import io
import json
from pathlib import Path
import shutil
import subprocess

import pytest

from packages.contracts import schemas as contract

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope='module')
def run(client_modules):
    node = shutil.which('node')
    folder = client_modules

    def call(body, payload=None):
        script = (f"const p=await import({json.dumps((folder / 'print_presets.js').as_uri())});"
                  f"const x=await import({json.dumps((folder / 'schedule_export.js').as_uri())});"
                  f"const input=JSON.parse(process.argv[1]);const out=(()=>{{{body}}})();console.log(JSON.stringify(out));")
        out = subprocess.run([node, '--input-type=module', '-e', script, json.dumps(payload)],
                             capture_output=True, text=True, check=True, timeout=30)
        return json.loads(out.stdout)
    return call


def test_stored_settings_come_back_complete_and_valid(run):
    out = run('return p.normalise(input);', {'paper': 'a3', 'scale': 'custom', 'scale_percent': 300, 'margins': 'huge',
                                            'include': ['signature', 'bogus', 'title'], 'view_id': ''})
    assert out['paper'] == 'a3' and out['margins'] == 'normal'  # unknown values fall back to Standard's
    assert out['scale_percent'] == 200                          # custom zoom kept within 25–200
    assert out['include'] == ['title', 'signature']             # known only, in the dialog's order
    assert out['view_id'] is None and out['schema_version'] == 1
    assert run('return p.normalise({scale:"fit_page",scale_percent:80}).scale_percent;') is None
    standard = run('return p.normalise(null);')
    assert standard == run('return p.STANDARD;')


def test_every_built_in_is_valid_and_same_print_ignores_order(run):
    assert run('return p.BUILT_INS.every(b=>p.samePrint(b.print,p.normalise(b.print)));')
    assert run('return p.samePrint({...p.STANDARD,include:["key","title"]},{...p.STANDARD,include:["title","key"]});')
    assert not run('return p.samePrint(p.STANDARD,{...p.STANDARD,colour:"greyscale"});')


def test_defaults_resolve_personal_then_department_then_standard(run):
    views = [{'id': 'a', 'revision': 1, 'name': 'A', 'definition': {'print': {'paper': 'a3'}}},
             {'id': 'b', 'revision': 1, 'name': 'B', 'definition': {'print': {'paper': 'legal'}}}]
    pick = 'const s=p.startingPreset(input.views,input.defaults);return [s.id,s.print.paper];'
    assert run(pick, {'views': views, 'defaults': {'personal_set': True, 'personal_view_id': 'b', 'department_set': True,
                                                   'department_view_id': 'a'}}) == ['b', 'legal']
    assert run(pick, {'views': views, 'defaults': {'department_set': True, 'department_view_id': 'a'}}) == ['a', 'a3']
    # Set to null: Standard chosen explicitly, before the department's choice.
    assert run(pick, {'views': views, 'defaults': {'personal_set': True, 'personal_view_id': None, 'department_set': True,
                                                   'department_view_id': 'a'}}) == ['builtin:standard', 'a4']
    # A default no longer visible follows the next level.
    assert run(pick, {'views': views, 'defaults': {'personal_set': True, 'personal_view_id': 'gone'}}) == ['builtin:standard', 'a4']
    # A person keeps one default per screen size: a phone starts with the phone's, a desktop with the desktop's.
    sized = {'personal_set': True, 'personal_view_id': 'b', 'phone_set': True, 'phone_view_id': 'a'}
    assert run(pick, {'views': views, 'defaults': sized}) == ['b', 'legal']
    on_phone = 'globalThis.matchMedia=()=>({matches:true,addEventListener(){},removeEventListener(){}});' + pick
    assert run(on_phone, {'views': views, 'defaults': sized}) == ['a', 'a3']
    assert run(on_phone, {'views': views, 'defaults': {**sized, 'phone_set': False, 'department_set': True,
                                                        'department_view_id': 'b'}}) == ['b', 'legal']


def test_groups_are_kept_for_images_only_and_compared(run):
    out = run('return [p.normalise({format:"png",groups:{view_ids:["a","a","b",""],everyone_else:true}}).groups,'
              'p.normalise({format:"print",groups:{view_ids:["a"]}}).groups,'
              'p.normalise({format:"png",groups:{view_ids:[],everyone_else:false}}).groups,'
              'p.normalise({format:"png",groups:{view_ids:Array.from({length:24},(_,i)=>"v"+i),everyone_else:true}}).groups,'
              'p.normalise({format:"png"}).groups,p.STANDARD.groups];')
    assert out == [{'view_ids': ['a', 'b'], 'everyone_else': True}, None, {'view_ids': [], 'everyone_else': False}, None, None, None]
    assert run('return p.samePrint({format:"png",groups:{view_ids:["a"]}},{format:"png",groups:{view_ids:["a"],everyone_else:false}});')
    assert not run('return p.samePrint({format:"png",groups:{view_ids:["a","b"]}},{format:"png",groups:{view_ids:["b","a"]}});')
    assert not run('return p.samePrint({format:"png"},{format:"png",groups:{view_ids:[]}});')
    assert run('return x.MAX_SETS;') == contract.PRINT_SETS_LIMIT


PLAN = 'return x.plan(input.m,input.budget,input.repeat,i=>input.breaks.includes(i));'


def test_a_saved_view_print_comes_before_the_session_and_the_defaults(run):
    opening = 'const o=p.openingPrint(input.kept,input.last);return o&&[o.id,o.print.paper,o.print.colour];'
    session = {'id': 'mine', 'print': {'paper': 'legal'}}
    # The settings last used from the view on screen win over this session's.
    assert run(opening, {'kept': {'paper': 'a3', 'colour': 'greyscale'}, 'last': session}) == ['mine', 'a3', 'greyscale']
    # Settings equal to a built-in name it, so the dialog does not call them changed.
    notice = run('return p.BUILT_INS[1].print;')
    assert run(opening, {'kept': notice, 'last': session})[0] == 'builtin:notice'
    assert run(opening, {'kept': {'paper': 'a3'}, 'last': None})[0] == 'builtin:standard'
    # No settings kept on the view: this session's, else nothing, so the personal and department defaults apply.
    assert run(opening, {'kept': None, 'last': session}) == ['mine', 'legal', None]
    assert run(opening, {'kept': None, 'last': None}) is None


def test_fit_on_one_page_shrinks_until_the_drawn_height_fits(run):
    # Measured 1 Nov 2026 UTC (Month compact, A4 landscape): 765.75 px unzoomed, 627.5 px room, but drawn at 0.8195 the
    # body was 645.7 px: zoomed text wraps and rounds differently, so unzoomed height × zoom undermeasures.
    drawn = 'k=>k>=0.8?765.75*k+18.2:765.75*k+9'
    out = run(f'const tried=[];const z=x.fitZoom(0.819458,627.5,k=>{{tried.push(k);return ({drawn})(k);}});return {{z,tried}};')
    assert len(out['tried']) == 2 and out['tried'][0] == 0.819458   # measured, shrunk by the overflow, measured again
    assert 765.75 * out['z'] + 9 <= 627.5 and out['z'] > 0.79      # the drawn height fits, barely smaller
    assert run('return x.fitZoom(0.5,627.5,k=>600);') == 0.5        # fits already: drawn once, unchanged
    # A height that never fits stops after a few tries; the page plan then moves the rest to a next page.
    assert run('let n=0;x.fitZoom(1,100,k=>{n++;return 1000;});return n;') == 4


def plan(run, kinds, heights, budget, repeat=True, breaks=(), pre=0, post=0, cuts=None, after=True):
    return run(PLAN, {'m': {'units': [{'kind': k} for k in kinds], 'heights': heights, 'pre': pre, 'post': post,
                            'after': after, 'cuts': cuts or {}},
                      'budget': {'first': budget[0], 'next': budget[1]}, 'repeat': repeat, 'breaks': list(breaks)})


def test_rows_fill_pages_without_splitting_and_headers_repeat(run):
    pages = plan(run, ['head', 'row', 'row', 'row', 'row'], [10, 40, 40, 40, 40], (100, 100))
    assert [p['rows'] for p in pages] == [[1, 2], [3, 4]]       # 10 + 40 + 40 fits; the next row moves whole
    assert [p['first'] for p in pages] == [True, False]


def test_a_group_header_stays_with_its_first_row_and_is_carried(run):
    kinds = ['head', 'group', 'row', 'row', 'group', 'row', 'row']
    pages = plan(run, kinds, [10, 10, 30, 30, 10, 30, 30], (100, 100))
    # The second group's header would end page 1 alone: it opens page 2 with its first row.
    assert pages[0]['rows'] == [1, 2, 3] and pages[1]['rows'][0] == 4
    pages = plan(run, ['head', 'group', 'row', 'row', 'row'], [10, 10, 40, 40, 40], (100, 100))
    assert pages[1]['carry'] == 1                               # "continued" above its rows on the next page


def test_page_break_per_group_and_trailing_key(run):
    kinds = ['head', 'group', 'row', 'group', 'row']
    pages = plan(run, kinds, [10, 10, 10, 10, 10], (1000, 1000), breaks=[3])
    assert [p['rows'] for p in pages] == [[1, 2], [3, 4]]
    # The key after the rows gets its own page only when it does not fit under them.
    assert len(plan(run, ['head', 'row'], [10, 80], (100, 100), post=20)) == 2
    assert len(plan(run, ['head', 'row'], [10, 60], (100, 100), post=20)) == 1
    # Only padding after the rows (nothing drawn there): never a page of its own.
    assert len(plan(run, ['head', 'row'], [10, 80], (100, 100), post=20, after=False)) == 1
    # The last row moves to a next page to keep what follows it, rather than leave it a page with no rows.
    pages = plan(run, ['head', 'row', 'row'], [10, 40, 40], (100, 100), post=20)
    assert [p['rows'] for p in pages] == [[1], [2]]


def piece(top, bottom, ok=True, carry=0):
    return {'top': top, 'bottom': bottom, 'ok': ok, 'carry': carry}


# A team taller than a page: its supervisor's line (a page never ends after it alone), then three trainees beneath it.
TEAM = [piece(0, 20, ok=False), piece(20, 40, carry=20), piece(40, 60, carry=20), piece(60, 80, carry=20)]
SLICE = 'return x.sliceRow(input.r,input.from,input.room,input.force);'


def test_a_row_taller_than_a_page_is_cut_on_whole_units_and_repeats_the_supervisor(run):
    row = {'pad': 0, 'min': 10, 'cells': [TEAM, [piece(0, 30)]]}
    cut = lambda start, room, force=False: run(SLICE, {'r': row, 'from': start, 'room': room, 'force': force})
    # Each day to its last whole unit in the room; the row is as tall as its tallest day.
    assert cut([0, 0], 50) == {'to': [2, 1], 'height': 40}
    # The next part starts at the second trainee under the supervisor's line again (its 20 px), the other day done.
    assert cut([2, 1], 50) == {'to': [3, 1], 'height': 40}
    # The supervisor's line fits but never ends a page alone: nothing moves here, so the row waits for a page.
    assert cut([0, 0], 25) is None
    # On an empty page the first whole unit moves anyway (the supervisor with a trainee): it is never shrunk.
    assert cut([0, 0], 25, force=True) == {'to': [2, 1], 'height': 40}


def tall(n, size=30):
    return {'pad': 0, 'min': 0, 'cells': [[piece(k * size, (k + 1) * size) for k in range(n)]]}


def test_a_row_taller_than_a_page_continues_on_the_next_pages(run):
    pages = plan(run, ['head', 'row'], [10, 300], (100, 100), cuts={1: tall(10)})
    assert [p['rows'] for p in pages] == [[1]] * 4
    assert [p['parts']['1'] for p in pages] == [{'from': [0], 'to': [3]}, {'from': [3], 'to': [6]},
                                                {'from': [6], 'to': [9]}, {'from': [9], 'to': [10]}]
    # A row tall only by its head (no cuts) still moves whole, as before.
    assert 'parts' not in plan(run, ['head', 'row'], [10, 300], (100, 100))[0]
    # A last part that fills its page leaves a unit to the next page, so what follows the rows never stands alone.
    for after in (True, False):
        pages = plan(run, ['head', 'row'], [10, 270], (100, 100), post=10, cuts={1: tall(9)}, after=after)
        assert [p['parts']['1'] for p in pages] == [{'from': [0], 'to': [3]}, {'from': [3], 'to': [6]},
                                                    {'from': [6], 'to': [8]}, {'from': [8], 'to': [9]}]
        assert all(p['rows'] for p in pages) and not any(p.get('postOnly') for p in pages)


def test_a_cut_row_fills_the_page_left_and_carries_its_group(run):
    pages = plan(run, ['head', 'group', 'row', 'row'], [10, 10, 40, 300], (100, 100), cuts={3: tall(10)})
    assert pages[0]['rows'] == [1, 2, 3] and pages[0]['parts']['3'] == {'from': [0], 'to': [1]}
    assert pages[1]['carry'] == 1 and pages[1]['parts']['3'] == {'from': [1], 'to': [3]}
    # No room left for a whole unit: the row opens the next page, and a group header left alone goes with it.
    pages = plan(run, ['head', 'row', 'group', 'row'], [10, 75, 10, 300], (100, 100), cuts={3: tall(10)})
    assert pages[0]['rows'] == [1] and pages[1]['rows'][:2] == [2, 3]
    pages = plan(run, ['head', 'row', 'row'], [10, 85, 300], (100, 100), cuts={2: tall(10)})
    assert pages[0]['rows'] == [1] and pages[1]['parts']['2']['from'] == [0]


def test_page_box_sizes(run):
    assert run('return x.pageBox({paper:"a4",orientation:"landscape",margins:"normal"});') == \
        {'pw': 297, 'ph': 210, 'm': 12, 'width': 1031, 'height': 702}
    assert run('return x.pageBox({paper:"legal",orientation:"portrait",margins:"narrow"}).ph;') == 355.6


def test_image_pixels_follow_paper_and_quality_not_the_screen(run):
    # A page's PNG size is its paper in millimetres at the chosen dpi (the screen's pixel density plays no part).
    assert run('return x.pagePixels({paper:"a4",orientation:"landscape"},300);') == {'width': 3508, 'height': 2480}
    assert run('return x.pagePixels({paper:"a3",orientation:"portrait"},200);') == {'width': 2339, 'height': 3307}
    assert run('return x.pagePixels({paper:"a4",orientation:"portrait"},96);') == {'width': 794, 'height': 1123}


def test_image_quality_is_a_preset_setting_with_the_generated_default(run):
    # An older preset (no field) and an explicit default read and compare the same: the default is stored absent.
    assert run('const o=p.normalise({paper:"a3"});return [o.image_dpi,p.dpiOf(o)];') == [None, contract.PRINT_IMAGE_DPI_DEFAULT]
    explicit = {'image_dpi': contract.PRINT_IMAGE_DPI_DEFAULT}
    assert run('return p.normalise(input).image_dpi;', explicit) is None
    assert run('return p.samePrint(p.STANDARD,{...p.STANDARD,...input});', explicit)
    # Every other generated quality is kept, differs from the preset and survives a stored round trip.
    for dpi in (int(k) for k in contract.PRINT_IMAGE_DPI if int(k) != contract.PRINT_IMAGE_DPI_DEFAULT):
        out = run('const o=p.normalise(JSON.parse(JSON.stringify(p.normalise(input))));'
                  'return [o.image_dpi,p.dpiOf(o),p.samePrint(p.STANDARD,o)];', {'image_dpi': dpi})
        assert out == [dpi, dpi, False]
    # An unknown quality falls back to the default (as the contract refuses it).
    assert run('return p.normalise({image_dpi:72}).image_dpi;') is None
    assert run('return p.BUILT_INS.map(b=>b.print.image_dpi);') == [None] * 5


@pytest.mark.parametrize('stored', [True, False, None, 'line'])
def test_a_stored_long_names_choice_is_read_and_ignored(run, stored):
    """DL-014 reviewed: the Long names choice is retired. A preset saved with it reads without
    error as the same options as one without, compares equal (never "changed"), and is never written back."""
    preset = {'paper': 'a3', 'orientation': 'portrait', 'image_dpi': 300, 'include': ['title']}
    with_old, without = run('return [p.normalise({...input.preset,wrap:input.stored}),p.normalise(input.preset)];',
                            {'preset': preset, 'stored': stored})
    assert with_old == without and 'wrap' not in with_old
    assert run('return p.samePrint({...input.preset,wrap:input.stored},input.preset);', {'preset': preset, 'stored': stored})
    assert run('return p.BUILT_INS.every(b=>!("wrap" in b.print));')


FORMULA = tuple('=+-@\t\r\n') + ('\uff1d', '\uff0b', '\uff0d', '\uff20')


def test_csv_keeps_formula_text_as_text_and_rows_intact(run):
    cells = ['=1+1', '+SUM(A1:A2)', '-2+3', '@cmd', '\tx', '\rx', '\uff1d1+1', '\uff0bx', 'a;=1+1', 'a,=1+1',
             'say "hi"', 'two\nlines', 'Zoë · Dr. Al-Tamsin', 'مستشفى', '', 'plain', '-5', '3.5', '-0.25', '12']
    numbers = {'-5', '3.5', '-0.25', '12'}
    text = run('return x.csvText(input);', [cells, ['When', 'People']])
    assert text.endswith('\r\n') and text.count('\r\n') == 2  # CRLF ends each row; a line break in a field is quoted
    parsed = list(csv.reader(io.StringIO(text, newline='')))
    # Row equivalence: every field comes back whole; only formula-leading text gains the apostrophe that keeps it text.
    assert parsed == [[c if c in numbers or not c.startswith(FORMULA) else "'" + c for c in cells], ['When', 'People']]
    assert not any(c.startswith(FORMULA) for c in parsed[0] if c not in numbers)
    # Plain numbers (negative too) stay numbers; a field with any locale's separator is quoted.
    assert run('return ["-5","a;b","a\\tb","x"].map(x.csvCell);') == ['-5', '"a;b"', '"a\tb"', 'x']


def test_export_notes_never_advises_fit_width_when_fit_mode_is_active(run):
    out = run('return input.map(([s,c,t])=>x.exportNotes(s,c,t));', [
        [{'scale': 'fit_width', 'orientation': 'landscape'}, False, 0],
        [{'scale': 'fit_width', 'orientation': 'landscape'}, True, 0],
        [{'scale': 'fit_width', 'orientation': 'portrait'}, True, 0],
        [{'scale': 'fit_page', 'orientation': 'landscape'}, True, 1],
        [{'scale': 'fit_page', 'orientation': 'portrait'}, True, 2],
        [{'scale': 'actual', 'orientation': 'portrait'}, True, 0],
        [{'scale': 'custom', 'orientation': 'landscape'}, True, 0],
    ])
    assert out == [
        '',
        ' · wider than the page: choose wider paper',
        ' · wider than the page: choose Landscape or wider paper',
        ' · wider than the page: choose wider paper · 1 row is taller than a page and continue on the next',
        ' · wider than the page: choose Landscape or wider paper · 2 rows are taller than a page and continue on the next',
        ' · wider than the page: choose Fit width',
        ' · wider than the page: choose Fit width',
    ]
    assert all('choose Fit width' not in note for note in out[:5])


def test_wall_sheet_preset_and_preset_application_preserves_what_range_and_format(run):
    wall = run('return p.BUILT_INS.find(b=>b.id==="builtin:wall");')
    assert wall is not None
    assert wall['name'] == 'Wall sheet · A3 · by week'
    assert wall['print'] == {
        'schema_version': 1, 'paper': 'a3', 'orientation': 'landscape', 'scale': 'fit_page',
        'scale_percent': None, 'margins': 'narrow', 'colour': 'colour', 'text_size': 'normal',
        'include': ['title', 'period', 'status', 'key', 'page_numbers', 'printed_by'],
        'repeat_headers': True, 'page_break': 'week', 'range': 'view', 'view_id': None,
        'format': 'print', 'image_dpi': None, 'groups': None,
    }
    # Applying any preset (built-in or saved) keeps the user's current What, Range and Format (and PNG groups).
    applied = run('''
        const cur = p.normalise({view_id: "v-1", range: "month", format: "png", groups: {view_ids: ["g-1"], everyone_else: true}, paper: "a4", margins: "wide"});
        const wall = p.BUILT_INS.find(b => b.id === "builtin:wall").print;
        const next = p.applyPreset(cur, wall);
        const saved = p.normalise({paper: "letter", orientation: "portrait", colour: "greyscale", image_dpi: 300, format: "print", range: "week", view_id: "other"});
        const nextSaved = p.applyPreset(cur, saved);
        return {next, nextSaved, sameWall: p.samePreset(wall, next), sameSaved: p.samePreset(saved, nextSaved),
                diffDpi: p.samePreset(saved, {...nextSaved, image_dpi: null})};
    ''')
    assert applied['next']['view_id'] == 'v-1'
    assert applied['next']['range'] == 'month'
    assert applied['next']['format'] == 'png'
    assert applied['next']['groups'] == {'view_ids': ['g-1'], 'everyone_else': True}
    assert applied['next']['paper'] == 'a3' and applied['next']['margins'] == 'narrow'
    assert applied['next']['scale'] == 'fit_page' and applied['next']['page_break'] == 'week'
    assert applied['sameWall'] is True and applied['sameSaved'] is True and applied['diffDpi'] is False
    assert applied['nextSaved']['view_id'] == 'v-1' and applied['nextSaved']['range'] == 'month'
    assert applied['nextSaved']['format'] == 'png' and applied['nextSaved']['image_dpi'] == 300


def test_readability_floor_validation_and_floor_notice_notes(run):
    out = run('''return [
        x.floorOf(undefined), x.floorOf(null), x.floorOf(NaN), x.floorOf(0.5), x.floorOf(1.1),
        x.floorOf(0.6), x.floorOf(0.75), x.floorOf(1.0),
        x.exportNotes({scale: "fit_page", orientation: "landscape", paper: "a4"}, false, 0, 3),
        x.exportNotes({scale: "fit_page", orientation: "landscape", paper: "a3"}, false, 0, 3),
        x.exportNotes({scale: "fit_page", orientation: "landscape", paper: "a4"}, false, 0, 1),
    ];''')
    assert out[:5] == [contract.PRINT_MIN_SCALE_DEFAULT] * 5
    assert out[5:8] == [0.6, 0.75, 1.0]
    assert out[8] == " · Doesn't fit on one page at a readable size: 3 pages · Try A3 paper."
    assert out[9] == " · Doesn't fit on one page at a readable size: 3 pages"
    assert out[10] == ''


def test_day_ranges_packs_whole_calendar_weeks_and_splits_oversized_weeks_equally(run):
    out = run('''
        const dec = x.daysFrom('2026-12-01', '2026-12-31'); // Tue 1 Dec .. Thu 31 Dec (weeks: 6, 7, 7, 7, 4 with Mon start)
        const fourWeeks = x.daysFrom('2026-10-05', '2026-11-01'); // 4 whole Mon-Sun weeks (28 days)
        const oneWeek = x.daysFrom('2026-10-05', '2026-10-11'); // 7 days Mon-Sun
        return {
            empty: x.dayRanges([], 7, 0),
            fitsAll: x.dayRanges(oneWeek, 7, 0),
            packTwoWeeks: x.dayRanges(fourWeeks, 14, 0),
            packOneWeekEach: x.dayRanges(fourWeeks, 10, 0),
            decMon14: x.dayRanges(dec, 14, 0),
            decMon10: x.dayRanges(dec, 10, 0),
            decSun10: x.dayRanges(dec, 10, 6),
            splitWeekCap5: x.dayRanges(oneWeek, 5, 0),
            splitWeekCap3: x.dayRanges(oneWeek, 3, 0),
            splitTwoWeeksCap5: x.dayRanges(fourWeeks.slice(0, 14), 5, 0),
        };
    ''')
    assert out['empty'] == []
    assert [len(r) for r in out['fitsAll']] == [7]
    # Whole calendar weeks pack up to capacity (14 -> 2×14; 10 -> 4×7, never cutting mid-week).
    assert [len(r) for r in out['packTwoWeeks']] == [14, 14]
    assert [len(r) for r in out['packOneWeekEach']] == [7, 7, 7, 7]
    assert [r[0] for r in out['packOneWeekEach']] == ['2026-10-05', '2026-10-12', '2026-10-19', '2026-10-26']
    # Partial month weeks (Mon start: 6, 7, 7, 7, 4): cap 14 packs 6+7=13, 7+7=14, 4; cap 10 keeps each week whole.
    assert [len(r) for r in out['decMon14']] == [13, 14, 4]
    assert [len(r) for r in out['decMon10']] == [6, 7, 7, 7, 4]
    # Sunday week start (weekStart=6): Tue 1 Dec..Sat 5 Dec (5), Sun 6..Sat 12 (7), Sun 13..19 (7), Sun 20..26 (7), Sun 27..31 (5).
    assert [len(r) for r in out['decSun10']] == [5, 7, 7, 7, 5]
    assert out['decSun10'][1][0] == '2026-12-06'
    # Single week exceeding capacity splits into fewest equal parts (7 @ cap 5 -> [4, 3], NOT [5, 2]; 7 @ cap 3 -> [3, 2, 2]).
    assert [len(r) for r in out['splitWeekCap5']] == [4, 3]
    assert [len(r) for r in out['splitWeekCap3']] == [3, 2, 2]
    # Two weeks where each week exceeds capacity split each week independently (never mixing days across week boundary).
    assert [len(r) for r in out['splitTwoWeeksCap5']] == [4, 3, 4, 3]
    assert out['splitTwoWeeksCap5'][2][0] == '2026-10-12'


def test_time_slicer_yields_cooperatively_and_respects_cancellation(client_modules):
    import shutil, subprocess, json
    node = shutil.which('node')
    script = (
        f"const x = await import({json.dumps((client_modules / 'schedule_export.js').as_uri())});"
        "let stopped = false;"
        "const step = x.timeSlicer(0, () => stopped);"
        "const a = await step();"
        "stopped = true;"
        "const b = await step();"
        "console.log(JSON.stringify({a, b, budget: x.FRAME_BUDGET_MS}));"
    )
    out = subprocess.run([node, '--input-type=module', '-e', script], capture_output=True, text=True, check=True, timeout=15)
    assert json.loads(out.stdout) == {'a': True, 'b': False, 'budget': 16}
