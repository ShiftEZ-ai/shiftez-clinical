"""Client-side budgets: Schedule grid redraws at department scale (maintenance) and start-up reads in one request (maintenance)."""
import os
import pytest
from playwright.sync_api import expect  # noqa: F401

from .test_browser import browser, live_server, sign_in, navigate, expect_loaded, COUNT_WORK  # noqa: F401

pytestmark = pytest.mark.browser

WEEK = """async (findingCount) => {
  const m = await window.importBundle('planner_week.js');
  const days = Array.from({length: 7}, (_, i) => `2026-10-${String(4 + i).padStart(2, '0')}`);
  const people = Array.from({length: 150}, (_, i) => ({id: 'p' + i, display_name: 'Person ' + i}));
  const shifts = Array.from({length: 500}, (_, i) => {const d = days[i % 7];
    return {id: 's' + i, workspace_id: 'w', assignment_type_id: 't' + (i % 10), location_id: 'l', service_ids: ['v'],
      start: `${d}T08:00:00+02:00`, end: `${d}T12:00:00+02:00`, attributes: {},
      participants: [{id: 'a' + i, person_id: 'p' + (i % 150)}, {id: 'b' + i, person_id: 'p' + ((i + 7) % 150)}],
      type_snapshot: {name: 'Duty ' + (i % 10), definition: {fields: [], requirements: [{minimum: 1}]}}};});
  const findings = Array.from({length: findingCount}, (_, i) => ({shift_id: 's' + (i % 500), person_id: 'p' + (i % 150),
    severity: i % 3 ? 'warning' : 'error', code: 'RULE', message: 'Rule ' + (i % 20)}));
  let findingReads = 0;
  for (const [index, finding] of findings.entries()) {
    Object.defineProperty(findings, index, {get: () => { findingReads++; return finding; }});
  }
  const ctx = {me: {organisation: {timezone: 'Etc/GMT-2', week_start: 6}, person_id: null},
    catalogues: {people, services: [{id: 'v', name: 'Clinic'}], locations: [{id: 'l', name: 'Room'}], memberships: [], categories: [], assignment_types: []}};
  const data = {workspace: {id: 'perf', revision: 1, status: 'draft', starts_on: '2026-10-04', ends_on: '2026-10-11',
    validation: {findings, coverage: []}}, shifts, wishes: []};
  const hooks = {name: p => (p && p.display_name) || '', code: () => 'X', details: () => {}, dnd: n => n, proposal: null,
    editable: true, fresh: true, selected: new Set(), onSelect: () => {}, refresh: async () => {}, tallies: true};
  const period = {days, page: 0, has_previous: false, has_next: false, unit: 'week'};
  const draw = () => m.weekGrid(ctx, data, shifts, period, () => {}, hooks);
  draw();  // exercise the subsequent redraw of the same draft
  findingReads = 0;
  let root;
  const {created} = (""" + COUNT_WORK + """)(() => { root = draw(); });
  return {findingReads, created, chips: root.querySelectorAll('.pchip').length};
}"""


def test_week_redraw_budget(browser, live_server, h):
    """A redraw of 500 sessions indexes findings once for the names instead of scanning them for each name. Drawing
    the findings adds issue marks to the grid without building a second grid."""
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'people')
        none = page.evaluate(WEEK, 0)
        finding_count = 3000
        many = page.evaluate(WEEK, finding_count)
        assert many['chips'] >= 1000, many
        assert none['findingReads'] == 0
        # Allow a second pass over the findings. A scan per chip would visit each row hundreds of times.
        assert finding_count <= many['findingReads'] <= 2 * finding_count, many
        assert 0 < many['created'] < 2 * none['created'], (none, many)
    finally:
        context.close()


# A redraw of `sessions` sessions (over 7 days and 10 duty types, as WEEK), each holding one must fix and then
# could improves, `perSession` findings in all. Counts what a day's and a row's issue roll-up read: the view's
# properties (showAdvisory), and a session's start and duty snapshot (a day's and a row's place words read them).
ROLL_UP = """async ([sessions, perSession]) => {
  const m = await window.importBundle('planner_week.js');
  const days = Array.from({length: 7}, (_, i) => `2026-10-${String(4 + i).padStart(2, '0')}`);
  const people = Array.from({length: 150}, (_, i) => ({id: 'p' + i, display_name: 'Person ' + i}));
  const count = {props: 0, start: 0, snapshot: 0};
  const shifts = Array.from({length: sessions}, (_, i) => {const d = days[i % 7];
    const s = {id: 's' + i, workspace_id: 'w', assignment_type_id: 't' + (i % 10), location_id: 'l', service_ids: ['v'],
      end: `${d}T12:00:00+02:00`, attributes: {},
      participants: [{id: 'a' + i, person_id: 'p' + (i % 150)}, {id: 'b' + i, person_id: 'p' + ((i + 7) % 150)}]};
    const start = `${d}T08:00:00+02:00`, snapshot = {name: 'Duty ' + (i % 10), definition: {fields: [], requirements: [{minimum: 1}]}};
    Object.defineProperty(s, 'start', {enumerable: true, get: () => { count.start++; return start; }});
    Object.defineProperty(s, 'type_snapshot', {enumerable: true, get: () => { count.snapshot++; return snapshot; }});
    return s;});
  const findings = Array.from({length: sessions * perSession}, (_, i) => ({shift_id: 's' + (i % sessions),
    person_id: 'p' + (i % 150), severity: i < sessions ? 'error' : 'warning', code: 'RULE', message: 'Rule ' + i}));
  const ctx = {me: {organisation: {timezone: 'Etc/GMT-2', week_start: 6}, person_id: null},
    catalogues: {people, services: [{id: 'v', name: 'Clinic'}], locations: [{id: 'l', name: 'Room'}], memberships: [], categories: [], assignment_types: []}};
  const data = {workspace: {id: 'rollup', revision: 1, status: 'draft', starts_on: '2026-10-04', ends_on: '2026-10-11',
    validation: {findings, coverage: []}}, shifts, wishes: []};
  const hooks = {name: p => (p && p.display_name) || '', code: () => 'X', details: () => {}, dnd: n => n, proposal: null,
    editable: true, fresh: true, selected: new Set(), onSelect: () => {}, refresh: async () => {}, tallies: true};
  const period = {days, page: 0, has_previous: false, has_next: false, unit: 'week'};
  const draw = () => m.weekGrid(ctx, data, shifts, period, () => {}, hooks);
  draw();  // count the subsequent redraw of the same draft, as WEEK does
  const view = m.weekView, props = Object.getOwnPropertyDescriptor(view, 'props');
  let saved = props.value;
  Object.defineProperty(view, 'props', {configurable: true, enumerable: true,
    get: () => { count.props++; return saved; }, set: v => { saved = v; }});
  count.start = count.snapshot = 0;
  let root;
  try { root = draw(); }
  finally { Object.defineProperty(view, 'props', {...props, value: saved}); }
  const marks = sel => [...root.querySelectorAll(sel + ' .iss-mark')].map(n => n.getAttribute('aria-label'));
  return {...count, days: marks('.wk-day-top'), rows: marks('.wk-rowhead')};
}"""


def test_week_roll_up_reads_once_per_session(browser, live_server, h):
    """A day's and a row's issue roll-up read the view's Rule marks setting once per roll-up and build a session's
    place words once per session, so six findings on each of 500 sessions read no more than one finding each (issue
    846). Every finding of a session still names that session's place."""
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'people')
        one = page.evaluate(ROLL_UP, [500, 1])
        six = page.evaluate(ROLL_UP, [500, 6])
        # 2,500 more could improves, each in a day and a row roll-up: once per finding would add thousands of reads.
        grew = {k: six[k] - one[k] for k in ('props', 'start', 'snapshot')}
        assert max(grew.values()) < 50, (grew, {k: one[k] for k in grew})
        # Two sessions, each a must fix and two could improves: each of the three names its session's place.
        few = page.evaluate(ROLL_UP, [2, 3])
        assert len(few['days']) == len(few['rows']) == 2, few
        places = {'days': ['Duty 0 08:00–12:00', 'Duty 1 08:00–12:00'], 'rows': ['Sun 4 Oct', 'Mon 5 Oct']}
        for where, words in places.items():
            for place in words:
                assert sorted(label.count(f'({place} · ') for label in few[where]) == [0, 3], (place, few[where])
    finally:
        context.close()


@pytest.mark.parametrize('address', ['people', 'home'])
def test_boot_requests_parallel(browser, live_server, h, address):
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        expect_loaded(page, 'home')
        seen = []
        page.on('request', lambda r: seen.append(r.url) if '/api/catalogues' in r.url else None)
        # Only the reloaded document's reads: the page left may still send a late background read (Home's setup
        # counts) before the reload commits.
        page.on('framenavigated', lambda f: seen.clear() if f == page.main_frame else None)
        # The address changes without a hashchange, so only the reload's boot reads: Home holds no deferred lists since
        # 063cbb959 (S7), so a hashchange to People would start their read before the reload.
        page.evaluate("a => {history.replaceState(null, '', '#' + a); location.reload();}", address)
        expect_loaded(page, address)
        # People: one full catalogue read, no lean one before it. Home: the lean read first (the rest follows the page).
        assert seen and ('boot=true' in seen[0]) == (address == 'home'), seen
        if address == 'people':
            assert len(seen) == 1, seen
    finally:
        context.close()


MONTH = """async ([weeks, findingCount, agenda]) => {
  const m = await window.importBundle('planner_week.js');
  const start = Date.UTC(2026, 9, 4), days = Array.from({length: weeks * 7}, (_, i) => new Date(start + i * 864e5).toISOString().slice(0, 10));
  // A December-like department: 150 people, 10 duty types, about 17 sessions a day.
  const people = Array.from({length: 150}, (_, i) => ({id: 'p' + i, display_name: 'Person ' + i}));
  const shifts = Array.from({length: days.length * 17}, (_, i) => {const d = days[i % days.length];
    return {id: 's' + i, workspace_id: 'w', assignment_type_id: 't' + (i % 10), location_id: 'l', service_ids: ['v'],
      start: `${d}T08:00:00+02:00`, end: `${d}T12:00:00+02:00`, attributes: {},
      participants: [{id: 'a' + i, person_id: 'p' + (i % 150)}, {id: 'b' + i, person_id: 'p' + ((i + 7) % 150)}],
      type_snapshot: {name: 'Duty ' + (i % 10), definition: {fields: [], requirements: [{minimum: 1}]}}};});
  const findings = Array.from({length: findingCount}, (_, i) => ({shift_id: 's' + (i % shifts.length), person_id: 'p' + (i % 150),
    severity: i % 3 ? 'warning' : 'error', code: 'RULE', message: 'Rule ' + (i % 20)}));
  const ctx = {me: {organisation: {timezone: 'Etc/GMT-2', week_start: 6}, person_id: null},
    catalogues: {people, services: [{id: 'v', name: 'Clinic'}], locations: [{id: 'l', name: 'Room'}], memberships: [], categories: [], assignment_types: []}};
  const data = {workspace: {id: 'perf', revision: 1, status: 'draft', starts_on: days[0], ends_on: days.at(-1),
    validation: {findings, coverage: []}}, shifts, wishes: []};
  const hooks = {name: p => (p && p.display_name) || '', code: () => 'X', details: () => {}, dnd: n => n, proposal: null,
    editable: true, fresh: true, selected: new Set(), onSelect: () => {}, refresh: async () => {}, tallies: true};
  const period = {days, page: 0, has_previous: false, has_next: false, unit: 'month'};
  if (agenda) {
    let findingReads = 0;
    for (const finding of findings) {
      const {shift_id} = finding;
      Object.defineProperty(finding, 'shift_id', {get: () => { findingReads++; return shift_id; }});
    }
    const root = m.dayAgenda(ctx, shifts, period, () => {}, hooks, {data});
    return {findingReads, sessions: root.querySelectorAll('.ag-item').length,
      daysWithIssues: [...root.querySelectorAll('.ag-head')].filter(head => head.querySelector('.iss-mark')).length};
  }
  let startReads = 0;
  for (const shift of shifts) {
    const {start} = shift;
    Object.defineProperty(shift, 'start', {get: () => { startReads++; return start; }});
  }
  const root = m.weekGrid(ctx, data, shifts, period, () => {}, hooks);
  const sessions = [...root.querySelectorAll('.mo .wk-cell[data-session]')].reduce(
    (count, cell) => count + cell.dataset.session.split(' ').length, 0);
  return {startReads, sessions, nodes: root.getElementsByTagName('*').length};
}"""


def test_month_draw_grows_linearly_with_its_days(browser, live_server, h):
    """Month headers and lane cells read day buckets. Doubling the days and sessions must stay within a fixed
    number of start reads per session. A scan per day would add 70 reads per session in the longer draw alone."""
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'people')
        five = page.evaluate(MONTH, [5, 1500, False])
        ten = page.evaluate(MONTH, [10, 3000, False])
        assert (five['sessions'], ten['sessions']) == (595, 1190), (five, ten)
        assert ten['nodes'] > five['nodes'] > 0, (five, ten)
        # Include sort, label and weekly roll-up reads, with room for another pass over the sessions.
        for draw in (five, ten):
            assert draw['sessions'] <= draw['startReads'] <= 50 * draw['sessions'], draw
        assert five['startReads'] < ten['startReads'] <= 3 * five['startReads'], (five, ten)
    finally:
        context.close()


def test_phone_agenda_draws_findings_once(browser, live_server, h):
    """RESP-REVIEW: the phone agenda indexes findings by session and by day once per draw. Before, every day scanned
    every finding (with a search of its sessions for each) and every item scanned every finding again."""
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'people')
        none = page.evaluate(MONTH, [5, 0, True])
        finding_count = 15000
        many = page.evaluate(MONTH, [5, finding_count, True])
        assert none == {'findingReads': 0, 'sessions': 595, 'daysWithIssues': 0}
        assert many['sessions'] == none['sessions'] and many['daysWithIssues'] == 35, many
        # Bound a fixed number of passes over the findings. A scan per day or session exceeds this budget.
        assert 0 < many['findingReads'] <= 12 * finding_count, many
    finally:
        context.close()


RESOLVE = """async ([findingCount, inspect]) => {
  const m = await window.importBundle('planner_week.js');
  const shifts = Array.from({length: 500}, (_, i) => ({id: 's' + i, start: `2026-10-${String(4 + i % 28).padStart(2, '0')}T08:00:00+02:00`,
    participants: [{id: 'a' + i, person_id: 'p' + (i % 150)}], type_snapshot: {name: 'Duty', definition: {}}}));
  const findings = Array.from({length: findingCount}, (_, i) => ({shift_id: 's' + (i % 500), person_id: 'p' + (i % 150),
    severity: i % 3 ? 'warning' : 'error', code: 'RULE', message: 'Rule ' + (i % 20)}));
  const data = {workspace: {id: 'w', validation: {findings, coverage: []}}, shifts};
  if (inspect) {
    let sessionReads = 0;
    for (const finding of findings) {
      const {shift_id} = finding;
      Object.defineProperty(finding, 'shift_id', {get: () => { sessionReads++; return shift_id; }});
    }
    const issues = m.resolveQueue(data, null).length;  // before the return: its literal reads sessionReads first
    return {sessionReads, issues};
  }
  m.resolveQueue(data, null);  // warm up
  const t = performance.now();
  for (let k = 0; k < 5; k++) m.resolveQueue(data, null);
  return {ms: (performance.now() - t) / 5};
}"""


def test_resolve_queue_reads_each_sessions_findings_once(browser, live_server, h):
    """RESP-REVIEW: the planner counts what is left to resolve on every draw; findings are indexed by session once, not
    scanned again for every session (500 sessions × ~1,000 blocking findings at department scale). Counted, not timed:
    a scan per session reads each finding's session 500 times; a fixed number of passes stays within a small multiple."""
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'people')
        assert page.evaluate(RESOLVE, [0, True]) == {'sessionReads': 0, 'issues': 0}
        # Ten times a department's findings, so the old scan (500 × ~10,000) stands out from one pass over them.
        finding_count = 30000
        many = page.evaluate(RESOLVE, [finding_count, True])
        # One blocking finding names its session's own person on every third session (167 of 500).
        assert many['issues'] == 167, many
        assert 0 < many['sessionReads'] <= 12 * finding_count, many
    finally:
        context.close()


@pytest.mark.wall_benchmark
def test_resolve_queue_with_30000_findings_takes_about_as_long_as_with_none(browser, live_server, h):
    """The resolve queue's draw time beside the counted check above; advisory wall benchmark, never a merge gate."""
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'people')
        none = page.evaluate(RESOLVE, [0, False])
        many = page.evaluate(RESOLVE, [30000, False])
        print('resolve queue', {'no findings': none, '30,000 findings': many})
        slack = 3 if os.environ.get('CI') else 2
        assert many['ms'] <= none['ms'] * slack + 10, (none, many)
    finally:
        context.close()


DAY = """async ([findingCount, mode]) => {
  const m = await window.importBundle('schedule.js');
  const day = '2026-10-05', hours = Array.from({length: 20}, (_, i) => String(7 + (i % 12)).padStart(2, '0'));
  const people = Array.from({length: 150}, (_, i) => ({id: 'p' + i, display_name: 'Person ' + i}));
  // A busy day: 20 sessions, two people each; the rota's findings spread over 500 sessions, a few on these.
  const shifts = hours.map((h, i) => ({id: 's' + i, workspace_id: 'w', assignment_type_id: 't' + (i % 10), location_id: 'l', service_ids: ['v'],
    start: `${day}T${h}:00:00+02:00`, end: `${day}T${h}:45:00+02:00`, attributes: {},
    participants: [{id: 'a' + i, person_id: 'p' + i}, {id: 'b' + i, person_id: 'p' + (i + 20)}],
    type_snapshot: {name: 'Duty ' + (i % 10), definition: {fields: [], requirements: [{minimum: 1}]}}}));
  const findings = Array.from({length: findingCount}, (_, i) => ({shift_id: 's' + (i % 500), person_id: 'p' + (i % 150),
    severity: i % 3 ? 'warning' : 'error', code: 'RULE', message: 'Rule ' + (i % 20)}));
  const ctx = {me: {organisation: {timezone: 'Etc/GMT-2', week_start: 6}, person_id: null},
    catalogues: {people, services: [{id: 'v', name: 'Clinic'}], locations: [{id: 'l', name: 'Room'}], memberships: [], categories: [], assignment_types: []}};
  const data = {workspace: {id: 'w', revision: 1, status: 'draft', starts_on: day, ends_on: '2026-10-06', validation: {findings, coverage: []}}, shifts, wishes: []};
  const hooks = {name: p => (p && p.display_name) || '', code: () => 'X', details: () => {}, dnd: n => n, proposal: null,
    editable: true, fresh: true, selected: new Set(), onSelect: () => {}, refresh: async () => {}, tallies: true};
  const period = {days: [day], page: 0, has_previous: false, has_next: false, unit: 'day'};
  const draw = () => m.dayTimeline(ctx, data, shifts, period, () => {}, hooks, () => {}, document.createElement('div'));
  if (mode === 'inspect') {
    let sessionReads = 0, severityReads = 0;
    for (const finding of findings) {
      const {shift_id, severity} = finding;
      Object.defineProperty(finding, 'shift_id', {get: () => { sessionReads++; return shift_id; }});
      Object.defineProperty(finding, 'severity', {get: () => { severityReads++; return severity; }});
    }
    const {root} = draw();
    const issueCounts = [...root.querySelectorAll('.sd-bar[aria-label]')].map(
      bar => Number(bar.getAttribute('aria-label').match(/([0-9]+) issues?/)?.[1] || 0));
    return {sessionReads, severityReads, issueCounts};
  }
  draw();  // warm up
  if (mode === 'count') {
    const {created, layout} = (""" + COUNT_WORK + """)(() => draw());
    return {created, layout};
  }
  const t = performance.now();
  for (let k = 0; k < 5; k++) draw();
  return {ms: (performance.now() - t) / 5};
}"""


def test_day_view_reads_each_sessions_findings_once(browser, live_server, h):
    """RESP-REVIEW: the Day view indexes the check's findings by session once per draw; before, each of the day's
    sessions scanned every finding several times (its errors, each person's team check, its issue count). The counted
    draw reads each finding's session once and the severity only of findings on the day's 20 sessions (1,200 of 30,000);
    each bar still says its 20 blocking findings. Counted, not timed: ten times the findings (3,000 to 30,000, the same
    people with blocking findings on each session) builds the same elements and forces the same layout reads."""
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'people')
        few = page.evaluate(DAY, [3000, 'count'])
        many = page.evaluate(DAY, [30000, 'count'])
        assert few['created'] > 0 and many == few, (few, many)
        checked = page.evaluate(DAY, [30000, 'inspect'])
        assert checked == {'sessionReads': 30000, 'severityReads': 1200, 'issueCounts': [20] * 20}
    finally:
        context.close()


@pytest.mark.wall_benchmark
def test_day_view_with_30000_findings_draws_about_as_fast_as_with_none(browser, live_server, h):
    """The Day view's draw time beside the counted check above; advisory wall benchmark, never a merge gate."""
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'people')
        none = page.evaluate(DAY, [0, 'time'])
        many = page.evaluate(DAY, [30000, 'time'])
        print('day draw', {'no findings': none, '30,000 findings': many})
        slack = 3 if os.environ.get('CI') else 2
        assert many['ms'] <= none['ms'] * slack + 10, (none, many)
    finally:
        context.close()


RULE_MARKS = """async ([extra, check]) => {
  const m = await window.importBundle('planner_rules.js');
  // A department rota: 28 days, 1,000 sessions (500 on screen), 150 people; 600 ordinary marks, plus `extra` marks on
  // sessions and a duty that are not on screen (20 sessions each), which a scan of every mark per node read for every node.
  const days = Array.from({length: 28}, (_, i) => new Date(Date.UTC(2026, 9, 4 + i)).toISOString().slice(0, 10));
  const shifts = Array.from({length: 1000}, (_, i) => ({id: 's' + i, start: `${days[i % 28]}T08:00:00+02:00`, end: `${days[i % 28]}T12:00:00+02:00`, participants: []}));
  const mark = (n, o) => ({kind: 'template_line', rule_id: 'r' + (n % 5), rule_name: 'Rule ' + (n % 5), text: 'Mark ' + n, by: null, at: null,
    people: [], services: [], locations: [], types: [], days: null, sessions: [], global: false, ...o});
  const markers = [];
  for (let n = 0; n < 600; n++) markers.push(mark(n, n % 3 === 0 ? {people: ['p' + (n % 150)], days: [n % 28, (n + 3) % 28]}
    : n % 3 === 1 ? {sessions: [n % 500, (n * 7) % 1000]} : {days: [n % 28]}));
  for (let n = 0; n < extra; n++) markers.push(mark(600 + n, {sessions: Array.from({length: 20}, (_, k) => 500 + ((n + k * 25) % 500)), types: ['off-screen'], days: [n % 28]}));
  const id = 'perf-marks-' + extra;
  const map = {days, shifts: shifts.map(s => s.id), checked: true, fresh: true, rules: [], markers};
  const real = window.fetch;
  window.fetch = (url, o) => String(url).includes('/rule-map') ? Promise.resolve(new Response(JSON.stringify(map), {status: 200, headers: {'Content-Type': 'application/json'}})) : real(url, o);
  const ctx = {me: {identity_id: 'me', organisation: {timezone: 'Etc/GMT-2'}}, catalogues: {people: []}};
  const data = {workspace: {id, revision: 1, status: 'draft', name: 'Perf', starts_on: days[0], ends_on: '2026-11-01', validation: {findings: []}},
    shifts, current_fingerprint: 'f', current_availability_revision: 1};
  const hooks = {editable: true, canPropose: false, canRequestException: false, policy: () => undefined, sentence: () => '',
    changeForEveryone: () => {}, rotaChanges: () => {}, refresh: async () => {}};
  const body = document.createElement('div'), main = document.createElement('div');
  body.append(main); document.body.append(body);
  const targets = [
    ...Array.from({length: 500}, (_, i) => ({kind: 'session', label: 'S' + i, shift: 's' + i})),
    ...Array.from({length: 150}, (_, i) => ({kind: 'person', label: 'P' + i, person: 'p' + i, days: i % 2 ? [days[i % 28]] : []})),
    ...Array.from({length: 300}, (_, i) => ({kind: 'assignment', label: 'A' + i, person: 'p' + (i % 150), shift: 's' + i})),
    ...days.map(d => ({kind: 'day', label: d, day: d}))];
  const tagged = target => m.tag(document.createElement('div'), target);
  const nodes = targets.map(tagged);
  main.append(...nodes);
  const waitForSweep = async () => {
    for (let frame = 0; frame < 600 && main.dataset.rkRules === undefined; frame++) {
      await new Promise(resolve => requestAnimationFrame(resolve));
    }
    if (main.dataset.rkRules === undefined) throw new Error('Rule mark sweep did not finish');
  };
  try {
    const loaded = await m.loadRuleMap(data);
    let markerReads = 0;
    for (const [index, marker] of loaded.markers.entries()) {
      Object.defineProperty(loaded.markers, index, {get: () => { markerReads++; return marker; }});
    }
    m.mountRules(ctx, data, body, main, hooks);
    await waitForSweep();
    const runs = [];
    for (let k = 0; k < 3; k++) {
      markerReads = 0;
      delete main.dataset.rkRules;
      const replacement = tagged(targets[k]);
      nodes[k].replaceWith(replacement);
      nodes[k] = replacement;
      await waitForSweep();
      runs.push(markerReads);
    }
    let differences = 0;
    if (check) {
      // The scan this replaced, as it was: every node's marks must be the same marks in the same order.
      const di = d => days.indexOf(d), shiftDay = id => days[Number(id.slice(1)) % 28], si = id => map.shifts.indexOf(id);
      const old = t => {const d = t.day ? di(t.day) : t.shift ? di(shiftDay(t.shift)) : -1, on = x => d < 0 || !x.days || x.days.includes(d);
        return markers.filter(x => t.kind === 'day' ? !!x.days && x.days.includes(d) && !x.people.length && !x.services.length && !x.locations.length && !x.types.length
          : t.kind === 'person' ? x.people.includes(t.person) && (!t.days.length || !x.days || t.days.some(y => x.days.includes(di(y))))
          : t.kind === 'assignment' ? (x.people.includes(t.person) || x.sessions.includes(si(t.shift))) && on(x)
          : x.sessions.includes(si(t.shift)));};
      const label = xs => {const words = xs.map(x => `Own number: ${x.text}`);return xs.length === 1 ? words[0] : `${xs.length} exceptions: ${words.join('; ')}`;};
      targets.forEach((t, i) => {const want = old(t), got = nodes[i].querySelector(':scope>.rk-mark');
        if ((want.length ? label(want) : null) !== (got ? got.getAttribute('aria-label') : null)) differences++;});
    }
    return {markerReads: Math.max(...runs), marked: main.querySelectorAll('.rk-mark').length, differences};
  } finally {window.fetch = real; body.remove();}
}"""


def test_rule_marks_sweep_reads_indexes_not_every_mark_per_node(browser, live_server, h):
    """The sweep reads indexed candidates for each tagged node. A scan of the source markers per node would read
    the whole array 978 times per sweep, including markers on sessions that never appear on screen."""
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'people')
        few = page.evaluate(RULE_MARKS, [0, True])
        many = page.evaluate(RULE_MARKS, [6000, False])
        assert few['differences'] == 0 and few['marked'] > 300, few
        assert many['marked'] == few['marked'], (few, many)  # the extra marks name no session on screen
        assert few['markerReads'] <= 2 * 600, few
        assert many['markerReads'] <= 2 * 6600, many
    finally:
        context.close()


COLOUR_BY_RANK = """async (memberships) => {
  const m = await window.importBundle('planner_week.js'), dom = await window.importBundle('dom.js');
  const days = Array.from({length: 7}, (_, i) => `2026-10-${String(4 + i).padStart(2, '0')}`);
  // 150 people; each person's membership history (older ranks ended, the current one last).
  const per = Math.max(1, Math.round(memberships / 150));
  const rows = Array.from({length: 150 * per}, (_, i) => {const p = i % 150, k = Math.floor(i / 150), now = k === per - 1;
    return {id: 'm' + i, person_id: 'p' + p, category_id: 'c' + (now ? p % 6 : (p + k + 1) % 6), starts_on: now ? '2020-01-01' : '2010-01-01', ends_on: now ? null : '2019-12-31'};});
  let membershipReads = 0;
  for (const [index, row] of rows.entries()) {
    Object.defineProperty(rows, index, {get: () => { membershipReads++; return row; }});
  }
  const ctx = {me: {organisation: {timezone: 'Etc/GMT-2', week_start: 6}, person_id: null},
    catalogues: {people: Array.from({length: 150}, (_, i) => ({id: 'p' + i, display_name: 'Person ' + i})), services: [],
      memberships: rows, categories: Array.from({length: 6}, (_, i) => ({id: 'c' + i, name: 'Rank ' + i})), locations: [], assignment_types: []}};
  const s = {id: 's', assignment_type_id: 't', service_ids: ['v'], type_snapshot: {name: 'Duty'}};
  const was = m.weekView.colourBy; m.weekView.colourBy = 'role';
  try {
    const rule = m.colourRule(ctx, days, dom.legend('Key', true));
    const hues = [];
    for (let i = 0; i < 1000; i++) {
      hues.push(rule.seenChip(s, 'p' + (i % 150), document.createElement('span')));
    }
    return {membershipReads, hues: hues.slice(0, 6)};
  } finally { m.weekView.colourBy = was; }
}"""


def test_colour_by_rank_reads_each_persons_rank_once_per_draw(browser, live_server, h):
    """RESP-REVIEW S4: Colour by Rank finds each person's current rank from memberships indexed once per draw; before,
    every chip scanned every membership (1,000 chips × 200 memberships at department scale, more with history)."""
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'people')
        few_count, many_count = 150, 6000
        few = page.evaluate(COLOUR_BY_RANK, few_count)
        many = page.evaluate(COLOUR_BY_RANK, many_count)
        assert few_count <= few['membershipReads'] <= 2 * few_count, few
        assert many_count <= many['membershipReads'] <= 2 * many_count, many
        assert few['hues'] == many['hues'], (few, many)  # the same current rank either way
    finally:
        context.close()
