/** Pure planner projection functions. Server records remain the only authority. */
import {labelOf,toLocal,WEEKEND_DAYS} from './dom.js';
import type {Row,Catalogues,PlannerSession,WorkspaceData} from './types.js';
import {PLANNER_LAYER_DEFAULTS,type PlannerViewDefinition,type PlannerLayers,type WhyLeave} from './generated.js';
import {lastIncludedDate} from './date_picker.js';
import {ABSENCE_CODES,assignedOn} from './terms.js';

/** The Schedule's Layers before anyone changes them (the contract's PLANNER_LAYER_DEFAULTS): a draft shown (which one
 *  the Schedule chooses), leave and wishes shown, rotations shown, everyone's duties, one draft to edit. */
export const LAYER_DEFAULTS:Required<PlannerLayers>=PLANNER_LAYER_DEFAULTS;
/** Layers as a saved view keeps them (PlannerViewSettings.layers): null when all are at their defaults, so a view saved
 *  before layers were kept compares equal. Whether a draft shows, never which rota or publication. */
export function savedLayers(l:PlannerLayers|null|undefined):Required<PlannerLayers>|null{
  const v={draft:l?.draft??LAYER_DEFAULTS.draft,leave:l?.leave??LAYER_DEFAULTS.leave,mine:l?.mine??LAYER_DEFAULTS.mine,mode:l?.mode??LAYER_DEFAULTS.mode,rotations:l?.rotations??LAYER_DEFAULTS.rotations};
  return (Object.keys(v) as (keyof typeof v)[]).every(k=>v[k]===LAYER_DEFAULTS[k])?null:v;
}

export const isoDay=(date:Date)=>date.toISOString().slice(0,10);
// Configured weekend: Friday and Saturday (JS getUTCDay 5 and 6).
/** A department weekend day (Configuration › Department details). */
export const isWeekend=(day:string)=>WEEKEND_DAYS.includes((new Date(day+'T12:00:00Z').getUTCDay()+6)%7);
/** The first and last day on which these sessions start. A night belongs to the day it starts on. */
export function startDays(sessions:{start:string}[],zone:string):[string,string]|[]{
  const days=sessions.map(s=>toLocal(s.start,zone).slice(0,10)).sort();
  return days.length?[days[0],days[days.length-1]]:[];
}
/** The days a copy of sessions may start on: every copy starts on a day of the rota, its last night may end after it (the
 *  server's OUTSIDE_WORKSPACE). `first` and `last`: see `startDays`. `day`: a week later when that fits, else the day
 *  after, else the nearest day that does; '' when the sessions fill the rota. */
export function copyDays(rota:{starts_on:string;ends_on:string},first:string,last:string,nextMonth:string):{min:string;max:string;day:string;presets:[string,string][]}{
  const span=Math.round((Date.parse(last)-Date.parse(first))/864e5),min=rota.starts_on,max=addDays(rota.ends_on,-1-span);
  const fits=(d:string)=>d>=min&&d<=max&&d!==first;
  const presets=([['+1 day',addDays(first,1)],['+1 week',addDays(first,7)],['+2 weeks',addDays(first,14)],['Next month',nextMonth]] as [string,string][]).filter(([,d])=>fits(d));
  const day=[addDays(first,7),addDays(first,1),addDays(first,-1),max,min].find(fits)||'';
  return {min,max:max<min?min:max,day,presets};
}
export const addDays=(day:string,count:number)=>{const d=new Date(day+'T12:00:00Z');d.setUTCDate(d.getUTCDate()+count);return isoDay(d);};
/** A new grant for [from, until) (until exclusive; null: no end) against existing grants of the same role: 'covered' when
 *  one spans the whole period, 'overlap' when one meets part of it, '' when the dates are free. Revoked grants never count. */
export const grantOverlap=(grants:Row[],from:string,until:string|null):'covered'|'overlap'|''=>{const held=grants.filter(b=>!b.revoked);
  return held.some(b=>b.starts_on<=from&&(!b.ends_on||!!until&&b.ends_on>=until))?'covered'
    :held.some(b=>(!b.ends_on||from<b.ends_on)&&(!until||b.starts_on<until))?'overlap':'';};
/** Whether dated memberships [starts_on, ends_on) together cover the whole [start, end): adjacent and overlapping rows join,
 *  a gap does not. The server's catalogue.membership_covers (calendar confirmed_members, rotations), on ISO dates. */
export function membershipCovers(rows:{starts_on:string;ends_on:string}[],start:string,end:string):boolean{
  let covered=start;
  for(const r of [...rows].sort((a,b)=>a.starts_on.localeCompare(b.starts_on)||a.ends_on.localeCompare(b.ends_on))){
    if(r.starts_on>covered)break;
    if(r.ends_on>covered)covered=r.ends_on;}
  return covered>=end;
}
const monthNumber=(day:string)=>Number(day.slice(0,4))*12+Number(day.slice(5,7))-1;

/** Does this interval touch the local day, or any day through the optional inclusive last day? */
export function touchesDay(shift:Row,day:string,zone:string,through=day):boolean{
  // Convert end minus one millisecond so a midnight-exclusive end does not add a day.
  const first=toLocal(shift.start,zone).slice(0,10);
  const last=toLocal(new Date(Date.parse(shift.end)-1).toISOString(),zone).slice(0,10);
  return first<=through&&day<=last;
}

/** How much of the rota one view shows. Every layout pages through the rota in these steps. */
export type PlanRange='day'|'week'|'2weeks'|'month'|'rota';
/** How an empty range is named: "this month/week/day"; a multi-unit or custom range is "this period", the whole rota "this rota". */
export const rangeWords=(unit:string)=>['month','week','day'].includes(unit)?{where:`this ${unit}`,other:`another ${unit}`}
  :{where:unit==='rota'?'in this rota':'in this period',other:'another period'};
const UNIT:Record<PlanRange,string>={day:'day',week:'week','2weeks':'2 weeks',month:'month',rota:'rota'};

/** The days one page of a view covers, always trimmed to the rota (end date exclusive). Weeks start on the department's first weekday. */
export function calendarPeriod(workspace:Row,range:PlanRange,page:number,weekStart=6){
  const inRota=(day:string)=>day>=workspace.starts_on&&day<workspace.ends_on,unit=UNIT[range]||'week';
  const span=(start:string,length:number)=>Array.from({length},(_,index)=>addDays(start,index)).filter(inRota);
  if(range==='rota')return {page:0,has_previous:false,has_next:false,label:workspace.starts_on,days:span(workspace.starts_on,Math.max(1,Math.round((Date.parse(workspace.ends_on)-Date.parse(workspace.starts_on))/86400000))),unit};
  if(range==='month'){
    const max=monthNumber(lastIncludedDate(workspace.ends_on))-monthNumber(workspace.starts_on);
    const bounded=Math.min(max,Math.max(0,page));
    const first=new Date(workspace.starts_on.slice(0,7)+'-01T12:00:00Z');first.setUTCMonth(first.getUTCMonth()+bounded);
    const next=new Date(first);next.setUTCMonth(next.getUTCMonth()+1);
    return {page:bounded,has_previous:bounded>0,has_next:bounded<max,label:isoDay(first).slice(0,7),days:span(isoDay(first),Math.round((next.getTime()-first.getTime())/86400000)),unit};
  }
  const length=range==='day'?1:range==='2weeks'?14:7;
  // Days start on the rota's first day; weeks on the department's first weekday (Sunday here), trimmed to the rota.
  const lead=range==='day'?0:(new Date(workspace.starts_on+'T12:00:00Z').getUTCDay()-((weekStart+1)%7)+7)%7,aligned=addDays(workspace.starts_on,-lead);
  const max=Math.max(0,Math.ceil((Date.parse(workspace.ends_on)-Date.parse(aligned))/(length*86400000))-1);
  const bounded=Math.min(max,Math.max(0,page)),days=span(addDays(aligned,bounded*length),length);
  return {page:bounded,has_previous:bounded>0,has_next:bounded<max,label:days[0],days,unit};
}
/** The page of a range that shows a day, so switching Week → Month keeps the same dates in view. */
export function pageOf(workspace:Row,range:PlanRange,day:string,weekStart=6){
  for(let page=0;page<1000;page++){const p=calendarPeriod(workspace,range,page,weekStart);if(!p.has_next||(p.days.at(-1)||'')>=day)return p.page;}
  return 0;
}

export function filterShifts(shifts:PlannerSession[],catalogues:Catalogues,filters:PlannerViewDefinition){
  // Each record's name once per search, not a walk of its list per session and person.
  const names=new Map<string,Map<string,Row>>();
  const label=(kind:string,id:string)=>{let by=names.get(kind);if(!by){names.set(kind,by=new Map());for(const row of catalogues[kind]||[])if(!by.has(row.id))by.set(row.id,row);}return labelOf(by.get(id));};
  const search=(filters.search||'').toLocaleLowerCase();
  return shifts.filter(shift=>(!filters.location_id||shift.location_id===filters.location_id)
    &&(!filters.assignment_type_id||shift.assignment_type_id===filters.assignment_type_id)
    &&(!filters.person_id||shift.participants.some(p=>p.person_id===filters.person_id))
    &&(!search||[shift.type_snapshot.name,label('locations',shift.location_id),
      ...shift.service_ids.map((id:string)=>label('services',id)),
      ...shift.participants.map(p=>label('people',p.person_id))].join(' ').toLocaleLowerCase().includes(search)));
}

/** A session nobody works: closed by a coordinator (cancelled), or closed because every usual assignee of its recurring
 *  session is away for all of it (`closed`, derived by the server: packages/domain/recurrence.py series_state). */
export const isClosed=(s:Row)=>!!(s.cancelled||s.closed);
export {ABSENCE_CODES,assignedOn};
/** Live blocking conflicts belong to the duty. A supplemental leave read can confirm more about the viewer.
 *  When participants are present, ignore unassigned usual-team absence entries (those are shown separately via usualAbsenceWords). */
export const unavailableOnDuty=(s:Row)=>{
  const assigned=assignedOn(s),people=new Set<string>();
  for(const c of (s.double_booking_conflicts||[]) as Row[])if(ABSENCE_CODES.includes(String(c.code))&&(!assigned||assigned.has(String(c.person_id))))people.add(String(c.person_id));
  return people;};
/** Published attendance follows current duty conflicts and reports. A draft also uses its checked findings. */
export const absentFrom=(s:Row,status:string,findings:readonly object[]=[])=>{
  const assigned=assignedOn(s),onDuty=(pid:unknown)=>!assigned||assigned.has(String(pid));
  const out=unavailableOnDuty(s);
  if(status!=='published'&&!s.context){
    for(const f of findings as Row[])if(ABSENCE_CODES.includes(String(f.code))&&f.shift_id===s.id&&onDuty(f.person_id))out.add(String(f.person_id));
  }
  for(const r of (s.absence_reports||[]) as Row[])if(onDuty(r.person_id))out.add(String(r.person_id));
  return out;};
/** Who on a session is away (absentFrom), for a view that draws no struck-through name: how many, who in words, and how
 *  many of them no finding names. The server sends absences with every read and save, so this never waits for a check. */
export function awayOn(s:Row,status:string,findings:readonly Row[],name:(id:string)=>string,except?:string|null):{count:number;short:string;words:string;unsaid:number}|null{
  const ids=isClosed(s)?[]:[...absentFrom(s,status,findings)].filter(id=>id!==except);if(!ids.length)return null;
  const said=new Set(findings.filter(f=>ABSENCE_CODES.includes(String(f.code))).map(f=>String(f.person_id)));
  return {count:ids.length,short:`${ids.length} away`,words:`${ids.map(name).join(', ')} away`,unsaid:ids.filter(id=>!said.has(id)).length};}
/** A person's error findings that keep them from filling a place (packages/domain/validation.py rule_coverage_people),
 *  beside the absences absentFrom reads; and how paper says it, without the reason: beside their name on a draft, as a number
 *  beside the count on published paper, which may hang on a wall. */
export const NO_PLACE_CODES:ReadonlySet<string>=new Set(['NOT_ELIGIBLE','RESTRICTION']);
/** Assigned and not there, beside a name on paper. */
export const ABSENT_WORD='absent';
export const UNCOUNTED='not counted',OVER_KEY='More people than needed: 5 for 2 places',
  UNCOUNTED_KEY='On duty without filling a place',NC={kind:'mark',key:'nc',short:'NC',label:'Not counted: does not fill a place',colour:'slate',on:true,order:5} as const;
export type AwayPerson={person_id:string;code?:string;codes?:string[];fully_unavailable?:boolean;leave?:Pick<WhyLeave,'type'>|null};
/** Why a usual person is away, as this reader may see it: "On rotation", the leave type the server disclosed
 *  (`leave`, as the department's leave display allows), or "Away". One wording for the rota and Close sessions.
 *  Capitalised only where it starts a line or label; `inLine` (after a name or a separator) keeps it lower case. */
export const awayReason=(r:AwayPerson,inLine=false)=>{
  const codes=r.codes||[r.code];
  const words=codes.length>1?'Away':codes[0]==='EXTERNAL_ROTATION'?'On rotation':r.leave?.type||'Away';
  return inLine?words.charAt(0).toLowerCase()+words.slice(1):words;};
/** A neutral, permission-scoped fact about the usual team. The server filters these rows for each reader, so the
 * planner never reconstructs a template or infers absence from who happens to be assigned. */
export function usualAbsenceWords(s:Row):string{
  const rows=(s.usual_assignee_unavailability||[]) as AwayPerson[];
  if(!rows.length)return '';
  const partial=rows.filter(r=>r.fully_unavailable===false).length,full=rows.length-partial;
  const words:string[]=[];
  if(full)words.push(`${full} usual team member${full===1?'':'s'} away`);
  if(partial)words.push(`${partial} usual team member${partial===1?'':'s'} away for part of this session`);
  return words.join(' · ');
}
const CLOSURE_SOURCE_LABELS:Record<string,[string,string]>={
  availability:['absence','absences'],
  rotation:['rotation','rotations'],
  event:['event','events'],
};
/** Plain-language provenance for automatic absence closures (never discloses private absence reasons). */
export function closureProvenance(s:Row):string{
  const sources=Array.isArray(s.closure_source_absences)?(s.closure_source_absences as Row[]):[];
  const parts:string[]=[];
  if(s.auto_closed)parts.push('Closed automatically by absence policy');
  if(sources.length){
    const counts=new Map<string,number>();
    for(const item of sources){
      const k=String(item?.source_kind||'availability');
      counts.set(k,(counts.get(k)||0)+1);
    }
    const kinds=[...counts.entries()].map(([k,n])=>{
      const [one,many]=CLOSURE_SOURCE_LABELS[k]||[k.replaceAll('_',' '),k.replaceAll('_',' ')+'s'];
      return `${n} ${n===1?one:many}`;
    });
    parts.push(`Source: ${kinds.join(', ')}`);
  }
  return parts.join(' · ');
}
/** Why a session is closed, in words ("Closed: every usual assignee is away · Dr A (on rotation)"); '' when open. */
export function closureText(s:Row,name:(id:string)=>string):string{
  const provenance=closureProvenance(s);
  if(s.cancelled){
    const base=s.cancellation_reason||'Closed';
    if(!provenance)return base;
    if(!s.cancellation_reason&&s.auto_closed)return provenance;
    return [base,provenance].filter(Boolean).join(' · ');
  }
  if(!s.closed)return '';
  const away=((s.usual_assignee_unavailability||[]) as AwayPerson[]).map(r=>`${name(r.person_id)} (${awayReason(r,true)})`);
  const base='Closed: every usual assignee is away'+(away.length?' · '+away.join(', '):'');
  return [base,provenance].filter(Boolean).join(' · ');
}

export type CoverageLabel='Covered'|'Mandatory headcount gap'|'Mandatory qualification gap'|'Advisory gap'|'Unknown';
export type CoverageProjection={labels:CoverageLabel[];headcount:number;qualification:number;advisory:boolean;known:boolean};
const COVERAGE_CODES=new Set(['COVERAGE_GAP','SCOPED_COVERAGE_GAP','CAPABILITY_GAP','DISTINCT_PERSON_GAP','SUPERVISION_GAP','SUPERVISION_LEVEL','LEAD_GAP','LEAD_NOT_QUALIFIED','OPEN_EXTRA_COVER','COVERAGE_TARGET']);
/** Whether a finding says a session is short of someone. */
export const isCoverCode=(code:unknown)=>COVERAGE_CODES.has(String(code));
const QUALIFICATION_CODES=new Set(['CAPABILITY_GAP','DISTINCT_PERSON_GAP','SUPERVISION_GAP','SUPERVISION_LEVEL','LEAD_GAP','LEAD_NOT_QUALIFIED']);
/** Findings that explicitly apply to a session, including an authorised shared-pool scope. */
export const findingAppliesTo=(f:Row,shiftId:string)=>f.shift_id===shiftId
  ||(Array.isArray(f.detail?.affected_shift_ids)&&f.detail.affected_shift_ids.map(String).includes(String(shiftId)));
/** Whether a day lies outside the draft shown, where only what is published can be. */
export const outsideDraft=(d:Pick<WorkspaceData,'context'|'workspace'>,day:string)=>!!d.context&&(day<String(d.workspace.starts_on)||day>=String(d.workspace.ends_on));
/** Whether a publication covers such a day. Every layout asks this before it calls a day published: the others belong to no rota. */
export const publishedOn=(d:Pick<WorkspaceData,'context'|'workspace'|'published'>,day:string)=>outsideDraft(d,day)&&(d.published||[]).some(([from,until])=>day>=from&&day<until);
/** What a day outside the draft is, in words ('' inside it). */
export const outsideWords=(d:Pick<WorkspaceData,'context'|'workspace'|'published'>,day:string)=>publishedOn(d,day)?'published, read-only':outsideDraft(d,day)?'outside this rota':'';
type Checked={id?:unknown;status?:unknown;validation?:unknown}|null|undefined;
let endedCheck:(rota:string)=>boolean=()=>false;
/** The page says here whether the new check of a rota ended without a result (it failed, was cancelled or never began). */
export const setCheckEnded=(ended:(rota:string)=>boolean)=>{endedCheck=ended;};
/** Whether the new check of a rota ended without a result. */
export const checkOver=(rota:unknown)=>endedCheck(String(rota));
type Held={ended:boolean;old:ReadonlySet<string>;findings:Row[];coverage:Row[]};
const heldChecks=new WeakMap<object,Held>(),NO_CHECK:Held={ended:false,old:new Set(),findings:[],coverage:[]};
const placesOpen=(r:Row)=>r.places_open??Math.max(0,(r.required??Number(r.status==='gap'))-(r.available_eligible??0));
/** The one rule for a session changed since the rota's last check. While the new check runs, nothing of the old result:
 *  no finding, and of its places only those still open after the change, where the server counted them anew
 *  (`counted_shift_ids`). When the check ended without an answer, what was wrong shows again, never what was fine. */
function heldCheck(w:Checked):Held{
  const v=w?.validation as Row|null|undefined;if(!v)return NO_CHECK;
  const ids=(v.stale_shift_ids||[]) as unknown[],ended=!!ids.length&&checkOver(w!.id),kept=heldChecks.get(v);if(kept?.ended===ended)return kept;
  const old=new Set(ids.map(String)),counted=new Set(((v.counted_shift_ids||[]) as unknown[]).map(String)),waits=(id:unknown)=>old.has(String(id));
  const without=(f:Row):Row[]=>{const shared=f.detail?.affected_shift_ids;if(f.shift_id&&waits(f.shift_id))return [];
    if(!Array.isArray(shared)||!shared.some(waits))return [f];
    const left=shared.filter(id=>!waits(id));return left.length||f.shift_id?[{...f,detail:{...f.detail,affected_shift_ids:left}}]:[];};
  const all=(v.findings||[]) as Row[],rows=(v.coverage||[]) as Row[];
  const is:Held={ended,old,findings:old.size&&!ended?all.flatMap(without):all,
    coverage:old.size?rows.filter(r=>!waits(r.shift_id)||(ended?r.status==='gap'||placesOpen(r)>0:counted.has(String(r.shift_id))&&placesOpen(r)>0)):rows};
  heldChecks.set(v,is);return is;}
/** The sessions changed since the rota's last check, whose new check has not answered: they never look checked. Every
 *  layout, count, panel and file reads a check through this, `findingsNow` and `coverageNow` (or planner_week.ts coverOf),
 *  and marks these sessions (planner_week.ts waitMark), so none shows an old result as if it still held. */
export const outOfDate=(w:Checked)=>heldCheck(w).old;
/** Whether a check has read this whole rota: the one question every count, bar and filter asks before it says that anything
 *  is fine. An empty check is none, and so is what one edit stores on a rota nobody checked: it knows the sessions that
 *  edit met, and carries the empty fingerprint of the whole check that never was (planning.py defer_complete_check). */
export const hasCheck=(w:Checked)=>{const v=w?.validation as Row|null|undefined;return !!v&&Object.keys(v).length>0&&!(v.scope==='command_changes'&&v.fingerprint==='');};
/** Whether a sheet may count places filled from this check: it leaves the screen, so one session changed since is enough
 *  to print none. What is open, and who is away, it says all the same. `fresh` is the page's rule_check_api.ts checkHolds. */
export const paperCounts=(w:Checked,fresh?:boolean)=>hasCheck(w)&&fresh!==false&&!outOfDate(w).size;
/** A rota no check has read: nothing is known of its sessions. */
export const neverChecked=(w:Checked)=>!!w&&!hasCheck(w)&&w.status!=='published';
/** Whether a filter on what a check says keeps this session unread: it waits for its check, so it may be any of them. */
export const waitsForCheck=(w:Checked,s:Row)=>!isClosed(s)&&(neverChecked(w)&&!s.context||heldCheck(w).old.has(String(s.id)));
/** What the last check found that may be shown now (heldCheck). */
export const findingsNow=(w:Checked)=>heldCheck(w).findings;
/** The coverage rows that may be shown now (heldCheck). */
export const coverageNow=(w:Checked)=>heldCheck(w).coverage;
const rowsBySession=new WeakMap<object,Map<string,Row[]>>();
/** One session's coverage rows that may be shown now, looked up: a layout asks for every cell. */
export function coverageRowsOf(w:Checked,id:unknown):readonly Row[]{
  const rows=coverageNow(w);let by=rowsBySession.get(rows);
  if(!by){rowsBySession.set(rows,by=new Map());for(const r of rows){const k=String(r.shift_id),l=by.get(k);if(l)l.push(r);else by.set(k,[r]);}}
  return by.get(String(id))||[];}
export const checkWords=(w:Checked)=>heldCheck(w).ended?'Not checked since the last change':'Checking';
export const waitSays=(w:Checked,n=1)=>n>1?`${checkWords(w)}: ${n} sessions`:checkWords(w);
/** One session's coverage projection. Interval deficits use peaks, never sums. `current` is false while the stored check is
 * stale. Explicit findings remain visible in that case, while an otherwise unproven session is Unknown. */
export function coverageProjection(rows:readonly Row[],findings:readonly Row[],current=true):CoverageProjection{
  const expanded:Row[]=[];
  const collect=(items:readonly Row[])=>{
    for(const f of items){
      if(!f||typeof f!=='object')continue;
      expanded.push(f);
      const derived=f.detail?.derived_findings;
      if(Array.isArray(derived))collect(derived as Row[]);
    }
  };
  collect(findings);
  const relevant=expanded.filter(f=>COVERAGE_CODES.has(String(f.code)));
  let headcount=0,qualification=0,advisory=false,known=false;
  for(const r of rows){
    const status=String(r.status||''),required=Math.max(0,Number(r.required)||0),available=Math.max(0,Number(r.available_eligible)||0);
    const head=Math.max(0,required-available),open=Math.max(0,Number(r.places_open)||0);
    if(status==='gap'){
      known=true;headcount=Math.max(headcount,head);
      if(!head&&open===0)qualification=Math.max(qualification,1);
      else qualification=Math.max(qualification,Math.max(0,open-head));
    }else if(status==='covered'||status==='not_staffed')known=true;
  }
  for(const f of relevant){
    const sev=String(f.severity),d=(f.detail||{}) as Row,required=Math.max(0,Number(d.required)||0),available=Math.max(0,Number(d.available)||0),gap=Math.max(0,required-available),code=String(f.code);
    if(sev==='error'){
      known=true;
      if(QUALIFICATION_CODES.has(code)||(code==='SCOPED_COVERAGE_GAP'&&d.supervisor_shortfalls))qualification=Math.max(qualification,gap||1);
      else headcount=Math.max(headcount,gap||1);
    }else if(sev==='warning'){advisory=true;known=true;}
  }
  // A validation object without an applicable coverage row or finding does not prove this session covered.
  // This happens for filtered or partial payloads, so keep the state Unknown even when the rest of the rota is current.
  if((!current&&!headcount&&!qualification&&!advisory)||!known)return {labels:['Unknown'],headcount,qualification,advisory,known:false};
  const labels:CoverageLabel[]=[];
  if(headcount)labels.push('Mandatory headcount gap');
  if(qualification)labels.push('Mandatory qualification gap');
  if(advisory)labels.push('Advisory gap');
  if(!labels.length)labels.push('Covered');
  return {labels,headcount,qualification,advisory,known:true};
}
/** The short words for a gap, the same in a Week cell and a Coverage cell. */
export const GAP_WORDS:Partial<Record<CoverageLabel,string>>={'Mandatory headcount gap':'Short of people','Mandatory qualification gap':'Role gap','Advisory gap':'Advisory gap'};
export const coverageText=(projection:CoverageProjection)=>projection.labels.join(' | ');
/** What someone who may not read the team's checks sees of a duty of theirs: only the cover the server sends them (its
 *  rows, never its rule findings, which it withholds). It speaks of places only. A gap with every place filled comes from a
 *  rule or from someone else on the duty, which is not theirs to read: Unknown, as while the cover is missing or not current. */
export function ownDutyCoverage(rows:readonly Row[],current:boolean):string{
  const c=coverageProjection(rows,[],current),open=Math.max(c.headcount,...rows.map(r=>Math.max(0,Number(r.places_open)||0)));
  if(!current||!c.known||!open&&c.qualification)return 'Unknown';
  return open?`${open} place${open===1?'':'s'} open`:'Covered';
}
/** What a Coverage cell leads with. A gap says it in words ("1 open", "Role gap", "Advisory gap"); a covered cell and one
 *  whose check is not current say nothing beyond their count (`lead` ''), so the gaps are what stands out. The full words
 *  stay in the cell's accessible name and tip. `gaps`: its sessions short of people or of a role. */
export type CoverageCell={kind:'covered'|'unchecked'|'short'|'role'|'advisory'|'over';lead:string;note:string};
export function coverageCell(t:Pick<StaffingTally,'open'|'over'>,labels:readonly string[],gaps:number,checked=true):CoverageCell{
  const role=labels.includes('Mandatory qualification gap')?'Role gap':'',advisory=labels.includes('Advisory gap')?'Advisory gap':'';
  const note=(...words:string[])=>words.filter(Boolean).join(' · '),open=t.open||(checked?0:gaps);
  if(open)return {kind:'short',lead:`${open} open`,note:note(role,advisory)};
  if(gaps||role)return {kind:'role',lead:'Role gap',note:advisory};
  if(advisory)return {kind:'advisory',lead:advisory,note:t.over?'Overfilled':''};
  if(t.over)return {kind:'over',lead:'Overfilled',note:''};
  return {kind:checked&&labels.includes('Covered')&&!labels.includes('Unknown')?'covered':'unchecked',lead:'',note:''};
}
/** Whether a session of this duty type needs a clinic: the server's rule (planning.py SERVICE_REQUIRED, a staffed duty),
 *  read from the type's definition (TypeDefinition.purpose, "staffed" when unset, as before a type is chosen). */
export const needsClinic=(type:Row|null|undefined)=>(type?.definition?.purpose||'staffed')==='staffed';

export type StaffingSlot={required:number;available:number;open?:number;/** Its check is out of date (outOfDate), and its new check ended without an answer. */old?:boolean;ended?:boolean};
export type StaffingTally={have:number;need:number;filled:number;open:number;short:boolean;over:boolean;pct:number;/** Sessions whose check is out of date, and whether their new check ended without an answer. */old:number;ended:boolean};
/** What a session with its headcount met still lacks (planner_week.ts roleGap), in the words of every view and sheet. */
export const ROLE_GAP_WORDS={lead:'Needs a team lead',role:'Needs a skill or supervisor'} as const;
export type RoleGap=keyof typeof ROLE_GAP_WORDS;
/** Totals staffing across sessions: `have` is the uncapped count of assigned/available people (so 7 on a session
 *  needing 2 reads 7/2), while `filled` and `open` keep per-session shortfalls intact so an overfilled session never
 *  hides an underfilled one on the same day. `pct` is clamped to [0, 100] so progress bars never overflow. */
export function staffingTally(items:readonly (StaffingSlot|undefined)[],sessions=items.length):StaffingTally{
  let have=0,need=0,filled=0,open=0,old=0,ended=false;
  for(const c of items){
    if(!c)continue;
    if(c.old){old++;ended||=!!c.ended;}
    const req=Math.max(0,Number.isFinite(c.required)?c.required:0);
    const avail=Math.max(0,Number.isFinite(c.available)?c.available:0);
    const itemOpen=c.open!=null?Math.max(0,c.open,req-avail):Math.max(0,req-avail);
    have+=avail;need+=req;open+=itemOpen;
    filled+=Math.max(0,Math.min(req,avail,req-itemOpen));
  }
  const short=open>0||filled<need,over=need>0&&have>need;
  const pct=need?Math.min(100,Math.max(0,Math.round(filled/need*100))):sessions&&!old?100:0;
  return {have,need,filled,open,short,over,pct,old,ended};
}
/** Every session that needs somebody waits for its check: "0/0" would read as nobody needed. The clock beside it says why. */
const uncounted=(t:{need:number;old?:number})=>!t.need&&!!t.old;
/** Places filled of those needed, as a number; '' while none can be counted. */
export const placesNumber=(t:Pick<StaffingTally,'have'|'need'|'old'>)=>uncounted(t)?'':`${t.have}/${t.need}`;
/** Plain staffing description shared by day headers, counts cells, Coverage and live updates. */
export const staffingWords=(t:Pick<StaffingTally,'have'|'need'|'open'|'short'|'over'>&{old?:number;ended?:boolean},sep=' · ')=>
  uncounted(t)?waitingWords(t.old!,t.ended):`${t.have} of ${t.need} places filled${t.short&&t.over?`${sep}${t.open} ${t.open===1?'open place':'open places'}`:!t.short&&t.over?`${sep}overfilled`:''}${t.old?sep+waitingWords(t.old,t.ended):''}`;
/** What a total leaves out, said after it: "12 open · 2 being checked". */
export const waitingWords=(n:number,ended=false)=>`${n} ${ended?'not checked':'being checked'}`;
