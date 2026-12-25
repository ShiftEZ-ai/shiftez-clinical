/** A stored rule that does not do what it says (the server's `rule_notices`): its date is compared with the duty itself,
 *  or it is a mandatory limit without a number, or one that the app ends after a year. One
 *  source for every page: the short mark ("1 rule protects no one", a press opens the rule) wherever a page would else
 *  say that all is well, and the whole explanation on the rule itself. Only a damaged safety rule stops a rota (damagedSafety). */
import {button,el,footerAct,formatDate,icon,popover} from './dom.js';
import {lastIncludedDate} from './date_picker.js';
import type {DutyRelativeDateNotice} from './generated.js';

export type RuleNotice=DutyRelativeDateNotice;
type Notices=readonly RuleNotice[]|undefined;
/** Opens a rule from its strongest notice, with everything said about it. */
type Open=(n:RuleNotice,all:RuleNotice[])=>unknown;

/** One this version does not know: nobody is led to its Retire, so what to do stands in the notice itself. */
const unreadable=(n:RuleNotice)=>n.effect==='unreadable';
/** Its stored form does not match the contract: it is judged as a whole, whether it waits or is in force. */
export const damagedRule=(n:RuleNotice)=>n.effect==='damaged'||unreadable(n);
/** One that protects someone, or may: the first thing in the Submit, Approve and Publish dialogs, which the server refuses beside it. */
export const damagedSafety=(n:RuleNotice)=>damagedRule(n)&&n.mandatory&&n.status!=='proposed';
// The strongest first: a rule that cannot be read or is damaged, then a mandatory rule that protects nobody.
const KINDS:[(n:RuleNotice)=>boolean,(n:number,short?:boolean)=>string][]=[
  [unreadable,n=>n===1?'1 rule cannot be read by this version':`${n} rules cannot be read by this version`],
  [n=>n.effect==='damaged',(n,short)=>(n===1?'1 rule is damaged':`${n} rules are damaged`)+(short?'':' and may not apply')],
  [n=>n.effect==='never'&&n.mandatory,n=>n===1?'1 rule protects no one':`${n} rules protect no one`],
  [n=>n.effect==='no_number',n=>n===1?'1 rule limits nothing, number missing':`${n} rules limit nothing, number missing`],
  [n=>n.effect==='ran_out',n=>n===1?'1 mandatory limit has run out':`${n} mandatory limits have run out`],
  [n=>n.effect==='runs_out',n=>n===1?'1 mandatory limit runs out':`${n} mandatory limits run out`],
  [n=>n.effect==='never_met',n=>n===1?'1 rule can never be met':`${n} rules can never be met`],
  [n=>n.effect==='advice_only',n=>n===1?'1 rule only recommends':`${n} rules only recommend`],
  [n=>n.effect==='every_date',n=>n===1?'1 rule applies on every date':`${n} rules apply on every date`],
  [n=>n.effect==='never',n=>n===1?'1 rule never applies':`${n} rules never apply`],
  [n=>n.effect==='no_effect',n=>n===1?'1 rule has a date that does nothing':`${n} rules have a date that does nothing`],
  // Not in force: what it would do is said on the rule itself.
  [()=>true,n=>n===1?'1 waiting rule cannot be approved':`${n} waiting rules cannot be approved`]];
const kindOf=(n:RuleNotice)=>n.status==='proposed'&&!damagedRule(n)?KINDS.length-1:KINDS.findIndex(([is])=>is(n));
/** A limit the app ends: it is renewed, or let go, under Needs attention. */
export const runsOut=(n:RuleNotice)=>n.effect==='ran_out'||n.effect==='runs_out';
export const ATTENTION_LINK='rules?status=attention';
/** One notice per rule, by its strongest line. */
export const rulesOf=(list:Notices)=>[...new Map([...list||[]].sort((a,b)=>kindOf(b)-kindOf(a)).map(n=>[n.rule_id,n])).values()].sort((a,b)=>kindOf(a)-kindOf(b));
/** "1 rule protects no one · 2 rules apply on every date", or '' when every rule does what it says. A rule counts once, by
 *  its strongest line; of the limits that run out, every one counts, also beside something else said of its rule. */
export const ruleProblemWords=(list:Notices,/** For a footer, where room is scarce. */short=false):string=>{const own=rulesOf(list).filter(x=>!runsOut(x)),limits=(list||[]).filter(runsOut);
  return KINDS.map(([,words],k)=>{const n=own.filter(x=>kindOf(x)===k).length+new Set(limits.filter(x=>kindOf(x)===k).map(x=>`${x.rule_id} ${x.line_id}`)).size;return n?words(n,short):'';}).filter(Boolean).join(' · ');};

/** Everything said about the rule of one notice. */
export const about=(list:Notices,n:RuleNotice)=>(list||[]).filter(x=>x.rule_id===n.rule_id);
/** Of a rule that cannot be read: what the check does beside it, and what to do. The headline above says the first sentence. */
export const whatToDo=(n:RuleNotice)=>unreadable(n)?`${n.message.slice(n.message.indexOf('. ')+2)} ${n.correction}`:'';
/** The mark on a page: its words and one button per rule. One that cannot be read has a line of its own, by name: beside it may stand a damaged one, which is retired. */
export function ruleProblemMark(list:Notices,open?:Open|null):HTMLElement[]{
  const rules=rulesOf(list);
  return rules.length?[el('div',{class:`notice ${rules.some(damagedSafety)?'error':'warning'} rule-problem`,role:'note'},icon('alert'),el('strong',{},ruleProblemWords(list)),
    ...(open?rules.filter(n=>!unreadable(n)).map(n=>n.opens===false?el('span',{},n.name||'Personal limit'):button(rules.length===1&&n.effect!=='damaged'?runsOut(n)?'Review':'Open rule':n.name||'Personal limit',()=>open(n,about(list,n)),'secondary small',{'aria-label':`Open ${n.name||'rule'}`})):[]),
    ...rules.filter(unreadable).map(n=>el('span',{class:'rule-problem-do'},`${n.name||'Personal limit'}: ${whatToDo(n)}`)))]:[];
}
/** The mark in a footer: a press opens the one rule, or the list of them. */
export function ruleProblemPill(key:string,list:Notices,open:Open):HTMLElement|null{
  const rules=rulesOf(list),words=ruleProblemWords(list,true);if(!rules.length)return null;
  const pill=el('button',{type:'button',class:'health-pill warn rule-problem','aria-label':words,'data-ctip':words},icon('alert'),el('span',{class:'label'},words)) as HTMLButtonElement;
  footerAct(pill,'rule-problem:'+key,()=>rules.length===1&&rules[0].opens!==false?open(rules[0],about(list,rules[0])):popover(pill,(panel,close)=>panel.append(...ruleProblemMark(list,(n,all)=>{close();open(n,all);})),{label:words,placement:'below'}));
  return pill;
}

/** Said about the rule as a whole, not one line. */
const aboutRule=(n:RuleNotice)=>n.effect==='no_number'||n.effect==='advice_only';
const dates=(n:RuleNotice)=>{const from=n.starts_on?formatDate(n.starts_on):'',to=n.ends_on?formatDate(lastIncludedDate(n.ends_on)):'';
  return from&&to?`${from} – ${to}`:from?`From ${from}`:to?`Until ${to}`:'All dates';};
/** On the opened rule: what it does now, for which lines and dates, and how to correct it. `page`: a rule page, whose
 *  own lines open, and which may show another rule of its kind by name. */
export function ruleProblemDetails(list:Notices,page?:{openLine:(lineId:string)=>unknown;has:(lineId:string)=>boolean;settle?:()=>unknown}):HTMLElement[]{
  const groups=new Map<string,RuleNotice[]>();
  for(const n of [...list||[]].sort((a,b)=>kindOf(a)-kindOf(b)))groups.set(n.message,[...(groups.get(n.message)||[]),n]);
  return [...groups].map(([message,items])=>el('div',{class:'notice warning rule-problem-details',role:'note'},el('strong',{},message),
    // One rule without a number on its own page: its name and dates say nothing more.
    items.length===1&&(damagedRule(items[0])||page&&aboutRule(items[0]))?' ':el('ul',{},...items.map(n=>el('li',{},el('span',{},[n.source_kind==='fact'?'':n.line!=null?`Line ${n.line+1}`:page||aboutRule(n)&&items.length>1?n.name:'',dates(n)].filter(Boolean).join(' · ')),
      page&&n.line_id&&n.status!=='proposed'&&page.has(n.line_id)?button('Open line',()=>page.openLine(n.line_id!),'secondary small',{'aria-label':`Open line ${n.line!+1}`}):''))),
    el('span',{},items[0].correction),page?.settle&&runsOut(items[0])?button('Needs attention',page.settle,'secondary small'):''));
}
