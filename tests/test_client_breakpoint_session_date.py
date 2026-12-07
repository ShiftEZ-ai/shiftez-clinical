"""Client regressions for no-op phone breakpoint changes (dom.ts phoneQuery) and session start-date shifts
(forms.ts shiftedSessionEnd), run directly against the compiled client modules in Node."""
import json
import subprocess

import pytest

from .test_client_form_answers import run


def test_phone_query_ignores_noop_change_events_and_notifies_on_crossings(client_modules):
    script = (
        "class FakeMql extends EventTarget {\n"
        "  constructor(matches) { super(); this.matches = matches; this.media = '(max-width: 720px)'; }\n"
        "}\n"
        "const mql = new FakeMql(false);\n"
        "globalThis.matchMedia = q => { if (q !== '(max-width: 720px)') throw new Error(q); return mql; };\n"
        f"const {{phoneQuery}} = await import({json.dumps((client_modules / 'dom.js').as_uri())});\n"
        "const seen = [], second = [], late = [];\n"
        "const onA = e => seen.push(e.matches ?? phoneQuery.matches);\n"
        "const onB = e => second.push(e.matches ?? phoneQuery.matches);\n"
        "const onLate = e => late.push(e.matches ?? phoneQuery.matches);\n"
        "const onSwap = e => {\n"
        "  phoneQuery.removeEventListener('change', onSwap);\n"
        "  phoneQuery.addEventListener('change', onLate);\n"
        "};\n"
        "phoneQuery.addEventListener('change', onA);\n"
        "phoneQuery.addEventListener('change', onB);\n"
        "phoneQuery.addEventListener('change', onSwap);\n"
        "const fire = matches => {\n"
        "  const ev = new Event('change');\n"
        "  if (matches !== undefined) ev.matches = matches;\n"
        "  mql.dispatchEvent(ev);\n"
        "};\n"
        # No-op events on desktop (explicit matches=false and plain Event with no .matches).
        "fire(false);\n"
        "fire(undefined);\n"
        "const afterDesktopNoop = [seen.slice(), second.slice(), late.slice()];\n"
        # Real crossing to phone: listeners fire once; onLate added mid-dispatch waits for the next crossing.
        "mql.matches = true;\n"
        "fire(true);\n"
        "const afterPhoneCross = [seen.slice(), second.slice(), late.slice()];\n"
        # No-op events on phone must be ignored.
        "fire(true);\n"
        "fire(undefined);\n"
        "const afterPhoneNoop = [seen.slice(), second.slice(), late.slice()];\n"
        # Removed listener stops receiving crossings; crossing back to desktop notifies remaining listeners.
        "phoneQuery.removeEventListener('change', onB);\n"
        "mql.matches = false;\n"
        "fire(false);\n"
        "const afterDesktopCross = [seen.slice(), second.slice(), late.slice()];\n"
        "console.log(JSON.stringify({afterDesktopNoop, afterPhoneCross, afterPhoneNoop, afterDesktopCross}));\n"
    )
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)
    assert got['afterDesktopNoop'] == [[], [], []]
    assert got['afterPhoneCross'] == [[True], [True], []]
    assert got['afterPhoneNoop'] == [[True], [True], []]
    assert got['afterDesktopCross'] == [[True, False], [True], [False]]


@pytest.mark.parametrize('prev_start,next_start,cur_end,fallback,expected', [
    pytest.param('2026-01-11T08:00', '2026-01-12T08:00', '2026-01-11T12:00', 240, '2026-01-12T12:00',
                 id='same-day-forward'),
    pytest.param('2026-01-12T08:00', '2026-01-11T08:00', '2026-01-12T12:00', 240, '2026-01-11T12:00',
                 id='same-day-backward'),
    pytest.param('2026-10-04T20:00', '2026-10-05T20:00', '2026-10-05T04:00', 480, '2026-10-06T04:00',
                 id='overnight-forward'),
    pytest.param('2026-10-05T20:00', '2026-10-04T20:00', '2026-10-06T04:00', 480, '2026-10-05T04:00',
                 id='overnight-backward'),
    pytest.param('2026-12-31T20:00', '2027-01-01T20:00', '2027-01-01T04:00', 480, '2027-01-02T04:00',
                 id='overnight-across-year'),
    pytest.param('2026-10-04T08:00', '2026-10-05T08:00', '2026-10-04T20:00', 240, '2026-10-05T20:00',
                 id='custom-12h-duration-preserved'),
    pytest.param('2026-10-04T08:00', '2026-10-07T08:00', '2026-10-06T16:00', 480, '2026-10-09T16:00',
                 id='multi-day-span-forward'),
    pytest.param('2026-10-07T08:00', '2026-10-04T08:00', '2026-10-09T16:00', 480, '2026-10-06T16:00',
                 id='multi-day-span-backward'),
    pytest.param('2026-10-04T08:00', '2026-10-05T09:00', '2026-10-04T12:00', 240, '2026-10-05T13:00',
                 id='full-datetime-move-keeps-duration'),
    pytest.param('2026-10-04T08:00', '2026-10-04T07:30', '2026-10-04T12:00', 240, None,
                 id='same-day-earlier-time-leaves-end'),
    pytest.param('2026-10-04T08:00', '2026-10-04T09:15', '2026-10-04T12:00', 240, None,
                 id='same-day-later-time-leaves-end'),
    pytest.param('2026-10-04T08:00', '2026-10-05T08:00', '2026-10-03T12:00', 480, '2026-10-05T16:00',
                 id='invalid-end-before-start-uses-fallback'),
    pytest.param('2026-10-04T08:00', '2026-10-05T08:00', '', 480, '2026-10-05T16:00',
                 id='empty-end-uses-fallback'),
    pytest.param('2026-10-04T08:00', '', '2026-10-04T12:00', 240, None,
                 id='empty-next-start-is-noop'),
    pytest.param('2026-10-04T08:00', 'not-a-date', '2026-10-04T12:00', 240, None,
                 id='invalid-next-start-is-noop'),
    pytest.param('2026-10-04T08:00', '2026-10-04T08:00', '2026-10-04T12:00', 240, None,
                 id='unchanged-start-is-noop'),
])
def test_shifted_session_end(client_modules, prev_start, next_start, cur_end, fallback, expected):
    args = json.dumps([prev_start, next_start, cur_end, fallback])
    actual = run(client_modules, f'''
const {{shiftedSessionEnd}} = await import(FORMS);
console.log(JSON.stringify(shiftedSessionEnd(...{args})));
''')
    assert actual == expected


@pytest.mark.parametrize('day,timing,expected', [
    pytest.param('2026-10-04', {'start_time': '08:00', 'end_time': '16:00'},
                 {'start': '2026-10-04T08:00', 'end': '2026-10-04T16:00'}, id='same-day-8h'),
    pytest.param('2026-10-04', {'start_time': '20:00', 'end_time': '04:00'},
                 {'start': '2026-10-04T20:00', 'end': '2026-10-05T04:00'}, id='overnight'),
    pytest.param('2026-10-04', {'start_time': '16:00', 'end_time': '24:00'},
                 {'start': '2026-10-04T16:00', 'end': '2026-10-05T00:00'}, id='midnight-end'),
    pytest.param('2026-12-31', {'start_time': '20:00', 'end_time': '04:00'},
                 {'start': '2026-12-31T20:00', 'end': '2027-01-01T04:00'}, id='overnight-across-year'),
    pytest.param('2026-10-04', None, None, id='no-timing'),
    pytest.param('', {'start_time': '08:00', 'end_time': '16:00'}, None, id='empty-day'),
])
def test_default_session_timing(client_modules, day, timing, expected):
    args = json.dumps([day, timing])
    actual = run(client_modules, f'''
const {{defaultSessionTiming}} = await import(FORMS);
console.log(JSON.stringify(defaultSessionTiming(...{args})));
''')
    assert actual == expected


@pytest.mark.parametrize('start,end,timing,expected', [
    pytest.param('2026-10-04T08:00', '2026-10-04T16:00', {'start_time': '08:00', 'end_time': '16:00'}, True,
                 id='same-day-match'),
    pytest.param('2026-10-04T08:00', '2026-10-04T12:00', {'start_time': '08:00', 'end_time': '16:00'}, False,
                 id='shorter-duration-mismatch'),
    pytest.param('2026-10-05T20:00', '2026-10-06T04:00', {'start_time': '20:00', 'end_time': '04:00'}, True,
                 id='overnight-match'),
    pytest.param('2026-10-05T20:00', '2026-10-05T04:00', {'start_time': '20:00', 'end_time': '04:00'}, False,
                 id='overnight-same-day-mismatch'),
    pytest.param('2026-10-05T16:00', '2026-10-06T00:00', {'start_time': '16:00', 'end_time': '24:00'}, True,
                 id='midnight-end-match'),
    pytest.param('', '2026-10-04T16:00', {'start_time': '08:00', 'end_time': '16:00'}, False,
                 id='empty-start-mismatch'),
    pytest.param('2026-10-04T08:00', '2026-10-04T16:00', None, False,
                 id='missing-timing-mismatch'),
])
def test_matches_default_timing(client_modules, start, end, timing, expected):
    args = json.dumps([start, end, timing])
    actual = run(client_modules, f'''
const {{matchesDefaultTiming}} = await import(FORMS);
console.log(JSON.stringify(matchesDefaultTiming(...{args})));
''')
    assert actual == expected
