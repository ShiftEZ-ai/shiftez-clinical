"""Node unit tests for keyed picker/popover adoption, orphan cleanup, and focus transfer across redraws."""
import json
import subprocess


HARNESS = r"""
class FakeEvent {
  constructor(type, init = {}) {
    this.type = type;
    this.bubbles = !!init.bubbles;
    this.key = init.key || '';
    this.target = init.target || null;
    this.relatedTarget = init.relatedTarget || null;
    this.defaultPrevented = false;
    this.stopped = false;
    this.ctrlKey = !!init.ctrlKey;
    this.metaKey = !!init.metaKey;
    this.altKey = !!init.altKey;
    this.shiftKey = !!init.shiftKey;
  }
  preventDefault() { this.defaultPrevented = true; }
  stopPropagation() { this.stopped = true; }
  stopImmediatePropagation() { this.stopped = true; }
}

class FakeNode {
  constructor(nodeType = 1) {
    this.nodeType = nodeType;
    this.parentNode = null;
    this.childNodes = [];
  }
  get parentElement() { return this.parentNode instanceof FakeElement ? this.parentNode : null; }
  get isConnected() {
    let cur = this;
    while (cur) {
      if (cur === document.body || cur === document.documentElement) return true;
      cur = cur.parentNode;
    }
    return false;
  }
  contains(other) {
    let cur = other;
    while (cur) {
      if (cur === this) return true;
      cur = cur.parentNode;
    }
    return false;
  }
  getRootNode() {
    let cur = this;
    while (cur.parentNode) cur = cur.parentNode;
    return cur;
  }
  remove() {
    if (!this.parentNode) return;
    const wasFocused = document.activeElement && this.contains(document.activeElement);
    const idx = this.parentNode.childNodes.indexOf(this);
    if (idx >= 0) this.parentNode.childNodes.splice(idx, 1);
    this.parentNode = null;
    if (wasFocused) document.activeElement = document.body;
  }
}

class FakeText extends FakeNode {
  constructor(text) { super(3); this.textContent = String(text); }
}

class ClassList {
  constructor(el) { this.el = el; this.set = new Set(); }
  _sync() { this.el.attrs.set('class', [...this.set].join(' ')); }
  _from(val) { this.set = new Set(String(val || '').split(/\s+/).filter(Boolean)); this._sync(); }
  add(...xs) { for (const x of xs) if (x) this.set.add(x); this._sync(); }
  remove(...xs) { for (const x of xs) this.set.delete(x); this._sync(); }
  toggle(x, on) { const next = on === undefined ? !this.set.has(x) : !!on; next ? this.set.add(x) : this.set.delete(x); this._sync(); return next; }
  contains(x) { return this.set.has(x); }
}

function selectorMatches(el, sel) {
  if (!(el instanceof FakeElement)) return false;
  return sel.split(',').map(s => s.trim()).filter(Boolean).some(part => {
    if (part.includes(' ')) return false;
    let rest = part;
    const tagMatch = rest.match(/^([a-zA-Z0-9_-]+)/);
    if (tagMatch) {
      if (el.tagName.toLowerCase() !== tagMatch[1].toLowerCase()) return false;
      rest = rest.slice(tagMatch[1].length);
    }
    const notRe = /:not\(([^)]+)\)/g;
    for (const m of rest.matchAll(notRe)) {
      if (selectorMatches(el, m[1])) return false;
    }
    rest = rest.replace(notRe, '');
    if (rest.includes(':popover-open')) {
      if (!el._popoverOpen) return false;
      rest = rest.replace(':popover-open', '');
    }
    if (rest.includes(':disabled')) {
      if (!el.disabled) return false;
      rest = rest.replace(':disabled', '');
    }
    const classMatches = [...rest.matchAll(/\.([a-zA-Z0-9_-]+)/g)];
    for (const m of classMatches) if (!el.classList.contains(m[1])) return false;
    rest = rest.replace(/\.[a-zA-Z0-9_-]+/g, '');
    const idMatches = [...rest.matchAll(/#([a-zA-Z0-9_-]+)/g)];
    for (const m of idMatches) if (el.id !== m[1]) return false;
    rest = rest.replace(/#[a-zA-Z0-9_-]+/g, '');
    const attrMatches = [...rest.matchAll(/\[([^\]=^$*]+)(?:([*^$]?=)(?:"([^"]*)"|([^\]]*)))?\]/g)];
    for (const m of attrMatches) {
      const [, name, op, quoted, bare] = m;
      const val = quoted !== undefined ? quoted : bare;
      const got = el.getAttribute(name);
      if (!op) { if (got === null) return false; }
      else if (op === '=') { if (got !== val) return false; }
      else if (op === '^=') { if (got === null || !got.startsWith(val)) return false; }
      else if (op === '*=') { if (got === null || !got.includes(val)) return false; }
    }
    return true;
  });
}

class FakeElement extends FakeNode {
  constructor(tag) {
    super(1);
    this.tagName = tag.toUpperCase();
    this.attrs = new Map();
    this.listeners = new Map();
    this.classList = new ClassList(this);
    this.styleMap = new Map();
    this.style = {
      setProperty: (k, v) => this.styleMap.set(k, String(v)),
      removeProperty: (k) => this.styleMap.delete(k),
      getPropertyValue: (k) => this.styleMap.get(k) || '',
    };
    this.dataset = new Proxy({}, {
      get: (_, p) => {
        const attr = 'data-' + String(p).replace(/[A-Z]/g, m => '-' + m.toLowerCase());
        const v = this.attrs.get(attr);
        return v === undefined ? undefined : v;
      },
      set: (_, p, v) => {
        const attr = 'data-' + String(p).replace(/[A-Z]/g, m => '-' + m.toLowerCase());
        this.attrs.set(attr, String(v));
        return true;
      },
      deleteProperty: (_, p) => {
        const attr = 'data-' + String(p).replace(/[A-Z]/g, m => '-' + m.toLowerCase());
        this.attrs.delete(attr);
        return true;
      },
    });
    this.value = '';
    this.checked = false;
    this.disabled = false;
    this.hidden = false;
    this.tabIndex = 0;
    this._popoverOpen = false;
    this._rect = {left: 100, top: 80, right: 220, bottom: 112, width: 120, height: 32};
    this.offsetWidth = 300;
    this.offsetHeight = 200;
    this.clientWidth = 120;
    this.scrollWidth = 120;
    this.selectionStart = 0;
    this.selectionEnd = 0;
  }
  get id() { return this.attrs.get('id') || ''; }
  set id(v) { this.attrs.set('id', String(v)); }
  get className() { return this.attrs.get('class') || ''; }
  set className(v) { this.classList._from(v); }
  get children() { return this.childNodes.filter(n => n instanceof FakeElement); }
  get firstElementChild() { return this.children[0] || null; }
  get previousElementSibling() {
    if (!this.parentNode) return null;
    const kids = this.parentNode.children;
    const i = kids.indexOf(this);
    return i > 0 ? kids[i - 1] : null;
  }
  get textContent() {
    return this.childNodes.map(n => n.textContent || '').join('');
  }
  set textContent(v) {
    this.childNodes = v === '' ? [] : [new FakeText(v)];
    for (const c of this.childNodes) c.parentNode = this;
  }
  setAttribute(k, v) {
    if (k === 'class') this.classList._from(v);
    else this.attrs.set(k, String(v));
  }
  getAttribute(k) { return this.attrs.has(k) ? this.attrs.get(k) : null; }
  hasAttribute(k) { return this.attrs.has(k); }
  removeAttribute(k) { this.attrs.delete(k); }
  append(...nodes) {
    for (const raw of nodes) {
      if (raw === null || raw === undefined || raw === false) continue;
      const n = raw instanceof FakeNode ? raw : new FakeText(raw);
      n.remove();
      n.parentNode = this;
      this.childNodes.push(n);
    }
  }
  after(...nodes) {
    if (!this.parentNode) return;
    let idx = this.parentNode.childNodes.indexOf(this) + 1;
    for (const raw of nodes) {
      const n = raw instanceof FakeNode ? raw : new FakeText(raw);
      n.remove();
      n.parentNode = this.parentNode;
      this.parentNode.childNodes.splice(idx++, 0, n);
    }
  }
  replaceChildren(...nodes) {
    for (const c of [...this.childNodes]) c.remove();
    this.append(...nodes);
  }
  replaceWith(...nodes) {
    if (!this.parentNode) return;
    const parent = this.parentNode;
    const idx = parent.childNodes.indexOf(this);
    const wasFocused = document.activeElement && this.contains(document.activeElement);
    parent.childNodes.splice(idx, 1);
    this.parentNode = null;
    if (wasFocused) document.activeElement = document.body;
    let at = idx;
    for (const raw of nodes) {
      const n = raw instanceof FakeNode ? raw : new FakeText(raw);
      n.remove();
      n.parentNode = parent;
      parent.childNodes.splice(at++, 0, n);
    }
  }
  addEventListener(type, fn, capture = false) {
    const key = type + ':' + (capture ? 'c' : 'b');
    if (!this.listeners.has(key)) this.listeners.set(key, []);
    this.listeners.get(key).push(fn);
  }
  removeEventListener(type, fn, capture = false) {
    const key = type + ':' + (capture ? 'c' : 'b');
    const list = this.listeners.get(key);
    if (!list) return;
    const i = list.indexOf(fn);
    if (i >= 0) list.splice(i, 1);
  }
  dispatchEvent(ev) {
    ev.target = this;
    const chain = [];
    let cur = this;
    while (cur) { chain.push(cur); cur = cur.parentNode; }
    for (const node of [window, document, ...chain.slice().reverse()]) {
      for (const fn of [...(node.listeners?.get(ev.type + ':c') || [])]) {
        fn.call(node, ev);
        if (ev.stopped) return !ev.defaultPrevented;
      }
    }
    for (const node of chain) {
      for (const fn of [...(node.listeners?.get(ev.type + ':b') || [])]) {
        fn.call(node, ev);
        if (ev.stopped) return !ev.defaultPrevented;
      }
      if (!ev.bubbles) break;
    }
    return !ev.defaultPrevented;
  }
  click() { this.dispatchEvent(new FakeEvent('click', {bubbles: true})); }
  focus() {
    if (!this.isConnected || this.disabled) return;
    const prev = document.activeElement;
    document.activeElement = this;
    if (prev && prev !== this && prev instanceof FakeElement) {
      prev.dispatchEvent(new FakeEvent('focusout', {bubbles: true, relatedTarget: this}));
    }
  }
  setSelectionRange(a, b) { this.selectionStart = a; this.selectionEnd = b; }
  scrollIntoView() {}
  showPopover() { this._popoverOpen = true; }
  hidePopover() { this._popoverOpen = false; }
  getBoundingClientRect() { return {...this._rect}; }
  getClientRects() { return this.isConnected && !this.hidden ? [this._rect] : []; }
  matches(sel) { return selectorMatches(this, sel); }
  closest(sel) {
    let cur = this;
    while (cur instanceof FakeElement) {
      if (cur.matches(sel)) return cur;
      cur = cur.parentElement;
    }
    return null;
  }
  querySelectorAll(sel) {
    const out = [];
    const walk = (node) => {
      for (const c of node.childNodes) {
        if (c instanceof FakeElement) {
          if (c.matches(sel)) out.push(c);
          walk(c);
        }
      }
    };
    walk(this);
    return out;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}

class FakeInputElement extends FakeElement {
  constructor() { super('input'); }
  get type() { return this.getAttribute('type') || 'text'; }
  set type(v) { this.setAttribute('type', v); }
}
class FakeTextAreaElement extends FakeElement { constructor() { super('textarea'); } }
class FakeButtonElement extends FakeElement { constructor() { super('button'); } }
class FakeSelectElement extends FakeElement { constructor() { super('select'); } }
class FakeOptionElement extends FakeElement { constructor() { super('option'); } }
class FakeOptGroupElement extends FakeElement { constructor() { super('optgroup'); } }

const rafQueue = [];
globalThis.Node = FakeNode;
globalThis.Element = FakeElement;
globalThis.HTMLElement = FakeElement;
globalThis.HTMLInputElement = FakeInputElement;
globalThis.HTMLTextAreaElement = FakeTextAreaElement;
globalThis.HTMLButtonElement = FakeButtonElement;
globalThis.HTMLSelectElement = FakeSelectElement;
globalThis.HTMLOptionElement = FakeOptionElement;
globalThis.HTMLOptGroupElement = FakeOptGroupElement;
globalThis.Event = FakeEvent;
globalThis.CustomEvent = FakeEvent;
globalThis.CSS = {escape: s => String(s).replace(/([^a-zA-Z0-9_-])/g, '\\$1')};
globalThis.MutationObserver = class { observe() {} disconnect() {} };
globalThis.ResizeObserver = class { observe() {} unobserve() {} disconnect() {} };
globalThis.localStorage = {
  _m: new Map(),
  getItem(k) { return this._m.has(k) ? this._m.get(k) : null; },
  setItem(k, v) { this._m.set(k, String(v)); },
  removeItem(k) { this._m.delete(k); },
};
globalThis.getComputedStyle = () => ({
  getPropertyValue: () => '',
  zIndex: '2200',
  transform: 'none',
  overflowX: 'visible',
  columnGap: '0',
});
globalThis.matchMedia = () => ({matches: false, addEventListener() {}, removeEventListener() {}});
globalThis.innerHeight = 900;
globalThis.innerWidth = 1440;
globalThis.requestAnimationFrame = fn => { rafQueue.push(fn); return rafQueue.length; };
globalThis.cancelAnimationFrame = () => {};
globalThis.flushRaf = () => { while (rafQueue.length) rafQueue.shift()(); };

const winListeners = new Map();
globalThis.window = globalThis;
globalThis.listeners = winListeners;
globalThis.addEventListener = (type, fn, capture = false) => {
  const key = type + ':' + (capture ? 'c' : 'b');
  if (!winListeners.has(key)) winListeners.set(key, []);
  winListeners.get(key).push(fn);
};
globalThis.removeEventListener = (type, fn, capture = false) => {
  const key = type + ':' + (capture ? 'c' : 'b');
  const list = winListeners.get(key);
  if (!list) return;
  const i = list.indexOf(fn);
  if (i >= 0) list.splice(i, 1);
};
globalThis.location = {hash: '#people'};

const docEl = new FakeElement('html');
docEl.clientWidth = 1440;
const body = new FakeElement('body');
docEl.append(body);
const docListeners = new Map();
globalThis.document = {
  documentElement: docEl,
  body,
  activeElement: body,
  listeners: docListeners,
  createElement(tag) {
    const t = tag.toLowerCase();
    if (t === 'input') return new FakeInputElement();
    if (t === 'textarea') return new FakeTextAreaElement();
    if (t === 'button') return new FakeButtonElement();
    if (t === 'select') return new FakeSelectElement();
    if (t === 'option') return new FakeOptionElement();
    if (t === 'optgroup') return new FakeOptGroupElement();
    return new FakeElement(t);
  },
  createElementNS(_, tag) { return new FakeElement(tag); },
  createTextNode(t) { return new FakeText(t); },
  addEventListener(type, fn, capture = false) {
    const key = type + ':' + (capture ? 'c' : 'b');
    if (!docListeners.has(key)) docListeners.set(key, []);
    docListeners.get(key).push(fn);
  },
  removeEventListener(type, fn, capture = false) {
    const key = type + ':' + (capture ? 'c' : 'b');
    const list = docListeners.get(key);
    if (!list) return;
    const i = list.indexOf(fn);
    if (i >= 0) list.splice(i, 1);
  },
  querySelector(sel) { return body.querySelector(sel); },
  querySelectorAll(sel) { return body.querySelectorAll(sel); },
};

globalThis.pressEscape = () => {
  const target = document.activeElement instanceof FakeElement ? document.activeElement : document.body;
  target.dispatchEvent(new FakeEvent('keydown', {key: 'Escape', bubbles: true}));
};
"""


def run_node(client_modules, body):
    script = (
        HARNESS
        + f"\nconst dom = await import({json.dumps((client_modules / 'dom.js').as_uri())});"
        + f"\nconst picker = await import({json.dumps((client_modules / 'picker.js').as_uri())});"
        + "\n"
        + body
        + "\nprocess.exit(0);\n"
    )
    out = subprocess.run(
        ['node', '--input-type=module', '-e', script],
        capture_output=True, text=True, check=True, timeout=20,
    )
    return json.loads(out.stdout)


def test_picker_adopts_replacement_anchor_and_returns_focus_on_escape(client_modules):
    result = run_node(client_modules, r"""
const host = dom.el('div', {class: 'toolbar-host'});
const anchor1 = dom.el('button', {type: 'button', 'data-focus-key': 'col:rank'}, 'Rank');
anchor1._rect = {left: 100, top: 80, right: 200, bottom: 112, width: 100, height: 32};
host.append(anchor1);
document.body.append(host);

const picked = [];
picker.openPicker(anchor1, host, {
  label: 'Rank', key: 'col-picker:rank', multiple: true, selected: new Set(),
  choices: [{value: 'r1', label: 'Rank A'}, {value: 'r2', label: 'Rank B'}],
  onPick: () => {}, onToggle: (vals, on) => picked.push([vals, on]),
});
const panel = document.querySelector('.picker');
const oldExpandedBefore = anchor1.getAttribute('aria-expanded');

// Simulate a toolbar/header redraw that builds replacement before swapping the DOM.
const anchor2 = dom.el('button', {type: 'button', 'data-focus-key': 'col:rank'}, 'Rank (filtered)');
anchor2._rect = {left: 260, top: 96, right: 380, bottom: 128, width: 120, height: 32};
picker.adoptPicker('col-picker:rank', anchor2);
anchor1.replaceWith(anchor2);
dom.closeOrphanPopover();

const afterAdopt = {
  panelConnected: panel.isConnected,
  oldExpanded: anchor1.getAttribute('aria-expanded'),
  oldOpenClass: anchor1.classList.contains('is-open'),
  newExpanded: anchor2.getAttribute('aria-expanded'),
  newOpenClass: anchor2.classList.contains('is-open'),
  panelLeft: panel.style.getPropertyValue('left'),
  searchStillFocused: document.activeElement?.matches('.picker-search'),
};

// Escape closes the adopted picker and returns focus to the live replacement anchor.
pressEscape();
console.log(JSON.stringify({
  oldExpandedBefore,
  afterAdopt,
  panelAfterEscape: !!document.querySelector('.picker'),
  focusedReplacement: document.activeElement === anchor2,
  newExpandedAfterEscape: anchor2.getAttribute('aria-expanded'),
}));
""")
    assert result['oldExpandedBefore'] == 'true'
    assert result['afterAdopt'] == {
        'panelConnected': True,
        'oldExpanded': 'false',
        'oldOpenClass': False,
        'newExpanded': 'true',
        'newOpenClass': True,
        'panelLeft': '260px',
        'searchStillFocused': True,
    }
    assert result['panelAfterEscape'] is False
    assert result['focusedReplacement'] is True
    assert result['newExpandedAfterEscape'] == 'false'


def test_picker_field_says_it_opens_a_dialog_and_controls_it_only_while_open(client_modules):
    """WAI-ARIA APG combobox: a field whose popup is a dialog sets aria-haspopup="dialog" and, while the dialog is
    shown, aria-controls naming it (as the date picker's openers say what they open). A redraw hands both to the
    replacement field; closing drops the reference. A menu button the picker opens from keeps saying it opens a menu."""
    result = run_node(client_modules, r"""
const host = dom.el('div', {class: 'toolbar-host'});
const field = dom.el('button', {type: 'button', 'data-focus-key': 'col:rank'}, 'Rank');
field._rect = {left: 100, top: 80, right: 200, bottom: 112, width: 100, height: 32};
host.append(field);
document.body.append(host);
const attrs = node => ({popup: node.getAttribute('aria-haspopup'), expanded: node.getAttribute('aria-expanded'),
  controls: node.getAttribute('aria-controls')});

picker.openPicker(field, host, {label: 'Rank', key: 'col-picker:rank', multiple: false, selected: new Set(),
  choices: [{value: 'r1', label: 'Rank A'}, {value: 'r2', label: 'Rank B'}], onPick: () => {}});
const panel = document.querySelector('.picker');
const open = {...attrs(field), panelId: panel.getAttribute('id'), panelRole: panel.getAttribute('role')};

const replacement = dom.el('button', {type: 'button', 'data-focus-key': 'col:rank'}, 'Rank (filtered)');
replacement._rect = {left: 260, top: 96, right: 380, bottom: 128, width: 120, height: 32};
picker.adoptPicker('col-picker:rank', replacement);
field.replaceWith(replacement);
dom.closeOrphanPopover();
const adopted = {old: attrs(field), next: attrs(replacement)};
pressEscape();
const closed = attrs(replacement);

const more = dom.el('button', {type: 'button', ...dom.popup('menu')}, 'More');
more._rect = {left: 10, top: 10, right: 60, bottom: 40, width: 50, height: 30};
host.append(more);
const close = picker.openPicker(more, host, {label: 'Swap with', multiple: false, selected: new Set(),
  choices: [{value: 'a', label: 'Fictional A'}], onPick: () => {}});
const menuOpen = {...attrs(more), panelId: document.querySelector('.picker').getAttribute('id')};
close();
console.log(JSON.stringify({open, adopted, closed, menuOpen, menuClosed: attrs(more)}));
""")
    open_ = result['open']
    assert open_['panelRole'] == 'dialog' and open_['panelId']
    assert open_ == {'popup': 'dialog', 'expanded': 'true', 'controls': open_['panelId'],
                     'panelId': open_['panelId'], 'panelRole': 'dialog'}
    assert result['adopted'] == {
        'old': {'popup': 'dialog', 'expanded': 'false', 'controls': None},
        'next': {'popup': 'dialog', 'expanded': 'true', 'controls': open_['panelId']},
    }
    assert result['closed'] == {'popup': 'dialog', 'expanded': 'false', 'controls': None}
    menu = result['menuOpen']
    assert menu['panelId'] and menu['panelId'] != open_['panelId']
    assert menu == {'popup': 'menu', 'expanded': 'true', 'controls': menu['panelId'], 'panelId': menu['panelId']}
    assert result['menuClosed'] == {'popup': 'menu', 'expanded': 'false', 'controls': None}


def test_picker_moves_to_replacement_host_and_routes_callbacks(client_modules):
    result = run_node(client_modules, r"""
const calls = [];
const first = dom.multiPick('Status', [{value: 'a', label: 'Active'}, {value: 'b', label: 'Inactive'}], [], v => calls.push(['first', v]), 'Any', false, undefined, 'col-filter:status');
const container = dom.el('div', {}, first.wrap);
document.body.append(container);
first.open();

// Redraw replaces the entire multiPick wrap with a fresh instance sharing the same key.
const second = dom.multiPick('Status', [{value: 'a', label: 'Active'}, {value: 'b', label: 'Inactive'}], [], v => calls.push(['second', v]), 'Any', false, undefined, 'col-filter:status');
container.replaceChildren(second.wrap);
dom.closeOrphanPopover();

const panel = document.querySelector('.picker');
const secondTrigger = second.wrap.querySelector('button.pick-button');
const movedIntoSecond = second.wrap.contains(panel);
const option = panel.querySelector('[role=option]');
option.click();
pressEscape();

console.log(JSON.stringify({
  movedIntoSecond,
  calls,
  focusedSecond: document.activeElement === secondTrigger,
  secondLabel: secondTrigger.getAttribute('aria-label'),
}));
""")
    assert result['movedIntoSecond'] is True
    assert result['calls'] == [['second', ['a']]]
    assert result['focusedSecond'] is True
    assert result['secondLabel'] == 'Status: Active'


def test_orphan_picker_and_awaited_adoption_cleanup(client_modules):
    result = run_node(client_modules, r"""
const host = dom.el('div', {});
const a = dom.el('button', {type: 'button'}, 'Trigger');
host.append(a);
document.body.append(host);

// Case 1: orphan picker closes immediately on closeOrphanPopover() when no replacement mounts.
picker.openPicker(a, host, {
  label: 'Orphan test', key: 'k-orphan', multiple: false, selected: new Set(),
  choices: [{value: 'x', label: 'X'}], onPick: () => {},
});
a.remove();
dom.closeOrphanPopover();
const closedImmediate = !document.querySelector('.picker');

// Case 2: awaited adoption keeps the picker open until done(), then closes if no replacement arrived.
const b = dom.el('button', {type: 'button'}, 'Late trigger');
host.append(b);
picker.openPicker(b, host, {
  label: 'Late test', key: 'k-late', multiple: false, selected: new Set(),
  choices: [{value: 'x', label: 'X'}], onPick: () => {},
});
const done = picker.awaitPickerAdoption('k-late');
b.remove();
dom.closeOrphanPopover();
const stillOpenWhileAwaited = !!document.querySelector('.picker');
done();
await Promise.resolve();
const closedAfterDone = !document.querySelector('.picker');

console.log(JSON.stringify({closedImmediate, stillOpenWhileAwaited, closedAfterDone}));
""")
    assert result == {
        'closedImmediate': True,
        'stillOpenWhileAwaited': True,
        'closedAfterDone': True,
    }


def test_keep_focus_and_popover_adoption_transfer_on_toolbar_redraw(client_modules):
    result = run_node(client_modules, r"""
const toolbar1 = dom.el('div', {class: 'dt-toolbar'});
const btn1 = dom.el('button', {type: 'button', 'aria-label': 'View settings: Calendar, Week', 'data-focus-key': 'schedule:View settings'}, 'Settings');
btn1._rect = {left: 100, top: 40, right: 140, bottom: 72, width: 40, height: 32};
toolbar1.append(btn1);
const region = dom.el('div', {}, toolbar1);
document.body.append(region);

// Part 1: focused settings button keeps focus across a toolbar redraw even when renamed.
btn1.focus();
let btn2;
dom.keepFocus(region, () => {
  const toolbar2 = dom.el('div', {class: 'dt-toolbar'});
  btn2 = dom.el('button', {type: 'button', 'aria-label': 'View settings: List, Week', 'data-focus-key': 'schedule:View settings'}, 'Settings');
  btn2._rect = {left: 220, top: 40, right: 260, bottom: 72, width: 40, height: 32};
  toolbar2.append(btn2);
  region.replaceChildren(toolbar2);
});
const directFocusTransferred = document.activeElement === btn2;

// Part 2: open settings popover adopts replacement button and Escape returns focus to it.
dom.popover(btn2, p => p.append(dom.el('button', {type: 'button'}, 'Layout option')), {
  label: 'View settings', key: 'schedule:View settings',
});
const pop = document.querySelector('.popover');
const btn3 = dom.el('button', {type: 'button', 'aria-label': 'View settings: Coverage, Week', 'data-focus-key': 'schedule:View settings'}, 'Settings');
btn3._rect = {left: 340, top: 40, right: 380, bottom: 72, width: 40, height: 32};
dom.adoptPopover('schedule:View settings', btn3);
const toolbar3 = dom.el('div', {class: 'dt-toolbar'}, btn3);
dom.keepFocus(region, () => region.replaceChildren(toolbar3));
dom.closeOrphanPopover();

const adopted = {
  popoverOpen: pop.isConnected,
  oldExpanded: btn2.getAttribute('aria-expanded'),
  newExpanded: btn3.getAttribute('aria-expanded'),
  newOpenClass: btn3.classList.contains('is-open'),
};
pressEscape();
const escapeReturnedToReplacement = !document.querySelector('.popover') && document.activeElement === btn3;

// Part 3: orphan keyed popover closes when no replacement mounts.
dom.popover(btn3, p => p.append(dom.el('button', {type: 'button'}, 'Inside')), {
  label: 'View settings', key: 'schedule:View settings',
});
region.replaceChildren();
dom.closeOrphanPopover();
const orphanClosed = !document.querySelector('.popover');

console.log(JSON.stringify({directFocusTransferred, adopted, escapeReturnedToReplacement, orphanClosed}));
""")
    assert result['directFocusTransferred'] is True
    assert result['adopted'] == {
        'popoverOpen': True,
        'oldExpanded': 'false',
        'newExpanded': 'true',
        'newOpenClass': True,
    }
    assert result['escapeReturnedToReplacement'] is True
    assert result['orphanClosed'] is True


def test_a_toolbar_popover_waits_through_a_newer_build_for_its_new_button(client_modules):
    """A view change sends the toolbar to a skeleton while the page builds; a second change starts a newer build before
    the first is shown. The open popover waits through both and moves to the button of the page that is shown."""
    result = run_node(client_modules, r"""
const key = 'schedule:View settings';
const btn1 = dom.el('button', {type: 'button', 'aria-label': 'View settings', 'data-focus-key': key}, 'Settings');
btn1._rect = {left: 100, top: 40, right: 140, bottom: 72, width: 40, height: 32};
const region = dom.el('div', {}, dom.el('div', {class: 'dt-toolbar'}, btn1));
document.body.append(region);
dom.popover(btn1, p => p.append(dom.el('button', {type: 'button'}, 'Layout option')), {label: 'View settings', key});
const pop = document.querySelector('.popover');

// The first build waits for the toolbar's new button and sends the old toolbar to a skeleton.
dom.buildingPage(dom.el('div', {}));
dom.awaitAdoptionOnShow('schedule:');
region.replaceChildren(dom.el('div', {class: 'skeleton'}));
// A newer build replaces it in renderPage's order: buildingPage(null) first (abandoning the first build's wait), then
// the toolbar wait in the same synchronous step, then drawPage's await ensureCatalogues() microtask gap.
dom.buildingPage(null);
const waitToolbar = dom.awaitAdoptionPrefix('schedule:');
await Promise.resolve();
await Promise.resolve();
const openAcrossNullGap = pop.isConnected;
const page2 = dom.el('div', {});
dom.buildingPage(page2);
dom.awaitAdoptionOnShow('schedule:');
await Promise.resolve();
await Promise.resolve();
const openWhileBuilding = pop.isConnected;

// The newer page draws its toolbar and is shown.
const btn2 = dom.el('button', {type: 'button', 'aria-label': 'View settings', 'data-focus-key': key}, 'Settings');
btn2._rect = {left: 100, top: 40, right: 140, bottom: 72, width: 40, height: 32};
page2.append(dom.el('div', {class: 'dt-toolbar'}, btn2));
dom.adoptPopover(key, btn2);
region.replaceChildren(page2);
dom.buildingPage(null);
waitToolbar();
dom.closeOrphanPopover();
await Promise.resolve();

console.log(JSON.stringify({openAcrossNullGap, openWhileBuilding, openAfterShown: pop.isConnected, newExpanded: btn2.getAttribute('aria-expanded')}));
""")
    assert result == {'openAcrossNullGap': True, 'openWhileBuilding': True, 'openAfterShown': True, 'newExpanded': 'true'}


def test_quiet_live_redraw_never_clobbers_live_planner_bar_or_body_skeleton(client_modules):
    """A quiet live-update redraw that may yield to an open toolbar popover/dialog defers top-bar swaps until commit
    and never replaces the live #main .planner-body with a skeleton, while explicit view changes still swap eagerly."""
    from .test_client_app_fragments import cut, node
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    helpers = (
        cut(source, r'\n(function commitPlannerBar\(serial, apply\) \{.*?\n\})\n')
        + cut(source, r'\n(function swapStaleScheduleBody\(serial, target, nextKey, title, shape\) \{.*?\n\})\n')
    )
    got = node(r"""
let quietRenderSerial = 0, deferredPlannerBar = null;
const calls = [], replaced = [];
const skeleton = (shape, label) => ({shape, label});
const viewEl = {dataset: {viewKey: 'w1||list|edit'}};
const staleBody = {
  querySelector: s => s === '#schedule-view' ? viewEl : null,
  replaceChildren: (...nodes) => replaced.push(nodes),
};
const document = {querySelector: s => s === '#main .planner-body' ? staleBody : null};
const target = {contains: () => false};
""" + helpers + r"""
// 1. Quiet live redraw (serial 7): defers bar swap and skips skeleton replacement so a held-back redraw leaves live DOM intact.
quietRenderSerial = 7;
commitPlannerBar(7, () => calls.push('bar-7'));
const quietSwappedSkeleton = swapStaleScheduleBody(7, target, 'w1||timeline|edit', 'Draft', 'timeline');
const afterQuiet = {calls: [...calls], deferredSerial: deferredPlannerBar?.serial ?? null, quietSwappedSkeleton, replaced: replaced.length};

// 2. If the quiet redraw commits (not held back), applying deferredPlannerBar runs the bar swap once.
deferredPlannerBar.apply();
const afterCommit = [...calls];

// 3. Explicit user view change (serial 8, quietRenderSerial = 0): swaps bar and stale body skeleton immediately.
quietRenderSerial = 0; deferredPlannerBar = null;
commitPlannerBar(8, () => calls.push('bar-8'));
const explicitSwappedSkeleton = swapStaleScheduleBody(8, target, 'w1||timeline|edit', 'Draft', 'timeline');
console.log(JSON.stringify({afterQuiet, afterCommit, calls, explicitSwappedSkeleton, replaced}));
""")
    assert got == {
        'afterQuiet': {'calls': [], 'deferredSerial': 7, 'quietSwappedSkeleton': False, 'replaced': 0},
        'afterCommit': ['bar-7'],
        'calls': ['bar-7', 'bar-8'],
        'explicitSwappedSkeleton': True,
        'replaced': [[{'shape': 'timeline', 'label': 'Loading Draft…'}]],
    }, got


def test_awaited_popover_adoption_survives_async_reload_and_cleans_up_on_abort(client_modules):
    result = run_node(client_modules, r"""
const key = 'rotation-board:View settings';
const host = dom.el('div', {});
const btn1 = dom.el('button', {type: 'button', 'aria-label': 'View settings'}, 'Settings');
btn1._rect = {left: 100, top: 40, right: 140, bottom: 72, width: 40, height: 32};
host.append(btn1);
document.body.append(host);

// Case 1: async reload detaches old button while awaited; replacement adopts cleanly.
dom.popover(btn1, p => p.append(dom.el('button', {type: 'button'}, '6 months')), {label: 'View settings', key});
const pop = document.querySelector('.popover');
const release1 = dom.awaitAdoption(key);
host.replaceChildren();
dom.closeOrphanPopover();
for (const fn of rafQueue.splice(0)) fn();
const openWhileReloading = !!pop?.isConnected;

const btn2 = dom.el('button', {type: 'button', 'aria-label': 'View settings'}, 'Settings');
btn2._rect = {left: 200, top: 40, right: 240, bottom: 72, width: 40, height: 32};
dom.adoptPopover(key, btn2);
host.append(btn2);
release1();
dom.closeOrphanPopover();
await Promise.resolve();
const adoptedAfterReload = {
  open: !!pop?.isConnected,
  oldExpanded: btn1.getAttribute('aria-expanded'),
  newExpanded: btn2.getAttribute('aria-expanded'),
};

// Case 2: failed or cancelled reload releases adoption without a replacement; popover closes cleanly.
const release2 = dom.awaitAdoption(key);
host.replaceChildren();
dom.closeOrphanPopover();
const openBeforeAbort = !!pop?.isConnected;
release2();
await Promise.resolve();
const closedAfterAbort = !document.querySelector('.popover');

console.log(JSON.stringify({openWhileReloading, adoptedAfterReload, openBeforeAbort, closedAfterAbort}));
process.exit(0);
""")
    assert result == {
        'openWhileReloading': True,
        'adoptedAfterReload': {'open': True, 'oldExpanded': 'false', 'newExpanded': 'true'},
        'openBeforeAbort': True,
        'closedAfterAbort': True,
    }


def test_page_side_panel_redraw_preserves_hover_while_fresh_open_suppresses_it(client_modules):
    side_panel_uri = (client_modules / 'side_panel.js').as_uri()
    result = run_node(client_modules, f"""
const observers = [];
globalThis.MutationObserver = class {{
  constructor(cb) {{ this.cb = cb; this.target = null; this.opts = null; }}
  observe(target, opts) {{ this.target = target; this.opts = opts || {{}}; observers.push(this); }}
  disconnect() {{ const i = observers.indexOf(this); if (i >= 0) observers.splice(i, 1); }}
}};
const notifyChildList = parent => queueMicrotask(() => {{
  for (const obs of [...observers]) if (obs.target === parent && obs.opts.childList) obs.cb([{{type: 'childList', target: parent}}]);
}});
const origRemove = FakeNode.prototype.remove;
FakeNode.prototype.remove = function() {{
  const p = this.parentNode;
  origRemove.call(this);
  if (p) notifyChildList(p);
}};
FakeElement.prototype.prepend = function(...nodes) {{
  for (const raw of nodes.reverse()) {{
    const n = raw instanceof FakeNode ? raw : new FakeText(raw);
    n.remove();
    n.parentNode = this;
    this.childNodes.unshift(n);
  }}
}};
document.elementFromPoint = () => null;
const sp = await import({json.dumps(side_panel_uri)});

const chip = dom.el('button', {{type: 'button', class: 'pg-chip'}}, 'Duty');
chip._rect = {{left: 20, top: 20, right: 80, bottom: 44, width: 60, height: 24}};
dom.hoverCard(chip, () => [dom.el('div', {{}}, 'Card')], 0);
const stage = dom.el('div', {{}});
document.body.append(chip, stage);

const openCard = async () => {{
  dom.showHoverOn(chip);
  await new Promise(r => setTimeout(r, 15));
  return dom.openCardTarget() === chip;
}};

// 1. Fresh open of a page side panel suppresses the active hover card.
const hadBeforeFresh = await openCard();
const aside1 = sp.sidePanel(dom.el('aside', {{'aria-label': 'Rules in this rota'}}), {{key: 'rules-in-context'}});
stage.append(aside1);
await Promise.resolve();
const suppressedOnFreshOpen = dom.openCardTarget() === null;

// 2. Live off-screen redraw of the already-visible page panel preserves the active hover card.
const hadBeforeRedraw = await openCard();
const nextPage = dom.el('div', {{}});
dom.buildingPage(nextPage);
const aside2 = sp.sidePanel(dom.el('aside', {{'aria-label': 'Rules in this rota'}}), {{key: 'rules-in-context'}});
nextPage.append(aside2);
stage.replaceChildren(nextPage);
dom.buildingPage(null);
await Promise.resolve();
const preservedOnRedraw = dom.openCardTarget() === chip;

// 3. Closing the panel and opening it again suppresses the active hover card.
aside2.remove();
await Promise.resolve();
const hadBeforeReopen = await openCard();
const aside3 = sp.sidePanel(dom.el('aside', {{'aria-label': 'Rules in this rota'}}), {{key: 'rules-in-context'}});
stage.append(aside3);
await Promise.resolve();
const suppressedOnReopen = dom.openCardTarget() === null;

console.log(JSON.stringify({{
  hadBeforeFresh, suppressedOnFreshOpen,
  hadBeforeRedraw, preservedOnRedraw,
  hadBeforeReopen, suppressedOnReopen,
}}));
""")
    assert result == {
        'hadBeforeFresh': True,
        'suppressedOnFreshOpen': True,
        'hadBeforeRedraw': True,
        'preservedOnRedraw': True,
        'hadBeforeReopen': True,
        'suppressedOnReopen': True,
    }
