"""app.ts behaviours run from the compiled app.js in Node: app.js boots the whole app on import, so (as in
test_perf_frontend_audit.py) the functions under test are cut from the compiled source and run with controlled I/O.
A cut that no longer matches fails loudly (the regex finds nothing), never silently."""
import json
import re
import subprocess

from .test_client_bidi import DOM_GLOBALS


def cut(source, pattern):
    found = re.findall(pattern, source, re.S)
    assert len(found) == 1, f'{pattern!r} matched {len(found)} times in the compiled app.js'
    return found[0]


def node(script):
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=15)
    assert out.returncode == 0, out.stdout + out.stderr
    return json.loads(out.stdout)


def test_audit_feed_renders_rule_names_and_versions(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    words = cut(source, r'\n(const AUDIT_NOUN = .*?\nfunction auditWords\(.*?\n\})\n')
    feed = cut(source, r'\n(function auditFeed\(.*?\n\})\n')
    setup = f"""
const {{AUDIT_ACTION_CATALOGUE}}=await import({json.dumps((client_modules/'generated.js').as_uri())});
const {{el,isolate}}=await import({json.dumps((client_modules/'dom.js').as_uri())});
document.createDocumentFragment=()=>new N('fragment');
const zone=()=> 'UTC', toLocal=value=>value, formatTime=value=>value.slice(11,16);
const rovingList=()=>{{}}, iconButton=()=>el('button',{{}});
"""
    shown = node(DOM_GLOBALS + setup + words + feed + r"""
const event={kind:'policy',action:'policy.activate',target_label:'Workload limit v3',actor_id:'a',
  actor_display_name:'Approver',created_at:'2028-01-03T10:10:00Z',detail:{}};
const history=auditFeed([event,event,{...event,kind:'rule',action:'rule.propose',actor_display_name:'Administrator'},
  {...event,target_label:null}]);
const changes=history.children.filter(child=>child.className==='audit-row').map(row=>row.children[2]);
console.log(JSON.stringify(changes.map(change=>[change.textContent,change.querySelectorAll('bdi').map(n=>n.textContent)])));
""")
    assert shown == [
        ['Approver activated Workload limit v3', ['Workload limit v3']],
        ['Approver activated Workload limit v3', ['Workload limit v3']],
        ['Administrator proposed Workload limit v3', ['Workload limit v3']],
        ['Approver activated a rule', []],
    ]


def test_succeeded_sequence_step_has_no_standalone_review_controls(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    linked = cut(source, r'\n(const LINKED_STEP_RESULT = .*?;\nconst sequenceStepResult = .*?;)\n')
    current = cut(source, r'\n(const currentGeneration = .*?;)\n')
    jobs_helpers = cut(source, r'\n(const jobsOf = .*?;\nconst confirmedJobs = .*?;)\n')
    waiting = cut(source, r'\n(function waitingJob\(data\) \{.*?\n\})\n')
    finish = cut(source, r'\n\s*(const finishLive = async \(id\) => \{.*?\n\s*\};)\n')
    panel = cut(source, r'else (if \(latestRead && sequenceStepResult\(latestRead\)\) \{.*?\}\s*)else if \(latestRead\)')
    got = node(r"""
const data={workspace:{id:'draft',status:'draft'}},editable=true,target={hidden:true};
const currency=()=>'',nothingToApply=()=>false,dismissedJobs=new Set(),DONE_JOB=['succeeded','applied'];
let job,lastJobs,finished,wasRunning;
const ours=x=>x,get=async()=>({job}),liveHooks=()=>({}),scoreDelta=()=>0;
const liveView=async()=>({liveRun:()=>({finish:(_,card)=>{finished=card;}})});
""" + '\n'.join((linked, jobs_helpers, current, waiting, finish)) + r"""
function panelActions(latestRead){
  const actions=[],feedback={append:action=>actions.push(action)},sub={},w=data.workspace;
  const st=()=>({step:3}),solverReceipt=()=>null,button=label=>label,outcome=(_tone,_label,action)=>action;
  let latestRun,staleNote;
""" + panel + r"""
  return actions;
}
async function controls(status,bound){
  job={id:'run',kind:'generation',status,outcome:'complete',sequence_bound:bound,
    result:{status:'candidate_feasible',validation:{valid:true},additions:[{}]}};
  lastJobs={id:'draft',outcome:{status:'loaded',data:{jobs:[job]}}};
  await finishLive(job.id);
  return {panel:currentGeneration(job,data),panelActions:panelActions(job),proposalBadge:!!waitingJob(data),
    cardReview:!!finished?.review,cardApply:!!finished?.apply};
}
console.log(JSON.stringify({
  standalone:await controls('succeeded',false),linked:await controls('succeeded',true),
  applied:await controls('applied',true)
}));""")
    hidden = dict.fromkeys(('panel', 'proposalBadge', 'cardReview', 'cardApply'), False)
    assert got == {
        'standalone': {**dict.fromkeys(hidden, True), 'panelActions': []},
        'linked': {**hidden, 'panelActions': ['View run details']},
        'applied': {**hidden, 'panelActions': []},
    }


def test_tab_alert_and_app_badge_follow_push_switches(client_modules):
    app = (client_modules / 'app.js').read_text(encoding='utf-8')
    pwa = (client_modules / 'pwa.js').read_text(encoding='utf-8')
    show_unread = cut(app, r'\n(function showUnread\(unread\) \{.*?\n\})\n')
    inbox_pulse = cut(app, r'\n(async function inboxPulse\(unread, pushEnabled\) \{.*?\n\})\n')
    tab_alerts = cut(pwa, r'\nexport (const tabAlertsOn = .*?;)\n')
    set_badge = cut(pwa, r'\nexport (function setBadge\(unread\) \{.*?\n\})\n')
    apply_pulse = cut(app, r'\n\s*(if \(typeof pulse.unread === .number.\)\s+void inboxPulse\(pulse.unread, pulse.push_enabled === true\)'
                           r'\.catch\(.*?\}\);)')
    got = node(
        "globalThis.document={cookie:'',hidden:false};"
        "globalThis.matchMedia=()=>({matches:false,addEventListener(){}});"
        f"const n=await import({json.dumps((client_modules / 'notifications.js').as_uri())});"
        r"""
const {freshInboxAlerts,beginInboxRise,takeInboxArrivals,failInboxRise}=n;
let inboxAlerts=freshInboxAlerts(),seenUnread=null,tabPushEnabled=false,wanted=true,pushOnDevice=false,release,reads=0,unreadShown=0;
let session=0;const sessionKey=()=>session;
const navBadges={},unreadCount=n=>n,applyNavBadges=()=>{},badges=[],alerts=[],view='inbox';
const document={hidden:true},Notification={permission:'granted'},window={Notification};
const tabAlertsWanted=()=>wanted,pushOnHere=()=>pushOnDevice;
// Each read names a new message, so only the switches (not repeat suppression) can hold an alert back.
const freshBackground=async()=>({notifications:[{title:'Update',id:String(++reads)}]});
const sessionChanged=()=>false,reportError=e=>{throw e;};  // An unexpected failure fails the check.
const worker={showNotification:async title=>alerts.push(title)};
let getRegistration=async()=>worker;
const navigator={setAppBadge:async n=>badges.push(n),clearAppBadge:async()=>badges.push(0),
  serviceWorker:{getRegistration:()=>getRegistration()}};
""" + '\n'.join([show_unread, inbox_pulse, tab_alerts, set_badge]) + r"""
function applyPulse(pulse){""" + apply_pulse + r"""}
applyPulse({unread:0});                       // A mixed-version server omits the switch.
await inboxPulse(1,false);                     // The inbox count still rises.
const off={bell:navBadges.inbox,alerts:alerts.length};
await inboxPulse(1,true);                      // Re-enabling does not replay the muted rise.
await inboxPulse(2,true);
wanted=false;
await inboxPulse(3,true);
wanted=true;pushOnDevice=true;
await inboxPulse(4,true);
pushOnDevice=false;
const waiting=new Promise(ready=>{getRegistration=()=>new Promise(resolve=>{release=resolve;ready();});});
const pending=inboxPulse(5,true);
await waiting;
await inboxPulse(5,false);                     // The shutdown arrives before the browser call.
release(worker);
await pending;
const changing=new Promise(ready=>{getRegistration=()=>new Promise(resolve=>{release=resolve;ready();});});
const previousAccount=inboxPulse(6,true);
await changing;
session++;                                     // Sign-in moved the session before the account's state was reset.
await inboxPulse(5,true);                      // The new account also allows alerts.
release(worker);
await previousAccount;
console.log(JSON.stringify({off,bell:navBadges.inbox,badges,alerts,reads}));""")
    assert got == {'off': {'bell': 1, 'alerts': 0}, 'bell': 5, 'badges': [0, 0, 1, 2, 3, 4, 5, 0, 6, 5],
                   'alerts': ['Update'], 'reads': 6}


def test_model_proven_stop_hides_continue_search(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    allowed = cut(source, r'const continuationAllowed\s*=\s*(.*?);')
    resumable = cut(source, r'const resumable\s*=\s*(.*?);')
    got = node(r"""
const check=(reason,bound=false)=>{
  const editable=true,cpSat=true,currentDraft=true,stale=false,discarded=false,canContinue=false;
  const latest={currency:'',status:'succeeded',sequence_bound:bound},result={resume_available:true,status:'candidate_feasible',search_stop:{reason}};
  const continuationAllowed=(""" + allowed + r""");
  return (""" + resumable + r""");
};
console.log(JSON.stringify({optimal:check('optimal'),model:check('model_proven'),plateau:check('plateau'),bound:check('plateau',true)}));""")
    # A run bound to a scheduling sequence never offers Continue, even after a plateau.
    assert got == {'optimal': False, 'model': False, 'plateau': True, 'bound': False}


def test_your_own_stop_or_add_time_on_a_queued_run_is_read_back_within_3_s(client_modules):
    """Restore ee3c5da9f (schedulingPanel): a queued run is read back 3 → 10 → 30 s apart. Your own Stop and keep best
    or Add time restarts that back-off, so its outcome is read 3 s later, not after a 30 s wait. The poll step (the
    queued count and the delay it chooses) and both confirm handlers are the compiled app's own; time never passes."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    count = cut(source, r"\n\s*(queuedPolls = running\?\.status === 'queued' \? queuedPolls \+ 1 : 0;)")
    poll = cut(source, r"\n\s*(rearmPoll = \(\) => \{.*?\n\s*\};\n\s*rearmPoll\(\);)\n")
    stop = cut(source, r"(async \(reason\) => \{ await command\('job\.stop_keep_best'.*?await load\(\); \})")
    add = cut(source, r"(async \(reason\) => \{ await command\('job\.add_time'.*?await load\(\); \})")
    got = node(r"""
let queuedPolls=0,timer,rearmPoll;
const target={hidden:false},document={hidden:false},editable=true,searching=false,streamSeen=0,more={value:()=>15};
const running={id:'run-1',kind:'generation',status:'queued'},response={jobs:[running]},sent=[],delays=[];
const window={clearTimeout:()=>{},setTimeout:(_,delay)=>delays.push(delay)};
const command=async kind=>{sent.push(kind);};
// One poll of the open panel, as schedulingPanel's load: count the queued reads, then choose when to read next.
async function load(){""" + count + poll + r"""}
const stop=""" + stop + ",addTime=" + add + r""";
await load();await load();await load();       // queued for three reads: backed off to 30 s
await stop('Fictional reason');              // your own Stop and keep best
await load();await load();await load();
await addTime('Fictional reason');           // your own Add time
console.log(JSON.stringify({sent,delays}));""")
    assert got['sent'] == ['job.stop_keep_best', 'job.add_time']
    assert got['delays'] == [3000, 10000, 30000, 3000, 10000, 30000, 30000, 3000], got


def test_a_live_update_waits_while_your_command_is_on_its_way_then_the_owed_redraw_runs(client_modules):
    """Restore df743f4d7 (readerBusy, onPulse): a live update that would redraw the page arrives while one of your own
    commands is still on its way; the page is not redrawn under it (an approval panel would close before the activation
    commits). The update is kept, and the redraw it owes runs once the command has finished: the 10 s live tick
    replays it. onPulse, readerBusy, deferPulse/mergePulse and the tick are the compiled app's own."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    merge = cut(source, r'\n(function mergePulse\(older, newer\) \{.*?\n\})\n')
    defer = cut(source, r'\n(const deferPulse = \(pulse\) => \{.*?\};)\n')
    busy = cut(source, r'\n(const readerBusy = \(\) => .*?;)\n')
    on_pulse = cut(source, r'\n(async function onPulse\(given\) \{.*?\n\})\n')
    tick = cut(source, r'\n(window\.setInterval\(\(\) => \{\n\s*if \(!me \|\| document\.visibilityState.*?\}, 10_000\);)\n')
    got = node(f"const {{withoutOwnCheck,hasListChange}}=await import({json.dumps((client_modules / 'edit_delta.js').as_uri())});" + r"""
let me={identity_id:'i',roles:['coordinator'],organisation:{input_revision:1,availability_revision:1}};
let polling=false,drops=0,reconnectQueued=false,connectionInterrupted=false,redrawOwed=false,pulseOwed=false,
  deferredPulse=null,seenActivity=5,catalogues={},catalogueDirty=0,catalogueClean=0,inboxPulseKey='',inboxPending=null,burst=null,burstTimer=0,lastPoll=0,plannerMemo=null;
const LIST_SCOPES=['catalogue','people','rules','access'],missingCatalogueIds=new Set();
const ownChange=()=>false;  // someone else's change
const view='people',routeParts=[],opsBusy=false,connected=true,refreshSkipped=false,workspaceId='',
  autoChecking=false,checkJob=null,autoCheckKey='',renderSerial=0,stream={},streamResume=0,streamSeen=Date.now(),
  checkSettled=new Map(),BADGE_SOURCES={},paths={people:{live:['people']},home:{live:[]},schedule:{live:['workspace']}};
let saving=true;const savingNow=()=>saving,editingNow=()=>false;  // your command is on its way; nothing else is open
const document={visibilityState:'visible',querySelector:()=>null,querySelectorAll:()=>[]};
const refreshes=[],refresh=async(_,scopes)=>{refreshes.push([...scopes]);};
const nothing=()=>{},sessionKey=()=>1,resuming=()=>false,sessionChanged=()=>false,background=async()=>{throw new Error('no read expected');};
const noticeNewVersion=nothing,inboxPulse=nothing,remoteEdit=nothing,applyRemoteEdit=nothing,forgetSchedule=nothing,
  forgetReads=nothing,loadNavBadges=nothing,boot=nothing,showConnection=nothing,flushPulse=nothing,redraw=nothing,renderPage=nothing,listen=nothing,
  applyDriftInputs=nothing;
let liveTick;const window={setInterval:fn=>{liveTick=fn;}};
const settle=async()=>{for(let i=0;i<20;i++)await new Promise(r=>setImmediate(r));};
function liveNeeds(c){return paths[view].live.includes(c.scope);}
""" + merge + defer + busy + on_pulse + tick + r"""
// Someone else's change to People (the page on screen) arrives while your command is on its way.
await onPulse({activity:5,input_revision:2,availability_revision:1,roles:['coordinator'],changes:[{scope:'people',id:null}]});
const during=refreshes.length,kept=!!deferredPulse;
liveTick();await settle();const stillSaving=refreshes.length;   // the next tick, the command still on its way
saving=false;liveTick();await settle();                          // the command has finished: the next tick
console.log(JSON.stringify({during,kept,stillSaving,after:refreshes,left:deferredPulse}));""")
    assert (got['during'], got['kept'], got['stillSaving']) == (0, True, 0), got  # no redraw under the command
    assert got['after'] == [['people']] and got['left'] is None, got             # the owed redraw ran, once


def test_your_own_writes_live_changes_redraw_nothing_in_any_order_or_merge(client_modules):
    """Issue 2435: each live change names the write behind it (LiveChange.command). Your acknowledge and its Undo, both
    pushed while the write was still on its way and merged into one kept update, redraw nothing when the tick replays
    it; someone else's change merged with yours still redraws. onPulse, mergePulse, deferPulse, readerBusy and the tick
    are the compiled app's own; ownChange is api.ts's own match on the keys this page sent."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    merge = cut(source, r'\n(function mergePulse\(older, newer\) \{.*?\n\})\n')
    defer = cut(source, r'\n(const deferPulse = \(pulse\) => \{.*?\};)\n')
    busy = cut(source, r'\n(const readerBusy = \(\) => .*?;)\n')
    on_pulse = cut(source, r'\n(async function onPulse\(given\) \{.*?\n\})\n')
    tick = cut(source, r'\n(window\.setInterval\(\(\) => \{\n\s*if \(!me \|\| document\.visibilityState.*?\}, 10_000\);)\n')
    api = (client_modules / 'api.js').read_text(encoding='utf-8')
    own = cut(api, r'\n(const ownKeys = new Set\(\);)\n') + cut(api, r'\n(export const ownChange = .*?;)\n').replace('export ', '')
    got = node(f"const {{withoutOwnCheck,hasListChange}}=await import({json.dumps((client_modules / 'edit_delta.js').as_uri())});" + r"""
let me={identity_id:'i',roles:['coordinator'],organisation:{input_revision:1,availability_revision:1}};
let polling=false,drops=0,reconnectQueued=false,connectionInterrupted=false,redrawOwed=false,pulseOwed=false,
  deferredPulse=null,seenActivity=5,catalogues={},catalogueDirty=0,catalogueClean=0,inboxPulseKey='',inboxPending=null,burst=null,burstTimer=0,lastPoll=Date.now(),plannerMemo=null;
const LIST_SCOPES=['catalogue','people','rules','access'],missingCatalogueIds=new Set();
const view='rules',routeParts=[],opsBusy=false,connected=true,refreshSkipped=false,workspaceId='',
  autoChecking=false,checkJob=null,autoCheckKey='',renderSerial=0,stream={},streamResume=0,streamSeen=Date.now(),
  checkSettled=new Map(),BADGE_SOURCES={},paths={rules:{live:['rules']},home:{live:[]},schedule:{live:['workspace']}};
let saving=false;const savingNow=()=>saving,editingNow=()=>false;
const document={visibilityState:'visible',querySelector:()=>null,querySelectorAll:()=>[]};
const refreshes=[],refresh=async(_,scopes)=>{refreshes.push([...scopes]);};
const nothing=()=>{},sessionKey=()=>1,resuming=()=>false,sessionChanged=()=>false,background=async()=>{throw new Error('no read expected');};
const noticeNewVersion=nothing,inboxPulse=nothing,remoteEdit=nothing,applyRemoteEdit=nothing,forgetSchedule=nothing,
  forgetReads=nothing,loadNavBadges=nothing,boot=nothing,showConnection=nothing,flushPulse=nothing,redraw=nothing,renderPage=nothing,listen=nothing,
  applyDriftInputs=nothing;
let liveTick;const window={setInterval:fn=>{liveTick=fn;}};
const settle=async()=>{for(let i=0;i<20;i++)await new Promise(r=>setImmediate(r));};
function liveNeeds(c){return paths[view].live.includes(c.scope);}
""" + own + merge + defer + busy + on_pulse + tick + r"""
const pulse=changes=>({activity:5,input_revision:1,availability_revision:1,roles:['coordinator'],changes});
const ack={scope:'rules',id:null,command:'k-ack'},undo={scope:'rules',id:null,command:'k-undo'},
  other={scope:'rules',id:null},unconfirmed={scope:'rules',id:null,command:'k-unconfirmed'};
saving=true;await onPulse(pulse([ack]));                 // the pulse arrives before the reply
const ackHeld=!!deferredPulse;
ownKeys.add('k-ack');ownKeys.add('k-undo');saving=false;  // the replies arrived (api.ts command)
await onPulse(mergePulse(pulse([ack]),pulse([undo])));  // your acknowledge and Undo in one burst
liveTick();await settle();                               // the tick that replays a kept update
const own={ackHeld,refreshes:refreshes.slice(),left:deferredPulse};
await onPulse(mergePulse(pulse([other]),pulse([undo]))); // someone else's change, then yours, in one burst
const mixed=refreshes.splice(0);
saving=true;await onPulse(pulse([unconfirmed]));
const failedHeld=!!deferredPulse,during=refreshes.length;
saving=false;liveTick();await settle();                  // the write ended without a reply: apply its held pulse
console.log(JSON.stringify({own,mixed,failed:{failedHeld,during,refreshes,left:deferredPulse}}));""")
    assert got['own'] == {'ackHeld': True, 'refreshes': [], 'left': None}, got
    assert got['mixed'] == [['rules']], got
    assert got['failed'] == {'failedHeld': True, 'during': 0, 'refreshes': [['rules']], 'left': None}, got


def test_off_page_list_pulse_dirties_catalogues_for_next_ensure_catalogues(client_modules):
    """Issue 3078: a catalogue/people pulse arriving on a view that does not subscribe to those scopes (Requests) reads
    nothing immediately, consumes seenActivity, and marks held catalogues dirty so the next ensureCatalogues() reloads."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    merge = cut(source, r'\n(function mergePulse\(older, newer\) \{.*?\n\})\n')
    defer = cut(source, r'\n(const deferPulse = \(pulse\) => \{.*?\};)\n')
    busy = cut(source, r'\n(const readerBusy = \(\) => .*?;)\n')
    on_pulse = cut(source, r'\n(async function onPulse\(given\) \{.*?\n\})\n')
    hydrated_fn = cut(source, r'\n(const hydrated = .*?;)\n')
    current_fn = cut(source, r'\n(const cataloguesCurrent = .*?;)\n')
    ensure_fn = cut(source, r'\n(function ensureCatalogues\(\) \{.*?\n\})\n')
    got = node(f"const {{withoutOwnCheck,hasListChange}}=await import({json.dumps((client_modules / 'edit_delta.js').as_uri())});" + r"""
let me={identity_id:'i',roles:['coordinator'],organisation:{input_revision:1,availability_revision:1}};
let polling=false,drops=0,reconnectQueued=false,connectionInterrupted=false,redrawOwed=false,pulseOwed=false,
  deferredPulse=null,seenActivity=5,catalogues={_versions:{policies:'v1'}},catalogueDirty=0,catalogueClean=0,hydrating=null,
  inboxPulseKey='',inboxPending=null,burst=null,burstTimer=0,lastPoll=Date.now(),plannerMemo=null;
const LIST_SCOPES=['catalogue','people','rules','access'],LIST_ROLES=['coordinator'],missingCatalogueIds=new Set();
const permits=()=>true,ownChange=()=>false;
const view='requests',routeParts=[],opsBusy=false,connected=true,refreshSkipped=false,workspaceId='',
  autoChecking=false,checkJob=null,autoCheckKey='',renderSerial=0,stream={},streamResume=0,streamSeen=Date.now(),
  checkSettled=new Map(),BADGE_SOURCES={},paths={requests:{live:['requests','swaps','availability','rules']},home:{live:[]},schedule:{live:['workspace','catalogue','people']}};
const savingNow=()=>false,editingNow=()=>false;
const document={visibilityState:'visible',querySelector:()=>null,querySelectorAll:()=>[]};
const refreshes=[],listLoads=[];
const refresh=async(_,scopes)=>{refreshes.push(scopes?[...scopes]:null);};
const loadLists=async full=>{const d=catalogueDirty;listLoads.push(full);catalogueClean=Math.max(catalogueClean,d);return true;};
const nothing=()=>{},sessionKey=()=>1,resuming=()=>false,sessionChanged=()=>false,background=async()=>{throw new Error('no read expected');};
const noticeNewVersion=nothing,inboxPulse=nothing,heldAlready=()=>false,remoteEdit=nothing,applyRemoteEdit=nothing,forgetSchedule=nothing,
  forgetReads=nothing,loadNavBadges=nothing,boot=nothing,showConnection=(ok,e)=>{if(!ok&&e)throw e;},flushPulse=nothing,redraw=nothing,
  renderPage=nothing,listen=nothing,applyDriftInputs=nothing;
function liveNeeds(c){return paths[view].live.includes(c.scope);}
""" + merge + defer + busy + hydrated_fn + current_fn + ensure_fn + on_pulse + r"""
await ensureCatalogues();
const beforePulse=listLoads.length;
await onPulse({activity:6,input_revision:2,availability_revision:1,roles:['coordinator'],changes:[{scope:'catalogue',id:null},{scope:'people',id:null}]});
const onRequests={refreshes:refreshes.slice(),loads:listLoads.length,seenActivity,dirty:catalogueDirty>catalogueClean};
await ensureCatalogues();
const afterFirstNav={loads:listLoads.length,dirty:catalogueDirty>catalogueClean};
await ensureCatalogues();
const afterSecondNav={loads:listLoads.length};
console.log(JSON.stringify({beforePulse,onRequests,afterFirstNav,afterSecondNav}));""")
    assert got == {
        'beforePulse': 0,
        'onRequests': {'refreshes': [], 'loads': 0, 'seenActivity': 6, 'dirty': True},
        'afterFirstNav': {'loads': 1, 'dirty': False},
        'afterSecondNav': {'loads': 1},
    }, got


def test_in_place_schedule_redraw_under_held_pulse_keeps_hydrated_catalogues_until_popover_closes_or_navigation(client_modules):
    """Regression for PR 3098: while a Filter popover holds a non-own catalogue pulse on the loaded Schedule, an in-place
    Schedule redraw keeps already-hydrated catalogues without reading /api/catalogues, while navigating to another route
    or rota, closing the popover, or hydrating unhydrated catalogues still refreshes them."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    merge = cut(source, r'\n(function mergePulse\(older, newer\) \{.*?\n\})\n')
    defer = cut(source, r'\n(const deferPulse = \(pulse\) => \{.*?\};)\n')
    busy = cut(source, r'\n(const readerBusy = \(\) => .*?;)\n')
    on_pulse = cut(source, r'\n(async function onPulse\(given\) \{.*?\n\})\n')
    hydrated_fn = cut(source, r'\n(const hydrated = .*?;)\n')
    current_fn = cut(source, r'\n(const cataloguesCurrent = .*?;)\n')
    needs_fn = cut(source, r'\n(const needsDeferredCatalogues = .*?;)\n')
    keep_fn = cut(source, r'\n(const keepHeldCatalogues = .*?;)\n')
    ensure_fn = cut(source, r'\n(function ensureCatalogues\(\) \{.*?\n\})\n')
    draw_gate = cut(source, r'\n\s*(const keepScheduleCatalogues = .*?;\n\s*try \{\n\s*if \(needsDeferredCatalogues\(\) && !keepHeldCatalogues\(keepScheduleCatalogues\)\)\n\s*await ensureCatalogues\(\);)')
    got = node(f"const {{withoutOwnCheck,hasListChange}}=await import({json.dumps((client_modules / 'edit_delta.js').as_uri())});" + r"""
let me={identity_id:'i',roles:['coordinator'],organisation:{input_revision:1,availability_revision:1}};
let polling=false,drops=0,reconnectQueued=false,connectionInterrupted=false,redrawOwed=false,pulseOwed=false,
  deferredPulse=null,seenActivity=5,catalogues={_versions:{policies:'v1'}},catalogueDirty=0,catalogueClean=0,hydrating=null,
  inboxPulseKey='',inboxPending=null,burst=null,burstTimer=0,lastPoll=Date.now();
let view='schedule',routeParts=[],workspaceId='w1',workspaceListOffset=0,plannerMemo={id:'w1',offset:0};
let popoverOpen=true;
const LIST_SCOPES=['catalogue','people','rules','access'],LIST_ROLES=['coordinator'],missingCatalogueIds=new Set();
const permits=()=>true,ownChange=()=>false,savingNow=()=>false,editingNow=()=>false;
const opsBusy=false,connected=true,refreshSkipped=false,autoChecking=false,checkJob=null,autoCheckKey='',
  renderSerial=0,stream={},streamResume=0,streamSeen=Date.now(),checkSettled=new Map(),BADGE_SOURCES={},
  paths={schedule:{live:['workspace','catalogue','people']},home:{live:[]},people:{live:['people','catalogue']}};
const document={visibilityState:'visible',querySelector:sel=>popoverOpen&&sel.includes('.popover')?{}:null,querySelectorAll:()=>[]};
const refreshes=[],listLoads=[];
const refresh=async(_,scopes)=>{refreshes.push(scopes?[...scopes]:null);};
const loadLists=async full=>{const d=catalogueDirty;listLoads.push(full);catalogueClean=Math.max(catalogueClean,d);catalogues={_versions:{policies:'v2'}};return true;};
const nothing=()=>{},sessionKey=()=>1,resuming=()=>false,sessionChanged=()=>false,background=async()=>{throw new Error('no read expected');};
const noticeNewVersion=nothing,inboxPulse=nothing,heldAlready=()=>false,remoteEdit=nothing,applyRemoteEdit=nothing,forgetSchedule=nothing,
  forgetReads=nothing,loadNavBadges=nothing,boot=nothing,showConnection=(ok,e)=>{if(!ok&&e)throw e;},flushPulse=nothing,redraw=nothing,
  renderPage=nothing,listen=nothing,applyDriftInputs=nothing,notifyChangedWhileEditing=nothing;
function liveNeeds(c){return paths[view].live.includes(c.scope);}
""" + merge + defer + busy + hydrated_fn + current_fn + needs_fn + keep_fn + ensure_fn + on_pulse + r"""
async function drawCatalogues({keep,reuseFor,serial}){
""" + draw_gate + r"""
  }catch(e){throw e;}
}
// 1. Non-own catalogue pulse arrives while Filter popover is open: pulse is held, catalogues marked dirty.
await onPulse({activity:6,input_revision:2,availability_revision:1,roles:['coordinator'],changes:[{scope:'catalogue',id:null}]});
// 10 s replay while popover stays open still holds it.
await onPulse(deferredPulse);
const afterHeld={held:!!deferredPulse,refreshes:refreshes.length,loads:listLoads.length,dirty:catalogueDirty>catalogueClean};
// 2. In-place Schedule redraw (filter change while popover is open) reads nothing and preserves dirty flag.
await drawCatalogues({keep:true,reuseFor:10,serial:10});
const inPlaceWhileOpen={loads:listLoads.length,dirty:catalogueDirty>catalogueClean};
// 3. Switching to a different rota (even before popover closes) refreshes catalogues.
workspaceId='w2';
await drawCatalogues({keep:true,reuseFor:11,serial:11});
const differentRota={loads:listLoads.length,dirty:catalogueDirty>catalogueClean};
// 4. Dirty again while popover open on w2, then navigating (reuseFor=0) refreshes catalogues.
plannerMemo={id:'w2',offset:0};
await onPulse({activity:7,input_revision:3,availability_revision:1,roles:['coordinator'],changes:[{scope:'catalogue',id:null}]});
await drawCatalogues({keep:true,reuseFor:0,serial:12});
const navRefresh={loads:listLoads.length,dirty:catalogueDirty>catalogueClean};
// 5. Dirty again while popover open, then popover closes -> in-place redraw refreshes immediately.
await onPulse({activity:8,input_revision:4,availability_revision:1,roles:['coordinator'],changes:[{scope:'catalogue',id:null}]});
popoverOpen=false;
await drawCatalogues({keep:true,reuseFor:13,serial:13});
const afterClose={loads:listLoads.length,dirty:catalogueDirty>catalogueClean};
// 6. Unhydrated catalogues always load even during an in-place Schedule redraw while busy.
popoverOpen=true;catalogues={people:[]};
await drawCatalogues({keep:true,reuseFor:14,serial:14});
const unhydratedLoad={loads:listLoads.length,hydrated:hydrated()};
// 7. Replaying held pulse after popover closes triggers refresh.
popoverOpen=false;
await onPulse(deferredPulse);
const replayedAfterClose={held:!!deferredPulse,refreshes:refreshes.slice()};
console.log(JSON.stringify({afterHeld,inPlaceWhileOpen,differentRota,navRefresh,afterClose,unhydratedLoad,replayedAfterClose}));""")
    assert got == {
        'afterHeld': {'held': True, 'refreshes': 0, 'loads': 0, 'dirty': True},
        'inPlaceWhileOpen': {'loads': 0, 'dirty': True},
        'differentRota': {'loads': 1, 'dirty': False},
        'navRefresh': {'loads': 2, 'dirty': False},
        'afterClose': {'loads': 3, 'dirty': False},
        'unhydratedLoad': {'loads': 4, 'hydrated': True},
        'replayedAfterClose': {'held': False, 'refreshes': [['catalogue']]},
    }, got


def test_people_only_live_pulse_forgets_kept_replies_without_forgetting_own_or_held_pulses(client_modules):
    """Issue 803: a non-own people-only live change on Home (pulse.activity unchanged) forgets kept replies even though
    Home does not redraw for people; own-actor changes do not spuriously forget kept replies, and a held pulse under an
    open dialog forgets only when applied."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    merge = cut(source, r'\n(function mergePulse\(older, newer\) \{.*?\n\})\n')
    defer = cut(source, r'\n(const deferPulse = \(pulse\) => \{.*?\};)\n')
    busy = cut(source, r'\n(const readerBusy = \(\) => .*?;)\n')
    on_pulse = cut(source, r'\n(async function onPulse\(given\) \{.*?\n\})\n')
    api = (client_modules / 'api.js').read_text(encoding='utf-8')
    own = cut(api, r'\n(const ownKeys = new Set\(\);)\n') + cut(api, r'\n(export const ownChange = .*?;)\n').replace('export ', '')
    got = node(f"const {{withoutOwnCheck,hasListChange}}=await import({json.dumps((client_modules / 'edit_delta.js').as_uri())});" + r"""
let me={identity_id:'i',roles:['coordinator'],organisation:{input_revision:1,availability_revision:1}};
let polling=false,drops=0,reconnectQueued=false,connectionInterrupted=false,redrawOwed=false,pulseOwed=false,
  deferredPulse=null,seenActivity=5,catalogues={},catalogueDirty=0,catalogueClean=0,inboxPulseKey='',inboxPending=null,
  burst=null,burstTimer=0,lastPoll=Date.now(),plannerMemo=null;
const LIST_SCOPES=['catalogue','people','rules','access'],missingCatalogueIds=new Set();
const view='home',routeParts=[],opsBusy=false,connected=true,refreshSkipped=false,workspaceId='',
  autoChecking=false,checkJob=null,autoCheckKey='',renderSerial=0,stream={},streamResume=0,streamSeen=Date.now(),
  checkSettled=new Map(),BADGE_SOURCES={},paths={home:{live:['catalogue']},schedule:{live:['workspace','catalogue','people']}};
let dialogOpen=false;
const savingNow=()=>false,editingNow=()=>false;
const document={visibilityState:'visible',querySelector:sel=>dialogOpen&&sel.includes('dialog')?{}:null,querySelectorAll:()=>[]};
const refreshes=[],forgot=[];
const refresh=async(_,scopes)=>{refreshes.push(scopes?[...scopes]:null);};
const forgetReads=(scopes,changes)=>{forgot.push({scopes:scopes?[...scopes]:null,changes:changes?changes.map(c=>({scope:c.scope,id:c.id})):null});};
const nothing=()=>{},sessionKey=()=>1,resuming=()=>false,sessionChanged=()=>false,background=async()=>{throw new Error('no read expected');};
const noticeNewVersion=nothing,inboxPulse=nothing,remoteEdit=nothing,applyRemoteEdit=nothing,forgetSchedule=nothing,
  loadNavBadges=nothing,boot=nothing,showConnection=(ok,e)=>{if(!ok&&e)throw e;},flushPulse=nothing,redraw=nothing,
  renderPage=nothing,listen=nothing,applyDriftInputs=nothing,notifyChangedWhileEditing=nothing;
function liveNeeds(c){return paths[view].live.includes(c.scope);}
""" + own + merge + defer + busy + on_pulse + r"""
const pulse=changes=>({activity:5,input_revision:1,availability_revision:1,roles:['coordinator'],changes});
// 1. Own-actor people change (unchanged activity): neither redraws nor forgets kept replies.
ownKeys.add('k-own');
await onPulse(pulse([{scope:'people',id:'p1',command:'k-own'}]));
const afterOwn={forgot:forgot.splice(0),refreshes:refreshes.splice(0)};
// 2. Non-own people-only change on Home (unchanged activity): forgets kept replies without redrawing Home.
await onPulse(pulse([{scope:'people',id:'p2'}]));
const afterForeignPeople={forgot:forgot.splice(0),refreshes:refreshes.splice(0)};
// 3. Mixed own + non-own change with unchanged activity: forgets only the non-own change.
await onPulse(pulse([{scope:'people',id:'p1',command:'k-own'},{scope:'people',id:'p3'}]));
const afterMixed={forgot:forgot.splice(0),refreshes:refreshes.splice(0)};
// 4. Held pulse under open dialog: does not forget while held, forgets when replayed after dialog closes.
dialogOpen=true;
await onPulse(pulse([{scope:'catalogue',id:'people'},{scope:'people',id:null}]));
const whileHeld={held:!!deferredPulse,forgot:forgot.splice(0),refreshes:refreshes.splice(0)};
dialogOpen=false;
await onPulse(deferredPulse);
const afterReplay={held:!!deferredPulse,forgot:forgot.splice(0),refreshes:refreshes.splice(0)};
console.log(JSON.stringify({afterOwn,afterForeignPeople,afterMixed,whileHeld,afterReplay}));""")
    assert got == {
        'afterOwn': {'forgot': [], 'refreshes': []},
        'afterForeignPeople': {'forgot': [{'scopes': ['people'], 'changes': [{'scope': 'people', 'id': 'p2'}]}], 'refreshes': []},
        'afterMixed': {'forgot': [{'scopes': ['people'], 'changes': [{'scope': 'people', 'id': 'p3'}]}], 'refreshes': []},
        'whileHeld': {'held': True, 'forgot': [], 'refreshes': []},
        'afterReplay': {'held': False, 'forgot': [{'scopes': ['catalogue', 'people'], 'changes': [{'scope': 'catalogue', 'id': 'people'}, {'scope': 'people', 'id': None}]}], 'refreshes': [['catalogue']]},
    }, got


def test_save_refresh_does_not_rebuild_the_page_opened_during_its_reads(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    refresh = cut(source, r'\n(async function refreshOnce\(stale.*?\n\})\n')
    got = node(r"""
let me={}, drops=0, page='schedule/', release, refreshForeground=page, refreshScopes, refreshChanges=[],
  accessRead, inPlace=true, refreshSkipped, refreshFailed, redrawOwed=false, foregroundRender=false;
const savedKinds=new Set(['workspace.publish']), routeParts=[], draws=[];
const pageStep=()=>page, sessionKey=()=>1, view='insights';
const forgetReads=()=>{}, readAfresh=()=>{}, applyDisplay=()=>{}, showConnection=()=>{}, loadNavBadges=()=>{};
const ME_SCOPES=[], LIST_SCOPES=[], loadCatalogues=async()=>{}, readerBusy=()=>false;
const background=()=>new Promise(resolve=>{release=()=>resolve(me);});
const renderPage=async()=>draws.push([page,foregroundRender]);
const sessionChanged=()=>false, document={querySelector:()=>null};
const notify=message=>{throw new Error(message);};
""" + refresh + r"""
const pending=refreshOnce();
page='insights/workload';
release();
await pending;
refreshForeground=page;
const samePage=refreshOnce();
release();
await samePage;
console.log(JSON.stringify(draws));""")
    assert got == [['insights/workload', True]]


def test_schedule_does_not_choose_its_opening_rota_from_a_kept_list(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    read_list = cut(source, r'\n\s*(const readList = .*?\n\s*const page = .*?;)\n')
    got = node(r"""
const planner=true, memo=null, listAhead=null, workspaceListOffset=0;
const get=async()=>({workspaces:[{status:'draft'}]});
const background=async()=>({workspaces:[{status:'submitted'}]});
async function read(workspaceId='',draftNone=false,sourcePublication='',bareSchedule=false){
""" + read_list + r"""
  return page.workspaces[0].status;
}
console.log(JSON.stringify([await read(),await read('selected'),await read('',true),await read('',false,'version'),await read('',false,'',true)]));
""")
    assert got == ['submitted', 'draft', 'draft', 'draft', 'draft']


def test_the_auto_schedule_panel_starts_from_the_settings_captured_with_the_rota(client_modules):
    """The set-up panel's defaults are the ones the rota's job list returns (captured with the draft), over the
    engine's; only a reply without them falls back to the department's current values. A baseline capture or refresh,
    or a department settings save, drops the jobs read. Apply updates the run already held. Undo or Redo drops it and
    counts an epoch, so a jobs read begun before it (one that still says the run is applied) is never drawn after it."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    defaults = cut(source, r'\n\s*(const defaults = \{ \.\.\.capability\.default_options, .*?\};)\n')
    patch_jobs = cut(source, r"\n\s*(if \(kind === 'generation\.apply'\).*?)\n\s*const id = r\?")
    got = node(r"""
const me={department:{generation_defaults:{search_minutes:6,max_search_minutes:30}}};
const capability={default_options:{search_minutes:5,max_search_minutes:60,mode:'fill_gaps'}};
const panel=initialJobs=>{""" + defaults + r"""return defaults;};
const old={id:'run',workspace_id:'draft',status:'succeeded',revision:2};
const job={...old,status:'applied',revision:3};
const applyWrote=reply=>reply?.reconciliation?.status==='applied';
let generationApplyEpoch=0;
const seenActivity=4;
const patched=(kind,r={})=>{let lastJobs={id:'draft',activity:4,outcome:{status:'loaded',data:{jobs:[old]}}};""" + patch_jobs + r"""return lastJobs;};
console.log(JSON.stringify({
  captured:panel({generation_defaults:{search_minutes:4}}),
  none:panel({generation_defaults:{}}),
  older:panel({jobs:[]}),
  drops:['workspace.baseline.capture','workspace.baseline.refresh.apply','department.settings','generation.apply','shift.update'].map(kind=>patched(kind)===null),
  applied:patched('generation.apply',{reconciliation:{status:'applied'},job}).outcome.data.jobs[0].status,
  undone:['workspace.undo','workspace.redo'].map(kind=>{const before=generationApplyEpoch;return [patched(kind)===null,generationApplyEpoch-before];})}));""")
    assert got['captured'] == {'search_minutes': 4, 'max_search_minutes': 60, 'mode': 'fill_gaps'}
    assert got['none'] == {'search_minutes': 5, 'max_search_minutes': 60, 'mode': 'fill_gaps'}
    assert got['older'] == {'search_minutes': 6, 'max_search_minutes': 30, 'mode': 'fill_gaps'}
    assert got['drops'] == [True, True, True, True, False]
    assert got['applied'] == 'applied'
    assert got['undone'] == [[True, 1], [True, 1]]


def test_a_failed_refresh_toasts_only_when_the_page_shows_nothing_of_its_own(client_modules):
    """A refresh failing over rows keeps their stale banner, over a page that did not load its own Retry: no toast,
    so a pulse after pulse does not repeat one. Only a page with neither says the refresh failed."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    refresh = cut(source, r'\n(async function refreshOnce\(stale.*?\n\})\n')
    got = node(r"""
let me={}, drops=0, refreshForeground=null, refreshScopes, refreshChanges=[], accessRead, inPlace=true, refreshSkipped,
  refreshFailed=false, redrawOwed=false, foregroundRender=false, pageFailed=false, banner=null;
const savedKinds=new Set(), routeParts=[], toasts=[];
const pageStep=()=>'people/', sessionKey=()=>1, view='people';
const forgetReads=()=>{}, readAfresh=()=>{}, applyDisplay=()=>{}, showConnection=()=>{}, loadNavBadges=()=>{};
const ME_SCOPES=[], LIST_SCOPES=[], loadCatalogues=async()=>{}, readerBusy=()=>false, renderPage=async()=>{};
const background=async()=>{throw new Error('Connection lost.');};
const sessionChanged=()=>false, document={querySelector:()=>banner};
const notify=message=>toasts.push(message);
""" + refresh + r"""
const runs=[];
for(const [failed,shown] of [[false,null],[false,{}],[true,null],[true,null]]){
  pageFailed=failed;banner=shown;toasts.length=0;await refreshOnce();runs.push([toasts.length,refreshFailed]);}
console.log(JSON.stringify(runs));""")
    assert got == [[1, True], [0, True], [0, True], [0, True]]


def test_a_start_whose_lists_fail_says_the_page_did_not_load(client_modules):
    """Signed in with the frame drawn, People, Requests or Rules whose lists fail at start-up say only that the page did
    not load, in the page with Retry; before the frame (the account unread) and on the Schedule, the start-up screen."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    start = cut(source, r'\n(function startFailed\(.*?\n\})\n')
    got = node(r"""
let view='people', pageFailed=false, shown=null;
const calls=[], boot=async()=>calls.push('boot');
const bootFailure=(e,retry,signedIn)=>calls.push(['start-up screen',signedIn]);
const el=(tag,attrs,...children)=>children[0];
const readFailed=(name,e,retry)=>({name,message:e.message,retry:typeof retry});
const failedPageName=()=>view==='people'?'People':'the schedule';
const document={querySelector:()=>({replaceChildren:node=>{shown=node;}})};
""" + start + r"""
const e=new Error('Connection lost.'),runs=[];
for(const [page,framed] of [['people',false],['people',true],['schedule',true]]){
  view=page;pageFailed=false;shown=null;calls.length=0;startFailed(e,framed);runs.push([calls.slice(),shown,pageFailed]);}
console.log(JSON.stringify(runs));""")
    assert got == [
        [[['start-up screen', True]], None, False],
        [[], {'name': 'People', 'message': 'Connection lost.', 'retry': 'function'}, True],
        [[['start-up screen', True]], None, False],
    ]


def test_requests_badge_requires_a_person_link_for_staff_only(client_modules):
    """Unlinked staff accounts have no personal requests or swaps, so loadNavBadges must not query
    /api/requests/all for them; linked staff and unlinked coordinators/approvers still fetch the badge."""
    from apps.api.auth import effective_roles

    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    permits_fn = cut(source, r'\n(const permits = .*?;)\n')
    badge_sources = cut(source, r'\n(const ROTA_KINDS = .*?;\s*const BADGE_SOURCES = \{.*?\};)\n')
    load_badges = cut(source, r'\n(async function loadNavBadges\(force.*?\n\})\n')
    cases = [
        ('unlinked_staff', ['staff'], None, False),
        ('linked_staff', ['staff'], 'person-1', True),
        ('unlinked_coordinator', ['coordinator'], None, True),
        ('unlinked_approver', ['approver'], None, True),
        ('unlinked_staff_coordinator', ['staff', 'coordinator'], None, True),
        ('unlinked_staff_approver', ['staff', 'approver'], None, True),
        ('unlinked_staff_credentialer', ['staff', 'credentialer'], None, False),
        ('unlinked_admin', sorted(effective_roles({'admin'})), None, True),
        ('linked_programme_lead', ['programme_lead'], 'person-1', False),
        ('linked_auditor', ['auditor'], 'person-1', False),
        ('linked_credentialer', ['credentialer'], 'person-1', False),
    ]
    got = node(
        f"const {{CAPABILITY,hasAccess}}=await import({json.dumps((client_modules / 'dom.js').as_uri())});\n"
        f"const cases={json.dumps([[name, roles, pid] for name, roles, pid, _ in cases])};\n"
        + r"""
let me=null,navBadges={},badgesLoaded=0,badgesRun=0,badgesLoading=false,badgesOwed=null,rotaTotal=0,applied=0,unreadShown=0;
const view='people',seenUnread=null,urls=[];
const scheduleBadge=()=>undefined,setScheduleReviews=()=>{},reviewAttention=()=>null,
  unreadCount=n=>({text:String(n),label:`${n} unread`}),
  setupCounts=async()=>null,ctx=()=>({}),requiredSteps=()=>[],stepDone=()=>true,
  applyNavBadges=()=>{applied+=1;};
const background=async path=>{
  urls.push(path);
  if(path.startsWith('/api/requests/all'))return {counts:{to_decide:2}};
  if(path.startsWith('/api/notifications'))return {unread_total:1};
  if(path.startsWith('/api/workspaces'))return {total:0,workspaces:[]};
  return {};
};
""" + permits_fn + "\n" + badge_sources + "\n" + load_badges + r"""
const results={};
for(const [name,roles,person_id] of cases){
  me={roles,person_id};navBadges={};badgesLoaded=0;badgesLoading=false;badgesOwed=null;applied=0;urls.length=0;
  await loadNavBadges(true);
  const full=urls.slice(),fullBadge=navBadges.requests??null;
  urls.length=0;
  await loadNavBadges(true,[],new Set(['requests']));
  results[name]={full,scoped:urls.slice(),badge:fullBadge,applied};
}
console.log(JSON.stringify(results));""")
    for name, _, _, wants_requests in cases:
        entry = got[name]
        assert '/api/notifications?limit=1' in entry['full'], (name, entry)
        assert entry['applied'] == 2, (name, entry)
        fetched_full = '/api/requests/all?status=waiting&limit=1' in entry['full']
        fetched_scoped = '/api/requests/all?status=waiting&limit=1' in entry['scoped']
        assert fetched_full is wants_requests, (name, entry)
        assert fetched_scoped is wants_requests, (name, entry)
        if wants_requests:
            assert entry['badge'] == {'text': '2', 'label': '2 waiting for you'}, (name, entry)
        else:
            assert entry['badge'] is None, (name, entry)


def test_audit_words_account_and_invitation_sentences_are_grammatical(client_modules):
    """Invitation and account audit actions produce natural sentences without appending 'an account' awkwardly."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    audit_noun = cut(source, r'\n(const AUDIT_NOUN = \{.*?\};)\n')
    audit_verb = cut(source, r'\n(const AUDIT_VERB = \{.*?\};)\n')
    audit_words = cut(source, r'\n(function auditWords\(action, n = 1, e\) \{.*?\n\})\n')
    got = node(
        f"const {{AUDIT_ACTION_CATALOGUE}}=await import({json.dumps((client_modules / 'generated.js').as_uri())});\n"
        + r"""
const singularOf=()=>'record',kindLabel=()=>'',find=()=>undefined,plural=(n,one,many)=>`${n} ${n===1?one:many}`;
""" + audit_noun + "\n" + audit_verb + "\n" + audit_words + r"""
const line=(actor,action,n,e)=>{const w=auditWords(action,n,e);return `${actor} ${w.verb}${w.what?` ${w.what}`:''}`;};
console.log(JSON.stringify({
  accepted_self: line('Staff 01', 'account.invite_accepted', 1, {actor_display_name:'Staff 01', target_label:'Staff 01'}),
  accepted_other: line('Staff 01', 'account.invite_accepted', 1, {actor_display_name:'Staff 01', target_label:'Staff 01 · Staff'}),
  accepted_no_row: line('Staff 01', 'account.invite_accepted', 1),
  accepted_many: line('Staff 01', 'account.invite_accepted', 2),
  invite_named: line('Admin', 'account.invite', 1, {actor_display_name:'Admin', target_label:'Invited Person (test) · Staff'}),
  invite_unnamed: line('Admin', 'account.invite', 1),
  invite_many: line('Admin', 'account.invite', 3),
  resend_named: line('Admin', 'account.resend', 1, {actor_display_name:'Admin', target_label:'Invited Person (test)'}),
  resend_unnamed: line('Admin', 'account.resend', 1),
  revoke_named: line('Admin', 'account.revoke_invite', 1, {actor_display_name:'Admin', target_label:'Invited Person (test)'}),
}));""")
    assert got == {
        'accepted_self': 'Staff 01 accepted their invitation',
        'accepted_other': 'Staff 01 accepted their invitation for “Staff 01 · Staff”',
        'accepted_no_row': 'Staff 01 accepted their invitation',
        'accepted_many': 'Staff 01 accepted their invitation 2 times',
        'invite_named': 'Admin invited “Invited Person (test) · Staff”',
        'invite_unnamed': 'Admin invited a person',
        'invite_many': 'Admin invited 3 people',
        'resend_named': 'Admin resent an invitation for “Invited Person (test)”',
        'resend_unnamed': 'Admin resent an invitation for an account',
        'revoke_named': 'Admin revoked an invitation for “Invited Person (test)”',
    }, got


def test_reveal_selected_tab_scrolls_horizontally_to_keep_selected_tab_in_view(client_modules):
    """revealSelectedTab adjusts strip.scrollLeft to bring a clipped right or left tab fully inside the strip."""
    got = node(
        f"globalThis.document={{cookie:''}};globalThis.matchMedia=()=>({{matches:false,addEventListener(){{}}}});"
        f"globalThis.getComputedStyle=()=>({{paddingLeft:'3px',paddingRight:'3px'}});"
        f"const {{revealSelectedTab}}=await import({json.dumps((client_modules / 'dom.js').as_uri())});"
        r"""
function fakeStrip(tabRect, scrollLeft){
  const tab={getBoundingClientRect:()=>tabRect};
  const strip={
    isConnected:true,scrollWidth:420,clientLeft:1,clientWidth:354,scrollLeft,
    querySelector:()=>tab,
    getBoundingClientRect:()=>({left:17,right:373,top:0,bottom:36,width:356,height:36}),
  };
  revealSelectedTab(strip);
  return strip.scrollLeft;
}
console.log(JSON.stringify({
  rightClipped: fakeStrip({left:345,right:433}, 0),
  leftClipped: fakeStrip({left:5,right:80}, 60),
  alreadyVisible: fakeStrip({left:50,right:130}, 20),
}));""")
    assert got == {'rightClipped': 64, 'leftClipped': 44, 'alreadyVisible': 20}, got


def test_rule_effects_draft_selection_prefers_open_schedule_draft_ahead_of_sooner_upcoming_draft(client_modules):
    """Rule effects choose covering-today first, else the open Schedule draft, else nearest upcoming, else newest."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    current_drafts = cut(source, r'\n(let draftChoice = null;\nconst currentDrafts = .*?Promise\.resolve\(null\)\);)\n')
    got = node(r"""
const CAPABILITY={COORDINATOR:'coordinator',APPROVER:'approver'};
const departmentToday=()=> '2026-10-03';
let workspaceId='',allowed=true,workspaces=[],reads=[];
const permits=()=>allowed;
const get=async path=>{reads.push(path);return {workspaces};};
""" + current_drafts + r"""
async function pick(list,openId='',canRead=true){
  draftChoice=null;workspaces=list;workspaceId=openId;allowed=canRead;reads=[];
  const res=await currentDrafts();
  return {chosen:res?.chosen??null,order:res?.drafts.map(w=>w.id)??[],reads};
}
const nov={id:'nov',status:'draft',starts_on:'2026-11-01',ends_on:'2026-12-01',base_publication_id:null};
const dec={id:'dec',status:'draft',starts_on:'2026-12-01',ends_on:'2027-01-01',base_publication_id:null};
const cov={id:'cov',status:'draft',starts_on:'2026-09-27',ends_on:'2026-10-04',base_publication_id:null};
const cov2={id:'cov2',status:'draft',starts_on:'2026-10-01',ends_on:'2026-10-10',base_publication_id:null};
const ended={id:'oct',status:'draft',starts_on:'2026-09-01',ends_on:'2026-10-01',base_publication_id:null};
const amend={id:'amd',status:'draft',starts_on:'2026-09-27',ends_on:'2026-10-04',base_publication_id:'pub-1'};
const pub={id:'pub',status:'published',starts_on:'2026-09-27',ends_on:'2026-10-04',base_publication_id:null};
console.log(JSON.stringify({
  upcoming_open_later:await pick([nov,dec],'dec'),
  upcoming_none_open:await pick([nov,dec],''),
  covering_beats_upcoming_open:await pick([cov,dec],'dec'),
  covering_prefers_open_covering:await pick([cov,cov2],'cov2'),
  ended_open_beats_upcoming:await pick([ended,nov],'oct'),
  amendment_skipped_when_not_open:await pick([amend,nov],''),
  amendment_chosen_when_open:await pick([amend,nov],'amd'),
  ignores_non_draft:await pick([pub],'pub'),
  no_permission:await pick([nov,dec],'dec',false),
}));""")
    assert got['upcoming_open_later'] == {'chosen': 'dec', 'order': ['dec', 'nov'], 'reads': ['/api/workspaces?limit=50&offset=0']}
    assert got['upcoming_none_open']['chosen'] == 'nov'
    assert got['covering_beats_upcoming_open']['chosen'] == 'cov'
    assert got['covering_prefers_open_covering']['chosen'] == 'cov2'
    assert got['ended_open_beats_upcoming']['chosen'] == 'oct'
    assert got['amendment_skipped_when_not_open']['chosen'] == 'nov'
    assert got['amendment_chosen_when_open']['chosen'] == 'amd'
    assert got['ignores_non_draft'] == {'chosen': None, 'order': [], 'reads': ['/api/workspaces?limit=50&offset=0']}
    assert got['no_permission'] == {'chosen': None, 'order': [], 'reads': []}


def test_guard_draft_edits_retry_handoff_waits_for_proposal_confirmation(client_modules):
    """When Pending proposal status unavailable retries and finds a waiting proposal, closing the first dialog must
    not trigger its onClose cancellation before askProposalEdit resolves."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    guard = cut(source, r'\n(guardDraftEdits\(async \(kind, payload, target\) => \{.*?\n\}\);)\n')
    got = node(r"""
let registeredGuard;
const guardDraftEdits = fn => { registeredGuard = fn; };
const CAPABILITY = { COORDINATOR: 'coordinator' };
const permits = () => true;
const view = 'schedule', workspaceId = 'draft-1', seenActivity = 1;
const data = { workspace: { id: 'draft-1', status: 'draft', archived_at: null } };
const scheduleCache = { drafts: new Map([['draft-1', data]]) };
let lastJobs = null;
const letStale = new Set();
const waiting = { id: 'gen-1', kind: 'generation', status: 'succeeded' };
let showProposal = true;
const proposalShown = () => showProposal;
const waitingJob = () => waiting;
const el = (tag, _attrs, ...children) => ({ tag, children, replaceChildren() {} });
const button = (label, onClick) => ({ label, onClick });
const unavailableNote = () => ({ note: true });
let retryCalls = 0, askCalls = 0, nextAskAnswer = true;
const readJobs = async () => {
  retryCalls++;
  if (retryCalls === 1) return { status: 'unavailable', error: new Error('network down') };
  return { status: 'loaded', data: { jobs: [waiting] } };
};
const askProposalEdit = async (_d, job) => { askCalls++; return nextAskAnswer && job.id === 'gen-1'; };
let activeActions = [];
let activeClose = () => {};
const showDialog = (_title, _sub, build) => {
  const closeHooks = [];
  const close = () => { for (const fn of closeHooks) fn(); };
  const body = { append(...nodes) { activeActions = nodes.flatMap(n => n.children || [n]).filter(x => x && typeof x.onClick === 'function'); } };
  activeClose = close;
  build(body, close, null, fn => closeHooks.push(fn));
};
""" + guard + r"""
// Case 1: Retry finds waiting proposal -> hands off to askProposalEdit -> Edit anyway returns true
const p1 = registeredGuard('shift.update', { workspace_id: 'draft-1' }, '');
await new Promise(r => setImmediate(r));
const retryBtn = activeActions.find(b => b.label === 'Retry check');
await retryBtn.onClick();
const allowAfterRetry = await p1;

// Case 2: Dismissing the unavailable dialog without handoff returns false
retryCalls = 0; askCalls = 0;
const p2 = registeredGuard('shift.update', { workspace_id: 'draft-1' }, '');
await new Promise(r => setImmediate(r));
activeClose();
const dismissResult = await p2;

// Case 3: Retry when proposalShown is false allows edit without opening askProposalEdit
retryCalls = 0; askCalls = 0; showProposal = false;
const p3 = registeredGuard('shift.update', { workspace_id: 'draft-1' }, '');
await new Promise(r => setImmediate(r));
await activeActions.find(b => b.label === 'Retry check').onClick();
const hiddenProposalResult = await p3;

console.log(JSON.stringify({ allowAfterRetry, dismissResult, hiddenProposalResult, askCallsWhenHidden: askCalls }));""")
    assert got == {
        'allowAfterRetry': True,
        'dismissResult': False,
        'hiddenProposalResult': True,
        'askCallsWhenHidden': 0,
    }, got


def test_worker_completion_pulse_does_not_advance_seen_activity_before_check_settles(client_modules):
    """Issue 3092: when onPulse skips a worker completion pulse because autoChecking is still waiting on that job, it
    must not prematurely advance seenActivity before settle() succeeds; otherwise a dropped status read or redraw leaves
    reconnect/periodic pulses seeing moved=false and never refreshing the stuck footer."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    merge = cut(source, r'\n(function mergePulse\(older, newer\) \{.*?\n\})\n')
    defer = cut(source, r'\n(const deferPulse = \(pulse\) => \{.*?\};)\n')
    busy = cut(source, r'\n(const readerBusy = \(\) => .*?;)\n')
    on_pulse = cut(source, r'\n(async function onPulse\(given\) \{.*?\n\})\n')
    got = node(f"const {{withoutOwnCheck,hasListChange}}=await import({json.dumps((client_modules / 'edit_delta.js').as_uri())});" + r"""
let me={identity_id:'i',roles:['coordinator'],organisation:{input_revision:1,availability_revision:1}};
let polling=false,drops=0,reconnectQueued=false,connectionInterrupted=false,redrawOwed=false,pulseOwed=false,
  deferredPulse=null,seenActivity=5,catalogues={},catalogueDirty=0,catalogueClean=0,inboxPulseKey='',inboxPending=null,burst=null,burstTimer=0,lastPoll=Date.now(),plannerMemo=null;
const LIST_SCOPES=['catalogue','people','rules','access'],missingCatalogueIds=new Set();
const view='schedule',routeParts=[],opsBusy=false,connected=true,refreshSkipped=false,workspaceId='w1',
  autoCheckKey='w1:4:pending',renderSerial=0,stream={},streamResume=0,streamSeen=Date.now(),
  checkSettled=new Map(),BADGE_SOURCES={},paths={schedule:{live:['workspace']},home:{live:[]}};
let autoChecking=true,checkJob={id:'job-1',key:'w1:4:pending',status:'running',since:0,w:{id:'w1'}};
const savingNow=()=>false,editingNow=()=>false,checkViewDraft=()=>'w1',ownChange=()=>false;
const document={visibilityState:'visible',querySelector:()=>null,querySelectorAll:()=>[]};
const refreshes=[],refresh=async()=>{refreshes.push(seenActivity);};
const nothing=()=>{},sessionKey=()=>1,sessionChanged=()=>false,background=async()=>{throw new Error('no read expected');};
const noticeNewVersion=nothing,inboxPulse=nothing,remoteEdit=nothing,applyRemoteEdit=nothing,forgetSchedule=nothing,
  forgetReads=nothing,loadNavBadges=nothing,boot=nothing,showConnection=nothing,flushPulse=nothing,redraw=nothing,
  renderPage=nothing,applyDriftInputs=nothing,notifyChangedWhileEditing=nothing;
function liveNeeds(c){return paths[view].live.includes(c.scope);}
""" + merge + defer + busy + on_pulse + r"""
// 1. Worker completion pulse arrives while autoChecking is still awaiting job-1 (not settled yet).
await onPulse({activity:6,input_revision:1,availability_revision:1,roles:['coordinator'],
  changes:[{scope:'workspace',id:'w1',job_id:'job-1'}]});
const afterInFlight={seenActivity,refreshes:refreshes.length,recorded:checkJob.activity??null};
// 2. Suppose job-1's status read dropped and did not settle; reconnect pulse arrives with activity 6, changes null.
autoChecking=false;checkJob=null;
await onPulse({activity:6,input_revision:1,availability_revision:1,roles:['coordinator'],changes:null});
const afterReconnect={seenActivity,refreshes:refreshes.length};
// 3. Once a job IS in checkSettled, its completion pulse skips and advances seenActivity so no second refresh runs.
checkSettled.set('job-2',Date.now());
await onPulse({activity:7,input_revision:1,availability_revision:1,roles:['coordinator'],
  changes:[{scope:'workspace',id:'w1',job_id:'job-2'}]});
const afterSettled={seenActivity,refreshes:refreshes.length};
console.log(JSON.stringify({afterInFlight,afterReconnect,afterSettled}));""")
    assert got['afterInFlight'] == {'seenActivity': 5, 'refreshes': 0, 'recorded': 6}, got
    assert got['afterReconnect'] == {'seenActivity': 6, 'refreshes': 1}, got
    assert got['afterSettled'] == {'seenActivity': 7, 'refreshes': 1}, got


def test_fresh_background_starts_a_new_read_while_an_earlier_read_is_in_flight(client_modules):
    """Issue 2427: freshBackground(path) must not join an earlier in-flight read for the same path, while
    ordinary background(path) continues to share identical in-flight reads."""
    got = node(
        f"const api=await import({json.dumps((client_modules / 'api.js').as_uri())});"
        "globalThis.document={cookie:''};globalThis.window=globalThis;"
        "Object.defineProperty(globalThis,'navigator',{value:{},configurable:true});"
        r"""
const replies = [];
globalThis.fetch = path => new Promise(resolve => {
  replies.push({path, resolve});
});
const a = api.background('/api/notifications');
const shared = api.background('/api/notifications');
const afterShared = replies.length;
const fresh = api.freshBackground('/api/notifications');
const afterFresh = replies.length;
replies[0].resolve(new Response(JSON.stringify({notifications: [{id: 'n1'}], unread_total: 1}), {status: 200}));
replies[1].resolve(new Response(JSON.stringify({notifications: [{id: 'n2'}, {id: 'n1'}], unread_total: 2}), {status: 200}));
const [r1, rShared, r2] = await Promise.all([a, shared, fresh]);
console.log(JSON.stringify({
  sameShared: a === shared,
  differentFresh: a !== fresh,
  afterShared,
  afterFresh,
  r1: r1.notifications.map(n => n.id),
  rShared: rShared.notifications.map(n => n.id),
  r2: r2.notifications.map(n => n.id),
}));""")
    assert got == {
        'sameShared': True,
        'differentFresh': True,
        'afterShared': 1,
        'afterFresh': 2,
        'r1': ['n1'],
        'rShared': ['n1'],
        'r2': ['n2', 'n1'],
    }, got


def test_inbox_pulse_starts_fresh_reads_and_boot_records_the_unread_baseline(client_modules):
    """Issue 2427: boot records the initial unread count from /api/pulse, and inboxPulse uses freshBackground
    so back-to-back rises never lose a toast or duplicate one."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    boot_src = cut(source, r'\n(async function boot\(card\) \{.*?\n\})\n')
    assert 'setUnreadBaseline(p.unread)' in boot_src and 'showUnread(p.unread)' in boot_src
    assert "'notification.ack', 'notification.acknowledge', 'notification.ack_all', 'notification.unack'" in source
    assert "'notification.read'" not in source
    inbox_pulse = cut(source, r'\n(async function inboxPulse\(unread, pushEnabled\) \{.*?\n\})\n')
    got = node(
        "globalThis.document={cookie:'',hidden:false};"
        "globalThis.matchMedia=()=>({matches:false,addEventListener(){}});"
        f"const n=await import({json.dumps((client_modules / 'notifications.js').as_uri())});"
        r"""
const {freshInboxAlerts, setInboxBaseline, beginInboxRise, takeInboxArrivals, failInboxRise} = n;
let inboxAlerts = freshInboxAlerts(), seenUnread = null, tabPushEnabled = false;
const sessionKey = () => 0;
const view = 'home', shownCounts = [], toasts = [], calls = [];
const showUnread = count => shownCounts.push(count);
const tabAlertsOn = () => false, runShown = () => false, navigate = () => {};
const notify = title => toasts.push(title);
const freshBackground = path => new Promise(resolve => calls.push({path, resolve}));
""" + inbox_pulse + r"""
// Start-up baseline recorded at 0, then two rises arrive before the first /api/notifications read resolves.
setInboxBaseline(inboxAlerts, 0);
seenUnread = inboxAlerts.seen;
const p1 = inboxPulse(1, true);
const p2 = inboxPulse(2, true);
const sentWhilePending = calls.map(({path}) => path);
calls[0].resolve({notifications: [{id: '1', title: 'First'}], unread_total: 1});
calls[1].resolve({notifications: [{id: '2', title: 'Second'}, {id: '1', title: 'First'}], unread_total: 2});
await Promise.all([p1, p2]);
console.log(JSON.stringify({sentWhilePending, toasts, shownCounts, seenUnread}));""")
    assert got == {
        'sentWhilePending': ['/api/notifications', '/api/notifications'],
        'toasts': ['First', 'Second'],
        'shownCounts': [1, 2],
        'seenUnread': 2,
    }, got


def test_the_start_up_pulse_read_is_the_live_check_while_the_stream_is_up(client_modules):
    """Issue 3230: the pulse the app reads as it starts is the minute's fallback check. With the stream live, the 10 s
    timer's first tick reads nothing (it used to read the pulse again and, racing a change the stream had not named yet,
    reload the account and every list); a minute after the start-up read it checks once, and once the stream has gone
    quiet it checks every 10 s again. boot's pulse handler and the tick are the compiled app's own."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    started = cut(source, r"background\('/api/pulse'\)\.then\((p => \{ if \(stale\(\)\).*?\} \}), \(\) => \{ \}\)\]\);")
    tick = cut(source, r'\n(window\.setInterval\(\(\) => \{\n\s*if \(!me \|\| document\.visibilityState.*?\}, 10_000\);)\n')
    got = node(r"""
let now=1_000_000;const Date={now:()=>now};
let me={identity_id:'i'},seenActivity=null,deferredPulse=null,stream={},streamResume=0,streamSeen=0,lastPoll=0;
const view='schedule',routeParts=[],opsBusy=false,document={visibilityState:'visible'};
const nothing=()=>{},stale=()=>false,resuming=()=>false,noticeNewVersion=nothing,setUnreadBaseline=nothing,showUnread=nothing,listen=nothing;
const reads=[],onPulse=()=>{reads.push(now);};
let liveTick;const window={setInterval:fn=>{liveTick=fn;}};
""" + tick + r"""
const handled=""" + started + r""";
handled({activity:7,build:'b',unread:0});  // the start-up read
const at=(s)=>{now=1_000_000+s*1000;};
at(1);streamSeen=now;                      // the stream's first pulse: live
at(10);liveTick();const first=reads.length;
at(30);streamSeen=now;liveTick();          // a ping keeps it live
at(50);streamSeen=now;liveTick();const beforeMinute=reads.length;
at(60);liveTick();const atMinute=reads.length;
at(110);liveTick();const quiet=reads.length; // nothing heard for 60 s: no longer live
at(120);liveTick();
console.log(JSON.stringify({seenActivity,first,beforeMinute,atMinute,quiet,after:reads.length}));""")
    assert got['seenActivity'] == 7, got
    assert (got['first'], got['beforeMinute']) == (0, 0), got  # no fallback read while the stream is live
    assert got['atMinute'] == 1, got                           # the minute's check, counted from the start-up read
    assert (got['quiet'], got['after']) == (2, 3), got          # stream quiet: every 10 s


def test_a_pending_check_on_the_fix_list_or_all_checks_is_joined_until_it_lands(client_modules):
    """Issue 3334: the Fix list and All checks hand the rota they show to one rule. A coordinator's own draft whose
    complete check is still pending on the server joins that check as the footer's does (autoCheck: it waits on the job,
    which the stream's job notice wakes, then draws the page again from the checked rota); a current check settles any
    held; a published, archived or read-only rota joins nothing. The rule is the compiled app's own."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    follow = cut(source, r'\n(function followCheck\(id, data\) \{.*?\n\})\n')
    got = node(r"""
const CAPABILITY={COORDINATOR:'coordinator'};let roles=['coordinator'],workspaceId='',calls=[];
const me={identity_id:'i'},permits=k=>roles.includes(k),editableDraft=w=>w.owner!=='other';
const serverChecking=v=>v?.scope==='command_changes';
const autoCheck=data=>calls.push(['join',data.workspace.id,workspaceId]);
const clearSettledCheck=(id,revision)=>calls.push(['settle',id,revision]);
""" + follow + r"""
const pending={scope:'command_changes'},rota=(o)=>({workspace:{id:'r1',status:'draft',revision:4,validation:pending,...o}});
followCheck('r1',rota({}));
followCheck('r1',rota({validation:{fingerprint:'f'},validation_current:true}));
followCheck('r1',rota({status:'published'}));
followCheck('r1',rota({archived_at:'2026-10-01'}));
followCheck('r1',rota({owner:'other'}));
roles=['auditor'];followCheck('r1',rota({}));
console.log(JSON.stringify(calls));""")
    assert got == [['join', 'r1', 'r1'], ['settle', 'r1', 4]], got


def test_only_the_newest_draw_or_the_page_shown_sets_the_unsaved_changes_guard(client_modules):
    """setLeaveCheck: a page draw sets the leave guard only while it is the draw shown; the newest draw not yet shown
    holds its guard until drawPage shows it (drawnGuard). After a newer quiet redraw gave way (drawPage), the page still
    shown sets and clears its own guard (a rule's "← Rules" clears it); a draw overtaken before it was shown, or replaced
    on screen, never takes the guard from the page shown."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    helper = cut(source, r'\n(function setLeaveCheck\(mySerial, check\) \{.*?\})\n')
    got = node(r"""
let leaveCheck=null,pendingLeave=null,renderSerial=0,renderedSerial=0;const seen=[],now=()=>seen.push(leaveCheck);
""" + helper + r"""
renderSerial=renderedSerial=1;setLeaveCheck(1,'one');now();          // draw 1 shown, its guard set
renderSerial=2;leaveCheck=null;                                     // draw 2 starts (a live redraw)
setLeaveCheck(1,null);now();                                        // the page shown clears its guard meanwhile
setLeaveCheck(2,'two');now();                                       // the newest draw holds its own until shown
leaveCheck='one';setLeaveCheck(1,'one again');now();                // draw 2 gave way: page 1 is still the one shown
renderSerial=3;renderSerial=4;setLeaveCheck(3,'three');now();       // draw 3 overtaken by draw 4 before it was shown
renderedSerial=4;setLeaveCheck(4,'four');now();                     // draw 4 shown
setLeaveCheck(1,'stale');setLeaveCheck(3,'stale');now();            // page 1 replaced on screen; draw 3 never shown
console.log(JSON.stringify(seen));""")
    assert got == ['one', None, None, 'one again', 'one again', 'four', 'four']


def test_a_redraw_that_gives_way_leaves_the_page_shown_its_latest_guard(client_modules):
    """setLeaveCheck and drawnGuard: while a quiet redraw reads, the page shown keeps and changes its own guard; the
    redraw's guard waits until that draw is shown. A redraw that gives way drops its guard, and the page shown keeps
    the guard it set last, not the one it had when the redraw began."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    setter = cut(source, r'\n(function setLeaveCheck\(mySerial, check\) \{.*?\})\n')
    drawn = cut(source, r'\n(function drawnGuard\(serial, shown\) \{.*?\})\n')
    got = node(r"""
let leaveCheck=null,pendingLeave=null,renderSerial=0,renderedSerial=0;const seen=[],now=()=>seen.push(leaveCheck);
""" + setter + "\n" + drawn + r"""
renderSerial=1;setLeaveCheck(1,'one');now();                         // draw 1 builds: nothing shown takes its guard yet
renderedSerial=1;drawnGuard(1,true);now();                           // draw 1 shown: its guard takes over
renderSerial=2;setLeaveCheck(2,'two');now();                         // a quiet redraw builds: page 1 keeps its guard
setLeaveCheck(1,'one edited');now();                                 // page 1 changes its guard meanwhile
drawnGuard(2,false);now();                                           // draw 2 gives way: page 1's latest guard stays
renderSerial=3;setLeaveCheck(3,'three');renderedSerial=3;drawnGuard(3,true);now();  // draw 3 shown: its guard
renderSerial=5;setLeaveCheck(4,'four');now();                        // draw 4, overtaken by draw 5, sets nothing
console.log(JSON.stringify(seen));""")
    assert got == [None, 'one', 'one', 'one edited', 'one edited', 'three', 'three'], got


def test_a_badge_load_keeps_an_unread_count_a_pulse_showed_while_it_ran(client_modules):
    """Issue 3372: the start-up badge load takes the unread count it knows (1), then waits on its other reads. A
    notification arrives and the live pulse shows 2 on the bell meanwhile. The load's end keeps the newer 2, never puts
    the 1 it read before back. loadNavBadges and showUnread are the compiled app's own."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    permits_fn = cut(source, r'\n(const permits = .*?;)\n')
    badge_sources = cut(source, r'\n(const ROTA_KINDS = .*?;\s*const BADGE_SOURCES = \{.*?\};)\n')
    load_badges = cut(source, r'\n(async function loadNavBadges\(force.*?\n\})\n')
    show_unread = cut(source, r'\n(function showUnread\(unread\) \{.*?\n\})\n')
    got = node(
        f"const {{CAPABILITY,hasAccess}}=await import({json.dumps((client_modules / 'dom.js').as_uri())});\n"
        + r"""
let me={roles:['coordinator'],person_id:null},navBadges={},badgesLoaded=0,badgesRun=0,badgesLoading=false,badgesOwed=null,
  rotaTotal=0,unreadShown=0,seenUnread=1,tabPushEnabled=false,listed;
const view='people',shown=[];
const scheduleBadge=()=>undefined,setScheduleReviews=()=>{},reviewAttention=()=>null,setBadge=()=>{},
  unreadCount=n=>({text:String(n),label:`${n} unread`}),
  setupCounts=async()=>null,ctx=()=>({}),requiredSteps=()=>[],stepDone=()=>true,
  applyNavBadges=()=>{shown.push(navBadges.inbox?.text??null);};
const background=path=>path.startsWith('/api/workspaces')?new Promise(r=>{listed=r;}):Promise.resolve({counts:{to_decide:0}});
""" + permits_fn + "\n" + badge_sources + "\n" + load_badges + "\n" + show_unread + r"""
showUnread(1);                                  // the start-up pulse: 1 unread
const loading=loadNavBadges(true);              // takes that 1, then waits on the rota list
await new Promise(r=>setTimeout(r,0));
showUnread(2);                                  // the live pulse: a notification arrived
listed({total:0,workspaces:[]});await loading;  // the badge load ends
const overtaken=navBadges.inbox?.text??null;
const again=loadNavBadges(true);                // a later load with no pulse meanwhile applies the count it read
listed({total:0,workspaces:[]});await again;
console.log(JSON.stringify({overtaken,shown,later:navBadges.inbox?.text??null}));""")
    assert got['overtaken'] == '2', got
    assert got['shown'] == ['1', '2', '2', '1'], got
    assert got['later'] == '1', got
