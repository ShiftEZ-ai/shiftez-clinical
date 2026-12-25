import {formButton,aOrAn,el,button,icon,badge,plural,bidi,isolate,NamedError,formatDate,formatDay,formatTime,departmentTimeZone,formDialog,field,area,type Child,needText,needCount,needRow,legend,disabledWhy,helpButton,unavailableNote,type Tone} from './dom.js';
import {fixRow,mustWords,type FixCause,type FixSummary,type FixHooks} from './fix_list.js';
import {issueList,type Issue} from './issue_marker.js';
import {issueKey} from './findings.js';
import {command,applyWrote,get,readOutcome,sessionChanged,type ReadOutcome} from './api.js';
import {relaxSeed as readRelax,previewAdjustment,applyAdjustment,type Adjustment,type RankedFit} from './rule_check_api.js';
import {GENERATION_STAGE_LABELS,GENERATION_STOP_REASONS,type AllocationQualityReceipt,type DecisionSkippedPerson,type GenerationOutcome as Outcome,type GenerationSummary,type LeadSelectedPerson,type RotationSelectedPerson} from './generated.js';
import {jobStop} from './job_stops.js';
import {shownScore,scoreDelta} from './score.js';
import {currency} from './planning_context.js';
import {limitWords} from './setup_guide.js';
import type {Row} from './types.js';

/** A finished auto-schedule run, said as the Fix list says a rota (mockups A3/A4, owner decisions D1, D3, D9):
 *  better or worse in must-fix causes, the open places and the score change, what is still to fix, a proven clash of
 *  two rules with the governed choices, and a proposal the rota changed under. The run's facts are read in ONE place
 *  (runFacts); everything else draws them. */

/** The result fields this view reads, from the parallel backend contracts:
 *  - maintenance: `fix_list_before`, `fix_list_after` (full Fix lists), `open_places_before/after`, `score_delta` (uncapped)
 *    and `changes_by_cause`. Until a result carries them, `before`/`after` are null and the panel keeps its earlier
 *    layout (app.ts proposalSummary; shortcut: delete that layout once every stored result has a Fix list).
 *  - maintenance: `result.conflict` (SolverConflictExplanation: strict_status, explanation_status, proven, message, causes[]
 *    {requirements, evidence {required_places, maximum_possible, complete, message}, decisions[] {kind:
 *    open_rule|propose_cap_change|review_eligibility, rule_id, line, person_ids, session_ids, starts_on, ends_on}}).
 *  - maintenance: `job.currency` (current | revalidation_required | unknown), `job.reconciliation` (status ready | partial |
 *    content_conflict | unresolved | applied | revalidation_required | allocation_quality_held, addition_indexes, removal_indexes,
 *    conflicting_placements, conflicting_placement_count, changed_facts, changed_fact_count, current_fingerprint), paged receipt reads
 *    (`GET /api/jobs/{id}/reconciliation?section=changed_facts|conflicting_placements`), and pre-Apply input changes
 *    (`GET /api/jobs/{id}/input-changes`). */
/** BE-FIX-B `result.generation_outcome`: the final proposal's truth (COVERAGE-STATUS.md). The headline reads it, never
 *  the strict phase's history; `strict_status` is kept as evidence only. */
export type GenerationOutcome={status:'OPTIMAL'|'FEASIBLE'|'INFEASIBLE'|'UNKNOWN';candidate:'valid'|'with_gaps'|'none';strict_status:'INFEASIBLE'|null;optimality_proven:boolean};
export interface RunFacts{scoreDelta:number|null;before:FixSummary|null;after:FixSummary|null;beforeCauses:FixCause[];afterCauses:FixCause[];changesByCause:Row[];
  conflict:Row|null;currency:string;reconciliation:Row|null;outcome:GenerationOutcome|null;keptAbsence?:Row;/** The server's words when the run's Fix list was not prepared. */fixListMissing:string}
export function outsideGroupLine(job:Row):HTMLElement|string{
  const count=job.planning_context?.outside_group_count;
  return count>0?el('p',{class:'muted auto-excluded'},plural(count,'person','people')+' left out because they are outside this group.'):'';
}
/** Diagnostics that name a place nobody can fill (excluding whole-run conflict explanations and person-level quota
 *  shortfalls). Preserves each entry's original index in `diagnostics` (`_key`) so candidate-evidence reads address
 *  the exact server `diagnostic_index`. */
export function placeShortages(diagnostics:readonly Row[]|null|undefined):Row[]{
  const out:Row[]=[];
  for(const [i,d] of (diagnostics||[]).entries()){
    if(d&&typeof d==='object'&&Boolean(d.start)&&!d.strict_status)out.push({...d,_key:String(i)});
  }
  return out;
}
/** Non-`start`, non-`strict_status` diagnostics excluded by `placeShortages` (e.g. quota structural shortfalls),
 *  preserved with their original index (`_key`) so they are rendered visibly and never silently dropped. */
export function otherDiagnostics(diagnostics:readonly Row[]|null|undefined):Row[]{
  const out:Row[]=[];
  for(const [i,d] of (diagnostics||[]).entries()){
    if(d&&typeof d==='object'&&!d.start&&!d.strict_status)out.push({...d,_key:String(i)});
  }
  return out;
}

export function runFacts(job:Row):RunFacts{
  const r:Row=job.result||{},s:Row=r.summary||{};
  type Listed={summary?:FixSummary;causes?:FixCause[]};
  const list=(x:Row|undefined):Listed|null=>x?(x.summary&&typeof x.summary==='object'?x as Listed:'must' in x?{summary:x as unknown as FixSummary}:null):null;
  // #1160: a fallback (rota_summary.generation_fix_lists_fallback: a stopped run, or wording that failed) copies the
  // rota's list into both sides, so the run's own Fix list is unknown: no before/after, never "nothing must be fixed".
  const missing=typeof r.fix_list_fallback==='string'?r.fix_list_fallback:'';
  const before=missing?null:list(r.fix_list_before??s.fix_list_before),after=missing?null:list(r.fix_list_after??s.fix_list_after);
  const afterCauses=after?.causes||[],first=afterCauses.find(c=>c.level==='must');
  const absence=(r.issues as Row[]|undefined)?.find(f=>f.protected&&f.code==='UNAVAILABLE'&&f.shift_id&&f.person_id);
  const keptAbsence=absence&&!(first?.action?.scope?.classification==='duties_during_approved_leave'&&first.finding_keys?.includes(issueKey(absence)))?absence:undefined;
  const conflict=r.conflict??((r.diagnostics||[]) as Row[]).find(d=>d?.strict_status==='INFEASIBLE')??null;
  // maintenance: open places and the uncapped score change travel beside the Fix lists.
  const num=(x:unknown)=>x==null?undefined:Number(x),ob=num(r.open_places_before),oa=num(r.open_places_after);
  return {scoreDelta:r.score_delta??null,before:before?.summary?{...before.summary,...(ob!=null?{places_open:ob}:{})}:null,after:after?.summary?{...after.summary,...(oa!=null?{places_open:oa}:{})}:null,beforeCauses:(before?.causes||[]) as FixCause[],afterCauses,keptAbsence,
    changesByCause:!missing&&Array.isArray(r.changes_by_cause??s.changes_by_cause)?(r.changes_by_cause??s.changes_by_cause):[],
    conflict,currency:String(job.currency||''),reconciliation:job.reconciliation??r.reconciliation??null,outcome:r.generation_outcome??null,fixListMissing:missing};
}

function stopReason(r:Row,job?:Row):string{
  return String(r.search_stop?.reason||job?.search_stop?.reason||r.stop_reason||job?.stop_reason||'');
}

/** The receipt always labels the status "Solver status" and badges the exact CP-SAT status verbatim
 *  (OPTIMAL, FEASIBLE, INFEASIBLE, UNKNOWN). When the solver's model status differs from the final proposal outcome
 *  after checks, the help button explains both; only an OPTIMAL outcome may say "proven best". */
export function solverReceipt(job:Row):HTMLElement|null{
  if(job.kind&&job.kind!=='generation')return null;
  const r:Row=job.result||{},model=String(r.solver_status||job.solver_status||''),status=String(r.generation_outcome?.status||model||'UNKNOWN');
  // D-126: refused before the solver ran (cp_sat.py invalid_inputs): say so in words; no solver status, error or score.
  if(r.status==='invalid_inputs'){const n=Array.isArray(r.issues)?r.issues.length:0;
    return el('p',{class:'solver-receipt',role:'status'},`Not run: the draft has ${n?plural(n,'conflict'):'conflicts'} the run must keep`);}
  if(!model&&(String(r.status).startsWith('unsupported_')||r.status==='configuration_needs_attention')){const n=Array.isArray(r.issues)?r.issues.length:0;
    return el('p',{class:'solver-receipt',role:'status'},`Not run (precheck failed): ${n?plural(n,'rule or setup issue'):'setup needs attention'} before the solver can run`);}
  const code=stopReason(r,job);
  // An unproven 'optimal' has no contract word, so its clause is left out; an untyped code is said as stored.
  const stop=stopWords(r,code)||(code==='optimal'?'':code);
  // A stopped run's saved summary holds a capped score, never its final one.
  const saved=r.score??job.score??(r.score_completed===false?null:r.summary?.score_saved??r.summary?.score);
  const value=typeof saved==='number'?saved:saved&&typeof saved==='object'?(saved.score??saved.uncapped_score):null;
  // A missing score or stop reason drops its clause: only what the run row says is said (#2270).
  const changes=r.change_count??(Array.isArray(r.additions)?r.additions.length+(r.removals||[]).length:null);
  const score=value!=null?`score: ${value}`:r.score_completed===false&&String(r.status).startsWith('candidate_')?'score not calculated yet':changes===0?'no score: nothing placed':'';
  return el('div',{class:'solver-receipt',role:'status'},
    el('p',{},el('span',{},'Solver status: '),badge(status,STATUS_TONES[status]||'neutral'),el('span',{},[stop&&` · Stop reason: ${stop}`,score&&` · ${score}`].filter(Boolean).join('')),
      ...(model&&model!==status?[el('span',{},' '),helpButton('About Solver status',`The solver's own model ended ${model}, but the final proposal after checks is ${status}${status==='OPTIMAL'?'':', so it is not proven best'}.`)]:[])),
    stageReceipt(r)||'');
}
/** Whether a generation run kept existing assignments fixed (fill_gaps mode, or group protection keep_existing). */
export function keptExisting(job:Row|null|undefined):boolean{
  if(!job)return false;
  if(job.generation_scope?.protection)return job.generation_scope.protection==='keep_existing';
  const mode=job.effective_options?.mode??job.result?.effective_options?.mode;
  return mode==='fill_gaps';
}
/** Why a finished generation run has nothing to apply, and what to do next, in plain words (Recent runs, the panel,
 *  the run's details). When kept existing assignments blocked improvement, says so plainly. */
export function nothingWhy(r:Row|null|undefined,kept=false):string{
  const status=String(r?.status||''),valid=r?.validation;
  if(['translation_error','implementation_error','model_invalid'].includes(status))return `The run's result failed the final rule check${valid?.error_count?` (${mustWords(valid.error_count)})`:''}, so it was not offered. ${jobStop('generation',status).next}`;
  if(status==='requirements_conflict')return 'Some places can’t be filled by anyone, so nothing else was changed. Review the run to see who and why.';
  if(status==='unknown_time_limit'||status==='needs_more_time'){
    if(r&&stopReason(r)==='operator_stop')return `The search ${GENERATION_STOP_REASONS.operator_stop} before it found a usable rota. Continue the search.`;
    return 'The search time ran out before a better rota was found. Run again with more search time.';
  }
  if(status==='invalid_inputs')return 'The draft has conflicts the run must keep. Fix them from the Fix list, then run again.';
  if(status.startsWith('unsupported_')||status==='configuration_needs_attention')return 'The run’s setup needs attention. Open the run details to see what to change.';
  if(status==='candidate_feasible'||status==='candidate_with_gaps')return kept
    ?'Existing assignments were kept, so no change could improve this rota. Turn off Keep existing assignments to let auto-schedule move existing duties.'
    :'No change would improve this rota under the current rules and priorities.';
  return String(r?.message||'The run found no change to make.');
}
/** The overall badge says the status as CP-SAT names it; its tone (never the only signal) keeps FEASIBLE apart from OPTIMAL. */
const STATUS_TONES:Record<string,Tone>={OPTIMAL:'ok',FEASIBLE:'warn',INFEASIBLE:'err',UNKNOWN:'neutral'};
/** A stage's name: the contract's (GENERATION_STAGE_LABELS); a fill stage ('fill:<group>:<order>[:<place>]' or 'fill:fixed:<group>') its group's label. */
function stageName(name:string):string{
  const labels=GENERATION_STAGE_LABELS as Record<string,string>,[kind,group='',order,detail]=name.split(':');
  if(kind==='weekly_round'){
    const tie:Record<string,string>={lighter_sessions:'Lighter sessions',lighter_supervisors:'Lighter supervisor loads',distinct_trainees:'Different trainees',distinct_links:'Different trainee and supervisor pairs'};
    return tie[group]||`Weekly trainee place ${group}${order?` · priority ${order}`:''}`;
  }
  if(kind==='turn_volume')return `${labels[kind]} · ${stageName(group)}`;
  if(kind==='ranked_tier')return `${labels[kind]} ${group}`;
  if(kind==='ranked_turns')return `${labels[kind]} ${group} · turn ${order}`;
  if(kind!=='fill')return labels[name]||name.replaceAll('_',' ');
  if(group==='fixed'&&order)return `${labels[order]||order.replaceAll('_',' ')} · fixed`;
  const base=labels[group]||group.replaceAll('_',' ');
  if(!order)return base;
  return detail?`${base} · order ${order} · place ${detail}`:`${base} · order ${order}`;
}
const RUN_STOPS=new Set(['time_limit','clock','operator_stop','gap','score','plateau']);
/** Why one stage stopped, in the contract's words, from what the engine recorded on its row: proven, its own search's stop,
 *  stopped improving, the run's stop for the last stage searched, or a CP-SAT FEASIBLE/UNKNOWN (its time ran out). A stage
 *  not run, or one whose row does not say, has no clause (never guessed). */
function stageStop(row:Row,last:boolean,run:string):string{
  const words=GENERATION_STOP_REASONS as Record<string,string>,own=String(row.search?.stop_reason||'');
  if(row.proven_optimal===true)return words.optimal;
  if(row.search_status==='NOT_RUN')return '';
  if(row.solver_inconsistency&&row.search_status==='INFEASIBLE')return 'solver inconsistency (INFEASIBLE)';
  if(own==='slice_limit')return words.time_limit;
  if(words[own])return words[own];
  if(row.stopped_without_improvement)return words.plateau;
  if(last&&RUN_STOPS.has(run))return words[run];
  return ['FEASIBLE','UNKNOWN'].includes(String(row.search_status))?words.time_limit:'';
}
/** A stage's proof, from the CP-SAT status the engine recorded on its row (issue 2469): "Best proven" only for a proven
 *  stage, "A better one may exist" only where its search found a schedule (OPTIMAL within a shortlist is no proof); an
 *  INFEASIBLE, UNKNOWN or not-run stage claims neither. */
const FOUND=new Set<Outcome['status']>(['OPTIMAL','FEASIBLE']);
const stageProof=(row:Row)=>row.proven_optimal===true?badge('Best proven','ok','',{icon:'check'})
  :FOUND.has(row.search_status)?badge('A better one may exist','warn','',{icon:'clock'}):'';
/** Each priority stage in the order the engine searched it (result.objectives), with the proof it recorded (stageProof).
 *  A stage with no value had no schedule to measure (nothing was found), so it has no row. No worker count: it is an
 *  engine detail. */
export function stageReceipt(r:Row):HTMLElement|null{
  const rows=Array.isArray(r.objectives)?(r.objectives as Row[]).filter(x=>x.value!=null):[];
  if(!rows.length)return null;
  const run=String(r.search_stop?.reason||''),last=rows.map(x=>x.search_status!=='NOT_RUN').lastIndexOf(true);
  return el('ol',{class:'stage-receipt',role:'list'},...rows.map((row,i)=>{const stop=stageStop(row,i===last,run);
    return el('li',{},el('span',{class:'stage-n','aria-hidden':'true'},String(i+1)),
      el('span',{class:'stage-name'},stageName(String(row.name||'')),stop?el('small',{},stop):''),
      stageProof(row));}));
}

/** D16 "Relax for this rota" reviewed:
 *  a non-safety limit raised for this draft only, on its exact binding line, person and dates (exclusive end), with a
 *  required reason. It takes effect at once in the draft's checks, is approved with the rota at submission, and is
 *  undone as a draft edit. Never offered for a safety kind (D7: callers filter those out and the server refuses them).
 *  The clash card relaxes inline (R4); the Fix list's adjust_rota for several people opens adjustForRotaDialog (one
 *  person: the rule line panel, rule_catalogue.ts relaxForPerson). The maintenance calls are rule_check_api.ts's. */
export type AdjustScope={rule_id:string;line_id?:string|null;slot?:string|number|null;person_ids?:string[];starts_on?:string|null;ends_on?:string|null;
  expected_policy_revision?:number|null;finding_key?:string|null;evidence_hash?:string|null};
type EffectCounts={cleared:number;added:number};
type Preview={adjustment:Adjustment|null;effect:ReadOutcome<EffectCounts>|null;fit:RankedFit[]};
/** The relax seed for one person (maintenance /relax: exact scope and binding number) and what raising it by one would do to
 *  this draft (adjustment-effect, nothing saved), with `fit` ranked by the server. Distinguishes loaded, empty, and read failure. */
export async function relaxPreview(d:AdjustScope,person:string|undefined,w:{id:string;revision:number},fit:string[]=[]):Promise<ReadOutcome<Preview>>{
  if(!d.line_id||!person)return {status:'empty',data:{adjustment:null,effect:null,fit:[]}};
  const seedOutcome=await readOutcome(()=>readRelax({rule_id:d.rule_id,person_id:person,binding_line_id:d.line_id!,number:d.slot!=null?String(d.slot):undefined,
    week_from:d.starts_on||undefined,week_to:d.ends_on||undefined,workspace_id:w.id}),s=>!s?.adjustment);
  if(seedOutcome.status==='unavailable')return {status:'unavailable',error:seedOutcome.error};
  if(seedOutcome.status==='empty')return {status:'empty',data:{adjustment:null,effect:null,fit:[]}};
  const a=seedOutcome.data.adjustment!;
  if(a.amount==null)return {status:'loaded',data:{adjustment:a,effect:null,fit:[]}};
  // The preview needs a reason as the command does; it saves nothing, so a placeholder is never stored.
  const effOutcome=await readOutcome(()=>previewAdjustment(w.id,w.revision,a,Number(a.amount)+1,'Effect preview',fit),r=>!r.effect.clears&&!r.effect.adds);
  if(effOutcome.status==='unavailable')return {status:'loaded',data:{adjustment:a,effect:{status:'unavailable',error:effOutcome.error},fit:[]}};
  return {status:'loaded',data:{adjustment:a,effect:{status:effOutcome.status,data:{cleared:effOutcome.data.effect.clears,added:effOutcome.data.effect.adds}},fit:effOutcome.data.ranked_fit?.candidates||[]}};
}
/** The one rule_adjust for a relax: the seed's exact scope when the server gave one, else the scope named by `d`. */
export function relaxCommand(d:AdjustScope,person:string|undefined,seed:Adjustment|null,w:{id:string;revision:number},amount:number,reason:string){
  const guards={
    ...(d.expected_policy_revision!=null?{expected_policy_revision:d.expected_policy_revision}:{}),
    ...(d.finding_key?{finding_key:d.finding_key}:{}),
    ...(d.evidence_hash?{evidence_hash:d.evidence_hash}:{}),
  };
  if(seed)return applyAdjustment(w.id,w.revision,{...seed,...guards} as Adjustment,amount,reason);
  const dates=d.starts_on&&d.ends_on?{starts_on:d.starts_on,ends_on:d.ends_on}:{};
  return command('workspace.rule_adjust',{policy_id:d.rule_id,...(d.line_id?{line_id:d.line_id,...(d.slot!=null?{number:String(d.slot)}:{}),...(person?{person_id:person}:{})}:{}),...dates,
    ...guards,mode:'set',amount,reason},w.id,w.revision);
}
export function adjustForRotaDialog(d:AdjustScope,w:{id:string;revision:number},h:{ruleName:(id:string)=>string;person:(id:string)=>string;done:()=>Promise<unknown>}){
  const person=d.person_ids?.length===1?d.person_ids[0]:undefined;
  formDialog('Allow for this rota',[person?h.person(person):'',h.ruleName(d.rule_id)].filter(Boolean).join(' · '),form=>{
    const amount=field('New limit','number','',{required:true,min:0,step:'any'}),why=area('Reason','',2),previewSlot=el('div',{class:'span-2'});
    why.input.required=true;why.input.minLength=3;form.append(previewSlot,amount.wrap,why.wrap);
    let seed:Adjustment|null=null;
    const load=()=>{previewSlot.replaceChildren();
      void relaxPreview(d,person,w).then(outcome=>{
        if(!form.isConnected)return;
        if(outcome.status==='unavailable'){
          previewSlot.replaceChildren(unavailableNote('the adjustment preview',outcome.error,{retry:load,what:'adjustment preview',after:'You can still enter a limit and submit; the server validates the change.',compact:true,stale:true}));
          return;
        }
        seed=outcome.data.adjustment||null;
        if(seed&&!amount.input.value&&seed.amount!=null)amount.input.value=String(seed.amount);
        if(outcome.data.effect?.status==='unavailable'){
          previewSlot.replaceChildren(unavailableNote('the adjustment effect',outcome.data.effect.error,{retry:load,what:'adjustment effect',after:'You can still submit; the server validates the change.',compact:true,stale:true}));
        }
      }).catch(e=>{if(!sessionChanged(e))throw e;});};
    load();
    return async()=>{await relaxCommand(d,person,seed,w,Number(amount.input.value),why.input.value.trim());await h.done();};
  },'Allow');
}

/** The rota changed under this proposal and the server checks it again on Apply (maintenance), or already did and some of it
 *  still fits: it stays reviewable instead of being thrown away. A run a newer one replaced is never re-checked (its
 *  earlier receipt included): Apply refuses it. */
export const rechecked=(job:Row)=>job.currency!=='superseded'&&(job.currency==='revalidation_required'||['ready','partial'].includes(String((job.reconciliation??job.result?.reconciliation)?.status)));
/** Inputs drifted since the run and nothing was reconciled yet (maintenance/maintenance): said plainly, never "N still fit" before
 *  the server has checked it. */
export const drifted=(job:Row)=>job.currency==='revalidation_required'&&!['ready','partial'].includes(String((job.reconciliation??job.result?.reconciliation)?.status));
export const driftNote=(job:Row)=>drifted(job)
  ?el('p',{class:'auto-stale',role:'status'},icon('alert'),'The rota changed since this run · Apply checks it against the current rota first'):null;
/** Pre-Apply input changes action shown beside driftNote (kept outside `.auto-stale` so its status line stays exact). */
export const driftChangesAction=(job:Row,open?:()=>void):HTMLElement|string=>drifted(job)&&job.id&&open
  ?el('p',{class:'hint auto-drift-changes'},button('See what changed',open,'link-button')):'';

/** Strictly current: the server says the run fits the rota as read now (planning_context currency ''), with no re-check
 *  pending. app.ts currentGeneration also lets a re-checked run be reviewed and applied (A4); only a strictly current run
 *  may claim its proof or that it is ready to submit (AGENTS §1.4). */
export const strictlyCurrent=(job:Row,fingerprint:string|undefined)=>!currency(job,fingerprint)&&!rechecked(job);
/** The run's proof words, only for a strictly current (`current`), valid, non-diagnostic candidate: FEASIBLE and OPTIMAL
 *  stay distinct, and nothing else is ever called the best. */
export const candidateOptimality=(job:Row,current:boolean)=>current&&job.result?.status==='candidate_feasible'&&job.result.validation?.valid===true&&!job.diagnostic_proposal&&
  !job.result.diagnostic_proposal?(job.result.optimality_proven===true?'Best proposal for these priorities':job.result.optimality_proven===false?['Proposal ready · a better one may exist',searchEnded(job.result)].filter(Boolean).join(' · '):''):'';
/** The panel header's readiness words for a run that still applies: "Current rota is ready for review" (a valid candidate
 *  with no change) and the proof words only when strictly current; otherwise '' and the caller says its A4 label
 *  ("Ready for review"), which is about review, not the rota or submitting. */
export function readyWords(job:Row,reviewable:boolean,fingerprint:string|undefined):string{
  const r:Row=job.result||{},strict=strictlyCurrent(job,fingerprint);
  return strict&&r.status==='candidate_feasible'&&r.validation?.valid===true&&!r.additions?.length&&!r.removals?.length?'Current rota is ready for review'
    :candidateOptimality(job,reviewable&&strict);
}

/** Apply's receipt (maintenance): checked against the rota now, none of the proposal fits, so nothing was written. Said where
 *  Apply was pressed, never a silent close. */
export const nothingApplied=(reply:Row|null|undefined)=>['content_conflict','unresolved'].includes(String(reply?.reconciliation?.status));
/** A successful Apply is the writer's durable receipt, not merely a 200 response (api.ts applyWrote).
 * Revalidation keeps the proposal, so the review must stay visible until a later Apply says `applied`. */
export const applyNeedsReview=(reply:Row|null|undefined)=>!applyWrote(reply);
export const allocationQualityHeld=(receipt:Row|null|undefined)=>receipt?.status==='allocation_quality_held';
// The same sentence is used as plain error text and at the review, Apply and toast render boundaries.
function roundWords(row:AllocationQualityReceipt,location:((id:string)=>string)|undefined,showName:(value:string)=>string){
  const scope=row.worst_row;
  const label=showName(row.policy_name);
  if(!scope||!('week_start' in scope)||row.worst_deficit==null)
    return `${label} could not be checked. No matching round was measured for the limit of ${row.apply_max_deficit}.`;
  const where=scope.location_id&&location?showName(location(scope.location_id)):
    row.metric==='allocation_places'&&scope.location_id===null?'Shared locations':'';
  const place=scope.trainee_place?`trainee place ${scope.trainee_place}`:'';
  const what=row.metric==='distinct_trainees'?'distinct trainees':'places filled';
  return [label,`rank ${scope.rank}`,place,where,`week of ${formatDate(scope.week_start)}`,
    `${scope.filled} of ${scope.available} ${what}`,`deficit ${row.worst_deficit}, limit ${row.apply_max_deficit}`].filter(Boolean).join(' · ');
}

export function allocationQualityWords(quality:unknown,location?:(id:string)=>string,showName=(value:string)=>value){
  const rows:AllocationQualityReceipt[]=Array.isArray(quality)?quality:[];
  const failed=rows.find(row=>row?.scope==='allocation_round'&&row.decision!=='passed');
  if(failed)return roundWords(failed,location,showName)+(failed.decision==='over_limit'
    ?'. This exceeds the Apply limit. Choose other changes or run auto-schedule again.'
    :' Check the rule and run auto-schedule again.');
  return !rows.length||rows.some(row=>row?.decision==='missing_measurement')
    ?'The advisory quota limit could not be checked. Check the quota rules and run auto-schedule again.'
    :'These changes would take the rota further from an advisory quota and leave it past its Apply deficit limit. Choose other changes or run auto-schedule again.';
}

export const allocationQualityMessage=(quality:unknown,location:(id:string)=>string)=>
  el('span',{},allocationQualityWords(quality,location,isolate));
export const allocationQualityError=(quality:unknown,location:(id:string)=>string)=>
  new NamedError(showName=>allocationQualityWords(quality,location,showName));

export function allocationReview(quality:AllocationQualityReceipt[]|undefined,location:(id:string)=>string){
  const rounds=quality?.filter(row=>row.scope==='allocation_round');
  if(!rounds?.length)return '';
  const missing=rounds.some(row=>row.decision==='missing_measurement');
  const over=rounds.some(row=>row.decision==='over_limit');
  return outcome(over||missing?'warn':'ok',missing?'Allocation round could not be checked'
    :over?'Allocation round exceeds the Apply limit':'Allocation rounds within Apply limits',
    ...rounds.map(row=>bidi(roundWords(row,location,isolate))));
}
export const APPLY_NOT_CONFIRMED=['Suggestions were not applied','The rota changed while this proposal was being reviewed. Review the updated proposal before trying again.'] as const;
export const NOTHING_APPLIED=['Nothing was applied','None of its changes fit the rota as it is now. Run auto-schedule again for the current rota.'] as const;
/** The safe-subset check reached its time allowance (`reconciliation_allowance_exhausted`): it never showed that none fit. */
const OUT_OF_TIME=['Nothing was applied','The check ran out of time before it found which changes fit. Run auto-schedule again for the current rota.'] as const;
export const nothingAppliedWords=(reply:Row|null|undefined):readonly [string,string]=>reply?.reconciliation?.reconciliation_allowance_exhausted?OUT_OF_TIME:NOTHING_APPLIED;

/** What happened, said once: a tone (with its icon: colour is never the only signal), one sentence, then what is needed. */
export function outcome(tone:'ok'|'warn'|'err'|'neutral',title:string,...next:Child[]):HTMLElement{
  return el('div',{class:'auto-outcome '+tone,role:'status'},
    el('span',{class:'auto-outcome-icon','aria-hidden':'true'},icon(tone==='ok'?'check':tone==='neutral'?'clock':'alert')),
    el('div',{class:'auto-outcome-text'},el('strong',{},title),...next.filter(Boolean).map(n=>el('p',{},n))));
}
const round=(n:number)=>Math.round(n*10)/10;
/** "−2 from 3", "±0", "+1": the change from the rota now; `lowerIsBetter` colours it. */
export function change(after:number,before:number|null|undefined,lowerIsBetter=true):Child{
  if(before==null)return '';const d=after-before;
  if(!d)return el('span',{class:'muted'},' ±0');
  return el('span',{class:'score-delta '+((d<0)===lowerIsBetter?'up':'down')},` ${d>0?'+':'−'}${Math.abs(d)}`,el('span',{class:'muted'},` from ${before}`));
}
export const tile=(label:Child,value:string,extra:Child,tone='')=>el('div',{class:'auto-stat '+tone},el('small',{},label),el('div',{},el('b',{},value),extra));
/** "+2.5 from 68.9": a change from the saved rota now; `better` colours it. */
export const scoreChange=(n:number,better:boolean,from:string)=>el('span',{class:'score-delta '+(better?'up':'down')},` ${n>0?'+':'−'}${round(Math.abs(n))}`,el('span',{class:'muted'},` from ${from}`));
/** The Score tile with About score: the run's OWN score (summary.score_saved, else summary.score), the footer's number
 *  once applied, with its change from the saved rota now. Without a score of its own the run has no Score tile: the
 *  saved rota's score (`rotaNow`, workspace.validation.score) is a separate "Score now" tile (A-03), never the run's
 *  number, never a bare dash. */
/** `strict` false: the rota drifted under this run (not strictly current), so neither the run's own score nor its
 *  change "from the saved rota now" is a claim it can still make: the rota's score is said as "Score now", no change. */
export function scoreTile(s:Row,rotaNow?:Row|null,strict=true):HTMLElement{
  const own=strict?s.score_saved??s.score:null,before=s.score_before;
  if(own==null){const now=rotaNow?shownScore(rotaNow):null;return tile('Score now',now!=null?String(now):'–','');}
  const score=shownScore(own),delta=scoreDelta(before,own);
  return tile(el('button',{type:'button',class:'link-button small','aria-label':'About score','data-help':'',
      'data-tip':'The schedule score this rota will have once you apply this result: the same number as the footer and Insights. The change is from the saved rota now.'},'Score',icon('help')),
      score!=null?String(score):'–',delta?scoreChange(delta,delta>0,String(shownScore(before))):'');
}
/** A proven strict clash of mandatory rules that still stands in the proposal (never a diagnostic run's own FEASIBLE,
 *  never an UNKNOWN search). R-5: a proposal whose mandatory checks all pass is never headed "can't all be met" — the
 *  final candidate decides (generation_outcome; before it, the after Fix list), the strict phase is history. */
export const isClash=(f:RunFacts)=>f.conflict?.strict_status==='INFEASIBLE'&&(f.outcome?f.outcome.candidate!=='valid':!(f.after&&!f.after.must));
const policies=(c:Row|undefined)=>((c?.requirements||[]) as Row[]).filter(x=>x.kind==='policy');

/** The contract's words for a stop reason (GENERATION_STOP_REASONS), read by the receipt and the panel header alike.
 *  The worker sends 'optimal' when every model step was proven; it says "proven best" only when the final proposal is
 *  (generation_outcome OPTIMAL), else ''. */
/** The final proposal is proven best: its outcome's status is OPTIMAL (an outcome stored before it had a status says
 *  optimality_proven); without an outcome, the result's own optimality_proven. Undefined when the result does not say. */
const proven=(r:Row):boolean|undefined=>{const o=r.generation_outcome;
  return o?(o.status?o.status==='OPTIMAL':o.optimality_proven===true):r.optimality_proven;};
export function stopWords(r:Row,code:string):string{
  if(code==='optimal'&&proven(r)===false)return '';
  return (GENERATION_STOP_REASONS as Record<string,string>)[code]||'';
}
/** Why the fair share search stopped, in the run details. */
const FAIR_STOP_WORDS:Record<string,string>={optimal:'the fairest result was found',plateau:'no further progress',time_limit:'the search time ran out',
  slice_limit:'the search time ran out',operator_stop:'stopped by a person',not_reached:'not reached in the search time',failed:'solver inconsistency'};
export const fairShareStopWords=(reason:string):string=>FAIR_STOP_WORDS[reason]||reason.replaceAll('_',' ');
/** Why the search ended, as one short clause: the result's typed `search_stop.reason` in the contract's words
 *  (GENERATION_STOP_REASONS); a result stored before it existed is read from its own receipts (the objectives' and the
 *  fair share search's); '' when the result does not say (never guessed). */
export function searchEnded(r:Row|null|undefined):string{
  if(!r)return '';
  const typed=stopWords(r,String(r.search_stop?.reason||''));if(typed)return typed;
  if(proven(r)===true)return GENERATION_STOP_REASONS.optimal;
  const rows=(r.objectives||[]) as Row[],reason=String(r.fair_share_search?.stop_reason||rows.map(x=>x.search?.stop_reason).find(Boolean)||'');
  if(reason==='operator_stop')return 'stopped by you';
  if(reason==='plateau'||rows.some(x=>x.stopped_without_improvement))return 'stopped when it stopped improving';
  if(reason==='time_limit'||reason==='slice_limit')return 'search time used up';
  return '';
}
/** A run continued past a rule conflict (on_conflict continue_flagged): its breaks are must-fixes, said where the result is. */
export const breaksNote=(r:Row|null|undefined)=>{const n=r?.on_conflict==='continue_flagged'?((r.breaks||[]) as Row[]).length:0;
  return n?el('p',{class:'auto-stale auto-breaks',role:'status'},icon('alert'),`Continued past ${plural(n,'rule conflict')} · each blocks publishing until fixed`):'';};
/** No mandatory rest, hours or days-in-a-row limit covers this rota: said beside the outcome, which could otherwise read as safe. */
export const noLimitNote=(rules:readonly Row[],rota:Row,add?:()=>void)=>{const words=limitWords(rules,rota.starts_on,rota.ends_on);
  return words?el('p',{class:'auto-no-limit',role:'note'},icon('notice'),words,add?button('Open rules',add,'link-button'):''):'';};
/** A score change as the other tiles say a change: "+3.2", "−1", and "±0" when nothing moved. */
const scoreChangeWords=(d:number)=>{const r=round(d);return r?`${r>0?'+':'−'}${Math.abs(r)}`:'±0';};
/** The run in Fix-list terms (A3): one outcome sentence and three numbers. Null when the result has no Fix list yet.
 *  `worse`: a new must-fix cause, so Discard becomes the primary. `optimality`: the run's proven-or-not words
 *  (candidateOptimality), given only for a strictly current, valid, non-diagnostic candidate: without them a run never
 *  says it is ready to submit, whatever its Must fix count; with them they are the third node, after the numbers. */
export function resultHead(f:RunFacts,o:{changes:number;scoreDelta:number|null;stale?:boolean;optimality?:string;nextIssue?:string;/** Not strictly current: no number that compares the run with the rota now. */strict?:boolean;/** Run kept existing assignments fixed. */kept?:boolean}):{nodes:HTMLElement[];worse:boolean}|null{
  const a=f.after,b=f.before;if(!a)return null;
  const clash=isClash(f),open=a.places_open,first=o.nextIssue||f.afterCauses.find(c=>c.level==='must')?.sentence;
  const cleared=b?Math.max(0,b.must-a.must):0,worse=!!b&&a.must>b.must;
  const keptBlocked=!o.changes&&!!o.kept&&(open>0||a.could>0||f.outcome?.status==='UNKNOWN');
  type Said=[tone:'ok'|'warn'|'err'|'neutral',title:string,...next:Child[]];
  const said:Said=clash?['err',policies(f.conflict!.causes?.[0]).length===2?'Two rules can’t both be met':f.conflict!.proven?'These rules can’t all be met':'The rules can’t all be met',
      open?`Everything else is filled. ${plural(open,'place')} stay${open===1?'s':''} open.`:'']
    :worse?['warn',`Worse: ${plural(a.must-b!.must,'new must-fix cause')}`,'Discard it, or apply it and fix them in the Fix list.']
    // Nothing proposed and nothing to fix: never "once applied" when there is nothing to apply.
    :!o.changes&&!a.must?keptBlocked
      ?['neutral','Nothing to change',`${open?`${plural(open,'open place')} left. `:''}Existing assignments were kept, so no change could improve this rota. Turn off Keep existing assignments to let auto-schedule move existing duties.`]
      :['ok','Nothing to change',open?`${plural(open,'open place')} left; nothing must be fixed.`:'Every place is filled and every mandatory rule is met.']
    :!a.must?[o.optimality?'ok':'neutral',b?.must?`Better: ${b.must===1?'':'all '}${plural(b.must,'must-fix cause')} cleared`:'Nothing must be fixed',o.optimality?'Ready to submit once applied.':'']
    :cleared?['ok',`Better: ${cleared} of ${plural(b!.must,'must-fix cause')} cleared`,a.must===1&&first?`Still to fix: ${first.replace(/\.$/,'')}.`:`${a.must} still need${a.must===1?'s':''} you.`]
    :['neutral','No must-fix cause cleared',`${plural(a.must,'cause')} still need${a.must===1?'s':''} you.${!o.changes&&o.kept?' Existing assignments were kept — turn off Keep existing assignments to let auto-schedule move existing duties.':''}`];
  // The rota changed since the run (driftNote says so above): the outcome is the run's, never "ready once applied".
  const box=o.stale&&!clash?outcome('neutral','When it ran: '+said[1].replace(/^(Better|Worse): /,'').replace(/^./,c=>c.toLowerCase())):outcome(...said);
  // D76 (run card): four numbers, the Fix list's two levels first.
  const stats=el('div',{class:'auto-stats four',role:'group','aria-label':'Result'},
    tile('Must fix',String(a.must),change(a.must,b?.must),a.must?'err':''),
    tile('Could improve',String(a.could),change(a.could,b?.could),''),
    tile('Open places',String(open),change(open,b?.places_open),''),
    // A7: the standalone score stays hidden while anything must be fixed; a change between two versions is always valid.
    clash||o.strict===false||(f.scoreDelta??o.scoreDelta)==null?tile('Changes',String(o.changes),''):tile('Score',scoreChangeWords((f.scoreDelta??o.scoreDelta)!),el('span',{class:'muted'},' vs now')));
  return {nodes:[box,stats,...(o.optimality?[el('p',{class:'hint',role:'status'},o.optimality)]:[])],worse};
}

/** "Still to fix": the one next step (D76), the top must-fix cause left after this run as its Fix-list row with its one
 *  action; the rest are counted, with the way to them. */
export function stillToFix(f:RunFacts,h:FixHooks,more?:()=>void,issue?:Issue):HTMLElement|string{
  const must=f.afterCauses.filter(c=>c.level==='must');if(!must.length&&!issue)return '';
  const key=f.keptAbsence&&issueKey(f.keptAbsence);
  const rest=must.length-Number(!issue||must.some(c=>key&&c.finding_keys?.includes(key)));
  const own=h.key||issue?null:legend('Key');
  return el('section',{class:'auto-still','aria-label':'Still to fix'},el('h3',{},'Still to fix'),
    issue?issueList([{...issue,key:undefined}]):el('ul',{class:'fix-list'},fixRow(must[0],own?{...h,key:own}:h,{detail:false})),own?own.root:'',
    rest&&more?el('p',{class:'hint'},button(`${plural(rest,'more cause')} in the Fix list`,more,'link-button')):'');
}
/** The changes grouped by the cause each works on (maintenance changes_by_cause: {cause_id, changes}). SW-04: each row is named
 *  by its cause from the before Fix list (sentence and meta, one source); changes on sessions no cause named are "Other
 *  changes", last. The count is the number of changes, said in words. If a legacy stored breakdown contradicts `total`,
 *  omit it so the caller falls back to the deduplicated change list instead of showing mismatched numbers. */
export function changesByCause(f:RunFacts,total:number):HTMLElement|string{
  if(!f.changesByCause.length)return '';
  const causes=new Map(f.beforeCauses.map(c=>[c.id,c])),known=(x:Row)=>x.sentence||x.label||causes.get(String(x.cause_id))?.sentence;
  const rows=[...f.changesByCause].sort((a,b)=>Number(!known(a))-Number(!known(b)));
  const sum=rows.reduce((n,x)=>n+Number(x.changes??0),0);
  if(!sum||sum!==total)return '';
  return el('section',{class:'auto-still','aria-label':'Changes'},el('h3',{},'Changes'),el('ul',{class:'fix-list'},...rows.map(x=>{
    const c=causes.get(String(x.cause_id)),n=Number(x.changes??0),meta=x.meta||c?.meta;
    return el('li',{},needRow(needCount(n),needText(String(known(x)||'Other changes'),meta||'')));})));
}

export interface RuleSourceTarget{personId?:string;lineId?:string|null;line?:number|null;sourceKind?:'policy'|'fact';revision?:number|null}
export interface ClashHooks{
  ruleName:(id:string)=>string;person:(id:string)=>string;
  openRule:(ruleId:string,opts?:RuleSourceTarget)=>unknown;
  /** People who fail only on eligibility: the credentialer hand-off (People, filtered). */
  eligibility:(personIds:string[])=>unknown;
  /** The draft the clash belongs to, and what to do once a relax is saved (re-read the rota, footer and Fix list). */
  workspace:{id:string;revision:number};done:()=>Promise<unknown>;
  /** A clinic's name, for where a cause is. */
  clinic:(id:string)=>string;
  /** The person exception flow for one person_exception decision (null where the rule allows none). */
  exception?:(d:Row)=>HTMLElement|null;
  /** Leave a cause's places open: the run that fills everything else (offered only where a run can start). */
  leaveOpen?:()=>unknown;
}
const day=(d:string)=>formatDay(d+'T12:00:00Z','UTC',true);
const span=(a?:string|null,b?:string|null)=>a&&b?(a===b?day(a):`${day(a)} – ${day(b)}`):'';
/** A clash card's dates: each date kept whole, the line wrapping only between them (WCAG 2.2 SC 1.4.10). */
const dates=(a?:string|null,b?:string|null)=>a&&b?el('span',{class:'rule-num muted clash-dates'},el('span',{},day(a)),...(a===b?[]:[' – ',el('span',{},day(b))]),' '):'';
/** Where and when a cause is: its clinics and dates ("ED, Clinic 2 · 4 – 9 Oct"). */
const where=(c:Row,h:ClashHooks)=>{const ids=(c.service_ids||[]) as string[];
  return [ids.length>3?plural(ids.length,'clinic'):ids.map(h.clinic).filter(Boolean).join(', '),span(c.starts_on,c.ends_on)].filter(Boolean).join(' · ');};
const slotWords=(slot?:string|number|null,comparison?:string|null):string=>{
  const raw=String(slot||comparison||'').toLowerCase();
  if(!raw)return '';
  if(raw==='min'||raw==='minimum')return 'Minimum';
  if(raw==='max'||raw==='maximum')return 'Maximum';
  if(raw==='target')return 'Target';
  if(raw.includes('overtime'))return 'Overtime';
  return raw.replaceAll('_',' ').replace(/^./,c=>c.toUpperCase());
};
const sourceTarget=(d:Row):RuleSourceTarget=>({
  personId:d.person_id?String(d.person_id):((d.person_ids as string[]|undefined)?.length===1?String(d.person_ids[0]):undefined),
  lineId:d.line_id!=null?String(d.line_id):null,
  line:typeof d.line==='number'?d.line:null,
  sourceKind:d.source_kind==='fact'?'fact':d.source_kind==='policy'?'policy':undefined,
  revision:typeof d.policy_revision==='number'?d.policy_revision:typeof d.revision==='number'?d.revision:null,
});
/** A cause's smallest fix, as one button: an exception for one person, else this rota's cap relaxed (never a safety
 *  rule), else its places left open, else its rule opened. Null when the server offers none of them. */
function smallestFix(c:Row,h:ClashHooks):HTMLElement|null{
  const ds=(c.decisions||[]) as Row[],safe=new Set(policies(c).filter(r=>r.safety).map(r=>r.rule_id));
  const ex=ds.find(d=>d.kind==='person_exception'&&!safe.has(d.rule_id)),allow=ex&&h.exception?.(ex);if(allow)return allow;
  const cap=ds.find(d=>d.kind==='propose_cap_change'&&!safe.has(d.rule_id));
  if(cap)return formButton('Allow for this rota…',()=>adjustForRotaDialog(cap as unknown as AdjustScope,h.workspace,h),'secondary small');
  if(h.leaveOpen&&ds.some(d=>d.kind==='leave_open'))return button('Leave as open place',()=>h.leaveOpen!(),'secondary small');
  const open=ds.find(d=>d.kind==='open_rule');
  return open?button('Open rule',()=>h.openRule(open.rule_id,sourceTarget(open)),'secondary small',{'aria-label':`Open ${h.ruleName(open.rule_id)}`}):null;
}
let relaxSerial=0;
/** "Relax the cap for this rota" (R4, D16), inline: the cap's words, the people it could be relaxed for (ranked by the
 *  server's fit once known: open places they could take, checks cleared), a required reason, and the effect BEFORE
 *  anything applies ("Checking…" while the server works it out, never a guess). `caps`: the server's
 *  propose_cap_change decisions for one non-safety line, one per person. The new limit is one more than the binding
 *  number from the relax seed; without a seed it is typed. */
function relaxCard(caps:Row[],h:ClashHooks):HTMLElement{
  const first=caps[0],id=`relax-${++relaxSerial}`;
  const words=el('small',{}),effect=el('p',{class:'relax-effect',role:'status'});
  const reason=el('textarea',{id:id+'-why',rows:2,required:true,minlength:3,class:'relax-reason'}) as HTMLTextAreaElement;
  const go=button('Relax for this rota',()=>save(),'secondary small',{disabled:true,why:'Give an amount and a reason first.'});
  const typed=el('input',{type:'number',id:id+'-n',min:0,step:'any',required:true}) as HTMLInputElement,typedWrap=el('div',{class:'relax-number'},el('label',{for:id+'-n',class:'relax-label'},'New limit'),typed);
  const person=(d:Row)=>(d.person_ids||[])[0] as string|undefined;
  let chosen:Row=caps[0],previewOutcome:ReadOutcome<Preview>|null=null,checking=false,turn=0;
  const seed=()=>previewOutcome&&previewOutcome.status!=='unavailable'?previewOutcome.data:null;
  const now=()=>seed()?.adjustment?.amount,amount=()=>now()!=null?Number(now())+1:typed.value===''?NaN:Number(typed.value);
  const sync=()=>{const a=now();typedWrap.hidden=checking||a!=null;
    words.textContent=[h.ruleName(first.rule_id),span(first.starts_on,first.ends_on),a!=null?`≤ ${Number(a)+1} instead of ${Number(a)===0?'not allowed':`≤ ${a}`} for one person`:'one person may work more'].filter(Boolean).join(' · ');
    const eff=seed()?.effect;
    effect.replaceChildren(...(checking?[el('span',{class:'spinner','aria-hidden':'true'}),'Checking…']
      :previewOutcome?.status==='unavailable'?[unavailableNote('the adjustment preview',previewOutcome.error,{retry:()=>read(),what:'adjustment preview',after:'Enter a limit and reason to submit; the server validates the change.',compact:true,stale:true})]
      :eff?.status==='unavailable'?[unavailableNote('the adjustment effect',eff.error,{retry:()=>read(),what:'adjustment effect',after:'You can still submit; the server validates the change.',compact:true,stale:true})]
      :eff?.status==='empty'?[icon('check'),el('span',{},'No change to current checks · approved with the rota')]
      :eff?.status==='loaded'?[icon(eff.data.added?'alert':'check'),el('span',{},el('strong',{},`Clears ${plural(eff.data.cleared,'check')}`),' · ',eff.data.added?plural(eff.data.added,'new must fix','new must fix'):'no new must fix',' · approved with the rota')]
      :[el('span',{},'Approved with the rota')]));
    effect.classList.toggle('bad',eff?.status==='loaded'&&!!eff.data.added);
    disabledWhy(go,checking?'Checking…':!(amount()>=0)?'Give an amount first.':reason.value.trim().length<3?'Give a reason (3 characters or more).':'');};
  // The first read also ranks every person in the clash (the same adjustment for each); later reads only re-check one.
  const read=(rank=false)=>{const mine=++turn;checking=true;previewOutcome=null;sync();
    void relaxPreview({...chosen,rule_id:String(chosen.rule_id)} as AdjustScope,person(chosen),h.workspace,rank&&caps.length>1?caps.map(person).filter((x):x is string=>!!x):[])
      .then(outcome=>{if(mine!==turn)return;previewOutcome=outcome;checking=false;if(outcome.status!=='unavailable'&&outcome.data.fit.length)ranked(outcome.data.fit);sync();})
      .catch(e=>{if(!sessionChanged(e))throw e;});};
  async function save(){if(!(amount()>=0))return;
    await relaxCommand(chosen as unknown as AdjustScope,person(chosen),seed()?.adjustment||null,h.workspace,amount(),reason.value.trim());await h.done();}
  reason.addEventListener('input',sync);typed.addEventListener('input',sync);
  const labels=caps.map((d,i)=>{
    const r=el('input',{type:'radio',name:id,value:String(i),...(i===0?{checked:true}:{})}) as HTMLInputElement;
    r.addEventListener('change',()=>{if(r.checked){chosen=d;read();}});
    return {pid:person(d),label:el('label',{class:'relax-person'},r,el('span',{},h.person(person(d)||'')),el('small',{}))};});
  const people=el('fieldset',{class:'relax-people'},el('legend',{class:'sr-only'},'Relax it for'),...labels.map(x=>x.label));
  /** The server's ranking: best fit first, each with what it would take and clear; the people it excluded last. */
  function ranked(fit:RankedFit[]){const rank=new Map(fit.map((f,i)=>[f.person_id,i]));
    for(const x of [...labels].sort((a,b)=>(rank.get(a.pid||'')??fit.length)-(rank.get(b.pid||'')??fit.length))){
      const f=fit.find(y=>y.person_id===x.pid);
      x.label.querySelector('small')!.textContent=f?[`${plural(f.eligible_open_places,'open place')} they can take`,f.cleared_checks?`clears ${f.cleared_checks}`:''].filter(Boolean).join(' · '):'Not a fit';
      people.append(x.label);}
    // The best fit becomes the choice (its own effect is read again) unless the coordinator already chose.
    const best=labels.find(x=>x.pid===fit[0].person_id),radio=best?.label.querySelector('input');
    if(radio&&!radio.checked&&turn===1){radio.checked=true;radio.dispatchEvent(new Event('change'));}}
  read(true);
  return el('li',{class:'relax'},el('div',{class:'relax-head'},el('strong',{},'Relax the cap for this rota'),words),people,
    typedWrap,el('label',{for:id+'-why',class:'relax-label'},'Reason'),reason,el('div',{class:'relax-foot'},effect,go));
}
/** The clash card (A3 under R4): the rules that cannot all hold side by side, the server's arithmetic when it proved
 *  it, then what you can do: relax the non-safety cap for this rota (D16), make more people eligible (only when people
 *  fail on eligibility alone), or open the two rules. A safety rule in the clash is said once: its places cannot be
 *  submitted open (D3). Only choices the server offers; never a relax for a safety kind (D7). */
export function clashCard(conflict:Row,h:ClashHooks):HTMLElement{
  const cause:Row|undefined=(conflict.causes||[])[0],rules=policies(cause);
  if(!cause||!conflict.proven)return el('section',{class:'auto-clash','aria-label':'Clash'},el('p',{class:'clash-math'},String(conflict.message||'')));
  // The rule's name once: the small line disambiguates source, line, comparison/slot and revision so "line 1" never collides.
  const card=(r:Row)=>{const title=String(r.name||h.ruleName(r.rule_id)),slot=slotWords(r.slot,r.comparison);
    const over=[h.ruleName(r.rule_id)||r.name,r.line!=null&&r.line>=0?`line ${r.line+1}`:'',slot,r.source_kind==='fact'?'Person fact':r.revision!=null?`rev ${r.revision}`:''].filter(x=>x&&x!==title).join(' · ');
    return el('div',{class:'clash-rule'},over?el('small',{},over):'',
    el('strong',{},title),
    el('span',{},...[dates(r.starts_on,r.ends_on),badge('Mandatory','ok'),r.safety?badge('Safety','neutral'):'',r.source_kind==='fact'?badge('Person fact','neutral'):''].filter(Boolean)));};
  const pair=rules.length===2?el('div',{class:'clash'},card(rules[0]),el('span',{class:'clash-vs'},'and'),card(rules[1])):rules.length?el('div',{class:'clash clash-many'},...rules.map(card)):'';
  const ev:Row=cause.evidence||{};
  // An established total says its sessions and caps; otherwise the cause's own sentence names the requirements that
  // cannot be met (where and when is the line above). The evidence's note on a total not established is never shown.
  const math=[ev.complete&&ev.required_places!=null&&ev.maximum_possible!=null?`${plural(Number(ev.required_places),'place')} needed, ${ev.maximum_possible} possible.`:'',String((ev.complete&&ev.message)||cause.message||'')].filter(Boolean).join(' ');
  const safe=rules.filter(r=>r.safety),decided=(cause.decisions||[]) as Row[],decisions:HTMLElement[]=[];
  const row=(title:string,sub:string,act:HTMLElement)=>el('li',{},el('span',{},el('strong',{},title),sub?el('small',{},sub):''),act);
  // One relax card per non-safety line (its people are the server's cap decisions for that line).
  const lines=new Map<string,Row[]>();
  for(const d of decided)if(d.kind==='propose_cap_change'&&!safe.some(r=>r.rule_id===d.rule_id)){const k=`${d.rule_id}|${d.line_id??d.line}`;lines.set(k,[...(lines.get(k)||[]),d]);}
  for(const caps of lines.values())decisions.push(relaxCard(caps,h));
  // The server's review_eligibility decision: the people in the clash, for a credentialer to check who may work it.
  const elig=decided.find(d=>d.kind==='review_eligibility'),who=(elig?.person_ids||[]) as string[];
  if(who.length)decisions.push(row('Review who is eligible',`${plural(who.length,'person','people')} in this clash · a credentialer decides`,
    button('Open People',()=>h.eligibility(who),'secondary small')));
  // One person's exception (the existing exception flow) and leaving the places open, where the server offers them.
  for(const d of decided)if(d.kind==='person_exception'&&!safe.some(r=>r.rule_id===d.rule_id)){const allow=h.exception?.(d);
    if(allow)decisions.push(row('Allow an exception',[h.person(String(d.person_id||(d.person_ids||[])[0]||'')),span(d.starts_on,d.ends_on)].filter(Boolean).join(' · '),allow));}
  if(h.leaveOpen&&decided.some(d=>d.kind==='leave_open'))decisions.push(row('Leave as open place','Everything else is filled; these places stay open for you',
    button('Leave as open place',()=>h.leaveOpen!(),'secondary small')));
  const open=decided.filter(d=>d.kind==='open_rule');
  if(open.length)decisions.push(row(open.length===2?'Open the two rules':'Open the rules','A permanent change goes through approval',
    el('span',{class:'actions'},...open.map(d=>{const rname=h.ruleName(d.rule_id),slot=slotWords(d.slot);
      const label=open.length>1?[rname||'Rule',d.line!=null?`line ${d.line+1}`:'',slot,d.source_kind==='fact'?'Person fact':d.policy_revision!=null?`rev ${d.policy_revision}`:''].filter(Boolean).join(' · '):'Open';
      return button(label,()=>h.openRule(d.rule_id,sourceTarget(d)),'secondary small',{'aria-label':`Open ${rname||'rule'}${d.line!=null?' line '+(d.line+1):''}${slot?' '+slot:''}`});}))));
  // Every further cause: what it is, where and when, and its smallest fix. Never show incomplete total-not-established jargon.
  const others=((conflict.causes||[]) as Row[]).slice(1).map(c=>{const at=where(c,h);
    const noteText=String(c.message||(c.evidence?.complete&&c.evidence?.message)||'These requirements cannot all be met together.');
    return el('li',{},el('span',{},el('strong',{},noteText),at?el('small',{},at):''),smallestFix(c,h)||'');});
  const at=where(cause,h);
  // The limit of the proof, in the server's words: these requirements are enough to conflict, not shown to be the only cause.
  return el('section',{class:'auto-clash','aria-label':'Clash'},pair,at?el('p',{class:'clash-where muted'},at):'',math?el('p',{class:'clash-math'},math):'',
    conflict.boundary?el('p',{class:'clash-bound muted'},String(conflict.boundary)):'',
    decisions.length?el('h3',{},'What you can do'):'',decisions.length?el('ul',{class:'decisions'},...decisions):'',
    ...safe.map(r=>el('p',{class:'clash-safety muted'},icon('shield'),`${r.name||h.ruleName(r.rule_id)} is a safety rule, so these places can’t be submitted open.`)),
    others.length?el('h3',{},`${plural(others.length,'more cause')}`):'',others.length?el('ul',{class:'decisions clash-causes'},...others):'');
}

export type ReconciliationSection='changed_facts'|'conflicting_placements';
export interface ReconciliationPage{receipt_id?:string|null;rows:Row[];total:number;offset:number;limit:number;has_more:boolean;attribution_complete?:boolean;current_fingerprint?:string}
export const RECONCILIATION_PAGE_SIZE=25;
const FACTS_PREVIEW_LIMIT=8,CONFLICTS_PREVIEW_LIMIT=3;

/** Read a page of pre-Apply input changes for a generation job (`GET /api/jobs/{id}/input-changes`). */
export async function readInputChanges(jobId:string,offset=0,limit=RECONCILIATION_PAGE_SIZE,reader:(path:string)=>Promise<Row>=get):Promise<ReconciliationPage>{
  const query=new URLSearchParams({offset:String(Math.max(0,offset)),limit:String(Math.max(1,Math.min(100,limit)))});
  const reply=await reader(`/api/jobs/${encodeURIComponent(jobId)}/input-changes?${query}`);
  const rows=Array.isArray(reply?.changes)?(reply.changes as Row[]):[];
  const total=Number(reply?.total??rows.length),at=Number(reply?.offset??offset),size=Number(reply?.limit??limit);
  return {rows,total,offset:at,limit:size,has_more:Boolean(reply?.has_more??at+rows.length<total),
    attribution_complete:reply?.attribution_complete as boolean|undefined,current_fingerprint:reply?.current_fingerprint as string|undefined};
}

/** Read a page of a stored reconciliation receipt section (`GET /api/jobs/{id}/reconciliation`). */
export async function readReconciliationPage(jobId:string,section:ReconciliationSection,offset=0,limit=RECONCILIATION_PAGE_SIZE,reader:(path:string)=>Promise<Row>=get):Promise<ReconciliationPage>{
  const query=new URLSearchParams({section,offset:String(Math.max(0,offset)),limit:String(Math.max(1,Math.min(100,limit)))});
  const reply=await reader(`/api/jobs/${encodeURIComponent(jobId)}/reconciliation?${query}`);
  const rows=Array.isArray(reply?.[section])?(reply[section] as Row[]):[];
  const total=Number(reply?.total??rows.length),at=Number(reply?.offset??offset),size=Number(reply?.limit??limit);
  return {receipt_id:(reply?.receipt_id as string|null|undefined)??null,rows,total,offset:at,limit:size,
    has_more:Boolean(reply?.has_more??at+rows.length<total)};
}

const FACT_KIND_LABELS:Record<string,string>={
  wish:'Wish',wishes:'Wish',wish_overrides:'Wish override',
  availability:'Absence or leave',availability_patterns:'Weekly availability',
  shifts:'Session',shift:'Session',assignments:'Assignment',
  policies:'Rule',policy:'Rule',exceptions:'Rule exception',live_safety:'Safety rule',
  people:'Person',memberships:'Rank',eligibilities:'Eligibility',grants:'Capability',
  rotations:'Rotation',programme_memberships:'Programme',mentorships:'Supervision',
  scheduling_facts:'Person fact',event_occurrences:'Event',tag_members:'Tag',
  publications:'Published rota',generation_options:'Auto-schedule options',
  department:'Department setting',organisation:'Organisation setting',
};
const CONFLICT_CODE_LABELS:Record<string,string>={
  CONTENT_CONFLICT:'Session changed since run',
  SESSION_NOT_EDITABLE:'Session is locked or closed',
  RECURRING_POOL_CHANGED:'Recurring pool changed',
  MANDATORY_CONFLICT:'Would break a mandatory rule',
  RECONCILIATION_UNRESOLVED:'Could not be verified safely',
};

export function factKindLabel(x:Row):string{
  const raw=String(x.source_kind||x.kind||'record');
  if(FACT_KIND_LABELS[raw])return FACT_KIND_LABELS[raw];
  return raw.replaceAll('_',' ').replace(/^./,c=>c.toUpperCase());
}
export function factActionLabel(x:Row):'Added'|'Removed'|'Changed'{
  return x.change==='added'?'Added':x.change==='removed'?'Removed':'Changed';
}
export function factWhen(x:Row,zone=departmentTimeZone()):{text:string;mono:boolean}{
  const at=x.at||x.changed_at;
  if(at)return {text:formatTime(at,zone),mono:true};
  const range=span(x.starts_on||x.first_day,x.ends_on||x.last_day);
  if(range)return {text:range,mono:false};
  if(x.start)return {text:formatDay(String(x.start),zone,true),mono:false};
  return {text:'',mono:false};
}
/** Plain sentence for one changed input fact (inline preview and docked paged list). */
export function factText(x:Row,person:(id:string)=>string):string{
  const rawKind=String(x.kind||'record');
  const what=String(x.description||x.summary||(rawKind==='wish'&&x.wish_kind?`${String(x.wish_kind).replaceAll('_',' ')} wish`:(rawKind==='shift'||rawKind==='shifts'?'session':rawKind.replaceAll('_',' '))));
  const who=String(x.person_name||(x.person_id?person(x.person_id):'')),by=x.actor?.display_name?String(x.actor.display_name):'';
  const verb=x.change==='added'?'added':x.change==='removed'?'removed':'changed',when=span(x.starts_on||x.first_day,x.ends_on||x.last_day);
  return by?`${by} ${verb} ${aOrAn(what)}${who&&who!==by?` for ${who}`:''}${when?`: ${when}`:''}`
    :`${what.replace(/^./,c=>c.toUpperCase())} ${verb}${[who,when].filter(Boolean).length?': '+[who,when].filter(Boolean).join(', '):''}`;
}
/** People named by a conflicting/omitted placement bundle. */
export function placementPeople(c:Row,r:Row,person:(id:string)=>string):string[]{
  const ids=new Set<string>();
  for(const id of (c.person_ids||[]) as string[])if(id)ids.add(String(id));
  for(const i of (c.addition_indexes||[]) as number[]){const id=r.additions?.[i]?.participant?.person_id;if(id)ids.add(String(id));}
  for(const k of (c.removal_indexes||[]) as number[]){const id=r.removals?.[k]?.person_id;if(id)ids.add(String(id));}
  return [...ids].map(id=>person(id)).filter(Boolean);
}
export function placementSummary(c:Row,r:Row,h:{person:(id:string)=>string;session:(id:string)=>string}):string{
  const people=placementPeople(c,r,h.person);
  return [people.join(', '),c.shift_id?h.session(c.shift_id):''].filter(Boolean).join(' on ');
}
export function placementChangeLabel(c:Row):string{
  const adds=((c.addition_indexes||[]) as number[]).length,rems=((c.removal_indexes||[]) as number[]).length;
  if(adds&&rems)return 'Replace';
  if(rems)return 'Remove';
  if(adds)return 'Add';
  return 'Change';
}
export function conflictReasonLabel(c:Row):string{
  const code=String(c.code||'');
  if(CONFLICT_CODE_LABELS[code])return CONFLICT_CODE_LABELS[code];
  return code?code.replaceAll('_',' ').toLowerCase().replace(/^./,ch=>ch.toUpperCase()):'Left out';
}
export function conflictDetail(c:Row):string{
  const rows=(c.findings||[]) as Row[];
  return rows.map(f=>String(f.message||f.detail?.display||'')).filter(Boolean).slice(0,2).join('; ');
}

/** A proposal the rota changed under (A4, maintenance): what changed, then how much of it still fits after the server checked it
 *  against the latest rota. Null when there is no receipt to show. */
export function inputsChanged(job:Row,f:RunFacts,h:{person:(id:string)=>string;session:(id:string)=>string;openChangedFacts?:()=>void;openConflictingPlacements?:()=>void}):{nodes:HTMLElement[];kept:number;additions:number[];removals:number[]}|null{
  const rec=f.reconciliation;if(!rec||!['ready','partial'].includes(rec.status))return null;
  const r:Row=job.result||{},total=(r.additions||[]).length+(r.removals||[]).length;
  const additions=(rec.addition_indexes||[]) as number[],removals=(rec.removal_indexes||[]) as number[],kept=additions.length+removals.length;
  const facts=(rec.changed_facts||[]) as Row[],zone=departmentTimeZone();
  const at=(x:Row)=>x.at||x.changed_at;
  const list=facts.length?el('ul',{class:'changed-list','aria-label':'What changed'},...facts.slice(0,FACTS_PREVIEW_LIMIT).map(x=>el('li',{},at(x)?el('span',{class:'mono'},formatTime(at(x),zone)):'',
    el('span',{},factText(x,h.person))))):'';
  const factTotal=Math.max(Number(rec.changed_fact_count)||0,facts.length),factShown=Math.min(FACTS_PREVIEW_LIMIT,facts.length),factRest=Math.max(0,factTotal-factShown);
  const more=factRest>0?(h.openChangedFacts
    ?el('p',{class:'hint'},button(factShown?`Show ${plural(factRest,'more change')}`:`Show all ${factTotal} changes`,()=>h.openChangedFacts!(),'link-button'))
    :el('p',{class:'muted'},`${plural(factRest,'more change')}.`)):'';
  const out=((rec.conflicting_placements||[]) as Row[]),left=Math.max(0,total-kept);
  const named=out.slice(0,CONFLICTS_PREVIEW_LIMIT).map(c=>placementSummary(c,r,h)).filter(Boolean);
  const conflictTotal=Math.max(Number(rec.conflicting_placement_count)||0,out.length),conflictShown=Math.min(CONFLICTS_PREVIEW_LIMIT,named.length),conflictRest=Math.max(0,conflictTotal-conflictShown);
  const conflictMore=conflictRest>0&&h.openConflictingPlacements
    ?button(conflictShown?`Show ${plural(conflictRest,'more omitted placement')}`:`Show all ${conflictTotal} omitted placements`,()=>h.openConflictingPlacements!(),'link-button'):'';
  return {kept,additions,removals,nodes:[outcome('warn','The rota changed during the run','The proposal was checked again against the latest rota.'),
    ...(list?[list]:[]),...(more?[more]:[]),
    outcome(left?'warn':'ok',`${kept} of ${plural(total,'change')} still fit`,left?`${left} ${left===1?'is':'are'} left out${named.length?': '+named.join(', '):''}.`:'',
      conflictMore,
      left&&rec.reconciliation_allowance_exhausted?`The check ran out of time, so ${left===1?'it was':'they were'} not applied and may still fit.`:'')]};
}

type PersonNamer=(kind:string,id:string)=>string;
type DecisionRow=LeadSelectedPerson|RotationSelectedPerson|DecisionSkippedPerson;
function decisionPersonName(row:DecisionRow,name?:PersonNamer):string{
  return row.display_name||(name?name('people',row.person_id):row.person_id);
}
function decisionPersonItem(row:DecisionRow,name?:PersonNamer):Child[]{
  const detail='message' in row?row.message:row.reasons.map(r=>r.message).join('; ');
  const tier=row.matched_tier_label?` (${row.matched_tier_label})`:'';
  return [bidi(decisionPersonName(row,name)),tier,detail?`: ${detail}`:''].filter(Boolean);
}
function decisionEntry(head:string,selected:DecisionRow[],skipped:DecisionRow[],name?:PersonNamer):HTMLElement{
  const parts:Child[]=[];
  if(head)parts.push(el('strong',{},head));
  const joinRows=(label:string,items:DecisionRow[])=>{
    if(!items.length)return;
    const nodes:Child[]=[];
    items.slice(0,6).forEach((item,idx)=>{
      if(idx>0)nodes.push(', ');
      nodes.push(...decisionPersonItem(item,name));
    });
    if(items.length>6)nodes.push(`, and ${items.length-6} more`);
    parts.push(el('div',{class:'muted'},`${label}: `,...nodes));
  };
  joinRows('Selected',selected);
  joinRows('Skipped',skipped);
  return el('li',{},...parts);
}
/** Structured placement & rotation rationale from CP-SAT summary (`skipped_priority_services`, `lead_decisions`,
 *  `rotation_decisions`). Returns null when all three lists are empty so existing summaries stay compact. */
export function solverRationale(job:Row,o:{zone?:string;name?:PersonNamer}={}):HTMLElement|null{
  const s=(job.result?.summary||{}) as GenerationSummary,zone=o.zone||departmentTimeZone();
  // A run stored before these lists existed has none of them.
  const skipped=s.skipped_priority_services||[],leads=s.lead_decisions||[],rotations=s.rotation_decisions||[];
  if(!skipped.length&&!leads.length&&!rotations.length)return null;
  const sections:HTMLElement[]=[];
  if(skipped.length){
    sections.push(el('section',{'aria-label':'Higher-priority services skipped'},
      el('h4',{},'Higher-priority services skipped'),
      el('ul',{class:'why-list'},...skipped.map(item=>{
        const svcs=item.service_names.length?item.service_names.join(', '):item.assignment_type_name||'';
        const head=[svcs,formatDay(item.start,zone,true),`Priority tier ${item.priority_tier}`].filter(Boolean).join(' · '),body=item.message;
        return el('li',{},head?el('strong',{},head):'',head&&body?' — ':'',body);
      }))));
  }
  if(leads.length){
    sections.push(el('section',{'aria-label':'Lead decisions'},
      el('h4',{},'Lead decisions'),
      el('ul',{class:'why-list'},...leads.map(item=>{
        const head=[item.assignment_type_name,formatDay(item.start,zone,true)].filter(Boolean).join(' · ');
        return decisionEntry(head,item.selected,item.skipped,o.name);
      }))));
  }
  if(rotations.length){
    sections.push(el('section',{'aria-label':'Rotation decisions'},
      el('h4',{},'Rotation decisions'),
      el('ul',{class:'why-list'},...rotations.map(item=>{
        const head=[item.rule_name,item.assignment_type_name,formatDate(item.day,zone)].filter(Boolean).join(' · ');
        return decisionEntry(head,item.selected,item.skipped,o.name);
      }))));
  }
  return el('details',{class:'auto-rationale'},el('summary',{},'Placement & rotation decisions'),...sections);
}
