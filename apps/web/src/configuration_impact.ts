import {probeValidity,el,button,icon,iconButton,popover,note,notify,table,plural,formatDate,formatTime,departmentTimeZone,area,formDialog} from './dom.js';
import {request,command} from './api.js';
import type {Command,CatalogueConflictDetails,TimelineConflict} from './generated.js';
import {routeHash} from './routes.js';
import {busyAs} from './loading.js';
import {dockPanel} from './side_panel.js';
import type {Row} from './types.js';

export type Impact={count?:number;sessions?:Row[]};
export type Impacts={published_impact?:Impact;draft_impact?:Impact;cover_limited?:boolean};
type SavedConfiguration=CatalogueConflictDetails & Row & Impacts & {staffing_proposal?:unknown;message?:string};
type PreviewBinding={source_fingerprint:string;staffing_approval_required?:boolean};

export function coverLines(r:Impacts, zone=departmentTimeZone(), committed=false){
  // SW-24: name the person once and show each duty and its time. Extra rows open in place.
  const part=(g:Impact|undefined,one:string,many:string,draft=false)=>{const list=g?.sessions||[],n=Number(g?.count||list.length);if(!n)return [];
    const who=new Set(list.map(x=>x.person).filter(Boolean)),only=who.size===1?[...who][0]:'';
    const items=list.map((x,i)=>el('li',{hidden:i>=10},[draft?x.rota_name:'',only?'':x.person,x.type,x.start?`${formatDate(String(x.start),zone)} ${formatTime(String(x.start),zone)}`:''].filter(Boolean).join(' · ')));
    const rest=el('li',{class:'muted'}),more=list.length>10?button(`Show ${list.length-10} more`,()=>{items.forEach(x=>{x.hidden=false;});more!.parentElement!.remove();},'link-button'):null;
    if(more)rest.append(more);else if(n>list.length)rest.textContent=`${n-list.length} more`;
    return [note(`${only?only+'’s ':''}${plural(n,one,many)} ${committed?'affected.':'would need cover:'}`,'warning'),el('ul',{class:'impact-list'},...items,...(rest.childNodes.length?[rest]:[]))];};
  const lines=[...part(r.published_impact,'published duty','published duties'),...part(r.draft_impact,'duty in a draft','duties in drafts',true)];
  // SW3-D-27: nothing affected is said too (an empty preview read as not worked out).
  if(r.cover_limited)return [...lines,note('This preview can only show duties on your schedule.','info')];
  return lines.length?lines:[note('No duties need cover.','info')];
}

/** Format a credential save's published-impact notice (shared by grant.create, grant.revoke, grant.update_dates,
 *  eligibility.end and eligibility.update_dates). */
export function publishedImpactDetails(message:string,result?:Impacts,kind:'grant'|'eligibility'='grant'){
  const list=result?.published_impact?.sessions||[],hit=Number(result?.published_impact?.count||list.length||0);
  const duties=plural(hit,'published duty','published duties');
  const impact=kind==='grant'?`${duties} affected.`:`${duties} now need${hit===1?'s':''} cover.`;
  return {hit,text:hit?`${message} ${impact} The coordinators are told.`:message,tone:(hit?'warning':'success') as 'warning'|'success',
    hasPanel:kind==='grant'&&list.length>0};
}
/** Announce a credential change and, for grants with affected published duties, offer the shared docked panel. */
export function notifyPublishedImpact(message:string,result?:Impacts,kind:'grant'|'eligibility'='grant',zone=departmentTimeZone()){
  const {text,tone,hasPanel}=publishedImpactDetails(message,result,kind);
  const next=hasPanel&&result?{label:'View affected duties',run:()=>dockPanel({key:'affected-duties',title:'Affected published duties',
    build:({body})=>{body.append(...coverLines(result,zone,true));}})}:undefined;
  notify(text,tone,undefined,undefined,next,{undoOnWarning:true});
}

export function coverConfirmation(title:string,description:string,label:string,read:(reason:string)=>Command,onSaved:(result:Row)=>void|Promise<void>){
  return formDialog(title,description,form=>{
    const reason=area('Reason','');reason.input.required=true;reason.input.minLength=3;reason.input.maxLength=500;
    form.append(reason.wrap);
    let result:Row|undefined;
    const save=configurationImpact(form,()=>read(reason.input.value.trim()),undefined,undefined,reply=>{result=reply;});
    return async()=>{await save();if(result)await onSaved(result);};
  },label);
}

/** Findings counted once per cause: the same code AND explanation (one code can carry different explanations, e.g.
 *  "Morning cover" and "Night cover"), within `by` (a rota), most frequent first. */
export function groupCauses<F extends {code?:string|null;message:string}>(found:F[],by:(f:F)=>string=()=>''):{f:F;n:number}[]{
  const causes=new Map<string,{f:F;n:number}>();
  for(const f of found){const k=JSON.stringify([by(f),f.code||'',f.message]),c=causes.get(k);if(c)c.n++;else causes.set(k,{f,n:1});}
  return [...causes.values()].sort((a,b)=>b.n-a.n);
}
/** A rotation saved over leave (allowed, but a clash): the save says so, explains it and opens the Programmes timeline,
 *  where the clash is drawn and the leave or the rotation can be moved. One message for the whole save. */
function leaveClashes(found:TimelineConflict[]){
  if(!found.length)return;
  const said=[...new Set(found.map(f=>f.message))];
  notify(`Saved with ${plural(found.length,'leave clash','leave clashes')}: ${said.join(' ')} The rotation and the leave both stay; move one of them on the Programmes timeline.`,
    'warning',{label:'Open timeline',run:()=>{location.hash=routeHash('programmes',['board']);}});
}

/** Adds an explicit read-only impact step. The exact form values are bound on apply.
 *  `read` may return several commands (the same record for many people): each is previewed and saved with its own
 *  fingerprint, in turn, and `names` labels each one in the preview. `finalize` adds what only the save carries (a
 *  recurring session's double-booking acknowledgement), so it never changes the previewed values. */
export function configurationImpact(form:HTMLFormElement,read:()=>Command|Command[],names?:()=>string[],finalize:(c:Command)=>Command=c=>c,onSaved?:(result:SavedConfiguration)=>void,series?:{confirmed:(token:string)=>Promise<boolean>;refused:(error:unknown)=>boolean}){
  const output=el('div',{class:'configuration-impact-output','aria-live':'polite'});
  const many=()=>{const r=read();return Array.isArray(r)?r:[r];};
  let captured='',previews:PreviewBinding[]=[],harmless=false;
  const show=(result:any,into:HTMLElement)=>{
    if(result.cover_preview&&result.published_impact)into.append(...coverLines(result));
    if(result.staffing_approval_required)
      into.append(note('This change reduces a staffing limit. Saving sends the complete version for independent approval.','warning'));
    if(!result.impacts)return;
    const scope=iconButton('What this preview checks','help',()=>popover(scope,panel=>{
      panel.append(el('p',{},result.scope),el('p',{},result.message));
      if(result.inventory_only)panel.append(el('p',{},'Saving this configuration does not create or update duties.'));
    },{label:'What this preview checks'}),{class:'bare'});
    const introduced=result.impacts.flatMap((r:any)=>r.introduced.map((f:any)=>({...f,rota:r.name})));
    const errors=introduced.filter((f:any)=>f.severity==='error'),warnings=introduced.filter((f:any)=>f.severity==='warning');
    const resolved=result.impacts.reduce((n:number,r:any)=>n+r.resolved.length,0);
    const remainingErrors=result.impacts.reduce((n:number,r:any)=>n+r.after_error_count,0),remainingWarnings=result.impacts.reduce((n:number,r:any)=>n+r.after_warning_count,0);
    const checked=result.partial?'Impact not calculated.':result.impacts.length?`${plural(result.workspace_count,'active rota')} checked.`:'Configuration checked.'+(result.inventory_only?' Existing duties stay unchanged.':'');
    into.append(el('div',{class:'actions'},el('p',{class:'configuration-impact-status'},checked+
      (result.impacts.length&&!introduced.length&&!resolved?' No finding changes.':'')),scope));
    if(result.partial)into.append(note(`${plural(result.session_count,'upcoming session')} in ${plural(result.workspace_count,'rota')} are more than this check covers. Save again to apply; each rota is still validated.`,'warning'));
    if(!result.impacts.length)return;
    // Finding identity matters: replacing one mandatory error with another can leave the totals unchanged.
    if(errors.length){
      // One line per cause and rota ("November block · Book the complete configured duration · 155 sessions"), not
      // one per session: the same root cause repeated hundreds of times hid what to change.
      const conflicts=note(`${errors.length} new mandatory conflict${errors.length===1?'':'s'}. Review before saving.`,'error');
      conflicts.append(el('ul',{},...groupCauses(errors as any[],f=>f.rota).map(({f,n})=>el('li',{},`${f.rota} · ${f.message}${n>1?` · ${plural(n,'time')}`:''}`))));into.append(conflicts);
    }
    const changes=[warnings.length?`${warnings.length} new warning${warnings.length===1?'':'s'}`:'',resolved?`${resolved} finding${resolved===1?'':'s'} resolved`:''].filter(Boolean);
    if(changes.length)into.append(el('p',{class:'configuration-impact-status'},changes.join(' · ')+'.'));
    const remaining=[remainingErrors?`${remainingErrors} mandatory conflict${remainingErrors===1?' remains':'s remain'}`:'',remainingWarnings?`${remainingWarnings} warning${remainingWarnings===1?' remains':'s remain'}`:''].filter(Boolean);
    if(remaining.length)into.append(el('p',{class:'configuration-impact-status'},remaining.join(' · ')+'.'));
    // Shown, not folded away: what each rota's check was before and after, then each finding that came or went.
    const comparison=el('section',{class:'configuration-impact-comparison'},el('h4',{},'Rota comparison'),
      table(['Rota','State','Errors before → after','Warnings before → after'],result.impacts.map((r:any)=>[r.name,r.status,`${r.before_error_count} → ${r.after_error_count}`,`${r.before_warning_count} → ${r.after_warning_count}`])));
    // One row per change and cause, with how often (500 sessions of one cause are one row, not 500: AD-8).
    const grouped=(change:string,found:any[])=>groupCauses(found).map(({f,n})=>[change,n>1?`${f.message} · ${plural(n,'time')}`:f.message]);
    for(const impact of result.impacts){
      if(impact.introduced.length||impact.resolved.length)comparison.append(el('div',{},el('h4',{},impact.name+' · finding changes'),
        table(['Change','Explanation'],[...grouped('Introduced',impact.introduced),...grouped('Resolved',impact.resolved)])));
    }
    into.append(comparison);
  };
  // Calculated as the form is filled in (once it is valid, after a short pause), in every form layout; the button
  // asks again on demand. Save stays refused until the impact shown matches the current values.
  let running:Promise<void>|null=null,timer=0,inputVersion=0;
  const run=async(asked:boolean)=>{
    if(!(asked?form.reportValidity():probeValidity(form)))return;
    if(running){await running;if(captured===JSON.stringify(many()))return;}
    // An automatic run keeps the completed impact for these values; Calculate again still refreshes it.
    if(!asked&&captured===JSON.stringify(many()))return;
    running=calculateNow();try{await running;}finally{running=null;}
  };
  // A form closed before the pause ends asks nothing (AD-9).
  const soon=()=>{window.clearTimeout(timer);timer=window.setTimeout(()=>{if(form.isConnected)void run(false);},500);};
  const calculate=button('Calculate again',()=>run(true),'secondary',{class:'icon-button bare','aria-label':'Calculate again','data-tip':'Calculate again'});
  calculate.replaceChildren(icon('reset'));
  async function calculateNow(){
    const version=inputVersion,values=many(),body=JSON.stringify(values),labels=names?.()||[];calculate.disabled=true;captured='';previews=[];harmless=false;
    if(!values.length){output.replaceChildren(note('Choose at least one person first.','warning'));calculate.disabled=false;return;}
    // The result never shrinks the form under the pointer (an armed button above would move away): the space it
    // took is kept until the values change. Checking is one line, like the plainest result.
    output.style.setProperty('min-height',output.offsetHeight+'px');
    output.replaceChildren(el('p',{class:'configuration-impact-status'},'Checking the impact. Nothing has been saved.'));
    try{
      const results=[];
      for(const value of values)results.push(await request<any>('/api/catalogue/preview',{method:'POST',body:JSON.stringify(value)}));
      const current=()=>version===inputVersion&&JSON.stringify(many())===body;
      if(current()&&series){
        const matched=await series.confirmed(results[0].conflict_token);
        if(current()&&!matched){
          output.replaceChildren(note('Double bookings could not be confirmed for this calculation. Calculate again before saving.','warning'));return;
        }
      }
      if(!current()){output.replaceChildren(note('Calculating again for the values just changed. Nothing has been saved.'));soon();return;}
      if(results.some(r=>r.cover_preview&&r.partial)){
        output.replaceChildren(note('The full duty impact could not be checked. Nothing has been saved.','warning'));return;}
      captured=body;previews=results.map(({source_fingerprint,staffing_approval_required})=>({source_fingerprint,staffing_approval_required}));
      // Nothing to read: no rota checked partly, no new conflict or warning. Save may go ahead on the click that asked.
      harmless=results.every(r=>!r.partial&&!r.cover_limited&&!r.published_impact?.count&&!r.draft_impact?.count
        &&(!r.impacts||r.impacts.every((i:any)=>!i.introduced.length)));
      const noPublishedCoverLoss=results.every(r=>r.cover_preview&&!r.cover_limited&&r.published_impact?.count===0);
      form.dispatchEvent(new CustomEvent('impact-calculated',{detail:{noPublishedCoverLoss}}));
      output.replaceChildren();
      if(results.length===1)show(results[0],output);
      else{
        output.append(el('p',{class:'configuration-impact-status'},`${results.length} records will be saved.`));
        // One labelled section per record, every one shown (a record with nothing to review says so in one line).
        results.forEach((r,i)=>{const part=el('section',{class:'configuration-impact-record'},el('h4',{},labels[i]||`Record ${i+1}`));show(r,part);output.append(part);});
      }
    }catch(error){
      if(version!==inputVersion||body!==JSON.stringify(many()))return;
      series?.refused(error);output.replaceChildren(note((error as Error).message,'error',error));
    }
    finally{calculate.disabled=false;}
  }
  form.append(el('section',{class:'span-2 form-section configuration-impact'},el('h3',{class:'sr-only'},'Review configuration consequences'),
    el('div',{class:'configuration-impact-body'},output,calculate)));
  // A change event without a new value (leaving a field) keeps the impact shown.
  const invalidate=()=>{if(captured&&captured===JSON.stringify(many()))return;
    output.style.removeProperty('min-height');
    if(captured){captured='';previews=[];output.replaceChildren(note('Values changed: working out the impact again.'));}soon();};
  form.addEventListener('input',invalidate);form.addEventListener('change',invalidate);
  // A peer has changed outside this form: even an identical proposal needs the new catalogue fingerprint.
  form.addEventListener('configuration-inputs-changed',()=>{inputVersion++;captured='';previews=[];harmless=false;soon();});
  soon();  // a form that opens valid (an edit) shows its impact without a click
  return async()=>{
    // The form's busy Save (dom.ts formInto) says the step it is on, as the status line here does: checking, then saving.
    const values=many(),submit=form.querySelector<HTMLButtonElement>('button[type=submit][aria-busy]');
    if(!previews.length||JSON.stringify(values)!==captured){
      // Save before the impact was shown (or while it was still being worked out, as on a slow server right after the
      // last keystroke): work it out now. A harmless result for exactly these values saves on this same click; anything
      // to read (a new conflict or warning, a partial check) is shown first and needs a second click.
      busyAs(submit,'Checking impact…');window.clearTimeout(timer);await run(true);
      const current=captured===JSON.stringify(values)&&captured===JSON.stringify(many())&&previews.length===values.length;
      // Not worked out (the check itself says why, e.g. a server rule such as the one-year limit): no second, generic error.
      if(!current){output.scrollIntoView({block:'nearest'});throw new Error('');}
      if(!harmless)throw new Error('Check the configuration impact above, then save.');}
    busyAs(submit);
    let n=0;const clashes:TimelineConflict[]=[];let staffingMessage='';
    for(const [i,value] of values.entries()){
      // Each saved record changes the shared inputs, so later records are re-checked just before saving: the only
      // change since the reviewed preview is this same batch.
      try{
        const preview=i===0?previews[0]:await request<PreviewBinding>('/api/catalogue/preview',{method:'POST',body:JSON.stringify(value)});
        const sent=finalize(value);
        const saved=await command<SavedConfiguration>(preview.staffing_approval_required?'rule.propose':sent.kind,
          sent.payload,sent.target_id??undefined,sent.expected_revision??undefined,preview.source_fingerprint);
        n++;
        if(saved?.staffing_proposal)staffingMessage=saved.message||'Staffing change sent for independent approval.';
        clashes.push(...saved?.rotation_leave_conflicts||[]);
        onSaved?.(saved);
      }
      catch(e){if(series?.refused(e)){inputVersion++;captured='';previews=[];harmless=false;
          output.replaceChildren(note('The impact needs to be checked again.','warning'));}
        if(values.length===1)throw e;captured='';previews=[];leaveClashes(clashes);throw new Error(`${n} of ${values.length} saved. Stopped: ${(e as Error).message}`);}
    }
    leaveClashes(clashes);
    return {count:n,staffingMessage};
  };
}
