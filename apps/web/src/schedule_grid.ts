/** The Schedule grid: any dimension as rows; days, weeks, weekdays, months or another dimension as columns; nested
 *  groups (Group by → Then by), collapsible and saved with the view; cells as items or counts. One renderer for the
 *  Timeline and every Counts layout; its items are the one item renderer's (schedule_item.ts), as every layout's are.
 *  Dimensions: schedule_dimensions.ts. */
import {el,legend,nameByShown,saidBeside,type Legend,LEGEND_ORDER,popover,formatDate,formatTime,toLocal,plural,hoverCard,labelOf,icon,departmentToday} from './dom.js';
import {coverOf,placeRow,groupWay,scheduleWidths,colourRule,type WeekHooks,markWeekend,markToday,roving,attachMenu,openPlaces,markOpen,emptyRow,showPairs,waitMark} from './planner_week.js';
import {dutyColour,weekView,collapsed,shownGroups} from './week_state.js';
import {propertiesOf,sessionCode,shiftPlace,itemParts,itemNodes,itemWords,itemHead,itemSaysWords,ITEM_DRAWS} from './schedule_item.js';
import {leaveLayer,rotationLayer,personBreaches,breachTag,peopleView,findsPerson,tagChips,dutyIssues,dutyProblems,awayProblems,supervisorOn} from './planner_people.js';
import {issueList,findingIssue,carryIssues,type Issue} from './issue_marker.js';
import {tag,addsToSelection,ruleTargetOpen} from './planner_rules.js';
import {openDetails} from './details.js';
import {totalsOf,totalName,totalCount,indexQuotas,quotaOver,totalText,totalLabel} from './planner_totals.js';
import {timesOfDay} from './times_of_day.js';
import {isClosed,staffingTally,staffingWords,placesNumber,findingsNow,outOfDate,checkWords,waitsForCheck,hasCheck,paperCounts} from './planner_logic.js';
import {dimOf,personDim,isTime,dimensionReader,byValue,type Dim,type Column} from './schedule_dimensions.js';
import {bucketsOf,type Bucket} from './schedule_axes.js';
import {scheduleEmpty} from './schedule.js';
import {describePerson,distinctNames,fullNameOf,paperLabels} from './person_label.js';
import type {Context} from './forms.js';
import type {Row,WorkspaceData} from './types.js';
import {clashTag} from './double_booking.js';
import type {LiveHost} from './autoschedule_live.js';
import {groupToggle,empty} from './dom.js';  // a group's header is its toggle (UX › controls S5)
import {overflowMore} from './dom.js';  // the one "+N" (DESIGN D8)

export type Cells='codes'|'counts';
export type Axes={rows:Dim;columns:Column;group:Dim|'none';subgroup:Dim|'none';cells:Cells;/** People rows: only the people this search finds (planner_people.ts findsPerson). */find?:string};
/** Rows drawn at once (planner_people.ts); the rest follow in batches of as many. */
const BATCH=40;

/** One unit of the grid: a session, or one person's duty on it when any axis is a person's (rows, columns or groups). */
type Unit={s:Row;pid:string;day:string};
type Line={key:string;name:string;colour?:string;pid?:string;units:Unit[]};

export function scheduleGrid(ctx:Context,data:WorkspaceData,visible:Row[],days:string[],axes:Axes,weekStart:number,hooks:WeekHooks,window?:{start:string;end:string}|null):HTMLElement{
  const zone=ctx.me.organisation.timezone,key=legend('Key'),cover=coverOf(data),checked=weekView.forPrint?paperCounts(data.workspace,hooks.fresh):hasCheck(data.workspace),colours=colourRule(ctx,days,key);
  const people=new Map(ctx.catalogues.people.map(p=>[p.id,p])),locations=new Map((ctx.catalogues.locations||[]).map(l=>[l.id,l]));
  const dayOf=(s:Row)=>toLocal(s.start,zone).slice(0,10),clock=(iso:string)=>toLocal(iso,zone).slice(11,16),inRange=new Set(days);
  const today=departmentToday(),counts=axes.cells==='counts';
  const old=outOfDate(data.workspace),waiting=(list:readonly Row[],key?:Legend|null)=>{const n=list.filter(s=>!s.context&&old.has(String(s.id))).length;return n?waitMark(data.workspace,key,n):null;};
  const broken=new Set(findingsNow(data.workspace).filter(f=>f.severity==='error'&&f.shift_id).map(f=>f.shift_id));
  const short=(s:Row)=>{const c=cover.get(s.id);return !!c&&(c.open>0||c.available<c.required);};
  // A group or Then by naming the rows' or columns' dimension (an older view) is left out.
  const group=axes.group!=='none'&&axes.group!==axes.rows&&axes.group!==axes.columns?axes.group:null;
  const sub=group&&axes.subgroup!=='none'&&![axes.rows,axes.columns,group].includes(axes.subgroup)?axes.subgroup:null;
  const byPerson=[axes.rows,axes.columns,group,sub].some(k=>!!k&&personDim(k));
  // Published sessions around or under a draft show as grey context chips; they are never counted (the draft's are).
  const kept=visible.filter(s=>inRange.has(dayOf(s))&&!isClosed(s)&&!(counts&&data.context&&s.context)&&(waitsForCheck(data.workspace,s)||(!weekView.onlyOpen||short(s))&&(!weekView.onlyIssues||broken.has(s.id)))),
    shown=window?kept.filter(s=>clock(s.end)>window.start&&clock(s.start)<window.end):kept;
  weekView.outside=window?kept.filter(s=>!s.context&&!shown.includes(s)).map(s=>String(s.id)):null;
  const look=weekView.forPrint||counts&&axes.rows!=='person'&&axes.columns!=='day'?null:weekView.look,table=look?.table;
  // Search in people rows: whom it finds, with or without a duty (as People × Days).
  const q=axes.rows==='person'?(axes.find||'').trim().toLowerCase():'',hits=q?new Set(ctx.catalogues.people.filter(p=>findsPerson(p,q,hooks.code)).map(p=>p.id)):null;
  // Everybody has a row when the view asks for it (on paper too), unless a filter says who is shown; those a search finds, in any grouping.
  const everyone=axes.rows==='person'&&weekView.look?.table?.everyone()&&(hits||!group||personDim(group))?ctx.catalogues.people.filter(p=>p.active!==false&&!p.archived_at&&(!hits||hits.has(p.id))):[];
  // The view's names: only people whose labels clash among those shown expand (paper strips honorifics via paperLabels).
  const named=(weekView.forPrint?paperLabels:distinctNames)([...shown.flatMap(s=>(s.participants as Row[]).map(p=>people.get(String(p.person_id)))),...everyone].filter(p=>!hits||!!p&&hits.has(p.id))),read=dimensionReader(ctx.catalogues,named);
  const units:Unit[]=shown.flatMap(s=>{const day=dayOf(s);return byPerson?(s.participants as Row[]).filter(p=>!hits||hits.has(String(p.person_id))).map(p=>({s,pid:String(p.person_id),day})):[{s,pid:'',day}];});
  const values=(k:Dim,u:Unit)=>read(k,u.s,u.pid,u.day);
  const time=isTime(axes.columns)?bucketsOf(days,axes.columns,weekStart,zone,today):null;
  const colsOf=(u:Unit)=>time?[time.of(u.day)]:values(axes.columns as Dim,u);
  // A session's own values (duty type, service, location) come from every session shown, held or not, so an open duty
  // has its column or row (and an auto-schedule run filling it has a place to show it); a person's need someone on it.
  // Published context sessions are read-only (never filled by a run), so only the draft's count.
  const open:Unit[]=byPerson&&!hits?shown.filter(s=>!s.context).map(s=>({s,pid:'',day:dayOf(s)})):[];
  const columns:Bucket[]=time?time.list:[...new Set([...units,...(personDim(axes.columns)?[]:open)].flatMap(colsOf))].sort(byValue).map(v=>({key:v,head:v,sub:'',label:v,weekend:false}));
  // Group › Then by › row; a unit with several values (two tags) is in each.
  const tree=new Map<string,Map<string,Map<string,Line>>>();
  const put=(u:Unit,held:boolean,at='')=>{for(const g of at?[at]:group?values(group,u):[''])for(const sg of sub&&!at?values(sub,u):[''])
    for(const r of axes.rows==='person'?[u.pid]:values(axes.rows,u)){
      let a=tree.get(g);if(!a)tree.set(g,a=new Map());let b=a.get(sg);if(!b)a.set(sg,b=new Map());
      let l=b.get(r);if(!l)b.set(r,l={key:r,name:axes.rows==='person'?named(people.get(r)):r,...(axes.rows==='type'?{colour:dutyColour(u.s)}:{}),...(axes.rows==='person'?{pid:r}:{}),units:[]});
      if(held)l.units.push(u);
    }};
  for(const u of units)put(u,true);
  // A person with no duty is in the groups of their own values; under groups of sessions, in one of its own.
  const held=new Set(units.map(u=>u.pid)),apart=group&&!personDim(group)?'No duties':'';
  for(const p of everyone)if(!held.has(p.id))put({s:{participants:[]} as unknown as Row,pid:p.id,day:days[0]},false,apart);
  // With people rows, an open session still opens its group and Then by of session values (a heading and the group's
  // Staffed / needed, no person line), so a run filling it has a heading to add the person under. Other rows of a
  // person's value (rank, programme, tag) would leave an empty heading nothing can fill live, so they get none.
  const openIn=new Map<string,Unit[]>();
  for(const u of open){
    if(![axes.rows,group,sub].some(k=>!!k&&personDim(k))){put(u,false);continue;}
    if(axes.rows!=='person'||group&&personDim(group))continue;
    for(const g of group?values(group,u):['']){
      let a=tree.get(g);if(!a)tree.set(g,a=new Map());let o=openIn.get(g);if(!o)openIn.set(g,o=[]);o.push(u);
      if(sub&&!personDim(sub))for(const sg of values(sub,u))if(!a.has(sg))a.set(sg,new Map());
    }
  }
  // A group the view hides stays away with everybody in it, on paper too: a session both have still stands under the other.
  if(group&&weekView.look?.hides)for(const g of [...tree.keys()])if(weekView.look.hides(g))tree.delete(g);
  const hoursOf=(u:Unit)=>{const p=(u.s.participants as Row[]).find(x=>x.person_id===u.pid);return (Date.parse(p?.end||u.s.end)-Date.parse(p?.start||u.s.start))/36e5;};
  const sumHours=(list:Unit[])=>list.reduce((a,u)=>a+hoursOf(u),0);
  const sessionsOf=(list:Unit[])=>[...new Set(list.map(u=>u.s))];
  weekView.rowPeople=axes.rows==='person'?[...new Set([...tree.values()].flatMap(a=>[...a.values()].flatMap(b=>[...b.keys()].filter(Boolean))))]:null;
  const fill=(list:Row[])=>staffingTally(list.map(s=>cover.get(s.id)),list.length);
  // A count of places the live auto-schedule view keeps up to date: the sessions it adds up.
  const tally=(n:HTMLElement,own:Row[])=>{if(own.length){n.dataset.count='';n.dataset.sessions=own.map(s=>s.id).join(' ');}return n;};
  const rowsWord=dimOf(axes.rows),dimWord=(k:Dim)=>dimOf(k).label;
  const cls=counts?'people-grid tl-grid ct-grid sg-grid':'people-grid tl-grid sg-grid';
  const grid=el('div',{class:cls+(time?'':' sg-cat'),role:'grid','aria-label':`${counts?'Counts':'Timeline'}, ${rowsWord.many} by ${time?axes.columns:dimWord(axes.columns as Dim).toLowerCase()}, ${formatDate(days[0],zone)} to ${formatDate(days.at(-1)!,zone)}`});
  grid.style.setProperty('--days',String(Math.max(1,columns.length)));
  // A weekend or today column's shading is that entry in the key, on its head and every cell (every mark has one).
  const shade=<E extends Element>(n:E,b:Bucket):E=>{if(b.weekend)markWeekend(key,n);if(b.today)markToday(key,n);return n;};
  const ctxCls=(b:Bucket)=>(b.weekend?' weekend':'')+(b.today?' today':'')+(time&&axes.columns==='day'&&data.context&&(b.key<data.workspace.starts_on||b.key>=data.workspace.ends_on)?' sd-ctx':'');
  const dressed=!!table&&!!time&&axes.columns==='day';
  const lastHead=axes.rows==='person'?'Hours':'Total';
  // The new Schedule's people rows end in the view's own totals (as People's do), each against the person's quota.
  const src={times:timesOfDay(ctx.me.department),types:ctx.catalogues.assignment_types||[]};
  const totals=table&&lastHead==='Hours'?totalsOf(weekView.totals).filter(t=>t.on&&totalName(t.key,src)):null;
  const quotaOf=totals?indexQuotas(data.workspace.validation?.quota_report?.rows||[],days,data.workspace):null,breaches=table&&axes.rows==='person'?personBreaches(data.workspace):null;
  /** Draws a person's totals. `n`: what each counts. A row that is one part of the person's duties (a group of sessions)
   *  is not set against their quotas. */
  const drawTotals=(cell:HTMLElement,pid:string,n:Record<string,number>)=>{
    let most=-1,anyOver=false;const said:string[]=[];
    cell.replaceChildren(...totals!.flatMap((t,i)=>{
      const match=group&&!personDim(group)?undefined:quotaOf!(pid,t.key),q=match?.row,over=!!match?.over||quotaOver(q,match?.period?undefined:n[t.key]),own=q&&!match!.period?q.amount:undefined;
      if(over)anyOver=true;if(own!==undefined)most=Math.max(most,Math.min(1,n[t.key]/Math.max(1e-9,own)));
      said.push(totalLabel(totalName(t.key,src),t.key,n[t.key],own,over,q?'':match?.period));
      if(q&&match?.period)said.push(`Rota quota (${match.period}) ${totalText(t.key,q.actual,q.amount)}`);
      return [...(i?[' · ']:[]),el('span',{class:'wg-tot'+(over?' over':'')},totalText(t.key,n[t.key],own))];}));
    if(most>=0){const bar=el('span',{class:'pg-bar'+(anyOver?' over':''),'aria-hidden':'true'},el('span',{}));(bar.firstChild as HTMLElement).style.setProperty('--fill',String(most));cell.append(bar);}
    if(anyOver)cell.prepend(icon('alert'));cell.classList.toggle('over',anyOver);
    nameByShown(cell,said.join(', '));cell.dataset.tip=said.join(' · ');};
  const totalsAt=new WeakMap<HTMLElement,{pid:string;n:Record<string,number>}>();
  const dayCell=(c:Bucket)=>shade(el('div',{class:'pg-day'+ctxCls(c)+(time?'':' sg-cat-head'),role:'columnheader','aria-label':c.label},time?el('small',{},c.head):null,el('span',{class:time?'':'truncate',title:time?undefined:c.label},time?c.sub:c.head)),c);
  grid.append(el('div',{class:'pg-row pg-head'+(dressed?' wk-head':''),role:'row'},el('div',{class:'pg-name',role:'columnheader'},[group&&dimWord(group),sub&&dimWord(sub),rowsWord.label].filter(Boolean).join(' · ')),
    ...columns.map(c=>{
      if(!dressed)return dayCell(c);
      const n=shade(el('div',{class:'pg-day wk-day'+ctxCls(c),role:'columnheader','aria-label':c.label}),c),own=shown.filter(s=>!s.context&&dayOf(s)===c.key),t=fill(own);
      table!.day(n,c.key,checked&&own.length&&weekView.staffing?{have:t.have,need:t.need,short:t.short,over:!t.short&&t.over,pct:t.pct,fix:own.filter(s=>broken.has(s.id)).length,waiting:waiting(own,key)}:null,days.length>7);return n;}),
    el('div',{class:'pg-hours',role:'columnheader'},totals?totals.map((t,i)=>i?totalName(t.key,src).toLowerCase():totalName(t.key,src)).join(' · '):lastHead)));
  scheduleWidths(grid,{row:grid.querySelector<HTMLElement>(':scope>.pg-head>.pg-name'),col:grid.querySelector<HTMLElement>(':scope>.pg-head>.pg-day'),colKey:time?'date':'cell'});
  // A count cell is the drawn mark of what it counts (dom.ts legend `mark`).
  const counted=(n:HTMLElement)=>byPerson?key.mark(n,'duties',el('b',{class:'lg-mark','aria-hidden':'true'},'2'),'Duties',0)
    :checked?key.mark(n,'fill',el('b',{class:'tl-short lg-mark lg-sample','aria-hidden':'true'},'e.g. 2/3'),'Places filled / needed (example; red when short, blue when overfilled)',0)
    :key.mark(n,'sessions',el('b',{class:'lg-mark','aria-hidden':'true'},'3'),'Sessions (places once the rota is checked)',0);
  // Every chip and "+N" opens through one listener on the grid (no listener per cell at department scale).
  const sessions=new Map(shown.map(s=>[String(s.id),s])),more=new WeakMap<HTMLElement,{units:Unit[];title:string}>();
  // The view's properties for a grid cell (the one item renderer): what each chip says, in the view's order and form.
  const props=propertiesOf(weekView.props,'chip'),name=(id:string)=>named(people.get(id));
  const partsOf=(u:Unit)=>itemParts(ctx,u.s,u.pid,zone,props,{only:ITEM_DRAWS.chip,name});
  /** A chip's accessible name (the live auto-schedule view names its chips the same way); its duty type goes in the key,
   *  stamped on `node`, the chip drawn. */
  const chipName=(s:Row,extra:string,clash:boolean,node:Element)=>{
    const enter=(k:string,swatch:HTMLElement,words:string,order:number)=>key.mark(node,k,swatch,words,order);
    // Duty types in the key, each with its code; their hue is the duty type's only when the view colours by it.
    enter('t:'+s.assignment_type_id,el('span',{class:`pg-chip duty-${weekView.colourBy==='type'?dutyColour(s):'slate'}`,'aria-hidden':'true'},sessionCode(ctx,s)),s.type_snapshot.name,weekView.colourBy==='type'?LEGEND_ORDER.colour:LEGEND_ORDER.colour+0.5);
    if(s.context)enter('ctx',el('span',{class:'pg-chip sd-greychip lg-mark','aria-hidden':'true'},sessionCode(ctx,s)),'Published, read-only',LEGEND_ORDER.layer);
    return `${extra}${s.type_snapshot.name}, ${formatDate(s.start,zone)} ${formatTime(s.start,zone)}–${formatTime(s.end,zone)}${clash?', double-booked':''}`;};
  // The new look's duties say what People × Days says of them: a must-fix rule, and a trainee's supervisor.
  const pairs=!!table&&showPairs('chip'),issues=table?dutyIssues(data.workspace):null;
  const issuesOf=(list:Unit[])=>list.flatMap(u=>[...(issues?.get(u.pid+':'+u.s.id)||[]).map(f=>findingIssue(f)),...awayProblems(issues,u.s,u.pid)]);
  const pairOf=(u:Unit)=>{const p=table&&u.pid?(u.s.participants as Row[]).find(x=>x.person_id===u.pid):undefined,lead=p?supervisorOn(u.s,p):'';return {lead:lead?people.get(lead):undefined,alone:p?.participation==='trainee'&&!lead};};
  // What stands for several duties ("+N", "2×M") carries what is wrong with every one, a double booking too: no tag of theirs is drawn.
  const heldIssues=(list:Unit[])=>list.flatMap(u=>dutyProblems(issues,u.s,u.pid));
  const markIssues=(n:HTMLElement,list:Unit[],found:Issue[])=>{const clock=waiting(list.map(u=>u.s),key);
    carryIssues(n,found,{title:fullNameOf(people.get(list[0].pid))||n.getAttribute('aria-label')||'',key,wait:clock&&{mark:clock,words:checkWords(data.workspace).toLowerCase()}});};
  const moreKey=(node:Element)=>{key.mark(node,'more',el('b',{class:'tl-more lg-mark','aria-hidden':'true'},'+2'),'More here: select to see all',3);};
  const cellLabel=new WeakMap<HTMLElement,string>();
  /** `all`: the duties it stands for when they read the same ("2×M"). */
  const chip=(u:Unit,extra='',parts=partsOf(u),all=[u])=>{
    const s=u.s,problem=all.length>1?heldIssues(all):issuesOf(all),clash=clashTag(s,u.pid||undefined),words=itemWords(parts),{lead,alone}=pairOf(u);
    const b=el('button',{type:'button',class:`pg-chip${s.context?' sd-greychip':''}`,'data-session':s.id,'data-person':u.pid},
      ...itemNodes(parts,key,x=>x===itemHead(parts)?'pg-chip-head':x.key==='time'?'pg-chip-time':'pg-chip-meta',{head:true}),problem.some(x=>x.code==='TIME_OVERLAP')?null:clash,
      lead&&pairs?key.mark(el('span',{class:'pr'},'↳ '+hooks.code(lead)),'pair',el('span',{class:'vs-pair','aria-hidden':'true'},'↳'),'On the same session as their supervisor',1):null);
    // The chip is the drawn mark of its code and its hue (dom.ts legend `mark`).
    // The place is in its name unless a shown property says it (QA-127a): a row may be a person, not a place.
    const place=parts.some(x=>x.key==='location')?'':', '+labelOf(locations.get(s.location_id));
    const own=chipName(s,extra,!!clash,b);  // its key entry too, whatever it is called
    b.setAttribute('aria-label',(all.length>1?`${all.length} ${s.type_snapshot.name} sessions, ${extra}`:own+place+(words.length?', '+words.join(', '):''))+(lead?' · with '+fullNameOf(lead):alone?' · without their supervisor':'')+(!s.context&&all.some(x=>x.s.locked)?' · locked':''));
    if(alone){b.classList.add('alone');key.mark(b,'alone',el('span',{class:'pg-chip alone','aria-hidden':'true'},'TR'),'Trainee without their supervisor',1);}
    const c=weekView.colourBy==='type'?dutyColour(s):colours.seenChip(s,u.pid,b);b.classList.add('duty-'+c);colours.codeMark(s,b);table?.chip(b,s,parts.some(x=>x.key==='time'));markIssues(b,all,problem);if(table)nameByShown(b,b.getAttribute('aria-label')!);
    hoverCard(b,()=>[el('div',{class:'hc-head'},el('span',{class:`hc-badge duty-${c}`},sessionCode(ctx,s)),el('div',{},el('strong',{},s.type_snapshot.name),el('small',{},`${formatDate(s.start,zone)} · ${formatTime(s.start,zone)}–${formatTime(s.end,zone)} · ${shiftPlace(ctx,s)}${lead?' · with '+fullNameOf(lead):''}`))),
      ...(problem.length||clash?[issueList(heldIssues(all),{interactive:false})]:[]),
      // One line per cell: the day's protected time, which the chip shows only as its corner.
      ...(b.parentElement?.dataset.pt?[el('p',{class:'hc-pt'},b.parentElement.dataset.pt)]:[])]);
    return b;};
  const openSession=(s:Row)=>s.context?(hooks.view||hooks.details)(s):hooks.open?hooks.open(s):hooks.details(s);
  grid.addEventListener('click',e=>{
    const t=e.target as Element,m=t.closest<HTMLElement>('.sg-more'),c=t.closest<HTMLElement>('[data-session]');
    if(m&&more.has(m)){const {units:list,title}=more.get(m)!;popover(m,panel=>panel.append(el('div',{class:'popover-head'},el('strong',{},title),el('small',{},plural(list.length,'session'))),
      el('ul',{class:'tl-day'},...list.map(u=>el('li',{},chip(u),el('span',{class:'grow'},u.s.type_snapshot.name),el('span',{class:'muted mono'},`${formatTime(u.s.start,zone)}–${formatTime(u.s.end,zone)}`))),...(m.parentElement?.dataset.pt?[el('li',{class:'muted'},m.parentElement.dataset.pt)]:[]))),{label:title,placement:'below'});return;}
    const o=t.closest<HTMLElement>('.pg-open'),day=o?.closest<HTMLElement>('[data-day]')?.dataset.day;if(o&&day){listOpen(o,day);return;}
    const s=c&&sessions.get(c.dataset.session||'');if(s)openSession(s);
  });
  // Rotations and protected time (the view's layer) on a person's day cells, as People × Days draws them.
  const rotations=table&&!counts&&axes.rows==='person'&&axes.columns==='day'&&peopleView.rotations?rotationLayer(ctx,key,days,true):null;
  // Row height › One line: one duty a cell, the day's others behind "+N".
  const uniform=!!table&&!counts&&axes.rows==='person'&&weekView.sameRows;if(uniform)grid.classList.add('uniform');
  // A person's row away from the view is neither styled nor laid out (app.css, far-rows).
  const far=!!table&&axes.rows==='person';if(far)grid.classList.add('far-rows');
  // Leave and wishes (the view's property, D80) on a person's day cells: people rows by day only.
  const leaves=axes.rows==='person'&&axes.columns==='day'&&(table?.leave()||propertiesOf(weekView.props).some(p=>p.key==='leave'&&p.on))?leaveLayer(ctx,data,key,zone,days,true,hooks,rotations?.ptDrawn):null;
  const cell=(list:Unit[],label:string,b:Bucket,pid='')=>{const n=drawCell(list,label,b);if(leaves&&pid){leaves.wish(n,pid,b.key);leaves.leave(n,pid,b.key);}if(pid)rotations?.draw(n,pid,b.key,uniform);return n;};
  const drawCell=(list:Unit[],label:string,b:Bucket)=>{
    const node=shade(el('div',{class:'pg-cell'+(counts?' sg-count':'')+ctxCls(b),role:'gridcell','data-col':b.key}),b);
    cellLabel.set(node,label);
    if(byPerson)node.dataset.units=[...list].sort((x,y)=>String(x.s.start).localeCompare(String(y.s.start))).map(u=>`${u.s.id}~${u.pid}`).join(' ');
    if(!list.length){node.setAttribute('aria-label',`${label}: none`);return node;}
    if(counts){
      counted(node);
      if(byPerson){node.setAttribute('aria-label',`${label}: ${plural(list.length,'duty','duties')}`);node.textContent=String(list.length);return node;}
      const own=sessionsOf(list);
      if(!checked){node.setAttribute('aria-label',`${label}: ${plural(own.length,'session')}`);node.textContent=String(own.length);return node;}
      const t=fill(own),isShort=t.short,isOver=!isShort&&t.over;
      if(isShort)node.classList.add('short');else if(isOver)node.classList.add('over');
      tally(node,own);
      node.textContent=placesNumber(t);node.setAttribute('aria-label',`${label}: ${[placesNumber(t),staffingWords(t,', ')].filter(Boolean).join(', ')}`);if(t.old)node.append(waiting(own,key)!);return node;
    }
    const sorted=[...list].sort((a,b)=>String(a.s.start).localeCompare(String(b.s.start)));
    // Stacked chips, one per thing they say with its count ("2×M"); a repeated one opens the list. Past two, "+N".
    const bySaid=new Map<string,{parts:ReturnType<typeof partsOf>;units:Unit[]}>();
    for(const u of sorted){const parts=partsOf(u),with_=pairOf(u),k=(parts.map(x=>x.key+':'+x.text).join('|')||'t:'+u.s.assignment_type_id)+'|'+(with_.lead?.id||with_.alone);const l=bySaid.get(k);if(l)l.units.push(u);else bySaid.set(k,{parts,units:[u]});}
    const codes=[...bySaid.values()],drawn=codes.length>(uniform?1:2)&&!weekView.forPrint?codes.slice(0,1):codes;  // print shows every one
    for(const {parts,units} of drawn){
      if(itemSaysWords(parts))grid.classList.add('it-words');  // what is drawn decides, never the property alone
      if(units.length===1){node.append(chip(units[0],label+', ',parts));continue;}
      const c=chip(units[0],label,parts,units);c.classList.add('sg-more');
      const head=c.querySelector<HTMLElement>(':scope>b');if(head)head.textContent=`${units.length}×${head.textContent}`;else c.prepend(el('b',{},`${units.length}×`));if(table)nameByShown(c,saidBeside(c)!);
      more.set(c,{units,title:label});node.append(c);
    }
    const rest=codes.slice(drawn.length).flatMap(x=>x.units);
    if(rest.length){
      const m=overflowMore(rest.length,['session','sessions'],{of:`in ${label}`,action:`show all ${sorted.length}`,cls:'link-button tl-more sg-more'});
      moreKey(m);markIssues(m,rest,heldIssues(rest));more.set(m,{units:sorted,title:label});node.append(m);
    }
    return node;};
  // The groups' fill per day: only when rows are people and the group is of sessions (a session's places are no rank's).
  const coverRow=!!time&&axes.rows==='person'&&!(group&&personDim(group))&&weekView.staffing&&!hits;
  const coverLine=(list:Unit[])=>{
    const by=new Map<string,Row[]>();for(const s of sessionsOf(list))if(!s.context){const k=time!.of(dayOf(s));by.set(k,[...(by.get(k)||[]),s]);}
    return el('div',{class:'pg-row tl-cover',role:'row'},el('div',{class:'pg-name',role:'rowheader'},el('small',{},checked?'Staffed / needed':'Sessions')),
      ...columns.map(b=>{const own=by.get(b.key)||[],t=fill(own),isShort=checked&&t.short,isOver=checked&&!t.short&&t.over;
        const n=tally(shade(el('div',{class:'pg-cell sg-count'+(isShort?' short':isOver?' over':'')+ctxCls(b),role:'gridcell','aria-label':`${b.label}: ${!own.length?'no sessions':checked?[placesNumber(t),staffingWords(t,', ')].filter(Boolean).join(', '):plural(own.length,'session')}`},!own.length?'':checked?placesNumber(t):String(own.length)),b),checked?own:[]);
        if(checked&&t.old)n.append(waiting(own,key)!);
        return isShort?key.mark(n,'short',el('b',{class:'tl-short lg-mark','aria-hidden':'true'},'2/3'),'Short of staff',2)
          :isOver?key.mark(n,'over',el('b',{class:'tl-over lg-mark','aria-hidden':'true'},'4/2'),'Overfilled',2):n;}),
      el('div',{class:'pg-hours',role:'gridcell'}));};
  const total=(line:Line)=>{
    if(lastHead==='Hours')return `${Math.round(line.units.reduce((a,u)=>a+hoursOf(u),0))} h`;
    if(byPerson)return String(line.units.length);
    const own=sessionsOf(line.units);return checked?placesNumber(fill(own)):String(own.length);};
  const order=(lines:Line[])=>{
    if(table&&axes.rows==='person'){
      const load=new Map(lines.map(l=>[l.key,{hours:sumHours(l.units),duties:l.units.length}])),by=table.people(id=>load.get(id)!,days[0]);
      return [...lines].sort((a,b)=>by(a.key,b.key));}
    return lines.map(l=>({l,hours:sumHours(l.units),code:l.pid?hooks.code(people.get(l.pid)):''}))
    .sort((a,b)=>(axes.rows!=='person'?0:weekView.sortBy==='hours'?b.hours-a.hours:weekView.sortBy==='code'?a.code.localeCompare(b.code):0)||byValue(a.l.name,b.l.name)).map(x=>x.l);};
  // The new look's first rows draw at once and the rest in batches, as People × Days (planner_people.ts), so a
  // department-size grid never blocks input for long; the head and the open places are drawn before them.
  const jobs:(()=>void)[]=[],add=(job:()=>void)=>{if(table)jobs.push(job);else job();};
  // The later rows go in together: the grid is laid out twice, not once a batch.
  let at=0,mounted=false;const rows:HTMLElement[]=[],addRow=(row:HTMLElement)=>{if(table)rows.push(row);else grid.append(row);};
  const drawNext=(n:number)=>{const first=!at;for(const to=Math.min(jobs.length,at+n);at<to;)jobs[at++]();if(first||at===jobs.length)grid.append(...rows.splice(0));};
  const later=()=>{if(at<jobs.length)setTimeout(()=>{if(root.isConnected)mounted=true;else if(mounted)return;drawNext(BATCH);later();});};
  // A group's heading by its id, with the rows it counts (the live auto-schedule view adds a person's row to them).
  const heads=new Map<string,{keys:Set<string>;count:HTMLElement;/** What its people work, when the rows end in hours. */hours?:{at:HTMLElement;sum:number}}>();
  const hoursWords=(n:number)=>`· ${Math.round(n)} h`;
  const head=(name:string,id:string,keys:Set<string>,level:number,by:Dim,held:Map<string,Map<string,Line>>)=>{
    const shut=collapsed.has(id),sum=totals?.some(x=>x.key==='hours')?sumHours([...held.values()].flatMap(m=>[...m.values()].flatMap(l=>l.units))):null,hours=sum===null?undefined:{at:el('span',{class:'wk-count'},hoursWords(sum)),sum};
    const t=groupToggle(el('strong',{class:'clamp-2',title:name},name),plural(keys.size,rowsWord.one,rowsWord.many),!shut,
      ()=>{shut?collapsed.delete(id):collapsed.add(id);look?.folded?.();root.replaceWith(scheduleGrid(ctx,data,visible,days,axes,weekStart,hooks,window));},
      // A Then-by head says which group it is in: a grid's row heading has no level of its own to carry it.
      {cls:'wk-toggle',extra:[...(hours?[hours.at]:[]),...(level?[el('span',{class:'sr-only'},'in '+id.slice(0,-(name.length+3)))]:[])]});
    look?.heading(t,by,!shut,sessionsOf([...held.values()].flatMap(m=>[...m.values()].flatMap(l=>l.units))));
    // The live auto-schedule view counts rows into an open group's chip (a collapsed group adds none, below).
    heads.set(id,{keys,count:t.querySelector<HTMLElement>('.gt-count')!,hours});
    const row=el('div',{class:'pg-row pg-group'+(level?' sg-sub':''),role:'row','data-group':id},el('div',{class:'pg-group-head wk-group-head',role:'rowheader'},t));add(()=>addRow(row));
    return shut;};
  // The places still open each day, above the people: a count opens its sessions (as People's row says, today's look).
  const openCells=new Map<string,HTMLElement>(),openOf=new Map<string,number>();
  const openOn=(day:string)=>shown.filter(s=>!s.context&&dayOf(s)===day&&openOf.get(s.id));
  const listOpen=(b:HTMLElement,day:string)=>popover(b,panel=>panel.append(el('div',{class:'popover-head'},el('strong',{},'Open places'),el('small',{},formatDate(day,'UTC'))),
    el('ul',{class:'tl-day'},...openOn(day).map(s=>el('li',{},el('button',{type:'button',class:'link-button grow','data-session':s.id},`${s.type_snapshot.name} · ${labelOf((ctx.catalogues.services||[]).find(x=>x.id===s.service_ids?.[0]))||shiftPlace(ctx,s)}`),
      el('span',{class:'muted mono'},`${formatTime(s.start,zone)}–${formatTime(s.end,zone)}`),el('b',{},'+'+openOf.get(s.id)))))),{label:'Open places, '+formatDate(day,'UTC'),placement:'below'});
  const drawOpen=(day:string)=>{
    const node=openCells.get(day);if(!node)return;
    const own=openOn(day),n=own.reduce((sum,s)=>sum+openOf.get(s.id)!,0);
    if(!n){node.replaceChildren();node.setAttribute('aria-label',`${formatDate(day,'UTC')}: no open places`);return;}
    const b=el('button',{type:'button',class:'pg-chip pg-open','data-open':n,'aria-label':`${formatDate(day,'UTC')}: ${plural(n,'open place')}`},el('b',{},'+'+n));
    markOpen(key,b,el('span',{class:'pg-chip pg-open lg-mark','aria-hidden':'true'},el('b',{},'+1')));
    node.replaceChildren(b);node.setAttribute('aria-label',b.getAttribute('aria-label')!);};
  if(table&&axes.rows==='person'&&time&&axes.columns==='day'&&!counts){
    for(const s of shown)if(!s.context){const n=openPlaces(cover.get(s.id));if(n)openOf.set(s.id,n);}
    if(openOf.size){
      grid.append(el('div',{class:'pg-row pg-open-row',role:'row'},el('div',{class:'pg-name',role:'rowheader'},el('strong',{class:'truncate'},'Open places')),
        ...columns.map(c=>{const n=shade(el('div',{class:'pg-cell'+ctxCls(c),role:'gridcell','data-day':c.key}),c);openCells.set(c.key,n);return n;}),el('div',{class:'pg-hours',role:'gridcell'})));
      for(const c of columns)drawOpen(c.key);}}
  // The live auto-schedule view (below) finds a row by its group and key; its last cell carries what it adds up.
  const rowAt=new Map<string,HTMLElement>();
  // Before the row's own listener, which selects it.
  const openPerson=(e:MouseEvent|KeyboardEvent)=>{
    const t=e.target as Element,pid=t.closest('.pg-name')&&!t.closest('button')?t.closest<HTMLElement>('[data-row-person]')?.dataset.rowPerson:'';
    if(!pid||addsToSelection(e)||ruleTargetOpen()||e instanceof KeyboardEvent&&e.key!=='Enter')return;
    e.preventDefault();e.stopPropagation();openDetails({kind:'person',id:pid},{siblings:[...new Set([...grid.querySelectorAll<HTMLElement>(':scope>[data-row-person]')].map(r=>r.dataset.rowPerson!))]});};
  if(table){grid.addEventListener('click',openPerson,true);grid.addEventListener('keydown',openPerson,true);}
  /** A person's name opens their details; with Ctrl, Shift or Select it joins the selection, and while the rules panel is open it is chosen there; their breach of a rule of their own is said on it. */
  const asPerson=(line:Line,node:HTMLElement)=>{
    const p=table&&line.pid?people.get(line.pid):null;if(!p)return node;
    const list=breaches?.get(p.id),code=hooks.code(p);
    node.append(el('small',{class:'truncate'},list?breachTag(key,list):'',line.name.includes(code)?'':code,...tagChips(p)));
    return attachMenu(tag(node,{kind:'person',person:p.id,label:fullNameOf(p),sub:hooks.code(p),days,shifts:sessionsOf(line.units).map(s=>String(s.id))},{pin:true}),hooks.menu,{person_id:p.id,day:days[0]},'Actions for '+fullNameOf(p));};
  const lineRow=(line:Line,id:string)=>{
    const by=new Map<string,Unit[]>();for(const u of line.units)for(const k of colsOf(u))by.set(k,[...(by.get(k)||[]),u]);
    const own=lastHead!=='Hours'&&!byPerson&&checked?sessionsOf(line.units):null;
    const sum=own?fill(own):null;
    const last=el('div',{class:'pg-hours'+(sum?.short?' short':sum&&!sum.short&&sum.over?' over':''),role:'gridcell'},total(line),own&&sum?.old?waiting(own,key):null);
    if(lastHead==='Hours')last.dataset.hours=String(line.units.reduce((a,u)=>a+hoursOf(u),0));
    else if(byPerson)last.dataset.duties=String(line.units.length);
    else if(own)tally(last,own);
    if(totals&&line.pid){
      const duties=line.units.map(u=>({shift:u.s,p:(u.s.participants as Row[]).find(x=>x.person_id===u.pid)||u.s})),n:Record<string,number>={};
      for(const t of totals)n[t.key]=totalCount(t.key,duties,zone,src.times);
      totalsAt.set(last,{pid:line.pid,n});drawTotals(last,line.pid,n);
      if(!duties.length&&!last.querySelector('.pg-bar'))last.textContent='0';}
    const row=el('div',{class:'pg-row'+(table&&line.pid?' person-group':''),role:'row','data-group':id,...(line.pid?{'data-row-person':line.pid}:{})},asPerson(line,el('div',{class:'pg-name'+(line.colour?' duty-'+line.colour:''),role:'rowheader',...(line.colour?{'data-lg-self':true}:{})},line.pid?describePerson(el('strong',{class:'truncate'},line.name),line.pid,fullNameOf(people.get(line.pid))):el('strong',{class:'truncate',title:line.name},line.name))),
      ...columns.map(b=>cell(by.get(b.key)||[],`${line.name}, ${b.label}`,b,line.pid)),last);
    // The room the row takes until it is drawn: its name's lines (tags and a breach wrap to a second), else its fullest day.
    if(far)row.style.setProperty('--row-h',(uniform?33:Math.max((people.get(line.pid!)?.tags||[]).length||breaches?.has(line.pid!)?45:34,...[...by.values()].map(x=>Math.min(x.length,2)*24+5)))+'px');
    rowAt.set(id+'\n'+line.key,row);return row;};
  const lines=(map:Map<string,Line>,id:string)=>{for(const line of order([...map.values()]))add(()=>addRow(lineRow(line,id)));};
  const keysOf=(m:Map<string,Map<string,Line>>)=>new Set([...m.values()].flatMap(x=>[...x.keys()]));
  // Collapse all / Expand all (the toolbar's Group) reach every head drawn here.
  shownGroups.length=0;
  const wanted=group&&look?.groups?.(shown),place=wanted?new Map(wanted.map((name,i)=>[name,i])):null;
  for(const [g,subs] of [...tree.entries()].sort((a,b)=>(place?(place.get(a[0])??1e6)-(place.get(b[0])??1e6):0)||byValue(a[0],b[0],group?groupWay(group):1))){
    if(group){shownGroups.push(g);if(sub)for(const sg of subs.keys())if(sg)shownGroups.push(`${g} › ${sg}`);}
    if(group&&head(g,g,keysOf(subs),0,group,subs))continue;
    if(coverRow)add(()=>addRow(coverLine([...subs.values()].flatMap(m=>[...m.values()].flatMap(l=>l.units)).concat(openIn.get(g)||[]))));
    for(const [sg,map] of [...subs.entries()].sort((a,b)=>byValue(a[0],b[0],sub?groupWay(sub):1))){
      if(sub&&sg&&head(sg,`${g} › ${sg}`,new Set(map.keys()),1,sub,new Map([[sg,map]])))continue;
      lines(map,sub&&sg?`${g} › ${sg}`:g);
    }
  }
  if(hits&&!tree.size)add(()=>addRow(emptyRow(empty('No one matches','Try another name, code or tag.',null,'people'))));
  // The auto-schedule live view's map of this layout (autoschedule_live.ts LiveGrid): the cells a person's duty is drawn
  // in; their first duty in a group adds their row (people rows only).
  (grid as LiveHost).live={ready:()=>drawNext(jobs.length),cover:id=>checked?cover.get(id):undefined,more:moreKey,
    ...(openCells.size?{open:(id:string,n:number)=>{const s=sessions.get(id);if(s){openOf.set(id,n);drawOpen(dayOf(s));}}}:{}),
    ...(totals?{totals:(cell:HTMLElement,duties:number,hours:number)=>{const at=totalsAt.get(cell);if(!at)return;
      if('duties' in at.n)at.n.duties+=duties;if('hours' in at.n)at.n.hours+=hours;drawTotals(cell,at.pid,at.n);
      const id=cell.closest<HTMLElement>('.pg-row')?.dataset.group||'';
      for(const h of new Set([heads.get(id),heads.get(id.split(' › ')[0])]))if(h?.hours){h.hours.sum+=hours;h.hours.at.textContent=hoursWords(h.hours.sum);}}}:{}),
    name:(id,cell,n,chip)=>{const s=sessions.get(id),label=cellLabel.get(cell)||'';if(!s)return label;
      if(n<2)return chipName(s,label+', ',false,chip);chipName(s,'',false,chip);return `${n} ${s.type_snapshot.name} sessions, ${label}`;},
    cells:(id,pid,make)=>{
    const s=sessions.get(id);if(!s||!byPerson||hits&&!hits.has(pid))return [];
    const u={s,pid,day:dayOf(s)},cols=colsOf(u);
    return (group?values(group,u):['']).flatMap(g=>(sub?values(sub,u):['']).flatMap(sg=>{
      const gid=sub?`${g} › ${sg}`:g;
      // shortcut: a group, Then by, row or column of a person's value (rank, programme, tag) nobody shown has yet, and a
      // Then by of session values under a person's group, stay out until Apply redraws the grid; a session's values are
      // drawn from open sessions as columns, rows, and groups and Then by above people rows (`open`), and people rows are
      // added below.
      if(group&&!heads.has(gid)||collapsed.has(g)||sub&&collapsed.has(gid))return [];
      return (axes.rows==='person'?[pid]:values(axes.rows,u)).flatMap(r=>{
        let row=rowAt.get(gid+'\n'+r);
        // shortcut: a person a run adds keeps their plain label until Apply redraws the grid and its clash check.
        if(!row&&make&&axes.rows==='person'){const name=named(people.get(pid));row=lineRow({key:pid,name,pid,units:[]},gid);row.dataset.livePreview='';placeRow(grid,gid,row,name);
          for(const h of [heads.get(g),sub?heads.get(gid):undefined])if(h&&!h.keys.has(pid)){h.keys.add(pid);h.count.textContent=plural(h.keys.size,rowsWord.one,rowsWord.many);}}
        return row?cols.flatMap(k=>{const x=row!.querySelector<HTMLElement>(`:scope>.pg-cell[data-col="${CSS.escape(k)}"]`);return x?[x]:[];}):[];});}));}};
  const body=tree.size||hits
    ?el('div',{class:'week-scroller',tabindex:0,'aria-label':`${counts?'Counts':'Timeline'} · scrollable`},grid)
    :scheduleEmpty('period',{filtered:(hooks.unfiltered||data.shifts).some(s=>inRange.has(dayOf(s))),hooks,published:data.workspace.status==='published'});
  const root=el('div',{class:'tl'+(counts?' ct':'')},...leaves?[leaves.status]:[],...rotations?[rotations.status]:[],body,key.root);
  drawNext(BATCH);later();
  if(tree.size||hits)roving(grid,body);
  return root;
}
