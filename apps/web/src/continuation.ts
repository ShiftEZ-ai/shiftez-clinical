import type {ContinuationPreview,ContinuationPreviewInput,LiveChange} from './generated.js';

/** The review's chosen suggestions: absent means every one, as for Apply. */
export type Chosen={addition_indexes:number[];removal_indexes:number[]}|undefined;
type Draft={id:string;status?:unknown;archived_at?:unknown;context_draft_id?:unknown};

/** The drafts that read this one as their earlier draft for checks (workspace.context): the later drafts it continues into. */
export const laterDrafts=<T extends Draft>(rows:readonly T[],earlierId:string)=>
  rows.filter(w=>w.id!==earlierId&&w.status==='draft'&&!w.archived_at&&w.context_draft_id===earlierId);

/** The check's request: the same proposal payload Apply sends, with both drafts at the revisions the page holds. */
export function continuationInput(job:{id:string;workspace_id:string},chosen:Chosen,earlierRevision:number,laterId:string,laterRevision:number):ContinuationPreviewInput{
  return {proposal:{workspace_id:job.workspace_id,job_id:job.id,reason:'Checked the later draft before applying',...chosen},
    earlier_revision:earlierRevision,later_workspace_id:laterId,later_revision:laterRevision};
}

/** A result belongs to one proposal, one exact selection and both drafts at their revisions; any other key drops it. */
export const continuationKey=(input:ContinuationPreviewInput)=>{const p=input.proposal,sorted=(xs?:number[]|null)=>xs?[...xs].sort((a,b)=>a-b):null;
  return JSON.stringify([p.job_id,p.workspace_id,input.earlier_revision,input.later_workspace_id,input.later_revision,sorted(p.addition_indexes),sorted(p.removal_indexes)]);};

/** A live change to either draft clears the result; a pulse that names nothing (null) may have changed either. */
export const touchesDrafts=(changes:readonly LiveChange[]|null|undefined,ids:readonly string[])=>
  changes===null||!!changes?.some(c=>c.scope==='workspace'&&(c.id===null||ids.includes(c.id)));

export type ContinuationOutcome=ContinuationPreview['status']|'stale'|'proposal'|'allocation_quality_held'|'superseded'|'busy'|'error';
/** What the review says: the server's answer, or what a refusal asks of the coordinator. */
export function continuationOutcome(reply:ContinuationPreview|null,code?:string):ContinuationOutcome{
  if(reply)return reply.status;
  if(code==='STALE_REVISION'||code==='STALE_INPUTS')return 'stale';
  if(code==='RECONCILIATION_REQUIRED')return 'proposal';
  if(code==='ALLOCATION_QUALITY_HELD')return 'allocation_quality_held';
  if(code==='RUN_SUPERSEDED')return 'superseded';
  if(code==='CHECK_BUSY')return 'busy';
  return 'error';
}
