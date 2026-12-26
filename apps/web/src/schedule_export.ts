/** Print or export a Schedule view: one dialog with a live paged preview, presets (print_presets.ts) and every page
 *  setting. The view is copied (never moved), cleaned of controls and laid out in real pages here: column headers
 *  repeated, a row split only when no page holds it whole under those headers (between whole sessions, teams or
 *  trainees), a group header kept with its first row, page numbers counted. The preview is those pages, so it prints as
 *  it shows. Layout draws the same sessions another way instead (export_layout.ts: any rows by any columns, people with
 *  coverage bars, a list), as pages, as one HTML file (export_render.ts) and as CSV rows. PDF goes through the browser's print window (vector, searchable text), PNG through the
 *  feedback capture's renderer one page per image at the chosen image quality (never the screen's pixel density), CSV from
 *  the view's table (a view without one is drawn as the List). Always in the light theme. */
import {el,button,withIcon,select,check,field,notify,showDialog,popover,menu as openMenu,menuSource,opens,refreshMenu,download,fileName,icon,iconButton,multiPick,phoneQuery,plural,dayRange,formatDay,readFailed,WEEKDAYS,legend,emptyLine,departmentDateTime} from './dom.js';
import {rotaVisit} from './rota_visit.js';
import {ApiError,downloadBlob,onSessionReset,sessionChanged,type BinaryDownloadOptions,type BinaryDownloadResult} from './api.js';
import {dateRange,dateValue,lastIncludedDate} from './date_picker.js';
import {orderRows} from './view_settings.js';
import {segment} from './segment.js';
import {render} from './feedback_capture.js';
import {zipStore} from './zip.js';
import {savedViewItems,builtinViewItems,fetchViewList,type SavedView} from './table_view.js';
import {PLANNER_TIME_AXES,PRINT_COLOUR_LABELS,PRINT_COVERAGE_KEYS,PRINT_TEAM_KEYS,PRINT_DIMENSIONS,PRINT_IMAGE_DPI,PRINT_MIN_SCALE_DEFAULT,PRINT_MIN_SCALE_LIMITS,PRINT_SETS_LIMIT,PRINT_SORT_LABELS,SCHEDULE_EXPORT_MAX_ROWS,SCHEDULE_EXPORT_MAX_SHIFTS,SCHEDULE_EXPORT_PATH,type PrintSettings,type ScheduleExportDraft,type ScheduleExportInput,type ScheduleExportPublished,type ScheduleExportRange,type TableViewDefinition,type TableViewDefaults} from './generated.js';
import {BUILT_INS,INCLUDES,normalise,samePrint,samePreset,applyPreset,startingPreset,session,openingPrint,dpiOf,PRINT_KEY,type Print,type Include} from './print_presets.js';
import {TERMS} from './terms.js';
import {renderSchedulePrint,type PrintData} from './schedule_print.js';
import {elapsed,observeSize} from './loading.js';
import {HOUR_BAR_DAYS,LAYOUTS,axesFit,axisName,buildLayout,changeLayout,chosenFields,csvForm,fieldName,fieldsOf,flagsOf,isPersonDim,isTimeAxis,layoutRows,layoutTitle,leftOut,sameLayout,sheetFacts,usefulFields,type FieldKey,type Layout,type LayoutModel} from './export_layout.js';
import {DRAFT,drain,drawLayout,evenColumns,headingWidth,htmlFile,lettersFit,longCodes,markWords,masthead,onlyShown,runningHead,settleBars,standing,usedCss,webPage} from './export_render.js';
import {filteredWords,type LeftOut} from './export_filtered.js';
import {csvText} from './export_data.js';
export {publishedExportSource,awayMap,csvText,csvCell} from './export_data.js';

export interface ExportSource{
  /** The view's name ("Week", or a saved view's name), the period on screen and the department. */
  title:string;period:string;department:string;
  /** "Published", a published version, or the draft's name and stage; a draft is marked "Draft, not published". */
  status:string;draft:boolean;
  /** The draft's own name, and what its check is worth (export_render.ts checkWorth), or that published cover is not of today
   *  (PUBLICATION_CHECK): '' where it holds, or this reader sees no checks. */
  draft_name?:string;check?:string;
  /** Who exports, for "Printed by … on …". */
  by:string;
  /** The active filters as "Name: value", for Include › Active filters. */
  filters:string[];
  /** What the view leaves out, which every file says in one line whatever Include says (export_filtered.ts). */
  left?:LeftOut|null;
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
  /** The same sessions for Layout and the HTML file, whatever view drew them, and the layout that says what the view shows. */
  schedule?:PrintData;viewLayout?:Layout;
  /** The layout chosen instead of the view (print.layout): the pages draw it from `schedule`. */
  layout?:Layout;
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
  draw(o:{view_id:string|null;range:Print['range'];from?:string;to?:string;chunk:'week'|'month'|null;table:boolean;groups?:boolean;layout?:boolean;stop?:()=>boolean}):Promise<ExportSource[]>;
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
  /** A Month in the new look: everybody by name, or a line for each service; asked when a preview has drawn a Month. */
  month?:{shown:()=>boolean;options:[string,string][];value:()=>string;set:(key:string)=>void};
  /** Images for › Each group (roles with schedule.read_team only): the saved Schedule views a group can be (department
   *  ones first; `filtered` false holds everyone), whether a view draws People × Days (null: the one on screen), and
   *  whether this role reads leave. */
  groups?:{views:{id:string;name:string;filtered:boolean}[];people:(view_id:string|null)=>boolean;leave:boolean};
  /** Layout: offered when the host's sessions can be drawn another way. `people`: rows, columns and groups by rank,
   *  programme or tag; `coverage`: places filled and needed. Both as the Schedule offers them to this role. */
  layouts?:{people:boolean;coverage:boolean};
  /** Server-side schedule export (an .xlsx workbook and grouped CSV via POST /api/schedule/export). */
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
type ScheduleExportPublishedWithArchive=ScheduleExportPublished & {archived?:boolean};
export interface ServerExportShiftRef{
  id:string;
  /** Local date (YYYY-MM-DD) when the session starts, for intersecting Shown here with a chosen sub-range. */
  day?:string;
  /** Inclusive local end date (YYYY-MM-DD) of the session, for overnight overlap checks. */
  endDay?:string;
}
export interface ServerExportRota{
  source:ScheduleExportDraft|ScheduleExportPublishedWithArchive;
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
  includeFindings?:boolean;
}
export const CSV_ROWS:[CsvRows,string][]=[['list','As in the list'],['day','By day'],['person','By person'],['service','By service']];
export const WORKBOOK_SHEETS:[string,string][]=[
  ['Schedule','One row per person and duty, by day. Sort or filter it in Excel.'],
];
const GROUPING_LABELS:Record<ScheduleExportGrouping,string>={day:'By day',person:'By person',service:'By service'};
const shiftIsoDay=(day:string,delta:number)=>new Date(Date.parse(day+'T12:00:00Z')+delta*864e5).toISOString().slice(0,10);
/** True when the chosen format + CSV row grouping uses POST /api/schedule/export rather than client-side list export. */
export const isServerScheduleExport=(format:ExportFormat,csvRows:CsvRows):boolean=>format==='xlsx'||(format==='csv'&&csvRows!=='list');
/** Build the exact POST /api/schedule/export JSON body: omits `grouping` for .xlsx, preserves `sequence` on published
 *  sources, uses exclusive `range.end`, omits `shift_ids` for whole-rota / my-duties exports, and enforces staff scope. */
export function buildScheduleExportRequest(opts:ServerExportRequestOptions):ScheduleExportInput{
  if(opts.format==='csv'&&!opts.grouping)throw new Error('Choose a row grouping for CSV');
  const body:ScheduleExportInput={source:opts.rota.source,format:opts.format};
  if(opts.format==='csv'&&opts.grouping)body.grouping=opts.grouping;
  if(opts.includeFindings)body.include_findings=true;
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
/** The rota download's limit in words, with the ways forward; `sessions` when the choice is known to pass it. */
export const exportLimitWords=(sessions?:number)=>`${sessions?`${sessions.toLocaleString('en-GB')} sessions are more than this download holds`:'This download is too large'} (at most ${SCHEDULE_EXPORT_MAX_SHIFTS.toLocaleString('en-GB')} sessions or ${SCHEDULE_EXPORT_MAX_ROWS.toLocaleString('en-GB')} rows). Nothing was saved. Choose shorter dates, filter the Schedule first, or save the List layout as CSV, which holds every session on screen.`;
/** Map POST /api/schedule/export errors (403, 404, 409 STALE_REVISION, 422 EXPORT_LIMIT/EXPORT_RANGE, 429 RATE_LIMITED) to clear dialog messages. */
export function scheduleExportErrorMessage(error:unknown,nowMs=Date.now()):string{
  if(error instanceof ApiError){
    if(error.status===409||error.code==='STALE_REVISION')return 'The rota changed. Reload the schedule and try again.';
    if(error.code==='EXPORT_LIMIT')return exportLimitWords();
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
/** When a sheet was made, on the department's own clock like every other time on it, wherever its reader is. */
export const stamp=()=>departmentDateTime(new Date().toISOString());

/** What paper never shows, in every view (D-127 E2): fields, icon and text buttons, an empty state's icon, planner editing
 *  state (a lock, a selection box, a drag handle: DL-060), and what a view marks `data-export-skip`. Any other button is content drawn as a button and is kept as plain text. */
export const EXPORT_SKIP='input,select,textarea,.button,.icon-button,.empty-icon,.wk-lock,.wk-check-hit,[draggable=true],[data-export=skip],[data-export-skip]';
/** A copy of the view without controls, side panels, menus and live accents; every person in a busy cell shown.
 *  `prune` (default off, dev's export unchanged): the slice-0 paper rules below (E1/E2/E5/E7). */
export function cleanCopy(view:HTMLElement,s:Print,prune=false):HTMLElement{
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
  // Printed month bands keep the single top weekday header row and drop repeated weekday names inside each week band.
  copy.querySelectorAll('.wk-grid.mo').forEach(g=>{
    if(g.querySelector(':scope>.wk-head')&&g.querySelector(':scope>.mo-wk')){
      g.querySelectorAll(':scope>.mo-wk>.wk-day:not(.mo-out) .wk-day-top>strong').forEach(n=>n.remove());
    }
  });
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
    // A night is the dark shade of its own coverage: its sample is of one on this page.
    const night=clone.querySelector('.xl-night.lg-mark'),drawn=night&&pageBody.querySelector('.xl-night')?.className.match(/duty-\w+/)?.[0];if(drawn)night.className=`xl-bar xl-night ${drawn} lg-mark`;
    if(clone.querySelector('li[data-lg-entry]'))filtered.push(clone);
  }
  return filtered.length?el('div',{class:'export-key'},...filtered):null;
}

// ---- Pages ----
const PAGED='.wk-grid,.people-grid,.sd-tl,.sd-year,.wl-hours-body,.wl-year,.wl-month,table';
type Unit={owners:HTMLElement[];top:number;bottom:number;kind:'head'|'group'|'row'};
/** The view's rows as they are drawn: grids whose rows are boxes, `display:contents` rows or bare cells side by side
 *  (one row per line), and table rows. Column headers and group headers are told apart. */
function unitsOf(c:HTMLElement):Unit[]{
  const owners=c instanceof HTMLTableElement?[...c.rows]:[...c.children] as HTMLElement[],out:Unit[]=[];
  for(const o of owners){
    const leaves=getComputedStyle(o).display==='contents'?[...o.children]:[o];
    const rects=leaves.map(l=>l.getBoundingClientRect()).filter(r=>r.height>0);if(!rects.length)continue;
    const top=Math.min(...rects.map(r=>r.top)),bottom=Math.max(...rects.map(r=>r.bottom));
    const kind=o.matches('.wk-head,.pg-head,.wk-corner,.sd-axis,.wl-axis,.wl-month-head,thead>tr')?'head':o.matches('.mo-wk,.wk-group,.pg-group,.wl-cover-head,.xl-group')?'group':'row';
    const last=out.at(-1);
    if(last&&Math.abs(last.top-top)<1){last.owners.push(o);last.bottom=Math.max(last.bottom,bottom);}
    else out.push({owners:[o],top,bottom,kind});
  }
  return out;
}
/** A row's day cells as cut points (px from the row's top, as drawn): in each cell, what may move to a next page, top to
 *  bottom. A piece is a whole session, or, in a session taller than a page, one of its teams or people (inside the boxes
 *  that hold them: a Month day's service block, a session of several in a day), or, in a team taller than a page, its
 *  supervisor's line and each trainee. `ok`: a page may end after it (never after a supervisor alone, never inside a line
 *  of people side by side); `carry`: what a page starting at it draws again above it (the day's top edge and number, the
 *  box heads, the supervisor's line with " (continued)"); `end`: what a page ending at it draws below it (the bottom
 *  edges of the boxes it is in and of the day). `min`: the row's own head, which every page of the row repeats. */
export type Piece={top:number;bottom:number;ok:boolean;carry:number;end?:number};
export type Cut={min:number;cells:Piece[][]};
/** The next part of a row cut into `room`: in each cell, the pieces from `from` up to the last that ends in the room on a
 *  whole unit. Null when no cell has one that fits; `force` (an empty page) takes each cell's first whole unit anyway (a
 *  unit taller than a page; the summary counts it); `short` leaves each cell's last unit to a next part. */
export function sliceRow(r:Cut,from:number[],room:number,force:boolean,short=false):{to:number[];height:number}|null{
  let height=r.min,moved=false;
  const to=r.cells.map((ps,c)=>{
    const f=from[c];if(f>=ps.length)return f;
    const need=(j:number)=>ps[f].carry+ps[j].bottom+(ps[j].end??0)-ps[f].top;
    let j=-1;for(let k=f;k<ps.length-(short?1:0);k++)if(ps[k].ok&&need(k)<=room)j=k;
    if(j<0&&force){j=f;while(j<ps.length-1&&!ps[j].ok)j++;}
    if(j<0)return f;
    moved=true;height=Math.max(height,need(j));return j+1;});
  return moved?{to,height}:null;
}
type Plan={rows:number[];carry:number;first:boolean;postOnly?:boolean;parts?:Record<number,{from:number[];to:number[]}>};
type Measured={copy:HTMLElement;container:HTMLElement|null;units:Unit[];heads:number;pre:number;post:number;after:boolean;heights:number[];cuts:Record<number,Cut>;over:number;
  /** A table without its rows, for its pages (pageCopy). */shell?:HTMLElement;/** Its drawn width, when read already. */width?:number};
/** Rows to pages: the column header on each page (or the first), a group header never last on a page and repeated
 *  ("continued") above its rows on the next, a new page at each group when asked. A row no page holds whole under the
 *  headers it repeats (with `cuts`, found by measure) fills what is left of the page to its last whole unit and continues
 *  on the next pages, each day in its column. What follows the rows (`post`) stays on the page with the last rows, which
 *  move to a next page to keep it when both fit there; a page of its own only for what is drawn there (`after`) and fits
 *  under no row, so a page with no rows is never drawn empty. */
export function plan(m:{units:{kind:Unit['kind']}[];heights:number[];pre:number;post:number;after?:boolean;cuts?:Record<number,Cut>},budget:{first:number;next:number},repeat:boolean,breakAt:(i:number)=>boolean):Plan[]{
  const heads=m.units.findIndex(u=>u.kind!=='head'),nHead=heads<0?m.units.length:heads;
  const headH=m.heights.slice(0,nHead).reduce((a,b)=>a+b,0);
  const pages:Plan[]=[];let cur!:Plan,used=0,group=-1;
  const open=(first:boolean)=>{cur={rows:[],carry:-1,first};pages.push(cur);used=(first?m.pre:0)+(first||repeat?headH:0);};
  const carry=()=>{if(group>=0){cur.carry=group;used+=m.heights[group];}};
  const room=()=>(cur.first?budget.first:budget.next)-used;
  // What follows the last row, when the least of that row would fit with it on a next page; else moving the row gains nothing.
  // The least of a cut row is its last part: in each day, from after the last unit a page may end at.
  const leastOf=(r:Cut)=>Math.max(r.min,...r.cells.map(ps=>{const l=ps.length-1;let f=l;while(f>0&&!ps[f-1].ok)f--;return l<0?0:ps[f].carry+ps[l].bottom+(ps[l].end??0)-ps[f].top;}));
  // ...and its first part: in each day, up to the first unit a page may end at.
  const firstOf=(r:Cut)=>Math.max(r.min,...r.cells.map(ps=>{let l=0;while(l<ps.length-1&&!ps[l].ok)l++;return ps.length?ps[0].carry+ps[l].bottom+(ps[l].end??0)-ps[0].top:0;}));
  // A page with a row on it (a page of group headers alone is never ended).
  const rowsHere=()=>cur.rows.some(j=>m.units[j].kind!=='group');
  const tailOf=(i:number,least:number,g=group)=>i===m.units.length-1&&least+m.post<=budget.next-(repeat?headH:0)-(g>=0?m.heights[g]:0)?m.post:0;
  open(true);
  for(let i=nHead;i<m.units.length;i++){
    const u=m.units[i],h=m.heights[i],r=m.cuts?.[i];
    if(r){
      const tail=tailOf(i,leastOf(r));
      if(rowsHere()&&breakAt(i)){open(false);carry();}
      let from=r.cells.map(()=>0);
      const done=(to:number[])=>to.every((t,c)=>t>=r.cells[c].length);
      for(;;){
        // An empty page (or one of group headers alone) always takes a part; a header left alone moves with it.
        const fresh=cur.rows.every(j=>m.units[j].kind==='group');let s=sliceRow(r,from,room(),fresh);
        // The part that ends the view leaves room for what follows it, or stops a unit earlier (forced: it stays).
        if(s&&tail&&done(s.to)&&s.height+tail>room())s=sliceRow(r,from,room(),false,true)||(fresh?s:null);
        // Nothing moves here: the row opens the next page, with the group headers that would end this one alone.
        if(!s){const gs:number[]=[];while(m.units[cur.rows.at(-1)!]?.kind==='group')gs.unshift(cur.rows.pop()!);
          open(false);if(gs.length)gs.forEach(g=>{cur.rows.push(g);used+=m.heights[g];});else carry();
          continue;}
        cur.rows.push(i);(cur.parts??={})[i]={from,to:s.to};used+=s.height;
        if(done(s.to))break;
        from=s.to;open(false);carry();
      }
      continue;
    }
    // A group header keeps the headers under it and their first row (a cut row's first part; with what follows the row
    // when it is the last) on its page.
    let k=i+1,under=0;if(u.kind==='group')while(m.units[k]?.kind==='group')under+=m.heights[k++];
    const next=m.cuts?.[k],withNext=u.kind!=='group'||m.units[k]?.kind!=='row'?0:under+(next?firstOf(next):m.heights[k]+tailOf(k,m.heights[k],k-1));
    const tail=tailOf(i,h);
    if(rowsHere()&&(breakAt(i)||h+withNext+tail>room())){
      open(false);
      if(u.kind!=='group')carry();
    }
    cur.rows.push(i);used+=h;if(u.kind==='group')group=i;
  }
  if(m.after&&m.post>0&&used+m.post>(cur.first?budget.first:budget.next)&&cur.rows.length)pages.push({rows:[],carry:-1,first:false,postOnly:true});
  return pages;
}
/** A node's box as drawn; one with no box of its own (display: contents) is what it holds, text included. */
function rectOf(n:Element):DOMRect{
  if(getComputedStyle(n).display!=='contents')return n.getBoundingClientRect();
  const r=document.createRange();r.selectNodeContents(n);return r.getBoundingClientRect();
}
/** Lays a copy out at the body's width and zoom (off screen, as print lays it out) and measures its rows as drawn on
 *  the paper: zoomed text wraps and rounds differently, so a height measured unzoomed times the zoom is not what is drawn. */
function cutOf(u:Unit,room:number,zoom:number):Cut|null{
  const cells=u.owners.flatMap(o=>[...o.querySelectorAll<HTMLElement>(':scope>:is(.wk-cell,.xl-cell)')]);if(!cells.length)return null;
  const box=rectOf,y=(v:number)=>v-u.top,fits=(h:number,carry:number)=>carry+h<=room;
  // The row's head as tall as what it holds (a grid item stretches to its row), to its padding and bottom edge.
  const own=(n:HTMLElement)=>{const r=document.createRange(),cs=getComputedStyle(n);r.selectNodeContents(n);
    return Math.max(0,r.getBoundingClientRect().bottom-box(n).top+(parseFloat(cs.paddingBottom)+parseFloat(cs.borderBottomWidth))*zoom);};
  // A row's later parts mark its head and a cut team's supervisor " (continued)" (pageCopy): measured with it, as it wraps.
  const cont=(n:HTMLElement,put:(t:Node)=>void,size=(k:HTMLElement)=>box(k).height)=>{const t=el('span',{class:'export-cont'},' (continued)');put(t);const h=size(n);t.remove();return h;};
  const head=u.owners.map(o=>o.querySelector<HTMLElement>(':scope>:is(.wk-rowhead,.xl-head)')).find(Boolean);
  const min=head?Math.max(own(head),cont(head,t=>(head.querySelector('.clamp-2')||head).append(t),own)):0;
  // A box's drawn children, and those that lead it before the first that holds a session (a Month day's number, a
  // service's name, a session's time): drawn again above each part of the box, and with nothing of it, not at all.
  const holds=(n:Element)=>n.matches('[data-shift]')||!!n.querySelector('[data-shift]');
  const drawn=(n:HTMLElement)=>([...n.children] as HTMLElement[]).filter(k=>!k.matches('.export-break')&&box(k).height);
  const leads=(ks:HTMLElement[])=>{const j=ks.findIndex(holds);return j>0?ks.slice(0,j):[];};
  const cut:Cut={min,cells:cells.map((cell,c)=>{
    cell.dataset.xcell=String(c);
    const out:Piece[]=[],add=(els:HTMLElement[],top:number,bottom:number,ok=true,carry=0,end=0)=>{els.forEach(n=>n.dataset.xp=String(out.length));out.push({top:y(top),bottom:y(bottom),ok,carry,end});};
    const kids=drawn(cell),lead=leads(kids);lead.forEach(n=>n.dataset.xhead='');
    // Above each part, the day's top edge and padding and its leading heads, as drawn (zoomed); below, its padding and
    // bottom edge (computed styles are not zoomed).
    const cs=getComputedStyle(cell),base=kids.length?box(kids[lead.length]).top-box(cell).top:0;
    const foot=(parseFloat(cs.paddingBottom)+parseFloat(cs.borderBottomWidth))*zoom;
    // The cell's sessions in order: a session is its people, teams and open places (cleanCopy's breaks between them).
    const sessions:HTMLElement[][]=[];let last='';
    for(const n of kids.slice(lead.length)){
      const id=n.dataset.shift||n.querySelector<HTMLElement>('[data-shift]')?.dataset.shift||last;
      if(!sessions.length||id!==last)sessions.push([]);sessions.at(-1)!.push(n);last=id;}
    // A box taller than a page in parts: a team, its supervisor's line then each trainee (the line repeats above the
    // rest); a box of sessions, what it holds, under its leading heads. Each part closes the boxes it is in (`end`).
    const split=(n:HTMLElement,carry:number,end:number)=>{
      const b=box(n),sup=n.querySelector<HTMLElement>(':scope.team-box>.tm-sup'),team=[...n.querySelectorAll<HTMLElement>(':scope.team-box>.tm-kids>.tm-row')];
      if(fits(b.height+end,carry)){add([n],b.top,b.bottom,true,carry,end);return;}
      if(sup&&team.length){n.dataset.xbox='';const close=end+b.bottom-box(team[team.length-1]).bottom,name=sup.querySelector('.pchip-name');
        const grown=cont(sup,t=>name?name.after(t):sup.append(t))-box(sup).height;
        add([sup],b.top,box(sup).bottom,false,carry,close);
        team.forEach(k=>add([k],box(k).top,box(k).bottom,true,carry+box(team[0]).top-b.top+grown,close));return;}
      const ks=drawn(n),heads=leads(ks),parts=ks.slice(heads.length);
      if(!parts.some(holds)){add([n],b.top,b.bottom,true,carry,end);return;}
      n.dataset.xbox='';heads.forEach(k=>k.dataset.xhead='');
      const under=carry+box(parts[0]).top-b.top,close=end+b.bottom-box(parts[parts.length-1]).bottom;
      parts.forEach(k=>split(k,under,close));
    };
    for(const ss of sessions){
      const top=Math.min(...ss.map(n=>box(n).top)),bottom=Math.max(...ss.map(n=>box(n).bottom));
      if(fits(bottom-top+foot,base))add(ss,top,bottom,true,base,foot);else ss.forEach(n=>split(n,base,foot));
    }
    // A child drawn with no height, in the day or in a box cut into parts, goes with the piece before it (or the first),
    // never on every part of the row.
    const tie=(p:HTMLElement,near:number):number=>{for(const n of [...p.children] as HTMLElement[]){
      if(n.dataset.xp)near=Number(n.dataset.xp);else if(n.querySelector('[data-xp]'))near=tie(n,near);
      else if(!n.matches('.export-break,[data-xhead]')&&!box(n).height)n.dataset.xp=String(near);}
      return near;};
    if(out.length)tie(cell,0);
    // People side by side end a page only at the end of their line.
    for(let j=1;j<out.length;j++)out[j].bottom=Math.max(out[j].bottom,out[j-1].bottom);
    out.forEach((p,j)=>{if(out[j+1]&&out[j+1].top<p.bottom-.5)p.ok=false;});
    return out;})};
  // A row tall only by its own head has nothing to move: it stays whole.
  return cut.cells.some(ps=>ps.length)?cut:null;
}
function measure(copy:HTMLElement,width:number,host:HTMLElement,zoom=1,room=0,repeat=true,first=room):Measured{
  const body=el('div',{class:'export-body'},copy);body.style.setProperty('width',width+'px');body.style.setProperty('zoom',String(zoom));
  host.replaceChildren(el('section',{class:'export-page export-sheet'},body));settleBars(copy);
  const container=[...copy.querySelectorAll<HTMLElement>(PAGED)].filter(n=>!n.parentElement?.closest(PAGED)).sort((a,b)=>b.offsetHeight-a.offsetHeight)[0]||null;
  const top=copy.getBoundingClientRect().top,bottom=copy.getBoundingClientRect().bottom;
  if(!container)return {copy,container,units:[],heads:0,pre:bottom-top,post:0,after:false,heights:[],cuts:{},over:0};
  // Drawn after the rows (not only padding): from the rows' container up to the copy, a later sibling with a height, or
  // with drawn contents when it has no box of its own (display: contents).
  let after=false;for(let n:HTMLElement=container;n!==copy&&!after;n=n.parentElement!)for(let s=n.nextElementSibling;s&&!after;s=s.nextElementSibling)after=rectOf(s).height>0;
  const units=unitsOf(container);
  const heights=units.map((u,i)=>(units[i+1]?.top??u.bottom)-u.top);
  // A row no page holds whole is cut where it may continue: taller than a page (`room`) less the column header it repeats
  // under and its group's header, which a page starting with it draws above it. The first row, which no earlier page can
  // take, is cut when taller than what the first page (`first`) leaves under what comes before the rows, the column
  // header and the group headers above it.
  const heads=units.findIndex(u=>u.kind!=='head'),allH=heights.slice(0,heads<0?0:heads).reduce((a,b)=>a+b,0),headH=repeat?allH:0,cuts:Record<number,Cut>={};
  const pre=units.length?units[0].top-top:0;
  const cutting=cutter(units,heights,cuts,{room,first,pre,allH,headH,zoom});units.forEach((_,i)=>cutting.next(i));const over=cutting.over();
  // Every page keeps the same columns: the widths drawn for the whole view, fixed.
  if(container instanceof HTMLTableElement){container.querySelectorAll<HTMLElement>('thead th').forEach(th=>th.style.setProperty('width',th.getBoundingClientRect().width/zoom+'px'));container.classList.add('fixed-cols');}
  else{const cols=getComputedStyle(container).gridTemplateColumns;if(cols&&cols!=='none')container.style.setProperty('grid-template-columns',cols);}
  units.forEach((u,i)=>u.owners.forEach(o=>o.dataset.xi=String(i)));container.dataset.xc='';
  return {copy,container,units,heads:heads<0?units.length:heads,pre,post:units.length?bottom-units.at(-1)!.bottom:0,after,heights,cuts,over};
}
/** Finds, row by row while each is laid out, where a row no page holds whole may be cut. A row right under group headers
 *  opens a page with all of them (plan keeps them together); a later row, with the innermost carried. A row taller than a
 *  page with nothing to cut it at (`over`) is drawn past its page. */
function cutter(units:Unit[],heights:number[],cuts:Record<number,Cut>,o:{room:number;first:number;pre:number;allH:number;headH:number;zoom:number}){
  let group=-1,stack=0,lead=o.first-o.pre-o.allH,over=0;
  return {over:()=>over,next(i:number){if(!o.room)return;const u=units[i];
    if(u.kind==='group'){group=i;lead-=heights[i];stack+=heights[i];}if(u.kind!=='row')return;
    const page=o.room-o.headH-(stack||(group>=0?heights[group]:0)),fresh=Math.min(page,lead);lead=Infinity;stack=0;
    // A cut with one unit in all moves nothing to a next page: drawn whole, past its page.
    const c=heights[i]>fresh&&cutOf(u,fresh,o.zoom);if(c&&c.cells.flat().length>1)cuts[i]=c;else if(heights[i]>fresh)over++;}};
}
/** Rows laid out at once while a long table is measured. */
const BATCH=80;
/** `measure` for a chosen layout's table, a batch of rows at a time once its columns are fixed (their widths do not depend
 *  on which rows are in it then), so no one step grows with the department. `widths`: known from the trial, in its order. */
function* measureTable(copy:HTMLElement,width:number,host:HTMLElement,zoom:number,room:number,repeat:boolean,first:number,widths?:number[]):Generator<void,Measured>{
  const table=copy.querySelector('table')!,list=table.tBodies[0],rows=[...list.rows];
  const fix=(ws:number[])=>{[...table.tHead!.rows[0].cells].forEach((h,i)=>h.style.setProperty('width',ws[i]+'px'));table.classList.add('fixed-cols');};
  if(rows.length<=BATCH){if(widths)fix(widths);return measure(copy,width,host,zoom,room,repeat,first);}
  if(widths||table.classList.contains('xl-bars'))list.replaceChildren();
  const body=el('div',{class:'export-body'},copy);body.style.setProperty('width',width+'px');body.style.setProperty('zoom',String(zoom));
  host.replaceChildren(el('section',{class:'export-page export-sheet'},body));
  fix(widths||[...table.tHead!.rows[0].cells].map(h=>h.getBoundingClientRect().width/zoom));list.replaceChildren();yield;
  const units:Unit[]=[],heights:number[]=[],cuts:Record<number,Cut>={},box=()=>copy.getBoundingClientRect();
  const h=table.tHead!.rows[0].getBoundingClientRect(),pre=h.top-box().top,allH=h.height;
  units.push({owners:[table.tHead!.rows[0]],top:h.top,bottom:h.bottom,kind:'head'});heights.push(allH);
  const cutting=cutter(units,heights,cuts,{room,first,pre,allH,headH:repeat?allH:0,zoom});cutting.next(0);
  let post=0;
  for(let at=0;at<rows.length;at+=BATCH){
    const part=rows.slice(at,at+BATCH);list.replaceChildren(...part);settleBars(list);
    const from=units.length;for(const r of part){const b=r.getBoundingClientRect();units.push({owners:[r],top:b.top,bottom:b.bottom,kind:r.matches('.xl-group')?'group':'row'});heights.push(b.height);}
    for(let i=from;i<units.length;i++)cutting.next(i);
    post=box().bottom-units.at(-1)!.bottom;yield;
  }
  list.replaceChildren(...rows);units.forEach((u,i)=>u.owners.forEach(o=>o.dataset.xi=String(i)));table.dataset.xc='';
  return {copy,container:table,units,heads:1,pre,post,after:!!table.nextElementSibling,heights,cuts,over:cutting.over(),width:Math.max(table.offsetWidth,copy.scrollWidth)};
}
/** One page's copy: the rows it holds, what comes before the rows on the first page, what comes after on the last. */
function pageCopy(m:Measured,p:Plan,last:boolean,repeat:boolean):HTMLElement{
  const heads=p.first||repeat?m.units.slice(0,m.heads).map((_,i)=>i):[];
  const keep=new Set<number>([...heads,...(p.carry>=0?[p.carry]:[]),...p.rows]);
  // Only this page's rows are copied: a long table on many pages is never copied whole, or searched, for each.
  const pick=(n:Node,rows:ReadonlySet<number>):Node|null=>{
    if(!(n instanceof HTMLElement)||n!==m.container&&!n.contains(m.container)&&!m.container?.contains(n)||n.dataset.xi&&rows.has(Number(n.dataset.xi)))return n.cloneNode(true);
    if(n.dataset.xi)return null;
    const own=n.cloneNode(false);for(const k of n.childNodes){const x=pick(k,rows);if(x)own.appendChild(x);}return own;};
  let copy:HTMLElement;const table=m.container;
  if(table instanceof HTMLTableElement){
    copy=(m.shell??=pick(m.copy,new Set()) as HTMLElement).cloneNode(true) as HTMLElement;
    const into=(copy.matches('[data-xc]')?copy:copy.querySelector('[data-xc]')!).children,at=new Map([...table.children].map((n,i)=>[n as Element,into[i]]));
    for(const i of [...keep].sort((a,b)=>a-b))for(const o of m.units[i].owners)at.get(o.parentElement!)!.append(o.cloneNode(true));
  }else copy=pick(m.copy,keep) as HTMLElement;
  const c=copy.matches('[data-xc]')?copy:copy.querySelector<HTMLElement>('[data-xc]');
  if(!c)return copy;
  if(p.carry>=0)c.querySelector(`[data-xi="${p.carry}"]`)?.classList.add('export-continued');
  // A row's part on this page: each day keeps the pieces from..to. A box cut into parts (innermost first) goes with
  // nothing of it here, else keeps its heads, and a team its supervisor's line above its trainees; a day with nothing
  // here draws no heads.
  for(const [i,{from,to}] of Object.entries(p.parts||{}))c.querySelectorAll<HTMLElement>(`[data-xi="${i}"]`).forEach(o=>{
    o.querySelectorAll<HTMLElement>(':scope>[data-xcell]').forEach(cell=>{const k=Number(cell.dataset.xcell),out=(n:HTMLElement)=>Number(n.dataset.xp)<from[k]||Number(n.dataset.xp)>=to[k];
      [...cell.querySelectorAll<HTMLElement>('[data-xbox]')].reverse().forEach(b=>{if([...b.querySelectorAll<HTMLElement>('[data-xp]')].every(out))b.remove();});
      cell.querySelectorAll<HTMLElement>('[data-xp]').forEach(n=>{if(!out(n))return;
        if(!n.matches('.tm-sup')){n.remove();return;}
        const name=n.querySelector('.pchip-name'),t=el('span',{class:'export-cont'},' (continued)');if(name)name.after(t);else n.append(t);});
      if(!cell.querySelector('[data-xp]'))cell.querySelectorAll(':scope>[data-xhead]').forEach(n=>n.remove());
      cell.querySelectorAll(':scope>.export-break').forEach(n=>{if(!n.previousElementSibling||n.previousElementSibling.matches('.export-break,[data-xhead]'))n.remove();});});
    if(from.some(f=>f>0)){const h=o.querySelector(':scope>:is(.wk-rowhead,.xl-head)');(h?.querySelector('.clamp-2')||h)?.append(' (continued)');}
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
/** Runs steps (export_render.ts `drain`) a frame's worth at a time; null once `stop` says so. */
export async function inSteps<T>(steps:Generator<void,T>,stop:()=>boolean=()=>false):Promise<T|null>{
  const step=timeSlicer(FRAME_BUDGET_MS,stop);for(;;){const n=steps.next();if(n.done)return n.value;if(!await step())return null;}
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
function zoomOf(copy:HTMLElement,s:Print,box:ReturnType<typeof pageBox>,host:HTMLElement,room:number,floor:number,
  drawn:(zoom:number)=>HTMLElement):{zoom:number;hitFloor:boolean}{
  if(s.scale==='custom')return {zoom:s.scale_percent!/100,hitFloor:false};
  const t=TEXT[s.text_size];
  if(s.scale==='actual')return {zoom:t,hitFloor:false};
  // Each layout is of a fresh copy: measuring fixes a copy's columns at that width.
  // Zoomed text and borders round differently from zoom=1, so Fit width settles at the actual drawn zoom.
  const fitW=(from:number)=>fitZoom(from,box.width,k=>drawn(k).scrollWidth*k,6);
  const start=s.scale==='fit_page'?Math.max(t,floor):t;
  const z=fitW(start);
  if(s.scale!=='fit_page')return {zoom:z,hitFloor:false};
  if(room<=0)return {zoom:floor,hitFloor:true};
  const h=fitZoom(z,room,k=>drawn(k).getBoundingClientRect().height);
  const raw=h<z?fitW(h):h;
  if(raw<floor-1e-6)return {zoom:floor,hitFloor:true};
  return {zoom:Math.max(floor,raw),hitFloor:false};
}
/** Summary notes for pages wider or taller than the paper, or split by the readability floor: `tall` rows cut to continue
 *  on a next page, `over` rows taller than a page that are not cut (no whole unit to move). */
export function exportNotes(s:Pick<Print,'scale'|'orientation'>&{paper?:Paper},clipped:boolean,tall:number,floorPages=0,over=0):string{
  const wide=!clipped?'':s.scale==='fit_width'||s.scale==='fit_page'
    ?(s.orientation==='portrait'?' · wider than the page: choose Landscape or wider paper':' · wider than the page: choose wider paper')
    :' · wider than the page: choose Fit width';
  const floor=floorPages>1?` · Doesn't fit on one page at a readable size: ${floorPages} pages${s.paper&&s.paper!=='a3'?' · Try A3 paper.':''}`:'';
  return wide+floor+(tall?` · ${tall} ${tall===1?'row continues':'rows continue'} on the next page`:'')+(over?` · ${over} ${over===1?'row is':'rows are'} taller than a page`:'');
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
  /** Told once page 1 is laid out: the document, which the others join when all are laid out. Only then do pages say
   *  their number and how many they are. */
  first?:(doc:HTMLElement)=>void;
}
export interface PagesResult{
  doc:HTMLElement;
  count:number;
  clipped:boolean;
  tall:number;
  over:number;
  floorLimited:boolean;
  owners:number[];
}
/** Rows cut over pages, each once: a row with a part on more than one page (column and group headers, and rows drawn
 *  whole, are never parts). */
export function continuedRows(plans:{parts?:Record<number,unknown>}[]):number{
  const seen=new Map<string,number>();
  for(const p of plans)for(const i of Object.keys(p.parts||{}))seen.set(i,(seen.get(i)||0)+1);
  return [...seen.values()].filter(n=>n>1).length;
}
interface PreparedSlice{
  src:ExportSource;
  owner:number;
  copy:HTMLElement;
  legends:HTMLElement[];
  dropDutyTypes:boolean;
  period:string;
  subtitle:string|null;
  /** The zoom its width is known to fit at, and its columns' widths then (a chosen layout, tried already). */zoom?:number;widths?:number[];/** What its headings need, when its columns are one width where that fits. */heading?:number;
  /** "Part 1 of 2", and what is on the sheet (its first part). */part?:string;facts?:string;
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
/** A layout's model, built once for what is drawn and what the summary says of it. */
const models=new WeakMap<PrintData,{key:string;model:LayoutModel}>();
function modelOf(data:PrintData,layout:Layout,include:readonly string[]):LayoutModel{
  const status=include.includes('status'),key=JSON.stringify([layout,status]),had=models.get(data);if(had?.key===key)return had.model;
  const model=buildLayout(data,layout,status);models.set(data,{key,model});return model;
}
/** A chosen layout as pages: whole when its columns fit the paper at a readable size, else in parts of whole columns (days
 *  by week), each with its rows, so nothing is shrunk past reading or cut at the edge. Every session is on one of them. */
/** A sheet's dates in words, always with the year: the period on screen when it says one, else its first and last day. */
const sheetPeriod=(src:ExportSource)=>{const d=src.days?.asked;return /\d{4}/.test(src.period)||!d?.length?src.period:datesLabel(d[0],d.at(-1)!);};
function* layoutSlices(src:ExportSource,owner:number,s:Print,box:ReturnType<typeof pageBox>,host:HTMLElement,floor:number,defaultWeekStart:number):Generator<void,PreparedSlice[]>{
  if(!src.schedule)throw new Error('These days could not be read for this layout. Choose As on screen, or try again.');
  const model=modelOf(src.schedule,src.layout!,s.include),keyed=s.include.includes('key'),facts=sheetFacts(model),when=sheetPeriod(src);yield;
  let codes=false;
  const slice=function*(only:string[]|undefined,period:string,subtitle:string|null,zoom?:number){const b=yield* drawLayout(model,only,{key:!keyed,title:!s.include.includes('title'),codes});
    return {drawn:b.drawn,at:{src,owner,copy:b.root,legends:keyed?[b.legend]:[],dropDutyTypes:false,period,subtitle,zoom} as PreparedSlice};};
  // The size it is meant for, and the least it may shrink to before it takes more pages instead.
  const base=s.scale==='custom'?s.scale_percent!/100:TEXT[s.text_size],keys=model.columns.map(c=>c.key),shrinks=s.scale==='fit_width'||s.scale==='fit_page',least=shrinks?Math.min(floor,base):base;
  let whole=yield* slice(undefined,when,null);yield;
  if(longCodes(model)){const probe=el('div',{class:'export-body'},whole.at.copy.cloneNode(true));probe.style.setProperty('width',box.width/base+'px');probe.style.setProperty('zoom',String(base));
    host.replaceChildren(el('section',{class:'export-page export-sheet'},probe));codes=!lettersFit(probe);yield;if(codes)whole=yield* slice(undefined,when,null);}
  whole.at.facts=facts;yield;
  // One layout tells every width: its columns are as narrow as their words allow once it is wider than the page. Bars have
  // days of one width, so their heading alone says it.
  const copy=whole.at.copy,trial=copy.cloneNode(model.layout.kind!=='bars') as HTMLElement;
  if(model.layout.kind==='bars'){const t=copy.querySelector('table')!,own=t.cloneNode(false) as HTMLElement;own.append(t.tHead!.cloneNode(true));trial.append(own);}
  const body=el('div',{class:'export-body'},trial);body.style.setProperty('width',box.width/base+'px');body.style.setProperty('zoom',String(base));
  host.replaceChildren(el('section',{class:'export-page export-sheet'},body));
  const table=trial.querySelector('table')!,even=model.layout.kind==='grid',sized=(w:number)=>s.scale==='fit_width'?w<=box.width+1?base:base*box.width/w*.995:undefined;
  const heads=()=>[...table.tHead!.rows[0].cells].map(h=>({w:h.getBoundingClientRect().width,col:h.matches('.xl-col:not(.xl-total,.xl-tail)')}));
  const heading=even?headingWidth(table,body):0;if(even)evenColumns(table,box.width/base,heading);
  let need=trial.scrollWidth*base;
  if(even&&need>box.width+1){for(const h of table.tHead!.rows[0].cells)h.style.removeProperty('width');yield;need=trial.scrollWidth*base;}
  const tried=heads();
  if(need<=box.width+1)return [{...whole.at,zoom:sized(need),widths:tried.map(h=>h.w/base),heading:even?heading:undefined}];
  if(need*least/base<=box.width||model.layout.kind==='list'||keys.length<2)return [{...whole.at,zoom:sized(need)}];
  const widths=tried.filter(h=>h.col).map(h=>h.w),beside=tried.filter(h=>!h.col).reduce((a,h)=>a+h.w,0),room=box.width*base/least-beside,widest=Math.max(1,...widths);
  let parts:string[][];
  if(model.layout.columns==='day')parts=dayRanges(keys,Math.max(1,Math.floor(room/widest)),src.weekStart??defaultWeekStart);
  else{parts=[[]];let used=0;keys.forEach((k,i)=>{if(used&&used+widths[i]>room){parts.push([]);used=0;}parts.at(-1)!.push(k);used+=widths[i];});}
  if(parts.length<2)return [{...whole.at,zoom:sized(need)}];
  const names=new Map(model.columns.map(c=>[c.key,c.label])),drawn=new Set<string>(),out:PreparedSlice[]=[];
  for(const [i,p] of parts.entries()){const day=model.layout.columns==='day',period=day?datesLabel(p[0],p.at(-1)!):when;
    const b=yield* slice(p,period,null,sized(beside+p.reduce((a,k)=>a+widths[keys.indexOf(k)],0)));
    b.at.part=`${day?'':`${p.length>1?`${names.get(p[0])} – ${names.get(p.at(-1)!)}`:names.get(p[0])} · `}Part ${i+1} of ${parts.length}`;if(!i)b.at.facts=facts;
    b.drawn.forEach(id=>drawn.add(id));out.push({...b.at,heading:even?heading:undefined});yield;}
  if(drawn.size!==model.drawn)throw new Error(`Export completeness mismatch: ${drawn.size} of ${model.drawn} sessions drawn on its pages.`);
  return out;
}
/** Detect a day-column schedule and expand it into week-aware horizontal slices when Fit on one page exceeds `box.width` at `floor`. */
function* prepareSlices(src:ExportSource,owner:number,s:Print,box:ReturnType<typeof pageBox>,host:HTMLElement,floor:number,defaultWeekStart:number):Generator<void,PreparedSlice[]>{
  const incKey=s.include.includes('key');
  if(src.layout)return yield* layoutSlices(src,owner,s,box,host,floor,defaultWeekStart);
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
  if(s.scale!=='fit_page')return [single];
  const zTest=floor;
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
    const subtitle=`${s.include.includes('period')?period+' · ':''}Part ${idx+1} of ${ranges.length}`;
    if(kind==='data'){
      const built=renderSchedulePrint({...src.data!,days:subDays});
      return {src,owner,copy:built.root,legends:incKey?[built.legend]:[],dropDutyTypes:built.dropDutyTypes,period,subtitle};
    }
    const keep=new Set(subDays.map(d=>indexByDay.get(d)!).filter(i=>i!==undefined));
    return {src,owner,copy:sliceDayGrid(copy,kind,keep),legends,dropDutyTypes,period,subtitle};
  });
}

/** Where pages are laid out unseen. A chosen layout, drawn by `.xl-*` and `.export-*` rules alone, has a style scope of its
 *  `own` (the app's rules, in a shadow root): in the page itself the browser works out every element on screen again at each
 *  step, because of the app's `:has()` rules. A copy of the screen stays in the page, whose rules it needs. */
let scope:CSSStyleSheet|null=null;
function offscreen(cls:string,own:boolean):{host:HTMLElement;done:()=>void}{
  if(!own){const host=el('div',{class:'export-offscreen '+cls,'aria-hidden':'true'});document.body.append(host);return {host,done:()=>host.remove()};}
  if(!scope){scope=new CSSStyleSheet();
    scope.replaceSync([...document.styleSheets].map(x=>{try{return [...x.cssRules].filter(r=>!(r instanceof CSSFontFaceRule||r instanceof CSSImportRule)).map(r=>r.cssText).join('\n');}catch{return '';}}).join('\n'));}
  const outer=el('div',{class:'export-offscreen','aria-hidden':'true'}),host=el('div',{class:cls}),root=outer.attachShadow({mode:'open'});
  root.adoptedStyleSheets=[scope];root.append(host);document.body.append(outer);
  return {host,done:()=>outer.remove()};
}
/** Each page's number at its foot, and on a picture, which is passed on alone, at its top too: that there is more. */
function numberPages(sheets:{page:HTMLElement;right:HTMLElement}[],s:Print){const n=sheets.length;
  sheets.forEach(({page,right},i)=>{if(s.include.includes('page_numbers'))right.append(el('span',{class:'export-page-num'},`Page ${i+1} of ${n}`));
    if(s.format==='png'&&n>1)page.append(el('p',{class:'export-alone'},`Page ${i+1} of ${n}${i<n-1?' · more on the next page':''}`));});}
function* layoutSlice(slice:PreparedSlice,sliceCount:number,s:Print,box:ReturnType<typeof pageBox>,host:HTMLElement,printed:string,floor:number,put:(page:HTMLElement)=>void,
  sheets:{page:HTMLElement;foot:HTMLElement;right:HTMLElement}[],owners:number[]):Generator<void,{clipped:boolean;tall:number;over:number;floorLimited:boolean}>{
  const {src,copy,legends,dropDutyTypes,period,subtitle}=slice;
  const inc=(k:Print['include'][number])=>s.include.includes(k);
  const warning=src.leavePartial?TERMS.leaveIncomplete:'';
  const makeFooter=(keyEl:HTMLElement|null,meta:string,pageNum=''):{foot:HTMLElement;right:HTMLElement}=>{
    const right=el('div',{class:'export-foot-right'},warning?el('strong',{},warning):'',meta?el('span',{class:'export-foot-meta'},meta):'',pageNum?el('span',{class:'export-page-num'},pageNum):'');
    return {foot:el('footer',{class:'export-foot'},keyEl||'',right),right};
  };
  const isSplit=!!subtitle,filtered=filteredWords([src],inc('filters'));
  const head=src.layout?masthead({title:inc('title')?src.title:'',department:inc('title')?src.department:'',period:inc('period')?period:'',part:slice.part,facts:inc('period')?slice.facts:'',
    status:src.draft?DRAFT:inc('status')?src.status:'',draft:src.draft,of:draftOf(src,s),filters:filtered?[filtered]:[]},true):isSplit||inc('title')||inc('period')||inc('status')||filtered||src.draft||src.check?el('header',{class:'export-head'},
    el('div',{class:'export-head-main'},inc('title')?el('strong',{class:'export-title'},src.title):'',
      el('span',{},[inc('title')?src.department:'',!isSplit&&inc('period')?period:''].filter(Boolean).join(' · ')),el('span',{class:'grow'}),
      standing(src.draft,inc('status')?src.status:'',draftOf(src,s))||''),
    isSplit?el('div',{class:'export-subtitle'},subtitle):'',
    filtered?el('div',{class:'export-filters'},'Filtered: '+filtered):''):null;
  const sign=inc('signature')?el('div',{class:'export-sign'},...['Checked by','Signature','Date'].map(t=>el('span',{},t))):null;
  const shown=legends.filter(n=>!n.hidden&&n.querySelector('li[data-lg-entry]'));
  const sampleKey=inc('key')&&shown.length?pageKey(shown,copy,dropDutyTypes):null;
  // Every later page says at its top what it is, when, what is left out, and that it is a draft: one of them may be all that is hung up.
  const named=[inc('title')?src.title:'',inc('period')?subtitle||period:''].filter(Boolean);
  const run=runningHead(named.length?[...named,src.layout&&slice.part||'']:[],src.draft,false,draftOf(src,s),filtered);
  const sampleMeta=inc('printed_by')?`Printed ${printed} by ${src.by}`:'';
  const sampleFoot=makeFooter(sampleKey,sampleMeta,inc('page_numbers')?'Page 99 of 99':'').foot;
  host.replaceChildren(el('section',{class:'export-page export-sheet'},head||'',sign||'',sampleFoot));
  const page0=host.firstElementChild as HTMLElement,footH=page0.querySelector('footer')!.getBoundingClientRect().height+6;
  const headH=head?head.getBoundingClientRect().height+10:0,signH=sign?sign.getBoundingClientRect().height+16:0;
  const rows=box.height-footH-signH-4;  // a little slack for rounding between screen and print
  // The running head stands in the top margin (app.css .export-run), so it takes only the room that margin has not.
  let runH=0;if(run){const from=el('div'),at=el('div');host.replaceChildren(el('section',{class:'export-page export-sheet'},el('div',{},from,run.cloneNode(true),at)));
    runH=Math.max(0,at.getBoundingClientRect().top-from.getBoundingClientRect().top);}
  const later=rows-runH;
  // Heights in paper px (measured zoomed); scrollWidth is unzoomed (CSS Viewport: only client rects are scaled).
  const wide=(x:Measured,z:number)=>(x.width??x.copy.scrollWidth)*z>box.width+1;
  let z=slice.zoom||0,hitFloor=false,m:Measured|null=null;
  // A chosen layout: with even columns where they fit, else by its words.
  if(z)for(const even of slice.heading?[true,false]:[false]){
    const own=copy.cloneNode(true) as HTMLElement;if(even)evenColumns(own.querySelector('table')!,box.width/z,slice.heading!);yield;
    m=yield* measureTable(own,box.width/z,host,z,later,s.repeat_headers,rows-headH,slice.widths);yield;if(!wide(m,z))break;}
  if(!m||wide(m,z)){
    // The zoom it settles on was tried on a copy of its own as a rule: that is the one measured, not laid out again.
    let tried=0,last:Measured|null=null;const at=(k:number)=>measure(copy.cloneNode(true) as HTMLElement,box.width/k,host,k,later,s.repeat_headers,rows-headH);
    ({zoom:z,hitFloor}=zoomOf(copy,s,box,host,rows-headH,floor,k=>{last=at(tried=k);return last.copy;}));yield;m=last&&tried===z?last:at(z);}
  const clipped=wide(m,z);yield;
  let foot=footH;  // the footer the last plan left room for
  const plansOf=(m:Measured):Plan[]=>{
    const planned=(foot:number)=>m.container?plan(m,{first:rows+footH-foot-headH,next:later+footH-foot},s.repeat_headers,
    // Each group, or each week of a month (its week bands or calendar week rows; other views draw a week per chunk).
    i=>s.page_break==='group'?m.units[i].kind==='group':s.page_break==='week'&&m.units[i].owners.some(o=>o.matches('.mo-wk,.sp-mo-week,.wl-month>.wl-day'))):[{rows:[],carry:-1,first:true}];
    if(!(src.layout&&sampleKey))return planned(footH);
    // What each row marks, read once; a page's key is of its rows' marks (and its headings').
    // A row in parts marks what each part draws: its sessions' own marks from..to in each day, and the rest on every part.
    const stamps=(n:Element)=>(n.getAttribute('data-lg')||'').split(' ').filter(Boolean),marks=m.units.map((u,i)=>{const own=new Set<string>(),parts:{cell:number;at:number;keys:string[]}[]=[];
      for(const o of u.owners)for(const n of [o,...o.querySelectorAll('[data-lg]')]){const at=m.cuts[i]&&n.closest<HTMLElement>('[data-xp]'),keys=stamps(n);
        if(at)parts.push({cell:Number(at.closest<HTMLElement>('[data-xcell]')?.dataset.xcell),at:Number(at.dataset.xp),keys});else for(const k of keys)own.add(k);}
      return {own,parts};}),known=new Map<string,number>();
    const needs=(p:Plan)=>{const own=new Set<string>();for(const i of [...Array.from({length:m.heads},(_,i)=>i),...(p.carry>=0?[p.carry]:[]),...p.rows]){for(const k of marks[i].own)own.add(k);const cut=p.parts?.[i];
        for(const x of marks[i].parts)if(!cut||x.at>=cut.from[x.cell]&&x.at<cut.to[x.cell])for(const k of x.keys)own.add(k);}
      const id=[...own].sort().join(' '),had=known.get(id);if(had!==undefined)return had;
      host.replaceChildren(el('section',{class:'export-page export-sheet'},makeFooter(pageKey(shown,el('div',{},el('i',{'data-lg':id})),dropDutyTypes),sampleMeta,inc('page_numbers')?'Page 999 of 999':'').foot));
      const h=host.querySelector('footer')!.getBoundingClientRect().height+6;known.set(id,h);return h;};
    const fit=fitFooter(needs({rows:[],carry:-1,first:true}),footH,planned,needs);foot=fit.foot;return fit.pages;
  };
  let plans=plansOf(m);yield;
  // A sheet fills its page: words grow into the room a single page has left, and a page or two too many shrink to fit,
  // never under the department's readable size. Only a chosen layout that may be sized, whose rows are few enough to try.
  if(src.layout&&(s.scale==='fit_width'||s.scale==='fit_page')&&sliceCount===1&&m.units.length<=140&&plans.length<=12){
    const at=function*(k:number):Generator<void,Measured|null>{for(const even of slice.heading?[true,false]:[false]){
      const own=copy.cloneNode(true) as HTMLElement;if(even)evenColumns(own.querySelector('table')!,box.width/k,slice.heading!);yield;
      const x=yield* measureTable(own,box.width/k,host,k,later,s.repeat_headers,rows-headH);yield;if(!wide(x,k))return x;}
      return null;};
    const used=(x:Measured)=>x.heights.reduce((a,b)=>a+b,0)+x.pre+x.post,room=()=>rows+footH-foot-headH,least=Math.min(floor,z),from=z;
    const said=(x:Measured)=>x.copy.querySelectorAll('.xl-letter,.xl-beside').length;  // larger words never cost a bar its letters
    if(plans.length===1&&s.text_size!=='small'&&src.layout.kind!=='list'){
      for(let k=from*Math.min(1.45,room()/Math.max(1,used(m))),n=0;n<3&&k>from*1.04;k=from+(k-from)*.6,n++){const x=yield* at(k),p=x&&plansOf(x);if(x&&p!.length===1&&said(x)===said(m)){m=x;z=k;plans=p!;break;}}
    }else if(plans.length>1&&s.scale==='fit_width'&&s.text_size!=='large')for(const k of [from*.93,from*.86,least]){if(k<least||k>=z)continue;
      const x=yield* at(k),p=x&&plansOf(x);if(x&&p!.length<plans.length){m=x;z=k;plans=p!;if(p!.length===1)break;}}
    // A calendar or a table that nearly fills one page is drawn to its foot, so it reads as made for the paper.
    const table=m.container,free=room()-used(m);
    if(plans.length===1&&table&&src.layout.kind==='grid'&&src.layout.cells==='cards'&&free>4&&free<room()*.42)table.style.setProperty('height',`${(used(m)-m.pre-m.post+free-6)/z}px`);
    yield;
  }
  const tall=continuedRows(plans);
  for(const [i,p] of plans.entries()){
    yield;
    const last=i===plans.length-1,body=el('div',{class:'export-body'},m.container?pageCopy(m,p,last,s.repeat_headers):m.copy.cloneNode(true));
    body.style.setProperty('width',box.width/z+'px');body.style.setProperty('zoom',String(z));
    const keyEl=inc('key')&&shown.length?pageKey(shown,body,dropDutyTypes):null;
    const {foot:footer,right}=makeFooter(keyEl,sampleMeta);
    const page=el('section',{class:'export-page export-sheet'+(src.draft?' draft':'')},(i?run:head)?.cloneNode(true)||'',body,last&&sign?sign.cloneNode(true):'',footer);
    sheets.push({page,foot:footer,right});owners.push(slice.owner);put(page);
  }
  const floorLimited=s.scale==='fit_page'&&(sliceCount>1||(plans.length>1&&(hitFloor||s.page_break==='none')));
  return {clipped,tall,over:m.over,floorLimited};
}

/** Apply paper dimensions and margins so off-screen layout and printed sheets share identical box metrics. */
function setPageVars(node:HTMLElement,box:ReturnType<typeof pageBox>){
  node.style.setProperty('--pw',box.pw+'mm');
  node.style.setProperty('--ph',box.ph+'mm');
  node.style.setProperty('--pm',box.m+'mm');
}

/** The least footer that holds every page's own key: from `least` up, planned again while a page's key needs more, so a
 *  department of sixty duty types never leaves room on each page for the key of all sixty. `full` holds any page's. */
export function fitFooter<T>(least:number,full:number,planned:(foot:number)=>T[],needs:(page:T)=>number):{foot:number;pages:T[]}{
  let foot=Math.min(least,full);
  for(let n=0;n<8;n++){const pages=planned(foot),need=Math.max(0,...pages.map(needs));if(need<=foot+.5||foot>=full)return {foot,pages};foot=Math.min(full,need);}
  return {foot:full,pages:planned(full)};
}
/** The document: pages of every chunk, each a sheet with its title block (first page of a chunk), the rows,
 *  the signature line (last page) and the compact footer baseline sharing the per-page key with `Page N of M`. */
export function pagesOf(sources:ExportSource[],s:Print,opts?:PagesOptions):PagesResult{
  const box=pageBox(s),{host,done}=offscreen('export-png',sources.every(x=>!!x.layout));setPageVars(host,box);
  const printed=stamp(),inc=(k:Print['include'][number])=>s.include.includes(k),floor=floorOf(opts?.minScale),ws=opts?.weekStart??0;
  const doc=el('div',{class:'export-doc'+(s.colour==='greyscale'?' grey':'')});
  setPageVars(doc,box);
  const sheets:{page:HTMLElement;foot:HTMLElement;right:HTMLElement}[]=[],owners:number[]=[];
  let clipped=false,tall=0,over=0,floorLimited=false;
  try{
    sources.forEach((src,owner)=>{
      const slices=drain(prepareSlices(src,owner,s,box,host,floor,ws));
      for(const slice of slices){
        const r=drain(layoutSlice(slice,slices.length,s,box,host,printed,floor,page=>doc.append(page),sheets,owners));
        if(r.clipped)clipped=true;
        tall+=r.tall;over+=r.over;
        if(r.floorLimited)floorLimited=true;
      }
    });
  }finally{done();}
  numberPages(sheets,s);
  return {doc,count:sheets.length,clipped,tall,over,floorLimited,owners};
}

/** Cooperative async layout and pagination: yields in ~16 ms slices so Cancel/Escape and UI repaints remain responsive,
 *  returning null immediately when `opts.stop()` signals cancellation. */
export async function pagesOfAsync(sources:ExportSource[],s:Print,opts?:PagesOptions):Promise<PagesResult|null>{
  const stop=opts?.stop||(()=>false);
  if(stop())return null;
  const step=timeSlicer(FRAME_BUDGET_MS,stop);
  const steps=<T>(g:Generator<void,T>)=>inSteps(g,stop);
  const box=pageBox(s),{host,done}=offscreen('export-png',sources.every(x=>!!x.layout));setPageVars(host,box);
  const printed=stamp(),inc=(k:Print['include'][number])=>s.include.includes(k),floor=floorOf(opts?.minScale),ws=opts?.weekStart??0;
  const doc=el('div',{class:'export-doc'+(s.colour==='greyscale'?' grey':'')});
  setPageVars(doc,box);
  const sheets:{page:HTMLElement;foot:HTMLElement;right:HTMLElement}[]=[],owners:number[]=[];
  let clipped=false,tall=0,over=0,floorLimited=false;
  // Page 1 may be on screen already; the others join it together, so that the window is not drawn again for each.
  const rest=document.createDocumentFragment(),put=(page:HTMLElement)=>{if(doc.firstChild)rest.append(page);else{doc.append(page);opts?.first?.(doc);}};
  try{
    for(let owner=0;owner<sources.length;owner++){
      if(!await step())return null;
      const slices=await steps(prepareSlices(sources[owner],owner,s,box,host,floor,ws));if(!slices)return null;
      for(const slice of slices){
        if(!await step())return null;
        const r=await steps(layoutSlice(slice,slices.length,s,box,host,printed,floor,put,sheets,owners));if(!r)return null;
        if(r.clipped)clipped=true;
        tall+=r.tall;over+=r.over;
        if(r.floorLimited)floorLimited=true;
      }
    }
  }finally{done();}
  if(stop())return null;
  numberPages(sheets,s);doc.append(rest);
  return {doc,count:sheets.length,clipped,tall,over,floorLimited,owners};
}

// ---- Output ----
let printing:(()=>void)|null=null;
/** PDF: the pages alone, each on a sheet of the chosen paper (no browser margins), light theme, then the print window.
 *  `name`: what the PDF is called, which a browser takes from the tab. Without one (Rules) the pages are their host's own. */
function printPdf(doc:HTMLElement,s:Print,name=''){
  printing?.();  // an earlier export whose print window never reported back
  // A PDF keeps names meant for a screen reader: those of a view as on screen are not in it (a layout's are its fields').
  if(name)doc.querySelectorAll('.export-body').forEach(b=>{if(!b.querySelector('.xl-table'))onlyShown(b);});
  const root=document.documentElement,theme=root.getAttribute('data-theme'),box=pageBox(s);
  root.setAttribute('data-theme','light');
  // The page size of this print alone (CSP allows constructed sheets; an inline <style> would be refused).
  const page=new CSSStyleSheet();page.replaceSync(`@page{size:${box.pw}mm ${box.ph}mm;margin:0}`);
  document.adoptedStyleSheets=[...document.adoptedStyleSheets,page];
  const tab=document.title;if(name)document.title=name;
  const host=el('div',{id:'export-print'},doc);document.body.append(host);document.body.classList.add('exporting');
  const done=printing=()=>{printing=null;if(name&&document.title===name)document.title=tab;host.remove();document.body.classList.remove('exporting');document.adoptedStyleSheets=document.adoptedStyleSheets.filter(x=>x!==page);
    if(theme===null)root.removeAttribute('data-theme');else root.setAttribute('data-theme',theme);};
  window.addEventListener('afterprint',done,{once:true});
  try{window.print();}catch(error){done();throw error;}
}
/** PNG: one page (`index`) at `dpi`, its paper's size in pixels whatever the screen, drawn by the feedback capture's
 *  renderer (app styles, fonts inlined). Only that page's picture is held; a document of several pages is saved a page at
 *  a time (the PDF holds them all). A canvas the browser refuses, or a page it leaves blank, is said in words; nothing is
 *  scaled down silently. */
export async function pagePng(doc:HTMLElement,index:number,dpi:number,stop:()=>boolean=()=>false):Promise<Blob|null>{
  const page=doc.querySelectorAll<HTMLElement>(':scope>.export-page')[index],shell=doc.cloneNode(false) as HTMLElement;
  // That page alone is laid out: a document of a hundred pages costs a picture no more than one of two.
  if(page)shell.append(page.cloneNode(true));
  const host=el('div',{class:'export-offscreen export-png','aria-hidden':'true'},shell);document.body.append(host);
  try{
    if(!page)throw new Error('That page is not in the export any more. Choose the page again.');
    if(stop())return null;
    const {width,height}=shell.firstElementChild!.getBoundingClientRect();
    const sheet=await render({root:el('div',{class:'export-png'},shell.cloneNode(true)),width,height,theme:'light',rootStyle:'',rootClass:'',copied:0,masked:0,ms:0},dpi/96);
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
export interface BundleItem{view:string;group?:string;asked:string[];shown:string[];page:number;pages:number;draft:boolean;ext:'png'|'html'|'csv'}
/** The bundle's flat file list, numbered across the ZIP and zero-padded to the count so every file browser lists it in
 *  the dialog's order ("04 People · 7–13 Dec 2026 · page 4 of 15.png"), and its contents file (numbered 0, first), one
 *  row per file with every day asked for, shown or not. A title, dates or status left off the pages is in none of the names
 *  or rows; only a draft's own name always says so. */
export function bundleFiles(all:BundleItem[],include:readonly string[]=['title','period','status']):{names:string[];contentsName:string;contents:string}{
  const width=Math.max(2,String(all.length).length),titled=include.includes('title'),dated=include.includes('period');
  const items=all.map(it=>({...it,...(titled?{}:{view:'',group:''}),...(dated?{}:{asked:[],shown:[]})}));
  const names=items.map((it,i)=>fileName(`${String(i+1).padStart(width,'0')} ${[it.group,it.view,it.asked.length?dayRange(it.asked[0],it.asked.at(-1)!):'',titled||dated?'':'Schedule',
    it.ext==='png'?`page ${it.page} of ${it.pages}`:''].filter(Boolean).join(' · ')}${it.draft?' (draft, not published)':''}.${it.ext}`));
  const rows=items.map((it,i)=>{const on=new Set(it.shown),gone=it.asked.filter(d=>!on.has(d));
    return [names[i],it.view,it.group||'',it.asked[0]||'',it.asked.at(-1)||'',it.asked.filter(d=>on.has(d)).join(' '),gone.length?gone.join(' ')+' hidden by the view':'',
      String(it.page),String(it.pages),...(include.includes('status')?[it.draft?DRAFT:'Published']:[])];});
  return {names,contentsName:`${'0'.repeat(width)} Contents.csv`,
    contents:'﻿'+csvText([['File','View','Group','First day','Last day','Days shown','Days not shown','Page','Pages',...(include.includes('status')?['Status']:[])],...rows])};
}
/** The ZIP's name: the department and the first to the last day of every set, " (includes draft)" when one shows a draft. */
export function bundleName(department:string,items:BundleItem[],include:readonly string[]=['title','period']):string{
  const days=include.includes('period')?items.flatMap(i=>i.asked).sort():[];
  return fileName(`${[include.includes('title')?department:'',days.length?dayRange(days[0],days.at(-1)!):''].filter(Boolean).join(' · ')||'Schedule'}${items.some(i=>i.draft)?' (includes draft)':''}.zip`);
}

// ---- Each group: a saved Schedule view as a group of people, one set of images each ----
/** Who is in each group over a set's range (app.ts exportGroups); `everyone` is the active people and everyone on a published duty. */
export interface ExportGroups{everyone:Set<string>;of(view_id:string):{members:Set<string>;keeps(session_id:string,person_id:string):boolean}}
/** Everyone else's place among a set's groups (never a view id). */
const EVERYONE='everyone-else';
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
  return {...src,title:name,department:src.title,status:'Published',draft:false,filters:[],left:null,view:panel};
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

// ---- A chosen layout, and the HTML file ----
/** Sources that draw `layout` instead of the view, titled by it; several views in one download keep their own name too. */
export const withLayout=(srcs:ExportSource[],layout:Layout|null,several=false):ExportSource[]=>!layout?srcs
  :srcs.map(z=>({...z,layout,title:[layoutTitle(layout),several?z.title:''].filter(Boolean).join(' · ')}));
/** The CSV of a chosen layout: its own rows, columns and fields, and its status where that is on. A range drawn in several
 *  parts has one header. */
export function layoutCsv(srcs:ExportSource[],include:readonly string[]):string|null{
  const rows=srcs.flatMap((z,i)=>{const m=modelOf(z.schedule!,csvForm(z.layout!),include);return m.total?layoutRows(m,markWords).slice(i&&z.layout!.kind!=='grid'?1:0):[];});
  return rows.length?csvText(rows):null;
}
/** What a CSV leaves out. Machines read the file, so its rows and columns never depend on a filter: the window says it, and
 *  the file's name that something is. */
const leftOfData=(srcs:ExportSource[])=>srcs[0].layout?filteredWords(srcs,false,true):filteredWords(srcs.slice(0,1));
/** Bars settled at the web page's own width, which is the same on every screen (app.css .xl-web .xl-bars). */
function settleWeb(root:HTMLElement,s:Print):boolean{
  const {host,done}=offscreen(`export-sheet xl-web xl-text-${s.text_size}`,true);
  host.append(root);const fit=lettersFit(root);root.remove();done();return fit;
}
/** The HTML file's page: the chosen layout, else the table that says what the view shows; a view with no sessions of its
 *  own to lay out (Year) as it is drawn. */
function* webSteps(srcs:ExportSource[],s:Print):Generator<void,HTMLElement>{
  const inc=(k:Include)=>s.include.includes(k),z=srcs[0],days=srcs.flatMap(x=>x.days?.shown||[]);
  const parts:Parameters<typeof webPage>[1]=[];
  for(const x of srcs){const l=x.layout||x.viewLayout;
    if(x.schedule&&l){const m=modelOf(x.schedule,l,s.include);yield;const off={key:!inc('key'),title:!inc('title')};let b=yield* drawLayout(m,undefined,off);
      if(l.kind==='bars'){yield;if(!settleWeb(b.root,s)&&longCodes(m)){b=yield* drawLayout(m,undefined,{...off,codes:true});settleWeb(b.root,s);}yield;}
      parts.push({period:x.period,root:b.root,legend:!inc('key')?null:l.kind==='bars'?pageKey([b.legend],b.root):b.legend,draft:x.draft});continue;}
    const copy=cleanCopy(x.view,s,true),keys=[...copy.querySelectorAll<HTMLElement>('.view-legend')];keys.forEach(n=>n.remove());onlyShown(copy);
    parts.push({period:x.period,root:el('div',{class:'export-body'},copy),legend:pageKey(keys,copy),draft:x.draft});yield;}
  const only=srcs.length===1&&z.schedule&&(z.layout||z.viewLayout);
  return webPage({facts:inc('period')&&only?sheetFacts(modelOf(z.schedule!,only,s.include)):'',title:inc('title')?z.title:'',department:inc('title')?z.department:'',period:inc('period')?srcs.length>1&&days.length?datesLabel(days[0],days.at(-1)!):sheetPeriod(z):'',
    status:z.draft?DRAFT:inc('status')?z.status:'',draft:z.draft,of:draftOf(z,s),filters:[filteredWords(srcs.map(x=>({...x,layout:x.layout||x.schedule&&x.viewLayout})),inc('filters'))].filter(Boolean),printed:inc('printed_by')?`Saved ${stamp()} by ${z.by}`:'',
    warning:srcs.some(x=>x.leavePartial)&&!z.layout?TERMS.leaveIncomplete:undefined},inc('period')?parts:parts.map(p=>({...p,period:''})),{grey:s.colour==='greyscale',text:s.text_size,sign:inc('signature')});
}
/** Its name goes with *Status*; an old or missing check, and published cover that is not of today, is said whatever is
 *  off, as the draft's mark is. */
const draftOf=(src:ExportSource,s:Pick<Print,'include'>)=>src.draft?{name:s.include.includes('status')?src.draft_name:'',check:src.check}:src.check?{check:src.check}:null;
/** What a file is called, by its name and in its tab: the title and dates where the page shows them, and always a draft. */
export const fileTitle=(src:Pick<ExportSource,'title'|'period'|'draft'>,s:Pick<Print,'include'>,between=' ')=>
  ([s.include.includes('title')?src.title:'',s.include.includes('period')?src.period:''].filter(Boolean).join(between)||'Schedule')+(src.draft?' (draft, not published)':'');
/** The file itself: that page with the rules it needs, light and self-contained. */
export const htmlOf=async(srcs:ExportSource[],s:Print,stop:()=>boolean)=>{const page=await inSteps(webSteps(srcs,s),stop);return page&&htmlFile(fileTitle(srcs[0],s,' · '),page,usedCss(page));};

// ---- The dialog ----
/** A drawing that takes longer than this says how long it has been, with Cancel. */
const LONG_DRAW_MS=2000;
/** Choose dates' value in Range (dialog state, not a print setting) and Current view's in What. */
const DATES='dates',CURRENT='current';
/** The views and dates chosen, kept for the session beside the print settings (a preset keeps how pages look, not which
 *  views or dates); Choose dates sets Page break to Each week once a session. */
const noneChosen=()=>({views:[] as (string|null)[],dates:[] as [string,string][],datesOn:false,weekOnce:false}),chosen=noneChosen();
onSessionReset(()=>{Object.assign(chosen,noneChosen());});  // the next person on this page starts from their own defaults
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
  const L=paged?undefined:host.layouts;if(!L)s.layout=null;
  const serverMode=()=>!!serverCtx&&isServerScheduleExport(exportFormat,s.layout?'list':csvRows);
  let serverWhat:ServerExportWhat=serverCtx?.teamRead?'rota':'mine',serverRange:ServerExportRangeMode='rota';
  let serverIncludeFindings=false;
  const rotaLastDay=(r:ServerExportRota)=>lastIncludedDate(r.ends_on);
  let serverDates:[string,string]=serverCtx?.rota?[serverCtx.rota.starts_on,rotaLastDay(serverCtx.rota)]:[...host.days];
  let serverError='',serverFull=false,serverAbort:AbortController|null=null;
  // A built-in preset is a paper choice: it keeps the layout chosen, and never counts as changed for it.
  const builtIn=(b:{print:Print})=>paged?b.print:{...b.print,layout:s.layout};
  const presetPrint=()=>{const b=builtIns.find(b=>b.id===presetId);return b?builtIn(b):null;};
  const presetNow=()=>presetPrint()||normalise(presets.find(v=>v.id===presetId)?.definition.print);
  const presetName=()=>builtIns.find(b=>b.id===presetId)?.name||presets.find(v=>v.id===presetId)?.name||builtIns[0].name;
  // Sets: each view chosen in What (in the order picked) × each date range (Choose dates), else × the one Range.
  const viewOf=(id:string|null)=>host.views.find(v=>v.id===id);
  let views=paged?[]:chosen.views.filter(v=>v===null||viewOf(v)),dates=chosen.dates.length?chosen.dates.map(d=>[...d] as [string,string]):[[...host.days] as [string,string]],datesOn=!paged&&chosen.datesOn;
  if(views.length<2)views=[s.view_id];
  // Images for › Each group: a People × Days image of each saved view's group (the view × dates × group sets).
  const G=host.groups,groupable=()=>!!G&&!s.layout&&exportFormat==='png'&&views.every(id=>G.people(id)),grouped=()=>groupable()&&!!s.groups;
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
  const wantOf=(x:ExportSet,p:Print)=>{const table=p.format==='csv'&&!p.layout;
    return JSON.stringify([x.view_id,p.range,x.from,x.to,!table&&(p.page_break==='week'||p.page_break==='month')?p.page_break:null,table,x.group!==undefined,!!p.layout]);};
  let sets=setsNow(),at=0,failed='';
  // Each set as drawn: its images, its days (a range from the list is known only once drawn), its progress while saving.
  let info:{images?:number;days?:{asked:string[];shown:string[]};state?:'waiting'|'drawing'|'ready'|'failed'|'later';page?:string;error?:string}[]=[];
  showDialog('Print or export','',(body,close,_tryClose,onClose)=>{
    body.classList.add('export-dialog');if(paged)body.classList.add('paged');
    // A preset saved, deleted or brought back by Undo while the dialog is open shows in its menu.
    const saved=(e:Event)=>{if(String((e as CustomEvent).detail?.kind).startsWith('table_view.'))void reload().catch(()=>{});};
    if(!paged)window.addEventListener('rota-saved',saved);
    // The Schedule is put back once, as the dialog closes (by any way); a preview still drawing then is dropped.
    // Pages copied from a rota end with the visit that drew them; a host with pages of its own (Rules) has none.
    const visit=paged?undefined:rotaVisit(),ended=()=>{printing?.();close();};
    visit?.addEventListener('abort',ended,{once:true});
    onClose(()=>{closed=true;serial++;sources=[];visit?.removeEventListener('abort',ended);serverAbort?.abort();serverAbort=null;window.removeEventListener('rota-saved',saved);host.restore();});
    const stage=el('div',{class:'export-preview',role:'img','aria-label':'Preview of the pages'});
    // Over the preview while a long drawing runs: what it does, for how long, and Cancel.
    const waitBox=el('div',{class:'export-waiting'});waitBox.hidden=true;
    const waitSays=(...n:Node[])=>{waitBox.replaceChildren(...n);waitBox.hidden=!n.length;stage.classList.toggle('long',!!n.length);};
    // The studio: the sheets to choose from beside the preview, what to save it as at its foot. A phone keeps both in the
    // one column of settings, in the same order.
    const gallery=el('div',{class:'export-gallery'}),saveAs=el('div',{class:'export-save-as'});
    const serverAlert=el('div',{class:'export-server-error',role:'alert',hidden:true});
    const form=el('div',{class:'export-form','data-lookup':''});  // settings are kept for the session: closing loses nothing
    const summary=el('span',{class:'export-summary',role:'status',id:'export-summary'});
    const go=withIcon(button('Print…',()=>void run(),'primary'),'printer');
    // A sheet that runs to a few pages, on one for the wall: A3, as large as fits, or said plainly when that is unreadable.
    const onePage=button('Fit on one A3 page',()=>{if(closed||bundling||saving)return;change({paper:'a3',margins:'narrow',scale:'fit_page',scale_percent:null});build();},'ghost small export-one');onePage.hidden=true;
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
    const presetButton=opens(el('button',{type:'button',class:'button secondary export-preset',autofocus:true}),'menu');
    const PRESET_KEEP='.export-dialog .export-preset';
    // D-057/D-172: the open menu uses the shared menu() with keep + menuSource so a background redraw keeps it open on
    // its replacement opener and a reload (a preset saved, deleted or brought back by Undo meanwhile) refreshes it in place.
    let closePresets=()=>{};
    menuSource(body,(_a,closeMenu)=>presetItems(closeMenu));
    presetButton.addEventListener('click',()=>{closePresets=openMenu(presetButton,'Presets',closeMenu=>presetItems(closeMenu),{placement:'below',keep:PRESET_KEEP});});
    const redrawMenu=()=>{refreshMenu(body);};

    // One menu for presets, defaults included (savedViewItems: set as my / department default, follow the department's).
    const presetItems=(closeMenu:()=>void):HTMLElement[]=>paged?builtinViewItems(builtIns.map(b=>({label:b.name,on:presetId===b.id,apply:()=>use(b.id,b.print)})),closeMenu):savedViewItems<TableViewDefinition>({key:PRINT_KEY,noun:'print settings',thing:'preset',saved:presets,
      activeId:presetId.startsWith('builtin:')?'':presetId,close:closeMenu,shareable:host.canShare,
      current:()=>({schema_version:1,print:s}),dirty:d=>!samePreset(d.print||{},s),
      apply:v=>{if(v)use(v.id,normalise(v.definition.print));},done:(next,id)=>{presets=next as View[];if(id)presetId=id;else if(!presets.some(v=>v.id===presetId))presetId=BUILT_INS[0].id;if(saving)pendingPresets=true;else sync();},
      builtins:BUILT_INS.map(b=>({label:b.name,on:presetId===b.id,apply:()=>use(b.id,builtIn(b))}))});
    // A preset is how pages look: What (views/view_id), Range (range/dates) and Format (format/groups) are preserved.
    const use=(id:string,print:Print)=>{if(closed||saving)return;applyDefault=false;presetId=id;s=paged?{...print,view_id:s.view_id,range:s.range,format:s.format}:applyPreset(s,print);refresh();build();void draw();};
    // One shared read (fetchViewList: cached per session, cleared by any saved-view change) gives the presets and the
    // defaults of the same snapshot, and fills the shared menu's default choices.
    // Reads answer in any order: only the latest one started is applied, so an older list never replaces a newer one.
    // A read that lands mid-save keeps the new list for when the save finishes, never rebuilding the form or mutating sets.
    let reads=0,applyDefault=fresh,pendingPresets=false;
    const reload=(initial=false)=>{const mine=++reads;return fetchViewList<TableViewDefinition>(PRINT_KEY).then(r=>{if(mine!==reads||closed)return;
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
    let monthAsked=false;  // whether the form offers Month shows: another view in What may be a Month, or no longer one
    const again=()=>{if(closed)return;applyDefault=false;if(bundling)return;drawn='';void draw();};  // the drawn view changed (Adjust what shows, People): draw it again
    const adjust:HTMLElement|null=host.adjust?withIcon(button('Adjust what shows…',()=>popover(adjust!,(panel,closeIt)=>host.adjust!(panel,closeIt,again),{label:'Adjust what shows',placement:'below'}),'secondary small'),'eye'):null;
    const sel=<K extends keyof Print>(label:string,key:K,options:[string,string][])=>{
      const f=select(label,options.map(([value,label])=>({value,label})),String(s[key]));
      f.input.addEventListener('change',()=>change({[key]:f.input.value} as Partial<Print>));return f.wrap;};
    const seg=<K extends keyof Print>(label:string,key:K,options:[string,string][])=>segment(label,options,String(s[key]),k=>change({[key]:k} as Partial<Print>));
    const section=(title:string,...children:(HTMLElement|HTMLElement[]|'')[])=>el('section',{class:'export-group','aria-label':title},el('h3',{class:'export-group-title'},title),...children.flat());
    /** Status in a CSV: a layout's rows and a bundle's contents say it, the table as on screen does not. */
    let statusBox:HTMLElement|null=null;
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
        ?(short?[['print','PDF'],['png','Image'],['html','Web page'],['csv','CSV'],['xlsx','Excel']]:[['print','Print / PDF'],['png','Image (PNG)'],['html','Web page (HTML)'],['csv','Data (CSV)'],['xlsx','Excel (.xlsx)']])
        :(short?[['print','PDF'],['png','Image'],['html','Web page'],['csv','CSV']]:[['print','Print / PDF'],['png','Image (PNG)'],['html','Web page (HTML)'],['csv','Data (CSV)']]);
      const format=segment('Format',formatOpts,exportFormat,k=>setExportFormat(k as ExportFormat));
      if(short&&formatOpts.length>3)format[1].classList.add('export-seg-2col');
      const pick=layoutPicker(),custom=customBox();
      saveAs.replaceChildren(...(short?[]:format));gallery.replaceChildren(...(short?[]:pick));gallery.hidden=short||!pick.length;
      const formatHere=short?format:[],pickHere=short?pick:[];
      const rowsChoice=serverCtx&&exportFormat==='csv'&&!s.layout?segment('Rows',CSV_ROWS,csvRows,k=>{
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
        const findingsCheck=check('Include validation findings',serverIncludeFindings);
        findingsCheck.input.addEventListener('change',()=>{
          if(closed||saving)return;
          serverError='';serverIncludeFindings=findingsCheck.input.checked;
          renderServerPreview();sync();
        });
        form.replaceChildren(section('Content',...formatHere,...pickHere,...rowsChoice,...whatSeg,rangeSel.wrap,...dateFields,findingsCheck.wrap));
        sync();return;
      }
      const pct=field('Zoom (%)','number',s.scale_percent??100,{min:25,max:200,step:5});pct.wrap.hidden=s.scale!=='custom';
      pct.input.addEventListener('change',()=>{if(pct.input.reportValidity())change({scale_percent:Number(pct.input.value)});});
      const scale=sel('Scale','scale',SCALES);scale.querySelector('select')!.addEventListener('change',()=>{pct.wrap.hidden=s.scale!=='custom';});
      // Data has a name and rows, but no page: only what those can say. Title and period name the file.
      const data=exportFormat==='csv';statusBox=null;
      const includes=INCLUDES.filter(([k])=>data?['title','period','status'].includes(k):k!=='page_numbers'||exportFormat!=='html').map(([k,label])=>{const c=check(label,s.include.includes(k));
        c.input.addEventListener('change',()=>{change({include:c.input.checked?[...s.include,k]:s.include.filter(x=>x!==k)});
          // Without Status no closed session is drawn, so its own switch has nothing to do.
          if(k==='status'&&s.layout){build();body.querySelector<HTMLElement>('input[name="Status"]')?.focus();}});if(data&&k==='status')statusBox=c.wrap;return c.wrap;});
      const repeat=check('Repeat column headers on every page',s.repeat_headers);repeat.input.addEventListener('change',()=>change({repeat_headers:repeat.input.checked}));
      const people=host.people,each=grouped();
      const imagesFor=groupable()?segment('Images for',[['view','This view'],['groups','Each group']],each?'groups':'view',k=>setGroups(k==='groups'?keptGroups:null)):[];
      const whatField=el('div',{class:'field'},el('label',{'aria-hidden':'true'},'What'),what.wrap);
      const peopleField=people?(()=>{const f=select('People on each duty',people.options.map(([value,label])=>({value,label})),people.value());f.input.addEventListener('change',()=>{people.set(f.input.value);again();});return f.wrap;})():'';
      monthAsked=!!host.month?.shown();// The new look's Month: a sheet of its own (Layout) has nothing to choose there.
      const month=!tabular&&!s.layout&&monthAsked?host.month!:null;
      const monthField=month?(()=>{const f=select('Month shows',month.options.map(([value,label])=>({value,label})),month.value());f.input.addEventListener('change',()=>{month.set(f.input.value);again();});return f.wrap;})():'';
      const web=exportFormat==='html',adjustNow=s.layout?'':adjust||'';
      const pageBreak=tabular||web?'':sel('Page break','page_break',BREAKS);
      const paper=tabular||web?'':section('Page',el('div',{class:'export-pair'},sel('Paper','paper',PAPERS),sel('Orientation','orientation',ORIENTATIONS)),
          el('div',{class:'export-pair'},scale,pct.wrap),...seg('Margins','margins',MARGINS),
          ...(exportFormat==='png'?[...segment('Image quality',Object.entries(PRINT_IMAGE_DPI),String(dpiOf(s)),k=>change({image_dpi:Number(k) as Print['image_dpi']},false)),pageSlot]:[]));
      const look=tabular?'':section('Appearance',...seg('Text size','text_size',TEXT_SIZES),...seg('Colour','colour',[['colour','Colour'],['greyscale','Greyscale']]));
      const include=tabular&&!data?'':section('Include',el('div',{class:'export-checks'},...includes),web||data?'':repeat.wrap);
      const preset=tabular?'':el('div',{class:'export-preset-row'},el('span',{class:'dt-pop-label'},'Preset'),presetButton);
      paintGroups();
      // A phone by group: the choices that make the groups first, every other setting in More settings in its usual order.
      if(short&&each)form.replaceChildren(preset,section('Content',...formatHere,...pickHere,...custom,...imagesFor,groupBox),
        el('details',{class:'export-more'},el('summary',{},'More settings'),whatField,range.wrap,...rows,peopleField,monthField,pageBreak,adjustNow,paper,look,include));
      else form.replaceChildren(preset,section('Content',...formatHere,...pickHere,...custom,...rowsChoice,whatField,range.wrap,...rows,...imagesFor,each?groupBox:'',peopleField,monthField,pageBreak,adjustNow),paper,look,include);
      sync();
    }
    // ---- Layout: a few whole layouts to choose from, and behind one step everything each can change ----
    let customOpen=false,hoursBox:HTMLElement|null=null;
    /** Sheets of more days than keep their hours are by day anyway: there is nothing to choose. */
    const paintHours=()=>{if(hoursBox)hoursBox.hidden=!!sources.length&&sources.every(x=>(x.schedule?.days.length??0)>HOUR_BAR_DAYS);};
    const relayout=(layout:Layout|null,focus='',more:Partial<Print>={})=>{if(closed||bundling||saving)return;applyDefault=false;serverError='';s=normalise({...s,...more,layout});refresh();
      setTimeout(()=>{if(closed||bundling)return;build();if(focus)body.querySelector<HTMLElement>(focus)?.focus();});void draw();};
    /** A layout this role is offered: rank, programme and tag only where its Schedule offers them. */
    const allowed=(l:Layout):Layout=>L!.people?l:changeLayout(l,{...(isPersonDim(l.group_by)&&l.group_by!=='person'?{group_by:'none'}:{})});
    function layoutPicker():HTMLElement[]{
      if(!L||exportFormat==='xlsx')return [];
      const now=s.layout,near=now?LAYOUTS.find(x=>sameLayout(allowed(x.layout),{...now,title:null}))||LAYOUTS.find(x=>x.layout.kind===now.kind&&x.layout.cells===now.cells&&(x.layout.rows===now.rows))||LAYOUTS.find(x=>x.layout.kind===now.kind)!:null;
      const picked=segment('Layout',[['','As on screen'],...LAYOUTS.map(x=>[x.key,x.name] as [string,string])],near?.key||'',k=>{const x=LAYOUTS.find(y=>y.key===k);
        // A calendar is of a month: chosen from a week or two on screen, it takes the month.
        const month=k==='calendar'&&!datesOn&&s.range==='view'&&daysFrom(host.days[0],host.days[1]).length<15;
        relayout(x?allowed({...x.layout}):null,`[role=radiogroup][aria-label="Layout"] [aria-checked=true]`,month?{range:'month'}:{});});
      picked[1].classList.add('export-layouts');
      [...picked[1].children].forEach((b,i)=>{const x=LAYOUTS[i-1],name=b.textContent!;b.setAttribute('aria-label',name);
        b.replaceChildren(el('span',{class:'export-thumb '+(x?.key||'screen'),'aria-hidden':'true'},...Array.from({length:12},()=>el('i'))),
          el('span',{class:'export-sheet-name'},el('strong',{},name)));});
      return picked;
    }
    /** Everything the chosen sheet can change, behind one step. */
    function customBox():HTMLElement[]{
      if(!L||exportFormat==='xlsx'||!s.layout)return [];
      const box=el('details',{class:'export-custom'},el('summary',{},'Customise'),...customise(s.layout));box.open=customOpen;
      box.addEventListener('toggle',()=>{customOpen=box.open;});
      return [box];
    }
    function customise(l:Layout):(HTMLElement|'')[]{
      const set=(next:Partial<Layout>,focus:string)=>relayout(allowed(changeLayout(l,next)),focus);
      const pick=<K extends 'rows'|'columns'|'group_by'|'sort'|'colour_by'>(label:string,k:K,options:{value:string;label:string;disabled?:boolean;hint?:string}[])=>{
        // A choice the rows no longer offer (by time, where a row is a place) reads as what it does: the first of them.
        const f=select(label,options,options.some(o=>o.value===l[k])?String(l[k]):options[0].value);f.input.addEventListener('change',()=>set({[k]:f.input.value} as Partial<Layout>,`select[name="${label}"]`));return f.wrap;};
      const seg2=(label:string,options:[string,string][],value:string,run:(k:string)=>Partial<Layout>)=>segment(label,options,value,k=>set(run(k),`[role=radiogroup][aria-label="${label}"] [aria-checked=true]`));
      const dims=PRINT_DIMENSIONS.filter(d=>L!.people||!d.person||d.key==='person'),many=(k:string)=>({value:k,label:axisName(k)}),one=(k:string)=>({value:k,label:axisName(k,false)});
      const times=PLANNER_TIME_AXES.map(([k])=>k),swap=l.rows!=='none'&&axesFit(l.columns,l.rows);
      const out:(HTMLElement|'')[]=[];
      if(l.kind==='grid'){
        // The table's own shape: its columns along the top, its rows down the side; drag one onto the other, or swap.
        const swapped=()=>set({rows:l.columns as Layout['rows'],columns:l.rows as Layout['columns']},'.export-axes .icon-button');
        const axis=(side:'rows'|'columns',f:HTMLElement)=>{const n=el('div',{class:'export-axis '+side,draggable:String(swap)},f);
          n.addEventListener('dragstart',e=>e.dataTransfer?.setData('text/axis',side));
          n.addEventListener('dragover',e=>{if(swap&&e.dataTransfer?.types.includes('text/axis'))e.preventDefault();});
          n.addEventListener('drop',e=>{const from=e.dataTransfer?.getData('text/axis');if(!swap||!from||from===side)return;e.preventDefault();swapped();});return n;};
        out.push(el('div',{class:'export-axes'},iconButton('Swap rows and columns','swap',swapped,{disabled:!swap}),
          axis('columns',pick('Columns','columns',[...times.map(many),...dims.map(d=>many(d.key))].map(o=>o.value===l.rows?{...o,disabled:!swap,hint:swap?'Swaps with the rows':'Already the rows'}:o))),
          axis('rows',pick('Rows','rows',[{value:'none',label:'Duties'},...dims.map(d=>many(d.key)),...times.map(many)])),
          el('div',{class:'export-axes-cells','aria-hidden':'true'},...Array.from({length:9},()=>el('i')))),
          ...seg2('Each cell shows',[['cards','Duties'],['counts','Counts']],l.cells,k=>({cells:k as Layout['cells']})));}
      else if(l.kind==='bars')out.push(...seg2('Bars show',PRINT_COVERAGE_KEYS.map(k=>[k,PRINT_COLOUR_LABELS[k]] as [string,string]),l.colour_by,k=>({colour_by:k as Layout['colour_by']})),
        hoursBox=el('div',{class:'field'},...seg2('Each bar',[['hour','By hour'],['day','By day']],l.bars,k=>({bars:k as Layout['bars']}))));
      else out.push(...seg2('One line for',[['none','Each session'],['person','Each person']],l.rows,k=>({rows:k as Layout['rows']})));
      const groups=l.kind==='bars'?[...(L!.people?PRINT_TEAM_KEYS.map(one):[]),one(l.colour_by)]:dims.filter(d=>d.key!==l.rows&&(l.kind==='list'||d.key!==l.columns)&&(l.kind!=='list'||l.rows==='person'||!d.person)).map(d=>one(d.key));
      const sorts=Object.entries(PRINT_SORT_LABELS).filter(([k])=>k==='time'?l.rows==='none':!k.startsWith('hours')||l.rows==='person'&&l.kind!=='list');
      out.push(el('div',{class:'export-pair'},pick('Group by','group_by',[{value:'none',label:'No groups'},...groups]),
        l.kind==='grid'&&isTimeAxis(l.rows)?'':pick('Sort by','sort',sorts.map(([value,label])=>({value,label:value==='name'&&l.rows!=='person'?'Name A–Z':label})))));
      if(l.kind!=='bars'&&l.cells!=='counts')out.push(pick('Colour by','colour_by',Object.entries(PRINT_COLOUR_LABELS).map(([value,label])=>({value,label}))));
      const data=exportFormat==='csv',all=fieldsOf(l,data),useful=usefulFields(l,data),fields=all.filter(f=>useful.some(u=>u.key===f.key)&&(f.key!=='places'||L!.coverage)),keys=fields.map(f=>f.key),isOn=(k:FieldKey)=>fields.find(f=>f.key===k)!.on;
      if(fields.length){
        // One with no use here keeps its choice for where it has.
        const save=(next:{key:FieldKey;on:boolean}[],focus:string,chosen:FieldKey)=>set({properties:chosenFields(l,[...next,...all.filter(f=>!keys.includes(f.key))],chosen,data)},focus);
        const rowsBox=el('div',{class:'vs-sec export-fields'});
        orderRows(rowsBox,keys,{on:isOn,name:fieldName,example:()=>null,locked:()=>false,
          move:(k,to,focus)=>{const list=fields.filter(f=>f.key!==k);list.splice(to,0,fields.find(f=>f.key===k)!);save(list,focus,k);},
          toggle:k=>save(fields.map(f=>f.key===k?{...f,on:!f.on}:f),`[data-part="${k}"] .vs-eye`,k)});
        out.push(el('div',{class:'dt-pop-label'},l.kind==='bars'?'In each bar, where it fits':l.kind==='list'?'Columns shown':'Shown, in this order'),rowsBox);}
      // Names: the view's own label, or one of the plain forms of it.
      const NAMES:[string,string,Layout['label']][]=[['','As in the view',null],['full','Full name',{parts:['full'],honorific:'none'}],['short','Short name',{parts:['short'],honorific:'none'}],['code','Short code',{parts:['code'],honorific:'none'}],['level','Full name and rank',{parts:['full','level'],honorific:'none'}]];
      const names=select('Names',NAMES.map(([value,label])=>({value,label})),NAMES.find(([,,v])=>JSON.stringify(v?.parts)===JSON.stringify(l.label?.parts))?.[0]??'');
      names.input.addEventListener('change',()=>set({label:NAMES.find(([k])=>k===names.input.value)![2]},'select[name="Names"]'));
      const flag=(label:string,k:'coverage'|'closed'|'totals'|'compact'|'overnight',hint='')=>{const c=check(label,l[k],hint);c.input.addEventListener('change',()=>set({[k]:c.input.checked} as Partial<Layout>,`input[name="${label}"]`));return c.wrap;};
      const flags=flagsOf(l,data,s.include.includes('status')),covers=L!.coverage&&flags.includes('coverage'),unchecked=!!sources[0]?.schedule&&!sources[0].schedule.checked;
      out.push(names.wrap,el('div',{class:'export-flags'},covers?flag('Places filled / needed','coverage',unchecked?'Shown once the rota is checked':''):'',
        ...([['Totals','totals'],['Closed sessions','closed'],['Compact cells','compact'],['Overnight','overnight']] as const).map(([label,k])=>flags.includes(k)?flag(label,k):'')));
      const title=field('Title','text',l.title||'',{maxlength:160,placeholder:layoutTitle({...l,title:null})});
      title.input.addEventListener('change',()=>set({title:title.input.value.trim()||null},'input[name="Title"]'));
      out.push(title.wrap);
      paintHours();return out;
    }
    const serverPayloadNow=():ScheduleExportInput|null=>{
      if(!serverCtx?.rota||!serverMode())return null;
      return buildScheduleExportRequest({
        rota:serverCtx.rota,format:exportFormat==='xlsx'?'xlsx':'csv',
        grouping:exportFormat==='csv'&&csvRows!=='list'?csvRows:undefined,
        what:serverWhat,rangeMode:serverRange,screenDays:serverCtx.screenDays,customDates:serverDates,
        teamRead:serverCtx.teamRead,myPersonId:serverCtx.myPersonId,filteredPersonId:serverCtx.filteredPersonId,
        shownShifts:serverCtx.shownShifts,myShownShifts:serverCtx.myShownShifts,
        includeFindings:serverIncludeFindings,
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
      return start<end?datesLabel(start,lastIncludedDate(end)):`${start} – ${end}`;
    };
    /** The limit, when what is chosen is already known to pass it: said before Save, never found out by a refusal. */
    const overLimit=()=>{const n=serverMode()?serverPayloadNow()?.shift_ids?.length||0:0;return n>SCHEDULE_EXPORT_MAX_SHIFTS?exportLimitWords(n):'';};
    const paintServerAlert=()=>{
      const over=overLimit(),words=over||serverError,show=serverMode()&&!!words;
      serverAlert.hidden=!show;
      if(!show){serverAlert.replaceChildren();return;}
      const list=(over||serverFull)&&L?button('Use the List layout',()=>{if(closed||saving)return;serverFull=false;csvRows='list';exportFormat='csv';s=normalise({...s,format:'csv'});relayout({...LAYOUTS.find(x=>x.key==='list')!.layout});},'secondary small'):'';
      serverAlert.replaceChildren(icon('alert'),el('span',{},words),list);
    };
    function renderServerPreview(){
      paintServerAlert();
      if(!serverCtx?.rota){
        stage.replaceChildren(emptyLine(serverCtx?.unavailableReason||'No active draft or published rota is in view.',null,'export-wait'));
        return;
      }
      const rota=serverCtx.rota,payload=serverPayloadNow(),isXlsx=exportFormat==='xlsx';
      const statusText=rota.draft?'Draft, not published':`Published · version ${rota.source.kind==='published'?rota.source.sequence:1}${rota.source.kind==='published'&&rota.source.archived?' · archived':rota.source.kind==='published'&&!rota.source.current?' · superseded':''}`;
      const heading=isXlsx?'Excel workbook (.xlsx)':`CSV · ${GROUPING_LABELS[csvRows as ScheduleExportGrouping]}`;
      const xlsxSheets=serverIncludeFindings
        ?[...WORKBOOK_SHEETS,['Findings','Validation findings for the exported scope'] as const]
        :WORKBOOK_SHEETS;
      const details=isXlsx
        ?el('div',{class:'export-tabular-sheets'},
            el('ul',{class:'export-tabular-list'},...xlsxSheets.map(([label,desc])=>el('li',{},el('strong',{},label),el('span',{},` — ${desc}`)))))
        :el('p',{class:'export-tabular-lead'},`UTF-8 CSV (with BOM and CRLF) with one row per presence interval, sorted ${GROUPING_LABELS[csvRows as ScheduleExportGrouping].toLowerCase()}${serverIncludeFindings?', followed by validation findings':''}.`);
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
      onePage.hidden=!s.layout||!['print','png'].includes(exportFormat)||sets.length>1||pages<2||pages>12||s.paper==='a3'&&s.scale==='fit_page';
      const changed=paged?!samePrint(presetNow(),s)||presetNow().format!==s.format:!samePreset(presetNow(),s);
      presetButton.replaceChildren(el('span',{class:'truncate'},presetName()),changed?el('span',{class:'badge'},'Changed'):'');
      presetButton.setAttribute('aria-label',`Preset: ${presetName()}${changed?', changed':''}`);
      const serverTabular=serverMode();
      paintServerAlert();
      if(serverTabular){
        if(!saving)go.lastChild!.textContent=exportFormat==='xlsx'?'Save Excel (.xlsx)':'Save CSV';
        pageSlot.hidden=true;groupSlot.hidden=true;setBox.hidden=true;able();
        if(saving)return;
        if(overLimit()||serverError){summary.textContent=overLimit()?'Too many sessions for this download':serverError;return;}
        if(!serverCtx?.rota){summary.textContent=serverCtx?.unavailableReason||'No active draft or published rota is in view.';return;}
        const payload=serverPayloadNow();
        const lead=exportFormat==='xlsx'
          ?(serverIncludeFindings?'2 sheets (Schedule, Findings)':'1 sheet')
          :`CSV · ${GROUPING_LABELS[csvRows as ScheduleExportGrouping]}${serverIncludeFindings?' · with findings':''}`;
        summary.textContent=[lead,serverScopeWords(payload),serverRangeWords(serverCtx.rota,payload)].join(' · ');
        return;
      }
      const many=sets.length>1,short=phoneQuery.matches,each=grouped();
      if(statusBox)statusBox.hidden=!s.layout&&!many;
      if(!saving)go.lastChild!.textContent=each?(failed?'Save again':'Save images'):s.format==='print'?'Print…':many?(short?'Save (.zip)':s.format==='png'?'Save images (.zip)':s.format==='html'?'Save HTML (.zip)':'Save CSV (.zip)'):s.format==='png'?'Save PNG':s.format==='html'?'Save HTML':s.format==='text'?'Save TXT':'Save CSV';
      kept.last={id:presetId,print:s};
      // Several sets: every page of every set is saved (no Page to save); the sets, how they are made, the paper and pixels.
      // Each group: the group-and-page select above the preview takes Page to save's place.
      pageSlot.hidden=many||each;groupSlot.hidden=!each;able();
      if(saving)return;
      if(each){const px=pagePixels(s,dpiOf(s)),n=groupIds().length+(s.groups!.everyone_else?1:0),combos=sets.length/Math.max(1,n);
        summary.textContent=failed||(drawFailed?NOT_DRAWN+drawFailed:sets.length>MAX_SETS?`At most ${MAX_SETS} sets in one download. Remove a group, a view or a date range.`:!n?'Add a group or choose Everyone else.':nobody?NOBODY
          :[combos>1?plural(sets.length,'set'):'Published schedule',plural(n,'group'),combos>1||groupPages===null?'':plural(groupPages,'page'),`${px.width} × ${px.height} px`,G!.leave?'':'without leave',
            sources.some(x=>x.leavePartial)?TERMS.leaveIncomplete:''].filter(Boolean).join(' · '));}
      else if(many){const px=pagePixels(s,dpiOf(s));
        summary.textContent=failed||(sets.length>MAX_SETS?`At most ${MAX_SETS} sets in one download. Remove a view or a date range.`:short?plural(sets.length,'set')
          :[plural(sets.length,'set'),datesOn?`${plural(views.length,'view')} × ${plural(dates.length,'date range')}`:plural(views.length,'view'),
            s.format==='csv'||s.format==='html'?'':`${s.paper.toUpperCase()} ${s.orientation}`,s.format==='png'?`${px.width} × ${px.height} px`:''].filter(Boolean).join(' · '));
        if(!failed&&sets.length<=MAX_SETS&&s.format!=='csv'&&sources.some(x=>x.leavePartial))summary.textContent+=' · '+TERMS.leaveIncomplete;}
      // A preview that failed says why, never an earlier drawing's pages (issue 2194).
      else if(drawFailed)summary.textContent=NOT_DRAWN+drawFailed;
      // An image is one page: its exact pixels, and which page of how many (the PDF holds every page).
      else if(s.format==='png'&&pages){const px=pagePixels(s,dpiOf(s));
        summary.textContent=(pages<2?'1 page':pick==='all'?`${pages} pages`:`Page ${pick} of ${pages}`)+` · ${px.width} × ${px.height} px`+notes;}
    }
    /** The preview: the view and range drawn (when they changed), then paged. */
    let pages=0,notes='';  // the preview's page count and its warnings, for the summary
    let drawFailed='';  // why the set previewed could not be drawn, until the next draw starts
    const NOT_DRAWN='Nothing to save · ';
    // PNG of several pages: the page to save (1-based), or every page as one ZIP, chosen beside the image quality.
    let pick:number|'all'=1;const pageSlot=el('div',{class:'export-page-pick'});
    const pickPage=()=>{if(saving)return;if(pick!=='all')pick=Math.min(Math.max(1,pick),Math.max(1,pages));
      if(pages<2){pageSlot.replaceChildren();return;}
      const f=select('Page to save',[...Array.from({length:pages},(_,i)=>({value:String(i+1),label:`Page ${i+1} of ${pages}`})),{value:'all',label:'All pages (.zip)'}],String(pick));
      f.input.addEventListener('change',()=>{pick=f.input.value==='all'?'all':Number(f.input.value);sync();});pageSlot.replaceChildren(f.wrap);};
    // Save is offered when the preview is drawn and no save is running (a preview finishing mid-save never re-offers it).
    // bundling: a save of several sets draws each set itself, so the preview does not draw meanwhile.
    let ready=false,saving=false,bundling=false;const able=()=>{
      if(serverMode()){
        const badDates=serverRange==='dates'&&(!serverDates[0]||!serverDates[1]||serverDates[0]>serverDates[1]);
        const unavailable=!serverCtx?.rota||badDates||!!overLimit();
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
    // A group of the drawing with no one in it (Everyone else, say) is a choice too: picking it says so, never keeping
    // another group's page on screen (issue 2185).
    const pickGroupPage=()=>{
      const opts=!groupDocs.size?[]:sets.flatMap((y,j)=>{if(!y.group||wantOf(y,s)!==drawn)return [];const d=groupDocs.get(j);
        return d?Array.from({length:d.children.length},(_,k)=>({value:`${j}:${k+1}`,label:`${y.group_name} · page ${k+1} of ${d.children.length}`})):[{value:`${j}:1`,label:`${y.group_name} · no one`}];});
      if(!opts.length){groupSlot.replaceChildren();return;}
      const f=select('Group and page',opts,opts.some(o=>o.value===`${at}:${groupPage1}`)?`${at}:${groupPage1}`:opts[0].value);
      [at,groupPage1]=f.input.value.split(':').map(Number) as [number,number];
      f.input.addEventListener('change',()=>{if(closed||saving)return;[at,groupPage1]=f.input.value.split(':').map(Number) as [number,number];paintSets();showGroupPage();});
      groupSlot.replaceChildren(f.wrap);};
    /** How many sessions a chosen layout draws, and what it leaves out, for the summary. */
    const layoutNotes=(srcs:ExportSource[])=>{if(!s.layout)return '';const ms=srcs.filter(z=>z.schedule).map(z=>modelOf(z.schedule!,z.layout!,s.include)),out=leftOut(ms);
      return (s.format==='csv'?` · ${plural(ms.reduce((a,m)=>a+m.drawn,0),'session')}`:'')+(out?' · '+out:'');};
    const csvNow=(srcs:ExportSource[])=>srcs[0].layout?layoutCsv(srcs,s.include):csvOf(srcs[0].view);
    /** Fits what the preview holds to its box, and again whenever the box changes size (a first draw can finish before the
     *  dialog has one; a phone turns). A web page is scaled while that stays readable. Sheets show one whole page where
     *  there is height for it, so a sheet is judged as a sheet; the rest scroll beneath. */
    let fitted:HTMLElement|null=null,fitFor='';
    const fitStage=()=>{const n=fitted,box=`${stage.clientWidth}x${stage.clientHeight}`;if(!n?.isConnected||stage.clientWidth<=32||fitFor===box)return;fitFor=box;
      n.style.setProperty('zoom','1');
      const wide=(stage.clientWidth-32)/n.offsetWidth;let zoom=Math.max(.55,Math.min(1,wide));
      if(n.classList.contains('export-doc')&&!n.classList.contains('xl-web')){const page=n.firstElementChild as HTMLElement|null;
        zoom=Math.min(1.4,wide,Math.max(page&&!phoneQuery.matches?(stage.clientHeight-32)/page.offsetHeight:wide,wide*.62));}
      n.style.setProperty('zoom',String(zoom));};
    // A picture: its copied labels and buttons are not the dialog's.
    const show=(n:HTMLElement)=>{n.setAttribute('aria-hidden','true');n.inert=true;stage.replaceChildren(n);fitted=n;fitFor='';fitStage();};
    if(!paged)observeSize(stage,fitStage);
    // Settings are disabled while saving (the disabled tokens), so the file is of what the dialog shows; Cancel and Escape
    // stay. The same controls come back after.
    const lockControls=()=>{closePresets();
      const locked=[...[form,gallery,saveAs].flatMap(n=>[...n.querySelectorAll<HTMLButtonElement|HTMLInputElement|HTMLSelectElement>('button,input,select')]),
        ...groupSlot.querySelectorAll<HTMLButtonElement|HTMLInputElement|HTMLSelectElement>('button,input,select')].filter(c=>!c.disabled);
      for(const c of locked)c.disabled=true;return locked;};
    const daysIn=(from:ExportSource[])=>({asked:from.flatMap(x=>x.days?.asked||[]),shown:from.flatMap(x=>x.days?.shown||[])});
    // One draw on the export host at a time: previews and bundles share the host's Schedule state, so every
    // host.draw waits for any earlier draw to settle before starting; stale queued previews skip calling host.draw.
    // `behind`: the set the Schedule behind the dialog shows, set only once a draw of `tag` ends whole and still asked for;
    // any draw starting clears it, so a stopped, failed or skipped draw leaves it to be drawn again.
    let hostQueue:Promise<unknown>=Promise.resolve(),behind='';
    const hostDraw=(o:Parameters<ExportHost['draw']>[0],active:()=>boolean,tag=''):Promise<ExportSource[]|null>=>{
      const next=hostQueue.then(async()=>{
        if(closed||!active())return null;
        behind='';const out=await host.draw({...o,stop:()=>closed||!active()});
        if(tag&&out?.length&&!closed&&active())behind=tag;
        return out;});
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
      if(closed||bundling)return;waitSays();
      if(serverMode()){serial++;stage.removeAttribute('aria-busy');ready=!!serverCtx?.rota;renderServerPreview();sync();return;}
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
      const i=at,x=sets[i],table=s.format==='csv'&&!s.layout,mine=++serial,chunk=!table&&(s.page_break==='week'||s.page_break==='month')?s.page_break:null;
      const want=wantOf(x,s),stale=()=>closed||bundling||mine!==serial,since=Date.now();drawFailed='';
      if(x.group===''){stage.removeAttribute('aria-busy');groupDocs=new Map();groupPages=null;nobody=false;pickGroupPage();showGroupPage();ready=false;paintGroups();sync();return;}
      // A large sheet takes a moment to lay out: until it is ready the last one is dimmed, never shown as what will be saved.
      const working=()=>{if(stale()||saving)return;stage.setAttribute('aria-busy','true');ready=false;able();summary.textContent='Laying out the pages…';},waiting=setTimeout(working,200);
      // Cancel leaves the settings and the last drawing as they are; nothing can be saved until it is drawn again.
      const cancel=()=>{serial++;stage.removeAttribute('aria-busy');stage.replaceChildren();drawn='';ready=false;pages=0;notes='';drawFailed='cancelled';pickPage();sync();
        const again=button('Draw again',()=>void draw(),'secondary');waitSays(again);again.focus();};
      // The dialog's own status line says it to a screen reader, once.
      const long=setTimeout(()=>{if(stale()||saving)return;const line=elapsed('Drawing the pages',since,cancel);line.removeAttribute('role');waitSays(line);},LONG_DRAW_MS);
      try{
        const ask={view_id:x.view_id,range:s.range,from:x.from,to:x.to,chunk,table,groups:x.group!==undefined,layout:!!s.layout},active=()=>!bundling&&mine===serial;
        // The set drawn, picked back while another set's draw ran (stopped or not): its preview stays, and the Schedule
        // behind is drawn again once that draw ends, or it shows the other set until the dialog closes (issue 2244).
        if(want===drawn&&behind!==want)void hostDraw(ask,active,want).catch(()=>{});
        if(want!==drawn){
          stage.replaceChildren(el('p',{class:'muted export-wait'},'Drawing…'));ready=false;able();
          const next=await hostDraw(ask,active,want);
          if(!next||!next.length||stale())return;sources=next;drawn=want;paintHours();if(!paged&&!!host.month?.shown()!==monthAsked)rebuild();
          if(sets.some((y,j)=>info[j]?.state==='failed'&&wantOf(y,s)===want)){
            for(let j=0;j<sets.length;j++)if(info[j]?.state==='failed'&&wantOf(sets[j],s)===want)info[j]={...info[j],state:undefined,error:''};paintSets();}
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
        const srcs=withLayout(sources,s.layout,views.length>1);
        if(s.format==='html'){
          const page=await inSteps(webSteps(srcs,s),stale);if(!page)return;show(page);pages=1;notes='';ready=true;info[i]={...info[i],images:1,days:daysIn(sources)};paintSets();
          if(!saving)summary.textContent='One web page, opens offline in any browser'+layoutNotes(srcs);sync();return;
        }
        if(s.format==='csv'){
          const csv=csvNow(srcs);ready=!!csv;able();
          const lines=csv?csv.split('\r\n').slice(0,-1):[];pages=0;
          stage.replaceChildren(csv?el('pre',{class:'export-csv'},lines.slice(0,40).join('\n')+(lines.length>40?`\n… ${lines.length-40} more rows`:'')):el('p',{class:'muted export-wait'},'Nothing to list for these days and filters.'));
          if(!saving)summary.textContent=csv?`${lines.length-1} ${lines.length===2?'row':'rows'} · ${s.layout?'the rows, columns and fields chosen'+layoutNotes(srcs):`columns as in the ${sources[0].view.querySelector('table')?'List':'view'}`}${(left=>left&&' · Filtered: '+left)(leftOfData(srcs))}`:'';
          info[i]={...info[i],images:csv?1:0,days:daysIn(sources)};paintSets();sync();return;
        }
        // Page 1 is there to read while the others are laid out; it is said to be at work, and saves nothing, until they are.
        const laid=await pagesOfAsync(srcs,s,{...layoutOpts(stale),first:doc=>{if(saving)return;working();show(doc);}});
        if(!laid||stale())return;
        const {doc,count:n,clipped,tall,over,floorLimited}=laid;
        if(fitted===doc&&doc.isConnected)fitStage();else show(doc);info[i]={...info[i],images:n,days:daysIn(sources)};paintSets();
        notes=layoutNotes(srcs)+(!s.layout&&sources.some(x=>x.leavePartial)?' · '+TERMS.leaveIncomplete:'')+exportNotes(s,clipped,tall,floorLimited?n:0,over);
        if(n!==pages){pages=n;pickPage();}
        if(!saving)summary.textContent=`${n} page${n===1?'':'s'} · ${s.paper.toUpperCase()} ${s.orientation}`+notes;sync();
        ready=true;able();
      }catch(error){if(mine===serial&&!closed&&!bundling){const why=(error as Error).message;stage.replaceChildren(el('p',{class:'muted export-wait'},why));ready=false;
        // One drawing serves every set of this view and dates, so they all fail with it (issue 2185).
        for(let j=0;j<sets.length;j++)if(wantOf(sets[j],s)===want)info[j]={...info[j],state:'failed',error:why};
        paintSets();drawFailed=why;
        // A group preview keeps no earlier group's pages, page count or sizes; any preview keeps no earlier page count or notes.
        if(x.group!==undefined){groupDocs=new Map();groupPages=null;drawnGroups=undefined;nobody=false;pickGroupPage();paintGroups();}
        else{pages=0;notes='';pickPage();}
        sync();}
      }finally{clearTimeout(waiting);clearTimeout(long);if(mine===serial){stage.removeAttribute('aria-busy');waitSays();}}
    }
    // One save at a time, of the settings and drawn view as they were when Save was chosen (the settings are locked until it
    // ends). An image still drawing when the dialog closes is dropped, never downloaded afterwards.
    // Several sets: each drawn in turn (the preview follows), every page of each, then one PDF or one ZIP with its
    // contents file first. A set that cannot be drawn saves nothing: its row says why and the others say where it stopped.
    const bundle=async()=>{
      const print={...s},runSets=sets.map(x=>({...x})),n=runSets.length,short=phoneQuery.matches,table=print.format==='csv'&&!print.layout,chunk=!table&&(print.page_break==='week'||print.page_break==='month')?print.page_break:null;
      const items:BundleItem[]=[],files:{name:string;data:Uint8Array}[]=[],all:ExportSource[]=[];let i=0,department='';
      const each=grouped(),ids=groupIds(),skipped:string[]=[];let last='',raw:ExportSource[]=[],leavePartial=false;
      const knownCounts:(number|undefined)[]=runSets.map((_,k)=>info[k]?.images);
      const totalImages=()=>Math.max(files.length+1,knownCounts.reduce<number>((a,c)=>a+(c??1),0));
      // One cancellable progress line ("Making images · i of N"), with elapsed clock for Each group.
      const clock=el('span',{'aria-hidden':'true'}),t0=Date.now();
      const tick=()=>{const sec=Math.floor((Date.now()-t0)/1000);clock.textContent=` · ${Math.floor(sec/60)}:${String(sec%60).padStart(2,'0')}`;};
      const timer=each?setInterval(tick,1000):0;let locked:(HTMLButtonElement|HTMLInputElement|HTMLSelectElement)[]=[];
      const say=(current:number)=>{
        if(print.format==='png'){
          go.lastChild!.textContent=each?'Save images':'Saving…';
          if(each)tick();
          showProgress(current,totalImages(),each?runSets[i]?.group_name||'':'',each?clock:undefined);
          return;
        }
        go.lastChild!.textContent=short?'Saving…':`Saving set ${i+1} of ${n}…`;
        summary.textContent=short?`Set ${i+1} of ${n}`:`Saving set ${i+1} of ${n}`;};
      try{
        locked=lockControls();serial++;waitSays();bundling=true;failed='';info=runSets.map((_,k)=>({...info[k],state:'waiting' as const}));
        host.keep?.(print);paintSets();say(1);
        // Wait for any in-flight preview draw on the host to settle before starting bundle draws.
        await hostQueue;
        if(closed)return;
        for(;i<n;i++){
          const x=runSets[i];at=i;info[i]={...info[i],state:'drawing',page:''};paintSets();say(files.length+1);
          const want=wantOf(x,print);
          if(want!==last){const next=await hostDraw({view_id:x.view_id,range:print.range,from:x.from,to:x.to,chunk,table,groups:each,layout:!!print.layout},()=>!closed);if(!next||!next.length||closed)return;raw=next;last=want;}
          drawn='';department||=raw[0]?.department||'';let srcs=withLayout(raw,print.layout,views.length>1);
          if(each){const got=groupSources(raw,x.group!,x.group_name!,ids);
            if(!got){skipped.push(x.group_name!);knownCounts[i]=0;info[i]={...info[i],images:0,days:daysIn(raw),state:'ready',page:''};paintSets();continue;}srcs=got;
            leavePartial||=srcs.some(z=>z.leavePartial);}
          const draft=srcs.some(z=>z.draft),d=daysIn(srcs),start=items.length;info[i]={...info[i],days:d};
          if(print.format==='csv'){const csv=csvNow(srcs);if(!csv)throw new Error('Nothing to list for these days and filters.');
            items.push({view:srcs[0].title||x.name,asked:d.asked,shown:d.shown,page:1,pages:1,draft,ext:'csv'});files.push({name:'',data:new TextEncoder().encode('﻿'+csv)});}
          else if(print.format==='html'){const file=await htmlOf(srcs,print,()=>closed);if(!file)return;items.push({view:srcs[0].title||x.name,asked:d.asked,shown:d.shown,page:1,pages:1,draft,ext:'html'});files.push({name:'',data:new TextEncoder().encode(file)});}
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
        if(print.format==='print'){const laid=await pagesOfAsync(all,print,layoutOpts(()=>closed));if(!laid||closed)return;
          const one=new Set(all.map(z=>z.title)).size===1,on=all.flatMap(z=>z.days?.asked||[]).sort();
          printPdf(laid.doc,print,fileTitle({title:one?all[0].title:all[0].department,period:on.length?dayRange(on[0],on.at(-1)!):all[0].period,draft:all.some(z=>z.draft)},print));close();return;}
        // Every group empty in every range: nothing to save, said where Save is.
        if(each&&!files.length){failed=NOBODY;return;}
        const list=bundleFiles(items,print.include),enc=new TextEncoder();
        if(closed)return;
        download(new Blob([zipStore([{name:list.contentsName,data:enc.encode(list.contents)},...files.map((f,k)=>({...f,name:list.names[k]}))])],{type:'application/zip'}),bundleName(department,items,print.include));
        if(each){const done=groupsSaved(files.length,[...new Set(skipped)]);notify(leavePartial?`${done.text} ${TERMS.leaveIncomplete}`:done.text,leavePartial?'warning':done.tone);}
        else notify(`Saved ${plural(files.length,print.format==='png'?'image':'file')} (.zip)`,'success');
        close();
      }catch(error){
        if(closed)return;
        // Every set drawn and the PDF or ZIP could not be made (too large): no set failed, the summary says why.
        if(i>=n){failed=`Nothing saved · ${(error as Error).message}`;return;}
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
      const locked=lockControls();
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
        serverError=scheduleExportErrorMessage(error);serverFull=error instanceof ApiError&&error.code==='EXPORT_LIMIT';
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
      const print={...s},from=withLayout(sources,s.layout),page=pick,count=pages;let locked:(HTMLButtonElement|HTMLInputElement|HTMLSelectElement)[]=[];
      try{
        locked=lockControls();host.keep?.(print);
        // A paged host draws afresh for the settings as chosen: the text saved as a file, the pages printed.
        if(paged){const out=await paged.pages(print);if(closed)return;
          if(out.text!==undefined)download(new Blob([out.text],{type:'text/plain;charset=utf-8'}),out.name);else if(out.doc)printPdf(out.doc,print);
          close();return;}
        // A draft's file says so in its name, as its page says "Draft, not published"; the CSV's columns stay as they are.
        const src=from[0],name=fileTitle(src,print);
        if(print.format==='html'){const file=await htmlOf(from,print,()=>closed);if(!file)return;download(new Blob([file],{type:'text/html;charset=utf-8'}),name+'.html');}
        else if(print.format==='csv'){const csv=csvNow(from);if(csv&&!closed)download(new Blob(['﻿'+csv],{type:'text/csv'}),name+(leftOfData(from)?' filtered':'')+'.csv');}
        else if(print.format==='print'){
          const laid=await pagesOfAsync(from,print,layoutOpts(()=>closed));if(!laid||closed)return;
          printPdf(laid.doc,print,name);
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
            // The page after it is of the document saved (its count, not a preview's); offered once the save ends.
            if(total>1){notify(`Page ${at} of ${total} saved.`,'success');if(at===pick&&at<total)pick=at+1;return;}
          }
        }
        close();
      }catch(error){if(!closed)notify((error as Error).message,'error',undefined,error);}
      finally{saving=false;if(!closed){for(const c of locked)c.disabled=false;const syncMenu=pendingPresets;pendingPresets=false;pickPage();able();sync();if(syncMenu)redrawMenu();}}
    };
    if(!paged)body.classList.add('export-studio');gallery.hidden=true;
    body.append(el('div',{class:'export-split'},gallery,el('div',{class:'export-left'},serverAlert,setBox,groupSlot,stage,waitBox),form),el('div',{class:'actions export-actions'},saveAs,
      host.publishedSheet?button('Published sheet…',()=>{close();host.publishedSheet!();},'ghost'):'',summary,onePage,el('span',{class:'grow'}),button('Cancel',close,'secondary'),go));
    build();
    requestAnimationFrame(()=>void draw());
    // Saved presets and defaults: a default applies only when this session has not chosen settings yet.
    if(!paged)void reload(true).catch(()=>{/* built-ins still work */});
  });
}
