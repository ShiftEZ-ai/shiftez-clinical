import {command,get,sessionChanged} from './api.js';
import {area,button,el,formDialog,labelOf,note,notify,readFailed,select,statusBadge,table} from './dom.js';
import {skeleton} from './loading.js';
import {dockPanel} from './side_panel.js';
import {recordText} from './record_text.js';
import type {Context} from './forms.js';
import type {AssignmentTypeInput,RequirementSegment} from './generated.js';

type PendingStaffing={
  proposal:{id:string;revision:number;reason:string};
  current:AssignmentTypeInput;
  proposed:AssignmentTypeInput;
  may_approve:boolean;
};

const readStaffing=(dutyTypeId?:string)=>get<{proposals:PendingStaffing[]}>(
  '/api/rules/duty-staffing-proposals'+(dutyTypeId?`?duty_type_id=${encodeURIComponent(dutyTypeId)}`:''));

export function staffingChanges(current:AssignmentTypeInput,proposed:AssignmentTypeInput){
  const fields=(type:AssignmentTypeInput)=>{
    const {name,description,short_code,starts_on,ends_on,active,definition}=type;
    const record={name,description,short_code,starts_on,ends_on,active};
    return {...record,...definition};
  };
  const before:Record<string,unknown>=fields(current);
  const after=fields(proposed);
  return Object.entries(after).flatMap(([key,value])=>JSON.stringify(value)===JSON.stringify(before[key])
    ?[]:[{key,current:before[key],proposed:value}]);
}

export function pendingDutyStaffing(dutyTypeId:string){
  const status=el('div',{class:'span-2',role:'status'});
  const load=()=>void readStaffing(dutyTypeId).then(({proposals})=>{
    const pending=proposals[0];
    status.replaceChildren(...(pending?[el('p',{},statusBadge('proposed','Waiting for staffing approval')),
      el('p',{},pending.proposal.reason),el('p',{class:'muted'},'The current limits apply until an independent approver activates the change in Rules.')]:[]));
  }).catch(error=>status.replaceChildren(readFailed('staffing approval status',error,load)));
  load();
  return status;
}

function reviewChange(ctx:Context,entry:PendingStaffing){
  const names=new Map(Object.values(ctx.catalogues).flat().map(row=>[row.id,labelOf(row)]));
  const name=(id:string)=>names.get(id);
  const describe=(key:string,value:unknown)=>{
    if(key==='requirements'){
      const segments=(value||[]) as RequirementSegment[];
      return segments.length?el('ul',{},...segments.map(segment=>{
        const {from_minute,to_minute,minimum,maximum,target,capabilities,distinct_capability_seats}=segment;
        const counts=`Minimum ${minimum??'default'}, maximum ${maximum??'unlimited'}`;
        const interval=!from_minute&&to_minute==null?'Whole duty':`Minute ${from_minute??0} to ${to_minute??'duty end'}`;
        const skills=(capabilities||[]).map(c=>`${name(c.capability_id)||'Capability'}: ${c.minimum}`);
        return el('li',{},[interval,counts,target==null?'':`Target ${target}`,
          ...skills,distinct_capability_seats?'Distinct seats':''].filter(Boolean).join(' · '));
      })): 'No requirements';
    }
    if(Array.isArray(value)&&value.length&&typeof value[0]==='object')
      return el('ul',{},...value.map(item=>el('li',{},recordText(key,item,name))));
    return recordText(key,value,name);
  };
  formDialog(`Review staffing for ${entry.current.name}`,
    'The current duty type applies until an independent approver activates this version.',form=>{
      const reason=area('Decision reason','');
      reason.input.required=true;
      const options=[...(entry.may_approve?[{value:'activate',label:'Approve and activate'}]:[]),
        {value:'decline',label:'Decline proposal'}];
      const choice=select('Decision',options,'',true,'Choose a decision');
      form.append(el('p',{class:'span-2'},'Proposed reason: ',entry.proposal.reason),
        el('div',{class:'span-2'},table(['Change','Current','Proposed'],
          staffingChanges(entry.current,entry.proposed).map(change=>[
            change.key.replaceAll('_',' ').replace(/^./,c=>c.toUpperCase()),
            describe(change.key,change.current),describe(change.key,change.proposed)]))),
        ...(entry.may_approve?[]:[note('Another authorised person must approve this staffing change.','warning')]),
        choice.wrap,reason.wrap);
      return async()=>{
        const activate=choice.input.value==='activate';
        await command(activate?'policy.activate':'policy.decline',
          {catalogue:'assignment_types',reason:reason.input.value},entry.proposal.id,entry.proposal.revision);
        notify(activate?'Staffing change approved and active.':'Staffing proposal declined.');
        await ctx.refresh();
      };
    },'Save decision');
}

export function dutyStaffingReviews(ctx:Context){
  dockPanel({key:'pending-rules',title:'Duty staffing approvals',sub:'Review proposed duty type changes before they apply.',width:640,build:({body,close})=>{
    let loads=0;
    const load=()=>{
      const mine=++loads;
      body.replaceChildren(skeleton('lines','Loading duty staffing proposals…'));
      void readStaffing().then(({proposals})=>{
        if(!body.isConnected||mine!==loads)return;
        body.replaceChildren(...(proposals.length?proposals.map(entry=>el('section',{class:'form-section'},
          el('h3',{},entry.current.name),el('p',{},entry.proposal.reason),
          button('Review '+entry.current.name,()=>{close();reviewChange(ctx,entry);},'secondary')))
          :[note('No duty staffing changes are waiting for approval.')]));
      }).catch(error=>{
        if(!body.isConnected||mine!==loads||sessionChanged(error))return;
        body.replaceChildren(readFailed('duty staffing proposals',error,load));
      });
    };
    load();
  }});
}
