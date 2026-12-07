/** Dedicated data-driven Week and Month paper renderer: constructs print-native tables directly from
 *  structured `PrintData` without cloning interactive screen DOM. Renders softly tinted service blocks with
 *  high-contrast pill headers, vertical start-time stacking separated by dashed rules, hierarchical `├`/`└`
 *  supervision trees, collision-aware `paperLabels`, and enforces `sessionsRendered === sessionsInView`. */
import {bidi,colourOf,el,labelOf,legend,legendMark,markOf,markOrder,plural,rankColour,toLocal,WEEKEND_DAYS,type Legend,type LegendItem,type MarkKey,type MarkMode} from './dom.js';
import type {Context} from './forms.js';
import type {PersonLabel,ViewProperty} from './generated.js';
import {fullNameOf,paperLabels} from './person_label.js';
import {personPill} from './person_pill.js';
import {absentFrom,addDays,isClosed} from './planner_logic.js';
import {teamGroups} from './planner_teams.js';
import {coverOf,dutyColour,drawnPeople,openBeside,roleGap,showPairs as pairsShown,teamLayout,weekView} from './planner_week.js';
import {byValue,dutyTime,personTags,priorityTag,type Dim} from './schedule_dimensions.js';
import {propertiesOf,sessionCode} from './schedule_item.js';
import type {SortKey} from './table_view.js';
import {BOX_CODES,statesShortfall,teamProblem,type TeamLayout} from './team_view.js';
import {timeOfDayAt,timesOfDay} from './times_of_day.js';
import type {Row,WorkspaceData} from './types.js';

export interface PrintPerson{
  id:string;
  display_name:string;
  short_code?:string;
  pager?:string;
  staff_number?:string;
  rank?:string;
  rank_id?:string;
  tags?:{id:string;name:string;colour:string}[];
}

export interface PrintColourKey{
  key:string;
  label:string;
  colour:string;
  swatch?:string;
}

export interface PrintParticipant{
  id:string;
  person_id:string;
  start:string;
  end:string;
  participation?:string;
  supervisor_person_id?:string|null;
  team_lead?:boolean;
  overtime?:boolean;
  external?:boolean;
  absent?:boolean;
  proposed_remove?:boolean;
  rank?:string;
  hue?:string;
  colour_key?:PrintColourKey;
  [key:string]:unknown;
}

export interface PrintSession{
  id:string;
  day:string;
  start:string;
  end:string;
  time:string;
  hours:string;
  type_id:string;
  type_name:string;
  type_code:string;
  service_ids:string[];
  service_name:string;
  location_id:string;
  location_name:string;
  colour:string;
  colour_key?:PrintColourKey;
  participants:PrintParticipant[];
  hidden_count?:number;
  closed?:boolean;
  closed_reason?:string;
  context?:boolean;
  open_places?:number;
  open_form?:'chip'|'count'|'text';
  role_gap?:'lead'|'role'|null;
  proposed_additions?:{person_id:string}[];
  required?:number;
  filled?:number;
}

export interface PrintData{
  mode:'week'|'month';
  days:string[];
  week_start:number;
  weekend_days:number[];
  timezone:string;
  sessions:PrintSession[];
  people:Record<string,PrintPerson>;
  label:PersonLabel;
  group_by:Dim|'none';
  then_by:Dim|'none';
  group_sort?:SortKey[];
  sort_by:'time'|'type'|'place'|'hours'|'code';
  colour_by:'type'|'service'|'role'|'person'|'tag'|'time_of_day';
  properties:ViewProperty[];
  compact?:boolean;
  staffing?:boolean;
  checked?:boolean;
  checks?:boolean;
  team_layout?:TeamLayout;
  show_pairs?:boolean;
  marks?:MarkMode;
  draft_bounds?:[string,string]|null;
  published_ranges?:[string,string][];
  date_markers?:Record<string,{name:string;colour?:string}[]>;
  service_hues?:Record<string,string>;
  own_person_id?:string|null;
  empty_title?:string;
  empty_line?:string;
  self_keyed_duties?:boolean;
}

export interface PrintRenderResult{
  root:HTMLElement;
  legend:HTMLElement;
  sessionsInView:number;
  sessionsRendered:number;
  dropDutyTypes:boolean;
}

const WEEKDAY_FMT=new Intl.DateTimeFormat('en-GB',{weekday:'short',timeZone:'UTC'});
const MONTH_FMT=new Intl.DateTimeFormat('en-GB',{month:'short',timeZone:'UTC'});
const dayName=(day:string)=>WEEKDAY_FMT.format(new Date(day+'T12:00:00Z'));
const monthShort=(day:string)=>MONTH_FMT.format(new Date(day+'T12:00:00Z'));
const dayDow=(day:string)=>new Date(day+'T12:00:00Z').getUTCDay();
const ROW_FACTS=['time','location','service','hours'] as const;
const EXTERNAL_MARK:LegendItem={kind:'mark',key:'ext',short:'E',label:'External',colour:'slate',on:true,order:4};
const WORD_JOINER='\u2060';

function asRow(p:PrintPerson):Row{
  return {id:p.id,revision:0,display_name:p.display_name,short_code:p.short_code||'',pager:p.pager||'',staff_number:p.staff_number||''};
}

function propOf(props:readonly ViewProperty[],key:ViewProperty['key']):ViewProperty{
  return props.find(p=>p.key===key)||{key,on:false};
}

function placeShort(place:string,group:string):string{
  if(!group)return place;
  if(place.endsWith(' · '+group))return place.slice(0,-(group.length+3));
  const rest=place.length>group.length+1&&place.toLowerCase().startsWith(group.toLowerCase()+' ')?place.slice(group.length+1).replace(/^[·\-–—:\s]+/,''):'';
  return rest||place;
}

function groupWay(sort:readonly SortKey[]|undefined,dim:string):1|-1{
  return sort?.some(([k,d])=>k===dim&&d==='desc')?-1:1;
}

function dimValue(by:Dim|'none',s:PrintSession):string{
  if(by==='type')return s.type_name;
  if(by==='location')return s.location_name;
  if(by==='time')return s.time;
  if(by==='none')return 'All sessions';
  return s.service_name||'No service';
}

function markBadge(item:LegendItem,mode:Exclude<MarkMode,'off'>):HTMLElement{
  return markOf(item,mode);
}

/** Build the compact paper representation of a Week or Month schedule directly from `PrintData`. */
export function renderSchedulePrint(data:PrintData):PrintRenderResult{
  const key=legend('Key');
  const daySet=new Set(data.days);
  const inView=data.sessions.filter(s=>daySet.has(s.day));
  const sessionsInView=inView.length;
  let sessionsRendered=0;
  const markMode:MarkMode=data.marks??'icons';
  const showPairs=data.show_pairs!==false;
  const prop=(k:ViewProperty['key'])=>propOf(data.properties,k);
  const weekendSet=new Set(data.weekend_days);
  const isWknd=(d:string)=>weekendSet.has((dayDow(d)+6)%7);
  const outside=(d:string)=>!!data.draft_bounds&&(d<data.draft_bounds[0]||d>=data.draft_bounds[1]);
  const inForce=(d:string)=>outside(d)&&(data.published_ranges||[]).some(([a,b])=>d>=a&&d<b);

  // Collision-aware paperLabels across every person referenced in the exported data.
  const personRows=new Map<string,Row>();
  for(const [id,p] of Object.entries(data.people))personRows.set(id,asRow(p));
  for(const s of inView){
    for(const p of s.participants)if(!personRows.has(p.person_id))personRows.set(p.person_id,{id:p.person_id,revision:0,display_name:p.person_id});
    for(const a of s.proposed_additions||[])if(!personRows.has(a.person_id))personRows.set(a.person_id,{id:a.person_id,revision:0,display_name:a.person_id});
  }
  const labelFor=paperLabels(personRows.values(),data.label);
  const shownName=(id:string)=>labelFor(personRows.get(id));
  const fullName=(id:string)=>data.people[id]?.display_name||id;

  // Legend stamping helpers (every mark drawn registers itself for per-page filtering).
  const stampWeekend=<T extends Element>(n:T)=>key.mark(n,'weekend','lg-weekend','Weekend',4);
  const stampOutside=<T extends Element>(n:T)=>key.mark(n,'outside','lg-outside','Outside this rota',5);
  const stampCtx=<T extends Element>(n:T)=>key.mark(n,'ctx',el('span',{class:'pchip sd-greychip lg-mark','aria-hidden':'true'},'Name'),'Published, read-only',4);
  const stampOpen=<T extends Element>(n:T)=>key.mark(n,'open',el('span',{class:'pchip gap lg-mark','aria-hidden':'true'},prop('open').form==='count'?'+1':'+ 1 open place'),'Open place',3);
  const stampTree=<T extends Element>(n:T)=>key.mark(n,'team',el('span',{class:'sp-branch lg-mark','aria-hidden':'true'},'└'),'Supervision team',2);
  const stampColour=<T extends Element>(n:T,ck?:PrintColourKey):T=>{
    if(!ck)return n;
    return key.mark(n,ck.key,ck.swatch||'duty-'+ck.colour,ck.label,0);
  };
  const stampMark=(k:MarkKey|'ext',override?:LegendItem):HTMLElement|null=>{
    if(markMode==='off')return null;
    const item:LegendItem|undefined=k==='ext'?EXTERNAL_MARK:(override||legendMark(k));
    if(!item||item.on===false)return null;
    const node=markBadge(item,markMode),sw=markBadge(item,markMode);
    return key.mark(node,'mark:'+item.key,sw,item.label,markOrder({order:item.order??4}));
  };

  // Week view row headers already name every duty type with its colour pill when Colour by is Duty type.
  const dropDutyTypes=data.mode==='week'&&data.colour_by==='type'&&data.self_keyed_duties!==false;
  const isDutyKey=(k:string)=>k.startsWith('t:')||k.startsWith('c:t:');

  /** Build one person pill with whole-word wrapping and non-breaking attachment of last word + marks + first tag chip. */
  function personChip(s:PrintSession,p:PrintParticipant,isSup:boolean,inTree:boolean):HTMLElement{
    const full=fullName(p.person_id),own=!!data.own_person_id&&p.person_id===data.own_person_id&&s.participants.length===1;
    const label=own?ownSummary(s):shownName(p.person_id);
    const hue=p.hue||s.colour;
    const marks:HTMLElement[]=[];
    if(!s.context&&markMode!=='off'){
      if(p.team_lead&&prop('lead').on){const m=stampMark('lead');if(m)marks.push(m);}
      if(p.overtime&&prop('overtime').on){const m=stampMark('ot');if(m)marks.push(m);}
      if(p.external){const m=stampMark('ext');if(m)marks.push(m);}
      if(!inTree&&p.participation==='supervisor'){const m=stampMark('sup');if(m)marks.push(m);}
      if(!inTree&&p.participation==='trainee'){const m=stampMark('tr');if(m)marks.push(m);}
    }
    // Optional inline properties (code on Week/Month; time/location/service/duty/hours on Month when enabled).
    const extras:HTMLElement[]=[];
    if(!s.context){
      if(prop('code').on&&s.type_code){
        const c=el('span',{class:'pchip-meta','data-part':'code'},bidi(s.type_code));
        key.mark(c,'code',el('span',{class:'pchip-meta lg-mark','aria-hidden':'true'},'M'),'Duty code',2);
        extras.push(c);
      }
      if(data.mode==='month'){
        if(prop('location').on&&s.location_name&&data.group_by!=='location')extras.push(el('span',{class:'pchip-meta','data-part':'location'},bidi(s.location_name)));
        if(prop('duty').on&&s.type_name&&data.group_by!=='type')extras.push(el('span',{class:'pchip-meta','data-part':'duty'},bidi(s.type_name)));
        if(prop('hours').on&&s.hours)extras.push(el('span',{class:'pchip-meta','data-part':'hours',dir:'ltr'},s.hours));
      }
    }
    const personTags=!s.context&&prop('tags').on?(data.people[p.person_id]?.tags||[]):[];
    const tagForm=prop('tags').form;

    const chip=el('span',{
      class:`pchip sp-pchip${s.context?' sd-greychip':' duty-'+hue}${isSup?' sup':''}${p.absent?' absent':''}${p.proposed_remove?' proposed-remove':''}`,
      'data-person':p.person_id,
      'data-shift':s.id,
      'aria-label':`${full}, ${s.type_name}, ${s.time}`,
    });
    if(s.context)stampCtx(chip);
    else if(p.colour_key&&!(dropDutyTypes&&isDutyKey(p.colour_key.key)))stampColour(chip,p.colour_key);
    else if(s.colour_key&&!(dropDutyTypes&&isDutyKey(s.colour_key.key)))stampColour(chip,s.colour_key);
    if(p.absent)key.mark(chip,'absent',el('span',{class:'pchip absent lg-mark','aria-hidden':'true'},'Name'),'Absent: leave or rotation',3);
    if(p.proposed_remove)key.mark(chip,'remove',el('span',{class:'pchip proposed-remove lg-mark','aria-hidden':'true'},'Name'),'Proposed removal',3);

    // Person pill via SSOT personPill (no screen narrow/tight alt forms on paper); marks + first tag attach via
    // U+2060 + `.nw` so marks and first tag never orphan onto a new line alone.
    const tail:Node[]=[];
    if(marks.length||extras.length){
      tail.push(document.createTextNode(WORD_JOINER),el('span',{class:'nw sp-marks'},...marks,...extras));
    }
    if(personTags.length){
      if(tagForm==='text'){
        tail.push(document.createTextNode(' '),el('span',{class:'pchip-meta pchip-tags','data-part':'tags'},...personTags.flatMap((t,i)=>i?[' ','#',bidi(t.name)]:['#',bidi(t.name)])));
      }else{
        const chips=personTags.map(t=>el('span',{class:`tag-chip duty-${t.colour}`,'data-lg-self':''},'#',bidi(t.name)));
        const first=el('span',{class:'nw sp-tag-first'},chips[0]);
        const rest=chips.slice(1).flatMap(c=>[' ',c]);
        tail.push(document.createTextNode(WORD_JOINER),el('span',{class:'pchip-tags','data-part':'tags'},first,...rest));
      }
    }
    personPill({base:chip,label,full,sup:isSup,extra:tail});
    return chip;
  }

  function ownSummary(s:PrintSession):string{
    const named=new Set<string>([data.group_by,data.then_by]);
    return [named.has('time')?'':s.time,named.has('location')?'':s.location_name].filter(Boolean).join(' · ')||'On duty';
  }

  /** Build all content nodes (teams, standalone pills, open places, closed pill) for one session. */
  function sessionNodes(s:PrintSession):HTMLElement[]{
    sessionsRendered++;
    const out:HTMLElement[]=[];
    if(s.closed){
      const c=el('span',{class:'pchip closed','data-shift':s.id},'Closed');
      if(s.context)stampCtx(c);
      out.push(c);
      return out;
    }
    const groups=showPairs?teamGroups(s.participants):s.participants.map(p=>[{p,depth:0,missing:false,trainees:0}]);
    for(const team of groups){
      if(showPairs&&team.length>1){
        const [sup,...kids]=team;
        const supChip=personChip(s,sup.p,true,true);
        const rows=kids.map((k,idx)=>el('div',{class:'tm-row tm-tr sp-tree-row'},
          el('span',{class:'sp-branch','aria-hidden':'true'},idx===kids.length-1?'└':'├'),
          personChip(s,k.p,false,true)));
        const box=el('div',{
          class:`team-box ${data.team_layout||'tree'} sp-team${s.context?'':' duty-'+s.colour}`,
          role:'group',
          'data-shift':s.id,
          'aria-label':`${fullName(sup.p.person_id)} supervising ${kids.map(k=>fullName(k.p.person_id)).join(', ')}`,
        },el('div',{class:'tm-row tm-sup'},supChip),el('div',{class:'tm-kids sp-tree-kids'},...rows));
        stampTree(box);
        out.push(box);
      }else{
        for(const entry of team)out.push(personChip(s,entry.p,false,false));
      }
    }
    if(s.hidden_count&&s.hidden_count>0){
      const o=el('span',{class:'pchip others','data-shift':s.id},el('span',{class:'pchip-text'},`+${s.hidden_count}`));
      key.mark(o,'others',el('span',{class:'pchip others lg-mark','aria-hidden':'true'},'+2'),'Others on the session, not shown by the search',3);
      out.push(o);
    }
    for(const a of s.proposed_additions||[]){
      const add=personPill({base:el('span',{class:`sp-pchip proposed-add duty-${s.colour}`,'data-person':a.person_id,'data-shift':s.id,'aria-label':`Proposed: ${fullName(a.person_id)}`}),
        label:'+ '+shownName(a.person_id),full:fullName(a.person_id)});
      key.mark(add,'add',el('span',{class:'pchip proposed-add lg-mark','aria-hidden':'true'},'+ Name'),'Proposed addition',3);
      out.push(add);
    }
    if(!s.context&&s.open_places&&s.open_places>0&&prop('open').on){
      const text=s.open_form==='count'||prop('open').form==='count'?`+${s.open_places}`:`+ ${s.open_places} open place${s.open_places>1?'s':''}`;
      out.push(stampOpen(el('span',{class:'pchip gap','data-shift':s.id},el('span',{class:'pchip-text'},text))));
    }else if(!s.context&&s.role_gap&&prop('open').on){
      const words=s.role_gap==='lead'?(prop('open').form==='count'?(legendMark('lead').short+'?'):'Choose team lead'):'Needs a skill or supervisor';
      const g=el('span',{class:'pchip gap role-gap','data-shift':s.id},el('span',{class:'pchip-text'},words));
      key.mark(g,'role-gap',el('span',{class:'pchip gap role-gap lg-mark','aria-hidden':'true'},'!'),words,3);
      out.push(g);
    }else if(!s.participants.length&&!(s.proposed_additions?.length)){
      const emptyLabel=s.context?'No one':'No one yet';
      const n=el('span',{class:'pchip '+(s.context?'sd-greychip':'empty'),'data-shift':s.id},el('span',{class:'pchip-text'},emptyLabel));
      if(s.context)stampCtx(n);
      out.push(n);
    }
    return out;
  }

  function tally(list:readonly PrintSession[]){
    const live=list.filter(s=>!s.closed);
    return {
      need:live.reduce((a,s)=>a+(s.required||0),0),
      have:live.reduce((a,s)=>a+(s.filled||0),0),
      sessions:live.length,
      open:live.reduce((a,s)=>a+(s.open_places||0),0),
    };
  }

  const byDay=new Map<string,PrintSession[]>();
  for(const s of inView){const l=byDay.get(s.day)||[];l.push(s);byDay.set(s.day,l);}
  const onDay=(d:string)=>byDay.get(d)||[];

  const grid=data.mode==='month'?buildMonth():buildWeek();

  if(sessionsRendered!==sessionsInView){
    throw new Error(`Print completeness mismatch: rendered ${sessionsRendered} of ${sessionsInView} sessions in view.`);
  }
  grid.dataset.spMode=data.mode;
  grid.dataset.spSessionsInView=String(sessionsInView);
  grid.dataset.spSessionsRendered=String(sessionsRendered);

  // Synchronously flush key items into DOM so pagesOf can clone/filter immediately.
  key.follow([grid]);
  const root=el('div',{class:'sp-root'},grid);
  return {root,legend:key.root,sessionsInView,sessionsRendered,dropDutyTypes};

  // ---- Week paper grid ----
  function buildWeek():HTMLElement{
    const days=data.days;
    const g=el('div',{class:'wk-grid sp-grid sp-week'+(data.compact?' compact':'')+(days.length>7?' long':''),role:'table','aria-label':'Week schedule'});
    g.style.setProperty('--days',String(days.length));
    const cornerLabel=({service:'Service',type:'Duty type',location:'Location',time:'Duty time',none:'Session'} as Record<string,string>)[data.group_by]||'Service';
    const head=el('div',{class:'wk-row wk-head',role:'row'},el('div',{class:'wk-corner',role:'columnheader'},cornerLabel));
    for(const d of days){
      const wknd=isWknd(d),out=outside(d),t=tally(onDay(d));
      const short=t.open>0;
      const cov=data.staffing&&!out?el('span',{class:'wk-cov',dir:'ltr'},!t.sessions?'—':data.checked&&data.checks!==false?`${t.have}/${t.need}`:String(t.sessions)):null;
      const markers=(data.date_markers?.[d]||[]).map(m=>el('span',{class:`sp-date-mark${m.colour?' duty-'+m.colour:''}`},bidi(m.name)));
      const cell=el('div',{class:`wk-day${wknd?' weekend':''}${short?' short':''}${out?' sd-ctx':''}${data.draft_bounds&&d===data.draft_bounds[0]?' sd-edge':''}`,role:'columnheader'},
        el('div',{class:'wk-day-top'},el('strong',{},dayName(d)),el('span',{},String(Number(d.slice(8)))),cov),
        markers.length?el('div',{class:'sp-date-marks'},...markers):'');
      if(wknd)stampWeekend(cell);
      if(out){stampOutside(cell);if(inForce(d))stampCtx(cell);}
      head.append(cell);
    }
    g.append(head);

    if(!inView.length){
      g.append(el('div',{class:'wk-empty'},el('p',{class:'muted'},data.empty_title||'No sessions')));
      return g;
    }

    const thenBy=data.group_by!=='none'&&data.then_by!=='none'&&data.then_by!==data.group_by?data.then_by:null;
    const groups=new Map<string,{name:string;rows:Map<string,{sub:string;type:string;place:string;time:string;service:string;hours:string;colour:string;shifts:PrintSession[]}>}>();
    for(const s of inView){
      const gn=dimValue(data.group_by,s),sub=thenBy?dimValue(thenBy,s):'';
      if(!groups.has(gn))groups.set(gn,{name:gn,rows:new Map()});
      const rk=`${sub}|${s.type_id}|${s.location_id}|${s.time}${prop('service').on||thenBy==='service'?'|'+s.service_name:''}`;
      const rows=groups.get(gn)!.rows;
      if(!rows.has(rk))rows.set(rk,{sub,type:s.type_name,place:placeShort(s.location_name,gn),time:s.time,service:s.service_name,hours:s.hours,colour:s.colour,shifts:[]});
      rows.get(rk)!.shifts.push(s);
    }
    const ordered=[...groups.values()].sort((a,b)=>byValue(a.name,b.name,groupWay(data.group_sort,data.group_by)));
    const coloursGroups=data.group_by==='service'&&data.colour_by==='service'||data.group_by==='type'&&data.colour_by==='type';

    const groupHue=(list:PrintSession[])=>{
      const s0=list[0];if(!s0||!coloursGroups)return 'slate';
      return data.group_by==='service'?(data.service_hues?.[s0.service_ids[0]]||s0.colour):s0.colour;
    };

    const rowFacts=(r:{time:string;place:string;service:string;hours:string})=>{
      const text={time:r.time,location:r.place,service:r.service,hours:r.hours};
      const headed=new Set<string>([data.group_by,thenBy||'']);
      return ROW_FACTS.map(k=>({k,p:prop(k)})).filter(x=>x.p.on&&!headed.has(x.k))
        .sort((a,b)=>data.properties.indexOf(a.p)-data.properties.indexOf(b.p))
        .map(({k,p})=>el('span',{class:(p.form==='chip'?'wk-fact chip':'wk-fact')+' wk-fact-'+k,dir:k==='time'||k==='hours'?'ltr':undefined},k==='time'||k==='hours'?text[k]:bidi(text[k])));
    };

    const groupRow=(name:string,all:PrintSession[],sub:boolean)=>{
      const hue=sub?'slate':groupHue(all);
      const gh=el('div',{class:`wk-group-head sp-group-head duty-${hue}`,role:'rowheader'},
        el('span',{class:'sp-group-title'},el('span',{class:`wk-swatch duty-${hue}`,'aria-hidden':'true'}),el('strong',{class:'clamp-2'},bidi(name)),el('span',{class:'wk-count',dir:'ltr'},String(all.length))));
      if(!sub&&all[0]&&coloursGroups&&all[0].colour_key&&!(dropDutyTypes&&isDutyKey(all[0].colour_key.key)))stampColour(gh,all[0].colour_key);
      const row=el('div',{class:'wk-row wk-group'+(sub?' wk-subgroup':''),role:'row'},gh);
      for(const d of days){
        const wknd=isWknd(d),out=outside(d);
        const t=tally(all.filter(s=>s.day===d));
        const showSum=data.staffing&&!out&&(ordered.length>1||sub);
        const cell=el('div',{class:`wk-cell${showSum?' wk-sum':''}${wknd?' weekend':''}${out?' sd-ctx':''}`,role:'cell'},
          !showSum?'':!t.sessions?el('span',{class:'wk-none'},'—'):data.checked&&t.need?el('span',{class:t.open?'short':'ok'},el('b',{},`${t.have}/${t.need}`),t.open?' short':' filled'):el('span',{class:'wk-none'},plural(t.sessions,'session')));
        if(wknd)stampWeekend(cell);
        row.append(cell);
      }
      return row;
    };

    const appendRows=(list:{type:string;place:string;time:string;service:string;hours:string;colour:string;shifts:PrintSession[]}[])=>{
      const sorted=[...list].sort((a,b)=>data.sort_by==='type'?a.type.localeCompare(b.type)||a.time.localeCompare(b.time)
        :data.sort_by==='place'?a.place.localeCompare(b.place)||a.time.localeCompare(b.time)
        :a.time.localeCompare(b.time)||a.type.localeCompare(b.type)||a.place.localeCompare(b.place));
      for(const r of sorted){
        const rh=el('div',{class:`wk-rowhead sp-rowhead duty-${r.colour}`,role:'rowheader'},
          el('div',{class:'wk-rowhead-in'},el('span',{class:`sp-duty-pill duty-${r.colour} clamp-2`},bidi(r.type)),el('small',{},...rowFacts(r))));
        if(!dropDutyTypes&&r.shifts[0]?.colour_key)stampColour(rh,r.shifts[0].colour_key);
        const row=el('div',{class:'wk-row sp-row',role:'row'},rh);
        for(const d of days){
          const wknd=isWknd(d),out=outside(d);
          const here=r.shifts.filter(s=>s.day===d).sort((a,b)=>a.start.localeCompare(b.start));
          const cell=el('div',{class:`wk-cell sp-cell${wknd?' weekend':''}${out?' sd-ctx':''}${here.length===1?' sp-block duty-'+here[0].colour:''}`,role:'cell'});
          if(wknd)stampWeekend(cell);
          if(here.length===1){
            const s=here[0];
            cell.dataset.spSession=s.id;cell.dataset.shift=s.id;
            cell.append(...sessionNodes(s));
          }else if(here.length>1){
            cell.classList.add('sp-multi');
            for(const s of here){
              const headMeta=s.time&&here.some(x=>x.time!==s.time)?el('div',{class:'sp-session-head'},el('span',{class:`sp-pill duty-${s.colour}`,dir:'ltr'},s.time)):'';
              const block=el('div',{class:`sp-session sp-block duty-${s.colour}`,'data-sp-session':s.id,'data-shift':s.id},headMeta,el('div',{class:'sp-session-body'},...sessionNodes(s)));
              cell.append(block);
            }
          }
          row.append(cell);
        }
        g.append(row);
      }
    };

    for(const group of ordered){
      const rows=[...group.rows.values()],all=rows.flatMap(r=>r.shifts);
      g.append(groupRow(group.name,all,false));
      if(!thenBy){appendRows(rows);continue;}
      const subs=new Map<string,typeof rows>();
      for(const r of rows)subs.set(r.sub,[...(subs.get(r.sub)||[]),r]);
      for(const [sub,list] of [...subs].sort((a,b)=>byValue(a[0],b[0],groupWay(data.group_sort,thenBy)))){
        g.append(groupRow(sub,list.flatMap(r=>r.shifts),true));
        appendRows(list);
      }
    }
    return g;
  }

  // ---- Month paper grid (compact calendar flow, single weekday header row, tinted service blocks) ----
  function buildMonth():HTMLElement{
    const days=data.days,js=(data.week_start+1)%7;
    const cols=[...new Set(days.map(dayDow))].sort((a,b)=>(a-js+7)%7-(b-js+7)%7);
    const g=el('div',{class:'wk-grid sp-grid sp-month mo'+(data.compact?' compact':''),role:'table','aria-label':'Month schedule'});
    g.style.setProperty('--days',String(cols.length));

    // Single weekday header row (never repeated between calendar weeks on printed Month sheets).
    const head=el('div',{class:'wk-row wk-head sp-mo-head',role:'row'});
    for(const c of cols){
      const wknd=weekendSet.has((c+6)%7);
      const cell=el('div',{class:`wk-day${wknd?' weekend':''}`,role:'columnheader'},el('div',{class:'wk-day-top'},el('strong',{},dayName(addDays('2026-01-04',c)))));
      if(wknd)stampWeekend(cell);
      head.append(cell);
    }
    g.append(head);

    const starts=[...new Set(days.map(d=>addDays(d,-((dayDow(d)-js+7)%7))))];
    for(const start of starts){
      const week=cols.map(c=>addDays(start,(c-js+7)%7));
      const row=el('div',{class:'wk-row sp-mo-week',role:'row','data-sp-week':start});
      for(const d of week){
        const inMonth=daySet.has(d),wknd=isWknd(d),out=inMonth&&outside(d);
        const daySessions=inMonth?[...onDay(d)].sort((a,b)=>a.start.localeCompare(b.start)):[];
        const num=Number(d.slice(8)),dayTag=num===1||d===days[0]?`${num} ${monthShort(d)}`:String(num);
        const t=tally(daySessions);
        const cov=inMonth&&data.staffing&&!out&&t.sessions?el('span',{class:'wk-cov',dir:'ltr'},data.checked&&data.checks!==false?`${t.have}/${t.need}`:String(t.sessions)):null;
        const markers=inMonth?(data.date_markers?.[d]||[]).map(m=>el('span',{class:`sp-date-mark${m.colour?' duty-'+m.colour:''}`},bidi(m.name))):[];
        const cell=el('div',{class:`wk-cell sp-cell sp-mo-cell${inMonth?'':' mo-out'}${wknd&&inMonth?' weekend':''}${out?' sd-ctx':''}`,role:'cell','data-day':d},
          el('div',{class:'sp-mo-dayhead'},el('span',{class:'sp-day-num'},dayTag),cov,markers.length?el('span',{class:'sp-date-marks'},...markers):''));
        if(wknd&&inMonth)stampWeekend(cell);
        if(out){stampOutside(cell);if(inForce(d))stampCtx(cell);}

        if(daySessions.length){
          // Group sessions inside the day cell into softly tinted service/group blocks with high-contrast pill headers.
          const blocks=new Map<string,{name:string;hue:string;colourKey?:PrintColourKey;sessions:PrintSession[]}>();
          for(const s of daySessions){
            const gn=dimValue(data.group_by,s);
            if(!blocks.has(gn)){
              const bh=data.group_by==='service'?(data.service_hues?.[s.service_ids[0]]||s.colour):s.colour;
              const ck=data.colour_by==='service'&&s.service_ids[0]?{key:'c:s:'+s.service_ids[0],label:gn,colour:bh}:s.colour_key;
              blocks.set(gn,{name:gn,hue:bh,colourKey:ck,sessions:[]});
            }
            blocks.get(gn)!.sessions.push(s);
          }
          const ordered=[...blocks.values()].sort((a,b)=>byValue(a.name,b.name,groupWay(data.group_sort,data.group_by)));
          for(const b of ordered){
            const pill=el('span',{class:`sp-pill duty-${b.hue}`},bidi(b.name));
            if(b.colourKey)stampColour(pill,b.colourKey);
            const blockEl=el('div',{class:`sp-block duty-${b.hue}`,'data-sp-group':b.name},el('div',{class:'sp-block-head'},pill));
            const sorted=[...b.sessions].sort((a,b2)=>a.start.localeCompare(b2.start));
            for(const s of sorted){
              const showTime=prop('time').on&&data.group_by!=='time'&&(sorted.length>1||s.time);
              const meta=showTime?el('div',{class:'sp-session-meta'},el('span',{class:'sp-time',dir:'ltr'},s.time)):'';
              blockEl.append(el('div',{class:'sp-session','data-sp-session':s.id,'data-shift':s.id},meta,el('div',{class:'sp-session-body'},...sessionNodes(s))));
            }
            cell.append(blockEl);
          }
        }
        row.append(cell);
      }
      g.append(row);
    }
    if(!inView.length){
      g.append(el('div',{class:'wk-empty'},el('p',{class:'muted'},data.empty_title||'No sessions')));
    }
    return g;
  }
}

/** Build structured `PrintData` from the Schedule's live state (reuses planner_week / schedule_item single sources). */
export function buildPrintData(ctx:Context,data:WorkspaceData,o:{
  mode:'week'|'month';
  days:string[];
  weekStart:number;
  label:PersonLabel;
  proposal?:{additions:Row[];removals:Row[]}|null;
  tallies?:boolean;
  checks?:boolean;
  ownPersonId?:string|null;
  emptyTitle?:string;
}):PrintData{
  const zone=ctx.me.organisation.timezone,w=data.workspace,checked=!!w.validation,checks=o.checks!==false;
  const props=propertiesOf(weekView.props,o.mode==='month'?'pill':'card');
  const openProp=props.find(p=>p.key==='open');
  const services=new Map((ctx.catalogues.services||[]).map(s=>[s.id,s]));
  const locations=new Map((ctx.catalogues.locations||[]).map(l=>[l.id,l]));
  const peopleMap=new Map(ctx.catalogues.people.map(p=>[p.id,p]));
  const heldTags=personTags(ctx.catalogues);
  const cover=coverOf(data);
  const findings=(w.validation?.findings||[]) as unknown as Row[];
  const byShift=new Map<string,Row[]>(),errsByShift=new Map<string,Row[]>(),errsByPerson=new Map<string,Row[]>();
  for(const f of findings){
    if(!f.shift_id)continue;
    const list=byShift.get(f.shift_id)||[];list.push(f);byShift.set(f.shift_id,list);
    if(f.severity==='error'){
      const se=errsByShift.get(f.shift_id)||[];se.push(f);errsByShift.set(f.shift_id,se);
      if(f.person_id){const k=f.shift_id+'|'+f.person_id;const pe=errsByPerson.get(k)||[];pe.push(f);errsByPerson.set(k,pe);}
    }
  }
  const dayOf=(s:Row)=>toLocal(s.start,zone).slice(0,10);
  const daySet=new Set(o.days);
  const inPeriod=(data.shifts as Row[]).filter(s=>daySet.has(dayOf(s))&&(!weekView.onlyOpen||!!cover.get(s.id)?.gap)&&(!weekView.onlyIssues||(errsByShift.get(s.id)?.length||0)>0));

  // Membership & time-of-day lookups for Colour by (matching planner_week.ts colourRule).
  const firstDay=o.days[0]||'',lastDay=o.days.at(-1)||'';
  const current=(r:Row)=>(!r.starts_on||r.starts_on<=lastDay)&&(!r.ends_on||r.ends_on>firstDay);
  const memberOf=new Map<string,Row>(),rankById=new Map((ctx.catalogues.categories||[]).map(c=>[c.id,c]));
  for(const r of ctx.catalogues.memberships||[])if(!memberOf.has(r.person_id)&&current(r))memberOf.set(r.person_id,r);
  const roleOf=(pid:string)=>{const m=memberOf.get(pid);return m?rankById.get(m.category_id):undefined;};
  const times=timesOfDay(ctx.me.department),partOf=(s:Row)=>timeOfDayAt(times,toLocal(s.start,zone).slice(11,16));
  const tagOf=(pid:string)=>priorityTag(heldTags.get(pid),weekView.colourTags);

  const sessionColour=(s:Row):{colour:string;colour_key:PrintColourKey}=>{
    if(weekView.colourBy==='service'){
      const id=String(s.service_ids?.[0]||'');
      const c=colourOf(services.get(id),id);
      return {colour:c,colour_key:{key:'c:s:'+id,label:labelOf(services.get(id))||'No service',colour:c}};
    }
    if(weekView.colourBy==='time_of_day'){
      const t=partOf(s);
      return {colour:t.colour,colour_key:{key:'c:d:'+t.code,label:`${t.name} from ${t.start}`,colour:t.colour}};
    }
    const c=dutyColour(s);
    return {colour:c,colour_key:{key:'c:t:'+s.assignment_type_id,label:String(s.type_snapshot?.name||''),colour:c}};
  };

  const participantColour=(s:Row,pid:string,base:{colour:string;colour_key:PrintColourKey}):{hue:string;colour_key:PrintColourKey}=>{
    if(weekView.colourBy==='person'){
      const c=colourOf(peopleMap.get(pid),pid);
      return {hue:c,colour_key:{key:'c:p',label:'Colour: one per person',colour:c,swatch:'lg-people'}};
    }
    if(weekView.colourBy==='tag'){
      const t=tagOf(pid),c=t?colourOf(t):'slate';
      return {hue:c,colour_key:{key:'c:g:'+(t?.id||''),label:t?'#'+t.name:'No chosen tag',colour:c}};
    }
    if(weekView.colourBy==='role'){
      const r=roleOf(pid),c=rankColour(r?.id||'');
      return {hue:c,colour_key:{key:'c:r:'+(r?.id||''),label:r?labelOf(r):'No rank',colour:c}};
    }
    return {hue:base.colour,colour_key:base.colour_key};
  };

  const showPairs=pairsShown(o.mode==='month'?'pill':'card');
  const people:Record<string,PrintPerson>={};
  for(const p of ctx.catalogues.people){
    people[p.id]={
      id:p.id,
      display_name:fullNameOf(p),
      short_code:String(p.short_code||''),
      pager:String(p.pager||''),
      staff_number:String(p.staff_number||''),
      tags:(heldTags.get(p.id)||[]).map(t=>({id:String(t.id),name:String(t.name),colour:colourOf(t)})),
    };
  }
  const service_hues:Record<string,string>={};
  for(const [id,s] of services)service_hues[id]=colourOf(s,id);

  const sessions:PrintSession[]=inPeriod.map(s=>{
    const c=cover.get(s.id),base=sessionColour(s);
    const drawn=drawnPeople(s),removed=new Set((o.proposal?.removals||[]).filter(r=>r.shift_id===s.id).map(r=>r.assignment_id));
    const adds=(o.proposal?.additions||[]).filter(a=>a.shift_id===s.id);
    const absent=absentFrom(s,byShift.get(s.id)||[],ctx.me.person_id);
    const teams=showPairs?teamGroups(s.participants as Row[]):[];
    const boxShortfall=teams.some(t=>statesShortfall(teamProblem(t,s.participants as Row[],pid=>errsByPerson.get(s.id+'|'+pid)||[])));
    const errs=errsByShift.get(s.id)||[];
    const boxTells=showPairs&&errs.length>0&&errs.every(f=>BOX_CODES.has(String(f.code)))&&teams.some(t=>!!teamProblem(t,s.participants as Row[],pid=>errsByPerson.get(s.id+'|'+pid)||[]));
    const open=openProp?.on?Math.max(0,openBeside(c,boxShortfall)-adds.length+removed.size):0;
    const rg=openProp?.on&&!open&&!adds.length&&!boxTells?(roleGap(data,s.id,c)||null):null;
    const h=(Date.parse(s.end)-Date.parse(s.start))/36e5;
    const sIds=(s.service_ids||[]) as string[];
    const sName=sIds.map(id=>labelOf(services.get(id))).sort().join(' + ')||'No service';
    return {
      id:String(s.id),
      day:dayOf(s),
      start:String(s.start),
      end:String(s.end),
      time:dutyTime(s,zone),
      hours:`${Number.isInteger(h)?h:h.toFixed(1)} h`,
      type_id:String(s.assignment_type_id),
      type_name:String(s.type_snapshot?.name||''),
      type_code:sessionCode(ctx,s),
      service_ids:sIds,
      service_name:sName,
      location_id:String(s.location_id||''),
      location_name:labelOf(locations.get(s.location_id)),
      colour:base.colour,
      colour_key:base.colour_key,
      participants:drawn.shown.map((p:Row)=>{
        const pc=participantColour(s,String(p.person_id),base);
        return {
          id:String(p.id),
          person_id:String(p.person_id),
          start:String(p.start||s.start),
          end:String(p.end||s.end),
          participation:p.participation?String(p.participation):undefined,
          supervisor_person_id:p.supervisor_person_id?String(p.supervisor_person_id):null,
          team_lead:!!p.team_lead,
          overtime:!!p.overtime,
          external:!!p.external,
          absent:absent.has(String(p.person_id)),
          proposed_remove:removed.has(String(p.id)),
          rank:typeof p.rank==='string'?p.rank:undefined,
          hue:pc.hue,
          colour_key:pc.colour_key,
        };
      }),
      hidden_count:drawn.hidden.length,
      closed:isClosed(s),
      context:!!s.context,
      open_places:open,
      open_form:openProp?.form as PrintSession['open_form'],
      role_gap:rg,
      proposed_additions:adds.map(a=>({person_id:String(a.participant.person_id)})),
      required:c?.required||0,
      filled:c?Math.min(c.required,c.available):0,
    };
  });

  const date_markers:Record<string,{name:string;colour?:string}[]>={};
  if(data.date_set_markers){
    for(const [d,ms] of Object.entries(data.date_set_markers)){
      date_markers[d]=ms.map(m=>({name:m.name}));
    }
  }

  return {
    mode:o.mode,
    days:[...o.days],
    week_start:o.weekStart,
    weekend_days:[...WEEKEND_DAYS],
    timezone:zone,
    sessions,
    people,
    label:o.label,
    group_by:weekView.groupBy,
    then_by:o.mode==='week'?weekView.thenBy:'none',
    group_sort:[...weekView.groupSort],
    sort_by:weekView.sortBy,
    colour_by:weekView.colourBy,
    properties:props,
    compact:weekView.compact,
    staffing:o.tallies!==false&&weekView.staffing,
    checked,
    checks,
    team_layout:teamLayout(),
    show_pairs:showPairs,
    marks:'icons',
    draft_bounds:data.context?[String(w.starts_on),String(w.ends_on)]:null,
    published_ranges:(data.published||[]) as [string,string][],
    date_markers,
    service_hues,
    own_person_id:o.ownPersonId||null,
    empty_title:o.emptyTitle,
  };
}
