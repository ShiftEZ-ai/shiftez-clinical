"""Deterministic client event-stream tests (Refs #1227).

Verifies that unwatching a job causes zero /api/events reconnects while preserving:
1. One stream (at most one active EventSource; no stream opened while signed out/offline/backing off)
2. Cursor correctness (kept stream continues receiving scoped pulses without spurious changes:null resets)
3. Tenant / session scoping (session-expired clears streamJobs and never leaks subscriptions across accounts)
4. Reconnect catch-up (error/expired reconnect clears streamJobs, drops unwatched job_ids, sets streamResumed)
5. Lost / replayed event reload behavior (changes:null full reload; deferredPulse replay preserved across unwatch)
6. Polling fallback (60 s minute check while kept stream is live; 10 s fallback + reopen when quiet/closed)
"""
import json
import re
import subprocess


def _cut(source: str, pattern: str) -> str:
    match = re.search(pattern, source, re.S)
    assert match, f'pattern not found in compiled app.js: {pattern}'
    return match.group(1)


def _node(script: str) -> dict:
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def _extract_stream_block(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    # Extract the exact compiled listen() + job-subscriptions-changed + session-expired + periodic interval block.
    listen_block = _cut(
        source,
        r'\n(let streamLost = false, streamResumed = false;.*?'
        r"window\.addEventListener\('session-expired', \(\) => \{.*?\}\);)\n",
    )
    timer_block = _cut(
        source,
        r'\n(window\.setInterval\(\(\) => \{\n\s*if \(!me \|\| document\.visibilityState === \'hidden\'.*?\}, 10_000\);)\n',
    )
    return listen_block, timer_block


def _run_stream_harness(client_modules, body: str) -> dict:
    listen_block, timer_block = _extract_stream_block(client_modules)
    api_uri = json.dumps((client_modules / 'api.js').as_uri())
    script = f"""
let now = 1_000_000;
const RealDate = Date;
globalThis.Date = class extends RealDate {{
  static now() {{ return now; }}
}};
const listeners = new Map();
const dispatched = [];
const timeouts = new Map();
let nextTimer = 1, liveTick = null;
const window = {{
  addEventListener(type, fn) {{
    if (!listeners.has(type)) listeners.set(type, []);
    listeners.get(type).push(fn);
  }},
  removeEventListener(type, fn) {{
    const list = listeners.get(type);
    if (list) listeners.set(type, list.filter(f => f !== fn));
  }},
  dispatchEvent(ev) {{
    dispatched.push({{ type: ev.type, detail: ev.detail ?? null }});
    for (const fn of [...(listeners.get(ev.type) || [])]) fn(ev);
    return true;
  }},
  setTimeout(fn, ms) {{
    const id = nextTimer++;
    timeouts.set(id, {{ fn, at: now + ms, ms }});
    return id;
  }},
  clearTimeout(id) {{ timeouts.delete(id); }},
  setInterval(fn) {{ liveTick = fn; return 1; }},
}};
globalThis.window = window;
globalThis.document = {{ visibilityState: 'visible', cookie: '', querySelector: () => null }};
const navigator = {{ onLine: true }};
globalThis.MessageEvent = class MessageEvent {{
  constructor(type, init = {{}}) {{ this.type = type; this.data = init.data ?? ''; }}
}};
globalThis.CustomEvent = class CustomEvent {{
  constructor(type, init = {{}}) {{ this.type = type; this.detail = init.detail; }}
}};
globalThis.Event = class Event {{
  constructor(type) {{ this.type = type; }}
}};
globalThis.location = {{ origin: 'http://localhost', pathname: '/', hash: '#schedule' }};

const opened = [];
let activeCount = 0, maxActive = 0;
class MockEventSource {{
  static CONNECTING = 0;
  static OPEN = 1;
  static CLOSED = 2;
  constructor(url) {{
    this.url = url;
    this.readyState = MockEventSource.OPEN;
    this.closed = false;
    this._listeners = new Map();
    activeCount++;
    if (activeCount > maxActive) maxActive = activeCount;
    opened.push(this);
  }}
  addEventListener(type, fn) {{
    if (!this._listeners.has(type)) this._listeners.set(type, []);
    this._listeners.get(type).push(fn);
  }}
  emit(type, ev = new Event(type)) {{
    for (const fn of [...(this._listeners.get(type) || [])]) fn(ev);
  }}
  close() {{
    if (!this.closed) {{
      this.closed = true;
      this.readyState = MockEventSource.CLOSED;
      activeCount--;
    }}
  }}
}}
globalThis.EventSource = MockEventSource;

const api = await import({api_uri});
const {{ watchJob, watchedJobs }} = api;
const NOTICE_KINDS_HEADER = 'X-Rota-Notice-Kinds';
const DUTY_REMINDER_EVENT_ID = 'duty_reminder';
const LIST_SCOPES = ['catalogue', 'people', 'rules', 'access'];

let me = {{ identity_id: 'u-tenant-a', department_id: 'dept-a', roles: ['coordinator'] }};
let refreshFailed = false, autoChecking = false, redrawOwed = false, seenActivity = 10, catalogueDirty = 0;
let connectionInterrupted = false, deferredPulse = null, lastPoll = 0, view = 'schedule', routeParts = [], opsBusy = false;
let renewResult = true, panelUnwatch = null;
const pulses = [], queued = [], polls = [], driftNotes = [], liveChangeNotes = [], panelJobs = [];
const sessionRecovery = () => async () => renewResult;
const noteDriftInputs = (c, rev) => driftNotes.push([c, rev]);
const sayLiveChanges = p => {{ liveChangeNotes.push(p); return false; }};  // the page did not start again
const savingNow = () => false;
const ownChange = () => false;
const hasListChange = (changes, _own, scopes, moved) =>
  changes === null ? moved : changes.some(c => scopes.includes(c.scope));
const queuePulse = p => queued.push(p);
const onPulse = p => {{
  if (p === undefined) {{ polls.push(now); return; }}
  if (p === deferredPulse) {{ deferredPulse = null; pulses.push({{ replayed: true, pulse: p }}); return; }}
  pulses.push({{ replayed: false, pulse: p, streamResumed }});
}};
const clearOfflineDuties = () => {{}};
const watchPanelJob = id => {{
  panelJobs.push(id);
  panelUnwatch?.();
  panelUnwatch = id ? watchJob(id) : null;
}};
const setBadge = () => {{}};
let tabPushEnabled = false;
const resuming = () => false;

{listen_block}
{timer_block}

const runDueTimers = () => {{
  for (const [id, entry] of [...timeouts.entries()]) {{
    if (entry.at <= now) {{ timeouts.delete(id); entry.fn(); }}
  }}
}};
const jobParams = es => new URL(es.url, 'http://localhost').searchParams.getAll('job_id');

{body}
"""
    return _node(script)


def test_job_unwatch_causes_zero_reconnects_and_keeps_one_stream(client_modules):
    """Stream-count + Invariant 1 (One stream) + Invariant 2 (Cursor correctness)."""
    got = _run_stream_harness(client_modules, r"""
listen();
const s1 = opened.at(-1);
const c1 = opened.length;

// Watch job-1 -> reconnects once, closing s1, with job_id=job-1.
const unwatch1a = watchJob('job-1');
const s2 = opened.at(-1);
const c2 = opened.length;
const s1Closed = s1.closed;

// Duplicate watch of already-watched job-1 and partial release -> ZERO reconnects.
const unwatch1b = watchJob('job-1');
unwatch1b();
const cDup = opened.length;

// Final unwatch of job-1 -> ZERO reconnects; s2 stays open and keeps its cursor.
unwatch1a();
const cAfterUnwatch = opened.length;
const s2StillOpen = !s2.closed && stream === s2;

// Re-watching job-1 while s2 still holds job-1 -> ZERO reconnects.
const unwatch1c = watchJob('job-1');
const cRewatch = opened.length;
unwatch1c();
const cAfterReunwatch = opened.length;

// Scoped pulse after unwatch is delivered directly on s2 without a reconnect reset.
now += 1000;
s2.emit('pulse', new MessageEvent('pulse', {
  data: JSON.stringify({ activity: 11, input_revision: 1, changes: [{ scope: 'workspace', id: 'w1' }] }),
}));

// Watching a NEW job-2 after job-1 was unwatched -> reconnects once with ONLY job_id=job-2 (drops stale job-1).
const unwatch2 = watchJob('job-2');
const s3 = opened.at(-1);
const c3 = opened.length;
const s2ClosedOnNewJob = s2.closed;
const s3Jobs = jobParams(s3);

// Unwatching job-2 -> ZERO reconnects.
unwatch2();
const cFinal = opened.length;

console.log(JSON.stringify({
  c1, c2, cDup, cAfterUnwatch, cRewatch, cAfterReunwatch, c3, cFinal,
  s1Closed, s2StillOpen, s2ClosedOnNewJob, s3Jobs,
  activeCount, maxActive,
  queuedAfterUnwatch: queued.length,
  scopedChange: queued[0]?.changes,
  fullPulsesAfterUnwatch: pulses.length,
}));
""")
    assert got['c1'] == 1
    assert got['c2'] == 2 and got['s1Closed'] is True
    assert got['cDup'] == 2
    assert got['cAfterUnwatch'] == 2 and got['s2StillOpen'] is True
    assert got['cRewatch'] == 2 and got['cAfterReunwatch'] == 2
    assert got['c3'] == 3 and got['s2ClosedOnNewJob'] is True and got['s3Jobs'] == ['job-2']
    assert got['cFinal'] == 3
    assert got['activeCount'] == 1 and got['maxActive'] == 1
    assert got['queuedAfterUnwatch'] == 1
    assert got['scopedChange'] == [{'scope': 'workspace', 'id': 'w1'}]
    assert got['fullPulsesAfterUnwatch'] == 0


def test_session_expiry_clears_stream_jobs_and_never_reopens_on_unwatch(client_modules):
    """Invariant 3 (Tenant/session scoping) + Invariant 1 (no stream opened on session-expired)."""
    got = _run_stream_harness(client_modules, r"""
listen();
watchPanelJob('tenant-a-job');
const beforeExpiry = opened.length;

// Session expires: closes stream, clears streamJobs, unwatches panel job -> ZERO reconnects.
window.dispatchEvent(new CustomEvent('session-expired'));
const afterExpiry = opened.length;
const activeAfterExpiry = activeCount;

// Even if a stray job-subscriptions-changed fires while stream is closed, ZERO streams open.
const strayUnwatch = watchJob('stray-job');
const afterStrayWatch = opened.length;
strayUnwatch();
const afterStrayUnwatch = opened.length;

// Tenant B signs in and calls listen(): opens one clean stream with NO job_ids from Tenant A.
me = { identity_id: 'u-tenant-b', department_id: 'dept-b', roles: ['coordinator'] };
listen();
const tenantBJobs = jobParams(opened.at(-1));

console.log(JSON.stringify({
  beforeExpiry, afterExpiry, activeAfterExpiry,
  afterStrayWatch, afterStrayUnwatch,
  totalOpened: opened.length, maxActive, tenantBJobs,
}));
""")
    assert got['beforeExpiry'] == 2
    assert got['afterExpiry'] == 2 and got['activeAfterExpiry'] == 0
    assert got['afterStrayWatch'] == 2 and got['afterStrayUnwatch'] == 2
    assert got['totalOpened'] == 3 and got['maxActive'] == 1
    assert got['tenantBJobs'] == []


def test_error_and_expired_reconnect_catch_up_and_drop_unwatched_jobs(client_modules):
    """Invariant 4 (Reconnect catch-up) + Invariant 5 (Lost/replayed event reload)."""
    got = _run_stream_harness(client_modules, r"""
listen();
const unwatch1 = watchJob('job-1');
unwatch1(); // kept open, no reconnect
const sKept = opened.at(-1);

// 1. Lost event on kept stream (changes: null) triggers full reload + jobs-changed(null) + catalogue-changed.
dispatched.length = 0;
sKept.emit('pulse', new MessageEvent('pulse', {
  data: JSON.stringify({ activity: 12, input_revision: 2, changes: null }),
}));
const lostEventDispatches = dispatched.map(d => [d.type, d.detail]);
const lostEventPulses = pulses.length;

// 2. Server error event closes stream, sets streamLost=true, clears streamJobs, and schedules backoff reconnect.
refreshFailed = true;
sKept.emit('error', new MessageEvent('error', { data: '{"retry": true}' }));
const closedAfterError = sKept.closed && stream === null;
// Advance past max first-retry backoff (1 s) and run due timer -> reconnects with current watchedJobs (empty!).
now += 1500;
runDueTimers();
const sRecovered = opened.at(-1);
const recoveredJobs = jobParams(sRecovered);
dispatched.length = 0;
sRecovered.emit('pulse', new MessageEvent('pulse', {
  data: JSON.stringify({ activity: 13, input_revision: 2, changes: null }),
}));
const resumedBack = streamBack;
const resumedDispatches = dispatched.map(d => [d.type, d.detail]);

// 3. Deferred pulse replay is preserved across job unwatch and runs on the 10 s tick.
const unwatch2 = watchJob('job-2');
deferredPulse = { activity: 14, input_revision: 2, changes: [{ scope: 'workspace', id: 'w1' }] };
unwatch2(); // zero reconnects, deferredPulse intact
const openedBeforeTick = opened.length;
liveTick();
const replayedEntry = pulses.find(p => p.replayed);

// 4. Expired event with successful rotation reconnects cleanly with empty watchedJobs.
renewResult = true;
opened.at(-1).emit('expired', new MessageEvent('expired', { data: '{}' }));
await Promise.resolve();
const afterExpiredOpened = opened.length;
const afterExpiredJobs = jobParams(opened.at(-1));

console.log(JSON.stringify({
  lostEventDispatches, lostEventPulses,
  closedAfterError, recoveredJobs, resumedBack, resumedDispatches,
  openedBeforeTick, replayedActivity: replayedEntry?.pulse?.activity ?? null,
  afterExpiredOpened, afterExpiredJobs, maxActive,
}));
""")
    assert got['lostEventDispatches'] == [['jobs-changed', None], ['catalogue-changed', None]]
    assert got['lostEventPulses'] == 1
    assert got['closedAfterError'] is True
    assert got['recoveredJobs'] == []
    assert got['resumedBack'] is True  # onPulse then says whether a redraw is owed (test_client_app_fragments.py)
    assert got['resumedDispatches'] == [['jobs-changed', None], ['catalogue-changed', None]]
    assert got['replayedActivity'] == 14
    assert got['afterExpiredOpened'] == got['openedBeforeTick'] + 1
    assert got['afterExpiredJobs'] == []
    assert got['maxActive'] == 1


def test_polling_fallback_stays_60s_while_kept_stream_live_and_10s_when_quiet(client_modules):
    """Invariant 6 (Polling fallback)."""
    got = _run_stream_harness(client_modules, r"""
listen();
const unwatch = watchJob('job-1');
unwatch(); // stream kept open without reconnect
const kept = opened.at(-1);
lastPoll = now;

// Ping keeps the unwatched-job stream live -> 10 s ticks do NOT poll until 60 s.
now += 10_000; kept.emit('ping', new MessageEvent('ping', { data: '{}' })); liveTick();
const at10s = polls.length;
now += 30_000; kept.emit('ping', new MessageEvent('ping', { data: '{}' })); liveTick();
const at40s = polls.length;
now += 20_000; liveTick(); // 60 s since lastPoll -> minute check polls once
const at60s = polls.length;

// Stream goes quiet (> 45 s since last ping/pulse) -> polls every 10 s.
now += 30_000; liveTick();
const atQuiet1 = polls.length;
now += 10_000; liveTick();
const atQuiet2 = polls.length;

// Stream closes on error and backoff elapses -> 10 s tick reopens one stream.
kept.emit('error', new MessageEvent('error', { data: '{"retry": true}' }));
const countBeforeReopen = opened.length;
now += 2_000;
timeouts.clear(); // simulate timer not having fired yet; 10 s interval still reopens once streamResume passes
liveTick();
const countAfterReopen = opened.length;

console.log(JSON.stringify({
  at10s, at40s, at60s, atQuiet1, atQuiet2,
  countBeforeReopen, countAfterReopen, maxActive,
}));
""")
    assert (got['at10s'], got['at40s'], got['at60s']) == (0, 0, 1)
    assert (got['atQuiet1'], got['atQuiet2']) == (2, 3)
    assert got['countAfterReopen'] == got['countBeforeReopen'] + 1
    assert got['maxActive'] == 1


def test_only_a_healthy_stream_hands_its_cursor_to_the_next(client_modules):
    """Issue 4482: a stream replaced to follow a new job goes on from the last pulse that arrived here. Any other new one
    (a drop, a sign-in, a server that gives no cursor) starts without one, so its first pulse names nothing."""
    got = _run_stream_harness(client_modules, r"""
const since = [], note = () => since.push(new URL(opened.at(-1).url, 'http://localhost').searchParams.get('since'));
const hear = (cursor, changes = null) => opened.at(-1).emit('pulse', new MessageEvent('pulse', {
  data: JSON.stringify({ activity: 11, input_revision: 1, changes, ...(cursor ? { cursor } : {}) }) }));
listen(); note();
watchJob('no-pulse-yet'); note();
hear('first');
const kept = opened.at(-1);
watchJob('job-1'); note();
kept.emit('pulse', new MessageEvent('pulse', { data: JSON.stringify({ activity: 12, changes: [], cursor: 'late' }) }));  // the stream left
watchJob('job-2'); note();  // before the last one's first pulse: still from where the page is
hear('second', []);
watchJob('job-3'); note();
hear('');
watchJob('job-4'); note();
hear('third');
opened.at(-1).emit('error', new MessageEvent('error', { data: '{}' }));
now += 60_000; runDueTimers(); note();
hear('fourth');
opened.at(-1).readyState = MockEventSource.CONNECTING; opened.at(-1).emit('error');  // the browser connects it again by itself
watchJob('job-5'); note();
hear('fifth');
window.dispatchEvent(new CustomEvent('session-expired'));
listen(); note();
// After a drop the first pulse still redraws what a failed refresh left, whatever it names.
refreshFailed = true; streamBack = false;
opened.at(-1).emit('error');
hear('sixth', []);
const back = streamBack;
// A followed check may have started unsaid: every wait reads its status at a stream's first pulse, beside the job that
// one names (a closed panel hears only its own run's name); later only the one named.
const told = changes => {
  dispatched.length = 0;hear('next', changes);
  return dispatched.filter(d => d.type === 'jobs-changed').map(d => d.detail);
};
const end = id => [{ scope: 'jobs', id }];
listen();
const waits = [told([]), told([]), told(end('job-5'))];
listen(); waits.push(told(end('job-5')));
listen(); waits.push(told(watchedJobs().map(id => end(id)[0])));
listen(); waits.push(told(null));
console.log(JSON.stringify({ since, waits, back, resumed: pulses.at(-1).streamResumed, last: streamLost }));
""")
    assert got['since'] == [None, None, 'first', 'first', 'second', None, None, None, None]
    assert got['back'] is True and got['last'] is False
    assert got['waits'][:4] == [[None], [], [['job-5']], [['job-5'], None]]
    assert [len(detail) for detail in got['waits'][4]] == [6] and got['waits'][5] == [None]
