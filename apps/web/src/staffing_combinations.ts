import {button,disabledWhy,el,iconButton,opens,plural,popover} from './dom.js';
import {conditionBuilder,type ConditionField} from './conditions.js';
import {STAFFING_COMBINATION_KIND as kind,STAFFING_COMBINATION_LIMITS as limits,type Conditions,type RuleLine,type StaffingCombinations} from './generated.js';

type Preference=Omit<StaffingCombinations,'kind'>;
type GroupText=(group:Conditions)=>string;
const groupName=(index:number)=>String.fromCharCode(65+index);
const ordinalRules=new Intl.PluralRules('en',{type:'ordinal'});
const ordinal=(n:number)=>n+({one:'st',two:'nd',few:'rd',other:'th',zero:'th',many:'th'}[ordinalRules.select(n)]);

function preference(line?:RuleLine):Preference|undefined{
  return line?.numbers.apply?line.settings?.[kind] as Preference|undefined:undefined;
}

/** Where each saved group sits now (undefined: removed). Add group appends a group with a 0 in every combination and
 *  Remove group drops a group with its column, so the others keep their order. Words alone cannot tell which group
 *  went when another was also edited: of every set of removals, take the one under which most saved combinations
 *  reappear with the same counts, then most kept groups have the same words, then the fewest removals. */
function groupPlaces(was:string[],now:string[],oldRows:number[][],newRows:number[][]):(number|undefined)[]{
  let best:(number|undefined)[]=[],bestScore:number[]=[];
  for(let removed=0;removed<1<<was.length;removed++){
    let next=0;
    const places=was.map((_,i)=>removed>>i&1?undefined:next++);
    if(next>now.length)continue;
    const unmatched=newRows.map(row=>row.join());
    const rows=oldRows.filter(row=>{
      const at=unmatched.indexOf(now.map((_,j)=>row[places.indexOf(j)]??0).join());
      return at>=0&&!!unmatched.splice(at,1);
    }).length;
    const score=[rows,was.filter((words,i)=>places[i]!==undefined&&words===now[places[i]!]).length,next];
    const differs=score.findIndex((value,i)=>value!==bestScore[i]);
    if(!bestScore.length||differs>=0&&score[differs]>bestScore[differs])[best,bestScore]=[places,score];
  }
  return best;
}

export function staffingCombinationChanges(before:RuleLine|undefined,after:RuleLine|undefined,text:GroupText):string[]{
  const was=preference(before),now=preference(after),oldGroups=(was?.groups||[]).map(text),newGroups=(now?.groups||[]).map(text);
  const oldRows=was?.combinations||[],newRows=now?.combinations||[],places=groupPlaces(oldGroups,newGroups,oldRows,newRows);
  // A combination is the same when it asks the same counts of the same groups, wherever their columns moved.
  const key=(row:number[],place:(i:number)=>number|undefined)=>row.flatMap((count,i)=>count?[`${place(i)??'gone'}:${count}`]:[]).join(',');
  const composition=(row:number[])=>row.flatMap((count,i)=>count?[`${count} ${groupName(i)}`]:[]).join(' + ');
  const oldKeys=oldRows.map(row=>key(row,i=>places[i])),newKeys=newRows.map(row=>key(row,i=>i));
  const placed=new Set(places);
  const groupChanges=[...oldGroups.flatMap((words,i)=>{const at=places[i];
      return at===undefined?[`Removed Group ${groupName(i)} (${words})`]
        :words!==newGroups[at]?[`Group ${groupName(i)}${at===i?'':` (now Group ${groupName(at)})`} changed: ${words} → ${newGroups[at]}`]:[];}),
    ...newGroups.flatMap((words,i)=>placed.has(i)?[]:[`Added Group ${groupName(i)} (${words})`])];
  return [...groupChanges,...newRows.flatMap((row,i)=>{
    const old=oldKeys.indexOf(newKeys[i]);
    return old<0?[`Added combination ${i+1} (${composition(row)})`]
      :old!==i?[`Combination ${old+1} (${composition(row)}) moved to ${ordinal(i+1)}`]:[];
  }),...oldRows.flatMap((row,i)=>newKeys.includes(oldKeys[i])?[]:[`Removed combination ${i+1} (${composition(row)})`])];
}

export function staffingCombinationEditor(line:RuleLine,fields:ConditionField[],text:GroupText,editable:boolean,changed:()=>void){
  const current=preference(line),groups=[...(current?.groups||[])],rows=(current?.combinations||[]).map(row=>[...row]);
  const groupsBox=el('div',{class:'actions rc-combination-groups'});
  const region=el('div',{class:'rc-combination-scroll',role:'region','aria-label':'Most preferred first',tabindex:'0'});
  const status=el('span',{class:'sr-only',role:'status'});
  const groupLimit=el('small',{class:'why-unavailable'}),rowLimit=el('small',{class:'why-unavailable'});
  const incomplete=el('p',{class:'field-error',id:`staffing-incomplete-${line.id}`});
  const root=el('div',{class:'rc-combinations'},el('p',{class:'muted'},
    'Advisory. A session earns the score of the highest combination its people meet. The minimum and maximum above still bind.'),
    groupsBox,groupLimit,region,rowLimit,incomplete,status);
  const addGroup:HTMLButtonElement=opens(button('Add group',()=>editGroup(addGroup,groups.length),'secondary small'),'dialog');
  const addRow=button('Add combination',()=>{rows.push(groups.map(()=>0));update();focusRow(rows.length-1);},'secondary small');
  if(editable)region.after(addRow);
  let inputs:HTMLInputElement[][]=[],errors:HTMLElement[]=[];
  const focusRow=(row:number,action?:string)=>{
    const same=action&&region.querySelector<HTMLElement>(`[data-combination-row="${row}"] [data-combination-action="${action}"]`);
    (same||inputs[row]?.[0]||addRow).focus();
  };
  function editGroup(anchor:HTMLElement,index:number){
    const label=`Group ${groupName(index)}`,existing=groups[index];
    popover(anchor,(panel,close)=>{
      panel.classList.add('rc-combination-pop');
      const builder=conditionBuilder(fields,existing||null,{allOf:true,startEmpty:true,context:'rule',lead:''});
      const error=el('p',{class:'field-error',role:'alert'});
      const keep=button('Keep group',()=>{
        const group=builder.read();if(!group){error.textContent='Choose a condition for this group.';return;}
        groups[index]=group;if(!existing)for(const row of rows)row.push(0);
        close();update();groupsBox.querySelector<HTMLElement>(`[data-combination-group="${index}"]`)?.focus();
      },'primary small');
      const remove=existing?button('Remove group',()=>{
        groups.splice(index,1);for(const row of rows)row.splice(index,1);
        close();update();(groupsBox.querySelector<HTMLElement>(`[data-combination-group="${Math.min(index,groups.length-1)}"]`)||addGroup).focus();
      },'ghost small'):'';
      panel.append(el('h3',{},label),builder.root,error,el('div',{class:'actions'},remove,button('Cancel',close,'ghost small'),keep));
    },{label});
  }
  function draw(){
    groupsBox.replaceChildren(...groups.map((group,i)=>{
      const label=`Group ${groupName(i)}`,summary=text(group);
      if(!editable)return el('span',{},`${label}: ${summary}`);
      const edit:HTMLButtonElement=opens(button(summary,()=>editGroup(edit,i),'secondary small',
        {'aria-label':`Edit ${label}: ${summary}`,'data-combination-group':String(i)}),'dialog');
      return el('span',{},el('b',{},label),edit);
    }),...(editable?[addGroup]:[]));
    if(editable){
      disabledWhy(addGroup,groups.length>=limits.groups?`At most ${limits.groups} groups`:'',[],groupLimit);
      disabledWhy(addRow,!groups.length?'Add a group first':rows.length>=limits.alternatives?`At most ${limits.alternatives} combinations`:'',[],rowLimit);
    }
    inputs=[];errors=[];
    const body=el('tbody',{},...rows.map((row,i)=>{
      const order=i+1,id=`staffing-row-${line.id}-${i}`,error=el('small',{id,class:'field-error'});
      errors.push(error);
      const counts=row.map((count,j)=>{
        const input=el('input',{type:'number',inputmode:'numeric',min:limits.count_min,max:limits.count_max,step:1,required:true,
          'aria-label':`Combination ${order}, Group ${groupName(j)} count`,'aria-describedby':id,value:count}) as HTMLInputElement;
        input.addEventListener('input',()=>{row[j]=input.valueAsNumber;changed();});
        return input;
      });
      inputs.push(counts);
      const move=(by:-1|1)=>{
        const next=i+by;if(next<0||next>=rows.length)return;
        [rows[i],rows[next]]=[rows[next],rows[i]];update();
        status.textContent=`Combination ${order} is now ${ordinal(next+1)}`;
        focusRow(next,String(by));
      };
      // Keep the moved button focusable when it reaches the first or last row.
      const arrow=(by:-1|1,disabled:boolean,reason:string)=>iconButton(
        `Move combination ${order} ${by<0?'up':'down'}${disabled?` · ${reason}`:''}`,by<0?'chevronUp':'chevronDown',()=>move(by),
        {class:'bare','aria-disabled':String(disabled),'data-combination-action':String(by)});
      return el('tr',{'data-combination-row':String(i)},el('th',{scope:'row'},String(order)),
        ...row.map((count,j)=>el('td',{},editable?counts[j]:String(count))),
        ...(editable?[el('td',{},el('span',{class:'dt-sort-moves'},arrow(-1,i===0,'Already first'),
          arrow(1,i===rows.length-1,'Already last'),iconButton(`Remove combination ${order}`,'close',()=>{
            rows.splice(i,1);update();focusRow(Math.min(i,rows.length-1));
          },{class:'bare'})),error)]:[]));
    }));
    region.replaceChildren(el('table',{},el('caption',{},'Most preferred first'),el('thead',{},el('tr',{},el('th',{scope:'col'},'Order'),
      ...groups.map((_,i)=>el('th',{scope:'col'},`Group ${groupName(i)}`)),...(editable?[el('th',{scope:'col'},'Actions')]:[]))),body));
    region.hidden=!groups.length;
  }
  function update(){draw();changed();}
  function sync(toggle:HTMLInputElement|null){
    const enabled=!!line.numbers.apply;
    root.hidden=!enabled;
    if(!editable)return;
    for(const row of inputs)for(const input of row)input.disabled=!enabled;
    const missing=enabled&&(!groups.length||!rows.length)?'Add at least one group and one combination.':'';
    incomplete.textContent=missing;incomplete.hidden=!missing;
    if(toggle){toggle.setCustomValidity(missing);toggle.setAttribute('aria-describedby',incomplete.id);}
    if(!enabled){delete line.settings?.[kind];return;}
    (line.settings??={})[kind]={groups,combinations:rows};
    const maximum=line.numbers.max?.value;
    rows.forEach((row,i)=>{
      const total=row.reduce((sum,n)=>sum+n,0),duplicate=rows.findIndex(other=>other.every((n,j)=>n===row[j]));
      const message=!Number.isFinite(total)?'Enter a count for each group.'
        :total===0?'This combination needs no one; add a count.'
        :duplicate<i?`Same as combination ${duplicate+1}.`
        :maximum!=null&&total>maximum?`Needs ${plural(total,'person','people')}; the line’s maximum is ${maximum}.`:'';
      errors[i].textContent=message;errors[i].hidden=!message;
      inputs[i][0]?.setCustomValidity(message);
      if(message)inputs[i][0]?.setAttribute('aria-invalid','true');else inputs[i][0]?.removeAttribute('aria-invalid');
    });
  }
  draw();
  return {root,sync};
}
