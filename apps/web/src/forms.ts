import {skeleton,working} from './loading.js';
import {sessionChanges} from './session_tabs.js';
import {fullNameOf} from './person_label.js';
import {ruleReview} from './rule_review.js';
import {draftImpact,refreshAfterSave} from './draft_impact.js';
import type {HeldIssues} from './change_effect.js';
import {choiceBox,compareSessions,typedText} from './duty_choice.js';
import {helpButton,attachHelp,icon,popover,menuItem,multiPick,type Choice,type IconName,emptyLine,CAPABILITY,departmentToday,helpHeading} from './dom.js';
import {departmentWeekend,formButton,WEEKDAYS,weekOrder,weekdayOptions,weekdayNames,routineReason,inlineCheck,el,field,area,select,check,multi,button,iconButton,formDialog,formInto,showDialog,note,notify,labelOf,table,dateUnits,formatDate,formatTime,toLocal,spanLabel,confirmAction,roleLabel,statusBadge,type Field} from './dom.js';
import {whenPressEnds,formValues,nowLoaded,alive,unavailableNote,isolate,autoCode,plural,announce,suggested,rankColour,markFields,reportError,syncProblem,startsDay,PROBLEM_HUES,COLOUR_NAMES} from './dom.js';
import {readFailed} from './dom.js';  // a failed read's words (DL-045)
import {readOutcome,command,get,instant,plainWords,request,rotaMeta,sessionChanged} from './api.js';
import {fillOptions} from './candidates.js';
import {overlapChoice,type OverlapValue,type Overlaps} from './schedule.js';
import {archivedHolds,restoreRefused} from './rota_lifecycle.js';
import {operatingCalendarFields,resourceRequirementsBuilder} from './resource_forms.js';
import {configurationImpact,notifyPublishedImpact,type Impacts} from './configuration_impact.js';
import {pendingDutyStaffing} from './duty_staffing.js';
import {runBulk} from './bulk_change.js';
import {renderPager} from './table_view.js';
import {leaveTypes,leaveTypeName,leaveTypesUnread,setLeaveTypes,warningLines} from './findings.js';
import {TERMS,onlyRotaCoordinator} from './terms.js';
import {singularOf} from './config_kinds.js';
import {dockPanel,rowMark} from './side_panel.js';
import {attachEmptySetup,missingSetup,notifyAdded,type SetupOpeners} from './setup_guide.js';
import type {Me,Catalogues,Row,PersonRow,WorkspaceData} from './types.js';
import type {WorkspaceCompactDetail} from './generated.js';
import {peoplePickerScope} from './people_picker.js';
import {untilLoaded} from './needed_read.js';
import {supervisorChoice,supervisorReads,unsupervised,type MatchesSeat} from './supervisor_options.js';
import {mayDecide} from './independence.js';
import type {ParticipantInput,RotaCoverageGap,CustomField,TypeDefinition,RequirementSegment,Supervision,Command,DepartmentContentInput,VisibleContact} from './generated.js';
import {CONTACT_KINDS,CONTACT_VISIBILITY,contactAutocomplete,legacyContactLabel,type ContactTypeLabelSource} from './contacts.js';
import {SPREAD_GAP_LIMITS,TAG_LIMITS,ROLE_NAMES,ROLE_LABELS,CONDITION_FIELD_DEFINITIONS,MAX_SCORE_INPUT,USUAL_ASSIGNEES_FIXED_DEFAULT,WEEKDAY_SHORT_LABELS,RULE_KINDS as GEN_RULE_KINDS,RULE_HELP as GEN_RULE_HELP,RULE_NUMBER_FIELD as GEN_RULE_NUMBER_FIELD,RULE_TOPICS as GEN_RULE_TOPICS,STAFFING_COMBINATION_KIND,LINE_KINDS,PER_PERSON_KINDS,LINE_NUMBER_FIELDS,LINE_SETTINGS,ANY_LINE_SETTINGS,RULE_CATALOGUE,RULE_CATALOGUE_V2,NEVER_OVERRIDDEN,BULK_COLLECTIONS} from './generated.js';
import {WEEKEND_START_DEFAULT,WEEKEND_DAYS_DEFAULT,DUTY_RUN_MAX_DAYS,DUTY_RUN_MAX_REST_HOURS} from './generated.js';
import type {Conditions,PersonAmount,LineSettings,RuleLine} from './generated.js';
import {tagChoices,tagLabel} from './tags.js';
import {conditionBuilder,conditionsText,lineMatches,treeMatches,scopeAsConditions,supervisorConditions,withoutFields,ownLines,RULE_FIELDS,SESSION_FIELDS,type ConditionField} from './conditions.js';
import {goalBuilder,goalPreview,RANKED_OFF,RANKED_TURNS,rankedSentence,turnSettings,STRENGTHS} from './balance_goal.js';
import {dateRange,dateList,dateValue,dayOf,lastDayIncluded,setDateValue,shiftDay,showDay,lastIncludedDate} from './date_picker.js';
import {addDays,needsClinic} from './planner_logic.js';
import {dateSetEntries,entryChoices} from './date_sets.js';
import {liveClashCheck} from './double_booking.js';
import {clockRange,seriesClockEditor,type ClockCorrections} from './clock_choice.js';
import {BASELINE_SOURCES,GAPS_SHOWN,nearestGaps,withoutDays} from './draft_baseline.js';
import {issueList,findingIssue} from './issue_marker.js';
import {leadContext,leadFailureText,leadState,leadNeed,type LeadState} from './planner_teams.js';
import {menu,opens} from './dom.js';  // the shared menu (UX › controls S2b)
import {byLabel} from './dom.js';  // the one name order of every list of people
import {panelSearch} from './dom.js';  // the one search box in a panel (UX › controls S10)

/** `ready` resolves once the deferred catalogue lists are loaded (app.ts ensureCatalogues): await it before reading them. */
export interface Context {me:Me;catalogues:Catalogues;ready:()=>Promise<void>;refresh:()=>Promise<void>;navigate:(view:string)=>void;setWorkspace:(id:string)=>void;permits:(...keys:string[])=>boolean;
  /** Where setup steps are done (missingSetup): absent where no setup can be offered. */
  setup?:SetupOpeners;
  /** The findings of the rota's own complete check at this revision, and the footer's count: what a change is compared with. */
  issuesAt?:(workspace:string,revision:number)=>HeldIssues|null;
  /** Opens a draft session's fill panel on the Schedule, its search set to `person` (a name). */
  fill?:(workspace:string,shift:Row,person?:string)=>void}
/** A participant's own times and presence segments as the server holds them. */
export type Attendance={start:string;end:string;segments?:{start:string;end:string}[]};
/** What a session save keeps of one participant's attendance. The server books every person for the whole session
 *  (FULL_ASSIGNMENT_REQUIRED), so partial attendance is its presence segments, whose outer edges are the session's times.
 *  Unchanged session times: the row's own segments are sent verbatim. Changed times: the segments still inside the new
 *  times are kept and the outer edges move to the new start and end; `cut` says a segment no longer fits (it is
 *  removed, and the form names the person before saving). Never a silent replacement with a whole-duty booking. */
export function keptAttendance(own:Attendance,was:{start:string;end:string},start:string,end:string):{start:string;end:string;segments:{start:string;end:string}[];cut:boolean}{
  const t=Date.parse,s=t(start),e=t(end),parts=own.segments||[];
  if(!parts.length)return {start,end,segments:[],cut:false};
  if(t(was.start)===s&&t(was.end)===e)return {start:own.start,end:own.end,segments:parts,cut:false};
  const kept=parts.filter(x=>t(x.start)>=s&&t(x.end)<=e).map(x=>({...x})),cut=kept.length<parts.length;
  if(kept.length<2)return {start,end,segments:[],cut:cut||kept.length===1&&(t(kept[0].start)!==s||t(kept[0].end)!==e)};
  kept[0].start=start;kept[kept.length-1].end=end;
  return {start,end,segments:kept,cut};
}
const LOCAL_DATETIME=/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$/;
const localDateTimeMs=(v:string):number|null=>{if(!LOCAL_DATETIME.test(v))return null;const ms=Date.parse(v+':00Z');return Number.isNaN(ms)?null:ms;};
const defaultTimingMinutes=(timing:{start_time?:string;end_time?:string}|null|undefined):number=>{
  if(!timing?.start_time||!timing?.end_time)return 240;
  const mins=(t:string)=>t==='24:00'?1440:+t.slice(0,2)*60+ +t.slice(3,5);
  const start=mins(timing.start_time),end=mins(timing.end_time);
  const diff=end>start?end-start:end+1440-start;
  return Number.isFinite(diff)&&diff>0?diff:240;
};
/** Default local ISO start and end for a duty type's configured timing on `day` (next day when ending at 24:00 or crossing midnight). */
export function defaultSessionTiming(day:string,timing:{start_time?:string;end_time?:string}|null|undefined):{start:string;end:string}|null{
  if(!/^\d{4}-\d{2}-\d{2}$/.test(day)||!timing?.start_time||!timing?.end_time)return null;
  const endDay=timing.end_time==='24:00'||timing.end_time<=timing.start_time?shiftDay(day,1):day;
  return {start:`${day}T${timing.start_time}`,end:`${endDay}T${timing.end_time==='24:00'?'00:00':timing.end_time}`};
}
/** True when local ISO start and end match the duty type's configured timing on start's day. */
export function matchesDefaultTiming(start:string,end:string,timing:{start_time?:string;end_time?:string}|null|undefined):boolean{
  if(localDateTimeMs(start)===null||localDateTimeMs(end)===null)return false;
  const range=defaultSessionTiming(start.slice(0,10),timing);
  return Boolean(range&&start===range.start&&end===range.end);
}
/** When Session start moves to another day, shift Session end so the duty duration stays intact (falling back to the
 *  duty type's default duration when Session end was empty or not after the prior start). Same-day start-time edits
 *  leave Session end alone so extending or trimming a session's start keeps its end. */
export function shiftedSessionEnd(previousStart:string,nextStart:string,currentEnd:string,fallbackMinutes=240):string|null{
  const nextMs=localDateTimeMs(nextStart);
  if(nextMs===null||nextStart===previousStart)return null;
  const prevMs=localDateTimeMs(previousStart);
  if(prevMs!==null&&previousStart.slice(0,10)===nextStart.slice(0,10))return null;
  const endMs=localDateTimeMs(currentEnd);
  const durationMs=prevMs!==null&&endMs!==null&&endMs>prevMs?endMs-prevMs:Math.max(1,fallbackMinutes)*60000;
  return new Date(nextMs+durationMs).toISOString().slice(0,16);
}
type ChoiceRow = Pick<Row, 'id'> & Partial<Row>;
const options=(rows:ChoiceRow[])=>rows.map(r=>({value:r.id,label:labelOf(r)+(r.active===false?' · inactive':'')}));
function all(ctx:Context,kind:'people'):PersonRow[];
function all(ctx:Context,kind:string):Row[];
function all(ctx:Context,kind:string):Row[]{return ctx.catalogues[kind]||[];}
/** Rank choices, each chip in its rank's one tint (`rankColour`, C21). */
const rankOptions=(ctx:Context)=>options(all(ctx,'categories')).map(c=>({...c,tone:'duty-'+rankColour(c.value)}));
/** Leave type sort_order is stored 0-based (0..100000); display and edit 1-based (1..100001) so Order starts at 1 (S-24). */
export const displayOrder=(stored:unknown)=>Number(stored||0)+1;
export const storedOrder=(shown:unknown)=>Number(shown)-1;
/** Dated facts apply from their start, up to (but not including) their end. */
export const activeOn=(r:Row|undefined,day:string)=>!!r&&!r.revoked&&r.active!==false&&(!r.starts_on||r.starts_on<=day)&&(!r.ends_on||r.ends_on>day);
/** Why this person may not lead a session of this duty type on this day ('' = may lead, or no lead setting). Only the
 *  fallback while the server's lead context (planner_teams.ts leadContext) is unavailable: a hint mirroring
 *  packages/domain/conditions.py over the loaded catalogues (one missing is not held against anyone); the server check
 *  is authoritative. */
export function leadBlock(ctx:Context,typeId:string,personId:string,day:string){
  const lead=lookup(ctx,'assignment_types',typeId)?.definition?.lead;
  const tree=lead&&scopeAsConditions({capability_ids:lead.capability_ids,category_ids:lead.category_ids,conditions:lead.conditions});
  if(!tree||!personId)return '';
  const on=(r:Row|undefined)=>activeOn(r,day);
  // A rotation counts while it runs and its cohort (and the cohort's programme) is current, as conditions.py current_rotation.
  const rotationsNow=()=>all(ctx,'rotations').filter(r=>{if(r.person_id!==personId||!on(r))return false;const c=lookup(ctx,'cohorts',r.cohort_id);
    if(ctx.catalogues.cohorts&&!on(c))return false;return !c?.programme_id||!ctx.catalogues.programmes||on(lookup(ctx,'programmes',c.programme_id));});
  const mine=(kind:string,key:string)=>ctx.catalogues[kind]?new Set(all(ctx,kind).filter(r=>r.person_id===personId&&on(r)).map(r=>r[key])):null;
  const holds=(f:string):Set<string>|null=>f==='person_ids'?new Set([personId]):f==='tags'?new Set((lookup(ctx,'people',personId)?.tags||[]) as string[])
    :f==='category_ids'?mine('memberships','category_id'):f==='capability_ids'?mine('grants','capability_id'):f==='programme_ids'?mine('programme_memberships','programme_id')
    :f==='eligible_service_ids'?mine('eligibilities','service_id'):f==='rotation_type_ids'&&ctx.catalogues.rotations?new Set(rotationsNow().filter(r=>!ctx.catalogues.rotation_types||on(lookup(ctx,'rotation_types',r.rotation_type_id))).map(r=>r.rotation_type_id))
    :f==='cohort_ids'&&ctx.catalogues.rotations?new Set(rotationsNow().map(r=>r.cohort_id)):null;
  // A fact whose list is not loaded is not held against anyone; the rest is the shared walk and line test.
  if(treeMatches(tree,c=>{const held=holds(c.field);return !held||lineMatches(c,[...held]);}))return '';
  const kind=(f:string)=>RULE_FIELDS.find(x=>x.key===f)?.kind;
  return 'Cannot lead · who may lead: '+conditionsText(tree,(f,v)=>kind(f)?labelOf(lookup(ctx,kind(f)!,v)||{name:v}):v);
}
/** People as picker choices, the one place their order is set: A to Z by name, each with its rank on the requested day as its group and
 *  that rank's place in the department's rank order (the `categories` catalogue as served, Configuration › Ranks: the
 *  order the People collection groups by), No rank last. The one picker draws a single choice flat with the rank on
 *  the row and a multiple choice in rank sections in that order, so a whole rank can be picked at once (picker.ts).
 *  A person with two current ranks takes the first in that order. */
export function peopleChoices(ctx:Context,people:ChoiceRow[]=all(ctx,'people'),day=departmentToday()){
  const ranks=all(ctx,'categories'),place=new Map(ranks.map((r,i)=>[r.id,i])),rank=new Map<string,number>();
  for(const m of all(ctx,'memberships')){const at=place.get(m.category_id);if(!m.withdrawn&&activeOn(m,day)&&at!==undefined&&at<(rank.get(m.person_id)??ranks.length))rank.set(m.person_id,at);}
  // Searchable by code, staff number, rota names and tags too.
  const person=new Map(people.map(p=>[p.id,p]));
  return options(people).map(o=>{const p=person.get(o.value),at=rank.get(o.value)??ranks.length;return {...o,group:at<ranks.length?labelOf(ranks[at]):'No rank',groupOrder:at,hint:String(p?.short_code||''),
    keywords:[p?.staff_number,...((p?.aliases||[]) as string[]),...((p?.tags||[]) as string[])].filter(Boolean).join(' ')};}).sort(byLabel);
}
export function programmePeople(memberships:Row[],known:Row[]){
  const byId=new Map(known.map(p=>[p.id,p])),people=new Map<string,ChoiceRow>();
  for(const m of memberships){
    const person=byId.get(m.person_id);
    if(person||m.person_name)people.set(m.person_id,person||{id:m.person_id,display_name:m.person_name});
  }
  return [...people.values()];
}
function lookup(ctx:Context,kind:'people',id:string):PersonRow|undefined;
function lookup(ctx:Context,kind:string,id:string):Row|undefined;
function lookup(ctx:Context,kind:string,id:string):Row|undefined{return all(ctx,kind).find(r=>r.id===id);}
const optionalNumber=(input:HTMLInputElement)=>input.value===''?null:Number(input.value);
/** The one short code field (duty types, services, locations): label, length and pattern from the contract; typing is upper-cased. */
function codeField(kind:'assignment_types'|'services'|'locations',row?:Row){
  const spec=BULK_COLLECTIONS[kind].fields.short_code,f=field(spec.label,'text',row?.short_code||'',{maxlength:spec.schema.maxLength,pattern:spec.schema.pattern.replace(/^\^|\$$/g,''),autocomplete:'off'});
  f.input.addEventListener('input',()=>{f.input.value=f.input.value.toUpperCase().replace(/[^A-Z0-9]/g,'');});
  return f;
}
/** How many people a session of this duty type needs, in words ("2 people · with skills"); the Duty types list says the same. */
export function staffNeeded(type:Row|undefined){const q=(type?.definition?.requirements||[]) as Row[];if(!q.length)return 'No minimum';
  const min=placesOf(type),skills=q.some(x=>x.capabilities?.length);return `${min} ${min===1?'person':'people'}${skills?' · with skills':''}${type!.definition.supervision?' · supervised trainees':''}`;}
/** The fewest people a session of this duty type needs at its busiest (0: no minimum). */
export const placesOf=(type:Row|undefined)=>Math.max(0,...((type?.definition?.requirements||[]) as Row[]).map(x=>x.minimum||0));
// SW3-D-12: a section's explanation sits behind ⓘ beside its heading, not as a paragraph under every heading.
const part=(title:string,description:string,...children:Node[])=>el('section',{class:'form-section'},el('div',{class:'form-section-head'},el('h3',{},title),description?helpButton('About '+title,description,'field-help'):''),el('div',{class:'form-grid'},...children));

function customFieldsBuilder(initial:CustomField[]=[]){
  const body=el('div',{class:'span-2'}),rows:{node:HTMLElement;read:()=>CustomField}[]=[];
  function add(value?:CustomField){
    const key=field('Field key','text',value?.key||'',{required:true,pattern:'[a-z][a-z0-9_]{0,39}',placeholder:'review_reference'});
    const label=field('Field label','text',value?.label||'',{required:true,maxlength:160});
    const kind=select('Field type',['text','long_text','number','boolean','date','choice','multi_choice'].map(v=>({value:v,label:v.replace('_',' ')})),value?.kind||'text');
    const required=check('Required',value?.required||false),exported=check('Include in exports',value?.export||false);
    const visibility=select('Field visibility',[{value:'staff',label:'Staff and planners'},{value:'planners',label:'Planners only'}],value?.visibility||'staff');
    const minimum=field('Field minimum','number',value?.minimum??'',{step:'any'}),maximum=field('Field maximum','number',value?.maximum??'',{step:'any'});
    const choices=area('Allowed options · one per line',(value?.options||[]).join('\n'),2);
    const help=field('Help text','text',value?.help_text||'',{maxlength:400});
    const condition=field('Required when field key','text',value?.required_when?.field||'',{placeholder:'Optional: another scalar field key'});
    const equals=field('Required when equals','text',String(value?.required_when?.equals??''),{placeholder:'Exact text, number or true/false'});
    const node=el('div',{class:'nested-card'},el('div',{class:'mini-grid'},key.wrap,label.wrap,kind.wrap,visibility.wrap,minimum.wrap,maximum.wrap),choices.wrap,help.wrap,el('div',{class:'check-grid'},required.wrap,exported.wrap),el('div',{role:'group','aria-label':'Conditional requirement'},el('p',{class:'dt-pop-label'},'Conditional requirement'),el('div',{class:'mini-grid'},condition.wrap,equals.wrap)));
    function update(){const numeric=kind.input.value==='number';minimum.input.disabled=!numeric;maximum.input.disabled=!numeric;choices.input.disabled=!['choice','multi_choice'].includes(kind.input.value);}
    kind.input.addEventListener('change',update);update();
    const row={node,read:():CustomField=>{
      const result:CustomField={key:key.input.value,label:label.input.value,kind:kind.input.value as CustomField['kind'],required:required.input.checked,export:exported.input.checked,visibility:visibility.input.value as 'staff'|'planners',help_text:help.input.value,
        options:['choice','multi_choice'].includes(kind.input.value)?choices.input.value.split('\n').map(v=>v.trim()).filter(Boolean):[],
        minimum:kind.input.value==='number'?optionalNumber(minimum.input):null,maximum:kind.input.value==='number'?optionalNumber(maximum.input):null};
      if(condition.input.value){let value:string|boolean|number=equals.input.value;if(value==='true'||value==='false')value=value==='true';else if(value.trim()!==''&&!Number.isNaN(Number(value)))value=Number(value);result.required_when={field:condition.input.value,equals:value};}
      return result;
    }};
    rows.push(row);node.append(button('Remove field',()=>{rows.splice(rows.indexOf(row),1);node.remove();},'ghost'));body.append(node);
  }
  initial.forEach(add);
  const wrap=part('Extended fields','Safe, versioned attributes. They never grant clinical eligibility or application permissions.',body,button('Add custom field',()=>add(),'secondary'));
  return {wrap,read:()=>rows.map(r=>r.read())};
}

/** − / + buttons around a number field; typing still works. */
function stepper(f:Field){
  const change=(d:number)=>{const i=f.input as HTMLInputElement;try{d>0?i.stepUp():i.stepDown();}catch{i.value=String(Math.max(Number(i.min||0),(Number(i.value)||0)+d));}i.dispatchEvent(new Event('input',{bubbles:true}));i.dispatchEvent(new Event('change',{bubbles:true}));};
  const minus=el('button',{type:'button',class:'step-btn','aria-label':'Decrease '+(f.wrap.querySelector('label')?.textContent||'')},'−'),plus=el('button',{type:'button',class:'step-btn','aria-label':'Increase '+(f.wrap.querySelector('label')?.textContent||'')},'+');
  minus.addEventListener('click',()=>change(-1));plus.addEventListener('click',()=>change(1));
  const input=f.input;const box=el('div',{class:'stepper-box'});input.replaceWith(box);box.append(minus,input,plus);f.wrap.classList.add('has-stepper');return f;
}
function requirementsBuilder(ctx:Context,initial:RequirementSegment[]=[],sessionMinutes:()=>number=()=>480){
  const body=el('div',{class:'span-2'}),rows:{node:HTMLElement;read:()=>RequirementSegment}[]=[];
  const timeline=el('div',{class:'staff-timeline span-2','aria-live':'polite'});
  const clock=(m:number)=>`+${Math.floor(m/60)}:${String(m%60).padStart(2,'0')}`;
  function drawTimeline(){
    const total=Math.max(sessionMinutes(),...rows.map(r=>r.read().to_minute||0),1);
    timeline.replaceChildren(...rows.map(r=>r.read()).map(v=>({...v,from_minute:v.from_minute??0,minimum:v.minimum??0,capabilities:v.capabilities||[]})).sort((a,b)=>a.from_minute-b.from_minute).map(v=>{
      const to=v.to_minute??total,seg=el('span',{class:'staff-seg'+(v.minimum?'':' none'),'data-tip':`${clock(v.from_minute)} to ${v.to_minute==null?'session end':clock(to)}`},
        el('strong',{},`${v.minimum}${v.target!=null&&v.target!==v.minimum?'–'+v.target:''}${v.maximum!=null?' (max '+v.maximum+')':''}`),el('small',{},v.capabilities.length?`${v.capabilities.length} skill rule${v.capabilities.length>1?'s':''}`:`${v.minimum===1?'person':'people'}`));
      seg.style.setProperty('flex-grow',String(Math.max(1,to-v.from_minute)));return seg;}),el('span',{class:'staff-scale'},el('span',{},'Start'),el('span',{},'End')));
  }
  body.addEventListener('input',drawTimeline);body.addEventListener('change',drawTimeline);
  function add(value?:RequirementSegment){
    const from=field('Requirement from minute','number',value?.from_minute??0,{required:true,min:0,max:2160});
    const to=field('Requirement to minute','number',value?.to_minute??'',{min:1,max:2160,placeholder:'Session end'});
    const minimum=stepper(field('Minimum staff','number',value?.minimum??1,{min:0,max:100,required:true}));
    const target=stepper(field('Target staff · advisory','number',value?.target??'',{min:0,max:100}));
    const maximum=stepper(field('Maximum participants','number',value?.maximum??'',{min:0,max:100}));
    const distinct=check('Capability clauses require distinct people',value?.distinct_capability_seats||false);
    const clauses:{node:HTMLElement;read:()=>{capability_id:string;minimum:number}}[]=[];
    const clauseBody=el('div',{});
    function addClause(v?:{capability_id:string;minimum:number}){
      const capability=select('Required capability',options(all(ctx,'capabilities')),v?.capability_id||'');
      attachEmptySetup(ctx,capability,'capabilities','',false);
      const number=field('Qualified people required','number',v?.minimum??1,{required:true,min:1,max:50});
      const node=el('div',{class:'nested-card'},el('div',{class:'mini-grid'},capability.wrap,number.wrap));
      const row={node,read:()=>({capability_id:capability.input.value,minimum:Number(number.input.value)})};clauses.push(row);
      node.append(button('Remove capability clause',()=>{clauses.splice(clauses.indexOf(row),1);node.remove();},'ghost'));clauseBody.append(node);
    }
    (value?.capabilities||[]).forEach(addClause);
    const node=el('div',{class:'nested-card'},el('div',{class:'mini-grid'},from.wrap,to.wrap,minimum.wrap,target.wrap,maximum.wrap),clauseBody,
      button('Add capability clause',()=>addClause(),'secondary'),distinct.wrap);
    const row={node,read:():RequirementSegment=>({from_minute:Number(from.input.value),to_minute:optionalNumber(to.input),minimum:Number(minimum.input.value),target:optionalNumber(target.input),maximum:optionalNumber(maximum.input),capabilities:clauses.map(c=>c.read()),distinct_capability_seats:distinct.input.checked})};
    rows.push(row);node.append(button('Remove staffing interval',()=>{rows.splice(rows.indexOf(row),1);node.remove();drawTimeline();},'ghost'));body.append(node);drawTimeline();
  }
  (initial.length?initial:[{minimum:1}]).forEach(add);
  // Split the last interval in two so staffing can change part-way through the session.
  const split=button('+ Split at another time',()=>{const last=rows.at(-1);if(!last)return add();const v=last.read(),from=v.from_minute??0,end=v.to_minute??sessionMinutes(),mid=Math.round((from+end)/2/15)*15;
    if(mid<=from||mid>=end)throw new Error('This interval is too short to split.');
    const toInput=[...last.node.querySelectorAll<HTMLInputElement>('input')].find(i=>i.closest('.field')?.querySelector('label')?.textContent?.startsWith('Requirement to minute'));if(toInput){toInput.value=String(mid);}
    add({...v,from_minute:mid,to_minute:v.to_minute});drawTimeline();
    // A structural change like any typed one (AOC-01): the shared dirty guard and the impact preview hear it.
    toInput?.dispatchEvent(new Event('input',{bubbles:true}));toInput?.dispatchEvent(new Event('change',{bubbles:true}));},'secondary');
  return {wrap:part('Staffing through time','How many people the session needs, and when. Minutes count from the session start; split the session when staffing changes part-way through.',timeline,body,el('div',{class:'actions'},split,button('Add staffing interval',()=>add(),'ghost'))),read:()=>rows.map(r=>r.read())};
}

/** A rotation plan's blocks, in order (a rotation template, or Plan rotations): what each block is and how long. */
export type RotationBlock={rotation_type_id:string|null;service_id:string|null;length:number;unit:'weeks'|'months';department_available:boolean};
export function rotationBlocks(ctx:Context,initial:RotationBlock[]=[]){
  const body=el('ol',{class:'block-list span-2'}),rows:{node:HTMLElement;read:()=>RotationBlock}[]=[];
  const count=el('p',{class:'hint span-2','aria-live':'polite'});
  const total=()=>{const w=rows.reduce((n,r)=>{const v=r.read();return n+(v.unit==='weeks'?v.length:v.length*52/12);},0);
    count.textContent=rows.length?`${plural(rows.length,'block')} · about ${Math.round(w/52*12*10)/10} months`:'Add at least one block.';};
  function add(v?:Partial<RotationBlock>){
    // Active choices, plus the block's own even if retired since, so saving something else keeps it.
    const kept=(kind:string,current:string|null|undefined)=>options(all(ctx,kind).filter(r=>r.active!==false||r.id===current));
    const type=select('Rotation type',kept('rotation_types',v?.rotation_type_id),v?.rotation_type_id||'',false);
    const service=select('Service (optional)',kept('services',v?.service_id),v?.service_id||'',false);
    const length=field('Length','number',v?.length??4,{required:true,min:1,max:52});
    const unit=select('Unit',[{value:'weeks',label:'Weeks'},{value:'months',label:'Months'}],v?.unit||'weeks');
    const where=select('Department duties',[{value:'true',label:'Internal · may take duties'},{value:'false',label:'External · away'}],String(v?.department_available??true));
    const node=el('li',{class:'nested-card block-row'},el('div',{class:'mini-grid'},type.wrap,service.wrap,length.wrap,unit.wrap,where.wrap));
    const row={node,read:():RotationBlock=>({rotation_type_id:type.input.value||null,service_id:service.input.value||null,length:Number(length.input.value)||1,
      unit:unit.input.value as 'weeks'|'months',department_available:where.input.value==='true'})};
    const up=iconButton('Move block earlier','chevronUp',()=>{const i=rows.indexOf(row);if(i>0){rows.splice(i,1);rows.splice(i-1,0,row);node.previousElementSibling?.before(node);}});
    node.append(el('div',{class:'actions'},up,button('Remove block',()=>{rows.splice(rows.indexOf(row),1);node.remove();total();},'ghost small')));
    rows.push(row);body.append(node);total();
  }
  (initial.length?initial:[{}]).forEach(add);
  body.addEventListener('input',total);body.addEventListener('change',total);
  return {wrap:part('Blocks','In order. Each block needs a rotation type or a service.',body,count,el('div',{class:'actions span-2'},button('Add block',()=>add(rows.at(-1)?.read()),'secondary'))),
    read:()=>rows.map(r=>r.read())};
}

/** `preset`: values a new record starts from (a recurring session made from an empty slot of the week grid, or from a
 *  breach's fix); its dates and Active also change an edited record (a recurring session extended or switched on).
 *  `then`: what saving leads to next (said on the form), run after the save. */
export function catalogueForm(ctx:Context,kind:string,row?:Row,preset?:Record<string,any>,then?:{note:string;run:()=>Promise<void>|void}){
  const notice=kind==='department_content',titleNames:Record<string,string>={[kind]:singularOf(kind)};  // one source: config_kinds
  return formDialog(notice?(row?'Edit announcement':TERMS.newAnnouncement):`${row?'Edit':'New'} ${titleNames[kind]||kind}`,
    '',form=>{
    // Announcements read in plain words: a title, a message, the first and last day shown.
    const name=field(kind==='people'?'Display name':notice?'Title':'Name','text',row?.name||row?.display_name||'',{required:true,maxlength:160});
    const description=area(notice?'Message':'Description',row?.description||'');
    const start=field(notice?'First day shown':'Effective from','date',preset?.starts_on||row?.starts_on||departmentToday(),{required:true});
    const end=field(notice?'Last day shown (optional)':kind==='mentorships'?'Last day (included, optional)':'Effective until (included)','date',preset?.ends_on||row?.ends_on||'');lastDayIncluded(end.input);
    const dates=dateRange('Dates',start,end);
    const active=check(notice?'Show this announcement':'Active for future use',preset?.active??(row?.configured_active??row?.active)!==false,kind==='locations'?'':notice?'Switch off to hide it from everyone while keeping it in history.':'Inactive records stay in history but cannot be chosen for new work.');
    const reason=field('Change reason','text','',{maxlength:500,placeholder:'Optional note, e.g. new clinic from October'});
    // Records that belong to one person (mentorship, programme membership, rotation) are created for many people at
    // once: pick them all, and one record is saved for each. Editing a saved record keeps its one person.
    let who='';
    const personField=(value:string,people?:ChoiceRow[])=>{
      // Full width in both modes so the fields after it always pair up.
      const choices=peopleChoices(ctx,people);
      if(row){const one=select('Person',choices,value);one.wrap.classList.add('span-2');return {wrap:one.wrap,ids:()=>[one.input.value],names:()=>[one.input.selectedOptions[0]?.textContent||''],get:()=>one.input.value};}
      const many=multi('People',choices,[],'Choose one or more people');many.wrap.classList.add('span-2');forEachPerson=many;return {wrap:many.wrap,ids:many.values,names:many.labels,get:()=>who};
    };
    let forEachPerson:{values:()=>string[];labels:()=>string[]}|null=null;
    let clashes:ReturnType<typeof liveClashCheck>|null=null;
    let value:()=>Record<string,unknown>=()=>({name:name.input.value,description:description.input.value,starts_on:dateValue(start.input),ends_on:dateValue(end.input)||null,active:active.input.checked});
    if(kind==='people'){
      const own=!!ctx.me.person_id&&row?.id===ctx.me.person_id;
      if(!own)form.dataset.ofPerson='';  // somebody else's names and codes (dom.ts OTHERS_TEXT)
      const title=field('Job title','text',row?.title||'',{maxlength:160}),section=field('Directory section','text',row?.directory_section||'',{maxlength:160});
      const phoneLabel=legacyContactLabel('work_phone',(row?.contacts||[]) as VisibleContact[],all(ctx,'contact_types') as ContactTypeLabelSource[]);
      const phone=field(phoneLabel,'tel',row?.work_phone||'',{maxlength:80,autocomplete:contactAutocomplete('phone',own)}),extension=field('Office extension','text',row?.work_extension||'',{maxlength:80,autocomplete:contactAutocomplete('extension',own)});
      const number=field('Employee or student number','text',row?.staff_number||'',{maxlength:80}),pager=field('Pager number','text',row?.pager||'',{maxlength:40,autocomplete:contactAutocomplete('pager',own)}),order=field('Directory order','number',row?.directory_order??1000,{min:0,max:100000,required:true});
      const initialPhone=phone.input.value,initialExtension=extension.input.value,initialPager=pager.input.value;
      const code=field('Short code','text',row?.short_code||'',{maxlength:6,pattern:'[A-Z0-9]{0,6}',autocomplete:'off'});
      const codeHint=el('small',{class:'hint'}),syncCode=()=>{code.input.value=code.input.value.toUpperCase().replace(/[^A-Z0-9]/g,'');const auto=autoCode(name.input.value);codeHint.textContent=code.input.value?'Shown on dense rota views instead of the automatic code.':auto?`Leave empty to use the automatic code ${auto}.`:'';codeHint.hidden=!codeHint.textContent;};
      code.wrap.append(codeHint);code.input.addEventListener('input',syncCode);name.input.addEventListener('input',syncCode);syncCode();
      // Tags: the one creatable picker the list's Tags cell uses (P-05): the department's tags for people and those already
      // on people, or a new name.
      const tagNames=[...new Set([...(all(ctx,'tags').filter(t=>t.active!==false&&(t.labels||[]).includes('people')).map(t=>String(t.name))),
        ...all(ctx,'people').flatMap(x=>(x.tags||[]) as string[])])].sort((a,b)=>a.localeCompare(b));
      // The server's limits (TAG_LIMITS), said under the field as tags are picked, so Save stops there.
      const tagCheck=(v:string[])=>tagPick.wrap.querySelector('select')!.setCustomValidity(v.length>TAG_LIMITS.per_person?`Up to ${TAG_LIMITS.per_person} tags.`
        :v.some(t=>t.length>TAG_LIMITS.length)?`Each tag up to ${TAG_LIMITS.length} characters.`:'');
      const tagPick=multiPick('Tags',tagNames.map(t=>({value:t,label:t})),(row?.tags||[]) as string[],v=>tagCheck(v),'None',true);
      const tags={wrap:el('div',{class:'pick-field'},el('span',{class:'pick-label'},'Tags'),tagPick.wrap),values:tagPick.values};
      const colour=colourSwatches(row?.colour||'',true,'Optional. Used when the planner colours by person. Automatic picks a stable colour.');
      // How rotas and imports name them (free text, any characters): searchable everywhere people are picked.
      const rotaName=field('Name on the rota','text',row?.rota_name||'',{maxlength:160,autocomplete:'off'});
      rotaName.wrap.append(el('small',{class:'hint'},'Optional. The name source rotas and imports use for this person.'));
      const aliases=area('Other names on rotas',((row?.rota_aliases||[]) as string[]).join('\n'),2);
      aliases.wrap.append(el('small',{class:'hint'},'One per line, up to 30. Found when searching for this person.'));
      const aliasList=()=>[...new Set(aliases.input.value.split('\n').map(a=>a.trim()).filter(Boolean))];
      aliases.input.addEventListener('input',()=>{const list=aliasList();
        aliases.input.setCustomValidity(list.length>30?'Up to 30 other names.':list.some(a=>a.length>160)?'Each name up to 160 characters.':'');});
      // Inactive from (PersonInput.inactive_from, the date the API and staff import write): duties before it still count.
      // Empty: the server dates a new deactivation today and keeps a saved date; a saved date can be moved, not blanked.
      const off=(row?.configured_active??row?.active)===false,dated=off&&!!row?.inactive_from;  // the saved switch, not today's state
      const inactiveFrom=field(dated?'Inactive from':'Inactive from (optional)','date',off?row?.inactive_from||'':'',{required:dated});
      const syncInactive=()=>{inactiveFrom.wrap.hidden=inactiveFrom.input.disabled=active.input.checked;};
      active.input.addEventListener('change',syncInactive);syncInactive();
      const test=check('Test person',row?.is_test===true,'Identify this profile as test data for publishing and notifications.');
      form.append(part('Who they are','',name.wrap,code.wrap,title.wrap,tags.wrap,rotaName.wrap,aliases.wrap,colour.wrap,active.wrap,inactiveFrom.wrap,test.wrap),
        part('Directory & contact','',section.wrap,order.wrap,phone.wrap,extension.wrap,pager.wrap,number.wrap));
      value=()=>({colour:colour.input.value,display_name:name.input.value,is_test:test.input.checked,active:active.input.checked,title:title.input.value,directory_section:section.input.value,staff_number:number.input.value,directory_order:Number(order.input.value),short_code:code.input.value,tags:tags.values(),
        // The list can omit stored contacts. Send an empty value only when clearing a displayed number.
        work_phone:!row||phone.input.value!==initialPhone?phone.input.value:undefined,
        work_extension:!row||extension.input.value!==initialExtension?extension.input.value:undefined,
        pager:!row||pager.input.value!==initialPager?pager.input.value:undefined,
        rota_name:rotaName.input.value.trim(),rota_aliases:aliasList(),...(!active.input.checked&&dateValue(inactiveFrom.input)?{inactive_from:dateValue(inactiveFrom.input)}:{})});
    }else if(kind==='programme_calendar_entries'){
      const programme=select('Programme',options(all(ctx,'programmes')),row?.programme_id||'');
      attachEmptySetup(ctx,programme,'programmes','',false);
      const entryKind=select('Entry type',[{value:'academic_block',label:'Academic block'},{value:'break',label:'Break'},{value:'notice',label:'Notice'}],row?.kind||'academic_block');
      name.wrap.classList.add('span-2');end.input.required=true;form.append(name.wrap,programme.wrap,entryKind.wrap,dates,description.wrap,note('These dates do not assign employees or create leave. To keep the programme off duty at these times, use “Protected time” on the entry.'));
      if(row){const protection=el('div',{class:'span-2'});form.append(protection);
        void get<{protections:Row[]}>(`/api/programme-calendar-entries/${row.id}/protections`).then(r=>{
          if(!form.isConnected||!r.protections.some(p=>['active','proposed'].includes(p.status)))return;
          for(const input of [programme.input,entryKind.input,start.input,end.input])input.disabled=true;
          protection.append(note('This calendar entry has approved or waiting protection. Retire, decline or undo that protection before changing its programme, type or dates. Names and descriptions can still be saved.','warning'),
            button('View protected time',()=>calendarProtectionPanel(ctx,row),'secondary small'));
        }).catch(e=>{if(form.isConnected)protection.append(note((e as Error).message,'error',e),button('View protected time',()=>calendarProtectionPanel(ctx,row),'secondary small'));});}
      value=()=>({name:name.input.value,programme_id:programme.input.value,kind:entryKind.input.value,starts_on:dateValue(start.input),ends_on:dateValue(end.input),description:description.input.value});
    }else if(kind==='mentorships'){
      const person=personField(row?.person_id||''),mentor=select('Mentor',peopleChoices(ctx),row?.mentor_id||''),programme=select('Programme (optional)',options(all(ctx,'programmes')),row?.programme_id||'',false);
      const types=multi('Duty types',options(all(ctx,'assignment_types')),row?.assignment_type_ids||[],'All duty types'),clinics=multi('Clinics',options(all(ctx,'services')),row?.service_ids||[],'All clinics');
      const strength=select('Pairing',[{value:'required',label:'Required · always pair them'},{value:'preferred',label:'Preferred · pair them when possible'}],row?.strength||'preferred');
      const authority=el('small',{class:'hint',id:strength.input.id+'-authority'},'Grants no supervision authority.');
      strength.wrap.append(authority);strength.input.setAttribute('aria-describedby',authority.id);
      form.append(person.wrap,mentor.wrap,strength.wrap,programme.wrap,types.wrap,clinics.wrap,dates);
      value=()=>({person_id:person.get(),mentor_id:mentor.input.value,programme_id:programme.input.value||null,starts_on:dateValue(start.input),ends_on:dateValue(end.input)||null,
        assignment_type_ids:types.values(),service_ids:clinics.values(),strength:strength.input.value});
    }else if(kind==='programme_memberships'){
      const person=personField(row?.person_id||''),programme=select('Programme',options(all(ctx,'programmes')),row?.programme_id||preset?.programme_id||'');
      attachEmptySetup(ctx,programme,'programmes','',false);
      // An external rotator: a trainee of another programme placed here, managed by this department's programme lead.
      const external=check('External rotator',row?.external===true,'A trainee from another programme, placed here for these dates.');
      const home=field('Home programme','text',row?.home_programme||'',{maxlength:160,placeholder:'e.g. Visiting clinical programme'});
      const syncExternal=()=>{home.wrap.hidden=!external.input.checked;};external.input.addEventListener('change',syncExternal);syncExternal();
      programme.wrap.classList.add('span-2');end.input.required=true;form.append(person.wrap,programme.wrap,dates,external.wrap,home.wrap);
      value=()=>({person_id:person.get(),programme_id:programme.input.value,starts_on:dateValue(start.input),ends_on:dateValue(end.input),
        external:external.input.checked,home_programme:external.input.checked?home.input.value:''});
    }else if(kind==='rotations'){
      const trainees=programmePeople(all(ctx,'programme_memberships'),all(ctx,'people'));
      const person=personField(row?.person_id||'',trainees),cohort=select('Cohort',options(all(ctx,'cohorts')),row?.cohort_id||''),service=select('Primary service (optional)',options(all(ctx,'services')),row?.service_id||'',false);
      attachEmptySetup(ctx,cohort,'cohorts','',false);
      const rotationType=select('Rotation type',options(all(ctx,'rotation_types')),row?.rotation_type_id||'',false);
      const available=select('Department availability',[{value:'true',label:'Internal rotation · may assign eligible duties'},{value:'false',label:'External rotation · unavailable for departmental duties'}],String(row?.department_available??true));
      available.wrap.classList.add('span-2');end.input.required=true;form.append(person.wrap,cohort.wrap,rotationType.wrap,service.wrap,available.wrap,dates);
      value=()=>({rotation_type_id:rotationType.input.value||null,person_id:person.get(),cohort_id:cohort.input.value,service_id:service.input.value||null,mentor_id:row?.mentor_id||null,department_available:available.input.value==='true',starts_on:dateValue(start.input),ends_on:dateValue(end.input)});
    }else if(kind==='rotation_templates'){
      // A programme lead's templates belong to a programme they lead (shared ones are the coordinators').
      const lead=!ctx.permits(CAPABILITY.ADMIN,CAPABILITY.COORDINATOR),led=all(ctx,'programmes');
      const programme=lead?select('Programme',options(led),row?.programme_id||''):select('Programme (optional)',options(led),row?.programme_id||'',false);
      if(lead)attachEmptySetup(ctx,programme,'programmes','',false);
      const blocks=rotationBlocks(ctx,row?.blocks||[]);
      name.wrap.classList.add('span-2');form.append(name.wrap,programme.wrap,active.wrap,description.wrap,blocks.wrap);
      value=()=>({name:name.input.value,programme_id:programme.input.value||null,description:description.input.value,active:active.input.checked,blocks:blocks.read()});
    }else if(kind==='cohorts'){
      const programme=select('Programme',options(all(ctx,'programmes')),row?.programme_id||'');end.input.required=true;
      attachEmptySetup(ctx,programme,'programmes','',false);
      form.append(name.wrap,programme.wrap,dates);value=()=>({name:name.input.value,programme_id:programme.input.value,starts_on:dateValue(start.input),ends_on:dateValue(end.input)});
    }else if(kind==='leave_types'){
      // A type applies from its next use: leave already recorded or asked for keeps its type and whether it blocks.
      const code=field('Short code','text',row?.short_code||'',{required:true,maxlength:6,pattern:'[A-Z0-9]{1,6}',autocomplete:'off'});
      code.input.addEventListener('input',()=>{code.input.value=code.input.value.toUpperCase().replace(/[^A-Z0-9]/g,'');});
      const nextOrder=Math.max(-1,...all(ctx,'leave_types').map(t=>Number(t.sort_order)||0))+1;
      const order=field('Order in lists','number',displayOrder(row?.sort_order??nextOrder),{required:true,min:1,max:100001,step:1});
      const colour=colourSwatches(row?.colour||'',true,'Shown beside this type wherever leave appears.');
      const blocks=check('Blocks duties',row?.counts_as_unavailable!==false,'On: people on this leave cannot be scheduled. Off: shown on the rota only, for example study time they can be called from.');
      const offered=check('Offered for new leave',row?.active!==false,'Off archives it: old leave keeps its type, new leave cannot choose it.');
      name.wrap.classList.add('span-2');form.append(name.wrap,code.wrap,order.wrap,colour.wrap,el('div',{class:'switch-group'},blocks.wrap,offered.wrap));
      value=()=>({name:name.input.value,short_code:code.input.value,sort_order:storedOrder(order.input.value),colour:colour.input.value,counts_as_unavailable:blocks.input.checked,active:offered.input.checked});
    }else if(kind==='contact_types'){
      // D68: what each contact is, who sees it, who edits it and how it dials; the card reads only these rows.
      const mode=select('Who can see it',Object.entries(CONTACT_VISIBILITY).map(([value,label])=>({value,label})),row?.visibility?.mode||'self_and_admins');
      const roles=multi('Roles that see it',ROLE_NAMES.map(r=>({value:r,label:roleLabel(r)})),row?.visibility?.mode==='roles'?row.visibility.roles||[]:[]);
      const type=select('Kind',Object.entries(CONTACT_KINDS).map(([value,label])=>({value,label})),row?.kind||'phone');
      const order=field('Order on the card','number',row?.sort_order??Math.max(-1,...all(ctx,'contact_types').map(t=>Number(t.sort_order)||0))+10,{required:true,min:0,max:100000,step:1});
      const oneTap=check('One-tap call',!!row?.one_tap,'Call and Message dial it in one tap. Pagers and extensions also need the switchboard line.');
      const line=field('Switchboard line','tel',row?.dial?.line||'',{maxlength:40,pattern:'\\+[1-9][0-9]{1,14}',placeholder:'+966…',autocomplete:'off'});
      const join=select('Then',[{value:'wait',label:'Wait, then dial the code'},{value:'pause',label:'Pause, then dial the code'}],row?.dial?.join||'wait');
      const required=check('Required',!!row?.required,'Every person needs a value.');
      const pattern=field('Format (pattern)','text',row?.format?.pattern||'',{maxlength:500,placeholder:'Optional, e.g. ^[0-9]{4}$',autocomplete:'off'});
      const length=field('Longest value','number',row?.format?.max_length??254,{required:true,min:1,max:254,step:1});
      const editors=select('Who edits it',[{value:'admins',label:'Admins'},{value:'person_and_admins',label:'The person and admins'}],row?.edited_by||'admins');
      const narrow=check('The person may narrow who sees theirs',!!row?.person_may_change);
      const sync=()=>{roles.wrap.hidden=mode.input.value!=='roles';const dials=type.input.value==='pager'||type.input.value==='extension';line.wrap.hidden=join.wrap.hidden=!dials;};
      mode.input.addEventListener('change',sync);type.input.addEventListener('change',sync);sync();
      // A type the department always had (its seeded start, before any real date) keeps that start unless one is chosen.
      const always=!!row&&String(row.starts_on)<'1000';
      if(always){setDateValue(start.input,'');start.input.required=false;start.input.placeholder='Always';}
      name.wrap.classList.add('span-2');roles.wrap.classList.add('span-2');
      form.append(name.wrap,type.wrap,order.wrap,mode.wrap,editors.wrap,roles.wrap,line.wrap,join.wrap,pattern.wrap,length.wrap,dates,el('div',{class:'switch-group span-2'},oneTap.wrap,required.wrap,narrow.wrap,active.wrap));
      value=()=>({name:name.input.value,kind:type.input.value,icon:row?.icon||'',sort_order:Number(order.input.value),required:required.input.checked,one_tap:oneTap.input.checked,
        starts_on:dateValue(start.input)||(always?row!.starts_on:''),ends_on:dateValue(end.input)||null,active:active.input.checked,edited_by:editors.input.value,person_may_change:narrow.input.checked,
        visibility:{mode:mode.input.value,roles:mode.input.value==='roles'?roles.values():[]},format:{pattern:pattern.input.value.trim()||null,max_length:Number(length.input.value)},
        dial:{line:line.input.value.trim(),join:join.input.value}});
    }else if(kind==='date_sets'){
      // Holidays & dates off: a name, whether it is in use, and its named entries.
      name.input.placeholder='e.g. Public holidays';
      const inUse=check('In use',row?.active!==false,'Off: rules and opening hours stop matching its dates. Its history stays.');
      const entries=dateSetEntries(row);
      name.wrap.classList.add('span-2');form.append(name.wrap,el('div',{class:'switch-group span-2'},inUse.wrap),entries.wrap);
      value=()=>({name:name.input.value,active:inUse.input.checked,entries:entries.read()});
    }else{
      // Name full width, then the date pair, then the on/off switch row.
      name.wrap.classList.add('span-2');
      // Announcements read top to bottom: what it says, where it links, when it shows, who it is for, then the switches.
      if(notice)form.append(name.wrap,description.wrap);
      else{form.append(name.wrap,dates,active.wrap);if(kind!=='locations')form.append(description.wrap);}
      if(kind==='department_content'){
        // An optional link shows as "Open link" under the message (a policy, a form, a rota document).
        const url=field('Link (optional)','url',row?.url||'',{maxlength:2000,placeholder:'https://… shown as “Open link” under the message'});url.wrap.classList.add('span-2');form.append(url.wrap);
        const audience=audienceFields(ctx,row?.audience);
        // Keyed by the contract's importance values, so a new value fails the build here instead of being dropped on save.
        const levels:Record<NonNullable<DepartmentContentInput['importance']>,string>={normal:'Normal',important:'Important',must_acknowledge:'Must acknowledge'};
        const importance=select('Importance',Object.entries(levels).filter(([value])=>row?.kind!=='link'||value!=='must_acknowledge').map(([value,label])=>({value,label})),row?.importance||'normal');
        const hint=el('small',{class:'hint',id:importance.input.id+'-hint'},row?.kind==='link'?'Important shows first on Home.':'Important shows first on Home. Must acknowledge also asks each person to press “I acknowledge”.');
        importance.wrap.append(hint);importance.input.setAttribute('aria-describedby',hint.id);
        // New notices go to the inbox by default; an edit only sends again when asked.
        const notify=check(row?'Send it to their inbox again':'Send it to their inbox',!row,row?'Only when the change is worth telling everyone again.':'On its first day, if that is later than today.');
        // The two switches share one row (one per row on phones).
        form.append(dates,audience.root,importance.wrap,el('div',{class:'switch-group'},notify.wrap,active.wrap));
        value=()=>({name:name.input.value,description:description.input.value,active:active.input.checked,starts_on:dateValue(start.input),ends_on:dateValue(end.input)||null,kind:row?.kind||'announcement',url:url.input.value,
          audience:audience.read(),importance:importance.input.value,notify:notify.input.checked});
      }else if(kind==='services'){
        const mode=select('Consultation mode',[{value:'unspecified',label:'Not specified'},{value:'physical',label:'In person'},{value:'virtual',label:'Virtual'}],row?.mode||'unspecified');
        const calendar=openingHours(ctx,row);
        const colour=colourSwatches(row?.colour||'',true,'Colours this service’s group on the schedule and calendars. Automatic picks a stable colour for you.');
        const code=codeField('services',row);
        form.append(code.wrap,mode.wrap,calendar.wrap,colour.wrap);
        value=()=>({name:name.input.value,description:description.input.value,active:active.input.checked,starts_on:dateValue(start.input),ends_on:dateValue(end.input)||null,mode:mode.input.value,calendar_id:calendar.input.value||null,colour:colour.input.value,short_code:code.input.value});
      }else if(kind==='event_types'){
        // An event type's defaults (EventTypeInput): new events of it start from these. also_email keeps its saved value.
        const colour=colourSwatches(row?.colour||'',true,'Shown beside events of this type. Automatic picks a stable colour.');
        const time=field('Usual start','time',row?.default_start_time||'09:00',{required:true});
        const length=field('Usual length · minutes','number',row?.default_length_minutes??60,{required:true,min:1,max:10080,step:1});
        const audience=audienceFields(ctx,row?.default_audience);
        const attendance=select('Attendance',[{value:'optional',label:'Optional'},{value:'expected',label:'Expected'},{value:'must_acknowledge',label:'Must acknowledge'}],row?.attendance||'expected');
        const calendar=select('On calendars',[{value:'everyone',label:'Everyone it is for'},{value:'going_only',label:'Only those going'},{value:'none',label:'Not shown'}],row?.calendar||'everyone');
        const tags=multi('Tags',options(all(ctx,'tags').filter(t=>t.active!==false||(row?.default_tag_ids||[]).includes(t.id))),row?.default_tag_ids||[],'None');
        const blocks=check('Takes people off duties',!!row?.blocks_duties),rsvp=check('Asks who is going',!!row?.rsvp),inbox=check('Sends to their inbox',row?.notify_inbox!==false);
        // The server's own rule (optional_duty_protection), said before Save.
        const cross=()=>blocks.input.setCustomValidity(blocks.input.checked&&attendance.input.value==='optional'&&!rsvp.input.checked?'An optional event can take people off duties only when it asks who is going.':'');
        for(const x of [blocks.input,rsvp.input,attendance.input])x.addEventListener('change',cross);cross();
        form.append(colour.wrap,time.wrap,length.wrap,attendance.wrap,calendar.wrap,tags.wrap,audience.root,el('div',{class:'switch-group span-2'},blocks.wrap,rsvp.wrap,inbox.wrap));
        value=()=>({name:name.input.value,description:description.input.value,active:active.input.checked,starts_on:dateValue(start.input),ends_on:dateValue(end.input)||null,colour:colour.input.value,
          default_start_time:time.input.value,default_length_minutes:Number(length.input.value),default_audience:audience.read(),attendance:attendance.input.value,calendar:calendar.input.value,
          default_tag_ids:tags.values(),blocks_duties:blocks.input.checked,rsvp:rsvp.input.checked,notify_inbox:inbox.input.checked});
      }else if(kind==='categories'){
        // A rank is never offered a problem hue; an existing choice remains selectable until changed.
        const colour=colourSwatches(row?.colour||'',true,'This rank’s one colour everywhere it is shown. Automatic picks a free colour.',PROBLEM_HUES);
        form.append(colour.wrap);
        value=()=>({name:name.input.value,description:description.input.value,active:active.input.checked,starts_on:dateValue(start.input),ends_on:dateValue(end.input)||null,colour:colour.input.value});
      }else if(kind==='locations'){
        const type=select('Location type',options(all(ctx,'location_types')),row?.location_type_id||'');
        attachEmptySetup(ctx,type,'location_types');
        const parent=select('Parent location or shared resource',options(all(ctx,'locations').filter(r=>r.id!==row?.id)),row?.parent_id||'',false);
        const capacity=field('Concurrent session capacity','number',row?.capacity??1,{min:1,max:1000,required:true});
        const capacityTip='Capacity counts simultaneous sessions consuming this resource, including sessions in child locations. It does not count people.';
        const capacityDesc=el('small',{class:'sr-only',id:capacity.input.id+'-help'},capacityTip);
        attachHelp(capacity.wrap.querySelector('label'),helpButton('About Concurrent session capacity',capacityTip,'field-help'));
        capacity.wrap.append(capacityDesc);capacity.input.setAttribute('aria-describedby',capacityDesc.id);
        const calendar=openingHours(ctx,row),code=codeField('locations',row);
        form.append(code.wrap,type.wrap,parent.wrap,capacity.wrap,calendar.wrap);
        value=()=>({name:name.input.value,active:active.input.checked,starts_on:dateValue(start.input),ends_on:dateValue(end.input)||null,location_type_id:type.input.value,parent_id:parent.input.value||null,calendar_id:calendar.input.value||null,capacity:Number(capacity.input.value),short_code:code.input.value});
      }
      if(kind==='operating_calendars'){
        const calendar=operatingCalendarFields(ctx,row);form.append(calendar.wrap);
        const base=value;value=()=>({...base(),definition:calendar.read()});
      }
      if(kind==='resource_pools'){
        const capacity=field('Pool capacity · units','number',row?.capacity??1,{min:1,max:1000,required:true});
        const location=select('Limit pool to location subtree',options(all(ctx,'locations')),row?.location_id||'',false);
        const calendar=openingHours(ctx,row);
        location.wrap.classList.add('span-2');form.append(capacity.wrap,calendar.wrap,location.wrap,note('A pool represents interchangeable equipment or capacity. It does not track individual assets, maintenance or consumable stock.'));
        const base=value;value=()=>({...base(),capacity:Number(capacity.input.value),location_id:location.input.value||null,calendar_id:calendar.input.value||null});
      }
      if(kind==='assignment_types'){
        const d:TypeDefinition=row?.definition||{};
        const shortCode=codeField('assignment_types',row);
        const purpose=select('Purpose',[{value:'staffed',label:'Staffed timed duty'},{value:'group',label:'Group activity'},{value:'protected',label:'Protected time'}],d.purpose||'staffed');
        const missingService=missingSetup(ctx,'services','Staffed duties need a service before you can add sessions.');
        if(missingService)purpose.wrap.append(missingService);
        const colourTip='Colours this duty on the schedule, calendars and rotas. Automatic picks a stable colour; changing it never needs the draft refreshed.';
        const colour=colourSwatches(d.colour||'',true,'');
        const colourDesc=el('small',{class:'sr-only',id:'duty-colour-help'},colourTip);
        attachHelp(colour.wrap.querySelector('legend'),helpButton('About Colour',colourTip,'field-help'));
        colour.wrap.append(colourDesc);colour.wrap.setAttribute('aria-describedby',colourDesc.id);
        const maximumDuration=field('Maximum duration · minutes','number',d.maximum_duration_minutes||720,{required:true,min:15,max:2160});
        // These times are the duty's set hours: every session of it must book the whole span (not just a suggestion).
        const defaultStart=field('Session starts','text',d.default_timing?.start_time||'',{pattern:'([01][0-9]|2[0-3]):[0-5][0-9]',placeholder:'HH:mm'}),defaultEnd=field('Session ends','text',d.default_timing?.end_time||'',{pattern:'([01][0-9]|2[0-3]):[0-5][0-9]|24:00',placeholder:'HH:mm, including 24:00'});
        const hoursTip='Set hours: every session of this duty books this whole span. Changing them is checked against existing sessions before saving.';
        const hoursDesc=el('small',{class:'sr-only',id:defaultEnd.input.id+'-help'},hoursTip);
        attachHelp(defaultEnd.wrap.querySelector('label'),helpButton('About Session ends',hoursTip,'field-help'));
        defaultEnd.wrap.append(hoursDesc);defaultEnd.input.setAttribute('aria-describedby',hoursDesc.id);
        const allowedCategories=multi('Permitted ranks',rankOptions(ctx),d.allowed_category_ids||[],'Any eligible rank');
        const allowedLocations=multi('Permitted location types',options(all(ctx,'location_types')),d.allowed_location_type_ids||[],'Any location type');
        const shared=check('Support several services as one reviewed common duty',d.allow_shared_services||false);
        const sharedReason=area('Common-duty explanation',d.shared_duty_reason||'',2);
        // Extra cover: auto-schedule fills these sessions with overtime only; the second choice says what an unfilled place is.
        const extraCover=check('Extra cover: overtime only',d.extra_cover||false);
        const unfilled=select('If nobody volunteers',[{value:'open',label:'Leave it open'},{value:'gap',label:'Treat as a cover gap'}],d.extra_cover_unfilled||'open');
        attachHelp(unfilled.wrap.querySelector('label'),helpButton('About If nobody volunteers','Leave it open: the place stays open and never blocks submitting or publishing. Treat as a cover gap: it blocks them like any other gap.','field-help'));
        unfilled.wrap.append(el('small',{class:'hint'},'Minimum-cover rules still apply either way.'));
        const extraCoverPart=part('Extra cover','Auto-schedule fills these sessions only with people allowed overtime on this duty, and marks them overtime. It gives nobody permission to work overtime; overtime offers and caps still decide who may.',extraCover.wrap,unfilled.wrap);
        const sessionUnits=field('Session units per duty','number',d.session_units??1,{step:'any',min:0,max:100,required:true});
        const workload=field('Workload credits per scheduled hour','number',d.workload_credit_per_hour??1,{step:'any',min:0,max:10,required:true});
        const training=field('Educational credits per scheduled hour','number',d.training_credit_per_hour??0,{step:'any',min:0,max:10,required:true});
        const sessionLength=()=>{const a=defaultStart.input.value,b=defaultEnd.input.value;if(a&&b){const [ah,am]=a.split(':').map(Number),[bh,bm]=b.split(':').map(Number);let m=bh*60+bm-(ah*60+am);if(m<=0)m+=1440;return m;}return Number(maximumDuration.input.value)||480;};
        const requirements=requirementsBuilder(ctx,d.requirements||[],sessionLength);
        if(row)form.append(pendingDutyStaffing(row.id));
        const resources=resourceRequirementsBuilder(ctx,d.resources||[]);
        const supervise=check('Require continuous supervision for selected trainee groups',Boolean(d.supervision));
        const traineeCategories=multi('Trainee ranks · labels never imply seniority',rankOptions(ctx),d.supervision?.trainee_category_ids||[]);
        const supervisorCap=select('Verified supervisor capability',options(all(ctx,'capabilities')),d.supervision?.capability_id||'');
        attachEmptySetup(ctx,supervisorCap,'capabilities','',false);
        const ratio=field('Maximum trainees per qualified supervisor','number',d.supervision?d.supervision.trainees_per_supervisor??'':1,{min:1,max:20,placeholder:'No limit'});
        const pairing=check('Require a named supervisor for each trainee',d.supervision?.require_pairing||false);
        const needsLead=check('This duty needs a team lead',Boolean(d.lead));
        const leadCount=select('How many team leads',[{value:'one',label:'Exactly one'},{value:'range',label:'A range'}],d.lead&&(d.lead.minimum!==1||d.lead.maximum!==1)?'range':'one');
        const leadMin=field('Fewest team leads','number',d.lead?.minimum??1,{min:0,max:20});
        const leadMax=field('Most team leads','number',d.lead?d.lead.maximum??'':1,{min:1,max:20,placeholder:'No limit'});
        // Who may lead: the shared condition builder over person fields (older skill / rank lists open as lines).
        const leadWho=conditionBuilder(leadConditionFields(ctx),scopeAsConditions({capability_ids:d.lead?.capability_ids,category_ids:d.lead?.category_ids,conditions:d.lead?.conditions}));
        const leadWhoWrap=el('div',{class:'span-2 audience-conditions'},el('p',{class:'hint'},'Who may lead · checked at the time of each session; no conditions means anyone on the session.'),leadWho.root);
        const leadPart=part('Team lead','Names who leads each session. Only people who meet these conditions can be chosen, by you or by auto-schedule; a session without its lead is flagged. How fairly lead turns are shared, and any limit per person, are rules (Fair share and Workload limit).',needsLead.wrap,leadCount.wrap,leadMin.wrap,leadMax.wrap,leadWhoWrap);
        const supervisionPart=part('Supervision','A trainee rank cannot bypass supervision by selecting a different participation label.',supervise.wrap,traineeCategories.wrap,supervisorCap.wrap,ratio.wrap,pairing.wrap);
        const custom=customFieldsBuilder(d.fields||[]);
        const preview=el('div',{class:'duty-preview','aria-live':'polite'});
        const drawPreview=()=>{const c=colour.input.value||'teal',t=defaultStart.input.value&&defaultEnd.input.value?`${defaultStart.input.value}–${defaultEnd.input.value}`:'Times set per session';
          preview.replaceChildren(el('span',{class:'hint'},'On the schedule'),el('span',{class:`duty-preview-row duty-${c}`},el('span',{class:'wk-swatch','aria-hidden':'true'}),el('span',{class:'duty-preview-name'},name.input.value||'New duty type'),el('small',{},t)),el('span',{class:`pchip duty-${c}`},el('span',{class:'pchip-name'},'A. Person'),el('span',{class:'wk-tag sup'},'SUP')));};
        for(const n of [name.input,colour.input,defaultStart.input,defaultEnd.input]){n.addEventListener('input',drawPreview);n.addEventListener('change',drawPreview);}drawPreview();
        for(const w of [allowedCategories.wrap,allowedLocations.wrap,traineeCategories.wrap,training.wrap])w.classList.add('span-2');
        // Group the duty type form into four concise steps instead of one step per subsection; all fields remain shown.
        name.wrap.dataset.step='Basics';
        requirements.wrap.dataset.step='Staffing';
        supervisionPart.dataset.step='Roles & counting';
        reason.wrap.dataset.step='Impact check';
        form.append(part('Participation and time','All supported purposes reserve the participant’s time. There is no unchecked overlap exemption.',preview,purpose.wrap,shortCode.wrap,maximumDuration.wrap,defaultStart.wrap,defaultEnd.wrap,colour.wrap,allowedCategories.wrap,allowedLocations.wrap,shared.wrap,sharedReason.wrap),requirements.wrap,extraCoverPart,resources.wrap,supervisionPart,leadPart,part('Counting','Session units count once for the complete assignment. Configure a separate duty type and unit value for shorter duties.',sessionUnits.wrap,workload.wrap,training.wrap),custom.wrap);
        function sync(){const protectedTime=purpose.input.value==='protected';if(missingService)missingService.hidden=purpose.input.value!=='staffed';requirements.wrap.hidden=protectedTime;supervisionPart.hidden=protectedTime;for(const root of [requirements.wrap,supervisionPart])root.querySelectorAll<HTMLInputElement|HTMLSelectElement>('input,select').forEach(control=>control.disabled=protectedTime);sharedReason.input.disabled=!shared.input.checked;sharedReason.input.required=shared.input.checked;supervisorCap.input.disabled=protectedTime||!supervise.input.checked;supervisorCap.input.required=!protectedTime&&supervise.input.checked;ratio.input.disabled=protectedTime||!supervise.input.checked;
          traineeCategories.wrap.hidden=pairing.wrap.hidden=protectedTime||!supervise.input.checked;
          leadPart.hidden=protectedTime;extraCoverPart.hidden=protectedTime;unfilled.wrap.hidden=!extraCover.input.checked;unfilled.input.disabled=protectedTime||!extraCover.input.checked;const lead=!protectedTime&&needsLead.input.checked,range=leadCount.input.value==='range';
          leadCount.input.disabled=!lead;leadMin.wrap.hidden=leadMax.wrap.hidden=!range;leadMin.input.disabled=leadMax.input.disabled=!lead||!range;
          leadWhoWrap.hidden=!lead;}
        purpose.input.addEventListener('change',sync);shared.input.addEventListener('change',sync);supervise.input.addEventListener('change',sync);needsLead.input.addEventListener('change',sync);extraCover.input.addEventListener('change',sync);leadCount.input.addEventListener('change',sync);sync();
        const readLead=()=>!needsLead.input.checked||purpose.input.value==='protected'?null:{...(leadCount.input.value==='one'?{minimum:1,maximum:1}
          :{minimum:Number(leadMin.input.value||0),maximum:leadMax.input.value===''?null:Number(leadMax.input.value)}),capability_ids:[],category_ids:[],conditions:leadWho.read(),
          // A former per-type lead cap now lives in the Workload limit rule; it is kept as stored, never edited here.
          most_turns:d.lead?.most_turns??null,most_turns_per:d.lead?.most_turns_per||'month'};
        value=()=>({name:name.input.value,short_code:shortCode.input.value,description:description.input.value,starts_on:dateValue(start.input),ends_on:dateValue(end.input)||null,active:active.input.checked,definition:{schema_version:1,purpose:purpose.input.value,extra_cover:purpose.input.value!=='protected'&&extraCover.input.checked,extra_cover_unfilled:unfilled.input.value as 'open'|'gap',colour:colour.input.value,maximum_duration_minutes:Number(maximumDuration.input.value),default_timing:defaultStart.input.value||defaultEnd.input.value?{start_time:defaultStart.input.value,end_time:defaultEnd.input.value}:null,allowed_category_ids:allowedCategories.values(),allowed_location_type_ids:allowedLocations.values(),allow_shared_services:shared.input.checked,shared_duty_reason:shared.input.checked?sharedReason.input.value:'',requirements:purpose.input.value==='protected'?[]:requirements.read(),supervision:supervise.input.checked&&purpose.input.value!=='protected'?{trainee_category_ids:traineeCategories.values(),capability_id:supervisorCap.input.value,trainees_per_supervisor:ratio.input.value===''?null:Number(ratio.input.value),require_pairing:pairing.input.checked}:null,lead:readLead(),session_units:Number(sessionUnits.input.value),session_unit_basis:'fixed',workload_credit_per_hour:Number(workload.input.value),training_credit_per_hour:Number(training.input.value),resources:resources.read(),fields:custom.read()}});
      }
      if(kind==='recurring_series'){
        const d=row?.definition||preset?.definition||{},seriesZone=row?.definition?.timezone||ctx.me.organisation.timezone,types=all(ctx,'assignment_types');
        const typ=select('Duty type',options(types),row?.assignment_type_id||preset?.assignment_type_id||''),location=select('Location',options(all(ctx,'locations')),row?.location_id||preset?.location_id||'');
        const assignees=multi('Usual assignees',peopleChoices(ctx),d.default_person_ids||[],'Assign in the draft');
        // A new series keeps its usual assignees by default (the contract's default); a stored series keeps its own value.
        // Both need usual assignees to mean anything: without any, Keep is off and cannot be chosen.
        const fixedDefault='usual_assignees_fixed' in d||row?!!d.usual_assignees_fixed:USUAL_ASSIGNEES_FIXED_DEFAULT;
        const fixed=check('Keep the usual assignees on every session',fixedDefault,'Auto-schedule never moves them and adds only trainees.');
        let fixedChosen:boolean|null=null;fixed.input.addEventListener('change',e=>{if(e.isTrusted)fixedChosen=fixed.input.checked;});
        const followPeople=()=>{const any=assignees.values().length>0;fixed.input.disabled=!any;fixed.input.checked=any&&(fixedChosen??fixedDefault);};
        assignees.wrap.addEventListener('change',followPeople);followPeople();
        // DL-009 (D38: sessions stay open on absence): the retired close switch is never offered; a stored series that has
        // it on says so, read-only, and keeps its stored value (read and ignored by the server).
        const closes=d.close_when_all_usual_unavailable?note(TERMS.retiredCloseSetting,'info'):null;
        const needsPeople=()=>fixed.input.setCustomValidity(fixed.input.checked&&!assignees.values().length?'Choose the usual assignees first.':'');
        fixed.input.addEventListener('change',needsPeople);assignees.wrap.addEventListener('change',needsPeople);needsPeople();
        const services=multi('Clinics and services',options(all(ctx,'services')),d.service_ids||[]);
        attachEmptySetup(ctx,typ,'assignment_types');attachEmptySetup(ctx,location,'locations');
        const missingServices=missingSetup(ctx,'services');if(missingServices)services.wrap.append(missingServices);
        requireClinic(ctx,services,typ,missingServices);
        const anchor=field('First week of the pattern','date',d.anchor||dateValue(start.input),{required:true});
        const interval=field('Repeat every (weeks)','number',d.interval_weeks||1,{min:1,max:12,required:true});
        const occurrence=select('Monthly weekday',[{value:'',label:'Every matching week'},{value:'1',label:'First'},{value:'2',label:'Second'},{value:'3',label:'Third'},{value:'4',label:'Fourth'},{value:'5',label:'Fifth'},{value:'-1',label:'Last'}],d.month_occurrence==null?'':String(d.month_occurrence),false);
        for(const w of [services.wrap,assignees.wrap])w.classList.add('span-2');
        // The one shared date list (date_picker.ts): calendar, chips, copy and paste.
        const excluded=dateList('Excluded dates',d.excluded_dates||[],{hint:'The template skips these dates. Duties already on a rota stay there.'});
        // Times come from the duty type until someone types their own (an edit keeps its saved times).
        const timing=()=>lookup(ctx,'assignment_types',typ.input.value)?.definition?.default_timing as {start_time:string;end_time:string}|undefined;
        let ownTimes=!!row;
        const dayRows=weekOrder().map(i=>{const label=WEEKDAYS[i],prior=(d.days||[]).find((v:any)=>v.weekday===i),t=timing();const chosen=check(label,Boolean(prior));
          // Text, not the time field: an end of 24:00 (midnight at the end of the day) is valid here.
          const begin=field(`${label} start`,'text',prior?.start_time||t?.start_time||'08:00',{required:true,pattern:'([01][0-9]|2[0-3]):[0-5][0-9]',inputmode:'numeric',maxlength:5}),finish=field(`${label} end`,'text',prior?.end_time||t?.end_time||'16:00',{required:true,pattern:'([01][0-9]|2[0-3]):[0-5][0-9]|24:00',inputmode:'numeric',maxlength:5});
          for(const f of [begin,finish])f.input.addEventListener('input',e=>{if(e.isTrusted)ownTimes=true;});
          const sync=()=>{begin.input.disabled=finish.input.disabled=!chosen.input.checked;};chosen.input.addEventListener('change',()=>{sync();syncDays();});sync();
          return {chosen,begin,finish,i};});
        // At least one day, said on the first day's box (the browser shows it there on Save).
        function syncDays(){dayRows[0]?.chosen.input.setCustomValidity(dayRows.some(r=>r.chosen.input.checked)?'':'Tick at least one day.');}
        syncDays();
        const needed=el('p',{class:'series-staff span-2','aria-live':'polite'});
        const drawNeeded=()=>{const type=lookup(ctx,'assignment_types',typ.input.value);
          needed.replaceChildren(...(type?[el('span',{class:'muted'},'Staff needed per session '),el('strong',{},staffNeeded(type)),el('span',{class:'muted'},` · from ${labelOf(type)}`),
            formButton('Edit duty type',()=>catalogueForm(ctx,'assignment_types',type),'link-button')]:[el('span',{class:'muted'},'Staff needed comes from the duty type.')]));};
        // A new pattern is named after its clinic and duty type ("Poly Urgent Clinic · Morning") until a name is typed.
        const offer=suggested(name.input,!!row?.name);
        const suggest=()=>{const clinic=services.labels()[0]||(location.input.value?labelOf(lookup(ctx,'locations',location.input.value)||{}):''),type=typ.input.value?labelOf(lookup(ctx,'assignment_types',typ.input.value)||{}):'';
          const next=[clinic.replace(/ Room \d+$/,''),type].filter(Boolean).join(' · ');if(offer(next))name.input.dispatchEvent(new Event('input',{bubbles:true}));};
        const attrBox=el('div',{class:'span-2'});let attrReader=()=>({} as Record<string,unknown>);
        function attrs(){const type=lookup(ctx,'assignment_types',typ.input.value);const fields=attributesForm(type?.definition?.fields||[],d.attributes||{});attrBox.replaceChildren(fields.wrap);attrReader=fields.read;}
        typ.input.addEventListener('change',()=>{attrs();drawNeeded();suggest();const t=timing();
          if(t&&!ownTimes)for(const r of dayRows){r.begin.input.value=t.start_time;r.finish.input.value=t.end_time;r.begin.input.dispatchEvent(new Event('input'));}});
        location.input.addEventListener('change',suggest);services.wrap.addEventListener('change',suggest);
        attrs();drawNeeded();if(!row)suggest();
        // The dates: the end is optional (no end date), and a dated version covers up to one year (the server's limit),
        // checked beside the field as it is typed, not after Save.
        const yearOn=(s:string)=>{const x=new Date(s+'T12:00:00Z');x.setUTCFullYear(x.getUTCFullYear()+1);return x.toISOString().slice(0,10);};
        let endAuto=!row&&!preset?.ends_on;if(endAuto&&dateValue(start.input))setDateValue(end.input,yearOn(dateValue(start.input)));
        end.input.addEventListener('input',e=>{if(e.isTrusted)endAuto=false;});
        end.input.placeholder='No end date';
        const endCheck=inlineCheck(end,()=>{const a=dateValue(start.input),b=dateValue(end.input);if(!a||!b)return '';
          const days=Math.round((Date.parse(b)-Date.parse(a))/864e5),last=new Date(Date.parse(a)+365*864e5).toISOString().slice(0,10);
          return days<1?'Choose a last day on or after the first day.':days>366?`More than one year: choose ${showDay(last)} or earlier, or leave it empty for no end date.`:'';});
        let anchored=!row&&!d.anchor;anchor.input.addEventListener('input',e=>{if(e.isTrusted)anchored=false;});
        start.input.addEventListener('change',()=>{const s=dateValue(start.input);if(endAuto&&s)setDateValue(end.input,yearOn(s));endCheck();if(anchored)setDateValue(anchor.input,s);});
        const hours=part('Weekly timing',`Tick the days it runs. Times are local to ${seriesZone} and start from the duty type; an end earlier than the start continues into the next day, and 24:00 is midnight.`,
          needed,
          // One row per weekday: tick, start and end on one line (the time labels stay for screen readers).
          el('div',{class:'week-hours span-2'},...dayRows.map(r=>el('div',{class:'day-row'},r.chosen.wrap,el('div',{},r.begin.wrap,el('span',{class:'hint','aria-hidden':'true'},'to'),r.finish.wrap)))));
        dates.append(el('small',{class:'hint span-2'},'Up to one year per version; leave the last day empty for no end date.'));
        fixed.wrap.classList.add('span-2');closes?.classList.add('span-2');
        form.append(typ.wrap,location.wrap,services.wrap,name.wrap,dates,hours,assignees.wrap,fixed.wrap,...(closes?[closes]:[]),excluded.wrap,anchor.wrap,interval.wrap,occurrence.wrap,attrBox,active.wrap,description.wrap);
        // Double bookings, checked live by the server's one overlap evaluator (no rule engine here).
        const days=()=>dayRows.filter(r=>r.chosen.input.checked).map(r=>({weekday:r.i,start_time:r.begin.input.value,end_time:r.finish.input.value}));
        const exclude=(day:string)=>{excluded.set([...excluded.values(),day]);
          excluded.wrap.querySelectorAll<HTMLButtonElement>('.date-chip button')[excluded.values().indexOf(day)]?.focus();};
        const proposal=(choices?:ClockCorrections)=>{
          const v=value();
          return {value:choices?{...v,definition:{...(v.definition as object),time_overrides:choices}}:v,series_id:row?.id??null,expected_revision:row?.revision??null};
        };
        const clock=seriesClockEditor(form,seriesZone,days,d.time_overrides||{},row?.id,exclude,proposal);
        clashes=liveClashCheck(form,proposal,exclude,clock.draw);
        clashes.box.append(clock.box);form.append(clashes.box);
        value=()=>({name:name.input.value,description:description.input.value,active:active.input.checked,starts_on:dateValue(start.input),ends_on:dateValue(end.input)||null,assignment_type_id:typ.input.value,location_id:location.input.value,definition:{schema_version:1,timezone:seriesZone,anchor:dateValue(anchor.input),interval_weeks:Number(interval.input.value),month_occurrence:occurrence.input.value?Number(occurrence.input.value):null,excluded_dates:excluded.values(),service_ids:services.values(),default_person_ids:assignees.values(),
          // Always sent: what the form shows is what is saved (the server's default for a new series is Keep).
          usual_assignees_fixed:fixed.input.checked,
          ...('close_when_all_usual_unavailable' in d?{close_when_all_usual_unavailable:!!d.close_when_all_usual_unavailable}:{}),
          attributes:attrReader(),days:days(),...(row&&JSON.stringify(clock.values())===JSON.stringify(d.time_overrides||{})?{}:{time_overrides:clock.values()})}});
      }
    }
    reason.wrap.classList.add('span-2');form.append(reason.wrap);
    if(then?.note){const next=note(then.note,'info');next.classList.add('span-2');form.append(next);}
    // Announcements change no rota, so there is no impact to preview: save and say who is told.
    if(kind==='department_content')return async()=>{
      const result=await command(row?'catalogue.update':'catalogue.create',{catalogue:kind,value:value(),reason:routineReason(reason.input.value).replace(/^Routine update$/,'Announcement')},row?.id,row?.revision);
      notify(String(result.message||'Announcement saved.'));await ctx.refresh();};
    const one=():Command=>({kind:row?'catalogue.update':'catalogue.create',payload:{catalogue:kind,value:value(),reason:routineReason(reason.input.value).replace(/^Routine update$/,'Configuration update')},target_id:row?.id,expected_revision:row?.revision});
    const people=forEachPerson as {values:()=>string[];labels:()=>string[]}|null;
    const save=people?configurationImpact(form,()=>people.values().map(id=>{who=id;return one();}),{names:people.labels})
      :configurationImpact(form,one,{previous:row,series:clashes??undefined,finalize:c=>clashes?{...c,payload:{...c.payload,...clashes.ack()}}:c});
    return async()=>{
      if(people&&!people.values().length)throw new Error('Choose at least one person.');
      await clashes?.ready();
      const {count:n,staffingMessage}=await save();
      if(staffingMessage){notify(staffingMessage);await ctx.refresh();return;}
      const saved={...row,...value()} as Row;
      if(kind==='people'&&row)notify(`${isolate(fullNameOf(saved))} saved and is live.`);else notify(n>1?`${n} records saved, one for each person. Published rotas stay as they were.`:`${saved.name||saved.display_name?isolate(labelOf(saved))+' '+(row?'saved':'created'):row?'Saved':'Created'}. Published rotas stay as they were.`);
      await ctx.refresh();
      // The entry's protected-time rule keeps the old dates until it is updated too: offer that now.
      const linked=kind==='programme_calendar_entries'&&row?protectedTimeRule(ctx,row.id):undefined;
      if(linked&&(saved.starts_on!==linked.starts_on||saved.ends_on!==linked.ends_on||saved.name!==row!.name))setTimeout(()=>protectTimeForm(ctx,saved,linked));
      if(then)setTimeout(()=>void Promise.resolve(then.run()).catch(e=>notify((e as Error).message,'error',undefined,e)));};
  },row?'Save version':kind==='department_content'?'Post':kind==='operating_calendars'?'Set opening hours':`Add ${singularOf(kind)}`);
}

export function attributesForm(definitions:CustomField[],values:Record<string,unknown>={}){
  const wrap=el('div',{class:'form-grid'});const reads=new Map<string,()=>unknown>();const controls=new Map<string,HTMLInputElement|HTMLTextAreaElement|HTMLSelectElement>();
  for(const d of definitions){
    let input:Field<HTMLInputElement|HTMLTextAreaElement|HTMLSelectElement>;
    if(d.kind==='boolean'){
      const f=check(d.label,values[d.key]===true,d.help_text||'');input=f;reads.set(d.key,()=>f.input.checked);
    }else if(d.kind==='choice'){
      const f=select(d.label,(d.options||[]).map(v=>({value:v,label:v})),String(values[d.key]||''),Boolean(d.required));input=f;reads.set(d.key,()=>f.input.value||undefined);
    }else if(d.kind==='multi_choice'){
      const f=multi(d.label,(d.options||[]).map(v=>({value:v,label:v})),Array.isArray(values[d.key])?values[d.key] as string[]:[]);wrap.append(f.wrap);reads.set(d.key,f.values);continue;
    }else if(d.kind==='long_text'){
      const f=area(d.label,String(values[d.key]||''));input=f;reads.set(d.key,()=>f.input.value||undefined);
    }else{
      const f=field(d.label,d.kind==='number'?'number':d.kind==='date'?'date':'text',String(values[d.key]??''),{step:d.kind==='number'?'any':undefined,min:d.minimum??undefined,max:d.maximum??undefined,maxlength:d.kind==='text'?300:undefined});input=f;reads.set(d.key,()=>{const v=dateValue(f.input);return v===''?undefined:d.kind==='number'?Number(v):v;});
    }
    input.input.required=Boolean(d.required);controls.set(d.key,input.input);if(d.help_text&&d.kind!=='boolean')input.wrap.append(el('small',{class:'muted'},d.help_text));wrap.append(input.wrap);
  }
  function sync(){for(const d of definitions){const input=controls.get(d.key);if(input)input.required=Boolean(d.required||(d.required_when&&reads.get(d.required_when.field)?.()===d.required_when.equals));}}
  wrap.addEventListener('input',sync);sync();
  const read=()=>Object.fromEntries([...reads].map(([key,read])=>[key,read()]).filter(([,value])=>value!==undefined));
  return {wrap,read};
}

function draftContextField(startsOn:()=>string,value=''){
  const context=select('Earlier draft for checks',[],value,false,'Published rotas only');
  let failure:HTMLElement|undefined,problem:unknown,reading:Promise<void>|undefined;
  let request=0,loadedDay='';
  const load=():Promise<void>=>{
    const day=startsOn();
    if(day&&day===loadedDay)return reading??Promise.resolve();
    const mine:Promise<void>=read(day).finally(()=>{if(reading===mine)reading=undefined;});
    return reading=mine;
  };
  const read=async(day:string)=>{
    const id=++request,current=context.input.value||value;
    loadedDay=day;problem=undefined;
    failure?.remove();
    context.input.disabled=true;
    if(!day)return;
    const rows:Row[]=[];
    try{
      let more=true;
      while(more){
        const page=await get<{workspaces:Row[];has_more:boolean}>(`/api/workspaces?context_before=${day}&offset=${rows.length}`);
        if(id!==request)return;
        rows.push(...page.workspaces);more=page.has_more;
      }
      const dates=(row:Row)=>spanLabel(row.starts_on+'T00:00:00Z',row.ends_on+'T00:00:00Z','UTC');
      const choices=rows.map(row=>el('option',{value:row.id},`${labelOf(row)} · ${dates(row)}`));
      if(current&&!rows.some(row=>row.id===current)&&current===value)choices.push(el('option',{value},'Previous draft no longer available'));
      context.input.replaceChildren(el('option',{value:''},'Published rotas only'),...choices);
      context.input.value=[...context.input.options].some(option=>option.value===current)?current:'';
      context.input.disabled=false;
      value=context.input.value;nowLoaded(context.wrap.closest('form'));
    }catch(error){
      if(id!==request||sessionChanged(error)||!alive(context.wrap))return;
      loadedDay='';problem=error;
      failure=unavailableNote('earlier drafts',error,{what:'earlier drafts',retry:load,compact:true});
      failure.setAttribute('data-list-failed','');context.wrap.append(failure);
    }
  };
  context.input.addEventListener('change',()=>{value=context.input.value;});
  /** For a save that comes sooner than the drafts. */
  const loaded=(form:HTMLFormElement)=>untilLoaded(form,{name:'earlier drafts',pending:()=>reading,again:load,
    failed:()=>context.input.disabled?problem??new Error():undefined,
    chosen:()=>formValues(form,context.input)+(context.input.value||(context.input.disabled?value:''))});
  return {...context,load,loaded};
}

export function draftContextForm(workspace:Row,done:()=>unknown){
  formDialog('Earlier draft for checks','',form=>{
    const context=draftContextField(()=>workspace.starts_on,workspace.context_draft_id??'');
    form.append(context.wrap);
    void context.load();
    return async()=>{
      await context.loaded(form);
      await command('workspace.context',{context_draft_id:context.input.value||null,reason:'Changed the earlier draft used for checks'},workspace.id,workspace.revision);
      await done();
    };
  });
}

export type NewRotaPreset={name?:string;starts_on:string;ends_on:string;
  /** Passive period read from the Schedule view: kept only when wholly ahead of today and every existing rota. */
  fromView?:boolean};

/** Default [starts_on, ends_on) (end exclusive) for a new rota. Shared by Home, the command palette and Schedule:
 *  explicit presets (Home's month Start) and amendments keep their dates; a passive Schedule view period (`fromView`)
 *  is kept only when wholly in the future and at or after the latest existing rota's end; otherwise the rota starts
 *  where the latest rota ends (or the next department week start when nothing is planned ahead), keeping whole
 *  calendar months or the latest rota's length. */
export function defaultNewRotaDates(
  previous:readonly Row[],
  todayDay:string,
  weekStart=6,
  options?:{base?:Row;preset?:NewRotaPreset},
):{starts_on:string;ends_on:string}{
  if(options?.base?.starts_on&&options.base.ends_on)return {starts_on:String(options.base.starts_on),ends_on:String(options.base.ends_on)};
  const dated=previous.filter(r=>Boolean(r.starts_on&&r.ends_on));
  const latest=[...dated].sort((a,b)=>String(b.ends_on).localeCompare(String(a.ends_on)))[0];
  const preset=options?.preset;
  if(preset&&(!preset.fromView||(preset.starts_on>todayDay&&(!latest||preset.starts_on>=String(latest.ends_on))))){
    return {starts_on:preset.starts_on,ends_on:preset.ends_on};
  }
  const days=latest?Math.round((Date.parse(String(latest.ends_on))-Date.parse(String(latest.starts_on)))/864e5):7;
  // With nothing planned ahead, the next full week from the department's week start (S-32), not today mid-week.
  const weekStartJs=(weekStart+1)%7;
  const nextWeekStart=(d:string)=>{let x=d;while(new Date(x+'T12:00:00Z').getUTCDay()!==weekStartJs)x=addDays(x,1);return x;};
  const starts_on=latest&&String(latest.ends_on)>todayDay?String(latest.ends_on):nextWeekStart(todayDay);
  // After whole calendar months (1 Oct – 31 Oct) the next rota is the next whole month(s), not the same number of days.
  const months=(a:string,b:string)=>a.slice(8)==='01'&&b.slice(8)==='01'?(+b.slice(0,4)-+a.slice(0,4))*12+(+b.slice(5,7)-+a.slice(5,7)):0;
  const addMonths=(d:string,n:number)=>{const x=new Date(d+'T12:00:00Z');x.setUTCMonth(x.getUTCMonth()+n);return x.toISOString().slice(0,10);};
  const whole=latest&&starts_on===String(latest.ends_on)?months(String(latest.starts_on),String(latest.ends_on)):0;
  return {starts_on,ends_on:whole?addMonths(starts_on,whole):addDays(starts_on,days)};
}

/** New draft (or, with `base`, an amendment of a published rota). `preset`: a name and dates to start from, as Home's
 *  "Start" for one month or Schedule's viewed period (`fromView`) gives them (`ends_on` is the day after the last). */
export async function workspaceForm(ctx:Context,base?:Row,preset?:NewRotaPreset){
  const [list]=await Promise.all([base?{workspaces:[],coverage_gaps:[],archived_days:[],has_more:false}:get<{workspaces:Row[];coverage_gaps:RotaCoverageGap[];archived_days?:{starts_on:string;ends_on:string}[];has_more?:boolean}>('/api/workspaces?limit=100'),ctx.ready()]);
  const previous:Row[]=[...list.workspaces];  // an older rota is added below: never to the kept reply (api.ts `kept`)
  let checkAgain=()=>{};
  formDialog(base?'Create amendment':'New rota',base?'A draft copy of the published rota. Changes reach staff only after review and publication.':'',form=>{
    // An amendment keeps the published rota's name, as the session-panel and swap amendments do; the status says Amendment.
    const name=field('Rota name','text',base?base.name||`Rota version ${base.sequence}`:preset?.name||'',{required:true,maxlength:160});
    // The name follows the dates ("Rota 1–14 Oct 2026", from the server) until someone enters one; a preset name stays.
    // The dialog opens with focus in this field (focusFirst), so focus alone must not stop the name from following.
    const suggest=suggested(name.input,Boolean(base||preset?.name));
    // "1–31 Oct 2026" for [a, b) (end exclusive).
    const dates=(a:string,b:string)=>spanLabel(a+'T00:00:00Z',b+'T00:00:00Z','UTC');
    // People think in last days; the rota stores the day after (end exclusive).
    const shift=addDays;
    const defaults=defaultNewRotaDates(previous,departmentToday(),ctx.me.organisation.week_start??6,{base,preset});
    const start=field('First day','date',defaults.starts_on,{required:true});
    const end=field('Last day','date',lastIncludedDate(defaults.ends_on),{required:true});
    if(base){start.input.disabled=true;end.input.disabled=true;}
    // Last day can be First day but not before it: the shared date range (dateRange) says so on Last day.
    const urgency=select('Review',[{value:'routine',label:'Routine review'},{value:'urgent',label:'Urgent (uses the urgent review route)'}],'routine');
    const urgentReason=area('Urgency reason','');urgentReason.input.maxLength=500;
    const updateUrgency=()=>{urgentReason.wrap.hidden=urgency.input.value!=='urgent';urgentReason.input.required=urgency.input.value==='urgent';};
    urgency.input.addEventListener('change',updateUrgency);updateUrgency();
    // A start that cannot succeed is offered disabled with its reason (no recurring sessions, no rota to copy), never
    // as a choice that fails on Create (G-01, G-42).
    const noSeries=!all(ctx,'recurring_series').some(r=>r.active),noRota=!previous.length;
    const setup=select('Start from',[{value:'empty',label:'Empty rota'},{value:'patterns',label:'Recurring sessions',...(noSeries?{disabled:true,hint:'None set up yet · Configuration'}:{hint:`${all(ctx,'recurring_series').filter(r=>r.active).length} in use`})},
      {value:'previous',label:'Copy a previous rota',...(noRota?{disabled:true,hint:'no rota to copy yet'}:{})}],'empty');
    // ME-05: newest first, each said with its state, so two rotas of one name and dates can be told apart.
    const STATE:Record<string,string>={draft:'draft',submitted:'in review',approved:'approved',published:'published'};
    const rotaChoice=(r:Row)=>({value:r.id,label:[labelOf(r),dates(r.starts_on,r.ends_on),STATE[r.status]||r.status].filter(Boolean).join(' · ')});
    const byNewest=[...previous].sort((a,b)=>String(b.starts_on).localeCompare(String(a.starts_on))||String(b.created_at||'').localeCompare(String(a.created_at||'')));
    const source=select('Previous rota',byNewest.map(rotaChoice));
    const context=base?null:draftContextField(()=>choice?.value()?.starts_on||dateValue(start.input));
    // The list is the newest 100 rotas: said when there are more, never cut silently (maintenance).
    if(list.has_more)source.wrap.append(el('small',{class:'muted'},`Showing the latest ${previous.length} rotas`));
    source.wrap.append(el('small',{class:'muted'},'Copies sessions day by day; the last day follows its length.'));
    // A copy covers as many days as its source (the server refuses any other length): the last day follows the source.
    const fitSource=()=>{
      const r=previous.find(x=>x.id===source.input.value),s=dateValue(start.input);if(base||!r||setup.input.value!=='previous'||!s)return;
      const last=shift(s,Math.round((Date.parse(r.ends_on)-Date.parse(r.starts_on))/864e5)-1);
      if(dateValue(end.input)!==last){setDateValue(end.input,last);end.input.dispatchEvent(new Event('change'));}};
    // The rota ending closest before the first day is chosen for you (the server finds it, even beyond the first 100),
    // unless you have already chosen one: a late answer never overrides your choice.
    const sourceNotice=el('div',{class:'span-2',hidden:true});
    let sourceChosen=false,sourceVersion=0,sourceDay='';
    source.input.addEventListener('change',()=>{sourceChosen=true;sourceNotice.hidden=true;sourceNotice.replaceChildren();fitSource();});
    const pickSource=()=>void loadSource().catch(reportError);
    async function loadSource(){
      const day=dateValue(start.input);
      if(sourceDay===day)return;
      sourceDay=day;const version=++sourceVersion;
      sourceNotice.hidden=true;
      sourceNotice.replaceChildren();
      if(base||sourceChosen)return;
      // A suggestion for earlier dates is not a choice the planner made.
      source.input.value='';
      if(!day)return;
      const current=()=>version===sourceVersion&&day===dateValue(start.input)&&!sourceChosen&&alive(form);
      const result=await readOutcome(async()=>{
        const {previous_workspace_id:id}=await get<{previous_workspace_id:string|null}>(`/api/workspaces?limit=1&copy_starts_on=${day}`);
        if(!id||!current())return null;
        return previous.find(r=>r.id===id)||(await rotaMeta(id)).workspace;
      });
      if(!current())return;
      if(result.status==='unavailable'){
        sourceNotice.hidden=false;
        sourceNotice.append(unavailableNote('the previous rota',result.error,{retry:()=>{sourceDay='';pickSource();},what:'the previous rota',compact:true}));
        return;
      }
      const w=result.data;if(!w)return;
      if(!previous.some(r=>r.id===w.id)){previous.push(w);source.input.append(el('option',{value:w.id},rotaChoice(w).label));}
      source.input.value=w.id;fitSource();
    }
    const people=check('Include assigned people',false);
    const automate=check('Run auto-schedule after setup',false);
    const activeTemplates=all(ctx,'recurring_series').filter(r=>r.active);
    const allTemplates=check('Use all active recurring sessions',true);
    const templates=multi('Recurring sessions',options(activeTemplates));
    // Draft creation freezes the department's inputs: one coherent snapshot by default. A custom scope (controlled
    // sandboxes) waits under Advanced; the server adds what the chosen groups depend on and records what it left out.
    const customScope=check('Custom scope',false);
    const scopeChecks=BASELINE_SOURCES.map(([value,label])=>{const f=check(label,false);f.input.value=value;return f;});
    const scopeCount=el('p',{class:'hint','aria-live':'polite'});
    const scopeGroups=el('fieldset',{class:'multi-field'},el('legend',{},'Baseline groups'),el('div',{class:'check-grid'},...scopeChecks.map(f=>f.wrap)),scopeCount);
    const advanced=el('summary',{},'Advanced');
    const baseline=el('details',{class:'span-2'},advanced,el('div',{class:'switch-group'},customScope.wrap),scopeGroups);
    const syncBaseline=()=>{const custom=customScope.input.checked,n=scopeChecks.filter(f=>f.input.checked).length;
      scopeGroups.hidden=!custom;
      scopeCount.textContent=n?`${plural(n,'group')}, plus what ${n===1?'it depends':'they depend'} on`:'Choose at least one group.';};
    for(const f of [customScope,...scopeChecks])f.input.addEventListener('change',syncBaseline);syncBaseline();
    const updateSetup=()=>{source.input.disabled=setup.input.value!=='previous';source.wrap.hidden=people.wrap.hidden=setup.input.value!=='previous';allTemplates.wrap.hidden=setup.input.value!=='patterns';templates.wrap.hidden=setup.input.value!=='patterns'||allTemplates.input.checked;automate.wrap.hidden=setup.input.value==='empty';};
    setup.input.addEventListener('change',()=>{updateSetup();fitSource();});allTemplates.input.addEventListener('change',updateSetup);updateSetup();
    const templateIds=()=>allTemplates.input.checked?activeTemplates.map(r=>r.id):templates.values();
    for(const w of [name.wrap,urgency.wrap,setup.wrap])w.classList.add('span-2');
    // Dates that touch a published rota: how the draft fits, right under the dates (they stay editable). The primary
    // button repeats the choice ("Create draft from 2 Nov"); "Change the published rota" opens its amendment instead.
    const fit=el('div',{class:'span-2','aria-live':'polite'});let choice:ReturnType<typeof overlapChoice>|null=null,asked='';
    const submit=()=>form.closest('dialog')?.querySelector<HTMLButtonElement>('button[type=submit]');
    // F-N1: with auto-schedule after setup ticked the button says so, so Create never starts a whole-month run unseen.
    const verb=()=>!automate.wrap.hidden&&automate.input.checked?'Create and auto-schedule':'Create draft';
    // Days an archived published rota keeps: Create waits until it is restored or the dates (or the choice) leave them.
    let archived:Row[]=[],waits=false;const held=el('div',{class:'span-2',id:'new-rota-archived-days'});
    const label=()=>{const b=submit(),from=choice?.value()?.starts_on||dateValue(start.input);if(!b)return;
      b.textContent=choice?choice.verb(verb()):verb();
      const taken=choice?.value()?.choice!=='amend'&&archived.some(r=>r.overlap.ends_on>from);
      held.hidden=!taken;if(taken===waits)return;  // only a change: a save on its way keeps its own hold on the button
      waits=b.disabled=taken;if(taken)b.setAttribute('aria-describedby',held.id);else b.removeAttribute('aria-describedby');};
    for(const x of [automate.input,setup.input])x.addEventListener('change',label);
    let dateVersion=0,kept:OverlapValue|null=null;
    const checkDates=()=>void loadDates().catch(reportError);
    checkAgain=()=>{asked='';checkDates();};  // a restored rota is published again: the dates now offer how to fit beside it
    async function loadDates(){
      // Dates not yet whole or in order: an answer still on its way for the earlier dates no longer names this rota.
      const s=dateValue(start.input),e=dateValue(end.input);
      const key=!base&&s&&e&&e>=s?s+'|'+e:'';
      if(key===asked)return;
      asked=key;const version=++dateVersion;
      if(!key){if(choice)kept=choice.kept();choice=null;archived=[];fit.replaceChildren();label();return;}
      // While the check for the new dates runs, the choice on screen stays and can still be changed; the answer then
      // redraws it from what it holds at that moment.
      const result=await readOutcome(()=>get<Overlaps>(`/api/schedule/overlaps?starts_on=${s}&ends_on=${shift(e,1)}`),
        o=>!o.publications.length&&!o.drafts.length&&!o.archived?.length);
      if(version!==dateVersion||!alive(form)||s!==dateValue(start.input)||e!==dateValue(end.input))return;
      const prev=choice?choice.kept():kept;
      fit.replaceChildren();
      if(result.status==='unavailable'){
        kept=prev;choice=null;archived=[];
        fit.append(unavailableNote('the rota overlap check',result.error,{what:'the rota overlap check',
          retry:()=>{asked='';checkDates();},compact:true}));
      }else{
        const o=result.data;
        // Carry forward a takeover date only when the published rota still allows it.
        choice=o.publications.length?overlapChoice(o,ctx.me.organisation.timezone,label,undefined,prev):null;
        kept=null;
        suggest((o as {suggested_name?:string}).suggested_name);
        archived=o.archived||[];
        if(archived.length){held.replaceChildren(archivedHolds(archived,()=>checkAgain()));fit.append(held);}
        if(choice)fit.append(choice.root);
        else if(o.drafts.length)fit.append(note(`Also being planned for these days: ${o.drafts.map(d=>d.name).join(', ')}. You can compare them side by side once this one is created.`,'info'));
      }
      void context?.load();
      fit.append(...gapNotes());label();
    }
    // Days in no rota: next to these dates, or anywhere ahead in the department. One line each, with the dates to use.
    const gapNotes=()=>{
      const a=dateValue(start.input),b=shift(dateValue(end.input),1),now=departmentToday();
      const covered=(x:string,y:string)=>previous.some(r=>r.starts_on<y&&r.ends_on>x);
      const before=previous.filter(r=>r.ends_on<=a).sort((x,y)=>y.ends_on.localeCompare(x.ends_on))[0];
      const after=previous.filter(r=>r.starts_on>=b).sort((x,y)=>x.starts_on.localeCompare(y.starts_on))[0];
      // Never days an archived published rota keeps: a rota for them would be refused (archivedHolds).
      const gaps=withoutDays<{starts_on:string;ends_on:string;suggested_name?:string}>([
        ...(before&&before.ends_on<a&&!covered(before.ends_on,a)?[{starts_on:before.ends_on,ends_on:a}]:[]),
        ...(after&&after.starts_on>b&&!covered(b,after.starts_on)?[{starts_on:b,ends_on:after.starts_on}]:[]),
        ...list.coverage_gaps.filter(g=>g.ends_on>now&&!(g.starts_on<b&&g.ends_on>a))],list.archived_days||[]);
      const notes=nearestGaps(gaps.filter((g,i)=>gaps.findIndex(x=>x.starts_on===g.starts_on&&x.ends_on===g.ends_on)===i),a,b).map(g=>{
        const n=note(`${dates(g.starts_on,g.ends_on)} ${Date.parse(g.ends_on)-Date.parse(g.starts_on)>864e5?'are':'is'} in no rota. `,'warning');
        n.append(button('Use these dates',()=>{setDateValue(start.input,g.starts_on);setDateValue(end.input,lastIncludedDate(g.ends_on));suggest(g.suggested_name);
          for(const f of [start,end])f.input.dispatchEvent(new Event('change'));},'link-button'));
        return n;});
      // The nearest stay in view; the rest fold into one quiet line, never a wall of warnings.
      return notes.length>GAPS_SHOWN?[...notes.slice(0,GAPS_SHOWN),el('details',{},el('summary',{},`${notes.length-GAPS_SHOWN} more in no rota`),...notes.slice(GAPS_SHOWN))]:notes;
    };
    for(const f of [start,end])for(const event of ['input','change'])f.input.addEventListener(event,checkDates);
    start.input.addEventListener('change',()=>{if(sourceChosen)fitSource();else pickSource();});
    start.input.addEventListener('input',pickSource);
    queueMicrotask(()=>{checkDates();pickSource();});
    form.append(name.wrap,dateRange('Dates',start,end),fit);if(base)form.append(urgency.wrap,urgentReason.wrap);
    else form.append(setup.wrap,sourceNotice,source.wrap,people.wrap,allTemplates.wrap,templates.wrap,automate.wrap,context!.wrap);
    form.append(baseline);
    // "Use all" with none active is an empty rota, never a choice to make; only a hand-picked empty list asks for one.
    return async()=>{if(!base&&setup.input.value==='patterns'&&!allTemplates.input.checked&&!templates.values().length)throw new Error('Choose at least one recurring session.');
      if(context?.input.disabled&&context.input.value)await context.loaded(form);
      const fits=choice?.value();
      if(fits?.choice==='amend'){const p=(await get<{publications:Row[]}>('/api/publications')).publications.find(x=>x.id===fits.publication_id);if(p){form.closest('dialog')?.remove();return workspaceForm(ctx,p);}}
      const custom=customScope.input.checked,sources=scopeChecks.filter(f=>f.input.checked).map(f=>f.input.value);
      if(custom&&!sources.length){baseline.open=true;throw new Error('Choose at least one baseline group.');}
      const urgent=Boolean(base&&urgency.input.value==='urgent');const result=await command('workspace.create',{name:name.input.value,starts_on:fits?fits.starts_on:dateValue(start.input),
        ...(fits?.choice==='replace_from'?{replaces_publication_id:fits.publication_id}:{}),ends_on:base?base.ends_on:shift(dateValue(end.input),1),base_publication_id:base?.id||null,context_draft_id:context?.input.value||null,urgency:urgent?'urgent':'routine',urgency_reason:urgent?urgentReason.input.value:'',baseline:custom?{mode:'custom',sources}:{mode:'department'},source_workspace_id:!base&&setup.input.value==='previous'?source.input.value:null,source_revision:!base&&setup.input.value==='previous'?previous.find(r=>r.id===source.input.value)?.revision:null,copy_people:people.input.checked,series_ids:!base&&setup.input.value==='patterns'?templateIds():[],generate_assignments:!base&&setup.input.value!=='empty'&&automate.input.checked});
      if(!base&&setup.input.value!=='empty'&&automate.input.checked)window.dispatchEvent(new CustomEvent('rota-auto-schedule',{detail:{workspace:result.workspace.id}}));
      ctx.setWorkspace(result.workspace.id);ctx.navigate('schedule');notifyAdded(ctx,base?'Amendment draft saved. Nothing published.':['Draft saved',result.setup?.created?plural(result.setup.created,'session')+' created':!base&&setup.input.value==='previous'&&!result.setup?.skipped?'0 sessions copied (the previous rota has none)':'',result.setup?.skipped?plural(result.setup.skipped,'date')+' skipped':'',result.template_skipped?.length?plural(result.template_skipped.length,'template place')+' left open (on leave, away or already booked)':''].filter(Boolean).join(' · ')+'. Nothing published.',result.left_out);await ctx.refresh();};
  },'Create draft',e=>restoreRefused(e,()=>checkAgain()));
}

/** Session editor tabs: Session (the form), Suggested staff, Checks and History. Only the form saves. */
function sessionTabs(ctx:Context,data:WorkspaceData,shift:Row,form:HTMLFormElement,add:(personId:string)=>void){
  const zone=ctx.me.organisation.timezone,w=data.workspace;
  const findings=((w.validation?.findings||[]) as unknown as Row[]).filter(f=>f.shift_id===shift.id);
  const tabs:[string,string][]=[['session','Session'],['staff','Suggested staff'],['checks',`Checks${findings.length?' · '+findings.length:''}`],['history','History']];
  const bar=el('div',{class:'span-2 sheet-tabs',role:'tablist','aria-label':'Session editor'});
  const prefix='session-editor-'+shift.id;
  const panels:Record<string,HTMLElement>=Object.fromEntries(tabs.map(([id])=>[id,el('div',{id:prefix+'-panel-'+id,class:id==='session'?'span-2 form-grid':'span-2 sheet-panel',role:'tabpanel','aria-labelledby':prefix+'-tab-'+id})]));
  const footer=form.querySelector('.form-footer'),error=footer?.previousElementSibling;
  for(const child of [...form.children])if(child!==footer&&child!==error)panels.session.append(child);
  const loaded=new Set<string>();
  const show=(id:string)=>{
    bar.querySelectorAll('[role=tab]').forEach(t=>t.setAttribute('aria-selected',String((t as HTMLElement).dataset.tab===id)));
    for(const [key,panel] of Object.entries(panels))panel.hidden=key!==id;
    if(!loaded.has(id)){loaded.add(id);if(id==='staff')loadStaff();if(id==='checks')loadChecks();if(id==='history')loadHistory();}
  };
  for(const [id,label] of tabs){const t=el('button',{id:prefix+'-tab-'+id,type:'button',role:'tab','data-tab':id,'aria-controls':prefix+'-panel-'+id,'aria-selected':String(id==='session')},label);t.addEventListener('click',()=>show(id));bar.append(t);}
  form.prepend(bar);for(const [id,panel] of Object.entries(panels)){panel.hidden=id!=='session';form.insertBefore(panel,error||footer);}
  function loadStaff(){
    const box=panels.staff;box.replaceChildren(working('Checking everyone against every active rule…'));
    if(w.status!=='draft'||shift.locked||shift.cancelled){box.replaceChildren(note('Suggestions are available for open, unlocked sessions in a draft.'));return;}
    fillOptions({workspace_id:w.id,shift_id:shift.id,expected_revision:w.revision}).then(result=>{
      const best=result.candidates.filter((c:Row)=>c.status!=='blocked').slice(0,10);
      box.replaceChildren(helpHeading(el('h3',{},'Best matches'),'Everyone is checked against every active rule. Best fit first: no new issues, then fewest hours this week.'),el('p',{class:'hint'},'Nothing changes until you save.'),
        ...(best.length?best.map((c:Row)=>{const b=button('Add',()=>{add(c.person_id);show('session');},c.status==='ok'?'primary small':'secondary small');
          const target=48,h=Number(c.week_hours)||0,bar=el('span',{class:'hours-bar','aria-label':`${h} of ${target} hours this week`},el('span',{}));(bar.firstChild as HTMLElement).style.setProperty('width',Math.min(100,Math.round(h/target*100))+'%');
          return el('div',{class:'wk-cand '+(c.status==='ok'?'ok':'warn')},el('div',{class:'wk-cand-top'},el('strong',{},c.display_name),b),
            el('div',{class:'cand-hours'},bar,el('small',{},`${h} h this week · ${c.rota_hours} h this rota${c.rest_before_hours!=null?` · rested ${Math.round(c.rest_before_hours)} h`:''}${c.can_lead?' · can lead':''}`)),
            c.status==='warn'?el('p',{class:'wk-why'},...warningLines(c,String(c.display_name),r=>el('span',{},'! '+r.text))):'');}):[note('Nobody else passes every rule for this session. Open the session’s fill panel on the schedule to see who is blocked and why.','warning')]));
    }).catch(e=>box.replaceChildren(note((e as Error).message,'error',e)));
  }
  function loadChecks(){
    const box=panels.checks,name=(id:string)=>fullNameOf(ctx.catalogues.people.find(p=>p.id===id));
    box.replaceChildren(el('h3',{},'Rota check for this session'),findings.length?issueList(findings.map(f=>findingIssue(f,f.person_id?name(f.person_id):'Whole session'))):note(w.validation?'No issues on this session at the last check.':'Not checked yet.',w.validation?'success':'info'),
      el('h3',{},'Rules applied'),skeleton('lines','Loading the rules applied…'));
    get<Row>(`/api/workspaces/${w.id}/shifts/${shift.id}/rules`).then(r=>{
      box.lastElementChild!.replaceWith(el('div',{},...r.people.map((person:Row)=>el('div',{class:'rules-person'},el('strong',{},name(person.person_id)),
        el('ul',{class:'rule-list'},...person.rules.map((x:Row)=>el('li',{class:'rule-row '+x.status},el('span',{class:'rule-icon','aria-hidden':'true'},x.status==='passes'?'✓':x.status==='unchecked'?'–':'!'),el('span',{class:'rule-text'},x.name,x.messages.length?el('small',{},x.messages.join(' · ')):null))))))));
    }).catch(e=>box.lastElementChild!.replaceWith(note((e as Error).message,'error',e)));
  }
  function loadHistory(){
    panels.history.replaceChildren(el('h3',{},'History'),sessionChanges(ctx,w.id,shift.id));
  }
}
/** Full and compact reads expose planning_groups.unrestricted for both session definitions and the earlier-draft link. */
type EditAuthority=Partial<Pick<WorkspaceCompactDetail,'workspace'|'can_change_fixed'>>;
export const unrestrictedEdits=(data:EditAuthority|null|undefined)=>data?.can_change_fixed;
export const sessionsHeld=(data:WorkspaceData|null|undefined)=>unrestrictedEdits(data)===false;
/** D-074: a form's Clinics field is required exactly when the server requires it (needsClinic), so it never reads "(optional)"
 *  for a staffed duty and Save stops at the field; the cue follows the duty type. A tick list has no required state: its
 *  first box carries the message. `missing`: the line that says no clinics exist yet. */
function requireClinic(ctx:Context,services:{wrap:HTMLElement;values:()=>string[]},typ:{input:HTMLSelectElement},missing:HTMLElement|null){
  const check=()=>{const need=needsClinic(lookup(ctx,'assignment_types',typ.input.value));
    if(missing)missing.hidden=!need;
    const holder=services.wrap.querySelector<HTMLSelectElement|HTMLInputElement>('select[data-native],input[type=checkbox]');if(!holder)return;
    const was=holder.required;if(holder instanceof HTMLSelectElement)holder.required=need;
    holder.setCustomValidity(need&&!services.values().length?'Choose at least one clinic':'');
    syncProblem(holder);
    const form=services.wrap.closest('form');if(form&&was!==holder.required)markFields(form);};
  services.wrap.addEventListener('change',check);typ.input.addEventListener('change',check);check();
}
/** `like` starts a new session from an existing one (same duty, place, services and times) on `day`. Every Add session
 *  comes here: on a rota whose sessions are held (sessionsHeld) it says why instead of opening a form the server refuses. */
/** `typed`: the values to go on with after the session changed (duty_choice.ts), `shift` being the session as saved now. */
export function shiftForm(ctx:Context,data:WorkspaceData,shift?:Row,like?:{shift?:Row;day?:string},typed?:Row){
  if(!shift&&sessionsHeld(data)){notify(onlyRotaCoordinator('add'),'info');return;}
  const ws=data.workspace;
  let dispose:()=>void;
  dockPanel({key:'session-edit',onClose:()=>dispose?.(),rota:ws.id,width:620,mark:shift&&rowMark(shift.id),title:shift?'Edit session and participants':'Add session',build:d=>formInto(d.body,d.close,d.tryClose,form=>{
    const base=typed||shift||like?.shift,filled=typed||shift,zone=ctx.me.organisation.timezone,day=like?.day||ws.starts_on;
    // A template keeps its clock times and day offset, moved to the chosen day.
    const moved=(value:string)=>{const local=toLocal(value,zone);if(shift||!like?.day)return local;const shiftBy=(Date.parse(local.slice(0,10))-Date.parse(toLocal(like.shift!.start,zone).slice(0,10)));return new Date(Date.parse(day)+shiftBy).toISOString().slice(0,10)+local.slice(10);};
    const typ=select('Duty type',options(all(ctx,'assignment_types')),base?.assignment_type_id||'');
    const location=select('Location',options(all(ctx,'locations')),base?.location_id||'');
    // A staffed duty needs a service (the server says so too): with only one service it is chosen already, otherwise
    // the form asks before anything is calculated or saved.
    const serviceChoices=options(all(ctx,'services'));
    // The shared multi-choice field (dom.ts multi: ticks for a short list, the multi-select once it is long).
    const services=multi('Clinics',serviceChoices,base?.service_ids||(serviceChoices.length===1?[serviceChoices[0].value]:[]));
    const missingServices=missingSetup(ctx,'services','Staffed duties need a service.');
    if(missingServices)services.wrap.append(missingServices);
    requireClinic(ctx,services,typ,missingServices);
    const typeTiming=()=>lookup(ctx,'assignment_types',typ.input.value)?.definition?.default_timing;
    const initialTimes=base?{start:moved(base.start),end:moved(base.end)}:defaultSessionTiming(day,typeTiming())||{start:`${day}T08:00`,end:`${day}T12:00`};
    const savedDay=shift?toLocal(shift.start,zone).slice(0,10):initialTimes.start.slice(0,10);
    const start=field('Session start','datetime-local',initialTimes.start,{required:true,step:60,zone});
    const end=field('Session end','datetime-local',initialTimes.end,{required:true,step:60,zone});
    // Each finished people list, a retry included, checks the draft again (participants-changed).
    const people=peoplePickerScope(ws.id,on=>peopleChoices(ctx,undefined,on),shift?.id,
      ()=>{if(!form.isConnected)return;
        form.dispatchEvent(new CustomEvent('participants-changed',{detail:{listSettled:true}}));
        if(!people.failed())nowLoaded(form);});
    let customTiming=Boolean(base),lastStart=dateValue(start.input),shiftingEnd=false;
    // Exact instants, with a choice on clock-change days; the end must come after the start, said on the end field.
    const times=clockRange(start,end,shift&&{start:shift.start,end:shift.end},!!shift&&sessionsHeld(data));
    const customBox=el('div',{class:'span-2'});let attrs=()=>({} as Record<string,unknown>);
    function renderAttrs(){const type=lookup(ctx,'assignment_types',typ.input.value);const controls=attributesForm(type?.definition?.fields||[],filled?.attributes||{});customBox.replaceChildren(controls.wrap);attrs=controls.read;}
    const useDefaultTiming=()=>{
      const range=defaultSessionTiming(dayOf(start.input)||day,typeTiming());if(!range)return false;
      shiftingEnd=true;
      try{
        setDateValue(start.input,range.start);setDateValue(end.input,range.end);
        lastStart=dateValue(start.input);
        start.input.dispatchEvent(new Event('change',{bubbles:true}));end.input.dispatchEvent(new Event('change',{bubbles:true}));
      }finally{shiftingEnd=false;}
      return true;
    };
    const timingButton=button('Use default timing',()=>{if(useDefaultTiming()){customTiming=false;syncTiming();}},'link-button');
    // The duty type's default timing is a quiet fact while the times follow it; "Use default timing" only once they differ.
    const timingFact=el('small',{class:'muted'},'Default timing applied'),timing=el('div',{class:'span-2 session-timing'},timingFact,timingButton);
    function syncTiming(){
      const t=typeTiming();
      timing.hidden=!t;
      const applied=Boolean(t&&matchesDefaultTiming(dateValue(start.input),dateValue(end.input),t));
      timingFact.hidden=!applied;
      timingButton.hidden=applied;
    }
    // Moving Session start to another day shifts Session end so the duty duration stays intact.
    start.input.addEventListener('change',()=>{
      const prevStart=lastStart,now=dateValue(start.input),curEnd=dateValue(end.input);
      const shifted=shiftedSessionEnd(prevStart,now,curEnd,defaultTimingMinutes(typeTiming()));
      if(localDateTimeMs(now)!==null)lastStart=now;
      if(shifted&&shifted!==curEnd){
        shiftingEnd=true;
        try{setDateValue(end.input,shifted);end.input.dispatchEvent(new Event('change',{bubbles:true}));}finally{shiftingEnd=false;}
      }
      if(!shiftingEnd&&localDateTimeMs(prevStart)!==null&&localDateTimeMs(now)!==null&&prevStart.slice(11)!==now.slice(11))customTiming=true;
      syncTiming();
    });
    end.input.addEventListener('input',()=>{if(!shiftingEnd)customTiming=true;syncTiming();});
    end.input.addEventListener('change',()=>{if(!shiftingEnd)customTiming=true;syncTiming();});
    start.input.addEventListener('input',syncTiming);
    typ.input.addEventListener('change',()=>{renderAttrs();if(!customTiming)useDefaultTiming();syncTiming();});renderAttrs();syncTiming();
    // Nothing to choose from yet (a new department): said under the field and inside the picker, with where it is set up.
    attachEmptySetup(ctx,typ,'assignment_types');attachEmptySetup(ctx,location,'locations');
    // Duty type, clinic, place, then when (SR-12).
    form.append(typ.wrap,services.wrap,location.wrap,start.wrap,end.wrap,timing,customBox);
    // Held (sessionsHeld): what defines the session (guard_changes compares all of it: duty type, clinics, place, times,
    // its fields) stays in place, disabled, and says why; who works it stays editable.
    if(shift&&sessionsHeld(data)){const why=el('p',{class:'hint sessions-held span-2',id:'session-define-held'},onlyRotaCoordinator('define'));typ.wrap.before(why);
      for(const wrap of [typ.wrap,services.wrap,location.wrap,start.wrap,end.wrap,timing,customBox])
        for(const c of wrap.querySelectorAll<HTMLInputElement>('input,select,textarea,button')){c.disabled=true;c.setAttribute('aria-describedby','session-define-held');}}
    const participantBody=el('div',{class:'span-2'});
    const rows:{node:HTMLElement;matchesSeat:(seats:MatchesSeat)=>boolean;ended:()=>(()=>string)|undefined;person:()=>string;name:()=>string|undefined;replaced:()=>boolean;remove:()=>void;
      inspect:HTMLButtonElement;likely:()=>boolean;supervisor:ReturnType<typeof supervisorChoice>;read:(range:{start:string;end:string})=>ParticipantInput;cut:()=>Promise<string|null>}[]=[];
    const supervisorName=(id:string)=>rows.find(r=>r.person()===id)?.name();
    const ordinary=()=>unsupervised(ctx,typ.input.value,shift);
    const known=new Set(data.shifts.map(s=>String(s.id)));
    // As typed, times that are not complete yet included: nothing is judged here.
    const asTyped=async()=>{
      const at=await times().catch(()=>({start:'',end:''})),mine={...shift,...shiftAt(at)} as unknown as Row;
      mine.participants=(mine.participants as Row[]).filter(p=>p.person_id);return mine;
    };
    const reads=supervisorReads(form,ctx,ws,shift?'edit':'add',()=>!ordinary()&&(reads.unconfigured()||rows.some(row=>row.supervisor.available())),ordinary,{
      opened:()=>shift?[shift]:[],
      ask:shift?(now,workspace)=>void (async()=>{
        // The question goes in above the form, or the form opens again: never from under a button that is held down.
        await new Promise<void>(done=>whenPressEnds(form,done));
        const mine=await asTyped();
        if(!form.isConnected)return;
        const go=(session?:Row)=>{d.clean();shiftForm(ctx,{...data,workspace:{...ws,...workspace} as WorkspaceData['workspace'],
          shifts:data.shifts.map(s=>s.id===now.id?{...s,...now}:s)},now,undefined,session);};
        const {differences,kept}=compareSessions(ctx,shift,mine,now);
        // Somebody who types is left where they are: no redraw, no move of the focus.
        const typing=form.contains(document.activeElement)&&!!document.activeElement?.matches('input,select,textarea,[contenteditable=true]');
        if(!typing&&!kept.length&&!differences.some(x=>x.both)){go();notify('This session changed meanwhile. You see it as it is now.','info');return;}
        const box=choiceBox(ctx,shift,mine,now,go);
        const top=()=>{box.scrollIntoView({block:'nearest'});box.querySelector('h3')?.focus({preventScroll:true});};
        form.prepend(box);if(!typing){top();return;}
        announce('This session changed. Nothing of yours is saved yet.');
        const view=box.closest('.dock-body')?.getBoundingClientRect(),at=box.getBoundingClientRect();
        if(view&&at.bottom<=view.top)notify('This session changed. Choose at the top of the form what to keep.','warning',{label:'Show',run:top});
      })():undefined,
      adds:shift?undefined:()=>{
        const from=dateValue(start.input),to=dateValue(end.input),type=typ.input.value,place=location.input.value;
        return !from||!to||!type||!place?null:{from,to,same:s=>!known.has(String(s.id))&&s.assignment_type_id===type&&s.location_id===place&&toLocal(s.start,zone)===from&&toLocal(s.end,zone)===to};
      }});
    dispose=reads.dispose;
    let inspecting:ReturnType<typeof supervisorChoice>|undefined,picked=false;
    const shiftAt=(range:{start:string;end:string})=>({...range,assignment_type_id:typ.input.value,location_id:location.input.value,
      service_ids:services.values(),attributes:attrs(),participants:rows.map(row=>row.read(range))});
    const shiftValues=async()=>shiftAt(await times());
    const leadGroup='team-lead-'+Math.random().toString(36).slice(2);
    const noLead=el('input',{type:'radio',name:leadGroup,value:'',checked:!(filled?.participants||[]).some((p:Row)=>p.team_lead)}) as HTMLInputElement;
    const leadSyncs:(()=>void)[]=[],leadInputs:HTMLInputElement[]=[];
    const noLeadWrap=el('label',{class:'checkbox span-2'},noLead,el('span',{class:'check-text'},el('span',{},'No team lead'),el('span',{class:'hint'},'Or choose “Team lead” on one person below.')));
    const manyHint=el('p',{class:'hint span-2'});
    // One lead: a radio per person plus "No team lead". A duty type allowing more: a checkbox per person, up to its most.
    // Keep the last confirmed control layout for this duty type while checking who may lead at the current times.
    // Before the first result, use the type's legacy setting. The save still checks the current eligibility.
    let leadNow:LeadState|null=null,leadAsk=0;
    let previousNeed:{type:string;need:ReturnType<typeof leadNeed>}|undefined;
    const askLead=async()=>{const n=++leadAsk;
      const sVal=dateValue(start.input),eVal=dateValue(end.input);
      // An empty Add can follow Undo. Once a participant can be chosen to lead, the whole proposal is pinned.
      if(!rows.some(row=>row.person())||!typ.input.value||!location.input.value||!sVal||!eVal||form.isConnected&&!reads.valid()){
        leadNow=null;syncLeads();return;
      }
      leadNow={state:'pending'};syncLeads();
      try{
        if(!shift)reads.pin();
        const revision=reads.revision(),duty=await shiftValues();if(n!==leadAsk||!reads.valid())return;
        const parts=duty.participants.filter(p=>p.person_id).map(p=>({...p,team_lead:false}));
        const c=await leadContext(ws.id,revision,{shift:{...duty,participants:parts},shift_id:shift?.id??null,
          person_ids:[...new Set(parts.map(p=>String(p.person_id)))]});
        if(n===leadAsk&&reads.valid()){
          leadNow=leadState(c,revision);
          if(leadNow.state==='ready')previousNeed={type:duty.assignment_type_id,need:leadNeed(leadNow.context)};
          syncLeads();
        }}
      catch(e){if(n===leadAsk){leadNow={state:'failed',error:e as Error};syncLeads();}}};
    const syncLeads=()=>{
      const type=typ.input.value,typeLead=lookup(ctx,'assignment_types',type)?.definition?.lead;
      const need=previousNeed?.type===type?previousNeed.need:null;
      const lead=need?need.enabled&&{maximum:need.maximum}:typeLead,most=lead?lead.maximum??Infinity:1;
      // Changing checked inputs to same-name radios would silently drop selections. Keep them independently removable.
      const selected=leadInputs.filter(i=>i.checked).length,many=most>1||selected>1;
      noLead.checked=!many&&!selected;
      noLeadWrap.hidden=many||(!lead&&!selected);manyHint.hidden=!many||!lead;
      for(const i of leadInputs){
        i.type=many?'checkbox':'radio';
        i.closest('label')!.hidden=!lead&&!i.checked;
      }
      manyHint.textContent=`Choose “Team lead” on ${most===Infinity?'any number of people':`up to ${plural(most,'person','people')}`} below.`;
      noLead.disabled=form.isConnected&&!reads.valid();
      leadSyncs.forEach(f=>f());
      if(many&&selected>=most)leadInputs.forEach(i=>{if(!i.checked)i.disabled=true;});
    };
    form.addEventListener('supervisors-stale',()=>{
      if(!reads.valid()){leadAsk++;leadNow=null;previousNeed=undefined;syncLeads();}
      else if(reads.refreshing()){leadAsk++;leadNow=null;syncLeads();}
    });
    // Another session of the rota does not change who may lead this one. After news alone it is asked again with the next check.
    let leadDue=false;
    form.addEventListener('credentials-changed',()=>{leadDue=reads.byNews();if(!leadDue)void askLead();});
    form.addEventListener('impact-calculated',()=>{if(leadDue){leadDue=false;void askLead();}});
    // A removed button is already detached by the time its click reaches the panel guard.
    const rowsChanged=()=>{
      if(!form.isConnected)return;
      form.dispatchEvent(new Event('participants-changed'));
      form.dispatchEvent(new Event('change',{bubbles:true}));
    };
    function addParticipant(prior?:Row){
      // The row's own attendance as the server holds it; kept while this row is the same person (keptAttendance).
      const own=prior&&shift?{person:String(prior.person_id),times:{start:String(prior.start),end:String(prior.end),segments:((prior.segments||[]) as Row[]).map(x=>({start:String(x.start),end:String(x.end)}))},was:{start:String(shift.start),end:String(shift.end)}}:null;
      const saved=(id:string|undefined)=>prior?.id&&id?{value:id,label:fullNameOf(lookup(ctx,'people',id))}:undefined;
      const person=people.picker('Participant',{value:prior?.person_id||'',saved:saved(prior?.person_id)});
      const participation=select('Participation role',[{value:'staff',label:'Staff member'},{value:'trainee',label:'Trainee'},{value:'supervisor',label:'Supervisor · verified capability required'}],prior?.participation||'staff');
      const overtime=check('Overtime',prior?prior.overtime||false:Boolean(lookup(ctx,'assignment_types',typ.input.value)?.definition?.extra_cover)),fixed=check('Keep assigned',prior?.fixed||false);
      // Two ideas named side by side (SR-15): Keep assigned holds this person; Lock (on the session) holds all of it.
      fixed.wrap.dataset.tip='Auto-schedule keeps this person here. Lock the session to keep everyone.';
      const supervisor=people.picker('Named supervisor',{value:prior?.supervisor_person_id||'',
        saved:saved(prior?.supervisor_person_id),savedActive:()=>person.input.value===prior?.person_id,required:false});
      const leadInput=el('input',{type:'checkbox',name:leadGroup,checked:Boolean(prior?.team_lead)}) as HTMLInputElement,leadWhy=el('span',{class:'hint'});
      const lead={wrap:el('label',{class:'checkbox'},leadInput,el('span',{class:'check-text'},el('span',{},'Team lead'),leadWhy)),input:leadInput};
      const syncLead=()=>{
        if(noLead.disabled){leadInput.disabled=true;leadWhy.textContent='';return;}
        const pid=person.input.value,st=leadNow,local=()=>leadBlock(ctx,typ.input.value,pid,dateValue(start.input).slice(0,10));
        const me=st?.state==='ready'?st.context.people.find(x=>x.person_id===pid):undefined;
        const block=!pid?'Choose a participant first.':st?.state==='ready'?(me&&!me.can_lead?leadFailureText(me.failures):''):!st?local():st.state==='failed'?local():'';
        leadWhy.textContent=block||(!st?'':st.state==='pending'?'Checking who may lead…':st.state==='stale'?'The rota changed · saving checks who may lead':st.state==='failed'?'Couldn’t check who may lead · saving checks it':me?'':'Not checked yet');
        leadInput.disabled=Boolean(block)&&!leadInput.checked;};
      person.input.addEventListener('change',syncLeads);leadInput.addEventListener('change',syncLeads);leadSyncs.push(syncLead);leadInputs.push(leadInput);syncLeads();
      // The inline switches name their person for screen readers; a named supervisor matters for trainees (or one already set).
      let linkOwner=person.input.value;
      const replaced=()=>!!supervisor.input.value&&linkOwner!==person.input.value;
      for(const event of ['input','change'])supervisor.input.addEventListener(event,()=>{linkOwner=person.input.value;});
      const syncRow=()=>{
        const who=person.input.value?person.input.selectedOptions[0]?.textContent||'':'this participant';
        overtime.input.setAttribute('aria-label',`Overtime — ${who}`);fixed.input.setAttribute('aria-label',`Keep assigned — ${who}`);
        supervisor.wrap.hidden=participation.input.value!=='trainee'&&!supervisor.input.value;
      };
      person.input.addEventListener('change',syncRow);participation.input.addEventListener('change',syncRow);supervisor.input.addEventListener('change',syncRow);syncRow();
      const inspect=button('Check supervisors',()=>{
        if(!decision.canReuse()){
          form.dispatchEvent(new Event('supervisor-inspected'));
          reads.clear();
          inspecting=decision;
          refreshSupervisors();
        }
        void decision.inspect(inspect);
      },'secondary small');
      // Suspend the ordinary picker too while the account is unverified. Its value survives the mask.
      const matchesSeat=(seats:MatchesSeat)=>!!prior?.id&&!!supervisor.input.value&&seats(prior.id,person.input.value);
      const suspend=(event:Event)=>{
        const seats=(event as CustomEvent<MatchesSeat|undefined>).detail;
        if(!ordinary()||!reads.valid()||seats&&matchesSeat(seats))supervisor.control(true);
      };
      form.addEventListener('supervisors-stale',suspend);
      const decision=supervisorChoice(form,ctx,supervisor,reads,refused=>{
        // Unconfigured duties retain the dated people picker, including shared people already linked on this session.
        // For a configured duty even a Staff member may be a trainee on part of the shift.
        const legacy=reads.unconfigured();
        supervisor.control(!legacy||replaced()||refused);
        if(legacy){syncRow();return false;}
        if(!person.input.value||!typ.input.value){
          supervisor.wrap.hidden=true;
          supervisor.input.disabled=true;
          return false;
        }
        return true;
      },async()=>{
        if(!previewReady())return null;
        const duty=await shiftValues();
        return {workspace_id:ws.id,expected_revision:reads.revision(),trainee_person_id:person.input.value,
          ...(shift?{shift_id:shift.id}:{}),shift:duty};
      },supervisor.closePicker,who=>relationshipForm(ctx,'grant',who,reads.granted),supervisorName,
        // An unrelated edit keeps a saved link, even when its other seat was removed. A new day,
        // duty, trainee or supervisor needs its own decision. The server checks every retained link.
        ()=>{const kept=(shift?.participants as Row[]|undefined)?.find(p=>p.person_id===person.input.value);
          return !!kept&&person.input.value===prior?.person_id&&supervisor.input.value===kept.supervisor_person_id
            &&typ.input.value===shift?.assignment_type_id&&dayOf(start.input)===savedDay;},replaced,
        matchesSeat);
      // A role or link change directs the next read. Only the service decides who qualifies by rank or role.
      const inspectHere=()=>{inspecting=decision;picked=true;};
      for(const field of [person,participation,supervisor]){
        field.input.addEventListener('input',inspectHere);
        field.input.addEventListener('change',inspectHere);
      }
      const likely=()=>!!supervisor.input.value||participation.input.value==='trainee';
      const flags=el('div',{class:'check-grid span-2'},overtime.wrap,fixed.wrap,inspect);
      const node=el('div',{class:'nested-card'},el('div',{class:'form-grid'},person.wrap,participation.wrap,lead.wrap,supervisor.wrap,flags));
      const remove=()=>{rows.splice(rows.indexOf(row),1);leadSyncs.splice(leadSyncs.indexOf(syncLead),1);leadInputs.splice(leadInputs.indexOf(leadInput),1);form.removeEventListener('supervisors-stale',suspend);person.dispose();decision.dispose();supervisor.dispose();node.remove();syncLeads();rowsChanged();};
      const row={node,likely,replaced,matchesSeat,ended:supervisor.ended,person:()=>person.input.value,name:()=>person.input.selectedOptions[0]?.textContent||undefined,inspect,supervisor:decision,
        remove,read:(range:{start:string;end:string})=>({person_id:person.input.value,participation:participation.input.value as ParticipantInput['participation'],
        supervisor_person_id:replaced()?null:supervisor.input.value||null,team_lead:lead.input.checked,overtime:overtime.input.checked,fixed:fixed.input.checked,
        // The times and segments only: `cut` is the form's own warning, never sent (the server refuses extra fields).
        ...(({cut:_cut,...times})=>times)(attendance(range))}),
        // Null while this row keeps all its attendance; else the person whose partial attendance the new times cut.
        cut:async()=>own&&person.input.value===own.person&&attendance(await times()).cut?person.input.selectedOptions[0]?.textContent||'':null};rows.push(row);
      function attendance({start:s0,end:e0}:{start:string;end:string}){
        if(!own||person.input.value!==own.person)return {start:s0,end:e0,segments:[] as Attendance['segments'],cut:false};
        return keptAttendance(own.times,own.was,s0,e0);}
      flags.append(button('Remove participant',remove,'ghost'));participantBody.append(node);
      rowsChanged();
    }
    (filled?.participants||[]).forEach(addParticipant);
    // Said only when the session's new times cut someone's partial attendance or presence segments, naming them,
    // before saving; an edit that leaves the times alone keeps everyone's attendance as it is (keptAttendance).
    const cutNote=el('p',{class:'hint','aria-live':'polite'});cutNote.hidden=true;form.append(cutNote);
    // `cutSaid`: whom the note names now. A failed check says so and names nobody, so Save asks again (cutsToldBefore).
    let cutAsk=0,cutSaid='';
    const sayCut=(text:string,names='')=>{cutSaid=names;cutNote.hidden=!text;if(cutNote.textContent!==text)cutNote.textContent=text;};
    const cutNames=async()=>(await Promise.all(rows.map(r=>r.cut()))).filter((x):x is string=>x!==null).join(', ');
    const cutWords=(names:string)=>names&&`The new times cut the partial attendance of ${names}: the parts outside the new times are removed when you save.`;
    const syncCut=async()=>{const n=++cutAsk;if(!shift||!dateValue(start.input)||!dateValue(end.input)){sayCut('');return;}
      try{const names=await cutNames();if(n===cutAsk)sayCut(cutWords(names),names);}
      catch{if(n===cutAsk)sayCut('Couldn’t check whether the new times cut somebody’s partial attendance. It is checked again when you save.');}};
    /** Nobody's part goes with a save before the note named them. `told`: whom it named as Save was pressed; named only
     *  since, nobody could read it, and the next press saves. */
    const cutsToldBefore=async(told:string)=>{if(!shift)return;const n=++cutAsk,names=await cutNames();
      if(n!==cutAsk)throw new Error('The session changed. Check the participants again.');
      sayCut(cutWords(names),names);
      if(names&&names!==told)throw new Error(`${cutWords(names)} Press Save again to do that.`);};
    for(const f of [start,end])f.input.addEventListener('change',()=>void syncCut());form.addEventListener('participants-changed',()=>void syncCut());
    typ.input.addEventListener('change',syncLeads);start.input.addEventListener('change',syncLeads);syncLeads();
    // Asked again when anything it depends on changes (the answer is cached per draft revision and form state).
    form.addEventListener('change',e=>{if(!(e.target as Element).matches?.(`input[name="${leadGroup}"]`))void askLead();});form.addEventListener('participants-changed',()=>void askLead());void askLead();
    // Inputs hold organisation wall-clock time; read as UTC so formatting shows exactly that clock time.
    const wholeDuty=el('p',{}),at=(v:string)=>`${formatDate(v+':00Z','UTC')}, ${formatTime(v+':00Z','UTC')}`;
    const syncWhole=()=>{const a=dateValue(start.input),b=dateValue(end.input);wholeDuty.textContent=a&&b?`Whole session for everyone · ${at(a)} – ${a.slice(0,10)===b.slice(0,10)?formatTime(b+':00Z','UTC'):at(b)}`:'';};
    start.input.addEventListener('change',syncWhole);end.input.addEventListener('change',syncWhole);syncWhole();
    form.append(el('section',{class:'form-section'},el('h3',{},'People and planned presence'),wholeDuty,el('div',{class:'form-grid'},
      noLeadWrap,manyHint,people.status,participantBody,button('Add participant',()=>addParticipant(),'secondary'))));
    const sessionDay=()=>{const on=dateValue(start.input).slice(0,10);return on>=ws.starts_on&&on<ws.ends_on?on:undefined;};
    const loadPeople=()=>void people.load(sessionDay());
    start.input.addEventListener('change',loadPeople);
    loadPeople();
    const previewReady=()=>{const a=dateValue(start.input),b=dateValue(end.input);return Boolean(typ.input.value&&location.input.value&&a&&b
      &&(!needsClinic(lookup(ctx,'assignment_types',typ.input.value))||services.values().length>0)
      &&(!rows.length||(people.ready(sessionDay())&&rows.every(row=>row.person()))));};
    // The choice between repeated clock times.
    const clockPicks=()=>[start,end].map(f=>Array.from(f.wrap.querySelectorAll<HTMLInputElement>('input[type=hidden]'),i=>i.value));
    // One proposed shift and one decision at a time, independent of roster size.
    let proposal=0,inputs='';
    // The answer expired, but a list redraw with the same local inputs is still the same proposal.
    form.addEventListener('supervisors-stale',()=>{proposal++;});
    function refreshSupervisors(event?:Event){
      // A person, role or supervisor picked from its list is a complete choice: only typed values wait for more.
      const typing=event?.type==='input'&&!picked;picked=false;
      // Compare local inputs synchronously, including the choice between repeated clock times.
      // Only the resolved instants from shiftValues go to the server.
      const local=shiftAt({start:dateValue(start.input),end:dateValue(end.input)});
      const key=JSON.stringify([local,previewReady(),rows.map(row=>[row.name(),row.replaced()]),clockPicks()]);
      const changed=key!==inputs||event?.type==='credentials-changed';
      if(event&&!changed)return;
      inputs=key;
      // A local edit sets the answer aside: read() takes it back only when the new values ask the same question.
      if(changed){proposal++;if(event?.type==='credentials-changed')reads.clear();else reads.setAside();}
      if(!rows.some(row=>row.supervisor===inspecting))inspecting=rows.find(row=>row.person()&&row.likely())?.supervisor;
      // Nobody to check: no answer will come to release Save.
      if(!inspecting&&reads.valid())form.dispatchEvent(new Event('supervisors-ready'));
      for(const row of rows){
        const other=row.supervisor!==inspecting;
        row.supervisor.refresh({defer:other,typing,changed});
        row.inspect.hidden=!row.supervisor.available();
        if(!row.inspect.hidden){
          row.inspect.setAttribute('aria-label','Check supervisors for '+(row.name()||'this participant'));
        }
      }
    }
    for(const event of ['input','change','participants-changed','credentials-changed'])form.addEventListener(event,refreshSupervisors);
    form.addEventListener('supervision-unconfigured',()=>refreshSupervisors());
    refreshSupervisors();
    const save=draftImpact(form,ctx,async comparingRefusal=>{
      await reads.settled();
      if(rows.length)people.requireReady(sessionDay());
      if(rows.some(row=>!row.person()))throw new Error('Choose a person for each participant.');
      const started=proposal;
      // A refusal describes the dispatched values, even while another row is still being inspected.
      if(!comparingRefusal)await Promise.all(rows.map(row=>row.supervisor.check()));
      const duty=await shiftValues();
      reads.requireAccess();
      if(started!==proposal||!form.isConnected)throw new Error('The session changed. Check the participants again.');
      return {kind:shift?'shift.update':'shift.create',expected_revision:reads.revision(),
        payload:{workspace_id:ws.id,...duty,...(shift?{shift_id:shift.id}:{})}};
    },true,undefined,people=>{
        // Save without the people the server named; the first is then one step from the fill panel's reasoned assign.
        for(const r of rows.filter(r=>people.includes(r.person())))r.remove();
        assignNext=people[0];form.requestSubmit();},()=>previewReady()&&rows.every(row=>row.supervisor.ready()),reads,
      seats=>!rows.some(row=>row.matchesSeat(seats))?undefined
        :reads.unconfigured()?'Clear the refused supervisor link before choosing a replacement.'
        :'Check supervisors again, then choose an eligible supervisor or clear the link.',
      // On another day than the saved one, a duty without supervision rules cannot keep a supervisor who has left.
      ()=>{
        if(!reads.unconfigured()||dayOf(start.input)===savedDay)return undefined;
        const ended=rows.flatMap(row=>row.ended()??[]);
        return ended.length?()=>ended.map(say=>say()).join(' '):undefined;
      });
    // Nothing more can be saved here: what was typed can be taken along, unless its names are no longer this account's to see.
    form.addEventListener('session-stopped',event=>void (async()=>{
      const text=typedText(ctx,shift||{id:'',revision:0},await asTyped());
      if(!text||!reads.canCheckReceipt())return;
      (event as CustomEvent<HTMLElement>).detail.append(el('div',{class:'actions'},button('Copy what you typed',async()=>{
        try{await navigator.clipboard.writeText(text);notify('Copied.');}catch{notify('Copying is blocked here. Select the text in the form instead.','warning');}},'secondary small')));
    })());
    let assignNext='';
    // What was chosen is checked before it can be saved, also by a press that comes sooner than the check.
    if(typed){d.touched();form.dispatchEvent(new Event('rota-moved'));}
    if(shift)queueMicrotask(()=>{if(form.isConnected)sessionTabs(ctx,data,shift,form,person=>{addParticipant({id:'',revision:0,person_id:person,participation:'staff',start:shift.start,end:shift.end});notify('Added to this session. Check the impact below, then save.');});});
    // The save message offers Undo. When saving without someone, it also offers the fill panel.
    return async()=>{const told=cutSaid;if(needsClinic(lookup(ctx,'assignment_types',typ.input.value))&&!services.values().length)
        throw new Error(serviceChoices.length?'Choose at least one clinic.':'A staffed duty needs at least one service. Add services in Configuration first.');
      // Save pressed while the people list is on its way waits for it. A form that is held says why by itself.
      if(rows.length&&reads.valid())await untilLoaded(form,{...people,name:'the people list',allowed:reads.requireAccess,
        chosen:()=>JSON.stringify([shiftAt({start:dateValue(start.input),end:dateValue(end.input)}),clockPicks()])});
      await cutsToldBefore(told);
      const next=assignNext;assignNext='';const result=await save();
      d.clean();
      if(result.workspace_reread_required===true)return;
      const name=next&&fullNameOf(ctx.catalogues.people.find(p=>p.id===next)),saved=(result.shifts as Row[]|undefined)?.find(s=>s.id===result.shift_id);
      if(name&&saved&&ctx.fill)notify(shift?'Session saved.':'Session added.','success',undefined,undefined,{label:`Assign ${name} in the fill panel`,run:()=>ctx.fill!(ws.id,saved,name)});};
  },'Save draft session')});
}

export function relationshipForm(ctx:Context,kind:'membership'|'eligibility'|'grant',person?:Row,granted?:()=>void){
  // The page's words (P-03): Add rank · Authorise clinics · Grant skill. The governance line stays visible: it limits
  // what the record means, so it is not cut with the other helper text.
  const titles={membership:'Add rank',eligibility:'Authorise clinics',grant:'Grant skill'};
  const list=kind==='membership'?'categories':kind==='eligibility'?'services':'capabilities';
  const said={membership:'Rank added.',eligibility:'Clinic authorised.',grant:'Skill granted.'};
  formDialog(titles[kind],'Membership labels do not establish clinical authority. Clinical records require an authorised credentialer.',form=>{
    const who=select('Person',peopleChoices(ctx),person?.id||'');
    attachEmptySetup(ctx,who,'people','',!person&&!all(ctx,'people').length);
    const category=select(kind==='membership'?TERMS.rank:'Skill',options(all(ctx,list)));
    if(kind!=='eligibility')attachEmptySetup(ctx,category,list,'',false);
    const start=field('From','date',departmentToday(),{required:true}),end=field('Last day (optional)','date','');lastDayIncluded(end.input);
    const service=select('Only at clinic',options(all(ctx,'services')),'',false),evidence=area('Evidence you checked','');
    // Onboarding usually covers several clinics: eligibility takes many clinics, one record each, same dates.
    const services=kind==='eligibility'?multi('Clinics',options(all(ctx,'services')),[],'Choose one or more clinics'):null;
    const choice=services?services.wrap:category.wrap;
    // Nothing to choose yet (P-24): say what is missing and where it is set up, instead of an empty required field.
    // Judged by the choices offered: a retired rank or skill is still a choice for historical dates.
    const none=!all(ctx,list).length,missing=none?missingSetup(ctx,list)||el('p',{class:'hint missing-setup',role:'status'},`No ${kind==='grant'?'skills':kind==='membership'?'ranks':'clinics'} yet. An admin sets these up in Configuration.`):null;
    if(missing)choice.append(missing);
    // Scheduling requires a current rank (department membership) as well as clinic eligibility: surface it only when missing.
    const rankHint=kind==='eligibility'?el('div',{class:'span-2'}):null;
    if(rankHint){
      const syncRankHint=()=>{
        rankHint.replaceChildren();
        const missingRanks=missingSetup(ctx,'categories','People also need a current rank (department membership) before they can be scheduled.');
        if(missingRanks){rankHint.hidden=false;rankHint.append(missingRanks);return;}
        const pid=person?.id||who.input.value;
        if(!pid){rankHint.hidden=true;return;}
        const target=person||lookup(ctx,'people',pid),day=departmentToday();
        const ranked=Boolean((target?.current_category_ids||[]).length||all(ctx,'memberships').some(m=>m.person_id===pid&&activeOn(m,day)));
        if(ranked){rankHint.hidden=true;return;}
        const line=el('p',{class:'hint missing-setup',role:'status'},'This person has no current rank (department membership) yet — they also need a rank before they can be scheduled. ');
        if(ctx.permits(CAPABILITY.ADMIN,CAPABILITY.COORDINATOR))line.append(button('Add rank',()=>{const d=line.closest('dialog');d?.close();d?.remove();relationshipForm(ctx,'membership',target);},'link-button'));
        rankHint.hidden=false;rankHint.append(line);
      };
      if(!person)who.input.addEventListener('change',syncRankHint);
      syncRankHint();
    }
    // SW3-D-14: opened from a person's panel, the person is fixed: said, never a picker.
    form.append(person?el('div',{class:'field relationship-person'},el('span',{class:'field-label'},'Person'),el('strong',{},fullNameOf(person))):who.wrap,choice,dateRange('Dates',start,end),...(rankHint?[rankHint]:[]));
    if(kind==='grant'){evidence.input.required=true;evidence.input.minLength=3;evidence.input.maxLength=500;form.append(service.wrap,evidence.wrap);}
    if(services)return async()=>{
      const ids=services.values();if(!ids.length)throw new Error(none?'Set up clinics first.':'Choose at least one clinic.');
      await runBulk({collection:'eligibilities',noun:['clinic permission','clinic permissions'],message:ids.length>1?'{n} clinics authorised.':said.eligibility,
        onDone:()=>ctx.refresh(),body:{item_kind:'eligibility.create',common:{person_id:who.input.value,starts_on:dateValue(start.input),ends_on:dateValue(end.input)||null},items:ids.map(id=>({payload:{service_id:id}})),reason:'Clinic permissions authorised'}});};
    // Claim the command's Undo immediately. formInto closes on the receipt, before any follow-up read.
    if(kind==='grant'){
      refreshAfterSave(form,ctx,'Saved. Could not refresh the person’s records. ');
      // On the receipt only, after the dialog closes and the independent refresh starts.
      if(granted)form.addEventListener('rota-form-saved',()=>queueMicrotask(granted),{once:true});
    }
    return async()=>{if(none)throw new Error(`Set up ${kind==='grant'?'skills':'ranks'} first.`);
      const done=await command<Impacts>(kind+'.create',{person_id:who.input.value,[kind==='membership'?'category_id':'capability_id']:category.input.value,starts_on:dateValue(start.input),ends_on:dateValue(end.input)||null,...(kind==='grant'?{service_id:service.input.value||null,evidence:evidence.input.value}:{})});
      if(kind==='grant')notifyPublishedImpact(said.grant,done,'grant',ctx.me.organisation.timezone);
      else {notify(said[kind]);await ctx.refresh();}};
  },titles[kind]);
}

export function programmeEligibilityForm(ctx:Context){
  formDialog('Authorise programme eligibility','Choose the dated roster and services. Only a credentialer can save clinical permissions.',form=>{
    const programme=select('Programme',options(all(ctx,'programmes')));
    attachEmptySetup(ctx,programme,'programmes','',false);
    const services=multi('Eligible services',options(all(ctx,'services')),[]);
    const start=field('Valid from','date',departmentToday(),{required:true});
    const end=field('Valid until (included)','date','',{required:true});lastDayIncluded(end.input);
    const reason=area('Verification evidence or source','');reason.input.required=true;reason.input.minLength=3;reason.input.maxLength=500;
    const roster=el('div',{class:'span-2'});
    const people=()=>new Map<string,string|undefined>(all(ctx,'programme_memberships').filter(m=>m.programme_id===programme.input.value
      &&m.starts_on<=dateValue(start.input)&&(!m.ends_on||m.ends_on>=dateValue(end.input))).map(m=>[String(m.person_id),m.person_name]));
    const update=()=>{const members=people();roster.replaceChildren(note(`${plural(members.size,'person','people')} ${members.size===1?'has':'have'} membership for these full dates.`),
      ...(members.size?[el('p',{class:'dt-pop-label'},'People covered'),el('ul',{class:'tag-member-list','aria-label':'People covered'},
        ...[...members].map(([id,name])=>{const row=lookup(ctx,'people',id);return el('li',{},row?fullNameOf(row):name||fullNameOf(undefined));}))]:[]));};
    for(const input of [programme.input,start.input,end.input])input.addEventListener('change',update);
    form.append(programme.wrap,services.wrap,dateRange('Dates',start,end),reason.wrap,roster);update();
    return async()=>{const ids=[...people().keys()];if(!ids.length)throw new Error('No programme members cover the full selected dates.');
      const result=await command('eligibility.programme',{programme_id:programme.input.value,person_ids:ids,
        service_ids:services.values(),starts_on:dateValue(start.input),ends_on:dateValue(end.input),reason:reason.input.value});
      notify(`${plural(result.created_count,'clinical permission')} saved for ${plural(result.people_count,'person','people')}.`);await ctx.refresh();};
  },'Authorise reviewed roster');
}

/** One name for the calendar of when a place or service is open: Opening hours (its page in Configuration). */
function openingHours(ctx:Context,row:Row|null|undefined){
  const list=all(ctx,'operating_calendars'),s=select('Opening hours',options(list),row?.calendar_id||'',false);
  if(!list.length)s.wrap.append(el('small',{class:'hint'},'None yet: add them in Configuration › Opening hours.'));
  return s;
}
/** Recorded kinds that are leave (they carry a leave type); the rest (day off, commitments…) do not. */
export const LEAVE_RECORD_KINDS=['recorded_leave','actual_absence'];
/** The one leave Type control: the shared picker over the department's active types, required. */
export function leaveTypePicker(current?:Row){
  const value=String(current?.leave_type_id||'');
  const active=():Choice[]=>leaveTypes().map(t=>({value:String(t.id),label:String(t.name),hint:t.counts_as_unavailable===false?'Does not block duties':undefined})),choices=active();
  if(value&&!choices.some(c=>c.value===value))choices.push({value,label:leaveTypeName(current!)||'Archived leave type'});
  const type=select('Type',choices,value);
  // Nothing to choose says why: the types could not be read (with Retry), or there are none yet (#1379).
  const say=(error:unknown):HTMLElement=>{const said=error?readFailed('leave types',error,()=>void get<{leave_types:Row[]}>('/api/leave-types',{fresh:true}).then(r=>{setLeaveTypes(r.leave_types);
      for(const c of active())if(c.value!==value)type.input.append(el('option',{value:c.value,...(c.hint?{'data-hint':c.hint}:{})},c.label));
      if(active().length)said.remove();else said.replaceWith(say(null));},e=>{if(!sessionChanged(e))said.replaceWith(say(e));}),'leave types')
    :el('small',{class:'hint'},'No leave types yet. An admin adds them in Configuration › Leave types.');return said;};
  if(!leaveTypes().length)type.wrap.append(say(leaveTypesUnread()));
  return type;
}
/** Prefill: the planner opens this for a person and day it already knows. */
/** Record leave for a person (staff ask for leave from Requests › New request). `_requestOnly` is kept for callers. */
export function availabilityForm(ctx:Context,_requestOnly=false,prefill:{person_id?:string;day?:string}={}){
  formDialog('Record leave','Record it even if it leaves a gap; the gap then shows in the schedule. Published rotas are not changed automatically.',
    form=>availabilityFields(ctx,form,false,prefill),'Record leave');
}
/** What a leave record is recorded as (AvailabilityUpdate's kinds; approved leave comes from a decided request). */
const RECORD_AS=[{value:'recorded_leave',label:'Leave'},{value:'off_duty',label:'Day off'},{value:'actual_absence',label:'Actual absence'},{value:'external_commitment',label:'External commitment'},{value:'protected_time',label:'Protected time'}];
/** Change one leave record (availability.update, the command the Bulk editor's Leave & availability runs, so single
 *  edit and Bulk agree): only the fields changed are sent; the reply's Undo is offered. */
export function availabilityEditForm(ctx:Context,r:Row,done:()=>Promise<void>|void){
  const zone=ctx.me.organisation.timezone;
  formDialog('Change leave record','Published rotas are not changed automatically.',form=>{  // a behaviour fact, as on Record leave
    const kinds=RECORD_AS.some(k=>k.value===r.kind)?RECORD_AS:[...RECORD_AS,{value:String(r.kind),label:r.kind==='approved_leave'?'Approved leave':String(r.kind).replaceAll('_',' ')}];
    const kind=select('Record as',kinds,String(r.kind)),leaveType=leaveTypePicker(r);
    const was={start:toLocal(String(r.start),zone),end:toLocal(String(r.end),zone)};
    const start=field('Unavailable from','datetime-local',was.start,{required:true}),end=field('Unavailable until','datetime-local',was.end,{required:true});
    const reason=area('Reason','');reason.input.required=true;reason.input.minLength=3;reason.input.maxLength=500;reason.wrap.classList.add('span-2');
    const checkReason=()=>{const trimmed=reason.input.value.trim();reason.input.setCustomValidity(reason.input.value&&trimmed.length<3?(trimmed?'At least 3 characters':'Add a reason'):'');};
    reason.input.addEventListener('input',checkReason);
    const isLeave=()=>[...LEAVE_RECORD_KINDS,'approved_leave'].includes(kind.input.value);
    const sync=()=>{leaveType.wrap.hidden=!isLeave();leaveType.input.disabled=!isLeave();};kind.input.addEventListener('change',sync);sync();
    form.append(kind.wrap,leaveType.wrap,start.wrap,end.wrap,reason.wrap);
    return async()=>{
      // A time left as it was keeps its stored instant (one that a clock change repeats cannot be read back from its clock).
      const [from,until]=await Promise.all([dateValue(start.input)===was.start?String(r.start):instant(dateValue(start.input)),dateValue(end.input)===was.end?String(r.end):instant(dateValue(end.input))]);
      const type=isLeave()?leaveType.input.value||null:null;
      const patch:Record<string,unknown>={...(kind.input.value!==r.kind?{kind:kind.input.value}:{}),...(Date.parse(from)!==Date.parse(String(r.start))?{start:from}:{}),
        ...(Date.parse(until)!==Date.parse(String(r.end))?{end:until}:{}),...(type!==(r.leave_type_id||null)?{leave_type_id:type}:{})};
      if(!Object.keys(patch).length)throw new Error('Nothing changed.');
      const result=await command<{warnings?:string[]}>('availability.update',{...patch,reason:reason.input.value},String(r.id),Number(r.revision));
      notify(['Leave record changed.',...(result.warnings?.length?['Warning:',...result.warnings]:[])].join(' '),result.warnings?.length?'warning':'success');await done();
    };
  },'Save');
}
/** The fields of a request (`requestOnly`; `prefill.kinds` limits its kinds) or of recorded availability, built into
 *  `form`; returns the save. Shared by availabilityForm and the Requests page's New request dialog. */
export const REQUEST_FORM_KINDS=[{value:'leave',label:'Leave'},{value:'clinic_change',label:'Clinic change'},{value:'meeting',label:'Meeting'},{value:'administrative',label:'Administrative'}];

export function availabilityFields(ctx:Context,form:HTMLElement,requestOnly:boolean,prefill:{person_id?:string;person_ids?:string[];day?:string;kinds?:string[];edit?:Row}={}){
    const edit=prefill.edit;
    const canChoose=ctx.permits(CAPABILITY.COORDINATOR);
    const people=canChoose?all(ctx,'people'):[{id:ctx.me.person_id!,revision:1,display_name:ctx.me.display_name}];
    const person=select('Person',canChoose?peopleChoices(ctx):options(people),prefill.person_id||ctx.me.person_id||'');
    // Coordinators record the same leave, day off or commitment for several people in one go.
    const many=canChoose&&!requestOnly?multi('People',peopleChoices(ctx),prefill.person_ids||(prefill.person_id?[prefill.person_id]:[]),'Choose one or more people'):null;
    const day=prefill.day||departmentToday();
    const zone=ctx.me.organisation.timezone,initialStart=edit?toLocal(edit.start,zone):`${day}T08:00`,initialEnd=edit?toLocal(edit.end,zone):`${day}T16:00`;
    const start=field(requestOnly?'Request from':'Unavailable from','datetime-local',initialStart,{required:true}),end=field(requestOnly?'Request until':'Unavailable until','datetime-local',initialEnd,{required:true});
    const kinds=REQUEST_FORM_KINDS.filter(k=>!prefill.kinds||prefill.kinds.includes(k.value));
    const requestKind=select('Request type',kinds,edit?.kind||kinds[0].value);
    const kind=select('Record as',RECORD_AS,'recorded_leave');
    // Leave says which leave it is, from the department's active types (Configuration › Leave types); never free text.
    const leaveType=leaveTypePicker(edit);
    const isLeave=()=>requestOnly?requestKind.input.value==='leave':LEAVE_RECORD_KINDS.includes(kind.input.value);
    const reason=area('Reason',edit?.private_reason||'');reason.input.required=true;reason.input.minLength=3;reason.input.maxLength=1000;
    const privacy=el('small',{class:'hint',id:reason.input.id+'-hint'},'Private · no patient information');reason.wrap.append(privacy);reason.input.setAttribute('aria-describedby',privacy.id);
    if(many&&ctx.me.person_id&&mayDecide(ctx.me,'request.decide',true)){
      const own=ctx.me.person_id,reasonLabel=reason.wrap.querySelector('label')!;
      const message='Your leave is self-approved only if it can be recorded without separate review.';
      const approval=el('div',{},message);approval.hidden=true;
      const showApproval=()=>{const self=many.values().includes(own);if(approval.hidden===!self)return;
        approval.hidden=!self;reasonLabel.textContent=self?'Reason for self-approval':'Reason';
        if(self&&approval.isConnected)announce(message,true);};
      reason.wrap.prepend(approval);
      many.wrap.addEventListener('change',showApproval);showApproval();
    }
    // Whole days (most leave): pick dates only; it runs from the first day's start to the end of the last day.
    const editAllDay=!!edit&&initialStart<initialEnd&&atLocalMidnight(edit.start,zone)&&atLocalMidnight(edit.end,zone);
    const allDay=check('All day',editAllDay);
    // All day swaps the two times for one range of days (the shared date picker), carrying the days across.
    const first=field('First day','date',initialStart.slice(0,10),{required:true});
    const last=field('Last day','date',editAllDay?lastIncludedDate(initialEnd):initialEnd.slice(0,10),{required:true}),days=dateRange('Dates',first,last);
    const sync=()=>{const on=allDay.input.checked;days.hidden=!on;start.wrap.hidden=end.wrap.hidden=on;
      for(const f of [first,last])f.input.disabled=!on;for(const f of [start,end])f.input.disabled=on;};
    const put=(f:{input:HTMLInputElement},v:string)=>{if(!v||dateValue(f.input)===v)return;setDateValue(f.input,v);f.input.dispatchEvent(new Event('change',{bubbles:true}));};
    // Switching keeps the dates typed so far (and the times, when switching back).
    let times=['08:00','16:00'];
    allDay.input.addEventListener('change',()=>{
      if(allDay.input.checked){const s=dateValue(start.input),e=dateValue(end.input);times=[s.slice(11)||times[0],e.slice(11)||times[1]];put(first,s.slice(0,10));put(last,e.slice(0,10));}
      else{put(start,`${dateValue(first.input)}T${times[0]}`);put(end,`${dateValue(last.input)}T${times[1]}`);}
      sync();
    });sync();
    // On a new request, moving the first day moves the last by the same number of days (never before it).
    const follow=(a:{input:HTMLInputElement},b:{input:HTMLInputElement},date:(v:string)=>string,set:(v:string,d:string)=>string)=>{let was=date(dateValue(a.input));
      a.input.addEventListener('change',()=>{const now=date(dateValue(a.input)),bVal=dateValue(b.input),end=date(bVal);if(!now||!was||!end){was=now;return;}
        const shift=Math.round((Date.parse(now)-Date.parse(was))/864e5),moved=shiftDays(end,shift);
        if(shift)put(b,set(bVal,moved<now?now:moved));was=now;});};
    const shiftDays=(d:string,n:number)=>{const x=new Date(d+'T12:00:00Z');x.setUTCDate(x.getUTCDate()+n);return x.toISOString().slice(0,10);};
    if(!edit){follow(first,last,v=>v,(_,d)=>d);follow(start,end,v=>v.slice(0,10),(v,d)=>d+v.slice(10));}
    const lead=[...(many?[many.wrap]:canChoose&&!edit?[person.wrap]:[]),...(requestOnly?(kinds.length>1?[requestKind.wrap]:[]):[kind.wrap]),leaveType.wrap];
    // From and until stay side by side: All day takes the whole row unless a field before it fills the other half.
    const syncType=()=>{const on=isLeave();leaveType.wrap.hidden=!on;leaveType.input.disabled=!on;
      allDay.wrap.classList.toggle('span-2',lead.filter(x=>x!==many?.wrap&&!x.hidden).length%2===0);};  // People (many) is a whole row
    // Leave starts as whole days and other kinds as times, until the person sets All day themselves.
    let chosen=!!edit;allDay.input.addEventListener('change',e=>{if(e.isTrusted)chosen=true;});
    const follows=()=>{if(chosen||allDay.input.checked===isLeave())return;allDay.input.checked=isLeave();allDay.input.dispatchEvent(new Event('change'));};
    requestKind.input.addEventListener('change',syncType);kind.input.addEventListener('change',syncType);syncType();
    for(const k of [requestKind,kind])k.input.addEventListener('change',follows);follows();
    const nextDay=(d:string)=>{const x=new Date(d+'T12:00:00Z');x.setUTCDate(x.getUTCDate()+1);return x.toISOString().slice(0,10);};
    const dates=()=>{
      const whole=allDay.input.checked;
      const fDay=dateValue(first.input),lDay=dateValue(last.input);
      const from=whole?fDay&&fDay+'T00:00':dateValue(start.input);
      const until=whole?lDay&&nextDay(lDay)+'T00:00':dateValue(end.input);
      const saved=whole===editAllDay?edit:undefined;
      return {from,until,whole,savedStart:saved&&from===initialStart?String(saved.start):undefined,
        savedEnd:saved&&until===initialEnd?String(saved.end):undefined};
    };
    const fields=()=>({person:String(edit?.person_id||person.input.value),...dates(),
      kind:requestOnly?requestKind.input.value:kind.input.value,leaveType:isLeave()?leaveType.input.value:null});
    const clash=requestOnly?requestClash(ctx,form,fields,edit?.id):null;
    form.append(...lead,allDay.wrap,start.wrap,end.wrap,days,reason.wrap,...(clash?[clash.wrap]:[]));
    return async()=>{
      const input=fields(),ids=many?many.values():[input.person],private_reason=reason.input.value;
      if(!ids.length)throw new Error('Choose at least one person.');
      const range=await resolveRequestInterval(input);
      if(clash&&await clash.duplicate(input,range))throw new Error(input.person===ctx.me.person_id?'You already asked for exactly this. Open it under Requests instead of sending it again.':'This person already has exactly this request. Open it under Requests instead of sending it again.');
      const common={...range,private_reason,kind:input.kind,leave_type_id:input.leaveType};
      if(ids.length>1){
        await runBulk({collection:'availability',noun:['leave record','leave records'],message:n=>`Saved for ${plural(n,'person','people')}. Review pending requests and staffing gaps.`,onDone:()=>ctx.refresh(),
          body:{item_kind:'availability.record',common,items:ids.map(id=>({payload:{person_id:id}})),reason:'Leave recorded for several people'}});return;}
      const result=await command<{message:string;approval_required?:boolean;warnings?:string[]}>(edit?'request.edit':requestOnly?'request.create':'availability.record',{person_id:ids[0],...common},edit?.id,edit?.revision);
      if(result.approval_required)notify(result.message);
      else notify(requestOnly?[edit?'Request updated. It is still waiting for a decision.':'Request submitted, not yet approved.',...(result.warnings?.length?['Warning:',...result.warnings]:[])].join(' '):'Leave recorded. Check the rota for gaps and arrange cover.',requestOnly&&result.warnings?.length?'warning':undefined);
      await ctx.refresh();};
}

type RequestDates={from:string;until:string;whole:boolean;savedStart?:string;savedEnd?:string};
const atLocalMidnight=(value:string,zone:string)=>value.slice(16)===':00+00:00'&&startsDay(value,zone);
async function resolveRequestInterval({from,until,whole,savedStart,savedEnd}:RequestDates){
  const [start,end]=await Promise.all([savedStart??instant(from,whole),savedEnd??instant(until,whole)]);
  return {start,end};
}

/** Every waiting or approved leave/other request of one person, page by page (the API pages at 200): a copy at row 201
 *  is still a copy. */
async function allRequests(person:string):Promise<Row[]>{
  const out:Row[]=[];
  for(;;){const page=await get<Row>('/api/requests/all?'+new URLSearchParams({person_id:person,type:'leave,other',status:'waiting,approved',limit:'200',offset:String(out.length)}));
    const items=(page.items||[]) as Row[];out.push(...items);if(items.length<200||out.length>=(page.total??0))return out;}
}
/** Exclusive calendar day windows (at most `maxDays` each) covering a request interval for /api/calendar reads; null if
 *  the span exceeds the read cap so callers never report an unchecked tail as free of duties. */
export function calendarWindows(from:string,until:string,endsAtMidnight:boolean,maxDays=31):{start:string;end:string}[]|null{
  const startDay=from.slice(0,10),rawEnd=until.slice(0,10);
  const endDay=endsAtMidnight?rawEnd:addDays(rawEnd,1);
  if(!startDay||!endDay||endDay<=startDay)return [];
  const out:{start:string;end:string}[]=[];
  for(let cur=startDay;cur<endDay;){
    if(out.length>=20)return null;
    const step=addDays(cur,maxDays);
    const next=step<endDay?step:endDay;
    out.push({start:cur,end:next});
    cur=next;
  }
  return out;
}
/** Published duties of `personId` overlapping [start, end), deduplicated across calendar windows and ordered by start. */
export function overlappingPublishedDuties(events:readonly Row[],personId:string,start:string,end:string):Row[]{
  const lo=Date.parse(start),hi=Date.parse(end);
  if(!(lo<hi))return [];
  const seen=new Set<string>(),out:Row[]=[];
  for(const e of events){
    if(e.kind!=='duty'||e.person_id!==personId||e.cancelled)continue;
    const a=Date.parse(String(e.start)),b=Date.parse(String(e.end));
    if(!(a<hi&&b>lo))continue;
    const key=JSON.stringify([e.source_id||'',e.id]);
    if(seen.has(key))continue;
    seen.add(key);out.push(e);
  }
  return out.sort((a,b)=>Date.parse(String(a.start))-Date.parse(String(b.start)));
}
/** Before a request is sent (R-05): the person's own duties and open requests its dates overlap, read again a moment
 *  after the dates change, and whether it is an exact copy of one already waiting or approved (Send then refuses it). */
function requestClash(ctx:Context,form:HTMLElement,read:()=>RequestDates&{person:string;kind:string;leaveType:string|null},excluded?:string){
  const wrap=el('div',{class:'span-2 request-clash','aria-live':'polite'}),zone=ctx.me.organisation.timezone;
  let asked=0,timer=0,seen='';
  const look=async(x=read(),resolved?:Awaited<ReturnType<typeof resolveRequestInterval>>)=>{
    if(!resolved&&!alive(wrap))return false;
    const fingerprint=JSON.stringify(x);
    if(!resolved&&fingerprint===seen)return false;
    seen=fingerprint;const turn=++asked;
    const retry=()=>{seen='';void look().catch(reportError);};
    const unavailable=(name:string,error:unknown)=>unavailableNote(name,error,{retry,what:name,compact:true});
    const interval=await readOutcome(async()=>x.person&&x.from&&x.until?(resolved??resolveRequestInterval(x)):null);
    if(interval.status==='unavailable'){
      if(turn===asked&&alive(wrap))wrap.replaceChildren(unavailable('the request dates',interval.error));
      return null;
    }
    const range=interval.data;
    const lo=range?Date.parse(range.start):NaN,hi=range?Date.parse(range.end):NaN;
    if(!range||!(lo<hi)){if(turn===asked&&alive(wrap))wrap.replaceChildren();return false;}
    const endsAtMidnight=atLocalMidnight(range.end,zone);
    const windows=calendarWindows(x.from,x.until,endsAtMidnight);
    const readCalendar=async():Promise<Row[]|null>=>{
      if(!windows)return null;
      if(!windows.length)return [];
      const pages=await Promise.all(windows.map(days=>get<Row>('/api/calendar?'+new URLSearchParams({...days,person_id:x.person}))));
      return pages.flatMap(p=>(p?.events||[]) as Row[]);
    };
    const [calendar,requests]=await Promise.all([readOutcome(readCalendar),readOutcome(()=>allRequests(x.person))]);
    const events=calendar.status==='unavailable'?null:calendar.data;
    // Request records and resolved times use the same UTC ISO format, including fractional seconds.
    const mine=requests.status==='unavailable'?[]:requests.data.filter(r=>r.id!==excluded&&(r.source==='request'||r.source==='availability'));
    // Only the server can rule out a duplicate when its preview is unavailable.
    const copy=requests.status==='unavailable'?null:mine.some(r=>r.source==='request'&&r.kind===x.kind&&(r.leave_type_id??null)===(x.leaveType||null)&&r.start===range.start&&r.end===range.end);
    if(turn!==asked||!alive(wrap))return copy;
    const over=(r:Row)=>Date.parse(String(r.start))<hi&&Date.parse(String(r.end))>lo;
    // Only a duty still to come can need cover: the approver's list counts the same (services/availability.py `_impact`).
    const all=events?overlappingPublishedDuties(events,x.person,range.start,range.end):[],now=Date.now();
    const duties=hi>now?all.filter(d=>Date.parse(String(d.end))>now):[],past=all.length-duties.length;
    const others=mine.filter(over);
    const when=(r:Row)=>spanLabel(r.start,r.end,zone);
    // Filing for someone else (a coordinator): the notes name them, never "you".
    const own=x.person===ctx.me.person_id,name=own?'':fullNameOf(lookup(ctx,'people',x.person))||'This person';
    const list=duties.slice(0,3).map(d=>`${when(d)} · ${d.label} · ${d.location_name}`).join('; ')+(duties.length>3?` and ${duties.length-3} more`:'');
    wrap.replaceChildren(...(copy?[note(own?'You already asked for exactly this, so it cannot be sent again.':`${name} already has exactly this request, so it cannot be sent again.`,'warning')]:[]),
      ...(requests.status==='unavailable'?[unavailable('duplicate or overlapping requests',requests.error)]:[]),
      calendar.status==='unavailable'?unavailable('duties on these dates',calendar.error):duties.length?note(own?`On these dates you have ${plural(duties.length,'duty','duties')}: ${list}. If it is approved, your coordinator arranges cover.`
          :`On these dates ${name} has ${plural(duties.length,'duty','duties')}: ${list}. If it is approved, arrange cover.`,'warning')
        :note(events?past?`${own?'Your':name+'’s'} ${past===1?'duty on these dates is':'duties on these dates are'} already over: no cover is needed.`
            :(own?'No duty of yours on these dates.':`${name} has no duty on these dates.`):own?'Your duties on these dates could not be checked.':`${name}’s duties on these dates could not be checked.`,'info'),
      ...(others.length&&!copy?[note(`${own?'You already have':name+' already has'} ${plural(others.length,'request')} on these dates: ${others.slice(0,3).map(r=>`${leaveTypeName(r)||'Request'} ${when(r)}`).join('; ')}.`,'info')]:[]));
    return copy;
  };
  const later=()=>{
    window.clearTimeout(timer);
    if(seen&&JSON.stringify(read())!==seen){++asked;seen='';wrap.replaceChildren();}
    timer=window.setTimeout(()=>void look().catch(reportError),400);
  };
  form.addEventListener('change',later);form.addEventListener('input',later);later();
  return {wrap,duplicate:look};
}
/** Duty colour as swatches. The colour follows the duty everywhere in the schedule and calendars. */
export function colourSwatches(value:string,automatic=false,hint='Shown on every session of this duty in the schedule and calendars.',exclude:readonly string[]=[]){
  const input=el('input',{type:'hidden',value}) as HTMLInputElement;
  const names:Record<string,string>={...(automatic?{'':'Automatic'}:{}),...COLOUR_NAMES};
  const wrap=el('fieldset',{class:'multi-field swatches',role:'radiogroup','aria-label':'Colour'},el('legend',{},'Colour'),
    el('div',{class:'swatch-row'},...Object.entries(names).filter(([v])=>!exclude.includes(v)).map(([v,label])=>{
      const radio=el('input',{type:'radio',name:'duty-colour',value:v,'aria-label':label}) as HTMLInputElement;radio.checked=v===value;
      radio.addEventListener('change',()=>{if(radio.checked){input.value=v;input.dispatchEvent(new Event('change',{bubbles:true}));}});
      return el('label',{class:`swatch ${v?'duty-'+v:'auto'}`,'data-tip':label},radio,el('span',{'aria-hidden':'true'}));
    })),hint?el('small',{class:'hint'},hint):'',input);
  return {wrap,input};
}
/** Preserves per-quota proration settings edited in the rule catalogue when saving a legacy quota form. */
export const preservedProration=(given:{proration_basis?:unknown;proration_weekdays?:unknown})=>({
  ...(given.proration_basis?{proration_basis:given.proration_basis}:{}),
  ...(given.proration_weekdays!=null?{proration_weekdays:given.proration_weekdays}:{}),
});
/** Rule kinds (plain name, explanation, example), what each does, and the number each is about: the contracts' lists. */
export const RULE_KINDS:readonly (readonly [string,string,string,string])[]=GEN_RULE_KINDS;
export const RULE_HELP:Readonly<Record<string,string>>=GEN_RULE_HELP;
export const RULE_NUMBER_FIELD:Readonly<Record<string,readonly [string,string]>>=GEN_RULE_NUMBER_FIELD;
export {LINE_KINDS};
/** The number field a rule's lines set ('' for rules without a number: restrictions, overtime, transitions):
 *  the rule's own choice (`line_number`, e.g. an allocation order's session priority), else the usual one (generated SSOT). */
export const lineField=(kind:string,definition?:Record<string,any>|null)=>definition?.line_number||LINE_NUMBER_FIELDS[kind]?.[0]||'';
/** What a line's number is called on screen. */
export const lineLabel=(kind:string,fieldName:string)=>fieldName==='session_priority'?'Order':RULE_NUMBER_FIELD[kind]?.[1]||'Number';
/** An allocation order: its lines are sessions in the order auto-schedule fills them (the line's number ranks them). */
export const isOrder=(definition?:Record<string,any>|null)=>definition?.line_number==='session_priority';
/** Who a line names, by kind: on a staffing level the person or ranks are who counts; on a supervision limit, the supervisor. */
export const lineWho=(kind:string)=>['minimum_cover','maximum_participants'].includes(kind)?'Who counts':kind==='supervision_limit'?'Supervisor':'Person';
/** Rule topics, in the order the Rules page shows them (also the groups of rule types in the rule form). One place:
 *  a quota that caps (comparison maximum) reads as a limit, everything else by its kind. */
export const RULE_TOPICS:readonly {name:string;kinds:readonly string[];icon:IconName;hint:string;hue:string}[]=GEN_RULE_TOPICS;
export function ruleTopic(rule:{kind:string;comparison?:string;id?:string;catalogue_version?:number}):typeof RULE_TOPICS[number]{
  if(rule.kind==='block_quota'&&rule.comparison==='maximum')return RULE_TOPICS[1];
  // A catalogue rule belongs with the kind its entry's numbers resolve to (the rule catalogue says which).
  const part=rule.kind==='catalogue'?Object.values(catalogueEntryOf(rule)?.numbers||{}).flat()[0]:undefined;
  if(part)return ruleTopic({...part.fixed,kind:part.kind});
  return RULE_TOPICS.find(t=>t.kinds.includes(rule.kind))||{name:'Other rules',kinds:[],icon:'rules' as IconName,hint:'',hue:'slate'};
}
/** Rules that keep people safe: never replaced by another rule (the server checks too). */
/** A catalogue rule's entry in the representation it was stored in (v1 ids stay readable in history). */
export const catalogueEntryOf=(rule:{kind:string;id?:string;catalogue_version?:number}|undefined)=>rule?.kind==='catalogue'?(rule.catalogue_version===2?RULE_CATALOGUE_V2:RULE_CATALOGUE).find(e=>e.id===rule.id):undefined;
export const safetyRule=(rule:{kind:string;id?:string;catalogue_version?:number}|undefined)=>!!rule&&(NEVER_OVERRIDDEN.includes(rule.kind)||!!catalogueEntryOf(rule)?.safety);
export const allowsException=(policy:Row|undefined)=>!!policy?.definition?.exception_allowed&&!safetyRule(policy?.definition?.rule);
const LINE_PAGE=25;
type LineCol=string;
// Columns a line may use beyond who and its number; shown when some line uses them, or added with “Add column”.
const LINE_COLS:[LineCol,string][]=[['programme','Programme'],['ranks','Ranks'],['dates','Dates'],['days','Days'],['hours','Hours'],['clinics','Clinics'],['types','Duty types']];
const EXTRA_COLS:LineCol[]=['ranks','days','hours','clinics','types'];
/** What a line's own settings are called (which a kind's lines may set: LINE_SETTINGS, generated). Empty: the rule's. */
export const SETTING_LABELS:Record<string,string>={required_policy_ids:'Required limits',when_person_ids:'When on duty',supervisor_ids:'Led by',mode:'Supervises',
  supervisor_conditions:'Preferred supervisors',
  trainee_category_ids:'Trainee ranks',overflow_maximum:'Extra places',overflow_category_ids:'Extra places for',maximum_amount:'Maximum',target_amount:'Target'};
/** A quota line's number is its minimum (a range, or a minimum), its maximum or its amount. */
export const quotaNumberLabel=(rule:Record<string,any>)=>['minimum','range'].includes(rule.comparison)?'Minimum':rule.comparison==='maximum'?'Maximum':'Target';
const spread=RULE_CATALOGUE_V2.find(entry=>entry.id==='spread_evenly')!;
export const settingLabel=(kind:string,key:string)=>(kind===spread.id&&spread.setting_labels?.[key])||SETTING_LABELS[key]||key;
export const settingOptions=(kind:string,key:string)=>kind===spread.id?spread.setting_option_labels?.[key]:undefined;
const settingChoices=(options:Record<string,string>)=>Object.entries(options).map(([value,label])=>({value,label}));
const gapLimits=(mode:unknown)=>({min:SPREAD_GAP_LIMITS.bounds[0],step:1,
  max:mode==='levelled'?SPREAD_GAP_LIMITS.levelled:SPREAD_GAP_LIMITS.bounds[1]});
/** The same catalogue settings and numeric limits for a new rota rule and a reviewed amendment. */
export function spreadFields(given:Record<string,unknown>={}){
  const defaults=spread.default_settings[spread.id];
  const fields=LINE_SETTINGS[spread.id].map(key=>[key,select(settingLabel(spread.id,key),
    settingChoices(settingOptions(spread.id,key)!),String(given[key]??defaults[key]))] as const);
  const mode=fields.find(([key])=>key==='mode')![1].input;
  const gap=field(lineLabel(spread.id,lineField(spread.id)),'number',Number(given.maximum_gap??spread.default_line.numbers!.max.value),
    {required:true,...gapLimits(mode.value)});
  mode.addEventListener('change',()=>{gap.input.max=String(gapLimits(mode.value).max);});
  return {wrap:el('div',{class:'span-2 form-grid'},...fields.map(([,f])=>f.wrap),gap.wrap,note(spread.setting_help!.maximum_gap)),
    read:()=>({...Object.fromEntries(fields.map(([k,f])=>[k,f.input.value])),maximum_gap:Number(gap.input.value)})};
}
export const MODE_LABELS:Record<string,string>={allowed_ranks:'Only these ranks',capacity:'Up to N of these ranks'};
/** A line's setting, else the rule's (the one reading of a line's settings). */
export const lineSetting=(rule:Record<string,any>|undefined,line:PersonAmount|Record<string,any>,key:string)=>{const v=(line.settings as Record<string,unknown>|null|undefined)?.[key];return v==null?rule?.[key]:v;};
/** An allowed-ranks supervision line has no number. */
export const lineHasNumber=(rule:Record<string,any>|undefined,line?:PersonAmount|Record<string,any>)=>!(rule?.kind==='supervision_limit'&&line&&lineSetting(rule,line,'mode')==='allowed_ranks');
/** A quota's limits in one control (rule form and “Change…”): minimum, maximum and an advisory target, any of them.
 *  What is filled decides the meaning: both limits a range, one a minimum or a maximum, only a target a target rule. */
export function quotaLimits(given:Record<string,any>={}){
  const cmp=given.comparison,n=(v:unknown)=>v==null?'':String(v);
  const opts={min:0,max:100000,step:'any',placeholder:'None'};
  const min=field('Minimum','number',['minimum','range'].includes(cmp)?n(given.amount):'',opts);
  const max=field('Maximum','number',cmp==='range'?n(given.maximum_amount):cmp==='maximum'?n(given.amount):'',opts);
  const target=field('Target','number',cmp==='target'?n(given.amount):n(given.target_amount),opts);
  const strength=select('Target strength',STRENGTHS,given.target_strength||'medium');
  const num=(f:{input:HTMLInputElement})=>f.input.value===''?null:Number(f.input.value);
  const onlyTarget=()=>num(min)==null&&num(max)==null&&num(target)!=null;
  const sync=()=>{
    const lo=num(min),hi=num(max),t=num(target);
    min.input.setCustomValidity(lo==null&&hi==null&&t==null?'Set a minimum, a maximum or a target.':'');
    max.input.setCustomValidity(lo!=null&&hi!=null&&hi<lo?'The maximum cannot be below the minimum.':'');
    target.input.setCustomValidity(t!=null&&(lo!=null&&t<lo||hi!=null&&t>hi)?'The target must lie within the minimum and maximum.':'');
    strength.wrap.hidden=t==null||onlyTarget();
  };
  for(const f of [min,max,target])f.input.addEventListener('input',sync);
  sync();
  const wrap=el('fieldset',{class:'span-2 quota-limits'},el('legend',{},'Limits'),el('div',{class:'quota-limit-grid'},min.wrap,max.wrap,target.wrap,strength.wrap),
    el('p',{class:'hint'},'Fill any of them. The minimum and maximum follow the rule’s classification; the target is advice auto-schedule aims for.'));
  const read=()=>{const lo=num(min),hi=num(max),t=num(target);
    const comparison=lo!=null&&hi!=null?'range':lo!=null?'minimum':hi!=null?'maximum':'target';
    return {comparison,amount:lo??hi??t??0,maximum_amount:comparison==='range'?hi:null,
      target_amount:comparison!=='target'?t:null,target_strength:comparison!=='target'&&t!=null?strength.input.value:null};};
  return {wrap,read,onlyTarget,step:(s:string)=>{for(const f of [min,max,target])f.input.step=s;}};
}
/** An allocation order's numbers from the lines' positions: 50, 40 … 10 for five lines (under 100 for long orders). */
export const orderAmounts=(n:number)=>{const step=Math.max(1,Math.min(10,Math.floor(100/n)));return Array.from({length:n},(_,i)=>(n-i)*step);};
/** The one line editor of a rule (SSOT): the rule form, “Change…”, the Rules page's inline “Edit lines” and a Balance
 *  goal's own targets all use it. Each line is a narrower copy of the rule: who (a person, a programme, or both), its own
 *  number (empty: the rule's), dates, and, for a rule that applies only through its lines, days, hours, clinics and duty
 *  types. Columns show only what some line uses; “Add column” reveals the rest. Big rules page 25 lines at a time with
 *  a search, and edits are kept in memory, so thousands of lines stay light. `listed` sets “Only the listed lines”. */
export function perPersonEditor(ctx:Context,kind:string,given:PersonAmount[]=[],opts:{label?:string;hint?:string;dates?:boolean;listed?:boolean;base?:number|null;lineNumber?:string|null;rule?:()=>Record<string,any>}={}){
  const order=opts.lineNumber==='session_priority';
  const rows:PersonAmount[]=given.map(r=>({...r,category_ids:[...(r.category_ids||[])],service_ids:[...(r.service_ids||[])],assignment_type_ids:[...(r.assignment_type_ids||[])],settings:r.settings?{...r.settings}:null}));
  // An allocation order lists its lines first to last: the line's number is only its place.
  if(order)rows.sort((a,b)=>Number(b.amount??0)-Number(a.amount??0));
  const goal=opts.dates===false,personKinds=goal||PER_PERSON_KINDS.includes(kind),lineKinds=!goal&&LINE_KINDS.includes(kind);
  // The line's own settings (a rule for its lines only): columns like the others, empty meaning the rule's.
  const readOnlySpread=kind===spread.id&&!ctx.me.supervision_writes;
  // Reader first: a stored rule keeps its own overtime limits per line, but a new one cannot add them yet.
  const keptLimits=(k:string)=>k!=='required_policy_ids'||!!ctx.me.overtime_line_limit_writes||given.some(r=>r.settings?.required_policy_ids!=null);
  const settingKeys:string[]=goal||readOnlySpread?[]:(LINE_SETTINGS[kind]||[]).filter(keptLimits),ruleNow=():Record<string,any>=>({kind,...(opts.rule?.()||{})});
  const allCols:[LineCol,string][]=[...LINE_COLS,...settingKeys.map(k=>[k,settingLabel(kind,k)] as [LineCol,string])];
  const numberField=goal?'amount':lineField(kind,{line_number:opts.lineNumber});
  const quota=!goal&&kind==='block_quota',label=()=>opts.label||(quota?quotaNumberLabel(ruleNow()):lineLabel(kind,numberField));
  // Settings every line may set (a quota line's own maximum and target), not only a rule for its lines.
  const anyLine=!goal&&ANY_LINE_SETTINGS.includes(kind);
  // A quota line's maximum only on a range; its target once the rule, or a line, has one.
  const settingOn=(k:string)=>k==='maximum_amount'?ruleNow().comparison==='range':k==='target_amount'?ruleNow().target_amount!=null||shown.has(k):shown.has(k);
  const who=goal?'Person':lineWho(kind),anyone=who==='Who counts'?'Anyone it matches':who==='Supervisor'?'Any supervisor':'Not specified';
  // Staffing levels and supervision count sessions: they take lines only as a rule for its lines.
  const forced=lineKinds&&!personKinds;
  const listed=check('Only the listed lines',forced||!!opts.listed,'On: the rule applies only through its lines. Off: everyone the rule matches gets its number, and a listed person gets their own.');
  listed.input.disabled=forced||!lineKinds;listed.input.dataset.reviewDisabled=String(forced);
  const tone=(choices:Choice[],t:string)=>choices.map(c=>({...c,tone:t}));  // chip colours by kind (.rp)
  const people=tone(peopleChoices(ctx),'person'),programmes=options(all(ctx,'programmes')),services=tone(options(all(ctx,'services')),'place'),types=tone(options(all(ctx,'assignment_types')),'place'),ranks=rankOptions(ctx);
  const nameOf=(list:Choice[],id?:string|null)=>id?list.find(c=>c.value===id)?.label||'':'';
  const setIn=(r:PersonAmount,k:string)=>{const v=(r.settings as Record<string,unknown>|null|undefined)?.[k];return v!=null&&(k==='required_policy_ids'||!Array.isArray(v)||v.length>0);};
  const uses:Record<LineCol,(r:PersonAmount)=>boolean>={programme:r=>!!r.programme_id,ranks:r=>!!r.category_ids?.length,dates:r=>!!(r.starts_on||r.ends_on),days:r=>!!r.weekdays,hours:r=>!!r.start_time,clinics:r=>!!r.service_ids?.length,types:r=>!!r.assignment_type_ids?.length,
    ...Object.fromEntries(settingKeys.map(k=>[k,(r:PersonAmount)=>setIn(r,k)]))};
  const shown=new Set<LineCol>(allCols.map(c=>c[0]).filter(k=>rows.some(uses[k])));
  let page=0,query='';
  const on=()=>listed.input.checked;
  const cols=()=>allCols.filter(([k])=>settingKeys.includes(k)?(on()||anyLine)&&settingOn(k):on()&&EXTRA_COLS.includes(k)&&shown.has(k));
  // A quota line's own maximum and target sit beside its minimum, before its dates.
  const numCols=()=>cols().filter(([k])=>k==='maximum_amount'||k==='target_amount'),otherCols=()=>cols().filter(c=>!numCols().includes(c));
  // Columns “Add column” may still reveal.
  const addable=()=>allCols.filter(([k])=>!cols().some(c=>c[0]===k)&&(settingKeys.includes(k)?(on()||anyLine)&&k!=='maximum_amount':on()&&(EXTRA_COLS.includes(k)||k==='programme'||k==='dates')&&!shown.has(k)));
  // The line's number column: not on an allocation order (its place is its number) nor a range quota (the rule's two numbers).
  const num=()=>!!numberField&&!order&&lineHasNumber(ruleNow());
  const showProg=()=>on()&&shown.has('programme'),showDates=()=>!goal&&(!on()||shown.has('dates'));
  const changed=()=>wrap.dispatchEvent(new Event('change',{bubbles:true}));
  const body=el('div',{class:'pp-rows'}),head=el('div',{class:'pp-head','aria-hidden':'true'}),pager=el('div',{class:'dt-pager pp-pager'});
  const search=panelSearch('Find a line','Person or programme',undefined,'pp-search');
  const summary=el('span',{class:'muted'});
  const whoText=(r:PersonAmount)=>[nameOf(people,r.person_id),nameOf(programmes,r.programme_id)].filter(Boolean).join(' ');
  function rowNode(r:PersonAmount){
    const cells:HTMLElement[]=[];
    if(order)cells.push(el('span',{class:'pp-rank mono'},String(rows.indexOf(r)+1)));
    const person=select(who,people,r.person_id||'',!on(),anyone);person.input.addEventListener('change',()=>{r.person_id=person.input.value||null;});cells.push(person.wrap);
    if(showProg()){const prog=select('Programme',programmes,r.programme_id||'',false,'Any programme');prog.input.addEventListener('change',()=>{r.programme_id=prog.input.value||null;});cells.push(prog.wrap);}
    if(num()){const n=field(label(),'number',r.amount??'',{step:'any',...(kind===spread.id?gapLimits(lineSetting(ruleNow(),r,'mode')):{}),required:!on()&&!quota,...(on()||quota?{placeholder:opts.base!=null?String(opts.base):'Rule’s'}:{})});
      n.input.addEventListener('input',()=>{r.amount=n.input.value===''?null:Number(n.input.value);});cells.push(n.wrap);
      // Only these ranks: the supervisor may supervise those ranks, with no count.
      if(!lineHasNumber(ruleNow(),r)){n.input.value='';n.input.disabled=true;n.input.required=false;n.input.placeholder='—';n.input.title='No number: this line allows only its trainee ranks';}}
    for(const [k,text] of numCols())cells.push(settingCell(r,k,text));
    if(showDates()){const from=field('From','date',r.starts_on||''),until=field('Until (included)','date',r.ends_on||'');lastDayIncluded(until.input);
      from.input.addEventListener('change',()=>{r.starts_on=dateValue(from.input)||null;});until.input.addEventListener('change',()=>{r.ends_on=dateValue(until.input)||null;});cells.push(from.wrap,until.wrap);}
    for(const [k,text] of otherCols()){
      if(k==='hours'){const a=field('From time','text',r.start_time||'',{pattern:'([01][0-9]|2[0-3]):[0-5][0-9]',placeholder:'hh:mm'}),b=field('Until time','text',r.end_time||'',{pattern:'([01][0-9]|2[0-3]):[0-5][0-9]|24:00',placeholder:'hh:mm'});
        const sync=()=>{r.start_time=a.input.value||null;r.end_time=b.input.value||null;};a.input.addEventListener('change',sync);b.input.addEventListener('change',sync);
        cells.push(el('div',{class:'pp-hours'},a.wrap,b.wrap));continue;}
      if(settingKeys.includes(k)){cells.push(settingCell(r,k,text));continue;}
      const [choices,values,set]=k==='days'?[WEEKDAY_SHORT_LABELS.map((label,i)=>({value:String(i),label})),(r.weekdays||[]).map(String),(v:string[])=>{r.weekdays=v.length?v.map(Number).sort():null;}]
        :k==='clinics'?[services,r.service_ids||[],(v:string[])=>{r.service_ids=v;}]:k==='ranks'?[ranks,r.category_ids||[],(v:string[])=>{r.category_ids=v;}]:[types,r.assignment_type_ids||[],(v:string[])=>{r.assignment_type_ids=v;}];
      const p=multiPick(text,[...choices] as Choice[],values as string[],set as (v:string[])=>void,k==='days'?'Every day':'Any');
      cells.push(el('div',{class:'field pp-multi'},el('span',{class:'sr-only'},text),p.wrap));
    }
    const node=el('div',{class:'pp-row'},...cells);
    const remove=iconButton('Remove this line','trash',()=>{const at=rows.indexOf(r),pos=[...body.children].indexOf(node);removed.push([r,at]);rows.splice(at,1);draw();changed();
      // Keyboard flow: focus the next line's remove button (else Undo), and say Undo is there.
      (body.children[Math.min(pos,body.children.length-1)]?.querySelector<HTMLElement>('[aria-label="Remove this line"]')||undo).focus();
      announce(`Line removed. ${rows.length} left; Undo puts it back.`);},{class:'bare'});
    if(!order){node.append(remove);return node;}
    const i=rows.indexOf(r),up=iconButton('Move up','chevronUp',()=>move(r,-1),{class:'bare'}) as HTMLButtonElement,down=iconButton('Move down','chevronDown',()=>move(r,1),{class:'bare'}) as HTMLButtonElement;
    // Moving is by place in the whole order: off while a search shows only some lines.
    up.disabled=i===0||!!query.trim();down.disabled=i===rows.length-1||!!query.trim();
    node.append(el('span',{class:'pp-order'},up,down,remove));
    return node;
  }
  /** One of a line's own settings: people, ranks, the kind of limit or a number. Empty: the rule's. */
  function settingCell(r:PersonAmount,k:string,text:string):HTMLElement{
    const s=()=>(r.settings||{}) as Record<string,unknown>,put=(v:unknown)=>{r.settings={...s(),[k]:v} as LineSettings;};
    if(k==='required_policy_ids'){
      const policies=all(ctx,'policies'),ids:string[]=ruleNow().required_policy_ids||[];
      const choices=ids.map(value=>{
        const policy=policies.find(p=>p.id===value)||policies.find(p=>p.definition?.merged_ids?.includes(value));
        return {value,label:policy?labelOf(policy):'Earlier limit'};
      });
      const p=multiPick(text,choices,r.settings?.required_policy_ids??ids,put,'No required limits');
      return el('div',{class:'field pp-multi'},el('span',{class:'sr-only'},text),p.wrap);
    }
    if(k==='supervisor_conditions'){
      const b=conditionBuilder(ruleConditionFields(ctx).filter(f=>!SESSION_FIELDS.includes(f.key)),
        r.settings?.supervisor_conditions,{allOf:true,startEmpty:true,context:'rule'});
      b.root.addEventListener('change',()=>put(b.read()));
      return el('fieldset',{class:'field'},el('legend',{},text),b.root);}
    const choices=settingOptions(kind,k)??(k==='mode'?MODE_LABELS:undefined);
    if(choices){const m=select(text,settingChoices(choices),String(s()[k]??''),false,'As the rule');
      m.input.addEventListener('change',()=>{put(m.input.value||null);draw();});return m.wrap;}
    if(['overflow_maximum','maximum_amount','target_amount'].includes(k)){const base=ruleNow()[k];const n=field(text,'number',s()[k]==null?'':String(s()[k]),{min:0,max:k==='overflow_maximum'?100:100000,step:k==='overflow_maximum'?1:'any',placeholder:base!=null?String(base):'Rule’s'});
      n.input.addEventListener('input',()=>put(n.input.value===''?null:Number(n.input.value)));return n.wrap;}
    const p=multiPick(text,k.endsWith('category_ids')?ranks:people,(s()[k]||[]) as string[],v=>put(v.length?v:null),'As the rule');
    return el('div',{class:'field pp-multi'},el('span',{class:'sr-only'},text),p.wrap);
  }
  function move(r:PersonAmount,by:number){
    const i=rows.indexOf(r),j=i+by;if(j<0||j>=rows.length)return;
    [rows[i],rows[j]]=[rows[j],rows[i]];page=Math.floor(j/LINE_PAGE);draw();changed();
    // Keep focus on the moved line's arrow (the other one at either end).
    const moved=body.children[j-page*LINE_PAGE];
    (moved?.querySelector<HTMLButtonElement>(`[aria-label="${by<0?'Move up':'Move down'}"]:not(:disabled)`)||moved?.querySelector<HTMLButtonElement>('.pp-order button:not(:disabled)'))?.focus();
    announce(`Moved to place ${j+1} of ${rows.length}.`);
  }
  function draw(){
    const q=query.trim().toLocaleLowerCase(),match=rows.filter(r=>!q||whoText(r).toLocaleLowerCase().includes(q));
    const pages=Math.max(1,Math.ceil(match.length/LINE_PAGE));page=Math.min(page,pages-1);
    const titles=[...(order?['#']:[]),who,...(showProg()?['Programme']:[]),...(num()?[label()]:[]),...numCols().map(c=>c[1]),...(showDates()?['From','Until']:[]),...otherCols().map(c=>c[1])];
    head.replaceChildren(...titles.map(t=>el('span',{},t)),el('span',{}));
    // Choice columns grow to their widest choice (a select is capped in CSS), so a label is not cut while there is room.
    const template=[...(order?['28px']:[]),'minmax(150px,max-content)',...(showProg()?['minmax(130px,max-content)']:[]),...(num()?['minmax(80px,120px)']:[]),...numCols().map(()=>'minmax(80px,120px)'),...(showDates()?['minmax(128px,160px)','minmax(128px,160px)']:[]),
      ...otherCols().map(([k])=>k==='hours'?'minmax(170px,210px)':k==='overflow_maximum'?'minmax(80px,120px)':k==='mode'?'minmax(140px,max-content)':'minmax(110px,max-content)'),order?'104px':'32px'].join(' ');
    wrap.style.setProperty('--pp-cols',template);
    head.hidden=!rows.length;
    body.replaceChildren(...match.slice(page*LINE_PAGE,(page+1)*LINE_PAGE).map(rowNode));
    renderPager(pager,{show:pages>1,status:`${page*LINE_PAGE+1}–${Math.min((page+1)*LINE_PAGE,match.length)} of ${match.length}`,
      prevLabel:'Previous lines',nextLabel:'Next lines',hasPrevious:page>0,hasNext:page<pages-1,
      onPrevious:()=>{page--;draw();},onNext:()=>{page++;draw();}});
    search.hidden=rows.length<=LINE_PAGE;
    summary.textContent=rows.length?` · ${rows.length} ${rows.length===1?'line':'lines'}`:'';
    addCol.hidden=!addable().length;
    undo.hidden=!removed.length;undo.textContent=removed.length>1?`Undo remove (${removed.length})`:'Undo remove';
    add.replaceChildren(icon('plus'),on()||!personKinds?'Add a line':'Add a person');
  }
  search.addEventListener('input',()=>{query=search.value;page=0;draw();});
  // Removing a line is only a change to this form until it is saved: Undo puts the latest removed line back in its place.
  const removed:[PersonAmount,number][]=[];
  const undo=el('button',{type:'button',class:'button ghost small'},'Undo remove') as HTMLButtonElement;
  undo.addEventListener('click',()=>{const last=removed.pop();if(!last)return;const [r,at]=last;rows.splice(Math.min(at,rows.length),0,r);query='';search.value='';page=Math.floor(Math.min(at,rows.length-1)/LINE_PAGE);draw();changed();
    announce('Line put back.');(removed.length?undo:add).focus();});
  const add=button('Add a person',()=>{rows.push({person_id:null,service_ids:[],assignment_type_ids:[]} as unknown as PersonAmount);query='';search.value='';page=Math.floor((rows.length-1)/LINE_PAGE);draw();changed();
    requestAnimationFrame(()=>body.lastElementChild?.querySelector<HTMLElement>('select,input,button')?.focus());},'secondary small');
  // Notion's “+ property”: reveal a column no line uses yet.
  const addCol=opens(el('button',{type:'button',class:'button ghost small'},icon('plus'),'Add column') as HTMLButtonElement,'menu');
  addCol.addEventListener('click',()=>menu(addCol,'Add column',()=>addable().map(([k,text])=>({label:text,icon:'plus' as const,run:()=>{shown.add(k);draw();}}))));
  listed.input.addEventListener('change',draw);
  const hint=opts.hint||(goal?'':order?'Auto-schedule fills the first line’s sessions first, then the next. Use the arrows to change the order.'
    :kind==='block_quota'?'Each line is its own block with its own numbers. An empty number uses the rule’s.'
    :who==='Who counts'?'A line narrows the rule to some sessions and who counts (a person or ranks; empty: anyone it matches). An empty number uses the rule’s.'
    :who==='Supervisor'?'A line narrows the rule to one supervisor, or some sessions or ranks. An empty number uses the rule’s.'
    :'A line gives some people or sessions their own number. An empty number uses the rule’s.');
  const wrap=el('fieldset',{class:'span-2 pp-editor'},el('legend',{},goal?'Own targets':'Lines',summary),
    hint?el('p',{class:'hint'},hint):'',...(lineKinds?[listed.wrap]:[]),search,el('div',{class:'pp-grid'},head,body),pager,el('div',{class:'pp-actions'},add,addCol,undo));
  draw();
  const clean=(r:PersonAmount):PersonAmount=>{const o:Record<string,unknown>={};
    if(r.person_id)o.person_id=r.person_id;if(on()&&r.programme_id)o.programme_id=r.programme_id;if(numberField&&(order||num()&&lineHasNumber(ruleNow(),r))&&r.amount!=null&&!Number.isNaN(r.amount))o.amount=r.amount;
    if(!goal){if(r.starts_on)o.starts_on=r.starts_on;if(r.ends_on)o.ends_on=r.ends_on;}
    if(on()){if(r.category_ids?.length)o.category_ids=r.category_ids;if(r.weekdays?.length)o.weekdays=r.weekdays;if(r.start_time&&r.end_time){o.start_time=r.start_time;o.end_time=r.end_time;}if(r.service_ids?.length)o.service_ids=r.service_ids;if(r.assignment_type_ids?.length)o.assignment_type_ids=r.assignment_type_ids;}
    if(readOnlySpread&&r.settings)o.settings={...r.settings};
    if(on()||anyLine){const own=Object.fromEntries(settingKeys.filter(k=>setIn(r,k)&&cols().some(c=>c[0]===k)).map(k=>[k,(r.settings as Record<string,unknown>)[k]]));if(Object.keys(own).length)o.settings=own as LineSettings;}
    return o as PersonAmount;};
  // A spread line can set a gap or dates for every supervisor. Leave wholly empty rows out.
  const read=()=>{const out=rows.map(clean).filter(r=>Object.keys(r).some(k=>kind===spread.id||!['amount','starts_on','ends_on'].includes(k)));
    if(order){const n=orderAmounts(out.length);out.forEach((r,i)=>{r.amount=n[i];});}
    return out;};
  // `redraw`: the rule's own settings changed (a range, a supervision mode): the number and placeholders follow.
  return {wrap,read,listed:()=>on()&&read().length>0,redraw:draw};
}
/** Protect an academic calendar entry: a mandatory restriction for the programme (optionally some cohorts or rotation
 *  types) on the entry's dates and chosen days and hours. Approved like any rule; an updated version replaces the old one. */
const OWN_FIELDS=['programme_ids','cohort_ids','rotation_type_ids'];
export function protectTimeForm(ctx:Context,entry:Row,existing?:Row){
  if(!existing?.definition)return protectionFactForm(ctx,entry,existing);
  const rule=existing?.definition?.rule,lines:Row[]=existing?.definition?.scope?.conditions?.conditions||[];
  // The form's own fields read their absolute values, plain or typed; everything else (a relative one too) is kept.
  const owned=ownLines(lines as never,OWN_FIELDS),valuesOf=owned.values;
  const programme=labelOf(lookup(ctx,'programmes',entry.programme_id));
  formDialog(existing?'Update protected time':'Protect this time',`${labelOf(entry)} · ${programme} · ${formatDate(entry.starts_on)} – ${formatDate(entry.ends_on)} (not included)`,form=>{
    const days=multi('Protected days',weekdayOptions(),(rule?.weekdays||[0,1,2,3,4,5,6]).map(String));
    const from=field('From · local time','text',rule?.start_time||'00:00',{required:true,pattern:'([01][0-9]|2[0-3]):[0-5][0-9]'});
    const until=field('Until · local time','text',rule?.end_time||'24:00',{required:true,pattern:'([01][0-9]|2[0-3]):[0-5][0-9]|24:00'});
    const cohorts=multi('Only these cohorts (optional)',options(all(ctx,'cohorts').filter(c=>c.programme_id===entry.programme_id)),valuesOf('cohort_ids'),'Every cohort');
    const types=multi('Only on these rotation types (optional)',options(all(ctx,'rotation_types')),valuesOf('rotation_type_ids'),'Any rotation');
    const source=area('Source or departmental decision',existing?.source||`Academic calendar: ${labelOf(entry)}`);source.input.required=true;source.input.minLength=3;source.input.maxLength=500;
    // A protected-time rule may carry more than this form sets (lines for people, clinics, other conditions): all kept.
    const d=existing?.definition,kept=(d?.scope?.conditions?.match||'all')==='all'?owned.kept as unknown as Row[]:[];
    const extra=(d?.per_person?.length||0)+kept.length+Object.entries(d?.scope||{}).filter(([k,v])=>!['conditions','weekdays','start_time','end_time'].includes(k)&&(Array.isArray(v)?v.length:v)).length;
    form.append(note(`Keeps people in ${programme} off duty at these times, checked on the day of each duty (their programme, cohort and rotation then). It is mandatory once an approver activates it${existing?', and replaces the protected time now in force':''}.`),
      ...(extra?[note(`Its other settings (${plural(extra,'more setting')}, such as lines or clinics) are kept. Change those on the Rules page.`)]:[]),
      days.wrap,from.wrap,until.wrap,cohorts.wrap,types.wrap,source.wrap);
    return async()=>{
      const weekdays=days.values().map(Number);if(!weekdays.length)throw new Error('Choose at least one day.');
      if((d?.scope?.conditions?.match||'all')!=='all')throw new Error('This protected time uses “or” conditions. Change it on the Rules page.');
      const who:Conditions['conditions']=[{field:'programme_ids',op:'any',values:[entry.programme_id]}];
      if(cohorts.values().length)who.push({field:'cohort_ids',op:'any',values:cohorts.values()});
      if(types.values().length)who.push({field:'rotation_type_ids',op:'any',values:types.values()});
      const base=d?structuredClone(d):{schema_version:1,exception_allowed:false,scope:{}};
      await command('policy.create',{name:existing?.name||`Protected time · ${labelOf(entry)}`.slice(0,160),owner:existing?.owner||String((ctx.me.department as Row|undefined)?.name||programme),source:source.input.value,
        starts_on:entry.starts_on,ends_on:entry.ends_on,active:true,definition:{...base,severity:'mandatory',replaces_id:undefined,merged_ids:[],
          scope:{...base.scope,conditions:{match:'all',conditions:[...who,...kept]}},rule:{...(base.rule||{}),kind:'restriction',weekdays,start_time:from.input.value,end_time:until.input.value,leave_buffer_days:base.rule?.leave_buffer_days??null},calendar_entry_id:entry.id}});
      if(existing?.status==='proposed')await command('policy.decline',{reason:'Replaced by an updated protected-time proposal'},existing.id,existing.revision);
      notify(existing?'Update proposed. Once approved it replaces the protected time in force.':'Protected time proposed. An approver activates it.');await ctx.refresh();
    };
  },existing?'Propose update':'Propose protected time');
}
/** The protected-time rule made from an academic calendar entry (the newest one not retired), if any. */
export const protectedTimeRule=(ctx:Context,entryId:string)=>all(ctx,'policies').filter(p=>p.definition?.calendar_entry_id===entryId&&p.status!=='retired')
  .sort((a,b)=>String(b.created_at||'').localeCompare(String(a.created_at||'')))[0];
/** Calendar dates describe an academic block; its protection is an independently reviewed child record. */
export function calendarProtectionPanel(ctx:Context,entry:Row){
  dockPanel({key:'calendar-protection',title:'Protected time',sub:labelOf(entry),width:640,build:({body})=>{
    const load=async()=>{
      body.replaceChildren(skeleton('lines','Loading protected time…'));
      try{
        const {protections}=await get<{protections:Row[]}>(`/api/programme-calendar-entries/${entry.id}/protections`);
        if(!body.isConnected)return;
        const can=(...keys:string[])=>ctx.permits(...keys),pending=protections.filter(f=>f.status==='proposed');
        const changed=async()=>{await ctx.refresh();await load();};
        const decide=(f:Row,action:string,title:string,text:string,label:string)=>confirmAction(title,text,async reason=>{
          await command(`calendar.protection.${action}`,{reason},f.id,f.revision);notify('Protected time '+(action==='undo'?'restored or undone':action)+'.');await changed();},label);
        const legacy=protectedTimeRule(ctx,entry.id),active=protections.filter(f=>f.status==='active');
        body.replaceChildren(note(active.length||legacy?.status==='active'?'Approved protection keeps the programme off duty at its stated times. Calendar names and descriptions can change separately. Retire or undo protection before moving the calendar dates or programme.'
          :'These calendar dates do not keep anyone off duty until protection is independently approved.'));
        if(legacy)body.append(el('div',{class:'actions'},statusBadge(legacy.status,'Protected time · '+legacy.status),
          can(CAPABILITY.COORDINATOR,CAPABILITY.ADMIN)?formButton('Update protected time',()=>protectTimeForm({...ctx,refresh:changed},entry,legacy),'secondary small'):''));
        if(can(CAPABILITY.COORDINATOR,CAPABILITY.ADMIN)&&entry.kind==='academic_block'&&!legacy)body.append(formButton('Add protection',()=>protectionFactForm({...ctx,refresh:changed},entry),'secondary small'));
        if(!protections.length&&!legacy)body.append(emptyLine('No protection recorded.'));
        const rows=protections.map(f=>{
          const l=f.data.line as RuleLine,summary=`${(l.weekdays||[]).length===7?'Every day':weekdayNames(l.weekdays||[])} · ${l.start_time}–${l.end_time}`;
          const dates=dateUnits([formatDate(l.starts_on||entry.starts_on),'– '+formatDate(lastIncludedDate(l.ends_on||entry.ends_on))]);
          const linked=!!f.migration_proposal_id,own=f.proposed_by===ctx.me.identity_id,actions=[];
          if(f.status==='active'&&can(CAPABILITY.COORDINATOR,CAPABILITY.ADMIN)&&!pending.some(p=>p.replaces_id===f.id))actions.push(formButton('Change…',()=>protectionFactForm({...ctx,refresh:changed},entry,f),'secondary small'));
          if(!linked&&f.status==='proposed'){
            if(can(CAPABILITY.APPROVER)&&mayDecide(ctx.me,'rule.activate',own))actions.push(formButton('Review',()=>ruleReview({...f,name:'Protected time · '+labelOf(entry)},true,true,changed,
              (kind,id)=>labelOf(all(ctx,kind).find(r=>r.id===id)),ctx.me.organisation.timezone,false,[],'Protected time · '+labelOf(entry),summary,ctx,'calendar.protection'),'primary small'));
            if(own&&can(CAPABILITY.COORDINATOR,CAPABILITY.ADMIN))actions.push(formButton('Withdraw',()=>decide(f,'undo','Withdraw protection','It never applies; the proposal remains in history.','Withdraw'),'ghost small'));
            else if(can(CAPABILITY.APPROVER,CAPABILITY.COORDINATOR,CAPABILITY.ADMIN))actions.push(formButton('Decline',()=>decide(f,'decline','Decline protection','The approved protection remains as it is.','Decline'),'ghost small'));
          }
          if(!linked&&f.status==='active'&&can(CAPABILITY.APPROVER))actions.push(formButton('Retire',()=>decide(f,'retire','Retire protection','It stops applying. The approved record stays in history.','Retire'),'ghost small'),
            formButton('Undo',()=>decide(f,'undo','Undo protection','Restore its predecessor, if any. The decision stays in history.','Undo'),'ghost small'));
          if(!linked&&f.status==='retired'&&f.approved_by&&can(CAPABILITY.APPROVER)&&!protections.some(p=>p.replaces_id===f.id&&['active','proposed'].includes(p.status)))
            actions.push(formButton('Restore',()=>decide(f,'undo','Restore protection','It applies again with its previously approved details.','Restore'),'ghost small'));
          return [el('span',{},summary,el('small',{class:'muted'},conditionsText(l.who,(key,id)=>{const kind=RULE_FIELDS.find(x=>x.key===key)?.kind;return tagLabel(ctx,id)||(kind?labelOf(all(ctx,kind).find(r=>r.id===id)):id);})||'Programme members')),
            dates,statusBadge(f.status,f.status==='active'&&f.on===false?'Off':undefined),el('div',{class:'actions'},...actions),f.reason||''];
        });
        if(rows.length)body.append(table(['Protection','Dates','State','Actions','Decision reason'],rows));
        if(protections.some(f=>f.migration_proposal_id))body.append(button('View department proposal',()=>ctx.navigate('rules?simplify=true'),'secondary small'));
      }catch(e){if(body.isConnected)body.replaceChildren(note((e as Error).message,'error',e),button('Try again',load,'secondary small'));}
    };
    void load();
  }});
}
function protectionFactForm(ctx:Context,entry:Row,existing?:Row){
  const base:RuleLine=existing?structuredClone(existing.data.line):{id:crypto.randomUUID(),who:{match:'all',conditions:[{field:'programme_ids',op:'any',values:[entry.programme_id]}]},
    where:null,weekdays:[0,1,2,3,4,5,6],start_time:'00:00',end_time:'24:00',starts_on:entry.starts_on,ends_on:entry.ends_on,numbers:{apply:{value:null,level:'mandatory'}},settings:{restriction:{leave_buffer_days:null}},calendar_entry_id:entry.id,note:''};
  formDialog(existing?'Change protected time':'Protect this time',`${labelOf(entry)} · independently approved before applying`,form=>{
    const fields=ruleConditionFields(ctx),who=conditionBuilder(fields.filter(f=>!SESSION_FIELDS.includes(f.key)),base.who,{allOf:true,startEmpty:true,context:'rule'}),
      where=conditionBuilder(fields.filter(f=>SESSION_FIELDS.includes(f.key)),base.where,{allOf:true,startEmpty:true,context:'rule'});
    const days=multi('Protected days',weekdayOptions(),(base.weekdays||[0,1,2,3,4,5,6]).map(String)),start=field('From · local time','text',base.start_time,{required:true,pattern:'([01][0-9]|2[0-3]):[0-5][0-9]'}),
      end=field('Until · local time','text',base.end_time,{required:true,pattern:'([01][0-9]|2[0-3]):[0-5][0-9]|24:00'});
    const first=field('First protected day','date',base.starts_on||entry.starts_on,{required:true,min:entry.starts_on,max:lastIncludedDate(entry.ends_on)}),
      last=field('Last protected day (included)','date',base.ends_on||entry.ends_on,{required:true,min:entry.starts_on,max:lastIncludedDate(entry.ends_on)});lastDayIncluded(last.input);
    const reason=area('Reason','');reason.input.required=true;reason.input.minLength=3;reason.input.maxLength=500;
    form.append(note('Keeps the matching programme members off duty. Another authorised person reviews and activates this proposal.'),
      part('Who','',who.root),part('Where','',where.root),days.wrap,start.wrap,end.wrap,dateRange('Protected dates',first,last),reason.wrap);
    return async()=>{
      if(!days.values().length)throw new Error('Choose at least one protected day.');
      const line={...base,who:who.read(),where:where.read(),weekdays:days.values().map(Number),start_time:start.input.value,end_time:end.input.value,starts_on:dateValue(first.input),ends_on:dateValue(last.input)};
      delete line.measure;delete line.period;delete line.mode;
      await command('calendar.protection.propose',{kind:'protected_time',calendar_entry_id:entry.id,person_id:existing?.person_id||null,catalogue_id:existing?.data.catalogue_id||'protected_time',
        catalogue_version:existing?.data.catalogue_version??1,line,on:existing?.on??true,...(existing?{replaces_id:existing.id,expected_revision:existing.revision}:{}),reason:reason.input.value});
      notify('Protected time proposed. Another approver activates it.');await ctx.refresh();
    };
  },'Propose protected time');
}
const PATTERN_KINDS=['run_length','days_off_run','weekend_shape','shift_succession','together_apart','duty_alternation'];
/** Settings for the work-pattern rules (advisory: they guide auto-schedule and the score, never block). Returns the rule reader. */
function patternFields(ctx:Context,kind:string,config:HTMLElement,given:Record<string,any>={}):()=>Record<string,unknown>{
  const types=options(all(ctx,'assignment_types')),num=(f:{input:{value:string}})=>Number(f.input.value);
  const help=(text:string)=>note(text);
  if(kind==='duty_alternation'){
    const unit=select('Alternation unit',[{value:'day',label:'Whole day (AM + PM together)'},{value:'session',label:'Each session'}],given.alternation_unit==='session'?'session':'day');
    const starts=field('Sequence starts on','date',given.sequence_starts_on||'');
    const tolPct=field('Fair rotation tolerance (%)','number',given.tolerance_percent??'',{min:0,max:MAX_SCORE_INPUT,step:'any',placeholder:'0'});
    const tolUnits=field('Fair rotation tolerance (turns)','number',given.tolerance_units??'',{min:0,max:MAX_SCORE_INPUT,step:'any',placeholder:'Strict'});
    const leadOnly=check('Team lead opportunities only',!!given.lead_only,'On: alternate who is named team lead. Off: alternate who is assigned to the clinic or duty.');
    const groupFields=ruleConditionFields(ctx).filter(f=>!SESSION_FIELDS.includes(f.key));
    const list=el('div',{class:'form-grid span-2'});
    const groups:{read:()=>Conditions|null;node:HTMLElement}[]=[];
    const redrawGroups=()=>{
      list.replaceChildren(...groups.map((item,i)=>{
        const head=item.node.querySelector<HTMLElement>('[data-tier-label]');
        if(head)head.textContent=`Priority ${i+1}`;
        const up=item.node.querySelector<HTMLButtonElement>('[data-tier-up]');
        const down=item.node.querySelector<HTMLButtonElement>('[data-tier-down]');
        if(up)up.disabled=i===0;
        if(down)down.disabled=i===groups.length-1;
        return item.node;
      }));
    };
    const addGroup=(initial:Conditions|null=null)=>{
      const builder=conditionBuilder(groupFields,initial,{allOf:true,startEmpty:false,context:'rule'});
      const tierLabel=el('strong',{'data-tier-label':''},'');
      const move=(delta:number)=>{
        const idx=groups.findIndex(g=>g.node===node);
        const next=idx+delta;
        if(idx<0||next<0||next>=groups.length)return;
        const [moved]=groups.splice(idx,1);
        groups.splice(next,0,moved);
        redrawGroups();
        list.dispatchEvent(new Event('change',{bubbles:true}));
      };
      const up=button('Up',()=>move(-1),'ghost small',{'data-tier-up':''});
      const down=button('Down',()=>move(1),'ghost small',{'data-tier-down':''});
      const remove=button('Remove',()=>{
        const idx=groups.findIndex(g=>g.node===node);
        if(idx>=0)groups.splice(idx,1);
        redrawGroups();
        list.dispatchEvent(new Event('change',{bubbles:true}));
      },'ghost small');
      const node=el('div',{class:'span-2 audience-conditions'},el('div',{class:'actions'},tierLabel,up,down,remove),builder.root);
      groups.push({read:builder.read,node});
      redrawGroups();
    };
    if(Array.isArray(given.priority_groups))for(const item of given.priority_groups)addGroup(item as Conditions);
    const addTier=button('Add priority group',()=>{addGroup(null);list.dispatchEvent(new Event('change',{bubbles:true}));},'secondary small');
    const priorityField=el('fieldset',{class:'multi-field span-2'},el('legend',{},'Priority groups in order (optional)'),
      help('Optional rank or tag tiers; only the highest tier with an eligible available person competes.'),list,addTier);
    leadOnly.wrap.classList.add('span-2');
    config.append(unit.wrap,starts.wrap,tolPct.wrap,tolUnits.wrap,leadOnly.wrap,priorityField,
      help('Whole day keeps AM and PM sessions on the same local day with one person and counts them as one turn.'));
    return ()=>({
      kind,alternation_unit:unit.input.value,sequence_starts_on:dateValue(starts.input)||null,
      tolerance_percent:optionalNumber(tolPct.input)??0,tolerance_units:optionalNumber(tolUnits.input),
      lead_only:leadOnly.input.checked,priority_groups:groups.map(g=>g.read()).filter((c):c is Conditions=>c!==null),
    });
  }
  if(kind==='run_length'){
    const min=field('Shortest run (days in a row)','number',2,{min:2,max:7,step:1}),max=field('Longest run (days in a row)','number','',{min:1,max:31,step:1});
    config.append(min.wrap,max.wrap,help('Counts the days a matching duty starts on. Leave one box empty to set only the other. Example: at least 2 and at most 5 avoids single isolated days and long stretches.'));
    return ()=>({kind,minimum:optionalNumber(min.input),maximum:optionalNumber(max.input)});
  }
  if(kind==='days_off_run'){
    const min=field('Days off together (at least)','number',2,{required:true,min:2,max:7,step:1});
    config.append(min.wrap,help('A break between working days should last at least this many days, so people get proper rest instead of single days off.'));
    return ()=>({kind,minimum:num(min)});
  }
  if(kind==='weekend_shape'){
    const shape=select('Shape of the weekend',[{value:'complete',label:'Whole weekend: work every weekend day or none'},{value:'identical_types',label:'Same duty on each weekend day worked'}],'complete');
    const own=departmentWeekend(2),first=select('Weekend starts',weekdayOptions(),String(own.weekend_start)),length=field('Weekend length in days','number',own.weekend_days,{required:true,min:2,max:3,step:1});
    shape.wrap.classList.add('span-2');config.append(shape.wrap,first.wrap,length.wrap,help('Uses the day each duty starts. A night that starts on Friday counts as Friday.'));
    return ()=>({kind,shape:shape.input.value,weekend_start:num(first),weekend_days:num(length)});
  }
  if(kind==='shift_succession'){
    const mode=select('Preference',[{value:'forward',label:'Forward rotation: never an earlier duty the day after a later one'},{value:'avoid',label:'Avoid one duty soon after another'},{value:'rest_after_series',label:'Rest after a run of these duties'}],'forward');
    const order=[0,1,2,3].map(i=>select(['Earliest duty','Next duty','Next duty','Latest duty'][i],types,'',i<2,'Not used'));
    const from=multi('After these duties',types),to=multi('Avoid these duties',types);
    const within=field('Within this many days','number',1,{required:true,min:1,max:3,step:1});
    const series=field('Run of at least (days)','number',2,{required:true,min:1,max:7,step:1}),rest=field('Then days off','number',2,{required:true,min:1,max:3,step:1});
    const orderBox=el('div',{class:'span-2 form-grid'},...order.map(o=>o.wrap)),avoidBox=el('div',{class:'span-2 form-grid'},from.wrap,to.wrap,within.wrap),seriesBox=el('div',{class:'span-2 form-grid'},series.wrap,rest.wrap);
    const explain=help('');
    const sync=()=>{const m=mode.input.value;orderBox.hidden=m!=='forward';avoidBox.hidden=m==='forward';to.wrap.hidden=within.wrap.hidden=m!=='avoid';seriesBox.hidden=m!=='rest_after_series';
      for(const o of order.slice(0,2))o.input.required=m==='forward';within.input.disabled=m!=='avoid';series.input.disabled=rest.input.disabled=m!=='rest_after_series';
      explain.textContent=m==='forward'?'Order the duties from earliest to latest (e.g. morning, evening, night). Moving later from one day to the next is fine; moving earlier is avoided.'
        :m==='avoid'?'Example: after an evening duty, avoid a morning duty within 2 days.':'Example: after 3 or more evenings in a row, keep the next 2 days off.';};
    mode.input.addEventListener('change',sync);mode.wrap.classList.add('span-2');config.append(mode.wrap,orderBox,avoidBox,seriesBox,explain);sync();
    return ()=>{const m=mode.input.value;return {kind,mode:m,type_order:m==='forward'?order.map(o=>o.input.value).filter(Boolean):[],
      from_type_ids:m==='forward'?[]:from.values(),to_type_ids:m==='avoid'?to.values():[],within_days:num(within),series_length:num(series),rest_days:num(rest)};};
  }
  const mode=select('Preference',[{value:'apart',label:'Keep apart: not on the same day'},{value:'together',label:'Keep together: on the same days'}],'apart');
  const level=select('Counts as together when',[{value:'day',label:'On duty the same day'},{value:'session',label:'In the same session'}],'day');
  const people=multi('People (2 to 10)',peopleChoices(ctx));people.wrap.classList.add('span-2');
  config.append(mode.wrap,level.wrap,people.wrap,help('Set by a coordinator and activated by an approver. Only planners see this rule; the people named are never told about each other.'));
  return ()=>({kind,mode:mode.input.value,level:level.input.value,person_ids:people.values()});
}
/** Step one of Propose rule: rule kinds as cards, none chosen until the person chooses (#4578). The hidden input keeps the
 *  form's existing value/change contract. */
function ruleTypeCards(kinds:string[]){
  const input=el('input',{type:'hidden',value:''}) as HTMLInputElement;
  const wrap=el('fieldset',{class:'multi-field span-2 rule-cards',role:'radiogroup','aria-label':'Rule type'},el('legend',{},'Rule type'),
    // Said above the cards: at their end, where a group's message goes by itself, it stands far below the first card that gets the focus.
    el('small',{class:'field-error',id:'rule-type-problem','data-auto':'',hidden:true}));
  for(const {name:group,kinds:list} of RULE_TOPICS){
    const cards=RULE_KINDS.filter(k=>list.includes(k[0])&&kinds.includes(k[0]));
    if(!cards.length)continue;
    wrap.append(el('div',{class:'rule-card-group'},el('span',{class:'rule-card-label'},group),el('div',{class:'rule-card-grid'},...cards.map(([value,name,desc,eg])=>{
      const radio=el('input',{type:'radio',name:'rule-kind',value,'aria-label':name,required:true}) as HTMLInputElement;
      radio.addEventListener('change',()=>{if(radio.checked){input.value=value;input.dispatchEvent(new Event('change',{bubbles:true}));}});
      return el('label',{class:'rule-card'},radio,el('span',{class:'rule-card-text'},el('strong',{},name),el('span',{},desc),el('small',{},'e.g. '+eg)));
    }))));
  }
  const choose=(value:string)=>{const r=wrap.querySelector<HTMLInputElement>(`input[value="${value}"]`);if(r){r.checked=true;input.value=value;}};
  wrap.append(input);
  return {wrap,input,choose};
}
/** Rule scope the planner already knows (person, duty, clinic, place, weekday) is filled in; the approval route is unchanged. */
/** Everything a rule's conditions can filter on, with this department's records as the choices. */
/** Who may lead a duty type: the person fields of the rule conditions. */
// Without tags: who may lead is checked on each session's frozen duty type, which rules' tag resolution does not reach.
export const leadConditionFields=(ctx:Context)=>ruleConditionFields(ctx,false).filter(f=>!SESSION_FIELDS.includes(f.key));
export const ruleConditionFields=(ctx:Context,tags=true):ConditionField[]=>RULE_FIELDS.map(f=>({key:f.key,label:f.label,creatable:f.value_kind==='tags',group:SESSION_FIELDS.includes(f.key)?'What · duties':'Who · people',
  // Tags that label the field's kind are offered with its records (a tags line offers tags labelling people).
  choices:[...(f.kind==='people'?peopleChoices(ctx):f.kind?options(all(ctx,f.kind)):[]),...(tags?tagChoices(ctx,f.key):[])],
  // A date set line may narrow to some of its named entries (Eid al-Fitr, National Day).
  ...(f.kind==='date_sets'?{entries:(ids:string[])=>entryChoices(all(ctx,'date_sets').filter(r=>ids.includes(r.id)))}:{}),
  // The Tag field with no tags yet says so, with the way to make some (Configuration › Tags).
  ...(f.key==='tags'?{empty:{text:'No tags yet',action:ctx.permits(CAPABILITY.ADMIN,CAPABILITY.COORDINATOR)?{label:'Create tags',run:()=>ctx.navigate('configuration/tags')}:undefined}}:{})}));
export type RuleScope={cohort_id?:string;workspace_id?:string;starts_on?:string;ends_on?:string;person_id?:string;assignment_type_id?:string;service_ids?:string[];location_id?:string;weekdays?:string[];title?:string;kind?:string;merged_ids?:string[];
  /** Prefill: the rule's own settings (e.g. a preference converted to a goal) and its conditions. */rule?:Record<string,any>;conditions?:Conditions|null};
/** Add rule: type first, then its settings (a quota's Limits), who and when, source; an approver activates it. */
export async function policyForm(ctx:Context,rotationTypeId='',scope:RuleScope={}){
  // A new rule starts with the earliest rota still being planned that has already begun (so the rota being planned is
  // covered from its first day), else today. A rota-scoped rule passes its own dates. The query asks only for rotas
  // running across today (ends after it, starts before it), so newer rotas cannot push the one being planned off the page.
  const day=departmentToday();
  const planningStart=()=>readOutcome(async()=>{
    const {workspaces}=await get<{workspaces:Row[]}>(`/api/workspaces?limit=100&current_only=true&start=${day}&end=${day}`);
    return workspaces.filter(w=>['draft','submitted','approved'].includes(w.status)&&w.starts_on<day&&w.ends_on>day)
      .sort((a,b)=>a.starts_on.localeCompare(b.starts_on))[0];
  });
  const [catalogue,planning]=await Promise.all([request<{rule_kinds:string[];always_mandatory_kinds:string[]}>('/api/policies/capabilities'),
    scope.starts_on?null:planningStart()]);
  formDialog('Add rule','Proposed first: an approver who did not propose it activates it.',form=>{
    const name=field('Rule title','text',scope.title||'',{required:true}),owner=field('Policy owner','text',String((ctx.me.department as Row|undefined)?.name||''),{required:true});
    const source=area('Source or departmental decision','');source.input.required=true;source.input.placeholder='e.g. Department meeting, 12 Sept 2026 — agreed by the chair';source.input.minLength=3;source.input.maxLength=500;
    const start=field('Effective from','date',scope.starts_on||'',{required:true}),end=field('Effective until (included)','date',scope.ends_on||'');lastDayIncluded(end.input);
    const startsWith=el('div',{class:'span-2 hint',hidden:true});
    const showStart=(result:Awaited<ReturnType<typeof planningStart>>)=>{
      startsWith.replaceChildren();startsWith.hidden=false;
      if(result.status==='unavailable'){
        startsWith.append(unavailableNote('the suggested start date',result.error,{what:'the suggested start date',
          after:'Enter an effective date or retry.',retry:()=>void planningStart().then(next=>{
            if(alive(form)&&!start.input.value.trim())showStart(next);
          }).catch(reportError)}));
        return;
      }
      const from=result.data;
      setDateValue(start.input,from?.starts_on||day);
      start.input.dispatchEvent(new Event('change'));
      startsWith.hidden=!from;
      if(from)startsWith.textContent=`From the first day of ${from.name||'the rota being planned'}.`;
    };
    if(planning)showStart(planning);
    start.input.addEventListener('change',()=>{startsWith.hidden=true;startsWith.replaceChildren();});
    const severity=select('Classification',[{value:'mandatory',label:'Mandatory constraint'},{value:'advisory',label:'Advisory preference'}],'mandatory');
    // How much an advisory rule weighs against other advisory rules (Configuration › Auto-schedule & scoring sets the multipliers).
    const strength=select('Advisory strength',STRENGTHS,'medium');
    const syncStrength=()=>{strength.wrap.hidden=severity.input.value!=='advisory';};severity.input.addEventListener('change',syncStrength);
    const allowed=check('Exceptions allowed with approval',false,'A person may get a dated exception, approved separately.');
    // A fixed classification or a safety rule's refusal of exceptions remains part of the review.
    for(const input of [severity.input,allowed.input])input.dataset.reviewDisabled='true';
    const scopeDays=multi('Weekdays',weekdayOptions(),scope.weekdays||['0','1','2','3','4','5','6']);
    const scopeStart=field('Starts at','text','00:00',{required:true,pattern:'([01][0-9]|2[0-3]):[0-5][0-9]'}),scopeEnd=field('Ends at','text','24:00',{required:true,pattern:'(([01][0-9]|2[0-3]):[0-5][0-9]|24:00)'});
    // Who and which sessions: the same condition builder as announcements. What the planner already knows is filled in.
    const fields=ruleConditionFields(ctx),personFields=fields.filter(f=>!SESSION_FIELDS.includes(f.key));
    const given=scopeAsConditions({person_id:scope.person_id,assignment_type_id:scope.assignment_type_id,service_ids:scope.service_ids,location_id:scope.location_id,rotation_type_id:rotationTypeId||null});
    let conditions=conditionBuilder(fields,scope.conditions!==undefined?scope.conditions:scope.cohort_id?{match:'all',conditions:[...(given?.conditions||[]),{field:'cohort_ids',op:'any',values:[scope.cohort_id]}]}:given,{context:'rule'});
    const who=el('div',{class:'span-2 audience-conditions scope-who-what'},el('h4',{},'Who & what'),conditions.root);
    // A balance goal's Scope is people only (what it counts is chosen on the goal): offer only the person fields.
    let peopleOnly=false;
    const scopeFields=(only:boolean)=>{if(only===peopleOnly)return;peopleOnly=only;const kept=conditions.read();
      conditions=conditionBuilder(only?personFields:fields,only?withoutFields(kept,SESSION_FIELDS):kept,{context:'rule'});who.replaceChildren(el('h4',{},only?'Who':'Who & what'),conditions.root);};
    const when=el('div',{class:'span-2 scope-when'},el('h4',{},'When'),scopeDays.wrap,el('div',{class:'scope-times'},scopeStart.wrap,scopeEnd.wrap));
    const matching=el('span',{class:'muted','data-people-now':''});
    // Staffing combinations are authored on a People per session line.
    const type=ruleTypeCards(catalogue.rule_kinds.filter(kind=>kind!==STAFFING_COMBINATION_KIND&&kind!=='handover_overlap'));
    // A rule type chosen before opening (quick-start cards) is picked once the form is wired up. No change event:
    // a choice made for the person is not an unsaved edit, so Escape still closes the untouched form.
    if(scope.kind)queueMicrotask(()=>{const r=type.wrap.querySelector<HTMLInputElement>(`input[value="${scope.kind}"]`);if(r){type.choose(scope.kind!);render();sayScope();setTimeout(()=>{if(config.offsetParent)config.scrollIntoView({block:'start'});},60);}});
    const config=el('div',{class:'span-2 form-grid'});let readRule=()=>({} as Record<string,unknown>),readPeople=():PersonAmount[]=>[],readListed=()=>false;
    let unsupported='';
    function render(){unsupported='';queueMicrotask(syncStrength);config.replaceChildren();const value=type.input.value;severity.input.disabled=false;allowed.input.disabled=false;readPeople=()=>[];readListed=()=>false;
      if(!value){config.dataset.step='Settings';config.append(el('p',{class:'hint span-2'},'Choose a rule type first: its settings appear here.'));readRule=()=>({kind:''});return;}
      if(catalogue.always_mandatory_kinds.includes(value)){
        severity.input.value='mandatory';severity.input.disabled=true;
      }
      config.dataset.step=value==='block_quota'?'Limits':'Settings';
      if(RULE_HELP[value])config.append(el('p',{class:'hint span-2 rule-help'},RULE_HELP[value]));
      when.hidden=value==='balance_goal';  // a goal counts whole days; what it counts is chosen in its sentence
      scopeFields(value==='balance_goal');
      if(value==='allocation_preference'||value==='allocation_overtime'){
        const given=scope.rule?.kind==='allocation_preference'?scope.rule:{};
        severity.input.value='advisory';severity.input.disabled=value==='allocation_overtime';allowed.input.checked=false;allowed.input.disabled=true;
        const caps=multi('Required overtime limits',options(all(ctx,'policies').filter(p=>p.definition&&(p.definition.rule.kind==='block_quota'&&['maximum','range'].includes(p.definition.rule.comparison)||['forbidden_transition','max_consecutive_weekends'].includes(p.definition.rule.kind))&&(catalogue.always_mandatory_kinds.includes(p.definition.rule.kind)||p.definition.severity==='mandatory'))));
        const priority=field('Allocation priority','number',given.priority??0,{min:-100,max:100,step:1,required:true});
        const overtimePriority=field('Overtime priority','number',given.overtime_priority??0,{min:-100,max:100,step:1,required:true});
        const sessionPriority=field('Session selection priority','number',given.session_priority??0,{min:-100,max:100,step:1,required:true});
        const orderScope=select('Mandatory order scope',[{value:'location',label:'Within each location'},{value:'department',label:'Across department'}],given.order_scope||'',false,'Within each location (default)');
        const leadPriority=field('Team lead priority','number',given.lead_priority??'',{min:0,max:MAX_SCORE_INPUT,step:1,placeholder:'0'});
        const relationship=select('Supervisor relationship',[{value:'any',label:'Any qualified supervisor'},{value:'mentor',label:'Assigned mentor during the duty'}],given.supervisor_relationship||'any');
        const supervisors=conditionBuilder(personFields,supervisorConditions(scope.rule||{}),{allOf:true,startEmpty:true,context:'rule'});
        const supervisorField=el('fieldset',{class:'multi-field span-2'},el('legend',{},'Preferred supervisors'),supervisors.root);
        // Balancing duties or supervisor exposure is a Balance goal now (history-aware); the clinic mode mix stays here.
        const balance=select('Balance assignments',[{value:'none',label:'No balancing preference'},{value:'service_mode',label:'Physical / virtual duty mix'}],given.balance_by==='service_mode'?'service_mode':'none');
        const toGoal=el('p',{class:'hint span-2'},'To share duties, weekends or supervisor time fairly, use a ',button('Balance goal',()=>{type.choose('balance_goal');render();},'ghost small'),'.');
        const balanceWeight=field('Balancing weight','number',given.balance_weight??1,{min:0.01,max:100,step:'any',required:true});
        const balanceWindow=select('Balancing period',[{value:'week',label:'Configured calendar week'},{value:'rolling',label:'Rolling local-day window'},{value:'rota',label:'Current planning period'}],given.balance_window||'week');
        const balanceDays=field('Balancing window days','number',given.balance_window_days??28,{min:1,max:31,step:1,required:true});
        const targetMode=select('Target clinic mode',[{value:'virtual',label:'Virtual'},{value:'physical',label:'Physical'}],given.balance_target_mode||'virtual');
        const targetShare=field('Target share (%)','number',given.balance_target_share!=null?Math.round(Number(given.balance_target_share)*10000)/100:50,{min:0,max:100,step:'any',required:true});
        const modeFields=el('div',{class:'form-grid'},targetMode.wrap,targetShare.wrap,note('Counts duties, not hours. A shared physical/virtual duty counts once, half toward each mode. Duties with unspecified mode are excluded from this preference.'));
        const balanceFields=el('div',{class:'form-grid'},balanceWeight.wrap,balanceWindow.wrap,balanceDays.wrap);
        const updateBalance=()=>{modeFields.hidden=balance.input.value!=='service_mode';targetMode.input.disabled=targetShare.input.disabled=balance.input.value!=='service_mode';balanceFields.hidden=balance.input.value==='none';balanceWeight.input.disabled=balanceWindow.input.disabled=balance.input.value==='none';balanceDays.input.disabled=balance.input.value==='none'||balanceWindow.input.value!=='rolling';balanceDays.wrap.hidden=balanceWindow.input.value!=='rolling';};
        balance.input.addEventListener('change',updateBalance);balanceWindow.input.addEventListener('change',updateBalance);updateBalance();
        for(const w of [balance.wrap,balanceDays.wrap,caps.wrap])w.classList.add('span-2');
        if(value==='allocation_preference')config.append(priority.wrap,sessionPriority.wrap,orderScope.wrap,leadPriority.wrap,overtimePriority.wrap,relationship.wrap,supervisorField,balance.wrap,balanceFields,modeFields,toGoal,note('Allocation priority ranks people within a session. Overtime priority ranks overtime candidates first; lower values mean last resort. Session priority considers matching sessions earlier; mandatory order scope controls whether fill order applies within each location or across the whole department. Existing duties stay fixed and safety checks still apply.'));
        else config.append(caps.wrap,note('Selected caps must all be active before this permit can be used.'),note('Allows overtime suggestions only after regular candidates cannot improve the draft. The scope must cover the whole duty. Set overtime limits with a fixed-block quota counting only planned overtime; this setting never waives rest or clinical rules.'));
        readRule=()=>{
          if(value!=='allocation_preference')return {kind:value,required_policy_ids:caps.values()};
          const leadVal=optionalNumber(leadPriority.input);
          return {
            kind:value,priority:Number(priority.input.value),session_priority:Number(sessionPriority.input.value),overtime_priority:Number(overtimePriority.input.value),
            ...(leadVal?{lead_priority:leadVal}:{}),
            ...(orderScope.input.value&&orderScope.input.value!=='location'?{order_scope:orderScope.input.value}:{}),
            supervisor_relationship:relationship.input.value,supervisor_conditions:supervisors.read(),balance_by:balance.input.value,
            balance_weight:Number(balanceWeight.input.value),balance_window:balanceWindow.input.value,balance_window_days:Number(balanceDays.input.value),
            balance_target_mode:targetMode.input.value,balance_target_share:Number(targetShare.input.value)/100,
          };
        };
      }else if(value==='balance_goal'&&scope.rule?.aim===RANKED_TURNS&&!ctx.me.candidate_tier_writes){
        // A saved strict order keeps its severity, tiers and every setting exactly; no strength applies.
        const stored={...scope.rule};
        severity.input.value='mandatory';severity.input.disabled=true;allowed.input.checked=false;allowed.input.disabled=true;
        strength.input.value='medium';strength.input.disabled=true;
        config.append(note(rankedSentence(stored,(kind,id)=>labelOf(lookup(ctx,kind,id)||{name:id}))+' '+RANKED_OFF,'info'),
          turnSettings(stored,{readOnly:true,weekStart:ctx.me.organisation.week_start,today:departmentToday()}).root);
        readRule=()=>stored;
      }else if(value==='balance_goal'){
        allowed.input.checked=false;allowed.input.disabled=true;
        const partnerFields=personFields;
        // A strict order is mandatory with no strength; only a maximum share may choose; every other aim stays advisory.
        let goal:ReturnType<typeof goalBuilder>|null=null;
        const syncGoalSeverity=()=>{
          if(!goal)return;
          const current:Record<string,any>=goal.read(),strict=goal.ranked();
          const canBeMandatory=!strict&&current.distribution==='share'&&current.share_bound==='maximum';
          severity.input.disabled=!canBeMandatory;
          if(strict)severity.input.value='mandatory';else if(!canBeMandatory)severity.input.value='advisory';
          if(strict)strength.input.value='medium';
          strength.input.disabled=strict;
        };
        // Ranked fair turns are offered only once this version may save them; their tiers name people, never sessions.
        goal=goalBuilder(scope.rule||{},{types:options(all(ctx,'assignment_types')),services:options(all(ctx,'services')),partners:partnerFields,within:fields},strength.input,
          rows=>perPersonEditor(ctx,value,rows,{label:'Target',dates:false,hint:'Optional. A listed person aims for their own amount over the period; everyone else in Scope aims for the amount above.'}),
          syncGoalSeverity,ctx.me.candidate_tier_writes?{fields:personFields,weekStart:ctx.me.organisation.week_start,today:departmentToday()}:undefined);
        syncGoalSeverity();
        config.append(goal.root,goalPreview(()=>readPolicy().definition,()=>name.input.value,scope.workspace_id));
        readRule=goal.read;
      }else if(PATTERN_KINDS.includes(value)){
        severity.input.value='advisory';severity.input.disabled=true;allowed.input.checked=false;allowed.input.disabled=true;
        readRule=patternFields(ctx,value,config,scope.rule?.kind===value?scope.rule:{});
      }else if(value==='supervision_continuity'){
        const given=scope.rule?.kind==='supervision_continuity'?scope.rule:{};
        const minimumPairings=field('Minimum pairings','number',given.minimum_pairings??1,{required:true,min:1,max:100,step:1});
        const periodDays=field('Window length (days)','number',given.period_days??28,{required:true,min:1,max:366,step:1});
        const sameSupervisor=check('Same supervisor across rotation',given.same_supervisor??true);
        const chainRotations=check('Chain contiguous rotations',given.chain_rotations??true);
        const supervisors=conditionBuilder(personFields,given.supervisor_conditions||null,{allOf:true,startEmpty:true,context:'rule'});
        const supervisorField=el('fieldset',{class:'multi-field span-2'},el('legend',{},'Eligible supervisors (optional)'),supervisors.root);
        config.append(minimumPairings.wrap,periodDays.wrap,sameSupervisor.wrap,chainRotations.wrap,supervisorField,
          note('Requires or targets recurring named supervision pairings with an eligible supervisor across each window of a continuing rotation.'));
        readRule=()=>({
          kind:value,minimum_pairings:Number(minimumPairings.input.value),period_days:Number(periodDays.input.value),
          same_supervisor:sameSupervisor.input.checked,chain_rotations:chainRotations.input.checked,
          supervisor_conditions:supervisors.read(),
        });
      }else if(value==='restriction'){
        const days=multi('Restricted weekdays',weekdayOptions(),['0','1','2','3','4','5','6']);
        const a=field('Restricted from · local wall time','text','00:00',{required:true,pattern:'([01][0-9]|2[0-3]):[0-5][0-9]'}),b=field('Restricted until · local wall time','text','24:00',{required:true,pattern:'([01][0-9]|2[0-3]):[0-5][0-9]|24:00'});
        const nearLeave=check('Only near approved or recorded leave',false),buffer=field('Days before or after leave','number',3,{required:true,min:1,max:31,step:1});buffer.wrap.hidden=true;buffer.input.disabled=true;buffer.wrap.classList.add('span-2');
        nearLeave.input.addEventListener('change',()=>{buffer.wrap.hidden=!nearLeave.input.checked;buffer.input.disabled=!nearLeave.input.checked;});
        config.append(days.wrap,el('div',{class:'form-grid'},a.wrap,b.wrap),nearLeave.wrap,buffer.wrap);readRule=()=>({kind:value,weekdays:days.values().map(Number),start_time:a.input.value,end_time:b.input.value,leave_buffer_days:nearLeave.input.checked?Number(buffer.input.value):null});
      }else if(value==='minimum_cover'){
        const given=scope.rule?.kind==='minimum_cover'?scope.rule:{};
        allowed.input.checked=false;allowed.input.disabled=true;
        const minimum=field('Minimum matching people','number',given.minimum??1,{required:true,min:1,max:100});const coverNote=note('Requires this many eligible, available people matching the selected person/rank/programme in each selected session interval.');
        const aggregation=select('Count coverage across',[{value:'assignment',label:'Each assignment separately'},{value:'service_group',label:'Selected clinics together'}],given.aggregation||'assignment');
        const companionCount=select('Count companions',[{value:'session',label:'Session'},{value:'supervisor',label:'Per supervisor pairing'}],given.companion_count||'',false,'Session (default)');
        const triggers=multi('Only when these employees are assigned',peopleChoices(ctx),given.when_person_ids||[]);
        const roleDef=CONDITION_FIELD_DEFINITIONS.find(d=>d.key==='roles');
        const triggerFields:ConditionField[]=[
          ...personFields.filter(f=>f.key==='category_ids'||f.key==='tags'),
          ...(roleDef?[{key:'roles',label:roleDef.label,group:'Who · people',choices:ROLE_NAMES.map(r=>({value:r,label:ROLE_LABELS[r]||roleLabel(r)}))}]:[]),
        ];
        const triggerConditions=conditionBuilder(triggerFields,given.when_conditions||null,{allOf:true,startEmpty:true,context:'rule'});
        const triggerConditionsField=el('fieldset',{class:'multi-field span-2'},el('legend',{},'Who triggers cover (optional)'),triggerConditions.root);
        companionCount.input.addEventListener('change',()=>{if(companionCount.input.value==='supervisor')aggregation.input.value='assignment';});
        triggers.wrap.classList.add('span-2');
        config.append(minimum.wrap,aggregation.wrap,companionCount.wrap,coverNote,triggers.wrap,triggerConditionsField,note('Leave empty to always require cover. If selected, any of these employees or trigger conditions starts the requirement; triggering people do not count toward the required other people.'),note('For a duty’s minimum, advisory target and maximum together, configure its Staffing intervals in Setup → Duty types. Minimum cover counts eligible and available people; a capacity limit counts scheduled participants.'),button('Choose staffing capacity instead',()=>{type.choose('maximum_participants');render();},'secondary small'));
        readRule=()=>{
          const whenCond=triggerConditions.read();
          return {
            kind:value,minimum:Number(minimum.input.value),aggregation:aggregation.input.value,
            when_person_ids:whenCond?[]:triggers.values(),
            ...(whenCond?{when_conditions:whenCond}:{}),
            ...(companionCount.input.value&&companionCount.input.value!=='session'?{companion_count:companionCount.input.value}:{}),
          };
        };
      }else if(value==='supervision_limit'){
        const mode=select('Supervision limit',[{value:'capacity',label:'Maximum trainees per supervisor'},{value:'allowed_ranks',label:'Allowed trainee ranks only'}],'capacity');
        const ranks=multi('Trainee ranks',rankOptions(ctx));
        const maximum=field('Maximum trainees per supervisor','number',2,{required:true,min:0,max:100,step:1});
        const extra=field('Permitted extra places per supervisor','number',0,{required:true,min:0,max:100,step:1});
        const extraRanks=multi('Ranks permitted in extra places',rankOptions(ctx));
        const help=note('For capacity, leave trainee ranks empty to count all trainees. Allowed ranks requires a selection.');
        const syncCapacity=()=>{const capacity=mode.input.value==='capacity';maximum.wrap.hidden=!capacity;maximum.input.disabled=!capacity;extra.wrap.hidden=!capacity;extra.input.disabled=!capacity;extraRanks.wrap.hidden=!capacity||Number(extra.input.value)===0;};
        mode.input.addEventListener('change',syncCapacity);extra.input.addEventListener('input',syncCapacity);syncCapacity();
        for(const w of [mode.wrap,ranks.wrap,extraRanks.wrap])w.classList.add('span-2');
        config.append(mode.wrap,ranks.wrap,maximum.wrap,extra.wrap,extraRanks.wrap,help,note('The scope below selects supervisors. Named pairing and verified clinical authority are still required. Normal places are attempted first; extra places remain visible for review.'));
        readRule=()=>({kind:value,mode:mode.input.value,trainee_category_ids:ranks.values(),maximum:mode.input.value==='capacity'?Number(maximum.input.value):null,overflow_maximum:mode.input.value==='capacity'?Number(extra.input.value):0,overflow_category_ids:mode.input.value==='capacity'&&Number(extra.input.value)>0?extraRanks.values():[]});
      }else if(value==='maximum_participants'){
        const maximum=field('Normal maximum matching people','number',3,{required:true,min:0,max:100,step:1});
        const aggregation=select('Apply capacity per',[{value:'assignment',label:'Assignment'},{value:'service',label:'Clinic across concurrent assignments'}],'assignment');
        const extra=field('Permitted extra places','number',0,{min:0,max:100,step:1,required:true});
        const ranks=multi('Ranks permitted in extra places',rankOptions(ctx));
        const syncOverflow=()=>{ranks.wrap.hidden=Number(extra.input.value)<=0;};
        extra.input.addEventListener('input',syncOverflow);syncOverflow();
        ranks.wrap.classList.add('span-2');config.append(maximum.wrap,aggregation.wrap,extra.wrap,ranks.wrap,note('Allocation tries normal places first. Extra places apply only to selected ranks and remain visible for review.'),note('Caps simultaneous scheduled participants matching the selected scope, even if they are unavailable or ineligible. This is separate from supervisor-to-trainee ratios.'),note('For a duty’s minimum, advisory target and maximum together, configure its Staffing intervals in Setup → Duty types.'),button('Choose eligible minimum cover instead',()=>{type.choose('minimum_cover');render();},'secondary small'));
        allowed.input.checked=false;allowed.input.disabled=true;readRule=()=>({kind:value,maximum:Number(maximum.input.value),aggregation:aggregation.input.value,overflow_maximum:Number(extra.input.value),overflow_category_ids:Number(extra.input.value)>0?ranks.values():[]});
      }else if(value==='max_hours'||value==='max_duties'){
        const amount=field(value==='max_hours'?'Maximum hours':'Maximum duties','number',value==='max_hours'?40:5,{required:true,min:1,max:value==='max_hours'?744:500,step:value==='max_hours'?'any':1});
        const window=select('Counting window',[{value:'day',label:'Local calendar day'},{value:'week',label:'Configured calendar week'},{value:'rolling',label:'Rolling elapsed-day window'}],'week');
        const grouping=select('Count duties',[{value:'all',label:'All matching duties'},{value:'supervisor',label:'Separately for each named supervisor'},{value:'weekday',label:'Separately for each local weekday'}],'all');
        const days=field('Rolling window days','number',7,{min:1,max:31,disabled:true});const overtime=check('Include planned overtime',true);if(value==='max_hours')days.wrap.classList.add('span-2');
        window.input.addEventListener('change',()=>{days.input.disabled=window.input.value!=='rolling';});config.append(el('div',{class:'form-grid'},amount.wrap,window.wrap,days.wrap,...(value==='max_duties'?[grouping.wrap]:[]),overtime.wrap));
        readRule=()=>({kind:value,[value==='max_hours'?'hours':'maximum']:Number(amount.input.value),window:window.input.value,include_overtime:overtime.input.checked,window_days:window.input.value==='rolling'?Number(days.input.value):7,...(value==='max_duties'?{group_by:grouping.input.value}:{})});
      }else if(value==='block_quota'){
        const given=scope.rule?.kind==='block_quota'?scope.rule:{};
        const metric=select('Counts',[{value:'duties',label:'Duties — counted once at participant start'},{value:'session_units',label:'Session units per duty'},{value:'scheduled_hours',label:'Planned presence hours — gaps excluded'},{value:'reserved_hours',label:'Reserved hours — full envelope'},{value:'workload_credit',label:'Configured workload credits'},{value:'training_credit',label:'Configured planned educational credits'},{value:'lead_turns',label:'Team lead turns — duties where the person leads'},{value:'weekends',label:'Weekends worked'}],given.metric||'duties');
        // A saved rule that counts weekends without naming them uses the contract's weekend; a new one starts from the department's.
        const weekend=given.metric==='weekends'?{weekend_start:WEEKEND_START_DEFAULT,weekend_days:WEEKEND_DAYS_DEFAULT}:departmentWeekend();
        const weekendStart=select('Weekend starts',weekdayOptions(),String(given.weekend_start??weekend.weekend_start));
        const weekendDays=field('Weekend length in days','number',given.weekend_days??weekend.weekend_days,{min:1,max:3,required:true});
        const overtime=select('Overtime',[{value:'include',label:'Counted with ordinary duties'},{value:'exclude',label:'Not counted'},{value:'only',label:'Only overtime is counted'}],given.overtime||'include');
        const types=multi('Duty types counted',options(all(ctx,'assignment_types')),given.assignment_type_ids||[],'Every duty type');
        const participation=multi('Roles counted',[{value:'staff',label:'Staff'},{value:'trainee',label:'Trainee'},{value:'supervisor',label:'Supervisor'}],given.participation||[],'Every role');
        const limits=quotaLimits(given);
        const blockStart=field('From','date',given.starts_on||dateValue(start.input),{required:true}),blockEnd=field('Until (included)','date',given.ends_on||'',{required:true});lastDayIncluded(blockEnd.input);
        // One rule covers every week or month of the dates: no per-week copies.
        const repeat=select('Repeat',[{value:'once',label:'Once — the whole period'},{value:'calendar_week',label:'Each week'},{value:'calendar_month',label:'Each month'},{value:'fixed',label:'Every block of N days'},{value:'rolling',label:'Every rolling window of N days'}],
          given.window_days?given.window_alignment:!given.window_alignment||given.window_alignment==='rolling'?'once':given.window_alignment);
        repeat.input.dataset.reviewDisabled='true';  // Prorating fixes the saved period to Once.
        const inBlocks=()=>repeat.input.value==='fixed'||repeat.input.value==='rolling';
        const windowDays=field('Days in each block','number',given.window_days||28,{min:1,max:366,required:true});
        const prorate=check('Scale the target to each person’s days in the department',!!given.prorate_department_days);
        const referenceDays=field('Target is for this many days','number',given.reference_days||28,{required:true,min:1,max:366});
        const workloadMode=select('Workload mode',[{value:'',label:'Standard (limits or target)'},{value:'exact',label:'Exact regular workload'}],given.workload_mode||'',false);
        const prorationBounds=select('Adjust bounds for partial periods',[{value:'',label:'Default (minimums and targets scale up; maximums fixed)'},{value:'none',label:'Neither bound (keep whole)'},{value:'minimum',label:'Minimum only'},{value:'maximum',label:'Maximum only'},{value:'both',label:'Both minimum and maximum'}],given.proration_bounds||'',false);
        const prorationBasis=select('Days counted for partial periods',[{value:'',label:'Default (department days)'},{value:'department_days',label:'Department days'},{value:'rotation_weekdays',label:'Rotation weekdays'},{value:'countable_session_days',label:'Countable session days'},{value:'eligible_duty_days',label:'Eligible duty days'}],given.proration_basis||'',false);
        const prorationWeekdays=multi('Working days for partial periods',weekdayOptions(),(given.proration_weekdays||[]).map(String),'Every working day');
        prorationWeekdays.wrap.classList.add('span-2');
        const rounding=select('Round to whole duties',[{value:'nearest',label:'Nearest'},{value:'down',label:'Down'},{value:'up',label:'Up'}],given.rounding||'nearest');
        let wasSeverity=severity.input.value;
        const syncQuota=()=>{
          // Only a target (no minimum or maximum) is advisory, and only it may scale to departmental days.
          const onlyTarget=limits.onlyTarget();prorate.wrap.hidden=!onlyTarget;if(!onlyTarget)prorate.input.checked=false;
          if(prorate.input.checked)repeat.input.value='once';repeat.input.disabled=prorate.input.checked;
          const hideExplicit=onlyTarget||prorate.input.checked;
          workloadMode.wrap.hidden=prorationBounds.wrap.hidden=hideExplicit;
          workloadMode.input.disabled=prorationBounds.input.disabled=hideExplicit;
          if(hideExplicit){workloadMode.input.value='';prorationBounds.input.value='';}
          referenceDays.wrap.hidden=!prorate.input.checked;referenceDays.input.disabled=!prorate.input.checked;
          const showRounding=prorate.input.checked||Boolean(prorationBounds.input.value)||Boolean(prorationBasis.input.value);
          rounding.wrap.hidden=!showRounding;rounding.input.disabled=!showRounding;
          windowDays.wrap.hidden=!inBlocks();windowDays.input.disabled=!inBlocks();
          for(const field of [weekendStart,weekendDays])field.wrap.hidden=field.input.disabled=metric.input.value!=='weekends';
          // A target alone is advisory; once a limit is set again the classification goes back to what it was.
          if(onlyTarget&&!severity.input.disabled){wasSeverity=severity.input.value;severity.input.value='advisory';}else if(!onlyTarget&&severity.input.disabled)severity.input.value=wasSeverity;severity.input.disabled=onlyTarget;
          allowed.input.disabled=onlyTarget||repeat.input.value!=='once';if(allowed.input.disabled)allowed.input.checked=false;
          limits.step(['duties','lead_turns','weekends'].includes(metric.input.value)?'1':'any');};
        for(const c of [limits.wrap,repeat.input,prorate.input,prorationBounds.input,prorationBasis.input,workloadMode.input,metric.input]){c.addEventListener('input',syncQuota);c.addEventListener('change',syncQuota);}
        syncQuota();
        for(const w of [types.wrap,participation.wrap])w.classList.add('span-2');
        config.append(limits.wrap,metric.wrap,weekendStart.wrap,weekendDays.wrap,overtime.wrap,types.wrap,participation.wrap,
          el('fieldset',{class:'span-2 form-grid quota-period'},el('legend',{},'Period'),dateRange('Dates',blockStart,blockEnd),repeat.wrap,windowDays.wrap,prorate.wrap,referenceDays.wrap,workloadMode.wrap,prorationBounds.wrap,prorationBasis.wrap,prorationWeekdays.wrap,rounding.wrap,
            el('p',{class:'hint span-2'},'Weeks start on the department’s first day of the week. Duties count on the day they start.')));
        readRule=()=>{
          const basisVal=prorationBasis.input.value;
          const basisDays=prorationWeekdays.values().map(Number).sort((a,b)=>a-b);
          return {kind:value,...limits.read(),
            ...(basisVal?{proration_basis:basisVal}:{}),
            ...(basisDays.length?{proration_weekdays:basisDays}:{}),
            ...(workloadMode.input.value?{workload_mode:workloadMode.input.value}:{}),
            ...(prorationBounds.input.value?{proration_bounds:prorationBounds.input.value}:{}),
            prorate_department_days:prorate.input.checked,reference_days:Number(referenceDays.input.value),rounding:rounding.input.value,
            window_days:inBlocks()?Number(windowDays.input.value):null,window_alignment:repeat.input.value==='once'?'rolling':repeat.input.value,
            starts_on:dateValue(blockStart.input),ends_on:dateValue(blockEnd.input),metric:metric.input.value,overtime:overtime.input.value,assignment_type_ids:types.values(),participation:participation.values(),
            ...(metric.input.value==='weekends'?{weekend_start:Number(weekendStart.input.value),weekend_days:Number(weekendDays.input.value)}:{})};
        };
      }else if(value==='max_consecutive_duty_days'||value==='rest_after_duty_run'){
        const given=scope.rule?.kind===value?scope.rule:undefined;
        const selected=given?.assignment_type_ids||(scope.assignment_type_id?[scope.assignment_type_id]:[]);
        const types=multi('Duty types in the run',options(all(ctx,'assignment_types')),selected,'Select duty types');
        const rest=value==='rest_after_duty_run';
        const days=field(rest?'Minimum days in the run':'Maximum days in a row','number',rest?given?.run_days:given?.maximum,
          {min:1,max:DUTY_RUN_MAX_DAYS,required:true,step:1});
        config.append(types.wrap,days.wrap);
        if(rest){
          const hours=field('Minimum rest hours','number',given?.hours,{min:0,max:DUTY_RUN_MAX_REST_HOURS,required:true,step:'any'});
          config.append(hours.wrap);
          readRule=()=>({kind:value,assignment_type_ids:types.values(),run_days:Number(days.input.value),hours:Number(hours.input.value)});
        }else{
          readRule=()=>({kind:value,assignment_type_ids:types.values(),maximum:Number(days.input.value)});
        }
      }else if(value==='absence_closure'){
        const given=scope.rule?.kind==='absence_closure'?scope.rule:{};
        const allow=check('Allow closure when all usual assignees are unavailable',given.allow_closure??true);
        const autoClose=check('Automatically close eligible draft sessions',given.auto_close??false);
        const excludeTargets=check('Exclude closed sessions from workload targets',given.exclude_from_workload_targets??true);
        const blockCover=check('Block auto-closure when mandatory cover is affected',given.block_when_mandatory_cover_affected??true);
        const syncAuto=()=>{if(!allow.input.checked)autoClose.input.checked=false;autoClose.input.disabled=!allow.input.checked;};
        allow.input.addEventListener('change',syncAuto);syncAuto();
        config.append(el('div',{class:'span-2 form-grid'},allow.wrap,autoClose.wrap,excludeTargets.wrap,blockCover.wrap));
        readRule=()=>({kind:value,allow_closure:allow.input.checked,auto_close:autoClose.input.checked,exclude_from_workload_targets:excludeTargets.input.checked,block_when_mandatory_cover_affected:blockCover.input.checked});
      }else if(value==='max_consecutive_weekends'){
        const maximum=field('Maximum consecutive weekends','number',1,{required:true,min:1,max:4});
        const own=departmentWeekend(),first=select('Weekend starts',weekdayOptions(),String(own.weekend_start));
        const length=field('Weekend length in days','number',own.weekend_days,{required:true,min:1,max:3});
        const overtime=check('Only when the weekend run includes overtime',false);
        maximum.wrap.classList.add('span-2');config.append(maximum.wrap,first.wrap,length.wrap,overtime.wrap,note('Counts each calendar weekend once, including overnight work. A weekend without matching work breaks the run.'));
        readRule=()=>({kind:value,maximum:Number(maximum.input.value),weekend_start:Number(first.input.value),weekend_days:Number(length.input.value),overtime_only:overtime.input.checked});
      }else if(value==='forbidden_transition'){
        const from=multi('First-day duty types',options(all(ctx,'assignment_types'))),to=multi('Prohibited next-day duty types',options(all(ctx,'assignment_types')));
        const overtime=check('Only when either duty is planned overtime',false);
        config.append(from.wrap,to.wrap,overtime.wrap,note('Uses duty start dates in the department timezone. Applies even when minimum rest hours are met.'));
        readRule=()=>({kind:value,from_type_ids:from.values(),to_type_ids:to.values(),overtime_only:overtime.input.checked});
      }else if(value==='travel_buffer'){
        const from=select('Travel from location',options(all(ctx,'locations'))),to=select('Travel to location',options(all(ctx,'locations'))),minutes=field('Required transition minutes','number',30,{min:1,max:1440,required:true});
        attachEmptySetup(ctx,from,'locations','',false);attachEmptySetup(ctx,to,'locations','',false);
        minutes.wrap.classList.add('span-2');config.append(el('div',{class:'form-grid'},from.wrap,to.wrap,minutes.wrap));readRule=()=>({kind:value,from_location_id:from.input.value,to_location_id:to.input.value,minutes:Number(minutes.input.value)});
      }else if(value===spread.id){
        const fields=spreadFields(scope.rule);config.append(fields.wrap);readRule=()=>({kind:value,...fields.read()});
      }else if(value==='min_rest'||value==='max_consecutive_days'){
        const amount=field(value==='min_rest'?'Minimum rest hours':'Maximum consecutive duty days','number',value==='min_rest'?11:6,{min:1,max:value==='min_rest'?168:31,required:true,step:value==='min_rest'?'any':1});config.append(amount.wrap);readRule=()=>({kind:value,[value==='min_rest'?'hours':'maximum']:Number(amount.input.value)});
      }else{
        unsupported='This rule type has no settings here. Choose another type or open Rules.';
        config.append(note(unsupported,'error'));readRule=()=>({kind:value});return;
      }
      if(safetyRule({kind:value})){allowed.input.checked=false;allowed.input.disabled=true;}
      // One rule with lines (a person, a programme, clinics, days…) instead of a copy of the rule for each.
      if(LINE_KINDS.includes(value)){const lines=perPersonEditor(ctx,value,[],{rule:()=>readRule()});config.append(lines.wrap);readPeople=lines.read;readListed=lines.listed;
        // The rule's own settings decide the lines' number column (a range, a supervision mode): follow their changes.
        config.addEventListener('change',e=>{if(!lines.wrap.contains(e.target as Node))lines.redraw();});}
    }
    type.input.addEventListener('change',render);render();
    const summary=el('p',{class:'scope-summary span-2','aria-live':'polite'});
    const sayScope=()=>{
      const label=(field:string,value:string)=>fields.find(f=>f.key===field)?.choices.find(c=>c.value===value)?.label||value;
      lastWho=conditionsText(conditions.read(),label);const who=lastWho||'everyone in the department, every duty';
      const days=scopeDays.labels(),dayText=days.length===7?'every day':days.length?days.map(d=>d.slice(0,3)).join(', '):'no days';
      const time=scopeStart.input.value==='00:00'&&scopeEnd.input.value==='24:00'?'all day':`${scopeStart.input.value}–${scopeEnd.input.value}`;
      // A goal has no days or hours of its own (it counts whole days): say only who.
      summary.replaceChildren('Applies to ',el('strong',{},peopleOnly?lastWho||'everyone in the department':who),...(peopleOnly?[]:[', ',el('strong',{},dayText),', ',el('strong',{},time)]),'. ',matching);
      suggestTitle();
    };
    // Suggest a title from what the rule is (e.g. "Minimum rest · 11 hours · Residents") until the person types their own.
    let lastWho='';const offerTitle=suggested(name.input);
    function suggestTitle(){
      const who=lastWho;
      const kind=RULE_KINDS.find(k=>k[0]===type.input.value)?.[1]||'';
      const num=config.querySelector<HTMLInputElement>('input[type=number]');
      const unit=(num?.labels?.[0]?.textContent||'').toLowerCase().match(/hours|days|minutes|duties|people|weekends/)?.[0]||'';
      offerTitle(!kind?'':[kind,num?.value?`${num.value}${unit?' '+unit:''}`:'',who].filter(Boolean).join(' · ').slice(0,160));
    }
    form.addEventListener('input',e=>{if(e.target!==name.input)suggestTitle();});form.addEventListener('change',e=>{if(e.target!==name.input)suggestTitle();});
    // Controlled overrides: this rule replaces others for the people it matches (never a safety rule; the server checks the rest).
    const replaceable=all(ctx,'policies').filter(p=>p.definition&&p.status!=='retired'&&!safetyRule(p.definition.rule)&&!p.definition.workspace_id);
    const overrides=multi('Replaces these rules for the people it matches (optional)',options(replaceable),[],'Replaces no rule');
    overrides.wrap.classList.add('span-2');
    const overridesHelp=el('p',{class:'hint span-2'},'Only advisory rules (when this rule is advisory too), or a limit of the same kind for a narrower group, can be replaced. For the people this rule matches its own number applies instead, higher or lower, and their lines in the replaced rule’s per-person table no longer apply. Rest, restrictions, cover, capacity and supervision rules are never replaced.');
    const scopePart=part('Scope','Checked at each duty: who (rank, skills, programme, cohort then) and which sessions (clinic, location, duty type). No conditions: everyone, every duty.',summary,who,when,...(replaceable.length?[overrides.wrap,overridesHelp]:[])),scopeNote=el('span',{hidden:true});
    for(const box of [who,scopeDays.wrap,scopeStart.wrap,scopeEnd.wrap,type.input]){box.addEventListener('change',sayScope);box.addEventListener('input',sayScope);}sayScope();
    type.wrap.dataset.step='Rule type';scopePart.dataset.step='Who, what & when';name.wrap.dataset.step='Source & owner';
    // Rule types and quota settings switch the classification in code: resync after every change.
    syncStrength();form.addEventListener('change',()=>queueMicrotask(syncStrength));
    form.append(type.wrap,config,scopePart,scopeNote,name.wrap,owner.wrap,severity.wrap,strength.wrap,dateRange('Dates',start,end),startsWith,allowed.wrap,source.wrap);name.wrap.classList.add('span-2');
    const readPolicy=()=>({name:name.input.value,owner:owner.input.value,source:source.input.value,starts_on:dateValue(start.input),ends_on:dateValue(end.input)||null,active:true,definition:{schema_version:1,scope:when.hidden?{conditions:conditions.read()}:{weekdays:scopeDays.values().map(Number),start_time:scopeStart.input.value,end_time:scopeEnd.input.value,conditions:conditions.read()},severity:severity.input.value,...(severity.input.value==='advisory'?{strength:strength.input.value}:{}),exception_allowed:allowed.input.checked,rule:readRule(),per_person:readPeople(),listed_only:readListed(),overrides:overrides.values(),...(scope.workspace_id?{workspace_id:scope.workspace_id}:{}),...(scope.merged_ids?.length?{merged_ids:scope.merged_ids}:{})}});
    const compatibility=el('div',{class:'span-2','aria-live':'polite','data-step':'Review'});
    form.append(compatibility);
    let checkVersion=0,checkTimer:number|undefined;
    const checkDefinition=async()=>{
      if(!type.input.value){compatibility.replaceChildren(emptyLine('Nothing to check yet: no rule type is chosen.'));return false;}
      // This check replaces a pending debounced one: that one would start later and discard this check's answer.
      window.clearTimeout(checkTimer);
      const version=++checkVersion,definition=readPolicy().definition;
      compatibility.replaceChildren(working('Checking rule…'));
      try{
        const result=await request<{compatible:boolean;issues:Array<{message:string}>;people_now?:number}>('/api/policies/check',{method:'POST',body:JSON.stringify({definition})});
        if(version!==checkVersion||!form.isConnected)return false;
        // Live preview from the same evaluator the checks use.
        matching.textContent=result.people_now===undefined?'':`Matches ${result.people_now} ${result.people_now===1?'person':'people'} now.`;
        compatibility.replaceChildren(...(result.compatible?[el('p',{class:'muted'},'Rule settings supported. Check a rota before activation.')]:result.issues.map(issue=>note(plainWords(issue.message),'error'))));
        return result.compatible;
      }catch(error){
        if(version===checkVersion&&form.isConnected)compatibility.replaceChildren(note((error as Error).message,'error',error));
        return false;
      }
    };
    const scheduleCheck=()=>{++checkVersion;window.clearTimeout(checkTimer);compatibility.replaceChildren();checkTimer=window.setTimeout(()=>{if(form.isConnected)void checkDefinition();},450);};
    form.addEventListener('input',scheduleCheck);form.addEventListener('change',scheduleCheck);
    const checkRotas=button('Check against rotas',async()=>{
      if(!form.reportValidity()||!await checkDefinition())return;
      await ruleReview(readPolicy(),true,false,ctx.refresh,(kind,id)=>labelOf(lookup(ctx,kind,id)||{name:id}),ctx.me.organisation.timezone,true);
    });
    form.append(checkRotas);
    return async()=>{
      window.clearTimeout(checkTimer);
      if(unsupported)throw new Error(unsupported);
      const item=readPolicy();
      if(!await checkDefinition())throw new Error('Resolve the rule check before saving.');
      if(JSON.stringify(item)!==JSON.stringify(readPolicy()))throw new Error('The rule changed during its check. Review it and save again.');
      await command('policy.create',item);notify('Rule proposed. It applies once an approver activates it.');await ctx.refresh();
    };
  },'Propose rule');
}

export function exceptionForm(ctx:Context,prefill:{person_id?:string;policy_id?:string;day?:string;items?:{policy_id:string;person_id:string;day:string}[]}={},done?:()=>void){
  if(prefill.items)return exceptionsForm(ctx,prefill.items,done);
  // Nothing to choose: say why instead of showing a form that cannot be completed.
  if(!all(ctx,'policies').some(r=>r.status==='active'&&allowsException(r))){showDialog('Request a rule exception','No active rule allows exceptions yet. When proposing a rule, tick “Permit separately approved, expiring exceptions”; once it is approved, exceptions can be requested here.',()=>undefined);return;}
  formDialog('Request a rule exception','Choose a rule that allows exceptions. Overlap, clinical eligibility and basic staffing requirements still apply.',form=>{
    const policy=select('Exception-permitting rule',options(all(ctx,'policies').filter(r=>r.status==='active'&&allowsException(r))),prefill.policy_id||'');
    const person=select('Person',peopleChoices(ctx),prefill.person_id||'');
    const next=prefill.day?new Date(new Date(prefill.day+'T00:00:00Z').getTime()+86400000).toISOString().slice(0,10):'';
    const start=field('Exception starts','date',prefill.day||departmentToday(),{required:true}),end=field('Exception ends (included)','date',next,{required:true});lastDayIncluded(end.input);const reason=area('Exception reason','');reason.input.required=true;reason.input.minLength=3;
    form.append(policy.wrap,person.wrap,dateRange('Dates',start,end),reason.wrap);
    return async()=>{await command('exception.create',{policy_id:policy.input.value,person_id:person.input.value,starts_on:dateValue(start.input),ends_on:dateValue(end.input),reason:reason.input.value});notify('Exception proposed. It has not relaxed the rule yet.');await ctx.refresh();};
  },'Request exception');
}

/** The same request for many issues at once (Schedule › Resolve issues): each rule, person and day as the single form
 *  would fill them in, one reason, one command (all or none). Safety rules never get exceptions. */
function exceptionsForm(ctx:Context,items:{policy_id:string;person_id:string;day:string}[],done?:()=>void){
  const next=(day:string,n=1)=>new Date(new Date(day+'T00:00:00Z').getTime()+n*86400000).toISOString().slice(0,10);
  const rule=(id:string)=>lookup(ctx,'policies',id);
  // Rules that keep people safe never have exceptions (the server refuses them: issues.safety_rule).
  const safety=(id:string)=>safetyRule(rule(id)?.definition?.rule);
  // A quota exception covers its whole block; others the day of the issue.
  const span=(i:{policy_id:string;day:string})=>{const r=rule(i.policy_id)?.definition?.rule;return r?.kind==='block_quota'?{starts_on:r.starts_on,ends_on:r.ends_on}:{starts_on:i.day,ends_on:next(i.day)};};
  const unique=[...new Map(items.filter(i=>!safety(i.policy_id)).map(i=>({policy_id:i.policy_id,person_id:i.person_id,...span(i)})).map(i=>[JSON.stringify(i),i])).values()];
  const skipped=items.length-items.filter(i=>!safety(i.policy_id)).length;
  if(!unique.length){notify('These issues are under rules that keep people safe (rest, restrictions, supervision, cover): they cannot have exceptions.','warning');return;}
  formDialog(`Request ${unique.length===1?'an exception':unique.length+' exceptions'}`,'Each is approved separately and relaxes its rule for that person only on those days.',form=>{
    const reason=area('Exception reason','');reason.input.required=true;reason.input.minLength=3;
    form.append(table(['Rule','Person','Days'],unique.map(i=>[labelOf(rule(i.policy_id)),fullNameOf(lookup(ctx,'people',i.person_id)),dateUnits([formatDate(i.starts_on,'UTC'),...(i.ends_on===next(i.starts_on)?[]:['– '+formatDate(lastIncludedDate(i.ends_on),'UTC')])])])),
      skipped?el('p',{class:'muted span-2'},`${skipped} left out: rules that keep people safe (rest, restrictions, supervision, cover) cannot have exceptions.`):'',reason.wrap);
    return async()=>{await command('exception.create_many',{items:unique,reason:reason.input.value});done?.();notify(`${unique.length===1?'Exception':unique.length+' exceptions'} proposed. They do not relax the rules until approved.`);};
  },'Request exceptions');
}

/** Who a notice is for: everyone, or the people matching conditions (Notion-style: "Where rank is any of …",
 *  joined by and / or, with groups). Older notices saved in the flat form open as the same conditions. */
function audienceFields(ctx:Context,given?:Row){
  const a:Record<string,any>=given||{everyone:true};
  const who=select('For',[{value:'everyone',label:'Everyone in the department'},{value:'some',label:'People matching conditions'}],a.everyone?'everyone':'some');
  const fields:ConditionField[]=[
    {key:'category_ids',label:'Rank',choices:rankOptions(ctx)},
    {key:'roles',label:'Role',choices:ROLE_NAMES.map(r=>({value:r,label:roleLabel(r)}))},
    {key:'service_ids',label:'Clinic they can work',choices:[...options(all(ctx,'services')),...tagChoices(ctx,'service_ids')]},
    {key:'programme_ids',label:'Programme',choices:[...options(all(ctx,'programmes')),...tagChoices(ctx,'programme_ids')]},
    {key:'capability_ids',label:'Skill',choices:options(all(ctx,'capabilities'))},
    // Tags by record (a person's tags follow them); older notices may name a tag as text.
    {key:'tags',label:'Tag',choices:tagChoices(ctx,'tags'),creatable:true},
    // Editors use the department management list, which includes recipients with access and no current rank.
    {key:'person_ids',label:'Person',choices:[...peopleChoices(ctx),...tagChoices(ctx,'person_ids')]},
  ];
  // The flat form: roles or named people always count; the other groups together narrow it.
  const legacy=():Conditions|null=>{
    if(a.where)return a.where;
    const line=(field:string)=>a[field]?.length?[{field,op:'any',values:a[field]}]:[];
    const narrow=['category_ids','service_ids','programme_ids','capability_ids','tags'].flatMap(line);
    const any=[...line('roles'),...line('person_ids'),...(narrow.length>1?[{match:'all',conditions:narrow}]:narrow)] as Conditions['conditions'];
    return any.length?(any.length===1?{match:'all',conditions:any}:{match:'any',conditions:any}):null;
  };
  const conditions=conditionBuilder(fields,legacy());
  const body=el('div',{class:'span-2 audience-conditions'},conditions.root);
  const sync=()=>{body.hidden=who.input.value==='everyone';};who.input.addEventListener('change',sync);sync();
  return {root:el('fieldset',{class:'span-2 audience'},el('legend',{},'Who it is for'),who.wrap,body),
    read:()=>{
      if(who.input.value==='everyone')return {everyone:true};
      const where=conditions.read();if(!where)throw new Error('Add at least one condition with a value, or choose Everyone.');
      return {everyone:false,where};
    }};
}
