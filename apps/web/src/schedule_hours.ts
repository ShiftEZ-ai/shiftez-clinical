/** Day by the hour: who is on duty at each time, and every session as a bar as long as it lasts, in rows by the view's
 *  group. Sessions at the same time take lanes of their own, so nothing covers anything. */
import {el,badge,formatDate,formatTime,hoverCard,plural,toLocal,svg,untilLeft,LEGEND_ORDER} from './dom.js';
import {serverNow} from './api.js';
import {addDays,isClosed} from './planner_logic.js';
import {ownDutyNotice,markToday,roving,weekView} from './planner_week.js';
import {dateMarks} from './date_sets.js';
import {draftDifferences,onDuty} from './schedule_facts.js';
import {dressSessions,issuesMark,sessionEntries,withMenu} from './schedule_dress.js';
import {sessionPeople} from './schedule_people.js';
import {factsOf,headed,planned,troublesOn,lockOf,lockWords,waitOf,waitWords,fixCount,dayHead,nameDayHead,dayKeys,type DayNumbers,type LayoutBoard} from './schedule_layout.js';
import {ITEM_DRAWS,itemNodes,itemParts,propertiesOf,type PropKey} from './schedule_item.js';
import type {ViewProperty} from './generated.js';
import type {Row} from './types.js';

const DAWN=6*60,NIGHT=22*60,DAY=24*60;
export interface HourAxis{from:number;to:number;/** Where a minute of the day falls, in per cent. */at:(minute:number)=>number;ticks:number[]}
/** The hours drawn. Without hours of its own (`window`) the axis fits the sessions, an hour either side. Late evening to
 *  morning is drawn shorter, so the working day keeps the room its names need; every bar still starts and ends on the
 *  hours above it. A day of mostly night work keeps one scale throughout. */
export function hourAxis(spans:readonly (readonly [number,number])[],window?:{start:string;end:string}|null,/** Length of a quiet hour beside a working one. */quietHour=0.35):HourAxis{
  const minute=(t:string)=>Number(t.slice(0,2))*60+Number(t.slice(3,5));
  let from=window?minute(window.start):spans.length?Math.max(0,Math.floor(Math.min(...spans.map(s=>Math.max(0,s[0])))/60)*60-60):7*60;
  let to=window?minute(window.end):spans.length?Math.min(2*DAY,Math.ceil(Math.max(...spans.map(s=>Math.min(2*DAY,s[1])))/60)*60+60):from+12*60;
  if(window){if(to<=from)to+=DAY;}  // the view's own hours are kept as they are, past midnight too
  else{if(from%120)from-=60;if(to-from<360)to=from+360;}
  const nights=spans.filter(([a,b])=>Math.max(0,Math.min(b,DAWN)-a)+Math.max(0,b-Math.max(a,NIGHT))>(b-a)/2).length;
  const quiet=!window&&nights*2<=spans.length&&from<NIGHT-360,late=quiet&&to>NIGHT+120?quietHour:1,early=quiet&&from<DAWN-120?quietHour:1;
  const length=(m:number)=>(Math.min(m,DAWN)-Math.min(from,DAWN))*early+Math.max(0,Math.min(m,NIGHT)-Math.max(from,DAWN))+Math.max(0,m-NIGHT)*late;
  const total=length(to),ticks:number[]=[],step=to-from<=8*60?60:120;
  for(let t=from;t<=to;t+=t>=NIGHT&&late<1?quietHour<0.3?480:240:t<DAWN&&early<1?DAWN-t+(quietHour<0.3?120:0):step)ticks.push(t);
  return {from,to,ticks,at:m=>length(Math.max(from,Math.min(to,m)))/total*100};
}
/** Sessions packed into as few lanes as they need: each takes the first lane free by its start. */
export function packLanes<T extends {from:number;to:number}>(items:readonly T[]):T[][]{
  const lanes:T[][]=[];
  for(const x of [...items].sort((a,b)=>a.from-b.from||b.to-a.to)){const free=lanes.find(l=>l.at(-1)!.to<=x.from);if(free)free.push(x);else lanes.push([x]);}
  return lanes;
}
export const hourWords=(m:number)=>`${String(Math.floor((m%DAY)/60)).padStart(2,'0')}:${String(m%60).padStart(2,'0')}`;

export interface HoursOptions{window?:{start:string;end:string}|null;/** The week around a single day: press one to go there. */week?:readonly string[];numbers?:(day:string)=>DayNumbers|null;/** When `numbers` knows the other days: they are filled in then. */later?:Promise<unknown>;
  /** A session's time and people, as the view shows them. */show?:{time:boolean;people:boolean};/** The view's own card properties, in their order; unset, the bar says its time and people. */props?:ViewProperty[]|null;/** For paper: nothing to press, no Now line. */still?:boolean;}

/** Returns how many sessions differ from what is published, where both are drawn. */
export function hoursLayout(host:HTMLElement,b:LayoutBoard,o:HoursOptions={}):{changes:number}{
  const props=o.props?.length?propertiesOf(o.props,'bar'):null,on=(k:PropKey)=>!props||props.some(p=>p.key===k&&p.on),words=new Set<PropKey>([...ITEM_DRAWS.bar].filter(k=>!['label','supervisor','lead','people','time'].includes(k)));
  const written=props?.filter(p=>p.on&&(p.key==='time'||p.key==='people'||words.has(p.key))).map(p=>p.key),timeFirst=!written||written[0]==='time'||!written.includes('time');
  const facts=factsOf(b),key=b.legend,show=o.show||{time:on('time'),people:on('people')},root=el('div',{class:'wl-hours '+b.density});
  const minutes=(iso:string,day:string)=>{const l=toLocal(iso,b.zone),d=l.slice(0,10);return (d<day?-DAY:d>day?DAY:0)+Number(l.slice(11,13))*60+Number(l.slice(14,16));};
  if(o.week&&b.days.length===1){
    const buttons=new Map<string,HTMLElement>(),strip=el('div',{class:'wl-week',role:'group','aria-label':'Days of the week'});
    for(const day of o.week){const n=o.numbers?.(day)||null,on=day===b.days[0];
      const btn=el('button',{type:'button',class:'wl-dh'+(on?' on':''),'data-day':day,...(on?{'aria-current':'true'}:{})},...dayHead(b,day,n));nameDayHead(b,btn,day,n);
      if(day===b.today)markToday(key,btn);
      if(!on)void o.later?.then(()=>{const read=o.numbers?.(day)||null;if(!read)return;btn.replaceChildren(...dayHead(b,day,read));nameDayHead(b,btn,day,read);});
      btn.addEventListener('click',()=>{if(on)b.open('day',day,o.week);else b.go(day,'day');});buttons.set(day,btn);strip.append(btn);}
    dayKeys(strip,buttons,b.weekStart,b.days[0],day=>b.go(day,'day'));root.append(strip);
  }
  // With the published rota under the draft: what the draft adds or changes is said on its own bar.
  const under=b.sessions.filter(s=>s.context),differ=under.length?draftDifferences(b.sessions.filter(s=>!s.context),under):null;
  const spansOf=(day:string)=>b.sessions.map(s=>({s,from:minutes(s.start,day),to:minutes(s.end,day)})).filter(x=>x.to>0&&x.from<DAY&&(x.from>=0||b.days.length===1));
  const all=b.days.flatMap(spansOf),axis=hourAxis(all.map(x=>[x.from,x.to] as const),o.window,o.still?0.15:undefined);
  // A night that began the day before is that day's.
  weekView.outside=o.window?[...new Set(all.filter(x=>!x.s.context&&x.from>=0&&!(x.to>axis.from&&x.from<axis.to)).map(x=>String(x.s.id)))]:null;
  const lines=()=>axis.ticks.slice(1).map(t=>{const n=el('i',{class:'wl-tick','aria-hidden':'true'});n.style.setProperty('left',axis.at(t)+'%');return n;});
  const scroll=el('div',{class:'wl-hours-scroll'}),grid=el('div',{class:'wl-hours-body',role:'grid','aria-label':`Sessions by the hour, ${b.days.map(d=>formatDate(d,b.zone)).join(', ')}`});
  const nows:{line:HTMLElement;day:string}[]=[];
  const track=(day:string,...kids:(Node|null)[])=>{const t=el('div',{class:'wl-track',role:'gridcell'},...lines(),...kids);
    if(!o.still){const line=el('span',{class:'wl-now','aria-hidden':'true'});line.hidden=true;t.append(line);nows.push({line,day});}return t;};
  for(const day of b.days){
    const spans=spansOf(day).filter(x=>x.to>axis.from&&x.from<axis.to),live=spans.filter(x=>!x.s.context&&!isClosed(x.s));
    grid.append(el('div',{class:'wl-hr wl-axis',role:'row'},el('div',{class:'wl-rh',role:'columnheader'},b.days.length>1?el('b',{},formatDate(day,b.zone)):b.groupLabel||'Sessions',dateMarks(b.data.date_set_markers?.[day])),
      el('div',{class:'wl-ticks',role:'columnheader','aria-label':`${hourWords(axis.from)} to ${hourWords(axis.to)}`},...axis.ticks.map((t,i)=>{const n=el('span',{'aria-hidden':'true',class:i?i===axis.ticks.length-1&&axis.at(t)>97?'end':'':'first'},hourWords(t));n.style.setProperty('left',axis.at(t)+'%');return n;}))));
    if(live.some(x=>facts.of(x.s).known)){
      const steps=onDuty(live.map(x=>{const f=facts.of(x.s);return {from:x.from,to:x.to,have:f.known?f.have:0,need:f.need,open:f.open};}),axis.from,axis.to),top=Math.max(1,...steps.flatMap(s=>[s.have,s.need]));
      const y=(n:number)=>38-n/top*32,path=(k:'have'|'need')=>steps.map((s,i)=>`${i?'L':'M'}${(axis.at(s.from)*10).toFixed(1)} ${y(s[k]).toFixed(1)}L${(axis.at(s.to)*10).toFixed(1)} ${y(s[k]).toFixed(1)}`).join('');
      const short:{from:number;to:number;n:number}[]=[];for(const s of steps)if(s.short){const l=short.at(-1);if(l&&l.to===s.from){l.to=s.to;l.n=Math.max(l.n,s.short);}else short.push({from:s.from,to:s.to,n:s.short});}
      const chart=svg('svg',{viewBox:'0 0 1000 40',preserveAspectRatio:'none','aria-hidden':'true',class:'wl-duty'},...short.map(x=>svg('rect',{x:axis.at(x.from)*10,width:(axis.at(x.to)-axis.at(x.from))*10,y:0,height:40,class:'short'})),
        svg('path',{d:path('have')+'L1000 38L0 38Z',class:'have'}),svg('path',{d:path('need'),class:'need'}));
      const peak=steps.reduce((a,s)=>s.have>a.have?s:a,steps[0]),words=`Most on duty ${peak.have} at ${hourWords(peak.from)}. `+(short.length?short.map(x=>`${x.n} short ${hourWords(x.from)} to ${hourWords(x.to)}`).join(', '):'Never short');
      const row=track(day,el('span',{class:'sr-only'},words),...short.map(x=>{const n=el('em',{class:'wl-short','aria-hidden':'true'},`${x.n} short`);n.style.setProperty('left',axis.at(x.from)+'%');return n;}));
      row.prepend(chart);row.classList.add('wl-duty-row');
      key.mark(chart,'duty-need',el('span',{class:'wl-need-key','aria-hidden':'true'}),'Places needed',LEGEND_ORDER.state+0.6);
      hoverCard(row,()=>[el('strong',{},'On duty'),...steps.filter(s=>s.have||s.need).map(s=>el('p',{class:s.short?'err':''},`${hourWords(s.from)}–${hourWords(s.to)} · ${s.have} of ${s.need}${s.short?` · ${s.short} short`:''}`))]);
      grid.append(el('div',{class:'wl-hr',role:'row'},el('div',{class:'wl-rh',role:'rowheader'},el('b',{},'On duty')),row));
    }
    const at=new Map(spans.map(x=>[x.s,x]));
    for(const {shown,sessions} of b.groups(spans.map(x=>x.s))){
      const lanes=packLanes(sessions.map(s=>at.get(s)!)),own=planned(b,sessions),fix=facts.toFix(own),count=own.length;
      const bars=lanes.map(lane=>el('div',{class:'wl-lane'},...lane.map(({s,from,to},n)=>{
        const f=facts.of(s),type=b.duty(s),times=`${formatTime(s.start,b.zone)}–${formatTime(s.end,b.zone)}`,published=!!s.context,d=published?undefined:differ?.get(String(s.id));
        const change=d?d.only==='this'?'New':'Changed':'',notice=ownDutyNotice(s,b.ctx.me.person_id,published||b.data.workspace.status==='published');
        const said=[published?'Published':'',type.name,times,shown.name,f.state==='closed'?'closed':troublesOn(b,f),lockWords(b,[s]),published?'':waitWords(b,[s]),change.toLowerCase(),notice].filter(Boolean).join(', ');
        const wide=axis.at(to)-axis.at(from),free=axis.at(lane[n+1]?.from??axis.to)-axis.at(from),spill=wide<6&&free>wide+4&&!o.still,head=el(o.still?'span':'button',{...(o.still?{}:{type:'button','aria-label':said,'data-details':'session:'+s.id}),class:'wl-bar-open'},
          type.icon()?el('span',{class:'wl-ico','aria-hidden':'true'},type.icon()):null,show.time&&timeFirst&&(o.still||wide>11)?el('time',{},el('span',{},formatTime(s.start,b.zone)),el('span',{},formatTime(s.end,b.zone))):null);
        head.addEventListener('click',()=>b.open('session',String(s.id),sessions.map(x=>String(x.id))));
        // What the bar says, in the view's order: its people where the view has them among the rest.
        const names=()=>show.people&&f.state!=='closed'?sessionPeople(b,s,{still:o.still,narrow:!o.still&&wide<9&&!spill}):[],parts=props?itemParts(b.ctx,s,'',b.zone,props,{only:new Set([...words,...(timeFirst?[]:['time' as const])])}):[];
        const content=written?written.flatMap(k=>k==='people'?names():itemNodes(parts.filter(p=>p.key===k),key,()=>'wl-bar-word truncate')):names(),issues=published||o.still?null:issuesMark(b,[s],type.name);
        const bar=el('div',{class:`wl-session duty-${b.tint(s)} ${f.state==='closed'?'closed':f.state==='fix'&&!published?'bad':''} ${published?'under':''}${spill?' spill':''}`.trim(),'data-session':String(s.id)},head,
          el('div',{class:'wl-bar-people'},notice?el('strong',{},notice):null,issues,lockOf(b,[s]),published?null:waitOf(b,[s]),f.state==='closed'?el('span',{class:'wl-closed'},'Closed'):null,...content,change?key.mark(badge(change,'info'),'diff',badge('Changed','info'),'Differs from published',LEGEND_ORDER.layer):null));
        bar.style.setProperty('--at',axis.at(from).toFixed(2)+'%');bar.style.setProperty('--long',Math.max(1.5,wide).toFixed(2)+'%');if(spill)bar.style.setProperty('--room',(free/Math.max(1.5,wide)*100-8).toFixed(0)+'%');  // what does not fit runs on into free time
        key.mark(bar,'c:'+type.key,el('span',{class:`wl-ico duty-${type.hue}`,'aria-hidden':'true'},type.icon()||''),type.name,LEGEND_ORDER.colour);
        if(under.length&&!published)key.mark(bar,'draft',el('span',{class:'wl-session key','aria-hidden':'true'}),'Draft',LEGEND_ORDER.layer);
        if(published)key.mark(bar,'under',el('span',{class:'wl-session under key','aria-hidden':'true'}),'Published',LEGEND_ORDER.layer);
        hoverCard(bar,()=>[el('div',{class:'hc-head'},el('div',{},el('strong',{},type.name),el('small',{},`${times} · ${shown.name}`))),...(f.trouble?[el('p',{},troublesOn(b,f))]:[]),
          el('ul',{class:'hc-people'},...(s.participants as Row[]).map(p=>el('li',{},[b.fullName(String(p.person_id)),p.team_lead?'team lead':'',p.supervisor_person_id?`with ${b.fullName(String(p.supervisor_person_id))}`:'',p.overtime?'overtime':'',f.away.has(String(p.person_id))?'away':''].filter(Boolean).join(' · ')))),
          el('p',{},f.need?`${f.have} of ${f.need} places filled`:plural((s.participants as Row[]).length,'person','people'))]);
        if(!published&&!o.still){dressSessions(b,bar,[s],{menu:false});withMenu(b,head,'Actions for '+type.name,()=>sessionEntries(b,[s]));}
        return bar;})));
      grid.append(el('div',{class:'wl-hr',role:'row'},el('div',{class:'wl-rh',role:'rowheader'},shown.icon()?el('span',{class:`wl-ico duty-${shown.hue}`,'aria-hidden':'true'},shown.icon()):null,headed(b,shown,el('b',{class:'clamp-2 wl-rh-name'},shown.name)),waitOf(b,own),fix?fixCount(key,fix):el('small',{class:'wl-rh-n','aria-label':plural(count,'session')},String(count))),track(day,el('div',{class:'wl-lanes'},...bars))));
    }
  }
  scroll.append(grid);root.append(scroll);host.replaceChildren(root);if(!o.still)roving(grid,scroll);
  // The Now line moves each minute while the view is open.
  const place=()=>{const now=toLocal(new Date(serverNow()).toISOString(),b.zone),m=Number(now.slice(11,13))*60+Number(now.slice(14,16));
    for(const {line,day} of nows){const x=now.slice(0,10)===day?m:now.slice(0,10)===addDays(day,1)?m+DAY:-1;line.hidden=x<axis.from||x>axis.to;
      if(!line.hidden){line.style.setProperty('left',axis.at(x)+'%');key.mark(line,'now',el('span',{class:'wl-now key','aria-hidden':'true'}),'Now',LEGEND_ORDER.day);}}};
  if(nows.length){place();const timer=window.setInterval(place,60_000);untilLeft(root,()=>window.clearInterval(timer));}
  return {changes:differ?b.sessions.filter(s=>!s.context&&differ.has(String(s.id))).length:0};
}
