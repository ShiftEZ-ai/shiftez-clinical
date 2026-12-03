import {get} from './api.js';
import {toLocal} from './dom.js';
import {addDays} from './planner_logic.js';
import type {Context} from './forms.js';
import type {DutyRevisions,Row} from './types.js';

export type Upcoming={duties:Row[];pairs:Record<string,string>};
export type DutyCalendar=DutyRevisions&{events:Row[];pair_names?:Record<string,string>};

/** The signed-in person's next published duties (Home): the next 14 days, else the three months after them read together
 *  (H-22: at most two round trips, not four in sequence; /api/calendar reads up to 31 days at a time, so one read needs a
 *  "next duties" read on the server). Page-scoped: leaving Home aborts them. */
export async function upcoming(ctx:Context,readCalendar:(url:string,initial?:Promise<DutyCalendar>)=>Promise<DutyCalendar>):Promise<Upcoming>{
  const me=ctx.me.person_id!,now=Date.now(),today=toLocal(new Date().toISOString(),ctx.me.organisation.timezone).slice(0,10);
  const path=(start:string,end:string)=>'/api/calendar?'+new URLSearchParams({start,end,person_id:me});
  const result=(data:DutyCalendar):Upcoming=>({
    duties:data.events.filter(e=>e.kind==='duty'&&e.person_id===me&&!e.cancelled&&Date.parse(e.end)>now)
      .sort((a,b)=>a.start.localeCompare(b.start)),pairs:data.pair_names||{}
  });
  const soon=result(await readCalendar(path(today,addDays(today,14))));
  if(soon.duties.length)return soon;
  // Read together, checked in date order: the first current window with a duty wins even if a later read failed.
  const paths=[0,1,2].map(step=>path(addDays(today,14+31*step),addDays(today,14+31*(step+1))));
  const windows=await Promise.allSettled(paths.map(url=>get<DutyCalendar>(url)));
  for(const [index,w] of windows.entries()){
    if(w.status==='rejected')throw w.reason;
    const current=result(await readCalendar(paths[index],Promise.resolve(w.value)));
    if(current.duties.length)return current;
  }
  return soon;
}
