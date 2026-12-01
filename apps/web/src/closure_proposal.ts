/** Close sessions whose usual people are away (approved mockup, issue 2474): the server proposes a draft's sessions
 *  whose usual people are all away (GET /api/workspaces/{id}/closure-proposal); the planner reviews, unticks any to
 *  keep, gives one reason and closes the ticked ones with the existing session Close: one change, one Undo. A session
 *  a cover line still counts starts unticked; ticking it stays allowed, and the consequence is said before the confirm. */
import {el,area,field,button,badge,icon,plural,readFailed,emptyLine,table,checkTarget,armed,disabledWhy,inlineCheck,formatDay,formatTime,labelOf} from './dom.js';
import {dateRange,lastDayIncluded,shiftDay} from './date_picker.js';
import {dockPanel} from './side_panel.js';
import {get,command} from './api.js';
import {fullNameOf} from './person_label.js';
import {awayReason} from './planner_logic.js';
import {checkTree} from './check_tree.js';
import {REASON_LIMITS} from './generated.js';
import type {Context} from './forms.js';
import type {Row} from './types.js';

export const CLOSE_AWAY_LABEL='Close sessions whose usual people are away';
export const CLOSE_AWAY_PUBLISHED='Closing published sessions is an amendment: open a draft first.';

type Line={rule_id:string;name:string;minimum?:number|null;pooled:boolean};
type Proposed={shift_id:string;start:string;end:string;service_ids:string[];assignment_type_id:string;away:Row[];required_by:Line[];selected:boolean};

const lineWords=(l:Line)=>l.minimum?`${l.name}: at least ${plural(l.minimum,'person','people')}`:l.name;

/** `focusBack`: the menu button that opened the panel, as drawn now (a close and the page's redraw replace it). */
export function closureProposalPanel(ctx:Context,w:Row,focusBack:()=>HTMLElement|null|undefined){
  const zone=ctx.me.organisation.timezone,last=shiftDay(String(w.ends_on),-1);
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
    const actions=el('div',{class:'actions'}),foot=el('div',{class:'bulk-foot'},reason.wrap,actions);
    body.append(dateRange('Period',from,until),status,list,foot);
    let rows:Proposed[]=[],filter:''|'ready'|'required'='',serial=0;const ticked=new Set<string>();
    const required=(r:Proposed)=>r.required_by.length>0;
    function summary(){
      const chosen=rows.filter(r=>ticked.has(r.shift_id)),kept=chosen.filter(required);
      if(!rows.length)return 'No session in this period has every usual person away.';
      let words=`${plural(rows.length,'session has','sessions have')} every usual person away. ${chosen.length===1?'1 is':chosen.length+' are'} ticked. Nothing closes until you confirm.`;
      if(kept.length)words+=` ${kept.length} still required`+consequence(kept,':');
      return words;
    }
    // What closing a still-required session means (Design, 13:06Z), said in the summary and the confirm: a pooled line
    // still counts the clinic's other open sessions; a per-session line leaves every check with its session.
    function consequence(kept:Proposed[],lead:string){
      const pooled=kept.filter(r=>r.required_by.some(l=>l.pooled)),silent=kept.length-pooled.length;
      const lines=[...new Set(pooled.flatMap(r=>r.required_by.filter(l=>l.pooled).map(l=>l.name)))].join(', ');
      return (pooled.length?`${lead} closing it leaves ${lines} short, and the check will list it as must-fix.`:'.')
        +(silent?' Closing it takes the session out of every check, so nothing else will warn about this cover.':'');
    }
    function drawFoot(){
      const n=ticked.size,kept=rows.filter(r=>ticked.has(r.shift_id)&&required(r)).length;
      const go=button(`Close ${plural(n,'session')}`+(kept?` · ${kept} still required`:''),async()=>{
        if(!reason.input.reportValidity())return;
        await command('shift.action',{workspace_id:w.id,shift_ids:[...ticked],action:'cancel',reason:reason.input.value.trim()},undefined,w.revision);
        close();await ctx.refresh();focusBack()?.focus();
      },'primary');
      // An empty reason is said on its field (inlineCheck) and holds the primary.
      disabledWhy(go,!n?'Tick at least one session.':reason.input.validationMessage?'Give a reason.':'');
      const keptRows=rows.filter(r=>ticked.has(r.shift_id)&&required(r));
      armed(go,`Confirm close ${n}?`+(kept?` ${kept===1?'1 is':kept+' are'} still required`+consequence(keptRows,':'):''));
      actions.replaceChildren(go);
    }
    function draw(){
      status.textContent=summary();
      if(!rows.length){status.textContent='';list.replaceChildren(emptyLine(summary()));drawFoot();return;}
      const ready=rows.filter(r=>!required(r)),kept=rows.filter(required);
      const tile=(key:'ready'|'required',label:string,count:number,glyph:'check'|'alert',tone:string)=>{
        const b=el('button',{type:'button',class:`bulk-tile ${tone}`,'aria-pressed':String(filter===key)},icon(glyph),el('strong',{},String(count)),el('span',{},label));
        b.addEventListener('click',()=>{filter=filter===key?'':key;draw();});return b;};
      const box=(r:Proposed)=>{const b=el('input',{type:'checkbox',checked:ticked.has(r.shift_id),'aria-label':`Close ${formatDay(r.start,zone)} ${formatTime(r.start,zone)}`}) as HTMLInputElement;
        b.addEventListener('change',()=>{if(b.checked)ticked.add(r.shift_id);else ticked.delete(r.shift_id);status.textContent=summary();drawFoot();});return b;};
      // One stacked cell per session (its time, clinic and duty, usual people and any cover line): two columns at every width.
      const cell=(r:Proposed)=>el('div',{},el('strong',{},`${formatDay(r.start,zone)} · ${formatTime(r.start,zone)}–${formatTime(r.end,zone)}`),
        el('div',{class:'muted'},[...r.service_ids.map(id=>named('services',id)),named('assignment_types',r.assignment_type_id)].join(' · ')),
        ...r.away.map(a=>el('div',{},`${person(String(a.person_id))} — ${awayReason(a,true)}`)),
        ...r.required_by.map(l=>el('div',{},badge(`Still required · ${lineWords(l)}`,'warn'))));
      const group=(title:string,items:Proposed[],all?:HTMLInputElement)=>{
        const boxes=items.map(box);
        const grid=table([all?checkTarget(all):el('span',{class:'sr-only'},'Close'),'Session'],items.map((r,i)=>[checkTarget(boxes[i]),cell(r)]));
        if(all)checkTree(all,boxes);
        return el('section',{},el('h3',{},`${title} (${items.length})`),grid);};
      // Select all covers the Ready rows only: it never ticks a still-required session.
      const all=ready.length?el('input',{type:'checkbox','aria-label':`Select all ${plural(ready.length,'ready session')}`}) as HTMLInputElement:undefined;
      list.replaceChildren(el('div',{class:'bulk-tiles',role:'group','aria-label':'Show sessions'},tile('ready','Ready to close',ready.length,'check','ok'),tile('required','Still required',kept.length,'alert','warn')),
        ...(filter!=='required'&&ready.length?[group('Ready to close',ready,all)]:[]),
        ...(filter!=='ready'&&kept.length?[group('Still required',kept)]:[]));
      drawFoot();
    }
    async function read(){
      const mine=++serial;status.textContent='Reading sessions…';
      try{
        const value=await get<{sessions:Proposed[]}>(`/api/workspaces/${encodeURIComponent(String(w.id))}/closure-proposal?starts_on=${encodeURIComponent(from.input.value)}&ends_on=${encodeURIComponent(until.input.value)}`,{fresh:true});
        if(mine!==serial)return;
        rows=value.sessions;ticked.clear();for(const r of rows)if(r.selected)ticked.add(r.shift_id);draw();
      }catch(e){if(mine!==serial)return;rows=[];ticked.clear();status.textContent='';list.replaceChildren(readFailed('sessions',e,()=>void read()));drawFoot();}
    }
    // inlineCheck sets the field's message first (it listens earlier), so the primary reads it as now.
    reason.input.addEventListener('input',drawFoot);
    for(const f of [from,until])f.input.addEventListener('change',()=>{if(from.input.value&&until.input.value&&from.input.value<until.input.value)void read();});
    void read();
  }});
}
