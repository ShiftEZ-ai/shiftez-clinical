/** Year: twelve small months, one question at a time: what is still to fix, how full the days are, or how many people
 *  are away. Every month names its rotas and opens; a day opens its details. */
import {el,button,withIcon,emptyLine,formatDate,formatTime,plural,nameByShown,hoverCard,badge,statusLabel,LEGEND_ORDER,announce} from './dom.js';
import {segment} from './view_settings.js';
import {describeDayEntry,openPlacesOf,awayWords,dayTone,type DayEntry} from './schedule.js';
import {couldWords,mustWords} from './fix_list.js';
import {LEVEL_WORDS} from './issue_marker.js';
import {dateMarks,dateMarkWords} from './date_sets.js';
import {fixCount,dayNumber,weekdayOf,dayKeys,type LayoutBoard} from './schedule_layout.js';
import {checkOver,waitingWords} from './planner_logic.js';
import {tag} from './planner_rules.js';
import type {DateSetMarker} from './types.js';

export type YearShow='fix'|'fill'|'away';
export interface YearSource{id:string;kind:string;name:string;status?:string;starts_on:string;ends_on:string;in_force_until?:string|null;checked?:boolean;workspace_id?:string}
/** GET /api/schedule/days, for the year in view. */
export interface YearDays{sources:readonly YearSource[];days:Readonly<Record<string,readonly DayEntry[]>>;date_set_markers?:Record<string,DateSetMarker[]>}
export interface YearOptions{year:number;show:YearShow;setShow:(show:YearShow)=>void;/** The drafts drawn; published rotas always are. */drafts:readonly string[];
  /** Start a rota for a month nobody has planned yet (`YYYY-MM-01`); absent where this reader makes none. */create?:(month:string)=>void;
  /** false: the reader is not shown checks (staff), so only published days are said. */checks?:boolean}
export const YEAR_SHOWS:[YearShow,string][]=[['fix','To fix'],['fill','Filled'],['away','Away']];

/** What one day says for the question asked. `level` 0 (quiet) … 4 (strong); `count` is written on the day. */
/** The entries a day's numbers add up: in the edited draft's own dates that draft alone, never with what it replaces. */
export const counted=(data:YearDays,day:string,list:readonly DayEntry[],edited:string|undefined):readonly DayEntry[]=>{
  const s=edited?data.sources.find(x=>x.id===edited):undefined;return s&&day>=s.starts_on&&day<s.ends_on?list.filter(e=>e.source===edited):list;};
export interface YearDay{tone:'none'|'bad'|'better'|'short'|'ok'|'published'|'unchecked'|'count';level:number;count:number;words:string}
/** `issued`: a published rota is among them. Its numbers are those of the day it was published, and only who is away is
 *  known since: they can say what is wrong, and never that all is well. */
export function yearDay(list:readonly DayEntry[],show:YearShow,away:number,unchecked=false,issued=false):YearDay{
  if(show==='away')return {tone:away?'count':'none',level:Math.min(4,Math.ceil(away/2)),count:away,words:away?`${away} away`:'nobody away'};
  if(!list.length)return {tone:'none',level:0,count:0,words:'not planned'};
  const sum=(f:(e:DayEntry)=>number)=>list.reduce((n,e)=>n+f(e),0),open=sum(openPlacesOf),waits=sum(e=>e.sessions_waiting??0),
    unknown=waits?waitingWords(waits,list.some(e=>!!e.sessions_waiting&&checkOver(e.source))):'not checked yet',also=waits?', '+unknown:'',
    absent=awayWords(sum(e=>e.away?.people??0)),gone=absent&&absent+', ';
  if(show==='fix'){
    // Sessions, as every other layout counts them; an older server says only how many findings there are.
    const n=sum(e=>(e.sessions_to_fix??Math.min(e.sessions,Math.max(e.errors,e.places_open_mandatory??0)))+(e.away?.to_fix??0));
    const errors=sum(e=>e.errors);  // of the day itself, on no session
    return n?{tone:'bad',level:4,count:n,words:`${gone}${n} to fix${also}`}:errors?{tone:'bad',level:4,count:0,words:gone+mustWords(errors)+also}:unchecked?{tone:'unchecked',level:0,count:0,words:unknown}:open?{tone:'better',level:1,count:0,words:plural(open,'open place')}:sum(e=>e.warnings)?{tone:'better',level:1,count:0,words:couldWords(sum(e=>e.warnings))}:issued?{tone:'published',level:0,count:0,words:''}:{tone:'ok',level:1,count:0,words:'nothing to fix'};
  }
  const need=sum(e=>e.places_needed??0),have=sum(e=>e.away?.places_filled??e.places_filled??0);
  if(!need)return {tone:unchecked?'unchecked':issued?'published':'ok',level:0,count:0,words:unchecked?unknown:gone+plural(sum(e=>e.sessions),'session')};
  const words=`${gone}${have} of ${need} places filled${also}`;
  return open||have<need?{tone:'short',level:Math.max(1,Math.min(4,Math.ceil((1-have/need)*4))),count:Math.max(open,need-have),words}:waits?{tone:'unchecked',level:0,count:0,words}:issued?{tone:'published',level:0,count:0,words:absent?words:words+' when published'}:{tone:'ok',level:have>need?3:2,count:0,words};
}
const monthName=(month:string)=>new Intl.DateTimeFormat('en-GB',{month:'long',timeZone:'UTC'}).format(new Date(month+'-15T12:00:00Z'));
export const daysOfMonth=(month:string)=>{const [y,m]=month.split('-').map(Number);return Array.from({length:new Date(Date.UTC(y,m,0)).getUTCDate()},(_,i)=>`${month}-${String(i+1).padStart(2,'0')}`);};
/** The first month from `today` on with nothing planned: where the next rota starts. */
export const nextToPlan=(months:readonly string[],planned:(month:string)=>boolean,today:string)=>months.find(m=>m>=today.slice(0,7)&&!planned(m))||'';

/** The rotas a reader sees on a day: what is published, and the drafts drawn. */
export const dayEntries=(data:YearDays,day:string,drafts:readonly string[])=>(data.days[day]||[]).filter(e=>{const s=data.sources.find(x=>x.id===e.source);return !!s&&(s.kind==='published'||drafts.includes(s.id));});
/** The draft a day opens in: the one being edited when it covers that day, else another draft that does. */
export const draftOn=(data:YearDays,day:string,edited:string|undefined)=>{const on=(data.days[day]||[]).map(e=>e.source).filter(id=>data.sources.find(s=>s.id===id)?.kind==='draft');return edited&&on.includes(edited)?edited:on[0]||'';};
/** One day of the year in the side panel: every rota on it with its state and numbers, and the reader's own duties first. */
export function daySummary(data:YearDays,day:string,o:{drafts:readonly string[];zone:string;checks:boolean;open:(to:'week'|'day')=>void}):Node[]{
  const list=dayEntries(data,day,o.drafts),own=list.flatMap(e=>e.duties||[]),source=(e:DayEntry)=>data.sources.find(s=>s.id===e.source)!;
  const step=(words:string,to:'week'|'day',cls:string)=>button(words,()=>o.open(to),cls);
  return [...([dateMarks(data.date_set_markers?.[day])].filter(Boolean) as Node[]),
    ...(own.length?[el('h3',{},'Your duties'),el('ul',{class:'wl-day-list'},...own.map(d=>el('li',{},el('strong',{},String(d.name)),el('small',{},`${formatTime(d.start,o.zone)}–${formatTime(d.end,o.zone)}`))))]:[]),
    ...(list.length?[el('h3',{},list.length===1?'Rota':'Rotas'),el('ul',{class:'wl-day-list'},...list.map(e=>{const s=source(e),open=openPlacesOf(e);
      return el('li',{},el('strong',{},s.name,' ',badge(s.kind==='draft'?statusLabel(s.status||'draft'):'Published',s.kind==='draft'?'draft':'ok')),
        el('small',{},[plural(e.sessions,e.duties?'duty':'session',e.duties?'duties':'sessions'),...(o.checks?[awayWords(e.away?.people??0),open?plural(open,'open place'):'',e.errors?mustWords(e.errors):'',e.warnings?couldWords(e.warnings):'',s.kind==='draft'&&!s.checked?'Not checked yet':'',e.sessions_waiting?waitingWords(e.sessions_waiting):'']:[])].filter(Boolean).join(' · ')),
        o.checks&&e.issue?el('small',{},e.issue):null);}))]:[emptyLine('Not planned')]),
    el('div',{class:'actions'},step('Open the week','week','secondary'),step('Open the day','day','secondary'))];
}
/** Returns how many days need attention: something to fix, to improve or an open place. */
export function yearLayout(host:HTMLElement,b:LayoutBoard,data:YearDays,o:YearOptions):{attention:number;tools?:HTMLElement}{
  const key=b.legend,sources=new Map(data.sources.map(s=>[s.id,s])),buttons=new Map<string,HTMLElement>();
  const entries=(day:string)=>dayEntries(data,day,o.drafts),numbers=(day:string)=>counted(data,day,entries(day),o.drafts[0]);
  const months=Array.from({length:12},(_,i)=>`${o.year}-${String(i+1).padStart(2,'0')}`),everyDay=months.flatMap(daysOfMonth);
  const show=o.checks===false&&o.show!=='away'?'fill':o.show;
  const narrow=Array.from({length:7},(_,i)=>new Intl.DateTimeFormat('en-GB',{weekday:'narrow',timeZone:'UTC'}).format(new Date(Date.UTC(2024,0,1+(b.weekStart+i)%7))));
  const start=o.create?nextToPlan(months,m=>data.sources.some(s=>s.starts_on<=m+'-31'&&(s.in_force_until||s.ends_on)>m+'-01'),b.today):'';
  const swatch=(cls:string)=>el('span',{class:'wl-yswatch '+cls,'aria-hidden':'true'}),entry=(n:HTMLElement,k:string,cls:string,words:string,order:number)=>key.mark(n,'y:'+k,swatch(cls),words,LEGEND_ORDER.state+order);
  const root=el('div',{class:'wl-year'});
  for(const month of months){
    const days=daysOfMonth(month),fix=days.reduce((n,d)=>n+yearDay(numbers(d),'fix',0).count,0);
    const rotas=data.sources.filter(s=>(s.kind==='published'||s.kind==='draft')&&s.starts_on<=days.at(-1)!&&(s.in_force_until||s.ends_on)>days[0]);
    const open=el('button',{type:'button',class:'wl-ym-name','aria-label':`${monthName(month)}, open the month`},monthName(month));
    open.addEventListener('click',()=>b.go(days.includes(b.today)?b.today:days[0],'month'));
    const drafts=rotas.filter(s=>s.kind==='draft'),begins=drafts.length===1&&drafts[0].starts_on>days[0]?` from ${dayNumber(drafts[0].starts_on)}`:'',state=drafts[0]?badge(statusLabel(drafts[0].status||'draft')+begins,'draft','',{tip:drafts.map(s=>s.name).join(', ')}):null;
    const grid=el('div',{class:'wl-yd',role:'group','aria-label':monthName(month)},...narrow.map(n=>el('small',{'aria-hidden':'true'},n)),
      ...Array.from({length:(weekdayOf(days[0])-b.weekStart+7)%7},()=>el('span',{'aria-hidden':'true'})));
    for(const day of days){
      const list=entries(day),unchecked=list.some(e=>{const s=sources.get(e.source)!;return !!e.sessions_waiting||s.kind==='draft'&&!s.checked;}),marks=data.date_set_markers?.[day];
      const of=numbers(day),x=yearDay(of,show,b.away?.(day)||0,unchecked,of.some(e=>sources.get(e.source)!.kind==='published'));
      const state=list.length>1?'both':list.length&&sources.get(list[0].source)!.kind==='draft'?'draft':'',planned=!list.length?'':state==='both'?'two rotas':state||'published';
      const cell=el('button',{type:'button',class:`wl-yc ${x.tone} l${x.level}${state?' '+state:''}${day===b.today?' today':''}${marks?.length?' marked':''}`,'data-day':day,'data-details':'day:'+day,...(day===b.today?{'aria-current':'date'}:{})},dayNumber(day),x.count&&(x.tone==='bad'||x.tone==='count'&&x.count>4)?el('i',{'aria-hidden':'true'},x.count>99?'99+':String(x.count)):null);
      nameByShown(cell,[formatDate(day,b.zone),day===b.today?'today':'',marks?.length?dateMarkWords(marks):'',planned,x.words].filter(Boolean).join(', '));
      if(x.tone==='bad')entry(cell,'bad','bad','Day with something to fix',0);
      else if(x.tone==='better')entry(cell,'better','better',`${LEVEL_WORDS.could} or open places`,0.05);
      else if(x.tone==='unchecked')entry(cell,'unchecked','unchecked','Not checked yet',0.4);
      else if(x.tone==='published')entry(cell,'published','published','Published',0.25);
      else if(x.tone==='short')entry(cell,'short','short l3','Open places',0.1);
      else if(x.tone==='ok')entry(cell,'ok','ok l2',show==='fill'?'Filled':'Nothing to fix',0.2);
      else if(x.tone==='count')entry(cell,'away','count l3','Few to many away',0.3);
      if(state)key.mark(cell,'s:'+state,swatch(state),state==='both'?'Two rotas on one day':'Draft',LEGEND_ORDER.layer);
      if(day===b.today)key.mark(cell,'today-ring',el('span',{class:'lg-swatch lg-today-ring','aria-hidden':'true'}),'Today',LEGEND_ORDER.day);
      if(marks?.length)key.mark(cell,'date-mark',el('span',{class:'lg-date-mark','aria-hidden':'true'},'7'),'Named date (holiday or date off)',LEGEND_ORDER.day);
      if(list.length||marks?.length)hoverCard(cell,()=>[el('strong',{},formatDate(day,b.zone)),...(marks?.length?[el('p',{},dateMarkWords(marks))]:[]),...list.map(e=>el('p',{},describeDayEntry(e,{checked:false,...sources.get(e.source)!} as Parameters<typeof describeDayEntry>[1])))]);
      // A day of the draft being edited is a place its rules apply to, as in Month.
      if(b.hooks&&list.some(e=>e.source===o.drafts[0]))tag(cell,{kind:'day',day,days:[day],label:formatDate(day,b.zone)},{own:true});
      cell.addEventListener('click',()=>b.open('day',day,everyDay));cell.addEventListener('dblclick',()=>b.go(day,'week'));
      buttons.set(day,cell);grid.append(cell);
    }
    root.append(el('section',{class:'wl-ym'+(b.days.some(d=>d.startsWith(month))&&b.days.length<=31?' on':''),'aria-label':monthName(month)},
      el('div',{class:'wl-ym-head'},open,state,el('span',{class:'grow'}),o.checks===false?null:fixCount(key,fix),month===start?withIcon(button('Rota',()=>o.create!(month+'-01'),'secondary small',{'aria-label':`New rota for ${monthName(month)}`}),'plus'):null),grid));
  }
  dayKeys(root,buttons,b.weekStart,buttons.has(b.today)?b.today:b.days.find(d=>buttons.has(d))||everyDay[0],day=>{announce(day.slice(0,4));b.go(day,'month');});
  const choices=YEAR_SHOWS.filter(([k])=>k!=='away'?o.checks!==false||k==='fill':!!b.away);
  host.replaceChildren(root);const tools=choices.length>1?el('div',{class:'wl-year-show'},...segment('Days show',choices,show,k=>o.setShow(k as YearShow))):undefined;
  const all=new Map(data.sources.map(s=>[s.id,s])) as unknown as Parameters<typeof dayTone>[1];
  return {tools,attention:o.checks===false?0:everyDay.filter(d=>{const tone=dayTone(entries(d) as DayEntry[],all);return tone==='err'||tone==='warn';}).length};
}
