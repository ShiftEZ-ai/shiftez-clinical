import type {Row,WorkspaceData} from './types.js';
import {SCHEDULE_DETAIL_FIELDS,type LiveChange,type LiveScope,type ScheduleParticipant,type ScheduleSession} from './generated.js';

function withoutDetail(row:Row,fields:readonly string[]):Row{
  const kept={...row};
  for(const key of fields)delete kept[key];
  return kept;
}
const scheduleParticipant=(row:Row)=>withoutDetail(row,SCHEDULE_DETAIL_FIELDS.participant) as unknown as ScheduleParticipant;
export const scheduleSession=(row:Row):ScheduleSession=>({
  ...withoutDetail(row,SCHEDULE_DETAIL_FIELDS.session),participants:(row.participants||[]).map(scheduleParticipant),
}) as ScheduleSession;
const scheduleCoverage=(rows:Row[])=>rows.map(row=>withoutDetail(row,SCHEDULE_DETAIL_FIELDS.coverage));


/** Another person's edit carried on a workspace pulse change (PERF remote-watcher 1f08c8059): the same compact fields
 *  as the edit's own reply, so it is applied through the same path (applyEditDelta via app.ts patchDraft, which needs the
 *  held draft at the delta's base revision). Without its scoped findings and coverage it is partial: null, read whole. */
export function remoteEdit(c:LiveChange):Row|null{
  const x=c as unknown as Row,d=x.delta as EditDelta|undefined;
  return c.scope==='workspace'&&!!c.id&&d&&x.workspace&&x.health&&Array.isArray(d.findings?.items)&&Array.isArray(d.coverage?.items)?x:null;
}

/** A pulse's changes with this page's own rota check taken out (PERF slice c: the worker names the check's job on its
 *  workspace change, and settle applies that job's delta). `own` says whether a change is that check landing. `skip`:
 *  the check was all the pulse said and nobody's activity moved, so nothing is read; otherwise the remaining changes
 *  (someone's edit to the same rota among them) are handled as usual. */
export function withoutOwnCheck(changes:LiveChange[]|null,own:(c:LiveChange)=>boolean,moved:boolean):{changes:LiveChange[]|null;skip:boolean}{
  if(!changes)return {changes,skip:false};
  const rest=changes.filter(c=>!own(c));
  return {changes:rest,skip:rest.length<changes.length&&!rest.length&&!moved};
}

/** Whether a live pulse touches any catalogue list scope (`listScopes`) outside this tab's own writes (or an
 *  unspecified activity move where anything may have changed). Used to mark held catalogues stale when the open page
 *  does not reload them immediately. */
export function hasListChange(
  changes:readonly LiveChange[]|null,
  own:(c:LiveChange)=>boolean,
  listScopes:readonly LiveScope[],
  moved:boolean,
):boolean{
  if(!changes)return moved;
  return changes.some(c=>!own(c)&&listScopes.includes(c.scope));
}

/** Catalogue keys (`<kind>:<id>`) referenced by schedule shifts that are absent from `catalogues` and not already
 *  recorded in `checked` as absent or inaccessible for this session. */
export function missingCatalogueRefs(
  shifts:readonly Pick<ScheduleSession,'service_ids'|'location_id'|'assignment_type_id'|'participants'>[],
  catalogues:Partial<Record<'services'|'locations'|'assignment_types'|'people',readonly {id:string}[]>>,
  checked?:ReadonlySet<string>,
):string[]{
  if(!shifts.length)return [];
  const have=(kind:'services'|'locations'|'assignment_types'|'people')=>new Set((catalogues[kind]||[]).map(r=>r.id));
  const services=have('services'),locations=have('locations'),types=have('assignment_types'),people=have('people');
  const missing=new Set<string>();
  const need=(kind:string,id:string|null|undefined,known:Set<string>)=>{
    if(!id||known.has(id))return;
    const key=`${kind}:${id}`;
    if(!checked?.has(key))missing.add(key);
  };
  for(const s of shifts){
    need('locations',s.location_id,locations);
    need('assignment_types',s.assignment_type_id,types);
    for(const sid of s.service_ids||[])need('services',sid,services);
    for(const p of s.participants||[]){
      need('people',p.person_id,people);
      need('people',p.supervisor_person_id,people);
    }
  }
  return [...missing];
}

/** A draft edit's delta (edit, Undo and Redo replies: build/handoff/EDIT-DELTA.md): what changed from `base_revision`
 * to `revision`. Findings and coverage are replaced inside their scope, never merged by guess. */
export interface EditDelta {
  base_revision:number;revision:number;stale?:boolean;
  shifts?:Row[];removed_shift_ids?:string[];
  assignments?:Row[];removed_assignment_ids?:string[];
  findings?:{shift_ids?:string[];person_ids?:string[];items:Row[]};
  coverage?:{shift_ids?:string[];person_ids?:string[];items:Row[]};
  current_fingerprint?:string;current_input_revision?:number;current_availability_revision?:number;
}

export interface CompleteCheckDelta {
  kind:'complete_check';workspace_id:string;revision:number;stale?:boolean;partial?:boolean;
  current_fingerprint?:string;validation:Row;health?:WorkspaceData['health']|null;
}

function compareCheckedAt(a:unknown,b:unknown):number{
  if(!a&&!b)return 0;
  if(!a)return -1;
  if(!b)return 1;
  const sa=String(a),sb=String(b),ta=Date.parse(sa),tb=Date.parse(sb);
  if(Number.isFinite(ta)&&Number.isFinite(tb)&&ta!==tb)return ta-tb;
  return sa<sb?-1:sa>sb?1:0;
}

/** Chooses the newer full draft copy when an earlier whole-rota read resolves after an edit or completed check. */
export function keepNewerDraft(held:WorkspaceData|undefined,incoming:WorkspaceData):WorkspaceData{
  if(!held||held.partial||String(held.workspace.id)!==String(incoming.workspace.id))return incoming;
  const heldRev=Number(held.workspace.revision),nextRev=Number(incoming.workspace.revision);
  if(heldRev>nextRev)return held;
  if(nextRev>heldRev)return incoming;
  const heldInputs=Number(held.current_input_revision??0),nextInputs=Number(incoming.current_input_revision??0);
  const heldAvail=Number(held.current_availability_revision??0),nextAvail=Number(incoming.current_availability_revision??0);
  if(nextInputs>heldInputs||nextAvail>heldAvail)return incoming;
  if(heldInputs>nextInputs||heldAvail>nextAvail)return held;
  if(held.current_fingerprint!==incoming.current_fingerprint)return incoming;
  const heldV=held.workspace.validation,nextV=incoming.workspace.validation;
  const heldCurrent=held.workspace.validation_current===true&&heldV?.scope!=='command_changes';
  const nextCurrent=incoming.workspace.validation_current===true&&nextV?.scope!=='command_changes';
  if(heldCurrent&&!nextCurrent)return held;
  if(nextCurrent&&!heldCurrent)return incoming;
  return compareCheckedAt(heldV?.evaluated_at,nextV?.evaluated_at)>0?held:incoming;
}

/** Applies a terminal complete-check envelope to the held full rota. A partial,
 * stale or missing envelope must use the authoritative workspace read. */
export function applyCheckDelta(held:WorkspaceData|undefined,reply:Row|null|undefined):WorkspaceData|null{
  const d=reply?.delta as CompleteCheckDelta|undefined;
  if(!held||held.partial||!d||d.kind!=='complete_check'||d.stale!==false||d.partial||!d.validation||!d.health?.summary
    ||String(d.workspace_id)!==String(held.workspace.id)||Number(d.revision)!==Number(held.workspace.revision)
    ||!Array.isArray(d.validation.findings)||!Array.isArray(d.validation.coverage))return null;
  const previous=held.workspace.validation,fingerprint=d.current_fingerprint??d.validation.fingerprint;
  if(!fingerprint||fingerprint!==held.current_fingerprint||d.validation.fingerprint!==fingerprint
    ||previous?.evaluated_at&&(!d.validation.evaluated_at||compareCheckedAt(d.validation.evaluated_at,previous.evaluated_at)<0))return null;
  const validation={...withoutDetail(d.validation,SCHEDULE_DETAIL_FIELDS.check),coverage:scheduleCoverage(d.validation.coverage)};
  return {...held,workspace:{...held.workspace,validation,validation_current:true},health:d.health};
}

/** The draft as the server now has it, from the copy held and the reply's delta; null when it cannot be applied exactly
 *  (no delta, stale, a different revision, only a window held, no current fingerprint): the caller reads the rota whole. */
export function applyEditDelta(held:WorkspaceData|undefined,reply:Row|null|undefined):WorkspaceData|null{
  const d=reply?.delta as EditDelta|undefined,w=reply?.workspace as Row|undefined;
  // An amendment's change list (change_diff) is the server's to recompute: read it whole.
  if(!held||held.partial||held.workspace.base_publication_id||!d||d.stale||!w||!d.current_fingerprint)return null;
  if(Number(held.workspace.revision)!==Number(d.base_revision)||Number(w.revision)!==Number(d.revision))return null;
  const gone=new Set(d.removed_shift_ids||[]),byId=new Map<string,ScheduleSession>();
  for(const s of held.shifts)if(!gone.has(String(s.id)))byId.set(String(s.id),s);
  for(const s of d.shifts||[])byId.set(String(s.id),scheduleSession(s));
  // Assignments on their own: each lands in its session (by shift_id); a session not held means the copy is incomplete.
  const leaving=new Set(d.removed_assignment_ids||[]);
  const joining=new Map<string,ScheduleParticipant[]>();for(const a of d.assignments||[]){const k=String(a.shift_id);joining.set(k,[...(joining.get(k)||[]),scheduleParticipant(a)]);}
  for(const k of joining.keys())if(!byId.has(k))return null;
  // A session sent whole is taken as it is: assignment patches for it are not applied on top (EDIT-DELTA.md).
  const whole=new Set((d.shifts||[]).map(s=>String(s.id)));
  if(leaving.size||joining.size)for(const [id,s] of byId){if(whole.has(id))continue;
    const add=joining.get(id),drop=(s.participants||[]).some(p=>leaving.has(String(p.id)));if(!add&&!drop)continue;
    const ids=new Set((add||[]).map(a=>String(a.id)));
    byId.set(id,{...s,participants:[...(s.participants||[]).filter(p=>!leaving.has(String(p.id))&&!ids.has(String(p.id))),...(add||[])]});
  }
  // The server's order (snapshots.workspace_shifts): start, then id.
  const shifts=[...byId.values()].sort((a,b)=>String(a.start).localeCompare(String(b.start))||String(a.id).localeCompare(String(b.id)));
  const old=held.workspace.validation||{};
  const replaced=(held:Row[]|undefined,part:{shift_ids?:string[];person_ids?:string[];items:Row[]}|undefined,findings=false)=>{
    if(!part)return held;
    const shifts=new Set(part.shift_ids||[]),people=new Set(part.person_ids||[]);
    const inScope=(row:Row)=>shifts.has(String(row.shift_id))||!!row.person_id&&people.has(String(row.person_id))
      ||findings&&Array.isArray(row.detail?.affected_shift_ids)&&row.detail.affected_shift_ids.some((id:unknown)=>shifts.has(String(id)));
    return [...(held||[]).filter(row=>!inScope(row)),...part.items];
  };
  const findings=replaced(old.findings,d.findings,true),coverage=replaced(old.coverage,d.coverage&&{...d.coverage,items:scheduleCoverage(d.coverage.items)});
  // The reply's workspace carries the check as a summary (counts, fingerprint); the held findings and coverage, patched, stay.
  // (serialization.compact_reply puts it on the workspace, or beside it as `validation`).
  // Provisional check fields belong only to the reply that carries them, never inherited from an earlier provisional check.
  const summary=(w.validation||reply!.validation||{}) as Row;
  const {scope:_scope,stale_since:_staleSince,stale_shift_ids:_staleShifts,...base}=old;
  const validation={...base,...withoutDetail(summary,SCHEDULE_DETAIL_FIELDS.check),findings,coverage};
  const hasCurrent=summary.scope==='command_changes'||typeof w.validation_current==='boolean'||typeof held.workspace.validation_current==='boolean';
  const current=summary.scope==='command_changes'?false
    :typeof w.validation_current==='boolean'?w.validation_current
    :Boolean(summary.fingerprint&&summary.fingerprint===d.current_fingerprint&&!summary.scope);
  return {...held,workspace:{...held.workspace,...w,validation,...(hasCurrent?{validation_current:current}:{})},health:reply?.health,shifts,current_fingerprint:d.current_fingerprint,
    current_input_revision:d.current_input_revision??held.current_input_revision,current_availability_revision:d.current_availability_revision??held.current_availability_revision};
}

/** A decision advances only the copies at its base revision. Missing detail or a missed edit needs a fresh read. */
export function applyDecision(held:WorkspaceData|undefined,row:Row|undefined,window:WorkspaceData|undefined,reply:Row,known=0){
  const w=reply.workspace, detail=reply.approval_detail, progress=reply.review_progress;
  const revision=w.revision, base=reply.approval_base_revision;
  const latest=Math.max(known,held?.workspace.revision??0,row?.revision??0,window?.workspace.revision??0);
  if(latest>revision)return {
    draft:held?.workspace.revision===latest?held:undefined,
    row:row?.revision===latest?row:undefined,
    window:window?.workspace.revision===latest?window:undefined,
  };
  if(reply.publication_id||!['submitted','approved'].includes(w.status))return null;
  const follows=(prior:Row)=>prior.id===w.id&&prior.revision===base&&revision===base+1&&prior.content_revision===w.content_revision;
  const fields=detail?.workspace;
  let draft=held;
  if(held&&held.workspace.revision<revision){
    draft=undefined;
    if(!held.partial&&follows(held.workspace)&&fields&&progress&&held.current_fingerprint===detail.current_fingerprint){
      const {validation,validation_current,review_items,approvals,current_fingerprint,current_input_revision,
        current_availability_revision}=detail;
      draft={...held,workspace:{...held.workspace,...fields,review_snapshot:detail.review_snapshot,validation,validation_current},review_progress:progress,
        approvals,review_items,current_fingerprint,current_input_revision,current_availability_revision,
        ...(detail.planning_context?{planning_context:detail.planning_context,linked_summary:detail.linked_summary}:{})};
    }
  }
  const nextRow=!row||row.revision>=revision?row:follows(row)&&fields
    ?{...row,...fields,health:detail.health}:undefined;
  return {draft,row:nextRow,window:window&&window.workspace.revision>=revision?window:undefined};
}
