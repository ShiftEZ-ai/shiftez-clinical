import {request} from './api.js';
import {button,disabledWhy,el,field,formatDay,formatTime,inlineCheck,note,opens,popover,segmented,toLocal,type Field} from './dom.js';
import {unsaved} from './double_booking.js';
import {dateValue,setDateValue,shiftDay,weekday} from './date_picker.js';
import type {DutySeriesDefinition,SeriesDay,SeriesOverlapPreview,TimeResolveResult} from './generated.js';

type Issue=NonNullable<TimeResolveResult['unresolved']>;
const issueWords=(issue:Issue)=>issue.time+(issue.kind==='ambiguous'?' happens twice':' doesn’t exist');
const choiceError=(issue:Issue)=>issue.kind==='ambiguous'?`Choose which ${issue.time}.`:'Choose a time that exists.';

// Ordinary duties use the organisation zone; existing series keep their own zone.
function clockField(f:Field,initial?:string,locked=false,seriesId?:string,dayLabel:(day:string)=>string=formatDay){
  if(locked&&initial)return {read:async()=>initial,order:(_message:string,_offer?:HTMLElement)=>{}};
  const {input,wrap}=f,shown=el('div',{'aria-live':'polite'}),offered=el('div',{'aria-live':'polite'}),time=wrap.querySelector<HTMLInputElement>('.datetime-box input[role=spinbutton]')!;
  const choice=el('input',{type:'hidden',value:initial?String(Date.parse(initial)):''});
  wrap.append(choice,shown,offered);
  const original=dateValue(input);
  let suggested:{local:string;instant:string}|undefined;
  const priorStamp=()=>suggested?.instant||(dateValue(input)===original?initial:undefined);
  let local:string|undefined,answer:TimeResolveResult|undefined,pending:Promise<void>|undefined,selected:string|undefined,problem='';
  let orderError='';
  const validate=inlineCheck(f,()=>problem||orderError);
  const described=[time.getAttribute('aria-describedby'),input.getAttribute('aria-describedby')].filter(Boolean).join(' ');
  if(described)time.setAttribute('aria-describedby',described);
  const changed=()=>input.dispatchEvent(new Event('change',{bubbles:true}));
  const exact=()=>answer?.instant||selected;
  const paint=()=>{
    const issue=answer?.unresolved;shown.replaceChildren();problem=issue&&!exact()?choiceError(issue):'';
    validate();
    if(!issue)return;
    const warning=note(`Clocks go ${issue.kind==='ambiguous'?'back':'forward'} on ${dayLabel(issue.date)}, so ${issueWords(issue)}.`,'warning');
    if(issue.kind==='ambiguous'){
      const options=issue.choices.map((c,i):[string,string]=>[c.instant,`${i?'Second':'First'} ${issue.time} (UTC${c.utc_offset})`]);
      warning.append(segmented(time.getAttribute('aria-label')+' · '+dayLabel(issue.date)+' · Choose which '+issue.time,options,selected||null,v=>{
        selected=v;problem='';validate();choice.value=String(Date.parse(v));choice.dispatchEvent(new Event('input',{bubbles:true}));changed();
      },{activation:'manual'}));
    }else{
      const r=issue.replacement;
      warning.append(el('div',{class:'actions'},button('Use '+(r.date===issue.date?'':dayLabel(r.date)+' ')+r.time,()=>{
        setDateValue(input,r.date+'T'+r.time);suggested={local:dateValue(input),instant:r.instant};input.dispatchEvent(new Event('input',{bubbles:true}));changed();time.focus();
      },'primary'),button('Enter another time',()=>{time.focus();time.select();})));
    }
    shown.append(warning);
  };
  function refresh(){
    const value=dateValue(input);
    if(suggested?.local!==value)suggested=undefined;
    if(local===value)return pending;
    local=value;problem='';orderError='';validate();answer=undefined;selected=undefined;pending=undefined;shown.replaceChildren();
    if(!value)return;
    const read=request<TimeResolveResult>('/api/time/resolve?'+new URLSearchParams({include_unresolved:'true',local:value,...(seriesId?{series_id:seriesId}:{})}));
    const work:Promise<void>=read.then(r=>{
      if(pending!==work||dateValue(input)!==value)return;
      answer=r;
      const prior=priorStamp();
      if(prior&&r.unresolved?.kind==='ambiguous'){
        const saved=Date.parse(prior);selected=r.unresolved.choices.find(c=>Math.floor(Date.parse(c.instant)/60000)===Math.floor(saved/60000))?.instant;
      }
      paint();
    }).catch(e=>{
      if(pending!==work||dateValue(input)!==value)return;
      local=undefined;shown.replaceChildren(note((e as Error).message,'warning'));
    });
    pending=work;return work;
  }
  for(const event of ['input','change'])input.addEventListener(event,()=>void refresh());
  void refresh();
  const read=async()=>{
    const value=dateValue(input);await refresh();
    const stamp=exact();
    if(!stamp||value!==dateValue(input)||local!==value)throw new Error(problem||'Check the session time again.');
    const prior=priorStamp();
    if(prior&&Math.floor(Date.parse(stamp)/60000)===Math.floor(Date.parse(prior)/60000))return prior;
    return stamp;
  };
  return {read,order(message:string,offer?:HTMLElement){orderError=message;validate();offered.replaceChildren(...(offer?[offer]:[]));}};
}

export function clockRange(start:Field,end:Field,prior?:{start?:string|null;end?:string|null},locked=false,seriesId?:string,dayLabel:(day:string)=>string=formatDay){
  const from=clockField(start,prior?.start||undefined,locked,seriesId,dayLabel),until=clockField(end,prior?.end||undefined,locked,seriesId,dayLabel);
  let generation=0;
  const order='The session must end after it starts.';
  /** A night duty typed as "20:00 to 07:00" on one day: the end is meant on the next one, and one press puts it there. */
  const nextDay=()=>{const [day,time]=dateValue(end.input).split('T'),next=shiftDay(day,1);
    if(day!==dateValue(start.input).slice(0,10)||end.input.max&&next>end.input.max.slice(0,10)||end.input.readOnly||end.input.disabled)return undefined;
    return button(`Ends the next day · ${dayLabel(next)}`,()=>{setDateValue(end.input,next+'T'+time);
      end.input.dispatchEvent(new Event('input',{bubbles:true}));end.input.dispatchEvent(new Event('change',{bubbles:true}));end.input.focus();},'secondary small');};
  async function read(){
    const version=generation,values=[dateValue(start.input),dateValue(end.input)];
    const [a,b]=await Promise.all([from.read(),until.read()]);
    if(version!==generation||values[0]!==dateValue(start.input)||values[1]!==dateValue(end.input))throw new Error('Check the session times again.');
    if(Date.parse(a)>=Date.parse(b)&&!(a===prior?.start&&b===prior?.end)){until.order(order,nextDay());throw new Error(order);}
    until.order('');
    return {start:a,end:b};
  }
  const check=()=>{generation++;until.order('');void read().catch(()=>{});};
  for(const f of [start,end])for(const event of ['input','change'])f.input.addEventListener(event,check);
  check();return read;
}

export type ClockCorrections=NonNullable<DutySeriesDefinition['time_overrides']>;
const hoursFor=(days:SeriesDay[],day:string)=>days.find(d=>d.weekday===weekday(day));
const signature=(d?:SeriesDay)=>d?d.start_time+'/'+d.end_time:'';

// Corrections belong to a date and its original clock pattern. Editing one weekday preserves every other day's choices.
export function seriesClockEditor(form:HTMLFormElement,zone:string,days:()=>SeriesDay[],initial:ClockCorrections,seriesId:string|undefined,exclude:(day:string)=>void,proposal:(choices?:ClockCorrections)=>Record<string,unknown>){
  const overrides:ClockCorrections={...initial},patterns=new Map(Object.keys(initial).map(day=>[day,signature(hoursFor(days(),day))]));
  const values=()=>Object.fromEntries(Object.entries(overrides).filter(([day])=>{
    const hours=hoursFor(days(),day);return !hours||patterns.get(day)===signature(hours);
  }));
  const box=el('section',{class:'span-2','aria-label':'Occurrence times'});let previous='',blocked='',focusDay='';
  const reason=(text:string)=>{
    if(text===blocked)return;blocked=text;
    form.dataset.submitReason=text;
    const submit=form.querySelector<HTMLButtonElement>('button[type=submit]');
    if(submit&&!submit.hasAttribute('aria-busy'))disabledWhy(submit,text);
  };
  function choose(trigger:HTMLElement,day:string,issues:SeriesOverlapPreview['unresolved_times'],dayLabel:(day:string)=>string){
    const hours=hoursFor(days(),day);if(!hours)return;
    const pattern=signature(hours),prior={...values()[day]};
    for(const issue of issues||[])delete prior[issue.field];
    const overnight=hours.end_time==='24:00'||hours.end_time<hours.start_time;
    const a=day+'T'+hours.start_time,b=(overnight?shiftDay(day,1):day)+'T'+(hours.end_time==='24:00'?'00:00':hours.end_time);
    popover(trigger,(panel,close)=>{
      const start=field('Occurrence start','datetime-local',prior.start?toLocal(prior.start,zone):a,{required:true});
      const end=field('Occurrence end','datetime-local',prior.end?toLocal(prior.end,zone):b,{required:true});
      const read=clockRange(start,end,prior,false,seriesId,dayLabel),error=el('div',{'aria-live':'polite'});
      panel.append(el('strong',{},dayLabel(day)),start.wrap,end.wrap,error,button('Apply time',async()=>{
        try{
          const stamps=await read();
          if(!panel.isConnected)return;
          if(pattern!==signature(hoursFor(days(),day)))throw new Error('The weekly hours changed. Open this date again.');
          const body=JSON.stringify(proposal({...values(),[day]:stamps}));
          const result=await request<SeriesOverlapPreview>('/api/series/preview?clock_editor=true',{method:'POST',body});
          if(!panel.isConnected)return;
          const current=await read();
          if(!panel.isConnected)return;
          if(current.start!==stamps.start||current.end!==stamps.end||body!==JSON.stringify(proposal({...values(),[day]:stamps})))
            throw new Error('The times changed. Check them again.');
          if(result.invalid_duration_dates?.includes(day)||result.unresolved_times?.some(i=>i.occurrence_on===day))
            throw new Error([result.invalid_duration_reasons?.[day]||'These times do not fit the duty type.','Adjust the start or end, or exclude the date.'].join(' '));
          const evaluated=result.occurrences.find(o=>o.occurrence_on===day);
          if(!evaluated||Date.parse(evaluated.start)!==Date.parse(stamps.start)||Date.parse(evaluated.end)!==Date.parse(stamps.end))
            throw new Error('This occurrence was not checked with those times. Review the current pattern.');
          focusDay=day;overrides[day]=stamps;patterns.set(day,pattern);
          close();form.dispatchEvent(new Event('change',{bubbles:true}));
        }catch(e){error.replaceChildren(note((e as Error).message,'warning'));}
      },'primary'));
    },{label:'Choose time for '+dayLabel(day),edits:true});
  }
  function draw(p?:SeriesOverlapPreview){
    if(!p){previous='';if(blocked)reason('Check the occurrence times before saving.');box.replaceChildren();return;}
    const chosen=values(),issues=p.unresolved_times||[],invalid=p.invalid_duration_dates||[];
    const clockDates=new Set(issues.map(i=>i.occurrence_on)),dates=new Set([...clockDates,...invalid]),n=clockDates.size;
    const summary=[n?`${n} ${n===1?'date falls':'dates fall'} on a clock change. Choose a time for each or exclude it.`:'',
      invalid.length?'Some dates do not fit the duty type. Change the weekly hours or exclude them.':''].filter(Boolean).join(' ');
    reason(summary);
    const saved=new Set(p.conflicts.filter(c=>!unsaved(c,'this')).map(c=>c.occurrence_on||c.date));
    const key=JSON.stringify([p.occurrences,issues,invalid,p.invalid_duration_reasons,chosen,[...saved]]);
    if(key===previous)return;previous=key;
    const list=el('ul',{class:'impact-list'});
    const occurrences=new Map(p.occurrences.map(o=>[o.occurrence_on,o]));
    const daysShown=[...new Set([...occurrences.keys(),...dates])].sort();
    const spansYears=daysShown[0]?.slice(0,4)!==daysShown.at(-1)?.slice(0,4);
    const dayLabel=(day:string)=>formatDay(day,zone,spansYears);
    for(const day of daysShown){
      const own=issues.filter(i=>i.occurrence_on===day),row=occurrences.get(day),affected=dates.has(day);
      const words=own.length?[...new Set(own.map(i=>(day===i.time.date?'':i.field+' time '+dayLabel(i.time.date)+' ')+issueWords(i.time)))].join(' · '):invalid.includes(day)?(p.invalid_duration_reasons?.[day]||'This date does not fit the duty type.')+' Change the weekly hours or exclude this date.'
        :row?`${formatTime(row.start,zone)}–${formatTime(row.end,zone)}`
        :'';
      const line=el('li',{class:affected?'notice warning':''},el('span',{},`${dayLabel(day)} · ${words}`));
      if(own.length||chosen[day]){
        const edit:HTMLButtonElement=opens(button('Choose time…',()=>choose(edit,day,own,dayLabel),'secondary small',{'aria-label':'Choose time… '+dayLabel(day),'data-day':day}),'dialog');line.append(' ',edit);
      }
      if(affected||chosen[day]){
        if(saved.has(day))line.append(' ',el('span',{class:'muted'},'Saved session: close it on its rota.'));
        else line.append(' ',button('Exclude date',()=>exclude(day),'secondary small',{'aria-label':'Exclude date '+dayLabel(day)}));
      }
      list.append(line);
    }
    const details=el('details',{open:!!dates.size||Object.keys(chosen).length>0||box.querySelector('details')?.open},el('summary',{},'Occurrence times'),list);
    box.replaceChildren(...(summary?[note(summary,'warning')]:[]),details);
    if(focusDay){
      if(document.activeElement===document.body||box.contains(document.activeElement))box.querySelector<HTMLElement>(`[data-day="${focusDay}"]`)?.focus();
      focusDay='';
    }
  }
  return {box,values,draw};
}
