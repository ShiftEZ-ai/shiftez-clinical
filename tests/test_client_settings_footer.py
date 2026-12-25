"""Client unit tests for left-side status footer across the four Configuration settings screens:
1. The settings sections (department, swaps, sessions…) are in tests/test_client_settings_sections.py.
2. Sign-in: "Saved" / "Saved HH:MM", live "Unsaved changes" on edits, in-place update without duplicating
   .footer-status on Discard / Save / Undo while lifted into .app-footer .page-status, and clean screen switch.
3. Setup guide: required steps completed out of total ("N of M steps done", matching setupSteps), lifted into footer.
4. Notifications: enabled event count ("N of M on", or "Alerts off · N of M on" when alerts are off), updating live
   when the master switch, per-event alert select, or email toggle flips, and updating in place on Discard / Save.
5. Session reset clears recorded settings save timestamps so a new session never sees an earlier account's save time.
"""
import json
import subprocess

from tests.test_client_settings_sections import DEPT_DOM

FOOTER_DOM = DEPT_DOM + r"""
globalThis.Element = N;
globalThis.HTMLElement = N;
globalThis.HTMLButtonElement = N;
globalThis.Node = N;
globalThis.requestAnimationFrame = cb => { cb(0); return 1; };
globalThis.cancelAnimationFrame = () => {};
globalThis.window.matchMedia = () => ({matches: false, addEventListener() {}, removeEventListener() {}});
globalThis.window.requestAnimationFrame = globalThis.requestAnimationFrame;
globalThis.window.cancelAnimationFrame = globalThis.cancelAnimationFrame;
globalThis.innerWidth = 1440;
globalThis.innerHeight = 900;
Object.defineProperty(globalThis, 'navigator', {value: {userAgent: 'Node', platform: 'Linux', maxTouchPoints: 0}, configurable: true});
N.prototype.showModal = function () { this.attrs.open = ''; };
N.prototype.close = function () { delete this.attrs.open; this.dispatchEvent(new Event('close')); };
N.prototype.focus = function () { document.activeElement = this; };
N.prototype.getClientRects = function () { return this.isConnected && !this.hidden ? [{width: 120, height: 24}] : []; };
N.prototype.getBoundingClientRect = function () { return {left: 0, top: 0, right: 120, bottom: 24, width: 120, height: 24}; };
Object.defineProperty(N.prototype, 'offsetWidth', {get() { return 120; }, configurable: true});
Object.defineProperty(N.prototype, 'clientWidth', {get() { return 1200; }, configurable: true});
Object.defineProperty(N.prototype, 'lastChild', {get() { return this.kids[this.kids.length - 1] || null; }, configurable: true});
Object.defineProperty(N.prototype, 'firstChild', {get() { return this.kids[0] || null; }, configurable: true});
const _baseMatches = N.prototype.matches;
N.prototype.matches = function (sel) {
  const s = sel.trim();
  if (s === 'dialog:modal' || s === 'dialog[open]') return this.tagName === 'DIALOG' && 'open' in this.attrs;
  if (s.startsWith(':scope>')) {
    const rest = s.slice(7).trim();
    return _baseMatches.call(this, rest);
  }
  return _baseMatches.call(this, s);
};
const _baseQuery = N.prototype.querySelector;
N.prototype.querySelector = function (sel) {
  const s = sel.trim();
  if (s.startsWith(':scope>')) {
    const rest = s.slice(7).trim();
    return this.kids.find(k => k instanceof N && k.tagName !== '#text' && k.matches(rest)) || null;
  }
  return _baseQuery.call(this, s);
};
const _baseQueryAll = N.prototype.querySelectorAll;
N.prototype.querySelectorAll = function (sel) {
  const s = sel.trim();
  if (s.startsWith(':scope>')) {
    const rest = s.slice(7).trim();
    return this.kids.filter(k => k instanceof N && k.tagName !== '#text' && k.matches(rest));
  }
  return _baseQueryAll.call(this, s);
};
document.querySelector = sel => document.body.querySelector(sel);
document.querySelectorAll = sel => document.body.querySelectorAll(sel);
document.createComment = text => new N('#comment', text);
N.prototype.before = function (...ns) {
  const p = this.parentElement;
  if (!p) return;
  const i = p.kids.indexOf(this);
  if (i < 0) return;
  const adopted = ns.map(n => {
    const node = typeof n === 'string' ? new N('#text', n) : n;
    node.remove();
    node.parentElement = p;
    return node;
  });
  p.kids.splice(i, 0, ...adopted);
};
const _installFooterShell = () => {
  const appFooter = document.createElement('footer');
  appFooter.className = 'app-footer';
  const pageStatus = document.createElement('div');
  pageStatus.className = 'page-status';
  appFooter.append(pageStatus);
  document.body.append(appFooter);
  return {appFooter, pageStatus};
};
"""


def _run_node(script: str):
    run = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stdout + run.stderr
    return json.loads(run.stdout.strip().splitlines()[-1])


def test_sign_in_settings_footer_status_dirty_discard_save_and_no_leak(client_modules):
    script = FOOTER_DOM + f"""
const domUrl = {json.dumps((client_modules / 'dom.js').as_uri())};
const signInUrl = {json.dumps((client_modules / 'sign_in_config.js').as_uri())};
const dom = await import(domUrl);
const {{signInConfigPage}} = await import(signInUrl);
const {{el, footerStatus, liftFooterStatus, setWeekStart, unsavedSettings}} = dom;

setWeekStart(6, 'UTC');
const {{pageStatus}} = _installFooterShell();

let serverState = {{
  mode: 'password_only',
  remember_me_days: 30,
  institutional_enabled: false,
  issuer: '',
  discovery_url: '',
  client_id: '',
  scopes: ['openid', 'profile', 'email'],
  username_claim: 'preferred_username',
  email_claim: 'email',
  groups_claim: 'groups',
  allowed_domains: [],
  allowed_hosts: [],
  institutional_bindings: [],
  revision: 2,
  redirect_uri: 'http://localhost/auth/oidc/callback',
  client_secret_set: false,
  key_configured: true,
  can_undo: false,
}};

let resolvePut;
const putDone = new Promise(r => {{ resolvePut = r; }});
globalThis.fetch = async (url, init = {{}}) => {{
  const path = String(url);
  if (path.endsWith('/api/admin/auth-config') && (!init.method || init.method === 'GET')) {{
    return new Response(JSON.stringify(serverState), {{status: 200, headers: {{'content-type': 'application/json'}}}});
  }}
  if (path.endsWith('/api/access')) {{
    return new Response(JSON.stringify({{identities: []}}), {{status: 200, headers: {{'content-type': 'application/json'}}}});
  }}
  if (path.endsWith('/api/admin/auth-config') && init.method === 'PUT') {{
    const body = JSON.parse(String(init.body || '{{}}'));
    serverState = {{...serverState, ...body, revision: serverState.revision + 1, can_undo: true, updated_at: '2026-10-10T14:20:00Z'}};
    resolvePut();
    return new Response(JSON.stringify(serverState), {{status: 200, headers: {{'content-type': 'application/json'}}}});
  }}
  return new Response(JSON.stringify({{}}), {{status: 200, headers: {{'content-type': 'application/json'}}}});
}};

const pane = el('div', {{class: 'config-pane'}});
const named = name => {{const l = pane.querySelectorAll('label').find(l => l.textContent.trim() === name); return pane.querySelectorAll('input').find(i => i.id === l.getAttribute('for'));}};
let leaveFn = null;
await signInConfigPage(pane, fn => {{ leaveFn = fn; }});
liftFooterStatus(pane);
document.body.append(pane);

const initialText = pageStatus.textContent.trim();
const initialFootersInPane = pane.querySelectorAll('.footer-status').length;

// Edit Remember me days -> live "Unsaved changes".
const daysInput = named('Remember me for');
daysInput.value = '14';
daysInput.dispatchEvent(new Event('input', {{bubbles: true}}));
const dirtyText = pageStatus.textContent.trim();

// What the page would give back should it have to go: every change by name, and never the secret typed.
named('Client secret').value = 'synthetic-secret-value';
named('Client secret').dispatchEvent(new Event('input', {{bubbles: true}}));
const kept = unsavedSettings.get(pane.querySelector('.save-bar button.primary'));

// Armed Discard (two clicks) redraws in place, keeps footer lifted, restores "Saved".
const discardBtn = pane.querySelector('.save-bar').querySelectorAll('button').find(b => b.textContent.trim() === 'Discard');
discardBtn.click();
discardBtn.click();
const afterDiscardText = pageStatus.textContent.trim();
const footersInPaneAfterDiscard = pane.querySelectorAll('.footer-status').length;

// Edit again and save through the armed confirmation dialog -> "Saved 14:20".
const daysInput2 = named('Remember me for');
daysInput2.value = '21';
daysInput2.dispatchEvent(new Event('input', {{bubbles: true}}));
const dirtyAgain = pageStatus.textContent.trim();
pane.querySelector('.save-bar button.primary').click();
const dialog = document.body.querySelector('dialog');
const reasonBox = dialog.querySelector('textarea');
reasonBox.value = 'Adjust session lifetime';
const submitBtn = dialog.querySelector('button[type="submit"]');
submitBtn.click();
submitBtn.click();
// Dispatch form submit as a browser does when an armed submit button is confirmed.
dialog.querySelector('form').dispatchEvent(new Event('submit', {{bubbles: true, cancelable: true}}));
await putDone;
for (let i = 0; i < 40 && pageStatus.textContent.trim() === 'Unsaved changes'; i++) {{
  await new Promise(r => setTimeout(r, 10));
}}
const afterSaveText = pageStatus.textContent.trim();
const footersInPaneAfterSave = pane.querySelectorAll('.footer-status').length;

// Switching away replaces the footer with no stale leak.
const otherPage = el('div', {{}}, footerStatus(el('span', {{class: 'muted'}}, '4 duty types')));
liftFooterStatus(otherPage);
const afterSwitch = pageStatus.textContent.trim();

console.log(JSON.stringify({{
  initialText, initialFootersInPane, dirtyText, afterDiscardText, footersInPaneAfterDiscard,
  dirtyAgain, afterSaveText, footersInPaneAfterSave, afterSwitch, kept,
}}));
process.exit(0);
"""
    got = _run_node(script)
    assert got == {
        'initialText': 'Saved',
        'initialFootersInPane': 0,
        'dirtyText': 'Unsaved changes',
        'afterDiscardText': 'Saved',
        'footersInPaneAfterDiscard': 0,
        'dirtyAgain': 'Unsaved changes',
        'afterSaveText': 'Saved 14:20',
        'footersInPaneAfterSave': 0,
        'afterSwitch': '4 duty types',
        'kept': ['Remember me for: 14 days', 'Client secret: New value'],
    }


def test_setup_guide_footer_shows_required_steps_done_of_total(client_modules):
    script = FOOTER_DOM + f"""
const domUrl = {json.dumps((client_modules / 'dom.js').as_uri())};
const guideUrl = {json.dumps((client_modules / 'setup_guide.js').as_uri())};
const dom = await import(domUrl);
const {{setupGuidePage, setupSteps, setupFooterText}} = await import(guideUrl);
const {{el, footerStatus, liftFooterStatus}} = dom;

const {{pageStatus}} = _installFooterShell();
const setupCtx = {{
  me: {{organisation: {{timezone: 'UTC'}}}},
  catalogues: {{
    location_types: [{{id: 'lt1'}}],
    locations: [{{id: 'l1'}}],
    services: [{{id: 's1', calendar_id: 'cal1'}}, {{id: 's2', calendar_id: null}}],
    operating_calendars: [{{id: 'cal1'}}],
    assignment_types: [{{id: 'at1'}}],
    categories: [],
    people: [],
    policies: [],
    recurring_series: [{{id: 'rs1'}}],
    department_content: [{{id: 'dc1'}}],
  }},
}};
const open = {{catalogue: () => {{}}, page: () => {{}}}};
const steps = setupSteps(setupCtx, open, 0);
const pane = el('div', {{class: 'config-pane'}});
setupGuidePage(pane, steps, []);
liftFooterStatus(pane);

// 4 required done (location_types, locations, services, types); hours has missing service so not done; optional steps excluded.
const partialText = pageStatus.textContent.trim();

// All required steps done (9 of 9, including first rota).
const fullCtx = {{
  me: {{organisation: {{timezone: 'UTC'}}}},
  catalogues: {{
    location_types: [{{id: 'lt1'}}],
    locations: [{{id: 'l1'}}],
    services: [{{id: 's1', calendar_id: 'cal1'}}],
    operating_calendars: [{{id: 'cal1'}}],
    assignment_types: [{{id: 'at1'}}],
    categories: [{{id: 'c1'}}],
    people: [{{id: 'p1'}}],
    policies: [{{id: 'pol1', work_limit: {{mandatory: true, starts_on: null, ends_on: null}}}}],
    recurring_series: [],
    department_content: [],
  }},
}};
const fullPane = el('div', {{class: 'config-pane'}});
setupGuidePage(fullPane, setupSteps(fullCtx, open, 1), []);
liftFooterStatus(fullPane);
const completeText = pageStatus.textContent.trim();

// A department in use whose only rule limits no rest or hours: worth adding, not counted as setup left to do.
const worthPane = el('div', {{class: 'config-pane'}});
setupGuidePage(worthPane, setupSteps({{...fullCtx, catalogues: {{...fullCtx.catalogues, policies: [{{id: 'fair'}}]}}}}, open, 1), []);
liftFooterStatus(worthPane);
const worthText = pageStatus.textContent.trim();

// Singular step phrasing edge case.
const singularText = setupFooterText([{{id: 'only', title: 'Only', why: '', icon: 'grid', count: 1, unit: 'items', goLabel: 'Add'}}]);

// Switching away replaces the footer cleanly.
liftFooterStatus(el('div', {{}}, footerStatus(el('span', {{class: 'muted'}}, '5 ranks'))));
const afterSwitch = pageStatus.textContent.trim();

console.log(JSON.stringify({{partialText, completeText, worthText, singularText, afterSwitch}}));
process.exit(0);
"""
    got = _run_node(script)
    assert got == {
        'partialText': '4 of 9 steps done',
        'completeText': '9 of 9 steps done',
        'worthText': '8 of 8 steps done',
        'singularText': '1 of 1 step done',
        'afterSwitch': '5 ranks',
    }


def test_notifications_footer_counts_enabled_and_updates_live_on_toggles(client_modules):
    script = FOOTER_DOM + f"""
const domUrl = {json.dumps((client_modules / 'dom.js').as_uri())};
const notifUrl = {json.dumps((client_modules / 'notifications.js').as_uri())};
const pwaUrl = {json.dumps((client_modules / 'pwa.js').as_uri())};
const dom = await import(domUrl);
const {{notificationPolicyPage, notificationsFooterText}} = await import(notifUrl);
const {{forgetPushStatus}} = await import(pwaUrl);
const {{el, footerStatus, liftFooterStatus}} = dom;

const {{pageStatus}} = _installFooterShell();

let pushPayload = {{
  enabled: true,
  readiness: 'ready',
  policy_revision: 1,
  email_available: true,
  email_configured: true,
  public_key: 'test-key',
  key_id: 'k1',
  installations: [],
  unread: {{unread_total: 0}},
  preferences: {{revision: 1, events: [], event_channels: {{}}, detail: null, detail_cap: 'event', email_configured: true}},
  policy: {{
    push_enabled: true,
    lock_screen_detail: 'event',
    revision: 1,
    event_defaults: {{
      rota_published: {{push: 'on', email: 'off', urgency: 'normal'}},
      duty_changed: {{push: 'on', email: 'off', urgency: 'high'}},
      swap_offer: {{push: 'on', email: 'off', urgency: 'normal'}},
      request_decided: {{push: 'off', email: 'off', urgency: 'normal'}},
      announcement: {{push: 'off', email: 'off', urgency: 'normal'}},
    }},
    events: {{
      rota_published: {{id: 'rota_published', label: 'Rota published', audience: 'Staff', mandatory: true, push: 'on', email: 'off'}},
      duty_changed: {{id: 'duty_changed', label: 'Duty changed', audience: 'Staff', mandatory: true, push: 'on', email: 'off'}},
      swap_offer: {{id: 'swap_offer', label: 'Swap offer', audience: 'Staff', mandatory: false, push: 'on', email: 'off'}},
      request_decided: {{id: 'request_decided', label: 'Request decided', audience: 'Staff', mandatory: false, push: 'off', email: 'off'}},
      announcement: {{id: 'announcement', label: 'Announcement', audience: 'Everyone', mandatory: false, push: 'off', email: 'off'}},
    }},
  }},
}};
let fallback404 = false;

globalThis.fetch = async (url) => {{
  const path = String(url);
  if (path.endsWith('/api/me/push')) {{
    if (fallback404) return new Response(JSON.stringify({{detail: 'Not found'}}), {{status: 404, headers: {{'content-type': 'application/json'}}}});
    return new Response(JSON.stringify(pushPayload), {{status: 200, headers: {{'content-type': 'application/json'}}}});
  }}
  return new Response(JSON.stringify({{}}), {{status: 200, headers: {{'content-type': 'application/json'}}}});
}};

const pane = el('div', {{class: 'config-pane'}});
await notificationPolicyPage(pane, 'dept-1', () => {{}});
liftFooterStatus(pane);
document.body.append(pane);

// 1. Initial load: push enabled, 3 of 5 events on.
const initialText = pageStatus.textContent.trim();

// 2. Flip an optional event's Alert select from On to Off -> "2 of 5 on".
const swapAlert = pane.querySelectorAll('select').find(s => s.getAttribute('aria-label') === 'Alert for Swap offer');
swapAlert.value = 'off';
swapAlert.dispatchEvent(new Event('change', {{bubbles: true}}));
const afterAlertOff = pageStatus.textContent.trim();

// 3. Flip an off event's Email switch ON -> "3 of 5 on".
const annEmail = pane.querySelectorAll('input').find(i => i.getAttribute('aria-label') === 'Email for Announcement');
annEmail.checked = true;
annEmail.dispatchEvent(new Event('change', {{bubbles: true}}));
const afterEmailOn = pageStatus.textContent.trim();

// 4. Flip master switch ("Alerts on phones and computers") OFF -> "Alerts off · 3 of 5 on".
const master = pane.querySelectorAll('input').find(i => i.getAttribute('aria-labelledby') === 'dn-switch');
master.checked = false;
master.dispatchEvent(new Event('change', {{bubbles: true}}));
const afterMasterOff = pageStatus.textContent.trim();

// 5. Armed Discard redraws in place, keeps footer lifted (0 .footer-status left in pane), restores "3 of 5 on".
const discardBtn = pane.querySelector('.save-bar').querySelectorAll('button').find(b => b.textContent.trim() === 'Discard');
discardBtn.click();
discardBtn.click();
const afterDiscard = pageStatus.textContent.trim();
const footersInPaneAfterDiscard = pane.querySelectorAll('.footer-status').length;

// 6. Older server without push (404) still populates the footer left side.
forgetPushStatus();
fallback404 = true;
const fallbackPane = el('div', {{class: 'config-pane'}});
await notificationPolicyPage(fallbackPane, 'dept-1', () => {{}});
liftFooterStatus(fallbackPane);
const fallbackText = pageStatus.textContent.trim();

// 7. Helper edge case with empty events map.
const emptyText = notificationsFooterText(true, {{}}, false);

// 8. Switching away replaces footer cleanly.
liftFooterStatus(el('div', {{}}, footerStatus(el('span', {{class: 'muted'}}, '3 services'))));
const afterSwitch = pageStatus.textContent.trim();

console.log(JSON.stringify({{
  initialText, afterAlertOff, afterEmailOn, afterMasterOff,
  afterDiscard, footersInPaneAfterDiscard, fallbackText, emptyText, afterSwitch,
}}));
process.exit(0);
"""
    got = _run_node(script)
    assert got == {
        'initialText': '3 of 5 on',
        'afterAlertOff': '2 of 5 on',
        'afterEmailOn': '3 of 5 on',
        'afterMasterOff': 'Alerts off · 3 of 5 on',
        'afterDiscard': '3 of 5 on',
        'footersInPaneAfterDiscard': 0,
        'fallbackText': 'Alerts unavailable',
        'emptyText': '0 on',
        'afterSwitch': '3 services',
    }
