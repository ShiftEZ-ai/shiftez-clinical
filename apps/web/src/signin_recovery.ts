/** The sign-in tab carries only an attempt ID through the provider redirect. The editor stays in the original tab. */
const PARAM='signin_recovery',KEY='rota.signin-recovery',RETURN='#signin-recovery/';
const validId=(value:string|null):value is string=>!!value&&/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/.test(value);

export function providerRecoveryLink(id:string,remember:boolean){
  const params=new URLSearchParams({[PARAM]:id});
  if(remember)params.set('remember_me','true');
  return '/?'+params;
}

export function providerRecoveryStart(id:string,remember:boolean){
  const params=new URLSearchParams({next:RETURN+id});
  if(remember)params.set('remember_me','true');
  return '/auth/start?'+params;
}

export function providerRecoveryTab(url:URL,choosingDepartment:boolean){
  if(url.pathname!=='/')return null;
  const launch=url.searchParams.get(PARAM);
  if(validId(launch))return {id:launch,launch:true,remember:url.searchParams.get('remember_me')==='true'};
  const returned=url.hash.startsWith(RETURN);
  if(!returned&&!choosingDepartment&&!url.searchParams.has('signin_error'))return null;
  let id:string|null;
  try{id=sessionStorage.getItem(KEY);}catch{return null;}
  return validId(id)&&(!returned||url.hash===RETURN+id)?{id,launch:false,remember:false}:null;
}

export function rememberProviderRecovery(id:string){sessionStorage.setItem(KEY,id);}

export type ProviderRecoveryResult=true|string;
export function providerRecoveryChannel(id:string){return new BroadcastChannel(KEY+'.'+id);}
export function finishProviderRecovery(id:string,result:ProviderRecoveryResult){
  try{sessionStorage.removeItem(KEY);}catch{/* the result can still reach the editor */}
  if(typeof BroadcastChannel==='undefined')return;
  const channel=providerRecoveryChannel(id);
  channel.postMessage(result);
  channel.close();
}

export const recoveryAccountKey=(account:{identity_id:string;department:{id:string}})=>
  JSON.stringify([account.identity_id,account.department.id]);
