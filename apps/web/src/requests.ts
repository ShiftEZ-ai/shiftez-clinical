import {bidi,keptListFailed,hasAccess,CAPABILITY,capabilityForRole,roleForCapability,departmentToday} from './dom.js';
import {calendarProtectionPanel,runBulk,openChange,ruleReview} from './openers.js';
import {readFailed,alive,unavailableNote,reportError} from './dom.js';  // a failed read: refused (403) or an error with Retry (maintenance)
/** Requests: leave, unavailability, weekly availability, wishes, swaps and other requests in one list with one status flow
 *. Staff see their own; coordinators and approvers review everyone's, waiting
 * first. The list reads GET /api/requests/all (paged and filtered on the server, with each request's schedule impact);
 * every change is an existing command, so rules, audit and Undo are unchanged. */
import {skeleton} from './loading.js';
import {statusLabel,footerStatus,el,icon,button,armed,badge,note,notify,plural,field,area,select,multi,check,withIcon,iconButton,sectionHead,formDialog,confirmAction,
  dateUnits,formatDate,formatTime,formatDay,toLocal,statusBadge,weekdayOptions,labelOf,phoneQuery,showDialog,grants,type IconName,emptyLine,unlinkedEmpty,disabledWhy,FOCUS_CONTROLS,keepFocus} from './dom.js';
import {readOutcome,get,background,command,newest,sessionKey,sessionChanged,holdUndo,onSessionReset,rotaMeta,pageReadSignal} from './api.js';
import {dateRange,dateList,dateValue,lastDayIncluded,lastIncludedDate} from './date_picker.js';
import {dataTable,renderMorePager,openFiltered,tableFilters,tableFiltered,tableAsOf,tableSearch,tableSearchOptions,tableSort,tableServerConditions,type RowAction} from './table_view.js';
import {dockPanel,rowMark,type Dock,type PanelPosition} from './side_panel.js';
import {editRoles,type BulkAction} from './bulk.js';
import {type Context} from './forms.js';
import {availabilityFields,availabilityEditForm} from './leave_forms.js';
import {peopleChoices,REQUEST_FORM_KINDS} from './form_facts.js';
import {wishData,wishFields,wishesPanel,periodName,rotaWish,wishForRota,ROTA_WISH} from './wishes.js';
import {turnaroundNode,turnaroundWords} from './agenda.js';
import {swapActions,swapNext,swapOptions,offerFields,type SwapHistoryEvent} from './governance.js';
import {swapDeclinedBy} from './review_facts.js';
import {addDays} from './planner_logic.js';
import {personRef,fullName,fullNameOf} from './person_label.js';
import {REQUEST_TYPES,TERMS,UNLINKED_STAFF,unlinkedCollectionBlocked,isAbsenceReport,requestTypeWord,requestKindWord,type RequestStage,type RequestType} from './terms.js';
import {REQUEST_SORT_FIELDS,MAX_REQUEST_DECISIONS,type RequestListPage as Page,type RequestListDetail,type RequestWishPoints as WishPoints} from './generated.js';
import {leaveTypeName} from './findings.js';
import {approveWithBalance,loadLeaveBalances} from './leave_balances.js';
import type {Row} from './types.js';
import {mayDecide} from './independence.js';
import {absenceWords} from './published_changes_api.js';
import {formButton,opensForm,moreWords,markFields,weekdayNames,selfApprovedBadge,startsDay} from './dom.js';
import {withdrawRequest,withdrawReport,when,whenParts,isOvertime,requestStageWord,declinedSwapBy,swapDecliners,stageWord,STAGES,title,typeWord,factWords,canCreateRequest} from './request_words.js';
export {withdrawRequest,withdrawReport,absenceReason,requestStageWord,ownRequestTitle,factWords,canCreateRequest} from './request_words.js';  // the one "+N" and its words (UX › controls S9)

/** What the page needs from the shell: the address query, a way to change it, the published rota at a day, and the nav badge. */
export interface RequestHooks{query:URLSearchParams;setQuery:(q:URLSearchParams)=>void;showDay:(day:string,personId:string)=>void;onCount?:(toDecide:number)=>void}
type Kind='leave'|'record'|'weekly'|'wish'|'swap'|'other'|'overtime';

const TABLE='requests',SIZE=100;
const TYPE_ICON:Record<RequestType,IconName>={leave:'leave',weekly:'clock',wish:'star',swap:'swap',other:'inbox'};
// Waiting first, then what is in play, then what is decided: the order of status views and groups (the server pages in it).
const ORDER:RequestStage[]=['waiting','reply','accepted','open','approved','declined','withdrawn','expired'];
// Waiting for you: a built-in view's server scope (requests/all?for_me=1), not a column.
const FOR_ME='for_me',FOR_ME_LABEL='Waiting for you';
onSessionReset(()=>swapDecliners.clear());
/** A swap declined by the colleague uses the declined tone and word instead of bare Withdrawn. */
export function requestStage(r:Row,history?:readonly SwapHistoryEvent[]):string{
  return r.source==='swap'&&declinedSwapBy(r,history)?'declined':r.stage;
}
const kindWord=requestKindWord;
const rowIcon=(r:Row):IconName=>isAbsenceReport(r)?'leave':TYPE_ICON[r.type as RequestType]||'inbox';
const keyOf=(map:Record<string,string>,label:string)=>Object.keys(map).find(k=>map[k]===label);
/** Staff "Can't make it" on a published duty (D13). Its reason stays private request evidence (maintenance), so it is named by
 *  its kind only. */
export {isAbsenceReport,requestKindWord,requestTypeWord};
const decider=(r:Row)=>r.source==='pattern'||isOvertime(r)?roleForCapability(CAPABILITY.COORDINATOR):roleForCapability(CAPABILITY.APPROVER);
// A person's scheduling fact (quota, target, overtime offer, calendar protection) waiting for an independent approver.
const FACT_FAMILY:Record<string,string>={workload:'person.workload',target:'person.workload',overtime_offer:'person.overtime',protected_time:'calendar.protection'};
/** Leave whose type does not count as unavailable: shown, never blocking (captured when it was asked for or recorded). */
const nonBlocking=(r:Row)=>(r.source==='request'||r.source==='availability')&&r.counts_as_unavailable===false&&!isOvertime(r);
const NOT_BLOCKING='Does not block duties';
const shortDay=(day:string)=>formatDay(day,'UTC');
// Rows shown on this visit: "Show more" adds a page; a refresh reloads as many as were shown.
const pageState={shown:SIZE,loaded:'',loadedSession:-1};
// The first page a render is reading. A render that starts meanwhile on the same visit for the same session, list, query
// and size (a refresh overlapping the route's render) waits for that read instead of sending the same one again.
// shortcut: a change committed while that read was on its way can be missed until the next refresh; share only reads sent
// after the refresh's change (the live activity a read was sent at) if a stale list is ever seen.
let firstRead:{key:string;signal:AbortSignal;read:Promise<Page>}|null=null;
// A New request link (Home's New request, #requests?new=1&type=…&duty=…) waits for the list: kept until Requests has
// loaded (then the form opens, after a Retry too) or the person leaves Requests (api.ts leavePage renews the signal).
let wanted:{type:string;duty?:string;signal:AbortSignal}|null=null;
const wantedNow=()=>wanted?.signal===pageReadSignal()?wanted:null;
/** What a failed Requests read leaves (app.ts adds it to the page's note): the New request form still to open. */
export const requestsWaiting=()=>wantedNow()?'The new request form opens once Requests loads.':undefined;
// Filters from the address (#requests?type=swap&status=waiting): applied on top of the person's own filters, shown as
// their own chips and never saved, so the saved view comes back once they are cleared.
type RequestLink={type:string[];status:string[];person:string};
let panel:{id:string;close:()=>void;refresh:(row?:Row)=>void}|null=null;
let liveRefresh:(()=>Promise<boolean>|undefined)|null=null;
onSessionReset(()=>{liveRefresh=null;});
/** Refresh the mounted Requests page in place (one list read, no full-page skeleton wipe). Undefined when unmounted. */
export function refreshRequests():Promise<boolean>|undefined{return liveRefresh?.();}

/** Search, filters and supported sorts read the full authorized history; grouping arranges the returned rows.
 *  A link's filter narrows what is read; the person's own filters still apply to the rows (both hold). */
function serverQuery(ctx:Context,table:string,link:RequestLink,fixedPerson:boolean,defaults:Record<string,string[]>={},scoped=true){
  // Before the list is first drawn its defaults are its filters (Waiting for you, for deciders).
  const f=tableFiltered(table)?tableFilters(table):defaults,types=link.type.length?link.type:(f.type||[]).map(l=>keyOf(REQUEST_TYPES,l)).filter(Boolean),
    stages=link.status.length?link.status:(f.status||[]).map(l=>keyOf(STAGES,l)).filter(Boolean);
  const q=new URLSearchParams(),text=tableSearch(table).trim();
  if(types.length)q.set('type',types.join(','));if(stages.length)q.set('status',stages.join(','));if(text)q.set('q',text);
  if(link.person)q.set('person_id',link.person);
  // Waiting for you (maintenance): the server's own "waiting for you" union, never a client rule (the view's scope, no column).
  if(scoped&&f[FOR_ME]?.length)q.set('for_me','1');
  const people=(ctx.catalogues.people||[]).filter(p=>(f.person||[]).includes(String(p.display_name))).map(p=>p.id);
  if(!fixedPerson&&f.person?.length)q.set('person_ids',people.join(',')||'00000000-0000-0000-0000-000000000000');
  // Older saved views may name a derived column that no longer offers sorting. The table clears it on draw.
  const sort=tableSort(table);if(sort&&REQUEST_SORT_FIELDS.some(key=>key===sort[0])){q.set('sort_by',sort[0]);q.set('sort_direction',sort[1]);}
  // Or / is-not conditions go to the server too (in its codes: the columns' `server`), before it counts and pages.
  // The search's options too (filter.search_options), for every source and stage count before paging.
  const conditions=tableServerConditions(table),so=tableSearchOptions(table);
  if(conditions||so)q.set('filter',JSON.stringify({...(conditions?{conditions}:{}),...(so?{search_options:so}:{}),...(conditions&&tableAsOf(table)?{as_of:tableAsOf(table)}:{})}));
  return q.toString();
}
async function load(n:number,q:string,start=0):Promise<Page>{
  let page:Page|null=null;
  for(let offset=start;offset<start+n;offset+=200){
    const p=await get<Page>(`/api/requests/all?${q?q+'&':''}limit=${Math.min(200,start+n-offset)}&offset=${offset}`);
    page=page?{...p,items:[...page.items,...p.items]}:p;if(!p.has_more)break;
  }
  return page!;
}

/** A fixed profile scope uses the same paged collection, detail panel and decisions as Requests. */
export async function requestsPage(ctx:Context,target:HTMLElement,hooks:RequestHooks,person?:Row){
  const me=ctx.me,team=ctx.permits(CAPABILITY.COORDINATOR,CAPABILITY.APPROVER),zone=me.organisation.timezone;
  const scope=person?.id||hooks.query.get('person')||'';
  // The staff API deliberately substitutes self for a foreign filter. Never label that reply as a colleague's history.
  // Readers with team/fact capability read their server-permitted scope (trainees for programme leads, scheduling facts for auditors).
  if(scope&&!canReadOthersRequests(ctx)&&!(ctx.permits(CAPABILITY.STAFF)&&scope===me.person_id)){
    target.append(note('You can view only your own requests.'));return;
  }
  // Whose request it is, driven directly by the server capability to read others' requests or scheduling facts.
  const readsOthers=!person&&canReadOthersRequests(ctx);
  // D-010/D-049: an unlinked staff sign-in with no team/review access cannot use the Requests collection, so show the
  // shared not-linked empty state without collection controls.
  if(!person&&unlinkedCollectionBlocked(me)&&!readsOthers&&!canCreateRequest(ctx)&&!me.staff_swap_access){
    liveRefresh=null;
    target.append(sectionHead('Requests',''),unlinkedEmpty(),footerStatus(''));
    hooks.onCount?.(0);
    return;
  }
  const visit=sessionKey(),key=person?'person-requests':TABLE,state=person?{shown:SIZE,loaded:'',loadedSession:-1}:pageState;
  // Profiles share a view, but its legacy Person filter must not follow the reader to a different person.
  if(person){const filters={...tableFilters(key)};if('person' in filters){delete filters.person;openFiltered(key,filters,tableSearch(key));}}
  let query=new URLSearchParams(hooks.query);
  const setQuery=(change:(q:URLSearchParams)=>void)=>{query=new URLSearchParams(query);change(query);hooks.setQuery(query);};
  const creating=query.get('new')?query.get('type')||'':null;  // #requests?new=1&type=wish: the type is the new request's, not a filter
  // Taken from the address before the first await (a reload never replays it) and opened once, below (SW3-C-04).
  if(creating!==null){if(!person)wanted={type:creating,duty:query.get('duty')||undefined,signal:pageReadSignal()};
    setQuery(q=>{q.delete('new');q.delete('type');q.delete('duty');});}
  const listed=(key:string,known:Record<string,string>)=>(query.get(key)||'').split(',').filter(k=>k in known);
  let link:RequestLink={type:creating===null?listed('type',REQUEST_TYPES):[],status:listed('status',STAGES),person:scope};
  // maintenance: whoever decides requests opens on Waiting for you (the first built-in view, the list's default).
  const decides=!person&&grants(me.roles,'request.decide'),forMe:Record<string,string[]>=decides?{[FOR_ME]:['1']}:{};
  // A link names what to show (Home's Show, an older address): it opens on the whole list, not inside Waiting for you.
  if(decides&&(link.type.length||link.status.length||link.person)){const f=tableFiltered(key)?tableFilters(key):forMe;
    if(f[FOR_ME]){const rest={...f};delete rest[FOR_ME];openFiltered(key,rest,tableSearch(key));}}
  const queryNow=()=>serverQuery(ctx,key,link,!!person,forMe),firstQuery=queryNow();
  if(firstQuery!==state.loaded||state.loadedSession!==sessionKey())state.shown=SIZE;
  state.loaded=firstQuery;state.loadedSession=sessionKey();
  // The page draws from its list; whether this person may offer overtime (a slow read) adds that kind when it lands.
  const checkOvertime=!person&&!ctx.permits(CAPABILITY.COORDINATOR)&&canCreateRequest(ctx);
  let offered=checkOvertime?overtimeEligibility():null;
  const eligibility=(retry=false)=>{
    if(retry)offered=overtimeEligibility();
    return offered;
  };
  // A page left meanwhile (api.ts leavePage) aborted that read: this visit never shares it.
  const readKey=JSON.stringify([visit,key,firstQuery,state.shown]),shared=firstRead?.key===readKey&&firstRead.signal===pageReadSignal()?firstRead:null;
  const first=shared||{key:readKey,signal:pageReadSignal(),read:load(state.shown,firstQuery)};
  if(!shared){firstRead=first;const done=()=>{if(firstRead===first)firstRead=null;};void first.read.then(done,done);}
  let page=await first.read,requested=firstQuery;
  // Show more on the page this one replaces, asked while this read was on its way (state.shown grew): read that window
  // too, else this draw would drop it. The page left discards its own answer once replaced.
  const end=page.offset+page.limit;
  if(page.has_more&&end<state.shown){const rest=await load(state.shown-end,firstQuery,end);page={...rest,items:[...page.items,...rest.items]};}
  const kinds=person?[]:creatableRequestKinds(ctx,page,ctx.permits(CAPABILITY.COORDINATOR));
  const open=(preset?:string,duty?:string)=>newRequest(ctx,kinds,preset,duty,eligibility,page);
  // A phone: the primary is one icon in the title row (as on Home), not a row of its own.
  const headerNew=!person&&kinds.length?(phoneQuery.matches?opensForm(iconButton(TERMS.newRequest,'plus',()=>open(),{class:'primary phone-primary'}))
    :withIcon(formButton(TERMS.newRequest,()=>open(),'primary'),'plus')):null;
  const head=!person?sectionHead('Requests','',headerNew):null;
  if(head)target.append(head);
  if(!person&&!scope&&me.person_id)target.append(loadLeaveBalances('/api/my-leave-balances'));
  const wishes=!person&&page.wishes?wishControls(ctx,page.wishes):null;
  const list=el('div',{class:'requests'});
  target.append(person?list:el('section',{class:'panel'},list));
  // Keep the table and rows array, so a server search or next page never detaches its open controls.
  const rows:Row[]=[],byId=new Map<string,Row>();
  // The server orders by stage before paging, so a later page never belongs above rows already shown.
  const fill=()=>{rows.splice(0,rows.length,...page.items);byId.clear();for(const r of rows)byId.set(r.id,r);};
  fill();
  const more=el('div',{class:'dt-pager request-more'}),readStatus=el('div');
  // More than the rows shown: the server total is the screen's status (footer), not the table's count of loaded rows.
  // A profile's count is on its views button; the page's total is the footer status.
  const total=person?el('div',{},el('span',{class:'dt-count'})):footerStatus(el('span',{class:'dt-count'}));
  if(!person)target.append(total);
  const showMore=()=>{renderMorePager(more,{show:!!page.has_more,status:`Showing ${page.items.length} of ${page.total}`,label:'Show more',onMore:()=>reload(true)});
    total.querySelector('.dt-count')?.replaceChildren(plural(page.total,'request'));
    if(!person)hooks.onCount?.(page.counts.to_decide);};  // "Showing n of N" ends the list (C14)
  const read=newest(load);
  // The newest read is on its way: an empty list meanwhile is loading, not empty (LIVE-48). Only the newest counts: an
  // obsolete read that settles later (newest() gives it undefined) must not hold the skeleton over a newer empty answer.
  let reading=0,latest=0;
  // The page is built detached (an answer can land before it is shown): gone only once replaced (dom.ts alive).
  const gone=()=>!alive(list);
  let everyStale=false;
  const reload=async(append=false,resetScroll=!append,live=false):Promise<boolean>=>{
    if(visit!==sessionKey()||state.loadedSession!==visit||gone())return true;
    const q=queryNow(),keep=append&&q===state.loaded&&q===requested;requested=q;
    readStatus.replaceChildren();const mine=reading=++latest;
    try{
      // Expired swaps may be omitted after the server takes its slice: advance by the consumed window, not row count.
      const offset=keep?page.offset+page.limit:0;
      // A concurrent page refresh must include the window explicitly requested by Show more, even before it arrives.
      if(keep)state.shown=Math.max(state.shown,offset+SIZE);
      const next=await read(keep?SIZE:state.shown,q,offset).finally(()=>{if(reading===mine)reading=0;});
      if(!next||q!==queryNow()||gone())return true;
      page=keep?{...next,items:[...page.items,...next.items]}:next;state.loaded=q;state.shown=Math.max(SIZE,next.offset+next.limit);
      if(!keep&&every?.done)everyStale=true;
      if(wishes&&next.wishes)wishes.update(next.wishes);
      fill();table.refresh(resetScroll&&!keep);showMore();
      if(!keep&&panel)panel.refresh(page.items.find(r=>String(r.id)===panel!.id));
      return true;
    }catch(e){if(q===queryNow()&&!gone()&&!sessionChanged(e))keptListFailed(readStatus,'requests',e,()=>void reload(append),{part:person?list:undefined,live});return false;}
  };
  if(!person)liveRefresh=()=>gone()?(liveRefresh=null,undefined):reload(false,false,true);
  // Returns the read (false once a failure is reported), so a failed search clears the list's busy rows.
  const refilter=()=>{if(queryNow()!==requested){state.shown=SIZE;return reload();}};
  // The link's filters as chips of their own; removing one restores the saved view (nothing of the link was saved).
  const linkChips=el('span',{class:'request-link-chips'});
  const drawLink=()=>linkChips.replaceChildren(...([['type','Type',typeWord],['status','Status',stageWord],['person','Person',(id:string)=>String(ctx.catalogues.people?.find(p=>p.id===id)?.display_name||'Selected person')]] as const).flatMap(([key,label,word])=>{
    const values=key==='person'?link.person&&!person?[link.person]:[]:link[key];if(!values.length)return [];
    const shownAs=values.map(word).join(', '),chip=el('button',{type:'button',class:'dt-chip request-link-chip','aria-label':`Remove filter ${label}: ${shownAs} (from the link)`,
      'data-tip':'From the link you opened; not saved to your view'},el('span',{class:'muted'},label+':'),shownAs,icon('close'));
    chip.addEventListener('click',()=>{link={...link,[key]:key==='person'?'':[]};setQuery(q=>q.delete(key));drawLink();state.shown=SIZE;void reload();});
    return [chip];}));
  drawLink();
  // A row's details are worked out once per row read (each draw asked up to three times). Its buttons are built for each
  // drawn copy: grouped by Person, a swap is drawn under both people, and one shared node would move to the last copy.
  const details=new WeakMap<Row,string>();
  const detailOf=(r:Row):string=>{const known=details.get(r);if(known!==undefined)return known;const d=String(detail(r,zone,ctx)||'');details.set(r,d);return d;};
  // What the server searches: people's names, the type and wish/weekly/swap notes, never private reasons (services/availability.py).
  // The whole list's stage counts while Waiting for you is shown (its own read counts only its rows): one read per query.
  let every:{q:string;stages:Record<string,number>;done?:boolean}|null=null;
  const everyStages=()=>{const q=serverQuery(ctx,key,link,!!person,forMe,false);
    if(every?.q!==q){everyStale=false;const asked:{q:string;stages:Record<string,number>;done?:boolean}={q,stages:every?.stages||{}};every=asked;
      // This response only changes view counts. Rebuilding rows can interrupt Space on a focused checkbox.
      void load(1,q).then(p=>{if(every===asked){asked.stages=p.counts.stages||{};asked.done=true;table.refreshToolbar();}},()=>undefined);}
    return every.stages;};
  // Desktop avoids duplicating the primary button when the empty state carries it (C-03); phones keep the title-row +.
  const syncHeaderAction=(inEmpty:boolean)=>{
    if(!headerNew||phoneQuery.matches||!alive(list))return;
    const slot=list.isConnected&&!head?.isConnected?document.querySelector('.topbar .page-actions'):head?.querySelector('.actions');
    if(inEmpty){headerNew.remove();}
    else if(slot&&!headerNew.parentNode){slot.append(headerNew);}
  };
  const table=dataTable<Row>({id:key,noun:['request','requests'],rows,rowId:r=>r.id,searchLabel:'Search requests',searchPlaceholder:readsOthers?'Person or type':'Request type',
    empty:requestsEmptyState(ctx,kinds.length>0),
    emptyAction:!person&&kinds.length?()=>withIcon(formButton(TERMS.newRequest,()=>open(),'primary'),'plus'):undefined,
    emptyIcon:'inbox',
    onEmptyAction:syncHeaderAction,
    // Details, schedule impact and the swap's next step wrap by default: unwrapped, a reviewer's table (with Person and
    // the decision buttons) was wider than a 1440 screen and pushed Status out of sight under the row actions.
    defaults:{group:team?'status':'',wrap:['detail','impact','status'],filters:forMe},serverPaged:true,  // Show more
    bulk:team?ids=>{const picked=ids.map(id=>byId.get(id)!).filter(Boolean);return [...recordedChange(ctx,picked,key),...bulkDecide(ctx,picked)];}:undefined,
    onFilter:refilter,onSearch:refilter,searchIn:'requests',onSort:refilter,resultScope:queryNow,loading:()=>reading>0,narrowed:()=>!!(link.type.length||link.status.length||link.person&&!person),
    groupTotal:(by,group)=>by==='status'?page.counts.stages?.[keyOf(STAGES,group)||'']:undefined,
    where:r=>(!link.type.length||link.type.includes(r.type))&&(!link.status.length||link.status.includes(r.stage)),
    controls:link.type.length||link.status.length||link.person&&!person?[linkChips]:undefined,
    actions:wishes?[wishes.actions]:undefined,
    // Status views (counted on the server, under the type filter): All, then each stage that has requests; what waits
    // on this person stays on the views button.
    // A decider's first view is Waiting for you (counted as their queue, counts.to_decide); the others are counted on the
    // whole list, so while Waiting for you is shown their counts come from one light read without it.
    views:()=>{const mine=decides&&!!tableFilters(key)[FOR_ME]?.length,n=mine?everyStages():page.counts.stages||{},decide=person?0:page.counts.to_decide;  // the waiting-for-you count is department-wide
      const factOnly=!team&&!decides&&!unlinkedCollectionBlocked(me)&&!canCreateRequest(ctx);
      const stages=[{label:'All requests',filters:{},count:Object.values(n).reduce((a,x)=>a+x,0)},
        ...ORDER.filter(s=>n[s]||s==='waiting'||(tableFilters(key).status||[]).includes(stageWord(s))).map(s=>({label:stageWord(s),filters:{status:[stageWord(s)]},count:n[s]||0,
          warn:s==='waiting'&&decide&&!decides?`${decide} waiting for you`:undefined,
          empty:factOnly&&s==='waiting'?['No person facts waiting','Proposed person facts appear here while they wait for approval.'] as [string,string]:undefined}))];
      return decides?[{label:FOR_ME_LABEL,filters:forMe,count:page.counts.to_decide,warn:decide&&!mine?`${decide} waiting for you`:undefined,empty:['Nothing waiting for you','']},...stages]:stages;},
    presets:[
      {label:'Pending approval (oldest first)',definition:{filters:{status:[stageWord('waiting')]},sort:['proposed_at','asc'] as [string,'asc']}},
      ...(team||canCreateRequest(ctx)?[
        {label:'Affects published duties',definition:{filters:{},sort:['when','asc'] as [string,'asc']},where:(r:Row)=>Number(r.impact_count)>0},
        {label:'Upcoming approved leave',definition:{filters:{type:[typeWord('leave')],status:[stageWord('approved')]},
          conditions:{match:'all' as const,conditions:[{field:'start' as const,op:'on_or_after' as const,values:[],value:{kind:'relative' as const,token:'today' as const}}]},sort:['when','asc'] as [string,'asc']}},
      ]:[]),
      ...(team||me.staff_swap_access?[
        {label:'Pending swaps',definition:{filters:{type:[typeWord('swap')],status:[stageWord('reply'),stageWord('accepted')]},sort:['when','asc'] as [string,'asc']}},
      ]:[]),
    ],
    onOpen:(r,position)=>showPanel(ctx,r,hooks,setQuery,r.id,position,()=>table.refresh(false)),
    rowLabel:r=>requestSummary(r,zone),
    openLabel:r=>requestActionLabel('Open',r,zone),
    columns:[
      {key:'type',label:'Type',server:{field:'type',value:l=>keyOf(REQUEST_TYPES,l)||l},sort:r=>kindWord(r),text:requestTypeText,facet:r=>typeWord(r.type),options:Object.values(REQUEST_TYPES),
        cell:requestTypeCell},
      {key:'person',label:'Person',cardLabel:requestSubjectLabel,server:{field:'person'},hidden:!readsOthers,
        text:r=>r.source==='swap'?[fullName(r.proposer_person_id,r.proposer_name),fullName(r.recipient_person_id,r.recipient_name)].filter(Boolean).join(' '):String(fullName(r.person_id,r.person_name)||calendarOnly(r)||''),
        facet:person?undefined:r=>r.source==='swap'?[r.proposer_name,r.recipient_name].filter(Boolean):String(r.person_name||''),
        ids:r=>r.source==='swap'?[r.proposer_person_id,r.recipient_person_id].filter(Boolean):r.person_id,
        options:!person&&readsOthers?(ctx.catalogues.people||[]).map(p=>String(p.display_name)):undefined,cell:r=>requestPeople(ctx,r,true)},
      {key:'when',label:'Dates',text:r=>when(r,zone),sort:r=>sortKey(r),cell:r=>el('span',{class:'request-when'},requestWhenNode(r,zone)),
        // Filtered by its first and last day (relative: This month, Next 2 weeks; Is empty), as the Filter's Dates · Start / End.
        filter:{kind:'date',parts:[{key:'start',label:'Start',server:{field:'start'},value:r=>firstDay(r,zone)},{key:'end',label:'End',server:{field:'end'},value:r=>lastDay(r,zone)}]}},
      // When it was asked for or proposed (the server's proposed_at): a filter and sort of its own, never the Dates.
      {key:'proposed_at',label:'Proposed',hidden:true,server:{field:'proposed_at'},sort:r=>proposedAt(r),cell:()=>'',
        filter:{kind:'date',value:r=>proposedAt(r)&&toLocal(proposedAt(r),zone).slice(0,10)}},
      // Drawn while a loaded row has details (Show more or a search can bring one); what the server withheld leaves no column.
      {key:'detail',label:'Details',sort:false,text:detailOf,whenAny:r=>!!detailOf(r),cell:r=>{const content=detailNode(r,zone,ctx,false);return content?el('span',{class:'request-detail','data-private':''},...(Array.isArray(content)?content:[content])):'';}},
      // Your own request says you are on duty then (neutral); a reviewer reads what approving opens (gold).
      // Staff swap cards show the viewing clinician's own resulting rest gap and consecutive-duty streak.
      {key:'impact',label:'Schedule',sort:false,whenAny:r=>r.impact_count!==undefined||(r.source==='swap'&&!!r.viewer_turnaround),
        text:r=>r.source==='swap'?turnaroundWords(r.viewer_turnaround,{includeIsolated:true}):impactWords(r,ownRequest(ctx,r)),
        cell:r=>{if(r.source==='swap')return turnaroundNode(r.viewer_turnaround,'request-turnaround',{includeIsolated:true})||'';
          if(!impactWords(r,ownRequest(ctx,r)))return '';const own=ownRequest(ctx,r)&&affects(r);
          return el('span',{class:'request-impact'+(affects(r)&&!own?' has-impact':'')},icon(own?'calendar':affects(r)?'alert':'check'),impactWords(r,ownRequest(ctx,r)));}},
      {key:'status',label:'Status',server:{field:'stage',value:l=>keyOf(STAGES,l)||l},facet:r=>stageWord(r.stage),options:ORDER.map(stageWord),ordered:ORDER.map(stageWord),
        // A swap says who it waits on in the row (it moves between two people); other kinds keep the reason in the tip.
        cell:r=>{const word=requestStageWord(r,ctx),b=statusBadge(requestStage(r),word),why=stageDetail(r,ctx);
          // A decision the person made on their own request under a self-approval permission says so (as the audit does).
          if(r.self_approved)return el('span',{class:'request-stage'},b,selfApprovedBadge());
          // One line: a long name ends in an ellipsis and the whole status is the tooltip.
          if(!why){b.setAttribute('data-tip',word);return b;}if(r.source==='swap'){b.setAttribute('data-tip',word);return el('div',{class:'request-stage'},b,el('small',{class:'muted'},why));}
          b.setAttribute('data-tip',`${word}: ${why}`);return b;}},
    ],
    rowButtons:r=>actions(ctx,r,hooks,true).buttons,
    rowActions:r=>actions(ctx,r,hooks).menu});
  showMore();
  // The search or filters may have changed while the first page was read (an earlier render applied a saved view's
  // search to the shared view state); the table records them as its own, so read what it now shows.
  refilter();
  // The footer says the server total; the table's own count of loaded rows ("100 requests" of 3000) would contradict it.
  table.root.querySelector('.dt-count')?.setAttribute('hidden','');
  // After an in-place refresh on Waiting for you, refresh other stage counts lazily only when the saved-views menu opens.
  table.root.querySelector('.dt-saved')?.addEventListener('click',()=>{if(everyStale&&every?.done){everyStale=false;every={q:'',stages:every.stages};}},true);
  if(wishes)table.root.querySelector('.dt-toolbar')!.after(wishes.calendar);
  list.append(readStatus,table.root,more);
  // #requests?open=<id> (notification links) opens one request; #requests?new=1[&type=…] opens New request (Home links to it).
  const id=query.get('open');
  if(id)showPanel(ctx,page.items.find(r=>r.id===id)||null,hooks,setQuery,id,undefined,()=>table.refresh(false));
  // #requests?new=1&type=swap&duty=<assignment>: Home's Offer swap opens the offer on that duty.
  const want=person?null:wantedNow();
  // Consumed by the first render to get here: an overlapping redraw of this page never opens a second sheet (SW3-C-04).
  if(want&&wanted===want){wanted=null;if(kinds.length)open(want.type||undefined,want.duty);}
}

/** A person's requests in their panel: a compact list (type, dates, status; schedule impact under it), newest 50 in the
 *  Requests order; each opens the same detail and decisions, and "Open in Requests" has the whole collection. */
export async function personRequests(ctx:Context,person:Row,hooks:RequestHooks):Promise<HTMLElement>{
  const zone=ctx.me.organisation.timezone,page=await get<Page>(`/api/requests/all?person_id=${encodeURIComponent(person.id)}&limit=50`);
  const items=[...page.items].sort((a,b)=>ORDER.indexOf(a.stage)-ORDER.indexOf(b.stage));
  const all=el('a',{href:'#requests'+(ctx.me.person_id===person.id&&!canReadOthersRequests(ctx)?'':'?person='+encodeURIComponent(person.id)),class:'link-button'},'Open in Requests →');
  const row=(r:Row)=>{
    const open=el('button',{type:'button',class:'pr-request-open'},el('span',{class:'request-icon','aria-hidden':'true'},icon(rowIcon(r))),
      el('span',{class:'ph-what'},el('strong',{},title(r)),el('small',{class:'muted'},when(r,zone)),
        r.source==='swap'&&r.viewer_turnaround?turnaroundNode(r.viewer_turnaround,'request-turnaround',{includeIsolated:true}):impactWords(r,ownRequest(ctx,r))?el('small',{class:'muted'},impactWords(r,ownRequest(ctx,r))):''));
    open.addEventListener('click',()=>showPanel(ctx,r,hooks,()=>{},r.id));
    const status=statusBadge(requestStage(r),requestStageWord(r,ctx));
    return el('li',{class:'pr-request','data-row':r.id},open,r.self_approved?el('span',{class:'request-stage'},status,selfApprovedBadge()):status);};
  return el('section',{class:'ph-section'},el('div',{class:'ph-head'},el('h3',{},'Requests'),all),
    items.length?el('ul',{class:'ph-rows pr-requests'},...items.map(row)):emptyLine('No requests.'),
    page.has_more?el("p",{class:"muted"},`Showing 50 of ${page.total}.`):'');
}

/** Whether this reader's server-contract capability lets them read requests or scheduling facts about other people. */
export const canReadOthersRequests=(ctx:Context)=>ctx.permits(CAPABILITY.FAIRNESS_READ_TEAM);
/** Role-accurate empty state for All requests: reviewers see review copy, unlinked staff see the link guide,
 *  read-only auditors see neutral empty-requests copy (reserving "No person facts waiting" for Waiting for approval),
 *  and staff who can submit requests see the New request prompt. */
export function requestsEmptyState(ctx:Context,canAskKinds:boolean):[string,string]{
  if(ctx.permits(CAPABILITY.COORDINATOR,CAPABILITY.APPROVER))
    return ['Nothing to review','Requests from staff appear here: leave, weekly availability, wishes and swaps.'];
  if(unlinkedCollectionBlocked(ctx.me))return [UNLINKED_STAFF.title,UNLINKED_STAFF.text];
  if(!canCreateRequest(ctx)){
    if(grants(ctx.me.roles,'request.decide'))
      return ['Nothing to review','Requests from your trainees and scheduling facts appear here.'];
    return ['No requests yet','Proposed and decided scheduling facts appear here.'];
  }
  return ['No requests yet',canAskKinds?'Ask for leave, a wish or a swap.':''];
}
export type KindChoice=[Kind,string,IconName];
export function creatableRequestKinds(ctx:Context,page:Pick<Page,'wishes'>,overtime:boolean):KindChoice[]{
  const canAsk=canCreateRequest(ctx),coordinator=ctx.permits(CAPABILITY.COORDINATOR);
  // Icon and name only: who decides is said by the request's status once it is sent.
  return [
    // One way to enter leave: staff ask for it (an approver decides); a coordinator records it at once, for anyone.
    ...(coordinator?[['record','Record leave or absence','leave'] as KindChoice]:canAsk?[['leave','Leave','leave'] as KindChoice]:[]),
    ...(canAsk?[['weekly','Unavailable every week','clock'] as KindChoice]:[]),
    ...(canAsk&&overtime?[['overtime','Available for overtime','plus'] as KindChoice]:[]),
    ...(canAsk&&page.wishes?[['wish','Wish','star'] as KindChoice]:[]),
    ...(ctx.me.staff_swap_access?[['swap','Swap a duty','swap'] as KindChoice]:[]),
    ...(canAsk?[['other','Other request','inbox'] as KindChoice]:[]),
  ];
}
export function requestSubmitLabel(kind:Kind,coordinator:boolean):string{
  return ({leave:'Send request',overtime:'Send offer',other:'Send request',record:'Record leave',weekly:coordinator?'Save weekly availability':'Send for approval',wish:'Add wish',swap:'Send offer'})[kind];
}

/** New request: choose the kind first; its own fields (the same forms used everywhere) appear below. */
function newRequest(base:Context,kinds:KindChoice[],preset:string|undefined,duty:string|undefined,eligibility:(retry?:boolean)=>ReturnType<typeof overtimeEligibility>|null,page:Page){
  // A send waits for its command only: the dialog closes, then the page refreshes (never inside the save).
  const ctx:Context=Object.assign(Object.create(base),{refresh:()=>{window.setTimeout(()=>void base.refresh());return Promise.resolve();}});
  const coordinator=ctx.permits(CAPABILITY.COORDINATOR);
  // A swap needs a published duty of your own: asked once when the dialog opens, so the kind says so before it is chosen.
  const swaps=kinds.some(k=>k[0]==='swap')?swapOptions():null;
  const d=formDialog(TERMS.newRequest,'',form=>{
    // Once a kind is chosen, a phone keeps only it (and Change) above the fields, so they start at the top. The other
    // kinds are hidden then, so arrow keys reach them only after Change (acceptable on a phone).
    const change=button('Change',()=>{group.classList.add('choosing');group.querySelector<HTMLInputElement>('input:checked')?.focus();},'link-button request-kind-change',{'aria-label':'Change kind'});
    const option=([k,label,glyph]:KindChoice)=>el('label',{class:'request-kind'},el('input',{type:'radio',name:'request-kind',value:k,required:true}),
      el('span',{class:'request-icon','aria-hidden':'true'},icon(glyph)),el('span',{class:'request-kind-text'},el('strong',{},label)));
    const group=el('fieldset',{class:'request-kinds'},el('legend',{},'What do you need?'),...kinds.map(option),change);
    // A kind whose answer lands after the dialog opened (overtime eligibility) joins in its place; a choice made stays.
    const shown=(k:Kind)=>group.querySelector(`input[value="${k}"]`)?.closest('.request-kind');
    const overtime=el('div',{class:'span-2',hidden:true});
    let allowed:Eligibility['choices']|undefined;
    const loadOvertime=(retry=false)=>{
      const pending=eligibility(retry);
      void pending?.then(result=>{
        if(!result||pending!==eligibility()||!alive(form))return;
        overtime.replaceChildren();overtime.hidden=true;
        if(result.status==='unavailable'){
          overtime.hidden=false;
          overtime.append(unavailableNote('overtime eligibility',result.error,{retry:()=>loadOvertime(true),what:'overtime eligibility',compact:true}));
          return;
        }
        if(!result.data.eligible)return;
        allowed=result.data.choices;
        const all=creatableRequestKinds(ctx,page,true);
        all.forEach((choice,i)=>{if(!shown(choice[0]))(all.slice(i+1).map(c=>shown(c[0])).find(Boolean)||change).before(option(choice));});
        if(preset==='overtime'&&!serial){
          group.querySelector<HTMLInputElement>('input[value="overtime"]')!.checked=true;
          void pick('overtime');
        }
      }).catch(reportError);
    };
    void swaps?.then(o=>{if(o.assignments.length)return;
      const input=group.querySelector<HTMLInputElement>('input[value=swap]'),why=el('small',{class:'muted',id:'request-kind-swap-why'},'No upcoming published duty to offer');
      if(!input||input.checked)return;input.disabled=true;input.setAttribute('aria-describedby',why.id);input.closest('.request-kind')!.classList.add('disabled');input.closest('.request-kind')!.querySelector('.request-kind-text')!.append(why);},()=>{});
    const details=el('div',{class:'form-grid request-details'});
    let save:(()=>Promise<void>)|null=null,serial=0,label='Send request',submitting=false,why='Choose what you need first.';
    // While it sends, the form's busy button (loading.ts) owns the label and the spinner.
    const relabel=()=>{const b=form.querySelector<HTMLButtonElement>('button[type=submit]');if(!b)return;
      if(!b.hasAttribute('aria-busy'))b.textContent=label;
      if(submitting||b.hasAttribute('aria-busy')||b.hasAttribute('data-held')){disabledWhy(b,'');b.disabled=true;return;}
      disabledWhy(b,save?'':why);};
    const pick=async(k:Kind)=>{
      // The person chosen so far stays when the kind changes (LIVE-47): a single choice or the first of several.
      const held=details.querySelector<HTMLSelectElement>('select[name="Person"]')?.value||details.querySelector<HTMLSelectElement>('.pick select[multiple]')?.selectedOptions[0]?.value
        ||details.querySelector<HTMLInputElement>('fieldset[name="People"] input:checked')?.value||'';
      const mine=++serial;label=requestSubmitLabel(k,coordinator);save=null;why='Waits until the request fields are ready.';form.querySelector('button[type=submit]')?.removeAttribute('data-held');
      relabel();queueMicrotask(relabel);  // the dialog adds its submit button after this first call
      details.replaceChildren(skeleton('panel','Loading the request…'));
      const box=el('div',{class:'form-grid'});
      try{
        const today=departmentToday();
        const who=held?{person_id:held}:{};
        const build=k==='leave'?availabilityFields(ctx,box,true,{kinds:['leave'],...who}):k==='other'?availabilityFields(ctx,box,true,{kinds:['clinic_change','meeting','administrative'],...who})
          :k==='record'?availabilityFields(ctx,box,false,who):k==='weekly'?weeklyFields(ctx,box,held):k==='overtime'?overtimeFields(ctx,box,held,allowed)
          :k==='wish'?await (async()=>{const data=await wishData(today,ctx.me.person_id||'');
            if(!data.budget_points){box.append(note('Wishes are switched off for this department.'));return async()=>{throw new Error('Wishes are switched off.');};}
            return wishFields(ctx,box,data,ctx.me.person_id||'',coordinator,today,undefined,ctx.refresh);})()
          :offerFields(ctx,box,await swapOptions(),duty,kinds.some(x=>x[0]==='other')?()=>{const other=group.querySelector<HTMLInputElement>('input[value=other]');if(other){other.checked=true;void pick('other');}}:undefined);
        if(mine!==serial)return;
        // Required fields are marked as the dialog marks its own.
        markFields(box);
        details.replaceChildren(box);
        // A kind with nothing to fill in (no duty or colleague to swap with, wishes switched off) cannot be sent.
        save=box.querySelector('input:not([type=hidden]),select,textarea')?build:null;
        why=save?'':'Nothing to send for this request.';relabel();
      }catch(e){if(mine===serial&&!sessionChanged(e)){  // SW3-C-20: tried again in place; the sheet and its kind stay
        why='Retry above to open this request.';
        details.replaceChildren(readFailed(k==='swap'?'the swap options':'the request form',e,()=>void pick(k)));relabel();}}
    };
    group.addEventListener('change',e=>{const k=(e.target as HTMLInputElement).value as Kind;group.classList.remove('choosing');void pick(k);});
    form.append(group,overtime,details);loadOvertime();
    const first=kinds.find(k=>k[0]===preset)||(kinds.length===1?kinds[0]:null);
    if(first){group.querySelector<HTMLInputElement>(`input[value="${first[0]}"]`)!.checked=true;void pick(first[0]);}
    queueMicrotask(relabel);
    // Guard submission itself too (Enter/requestSubmit), then restore this kind's state after the shared form's finally.
    return async()=>{
      if(submitting||!save){setTimeout(relabel);throw new Error(submitting?'This request is already being sent.':'Choose a request whose details have finished loading.');}
      submitting=true;group.disabled=true;relabel();
      try{await save();}finally{submitting=false;group.disabled=false;setTimeout(relabel);}
    };
  },'Send request');
  if(!preset)d.dialog.querySelector<HTMLInputElement>('input[name=request-kind]')?.focus();
}

/** Weekly availability: a recurring time someone cannot work. Staff propose their own; coordinators record for anyone. */
function weeklyFields(ctx:Context,form:HTMLElement,chosen=''){
  const coordinator=ctx.permits(CAPABILITY.COORDINATOR);
  // Coordinators set the same pattern (e.g. teaching every Tuesday afternoon) for several people at once.
  const people=multi('People',peopleChoices(ctx),chosen?[chosen]:[],'Choose one or more people');
  const days=multi('Days',weekdayOptions());
  const from=field('Not available from','time','13:00',{required:true}),until=field('Until','time','17:00',{required:true});
  const start=field('Starting','date',departmentToday(),{required:true}),end=field('Ending (included, optional)','date');lastDayIncluded(end.input);
  const text=field('Note','text','',{maxLength:200,placeholder:'e.g. school run, teaching'});
  people.wrap.classList.add('span-2');text.wrap.classList.add('span-2');
  form.append(...(coordinator?[people.wrap]:[]),days.wrap,from.wrap,until.wrap,dateRange('Dates',start,end),text.wrap);
  return async()=>{const weekdays=days.values().map(Number);if(!weekdays.length)throw new Error('Choose at least one day.');
    const ids=coordinator?people.values():[ctx.me.person_id!];if(!ids.length)throw new Error('Choose at least one person.');
    const common={weekdays,start_time:from.input.value,end_time:until.input.value,starts_on:dateValue(start.input),ends_on:dateValue(end.input)||null,note:text.input.value};
    if(ids.length>1){await runBulk({collection:'availability_patterns',noun:['weekly availability','weekly availability'],message:n=>`Weekly availability saved for ${plural(n,'person','people')}.`,onDone:()=>ctx.refresh(),
      body:{item_kind:'availability_pattern.propose',common,items:ids.map(id=>({payload:{person_id:id}})),reason:'Weekly availability for several people'}});return;}
    const r=await command<{message:string}>('availability_pattern.propose',{person_id:ids[0],...common});notify(r.message);await ctx.refresh();};
}

/** Overtime eligibility over the next three months (the server's resolver; staff only see the kind when a line applies).
 *  Coordinators record for anyone, and the server checks each person when the offer is sent. Each showing of Requests
 *  (a visit or a refresh) asks afresh, so a changed rule or a failed read never sticks; its dialog reuses that answer. */
type Choice={id:string;name:string};
/** choices: what the person's lines allow, from the server's resolver; null allows any (staff have no catalogues). */
type Eligibility={eligible:boolean;offers:{starts_on:string;where:Row|null}[];choices:{services:Choice[]|null;assignment_types:Choice[]|null}};
function overtimeEligibility(){
  const today=departmentToday(),session=sessionKey();
  // A visit owns the answer shared with its dialogs. A new visit or Retry always asks afresh.
  return readOutcome(()=>background<Eligibility>(
    `/api/requests/overtime-eligibility?starts_on=${today}&ends_on=${addDays(today,92)}`),e=>!e.eligible)
    .then(result=>session===sessionKey()?result:undefined).catch(e=>{if(!sessionChanged(e))throw e;});
}
/** Available for overtime: chosen dates or every week in a period, optionally only some hours, one clinic or duty type. */
function overtimeFields(ctx:Context,form:HTMLElement,chosen:string,allowed?:Eligibility['choices']){
  const coordinator=ctx.permits(CAPABILITY.COORDINATOR);
  const today=departmentToday();
  // Staff use the choices returned with their eligibility. Coordinators record for anyone.
  const choices=(list:'services'|'assignment_types')=>{const own=allowed?.[list];
    return own?own.map(r=>({value:r.id,label:r.name})):(ctx.catalogues[list]||[]).filter(r=>r.active!==false).map(r=>({value:r.id,label:labelOf(r)}));};
  const person=coordinator?select('Person',peopleChoices(ctx),chosen,true,'Choose a person'):null;
  const mode=select('Offer',[{value:'dates',label:'On chosen dates'},{value:'weekly',label:'Every week'}],'dates',true);
  // The one list of separate dates (chips, calendar, Shift-click ranges, paste), as everywhere else.
  const picked=dateList('Dates',[today]),dates=picked.wrap;
  const days=multi('Days',weekdayOptions());
  const start=field('Starting','date',today,{required:true}),end=field('Ending (included)','date',addDays(today,27),{required:true});lastDayIncluded(end.input);
  const period=dateRange('Period',start,end);
  const allDay=check('All day',true),from=field('From','time','08:00',{required:true}),until=field('Until','time','16:00',{required:true});
  const clinic=select('Clinic',choices('services'),'',false,'Any clinic allowed'),duty=select('Duty type',choices('assignment_types'),'',false,'Any duty type allowed');
  const text=area('Note (optional, seen by coordinators)','',2);text.input.maxLength=1000;
  text.wrap.classList.add('span-2');allDay.wrap.classList.add('span-2');
  const show=()=>{const weekly=mode.input.value==='weekly';dates.hidden=weekly;days.wrap.hidden=period.hidden=!weekly;
    start.input.required=end.input.required=weekly;
    from.wrap.hidden=until.wrap.hidden=allDay.input.checked;from.input.required=until.input.required=!allDay.input.checked;};
  mode.input.addEventListener('change',show);allDay.input.addEventListener('change',show);show();
  const status=el('div',{class:'span-2',role:'status',hidden:true});
  form.append(...(person?[person.wrap]:[]),mode.wrap,dates,days.wrap,period,status,allDay.wrap,from.wrap,until.wrap,clinic.wrap,duty.wrap,text.wrap);
  const selection=()=>{
    const weekly=mode.input.value==='weekly',chosen=picked.values(),weekdays=days.values().map(Number);
    const person_id=person?person.input.value:ctx.me.person_id!;
    const asked=weekly?dateRangeDays(dateValue(start.input),dateValue(end.input)).filter(d=>weekdays.includes((new Date(d+'T12:00:00Z').getUTCDay()+6)%7)):chosen;
    return {person_id,weekly,chosen,weekdays,asked};
  };
  // A date check never submits an offer. Only Send may do that, after checking the same person and dates.
  let version=0;
  const preview=()=>void checkDates(selection()).catch(reportError);
  async function checkDates({person_id,asked}:ReturnType<typeof selection>){
    const mine=++version;
    status.replaceChildren();status.hidden=true;
    if(!person_id||!asked.length)return false;
    const result=await readOutcome(()=>get<Eligibility>(`/api/requests/overtime-eligibility?starts_on=${asked[0]}&ends_on=${addDays(asked[asked.length-1],1)}${person?'&person_id='+encodeURIComponent(person_id):''}`),
      e=>!e.offers.length);
    if(mine!==version||!alive(form))return false;
    status.hidden=false;
    if(result.status==='unavailable'){
      status.append(unavailableNote('overtime eligibility for these dates',result.error,{retry:preview,what:'overtime eligibility for these dates',compact:true}));
      return false;
    }
    const missing=asked.filter(d=>!result.data.offers.some(o=>o.starts_on===d));
    if(missing.length){
      status.append(note(`${person_id===ctx.me.person_id?'You':fullNameOf(ctx.catalogues.people?.find(p=>p.id===person_id))} can’t be offered overtime on ${missing.slice(0,3).map(d=>formatDate(d)).join(', ')}${missing.length>3?` and ${plural(missing.length-3,'more day')}`:''}: no overtime rule covers ${missing.length>1?'these days':'that day'}.`,'warning'));
      return false;
    }
    status.textContent='Overtime rules cover the selected dates.';
    return true;
  }
  for(const control of [person?.input,mode.input,dates,days.wrap,start.input,end.input])control?.addEventListener('change',preview);
  for(const control of [start.input,end.input])control.addEventListener('input',()=>{
    if(!dateValue(control)){++version;status.hidden=true;status.replaceChildren();}
  });
  preview();
  return async()=>{
    const input=selection(),{weekly,chosen,weekdays,person_id}=input;
    if(weekly&&!weekdays.length)throw new Error('Choose at least one day.');
    if(!weekly&&!chosen.length)throw new Error('Choose at least one date.');
    if(!person_id)throw new Error('Choose a person.');
    if(!input.asked.length)throw new Error('Choose a period that includes the selected days.');
    if(!await checkDates(input))throw new Error('');  // the form already shows the result next to the dates
    const r=await command<{message:string}>('request.create',{kind:'overtime_availability',person_id,
      starts_on:weekly?dateValue(start.input):chosen[0],ends_on:weekly?dateValue(end.input):addDays(chosen[chosen.length-1],1),
      ...(weekly?{weekdays}:{dates:chosen}),...(allDay.input.checked?{}:{start_time:from.input.value,end_time:until.input.value}),
      service_id:clinic.input.value||null,assignment_type_id:duty.input.value||null,note:text.input.value});
    notify(r.message);await ctx.refresh();};
}
/** Each day from `start` up to (not including) `end`. */
function dateRangeDays(start:string,end:string){const out:string[]=[];for(let d=start;d&&end&&d<end&&out.length<400;d=addDays(d,1))out.push(d);return out;}
/** An offer's days, hours and scope in words ("Tue, Thu · 16:00–22:00 · Urgent Care"). */
function overtimeWords(r:Row){
  // The requests API names the clinic and duty type each offer references, even one the person's lines no longer allow.
  const o=r.overtime||{},name=(id:string|null,label:string|null)=>id?label||labelOf(undefined):'';
  const days=o.weekdays?.length?'Every '+weekdayNames(o.weekdays,true):plural((o.dates||[]).length,'date');
  const hours=o.start_time&&!(o.start_time==='00:00'&&o.end_time==='24:00')?`${o.start_time}–${o.end_time}`:'all day';
  return [days,hours,name(o.service_id,o.service_name),name(o.assignment_type_id,o.assignment_type_name)].filter(Boolean).join(' · ');
}

// ---- Words for a row ----
/** Secondary type label under a row's title: omitted when it matches the title, for leave (its icon and sr-only word say
 *  it, LIVE-05), or when it is only the generic "Other request" bucket under a named request kind (Meeting, Clinic change…). */
const typeSubWord=(r:Row)=>{
  const kind=kindWord(r);
  return !kind||kind===title(r)||r.type==='leave'||kind===REQUEST_TYPES.other?'':kind;
};
/** Type column cell: icon, request title once, sr-only "Leave" for named leave types, and only non-redundant sub-labels. */
export function requestTypeCell(r:Row):HTMLElement{
  const heading=title(r),kind=kindWord(r),sub=[typeSubWord(r),calendarOnly(r),nonBlocking(r)?NOT_BLOCKING:''].filter(Boolean).join(' · ');
  return el('span',{class:'request-type'},el('span',{class:'request-icon','aria-hidden':'true'},icon(rowIcon(r))),
    // Leave shows only its type ("Annual", LIVE-05): the icon says leave, so its word is still read out (hidden icon).
    el('span',{class:'request-title'},el('strong',{},heading),r.type==='leave'&&heading!==kind?el('span',{class:'sr-only'},' '+kind):null,sub?el('small',{class:'muted'},sub):null));
}
/** The panel's subtitle: type and person, without repeating the title ("Leave" over "Leave · Alex") or generic "Other request". */
/** The kind without its leave type ("Approve leave", not "Approve annual"). */
const kindTitle=(r:Row)=>title({...r,leave_type_id:null});
const panelSub=(r:Row,own=false)=>[kindWord(r)===REQUEST_TYPES.other?'':kindWord(r),own?'':(r.person_id?fullName(r.person_id,r.person_name):r.person_name)||r.calendar_entry_name].filter(x=>x&&x!==title(r)).join(' · ');
export const requestTypeText=(r:Row)=>[title(r),kindWord(r)!==title(r)?kindWord(r):'',calendarOnly(r)].filter(Boolean).join(' ');
/** The reader's own request (not a swap, which always has two people). */
const ownRequest=(ctx:Context,r:Row)=>r.source!=='swap'&&!!ctx.me.person_id&&r.person_id===ctx.me.person_id;
/** A request's first and last day (both included) in the department's calendar: what Dates · Start / End filter on. */
const firstDay=(r:Row,zone:string)=>{const v=r.start||r.offered_assignment?.start;return v?toLocal(v,zone).slice(0,10):r.first_day||r.starts_on||'';};
const lastDay=(r:Row,zone:string)=>{const v=r.end||r.offered_assignment?.end;
  if(v){const t=toLocal(v,zone);return startsDay(v,zone)?lastIncludedDate(t):t.slice(0,10);}
  if(r.source==='pattern'||r.source==='scheduling_fact')return r.ends_on?lastIncludedDate(r.ends_on):'';  // ends_on is exclusive; none: End is empty
  return r.last_day||firstDay(r,zone);};
export const requestWhenNode=(r:Row,zone:string)=>dateUnits(whenParts(r,zone));
const SPACE_VERBS=new Set(['Approve','Decline','Change','Open','Select']);
/** Short human-readable summary of a request row for accessible names: person display name (or calendar subject),
 *  request title, and formatted date/period. Never exposes raw login handles. */
export function requestSummary(r:Row,zone:string):string{
  const who=r.source==='swap'
    ?[fullName(r.proposer_person_id,r.proposer_name),fullName(r.recipient_person_id,r.recipient_name)].filter(Boolean).join(' and ')
    :fullName(r.person_id,r.person_name)||calendarOnly(r);
  const heading=title(r),period=when(r,zone);
  const parts=[who,heading&&heading!==who?heading:'',period].filter(Boolean);
  return parts.join(', ')||heading||'request';
}
/** Contextual accessible name for a Request row control: keeps the visible label first (WCAG 2.5.3 Label in Name). */
export function requestActionLabel(verb:string,r:Row,zone:string):string{
  const summary=requestSummary(r,zone);
  if(!summary)return verb;
  return SPACE_VERBS.has(verb)?`${verb} ${summary}`:`${verb}: ${summary}`;
}
export {title as requestTitle,panelSub as requestPanelSub,when as requestWhen,firstDay as requestFirstDay,lastDay as requestLastDay,sortKey as requestSortKey,actions as requestRowActions};
// Dates never act on the day a fact was proposed: undated rows have no Start, End or date to sort on (the server's
// sort_by=when reads a fact's starts_on too, undated last); Proposed is its own property.
const proposedAt=(r:Row)=>String(r.proposed_at||r.created_at||'');
const sortKey=(r:Row)=>String(r.start||r.first_day||r.starts_on||r.offered_assignment?.start||'');
/** The duties a swap names, in reading order; `named` draws a duty's name (on its own, so its letters never move the date). */
function swapParts<T>(r:Row,zone:string,named:(name:string)=>T):(T|string)[]{
  const duty=(a:Row|null)=>a?[named(String(a.type)),` ${formatDate(a.start,zone)}`]:['a duty in return'];
  return [...duty(r.offered_assignment),...(r.kind==='give'?[' given away']:[' for ',...duty(r.counteroffered_assignment)]),...(r.reason?[' · ',named(r.reason)]:[])];
}
function detail(r:Row,zone:string,ctx?:Context){
  if(isOvertime(r))return overtimeWords(r);
  if(r.source==='scheduling_fact'){
    const proposer=r.proposer_person_id?fullName(r.proposer_person_id,r.proposer_name):String(r.proposer_name||'');
    return [...factWords(r),...(proposer?['proposed by '+proposer]:[])].join(' · ');
  }
  if(r.source==='pattern')return `${weekdayNames(r.weekdays,true)} · ${r.start_time}–${r.end_time}${r.note?' · '+r.note:''}`;
  if(r.source==='wish')return `${plural(r.points,'point')}${r.note?' · '+r.note:''}`;
  if(r.source==='swap')return swapParts(r,zone,name=>name).join('');
  // Recorded leave: its note when the department shows reviewers the details (the server decides); its type only when
  // the title does not already say it ("Annual" / "Details: Annual" said it twice).
  if(r.source==='availability')return [leaveTypeName(r)===title(r)?'':leaveTypeName(r),r.private_reason].filter(Boolean).join(' · ');
  if(r.source==='request'&&r.kind==='rotation_change')return r.summary||'';
  // SX-08: a Can't make it says what the server disclosed to this reader (leave_reason_display): its category, its note.
  if(isAbsenceReport(r))return absenceWords(r.details?.absence_reason,r.details?.note);
  if(r.source==='request'&&r.rota_status)return 'Linked rota: '+statusLabel(r.rota_status).toLowerCase();
  // An approved clinic change or meeting needs a coordinator to put it in a rota (Link rota) until one is linked.
  if(r.source==='request'&&r.stage==='approved'&&['clinic_change','meeting'].includes(r.kind))return 'Scheduling action pending';
  return '';
}
export function requestDetailNode(r:Row,zone:string,ctx:Context,full=true):(Node|string)[]|string{
  if(r.source==='scheduling_fact'){
    const words=factWords(r),parts:(Node|string)[]=words.flatMap((w,i)=>[...(i?[' · ']:[]),w]);
    if(r.proposer_name||r.proposer_person_id)parts.push(...(parts.length?[' · ']:[]),'proposed by ',personRef(r.proposer_person_id,r.proposer_name,ctx.navigate,{full,missing:'Someone'}));
    return parts;
  }
  return r.source==='swap'?swapParts<Node>(r,zone,name=>bidi(name)):detail(r,zone,ctx);
}
const detailNode=requestDetailNode;
/** Duties on rotas still being planned that the request overlaps (schedule_impact: sent to coordinators and approvers). */
const draftDuties=(r:Row)=>Number(r.schedule_impact?.draft_count)||0;
/** Whether approving it changes any rota, published or still being planned. */
const affects=(r:Row)=>!!r.impact_count||draftDuties(r)>0;
/** What the request does to the rotas, in words: the published places it opens and the first days, then the duties on
 *  rotas still being planned (so a reviewer never approves leave blind to a draft it breaks). */
/** Your own request on days you are on duty: said to you plainly ("You're on duty Thu 8 Oct"), not as the reviewer's
 *  "Approving opens 1 place". '' when it touches none of your duties. */
function ownDuty(r:Row){
  const days=[...new Set(((r.schedule_impact?.duties||r.impact||[]) as Row[]).map(i=>i.day))].sort();
  return days.length?`You're on duty ${days.slice(0,2).map(shortDay).join(', ')}${days.length>2?' '+moreWords(days.length-2):''}`:'';
}
function impactWords(r:Row,own=false){
  if(r.stage!=='waiting'&&r.stage!=='approved')return '';
  const n=r.impact_count;if(n===undefined)return '';
  if(own&&ownDuty(r))return ownDuty(r);
  const drafts=draftDuties(r);if(!n&&!drafts)return r.stage!=='waiting'?'':r.schedule_impact?'No duty affected':'No published duty affected';
  const days=[...new Set((r.impact as Row[]).map(i=>i.day))],list=days.slice(0,2).map(shortDay).join(', ')+(days.length>2?' '+moreWords(days.length-2):'');
  const duties=(r.schedule_impact?.duties||[]) as Row[];
  const rotaNames=(published:boolean)=>[...new Set(duties.filter(d=>Boolean(d.publication_id)===published&&d.rota_name).map(d=>String(d.rota_name)))].join(', ');
  const publishedRotas=n?rotaNames(true):'',published=statusLabel('published');
  return [n?(r.stage==='waiting'?`Approving opens ${plural(n,'place')} · ${list}`:`${plural(n,'place')} to cover · ${list}`):'',
    n?(publishedRotas?`${publishedRotas} (${published})`:published):'',
    drafts?`${plural(drafts,'duty','duties')} in ${rotaNames(false)||'a rota being planned'} (not yet published)`:''].filter(Boolean).join(' · ');
}
/** Every rota duty it overlaps, published or still being planned (staff see only their published ones). */
function scheduleWords(s:Row){
  if(!s.count)return 'No duty affected';
  return `Affects ${plural(s.count,'duty','duties')} · `+(s.draft_count?`${s.published_count} published, ${s.draft_count} not yet published`:'published');
}
const publishedCover=(r:Row)=>r.source==='request'&&r.impact_count?'Approving records the absence. The coordinator arranges cover for its published duties.':'';
/** Why a request is where it is (the status tip and the side panel). */
function stageDetail(r:Row,ctx?:Context,history?:readonly SwapHistoryEvent[]){
  if(r.source==='swap'){const declined=declinedSwapBy(r,history);return swapNext(declined?{...r,declined_by_name:declined}:r,ctx,history);}
  if(r.source==='wish')return r.stage==='open'?(r.locked?'The rota for these days has been submitted; the outcome comes with publication.':'Auto-schedule tries to grant it; the outcome comes with publication.')
    :r.outcome==='partly'?'Partly granted':r.stage==='approved'?'Granted':r.stage==='declined'?'Not granted; later wishes count for more':'';
  if(r.source==='availability')return r.stage==='withdrawn'?'Retracted; it no longer counts'
    :r.counts_as_unavailable===false?'Recorded; does not block duty assignment':'Recorded; counts in every rota check';
  if(r.source==='scheduling_fact')return r.proposed_by===ctx?.me.identity_id&&!r.can_decide?'You proposed it; another approver decides'
    :r.can_decide||!ctx?.permits(CAPABILITY.APPROVER)?'An approver decides':'Another approver decides: you cannot approve a change about yourself';
  // Your own request is decided by someone else (an independent decision), so it offers you no Approve.
  if(r.stage==='waiting'&&ctx&&!mayDecide(ctx.me,'request.decide',ownDecision(ctx,r))&&hasAccess(ctx.me.roles,capabilityForRole(decider(r)))) return `Another ${decider(r)} decides: you can't approve your own request`;
  if(r.stage==='waiting')return decider(r)===roleForCapability(CAPABILITY.COORDINATOR)?'A coordinator decides':r.kind==='rotation_change'?'A programme lead decides':'An approver decides';
  if(isOvertime(r)&&r.stage==='approved')return 'Overtime may be offered on these days, within the department’s limits. It does not promise a duty.';
  return r.decision_reason||'';
}

const mine=(ctx:Context,r:Row)=>r.created_by===ctx.me.identity_id||(!!ctx.me.person_id&&r.person_id===ctx.me.person_id);
// Approval follows the request's subjects. Authorship also matters when withdrawing.
const ownDecision=(ctx:Context,r:Row)=>ownRequest(ctx,r)||(!!ctx.me.person_id&&r.source==='request'&&r.details?.swap?.person_id===ctx.me.person_id);
/** Requests, weekly availability and facts this person may decide now: the server says so per row (can_decide), with the
 *  same check the decision enforces (approver or programme-lead scope, coordinator for patterns, self-approval permission). */
function decidable(r:Row){
  return r.can_decide===true&&(r.source==='scheduling_fact'||r.stage==='waiting');
}
const decide=(r:Row,approve:boolean,reason:string,balance_confirmation?:string)=>r.source==='request'?command('request.decide',{decision:approve?'approve':'reject',reason,balance_confirmation},r.id,r.revision)
  :command('availability_pattern.decide',{decision:approve?'approve':'decline',reason},r.id,r.revision);
/** Recorded leave and availability (coordinators): the universal Change… (retype, re-date, retract) for the records
 *  selected, previewed and applied as one change with one Undo. Operator bulk is desktop only. */
function recordedChange(ctx:Context,rows:Row[],table:string):BulkAction[]{
  const recorded=rows.filter(r=>r.source==='availability');
  if(!recorded.length||!ctx.permits(CAPABILITY.COORDINATOR)||phoneQuery.matches)return [];
  return [{label:recorded.length<rows.length?`Change ${recorded.length} recorded…`:'Change…',icon:'edit',primary:true,
    run:(_:string[],done:()=>void)=>openChange({collection:'availability',noun:['leave record','leave records'],ids:recorded.map(r=>r.id),
      revision:id=>recorded.find(r=>r.id===id)?.revision,table,onDone:async()=>{done();await ctx.refresh();}})}];
}
/** Approve or decline several atomically with one reason and one Undo (request.decide_many); each has its own audit event. */
function bulkDecide(ctx:Context,rows:Row[]):BulkAction[]{
  // Each fact has its own decision and optional draft checks.
  const open=rows.filter(r=>r.source!=='scheduling_fact'&&decidable(r));if(!open.length)return [];
  return ([true,false] as const).map(approve=>({label:`${approve?'Approve':'Decline'} ${open.length}`,icon:approve?'check' as const:'close' as const,danger:!approve,
    run:(_:string[],done:()=>void)=>{
      if(open.length>MAX_REQUEST_DECISIONS){notify(`Select at most ${MAX_REQUEST_DECISIONS} requests for one decision.`,'error');return;}
      // One Decline many at every width (reason, schedule impact, armed red confirm); Approve takes an optional note,
      // as a single Approve does.
      if(!approve){declineMany(ctx,open,done);return;}
      confirmAction(`Approve ${plural(open.length,'request')}`,'Each person is told.',
        reason=>approveWithBalance(undefined,confirmations=>holdUndo(()=>command<{records:Row[]}>('request.decide_many',{
          items:open.map(r=>({id:r.id,expected_revision:r.revision,source:r.source,balance_confirmation:confirmations.get(r.id)})),decision:'approve',reason})),
          async reply=>{done();notify(`${plural(reply.records.length,'request')} approved.`);await ctx.refresh();}),'Approve all',undefined,true,false,'Reason',true);}}));
}
/** Decline several: the required reason, what it does to the schedule, and the armed confirm; a dialog on a desktop and
 *  a bottom sheet on a phone. */
function declineMany(ctx:Context,open:Row[],done:()=>void){
  const {dialog}=showDialog(`Decline ${plural(open.length,'request')}`,'Each person is told.',(body,close,tryClose)=>{
    const reason=area('Reason','',3);reason.input.required=true;reason.input.minLength=3;
    const places=open.reduce((n,r)=>n+(Number(r.impact_count)||0),0),affected=open.filter(affects).length;
    const impact=el('div',{class:'bulk-sheet-impact',role:'status'},icon(affected?'alert':'check'),
      affected?`${plural(affected,'request touches','requests touch')} the schedule${places?` · ${plural(places,'place')}`:''}. Declining keeps those duties as they are.`:'No duty is affected.');
    // One decision in flight: the button says Saving… and cannot send it twice.
    const go=armed(button(`Decline ${open.length}`,async()=>{if(!reason.input.reportValidity())return;
      go.disabled=true;go.replaceChildren('Saving…');
      try{await holdUndo(async()=>{const reply=await command<{records:Row[]}>('request.decide_many',{items:open.map(r=>({id:r.id,expected_revision:r.revision,source:r.source})),decision:'reject',reason:reason.input.value});
        close();done();notify(`${plural(reply.records.length,'request')} declined.`);await ctx.refresh();});}
      finally{if(go.isConnected){go.disabled=false;go.replaceChildren(`Decline ${open.length}`);}}},'danger'),`Confirm decline ${open.length}?`);
    body.append(reason.wrap,impact,el('div',{class:'form-footer'},button('Cancel',tryClose,'secondary'),go));reason.input.focus();});
  if(phoneQuery.matches)dialog.classList.add('bulk-sheet');
}
/** A row's next step for this person (buttons) and the rest (the ⋯ menu); the side panel shows both. */
function actions(ctx:Context,r:Row,hooks:RequestHooks,contextual=false):{buttons:HTMLElement[];menu:RowAction[]}{
  const coordinator=ctx.permits(CAPABILITY.COORDINATOR),zone=ctx.me.organisation.timezone,buttons:HTMLElement[]=[],menu:RowAction[]=[];
  const who=fullName(r.person_id,r.person_name)||'They';
  if(r.source==='scheduling_fact'&&decidable(r)){
    const family=FACT_FAMILY[r.kind],said=[when(r,zone),detail(r,zone)].filter(Boolean).join(' · ');
    buttons.push(formButton('Approve',async()=>{const {fact}=await get<{fact:Row}>(`/api/requests/all?id=${encodeURIComponent(r.id)}`);
      await ruleReview({...fact,name:title(r)},true,true,ctx.refresh,(kind,id)=>labelOf(ctx.catalogues[kind]?.find(x=>x.id===id)),zone,false,[],title(r),said,ctx,family);},'primary small'),
      formButton('Decline',()=>confirmAction(`Decline ${title(r).toLowerCase()}`,`${fullName(r.person_id,r.person_name)||r.calendar_entry_name||''} · ${said}. Nothing changes; the proposal stays in the history.`,
        async reason=>{await command(`${family}.decline`,{reason},r.id,r.revision);notify('Declined.');void ctx.refresh();},'Decline'),'ghost small'));
  }else if(decidable(r)){
    // A decision's dialog closes once it is saved; the list reloads behind it (LIVE-57), never under a "Saving…" dialog.
    const self=ownDecision(ctx,r),cover=publishedCover(r);
    const words=r.source==='pattern'?'counts as unavailable at these times in every rota check':isOvertime(r)?'may be offered overtime on these days, within the department’s limits':impactWords(r)||'is told';
    buttons.push(formButton('Approve',()=>confirmAction(`Approve ${kindTitle(r).toLowerCase()}`,`${who} · ${when(r,zone)}. ${words[0].toUpperCase()+words.slice(1)}.${cover?' '+cover:''}${r.source==='request'&&draftDuties(r)?' On rotas being planned, each overlapping duty shows as a conflict to replace.':''}`,
      reason=>approveWithBalance(r.id,confirmations=>decide(r,true,reason,confirmations.get(r.id)),()=>{notify(r.source==='pattern'?'Weekly availability approved.':`Approved · ${who} is told.`);void ctx.refresh();}),'Approve',self?selfApprovedBadge():undefined,!self,false,'Reason',true),'primary small'),
      formButton('Decline',()=>confirmAction(`Decline ${kindTitle(r).toLowerCase()}`,'Say why, so they can plan around it.',async reason=>{await decide(r,false,reason);notify(r.source==='pattern'?'Weekly availability declined.':`Declined · ${who} is told.`);void ctx.refresh();},'Decline',self?selfApprovedBadge():undefined),'ghost small'));
  }
  // An approved (or later retired) calendar protection is managed (Retire, Undo, Restore) in its own panel, reached from its
  // request in the Decided history: an approver needs no Programmes access for it (JC-01). The panel offers only what this role may do.
  if(r.source==='scheduling_fact'&&r.kind==='protected_time'&&['active','retired'].includes(r.status)&&r.calendar_entry_id&&ctx.permits(CAPABILITY.APPROVER))
    buttons.push(button('Manage protection',()=>calendarProtectionPanel(ctx,ctx.catalogues.programme_calendar_entries?.find(e=>e.id===r.calendar_entry_id)||{id:r.calendar_entry_id,name:r.calendar_entry_name} as Row),'secondary small'));
  if(r.source==='swap'){const s=swapActions(ctx,r);buttons.push(...s.buttons);menu.push(...s.menu);}
  const editableWish=r.source==='wish'&&r.stage==='open'&&!r.locked&&(coordinator||r.person_id===ctx.me.person_id);
  if(r.source==='wish'&&r.stage==='open'&&rotaWish(ctx,r))menu.push({label:ROTA_WISH,icon:'calendar',form:true,run:()=>wishForRota(ctx,r,ctx.refresh)});
  if(editableWish){
    buttons.push(button('Change',async()=>{const data=await wishData(r.first_day,r.person_id);
      formDialog('Change wish',`Wish points: ${data.budget_points} per ${data.period}.`,form=>wishFields(ctx,form,data,r.person_id,false,r.first_day,r,ctx.refresh),'Save wish');},'ghost small'));
    menu.push({label:'Withdraw wish',icon:'close',danger:true,run:async()=>{await command('wish.withdraw',{reason:'Withdrawn'},r.id,r.revision);notify('Wish withdrawn. Its points are free again.');await ctx.refresh();}});
  }
  // Their own "Can't make it" waiting for cover: Withdraw is one press on the row (the coordinator is told), with Undo.
  if(r.source==='request'&&r.stage==='waiting'&&r.created_by===ctx.me.identity_id&&REQUEST_FORM_KINDS.some(kind=>kind.value===r.kind))
    buttons.push(formButton('Change request',()=>formDialog('Change request','',form=>availabilityFields(ctx,form,true,{edit:r}),'Save changes'),'ghost small'));
  if(isAbsenceReport(r)&&r.stage==='waiting'&&mine(ctx,r))buttons.push(withdrawReport(r,()=>void ctx.refresh(),contextual?zone:undefined));
  else if(r.source==='request'&&(r.stage==='waiting'||r.stage==='approved'&&(isOvertime(r)||r.can_withdraw_approved_leave===true))
      &&(r.created_by===ctx.me.identity_id||ownRequest(ctx,r))){
    const overtime=isOvertime(r),label=overtime?'Withdraw offer':'Withdraw request';
    const explanation=`${title(r)} · ${when(r,zone)}. ${overtime?`${r.person_id===ctx.me.person_id?'You':fullName(r.person_id,r.person_name)||'They'} will no longer be offered overtime on these days.`:r.stage==='approved'?'The approved leave is withdrawn.':'It will no longer wait for a decision.'}`;
    menu.push({label,icon:'close',danger:true,run:()=>formDialog(label,explanation,()=>async()=>{
      await withdrawRequest(r);notify(overtime?'Offer withdrawn.':'Request withdrawn.');await ctx.refresh();
    },label)});
  }
  if(r.source==='request'&&r.stage==='approved'&&coordinator&&!isOvertime(r))menu.push({label:r.workspace_id?'Change rota link':'Link rota',icon:'calendar',run:()=>linkRota(ctx,r)});
  // A rare correction: in the menu, not a button on every row.
  const record=r.source==='availability'?(r.stage==='approved'?{id:r.id,revision:r.revision}:null):r.record_id&&!r.record_retracted?{id:r.record_id,revision:r.record_revision}:null;
  // Single edit of what the Bulk editor changes (M1): the record's own edit command and roles (editRoles).
  if(r.source==='availability'&&r.stage==='approved'&&ctx.permits(...(editRoles('availability')||[])))menu.push({label:'Change leave record',icon:'edit',run:()=>availabilityEditForm(ctx,r,ctx.refresh)});
  if(record&&coordinator)menu.push({label:'Retract leave record',icon:'close',danger:true,run:()=>confirmAction('Retract leave record','A correction: the original stays in the history. Coverage is checked again.',
    async reason=>{await command('availability.retract',{reason},record.id,record.revision);notify('Record retracted.');await ctx.refresh();},'Retract',undefined,true)});
  if(r.source==='pattern'&&['waiting','approved'].includes(r.stage)&&(coordinator||r.person_id===ctx.me.person_id))menu.push({label:'End this pattern',icon:'close',danger:true,run:()=>confirmAction('End weekly availability','From now on these times are no longer blocked.',
    async reason=>{await command('availability_pattern.end',{reason},r.id,r.revision);notify('Weekly availability ended.');await ctx.refresh();},'End pattern',undefined,true)});
  const first=(r.schedule_impact?.duties||r.impact||[])[0];
  if(first)menu.push({label:'Show in Schedule',icon:'calendar',run:()=>hooks.showDay(first.day,r.person_id)});
  // List rows and cards repeat the same visible button text ("Approve", "Decline", ...), so each gets a distinct
  // contextual accessible name starting with its visible label (WCAG 2.5.3). The single-request side panel keeps concise names.
  if(contextual)for(const b of buttons){if(!b.hasAttribute('aria-label')){const text=(b.textContent||'').trim();if(text)b.setAttribute('aria-label',requestActionLabel(text,r,zone));}}
  return {buttons,menu};
}

/** Link the draft or amendment handling an approved request (traceability; review and publication stay separate). */
async function linkRota(ctx:Context,request:Row){
  const zone=ctx.me.organisation.timezone,start=toLocal(request.start,zone).slice(0,10),end=addDays(toLocal(request.end,zone).slice(0,10),1);
  const data=await get(`/api/workspaces?start=${start}&end=${end}`);
  const work:Row[]=data.workspaces.filter((w:Row)=>w.status!=='superseded');
  if(request.workspace_id&&!work.some(w=>w.id===request.workspace_id))work.unshift((await rotaMeta(request.workspace_id)).workspace);
  formDialog('Link request to rota','Link the draft or amendment handling this request. Its duties still need review and publication.',form=>{
    const workspace=select('Related rota',[{value:'',label:'No linked rota'},...work.map(w=>({value:w.id,label:`${w.name} · ${formatDate(w.starts_on)} · ${statusLabel(w.status)}`}))],request.workspace_id||'',false);
    const reason=area('Link reason','');reason.input.required=true;reason.input.minLength=3;reason.input.maxLength=500;
    form.append(workspace.wrap,reason.wrap);
    if(data.has_more)form.append(note('Showing the latest 100 rotas in this period.','warning'));
    return async()=>{const before=request.workspace_id||null;
      const r=await command<{record:Row}>('request.link_rota',{workspace_id:workspace.input.value||null,reason:reason.input.value},request.id,request.revision);
      // No server reverse: Undo links the rota it had before (maintenance).
      const undo=()=>command('request.link_rota',{workspace_id:before,reason:'Undo'},r.record.id,r.record.revision).then(()=>{notify('Undone. The previous link is back.');return ctx.refresh();},e=>notify((e as Error).message,'error',undefined,e));
      notify('Related rota saved.','success',{label:'Undo',run:undo});await ctx.refresh();};
  },'Save link');
}

// ---- Wish points ----
/** Wish calendar and its help belong to the collection toolbar; staff keep their current points visible.
 *  The calendar opens below its controls (not a dialog, so Undo stays reachable) and stays open across redraws. */
let calendarOpen=false;
function wishControls(ctx:Context,w:WishPoints){
  const own=w.used!==undefined;
  const box=el('div',{id:'request-wish-calendar',class:'request-wish-calendar'});
  let summary=own?wishSummary(w):null;
  // Open, the calendar's own meter (for the month it shows) is the one shown, and the tool keeps the shared open mark (.is-open).
  const show=()=>{box.hidden=!calendarOpen;if(summary)summary.hidden=calendarOpen;calendar.setAttribute('aria-expanded',String(calendarOpen));calendar.classList.toggle('is-open',calendarOpen);if(!calendarOpen){box.replaceChildren();return;}
    box.replaceChildren(skeleton('lines'));
    wishesPanel(ctx,ctx.refresh).then(n=>box.replaceChildren(n),e=>box.replaceChildren(readFailed('the wish calendar',e,show)));};
  // Visible label on desktop; collapses to an icon tool at narrow widths via the shared toolbar rules.
  const calendar=el('button',{type:'button',class:'dt-tool','aria-controls':'request-wish-calendar','aria-label':'Wish calendar','data-tip':'Wish calendar'},icon('calendar'),el('span',{class:'dt-tool-label'},'Wish calendar'));
  calendar.addEventListener('click',()=>{calendarOpen=!calendarOpen;show();});
  show();
  const update=(next:WishPoints)=>{if(next.used!==undefined){const fresh=wishSummary(next);fresh.hidden=calendarOpen;if(summary)summary.replaceWith(fresh);else calendar.before(fresh);summary=fresh;}if(calendarOpen)show();};
  return {actions:el('div',{class:'request-wishes',role:'group','aria-label':own?'Wish points':'Wishes'},summary,calendar),calendar:box,update};
}
function wishSummary(w:WishPoints){
  return el('span',{class:'request-wish-summary'},el('meter',{min:0,max:w.budget_points,value:w.used,low:Math.ceil(w.budget_points*0.7),high:w.budget_points,optimum:0,'aria-label':`${w.used} of ${w.budget_points} wish points used in ${periodName(w.period,w.start)}`}),
    // maintenance: the line names what it counts (the request type's own word); "N left" would say the numbers twice (N-12).
    el('span',{class:'request-wish-words'},`${REQUEST_TYPES.wish} points: ${w.used} of ${w.budget_points} used in ${periodName(w.period,w.start)}`),
    (w.multiplier||1)>1?badge(`Next wishes count ×${w.multiplier}`,'warn'):null);
}

// ---- Side panel ----
/** Both swap parties remain individually reachable, including a received request's proposer. A list cell names them
 *  with the department's label (`labelled`); the panel's facts keep the full name. */
/** A calendar fact belongs to a calendar entry, not a person: its name is shown as the subject. */
const calendarOnly=(r:Row)=>r.source==='scheduling_fact'&&!r.person_id?String(r.calendar_entry_name||''):'';
/** Subject label for cards and the side panel: Calendar for calendar-scoped facts, People for swaps, else Person. */
export const requestSubjectLabel=(r:Row)=>r.source==='scheduling_fact'&&!r.person_id?'Calendar':r.source==='swap'?'People':'Person';
export function requestPeople(ctx:Context,r:Row,labelled=false):Node|string{
  if(r.source==='scheduling_fact'&&!r.person_id)return calendarOnly(r)||'—';
  const people=r.source==='swap'?[[r.proposer_person_id,r.proposer_name],[r.recipient_person_id,r.recipient_name]].filter(([id,name])=>id||name):[[r.person_id,r.person_name]];
  return el('span',{},...people.flatMap(([id,name],i)=>[...(i?[' · ']:[]),personRef(id,name,ctx.navigate,{full:!labelled,missing:'—'})]));
}
export function requestHistoryActorNode(e:{actor?:string|null;actor_person_id?:string|null},ctx:Context):HTMLElement|null{
  if(!e.actor&&!e.actor_person_id)return null;
  return personRef(e.actor_person_id,e.actor,ctx.navigate,{full:true});
}
const EVENTS:Record<string,string>={'request.link_rota':'Rota linked','request.create':'Submitted','request.edit':'Changed','request.undo_edit':'Change undone','request.withdraw':'Withdrawn','wish.create':'Added',
  'availability.record':'Recorded','availability.update':'Changed','availability.restore':'Restored','availability.undo_create':'Removed','availability_pattern.propose':'Proposed','availability_pattern.restore':'Restored','availability.retract':'Retracted','availability_pattern.end':'Ended','wish.update':'Changed','wish.withdraw':'Withdrawn','wish.restore':'Restored',
  'swap.offered':'Offered','swap.accept':'Accepted','swap.counteroffer':'Offered a duty in return','swap.confirm':'Confirmed','swap.prepare':'Rota change prepared','swap.prepare_again':'Rota change prepared again','swap.still_waits':'Waits for approval',
  'swap.prepare_refused':'Not prepared automatically · needs a coordinator','swap.publish_refused':'Not published automatically · needs a coordinator','swap.published':'Published','swap.ended':'Ended','swap.expired':'Ended',
  'swap.withdraw':'Withdrawn','swap.withdrawn':'Withdrawn','swap.reject':'Declined','swap.rejected':'Declined',
  'request.undo':'Decision undone','request.restore':'Restored','availability_pattern.undo':'Decision undone','swap.undo':'Step undone','swap.reopened':'Open again'};
/** A decision's own word comes from where the request now stands; once a decision was undone, that is no longer known. */
const FACT_EVENTS:Record<string,string>={propose:'Proposed',activate:'Approved',decline:'Declined',undo:'Undone',retire:'Retired'};
export function eventWord(r:Row,action:string,undone=false,event?:SwapHistoryEvent,history?:readonly SwapHistoryEvent[]){
  const fact=/^(?:person\.workload|person\.overtime|calendar\.protection)\.(\w+)$/.exec(action);if(fact)return FACT_EVENTS[fact[1]]||'Changed';
  if(action==='created'&&r.source==='scheduling_fact')return 'Proposed';
  if(action==='created')return r.source==='availability'?'Recorded':r.source==='wish'?'Added':r.source==='pattern'?'Proposed':'Submitted';
  if(action.endsWith('.decide')&&(undone||r.stage==='waiting'))return 'Decided';
  if(action==='request.decide')return stageWord(r.stage);
  if(action==='availability_pattern.decide')return r.stage==='declined'?'Declined':'Approved';
  if(r.source==='swap'&&(action==='swap.withdraw'||action==='swap.withdrawn')&&event?.actor){
    const proposer=history?.find(x=>x.action==='swap.offered')?.actor||r.proposer_name;
    if(proposer&&event.actor!==proposer)return 'Declined';
  }
  // maintenance: a verb this list does not know reads as a plain change, never the raw command name.
  return EVENTS[action]||'Changed';
}
/** One request in full: status, facts, schedule impact, actions and history. Its address is #requests?open=<id>. */
function showPanel(ctx:Context,row:Row|null,hooks:RequestHooks,setQuery:(change:(q:URLSearchParams)=>void)=>void,id=row?.id||'',position?:PanelPosition,onResolved?:()=>void){
  dockPanel({key:'request',className:'request-panel',title:row?title(row):'Request',sub:row?panelSub(row,ownRequest(ctx,row)):'',position,mark:rowMark(id),
    // Closed here (not by leaving the page): the address no longer opens it.
    onClose:leaving=>{if(panel?.id===id){panel=null;if(!leaving)setQuery(q=>q.delete('open'));}},
    build:d=>fillPanel(ctx,id,hooks,setQuery,d,row,onResolved)});
}
export type ReplacesState=
  |{status:'none'}
  |{status:'loading'}
  |{status:'loaded';text:string}
  |{status:'unavailable';error:unknown};
/** The replaced scheduling fact for the request side panel: its prior value, a compact loading cue, or an honest
 *  unavailable/refused notice (403 shows the shared role-refusal copy with no details or retry; other errors offer Retry). */
export function replacesFactNode(state:ReplacesState,retry:()=>void):Node|string|null{
  if(state.status==='none')return null;
  if(state.status==='loading')return skeleton('line','Loading the previous value…');
  if(state.status==='loaded')return state.text||null;
  return unavailableNote('the previous value',state.error,{retry,what:'the previous value',compact:true});
}
/** `row`: the request as the list just read it (the same item the detail read returns). The panel draws from it at once
 *  (after a save, the list read after it), and its history follows from the detail read: never a blank wait for a
 *  second read of what is already on the page. */
function fillPanel(ctx:Context,id:string,hooks:RequestHooks,setQuery:(change:(q:URLSearchParams)=>void)=>void,d:Dock,row:Row|null=null,onResolved?:()=>void){
  const zone=ctx.me.organisation.timezone;
  if(!row)d.body.append(skeleton('lines'));
  const self={id,close:d.close,refresh:(next?:Row)=>{if(next)draw(next);void fill();}};panel=self;
  setQuery(q=>q.set('open',id));
  // The leave balances are read once per panel: the detail's redraw keeps them unless the stage they project from changed.
  let balances:{waiting:boolean;node:HTMLElement}|null=null;
  let drawnSnapshot:string|null=null,statusSlot:HTMLElement|null=null,historySlot:HTMLElement|null=null;
  let latestItem:Row|null=null,latestHistory:RequestListDetail['history']|undefined;
  let replaces:ReplacesState={status:'none'},replacesId='',replacesTurn=0;
  const markControls=(node:Element,prefix:string)=>{
    node.querySelectorAll<HTMLElement>(FOCUS_CONTROLS).forEach((control,i)=>{
      if(!control.hasAttribute('data-focus-key'))control.setAttribute('data-focus-key',`${prefix}:${i}:${(control.getAttribute('aria-label')||control.textContent||control.tagName).trim()}`);
    });
  };
  // A save made in this panel redraws it wherever it was opened (issue 2743): the Requests list's reload already reads it
  // again, a person's Leave & requests does not, and a stale draw would send the pre-save revision with the next action.
  let reads=0;
  const here:Context=Object.assign(Object.create(ctx),{refresh:async()=>{const before=reads;await ctx.refresh();if(panel===self&&reads===before)await fill();}});
  const loadReplaces=async(priorId:string)=>{
    const turn=++replacesTurn;
    try{
      const outcome=await readOutcome(()=>get<RequestListDetail>(`/api/requests/all?id=${encodeURIComponent(priorId)}`),r=>!r?.item);
      if(panel!==self||turn!==replacesTurn)return;
      replaces=outcome.status==='unavailable'?{status:'unavailable',error:outcome.error}
        :outcome.status==='loaded'?{status:'loaded',text:[...factWords(outcome.data.item as Row),when(outcome.data.item as Row,zone)].filter(Boolean).join(' · ')}
          :{status:'unavailable',error:new Error('The previous value is no longer available.')};
      if(latestItem)draw(latestItem,latestHistory);
    }catch(e){if(!sessionChanged(e))reportError(e);}
  };
  const fill=async()=>{
    reads++;
    let data:RequestListDetail;
    try{data=await get(`/api/requests/all?id=${encodeURIComponent(id)}`);}
    catch(e){if(panel!==self)return;const failed=readFailed('the request',e,fill);
      // Drawn from the row: only its history failed to load.
      const history=d.body.querySelector('.request-history-wait');if(history)history.replaceWith(failed);else d.body.replaceChildren(failed);return;}
    if(panel!==self)return;
    const item:Row=data.item;
    if(item.source==='swap'&&(item.effective_status||item.status)==='withdrawn'){
      const decliner=swapDeclinedBy(item,data.history),prev=swapDecliners.get(String(item.id));
      swapDecliners.set(String(item.id),decliner);
      if(decliner&&prev!==decliner)onResolved?.();
    }
    latestItem=item;latestHistory=data.history;
    const nextReplacesId=item.source==='scheduling_fact'&&data.fact?.replaces_id?String(data.fact.replaces_id):'';
    replacesId=nextReplacesId;
    if(nextReplacesId){
      if(replaces.status==='none'){replaces={status:'loading'};draw(item,data.history);}
      await loadReplaces(nextReplacesId);
    }else{
      replaces={status:'none'};
      draw(item,data.history);
    }
  };
  const draw=(r:Row,history?:RequestListDetail['history'])=>{
    const own=ownRequest(ctx,r);
    // "An approver decides" says nothing to the person who decides: their decision buttons are below.
    // Decision reason already sits in the facts list below; don't echo it a second time beside the status badge.
    const decisionReason=typeof r.decision_reason==='string'?r.decision_reason.trim():'';
    const rawWhy=decidable(r)&&r.source!=='scheduling_fact'?'':stageDetail(r,ctx,history);
    const why=decisionReason&&rawWhy.trim()===decisionReason?'':rawWhy;
    const shownHistory=history?history.filter(e=>!(e.action==='created'&&history.some(x=>x!==e&&eventWord(r,x.action)===eventWord(r,'created')))):null;
    // The current decision's reason is already shown in Decision reason above; omit the duplicate line on that latest
    // matching decision event while keeping the factual History entry (action, actor, Self-approved badge, timestamp)
    // and any earlier distinct reasons intact.
    let latestDecisionIdx=-1;
    if(shownHistory&&decisionReason){
      for(let i=shownHistory.length-1;i>=0;i--){
        const e=shownHistory[i];
        if(!e.action.endsWith('.undo')&&typeof e.reason==='string'&&e.reason.trim()===decisionReason){latestDecisionIdx=i;break;}
      }
    }
    const statusNode=el('div',{class:'request-status'},statusBadge(requestStage(r,history),requestStageWord(r,ctx,history)),r.self_approved?selfApprovedBadge():null,why?el('span',{class:'muted'},why):null);
    const historyNode=el('section',{class:'request-section'},el('h3',{},'History'),!shownHistory?el('div',{class:'request-history-wait'},skeleton('lines','Loading the history…')):el('ol',{class:'request-history'},...shownHistory.map((e,i)=>{
      const actorNode=requestHistoryActorNode(e,ctx);
      const showWhy=!!e.reason&&!(e.action.endsWith('.undo')&&/^Undo\b/.test(e.reason))&&i!==latestDecisionIdx;
      return el('li',{},
      el('span',{class:'request-history-what'},el('strong',{},eventWord(r,e.action,shownHistory.some(x=>x.action.endsWith('.undo')),e,shownHistory)),...(actorNode?[' · ',actorNode]:[]),e.self_approved?selfApprovedBadge():'',
        e.leave_balance_overdrawn?badge('Approved below zero','warn'):null),
      // An undo's reason is the generic "Undo": "Decision undone" says it all.
      el('small',{class:'muted'},`${formatDate(e.at,zone)} ${formatTime(e.at,zone)}`),showWhy?el('p',{class:'request-history-why'},e.reason):null);})));
    markControls(historyNode,`request-panel:${id}:history`);
    const replacesNode=replacesFactNode(replaces,()=>{if(replacesId)void loadReplaces(replacesId);});
    const snapshot=JSON.stringify([r,replaces.status,replaces.status==='loaded'?replaces.text:replacesTurn]);
    // When the detail read returns the same item already drawn from the list row, update only the status and history
    // sections in place so focused controls in Facts, Schedule or Actions are never torn down mid-interaction.
    if(snapshot===drawnSnapshot&&statusSlot?.isConnected&&historySlot?.isConnected){
      if(!history)return;
      const oldStatus=statusSlot,oldHistory=historySlot;
      keepFocus(oldStatus,()=>oldStatus.replaceWith(statusNode));
      keepFocus(oldHistory,()=>oldHistory.replaceWith(historyNode));
      statusSlot=statusNode;historySlot=historyNode;
      return;
    }
    const {buttons,menu}=actions(here,r,hooks);
    d.setHead(title(r),panelSub(r,own));
    // Your own request does not name you again; a reviewer sees whose it is.
    const detailContent=detailNode(r,zone,ctx,true);
    const hasDetail=Array.isArray(detailContent)?detailContent.length>0:Boolean(detailContent);
    const swapTurnaround=r.source==='swap'?turnaroundNode(r.viewer_turnaround,'request-turnaround',{includeIsolated:true}):null;
    const facts:[string,Node|string|(Node|string)[]][]=[...(own?[]:[[requestSubjectLabel(r),requestPeople(ctx,r)] as [string,Node|string]]),['Dates',requestWhenNode(r,zone)],...(nonBlocking(r)?[['Duties',NOT_BLOCKING] as [string,string]]:[]),...(hasDetail?[['Details',detailContent] as [string,string|(Node|string)[]]]:[]),
      ...(replacesNode?[['Replaces',replacesNode] as [string,Node|string]]:[]),
      ...(swapTurnaround?[['Your turnaround',swapTurnaround] as [string,Node]]:[]),
      ...(r.private_reason&&r.source!=='availability'?[['Reason (visible to approvers)',r.private_reason] as [string,string]]:[]),...(r.decision_reason?[['Decision reason',r.decision_reason] as [string,string]]:[])
    ];  // a swap's message is in its Details
    const factsNode=el('dl',{class:'request-facts'},...facts.flatMap(([k,v])=>{
      const dd=el('dd',/^(Details|Reason|Decision)/.test(k)?{'data-private':''}:{},...(Array.isArray(v)?v:[v]));
      markControls(dd,`request-panel:${id}:fact:${k}`);
      return [el('dt',{},k),dd];
    }));
    // schedule_impact (published and draft duties) when the server sends it; otherwise the publication-only impact.
    const s:Row|undefined=r.schedule_impact,duties:Row[]=s?s.duties:r.impact||[],impact:number|undefined=s?s.count:r.impact_count;
    const waiting=r.stage==='waiting';
    if(!(r.source==='request'&&r.kind==='leave'&&(own||r.can_decide===true)))balances=null;
    else if(balances?.waiting!==waiting)balances={waiting,node:loadLeaveBalances(`/api/requests/${encodeURIComponent(r.id)}/leave-balances`,waiting)};
    const balance=balances?.node;
    const cover=decidable(r)?publishedCover(r):'';
    const impactNode=impact!==undefined?el('section',{class:'request-section'},el('h3',{},'Schedule'),el('p',{},own&&ownDuty(r)?ownDuty(r):s?scheduleWords(s):impactWords(r,own)),
      duties.length?el('ul',{class:'request-impact-list'},...duties.map(i=>el('li',{},el('span',{},[shortDay(i.day),i.start?`${formatTime(i.start,zone)}–${formatTime(i.end,zone)}`:'',i.type,i.rota_name].filter(Boolean).join(' · '),
          i.publication_id||i.status?statusBadge(i.publication_id?'published':i.status):null),
        button('Show in Schedule',()=>{d.close();hooks.showDay(i.day,r.person_id);},'ghost small',{'aria-label':`Show ${shortDay(i.day)} in Schedule`})))):null,
      impact>duties.length?el('p',{class:'muted'},`and ${impact-duties.length} more`):null,
      cover?el('p',{},cover):null):null;
    if(impactNode)markControls(impactNode,`request-panel:${id}:impact`);
    const actionsNode=buttons.length||menu.length?el('div',{class:'request-actions request-foot'},...buttons,...menu.filter(a=>a.label!=='Show in Schedule').map(a=>{
      const b=button(a.label,()=>a.run(),a.danger?'danger small':'secondary small');return a.armed?armed(b):b;})):null;
    if(actionsNode)actionsNode.querySelectorAll<HTMLElement>(FOCUS_CONTROLS).forEach(control=>{
      if(!control.hasAttribute('data-focus-key'))control.setAttribute('data-focus-key',`request-panel:${id}:action:${(control.getAttribute('aria-label')||control.textContent||control.tagName).trim()}`);
    });
    keepFocus(d.body,()=>d.body.replaceChildren(
      statusNode,
      factsNode,
      ...(balance?[balance]:[]),
      ...(impactNode?[impactNode]:[]),
      historyNode,
      ...(actionsNode?[actionsNode]:[])));
    drawnSnapshot=snapshot;statusSlot=statusNode;historySlot=historyNode;
  };
  if(row)draw(row);
  void fill();
}
