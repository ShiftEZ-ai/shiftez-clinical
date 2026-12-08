"""Unit tests for shared ReadOutcome (api.ts), unavailableNote (dom.ts), and dataHealth outcome handling."""
import json
import subprocess


def _run_node(script: str):
    done = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=20)
    assert done.returncode == 0, f'stdout:\n{done.stdout}\nstderr:\n{done.stderr}'


def test_read_outcome_classifies_loaded_empty_unavailable_and_propagates_session_changed(client_modules):
    api_uri = json.dumps((client_modules / 'api.js').as_uri())
    script = f"""
import assert from 'node:assert/strict';
const api = await import({api_uri});

const loaded = await api.readOutcome(async () => ['a']);
assert.deepEqual(loaded, {{status: 'loaded', data: ['a']}});
assert.equal(api.isUnavailable(loaded), false);
assert.deepEqual(api.outcomeData(loaded), ['a']);

const emptyArr = await api.readOutcome(async () => []);
assert.deepEqual(emptyArr, {{status: 'empty', data: []}});
assert.deepEqual(api.outcomeData(emptyArr), []);

const customEmpty = await api.readOutcome(async () => ({{items: []}}), v => v.items.length === 0);
assert.equal(customEmpty.status, 'empty');

const boom = new api.ApiError('SERVER_ERROR', 'The service had a problem.', 500);
const failed = await api.readOutcome(async () => {{ throw boom; }});
assert.equal(failed.status, 'unavailable');
assert.equal(failed.error, boom);
assert.equal('last' in failed, false);
assert.equal(api.isUnavailable(failed), true);
assert.equal(api.outcomeData(failed), undefined);

const stale = await api.readOutcome(async () => {{ throw boom; }}, v => v.length === 0, ['kept']);
assert.equal(stale.status, 'unavailable');
assert.equal(stale.error, boom);
assert.deepEqual(stale.last, ['kept']);
assert.deepEqual(api.outcomeData(stale), ['kept']);

for (const code of ['SESSION_CHANGED', 'PAGE_LEFT']) {{
  const sc = new api.ApiError(code, 'left', 0);
  await assert.rejects(() => api.readOutcome(async () => {{ throw sc; }}), err => err === sc);
}}
"""
    _run_node(script)


def test_unavailable_note_variants_and_refusal_behavior(client_modules):
    api_uri = json.dumps((client_modules / 'api.js').as_uri())
    dom_uri = json.dumps((client_modules / 'dom.js').as_uri())
    script = f"""
import assert from 'node:assert/strict';

class FakeNode {{
  constructor(tag) {{
    this.tagName = tag.toUpperCase();
    this.attrs = new Map();
    this.children = [];
    this.listeners = new Map();
    this.parentElement = null;
    this.isConnected = true;
    this.classList = {{
      _set: new Set(),
      add: (...xs) => xs.forEach(x => this.classList._set.add(x)),
      contains: x => this.classList._set.has(x),
      toggle: (x, on) => (on ? this.classList._set.add(x) : this.classList._set.delete(x)),
    }};
  }}
  set className(v) {{ this.classList._set = new Set(String(v || '').split(/\\s+/).filter(Boolean)); }}
  get className() {{ return [...this.classList._set].join(' '); }}
  setAttribute(k, v) {{ this.attrs.set(k, String(v)); }}
  getAttribute(k) {{ return this.attrs.get(k) ?? null; }}
  addEventListener(k, fn) {{ this.listeners.set(k, [...(this.listeners.get(k) || []), fn]); }}
  append(...nodes) {{
    for (const n of nodes) {{
      if (n && typeof n === 'object') n.parentElement = this;
      this.children.push(n);
    }}
  }}
  get firstChild() {{ return this.children[0] ?? null; }}
  after(...nodes) {{
    if (!this.parentElement) return;
    const i = this.parentElement.children.indexOf(this);
    for (const n of nodes) if (n && typeof n === 'object') n.parentElement = this.parentElement;
    this.parentElement.children.splice(i + 1, 0, ...nodes);
  }}
  get textContent() {{
    return this.children.map(c => typeof c === 'string' ? c : (c && typeof c === 'object' ? c.textContent : '')).join('');
  }}
  set textContent(v) {{
    this.children = v === '' || v == null ? [] : [String(v)];
  }}
  querySelectorAll(sel) {{ return []; }}
}}
class FakeText {{
  constructor(t) {{ this.textContent = String(t); this.parentElement = null; }}
  after(...nodes) {{
    if (!this.parentElement) return;
    const i = this.parentElement.children.indexOf(this);
    for (const n of nodes) if (n && typeof n === 'object') n.parentElement = this.parentElement;
    this.parentElement.children.splice(i + 1, 0, ...nodes);
  }}
}}
globalThis.Node = FakeNode;
globalThis.HTMLElement = FakeNode;
globalThis.Element = FakeNode;
globalThis.document = {{
  body: new FakeNode('body'),
  createElement: tag => new FakeNode(tag),
  createElementNS: (_ns, tag) => new FakeNode(tag),
  createTextNode: text => new FakeText(text),
  getElementById: () => null,
  querySelector: () => null,
}};
globalThis.location = {{ hash: '#home' }};
globalThis.window = {{ addEventListener() {{}}, dispatchEvent() {{}}, setTimeout, clearTimeout }};

const api = await import({api_uri});
const dom = await import({dom_uri});

let retried = 0;
const err = new api.ApiError('SERVER_ERROR', 'The service had a problem.', 500);
const primary = dom.unavailableNote('saved views', err, {{ retry: () => {{ retried++; }}, what: 'saved views', compact: true }});
assert.equal(primary.classList.contains('read-unavailable'), true);
assert.equal(primary.classList.contains('read-failed'), true);
assert.equal(primary.classList.contains('is-compact'), true);
assert.equal(primary.getAttribute('role'), 'alert');
assert.match(primary.textContent, /Couldn’t load saved views\\./);
const retryBtn = primary.children.find(c => c instanceof FakeNode && c.tagName === 'BUTTON');
assert.ok(retryBtn);
assert.equal(retryBtn.getAttribute('aria-label'), 'Retry loading saved views');

const stale = dom.unavailableNote('recent calls', err, {{ retry: () => {{ retried++; }}, what: 'recent calls', stale: true, after: 'Showing earlier results.' }});
assert.equal(stale.classList.contains('read-unavailable'), true);
assert.equal(stale.classList.contains('is-stale'), true);
assert.equal(stale.classList.contains('warning'), true);
assert.equal(stale.getAttribute('role'), 'status');
assert.match(stale.textContent, /Showing earlier results\\./);

const forbidden = new api.ApiError('FORBIDDEN', 'Forbidden', 403);
const denied = dom.unavailableNote('saved views', forbidden, {{ retry: () => {{ retried++; }}, stale: true }});
assert.equal(denied.textContent, dom.ROLE_REFUSED);
assert.equal(denied.children.some(c => c instanceof FakeNode && c.tagName === 'BUTTON'), false);
"""
    _run_node(script)


def test_data_health_accepts_read_outcome_clashes(client_modules):
    setup_uri = json.dumps((client_modules / 'setup_guide.js').as_uri())
    script = f"""
import assert from 'node:assert/strict';
const setup = await import({setup_uri});

const ctx = {{
  me: {{ organisation: {{ timezone: 'UTC' }} }},
  catalogues: {{
    people: [],
    eligibilities: [],
    policies: [],
    categories: [{{ id: 'c1', active: true }}],
    services: [{{ id: 's1', active: true }}],
  }},
}};
const open = {{ catalogue() {{}}, page() {{}} }};
const clash = [{{ short_code: 'R1', ranks: [{{ id: 'c1', name: 'rank a' }}, {{ id: 'c2', name: 'rank b' }}] }}];

const loaded = setup.dataHealth(ctx, open, {{ status: 'loaded', data: clash }});
assert.equal(loaded.length, 1);
assert.equal(loaded[0].title, 'Ranks sharing a short code');

const empty = setup.dataHealth(ctx, open, {{ status: 'empty', data: [] }});
assert.equal(empty.length, 0);

const unavailWithLast = setup.dataHealth(ctx, open, {{ status: 'unavailable', error: new Error('down'), last: clash }});
assert.equal(unavailWithLast.length, 1);

const unavailNoLast = setup.dataHealth(ctx, open, {{ status: 'unavailable', error: new Error('down') }});
assert.equal(unavailNoLast.length, 0);
"""
    _run_node(script)
