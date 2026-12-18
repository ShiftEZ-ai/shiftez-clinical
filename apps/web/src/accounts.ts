/** Sign-in accounts: the public invitation / password-reset page, changing your own password, and the admin's
 *  invitation, one-time link and session-limit dialogs (Access & roles). Passwords only ever go to the API. */
import {signedOutCard,collator,el,field,area,check,multi,button,note,formDialog,showDialog,notify,formatDate,sectionHead,withIcon,type Choice,CAPABILITY,roleForCapability,armed,badge,bidi,plural,type Tone,download as save,syncProblem,validationSummary} from './dom.js';
import {documentTitle} from './brand.js';
import {request,command,ApiError} from './api.js';
import {dataTable} from './table_view.js';
import {dockPanel} from './side_panel.js';
import {personName,nameText} from './person_label.js';
import {csvText} from './schedule_export.js';
import {ACCOUNT_ONBOARDING_LIMITS,type AccountOnboarding,type AccountOnboardingApply} from './generated.js';
import {accountSetUp} from './account_memory.js';
import type {Row} from './types.js';
import {peoplePickerScope} from './people_picker.js';

const SHORT_PASSWORD='Too short: use at least 12 characters';
const PASSWORD_HINT='At least 12 characters. A few unrelated words make a strong password.';

/** A rough, local guide to how guessable a password is (the server enforces the actual rules). */
export function strength(password:string):{label:string;tone:string}{
  const classes=[/[a-z]/,/[A-Z]/,/[0-9]/,/[^A-Za-z0-9]/].filter(r=>r.test(password)).length;
  const score=(password.length>=12?1:0)+(password.length>=16?1:0)+(password.length>=20?1:0)+(classes>=3?1:0)+(new Set(password).size>=8?1:0);
  return password.length<12?{label:SHORT_PASSWORD,tone:'error'}:score<=2?{label:'Fair: a longer phrase is harder to guess',tone:'warning'}:{label:'Strong',tone:'success'};
}

/** New password + confirmation: a short or disallowed password uses the shared field-error under the field (and its
 *  aria-describedby / validation summary) while the standing hint gives way; `problems()` is what still blocks saving. */
function newPassword(username:string,email=''){
  const first=field('New password','password','',{required:true,minLength:12,maxLength:256,autocomplete:'new-password'});
  const second=field('Repeat new password','password','',{required:true,autocomplete:'new-password'});
  const err=el('small',{class:'field-error',id:`${first.input.id}-error`,'data-auto':'','aria-live':'polite'});
  err.hidden=true;
  const hint=el('small',{class:'hint',id:`${first.input.id}-hint`,'aria-live':'polite'},PASSWORD_HINT);
  first.wrap.append(err,hint);
  const describeFirst=(id:string)=>{
    const rest=(first.input.getAttribute('aria-describedby')||'').split(/\s+/).filter(x=>x&&x!==err.id&&x!==hint.id);
    first.input.setAttribute('aria-describedby',[id,...rest].join(' '));};
  describeFirst(hint.id);
  const firstProblem=()=>{const p=first.input.value,low=p.toLowerCase();
    if(!p)return '';
    if(p.length<12)return SHORT_PASSWORD;
    if([username,email,email.split('@')[0]].filter(Boolean).some(x=>x.toLowerCase()===low))return 'Do not use your sign-in name or email address as the password.';
    return '';};
  const problems=()=>{const p=first.input.value;
    if(p.length<12)return SHORT_PASSWORD;
    const own=firstProblem();if(own)return own;
    if(p!==second.input.value)return 'The two passwords differ.';
    return '';};
  const syncSecond=()=>{
    second.input.setCustomValidity(second.input.value&&second.input.value!==first.input.value?'The two passwords differ.':'');
    syncProblem(second.input);};
  const syncFirst=()=>{
    const problem=firstProblem();
    first.input.setCustomValidity(problem);
    if(problem){
      if(err.textContent!==problem)err.textContent=problem;
      err.hidden=false;hint.hidden=true;
      first.input.setAttribute('aria-invalid','true');
      describeFirst(err.id);
    }else{
      const s=first.input.value?strength(first.input.value):null;
      const label=s?s.label:PASSWORD_HINT;
      err.hidden=true;err.textContent='';
      hint.hidden=false;
      if(hint.textContent!==label)hint.textContent=label;
      hint.className=s?`hint ${s.tone}`:'hint';
      first.input.removeAttribute('aria-invalid');
      describeFirst(hint.id);
    }
    syncSecond();};
  first.input.addEventListener('input',syncFirst);first.input.addEventListener('change',syncFirst);
  second.input.addEventListener('input',syncSecond);second.input.addEventListener('change',syncSecond);
  first.input.addEventListener('invalid',()=>{hint.hidden=true;describeFirst(err.id);});
  return {first,second,problems};
}

/** The page behind /invite/<token> and /reset/<token>: no session needed; the link itself is the credential. */
export async function accountLinkPage(root:Element,token:string,deployment?:string|null){
  documentTitle('Account link');
  const box=signedOutCard(deployment);
  root.replaceChildren(el('main',{id:'main',class:'login-layout'},el('section',{class:'login-form-wrap'},box)));
  const toSignIn=el('a',{class:'button secondary',href:'/'},'Go to sign-in');
  let info:{purpose:string;display_name:string;username:string;expires_at:string};
  try{info=await request(`/api/account-links/${encodeURIComponent(token)}`);}
  catch(e){box.append(el('h1',{},'This link cannot be used'),note((e as Error).message,'error',e),toSignIn);return;}
  const invite=info.purpose==='invite';
  documentTitle(invite?'Set up account':'Choose a new password');
  box.append(el('h1',{},invite?`Welcome, ${info.display_name}`:'Choose a new password'),
    el('p',{},invite?'Set a password to finish setting up your account.':`For ${info.display_name}.`),
    el('p',{class:'muted'},'Your sign-in name is ',el('strong',{},info.username),`. This link works once and expires ${formatDate(info.expires_at)}.`));
  const form=el('form',{novalidate:true}),error=el('div',{id:'login-error','aria-live':'assertive'}),submit=el('button',{type:'submit',class:'button primary'},invite?'Set password':'Save new password');
  // A hidden username lets password managers store the new password under the right name.
  const user=el('input',{type:'text',name:'username',autocomplete:'username',value:info.username,hidden:true,readonly:true});
  const pw=newPassword(info.username);
  form.append(user,pw.first.wrap,pw.second.wrap,error,submit);box.append(form);
  form.addEventListener('input',()=>error.replaceChildren());
  form.addEventListener('change',()=>error.replaceChildren());
  form.addEventListener('submit',async e=>{e.preventDefault();error.replaceChildren();
    if(!form.reportValidity()){const summary=validationSummary(form);if(summary)error.replaceChildren(note(summary,'error'));return;}
    const problem=pw.problems();if(problem){error.append(note(problem,'error'));return;}
    submit.disabled=true;submit.textContent='Saving…';
    try{const result=await request<{sign_in:string}>(`/api/account-links/${encodeURIComponent(token)}`,{method:'POST',body:JSON.stringify({password:pw.first.input.value})});
      accountSetUp(info.display_name,info.username);  // sign-in offers this account, not the one used here before (maintenance)
      form.replaceWith(note(invite?'Your password is set. Taking you to sign-in…':'Your password is changed and your other sessions were signed out. Taking you to sign-in…','success'));
      window.setTimeout(()=>location.replace(result.sign_in||'/'),1200);}
    catch(err){error.append(note((err as Error).message,'error',err));submit.disabled=false;submit.textContent=invite?'Set password':'Save new password';}});
  pw.first.input.focus();
}

export function changePasswordDialog(username:string){
  formDialog('Change password','Your other sessions are signed out. This session stays signed in.',form=>{
    const current=field('Current password','password','',{required:true,autocomplete:'current-password'});
    const user=el('input',{type:'text',name:'username',autocomplete:'username',value:username,hidden:true,readonly:true});
    const pw=newPassword(username);form.append(user,current.wrap,pw.first.wrap,pw.second.wrap);
    return async()=>{const problem=pw.problems();if(problem)throw new Error(problem);
      const r=await request<{sessions_ended:number}>('/api/account/password',{method:'POST',body:JSON.stringify({current_password:current.input.value,new_password:pw.first.input.value})});
      notify('Password changed.'+(r.sessions_ended?` ${r.sessions_ended} other session${r.sessions_ended===1?' was':'s were'} signed out.`:''));};
  },'Change password');
}

/** Show a one-time link once, ready to copy. The app never shows it again (only its expiry). */
export function linkDialog(title:string,who:string,result:{one_time_link?:string;link?:{expires_at:string}}){
  const link=result.one_time_link;
  showDialog(title,link?`Send this link to ${who} yourself (for example by work email or in person). It works once and expires ${formatDate(result.link?.expires_at||'')}. Anyone with the link can set the password, so do not post it in shared channels.`:'The link was created, but this repeated request cannot show it again. Use Resend to create a new one.',(body,close)=>{
    if(!link)return;
    const input=el('input',{type:'text',readonly:true,value:link,'aria-label':'One-time link',class:'mono'});
    const copy=button('Copy link',async()=>{try{await navigator.clipboard.writeText(link);notify('Link copied.');}catch{input.select();notify('Press Ctrl+C to copy the selected link.','info');}},'primary');
    // The link is the credential: never in a feedback screenshot.
    body.append(el('div',{class:'field span-2','data-private':''},input),el('div',{class:'form-footer'},button('Done',close,'secondary'),copy));
    input.addEventListener('focus',()=>input.select());
  });
}

/** Role-accurate empty state for Access & approvals › People & roles: admins get the real primary action
 *  ("Invite person" when invitations are on, else "Add institutional sign-in"); read-only viewers see no action. */
export function accessPeopleEmptyState(opts:{admin:boolean;accountsEnabled:boolean}):{title:string;description:string;actionLabel:'Invite person'|'Add institutional sign-in'|null}{
  if(opts.admin&&opts.accountsEnabled)
    return {title:'No people can sign in yet',description:'Invite someone to give them a sign-in and access roles.',actionLabel:'Invite person'};
  if(opts.admin)
    return {title:'No people can sign in yet',description:'Add an institutional sign-in to give someone access and roles.',actionLabel:'Add institutional sign-in'};
  return {title:'No people can sign in yet',description:'People appear here once an administrator invites them or adds an institutional sign-in.',actionLabel:null};
}

/** `roles`: every role, those this person may not give disabled with why (role_grants.ts, maintenance). The invitation
 *  grants roles, so it takes a reason like every other grant (maintenance): the access history records it. */
export function inviteDialog(choices:Choice[],refresh:()=>Promise<void>,roles:Choice[]){
  formDialog('Invite a person','They get a sign-in to this app. You give them a one-time link; they choose their own password. You never see or set it.',form=>{
    const name=field('Name shown in the app','text','',{required:true,maxLength:160});
    const email=field('Email','email','',{required:true,maxLength:254,autocomplete:'off'});
    const username=field('Sign-in name','text','',{required:true,pattern:'[a-z0-9][a-z0-9._\\-]{1,62}',title:'2–63 lowercase letters, digits, dot, dash or underscore',autocomplete:'off'});
    username.wrap.append(el('small',{class:'hint'},'What they type to sign in. Lowercase letters, digits, “.”, “-” or “_”.'));
    let edited=false;username.input.addEventListener('input',()=>{edited=true;});
    email.input.addEventListener('input',()=>{if(!edited)username.input.value=usernameFrom(email.input.value);});
    const people=peoplePickerScope(undefined,()=>choices);
    const person=people.picker('Their staff profile',{required:false,emptyLabel:'None (not on rotas)'});
    void people.load();
    const picked=multi('Access roles',roles,[roleForCapability(CAPABILITY.STAFF)]),reason=area('Reason');reason.input.required=true;
    const test=check('Test account');
    form.append(name.wrap,email.wrap,username.wrap,person.wrap,people.status,picked.wrap,test.wrap,reason.wrap);
    return async()=>{
      const result=await command('account.invite',{display_name:name.input.value,email:email.input.value.trim(),username:username.input.value,person_id:person.input.value||null,roles:picked.values(),is_test:test.input.checked,reason:reason.input.value.trim()});
      await refresh();linkDialog('Invitation link',name.input.value,result);
    };
  },'Create invitation');
}

/** A sign-in name from an email's local part, within the Username contract; '' when too little is left. */
export const usernameFrom=(email:string)=>{
  const name=email.split('@')[0].toLowerCase().replace(/[^a-z0-9._-]/g,'').replace(/^[._-]+/,'').slice(0,63);
  return name.length>=2?name:'';};

type Invitation={person_id:string;person_label:string;one_time_link:string};
const signInSuffix=(username:string|undefined)=>username?` (${username})`:'';

/** Keep the sign-in name with the person's text so a spreadsheet preserves numeric sign-in names. */
export const invitationsCsv=(rows:Invitation[],signInNames:ReadonlyMap<string,string>)=>
  '\uFEFF'+csvText([['Person','One-time link'],...rows.map(r=>[r.person_label+signInSuffix(signInNames.get(r.person_id)),r.one_time_link])]);

const WAVE=Math.min(ACCOUNT_ONBOARDING_LIMITS.rows,ACCOUNT_ONBOARDING_LIMITS.wave);
const RESULT:Record<string,[string,Tone]>={ready:['Gets an account','info'],already_linked:['Already has an account','neutral'],
  created:['Account created','ok'],conflict:['Conflict','err'],stopped:['Not created','warn']};
const CONFLICT:Record<string,string>={PERSON_NOT_IN_DEPARTMENT:'Not in this department',
  DUPLICATE_SELECTION:'Same sign-in name or email as another selected person',PERSON_IDENTITY_CONFLICT:'Already has a different sign-in',
  SIGN_IN_TAKEN:'Sign-in name or email already in use',INVITATION_RECEIPT_STALE:'Invitation not confirmed'};
const COUNTED:Record<keyof Counts,string>={ready:'to create',already_linked:'already set up',created:'created',conflict:'with a conflict',stopped:'not created'};
type Ledger=Record<string,{status:string;code?:string}>;
type Counts={ready:number;already_linked:number;created:number;conflict:number;stopped:number};
type Preview={expected_fingerprint:string;people:Record<string,string>;ledger:Ledger;counts:Counts};
type Applied={ledger:Ledger;counts:Counts;invitations:Invitation[]};
const post=<T>(path:string,body:AccountOnboarding|AccountOnboardingApply)=>request<T>(path,{method:'POST',body:JSON.stringify(body)});

/** Onboard staff (Access & roles): pick people without a sign-in, preview who gets an account, create them with a
 *  same-button confirm, and save their one-time links once as a file. The links are never drawn, stored or logged. */
export function onboardingPanel(people:Row[],linked:Set<string>,refresh:(quiet?:boolean)=>Promise<void>){
  const open=people.filter(p=>p.active!==false&&!linked.has(p.id));
  const email=(p:Row)=>String(p.work_email||'');
  let changed=false;
  dockPanel({key:'staff-onboarding',title:'Onboard staff',width:720,onClose:()=>{if(changed)void refresh(true);},build:({body,close})=>{
    const pick=()=>{const msg=el('div',{'aria-live':'polite'});
      body.replaceChildren(msg,dataTable<Row>({id:'staff-onboarding',noun:['person','people'],rows:open,rowId:p=>p.id,
        searchLabel:'Search people',searchPlaceholder:'Name or email',empty:['Everyone has an account',''],
        selectable:p=>!!usernameFrom(email(p)),rowLabel:p=>personName(p.id),
        columns:[{key:'person',label:'Person',text:p=>personName(p.id),cell:p=>nameText(p.id)},
          {key:'email',label:'Work email',text:email,facet:p=>usernameFrom(email(p))?'Has a work email':'No work email',
            cell:p=>email(p)||el('span',{class:'muted'},'No work email')}],
        bulk:()=>[{label:'Preview',icon:'eye',primary:true,run:(ids:string[])=>{
          if(ids.length>WAVE){msg.replaceChildren(note(`Select up to ${WAVE} people per batch.`,'error'));return;}
          const rows=open.filter(p=>ids.includes(p.id)).map(p=>({person_id:p.id,username:usernameFrom(email(p)),email:email(p)}));
          return review({rows,reason:'Staff onboarding'});}}]}).root);};
    // Who the batch reaches, in the server's words for each person.
    const outcome=(labels:Record<string,string>,ledger:Ledger,signInNames:ReadonlyMap<string,string>)=>dataTable<[string,{status:string;code?:string}]>({id:'staff-onboarding-result',
      noun:['person','people'],rows:Object.entries(ledger),rowId:([id])=>id,searchLabel:'Search people',searchPlaceholder:'Name or sign-in',
      columns:[{key:'person',label:'Person',text:([id])=>personName(id,labels[id])+signInSuffix(signInNames.get(id)),
          cell:([id])=>el('span',{},nameText(id,labels[id]),bidi(signInSuffix(signInNames.get(id))))},
        {key:'result',label:'Result',facet:([,r])=>(RESULT[r.status]||[r.status])[0],cell:([,r])=>el('div',{},badge(...(RESULT[r.status]||[r.status,'neutral'] as [string,Tone])),
          r.code?el('div',{class:'muted cell-note'},CONFLICT[r.code]||r.code.replaceAll('_',' ').toLowerCase()):'')}]}).root;
    const summary=(c:Counts)=>el('div',{class:'import-summary',role:'status'},...(Object.keys(COUNTED) as (keyof Counts)[]).filter(k=>c[k])
      .map(k=>el('span',{class:'import-stat'+(k==='conflict'?' error':'')},el('b',{},String(c[k])),' '+COUNTED[k])));
    const review=async(selection:AccountOnboarding,said:Node|string='')=>{
      const view=await post<Preview>('/api/account-onboarding/preview',selection),c=view.counts;
      const signInNames=new Map(selection.rows.filter(r=>Object.hasOwn(view.people,r.person_id)).map(r=>[r.person_id,r.username]));
      const create=c.ready&&!c.conflict?armed(button(`Create ${plural(c.ready,'account')}`,async()=>{
        const done=await post<Applied>('/api/account-onboarding/apply',{...selection,expected_fingerprint:view.expected_fingerprint})
          .catch((e:unknown)=>{if(e instanceof ApiError&&e.code==='STALE_PREVIEW')return null;throw e;});
        if(!done){await review(selection,note('Accounts or people changed since this preview, so nothing was created. Check it again.','warning'));return;}
        changed=true;
        // The links leave only as this file, once; nothing here keeps them.
        if(done.invitations.length)save(new Blob([invitationsCsv(done.invitations,signInNames)],{type:'text/csv'}),'staff-invitations.csv');
        const doneButton=button('Done',async()=>{
          changed=false;
          // Wait for Access, but leave a menu alone if the panel closes while the read is in flight.
          await refresh(true);
          if(body.isConnected)close();},'secondary');
        body.replaceChildren(el('div',{class:'import-head'},summary(done.counts),doneButton),
          done.invitations.length?note(`Links downloaded for ${plural(done.invitations.length,'person','people')}.`,'success'):'',
          outcome(view.people,done.ledger,signInNames));},'primary')):null;
      body.replaceChildren(el('div',{class:'import-head'},summary(c),el('div',{class:'actions'},button('Back',pick,'secondary'),...(create?[create]:[]))),said,
        c.conflict?note('Clear the people with a conflict, then preview again.','error'):'',outcome(view.people,view.ledger,signInNames));};
    pick();
  }});
}

/** Session limits for everyone in the department (Configuration › Department settings). */
export function sessionsPanel(department:Row,sessions:{idle_minutes:number;max_hours:number;idle_unlimited:boolean;max_unlimited:boolean;agent_idle_days:number;agent_max_days:number;agent_limits:{min:number;max:number};inherited:{idle_minutes:boolean;max_hours:boolean;agent_idle_days:boolean;agent_max_days:boolean};defaults:{idle_minutes:number;max_hours:number;agent_idle_days:number;agent_max_days:number};limits:{idle_minutes:{min:number;max:number};max_hours:{min:number;max:number}}},saved:(result:Row)=>Promise<void>){
  const hours=(n:number)=>`${n} hour${n===1?'':'s'}`,minutes=(n:number)=>n%60===0?hours(n/60):`${n} minute${n===1?'':'s'}`,days=(n:number)=>plural(n,'day');
  const agentIdleDefault=sessions.defaults.agent_idle_days,agentMaxDefault=sessions.defaults.agent_max_days;
  const agentIdleNow=sessions.agent_idle_days,agentMaxNow=sessions.agent_max_days;
  const agentLimits=sessions.agent_limits;
  const unlimitedWarning='Unlimited sessions increase the risk of access from an unattended device or a stolen session token. Sign out on shared devices; administrators can still revoke sessions.';
  const edit=button('Edit session settings',()=>formDialog('Session settings','Applies to everyone in the department from their next action. Shorter limits also shorten sessions that are open now.',form=>{
    const {idle_minutes:idleLimit,max_hours:maxLimit}=sessions.limits;
    const legacyIdle=sessions.inherited.idle_minutes&&sessions.idle_minutes<idleLimit.min;
    const idle=field('Sign out after inactivity (minutes)','number',sessions.idle_minutes,{required:true,min:legacyIdle?sessions.idle_minutes:idleLimit.min,max:idleLimit.max,step:1});
    const max=field('Longest session (hours)','number',sessions.max_hours,{required:true,min:maxLimit.min,max:maxLimit.max,step:1});
    idle.wrap.append(el('small',{class:'hint'},legacyIdle?`Inherited deployment setting: ${minutes(sessions.idle_minutes)}. Keep it unchanged or choose at least ${idleLimit.min} minutes.`
      :`At least ${idleLimit.min} minutes. Default ${sessions.defaults.idle_minutes}.`));
    const newIdleError=()=>Number(idle.input.value)<idleLimit.min&&!(legacyIdle&&Number(idle.input.value)===sessions.idle_minutes)
      ?`New inactivity limits must be at least ${idleLimit.min} minutes.`:'';
    idle.input.addEventListener('input',()=>idle.input.setCustomValidity(newIdleError()));
    max.wrap.append(el('small',{class:'hint'},`At least ${hours(maxLimit.min)}, counted from sign-in. Default ${sessions.defaults.max_hours}.`));
    const idleUnlimited=check('No inactivity limit',sessions.idle_unlimited);
    const maxUnlimited=check('No maximum session length',sessions.max_unlimited);
    const agentIdle=field('Agent connection ends after unused (days)','number',agentIdleNow,{required:true,min:agentLimits.min,max:agentLimits.max,step:1});
    const agentMax=field('Longest agent connection (days)','number',agentMaxNow,{required:true,min:agentLimits.min,max:agentLimits.max,step:1});
    agentIdle.wrap.append(el('small',{class:'hint'},`At least ${days(agentLimits.min)}. Default ${agentIdleDefault}.`));
    agentMax.wrap.append(el('small',{class:'hint'},`At least ${days(agentLimits.min)}, counted from connection. Default ${agentMaxDefault}.`));
    const warning=note(unlimitedWarning,'warning');warning.classList.add('span-2');
    const sync=()=>{idle.input.disabled=idleUnlimited.input.checked;max.input.disabled=maxUnlimited.input.checked;
      warning.hidden=!idleUnlimited.input.checked&&!maxUnlimited.input.checked;};
    idleUnlimited.input.addEventListener('change',sync);maxUnlimited.input.addEventListener('change',sync);
    form.append(idle.wrap,max.wrap,idleUnlimited.wrap,maxUnlimited.wrap,agentIdle.wrap,agentMax.wrap,warning);sync();
    return async()=>{const iu=idleUnlimited.input.checked,mu=maxUnlimited.input.checked;
      const i=iu?sessions.idle_minutes:Number(idle.input.value),m=mu?sessions.max_hours:Number(max.input.value);
      const ai=Number(agentIdle.input.value),am=Number(agentMax.input.value);
      if(!iu&&newIdleError())throw new Error(newIdleError());
      if(!iu&&!mu&&i>m*60)throw new Error('The inactivity limit cannot be longer than the longest session.');
      if(ai>am)throw new Error('The agent unused limit cannot be longer than the longest agent connection.');
      const result=await command('department.sessions',{idle_minutes:sessions.inherited.idle_minutes&&i===sessions.idle_minutes?null:i,
        max_hours:sessions.inherited.max_hours&&m===sessions.max_hours?null:m,idle_unlimited:iu,max_unlimited:mu,
        agent_idle_days:sessions.inherited.agent_idle_days&&ai===agentIdleNow?null:ai,
        agent_max_days:sessions.inherited.agent_max_days&&am===agentMaxNow?null:am,
        reason:'Session settings'},department.id,department.revision);notify('Session settings saved.');await saved(result);};
  }),'secondary');
  const browserDescription=sessions.idle_unlimited?(sessions.max_unlimited?'No automatic sign-out for inactivity or session length.':`No inactivity limit; signed out ${hours(sessions.max_hours)} after signing in at the latest.`)
    :`Signed out after ${minutes(sessions.idle_minutes)} without activity${sessions.max_unlimited?'; no maximum session length.':`, and ${hours(sessions.max_hours)} after signing in at the latest.`}`;
  const agentDescription=`Agents connect again after ${days(agentIdleNow)} unused, and after ${days(agentMaxNow)} at the latest.`;
  return el('section',{class:'panel'},sectionHead('Sign-in sessions',`${browserDescription} ${agentDescription}`,withIcon(edit,'clock')),
    sessions.idle_unlimited||sessions.max_unlimited?note(unlimitedWarning,'warning'):null);
}

export interface SignInIdentity{
  id:string;
  display_name?:string|null;
  disabled?:boolean|null;
  issuer?:string|null;
  [key:string]:unknown;
}

export interface SignInAccount{
  username?:string|null;
  email?:string|null;
  accepted_at?:string|null;
  invite_open?:boolean|null;
  invite_expires_at?:string|null;
  [key:string]:unknown;
}

export interface SignInDisplay{
  primary:string;
  secondary?:string;
  mono?:boolean;
  muted?:boolean;
}

const cleanSignInText=(v:unknown)=>String(v??'').trim();
const sameSignInText=(a:string,b:string)=>!!a&&!!b&&a.toLowerCase()===b.toLowerCase();

/** Status rank for active-first ordering in Access & approvals › People & roles. */
export function signInStatusRank(identity:Pick<SignInIdentity,'disabled'>|Row,account?:SignInAccount|null):number{
  if(identity.disabled)return 4;
  if(account&&!account.accepted_at){
    if(account.invite_open)return 1;
    if(account.invite_expires_at)return 2;
    return 3;
  }
  return 0;
}

/** Copy and order sign-in identities active-first, then by display name, sign-in name and id. */
export function orderSignInIdentities<T extends SignInIdentity>(
  identities:readonly T[],
  accounts:Readonly<Record<string,SignInAccount|undefined>>={},
):T[]{
  return [...identities].sort((a,b)=>
    signInStatusRank(a,accounts[a.id])-signInStatusRank(b,accounts[b.id])||
    collator.compare(cleanSignInText(a.display_name),cleanSignInText(b.display_name))||
    collator.compare(cleanSignInText(accounts[a.id]?.username),cleanSignInText(accounts[b.id]?.username))||
    collator.compare(cleanSignInText(a.id),cleanSignInText(b.id)));
}

/** Concise "Signs in with" parts without repeating the adjacent Person name or an identical email. */
export function signInDisplay(identity:Pick<SignInIdentity,'display_name'|'issuer'>|Row,account?:SignInAccount|null):SignInDisplay{
  const shown=cleanSignInText(identity.display_name);
  if(account){
    const parts:string[]=[];
    for(const raw of [account.username,account.email]){
      const value=cleanSignInText(raw);
      if(!value||sameSignInText(value,shown)||parts.some(p=>sameSignInText(p,value)))continue;
      parts.push(value);
    }
    if(!parts.length)return {primary:'Sign-in name',muted:true};
    return {primary:parts[0],...(parts[1]?{secondary:parts[1]}:{}),mono:true};
  }
  const issuer=cleanSignInText(identity.issuer);
  if(!issuer||sameSignInText(issuer,shown))return {primary:'—',mono:true,muted:true};
  return {primary:issuer,mono:true,muted:true};
}

/** Searchable/sortable sign-in text (keeps both username and email searchable without duplicates). */
export function signInDetailsText(identity:Pick<SignInIdentity,'issuer'>|Row,account?:SignInAccount|null):string{
  if(account){
    const parts:string[]=[];
    for(const raw of [account.username,account.email]){
      const value=cleanSignInText(raw);
      if(value&&!parts.some(p=>sameSignInText(p,value)))parts.push(value);
    }
    if(parts.length)return parts.join(' ');
  }
  return cleanSignInText(identity.issuer);
}

/** Accessible row label and Person-column search text without duplicating an identical username. */
export function signInPersonText(identity:Pick<SignInIdentity,'display_name'>|Row,account?:SignInAccount|null):string{
  const display=cleanSignInText(identity.display_name),user=cleanSignInText(account?.username);
  return user&&!sameSignInText(display,user)?(display?`${display} ${user}`:user):display;
}

/** Render the concise "Signs in with" cell without repeating adjacent identity fields. */
export function signInCell(identity:Pick<SignInIdentity,'display_name'|'issuer'>|Row,account?:SignInAccount|null):HTMLElement{
  const d=signInDisplay(identity,account);
  return el('span',{class:'dt-clip truncate'},
    d.muted?el('small',{class:d.mono?'mono muted':'muted'},d.primary):el('span',{class:'mono'},d.primary),
    d.secondary?el('small',{class:'muted'},' · '+d.secondary):null);
}
