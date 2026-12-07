"""Form answers that arrive late (forms.ts), from the real compiled client in Node with the small fake DOM of
test_client_toast_save.py plus the form controls a dialog needs. Requests are held and answered by the test; settling
is a fixed number of event-loop turns, never a fixed time."""
import json
import subprocess

from tests.test_client_toast_save import FAKE_DOM

# Form controls (value, validity) and the page around a dialog; `held` answers the test chooses, `json` a reply.
FORM_DOM = FAKE_DOM + r"""
const VAL={get(){return this._v??this.attrs.value??'';},set(v){this._v=String(v);},configurable:true};Object.defineProperty(N.prototype,'value',VAL);
for(const k of ['HTMLInputElement','HTMLSelectElement','HTMLTextAreaElement','HTMLFormElement','HTMLFieldSetElement','HTMLButtonElement','HTMLDialogElement']){
  globalThis[k]=class extends N{};Object.defineProperty(globalThis[k].prototype,'value',VAL);}
for(const k of ['setCustomValidity','scrollIntoView','setSelectionRange','blur'])N.prototype[k]=function(){};
N.prototype.checkValidity=N.prototype.reportValidity=()=>true;N.prototype.getClientRects=()=>[];
Object.defineProperty(N.prototype,'options',{get(){return this.querySelectorAll('option');}});
N.prototype.showModal=function(){this.open=true;this.attrs.open='';};N.prototype.close=function(){this.open=false;delete this.attrs.open;};
N.prototype.insertBefore=function(n,ref){if(!ref)return this.appendChild(n);ref.before(n);return n;};
Object.defineProperty(N.prototype,'validity',{get(){return {valid:true};}});
globalThis.CSS={escape:s=>s};globalThis.addEventListener=()=>{};globalThis.removeEventListener=()=>{};
globalThis.ResizeObserver=class{observe(){}disconnect(){}};globalThis.getComputedStyle=()=>({getPropertyValue:()=>''});
document.documentElement=Object.assign(document.createElement('html'),{clientWidth:1440,clientHeight:900});
const json=b=>new Response(JSON.stringify(b),{headers:{'Content-Type':'application/json'}});
const settle=async()=>{for(let i=0;i<20;i++)await new Promise(r=>setImmediate(r));};
const failures=[];process.on('unhandledRejection',e=>failures.push(String(e)));
const ctx={me:{organisation:{timezone:'UTC',week_start:6},department:{name:'Dept'}},catalogues:{},ready:async()=>{},refresh:async()=>{},
  navigate(){},setWorkspace(){},permits:()=>true};
"""


def run(client_modules, body):
    script = FORM_DOM + body.replace('FORMS', json.dumps((client_modules / 'forms.js').as_uri()))
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_new_rota_drops_a_late_overlap_answer_once_the_dates_are_incomplete(client_modules):
    """Restore c962d1906: the overlap answer for whole dates arrives after the last day was cleared; it no longer names
    this rota, so nothing is taken from it: no notes, no suggested name (it used to rename the rota from the earlier
    dates' answer, then fail on the empty day)."""
    got = run(client_modules, r"""
globalThis.window=Object.assign(new EventTarget(),{setTimeout,clearTimeout,innerHeight:900,innerWidth:1440,scrollY:0});
const held=[];globalThis.fetch=path=>String(path).includes('/api/schedule/overlaps')?new Promise(answer=>held.push(answer))
  :Promise.resolve(json({workspaces:[],coverage_gaps:[],has_more:false,previous_workspace_id:null}));
const f=await import(FORMS);
const ask=async clear=>{
  await f.workspaceForm(ctx);await settle();
  const dlg=[...document.querySelectorAll('dialog')].at(-1),dates=dlg.querySelectorAll('input').filter(i=>/^\d{4}-\d{2}-\d{2}$/.test(i.value));
  if(clear){dates[1].value='';dates[1].dispatchEvent(new Event('change'));await settle();}
  held.at(-1)(json({publications:[],drafts:[{name:'Other draft'}],suggested_name:'Rota from the answer'}));await settle();
  return {dates:dates.length,drawn:dlg.textContent.includes('Also being planned for these days: Other draft'),
    named:dlg.querySelectorAll('input').some(i=>i.value==='Rota from the answer')};};
const whole=await ask(false);
const earlierDraftsLoaded=document.querySelectorAll('dialog').at(-1).querySelectorAll('select')
  .some(select=>!select.disabled&&select.options.some(option=>option.textContent==='Published rotas only'));
const cleared=await ask(true);
console.log(JSON.stringify({whole,cleared,earlierDraftsLoaded,failures}));process.exit(0);""")
    assert got['whole'] == {'dates': 2, 'drawn': True, 'named': True}, got  # the same answer for dates still whole is drawn
    assert got['cleared'] == {'dates': 2, 'drawn': False, 'named': False}, got
    assert got['earlierDraftsLoaded'] and got['failures'] == [], got


def test_default_new_rota_dates_starts_after_latest_unless_viewing_future_empty_period(client_modules):
    got = run(client_modules, r"""
const {defaultNewRotaDates}=await import(FORMS);
const existing=[{starts_on:'2026-12-01',ends_on:'2027-01-01'}];
const out={
  home:defaultNewRotaDates(existing,'2026-12-06',6),
  currentWeek:defaultNewRotaDates(existing,'2026-12-06',6,{preset:{starts_on:'2026-12-06',ends_on:'2026-12-13',fromView:true}}),
  coveredFutureWeek:defaultNewRotaDates(existing,'2026-12-06',6,{preset:{starts_on:'2026-12-13',ends_on:'2026-12-20',fromView:true}}),
  straddlingWeek:defaultNewRotaDates(existing,'2026-12-06',6,{preset:{starts_on:'2026-12-27',ends_on:'2027-01-03',fromView:true}}),
  futureEmptyMonth:defaultNewRotaDates(existing,'2026-12-06',6,{preset:{starts_on:'2027-02-01',ends_on:'2027-03-01',fromView:true}}),
  futureEmptyWeek:defaultNewRotaDates(existing,'2026-12-06',6,{preset:{starts_on:'2027-01-03',ends_on:'2027-01-10',fromView:true}}),
  adjacentFutureMonth:defaultNewRotaDates(existing,'2026-12-06',6,{preset:{starts_on:'2027-01-01',ends_on:'2027-02-01',fromView:true}}),
  noRotasMidWeek:defaultNewRotaDates([],'2026-12-09',6,{preset:{starts_on:'2026-12-06',ends_on:'2026-12-13',fromView:true}}),
  noRotasPastWeek:defaultNewRotaDates([],'2026-12-09',6,{preset:{starts_on:'2026-10-04',ends_on:'2026-10-11',fromView:true}}),
  noRotasFutureMonth:defaultNewRotaDates([],'2026-12-09',6,{preset:{starts_on:'2028-02-01',ends_on:'2028-03-01',fromView:true}}),
  explicitMonthStart:defaultNewRotaDates([{starts_on:'2027-03-01',ends_on:'2027-04-01'}],'2026-12-06',6,{preset:{name:'February rota',starts_on:'2027-02-01',ends_on:'2027-03-01'}}),
  amendment:defaultNewRotaDates(existing,'2026-12-06',6,{base:{starts_on:'2026-12-01',ends_on:'2027-01-01'}}),
};
console.log(JSON.stringify({out,failures}));process.exit(0);""")
    assert got['failures'] == [], got
    assert got['out'] == {
        'home': {'starts_on': '2027-01-01', 'ends_on': '2027-02-01'},
        'currentWeek': {'starts_on': '2027-01-01', 'ends_on': '2027-02-01'},
        'coveredFutureWeek': {'starts_on': '2027-01-01', 'ends_on': '2027-02-01'},
        'straddlingWeek': {'starts_on': '2027-01-01', 'ends_on': '2027-02-01'},
        'futureEmptyMonth': {'starts_on': '2027-02-01', 'ends_on': '2027-03-01'},
        'futureEmptyWeek': {'starts_on': '2027-01-03', 'ends_on': '2027-01-10'},
        'adjacentFutureMonth': {'starts_on': '2027-01-01', 'ends_on': '2027-02-01'},
        'noRotasMidWeek': {'starts_on': '2026-12-13', 'ends_on': '2026-12-20'},
        'noRotasPastWeek': {'starts_on': '2026-12-13', 'ends_on': '2026-12-20'},
        'noRotasFutureMonth': {'starts_on': '2028-02-01', 'ends_on': '2028-03-01'},
        'explicitMonthStart': {'starts_on': '2027-02-01', 'ends_on': '2027-03-01'},
        'amendment': {'starts_on': '2026-12-01', 'ends_on': '2027-01-01'},
    }, got['out']


def test_new_rota_keeps_a_custom_name_set_without_trusted_typing_across_date_changes(client_modules):
    got = run(client_modules, r"""
globalThis.window=Object.assign(new EventTarget(),{setTimeout,clearTimeout,innerHeight:900,innerWidth:1440,scrollY:0});
const held=[];globalThis.fetch=path=>String(path).includes('/api/schedule/overlaps')?new Promise(answer=>held.push(answer))
  :Promise.resolve(json({workspaces:[],coverage_gaps:[],has_more:false,previous_workspace_id:null}));
const f=await import(FORMS);
const openForm=async()=>{
  await f.workspaceForm(ctx);await settle();
  const dlg=[...document.querySelectorAll('dialog')].at(-1);
  const name=dlg.querySelectorAll('input').find(i=>i.attrs.name==='Rota name');
  const dates=dlg.querySelectorAll('input').filter(i=>/^\d{4}-\d{2}-\d{2}$/.test(i.value));
  const changeDates=async(a,b,suggested)=>{
    dates[0].value=a;dates[1].value=b;dates[0].dispatchEvent(new Event('change'));dates[1].dispatchEvent(new Event('change'));
    await settle();held.at(-1)(json({publications:[],drafts:[],suggested_name:suggested}));await settle();};
  return {name,changeDates};};

// 1. Programmatic input before initial suggestion lands survives both the initial suggestion and later date changes.
const first=await openForm();
first.name.value='Winter rota';first.name.dispatchEvent(new Event('input'));
held.at(-1)(json({publications:[],drafts:[],suggested_name:'Rota 1–31 Jan 2027'}));await settle();
const beforeInitial=first.name.value;
await first.changeDates('2027-02-01','2027-02-28','Rota 1–28 Feb 2027');
const afterDateChange=first.name.value;

// 2. Programmatic change event after initial suggestion lands is preserved across date changes.
const second=await openForm();
held.at(-1)(json({publications:[],drafts:[],suggested_name:'Rota 1–31 Jan 2027'}));await settle();
const initialSuggested=second.name.value;
second.name.value='Spring cover';second.name.dispatchEvent(new Event('change'));
await second.changeDates('2027-03-01','2027-03-31','Rota 1–31 Mar 2027');
const afterChangeEvent=second.name.value;

// 3. Direct autofill-style value assignment without events is still preserved across date changes.
const third=await openForm();
held.at(-1)(json({publications:[],drafts:[],suggested_name:'Rota 1–31 Jan 2027'}));await settle();
third.name.value='Autofilled rota';
await third.changeDates('2027-04-01','2027-04-30','Rota 1–30 Apr 2027');
const afterSilentFill=third.name.value;

// 4. Untouched suggested names and cleared custom names still follow date changes.
const fourth=await openForm();
held.at(-1)(json({publications:[],drafts:[],suggested_name:'Rota 1–31 Jan 2027'}));await settle();
await fourth.changeDates('2027-02-01','2027-02-28','Rota 1–28 Feb 2027');
const followedUntouched=fourth.name.value;
fourth.name.value='Temporary name';fourth.name.dispatchEvent(new Event('input'));
await fourth.changeDates('2027-03-01','2027-03-31','Rota 1–31 Mar 2027');
const keptTemporary=fourth.name.value;
fourth.name.value='';fourth.name.dispatchEvent(new Event('input'));
await fourth.changeDates('2027-04-01','2027-04-30','Rota 1–30 Apr 2027');
const followedAfterClear=fourth.name.value;

console.log(JSON.stringify({beforeInitial,afterDateChange,initialSuggested,afterChangeEvent,afterSilentFill,
  followedUntouched,keptTemporary,followedAfterClear,failures}));process.exit(0);""")
    assert got == {
        'beforeInitial': 'Winter rota',
        'afterDateChange': 'Winter rota',
        'initialSuggested': 'Rota 1–31 Jan 2027',
        'afterChangeEvent': 'Spring cover',
        'afterSilentFill': 'Autofilled rota',
        'followedUntouched': 'Rota 1–28 Feb 2027',
        'keptTemporary': 'Temporary name',
        'followedAfterClear': 'Rota 1–30 Apr 2027',
        'failures': [],
    }, got


def test_earlier_draft_picker_reports_a_failed_read(client_modules):
    got = run(client_modules, r"""
globalThis.window=Object.assign(new EventTarget(),{setTimeout,clearTimeout,innerHeight:900,innerWidth:1440,scrollY:0});
globalThis.fetch=async()=>new Response(JSON.stringify({error:{code:'EARLIER_DRAFTS_UNAVAILABLE',
  message:'Could not load earlier drafts.'}}),{status:400,headers:{'Content-Type':'application/json'}});
const f=await import(FORMS);
f.draftContextForm({starts_on:'2026-10-04'},()=>{});
await settle();
const notified=document.querySelector('#toast-tray')?.textContent.includes('Could not load earlier drafts.')??false;
console.log(JSON.stringify({notified,failures}));process.exit(0);""")
    assert got == {'notified': True, 'failures': []}, got


def test_check_against_rotas_keeps_its_answer_over_a_pending_debounced_check(client_modules):
    """Restore f66f296bb (legacy policyForm): an edit schedules a debounced rule check; "Check against rotas" pressed
    before it runs replaces it, so the debounce never starts a second check that would discard the press's answer.
    One check is sent and its answer opens the rota review (which reads the rotas being planned)."""
    got = run(client_modules, r"""
const timers=new Map();let seq=0;  // window timers fire only when the test says the interval has passed
globalThis.window=Object.assign(new EventTarget(),{setTimeout:(fn,ms)=>{timers.set(++seq,{fn,ms});return seq;},clearTimeout:id=>timers.delete(id),
  innerHeight:900,innerWidth:1440,scrollY:0});
const paths=[],checks=[];globalThis.fetch=path=>{path=String(path);paths.push(path);
  if(path.includes('/api/policies/check'))return new Promise(answer=>checks.push(answer));
  return Promise.resolve(json(path.includes('/api/policies/capabilities')?{rule_kinds:['max_shifts'],always_mandatory_kinds:[]}:{workspaces:[]}));};
const f=await import(FORMS);
await f.policyForm(ctx);await settle();
const dlg=document.querySelector('dialog'),form=dlg.querySelector('form');
form.dispatchEvent(new Event('input'));const pending=[...timers.values()].some(t=>t.ms>0);
dlg.querySelectorAll('button').find(b=>b.textContent==='Check against rotas').click();await settle();
for(const [id,t] of [...timers])if(t.ms>0){timers.delete(id);t.fn();}  // the debounce interval passes
await settle();
checks[0](json({compatible:true,issues:[],people_now:3}));await settle();
const after=paths.slice(paths.findIndex(p=>p.includes('/api/policies/check')));
console.log(JSON.stringify({pending,checks:checks.length,review:after.includes('/api/workspaces?limit=100&current_only=true'),failures}));
process.exit(0);""")
    assert got == {'pending': True, 'checks': 1, 'review': True, 'failures': []}, got
