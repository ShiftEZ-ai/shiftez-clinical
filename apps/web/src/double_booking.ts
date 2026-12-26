import {holdOnRefusal,probeValidity,el,icon,button,check,note,notify,popover,showDialog,formatDay,formatTime,departmentTimeZone,plural} from './dom.js';
import {command,request,ApiError,knownRevision} from './api.js';
import {SESSION_STATE_LABELS,type SeriesOverlapConflict as Clash,type OverlapCancelAction,type SeriesOverlapPreview} from './generated.js';
import type {Row} from './types.js';
import {working} from './loading.js';
import {popup} from './dom.js';  // what a button opens (UX › controls S4)
import {ABSENCE_CODES,assignedOn} from './terms.js';

/** Double-booked people. The server's one overlap evaluator finds every clash and offers
 *  the commands that cancel one side; this module only words them and runs those commands, the same on every screen:
 *  the recurring-session form (live, before saving), the schedule's sessions and side panels, and rota-check findings. */
export type {Clash};
const when=(c:Clash,year:boolean)=>{const z=departmentTimeZone();return `${formatDay(c.date,z,year)} ${formatTime(c.start,z)}–${formatTime(c.end,z)}`;};
/** "Dr Jules Evans is already in Autism, Tue 29 Sep 08:30–12:00" (`both`: names both sessions, for a finding). */
export function clashText(c:Clash,both=false,year=false):string{
  const what=c.code==='EXTERNAL_ROTATION'?'is away on another rotation'
    :both?`is booked in both ${c.session_name} and ${c.other_session_name}`:`is already in ${c.other_session_name}`;
  // Leave reads as the server words it for this reader (the department's leave display setting; "Unavailable" when
  // hidden): nothing is added here.
  return c.code==='UNAVAILABLE'?`${c.person_name}: ${c.label}, ${when(c,year)}`:`${c.person_name} ${what}, ${when(c,year)}`;
}
const isOther=(a:OverlapCancelAction)=>a.side==='other';
/** Positively an occurrence not saved as a session yet: the server offers its template's cancel, or its series is not
 *  saved yet. Only such a side may be cancelled locally (an excluded date); any other may be a saved session (locked,
 *  submitted or published sessions come with no command), and excluding its date would only clear the preview. */
export const unsaved=(c:Clash,side:'this'|'other')=>(c.cancel_actions||[]).some(a=>a.side===side&&a.kind==='series.occurrence.cancel')
  ||(side==='this'?!c.series_id&&c.shift_id.startsWith('series:'):!c.other_series_id&&!!c.other_shift_id?.startsWith('series:'));
/** After a cancel: the open draft's rota check runs again if the change made it out of date (app.ts sets it, debounced). */
let recheck:()=>Promise<void>=async()=>{};
export const setClashRecheck=(run:()=>Promise<void>)=>{recheck=run;};

/** The server's cancel commands for one clash: each acts at once and Undo comes with the success message
 *  (api.ts UNDO). `own`/`other`: a change still being edited cancels that side locally (an excluded date in its pending
 *  value, saved with the change), used instead of the server's command, which would save that series on its own. */
export function cancelButtons(c:Clash,after:()=>unknown,own?:()=>void,other?:()=>void,ownAsked=false,year=false):HTMLElement[]{
  const actions=((c.cancel_actions||[]) as OverlapCancelAction[]).filter(a=>isOther(a)?!other:!own);
  const named=(label:string,other:boolean)=>`${label}: ${other?c.other_session_name:c.session_name}, ${when(c,year)}`;
  const out:HTMLElement[]=actions.map(a=>holdOnRefusal(button(CLOSE[a.side],async()=>{
    // A draft session's cancel comes without a revision (the stable session detail): the rota's newest one is sent.
    const revision=a.expected_revision??(a.kind==='shift.action'?knownRevision(a.payload.workspace_id):undefined);
    await command(a.kind,{...a.payload,reason:`Double booking: ${clashText(c,true)}`.slice(0,500)},a.target_id??undefined,revision);
    notify(`${isOther(a)?c.other_session_name:c.session_name} on ${formatDay(c.date,departmentTimeZone(),year)} closed.`);
    await recheck();await after();},'secondary small',{'aria-label':named(CLOSE[a.side],isOther(a))})));
  if(other)out.unshift(button(CLOSE.other,other,'secondary small',{'aria-label':named(CLOSE.other,true)}));
  if(own)out.unshift(button(CLOSE.this,own,'secondary small',{'aria-label':named(CLOSE.this,false)}));
  // A change being edited whose clashing side is a saved session with no command for this reader: said, not hidden.
  else if(ownAsked&&!actions.some(a=>!isOther(a))){
    const off=button(CLOSE.this,()=>{},'secondary small',{'aria-label':named(CLOSE.this,false)});off.disabled=true;
    out.unshift(off,el('span',{class:'muted'},'Saved session: close it on its rota'));}
  return out;
}

/** One line per clash with its close buttons; `remove`: the person off this session instead (SW3-A-15), first. */
export function clashList(list:Clash[],after:()=>unknown,o:{both?:boolean;own?:(c:Clash)=>(()=>void)|undefined;other?:(c:Clash)=>(()=>void)|undefined;remove?:(c:Clash)=>(()=>void)|undefined}={}):HTMLElement{
  const year=list.some(c=>c.date.slice(0,4)!==list[0].date.slice(0,4));
  return el('ul',{class:'clash-list'},...list.map(c=>{const off=c.code==='TIME_OVERLAP'?o.remove?.(c):undefined;
    return el('li',{},el('span',{},clashText(c,o.both,year)),
      el('span',{class:'actions'},off?button(`Remove ${c.person_name} from this session`,off,'secondary small'):'',...cancelButtons(c,after,o.own?.(c),o.other?.(c),!!o.own,year)));}));
}
/** A session's flags (`all`: leave and rotations too, else the double bookings only, which the mark is about).
 *  When participants are present, ignore unassigned usual-team absence entries (surfaced via usualAbsenceWords),
 *  while keeping TIME_OVERLAP and every other clash. */
const clashesOf=(s:Row,person?:string,all=false)=>{
  const assigned=assignedOn(s);
  return ((s.double_booking_conflicts||[]) as Clash[]).filter(c=>(all||c.code==='TIME_OVERLAP')&&(!person||c.person_id===person)&&(!assigned||!ABSENCE_CODES.includes(String(c.code))||assigned.has(String(c.person_id))));
};
/** What a session says before its coverage, or '' (`away`: planner_logic absentFrom). The files say the same
 *  (packages/domain/schedule_export.py _coverage_value; tests/test_export_says_absent.py runs both). */
export const sessionNow=(s:Row,away:ReadonlySet<string>)=>clashesOf(s).length?SESSION_STATE_LABELS.double_booked:away.size?SESSION_STATE_LABELS.absent:'';
const headline=(n:number)=>n===1?'Double-booked: someone is on two sessions at the same time.':`Double-booked ${plural(n,'time')}: someone is on two sessions at the same time.`;
/** SX-16: the one name for cancelling a session or an occurrence, as everywhere else (Close the session). */
const CLOSE={this:'Close this session',other:'Close the other session'} as const;
/** A session's clashes in its side panel or details: said, explained and fixable there. `remove`: takes the double-booked
 *  person off this session (a draft the reader may change). */
export function clashNote(s:Row,after:()=>unknown,remove?:(c:Clash)=>(()=>void)|undefined):HTMLElement|null{
  const list=clashesOf(s,undefined,true),booked=list.filter(c=>c.code==='TIME_OVERLAP').length;if(!list.length)return null;
  const n=note('','warning');n.classList.add('clash-note');
  n.replaceChildren(el('strong',{},icon('alert'),' ',booked?headline(booked):'Someone on this session is away.'),clashList(list,after,{remove}));return n;
}
/** The mark on a session in the schedule (icon and words, never colour alone): hover says why, a click offers the fix. */
export function clashMark(s:Row,after:()=>unknown,now:()=>Row|undefined=()=>s):HTMLElement|null{
  const list=clashesOf(s);if(!list.length)return null;
  const words=list.map(c=>clashText(c)).join(' · ');
  const shift=String(s.id||list[0].shift_id||'');
  const b=el('button',{type:'button',class:'clash-mark',...(shift?{'data-clash-shift':shift}:{}),'data-tip':words,'aria-label':`Double-booked: ${words}`,...popup('dialog')},icon('alert'),el('span',{},'Double-booked'));
  marks.set(b,{shift,now,after});
  return b;
}
// Every mark's click, in one listener (capture: before the grid's handlers): its clashes as the session has them now
// (`now`, a planner grid's held draft), not as drawn.
const marks=new WeakMap<HTMLElement,{shift:string;now:()=>Row|undefined;after:()=>unknown}>();
// Node client tests stub `document` without listeners.
if(typeof document!=='undefined'&&typeof document.addEventListener==='function')document.addEventListener('click',e=>{const b=e.target instanceof Element?e.target.closest<HTMLElement>('.clash-mark'):null;
  const m=b&&marks.get(b);if(!m)return;e.stopPropagation();const s=m.now(),list=s?clashesOf(s):[];if(!list.length)return;
  const shift=m.shift||String(s?.id||list[0].shift_id||''),signature=JSON.stringify(list);
  let after=m.after;
  // A schedule redraw while this popover is open hands it to the replacement mark when it still represents the same
  // session and identical conflicts (facts and cancel actions); otherwise closeOrphanPopover closes it cleanly.
  const keep=shift?()=>{
    for(const next of document.querySelectorAll<HTMLElement>(`.clash-mark[data-clash-shift="${CSS.escape(shift)}"]`)){
      if(next.hidden||next.closest('[hidden],[inert]'))continue;
      const meta=marks.get(next),current=meta?.now(),nextList=current?clashesOf(current):[];
      if(nextList.length&&JSON.stringify(nextList)===signature){after=meta!.after;return next;}
    }
    return null;
  }:undefined;
  popover(b!,(panel,close)=>panel.append(el('div',{class:'clash-pop'},el('p',{class:'clash-head'},headline(list.length)),
    clashList(list,async()=>{close();await after();}))),{label:'Double-booked',keep});},true);
/** The same mark inside something already clickable (an agenda item, a timeline chip: `person`, only their clashes). */
export const clashTag=(s:Row,person?:string)=>clashesOf(s,person).length?el('span',{class:'clash-tag'},icon('alert'),'Double-booked'):null;
export {clashesOf};

/** A quick edit (a table cell) that would double-book someone: the same clashes and fixes in a dialog, and the
 *  acknowledgement. 'save': acknowledged; 'again': something was fixed, check again; 'back': not saved. */
export function clashDialog(list:Clash[],own:(c:Clash)=>(()=>void)|undefined,other?:(c:Clash)=>(()=>void)|undefined):Promise<'save'|'again'|'back'>{
  return new Promise(resolve=>{let answer:'save'|'again'|'back'='back';
    showDialog('Double bookings','This change would double-book someone. Close one session of each, or save with these double bookings.',(body,close)=>{
      const done=(a:typeof answer)=>{answer=a;close();};
      body.closest('dialog')!.addEventListener('close',()=>resolve(answer));
      body.append(el('div',{class:'notice warning clash-note'},el('strong',{},icon('alert'),' ',headline(list.length)),
          clashList(list,()=>done('again'),{own:c=>{const f=own(c);return f&&(()=>{f();done('again');});},other:c=>{const f=other?.(c);return f&&(()=>{f();done('again');});}})),
        el('p',{class:'hint'},'Each stays a must fix on the rota until one of its sessions is closed.'),
        // The safe way is the primary; saving the clash is the quiet choice (SR-16).
        el('div',{class:'actions'},button('Save with these double bookings',()=>done('save'),'secondary'),button('Back',()=>done('back'),'primary')));
    });});
}

export function timingProblems(p:Pick<SeriesOverlapPreview,'unresolved_times'|'invalid_duration_dates'|'invalid_duration_reasons'|'conflict_check_incomplete'>):string[]{
  return [...(p.unresolved_times||[]).map(i=>`${formatDay(i.occurrence_on,'UTC')} · ${i.field} time ${i.occurrence_on===i.time.date?'':formatDay(i.time.date)+' '}${i.time.time} ${i.time.kind==='ambiguous'?'happens twice':'doesn’t exist'}.`),
    ...(p.invalid_duration_dates||[]).map(d=>`${formatDay(d,'UTC')} · ${p.invalid_duration_reasons?.[d]||'This date does not fit the duty type.'}`),
    ...(p.conflict_check_incomplete?['Some sessions could not be checked for double bookings.']:[])];
}

/** The recurring-session form's live check: as people, days, times, dates or the place change, the server previews the
 *  draft pattern (side-effect free) and every clash is listed with its fix. Saving with clashes left needs the tick;
 *  `ack()` is then the payload field the server checks. `exclude` adds a date to the form's excluded dates. */
export function liveClashCheck(form:HTMLFormElement,read:()=>Record<string,unknown>,exclude:(day:string)=>void,occurrences:(p?:SeriesOverlapPreview)=>void){
  const out=el('div',{'aria-live':'polite'});
  const tick=check('Save with these double bookings',false,'Each stays a must fix on the rota until one of its sessions is closed.');
  const box=el('section',{class:'span-2 form-section clash-check'},el('h3',{},'Double bookings'),out,tick.wrap);
  tick.wrap.hidden=true;
  let captured='',token='',conflicts:Clash[]=[],timer=0,turn=0,problems:string[]=[],incomplete=false,drawn=false;
  const draw=()=>{drawn=true;
    tick.wrap.hidden=!conflicts.length||!!problems.length;
    out.replaceChildren(...(incomplete?[note('Some sessions could not be checked for double bookings.','warning')]:[]),
      ...(problems.length?[button('Check double bookings again',refresh,'secondary small')]:[]),
      ...(conflicts.length?[el('div',{class:'notice warning clash-note'},el('strong',{},icon('alert'),' ',headline(conflicts.length)),
      clashList(conflicts,()=>refresh(),{own:c=>unsaved(c,'this')?()=>exclude(c.occurrence_on||c.date):undefined}))]:problems.length?[]:[el('p',{class:'muted'},icon('check'),' No one is double-booked by this pattern.')]));
  };
  async function run(){
    window.clearTimeout(timer);timer=0;
    // An incomplete form: a check still on its way must not show the clashes of the values before.
    if(!probeValidity(form)){occurrences();turn++;captured='';conflicts=[];token='';drawn=false;tick.wrap.hidden=true;out.replaceChildren(el('p',{class:'muted'},'Checked for double bookings once the form is complete.'));return;}
    const body=JSON.stringify(read()),mine=++turn;if(body===captured)return;
    try{const r=await request<SeriesOverlapPreview>('/api/series/preview?clock_editor=true',{method:'POST',body});
      if(mine!==turn||body!==JSON.stringify(read()))return;
      // Exactly the same clashes again (a field filled in late, a recheck): the list stays as drawn, so a fix button under
      // the pointer or focus is not swapped for a fresh one. Compared whole: a changed
      // fact or cancel action (another admin's edit moves its revision) redraws, so no button keeps a stale revision.
      occurrences(r);const next=timingProblems(r);incomplete=!!r.conflict_check_incomplete;
      const same=drawn&&JSON.stringify(next)===JSON.stringify(problems)&&JSON.stringify(r.conflicts)===JSON.stringify(conflicts);
      if(next.length||r.conflict_token!==token)tick.input.checked=false;
      if(problems.length&&!next.length)form.dispatchEvent(new Event('configuration-inputs-changed'));
      problems=next;captured=body;token=r.conflict_token;conflicts=r.conflicts;if(!same)draw();}
    catch(e){if(mine===turn){occurrences();captured='';drawn=false;tick.wrap.hidden=true;out.replaceChildren(note(`Double bookings could not be checked: ${(e as Error).message}`,'warning'),button('Check again',refresh,'secondary small'));}}
  }
  const pending=()=>{occurrences();turn++;captured='';drawn=false;tick.wrap.hidden=true;out.replaceChildren(working('Checking double bookings…'));};
  const soon=()=>{if(captured&&captured!==JSON.stringify(read()))pending();
    window.clearTimeout(timer);timer=window.setTimeout(()=>void run(),300);};
  // A clash fixed on the other side (no field changed here): check again.
  const refresh=()=>{pending();return run();};
  form.addEventListener('input',e=>{if(e.target!==tick.input)soon();});form.addEventListener('change',e=>{if(e.target!==tick.input)soon();});
  soon();
  function acknowledgement():Record<string,string>{
    if(!captured||captured!==JSON.stringify(read()))throw new Error('Double bookings could not be confirmed. Check the pattern again.');
    if(problems.length)throw new Error(problems.join(' '));
    if(conflicts.length&&!tick.input.checked){tick.input.focus();throw new Error('Tick “Save with these double bookings”, or close one session of each clash first.');}
    return conflicts.length?{overlap_acknowledgement:token}:{};
  }
  return {box,
    async ready(){if(problems.length)await refresh();else await run();acknowledgement();},
    ack:acknowledgement,
    async confirmed(impactToken:string){
      // The booking token excludes reader-visible labels and close actions. Fetch their current projection after the trial.
      if(token!==impactToken)tick.input.checked=false;
      await refresh();
      return !!impactToken&&captured===JSON.stringify(read())&&!problems.length&&token===impactToken;
    },
    refused(e:unknown){
      if(!(e instanceof ApiError&&['STALE_PREVIEW','STALE_REVISION','SERIES_OVERLAP_ACKNOWLEDGEMENT','SERIES_OVERLAP_INCOMPLETE',
        'SERIES_TIME_UNRESOLVED','SERIES_DURATION_INVALID'].includes(e.code)))return false;
      tick.input.checked=false;void refresh();return true;
    }};
}
