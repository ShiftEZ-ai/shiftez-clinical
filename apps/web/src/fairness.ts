import {EXPORTS_UNLINKED_LINE} from './terms.js';
import {skeleton,observeSize} from './loading.js';
import {el,svg,sparkline,legend,icon,select,field,inlineCheck,multiPick,button,iconButton,helpButton,popover,closeOrphanPopover,keepFocus,footerStatus,empty,emptyLine,note,badge,sectionHead,panelSearch,showDialog,readFailed,couldntLoad,table,dateUnits,formatDate,formatTime,formatDay,labelOf,plural,withIcon,check,notify,reportError,alive,WEEKDAYS,departmentTimeZone,type Child,type Choice,type Field,CAPABILITY,departmentToday} from './dom.js';
import {describePerson,nameText,personName,shownName,fullName,fullNameOf} from './person_label.js';
import {dateRange,dateValue,dayOf,lastDayIncluded,showDay,lastIncludedDate} from './date_picker.js';
import {request,keptRead,keptAnswers,sessionChanged,type KeptReadOptions,type ApiError,type Undone} from './api.js';
import {conditionBuilder,conditionsSummary,conditionsText,scopeAsConditions,RULE_FIELDS,SESSION_FIELDS,type ConditionField} from './conditions.js';
import {type Context} from './forms.js';
import {ruleConditionFields} from './form_facts.js';
import {tagLabel} from './tags.js';
import {readViews,openingView,savedViewItems,collectionToolbar,keepPageState,keptPageState,type BuiltinView,type SavedView} from './table_view.js';
import {tableColumnMenus} from './table_menu.js';
import {recordMatcher,type SearchOptions} from './search.js';
import {scoreWhy,scoreTone,COMPONENT_LABELS} from './score.js';
import {levelWords} from './rule_numbers.js';
import {dockPanel} from './side_panel.js';
import {goalDates,goalPeriodWords,METRIC_WORDS,UNIT_ONE} from './balance_goal.js';
import {periodNav} from './planner_week.js';
import {FAIRNESS_SESSIONS_LIMIT,type Conditions,type FairnessViewSettings} from './generated.js';
import {RULE_CATALOGUE_V2} from './generated_tables.js';
import type {Row} from './types.js';
import {popup} from './dom.js';  // what a button opens (UX › controls S4)
import {LONG_LIST} from './picker.js';

/* The fairness dashboard: schedule score and its trend, Balance goals, each person's share of any measure against
 * their expected band, monthly overtime and lead-turn trends, and the exposure matrix. Every number comes from
 * /api/fairness/* (packages/domain/fairness.py and score.py); this module only draws it. Staff see what the API
 * returns for them: their own rows. Charts are plain HTML/SVG with numbers in text, never colour alone. */

export interface FairnessLinks {publication?:(id:string)=>void;  // absent: the viewer cannot open published rotas
  /** R-3: the rota in focus (the one the Schedule last opened), for the goals' default month. */focus?:()=>Row|null;
  /** Shared Insights Version scope control lifted into the top bar across Fairness, Workload and Exports. */scopeControl?:Child;
  /** The published rota that control shows: a rota it does not show is named beside its figures. */version?:()=>Row|undefined;
  /** Called when Fairness changes the active Insights month or period so Workload/Exports follow it. */onPeriodChange?:()=>void;}
type Section='score'|'goals'|'distribution'|'people'|'trends'|'exposure';
type Period='last_3_months'|'last_6_months'|'last_12_months'|'this_year'|'next_3_months'|'custom';
// Count only one kind of session (the ledger keeps one filter per key): duty types, clinics or locations. `within`: a
// location counts the locations inside it too. `trend_who`: the people drawn as lines (none: the furthest from share).
type View={period:Period;starts_on?:string|null;ends_on?:string|null;who?:Conditions|null;metric:string;assignment_type_ids:string[];service_ids:string[];
  location_ids:string[];within:boolean;group_by:string;rows?:Conditions|null;cols?:Conditions|null;trend_who?:Conditions|null;pairing:'present'|'supervised';
  sort:'name'|'value'|'gap';hidden:Section[];density:'comfortable'|'compact'};
type WorkFilter='assignment_type_ids'|'service_ids'|'location_ids';

// The measures the page offers, in order: exactly the contract's (an unknown or missing key fails the build).
const SHOWN:Record<NonNullable<FairnessViewSettings['metric']>,0>={duties:0,hours:0,session_units:0,weekends:0,overtime_duties:0,overtime_hours:0,lead_turns:0,
  supervision:0,wishes_granted:0,wishes_declined:0,wishes_submitted:0};
export const MEASURES:Choice[]=(Object.keys(SHOWN) as (keyof typeof SHOWN)[]).map(value=>({value,label:METRIC_WORDS[value]}));
const WISH=(m:string)=>m.startsWith('wishes_');
/** How a distribution's expected share is worked out, from its `basis` (a goal's own, or the reference's) and a goal's
 *  share_by, groups (comparison: the catalogue's words) and window. */
const SHARED_BY:Record<string,string>={available_days:'Shared by days each person is available',offered:'Shared by overtime each person offered',
  supervisable_sessions:'Shared by sessions each person can supervise',equal:'Shared equally'};
const GROUP_WORDS=RULE_CATALOGUE_V2.find(e=>e.id==='fair_share')?.setting_option_labels?.comparison||{};
const AIM_WORDS=RULE_CATALOGUE_V2.find(e=>e.id==='fair_share')?.setting_option_labels?.aim||{};
const basisWords=(d:Row)=>d.basis==='goal'?[SHARED_BY[d.share_by]||'',GROUP_WORDS[d.comparison]||''].filter(Boolean).join(' · ')
  :`Shared by ${d.basis==='reference_offered'?'overtime each person offered':'days each person is available'}`;
/** The figure each person's goal share is worked out from, as a table column (equal shares have none). */
const BASIS_COLUMN:Record<string,[string,string,number]>={available_days:['Days available','available_days',0],offered:['Overtime offered (h)','overtime_offered_hours',1],
  supervisable_sessions:['Sessions they can supervise','supervisable_sessions',0]};
/** A goal named once ("Weekly clinical target", never "… target target"). */
const goalName=(goal:Row)=>String(goal.name||'').trim().replace(/\b(\w+) \1$/i,'$1');
// Rotas are published ahead of today, so the "past" periods also take in next month.
const PERIODS:Choice[]=[{value:'last_3_months',label:'Past 3 months + next month'},{value:'last_6_months',label:'Past 6 months + next month'},{value:'last_12_months',label:'Past 12 months + next month'},
  {value:'this_year',label:'This year'},{value:'next_3_months',label:'Next 3 months'},{value:'custom',label:'Custom dates'}];
// Group by who people are or by what the work was: the condition fields (one list of names for the whole app).
const GROUPS:Choice[]=[{value:'',label:'No grouping'},...RULE_FIELDS.filter(f=>!['person_ids','usual_assignee_ids','date_set_ids','date'].includes(f.key)).map(f=>({value:f.key,label:f.label,group:SESSION_FIELDS.includes(f.key)?'What the work was':'Who they are'}))];
const WORK:WorkFilter[]=['assignment_type_ids','service_ids','location_ids'];
const fieldLabel=(k:string)=>RULE_FIELDS.find(f=>f.key===k)?.label||k;
const SECTIONS:[Section,string][]=[['score','Schedule score'],['goals','Balance goals'],['distribution','Distribution'],['people','Trends per person'],['trends','Overtime & team lead turns'],['exposure','Exposure']];
/** What answers first; every other section is a part of Look closer. */
const LEAD:Section[]=['goals','score'];
/** A section's name in a sentence ("Couldn’t load balance goals."). */
const sectionName=(k:Section)=>SECTIONS.find(([s])=>s===k)![1].toLowerCase();
/** Lines drawn at most: more is noise; the rest stay in the table. */
export const TREND_LINES=8;
const PERSON_FIELDS=new Set(['person_ids','category_ids','capability_ids','programme_ids','rotation_type_ids','cohort_ids','tags','eligible_service_ids']);
const DEFAULT:View={period:'last_12_months',metric:'duties',assignment_type_ids:[],service_ids:[],location_ids:[],within:true,group_by:'',pairing:'present',sort:'gap',hidden:[],density:'comfortable',who:null,rows:null,cols:null,trend_who:null};
const measureLabel=(m:string)=>METRIC_WORDS[m as keyof typeof METRIC_WORDS]||m;
/** A number with its unit in singular/plural agreement ("1 duty", "2 duties", "12 h"). */
export const countUnit=(n:number|null|undefined,unit:string|null|undefined,d=1)=>{
  if(n==null)return '—';
  const rounded=Math.round(n*10**d)/10**d,u=(unit||'').trim();
  return u?plural(rounded,UNIT_ONE[u]||u,u):String(rounded);
};
const num=(n:number|null|undefined,d=1)=>countUnit(n,null,d);
const signed=(n:number,d=1)=>(n>0?'+':n<0?'−':'±')+num(Math.abs(n),d);

export type GoalLabelLookup=(fieldKey:string,value:string)=>string;
const AIM_LABEL:Record<string,string>={equal_share:'Equal share',target:'Target',max_min:'Lift lowest share',min_per_pair:'Minimum per pair',workload_spread:'Workload spread',
  ...(AIM_WORDS as Record<string,string>)};
const DIST_LABEL:Record<string,string>={people:'Across people',share:'Share of duties',period_spread:'Spread over time',pair_limit:'Pair limit'};
const SLOT_LABEL:Record<string,string>={min:'Minimum',max:'Maximum',target:'Target',apply:'Applied rule'};
const PAIRING_LABEL:Record<string,string>={present:'On the same session',supervised:'Named supervisor'};
const hasLabelPart=(text:string,part:string)=>{const needle=part.trim().toLocaleLowerCase();
  return !!needle&&text.split(' · ').some(seg=>seg.trim().toLocaleLowerCase()===needle);};
// G-03: goals sharing a rule's name (one per line of a Fair share rule) are told apart by their audience (the server's
// audience_label: "Senior staff · Duties"), the rule's own name then beside the strength.
const byAudience=(goal:Row,all:Row[])=>!!goal.audience_label&&new Set(all.filter(x=>goalName(x)===goalName(goal)).map(x=>x.audience_label)).size>1;
const goalTitle=(goal:Row,all:Row[])=>byAudience(goal,all)?`${goal.audience_label} · ${measureLabel(goal.metric)}`:goalName(goal);
const goalPeriod=(goal:Row,zone?:string)=>{const a=goal.starts_on||goal.period_start,b=goal.ends_on||goal.period_end;
  return a&&b?goalDates(a,b,zone):'';};
const weekdayWord=(value:unknown)=>{const s=String(value??'').trim();if(/^[0-6]$/.test(s))return WEEKDAYS[Number(s)];
  const lower=s.toLocaleLowerCase();return WEEKDAYS.find(d=>d.toLocaleLowerCase()===lower||d.slice(0,3).toLocaleLowerCase()===lower)||s;};
const resolveField=(resolve:GoalLabelLookup,field:string,value:unknown):string=>{const s=String(value??'').trim();if(!s)return '';
  return field==='weekday'||field==='weekdays'?weekdayWord(s):resolve(field,s).trim()||s;};
const listOf=(v:unknown):string[]=>Array.isArray(v)?v.map(x=>String(x??'').trim()).filter(Boolean):v!=null&&v!==''?[String(v).trim()].filter(Boolean):[];
const uniqueJoin=(parts:string[],sep=', ')=>[...new Set(parts.filter(Boolean))].join(sep);
const conditionPart=(v:unknown,resolve:GoalLabelLookup):string=>{
  if(!v)return '';if(typeof v==='string')return v.trim();if(typeof v!=='object')return '';
  const row=v as Row;if(Array.isArray(row.conditions))return conditionsSummary(row as unknown as Conditions,resolve);
  const asTree=scopeAsConditions(row);return asTree?conditionsSummary(asTree,resolve):'';
};
const scopeSources=(g:Row):Row[]=>[g,g.scope,g.where,g.rule,g.definition?.scope,g.definition?.rule]
  .filter((x):x is Row=>!!x&&typeof x==='object'&&!Array.isArray(x));
const fieldListFact=(field:string,keys:string[],resolve:GoalLabelLookup)=>(g:Row)=>{
  for(const src of scopeSources(g))for(const k of keys){const ids=listOf(src[k]);if(ids.length)return uniqueJoin(ids.map(v=>resolveField(resolve,field,v)));}
  return '';
};
const goalBucket=(g:Row,resolve:GoalLabelLookup):string=>{
  const raw=g.count_bucket;if(!Array.isArray(raw)||!raw.length)return '';
  const atoms=raw.map(entry=>Array.isArray(entry)?[String(entry[0]??''),String(entry[1]??'')]:['',''])
    .filter(([,val])=>!!val).map(([k,val])=>[k.includes(':')?k.slice(k.lastIndexOf(':')+1):k,val] as const);
  return uniqueJoin(atoms.filter(([k])=>k!=='group').map(([field,val])=>resolveField(resolve,field,val)),' · ');
};
const goalTimeWindow=(g:Row):string=>{
  for(const src of scopeSources(g)){
    if(typeof src.time_window==='string'&&src.time_window.trim())return src.time_window.trim();
    const a=String(src.start_time??src.time_start??'').trim(),b=String(src.end_time??src.time_end??'').trim();
    if(a&&b)return `${a}–${b}`;
  }
  return '';
};
const goalWeekendDef=(g:Row):string=>{
  const r=(g.rule||g.definition?.rule||g) as Row;
  const start=g.weekend_start??r.weekend_start,days=g.weekend_days??r.weekend_days;
  if(start==null&&days==null)return '';
  const head=start!=null?weekdayWord(start):'Weekend';
  return days!=null?`${head} (${plural(Number(days),'day')})`:head;
};
const unitFact=(g:Row)=>{const u=String(g.unit||'').trim();return !u?'':u==='h'?'Hours':u[0].toUpperCase()+u.slice(1);};
const periodCadence=(g:Row,zone?:string)=>{
  if(g.period_label&&String(g.period_label).trim())return String(g.period_label).trim();
  const r=(g.rule||g.definition?.rule||g) as Row;
  const p=String(g.period||r.period||'').trim();
  const days=g.period_days??r.period_days,months=g.period_months??r.period_months;
  return goalPeriodWords({period:p||((days||months)?'rolling':''),period_days:days,period_months:months,
    starts_on:g.starts_on??g.period_start??r.starts_on,ends_on:g.ends_on??g.period_end??r.ends_on},'label',zone);
};
const targetNumber=(g:Row):number|null=>{
  const r=(g.rule||g.definition?.rule||g) as Row;
  const explicit=g.amount??g.target_amount??g.target??g.target_share??r.amount??r.target_amount??r.target??r.target_share;
  if(explicit!=null&&explicit!==''&&!Number.isNaN(Number(explicit)))return Number(explicit);
  if(g.aim==='target'||g.aim==='min_per_pair'||g.quota_target){
    const rows=(g.pairs?.length?g.pairs:g.people) as Row[]|undefined;
    if(rows?.length){const vals=[...new Set(rows.map(x=>x.expected).filter((x):x is number=>x!=null&&!Number.isNaN(Number(x))))];
      if(vals.length===1)return Number(vals[0]);}
  }
  return null;
};
const aimFact=(g:Row)=>{const a=String(g.aim||'').trim(),amt=targetNumber(g);
  if(a==='target'&&amt!=null)return `Target ${countUnit(amt,g.unit)}`;
  if(a==='min_per_pair'&&amt!=null)return `At least ${countUnit(amt,g.unit)} per pair`;
  return AIM_LABEL[a]||'';};
const targetFact=(g:Row)=>{const amt=targetNumber(g);if(amt==null)return '';
  const r=(g.rule||g.definition?.rule||g) as Row;
  if(g.target_share!=null||r.target_share!=null)return `Target share ${num(amt)}`;
  return g.aim==='min_per_pair'?`At least ${countUnit(amt,g.unit)} per pair`:`Target ${countUnit(amt,g.unit)}`;};
const distFact=(g:Row)=>{const d=String(g.distribution||'').trim();
  if(d==='period_spread')return g.distribution_period==='rota'?'Spread across the rota':'Spread by week';
  return DIST_LABEL[d]||'';};
const createdFact=(g:Row,zone?:string,withTime=false)=>{
  const raw=g.created_at||g.effective_from||g.updated_at;if(!raw)return '';
  const s=String(raw).trim();if(!/^\d{4}-\d{2}-\d{2}/.test(s))return `Added ${s}`;
  return withTime&&/[T ]\d/.test(s)?`Added ${formatDate(s,zone)}, ${formatTime(s,zone||departmentTimeZone())}`:`Added ${formatDate(s.slice(0,10),zone)}`;
};
const shortIdTokens=(raws:string[]):string[]=>{
  const nonEmpty=raws.filter(Boolean);if(new Set(nonEmpty).size<=1)return raws.map(()=>'');
  let common=nonEmpty[0];
  for(const s of nonEmpty.slice(1)){let i=0;while(i<common.length&&i<s.length&&common[i]===s[i])i++;common=common.slice(0,i);}
  const cut=Math.max(common.lastIndexOf(':'),common.lastIndexOf('-'),common.lastIndexOf('/'));
  const prefix=cut>=0?common.slice(0,cut+1):'';
  const stripped=raws.map(s=>s?s.slice(prefix.length)||s:'');
  const firstPart=stripped.map(s=>s.includes(':')?s.split(':')[0]:s);
  const base=new Set(firstPart.filter(Boolean)).size===new Set(nonEmpty).size?firstPart:stripped;
  const maxLen=Math.max(...base.map(s=>s.length));
  if(maxLen<=12)return base;
  for(let len=8;len<=maxLen;len+=2){
    const cand=base.map(s=>s?s.slice(0,len).replace(/[-:/]+$/,''):'');
    if(new Set(cand.filter(Boolean)).size===new Set(nonEmpty).size)return cand;
  }
  return base;
};
/** D-096: one name per goal, the same on its card and in Compare with: its title, then only while goals still collide,
 *  the distinguishing scope (audience, count bucket, duty types, clinics, locations, where/when), measure (metric, unit,
 *  aim/target, share, comparison, distribution, strength), period (cadence, dates, history), and — only when truly
 *  identical across every domain attribute — version, added date, or a short rule/goal ID (never bare "(1)"/"(2)"). */
export function goalLabels(all:Row[],resolve:GoalLabelLookup=(_field,value)=>value,zone?:string):Map<Row,string>{
  const label=new Map(all.map(g=>[g,goalTitle(g,all)]));
  const facts:((g:Row)=>string)[]=[
    g=>String(g.audience_label||'').trim(),
    g=>goalBucket(g,resolve),
    g=>String(g.where_label||g.what_label||g.scope_label||'').trim(),
    fieldListFact('assignment_type_ids',['assignment_type_ids','assignment_type_id','duty_type_ids','duty_types'],resolve),
    fieldListFact('service_ids',['service_ids','service_id','services','clinics'],resolve),
    fieldListFact('location_ids',['location_ids','location_id','locations'],resolve),
    g=>conditionPart(g.where,resolve)||conditionPart(g.what,resolve)||conditionPart(g.within,resolve)||conditionPart(g.scope,resolve)||conditionPart(g.definition?.scope,resolve),
    g=>conditionPart(g.who,resolve),
    fieldListFact('category_ids',['category_ids','category_id','categories','ranks'],resolve),
    fieldListFact('capability_ids',['capability_ids','capability_id'],resolve),
    fieldListFact('programme_ids',['programme_ids','programme_id'],resolve),
    fieldListFact('rotation_type_ids',['rotation_type_ids','rotation_type_id'],resolve),
    fieldListFact('cohort_ids',['cohort_ids','cohort_id'],resolve),
    fieldListFact('tags',['tags'],resolve),
    fieldListFact('person_ids',['person_ids','person_id'],resolve),
    g=>{const p=conditionPart(g.partners??g.rule?.partners??g.definition?.rule?.partners,resolve);return p?`With ${p}`:'';},
    g=>PAIRING_LABEL[String((g.pairing??g.rule?.pairing??g.definition?.rule?.pairing)||'')]||'',
    g=>String(g.when_label||'').trim()||conditionPart(g.when,resolve),
    fieldListFact('weekdays',['weekdays','weekday'],resolve),
    goalTimeWindow,
    fieldListFact('date_set_ids',['date_set_ids','date_set_id'],resolve),
    goalWeekendDef,
    g=>g.metric?measureLabel(String(g.metric)):'',
    unitFact,
    g=>periodCadence(g,zone),
    g=>goalPeriod(g,zone),
    aimFact,
    targetFact,
    g=>SHARED_BY[String(g.share_by)]||'',
    g=>String((GROUP_WORDS as Record<string,string>)[String(g.comparison)]||''),
    g=>typeof g.balance_between_people==='boolean'?(g.balance_between_people?'Balanced across people':'Own target only'):'',
    distFact,
    g=>g.distribution_period==='rota'?'Across the rota':g.distribution_period==='week'?'By week':'',
    g=>typeof g.quota_target==='boolean'?(g.quota_target?'Target rule':'Fair share rule'):'',
    g=>SLOT_LABEL[String(g.slot||'')]||'',
    g=>g.history_starts_on&&g.history_ends_on?`History ${formatDate(g.history_starts_on,zone)} – ${formatDate(lastIncludedDate(g.history_ends_on),zone)}`:'',
    g=>typeof g.history==='boolean'?(g.history?'With history':'This rota only'):'',
    g=>g.strength?levelWords(String(g.strength)):'',
    g=>g.weight!=null&&!Number.isNaN(Number(g.weight))?`Weight ${num(Number(g.weight))}`:'',
    g=>{const v=g.version??g.policy_version??g.revision;return v!=null&&v!==''?`Version ${v}`:'';},
    g=>createdFact(g,zone,false),
    g=>createdFact(g,zone,true),
  ];
  const groupAlike=()=>{const alike=new Map<string,Row[]>();for(const g of all)alike.set(label.get(g)!,[...(alike.get(label.get(g)!)||[]),g]);return alike;};
  for(const fact of facts){
    for(const same of groupAlike().values()){
      if(same.length<2)continue;
      const values=same.map(g=>fact(g).trim());
      const next=same.map((g,i)=>{const cur=label.get(g)!,f=values[i];return f&&!hasLabelPart(cur,f)?`${cur} · ${f}`:cur;});
      if(new Set(next).size>1)same.forEach((g,i)=>label.set(g,next[i]));
    }
  }
  for(const idKey of ['policy_id','line_id','goal_id','id'] as const){
    for(const same of groupAlike().values()){
      if(same.length<2)continue;
      const tokens=shortIdTokens(same.map(g=>String(g[idKey]??'').trim()));
      const next=same.map((g,i)=>{const cur=label.get(g)!,t=tokens[i];return t?`${cur} · ID ${t}`:cur;});
      if(new Set(next).size>1)same.forEach((g,i)=>label.set(g,next[i]));
    }
  }
  return label;
}
/** A Compare-with option label: keeps the card's exact name, appending the measure only when not already named. */
export const goalOptionLabel=(goal:Row,label:string,all:Row[])=>{
  const m=goal.metric?measureLabel(String(goal.metric)):'';
  return !m||byAudience(goal,all)||hasLabelPart(label,m)?label:`${label} · ${m}`;
};

type Saved={fairness:View};
// maintenance: answers are kept per URL across rebuilds of the page (api.ts keptRead). The rota list and the goals follow the
// rota in focus, a draft too, and so do a goal's own figures: any change drops them. Every other answer counts published rotas only: a draft's own change
// (scope workspace, an auto-schedule's jobs) keeps it. shortcut: 24 newest answers in each; past that, the oldest read again.
const FOLLOWS_DRAFTS=/^\/api\/(?:home\/rotas\?|fairness\/goals(?:\?|$)|fairness\/distribution\?(?:.*&)?goal_id=)/;
const DRAFT_READS:KeptReadOptions={keepScopes:[],cap:24},PUBLISHED_READS:KeptReadOptions={keepScopes:['workspace','jobs'],cap:24};
const readsOf=(path:string)=>FOLLOWS_DRAFTS.test(path)?DRAFT_READS:PUBLISHED_READS;
/** The page's one read of a URL: kept, or shared while on its way. (Exported for tests/test_client_fairness_reads.py.) */
export const fairnessRead=(path:string):Promise<Row>=>keptRead<Row>(path,signal=>request<Row>(path,{signal}),readsOf(path)).p;
// `find`: the people search over the Distribution list (not part of a saved view).
// `goalPick`: the goal the Distribution shows (its own figures), '' for the reference, null while nobody chose: then the
// goal the page leads with, or the one that counts the Measure once somebody chose it (`measureChosen`), so the page
// never holds two standards. This visit only.
let view:View={...DEFAULT},viewId='',preset='',saved:SavedView<Saved>[]|null=null,find='',findOptions:SearchOptions|undefined,goalPick:string|null=null,measureChosen=false;
/** R-3: the month whose rota the score and Balance goals show ('YYYY-MM'; '' = the rota in focus, else this month). */
let rotaMonth='';
let periodChosen=false;
/** Sign-out: forget the chosen view and the saved views (they belong to the account). */
export function resetFairness(){view={...DEFAULT};viewId='';preset='';saved=null;find='';findOptions=undefined;goalPick=null;measureChosen=false;rotaMonth='';periodChosen=false;}
/** Shared Insights period snapshot read by Workload and Exports so all three Insights tabs open on the same period. */
export interface InsightsPeriodState{month:string;explicitMonth:boolean;period:[string,string];explicitPeriod:boolean;}
export function insightsPeriod(today=departmentToday(),focusStartsOn?:string|null):InsightsPeriodState{
  const month=rotaMonth||String(focusStartsOn||'').slice(0,7)||today.slice(0,7);
  return {month,explicitMonth:Boolean(rotaMonth),period:periodDates(view,today),explicitPeriod:periodChosen||Boolean(viewId)};
}
/** Keep Fairness's month aligned when the user switches published version on Workload or Exports. */
export function setInsightsMonth(month:string):void{
  if(/^\d{4}-\d{2}$/.test(month))rotaMonth=month;
}
/** A checked Undo must replace this dashboard's own view and list cache before redraw. */
export function restoreFairnessViews(done:Undone){
  for(const item of done){
    const restored=item.kind.startsWith('table_view.')&&item.result?.view;
    if(!restored||restored.table_key!=='fairness')continue;
    view=normal(restored.definition.fairness);viewId=restored.id;preset='';saved=null;rotaMonth='';
  }
}
const clone=(v:View):View=>JSON.parse(JSON.stringify(v));
/** A view as the server keeps it (defaults filled, unset dates null), so saved and current compare equal. */
const normal=(v:Partial<View>|undefined):View=>{const x={...DEFAULT,starts_on:null,ends_on:null,...clone((v||{}) as View)};return Object.fromEntries(Object.keys(x).sort().map(k=>[k,(x as Record<string,unknown>)[k]??null])) as unknown as View;};
/** The chosen period as [first day, day after the last], in the department's time zone. */
export function periodDates(v:Pick<View,'period'|'starts_on'|'ends_on'>,today:string):[string,string]{
  const y=+today.slice(0,4),m=+today.slice(5,7),month=(yy:number,mm:number)=>new Date(Date.UTC(yy,mm-1,1)).toISOString().slice(0,10);
  const back=(n:number):[string,string]=>[month(y,m-n+1),month(y,m+2)];
  switch(v.period){
    case 'last_3_months':return back(3);case 'last_6_months':return back(6);case 'this_year':return [`${y}-01-01`,`${y+1}-01-01`];
    case 'next_3_months':return [month(y,m),month(y,m+3)];case 'custom':return [v.starts_on||month(y,m-11),v.ends_on||month(y,m+1)];
    default:return back(12);
  }
}

/** Query string for the dashboard reads; wish measures are never filtered by duty type or clinic (the API refuses). */
/** 'YYYY-MM' moved by n months. */
const addMonthsTo=(month:string,n:number)=>{const d=new Date(Date.UTC(+month.slice(0,4),+month.slice(5,7)-1+n,1));return d.toISOString().slice(0,7);};
const monthAfter=(month:string)=>addMonthsTo(month,1);
function query(extra:Record<string,string|string[]|null|undefined>):string{
  const p=new URLSearchParams();
  for(const [k,v] of Object.entries(extra)){if(v==null||v==='')continue;for(const x of Array.isArray(v)?v:[v])p.append(k,x);}
  return p.toString();
}
const tree=(t:Conditions|null|undefined)=>t?.conditions?.length?JSON.stringify(t):null;
/** The count-only filter as query parameters (`within` only matters with locations). */
const workParams=(v:View)=>({assignment_type_ids:v.assignment_type_ids,service_ids:v.service_ids,location_ids:v.location_ids,within:v.location_ids.length?String(v.within):null});

// ---- small charts ------------------------------------------------------------------------------------------------

/** A chart drawn for its own box (I-06): the viewBox is the box's width, so 1 unit is 1 px and the 11 px ticks and
 *  24 px targets keep their size whatever the window or a docked panel does. It draws again when the width changes. */
function boxChart(draw:(width:number)=>SVGSVGElement,drawn?:(chart:SVGSVGElement)=>void):HTMLElement{
  const holder=el('div',{class:'fx-fit'});let width=0;
  const put=(w:number)=>{width=w;const chart=draw(w);holder.replaceChildren(chart);drawn?.(chart);};
  put(typeof innerWidth==='number'&&innerWidth<600?340:560);  // before layout: a sensible first size
  // maintenance: the new chart changes the holder's own height: observeSize draws it in the next frame, never inside the
  // observer's delivery.
  observeSize(holder,()=>{const w=Math.round(holder.clientWidth);if(w&&Math.abs(w-width)>1)put(Math.max(240,w));});
  return holder;
}
/** A score's band in words: the key's entries and the one-rota sentence. */
const SCORE_TONE:Record<string,string>={ok:'85 or more',neutral:'60 to 84',warn:'Below 60',err:'Not publishable'};
/** With one available score, show its band in words and link to the publication. */
function oneScore(p:Row,open:(p:Row)=>void,zone:string):HTMLElement{
  return el('p',{class:'fx-one'},button(String(p.name),()=>open(p),'link-button'),` (from ${formatDate(p.starts_on,zone)}) scored `,el('strong',{},num(p.score)),
    ` of 100: ${SCORE_TONE[scoreTone(p)].toLowerCase()}.`);
}
/** Two or more scores on the publication timeline, with a gap for each publication without a score. */
function scoreTrend(points:Row[],open:(p:Row)=>void,zone:string):HTMLElement{
  // The axis starts a little below the lowest score (at most 60, the publishable line), so small moves show.
  const lo=Math.max(0,Math.min(60,Math.floor((Math.min(...points.filter(p=>p.score!=null).map(p=>p.score))-5)/10)*10));
  const key=legend(),TONE=SCORE_TONE;
  const draw=(w:number)=>{
  const h=140,l=30,r=10,t=10,b=24,x=(i:number)=>points.length<2?(l+w-r)/2:l+i*(w-l-r)/(points.length-1),y=(v:number)=>t+(1-(v-lo)/(100-lo))*(h-t-b);
  const chart=svg('svg',{viewBox:`0 0 ${w} ${h}`,class:'fx-trend',role:'group','aria-label':'Schedule score by published rota'});
  for(const v of [...new Set([lo,60,85,100])].filter(v=>v>=lo))chart.append(svg('line',{x1:l,x2:w-r,y1:y(v),y2:y(v),class:v===lo?'fx-axis':'fx-gridline'}),svg('text',{x:l-6,y:y(v)+4,class:'fx-tick','text-anchor':'end'},document.createTextNode(String(v))));
  const path=points.map((p,i)=>p.score==null?'':`${points[i-1]?.score==null?'M':'L'}${x(i)},${y(p.score)}`).filter(Boolean).join(' ');
  chart.append(svg('path',{d:path,class:'fx-line'}));
  // As many date labels as fit (about one per 70 px), never crowded.
  const every=Math.max(1,Math.ceil(points.length/Math.max(2,Math.floor((w-l-r)/70))));
  points.forEach((p,i)=>{
    if(i%every===0)chart.append(svg('text',{x:x(i),y:h-6,class:'fx-tick','text-anchor':'middle'},document.createTextNode(formatDate(p.starts_on,zone).replace(/ \d{4}$/,''))));
    if(p.score==null)return;
    const text=`${p.name}: ${p.score} of 100${p.publishable?'':', not publishable'}`;
    // A 24 px target (WCAG 2.5.8) around the 10 px dot it draws.
    const hit=svg('circle',{cx:x(i),cy:y(p.score),r:12,class:'fx-hit',tabindex:0,role:'button','aria-label':text+'. Open this rota'},svg('title',{},document.createTextNode(text)));
    hit.addEventListener('click',()=>open(p));hit.addEventListener('keydown',e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();open(p);}});
    chart.append(hit,key.mark(svg('circle',{cx:x(i),cy:y(p.score),r:5,class:'fx-point '+scoreTone(p),'aria-hidden':'true'}),scoreTone(p),'lg-dot '+scoreTone(p),TONE[scoreTone(p)],Object.keys(TONE).indexOf(scoreTone(p))));
  });
  return chart;};
  return el('div',{class:'fx-chart'},boxChart(draw),key.root,
    asTable('Scores as a table',['Rota','Starts','Score','Publishable'],points.map(p=>[
      p.score==null?button(String(p.name),()=>open(p),'link-button'):p.name,
      dateUnits([formatDate(p.starts_on,zone)]),p.score==null?'No whole-rota score':num(p.score),
      p.publishable==null?'Unavailable':p.publishable?'Yes':'No'])));
}
/** Where a person stands against a goal, in the one key its chart and lists share. */
const GOAL_STATE:Record<string,string>={within:'Within the goal',above:'Over the limit',below:'Under the minimum'};
/** Everyone against what a goal allows: one dot per person, stacked where people have the same load, the allowed range
 *  shaded, the limit and an equal share written where they fall. With a limit of their own each, people are placed by
 *  their distance from their share. `key`: the reader's one key, shared with the lists under it. */
export function goalDots(rows:Row[],unit:string,open:(r:Row)=>void,key=legend()):HTMLElement{
  const one=!!goalRange(rows,unit),at=(r:Row)=>one?r.actual:r.actual-r.expected;
  const {low,high,expected}=rows[0],marks=one?[low||null,high,expected].filter((v):v is number=>v!=null):[0];
  const values=[...rows.map(at),...marks],min=Math.min(...values),max=Math.max(...values),pad=Math.max((max-min)*.04,.5),from=one?Math.max(0,min-pad):min-pad,to=max+pad;
  const count=(w:string)=>rows.filter(r=>r.status===w).length,LABEL=GOAL_STATE;
  const draw=(w:number)=>{
    const l=10,r=10,x=(v:number)=>l+(v-from)/(to-from)*(w-l-r);
    // The largest dot whose tallest stack still fits: a department of any size keeps one dot per person.
    let size=8,stacks:Map<number,Row[]>;
    for(;;size--){stacks=new Map();for(const p of rows.slice().sort((a,b)=>at(a)-at(b))){const k=Math.round(x(at(p))/(2*size+2));stacks.set(k,[...(stacks.get(k)||[]),p]);}
      if(size<=3||Math.max(...[...stacks.values()].map(v=>v.length))*(2*size+2)<=132)break;}
    // What the goal is, written at its own line: each label on the side with room, a second row when two would touch.
    const lines=one?[...(low?[{v:low,text:`Minimum ${countUnit(low,unit)}`,cls:'fx-limit',ends:['end','start']}]:[]),
        ...(high!=null?[{v:high,text:`Limit ${countUnit(high,unit)}`,cls:'fx-limit',ends:['start','end']}]:[]),
        ...(expected!=null&&new Set(rows.map(r=>num(r.expected))).size===1?[{v:expected,text:`Equal share ${countUnit(expected,unit)}`,cls:'fx-share',ends:['end','start']}]:[])]
      :[{v:0,text:'Their own share',cls:'fx-limit',ends:['start','end']}];
    const placed:{row:number;a:number;b:number}[]=[],labels=lines.map(m=>{const long=m.text.length*6.2,X=x(m.v);
      for(let row=0;row<3;row++)for(const end of m.ends){const a=end==='start'?X+5:X-5-long,b=a+long;
        if(a>=0&&b<=w&&!placed.some(p=>p.row===row&&a<p.b+6&&b>p.a-6)){placed.push({row,a,b});return {...m,X,row,end};}}
      return {...m,X,row:0,end:m.ends[0]};});
    const top=6+14*(1+Math.max(...labels.map(m=>m.row),0)),tall=Math.max(3,...[...stacks.values()].map(v=>v.length))*(2*size+2),base=top+4+tall,h=base+24;
    const chart=svg('svg',{viewBox:`0 0 ${w} ${h}`,class:'fx-trend fx-dots',role:'img','aria-label':`${plural(rows.length,'person','people')} by ${unit==='h'?'hours':unit}: ${count('above')} over the limit, ${count('within')} within the goal, ${count('below')} under the minimum. ${one?lines.map(m=>m.text).join(', '):'Each is placed by the distance from their own share'}. The lists below name them.`});
    if(one&&(high!=null||low)){const a=low?x(low):l,b=high!=null?x(high):w-r;
      chart.append(key.mark(svg('rect',{x:a,y:top,width:Math.max(2,b-a),height:base-top,class:'fx-allowed'}),'allowed','lg-swatch fx-allowed','Allowed',4));}
    for(const m of labels){const y=top-4-14*m.row;chart.append(svg('line',{x1:m.X,x2:m.X,y1:y-8,y2:base,class:m.cls}),
      svg('text',{x:m.end==='start'?m.X+5:m.X-5,y,class:'fx-tick fx-limit-word','text-anchor':m.end},document.createTextNode(m.text)));}
    chart.append(svg('line',{x1:l,x2:w-r,y1:base,y2:base,class:'fx-axis'}));
    const span=to-from,step=[1,2,5,10,20,25,50,100,200,500].find(n=>span/n<=Math.max(3,w/90))||1000;
    for(let v=Math.ceil(from/step)*step;v<=to;v+=step)chart.append(svg('text',{x:x(v),y:base+16,class:'fx-tick','text-anchor':x(v)<20?'start':x(v)>w-24?'end':'middle'},document.createTextNode(one?countUnit(v,unit):`${signed(v)}${unit==='h'?' h':''}`)));
    for(const [k,list] of stacks)list.forEach((p,i)=>{const past=goalExcess(p),said=`${p.name}: ${countUnit(p.actual,unit)}${past?`, ${countUnit(Math.abs(past),unit)} ${past>0?'over':'under'}`:''}`;
      const dot=svg('circle',{cx:Math.min(Math.max(k*(2*size+2),l+size),w-r-size),cy:base-size-2-i*(2*size+2),r:size,class:'fx-dot '+p.status,'data-tip':said},svg('title',{},document.createTextNode(said)));
      dot.addEventListener('click',()=>open(p));chart.append(key.mark(dot,'is:'+p.status,'lg-dot fx-dot '+p.status,LABEL[p.status]||p.status,['above','within','below'].indexOf(p.status)));});
    return chart;};
  return boxChart(draw);
}
/** Month totals as bars (buttons): the number sits on each bar; choosing a month lists who it counts. */
/** "Oct", or "Jan 26" for January: a month key (YYYY-MM) as an axis names it. */
// One formatter for the page (a new toLocaleString formatter per call cost 8-11 ms per draw; perf PI-4).
const MONTH=new Intl.DateTimeFormat('en-GB',{month:'short',timeZone:'UTC'});
const monthShort=(k:string)=>MONTH.format(new Date(k+'-15T12:00:00Z')).slice(0,3);
const monthName=(k:string)=>monthShort(k)+(k.endsWith('-01')?' '+k.slice(2,4):'');
/** "Jan 2027": month and four-digit year once, for accessible names and tooltips. */
export const monthYear=(k:string)=>`${monthShort(k)} ${k.slice(0,4)}`;
/** The month keys (YYYY-MM) that [first, last) touches. */
export function monthsOf(first:string,last:string):string[]{
  const out:string[]=[];let y=+first.slice(0,4),m=+first.slice(5,7);
  while(`${y}-${String(m).padStart(2,'0')}-01`<last){out.push(`${y}-${String(m).padStart(2,'0')}`);if(++m>12){m=1;y++;}}
  return out;
}
/** One line per person over the months, each with its own colour AND dash pattern (never colour alone), a point per
 *  month with its number, and the shared key (dom.ts legend): each person's entry, with their total, highlights their
 *  line on hover or focus and opens their sessions (LegendUse). */
export function personLines(rows:Row[],months:string[],unit:string,label:string,open:(r:Row)=>void):HTMLElement{
  // Months with nothing counted (before the first published rota, or not yet) leave the chart at both ends instead of
  // drawing a flat zero for them (I-07): the axis starts at the first counted month.
  const counted=(m:string)=>rows.some(p=>p.months?.[m]!==undefined);
  let start=0,end=months.length;while(start<end-1&&!counted(months[start]))start++;while(end>start+1&&!counted(months[end-1]))end--;months=months.slice(start,end);
  const month=months.length===1?monthYear(months[0]):null;
  const value=(p:Row)=>month?(p.months?.[months[0]]??0):p.value;
  if(month&&rows.length===1){
    const p=rows[0];
    return el('p',{class:'fx-one'},button(String(p.name),()=>open(p),'link-button',{'aria-label':`${p.name}. Show sessions`}),
      ` · ${month} · `,el('strong',{},countUnit(value(p),unit)));
  }
  const max=Math.max(1,...rows.flatMap(p=>months.map(m=>p.months?.[m]??0)));
  const summary=rows.map(p=>`${p.name} ${num(value(p))}`).join(', ');
  const description=`${label} per month for ${plural(rows.length,'person','people')}`;
  let current:SVGSVGElement|null=null;
  // The shared key's entries highlight a line in whichever drawing is on screen (the chart redraws when its box resizes).
  const key=legend('People');
  const focusOn=(k:number|null)=>{if(!current)return;current.classList.toggle('fx-focus',k!==null);current.querySelectorAll('.fx-series').forEach((g,i)=>g.classList.toggle('on',i===k));};
  const series=(p:Row,k:number)=>key.mark(svg('g',{class:`fx-series fx-s${k}`,'data-person':p.person_id}),'p:'+p.person_id,
    el('span',{class:'lg-line','aria-hidden':'true'},svg('svg',{viewBox:'0 0 24 8',class:`fx-key fx-s${k}`,focusable:'false'},svg('line',{x1:1,x2:23,y1:4,y2:4,class:'fx-pline'}))),
    String(p.name),1,{hover:on=>focusOn(on?k:null),act:()=>open(p),note:num(value(p)),aria:shownName([p.name,num(value(p))],`${countUnit(value(p),unit)} in ${month??'the period'}. Show sessions`)});
  if(month){
    // One common scale, with the names and values above their lines even when the legend folds into +N.
    const rowHeight=34;
    const chart=svg('svg',{width:'100%',height:rowHeight*rows.length,class:'fx-comparison',role:'img','aria-label':`${description}, ${month}: ${summary}.`});
    rows.forEach((p,k)=>{
      const g=series(p,k),top=k*rowHeight,y=top+24,x=`${100*value(p)/max}%`;
      g.append(svg('foreignObject',{y:top,width:'100%',height:20},el('div',{class:'fx-month-label'},
        el('span',{class:'truncate'},p.name),el('span',{class:'fx-val'},num(value(p))))),
        svg('line',{x1:0,x2:x,y1:y,y2:y,class:'fx-pline'}),svg('circle',{cx:x,cy:y,r:4,class:'fx-pdot'}));
      chart.append(g);
    });
    current=chart;
    return el('div',{class:'fx-chart'},el('strong',{class:'fx-month'},month),chart,key.root);
  }
  const draw=(w:number)=>{
  const h=180,l=34,r=10,t=10,b=24;
  const x=(i:number)=>l+i*(w-l-r)/(months.length-1),y=(v:number)=>t+(1-v/max)*(h-t-b);
  const chart=svg('svg',{viewBox:`0 0 ${w} ${h}`,class:'fx-trend fx-people-chart',role:'img','aria-label':`${description} (totals: ${summary}). The table below has every month.`});
  const step=max<=5?1:Math.ceil(max/4);
  for(let v=0;v<=max;v+=step)chart.append(svg('line',{x1:l,x2:w-r,y1:y(v),y2:y(v),class:v?'fx-gridline':'fx-axis'}),svg('text',{x:l-6,y:y(v)+4,class:'fx-tick','text-anchor':'end'},document.createTextNode(num(v))));
  const every=Math.max(1,Math.ceil(months.length/Math.max(2,Math.floor((w-l-r)/56))));
  months.forEach((m,i)=>{if(i%every===0)chart.append(svg('text',{x:x(i),y:h-6,class:'fx-tick','text-anchor':'middle'},document.createTextNode(monthName(m))));});
  rows.forEach((p,k)=>{
    const g=series(p,k);
    const pts=months.map((m,i)=>[x(i),y(p.months?.[m]??0)]);
    g.append(svg('polyline',{points:pts.map(q=>q.join(',')).join(' '),class:'fx-pline'}));
    months.forEach((m,i)=>g.append(svg('circle',{cx:pts[i][0],cy:pts[i][1],r:3,class:'fx-pdot'},svg('title',{},document.createTextNode(`${p.name}, ${monthYear(m)}: ${countUnit(p.months?.[m]??0,unit)}`)))));
    chart.append(g);});
  return chart;};
  const box=boxChart(draw,c=>{current=c;});
  return el('div',{class:'fx-chart'},box,key.root);
}
function monthBars(months:Record<string,number>,unit:string,label:string,pick:(month:string)=>void):HTMLElement{
  const keys=Object.keys(months).sort(),max=Math.max(1,...keys.map(k=>months[k]));
  if(!keys.length)return emptyLine('None',null,'fx-none');
  const bars=el('div',{class:'fx-bars',role:'group','aria-label':label},...keys.map(k=>{
    const count=countUnit(months[k],unit);
    const b=el('button',{type:'button',class:'fx-bar-col','aria-label':shownName([num(months[k]),monthYear(k)],`${count}. Show who`),'data-tip':count},
      el('span',{class:'fx-bar-num'},num(months[k])),el('span',{class:'fx-bar-fill'}),el('span',{class:'fx-bar-label'},monthName(k)));
    b.style.setProperty('--h',String(months[k]/max));b.addEventListener('click',()=>pick(k));return b;}));
  return el('div',{class:'fx-chart'},bars,asTable(label+' as a table',['Month',unit],keys.map(k=>[k,num(months[k])])));
}
/** A chart's numbers as a table, built only when someone opens it (PI-4: the closed tables were a quarter of the page). */
const asTable=(summary:string,head:string[],rows:Child[][])=>{
  const box=el('details',{class:'fx-table'},el('summary',{},summary));
  box.addEventListener('toggle',()=>{if(box.open&&box.childElementCount<2)box.append(table(head,rows));});
  return box;};

// ---- drill-down ------------------------------------------------------------------------------------------------

/** The sessions (or wishes) behind a number, per published rota. */
export async function drill(params:Record<string,string|string[]|null|undefined>,title:string,zone:string,links:FairnessLinks){
  let r:Row;
  try{r=await request<Row>('/api/fairness/sessions?'+query(params));}
  catch(e){reportError(e,'Sessions unavailable. ');return;}
  dockPanel({key:'fairness-drill',title,width:620,sub:`${r.metric_value!=null?`${countUnit(r.metric_value,r.unit)} · `:''}${formatDate(r.starts_on,zone)} – ${formatDate(lastIncludedDate(r.ends_on),zone)}`,build:({body,close})=>{
    if(!r.publications.length){body.append(empty('Nothing counted','',null,'chart'));return;}
    if(r.truncated)body.append(note(`Showing the first ${FAIRNESS_SESSIONS_LIMIT} sessions. Narrow the period to see the rest.`,'warning'));
    const key=legend('Tags');  // the TL and OT drawn on the sessions, below them
    for(const p of r.publications as Row[]){
      const open=links.publication?button('Open rota',()=>{close();links.publication!(p.publication_id);},'secondary small'):'';
      body.append(el('section',{class:'fx-drill'},el('div',{class:'fx-drill-head'},el('div',{},el('h3',{},p.name),el('small',{class:'muted'},`${formatDate(p.starts_on,zone)} – ${formatDate(lastIncludedDate(p.ends_on),zone)} · ${countUnit(p.value,r.unit)}`)),open?withIcon(open,'chevronRight'):''),
        // Dense rows: the day with its weekday, the time whole, the duty with clinic · place under it (I-10).
        p.sessions.length?(()=>{const counts=p.sessions.some((s:Row)=>Number(s.value)!==1);
          return table(['Day','Time','Duty',...(counts?['Counts']:[])],p.sessions.map((s:Row)=>[el('span',{class:'nowrap'},formatDay(s.day,zone)),el('span',{class:'mono nowrap'},`${formatTime(s.start,zone)}–${formatTime(s.end,zone)}`),
            el('span',{class:'fx-duty'},el('span',{},s.type_name,s.team_lead?key.tag('lead'):'',s.overtime?key.tag('ot'):''),el('small',{class:'muted'},[s.services.join(', '),s.location].filter(Boolean).join(' · ')||'—')),
            ...(counts?[num(s.value,2)]:[])]));})():'',
        p.wishes?.length?table(['Wish','Days','Points','Outcome'],p.wishes.map((w:Row)=>[String(w.kind).replaceAll('_',' '),dateUnits([formatDate(w.first_day,zone),...(w.first_day===w.last_day?[]:['– '+formatDate(w.last_day,zone)])]),num(w.points),w.outcome||'open'])):''));
    }
    body.append(key.root);
  }});
}

/** Shared Insights tab stack (Fairness and Workload): places the collection toolbar outside cards with one vertical rhythm. */
export const insightsStack=(...children:Child[])=>el('div',{class:'fx-page'},...children);
/** The one "nothing published" of Insights (Fairness, Workload, Exports; I-02): the next step for those who plan. */
export const nothingPublished=(action:Node|null=null)=>empty('Nothing published yet','Appears once a rota is published.',action,'chart');
/** Concise one-sentence empty states with a next step for Workload and Exports. */
export const workloadEmptyLine=(canOpenSchedule:boolean)=>canOpenSchedule
  ?'No one has a published duty in this version; choose another version or open Schedule.'
  :'No one has a published duty in this version; choose another version.';
export const EXPORTS_NO_PEOPLE_LINE='No people in this version; choose another version to download a calendar.';
export {EXPORTS_UNLINKED_LINE};

/** One download row on Insights › Exports: disables Download until a required picker has an explicit choice. */
export function exportDownloadRow(
  title:string,
  what:Child,
  file:string,
  url:()=>string,
  onDownload:(href:string,filename:string)=>void,
  control?:Field<HTMLSelectElement>|null,
  available=true,
):HTMLElement{
  const missing=()=>!available||!!control&&control.input.required&&!control.input.value;
  const go=iconButton('Download '+title,'download',()=>{if(!missing())return onDownload(url(),file);},{class:'secondary',once:true,'data-tip':'Download'});
  // A picker with nothing chosen yet: Download waits for it, never the browser's own message (I-30). Nothing is red
  // before anything is chosen (B7 exports): the picker's placeholder says what is needed, and the disabled Download
  // gives the reason to screen readers.
  const why=el('span',{class:'sr-only',id:`export-why-${title.replace(/\W+/g,'-').toLowerCase()}`},'');
  const placeholder=control?.input.required?control.input.querySelector<HTMLOptionElement>('option[value=""]'):null;
  if(placeholder)placeholder.textContent='Choose a person';
  const ready=()=>{const wait=missing();go.disabled=wait;
    why.textContent=wait&&available?'Choose a person to download.':'';
    if(wait&&available)go.setAttribute('aria-describedby',why.id);else go.removeAttribute('aria-describedby');};
  control?.input.addEventListener('change',ready);ready();
  return el('li',{class:'export-row'},el('div',{class:'export-what'},el('strong',{},title),typeof what==='string'?(what?el('small',{class:'muted'},what):''):what,why),control?.wrap||'',go);
}

/** Personal calendar row on Insights › Exports: staff download their own calendar directly; planners start on
 *  "Choose a person" with no preselected person and must pick one before Download enables. */
export function personalCalendarExportRow(opts:{
  full:boolean;
  base:string;
  selfPersonId?:string|null;
  people:Choice[]|null;
  failed?:boolean;
  onDownload:(href:string,filename:string)=>void;
}):HTMLElement{
  if(!opts.full)return exportDownloadRow('My duties','Calendar','personal-rota.ics',()=>`${opts.base}?format=ics&person_id=${opts.selfPersonId}`,opts.onDownload);
  const person=opts.people?.length?select('Person',opts.people,'',true,'Choose a person',false):null;
  return exportDownloadRow(
    'One person’s duties',
    opts.failed?couldntLoad('the people in this version'):!opts.people?skeleton('line','Loading the people in this version…'):!opts.people.length?EXPORTS_NO_PEOPLE_LINE:'Calendar',
    'personal-rota.ics',
    ()=>`${opts.base}?format=ics&person_id=${person!.input.value}`,
    opts.onDownload,
    person,
    !!person,
  );
}

/** Left-side footer status for Insights › Fairness: one consistent screen summary across every role,
 *  showing only figures the viewer can see (Schedule score for planners when scored, plus the active
 *  rota's visible balance goal count; empty when no published rota is in view). */
export function fairnessFooterText(opts:{
  planner:boolean;
  workspace:Row|null|undefined;
  schedule:Row|null|undefined;
  goalsCount:number;
}):string{
  if(!opts.workspace)return '';
  const goals=plural(opts.goalsCount,'balance goal');
  return opts.planner&&opts.schedule?.score!=null?`Schedule score ${num(opts.schedule.score)} / 100 · ${goals}`:goals;
}

/** The Distribution's answer, from the same rows and bands it draws (no figure of its own): how many people are outside
 *  their expected range, and who could not be compared. The rows say who and by how much. Null: nothing to answer. */
export function fairnessAnswer(d:Row,planner:boolean):{tone:'ok'|'out'|'none';text:string;more:string}|null{
  const goal=d.basis==='goal',rows=((d.people||[]) as Row[]).map(r=>goal?{...r,value:r.actual}:r) as Row[];
  if(!rows.length||rows.every(r=>r.expected==null)||rows.every(r=>!r.value&&!r.expected))return null;  // the section says why
  const range=goal?'the goal’s range':'the expected range',judged=rows.filter(r=>['within','above','below'].includes(r.status)),unknown=rows.length-judged.length;
  if(!planner){const r=rows[0],has=countUnit(r.value,d.unit);
    if(r.expected==null)return {tone:'none',text:has,more:'No expected share: no days available in this period.'};
    return {tone:r.status==='within'?'ok':goal&&r.status?'out':'none',text:r.status?`${has}, ${r.status} ${range}`:has,more:''};}
  if(!judged.length)return null;
  const out=judged.filter(r=>r.status!=='within').length,more=unknown?`${plural(unknown,'person','people')} not compared (no expected share)`:'';
  return out?{tone:goal?'out':'none',text:`${out} of ${judged.length} outside ${range}`,more}:{tone:'ok',text:judged.length===1?`1 person is within ${range}`:`Everyone is within ${range}`,more};
}
/** What a goal allows, in words, from the limits the server worked out: "up to 72.5 h", "at least 3 duties", "9.7–11.9 duties".
 *  '' when each person has their own (shares by days available, for one). */
export function goalRange(rows:Row[],unit:string):string{
  const lows=new Set(rows.map(r=>num(r.low))),highs=new Set(rows.map(r=>num(r.high)));if(!rows.length||lows.size>1||highs.size>1)return '';
  const {low,high}=rows[0];
  return high==null?(low?`at least ${countUnit(low,unit)}`:''):low?`${num(low)}–${countUnit(high,unit)}`:`up to ${countUnit(high,unit)}`;
}
/** How far a person is past what the goal allows them: over (+), under (−), or 0 inside it. */
export const goalExcess=(r:Row)=>r.status==='above'?r.actual-(r.high??r.expected):r.status==='below'?r.actual-(r.low??r.expected):0;
const MEASURED:Record<string,string>={h:'Hours',duties:'Duties',weekends:'Weekends'};
/** The department's own goal, answered in one short line: how many are outside it, and on which side. The chart carries the
 *  share, the limit and how far each person is; `more` says the figure only where no chart is drawn. */
export function goalVerdict(goal:Row,title:string,planner:boolean):{tone:'ok'|'out'|'none';text:string;more:string}{
  const rows=(goal.people||[]) as Row[],unit=String(goal.unit||''),n=rows.length;
  if(!n)return {tone:'none',text:`${title} applies to nobody in this rota`,more:''};
  if(!planner){const r=rows[0],has=countUnit(r.actual,unit);
    return r.status==='within'?{tone:'ok',text:`${has}, within the goal`,more:''}:{tone:'out',text:`${has}, ${unit==='h'?countUnit(Math.abs(goalExcess(r)),unit):num(Math.abs(goalExcess(r)))} ${r.status==='above'?'over the limit':'under the minimum'}`,more:''};}
  const above=rows.filter(r=>r.status==='above').length,below=rows.filter(r=>r.status==='below').length,of=`${above+below} of ${n}`;
  const more=n===1?[countUnit(rows[0].actual,unit),goalRange(rows,unit).replace(/^./,c=>c.toUpperCase())].filter(Boolean).join(' · '):'';
  if(!above&&!below)return {tone:'ok',text:n===1?'1 person is within the goal':'Everyone is within the goal',more};
  return {tone:'out',text:above&&below?`${of} outside the goal: ${above} over, ${below} under`:`${of} ${above?'over the limit':'under the minimum'}`,more};
}
/** The same in a badge beside the goal; goalBasis says the rest behind its "?". */
const SHARE_BADGE:Record<string,string>={equal:'Equal shares',available_days:'By days available',offered:'By overtime offered',supervisable_sessions:'By supervision'};
/** How a goal sets each person's share, in a few words, so an equal share is never read as fair to someone who was away. ''
 *  when the goal has no shares to set (a target each) or the server did not say. */
export function goalBasis(goal:Row):string{
  const by=String(goal.share_by||''),rows=(goal.people||[]) as Row[];
  if(!rows.length||!SHARED_BY[by]||!['equal_share','max_min','workload_spread'].includes(goal.aim))return '';
  // Shares that differ under an equal goal carry each person's own adjustment, which may be for part-time work.
  const same=rows.length>1&&new Set(rows.map(r=>num(r.expected))).size===1;
  return by==='equal'?`Equal shares: no allowance for ${same?'leave, days away or part-time work':'leave or days away'}`:SHARED_BY[by];
}
/** Workload's answer: how far apart the scheduled hours are, from the rows it lists. Its "?" says these hours take no
 *  account of leave or part-time work, so a short bar is never read as unfair by itself. */
export function workloadAnswer(rows:Row[],grouping:string):{text:string;more:string;tip:string}|null{
  const hours=rows.map(r=>Number(r.scheduled_hours)).filter(Number.isFinite);
  if(rows.length<2||hours.length!==rows.length)return null;
  const lo=Math.min(...hours),hi=Math.max(...hours),each=grouping==='week'?' a week':grouping==='month'?' a month':'';
  const people=plural(new Set(rows.map(r=>r.person_id)).size,'person','people');
  return {text:`${people}, ${lo===hi?num(lo):`${num(lo)} to ${num(hi)}`} hours${each}`,more:'',tip:'Not adjusted for leave or part-time work.'};
}
/** The answer line at the top of an Insights tab. */
/** The goal most people are outside of, else the first that applies to anybody: the page's own answer. */
const leadGoal=(goals:Row[])=>goals.filter(g=>!g.pairs?.length&&g.people?.length).reduce<Row|undefined>((a,b)=>!a||outside(b)>outside(a)?b:a,undefined);
const outside=(g:Row)=>((g.people||[]) as Row[]).filter(r=>r.status!=='within').length;
/** Whether two reads of one goal count the same people with the same figures, so that their answers are one fact. */
export function sameFigures(a:Row,b:Row):boolean{
  const told=(g:Row)=>((g.people||[]) as Row[]).map(r=>[r.person_id,num(r.actual),r.status].join(' ')).sort().join();
  return told(a)===told(b);
}
/** The parts under Look closer that this person left open, for this account on this device (forgotten at sign-out). */
const openParts=()=>new Set(keptPageState<Section[]>('insights')||[]);
const keepPart=(k:Section,on:boolean)=>{const kept=openParts();if(on)kept.add(k);else kept.delete(k);keepPageState('insights',[...kept]);};
/** The highest month of anyone counted, and all of a measure's months together: each part's own answer in a few words. */
const topMonth=(rows:Row[],unit:string)=>{let top=0,at='';for(const r of rows)for(const [m,v] of Object.entries((r.months||{}) as Record<string,number>))if(v>top||v===top&&at&&m<at){top=v;at=m;}
  return at?`Highest month: ${countUnit(top,unit)}, ${monthYear(at)}`:'';};
const inAll=(d:Row)=>Object.values((d.months||{}) as Record<string,number>).reduce((a,b)=>a+b,0);
export const answerLine=(a:{tone?:'ok'|'out'|'none';text:string;more:string;/** Why or how: behind the "?". */tip?:string})=>el('p',{class:'fx-answer '+(a.tone||'none')},
  a.tone==='ok'?icon('check'):a.tone==='out'?icon('alert'):null,el('strong',{},a.text),a.more?el('span',{class:'muted'},a.more):null,a.tip?helpButton('About these hours',a.tip,'page-info'):null);

// ---- the page ----------------------------------------------------------------------------------------------------

export async function fairnessPage(ctx:Context,target:HTMLElement,links:FairnessLinks){
  // `planner`: sees everyone (auditors and programme leads read only); `editor`: may open the rules to add a goal.
  const zone=ctx.me.organisation.timezone,planner=ctx.permits(CAPABILITY.COORDINATOR,CAPABILITY.APPROVER,CAPABILITY.ADMIN,CAPABILITY.AUDITOR,CAPABILITY.PROGRAMME_LEAD);
  const editor=ctx.permits(CAPABILITY.COORDINATOR,CAPABILITY.APPROVER,CAPABILITY.ADMIN);
  const today=departmentToday();
  const cat=(kind:string)=>(ctx.catalogues[kind]||[]) as Row[];
  const fields:ConditionField[]=ruleConditionFields(ctx).filter(f=>PERSON_FIELDS.has(f.key));
  const labelFor=(fieldKey:string,value:string)=>{const kind=RULE_FIELDS.find(f=>f.key===fieldKey)?.kind;const r=kind?cat(kind).find(x=>x.id===value):undefined;return r?labelOf(r):tagLabel(ctx,value)||(kind?labelOf(r):value);};
  const goalLookup:GoalLabelLookup=(fieldKey,value)=>{const kind=RULE_FIELDS.find(f=>f.key===fieldKey)?.kind;const r=kind?cat(kind).find(x=>x.id===value):undefined;return r?labelOf(r):tagLabel(ctx,value)||value;};
  // Supervision is done by people with a duty type's supervising skill: with no one chosen they are its audience, never
  // trainees (who have no share of it). Shown under the toolbar like any Who.
  const supervisors=():Conditions|null=>{const ids=[...new Set(cat('assignment_types').map(t=>t.definition?.supervision?.capability_id).filter(Boolean))] as string[];
    return ids.length?{match:'all',conditions:[{field:'capability_ids',op:'any',values:ids}]}:null;};
  const audience=()=>view.who??(view.metric==='supervision'?supervisors():null);
  const savedOutcome=saved===null?await readViews<Saved>('fairness'):{status:saved.length?'loaded':'empty',data:saved} as const;
  let viewsError:unknown=savedOutcome.status==='unavailable'?savedOutcome.error:null;
  if(savedOutcome.status!=='unavailable'){
    saved=savedOutcome.data;
    const open=openingView('fairness',saved);if(open!==undefined){viewId=open?.id||'';preset='';view=open?normal(open.definition.fairness):{...DEFAULT};rotaMonth='';}
  }
  const retrySavedViews=()=>{void readViews<Saved>('fairness',saved||undefined).then(outcome=>{
    if(!alive(root))return;
    if(outcome.status==='unavailable'){viewsError=outcome.error;bar?.sync();return;}
    viewsError=null;saved=outcome.data;
    const open=openingView('fairness',saved);
    if(open!==undefined&&((open?.id||'')!==viewId||!open&&!!preset)){viewId=open?.id||'';preset='';view=open?normal(open.definition.fairness):{...DEFAULT};rotaMonth='';draw();return;}
    bar?.sync();
  }).catch(e=>{if(!sessionChanged(e))throw e;});};

  const root=insightsStack(),open=openParts();
  // Looking for somebody, or ordering or grouping people, opens the list they are in; only a press on a part is remembered.
  const reveal=(k:Section)=>{if(open.has(k))return;open.add(k);root.querySelector<HTMLButtonElement>(`[data-section=${k}].folded .fx-fold`)?.dispatchEvent(new Event('unfold'));};
  // The collection toolbar (redrawn with the page); the Distribution list repaints on Sort without a reload.
  let bar:ReturnType<typeof collectionToolbar>|null=null,repaint=()=>{},paintScope=()=>{},findQueued=false,invalidDates=false,bring=false;
  let filteredEmptySections=new Set<Section>();
  const activeFilters=()=>(view.who?.conditions?.length||0)+WORK.filter(k=>view[k].length).length;
  // One deduplicated list of visible Balance goal cards, shared by the section and the footer count.
  const visibleGoals=(goals:Row[])=>{
    const labels=goalLabels(goals,goalLookup,zone),title=(goal:Row)=>labels.get(goal)!;
    // Two goals that read and count the same are one card.
    const same=(goal:Row)=>JSON.stringify([title(goal),goal.metric,goal.score,((goal.pairs?.length?goal.pairs:goal.people) as Row[]).map(r=>[r.person_id,r.partner_id,r.actual,r.status])]);
    return {labels,title,shown:[...new Map(goals.map(goal=>[same(goal),goal])).values()]};
  };
  // The Fairness screen status in the footer, consistent across every role (schedule score for planners when scored,
  // plus the active rota's balance goals; empty when no published rota is in view).
  const footStatus=el('span',{class:'muted'});

  // Answers (fairnessRead, kept across rebuilds): a Measure or Group change asks again only for the sections that depend on it. A draw
  // cancels the reads still on their way that it no longer needs (typing dates), and a late answer from an older draw
  // is ignored.
  // Counted for this page alone: an update can build the page again while an earlier build still waits for its versions, and
  // that one, drawn last and never shown, must not make the shown page ignore its answers.
  let wanted=new Set<string>(),drawSerial=0;
  const read=(path:string)=>{wanted.add(path);return fairnessRead(path);};
  /** The month whose rota the score and goals show: as chosen, else the rota in focus's, else this month (R-3). */
  const monthInView=()=>rotaMonth||String(links.focus?.()?.starts_on||'').slice(0,7)||today.slice(0,7);
  const draw=(keepToolbar=false)=>{
    if(!keepToolbar)invalidDates=false;
    else if(invalidDates){bar?.sync();paintScope();return;}
    root.querySelector('.fx-filtered-empty')?.remove();
    wanted=new Set();filteredEmptySections=new Set();
    footStatus.textContent='';
    root.className='fx-page'+(view.density==='compact'?' compact':'');
    const [first,last]=periodDates(view,today);
    const month=monthInView(),chosenMonth=rotaMonth,implicitPeriod=!periodChosen&&!viewId;
    const common={who:tree(view.who),starts_on:first,ends_on:last};
    const work=workParams(view),filters=WISH(view.metric)?{}:work;
    // Grouping by what the work was needs the same kind of filter or none (and wishes have no clinic or duty type).
    const kinds=WORK.filter(k=>view[k].length),byWork=SESSION_FIELDS.includes(view.group_by);
    const groupNote=!byWork?'':WISH(view.metric)?`Wish points are not counted per ${fieldLabel(view.group_by).toLowerCase()}.`
      :kinds.some(k=>k!==view.group_by)?`To group by ${fieldLabel(view.group_by).toLowerCase()}, count all sessions or only chosen ${fieldLabel(view.group_by).toLowerCase()}s (Filter).`:'';
    const show=(s:Section)=>!view.hidden.includes(s)&&(s!=='score'||planner);
    const slots=Object.fromEntries(SECTIONS.map(([k,title])=>[k,el('section',{class:'panel fx-section','data-section':k,'aria-busy':'true'},el('div',{class:'fx-head'},el('h2',{},k==='goals'?planner?'Is this rota fair?':'Is my share fair?':title)),skeleton('lines',`Loading ${title.toLowerCase()}…`))])) as Record<Section,HTMLElement>;
    if(find.trim()||view.group_by)open.add('distribution');
    for(const [k] of SECTIONS)if(!LEAD.includes(k)&&!open.has(k))slots[k].classList.add('folded');
    // Kept in place (never detached), so the date field being typed in keeps focus.
    if(keepToolbar&&root.firstElementChild){while(root.lastElementChild!==root.firstElementChild)root.lastElementChild!.remove();bar?.sync();paintScope();}
    else{keepFocus(root,()=>root.replaceChildren(toolbar(first,last)));if(root.isConnected)closeOrphanPopover();}
    const hasSections=SECTIONS.some(([k])=>show(k));
    // The answer first, in words, from the Distribution's own read; without that section there is nothing to answer from.
    // The department's own goal answers first, then the rota's score; every other count follows, marked as a closer look.
    const lead=LEAD.filter(show),rest=SECTIONS.map(([k])=>k).filter(k=>!LEAD.includes(k)&&show(k));
    root.append(...lead.map(k=>slots[k]),...(lead.length&&rest.length?[el('h2',{class:'fx-more'},'Look closer')]:[]),...rest.map(k=>slots[k]));
    if(!hasSections)root.append(empty('Every section is hidden','Choose sections to show under View.',null,'sliders'));
    // Readiness for tests and slow devices: data-ready once every shown section has drawn, and data-render-ms, the
    // time spent building the sections in the page (network waits excluded).
    const serial=++drawSerial;let pending=SECTIONS.filter(([k])=>show(k)).length+(hasSections?1:0),renderMs=0;
    delete root.dataset.ready;delete root.dataset.renderMs;
    let unpublished=false;
    const live=()=>serial===drawSerial&&!unpublished;
    const settle=()=>{if(live()&&--pending===0){root.dataset.renderMs=String(Math.round(renderMs));root.dataset.ready='true';}};
    // A section that did not load keeps its heading and offers Retry (answers that failed are not kept, so it asks again).
    const fail=(k:Section)=>(e:Error)=>{if(!live())return;slots[k].removeAttribute('aria-busy');slots[k].classList.remove('folded');
      slots[k].replaceChildren(slots[k].firstElementChild!,readFailed(sectionName(k),e,()=>draw(true),sectionName(k)));settle();};
    /** A part of Look closer: its heading is the button that opens it, with its one-line answer beside it. A notice is never folded away. */
    const fold=(k:Section,answer:Child)=>{const slot=slots[k],h=slot.firstElementChild,h2=h?.querySelector('h2');
      if(!h||!h2||[...slot.children].some(n=>n.classList.contains('notice'))){slot.classList.remove('folded');return;}
      const b=el('button',{type:'button',class:'fx-fold','aria-expanded':'false'},...h2.childNodes),show=(on:boolean)=>{slot.classList.toggle('folded',!on);b.setAttribute('aria-expanded',String(on));};
      h2.replaceChildren(b);if(answer)(h2.closest('.fx-title')||h2).after(answer instanceof Node?answer:el('p',{class:'fx-answer none'},String(answer)));show(open.has(k));
      b.addEventListener('click',()=>{const on=!open.has(k);if(on)open.add(k);else open.delete(k);show(on);keepPart(k,on);});
      b.addEventListener('unfold',()=>show(true));};
    /** What a part without figures says instead of its answer: its own empty line. */
    const none=(k:Section)=>slots[k].querySelector('.empty-state h2')?.textContent||'None';
    /** `answer` gives false when the page says it already, above this part: then the row is its heading alone. */
    const done=(k:Section,build:()=>Child[],answer?:()=>Child|false)=>{if(!live())return;const t=performance.now();slots[k].removeAttribute('aria-busy');slots[k].replaceChildren(...build().filter(Boolean) as Node[]);if(answer){const said=answer();fold(k,said===false?null:said||none(k));}else slots[k].classList.remove('folded');renderMs+=performance.now()-t;
      if(filteredEmptySections.has('distribution')&&filteredEmptySections.has('people')&&!root.querySelector('.fx-filtered-empty'))root.append(el('div',{class:'fx-filtered-empty'},empty('Nobody to show','No one in the department matches these filters in this period.',null,'people')));
      settle();};
    if(kinds.length>1&&!WISH(view.metric)){for(const k of (['distribution','people','trends','exposure'] as Section[]).filter(show))done(k,()=>[note('Count one kind of session: duty types, clinics or locations. Change it under Filter.','warning')]);}
    const need=(k:Section)=>show(k)&&!slots[k].querySelector('.notice');
    // This report uses publications, including when its score and goals sections are hidden.
    // R-3: planners choose the month whose rota the score and goals show (the toolbar's ‹ month ›): the rota in focus when
    // it covers that month (a draft being planned too), else that month's published rota; with none, the server's
    // default. Another draft's goals are never shown before it is published.
    const goalsRead=(planner?read('/api/home/rotas?'+query({start:month+'-01',end:monthAfter(month)+'-01',limit:'100'})).then(r=>{
      const rotas=(r.workspaces||[]) as Row[],focus=links.focus?.();
      const inScope=(x:Row)=>!!chosenMonth||x.starts_on>=first&&x.starts_on<last;
      return (focus&&rotas.find(x=>x.id===focus.id&&(implicitPeriod||inScope(x))))||
        rotas.find(x=>x.status==='published'&&inScope(x));},()=>undefined):Promise.resolve(undefined))
      .then(rota=>read('/api/fairness/goals?'+query({...common,workspace_id:rota?.id})));
    if(hasSections)goalsRead.then(async g=>{
      if(!live())return;
      let action:HTMLElement|null=null;
      if(g.workspace===null){
        const {workspace}=await read('/api/fairness/goals');
        if(!live())return;
        if(!workspace){
          unpublished=true;footStatus.textContent='';
          keepFocus(root,()=>root.replaceChildren(nothingPublished(links.publication?button('Open Schedule',()=>{location.hash='schedule';},'secondary'):null)));
          if(root.isConnected)closeOrphanPopover();
          root.dataset.renderMs=String(Math.round(renderMs));root.dataset.ready='true';return;
        }
        if(planner&&workspace.starts_on>today){
          const showUpcoming=()=>{rotaMonth=workspace.starts_on.slice(0,7);links.onPeriodChange?.();
            change({period:'custom',starts_on:workspace.starts_on,ends_on:workspace.ends_on});};
          // Change the visible period before showing the upcoming rota's figures.
          if(implicitPeriod&&!chosenMonth&&view.period===DEFAULT.period){showUpcoming();return;}
          action=button('Show upcoming published rota',showUpcoming,'secondary small');
        }
      }
      if(live())footStatus.textContent=fairnessFooterText({planner,workspace:g.workspace,schedule:g.schedule,goalsCount:visibleGoals((g.goals||[]) as Row[]).shown.length});
      // Goals and score come from one read: without a score its card is left out and Goals says the rest.
      if(need('score')){done('score',()=>scoreSection(g,action));slots.score.hidden=need('goals')&&(!g.workspace||!hasScore(g));}
      if(need('goals'))done('goals',()=>goalsSection(g,first,last,action));
      settle();
    }).catch(e=>{
      if(!live())return;
      footStatus.textContent='';
      if(!need('score')&&!need('goals'))root.append(el('div',{},readFailed('the fairness report',e,()=>draw(true))));
      // One read, one message: the Goals card says it for both.
      const both=need('score')&&need('goals');if(need('score'))fail('score')(e);if(need('goals'))fail('goals')(e);if(both)slots.score.hidden=true;settle();
    });
    // One read serves the distribution and, when no one is chosen, the trend lines (the people furthest from share).
    // The people's rows never depend on the grouping: Trends per person reuses whichever answer has them, so a Group
    // change reloads only the distribution.
    const spreadUrl=(who:string|null,group:string)=>'/api/fairness/distribution?'+query({...common,who,...filters,metric:view.metric,group_by:group});
    const chosen=planner?tree(view.trend_who):null,who=tree(audience()),grouped=spreadUrl(who,groupNote?'':view.group_by),plain=spreadUrl(who,'');
    // A chosen goal reads its own figures with the goal cards' exact query, so the two can never differ.
    // Nobody chose: the goal the page leads with; a chosen Measure (or a saved view, which has one) asks for a goal that counts
    // it. A filter or a grouping asks for figures no goal has, so those keep the general guide; so does a goals read that failed.
    const auto=goalPick===null&&!kinds.length&&!view.group_by,measured=measureChosen||!!viewId||!!preset||view.metric!==DEFAULT.metric;
    const compared:Promise<[string,string?]>=!auto&&!goalPick?Promise.resolve(['']):goalsRead.then(g=>{
      const lead=auto&&leadGoal(visibleGoals((g.goals||[]) as Row[]).shown.filter(x=>!measured||x.metric===view.metric));
      // Only planners may name a rota; everybody else gets the published one the cards show, asked for the same way.
      return [auto?String(lead&&lead.goal_id||''):goalPick||'',planner?g.workspace?.id:undefined];},()=>[goalPick||'']);
    // Whom the general guide counts, so nobody a goal leaves out disappears unsaid (null: that read failed, and its own part says so).
    const everyone=planner&&need('distribution')&&(auto||goalPick)?read(plain).catch(()=>null):null;
    if(need('distribution'))compared.then(async([goal,workspace])=>{
      if(!live())return;
      let d:Row;
      try{d=await read(goal?'/api/fairness/distribution?'+query({...common,goal_id:goal,workspace_id:workspace}):grouped);}
      catch(error){if(!goal||(error as ApiError).status!==404)throw error;if(live()){goalPick='';draw(true);}return;}  // the goal is gone: back to the general guide
      const counted=new Set(((d.people||[]) as Row[]).map(r=>r.person_id)),left=goal?((await everyone)?.people||[]).filter((r:Row)=>!counted.has(r.person_id)).length:0;
      const above=goal&&need('goals')?leadGoal(visibleGoals(((await goalsRead.catch(()=>null))?.goals||[]) as Row[]).shown):undefined;
      done('distribution',()=>distributionSection(d,first,last,groupNote,goalsRead.then(g=>(g.goals||[]) as Row[]),left),
        ()=>{const a=fairnessAnswer(d,planner);return a&&!a.more&&above&&String(above.goal_id)===goal&&sameFigures(above,d)?false:a&&answerLine(a);});
      if(bring&&live()){bring=false;slots.distribution.scrollIntoView({block:'start'});slots.distribution.querySelector<HTMLElement>('.fx-fold')?.focus({preventScroll:true});}
    }).catch(fail('distribution'));
    if(need('people')){const answers=keptAnswers(PUBLISHED_READS),url=chosen?spreadUrl(chosen,''):answers.has(plain)||!need('distribution')?plain:grouped;
      read(url).then(d=>done('people',()=>peopleSection(d,first,last),()=>topMonth((d.people||[]) as Row[],d.unit))).catch(fail('people'));
      if(url===grouped&&grouped!==plain){answers.set(plain,answers.get(grouped)!);wanted.add(plain);}}
    if(need('trends'))Promise.all(['overtime_duties','lead_turns'].map(metric=>read('/api/fairness/distribution?'+query({...common,...work,metric}))))
      .then(([o,l])=>done('trends',()=>trendsSection(o,l,first,last),()=>[o,l].map(d=>[inAll(d),d]).filter(([n])=>n).map(([n,d])=>countUnit(n as number,(d as Row).unit)).join(' · '))).catch(fail('trends'));
    if(need('exposure'))read('/api/fairness/exposure?'+query({rows:tree(view.rows),cols:tree(view.cols),pairing:view.pairing,...work,starts_on:first,ends_on:last}))
      .then(x=>done('exposure',()=>exposureSection(x,first,last),()=>{const most=Math.max(0,...((x.cells||[]) as number[][]).flat());return most?`Most together: ${plural(most,'session')}`:'';})).catch(fail('exposure'));
    // A goal's figures are asked for once the goals have answered: one on its way for these dates may be this draw's too.
    const aimed='/api/fairness/distribution?'+query(common)+'&goal_id=',mayAim=!!(auto||goalPick);
    for(const answers of [keptAnswers(DRAFT_READS),keptAnswers(PUBLISHED_READS)]){const kept=new Set([...wanted].map(p=>answers.get(p)));
      for(const [path,a] of answers)if(!a.done&&!kept.has(a)&&!(mayAim&&path.startsWith(aimed))){a.stop.abort();answers.delete(path);}}
  };
  const change=(patch:Partial<View>)=>{view={...view,...patch};draw();};
  const drillFor=(person:Row,extra:{metric?:string;other_person_id?:string;other_name?:string;pairing?:string;workspace_id?:string;goal_id?:string}={},first?:string,last?:string)=>{
    const [a,b]=periodDates(view,today),metric=extra.metric||view.metric;
    return drill({person_id:person.person_id,metric,other_person_id:extra.other_person_id,pairing:extra.pairing,starts_on:first||a,ends_on:last||b,
      workspace_id:extra.workspace_id,goal_id:extra.goal_id,...(WISH(metric)||extra.goal_id?{}:workParams(view))},
      `${measureLabel(metric)} · ${person.name}${extra.other_name?' with '+extra.other_name:''}`,zone,links);
  };

  // ---- toolbar: the shared collection toolbar. Saved view → period (month, period, dates) → context (Measure) → Search → Filter → Group → Sort → View settings ----
  function toolbar(first:string,last:string){
    const period=select('Period',PERIODS,view.period);
    period.input.addEventListener('change',()=>{const p=period.input.value as Period;periodChosen=true;rotaMonth='';links.onPeriodChange?.();
      change(p==='custom'?{period:p,starts_on:first,ends_on:last}:{period:p,starts_on:null,ends_on:null});});
    const from=field('From','date',first,{required:true}),until=field('Until (included)','date',last,{required:true});lastDayIncluded(until.input);
    const dates=dateRange('Dates',from,until);dates.classList.add('labelled');  // dates need their words in view
    const checkDates=inlineCheck(until,()=>{const a=dayOf(from.input),b=dayOf(until.input);
      return a&&b&&b<a?`Choose ${showDay(a)} or later.`:'';});
    // Typing a date fires a change per keystroke: reload once the dates rest (400 ms) or the field is left, keeping
    // the toolbar (and the caret) in place.
    let timer=0;
    const showInvalidRange=(a:string)=>{
      invalidDates=true;++drawSerial;footStatus.textContent='';
      for(const answers of [keptAnswers(DRAFT_READS),keptAnswers(PUBLISHED_READS)]){
        for(const [path,entry] of answers)if(!entry.done){entry.stop.abort();answers.delete(path);}}
      if(root.firstElementChild){
        while(root.lastElementChild!==root.firstElementChild)root.lastElementChild!.remove();
        root.append(empty('End date is before start date',`Choose ${showDay(a)} or later to load the report.`,null,'calendar'));
        root.dataset.ready='true';
      }
    };
    const apply=()=>{clearTimeout(timer);if(view.period!=='custom')return;checkDates();const a=dateValue(from.input),b=dateValue(until.input);
      if(a&&b&&a>=b){showInvalidRange(a);return;}
      if(a&&b&&a<b&&(invalidDates||a!==view.starts_on||b!==view.ends_on)){invalidDates=false;periodChosen=true;rotaMonth='';links.onPeriodChange?.();view={...view,starts_on:a,ends_on:b};draw(true);}};
    for(const f of [from,until]){for(const e of ['input','change'])f.input.addEventListener(e,()=>{if(f===from)checkDates();clearTimeout(timer);timer=window.setTimeout(apply,400);});f.input.addEventListener('blur',apply);}
    const measure=select('Measure',MEASURES,view.metric);measure.input.addEventListener('change',()=>{goalPick=null;measureChosen=true;change({metric:measure.input.value});});
    const shownMonth=monthInView();
    const rotaNav=planner?periodNav(new Date(shownMonth+'-01T12:00:00Z').toLocaleString('en-GB',{month:'long',year:'numeric',timeZone:'UTC'}),'month',
      {days:[],page:0,has_previous:true,has_next:true,unit:'month',label:''},p=>{rotaMonth=addMonthsTo(shownMonth,p);links.onPeriodChange?.();draw();},'The rota whose score and Balance goals are shown'):null;
    bar=collectionToolbar({label:'Fairness',key:'fairness',
      period:[...(rotaNav?[rotaNav]:[]),period.wrap,...(view.period==='custom'?[dates]:[])],
      context:[measure.wrap],
      // Planners find a person in the Distribution list at once (staff see only their own row).
      search:planner&&!view.hidden.includes('distribution')?{value:find,label:'Find a person',placeholder:'Find a person',onInput:q=>{find=q;if(q.trim())reveal('distribution');},
        // A person's own name only (Contains or Exact text); one repaint per frame.
        apply:()=>{if(!findQueued){findQueued=true;requestAnimationFrame(()=>{findQueued=false;repaint();});}},options:{value:()=>findOptions,set:o=>{findOptions=o;},can:{scopes:['all'],kinds:[]}}}:undefined,
      // Staff see their own numbers: Period and Measure only, no Filter, Saved views or View settings (I-19).
      filter:!planner?undefined:{count:activeFilters,
        clear:()=>change({who:null,assignment_type_ids:[],service_ids:[],location_ids:[]}),
        // Live, as every collection's Filter: each change reloads the dashboard in place (the toolbar and this popover stay).
        build:(panel,changed)=>{
          const set=(patch:Partial<View>)=>{view={...view,...patch};draw(true);changed();};
          const who=conditionBuilder(fields,view.who||null);who.root.addEventListener('change',()=>set({who:who.read()}));
          const types=multiPick('Duty types',(cat('assignment_types')).map(r=>({value:r.id,label:labelOf(r),tone:'place'})),view.assignment_type_ids,v=>set({assignment_type_ids:v}),'Any duty type');
          const clinics=multiPick('Clinics',(cat('services')).map(r=>({value:r.id,label:labelOf(r),tone:'place'})),view.service_ids,v=>set({service_ids:v}),'Any clinic');
          const places=multiPick('Locations',(cat('locations')).map(r=>({value:r.id,label:labelOf(r),tone:'place'})),view.location_ids,v=>set({location_ids:v}),'Any location');
          const inside=check('Include locations inside',view.within);inside.input.addEventListener('change',()=>set({within:inside.input.checked}));
          panel.classList.add('fx-filter-pop');
          panel.append(planner?el('div',{class:'popover-section'},el('span',{class:'popover-label'},'People'),el('div',{class:'audience-conditions'},who.root)):'',
            el('div',{class:'popover-section'},el('span',{class:'popover-label'},'Count only'),el('div',{class:'fx-row-fields'},el('div',{class:'field'},el('span',{class:'pick-label'},'Duty types'),types.wrap),el('div',{class:'field'},el('span',{class:'pick-label'},'or clinics'),clinics.wrap),
              el('div',{class:'field fx-loc'},el('span',{class:'pick-label'},'or locations'),el('div',{class:'fx-loc-row'},places.wrap,inside.wrap))),
              el('small',{class:'muted'},'One kind at a time. Wish points are never counted by duty type, clinic or location.')));
        }},
      // Group by who people are or by what the work was (the condition fields).
      group:planner?{options:GROUPS.filter(g=>g.value).map(g=>({key:g.value,label:g.label})),value:()=>view.group_by,set:k=>change({group_by:k})}:undefined,
      // Orders the Distribution list; the default is the people furthest from their share.
      sort:planner?{options:[{key:'value',label:'Highest first'},{key:'name',label:'Name'}],directions:false,value:()=>view.sort==='gap'?null:[view.sort,'asc'],set:v=>{view.sort=(v?.[0]||'gap') as View['sort'];reveal('distribution');repaint();}}:undefined,
      view:!planner?undefined:{active:()=>view.hidden.length>0||view.density!=='comfortable',build:panel=>panel.append(
        el('div',{class:'dt-pop-label'},'Sections'),el('div',{class:'dt-pop-list'},...SECTIONS.filter(([k])=>k!=='score'||planner).map(([k,label])=>{
          const c=check(label,!view.hidden.includes(k));c.input.addEventListener('change',()=>change({hidden:c.input.checked?view.hidden.filter(x=>x!==k):[...view.hidden,k]}));return c.wrap;})),
        // Manual activation: each density change reloads the dashboard.
        el('div',{class:'dt-pop-label',id:'fx-density'},'Density'),el('div',{class:'segmented',role:'radiogroup',activation:'manual','aria-labelledby':'fx-density'},...(['comfortable','compact'] as const).map(d=>{
          const b=el('button',{type:'button',role:'radio','aria-checked':String(view.density===d)},d[0].toUpperCase()+d.slice(1));b.addEventListener('click',()=>{panel.querySelectorAll('[role=radio]').forEach(n=>n.setAttribute('aria-checked',String(n===b)));change({density:d});});return b;})))},
      saved:!planner?undefined:(()=>{
        const applyPreset=(label:string,patch:Partial<View>)=>{open.add('distribution');viewId='';preset=label;view={...DEFAULT,...patch};rotaMonth='';periodChosen=false;links.onPeriodChange?.();draw();};
        const builtins:BuiltinView[]=[
          {label:'Default view',on:!viewId&&!preset,apply:()=>{viewId='';preset='';view={...DEFAULT};rotaMonth='';periodChosen=false;links.onPeriodChange?.();draw();}},
          ...(GROUPS.some(g=>g.value==='category_ids')?[{label:'Grouped by rank',on:!viewId&&preset==='Grouped by rank',apply:()=>applyPreset('Grouped by rank',{group_by:'category_ids'})}]:[]),
          {label:'Variance from fair share',on:!viewId&&preset==='Variance from fair share',apply:()=>applyPreset('Variance from fair share',{sort:'gap',group_by:'',hidden:[]})},
        ];
        return {name:()=>(saved||[]).find(x=>x.id===viewId)?.name||preset,dirty:()=>{const a=(saved||[]).find(x=>x.id===viewId);return !!a&&JSON.stringify(normal(a.definition.fairness))!==JSON.stringify(normal(view));},
          unavailable:()=>viewsError?{error:viewsError,retry:retrySavedViews}:null,
          items:close=>savedViewItems<Saved>({key:'fairness',noun:'fairness charts',saved:saved||[],activeId:viewId,builtins,
            current:()=>({fairness:clone(view)}),dirty:d=>JSON.stringify(normal(d.fairness))!==JSON.stringify(normal(view)),close,
            apply:v=>{viewId=v?.id||'';preset='';view=v?normal(v.definition.fairness):{...DEFAULT};rotaMonth='';periodChosen=false;links.onPeriodChange?.();draw();},
            done:(list,id)=>{saved=list;viewsError=null;viewId=id;if(id)preset='';draw();},
            reset:()=>{preset='';view={...DEFAULT};rotaMonth='';periodChosen=false;links.onPeriodChange?.();draw();}})};
      })()});
    bar.root.classList.add('fx-toolbar');
    // What the filter counts, in words under the toolbar; repainted in place as the live filter changes.
    const scopeLine=el('p',{class:'fx-scope muted'});
    paintScope=()=>{const whoText=conditionsText(audience(),labelFor);
      const counted=WORK.filter(k=>view[k].length).map(k=>`${({assignment_type_ids:'Duty types',service_ids:'Clinics',location_ids:'Locations'})[k]}: ${view[k].map(id=>labelFor(k,id)).join(', ')}${k==='location_ids'&&view.within?' and inside':''}`);
      scopeLine.hidden=!whoText&&!counted.length;scopeLine.replaceChildren(icon('filter'),[whoText?'People: '+whoText:'',...counted].filter(Boolean).join(' · '));};
    paintScope();
    return el('div',{},bar.root,scopeLine);
  }

  /** The rota these figures are of, unless the page's version picker already names it (a month may have two; a draft is never in it). */
  const rotaOf=(g:Row):HTMLElement|null=>{const w=g.workspace,v=links.version?.();if(!w)return null;
    const draft=w.status!=='published';return !draft&&v&&v.name===w.name&&String(v.starts_on).slice(0,10)===String(w.starts_on).slice(0,10)?null:el('small',{class:'muted truncate fx-rota-name'},w.name+(draft?' · draft':''));};
  /** A section's title with what it counts and how in its tip. */
  const titled=(text:string,label:string,tip:string,cls='')=>el('div',{class:'fx-title'},el('h2',{},text),tip?helpButton(label,tip,('page-info '+cls).trim()):'');
  /** The score has something of its own to say: this rota's, or an earlier one's. */
  const hasScore=(g:Row)=>!!g.schedule||((g.score_trend||[]) as Row[]).some(p=>p.score!=null);

  // ---- schedule score ----
  function scoreSection(g:Row,action:Node|null):Child[]{
    const s=g.schedule,trend=(g.score_trend||[]) as Row[];
    const scored=trend.filter(p=>p.score!=null);
    const open=(p:Row)=>links.publication?.(p.publication_id);
    const h=el('div',{class:'fx-head'},el('h2',{},'Schedule score'),rotaOf(g));
    if(!g.workspace)return [h,emptyLine('No published rota in this period.',action)];
    const nameOf=(pid:string)=>fullNameOf(cat('people').find(p=>p.id===pid));
    const why=s?scoreWhy(s,nameOf):[];
    // At 100 nothing was lost: no breakdown to open.
    const detail=s&&s.score<100?button('Why this score',()=>{},'ghost small',{'aria-haspopup':'dialog','aria-expanded':'false'}):null;
    if(detail){detail.addEventListener('click',()=>popover(detail,panel=>panel.append(...scoreWhy(s,nameOf)),{label:'Why this score',placement:'below'}));}
    // One score is a sentence, unless it is this rota's own, already beside it.
    const past=scored.length>1?[scoreTrend(trend,open,zone)]:!scored.length?[]:trend.filter(p=>!s||p.name!==g.workspace.name||p.score!==s.score).map(p=>p.score!=null?oneScore(p,open,zone)
      :el('p',{class:'fx-one'},button(String(p.name),()=>open(p),'link-button'),' · no score'));  // beside one that has a score, a rota without is said
    if(!s&&!past.length)return [h,emptyLine('No score was stored for this published rota.')];
    return [h,el('div',{class:'fx-score-row'},s?el('div',{class:'fx-score'},el('div',{class:'fx-score-num'},el('strong',{class:'fx-big'},num(s.score)),el('span',{class:'muted'},'/ 100'),
      badge(s.publishable?'Publishable':'Not publishable',s.publishable?'ok':'err'),s.fresh===false&&g.workspace?.status!=='published'?badge('Check again for a current score','warn'):'',detail),why[1]||''):null,past.length?el('div',{class:'fx-score-past'},...past):null)];
  }

  // ---- goals ----
  function goalsSection(g:Row,first:string,last:string,action:Node|null):Child[]{
    const goals=(g.goals||[]) as Row[];
    const h=el('div',{class:'fx-head'},el('h2',{},planner?'Is this rota fair?':'Is my share fair?'),rotaOf(g));
    if(!g.workspace)return [h,emptyLine('No published rota in this period.',action)];
    if(!goals.length)return [h,empty('No balance goals',editor?'Add a Balance goal under Rules to track how evenly something is shared.':planner?'No goal tracks how evenly work is shared yet.':'Your coordinator has not set any goals for how evenly work is shared.',editor?button('Open rules',()=>ctx.navigate('rules'),'secondary small'):null,'rules')];
    // A card is named once ("Weekly clinical target", never "… target target"); goals of one rule that differ only by
    // their period (one per week) say which period (LIVE-42).
    const {title,shown}=visibleGoals(goals);
    const workload=(goal:Row)=>goal.metric==='workload';
    const sessions=(goal:Row,r:Row)=>void drillFor(r,workload(goal)?{metric:goal.metric,workspace_id:g.workspace.id,goal_id:goal.goal_id}
      :goal.metric==='pair_exposure'?{metric:'pair_exposure',other_person_id:r.partner_id,other_name:r.partner_name}:{metric:goal.metric},
      workload(goal)?g.workspace.starts_on:goal.period_start||first,workload(goal)?g.workspace.ends_on:goal.period_end||last);
    const rowsOf=(goal:Row)=>((goal.pairs?.length?goal.pairs:goal.people)||[]) as Row[],outOf=(goal:Row)=>rowsOf(goal).filter(r=>r.status!=='within');
    const byExcess=(rows:Row[])=>rows.slice().sort((a,b)=>Math.abs(goalExcess(b))-Math.abs(goalExcess(a)));
    const past=(goal:Row,r:Row)=>{const x=goalExcess(r);return x?`${countUnit(Math.abs(x),goal.unit)} ${x>0?'over':'under'}`:'';};
    const nameOf=(r:Row)=>{const who=r.name+(r.partner_name?' · '+r.partner_name:''),shown=personName(r.person_id,r.name)+(r.partner_name?' · '+personName(r.partner_id,r.partner_name):'');
      return el('span',{class:'truncate','data-ctip':who},shown,shown===who?'':el('span',{class:'sr-only'},', '+who));};
    const person=(goal:Row,r:Row)=>{const b=el('button',{type:'button',class:'fx-link'},planner?nameOf(r):el('span',{class:'sr-only'},nameOf(r),' '),el('small',{class:'muted'},[countUnit(r.actual,goal.unit),past(goal,r)].filter(Boolean).join(' · ')));
      if(!r.partner_name)describePerson(b,r.person_id,fullName(r.person_id,r.name));  // a pair names two people: its own words stay
      b.addEventListener('click',()=>sessions(goal,r));return el('li',{},b);};
    // The whole list docks beside the page (C26: lists are panels, never modals); a long one gets the panel search.
    const allOut=(goal:Row,out:Row[],over:number)=>out.length>over?button(`All ${out.length}`,()=>dockPanel({key:'fairness-goal',title:title(goal),sub:`${out.length} outside the goal · ${goal.unit}`,build:({body})=>{
      const items=byExcess(out).map(r=>person(goal,r)),none=emptyLine('No one matches');none.hidden=true;
      const find=out.length>LONG_LIST?panelSearch('Find a person','Find a person',q=>{const s=q.toLocaleLowerCase();let n=0;
        for(const li of items){li.hidden=!!s&&!li.textContent!.toLocaleLowerCase().includes(s);if(!li.hidden)n++;}none.hidden=n>0;},'fx-find'):null;
      body.append(...(find?[find]:[]),el('ul',{class:'fx-list'},...items),none);}}),'ghost small'):null;
    const counts=(goal:Row)=>byAudience(goal,goals)?goalName(goal):measureLabel(goal.metric);
    const trendOf=(goal:Row)=>{const trend=(goal.trend||[]).map((t:Row)=>t.score);  // a chart starts at two points (DESIGN.md)
      return trend.length>1?sparkline(trend,`${title(goal)} score by publication: ${trend.map((v:number)=>num(v,0)).join(', ')}`):null;};
    const score=(goal:Row)=>goal.score!=null&&rowsOf(goal).length?el('span',{class:'fx-goal-mark'},el('strong',{class:'fx-goal-score'},num(goal.score,0)),el('small',{class:'muted'},'/ 100')):null;
    const side=(goal:Row)=>el('span',{class:'fx-goal-side'},trendOf(goal),score(goal));
    // A goal's name shows everyone against it, in the list below (a goal of pairs has no such list).
    // Its strength is in the name's tip, by pointer and by keyboard; where the name opens nothing, behind a "?".
    const heading=(goal:Row):HTMLElement[]=>{const tip=`${title(goal)} · ${levelWords(goal.strength||'medium')}`;
      if(goal.pairs?.length||!goal.people?.length||view.hidden.includes('distribution'))return [el('div',{class:'fx-title'},el('h3',{class:'clamp-2','data-ctip':tip},title(goal)),helpButton('About '+title(goal),levelWords(goal.strength||'medium'),'page-info'))];
      const b=el('button',{type:'button',class:'fx-goal-open','data-tip':tip,'aria-label':shownName([title(goal)],'Compare everyone with this goal')},el('span',{class:'clamp-2'},title(goal)));
      b.addEventListener('click',()=>{goalPick=String(goal.goal_id);bring=true;open.add('distribution');draw(true);});return [el('h3',{'data-ctip':tip},b)];};
    const top=(goal:Row)=>el('div',{class:'fx-goal-top'},el('div',{class:'fx-goal-name'},...heading(goal),el('span',{class:'sr-only'},levelWords(goal.strength||'medium')),hasLabelPart(title(goal),counts(goal))?null:el('small',{class:'muted'},counts(goal))),side(goal));

    const main=leadGoal(shown);
    const lead=(goal:Row)=>{
      const rows=goal.people as Row[],unit=goal.unit,v=goalVerdict(goal,title(goal),planner),SHOWN=5;
      const above=byExcess(rows.filter(r=>r.status==='above')),below=byExcess(rows.filter(r=>r.status==='below'));
      // A goal that sets no minimum says nothing against a light load; it is still where duties can go.
      const light=planner&&above.length&&!below.length?rows.filter(r=>r.status==='within').sort((a,b)=>a.actual-b.actual):[];
      // Days available, without a reason: once when everyone listed has the whole rota, a column when anyone has not.
      const rotaDays=Math.round((Date.parse(g.workspace.ends_on)-Date.parse(g.workspace.starts_on))/864e5),daysOf=(r:Row)=>g.rota_days_available?.[r.person_id] as number|undefined;
      const listed=planner?[...above.slice(0,SHOWN),...below.slice(0,SHOWN),...light.slice(0,SHOWN)]:[],known=listed.some(r=>daysOf(r)!=null),whole=known&&listed.every(r=>daysOf(r)===rotaDays);
      // The dots already name an equal share where it falls; any other way of sharing is named here.
      const basis=goalBasis(goal),named=planner&&new Set(rows.map(r=>num(r.expected))).size===1;
      const tip=[`${title(goal)}: ${counts(goal)}, ${levelWords(goal.strength||'medium').toLowerCase()}.`,basis?basis+'.':'',whole?`Everyone listed is available all ${plural(rotaDays,'day')}.`:'',
        light.length||below.length?`Before you move duties, check who can take more: part-time hours and who may work each clinic are not shown here.${known?' Days available exclude leave and rotations elsewhere.':''}`:''].filter(Boolean).join(' ');
      const verdict=el('div',{class:'fx-verdict '+v.tone},el('p',{class:'fx-verdict-words'},icon(v.tone==='out'?'alert':'check'),el('strong',{},v.text),basis&&!named?badge(SHARE_BADGE[String(goal.share_by)]||'','neutral'):null,helpButton('About this goal',tip,'page-info')),v.more?el('p',{class:'muted'},v.more):null);
      if(!planner){const r=rows[0],most=Math.max(r.actual,r.high??0,r.expected)||1,bar=el('span',{class:'fx-track','aria-hidden':'true'},el('span',{class:'fx-band'}),el('span',{class:'fx-fill '+r.status}));
        for(const [k,x] of [['--v',r.actual],['--lo',r.low??0],['--hi',r.high??most]] as const)bar.style.setProperty(k,String(Math.min(1,x/most)));
        const allowed=goalRange(rows,unit).replace(/^./,c=>c.toUpperCase());  // the bar is their own; the words at its end are what the goal allows
        const b=el('button',{type:'button',class:'fx-own','aria-label':shownName([allowed],`you have ${countUnit(r.actual,unit)}. Show sessions`)},bar,el('span',{class:'fx-val'},allowed));b.addEventListener('click',()=>sessions(goal,r));
        return el('article',{class:'fx-goal lead','aria-label':title(goal)},verdict,b);}
      // A bar means one thing in every list: all they have in this goal, from 0, on one scale, with their own limit marked.
      const bound=(r:Row):number=>r.status==='below'?r.low??r.expected:r.high??r.expected,most=Math.max(1e-9,...rows.map(r=>Math.max(r.actual,bound(r))));
      const key=legend(),What=MEASURED[unit]||measureLabel(goal.metric);
      const load=(r:Row)=>{const fill=el('span',{class:'fx-fill '+r.status}),mark=el('span',{class:'fx-exp'}),bar=el('span',{class:'fx-track','aria-hidden':'true'},fill,mark);
        bar.style.setProperty('--v',String(r.actual/most));bar.style.setProperty('--e',String(bound(r)/most));
        key.mark(fill,'is:'+r.status,'lg-dot fx-dot '+r.status,GOAL_STATE[r.status]||r.status,['above','within','below'].indexOf(r.status));
        key.mark(mark,r.status==='below'?'minimum':'limit',el('span',{class:'lg-tick fx-exp','aria-hidden':'true'}),r.status==='below'?'Minimum':'Limit',5);return bar;};
      // One heading over each column, so a row is a name, a bar and its numbers.
      const list=(cls:string,head:string,by:string,rows:Row[],from:(r:Row)=>number,all:HTMLElement|null)=>rows.length?el('section',{class:'fx-side '+cls},el('h3',{},head),
        el('ul',{class:'fx-loads'+(known&&!whole?' with-days':'')},el('li',{class:'fx-load-heads','aria-hidden':'true'},el('span',{},''),known&&!whole?el('span',{},'Days available'):null,el('span',{class:'fx-track-head'},''),el('span',{},What),el('span',{},by)),
          ...rows.slice(0,SHOWN).map(r=>{const who=personName(r.person_id,r.name),past=num(Math.abs(from(r))),days=daysOf(r),free=known&&!whole?days==null?'—':`${days} of ${rotaDays}`:'';
            const b=el('button',{type:'button',class:'fx-load','aria-label':shownName([who,free,num(r.actual),past],`${who===r.name?'':r.name+', '}${countUnit(r.actual,unit)}, ${countUnit(Math.abs(from(r)),unit)} ${cls==='above'?'over the limit':cls==='below'?'under the minimum':'below the limit'}${days==null?'':`, available ${days} of ${plural(rotaDays,'day')}`}. Show sessions`)},
              nameOf(r),free?el('span',{class:'fx-load-days'},free):null,load(r),el('span',{class:'fx-val'},num(r.actual)),el('span',{class:'fx-load-past'},past));
            b.addEventListener('click',()=>sessions(goal,r));return el('li',{},describePerson(b,r.person_id,fullName(r.person_id,r.name)));})),all):null;
      const lists=[list('above','Over the limit','Over by',above,goalExcess,allOut(goal,above,SHOWN)),list('below','Under the minimum','Under by',below,goalExcess,allOut(goal,below,SHOWN)),
        list('light','Lightest loads','Below limit by',light,r=>(r.high??r.expected)-r.actual,null)].filter((x):x is HTMLElement=>!!x);
      const draft=g.workspace.status!=='published',day=String(g.workspace.starts_on).slice(0,10);
      const go=links.publication?button(draft?'Open this draft':'Open this rota',()=>{if(draft)ctx.setWorkspace(g.workspace.id);ctx.navigate(`schedule/month/${day}${draft?'?edit='+encodeURIComponent(g.workspace.id):''}`);},'secondary small'):null;
      const rule=editor&&goal.policy_id?button('Change this goal',()=>ctx.navigate('rules/'+encodeURIComponent(goal.policy_id)),'ghost small'):null;
      return el('article',{class:'fx-goal lead','aria-label':title(goal)},verdict,rows.length>1||lists.length?el('div',{class:'fx-chart fx-weigh'},rows.length>1?goalDots(rows,unit,r=>sessions(goal,r),key):null,lists.length?el('div',{class:'fx-sides'},...lists):null,key.root):null,
        el('div',{class:'fx-next'},go,rule));};
    const card=(goal:Row)=>{const rows=rowsOf(goal),out=byExcess(outOf(goal)),range=goal.pairs?.length?'':goalRange(rows,goal.unit);
      return el('article',{class:'fx-goal'},top(goal),range?el('small',{class:'muted'},`Allowed: ${range}`):null,
        out.length?el('div',{},el('span',{class:'fx-out'},icon('alert'),planner?`${goal.pairs?.length?plural(out.length,'pair'):out.length} outside the goal`:'You are outside the goal'),el('ul',{class:'fx-list'},...out.slice(0,3).map(r=>person(goal,r))),allOut(goal,out,3))
          // An empty audience scores 100 on the server: a warning, never a perfect score.
          :!rows.length?el('span',{class:'fx-out'},icon('alert'),'Applies to nobody in this rota')
          :el('span',{class:'fx-ok'},icon('check'),planner?'Everyone within the goal':'You are within the goal'));};
    const others=shown.filter(goal=>goal!==main);
    if(main)h.append(el('small',{class:'muted fx-lead-name'},[title(main),hasLabelPart(title(main),counts(main))?'':counts(main)].filter(Boolean).join(' · ')),side(main));
    return [h,main?lead(main):'',others.length?el('div',{class:'fx-goals'},...others.map(card)):''];
  }

  // ---- distribution ----
  function distributionSection(d:Row,first:string,last:string,groupNote='',goals:Promise<Row[]>=Promise.resolve([]),left=0):Child[]{
    const goal=d.basis==='goal';if(goal)groupNote='';  // a goal owns its scope and groups
    let rows=((d.people||[]) as Row[]).map(r=>goal?{...r,value:r.actual}:r);let only:Row|null=null;
    const pick=select('Compare with',[{value:'',label:'General guide (not a goal)'}],'');pick.wrap.hidden=true;
    void goals.then(all=>{const list=all.filter(x=>!x.pairs?.length),labels=goalLabels(all,goalLookup,zone);if(!list.length)return;
      pick.input.append(...list.map(x=>el('option',{value:String(x.goal_id)},goalOptionLabel(x,labels.get(x)!,all))));
      pick.input.value=goal?String(d.goal_id):'';if(rows.length||!activeFilters())pick.wrap.hidden=false;},()=>{});  // no goals (or none read): the reference alone, no picker
    pick.input.addEventListener('change',()=>{goalPick=pick.input.value;draw(true);});
    const basis=goal?rows.some(r=>r[BASIS_COLUMN[d.share_by]?.[1]]!=null)?BASIS_COLUMN[d.share_by]:undefined:BASIS_COLUMN[d.share_by==='offered'?'offered':'available_days'];
    // A goal's figures count its own period (Workload: the rota): it is named when it is not the toolbar's, and a figure opens
    // the sessions of that period, so the two agree.
    const rota=d.metric==='workload'&&d.workspace,[from,to]=(rota?[rota.starts_on,rota.ends_on]:[d.period_start,d.period_end]).map(x=>String(x||'').slice(0,10));
    const when=goal&&from&&to&&(from!==first||to!==last)?el('small',{class:'muted'},`${formatDate(from,zone)} – ${formatDate(lastIncludedDate(to),zone)}`):null;
    const drillOf=(r:Row)=>goal?drillFor(r,{metric:d.metric,...(rota?{workspace_id:rota.id,goal_id:d.goal_id}:{})},from,to):drillFor(r);
    const own=(m:string)=>planner?`${measureLabel(m)} per person`:`Your ${measureLabel(m).toLowerCase()}`;
    const h=el('div',{class:'fx-head'},titled(own(d.metric),'How this is shared',basisWords(d),'fx-basis'),when,pick.wrap);
    const key=legend();
    if(!rows.length){bar?.shown(0,undefined,['person','people']);
      if(activeFilters()){filteredEmptySections.add('distribution');return [h];}
      return [h,empty('Nothing published in this period',`No published ${measureLabel(d.metric).toLowerCase()} in this period.`,null,'chart')];}
    // No days available anywhere: nothing is published in the period (the ledger counts published rotas only).
    if(rows.every(r=>r.expected==null))return [h,empty('Nothing published in this period','Choose another period.',links.publication?button('Open Schedule',()=>{location.hash='schedule';},'secondary small'):null,'chart')];
    // Everyone at 0 of an expected 0 is not "within range": nothing was counted (the same answer as the months below, I-29).
    if(rows.every(r=>!r.value&&!r.expected))return [h,empty('Nothing counted in this period','',null,'chart')];
    // The column heads stand in the list itself (they stay in view as it scrolls): one set of columns for them and every row.
    const heads=el('div',{class:'fx-dhead','aria-hidden':'true'},el('span',{},'Person'),el('span',{},''),el('span',{},measureLabel(d.metric)),el('span',{},'Expected'),el('span',{},''));
    const list=el('div',{class:'fx-dist',role:'list'}),groupsBox=el('div',{});
    const gap=(r:Row)=>r.expected==null?0:Math.abs(r.value-r.expected);
    const words=(r:Row)=>r.status==='above'?`above by ${num(r.value-r.expected)}`:r.status==='below'?`below by ${num(r.expected-r.value)}`:'';
    // Each person's row is built once and reused: Find, Sort and a group pick only reorder and show them (perf PI-4).
    const built=new Map<string,HTMLElement>();
    function paint(){
      const q=find.trim().toLocaleLowerCase(),m=findOptions&&recordMatcher(find,findOptions);
      // A Set, not a scan of the chosen people per row: paint runs on every keystroke in Find.
      const picked=only?new Set(only.person_ids):null;
      const shown=(picked?rows.filter(r=>picked.has(r.person_id)):rows).filter(r=>findOptions?!m||m({own:()=>[r.name]}):!q||String(r.name).toLocaleLowerCase().includes(q)).sort(view.sort==='name'?(a,b)=>String(a.name).localeCompare(String(b.name)):view.sort==='value'?(a,b)=>b.value-a.value:(a,b)=>gap(b)-gap(a));
      const max=Math.max(1e-9,...shown.map(r=>Math.max(r.value,r.high??0,r.expected??0)));
      key.clear();for(const g of groupMarks)g();
      bar?.shown(shown.length,undefined,['person','people']);  // the server applied the filters: no "of"
      if(!shown.length){list.replaceChildren(heads,emptyLine('No one matches the search.',null,'fairness-empty'));return;}
      const STATUS:Record<string,string>={within:'Total, on share',above:'Total, above share',below:'Total, below share'};
      list.replaceChildren(heads,...shown.map(r=>{
        const kept=built.get(r.person_id);
        if(kept){const b=kept.firstElementChild as HTMLElement;scale(b,r);marks(b,r);return kept;}
        const who=personName(r.person_id,r.name),status=r.status==='above'||r.status==='below'?signed(r.value-r.expected):'';
        const b=el('button',{type:'button',class:'fx-drow','aria-label':shownName([who,num(r.value),r.expected!=null?num(r.expected):'',status],
            `${who===r.name||!r.name?'':r.name+', '}${countUnit(r.value,d.unit)}${r.expected!=null?`, expected ${num(r.expected)} (range ${num(r.low)}–${num(r.high)})${r.status==='within'?', within range':status?', '+words(r):''}`:''}. Show sessions`)},
          describePerson(el('span',{class:'fx-name truncate'},who),r.person_id,fullName(r.person_id,r.name)),
          el('span',{class:'fx-track','aria-hidden':'true'},r.low!=null?el('span',{class:'fx-band'}):'',el('span',{class:'fx-fill '+(r.status||'')}),r.expected!=null?el('span',{class:'fx-exp'}):''),
          el('span',{class:'fx-val'},num(r.value)),el('span',{class:'fx-expv muted'},r.expected!=null?num(r.expected):'—'),
          el('span',{class:'fx-status '+(r.status||'')},r.status==='within'?icon('check'):r.status?icon('alert'):'',status));
        scale(b,r);marks(b,r);b.addEventListener('click',()=>void drillOf(r));
        describePerson(b,r.person_id,fullName(r.person_id,r.name),true);const item=el('div',{role:'listitem'},b);built.set(r.person_id,item);return item;
      }));
      // A row's fill, band and expected tick, each drawn as its key entry (again after the key is cleared).
      function marks(b:HTMLElement,r:Row){const t=b.querySelector('.fx-track')!;
        key.mark(t.querySelector('.fx-fill')!,'fill:'+(r.status||''),el('span',{class:'lg-bar fx-fill '+(r.status||''),'aria-hidden':'true'}),STATUS[r.status]||'Total',0);
        if(r.low!=null)key.mark(t.querySelector('.fx-band')!,'band',el('span',{class:'lg-bar fx-band','aria-hidden':'true'}),goal?'Expected band (the goal’s leeway)':'General guide (not a goal’s)');
        if(r.expected!=null)key.mark(t.querySelector('.fx-exp')!,'exp',el('span',{class:'lg-tick fx-exp','aria-hidden':'true'}),'Expected share');}
      // The bars are drawn against the largest value shown, so a search rescales them.
      function scale(b:HTMLElement,r:Row){b.style.setProperty('--v',String(r.value/max));
        if(r.low!=null){b.style.setProperty('--lo',String(r.low/max));b.style.setProperty('--hi',String(Math.min(1,(r.high??r.low)/max)));b.style.setProperty('--e',String(r.expected/max));}}
    }
    const groups=(d.groups||[]) as Row[],byWork=d.group_kind==='work',field=view.group_by as WorkFilter,groupMarks:(()=>void)[]=[];
    if(groupNote){groupsBox.className='fx-groups';groupsBox.append(note(groupNote,'info'));}
    else if(groups.length){
      // People groups: average per person against their expected share; the row shows only that group.
      // Work groups (clinic, duty type, location): what was done there, per person who did any; the row counts only it.
      const gmax=Math.max(1e-9,...groups.map(g=>Math.max(byWork?g.value:g.mean,g.expected_mean||0)));
      const only1=(g:Row)=>byWork&&!!g.key&&view[field]?.length===1&&view[field][0]===g.key;
      groupsBox.className='fx-groups';
      groupsBox.append(el('span',{class:'popover-label'},`By ${fieldLabel(view.group_by).toLowerCase()} · ${byWork?'total, and people who did any':'average per person'}`),...groups.map(g=>{
        const counts=byWork&&!!g.key,shown=byWork?g.value:g.mean;
        const b=el('button',{type:'button',class:'fx-drow fx-grow'+(byWork?' work':''),'aria-pressed':String(only1(g)),
          'aria-label':shownName([g.label,g.people,num(shown),num(g.expected_mean)],byWork?`${countUnit(g.value,d.unit)} by ${plural(g.people,'person','people')}. ${counts?(only1(g)?'Count every '+fieldLabel(field).toLowerCase()+' again':'Count only this '+fieldLabel(field).toLowerCase()):'Show only these people'}`
            :`${plural(g.people,'person','people')}, average ${countUnit(g.mean,d.unit)}, expected ${num(g.expected_mean)}. Show only this group`)},
          el('span',{class:'fx-name truncate'},g.label,el('small',{class:'muted'},' '+g.people)),el('span',{class:'fx-track','aria-hidden':'true'},el('span',{class:'fx-fill'}),g.expected_mean!=null?el('span',{class:'fx-exp'}):''),
          el('span',{class:'fx-val'},num(shown)),el('span',{class:'fx-expv muted'},num(g.expected_mean)),el('span',{class:'fx-status'},''));
        b.style.setProperty('--v',String(shown/gmax));if(g.expected_mean!=null)b.style.setProperty('--e',String(g.expected_mean/gmax));
        // A group's bar is drawn in the groups' own colour; its swatch takes it from the same token.
        const fill=b.querySelector('.fx-fill')!,exp=b.querySelector('.fx-exp');
        groupMarks.push(()=>{const sw=el('span',{class:'lg-bar fx-fill','aria-hidden':'true'});sw.style.setProperty('background','var(--teal-c)');
          key.mark(fill,'gfill',sw,byWork?'Group total':'Group average per person',0);if(exp)key.mark(exp,'exp',el('span',{class:'lg-tick fx-exp','aria-hidden':'true'}),'Expected share');});
        b.addEventListener('click',()=>{
          if(counts){change({[field]:only1(g)?[]:[g.key],...(field==='location_ids'?{within:false}:{})});return;}
          only=only===g?null:g;groupsBox.querySelectorAll('[aria-pressed]').forEach(n=>n.setAttribute('aria-pressed',String(n===b&&!!only)));paint();});
        return b;}));
    }
    paint();repaint=paint;
    const out=left?el('p',{class:'fx-left-out muted'},plural(left,'person is','people are')+' not in this goal',button('Show everyone',()=>{goalPick='';bring=true;draw(true);},'ghost small')):null;
    return [h,out,groupsBox,list,key.root,
      // Overtime shares by offered hours: the table shows the hours each share was worked out from.
      asTable(`${measureLabel(d.metric)} as a table`,['Person',...(basis?[basis[0]]:[]),d.unit,'Expected','Band'],rows.map(r=>[r.name,...(basis?[num(r[basis[1]],basis[2])]:[]),num(r.value),num(r.expected),r.low!=null?`${num(r.low)}–${num(r.high)}`:'—']))];
  }

  // ---- trends per person ----
  function peopleSection(d:Row,first:string,last:string):Child[]{
    const all=(d.people||[]) as Row[],chosen=!!tree(view.trend_who)&&planner;
    // Nobody chosen: the people furthest from their share (the ones worth a look), else everyone shown.
    const gap=(r:Row)=>r.expected==null?0:Math.abs(r.value-r.expected);
    const rows=(chosen?all.slice().sort((a,b)=>b.value-a.value):all.slice().sort((a,b)=>gap(b)-gap(a))).slice(0,TREND_LINES);
    const who=el('button',{type:'button',class:'button secondary small',...popup('dialog')},icon('people'),
      el('span',{class:'label truncate'},`People: ${chosen?conditionsText(view.trend_who,labelFor):'furthest from share'}`));
    who.addEventListener('click',()=>popover(who,(panel,close)=>{const c=conditionBuilder(fields,view.trend_who||null);panel.classList.add('fx-filter-pop');
      panel.append(el('div',{class:'popover-section'},el('span',{class:'popover-label'},'Draw a line for'),el('div',{class:'audience-conditions'},c.root),
        el('small',{class:'muted'},`Up to ${TREND_LINES} lines; everyone chosen is in the table.`)),
        el('div',{class:'popover-section fx-pop-actions'},button('Furthest from share',()=>{close();change({trend_who:null});},'ghost small'),button('Apply',()=>{close();change({trend_who:c.read()});},'primary small')));},
      {label:'People to draw',placement:'below',edits:true}));
    const title=planner?`${measureLabel(d.metric)} per person by month`:`Your ${measureLabel(d.metric).toLowerCase()} by month`;
    const hasMonths=all.some(r=>Object.keys(r.months||{}).length>0);
    const h=el('div',{class:'fx-head'},el('h2',{},title),chosen&&hasMonths&&all.length>rows.length?el('small',{class:'muted'},`Highest ${rows.length} of ${all.length}`):'',planner?el('div',{class:'fx-head-tools'},who):'');
    if(!all.length){bar?.shown(0,undefined,['person','people']);
      if(!chosen&&activeFilters()){filteredEmptySections.add('people');return [h];}
      return [h,chosen?empty('Nobody to show','',null,'people')
        :empty('Nothing published in this period',`No published ${measureLabel(d.metric).toLowerCase()} in this period.`,null,'chart')];}
    if(!hasMonths)return [h,empty('Nothing counted in this period','',null,'chart')];
    return [h,personLines(rows,monthsOf(first,last),d.unit,measureLabel(d.metric),r=>void drillFor(r)),
      asTable(`${title} as a table`,['Person',...monthsOf(first,last).map(monthName),'Total'],
        (chosen?all:rows).map(r=>[r.name,...monthsOf(first,last).map(m=>num(r.months?.[m]??0)),num(r.value)]))];
  }

  // ---- trends ----
  function trendsSection(o:Row,l:Row,first:string,last:string):Child[]{
    const h=el('div',{class:'fx-head'},el('h2',{},'Overtime & team lead turns'));
    const who=(d:Row)=>(month:string)=>{
      const rows=(d.people as Row[]).filter(r=>r.months?.[month]).sort((a,b)=>b.months[month]-a.months[month]);
      const [a,b]=[month+'-01',new Date(Date.UTC(+month.slice(0,4),+month.slice(5,7),1)).toISOString().slice(0,10)];
      if(!planner&&rows.length===1){void drillFor(rows[0],{metric:d.metric},a<first?first:a,b>last?last:b);return;}  // staff: their own sessions
      dockPanel({key:'fairness-month',title:`${measureLabel(d.metric)} · ${month}`,sub:plural(rows.length,'person','people'),build:({body})=>body.append(el('ul',{class:'fx-list'},...rows.map(r=>{
        const x=el('button',{type:'button',class:'fx-link'},nameText(r.person_id,r.name),el('small',{class:'muted'},` ${countUnit(r.months[month],d.unit)}`));// Opened from this panel, the person's drill-down comes back to it (Back).
        x.addEventListener('click',()=>{void drillFor(r,{metric:d.metric},a<first?first:a,b>last?last:b);});return el('li',{},x);})))});
    };
    return [h,el('div',{class:'fx-trends'},...[o,l].map(d=>el('div',{},el('h3',{},measureLabel(d.metric)),monthBars(d.months||{},d.unit,measureLabel(d.metric)+' per month',who(d)))))];
  }

  // ---- exposure ----
  function exposureSection(x:Row,first:string,last:string):Child[]{
    const conf=(which:'rows'|'cols',text:string)=>{
      const b=el('button',{type:'button',class:'button secondary small',...popup('dialog')},icon('people'),el('span',{class:'label truncate'},`${text}: ${conditionsText(view[which],labelFor)||'everyone'}`));
      b.addEventListener('click',()=>popover(b,(panel,close)=>{const c=conditionBuilder(fields,view[which]||null);panel.classList.add('fx-filter-pop');
        panel.append(el('div',{class:'popover-section'},el('span',{class:'popover-label'},text),el('div',{class:'audience-conditions'},c.root)),
          el('div',{class:'popover-section fx-pop-actions'},button('Everyone',()=>{close();change({[which]:null});},'ghost small'),button('Apply',()=>{close();change({[which]:c.read()});},'primary small')));},{label:text,placement:'below',edits:true}));
      return b;};
    const pairing=select('Together means',[{value:'present',label:'On the same session'},{value:'supervised',label:'Named supervisor'}],view.pairing);
    pairing.input.addEventListener('change',()=>change({pairing:pairing.input.value as View['pairing']}));
    let rows=x.rows as Row[],cols=x.cols as Row[],cells=x.cells as number[][];
    // A whole department is a 300 × 300 grid (90,000 cells): show the people with the most sessions together and say so.
    // shortcut: capped in the page; the API still returns the full matrix — add a server limit if its size shows in timings.
    const CAP=30,allRows=rows.length,allCols=cols.length,totals=cells.map(r=>r.reduce((a,b)=>a+b,0));
    if(allRows>CAP||allCols>CAP){
      const colTotals=cols.map((_,j)=>cells.reduce((a,r)=>a+r[j],0));
      const ri=rows.map((_,i)=>i).sort((a,b)=>totals[b]-totals[a]).slice(0,CAP),cj=cols.map((_,j)=>j).sort((a,b)=>colTotals[b]-colTotals[a]).slice(0,CAP);
      rows=ri.map(i=>rows[i]);cols=cj.map(j=>cols[j]);cells=ri.map(i=>cj.map(j=>cells[i][j]));totals.splice(0,totals.length,...ri.map(i=>totals[i]));
    }
    const capped=rows.length<allRows||cols.length<allCols,hasData=!!rows.length&&!!cols.length&&cells.flat().some(Boolean);
    const title=titled('Exposure','About Exposure','Sessions together, rows with columns. Choose a number to see the sessions.');
    const capNote=capped&&hasData?el('small',{class:'muted fx-cap'},`Most together: ${rows.length} × ${cols.length} of ${allRows} × ${allCols}`):'';
    const h=el('div',{class:'fx-head'},title,capNote,
      el('div',{class:'fx-head-tools'},planner?conf('rows','Rows'):'',conf('cols','Columns'),pairing.wrap));
    if(!rows.length||!cols.length)return [h,empty('Nobody to compare','',null,'people')];
    if(!hasData)return [h,empty('No sessions together','',null,'people')];
    const max=Math.max(...cells.flat()),key=legend();
    // A level's sessions: level k holds the values in ((k-1)/5·max, k/5·max].
    const level=(v:number)=>Math.max(1,Math.ceil(v/max*5));
    const levelWords=(k:number)=>{const lo=Math.floor((k-1)*max/5)+1,hi=Math.floor(k*max/5);return lo<hi?`${num(lo)}–${num(hi)} sessions together`:`${plural(hi,'session')} together`;};
    const grid=el('table',{class:'fx-heat'},el('caption',{class:'sr-only'},`Sessions together, ${rows.length} rows by ${cols.length} columns`),
      el('thead',{},el('tr',{},el('th',{scope:'col',class:'fx-corner'},'Person'),...cols.map(c=>el('th',{scope:'col',class:'fx-col','data-ctip':c.name},nameText(c.person_id,c.name))),el('th',{scope:'col',class:'fx-col fx-total'},el('span',{},'Total')))),
      el('tbody',{},...rows.map((r,i)=>el('tr',{},el('th',{scope:'row',class:'truncate'},nameText(r.person_id,r.name)),...cols.map((c,j)=>{
        const v=cells[i][j],self=r.person_id===c.person_id;
        const td=el('td',{class:self?'fx-self':'heat-'+(v?level(v):0),'data-i':i,'data-j':j,tabindex:i===0&&j===0?0:-1,role:self||!v?null:'button','aria-label':self?`${r.name} (same person)`:`${r.name} with ${c.name}: ${num(v)}`},self?'·':v?num(v):'');  // empty = none: the numbers that matter stand out
        if(self)key.mark(td,'self',el('span',{class:'lg-mark','aria-hidden':'true'},'·'),'Same person',9);else if(v)key.mark(td,'heat'+level(v),'lg-swatch heat-'+level(v),levelWords(level(v)),level(v));
        return td;}),el('td',{class:'fx-total'},num(totals[i]))))));
    tableColumnMenus(grid,false);
    const cell=(i:number,j:number)=>grid.querySelector<HTMLElement>(`td[data-i="${i}"][data-j="${j}"]`);
    const open=(td:HTMLElement)=>{const i=+td.dataset.i!,j=+td.dataset.j!;if(td.getAttribute('role')!=='button')return;
      void drillFor(rows[i],{metric:'pair_exposure',other_person_id:cols[j].person_id,other_name:cols[j].name,pairing:view.pairing},first,last);};
    grid.addEventListener('click',e=>{const td=(e.target as HTMLElement).closest<HTMLElement>('td[data-i]');if(td)open(td);});
    // One tab stop; arrow keys move between cells (a roving focus), Enter opens.
    grid.addEventListener('keydown',e=>{const td=(e.target as HTMLElement).closest<HTMLElement>('td[data-i]');if(!td)return;
      if(e.key==='Enter'||e.key===' '){e.preventDefault();open(td);return;}
      const d:Record<string,[number,number]>={ArrowUp:[-1,0],ArrowDown:[1,0],ArrowLeft:[0,-1],ArrowRight:[0,1]};if(!d[e.key])return;e.preventDefault();
      const next=cell(+td.dataset.i!+d[e.key][0],+td.dataset.j!+d[e.key][1]);if(next){td.tabIndex=-1;next.tabIndex=0;next.focus();}});
    return [h,el('div',{class:'fx-heat-wrap',tabindex:-1},grid),key.root];
  }

  target.append(sectionHead('Fairness',planner?'Counted from published rotas.':'Counted from published rotas. You see your own numbers.',...(links.scopeControl?[links.scopeControl]:[])),root,footerStatus(footStatus));
  draw();
}

/** Compare drafts: score components, each goal and each person side by side, with the change. The server computes
 *  every number (planner_tools.compare); this only lays them out. */
export function compareDetail(detail:Row|null|undefined,before:string,after:string):HTMLElement|null{
  if(!detail)return null;
  const change=(d:number|null,scale=1)=>d==null||!Math.round(d*scale*10)?el('span',{class:'muted'},'—'):el('span',{class:'fx-delta '+(d>0?'up':'down')},icon(d>0?'chevronUp':'chevronDown'),signed(d*scale));
  const pct=(v:number|null)=>v==null?'—':Math.round(v*1000)/10+'%';
  const people=(detail.people||[]) as Row[];
  const peopleTable=(n:number)=>table(['Person',before,after,'Change'],people.slice(0,n).map(p=>[p.name,num(p.before),num(p.after),change(p.delta)]),'No one’s score changed.');
  const peopleBox=el('div',{},peopleTable(10));
  const goals=(detail.goals||[]) as Row[],labels=goalLabels(goals);
  return el('div',{class:'fx-compare'},
    el('section',{},el('h3',{},'Score parts'),table(['Part',before,after,'Change'],(detail.components as Row[]).map(c=>[COMPONENT_LABELS[c.component]||c.component,pct(c.before),pct(c.after),change(c.delta,100)]))),
    // Balance goals only when the department has some: an empty table is noise.
    goals.length?el('section',{},el('h3',{},'Balance goals'),table(['Goal',before,after,'Change'],goals.map(g=>[labels.get(g)!,num(g.before),num(g.after),change(g.delta)]))):'',
    el('section',{},el('h3',{},'People'),peopleBox,people.length>10?button(`Show all ${people.length}`,()=>peopleBox.replaceChildren(peopleTable(people.length)),'ghost small'):''));
}
