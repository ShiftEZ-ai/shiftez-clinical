/** Close sessions whose usual people are away (approved mockup, issue 2474): the server proposes a draft's sessions
 *  whose usual people are all away (GET /api/workspaces/{id}/closure-proposal); the planner reviews, unticks any to
 *  keep, gives one reason and closes the ticked ones with the existing session Close: one change, one Undo. A session
 *  a cover line still counts starts unticked; ticking it stays allowed, and the consequence is said before the confirm. */
import {el,area,field,button,badge,icon,plural,readFailed,table,checkTarget,armed,disabledWhy,inlineCheck,formatDay,formatTime,labelOf} from './dom.js';
import {dateRange,dateValue,lastDayIncluded,setDateValue,lastIncludedDate} from './date_picker.js';
import {dockPanel} from './side_panel.js';
import {get,command} from './api.js';
import {fullNameOf} from './person_label.js';
import {awayReason,type AwayPerson} from './planner_logic.js';
import {checkTree} from './check_tree.js';
import {REASON_LIMITS,type ScheduleSession} from './generated.js';
import type {Context} from './forms.js';
import type {Row} from './types.js';

export const CLOSE_AWAY_LABEL='Close sessions whose usual people are away';
export const CLOSE_AWAY_PUBLISHED='Closing published sessions is an amendment: open a draft first.';

type Line={kind:string;rule_id:string|null;name:string;line:number|null;minimum:number;pooled:boolean};
type Proposed=Pick<ScheduleSession,'start'|'end'|'service_ids'|'assignment_type_id'|'location_id'>&{
  shift_id:string;away:AwayPerson[];required_by:Line[];selected:boolean
};

function lineWords(l:Line){
  const rule=l.name+(l.line==null?'':` · line ${l.line+1}`);
  let label='Duty requirement applies',one='person',many='people';
  switch(l.kind){
    case 'cover': label='Cover rule applies';break;
    case 'staffing': label='Staffing minimum applies';break;
    case 'capability': label='Skill required';one='qualified person';many='qualified people';break;
    case 'supervision': label='Supervision required';one='qualified supervisor';many='qualified supervisors';break;
    case 'leadership': label='Team lead required';one='qualified team lead';many='qualified team leads';break;
  }
  return `${label} · ${rule}: at least ${plural(l.minimum,one,many)}`;
}

/** `focusBack`: the menu button that opened the panel, as drawn now (a close and the page's redraw replace it). */
export function closureProposalPanel(ctx:Context,w:Row,focusBack:()=>HTMLElement|null|undefined){
  const zone=ctx.me.organisation.timezone,last=lastIncludedDate(String(w.ends_on));
  const named=(kind:string,id:string)=>labelOf((ctx.catalogues[kind]||[]).find(r=>r.id===id));
  const person=(id:string)=>fullNameOf(ctx.catalogues.people.find(p=>p.id===id));
  dockPanel({key:'close-away',title:CLOSE_AWAY_LABEL,width:820,onClose:()=>queueMicrotask(()=>focusBack()?.focus()),build:({body,close})=>{
    // Pre-filled with the draft's dates and kept inside them (the server clamps too).
    const from=field('From','date',String(w.starts_on),{required:true,min:String(w.starts_on),max:last});
    const until=field('Until (included)','date',String(w.ends_on),{required:true,min:String(w.starts_on),max:last});lastDayIncluded(until.input);
    const status=el('p',{class:'muted',role:'status','aria-live':'polite'}),list=el('div',{});
    const reason=area('Reason','Usual people away',2);
    reason.input.required=true;reason.input.minLength=REASON_LIMITS.min;reason.input.maxLength=REASON_LIMITS.max;
    inlineCheck(reason,()=>{const v=reason.input.value.trim();return !v?'Give a reason.':v.length<REASON_LIMITS.min?`Give a reason (${REASON_LIMITS.min} characters or more).`:'';});
    const warning=el('p',{id:'close-away-warning'}),actions=el('div',{class:'actions'});
    const foot=el('div',{class:'bulk-foot'},el('div',{class:'grow'},reason.wrap,warning,actions));
    body.append(dateRange('Period',from,until),status,list,foot);
    let rows:Proposed[]=[],filter:''|'ready'|'required'='',serial=0,applying=false;
    const ticked=new Set<string>();
    const required=(r:Proposed)=>r.required_by.length>0;
    function drawSelection(){
      const n=ticked.size,count=plural(n,'session'),kept=rows.filter(r=>ticked.has(r.shift_id)&&required(r));
      const lines=kept.flatMap(r=>r.required_by);
      const words=[
        lines.some(l=>l.kind==='cover'&&!l.pooled)?'Closing this session removes it from its own cover check.':'',
        lines.some(l=>l.kind==='cover'&&l.pooled)?'The rota checks cover across the sessions left open in this group. It reports a must-fix if at least one stays open and their combined cover is below the minimum. If all are closed, this rule reports no gap.':'',
        lines.some(l=>l.kind!=='cover')?'Closing this session removes it from the listed duty requirements.':'',
      ].filter(Boolean).join(' ');
      if(rows.length){
        const summary=`${plural(rows.length,'session has','sessions have')} every usual person away. ${n===1?'1 is':n+' are'} ticked. Nothing closes until you confirm.`
          +(kept.length?` Rules apply to ${plural(kept.length,'selected session')}. ${words}`:'');
        if(status.textContent!==summary)status.textContent=summary;
      }
      warning.textContent=words;warning.hidden=!words;
      const go=button(`Close ${count}`,async()=>{
        if(applying||!reason.input.reportValidity())return;
        applying=true;
        try{await command('shift.action',{workspace_id:w.id,shift_ids:[...ticked],action:'cancel',reason:reason.input.value.trim()},undefined,w.revision);}
        finally{applying=false;drawSelection();}
        close();await ctx.refresh();focusBack()?.focus();
      },'primary',words?{'aria-describedby':warning.id}:{});
      // An empty reason is said on its field (inlineCheck) and holds the primary.
      disabledWhy(go,applying?'Closing sessions…':!n?'Tick at least one session.':reason.input.validationMessage?'Give a reason.':'');
      armed(go,`Confirm close ${count}?`);
      actions.replaceChildren(go);
    }
    function draw(){
      if(!rows.length){status.textContent='No session in this period has every usual person away.';list.replaceChildren();drawSelection();return;}
      const ready=rows.filter(r=>!required(r)),kept=rows.filter(required);
      const tile=(key:'ready'|'required',label:string,count:number,glyph:'check'|'alert',tone:string)=>{
        const b=el('button',{type:'button',class:`bulk-tile ${tone}`,'aria-pressed':String(filter===key)},icon(glyph),el('strong',{},String(count)),el('span',{},label));
        b.addEventListener('click',()=>{filter=filter===key?'':key;draw();});return b;};
      const box=(r:Proposed)=>{const b=el('input',{type:'checkbox',checked:ticked.has(r.shift_id),'aria-label':`Close ${formatDay(r.start,zone)} ${formatTime(r.start,zone)}`,'aria-describedby':'close-away-'+r.shift_id});
        b.addEventListener('change',()=>{if(b.checked)ticked.add(r.shift_id);else ticked.delete(r.shift_id);});return b;};
      // One stacked cell per session (its time, clinic and duty, usual people and any cover line): two columns at every width.
      const cell=(r:Proposed)=>el('div',{id:'close-away-'+r.shift_id},el('strong',{},`${formatDay(r.start,zone)} · ${formatTime(r.start,zone)}–${formatTime(r.end,zone)}`),
        el('div',{class:'muted'},[...r.service_ids.map(id=>named('services',id)),named('assignment_types',r.assignment_type_id),named('locations',r.location_id)].join(' · ')),
        ...r.away.map(a=>el('div',{},`${person(a.person_id)} — ${awayReason(a)}`)),
        ...r.required_by.map(l=>el('div',{},badge(lineWords(l),'warn'))));
      const group=(title:string,items:Proposed[],all?:HTMLInputElement)=>{
        const boxes=items.map(box);
        const grid=table([all?checkTarget(all):el('span',{class:'sr-only'},'Close'),'Session'],items.map((r,i)=>[checkTarget(boxes[i]),cell(r)]));
        if(all)checkTree(all,boxes);
        return el('section',{},el('h3',{},`${title} (${items.length})`),grid);};
      // Select all covers the Ready rows only: it never ticks a still-required session.
      const all=ready.length?el('input',{type:'checkbox','aria-label':`Select all ${plural(ready.length,'ready session')}`}) as HTMLInputElement:undefined;
      list.replaceChildren(el('div',{class:'bulk-tiles',role:'group','aria-label':'Show sessions'},tile('ready','Ready to close',ready.length,'check','ok'),tile('required','Rules apply',kept.length,'alert','warn')),
        ...(filter!=='required'&&ready.length?[group('Ready to close',ready,all)]:[]),
        ...(filter!=='ready'&&kept.length?[group('Rules apply',kept)]:[]));
      drawSelection();
    }
    async function read(){
      const mine=++serial;rows=[];ticked.clear();list.replaceChildren();drawSelection();
      const a=dateValue(from.input),b=dateValue(until.input);
      if(!from.input.checkValidity()||!until.input.checkValidity()||a>=b){
        status.textContent='Choose a period within the draft.';return;
      }
      status.textContent='Reading sessions…';
      try{
        const whole=a===w.starts_on&&b===w.ends_on;
        const value=await get<{ends_on:string;sessions:Proposed[]}>(`/api/workspaces/${encodeURIComponent(String(w.id))}/closure-proposal?starts_on=${encodeURIComponent(a)}&ends_on=${encodeURIComponent(b)}`,{fresh:true});
        if(mine!==serial)return;
        if(whole&&value.ends_on<w.ends_on){
          from.input.max=until.input.max=lastIncludedDate(value.ends_on);
          setDateValue(until.input,value.ends_on);until.input.dispatchEvent(new Event('input'));
        }
        rows=value.sessions;for(const r of rows)if(r.selected&&!required(r))ticked.add(r.shift_id);draw();
      }catch(e){if(mine!==serial)return;status.textContent='';list.replaceChildren(readFailed('sessions',e,()=>void read()));}
    }
    // Select all dispatches a change for each checkbox. Draw once after the whole selection has changed.
    let drawing=false;
    list.addEventListener('change',()=>{if(!drawing){drawing=true;queueMicrotask(()=>{drawing=false;drawSelection();});}});
    reason.input.addEventListener('input',drawSelection);
    for(const f of [from,until])f.input.addEventListener('change',()=>void read());
    void read();
  }});
}
