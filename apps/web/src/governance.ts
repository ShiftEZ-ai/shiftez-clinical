import {statusLabel,el,field,area,select,check,button,note,badge,viewOnlyBadge,empty,sectionHead,table,formDialog,confirmAction,notify,dateUnits,formatDate,formatTime,formatDutySpan,toLocal,roleLabel,statusBadge,footerStatus,plural,formatDay,dayRange,moreWords,armed,type Tone,hasAccess,capabilityForRole,CAPABILITY,icon,helpButton,factLine,departmentToday,roleAction,onlyHolders} from './dom.js';
import {SWAP_KIND_WORDS} from './settings_defs.js';
import {couldntLoad,formButton} from './dom.js';  // a failed read's words (DL-045)
import {byLabel,distinct} from './dom.js';  // the one name order and duplicate disambiguation of every list of people
import {failedNote} from './dom.js';  // a failed check: refused (403) or an error with Retry (maintenance)
import {closePicker} from './picker.js';
import {observeSize,working} from './loading.js';
import {dateRange,dateValue,lastDayIncluded,setDateValue,lastIncludedDate} from './date_picker.js';
import {get,command,instant,sessionChanged,ApiError,stepSaveBlock} from './api.js';
import {TERMS} from './terms.js';
import type {Context} from './forms.js';
import {dataTable,renderPager,type RowAction} from './table_view.js';
import {pillList} from './table_menu.js';
import type {Row,WorkspaceData} from './types.js';
import {turnaroundNode,turnaroundWords} from './agenda.js';
import type {DutyTurnaround,ReviewStep,ReviewRouteInput,ReviewDelegationInput,SelfApprovalInput} from './generated.js';
import {mayDecide} from './independence.js';
import {ROLE_NAMES,SWAP_LIMITS,SWAP_KINDS,MAX_APPROVALS_REQUIRED} from './generated.js';
import {swapDeclinedBy,notDecider,APPROVER_ROLE,PROGRAMME_LEAD_ROLE,decidesStep} from './review_facts.js';
export {swapDeclinedBy,notDecider,decidesStep} from './review_facts.js';


const permitted=(ctx:Context,...keys:string[])=>ctx.permits(...keys);
const zone=(ctx:Context)=>ctx.me.organisation.timezone;
const dateTime=(ctx:Context,value:string)=>`${formatDate(value,zone(ctx))} ${formatTime(value,zone(ctx))}`;
let routeOffset=0;

/** A one-line hint under a field, read with it (aria-describedby). */
function hint(f:{wrap:HTMLElement;input:HTMLElement},text:string){
  const h=el('small',{class:'hint',id:f.input.id+'-hint'},text);f.wrap.append(h);f.input.setAttribute('aria-describedby',h.id);
}
function reasonField(label='Reason'){
  const reason=area(label,'',3);
  reason.input.required=true;reason.input.minLength=3;reason.input.maxLength=500;
  return reason;
}

function stepBuilder(initial:ReviewStep[],prefix:string){
  const body=el('div',{class:'span-2'});
  const entries:{node:HTMLElement;remove:HTMLButtonElement;read:()=>ReviewStep;key?:string}[]=[];
  const addButton=button('Add '+prefix+' review step',()=>add(),'secondary');
  // A step's key is an internal name: kept as saved, else made from its label (unique in the route's steps).
  const keyOf=(entry:{key?:string},label:string)=>{if(entry.key)return entry.key;
    const base=(prefix+'_'+label.toLowerCase().replace(/[^a-z0-9]+/g,'_').replace(/^_+|_+$/g,'')).slice(0,36).replace(/_+$/,'')||prefix;
    const taken=new Set(entries.filter(e=>e.key).map(e=>e.key));let key=base,n=1;while(taken.has(key))key=`${base}_${++n}`;return key;};
  function add(value?:ReviewStep){
    if(entries.length>=5)return;
    const label=field('Step label','text',value?.label||'',{required:true,maxlength:160});
    const role=select('Required review role',[{value:APPROVER_ROLE,label:'Approver'},{value:PROGRAMME_LEAD_ROLE,label:'Programme lead'}],value?.role||APPROVER_ROLE);
    const quorum=field('Distinct approvals required','number',value?.approvals_required||1,{required:true,min:1,max:MAX_APPROVALS_REQUIRED});
    const deadline=field('Deadline (hours)','number',value?.deadline_hours||48,{required:true,min:1,max:168});
    const escalation=select('Escalation review role',[{value:APPROVER_ROLE,label:'Approver'},{value:PROGRAMME_LEAD_ROLE,label:'Programme lead'}],value?.escalation_role||'',false);
    const node=el('section',{class:'nested-card'},el('div',{class:'mini-grid'},label.wrap,role.wrap,quorum.wrap,deadline.wrap,escalation.wrap));
    const read=():ReviewStep=>({key:entry.key=keyOf(entry,label.input.value),label:label.input.value,role:role.input.value as ReviewStep['role'],
      approvals_required:Number(quorum.input.value),deadline_hours:Number(deadline.input.value),
      escalation_role:(escalation.input.value||null) as ReviewStep['escalation_role']});
    const remove=button('Remove review step',()=>{entries.splice(entries.indexOf(entry),1);node.remove();sync();},'ghost');
    node.append(remove);
    const entry:{node:HTMLElement;remove:HTMLButtonElement;read:()=>ReviewStep;key?:string}={node,remove,read,key:value?.key};entries.push(entry);body.insertBefore(node,addButton);sync();
  }
  // A route needs at least one step: the last one cannot be removed.
  function sync(){addButton.disabled=entries.length>=5;
    for(const e of entries){const last=entries.length===1;e.remove.disabled=last;if(last)e.remove.dataset.tip='A route needs at least one step';else delete e.remove.dataset.tip;}}
  body.append(addButton);initial.forEach(step=>add(step));
  return {body,read:()=>entries.map(entry=>entry.read())};
}

export const ROUTE_PURPOSES=[{value:'rota',label:'Rotas and amendments'},{value:'swap',label:'Swap amendments only'}];
function routeForm(ctx:Context,existing?:Row,copy=false,urgentOn=false){
  formDialog(copy?'Propose replacement review route':existing?'Edit proposed review route':'Propose review route',
    'A proposal has no operational authority until another approver activates it. Steps are sequential; each seat represents a different person.',form=>{
      const name=field('Route name','text',existing?.name||'',{required:true,maxlength:160});
      // A swap route reviews swap amendments only and may overlap the rota routes (Configuration › Swaps picks it).
      const purpose=select('Reviews',ROUTE_PURPOSES,existing?.purpose||'rota');
      const start=field('Effective from','date',existing?.starts_on||departmentToday(),{required:true});
      const end=field('Effective until (included)','date',existing?.ends_on||'');lastDayIncluded(end.input);
      const routine=stepBuilder(existing?.definition.steps||[{key:'',label:'Independent clinical review',role:APPROVER_ROLE}],'routine');
      const urgentEnabled=check('Enable urgent amendment route',Boolean(existing?.definition.urgent_steps)||urgentOn);
      const urgent=stepBuilder(existing?.definition.urgent_steps||[{key:'',label:'Urgent independent review',role:APPROVER_ROLE}],'urgent');
      // A fieldset (so it can be switched off as a whole) laid out like the routine section: title, line, steps.
      const urgentWrap=el('fieldset',{class:'form-section span-2'},el('legend',{},'Urgent amendment steps'),el('p',{},'Used instead of the routine steps when an amendment is marked urgent.'),urgent.body);
      const updateUrgent=()=>{urgentWrap.hidden=!urgentEnabled.input.checked;urgentWrap.disabled=!urgentEnabled.input.checked;};
      urgentEnabled.input.addEventListener('change',updateUrgent);updateUrgent();
      const reason=reasonField('Configuration reason');
      name.wrap.classList.add('span-2');
      form.append(name.wrap,purpose.wrap,dateRange('Dates',start,end),el('section',{class:'form-section'},el('h3',{},'Routine review steps'),el('p',{},'Every draft goes through these steps in order.'),routine.body),urgentEnabled.wrap,urgentWrap,
        note('Urgency never bypasses clinical eligibility, availability, coverage or staff consent. Rota review routes cannot overlap each other. Swap review routes may overlap.','warning'),reason.wrap);
      return async()=>{
        const payload:ReviewRouteInput={name:name.input.value,purpose:purpose.input.value as 'rota'|'swap',starts_on:dateValue(start.input),ends_on:dateValue(end.input)||null,
          definition:{schema_version:1,steps:routine.read(),urgent_steps:urgentEnabled.input.checked?urgent.read():null},reason:reason.input.value};
        await command(existing&&!copy?'review_route.update':'review_route.create',payload,existing&&!copy?existing.id:undefined,existing&&!copy?existing.revision:undefined);
        await ctx.refresh();notify('Review route proposal saved. Independent activation is still required.');
      };
    },'Save route proposal');
}

function delegationForm(ctx:Context,routes:Row[],reviewers:Row[]){
  const choices=routes.filter(route=>route.status==='active').flatMap(route=>[...route.definition.steps,...(route.definition.urgent_steps||[])]
    .filter((step:ReviewStep)=>hasAccess(ctx.me.roles,step.role?capabilityForRole(step.role):CAPABILITY.APPROVER)).map((step:ReviewStep)=>({value:`${route.id}|${step.key}`,label:`${route.name} · ${step.label}`})));
  formDialog('Delegate a review step','Choose another authorised reviewer for your review step, for up to fourteen days. They cannot pass this delegation on.',form=>{
    const step=select('Route and review step',choices);
    const delegate=select('Delegate reviewer',reviewers.filter(r=>r.id!==ctx.me.identity_id).map(r=>({value:r.id,label:`${r.display_name} · ${(r.roles as string[]).map(roleLabel).join(', ')}`})));
    const start=field('Delegation starts','datetime-local',toLocal(new Date().toISOString(),zone(ctx)),{required:true});
    const end=field('Delegation expires','datetime-local',toLocal(new Date(Date.now()+86400000).toISOString(),zone(ctx)),{required:true});
    const reason=reasonField('Delegation reason');
    form.append(step.wrap,delegate.wrap,start.wrap,end.wrap,reason.wrap);
    if(!choices.length||!reviewers.length)form.append(note('An active route step and another eligible reviewer are required.','warning'));
    return async()=>{
      const [routeId,stepKey]=step.input.value.split('|');
      if(!routeId||!stepKey||!delegate.input.value)throw new Error('Choose an active step and another eligible reviewer.');
      const payload:ReviewDelegationInput={route_id:routeId,step_key:stepKey,delegate_id:delegate.input.value,
        starts_at:await instant(dateValue(start.input)),expires_at:await instant(dateValue(end.input)),reason:reason.input.value};
      await command('review_delegation.create',payload);notify('Review delegation recorded. No candidate was approved.');await ctx.refresh();
    };
  },'Record delegation');
}

/** Whether this viewer holds no write actions on Access & approvals › Review routes.
 *  Mirrors server command permissions:
 *  - Desktop: admin (propose/edit routes, urgent route, self-approval, revoke delegation),
 *    approver (activate/retire routes, delegate/revoke steps), programme_lead (delegate/revoke steps).
 *  - Phone: approver only (activate/retire routes; authoring, self-approval and delegation are desktop-only). */
export function reviewRoutesReadOnly(ctx:Pick<Context,'permits'>,phone=false):boolean{
  if(phone)return !ctx.permits(CAPABILITY.APPROVER);
  return !ctx.permits(CAPABILITY.ADMIN,CAPABILITY.APPROVER,CAPABILITY.PROGRAMME_LEAD);
}

/** Left-side footer status describing the active Review routes collection on screen. */
export function reviewRoutesFooterText(routes:readonly Row[],total=routes.length):string{
  const count=Math.max(total,routes.length);
  if(!count)return plural(0,'review route');
  if(count>routes.length)return plural(count,'review route');
  const active=routes.filter(r=>r.status==='active').length;
  if(active===count)return plural(active,'active review route');
  return `${plural(count,'review route')} · ${active?`${active} active`:'Built-in independent approval in use'}`;
}

export type RetireRouteStepSummary={role:string;approvals_required:number;label?:string};
export type RetireRouteRef={id:string;name:string;steps:RetireRouteStepSummary[]};
export type RetireAffectedRota={id:string;name:string;status:string;starts_on:string;ends_on:string};
export type RouteRetireImpact={
  affected_rotas:RetireAffectedRota[];
  affected_rota_count:number;
  in_use_as_swap_route?:boolean;
  after_retirement:{
    kind:'replacement_required'|'blocked_swap_setting'|'route'|'built_in'|'route_or_built_in'|'route_or_replacement';
    routes:RetireRouteRef[];
    proposed_replacements?:RetireRouteRef[];
  };
};

function stepAuthorityText(steps:readonly RetireRouteStepSummary[]):string{
  return steps.map(st=>{
    const role=roleLabel(st.role||APPROVER_ROLE);
    return (st.approvals_required||1)>1?plural(st.approvals_required,role.toLowerCase()):role;
  }).join(', then ');
}
const routeRefText=(ref:RetireRouteRef)=>ref.steps?.length?`${ref.name} (${stepAuthorityText(ref.steps)})`:ref.name;

/** Plain-language summary of who will approve rotas or swaps after this review route is retired. */
export function retireAuthorityText(route:Row,impact?:RouteRetireImpact|null):string{
  const after=impact?.after_retirement;
  const proposed=after?.proposed_replacements||[];
  const proposedNote=proposed.length?` Proposed replacement waiting for activation: ${proposed.map(routeRefText).join('; ')}.`:'';
  if(impact?.in_use_as_swap_route||after?.kind==='blocked_swap_setting'){
    return 'Selected for swap amendments in Configuration › Swaps. Choose another swap review route or clear it there before retiring this route.';
  }
  if(after?.kind==='built_in'){
    return 'Built-in independent approval — one independent approver.';
  }
  if(after?.kind==='route'){
    const list=after.routes.map(routeRefText).join('; ');
    return route.purpose==='swap'?`Swap amendments will use ${list}.`:`${list}.`;
  }
  if(after?.kind==='route_or_built_in'){
    const list=after.routes.map(routeRefText).join('; ');
    return `Swap amendments will use ${list} in its dates, or built-in independent approval (one independent approver) outside them.`;
  }
  if(after?.kind==='route_or_replacement'){
    const list=after.routes.map(routeRefText).join('; ');
    return `Swap amendments will use ${list} in its dates; dates covered by a retired rota route need a replacement route.${proposedNote}`;
  }
  if(route.purpose==='swap'){
    return `Swap amendments in dates covered by a retired rota route cannot be submitted until a replacement route is activated or another swap route is chosen in Configuration › Swaps.${proposedNote}`;
  }
  return `Nobody can submit or approve rotas in these dates until a replacement route is activated.${proposedNote||' Propose and activate a replacement route afterward.'}`;
}

/** Concrete consequence panel shown in the Retire review route confirmation dialog before submission. */
export function retireImpactSummary(route:Row,impact?:RouteRetireImpact|null):HTMLElement{
  const box=el('div',{class:'span-2 approve-summary retire-route-impact'});
  if(impact){
    const count=impact.affected_rota_count??impact.affected_rotas.length;
    const shown=impact.affected_rotas||[];
    const overflow=Math.max(0,count-shown.length);
    if(count>0){
      box.append(el('div',{class:'rota-rule-changes'},
        el('strong',{},`Affected rotas under review (${count})`),
        el('ul',{},
          ...shown.map(w=>el('li',{},`${w.name} · ${dayRange(w.starts_on,lastIncludedDate(w.ends_on))} · ${statusLabel(w.status)}`)),
          ...(overflow>0?[el('li',{class:'muted'},moreWords(overflow))]:[]))));
    }else{
      box.append(el('div',{class:'rota-rule-changes'},
        el('strong',{},'Affected rotas under review'),
        el('span',{class:'muted'},'None — no rota is currently under review on this route.')));
    }
  }
  const authority=retireAuthorityText(route,impact);
  if(impact?.in_use_as_swap_route||impact?.after_retirement?.kind==='blocked_swap_setting'){
    box.append(note(authority,'warning'));
  }else{
    box.append(el('div',{class:'rota-rule-changes'},
      el('strong',{},'Who approves afterward'),
      el('span',{},authority)));
  }
  return box;
}

/** Review routes. On a phone (`phone`, maintenance) it is the approvals part only: each route a card, its steps stacked, and
 *  Activate / Retire as 44px targets; proposing routes, self-approval and delegation stay on the desktop. */
export async function routingPage(ctx:Context,target:HTMLElement,o:{phone?:boolean}={}){
  const data=await get<{routes:Row[];total:number;has_more:boolean;retire_impacts?:Record<string,RouteRetireImpact>}>(`/api/review-routes?limit=50&offset=${routeOffset}`);
  const readOnly=reviewRoutesReadOnly(ctx,!!o.phone);
  // Header first (it moves into the top bar), then the footer status describing the active Review routes collection.
  target.append(sectionHead('Effective review routes','',
    permitted(ctx,CAPABILITY.ADMIN)&&!o.phone?formButton('Propose review route',()=>routeForm(ctx),'primary'):null,
    readOnly?viewOnlyBadge():null));
  target.append(footerStatus(el('span',{class:'muted'},reviewRoutesFooterText(data.routes,data.total))));
  for(const route of data.routes){
    const actions=el('div',{class:'actions'});
    if(permitted(ctx,CAPABILITY.ADMIN)&&!o.phone){
      if(route.status==='proposed')actions.append(formButton('Edit proposal',()=>routeForm(ctx,route),'secondary'));
      actions.append(formButton('Propose replacement',()=>routeForm(ctx,route,true),'secondary'));
    }
    // Its author decides it only under a self-approval permission (the server also counts later editors).
    if(['proposed','active'].includes(route.status)){
      const action=route.status==='proposed'?'activate':'retire',own=route.created_by===ctx.me.identity_id;
      const impact=action==='retire'?data.retire_impacts?.[route.id]:undefined;
      const approver=permitted(ctx,CAPABILITY.APPROVER),canDecide=approver&&mayDecide(ctx.me,'route.decide',own);
      const why=!approver?onlyHolders(CAPABILITY.APPROVER,action==='activate'?'activate review routes':'retire review routes')
        :'Another approver decides your own route proposal.';
      // F20: deciding your own proposal is said before it is done (it is recorded and announced as self-approved).
      const btn=roleAction(formButton(action==='activate'?'Activate route':'Retire route',()=>confirmAction(action==='activate'?'Activate review route':'Retire review route',
        (own?'You proposed this route: deciding it is self-approved, recorded and announced. ':'')+(action==='activate'?'Affected rotas will need fresh review; anything that must be fixed still stops them being submitted.':route.purpose==='swap'?'Affected rotas will need fresh approval.':'Then activate its replacement: until one is active, rotas in its dates cannot be submitted for review. Affected rotas will need fresh approval.'),async reason=>{
          await command('review_route.'+action,{reason},route.id,route.revision);
          notify(action==='activate'?`${route.name||'The review route'} is active. Rotas submitted from now use it.`:`${route.name||'The review route'} is retired. Affected rotas need fresh approval.`);
          await ctx.refresh();
        },'Confirm',action==='retire'?retireImpactSummary(route,impact):undefined),action==='activate'?'primary':'secondary'),canDecide,own,why);
      if(btn)actions.append(btn);
    }
    const stepRows=(mode:string,steps:ReviewStep[])=>steps.map((step,index)=>[mode+' '+(index+1),step.label,roleLabel(step.role||APPROVER_ROLE),
      String(step.approvals_required||1),`${step.deadline_hours||48} hours`,step.escalation_role?roleLabel(step.escalation_role):'None']);
    const dates=dateUnits([formatDate(route.starts_on),'– '+(route.ends_on?formatDate(lastIncludedDate(route.ends_on)):'no end')]);
    const rowsNow=[...stepRows('Routine',route.definition.steps),...stepRows('Urgent',route.definition.urgent_steps||[])];
    // A phone stacks each step as one row (what, then who and how long): six columns never fit 390px.
    const steps=o.phone?el('ul',{class:'ph-rows route-steps'},...rowsNow.map(([path,label,role,people,deadline,escalation])=>el('li',{class:'ph-row'},
        el('span',{class:'ph-what'},el('strong',{},label),el('small',{class:'muted'},[path,role,plural(Number(people),'person','people'),escalation==='None'?'':'escalates to '+escalation].filter(Boolean).join(' · '))),
        el('span',{class:'ph-when'},deadline))))
      :table(['Path / step','Review','Authority','Distinct people','Deadline','Escalation'],rowsNow);
    target.append(el('section',{class:'panel route-card'},sectionHead(route.name||'Review route','',statusBadge(route.status)),
      el('p',{class:'muted'},route.purpose==='swap'?'Swap amendments only · ':'',dates),steps,actions));
  }
  if(!data.routes.length)target.append(el('section',{class:'panel route-default'},el('div',{class:'route-default-head'},statusBadge('active','In use'),el('strong',{},'Built-in independent approval')),
    el('div',{class:'review-steps'},el('span',{class:'review-step'},el('span',{class:'review-step-dot','aria-hidden':'true'}),'Coordinator submits'),el('span',{class:'route-arrow','aria-hidden':'true'},'→'),
      el('span',{class:'review-step'},el('span',{class:'review-step-dot','aria-hidden':'true'}),'One independent approver'),el('span',{class:'route-arrow','aria-hidden':'true'},'→'),el('span',{class:'review-step'},el('span',{class:'review-step-dot','aria-hidden':'true'}),'Publish'))));
  if(data.total>data.routes.length||routeOffset>0)target.append(renderPager(el('div',{class:'dt-pager'}),{
    show:true,style:'button',buttonClass:'secondary',
    status:`${data.total} routes · showing ${data.routes.length?routeOffset+1:0}–${routeOffset+data.routes.length}`,
    prevLabel:'Previous routes',nextLabel:'Next routes',
    hasPrevious:routeOffset>0,hasNext:!!data.has_more,
    onPrevious:()=>{routeOffset=Math.max(0,routeOffset-50);ctx.refresh();},
    onNext:()=>{routeOffset+=50;ctx.refresh();},
  }));
  target.append(urgentSection(ctx,data.routes,o.phone));
  if(!permitted(ctx,CAPABILITY.ADMIN,CAPABILITY.APPROVER,CAPABILITY.PROGRAMME_LEAD,CAPABILITY.AUDITOR))return;
  // Access administration is desktop work: one quiet line names it, with no way into the desktop notice (as Home).
  if(o.phone){target.append(el('p',{class:'muted route-desktop-line'},'Self-approval permissions and review delegation need a desktop.'));return;}
  target.append(await selfApprovalSection(ctx));
  const delegationData=await get<{delegations:Row[];reviewers:Row[];delegations_partial:boolean;reviewers_partial:boolean}>('/api/review-delegations');
  const who=(id:string)=>delegationData.reviewers.find(r=>r.id===id)?.display_name||'Former or unavailable reviewer';
  // Nothing to delegate and nothing delegated: no empty section.
  if(!data.routes.some((r:Row)=>r.status==='active')&&!delegationData.delegations.length)return;
  target.append(sectionHead('Review delegation','',
    // Only approved routes have steps to hand over; the built-in approval has none.
    permitted(ctx,CAPABILITY.APPROVER,CAPABILITY.PROGRAMME_LEAD)&&data.routes.some((r:Row)=>r.status==='active')?formButton('Delegate review step',()=>delegationForm(ctx,data.routes,delegationData.reviewers),'secondary'):null));
  if(delegationData.delegations_partial||delegationData.reviewers_partial)target.append(note('This list is incomplete. Some reviewers or delegations are not shown.','warning'));
  // A delegation names its step by the step's label (the key is internal).
  const stepLabel=(row:Row)=>{const route=data.routes.find(r=>r.id===row.route_id);
    return ([...(route?.definition.steps||[]),...(route?.definition.urgent_steps||[])] as ReviewStep[]).find(s=>s.key===row.step_key)?.label||'Review step';};
  if(!delegationData.delegations.length)target.append(empty('No delegations','A reviewer can hand one review step to a colleague for a set period, for example during leave.',null,'swap'));else target.append(table(['Step','From','Delegate','Effective interval','State','Action'],delegationData.delegations.map(row=>[
    stepLabel(row),who(row.delegator_id),who(row.delegate_id),dateUnits([formatDate(row.starts_at,zone(ctx)),formatTime(row.starts_at,zone(ctx)),'— '+formatDate(row.expires_at,zone(ctx)),formatTime(row.expires_at,zone(ctx))]),
    row.revoked?'Revoked':Date.parse(row.expires_at)<=Date.now()?'Expired':Date.parse(row.starts_at)>Date.now()?'Future':'Active',
    !row.revoked&&(permitted(ctx,CAPABILITY.ADMIN)||row.delegator_id===ctx.me.identity_id)?formButton('Revoke delegation',()=>confirmAction('Revoke delegation','A candidate relying on this delegation must receive renewed review.',async reason=>{
      await command('review_delegation.revoke',{reason},row.id,row.revision);notify('Delegation revoked.');await ctx.refresh();
    }),'small'):'—'])));
}

/** The rota's own rule changes (SR-18), signed off with it: named in the approve dialog and the review strip. */
function ruleChanges(ctx:Context,w:Row):HTMLElement|null{
  const list=(w.rule_adjustments||[]) as Row[];if(!list.length)return null;
  const policies=new Map((ctx.catalogues.policies||[]).map((p:Row)=>[p.id,p]));
  return el('div',{class:'span-2 rota-rule-changes'},el('strong',{},plural(list.length,'rule change')+' for this rota'),
    el('ul',{},...list.map(a=>el('li',{},`${policies.get(a.policy_id)?.name||a.policy_name||'A department rule'} · ${a.mode==='off'?'switched off':'set to '+a.amount}${a.reason?` · “${a.reason}”`:''}`))));
}
/** Approvals given under a self-approval permission (LIVE-26). */
const selfApproved=(step:Row)=>(step.reviewers||[]).some((r:Row)=>!!r.self_approval_id);

/** A step's due time in words; once it has passed, "Overdue since …" in the error tone with its icon (never colour alone). */
function dueFact(ctx:Context,step:Row):HTMLElement|string{
  if(!step.due_at||step.complete)return '';
  const when=`${formatDay(step.due_at,zone(ctx))} ${formatTime(step.due_at,zone(ctx))}`;
  return Date.parse(step.due_at)<=Date.now()?el('span',{class:'overdue'},icon('alert'),`Overdue since ${when}`):`due ${when}`;
}
/** Review help ("About this review"): names the changes that require submitting again, and leads with the out-of-date
 *  sentence when `stale_inputs` holds. */
export const reviewHelpText=(stale?:boolean):string=>[
  stale?'Rules, people or availability changed after it was submitted, so it can’t be approved. Decisions stay recorded. The coordinator reopens it, checks it and submits it again.':'',
  'If the rota’s people, their availability or a mandatory rule change after it is submitted, it must be submitted again. A change to an advisory rule keeps the review, and the approver rechecks its scores.',
].filter(Boolean).join(' ');

export function reviewPanel(ctx:Context,data:WorkspaceData):HTMLElement{
  const progress=data.review_progress;
  if(!progress?.route)return note('Review steps are recorded when a rota is submitted. Previous approvals remain in its history.');
  // L11: the rota's one status is the top bar's badge; the review is facts in words (the step in hand, its approvals and
  // its due time), never another coloured pill. The rules behind it are the "?" help beside the heading.
  const step:Row=progress.pending_step||progress.steps[progress.steps.length-1]||{};
  const rules=ruleChanges(ctx,data.workspace);
  // A one-step route named after its step ("Independent approval (built-in)") is not named twice.
  const named=!(progress.steps.length===1&&String(progress.route.name).replace(/\s*\(built-in\)$/,'')===progress.steps[0].label);
  // The route's mode changes what happens, so it stays a fact when it is not the routine one.
  const mode=progress.route.mode&&progress.route.mode!=='routine'?String(progress.route.mode).replace(/^./,(c:string)=>c.toUpperCase())+' review':'';
  // A step approved under a self-approval permission reads Self-approved in place of its name ("Independent approval"
  // for the built-in step): one fact, never both.
  const facts=factLine([named?String(progress.route.name):'',mode,progress.steps.length>1?`Step ${progress.steps.indexOf(step)+1} of ${progress.steps.length}`:'',
    selfApproved(step)?badge('Self-approved','warn'):String(step.label||''),`${step.approved_count??0} of ${step.approvals_required??1} approvals`,dueFact(ctx,step)],'review-facts');
  // Out of date, not cancelled: every decision stays recorded; the coordinator's reopen, check and resubmit renews it.
  const help=helpButton('About this review',reviewHelpText(progress.stale_inputs),'review-help');
  help.addEventListener('click',e=>e.preventDefault());  // in a multi-step strip's <summary>: opens its help, never toggles the table
  const head=(tag:'div'|'summary')=>el(tag,{class:'review-head'},el('strong',{},'Review'),help,facts);
  const swap=progress.stale_inputs&&data.swap_id?outdatedSwap(ctx,String(data.swap_id)):'';
  // One step: one line. Several steps: their table opens on demand (open while a step waits for review).
  if(progress.steps.length===1)return el('div',{class:'panel review-strip'},head('div'),swap,rules||'');
  return el('details',{class:'panel review-strip',open:!!progress.pending_step},head('summary'),swap,rules||'',
    table(['Step','Reviewed by','Approvals','Deadline','State'],progress.steps.map((step:Row)=>[
      step.label,roleLabel(String(step.role)),`${step.approved_count} of ${step.approvals_required}${selfApproved(step)?' · Self-approved':''}`,step.due_at?dateUnits([formatDate(step.due_at,zone(ctx)),formatTime(step.due_at,zone(ctx))]):'After previous step',
      step.complete?'Complete':step.escalated?`Escalated to ${step.escalation_role}`:progress.pending_step?.key===step.key?(progress.stale_inputs?'On hold · needs resubmitting':statusLabel('submitted')):'Not yet open'])));
}

export function approvalDialog(ctx:Context,data:WorkspaceData,summary:(form:HTMLElement)=>void|{gaps:number;payload:()=>Record<string,unknown>;label?:()=>string}){
  const w=data.workspace,pending=data.review_progress?.pending_step;
  if(!decidesStep(data)){notDecider(data);return;}
  const own=data.review_progress.can_decide_as_self===true,options=data.review_progress.decision_delegations||[];
  if(!own&&!options.length){notDecider(data);return;}
  // SX-17: an amendment is approved as changes, not as a whole rota.
  const noun=w.base_publication_id?'Approve changes':'Approve rota';
  // One Approve at a time: a quick press while the address's own review opens finds it already open.
  if([...document.querySelectorAll('dialog[open] .dialog-head h2')].some(h=>h.textContent===noun))return;
  // Further reviews are mentioned only when the route has more steps after this one (the route's own data).
  const later=pending?(data.review_progress?.steps||[]).filter((s:Row)=>!s.complete&&s.key!==pending.key).length:0;
  // L11: the review strip beside it already names the step; only what follows it is said here.
  formDialog(noun,pending?(later?`${plural(later,'more review step')} follow${later===1?'s':''} before it can be published.`:''):
    'Approve this version of the rota. Nobody who changed it or swaps in it can approve it.',form=>{
      const delegation=select('Review authority',[...(own?[{value:'self',label:'Myself'}]:[]),...options.map(d=>({value:d.id,label:`Delegated: ${pending?.label||'this step'} · until ${dateTime(ctx,d.expires_at)}`}))],own?'self':'');
      // An independent approval needs no reason (maintenance: an optional note, never a fixed one); approving your own work
      // under a self-approval permission still needs a genuine reason.
      const self=data.reviewer_involved??[w.created_by,w.last_edited_by].includes(ctx.me.identity_id);
      const reason=self?reasonField():area('Note','',2);if(!self){reason.input.maxLength=500;reason.input.placeholder='Optional';}
      reason.input.dataset.answer='note';delegation.input.dataset.answer='authority';
      // ME-26/27: what is being approved is the summary the Publish dialog shows (the rota's Fix list, what an amendment
      // changes, the submit note), so its counts are causes everywhere; a published change adds that its check is scoped.
      const v=w.validation,scoped=v?.scope==='swap'||v?.scope==='published_changes',swap=v?.scope==='swap'||!!data.swap_id;
      // Approving your own work under a self-approval permission is said before it is done (LIVE-26).
      // The server's own test (every contributor, swap party and alias), not just the creator and last editor.
      form.append(el('div',{class:'span-2 approve-summary'},el('strong',{},`${w.name}`,self?badge('Self-approved','warn','audit-self'):''),scoped?el('span',{class:'muted'},'Only the changes rechecked'):''));
      // The summary lists the rota adjustments itself, each with its justification (D16).
      const decided=summary(form);
      if(swap&&ctx.me.department.swap_auto_publish===true)
        form.append(el('p',{class:'span-2'},'After the final independent review, this swap is published automatically.'));
      // With no delegation to act under, the only authority is your own: no choice to make.
      if(options.length)form.append(delegation.wrap);
      form.append(reason.wrap);
      // Items decided one by one (R5): the summary names and enables the button; the decision is pressed twice.
      if(decided?.gaps){
        queueMicrotask(()=>{const b=form.closest('dialog')?.querySelector<HTMLButtonElement>('button[type=submit]');if(b)armed(b,'Confirm decision?');});}
      return async()=>{
        const blocked=stepSaveBlock(String(w.id));
        if(blocked)throw new ApiError(blocked.kind==='unconfirmed'?'SAVE_UNCONFIRMED':'SAVE_IN_PROGRESS',blocked.words,0);
        const result=await command('workspace.approve',{...decided?.payload(),...(self?{reason:reason.input.value}:{note:reason.input.value.trim()||null}),delegation_id:delegation.input.value==='self'||!delegation.input.value?null:delegation.input.value},w.id,w.revision);
        // An approved swap amendment may publish itself (Configuration › Swaps); otherwise publishing is a separate step.
        // Said before the page reads again (SW3-B-03): the approval is saved whatever that read does.
        notify(result.publication_id?'Approved · the swap is published':result.workspace.status==='approved'?'Approved · ready to publish':result.workspace.status==='draft'?'Returned to the coordinator with your decisions':'Review step saved · another review is required');
        await ctx.refresh();};
    },noun);
}

// Date and time lead so a single-line select on a phone always shows when the duty is, even with a long clinic name.
// Same-day duties show the date once: "1 Dec 2026 08:00–16:00 · QA day shift · Treatment area".
function assignmentLabel(ctx:Context,a:Row){const z=zone(ctx);return `${formatDutySpan(a.start,a.end,z)} · ${a.type} · ${a.location}${a.segments?.length?' · presence '+a.segments.map((part:Row)=>formatDutySpan(part.start,part.end,z)).join('; ')+' (gaps remain reserved)':''}`;}
let dutyRuler:CanvasRenderingContext2D|null=null;
/** When a swap duty's date and time cannot fit on one line (320 px, overnight span, enlarged text), show the full
 *  chosen duty on a hint line under the field. Kept to the two swap duty fields. */
function watchDutyFullHint(ctx:Context,duty:{wrap:HTMLElement;input:HTMLSelectElement},list:Row[]){
  const line=el('small',{class:'hint',hidden:true});
  duty.wrap.append(line);
  const z=zone(ctx);
  const sync=()=>{
    const picked=list.find(a=>a.assignment_id===duty.input.value);
    if(!picked||!duty.input.clientWidth||typeof getComputedStyle!=='function'){line.textContent='';line.hidden=true;return;}
    const span=formatDutySpan(picked.start,picked.end,z);
    dutyRuler??=document.createElement('canvas').getContext?.('2d')??null;
    if(!dutyRuler){line.textContent='';line.hidden=true;return;}
    const cs=getComputedStyle(duty.input);
    dutyRuler.font=`${cs.fontStyle} ${cs.fontWeight} ${cs.fontSize} ${cs.fontFamily}`;
    const need=dutyRuler.measureText(span).width+parseFloat(cs.paddingLeft)+parseFloat(cs.paddingRight)+(cs.appearance==='none'?0:24);
    const clips=need>duty.input.clientWidth;
    const opt=duty.input.selectedOptions?.[0]??duty.input.options?.[duty.input.selectedIndex]??null;
    line.textContent=clips?(opt?.textContent||assignmentLabel(ctx,picked)):'';
    line.hidden=!clips;
  };
  duty.input.addEventListener('change',sync);duty.input.addEventListener('input',sync);
  observeSize(duty.input,sync);
  if(typeof requestAnimationFrame==='function')requestAnimationFrame(sync);
  else queueMicrotask(sync);
}
function assignmentCard(ctx:Context,title:string,a:Row|null,turnaround?:DutyTurnaround|null,turnaroundSlot?:HTMLElement){
  return el('div',{class:'nested-card'},el('h3',{},title),a?el('div',{},el('strong',{},a.person),el('p',{},assignmentLabel(ctx,a)),
    a.overtime?el('p',{},'Overtime'):null,turnaroundSlot||turnaroundNode(turnaround,'swap-turnaround',{includeIsolated:true})):el('p',{},'No duty has been offered in return yet.'));
}

/** Keyed by the contract's SWAP_KINDS, so a new kind fails the build here. */
export {SWAP_KIND_WORDS};
/** `allowed_kinds`: the kinds the department allows now (sent by newer servers, maintenance); else the department record says. */
export type SwapOptions={assignments:Row[];recipients:Row[];assignments_partial:boolean;recipients_partial:boolean;allowed_kinds?:string[];no_eligible_recipients_reason?:string|null};
/** Your own future published duties and the colleagues you may offer one to. */
export const swapOptions=()=>get<SwapOptions>('/api/swaps/options');
/** maintenance: for one duty, each colleague with `eligible` and a plain `message`; for a swap, the return duties likewise. */
const swapChoices=(q:Record<string,string>)=>get<SwapOptions>('/api/swaps/options?'+new URLSearchParams({kind:'exchange',...q}));
/** The fields of a swap offer built into `form`; returns the save (Requests › New request › Swap). */
/** `ask`: opens another request instead (Requests › Other request), offered when nobody can receive an offer. */
export function offerFields(ctx:Context,form:HTMLElement,options:SwapOptions,chosen?:string,ask?:()=>void){
  // The kinds of offer the department allows (Configuration › Swaps): an exchange with a named colleague, or
  // without naming anyone (open offers) an exchange or a give-away.
  const dept=(ctx.me.department||{}) as Row,allowed=(options.allowed_kinds??dept.swap_kinds_allowed??SWAP_KINDS) as string[],open=dept.swap_open_offers!==false;
  const kinds=[...(allowed.includes('exchange')?[{value:'exchange',label:'Swap with a colleague'}]:[]),
    ...(open&&allowed.includes('exchange')?[{value:'open',label:'Open swap · anyone eligible offers a duty in return'}]:[]),
    ...(open&&allowed.includes('give')?[{value:'give',label:'Give away · anyone eligible takes it'}]:[])];
  // Swaps switched off says so first, whatever duties there are.
  if(!kinds.length||!options.assignments.length||!options.recipients.length){
    form.append(note(!kinds.length?'Swaps are switched off for this department.':!options.assignments.length?'You have no upcoming published duty to offer. Once you are on a published rota, you can offer a duty here.'
      :'No colleague can receive a swap offer yet: offers go to colleagues whose staff sign-in is linked to their profile.','warning'));
    if(kinds.length&&options.assignments.length&&ask)form.append(el('div',{class:'actions'},button('Ask your coordinator instead',ask,'secondary small')));
    return async()=>{throw new Error('Nothing to offer yet.');};
  }
  const kind=select('Kind of offer',kinds,kinds[0].value);
  const duty=select('Your duty to swap',options.assignments.map(a=>({value:a.assignment_id,label:assignmentLabel(ctx,a)})),
    options.assignments.some(a=>a.assignment_id===chosen)?chosen:'');
  watchDutyFullHint(ctx,duty,options.assignments);
  // Eligible colleagues populate only after the chosen duty is checked, and always open in the shared searchable picker.
  const recipient=select('Swap with',[]);
  recipient.input.dataset.picker='';recipient.input.dataset.noun='colleague';
  // The colleague is always chosen by the person, even when only one is possible (LIVE-51).
  const blank=()=>{if(!recipient.input.querySelector('option[value=""]'))recipient.input.prepend(el('option',{value:'',disabled:true,hidden:true},'Choose…'));recipient.input.value='';};
  const setRecipients=(rows:Row[])=>{closePicker(recipient.input);
    const choices=distinct(rows.map(x=>({value:x.id,label:x.display_name||x.id})).sort(byLabel));
    recipient.input.replaceChildren(...choices.map(c=>el('option',{value:c.value},c.label)));blank();};
  blank();
  // F11 (maintenance): only colleagues who can take the chosen duty are offered; nobody, said plainly.
  // SW-03/SW-25: the same for a give-away or an open offer (it goes to every eligible colleague): when nobody can take the
  // duty, Send is off and says why, so an offer is never sent to nobody.
  // SW3-C-06: the check has its own states, said apart: checking, could not check (Retry), nobody, or (hidden) some.
  // #1360: the server says why, from the same check that found nobody (`no_eligible_recipients_reason`).
  let why='',wanted='';
  const nobody=()=>`Nobody eligible can take this duty.${why?' '+why:''} Ask your coordinator instead, or choose another duty.`;
  const whoCan=el('div',{id:'swap-check','aria-live':'polite'});whoCan.hidden=true;
  let eligible:number|null=null,checking=false;
  const sendButton=()=>form.closest('dialog')?.querySelector<HTMLButtonElement>('button[type=submit]');
  // Send waits for the answer and is off when nobody can take the duty; a failed check leaves it to the server's own.
  // data-held: the New request sheet's own relabel keeps it off too.
  const paintSend=(again=true)=>{const b=sendButton();if(!b){if(again)setTimeout(()=>paintSend(false));return;}  // fields built before the sheet attaches them
   const off=checking||eligible===0;b.disabled=off;b.toggleAttribute('data-held',off);
    if(off)b.setAttribute('aria-describedby','swap-check');else b.removeAttribute('aria-describedby');};
  const syncRecipient=()=>{const off=kind.input.value!=='exchange'||!duty.input.value||checking||!eligible;
    recipient.input.disabled=off;if(off)closePicker(recipient.input);};
  const show=(...nodes:Node[])=>{whoCan.hidden=!nodes.length;whoCan.replaceChildren(...nodes);};
  recipient.input.addEventListener('change',()=>{wanted='';});
  // Who can take it depends on the kind: an exchange (named or open) needs a duty in return, a give-away does not.
  const offerKind=()=>kind.input.value==='give'?'give':'exchange';
  const eligibleFor=async()=>{const id=duty.input.value,k=offerKind();wanted=recipient.input.value||wanted;eligible=null;checking=!!id;setRecipients([]);
    show(...(id?[working('Checking who can take this duty…')]:[]));syncRecipient();paintSend();if(!id){wanted='';return;}
    let r:SwapOptions;
    try{r=await swapChoices({assignment_id:id,kind:k});}
    catch(e){if(sessionChanged(e)||duty.input.value!==id||offerKind()!==k)return;checking=false;
      show(failedNote('Couldn’t check who can take this duty.',e,()=>void eligibleFor()));syncRecipient();paintSend();return;}
    if(duty.input.value!==id||offerKind()!==k)return;  // a later choice is being checked
    const ok=r.recipients.filter(x=>x.eligible!==false);
    setRecipients(ok);
    // A colleague chosen earlier stays chosen only when they can take this duty too.
    if(wanted&&ok.some(x=>x.id===wanted))recipient.input.value=wanted;
    wanted='';
    checking=false;eligible=ok.length;why=r.no_eligible_recipients_reason||'';show(...(ok.length?[]:[note(nobody(),'info')]));syncRecipient();paintSend();};
  duty.wrap.classList.add('span-2');  // the duty's full label (time and clinic) has the form's width
  // A colleague is named only for an exchange; an open offer or a give-away goes to every eligible colleague.
  const syncKind=()=>{const named=kind.input.value==='exchange';recipient.wrap.hidden=!named;syncRecipient();
    // Only the label's words change: its (optional) cue stays.
    const words=[...reason.wrap.querySelector('label')?.childNodes||[]].find(n=>n.nodeType===Node.TEXT_NODE);if(words)words.textContent=named?'Message to them':'Message to colleagues';
    const tip=reason.wrap.querySelector('.hint');if(tip)tip.textContent=`${named?'Your colleague':'Colleagues'} and the reviewers see it: leave out private medical or personal details.`;
    if(!expires.wrap.querySelector('.hint'))hint(expires,'');
    expires.wrap.querySelector('.hint')!.textContent=`Up to ${days} day${days===1?'':'s'}, and before ${named?'both duties':'your duty'}.`;};
  kind.input.addEventListener('change',()=>{syncKind();void eligibleFor();});
  const expires=field('Offer open until','datetime-local','',{required:true});
  const days=Number((ctx.me.department as Row|undefined)?.swap_offer_window_days)||SWAP_LIMITS.offer_window_days;  // the department's offer window
  // Default: the day before the duty, at its start time (within the window); a duty within a day closes a minute before
  // it starts. The latest allowed is the window or the duty's start.
  const updateExpiry=()=>{const a=options.assignments.find(a=>a.assignment_id===duty.input.value);if(!a)return;const start=Date.parse(a.start)-60000;
    const dayBefore=Math.min(Date.parse(a.start)-86400000,Date.now()+days*86400000);
    setDateValue(expires.input,toLocal(new Date(dayBefore>Date.now()?dayBefore:start).toISOString(),zone(ctx)));
    expires.input.max=toLocal(new Date(Math.min(Date.now()+days*86400000,start)).toISOString(),zone(ctx));};
  duty.input.addEventListener('change',updateExpiry);updateExpiry();
  duty.input.addEventListener('change',()=>void eligibleFor());void eligibleFor();
  const reason=area('Message to them','',3);reason.input.maxLength=500;  // optional (#1360)
  // Guidance sits on the fields it is about, as hints (not a standing warning).
  hint(reason,'Your colleague and the reviewers see it: leave out private medical or personal details.');
  syncKind();
  form.append(...(kinds.length>1?[kind.wrap]:[]),duty.wrap,recipient.wrap,whoCan,expires.wrap,reason.wrap);
  if(options.assignments_partial||options.recipients_partial)form.append(note('The list of duties or colleagues is partial. Not all are shown.','warning'));
  return async()=>{const a=options.assignments.find(a=>a.assignment_id===duty.input.value);if(!a)throw new Error('Choose your own future published duty.');
    if(checking)throw new Error('Still checking who can take this duty.');if(eligible===0)throw new Error(nobody());
    const k=kind.input.value;
    await command('swap.offer',{kind:k==='give'?'give':'exchange',publication_id:a.publication_id,assignment_id:a.assignment_id,recipient_person_id:k==='exchange'?recipient.input.value:null,
      expires_at:await instant(dateValue(expires.input)),reason:reason.input.value});await ctx.refresh();
    notify(k==='exchange'?'Offer sent. Your duty stays the same until the swap is completed.':'Offer shown to eligible colleagues. Your duty stays the same until the swap is completed.');};
}

function counterofferForm(ctx:Context,row:Row,options:Row[]){
  const available=options.filter(a=>a.publication_id===row.publication_id&&Date.parse(a.start)>=Date.parse(row.expires_at));
  formDialog(TERMS.offerInReturn,'',form=>{
    // F11 (maintenance): a return duty that cannot work says why, in plain words, and cannot be chosen.
    const duty=select('Your duty in return',available.map(a=>({value:a.assignment_id,label:a.eligible===false&&a.message?`${assignmentLabel(ctx,a)} — ${a.message}`:assignmentLabel(ctx,a),...(a.eligible===false?{disabled:true}:{})})));
    if(available.some(a=>a.eligible!==false))duty.input.value=available.find(a=>a.eligible!==false)!.assignment_id;
    watchDutyFullHint(ctx,duty,available);
    const turnaroundSlot=el('div',{class:'swap-turnaround-slot'});
    const syncTurnaround=()=>{
      const picked=available.find(a=>a.assignment_id===duty.input.value);
      const node=turnaroundNode(picked?.viewer_turnaround??row.viewer_turnaround,'swap-turnaround',{includeIsolated:true});
      turnaroundSlot.replaceChildren(...(node?[node]:[]));
    };
    duty.input.addEventListener('change',syncTurnaround);syncTurnaround();
    const reason=area('Message to them','',3);reason.input.maxLength=500;  // optional (#1360)
    form.append(assignmentCard(ctx,'You would receive',row.offered_assignment,row.viewer_turnaround,turnaroundSlot),duty.wrap,reason.wrap);
    if(!available.length)form.append(note('You have no selectable future duty in this publication with the requested expiry. Withdraw this invitation and arrange a new one.','warning'));
    return async()=>{if(!duty.input.value)throw new Error('Choose an eligible duty or withdraw the invitation.');
      await command('swap.counteroffer',{assignment_id:duty.input.value,reason:reason.input.value},row.id,row.revision);notify('Sent. They confirm the pair next. The rota changes only after independent approval and publication.');await ctx.refresh();};
  },TERMS.offerInReturn);
}

function prepareForm(ctx:Context,row:Row){
  // Preparing never changes published duties; what happens after the final approval is a Department setting.
  const after=(ctx.me.department as Row).swap_auto_publish??true?'After the final approval the swap is published automatically.':'After the final approval a coordinator publishes it.';
  formDialog('Prepare consented amendment',`This creates one draft with both substitutions; published duties stay as they are. Full validation must succeed or neither substitution nor the draft is saved. ${after}`,form=>{
    const urgency=select('Amendment pathway',[{value:'routine',label:'Routine review route'},{value:'urgent',label:'Explicitly configured urgent amendment route'}],'routine');
    const reason=reasonField('Preparation reason');form.append(urgency.wrap,reason.wrap);
    return async()=>{const result=await command('swap.prepare',{urgency:urgency.input.value,reason:reason.input.value},row.id,row.revision);
      ctx.setWorkspace(result.workspace.id);ctx.navigate('schedule');await ctx.refresh();notify('Both substitutions were prepared and validated. Submit the draft for independent review.');};
  },'Prepare draft amendment');
}

export type SwapHistoryEvent={action:string;reason?:string|null;actor?:string|null;actor_person_id?:string|null};
/** What happens next on a swap and who it waits on (the status tip and the side panel). */
export const swapNext=(r:Row,ctx?:Context,history?:readonly SwapHistoryEvent[])=>{
  const declined=swapDeclinedBy(r,history);
  if(declined)return ctx?.me.person_id&&r.recipient_person_id===ctx.me.person_id?'You declined this swap offer':`Declined by ${declined}`;
  // Its end as it was recorded: the real reason, not one read from the clock.
  const end=({withdrawn:'swap.ended',expired:'swap.expired'} as Record<string,string>)[r.effective_status],ended=end&&history?.find(e=>e.action===end);
  if(ended&&ended.reason)return ended.reason;
  if(r.effective_status==='offered'&&r.open_offer&&!r.recipient_person_id){
    if(r.audience_failed)return 'Withdraw this offer and offer it again to retry';
    // F12: the server found nobody to tell; never "waiting" for a colleague who cannot exist.
    // SW-03: one sentence (the status word already says nobody can take it); the server's per-colleague refusal is not
    // repeated, as it speaks of "the person taking this duty" when there is none.
    if(r.no_eligible_recipients)return 'Withdraw it and ask your coordinator to find cover';
    return r.audience_pending?'Checking eligibility before notifying colleagues'
      :`Waiting for an eligible colleague to ${r.kind==='give'?'accept this duty':'offer a duty in return'}`;
  }
  // Whose turn it is is the status word ("Waiting for your reply", "Waiting for Staff 02(test)"): this line names only the step.
  return (({
  // Said to whoever's step it is; the one who asked reads what the colleague does.
  offered:ctx?.me.identity_id&&r.proposer_id===ctx.me.identity_id?r.kind==='give'?'They accept or decline it':'They choose a duty to give you'
    :r.kind==='give'?'Accept the duty':'Offer a duty in return',
  counteroffered:r.kind==='give'?'Confirm the hand-over':'Confirm the pair',
  accepted:r.prepare_refusal?`Could not be prepared automatically (${r.prepare_refusal.message}); a coordinator prepares it`:'Both agreed; a coordinator prepares the rota change',
  reviewing:r.publish_refusal?`Approved, but not published automatically (${r.publish_refusal.message}); a coordinator publishes it`:'The rota change is waiting for independent approval',
  published:'Published in the rota',expired:r.confirmed_at?'Not approved before the first duty began; the published rota counts':'Nobody acted before it expired',stale:'The rota changed since this was offered',
  access_revoked:'One person no longer has access',withdrawn:'Withdrawn before it was published',rejected:'Closed by a coordinator or approver',
} as Record<string,string>)[r.effective_status]||'');};
/** The next steps on a swap for this person: a button for what waits on them, the rest in the row menu. Both people must
 *  agree; either can withdraw before publication. */
export function swapActions(ctx:Context,row:Row):{buttons:HTMLElement[];menu:RowAction[]}{
  const staff=permitted(ctx,CAPABILITY.STAFF)&&ctx.me.staff_swap_access;
  const state=row.effective_status,open=['offered','counteroffered','accepted','reviewing'].includes(state),out:HTMLElement[]=[];
  // The invited colleague, or anyone the open offer is shown to (the server lists it only to eligible colleagues).
  const unclaimed=row.open_offer&&!row.recipient_person_id&&row.proposer_id!==ctx.me.identity_id;
  const give=row.kind==='give',recipient=staff&&state==='offered'&&(row.recipient_person_id===ctx.me.person_id||unclaimed);
  // A give-away is taken as it is; an exchange needs one of the recipient's own duties in return.
  if(recipient&&give){const gap=turnaroundWords(row.viewer_turnaround,{includeIsolated:true});out.push(formButton(TERMS.acceptDuty,()=>confirmAction(TERMS.acceptDuty,
    `You would take ${assignmentLabel(ctx,row.offered_assignment)} and give nothing in return.${gap?` Your turnaround: ${gap}.`:''} ${row.proposer_name} confirms next, then a coordinator updates the rota.`,async reason=>{
      await command('swap.accept',{reason},row.id,row.revision);notify('Accepted. They confirm next, then a coordinator updates the rota.');await ctx.refresh();
    },TERMS.acceptDuty,undefined,true,false,'Reason',true),'secondary small'));}  // #1360: an optional note, stored as typed
  if(recipient&&!give)out.push(button(TERMS.offerInReturn,async()=>{
    // The offered duty in full (participation, overtime) and your own duties to choose from.
    const [full,options]=await Promise.all([get<{swap:Row}>('/api/swaps/'+row.id),swapChoices({swap_id:row.id}).catch(()=>swapOptions())]);counterofferForm(ctx,full.swap,options.assignments);},'secondary small'));
  if(staff&&row.proposer_id===ctx.me.identity_id&&state==='counteroffered')out.push(formButton('Confirm swap',()=>confirmAction('Confirm swap',
    `${give?`${row.recipient_name} takes ${assignmentLabel(ctx,row.offered_assignment)}; you receive no duty in return`:`Your received duty: ${assignmentLabel(ctx,row.counteroffered_assignment)}`}. The published rota remains unchanged until independent approval and publication.`,async reason=>{
      const done=(await command('swap.confirm',{reason},row.id,row.revision)).swap;
      notify(done?.effective_status==='reviewing'?'Swap confirmed. The rota change was prepared and sent for independent approval.'
        :done?.prepare_refusal?`Swap confirmed. It could not be prepared automatically (${done.prepare_refusal.message}); a coordinator prepares it.`:'Swap confirmed. A coordinator prepares the rota change next.');
      await ctx.refresh();
    },'Confirm swap',undefined,true,false,'Reason',true),'secondary small'));  // #1360: an optional note, stored as typed
  if(permitted(ctx,CAPABILITY.COORDINATOR)&&state==='accepted')out.push(formButton('Prepare amendment',()=>prepareForm(ctx,row),'secondary small'));
  if(permitted(ctx,CAPABILITY.COORDINATOR,CAPABILITY.APPROVER)&&row.workspace_id)out.push(button('Open rota',()=>{ctx.setWorkspace(row.workspace_id);ctx.navigate('schedule');},'secondary small'));
  const menu:RowAction[]=[];
  if(staff&&open&&(row.proposer_id===ctx.me.identity_id||(row.recipient_person_id===ctx.me.person_id&&(!row.recipient_id||row.recipient_id===ctx.me.identity_id)))){
    const declining=state==='offered'&&row.recipient_person_id===ctx.me.person_id&&row.proposer_id!==ctx.me.identity_id;
    menu.push({label:declining?'Decline offer':'Withdraw from swap',icon:'close',danger:true,run:()=>confirmAction(
      declining?'Decline swap offer':'Withdraw from swap',
      row.open_offer&&!row.recipient_person_id?'The offer stops and your duty stays as published.':'The swap stops and both duties stay as published. Your colleague is told.',
      async reason=>{await command('swap.withdraw',{reason},row.id,row.revision);notify(declining?'Offer declined.':'Swap withdrawn.');await ctx.refresh();},
      declining?'Decline offer':'Withdraw',undefined,true)});
  }
  if(permitted(ctx,CAPABILITY.COORDINATOR,CAPABILITY.APPROVER)&&open)menu.push({label:'Decline swap',icon:'close',danger:true,run:()=>declineSwap(ctx,row)});
  return {buttons:out,menu};
}
/** Declining also archives the swap's unpublished rota change (issue 2740), so nothing is left to overlap the next swap. */
const declineSwap=(ctx:Context,row:Row)=>confirmAction('Decline swap request','Close this request without changing published duties. Both people are told.',async reason=>{
  await command('swap.reject',{reason},row.id,row.revision);notify('Swap declined.');await ctx.refresh();},'Decline swap');
/** Issue 2740: a swap's rota change whose review went out of date (approved leave, say) is said in words, not only in
 *  the "?" help. The worker makes it anew within minutes, or ends the swap (issue 4801); declining it stays possible. */
export const SWAP_BEING_PREPARED='Something changed after this swap was sent, such as approved leave. Its rota change is being prepared again: look again in a few minutes. If the swap no longer fits, it ends and both people are told.';
function outdatedSwap(ctx:Context,swapId:string):HTMLElement{
  const decline=permitted(ctx,CAPABILITY.COORDINATOR,CAPABILITY.APPROVER)
    ?formButton('Decline swap',async()=>declineSwap(ctx,(await get<{swap:Row}>('/api/swaps/'+encodeURIComponent(swapId))).swap),'secondary small'):null;
  const said=note(SWAP_BEING_PREPARED,'warning');
  if(decline)said.append(' ',decline);
  return said;
}

/** D5: a published rota offers Urgent only while the rota route in force has urgent steps (maintenance: the route's
 *  definition.urgent_steps). Who is notified at once is those steps' role and number of people. Changing it is the
 *  route's own versioned flow: an admin proposes, another approver activates. */
function urgentSection(ctx:Context,routes:Row[],phone=false):HTMLElement{
  const today=departmentToday();
  const live=routes.find(r=>r.status==='active'&&r.purpose!=='swap'&&r.starts_on<=today&&(!r.ends_on||today<r.ends_on));
  const steps=(live?.definition.urgent_steps||[]) as ReviewStep[];
  const who=steps.map(st=>`${plural(st.approvals_required||1,roleLabel(st.role||APPROVER_ROLE).toLowerCase())}`).join(', then ');
  const change=permitted(ctx,CAPABILITY.ADMIN)&&!phone?formButton(live?'Change…':'Set up…',()=>routeForm(ctx,live,!!live,true),'secondary'):null;
  return el('section',{class:'urgent-route'},sectionHead('Urgent approval','',change),
    el('div',{class:'panel urgent-route-state'},steps.length?badge('On','ok'):badge('Off','neutral'),
      steps.length?el('span',{},`${who} notified at once`):''));
}

type Action={key:string;label:string};
/** Who may decide their own work. Admins manage it; approvers and auditors can see it. */
async function selfApprovalSection(ctx:Context):Promise<HTMLElement>{
  /** `limits.default_days` (maintenance): how long a new permission runs by default. */
  const data=await get<{actions:Action[];permissions:Row[];limits?:{default_days?:number};grantable?:Grantable}>('/api/self-approval');
  const admin=permitted(ctx,CAPABILITY.ADMIN);
  const label=(key:string)=>data.actions.find(a=>a.key===key)?.label||key;
  const who=(p:Row)=>p.subject||`Everyone with the ${roleLabel(String(p.role)).toLowerCase()} role`;
  const stage=(p:Row):[string,Tone|'']=>(({active:['Active','ok'],upcoming:['Starts later','info'],ended:['Ended','neutral']} as Record<string,[string,Tone]>)[p.state]||[p.state,'']);
  const section=el('section',{'data-no-footer-lift':''},sectionHead('Self-approval permissions','',
    admin?formButton('Add permission',()=>selfApprovalForm(ctx,data.actions,data.limits?.default_days,data.grantable),'secondary'):null));
  const list=dataTable<Row>({id:'self-approval',noun:['permission','permissions'],rows:data.permissions,rowId:r=>r.id,
    // F-A2: the reason wraps, so Status stays beside the row's actions at 1280 instead of under them.
    searchLabel:'Search permissions',searchPlaceholder:'Person, role or reason',defaults:{group:'state',wrap:['reason']},
    empty:['Nobody can approve their own work',''],
    columns:[
      {key:'who',label:'Who',search:'related',text:who,cell:p=>el('strong',{},who(p))},
      {key:'actions',label:'May decide their own',text:p=>(p.actions as string[]).map(label).join(' '),cell:p=>{const unusable=(p.unusable_actions||[]) as string[],list=pillList((p.actions as string[]).map(a=>el('span',{class:'tag-chip'},label(a))),{label:['action','actions']});  // one line, +N (LIVE-56)
        // SW3-B-18 (maintenance): a granted action nobody it covers can do is kept as granted, and said: it is never used.
        if(!unusable.length)return list;const b=badge(`Never used: ${unusable.map(label).join(', ')}`,'warn');b.dataset.tip='Their roles cannot do this work themselves.';return el('span',{},list,' ',b);}},
      {key:'dates',label:'Dates',sort:p=>String(p.starts_on),cell:p=>dateUnits([formatDate(p.starts_on),'– '+(p.ends_on?formatDate(lastIncludedDate(p.ends_on)):p.end_label||'No end date')])},
      {key:'reason',label:'Reason',text:p=>String(p.reason),cell:p=>p.reason},
      // SW3-B-20: an ended permission says when, by whom and why it ended (its dates are the ones it was granted for).
      {key:'state',label:'Status',facet:p=>stage(p)[0],cell:p=>{const e=p.ended as {at?:string;by_name?:string|null;reason?:string}|null|undefined;
        return e?.at?el('span',{},badge(...stage(p)),el('small',{class:'muted grant-ended'},` ${formatDate(e.at,zone(ctx))}${e.by_name?` by ${e.by_name}`:''}${e.reason?` · “${e.reason}”`:''}`)):badge(...stage(p));}},
    ],
    rowActions:p=>admin&&p.state!=='ended'?[{label:'End permission',icon:'close',danger:true,run:()=>confirmAction('End permission',`${who(p)} will need a second person again.`,async reason=>{
      // SW3-D-17: the reply is the ended permission: the row says Ended at once, not after the page reads again.
      const r=await command<{permission?:Row}>('self_approval.revoke',{reason},p.id,p.revision);
      // The reply is the row as stored (no subject or state): a revoked permission is Ended (independence.permission_state).
      if(r?.permission?.revoked){data.permissions[data.permissions.indexOf(p)]={...p,...r.permission,state:'ended',ended:{at:new Date().toISOString(),by_name:ctx.me.display_name,reason}};list.refresh();}
      // The page reads again behind it (the dialog does not wait for that read).
      notify('Permission ended.');void ctx.refresh();},'End permission')}]:[]});
  section.append(el('div',{class:'panel'},list.root));
  return section;
}
/** The actions each person and each role can take as their own work (maintenance, from INDEPENDENT_ACTION_ROLES). */
type Grantable={identities:Record<string,string[]>;roles:Record<string,string[]>};
async function selfApprovalForm(ctx:Context,actions:Action[],days?:number,grantable?:Grantable){
  // The people to choose from load first (the button shows it is busy); if they cannot be read, say so and offer Retry.
  let access:{identities:Row[]};
  try{access=await get<{identities:Row[]}>('/api/access');}
  catch(e){if(sessionChanged(e))return;
    notify(couldntLoad('the people to choose from',e),'error',{label:'Retry',run:()=>selfApprovalForm(ctx,actions,days,grantable)},e);return;}
  formDialog('Add a self-approval permission','Lets a person, or everyone with a role, decide their own work for the actions you tick. Every use still needs a reason and is recorded.',form=>{
    const kind=select('Applies to',[{value:'person',label:'One person'},{value:'role',label:'Everyone with a role'}],'person');
    const person=select('Person',access.identities.filter(i=>!i.disabled).map(i=>({value:i.id,label:String(i.display_name)})));
    const role=select('Role',ROLE_NAMES.map(r=>({value:r,label:roleLabel(r)})),APPROVER_ROLE);
    const boxes=actions.map(a=>({key:a.key,box:check(a.label,false)}));
    const today=departmentToday();
    const start=field('From','date',today,{required:true}),until=field('Until (included)','date'),reason=area('Reason','');reason.input.required=true;lastDayIncluded(until.input);
    // D4: an end date by default (the server's default length from the start, until one is typed; left empty, the
    // server applies the same default); an open-ended permission is the explicit "No end date".
    let typed=false;until.input.addEventListener('input',()=>{typed=true;});
    const defaultEnd=()=>{const s=dateValue(start.input);if(days&&!typed&&s)setDateValue(until.input,new Date(Date.parse(s+'T12:00:00Z')+days*86400000).toISOString().slice(0,10));};
    for(const t of ['input','change'])start.input.addEventListener(t,defaultEnd);defaultEnd();
    const noEnd=check('No end date',false);
    // F-A3: "No end date" empties the end (the dates then read open-ended); unticked, the end it had comes back.
    let kept='';until.input.placeholder='No end date';
    const syncEnd=()=>{const open=noEnd.input.checked,cur=dateValue(until.input);if(open&&cur){kept=cur;setDateValue(until.input,'');until.input.dispatchEvent(new Event('change'));}
      else if(!open&&!cur&&kept){setDateValue(until.input,kept);until.input.dispatchEvent(new Event('change'));}until.input.disabled=open;};
    noEnd.input.addEventListener('change',syncEnd);syncEnd();
    // SW3-B-18: only the actions the chosen person or role can do as their own work are offered (a permission for work
    // they can never do would never be used); the server refuses the rest too.
    const none=note('Their roles cannot do any of this work themselves, so there is nothing to grant.','info');none.classList.add('span-2');
    const offer=()=>{const can=!grantable?null:kind.input.value==='person'?grantable.identities[person.input.value]||[]:grantable.roles[role.input.value]||[];
      for(const b of boxes){const ok=!can||can.includes(b.key);b.box.wrap.hidden=!ok;if(!ok)b.box.input.checked=false;}
      none.hidden=boxes.some(b=>!b.box.wrap.hidden);};
    const sync=()=>{person.wrap.hidden=kind.input.value!=='person';person.input.required=!person.wrap.hidden;role.wrap.hidden=kind.input.value!=='role';offer();};
    for(const x of [kind.input,person.input,role.input])x.addEventListener('change',sync);sync();
    form.append(kind.wrap,person.wrap,role.wrap,el('fieldset',{class:'multi-field span-2'},el('legend',{},'May decide their own'),el('div',{class:'check-grid'},...boxes.map(b=>b.box.wrap)),none),dateRange('Dates',start,until),noEnd.wrap,reason.wrap);
    return async()=>{
      const picked=boxes.filter(b=>b.box.input.checked).map(b=>b.key);
      if(!picked.length)throw new Error('Tick at least one action.');
      const open=noEnd.input.checked;
      const value={actions:picked,starts_on:dateValue(start.input),ends_on:open?null:dateValue(until.input)||null,...(open?{no_end_date:true}:{}),reason:reason.input.value,
        ...(kind.input.value==='person'?{identity_id:person.input.value}:{role:role.input.value})} as SelfApprovalInput;
      await command('self_approval.grant',value);notify('Permission added.');await ctx.refresh();
    };
  },'Add permission');
}
