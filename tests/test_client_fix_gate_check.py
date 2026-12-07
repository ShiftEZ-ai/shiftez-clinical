"""Unit tests for the Fix list gate check-status model (`summaryGateCheck`, `fixGate`, `fixPanelNodes`)
from the real compiled TypeScript modules in Node."""
import json
import subprocess

from tests.test_client_toast_save import FAKE_DOM

GATE_DOM = FAKE_DOM + r"""
for (const k of ['HTMLButtonElement', 'HTMLElement', 'HTMLLIElement', 'HTMLSpanElement']) {
  globalThis[k] = class extends N {};
}
globalThis.CSS = {escape: s => s};
globalThis.window = Object.assign(new EventTarget(), {
  setTimeout, clearTimeout, matchMedia: () => ({matches: false, addEventListener() {}}),
  innerWidth: 1440, innerHeight: 900, scrollY: 0,
});
globalThis.localStorage = {getItem: () => null, setItem() {}, removeItem() {}};
globalThis.ResizeObserver = class { observe() {} disconnect() {} };
document.documentElement = Object.assign(document.createElement('html'), {clientWidth: 1440, clientHeight: 900});
N.prototype.getClientRects = () => [];
const settle = async () => { for (let i = 0; i < 10; i++) await new Promise(r => setImmediate(r)); };
const inspect = gate => {
  const spinners = gate.querySelectorAll('.spinner').length;
  const checking = gate.querySelector('.fix-checking');
  const warn = gate.querySelector('.fix-check-warn');
  const retry = gate.querySelector('.fix-check-again');
  return {
    cls: gate.className,
    text: gate.textContent,
    spinners,
    checkingState: checking?.attrs?.['data-check-state'] ?? null,
    checkingText: checking?.textContent ?? null,
    warnState: warn?.attrs?.['data-check-state'] ?? null,
    warnText: warn?.textContent ?? null,
    warnDescribedBy: warn?.attrs?.['aria-describedby'] ?? null,
    hasRetry: !!retry,
    retryText: retry?.textContent ?? null,
    retryDisabled: retry ? !!retry.disabled : null,
    retryBusy: retry?.attrs?.['aria-busy'] ?? null,
  };
};
"""


def run_node(client_modules, body):
    script = (
        GATE_DOM
        + f"const r = await import({json.dumps((client_modules / 'rule_check_api.js').as_uri())});"
        + f"const f = await import({json.dumps((client_modules / 'fix_list.js').as_uri())});"
        + "const out = {};"
        + body
        + "console.log(JSON.stringify(out));process.exit(0);"
    )
    done = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_summary_gate_check_classifies_waiting_running_unstarted_stopped_stale_and_idle(client_modules):
    out = run_node(client_modules, r"""
const now = Date.parse('2026-10-04T12:00:00Z');
const live = {worker_liveness: 'running', worker_heartbeat_max_age_seconds: 180};
const down = {worker_liveness: 'not_responding', worker_heartbeat_max_age_seconds: 180};
const ago = s => new Date(now - s * 1000).toISOString();

out.waiting = r.summaryGateCheck({checking: true, check_status: 'queued', check_queued_at: ago(30)}, {worker: live, now});
out.running = r.summaryGateCheck({checking: true, check_status: 'running', check_queued_at: ago(300)}, {worker: down, now});
out.unstartedBound = r.summaryGateCheck({checking: true, check_status: 'queued', check_queued_at: ago(180)}, {worker: live, now});
out.unstartedDown = r.summaryGateCheck({checking: true, check_status: 'queued', check_queued_at: ago(5)}, {worker: down, now});
out.unstartedNoStatus = r.summaryGateCheck({checking: true, check_status: null}, {now});
out.stoppedFailed = r.summaryGateCheck({checking: false, check_status: 'failed', checked_at: ago(600), check_queued_at: ago(60)}, {current: false, now});
out.stoppedFailedWhileFlagged = r.summaryGateCheck({checking: true, check_status: 'failed'}, {now});
out.stoppedCancelledNotCurrent = r.summaryGateCheck({checking: false, check_status: 'cancelled'}, {current: false, now});
out.cancelledCurrent = r.summaryGateCheck({checking: false, check_status: 'cancelled', checked_at: ago(60)}, {current: true, now});
out.supersededFailed = r.summaryGateCheck({checking: false, check_status: 'failed', checked_at: ago(10), check_queued_at: ago(60)}, {current: true, now});
out.stale = r.summaryGateCheck({checking: false, checked_at: ago(60)}, {current: false, now});
out.neverChecked = r.summaryGateCheck({checking: false, checked_at: null}, {checked: false, current: false, now});
out.idle = r.summaryGateCheck({checking: false, check_status: 'succeeded', checked_at: ago(60)}, {current: true, now});
out.liveRefused = r.summaryGateCheck({checking: false}, {live: {stopped: true, refused: true, describedBy: r.CHECK_STOPPED_WHY}});
out.liveManual = r.summaryGateCheck({checking: false, check_status: 'failed'}, {live: {manual: true}});
out.liveCancelled = r.summaryGateCheck({checking: false}, {live: {cancelled: true}});
""")
    assert out['waiting'] == {'kind': 'waiting', 'words': 'Waiting to check'}
    assert out['running'] == {'kind': 'running', 'words': 'Checking the rota'}
    assert out['unstartedBound'] == {'kind': 'unstarted', 'words': "Check hasn't started"}
    assert out['unstartedDown'] == {'kind': 'unstarted', 'words': "Check hasn't started"}
    assert out['unstartedNoStatus'] == {'kind': 'unstarted', 'words': "Check hasn't started"}
    assert out['stoppedFailed'] == {'kind': 'stopped', 'words': 'Check stopped'}
    assert out['stoppedFailedWhileFlagged'] == {'kind': 'stopped', 'words': 'Check stopped'}
    assert out['stoppedCancelledNotCurrent'] == {'kind': 'stopped', 'words': 'Check stopped'}
    assert out['cancelledCurrent'] == {'kind': 'idle', 'words': ''}
    assert out['supersededFailed'] == {'kind': 'idle', 'words': ''}
    assert out['stale'] == {'kind': 'stale', 'words': 'Needs a check'}
    assert out['neverChecked'] == {'kind': 'stale', 'words': 'Not checked'}
    assert out['idle'] == {'kind': 'idle', 'words': ''}
    assert out['liveRefused'] == {'kind': 'stopped', 'words': 'Check stopped', 'refused': True, 'describedBy': 'check-stopped-why'}
    assert out['liveManual'] == {'kind': 'running', 'words': 'Checking the rota', 'running': True}
    assert out['liveCancelled'] == {'kind': 'stale', 'words': 'Not checked'}


def test_fix_gate_renders_spinner_only_when_waiting_or_running_and_handles_check_again(client_modules):
    out = run_node(client_modules, r"""
const base = {must: 2, could: 1, places_filled: 4, places_total: 6, places_open: 2, checks_must: 2, checks_could: 1,
  fairness_checks: 0, acknowledged: 0, submit_blocked: true, checked_at: '2026-10-04T09:00:00Z'};

out.waiting = inspect(f.fixGate({...base, checking: true, check_status: 'queued'}));
out.running = inspect(f.fixGate({...base, checking: true, check_status: 'running'}));
out.unstartedNoStatus = inspect(f.fixGate({...base, checking: true, check_status: null}));
out.stoppedWithRetry = inspect(f.fixGate({...base, checking: false, check_status: 'failed'}, undefined, undefined, 'submit',
  {kind: 'stopped', words: 'Check stopped', checkAgain: () => {}}));
out.stoppedNonCoordinator = inspect(f.fixGate({...base, checking: false, check_status: 'failed'}, undefined, undefined, 'submit',
  {kind: 'stopped', words: 'Check stopped'}));
out.stoppedRefused = inspect(f.fixGate({...base, checking: false, check_status: 'failed'}, undefined, undefined, 'submit',
  {kind: 'stopped', words: 'Check stopped', refused: true, describedBy: r.CHECK_STOPPED_WHY, checkAgain: () => {}}));
out.clearButWarn = inspect(f.fixGate({...base, must: 0, submit_blocked: false}, undefined, undefined, 'submit',
  {kind: 'unstarted', words: r.CHECK_NOT_STARTED, checkAgain: () => {}}));
out.runningDisablesButton = inspect(f.fixGate(base, undefined, undefined, 'submit',
  {kind: 'stopped', words: 'Check stopped', running: true, checkAgain: () => {}}));

// Clicking Check again disables the button while pending and blocks duplicate clicks.
let calls = 0, release;
const gate = f.fixGate(base, undefined, undefined, 'submit', {
  kind: 'unstarted', words: r.CHECK_NOT_STARTED,
  checkAgain: () => { calls++; return new Promise(res => { release = res; }); },
});
document.body.appendChild(gate);
const btn = gate.querySelector('.fix-check-again');
btn.click();
btn.click();
out.during = {calls, disabled: !!btn.disabled, busy: btn.attrs['aria-busy']};
release();
await settle();
out.after = {calls, disabled: !!btn.disabled, busy: btn.attrs['aria-busy'] ?? null};
""")
    assert out['waiting']['spinners'] == 1
    assert out['waiting']['checkingState'] == 'waiting'
    assert out['waiting']['checkingText'] == 'Waiting to check'
    assert out['waiting']['warnState'] is None and not out['waiting']['hasRetry']

    assert out['running']['spinners'] == 1
    assert out['running']['checkingState'] == 'running'
    assert out['running']['checkingText'] == 'Checking the rota'
    assert out['running']['warnState'] is None and not out['running']['hasRetry']

    assert out['unstartedNoStatus']['spinners'] == 0
    assert out['unstartedNoStatus']['warnState'] == 'unstarted'
    assert out['unstartedNoStatus']['warnText'] == "Check hasn't started"

    assert out['stoppedWithRetry']['spinners'] == 0
    assert out['stoppedWithRetry']['warnState'] == 'stopped'
    assert out['stoppedWithRetry']['warnText'] == 'Check stopped'
    assert out['stoppedWithRetry']['hasRetry'] and out['stoppedWithRetry']['retryText'] == 'Check again'
    assert out['stoppedWithRetry']['retryDisabled'] is False

    assert out['stoppedNonCoordinator']['spinners'] == 0
    assert out['stoppedNonCoordinator']['warnState'] == 'stopped'
    assert not out['stoppedNonCoordinator']['hasRetry']

    assert out['stoppedRefused']['spinners'] == 0
    assert out['stoppedRefused']['warnState'] == 'stopped'
    assert out['stoppedRefused']['warnDescribedBy'] == 'check-stopped-why'
    assert not out['stoppedRefused']['hasRetry']

    assert 'warn' in out['clearButWarn']['cls'].split()
    assert 'ok' not in out['clearButWarn']['cls'].split()
    assert 'ready to submit' not in out['clearButWarn']['text']
    assert out['clearButWarn']['spinners'] == 0 and out['clearButWarn']['hasRetry']

    assert out['runningDisablesButton']['retryDisabled'] is True
    assert out['runningDisablesButton']['retryBusy'] == 'true'

    assert out['during'] == {'calls': 1, 'disabled': True, 'busy': 'true'}
    assert out['after'] == {'calls': 1, 'disabled': False, 'busy': None}


def test_fix_panel_nodes_and_fix_gate_share_the_exact_same_gate_state(client_modules):
    out = run_node(client_modules, r"""
const summary = {must: 1, could: 0, checking: false, check_status: 'failed', places_filled: 2, places_total: 3,
  places_open: 1, checks_must: 1, checks_could: 0, fairness_checks: 0, acknowledged: 0, submit_blocked: true,
  checked_at: '2026-10-04T09:00:00Z'};
const list = {workspace_id: 'w1', revision: 1, fingerprint: 'fp', summary, causes: []};
const check = {kind: 'stopped', words: 'Check stopped', checkAgain: () => {}};
const panelGate = f.fixPanelNodes(list, {check: () => check}, 'submit')[0];
const directGate = f.fixGate(summary, undefined, undefined, 'submit', check);
out.panel = inspect(panelGate);
out.direct = inspect(directGate);
""")
    assert out['panel'] == out['direct']
    assert out['panel']['spinners'] == 0
    assert out['panel']['warnState'] == 'stopped'
    assert out['panel']['hasRetry'] is True
