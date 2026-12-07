"""P0 edit latency (PERF slice c + LEAD-UIUX, 8 Nov 2026): edit_delta.ts withoutOwnCheck, the one place a live pulse's
changes lose this page's own rota check (its job_id: settle applies that job's delta). Someone else's change in the
same pulse must still be refreshed; a pulse that says only "your check landed", with nobody's activity moved, is
skipped. The real compiled module in Node (logic only, no DOM)."""
import json
import subprocess

ROTA, OWN_JOB = 'rota-1', 'job-own'


def without_own_check(client_modules, changes, moved):
    script = (f"const m=await import({json.dumps((client_modules/'edit_delta.js').as_uri())});const a=JSON.parse(process.argv[1]);"
              # The page's own check: a workspace change for the open rota naming the job it waits for.
              "const own=c=>c.scope==='workspace'&&c.id===a.rota&&c.job_id===a.job;"
              "console.log(JSON.stringify(m.withoutOwnCheck(a.changes,own,a.moved)));")
    out = subprocess.run(['node', '--input-type=module', '-e', script,
                          json.dumps({'changes': changes, 'moved': moved, 'rota': ROTA, 'job': OWN_JOB})],
                         capture_output=True, text=True, check=True, timeout=15)
    return json.loads(out.stdout)


def test_someone_elses_change_in_the_same_pulse_is_still_refreshed(client_modules):
    check = {'scope': 'workspace', 'id': ROTA, 'job_id': OWN_JOB}
    edit = {'scope': 'workspace', 'id': ROTA}  # another person's edit to the same rota (no job)
    got = without_own_check(client_modules, [check, edit], moved=True)
    assert got == {'changes': [edit], 'skip': False}
    # Even with nobody's activity counted as moved, a change other than the check is never dropped.
    assert without_own_check(client_modules, [check, edit], moved=False) == {'changes': [edit], 'skip': False}
    # Another check's job (another tab, another rota) is not this page's: it stays.
    other = {'scope': 'workspace', 'id': ROTA, 'job_id': 'job-other'}
    assert without_own_check(client_modules, [check, other], moved=False) == {'changes': [other], 'skip': False}


def test_a_pulse_that_is_only_this_pages_check_is_skipped(client_modules):
    check = {'scope': 'workspace', 'id': ROTA, 'job_id': OWN_JOB}
    assert without_own_check(client_modules, [check], moved=False) == {'changes': [], 'skip': True}
    # Somebody's activity moved: not skipped (the rest of the pulse logic decides what to read).
    assert without_own_check(client_modules, [check], moved=True) == {'changes': [], 'skip': False}


def test_a_pulse_without_the_check_is_untouched(client_modules):
    changes = [{'scope': 'requests', 'id': None}]
    assert without_own_check(client_modules, changes, moved=True) == {'changes': changes, 'skip': False}
    assert without_own_check(client_modules, None, moved=False) == {'changes': None, 'skip': False}


def run_inbox_alerts(client_modules, body):
    script = (
        "globalThis.document={cookie:''};"
        "globalThis.matchMedia=()=>({matches:false,addEventListener(){}});"
        f"const m=await import({json.dumps((client_modules / 'notifications.js').as_uri())});"
        f"const out=(()=>{{{body}}})();console.log(JSON.stringify(out));"
    )
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, check=True, timeout=15)
    return json.loads(out.stdout)


def test_inbox_alerts_baseline_and_overlapping_rises_deliver_each_new_item_once(client_modules):
    """Issue 2427: start-up baseline turns pre-stream arrivals into rises without re-toasting earlier unread rows,
    overlapping reads in any completion order deliver every new arrival once without mutating caller arrays, and
    failed reads roll back only when no newer pulse or settled read moved on."""
    got = run_inbox_alerts(client_modules, r"""
const n = (id, read_at = null) => ({id, title: 'Title ' + id, read_at});

// 1. Start-up records a pre-existing baseline (1 unread), then 1 arrival before the first stream pulse.
const s1 = m.freshInboxAlerts();
m.setInboxBaseline(s1, 1);
const r1 = m.beginInboxRise(s1, 2);
const snapshot = Object.freeze([n('new-1'), n('old-0')]);
const startupArrivals = m.takeInboxArrivals(s1, r1.seq, 2, {notifications: snapshot, unread_total: 2}).map(x => x.id);
const sameCount = m.beginInboxRise(s1, 2);

// 2. Two overlapping rises: in-order completion (read 1 sees [a], read 2 sees [b, a]).
const s2 = m.freshInboxAlerts();
m.setInboxBaseline(s2, 0);
const in1 = m.beginInboxRise(s2, 1);
const in2 = m.beginInboxRise(s2, 2);
const inFirst = m.takeInboxArrivals(s2, in1.seq, 1, {notifications: [n('a')], unread_total: 1}).map(x => x.id);
const inSecond = m.takeInboxArrivals(s2, in2.seq, 2, {notifications: [n('b'), n('a')], unread_total: 2}).map(x => x.id);

// 3. Two overlapping rises: out-of-order completion (read 2 finishes first with [b, a], stale read 1 lands late).
const s3 = m.freshInboxAlerts();
m.setInboxBaseline(s3, 1);
const ooo1 = m.beginInboxRise(s3, 2);
const ooo2 = m.beginInboxRise(s3, 3);
const oooSecondFirst = m.takeInboxArrivals(s3, ooo2.seq, 3, {notifications: [n('b'), n('a'), n('old')], unread_total: 3}).map(x => x.id);
const oooFirstLate = m.takeInboxArrivals(s3, ooo1.seq, 2, {notifications: [n('a'), n('old')], unread_total: 2}).map(x => x.id);

// 4. Two overlapping rises where read 1 already sees both [b, a], and read 2 also sees [b, a].
const s4 = m.freshInboxAlerts();
m.setInboxBaseline(s4, 0);
const both1 = m.beginInboxRise(s4, 1);
const both2 = m.beginInboxRise(s4, 2);
const bothFirst = m.takeInboxArrivals(s4, both1.seq, 1, {notifications: [n('b'), n('a')], unread_total: 2}).map(x => x.id);
const bothSecond = m.takeInboxArrivals(s4, both2.seq, 2, {notifications: [n('b'), n('a')], unread_total: 2}).map(x => x.id);

// 5. Failed read rolls back seen so the next pulse retries; unread drop resets toasted so a later arrival still rises.
const s5 = m.freshInboxAlerts();
m.setInboxBaseline(s5, 1);
const f1 = m.beginInboxRise(s5, 2);
m.failInboxRise(s5, f1.seq, 2, f1.before);
const retry = m.beginInboxRise(s5, 2);
const retried = m.takeInboxArrivals(s5, retry.seq, 2, {notifications: [n('c'), n('old')], unread_total: 2}).map(x => x.id);
const dropped = m.beginInboxRise(s5, 0);
const afterDrop = m.beginInboxRise(s5, 1);
const postDrop = m.takeInboxArrivals(s5, afterDrop.seq, 1, {notifications: [n('d'), n('c', '2026-10-01')], unread_total: 1}).map(x => x.id);

// 6. setInboxBaseline (e.g. opening the bell menu or marking read) supersedes an earlier in-flight read.
const s6 = m.freshInboxAlerts();
m.setInboxBaseline(s6, 0);
const staleRise = m.beginInboxRise(s6, 1);
m.setInboxBaseline(s6, 1);
const superseded = m.takeInboxArrivals(s6, staleRise.seq, 1, {notifications: [n('e')], unread_total: 1}).map(x => x.id);

return {
  startupArrivals, snapshotOrder: snapshot.map(x => x.id), sameCount,
  inFirst, inSecond,
  oooSecondFirst, oooFirstLate,
  bothFirst, bothSecond,
  retried, dropped, postDrop,
  superseded,
};
""")
    assert got == {
        'startupArrivals': ['new-1'],
        'snapshotOrder': ['new-1', 'old-0'],
        'sameCount': None,
        'inFirst': ['a'],
        'inSecond': ['b'],
        'oooSecondFirst': ['a', 'b'],
        'oooFirstLate': [],
        'bothFirst': ['a', 'b'],
        'bothSecond': [],
        'retried': ['c'],
        'dropped': None,
        'postDrop': ['d'],
        'superseded': [],
    }, got


def test_inbox_alerts_drop_during_inflight_rise_does_not_poison_subsequent_toasts(client_modules):
    """Review follow-up: an unread drop while an earlier rise read is in flight supersedes that pre-drop read so
    its late resolution or failure can never raise `toasted` above `seen` and swallow later toasts."""
    got = run_inbox_alerts(client_modules, r"""
const n = (id, read_at = null) => ({id, title: 'Title ' + id, read_at});

// Variant A: 0->1 rise r1, drop ->0, r1 resolves late ([a], unread_total:1), then 0->1 rise r2 resolves ([b, a(read)], unread_total:1).
const a = m.freshInboxAlerts();
m.setInboxBaseline(a, 0);
const r1a = m.beginInboxRise(a, 1);
const dropA = m.beginInboxRise(a, 0);
const lateA = m.takeInboxArrivals(a, r1a.seq, 1, {notifications: [n('a')], unread_total: 1}).map(x => x.id);
const stateAfterLateA = {seen: a.seen, toasted: a.toasted};
const r2a = m.beginInboxRise(a, 1);
const nextA = m.takeInboxArrivals(a, r2a.seq, 1, {notifications: [n('b'), n('a', '2026-10-01')], unread_total: 1}).map(x => x.id);

// Variant B: 1->2 rise r1, drop ->1, 1->2 rise r2 starts, r1 resolves BEFORE r2, then r2 resolves.
const b = m.freshInboxAlerts();
m.setInboxBaseline(b, 1);
const r1b = m.beginInboxRise(b, 2);
const dropB = m.beginInboxRise(b, 1);
const r2b = m.beginInboxRise(b, 2);
const preDropB = m.takeInboxArrivals(b, r1b.seq, 2, {notifications: [n('a'), n('old')], unread_total: 2}).map(x => x.id);
const stateBeforeR2b = {seen: b.seen, toasted: b.toasted};
const postDropB = m.takeInboxArrivals(b, r2b.seq, 2, {notifications: [n('b'), n('old')], unread_total: 2}).map(x => x.id);

// Variant C: r1 (0->1) sees unread_total:2 ([b, a]) and toasts both, then unread drops to 1 (a read), then c arrives (1->2).
const c = m.freshInboxAlerts();
m.setInboxBaseline(c, 0);
const r1c = m.beginInboxRise(c, 1);
const firstC = m.takeInboxArrivals(c, r1c.seq, 1, {notifications: [n('b'), n('a')], unread_total: 2}).map(x => x.id);
const stateAfterFirstC = {seen: c.seen, toasted: c.toasted};
const dropC = m.beginInboxRise(c, 1);
const r2c = m.beginInboxRise(c, 2);
const nextC = m.takeInboxArrivals(c, r2c.seq, 2, {notifications: [n('c'), n('b'), n('a', '2026-10-01')], unread_total: 2}).map(x => x.id);

// Variant D: pre-drop read fails after a drop -> must not roll back post-drop seen count.
const d = m.freshInboxAlerts();
m.setInboxBaseline(d, 1);
const r1d = m.beginInboxRise(d, 2);
m.beginInboxRise(d, 0);
m.failInboxRise(d, r1d.seq, 2, r1d.before);
const stateAfterFailD = {seen: d.seen, toasted: d.toasted};

return {
  dropA, lateA, stateAfterLateA, nextA,
  dropB, preDropB, stateBeforeR2b, postDropB,
  firstC, stateAfterFirstC, dropC, nextC,
  stateAfterFailD,
};
""")
    assert got == {
        'dropA': None,
        'lateA': [],
        'stateAfterLateA': {'seen': 0, 'toasted': 0},
        'nextA': ['b'],
        'dropB': None,
        'preDropB': [],
        'stateBeforeR2b': {'seen': 2, 'toasted': 1},
        'postDropB': ['b'],
        'firstC': ['a', 'b'],
        'stateAfterFirstC': {'seen': 2, 'toasted': 2},
        'dropC': None,
        'nextC': ['c'],
        'stateAfterFailD': {'seen': 0, 'toasted': 0},
    }, got


def test_has_list_change_marks_non_own_list_scopes_and_unspecified_moves(client_modules):
    script = (
        f"const m=await import({json.dumps((client_modules/'edit_delta.js').as_uri())});"
        "const listScopes=['catalogue','people','rules','access'];"
        "const own=c=>c.command==='mine';"
        "console.log(JSON.stringify({"
        "  offPageCatalogue:m.hasListChange([{scope:'catalogue',id:null}],own,listScopes,true),"
        "  offPagePeople:m.hasListChange([{scope:'people',id:'p1'}],own,listScopes,true),"
        "  workspaceOnly:m.hasListChange([{scope:'workspace',id:'w1'}],own,listScopes,true),"
        "  ownRuleWrite:m.hasListChange([{scope:'rules',id:null,command:'mine'}],own,listScopes,false),"
        "  mixedOwnAndOther:m.hasListChange([{scope:'rules',id:null,command:'mine'},{scope:'catalogue',id:null}],own,listScopes,true),"
        "  nullMoved:m.hasListChange(null,own,listScopes,true),"
        "  nullUnmoved:m.hasListChange(null,own,listScopes,false),"
        "}));"
    )
    out = subprocess.run(['node', '--input-type=module', '-e', script],
                         capture_output=True, text=True, check=True, timeout=15)
    assert json.loads(out.stdout) == {
        'offPageCatalogue': True,
        'offPagePeople': True,
        'workspaceOnly': False,
        'ownRuleWrite': False,
        'mixedOwnAndOther': True,
        'nullMoved': True,
        'nullUnmoved': False,
    }


def test_missing_catalogue_refs_finds_unseen_shift_ids_and_respects_checked_bound(client_modules):
    script = (
        f"const m=await import({json.dumps((client_modules/'edit_delta.js').as_uri())});"
        "const catalogues={services:[{id:'s1'}],locations:[{id:'l1'}],assignment_types:[{id:'t1'}],people:[{id:'p1'}]};"
        "const knownShift={service_ids:['s1'],location_id:'l1',assignment_type_id:'t1',participants:[{person_id:'p1',supervisor_person_id:null}]};"
        "const staleShift={service_ids:['s1','s2','s2'],location_id:'l2',assignment_type_id:'t2',"
        "  participants:[{person_id:'p2',supervisor_person_id:'p3'},{person_id:'p1',supervisor_person_id:null}]};"
        "const checked=new Set(['services:s2','people:p3']);"
        "console.log(JSON.stringify({"
        "  empty:m.missingCatalogueRefs([],catalogues),"
        "  allPresent:m.missingCatalogueRefs([knownShift],catalogues),"
        "  stale:m.missingCatalogueRefs([staleShift],catalogues).sort(),"
        "  bounded:m.missingCatalogueRefs([staleShift],catalogues,checked).sort(),"
        "}));"
    )
    out = subprocess.run(['node', '--input-type=module', '-e', script],
                         capture_output=True, text=True, check=True, timeout=15)
    assert json.loads(out.stdout) == {
        'empty': [],
        'allPresent': [],
        'stale': ['assignment_types:t2', 'locations:l2', 'people:p2', 'people:p3', 'services:s2'],
        'bounded': ['assignment_types:t2', 'locations:l2', 'people:p2'],
    }
