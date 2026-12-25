/** Archive, Restore and Delete draft: one action per rota state, offered only when the server's `allowed_actions`
 *  names it (never inferred here). Archive and Delete use the same-button confirm with a reason (optional for a draft);
 *  Archive's message offers Undo (api.ts UNDO: it restores); a baseline-backed Delete is a recoverable archive and offers
 *  Undo too, while a legacy no-baseline delete is permanent. The Archived rotas panel lists them with who, when and why,
 *  and the actions available while archived. */
import {formButton,el,button,icon,empty,plural,area,formDialog,formatDay,formatTime,note,disabledWhy,confirmAction,helpButton,notify,reportError,formatDate,dayRange,departmentDateTime,departmentTimeZone,departmentToday,toLocal,statusLabel,type IconName,PAGE_WHY} from './dom.js';
import {get,command,rotaMeta,ApiError,deleteWasRecoverable} from './api.js';
import {dockPanel} from './side_panel.js';
import type {Row} from './types.js';
import {lastIncludedDate} from './date_picker.js';

export type Lifecycle='workspace.delete_draft'|'workspace.archive'|'workspace.restore';
export interface LifecyclePresentation{
  readonly label:string;
  readonly glyph:IconName;
  readonly archives:boolean;
}

/** Whether `workspace.delete_draft` on `w` archives a restorable baseline-backed draft instead of erasing it.
 *  Matches server `planning.py` `has_baseline_clause` via detail `baseline` or list/command `has_baseline`. */
const isBaselineBacked=(w:Row)=>Boolean(w.baseline||w.has_baseline);

/** Single source for lifecycle labels and icons: baseline-backed drafts archive instead of permanently deleting,
 *  so only a legacy no-baseline draft is presented as "Delete draft". */
export function lifecyclePresentation(w:Row,kind:Lifecycle):LifecyclePresentation{
  if(kind==='workspace.restore')return {label:'Restore',glyph:'reset',archives:false};
  if(kind==='workspace.archive'||isBaselineBacked(w))return {label:'Archive',glyph:'inbox',archives:true};
  return {label:'Delete draft',glyph:'trash',archives:false};
}

/** The primary lifecycle action this person may take on this rota now, or null: Delete draft wins over Archive (an
 *  untouched draft has nothing to keep), and an archived rota restores first. */
export function lifecycleOf(w:Row):Lifecycle|null{
  const a:string[]=w.allowed_actions||[];
  if(w.archived_at)return a.includes('workspace.restore')?'workspace.restore':null;
  return a.includes('workspace.delete_draft')?'workspace.delete_draft':a.includes('workspace.archive')?'workspace.archive':null;
}

/** The lifecycle actions offered for `w`, read strictly from the server's `allowed_actions`: active rotas take one
 *  action (Delete draft over Archive); archived rotas offer Restore and, when allowed, permanent Delete draft. */
export function lifecycleActions(w:Row):Lifecycle[]{
  const a:string[]=w.allowed_actions||[];
  if(w.archived_at){
    const actions:Lifecycle[]=[];
    if(a.includes('workspace.restore'))actions.push('workspace.restore');
    if(a.includes('workspace.delete_draft'))actions.push('workspace.delete_draft');
    return actions;
  }
  const one=lifecycleOf(w);
  return one?[one]:[];
}

/** A published rota with days still to come: archived, it leaves staff without a rota and keeps those days. */
const keepsDays=(w:Row)=>w.status==='published'&&String(w.ends_on)>departmentToday();

/** The one line that says what changes; nothing for a plain draft. */
// A baseline-backed draft is archived, not erased (server: planning.py has_baseline_clause), so only a legacy delete is final.
const consequence=(w:Row,kind:Exclude<Lifecycle,'workspace.restore'>)=>!lifecyclePresentation(w,kind).archives?'This can’t be undone.'
  :keepsDays(w)?'Staff will stop seeing this rota. Its days after today are free for a new one.'
  :w.status==='published'?'Staff will stop seeing this rota.'
  :['submitted','approved'].includes(w.status)?'Its review is withdrawn.'
  :w.purpose==='integrated'?'It stops being this period’s rota.':'';

/** Archive or delete `w`: its reason (optional for a draft), then the armed second press. What archiving a published rota
 *  does is read first, so the dialog opens with it and its button says it. */
export function lifecycleDialog(w:Row,kind:Exclude<Lifecycle,'workspace.restore'>,done:()=>unknown){
  if(w.status!=='published')return confirmLifecycle(w,kind,done);
  void get<ArchiveEffect>(`/api/workspaces/${encodeURIComponent(w.id)}/archive-effect`).then(x=>confirmLifecycle(w,kind,done,x),reportError);
}
type ArchiveEffect={worked:number;coming:number;people:number;/** People on duty in it now. */on_duty:number;rotas:Row[];unread:number};
function confirmLifecycle(w:Row,kind:Exclude<Lifecycle,'workspace.restore'>,done:()=>unknown,effect?:ArchiveEffect){
  const presented=lifecyclePresentation(w,kind),label=effect?.coming?`Withdraw ${duties(effect.coming)}`:presented.label;
  const said=effect?archiveEffect(w,effect):null;
  confirmAction(`${presented.label} · ${w.name}`,consequence(w,kind),async reason=>{
    const r=await command(kind,{reason,...(said?{worked:said.worked()}:{})},w.id,w.revision);
    if(kind==='workspace.delete_draft'&&r==null){await done();return confirmDelete(w,done);}
    // The one message: notify claims the command's Undo (api.ts UNDO), so a recoverable archive offers it here.
    notify(kind==='workspace.archive'||deleteWasRecoverable(r)?`${w.name} archived.`:`${w.name} deleted.`);
    await done();
  // Owner, 8 Nov: Archive always arms, and a baseline-backed Delete is archive-like, so every Delete arms too (Undo follows).
  },label,said?.root,w.status==='draft',true);
}
const duties=(n:number)=>plural(n,'duty','duties');

/** What archiving a published rota does. Duties that have begun were worked and go on counting for their people, unless the
 *  coordinator says that nobody worked them; later ones are withdrawn and their people told (services/archive_effect.py). */
function archiveEffect(w:Row,x:ArchiveEffect){
  const name='worked-'+w.id,choice=(value:string,title:string,text:string,on:boolean)=>{
    const input=el('input',{type:'radio',name,value}) as HTMLInputElement;input.checked=on;
    return {input,row:el('label',{class:'sd-option'},input,el('span',{class:'sd-option-body'},el('strong',{},title),el('span',{},text)))};};
  const yes=choice('yes','These duties were worked',`${duties(x.worked)} until now go on counting for rest, hours and fairness.`,true);
  const no=choice('no','This rota was not worked','A test, for example. None of its duties counts for anybody.',false);
  const lost=el('div',{'aria-live':'polite'});
  // The rotas that read it are named where something stops counting.
  const draw=()=>{lost.replaceChildren(...(x.coming||no.input.checked)&&x.rotas.length?[el('p',{},'No longer counted in:'),
    el('ul',{'aria-label':'Rotas that stop counting its duties'},...x.rotas.map(r=>el('li',{},`${r.name} · ${statusLabel(r.status)}`))),
    ...(x.unread?[el('p',{},`${plural(x.unread,'later rota')} not checked.`)]:[])]:[]);};
  for(const c of [yes,no])c.input.addEventListener('change',draw);
  draw();
  const root=el('div',{class:'span-2'},
    x.coming?el('div',{class:'notice warning',role:'note'},el('strong',{},`${duties(x.coming)} still to come ${x.coming===1?'leaves':'leave'} the schedule. ${plural(x.people,'person is','people are')} told.`)):null,
    x.on_duty?el('div',{class:'notice warning',role:'note'},el('strong',{},`${plural(x.on_duty,'person is','people are')} on duty now. They disappear from the schedule and from who is on; tell them yourself.`)):null,
    x.worked?el('fieldset',{class:'form-section'},el('legend',{},'Until now'),yes.row,no.row):null,
    lost);
  return {root,worked:()=>!no.input.checked};
}

/** Home's question about rotas archived before anybody was asked: one press each. Until then they count as worked. */
export function askWorked(rows:readonly Row[],done:()=>unknown){
  const list=el('ul',{class:'dock-list','aria-label':'Archived rotas to answer'});
  const {dialog}=formDialog('Were these rotas worked?','They were archived earlier. Their duties count for rest, hours and fairness until you say that nobody worked them.',form=>{
    list.append(...rows.map(r=>{
      const li=el('li',{class:'rc-issue'},el('span',{class:'issue-text'},el('strong',{},r.name),el('small',{},dayRange(r.starts_on,lastIncludedDate(r.ends_on)))));
      const answer=(worked:boolean,words:string)=>button(words,async()=>{
        await command('workspace.worked',{worked,reason:worked?'Answered on Home: worked':'Answered on Home: not worked'},r.workspace_id,r.revision);
        li.remove();if(!list.children.length)dialog.remove();await done();
      },'secondary small',{'aria-label':`${words}: ${r.name}`});
      li.append(answer(true,'Worked'),answer(false,'Not worked'));return li;}));
    form.append(list);
    return async()=>{/* each row saves itself */};
  },'Close');
}

/** A Delete with no reply claims neither outcome: the rota read again says which (gone, archived), else Retry. */
async function confirmDelete(w:Row,done:()=>unknown){
  const now=await rotaMeta(w.id).then(x=>x.workspace,e=>e instanceof ApiError&&e.status===404?null:undefined);
  if(now===null)notify(`${w.name} deleted.`);
  else if(now?.archived_at)notify(`${w.name} archived.`);
  else{
    const {archives}=lifecyclePresentation(now||w,'workspace.delete_draft');
    notify(archives?'Couldn’t confirm the archive':'Couldn’t confirm the delete','warning',{label:'Retry',run:()=>now?lifecycleDialog(now,'workspace.delete_draft',done):confirmDelete(w,done)});
  }
}

type Conflict={key:string;kind:'solve'|'reason'|'over'|'advice';what:string;person?:string|null;
  duties:{outside?:boolean;name?:string;start?:string;end?:string;workspace_id?:string;rota?:string;restored?:boolean}[]};
/** `alone`: this person's reason is enough; anybody else needs a second person, through the draft. */
type RestoreEffect={unchanged:boolean;alone:boolean;conflicts:Conflict[];/** Advisory: shown, asks nothing. */advice:Conflict[];drafts:Row[];/** A newer rota has its days from here on. */taken?:{name:string;from:string}|null;publication_id?:string;starts_on?:string;ends_on?:string};
/** Restore: at once when nothing comes into conflict. A published rota is in force again the moment it is restored, so
 *  what changed meanwhile is shown first (services/restore_check.py): solved, or given a reason, before the press. */
export async function restoreRota(w:Row,done:(w:Row)=>unknown){
  const send=async(acknowledgements:{cause_id:string;reason:string}[]=[])=>{
    const r=await command<{workspace:Row}>('workspace.restore',{reason:'Restored',acknowledgements},w.id,w.revision);
    notify(`${w.name} restored.`);
    await done(r.workspace);
  };
  if((w.archive_state?.status||w.status)!=='published')return send();
  const effect=await get<RestoreEffect>(`/api/workspaces/${encodeURIComponent(w.id)}/restore-effect`);
  if(!effect.conflicts.length&&!effect.advice.length&&!effect.taken)return send();
  restoreDialog(w,effect,send,done);
}
function restoreDialog(w:Row,effect:RestoreEffect,send:(reasons:{cause_id:string;reason:string}[])=>Promise<void>,done:(w:Row)=>unknown){
  const of=(kind:Conflict['kind'])=>effect.conflicts.filter(c=>c.kind===kind),solve=of('solve'),ask=of('reason'),over=of('over'),second=!!ask.length&&!effect.alone,first=!!solve.length||second;
  const duty=(d:Conflict['duties'][number])=>d.outside?'another commitment'
    :`${d.name}, ${formatDay(d.start!)} ${formatTime(d.start!,departmentTimeZone())}–${formatTime(d.end!,departmentTimeZone())} · ${d.restored?'this rota':d.rota}`;
  const row=(c:Conflict,...more:HTMLElement[])=>el('li',{class:'rc-issue'},icon(c.kind==='solve'?'alert':'clock'),
    el('span',{class:'issue-text'},el('strong',{},[c.person,c.what].filter(Boolean).join(' · ')),...c.duties.map(d=>el('small',{},duty(d))),...more));
  const part=(title:string,rows:HTMLElement[])=>rows.length?[el('section',{class:'span-2','aria-label':title},el('h3',{},title),el('ul',{class:'rc-issues'},...rows))]:[];
  const reasons=new Map<string,HTMLTextAreaElement>();
  const {dialog}=formDialog(`Restore · ${w.name}`,solve.length?'It would be in force again at once. Solve this first.':second?'It would be in force again at once. A second person has to approve this first.':`It is in force again at once.${String(effect.ends_on)>departmentToday()?' Whoever was told of the withdrawal is told.':''}`,form=>{
    // A published rota keeps the limits it was published with; only safety rules reach it later (restore_check.own_findings).
    form.append(note('Checked with today’s people, leave and safety rules. Other limits stay as published.','info'));
    // What comes back is said with its dates: a publication that was shortened never grows again.
    if(effect.taken)form.append(note(`Only ${dayRange(effect.starts_on!,lastIncludedDate(effect.ends_on!))} comes back. “${effect.taken.name}” has the days from ${formatDate(effect.taken.from)}.`,'info'));
    form.append(...part('Must be solved first',solve.map(c=>row(c,...later(c)))),
      ...part(second?'Needs a second person':'Needs a reason',ask.map(c=>{if(second)return row(c);const f=area('Reason','',2);f.input.required=!solve.length;f.input.minLength=3;f.input.maxLength=500;reasons.set(c.key,f.input);return row(c,f.wrap);})),
      ...part('Good to know',effect.advice.map(c=>row(c))),...part('Already over',over.map(c=>row(c))));
    if(effect.drafts.length)form.append(note(`Will be checked again: ${effect.drafts.map(d=>d.name).join(', ')}.`,'info'));
    // The way out that is always there: this rota as a draft, solved and reviewed like any other, then published in its place.
    if(first)form.append(el('div',{class:'span-2 actions'},button('Change this rota first',async()=>{
      const draft=await changeFirst({name:String(w.name),publication_id:effect.publication_id!,starts_on:effect.starts_on!,ends_on:effect.ends_on!});
      dialog.remove();await done(draft);
    },'secondary'),el('small',{},second&&!solve.length?'A second person approves it before it is in force.':'It is checked and approved before it is in force.'),
      helpButton('What happens when I change this rota first?','You get a draft with its sessions and people. Staff see nothing until it is checked, approved and published.')));
    return ()=>send([...reasons].map(([cause_id,f])=>({cause_id,reason:f.value.trim()})));
  },'Restore');
  const submit=dialog.querySelector<HTMLButtonElement>('button[type=submit]');
  if(submit&&first)disabledWhy(submit,solve.length?'Solve the conflicts above first.':'A second person has to approve this. Change this rota first.');
}
/** An archived rota as a draft: its sessions and people, checked, approved and published like any other, then in its place. */
async function changeFirst(r:{name:string;publication_id:string;starts_on:string;ends_on:string}):Promise<Row>{
  const made=await command<{workspace:Row}>('workspace.create',{name:r.name,starts_on:r.starts_on,ends_on:r.ends_on,replaces_publication_id:r.publication_id});
  notify(`${r.name} is a draft now. Published, it comes back in place of the archived one.`);
  return made.workspace;
}
/** The other rota of a conflict, where it can be solved too. */
const later=(c:Conflict):HTMLElement[]=>{
  const other=c.duties.find(d=>d.workspace_id&&!d.restored);
  return other?[el('small',{},'Solve it in ',el('a',{href:`#schedule/day/${toLocal(other.start!,departmentTimeZone()).slice(0,10)}?edit=none`},other.rota),' or change this rota first.')]
    :[el('small',{},'Solve it by changing this rota first.')];
};

/** Archived published rotas that keep days of a rota being planned (GET /api/schedule/overlaps `archived`): each with the
 *  days that were worked, the first free day and the way to correct the worked ones, or whom to ask (the server says who may). */
export function archivedHolds(rows:readonly Row[],restored:(w:Row)=>unknown):HTMLElement{
  const why='People worked these days, so they stay with the archived rota. To correct them, change that rota first: you get a draft with its sessions and people, and a second person approves it.';
  return el('div',{class:'span-2',role:'group','aria-label':'Archived rota on these days'},...rows.map(r=>el('div',{class:'rc-issue'},icon('inbox'),
    el('span',{class:'issue-text'},el('strong',{},`${r.name} · Archived`),
      el('small',{},`Keeps ${dayRange(r.overlap.starts_on,lastIncludedDate(r.overlap.ends_on))}${r.free_from?` · A new rota can start on ${formatDate(r.free_from)}`:''}${r.can_restore?'':` · Ask a ${r.ask} to ${r.free_from?'change':'restore'} it`}`)),
    helpButton(`Why ${r.name} keeps these days`,why),
    ...(r.can_restore?[r.free_from?changeHeld(r):null,restoreHeld(r,restored)]:[]))));
}
/** What publishing takes from archived rotas for good (GET /api/schedule/overlaps `takes`), for the Publish dialog. */
export const archivedTaken=(rows:readonly Row[])=>rows.map(r=>note(`${r.left?`After this, “${r.name}” can only be restored for ${dayRange(r.left.starts_on,lastIncludedDate(r.left.ends_on))}.`
  :`After this, “${r.name}” cannot be restored.`} It stays readable in Published versions.`,'info'));
/** Opens the archived rota as a draft, from wherever its days are in the way. */
const changeHeld=(r:Row)=>button('Change this rota first',async()=>{
  const open=document.activeElement?.closest('dialog'),draft=await changeFirst({name:r.name,publication_id:r.id,...r.change});
  open?.remove();location.hash=`planner/${draft.id}`;
},'secondary small',{'aria-label':`Change ${r.name} first`});
const restoreHeld=(r:Row,restored:(w:Row)=>unknown)=>button('Restore',()=>restoreRota({id:r.workspace_id,revision:r.revision,name:r.name,status:'published'},restored).catch(reportError),
  'secondary small',{'aria-label':`Restore ${r.name}`});
/** The first archived rota this person may restore of those a refusal names (the server's ARCHIVED_ROTA_KEEPS_DAYS). */
const refusedBy=(error:unknown):Row|undefined=>error instanceof ApiError&&error.code==='ARCHIVED_ROTA_KEEPS_DAYS'
  ?((error.details as {archived?:Row[]}|undefined)?.archived||[]).find(r=>r.can_restore):undefined;
/** The same way out beside a form's refusal that arrives only on the press (the rota was archived meanwhile). */
export function restoreRefused(error:unknown,restored:(w:Row)=>unknown):HTMLButtonElement|undefined{
  const r=refusedBy(error);return r&&restoreHeld(r,restored);
}
/** The same for a press outside a form: the refusal as a message with Restore. False: another error, or nothing to restore. */
export function saidWithRestore(error:unknown):boolean{
  const r=refusedBy(error);if(!r)return false;
  notify((error as Error).message,'error',{label:'Restore',run:()=>restoreRota({id:r.workspace_id,revision:r.revision,name:r.name,status:'published'},()=>undefined).catch(reportError)},error);
  return true;
}

/** The rota's lifecycle entries for a menu (Rota tools, Schedule tools), driven only by `allowed_actions`.
 *  `named`: several rotas in one menu say which. `omit`: actions already shown beside the menu. */
export function lifecycleItems(
  w:Row,
  item:(label:string,glyph:IconName,run:()=>unknown)=>HTMLElement,
  done:()=>unknown,
  named=false,
  omit:readonly Lifecycle[]=[],
):HTMLElement[]{
  return lifecycleActions(w).filter(kind=>!omit.includes(kind)).map(kind=>{
    const {label,glyph}=lifecyclePresentation(w,kind);
    const node=item(named?`${label} ${w.name}…`:label+'…',glyph,()=>kind==='workspace.restore'?restoreRota(w,done).catch(reportError):lifecycleDialog(w,kind,done));
    if(kind!=='workspace.restore')node.classList.add('danger');
    return node;
  });
}

/** The rota's single lifecycle entry for a menu (Rota tools, Schedule tools), or null when the server offers none.
 *  `named`: several rotas in one menu say which. */
export function lifecycleItem(w:Row,item:(label:string,glyph:IconName,run:()=>unknown)=>HTMLElement,done:()=>unknown,named=false):HTMLElement|null{
  return lifecycleItems(w,item,done,named)[0]||null;
}

/** Who archived this rota, when and why: one wording for the Archived rotas list and an opened archived rota. */
export function archivedLine(w:Row,me:string){
  // The server leaves the name out when this person may not see it: then only "Archived".
  const by=w.archived_by===me?'Archived by you':w.archived_by_name?`Archived by ${w.archived_by_name}`:'Archived';
  return [`${by} ${departmentDateTime(w.archived_at)}`,w.archive_state?.worked===false?'Not worked':'',w.archive_reason].filter(Boolean).join(' · ');
}

/** Archived rotas: a docked list, newest first, 100 a page. */
export async function archivedRotas(me:string,restored:(w:Row)=>unknown,offset=0):Promise<void>{
  const page=await get<{workspaces:Row[];total:number;has_more:boolean}>(`/api/workspaces?limit=100&offset=${offset}&archived_only=true`),list=page.workspaces;
  dockPanel({key:'archived-rotas',title:'Archived rotas',build:({body,close})=>{
    if(!list.length){body.append(empty('No archived rotas','Archived rotas appear here, ready to restore.',null,'history'));return;}
    body.append(el('ul',{class:'dock-list','aria-label':'Archived rotas'},...list.map(w=>{
      const was=w.archive_state?.status,actions=lifecycleActions(w);
      const restoreLabel=lifecyclePresentation(w,'workspace.restore').label;
      const deleteLabel=lifecyclePresentation(w,'workspace.delete_draft').label;
      const restore=actions.includes('workspace.restore')?button(restoreLabel,()=>restoreRota(w,x=>{const shown=restored(x);close();return shown;}).catch(reportError),'secondary small',{'aria-label':`${restoreLabel} ${w.name}`}):null;
      // Said at Archive or on Home, and changed here: whether the duties of a published rota were worked.
      const worked=was==='published'&&actions.includes('workspace.restore')?formButton(w.archive_state?.worked===false?'It was worked…':'It was not worked…',()=>{
        const now=w.archive_state?.worked===false;
        confirmAction(`${now?'This rota was worked':'This rota was not worked'} · ${w.name}`,now?'Its duties until the day it was archived count again for rest, hours and fairness.':'None of its duties counts for anybody.',async reason=>{
          await command('workspace.worked',{worked:now,reason},w.id,w.revision);
          await archivedRotas(me,restored,offset);
        },now?'It was worked':'Take all duties out');},'secondary small',{'aria-label':`${w.archive_state?.worked===false?'It was worked':'It was not worked'}: ${w.name}`}):null;
      const remove=actions.includes('workspace.delete_draft')?formButton(`${deleteLabel}…`,()=>lifecycleDialog(w,'workspace.delete_draft',()=>archivedRotas(me,restored,list.length===1&&offset>0?Math.max(0,offset-100):offset)),'danger small',{'aria-label':`${deleteLabel} ${w.name}`}):null;
      const clear=w.allowed_actions?.includes('workspace.context')?formButton('Clear earlier draft link…',()=>{
        confirmAction(`Clear earlier draft link · ${w.name}`,'This rota stays archived.',async reason=>{
          await command('workspace.context',{context_draft_id:null,reason},w.id,w.revision);
          notify('Earlier draft link cleared.');
          await archivedRotas(me,restored,offset);
        },'Clear earlier draft link',undefined,true,true);
      },'secondary small',{'aria-label':`Clear earlier draft link for ${w.name}`}):null;
      const controls=[clear,worked,restore,remove].filter((b):b is HTMLButtonElement=>b!==null);
      return el('li',{class:'discarded-row'},
        el('span',{class:'archived-text'},el('strong',{},w.name),
          el('small',{class:'muted'},[`${formatDate(w.starts_on)} – ${formatDate(lastIncludedDate(w.ends_on))}`,was?statusLabel(was):''].filter(Boolean).join(' · ')),
          el('small',{class:'muted'},archivedLine(w,me))),
        controls.length>1?el('div',{class:'actions'},...controls):controls[0]||null);})));
    if(page.has_more||offset>0)body.append(el('div',{class:'actions'},el('span',{},`${page.total} archived rotas · page ${offset/100+1}`),
      button('Previous archived rotas',()=>{close();return archivedRotas(me,restored,Math.max(0,offset-100));},'secondary small',{disabled:offset===0,why:PAGE_WHY.first}),
      button('Next archived rotas',()=>{close();return archivedRotas(me,restored,offset+100);},'secondary small',{disabled:!page.has_more,why:PAGE_WHY.last})));
  }});
}
