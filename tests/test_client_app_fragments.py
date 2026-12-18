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
const {{el,isolate,badge}}=await import({json.dumps((client_modules/'dom.js').as_uri())});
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
const outcome=(_tone,_label,action)=>action,allocationQualityHeld=receipt=>receipt?.status==='allocation_quality_held';
const currency=()=>'',nothingToApply=()=>false,dismissedJobs=new Set(),DONE_JOB=['succeeded','applied'];
let job,lastJobs,finished,wasRunning;
const ours=x=>x,get=async()=>({job}),liveHooks=()=>({}),scoreDelta=()=>0;
const liveView=async()=>({liveRun:()=>({finish:(_,card)=>{finished=card;}})});
""" + '\n'.join((linked, jobs_helpers, current, waiting, finish)) + r"""
function panelActions(latestRead){
  const actions=[],feedback={append:action=>actions.push(action)},sub={},w=data.workspace;
  const st=()=>({step:3}),solverReceipt=()=>null,button=label=>label;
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


def tab_alert_script(client_modules):
    app = (client_modules / 'app.js').read_text(encoding='utf-8')
    pwa = (client_modules / 'pwa.js').read_text(encoding='utf-8')
    show_unread = cut(app, r'\n(function showUnread\(unread\) \{.*?\n\})\n')
    inbox_pulse = cut(app, r'\n(async function inboxPulse\(unread, pushEnabled\) \{.*?\n\})\n')
    tab_alerts = cut(pwa, r'\nexport (const tabAlertsOn = .*?;)\n')
    set_badge = cut(pwa, r'\nexport (function setBadge\(unread\) \{.*?\n\})\n')
    apply_pulse = cut(app, r'\n\s*(if \(typeof pulse.unread === .number.\)\s+void inboxPulse\(pulse.unread, pulse.push_enabled === true\)'
                           r'\.catch\(.*?\}\);)')
    return (
        "globalThis.document={cookie:'',hidden:false};"
        "globalThis.matchMedia=()=>({matches:false,addEventListener(){}});"
        f"const n=await import({json.dumps((client_modules / 'notifications.js').as_uri())});"
        r"""
const {freshInboxAlerts,beginInboxRise,takeInboxArrivals,failInboxRise}=n;
let inboxAlerts=freshInboxAlerts(),seenUnread=null,tabPushEnabled=false,wanted=true,pushOnDevice=false,release,reads=0,unreadShown=0;
let session=0;const sessionKey=()=>session;
const navBadges={},unreadCount=n=>n,applyNavBadges=()=>{},badges=[],alerts=[];
const document={hidden:true},Notification={permission:'granted'},window={Notification};
const tabAlertsWanted=()=>wanted,pushOnHere=()=>pushOnDevice;
const sessionChanged=()=>false,reportError=e=>{throw e;};  // An unexpected failure fails the check.
const worker={showNotification:async title=>alerts.push(title)};
let getRegistration=async()=>worker;
const navigator={setAppBadge:async n=>badges.push(n),clearAppBadge:async()=>badges.push(0),
  serviceWorker:{getRegistration:()=>getRegistration()}};
""" + '\n'.join([show_unread, inbox_pulse, tab_alerts, set_badge]) + r"""
function applyPulse(pulse){""" + apply_pulse + r"""}
""")


def test_hidden_tab_keeps_muted_inbox_rise_in_app_when_push_resumes(client_modules):
    got = node(tab_alert_script(client_modules) + r"""
const view='home',toasts=[],runShown=()=>false,notify=title=>toasts.push(title);
const freshBackground=()=>new Promise(resolve=>{release=resolve;});
await inboxPulse(0,false);
const muted=inboxPulse(1,false);
release({notifications:[{id:'1',title:'While off'}]});
await muted;

const pending=inboxPulse(2,false);
await inboxPulse(2,true);  // Push resumes while the second read is still pending.
release({notifications:[{id:'2',title:'Before restart'}]});
await pending;
console.log(JSON.stringify({alerts,toasts}));""")
    assert got['alerts'] == []
    assert got['toasts'] == ['While off', 'Before restart']


def test_tab_alert_and_app_badge_follow_push_switches(client_modules):
    got = node(tab_alert_script(client_modules) + r"""
const view='inbox';
// Each read names a new message, so only the switches (not repeat suppression) can hold an alert back.
const freshBackground=async()=>({notifications:[{title:'Update',id:String(++reads)}]});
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


def test_fill_rest_refreshes_only_a_replaced_schedule_missing_the_queued_job(client_modules):
    """A conflict can be requeued under the same job ID. Only the replacement panel's revision proves freshness."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    queued = cut(source, r'\n\s*(const loadQueuedJob = async .*?)\n\s*const queue = async ')
    fill = cut(source, r'\n\s*(const fillRest = async .*?\n\s*\};)\n')
    drawn = cut(source, r'\n\s*(lastSchedulingBody = \{ .*? \};)\n')
    got = node(r"""
async function run(change){
  const w={id:'draft'},serial=1,session=1,events=[],feedback={childNodes:[]},history={childNodes:[]};
  let renderSerial=serial,account=session,view='schedule',workspaceId=w.id,subpage=false,lastSchedulingBody;
  const sessionKey=()=>account,schedSubPage=()=>subpage;
  const load=async()=>events.push('load'),renderPage=async()=>events.push('redraw');
  const job={id:'conflict',revision:3},command=async(kind,options,id)=>{
    events.push([kind,id]);
    if(change!=='current')renderSerial++;
    if(change==='session')account++;
    if(change==='rota')workspaceId='other';
    if(change==='view')view='inbox';
    if(change==='subpage')subpage=true;
    const revision=change==='newer'?4:['fresh','oldPanel'].includes(change)?3:2;
    draw(change==='oldPanel'?serial:renderSerial, [{...job,revision}]);
    return {job};
  };
  function draw(serial,jobs){
""" + drawn + r"""
  }
""" + queued + '\n' + fill + r"""
  await fillRest({id:job.id,result:{resume_available:true}});
  return events;
}
const cases=['current','stale','oldPanel','fresh','newer','session','rota','view','subpage'];
console.log(JSON.stringify(Object.fromEntries(await Promise.all(cases.map(async c=>[c,await run(c)])))));
""")
    loaded = [['job.continue', 'conflict'], 'load']
    assert got['stale'] == got['oldPanel'] == [*loaded, 'redraw']
    for case in ('current', 'fresh', 'newer', 'session', 'rota', 'view', 'subpage'):
        assert got[case] == loaded, case


def test_queued_job_already_drawn_during_load_needs_no_second_redraw(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    queue = cut(source, r'\n\s*(const loadQueuedJob = async .*?)\n\s*function runScope\(')
    resume = cut(source, r'\n\s*(const resumeControls = .*?)\n\s*const load = async \(firstRead,')
    twice = cut(source, r'\n\s*(const twice = button\(.*?;)\n\s*if \(reviewable\)')
    got = node(r"""
const w={id:'draft'},workspaceId=w.id,view='schedule',serial=1,session=1,sessionKey=()=>session,schedSubPage=()=>false;
const latest={id:'prior'},job={id:'queued',revision:1},events=[],settings={},st=()=>settings,cpSat=true,drawStep=()=>{};
let active=false,renderSerial=serial,lastSchedulingBody,pending;
const command=async(kind,options,id)=>{events.push([kind,id,options.minutes]);renderSerial++;return {job};};
const renderPage=async()=>events.push('redraw');
const load=async()=>{events.push('load');lastSchedulingBody={id:w.id,serial:renderSerial,revisions:new Map([[job.id,job.revision]])};};
const defaults={search_minutes:5},maxMinutes=30,doubled=10,reviewable=false,duration=String;
const button=(_,press)=>press,confirmAction=(_,text,accept)=>{pending=accept('Continue search');};
const timeField=()=>({value:()=>7,input:{reportValidity:()=>true,addEventListener:()=>{}}});
""" + '\n'.join((queue, resume, twice)) + r"""
await queue('validation');
resumeControls(latest,'primary').go();
await pending;
twice();
await pending;
console.log(JSON.stringify(events));
""")
    assert got == [['job.create', None, None], 'load', ['job.continue', 'prior', 7], 'load',
                   ['job.continue', 'prior', 10], 'load']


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


def test_planner_rechecks_for_a_dialog_at_the_background_swap(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    guard = cut(source, r'\n\s*(const savedMeanwhile = .*?\n\s*if \(serial === renderSerial && .*?\n\s*\})\n\s*if \(serial === renderSerial\) \{')
    editing = cut(source, r'\n(const EDITABLE_INPUT = .*?\nconst plannerEditingNow = .*?;\n)')
    read_workers_call = cut(source, r'\n\s*(if \(listed\?\.status === \'queued\' .*?readWorkers\(.*?;)')
    check_due_call = cut(source, r'\n(const checkDue = .*?\n\};)')
    check_seen_call = cut(source, r'\n\s*(if \(was\)\s*\n?\s*void redraw\(.*?;)')
    assert 'redraw(true)' in read_workers_call, read_workers_call
    assert 'redraw(true)' in check_due_call, check_due_call
    assert 'redraw(true)' in check_seen_call, check_seen_call
    got = node(r"""
const serial=4, renderSerial=4, keep=true, frameShown=null, view='schedule', routeParts=[];
const main={setAttribute(){}}, restoreFrame=()=>{}, buildingPage=()=>{}, waitToolbar=()=>{}, waitDrafts=()=>{};
function swap({quiet, open=false, active=null, saved=false, dirty=false}){
  const ownSaveCount=saved?1:0, savesAtStart=0;
  const leaveCheck=null, dockDirty=()=>dirty;
  const document={
    activeElement:active,
    querySelector:s=>open&&s==='dialog[open]',
  };
  let quietRenderSerial=serial,heldRenderSerial=0,deferredPlannerBar={},redrawOwed=false,refreshSkipped=false,shown=true,refreshed=false;
  const refresh=q=>{refreshed=q;};
  const drawnGuard=(_,commit)=>{shown=commit;};
""" + editing + r"""
  function commit(){
""" + guard + r"""
  }
  commit();
  return [shown,redrawOwed,refreshSkipped,!!deferredPlannerBar,refreshed,heldRenderSerial];
}
const autoInput={matches:s=>s.includes('input:not([readonly])'), closest:()=>null};
const panelSearch={matches:s=>s.includes('input:not([readonly])')||s==='.wk-panel input[type=search]', closest:()=>null};
const targetsInput={matches:s=>s.includes('input:not([readonly])'), closest:s=>s==='[data-rota-targets]'};
console.log(JSON.stringify({
  quietDialog: swap({quiet:true, open:true}),
  quietIdle: swap({quiet:true}),
  explicitDialogAndEdit: swap({quiet:false, open:true, active:autoInput, saved:true}),
  quietAutoInput: swap({quiet:true, active:autoInput}),
  quietSaved: swap({quiet:true, saved:true}),
  quietPanelSearch: swap({quiet:true, active:panelSearch}),
  quietTargetsInput: swap({quiet:true, active:targetsInput}),
  quietPanelSearchDirtyDock: swap({quiet:true, active:panelSearch, dirty:true}),
}));
""")
    held = [False, True, True, False, False, 4]
    swapped = [True, False, False, True, False, 0]
    assert got == {
        'quietDialog': held,
        'quietIdle': swapped,
        'explicitDialogAndEdit': swapped,
        'quietAutoInput': held,
        'quietSaved': [False, True, True, False, True, 4],
        'quietPanelSearch': swapped,
        'quietTargetsInput': swapped,
        'quietPanelSearchDirtyDock': held,
    }, got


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
let polling=false,drops=0,reconnectQueued=false,connectionInterrupted=false,redrawOwed=false,pulseOwed=false,refreshFailed=false,drawFailure=null,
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
let polling=false,drops=0,reconnectQueued=false,connectionInterrupted=false,redrawOwed=false,pulseOwed=false,refreshFailed=false,drawFailure=null,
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
let polling=false,drops=0,reconnectQueued=false,connectionInterrupted=false,redrawOwed=false,pulseOwed=false,refreshFailed=false,drawFailure=null,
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
let polling=false,drops=0,reconnectQueued=false,connectionInterrupted=false,redrawOwed=false,pulseOwed=false,refreshFailed=false,drawFailure=null,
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
let polling=false,drops=0,reconnectQueued=false,connectionInterrupted=false,redrawOwed=false,pulseOwed=false,refreshFailed=false,drawFailure=null,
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
  linked_self: line('Staff 01', 'account.invite_accepted', 1, {actor_id:'a', target_id:'a', actor_display_name:'Staff 01', target_label:'Staff'}),
  same_name: line('Staff 01', 'account.invite_accepted', 1, {actor_id:'a', target_id:'b', actor_display_name:'Staff 01', target_label:'Staff 01'}),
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
        'linked_self': 'Staff 01 accepted their invitation',
        'same_name': 'Staff 01 accepted their invitation for “Staff 01”',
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


def test_reveal_selected_tab_updates_scroll_fade_cues_and_tracks_scroll_events(client_modules):
    """Issue 1395: revealSelectedTab keeps fade-start/fade-end in sync for overflowing tab strips, clears them when all
    tabs fit, and attaches one passive scroll listener to keep cues live during manual horizontal scrolling."""
    got = node(
        f"globalThis.document={{cookie:''}};globalThis.matchMedia=()=>({{matches:false,addEventListener(){{}}}});"
        f"globalThis.getComputedStyle=()=>({{paddingLeft:'2px',paddingRight:'2px'}});"
        f"const {{revealSelectedTab}}=await import({json.dumps((client_modules / 'dom.js').as_uri())});"
        r"""
function makeStrip(scrollWidth, clientWidth, tabRect, scrollLeft = 0) {
  const classes = new Set();
  const listeners = [];
  const tab = { getBoundingClientRect: () => tabRect };
  const strip = {
    isConnected: true, scrollWidth, clientLeft: 1, clientWidth, scrollLeft,
    querySelector: () => tab,
    getBoundingClientRect: () => ({ left: 16, right: 16 + clientWidth + 2, top: 0, bottom: 48, width: clientWidth + 2, height: 48 }),
    classList: {
      toggle: (name, on) => { if (on) classes.add(name); else classes.delete(name); },
      contains: name => classes.has(name),
    },
    addEventListener: (ev, fn, opts) => { listeners.push({ ev, fn, opts }); },
  };
  const snap = () => ({ scrollLeft: strip.scrollLeft, start: classes.has('fade-start'), end: classes.has('fade-end'), listeners: listeners.length });
  return { strip, listeners, snap };
}

// 1. Overflowing strip on first tab (e.g., Access with wide counts): shows fade-end cue.
const first = makeStrip(380, 356, { left: 19, right: 145 }, 0);
revealSelectedTab(first.strip);
const atStart = first.snap();
// Scrolling to middle fires the passive scroll listener and shows both cues.
first.strip.scrollLeft = 12;
first.listeners[0]?.fn();
const atMiddle = first.snap();
// Scrolling to the far right clears fade-end and keeps fade-start.
first.strip.scrollLeft = 24;
first.listeners[0]?.fn();
const atEnd = first.snap();
// Calling revealSelectedTab again does not register a second scroll listener.
revealSelectedTab(first.strip);
const listenerCountAfterRepeat = first.listeners.length;

// 2. Last tab selected and clipped on right: scrolls fully into view, sets fade-start and clears fade-end.
const last = makeStrip(380, 356, { left: 265, right: 395 }, 0);
revealSelectedTab(last.strip);
const selectedLast = last.snap();

// 3. Non-overflowing strip (all tabs fit): neither fade cue is set.
const fits = makeStrip(340, 356, { left: 19, right: 130 }, 0);
revealSelectedTab(fits.strip);
const allFit = fits.snap();

console.log(JSON.stringify({ atStart, atMiddle, atEnd, listenerCountAfterRepeat, selectedLast, allFit }));""")
    assert got == {
        'atStart': {'scrollLeft': 0, 'start': False, 'end': True, 'listeners': 1},
        'atMiddle': {'scrollLeft': 12, 'start': True, 'end': True, 'listeners': 1},
        'atEnd': {'scrollLeft': 24, 'start': True, 'end': False, 'listeners': 1},
        'listenerCountAfterRepeat': 1,
        'selectedLast': {'scrollLeft': 24, 'start': True, 'end': False, 'listeners': 1},
        'allFit': {'scrollLeft': 0, 'start': False, 'end': False, 'listeners': 1},
    }, got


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
let polling=false,drops=0,reconnectQueued=false,connectionInterrupted=false,redrawOwed=false,pulseOwed=false,refreshFailed=false,drawFailure=null,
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


def reconnect_pulse(client_modules, body):
    """onPulse, readerBusy, deferPulse/mergePulse and staleAfterOutage as compiled, on a Schedule page whose check
    settle failed: `refresh` stands for refreshOnce + drawPage (it pays the owed redraw, then either fails on a dropped
    read, as drawPage's 'stale' outcome does, or draws and takes the check footer away). `server` is the next
    /api/pulse; calling onPulse() with no pulse is the periodic check, reconnectQueued=true the `online` event."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    merge = cut(source, r'\n(function mergePulse\(older, newer\) \{.*?\n\})\n')
    defer = cut(source, r'\n(const deferPulse = \(pulse\) => \{.*?\};)\n')
    busy = cut(source, r'\n(const readerBusy = \(\) => .*?;)\n')
    left = cut(source, r'\n(const staleAfterOutage = \(\) => .*?;)\n')
    on_pulse = cut(source, r'\n(async function onPulse\(given\) \{.*?\n\})\n')
    return node(f"const {{withoutOwnCheck,hasListChange}}=await import({json.dumps((client_modules / 'edit_delta.js').as_uri())});"
                f"const {{transientRead,ApiError}}=await import({json.dumps((client_modules / 'api.js').as_uri())});" + r"""
let me={identity_id:'i',roles:['coordinator'],organisation:{input_revision:1,availability_revision:1}};
let polling=false,drops=0,reconnectQueued=false,connectionInterrupted=false,redrawOwed=true,pulseOwed=false,
  refreshFailed=true,drawFailure={what:'the rota',cause:new ApiError('READ_UNAVAILABLE','Connection lost.',0)},
  deferredPulse=null,seenActivity=5,catalogues={},catalogueDirty=0,catalogueClean=0,inboxPulseKey='',inboxPending=null,
  burst=null,burstTimer=0,lastPoll=Date.now(),plannerMemo=null,autoChecking=false;
const LIST_SCOPES=['catalogue','people','rules','access'],missingCatalogueIds=new Set();
const view='schedule',routeParts=[],opsBusy=false,connected=true,refreshSkipped=false,workspaceId='w1',
  checkJob=null,autoCheckKey='',renderSerial=0,stream={},streamResume=0,streamSeen=Date.now(),
  checkSettled=new Map(),BADGE_SOURCES={},paths={schedule:{live:['workspace']},home:{live:[]}};
const savingNow=()=>false,editingNow=()=>false,checkViewDraft=()=>'w1',ownChange=()=>false;
// The settle's failed redraw left "Checking the rota" in the footer (the check itself has finished).
let footerLeft=true,dropping=true,server={activity:6,input_revision:1,availability_revision:1,roles:['coordinator'],changes:null};
const document={visibilityState:'visible',querySelector:s=>s==='.app-footer [data-check-line]'&&footerLeft?{}:null,querySelectorAll:()=>[]};
const refreshes=[],refresh=async()=>{refreshes.push(seenActivity);redrawOwed=false;
  if(dropping){refreshFailed=true;drawFailure={what:'the rota',cause:new ApiError('READ_UNAVAILABLE','Connection lost.',0)};}
  else{refreshFailed=false;footerLeft=false;}};
const nothing=()=>{},sessionKey=()=>1,sessionChanged=()=>false,background=async()=>({...server});
const noticeNewVersion=nothing,inboxPulse=nothing,remoteEdit=nothing,applyRemoteEdit=nothing,forgetSchedule=nothing,
  forgetReads=nothing,loadNavBadges=nothing,boot=nothing,showConnection=nothing,flushPulse=nothing,redraw=nothing,
  renderPage=nothing,applyDriftInputs=nothing,notifyChangedWhileEditing=nothing,noteDriftInputs=nothing,sayLiveChanges=nothing;
const settle=async()=>{for(let i=0;i<20;i++)await new Promise(r=>setImmediate(r));};
const online=async()=>{reconnectQueued=true;await onPulse();await settle();};
const state=()=>({seenActivity,redrawOwed,refreshes:refreshes.length,footerLeft});
function liveNeeds(c){return paths[view].live.includes(c.scope);}
""" + merge + defer + busy + left + on_pulse + body)


def test_a_refresh_a_dropped_read_failed_leaves_its_pulse_owed_until_the_connection_returns(client_modules):
    """Issue 3287: the live stream reopened after the check's wait and its opening pulse (changes null, a newer
    activity) refreshed the page while /api/workspaces still dropped. The failed refresh had counted that activity as
    seen and paid the owed redraw, so when the browser came back online nothing looked moved or owed and the footer
    stayed on "Checking the rota" with Submit disabled. The failed refresh now pays nothing; the next pulse reads again,
    once per pulse (never in a loop of its own), and the first one after the read answers settles the footer."""
    got = reconnect_pulse(client_modules, r"""
await onPulse({activity:6,input_revision:1,availability_revision:1,roles:['coordinator'],changes:null});await settle();
const opened=state();
await onPulse();await settle();const periodic=state();     // still dropping: one more read, and it is still owed
dropping=false;await online();const back=state();         // the connection returns
await onPulse();await settle();const after=state();       // the periodic check after it reads nothing
console.log(JSON.stringify({opened,periodic,back,after}));""")
    assert got['opened'] == {'seenActivity': 5, 'redrawOwed': True, 'refreshes': 1, 'footerLeft': True}, got
    assert got['periodic'] == {'seenActivity': 5, 'redrawOwed': True, 'refreshes': 2, 'footerLeft': True}, got
    assert got['back'] == {'seenActivity': 6, 'redrawOwed': False, 'refreshes': 3, 'footerLeft': False}, got
    assert got['after'] == got['back'], got


def test_coming_online_redraws_a_failed_refresh_or_a_check_footer_left_behind_and_nothing_else(client_modules):
    """Issue 3287: the `online` event with no `offline` before it (connectionInterrupted false) was not a reconnect,
    so a page whose activity was already seen kept its failed refresh and its "Checking the rota" footer. Coming online
    now redraws the page when the last refresh failed or a check footer is left with no check running; the periodic
    check still does not (no redraw every 10 s), and coming online with nothing stale reads nothing."""
    got = reconnect_pulse(client_modules, r"""
seenActivity=6;redrawOwed=false;dropping=false;           // the activity was already counted; nothing owed
await onPulse();await settle();const periodic=state();
await online();const online1=state();
await onPulse();await settle();const after=state();
await online();const online2=state();                     // nothing stale any more: no read
// A failed refresh alone (no check footer) is redrawn too; a check that is still running is not "left behind".
refreshFailed=true;await online();const failedOnly=state();
footerLeft=true;autoChecking=true;await online();const checking=state();
console.log(JSON.stringify({periodic,online1,after,online2,failedOnly,checking}));""")
    assert got['periodic'] == {'seenActivity': 6, 'redrawOwed': False, 'refreshes': 0, 'footerLeft': True}, got
    assert got['online1'] == {'seenActivity': 6, 'redrawOwed': False, 'refreshes': 1, 'footerLeft': False}, got
    assert got['after'] == got['online1'] and got['online2'] == got['online1'], got
    assert got['failedOnly']['refreshes'] == 2, got
    assert got['checking']['refreshes'] == 2, got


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
const ownSavingNow=()=>false,saveCheckClock={clear:id=>calls.push(['clear_clock',id])};
""" + follow + r"""
const pending={scope:'command_changes'},rota=(o)=>({workspace:{id:'r1',status:'draft',revision:4,validation:pending,...o}});
followCheck('r1',rota({}));
followCheck('r1',rota({validation:{fingerprint:'f'},validation_current:true}));
followCheck('r1',rota({status:'published'}));
followCheck('r1',rota({archived_at:'2026-10-01'}));
followCheck('r1',rota({owner:'other'}));
roles=['auditor'];followCheck('r1',rota({}));
console.log(JSON.stringify(calls));""")
    assert got == [['join', 'r1', 'r1'], ['settle', 'r1', 4], ['clear_clock', 'r1']], got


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


def test_focus_in_restores_replaced_control_in_dock_panel_without_stealing_outside_focus(client_modules):
    """Issue 3433: refreshing a docked Fix list moves focus back to the matching replacement control even when
    dockPanel refresh focused the panel heading, while never stealing focus that moved outside the dock panel."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    focus_in = cut(source, r'\n(function focusIn\(root\) \{.*?\n\})\n')
    got = node(r"""
globalThis.CSS = {escape: s => s};
function makeNode(label, {cause = '', connected = true, dock = null, root = null} = {}) {
  const n = {
    label, textContent: label, isConnected: connected, dataset: cause ? {cause} : {},
    focused: 0,
    getAttribute: k => k === 'aria-label' ? label : null,
    closest: sel => sel === '[data-cause]' ? (cause ? n : null) : sel === '.dock-panel' ? dock : null,
    focus() { this.focused++; document.activeElement = this; },
  };
  return n;
}
const document = {body: {id: 'body'}, activeElement: null};
globalThis.document = document;
""" + focus_in + r"""
// 1. Replacement inside a refreshed dock panel (dockPanel refresh puts focus on the panel heading inside .dock-panel).
const oldChip = makeNode('Assign Staff A', {cause: 'c1', connected: true});
const heading = makeNode('Fix list');
const dock = {contains: x => x === heading || x === newBody || x === newChip};
const oldBody = {contains: x => x === oldChip};
const newChip = makeNode('Assign Staff A', {cause: 'c1', connected: true, dock});
const newRow = {querySelectorAll: () => [newChip], querySelector: () => newChip};
const newBody = {
  closest: sel => sel === '.dock-panel' ? dock : null,
  contains: x => x === newChip,
  querySelector: sel => sel === '[data-cause="c1"]' ? newRow : null,
  querySelectorAll: () => [newChip],
};
document.activeElement = oldChip;
const restore1 = focusIn(oldBody);
oldChip.isConnected = false;
document.activeElement = heading;
restore1(newBody);
const restoredFromHeading = document.activeElement === newChip && newChip.focused === 1;

// 2. Same control stayed connected and focused: no redundant focus call.
const sameRestore = focusIn(newBody);
sameRestore(newBody);
const keptSameWithoutRefocus = document.activeElement === newChip && newChip.focused === 1;

// 3. Focus moved outside .dock-panel while redrawing: never steal focus back.
const outside = makeNode('Main button');
const restore3 = focusIn(newBody);
newChip.isConnected = false;
document.activeElement = outside;
restore3(newBody);
const refusedOutsideSteal = document.activeElement === outside && newChip.focused === 1;

console.log(JSON.stringify({restoredFromHeading, keptSameWithoutRefocus, refusedOutsideSteal}));""")
    assert got == {
        'restoredFromHeading': True,
        'keptSameWithoutRefocus': True,
        'refusedOutsideSteal': True,
    }, got


def test_draw_fix_panel_loads_draft_when_cache_cleared_and_drops_stale_draw(client_modules):
    """Issue 3433: after settle() clears scheduleCache.drafts, drawFixPanel awaits wholeRota() before calling
    fixListFor() so quick-fill chips stay populated, and abandons the draw if overtaken or if loading fails."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    draw_fix = cut(source, r'\n(async function drawFixPanel\(force = false\) \{.*?\n\})\n')
    got = node(f"const {{gateBusy}} = await import({json.dumps((client_modules / 'rule_check_api.js').as_uri())});" + r"""
let fixPanelRota = 'r1', workspaceId = 'r1', fixDraws = 0, fixRefreshing = false, fixFocus = null, autoChecking = false;
const scheduleCache = {drafts: new Map()}, fixCache = new Map(), footerFrom = new Map(), footerRedrawn = new WeakSet();
const calls = [];
let resolveRota = null;
const planOnDesk = () => true;
const closeDock = () => calls.push('closeDock');
const wholeRota = (id, a, b) => {
  calls.push(['wholeRota', id, a, b]);
  return new Promise((res, rej) => { resolveRota = {res, rej}; });
};
const fixListFor = async (id, data, force) => {
  calls.push(['fixListFor', id, !!data, force]);
  return {summary: {must: 1, could: 0}, causes: []};
};
const reportError = () => calls.push('reportError');
const couldntLoad = s => s;
const redraw = () => calls.push('redraw');
const focusIn = () => () => {};
const stopAsking = () => {};
const ringCause = () => {};
const rotaFixGateCheck = () => null;
const watchGateCheck = () => {};
const fixHooks = () => ({});
const fixFocusHooks = (id, d) => { calls.push(['fixFocusHooks', id, !!d]); return {}; };
const fixPanelNodes = () => [];
const readyStep = () => null;
const focusedCause = () => null;
const alive = () => true;
const checkStalled = () => false;
const checkSaid = () => '';
const checkStarted = 0;
const startTick = () => {};
const el = () => ({});
const button = () => ({});
const dockPanel = ({build}) => {
  const body = {replaceChildren() {}, setAttribute() {}, removeAttribute() {}};
  build({body});
  calls.push('dockPanel');
};
globalThis.document = {querySelector: () => null};
""" + draw_fix + r"""
// 1. Cache empty: drawFixPanel awaits wholeRota() and passes loaded draft data to fixListFor & fixFocusHooks.
const p1 = drawFixPanel(true);
resolveRota.res({workspace: {id: 'r1'}});
await p1;

// 2. Overtaken while wholeRota() is in flight: stale draw exits without calling fixListFor or dockPanel.
const beforeStale = calls.length;
const p2 = drawFixPanel(false);
const r2 = resolveRota;
const p3 = drawFixPanel(false);
const r3 = resolveRota;
r2.res({workspace: {id: 'r1'}});
await p2;
const afterStale = calls.slice(beforeStale);
r3.rej(new Error('network'));
await p3;
const afterFail = calls.slice(beforeStale);
console.log(JSON.stringify({first: calls.slice(0, beforeStale), afterStale, afterFail}));""")
    assert got['first'] == [
        ['wholeRota', 'r1', True, True],
        ['fixListFor', 'r1', True, True],
        ['fixFocusHooks', 'r1', True],
        'dockPanel',
    ], got
    assert got['afterStale'] == [['wholeRota', 'r1', True, True], ['wholeRota', 'r1', True, True]], got
    assert got['afterFail'] == [['wholeRota', 'r1', True, True], ['wholeRota', 'r1', True, True]], got


def test_refused_and_outdated_background_redraws_keep_an_unsaved_page(client_modules):
    """Issue 3363: drawPage's catch branch must never wipe a guarded page with unsaved edits on a 4xx refusal, an
    outdated-tab failure ('ask'), or a resumable 401 session expiry; clean pages, user navigation and sessionChanged
    still follow their own paths."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    drawn = cut(source, r'\n(function drawnGuard\(serial, shown\) \{.*?\})\n')
    draw_page = cut(source, r'\n(async function drawPage\(live = false, readsBefore\) \{.*?\n\})\n')
    catch_block = cut(draw_page, r'\n(\s*catch \(e\) \{[\s\S]*\})\s*\}$')
    action = cut(source, r'\n(function drawFailureAction\([^\n]*\) \{.*?\n\})\n')
    restore_frame = cut(draw_page, r'\n(\s*const restoreFrame = \(\) => \{.*?\n\s*\};)\n')
    restore_shown = cut(draw_page, r'\n(\s*const restoreShown = \(\) => \{.*?\n\s*\};)\n')
    got = node(r"""
class FakeEl {
  constructor(tag='div'){this.tag=tag.toUpperCase();this.children=[];this.parentNode=null;this.className='';this.inert=false;this._attrs={};this._connected=false;}
  focus(){document.activeElement=this;}
  get isConnected(){let c=this;while(c){if(c._connected)return true;c=c.parentNode;}return false;}
  get textContent(){return this.children.map(c=>typeof c==='string'?c:c.textContent||'').join('');}
  get classList(){const s=this;return {add(...cs){s.className=[...new Set([...s.className.split(/\s+/).filter(Boolean),...cs])].join(' ');},contains(c){return s.className.split(/\s+/).includes(c);}};}
  matches(sel){return sel.startsWith('.')&&this.className.split(/\s+/).includes(sel.slice(1));}
  setAttribute(k,v){this._attrs[k]=String(v);}
  getAttribute(k){return this._attrs[k]??null;}
  querySelector(sel){
    if(sel===':scope>.redraw-failed')return this.children.find(c=>c instanceof FakeEl&&c.matches('.redraw-failed'))||null;
    if(sel==='.planner-main:not([inert])')return this.children.find(c=>c instanceof FakeEl&&c.matches('.planner-main')&&!c.inert)||null;
    return null;
  }
  append(...nodes){for(const n of nodes){if(!n)continue;if(n instanceof FakeEl){n.remove();n.parentNode=this;}this.children.push(n);}}
  prepend(...nodes){for(const n of [...nodes].reverse()){if(!n)continue;if(n instanceof FakeEl){n.remove();n.parentNode=this;}this.children.unshift(n);}}
  replaceChildren(...nodes){for(const c of this.children)if(c instanceof FakeEl)c.parentNode=null;this.children=[];this.append(...nodes);}
  replaceWith(next){if(!this.parentNode)return;const i=this.parentNode.children.indexOf(this);if(i>=0){if(next instanceof FakeEl){next.remove();next.parentNode=this.parentNode;}this.parentNode.children[i]=next;this.parentNode=null;}}
  remove(){if(this.parentNode){this.parentNode.children=this.parentNode.children.filter(c=>c!==this);this.parentNode=null;}}
  get firstChild(){return this.children[0]||null;}
  after(...nodes){
    if(!this.parentNode)return;
    const i=this.parentNode.children.indexOf(this);
    for(const [k,n] of nodes.entries()){
      if(n instanceof FakeEl){n.remove();n.parentNode=this.parentNode;}
      this.parentNode.children.splice(i+1+k,0,n);
    }
  }
}
globalThis.Element=FakeEl;
globalThis.HTMLElement=FakeEl;
globalThis.HTMLInputElement=class HTMLInputElement extends FakeEl{};
globalThis.HTMLTextAreaElement=class HTMLTextAreaElement extends FakeEl{};
const bodyRoot=new FakeEl('body');bodyRoot._connected=true;
const topTitle=new FakeEl('div'),topActions=new FakeEl('div'),footStatus=new FakeEl('div');
globalThis.document={body:bodyRoot,activeElement:bodyRoot,
  querySelector:sel=>sel==='.topbar .page-title'?topTitle:sel==='.topbar .page-actions'?topActions:sel==='.app-footer .page-status'?footStatus:null};
class ApiError extends Error{constructor(code,message,status){super(message);this.code=code;this.status=status;}}
const sessionChanged=e=>e instanceof ApiError&&(e.code==='SESSION_CHANGED'||e.code==='PAGE_LEFT');
const refused=e=>e instanceof ApiError&&e.status===403;
const el=(tag,attrs,...kids)=>{const n=new FakeEl(tag);if(attrs?.class)n.className=attrs.class;n.append(...kids.filter(Boolean));return n;};
const button=(label,onClick,cls)=>{const b=el('button',{class:cls||''},label);b.onClick=onClick;return b;};
const readFailed=(name,e,retry)=>{
  if(refused(e)){const n=el('div',{class:'notice info'},'Not available for your role.');n.setAttribute('role','note');return n;}
  const n=el('div',{class:'notice error read-failed'},el('span',{},`Couldn’t load ${name}. ${e.message||''}`));
  n.setAttribute('role','alert');
  if(retry)n.firstChild.after(' ',button('Retry',retry,'secondary small'));
  return n;
};
let leaveCheck=null,pendingLeave=null,renderSerial=1,quietRenderSerial=1,deferredPlannerBar=null;
let drawFailure=null,refreshFailed=false,pageFailed=false,redrawOwed=false,workspaceId='',draftNone=false;
let updateCalls=0,updateResult='none',staleCalls=[],orientCalls=0,leavingAllowed=true,leavingCalls=[],retryCalls=0,reloaded=0;
const serverBuild='b2';
const reloadFor=()=>{reloaded++;return true;};
const reloadToUpdate=()=>{reloaded++;};
const waitToolbar=()=>{},waitDrafts=()=>{},buildingPage=()=>{},failedPageName=()=>'Configuration';
const requestsWaiting=()=>undefined,restoreTableScroll=()=>{},restoreRulesScroll=()=>{},revealConfigNav=()=>{};
const staleShown=n=>n;
const showStale=(on,e)=>staleCalls.push([on,e?.status??null]);
const orient=()=>{orientCalls++;};
const retryRefresh=()=>{retryCalls++;};
const renderPage=()=>{};
const leaving=(then,where)=>{leavingCalls.push(where);return leavingAllowed;};
const updateAfter=failed=>{updateCalls++;return failed?updateResult:'none';};
const dockDirty=()=>false,sheetStagedCount=()=>0;
const unsavedNow=()=>!!leaveCheck?.()||dockDirty()||sheetStagedCount()>0;
""" + drawn + "\n" + action + r"""
function runCase({error, waited=false, hasShown=true, dirty=true, update='none', secondFail=false}){
  const form=el('div',{class:'config-layout'},'form-content');
  const main=new FakeEl('main');
  const body=new FakeEl('div');
  const shownBefore=hasShown?[form]:[];
  const keptBanner=null,keptFailed=null,keep=false,view='configuration',routeParts=['department'],serial=1;
  const savedTitle=el('div',{class:'page-title'},'Configuration');
  const savedAction=el('button',{},'Save');
  const savedStatus=el('span',{},'Department');
  const frameShown=!waited&&hasShown?{title:savedTitle,actions:[savedAction],status:[savedStatus]}:null;
  topActions.replaceChildren();footStatus.replaceChildren();
  if(hasShown){body.append(form);main.append(body);}else main.append(body);
  renderSerial=1;quietRenderSerial=1;deferredPlannerBar=null;
  leaveCheck=dirty?()=>true:null;pendingLeave=null;
  refreshFailed=false;pageFailed=false;redrawOwed=false;
  updateCalls=0;updateResult=update;staleCalls=[];orientCalls=0;leavingAllowed=false;leavingCalls=[];retryCalls=0;reloaded=0;
  """ + restore_frame + "\n" + restore_shown + r"""
  const runOnce=(err)=>{
    try{throw err;}
    """ + catch_block + r"""
  };
  runOnce(error);
  if(secondFail){
    const shownBefore2=[...main.children];
    shownBefore.splice(0,shownBefore.length,...shownBefore2);
    runOnce(error);
  }
  const notices=main.children.filter(c=>c instanceof FakeEl&&c.matches('.redraw-failed'));
  const noticeText=notices.map(n=>n.textContent);
  const noticeRoles=notices.map(n=>n.getAttribute('role'));
  const noticeButtonNodes=notices.flatMap(n=>n.children.filter(c=>c instanceof FakeEl&&c.tag==='BUTTON'));
  const noticeButtons=noticeButtonNodes.map(b=>b.textContent);
  // Clicking Retry on a kept unsaved form asks the leave guard first instead of discarding edits.
  const retryBtn=noticeButtonNodes.find(b=>b.textContent==='Retry');
  if(retryBtn)retryBtn.onClick();
  return {
    formKept: main.children.includes(form),
    bodyWiped: !main.children.includes(form) && body.children.length>0,
    guardKept: leaveCheck!==null,
    pageFailed,
    refreshFailed,
    redrawOwed,
    loadedView: main.getAttribute('data-loaded-view'),
    loadedTab: main.getAttribute('data-loaded-tab'),
    noticeCount: notices.length,
    noticeText,
    noticeRoles,
    noticeButtons,
    leavingCalls,
    retryCalls,
    updateCalls,
    staleCalls,
    frameRestored: topActions.children.includes(savedAction) && footStatus.children.includes(savedStatus),
  };
}
const out={
  refusedUnsaved: runCase({error:new ApiError('FORBIDDEN','Not available for your role.',403), waited:false, hasShown:true, dirty:true}),
  refusedUnsavedTwice: runCase({error:new ApiError('FORBIDDEN','Not available for your role.',403), waited:false, hasShown:true, dirty:true, secondFail:true}),
  notFoundUnsaved: runCase({error:new ApiError('NOT_FOUND','Record gone.',404), waited:false, hasShown:true, dirty:true}),
  outdatedUnsaved: runCase({error:new TypeError('Unexpected shape'), waited:false, hasShown:true, dirty:true, update:'ask'}),
  refusedClean: runCase({error:new ApiError('FORBIDDEN','Not available for your role.',403), waited:false, hasShown:true, dirty:false}),
  refusedNav: runCase({error:new ApiError('FORBIDDEN','Not available for your role.',403), waited:true, hasShown:false, dirty:false}),
  expiredUnsaved: runCase({error:new ApiError('SESSION_EXPIRED','Session expired.',401), waited:false, hasShown:true, dirty:true}),
  sessionChangedCase: runCase({error:new ApiError('SESSION_CHANGED','Account changed.',0), waited:false, hasShown:true, dirty:true}),
  serverError: runCase({error:new ApiError('SERVER_ERROR','Service had a problem.',500), waited:false, hasShown:true, dirty:true}),
};
console.log(JSON.stringify(out));""")
    # 1. Background 403 refusal with unsaved form: keeps form, guard, frame, shows refusal notice (no duplicate on repeat).
    r = got['refusedUnsaved']
    assert r['formKept'] and r['guardKept'] and not r['pageFailed'] and r['redrawOwed']
    assert r['loadedView'] == 'configuration' and r['loadedTab'] == 'department'
    assert r['frameRestored']
    assert r['noticeCount'] == 1 and r['noticeText'] == ['Not available for your role.']
    assert r['noticeRoles'] == ['status'] and r['noticeButtons'] == []

    r2 = got['refusedUnsavedTwice']
    assert r2['formKept'] and r2['guardKept'] and r2['noticeCount'] == 1

    # 2. Other 4xx refusal (404) with unsaved form: keeps form & guard, shows notice with guarded Retry.
    nf = got['notFoundUnsaved']
    assert nf['formKept'] and nf['guardKept'] and not nf['pageFailed']
    assert nf['noticeCount'] == 1 and 'Couldn’t load Configuration.' in nf['noticeText'][0]
    assert nf['noticeButtons'] == ['Retry']
    assert nf['leavingCalls'] == ['Configuration'] and nf['retryCalls'] == 0

    # 3. Outdated tab ('ask') with unsaved form: keeps form & guard, shows notice with Reload to update.
    od = got['outdatedUnsaved']
    assert od['formKept'] and od['guardKept'] and not od['pageFailed']
    assert od['noticeCount'] == 1 and od['noticeButtons'] == ['Reload to update']

    # 4. Clean page or user navigation: still shows normal refusal page and clears guard.
    assert not got['refusedClean']['formKept'] and got['refusedClean']['pageFailed'] and not got['refusedClean']['guardKept']
    assert not got['refusedNav']['formKept'] and got['refusedNav']['pageFailed'] and not got['refusedNav']['guardKept']

    # 5. Session expiry (401) during background redraw with unsaved edits: keeps form/guard underneath resume shade, no extra notice or update check.
    ex = got['expiredUnsaved']
    assert ex['formKept'] and ex['guardKept'] and not ex['pageFailed']
    assert ex['noticeCount'] == 0 and ex['updateCalls'] == 0 and ex['redrawOwed']

    # 6. sessionChanged: ignored cleanly (never marks pageFailed or shows notices or calls updateAfter).
    sc = got['sessionChangedCase']
    assert not sc['pageFailed'] and sc['noticeCount'] == 0 and sc['updateCalls'] == 0

    # 7. Server error (500): keeps form under stale banner as before.
    se = got['serverError']
    assert se['formKept'] and se['guardKept'] and se['refreshFailed'] and se['staleCalls'] == [[True, 500]]


def test_draw_failure_action_decision_matrix(client_modules):
    """drawFailureAction classifies every drawPage catch outcome without conflating refusals, outdated tabs, session
    expiry and session changes."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    helper = cut(source, r'\n(function drawFailureAction\([^\n]*\) \{.*?\n\})\n')
    got = node(helper + r"""
const base={waited:false,hasShown:true,unsaved:false,update:'none',sessionEnded:false,unreachable:false,expired:false};
console.log(JSON.stringify({
  sessionEnded: drawFailureAction({...base, sessionEnded:true, unsaved:true}),
  unreachableShown: drawFailureAction({...base, unreachable:true, hasShown:true}),
  unreachableNoShown: drawFailureAction({...base, unreachable:true, hasShown:false}),
  expiredUnsavedBg: drawFailureAction({...base, expired:true, unsaved:true}),
  expiredCleanBg: drawFailureAction({...base, expired:true, unsaved:false}),
  expiredNav: drawFailureAction({...base, expired:true, waited:true, unsaved:true}),
  reloadClean: drawFailureAction({...base, update:'reload', unsaved:false}),
  askUnsavedBg: drawFailureAction({...base, update:'ask', unsaved:true}),
  askDialogBg: drawFailureAction({...base, update:'ask', unsaved:false}),
  askNav: drawFailureAction({...base, update:'ask', waited:true, unsaved:true}),
  refusedUnsavedBg: drawFailureAction({...base, unsaved:true}),
  refusedCleanBg: drawFailureAction({...base, unsaved:false}),
  refusedNav: drawFailureAction({...base, waited:true, unsaved:true}),
  refusedNoShown: drawFailureAction({...base, hasShown:false, unsaved:true}),
}));""")
    assert got == {
        'sessionEnded': 'ignore',
        'unreachableShown': 'stale',
        'unreachableNoShown': 'replace',
        'expiredUnsavedBg': 'keep-expired',
        'expiredCleanBg': 'replace',
        'expiredNav': 'replace',
        'reloadClean': 'ignore',
        'askUnsavedBg': 'keep-notice',
        'askDialogBg': 'keep-notice',
        'askNav': 'replace',
        'refusedUnsavedBg': 'keep-notice',
        'refusedCleanBg': 'replace',
        'refusedNav': 'replace',
        'refusedNoShown': 'replace',
    }, got


def test_reveal_config_nav_handles_direct_nav_client_scrollport_and_shrink(client_modules):
    """revealConfigNav accepts .config-nav directly (for observeSize), measures against the visible client scrollport,
    re-reveals when the menu shrinks (e.g. footer measurement or resize), ignores detached navs, and never scrolls the
    outer window."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    block = cut(source, r'\n(let configNavScroll = null;\nconst captureConfigNavScroll = .*?\nfunction revealConfigNav\(.*?\n\})\n')
    got = node(r"""
class FakeHTMLElement {
  constructor(cls) {
    this.className = cls;
    this.isConnected = true;
    this.scrollTop = 0;
    this.scrollLeft = 0;
    this.clientTop = 0;
    this.clientLeft = 0;
    this.clientWidth = 212;
    this.clientHeight = 748;
    this.scrollWidth = 212;
    this.scrollHeight = 972;
    this._top = 76;
    this._left = 92;
    this._extraBottom = 0;
    this._active = null;
  }
  matches(sel) { return sel === '.config-nav' && this.className.split(/\s+/).includes('config-nav'); }
  querySelector(sel) {
    if (sel === '.config-nav') return this.matches('.config-nav') ? null : this._nav || null;
    if (sel.includes('aria-current')) return this._active;
    return null;
  }
  getBoundingClientRect() {
    return {
      left: this._left,
      top: this._top,
      right: this._left + this.clientWidth,
      bottom: this._top + this.clientTop + this.clientHeight + this._extraBottom,
      width: this.clientWidth,
      height: this.clientTop + this.clientHeight + this._extraBottom,
    };
  }
}
globalThis.HTMLElement = FakeHTMLElement;
let windowScrollCalls = 0;
globalThis.scrollTo = () => { windowScrollCalls++; };
function makeItem(nav, contentTop, height = 32, contentLeft = 2, width = 208) {
  return {
    getBoundingClientRect() {
      const top = nav._top + nav.clientTop + contentTop - nav.scrollTop;
      const left = nav._left + nav.clientLeft + contentLeft - nav.scrollLeft;
      return { left, top, right: left + width, bottom: top + height, width, height };
    },
  };
}
""" + block + r"""
// 1. Direct .config-nav element (as observeSize passes it) reveals Notifications at 1440x900 (y=769.5..801.5 in 748px).
const nav1 = new FakeHTMLElement('tabs config-nav');
nav1._active = makeItem(nav1, 769.5, 32);
revealConfigNav(nav1);
const r1 = nav1._active.getBoundingClientRect();
const case1 = {
  scrollTop: nav1.scrollTop,
  inView: r1.top >= nav1._top && r1.bottom <= nav1._top + nav1.clientHeight,
};

// 2. Active item sitting in the bottom band (Department settings y=736.5..768.5) becomes clipped when nav shrinks
//    from 784px to 748px (e.g. footer grows); a follow-up revealConfigNav(nav) brings it fully back inside.
const nav2 = new FakeHTMLElement('tabs config-nav');
nav2.clientHeight = 784;
nav2._active = makeItem(nav2, 736.5, 32);
revealConfigNav(nav2);
const beforeShrink = nav2.scrollTop;
nav2.clientHeight = 748;
revealConfigNav(nav2);
const r2 = nav2._active.getBoundingClientRect();
const case2 = {
  beforeShrink,
  afterShrink: nav2.scrollTop,
  inView: r2.top >= nav2._top && r2.bottom <= nav2._top + nav2.clientHeight,
};

// 3. Outer rect taller than clientHeight (e.g. bottom scrollbar/border): must measure against clientHeight, not rect.bottom.
const nav3 = new FakeHTMLElement('tabs config-nav');
nav3.clientHeight = 740;
nav3._extraBottom = 16;
nav3._active = makeItem(nav3, 710, 32);  // bottom=742 > clientHeight 740, but <= outer rect bottom 756 - 8 = 748!
revealConfigNav(nav3);
const r3 = nav3._active.getBoundingClientRect();
const case3 = {
  scrollTop: nav3.scrollTop,
  inView: r3.top >= nav3._top && r3.bottom <= nav3._top + nav3.clientHeight,
};

// 4. Detached nav is a safe no-op.
const nav4 = new FakeHTMLElement('tabs config-nav');
nav4.isConnected = false;
nav4._active = makeItem(nav4, 769.5, 32);
revealConfigNav(nav4);
const case4 = { scrollTop: nav4.scrollTop };

// 5. Tiny container (clientHeight=40 < itemHeight+16=48) centers cleanly without oscillating.
const nav5 = new FakeHTMLElement('tabs config-nav');
nav5.clientHeight = 40;
nav5.scrollHeight = 400;
nav5._active = makeItem(nav5, 200, 32);
revealConfigNav(nav5);
const firstTiny = nav5.scrollTop;
revealConfigNav(nav5);
const r5 = nav5._active.getBoundingClientRect();
const case5 = {
  stable: firstTiny === nav5.scrollTop,
  inView: r5.top >= nav5._top && r5.bottom <= nav5._top + nav5.clientHeight,
};

console.log(JSON.stringify({ case1, case2, case3, case4, case5, windowScrollCalls }));
""")
    assert got['case1']['inView'] and got['case1']['scrollTop'] > 0, got
    assert got['case2']['beforeShrink'] == 0 and got['case2']['afterShrink'] > 0 and got['case2']['inView'], got
    assert got['case3']['scrollTop'] > 0 and got['case3']['inView'], got
    assert got['case4']['scrollTop'] == 0, got
    assert got['case5']['stable'] and got['case5']['inView'], got
    assert got['windowScrollCalls'] == 0, got


def test_academic_calendar_missing_members_renders_and_gates_add_members_action(client_modules):
    """Issue 586: uncovered academic calendar periods offer an inline Add members action beside the warning badge
    on both Programmes > Academic calendar and the Schedule academic band, gated by programme membership permission."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    helpers = cut(source, r'\n(let pendingMembershipPreset = null;\n.*?async function academicBand\(days\) \{.*?\n\})\n')
    cat_block = cut(source, r"\n\s*(if \(kind === 'programme_calendar_entries'\) \{.*?\n\s*\})\n\s*if \(kind === 'rotations'\)")
    cat_editable = cut(source, r'\n(const catalogueEditable = \(kind\) => \{.*?\n\};\n)')
    script = DOM_GLOBALS + f"""
const ui=await import({json.dumps((client_modules / 'dom.js').as_uri())});
const dates=await import({json.dumps((client_modules / 'date_picker.js').as_uri())});
const logic=await import({json.dumps((client_modules / 'planner_logic.js').as_uri())});
const bulkMod=await import({json.dumps((client_modules / 'bulk.js').as_uri())});
const {{CAPABILITY,el,badge,button,plural,labelOf,hasAccess}}=ui;
const {{lastIncludedDate}}=dates;
const {{membershipCovers}}=logic;
const {{editRoles}}=bulkMod;
const formatDate=d=>d,zone=()=>'UTC',addDays=(d,n)=>{{const x=new Date(d+'T00:00:00Z');x.setUTCDate(x.getUTCDate()+n);return x.toISOString().slice(0,10);}};
const departmentToday=()=>'2026-10-01';
const paths={{programmes:{{roles:[CAPABILITY.ADMIN,CAPABILITY.COORDINATOR,CAPABILITY.PROGRAMME_LEAD]}}}};
let me={{identity_id:'id-coord',person_id:'p-coord',roles:['coordinator'],organisation:{{input_revision:1}}}};
const permits=(...keys)=>Boolean(me&&keys.some(k=>hasAccess(me.roles,k)));
const may=()=>false;
const programmes=[
  {{id:'prog-a',name:'Residency programme A',owner_identity_id:'id-lead-a'}},
  {{id:'prog-b',name:'Residency programme B',owner_identity_id:'id-lead-b'}},
];
let memberships=[
  {{id:'pm-lead',person_id:'p-lead-member',programme_id:'prog-a',starts_on:'2026-01-01',ends_on:'2027-01-01'}},
];
const rows=kind=>kind==='programmes'?programmes:kind==='programme_memberships'?memberships:[];
const find=(kind,id)=>rows(kind).find(r=>r.id===id);
const name=(kind,id)=>find(kind,id)?.name||id;
const ctx=()=>({{}});
const protectedTimeRule=()=>null;
const academicCache=new Map();
let academicRevision='';
let bandEntries=[];
const get=async()=>({{programme_calendar:bandEntries}});
const opened=[],navigated=[];
const openFiltered=(id,filters,q,conditions)=>opened.push({{id,filters,q,conditions}});
const navigate=target=>navigated.push(target);
// Minimal click dispatch on our lightweight N nodes.
N.prototype.addEventListener=function(ev,fn){{(this._listeners||={{}})[ev]=[...(this._listeners?.[ev]||[]),fn];}};
N.prototype.click=function(){{for(const fn of this._listeners?.click||[])fn({{target:this,preventDefault(){{}},stopPropagation(){{}}}});}};
const buttonsIn=node=>{{
  const out=[];
  const walk=n=>{{for(const c of n.children){{if(c.tagName==='BUTTON')out.push(c);walk(c);}}}};
  walk(node);return out;
}};
""" + cat_editable + helpers + f"""
function renderCalendarRow(row){{
  const kind='programme_calendar_entries',box=el('span',{{class:'ct-name'}});
  {cat_block}
  return box;
}}
const uncovered={{id:'e1',programme_id:'prog-a',programme_name:'Residency programme A',name:'Autumn teaching block',kind:'academic_block',starts_on:'2026-10-05',ends_on:'2026-10-10',confirmed_members:0}};
const covered={{id:'e2',programme_id:'prog-a',programme_name:'Residency programme A',name:'Winter exam week',kind:'academic_block',starts_on:'2026-11-02',ends_on:'2026-11-06',confirmed_members:1}};
const otherProg={{id:'e3',programme_id:'prog-b',programme_name:'Residency programme B',name:'Spring seminar',kind:'academic_block',starts_on:'2026-10-05',ends_on:'2026-10-10',confirmed_members:0}};

async function inspectRole(account,entry,withCoveringMember=false){{
  me={{...account,organisation:{{input_revision:1}}}};
  memberships=withCoveringMember
    ?[{{id:'pm-cov',person_id:'p-trainee',programme_id:'prog-a',starts_on:'2026-10-01',ends_on:'2026-12-01'}}]
    :[{{id:'pm-lead',person_id:'p-lead-member',programme_id:'prog-a',starts_on:'2026-01-01',ends_on:'2027-01-01'}}];
  academicCache.clear();
  bandEntries=[entry];
  const catNode=renderCalendarRow(entry);
  const catBtns=buttonsIn(catNode);
  const [bandNode]=await academicBand(['2026-10-05','2026-10-09']);
  const bandBtns=buttonsIn(bandNode);
  return {{
    catText:catNode.textContent,
    catButtons:catBtns.map(b=>b.textContent),
    catButtonClasses:catBtns.map(b=>b.className),
    bandText:bandNode.textContent,
    bandButtons:bandBtns.map(b=>b.textContent),
    clickCat:()=>catBtns[0]?.click(),
    clickBand:()=>bandBtns[0]?.click(),
  }};
}}

// No members cover Oct 5..10 when memberships only has a membership for another period:
memberships=[];
const coord=await inspectRole({{identity_id:'id-coord',person_id:'p-c',roles:['coordinator']}},{{...uncovered}},false);
// Override memberships empty for uncovered check on catalogue too:
const runEmpty=async(account,entry)=>{{
  me={{...account,organisation:{{input_revision:1}}}};
  memberships=account.extraMemberships||[];
  academicCache.clear();
  bandEntries=[entry];
  const catNode=renderCalendarRow(entry);
  const catBtns=buttonsIn(catNode);
  const [bandNode]=await academicBand(['2026-10-05','2026-10-09']);
  const bandBtns=buttonsIn(bandNode);
  return {{catText:catNode.textContent,catButtons:catBtns.map(b=>b.textContent),catClass:catBtns[0]?.className||'',
    bandText:bandNode.textContent,bandButtons:bandBtns.map(b=>b.textContent),catBtns,bandBtns}};
}};

const asAdmin=await runEmpty({{identity_id:'id-adm',person_id:'p-a',roles:['admin']}},uncovered);
const asCoord=await runEmpty({{identity_id:'id-coord',person_id:'p-c',roles:['coordinator']}},uncovered);
const asOwnerLead=await runEmpty({{identity_id:'id-lead-a',person_id:'p-la',roles:['programme_lead']}},uncovered);
const asMemberLead=await runEmpty({{identity_id:'id-lead-m',person_id:'p-lm',roles:['programme_lead'],
  extraMemberships:[{{id:'pm-lm',person_id:'p-lm',programme_id:'prog-a',starts_on:'2026-09-01',ends_on:'2026-10-03'}}]}},uncovered);
const asLeadOtherProg=await runEmpty({{identity_id:'id-lead-a',person_id:'p-la',roles:['programme_lead','approver']}},otherProg);
const asApprover=await runEmpty({{identity_id:'id-app',person_id:'p-ap',roles:['approver']}},uncovered);
const asAuditor=await runEmpty({{identity_id:'id-aud',person_id:'p-au',roles:['auditor']}},uncovered);
const asStaff=await runEmpty({{identity_id:'id-stf',person_id:'p-st',roles:['staff'],trainee:true}},{{...uncovered,confirmed_members:undefined}});
const withMembers=await runEmpty({{identity_id:'id-coord',person_id:'p-c',roles:['coordinator'],
  extraMemberships:[{{id:'pm-full',person_id:'p-t1',programme_id:'prog-a',starts_on:'2026-10-01',ends_on:'2026-12-01'}}]}},covered);

// Activating Add members queues programme + period filters, preset, and navigates to Programmes > Programme memberships.
me={{identity_id:'id-coord',person_id:'p-c',roles:['coordinator'],organisation:{{input_revision:1}}}};
asCoord.catBtns[0].click();
const afterCatClick={{opened:opened.slice(),navigated:navigated.slice(),preset:pendingMembershipPreset}};
opened.length=0;navigated.length=0;pendingMembershipPreset=null;
asCoord.bandBtns[0].click();
const afterBandClick={{opened:opened.slice(),navigated:navigated.slice(),preset:pendingMembershipPreset}};

const summary=x=>({{catWarn:x.catText.includes('No confirmed members cover this period'),catButtons:x.catButtons,catClass:x.catClass,
  bandWarn:x.bandText.includes('No confirmed members cover this period'),bandButtons:x.bandButtons}});
console.log(JSON.stringify({{
  asAdmin:summary(asAdmin),
  asCoord:summary(asCoord),
  asOwnerLead:summary(asOwnerLead),
  asMemberLead:summary(asMemberLead),
  asLeadOtherProg:summary(asLeadOtherProg),
  asApprover:summary(asApprover),
  asAuditor:summary(asAuditor),
  asStaff:summary(asStaff),
  withMembers:summary(withMembers),
  afterCatClick,
  afterBandClick,
}}));
"""
    got = node(script)
    for permitted_key in ('asAdmin', 'asCoord', 'asOwnerLead'):
        assert got[permitted_key] == {
            'catWarn': True, 'catButtons': ['Add members'], 'catClass': 'link-button',
            'bandWarn': True, 'bandButtons': ['Add members'],
        }, (permitted_key, got[permitted_key])
    # A programme lead whose own current membership is in prog-a (active on today=2026-10-01, ending before the Oct 5 block) leads prog-a.
    assert got['asMemberLead']['catButtons'] == ['Add members'] and got['asMemberLead']['bandButtons'] == ['Add members'], got['asMemberLead']
    # Unauthorized viewers never receive Add members, even when the warning badge is shown.
    for denied_key in ('asLeadOtherProg', 'asApprover', 'asAuditor'):
        assert got[denied_key] == {
            'catWarn': True, 'catButtons': [], 'catClass': '',
            'bandWarn': True, 'bandButtons': [],
        }, (denied_key, got[denied_key])
    assert got['asStaff']['catButtons'] == [] and got['asStaff']['bandButtons'] == [] and not got['asStaff']['bandWarn'], got['asStaff']
    # A period covered by confirmed members shows neither the missing-members warning nor Add members.
    assert got['withMembers'] == {
        'catWarn': False, 'catButtons': [], 'catClass': '',
        'bandWarn': False, 'bandButtons': [],
    }, got['withMembers']
    expected_nav = {
        'opened': [{
            'id': 'catalogue-programme_memberships',
            'filters': {'programme_id': ['Residency programme A']},
            'q': '',
            'conditions': {
                'match': 'all',
                'conditions': [
                    {'field': 'starts_on', 'op': 'on_or_before', 'values': [], 'value': '2026-10-09'},
                    {'field': 'ends_on', 'op': 'on_or_after', 'values': [], 'value': '2026-10-05'},
                ],
            },
        }],
        'navigated': ['programmes/programme_memberships'],
        'preset': {'programme_id': 'prog-a', 'starts_on': '2026-10-05', 'ends_on': '2026-10-10'},
    }
    assert got['afterCatClick'] == expected_nav, got['afterCatClick']
    assert got['afterBandClick'] == expected_nav, got['afterBandClick']


def test_academic_calendar_add_members_filters_programme_memberships_table_to_programme_and_period(client_modules):
    """Activating Add members opens dataTable('catalogue-programme_memberships') with queued programme + period
    filters that keep only memberships for that programme overlapping the entry's [starts_on, ends_on) dates."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    filter_fns = cut(source, r'\n(let pendingMembershipPreset = null;.*?function openProgrammeMemberships\(entry\) \{.*?\n\})\n')
    script = DOM_GLOBALS + f"""
globalThis.CSS={{escape:s=>String(s)}};
globalThis.localStorage={{getItem:()=>null,setItem(){{}},removeItem(){{}}}};
globalThis.ResizeObserver=class{{observe(){{}} disconnect(){{}}}};
globalThis.fetch=async()=>({{ok:true,status:200,headers:{{get:()=>'application/json'}},json:async()=>({{views:[],defaults:{{}}}}),text:async()=>'{{}}'}});
Object.defineProperty(N.prototype,'placeholder',{{get(){{return this.attributes.placeholder||'';}},set(v){{this.attributes.placeholder=String(v);}}}});
Object.defineProperty(N.prototype,'value',{{get(){{return this._val??this.attributes.value??'';}},set(v){{this._val=String(v);}}}});
N.prototype.classList={{add(){{}},remove(){{}},toggle(){{}},contains(){{return false;}}}};
N.prototype.querySelectorAll=function(sel){{
  const out=[],cls=sel.startsWith('.')?sel.slice(1):'';
  const walk=n=>{{for(const c of n.children){{if(cls?(c.className||'').split(/\\s+/).includes(cls):c.tagName===sel.toUpperCase())out.push(c);walk(c);}}}};
  walk(this);return out;
}};
N.prototype.querySelector=function(sel){{return this.querySelectorAll(sel)[0]||null;}};
N.prototype.removeAttribute=function(k){{delete this.attributes[k];}};
N.prototype.getBoundingClientRect=()=>({{left:0,top:0,right:100,bottom:20,width:100,height:20}});
N.prototype.focus=()=>{{}};
N.prototype.before=()=>{{}};
N.prototype.remove=()=>{{}};
N.prototype.contains=function(t){{if(t===this)return true;return this.childNodes.some(c=>c.contains?.(t));}};
N.prototype.getRootNode=function(){{return this;}};
globalThis.document.createDocumentFragment=()=>new N('fragment');
const ui=await import({json.dumps((client_modules / 'dom.js').as_uri())});
const dates=await import({json.dumps((client_modules / 'date_picker.js').as_uri())});
const tableMod=await import({json.dumps((client_modules / 'table_view.js').as_uri())});
const {{el,badge,labelOf,dateUnits,formatDate}}=ui;
const {{lastIncludedDate}}=dates;
const {{dataTable,openFiltered,clearTableViews}}=tableMod;
const programmes=[
  {{id:'prog-a',name:'Residency programme A'}},
  {{id:'prog-b',name:'Residency programme B'}},
];
const people=[
  {{id:'p1',display_name:'Trainee One'}},
  {{id:'p2',display_name:'Trainee Two'}},
  {{id:'p3',display_name:'Trainee Three'}},
  {{id:'p4',display_name:'Trainee Four'}},
  {{id:'p5',display_name:'Trainee Five'}},
];
const rows=kind=>kind==='programmes'?programmes:kind==='people'?people:[];
const find=(kind,id)=>rows(kind).find(r=>r.id===id);
const name=(kind,id)=>find(kind,id)?.name||find(kind,id)?.display_name||id;
const navigated=[];
const navigate=target=>navigated.push(target);
""" + filter_fns + r"""
const entry={id:'e1',programme_id:'prog-a',programme_name:'Residency programme A',starts_on:'2026-10-05',ends_on:'2026-10-10'};
const allMemberships=[
  {id:'m-overlap-start',person_id:'p1',programme_id:'prog-a',starts_on:'2026-10-01',ends_on:'2026-10-07',external:false},
  {id:'m-overlap-end',person_id:'p2',programme_id:'prog-a',starts_on:'2026-10-09',ends_on:'2026-10-15',external:false},
  {id:'m-ends-before',person_id:'p3',programme_id:'prog-a',starts_on:'2026-09-01',ends_on:'2026-10-05',external:false},
  {id:'m-starts-after',person_id:'p4',programme_id:'prog-a',starts_on:'2026-10-10',ends_on:'2026-11-01',external:false},
  {id:'m-other-prog',person_id:'p5',programme_id:'prog-b',starts_on:'2026-10-01',ends_on:'2026-11-01',external:false},
];
const buildTable=items=>dataTable({
  id:'catalogue-programme_memberships',
  noun:['programme membership','programme memberships'],
  rows:items,
  rowId:r=>r.id,
  columns:[
    {key:'name',label:'Programme membership',text:r=>name('people',r.person_id)+' · '+name('programmes',r.programme_id),cell:r=>name('people',r.person_id)},
    {key:'c0',label:'Effective',text:r=>`${formatDate(r.starts_on)} – ${formatDate(lastIncludedDate(r.ends_on))}`,cell:r=>dateUnits([formatDate(r.starts_on),'– '+formatDate(lastIncludedDate(r.ends_on))]),
      filter:{kind:'date',parts:[
        {key:'starts_on',label:'From',value:r=>String(r.starts_on||'')},
        {key:'ends_on',label:'Last day',value:r=>String(r.ends_on||'')},
      ]}},
    {key:'c1',label:'Trainee',text:r=>r.external?'External rotator':'Local',facet:r=>r.external?'External rotator':'Local',cell:r=>r.external?badge('External rotator','warn'):'Local'},
    {key:'programme_id',label:'Programme',hidden:true,text:r=>name('programmes',r.programme_id),facet:r=>name('programmes',r.programme_id),options:programmes.map(p=>labelOf(p)),ids:r=>String(r.programme_id),cell:r=>name('programmes',r.programme_id)},
  ],
});

// 1. With mixed memberships across programmes and dates, only prog-a memberships overlapping Oct 5..9 remain.
clearTableViews();
openProgrammeMemberships(entry);
const table1=buildTable(allMemberships);
const matched1=table1.ids();

// 2. When no memberships overlap the entry's programme + period, the filtered table matches 0 rows and offers Clear filters.
clearTableViews();
openProgrammeMemberships(entry);
const table2=buildTable(allMemberships.filter(m=>!m.id.startsWith('m-overlap')));
const matched2=table2.ids();
const emptyText=table2.root.textContent;
console.log(JSON.stringify({navigated,matched1,matched2,hasNoMatching:emptyText.includes('No matching programme memberships'),hasClear:emptyText.includes('Clear filters')}));
"""
    got = node(script)
    assert got['navigated'] == ['programmes/programme_memberships', 'programmes/programme_memberships'], got
    assert got['matched1'] == ['m-overlap-start', 'm-overlap-end'], got
    assert got['matched2'] == [], got
    assert got['hasNoMatching'] and got['hasClear'], got


def test_audit_log_kind_chips_use_shared_badge_palette_only(client_modules):
    """D-100: every audit category in AUDIT_NOUN and AUDIT_ACTION_CATALOGUE maps strictly to the shared badge Tone
    palette (ok, warn, err, info, draft, neutral), renders via badge() with clear text labels and zero off-palette
    hues or duty-* classes in both Audit log and Home Recent changes."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    home_js = (client_modules / 'home.js').read_text(encoding='utf-8')
    words = cut(source, r'\n(const AUDIT_NOUN = .*?\nfunction auditWords\(.*?\n\})\n')
    feed = cut(source, r'\n(function auditFeed\(.*?\n\})\n')
    recent = cut(home_js, r'\n(function recentChanges\(.*?\n\})\n')
    setup = f"""
const {{AUDIT_ACTION_CATALOGUE}}=await import({json.dumps((client_modules/'generated.js').as_uri())});
const {{el,isolate,badge,formatDate,formatTime}}=await import({json.dumps((client_modules/'dom.js').as_uri())});
const {{personRef}}=await import({json.dumps((client_modules/'person_label.js').as_uri())});
document.createDocumentFragment=()=>new N('fragment');
const zone=()=> 'UTC', toLocal=value=>value;
const rovingList=()=>{{}}, iconButton=()=>el('button',{{}});
const singularOf=()=>'record', kindLabel=()=>'', find=()=>undefined, plural=(n,one,many)=>`${{n}} ${{n===1?one:many}}`;
const link=(label)=>el('button',{{type:'button'}},label);
"""
    got = node(DOM_GLOBALS + setup + words + feed + recent + r"""
const SHARED_TONES = new Set(['ok', 'warn', 'err', 'info', 'draft', 'neutral']);

const nounOffenders = Object.entries(AUDIT_NOUN)
  .filter(([, entry]) => !SHARED_TONES.has(entry[2]))
  .map(([k, entry]) => [k, entry[2]]);
const catalogueOffenders = Object.entries(AUDIT_ACTION_CATALOGUE)
  .filter(([, meta]) => !SHARED_TONES.has(meta.colour))
  .map(([k, meta]) => [k, meta.colour]);
const fallback = auditWords('unlisted_category.custom_event', 1);

const sampleEvents = [
  {kind:'workspace', action:'workspace.publish', actor_id:'a1', actor_display_name:'Coordinator', created_at:'2028-01-03T09:00:00Z', detail:{}},
  {kind:'shift', action:'shift.create', actor_id:'a1', actor_display_name:'Coordinator', created_at:'2028-01-03T09:05:00Z', detail:{}},
  {kind:'policy', action:'policy.activate', actor_id:'a2', actor_display_name:'Approver', created_at:'2028-01-03T09:10:00Z', detail:{}},
  {kind:'request', action:'request.create', actor_id:'a3', actor_display_name:'Staff 01', created_at:'2028-01-03T09:15:00Z', detail:{}},
  {kind:'swap', action:'swap.offer', actor_id:'a3', actor_display_name:'Staff 01', created_at:'2028-01-03T09:20:00Z', detail:{}},
  {kind:'catalogue', action:'catalogue.update', actor_id:'a4', actor_display_name:'Administrator', created_at:'2028-01-03T09:25:00Z', detail:{}},
  {kind:'role', action:'role.grant', actor_id:'a4', actor_display_name:'Administrator', created_at:'2028-01-03T09:30:00Z', detail:{}},
  {kind:'auth', action:'auth.sign_in', actor_id:'a3', actor_display_name:'Staff 01', created_at:'2028-01-03T09:35:00Z', detail:{}},
  {kind:'command', action:'command.refused', actor_id:'a3', actor_display_name:'Staff 01', created_at:'2028-01-03T09:40:00Z', detail:{}},
  {kind:'unlisted', action:'unlisted.mystery', actor_id:'a4', actor_display_name:'Administrator', created_at:'2028-01-03T09:45:00Z', detail:{}},
];

const history = auditFeed(sampleEvents);
const feedChips = history.children
  .filter(child => child.className === 'audit-row')
  .map(row => {
    const chip = row.children[1];
    return {
      className: chip.className,
      text: chip.textContent,
      ctip: chip.getAttribute('data-ctip'),
    };
  });

const recentCard = recentChanges(
  sampleEvents.slice(0, 6).map(e => ({...e, count: 1})),
  {auditWords},
  'UTC',
  {navigate: () => {}},
);
const recentList = recentCard.children.find(child => child.className === 'ov-changes');
const recentChips = recentList.children.map(li => {
  const chip = li.children[0];
  return {
    className: chip.className,
    text: chip.textContent,
    ctip: chip.getAttribute('data-ctip'),
  };
});

console.log(JSON.stringify({
  nounCount: Object.keys(AUDIT_NOUN).length,
  catalogueCount: Object.keys(AUDIT_ACTION_CATALOGUE).length,
  nounOffenders,
  catalogueOffenders,
  fallback: {chip: fallback.chip, colour: fallback.colour},
  feedChips,
  recentChips,
}));
""")
    shared_tones = {'ok', 'warn', 'err', 'info', 'draft', 'neutral'}
    assert got['nounCount'] >= 20
    assert got['catalogueCount'] >= 100
    assert got['nounOffenders'] == [], got['nounOffenders']
    assert got['catalogueOffenders'] == [], got['catalogueOffenders']
    assert got['fallback'] == {'chip': 'Other', 'colour': 'neutral'}, got['fallback']

    expected_labels = [
        'Rotas', 'Sessions', 'Rules', 'Requests', 'Swaps',
        'Settings', 'Roles', 'Devices', 'Refused changes', 'Other',
    ]
    assert [c['text'] for c in got['feedChips']] == expected_labels
    assert [c['text'] for c in got['recentChips']] == expected_labels[:6]
    for chip in got['feedChips'] + got['recentChips']:
        classes = set(chip['className'].split())
        assert 'badge' in classes and 'audit-kind' in classes, chip
        assert len(classes & shared_tones) == 1, chip
        assert classes <= ({'badge', 'audit-kind', 'truncate'} | shared_tones), chip
        assert 'role-chip' not in classes, chip
        assert not any(c.startswith('duty-') for c in classes), chip
        assert chip['text'] and chip['ctip'] == chip['text'], chip


def test_this_device_row_says_off_switches_plainly_and_never_guesses_the_server_switch(client_modules):
    """Account › Notifications › This device (SKvgw): alerts off for the department or the server are said with no
    button, browser steps or Add to Home Screen on any device and in any browser state; readiness alone decides, so a
    reply without `system_enabled` is never read as off; only while the server cannot send push yet does a computer
    keep its tab-alert choice."""
    got = node(
        "globalThis.document={cookie:'',hidden:false};"
        "globalThis.matchMedia=()=>({matches:false,addEventListener(){}});"
        f"const n=await import({json.dumps((client_modules / 'notifications.js').as_uri())});"
        r"""
const states=['off','on','repair','blocked','unsupported','needs-install'];
const every=(s)=>[...new Set(states.flatMap(state=>[true,false].map(mobile=>n.deviceRowKind(s,state,mobile))))];
const k=(s,state,mobile=false)=>n.deviceRowKind(s,state,mobile);
console.log(JSON.stringify({
  departmentOff:every({readiness:'disabled_by_department',enabled:false,system_enabled:false}),
  departmentOffServerOn:every({readiness:'disabled_by_department',enabled:false,system_enabled:true}),
  serverOff:every({readiness:'disabled_by_system',enabled:true,system_enabled:false}),
  serverOffOlderReply:every({readiness:'disabled_by_system',enabled:true}),
  notConfigured:{desktop:k({readiness:'not_configured'},'off'),phone:k({readiness:'not_configured'},'off',true),
    install:k({readiness:'not_configured'},'needs-install',true),blocked:k({readiness:'not_configured'},'blocked'),
    phoneBlocked:k({readiness:'not_configured'},'blocked',true)},
  noStatus:{desktop:k(null,'off'),phone:k(null,'off',true),install:k(null,'needs-install',true)},
  readyOlderReply:{desktop:k({readiness:'ready',enabled:true},'off'),install:k({readiness:'ready'},'needs-install',true),
    on:k({readiness:'ready'},'on'),repair:k({readiness:'ready'},'repair')}}));""")
    assert got['departmentOff'] == got['departmentOffServerOn'] == ['department-off']
    assert got['serverOff'] == got['serverOffOlderReply'] == ['server-off']
    assert got['notConfigured'] == {'desktop': 'tab', 'phone': 'unavailable', 'install': 'unavailable', 'blocked': 'blocked',
                                    'phoneBlocked': 'unavailable'}
    assert got['noStatus'] == {'desktop': 'unavailable', 'phone': 'unavailable', 'install': 'unavailable'}
    assert got['readyOlderReply'] == {'desktop': 'off', 'install': 'install', 'on': 'on', 'repair': 'repair'}


def test_autoschedule_setup_redraw_keeps_priorities_and_search_time_connected_without_blurring(client_modules):
    """Redrawing the Auto-schedule setup step (e.g. when opening the panel reloads /api/jobs) keeps persistent
    setup controls (Search time in priorities, fill fields, footer buttons) connected in place rather than calling
    body.replaceChildren(...), which detaches the focused input and drops focus to document.body."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    draw_block = cut(
        source,
        r"\n\s*((?:const syncChildren = .*?\n\s*)?function drawStep\(\) \{.*?\n\s*\})\n\s*if \(sk\.parentNode === target\)",
    )
    got = node(r"""
class FakeNode {
  constructor(tag) { this.tag = tag; this.parentNode = null; this.childNodes = []; this.dataset = {}; this.attrs = {}; this.textContent = ''; this.hidden = false; this.detaches = 0; }
  get childElementCount() { return this.childNodes.length; }
  get firstChild() { return this.childNodes[0] || null; }
  contains(node) { if (node === this) return true; return this.childNodes.some(c => c instanceof FakeNode && c.contains(node)); }
  remove() {
    if (!this.parentNode) return;
    const p = this.parentNode, i = p.childNodes.indexOf(this);
    if (i >= 0) p.childNodes.splice(i, 1);
    this.parentNode = null;
    this.detaches++;
    if (this.contains(document.activeElement)) document.activeElement = document.body;
  }
  insertBefore(node, ref) {
    if (typeof node === 'string') return;
    if (node.parentNode) node.remove();
    const i = ref ? this.childNodes.indexOf(ref) : -1;
    if (i >= 0) this.childNodes.splice(i, 0, node); else this.childNodes.push(node);
    node.parentNode = this;
  }
  append(...nodes) { for (const n of nodes) this.insertBefore(n, null); }
  replaceChildren(...nodes) {
    const incoming = nodes.filter(n => n instanceof FakeNode);
    for (const n of incoming) if (n.parentNode) n.remove();
    for (const old of [...this.childNodes]) old.remove();
    for (const n of incoming) this.insertBefore(n, null);
  }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  addEventListener() {}
  querySelector() { return null; }
}
const document = { body: new FakeNode('body'), activeElement: null };
document.activeElement = document.body;
const el = (tag, _attrs, ...children) => { const n = new FakeNode(tag); n.append(...children); return n; };
const button = (label) => el('button', {}, label);
const icon = () => el('svg');
const skeleton = () => el('div');
const body = new FakeNode('div'), foot = new FakeNode('div'), feedback = new FakeNode('div'), history = new FakeNode('div');
const fill = new FakeNode('div'), priorities = new FakeNode('div'), minutesInput = new FakeNode('input');
priorities.append(minutesInput);
const validate = new FakeNode('button'), runWhy = new FakeNode('span'), run = new FakeNode('button');
const setupNotes = [new FakeNode('p')];
const target = { hidden: false };
const state = { step: 1, editing: false, pickGroup: false, scopeError: '', starting: '' };
const st = () => state;
let known = true, active = false, review = null, continuation = null, shortfall = null, editable = true, cpSat = true;
let staleNote = '', staleChanges = null;
const recorded = null, paintPresets = () => {}, fillSummary = () => ['4 - 10 Oct 2026'], presetName = () => 'Default';
const showRun = () => {}, syncRun = () => {}, syncValidate = () => {}, changeCount = () => 0;
""" + draw_block + r"""
drawStep();
document.activeElement = minutesInput;
const beforeDetaches = priorities.detaches, beforeRunDetaches = run.detaches;
drawStep();
const afterIdle = { focused: document.activeElement === minutesInput, prioritiesDetaches: priorities.detaches - beforeDetaches, runDetaches: run.detaches - beforeRunDetaches };
state.editing = true;
drawStep();
const afterOpenFill = { focused: document.activeElement === minutesInput, prioritiesDetaches: priorities.detaches - beforeDetaches, fillMounted: fill.parentNode === body };
staleNote = 'Rota changed';
drawStep();
staleNote = '';
drawStep();
const afterStale = { focused: document.activeElement === minutesInput, prioritiesDetaches: priorities.detaches - beforeDetaches, fillDetaches: fill.detaches };
console.log(JSON.stringify({ afterIdle, afterOpenFill, afterStale }));
""")
    assert got['afterIdle'] == {'focused': True, 'prioritiesDetaches': 0, 'runDetaches': 0}, got
    assert got['afterOpenFill'] == {'focused': True, 'prioritiesDetaches': 0, 'fillMounted': True}, got
    assert got['afterStale'] == {'focused': True, 'prioritiesDetaches': 0, 'fillDetaches': 0}, got


def test_autocheck_settle_reschedules_only_when_its_own_redraw_was_held_and_never_loops_on_failure(client_modules):
    """autoCheck settle() checks transientRead(drawFailure?.cause) first and only reschedules the 1.5s retry when
    its own redraw serial was held; a failed draw after an earlier held draw (with stale refreshSkipped=true) must
    set redrawOwed=true and never enter a 1.5s retry loop against a failing server."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    show_block = cut(
        source,
        r"\n\s*(const settled = renderSerial;\n\s*const show = \(\) => \{.*?\n\s*\};)\n\s*// Redraw immediately",
    )
    got = node(r"""
async function run(mode) {
  const me = true, w = { id: 'w1' }, jobId = 'j1';
  const checkViewDraft = () => 'w1';
  const document = { querySelector: () => null };
  const checkBusy = () => false;
  const timers = [];
  let checkSettleTimer = 0;
  const window = {
    clearTimeout() {},
    setTimeout(_fn, ms) { timers.push(ms); return timers.length; },
  };
  let renderSerial = 10, renderedSerial = 10, heldRenderSerial = 7;
  let redrawOwed = false, refreshFailed = false, refreshSkipped = true, drawFailure = null;
  const adopted = [];
  const adoptCheckActivity = id => adopted.push(id);
  const transientRead = c => c === 'transient';
  const redraw = async () => {
    const s = ++renderSerial;
    if (mode === 'heldOwn') {
      heldRenderSerial = s;
    } else if (mode === 'failedAfterEarlierHold') {
      refreshFailed = true;
      drawFailure = { cause: 'transient' };
    } else if (mode === 'fatalAfterEarlierHold') {
      refreshFailed = true;
      drawFailure = { cause: 'fatal' };
    } else if (mode === 'settled') {
      renderedSerial = s;
      refreshFailed = false;
    }
  };
""" + show_block + r"""
  show();
  await Promise.resolve();
  await Promise.resolve();
  return { timers, redrawOwed, adopted };
}
console.log(JSON.stringify({
  heldOwn: await run('heldOwn'),
  failedAfterEarlierHold: await run('failedAfterEarlierHold'),
  fatalAfterEarlierHold: await run('fatalAfterEarlierHold'),
  settled: await run('settled'),
}));
""")
    assert got == {
        'heldOwn': {'timers': [1500], 'redrawOwed': False, 'adopted': []},
        'failedAfterEarlierHold': {'timers': [], 'redrawOwed': True, 'adopted': []},
        'fatalAfterEarlierHold': {'timers': [], 'redrawOwed': False, 'adopted': []},
        'settled': {'timers': [], 'redrawOwed': False, 'adopted': ['j1']},
    }, got


def test_linked_hold_explains_the_saved_round_in_both_views(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    linked = cut(source, r'\n(const LINKED_STEP_RESULT = .*?;\nconst sequenceStepResult = .*?;)\n')
    panel = cut(source, r'else (if \(latestRead && sequenceStepResult\(latestRead\)\) \{.*?\}\s*)else if \(latestRead\)')
    details = cut(source, r'else (if \(sequenceStepResult\(result\).*?)\s*else if \(reviewable\)')
    module = json.dumps((client_modules / 'autoschedule_result.js').as_uri())
    got = node(DOM_GLOBALS + f"const {{outcome,allocationQualityHeld,allocationQualityWords}}=await import({module});"
               + linked + r"""
const name=()=> 'Room A', button=label=>label, solverReceipt=()=>null;
function views(quality){
  const r={validation:{valid:true},allocation_quality:[]},result={status:'succeeded',sequence_bound:true,result:r,
    reconciliation:{status:'allocation_quality_held',allocation_quality:[quality]}};
  const latestRead=result,feedback=new N('div'),body=new N('div'),sub={},w={},st=()=>({step:3});
  let latestRun,staleNote;
""" + panel + '\n' + details + r"""
  return [feedback.textContent,body.textContent];
}
const held={policy_name:'Allocation order',scope:'allocation_round',metric:'allocation_places',
  decision:'over_limit',apply_max_deficit:1,worst_deficit:2,
  worst_row:{rank:10,week_start:'2026-10-05',location_id:'room',available:3,filled:1}};
console.log(JSON.stringify([views(held),views({...held,decision:'missing_measurement',worst_row:null,worst_deficit:null})]));
""")
    held, missing = got
    for text in held:
        assert 'rank 10' in text and 'Room A' in text and 'week of 5 Oct 2026' in text
        assert '1 of 3' in text and 'deficit 2, limit 1' in text and 'exceeds' in text
    for text in missing:
        assert 'could not be checked' in text and 'limit of 1' in text and 'deficit 0' not in text
    assert 'View run details' in held[0]
