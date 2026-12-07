"""Unit tests for the shared row-order control in view_settings.ts (orderRows, orderFocusSelector, labelBody, viewSettings).

Runs the real compiled client modules in Node against a lightweight DOM shim and virtual timer queue (no sleeps):
- Single-tap Move up / Move down reordering with accessible labels and boundary disabling
- Single-item and non-movable rows (Title, unchosen tags) omit move buttons and keep the handle disabled
- Bounded subgroups (Colour by tag priority, Person label before/after sides)
- Focus retention on the moved row, including boundary fallback to the opposite direction button (never drops to body)
- Polite screen-reader announcements (#sr-live-polite)
- Existing drag-and-drop and Alt+ArrowUp / Alt+ArrowDown keyboard shortcuts remain intact
- Undo / reset restores the prior order identically after single-tap, drag, or keyboard reorder
"""
import json
import subprocess

FAKE_DOM = r"""
class N extends EventTarget{constructor(tag='#text',text=''){super();this.tagName=tag.toUpperCase();this.kids=[];this.parentElement=null;
  this.attrs={};this.dataset={};this._t=text;this.hidden=false;this.disabled=false;this.value='';this.checked=false;
  this.style={setProperty(){},removeProperty(){}};
  const self=this;this.classList={add:(...c)=>{for(const x of c)if(!self._cls().includes(x))self.attrs.class=[...self._cls(),x].join(' ');},
    remove:(...c)=>{self.attrs.class=self._cls().filter(x=>!c.includes(x)).join(' ');},contains:c=>self._cls().includes(c),
    toggle:(c,on)=>{(on??!self.classList.contains(c))?self.classList.add(c):self.classList.remove(c);}};}
  _cls(){return (this.attrs.class||'').split(' ').filter(Boolean);}
  get className(){return this.attrs.class||'';}set className(v){this.attrs.class=String(v);}
  get id(){return this.attrs.id||'';}set id(v){this.attrs.id=String(v);}
  setAttribute(k,v){this.attrs[k]=String(v);if(k==='disabled')this.disabled=true;if(k.startsWith('data-'))this.dataset[k.slice(5).replace(/-([a-z])/g,(_,c)=>c.toUpperCase())]=String(v);}
  getAttribute(k){return this.attrs[k]??null;}
  hasAttribute(k){return k in this.attrs||(k==='disabled'&&this.disabled);}
  removeAttribute(k){delete this.attrs[k];if(k==='disabled')this.disabled=false;}
  get textContent(){return this.tagName==='#TEXT'?this._t:this.kids.map(k=>k.textContent).join('');}
  set textContent(v){this.kids.forEach(k=>k.parentElement=null);this.kids=[];if(v!=='')this.append(String(v));}
  _adopt(n){if(typeof n==='string')n=new N('#text',n);n.remove();n.parentElement=this;return n;}
  append(...ns){for(const n of ns)if(n!==null&&n!==undefined&&n!=='')this.kids.push(this._adopt(n));}
  appendChild(n){this.append(n);return n;}
  prepend(...ns){this.kids.unshift(...ns.filter(n=>n!==null&&n!==undefined&&n!=='').map(n=>this._adopt(n)));}
  remove(){const p=this.parentElement;if(p){p.kids.splice(p.kids.indexOf(this),1);this.parentElement=null;}}
  replaceChildren(...ns){this.textContent='';this.append(...ns);}
  get children(){return this.kids.filter(k=>k.tagName!=='#TEXT');}
  get childNodes(){return [...this.kids];}
  get isConnected(){let n=this;while(n.parentElement)n=n.parentElement;return n===document.body;}
  contains(n){while(n){if(n===this)return true;n=n.parentElement;}return false;}
  _matchOne(sel){
    if(this.tagName==='#TEXT'||/:modal|:hover/.test(sel))return false;
    const tag=(sel.match(/^[a-z]+/)||[])[0];
    if(tag&&this.tagName!==tag.toUpperCase())return false;
    for(const m of sel.matchAll(/\.([\w-]+)/g))if(!this.classList.contains(m[1]))return false;
    for(const m of sel.matchAll(/#([\w-]+)/g))if(this.id!==m[1])return false;
    for(const m of sel.matchAll(/\[([\w-]+)(?:="([^"]*)")?\]/g)){
      const [,k,val]=m;
      if(val===undefined){if(!this.hasAttribute(k))return false;}
      else if(this.getAttribute(k)!==val)return false;
    }
    return true;
  }
  matches(s){return s.split(',').some(chain=>{const parts=chain.trim().split(/\s+/);
    if(!this._matchOne(parts[parts.length-1]))return false;
    let cur=this.parentElement;
    for(let idx=parts.length-2;idx>=0;idx--){
      while(cur&&!cur._matchOne(parts[idx]))cur=cur.parentElement;
      if(!cur)return false;
      cur=cur.parentElement;
    }
    return true;});}
  closest(s){let n=this;while(n&&!n.matches(s))n=n.parentElement;return n;}
  all(){return this.children.flatMap(k=>[k,...k.all()]);}
  querySelectorAll(s){return this.all().filter(n=>n.matches(s));}
  querySelector(s){return this.querySelectorAll(s)[0]||null;}
  getBoundingClientRect(){return {top:0,left:0,height:0,width:0};}
  focus(){if(!this.disabled)document.activeElement=this;}
  click(){if(!this.disabled)this.dispatchEvent(new Event('click'));}}
globalThis.Node=N;globalThis.HTMLElement=N;globalThis.HTMLButtonElement=N;globalThis.HTMLInputElement=N;globalThis.HTMLSelectElement=N;
globalThis.location={hash:'',pathname:'/',search:''};globalThis.history={pushState(){},replaceState(){}};
globalThis.innerHeight=900;globalThis.innerWidth=1440;
globalThis.MutationObserver=class{observe(){}disconnect(){}};
globalThis.matchMedia=()=>({matches:false,addEventListener(){},removeEventListener(){}});
const timers=[];
globalThis.setTimeout=(fn,ms=0)=>{timers.push({fn,ms});return timers.length;};
globalThis.clearTimeout=()=>{};
const flushTimers=(maxMs=100)=>{const todo=timers.splice(0);for(const t of todo)if(t.ms<=maxMs)t.fn();};
const body=new N('body');
globalThis.document={cookie:'rota_csrf=unit',body,activeElement:body,
  createElement:t=>new N(t),createElementNS:(_,t)=>new N(t),createTextNode:t=>new N('#text',String(t)),
  getElementById:id=>body.querySelector('#'+id),
  querySelector:s=>body.querySelector(s),querySelectorAll:s=>body.querySelectorAll(s),
  addEventListener(){},removeEventListener(){}};
globalThis.window=globalThis;
globalThis.addEventListener=()=>{};globalThis.removeEventListener=()=>{};globalThis.dispatchEvent=()=>true;
"""


def run_node(client_modules, body):
    script = (
        FAKE_DOM
        + f"const vs = await import({json.dumps((client_modules / 'view_settings.js').as_uri())});\n"
        + body
    )
    out = subprocess.run(
        ['node', '--input-type=module', '-e', script],
        capture_output=True, text=True, check=True, timeout=15,
    )
    return json.loads(out.stdout)


def test_order_rows_tap_reorder_boundary_disabling_focus_and_announce(client_modules):
    got = run_node(client_modules, """
const host = document.createElement('div');
document.body.append(host);
let items = ['alpha', 'beta', 'gamma'];
const names = {alpha: 'Time', beta: 'Location', gamma: 'Service'};
const history = [];
const draw = (focus = '') => {
  host.replaceChildren();
  vs.orderRows(host, items, {
    on: () => true,
    name: k => names[k],
    example: k => k,
    locked: () => false,
    move: (k, to, nextFocus) => {
      history.push([...items]);
      const next = items.filter(x => x !== k);
      next.splice(to, 0, k);
      items = next;
      draw(nextFocus);
    },
    toggle: () => {},
  });
  if (focus) host.querySelector(focus)?.focus();
};
draw();

const snapshot = () => ({
  order: host.querySelectorAll('.vs-prop').map(n => n.dataset.part),
  buttons: host.querySelectorAll('.vs-prop').map(n => {
    const up = n.querySelector('[data-move="-1"]');
    const down = n.querySelector('[data-move="1"]');
    return {
      key: n.dataset.part,
      upLabel: up?.getAttribute('aria-label'),
      upDisabled: !!up?.disabled,
      downLabel: down?.getAttribute('aria-label'),
      downDisabled: !!down?.disabled,
    };
  }),
  focused: document.activeElement?.getAttribute('aria-label') || document.activeElement?.tagName,
  live: document.getElementById('sr-live-polite')?.textContent || '',
  liveMode: document.getElementById('sr-live-polite')?.getAttribute('aria-live') || '',
});

const initial = snapshot();

// Tap Move Location up: moves from index 1 to 0 (hits top boundary -> focus shifts to Move Location down).
host.querySelector('[data-part="beta"] [data-move="-1"]').click();
flushTimers();
const afterUpToTop = snapshot();

// Tap Move Location down: moves from index 0 to 1 (not at bottom -> focus stays on Move Location down).
host.querySelector('[data-part="beta"] [data-move="1"]').click();
flushTimers();
const afterDownMiddle = snapshot();

// Tap Move Location down again: moves from index 1 to 2 (hits bottom boundary -> focus shifts to Move Location up).
host.querySelector('[data-part="beta"] [data-move="1"]').click();
flushTimers();
const afterDownToBottom = snapshot();

// Keyboard Alt+ArrowUp on drag handle still works and keeps focus on the handle.
const grip = host.querySelector('[data-part="beta"] .grip');
const kd = new Event('keydown');
kd.altKey = true; kd.key = 'ArrowUp'; kd.preventDefault = () => {};
grip.dispatchEvent(kd);
flushTimers();
const afterKeyboard = snapshot();

// Drag-and-drop still works and keeps focus on the moved handle.
const drop = new Event('drop');
drop.preventDefault = () => {};
drop.dataTransfer = {getData: () => 'gamma'};
host.querySelector('[data-part="alpha"]').dispatchEvent(drop);
flushTimers();
const afterDrop = snapshot();

// Undo restores the prior order cleanly.
items = history.pop();
draw();
const afterUndoDrop = snapshot();
items = history.pop();
draw();
const afterUndoKey = snapshot();

console.log(JSON.stringify({
  initial, afterUpToTop, afterDownMiddle, afterDownToBottom,
  afterKeyboard, afterDrop, afterUndoDrop, afterUndoKey,
}));
""")
    assert got['initial']['order'] == ['alpha', 'beta', 'gamma']
    assert got['initial']['buttons'] == [
        {'key': 'alpha', 'upLabel': 'Move Time up', 'upDisabled': True, 'downLabel': 'Move Time down', 'downDisabled': False},
        {'key': 'beta', 'upLabel': 'Move Location up', 'upDisabled': False, 'downLabel': 'Move Location down', 'downDisabled': False},
        {'key': 'gamma', 'upLabel': 'Move Service up', 'upDisabled': False, 'downLabel': 'Move Service down', 'downDisabled': True},
    ]

    assert got['afterUpToTop']['order'] == ['beta', 'alpha', 'gamma']
    assert got['afterUpToTop']['focused'] == 'Move Location down'
    assert got['afterUpToTop']['liveMode'] == 'polite'
    assert got['afterUpToTop']['live'] == 'Location moved up to position 1 of 3.'

    assert got['afterDownMiddle']['order'] == ['alpha', 'beta', 'gamma']
    assert got['afterDownMiddle']['focused'] == 'Move Location down'
    assert got['afterDownMiddle']['live'] == 'Location moved down to position 2 of 3.'

    assert got['afterDownToBottom']['order'] == ['alpha', 'gamma', 'beta']
    assert got['afterDownToBottom']['focused'] == 'Move Location up'
    assert got['afterDownToBottom']['live'] == 'Location moved down to position 3 of 3.'

    assert got['afterKeyboard']['order'] == ['alpha', 'beta', 'gamma']
    assert got['afterKeyboard']['focused'] == 'Move Location'
    assert got['afterKeyboard']['live'] == 'Location moved up to position 2 of 3.'

    assert got['afterDrop']['order'] == ['gamma', 'alpha', 'beta']
    assert got['afterDrop']['focused'] == 'Move Service'
    assert got['afterDrop']['live'] == 'Service moved up to position 1 of 3.'

    assert got['afterUndoDrop']['order'] == ['alpha', 'beta', 'gamma']
    assert got['afterUndoKey']['order'] == ['alpha', 'gamma', 'beta']


def test_single_item_and_bounded_subgroups_disable_or_omit_immovable_rows(client_modules):
    got = run_node(client_modules, """
const host = document.createElement('div');
document.body.append(host);

// Single-item list: move buttons are not rendered and grip is disabled.
vs.orderRows(host, ['only'], {
  on: () => true, name: () => 'Hours', example: () => '4 h', locked: () => false,
  move: () => { throw new Error('must not move'); }, toggle: () => {},
});
const single = {
  moves: host.querySelectorAll('.vs-moves').length,
  gripDisabled: !!host.querySelector('.grip')?.disabled,
};

// Person label: Title cannot move; tokens in before and after only move within their own side.
let label = {parts: ['level', 'full', 'number', 'pager'], separator: 'dot', honorific: 'dr'};
const drawLabel = (focus = '') => {
  host.replaceChildren();
  vs.labelBody(host, {
    value: () => label,
    set: (next, f) => { label = next; drawLabel(f); },
    part: p => p,
    preview: l => l.parts.join(' '),
  });
  if (focus) host.querySelector(focus)?.focus();
};
drawLabel();
const labelInitial = host.querySelectorAll('.vs-prop').map(n => ({
  key: n.dataset.part,
  hasMoves: !!n.querySelector('.vs-moves'),
  upDisabled: !!n.querySelector('[data-move="-1"]')?.disabled,
  downDisabled: !!n.querySelector('[data-move="1"]')?.disabled,
  gripDisabled: !!n.querySelector('.grip')?.disabled,
}));

// Move Pager up (swaps with Staff number inside the after side; Title and Rank stay put).
host.querySelector('[data-part="pager"] [data-move="-1"]').click();
flushTimers();
const labelAfter = {
  parts: label.parts,
  focused: document.activeElement?.getAttribute('aria-label') || document.activeElement?.tagName,
  live: document.getElementById('sr-live-polite')?.textContent || '',
};

console.log(JSON.stringify({single, labelInitial, labelAfter}));
""")
    assert got['single'] == {'moves': 0, 'gripDisabled': True}
    assert got['labelInitial'] == [
        {'key': 'title', 'hasMoves': False, 'upDisabled': False, 'downDisabled': False, 'gripDisabled': True},
        {'key': 'level', 'hasMoves': False, 'upDisabled': False, 'downDisabled': False, 'gripDisabled': True},
        {'key': 'number', 'hasMoves': True, 'upDisabled': True, 'downDisabled': False, 'gripDisabled': False},
        {'key': 'pager', 'hasMoves': True, 'upDisabled': False, 'downDisabled': True, 'gripDisabled': False},
    ]
    assert got['labelAfter']['parts'] == ['level', 'full', 'pager', 'number']
    assert got['labelAfter']['focused'] == 'Move Pager down'
    assert got['labelAfter']['live'] == 'Pager moved up to position 1 of 2.'


def test_view_settings_colour_tags_and_reset_undo_flow(client_modules):
    got = run_node(client_modules, """
const panel = document.createElement('div');
document.body.append(panel);
const defaultTags = ['t1', 't2'];
let chosen = [...defaultTags];
let savedCopy = [...defaultTags];
const tagDefs = [
  {id: 't1', name: 'unit_a', active: true},
  {id: 't2', name: 'unit_b', active: true},
  {id: 't3', name: 'unit_c', active: true},
];
let props = [{key: 'label', on: true}, {key: 'time', on: true}, {key: 'location', on: true}, {key: 'service', on: true}];
const defaultProps = props.map(p => ({...p}));
vs.viewSettings({
  name: 'Saved sample', rename: () => {},
  layout: () => 'calendar', layouts: [['calendar', 'Calendar']], layoutHint: () => '', setLayout: () => {},
  range: () => 'week', ranges: [['week', 'Week']], setRange: () => {},
  custom: {value: () => 7, set: () => {}},
  days: {weekdays: () => null, setWeekdays: () => {}, weekStart: () => null, departmentStart: 0, setWeekStart: () => {}, window: () => null, setWindow: () => {}},
  colour: {options: [['type', 'Duty type'], ['tag', 'Tag']], value: () => 'tag', set: () => {},
    tags: {options: () => tagDefs, value: () => chosen, set: ids => { chosen = ids; }, limit: 6}},
  label: {value: () => ({parts: ['full'], separator: 'dot', honorific: 'none'}), set: () => {}, preview: () => 'Name', part: () => ''},
  properties: {value: () => props, set: next => { props = next; }},
  layers: {hint: () => 'Published', build: () => {}},
  saved: () => JSON.stringify(chosen) === JSON.stringify(savedCopy) && JSON.stringify(props) === JSON.stringify(defaultProps) ? 'clean' : 'dirty',
  saveAs: () => {},
  update: async () => { savedCopy = [...chosen]; },
  reset: () => { chosen = [...defaultTags]; props = defaultProps.map(p => ({...p})); },
  sync: () => {},
}, panel, () => {});

// Open Colour by page: only chosen tags get Move up/down; unchosen tag does not.
panel.querySelectorAll('.vs-row').find(b => b.textContent.includes('Colour by')).click();
const tagRowsBefore = panel.querySelectorAll('.vs-prop').map(n => ({
  id: n.dataset.part,
  hasMoves: !!n.querySelector('.vs-moves'),
  upDisabled: !!n.querySelector('[data-move="-1"]')?.disabled,
  downDisabled: !!n.querySelector('[data-move="1"]')?.disabled,
}));

// Tap Move #unit_b up -> swaps chosen order to [t2, t1], focuses Move #unit_b down, marks view dirty.
panel.querySelector('[data-part="t2"] [data-move="-1"]').click();
flushTimers();
const afterTagMove = {
  chosen: [...chosen],
  focused: document.activeElement?.getAttribute('aria-label') || document.activeElement?.tagName,
  hasUpdateBtn: panel.querySelectorAll('button').some(b => b.textContent === 'Update view'),
  live: document.getElementById('sr-live-polite')?.textContent || '',
};

// Reset to default restores the original tag priority order.
panel.querySelectorAll('button').find(b => b.textContent.includes('Reset to default')).click();
const afterReset = {chosen: [...chosen]};

console.log(JSON.stringify({tagRowsBefore, afterTagMove, afterReset}));
""")
    assert got['tagRowsBefore'] == [
        {'id': 't1', 'hasMoves': True, 'upDisabled': True, 'downDisabled': False},
        {'id': 't2', 'hasMoves': True, 'upDisabled': False, 'downDisabled': True},
        {'id': 't3', 'hasMoves': False, 'upDisabled': False, 'downDisabled': False},
    ]
    assert got['afterTagMove'] == {
        'chosen': ['t2', 't1'],
        'focused': 'Move #unit_b down',
        'hasUpdateBtn': True,
        'live': '#unit_b moved up to position 1 of 2.',
    }
    assert got['afterReset'] == {'chosen': ['t1', 't2']}
