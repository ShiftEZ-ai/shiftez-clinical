"""A late answer is drawn into a page still being built (dom.ts `alive`), never dropped for not being on screen yet.

renderPage builds each page detached and shows it only once its build resolves and its skeleton settles (app.ts), so a
read that answers first (a kept reply, a fast server) finds its node not `isConnected`: a guard on attachment drops
the result for good ("Loading the score review…" forever, a hidden Cancel; maintenance traces of run 42835942764). Content
attached in the same task (a dialog, a dock panel, a popover, a hover card) or redrawn only after a user action on a
shown page may keep `isConnected`; those are counted below per file. A new one fails: use `alive(node)`, or add it
here with the reason, in the same change.
"""
import json
import re
import subprocess
from pathlib import Path

from .test_client_app_fragments import cut

SRC = Path(__file__).resolve().parents[1] / 'apps' / 'web' / 'src'

# `if(... x.isConnected ...)` directly followed by a draw.
GUARD = re.compile(r"if\(([^()]|\([^()]*\))*?\b[\w.?]+\.isConnected([^()]|\([^()]*\))*?\)\s*\{?\s*(?:void\s+)?[\w.?]*?"
                   r"(replaceChildren|append|prepend|draw|render\w*|sync|refresh|fill|swap)\(")

ALLOWED = {
    'ai_provider.ts': 2,  # redrawn after a save or a Test (user actions on the shown page)
    'app.ts': 6,  # print dialog; which-rule lookup and rule history (panels, user-run); exceptions table (dock/person panel); inbox popover; outbox paging (user)
    'branding_settings.ts': 1,  # after a save
    'bulk.ts': 1,  # a shown list's redraw (whenPageMounts handles the unshown case)
    'bulk_change.ts': 1,  # dialog
    'date_sets.ts': 1,  # dock panel
    'dom.ts': 1,  # hover card on a shown target
    'fix_list.ts': 2,  # popover
    'forms.ts': 3,  # dialogs and a dock panel
    'integrations.ts': 1,  # after a save
    'loading.ts': 1,  # `!time.isConnected`: appends its own clock once, not a late-answer guard
    'planner_people.ts': 1,  # redraw requested by a later event, never during the build
    'published_changes.ts': 1,  # dock panel
    'rotation_board.ts': 2,  # tabs of a dock panel
    'rule_simplify.ts': 2,  # dock panel
    'sign_in_config.ts': 1,  # after a save
    'table_view.ts': 4,  # after a user's change, save or Undo on a shown table
    'tags.ts': 1,  # dialog preview while typing
}


def guards():
    found = {}
    for path in sorted(SRC.glob('*.ts')):
        if path.name == 'generated.ts':
            continue
        n = sum(1 for _ in GUARD.finditer(path.read_text(encoding='utf-8')))
        if n:
            found[path.name] = n
    return found


def test_no_new_attachment_guard_around_a_late_draw():
    found = guards()
    grown = {f: (n, ALLOWED.get(f, 0)) for f, n in found.items() if n > ALLOWED.get(f, 0)}
    assert not grown, ('An answer drawn only `if(node.isConnected)` is dropped when it lands before renderPage shows the '
                       f'page: use dom.ts alive(node), or list it with its reason. (found, allowed): {grown}')
    shrunk = {f: (found.get(f, 0), n) for f, n in ALLOWED.items() if found.get(f, 0) < n}
    assert not shrunk, f'Lower the allowance to what remains (found, allowed): {shrunk}'


def test_render_page_says_which_page_is_being_built():
    app = (SRC / 'app.ts').read_text(encoding='utf-8')
    assert "const content=el('div',{});buildingPage(content);" in app
    assert 'buildingPage(null)' in app
    assert 'const serial=++renderSerial;buildingPage(null);' in app


def test_deferred_ui_uses_page_mount_lifecycle_without_frame_polling():
    app = (SRC / 'app.ts').read_text(encoding='utf-8')
    bulk = (SRC / 'bulk.ts').read_text(encoding='utf-8')
    side = (SRC / 'side_panel.ts').read_text(encoding='utf-8')

    draft_health = cut(app, r'(function draftHealth\(policy:Row\):HTMLElement\{.*?\n\})\n')
    assert 'whenPageMounts(' in draft_health
    assert 'requestAnimationFrame' not in draft_health
    assert 'shortcut:' not in draft_health

    redraw_settled = cut(bulk, r'(export function redrawWhenSettled\(target:HTMLElement,redraw:\(\)=>unknown\)\{.*?\n\})\n')
    assert 'whenPageMounts(' in redraw_settled
    assert 'requestAnimationFrame' not in redraw_settled
    assert 'shortcut:' not in redraw_settled

    page_panel = cut(side, r'(function pagePanel\(aside:HTMLElement,key:string,dismiss\?:\(\)=>void\)\{.*?\n\})\n')
    assert 'whenPageMounts(' in page_panel
    assert 'requestAnimationFrame' not in page_panel
    assert 'shortcut:' not in page_panel


def _node(script: str):
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=15)
    assert out.returncode == 0, out.stdout + out.stderr
    return json.loads(out.stdout)


_NODE_DOM_PRELUDE = r"""
class FakeNode {
  constructor(tag = 'div') {
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.parentNode = null;
    this._connected = false;
    this.hidden = false;
    this.className = '';
    this.dataset = {};
    this.attrs = {};
    this.listeners = new Map();
    this.style = { setProperty() {} };
  }
  get isConnected() {
    let cur = this;
    while (cur) { if (cur._connected) return true; cur = cur.parentNode; }
    return false;
  }
  set isConnected(v) { this._connected = !!v; }
  append(...nodes) {
    for (const n of nodes) {
      if (n && typeof n === 'object') {
        n.parentNode = this;
        this.children.push(n);
      }
    }
  }
  prepend(...nodes) {
    for (const n of [...nodes].reverse()) {
      if (n && typeof n === 'object') {
        n.parentNode = this;
        this.children.unshift(n);
      }
    }
  }
  remove() {
    if (!this.parentNode) return;
    this.parentNode.children = this.parentNode.children.filter(c => c !== this);
    this.parentNode = null;
  }
  replaceWith(next) {
    if (!this.parentNode) return;
    const i = this.parentNode.children.indexOf(this);
    if (i >= 0) {
      next.parentNode = this.parentNode;
      this.parentNode.children[i] = next;
      this.parentNode = null;
    }
  }
  contains(node) {
    let cur = node;
    while (cur) { if (cur === this) return true; cur = cur.parentNode; }
    return false;
  }
  querySelector() { return null; }
  querySelectorAll() { return []; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k] ?? null; }
  addEventListener(k, fn) { this.listeners.set(k, [...(this.listeners.get(k) || []), fn]); }
  get classList() {
    const self = this;
    return {
      add(...cs) { self.className = [...new Set([...self.className.split(/\s+/).filter(Boolean), ...cs])].join(' '); },
      remove(...cs) { self.className = self.className.split(/\s+/).filter(c => c && !cs.includes(c)).join(' '); },
      contains(c) { return self.className.split(/\s+/).includes(c); },
    };
  }
  getClientRects() { return this.isConnected && !this.hidden ? [{ width: 384, height: 400 }] : []; }
  getBoundingClientRect() { return { width: 384, height: 400 }; }
}
globalThis.Node = FakeNode;
globalThis.Element = FakeNode;
globalThis.HTMLElement = FakeNode;
globalThis.window = {
  addEventListener() {},
  clearTimeout() {},
  setTimeout: () => 0,
  matchMedia: () => ({ matches: false, addEventListener() {} }),
};
globalThis.document = {
  activeElement: null,
  body: Object.assign(new FakeNode('body'), { _connected: true }),
  documentElement: Object.assign(new FakeNode('html'), { _connected: true }),
  createElement: tag => new FakeNode(tag),
  createElementNS: (_ns, tag) => new FakeNode(tag),
  createTextNode: text => ({ textContent: text }),
  querySelector: () => null,
  querySelectorAll: () => [],
  addEventListener() {},
};
globalThis.location = { hash: '#rules/r1' };
globalThis.innerWidth = 1280;
globalThis.requestAnimationFrame = () => { throw new Error('unexpected requestAnimationFrame polling'); };
const flush = async () => { for (let i = 0; i < 6; i++) await Promise.resolve(); };
"""


def test_when_page_mounts_runs_on_mount_and_invalidates_on_abandon_and_reset(client_modules):
    api_uri = (client_modules / 'api.js').as_uri()
    dom_uri = (client_modules / 'dom.js').as_uri()
    got = _node(_NODE_DOM_PRELUDE + f"const api = await import({json.dumps(api_uri)});\nconst dom = await import({json.dumps(dom_uri)});\n" + r"""
// Imported api.js BEFORE dom.js to confirm the circular import never hits a TDZ error.
const events = [];

// 1. Already connected node runs synchronously.
const liveNode = new FakeNode('div');
document.body.append(liveNode);
dom.whenPageMounts(liveNode, () => events.push('live:run'), () => events.push('live:abandon'));

// 2. Detached node inside buildingPage waits until mount, then runs once (no rAF).
const page1 = new FakeNode('div');
const child1 = new FakeNode('div');
page1.append(child1);
dom.buildingPage(page1);
dom.whenPageMounts(child1, () => events.push('p1:run'), () => events.push('p1:abandon'));
// Node created before synchronous append to buildingPage also attaches on mount.
const lateChild1 = new FakeNode('div');
dom.whenPageMounts(lateChild1, () => events.push('p1-late:run'), () => events.push('p1-late:abandon'));
page1.append(lateChild1);
// Node removed from buildingPage before mount is abandoned on mount.
const removed1 = new FakeNode('div');
page1.append(removed1);
dom.whenPageMounts(removed1, () => events.push('p1-removed:run'), () => events.push('p1-removed:abandon'));
await flush();
const beforeMount = [...events];
removed1.remove();
document.body.append(page1);
dom.buildingPage(null);

// 3. Abandoned via buildingPage(null) while detached (skip / error) invalidates immediately.
const page2 = new FakeNode('div');
const child2 = new FakeNode('div');
page2.append(child2);
dom.buildingPage(page2);
dom.whenPageMounts(child2, () => events.push('p2:run'), () => events.push('p2:abandon'));
dom.buildingPage(null);
// Even if somehow connected later, the abandoned waiter never runs.
document.body.append(page2);

// 4. Superseded via buildingPage(nextPage) invalidates previous page immediately.
const page3 = new FakeNode('div');
const child3 = new FakeNode('div');
page3.append(child3);
dom.buildingPage(page3);
dom.whenPageMounts(child3, () => events.push('p3:run'), () => events.push('p3:abandon'));
const page4 = new FakeNode('div');
const child4 = new FakeNode('div');
page4.append(child4);
dom.buildingPage(page4);
dom.whenPageMounts(child4, () => events.push('p4:run'), () => events.push('p4:abandon'));
document.body.append(page4);
dom.buildingPage(null);

// 5. Session reset invalidates pending buildingPage waiters immediately.
const page5 = new FakeNode('div');
const child5 = new FakeNode('div');
page5.append(child5);
dom.buildingPage(page5);
dom.whenPageMounts(child5, () => events.push('p5:run'), () => events.push('p5:abandon'));
api.clearSessionState();
document.body.append(page5);
dom.buildingPage(null);

// 6. Synchronously appended node on an already-mounted live page runs in a microtask.
const liveLater = new FakeNode('div');
dom.whenPageMounts(liveLater, () => events.push('live-later:run'), () => events.push('live-later:abandon'));
document.body.append(liveLater);

// 7. Orphan node never attached is abandoned in a microtask.
const orphan = new FakeNode('div');
dom.whenPageMounts(orphan, () => events.push('orphan:run'), () => events.push('orphan:abandon'));
await flush();

// 8. Node synchronously attached right before a session reset is abandoned in its microtask.
const resetRace = new FakeNode('div');
dom.whenPageMounts(resetRace, () => events.push('reset-race:run'), () => events.push('reset-race:abandon'));
document.body.append(resetRace);
api.clearSessionState();

await flush();
console.log(JSON.stringify({ beforeMount, events }));
""")
    assert got['beforeMount'] == ['live:run']
    assert got['events'] == [
        'live:run',
        'p1:run',
        'p1-removed:abandon',
        'p1-late:run',
        'p2:abandon',
        'p3:abandon',
        'p4:run',
        'p5:abandon',
        'live-later:run',
        'orphan:abandon',
        'reset-race:abandon',
    ], got


def test_redraw_when_settled_follows_page_mount_lifecycle_without_frame_polling(client_modules):
    api_uri = (client_modules / 'api.js').as_uri()
    dom_uri = (client_modules / 'dom.js').as_uri()
    bulk_uri = (client_modules / 'bulk.js').as_uri()
    got = _node(
        _NODE_DOM_PRELUDE
        + f"const api = await import({json.dumps(api_uri)});\nconst dom = await import({json.dumps(dom_uri)});\nconst bulk = await import({json.dumps(bulk_uri)});\n"
        + r"""
const redraws = [];

// A. Proposal settles while target is building -> waits, then redraws once on mount (no rAF).
location.hash = '#rules/a';
const targetA = new FakeNode('div');
dom.buildingPage(targetA);
bulk.markProposing(['rule-a'], true);
bulk.redrawWhenSettled(targetA, () => redraws.push('A'));
bulk.markProposing(['rule-a'], false);
const afterSettleA = [...redraws];
document.body.append(targetA);
dom.buildingPage(null);

// B. Proposal settles while target is building, then target is abandoned -> never redraws.
location.hash = '#rules/b';
const targetB = new FakeNode('div');
dom.buildingPage(targetB);
bulk.markProposing(['rule-b'], true);
bulk.redrawWhenSettled(targetB, () => redraws.push('B'));
bulk.markProposing(['rule-b'], false);
dom.buildingPage(null);
document.body.append(targetB);

// C. Target mounts first, then proposal settles while still connected on same route -> redraws immediately.
location.hash = '#rules/c';
const targetC = new FakeNode('div');
dom.buildingPage(targetC);
bulk.markProposing(['rule-c'], true);
bulk.redrawWhenSettled(targetC, () => redraws.push('C'));
document.body.append(targetC);
dom.buildingPage(null);
const afterMountC = [...redraws];
bulk.markProposing(['rule-c'], false);

// D. Target mounts, then is replaced (detached), then proposal settles -> never redraws.
location.hash = '#rules/d';
const targetD = new FakeNode('div');
dom.buildingPage(targetD);
bulk.markProposing(['rule-d'], true);
bulk.redrawWhenSettled(targetD, () => redraws.push('D'));
document.body.append(targetD);
dom.buildingPage(null);
targetD.remove();
bulk.markProposing(['rule-d'], false);

// E. Target mounts, route changes before settle -> never redraws.
location.hash = '#rules/e';
const targetE = new FakeNode('div');
dom.buildingPage(targetE);
bulk.markProposing(['rule-e'], true);
bulk.redrawWhenSettled(targetE, () => redraws.push('E'));
document.body.append(targetE);
dom.buildingPage(null);
location.hash = '#home';
bulk.markProposing(['rule-e'], false);

// F. Target is abandoned BEFORE proposal settles -> waiter dropped immediately, never redraws.
location.hash = '#rules/f';
const targetF = new FakeNode('div');
dom.buildingPage(targetF);
bulk.markProposing(['rule-f'], true);
bulk.redrawWhenSettled(targetF, () => redraws.push('F'));
dom.buildingPage(null);
document.body.append(targetF);
bulk.markProposing(['rule-f'], false);

// G. Session reset clears pending proposal settle redraws.
location.hash = '#rules/g';
const targetG = new FakeNode('div');
dom.buildingPage(targetG);
bulk.markProposing(['rule-g'], true);
bulk.redrawWhenSettled(targetG, () => redraws.push('G'));
api.clearSessionState();
document.body.append(targetG);
dom.buildingPage(null);
bulk.markProposing(['rule-g'], false);

await flush();
console.log(JSON.stringify({ afterSettleA, afterMountC, redraws }));
""")
    assert got['afterSettleA'] == []
    assert got['afterMountC'] == ['A']
    assert got['redraws'] == ['A', 'C'], got


def test_draft_health_attaches_on_mount_and_drops_abandoned_page(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    draft_health = cut(source, r'\n(function draftHealth\(policy\) \{.*?\n\})\n')
    dom_uri = (client_modules / 'dom.js').as_uri()
    got = _node(
        _NODE_DOM_PRELUDE
        + f"const {{ el, buildingPage, whenPageMounts, alive }} = await import({json.dumps(dom_uri)});\n"
        + r"""
let draftsResolve;
let draftsPromise = new Promise(r => { draftsResolve = r; });
const currentDrafts = () => draftsPromise;
const labelOf = row => row.name;
const button = (label, onClick, _cls, attrs) => Object.assign(el('button', attrs || {}), { textContent: label, onClick });
const sheetSection = (title, action) => Object.assign(el('section', { class: 'rl-sec' }), { title, action });
const focusQuietly = () => {};
const skeleton = () => el('div', {});
const draftMap = () => Promise.resolve({ rules: [], shifts: [], days: [], fresh: true });
const requestBaselineDrift = () => {};
const baselineDriftFor = () => null;
const departmentChanges = () => '';
const refreshDraftBaseline = () => Promise.resolve();
const reportError = () => {};
const driftName = () => '';
const select = () => null;
const showOnPlanner = () => '';
const healthStrip = () => el('div', {});
const readFailed = () => el('div', {});
const draftMaps = new Map();
const reachNow = {};
const refresh = () => Promise.resolve();
"""
        + draft_health
        + r"""
// 1. Detached rule page: currentDrafts resolves while still building -> attaches on mount.
const page1 = new FakeNode('div');
buildingPage(page1);
const slot1 = draftHealth({ id: 'p1', status: 'active', active: true });
page1.append(slot1);
draftsResolve({ drafts: [{ id: 'w1', name: 'Draft Nov' }], chosen: 'w1' });
await flush();
const beforeMount = page1.children[0].className;
document.body.append(page1);
buildingPage(null);
const afterMount = { cls: page1.children[0].className, title: page1.children[0].title };

// 2. Abandoned rule page: currentDrafts resolves while building, page is abandoned -> never attaches.
const page2 = new FakeNode('div');
buildingPage(page2);
const slot2 = draftHealth({ id: 'p2', status: 'active', active: true });
page2.append(slot2);
await flush();
buildingPage(null);
document.body.append(page2);
await flush();
const abandonedCls = page2.children[0].className;

// 3. Already-connected docked panel: attaches immediately when currentDrafts resolves.
const dock = new FakeNode('div');
document.body.append(dock);
const slot3 = draftHealth({ id: 'p3', status: 'active', active: true });
dock.append(slot3);
await flush();
const dockAfter = { cls: dock.children[0].className, title: dock.children[0].title };

console.log(JSON.stringify({ beforeMount, afterMount, abandonedCls, dockAfter }));
""")
    assert got['beforeMount'] == 'rl-health-slot'
    assert got['afterMount'] == {'cls': 'rl-sec', 'title': 'In Draft Nov'}
    assert got['abandonedCls'] == 'rl-health-slot'
    assert got['dockAfter'] == {'cls': 'rl-sec', 'title': 'In Draft Nov'}


def test_page_panel_coordinates_on_mount_and_disconnects_observer_on_abandon(client_modules):
    dom_uri = (client_modules / 'dom.js').as_uri()
    side_uri = (client_modules / 'side_panel.js').as_uri()
    got = _node(
        _NODE_DOM_PRELUDE
        + r"""
const observers = [];
globalThis.MutationObserver = class FakeObserver {
  constructor(cb) { this.cb = cb; this.disconnected = false; this.target = null; observers.push(this); }
  observe(target) { this.target = target; }
  disconnect() { this.disconnected = true; }
  trigger() { if (!this.disconnected) this.cb([]); }
};
"""
        + f"const dom = await import({json.dumps(dom_uri)});\nconst side = await import({json.dumps(side_uri)});\n"
        + r"""
// Build a detached page with a visible page panel, then abandon it: its observer disconnects immediately.
const abandonedPage = new FakeNode('div');
dom.buildingPage(abandonedPage);
const abandonedAside = side.sidePanel(new FakeNode('aside'), { key: 'auto-schedule' });
abandonedPage.append(abandonedAside);
await flush();
const abandonedObs = observers.find(o => o.target === abandonedAside);
const obsBeforeAbandon = abandonedObs.disconnected;
dom.buildingPage(null);
const obsAfterAbandon = abandonedObs.disconnected;

// Build a detached page with a hidden page panel, mount it, then un-hide later: observer stays active while mounted,
// and disconnects if mutated after removal.
const livePage = new FakeNode('div');
dom.buildingPage(livePage);
const hiddenAside = side.sidePanel(new FakeNode('aside'), { key: 'auto-schedule' });
hiddenAside.hidden = true;
livePage.append(hiddenAside);
await flush();
const hiddenObs = observers.find(o => o.target === hiddenAside);
document.body.append(livePage);
dom.buildingPage(null);
const obsAfterMount = hiddenObs.disconnected;
hiddenAside.hidden = false;
hiddenObs.trigger();
const obsWhileConnected = hiddenObs.disconnected;
livePage.remove();
hiddenObs.trigger();
const obsAfterUnmount = hiddenObs.disconnected;

console.log(JSON.stringify({ obsBeforeAbandon, obsAfterAbandon, obsAfterMount, obsWhileConnected, obsAfterUnmount }));
""")
    assert got == {
        'obsBeforeAbandon': False,
        'obsAfterAbandon': True,
        'obsAfterMount': False,
        'obsWhileConnected': False,
        'obsAfterUnmount': True,
    }, got
