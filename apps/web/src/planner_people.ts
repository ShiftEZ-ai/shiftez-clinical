import {type Legend,tagChip,rankColour,colourOf,legend,el,icon,popover,hoverCard,formatDate,formatTime,toLocal,labelOf,empty,button,plural,CAPABILITY,hostLegend,readFailed,overflowMore,note} from './dom.js';
import {SEVERITY_WORDS,LEVEL_WORDS} from './issue_marker.js';
import type {LiveHost} from './autoschedule_live.js';
import {fullNameOf,distinctNames,paperLabels,withoutContact} from './person_label.js';
import {get,onSessionReset,sessionChanged} from './api.js';
import {addDays,isWeekend,LAYER_DEFAULTS} from './planner_logic.js';
import {dutyColour,attachMenu,weekView,coverOf,openPlaces,openAssignment,scheduleWidths,colourRule,type WeekHooks,markOpen,markWeekend,markToday,roving,showPairs} from './planner_week.js';
import {propertiesOf,sessionCode,itemParts,itemNodes,itemWords,itemHead,itemSaysWords,ITEM_DRAWS} from './schedule_item.js';
import {teamOf} from './planner_teams.js';
import {wishWords} from './wishes.js';
import type {Context} from './forms.js';
import type {Row,WorkspaceData} from './types.js';
import type {AvailabilityList,AvailabilityListItem,TimelineItem,TimelineResponse} from './generated.js';
import {scheduleLeave} from './schedule.js';
import {TERMS} from './terms.js';
import {tag,ruleSummary,dayTitle,addsToSelection,selectSession} from './planner_rules.js';
import {leaveTypeName,causeText} from './findings.js';
import {issueMarker,issueLabel,issueList,findingIssue,openMarkerFrom} from './issue_marker.js';
import {totalsOf,totalName,totalCount,quotaOf,quotaOver,totalText} from './planner_totals.js';
import {timesOfDay} from './times_of_day.js';

type Group='rank'|'tag'|'team'|'none';type Sort='hours-desc'|'hours-asc'|'name'|'name-desc';
// Viewer choices for this page visit (not saved). The planner's collection toolbar sets find, group and sort.
const state={find:'',group:'rank' as Group,sort:'hours-desc' as Sort,collapsed:new Set<string>(),/** Schedule's Leave & wishes layer. */leave:LAYER_DEFAULTS.leave,/** Its Rotations layer. */rotations:LAYER_DEFAULTS.rotations};
export const peopleView=state;
export const PEOPLE_GROUPS=[{key:'rank',label:'Rank'},{key:'tag',label:'Tag'},{key:'team',label:'Supervision team'}];
export const PEOPLE_SORTS=[{key:'hours',label:'Hours'},{key:'name',label:'Name'}];
/** Whether the People search finds a person (`q` trimmed, lower case): their name, code or one of their tags. Print or
 *  export reads the same when it lists a People view's sessions as data. */
export const findsPerson=(p:Row,q:string,code:(p:Row)=>string)=>fullNameOf(p).toLowerCase().includes(q)||code(p).toLowerCase().includes(q)||((p.tags||[]) as string[]).some(t=>t.toLowerCase().includes(q));
let redrawPeople:(()=>void)|null=null;
/** Redraw the open People view after its find, group or sort changed (no reload). */
export function refreshPeople(){redrawPeople?.();}
// Rotations and protected time: one read per account, days in view and department input and availability revisions (a
// saved rotation or protected time bumps one), kept across redraws of the same days.
let rotationCache:{key:string;read:Promise<Map<string,TimelineItem[]>>}|null=null;
onSessionReset(()=>{rotationCache=null;});

// Wishes to work (on duty, a wanted duty) and wishes for time off (a day off, a duty to avoid) are marked apart.
const WISH_TONE=(kind:string)=>['prefer_on','prefer_shift_type'].includes(kind)?'on':'off';
/** Leave and wishes on a person × day grid (D80): People × Days (its Layers switch) and the codes/counts grid (the view's
 *  Leave and wishes property). Leave comes from recorded availability, never a private reason, read once per availability
 *  revision; a cell drawn before it arrives is marked when it does (even while the page is still built off-screen; a page
 *  that was left had this read aborted, so nothing stale is marked). Wishes are the rota's own. `wish` before a cell's
 *  chips, `leave` after them (it adds the leave to their names). Auditors and programme leads may not read availability. */
export function leaveLayer(ctx:Context,data:WorkspaceData,key:Legend,zone:string,days:string[],on:boolean,hooks:Pick<WeekHooks,'leaveReady'>){
  const mayRead=on&&!!days.length&&ctx.permits(CAPABILITY.STAFF,CAPABILITY.COORDINATOR,CAPABILITY.APPROVER);
  type DatedLeave={row:AvailabilityListItem;first:string;last:string};
  const leaveOf=new Map<string,DatedLeave[]>();
  const cells:{cell:HTMLElement;pid:string;day:string}[]=[];
  // The day's leave: a blocking entry first; leave whose type does not block duties is shown apart, never as blocking.
  const awayOn=(away:DatedLeave[],d:string)=>{const on=away.filter(a=>a.first<=d&&d<=a.last);
    return (on.find(a=>a.row.counts_as_unavailable)||on[0])?.row;};
  // Its type shows as far as the department's leave setting allows (findings.ts leaveTypeName).
  const markLeave=(cell:HTMLElement,a:Row)=>{
    const block=a.counts_as_unavailable!==false,name=leaveTypeName(a);
    const words=block?'On leave or away'+(name?' · '+name:''):`${name||'Leave'} · does not block duties`;
    cell.classList.add(block?'leave':'leave-soft');cell.setAttribute('data-tip',words);
    cell.querySelector(':scope>.pg-rot')?.remove();  // a rotation is named only on a day with no leave (rotationLayer)
    // The cell is the drawn mark (its pattern), stamped as its key entry (dom.ts legend `mark`).
    if(block)key.mark(cell,'leave',el('span',{class:'pg-leave-key','aria-hidden':'true'}),'Leave or away');else key.mark(cell,'leave-soft',el('span',{class:'pg-leave-key soft','aria-hidden':'true'}),'Leave that does not block duties');
    const chips=cell.querySelectorAll('.pg-chip');chips.forEach(c=>c.setAttribute('aria-label',c.getAttribute('aria-label')+' · '+(block?'on leave'+(name?' ('+name+')':''):words)));
    const label=cell.getAttribute('aria-label');
    if(label)cell.setAttribute('aria-label',label+' · '+words);
    else if(!chips.length)cell.prepend(el('span',{class:'sr-only'},words));};
  // A failed read says so beside the grid with Retry (unmarked cells would read as available); it is never cached. A
  // session change or a page left stays silent.
  const status=el('div',{class:'pg-leave-status','data-export-skip':''});
  const apply=(r:AvailabilityList)=>{
    for(const row of r.availability){if(row.retracted)continue;
      let away=leaveOf.get(row.person_id);if(!away)leaveOf.set(row.person_id,away=[]);
      away.push({row,first:toLocal(row.start,zone).slice(0,10),last:toLocal(new Date(Date.parse(row.end)-1).toISOString(),zone).slice(0,10)});}
    if(r.availability_partial)status.replaceChildren(note(TERMS.leaveIncomplete,'warning'));
    for(const {cell,pid,day} of cells){const away=leaveOf.get(pid),a=away&&awayOn(away,day);if(a)markLeave(cell,a);}};
  const read=async():Promise<boolean>=>{
    status.replaceChildren();
    try{
      const loaded=scheduleLeave(ctx.me,days[0],addDays(days.at(-1)!,1),data);
      const r=loaded.data??await loaded.p;
      apply(r);
      return r.availability_partial;
    }catch(e){
      if(!sessionChanged(e))status.replaceChildren(readFailed('leave',e,read,'leave','People may show as available.'));
      return true;
    }
  };
  if(mayRead)hooks.leaveReady=read();
  const wishesOf=new Map<string,Row[]>();for(const x of on?data.wishes||[]:[])wishesOf.set(x.person_id,[...(wishesOf.get(x.person_id)||[]),x]);
  return {
    /** Where incomplete or failed leave reads are said, beside the grid. */
    status,
    clear:()=>{cells.length=0;},
    /** A staff wish on this day: a small corner mark (kept by auto-schedule when it can; hover for what was asked). */
    wish(cell:HTMLElement,pid:string,d:string){
      const wished=(wishesOf.get(pid)||[]).filter(x=>x.first_day<=d&&d<=x.last_day);if(!wished.length)return;
      const text='Wish: '+wished.map(x=>wishWords(x,ctx.catalogues.assignment_types||[])).join('; ');
      const mark=el('span',{class:'pg-wish '+wished[0].kind,role:'img','aria-label':text,'data-tip':text});
      // One corner mark stands for every wish of the day: stamped as each tone's entry.
      for(const x of wished)key.mark(mark,'wish:'+WISH_TONE(x.kind),el('span',{class:'pg-wish-key '+x.kind,'aria-hidden':'true'}),WISH_TONE(x.kind)==='on'?'Wish to work':'Wish for time off',1);
      cell.append(mark);},
    /** The same person and day can appear in several expanded groups. */
    leave(cell:HTMLElement,pid:string,day:string){if(!on)return;cells.push({cell,pid,day});
      const away=leaveOf.get(pid),a=away&&awayOn(away,day);if(a)markLeave(cell,a);},
  };
}

/** Rotations and protected time on People × Days (its Rotations layer, on by default): the person timeline's rotation and
 *  protected-time items (GET /api/timeline, scoped by the server to whom the reader may see). A day with no duty and no
 *  leave names the rotation (its type's short name, the full name read out); protected time is an outlined PT chip on any
 *  day, under the day's duties. A cell drawn before the read lands is marked when it does. `draw` after the cell's chips
 *  and leave. */
export function rotationLayer(ctx:Context,key:Legend,days:string[],on:boolean){
  // The person timeline answers staff (themselves) and team readers; another role draws no rotations.
  const mayRead=on&&!!days.length&&ctx.permits(CAPABILITY.STAFF,CAPABILITY.COORDINATOR,CAPABILITY.APPROVER,CAPABILITY.ADMIN,CAPABILITY.AUDITOR,CAPABILITY.PROGRAMME_LEAD);
  const o=ctx.me.organisation,start=days[0],end=mayRead?addDays(days.at(-1)!,1):'';
  const cacheKey=`${ctx.me.identity_id}|${start}|${end}|${o.input_revision}|${o.availability_revision}`;
  const cells:[HTMLElement,string,string][]=[];
  let items:Map<string,TimelineItem[]>|null=null;
  const shortOf=new Map((ctx.catalogues.rotation_types||[]).map(r=>[r.id,r.short_name as string|undefined]));
  const covers=(x:TimelineItem,d:string)=>x.starts_on<=d&&(!x.ends_on||d<x.ends_on);
  const mark=(cell:HTMLElement,pid:string,d:string)=>{
    const mine=(items?.get(pid)||[]).filter(x=>covers(x,d));
    const kept=mine.filter(x=>x.kind==='protected_time').map(x=>x.label).filter(x=>x&&x!=='Protected time');
    if(mine.some(x=>x.kind==='protected_time')){const words=['Protected time',...new Set(kept)].join(' · ');
      cell.append(key.mark(el('span',{class:'pg-pt',role:'img','aria-label':words,'data-tip':words},'PT'),'pt',el('span',{class:'pg-pt','aria-hidden':'true'},'PT'),'Protected time',2));}
    const r=mine.find(x=>x.kind==='rotation');
    if(!r||cell.querySelector(':scope>.pg-chip')||cell.classList.contains('leave')||cell.classList.contains('leave-soft'))return;
    const short=shortOf.get(String(r.details?.rotation_type_id))||r.label,words='Rotation · '+r.label;
    cell.prepend(key.mark(el('span',{class:'pg-rot',role:'img','aria-label':words,'data-tip':words},short),'rot:'+short,el('span',{class:'pg-rot','aria-hidden':'true'},short),short===r.label?'Rotation':words,2));};
  // Every page of people the reader may see (the server's pages hold up to 200).
  const page=(offset:number,into:Map<string,TimelineItem[]>):Promise<Map<string,TimelineItem[]>>=>get<TimelineResponse>(`/api/timeline?start=${start}&end=${end}&layers=rotation,protected_time&limit=200&offset=${offset}`)
    .then(r=>{for(const p of r.people)into.set(p.id,p.items);return r.has_more&&r.people.length?page(offset+r.people.length,into):into;});
  // A failed read says so beside the grid with Retry; it is never cached. A session change or a page left stays silent.
  const status=el('div',{class:'pg-rot-status'});
  const read=()=>{status.replaceChildren();
    if(rotationCache?.key!==cacheKey)rotationCache={key:cacheKey,read:page(0,new Map())};
    const held=rotationCache;
    void held.read.then(m=>{items=m;for(const [cell,pid,d] of cells)mark(cell,pid,d);},
      e=>{if(rotationCache===held)rotationCache=null;if(!sessionChanged(e))status.replaceChildren(readFailed('rotations',e,read,'rotations','Rotations and protected time may be missing.'));});};
  if(mayRead)read();
  return {status,clear:()=>{cells.length=0;},
    /** This person's rotation and protected time on this day, now and when the read lands. */
    draw(cell:HTMLElement,pid:string,d:string){if(!mayRead)return;cells.push([cell,pid,d]);if(items)mark(cell,pid,d);}};
}

/** People view: one row per person across the rota, grouped by rank, with leave, rule issues and the view's totals
 *  (Hours by default) against the person's quotas. */
export function peopleTimeline(ctx:Context,data:WorkspaceData,visible:Row[],hooks:Pick<WeekHooks,'name'|'code'|'details'|'view'|'menu'|'onShowAll'|'leaveReady'>,filtered:boolean,range?:string[]){
  const zone=ctx.me.organisation.timezone,w=data.workspace;
  const root=el('div',{class:'ppl'});
  // The view's range (one page of days); without one, the whole rota up to 62 days.
  const days:string[]=range?[...range]:[];if(!range)for(let d=String(w.starts_on).slice(0,10);d<String(w.ends_on).slice(0,10)&&days.length<62;d=addDays(d,1))days.push(d);
  // Each duty says what the view's properties say (the one item renderer); a grid cell starts from the code alone.
  const props=propertiesOf(weekView.props,'chip'),pairs=showPairs('chip');
  const today=toLocal(new Date().toISOString(),zone).slice(0,10);
  const byPerson=new Map<string,{shift:Row;p:Row}[]>();
  for(const s of visible)for(const p of s.participants){if(!byPerson.has(p.person_id))byPerson.set(p.person_id,[]);byPerson.get(p.person_id)!.push({shift:s,p});}
  // A person's must-fix findings on a session, as the one issue item (issue_marker.ts; UIUX-AUDIT L5: no "!" chip of its own).
  const issues=new Map<string,Row[]>();for(const f of (w.validation?.findings||[]) as unknown as Row[])if(f.person_id&&f.shift_id&&f.severity==='error'){const k=f.person_id+':'+f.shift_id;issues.set(k,[...(issues.get(k)||[]),f]);}
  // A breach of the person's own rule (a quota) with its cause: said on their row in words, the cause on hover and in
  // the rules panel the row opens (findings.ts causeText).
  const breaches=new Map<string,string[]>();
  for(const f of (w.validation?.findings||[]) as unknown as Row[])if(f.person_id&&!f.shift_id&&f.cause){const t=causeText(f);breaches.set(f.person_id,[...new Set([...(breaches.get(f.person_id)||[]),t])]);}
  const breachMark=(list:string[])=>key.mark(el('span',{class:'pg-breach',role:'img','aria-label':'Rule breach: '+list.join('; '),'data-tip':list.join(' · ')},icon('alert'),'Breach'),
    'breach',el('span',{class:'pg-breach lg-mark','aria-hidden':'true'},icon('alert'),'Breach'),'Breach of their own rule (hover for the cause)');
  // The view's totals after the days, in its order; one whose time of day or duty type is gone is not drawn.
  const src={times:timesOfDay(ctx.me.department),types:ctx.catalogues.assignment_types||[]};
  const totals=totalsOf(weekView.totals).filter(t=>t.on&&totalName(t.key,src)),withHours=totals.some(t=>t.key==='hours');
  const quotas=w.validation?.quota_report?.rows||[];
  const current=(r:Row)=>(!r.starts_on||r.starts_on<=days.at(-1)!)&&(!r.ends_on||r.ends_on>days[0]);
  const roleRow=(pid:string)=>{const m=(ctx.catalogues.memberships||[]).find(r=>r.person_id===pid&&current(r));return m?(ctx.catalogues.categories||[]).find(c=>c.id===m.category_id):undefined;};
  const rankOf=(pid:string)=>roleRow(pid)?labelOf(roleRow(pid)):'No rank';
  // A rank group's band is its rank's one tint (C21), the same key entry as Colour by Rank (c:r:, colourRule); other groups are neutral.
  const groupRank=new Map<string,string>();
  // `only`: the sessions of one supervision team (Group by Supervision team counts each team's own duties).
  const hoursOf=(pid:string,only?:Set<string>)=>totalCount('hours',(byPerson.get(pid)||[]).filter(x=>!only||only.has(x.shift.id)),zone,src.times);
  // The key lists the duty codes and marks the drawn rows show (collapsed groups and search change it).
  const key=legend('Duty key'),colours=colourRule(ctx,days,key);
  const gridWrap=el('div',{class:'week-scroller',tabindex:0,'aria-label':'People timeline · scrollable'});
  root.append(gridWrap,key.root);

  // Leave and wishes (the Layers switch here): one helper with the codes/counts grid (leaveLayer).
  const layer=leaveLayer(ctx,data,key,zone,days,state.leave,hooks);gridWrap.before(layer.status);
  const placed=rotationLayer(ctx,key,days,state.rotations);gridWrap.before(placed.status);

  // Schedule: the days around the draft are the published layer (grey); an accent edge marks where the draft starts.
  const ctxCls=(d:string)=>data.context?((d<w.starts_on||d>=w.ends_on)?' sd-ctx':'')+(d===w.starts_on?' sd-edge':''):'';
  let drawSerial=0;
  // The group whose toggle was just pressed: its redrawn toggle takes the focus back (unless the person moved it).
  let refocus='';
  // Each session's local day, once per draw (it was worked out per person and day).
  const days0=new Map<Row,string>(),dayOf=(s:Row)=>{let d=days0.get(s);if(!d){d=toLocal(s.start,zone).slice(0,10);days0.set(s,d);}return d;};
  // The planner opens the person on that session in its one panel (REQ-PANEL); a published session around the draft
  // opens read-only, as the Week and Timeline grids do (one session panel, never a second card).
  const openDuty=(e:MouseEvent,shift:Row,p:Row)=>{if(!shift.context&&addsToSelection(e)){selectSession(shift);return;}if(!shift.context&&openAssignment(shift,p.id))return;(shift.context?hooks.view||hooks.details:hooks.details)(shift);};
  function draw(){
    const jobs:(()=>void)[]=[];
    let want:HTMLElement|null=null;
    const settle=()=>{if(!want?.isConnected)return;const a=document.activeElement;if(!a||a===document.body)want.focus({preventScroll:true});want=null;};
    const q=state.find.trim().toLowerCase();
    // Everyone by id, once per draw: team heads and trainees' supervisors are named from it (not a scan per duty).
    const personById=new Map(ctx.catalogues.people.map(p=>[p.id,p]));
    let people=ctx.catalogues.people.filter(p=>byPerson.has(p.id)||(!filtered&&p.active!==false));
    if(q)people=people.filter(p=>findsPerson(p,q,hooks.code));
    // A trainee's recorded supervisor on the same session (never rank or team lead).
    const leadOf=(shift:Row,p:Row)=>p.participation==='trainee'&&p.supervisor_person_id&&(shift.participants as Row[]).some(x=>x.person_id===p.supervisor_person_id)?personById.get(p.supervisor_person_id):undefined;
    // The view's names: only people whose labels clash among the rows shown expand (person_label.ts distinctNames); on
    // paper, among the supervisors its duties name too, so a supervisor reads the same on every duty and on their row.
    // A duty's supervisor line is their name only (the label without contact parts); clashes are read in that label for
    // the rows too, so the row and the line expand alike, and the row keeps the whole label.
    const leads=weekView.forPrint&&pairs?people.flatMap(x=>(byPerson.get(x.id)||[]).map(d=>leadOf(d.shift,d.p))):[];
    const nameFn=weekView.forPrint?paperLabels:distinctNames;
    const all=[...people,...leads],bare=withoutContact(),leadName=nameFn(all,bare);
    const hours=new Map(people.map(p=>[p.id,hoursOf(p.id)])),named=nameFn(all,undefined,leads.length?bare:undefined);
    people.sort((a,b)=>state.sort==='name'?fullNameOf(a).localeCompare(fullNameOf(b)):state.sort==='name-desc'?fullNameOf(b).localeCompare(fullNameOf(a)):state.sort==='hours-asc'?hours.get(a.id)!-hours.get(b.id)!:hours.get(b.id)!-hours.get(a.id)!);
    const groups=new Map<string,Row[]>(),groupName=new Map<string,string>();
    // Supervision teams (CA-03) come from each assignment's recorded supervisor on that same session (planner_teams.ts
    // teamOf): a trainee supervised by B one day and C the next is in both teams, each with only its own duties. Team
    // lead and rank never imply supervision. `scoped`: a person's sessions within one team.
    const NONE='No named supervision',scoped=new Map<string,Set<string>>();
    const teamsOf=(pid:string)=>{const keys:string[]=[];
      for(const {shift,p} of byPerson.get(pid)||[]){const lead=teamOf(shift.participants as Row[],p),k=lead?'team:'+lead:NONE;
        if(!groupName.has(k))groupName.set(k,lead?fullNameOf(personById.get(lead))||'Named supervisor':NONE);
        if(!keys.includes(k))keys.push(k);const at=k+'|'+pid;if(!scoped.has(at))scoped.set(at,new Set());scoped.get(at)!.add(shift.id);}
      return keys.length?keys:[NONE];};
    for(const p of people){const keys=state.group==='rank'?[rankOf(p.id)]:state.group==='team'?teamsOf(p.id):state.group==='tag'?(((p.tags||[]) as string[]).length?[(p.tags as string[])[0]]:['No tag']):['Everyone'];for(const k of keys){if(!groups.has(k)){groups.set(k,[]);groupRank.set(k,state.group==='rank'?roleRow(p.id)?.id||'':'');}groups.get(k)!.push(p);}}
    const nameOfGroup=(k:string)=>groupName.get(k)||k;
    // One team's sessions of a person (null: all of them, every grouping but Supervision team).
    const onlyIn=(k:string,pid:string)=>state.group==='team'?scoped.get(k+'|'+pid)||new Set<string>():null;
    layer.clear();placed.clear();key.clear();
    // Row height › Same for every row: one line per cell, a day's further duties behind "+n"; print always fits content.
    const uniform=weekView.sameRows&&!weekView.forPrint;
    const grid=el('div',{class:'people-grid'+(uniform?' uniform':''),role:'grid','aria-label':'Duties by person and day'});grid.style.setProperty('--days',String(days.length));
    grid.style.setProperty('--totals',String(totals.length));grid.classList.toggle('no-totals',!totals.length);
    const totalClass=(key:string)=>key==='hours'?'pg-hours':'pg-tot';
    // A chip is its duty type's code and hue, and Colour by's entry (dom.ts legend): one stamp for this grid's own chips and
    // the live auto-schedule view's (LiveHost.stamp; null: an open place), so a live chip is keyed like a drawn one.
    const stampChip=(n:Element,shift:Row,pid:string)=>{const code=weekView.colourBy==='type'?dutyColour(shift):'slate';
      key.mark(n,'t:'+shift.assignment_type_id,el('span',{class:`pg-chip duty-${code}`,'aria-hidden':'true'},sessionCode(ctx,shift)),shift.type_snapshot.name,0);
      colours.codeMark(shift,n);return weekView.colourBy==='type'?code:colours.seenChip(shift,pid,n);};
    const openKey=(n:Element)=>markOpen(key,n,el('span',{class:'pg-chip pg-open lg-mark','aria-hidden':'true'},el('b',{},'+1')));
    const shiftOf=new Map(data.shifts.map(x=>[x.id,x]));
    const placeOf=new Map((ctx.catalogues.locations||[]).map(l=>[l.id,l]));  // each chip names its place (QA-127a)
    hostLegend(grid,key);  // the rule map's exception marks in this grid are this key's entries
    (grid as LiveHost).stamp=(n,s,p)=>{if(s===null){openKey(n);return;}const x=shiftOf.get(s);if(x)stampChip(n,x,p);};
    grid.append(el('div',{class:'pg-row pg-head',role:'row'},el('div',{class:'pg-name',role:'columnheader'},plural(people.length,'person','people')),
      ...days.map(d=>{const we=isWeekend(d);return tag((n=>(we&&markWeekend(key,n),d===today&&markToday(key,n),n))(el('div',{class:'pg-day'+(we?' weekend':'')+(d===today?' today':'')+ctxCls(d),role:'columnheader','aria-label':formatDate(d,zone)},el('small',{},new Intl.DateTimeFormat('en-GB',{weekday:days.length>10?'narrow':'short',timeZone:'UTC'}).format(new Date(d+'T12:00:00Z'))),el('span',{},String(Number(d.slice(8)))))),{kind:'day',label:dayTitle(d),day:d,days:[d],shifts:visible.filter(s=>toLocal(s.start,zone).slice(0,10)===d).map(s=>s.id)},{pin:true});}),
      ...totals.map(t=>el('div',{class:totalClass(t.key),role:'columnheader'},totalName(t.key,src)))));
    scheduleWidths(grid,{row:grid.querySelector<HTMLElement>(':scope>.pg-head>.pg-name'),col:grid.querySelector<HTMLElement>(':scope>.pg-head>.pg-day'),colKey:'date'});
    // Open places, a row under the dates: where a place filled by auto-schedule visibly comes from (dashed, as the
    // Week view's "+ 1 open place"). Only while some day has one.
    const cover=coverOf(data),open=new Map<string,number>();
    for(const s of visible)if(!s.context&&!s.cancelled){const n=openPlaces(cover.get(s.id));if(n)open.set(dayOf(s),(open.get(dayOf(s))||0)+n);}
    if(open.size)grid.append(el('div',{class:'pg-row pg-open-row',role:'row'},el('div',{class:'pg-name',role:'rowheader'},el('strong',{class:'truncate'},'Open places')),
      ...days.map(d=>{const n=open.get(d)||0;return el('div',{class:'pg-cell'+ctxCls(d),role:'gridcell','data-day':d,...(n?{'aria-label':`${n} open place${n>1?'s':''}`}:{})},
        n?openKey(el('span',{class:'pg-chip pg-open','data-open':n,'aria-hidden':'true'},el('b',{},'+'+n))):'');}),...totals.map(t=>el('div',{class:totalClass(t.key),role:'gridcell'}))));
    if(!people.length)grid.append(el('div',{class:'wk-empty'},empty(q?'No one matches':filtered?'Hidden by filters':'No people in this view',q?'Try another name, code or tag.':filtered?'People here do not match the filters or search.':'Nobody works these days.',filtered&&hooks.onShowAll?button('Show all',hooks.onShowAll,'secondary'):null,filtered?'filter':'people')));
    for(const [name,list] of [...groups.entries()].sort((a,b)=>nameOfGroup(a[0]).localeCompare(nameOfGroup(b[0])))){
      const scopeOf=(pid:string)=>onlyIn(name,pid),hoursIn=(pid:string)=>{const only=scopeOf(pid);return only?hoursOf(pid,only):hours.get(pid)!;};
      const shut=state.collapsed.has(name),total=list.reduce((a,p)=>a+hoursIn(p.id),0);
      if(state.group!=='none'){
        const rank=groupRank.get(name)||'',hue=rank?rankColour(rank):'';
        const t=el('button',{type:'button',class:'wk-toggle','aria-expanded':String(!shut)},icon(shut?'chevronRight':'chevronDown'),hue?el('span',{class:`wk-swatch duty-${hue}`,'aria-hidden':'true'}):null,el('strong',{class:'truncate'},nameOfGroup(name)),el('span',{class:'wk-count'},`${plural(list.length,'person','people')}${withHours?` · ${Math.round(total)} h`:''}`));
        t.addEventListener('click',()=>{shut?state.collapsed.delete(name):state.collapsed.add(name);refocus=name;draw();});
        const head=el('div',{class:'pg-row pg-group',role:'row'},hue?key.mark(el('div',{class:`pg-group-head wk-group-head duty-${hue}`,role:'rowheader'},t),'c:r:'+rank,'duty-'+hue,nameOfGroup(name),0):el('div',{class:'pg-group-head wk-group-head',role:'rowheader'},t));
        jobs.push(()=>{grid.append(head);if(refocus===name){refocus='';want=t;}});
        if(shut)continue;
      }
      for(const person of list)jobs.push(()=>{
        const only=scopeOf(person.id),mine=(byPerson.get(person.id)||[]).filter(x=>!only||only.has(x.shift.id));
        // A team's row counts that team's duties only, so the person's whole-rota quotas are not set against it.
        const part=!!only&&only.size<(byPerson.get(person.id)||[]).length;
        // A tag chip's words are its whole meaning (its hue only repeats the tag): no key entry of its own.
        const tags=((person.tags||[]) as string[]).slice(0,2).map(t=>{const c=tagChip(t);c.dataset.lgSelf='';return c;});
        // Colour by person: the dot is that hue's mark (Colour by person reads no session).
        const dot=weekView.colourBy==='person'?el('span',{class:'person-dot','aria-hidden':'true'}):null;dot?.classList.add('duty-'+colours.seenChip({} as Row,person.id,dot));
        const row=el('div',{class:'pg-row person-group',role:'row','data-row-person':person.id},attachMenu(tag(el('div',{class:'pg-name',role:'rowheader'},el('strong',{class:'truncate',title:fullNameOf(person)},dot,named(person)),
          el('small',{class:'truncate'},breaches.has(person.id)?breachMark(breaches.get(person.id)!):'',hooks.code(person),...tags)),{kind:'person',person:person.id,label:fullNameOf(person),sub:[rankOf(person.id),hooks.code(person)].join(' · '),days,shifts:mine.map(x=>x.shift.id)},{pin:true}),hooks.menu,{person_id:person.id,day:days[0]},'Actions for '+fullNameOf(person)));
        const onDay=new Map<string,typeof mine>();for(const x of mine){const d=dayOf(x.shift);onDay.set(d,[...(onDay.get(d)||[]),x]);}
        for(const d of days){
          const items=onDay.get(d)||[],more=uniform&&items.length>1;
          const cell=el('div',{class:'pg-cell'+ctxCls(d)+(more?' two':''),role:'gridcell','data-day':d});
          layer.wish(cell,person.id,d);
          for(const {shift,p} of more?items.slice(0,1):items){
            const problem=(issues.get(person.id+':'+shift.id)||[]).map(f=>findingIssue(f));
            // A trainee on the same session as their named supervisor is paired: with Supervision teams on, ↳ and the
            // supervisor's code (paper: their name, on a line of its own); its accessible name and card always say who.
            const trainee=p.participation==='trainee',lead=leadOf(shift,p);
            const parts=itemParts(ctx,shift,person.id,zone,props,{only:ITEM_DRAWS.chip}),words=itemWords(parts);
            if(itemSaysWords(parts))grid.classList.add('it-words');  // what is drawn decides, never the property alone
            const chip=el('button',{type:'button','data-session':shift.id,'data-person':person.id,class:`pg-chip${shift.cancelled?' cancelled':''}${shift.context?' sd-greychip':''}${trainee&&!lead?' alone':''}`,
              'aria-label':`${fullNameOf(person)} · ${shift.type_snapshot.name}${shift.cancelled?' · cancelled':''}${parts.some(x=>x.key==='location')?'':' · '+labelOf(placeOf.get(shift.location_id))} · ${formatDate(shift.start,zone)} ${formatTime(p.start,zone)}–${formatTime(p.end,zone)}${lead?' · with '+fullNameOf(lead):trainee?' · without their supervisor':''}${words.length?' · '+words.join(' · '):''}${problem.length?' · '+issueLabel(problem):''}`},
              // The view's properties in its order and form (TL and OT as the key's tags by default); the head in bold.
              ...itemNodes(parts,key,x=>x===itemHead(parts)?'pg-chip-head':x.key==='time'?'pg-chip-time':'pg-chip-meta',{head:true}),...(lead&&pairs?[key.mark(el('span',{class:'pr'},'↳ '+(weekView.forPrint?leadName(lead):hooks.code(lead))),'pair',el('span',{class:'vs-pair','aria-hidden':'true'},'↳'),'On the same session as their supervisor',1)]:[]));
            // The chip is the drawn mark of its code, its hue and each state it shows (dom.ts legend `mark`).
            chip.classList.add('duty-'+stampChip(chip,shift,person.id));
            // The shared issue marker (D78) at the chip's end, drawn inside it (the chip says the words); its key entry is
            // Must fix, and a click on the mark opens its popover.
            const mark=problem.length?issueMarker(problem,{title:fullNameOf(person),inside:true,key}):null;if(mark){chip.append(mark);openMarkerFrom(chip);}
            if(shift.cancelled)key.mark(chip,'closed',el('span',{class:'pg-chip cancelled','aria-hidden':'true'},sessionCode(ctx,shift)),'Session closed');
            if(shift.context)key.mark(chip,'ctx',el('span',{class:'pg-chip sd-greychip lg-mark','aria-hidden':'true'},sessionCode(ctx,shift)),'Published, read-only',4);
            if(trainee&&!lead)key.mark(chip,'alone',el('span',{class:'pg-chip alone','aria-hidden':'true'},'TR'),'Trainee without their supervisor',1);
            tag(chip,{kind:'assignment',person:person.id,shift:shift.id,day:d,label:fullNameOf(person),sub:shift.type_snapshot.name},{own:true});
            hoverCard(chip,()=>[el('div',{class:'hc-head'},el('span',{class:`hc-badge duty-${dutyColour(shift)}`},sessionCode(ctx,shift)),el('div',{},el('strong',{},shift.type_snapshot.name),el('small',{},`${formatDate(shift.start,zone)} · ${formatTime(p.start,zone)}–${formatTime(p.end,zone)} · ${labelOf(ctx.catalogues.locations.find(l=>l.id===shift.location_id))}${lead?' · with '+fullNameOf(lead):''}`))),
              problem.length?issueList(problem,{interactive:false}):el('ul',{class:'hc-lines'},el('li',{class:'hc-line ok'},el('span',{class:'hc-icon'},'✓'),el('span',{},el('strong',{},'No broken rules for this person here')))),
              ...ruleSummary({kind:'assignment',person:person.id,shift:shift.id,day:d,label:fullNameOf(person)})],400);
            chip.addEventListener('click',e=>openDuty(e,shift,p));
            cell.append(chip);
          }
          // "+n" beside the first chip opens the day's duties, each one opening as its chip does. A must-fix on a duty it
          // holds is marked on it, so no conflict hides behind it.
          if(more){
            const m=overflowMore(items.length-1,['duty','duties'],{of:`for ${fullNameOf(person)} on ${formatDate(d,zone)}`,all:items.length,cls:'link-button pg-more',title:'Duties',
              list:()=>items.map(({shift,p})=>{const b=el('button',{type:'button',class:'link-button'},`${shift.type_snapshot.name} · ${formatTime(p.start,zone)}–${formatTime(p.end,zone)}${shift.cancelled?' · cancelled':''}`);
                b.addEventListener('click',e=>openDuty(e,shift,p));return b;})});
            const held=items.slice(1).flatMap(({shift})=>issues.get(person.id+':'+shift.id)||[]).map(f=>findingIssue(f));
            if(held.length){m.append(issueMarker(held,{title:fullNameOf(person),inside:true,key})!);m.setAttribute('aria-label',m.getAttribute('aria-label')+' · '+issueLabel(held));}
            cell.append(key.mark(m,'more',el('b',{class:'pg-more lg-mark','aria-hidden':'true'},'+1'),'More duties',3));
          }
          layer.leave(cell,person.id,d);
          placed.draw(cell,person.id,d);
          row.append(cell);
        }
        for(const t of totals){
          // A total the person has a quota for over these days shows the quota's own count against its amount, with a bar;
          // over its maximum or target, the warning colour and an alert. Otherwise the view's count alone.
          const q=part?undefined:quotaOf(t.key,quotas,person.id,days),over=quotaOver(q),name=totalName(t.key,src);
          const n=q?q.actual:t.key==='hours'?hoursIn(person.id):totalCount(t.key,mine,zone,src.times);
          const bar=q?el('span',{class:'pg-bar'+(over?' over':''),'aria-hidden':'true'},el('span',{})):null;
          (bar?.firstChild as HTMLElement|undefined)?.style.setProperty('--fill',String(Math.min(1,n/Math.max(1e-9,q!.amount))));
          // data-*: the auto-schedule live view moves the hours as duties move (autoschedule_live.ts).
          const cell=el('div',{class:totalClass(t.key)+(over?' over':''),role:'gridcell','data-total':t.key,
            ...(t.key==='hours'?{'data-hours':n,'data-of':q?Math.max(1e-9,q.amount):'','data-target':q?q.amount:''}:{}),
            'aria-label':`${name}: ${totalText(t.key,n)}${q?` of ${q.amount}`:''}${over?' · over target':''}`},
            over?icon('alert'):null,el('span',{},mine.length||q?totalText(t.key,n,q?.amount):'—'),bar);
          if(over)key.mark(cell,'over',el('span',{class:'pg-tot-key','aria-hidden':'true'},icon('alert'),el('span',{class:'pg-bar over lg-bar'},el('span',{}))),'Over target');
          row.append(cell);
        }
        grid.append(row);
      });
    }
    // The first rows draw at once; the rest follow in small batches, so a department-size grid never blocks input
    // for long (one 150-person draw was a ~220 ms task). Paper and CSV copy the grid right after it is drawn: every row at once.
    const step=weekView.forPrint?jobs.length:40;
    const serial=++drawSerial,batch=(from:number)=>{if(serial!==drawSerial)return;for(const job of jobs.slice(from,from+step))job();settle();if(from+step<jobs.length)setTimeout(()=>batch(from+step));};
    batch(0);
    gridWrap.replaceChildren(grid);roving(grid,gridWrap);settle();
  }
  redrawPeople=()=>{if(root.isConnected)draw();};
  draw();
  return root;
}
