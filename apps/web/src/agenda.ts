import {sessionChanged} from './api.js';
import {departmentTimeZone,departmentToday,el,icon,toLocal} from './dom.js';
import {TIGHT_TURNAROUND_DEFAULT_HOURS,type DutyTurnaround} from './generated.js';
import {addDays} from './planner_logic.js';
import type {Context} from './forms.js';
import type {Row} from './types.js';

export type DutyCalendar={events:Row[];pair_names?:Record<string,string>;input_revision:number;availability_revision:number};
export type Upcoming={duties:Row[];pairs:Record<string,string>};
export type DutySpan={id?:string;assignment_id?:string;source_id?:string;start?:string;end?:string;[key:string]:unknown};

const byStart=(a:Row,b:Row)=>Date.parse(a.start)-Date.parse(b.start);
const roundHours=(hours:number)=>Math.round(Math.max(0,hours)*100)/100;
const defaultKey=(duty:DutySpan,index:number)=>String(duty.id??duty.assignment_id??index);

/** Format an exact non-negative rest-hour duration concisely for 390 px phone rows (e.g. "11.5 h", "16 h"). */
export function formatRestHours(hours:number):string{
  return `${roundHours(hours)} h`;
}

/** Compute exact adjacent rest-hour gaps and consecutive-duty streak lengths for one person's own duties.
 *  Matches apps/api/services/person_workload.py without mutating caller objects. */
export function computeDutyTurnarounds<T extends DutySpan>(
  duties:readonly T[],
  zone:string,
  tightThresholdHours=TIGHT_TURNAROUND_DEFAULT_HOURS,
  keyOf:(duty:T,index:number)=>string=defaultKey,
):Map<string,DutyTurnaround>{
  const rows=duties.map((duty,index)=>({
    key:keyOf(duty,index),
    startMs:Date.parse(String(duty.start)),
    endMs:Date.parse(String(duty.end)),
  })).filter(r=>Number.isFinite(r.startMs)&&Number.isFinite(r.endMs))
    .sort((a,b)=>a.startMs-b.startMs||a.endMs-b.endMs||a.key.localeCompare(b.key));
  const out=new Map<string,DutyTurnaround>();
  if(!rows.length)return out;
  const before=new Map<string,number>();
  let previous:typeof rows[number]|null=null;
  for(const current of rows){
    if(previous!==null)before.set(current.key,roundHours((current.startMs-previous.endMs)/36e5));
    if(previous===null||current.endMs>=previous.endMs)previous=current;
  }
  const after=new Map<string,number>();
  for(let i=0;i<rows.length-1;i++)after.set(rows[i].key,roundHours((rows[i+1].startMs-rows[i].endMs)/36e5));
  const touchedDays=new Set<string>();
  const startDayByKey=new Map<string,string>();
  for(const row of rows){
    const first=toLocal(new Date(row.startMs).toISOString(),zone).slice(0,10);
    const last=toLocal(new Date(Math.max(row.startMs,row.endMs-1)).toISOString(),zone).slice(0,10);
    startDayByKey.set(row.key,first);
    for(let d=first;d<=last;d=addDays(d,1))touchedDays.add(d);
  }
  const sortedDays=[...touchedDays].sort();
  const dayStreak=new Map<string,number>();
  let run:string[]=[];
  const flush=()=>{for(const d of run)dayStreak.set(d,run.length);};
  for(const day of sortedDays){
    if(run.length&&addDays(run[run.length-1],1)!==day){flush();run=[];}
    run.push(day);
  }
  flush();
  for(const row of rows){
    const restBefore=before.has(row.key)?before.get(row.key)!:null;
    const restAfter=after.has(row.key)?after.get(row.key)!:null;
    const streak=dayStreak.get(startDayByKey.get(row.key)!)??1;
    const tight=(restBefore!==null&&restBefore<=tightThresholdHours)||(restAfter!==null&&restAfter<=tightThresholdHours);
    out.set(row.key,{
      rest_before_hours:restBefore,
      rest_after_hours:restAfter,
      consecutive_duty_days:streak,
      tight_turnaround:tight,
    });
  }
  return out;
}

/** Structured rest-gap and consecutive-duty streak text parts for agenda rows and swap offer cards. */
export function turnaroundParts(
  t:DutyTurnaround|null|undefined,
  o:{includeIsolated?:boolean}={},
):{tight:boolean;parts:string[]}|null{
  if(!t)return null;
  // Name the measure once so compact phone rows cannot make a gap look like a
  // clock time or a duty duration.
  const before=t.rest_before_hours!=null?`Rest ${formatRestHours(t.rest_before_hours)} before`:'';
  const after=t.rest_after_hours!=null?`${before?'':'Rest '}${formatRestHours(t.rest_after_hours)} after`:'';
  const days=Math.max(1,Math.round(t.consecutive_duty_days||1));
  const streak=days>=2?`${days} days in a row`:'1 day';
  if(!before&&!after&&days<2)return o.includeIsolated?{tight:false,parts:['No adjacent duties','1 day']}:null;
  return {tight:Boolean(t.tight_turnaround),parts:[before,after,streak].filter(Boolean)};
}

/** Single-line plain-text summary of rest gaps and consecutive-duty streak. */
export function turnaroundWords(t:DutyTurnaround|null|undefined,o:{includeIsolated?:boolean}={}):string{
  const p=turnaroundParts(t,o);
  if(!p)return '';
  return [...(p.tight?['Tight turnaround']:[]),...p.parts].join(' · ');
}

/** Compact, CSP-clean readout element for phone agenda items and staff swap offer cards. */
export function turnaroundNode(
  t:DutyTurnaround|null|undefined,
  cls='',
  o:{includeIsolated?:boolean}={},
):HTMLElement|null{
  const p=turnaroundParts(t,o);
  if(!p)return null;
  const text=[...(p.tight?['Tight turnaround']:[]),...p.parts].join(' · ');
  return el('small',{
    class:['turnaround-meta',p.tight?'tight':'',cls].filter(Boolean).join(' '),
    'data-turnaround':p.tight?'tight':'normal',
  },p.tight?icon('clock'):null,el('span',{},text));
}

/** The windows a list of next duties reads: the coming two weeks, then the three months after them. */
export const upcomingPaths=(person:string,today=departmentToday())=>[[0,14],[14,45],[45,76],[76,107]].map(([from,to])=>
  '/api/calendar?'+new URLSearchParams({start:addDays(today,from),end:addDays(today,to),person_id:person}));
/** Up to `limit` next duties. One duty is usually in the first window: the later ones are read only when it is not. A
 *  list of several nearly always needs the later windows too, so it asks for all four together.
 *  Calendar reads belong to the page. */
export async function upcoming(ctx:Context,limit:number,readCalendar:(path:string)=>Promise<DutyCalendar>):Promise<Upcoming>{
  const me=ctx.me.person_id!,now=Date.now(),today=departmentToday(),zone=ctx.me.organisation?.timezone||departmentTimeZone();
  const [soonPath,...laterPaths]=upcomingPaths(me,today);
  const read=async(path:string):Promise<{all:Row[];future:Row[];pairs:Record<string,string>}>=>{
    const data=await readCalendar(path);
    const own=data.events.filter(e=>e.kind==='duty'&&e.person_id===me&&!e.cancelled);
    return {all:own,future:own.filter(e=>Date.parse(e.end)>now),pairs:data.pair_names||{}};
  };
  const readLater=()=>Promise.allSettled(laterPaths.map(read)),first=read(soonPath),together=limit>1?readLater():null;
  const soon=await first,pairs={...soon.pairs};
  const key=(duty:Row)=>JSON.stringify([duty.source_id,duty.id]);
  const allOwn=new Map(soon.all.map(duty=>[key(duty),duty]));
  const duties=new Map(soon.future.map(duty=>[key(duty),duty]));
  if(duties.size<limit){
    const later=await (together||readLater());
    for(const window of later){
      // A failed window ends the known prefix. A later duty could come after one hidden by that failure.
      if(window.status==='rejected'){if(sessionChanged(window.reason)||!duties.size)throw window.reason;break;}
      for(const duty of window.value.all)if(!allOwn.has(key(duty)))allOwn.set(key(duty),duty);
      for(const duty of window.value.future)if(!duties.has(key(duty)))duties.set(key(duty),duty);
      Object.assign(pairs,window.value.pairs);
      if(duties.size>=limit)break;
    }
  }
  const selected=[...duties.values()].sort(byStart).slice(0,limit);
  const needsClient=selected.some(d=>!d.turnaround);
  const fallback=needsClient?computeDutyTurnarounds([...allOwn.values()],zone,TIGHT_TURNAROUND_DEFAULT_HOURS,key):null;
  return {
    duties:selected.map(duty=>duty.turnaround?{...duty}:{...duty,turnaround:fallback?.get(key(duty))??null}),
    pairs,
  };
}
