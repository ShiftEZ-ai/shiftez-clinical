/** The grid with any rows by any columns: what the Week grid (planner_week.ts: a duty's rows by days) and today's table of
 *  counts cannot draw. Its headings are the Week grid's, its people the other layouts' (schedule_people.ts). */
import {el,formatDate,formatTime,groupToggle,LEGEND_ORDER,plural} from './dom.js';
import {markToday,markWeekend,ownDutyNotice,roving,scheduleWidths} from './planner_week.js';
import {sessionCode} from './schedule_item.js';
import {dayHead,dayNumber,dayNumbers,factsOf,headed,lockOf,lockWords,waitOf,waitWords,weekdayName,type LayoutBoard} from './schedule_layout.js';
import {dayIssues,dressSessions,markMore,markAround} from './schedule_dress.js';
import {carryIssues} from './issue_marker.js';
import {sessionPeople} from './schedule_people.js';
import {iconTile} from './wb_grid.js';
import {wbIcon} from './wb_icons.js';
import {OPEN_NAMED,wbDim,type DimGroup,type Dims} from './wb_dims.js';
import type {ScheduleView,WbDim} from './wb_view.js';
import type {Row} from './types.js';

/** The people a cell is about: those with each of these values (a rank, a tag, themselves). */
type Scope=readonly (readonly [WbDim,string])[];
export type MatrixColumn={key:string;head:string;sub?:string;label:string;/** The day it is, when it is one. */day?:string;/** The person it is, when it is one. */person?:string;weekend?:boolean;today?:boolean};
export interface MatrixOptions{view:ScheduleView;dims:Dims;columns:readonly MatrixColumn[];/** The columns of a session, or of one person on it. */columnsOf:(session:Row,person?:Row)=>string[];
  toggle:(group:string)=>void;/** For paper: every session, nothing to press. */still?:boolean;/** Sessions of a cell drawn before "+N". */limit?:number}

export function matrixLayout(host:HTMLElement,b:LayoutBoard,o:MatrixOptions):void{
  const {view:v,dims}=o,rows=(v.rows==='none'?'duty':v.rows) as WbDim,then=v.then==='none'||v.then===v.group?null:v.then,facts=factsOf(b);
  const byColumn=!['day','week','weekday','month','date'].includes(v.columns)&&wbDim(v.columns as WbDim).person;
  const people=new Map((b.ctx.catalogues.people||[]).map(p=>[String(p.id),p])),code=(id:string)=>String(people.get(id)?.short_code||'')||b.name(id);
  const coded:LayoutBoard=v.cells==='codes'?{...b,name:code}:b;
  const grid=el('planner-scroll-box',{class:'wk-grid mx-grid',role:'grid','aria-label':`${wbDim(rows).many} by ${o.columns[0]?.day?'day':'column'}`});
  grid.style.setProperty('--days',String(Math.max(1,o.columns.length)));
  const shade=<E extends Element>(n:E,c:MatrixColumn)=>{if(c.weekend&&b.shadeWeekends){n.classList.add('weekend');markWeekend(b.legend,n);}if(c.today){n.classList.add('today');markToday(b.legend,n);}if(c.day)markAround(b,n,c.day);return n;};
  const corner=el('div',{class:'wk-corner',role:'columnheader'},[v.group==='none'?'':wbDim(v.group).label,then?wbDim(then).label:'',wbDim(rows).label].filter(Boolean).join(' · '));
  const columnIcon=(c:MatrixColumn)=>{const icon=c.day||c.sub!==undefined?null:dims.icon(v.columns as WbDim,c.key);return icon?iconTile(icon,dims.hue(v.columns as WbDim,c.key)):null;};
  const inColumn=(list:readonly Row[],c:MatrixColumn)=>list.filter(s=>columns(s).includes(c.key));
  const memo=new Map<Row,string[]>(),columns=(s:Row)=>{let k=memo.get(s);if(!k)memo.set(s,k=byColumn?[...new Set((s.participants as Row[]).flatMap(p=>o.columnsOf(s,p)))]:o.columnsOf(s));return k;};
  const heads=o.columns.map(c=>shade(el('div',{class:'wk-day mx-day',role:'columnheader','aria-label':c.label},
    ...(c.day?dayHead(b,c.day,dayNumbers(b,inColumn(b.sessions,c))):[columnIcon(c),headed(b,c,el('strong',{class:'truncate'},c.head)),c.sub?el('span',{},c.sub):null])),c));
  grid.append(el('div',{class:'wk-row wk-head',role:'row'},corner,...heads));
  scheduleWidths(grid,{row:corner,col:heads[0],colKey:'date'});
  const tally=(list:readonly Row[])=>{const t=facts.tally(list);return t.need?`${t.have}/${t.need}`:String(list.length);};
  const short=(list:readonly Row[])=>facts.tally(list).short;

  /** Who of a session this row and column are about: everyone, unless one of them is a person's own value. */
  const about=(s:Row,at:Scope,column:string)=>(s.participants as Row[]).filter(p=>at.every(([dim,key])=>dims.keys(dim,s,p).includes(key))&&(!byColumn||o.columnsOf(s,p).includes(column)));
  const within=(at:Scope,dim:WbDim,key:string):Scope=>wbDim(dim).person?[...at,[dim,key]]:at;
  function item(s:Row,at:Scope,column:string):HTMLElement{
    const personal=at.length>0||byColumn,who=personal?about(s,at,column):null,time=formatTime(s.start,b.zone),type=b.duty(s),own=rows==='person',day=facts.of(s).day,
      // A column that is not a day (a weekday of several weeks, a rank) says which day each one is.
      when=o.columns[0]?.day?time:`${weekdayName(day)} ${dayNumber(day)} ${time}`;
    const personKey=at.find(([dim])=>dim==='person')?.[1],ownPerson=rows!=='person'||personKey===b.ctx.me.person_id;
    const notice=ownPerson?ownDutyNotice(s,b.ctx.me.person_id,!!s.context||b.data.workspace.status==='published'):'';
    const label=`${type.name}, ${formatDate(day,b.zone)} ${time}–${formatTime(s.end,b.zone)}${notice?', '+notice:''}${[lockWords(b,[s]),facts.of(s).old?waitWords(b,1):''].filter(Boolean).map(w=>', '+w).join('')}`;
    // One person's row names the duty and its own availability notice. Every other row names the people, after the duty's time.
    const open=el('button',{type:'button',class:own?`mx-duty duty-${b.tint(s)}`:'mx-time','data-details':'session:'+s.id,'aria-label':label,...(b.hooks?{'data-ctip':label}:{'data-tip':label})},
      ...(own?[type.icon(),el('span',{class:'truncate'},v.cells==='codes'?sessionCode(b.ctx,s):type.name),notice?el('small',{class:'mx-notice'},notice):null,o.columns[0]?.day?null:el('small',{},`${weekdayName(day)} ${dayNumber(day)}`)]:[when]));
    open.addEventListener('click',()=>b.open('session',String(s.id)));
    const person=own&&at.find(([d,k])=>d==='person'&&k)?.[1];
    if(person){dressSessions(b,open,[s],{person,cell:false});if(b.hooks)carryIssues(open,dayIssues(b,[s],person),{title:b.fullName(person),key:b.legend});}else dressSessions(b,open,[s],{cell:false});
    // A row of one person's value cannot hold the session's open places: they belong to nobody yet.
    const names=own?[]:who?sessionPeople(coded,{...s,participants:who} as Row,{teams:false,gaps:at.some(([,key])=>key===''),still:o.still}):sessionPeople(coded,s,{limit:o.still?undefined:v.teamRows,still:o.still});
    return b.legend.mark(el('div',{class:'mx-item'+(facts.of(s).state==='closed'?' closed':'')+(s.context?' wl-ctx':''),'data-session':String(s.id)},rows==='duty'||rows==='time'?null:open,...names,!names.length&&(rows==='duty'||rows==='time')?open:null,!own&&notice?el('small',{class:'mx-notice'},notice):null,lockOf(b,[s]),waitOf(b,[s])),
      'c:'+type.key,el('span',{class:'wl-ico duty-'+type.hue,'aria-hidden':'true'},type.icon()||''),type.name,LEGEND_ORDER.colour);
  }
  /** How many of a cell or a heading: places filled of those needed, or, for people's own values, their duties. An open
   *  place belongs to nobody yet, so only the row of nobody counts it. */
  function count(list:readonly Row[],at:Scope,c:MatrixColumn,name:string):HTMLElement{
    const personal=at.length>0||byColumn,nobody=at.some(([dim,key])=>key===''&&OPEN_NAMED.has(dim)),own=personal?list.reduce((sum,s)=>sum+about(s,at,c.key).length,0):0,open=nobody?list.reduce((sum,s)=>sum+dims.openOf(s),0):0;
    const words=!personal?`${tally(list)} places filled`:[own||!open?plural(own,'duty','duties'):'',open?plural(open,'open place','open places'):''].filter(Boolean).join(', ');
    return el('span',{class:'wg-sum '+((personal?open:short(list))?'short':'ok'),role:'img','aria-label':[`${name}, ${c.label}: ${words}`,waitWords(b,list)].filter(Boolean).join(', ')},personal?String(own+open):tally(list),waitOf(b,list));
  }
  const limit=o.still?Infinity:o.limit??12;
  function cell(list:Row[],at:Scope,c:MatrixColumn,name:string):HTMLElement{
    const personal=at.length>0||byColumn,nobody=at.some(([,key])=>key===''),here=inColumn(list,c).filter(s=>!personal||nobody||about(s,at,c.key).length),n=shade(el('div',{class:'wk-cell mx-cell',role:'gridcell'}),c);
    if(!here.length){n.setAttribute('aria-label',`${name}, ${c.label}: none`);return n;}
    if(v.cells==='counts'){n.classList.add('wk-sum');n.append(count(here,at,c,name));return n;}
    n.append(...here.slice(0,limit).map(s=>item(s,at,c.key)));
    if(here.length>limit){const more=el('button',{type:'button',class:'pchip more'},`+${here.length-limit}`);more.setAttribute('aria-label',`${plural(here.length-limit,'more session')} in ${name}, ${c.label}`);
      markMore(b,more,here.slice(limit),`${name}, ${c.label}`,personal&&!nobody?s=>about(s,at,c.key).map(p=>String(p.person_id)):undefined);
      more.addEventListener('click',()=>{const from=n.children.length-1;more.remove();n.append(...here.slice(limit).map(s=>item(s,at,c.key)));n.children[from]?.querySelector('button')?.focus();});n.append(more);}
    return n;
  }
  const lines=(list:Row[],at:Scope)=>{for(const r of dims.groups(list,rows)){
    const icon=r.icon,load=rows==='person'&&r.key&&v.rowHead.load?r.sessions.length:0;
    // A duty's name holds its time and place: the first is the name, the rest stand under it.
    const [first,...rest]=rows==='duty'?r.name.split(' · '):[r.name];
    grid.append(el('div',{class:'wk-row',role:'row'},el('div',{class:'wk-rowhead',role:'rowheader'},el('div',{class:'wk-rowhead-in'},v.rowHead.icon&&icon?iconTile(icon,r.hue):null,headed(b,{person:rows==='person'?r.key:''},el('span',{class:'clamp-2'},first)),
      rest.length||load?el('small',{class:'truncate'},rest.length?rest.join(' · '):plural(load,'duty','duties')):null)),...o.columns.map(c=>cell(r.sessions,within(at,rows,r.key),c,r.name))));}};
  const head=(g:DimGroup,at:Scope,open:boolean,toggle?:()=>void)=>{
    // A Then by heading only names its rows: nothing there opens or closes.
    const t=!toggle?el('span',{class:'mx-name','data-ctip':g.name},el('strong',{class:'clamp-2'},g.name),' ',el('small',{},String(g.sessions.length))):groupToggle(el('strong',{class:'clamp-2'},g.name),g.sessions.length,open,toggle,{cls:'wk-toggle',attrs:{'data-ctip':g.name}});
    headed(b,{person:(toggle?v.group:then)==='person'?g.key:''},t).prepend(...(toggle?[wbIcon(open?'chevron-down':'chevron-right',14)]:[]),...(g.icon?[iconTile(g.icon,g.hue)]:[]));
    grid.append(el('div',{class:'wk-row wk-group'+(toggle?'':' wk-subgroup'),role:'row'},el('div',{class:'wk-group-head',role:'rowheader'},t),
      ...o.columns.map(c=>{const list=inColumn(g.sessions,c);return shade(el('div',{class:'wk-cell wk-sum',role:'gridcell'},list.length?count(list,at,c,g.name):null),c);})));
  };
  for(const g of dims.groups(b.sessions)){
    const at=v.group==='none'?[]:within([],v.group,g.key);
    if(v.group!=='none'){const open=dims.isOpen(g);head(g,at,open,()=>o.toggle(g.key));if(!open)continue;}
    if(!then){lines(g.sessions,at);continue;}
    for(const t of dims.groups(g.sessions,then)){const inner=within(at,then,t.key);head(t,inner,true);lines(t.sessions,inner);}
  }
  const scroller=el('planner-scroll-box',{class:'wk-scroller','aria-label':'Schedule grid · scrollable'},grid);
  roving(grid,scroller);host.replaceChildren(scroller);
}
