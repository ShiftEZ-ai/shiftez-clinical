"""Compiled client unit tests (Node, no browser) for phone agenda and swap card rest-gap & streak readouts."""
import json
from pathlib import Path
import re
import subprocess

ROOT = Path(__file__).resolve().parents[1]


def run_node(client_modules, body, payload=None):
    script = (
        "class FakeNode { constructor(type){ this.nodeType=type; } }"
        "FakeNode.ELEMENT_NODE=1; FakeNode.TEXT_NODE=3;"
        "class FakeElement extends FakeNode {"
        "  constructor(tag){"
        "    super(1);"
        "    this.tagName=String(tag||'div').toUpperCase();"
        "    this._attrs={};"
        "    this.children=[];"
        "    this.childNodes=[];"
        "    this.style={setProperty(){}};"
        "    this.dataset={};"
        "    this.className='';"
        "    this.isConnected=false;"
        "    this.classList={"
        "      add:(...xs)=>{for(const x of xs){if(x&&!this.className.split(/\\s+/).includes(x))this.className=(this.className?this.className+' ':'')+x;}},"
        "      remove:(...xs)=>{this.className=this.className.split(/\\s+/).filter(c=>c&&!xs.includes(c)).join(' ');},"
        "      toggle:(x,f)=>{const has=this.className.split(/\\s+/).includes(x);if(f===undefined?has:!f)this.classList.remove(x);else this.classList.add(x);},"
        "      contains:(x)=>this.className.split(/\\s+/).includes(x),"
        "    };"
        "  }"
        "  setAttribute(k,v){this._attrs[k]=String(v);if(k==='class')this.className=String(v);}"
        "  getAttribute(k){return k==='class'?this.className:(k in this._attrs?this._attrs[k]:null);}"
        "  hasAttribute(k){return k in this._attrs;}"
        "  removeAttribute(k){delete this._attrs[k];if(k==='class')this.className='';}"
        "  addEventListener(){}"
        "  removeEventListener(){}"
        "  append(...items){for(const it of items){if(it==null||it===false)continue;if(typeof it==='string'||typeof it==='number'){const t=new FakeNode(3);t.textContent=String(it);this.childNodes.push(t);}else{if(it.nodeType===1)this.children.push(it);this.childNodes.push(it);}}}"
        "  replaceChildren(...items){this.children=[];this.childNodes=[];this.append(...items);}"
        "  insertBefore(child,ref){const i=this.childNodes.indexOf(ref);if(i<0)this.append(child);else{this.childNodes.splice(i,0,child);if(child.nodeType===1)this.children.push(child);}return child;}"
        "  remove(){}"
        "  closest(){return null;}"
        "  querySelector(){return null;}"
        "  querySelectorAll(){return [];}"
        "  get firstChild(){return this.childNodes[0]||null;}"
        "  get textContent(){return this.childNodes.map(c=>c.textContent||'').join('');}"
        "  set textContent(v){const t=new FakeNode(3);t.textContent=String(v);this.children=[];this.childNodes=[t];}"
        "}"
        "globalThis.Node=FakeNode;"
        "globalThis.Element=FakeElement;"
        "globalThis.HTMLElement=FakeElement;"
        "globalThis.requestAnimationFrame=()=>1;"
        "globalThis.cancelAnimationFrame=()=>{};"
        "globalThis.document={"
        "  cookie:'',"
        "  createElement:tag=>new FakeElement(tag),"
        "  createElementNS:(_ns,tag)=>new FakeElement(tag),"
        "  createTextNode:t=>{const n=new FakeNode(3);n.textContent=String(t);return n;},"
        "  querySelector:()=>null,"
        "  querySelectorAll:()=>[],"
        "  addEventListener:()=>{},"
        "  removeEventListener:()=>{},"
        "};"
        "globalThis.location={hash:''};"
        "globalThis.window={location:globalThis.location,matchMedia:()=>({matches:true,addEventListener:()=>{}}),addEventListener:()=>{},localStorage:{getItem:()=>null,setItem:()=>{},removeItem:()=>{}}};"
        "globalThis.matchMedia=globalThis.window.matchMedia;"
        "globalThis.localStorage=globalThis.window.localStorage;"
        "globalThis.ResizeObserver=class{observe(){}unobserve(){}disconnect(){}};"
        f"const AGENDA_MODULE_URL={json.dumps((client_modules/'agenda.js').as_uri())};"
        f"const WEEK_MODULE_URL={json.dumps((client_modules/'planner_week.js').as_uri())};"
        f"const DOM_MODULE_URL={json.dumps((client_modules/'dom.js').as_uri())};"
        "const agenda=await import(AGENDA_MODULE_URL);"
        "const week=await import(WEEK_MODULE_URL);"
        "const dom=await import(DOM_MODULE_URL);"
        "const input=JSON.parse(process.argv[1]);"
        f"const out=await (async()=>{{{body}}})();"
        "console.log(JSON.stringify(out));"
    )
    result = subprocess.run(
        ['node', '--input-type=module', '-e', script, json.dumps(payload)],
        capture_output=True, text=True, check=True, timeout=15,
    )
    return json.loads(result.stdout)


def test_agenda_compute_and_format_normal_tight_and_streak_without_mutation(client_modules):
    body = """
    const duties = [
      {id: 'a1', start: '2026-10-05T08:00:00+02:00', end: '2026-10-05T16:00:00+02:00'},
      {id: 'a2', start: '2026-10-06T08:00:00+02:00', end: '2026-10-06T20:00:00+02:00'},
      {id: 'a3', start: '2026-10-07T07:30:00+02:00', end: '2026-10-07T15:30:00+02:00'},
      {id: 'a4', start: '2026-10-10T08:00:00+02:00', end: '2026-10-10T16:00:00+02:00'},
    ];
    const before = JSON.stringify(duties);
    const map = agenda.computeDutyTurnarounds(duties, 'Europe/Berlin', 12);
    const normalNode = agenda.turnaroundNode(map.get('a1'), 'home-duty-turnaround');
    const tightNode = agenda.turnaroundNode(map.get('a2'), 'home-duty-turnaround');
    const isolatedAgenda = agenda.turnaroundNode({rest_before_hours: null, rest_after_hours: null, consecutive_duty_days: 1, tight_turnaround: false});
    const isolatedSwap = agenda.turnaroundNode({rest_before_hours: null, rest_after_hours: null, consecutive_duty_days: 1, tight_turnaround: false}, 'request-turnaround', {includeIsolated: true});
    return {
      unchanged: JSON.stringify(duties) === before,
      a1: map.get('a1'),
      a2: map.get('a2'),
      a3: map.get('a3'),
      a4: map.get('a4'),
      normalText: normalNode ? normalNode.textContent : '',
      normalClass: normalNode ? normalNode.className : '',
      normalIconCount: normalNode ? normalNode.children.filter(c => c.tagName === 'SVG').length : 0,
      tightText: tightNode ? tightNode.textContent : '',
      tightClass: tightNode ? tightNode.className : '',
      tightAttr: tightNode ? tightNode.getAttribute('data-turnaround') : null,
      tightIconCount: tightNode ? tightNode.children.filter(c => c.tagName === 'SVG').length : 0,
      isolatedAgendaNull: isolatedAgenda === null,
      isolatedSwapText: isolatedSwap ? isolatedSwap.textContent : '',
    };
    """
    got = run_node(client_modules, body)
    assert got['unchanged'] is True
    assert got['a1'] == {'rest_before_hours': None, 'rest_after_hours': 16, 'consecutive_duty_days': 3, 'tight_turnaround': False}
    assert got['a2'] == {'rest_before_hours': 16, 'rest_after_hours': 11.5, 'consecutive_duty_days': 3, 'tight_turnaround': True}
    assert got['a3'] == {'rest_before_hours': 11.5, 'rest_after_hours': 64.5, 'consecutive_duty_days': 3, 'tight_turnaround': True}
    assert got['a4'] == {'rest_before_hours': 64.5, 'rest_after_hours': None, 'consecutive_duty_days': 1, 'tight_turnaround': False}
    assert got['normalText'] == 'Rest 16 h after · 3 days in a row'
    assert 'turnaround-meta' in got['normalClass'] and 'tight' not in got['normalClass']
    assert got['normalIconCount'] == 0
    assert got['tightText'] == 'Tight turnaround · Rest 16 h before · 11.5 h after · 3 days in a row'
    assert 'turnaround-meta' in got['tightClass'] and 'tight' in got['tightClass']
    assert got['tightAttr'] == 'tight'
    assert got['tightIconCount'] == 1
    assert got['isolatedAgendaNull'] is True
    assert got['isolatedSwapText'] == 'No adjacent duties · 1 day'


def test_upcoming_preserves_server_turnaround_and_computes_fallback_across_same_day_and_lookahead(client_modules):
    body = """
    const now = Date.now();
    const h = 3600 * 1000;
    const iso = ms => new Date(ms).toISOString();
    const pastToday = {id: 'd0', source_id: 'pub1', kind: 'duty', person_id: 'p1', cancelled: false, start: iso(now - 9 * h), end: iso(now - 1 * h)};
    const upcomingOne = {id: 'd1', source_id: 'pub1', kind: 'duty', person_id: 'p1', cancelled: false, start: iso(now + 10 * h), end: iso(now + 18 * h)};
    const upcomingTwo = {id: 'd2', source_id: 'pub1', kind: 'duty', person_id: 'p1', cancelled: false, start: iso(now + 34 * h), end: iso(now + 42 * h)};
    const serverDuty = {
      id: 'd3', source_id: 'pub1', kind: 'duty', person_id: 'p1', cancelled: false,
      start: iso(now + 90 * h), end: iso(now + 98 * h),
      turnaround: {rest_before_hours: 11.5, rest_after_hours: 20, consecutive_duty_days: 4, tight_turnaround: true},
    };
    const ctx = {me: {person_id: 'p1', organisation: {timezone: 'UTC'}}};
    const res = await agenda.upcoming(ctx, 3, async () => ({
      events: [pastToday, upcomingOne, upcomingTwo, serverDuty],
      pair_names: {},
      input_revision: 1,
      availability_revision: 1,
    }));
    return {
      ids: res.duties.map(d => d.id),
      d1: res.duties[0].turnaround,
      d2: res.duties[1].turnaround,
      d3: res.duties[2].turnaround,
    };
    """
    got = run_node(client_modules, body)
    assert got['ids'] == ['d1', 'd2', 'd3']
    # d1 gets 11 h rest after pastToday (which ended 1h ago) -> tight turnaround, and 16 h before d2!
    assert got['d1']['rest_before_hours'] == 11
    assert got['d1']['rest_after_hours'] == 16
    assert got['d1']['tight_turnaround'] is True
    assert got['d2']['rest_before_hours'] == 16
    assert got['d2']['rest_after_hours'] == 48
    assert got['d2']['tight_turnaround'] is False
    # Server-supplied turnaround is preserved verbatim.
    assert got['d3'] == {'rest_before_hours': 11.5, 'rest_after_hours': 20, 'consecutive_duty_days': 4, 'tight_turnaround': True}


def test_phone_schedule_agenda_items_show_turnaround_only_for_own_active_duties(client_modules):
    body = """
    const ctx = {
      me: {person_id: 'p1', organisation: {timezone: 'UTC'}},
      catalogues: {
        people: [
          {id: 'p1', revision: 1, display_name: 'Staff 01'},
          {id: 'p2', revision: 1, display_name: 'Staff 02'},
        ],
        locations: [{id: 'l1', revision: 1, name: 'Clinic A'}],
        services: [{id: 'sv1', revision: 1, name: 'General Clinic'}],
      },
    };
    const sOwn1 = {
      id: 's1', revision: 1, start: '2026-10-05T08:00:00Z', end: '2026-10-05T20:00:00Z',
      location_id: 'l1', service_ids: ['sv1'], cancelled: false,
      type_snapshot: {id: 't1', name: 'Day duty', definition: {colour: 'teal'}},
      participants: [{person_id: 'p1', start: '2026-10-05T08:00:00Z', end: '2026-10-05T20:00:00Z'}],
    };
    const sOwn2 = {
      id: 's2', revision: 1, start: '2026-10-06T07:30:00Z', end: '2026-10-06T15:30:00Z',
      location_id: 'l1', service_ids: ['sv1'], cancelled: false,
      type_snapshot: {id: 't1', name: 'Day duty', definition: {colour: 'teal'}},
      participants: [{person_id: 'p1', start: '2026-10-06T07:30:00Z', end: '2026-10-06T15:30:00Z'}],
    };
    const sColleague = {
      id: 's3', revision: 1, start: '2026-10-06T08:00:00Z', end: '2026-10-06T16:00:00Z',
      location_id: 'l1', service_ids: ['sv1'], cancelled: false,
      type_snapshot: {id: 't1', name: 'Day duty', definition: {colour: 'teal'}},
      participants: [{person_id: 'p2', start: '2026-10-06T08:00:00Z', end: '2026-10-06T16:00:00Z'}],
    };
    const turnarounds = agenda.computeDutyTurnarounds([
      {id: 's1', start: sOwn1.start, end: sOwn1.end},
      {id: 's2', start: sOwn2.start, end: sOwn2.end},
    ], 'UTC', 12);
    const key = dom.legend('Key');
    const renderItem = week.sessionItems(ctx, {name: p => p ? p.display_name : '', details: () => {}, open: () => {}}, {
      days: ['2026-10-05', '2026-10-06'],
      key,
      onlyMine: false,
      sessions: [sOwn1, sOwn2, sColleague],
      turnarounds,
    });
    const ownNode = renderItem(sOwn2, '2026-10-06');
    const colNode = renderItem(sColleague, '2026-10-06');
    return {
      ownText: ownNode.textContent,
      colText: colNode.textContent,
    };
    """
    got = run_node(client_modules, body)
    assert 'Tight turnaround · Rest 11.5 h before · 2 days in a row' in got['ownText']
    assert 'Tight turnaround' not in got['colText']
    assert 'before' not in got['colText']
    assert 'days in a row' not in got['colText']


def test_swap_card_turnaround_renders_viewer_gaps_and_omits_when_absent(client_modules):
    body = """
    const tight = agenda.turnaroundNode({
      rest_before_hours: 11.5,
      rest_after_hours: 16.5,
      consecutive_duty_days: 4,
      tight_turnaround: true,
    }, 'request-turnaround', {includeIsolated: true});
    const normal = agenda.turnaroundNode({
      rest_before_hours: 24,
      rest_after_hours: 24,
      consecutive_duty_days: 2,
      tight_turnaround: false,
    }, 'request-turnaround', {includeIsolated: true});
    const absent = agenda.turnaroundNode(null, 'request-turnaround', {includeIsolated: true});
    return {
      tightText: tight ? tight.textContent : '',
      tightClass: tight ? tight.className : '',
      normalText: normal ? normal.textContent : '',
      normalClass: normal ? normal.className : '',
      absentIsNull: absent === null,
    };
    """
    got = run_node(client_modules, body)
    assert got['tightText'] == 'Tight turnaround · Rest 11.5 h before · 16.5 h after · 4 days in a row'
    assert 'request-turnaround' in got['tightClass'] and 'tight' in got['tightClass']
    assert got['normalText'] == 'Rest 24 h before · 24 h after · 2 days in a row'
    assert 'request-turnaround' in got['normalClass'] and 'tight' not in got['normalClass']
    assert got['absentIsNull'] is True


def test_turnaround_css_contract_uses_tokens_even_icons_and_no_legend_guard_prefix():
    css = (ROOT / 'apps/web/public/assets/app.css').read_text(encoding='utf-8')
    assert '.turnaround-meta{' in css
    assert '.turnaround-meta svg{width:14px;height:14px;flex:none;align-self:center}' in css
    assert '.turnaround-meta.tight{color:var(--warn-text);font-weight:500}' in css
    assert '.home-duty-list .home-duty-turnaround{flex:1 0 100%;margin-top:var(--space-0-5)}' in css
    assert '.ag-item.mine .ag-what small.ag-turnaround{color:var(--duty-ink,var(--muted))}' in css
    # Never prefix non-hue structural classes with `duty-` (reserved for hue marks in legend_guard.py).
    assert not re.search(r'\.duty-turnaround\b', css)
