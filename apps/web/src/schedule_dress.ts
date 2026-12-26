/** What an item of the Schedule's layouts (a line of Month, a card, a name, a bar) offers besides opening: its menu, its
 *  card on hover, its issues, and the marks that rules, a selection, a proposal and a running auto-schedule look for.
 *  The Week and People grids have the same from their own renderers; the actions and the words are theirs. */
import {whoHead} from './person_chips.js';
import {nameByShown,el,icon,formatDate,formatTime,hoverCard,menu as openMenu,plural,toLocal,LEGEND_ORDER,type Legend} from './dom.js';
import {assignmentEntries,attendance,hcHead,line,lockEntries,openAssignment,showAdvisory,whyHere,wishMark,workLines,type Duty,type MenuEntry} from './planner_week.js';
import {addsToSelection,ruleSummary,selectSession,tag,type Target} from './planner_rules.js';
import {carryIssues,findingIssue,issueList,issueMarker,type Issue} from './issue_marker.js';
import {clashesOf,clashText} from './double_booking.js';
import {ISSUE_LIST_LIMIT} from './generated.js';
import {ABSENCE_CODES,isClosed,outsideDraft as isOutside,outsideWords,publishedOn} from './planner_logic.js';
import {routeHash} from './routes.js';
import {sessionCode,shiftPlace} from './schedule_item.js';
import {wishWords} from './wishes.js';
import {factsOf,troublesOn,lockWords,waitOf,waitWords,type LayoutBoard} from './schedule_layout.js';
import type {Row} from './types.js';

const peopleOf=(s:Row)=>(s.participants||[]) as Row[];
/** The rota as held now: a menu acts on it, never on what was drawn. */
const held=(b:LayoutBoard)=>b.hooks?.live?.()||b.data;
const asNow=(b:LayoutBoard,s:Row):Row=>s.context?s:held(b).shifts.find(x=>x.id===s.id)||s;
const timesOf=(b:LayoutBoard,s:Row)=>`${formatTime(s.start,b.zone)}–${formatTime(s.end,b.zone)}`;

// ---- a proposal shown over the draft -------------------------------------------------------------------------------
export interface Proposed{/** Who it adds. */adds:string[];/** The assignments it takes away. */gone:ReadonlySet<string>}
export function proposedOn(b:LayoutBoard,s:Row):Proposed{
  const p=b.hooks?.proposal;
  return {adds:(p?.additions||[]).filter(x=>x.shift_id===s.id).map(x=>String(x.participant.person_id)),gone:new Set((p?.removals||[]).filter(x=>x.shift_id===s.id).map(x=>String(x.assignment_id)))};
}
/** A name the proposal takes away, and one it adds, each in the key. */
export function markGone(key:Legend,n:Element){n.classList.add('proposed-remove');key.mark(n,'remove',el('span',{class:'pchip proposed-remove lg-mark','aria-hidden':'true'},'Name'),'Proposed removal',LEGEND_ORDER.layer);}
export function markAdded(key:Legend,n:Element){n.classList.add('proposed-add');key.mark(n,'add',el('span',{class:'pchip proposed-add lg-mark','aria-hidden':'true'},'+ Name'),'Proposed addition',LEGEND_ORDER.layer);}

// ---- wishes --------------------------------------------------------------------------------------------------------
/** The star of a duty that grants a person's wish, or goes against one. */
export function wishStar(b:LayoutBoard,p:Row):{mark:HTMLElement;words:string}|null{
  const fx=(p.wish_effects||[]) as Row[];if(!fx.length)return null;
  const kind=fx.some(x=>x.effect==='against')?'against':'grants',words=kind==='against'?'goes against their wish':'grants their wish';
  return {words,mark:b.legend.mark(wishMark(kind),'wish-'+kind,wishMark(kind),kind==='against'?'Goes against their wish':'Grants their wish',LEGEND_ORDER.mark)};
}

// ---- issues --------------------------------------------------------------------------------------------------------
/** What the last check found on these sessions, worst first; Could improve only where the view shows it. */
export function issuesOf(b:LayoutBoard,sessions:readonly Row[],person?:string):Issue[]{
  if(b.hooks?.hidePlanningBadges||b.hooks?.checks===false)return [];
  const facts=factsOf(b),advisory=showAdvisory(),many=sessions.length>1,out:Issue[]=[];
  for(const s of sessions){if(s.context)continue;const f=facts.of(s);
    for(const x of [...f.must,...advisory?f.could:[]])if(!person||String(x.person_id||'')===person)
      out.push(findingIssue(x as unknown as Row,[many?`${b.duty(s).name} ${timesOf(b,s)}`:'',x.person_id&&!person?b.fullName(String(x.person_id)):''].filter(Boolean).join(' · ')));}
  return out.sort((x,y)=>Number(y.severity==='error')-Number(x.severity==='error'));
}
/** The Fix list, where this reader has one for the rota shown. */
function fixList(b:LayoutBoard,sessions?:readonly Row[]){
  const h=b.hooks,w=b.data.workspace;if(!h?.editable||h.open||w.status==='published')return undefined;
  return ()=>{if(!h.fixList?.(sessions?.length===1?{shift:String(sessions[0].id)}:undefined))b.ctx.navigate(routeHash('schedule',['issues'],{draft:w.id}).slice(1));};
}
/** Everything wrong on these sessions, or with one person on them: what the check found, and somebody away or in two
 *  places whom it has not named. */
export const dayIssues=(b:LayoutBoard,sessions:readonly Row[],person?:string):Issue[]=>[...sessions.flatMap(s=>{const f=factsOf(b).of(s);if(s.context||f.state==='closed')return [];
  const at=()=>({severity:'error' as const,where:`${b.duty(s).name} ${timesOf(b,s)}`,shift:String(s.id)}),said=(id:string,...codes:string[])=>f.must.some(x=>String(x.person_id||'')===id&&codes.includes(x.code));
  return peopleOf(s).map(p=>String(p.person_id)).filter(id=>!person||id===person).flatMap(id=>[
    ...(f.away.has(id)&&!said(id,...ABSENCE_CODES)?[{...at(),words:`${b.name(id)} away`}]:[]),
    ...(clashesOf(s,id).length&&!said(id,'TIME_OVERLAP')?[{...at(),code:'TIME_OVERLAP',words:`${b.name(id)} in two places`}]:[])]);}),...issuesOf(b,sessions,person)];
/** Open places a line, a mark or a "+N" does not name in its words: how many. */
export const openMark=(b:LayoutBoard,n:number)=>b.legend.mark(el('span',{class:'wl-gap','aria-hidden':'true'},icon('plus'),String(n)),'open',el('span',{class:'wl-gap must lg-mark','aria-hidden':'true'},icon('plus')),'Open place',LEGEND_ORDER.state);
/** "+N" over sessions, or over what `people` have on them, says the worst of what it hides: its mark, or the open places when
 *  nothing must be fixed, and the clock. */
export function markMore<T extends HTMLElement>(b:LayoutBoard,more:T,hidden:readonly Row[],title:string,people?:(session:Row)=>readonly string[]):T{
  if(!b.hooks)return more;
  const facts=factsOf(b),issues=people?hidden.flatMap(s=>people(s).flatMap(id=>dayIssues(b,[s],id))):dayIssues(b,hidden),open=hidden.reduce((n,s)=>n+(people?0:facts.of(s).open),0),must=issues.some(i=>i.severity==='error');
  carryIssues(more,issues,{title,key:b.legend,wait:{mark:waitOf(b,hidden),words:waitWords(b,hidden)}});
  if(open){more.setAttribute('aria-label',`${more.getAttribute('aria-label')||more.textContent} · ${plural(open,'open place')}`);
    if(!must)more.append(openMark(b,open));}
  more.classList.toggle('bad',must);more.classList.toggle('short',!must&&open>0);
  return more;}
/** The marker of a day, a row or a session: its card lists the issues, a press keeps the list open with Fix or Why.
 *  Beside a day or a row it says how many sessions are to fix, as their other marks do; on a session or a line, how
 *  many things are wrong. */
export function issuesMark(b:LayoutBoard,sessions:readonly Row[],title:string,o:{inside?:boolean;words?:boolean;person?:string}={}):HTMLElement|null{
  if(!b.hooks)return null;
  const fix=fixList(b,sessions),n=issueMarker(dayIssues(b,sessions,o.person),{title,key:b.legend,...(fix?{act:fix,...(sessions.length>1?{all:fix}:{})}:{}),...(o.inside?{inside:true}:{})});if(!n)return null;
  const must=factsOf(b).toFix(sessions);
  if(must&&!o.inside&&sessions.length>1||must&&o.words){n.querySelector('.iss-n')?.remove();n.append(el('span',{class:'iss-n','aria-hidden':'true'},String(must)));if(o.words)n.append(el('span',{class:'wl-fix-words','aria-hidden':'true'},'to fix'));}
  return o.inside?n:nameByShown(n,n.getAttribute('aria-label')!);
}

// ---- menus ---------------------------------------------------------------------------------------------------------
/** What can be done with a session, one person on it, or the several sessions one line stands for. */
export function sessionEntries(b:LayoutBoard,sessions:readonly Row[],person?:string):MenuEntry[]{
  const h=b.hooks,list=sessions.map(s=>asNow(b,s)),s=list[0];if(!h||!s||s.context)return [];
  const one=list.length===1,p=person&&one?peopleOf(s).find(x=>String(x.person_id)===person):undefined;
  // A line that stands for several people offers each of them: their own panel holds Replace, Move and Exchange.
  const names=!p&&h.editable&&!h.open?list.flatMap(x=>peopleOf(x).map(q=>({x,q}))).slice(0,8):[];
  return [...(p?assignmentEntries(h,s,p,held(b).workspace):[]),
    ...names.map(({x,q}):MenuEntry=>({label:b.fullName(String(q.person_id)),icon:'people',hint:one?'Replace, move or remove':timesOf(b,x),run:()=>{if(!openAssignment(x,String(q.id)))b.open('session',String(x.id));}})),
    ...(one?lockEntries(h,s):[]),
    ...(h.menu?h.menu({shift:s,...(p?{person_id:person!}:{}),day:factsOf(b).of(s).day,...(one?{}:{shifts:[...list]})}):[])];
}
/** A menu on right-click, Shift+F10 or the menu key, a long press, and the dots a pointer finds on the item. */
export function withMenu<T extends HTMLElement>(b:LayoutBoard,n:T,label:string,entries:()=>MenuEntry[]):T{
  if(!b.hooks?.menu&&!b.hooks?.editable)return n;
  const show=(e:Event)=>{const list=entries();if(!list.length)return;e.preventDefault();e.stopPropagation();e.stopImmediatePropagation();openMenu(n,label,list,{placement:'below'});};
  n.addEventListener('contextmenu',show);
  n.addEventListener('click',e=>{if(e.target instanceof Element&&e.target.closest('.pchip-more')?.parentElement===n)show(e);},true);
  n.append(el('span',{class:'pchip-more','aria-hidden':'true'},icon('dots')));return n;
}

// ---- the card on hover ---------------------------------------------------------------------------------------------
const work=new WeakMap<object,Map<string,Duty[]>>();
function workOf(b:LayoutBoard,s:Row,person:string):HTMLElement[]{
  const h=b.hooks;if(!h||h.open)return [];
  const rota=h.rota||h.unfiltered||b.data.shifts;let by=work.get(rota);if(!by)work.set(rota,by=new Map());
  let mine=by.get(person);if(!mine)by.set(person,mine=attendance(rota,person));
  return workLines(mine,s,x=>toLocal(x.start,b.zone).slice(0,10),((b.ctx.me.organisation.week_start??6)+1)%7,x=>timesOf(b,x),h.windowOnly);
}
function nameLine(b:LayoutBoard,s:Row,p:Row,gone:ReadonlySet<string>):HTMLElement{
  const id=String(p.person_id),f=factsOf(b).of(s),star=wishStar(b,p);
  return el('li',{},[b.fullName(id),id===b.ctx.me.person_id?'you':'',p.team_lead?'team lead':'',p.supervisor_person_id?`with ${b.fullName(String(p.supervisor_person_id))}`:'',p.overtime?'overtime':'',
    f.away.has(id)?'away':'',star?.words||'',gone.has(String(p.id))?'proposed removal':''].filter(Boolean).join(' · '));
}
/** In a card: these sessions changed since their check. */
const waitLine=(b:LayoutBoard,sessions:readonly Row[]|number)=>{const words=waitWords(b,sessions);return words?line('na',words[0].toUpperCase()+words.slice(1)):null;};
/** One session, or one person on it: what, when, where, who, what is wrong, and the rules that apply. */
export function sessionCard(b:LayoutBoard,given:Row,person?:string):Node[]{
  const s=asNow(b,given),f=factsOf(b).of(given),hue='duty-'+b.tint(s),place=shiftPlace(b.ctx,s),when=[formatDate(f.day,b.zone),timesOf(b,s),place].filter(Boolean).join(' · ');
  const p=person?peopleOf(s).find(x=>String(x.person_id)===person):undefined,{adds,gone}=proposedOn(b,s),clashes=clashesOf(s,person);
  const issues=issuesOf(b,[given],person),star=p&&wishStar(b,p);
  const lines=[s.context?line('na','Published, read-only'):null,f.state==='closed'?line('na','Closed'):null,lockWords(b,[s])?line('na','Locked','auto-schedule keeps it as it is'):null,s.context?null:waitLine(b,[given]),
    ...clashes.map(c=>line('err','Double-booked',clashText(c,!person))),
    ...(p?workOf(b,s,person!):[]),star?line(star.words.startsWith('goes')?'warn':'ok',star.words[0].toUpperCase()+star.words.slice(1)):null,
    p||f.state==='closed'?null:f.need?line(f.have<f.need?'warn':f.old?'na':'ok',`${f.have} of ${f.need} places filled`,f.open?plural(f.open,'open place'):''):null,
    adds.length&&!p?line('info','Proposed to add',adds.map(b.fullName).join(' · ')):null].filter((n):n is HTMLElement=>!!n);
  const target:Target=p?{kind:'assignment',person,shift:String(s.id),day:f.day,label:b.fullName(person!)}:{kind:'session',shift:String(s.id),label:b.duty(s).name};
  const who=p&&whoHead(b.ctx.catalogues,person!,f.day);  // who the person is comes first, as on every name
  return [p?hcHead(sessionCode(b.ctx,s),b.fullName(person!),`${b.duty(s).name} · ${when}`,hue):hcHead(sessionCode(b.ctx,s),b.duty(s).name,when,hue),...(who?[who]:[]),
    ...(p||!peopleOf(s).length?[]:[el('ul',{class:'hc-people'},...peopleOf(s).map(x=>nameLine(b,s,x,gone)))]),
    ...(lines.length?[el('ul',{class:'hc-lines'},...lines)]:[]),
    ...(issues.length?[issueList(issues,{limit:ISSUE_LIST_LIMIT,interactive:false})]:[]),
    ...(p&&b.hooks&&!b.hooks.open&&!s.context?[whyHere(held(b).workspace,s,person!)]:[]),
    ...(b.hooks&&!b.hooks.open&&!s.context?ruleSummary(target):[])];
}
/** The sessions one line stands for, each with who is on it and what is wrong. */
const CARD_SESSIONS=6;
export function sessionsCard(b:LayoutBoard,sessions:readonly Row[],title:string,day=''):Node[]{
  if(sessions.length===1)return sessionCard(b,sessions[0]);
  // What needs someone comes first, so "And N more" never hides it unsaid.
  const facts=factsOf(b),t=facts.tally(sessions),rank=(s:Row)=>{const f=facts.of(s);return f.state==='fix'?0:f.trouble?1:2;},list=[...sessions].sort((x,y)=>rank(x)-rank(y)),
    rest=list.slice(CARD_SESSIONS),fix=facts.toFix(rest),open=rest.filter(s=>rank(s)===1).length;
  return [el('div',{class:'hc-head'},el('div',{},el('strong',{},title),el('small',{},[day?formatDate(day,b.zone):'',plural(sessions.length,'session'),t.need?`${t.have} of ${t.need} places filled`:''].filter(Boolean).join(' · ')))),
    el('ul',{class:'hc-lines'},...list.slice(0,CARD_SESSIONS).map(given=>{const s=asNow(b,given),f=facts.of(given),said=troublesOn(b,f),{adds,gone}=proposedOn(b,s);
      return line(f.state==='fix'?'err':f.trouble?'warn':f.state==='closed'||f.old?'na':'info',[b.duty(s).name,timesOf(b,s),shiftPlace(b.ctx,s)].filter(Boolean).join(' · '),
        [f.state==='closed'?'Closed':said,lockWords(b,[s]),f.old?waitWords(b,1):'',...peopleOf(s).map(p=>b.fullName(String(p.person_id))+(gone.has(String(p.id))?' (proposed removal)':'')),...adds.map(id=>`${b.fullName(id)} (proposed)`)].filter(Boolean).join(' · ')||'No one yet');}),
      rest.length?line(fix?'err':open?'warn':'na',[`And ${rest.length} more`,fix?`${fix} to fix`:'',open?`${open} with open places`:''].filter(Boolean).join(' · ')):null)];
}

// ---- all of it, on one node ----------------------------------------------------------------------------------------
/** `cell`: the node stands for the sessions themselves (a line, a card), so rings and the open session find it. */
export function dressSessions<T extends HTMLElement>(b:LayoutBoard,n:T,sessions:readonly Row[],o:{person?:string;title?:string;cell?:boolean;menu?:boolean}={}):T{
  const s=sessions[0],one=sessions.length===1,h=b.hooks;if(!s)return n;
  if(o.cell!==false)n.dataset.session=sessions.map(x=>x.id).join(' ');
  if(one)n.dataset.shift=String(s.id);
  const p=o.person&&one?peopleOf(s).find(x=>String(x.person_id)===o.person):undefined,name=o.person?b.fullName(o.person):o.title||b.duty(s).name;
  if(p){n.dataset.person=String(p.person_id);n.dataset.assignment=String(p.id);}
  if(!h)return n;
  if(sessions.every(x=>x.context))markPublished(b.legend,n);
  else if(!s.context)tag(n,one?{kind:p?'assignment':'session',shift:String(s.id),day:factsOf(b).of(s).day,label:name,...(p?{person:String(p.person_id)}:{}),sub:`${b.duty(s).name} · ${timesOf(b,s)}`}
    :{kind:'row',label:name,shifts:sessions.map(x=>String(x.id))},{own:true});
  hoverCard(n,()=>one?sessionCard(b,s,p&&o.person):sessionsCard(b,sessions,name));
  if(one&&!s.context&&!h.open)n.addEventListener('click',e=>{if(addsToSelection(e)&&!(e.target instanceof Element&&e.target.closest('.pchip-more,.iss-mark,.clash-mark'))){e.preventDefault();e.stopImmediatePropagation();selectSession(asNow(b,s));}},true);
  if(sessions.some(x=>h.selected.has(x.id)))n.classList.add('rk-selected');
  return o.menu===false?n:withMenu(b,n,'Actions for '+name,()=>sessionEntries(b,sessions,p&&o.person));
}
/** A session of the published rota around a draft: grey, and nothing here changes it. */
export function markPublished(key:Legend,n:HTMLElement){n.classList.add('wl-ctx');key.mark(n,'ctx',el('span',{class:'pchip sd-greychip lg-mark','aria-hidden':'true'},'Name'),'Published, read-only',LEGEND_ORDER.layer);}

// ---- a day ---------------------------------------------------------------------------------------------------------
/** Whether a day lies outside the draft shown, where only the published rota is. */
export const outsideDraft=(b:Pick<LayoutBoard,'data'>,day:string)=>isOutside(b.data,day);
/** Marks a day outside the draft: grey, "Outside this rota" in the key, and "Published, read-only" only where a publication covers it. */
export function markAround(b:Pick<LayoutBoard,'data'|'legend'>,n:Element,day:string){
  if(!isOutside(b.data,day))return;
  n.classList.add('wl-ctx');b.legend.mark(n,'outside','lg-outside','Outside this rota',LEGEND_ORDER.day);if(publishedOn(b.data,day))markPublished(b.legend,n as HTMLElement);}
/** A day: its numbers, what is wrong, who is away and who wished what, the groups with nothing that day, its rules. */
export function dayCard(b:LayoutBoard,day:string,sessions:readonly Row[],o:{away?:number;idle?:readonly string[]}={}):Node[]{
  const facts=factsOf(b),t=facts.tally(sessions),issues=issuesOf(b,sessions),types=b.ctx.catalogues.assignment_types||[],planner=!!b.hooks&&!b.hooks.open;
  const wished=((b.data.wishes||[]) as Row[]).filter(w=>w.first_day<=day&&day<=w.last_day),idle=o.idle||[],around=outsideWords(b.data,day);
  const lines=([around?line('na',around[0].toUpperCase()+around.slice(1)):null,
    !sessions.length?line('na','No sessions'):t.need?line(t.short?'warn':t.old?'na':'ok',`${t.have} of ${t.need} places filled`,t.open?`${plural(t.open,'place')} still open`:''):null,waitLine(b,t.old),
    o.away?line('info',plural(o.away,'person away','people away')):null,
    ...wished.slice(0,4).map(w=>line('info',b.fullName(String(w.person_id))||'Someone','Wish: '+wishWords(w,types))),wished.length>4?line('na',`And ${plural(wished.length-4,'more wish','more wishes')}`):null,
    idle.length&&sessions.length?line('na',`${idle.length} without sessions`,idle.slice(0,6).join(' · ')+(idle.length>6?` · and ${idle.length-6} more`:'')):null] as (HTMLElement|null)[]).filter((n):n is HTMLElement=>!!n);
  return [el('div',{class:'hc-head'},el('div',{},el('strong',{},formatDate(day,b.zone)),el('small',{},plural(sessions.length,'session')))),
    ...(lines.length?[el('ul',{class:'hc-lines'},...lines)]:[]),...(issues.length?[issueList(issues,{limit:ISSUE_LIST_LIMIT,interactive:false})]:[]),
    ...(planner&&!outsideDraft(b,day)?ruleSummary({kind:'day',day,days:[day],label:formatDate(day,b.zone),shifts:sessions.map(s=>String(s.id))}):[])];
}
export const dayEntries=(b:LayoutBoard,day:string,sessions:readonly Row[]):MenuEntry[]=>[
  {label:'Open the week',icon:'calendar',run:()=>b.go(day,'week')},
  ...(outsideDraft(b,day)?[]:b.hooks?.menu?.({day,shifts:sessions.map(s=>asNow(b,s)).filter(s=>!isClosed(s)&&!s.context)})||[])];
