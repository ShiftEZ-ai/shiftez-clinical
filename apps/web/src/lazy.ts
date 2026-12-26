/** Code that a page needs only for some action or some person: its module loads on first use, or ahead of it while the
 *  browser is idle (warm). Nobody waits at start-up for a form they may never open. */
import {ApiError,OWN_BUILD,sessionKey} from './api.js';
import {openedLater,reportError} from './dom.js';
import {delayed,say,track} from './loading.js';
import {noticeServerBuild,updateAfter} from './stale_bundle.js';

/** A file of this bundle that did not come: a deploy has taken it away (the page then reloads onto the newer bundle, as
 *  after any failure, or offers to), or the connection is lost, which reads and retries like any lost read. */
async function missing(e:unknown):Promise<never>{
  if(!(e instanceof TypeError))throw e;  // it came, and failed as it ran
  const page=await fetch('/',{cache:'no-store'}).then(r=>r.ok?r.text():'').catch(()=>'');
  const build=/\/assets\/([0-9a-f]{64})\//.exec(page)?.[1];
  if(build&&OWN_BUILD){noticeServerBuild(build);updateAfter(true);}
  throw new ApiError('READ_UNAVAILABLE','Connection lost. The server could not be reached.',0);
}
type Fn=(...a:any[])=>unknown;
type Fns<M>={[K in keyof M as M[K] extends Fn?K:never]:M[K]};
type Later<F>=F extends (...a:infer A)=>infer R?(...a:A)=>R|Promise<Awaited<R>>:never;

/** A press whose code is slow says so also where no button can (the palette, a shortcut): the bar at the top and the words. */
function said<T>(work:Promise<T>){const wait=delayed(()=>{say('Opening…');void track(work);});return work.finally(()=>void wait.end());}
const PANEL='dialog,.side-panel';
/** The field the person writes in now. */
const writing=()=>document.activeElement?.matches?.('textarea,select,[contenteditable],input:not([type=checkbox],[type=radio],[type=button])')?document.activeElement:null;
const dialogs=()=>[...document.querySelectorAll('dialog[open]:not(.login-resume)')];
let presses=0,moves=0;
for(const kind of ['pointerdown','keydown','input'])globalThis.document?.addEventListener(kind,()=>{moves++;},true);
/** The press now handled opens something whose code is still to come. What it returns opens that, unless by then the person
 *  has gone on: another page, another session, the panel it was opened from closed, another dialog open, writing in
 *  another field, or a later press that opens something else, which is then what they get. */
function arrival(){
  const mine=++presses,open=openedLater(),from=((globalThis as {event?:Event}).event?.target as Element|null)?.closest?.(PANEL)??document.activeElement?.closest?.(PANEL);
  const route=()=>location.hash.split('?')[0],
    // A panel drawn again meanwhile is the same panel; one that has moved on (Next person) is not.
    named=(p:Element)=>(p as HTMLElement).dataset.slot+' '+p.querySelector('h1,h2')?.textContent,name=from&&named(from),
    there=()=>!!from&&(from.isConnected?from.matches('dialog')?from.matches('[open]'):named(from)===name:[...document.querySelectorAll('.side-panel')].some(p=>named(p)===name));
  let here:{route:string;session:number;inside:boolean;field:Element|null;moves:number;dialogs:Element[]}|undefined;
  // Once the press is handled: it may close its own menu or dialog, or go to another page first.
  queueMicrotask(()=>{here={route:route(),session:sessionKey(),inside:there(),field:writing(),moves,dialogs:dialogs()};});
  const gone=()=>mine!==presses||!!here&&(here.route!==route()||here.session!==sessionKey()||here.inside&&!there()
    ||moves>here.moves&&!!writing()&&writing()!==here.field||dialogs().some(d=>!here!.dialogs.includes(d)));
  return <R>(run:()=>R):R|undefined=>gone()?undefined:open(run);
}

/** EXPERIMENT, never merged: all late code comes one second later, by the browser's own clock, which tests do not stop. */
const aSecondLater=<M>(m:M):Promise<M>=>{const clock=(globalThis as {scheduler?:{postTask?:(run:()=>void,o:{delay:number})=>unknown}}).scheduler;
  return clock?.postTask?new Promise(done=>{void clock.postTask!(()=>done(m),{delay:1000});}):Promise.resolve(m);};
/** One module, loaded once. After a failure the next use asks for it again. */
export function lazy<M extends object>(ask:()=>Promise<M>){
  let here:M|null=null,coming:Promise<M>|null=null;
  const ahead=():Promise<M>=>coming??=ask().then(aSecondLater).then(m=>here=m,e=>{coming=null;throw e;}),load=():Promise<M>=>ahead().catch(missing);
  const later=<R>(run:()=>R)=>{const open=arrival();return here?run():said(load()).then(()=>open(run),reportError);};
  return {load,
    /** The same with nobody waiting for it (warm): a file that did not come is no reason to reload the page. */
    ahead,
    /** The module if it has come. */
    now:()=>here,
    /** Its function `name`, run at once when the module is here, else when it has come. It rejects when it cannot come. */
    call:<K extends keyof Fns<M>>(name:K)=>((...a:unknown[])=>{if(here)return (here[name] as Fn)(...a);const open=openedLater();
      return load().then(m=>open(()=>(m[name] as Fn)(...a)));}) as Later<M[K]>,
    /** The same for what a press opens: a module that cannot come says so, so no button is dead, and what comes after
     *  the person has gone on (arrival) does not open. */
    opens:<K extends keyof Fns<M>>(name:K)=>((...a:unknown[])=>later(()=>(here![name] as Fn)(...a))) as Later<M[K]>,
    /** `opens` for a form or panel of the app's own that needs this module: `run` opens it. */
    later,
    /** The same for a page's own code, which runs only once the module is here: its value at once, never a Promise. A
     *  call from anywhere else, before load(), throws rather than show a Promise as if it were words. */
    on:<K extends keyof Fns<M>>(name:K)=>((...a:unknown[])=>{if(!here)throw new Error(`${String(name)} ran before its code was loaded`);
      return (here[name] as Fn)(...a);}) as M[K],
    /** The same for what is called for its effect, or awaited: what it returns may be a Promise. */
    here:<K extends keyof Fns<M>>(name:K)=>((...a:unknown[])=>here?(here[name] as Fn)(...a):load().then(m=>(m[name] as Fn)(...a),reportError)) as Later<M[K]>};
}

const saving=()=>{const net=(navigator as Navigator&{connection?:{saveData?:boolean;effectiveType?:string}}).connection;
  return !!net?.saveData||/2g/.test(net?.effectiveType||'');};
/** Fetches the files the page's meta `name` lists (scripts/preload_web.py) after everything the page asks for, and runs
 *  none of them: the import() they belong to then waits for nothing. */
export function preload(name:string){
  const files=document.querySelector<HTMLMetaElement>(`meta[name=${name}]`)?.content;
  if(files&&!saving())document.head.append(...files.split(' ').map(file=>
    Object.assign(document.createElement('link'),{rel:'modulepreload',fetchPriority:'low',href:new URL(file,import.meta.url).href})));
}
type Loads={ahead:()=>Promise<unknown>};
/** Loads what this person will probably open next, one module at a time while the browser is idle, so that their first
 *  press waits for nothing. Not while a page is being drawn (`drawn`), nor on a connection the person or the browser
 *  calls slow; a failure waits for the press. */
export function warm(modules:readonly Loads[],drawn:()=>Promise<unknown>=()=>Promise.resolve()){
  if(saving())return;
  const left=[...modules],idle=(run:()=>void)=>{if('requestIdleCallback' in window)requestIdleCallback(run,{timeout:5000});else setTimeout(run,1000);};
  const next=()=>void drawn().catch(()=>{}).then(()=>left.shift()?.ahead().then(()=>idle(next))).catch(()=>{});
  idle(next);
}
