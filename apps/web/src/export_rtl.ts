/** RTL script/locale detection and bidi-isolation helpers for Schedule print and PNG exports.
 *  Pure and deterministic: explicit `dir`, document/container `dir="rtl"`, RTL locale subtag, or predominant
 *  RTL script in exported schedule content (excluding fixed UI chrome like weekday names or generic view titles). */
import {bidi} from './dom.js';
import type {PrintData} from './schedule_print.js';

export type ExportDir='ltr'|'rtl';
export type ExportDirChoice=ExportDir|'auto';

// Strong RTL letters (Hebrew + Arabic blocks, excluding Arabic-Indic/Extended-Arabic-Indic digits U+0660-0669, U+06F0-06F9).
const RTL_LETTER_RE=/[\u0590-\u05FF\u0600-\u065F\u066E-\u06EF\u06FA-\u06FF\u0750-\u077F\u0870-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]/g;
const ARABIC_CHAR_RE=/[\u0600-\u06FF\u0750-\u077F\u0870-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]/;
const LEFT_TO_RIGHT_RE=/[A-Za-z\u00C0-\u024F\u0370-\u052F]/g;
const RTL_LOCALES=new Set(['ar','ckb','dv','fa','he','iw','ku','ps','sd','ug','ur','yi']);
const GENERIC_VIEW_TITLES=new Set(['week','month','people','list','coverage','day','year','schedule']);
const CONTENT_SELECTOR='.pchip-name,.pg-name strong,.sp-group-title strong,.sp-duty-pill,.sp-pill,.wk-group-head strong,.wk-rowhead strong,.wk-rowhead .clamp-2,.ag-what,tbody td';

/** True when `text` contains any Arabic Unicode block character (letters, marks, digits, presentation forms). */
export const hasArabicScript=(text:string):boolean=>ARABIC_CHAR_RE.test(text);

/** True when `lang` (BCP 47 tag, e.g. "ar", "ar-SA", "he") has an RTL primary language subtag. */
export function isRtlLocale(lang:string|null|undefined):boolean{
  if(!lang)return false;
  const subtag=lang.trim().toLowerCase().split(/[-_]/)[0];
  return RTL_LOCALES.has(subtag);
}

/** Deterministic script direction of `text`: 'rtl' when strong RTL letters are present and at least as frequent as left-to-right letters. */
export function detectScriptDirection(text:string):ExportDir{
  const rtl=text.match(RTL_LETTER_RE)?.length||0;
  if(!rtl)return 'ltr';
  const ltr=text.match(LEFT_TO_RIGHT_RE)?.length||0;
  return rtl>=ltr?'rtl':'ltr';
}

export interface ExportDirInput{
  dir?:ExportDirChoice;
  title?:string;
  department?:string;
  view?:HTMLElement|null;
  copy?:HTMLElement|null;
  data?:PrintData;
  documentDir?:string|null;
  locale?:string|null;
}

/** Domain content strings from an export source (names, services, duty types, locations, department, custom view title),
 *  leaving out fixed English UI chrome such as weekday headings or generic view names ("Week", "Month"). */
export function exportContentTexts(input:ExportDirInput):string[]{
  const out:string[]=[];
  const push=(s:string|null|undefined)=>{const v=(s||'').trim();if(v)out.push(v);};
  push(input.department);
  if(input.title&&!GENERIC_VIEW_TITLES.has(input.title.trim().toLowerCase()))push(input.title);
  if(input.data){
    const daySet=input.data.days.length?new Set(input.data.days):null;
    const seenPeople=new Set<string>();
    for(const s of input.data.sessions){
      if(daySet&&!daySet.has(s.day))continue;
      if(s.service_name&&s.service_name!=='No service')push(s.service_name);
      push(s.type_name);
      push(s.location_name);
      for(const p of s.participants)seenPeople.add(p.person_id);
      for(const a of s.proposed_additions||[])seenPeople.add(a.person_id);
    }
    for(const pid of seenPeople)push(input.data.people[pid]?.display_name);
    if(!out.length)for(const p of Object.values(input.data.people))push(p.display_name);
  }else if(input.copy){
    const nodes=input.copy.querySelectorAll(CONTENT_SELECTOR);
    if(nodes.length)nodes.forEach(n=>push(n.textContent));
    else push(input.copy.textContent);
  }
  return out;
}

/** Effective page direction for an exported `.export-page`:
 *  1. Explicit `input.dir` ('rtl' | 'ltr')
 *  2. Explicit `dir="rtl"` on the source view ancestor or document root
 *  3. RTL document locale (`lang="ar"`, etc.)
 *  4. Predominant RTL script in the exported schedule content. */
export function exportDirection(input:ExportDirInput):ExportDir{
  if(input.dir==='rtl'||input.dir==='ltr')return input.dir;
  const viewDir=input.view?.closest?.('[dir]')?.getAttribute('dir')?.trim().toLowerCase();
  if(viewDir==='rtl')return 'rtl';
  const docDir=(input.documentDir!==undefined?input.documentDir:(typeof document!=='undefined'?document.documentElement?.getAttribute('dir'):null))?.trim().toLowerCase();
  if(docDir==='rtl')return 'rtl';
  const locale=input.locale!==undefined?input.locale:(typeof document!=='undefined'?document.documentElement?.getAttribute('lang'):null);
  if(isRtlLocale(locale))return 'rtl';
  return detectScriptDirection(exportContentTexts(input).join(' '));
}

/** Join non-empty display parts with `sep`, isolating each part in its own `<bdi>` so mixed scripts never reorder separators. */
export function bidiParts(parts:readonly (string|null|undefined)[],sep=' · '):(Node|string)[]{
  const kept=parts.filter((p):p is string=>!!p&&!!p.trim());
  const out:(Node|string)[]=[];
  kept.forEach((p,i)=>{if(i)out.push(sep);out.push(bidi(p));});
  return out;
}
