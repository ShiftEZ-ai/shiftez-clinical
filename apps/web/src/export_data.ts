// What pages other than the export dialog read of an export: CSV text, who is away, the published source and what a check is worth.
import type {PublishedScheduleSource,ScheduleExportPublished} from './generated.js';

/** Convert a generated PublishedScheduleSource (carrying `sequence` and `in_force_until`) into the export source contract. */
export function publishedExportSource(src:Pick<PublishedScheduleSource,'id'|'sequence'|'in_force_until'> & {archived?:boolean},current=true):ScheduleExportPublished & {archived?:boolean}{
  return {kind:'published',id:src.id,sequence:src.sequence,current,in_force_until:src.in_force_until,archived:src.archived};
}
/** What a spreadsheet could read as a formula: = + - @ after any white space (JavaScript's \s, as Python's strip reads it),
 *  or a tab or line break. Read on the NFKC form, so full-width and small forms count too. */
const FORMULA=/^(?: *[\t\r\n]|(?:(?!\uFEFF)[\s\x1c-\x1f\x85])*[=+\-@])/;
/** One CSV field as a spreadsheet reads it (RFC 4180 quoting; OWASP CSV injection). Formula text, and text that already
 *  looks guarded (formula text behind apostrophes), gains one apostrophe, exactly as the server's safe_cell does
 *  (tests/csv_guard_cases.py); here every cell is text, so a plain number (-5, 3.5) stays a number. A field holding a quote,
 *  comma, semicolon, tab or line break is quoted, so no locale's separator starts a new cell inside it. */
export function csvCell(v:string):string{
  const text=/^-?\d+(?:\.\d+)?$/.test(v)||!FORMULA.test(v.replace(/^'+/,'').normalize('NFKC'))?v:"'"+v;
  return /[",;\t\r\n]/.test(text)?`"${text.replace(/"/g,'""')}"`:text;
}
/** Rows of fields as CSV text: CRLF after every row (the file adds the BOM). */
export const csvText=(rows:string[][])=>rows.map(r=>r.map(csvCell).join(',')).join('\r\n')+'\r\n';
/** Blocking leave on the days asked: person → the days away (a group image says Away alone, never the type). */
export function awayMap(entries:{person_id:string;first:string;last:string}[],days:string[]):Map<string,Set<string>>{
  const out=new Map<string,Set<string>>(),on=[...days].sort();if(!on.length)return out;
  for(const a of entries){if(a.last<on[0]||a.first>on.at(-1)!)continue;
    let m=out.get(a.person_id);if(!m)out.set(a.person_id,m=new Set());
    for(const d of on)if(d>=a.first&&d<=a.last)m.add(d);}
  return out;
}
/** What a draft's check is worth, said beside the mark: '' while it is of the draft as it is now. */
export const checkWorth=(checked:boolean,current:boolean):string=>!checked?'Not checked':current?'':'Check out of date';
/** Said of published days whose live cover could not be read, on screen and on paper: their open places are the stored check's. */
export const PUBLICATION_CHECK='Showing the check from publication';
