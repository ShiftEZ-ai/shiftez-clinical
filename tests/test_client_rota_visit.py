"""Who may still see a page (app.ts paths `holds`, followAccess) and what ends with a visit (rota_visit.ts), in Node."""
import json
import re
import subprocess

import pytest

from .test_client_app_fragments import NO_PRESS, cut, live_state


def node(client_modules, body):
    script = f"const at=n=>import({json.dumps(client_modules.as_uri())}+'/'+n);{body}"
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def access_rule(client_modules):
    """The compiled access rule over the compiled page list. The caller gives `me`, `view`, `routeParts`, what is on
    screen (`sourcePublication`, `showsDraft`, `routeQuery`, `schedSubPage`), where the published rota is (`publishedHash`,
    `writeAddress`) and what a loss does (`startAgain`, `drawForRoles`, `startAsAnother`)."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    url = client_modules.as_uri()
    return (f"const {{CAPABILITY,hasAccess,PUBLICATION_READERS}}=await import('{url}/dom.js'),{{PAGE_TABS,withoutPrototype}}=await import('{url}/routes.js'),"
            f"{{TERMS}}=await import('{url}/terms.js'),{{holdsChanges}}=await import('{url}/published_changes.js');"
            + cut(source, r'\n(const SECTION_PERMISSION = .*?;)\n') + '\n' + cut(source, r'\n(const paths = .*?\n\}\);)\n') + '\n'
            + cut(source, r'\n(const PANEL_HOLDS = .*?;)\n') + '\n' + cut(source, r"\n(const NO_ROTA_ACCESS = .*?;)\n") + '\n'
            + cut(source, r'\n(function followAccess\(now\) \{.*?\n\})\n') + '\n')


def test_every_page_says_what_lets_a_reader_see_other_people(client_modules):
    """A new page without `holds` does not compile; one that says "nothing" is named here, after a look at what it shows."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    pages = cut(source, r'\n(const paths = .*?\n\}\);)\n')
    keys = re.findall(r"^    (\w+): \{", pages, re.M)
    assert len(keys) == 14 and re.findall(r"^    (\w+): \{ title: [^,]*, holds: \(\) => ", pages, re.M) == keys
    assert re.findall(r"^    (\w+): \{ title: [^,]*, holds: \(\) => \[\],", pages, re.M) == ['inbox', 'feedback', 'releases']


AGAIN, CLOSE, DRAW, STAY = 'again', 'close', 'draw', 'stay'  # DRAW: drawn for the roles left, what is open stays
C, A, L, U, D, K, S = 'coordinator', 'approver', 'programme_lead', 'auditor', 'admin', 'credentialer', 'staff'
CASES = [
    # The published rota stays for every role that reads the team's; a draft needs its own.
    ('schedule/week', [S, C], [S], AGAIN), ('schedule/week', [C], [U], CLOSE), ('schedule/week', [C], [D], CLOSE),
    ('schedule/week', [C, A], [C], DRAW), ('schedule/week', [C, A], [A], CLOSE), ('schedule/draft', [C], [U], AGAIN),
    ('schedule/draft', [C, A], [A], AGAIN), ('schedule/draft', [S, C], [S], AGAIN), ('schedule/issues', [S, C], [S], AGAIN), ('schedule/draft', [C, A], [C], DRAW), ('schedule/old', [C], [D], AGAIN),
    # An auditor never reads other people's requests; a programme lead alone reads fewer.
    ('requests', [C], [U], AGAIN), ('requests', [C, L], [L], AGAIN), ('requests', [C, A], [A], CLOSE), ('requests', [S, C], [S], AGAIN),
    ('home', [S, C], [S], AGAIN), ('home', [C, U], [U], AGAIN), ('home', [S, C], [C], DRAW),
    ('people', [S, C], [S], AGAIN), ('people', [C], [U], CLOSE), ('people', [C], [K], AGAIN),
    ('programmes', [C, L], [L], AGAIN), ('programmes', [D, L], [D], AGAIN), ('programmes', [S, C], [S], AGAIN), ('programmes', [D, C], [D], CLOSE),
    ('insights/fairness', [S, C], [S], AGAIN), ('insights/fairness', [C], [U], CLOSE), ('insights/exports', [S, C], [S], AGAIN),
    ('rules', [C], [S], AGAIN), ('rules', [S, C], [S], AGAIN), ('configuration', [D], [S], AGAIN), ('configuration', [S, C], [S], AGAIN),
    # An administrator reads the audit log, and a coordinator does not: an entry left open closes with that role.
    ('configuration', [D, C], [C], CLOSE), ('system/audit', [D, C], [D], CLOSE), ('system/audit', [D, C], [C], AGAIN),
    ('access/people', [D, U], [U], AGAIN), ('access/routes', [C], [U], CLOSE), ('access/routes', [S, C], [S], AGAIN),
    ('system/audit', [S, U], [S], AGAIN), ('system/bulk', [S, C], [S], AGAIN), ('system/imports', [C, U], [U], AGAIN), ('system/audit', [C, U], [U], CLOSE),
    ('inbox', [S, C], [S], CLOSE), ('feedback', [S, C], [S], CLOSE), ('releases', [S, D], [S], CLOSE), ('people', [S], [S, C], STAY), ('people', [C], [C], STAY),
]


def test_a_page_goes_only_with_the_last_role_that_showed_it(client_modules):
    got = node(client_modules, access_rule(client_modules) + r"""
let me,view,routeParts,routeQuery,sourcePublication,showsDraft,did;const planDay='2026-10-06',moved=[];
const schedSubPage=()=>routeParts[0]==='issues',publishedHash=day=>'published '+day,writeAddress=to=>moved.push([view,...routeParts,...me.roles,to].join(' '));
const startAgain=()=>{did='again';},drawForRoles=(roles,keeps)=>{if(roles.join()!==me.now)throw new Error('not the roles left');did=keeps?'close':'draw';},startAsAnother=()=>{did='another';};
const out=[];
for(const [address,had,has] of """ + json.dumps([c[:3] for c in CASES]) + r"""){
  [view,...routeParts]=address.split('/');showsDraft=['draft','issues'].includes(routeParts[0]);routeQuery=new URLSearchParams(routeParts[0]==='draft'?{edit:'w1'}:{edit:'none'});sourcePublication=routeParts[0]==='old'?'v1':'';
  me={roles:had,now:has.join(),department:{id:'a'}};did='stay';const started=followAccess({roles:has,department_id:'a'});
  out.push(started===(did!=='stay')?did:'wrong answer: '+did);}
me={roles:['coordinator'],department:{id:'a'}};view='inbox';did='stay';
out.push([followAccess({roles:['coordinator'],department_id:'b'}),did],[followAccess({roles:['coordinator'],department:{id:'b'}}),did]);
me=null;out.push(followAccess({roles:[],department_id:'b'}),moved);
console.log(JSON.stringify(out));process.exit(0);""")
    assert [(*c[:3], r) for c, r in zip(CASES, got)] == CASES
    assert got[len(CASES):] == [[True, 'another'], [True, 'another'], False, [
        # Who cannot plan leaves the address of a draft or its Fix list for the published schedule; an auditor stays on it.
        'schedule draft staff coordinator published 2026-10-06', 'schedule issues staff coordinator published 2026-10-06']]


@pytest.mark.parametrize('end', ['clearSessionState()', 'endRotaVisit()'])
def test_the_visit_ends_with_the_session_or_the_version(client_modules, end):
    assert node(client_modules, r"""
const {rotaVisit,endRotaVisit}=await at('rota_visit.js'),{clearSessionState}=await at('api.js');
globalThis.window={clearTimeout(){},dispatchEvent(){},addEventListener(){}};globalThis.sessionStorage={getItem(){},setItem(){},removeItem(){}};
const was=rotaVisit();let heard=0;was.addEventListener('abort',()=>heard++);""" + end + """;
console.log(JSON.stringify([was.aborted,heard,rotaVisit().aborted]));process.exit(0);""") == [True, 1, False]


def test_a_change_list_read_for_the_last_session_is_never_kept(client_modules):
    """The list is asked for, the session ends, the reply lands: nothing is drawn, and the next one reads its own."""
    got = node(client_modules, r"""
const waiting=[];let reads=0;
globalThis.fetch=path=>{reads++;return new Promise(ok=>waiting.push(()=>ok(new Response(JSON.stringify({workspace:null,
  changes:[{id:'c1',status:'draft',kind:'cancel',shift_id:'s1'}],urgent_route:{active:false,approver_count:0}}),{status:200,headers:{'Content-Type':'application/json'}}))));};
const m=await at('published_changes.js'),{clearSessionState}=await at('api.js');
globalThis.window={clearTimeout(){},setTimeout,dispatchEvent(){},addEventListener(){},removeEventListener(){}};
globalThis.sessionStorage={getItem(){},setItem(){},removeItem(){}};globalThis.document={cookie:'',addEventListener(){}};
const settle=async()=>{for(let i=0;i<30;i++)await new Promise(r=>setImmediate(r));};
let drawn=0;m.loadChanges(['pub'],()=>drawn++);await settle();
clearSessionState();waiting.splice(0).forEach(f=>f());await settle();
const row=[{shift_id:'s1',status:'gap'}],stale=m.stagedCoverage({coverage:row}).coverage[0].status,late=drawn,held=m.holdsChanges();
m.loadChanges(['pub'],()=>drawn++);await settle();waiting.splice(0).forEach(f=>f());await settle();
console.log(JSON.stringify({late,stale,held,drawn,reads,holds:m.holdsChanges(),now:m.stagedCoverage({coverage:row}).coverage[0].status}));process.exit(0);""")
    assert (got['late'], got['stale'], got['held']) == (0, 'gap', False)
    assert (got['drawn'], got['reads'], got['holds'], got['now']) == (1, 2, True, 'cancelled')


def test_an_opening_submit_or_publish_ends_when_what_is_open_closes(client_modules):
    """A role is lost and the page stays: a step still reading its rota never opens its dialog afterwards, and what is
    pressed next never joins its read. An export of the published rota stays open."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    got = node(client_modules, cut(source, r'\n(const dropSteps = \(\) => \{.*?\n?\};)') + '\n'
               + cut(source, r'\n(function drawForRoles\(roles, keeps\) \{.*?\n\})\n') + r"""
const log=[],reviewRuns=new Map([['schedule|w1','submit']]),stepReads=new Map([['w1',Promise.resolve()]]);
const dropRun=(runs,key)=>{runs.delete(key);log.push('dropped '+key);},forgetWholeRead=id=>log.push('forgot '+id);
const exported={querySelector:()=>({})},form={querySelector:()=>null},exportServerState={rota:{draft:false}};
const document={querySelector:()=>null,querySelectorAll:q=>q.startsWith('dialog')?[exported,form]:[]};
const dockDirty=()=>false,dockKey=()=>'',ownSavingNow=()=>false,typedWords=()=>[],dropHoverCard=()=>{},closePopover=()=>{},closeDock=()=>{};
const closeDialog=d=>log.push(d===form?'form closed':'export closed'),showTyped=()=>{},ACCESS_CHANGED='';
let me={roles:['coordinator','auditor']},renderSerial=0,drops=0;const applyDriftInputs=()=>{},forgetReads=()=>{},forgetSchedule=()=>{},forgetDraftFixes=()=>{},workspaceId='',tellSaves=()=>{},toastsNow=()=>[],wordsOnly=()=>{},setEarlier=()=>{},startForRoles=async()=>{log.push('drawn for '+me.roles);},recoveryAccountKey=()=>'',startAsAnother=()=>{},clearOfflineDuties=()=>{};
drawForRoles(['auditor'],()=>true);console.log(JSON.stringify([log,reviewRuns.size,stepReads.size]));process.exit(0);""")
    assert got == [['dropped schedule|w1', 'forgot w1', 'form closed', 'drawn for auditor'], 0, 0]


@pytest.mark.parametrize('account, said', [('one', ['drawn', 'words back']), ('two', ['drawn', 'afresh']), (None, ['drawn'])])
def test_a_new_drawing_goes_on_for_its_account(client_modules, account, said):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    got = node(client_modules, cut(source, r'\n(function drawForRoles\(roles, keeps\) \{.*?\n\})\n') + r"""
const none=()=>{},log=[],document={querySelector:()=>null,querySelectorAll:()=>[]},exportServerState={},ACCESS_CHANGED='',workspaceId='';
const dockDirty=()=>false,dockKey=()=>'',ownSavingNow=()=>false,typedWords=()=>[['Reason','words']],toastsNow=()=>[];
const dropSteps=none,dropHoverCard=none,closePopover=none,closeDialog=none,closeDock=none,wordsOnly=none,tellSaves=none,clearOfflineDuties=none;
const applyDriftInputs=none,forgetReads=none,forgetSchedule=none,forgetDraftFixes=none,setEarlier=none;
let me={account:'one',roles:['coordinator']},renderSerial=0,drops=0;const recoveryAccountKey=who=>who.account;
const showTyped=()=>log.push('words back'),startAsAnother=()=>log.push('afresh');
const startForRoles=async()=>{await 0;log.push('drawn');me=account?{account}:null;};
""" + f"const account={json.dumps(account)};\n" + r"""
drawForRoles(['auditor']);const before=log.length;await new Promise(done=>setImmediate(done));
console.log(JSON.stringify([before,log]));process.exit(0);""")
    assert got == [0, said]


SAVED, REFUSED, UNKNOWN = ('The change you were saving was saved.', 'The change you were saving was not saved.',
                           'It is not known whether the change you were saving was saved. Check the page.')
SAVES = r"""
globalThis.window=new EventTarget();window.setTimeout=setTimeout;let later=0;const Date={now:()=>1e6+later};
let me={identity_id:'me'},saving=1;const tray=[],ownSavingNow=()=>saving>0,ownSave=()=>true,applyWrote=r=>!!r?.wrote,onSessionReset=()=>{};
const toast=textContent=>{const t={textContent,isConnected:true,actions:['Undo'],classList:{remove(){}},querySelectorAll(){return [{remove:()=>this.actions.pop()}];}};
  tray.push(t);return ()=>{t.isConnected=false;tray.splice(tray.indexOf(t),1);};};
const notify=toast,document={querySelectorAll:q=>q.startsWith('#')?tray:[]},settle=ms=>new Promise(r=>setTimeout(r,ms));toast('An older message');
const say=(type,detail)=>window.dispatchEvent(Object.assign(new Event(type),{detail}));
const fail=(message,code='FORBIDDEN')=>{saving--;say('rota-save-failed',{message,code});},saved=more=>{saving--;say('rota-saved',{...more});},outlived_=message=>say('rota-save-outlived',{message}),unsent=message=>{say('rota-save-unsent',{message});saving--;say('rota-save-settled');};
"""


def saves(client_modules, body):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    return node(client_modules, "const {SAVE_OUTCOME,SESSION_CHANGED_MESSAGE}=await at('api.js');" + SAVES
                + cut(source, r"\n(const toastsNow = .*?\nonSessionReset\(\(\) => \{ answers = \[\]; outlived = null; \}\);)\n") + body
                + "\nawait settle(30);console.log(JSON.stringify(tray.slice(1).map(t=>t.textContent)));process.exit(0);")


@pytest.mark.parametrize('answers, said', [
    ("fail('No permission');", ['No permission']), ("fail('No permission');toast('No permission');", ['No permission']),
    ("saved();", [SAVED]), ("saved();toast('Session saved.');", ['Session saved.']),
    ("saved({kind:'generation.apply'});", [REFUSED]), ("fail('Lost','SAVE_UNCONFIRMED');", [UNKNOWN]),
    # Two at once: each is answered; the first one's message never stands in for the second's.
    ("saving=2;saved();toast('Session saved.');await settle(5);fail('No permission');", ['Session saved.', 'No permission']),
    # The second waited and was never sent: its reason if there is one. Its listener ends with it, so the next save keeps its Undo.
    ("saving=2;saved();toast('Session saved.');await settle(5);unsent('The draft changed.');", ['Session saved.', 'The draft changed.']),
    ("unsent('');await settle(5);saving=1;saved();toast('A later save.');await settle(5);if(tray.at(-1).actions.length)toast('its Undo is there');",
     ['The change you were saving was not sent, so it was not saved.', 'A later save.', 'its Undo is there'])])
def test_the_page_that_stays_answers_every_save_under_way(client_modules, answers, said):
    """Only an answer nobody else has said is added, and nothing to press is left that is no longer theirs."""
    assert saves(client_modules, "tellSaves(true);" + answers + "await settle(5);if(tray.slice(1).some(t=>t.actions.length&&t.textContent==='Session saved.'))toast('an action is left');") == said


@pytest.mark.parametrize('before, after, said', [
    ('', 'outlived_(SAVE_OUTCOME.refused);', [REFUSED]), ('', 'outlived_(SAVE_OUTCOME.saved);', [SAVED]),
    ('', 'outlived_(SESSION_CHANGED_MESSAGE);', [UNKNOWN]), ('', "me={identity_id:'other'};outlived_(SAVE_OUTCOME.saved);", []),
    # Answered just before, or its own message still up: that goes with the page. Long ago and gone: said already.
    ('saved();', '', [SAVED]), ("saved();toast('Staff 01 marked absent.');await settle(5);later=60000;", '', [SAVED]),
    ('saved();await settle(5);later=60000;', '', []),
    # Several are counted in one sentence, whichever came first, before the start or after it.
    ("fail('No');saved();", '', ['One change was saved, one was not saved.']), ("saved();fail('Lost','SAVE_UNCONFIRMED');", '', ['One change was saved, one could not be confirmed. Check the page.']),
    ("fail('No');", 'outlived_(SAVE_OUTCOME.saved);', ['One change was saved, one was not saved.']), ('saved();', 'await settle(30);outlived_(SAVE_OUTCOME.refused);', ['One change was saved, one was not saved.']),
    ('', 'outlived_(SAVE_OUTCOME.saved);await settle(30);outlived_(SAVE_OUTCOME.refused);', ['One change was saved, one was not saved.']),
    ('', 'outlived_(SAVE_OUTCOME.refused);await settle(30);outlived_(SAVE_OUTCOME.saved);', ['One change was saved, one was not saved.']),
    # A second start right after the first keeps what the first had still to say.
    ("fail('No');", 'again();outlived_(SAVE_OUTCOME.saved);', ['One change was saved, one was not saved.']),
    ('waiting=1;', 'await settle(30);waiting=0;again();', ['The change you were saving was not sent, so it was not saved.'])])
def test_the_app_started_again_says_how_every_save_ended(client_modules, before, after, said):
    """As startAgain runs it: the messages go with the page, and one sentence is said once the new one stands."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    collect = cut(source, r'\n(    const last = outlived, ended = .*?\];)\n')
    assert saves(client_modules, r"""
let waiting=0;const stepSaveBlock=()=>null,unsentSaves=()=>waiting,again=()=>{
""" + collect + r"""
  tray.splice(1);answers=[];outlived={who:'me',started:settle(10),ends:[0,0,0,0],told:0,at:0};ended.forEach(sayEnded);};
""" + before + 'again();' + after) == said


@pytest.mark.parametrize('read, answer', [('account', "done({roles:['auditor','coordinator']})"), ('account', 'fail(403)'), ('account', 'fail(0)'),
                                         ('lists', 'done()'), ('lists', 'fail(403)'), ('lists', 'fail(0)'),
                                         ('related', 'done(true)'), ('requests', 'done(true)'), ('requests', 'done(false)')])
def test_a_refresh_overtaken_by_a_start_draws_nothing(client_modules, read, answer):
    """The account or the lists were asked for before the role went (or a page's own rows, read in place). They are answered, refused or lost after the page
    started for the roles left: nothing of the old account is drawn, adopted or said, not even its refusal."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    got = node(client_modules, r"""
const auditor={roles:['auditor']};let me={roles:['auditor','coordinator']},bootAttempt=1,accessRead,refreshForeground=null,refreshScopes,refreshSteady='',refreshChanges=[],inPlace=false,drops=0,
  refreshSkipped,refreshFailed=false,redrawOwed,foregroundRender,pageFailed=false,drawFailure=null,done,fail;
const savedKinds=new Set(),routeParts=[],read=""" + json.dumps(read) + r""",view=read==='requests'?read:'people',log=[],ME_SCOPES=[],LIST_SCOPES=[],forgetReads=()=>{},readAfresh=()=>{},sessionKey=()=>1;
const wait=()=>new Promise((yes,no)=>{done=yes;fail=status=>no(Object.assign(new Error('late'),{status}));});
const background=()=>read==='account'?wait():Promise.resolve(me),loadCatalogues=()=>read==='lists'?wait():Promise.resolve(),followAccess=()=>false,manualAccessRead=()=>{},applyDisplay=()=>{},sessionChanged=()=>false;
const refused=e=>e.status===403,pageStep=()=>'people/',failedPageName=()=>'People',readerBusy=()=>false,refreshRelated=()=>wait(),refreshRequests=()=>wait(),showStale=on=>log.push('stale '+on);if(read==='related')routeParts.push('related','x');
const renderPage=async()=>log.push('drawn'),showConnection=ok=>log.push('connection '+ok),loadNavBadges=()=>log.push('badges'),notify=words=>log.push(words),document={querySelector:()=>null};
""" + live_state(source) + NO_PRESS + cut(source, r'\n(async function refreshOnce\(.*?\n\})\n') + r"""
const run=refreshOnce();await new Promise(r=>setImmediate(r));
log.length=0;refreshFailed='its own';me=auditor;bootAttempt++;""" + answer + r""";await run;
console.log(JSON.stringify([me.roles,log,refreshFailed,drawFailure]));process.exit(0);""")
    assert got == [['auditor'], [], 'its own', None]
