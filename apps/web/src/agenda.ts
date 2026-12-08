import {sessionChanged} from './api.js';
import {toLocal} from './dom.js';
import {addDays} from './planner_logic.js';
import type {Context} from './forms.js';
import type {Row} from './types.js';

export type DutyCalendar={events:Row[];pair_names?:Record<string,string>;input_revision:number;availability_revision:number};
export type Upcoming={duties:Row[];pairs:Record<string,string>};

const byStart=(a:Row,b:Row)=>Date.parse(a.start)-Date.parse(b.start);
/** Read the next 14 days first, then up to three more 31-day windows together when the caller needs more duties.
 *  Calendar reads belong to the page. */
export async function upcoming(ctx:Context,limit:number,readCalendar:(path:string)=>Promise<DutyCalendar>):Promise<Upcoming>{
  const me=ctx.me.person_id!,now=Date.now(),today=toLocal(new Date(now).toISOString(),ctx.me.organisation.timezone).slice(0,10);
  const read=async(start:string,end:string):Promise<Upcoming>=>{
    const data=await readCalendar('/api/calendar?'+new URLSearchParams({start,end,person_id:me}));
    return {duties:data.events.filter(e=>e.kind==='duty'&&e.person_id===me&&!e.cancelled&&Date.parse(e.end)>now),
      pairs:data.pair_names||{}};
  };
  const soon=await read(today,addDays(today,14)),pairs={...soon.pairs};
  const key=(duty:Row)=>JSON.stringify([duty.source_id,duty.id]);
  const duties=new Map(soon.duties.map(duty=>[key(duty),duty]));
  if(duties.size<limit){
    const later=await Promise.allSettled([0,1,2].map(step=>read(addDays(today,14+31*step),addDays(today,14+31*(step+1)))));
    for(const window of later){
      // A failed window ends the known prefix. A later duty could come after one hidden by that failure.
      if(window.status==='rejected'){if(sessionChanged(window.reason)||!duties.size)throw window.reason;break;}
      for(const duty of window.value.duties)if(!duties.has(key(duty)))duties.set(key(duty),duty);
      Object.assign(pairs,window.value.pairs);
      if(duties.size>=limit)break;
    }
  }
  return {duties:[...duties.values()].sort(byStart).slice(0,limit),pairs};
}
