/** Draft Snapshot words and order, one place for New rota and Refresh draft baseline. Pure, for Node tests. */
import type {WorkspaceBaselineScope} from './generated.js';

export type BaselineSource=NonNullable<WorkspaceBaselineScope['sources']>[number];
/** Groups offered by the New rota form, in display order. A refresh can also report groups outside this selection. */
export const BASELINE_SOURCES:[BaselineSource,string][]=[
  ['duties','Duties and places'],
  ['rules','Rules and adjustments'],
  ['score','Score and fairness'],
  ['auto','Auto-schedule settings'],
  ['receipts','Scheduler version'],
  ['display','Display defaults'],
];
export const baselineSourceLabel=(source:string)=>BASELINE_SOURCES.find(s=>s[0]===source)?.[1]||source.charAt(0).toUpperCase()+source.slice(1);
/** A refresh row's state (workspace_baselines._diff) in words; a rules conflict says whether a mandatory or safety
 *  rule is in it. */
const CHANGE:Record<string,string>={department:'Department changed',draft:'Changed in this draft',same:'Same change in both',conflict:'Conflict'};
export const changeLabel=(c:{source?:string;status:string;mandatory?:boolean;rule_changes?:{baseline_known:boolean}[]})=>{
  if(c.status!=='conflict'||c.source!=='rules')return CHANGE[c.status]||c.status;
  if(c.mandatory&&c.rule_changes?.some(rule=>!rule.baseline_known))return CHANGE.conflict;
  return c.mandatory?'Conflict · mandatory':'Conflict · advisory';};
/** The server requires this outcome for binding department changes and uncertain historical severity. */
export const SAFETY_DECIDED='Use department (required)';
export const UNDECIDED='Choose an outcome for each conflict';
export type ComparedValues<T>={baseline:T;department:T;draft:T;baseline_known:boolean};
export type BaselineField=ComparedValues<unknown>&{field:string;label:string;both_limits?:boolean};
export type BaselineChange={source:string;status:string;snapshot_hash:string;department_hash:string;draft_hash:string;safety:boolean;mandatory:boolean;
  rule_changes?:(ComparedValues<string[]|null>&{id:string;name:string})[];
  settings_changes?:BaselineField[];
  catalogue_changes?:{name:string;fields:BaselineField[]}[];
  keep_available?:boolean;
  decision_group?:'generation_defaults'};
/** The server marks rows that Apply saves together. Any unavailable setting rules out Keep for that whole decision. */
export function reviewGroups(changes:BaselineChange[]){
  const groups=new Map<string,BaselineChange[]>();
  for(const change of changes){
    const key=change.decision_group??change.source;
    const items=groups.get(key);
    if(items)items.push(change);else groups.set(key,[change]);
  }
  return [...groups.values()].map(items=>{
    const first=items[0],required=items.some(c=>c.safety||c.keep_available===false||c.settings_changes?.some(s=>!s.baseline_known));
    const conflict=items.some(c=>c.status==='conflict');
    return {items,source:first.source,name:first.decision_group?'score and auto-schedule defaults':baselineSourceLabel(first.source),
      required,conflict,hasDecision:required||conflict||!!first.decision_group||items.some(c=>c.keep_available||c.settings_changes?.length)};
  });
}
/** A group can have both a confirmed change and missing historical values. Count only the confirmed changes. */
export function refreshPlan({changes=[],unknown_sources,unknown_omitted_sources=[]}:{changes?:{status:string}[];unknown_sources?:string[];unknown_omitted_sources?:string[]}){
  const count=changes.filter(c=>c.status!=='draft').length,missing=(unknown_sources??unknown_omitted_sources).map(baselineSourceLabel).join(', ');
  const apply=count>0||!!missing;
  return {count,missing,apply,decide:changes.some(c=>c.status==='conflict'),empty:apply?'':'No department changes since this baseline was saved'};
}
/** Uncovered dates said as warnings beside New rota's dates; the rest fold into one quiet line. */
export const GAPS_SHOWN=2;
/** Days in no rota, nearest to the chosen days [from, to) first (ISO days, `to` exclusive); ties by start. */
export function nearestGaps<G extends {starts_on:string;ends_on:string}>(gaps:G[],from:string,to:string):G[]{
  const away=(g:G)=>g.ends_on<=from?Date.parse(from)-Date.parse(g.ends_on):Math.max(0,Date.parse(g.starts_on)-Date.parse(to));
  return [...gaps].sort((x,y)=>away(x)-away(y)||x.starts_on.localeCompare(y.starts_on));
}
