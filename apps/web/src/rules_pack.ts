/** The Rules page's Print or export host (issue 2157): the rules a view lists, as the server explains them in force for
 *  the day and source, paged for paper (A4 sheets, a rule never split) or saved as plain words, with a rule-set
 *  fingerprint, definitions generated from what the printed rules use, and a paper review block. Nothing about a
 *  review is stored in the app: the signed paper is the record, and the fingerprint ties it to the rules it covers. */
import {el,icon,plural,formatDate} from './dom.js';
import {pageBox,TEXT,stamp,type ExportHost,type Paged} from './schedule_export.js';
import {STANDARD,type Print,type Include} from './print_presets.js';
import {CONDITION_FIELD_DEFINITIONS,DEPARTMENT_EXPLAINED_RULE_ID_LIMIT,type Conditions,type RuleLine} from './generated.js';
import {departmentRules,type DepartmentRules,type RuleSummary} from './rules_explained.js';
import {levelWords,levelTip,UNRESOLVED,UNRESOLVED_PACK_NOTE} from './rule_view.js';
import {TERMS} from './terms.js';
import {get} from './api.js';
import {linesOf,lineWords,settingsOf,specificFirst,ruleLevels,whoWins,type Entry,type Namer,type Catalogue} from './rule_catalogue.js';
import {rulesText} from './rules_tree.js';
import type {Context} from './forms.js';

/** Include, with the Rules words for the stored values (the period always prints). */
export const RULE_INCLUDES:[Include,string][]=[['title','Title'],['status','Status'],['filters','Active filters'],['key','Definitions'],
  ['page_numbers','Page numbers'],['printed_by','Printed by and date'],['signature','Sign-off block']];
// The pack always prints greyscale (no Colour choice); the Standard preset opens.
const PORTRAIT:Print={...STANDARD,orientation:'portrait',colour:'greyscale',include:['title','status','filters','key','page_numbers','printed_by']};
export const RULE_PRESETS=[{id:'builtin:rules',name:'Standard · A4 portrait',print:PORTRAIT},
  {id:'builtin:rules-signoff',name:'Sign-off pack · A4 portrait',print:{...PORTRAIT,include:RULE_INCLUDES.map(([k])=>k)}}];
const FORMATS:[Print['format'],string][]=[['print','Print / PDF'],['text','Plain words (TXT)']];
// This tab's last Rules settings (closing never asks).
const rulesSession:{last:{id:string;print:Print}|null}={last:null};
/** The server's fingerprint as printed: its first 12 hex characters in groups of four. */
export const ruleSet=(fp?:string|null)=>(fp||'').slice(0,12).toUpperCase().replace(/(.{4})(?=.)/g,'$1 ');
/** Terms: the records a printed line names, by the field whose label they print under (a "can work at" clinic is a
 *  clinic). People and roles are never terms. */
const TERM_FIELDS=['category_ids','capability_ids','programme_ids','rotation_type_ids','cohort_ids','tags','service_ids','location_ids','assignment_type_ids','date_set_ids'];
const termField=(f:string)=>f==='eligible_service_ids'?'service_ids':f;
const FIELD=new Map<string,{label:string;kind:string}>(CONDITION_FIELD_DEFINITIONS.map(d=>[d.key,{label:d.label,kind:d.kind}]));
const operands=(t:Conditions|null|undefined):{field:string;value:string}[]=>(t?.conditions||[]).flatMap(c=>'conditions' in c?operands(c):(c.values||[]).map(v=>({field:c.field,value:String(v)})));
const REVIEW='This record does not approve, change or activate any rule.';
// Above the rules when any printed strength couldn't be read (UNRESOLVED): reloading cannot supply missing duty, role
// or period facts, so state honestly why it is absent and where to check those lines.
const UNREAD=UNRESOLVED_PACK_NOTE;
const DECISIONS=['Agree','Agree with comments','Do not agree'];

/** What a view's scope holds: its name, the catalogue rules it lists and its active filters in words; `all`: it lists
 *  every rule in force (no search or filter), so the read sends no scope. */
export type RuleScope={name:string;entries:Entry[];filters:string[];all?:boolean};
type Printed={r:RuleSummary;e?:Entry;name:string;level:string;lines:RuleLine[];words:string[]};

/** The pack's content for a scope: the rules in force among those the view lists, and the generated definitions. */
function packOf(d:DepartmentRules,scope:RuleScope,ctx:Context,names:Namer,captured:boolean){
  const byId=new Map(scope.entries.map(e=>[e.id,e])),rules=d.rules??[],returned=new Set(rules.map(r=>r.rule_id));
  // Heading, lines and Definitions read the catalogue's applied strengths for the rule in force; a captured source keeps
  // its stored levels.
  const applied=(e:Entry)=>captured?undefined:e.applied_strengths;
  const printed:Printed[]=rules.map(r=>{const e=byId.get(r.catalogue_id||''),ids=new Set(r.line_ids??[]);
    const lines=e?linesOf(e).filter(l=>ids.has(l.id)).sort((a,b)=>specificFirst(a)-specificFirst(b)):[];
    const level=(e&&ruleLevels(e,lines,applied(e)).map(levelWords).join(' and '))||levelWords(r.level);
    return {r,e,name:e?.name||r.summary_short||r.summary_sentence,level,lines,words:e?lines.map(l=>lineWords(e,l,names,Infinity,settingsOf(e),applied(e)?.[l.id])):[]};});
  // The view can list rules not in force (a proposal, unsaved changes, off or ended): they are left out and counted.
  const left=scope.entries.filter(e=>!e.rule||!returned.has(String(e.rule.id))).length;
  // Reading these rules: each strength the printed lines use (mandatory first), Safety, and how lines combine.
  const strengths=[...new Set(printed.flatMap(p=>p.e?p.lines.flatMap(l=>ruleLevels(p.e!,[l],applied(p.e!),true)):[p.r.level]))].sort((a,b)=>Number(b==='mandatory')-Number(a==='mandatory'));
  const used=[...new Map(printed.filter(p=>p.e).map(p=>[p.e!.id,p.e!])).values()];
  const combine=[[true,'Lines of a safety rule'],[false,'Lines of other rules']] as const;
  const reading:[string,string][]=[...strengths.map(l=>[levelWords(l),levelTip(l)] as [string,string]),
    ...(printed.some(p=>p.r.safety)?[['Safety',TERMS.safetyRuleProtection] as [string,string]]:[]),
    ...combine.filter(([safe])=>used.some(e=>(!!e.safety&&!e.mixed_safety)===safe)).map(([safe,label])=>[label,whoWins({safety:safe,mixed_safety:false})] as [string,string])];
  const kinds:[string,string][]=used.map(e=>[e.name,e.description||'']);
  const terms=new Map<string,[string,string]>();
  for(const p of printed)for(const {field,value} of p.lines.flatMap(l=>[...operands(l.who),...operands(l.where)])){
    const f=termField(field);if(!TERM_FIELDS.includes(f))continue;
    const def=FIELD.get(f)!,key=`${f}|${value}`;if(terms.has(key))continue;
    const row=f==='tags'?names.tag(value):(ctx.catalogues[def.kind]||[]).find(r=>String(r.id)===value);
    terms.set(key,[`${def.label} · ${names.label(field,value).replace(/^#/,'')}`,String(row?.description||'')]);}
  const termList=[...terms.values()].sort((a,b)=>a[0].localeCompare(b[0]));
  return {printed,left,reading,kinds,terms:termList,bare:termList.filter(([,t])=>!t).length,unread:strengths.includes(UNRESOLVED)};
}

/** The Rules host: `scope` reads a view (null: the one on screen) without changing the page behind the dialog. */
export function rulesPackHost(o:{ctx:Context;data:Catalogue;names:Namer;views:{id:string;name:string}[];scope:(viewId:string|null)=>RuleScope;sourceLabel?:string}):ExportHost{
  const {ctx,data,names}=o,captured=data.source?.kind==='snapshot',reads=new Map<string,Promise<DepartmentRules>>();
  // A view with every rule reads the whole department (null: no scope sent, the query stays short); a view with no
  // rules reads nothing: its pack is empty, with no rule set to tie it to.
  const read=(ids:string[]|null)=>{const key=ids?ids.join():'*';let p=reads.get(key);
    if(!p){const kept=p=!ids||ids.length?departmentRules(data.day,get,data.source,ids||undefined):Promise.resolve<DepartmentRules>({at:data.day,rules:[],groups:[],conflicts:[],fingerprint:'',person_exception_count:0});
      // A failed read is not kept: Retry (schedule_export.ts readFailed) reads again.
      reads.set(key,kept);kept.catch(()=>{if(reads.get(key)===kept)reads.delete(key);});}
    return p;};
  async function pages(s:Print):Promise<Paged>{
    const scope=o.scope(s.view_id),ids=scope.all?null:[...new Set(scope.entries.flatMap(e=>e.rule?[String(e.rule.id)]:[]))].sort();
    if(ids&&ids.length>DEPARTMENT_EXPLAINED_RULE_ID_LIMIT)throw new Error(`This view lists more than ${DEPARTMENT_EXPLAINED_RULE_ID_LIMIT} rules. Narrow it with Search or Filter to print it.`);
    const d=await read(ids),pack=packOf(d,scope,ctx,names,captured),inc=(k:Include)=>s.include.includes(k);
    const day=formatDate(d.at,'UTC'),fp=ruleSet(d.fingerprint),n=pack.printed.length;
    // Approved person exceptions in force on the day are part of the rule set; none, and the wording stays as it was.
    const rules=`${plural(n,'rule')}${d.person_exception_count>0?` · ${plural(d.person_exception_count,'person exception')}`:''}`;
    const status=captured?`${o.sourceLabel||'Draft'} · not in force`:'Live rules',set=`${rules}${fp?` · Rule set ${fp}`:''}`;
    const notes=(pack.left?` · ${plural(pack.left,'rule')} in this view ${pack.left===1?'is':'are'} not in force and ${pack.left===1?'is':'are'} left out`:'')
      +(inc('key')&&pack.bare?` · ${plural(pack.bare,'term')} ${pack.bare===1?'has':'have'} no description`:'');
    const printedAt=stamp(),by=ctx.me.display_name,signed=`Reviewed rule set ${fp||'none'} · ${rules} · Rules on ${day}`;
    if(s.format==='text'){
      const name=`Rules ${d.at} ${scope.name}${captured?' (draft, not in force)':''}.txt`;
      const defs=(label:string,rows:[string,string][])=>rows.length?[label,...rows.map(([a,b])=>`- ${a}${b?`: ${b}`:''}`),'']:[];
      const head=[...(inc('title')?[scope.name]:[]),[inc('title')?ctx.me.department.name:'',`Rules on ${day}`,inc('status')?status:''].filter(Boolean).join(' · '),
        ...(inc('filters')&&scope.filters.length?['Filtered: '+scope.filters.join(' · ')]:[]),set,'',...(pack.unread?[UNREAD,'']:[])];
      const tail=[...(inc('key')?['Definitions','',...defs('Reading these rules',pack.reading),...defs('Rule kinds',pack.kinds),...defs('Terms',pack.terms)]:[]),
        ...(inc('signature')?['Review',REVIEW,'Reviewer: ________________  Role: ________________','Date: ________________  Signature: ________________',
          `Decision: ${DECISIONS.map(x=>`[ ] ${x}`).join('  ')}`,'Comments: ________________________________','________________________________',signed,'']:[]),
        ...(inc('printed_by')?[`Printed ${printedAt} by ${by}`]:[])];
      const byRule=new Map(pack.printed.map(p=>[p.r,p]));
      return {text:rulesText(d,r=>byRule.get(r)!.name,r=>byRule.get(r)!.words,{head,tail,level:r=>byRule.get(r)!.level}),name,summary:`${plural(n,'rule')} · ${name}`+notes};
    }
    // ---- Paper: blocks that never split, packed onto sheets ----
    const keep=(heading:HTMLElement,items:HTMLElement[])=>items.length?[el('div',{class:'rp-keep'},heading,items[0]),...items.slice(1)]:[];
    const rule=(p:Printed)=>el('div',{class:'rp-rule'},el('div',{class:'rp-name'},el('strong',{},p.name),el('span',{class:'rp-level'},p.level),
        p.r.safety?el('span',{class:'rp-safety'},icon('lock'),'Safety'):'',el('span',{class:'grow'}),p.r.revision!=null?el('span',{class:'rp-rev'},`rev ${p.r.revision}`):''),
      el('p',{},p.r.unexplained?TERMS.ruleUnexplained:p.r.summary_sentence),p.words.length?el('ul',{},...p.words.map(w=>el('li',{},w))):'');
    const groups=[...d.groups??[]].sort((a,b)=>a.order-b.order),known=new Set(groups.map(g=>g.key));
    const blocks:HTMLElement[]=[...(pack.unread?[el('p',{class:'rp-unread',role:'note'},UNREAD)]:[]),...groups.flatMap(g=>keep(el('h3',{},`${g.letter}. ${g.label}`),pack.printed.filter(p=>p.r.question_group===g.key).map(rule))),
      ...pack.printed.filter(p=>!known.has(p.r.question_group)).map(rule),
      ...keep(el('h3',{},'Conflicts'),(d.conflicts??[]).map(c=>el('p',{class:'rp-conflict'},`${c.sentence}${c.line_refs.length===2?` Lines #${c.line_refs[0]} and #${c.line_refs[1]}.`:''}`)))];
    if(inc('key')){const part=(label:string,rows:[string,string][])=>keep(el('div',{class:'rp-k'},label),rows.map(([a,b])=>el('div',{class:'rp-def'},el('strong',{},a),el('span',{},b))));
      blocks.push(...keep(el('h3',{},'Definitions'),[...part('Reading these rules',pack.reading),...part('Rule kinds',pack.kinds),...part('Terms',pack.terms)]));}
    const line=(label:string)=>el('div',{class:'rp-line'},el('span',{},label),el('i',{}));
    if(inc('signature'))blocks.push(el('section',{class:'rp-sign'},el('h3',{},'Review'),el('p',{},REVIEW),
      el('div',{class:'rp-two'},line('Reviewer'),line('Role'),line('Date'),line('Signature')),
      el('div',{class:'rp-decision'},el('span',{},'Decision'),...DECISIONS.map(x=>el('span',{},el('b',{}),x))),line('Comments'),line(''),el('p',{class:'rp-fp'},signed)));
    const box=pageBox(s),z=TEXT[s.text_size],doc=el('div',{class:'export-doc grey'}),host=el('div',{class:'export-offscreen export-png','aria-hidden':'true'});
    for(const n of [doc,host]){n.style.setProperty('--pw',box.pw+'mm');n.style.setProperty('--ph',box.ph+'mm');n.style.setProperty('--pm',box.m+'mm');}
    const head=()=>inc('title')||inc('status')||inc('filters')?el('header',{class:'export-head'},
      el('div',{class:'export-head-main'},inc('title')?el('strong',{class:'export-title'},scope.name):'',
        el('span',{},[inc('title')?ctx.me.department.name:'',`Rules on ${day}`].filter(Boolean).join(' · ')),el('span',{class:'grow'}),
        inc('status')?el('span',{class:'export-status'+(captured?' draft':'')},status):''),
      inc('filters')&&scope.filters.length?el('div',{class:'export-filters'},'Filtered: '+scope.filters.join(' · ')):'',el('div',{class:'export-filters'},set)):
      el('header',{class:'export-head'},el('div',{class:'export-filters'},`Rules on ${day} · ${set}`));
    const body=(...items:HTMLElement[])=>{const b=el('div',{class:'rp-body'},...items);b.style.setProperty('width',box.width/z+'px');b.style.setProperty('zoom',String(z));return b;};
    const sheet=(...parts:(HTMLElement|'')[])=>el('section',{class:'export-page export-sheet rp-page'+(captured?' draft':'')},...parts);
    const pagesOut:HTMLElement[][]=[[]];
    document.body.append(host);
    try{
      const all=body(...blocks);host.replaceChildren(sheet(head(),all,el('footer',{class:'export-foot'},'Page')));
      const page=host.firstElementChild as HTMLElement,first=page.querySelector('header')!.getBoundingClientRect().height+10;
      const room=box.height-page.querySelector('footer')!.getBoundingClientRect().height-8-4,gap=parseFloat(getComputedStyle(all).rowGap)*z||0;
      // shortcut: a block taller than a page (a rule with hundreds of lines) goes alone on its sheet and the browser
      // continues it; split long rules by line if a department prints those.
      let usedH=first;
      for(const b of blocks){const h=b.getBoundingClientRect().height,cur=pagesOut[pagesOut.length-1],need=(cur.length?gap:0)+h;
        if(cur.length&&usedH+need>room){pagesOut.push([b]);usedH=h;}else{cur.push(b);usedH+=need;}}
    }finally{host.remove();}
    pagesOut.forEach((items,i)=>{const foot=el('footer',{class:'export-foot'},el('span',{},[i>0&&inc('title')?`${scope.name} · Rules on ${day}`:'',inc('printed_by')?`Printed ${printedAt} by ${by}`:''].filter(Boolean).join(' · ')));
      if(inc('page_numbers'))foot.append(el('span',{class:'grow'}),el('span',{},`Page ${i+1} of ${pagesOut.length}`));
      doc.append(sheet(i===0?head():'',body(...items),foot));});
    return {doc,name:scope.name,summary:`${plural(pagesOut.length,'page')} · ${s.paper.toUpperCase()} ${s.orientation}`+notes};
  }
  return {views:o.views,days:[o.data.day,o.data.day],rota:false,draw:async()=>[],restore:()=>{},canShare:false,
    paged:{formats:FORMATS,presets:RULE_PRESETS,includes:RULE_INCLUDES,session:rulesSession,pages}};
}
