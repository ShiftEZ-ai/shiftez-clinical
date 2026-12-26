/** Month: a calendar of day cards. Each day says who leads each group (or what is wrong there), only what stands out, or
 *  one mark per group, as the view chooses. A day opens its details; a line opens the session it is about. */
import {el,formatDate,formatTime,hoverCard,plural,announce} from './dom.js';
import {overflowMore} from './dom.js';
import {addDays,isWeekend,outsideWords} from './planner_logic.js';
import {drawnPeople,markToday,markWeekend,ownDutyNotice,uncountedNote,weekRowLabel} from './planner_week.js';
import {tag} from './planner_rules.js';
import {clashMark} from './double_booking.js';
import {openMarkerFrom} from './issue_marker.js';
import {dayCard,dayEntries,dressSessions,issuesMark,markAdded,markMore,markGone,openMark,outsideDraft,proposedOn,wishStar,withMenu,markAround} from './schedule_dress.js';
import {dateMarks,dateMarkWords} from './date_sets.js';
import {dutyCode,ITEM_DRAWS,itemParts,itemWords,propertiesOf,shiftPlace,type PropKey} from './schedule_item.js';
import type {ViewProperty} from './generated.js';
import {factsOf,markYou,troubleOn,troublesOn,lockOf,lockWords,waitOf,waitWords,dayNumber,weekdayOf,weekdayName,fixCount,dayCount,dayKeys,type LayoutBoard,type Shown} from './schedule_layout.js';
import type {Row} from './types.js';

export type MonthShow='names'|'diff'|'marks'|'rows';
export interface MonthOptions{/** On paper: every line, none behind "+N more". */whole?:boolean;show:MonthShow;/** The view's own properties. */props?:ViewProperty[]|null;cells:'names'|'codes'|'counts';
  /** The days before and after that fill the first and last week, and their sessions as far as the page holds them. */around?:(day:string)=>Row[];
  /** A session's usual times (its duty type's): a line in "What differs" when it runs at others. */usual?:(session:Row)=>{start:string;end:string}|null}
/** Lines a day card shows before "+N more". */
export const MONTH_LINES={compact:4,cosy:9,roomy:14} as const;
/** Which lines stay when a day has more than `limit`: everything with trouble first, then from the top, in the order
 *  they were. One line is kept free for "+N more". */
export function keepLines<T>(lines:readonly T[],limit:number,urgent:(line:T)=>boolean):{shown:T[];hidden:T[]}{
  if(lines.length<=limit)return {shown:[...lines],hidden:[]};
  const room=Math.max(1,limit-1),keep=new Set([...lines.filter(urgent),...lines.filter(l=>!urgent(l))].slice(0,room));
  return {shown:lines.filter(l=>keep.has(l)),hidden:lines.filter(l=>!keep.has(l))};
}
/** The days of whole weeks around `days`, without the weekdays the view leaves out; null is a blank before or after. */
export function monthCells(days:readonly string[],weekStart:number):{heads:string[];cells:(string|null)[]}{
  const order=(d:string)=>(weekdayOf(d)-weekStart+7)%7,seen=new Map<number,string>();
  for(const d of days)if(!seen.has(order(d)))seen.set(order(d),d);
  const columns=[...seen.keys()].sort((a,b)=>a-b),lead=days.length?columns.indexOf(order(days[0])):0;
  const cells:(string|null)[]=[...Array.from({length:Math.max(0,lead)},()=>null),...days];
  while(columns.length&&cells.length%columns.length)cells.push(null);
  return {heads:columns.map(c=>seen.get(c)!),cells};
}
type Line={node:HTMLElement;urgent:boolean};
/** The properties a line of one session can say beside its name; the marks and open places are drawn, not written. */
const WRITTEN=new Set<PropKey>([...ITEM_DRAWS.pill].filter(k=>!['label','lead','overtime','supervisor','open','rule'].includes(k)));

export function monthLayout(host:HTMLElement,b:LayoutBoard,o:MonthOptions):void{
  const facts=factsOf(b),key=b.legend,byDay=facts.byDay(b.sessions),{heads,cells}=monthCells(b.days,b.weekStart),buttons=new Map<string,HTMLElement>(),shows=b.shows||(()=>true);
  const root=el('div',{class:`wl-month ${b.density}`,role:'group','aria-label':'Month'}),props=o.props?.length?propertiesOf(o.props,'pill'):null;
  root.style.setProperty('--cols',String(Math.max(1,heads.length)));
  root.append(el('span',{class:'wl-month-head','aria-hidden':'true'}));
  for(const d of heads)root.append(el('span',{class:'wl-month-head','aria-hidden':'true'},weekdayName(d)));
  const me=String(b.ctx.me.person_id||'');
  const groupsAll=b.groupLabel?b.groups(b.sessions).map(g=>g.shown):[];
  const idleOn=(list:readonly Row[])=>{const on=new Set(b.groups(list).map(g=>g.shown.key));return groupsAll.filter(g=>!on.has(g.key)).map(g=>g.name);};
  /** The reader first, then team leads. */
  const people=(list:readonly Row[])=>{const seen=new Set<string>();
    return list.flatMap(s=>[...drawnPeople(s).shown].sort((x,y)=>Number(String(y.person_id)===me)-Number(String(x.person_id)===me)||Number(!!y.team_lead)-Number(!!x.team_lead))).map(p=>String(p.person_id)).filter(p=>!seen.has(p)&&!!seen.add(p));};
  const times=(s:Row)=>`${formatTime(s.start,b.zone)}–${formatTime(s.end,b.zone)}`;
  interface Said{tip:string;go:()=>void;/** What the line stands for. */sessions:readonly Row[];person?:string;bad?:boolean;cls?:string;/** Kept on the card when it is full. */wanting?:boolean;/** Open places its words do not name, and closed sessions it stands for beside the others. */open?:number;closed?:number;marks?:readonly (HTMLElement|null)[]}
  // A pointer finds every line; the keyboard has one stop per day, then the lines of that day with Tab.
  const line=(shown:Shown|null,words:string,more:string,x:Said):Line=>{
    const locks=lockWords(b,x.sessions),waits=waitWords(b,x.sessions);if(locks)x={...x,tip:`${x.tip} · ${locks}`};if(waits)x={...x,tip:`${x.tip} · ${waits}`,wanting:true};
    const n=el('button',{type:'button',class:`wl-line ${x.bad?'bad':''} ${x.cls||''}`.trim(),tabindex:-1,...(b.hooks?{'data-ctip':words}:{'data-tip':x.tip}),'aria-label':x.tip},
      shown?.icon()?el('span',{class:`wl-ico duty-${shown.hue}`,'aria-hidden':'true'},shown.icon()):null,el('b',{class:'truncate'},words),more?el('span',{class:/^\+/.test(more)?'wl-more':'wl-more truncate'},more):null,...(x.marks||[]),x.closed?el('span',{class:'wl-more'},`${x.closed} closed`):null,x.open&&shows('open')?openMark(b,x.open):null,lockOf(b,x.sessions),waitOf(b,x.sessions));
    n.addEventListener('click',e=>{e.stopPropagation();x.go();});
    dressSessions(b,n,x.sessions,{person:x.person,title:shown?.name});
    // The day says its Could improve once; a view that chose its own properties has them on every line too.
    const issues=b.hooks&&(props||x.sessions.some(s=>facts.of(s).state==='fix'))?issuesMark(b,x.sessions,shown?.name||words,{inside:true,person:x.person}):null;if(issues){n.append(issues);openMarkerFrom(n);}
    // Two places at once: its own small window, where one of the two can be cancelled.
    const clash=b.hooks&&x.sessions.map(s=>clashMark(s,()=>b.hooks!.refresh(),()=>b.hooks!.live?.().shifts.find(y=>y.id===s.id)||s)).find(Boolean);
    return {node:clash?el('div',{class:'wl-with'},n,clash):n,urgent:!!(x.bad||x.wanting)};};
  /** The session to say first: one that must be fixed, else one with an open place. */
  const worst=(list:readonly Row[])=>list.find(s=>facts.of(s).state==='fix')||list.find(s=>{const t=facts.of(s).trouble;return !!t&&(t.kind!=='open'||shows('open'));});
  /** What the view's own properties write on a line of one session, in their order. */
  const written=(s:Row,person='')=>props?itemWords(itemParts(b.ctx,s,person,b.zone,props,{only:WRITTEN})).join(' · '):'';
  const namesLine=(day:string,shown:Shown,live:Row[],who:string[],tip:string,go:()=>void,closed:number,out:number):Line=>{
    const first=who[0],on=live.filter(s=>(s.participants as Row[]).some(p=>String(p.person_id)===first)),p=on.flatMap(s=>s.participants as Row[]).find(x=>String(x.person_id)===first),you=!!me&&first===me;
    const star=p?wishStar(b,p):null,rest=who.length>1?`+${who.length-1}`:'',said=[p?.team_lead?'team lead':'',p?.overtime?'overtime':'',star?.words||''].filter(Boolean);
    // Your own duty says when and where, as it does everywhere else.
    const own=you?on.map(s=>[ownDutyNotice(s,me,!!s.context||b.data.workspace.status==='published'),times(s),shiftPlace(b.ctx,s)].filter(Boolean).join(' · ')).join(', '):'';
    const l=line(shown,first?b.name(first):'No one yet',[own||(live.length===1?written(live[0],first||''):''),rest].filter(Boolean).join(' · '),{tip:[tip,own,...said].filter(Boolean).join(' · '),go,sessions:live,closed,person:live.length===1&&who.length===1?first:undefined,
      marks:[p?.team_lead&&shows('lead')&&(props||live.length===1)?key.tag('lead'):null,p?.overtime&&shows('overtime')?key.tag('ot'):null,star?.mark||null,out?uncountedNote(key,out):null]});
    if(you)markYou(key,l.node.matches('.wl-line')?l.node:l.node.querySelector<HTMLElement>('.wl-line')!);
    return l;};
  /** Everything wrong on these sessions, each named; how many places are open; how many of them are closed. */
  const wrongOn=(list:readonly Row[])=>{const live=list.filter(s=>facts.of(s).state!=='closed'),closed=list.length-live.length,open=live.reduce((n,s)=>n+facts.of(s).open,0);
    return {live,closed,open,said:live.filter(s=>facts.of(s).trouble).map(s=>`${b.duty(s).name} ${times(s)}: ${troublesOn(b,facts.of(s))}`).join('; ')};};
  /** The one line's words: the worst, or all the open places when that is all there is. */
  const leads=(bad:Row,open:number)=>facts.of(bad).trouble!.kind==='open'?`${open} open`:troubleOn(b,facts.of(bad));
  const groupLines=(day:string,list:Row[]):Line[]=>b.groups(list).flatMap(({shown,sessions})=>{
    const {live,closed,open,said:wrongs}=wrongOn(sessions),bad=worst(live),must=!!bad&&facts.of(bad).state==='fix',who=people(live),t=facts.tally(live);
    const ownDuty=!!me&&live.some(s=>(s.participants as Row[]).some(p=>String(p.person_id)===me));
    const ownNotice=[...new Set(live.map(s=>ownDutyNotice(s,me,!!s.context||b.data.workspace.status==='published')).filter(Boolean))].join(' · ');
    const said=bad?wrongs:live.length?who.map(b.fullName).join(', ')||'No one yet':'Closed';
    const tip=[shown.name,said,ownNotice,!ownDuty&&t.need?`${t.have} of ${t.need} places filled`:'',closed&&live.length?`${closed} closed`:''].filter(Boolean).join(' · ');
    const go=()=>bad?b.open('session',String(bad.id),list.map(s=>String(s.id))):live.length===1?b.open('session',String(live[0].id)):b.open('day',day);
    const more=[...live.flatMap(s=>proposed(s,shown))];
    if(!live.length)return [line(shown,'Closed','',{tip,go,cls:'closed',sessions})];
    const wrong:Said={tip,go,sessions:live,bad:must,cls:bad&&!must?'short':'',wanting:!!bad,closed,open:bad&&facts.of(bad).trouble!.kind!=='open'?open:0};
    const out=live.reduce((n,s)=>n+Number(s.uncounted_people||0),0);if(out)wrong.marks=[uncountedNote(key,out)];
    if(o.cells==='counts')return [line(shown,shown.name,t.need?`${t.have}/${t.need}`:String(live.length),wrong),...more];
    if(o.cells==='codes')return [line(shown,[...new Set(live.map(s=>dutyCode(s.type_snapshot)))].join(' '),'',wrong),...more];
    return [bad?line(shown,leads(bad,open),live.length===1?[ownNotice,written(bad)].filter(Boolean).join(' · '):'',wrong):namesLine(day,shown,live,who,tip,go,closed,out),...more];
  });
  /** With an auto-schedule proposal shown: who it adds to a session, and who it takes off. */
  const proposed=(s:Row,shown:Shown):Line[]=>{const {adds,gone}=proposedOn(b,s);if(!adds.length&&!gone.size)return [];
    const say=(words:string,tip:string,mark:(n:HTMLElement)=>void)=>{const l=line(shown,words,'',{tip:`${tip} · ${b.duty(s).name} ${times(s)}`,go:()=>b.open('session',String(s.id)),sessions:[s],wanting:true});mark(l.node.matches('.wl-line')?l.node:l.node.querySelector<HTMLElement>('.wl-line')!);return l;};
    return [...(s.participants as Row[]).filter(p=>gone.has(String(p.id))).map(p=>say(b.name(String(p.person_id)),`${b.fullName(String(p.person_id))}: proposed removal`,n=>markGone(key,n))),
      ...adds.map(id=>say('+ '+b.name(id),`Proposed: ${b.fullName(id)}`,n=>markAdded(key,n)))];};
  const different=(list:Row[]):Line[]=>{
    const group=new Map(b.groups(list).flatMap(g=>g.sessions.map(s=>[s,g.shown] as const))),of=(s:Row)=>group.get(s)||b.duty(s),out:Line[]=[];
    const say=(s:Row,words:string,bad=false,cls='',all=words,open=0)=>out.push(line(of(s),words,of(s).name,{tip:`${of(s).name} · ${b.duty(s).name} ${times(s)} · ${all}`,go:()=>b.open('session',String(s.id)),sessions:[s],bad,cls,open}));
    for(const s of list){const f=facts.of(s),waits=f.old?waitWords(b,1):'';if(f.trouble)say(s,troubleOn(b,f),f.state==='fix',f.state==='fix'?'':'short',troublesOn(b,f),f.trouble.kind==='open'?0:f.open);else if(waits)say(s,waits[0].toUpperCase()+waits.slice(1));}
    for(const s of list){const f=facts.of(s),usual=o.usual?.(s);
      if(f.state==='closed')say(s,'Closed',false,'closed');
      else if(usual&&`${usual.start}–${usual.end}`!==times(s))say(s,times(s));
      out.push(...proposed(s,of(s)));}
    return out;};
  const groupMarks=(day:string,list:Row[])=>el('div',{class:'wl-marks'},...b.groups(list).map(({shown,sessions})=>{
    const bad=worst(sessions),t=facts.tally(sessions),{closed,live,said}=wrongOn(sessions),wrongs=live.reduce((n,s)=>n+facts.of(s).troubles.length,0),tip=`${shown.name} · ${bad?said:t.need?`${t.have} of ${t.need} places filled`:[live.length?plural(live.length,'session'):'',closed?`${closed} closed`:''].filter(Boolean).join(' · ')}${closed&&(bad||t.need)?` · ${closed} closed`:''}${t.old&&waitWords(b,t.old)?' · '+waitWords(b,t.old):''}`;
    const n=el('button',{type:'button',class:`wl-mark duty-${shown.hue}${!bad?'':facts.of(bad).state==='fix'?' bad':' short'}`,tabindex:-1,...(b.hooks?{}:{'data-tip':tip}),'aria-label':tip},shown.icon()||shown.name.slice(0,2),wrongs>1?el('span',{class:'iss-n','aria-hidden':'true'},String(wrongs)):null,waitOf(b,t.old));
    n.addEventListener('click',e=>{e.stopPropagation();if(bad)b.open('session',String(bad.id));else b.open('day',day);});return dressSessions(b,n,sessions,{title:shown.name});}));
  /** The week a row of days is: its number and dates, and a way to open it. */
  const weekHead=(row:(string|null)[])=>{
    const days=row.filter((d):d is string=>!!d);if(!days.length)return el('span',{class:'wl-month-week'});
    const [number,dates]=weekRowLabel(days).split(' · '),list=days.flatMap(d=>byDay.get(d)||[]),idle=list.length?idleOn(list):[],none=list.length||!b.sessions.length?'':b.hooks?.mine||b.hooks?.personOnly?'No duties':'No sessions';
    const tip=[`${number}, ${dates}`,none,idle.length?`${idle.length} without sessions: ${idle.slice(0,6).join(', ')}${idle.length>6?` and ${idle.length-6} more`:''}`:''].filter(Boolean).join(' · ');
    const n=el(o.whole?'span':'button',{...(o.whole?{}:{type:'button','data-tip':tip+' · open the week','aria-label':tip+'. Open the week'}),class:'wl-month-week'},el('b',{},number),el('small',{},dates),none?el('small',{},none):null);
    if(!o.whole)n.addEventListener('click',()=>b.go(days[0],'week'));return n;};
  cells.forEach((day,at)=>{
    if(at%Math.max(1,heads.length)===0)root.append(weekHead(cells.slice(at,at+Math.max(1,heads.length))));
    if(!day){
      // Of the month before or after: said quietly, opens like any other day.
      const out=o.around&&heads.length===7?addDays(b.days[0],at-cells.indexOf(b.days[0])):'';
      if(!out){root.append(el('span',{class:'wl-blank','aria-hidden':'true'}));return;}
      const list=o.around!(out),n=el('button',{type:'button',class:'wl-day wl-out',tabindex:-1,'data-day':out,'aria-label':`${formatDate(out,b.zone)}, ${list.length?plural(list.length,'session'):'another month'}`},el('b',{class:'wl-day-no'},dayNumber(out)),...keepLines(list.length?groupLines(out,list):[],MONTH_LINES[b.density],()=>false).shown.map(l=>{const line=el('span',{class:'wl-line'},...[...(l.node.matches('.wl-line')?l.node:l.node.querySelector('.wl-line')!).childNodes].filter(x=>!(x instanceof Element&&x.matches('.pchip-more,.iss-mark'))));return line;}));
      n.addEventListener('click',()=>b.go(out,'month'));root.append(n);return;}
    const list=byDay.get(day)||[],t=facts.tally(list),fix=facts.toFix(list),marks=b.data.date_set_markers?.[day],away=b.heads.away?b.away?.(day)||0:0,wish=b.heads.wish?b.wishes?.(day)||0:0,outside=outsideDraft(b,day);
    const words=[formatDate(day,b.zone),day===b.today?'today':'',outsideWords(b.data,day),marks?.length?dateMarkWords(marks):'',list.length?plural(list.length,'session'):'nothing planned',t.need?`${t.have} of ${t.need} places filled`:'',fix?`${fix} to fix`:'',waitWords(b,t.old),away?`${away} away`:'',wish?plural(wish,'staff wish','staff wishes'):''].filter(Boolean).join(', ');
    const head=el('button',{type:'button',class:'wl-day-head','data-day':day,'data-details':'day:'+day,'aria-label':words,...(day===b.today?{'aria-current':'date'}:{})},
      el('b',{class:'wl-day-no'},dayNumber(day)),b.heads.trouble&&!b.hooks?fixCount(key,fix,true):null,waitOf(b,t.old),el('span',{class:'grow'}),dayCount(key,'away',away),dayCount(key,'wish',wish));
    buttons.set(day,head);
    const card=el('div',{class:`wl-day${isWeekend(day)&&b.shadeWeekends?' weekend':''}${fix?' bad':''}${day===b.today?' today':''}`},el('div',{class:'wl-day-top'},head,b.heads.trouble?issuesMark(b,list,formatDate(day,b.zone),{words:true}):null),dateMarks(marks));
    if(b.hooks){
      if(!outside)tag(head,{kind:'day',day,days:[day],label:formatDate(day,b.zone),shifts:list.map(s=>String(s.id))},{own:true});
      hoverCard(head,()=>dayCard(b,day,list,{away,idle:idleOn(list)}),400);
      const entries=()=>dayEntries(b,day,list),label='Actions for '+formatDate(day,b.zone);
      withMenu(b,head,label,entries);
      card.addEventListener('contextmenu',e=>{if(!b.hooks!.menu)return;e.preventDefault();head.dispatchEvent(new MouseEvent('contextmenu',{cancelable:true}));});
    }
    markAround(b,card,day);
    if(isWeekend(day)&&b.shadeWeekends)markWeekend(key,card);
    if(day===b.today)markToday(key,card);
    if(o.show==='marks')card.append(groupMarks(day,list));
    else{
      const {shown,hidden}=keepLines(o.show==='diff'?different(list):groupLines(day,list),o.whole?Infinity:MONTH_LINES[b.density],l=>l.urgent);
      card.append(...shown.map(l=>l.node));
      if(hidden.length){const more=overflowMore(hidden.length,['line','lines'],{of:`on ${formatDate(day,b.zone)}`,action:'open the day',cls:'wl-line wl-rest',as:'button'});
        more.dataset.session=[...new Set(hidden.flatMap(l=>((l.node.matches('.wl-line')?l.node:l.node.querySelector<HTMLElement>('.wl-line')!).dataset.session||'').split(' ')))].join(' ');
        const rest=more.dataset.session.split(' ');markMore(b,more,list.filter(s=>rest.includes(String(s.id))),formatDate(day,b.zone));
        more.tabIndex=-1;more.addEventListener('click',e=>{e.stopPropagation();b.open('day',day,b.days);});card.append(more);}
    }
    if(b.heads.count&&t.need)card.append(el('small',{class:'wl-fill'+(t.short?' short':''),'aria-hidden':'true'},`${t.have}/${t.need}`));
    // The whole card is the pointer's target; its button is the one a keyboard and a screen reader meet.
    card.addEventListener('click',()=>b.open('day',day,b.days));
    head.addEventListener('click',e=>{e.stopPropagation();b.open('day',day,b.days);});
    head.addEventListener('dblclick',()=>b.go(day,'week'));
    root.append(card);
  });
  dayKeys(root,buttons,b.weekStart,b.days.includes(b.today)?b.today:b.days[0],day=>{announce(formatDate(day,b.zone));b.go(day,'month');});
  // Tab goes on from the day in focus to its own lines, and past them to what follows the month.
  let near:HTMLElement|null=null;
  root.addEventListener('focusin',e=>{const card=(e.target as HTMLElement).closest<HTMLElement>('.wl-day:not(.wl-out)');if(!card||card===near)return;
    for(const [c,at] of [[near,-1],[card,0]] as const)for(const n of c?.querySelectorAll<HTMLElement>('.wl-line,.wl-mark,.iss-mark:is(button),.clash-mark')||[])n.tabIndex=at;near=card;});
  for(const n of root.querySelectorAll<HTMLElement>('.wl-day :is(button.iss-mark,.clash-mark)'))n.tabIndex=-1;
  host.replaceChildren(root);
}
