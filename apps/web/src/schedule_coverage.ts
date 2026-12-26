/** Coverage: places filled of places needed, one row for each duty, time and place inside the view's groups, one column
 *  for each day (or week, weekday …). A cell says what is wrong in words as well as colour, and opens its sessions. */
import {el,button,nameByShown,withIcon,formatDate,formatTime,hoverCard,plural,popover,LEGEND_ORDER} from './dom.js';
import {columnSizing} from './table_menu.js';
import {wbIcon} from './wb_icons.js';
import {ABSENT_WORD,coverageRowsOf,coverageProjection,isWeekend,usualAbsenceWords,waitSays} from './planner_logic.js';
import {markToday,markWeekend,uncountedNote} from './planner_week.js';
import {dayCard,dayEntries,dressSessions,markAround,sessionsCard,withMenu} from './schedule_dress.js';
import {dateMarks} from './date_sets.js';
import {factsOf,headed,troublesOn,lockOf,lockWords,waitOf,waitWords,fixCount,dayHead,dayHeadWords,nameDayHead,dayNumbers,weekdayName,type LayoutBoard,type Shown} from './schedule_layout.js';
import type {SessionFacts} from './schedule_facts.js';
import type {Row} from './types.js';

export interface CoverColumn{key:string;/** A day column draws the day's own head. */day?:string;/** The person it is, when it is one. */person?:string;head:string;sub?:string;label:string}
export interface CoverageOptions{columns:readonly CoverColumn[];/** On paper: no widths to drag. */still?:boolean;/** The column a session is in ('' is none shown). */columnOf:(session:Row)=>string;
  /** Closed groups, and what a press on a group does. */shut?:(group:string)=>boolean;toggle?:(group:string)=>void;place:(session:Row)=>string;totals?:boolean;/** The view's own rows; unset, each duty at its time and place. */lines?:(sessions:readonly Row[])=>CoverLine[]}
export type CoverTone='bad'|'short'|'over'|'ok'|'unchecked'|'closed'|'published';
export interface CoverSum{tone:CoverTone;have:number;need:number;open:number;/** Sessions changed since their check. */old:number;/** Published sessions beside the draft's, which its numbers leave out. */beside?:number;/** What the numbers alone would not say, the worst first (troublesOf's order) and nothing left out. */words:readonly string[]}
const openWord=(n:number)=>`${n} open`;
/** Said once, by the day and the key; a cell's name has it, the cell itself does not write it. */
const READ_ONLY='published, read-only';
/** Somebody away or in two places: known without a check, so said of published sessions too. */
const peopleWords=(all:readonly SessionFacts[])=>{const kinds=all.flatMap(f=>f.troubles.map(x=>x.kind)),away=kinds.filter(k=>k==='away').length;
  return [away?`${away} away`:'',kinds.includes('clash')?'Double-booked':''].filter(Boolean);};
const ofDraft=(sessions:readonly Row[])=>sessions.filter(s=>!s.context);
/** One cell: its sessions added up. An open place on one session is never hidden by extra people on another. */
export function coverSum(b:Pick<LayoutBoard,'data'|'zone'>,given:readonly Row[]):CoverSum{
  // Around a draft: who is on the published sessions, which the draft's check does not judge and its sums never take in.
  const sessions=ofDraft(given);
  if(!sessions.length&&given.length){const f=factsOf(b),on=given.map(s=>f.of(s)).filter(x=>x.state!=='closed');
    return {have:on.reduce((n,x)=>n+x.have,0),need:0,open:0,old:0,tone:on.length?'published':'closed',words:on.length?[...peopleWords(on),READ_ONLY]:['Closed']};}
  const facts=factsOf(b),live=sessions.filter(s=>facts.of(s).state!=='closed'),all=live.map(s=>facts.of(s)),t=facts.tally(live);
  const open=all.reduce((n,f)=>n+f.open,0),must=all.filter(f=>f.state==='fix'),known=all.some(f=>f.known);
  const said:string[]=live.flatMap((s,i)=>coverageProjection(coverageRowsOf(b.data.workspace,s.id),[...all[i].must,...all[i].could] as unknown as Row[]).labels);
  const troubles=all.flatMap(f=>f.troubles),role=said.includes('Mandatory qualification gap')||troubles.some(x=>x.kind==='lead'||x.kind==='supervisor');
  // A broken rule of another kind than the gap the cell names already.
  const other=troubles.some(x=>x.kind==='rule'&&!x.gap);
  const words=[...peopleWords(all),role?'Role gap':'',open?openWord(open):'',other?'To fix':'',said.includes('Advisory gap')?'Advisory gap':''].filter(Boolean);
  // People on a session whose places are not known now would fill another's: they count only when nothing is known.
  const base={have:all.reduce((n,f)=>n+(f.known||!known?f.have:0),0),need:t.need,open,old:t.old,beside:given.length-sessions.length};
  if(!live.length)return {...base,tone:'closed',words:['Closed']};
  if(must.length)return {...base,tone:'bad',words:words.length?words:['To fix']};
  if(words.length)return {...base,tone:'short',words};
  if(t.old)return {...base,tone:'unchecked',words:[waitSays(b.data.workspace,t.old)]};
  if(!known||all.some(f=>f.state==='unchecked'))return {...base,tone:'unchecked',words:['Not checked']};
  return {...base,tone:t.need&&t.have>t.need?'over':'ok',words:[]};
}
export type CoverLine={key:string;duty:Shown;time:string;start:number;place:string;sessions:Row[]};
/** A group's rows: each duty at each time and place, by start. */
export function coverLines(b:Pick<LayoutBoard,'duty'|'zone'>,sessions:readonly Row[],place:(s:Row)=>string):CoverLine[]{
  const lines=new Map<string,CoverLine>();
  for(const s of sessions){
    const duty=b.duty(s),time=`${formatTime(s.start,b.zone)}–${formatTime(s.end,b.zone)}`,where=place(s),key=[duty.key,time,where].join('|');
    const line=lines.get(key);if(line)line.sessions.push(s);else lines.set(key,{key,duty,time,start:Number(time.slice(0,2))*60+Number(time.slice(3,5)),place:where,sessions:[s]});
  }
  return [...lines.values()].sort((x,y)=>x.start-y.start||x.duty.name.localeCompare(y.duty.name)||x.place.localeCompare(y.place));
}
const LOOK:Record<CoverTone,[string,number]>={bad:['Session to fix',0],short:['Open place or gap',0.1],over:['More than needed',0.2],ok:['Filled',0.3],unchecked:['Not checked yet',0.4],closed:['Closed',0.5],published:['Published, read-only',0.6]};

export function coverageLayout(host:HTMLElement,b:LayoutBoard,o:CoverageOptions):void{
  const facts=factsOf(b),key=b.legend,shown=b.sessions,inColumn=new Map<string,Row[]>();
  for(const s of shown){const k=o.columnOf(s),l=inColumn.get(k);if(l)l.push(s);else inColumn.set(k,[s]);}
  const weak=(c:CoverColumn)=>!!c.day&&b.shadeWeekends&&isWeekend(c.day);
  const table=el('table',{class:'wl-cover '+b.density}),groups=b.groups(shown);table.style.setProperty('--cols',String(o.columns.length));
  const words=(c:CoverSum)=>[c.need?`${c.have} of ${c.need} places filled`:plural(c.have,'person','people'),...c.words.map(w=>w===openWord(c.open)?plural(c.open,'open place'):w),c.old&&c.tone!=='unchecked'?waitWords(b,c.old):'',c.beside?`${plural(c.beside,'published session')} not counted`:''].filter(Boolean).join(', ');
  const list=(anchor:HTMLElement,sessions:Row[],title:string)=>popover(anchor,(panel,close)=>{
    panel.append(el('strong',{class:'wl-pop-title'},title),...sessions.map(s=>{
      const f=facts.of(s),row=el('button',{type:'button',class:'wl-pop-row'},el('b',{},`${formatTime(s.start,b.zone)}–${formatTime(s.end,b.zone)}`),el('span',{class:'grow'},(s.participants as Row[]).map(p=>b.name(String(p.person_id))).join(', ')||'No one yet'),f.trouble?el('span',{class:f.state==='fix'?'err':'warn'},troublesOn(b,f)):null,lockOf(b,[s]),waitOf(b,[s]));
      row.addEventListener('click',()=>{close();b.open('session',String(s.id),sessions.map(x=>String(x.id)));});
      return el('div',{class:'wl-pop-line'},row,f.open&&b.fill?withIcon(button('Fill',()=>{close();b.fill!(s);},'secondary small',{'aria-label':`Fill ${plural(f.open,'open place')}, ${formatTime(s.start,b.zone)}`}),'plus'):null);}));
  },{label:title,placement:'below'});
  const number=(c:CoverSum)=>c.need?`${c.have}/${c.need}`:String(c.have);
  // A running auto-schedule counts these up as it fills places.
  const counted=<E extends HTMLElement>(n:E,c:CoverSum,sessions:readonly Row[])=>{if(c.need){n.dataset.have=String(c.have);n.dataset.need=String(c.need);n.dataset.sessions=sessions.map(s=>s.id).join(' ');}return n;};
  const cell=(sessions:Row[]|undefined,c:CoverColumn,row:string)=>{
    const td=el('td',{class:weak(c)?'weekend':''});if(weak(c))markWeekend(key,td);if(c.day)markAround(b,td,c.day);
    if(!sessions?.length){td.append(el('span',{class:'sr-only'},'No session'));return td;}
    const sum=coverSum(b,sessions),title=`${row}, ${c.label}`,away=[...new Set(sessions.map(usualAbsenceWords).filter(Boolean))];
    const written=['closed','unchecked'].includes(sum.tone)?[]:sum.words.filter(w=>w!==READ_ONLY);
    const btn=el('button',{type:'button',class:'wl-cell '+sum.tone,'data-session':sessions.map(s=>s.id).join(' '),'data-person':sessions.flatMap(s=>(s.participants as Row[]).map(p=>p.person_id)).join(' ')},
      sum.tone==='bad'?wbIcon('triangle-alert',12):sum.tone==='short'?wbIcon('circle-alert',12):null,sum.tone==='closed'?el('span',{},'Closed'):el('b',{class:'wl-n'},number(sum)),
      written.length?el('small',{class:'wl-cell-word'},written.join(' · ')):null,lockOf(b,sessions),waitOf(b,sum.old));
    counted(nameByShown(btn,[`${title}: ${words(sum)}`,lockWords(b,sessions),...away].filter(Boolean).join(', ')),sum,sessions);
    btn.addEventListener('click',()=>{if(sessions.length===1&&!(b.fill&&facts.of(sessions[0]).open))b.open('session',String(sessions[0].id));else list(btn,sessions,title);});
    hoverCard(btn,()=>[el('strong',{},title),el('p',{},words(sum)),...away.map(w=>el('p',{},w)),...sessions.flatMap(s=>{const f=facts.of(s);return f.trouble?[el('p',{class:f.state==='fix'?'err':''},troublesOn(b,f))]:[];})]);
    if(b.hooks){dressSessions(b,btn,sessions,{title});hoverCard(btn,()=>[...sessionsCard(b,sessions,title),...away.map(w=>el('p',{},w))]);}
    // What is published has its entry in the key from its day (markAround).
    if(sum.tone!=='published')key.mark(btn,'cover:'+sum.tone,el('span',{class:'wl-cell key '+sum.tone,'aria-hidden':'true'}),LOOK[sum.tone][0],LEGEND_ORDER.state+LOOK[sum.tone][1]);
    td.append(btn);
    // Paper has no card to open: who is absent is written, as on every sheet, and how many fill no place.
    if(o.still){const gone=new Set(sessions.flatMap(s=>[...facts.of(s).away])),out=sessions.reduce((n,s)=>n+Number(s.uncounted_people||0),0);
      td.append(...[...gone].map(id=>el('small',{class:'wl-cell-absent'},`${b.name(id)} ${ABSENT_WORD}`)),...out?[uncountedNote(key,out)]:[]);}
    return td;};
  const total=(sessions:readonly Row[]|undefined,label:string,cls='',tag:'td'|'th'='td')=>{
    if(!sessions?.length)return el(tag,{class:cls});
    const sum=coverSum(b,sessions);return counted(el(tag,{class:`wl-sum ${sum.tone==='bad'?'bad':''} ${cls}`.trim()},el('span',{'aria-hidden':'true'},sum.tone==='bad'?wbIcon('triangle-alert',12):null,sum.tone==='closed'?'':el('span',{class:'wl-n'},number(sum)),waitOf(b,sum.old)),el('span',{class:'sr-only'},`${label}: ${words(sum)}`)),sum,sessions);};
  // A dragged width is kept by the heading's first words, so a day has its weekday alone until the grips are on.
  const heads:(()=>void)[]=[];
  table.append(el('thead',{},el('tr',{},el('th',{scope:'col',class:'wl-cover-first'},b.groupLabel||'Duty'),...o.columns.map(c=>{
    const th=el('th',{scope:'col',class:weak(c)?'weekend':''}),mine=inColumn.get(c.key)||[];
    if(c.day){const n=dayNumbers(b,mine),btn=el('button',{type:'button',class:'wl-dh','data-details':'day:'+c.day,'aria-label':dayHeadWords(b,c.day,n)},weekdayName(c.day));
      heads.push(()=>{btn.replaceChildren(...dayHead(b,c.day!,n,{narrow:true}));nameDayHead(b,btn,c.day!,n);});
      markAround(b,th,c.day);btn.addEventListener('click',()=>b.open('day',c.day!,b.days));if(b.hooks){hoverCard(btn,()=>dayCard(b,c.day!,mine),400);withMenu(b,btn,'Actions for '+formatDate(c.day,b.zone),()=>dayEntries(b,c.day!,mine));}if(c.day===b.today)markToday(key,th);th.append(btn);heads.push(()=>{const marks=dateMarks(b.data.date_set_markers?.[c.day!]);if(marks)btn.after(marks);});}
    else th.append(headed(b,c,el('b',{},c.head)),...(c.sub?[el('small',{},' '+c.sub)]:[]));
    return th;}),o.totals?el('th',{scope:'col',class:'wl-cover-total'},'Total'):null)));
  const body=el('tbody',{});
  for(const {shown:g,sessions} of groups){
    const shut=!!o.shut?.(g.key),grouped=groups.length>1||!!b.groupLabel,byColumn=(list:readonly Row[])=>{const m=new Map<string,Row[]>();for(const s of list){const k=o.columnOf(s),l=m.get(k);if(l)l.push(s);else m.set(k,[s]);}return m;};
    if(grouped){
      const sums=byColumn(sessions),name=headed(b,g,el(o.toggle?'button':'span',{class:'wl-cover-group'+(o.toggle?' group-toggle':''),...(o.toggle?{type:'button','aria-expanded':String(!shut)}:{})},o.toggle?wbIcon(shut?'chevron-right':'chevron-down',14):null,
        g.icon()?el('span',{class:'wl-ico duty-'+g.hue,'aria-hidden':'true'},g.icon()):null,el('b',{},g.name),shut?fixCount(key,facts.toFix(sessions)):null,shut?waitOf(b,sessions):null));
      name.addEventListener('click',()=>o.toggle?.(g.key));
      body.append(el('tr',{class:'wl-cover-head'},el('th',{scope:'rowgroup'},name),...o.columns.map(c=>total(sums.get(c.key),`${g.name}, ${c.label}`,weak(c)?'weekend':'')),o.totals?total(ofDraft(sessions),g.name):null));
    }
    if(shut)continue;
    const lines=o.lines?.(sessions)||coverLines(b,sessions,o.place),places=new Map<string,Set<string>>();
    for(const l of lines){const k=l.duty.key+'|'+l.time,set=places.get(k)||new Set();set.add(l.place);places.set(k,set);}
    for(const l of lines){
      const cells=byColumn(l.sessions),where=places.get(l.duty.key+'|'+l.time)!.size>1?l.place:'',name=[l.duty.name,l.time,where].filter(Boolean).join(', ');
      body.append(el('tr',{},el('th',{scope:'row',class:grouped?'in':''},el('span',{class:'wl-cover-name'},l.duty.icon()?el('span',{class:'wl-ico duty-'+l.duty.hue,'aria-hidden':'true'},l.duty.icon()):null,el('span',{},el('b',{},l.duty.name),' ',l.time?el('small',{},l.time):null,where?el('small',{class:'wl-where'},where):null))),
        ...o.columns.map(c=>cell(cells.get(c.key),c,`${g.name&&grouped?g.name+', ':''}${name}`)),o.totals?total(ofDraft(l.sessions),name):null));
    }
  }
  if(o.totals&&groups.length)body.append(el('tr',{class:'wl-cover-all'},el('th',{scope:'row'},'All duties'),...o.columns.map(c=>total(inColumn.get(c.key),c.label,weak(c)?'weekend':'')),total(ofDraft(shown),'All duties')));
  table.append(body);if(!o.still)columnSizing(table,{reorder:false,store:'coverage',names:[b.groupLabel||'Duty',...o.columns.map(c=>c.label)]});heads.forEach(f=>f());host.replaceChildren(el('div',{class:'wl-cover-scroll',tabindex:0,role:'region','aria-label':'Coverage'},table));
}
/** Columns of days, as every view names them. */
export const dayColumns=(b:Pick<LayoutBoard,'days'|'zone'>):CoverColumn[]=>b.days.map(day=>({key:day,day,head:day,label:formatDate(day,b.zone)}));
