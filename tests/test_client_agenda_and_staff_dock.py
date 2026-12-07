"""Compiled client unit tests (Node, no browser) for phone agenda short-name disambiguation and Staff Week personal
chip labels, plus static CSS contract guards for the docked schedule toolbar and session key."""
import json
from pathlib import Path
import re
import subprocess

ROOT = Path(__file__).resolve().parents[1]


def run_node(client_modules, body, payload=None):
    script = (
        "globalThis.document={cookie:'',createElement:()=>({style:{}}),querySelector:()=>null,querySelectorAll:()=>[],addEventListener:()=>{},removeEventListener:()=>{}};"
        "globalThis.location={hash:''};"
        "globalThis.window={location:globalThis.location,matchMedia:()=>({matches:false,addEventListener:()=>{}}),addEventListener:()=>{},localStorage:{getItem:()=>null,setItem:()=>{},removeItem:()=>{}}};"
        "globalThis.matchMedia=globalThis.window.matchMedia;"
        "globalThis.localStorage=globalThis.window.localStorage;"
        "globalThis.ResizeObserver=class{observe(){}unobserve(){}disconnect(){}};"
        f"const pw=await import({json.dumps((client_modules/'planner_week.js').as_uri())});"
        f"const pl=await import({json.dumps((client_modules/'person_label.js').as_uri())});"
        f"const input=JSON.parse(process.argv[1]);"
        f"const out=await (async()=>{{{body}}})();"
        "console.log(JSON.stringify(out));"
    )
    result = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(payload)],
                            capture_output=True, text=True, check=True, timeout=15)
    return json.loads(result.stdout)


def test_agenda_names_disambiguates_colliding_short_labels_across_sessions_without_mutating_inputs(client_modules):
    body = """
    const P = (id, display_name) => ({id, revision: 1, display_name});
    const peopleList = [
      P('p1', 'Dr Keiko Al Cooper'),
      P('p2', 'Dr Kopofiku Al Cooper'),
      P('p3', 'Dr Fictional Diego Lewis'),
      P('p4', 'Dr Fictional Avery Lewis'),
      P('p5', 'Dr Fictional Avery Example'),
      P('p6', 'Nico Miller'),
    ];
    const people = new Map(peopleList.map(p => [p.id, p]));
    const sessions = [
      {id: 's1', participants: [{person_id: 'p1'}, {person_id: 'p5'}]},
      {id: 's2', participants: [{person_id: 'p2'}, {person_id: 'p3'}]},
      {id: 's3', participants: [{person_id: 'p6', supervisor_person_id: 'p4'}]},
    ];
    const before = JSON.stringify(sessions);
    pl.useLabel(() => ({parts: ['short'], separator: 'dot', honorific: 'dr'}));
    const named = pw.agendaNames(sessions, people, pl.displayName, null);
    const withYou = pw.agendaNames(sessions, people, pl.displayName, 'p1');
    const custom = p => 'CUSTOM:' + (p ? p.id : '');
    const keptCustom = pw.agendaNames(sessions, people, custom, null);
    return {
      all: peopleList.map(p => named(p)),
      skippingYou: ['p1', 'p2'].map(id => withYou(people.get(id))),
      customSame: keptCustom === custom,
      unchanged: JSON.stringify(sessions) === before,
    };
    """
    got = run_node(client_modules, body)
    # p1/p2 expand to given + family; p3/p4 (via supervisor_person_id too) still clash after given + family so expand to full;
    # p5 and p6 have unique short labels so stay short.
    assert got['all'] == [
        'Dr Keiko Al Cooper',
        'Dr Kopofiku Al Cooper',
        'Dr Fictional Diego Lewis',
        'Dr Fictional Avery Lewis',
        'Dr F. Example',
        'N. Miller',
    ]
    # When p1 renders as "You", p2 does not collide with anyone shown and keeps its short label.
    assert got['skippingYou'] == ['Dr K. Al Cooper', 'Dr K. Al Cooper']
    assert got['customSame'] is True
    assert got['unchanged'] is True


def test_personal_chip_words_avoids_redundant_week_time_and_keeps_non_redundant_cases(client_modules):
    body = """
    const base = {bands: false, phone: false, code: 'CR', time: '08:00–12:00', location: 'North consulting room',
                  groupBy: 'service', thenBy: null, rowTimeShown: true};
    return {
      weekRowTimeOn: pw.personalChipWords(base),
      weekRowTimeOff: pw.personalChipWords({...base, rowTimeShown: false}),
      weekGroupedByTime: pw.personalChipWords({...base, groupBy: 'time', rowTimeShown: false}),
      weekGroupedByLocation: pw.personalChipWords({...base, groupBy: 'location', rowTimeShown: true}),
      monthDesktop: pw.personalChipWords({...base, bands: true, phone: false, rowTimeShown: true}),
      monthPhone: pw.personalChipWords({...base, bands: true, phone: true, rowTimeShown: true}),
    };
    """
    got = run_node(client_modules, body)
    assert got == {
        'weekRowTimeOn': 'North consulting room',
        'weekRowTimeOff': '08:00–12:00 · North consulting room',
        'weekGroupedByTime': 'North consulting room',
        'weekGroupedByLocation': 'On duty',
        'monthDesktop': '08:00–12:00 · North consulting room',
        'monthPhone': 'CR',
    }


def test_toolbar_and_session_key_css_contracts():
    css = (ROOT / 'apps/web/public/assets/app.css').read_text(encoding='utf-8')
    # Planner toolbar container rules beat .dt-search-wrap:has(.dt-search-opt) and keep compact toolbars on one row above 680px.
    assert '@container (max-width:760px){.dt-toolbar.planner-toolbar:has(>.add-session,>.dt-tool:nth-of-type(5))>.dt-search-wrap{order:10;flex:1 1 100%;max-width:none}}' in css
    assert '@container (max-width:680px){.dt-toolbar.planner-toolbar>.dt-search-wrap{order:10;flex:1 1 100%;max-width:none}}' in css
    assert '@container (max-width:800px){.planner-toolbar>.dt-search-wrap{' not in css
    # Session panel key is separated, labelled, static, and hidden cleanly when empty.
    assert '.wk-session-key:has(>.view-legend[hidden]){display:none}' in css
    assert re.search(r'\.wk-session \.wk-session-key>\.view-legend\{[^}]*position:static', css)
