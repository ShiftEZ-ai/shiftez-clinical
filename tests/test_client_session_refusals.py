"""Session refusals disclose only guidance appropriate to the action and current, visible saved seats."""
import json

import pytest

from tests.test_client_app_fragments import cut
from tests.test_client_read_recovery import run
from tests.test_client_supervisor_options import ACCOUNT, MOVE


REFUSE = MOVE + ACCOUNT + r"""
const serve=globalThis.fetch,footer=[];
window.addEventListener('rota-save-failed',e=>footer.push(e.detail.message));
const refused=(message='Private record 73',code='NOT_FOUND',seats=[])=>new Response(JSON.stringify({error:{
  message,code,details:{recoverable:true,seats,findings:[{severity:'error',message:'Private finding'}]}}}),
  {status:code==='NOT_FOUND'?404:409,headers:{'content-type':'application/json'}});
const recovery=view=>({
  Exchange:'Open Exchange two assignments again and check the details.',
  Copy:'Select the sessions and open Copy again.',
  fork:'Check the source rota before using New private draft again.',
  previous:'Open New rota and review the settings under Copy a previous rota.',
  'the rota':'Check the latest rota on Schedule.',
}[view]||'Reopen '+view+' and check the details.');
const words=(view,reading)=>'This change couldn’t be '+(reading?'checked':'made')+'. '+recovery(view)+
  ' If this continues, ask an authorized coordinator for help.';
const focusedError=form=>{
  assert.equal(document.activeElement?.getAttribute('role'),'alert');
  assert.ok(form.contains(document.activeElement));
  assert.equal(document.activeElement.tabIndex,-1);
};
const buttonText=(node,label)=>node.querySelectorAll('button').find(b=>b.textContent.trim()===label);
"""


@pytest.mark.parametrize('phase', ['preview', 'apply', 'cancel', 'clear', 'retry', 'late', 'selecting'])
def test_fix_list_discards_a_refused_replacement_and_only_applies_a_new_plan(client_modules, phase):
    run(client_modules, f"const phase='{phase}';" + REFUSE + r"""
const {issuesPage}=await mod('issues.js');
const finding={severity:'error',code:'UNAVAILABLE',message:'Absent',person_id:'p1',shift_id:'from',...at};
workspace.validation={fingerprint:'current',findings:[finding]};
let deny=false;const applied=hold(),success=hold();
globalThis.fetch=async(path,opts)=>{
  if(path.endsWith('/replace-preview')){
    const q=JSON.parse(opts.body);previews.push(q);
    if(phase==='selecting'&&previews.length===1){applied.send();await success.promise;}
    if(deny)return refused();
    return json({plan_hash:'plan-'+previews.length,replaceable:1,open:0,
      plan:[{keys:q.keys,replacement_id:'s1',replacement_name:'First replacement'}]});
  }
  if(path==='/api/commands'){
    writes.push(JSON.parse(opts.body));
    if(deny){
      applied.send();if(phase==='late')await success.promise;
      return phase==='apply'?refused():fail();
    }
    success.send();
    return json({workspace:{...workspace,revision:5},shifts:[],removed_shift_ids:[],
      issues:{added:[],removed:previews.at(-1).keys},plan:[]});
  }
  return json({workspace,shifts,current_fingerprint:'current'});
};
await issuesPage(main,'w1',{zone:()=> 'UTC',editable:()=>true,rows:()=>[],find:()=>undefined,name:()=> 'Synthetic staff'});
await settle();
const replace=()=>buttonText(main,'Replace…'),apply=()=>buttonText(main,'Apply 1 replacement');
assert.ok(replace(),main.textContent);replace().click();await settle();
if(phase==='selecting'){
  await applied.promise;
  const row=main.querySelectorAll('.bulk-check').find(b=>!b.getAttribute('aria-label')?.startsWith('Select all'));
  assert.ok(row?.checked);
  // Even restoring the original selection cannot revive an earlier request.
  for(const checked of [false,true]){
    row.checked=checked;row.dispatchEvent(new Event('change',{bubbles:true}));
    assert.equal(main.textContent.includes('1 selected'),checked);
  }
  success.send();await settle();
  assert.doesNotMatch(main.textContent,/First replacement|Apply 1 replacement|Retry/);
  assert.deepEqual(writes,[]);
  replace().click();await settle();assert.ok(apply());assert.equal(previews.length,2);
}else{
const old=apply();assert.ok(old,main.textContent);assert.match(main.textContent,/First replacement/);
deny=true;
if(phase==='preview')replace().click();else{old.click();await applied.promise;}
await settle();
if(!['preview','apply'].includes(phase)){
  const retry=()=>buttonText(main,'Retry');
  if(phase!=='late')assert.ok(retry(),main.textContent);
  if(phase==='retry'){
    deny=false;retry().click();await success.promise;await settle();
    assert.equal(writes.length,2);assert.deepEqual(writes[1],writes[0]);assert.ok(!retry());
  }else{
    const detached=retry();
    (phase==='clear'?body.querySelector('.sel-clear'):buttonText(main,'Cancel')).click();
    success.send();await settle();
    assert.doesNotMatch(main.textContent,/Retry|First replacement|Apply 1 replacement/);
    detached?.click();await settle();assert.equal(writes.length,1);
  }
}else{
await settle();
assert.ok(body.textContent.includes(words('the Fix list',phase==='preview')),body.textContent);
assert.doesNotMatch(body.textContent,/Private|First replacement|Apply 1 replacement|Retry/);
assert.match(main.textContent,/1 selected/);
assert.deepEqual(footer,phase==='apply'?[words('the Fix list',false)]:[]);
old.click();await settle();assert.equal(writes.length,phase==='apply'?1:0);
deny=false;replace().click();await settle();apply().click();await success.promise;await settle();
assert.equal(writes.at(-1).payload.plan_hash,'plan-'+previews.length);assert.equal(writes.at(-1).expected_revision,4);
assert.equal(writes.length,phase==='apply'?2:1);assert.doesNotMatch(main.textContent,/First replacement/);
}
}
""")


@pytest.mark.parametrize('phase', ['options', 'preview', 'command'])
@pytest.mark.parametrize('scenario', ['hidden', 'former', 'redirected', 'new', 'overnight', 'move'])
def test_not_found_keeps_edits_but_only_names_the_action(client_modules, phase, scenario):
    run(client_modules, f"const phase='{phase}',scenario='{scenario}';" + REFUSE + r"""
const {shiftForm}=await mod('forms.js');
const moving=scenario==='move',adding=scenario==='overnight'||scenario==='new',shift=shifts[0];
const view=moving?'Move':adding?'Add session':'the session',safe=words(view,phase!=='command');
if(scenario==='overnight')Object.assign(shift,{start:'2026-10-04T21:00:00Z',end:'2026-10-05T06:00:00Z'});
if(!moving)shift.participants=[{...seat('p1',scenario==='former'?'staff':'trainee'),supervisor_person_id:'s1'},seat('s1'),seat('s2')];
const sent=hold(),later=hold();let deny=false;
globalThis.fetch=async(path,opts)=>{
  if(path.startsWith('/api/people-picker?')||path.endsWith('/lead-context')||path.startsWith('/api/time'))return serve(path,opts);
  const q=JSON.parse(opts.body),which=path.endsWith('supervisor-options')?'options':path.endsWith('/preview')?'preview':'command';
  (which==='options'?options:which==='preview'?previews:writes).push(q);
  if(deny&&phase===which){
    sent.send();await later.promise;
    return refused('Private '+scenario+' 73','NOT_FOUND',[{assignment_id:'seat-p1',person_id:'p1'}]);
  }
  if(which==='options')return json(scenario==='former'||scenario==='overnight'?answer(q,{is_trainee:false,eligible_ids:[],decisions:[]}):
    answer(q,{eligible_ids:['s1','s2'],decisions:[decision('s1',true),decision('s2',true)]}));
  return json(preview);
};
if(moving)moveAssignmentDialog(ctx,{workspace,shifts},'seat-p1','new');
else shiftForm(ctx,{workspace,shifts},adding?undefined:shift,{shift});
await settle();
const form=document.querySelector('form');
if(adding){buttonText(form,'Add participant').click();change(named(form,'Participant'),'p1');await settle();}
const link=named(form,'Named supervisor');
if(moving){change(link,'s1');change(form.querySelector('textarea'),'Keep this reason');}
if(scenario==='redirected')change(link,'s2');
if(scenario==='new'){
  buttonText(form,'Add participant').click();
  change(form.querySelectorAll('select').filter(i=>i.getAttribute('name')==='Participant')[1],'s1');
  change(named(form,'Participation role'),'trainee');await settle();
  change(link,'s1');assert.equal(link.value,'s1');
}
await settle();
const held=link.value,before=JSON.stringify(shifts);
deny=true;
if(phase==='preview')buttonText(form,'Calculate draft impact').focus();
if(phase==='command')form.querySelectorAll('button').find(b=>b.getAttribute('type')==='submit').focus();
if(phase==='options')api.forgetReads(new Set(['catalogue']));
else if(phase==='preview')calculate(form);
else submit(form);
await sent.promise;
if(moving&&phase==='command')change(form.querySelector('textarea'),'Keep the later edit');
later.send();await settle();
assert.ok(form.isConnected);assert.ok(form.textContent.includes(safe),form.textContent);
if(phase!=='options')focusedError(form);
assert.doesNotMatch(form.textContent,/Private|Retry|Check again|Grant skill|Not saved yet|seat-p1|Clear supervisor link/);
assert.equal(link.value,held);assert.ok(link.disabled);assert.doesNotMatch(link.parentElement.textContent,/Synthetic s[12]/);
assert.ok(form.querySelectorAll('button').find(b=>b.getAttribute('type')==='submit').disabled);
assert.deepEqual(footer,phase==='command'?[safe]:[]);
if(moving)assert.equal(form.querySelector('textarea').value,phase==='command'?'Keep the later edit':'Keep this reason');
else assert.equal(named(form,'Participant').value,'p1');
if(scenario==='overnight'){
  const duty=phase==='command'?writes[0].payload:phase==='preview'?previews[0].payload:options.at(-1).shift;
  assert.ok(duty.start.startsWith('2026-10-04T21:00'));assert.ok(duty.end.startsWith('2026-10-05T06:00'));
  assert.equal(duty.participants[0].supervisor_person_id,null);
}
const requests=[options.length,previews.length,writes.length];
submit(form);calculate(form);api.forgetReads(null);await settle();await tick(900);
assert.deepEqual([options.length,previews.length,writes.length],requests);
assert.equal(JSON.stringify(shifts),before);
""")


@pytest.mark.parametrize('phase', ['preview', 'command'])
def test_move_keeps_both_matched_sessions_and_ignores_order_and_unmatched_seats(client_modules, phase):
    run(client_modules, f"const phase='{phase}';" + REFUSE + r"""
for(const [id,name,index] of [['one','Source trainee',0],['two','Destination trainee',2]]){
  people.push({id,display_name:name});shifts[index].participants.push({...seat(id,'trainee'),supervisor_person_id:'s1'});
}
people.push({id:'private',display_name:'Private person'});
const visible=['one','two'].map(person_id=>({assignment_id:'seat-'+person_id,person_id}));
const mixed=[...visible,{assignment_id:'seat-p1',person_id:'p1'},{assignment_id:'seat-one',person_id:'private'},
  {assignment_id:'unknown',person_id:'two'},null];
let seats;
globalThis.fetch=async(path,opts)=>{
  if(path!==(phase==='preview'?'/api/planner/preview':'/api/commands'))return serve(path,opts);
  (phase==='preview'?previews:writes).push(JSON.parse(opts.body));
  return refused('Private detail','SUPERVISOR_UNAVAILABLE',seats);
};
let shown;
for(seats of [visible,mixed,[...mixed].reverse()]){
  moveAssignmentDialog(ctx,{workspace,shifts},'seat-p1','new');await settle();
  const form=document.querySelectorAll('form').at(-1),target=named(form,'Move to session');
  change(named(form,'Named supervisor'),'s1');change(form.querySelector('textarea'),'Keep reason');
  if(phase==='preview')calculate(form);
  else{
    // Command preparation awaits a digest. A fixed number of event-loop turns can finish before dispatch.
    const failed=hold();
    window.addEventListener('rota-save-failed',e=>failed.send(e.detail),{once:true});
    submit(form);
    assert.equal((await failed.promise).code,'SUPERVISOR_UNAVAILABLE');
  }
  await settle();
  assert.match(form.textContent,/source session.*Source trainee.*destination session.*Destination trainee/i);
  assert.doesNotMatch(form.textContent,/Private|seat-|unknown|additional|also failed|other failures|Retry/);
  if(shown)assert.equal(form.textContent,shown);else shown=form.textContent;
  const count=[options.length,previews.length,writes.length];
  change(target,'old');await settle();submit(form);calculate(form);await tick(900);
  assert.match(form.textContent,/source session.*Source trainee/i);assert.doesNotMatch(form.textContent,/Destination trainee/);
  assert.deepEqual([options.length,previews.length,writes.length],count);
  form.closest('dialog').remove();
}
""")


def test_redo_and_overnight_bulk_refuse_without_details_or_replay_and_leave_other_404s_alone(client_modules):
    run(client_modules, REFUSE + r"""
const {previewBulk,applyBulk}=await mod('bulk_change.js');
const bulk={items:[{item_kind:'shift.create',payload:{workspace_id:'w1',...at,end:'2026-10-05T06:00:00Z'}}],reason:'Add sessions'};
let ok=false;
globalThis.fetch=async(path,opts)=>{
  const q=JSON.parse(opts.body);writes.push(q);
  return ok?json({workspace:{...workspace,revision:5},shifts:[],removed_shift_ids:[]}):refused();
};
const safe=(checking=false)=>e=>e.code==='NOT_FOUND'&&e.message===words('the rota',checking)&&!e.details;
await assert.rejects(api.redoDraft(workspace),safe());
assert.deepEqual(footer,[]);assert.equal(writes.length,1);
await assert.rejects(previewBulk(bulk),safe(true));
await assert.rejects(applyBulk(bulk),safe());
assert.deepEqual(footer,[words('the rota',false)]);assert.equal(writes.length,3);
for(const [kind,payload] of [['issues.resolve',{action:'accept'}],['bulk.apply',{items:[{item_kind:'grant.create'}]}],['grant.create',{}]])
  await assert.rejects(api.command(kind,payload),e=>e.message==='Private record 73'&&e.details.recoverable);
ok=true;const done=await api.redoDraft(workspace);
assert.equal(done[0].result.workspace.revision,5);assert.equal(writes.length,7);
""")


def test_overnight_add_sends_an_unchanged_session_for_automatic_attachment(client_modules):
    run(client_modules, REFUSE + r"""
const {shiftForm}=await mod('forms.js');
const shift={...shifts[0],start:'2026-10-04T21:00:00Z',end:'2026-10-05T06:00:00Z'};
optionsAnswer=q=>answer(q,{is_trainee:false,eligible_ids:[],decisions:[]});
globalThis.fetch=async(path,opts)=>{
  if(path!=='/api/commands')return serve(path,opts);
  writes.push(JSON.parse(opts.body));issued.send();
  return json({workspace:{...workspace,revision:5},shifts:[],removed_shift_ids:[]});
};
shiftForm(ctx,{workspace,shifts},undefined,{shift});await settle();
const form=document.querySelector('form');
buttonText(form,'Add participant').click();change(named(form,'Participant'),'p1');await settle();
calculate(form);await settle();submit(form);await issued.promise;await settle();
assert.equal(options.length,1);assert.equal(previews.length,1);assert.equal(writes.length,1);
assert.deepEqual(writes[0],{...previews[0],expected_fingerprint:'seen'});
const duty=options[0].shift;
assert.ok(duty.start.startsWith('2026-10-04T21:00'));assert.ok(duty.end.startsWith('2026-10-05T06:00'));
assert.equal(duty.participants[0].supervisor_person_id,null);
assert.deepEqual(writes[0].payload,{workspace_id:'w1',...duty});
assert.deepEqual(footer,[]);assert.ok(!form.isConnected);
""")


def test_bulk_session_form_does_not_retry_an_automatic_refusal(client_modules):
    run(client_modules, REFUSE + r"""
globalThis.fetch=async(path,opts)=>{writes.push(JSON.parse(opts.body));issued.send();return refused();};
dom.formInto(main,()=>assert.fail('closed'),()=>{},form=>{
  const field=document.createElement('input');field.value='Keep this detail';form.append(field);
  return ()=>api.command('bulk.apply',{items:[{item_kind:'shift.create',payload:{workspace_id:'w1',...at}}]});
});
const form=main.querySelector('form');
submit(form);await issued.promise;await settle();
assert.ok(form.textContent.includes(words('the rota',false)));assert.doesNotMatch(form.textContent,/Private|Retry/);
assert.equal(form.querySelector('input').value,'Keep this detail');
assert.ok(buttonText(form,'Save').disabled);submit(form);await settle();assert.equal(writes.length,1);
assert.deepEqual(footer,[words('the rota',false)]);
""")


@pytest.mark.parametrize('phase', ['preview', 'command'])
@pytest.mark.parametrize('code', ['NOT_FOUND', 'SUPERVISOR_UNAVAILABLE'])
def test_exchange_and_copy_keep_the_form_and_give_only_reopen_guidance(client_modules, phase, code):
    run(client_modules, f"const phase='{phase}',code='{code}';" + REFUSE + r"""
const {draftImpact}=await mod('draft_impact.js');
for(const [kind,view] of [['draft.swap','Exchange'],['shift.copy','Copy']]){
  const sent=hold(),later=hold();
  globalThis.fetch=async(path,opts)=>{
    const q=JSON.parse(opts.body);assert.equal(q.kind,kind);
    assert.equal(path,phase==='preview'?'/api/planner/preview':'/api/commands');
    writes.push(q);sent.send();await later.promise;
    return refused('Private choice 73',code,[{person_id:'p1',assignment_id:'seat-p1'}]);
  };
  dom.formInto(main,()=>assert.fail('closed'),()=>{},form=>{
    const reason=document.createElement('textarea');form.append(reason);
    return draftImpact(form,ctx,()=>({kind,expected_revision:4,payload:{workspace_id:'w1',reason:reason.value}}),kind==='draft.swap');
  });
  const form=main.querySelector('form'),reason=form.querySelector('textarea');
  change(reason,'Keep this');
  buttonText(form,phase==='preview'?'Calculate draft impact':'Save').focus();
  if(phase==='preview')calculate(form);else submit(form);
  await sent.promise;
  if(code==='SUPERVISOR_UNAVAILABLE')reason.focus();
  else document.activeElement=body;  // Native button disabling blurs the focused button.
  if(phase==='command')change(reason,'Still typing');
  later.send();await settle();
  assert.equal(reason.value,phase==='preview'?'Keep this':'Still typing');
  if(code==='SUPERVISOR_UNAVAILABLE')assert.equal(document.activeElement,reason);
  else focusedError(form);
  const message=form.querySelector('[role=alert]').textContent;
  if(code==='NOT_FOUND')assert.equal(message,words(view,phase==='preview'));
  else assert.match(message,new RegExp('supervisor.*'+recovery(view)+'.*authorized coordinator','i'));
  assert.doesNotMatch(message,/Private|seat-|choose|Retry|73/i);
  assert.deepEqual(footer.splice(0),phase==='command'?[message]:[]);
  assert.ok(buttonText(form,'Calculate draft impact').disabled);assert.ok(buttonText(form,'Save').disabled);
  change(reason,'Keep editing');submit(form);calculate(form);await tick(50);await tick(900);
  assert.equal(writes.splice(0).length,1);
  form.remove();
}
""")


@pytest.mark.parametrize('phase', ['preview', 'command'])
@pytest.mark.parametrize('code', ['NOT_FOUND', 'SUPERVISOR_UNAVAILABLE'])
def test_exchange_and_copy_hold_the_form_when_their_one_stale_retry_is_refused(client_modules, phase, code):
    # A stale Exchange or Copy is checked again and saved once more (#3953), on the next press when no check was seen. A record or supervisor that became
    # unavailable meanwhile ends it like any refusal: guidance only, the form kept, and nothing sent again.
    run(client_modules, f"const phase='{phase}',code='{code}';" + REFUSE + r"""
const {draftImpact}=await mod('draft_impact.js');
for(const [kind,view] of [['draft.swap','Exchange'],['shift.copy','Copy']]){
  globalThis.fetch=async(path,opts)=>{
    if(path.startsWith('/api/workspaces/'))return json({workspace:{...workspace,id:'w1',status:'draft',revision:5}});
    const q=JSON.parse(opts.body);assert.equal(q.kind,kind);
    if(path==='/api/planner/preview'){
      previews.push(q);assert.equal(q.expected_revision,5);
      return phase==='preview'?refused('Private choice 73',code):json({source_fingerprint:'fp-5',
        impact:{counts:{added:0,removed:0,changed:1},changes:[]},validation:{valid:true,error_count:0,findings:[]}});
    }
    assert.equal(path,'/api/commands');writes.push(q);
    return writes.length===1?refused('The draft changed.','STALE_REVISION'):refused('Private choice 73',code);
  };
  dom.formInto(main,()=>assert.fail('closed'),()=>{},form=>{
    const reason=document.createElement('textarea');form.append(reason);
    return draftImpact(form,ctx,()=>({kind,expected_revision:4,payload:{workspace_id:'w1',reason:reason.value}}));
  });
  const form=main.querySelector('form'),reason=form.querySelector('textarea');
  change(reason,'Keep this');submit(form);
  // Without a check before the press the new one is shown first; the next press sends it.
  if(phase==='command'){
    await until(()=>/before this (exchange|copy) was checked/.test(form.textContent)&&!form.querySelector('[aria-busy]'));
    assert.equal(writes.length,1);submit(form);
  }
  await until(()=>form.querySelector('[role=alert]')&&!form.querySelector('[aria-busy]'));
  const sends=phase==='preview'?1:2;
  assert.equal(previews.splice(0).length,1);assert.equal(writes.length,sends);
  assert.equal(reason.value,'Keep this');
  const message=form.querySelector('[role=alert]').textContent;
  if(code==='NOT_FOUND')assert.equal(message,words(view,phase==='preview'));
  else assert.match(message,new RegExp('supervisor.*'+recovery(view)+'.*authorized coordinator','i'));
  assert.doesNotMatch(form.textContent,/Private|73/);
  assert.ok(buttonText(form,'Calculate draft impact').disabled);assert.ok(buttonText(form,'Save').disabled);
  change(reason,'Keep editing');submit(form);calculate(form);await tick(50);await tick(900);
  assert.equal(writes.splice(0).length,sends);assert.equal(previews.length,0);
  form.remove();
}
""")


@pytest.mark.parametrize('code', ['NOT_FOUND', 'SUPERVISOR_UNAVAILABLE'])
def test_no_picker_commands_and_bulk_kinds_keep_other_refusals_intact(client_modules, code):
    run(client_modules, f"const code='{code}';" + REFUSE + r"""
const {previewBulk,applyBulk}=await mod('bulk_change.js');
let index;
globalThis.fetch=async(path,opts)=>{
  writes.push(JSON.parse(opts.body));
  if(index!==undefined)return new Response(JSON.stringify({error:{code,message:'Private row',
    details:{failed_index:index,total:2,recoverable:true}}}),{status:409,headers:{'content-type':'application/json'}});
  return refused('Private record',code,[{person_id:'p1',assignment_id:'seat-p1'}]);
};
const safe=(view,checking=false)=>e=>{
  assert.equal(e.code,code);assert.equal(e.details,undefined);
  if(code==='NOT_FOUND')assert.equal(e.message,words(view,checking));
  else assert.equal(e.message,'A named supervisor cannot be kept for this session. '+recovery(view)+
    ' If this continues, ask an authorized coordinator for help.');
  assert.doesNotMatch(e.message.replace('New private draft',''),/Private|seat-|choose|Retry/i);
  assert.deepEqual(footer.splice(0),checking||writes.at(-1).kind==='workspace.redo'?[]:[e.message]);
  return true;
};
await assert.rejects(api.redoDraft(workspace),safe('the rota'));
await assert.rejects(api.command('shift.update',{workspace_id:'w1'},undefined,4),safe('the rota'));
for(const payload of [{source_workspace_id:'w1',copy_people:true},{fork_from:{workspace_id:'w1',revision:4}}])
  await assert.rejects(api.command('workspace.create',payload),safe(payload.fork_from?'fork':'previous'));
const {newPrivateDraft}=await mod('drafts.js');
await assert.rejects(newPrivateDraft({...workspace,name:'Source'},[]),safe('fork'));
assert.deepEqual(writes.at(-1).payload.fork_from,{workspace_id:'w1',revision:4});
const other={item_kind:'grant.create'},mixed={items:[other,{kind:'shift.copy'}]};
for(const kind of ['shift.create','shift.update','shift.copy']){
  for(const payload of [{item_kind:kind},{items:[other,{item_kind:kind}]},{items:[{kind}]},
    {changes:[{item_kind:kind}]},{items:[{changes:[{action:kind}]}]}]){
    await assert.rejects(previewBulk(payload),safe('the rota',true));
    await assert.rejects(applyBulk(payload),safe('the rota'));
  }
}
await assert.rejects(previewBulk({common:{catalogue:'sessions'},changes:[{action:'copy'}]}),safe('the rota',true));
index=1;await assert.rejects(applyBulk(mixed),safe('the rota'));
if(code==='NOT_FOUND'){
  index=0;await assert.rejects(applyBulk(mixed),e=>e.message==='Private row'&&e.details.failed_index===0);
  index=undefined;
  for(const payload of [{source_workspace_id:'w1',copy_people:false},{copy_people:true,source_workspace_id:null},{}])
    await assert.rejects(api.command('workspace.create',payload),e=>e.message==='Private record'&&e.details.recoverable);
}
""")


@pytest.mark.parametrize('code', ['NOT_FOUND', 'SUPERVISOR_UNAVAILABLE'])
def test_bulk_session_row_guidance_keeps_the_unrelated_outcome_and_receipt(client_modules, code):
    run(client_modules, f"const code='{code}';" + REFUSE + r"""
const {previewBulk,applyBulk}=await mod('bulk_change.js');
const payload={items:[{item_kind:'grant.create'},{changes:[{item_kind:'shift.update'}]}]};
const issue={code,message:'Private reason 73',group_key:'Private group',fixable_here:true,
  resolutions:[{id:'apply_anyway',label:'Private choice'}]};
const visible={code:'NOT_FOUND',message:'Unrelated record',group_key:'shared',fixable_here:true,resolutions:[{id:'skip',label:'Skip'}]};
const other={index:0,result:'problem',issues:[visible]};
const separate={group_key:'unaffected',indexes:[0],count:1,message:'Another issue'};
globalThis.fetch=async path=>{
  const items=[other,{index:1,result:path.endsWith('preview')?'problem':'staged',issues:[issue],record:{name:'Private name'}}];
  return json({batch_id:'kept',source_fingerprint:'checked',items,rows:items,groups:[{...issue,indexes:[1],count:1},
    {...issue,group_key:'shared',indexes:[1,0],count:2},separate]});
};
for(const check of [true,false]){
  const result=await (check?previewBulk(payload):applyBulk(payload));
  assert.equal(result.batch_id,'kept');assert.equal(result.source_fingerprint,'checked');
  assert.deepEqual(result.items[0],other);
  assert.deepEqual(result.rows,result.items);
  assert.equal(result.items[1].issues[0].fixable_here,false);
  assert.deepEqual(result.groups,[{...visible,indexes:[0],count:1},separate]);
  const message=result.items[1].issues[0].message;
  if(code==='NOT_FOUND')assert.equal(message,words('the rota',check));
  else assert.match(message,/supervisor.*latest rota on Schedule.*authorized coordinator/i);
  assert.doesNotMatch(JSON.stringify(result),/Private|apply_anyway/);
}
assert.deepEqual(footer,[]);
""")


@pytest.mark.parametrize('phase', ['preview', 'command'])
@pytest.mark.parametrize('code', ['NOT_FOUND', 'SUPERVISOR_UNAVAILABLE'])
def test_bulk_impact_refusal_keeps_reason_without_inventing_a_picker(client_modules, phase, code):
    run(client_modules, f"const phase='{phase}',code='{code}';" + REFUSE + r"""
const {bulkImpactDialog}=await mod('planner_tools.js');
globalThis.fetch=async(path,opts)=>{
  const q=JSON.parse(opts.body);assert.equal(q.kind,'shift.action');
  if(path.endsWith('/preview')){
    previews.push(q);if(phase==='command')return json(preview);
  }else writes.push(q);
  issued.send();return refused('Private reason',code,[{person_id:'p1',assignment_id:'seat-p1'}]);
};
bulkImpactDialog(ctx,{workspace,shifts},['from'],'release_unavailable',()=>assert.fail('saved'));
const form=document.querySelector('form'),reason=form.querySelector('textarea');
change(reason,'Keep my reason');
buttonText(form,'Calculate impact').focus();buttonText(form,'Calculate impact').click();await settle();
if(phase==='command'){buttonText(form,'Prepare automatic cover').focus();submit(form);}
await issued.promise;await settle();
assert.equal(reason.value,'Keep my reason');focusedError(form);
if(code==='NOT_FOUND')assert.ok(form.textContent.includes(words('the rota',phase==='preview')),form.textContent);
else assert.match(form.textContent,/supervisor.*latest rota on Schedule.*authorized coordinator/i);
assert.doesNotMatch(form.textContent,/Private|seat-|choose another|Retry/i);
assert.equal(footer.length,phase==='preview'?0:1);
assert.ok(buttonText(form,'Calculate impact').disabled);
assert.ok(buttonText(form,'Prepare automatic cover').disabled);
const sent=previews.length+writes.length;
submit(form);buttonText(form,'Calculate impact').click();await settle();assert.equal(previews.length+writes.length,sent);
""")


# How a bulk Close or Unassign names its sessions: by command kind, by the collection's own action, or by collection alone.
BULK_SESSION_ACTIONS = r"""
const act=action=>({workspace_id:'w1',shift_ids:['from'],action});
const selection={collection:'sessions',include_ids:['from']};
const bulkActions=['cancel','unassign'].flatMap(action=>[
  {item_kind:'shift.action',items:[{payload:act(action)}]},
  {items:[{item_kind:'grant.create'},{item_kind:'shift.action',payload:act(action)}]},
  {items:[{target_id:'from'}],changes:[{item_kind:'shift.action',payload:{action}}]},
  {items:[{target_id:'from'}],common:{catalogue:'sessions'},changes:[{action:'action',payload:{action}}]},
  {selection,changes:[{item_kind:'shift.action',payload:{action}}]},
  {selection,changes:[{action:'action',payload:{action}}]},
]);
"""


@pytest.mark.parametrize('wrapped', [False, True])
def test_bulk_close_and_unassign_refusals_show_guidance_only_and_are_not_sent_again(client_modules, wrapped):
    # A record can be missing outright (404), or on one row of the batch (409 with its index).
    run(client_modules, f"const wrapped={str(wrapped).lower()};" + REFUSE + BULK_SESSION_ACTIONS + r"""
const {previewBulk,applyBulk}=await mod('bulk_change.js');
let last;
globalThis.fetch=async(path,opts)=>{
  const q=JSON.parse(opts.body);writes.push(q);
  if(!wrapped)return refused();
  const index=(q.payload.items?.length||1)-1;
  return new Response(JSON.stringify({error:{code:'NOT_FOUND',message:'Private record 73',
    details:{failed_index:index,completed:0,recoverable:true}}}),{status:409,headers:{'content-type':'application/json'}});
};
for(const payload of bulkActions){
  const label=JSON.stringify(payload);
  await assert.rejects(previewBulk(payload),e=>e.message===words('the rota',true)&&!e.details,label);
  assert.deepEqual(footer,[],label);
  // The toast, for a control that has no form around it.
  await applyBulk(payload).catch(e=>last=e);dom.reportError(last);
  const toast=body.querySelector('.toast');
  assert.ok(toast.textContent.includes(words('the rota',false)),label+toast.textContent);
  assert.doesNotMatch(toast.textContent,/Private|73|Retry/);toast.remove();
  assert.deepEqual(footer.splice(0),[words('the rota',false)],label);
  // The form: its own line, no Retry, and Save held.
  writes.length=0;
  dom.formInto(main,()=>assert.fail('closed'),()=>{},()=>()=>api.command('bulk.apply',payload));
  const form=main.querySelector('form');submit(form);
  await until(()=>form.querySelector('[role=alert]')&&!form.querySelector('[aria-busy]'));
  assert.ok(form.textContent.includes(words('the rota',false)),label+form.textContent);
  assert.doesNotMatch(form.textContent,/Private|73|Retry/);assert.ok(!buttonText(form,'Retry'));
  assert.ok(buttonText(form,'Save').disabled);submit(form);await settle();assert.equal(writes.length,1,label);
  assert.deepEqual(footer.splice(0),[words('the rota',false)]);form.remove();
}
// Another collection's selection keeps its own refusal, and so does accepting an issue.
for(const payload of [{selection:{collection:'grants'},changes:[{action:'revoke'}]},
  {selection:{collection:'issues'},changes:[{action:'resolve',payload:{action:'accept'}}]}])
  await assert.rejects(applyBulk(payload),e=>e.message==='Private record 73'&&e.details.recoverable);
""")


def test_a_button_that_sends_one_exact_session_change_is_held_after_a_refusal(client_modules):
    run(client_modules, REFUSE + r"""
const {cancelButtons}=await mod('double_booking.js');
globalThis.fetch=async(path,opts)=>{writes.push(JSON.parse(opts.body));return refused();};
const clash={code:'TIME_OVERLAP',person_id:'p1',person_name:'Synthetic staff',session_name:'One',other_session_name:'Two',
  shift_id:'from',other_shift_id:'to',date:'2026-10-05',start:at.start,end:at.end,
  cancel_actions:[{side:'this',label:'Close',kind:'shift.action',target_id:null,expected_revision:4,
    payload:{workspace_id:'w1',shift_ids:['from'],action:'cancel'}}]};
const close=cancelButtons(clash,()=>assert.fail('closed'))[0];main.append(close);
close.click();
await until(()=>body.querySelector('.toast'));assert.ok(close.disabled);close.click();await settle();assert.equal(writes.length,1);
const toast=body.querySelector('.toast');
assert.ok(toast.textContent.includes(words('the rota',false)),toast.textContent);
assert.doesNotMatch(body.textContent,/Private|73|Retry/);
""")


@pytest.mark.parametrize('stage', ['preview', 'command', 'reread', 'second preview', 'second save'])
@pytest.mark.parametrize('following', [False, True])
def test_recurring_session_forms_show_guidance_only_and_are_not_sent_again(client_modules, following, stage):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    dialogs = cut(source, r'\n(function seriesMaterialise\(.*?\nfunction seriesFollowing\(.*?\n\})\n')
    run(client_modules, f"const following={str(following).lower()},stage='{stage}';" + REFUSE + r"""
const {draftImpact}=await mod('draft_impact.js');
const {area,field,formDialog,select,check,multiPick,plural,el,attachHelp,helpButton,notify}=dom;
const {dateValue}=picker;
const series=[{id:'r1',name:'Synthetic list',active:true,revision:2,starts_on:'2026-01-01',ends_on:null}];
Object.assign(workspace,{status:'draft',starts_on:'2026-10-01',ends_on:'2026-11-01'});
const rows=()=>series,find=()=>series[0],choices=list=>list.map(r=>({value:r.id,label:r.name}));
const attachEmptySetup=()=>{},missingSetup=()=>null,pickerEmpty=()=>null;
const open=ctx=>{
""" + dialogs + r"""
  if(following)seriesFollowing({workspace,shifts});else seriesMaterialise({workspace,shifts},'r1');
};
globalThis.fetch=async(path,opts)=>{
  if(path.startsWith('/api/workspaces/'))
    return stage==='reread'?refused():json({workspace:{...workspace,revision:5}});
  const q=JSON.parse(opts.body);assert.equal(q.kind,following?'series.reconcile':'series.expand');
  if(path==='/api/planner/preview'){
    previews.push(q);if(stage.endsWith('preview'))return refused();
    return json({source_fingerprint:'fp',impact:{counts:{added:0,removed:0,changed:0},changes:[]},
      validation:{valid:true,error_count:0,findings:[]}});
  }
  assert.equal(path,'/api/commands');writes.push(q);
  return stage==='command'||writes.length===2?refused():refused('The draft changed.','STALE_REVISION');
};
open(()=>ctx);await settle();
const form=document.querySelector('form'),reason=form.querySelector('textarea');
if(reason)change(reason,'Keep this reason');
const save=buttonText(form,following?'Update sessions':'Add sessions');
if(stage==='preview')calculate(form);else submit(form);
await until(()=>form.querySelector('[role=alert]')&&!form.querySelector('[aria-busy]'));
const reading=['preview','reread','second preview'].includes(stage);
const safe='This change couldn’t be '+(reading?'checked':'made')+'. Open '+(following?'Update':'Add')+
  ' recurring sessions again and check the details. If this continues, ask an authorized coordinator for help.';
assert.equal(form.querySelector('[role=alert]').textContent,safe);
assert.doesNotMatch(body.textContent,/Private|73|Retry/);assert.ok(!buttonText(form,'Retry'));
if(reason)assert.equal(reason.value,'Keep this reason');
if(stage==='command')assert.deepEqual(footer,[safe]);
for(const message of footer)assert.doesNotMatch(message,/Private|73/);
const sent=previews.length+writes.length;
assert.equal(sent,{preview:1,command:1,reread:1,'second preview':2,'second save':3}[stage]);
assert.ok(save.disabled);assert.ok(buttonText(form,'Calculate draft impact').disabled);
if(reason)change(reason,'Keep editing');
submit(form);calculate(form);await tick(50);await tick(900);
assert.equal(previews.length+writes.length,sent);
""")


@pytest.mark.parametrize('drag', [True, False])
def test_refused_drag_exchange_and_selected_copy_use_the_dialog_actions(client_modules, drag):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    dialogs = cut(source, r'\n(const routineNote = .*?\nfunction copySelected\(.*?\nfunction swapDialog\(.*?\n\})\n')
    run(client_modules, f"const drag={str(drag).lower()};" + REFUSE + r"""
const {draftImpact}=await mod('draft_impact.js'),{isClosed,copyDays,startDays}=await mod('planner_logic.js');
Object.assign(workspace,{starts_on:'2026-10-01',ends_on:'2026-11-01'});  // the days a copy may start on
const {area,field,formDialog,inlineCheck,select,plural,el,button,routineReason,toLocal,formatDay,formatTime}=dom;
const {SHIFT_COPY_LIMIT}=await mod('generated.js');
const {shiftMonth,dateValue,setDateValue}=picker,selected=new Set(['from']);
const zone=()=> 'UTC',me={organisation:{}},name=(_,id)=>id;
const open=(ctx)=>{
""" + dialogs + r"""
  if(drag)swapDialog({workspace,shifts},'seat-p1','seat-s1');
  else copySelected({workspace,shifts});
};
globalThis.fetch=async(path,opts)=>{
  if(path!=='/api/commands')return serve(path,opts);
  writes.push(JSON.parse(opts.body));issued.send();return refused();
};
open(()=>ctx);await settle();
const form=document.querySelector('form'),reason=form.querySelector('textarea');
const save=buttonText(form,drag?'Exchange':'Copy into draft');
change(reason,'Keep the note');save.focus();submit(form);await issued.promise;await settle();
assert.equal(writes[0].kind,drag?'draft.swap':'shift.copy');
if(drag)assert.deepEqual([writes[0].payload.first_assignment_id,writes[0].payload.second_assignment_id],['seat-p1','seat-s1']);
else assert.deepEqual(writes[0].payload.shift_ids,['from']);
assert.deepEqual(footer,[words(drag?'Exchange':'Copy',false)]);
assert.equal(reason.value,'Keep the note');focusedError(form);assert.ok(save.disabled);
submit(form);await settle();assert.equal(writes.length,1);
""")


@pytest.mark.parametrize('phase', ['preview', 'command'])
@pytest.mark.parametrize('gone', [False, True])
@pytest.mark.parametrize('edited', [False, True])
def test_copying_past_a_supervisors_last_day_asks_for_another_day_while_the_rota_is_there(client_modules, phase, gone, edited):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    dialogs = cut(source, r'\n(const routineNote = .*?\nfunction copySelected\(.*?\nfunction swapDialog\(.*?\n\})\n')
    run(client_modules, f"const phase='{phase}',gone={str(gone).lower()},edited={str(edited).lower()};" + REFUSE + r"""
const {draftImpact}=await mod('draft_impact.js'),{isClosed,copyDays,startDays}=await mod('planner_logic.js');
Object.assign(workspace,{starts_on:'2026-10-01',ends_on:'2026-11-01'});  // the days a copy may start on
const {area,field,formDialog,inlineCheck,select,plural,el,button,routineReason,toLocal,formatDay,formatTime}=dom;
const {SHIFT_COPY_LIMIT}=await mod('generated.js');
const {shiftMonth,dateValue,setDateValue}=picker,selected=new Set(['from']);
const zone=()=> 'UTC',me={organisation:{}},name=(_,id)=>id,sent=()=>previews.length+writes.length;
const open=(ctx)=>{
""" + dialogs + r"""
  copySelected({workspace,shifts});
};
const again=hold();let asked=0;
globalThis.fetch=async(path,opts)=>{
  if(path.startsWith('/api/workspaces/w1')){asked++;await again.promise;return gone?refused():json({workspace});}
  const q=JSON.parse(opts.body);(path==='/api/commands'?writes:previews).push(q);
  if(q.payload.offset_days===7)return refused();
  return json(path==='/api/commands'?{workspace:{...workspace,revision:5},shifts:[],validation:{error_count:0}}:preview);
};
open(()=>ctx);await settle();
const form=document.querySelector('form'),reason=form.querySelector('textarea'),day=form.querySelector('input');
const save=buttonText(form,'Copy into draft'),calcBtn=buttonText(form,'Calculate draft impact');
change(reason,'Keep the note');
if(phase==='command')submit(form);else calcBtn.click();
await until(()=>asked);
if(edited)change(reason,'Keep the note, edited');  // while the rota is read again
again.send();await until(()=>!save.hasAttribute('aria-busy')&&!calcBtn.hasAttribute('aria-busy'));
const said=form.querySelectorAll('[role=alert]').map(n=>n.textContent);
assert.doesNotMatch(form.textContent,/Private|73|Synthetic/);assert.ok(save.disabled);assert.equal(sent(),1);
submit(form);await settle();assert.equal(sent(),1);
picker.setDateValue(day,'2026-10-06');day.dispatchEvent(new Event('change',{bubbles:true}));await settle();
assert.ok(save.disabled);submit(form);await settle();assert.equal(sent(),1,'nothing is sent before the new day is checked');
if(gone){
  assert.deepEqual(said,[words('Copy',phase==='preview')]);
  assert.ok(calcBtn.disabled);calcBtn.click();await settle();assert.equal(sent(),1);
}else{
  if(!edited){assert.equal(said.length,1);assert.match(said[0],/^A named supervisor in these sessions can’t be kept on the new day/);}
  else assert.deepEqual(said,phase==='command'?['The earlier changes were not saved.']:[]);
  assert.equal(form.querySelector('[role=alert]'),null);
  calcBtn.click();await until(()=>!save.disabled);
  submit(form);await until(()=>!form.isConnected);
  assert.equal(writes.at(-1).payload.offset_days,2);assert.equal(writes.at(-1).payload.reason,edited?'Keep the note, edited':'Keep the note');
}
""")


@pytest.mark.parametrize('chosen,last_day,offset', [(['friday', 'last'], '2026-10-09', -1), (['friday'], '2026-10-10', 1)])
def test_a_selection_with_the_rotas_last_night_is_copied_by_the_days_its_nights_start_on(client_modules, chosen, last_day, offset):
    """Rota Sunday 4 to Saturday 10 October. Its last night ends on Sunday: that morning takes no day away from a copy."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    dialogs = cut(source, r'\n(const routineNote = .*?\nfunction copySelected\(.*?\nfunction swapDialog\(.*?\n\})\n')
    run(client_modules, f"const chosen={json.dumps(chosen)},lastDay='{last_day}',offset={offset};" + REFUSE + r"""
const {draftImpact}=await mod('draft_impact.js'),{isClosed,copyDays,startDays}=await mod('planner_logic.js');
Object.assign(workspace,{starts_on:'2026-10-04',ends_on:'2026-10-11'});
const {area,field,formDialog,inlineCheck,select,plural,el,button,routineReason,toLocal,formatDay,formatTime}=dom;
const {SHIFT_COPY_LIMIT}=await mod('generated.js');
const {shiftMonth,dateValue,setDateValue}=picker,selected=new Set(chosen),zone=()=> 'UTC';
const nights=[['friday','2026-10-09','2026-10-10'],['last','2026-10-10','2026-10-11']].map(([id,from,to])=>
  ({...shifts[0],id,participants:[],start:from+'T20:00:00+00:00',end:to+'T08:00:00+00:00'}));
const open=(ctx)=>{
""" + dialogs + r"""
  copySelected({workspace,shifts:nights});
};
globalThis.fetch=async(path,opts)=>{
  const q=JSON.parse(opts.body);(path==='/api/commands'?writes:previews).push(q);
  return json(path==='/api/commands'?{workspace:{...workspace,revision:5},shifts:[],validation:{error_count:0}}:preview);
};
open(()=>ctx);await settle();
const form=document.querySelector('form'),day=form.querySelector('input');
assert.deepEqual(['min','max'].map(limit=>day.getAttribute(limit)),['2026-10-04',lastDay]);
submit(form);await until(()=>!form.isConnected);
assert.deepEqual(writes.map(q=>[q.kind,q.payload.shift_ids,q.payload.offset_days]),[['shift.copy',chosen,offset]]);
""")


def test_grid_conflict_keeps_only_a_numeric_revision(client_modules):
    run(client_modules, r"""
for(const revision of [0,5,'5',null,undefined]){
  const error=new api.ApiError('STALE_REVISION','Private',409,{
    current_revision:revision,validation:{message:'Private'},recoverable:true});
  const shown=api.sessionRefusal(error,'shift.update');
  assert.equal(shown.code,error.code);
  assert.deepEqual(shown.details,typeof revision==='number'?{current_revision:revision}:undefined);
  assert.doesNotMatch(shown.message,/Private|Retry|Reopen/);
}
""")


def test_refusal_focus_ignores_actions_beside_the_message(client_modules):
    run(client_modules, r"""
const why='Review the change first.';
const message=dom.note(why,'error');
message.append(' ',dom.button('Report this problem',()=>{}));
const go=dom.button('Calculate',async()=>{
  await Promise.resolve();
  dom.disabledWhy(dom.holdAfterPress(go,()=>true),why,[],undefined,true);
});
const unrelated=dom.note('Other error','error');
main.append(dom.el('form',{},unrelated,go,message));
go.focus();go.click();await settle();
assert.ok(go.disabled);
assert.equal(document.activeElement,message);
assert.equal(message.tabIndex,-1);
""")


@pytest.mark.parametrize('outcome', ['acknowledged', 'failed_read', 'stale_details', 'empty'])
def test_committed_issue_batch_keeps_undo_and_only_retries_the_read(client_modules, outcome):
    run(client_modules, f"const outcome='{outcome}';" + REFUSE + r"""
const {issuesPage}=await mod('issues.js');
const finding={severity:'error',code:'UNAVAILABLE',message:'Absent',person_id:'p1',shift_id:'from',...at};
workspace.validation={fingerprint:'current',findings:[finding]};
const committed={id:workspace.id,revision:5,content_revision:3,undo_change_id:'saved-batch'};
const marked={workspace:committed,workspace_reread_required:true,delta:null,shifts:[],removed_shift_ids:[]};
const applied=hold(),undone=hold(),saved=[],reloads=[];
window.addEventListener('rota-saved',e=>saved.push(e.detail.kind));
api.onUndone(async done=>{reloads.push(done[0].kind);throw new Error('Read failed');});
window.addEventListener('undo-refresh-failed',()=>reloads.push('read failed'));
let reads=0;
globalThis.fetch=async(path,opts)=>{
  if(path.endsWith('/replace-preview')){
    const q=JSON.parse(opts.body);previews.push(q);
    return json({plan_hash:'first',replaceable:1,open:0,
      plan:[{keys:q.keys,replacement_id:'s1',replacement_name:'Proposed staff'}]});
  }
  if(path==='/api/commands'){
    const q=JSON.parse(opts.body);writes.push(q);
    if(q.kind==='workspace.undo'){undone.send();return json({...marked,workspace:{id:'w1',revision:6}});}
    applied.send();
    const issues={added:[],removed:q.payload.keys};
    if(outcome==='empty')return json({workspace:committed,issues,shifts:[],removed_shift_ids:[]});
    if(outcome==='stale_details')return json({...marked,issues,shifts:[shifts[0]],
      plan:[{keys:q.payload.keys,replacement_name:'Obsolete replacement'}]});
    return json(marked);
  }
  if(path==='/api/workspaces/w1?view=schedule'){
    if(++reads===1)return json({workspace,shifts,current_fingerprint:'current'});
    if(reads===2&&outcome==='failed_read')return fail();
    return json({workspace:{...workspace,...committed,name:'Fresh rota',validation:{fingerprint:'new',findings:[]}},
      shifts:[],current_fingerprint:'new'});
  }
  return serve(path,opts);
};
await issuesPage(main,'w1',{zone:()=> 'UTC',editable:()=>true,rows:()=>[],find:()=>undefined,name:()=> 'Synthetic staff'});
await settle();buttonText(main,'Replace…').click();await settle();
const apply=buttonText(main,'Apply 1 replacement');apply.click();await applied.promise;await settle();
const undo=()=>buttonText(main,'Undo last batch');
assert.ok(undo(),main.textContent);assert.equal(api.savingNow(),false);assert.deepEqual(footer,[]);
assert.doesNotMatch(main.textContent,/Saving|Replacing|Proposed staff|Obsolete replacement|Apply 1 replacement|Couldn't save/);
if(outcome==='failed_read'){
  assert.equal(reads,2);assert.equal(writes.length,1);
  await retry(main,'the latest issues');assert.ok(undo(),main.textContent);
}
if(outcome==='empty')assert.equal(reads,1);
else{assert.match(main.textContent,/Fresh rota/);assert.equal(reads,outcome==='failed_read'?3:2);}
apply.click();await settle();assert.equal(writes.length,1);
undo().click();await undone.promise;await settle();
assert.deepEqual(writes.map(q=>q.kind),['issues.resolve','workspace.undo']);
assert.equal(writes[1].expected_revision,5);assert.equal(writes[1].payload.undo_of,'saved-batch');
assert.deepEqual(saved,['issues.resolve','workspace.undo']);assert.deepEqual(reloads,['workspace.undo','read failed']);
assert.equal(api.savingNow(),false);assert.deepEqual(footer,[]);assert.doesNotMatch(body.textContent,/checked again/);
""")


def test_closing_proposed_sessions_is_held_until_they_are_read_again(client_modules):
    run(client_modules, REFUSE + r"""
const {closureProposalPanel}=await mod('closure_proposal.js');
Object.assign(workspace,{starts_on:'2026-10-01',ends_on:'2026-11-01'});
let reads=0;
globalThis.fetch=async(path,opts)=>{
  if(path==='/api/commands'){writes.push(JSON.parse(opts.body));return refused();}
  reads++;return json({ends_on:'2026-11-01',sessions:[{...shifts[0],shift_id:'from',service_ids:[],away:[],required_by:[],selected:true}]});
};
closureProposalPanel(ctx,workspace,()=>null);
const go=()=>body.querySelectorAll('button').find(b=>/close 1 session/i.test(b.textContent));
await until(()=>go()&&!go().disabled);
go().click();await settle();if(!writes.length)go().click();
await until(()=>body.querySelector('.toast'));
assert.equal(writes.length,1);assert.equal(writes[0].payload.action,'cancel');
const toast=body.querySelector('.toast');
assert.ok(toast.textContent.includes(words('the rota',false)),toast.textContent);
assert.doesNotMatch(body.textContent,/Private|73|Retry/);
assert.ok(go().disabled);go().click();go().click();await settle();assert.equal(writes.length,1);
// A new read is a new proposal.
const from=body.querySelectorAll('input').find(i=>i.getAttribute('name')==='From');
from.dispatchEvent(new Event('change',{bubbles:true}));await until(()=>reads===2&&go()&&!go().disabled);
assert.ok(!go().disabled);
""")


@pytest.mark.parametrize('stage', ['rota', 'candidates', 'second save'])
def test_a_stale_assignment_whose_records_are_then_unavailable_stops_with_guidance(client_modules, stage):
    # The strict comparison of #3968 decides whether to save again; a refusal on the way never discloses the record.
    run(client_modules, f"const stage='{stage}';" + REFUSE + r"""
const {assignCandidate,ReconcileRefusal}=await mod('planner_week.js');
const shift={id:'s1',assignment_type_id:'ty1',location_id:'loc1',service_ids:['sv1'],...at,attributes:{},
  cancelled:false,closed:false,locked:false,participants:[]};
const w={id:'w1',revision:4,status:'draft',validation:{findings:[]}};
const candidate={person_id:'p1',display_name:'Synthetic staff',status:'ok',findings:[]};
const result={workspace_revision:4,shift_id:'s1',replace_assignment_id:null,source_fingerprint:'fp-4',
  slot:{...at,participation:'staff',overtime:false,segments:[]},candidates:[candidate]};
const assign=async moved=>{
  globalThis.fetch=async(path,opts)=>{
    if(path.startsWith('/api/workspaces/w1/parts'))
      return json({revision:5,items:[{...shift,...(moved?{location_id:'loc2'}:{})}],has_more:false,limit:100});
    if(path.startsWith('/api/workspaces/'))return stage==='rota'&&!moved?refused():json({workspace:{...w,revision:5}});
    if(path.startsWith('/api/planner/fill-options'))
      return stage==='candidates'?refused():json({...result,workspace_revision:5,source_fingerprint:'fp-5'});
    assert.equal(path,'/api/commands');writes.push(JSON.parse(opts.body));
    return writes.length===1?refused('The draft changed.','STALE_REVISION'):refused();
  };
  return assignCandidate(w,shift,candidate,result).then(()=>assert.fail('saved'),e=>e);
};
const shown=await assign(false);
assert.ok(shown instanceof api.UnavailableChange,shown.message);
assert.doesNotMatch(shown.message,/Private|73/);assert.equal(shown.details,undefined);
assert.equal(writes.length,stage==='second save'?2:1);
for(const message of footer)assert.doesNotMatch(message,/Private|73/);
writes.length=0;
assert.ok(await assign(true) instanceof ReconcileRefusal);assert.equal(writes.length,1);
""")


# A duty without supervision rules whose saved supervisor (s1) is a member up to 4 October only. The server answers any
# later day with that supervisor as not found, the same words as for a session or rota that is gone.
ENDED_SUPERVISOR = REFUSE + r"""
globalThis.Option=function(label,value){const o=document.createElement('option');o.append(label);o.value=value;o.label=label;return o;};
N.prototype.add=function(option){this.append(option);};
const {shiftForm}=await mod('forms.js');
ctx.catalogues.assignment_types[0].definition={};
const shift=session('duty',[{...seat('p1','trainee'),supervisor_person_id:'s1'}]);
const rota={...workspace};
let reply=Promise.resolve(),rotaStatus=200,refusedStatus=404,reads=0;
const keeps=q=>q.payload.start.startsWith('2026-10-04')||q.payload.participants[0].supervisor_person_id!=='s1';
const error=(status,code)=>new Response(JSON.stringify({error:{code,message:'Private record 73'}}),{status,headers:{'content-type':'application/json'}});
const answered=async(q,ok)=>{
  const late=reply;
  if(keeps(q))return json(ok);
  await late;
  return refusedStatus===404?refused():error(refusedStatus,refusedStatus===401?'SESSION_EXPIRED':'FORBIDDEN');
};
globalThis.fetch=async(path,opts)=>{
  if(path.startsWith('/api/people-picker?')){
    const current=new URLSearchParams(path.split('?')[1]).get('day')==='2026-10-04';
    return json({people:people.filter(p=>current||p.id!=='s1').map(p=>({id:p.id,name:p.display_name,ambiguous:false})),
      saved_people:{p1:'Synthetic p1',s1:'Synthetic s1'},sharing:false,has_more:false});
  }
  if(path.startsWith('/api/workspaces/w1')&&!opts?.body){
    reads++;return rotaStatus===200?json({workspace:rota}):error(rotaStatus,rotaStatus===404?'NOT_FOUND':'FORBIDDEN');
  }
  if(path.endsWith('preview')){const q=JSON.parse(opts.body);previews.push(q);return answered(q,preview);}
  if(path==='/api/commands'){
    const q=JSON.parse(opts.body);writes.push(q);
    return answered(q,{workspace:{...workspace,revision:5},shifts:[],validation:{error_count:0}});
  }
  return serve(path,opts);
};
shiftForm(ctx,{workspace,shifts:[shift]},shift);await settle();
const form=document.querySelectorAll('form').at(-1),link=named(form,'Named supervisor'),wrap=link.parentElement;
const time=(name,value)=>{const field=named(form,name);picker.setDateValue(field,value);field.dispatchEvent(new Event('change',{bubbles:true}));};
const move=async day=>{time('Session start',day+'T08:00');time('Session end',day+'T12:00');await settle();};
const saveButton=buttonText(form,'Save draft session');  // it reads “Saving…” during a slow save
const held=()=>saveButton.disabled,sent=()=>previews.length+writes.length;
const alerts=()=>form.querySelectorAll('[role=alert]').map(n=>n.textContent);
const attempt=async()=>{
  if(phase==='command')submit(form);else await tick(900);
  await until(()=>sent());await settle();
  if(phase==='command')await until(()=>!saveButton.hasAttribute('aria-busy'));
};
const said=day=>`Synthetic s1 can’t stay as named supervisor on ${day} 2026: not a current department member that day. Choose another, clear the field or change the day.`;
const open=day=>{
  assert.equal(link.value,'s1');assert.ok(!link.disabled);assert.ok(held());
  assert.ok(wrap.textContent.includes(said(day)),wrap.textContent);assert.deepEqual(alerts(),[said(day)]);
  assert.doesNotMatch(form.textContent,/Private|73|Reopen/);
};
const keep=form.querySelectorAll('input').find(i=>/^Keep assigned/.test(i.getAttribute('aria-label')||''));
"""


@pytest.mark.parametrize('phase', ['preview', 'command'])
@pytest.mark.parametrize('way', ['another', 'clear', 'old day'])
def test_a_supervisor_who_left_by_the_new_day_can_be_replaced_and_saved(client_modules, phase, way):
    run(client_modules, f"const phase='{phase}',way='{way}';" + ENDED_SUPERVISOR + r"""
keep.checked=true;keep.dispatchEvent(new Event('change',{bubbles:true}));
await move('2026-10-05');await attempt();open('Mon 5 Oct');assert.equal(reads,1);
const once=sent();
// Nobody changed anything: Save, the pause after typing, a live change and a list that loads again send nothing.
submit(form);await settle();await tick(900);
api.forgetReads(null);await settle();await tick(900);
form.dispatchEvent(new CustomEvent('participants-changed',{detail:{listSettled:true}}));await settle();await tick(900);
assert.equal(sent(),once,'the refused values are not sent again');open('Mon 5 Oct');
if(way==='old day')await move('2026-10-04');else{change(link,way==='another'?'s2':'');await settle();}
assert.deepEqual(alerts(),[]);assert.doesNotMatch(wrap.textContent,/can’t stay/);
assert.ok(held());submit(form);await settle();assert.equal(sent(),once,'the new values are checked before they can be saved');
await tick(900);await settle();assert.equal(previews.length,phase==='preview'?2:1);assert.ok(!held());
const before=writes.length,saved=new Promise(done=>form.addEventListener('rota-form-saved',done,{once:true}));
submit(form);await saved;assert.equal(writes.length,before+1);
const {start,participants:[person]}=writes.at(-1).payload;
assert.equal(start.slice(0,10),way==='old day'?'2026-10-04':'2026-10-05');
assert.equal(person.supervisor_person_id,{another:'s2',clear:null,'old day':'s1'}[way]);assert.ok(person.fixed);
""")


@pytest.mark.parametrize('then', ['old day', 'third day', 'another supervisor'])
def test_a_late_refusal_of_a_supervisor_who_left_never_touches_newer_values(client_modules, then):
    run(client_modules, f"const phase='preview',then='{then}';" + ENDED_SUPERVISOR + r"""
const late=hold();reply=late.promise;
await move('2026-10-05');await tick(900);assert.equal(previews.length,1);
reply=Promise.resolve();
if(then==='another supervisor'){change(link,'s2');await settle();}else await move(then==='old day'?'2026-10-04':'2026-10-06');
late.send();await settle();await settle();
assert.deepEqual(alerts(),[]);assert.doesNotMatch(wrap.textContent,/can’t stay/);assert.ok(!link.disabled);
await tick(900);await settle();await settle();assert.equal(previews.length,2);
if(then==='third day'){
  // Refused a second time, for the day now shown.
  open('Tue 6 Oct');await move('2026-10-05');await tick(900);await settle();await settle();open('Mon 5 Oct');
}else assert.deepEqual(alerts(),[]);
""")


@pytest.mark.parametrize('phase', ['preview', 'command'])
@pytest.mark.parametrize('loss', ['rota gone', 'rota closed to them', 'rota changed', 'rota archived', 'same day', 'signed out'])
def test_a_real_loss_still_clears_the_supervisor_and_holds_the_save(client_modules, phase, loss):
    run(client_modules, f"const phase='{phase}',loss='{loss}';" + ENDED_SUPERVISOR + r"""
if(loss==='rota gone')rotaStatus=404;if(loss==='rota closed to them')rotaStatus=403;
if(loss==='rota changed')rota.revision=5;if(loss==='rota archived')rota.status='archived';
if(loss==='signed out')refusedStatus=401;
if(loss==='same day'){
  // The saved day never refuses this supervisor, so not found there means the session itself.
  const ask=globalThis.fetch;
  globalThis.fetch=async(path,opts)=>{
    if(path.endsWith('preview')||path==='/api/commands'){(path==='/api/commands'?writes:previews).push(JSON.parse(opts.body));return refused();}
    return ask(path,opts);
  };
  time('Session end','2026-10-04T11:00');await settle();
}else await move('2026-10-05');
await attempt();
assert.ok(link.disabled);assert.doesNotMatch(wrap.textContent+link.options.map(o=>o.textContent).join(),/Synthetic/);
assert.doesNotMatch(form.textContent,loss==='signed out'?/can’t stay/:/Private|73|can’t stay/);
assert.equal(sent(),1);
submit(form);calculate(form);await settle();await tick(900);
for(const day of ['2026-10-04','2026-10-06','2026-10-05']){
  await move(day);await tick(900);calculate(form);submit(form);await settle();
  assert.ok(link.disabled);assert.ok(held());assert.doesNotMatch(wrap.textContent,/Synthetic/);
}
assert.equal(sent(),1);
""")


@pytest.mark.parametrize('phase', ['preview', 'command'])
@pytest.mark.parametrize('gone', [False, True])
def test_an_edit_while_the_rota_is_read_again_neither_undoes_a_loss_nor_opens_the_save(client_modules, phase, gone):
    run(client_modules, f"const phase='{phase}',gone={str(gone).lower()};" + ENDED_SUPERVISOR + r"""
const again=hold(),ask=globalThis.fetch;let asked=0;
globalThis.fetch=async(path,opts)=>{
  if(path.startsWith('/api/workspaces/w1')&&!opts?.body){asked++;await again.promise;if(gone)rotaStatus=404;}
  return ask(path,opts);
};
await move('2026-10-05');
if(phase==='command')submit(form);else await tick(900);
await until(()=>asked);change(link,'s2');again.send();
await until(()=>phase==='command'?!saveButton.hasAttribute('aria-busy'):held());await settle();
assert.ok(held());assert.equal(sent(),1);assert.doesNotMatch(form.textContent,/can’t stay/);
if(gone){
  assert.ok(link.disabled);assert.match(form.textContent,/Reopen the session and check the details/);
  await move('2026-10-04');await tick(900);calculate(form);submit(form);await settle();assert.equal(sent(),1);assert.ok(held());
}else{
  assert.equal(link.value,'s2');assert.ok(!link.disabled);submit(form);await settle();assert.equal(sent(),1);
  await tick(900);await until(()=>!held());assert.equal(previews.at(-1).payload.participants[0].supervisor_person_id,'s2');
}
""")


def test_a_rota_that_goes_after_the_first_refusal_locks_whatever_is_chosen(client_modules):
    run(client_modules, "const phase='preview';" + ENDED_SUPERVISOR + r"""
await move('2026-10-05');await attempt();open('Mon 5 Oct');
rotaStatus=404;
const ask=globalThis.fetch;
globalThis.fetch=async(path,opts)=>{
  if(path.endsWith('preview')){previews.push(JSON.parse(opts.body));return refused();}
  return ask(path,opts);
};
change(link,'s2');await tick(900);await settle();await settle();
assert.equal(sent(),2);assert.ok(link.disabled);assert.ok(held());assert.doesNotMatch(wrap.textContent,/Synthetic/);
assert.match(form.textContent,/Reopen the session and check the details/);
await move('2026-10-04');await tick(900);calculate(form);submit(form);await settle();assert.equal(sent(),2);assert.ok(held());
""")


@pytest.mark.parametrize('phase', ['preview', 'command'])
def test_a_duty_with_supervision_rules_keeps_its_own_check_and_the_reopen_guidance(client_modules, phase):
    run(client_modules, f"const phase='{phase}';" + ENDED_SUPERVISOR.replace(
        "ctx.catalogues.assignment_types[0].definition={};", "").replace(
        "supervisor_person_id:'s1'}]);", "supervisor_person_id:'s1'},seat('s1')]);") + r"""
await move('2026-10-05');buttonText(form,'Check supervisors').click();await settle();
assert.equal(options.at(-1).shift.start.slice(0,10),'2026-10-05');assert.ok(!link.disabled);
await attempt();
assert.equal(reads,0);assert.ok(link.disabled);assert.doesNotMatch(wrap.textContent,/Synthetic|can’t stay/);
assert.match(form.textContent,/Reopen the session and check the details/);
assert.ok(held());
""")


def test_a_check_that_fails_for_a_moment_holds_the_save_until_it_is_asked_again(client_modules):
    run(client_modules, "const phase='preview';" + ENDED_SUPERVISOR + r"""
await move('2026-10-05');await attempt();open('Mon 5 Oct');
const ask=globalThis.fetch;
globalThis.fetch=async(path,opts)=>path.endsWith('preview')?(previews.push(JSON.parse(opts.body)),fail(503)):ask(path,opts);
change(link,'s2');await tick(900);await until(()=>form.querySelector('.preview-unavailable'));
assert.equal(link.value,'s2');assert.ok(!link.disabled);assert.ok(held());
globalThis.fetch=ask;calculate(form);await until(()=>!held());
const saved=new Promise(done=>form.addEventListener('rota-form-saved',done,{once:true}));
submit(form);await saved;assert.equal(writes.at(-1).payload.participants[0].supervisor_person_id,'s2');
""")


# Copy, Exchange and the two recurring-session dialogs send their change through draftImpact without a session.
DIALOG = REFUSE + r"""
const {draftImpact}=await mod('draft_impact.js');
const refusal=(status,code)=>new Response(JSON.stringify({error:{code,message:'Private record 73'}}),{status,headers:{'content-type':'application/json'}});
const rota={...workspace,revision:5},shownFirst=['draft.swap','shift.copy'].includes(kind);
let closed=false,extra={},first=()=>refusal(409,'STALE_REVISION'),second=()=>json({workspace:{...rota,revision:6},shifts:[]});
let read=async()=>json({workspace:rota}),check=async()=>json(preview);
globalThis.fetch=async(path,opts)=>{
  if(path.startsWith('/api/workspaces/w1'))return read();
  const q=JSON.parse(opts.body);
  if(path==='/api/planner/preview'){previews.push(q);return check(q);}
  writes.push(q);return writes.length===1?first():second(q);
};
dom.formInto(main,()=>{closed=true;form.remove();},()=>{},f=>{
  const note=document.createElement('textarea');f.append(note);
  return draftImpact(f,ctx,()=>({kind,expected_revision:4,payload:{workspace_id:'w1',reason:note.value,...extra}}),kind==='draft.swap');
});
const form=main.querySelector('form'),reason=form.querySelector('textarea');
const saveButton=buttonText(form,'Save'),calcBtn=buttonText(form,'Calculate draft impact');
const done=async()=>{await until(()=>closed||!saveButton.hasAttribute('aria-busy'));};
const alerts=()=>form.querySelectorAll('[role=alert]').map(n=>n.textContent);
"""
DIALOG_KINDS = ['shift.copy', 'draft.swap', 'series.expand', 'series.reconcile']
# Sent once more, these can undo or repeat what another planner did: without a check on screen the new one is shown first.
# An update of recurring sessions joins them with its tick (REPLACING), which the tests of all kinds leave out.
SHOWN_FIRST = ['draft.swap', 'shift.copy']
REPLACING = ('series.reconcile', {'replace_modified': True})
EDITED = ('The rota changed, and you edited this meanwhile. The earlier changes were not saved. '
          'Save again to save what is here now.')


# Without a check before the press these send no second save by itself.
@pytest.mark.parametrize('kind,during', [(kind, during) for kind in DIALOG_KINDS for during in ['rota read', 'check', 'refused check', 'refused save']
    if kind not in SHOWN_FIRST or during != 'refused save'])
def test_the_one_stale_retry_never_saves_values_edited_since(client_modules, kind, during):
    run(client_modules, f"const kind='{kind}',during='{during}',edited={json.dumps(EDITED)};" + DIALOG + r"""
const held=hold(),reached=hold();
const wait=async answer=>{reached.send();await held.promise;return answer();};
if(during==='rota read')read=()=>wait(()=>json({workspace:rota}));
if(during==='check')check=()=>wait(()=>json(preview));
if(during==='refused check')check=()=>wait(()=>refusal(422,'EDIT_INVALID'));
if(during==='refused save')second=()=>wait(()=>refusal(422,'EDIT_INVALID'));
change(reason,'First');submit(form);await reached.promise;
change(reason,'Second');held.send();await done();
assert.ok(!closed);assert.deepEqual(alerts(),[edited]);assert.doesNotMatch(form.textContent,/Private|73/);
assert.equal(reason.value,'Second');assert.ok(!saveButton.disabled);
const sent=during==='refused save'?2:1;assert.equal(writes.length,sent);
check=async()=>json(preview);await tick(900);await settle();assert.equal(writes.length,sent,'nothing is saved until the person presses again');
read=async()=>json({workspace:rota});first=second=()=>json({workspace:{...rota,revision:6},shifts:[]});
submit(form);await until(()=>closed);
assert.equal(writes.length,sent+1);assert.equal(writes.at(-1).payload.reason,'Second');
""")


@pytest.mark.parametrize('kind', [kind for kind in DIALOG_KINDS if kind not in SHOWN_FIRST])
def test_the_one_stale_retry_still_saves_untouched_values_by_itself(client_modules, kind):
    run(client_modules, f"const kind='{kind}';" + DIALOG + r"""
change(reason,'First');submit(form);await until(()=>closed);
assert.deepEqual(writes.map(q=>[q.expected_revision,q.payload.reason]),[[4,'First'],[5,'First']]);assert.equal(previews.at(-1).expected_revision,5);
""")


UNSEEN = pytest.mark.parametrize('kind,extra,said', [
    ('draft.swap', {}, 'The rota changed before this exchange was checked, so nothing was saved. These two may have been exchanged already.'),
    ('shift.copy', {}, 'The rota changed before this copy was checked, so nothing was saved. Another planner may have made the same copy.'),
    (*REPLACING, 'The rota changed before this update was checked, so nothing was saved. Another planner may have changed these sessions,'),
], ids=['exchange', 'copy', 'update-replacing'])


@UNSEEN
def test_a_change_nobody_saw_checked_waits_for_a_press_once_the_rota_changed(client_modules, kind, extra, said):
    """Another planner may have made this very exchange or copy, or changed what the update replaces."""
    run(client_modules, f"const kind='{kind}',said={json.dumps(said)};" + REVIEW + f"extra={json.dumps(extra)};" + r"""
found=()=>json(preview);change(reason,'First');await press();
assert.ok(!closed);assert.deepEqual(stored,[]);assert.equal(writes.length,1);assert.equal(previews.at(-1).expected_revision,5);
assert.ok(form.textContent.includes(said),form.textContent);
await tick(900);await settle();assert.equal(writes.length,1,'nothing is sent by itself');
await press();assert.ok(closed);assert.deepEqual(stored.map(q=>[q.expected_revision,q.payload.reason]),[[5,'First']]);
""")


@UNSEEN
@pytest.mark.parametrize('moved', ['the rota', 'only its inputs'])
def test_such_a_change_still_saves_by_itself_when_nothing_changed_for_it(client_modules, kind, extra, said, moved):
    """Its check was on screen and is the same for the newer rota, or the rota did not change at all. (The server never gives
    a copy the same check twice, since new sessions get new ids: test_browser_unseen_draft_change.py.)"""
    run(client_modules, f"const kind='{kind}',inputs={str(moved != 'the rota').lower()};" + REVIEW + f"extra={json.dumps(extra)};" + r"""
found=()=>json(preview);change(reason,'First');rota.revision=4;
if(inputs){const store=first;first=()=>refusal(409,'STALE_INPUTS');second=store;}
else{calcBtn.click();await until(()=>previews.length===1);await settle();rota.revision=5;}
await press();assert.ok(closed);assert.equal(writes.length,2);
assert.deepEqual(stored.map(q=>q.expected_revision),[inputs?4:5]);
""")


def test_a_retry_that_fails_on_the_server_never_says_that_the_earlier_values_were_not_saved(client_modules):
    # Unlike a refusal, a server error does not prove that nothing was saved.
    run(client_modules, "const kind='series.expand';" + DIALOG + r"""
const held=hold(),reached=hold();
second=async()=>{reached.send();await held.promise;return refusal(500,'INTERNAL_ERROR');};
change(reason,'First');submit(form);await reached.promise;change(reason,'Second');held.send();await done();
assert.ok(!closed);assert.equal(writes.length,2);assert.equal(alerts().length,1);assert.doesNotMatch(alerts()[0],/were not saved/);
assert.equal(reason.value,'Second');
""")


# Without a check before the press these send no second save by itself.
@pytest.mark.parametrize('kind,stage', [(kind, stage) for kind in DIALOG_KINDS for stage in ['preview', 'save', 'rota read', 'second check', 'second save']
    if kind not in SHOWN_FIRST or stage != 'second save'])
@pytest.mark.parametrize('closed_by', ['no longer a draft', 'access ended'])
def test_a_rota_closed_to_the_dialog_holds_it_for_good(client_modules, kind, stage, closed_by):
    run(client_modules, f"const kind='{kind}',stage='{stage}',ended={str(closed_by == 'access ended').lower()};" + DIALOG + r"""
const shut=()=>ended?refusal(403,'FORBIDDEN'):refusal(409,'WORKFLOW_STATE');
if(stage==='preview')check=async()=>shut();
if(stage==='save')first=shut;
if(stage==='rota read')read=async()=>ended?shut():json({workspace:{...rota,status:'submitted'}});
if(stage==='second check')check=async()=>shut();
if(stage==='second save')second=shut;
change(reason,'Keep this');
if(stage==='preview'){calcBtn.click();await until(()=>alerts().length);}else{submit(form);await done();}
await settle();
const said=ended?'Your access to this rota has changed. Check the latest rota on Schedule.'
  :'This rota is no longer a draft, so nothing was saved. Check the latest rota on Schedule.';
assert.ok(!closed);assert.deepEqual(alerts(),[said]);assert.doesNotMatch(form.textContent,/Private|73/);
assert.ok(saveButton.disabled);assert.ok(calcBtn.disabled);assert.equal(reason.value,'Keep this');
const sent=previews.length+writes.length;
change(reason,'Keep editing');submit(form);calcBtn.click();await tick(50);await tick(900);await settle();
assert.equal(previews.length+writes.length,sent);assert.ok(saveButton.disabled);
""")


@pytest.mark.parametrize('kind', DIALOG_KINDS)
def test_another_refusal_leaves_the_dialog_usable(client_modules, kind):
    run(client_modules, f"const kind='{kind}';" + DIALOG + r"""
first=()=>refusal(403,'GROUP_EDIT_AUTHORITY');
change(reason,'First');submit(form);await done();
assert.ok(!closed);assert.ok(!saveButton.disabled);assert.ok(!calcBtn.disabled);
change(reason,'Second');submit(form);await until(()=>closed);assert.equal(writes.at(-1).payload.reason,'Second');
""")


# The rota as the server holds it: a check or a save for any other revision is stale.
REVIEW = DIALOG + r"""
const high=(message='High')=>({...preview,source_fingerprint:'fp-'+rota.revision,
  validation:{valid:true,error_count:0,warning_count:1,findings:[{severity:'warning',code:'MAX_HOURS',message}]}});
let found=()=>json(high());
check=async q=>q.expected_revision===rota.revision?found(q):refusal(409,'STALE_REVISION');
let stored=[];
first=second=()=>{const q=writes.at(-1);if(q.expected_revision!==rota.revision)return refusal(409,'STALE_REVISION');
  stored.push(q);return json({workspace:{...rota,revision:rota.revision+1},shifts:[]});};
const press=async()=>{submit(form);await done();await settle();};
const review=/Nothing was saved. Review the updated impact and try saving again|^What this changesCalculate draft impactThe rota changed before this (exchange|copy) was checked, so nothing was saved\./;
"""


@pytest.mark.parametrize('kind', DIALOG_KINDS)
def test_a_reviewed_finding_is_saved_once_for_the_revision_it_was_found_at(client_modules, kind):
    run(client_modules, f"const kind='{kind}';" + REVIEW + r"""
change(reason,'First');await press();
assert.ok(!closed);assert.match(form.textContent,review);assert.deepEqual(stored,[]);
submit(form);submit(form);await until(()=>closed);
assert.deepEqual(stored.map(q=>[q.expected_revision,q.expected_fingerprint,q.payload.reason]),[[5,'fp-5','First']]);
assert.equal(writes.length,2);
""")


@pytest.mark.parametrize('kind', DIALOG_KINDS)
@pytest.mark.parametrize('same', [True, False])
def test_a_rota_changed_again_after_the_review_is_reviewed_again_before_anything_is_saved(client_modules, kind, same):
    run(client_modules, f"const kind='{kind}',same={str(same).lower()};" + REVIEW + r"""
change(reason,'First');await press();
rota.revision=6;if(!same)found=()=>json(high('Another finding'));
await press();
assert.ok(!closed);assert.deepEqual(stored,[]);assert.match(form.textContent,review);
assert.equal(form.textContent.includes('Another finding'),!same);assert.equal(previews.at(-1).expected_revision,6);
submit(form);await until(()=>closed);
assert.deepEqual(stored.map(q=>[q.expected_revision,q.expected_fingerprint]),[[6,'fp-6']]);
""")


@pytest.mark.parametrize('kind', DIALOG_KINDS)
@pytest.mark.parametrize('at', ['check', 'save'])
def test_a_blocking_finding_is_never_saved_after_a_review(client_modules, kind, at):
    run(client_modules, f"const kind='{kind}',where='{at}';" + REVIEW + r"""
if(where==='check')found=()=>refusal(422,'EDIT_INVALID');
const save=first;let blocked=0;
first=second=()=>writes.at(-1).expected_revision===rota.revision?(blocked++,refusal(422,'EDIT_INVALID')):save();
change(reason,'First');for(let i=0;i<4;i++)await press();
assert.ok(!closed);assert.deepEqual(stored,[]);assert.equal(blocked>0,where==='save');
""")


@pytest.mark.parametrize('kind', DIALOG_KINDS)
def test_an_edit_after_the_review_is_checked_before_it_is_saved(client_modules, kind):
    run(client_modules, f"const kind='{kind}';" + REVIEW + r"""
change(reason,'First');await press();
found=()=>json(high('Found for the edit'));change(reason,'Second');
await press();
assert.ok(!closed);assert.deepEqual(stored,[]);assert.match(form.textContent,/Found for the edit/);
assert.equal(previews.at(-1).payload.reason,'Second');assert.equal(previews.at(-1).expected_revision,5);
submit(form);await until(()=>closed);
assert.deepEqual(stored.map(q=>[q.expected_revision,q.payload.reason]),[[5,'Second']]);
""")


@pytest.mark.parametrize('kind', DIALOG_KINDS)
def test_calculate_after_the_rota_changed_checks_it_as_it_is_now(client_modules, kind):
    run(client_modules, f"const kind='{kind}';" + REVIEW + r"""
change(reason,'First');calcBtn.click();await until(()=>!calcBtn.disabled);
assert.deepEqual(previews.map(q=>q.expected_revision),[4,5]);assert.match(form.textContent,/High/);assert.deepEqual(alerts(),[]);
submit(form);await until(()=>closed);
assert.deepEqual(stored.map(q=>[q.expected_revision,q.expected_fingerprint]),[[5,'fp-5']]);assert.equal(writes.length,1);
""")


@pytest.mark.parametrize('kind', DIALOG_KINDS)
def test_calculate_gives_up_on_a_rota_that_keeps_changing_and_stays_usable(client_modules, kind):
    run(client_modules, f"const kind='{kind}';" + REVIEW + r"""
const settled=check;
// A check of an earlier state is on screen before the rota starts moving.
change(reason,'First');await tick(900);await until(()=>!calcBtn.disabled);  // Exchange checks an edit by itself
calcBtn.click();await until(()=>!calcBtn.disabled);assert.match(form.textContent,/High/);
const before=previews.length;
check=async()=>{rota.revision++;return refusal(409,'STALE_REVISION');};
calcBtn.click();await until(()=>!calcBtn.disabled);await settle();
assert.equal(previews.length-before,3);
assert.match(form.textContent,/The rota keeps changing. Nothing has been saved. Calculate again./);
assert.doesNotMatch(form.textContent,/High|Calculating|Private|73/);assert.equal(reason.value,'First');
assert.ok(!closed);assert.ok(!saveButton.disabled);assert.deepEqual(writes,[]);
await tick(900);await settle();assert.equal(previews.length-before,3,'nothing goes on by itself');
// Save has no check to stand on: the rota is read and checked, and what it finds is shown first.
check=settled;await press();
assert.ok(!closed);assert.deepEqual(stored,[]);assert.match(form.textContent,review);assert.equal(writes[0].expected_fingerprint,undefined);
assert.equal(writes[0].expected_revision,4);
submit(form);await until(()=>closed);assert.deepEqual(stored.map(q=>q.expected_revision),[rota.revision]);
""")


@pytest.mark.parametrize('kind', DIALOG_KINDS)
def test_calculate_shows_the_result_when_the_rota_settles_within_the_rounds(client_modules, kind):
    run(client_modules, f"const kind='{kind}';" + REVIEW + r"""
const settled=check;let moves=2;
check=async q=>moves-->0?(rota.revision++,refusal(409,'STALE_REVISION')):settled(q);
// Twice in a row: the rounds of one press are not counted against the next.
for(const last of [7,9]){
  moves=2;const before=previews.length;
  change(reason,'For '+last);calcBtn.click();await until(()=>!calcBtn.disabled);
  assert.equal(previews.length-before,3);assert.equal(previews.at(-1).expected_revision,last);
  assert.match(form.textContent,/High/);assert.doesNotMatch(form.textContent,/keeps changing/);
}
submit(form);await until(()=>closed);assert.deepEqual(stored.map(q=>[q.expected_revision,q.expected_fingerprint]),[[9,'fp-9']]);
""")


@pytest.mark.parametrize('kind,stale', [(kind, stale) for kind in DIALOG_KINDS for stale in ['check', 'save']
    if kind not in SHOWN_FIRST or stale != 'save'])
def test_a_save_retries_once_at_most_on_a_rota_that_keeps_changing(client_modules, kind, stale):
    run(client_modules, f"const kind='{kind}',where='{stale}';" + REVIEW + r"""
first=second=()=>{rota.revision++;return refusal(409,'STALE_REVISION');};
check=async()=>{if(where==='check'){rota.revision++;return refusal(409,'STALE_REVISION');}return json(preview);};
change(reason,'First');await press();
assert.equal(writes.length,where==='save'?2:1);assert.equal(previews.length,1);
assert.ok(!closed);assert.ok(!saveButton.disabled);assert.match(form.textContent,/The rota changed again while retrying/);
await tick(900);await settle();assert.equal(writes.length,where==='save'?2:1);
""")


# A save that the server took although its answer never came: the revision it leads to makes the next save stale.
@pytest.mark.parametrize('kind', DIALOG_KINDS)
@pytest.mark.parametrize('unknown', ['server fault', 'session renewed'])
def test_after_a_save_that_may_have_gone_through_nothing_is_saved_without_a_new_press(client_modules, kind, unknown):
    run(client_modules, f"const kind='{kind}',renewed={str(unknown == 'session renewed').lower()};" + REVIEW + r"""
// The check finds nothing, so without that first save the retry would save by itself.
found=()=>json(preview);rota.revision=4;
const save=first,held=hold(),reached=hold();
first=async()=>{const reply=save();rota.revision=5;reached.send();await held.promise;return renewed?reply:refusal(500,'INTERNAL_ERROR');};
change(reason,'First');submit(form);await reached.promise;assert.equal(stored.length,1);
if(renewed){globalThis.document.cookie='';api.clearSessionState();}
held.send();await done();assert.ok(!closed);
if(renewed)assert.deepEqual(alerts(),['Couldn’t confirm whether it saved. Check the rota before trying again.']);
change(reason,'Second');await press();
assert.equal(stored.length,1,'saved a second time by itself');assert.ok(!closed);
assert.match(form.textContent,/an earlier save of yours could not be confirmed: it may be in the rota already/);
assert.doesNotMatch(form.textContent,/Nothing was saved/);
await tick(900);await settle();assert.equal(stored.length,1);
submit(form);await until(()=>closed);
assert.deepEqual(stored.map(q=>[q.expected_revision,q.payload.reason]),[[4,'First'],[5,'Second']]);
""")


@pytest.mark.parametrize('kind', DIALOG_KINDS)
def test_a_read_that_fails_during_the_retry_does_not_count_as_a_save_that_may_have_gone_through(client_modules, kind):
    run(client_modules, f"const kind='{kind}';" + REVIEW + r"""
found=()=>json(preview);const known=read;read=async()=>fail(503);
change(reason,'First');await press();assert.ok(!closed);assert.deepEqual(stored,[]);
read=known;await press();if(shownFirst){assert.match(form.textContent,/before this (exchange|copy) was checked/);assert.doesNotMatch(form.textContent,/could not be confirmed/);await press();}assert.ok(closed);
assert.equal(stored.length,1);assert.equal(stored[0].expected_revision,5);
""")


@pytest.mark.parametrize('kind', DIALOG_KINDS)
@pytest.mark.parametrize('status,code', [(503, 'RULE_CATALOGUE_BUSY'), (503, 'DATABASE_READ_TIMEOUT'), (429, 'RATE_LIMITED')])
def test_a_definite_refusal_is_never_taken_for_a_save_that_may_have_gone_through(client_modules, kind, status, code):
    run(client_modules, f"const kind='{kind}',status={status},code='{code}';" + REVIEW + r"""
found=()=>json(preview);const save=first;first=()=>refusal(status,code);
change(reason,'First');await press();assert.ok(!closed);assert.deepEqual(stored,[]);assert.equal(writes.length,1);
// The rota moved on through somebody else: the ordinary retry saves these values, without a word about an earlier save.
change(reason,'Second');await press();if(shownFirst){assert.match(form.textContent,/before this (exchange|copy) was checked/);assert.doesNotMatch(form.textContent,/could not be confirmed/);await press();}assert.ok(closed);
assert.deepEqual(stored.map(q=>[q.expected_revision,q.payload.reason]),[[5,'Second']]);
assert.doesNotMatch(form.textContent,/may be in the rota|could not be confirmed/);
""")


# A save that ends without any answer: api.ts asks again until its time is up. The harness lets that time pass at once.
UNANSWERED = REVIEW + r"""
let ahead=0;const begun=Date.now,later=globalThis.setTimeout;Date.now=()=>begun()+ahead;
globalThis.setTimeout=(run,ms,...rest)=>{if(ms>=1000&&ms<60000){ahead+=ms;return later(run,0,...rest);}return later(run,ms,...rest);};
found=()=>json(preview);rota.revision=4;
const store=first,ask=globalThis.fetch,receipts=new Map(),lost=()=>{throw new TypeError('no answer');};
let silent=true,commits=true,asked=[],receipt=key=>receipts.has(key)?json({status:'committed',result:receipts.get(key)}):refusal(404,'RECEIPT_NOT_FOUND');
globalThis.fetch=async(path,opts={})=>{
  if(path.startsWith('/api/commands/')){const key=decodeURIComponent(path.slice(14));asked.push(key);return silent?lost():receipt(key);}
  if(path!=='/api/commands'||!silent)return ask(path,opts);
  const key=new Headers(opts.headers).get('Idempotency-Key'),q=JSON.parse(opts.body);writes.push(q);
  if(commits&&!receipts.has(key)&&q.expected_revision===rota.revision){stored.push(q);rota.revision++;receipts.set(key,{workspace:{...rota}});}
  return lost();
};
const unanswered=async note=>{
  silent=true;change(reason,note);submit(form);
  while(saveButton.hasAttribute('aria-busy')){for(const [id,timer] of [...timers])if(timer.ms<60000){timers.delete(id);ahead+=timer.ms;timer.fn();}await settle();}
  silent=false;assert.match(form.textContent,/Couldn’t confirm whether it saved/);
};
const warned=/it may be in the rota already/;
"""


@pytest.mark.parametrize('kind', DIALOG_KINDS)
@pytest.mark.parametrize('answer', ['fails', 'refused', 'slow'])
def test_without_a_usable_receipt_nothing_is_saved_by_itself(client_modules, kind, answer):
    run(client_modules, f"const kind='{kind}',how='{answer}';" + UNANSWERED + r"""
await unanswered('First');assert.equal(stored.length,1);
const held=hold();
receipt=how==='fails'?lost:how==='refused'?()=>refusal(403,'FORBIDDEN'):async()=>{await held.promise;return refusal(404,'RECEIPT_NOT_FOUND');};
const before=writes.length;change(reason,'Second');submit(form);await until(()=>asked.length);await settle();
if(how==='slow'){assert.equal(writes.length,before,'nothing is sent while the receipt is on its way');held.send();}
await done();await settle();
assert.ok(!closed);assert.equal(stored.length,1);assert.match(form.textContent,warned);
await tick(900);await settle();assert.equal(stored.length,1);
submit(form);await until(()=>closed);assert.deepEqual(stored.map(q=>q.payload.reason),['First','Second']);
""")


@pytest.mark.parametrize('kind', DIALOG_KINDS)
def test_after_two_saves_without_an_answer_nothing_is_saved_by_itself(client_modules, kind):
    run(client_modules, f"const kind='{kind}';" + UNANSWERED + r"""
// The first one was stored; the edited second one never was, because the first had moved the rota on.
await unanswered('First');receipt=()=>refusal(404,'RECEIPT_NOT_FOUND');
await unanswered('Second');assert.deepEqual(stored.map(q=>q.payload.reason),['First']);
receipt=key=>receipts.has(key)?json({status:'committed',result:receipts.get(key)}):refusal(404,'RECEIPT_NOT_FOUND');
change(reason,'Third');await press();
assert.deepEqual(stored.map(q=>q.payload.reason),['First']);assert.ok(!closed);
assert.match(form.textContent,/it may be in the rota already|went through after all/);
""")


@pytest.mark.parametrize('kind', DIALOG_KINDS)
@pytest.mark.parametrize('how', ['no answer', 'server fault'])
@pytest.mark.parametrize('opened', ['after it', 'before it', 'after the rota was read again'])
def test_another_form_never_repeats_by_itself_a_save_that_may_have_gone_through(client_modules, kind, how, opened):
    # The page's hold on the rota ends as soon as the rota was read again; a form opened before that read still shows the old rota.
    run(client_modules, f"const kind='{kind}',how='{how}',opened='{opened}';" + UNANSWERED + r"""
const open=revision=>{
  const other={closed:false},box=document.createElement('div');main.append(box);
  dom.formInto(box,()=>{other.closed=true;},()=>{},f=>{
    const note=document.createElement('textarea');f.append(note);
    return draftImpact(f,ctx,()=>({kind,expected_revision:revision,payload:{workspace_id:'w1',reason:note.value}}),false);
  });
  other.form=box.querySelector('form');other.note=other.form.querySelector('textarea');const save=buttonText(other.form,'Save');
  other.press=async()=>{submit(other.form);await until(()=>other.closed||!save.hasAttribute('aria-busy'));await settle();};
  return other;
};
let other=opened==='before it'?open(4):null;
if(how==='no answer'){await unanswered('First');assert.ok(api.ownUnconfirmedNow('w1'));}
else{
  silent=false;first=()=>{store();rota.revision++;return refusal(500,'INTERNAL_ERROR');};
  change(reason,'First');await press();assert.ok(!closed);
}
assert.equal(stored.length,1);assert.equal(rota.revision,5);
if(opened==='after it')other=open(4);
api.clearUnconfirmedSave('w1');assert.ok(!api.ownUnconfirmedNow('w1'));
if(opened==='after the rota was read again'){
  // It shows that save already. Somebody else then moves the rota on: the ordinary retry.
  other=open(5);rota.revision=6;change(other.note,'Second');await other.press();
  if(shownFirst){assert.doesNotMatch(other.form.textContent,warned);await other.press();}
  assert.ok(other.closed);assert.deepEqual(stored.map(q=>[q.expected_revision,q.payload.reason]),[[4,'First'],[6,'Second']]);
}else{
  change(other.note,'Second');await other.press();
  assert.ok(!other.closed);assert.equal(stored.length,1,'saved a second time by itself');assert.match(other.form.textContent,warned);
  await tick(900);await settle();assert.equal(stored.length,1);
  await other.press();assert.ok(other.closed);
  assert.deepEqual(stored.map(q=>[q.expected_revision,q.payload.reason]),[[4,'First'],[5,'Second']]);
}
""")


def test_an_unknown_save_in_one_rota_says_nothing_about_another(client_modules):
    run(client_modules, "const kind='draft.swap';" + UNANSWERED + r"""
const swap=(workspace_id,revision)=>api.command('draft.swap',{workspace_id,reason:'Elsewhere'},undefined,revision);
silent=false;first=()=>refusal(500,'INTERNAL_ERROR');await assert.rejects(swap('w2',9));
assert.ok(api.mayLackOwnSave('w2',9));assert.ok(api.mayLackOwnSave('w2',4));assert.ok(!api.mayLackOwnSave('w2',10));
assert.ok(!api.mayLackOwnSave('w1',4));
""")


@pytest.mark.parametrize('kind', DIALOG_KINDS)
@pytest.mark.parametrize('sent', [False, True])
def test_a_save_that_still_waited_as_the_session_was_renewed_is_said_not_sent(client_modules, kind, sent):
    """It waits behind another change of the same rota. `sent`: that one ended first, so this one was on its way."""
    run(client_modules, f"const kind='{kind}',sent={str(sent).lower()};" + REVIEW + r"""
found=()=>json(preview);rota.revision=4;const store=first,earlier=hold(),mine=hold();
first=async()=>{const reply=store();await earlier.promise;return reply;};
second=async()=>{const reply=store();await mine.promise;return reply;};
const quick=api.command('shift.action',{workspace_id:'w1',shift_ids:['s1'],action:'lock',reason:'Quick'},undefined,4).catch(e=>e);
await until(()=>writes.length===1);change(reason,'Waiting');submit(form);await settle();assert.equal(writes.length,1);
if(sent){earlier.send();await until(()=>writes.length===2);}
globalThis.document.cookie='';api.clearSessionState();earlier.send();mine.send();await quick;await done();await settle();
assert.ok(!closed);assert.equal(writes.length,sent?2:1,'what waited never left the page');
const notSent='Your sign-in was renewed before this change was sent, so nothing was saved. Save again to send it.';
if(sent)assert.match(alerts()[0],/^Couldn’t confirm whether it saved/);
else{assert.deepEqual(alerts(),[notSent]);assert.doesNotMatch(form.textContent,/confirm/);}
await tick(900);await settle();assert.equal(writes.length,sent?2:1,'nor is it sent by itself later');
""")


@pytest.mark.parametrize('kind', DIALOG_KINDS)
def test_a_repeat_that_was_never_sent_does_not_say_that_nothing_was_saved(client_modules, kind):
    """The first press may be stored: its answer never came. That the same change was not sent once more settles nothing."""
    run(client_modules, f"const kind='{kind}';" + UNANSWERED + r"""
await unanswered('First');const before=writes.length,earlier=hold();
second=async()=>{await earlier.promise;return refusal(409,'STALE_REVISION');};
const quick=api.command('shift.action',{workspace_id:'w1',shift_ids:['s1'],action:'lock',reason:'Quick'},undefined,4).catch(e=>e);
await until(()=>writes.length===before+1);submit(form);await settle();assert.equal(writes.length,before+1);
globalThis.document.cookie='';api.clearSessionState();earlier.send();await quick;await done();await settle();
assert.ok(!closed);assert.equal(writes.length,before+1,'what waited never left the page');
assert.match(alerts()[0],/^Couldn’t confirm whether it saved/);assert.doesNotMatch(form.textContent,/nothing was saved/i);
""")


@pytest.mark.parametrize('phase', ['preview', 'command'])
@pytest.mark.parametrize('scenario', ['add', 'edit', 'move'])
def test_the_session_form_and_move_hold_save_once_the_rota_is_no_longer_a_draft(client_modules, phase, scenario):
    """No other value makes it a draft again, so nothing more is sent from here, whatever is changed."""
    run(client_modules, f"const phase='{phase}',scenario='{scenario}';" + REFUSE + r"""
const {shiftForm}=await mod('forms.js');
const moving=scenario==='move',adding=scenario==='add',shift=shifts[0],ended='This rota is no longer a draft, so nothing was saved. Check the latest rota on Schedule.';
globalThis.fetch=async(path,opts)=>{
  if(path.startsWith('/api/people-picker?')||path.endsWith('/lead-context')||path.startsWith('/api/time'))return serve(path,opts);
  const q=JSON.parse(opts.body);
  if(path.endsWith('supervisor-options')){options.push(q);return json(answer(q,{eligible_ids:['s1','s2'],decisions:[decision('s1',true),decision('s2',true)]}));}
  const checking=path.endsWith('/preview');(checking?previews:writes).push(q);
  return checking&&phase==='command'?json(preview):refused('Private stage 73','WORKFLOW_STATE');
};
if(moving)moveAssignmentDialog(ctx,{workspace,shifts},'seat-p1','new');
else shiftForm(ctx,{workspace,shifts},adding?undefined:shift,{shift});
await settle();
const form=document.querySelector('form'),save=form.querySelectorAll('button').find(b=>b.getAttribute('type')==='submit');
if(moving){change(named(form,'Named supervisor'),'s1');change(form.querySelector('textarea'),'Keep this reason');await settle();}
if(phase==='preview')calculate(form);else submit(form);
await until(()=>form.textContent.includes(ended)&&!form.querySelector('[aria-busy]'));
assert.ok(save.disabled);assert.doesNotMatch(form.textContent,/Private|73/);
const sent=previews.length+writes.length;
if(moving)change(form.querySelector('textarea'),'Another reason');
else change(named(form,'Session end'),'2026-10-04T11:00');
await settle();await tick(900);submit(form);calculate(form);await settle();await tick(900);
assert.ok(save.disabled);assert.equal(previews.length+writes.length,sent);assert.ok(form.textContent.includes(ended));
if(moving)assert.equal(form.querySelector('textarea').value,'Another reason');
""")
