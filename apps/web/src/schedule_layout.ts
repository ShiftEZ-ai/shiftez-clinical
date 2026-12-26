/** What the Schedule's other layouts (Month, Day by the hour, Year, Coverage, two drafts) are drawn from, and the small
 *  pieces they share. The page hands a layout its sessions, already filtered, and how the view names and colours things;
 *  a layout reads them, draws, and asks the page to open what is pressed. */
import {el,icon,nameByShown,plural,formatDate,LEGEND_ORDER,type Legend} from './dom.js';
import {describePerson} from './person_label.js';
import {issueGlyph} from './issue_marker.js';
import {scheduleFacts,troubleWords,type ScheduleFacts,type SessionFacts} from './schedule_facts.js';
import {wbIcon} from './wb_icons.js';
import {LOCKED_WORDS,waitMark,type WeekHooks} from './planner_week.js';
import {findingsNow,waitSays,outsideWords} from './planner_logic.js';
import type {PropKey} from './schedule_item.js';
import type {Context} from './forms.js';
import type {Row,WorkspaceData} from './types.js';

export type OpenKind='session'|'person'|'day'|'clinic'|'duty'|'place';
/** How the view shows one value of a dimension (a clinic, a duty type, a time of day …). */
export interface Shown{key:string;name:string;hue:string;/** A new icon each time: a node has one place. */icon:()=>Element|null;/** The person it stands for. */person?:string}
/** For one session of a draft: the people it alone has, those the other alone has (`joined`, one over the other), and
 *  whether the session itself is only here or at another time or place there. */
export interface Marked{people:ReadonlySet<string>;joined?:ReadonlySet<string>;only:boolean;moved:boolean}
export interface DraftMarks{by:ReadonlyMap<string,Marked>;/** "Only in this draft". */here:string;/** "Only in Option B". */there:string}
/** The reader's own duties stand out in every layout, and the key says so. */
export function markYou(key:Legend,n:HTMLElement){n.classList.add('wl-you');key.mark(n,'you',el('span',{class:'pchip wl-you lg-mark','aria-hidden':'true'},'Name'),'You',LEGEND_ORDER.mark);}
export interface LayoutBoard{
  ctx:Context;data:WorkspaceData;sessions:readonly Row[];days:readonly string[];today:string;zone:string;/** Monday 0 … Sunday 6 */weekStart:number;legend:Legend;
  /** The person as this view names them, and in full. */name:(id:string)=>string;fullName:(id:string)=>string;
  /** The view's groups a session is in ('' is none), in the view's own order. */groups:(sessions:readonly Row[])=>{shown:Shown;sessions:Row[]}[];
  /** What the groups are ("Clinic"), or '' without a grouping. */groupLabel:string;
  /** A session's duty type, and its colour as Colour by says. */duty:(session:Row)=>Shown;tint:(session:Row)=>string;
  open:(kind:OpenKind,id:string,siblings?:readonly string[])=>void;go:(day:string,range:'day'|'week'|'month')=>void;
  /** People away on a day and staff wishes for it, where this reader may see them. */away?:(day:string)=>number;wishes?:(day:string)=>number;
  /** Opens a session on its open place, where this reader can fill it. */fill?:(session:Row)=>void;
  /** Two drafts: who is only in this one, and (one over the other) who only in the other. */marks?:DraftMarks;
  /** What this reader can do beyond opening: menus, cards, selection, a proposal (schedule_dress.ts). None on paper or over two drafts. */hooks?:WeekHooks;
  /** Whether the view shows a property (its Show chips); unset, everything. */shows?:(key:PropKey)=>boolean;
  /** How the view shows a value of a dimension. */shown?:(dim:string,key:string)=>Shown;
  heads:{count:boolean;trouble:boolean;away:boolean;wish:boolean};density:'compact'|'cosy'|'roomy';shadeWeekends:boolean;
}

/** A heading that is a person shows their main facts, as their name does everywhere. */
export const headed=<E extends HTMLElement>(b:Pick<LayoutBoard,'fullName'>,of:{person?:string},n:E):E=>of.person?describePerson(n,of.person,b.fullName(of.person)):n;

/** The facts of a board's rota, read once however many layouts draw it. */
const kept=new WeakMap<WorkspaceData,{zone:string;/** What the check says now: another list once the new check ended. */said:unknown;facts:ScheduleFacts}>();
export function factsOf(b:Pick<LayoutBoard,'data'|'zone'>):ScheduleFacts{
  const held=kept.get(b.data),said=findingsNow(b.data.workspace);if(held?.zone===b.zone&&held.said===said)return held.facts;
  const facts=scheduleFacts(b.data,b.zone);kept.set(b.data,{zone:b.zone,said,facts});return facts;
}
/** The sessions a layout that cannot draw one rota over another shows: in the draft's own dates the draft's alone,
 *  outside them what is published. */
export function planned(b:Pick<LayoutBoard,'data'|'zone'>,sessions:readonly Row[]):Row[]{
  const w=b.data.workspace,facts=factsOf(b);
  return sessions.filter(s=>{if(!s.context)return true;const day=facts.of(s).day;return !(day>=String(w.starts_on)&&day<String(w.ends_on));});}
/** All of a session's trouble in words: its name, tip and card. A narrow line says the first (troubleOn) and counts the rest. */
export const troublesOn=(b:LayoutBoard,f:SessionFacts)=>f.troubles.map(t=>troubleWords(t,b.name)).join(' · ');
export const troubleOn=(b:LayoutBoard,f:SessionFacts)=>f.trouble?troubleWords(f.trouble,b.name):'';
export const dayNumber=(day:string)=>String(Number(day.slice(8)));
/** Monday 0 … Sunday 6. */
export const weekdayOf=(day:string)=>(new Date(day+'T12:00:00Z').getUTCDay()+6)%7;
export const weekdayName=(day:string,form:'short'|'narrow'|'long'='short')=>new Intl.DateTimeFormat('en-GB',{weekday:form,timeZone:'UTC'}).format(new Date(day+'T12:00:00Z'));
/** "2 to fix" beside the warning triangle, in the key as Must fix. */
export function fixCount(key:Legend,n:number,words=false):HTMLElement|null{
  if(!n)return null;
  const mark=el('span',{class:'wl-fix'},icon('alert'),String(n),words?el('span',{class:'wl-fix-words'},' to fix'):el('span',{class:'sr-only'},' to fix'));
  return key.mark(mark,'issue',issueGlyph('error'),'To fix',LEGEND_ORDER.mark);
}
/** People away, or staff wishes, on a day: a small icon and a number, explained by the key. */
export function dayCount(key:Legend,kind:'away'|'wish',n:number):HTMLElement|null{
  if(!n)return null;
  const glyph=()=>wbIcon(kind==='away'?'palmtree':'heart',12),label=kind==='away'?'People away':'Staff wishes',words=kind==='away'?`${n} away`:plural(n,'staff wish','staff wishes');
  return key.mark(el('span',{class:'wl-count '+kind,'data-tip':words},glyph(),el('span',{'aria-hidden':'true'},String(n)),el('span',{class:'sr-only'},words)),
    kind==='away'?'away':'wish',el('span',{class:'wl-count '+kind,'aria-hidden':'true'},glyph()),label,LEGEND_ORDER.mark+0.5);
}
/** Arrow keys through a calendar of days: one tab stop, left and right by a day, up and down by a week, Home and End to
 *  the ends of the week, Page Up and Page Down by a month (APG grid keys on a group of buttons). */
export function dayKeys(root:HTMLElement,buttons:ReadonlyMap<string,HTMLElement>,weekStart:number,start:string,paged?:(day:string)=>void){
  const days=[...buttons.keys()];let at=buttons.has(start)?start:days[0];
  const shift=(day:string,n:number)=>new Date(Date.parse(day+'T12:00:00Z')+n*864e5).toISOString().slice(0,10);
  const month=(day:string,n:number)=>{const d=new Date(day.slice(0,7)+'-01T12:00:00Z');d.setUTCMonth(d.getUTCMonth()+n);
    const last=new Date(Date.UTC(d.getUTCFullYear(),d.getUTCMonth()+1,0)).getUTCDate();d.setUTCDate(Math.min(Number(day.slice(8)),last));return d.toISOString().slice(0,10);};
  const rest=(day:string)=>{buttons.get(at)?.setAttribute('tabindex','-1');at=day;buttons.get(at)?.setAttribute('tabindex','0');};
  for(const [day,b] of buttons)b.setAttribute('tabindex',day===at?'0':'-1');
  root.addEventListener('focusin',e=>{const day=(e.target as HTMLElement).closest<HTMLElement>('[data-day]')?.dataset.day;if(day&&buttons.get(day)===e.target)rest(day);});
  root.addEventListener('keydown',e=>{
    if(e.altKey||e.ctrlKey||e.metaKey||buttons.get(at)!==e.target)return;
    const col=(weekdayOf(at)-weekStart+7)%7,to:Record<string,()=>string>={ArrowLeft:()=>shift(at,-1),ArrowRight:()=>shift(at,1),ArrowUp:()=>shift(at,-7),ArrowDown:()=>shift(at,7),
      Home:()=>shift(at,-col),End:()=>shift(at,6-col),PageUp:()=>month(at,-1),PageDown:()=>month(at,1)};
    if(!to[e.key])return;
    e.preventDefault();const next=to[e.key]();
    if(buttons.has(next)){rest(next);buttons.get(next)!.focus();return;}
    // Weekdays the view leaves out are stepped over; past the days drawn, the page may turn.
    const later=next>at,near=later?days.find(d=>d>next):[...days].reverse().find(d=>d<next);
    if(near&&near!==at){rest(near);buttons.get(near)!.focus();}else paged?.(next);
  });
}
/** A day at the top of a layout: its name, what is to fix, how full it is, who is away and who has a wish. */
export interface DayNumbers{fix:number;have:number;need:number;short:boolean;over:boolean;pct:number;sessions:number;/** Sessions changed since their check. */old:number}
/** Whether this reader is shown checks at all. */
const checksShown=(b:LayoutBoard)=>!b.hooks?.hidePlanningBadges&&b.hooks?.checks!==false;
/** The clock of sessions changed since their check, and its words, wherever a layout says how they stand. */
export const waitOf=(b:LayoutBoard,sessions:readonly Row[]|number):HTMLElement|null=>{const n=typeof sessions==='number'?sessions:factsOf(b).tally(sessions).old;return n&&checksShown(b)?waitMark(b.data.workspace,b.legend,n):null;};
export const waitWords=(b:LayoutBoard,sessions:readonly Row[]|number)=>{const n=typeof sessions==='number'?sessions:factsOf(b).tally(sessions).old;return n&&checksShown(b)?waitSays(b.data.workspace,n).toLowerCase():'';};
/** Sessions auto-schedule keeps as they are: the Week's padlock and its words, wherever a layout draws a session. */
export const lockWords=(b:LayoutBoard,sessions:readonly Row[])=>{const n=b.hooks?sessions.filter(s=>s.locked&&!s.context).length:0;return n?sessions.length>1?`${n} locked`:'locked':'';};
export const lockOf=(b:LayoutBoard,sessions:readonly Row[]):HTMLElement|null=>{const words=lockWords(b,sessions);if(!words)return null;
  const mark=el('span',{class:'wl-lock',role:'img','data-export-skip':'','aria-label':words,'data-tip':`${words[0].toUpperCase()+words.slice(1)}: auto-schedule keeps it as it is`},icon('lock'));
  return b.legend.mark(mark,'locked',el('span',{class:'lg-mark lg-icon','aria-hidden':'true'},icon('lock')),LOCKED_WORDS);};
export function dayNumbers(b:LayoutBoard,sessions:readonly Row[]):DayNumbers{
  const facts=factsOf(b),t=facts.tally(sessions);return {fix:facts.toFix(sessions),have:t.have,need:t.need,short:t.short,over:!t.short&&t.over,pct:t.pct,sessions:sessions.length,old:t.old};
}
export function dayHead(b:LayoutBoard,day:string,n:DayNumbers|null,o:{narrow?:boolean}={}):HTMLElement[]{
  const bar=n&&n.need&&b.heads.count?el('span',{class:'wl-bar'+(n.short?' short':n.over?' over':''),'aria-hidden':'true'},el('span',{})):null;
  if(bar)(bar.firstChild as HTMLElement).style.setProperty('width',n!.pct+'%');
  // A narrow column has no room for them beside the date: what is to fix and the clock stand before how full it is, in full.
  const marks=[n&&b.heads.trouble?fixCount(b.legend,n.fix):null,n?waitOf(b,n.old):null];
  return [el('span',{class:'wl-dh-top'},el('b',{},weekdayName(day)),el('span',{class:'wl-dh-no'},dayNumber(day)),...(o.narrow?[]:marks)),
    el('span',{class:'wl-dh-row'},...(o.narrow?marks:[]),bar,n&&n.need&&b.heads.count?el('span',{class:'wl-dh-fill'},`${n.have}/${n.need}`):null,el('span',{class:'grow'}),
      o.narrow?null:dayCount(b.legend,'away',b.heads.away?b.away?.(day)||0:0),o.narrow?null:dayCount(b.legend,'wish',b.heads.wish?b.wishes?.(day)||0:0))];
}
export const dayHeadWords=(b:LayoutBoard,day:string,n:DayNumbers|null)=>[formatDate(day,b.zone),day===b.today?'today':'',outsideWords(b.data,day),n?plural(n.sessions,'session'):'',n?.need?`${n.have} of ${n.need} places filled`:'',n?.fix?`${n.fix} to fix`:'',n?waitWords(b,n.old):''].filter(Boolean).join(', ');
/** A day's button, named by the weekday and number it shows: "Sun 27 Sep 2026, …", or "Tue 13, 1, 0/1: 13 Oct 2026, …". */
export const nameDayHead=<E extends HTMLElement>(b:LayoutBoard,button:E,day:string,n:DayNumbers|null):E=>{const words=dayHeadWords(b,day,n);
  return nameByShown(button,words,{parts:2,words:`${weekdayName(day)} ${words}`});};
