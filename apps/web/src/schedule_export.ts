/** Print or export a Schedule view: one dialog with a live paged preview, presets (print_presets.ts) and every page
 *  setting. The view is copied (never moved), cleaned of controls and laid out in real pages here: column headers
 *  repeated, a row split only when it is taller than a page (between whole sessions, teams or trainees), a group header
 *  kept with its first row, page numbers counted. The preview is those pages,
 *  so it prints as it shows. PDF goes through the browser's print window (vector, searchable text), PNG through the
 *  feedback capture's renderer one page per image at the chosen image quality (never the screen's pixel density), CSV from
 *  the view's table (a view without one is drawn as the List). Always in the light theme. */
import {el,button,withIcon,select,check,field,notify,showDialog,popover,download,fileName,icon,iconButton,multiPick,phoneQuery,plural,dayRange,formatDay,readFailed,WEEKDAYS,legend,emptyLine} from './dom.js';
import {ApiError,downloadBlob,sessionChanged,type BinaryDownloadOptions,type BinaryDownloadResult} from './api.js';
import {dateRange,dateValue} from './date_picker.js';
import {segment} from './view_settings.js';
import {render} from './feedback_capture.js';
import {zipStore} from './zip.js';
import {savedViewItems,builtinViewItems,fetchViews,type SavedView} from './table_view.js';
import {PRINT_IMAGE_DPI,PRINT_MIN_SCALE_DEFAULT,PRINT_MIN_SCALE_LIMITS,PRINT_SETS_LIMIT,SCHEDULE_EXPORT_MAX_SHIFTS,SCHEDULE_EXPORT_PATH,type PrintSettings,type PublishedScheduleSource,type ScheduleExportDraft,type ScheduleExportInput,type ScheduleExportPublished,type ScheduleExportRange,type TableViewDefinition,type TableViewDefaults} from './generated.js';
import {BUILT_INS,INCLUDES,normalise,samePrint,samePreset,applyPreset,startingPreset,listPresets,session,openingPrint,dpiOf,PRINT_KEY,type Print,type Include} from './print_presets.js';
import {TERMS} from './terms.js';
import {renderSchedulePrint,type PrintData} from './schedule_print.js';

export interface ExportSource{
  /** The view's name ("Week", or a saved view's name), the period on screen and the department. */
  title:string;period:string;department:string;
  /** "Published", a published version, or the draft's name and stage; a draft is marked "Draft, not published". */
  status:string;draft:boolean;
  /** Who exports, for "Printed by … on …". */
  by:string;
  /** The active filters as "Name: value", for Include › Active filters. */
  filters:string[];
  /** The view panel (the grid and its key); it is copied, never moved. */
  view:HTMLElement;
  /** Opt in to the slice-0 paper rules in cleanCopy (no controls, one header row, no empty weeks/lanes/groups, sessions stack); off by default. */
  prune?:boolean;
  /** The days this copy was asked for (its range within the chosen dates) and those it draws (without the weekdays the view hides). */
  days?:{asked:string[];shown:string[]};
  /** Department week start (Monday 0 … Sunday 6) for week-aware horizontal day-column splitting. */
  weekStart?:number;
  /** Each group (People × Days, drawn with `groups`): who is in each group over the whole range, and blocking leave by
   *  person and day (absent: this role cannot read leave). */
  group?:ExportGroups;away?:Map<string,Set<string>>;leavePartial?:boolean;
  /** Structured Week/Month schedule data for the dedicated data-driven paper renderer (schedule_print.ts). */
  data?:PrintData;
}
/** What the Schedule offers the dialog: the view on screen, its saved views, and drawing another view or range. */
export interface ExportHost{
  /** Saved Schedule views ("What") and the weekdays each shows (Monday 0 … Sunday 6; null: every day). */
  views:{id:string;name:string;weekdays?:number[]|null}[];
  /** The weekdays the view on screen shows, and the first and last day it shows (Range › Choose dates starts there). */
  weekdays?:number[]|null;days:[string,string];
  /** Whether a rota is in view (Range › This rota). */
  rota:boolean;
  /** Department readability floor for Fit on one page (defaults to PRINT_MIN_SCALE_DEFAULT). */
  minScale?:number;
  /** Department week start (Monday 0 … Sunday 6) for week-aware horizontal day-column splitting. */
  weekStart?:number;
  /** Draws the view and range asked for behind the dialog, one chunk per week or month when pages break so, and
   *  returns a copy of each (the view on screen as it is, when nothing else is asked); `restore` puts the Schedule back.
   *  `from` and `to` (Choose dates) draw exactly those days, each chunk clipped to them. */
  draw(o:{view_id:string|null;range:Print['range'];from?:string;to?:string;chunk:'week'|'month'|null;table:boolean;groups?:boolean;stop?:()=>boolean}):Promise<ExportSource[]>;
  restore():void;
  /** Coordinators and admins share presets and set the department's default. */
  canShare:boolean;
  /** The saved view on screen: the print settings last used from it, and `keep` to record them on Print or Save
   *  (absent when this person cannot change the view). */
  kept?:PrintSettings|null;
  keep?:(print:Print)=>void;
  /** The published rota's own print sheet (server HTML), when there is one to print. */
  publishedSheet?:()=>void;
  /** View settings in display-only mode (Rows and columns, Properties, Colour by, List columns, Density) for this
   *  export alone; `changed` draws the preview again. */
  adjust?:(panel:HTMLElement,close:()=>void,changed:()=>void)=>void;
  /** A picked person (Search or Filter): who each duty lists in this export (Show). */
  people?:{options:[string,string][];value:()=>string;set:(key:string)=>void};
  /** Images for › Each group (roles with schedule.read_team only): the saved Schedule views a group can be (department
   *  ones first; `filtered` false holds everyone), whether a view draws People × Days (null: the one on screen), and
   *  whether this role reads leave. */
  groups?:{views:{id:string;name:string;filtered:boolean}[];people:(view_id:string|null)=>boolean;leave:boolean};
  /** Server-side schedule export (3-sheet .xlsx workbook and grouped CSV via POST /api/schedule/export). */
  serverExport?:ServerExportContext;
  /** A host that draws its own pages (Rules): the formats, built-in presets, views and Include labels it offers, the
   *  settings it keeps for the session, and the pages or text for settings. Range, Page break, Scale, Colour and saved
   *  presets are not offered. */
  paged?:{formats:[Print['format'],string][];presets:typeof BUILT_INS;includes:[Include,string][];session:typeof session;
    pages(s:Print):Promise<Paged>};
}
/** A host's drawing: the pages to print (`doc`) or the text to save, the summary and the file name. */
export type Paged={doc?:HTMLElement;text?:string;summary:string;name:string};
export type ExportFormat=Print['format']|'xlsx';
export type ScheduleExportGrouping=NonNullable<ScheduleExportInput['grouping']>;
export type CsvRows='list'|ScheduleExportGrouping;
export type ServerExportWhat='rota'|'shown'|'mine';
export type ServerExportRangeMode='rota'|'view'|'dates';
export interface ServerExportShiftRef{
  id:string;
  /** Local date (YYYY-MM-DD) when the session starts, for intersecting Shown here with a chosen sub-range. */
  day?:string;
  /** Inclusive local end date (YYYY-MM-DD) of the session, for overnight overlap checks. */
  endDay?:string;
}
export interface ServerExportRota{
  source:ScheduleExportDraft|ScheduleExportPublished;
  name:string;
  /** Inclusive first day of the rota (YYYY-MM-DD). */
  starts_on:string;
  /** Exclusive end day of the rota (YYYY-MM-DD): ends_on for drafts, in_force_until for publications. */
  ends_on:string;
  draft:boolean;
}
export interface ServerExportContext{
  rota:ServerExportRota|null;
  unavailableReason?:string;
  teamRead:boolean;
  myPersonId:string|null;
  filteredPersonId?:string|null;
  filteredPersonName?:string;
  shownShifts:readonly ServerExportShiftRef[];
  myShownShifts:readonly ServerExportShiftRef[];
  screenDays:[string,string];
  download?:(path:string,options?:BinaryDownloadOptions)=>Promise<BinaryDownloadResult>;
}
export interface ServerExportRequestOptions{
  rota:ServerExportRota;
  format:'csv'|'xlsx';
  grouping?:ScheduleExportGrouping;
  what:ServerExportWhat;
  rangeMode:ServerExportRangeMode;
  screenDays?:[string,string];
  customDates?:[string,string];
  teamRead:boolean;
  myPersonId?:string|null;
  filteredPersonId?:string|null;
  shownShifts?:readonly (string|ServerExportShiftRef)[];
  myShownShifts?:readonly (string|ServerExportShiftRef)[];
}
export const CSV_ROWS:[CsvRows,string][]=[['list','As in the list'],['day','By day'],['person','By person'],['service','By service']];
export const WORKBOOK_SHEETS:[ScheduleExportGrouping,string,string][]=[
  ['day','By day','Chronological by session date and time'],
  ['person','By person','Grouped by assigned person'],
  ['service','By service','Grouped by service'],
];
const GROUPING_LABELS:Record<ScheduleExportGrouping,string>={day:'By day',person:'By person',service:'By service'};
const shiftIsoDay=(day:string,delta:number)=>new Date(Date.parse(day+'T12:00:00Z')+delta*864e5).toISOString().slice(0,10);
/** Convert a generated PublishedScheduleSource (carrying `sequence` and `in_force_until`) into the export source contract. */
export function publishedExportSource(src:Pick<PublishedScheduleSource,'id'|'sequence'|'in_force_until'>,current=true):ScheduleExportPublished{
  return {kind:'published',id:src.id,sequence:src.sequence,current,in_force_until:src.in_force_until};
}
/** True when the chosen format + CSV row grouping uses POST /api/schedule/export rather than client-side list export. */
export const isServerScheduleExport=(format:ExportFormat,csvRows:CsvRows):boolean=>format==='xlsx'||(format==='csv'&&csvRows!=='list');
/** Build the exact POST /api/schedule/export JSON body: omits `grouping` for .xlsx, preserves `sequence` on published
 *  sources, uses exclusive `range.end`, omits `shift_ids` for whole-rota / my-duties exports, and enforces staff scope. */
export function buildScheduleExportRequest(opts:ServerExportRequestOptions):ScheduleExportInput{
  if(opts.format==='csv'&&!opts.grouping)throw new Error('Choose a row grouping for CSV');
  const body:ScheduleExportInput={source:opts.rota.source,format:opts.format};
  if(opts.format==='csv'&&opts.grouping)body.grouping=opts.grouping;
  let range:ScheduleExportRange|undefined;
  if(opts.rangeMode==='dates'&&opts.customDates){
    range={start:opts.customDates[0],end:shiftIsoDay(opts.customDates[1],1)};
  }else if(opts.rangeMode==='view'&&opts.screenDays){
    const rawStart=opts.screenDays[0],rawEnd=shiftIsoDay(opts.screenDays[1],1);
    if(rawStart<opts.rota.ends_on&&rawEnd>opts.rota.starts_on){
      const start=rawStart<opts.rota.starts_on?opts.rota.starts_on:rawStart;
      const end=rawEnd>opts.rota.ends_on?opts.rota.ends_on:rawEnd;
      if(start!==opts.rota.starts_on||end!==opts.rota.ends_on)range={start,end};
    }else{
      range={start:rawStart,end:rawEnd};
    }
  }
  if(range)body.range=range;
  if(!opts.teamRead){
    if(opts.myPersonId)body.person_id=opts.myPersonId;
  }else if(opts.what==='mine'&&opts.myPersonId){
    body.person_id=opts.myPersonId;
  }else if(opts.what==='shown'&&opts.filteredPersonId){
    body.person_id=opts.filteredPersonId;
  }
  if(opts.what==='shown'){
    const raw=opts.teamRead?(opts.shownShifts||[]):(opts.myShownShifts||[]);
    const ids:string[]=[],seen=new Set<string>();
    for(const item of raw){
      const ref:ServerExportShiftRef=typeof item==='string'?{id:item}:item;
      if(!ref.id||seen.has(ref.id))continue;
      if(range&&ref.day){
        const endDay=ref.endDay||ref.day;
        if(endDay<range.start||ref.day>=range.end)continue;
      }
      seen.add(ref.id);ids.push(ref.id);
    }
    body.shift_ids=ids;
  }
  return body;
}
function retryAfterSeconds(details:unknown,nowMs:number):number|null{
  if(!details||typeof details!=='object')return null;
  const raw=(details as {retry_after?:unknown;retryAfter?:unknown}).retry_after??(details as {retryAfter?:unknown}).retryAfter;
  if(raw===undefined||raw===null||raw==='')return null;
  const asNum=Number(raw);
  if(Number.isFinite(asNum)&&asNum>0)return Math.ceil(asNum);
  const parsed=Date.parse(String(raw));
  if(Number.isFinite(parsed)){const sec=Math.ceil((parsed-nowMs)/1000);return sec>0?sec:null;}
  return null;
}
/** Map POST /api/schedule/export errors (403, 404, 409 STALE_REVISION, 422 EXPORT_LIMIT/EXPORT_RANGE, 429 RATE_LIMITED) to clear dialog messages. */
export function scheduleExportErrorMessage(error:unknown,nowMs=Date.now()):string{
  if(error instanceof ApiError){
    if(error.status===409||error.code==='STALE_REVISION')return 'The rota changed. Reload the schedule and try again.';
    if(error.code==='EXPORT_LIMIT')return `This download exceeds the limit (${SCHEDULE_EXPORT_MAX_SHIFTS.toLocaleString('en-GB')} sessions or 25,000 rows). Choose a shorter date range or fewer sessions and try again.`;
    if(error.code==='EXPORT_RANGE')return 'Choose dates within the selected rota.';
    if(error.status===429||error.code==='RATE_LIMITED'){
      const sec=retryAfterSeconds(error.details,nowMs);
      return sec?`Too many downloads right now. Try again in ${plural(sec,'second')}.`:'Too many downloads right now. Try again in a moment.';
    }
    if(error.status===403)return error.message||'You do not have permission to download this schedule.';
    if(error.status===404)return 'This rota or one of its sessions is no longer available. Reload the schedule and try again.';
    return error.message||'The download failed. Try again.';
  }
  return error instanceof Error&&error.message?error.message:'The download failed. Try again.';
}
/** Safe fallback filename when a server response has no Content-Disposition filename. */
export function fallbackScheduleExportFilename(rota:Pick<ServerExportRota,'name'|'draft'|'starts_on'|'ends_on'>,format:'csv'|'xlsx',grouping?:ScheduleExportGrouping):string{
  const parts=['rota',rota.draft?'draft':'published',rota.name,grouping||'',rota.starts_on,rota.ends_on].filter(Boolean);
  return fileName(`${parts.join('-')}.${format}`);
}
const TOO_LARGE='The image is too large for this browser. Choose a lower image quality or a smaller paper, or save a PDF.';

type Paper=Print['paper'];
const PAPER:Record<Paper,[number,number]>={a4:[210,297],a3:[297,420],letter:[215.9,279.4],legal:[215.9,355.6]};  // mm, portrait
const MARGIN:Record<Print['margins'],number>={narrow:6,normal:12,wide:20};  // mm
export const TEXT:Record<Print['text_size'],number>={small:.85,normal:1,large:1.2};
const PX=96/25.4;
/** The page in mm and its printable box in CSS px. */
export function pageBox(s:Pick<Print,'paper'|'orientation'|'margins'>){
  const [w,h]=PAPER[s.paper],[pw,ph]=s.orientation==='landscape'?[h,w]:[w,h],m=MARGIN[s.margins];
  return {pw,ph,m,width:Math.floor((pw-2*m)*PX),height:Math.floor((ph-2*m)*PX)};
}
/** A page's size in image pixels at `dpi` (the paper's millimetres, whatever the screen). */
export function pagePixels(s:Pick<Print,'paper'|'orientation'>,dpi:number){
  const [w,h]=PAPER[s.paper],[pw,ph]=s.orientation==='landscape'?[h,w]:[w,h];
  return {width:Math.round(pw/25.4*dpi),height:Math.round(ph/25.4*dpi)};
}
export const stamp=()=>new Intl.DateTimeFormat('en-GB',{day:'numeric',month:'short',year:'numeric',hour:'2-digit',minute:'2-digit'}).format(new Date());

/** What paper never shows, in every view (D-127 E2): fields, icon and text buttons, an empty state's icon, planner editing
 *  state (a lock, a selection box, a drag handle: DL-060), and what a view marks `data-export-skip`. Any other button is content drawn as a button and is kept as plain text. */
export const EXPORT_SKIP='input,select,textarea,.button,.icon-button,.empty-icon,.wk-lock,.wk-check-hit,[draggable=true],[data-export=skip],[data-export-skip]';
/** A copy of the view without controls, side panels, menus and live accents; every person in a busy cell shown.
 *  `prune` (default off, dev's export unchanged): the slice-0 paper rules below (E1/E2/E5/E7). */
function cleanCopy(view:HTMLElement,s:Print,prune=false):HTMLElement{
  const copy=view.cloneNode(true) as HTMLElement;
  copy.removeAttribute('id');
  copy.querySelectorAll('.wk-more,.rc-panel,.side-panel,.selection-bar,.wk-check,.bulk-check,.dt-check-hit,.popover,.dt-actions-col,[data-export-skip],.wk-toggle svg,.wk-bar,.spinner,.dt-resize').forEach(n=>n.remove());
  copy.querySelectorAll('[id]').forEach(n=>n.removeAttribute('id'));
  copy.querySelectorAll('.today,.is-today,.is-explained,.rk-hit,.is-new').forEach(n=>n.classList.remove('today','is-today','is-explained','rk-hit','is-new'));
  copy.querySelectorAll('[aria-current]').forEach(n=>n.removeAttribute('aria-current'));
  // Paper has no "+ N more": a cell whose people are only hidden shows them all (a person display's others stay counted).
  copy.querySelectorAll('.pill-more:not(.others)').forEach(n=>n.remove());copy.querySelectorAll('.pill-over').forEach(n=>n.classList.remove('pill-over'));
  copy.querySelectorAll<HTMLElement>(':is(.pchip,.team-box)[hidden]').forEach(n=>{n.parentElement?.querySelector(':scope>.pchip.more')?.remove();n.hidden=false;});
  copy.querySelectorAll('td:last-child:empty,th.dt-actions-col').forEach(n=>n.remove());
  copy.querySelectorAll('.lg-settings').forEach(n=>n.remove());
  if(!s.include.includes('key'))copy.querySelectorAll('.view-legend').forEach(n=>n.remove());
  if(prune){
    // Paper has no controls (D-127 E2), in every view: fields, icon and text buttons, an empty state's icon go; what is
    // drawn as a button but is content (a person's pill, a timeline bar, a group's name) stays as plain text.
    const empty=!!copy.querySelector('.empty-state');
    copy.querySelectorAll(EXPORT_SKIP).forEach(n=>n.remove());
    copy.querySelectorAll('button').forEach(b=>{const t=document.createElement('span');t.className=b.className;t.append(...b.childNodes);b.replaceWith(t);});
    copy.querySelectorAll('[role=button]').forEach(n=>n.removeAttribute('role'));
    copy.querySelectorAll('[tabindex]').forEach(n=>n.removeAttribute('tabindex'));
    copy.querySelectorAll('.wk-grid').forEach(g=>{
      // One header row (E5): a month's dated week bands stand for the weekday row above them (the planner repeats a band).
      if(g.querySelector(':scope>.mo-wk'))g.querySelector(':scope>.wk-head')?.remove();
      // No empty space (E7): a week with no sessions goes with its band, a lane with nothing on any day goes, and a group
      // left with no lanes and nothing counted goes.
      g.querySelectorAll(':scope>.mo-none:not(:has(.empty-state))').forEach(n=>{if(n.previousElementSibling?.matches('.mo-wk'))n.previousElementSibling.remove();n.remove();});
      const blank=(r:Element)=>[...r.querySelectorAll(':scope>.wk-cell')].every(c=>!(c.textContent||'').replace(/[\s—–-]/g,''));
      g.querySelectorAll(':scope>.wk-row:not(.wk-head,.mo-wk,.wk-group,.mo-none)').forEach(r=>{if(r.querySelector(':scope>.wk-cell')&&blank(r))r.remove();});
      [...g.querySelectorAll(':scope>.wk-group')].reverse().forEach(r=>{const next=r.nextElementSibling;
        if((!next||next.matches(r.matches('.wk-subgroup')?'.wk-group':'.wk-group:not(.wk-subgroup)'))&&blank(r))r.remove();});
    });
    // Several sessions in a day stack (E1): each session starts a new line; its people still flow side by side.
    copy.querySelectorAll('.wk-cell').forEach(c=>{let last='';
      for(const n of [...c.children] as HTMLElement[]){const id=n.dataset.shift||n.querySelector<HTMLElement>('[data-shift]')?.dataset.shift||'';
        if(id&&last&&id!==last)n.before(el('span',{class:'export-break','aria-hidden':'true'}));if(id)last=id;}});
    // Nothing to show: said in words, once (pagesOf keeps such a page only when every page would be one).
    if(empty||[...copy.querySelectorAll('.wk-grid')].some(g=>!g.querySelector(':scope>.wk-row:not(.wk-head,.mo-wk)')))copy.dataset.exportEmpty='';
  }
  // Paper has no today or screen "+N" overflow: drop them so the key lists only the marks the copy draws.
  copy.querySelectorAll('[data-lg*=":today"]').forEach(n=>{const v=n.getAttribute('data-lg')!.split(' ').filter(x=>!x.endsWith(':today')).join(' ');if(v)n.setAttribute('data-lg',v);else n.removeAttribute('data-lg');});
  copy.querySelectorAll<HTMLElement>('.view-legend').forEach(k=>{
    k.querySelectorAll('.lg-more').forEach(n=>n.remove());
    k.querySelectorAll<HTMLElement>('li[data-lg-entry][hidden]').forEach(li=>{li.hidden=false;});
    k.querySelectorAll<HTMLElement>('li[data-lg-entry]').forEach(li=>{if(!copy.querySelector(`[data-lg~="${CSS.escape(li.dataset.lgEntry!)}"]`))li.remove();});
    if(!k.querySelector('li[data-lg-entry]'))k.hidden=true;});
  return copy;
}

/** One page's compact key: dynamically filtered to symbols actually rendered inside `pageBody` (dropping screen-only
 *  markers like Today, screen "+N" legend overflow, and optional redundant duty-type entries in Week views). */
export function pageKey(legends:readonly HTMLElement[],pageBody:HTMLElement,dropDutyTypes=false):HTMLElement|null{
  const present=new Set<string>();
  for(const n of pageBody.querySelectorAll('[data-lg]')){
    for(const tok of (n.getAttribute('data-lg')||'').split(' '))if(tok)present.add(tok);
  }
  const filtered:HTMLElement[]=[];
  for(const src of legends){
    const clone=src.cloneNode(true) as HTMLElement;
    clone.hidden=false;
    clone.querySelectorAll('.lg-more').forEach(n=>n.remove());
    for(const li of clone.querySelectorAll<HTMLElement>('li[data-lg-entry]')){
      li.hidden=false;
      const entry=li.dataset.lgEntry||'',k=li.dataset.lgK||entry.slice(entry.indexOf(':')+1);
      if(k==='today'||(dropDutyTypes&&(k.startsWith('t:')||k.startsWith('c:t:')))||!present.has(entry))li.remove();
    }
    if(clone.querySelector('li[data-lg-entry]'))filtered.push(clone);
  }
  return filtered.length?el('div',{class:'export-key'},...filtered):null;
}

// ---- Pages ----
const PAGED='.wk-grid,.people-grid,.sd-tl,.sd-year,table';
type Unit={owners:HTMLElement[];top:number;bottom:number;kind:'head'|'group'|'row'};
/** The view's rows as they are drawn: grids whose rows are boxes, `display:contents` rows or bare cells side by side
 *  (one row per line), and table rows. Column headers and group headers are told apart. */
function unitsOf(c:HTMLElement):Unit[]{
  const owners=c instanceof HTMLTableElement?[...c.rows]:[...c.children] as HTMLElement[],out:Unit[]=[];
  for(const o of owners){
    const leaves=getComputedStyle(o).display==='contents'?[...o.children]:[o];
    const rects=leaves.map(l=>l.getBoundingClientRect()).filter(r=>r.height>0);if(!rects.length)continue;
    const top=Math.min(...rects.map(r=>r.top)),bottom=Math.max(...rects.map(r=>r.bottom));
    const kind=o.matches('.wk-head,.pg-head,.wk-corner,.sd-axis,thead>tr')?'head':o.matches('.mo-wk,.wk-group,.pg-group')?'group':'row';
    const last=out.at(-1);
    if(last&&Math.abs(last.top-top)<1){last.owners.push(o);last.bottom=Math.max(last.bottom,bottom);}
    else out.push({owners:[o],top,bottom,kind});
  }
  return out;
}
/** A row's day cells as cut points (px from the row's top, as drawn): in each cell, what may move to a next page, top to
 *  bottom. A piece is a whole session, or, in a session taller than a page, one of its teams or people, or, in a team
 *  taller than a page, its supervisor's line and each trainee. `ok`: a page may end after it (never after a supervisor
 *  alone, never inside a line of people side by side); `carry`: the supervisor's line a page starting at it repeats.
 *  `pad`: a cell's padding; `min`: the row's own head, which every page of the row repeats. */
export type Piece={top:number;bottom:number;ok:boolean;carry:number};
export type Cut={pad:number;min:number;cells:Piece[][]};
/** The next part of a row cut into `room`: in each cell, the pieces from `from` up to the last that ends in the room on a
 *  whole unit. Null when no cell has one that fits; `force` (an empty page) takes each cell's first whole unit anyway (a
 *  unit taller than a page; the summary counts it). */
export function sliceRow(r:Cut,from:number[],room:number,force:boolean):{to:number[];height:number}|null{
  let height=r.min,moved=false;
  const to=r.cells.map((ps,c)=>{
    const f=from[c];if(f>=ps.length)return f;
    const need=(j:number)=>r.pad+ps[f].carry+ps[j].bottom-ps[f].top;
    let j=-1;for(let k=f;k<ps.length;k++)if(ps[k].ok&&need(k)<=room)j=k;
    if(j<0&&force){j=f;while(j<ps.length-1&&!ps[j].ok)j++;}
    if(j<0)return f;
    moved=true;height=Math.max(height,need(j));return j+1;});
  return moved?{to,height}:null;
}
type Plan={rows:number[];carry:number;first:boolean;postOnly?:boolean;parts?:Record<number,{from:number[];to:number[]}>};
type Measured={copy:HTMLElement;container:HTMLElement|null;units:Unit[];heads:number;pre:number;post:number;after:boolean;heights:number[];cuts:Record<number,Cut>};
/** Rows to pages: the column header on each page (or the first), a group header never last on a page and repeated
 *  ("continued") above its rows on the next, a new page at each group when asked. A row taller than a page (with `cuts`)
 *  fills what is left of the page to its last whole unit and continues on the next pages, each day in its column.
 *  What follows the rows (`post`) stays on the page with the last rows, which move to a next page to keep it; a page of
 *  its own only for what is drawn there (`after`) and fits under no row, so a page with no rows is never drawn empty. */
export function plan(m:{units:{kind:Unit['kind']}[];heights:number[];pre:number;post:number;after?:boolean;cuts?:Record<number,Cut>},budget:{first:number;next:number},repeat:boolean,breakAt:(i:number)=>boolean):Plan[]{
  const heads=m.units.findIndex(u=>u.kind!=='head'),nHead=heads<0?m.units.length:heads;
  const headH=m.heights.slice(0,nHead).reduce((a,b)=>a+b,0);
  const pages:Plan[]=[];let cur!:Plan,used=0,group=-1;
  const open=(first:boolean)=>{cur={rows:[],carry:-1,first};pages.push(cur);used=(first?m.pre:0)+(first||repeat?headH:0);};
  const carry=()=>{if(group>=0){cur.carry=group;used+=m.heights[group];}};
  const room=()=>(cur.first?budget.first:budget.next)-used;
  open(true);
  for(let i=nHead;i<m.units.length;i++){
    const u=m.units[i],h=m.heights[i],r=m.cuts?.[i],tail=i===m.units.length-1?m.post:0;
    if(r&&h>budget.next){
      if(cur.rows.length&&breakAt(i)){open(false);carry();}
      let from=r.cells.map(()=>0);
      const done=(to:number[])=>to.every((t,c)=>t>=r.cells[c].length);
      for(;;){
        // An empty page (or one of group headers alone) always takes a part; a header left alone moves with it.
        const fresh=cur.rows.every(j=>m.units[j].kind==='group');let s=sliceRow(r,from,room(),fresh);
        // The part that ends the view leaves room for what follows it, or stops a unit earlier (forced: it stays).
        if(s&&tail&&done(s.to)&&s.height+tail>room())s=sliceRow(r,from,room()-tail,false)||(fresh?s:null);
        if(!s){const g=cur.rows.pop()!;
          if(m.units[g].kind==='group'){open(false);cur.rows.push(g);used+=m.heights[g];}else{cur.rows.push(g);open(false);carry();}
          continue;}
        cur.rows.push(i);(cur.parts??={})[i]={from,to:s.to};used+=s.height;
        if(done(s.to))break;
        from=s.to;open(false);carry();
      }
      continue;
    }
    const withNext=u.kind==='group'&&m.units[i+1]?.kind==='row'&&!(m.cuts?.[i+1]&&m.heights[i+1]>budget.next)?m.heights[i+1]:0;
    if(cur.rows.length&&(breakAt(i)||h+withNext+tail>room())){
      open(false);
      if(u.kind!=='group')carry();
    }
    cur.rows.push(i);used+=h;if(u.kind==='group')group=i;
  }
  if(m.after&&m.post>0&&used+m.post>(cur.first?budget.first:budget.next)&&cur.rows.length)pages.push({rows:[],carry:-1,first:false,postOnly:true});
  return pages;
}
/** Lays a copy out at the body's width and zoom (off screen, as print lays it out) and measures its rows as drawn on
 *  the paper: zoomed text wraps and rounds differently, so a height measured unzoomed times the zoom is not what is drawn. */
function cutOf(u:Unit,room:number):Cut|null{
  const cells=u.owners.flatMap(o=>[...o.querySelectorAll<HTMLElement>(':scope>.wk-cell')]);if(!cells.length)return null;
  const box=(n:Element)=>n.getBoundingClientRect(),y=(v:number)=>v-u.top;
  const head=u.owners.map(o=>o.querySelector(':scope>.wk-rowhead')).find(Boolean),cs=getComputedStyle(cells[0]);
  const cut:Cut={pad:parseFloat(cs.paddingTop)+parseFloat(cs.paddingBottom),min:head?box(head).height:0,cells:cells.map((cell,c)=>{
    cell.dataset.xcell=String(c);
    // The cell's sessions in order: a session is its people, teams and open places (cleanCopy's breaks between them).
    const sessions:HTMLElement[][]=[];let last='';
    for(const n of [...cell.children] as HTMLElement[]){if(n.matches('.export-break')||!box(n).height)continue;
      const id=n.dataset.shift||n.querySelector<HTMLElement>('[data-shift]')?.dataset.shift||last;
      if(!sessions.length||id!==last)sessions.push([]);sessions.at(-1)!.push(n);last=id;}
    const out:Piece[]=[],add=(els:HTMLElement[],top:number,bottom:number,ok=true,carry=0)=>{els.forEach(n=>n.dataset.xp=String(out.length));out.push({top:y(top),bottom:y(bottom),ok,carry});};
    for(const ss of sessions){
      const top=Math.min(...ss.map(n=>box(n).top)),bottom=Math.max(...ss.map(n=>box(n).bottom));
      if(bottom-top<=room){add(ss,top,bottom);continue;}
      for(const n of ss){const b=box(n),sup=n.querySelector<HTMLElement>(':scope.team-box>.tm-sup'),kids=[...n.querySelectorAll<HTMLElement>(':scope.team-box>.tm-kids>.tm-row')];
        if(b.height<=room||!sup||!kids.length){add([n],b.top,b.bottom);continue;}
        // A team taller than a page: its supervisor's line, then each trainee (the line repeats above the rest).
        n.dataset.xbox='';add([sup],b.top,box(sup).bottom,false);
        kids.forEach((k,j)=>add([k],box(k).top,j===kids.length-1?b.bottom:box(k).bottom,true,box(kids[0]).top-b.top));}
    }
    // People side by side end a page only at the end of their line.
    for(let j=1;j<out.length;j++)out[j].bottom=Math.max(out[j].bottom,out[j-1].bottom);
    out.forEach((p,j)=>{if(out[j+1]&&out[j+1].top<p.bottom-.5)p.ok=false;});
    return out;})};
  // A row tall only by its own head has nothing to move: it stays whole.
  return cut.cells.some(ps=>ps.length)?cut:null;
}
function measure(copy:HTMLElement,width:number,host:HTMLElement,zoom=1,room=0):Measured{
  const body=el('div',{class:'export-body'},copy);body.style.setProperty('width',width+'px');body.style.setProperty('zoom',String(zoom));
  host.replaceChildren(el('section',{class:'export-page export-sheet'},body));
  const container=[...copy.querySelectorAll<HTMLElement>(PAGED)].filter(n=>!n.parentElement?.closest(PAGED)).sort((a,b)=>b.offsetHeight-a.offsetHeight)[0]||null;
  const top=copy.getBoundingClientRect().top,bottom=copy.getBoundingClientRect().bottom;
  if(!container)return {copy,container,units:[],heads:0,pre:bottom-top,post:0,after:false,heights:[],cuts:{}};
  // Drawn after the rows (not only padding): from the rows' container up to the copy, a later sibling with a height.
  let after=false;for(let n:HTMLElement=container;n!==copy&&!after;n=n.parentElement!)for(let s=n.nextElementSibling;s&&!after;s=s.nextElementSibling)after=s.getBoundingClientRect().height>0;
  const units=unitsOf(container);
  const heights=units.map((u,i)=>(units[i+1]?.top??u.bottom)-u.top);
  // A row taller than a page (`room`, less the column header it repeats under) is cut where it may continue.
  const heads=units.findIndex(u=>u.kind!=='head'),fresh=room-heights.slice(0,heads<0?0:heads).reduce((a,b)=>a+b,0),cuts:Record<number,Cut>={};
  if(room)units.forEach((u,i)=>{const c=u.kind==='row'&&heights[i]>fresh&&cutOf(u,fresh);if(c)cuts[i]=c;});
  // Every page keeps the same columns: the widths drawn for the whole view, fixed.
  if(container instanceof HTMLTableElement){container.querySelectorAll<HTMLElement>('thead th').forEach(th=>th.style.setProperty('width',th.getBoundingClientRect().width/zoom+'px'));container.classList.add('fixed-cols');}
  else{const cols=getComputedStyle(container).gridTemplateColumns;if(cols&&cols!=='none')container.style.setProperty('grid-template-columns',cols);}
  units.forEach((u,i)=>u.owners.forEach(o=>o.dataset.xi=String(i)));container.dataset.xc='';
  return {copy,container,units,heads:heads<0?units.length:heads,pre:units.length?units[0].top-top:0,post:units.length?bottom-units.at(-1)!.bottom:0,after,heights,cuts};
}
/** One page's copy: the rows it holds, what comes before the rows on the first page, what comes after on the last. */
function pageCopy(m:Measured,p:Plan,last:boolean,repeat:boolean):HTMLElement{
  const copy=m.copy.cloneNode(true) as HTMLElement,c=copy.querySelector<HTMLElement>('[data-xc]');
  if(!c)return copy;
  const heads=p.first||repeat?m.units.slice(0,m.heads).map((_,i)=>i):[];
  const keep=new Set<number>([...heads,...(p.carry>=0?[p.carry]:[]),...p.rows]);
  c.querySelectorAll<HTMLElement>('[data-xi]').forEach(o=>{if(!keep.has(Number(o.dataset.xi)))o.remove();});
  if(p.carry>=0)c.querySelector(`[data-xi="${p.carry}"]`)?.classList.add('export-continued');
  // A row's part on this page: each day keeps the pieces from..to; a team keeps its supervisor's line above its trainees.
  for(const [i,{from,to}] of Object.entries(p.parts||{}))c.querySelectorAll<HTMLElement>(`[data-xi="${i}"]`).forEach(o=>{
    o.querySelectorAll<HTMLElement>(':scope>[data-xcell]').forEach(cell=>{const k=Number(cell.dataset.xcell),out=(n:HTMLElement)=>Number(n.dataset.xp)<from[k]||Number(n.dataset.xp)>=to[k];
      cell.querySelectorAll<HTMLElement>(':scope>[data-xbox]').forEach(b=>{const sup=b.querySelector<HTMLElement>(':scope>.tm-sup')!,kids=[...b.querySelectorAll<HTMLElement>(':scope>.tm-kids>[data-xp]')];
        if(kids.every(out)){b.remove();return;}
        kids.filter(out).forEach(n=>n.remove());
        if(out(sup)){const n=sup.querySelector('.pchip-name'),t=el('span',{class:'export-cont'},' (continued)');if(n)n.after(t);else sup.append(t);}});
      cell.querySelectorAll<HTMLElement>(':scope>[data-xp]').forEach(n=>{if(out(n))n.remove();});
      cell.querySelectorAll(':scope>.export-break').forEach(n=>{if(!n.previousElementSibling||n.previousElementSibling.matches('.export-break'))n.remove();});});
    if(from.some(f=>f>0)){const h=o.querySelector(':scope>.wk-rowhead');(h?.querySelector('.clamp-2')||h)?.append(' (continued)');}
  });
  // Before the rows on later pages, after them on all but the last: removed along the path from the rows to the copy.
  for(let n:HTMLElement=c;n!==copy;n=n.parentElement!){
    if(!p.first)while(n.previousElementSibling)n.previousElementSibling.remove();
    if(!last)while(n.nextElementSibling)n.nextElementSibling.remove();
  }
  if(p.postOnly)c.remove();
  return copy;
}
/** Cooperative ~16 ms frame budget for off-screen layout, pagination and PNG rasterization. */
export const FRAME_BUDGET_MS=16;
/** Yield once to the browser event loop (setTimeout(0) stays responsive in background tabs where rAF pauses). */
export const nextTick=():Promise<void>=>new Promise(resolve=>setTimeout(resolve,0));
/** Time-slicer that yields whenever elapsed work reaches `budgetMs` and checks `stop()` before and after each yield. */
export function timeSlicer(budgetMs=FRAME_BUDGET_MS,stop:()=>boolean=()=>false):()=>Promise<boolean>{
  let since=typeof performance!=='undefined'?performance.now():Date.now();
  const now=()=>typeof performance!=='undefined'?performance.now():Date.now();
  return async()=>{
    if(stop())return false;
    if(now()-since>=budgetMs){
      await nextTick();
      since=now();
      if(stop())return false;
    }
    return true;
  };
}
/** Valid department readability floor for Fit on one page (falls back to the contract default when unset or invalid). */
export function floorOf(minScale?:number|null):number{
  const v=Number(minScale);
  return typeof minScale==='number'&&Number.isFinite(v)&&v>=PRINT_MIN_SCALE_LIMITS.minimum&&v<=PRINT_MIN_SCALE_LIMITS.maximum?v:PRINT_MIN_SCALE_DEFAULT;
}
const weekKey=(d:string,weekStart:number)=>{const t=Date.parse(d+'T12:00:00Z'),dow=(new Date(t).getUTCDay()+6)%7;return iso(t-((dow-weekStart+7)%7)*864e5);};
/** Split ordered ISO day strings into week-aware horizontal column groups fitting `capacity` columns per page:
 *  packs whole calendar weeks (respecting `weekStart`, Monday 0 … Sunday 6) up to `capacity`; when a single week
 *  exceeds `capacity`, splits that week into the fewest equal column parts rather than cutting mid-week arbitrarily. */
export function dayRanges(days:readonly string[],capacity:number,weekStart=0):string[][]{
  if(!days.length)return [];
  const cap=Math.max(1,Math.floor(capacity)),ws=((Math.floor(weekStart)%7)+7)%7;
  if(days.length<=cap)return [[...days]];
  const weeks:string[][]=[];
  let curKey='';
  for(const d of days){
    const key=weekKey(d,ws);
    if(!weeks.length||key!==curKey){weeks.push([d]);curKey=key;}
    else weeks.at(-1)!.push(d);
  }
  const out:string[][]=[];
  let bucket:string[]=[];
  for(const wk of weeks){
    if(wk.length<=cap){
      if(bucket.length&&bucket.length+wk.length<=cap)bucket.push(...wk);
      else{if(bucket.length)out.push(bucket);bucket=[...wk];}
    }else{
      if(bucket.length){out.push(bucket);bucket=[];}
      const parts=Math.ceil(wk.length/cap),base=Math.floor(wk.length/parts),rem=wk.length%parts;
      let at=0;
      for(let p=0;p<parts;p++){const size=base+(p<rem?1:0);out.push(wk.slice(at,at+size));at+=size;}
    }
  }
  if(bucket.length)out.push(bucket);
  return out;
}
/** The zoom a page's content is drawn at, enforcing the readability floor in Fit on one page mode. */
function zoomOf(copy:HTMLElement,s:Print,box:ReturnType<typeof pageBox>,host:HTMLElement,room:number,floor:number):{zoom:number;hitFloor:boolean}{
  if(s.scale==='custom')return {zoom:s.scale_percent!/100,hitFloor:false};
  const t=TEXT[s.text_size];
  if(s.scale==='actual')return {zoom:t,hitFloor:false};
  // Each layout is of a fresh copy: measuring fixes a copy's columns at that width.
  // Zoomed text and borders round differently from zoom=1, so Fit width settles at the actual drawn zoom.
  const at=(width:number,zoom=1)=>measure(copy.cloneNode(true) as HTMLElement,width,host,zoom).copy;
  const fitW=(from:number)=>fitZoom(from,box.width,k=>at(box.width/k,k).scrollWidth*k,6);
  const start=s.scale==='fit_page'?Math.max(t,floor):t;
  const z=fitW(start);
  if(s.scale!=='fit_page')return {zoom:z,hitFloor:false};
  const h=fitZoom(z,room,k=>at(box.width/k,k).getBoundingClientRect().height);
  const raw=h<z?fitW(h):h;
  if(raw<floor-1e-6)return {zoom:floor,hitFloor:true};
  return {zoom:Math.max(floor,raw),hitFloor:false};
}
/** Summary notes for pages wider or taller than the paper, or split by the readability floor. */
export function exportNotes(s:Pick<Print,'scale'|'orientation'>&{paper?:Paper},clipped:boolean,tall:number,floorPages=0):string{
  const wide=!clipped?'':s.scale==='fit_width'||s.scale==='fit_page'
    ?(s.orientation==='portrait'?' · wider than the page: choose Landscape or wider paper':' · wider than the page: choose wider paper')
    :' · wider than the page: choose Fit width';
  const floor=floorPages>1?` · Doesn't fit on one page at a readable size: ${floorPages} pages${s.paper&&s.paper!=='a3'?' · Try A3 paper.':''}`:'';
  return wide+floor+(tall?` · ${tall} ${tall===1?'row is':'rows are'} taller than a page and continue on the next`:'');
}
/** The zoom, from `z` down, whose drawn height fits `room`: each try measures the height drawn at that zoom and shrinks by
 *  the overflow. A few tries settle it; anything still over goes on to a next page (the summary counts it). */
export function fitZoom(z:number,room:number,drawn:(zoom:number)=>number,tries=4):number{
  for(let i=0;i<tries;i++){const h=drawn(z);if(h<=room)break;z*=room/h;}
  return z;
}

export interface PagesOptions{
  minScale?:number|null;
  weekStart?:number;
  stop?:()=>boolean;
}
export interface PagesResult{
  doc:HTMLElement;
  count:number;
  clipped:boolean;
  tall:number;
  floorLimited:boolean;
  owners:number[];
}
interface PreparedSlice{
  src:ExportSource;
  owner:number;
  copy:HTMLElement;
  legends:HTMLElement[];
  dropDutyTypes:boolean;
  period:string;
  subtitle:string|null;
}
/** Slice a cleaned People × Days or legacy Week DOM grid down to the day columns at `keep` indices (preserving caller snapshots). */
function sliceDayGrid(base:HTMLElement,kind:'people'|'week-dom',keep:ReadonlySet<number>):HTMLElement{
  const clone=base.cloneNode(true) as HTMLElement;
  const grid=clone.querySelector<HTMLElement>(kind==='people'?'.people-grid:not(.tl-grid)':'.wk-grid:not(.mo)');
  if(!grid)return clone;
  grid.style.setProperty('--days',String(keep.size));
  if(kind==='week-dom'){
    grid.classList.toggle('long',keep.size>7);
    const head=grid.querySelector(':scope>.wk-head');
    head?.querySelectorAll(':scope>.wk-day').forEach((n,i)=>{if(!keep.has(i))n.remove();});
    grid.querySelectorAll(':scope>.wk-row:not(.wk-head)').forEach(r=>{
      r.querySelectorAll(':scope>.wk-cell').forEach((n,i)=>{if(!keep.has(i))n.remove();});
    });
  }else{
    const head=grid.querySelector(':scope>.pg-head');
    head?.querySelectorAll(':scope>.pg-day').forEach((n,i)=>{if(!keep.has(i))n.remove();});
    grid.querySelectorAll(':scope>.pg-row:not(.pg-head):not(.pg-group)').forEach(r=>{
      r.querySelectorAll(':scope>.pg-cell').forEach((n,i)=>{if(!keep.has(i))n.remove();});
    });
  }
  return clone;
}
/** Detect a day-column schedule and expand it into week-aware horizontal slices when it exceeds `box.width` at `zTest`. */
function prepareSlices(src:ExportSource,owner:number,s:Print,box:ReturnType<typeof pageBox>,host:HTMLElement,floor:number,defaultWeekStart:number):PreparedSlice[]{
  const incKey=s.include.includes('key');
  let copy:HTMLElement,legends:HTMLElement[],dropDutyTypes=false;
  if(src.data){
    const built=renderSchedulePrint(src.data);
    copy=built.root;
    legends=incKey?[built.legend]:[];
    dropDutyTypes=built.dropDutyTypes;
  }else{
    copy=cleanCopy(src.view,s,!!src.prune);
    legends=[...copy.querySelectorAll<HTMLElement>('.view-legend')];
    legends.forEach(n=>n.remove());
  }
  const single:PreparedSlice={src,owner,copy,legends,dropDutyTypes,period:src.period,subtitle:null};
  if(s.scale!=='fit_page'&&s.scale!=='custom')return [single];
  const zTest=s.scale==='fit_page'?floor:s.scale_percent!/100;
  let kind:'data'|'people'|'week-dom'|null=null,days:string[]=[];
  if(src.data&&src.data.mode==='week'&&src.data.days.length>1){
    kind='data';days=src.data.days;
  }else if(!src.data){
    const pg=copy.querySelector<HTMLElement>('.people-grid:not(.tl-grid)');
    const pgDays=pg?[...pg.querySelectorAll(':scope>.pg-head>.pg-day')]:[];
    if(pg&&pgDays.length>1){
      const row=pg.querySelector(':scope>.pg-row.person-group,:scope>.pg-row.pg-open-row');
      const cellDays=row?[...row.querySelectorAll<HTMLElement>(':scope>.pg-cell')].map(c=>c.dataset.day||''):[];
      days=cellDays.length===pgDays.length&&cellDays.every(Boolean)?cellDays:(src.days?.shown?.length===pgDays.length?src.days.shown:[]);
      if(days.length===pgDays.length)kind='people';
    }else{
      const wk=copy.querySelector<HTMLElement>('.wk-grid:not(.mo)');
      const wkDays=wk?[...wk.querySelectorAll(':scope>.wk-head>.wk-day')]:[];
      if(wk&&wkDays.length>1&&src.days?.shown?.length===wkDays.length){
        kind='week-dom';days=src.days.shown;
      }
    }
  }
  if(!kind||days.length<2)return [single];
  const probe=measure(copy.cloneNode(true) as HTMLElement,box.width/zTest,host,zTest).copy;
  if(probe.scrollWidth*zTest<=box.width+1)return [single];
  let fixedW=0,maxColW=0;
  if(kind==='people'){
    const head=probe.querySelector('.people-grid:not(.tl-grid)>.pg-head');
    if(head){
      const kids=[...head.children];
      fixedW=kids.filter(c=>!c.matches('.pg-day')).reduce((a,c)=>a+c.getBoundingClientRect().width,0);
      maxColW=Math.max(1,...kids.filter(c=>c.matches('.pg-day')).map(c=>c.getBoundingClientRect().width));
    }
  }else{
    const head=probe.querySelector('.wk-grid:not(.mo)>.wk-head');
    if(head){
      const corner=head.querySelector(':scope>.wk-corner');
      fixedW=corner?corner.getBoundingClientRect().width:0;
      maxColW=Math.max(1,...[...head.querySelectorAll(':scope>.wk-day')].map(c=>c.getBoundingClientRect().width));
    }
  }
  if(maxColW<=0)return [single];
  const cap=Math.min(days.length-1,Math.max(1,Math.floor((box.width-fixedW)/maxColW)));
  const ws=src.data?.week_start??src.weekStart??defaultWeekStart;
  const ranges=dayRanges(days,cap,ws);
  if(ranges.length<=1)return [single];
  const indexByDay=new Map(days.map((d,i)=>[d,i]));
  return ranges.map((subDays,idx)=>{
    const period=datesLabel(subDays[0],subDays.at(-1)!);
    const subtitle=`${period} · Part ${idx+1} of ${ranges.length}`;
    if(kind==='data'){
      const built=renderSchedulePrint({...src.data!,days:subDays});
      return {src,owner,copy:built.root,legends:incKey?[built.legend]:[],dropDutyTypes:built.dropDutyTypes,period,subtitle};
    }
    const keep=new Set(subDays.map(d=>indexByDay.get(d)!).filter(i=>i!==undefined));
    return {src,owner,copy:sliceDayGrid(copy,kind,keep),legends,dropDutyTypes,period,subtitle};
  });
}

function layoutSlice(slice:PreparedSlice,sliceCount:number,s:Print,box:ReturnType<typeof pageBox>,host:HTMLElement,printed:string,floor:number,doc:HTMLElement,
  sheets:{page:HTMLElement;foot:HTMLElement;right:HTMLElement}[],owners:number[]):{clipped:boolean;tall:number;floorLimited:boolean}{
  const {src,copy,legends,dropDutyTypes,period,subtitle}=slice;
  const inc=(k:Print['include'][number])=>s.include.includes(k);
  const warning=src.leavePartial?TERMS.leaveIncomplete:'';
  const makeFooter=(keyEl:HTMLElement|null,meta:string,pageNum=''):{foot:HTMLElement;right:HTMLElement}=>{
    const right=el('div',{class:'export-foot-right'},warning?el('strong',{},warning):'',meta?el('span',{class:'export-foot-meta'},meta):'',pageNum?el('span',{class:'export-page-num'},pageNum):'');
    return {foot:el('footer',{class:'export-foot'},keyEl||'',right),right};
  };
  const isSplit=!!subtitle;
  const head=isSplit||inc('title')||inc('period')||inc('status')||inc('filters')?el('header',{class:'export-head'},
    el('div',{class:'export-head-main'},inc('title')?el('strong',{class:'export-title'},src.title):'',
      el('span',{},[inc('title')?src.department:'',!isSplit&&inc('period')?period:''].filter(Boolean).join(' · ')),el('span',{class:'grow'}),
      inc('status')?el('span',{class:'export-status'+(src.draft?' draft':'')},src.draft?'Draft, not published':src.status):''),
    isSplit?el('div',{class:'export-subtitle'},subtitle):'',
    inc('filters')&&src.filters.length?el('div',{class:'export-filters'},'Filtered: '+src.filters.join(' · ')):''):null;
  const sign=inc('signature')?el('div',{class:'export-sign'},...['Checked by','Signature','Date'].map(t=>el('span',{},t))):null;
  const shown=legends.filter(n=>!n.hidden&&n.querySelector('li[data-lg-entry]'));
  const sampleKey=inc('key')&&shown.length?pageKey(shown,copy,dropDutyTypes):null;
  const sampleMeta=[inc('title')?`${src.title} · ${period}`:'',inc('printed_by')?`Printed ${printed} by ${src.by}`:''].filter(Boolean).join(' · ');
  const sampleFoot=makeFooter(sampleKey,sampleMeta,inc('page_numbers')?'Page 99 of 99':'').foot;
  host.replaceChildren(el('section',{class:'export-page export-sheet'},head||'',sign||'',sampleFoot));
  const page0=host.firstElementChild as HTMLElement,footH=page0.querySelector('footer')!.getBoundingClientRect().height+6;
  const headH=head?head.getBoundingClientRect().height+10:0,signH=sign?sign.getBoundingClientRect().height+16:0;
  const rows=box.height-footH-signH-4;  // a little slack for rounding between screen and print
  const {zoom:z,hitFloor}=zoomOf(copy,s,box,host,rows-headH,floor);
  // Heights in paper px (measured zoomed); scrollWidth is unzoomed (CSS Viewport: only client rects are scaled).
  const m=measure(copy,box.width/z,host,z,rows);
  const clipped=m.copy.scrollWidth*z>box.width+1;
  const tall=m.heights.filter(h=>h>rows).length;  // a row taller than a page continues on the next sheet
  const plans=m.container?plan(m,{first:rows-headH,next:rows},s.repeat_headers,
    // Each group, or each week of a month (its week bands or calendar week rows; other views draw a week per chunk).
    i=>s.page_break==='group'?m.units[i].kind==='group':s.page_break==='week'&&m.units[i].owners.some(o=>o.matches('.mo-wk,.sp-mo-week'))):[{rows:[],carry:-1,first:true}];
  plans.forEach((p,i)=>{
    const last=i===plans.length-1,body=el('div',{class:'export-body'},m.container?pageCopy(m,p,last,s.repeat_headers):m.copy.cloneNode(true));
    body.style.setProperty('width',box.width/z+'px');body.style.setProperty('zoom',String(z));
    const keyEl=inc('key')&&shown.length?pageKey(shown,body,dropDutyTypes):null;
    const meta=[i>0&&inc('title')?`${src.title} · ${period}`:'',inc('printed_by')?`Printed ${printed} by ${src.by}`:''].filter(Boolean).join(' · ');
    const {foot:footer,right}=makeFooter(keyEl,meta);
    const page=el('section',{class:'export-page export-sheet'+(src.draft?' draft':'')},i===0&&head?head.cloneNode(true):'',body,last&&sign?sign.cloneNode(true):'',footer);
    sheets.push({page,foot:footer,right});owners.push(slice.owner);doc.append(page);
  });
  const floorLimited=s.scale==='fit_page'&&(sliceCount>1||(plans.length>1&&(hitFloor||s.page_break==='none')));
  return {clipped,tall,floorLimited};
}

/** The document: pages of every chunk, each a sheet with its title block (first page of a chunk), the rows,
 *  the signature line (last page) and the compact footer baseline sharing the per-page key with `Page N of M`. */
export function pagesOf(sources:ExportSource[],s:Print,opts?:PagesOptions):PagesResult{
  const box=pageBox(s),host=el('div',{class:'export-offscreen export-png','aria-hidden':'true'});document.body.append(host);
  const printed=stamp(),inc=(k:Print['include'][number])=>s.include.includes(k),floor=floorOf(opts?.minScale),ws=opts?.weekStart??0;
  const doc=el('div',{class:'export-doc'+(s.colour==='greyscale'?' grey':'')});
  doc.style.setProperty('--pw',box.pw+'mm');doc.style.setProperty('--ph',box.ph+'mm');doc.style.setProperty('--pm',box.m+'mm');
  const sheets:{page:HTMLElement;foot:HTMLElement;right:HTMLElement}[]=[],owners:number[]=[];
  let clipped=false,tall=0,floorLimited=false;
  try{
    sources.forEach((src,owner)=>{
      const slices=prepareSlices(src,owner,s,box,host,floor,ws);
      for(const slice of slices){
        const r=layoutSlice(slice,slices.length,s,box,host,printed,floor,doc,sheets,owners);
        if(r.clipped)clipped=true;
        tall+=r.tall;
        if(r.floorLimited)floorLimited=true;
      }
    });
  }finally{host.remove();}
  sheets.forEach(({right},i)=>{if(inc('page_numbers'))right.append(el('span',{class:'export-page-num'},`Page ${i+1} of ${sheets.length}`));});
  return {doc,count:sheets.length,clipped,tall,floorLimited,owners};
}

/** Cooperative async layout and pagination: yields in ~16 ms slices so Cancel/Escape and UI repaints remain responsive,
 *  returning null immediately when `opts.stop()` signals cancellation. */
export async function pagesOfAsync(sources:ExportSource[],s:Print,opts?:PagesOptions):Promise<PagesResult|null>{
  const stop=opts?.stop||(()=>false);
  if(stop())return null;
  const step=timeSlicer(FRAME_BUDGET_MS,stop);
  const box=pageBox(s),host=el('div',{class:'export-offscreen export-png','aria-hidden':'true'});document.body.append(host);
  const printed=stamp(),inc=(k:Print['include'][number])=>s.include.includes(k),floor=floorOf(opts?.minScale),ws=opts?.weekStart??0;
  const doc=el('div',{class:'export-doc'+(s.colour==='greyscale'?' grey':'')});
  doc.style.setProperty('--pw',box.pw+'mm');doc.style.setProperty('--ph',box.ph+'mm');doc.style.setProperty('--pm',box.m+'mm');
  const sheets:{page:HTMLElement;foot:HTMLElement;right:HTMLElement}[]=[],owners:number[]=[];
  let clipped=false,tall=0,floorLimited=false;
  try{
    for(let owner=0;owner<sources.length;owner++){
      if(!await step())return null;
      const slices=prepareSlices(sources[owner],owner,s,box,host,floor,ws);
      for(const slice of slices){
        if(!await step())return null;
        const r=layoutSlice(slice,slices.length,s,box,host,printed,floor,doc,sheets,owners);
        if(r.clipped)clipped=true;
        tall+=r.tall;
        if(r.floorLimited)floorLimited=true;
      }
    }
  }finally{host.remove();}
  if(stop())return null;
  sheets.forEach(({right},i)=>{if(inc('page_numbers'))right.append(el('span',{class:'export-page-num'},`Page ${i+1} of ${sheets.length}`));});
  return {doc,count:sheets.length,clipped,tall,floorLimited,owners};
}

// ---- Output ----
let printing:(()=>void)|null=null;
/** PDF: the pages alone, each on a sheet of the chosen paper (no browser margins), light theme, then the print window. */
function printPdf(doc:HTMLElement,s:Print){
  printing?.();  // an earlier export whose print window never reported back
  const root=document.documentElement,theme=root.getAttribute('data-theme'),box=pageBox(s);
  root.setAttribute('data-theme','light');
  // The page size of this print alone (CSP allows constructed sheets; an inline <style> would be refused).
  const page=new CSSStyleSheet();page.replaceSync(`@page{size:${box.pw}mm ${box.ph}mm;margin:0}`);
  document.adoptedStyleSheets=[...document.adoptedStyleSheets,page];
  const host=el('div',{id:'export-print'},doc);document.body.append(host);document.body.classList.add('exporting');
  const done=printing=()=>{printing=null;host.remove();document.body.classList.remove('exporting');document.adoptedStyleSheets=document.adoptedStyleSheets.filter(x=>x!==page);
    if(theme===null)root.removeAttribute('data-theme');else root.setAttribute('data-theme',theme);};
  window.addEventListener('afterprint',done,{once:true});
  try{window.print();}catch(error){done();throw error;}
}
/** PNG: one page (`index`) at `dpi`, its paper's size in pixels whatever the screen, drawn by the feedback capture's
 *  renderer (app styles, fonts inlined). Only that page's picture is held; a document of several pages is saved a page at
 *  a time (the PDF holds them all). A canvas the browser refuses, or a page it leaves blank, is said in words; nothing is
 *  scaled down silently. */
export async function pagePng(doc:HTMLElement,index:number,dpi:number,stop:()=>boolean=()=>false):Promise<Blob|null>{
  const host=el('div',{class:'export-offscreen export-png','aria-hidden':'true'},doc);document.body.append(host);
  try{
    const page=doc.querySelectorAll<HTMLElement>(':scope>.export-page')[index];if(!page)throw new Error('That page is not in the export any more. Choose the page again.');
    if(stop())return null;
    const {width,height}=page.getBoundingClientRect(),shell=doc.cloneNode(false) as HTMLElement;shell.append(page.cloneNode(true));
    const sheet=await render({root:el('div',{class:'export-png'},shell),width,height,theme:'light',rootStyle:'',rootClass:'',copied:0,masked:0,ms:0},dpi/96);
    try{
      if(stop())return null;
      // The page's margin is paper white: a transparent corner means the browser drew nothing.
      if(sheet.getContext('2d')?.getImageData(1,1,1,1).data[3]!==255)throw new Error(TOO_LARGE);
      const blob=await new Promise<Blob>((ok,no)=>{try{sheet.toBlob(b=>b?ok(b):no(new Error(TOO_LARGE)),'image/png');}
        catch{no(new Error('This browser does not allow saving the image. Save a PDF instead.'));}});
      return stop()?null:blob;
    }finally{sheet.width=sheet.height=0;}
  }finally{host.remove();}
}
/** One CSV field as a spreadsheet reads it (RFC 4180 quoting; OWASP CSV injection). Text a spreadsheet would run as a
 *  formula (starting = + - @, tab, carriage return or line feed, or the full-width ＝ ＋ － ＠) keeps a leading apostrophe
 *  and so stays text; a plain number (-5, 3.5) stays a number. A field holding a quote, comma, semicolon, tab or line
 *  break is quoted, so no locale's separator starts a new cell inside it. The words themselves are never changed. */
export function csvCell(v:string):string{
  const text=/^-?\d+(?:\.\d+)?$/.test(v)||!/^[=+\-@\t\r\n\uFF1D\uFF0B\uFF0D\uFF20]/.test(v)?v:"'"+v;
  return /[",;\t\r\n]/.test(text)?`"${text.replace(/"/g,'""')}"`:text;
}
/** Rows of fields as CSV text: CRLF after every row (the file adds the BOM). */
export const csvText=(rows:string[][])=>rows.map(r=>r.map(csvCell).join(',')).join('\r\n')+'\r\n';
/** CSV of the view's table (List, Coverage): headers, then each row, as shown. */
export function csvOf(view:HTMLElement):string|null{
  const copy=cleanCopy(view,normalise({include:[]})),table=copy.querySelector('table');
  // A cell's words as read: hidden labels left out, parts apart, people in a list separated by "; ", a place or service
  // drawn by its code as its name (data-words). A team's rows are people too: one per "; ", without the "Sup" word.
  const text=(n:Element)=>{const c=n.cloneNode(true) as Element;c.querySelectorAll('.sr-only,.tm-sup-word').forEach(x=>x.remove());
    c.querySelectorAll<HTMLElement>('[data-words]').forEach(x=>{x.textContent=x.dataset.words!;});
    c.querySelectorAll('.tm-row+.tm-row').forEach(x=>x.before('; '));
    c.querySelectorAll('*').forEach(x=>x.after(x.classList.contains('pill-item')&&x.nextElementSibling?.classList.contains('pill-item')?'; ':' '));
    return (c.textContent||'').replace(/\s+/g,' ').replace(/ ;/g,';').trim();};
  if(!table){
    // People × Days: a line per person drawn (its name, each day's duties), then the view's totals in its order and names.
    const grid=copy.querySelector('.people-grid'),head=grid?.querySelector(':scope>.pg-head'),people=[...grid?.querySelectorAll(':scope>.pg-row.person-group')||[]];
    if(!head||!people.length)return null;
    return csvText([['Person',...[...head.children].slice(1).map(c=>c.classList.contains('pg-day')?c.getAttribute('aria-label')||text(c):text(c))],
      ...people.map(r=>[...r.children].map((c,i)=>text(i?c:c.querySelector('strong')||c)))]);
  }
  // Columns without a visible heading (row actions) are not data.
  const named=[...table.rows[0]?.cells||[]].map(c=>!!text(c));
  return csvText([...table.rows].map(r=>[...r.cells].filter((_,i)=>named[i]!==false).map(text)));
}

// ---- Bundles: several views and date ranges in one download ----
/** Sets (one view × one date range) in one download.
 *  shortcut: every PNG is held in memory until zipStore runs; stream Blob parts or use the File System Access API when larger bundles are needed. */
export const MAX_SETS=PRINT_SETS_LIMIT;
const iso=(t:number)=>new Date(t).toISOString().slice(0,10),weekdayOf=(d:string)=>(new Date(d+'T12:00:00Z').getUTCDay()+6)%7;  // Monday 0, as views store weekdays
/** Every day from `first` to `last`, both included. */
export function daysFrom(first:string,last:string):string[]{
  const out:string[]=[];for(let t=Date.parse(first+'T12:00:00Z'),end=Date.parse(last+'T12:00:00Z');t<=end&&out.length<=366;t+=864e5)out.push(iso(t));
  return out;
}
/** The first and last day of the month after `day`'s (Choose dates › Add dates). */
export function monthAfter(day:string):[string,string]{const y=Number(day.slice(0,4)),m=Number(day.slice(5,7));return [iso(Date.UTC(y,m,1,12)),iso(Date.UTC(y,m+1,0,12))];}
/** The days a view shows of `days` (weekdays Monday 0 … Sunday 6; null shows every day): every day when it would hide them all, as the Schedule draws it. */
export function shownDays(days:string[],weekdays:readonly number[]|null|undefined):string[]{
  const keep=weekdays&&new Set(weekdays),out=keep?days.filter(d=>keep.has(weekdayOf(d))):days;return out.length?out:days;
}
/** A set's days in words: "31 days", or "23 of 31 days" and why ("Saturdays and Sundays hidden by this view"). */
export function dayAccount(asked:string[],shown:string[]):{text:string;why:string}{
  const on=new Set(shown),gone=asked.filter(d=>!on.has(d)),hid=new Set(gone.map(weekdayOf)),names=WEEKDAYS.filter((_,i)=>hid.has(i)).map(n=>n+'s');
  return {text:gone.length?`${asked.length-gone.length} of ${asked.length} days`:plural(asked.length,'day'),
    why:names.length?`${names.length>1?names.slice(0,-1).join(', ')+' and '+names.at(-1):names[0]} hidden by this view`:''};
}
/** A set's dates as the period label writes them, with the year: "Tue 1 Dec – Thu 31 Dec 2026". */
export const datesLabel=(a:string,b:string)=>a===b?formatDay(a,'UTC',true):`${formatDay(a,'UTC',a.slice(0,4)!==b.slice(0,4))} – ${formatDay(b,'UTC',true)}`;
/** One file of a bundle: its set's view (and audience group), the days it was asked for and shows, its page within the set. */
export interface BundleItem{view:string;group?:string;asked:string[];shown:string[];page:number;pages:number;draft:boolean;ext:'png'|'csv'}
/** The bundle's flat file list, numbered across the ZIP and zero-padded to the count so every file browser lists it in
 *  the dialog's order ("04 People · 7–13 Dec 2026 · page 4 of 15.png"), and its contents file (numbered 0, first), one
 *  row per file with every day asked for, shown or not. */
export function bundleFiles(items:BundleItem[]):{names:string[];contentsName:string;contents:string}{
  const width=Math.max(2,String(items.length).length);
  const names=items.map((it,i)=>fileName(`${String(i+1).padStart(width,'0')} ${[it.group,it.view,it.asked.length?dayRange(it.asked[0],it.asked.at(-1)!):'',
    it.ext==='png'?`page ${it.page} of ${it.pages}`:''].filter(Boolean).join(' · ')}${it.draft?' (draft, not published)':''}.${it.ext}`));
  const rows=items.map((it,i)=>{const on=new Set(it.shown),gone=it.asked.filter(d=>!on.has(d));
    return [names[i],it.view,it.group||'',it.asked[0]||'',it.asked.at(-1)||'',it.asked.filter(d=>on.has(d)).join(' '),gone.length?gone.join(' ')+' hidden by the view':'',
      String(it.page),String(it.pages),it.draft?'Draft, not published':'Published'];});
  return {names,contentsName:`${'0'.repeat(width)} Contents.csv`,
    contents:'﻿'+csvText([['File','View','Group','First day','Last day','Days shown','Days not shown','Page','Pages','Status'],...rows])};
}
/** The ZIP's name: the department and the first to the last day of every set, " (includes draft)" when one shows a draft. */
export function bundleName(department:string,items:BundleItem[]):string{
  const days=items.flatMap(i=>i.asked).sort();
  return fileName(`${[department,days.length?dayRange(days[0],days.at(-1)!):''].filter(Boolean).join(' · ')}${items.some(i=>i.draft)?' (includes draft)':''}.zip`);
}

// ---- Each group: a saved Schedule view as a group of people, one set of images each ----
/** Who is in each group over a set's range (app.ts exportGroups); `everyone` is the active people and everyone on a published duty. */
export interface ExportGroups{everyone:Set<string>;of(view_id:string):{members:Set<string>;keeps(session_id:string,person_id:string):boolean}}
/** Everyone else's place among a set's groups (never a view id). */
const EVERYONE='everyone-else';
/** Blocking leave on the days asked: person → the days away (a group image says Away alone, never the type). */
export function awayMap(entries:{person_id:string;first:string;last:string}[],days:string[]):Map<string,Set<string>>{
  const out=new Map<string,Set<string>>(),on=[...days].sort();if(!on.length)return out;
  for(const a of entries){if(a.last<on[0]||a.first>on.at(-1)!)continue;
    let m=out.get(a.person_id);if(!m)out.set(a.person_id,m=new Set());
    for(const d of on)if(d>=a.first&&d<=a.last)m.add(d);}
  return out;
}
/** The saved toast: the images, and the groups skipped because no one is in them (two named, then "+N"). */
export function groupsSaved(images:number,skipped:string[]):{text:string;tone:'success'|'warning'}{
  const n=plural(images,'image');if(!skipped.length)return {text:`${n} saved in one file.`,tone:'success'};
  const names=skipped.length<3?skipped.join(' and '):`${skipped.slice(0,2).join(', ')} +${skipped.length-2}`;
  return {text:`${n} saved. No one in ${names} for these days.`,tone:'warning'};
}
/** What a group image draws (an allow-list: any layer added to the view later stays out until it is added here): key
 *  entries for duty type, Colour by, the duty code, place and service codes, weekends and the supervisor line; a duty's
 *  label, time, code, place, type, service and hours, and a trainee's supervisor line (`.pr`) when the People image drew it. */
const GROUP_KEYS=/^(?:t:|c:|(?:service|location)-code:)|^(?:weekend|code|pair)$/,GROUP_PARTS=new Set(['label','time','code','location','duty','service','hours']),GROUP_ATTRS=new Set(['class','aria-hidden','data-part']);
const keyOf=(token:string)=>token.slice(token.indexOf(':')+1),hues=(n:Element|null|undefined)=>[...n?.classList||[]].filter(k=>k.startsWith('duty-'));
const allowed=(v:string|null)=>(v||'').split(' ').filter(x=>x&&GROUP_KEYS.test(keyOf(x)));
/** A copy holding only plain attributes and the allowed key stamps. */
const scrub=(n:Element):Element=>{const c=n.cloneNode(true) as Element;
  for(const x of [c,...c.querySelectorAll('*')])for(const a of [...x.attributes]){
    if(a.name==='data-lg'){const v=allowed(a.value);if(v.length)x.setAttribute('data-lg',v.join(' '));else x.removeAttribute('data-lg');}
    else if(!GROUP_ATTRS.has(a.name))x.removeAttribute(a.name);}
  return c;};
/** One group's copy of a drawn People × Days chunk, rebuilt from the allow-list (never cleaned of a deny-list): the
 *  members' rows under the view's rank or tag headers, each with their name, colour dot and code; every published duty
 *  in the parts the view's properties show, one the group's filter does not keep dashed and said "outside this group";
 *  blocking leave as Away alone (never its type); totals as plain counts. A trainee's duty keeps the People image's
 *  supervisor line (↳ and the print name) only when that image drew it: the group never works a pairing out. Never
 *  contacts, tags, wishes, findings, open places, targets or drafts. */
export function groupPage(src:ExportSource,name:string,members:Set<string>,keeps:(session:string,person:string)=>boolean):ExportSource{
  const panel=src.view.cloneNode(true) as HTMLElement,grid=panel.querySelector<HTMLElement>('.people-grid');
  if(!grid)throw new Error('Each group draws the People view. Choose a People view in What.');
  const first=(grid.querySelector('[data-lg]')?.getAttribute('data-lg')||'').split(' ')[0],id=first.includes(':')?first.slice(0,first.indexOf(':')):'';
  const was=[...panel.querySelectorAll<HTMLElement>('.view-legend')].find(k=>!id||k.dataset.lgKey===id)||null,keyId=was?.dataset.lgKey||id||'group';
  // Of the panel only the way to the grid and its key stays (their wrappers lay them out).
  const keep=[grid,was].filter((n):n is HTMLElement=>!!n);
  const prune=(n:Element)=>{for(const c of [...n.childNodes])if(!keep.includes(c as HTMLElement)){if(c instanceof Element&&keep.some(k=>c.contains(k)))prune(c);else c.remove();}};
  prune(panel);
  const stamp=<T extends Element>(from:Element|null|undefined,to:T,...own:string[])=>{const v=[...allowed(from?.getAttribute('data-lg')||''),...own];if(v.length)to.setAttribute('data-lg',v.join(' '));return to;};
  // The view's rows, under their headers; a header without a member goes.
  const parts:{head:Element|null;rows:HTMLElement[]}[]=[{head:null,rows:[]}];
  for(const r of grid.children as HTMLCollectionOf<HTMLElement>){
    if(r.matches('.pg-group'))parts.push({head:r,rows:[]});else if(r.matches('.person-group')&&members.has(r.dataset.rowPerson||''))parts.at(-1)!.rows.push(r);}
  const g=grid.cloneNode(false) as HTMLElement,labels:string[]=[];g.classList.remove('uniform');
  const head=grid.querySelector(':scope>.pg-head');
  if(head)g.append(el('div',{class:'pg-row pg-head',role:'row'},...[...head.children].map(c=>{
    if(c.matches('.pg-name'))return el('div',{class:'pg-name',role:'columnheader'},plural(parts.reduce((a,p)=>a+p.rows.length,0),'person','people'));
    if(!c.matches('.pg-day'))return el('div',{class:c.matches('.pg-hours')?'pg-hours':'pg-tot',role:'columnheader'},c.textContent||'');
    const label=c.getAttribute('aria-label')||'';labels.push(label);
    return stamp(c,el('div',{class:'pg-day'+(c.classList.contains('weekend')?' weekend':''),role:'columnheader','aria-label':label},
      ...[...c.children].map(x=>x.matches('small')?el('small',{},x.textContent||''):el('span',{},x.textContent||''))));})));
  for(const p of parts){
    if(!p.rows.length)continue;
    if(p.head){const h=p.head.querySelector('.pg-group-head'),t=h?.querySelector(':scope>.wk-toggle');
      // The view's own header (its owner draws it), as a copy: swatch, name and the members' count; never its hours or arrow.
      const copy=t?scrub(t):null;if(copy){for(const c of [...copy.children])if(!c.matches('.wk-swatch,strong,.wk-count'))c.remove();
        copy.querySelector('.wk-count')?.replaceChildren(plural(p.rows.length,'person','people'));}
      g.append(el('div',{class:'pg-row pg-group',role:'row'},stamp(h,el('div',{class:['pg-group-head','wk-group-head',...hues(h)].join(' '),role:'rowheader'},copy||''))));}
    for(const r of p.rows){
      const pid=r.dataset.rowPerson!,nameCell=r.querySelector(':scope>.pg-name'),strong=nameCell?.querySelector('strong'),dot=strong?.querySelector('.person-dot');
      const who=(strong?.textContent||'').trim(),code=[...nameCell?.querySelector('small')?.childNodes||[]].filter(n=>n.nodeType===Node.TEXT_NODE).map(n=>n.textContent).join('').trim();
      const row=el('div',{class:'pg-row person-group',role:'row'},el('div',{class:'pg-name',role:'rowheader'},
        el('strong',{class:'truncate'},dot?stamp(dot,el('span',{class:['person-dot',...hues(dot)].join(' '),'aria-hidden':'true'})):'',who),el('small',{class:'truncate'},code)));
      let day=0;
      for(const c of r.children as HTMLCollectionOf<HTMLElement>){
        if(c.matches('.pg-cell')){
          const d=c.dataset.day||'',label=labels[day++]||d,away=src.away?.get(pid)?.has(d),cell=el('div',{class:'pg-cell',role:'gridcell','data-day':d});
          for(const chip of c.querySelectorAll<HTMLElement>(':scope>.pg-chip')){
            if(chip.classList.contains('cancelled'))continue;
            const inside=keeps(chip.dataset.session||'',pid),kids=[...chip.children].filter(x=>x.matches('.tod-code,.pr')||GROUP_PARTS.has((x as HTMLElement).dataset.part||''));
            // The supervisor line reads "with" and the name drawn, never the arrow.
            const lead=(kids.find(x=>x.matches('.pr'))?.textContent||'').replace(/^↳\s*/,'').trim();
            cell.append(stamp(chip,el('span',{class:['pg-chip',...hues(chip),...(inside?[]:['outside'])].join(' '),
              'aria-label':[who,...kids.filter(x=>!x.matches('.tod-code,.pr')).map(x=>(x.textContent||'').trim()),lead&&'with '+lead,label,inside?'':'outside this group'].filter(Boolean).join(' · ')},...kids.map(scrub)),...(inside?[]:[`${keyId}:outside`])));}
          if(away){cell.classList.add('leave');cell.setAttribute('data-lg',`${keyId}:away`);cell.setAttribute('aria-label','Away');}
          row.append(cell);}
        // Totals are counts alone: no target, bar or over-target mark.
        else if(c.matches('[data-total]'))row.append(el('div',{class:c.matches('.pg-hours')?'pg-hours':'pg-tot',role:'gridcell'},
          el('span',{},(c.querySelector(':scope>span:not(.pg-bar)')?.textContent||'').replace(/ \/ [^ ]+/,''))));}
      g.append(row);}
  }
  grid.replaceWith(g);
  // The key is dom.ts legend(): the view key's allowed entries in its order, then this image's own, each restamped through
  // `mark` so the key lists only what the image draws; `follow` paints it now (the copy is taken at once).
  const entries=new Map<string,[HTMLElement,string,number]>();
  for(const li of was?.querySelectorAll<HTMLElement>(':scope>li[data-lg-entry]')||[]){const k=li.dataset.lgK||'',m=li.firstElementChild;
    if(GROUP_KEYS.test(k))entries.set(k,[m&&!m.matches('.lg-words')?scrub(m) as HTMLElement:el('span',{'aria-hidden':'true'}),li.querySelector('.lg-words')?.textContent||'',entries.size]);}
  entries.set('outside',[el('span',{class:'pg-chip outside lg-mark','aria-hidden':'true'}),'Outside this group',entries.size]);
  entries.set('away',[el('span',{class:'pg-leave-key','aria-hidden':'true'}),'Away',entries.size]);
  const key=legend(was?.getAttribute('aria-label')||'Key');
  for(const n of g.querySelectorAll('[data-lg]')){const tokens=n.getAttribute('data-lg')!.split(' ');n.removeAttribute('data-lg');
    for(const x of tokens){const e=entries.get(keyOf(x));if(e)key.mark(n,keyOf(x),...e);}}
  key.follow([g]);
  if(was)was.replaceWith(key.root);else panel.append(key.root);
  return {...src,title:name,department:src.title,status:'Published',draft:false,filters:[],view:panel};
}
/** A group set's pages, or null when no one is in it: a view's group, or Everyone else (the people in none of `ids`). */
function groupSources(srcs:ExportSource[],group:string,name:string,ids:string[]):ExportSource[]|null{
  const g=srcs[0]?.group;if(!g)throw new Error('The groups could not be read. Try again.');
  let members:Set<string>,keeps=(_s:string,_p:string)=>true;
  if(group===EVERYONE){const taken=new Set(ids.flatMap(id=>[...g.of(id).members]));members=new Set([...g.everyone].filter(p=>!taken.has(p)));}
  else ({members,keeps}=g.of(group));
  return members.size?srcs.map(z=>groupPage(z,name,members,keeps)):null;
}
const NOBODY='No one in the chosen groups for these days.';

// ---- The dialog ----
/** Choose dates' value in Range (dialog state, not a print setting) and Current view's in What. */
const DATES='dates',CURRENT='current';
/** The views and dates chosen, kept for the session beside the print settings (a preset keeps how pages look, not which
 *  views or dates); Choose dates sets Page break to Each week once a session. */
const chosen={views:[] as (string|null)[],dates:[] as [string,string][],datesOn:false,weekOnce:false};
type View=SavedView<TableViewDefinition>&{is_personal_default?:boolean;is_department_default?:boolean};
const RANGES:[Print['range'],string][]=[['view','As on screen'],['week','This week'],['2weeks','2 weeks'],['month','This month'],['rota','This rota']];
const BREAKS:[Print['page_break'],string][]=[['none','None'],['group','Each group'],['week','Each week'],['month','Each month']];
const SCALES:[Print['scale'],string][]=[['fit_width','Fit width'],['fit_page','Fit on one page'],['actual','Actual size'],['custom','Custom']];
const PAPERS:[Paper,string][]=[['a4','A4'],['a3','A3'],['letter','Letter'],['legal','Legal']];
const ORIENTATIONS:[Print['orientation'],string][]=[['landscape','Landscape'],['portrait','Portrait']];
const MARGINS:[Print['margins'],string][]=[['narrow','Narrow'],['normal','Normal'],['wide','Wide']];
const TEXT_SIZES:[Print['text_size'],string][]=[['small','Small'],['normal','Normal'],['large','Large']];

export function exportDialog(host:ExportHost){
  // A host drawing its own pages (Rules) brings its built-in presets and session; it has no saved presets, and it is
  // always one set: one view, never the Schedule's chosen views or dates.
  const paged=host.paged,builtIns=paged?.presets||BUILT_INS,kept=paged?.session||session;
  const opening=paged?kept.last:openingPrint(host.kept,session.last),fresh=!opening;
  let presets:View[]=[],defaults:TableViewDefaults|undefined,presetId=opening?.id||builtIns[0].id;
  let s:Print={...(opening?.print||builtIns[0].print)},sources:ExportSource[]=[],drawn='',serial=0,closed=false;
  const serverCtx=!paged?host.serverExport:undefined;
  let exportFormat:ExportFormat=s.format,csvRows:CsvRows='list';
  const serverMode=()=>!!serverCtx&&isServerScheduleExport(exportFormat,csvRows);
  let serverWhat:ServerExportWhat=serverCtx?.teamRead?'rota':'mine',serverRange:ServerExportRangeMode='rota';
  const rotaLastDay=(r:ServerExportRota)=>shiftIsoDay(r.ends_on,-1);
  let serverDates:[string,string]=serverCtx?.rota?[serverCtx.rota.starts_on,rotaLastDay(serverCtx.rota)]:[...host.days];
  let serverError='',serverAbort:AbortController|null=null;
  const presetPrint=()=>builtIns.find(b=>b.id===presetId)?.print||normalise(presets.find(v=>v.id===presetId)?.definition.print);
  const presetName=()=>builtIns.find(b=>b.id===presetId)?.name||presets.find(v=>v.id===presetId)?.name||builtIns[0].name;
  // Sets: each view chosen in What (in the order picked) × each date range (Choose dates), else × the one Range.
  const viewOf=(id:string|null)=>host.views.find(v=>v.id===id);
  let views=paged?[]:chosen.views.filter(v=>v===null||viewOf(v)),dates=chosen.dates.length?chosen.dates.map(d=>[...d] as [string,string]):[[...host.days] as [string,string]],datesOn=!paged&&chosen.datesOn;
  if(views.length<2)views=[s.view_id];
  // Images for › Each group: a People × Days image of each saved view's group (the view × dates × group sets).
  const G=host.groups,groupable=()=>!!G&&exportFormat==='png'&&views.every(id=>G.people(id)),grouped=()=>groupable()&&!!s.groups;
  const groupName=(id:string)=>G?.views.find(v=>v.id===id)?.name||'';
  const groupIds=()=>grouped()?s.groups!.view_ids.filter(id=>G!.views.some(v=>v.id===id)):[];
  let keptGroups:NonNullable<Print['groups']>=s.groups||{view_ids:[],everyone_else:false},drawnGroups:ExportGroups|undefined,groupPages:number|null=null,nobody=false;
  // group: a view id, Everyone else, or '' (Each group with none chosen yet); absent: the view's own image.
  type ExportSet={view_id:string|null;name:string;weekdays:number[]|null;from?:string;to?:string;group?:string;group_name?:string};
  const setsNow=():ExportSet[]=>{
    const lines=grouped()?[...groupIds().map(id=>({group:id,group_name:groupName(id)})),...(s.groups!.everyone_else?[{group:EVERYONE,group_name:'Everyone else'}]:[])]:[{}];
    return views.flatMap(id=>{const v=viewOf(id),base={view_id:v?id:null,name:v?.name||'Current view',weekdays:(v?v.weekdays:host.weekdays)??null};
      return (datesOn?dates.map(([from,to])=>({...base,from,to})):[base]).flatMap(b=>(lines.length?lines:[{group:'',group_name:''}]).map(l=>({...b,...l})));});};
  // One drawing serves every group of a view and dates.
  const wantOf=(x:ExportSet,p:Print)=>{const table=p.format==='csv';
    return JSON.stringify([x.view_id,p.range,x.from,x.to,!table&&(p.page_break==='week'||p.page_break==='month')?p.page_break:null,table,x.group!==undefined]);};
  let sets=setsNow(),at=0,failed='';
  // Each set as drawn: its images, its days (a range from the list is known only once drawn), its progress while saving.
  let info:{images?:number;days?:{asked:string[];shown:string[]};state?:'waiting'|'drawing'|'ready'|'failed'|'later';page?:string;error?:string}[]=[];
  showDialog('Print or export','',(body,close,_tryClose,onClose)=>{
    body.classList.add('export-dialog');if(paged)body.classList.add('paged');
    // A preset saved, deleted or brought back by Undo while the dialog is open shows in its menu.
    const saved=(e:Event)=>{if(String((e as CustomEvent).detail?.kind).startsWith('table_view.'))void reload().catch(()=>{});};
    if(!paged)window.addEventListener('rota-saved',saved);
    // The Schedule is put back once, as the dialog closes (by any way); a preview still drawing then is dropped.
    onClose(()=>{closed=true;serial++;serverAbort?.abort();serverAbort=null;window.removeEventListener('rota-saved',saved);host.restore();});
    const stage=el('div',{class:'export-preview',role:'img','aria-label':'Preview of the pages'});
    const serverAlert=el('div',{class:'export-server-error',role:'alert',hidden:true});
    const form=el('div',{class:'export-form','data-lookup':''});  // settings are kept for the session: closing loses nothing
    const summary=el('span',{class:'export-summary',role:'status',id:'export-summary'});
    const go=withIcon(button('Print…',()=>void run(),'primary'),'printer');
    // The contents list (two or more sets): a row per set, in order; the selected row is the one previewed.
    const setList=el('div',{class:'export-sets',role:'listbox','aria-label':'Sets'});
    const setBox=el('div',{class:'export-set-box'},el('div',{class:'export-set export-set-head','aria-hidden':'true'},...['View','Dates','Days','Images','Progress'].map(t=>el('span',{},t))),setList);
    const refresh=()=>{sets=setsNow();info=[];failed='';at=Math.max(0,Math.min(at,sets.length-1));if(!paged){chosen.views=views;chosen.dates=dates;chosen.datesOn=datesOn;}paintSets();sync();};
    const daysOf=(x:ExportSet,i:number)=>info[i]?.days||(x.from&&x.to?(d=>({asked:d,shown:shownDays(d,x.weekdays)}))(daysFrom(x.from,x.to)):null);
    const progress=(i:number):(Node|string)[]=>{const p=info[i];switch(p?.state){
      case 'waiting':return [icon('clock'),'Waiting'];case 'drawing':return [el('span',{class:'spinner','aria-hidden':'true'}),p.page||'Drawing…'];
      case 'ready':return [icon('check'),'Ready'];case 'failed':return [icon('alert'),'Not drawn'];case 'later':return [icon('pause'),'Not started'];default:return [];}};
    function paintSets(){
      setBox.hidden=serverMode()||sets.length<2;
      setList.replaceChildren(...(setBox.hidden?[]:sets.map((x,i)=>{const d=daysOf(x,i),n=d&&d.asked.length?dayAccount(d.asked,d.shown):null,p=info[i];
        return el('div',{class:'export-set'+(i===at?' on':''),role:'option','aria-selected':String(i===at),tabindex:i===at?0:-1,'data-set':String(i)},
          el('span',{class:'export-set-view'},x.group_name?`${x.group_name} · ${x.name}`:x.name),
          el('span',{},x.from&&x.to?datesLabel(x.from,x.to):d&&d.asked.length?datesLabel(d.asked[0],d.asked.at(-1)!):''),
          el('span',{class:'export-set-days'},n?.text||'',n?.why?el('span',{class:'export-set-why'},icon('notice'),n.why):''),
          el('span',{},p?.images===undefined?'':plural(p.images,'image')),
          el('span',{class:'export-set-state'},...progress(i)),
          p?.state==='failed'?el('span',{class:'export-set-error'},p.error||''):'');})));
    }
    // Selection follows the pointer, or arrow keys, Home, End and Enter; none while saving (the save draws each set).
    const pickSet=(i:number,focus=false)=>{if(saving||i===at&&!focus)return;const moved=i!==at;at=i;paintSets();
      if(focus)setList.querySelector<HTMLElement>(`[data-set="${i}"]`)?.focus();if(moved)void draw();};
    setList.addEventListener('click',e=>{const r=(e.target as HTMLElement).closest<HTMLElement>('[data-set]');if(r)pickSet(Number(r.dataset.set),true);});
    setList.addEventListener('keydown',e=>{const step:Record<string,number>={ArrowDown:at+1,ArrowUp:at-1,Home:0,End:sets.length-1,Enter:at};
      if(!(e.key in step))return;e.preventDefault();pickSet(Math.max(0,Math.min(sets.length-1,step[e.key])),true);});
    const presetButton=el('button',{type:'button',class:'button secondary export-preset','aria-haspopup':'menu'});
    // The open menu is kept so a reload (a preset saved, deleted or brought back by Undo meanwhile) redraws it in place.
    let menu:{list:HTMLElement;close:()=>void}|null=null;
    presetButton.addEventListener('click',()=>popover(presetButton,(panel,closeMenu)=>{
      menu={list:el('div',{class:'menu-list',role:'menu','aria-label':'Presets'},...presetItems(closeMenu)),close:closeMenu};panel.append(menu.list);},{label:'Presets',placement:'below'}));
    const redrawMenu=()=>{if(!menu?.list.isConnected)return;
      const key=(document.activeElement as HTMLElement|null)?.closest<HTMLElement>('[data-view-key]')?.dataset.viewKey,had=menu.list.contains(document.activeElement);
      menu.list.replaceChildren(...presetItems(menu.close));
      if(had)(menu.list.querySelector<HTMLElement>(`[data-view-key="${CSS.escape(key||'')}"]`)||menu.list.querySelector<HTMLElement>('[role^=menuitem]'))?.focus();};

    // One menu for presets, defaults included (savedViewItems: set as my / department default, follow the department's).
    const presetItems=(closeMenu:()=>void):HTMLElement[]=>paged?builtinViewItems(builtIns.map(b=>({label:b.name,on:presetId===b.id,apply:()=>use(b.id,b.print)})),closeMenu):savedViewItems<TableViewDefinition>({key:PRINT_KEY,noun:'print settings',thing:'preset',saved:presets,
      activeId:presetId.startsWith('builtin:')?'':presetId,close:closeMenu,shareable:host.canShare,
      current:()=>({schema_version:1,print:s}),dirty:d=>!samePreset(d.print||{},s),
      apply:v=>{if(v)use(v.id,normalise(v.definition.print));},done:(next,id)=>{presets=next as View[];if(id)presetId=id;else if(!presets.some(v=>v.id===presetId))presetId=BUILT_INS[0].id;if(saving)pendingPresets=true;else sync();},
      builtins:BUILT_INS.map(b=>({label:b.name,on:presetId===b.id,apply:()=>use(b.id,b.print)}))});
    // A preset is how pages look: What (views/view_id), Range (range/dates) and Format (format/groups) are preserved.
    const use=(id:string,print:Print)=>{if(closed||saving)return;applyDefault=false;presetId=id;s=paged?{...print,view_id:s.view_id,range:s.range,format:s.format}:applyPreset(s,print);refresh();build();void draw();};
    // shortcut: fetchViews (cached per session, cleared by any saved-view change) only fills the shared menu's default
    // choices, beside listPresets' fresh read; one read once table_view.ts can return a list's defaults with its views.
    // Reads answer in any order: only the latest one started is applied, so an older list never replaces a newer one.
    // A read that lands mid-save keeps the new list for when the save finishes, never rebuilding the form or mutating sets.
    let reads=0,applyDefault=fresh,pendingPresets=false;
    const reload=(initial=false)=>{const mine=++reads;return Promise.all([listPresets(),fetchViews(PRINT_KEY)]).then(([r])=>{if(mine!==reads||closed)return;
      presets=r.views as View[];defaults=r.defaults;
      if(saving){pendingPresets=true;return;}
      if(initial&&applyDefault){applyDefault=false;const start=startingPreset(presets,defaults);if(start.id!==presetId){use(start.id,start.print);redrawMenu();return;}}
      sync();redrawMenu();});};

    // Controls, rebuilt when a preset is chosen (each reads `s` and redraws the preview on change).
    // A new format changes which settings apply (tabular formats have no paper, look or inclusions), so the form is redrawn.
    // A paged host's own formats (Plain words) stay as chosen: stored settings never hold them, so normalise does not know them.
    const change=(next:Partial<Print>,redraw=true)=>{if(closed||bundling)return;applyDefault=false;serverError='';const format=next.format&&next.format!==s.format;s={...normalise({...s,...next}),...(paged?{format:next.format||s.format}:{})};if(format){exportFormat=s.format;refresh();build();}else sync();if(redraw)void draw();};
    const setExportFormat=(next:ExportFormat)=>{
      if(closed||bundling||saving||next===exportFormat)return;
      applyDefault=false;serverError='';exportFormat=next;
      if(next!=='xlsx')s=normalise({...s,format:next});
      refresh();build();void draw();
    };
    // Groups change the sets; more than the download holds is refused, never cut short.
    const setGroups=(g:Print['groups'])=>{
      if(closed||bundling)return;
      applyDefault=false;
      if(g&&g.view_ids.length+(g.everyone_else?1:0)>PRINT_SETS_LIMIT){notify(`At most ${PRINT_SETS_LIMIT} groups in one download.`,'error');addField=null;build();return;}
      // Only Images for changes the form; a group added, removed or Everyone else repaints the groups in place, so an open
      // Add group list stays open while its choices are made.
      const was=grouped();if(g)keptGroups=g;s=normalise({...s,groups:g});refresh();if(grouped()!==was)build();else{paintGroups();sync();}void draw();};
    // Groups, Add group and Everyone else, with each group's size for the range once drawn.
    const groupBox=el('div',{class:'export-groups'});let addField:HTMLElement|null=null;
    function paintGroups(){
      if(!grouped()){groupBox.replaceChildren();addField=null;return;}
      const ids=groupIds(),g=drawnGroups,taken=g&&new Set(ids.flatMap(id=>[...g.of(id).members]));
      const size=(n:number|undefined):(Node|string)[]=>n===undefined?[]:n?[plural(n,'person','people')]:[icon('alert'),'No one'];
      const sizeOf=(id:string)=>g?.of(id).members.size,rest=g?[...g.everyone].filter(p=>!taken!.has(p)).length:undefined;
      // An open Add group list is kept as it is (its panel lives in its field): replacing it would close it mid-choice.
      const open=!!addField?.isConnected&&!!addField.querySelector('.pick-button[aria-expanded="true"]');
      if(!open)addField=el('div',{class:'field'},el('label',{'aria-hidden':'true'},'Add group'),multiPick('Add group',G!.views.map(v=>({value:v.id,label:v.name,hint:[v.filtered?'':'Everyone',...size(sizeOf(v.id)).filter(x=>typeof x==='string')].join(' · ')||undefined})),ids,
        picked=>{const now=groupIds();setGroups({...s.groups!,view_ids:[...now.filter(v=>picked.includes(v)),...picked.filter(v=>!now.includes(v))]});},'Add group').wrap);
      const others=check('Everyone else',s.groups!.everyone_else,rest===undefined?'':rest?plural(rest,'person','people'):'No one');
      others.input.addEventListener('change',()=>setGroups({...s.groups!,everyone_else:others.input.checked}));
      const list=el('div',{class:'field'},el('span',{class:'dt-pop-label'},'Groups'),
        ids.length?el('ol',{class:'export-group-list','aria-label':'Groups'},...ids.map((id,k)=>el('li',{class:'export-group-line'},
          el('span',{class:'export-group-n','aria-hidden':'true'},String(k+1)),el('span',{class:'truncate'},groupName(id)),el('span',{class:'export-group-size'},...size(sizeOf(id))),
          iconButton('Remove '+groupName(id),'close',()=>setGroups({...s.groups!,view_ids:ids.filter(v=>v!==id)}))))):'');
      if(open){groupBox.firstElementChild!.replaceWith(list);groupBox.lastElementChild!.replaceWith(others.wrap);}
      else groupBox.replaceChildren(list,addField!,others.wrap);
    }
    const again=()=>{if(closed)return;applyDefault=false;if(bundling)return;drawn='';void draw();};  // the drawn view changed (Adjust what shows, People): draw it again
    const adjust:HTMLElement|null=host.adjust?withIcon(button('Adjust what shows…',()=>popover(adjust!,(panel,closeIt)=>host.adjust!(panel,closeIt,again),{label:'Adjust what shows',placement:'below'}),'secondary small'),'eye'):null;
    const sel=<K extends keyof Print>(label:string,key:K,options:[string,string][])=>{
      const f=select(label,options.map(([value,label])=>({value,label})),String(s[key]));
      f.input.addEventListener('change',()=>change({[key]:f.input.value} as Partial<Print>));return f.wrap;};
    const seg=<K extends keyof Print>(label:string,key:K,options:[string,string][])=>segment(label,options,String(s[key]),k=>change({[key]:k} as Partial<Print>));
    const section=(title:string,...children:(HTMLElement|HTMLElement[]|'')[])=>el('section',{class:'export-group','aria-label':title},el('h3',{class:'export-group-title'},title),...children.flat());
    // A control that redraws the form does so once its own event has reached the dialog: the dialog's unsaved-changes
    // guard would find it gone from these settings ([data-lookup]) and take it for an edit ("Close anyway?" on Escape).
    const rebuild=()=>setTimeout(()=>{if(!closed&&!bundling)build();});
    function build(){
      // A paged host: Format and one view, then paper and text size (not for text), then its own Include labels.
      if(paged){const text=s.format==='text',own=paged.includes.map(([k,label])=>{const c=check(label,s.include.includes(k));
          c.input.addEventListener('change',()=>change({include:c.input.checked?[...s.include,k]:s.include.filter(x=>x!==k)}));return c.wrap;});
        const one=select('What',[{value:'',label:'Current view'},...host.views.map(v=>({value:v.id,label:v.name}))],s.view_id||'');
        one.input.addEventListener('change',()=>change({view_id:one.input.value||null}));
        form.replaceChildren(el('div',{class:'export-preset-row'},el('span',{class:'dt-pop-label'},'Preset'),presetButton),
          section('Content',...seg('Format','format',paged.formats),one.wrap),
          section('Include',el('div',{class:'export-checks'},...own)),
          text?'':section('Page',el('div',{class:'export-pair'},sel('Paper','paper',PAPERS),sel('Orientation','orientation',ORIENTATIONS)),...seg('Margins','margins',MARGINS)),
          text?'':section('Appearance',...seg('Text size','text_size',TEXT_SIZES)));
        sync();return;}
      // What: one or more views, in the order picked; the first is the print setting's view (presets, Changed).
      const what=multiPick('What',[{value:CURRENT,label:'Current view'},...host.views.map(v=>({value:v.id,label:v.name}))],views.map(v=>v??CURRENT),
        picked=>{if(closed||bundling)return;applyDefault=false;views=picked.length?picked.map(v=>v===CURRENT?null:v):[null];refresh();if(views[0]!==s.view_id)change({view_id:views[0]});else void draw();},'Current view');
      // Range › Choose dates: a row per date range (the first is the period on screen), each at most 366 days.
      const range=select('Range',([...RANGES.filter(([k])=>k!=='rota'||host.rota),[DATES,'Choose dates']] as [string,string][]).map(([value,label])=>({value,label})),datesOn?DATES:s.range);
      range.input.addEventListener('change',()=>{if(closed||bundling)return;applyDefault=false;datesOn=range.input.value===DATES;
        const next:Partial<Print>=datesOn?(chosen.weekOnce?{}:{page_break:'week'}):{range:range.input.value as Print['range']};
        if(datesOn)chosen.weekOnce=true;s=normalise({...s,...next});refresh();rebuild();void draw();});
      const rows=datesOn?[...dates.map(([a,b],i)=>{
        const first=field('First day','date',a),last=field('Last day','date',b);
        const apply=()=>{if(closed||bundling)return;applyDefault=false;const p=dateValue(first.input),q=dateValue(last.input),n=p&&q&&q>=p?daysFrom(p,q).length:0;
          if(n>366||last.input.validationMessage==='Choose at most 366 days.')last.input.setCustomValidity(n>366?'Choose at most 366 days.':'');if(n>366)last.input.reportValidity();
          if(!n||n>366||dates[i][0]===p&&dates[i][1]===q)return;dates[i]=[p,q];refresh();void draw();};
        first.input.addEventListener('change',apply);last.input.addEventListener('change',apply);
        return el('div',{class:'export-dates-row'},dateRange(dates.length>1?`Dates ${i+1}`:'Dates',first,last,{maxDays:366}),
          dates.length>1?iconButton('Remove these dates','trash',()=>{if(closed||bundling)return;applyDefault=false;dates.splice(i,1);refresh();rebuild();void draw();}):'');}),
        withIcon(button('Add dates',()=>{if(closed||bundling)return;applyDefault=false;dates.push(monthAfter(dates.at(-1)![1]));refresh();rebuild();},'secondary small'),'plus')]:[];
      const short=phoneQuery.matches;
      const tabular=exportFormat==='csv'||exportFormat==='xlsx',serverTabular=serverMode();
      const formatOpts:[ExportFormat,string][]=serverCtx
        ?(short?[['print','PDF'],['png','Image'],['csv','CSV'],['xlsx','Excel']]:[['print','Print / PDF'],['png','Image (PNG)'],['csv','Data (CSV)'],['xlsx','Excel (.xlsx)']])
        :(short?[['print','PDF'],['png','Image'],['csv','CSV']]:[['print','Print / PDF'],['png','Image (PNG)'],['csv','Data (CSV)']]);
      const format=segment('Format',formatOpts,exportFormat,k=>setExportFormat(k as ExportFormat));
      if(formatOpts.length>3)format[1].classList.add('export-seg-2col');
      const rowsChoice=serverCtx&&exportFormat==='csv'?segment('Rows',CSV_ROWS,csvRows,k=>{
        if(closed||bundling||saving)return;
        serverError='';csvRows=k as CsvRows;refresh();build();void draw();
      }):[];
      if(rowsChoice.length)rowsChoice[1].classList.add('export-seg-2col');
      if(serverTabular){
        const whatOpts:[ServerExportWhat,string][]=serverCtx!.teamRead
          ?[['rota','Whole rota'],['shown','Shown here'],...(serverCtx!.myPersonId?[['mine','My duties'] as [ServerExportWhat,string]]:[])]
          :[['mine','My duties'],['shown','Shown here']];
        if(!whatOpts.some(([k])=>k===serverWhat))serverWhat=whatOpts[0][0];
        const whatSeg=segment('What',whatOpts,serverWhat,k=>{
          if(closed||saving)return;
          serverError='';serverWhat=k as ServerExportWhat;renderServerPreview();sync();
        });
        const rangeSel=select('Range',[{value:'rota',label:'This rota'},{value:'view',label:'As on screen'},{value:'dates',label:'Choose dates'}],serverRange);
        rangeSel.input.addEventListener('change',()=>{
          if(closed||saving)return;
          serverError='';serverRange=rangeSel.input.value as ServerExportRangeMode;
          rebuild();renderServerPreview();sync();
        });
        const dateFields:HTMLElement[]=[];
        if(serverRange==='dates'){
          const first=field('First day','date',serverDates[0]),last=field('Last day','date',serverDates[1]);
          const applyDates=()=>{
            if(closed||saving)return;
            const p=dateValue(first.input),q=dateValue(last.input);
            if(p&&q){
              if(q<p){last.input.setCustomValidity('Choose a last day on or after the first day.');last.input.reportValidity();}
              else if(last.input.validationMessage)last.input.setCustomValidity('');
              serverDates=[p,q];serverError='';renderServerPreview();sync();
            }
          };
          first.input.addEventListener('change',applyDates);last.input.addEventListener('change',applyDates);
          dateFields.push(el('div',{class:'export-dates-row'},dateRange('Dates',first,last,{maxDays:366})));
        }
        form.replaceChildren(section('Content',...format,...rowsChoice,...whatSeg,rangeSel.wrap,...dateFields));
        sync();return;
      }
      const pct=field('Zoom (%)','number',s.scale_percent??100,{min:25,max:200,step:5});pct.wrap.hidden=s.scale!=='custom';
      pct.input.addEventListener('change',()=>{if(pct.input.reportValidity())change({scale_percent:Number(pct.input.value)});});
      const scale=sel('Scale','scale',SCALES);scale.querySelector('select')!.addEventListener('change',()=>{pct.wrap.hidden=s.scale!=='custom';});
      const includes=INCLUDES.map(([k,label])=>{const c=check(label,s.include.includes(k));
        c.input.addEventListener('change',()=>change({include:c.input.checked?[...s.include,k]:s.include.filter(x=>x!==k)}));return c.wrap;});
      const repeat=check('Repeat column headers on every page',s.repeat_headers);repeat.input.addEventListener('change',()=>change({repeat_headers:repeat.input.checked}));
      const people=host.people,each=grouped();
      const imagesFor=groupable()?segment('Images for',[['view','This view'],['groups','Each group']],each?'groups':'view',k=>setGroups(k==='groups'?keptGroups:null)):[];
      const whatField=el('div',{class:'field'},el('label',{'aria-hidden':'true'},'What'),what.wrap);
      const peopleField=people?(()=>{const f=select('People on each duty',people.options.map(([value,label])=>({value,label})),people.value());f.input.addEventListener('change',()=>{people.set(f.input.value);again();});return f.wrap;})():'';
      const pageBreak=tabular?'':sel('Page break','page_break',BREAKS);
      const paper=tabular?'':section('Page',el('div',{class:'export-pair'},sel('Paper','paper',PAPERS),sel('Orientation','orientation',ORIENTATIONS)),
          el('div',{class:'export-pair'},scale,pct.wrap),...seg('Margins','margins',MARGINS),
          ...(exportFormat==='png'?[...segment('Image quality',Object.entries(PRINT_IMAGE_DPI),String(dpiOf(s)),k=>change({image_dpi:Number(k) as Print['image_dpi']},false)),pageSlot]:[]));
      const look=tabular?'':section('Appearance',...seg('Text size','text_size',TEXT_SIZES),...seg('Colour','colour',[['colour','Colour'],['greyscale','Greyscale']]));
      const include=tabular?'':section('Include',el('div',{class:'export-checks'},...includes),repeat.wrap);
      const preset=tabular?'':el('div',{class:'export-preset-row'},el('span',{class:'dt-pop-label'},'Preset'),presetButton);
      paintGroups();
      // A phone by group: the choices that make the groups first, every other setting in More settings in its usual order.
      if(short&&each)form.replaceChildren(preset,section('Content',...format,...imagesFor,groupBox),
        el('details',{class:'export-more'},el('summary',{},'More settings'),whatField,range.wrap,...rows,peopleField,pageBreak,adjust||'',paper,look,include));
      else form.replaceChildren(preset,section('Content',...format,...rowsChoice,whatField,range.wrap,...rows,...imagesFor,each?groupBox:'',peopleField,pageBreak,adjust||''),paper,look,include);
      sync();
    }
    const serverPayloadNow=():ScheduleExportInput|null=>{
      if(!serverCtx?.rota||!serverMode())return null;
      return buildScheduleExportRequest({
        rota:serverCtx.rota,format:exportFormat==='xlsx'?'xlsx':'csv',
        grouping:exportFormat==='csv'&&csvRows!=='list'?csvRows:undefined,
        what:serverWhat,rangeMode:serverRange,screenDays:serverCtx.screenDays,customDates:serverDates,
        teamRead:serverCtx.teamRead,myPersonId:serverCtx.myPersonId,filteredPersonId:serverCtx.filteredPersonId,
        shownShifts:serverCtx.shownShifts,myShownShifts:serverCtx.myShownShifts,
      });
    };
    const serverScopeWords=(payload:ScheduleExportInput|null)=>{
      if(serverWhat==='mine')return 'My duties';
      if(serverWhat==='shown'){
        const count=payload?.shift_ids?.length??0;
        const base=`Shown here (${plural(count,'session')})`;
        return serverCtx?.teamRead&&serverCtx.filteredPersonId&&serverCtx.filteredPersonName?`${base} · ${serverCtx.filteredPersonName}`:base;
      }
      return 'Whole rota';
    };
    const serverRangeWords=(rota:ServerExportRota,payload:ScheduleExportInput|null)=>{
      const start=payload?.range?.start||rota.starts_on,end=payload?.range?.end||rota.ends_on;
      return start<end?datesLabel(start,shiftIsoDay(end,-1)):`${start} – ${end}`;
    };
    const paintServerAlert=()=>{
      const show=serverMode()&&!!serverError;
      serverAlert.hidden=!show;
      if(show)serverAlert.replaceChildren(icon('alert'),el('span',{},serverError));
      else serverAlert.replaceChildren();
    };
    function renderServerPreview(){
      paintServerAlert();
      if(!serverCtx?.rota){
        stage.replaceChildren(emptyLine(serverCtx?.unavailableReason||'No active draft or published rota is in view.',null,'export-wait'));
        return;
      }
      const rota=serverCtx.rota,payload=serverPayloadNow(),isXlsx=exportFormat==='xlsx';
      const statusText=rota.draft?'Draft, not published':`Published · version ${rota.source.kind==='published'?rota.source.sequence:1}${rota.source.kind==='published'&&!rota.source.current?' · superseded':''}`;
      const heading=isXlsx?'Excel workbook (.xlsx)':`CSV · ${GROUPING_LABELS[csvRows as ScheduleExportGrouping]}`;
      const details=isXlsx
        ?el('div',{class:'export-tabular-sheets'},
            el('p',{class:'export-tabular-lead'},'Includes three sheets using the same session and presence data:'),
            el('ul',{class:'export-tabular-list'},...WORKBOOK_SHEETS.map(([,label,desc])=>el('li',{},el('strong',{},label),el('span',{},` — ${desc}`)))))
        :el('p',{class:'export-tabular-lead'},`UTF-8 CSV (with BOM and CRLF) with one row per presence interval, sorted ${GROUPING_LABELS[csvRows as ScheduleExportGrouping].toLowerCase()}.`);
      const scopeLine=el('dl',{class:'export-tabular-facts'},
        el('div',{},el('dt',{},'Rota'),el('dd',{},`${rota.name} (${statusText})`)),
        el('div',{},el('dt',{},'What'),el('dd',{},serverScopeWords(payload))),
        el('div',{},el('dt',{},'Dates'),el('dd',{},serverRangeWords(rota,payload))),
        ...(!serverCtx.teamRead?[el('div',{},el('dt',{},'Access'),el('dd',{},'Includes only your own published duties.'))]:[]));
      stage.replaceChildren(el('div',{class:'export-tabular-card'},
        el('div',{class:'export-tabular-head'},el('h4',{class:'export-tabular-title'},heading),
          el('span',{class:'export-status'+(rota.draft?' draft':'')},statusText)),
        details,scopeLine));
    }
    /** The preset button (name, and "changed" when the settings differ from it), the action and the summary. */
    function sync(){
      const changed=paged?!samePrint(presetPrint(),s)||presetPrint().format!==s.format:!samePreset(presetPrint(),s);
      presetButton.replaceChildren(el('span',{class:'truncate'},presetName()),changed?el('span',{class:'badge'},'Changed'):'');
      presetButton.setAttribute('aria-label',`Preset: ${presetName()}${changed?', changed':''}`);
      const serverTabular=serverMode();
      paintServerAlert();
      if(serverTabular){
        if(!saving)go.lastChild!.textContent=exportFormat==='xlsx'?'Save Excel (.xlsx)':'Save CSV';
        pageSlot.hidden=true;groupSlot.hidden=true;setBox.hidden=true;able();
        if(saving)return;
        if(serverError){summary.textContent=serverError;return;}
        if(!serverCtx?.rota){summary.textContent=serverCtx?.unavailableReason||'No active draft or published rota is in view.';return;}
        const payload=serverPayloadNow();
        const lead=exportFormat==='xlsx'?'3 sheets (By day, By person, By service)':`CSV · ${GROUPING_LABELS[csvRows as ScheduleExportGrouping]}`;
        summary.textContent=[lead,serverScopeWords(payload),serverRangeWords(serverCtx.rota,payload)].join(' · ');
        return;
      }
      const many=sets.length>1,short=phoneQuery.matches,each=grouped();
      if(!saving)go.lastChild!.textContent=each?(failed?'Save again':'Save images'):s.format==='print'?'Print…':many?(short?'Save (.zip)':s.format==='png'?'Save images (.zip)':'Save CSV (.zip)'):s.format==='png'?'Save PNG':s.format==='text'?'Save TXT':'Save CSV';
      kept.last={id:presetId,print:s};
      // Several sets: every page of every set is saved (no Page to save); the sets, how they are made, the paper and pixels.
      // Each group: the group-and-page select above the preview takes Page to save's place.
      pageSlot.hidden=many||each;groupSlot.hidden=!each;able();
      if(saving)return;
      if(each){const px=pagePixels(s,dpiOf(s)),n=groupIds().length+(s.groups!.everyone_else?1:0),combos=sets.length/Math.max(1,n);
        summary.textContent=failed||(sets.length>MAX_SETS?`At most ${MAX_SETS} sets in one download. Remove a group, a view or a date range.`:!n?'Add a group or choose Everyone else.':nobody?NOBODY
          :[combos>1?plural(sets.length,'set'):'Published schedule',plural(n,'group'),combos>1||groupPages===null?'':plural(groupPages,'page'),`${px.width} × ${px.height} px`,G!.leave?'':'without leave',
            sources.some(x=>x.leavePartial)?TERMS.leaveIncomplete:''].filter(Boolean).join(' · '));}
      else if(many){const px=pagePixels(s,dpiOf(s));
        summary.textContent=failed||(sets.length>MAX_SETS?`At most ${MAX_SETS} sets in one download. Remove a view or a date range.`:short?plural(sets.length,'set')
          :[plural(sets.length,'set'),datesOn?`${plural(views.length,'view')} × ${plural(dates.length,'date range')}`:plural(views.length,'view'),
            s.format==='csv'?'':`${s.paper.toUpperCase()} ${s.orientation}`,s.format==='png'?`${px.width} × ${px.height} px`:''].filter(Boolean).join(' · '));
        if(!failed&&sets.length<=MAX_SETS&&s.format!=='csv'&&sources.some(x=>x.leavePartial))summary.textContent+=' · '+TERMS.leaveIncomplete;}
      // An image is one page: its exact pixels, and which page of how many (the PDF holds every page).
      else if(s.format==='png'&&pages){const px=pagePixels(s,dpiOf(s));
        summary.textContent=(pages<2?'1 page':pick==='all'?`${pages} pages`:`Page ${pick} of ${pages}`)+` · ${px.width} × ${px.height} px`+notes;}
    }
    /** The preview: the view and range drawn (when they changed), then paged. */
    let pages=0,notes='';  // the preview's page count and its warnings, for the summary
    // PNG of several pages: the page to save (1-based), or every page as one ZIP, chosen beside the image quality.
    let pick:number|'all'=1;const pageSlot=el('div',{class:'export-page-pick'});
    const pickPage=()=>{if(pick!=='all')pick=Math.min(Math.max(1,pick),Math.max(1,pages));
      if(pages<2){pageSlot.replaceChildren();return;}
      const f=select('Page to save',[...Array.from({length:pages},(_,i)=>({value:String(i+1),label:`Page ${i+1} of ${pages}`})),{value:'all',label:'All pages (.zip)'}],String(pick));
      f.input.addEventListener('change',()=>{pick=f.input.value==='all'?'all':Number(f.input.value);sync();});pageSlot.replaceChildren(f.wrap);};
    // Save is offered when the preview is drawn and no save is running (a preview finishing mid-save never re-offers it).
    // bundling: a save of several sets draws each set itself, so the preview does not draw meanwhile.
    let ready=false,saving=false,bundling=false;const able=()=>{
      if(serverMode()){
        const badDates=serverRange==='dates'&&(!serverDates[0]||!serverDates[1]||serverDates[0]>serverDates[1]);
        const unavailable=!serverCtx?.rota||badDates;
        go.disabled=saving||unavailable;
        if(unavailable)go.setAttribute('aria-describedby',summary.id);else go.removeAttribute('aria-describedby');
        return;
      }
      const none=grouped()&&(nobody||!sets.some(x=>x.group));
      go.disabled=saving||!ready||sets.length>MAX_SETS||none;if(none)go.setAttribute('aria-describedby',summary.id);else go.removeAttribute('aria-describedby');};
    // Each group: one page at a time, chosen by group and page ("Group · page 1 of 2").
    const groupSlot=el('div',{class:'export-page-pick export-group-pick'});groupSlot.hidden=true;
    let groupPage1=1,groupDocs=new Map<number,HTMLElement>();
    const showGroupPage=()=>{const doc=groupDocs.get(at),page=doc?.children[groupPage1-1];
      if(!doc||!page){stage.replaceChildren(emptyLine(sets[at]?.group_name?`No one in ${sets[at].group_name} for these days.`:'Add a group or choose Everyone else.',null,'export-wait'));return;}
      const one=doc.cloneNode(false) as HTMLElement;one.append(page.cloneNode(true));show(one);};
    const pickGroupPage=()=>{
      const opts=[...groupDocs.entries()].flatMap(([j,d])=>Array.from({length:d.children.length},(_,k)=>({value:`${j}:${k+1}`,label:`${sets[j].group_name} · page ${k+1} of ${d.children.length}`})));
      if(!opts.length){groupSlot.replaceChildren();return;}
      const f=select('Group and page',opts,opts.some(o=>o.value===`${at}:${groupPage1}`)?`${at}:${groupPage1}`:opts[0].value);
      [at,groupPage1]=f.input.value.split(':').map(Number) as [number,number];
      f.input.addEventListener('change',()=>{if(closed||saving)return;[at,groupPage1]=f.input.value.split(':').map(Number) as [number,number];paintSets();showGroupPage();});
      groupSlot.replaceChildren(f.wrap);};
    // A picture: its copied labels and buttons are not the dialog's.
    const show=(doc:HTMLElement)=>{doc.setAttribute('aria-hidden','true');doc.inert=true;stage.replaceChildren(doc);
      doc.style.setProperty('zoom',String(Math.min(1,(stage.clientWidth-32)/doc.offsetWidth)));};
    const daysIn=(from:ExportSource[])=>({asked:from.flatMap(x=>x.days?.asked||[]),shown:from.flatMap(x=>x.days?.shown||[])});
    // One draw on the export host at a time: previews and bundles share the host's Schedule state, so every
    // host.draw waits for any earlier draw to settle before starting; stale queued previews skip calling host.draw.
    let hostQueue:Promise<unknown>=Promise.resolve();
    const hostDraw=(o:Parameters<ExportHost['draw']>[0],active:()=>boolean):Promise<ExportSource[]|null>=>{
      const next=hostQueue.then(()=>closed||!active()?null:host.draw({...o,stop:()=>closed||!active()}));
      hostQueue=next.then(()=>{},()=>{});
      return next;
    };
    const layoutOpts=(stop:()=>boolean):PagesOptions=>({minScale:host.minScale,weekStart:host.weekStart,stop});
    const showProgress=(current:number,total:number,extra='',clockEl?:HTMLElement)=>{
      const words=`Making images · ${current} of ${Math.max(current,total)}${extra?' · '+extra:''}`;
      const nodes:Node[]=[el('span',{class:'spinner','aria-hidden':'true'}),el('span',{},words)];
      if(clockEl)nodes.push(clockEl);
      summary.replaceChildren(...nodes);
    };
    async function draw(){
      if(closed||bundling)return;
      if(serverMode()){serial++;ready=!!serverCtx?.rota;renderServerPreview();sync();return;}
      if(paged){const mine=++serial;ready=false;able();
        try{const out=await paged.pages({...s});if(mine!==serial||closed)return;
          if(out.doc){out.doc.setAttribute('aria-hidden','true');out.doc.inert=true;stage.replaceChildren(out.doc);
            // Fitted to one page's width: on a phone the pages sit side by side and scroll sideways.
            const first=out.doc.querySelector<HTMLElement>('.export-page');out.doc.style.setProperty('zoom',String(Math.min(1,(stage.clientWidth-32)/(first||out.doc).offsetWidth)));}
          else stage.replaceChildren(el('pre',{class:'export-csv'},out.text||''));
          if(!saving)summary.textContent=out.summary;ready=true;able();
        // A read that failed is an error with Retry (DESIGN.md); the host's own refusal (too many rules) stays its words.
        }catch(error){if(mine===serial&&!closed){stage.replaceChildren(error instanceof ApiError?readFailed('the rules',error,()=>void draw()):el('p',{class:'muted export-wait'},(error as Error).message));able();}}
        return;}
      const i=at,x=sets[i],table=s.format==='csv',mine=++serial,chunk=!table&&(s.page_break==='week'||s.page_break==='month')?s.page_break:null;
      const want=wantOf(x,s),stale=()=>closed||bundling||mine!==serial;
      if(x.group===''){groupDocs=new Map();groupPages=null;nobody=false;pickGroupPage();showGroupPage();ready=false;paintGroups();sync();return;}
      try{
        if(want!==drawn){
          stage.replaceChildren(el('p',{class:'muted export-wait'},'Drawing…'));ready=false;able();
          const next=await hostDraw({view_id:x.view_id,range:s.range,from:x.from,to:x.to,chunk,table,groups:x.group!==undefined},()=>!bundling&&mine===serial);
          if(!next||!next.length||stale())return;sources=next;drawn=want;
          if(info[i]?.state==='failed'){info[i]={...info[i],state:undefined,error:''};paintSets();}
        }
        if(x.group!==undefined){
          // Every group of this view and dates, paged cooperatively (the summary counts every page); the preview shows one page.
          drawnGroups=sources[0]?.group;const ids=groupIds(),days=daysIn(sources);groupDocs=new Map();let total=0;
          for(let j=0;j<sets.length;j++){
            const y=sets[j];if(wantOf(y,s)!==want)continue;
            const got=groupSources(sources,y.group!,y.group_name!,ids);
            const r=got?await pagesOfAsync(got,s,layoutOpts(stale)):null;
            if(stale())return;
            if(r?.count)groupDocs.set(j,r.doc);total+=r?.count||0;info[j]={...info[j],images:r?.count||0,days};
          }
          groupPages=total;nobody=!total&&sets.every(y=>wantOf(y,s)===want);
          if(!groupDocs.has(at))groupPage1=1;pickGroupPage();showGroupPage();paintSets();paintGroups();ready=true;sync();return;
        }
        if(s.format==='csv'){
          const csv=csvOf(sources[0].view);ready=!!csv;able();
          const lines=csv?csv.split('\r\n').slice(0,-1):[];pages=0;
          stage.replaceChildren(csv?el('pre',{class:'export-csv'},lines.slice(0,40).join('\n')+(lines.length>40?`\n… ${lines.length-40} more rows`:'')):el('p',{class:'muted export-wait'},'Nothing to list for these days and filters.'));
          if(!saving)summary.textContent=csv?`${lines.length-1} ${lines.length===2?'row':'rows'} · columns as in the ${sources[0].view.querySelector('table')?'List':'view'}`:'';
          info[i]={...info[i],images:csv?1:0,days:daysIn(sources)};paintSets();sync();return;
        }
        const laid=await pagesOfAsync(sources,s,layoutOpts(stale));
        if(!laid||stale())return;
        const {doc,count:n,clipped,tall,floorLimited}=laid;
        show(doc);info[i]={...info[i],images:n,days:daysIn(sources)};paintSets();
        notes=(sources.some(x=>x.leavePartial)?' · '+TERMS.leaveIncomplete:'')+exportNotes(s,clipped,tall,floorLimited?n:0);
        if(n!==pages){pages=n;pickPage();}
        if(!saving)summary.textContent=`${n} page${n===1?'':'s'} · ${s.paper.toUpperCase()} ${s.orientation}`+notes;sync();
        ready=true;able();
      }catch(error){if(mine===serial&&!closed&&!bundling){stage.replaceChildren(el('p',{class:'muted export-wait'},(error as Error).message));ready=false;able();
        info[i]={...info[i],state:'failed',error:(error as Error).message};paintSets();}}
    }
    // One save at a time, of the settings and drawn view as they were when Save was chosen (later changes only redraw
    // the preview). An image still drawing when the dialog closes is dropped, never downloaded afterwards.
    // Several sets: each drawn in turn (the preview follows), every page of each, then one PDF or one ZIP with its
    // contents file first. A set that cannot be drawn saves nothing: its row says why and the others say where it stopped.
    const bundle=async()=>{
      const print={...s},runSets=sets.map(x=>({...x})),n=runSets.length,short=phoneQuery.matches,table=print.format==='csv',chunk=!table&&(print.page_break==='week'||print.page_break==='month')?print.page_break:null;
      const items:BundleItem[]=[],files:{name:string;data:Uint8Array}[]=[],all:ExportSource[]=[];let i=0,department='';
      const each=grouped(),ids=groupIds(),skipped:string[]=[];let last='',raw:ExportSource[]=[],leavePartial=false;
      const knownCounts:(number|undefined)[]=runSets.map((_,k)=>info[k]?.images);
      const totalImages=()=>Math.max(files.length+1,knownCounts.reduce<number>((a,c)=>a+(c??1),0));
      // One cancellable progress line ("Making images · i of N"), with elapsed clock for Each group.
      const clock=el('span',{'aria-hidden':'true'}),t0=Date.now();
      const tick=()=>{const sec=Math.floor((Date.now()-t0)/1000);clock.textContent=` · ${Math.floor(sec/60)}:${String(sec%60).padStart(2,'0')}`;};
      const timer=each?setInterval(tick,1000):0;
      // Settings are disabled while saving (the disabled tokens); the same controls come back after.
      menu?.close();
      const locked=[...form.querySelectorAll<HTMLButtonElement|HTMLInputElement|HTMLSelectElement>('button,input,select'),
        ...groupSlot.querySelectorAll<HTMLButtonElement|HTMLInputElement|HTMLSelectElement>('button,input,select')].filter(c=>!c.disabled);
      serial++;bundling=true;failed='';host.keep?.(print);for(const c of locked)c.disabled=true;info=runSets.map((_,k)=>({...info[k],state:'waiting' as const}));
      const say=(current:number)=>{
        if(print.format==='png'){
          go.lastChild!.textContent=each?'Save images':'Saving…';
          if(each)tick();
          showProgress(current,totalImages(),each?runSets[i]?.group_name||'':'',each?clock:undefined);
          return;
        }
        go.lastChild!.textContent=short?'Saving…':`Saving set ${i+1} of ${n}…`;
        summary.textContent=short?`Set ${i+1} of ${n}`:`Saving set ${i+1} of ${n}`;};
      paintSets();say(1);
      try{
        // Wait for any in-flight preview draw on the host to settle before starting bundle draws.
        await hostQueue;
        if(closed)return;
        for(;i<n;i++){
          const x=runSets[i];at=i;info[i]={...info[i],state:'drawing',page:''};paintSets();say(files.length+1);
          const want=wantOf(x,print);
          if(want!==last){const next=await hostDraw({view_id:x.view_id,range:print.range,from:x.from,to:x.to,chunk,table,groups:each},()=>!closed);if(!next||!next.length||closed)return;raw=next;last=want;}
          drawn='';department||=raw[0]?.department||'';let srcs=raw;
          if(each){const got=groupSources(raw,x.group!,x.group_name!,ids);
            if(!got){skipped.push(x.group_name!);knownCounts[i]=0;info[i]={...info[i],images:0,days:daysIn(raw),state:'ready',page:''};paintSets();continue;}srcs=got;
            leavePartial||=srcs.some(z=>z.leavePartial);}
          const draft=srcs.some(z=>z.draft),d=daysIn(srcs),start=items.length;info[i]={...info[i],days:d};
          if(table){const csv=csvOf(srcs[0].view);if(!csv)throw new Error('Nothing to list for these days and filters.');
            items.push({view:srcs[0].title||x.name,asked:d.asked,shown:d.shown,page:1,pages:1,draft,ext:'csv'});files.push({name:'',data:new TextEncoder().encode('﻿'+csv)});}
          else if(print.format==='print')all.push(...srcs);
          else{
            // Pages are numbered across the set; each page's days are its own chunk's.
            const laid=await pagesOfAsync(srcs,print,layoutOpts(()=>closed));if(!laid||closed)return;
            const {doc,count,owners}=laid;
            knownCounts[i]=count;
            show(doc.cloneNode(true) as HTMLElement);info[i]={...info[i],images:count};
            for(let k=0;k<count;k++){info[i]={...info[i],page:`Page ${k+1} of ${count}`};paintSets();say(files.length+1);
              await nextTick();if(closed)return;
              const png=await pagePng(doc,k,dpiOf(print),()=>closed);if(!png||closed)return;
              const bytes=new Uint8Array(await png.arrayBuffer());if(closed)return;
              const z=srcs[owners[k]??0],own=z.days||d;
              items.push({view:(each?z.department:z.title)||x.name,group:x.group_name||undefined,asked:own.asked,shown:own.shown,page:k+1,pages:count,draft:z.draft,ext:'png'});
              files.push({name:'',data:bytes});}
          }
          // A week or month whose days the view all hides is not drawn: its days stay in the contents, as not shown.
          if(x.from&&x.to&&items.length>start){const got=new Set(items.slice(start).flatMap(t=>t.asked)),miss=daysFrom(x.from,x.to).filter(t=>!got.has(t)),end=items.at(-1)!;
            if(miss.length)end.asked=[...end.asked,...miss].sort();}
          info[i]={...info[i],state:'ready',page:''};paintSets();
        }
        if(closed)return;
        if(print.format==='print'){const laid=await pagesOfAsync(all,print,layoutOpts(()=>closed));if(!laid||closed)return;printPdf(laid.doc,print);close();return;}
        // Every group empty in every range: nothing to save, said where Save is.
        if(each&&!files.length){failed=NOBODY;return;}
        const list=bundleFiles(items),enc=new TextEncoder();
        if(closed)return;
        download(new Blob([zipStore([{name:list.contentsName,data:enc.encode(list.contents)},...files.map((f,k)=>({...f,name:list.names[k]}))])],{type:'application/zip'}),bundleName(department,items));
        if(each){const done=groupsSaved(files.length,[...new Set(skipped)]);notify(leavePartial?`${done.text} ${TERMS.leaveIncomplete}`:done.text,leavePartial?'warning':done.tone);}
        else notify(`Saved ${plural(files.length,table?'file':'image')} (.zip)`,'success');
        close();
      }catch(error){
        if(closed)return;
        info=info.map((p,k)=>({...p,state:k<i?'ready' as const:k===i?'failed' as const:'later' as const,error:k===i?(error as Error).message:''}));
        failed=each?`Nothing saved · ${runSets[i]?.group_name}: ${(error as Error).message}`:`Nothing saved · set ${i+1} of ${n} could not be drawn`;
      }finally{
        clearInterval(timer);
        bundling=false;saving=false;
        if(!closed){for(const c of locked)c.disabled=false;const syncMenu=pendingPresets;pendingPresets=false;build();paintSets();if(syncMenu)redrawMenu();drawn='';void draw();}
      }
    };
    const runServerExport=async()=>{
      const payload=serverPayloadNow();
      if(!payload||!serverCtx?.rota)return;
      const rota=serverCtx.rota;
      serverError='';paintServerAlert();
      const locked=[...form.querySelectorAll<HTMLButtonElement|HTMLInputElement|HTMLSelectElement>('button,input,select')].filter(c=>!c.disabled);
      for(const c of locked)c.disabled=true;
      const abort=new AbortController();serverAbort=abort;
      go.lastChild!.textContent='Saving…';
      summary.replaceChildren(el('span',{class:'spinner','aria-hidden':'true'}),el('span',{},payload.format==='xlsx'?'Preparing Excel (.xlsx)…':'Preparing CSV…'));
      try{
        const downloader=serverCtx.download||downloadBlob;
        const result=await downloader(SCHEDULE_EXPORT_PATH,{method:'POST',body:payload,signal:abort.signal});
        if(closed)return;
        download(result.blob,result.filename||fallbackScheduleExportFilename(rota,payload.format,payload.grouping??undefined));
        close();
      }catch(error){
        if(closed||sessionChanged(error))return;
        serverError=scheduleExportErrorMessage(error);
        renderServerPreview();
      }finally{
        if(serverAbort===abort)serverAbort=null;
        saving=false;
        if(!closed){for(const c of locked)c.disabled=false;able();sync();}
      }
    };
    const run=async()=>{
      if(saving||go.disabled)return;saving=true;applyDefault=false;able();
      if(serverMode()){await runServerExport();return;}
      // Each group always saves one ZIP, even of one group.
      if(sets.length>1||grouped()){await bundle();return;}
      const print={...s},from=sources,page=pick,count=pages;
      host.keep?.(print);
      try{
        // A paged host draws afresh for the settings as chosen: the text saved as a file, the pages printed.
        if(paged){const out=await paged.pages(print);if(closed)return;
          if(out.text!==undefined)download(new Blob([out.text],{type:'text/plain;charset=utf-8'}),out.name);else if(out.doc)printPdf(out.doc,print);
          close();return;}
        // A draft's file says so in its name, as its page says "Draft, not published"; the CSV's columns stay as they are.
        const src=from[0],name=`${src.title} ${src.period}${src.draft?' (draft, not published)':''}`;
        if(print.format==='csv'){const csv=csvOf(src.view);if(csv&&!closed)download(new Blob(['﻿'+csv],{type:'text/csv'}),name+'.csv');}
        else if(print.format==='print'){
          const laid=await pagesOfAsync(from,print,layoutOpts(()=>closed));if(!laid||closed)return;
          printPdf(laid.doc,print);
        }else{
          // Layout + PNG rendering tracked through one cancellable progress line ("Making images · i of N").
          const estTotal=page==='all'&&count>1?count:1;
          go.lastChild!.textContent='Saving…';
          showProgress(1,estTotal);
          const laid=await pagesOfAsync(from,print,layoutOpts(()=>closed));if(!laid||closed)return;
          const {doc,count:total}=laid;
          if(page==='all'&&total>1){
            // Every page, one at a time (only one picture is held while drawing), then one ZIP of them.
            const files:{name:string;data:Uint8Array}[]=[];
            for(let k=0;k<total;k++){
              showProgress(k+1,total);
              await nextTick();if(closed)return;
              const png=await pagePng(doc,k,dpiOf(print),()=>closed);if(!png||closed)return;
              const bytes=new Uint8Array(await png.arrayBuffer());if(closed)return;
              files.push({name:fileName(`${name} page ${String(k+1).padStart(String(total).length,'0')}.png`),data:bytes});
            }
            if(closed)return;
            download(new Blob([zipStore(files)],{type:'application/zip'}),name+'.zip');
          }else{
            const at=page==='all'?1:Math.min(page,total);
            showProgress(1,1);
            await nextTick();if(closed)return;
            const png=await pagePng(doc,at-1,dpiOf(print),()=>closed);if(!png||closed)return;
            download(png,name+(total>1?` page ${at}`:'')+'.png');
            // Several pages: the dialog stays for the next one.
            if(total>1){notify(`Page ${at} of ${total} saved.`,'success');if(at===pick&&pick<pages){pick++;pickPage();}return;}
          }
        }
        close();
      }catch(error){if(!closed)notify((error as Error).message,'error',undefined,error);}
      finally{saving=false;if(!closed){const syncMenu=pendingPresets;pendingPresets=false;able();sync();if(syncMenu)redrawMenu();}}
    };
    body.append(el('div',{class:'export-split'},el('div',{class:'export-left'},serverAlert,setBox,groupSlot,stage),form),el('div',{class:'actions export-actions'},
      host.publishedSheet?button('Published sheet…',()=>{close();host.publishedSheet!();},'ghost'):'',summary,el('span',{class:'grow'}),button('Cancel',close,'secondary'),go));
    build();
    requestAnimationFrame(()=>void draw());
    // Saved presets and defaults: a default applies only when this session has not chosen settings yet.
    if(!paged)void reload(true).catch(()=>{/* built-ins still work */});
  });
}
