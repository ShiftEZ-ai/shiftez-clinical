/** Draft Snapshot words and order, one place for New rota and Refresh draft baseline. Pure, for Node tests. */
import type {
  BaselineDependency,
  BaselineDependencyMode,
  BaselineDependencySource,
  BaselineRefreshChange,
  BaselineRefreshFieldChange,
  BaselineSourceName,
  WorkspaceBaselineDependenciesPage,
} from './generated.js';

export type BaselineSource=BaselineSourceName;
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
export const changeLabel=(c:{source?:string;status:string;mandatory?:boolean;rule_changes?:{baseline_known:boolean}[]|null})=>{
  if(c.status!=='conflict'||c.source!=='rules')return CHANGE[c.status]||c.status;
  if(c.mandatory&&c.rule_changes?.some(rule=>!rule.baseline_known))return CHANGE.conflict;
  return c.mandatory?'Conflict · mandatory':'Conflict · advisory';};
/** The server requires this outcome for binding department changes and uncertain historical severity. */
export const SAFETY_DECIDED='Use department (required)';
export const UNDECIDED='Choose an outcome for each conflict';
export type ComparedValues<T>={baseline:T;department:T;draft:T;baseline_known:boolean};
export type BaselineField=BaselineRefreshFieldChange;
export type BaselineChange=BaselineRefreshChange;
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
    return {items,source:first.source,name:first.decision_group==='generation_defaults'?'score and auto-schedule defaults':baselineSourceLabel(first.decision_group||first.source),
      required,conflict,hasDecision:required||conflict||!!first.decision_group||items.some(c=>c.keep_available||c.settings_changes?.length)};
  });
}
/** A group can have both a confirmed change and missing historical values. Count only the confirmed changes. */
export function refreshPlan({changes=[],unknown_sources,unknown_omitted_sources=[]}:{changes?:{status:string}[];unknown_sources?:string[];unknown_omitted_sources?:string[]}){
  const count=changes.filter(c=>c.status!=='draft').length,missing=(unknown_sources??unknown_omitted_sources).map(baselineSourceLabel).join(', ');
  const apply=count>0||!!missing;
  return {count,missing,apply,decide:changes.some(c=>c.status==='conflict'),empty:apply?'':'No department changes since this baseline was saved'};
}
/** What the department changed, a line for each kind and way: "2 recurring sessions added: Monday clinic, Friday clinic".
 *  Only its own changes (not what this draft changed); a group the server sent without records is named whole. */
export function departmentChangeLines(changes:readonly BaselineChange[],counted:(list:string,n:number)=>string,shown=3):string[]{
  const kinds=new Map<string,{list:string;way:string;names:string[]}>(),lines:string[]=[];
  const add=(list:string,way:string,name:string)=>{const k=list+'|'+way,had=kinds.get(k)||{list,way,names:[]};had.names.push(name);kinds.set(k,had);};
  const way=(before:unknown,after:unknown)=>before==null&&after!=null?'added':before!=null&&after==null?'removed':'changed';
  for(const c of changes){
    if(c.status==='draft')continue;
    for(const r of c.catalogue_changes||[]){const n=r.fields.find(f=>f.field==='name');add(r.catalogue,n&&n.baseline_known?way(n.baseline,n.department):'changed',r.name);}
    for(const r of c.rule_changes||[])if(!r.baseline_known||JSON.stringify(r.baseline)!==JSON.stringify(r.department))add('policies',r.baseline_known?way(r.baseline,r.department):'changed',r.name);
    for(const f of c.settings_changes||[])add('settings','changed',f.label);
    if(!c.catalogue_changes?.length&&!c.rule_changes?.length&&!c.settings_changes?.length)lines.push(`${baselineSourceLabel(c.source)} changed`);
  }
  return [...[...kinds.values()].map(({list,way:how,names})=>`${counted(list,names.length)} ${how}: ${names.slice(0,shown).join(', ')}${names.length>shown?` and ${names.length-shown} more`:''}`),...lines];
}
/** Uncovered dates said as warnings beside New rota's dates; the rest fold into one quiet line. */
export const GAPS_SHOWN=2;
/** Days in no rota, nearest to the chosen days [from, to) first (ISO days, `to` exclusive); ties by start. */
export function nearestGaps<G extends {starts_on:string;ends_on:string}>(gaps:G[],from:string,to:string):G[]{
  const away=(g:G)=>g.ends_on<=from?Date.parse(from)-Date.parse(g.ends_on):Math.max(0,Date.parse(g.starts_on)-Date.parse(to));
  return [...gaps].sort((x,y)=>away(x)-away(y)||x.starts_on.localeCompare(y.starts_on));
}

/** The gaps without the `taken` days (all [starts_on, ends_on) in ISO days): what is left of each. A cut gap loses the
 *  name suggested for the whole of it. */
export function withoutDays<G extends {starts_on:string;ends_on:string;suggested_name?:string}>(gaps:readonly G[],taken:readonly {starts_on:string;ends_on:string}[]):G[]{
  return taken.reduce<G[]>((left,t)=>left.flatMap(g=>t.ends_on<=g.starts_on||t.starts_on>=g.ends_on?[g]:[
    ...(g.starts_on<t.starts_on?[{...g,suggested_name:undefined,ends_on:t.starts_on}]:[]),
    ...(t.ends_on<g.ends_on?[{...g,suggested_name:undefined,starts_on:t.ends_on}]:[])]),[...gaps]);
}

// Baseline evidence: the rows a baseline recorded, read page by page (GET …/baseline/dependencies).
export type EvidenceFilter={source:string;mode:string};
/** Every group a row can be recorded under: the New rota groups, the two always followed live, and derived inputs. */
export const EVIDENCE_SOURCES:readonly [BaselineDependencySource,string][]=[...BASELINE_SOURCES,
  ...(['people','calendars'] satisfies BaselineSource[]).map((s):[BaselineDependencySource,string]=>[s,baselineSourceLabel(s)]),['derived','Derived inputs']];
export const evidenceSourceLabel=(source:string)=>EVIDENCE_SOURCES.find(s=>s[0]===source)?.[1]||baselineSourceLabel(source);
/** Every mode in the contract: a new one fails the type check here. */
const MODES:Record<BaselineDependencyMode,string>={captured:'Captured',captured_safety:'Captured safety',live:'Live',
  safety_overlay:'Safety overlay',derived:'Derived'};
export const evidenceModeLabel=(mode:string)=>MODES[mode as BaselineDependencyMode]||mode;
/** The server's `captured` filter takes the captured safety rows with it, as its captured count does. */
export const EVIDENCE_MODES:readonly {value:string;label:string;hint?:string}[]=Object.entries(MODES)
  .map(([value,label])=>value==='captured'?{value,label,hint:'Includes captured safety'}:{value,label});
/** Kinds of row with no Configuration section of their own, in words; config_kinds.ts names the others. */
const EVIDENCE_KINDS:Record<string,string>={organisation:'organisation',departments:'department settings',memberships:'rank held',
  eligibilities:'service eligibility',grants:'skill held',closures:'closure',policies:'rule',exceptions:'rule exception',
  policy_seed_lines:'default rule line',source_bindings:'rule source',catalogue_conversions:'rule conversion',
  scheduling_facts:'scheduling fact',type_lead_ownership:'duty lead rule'};
/** The app's list for a kind of row: only duty types go by another name there. */
export const evidenceList=(kind:string)=>kind==='types'?'assignment_types':kind;
/** What a record with no name of its own is about, in reading order. */
const LINKS:readonly [string,string][]=[['person_id','people'],['mentor_id','people'],['policy_id','policies'],['category_id','categories'],
  ['capability_id','capabilities'],['service_id','services'],['programme_id','programmes'],['rotation_type_id','rotation_types'],['location_id','locations']];
export type EvidenceNames={
  /** A record this account already holds (never one the server withheld from it). */
  record:(list:string,id:string)=>Record<string,unknown>|undefined;
  /** Its name in the app's one wording. */
  named:(list:string,id:string)=>string;
  /** One item of a configuration kind, in words. */
  singular:(list:string)=>string};
/** A row in words. A record the lists no longer hold reads by its kind and a short reference, so rows stay apart. */
export function evidenceRow(row:BaselineDependency,{record,named,singular}:EvidenceNames):{title:string;detail:string}{
  const kind=String(row.metadata?.entity_kind||''),list=evidenceList(kind),id=String(row.row_id||'');
  const words=EVIDENCE_KINDS[kind]||singular(list),noun=words.charAt(0).toUpperCase()+words.slice(1),held=id?record(list,id):undefined;
  const linked=()=>LINKS.flatMap(([field,to])=>{const v=held?.[field];return typeof v==='string'&&record(to,v)?[named(to,v)]:[];}).join(' · ');
  const title=String(row.metadata?.label||row.metadata?.name||'')||(!held?'':held.name||held.display_name?named(list,id):linked());
  return title?{title,detail:noun}:{title:noun,detail:id?`Ref ${id.slice(0,8)}`:''};
}
/** The panel's two counts: the rows the filters match out of all of them, then all of them by mode. */
export function evidenceSummary({total,manifest}:Pick<WorkspaceBaselineDependenciesPage,'total'|'manifest'>,filtered:boolean){
  const all=manifest?.dependency_count??total,rows=`${all} ${all===1?'row':'rows'}`;
  const known=(manifest?.captured_count??0)+(manifest?.live_count??0)+(manifest?.safety_overlay_count??0)+(manifest?.derived_count??0);
  const other=manifest?Math.max(0,all-known):0;
  const modes:[number|undefined,string][]=[[manifest?.captured_count,'captured'],[manifest?.live_count,'live'],
    [manifest?.safety_overlay_count,'safety overlay'],[manifest?.derived_count,'derived'],[other,'other']];
  const split=modes.filter(([n])=>n).map(([n,word])=>`${n} ${word}`).join(' · ');
  return {count:filtered?`${total} of ${rows}`:rows,split:split&&`All rows: ${split}`};
}
export type EvidenceView={status:'loading'|'ready'|'failed'|'missing';rows:readonly BaselineDependency[];
  page:WorkspaceBaselineDependenciesPage|null;error?:unknown};
/** Reads the rows for one panel. The newest request alone draws; a failed page keeps the rows already read, and asking
 *  again reads that same page; a baseline replaced between two pages starts over rather than mixing two baselines.
 *  `outcome`: what a failed read means here ('ignore': the account or page it was for has gone). */
export function evidenceReader(read:(filter:EvidenceFilter,offset:number)=>Promise<WorkspaceBaselineDependenciesPage>,
  outcome:(error:unknown)=>'ignore'|'missing'|'failed',draw:(view:EvidenceView)=>void){
  let turn=0,filter:EvidenceFilter={source:'',mode:''},rows:BaselineDependency[]=[],page:WorkspaceBaselineDependenciesPage|null=null;
  const more=async():Promise<void>=>{
    const mine=++turn;draw({status:'loading',rows,page});
    try{
      const next=await read(filter,rows.length);
      if(mine!==turn)return;
      if(page&&next.manifest?.id!==page.manifest?.id){rows=[];page=null;return more();}
      rows=[...rows,...(next.items||[])];page=next;draw({status:'ready',rows,page});
    }catch(error){
      if(mine!==turn)return;
      const status=outcome(error);if(status==='ignore')return;
      if(status==='missing'){rows=[];page=null;}
      draw({status,rows,page,error});
    }
  };
  return {more,
    show(next:EvidenceFilter){filter={...next};rows=[];page=null;return more();},
    /** The rota has no baseline now (Undo of its capture): nothing to read. */
    none(){turn++;rows=[];page=null;draw({status:'missing',rows,page});},
    stop(){turn++;}};
}
