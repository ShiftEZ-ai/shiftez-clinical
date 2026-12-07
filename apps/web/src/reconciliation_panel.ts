import {sessionChanged} from './api.js';
import {
  conflictDetail,conflictReasonLabel,factActionLabel,factKindLabel,factText,factWhen,
  placementChangeLabel,placementPeople,readInputChanges,readReconciliationPage,
  RECONCILIATION_PAGE_SIZE,type ReconciliationPage,type ReconciliationSection,
} from './autoschedule_result.js';
import {
  badge,button,collator,departmentTimeZone,el,empty,formatDay,PAGE_WHY,plural,readFailed,table,
  type Child,type Tone,
} from './dom.js';
import {skeleton} from './loading.js';
import {dockPanel} from './side_panel.js';
import {collectionToolbar,conditionFilter,holds,joinFilter,type FilterState,type SortValue} from './table_view.js';
import type {Row} from './types.js';

export type ReconciliationSource='reconciliation'|'input_changes';

export interface ReconciliationPanelOptions{
  jobId:string;
  section:ReconciliationSection;
  source:ReconciliationSource;
  job:Row;
  person:(id:string)=>string;
  session:(id:string)=>string;
  pageSize?:number;
}

const ACTION_TONES:Record<'Added'|'Changed'|'Removed',Tone>={Added:'info',Changed:'warn',Removed:'neutral'};

/** Docked paged collection panel for Auto-schedule reconciliation receipts and pre-Apply input changes. */
export function openReconciliationPanel(o:ReconciliationPanelOptions){
  const isFacts=o.section==='changed_facts';
  const title=isFacts?'What changed since this run':'Omitted placements';
  const noun:[string,string]=isFacts?['change','changes']:['omitted placement','omitted placements'];
  const pageSize=Math.max(1,Math.min(100,o.pageSize??RECONCILIATION_PAGE_SIZE));
  const zone=departmentTimeZone();
  const result:Row=o.job.result||{};

  dockPanel({key:'reconciliation-receipt',className:'reconciliation-panel',title,width:680,build:({body,setHead})=>{
    let activeSource:ReconciliationSource=o.source;
    let rows:Row[]=[],total=0,offset=0,step=pageSize,hasMore=false,token=0;
    let query='',filterState:FilterState={filters:{},conditions:null},sort:SortValue=null;
    let refilter:((fields?:boolean)=>void)|null=null;

    const sessionLabel=(c:Row)=>{
      const known=c.shift_id?o.session(String(c.shift_id)):'';
      if(known)return known;
      if(c.launch?.start)return formatDay(String(c.launch.start),zone,true);
      return c.bundle_id?String(c.bundle_id):'—';
    };
    const rowView=(row:Row)=>{
      if(isFacts){
        const summary=factText(row,o.person),kind=factKindLabel(row),action=factActionLabel(row),when=factWhen(row,zone);
        return {summary,kind,action,whenText:when.text,whenMono:when.mono,
          search:[summary,kind,action,when.text].join(' ').toLowerCase(),
          facets:{kind:[kind],action:[action]} as Record<string,string[]>};
      }
      const people=placementPeople(row,result,o.person).join(', ')||'—';
      const session=sessionLabel(row),change=placementChangeLabel(row);
      const reason=conflictReasonLabel(row),detail=conflictDetail(row);
      return {people,session,change,reason,detail,
        search:[people,session,change,reason,detail].join(' ').toLowerCase(),
        facets:{reason:[reason],change:[change]} as Record<string,string[]>};
    };

    const distinct=(key:string,fallback:string[]=[])=>{
      const counts=new Map<string,number>();
      for(const v of fallback)counts.set(v,0);
      for(const r of rows)for(const v of rowView(r).facets[key]||[])counts.set(v,(counts.get(v)||0)+1);
      return [...counts.entries()].sort((a,b)=>collator.compare(a[0],b[0]))
        .map(([value,n])=>({value,label:value,hint:n?String(n):undefined}));
    };
    const fieldLabel=(k:string)=>({kind:'Kind',action:'Action',reason:'Why left out',change:'Change'}[k]||k);
    const clearAll=()=>{
      query='';filterState={filters:{},conditions:null};
      if(bar.search)bar.search.value='';
      bar.sync();
    };

    const bar=collectionToolbar({
      label:isFacts?'Changed facts':'Omitted placements',
      search:{
        value:query,
        label:isFacts?'Search changes':'Search omitted placements',
        placeholder:isFacts?'Person, kind or detail':'Person, session or reason',
        onInput:q=>{query=q;},
        apply:()=>draw(),
      },
      filter:conditionFilter({
        label:fieldLabel,
        fields:()=>isFacts
          ?[{key:'kind',label:'Kind',choices:distinct('kind')},{key:'action',label:'Action',choices:distinct('action',['Added','Changed','Removed'])}]
          :[{key:'reason',label:'Why left out',choices:distinct('reason')},{key:'change',label:'Change',choices:distinct('change',['Add','Remove','Replace'])}],
        get:()=>filterState,
        set:next=>{filterState=next;draw();},
        watch:fn=>{refilter=fn;},
      }),
      sort:{
        options:isFacts
          ?[{key:'summary',label:'What changed'},{key:'kind',label:'Kind'},{key:'action',label:'Action'}]
          :[{key:'people',label:'Person'},{key:'session',label:'Session'},{key:'reason',label:'Why left out'}],
        value:()=>sort,
        set:next=>{sort=next;draw();},
      },
    });

    const content=el('div',{class:'reconciliation-content'});
    const pager=el('div',{class:'dt-pager'});
    body.append(bar.root,content,pager);

    const draw=()=>{
      const needle=query.trim().toLowerCase();
      const tree=joinFilter(filterState.filters,filterState.conditions);
      const decorated=rows.map(row=>({row,view:rowView(row)}));
      let shown=decorated.filter(({view})=>{
        if(needle&&!view.search.includes(needle))return false;
        if(tree&&!holds(tree,field=>view.facets[field]||[]))return false;
        return true;
      });
      if(sort){
        const [key,dir]=sort,sign=dir==='asc'?1:-1;
        shown=[...shown].sort((a,b)=>collator.compare(String((a.view as Record<string,unknown>)[key]||''),String((b.view as Record<string,unknown>)[key]||''))*sign);
      }
      bar.shown(shown.length,rows.length,noun);
      bar.sync();
      if(!rows.length){
        content.replaceChildren(empty(isFacts?'No changes recorded':'No omitted placements','',null,'check'));
      }else if(!shown.length){
        content.replaceChildren(empty(`No matching ${noun[1]}`,'Nothing on this page matches your search or filters.',
          button('Show all',()=>{clearAll();draw();},'secondary small'),'search'));
      }else if(isFacts){
        const headers:Child[]=['What changed','Kind','Action','When'];
        const tableRows:Child[][]=shown.map(({view})=>{
          const v=view as {summary:string;kind:string;action:'Added'|'Changed'|'Removed';whenText:string;whenMono:boolean};
          return [
            el('strong',{},v.summary),
            v.kind,
            badge(v.action,ACTION_TONES[v.action]),
            v.whenText?el('span',{class:v.whenMono?'mono':'muted'},v.whenText):el('span',{class:'muted'},'—'),
          ];
        });
        content.replaceChildren(table(headers,tableRows));
      }else{
        const headers:Child[]=['Person','Session','Change','Why left out'];
        const tableRows:Child[][]=shown.map(({view})=>{
          const v=view as {people:string;session:string;change:string;reason:string;detail:string};
          return [
            el('strong',{},v.people),
            v.session,
            v.change,
            el('span',{},v.reason,v.detail?el('small',{class:'reconciliation-detail'},v.detail):''),
          ];
        });
        content.replaceChildren(table(headers,tableRows));
      }
      paintPager(false);
    };

    const paintPager=(loading:boolean)=>{
      if(!total||(!offset&&!hasMore)){pager.replaceChildren();return;}
      const from=offset+1,to=Math.min(offset+rows.length,total);
      const prev=button('Previous',()=>void load(Math.max(0,offset-step),'prev'),'secondary small',{disabled:loading||offset===0,why:PAGE_WHY.first});
      const next=button('Next',()=>void load(offset+step,'next'),'secondary small',{disabled:loading||!hasMore,why:PAGE_WHY.last});
      pager.replaceChildren(el('span',{class:'muted',role:'status'},`${from}–${to} of ${total}`),prev,next);
    };

    const load=async(nextOffset:number,fromControl?:'prev'|'next'):Promise<void>=>{
      const mine=++token;
      paintPager(true);
      content.replaceChildren(isFacts?skeleton('table','Loading changes…'):skeleton('table','Loading omitted placements…'));
      try{
        let page:ReconciliationPage=activeSource==='input_changes'
          ?await readInputChanges(o.jobId,nextOffset,pageSize)
          :await readReconciliationPage(o.jobId,o.section,nextOffset,pageSize);
        if(mine!==token||!body.isConnected)return;
        if(activeSource==='reconciliation'&&isFacts&&nextOffset===0&&page.receipt_id==null&&page.total===0&&!o.job.reconciliation?.id){
          activeSource='input_changes';
          page=await readInputChanges(o.jobId,nextOffset,pageSize);
          if(mine!==token||!body.isConnected)return;
        }
        rows=page.rows;
        total=page.total;
        offset=page.offset;
        step=Math.max(1,page.limit||pageSize);
        hasMore=page.has_more;
        setHead(title,plural(total,noun[0],noun[1]));
        draw();
        refilter?.(true);
        if(fromControl){
          const buttons=[...pager.querySelectorAll<HTMLButtonElement>('button')];
          const preferred=buttons[fromControl==='prev'?0:1],other=buttons[fromControl==='prev'?1:0];
          const focusTarget=(preferred&&!preferred.disabled?preferred:other&&!other.disabled?other:content.querySelector<HTMLElement>('.table-scroll'))||null;
          focusTarget?.focus({preventScroll:true});
        }
      }catch(error){
        if(mine!==token||!body.isConnected||sessionChanged(error))return;
        pager.replaceChildren();
        content.replaceChildren(readFailed(isFacts?'the changes':'the omitted placements',error,()=>void load(nextOffset)));
      }
    };

    void load(0);
  }});
}
