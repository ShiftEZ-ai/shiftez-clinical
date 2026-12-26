"""A session changed since the rota's last check never looks fine: every layout of the Schedule, its side panel, its
totals and its paper show the clock and none of the old result. When the new check ends without an answer the clock
stays, says so, and what had to be fixed shows again. Real compiled client; the layouts come from the code, so a new
one is not forgotten."""
import json
from pathlib import Path
import re
import subprocess

import pytest

from packages.domain import schedule_export as files
from packages.domain.validation import ENGINE_VERSION, check_contracts
from .test_print_paper_layout_defects import PRINT_DOM

SRC = Path(__file__).resolve().parents[1] / 'apps' / 'web' / 'src'
OLD = 'Rest is 3 h short'

SETUP = """
  N.prototype.contains=function(n){for(;n;n=n.parentElement)if(n===this)return true;return false;};
  if(!('placeholder' in N.prototype))Object.defineProperty(N.prototype,'placeholder',{get(){return this.getAttribute('placeholder')||'';}});
  const {drawLayout}=lay,{dimensions}=wd,{scheduleDefaults}=wv;
  const days=['2026-10-05','2026-10-06'],at=(d,h)=>`${d}T${String(h).padStart(2,'0')}:00:00Z`;
  const staff=['a','b','c'].map(x=>({id:x,revision:1,active:true,display_name:`Staff ${x.toUpperCase()} Example`,short_code:'S'+x.toUpperCase(),tags:[]}));
  const shift=(id,day,h,p)=>({id,workspace_id:'w',assignment_type_id:'t-'+id,type_snapshot:{name:'Duty '+id,short_code:id,definition:{}},service_ids:['sv-'+id],location_id:'l',start:at(day,h),end:at(day,h+3),
    participants:[{id:'on-'+id,person_id:p,start:at(day,h),end:at(day,h+3),participation:'staff'}]});
  // Changed: one had something to fix, one was fine. Unchanged: one that is fine.
  const shifts=[shift('broke',days[0],8,'a'),shift('fine',days[0],12,'b'),shift('same',days[1],8,'c')];
  const ctx={me:{identity_id:'i',person_id:null,organisation:{timezone:'UTC',week_start:0,input_revision:1,availability_revision:1},department:{}},permits:()=>false,navigate(){},
    catalogues:{people:staff,assignment_types:shifts.map(s=>({id:s.assignment_type_id,name:s.type_snapshot.name,short_code:s.id,definition:{}})),services:shifts.map(s=>({id:s.service_ids[0],name:'Clinic '+s.id})),
      locations:[{id:'l',name:'Room'}],categories:[],memberships:[],rotation_types:[],programmes:[],programme_memberships:[]}};
  const full=id=>({shift_id:id,status:'covered',required:1,places_needed:1,places_filled:1,places_open:0,scheduled:1,available_eligible:1});
  const data={workspace:{id:'w',name:'Draft',revision:2,status:'draft',starts_on:days[0],ends_on:'2026-10-07',validation:{findings:[{code:'REST_SHORT',severity:'error',message:input.old,person_id:'a',shift_id:'broke'}],
    coverage:shifts.map(s=>full(s.id)),...(input.changed?{scope:'command_changes',stale_since:at(days[0],1),stale_shift_ids:['broke','fine']}:{})}},shifts,wishes:[],leave:[]};
  if(input.never)data.workspace.validation=null;
  // One edit of a rota nobody checked: what planning.py defer_complete_check stores, with the empty fingerprint of no whole check.
  if(input.edited)data.workspace.validation={scope:'command_changes',fingerprint:'',findings:[],coverage:[],stale_since:at(days[0],1),stale_shift_ids:['broke'],counted_shift_ids:[]};
  // Two days before the draft: a publication covers the second alone, with one session.
  const drawnDays=input.around?['2026-10-03','2026-10-04',...days]:days;
  if(input.around){Object.assign(data,{context:true,published:[['2026-10-04',days[0]]]});shifts.push({...shift('issued','2026-10-04',8,'b'),context:true,...(input.around==='away'?{absence_reports:[{person_id:'b',status:'approved'}]}:{})});}
  if(input.locked)shifts[0].locked=true;
  if(input.closed)shifts[0].cancelled=true;
  // What the Schedule's own views draw for published paper.
  if(input.published){data.workspace.status='published';Object.assign(data,sp.publishedPaper(data,true));shifts.splice(0,shifts.length,...data.shifts);}
  if(input.absent)shifts[0].absence_reports=[{person_id:input.absent===true?'a':input.absent,status:'approved'}];
  // Leave recorded after the last check: the session itself says it, no finding does.
  if(input.away){shifts[0].double_booking_conflicts=[{shift_id:'broke',person_id:'a',person_name:'Staff A Example',code:input.away==='rotation'?'EXTERNAL_ROTATION':'UNAVAILABLE',date:days[0],session_name:'Duty broke',label:'Unavailable',start:shifts[0].start,end:shifts[0].end}];if(data.workspace.validation)data.workspace.validation.findings=[];
    if(input.away==='spare')shifts[0].participants.push({id:'on-broke-c',person_id:'c',start:shifts[0].start,end:shifts[0].end,participation:'staff'});}
  if(input.booked){if(data.workspace.validation)data.workspace.validation.findings=[];(shifts[0].double_booking_conflicts||=[]).push({shift_id:'broke',person_id:'a',code:'TIME_OVERLAP',date:days[0],start:shifts[0].start,end:shifts[0].end,person_name:'Staff A Example',session_name:'Duty broke',other_shift_id:'else',other_session_name:'Elsewhere'});}
  // Two people fill a Month cell; what the session still lacks stands behind its "+N".
  if(input.role){shifts[0].participants.push({id:'on-broke-c',person_id:'c',start:shifts[0].start,end:shifts[0].end,participation:'staff'});data.workspace.validation.findings=[];
    Object.assign(data.workspace.validation.coverage[0],{status:'gap',required:2,places_needed:2,places_filled:2,places_open:0,scheduled:2,available_eligible:2});}
  if(input.short){data.workspace.validation.findings=[{code:'SUPERVISION_GAP',severity:'error',message:'No supervisor',shift_id:'broke'}];Object.assign(data.workspace.validation.coverage[0],{status:'gap',places_filled:0,places_open:1});
    if(input.short==='and a pairing')data.workspace.validation.findings.push({code:'SUPERVISION_PAIRING',severity:'error',message:'Not together',shift_id:'broke'});
    if(input.short==='and a rule')data.workspace.validation.findings.push({code:'REST_SHORT',severity:'error',message:input.old,person_id:'a',shift_id:'broke'});}
  // The two changed sessions with cover of their own: numbers no other session here has.
  if(input.cover){const [need,on]={open:[3,1],filled:[3,3],over:[2,3]}[input.cover],v=data.workspace.validation;v.findings=[];
    for(const s of shifts.slice(0,2)){s.participants=staff.slice(0,on).map(p=>({id:s.id+p.id,person_id:p.id,start:s.start,end:s.end,participation:'staff'}));
      Object.assign(v.coverage.find(r=>r.shift_id===s.id),{status:on<need?'gap':'covered',required:need,places_needed:need,places_filled:Math.min(need,on),places_open:Math.max(0,need-on),scheduled:on,available_eligible:on});}
    if(input.counted)v.counted_shift_ids=['broke','fine'];
    if(input.gap)v.findings=[{code:'COVERAGE_GAP',severity:'error',message:'Too few people',shift_id:'broke',start:shifts[0].start,end:shifts[0].end}];}
  pr.setCheckEnded?.(id=>id==='w'&&!!input.ended);
  const hooks={name:pl.displayName,code:p=>p?.short_code||'',details(){},view(){},menu:()=>[],refresh(){},selected:new Set(),editable:true,dnd:n=>n,checkEnded:()=>!!input.ended};
  const period={unit:'week',days:drawnDays,page:0,has_previous:false,has_next:false},host=()=>dom.el('div',{});
  const lookOf=(more)=>Object.assign(scheduleDefaults(),{bench:{on:'off'}},more);
  const other=(more,extra={})=>{const view=lookOf(more),at=host(),named=pl.displayName,dims=dimensions({catalogues:ctx.catalogues,data,times:[],zone:'UTC',name:named,test:()=>true},view);
    drawLayout(at,{ctx,data,sessions:wb.keptSessions({view,dims},shifts),only:{open:pw.weekView.onlyOpen,fix:pw.weekView.onlyIssues},days:drawnDays,today:days[0],zone:'UTC',weekStart:0,view,dims,legend:dom.legend('Key'),name:named,open(){},go(){},change(){},hooks,...extra});return at;};
  const source={id:'w',kind:'draft',name:'Draft',status:'draft',starts_on:days[0],ends_on:'2026-10-07',checked:true},entry=(n,wait)=>({source:'w',sessions:n,errors:0,warnings:0,sessions_to_fix:0,places_needed:n,places_filled:n,places_open:0,issue:null,...(wait?{sessions_waiting:wait}:{})});
  const year=show=>other({layout:'year',range:'year',yearShow:show},{year:{of:2026,days:{sources:[source],days:{[days[0]]:[entry(2,input.changed?2:0)],[days[1]]:[entry(1,0)]}},drafts:['w'],checks:true}});
  const grid=axes=>{const n=sg.scheduleGrid(ctx,data,shifts,days,{rows:'person',columns:'day',group:'rank',subgroup:'none',cells:'names',...axes},0,hooks);return n;};
  const view=layout=>{const at=host();const n=pt.scheduleView(ctx,at,data,{},layout,'week',0,()=>{},hooks,period);if(n)at.append(n);return at;};
  const paper=mode=>{pw.weekView.forPrint=true;try{const at=host();at.append(...[sp.renderSchedulePrint(sp.buildPrintData(ctx,data,{mode,days,weekStart:0,label:{parts:['full'],honorific:'dr'},tallies:true}))].flatMap(r=>[r.root,r.legend]));return at;}finally{pw.weekView.forPrint=false;}};
  if(input.only)pw.weekView[input.only]=true;
  const DRAW={
    grid:()=>pw.weekGrid(ctx,data,shifts,period,()=>{},hooks),todayMonth:()=>pw.weekGrid(ctx,data,shifts,{...period,unit:'month',label:'2026-10-01'},()=>{},hooks),matrix:()=>other({layout:'grid',rows:'type',columns:'day'}),matrixCounts:()=>other({layout:'grid',rows:'type',cells:'counts'}),
    peopleToday:()=>pp.peopleTimeline(ctx,data,shifts,hooks,false,days),people:()=>grid({}),peopleCodes:()=>grid({cells:'codes'}),peopleCounts:()=>grid({rows:'type',group:'none',cells:'counts'}),
    ...Object.fromEntries([['listSheet',()=>DRAW.list()],['coverageSheet',()=>DRAW.todayCoverage()],['countsSheet',()=>DRAW.peopleCounts()]].map(([k,draw])=>[k,()=>{pw.weekView.forPrint=true;hooks.fresh=!input.dated;try{return draw();}finally{pw.weekView.forPrint=false;delete hooks.fresh;}}])),
    hours:()=>other({layout:'hours',range:'day'}),month:()=>other({layout:'month',range:'month'}),monthDiff:()=>other({layout:'month',range:'month',monthShow:'diff'}),monthMarks:()=>other({layout:'month',range:'month',monthShow:'marks'}),
    monthPaper:()=>other({layout:'month',range:'month'},{paper:true}),coverage:()=>other({layout:'coverage'}),coveragePaper:()=>other({layout:'coverage'},{paper:true}),board:()=>other({layout:'board'}),boardStatus:()=>other({layout:'board',columns:'status'}),
    openOnTrouble:()=>other({layout:'coverage',group:'service',open:'trouble',flipped:input.flipped||[]}),
    boardPaper:()=>other({layout:'board'},{paper:true}),year:()=>year('fix'),yearFill:()=>year('fill'),list:()=>view('list'),todayCoverage:()=>view('coverage'),
    agenda:()=>pw.dayAgenda(ctx,shifts,period,()=>{},hooks,{data}),day:()=>sch.dayTimeline(ctx,data,shifts,period,()=>{},hooks,()=>{},host()).root,
    panel:()=>pw.sessionSummary(ctx,shifts[0],{rota:'w',validation:data.workspace.validation,name:id=>id,fresh:true}),weekPaper:()=>paper('week'),monthPrint:()=>paper('month'),
    compare:()=>{const at=host();sc.compareLayout(at,{mine:{name:'Mine',data},other:{name:'Other',data},mode:'side',only:false,zone:'UTC',days,period:'this week',setMode(){},setOnly(){},close(){},draw(){}});return at;},
  };
"""
LAYOUTS = ['grid', 'matrix', 'matrixCounts', 'people', 'peopleCodes', 'peopleCounts', 'hours', 'month', 'monthDiff', 'monthMarks',
           'monthPaper', 'coverage', 'coveragePaper', 'board', 'boardStatus', 'boardPaper', 'year', 'yearFill', 'list', 'todayCoverage',
           'agenda', 'day', 'panel', 'weekPaper', 'monthPrint', 'compare', 'todayMonth']
READ = """
  const out={};
  if(input.data)out.data={shift:shifts[0],validation:data.workspace.validation};
  for(const name of input.layouts){const root=dom.el('div',{});try{root.append(DRAW[name]());}catch(e){out[name]={error:String(e.stack||e).slice(0,600)};continue;}
    const all=[...root.querySelectorAll('*')],said=[root.textContent,...all.flatMap(n=>[n.getAttribute?.('aria-label'),n.getAttribute?.('data-tip'),n.dataset?.tip])].filter(Boolean).join(' | ');
    out[name]={badges:root.querySelectorAll('.badge').map(n=>n.textContent),groups:Object.fromEntries(root.querySelectorAll('.wl-cover-group').map(n=>[n.querySelector('b').textContent,n.getAttribute('aria-expanded')])),...(input.around?{names:all.map(n=>n.getAttribute?.('aria-label')).filter(Boolean)}:{}),grey:root.querySelectorAll('.wl-ctx,.sd-ctx').length,clocks:root.querySelectorAll('.wk-pending').length,said,bars:root.querySelectorAll('.wk-bar').length,marks:root.querySelectorAll('.iss-mark').length,fine:root.querySelectorAll('.wl-okay').length,locks:root.querySelectorAll('.wl-lock,.wk-lock').length,
      cells:root.querySelectorAll('.wl-cell').map(n=>n.getAttribute('aria-label')),heads:root.querySelectorAll('.wl-dh').map(n=>[!!n.querySelector('.wl-dh-top .wl-fix'),!!n.querySelector('.wl-dh-row .wl-fix')]),
      kept:['broke','fine','same'].filter(id=>said.includes('Duty '+id)||said.includes('Clinic '+id)||all.some(n=>(n.dataset?.session||'').split(' ').includes(id))),ok:root.querySelectorAll('.wl-yc').filter(n=>n.classList.contains('ok')).length};}
  return out;
"""


def drawn(client_modules, layouts=LAYOUTS, **state):
    names = {'dom': 'dom', 'pl': 'person_label', 'pw': 'planner_week', 'sp': 'schedule_print', 'sg': 'schedule_grid', 'pt': 'planner_tools', 'pp': 'planner_people',
             'sch': 'schedule', 'pr': 'planner_logic', 'sc': 'schedule_compare', 'lay': 'schedule_layouts', 'wd': 'wb_dims', 'wv': 'wb_view', 'wb': 'wb_schedule'}
    imports = '\n'.join(f'const {name}=await import({json.dumps((client_modules / f"{file}.js").as_uri())});' for name, file in names.items())
    script = f'{PRINT_DOM}\n{imports}\nconst input=JSON.parse(process.argv[1]);const got=(()=>{{{SETUP}{READ}}})();console.log(JSON.stringify(got));process.exit(0);'
    run = subprocess.run(['node', '--input-type=module', '-e', script,
                          json.dumps({'old': OLD, 'layouts': layouts, 'changed': False, 'ended': False, **state})], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr[-3000:]
    return json.loads(run.stdout)


@pytest.fixture(scope='module')
def never(client_modules):
    return drawn(client_modules, never=True)


@pytest.fixture(scope='module')
def edited(client_modules):
    return drawn(client_modules, edited=True)


@pytest.fixture(scope='module')
def states(client_modules):
    return {'checked': drawn(client_modules), 'checking': drawn(client_modules, changed=True), 'ended': drawn(client_modules, changed=True, ended=True)}


def test_the_test_knows_every_layout_of_the_schedule():
    """A layout added to the view, or to today's page, is drawn here too before it can ship."""
    view = (SRC / 'wb_view.ts').read_text(encoding='utf-8')
    kinds = set(re.findall(r"'(\w+)'", re.search(r"^  layout:((?:'\w+'\|?)+);", view, re.M).group(1)))
    assert kinds <= set(LAYOUTS), kinds - set(LAYOUTS)


# Every line that reads a check's findings or coverage itself, not through planner_logic's findingsNow and coverageNow.
READS_ITSELF = {
    'planner_logic.ts': {'const all=(v.findings||[])': 'the shared rule itself'},
    'edit_delta.ts': {'d.validation.findings': "a finished check's own answer", 'd.validation.coverage': "a finished check's own answer",
                      'replaceScoped(old.findings': 'keeps the stored check, shows nothing', 'replaceScoped(old.coverage': 'keeps the stored check, shows nothing',
                      ':patchCommittedCoverage(held,old.coverage': 'keeps the stored check, shows nothing'},
    'draft_impact.ts': {'result.validation?.findings': 'a trial of a change, not the stored check', 'Array.isArray(v.findings)': 'a trial of a change, not the stored check',
                        'check.findings||[],changes': 'a trial of a change, not the stored check', 'preview.validation.findings': 'a trial of a change, not the stored check'},
    'rule_review.ts': {'c.validation?.findings': 'a trial of a rule, not the stored check', 'result?.checks?.proposed?.validation?.findings': 'a trial of a rule, not the stored check'},
    'findings.ts': {'of (check.findings||[])': 'only a complete, current check', 'of (check.coverage||[])': 'only a complete, current check'},
    'issues.ts': {'of (w.validation?.findings||[])': 'the Fix list page: until the check is current it says "needs checking" and offers no action'},
    'planner_week.ts': {'sortedFindingSignatures(fresh.findings)': "one candidate's findings, just asked for", 'return workspace.validation.findings as Row[]': 'read from the server for the save, never drawn', 'latestW.validation.findings as Row[]': 'read from the server for the save, never drawn'},
    'app.ts': {"v?.scope!=='command_changes'": 'only a complete, current check', 'const short:Partial<SessionSummary>[]': "the footer's counts, which say they are from the last check",
               'errorRows=(v.findings as Row[])': "the footer's counts, which say they are from the last check", 'const advisory=(v.findings as Row[])': "the footer's counts, which say they are from the last check",
               'r.validation?.findings||[]': 'an auto-schedule proposal', 'r.validation?.coverage||[]': 'an auto-schedule proposal', 'result.validation?.findings||[]': 'an auto-schedule proposal'},
}


def reads_itself():
    """Lines reading `.findings` or `.coverage` of a check: named validation, or a name given one in that file."""
    for path in sorted(SRC.glob('*.ts')):
        if path.name == 'generated.ts':
            continue
        text = path.read_text(encoding='utf-8')
        names = {'validation', 'v', 'check', *re.findall(r"\b(\w+)(?::[\w.|<>\[\]]+)?=[^=;,]*\bvalidation\b(?!\)?[?!]*\.)", text)}
        found = re.compile(rf"\b(?:{'|'.join(map(re.escape, sorted(names)))})\)?[?!]*\.(?:findings|coverage)\b(?![?!]*\.(?:rows|columns|length))")
        for number, line in enumerate(text.splitlines(), 1):
            if found.search(line):
                yield path.name, number, line


def test_every_reader_of_a_check_goes_through_the_shared_rule():
    used, past = set(), []
    for name, number, line in reads_itself():
        whys = [part for part in READS_ITSELF.get(name, {}) if part in line]
        used |= {(name, part) for part in whys}
        if not whys:
            past.append(f'{name}:{number} {line.strip()[:140]}')
    assert not past, past
    assert used == {(name, part) for name, parts in READS_ITSELF.items() for part in parts}  # an exception no longer needed goes


@pytest.mark.parametrize('layout', LAYOUTS)
def test_a_session_changed_since_its_check_never_looks_fine(states, layout):
    checked, checking, ended = (states[k][layout] for k in ('checked', 'checking', 'ended'))
    for state in (checked, checking, ended):
        assert 'error' not in state, state
    assert checked['clocks'] == 0 and 'Checking' not in checked['said'], checked['said'][:600]
    waits = r'checking|being checked|not checked'
    assert re.search(waits, checking['said'], re.I), checking['said'][:600]
    # The old result is gone while the new one is on its way: neither its words nor its mark.
    assert OLD not in checking['said'] and checking['marks'] == 0 and checking['fine'] == 0, checking
    if layout == 'panel':
        assert 'Covered' in checked['said'] and 'Covered' not in checking['said'] + ended['said'], (checking, ended)
    # No answer came: the clock stays and says so.
    assert re.search(r'not checked', ended['said'], re.I) and not re.search('checking|being checked', ended['said'], re.I), ended['said'][:600]
    assert ended['clocks'] == checking['clocks'], (checking, ended)
    if OLD in checked['said'] or checked['marks']:
        assert OLD in ended['said'] or ended['marks'], ended['said'][:600]  # what had to be fixed shows again


def test_published_paper_takes_nothing_from_a_check_that_no_longer_holds(client_modules):
    """publishedPaper hands the views a check of its own making: what the shared rule holds back stays held back in it."""
    sheets = ['listSheet', 'monthPaper', 'coveragePaper', 'boardPaper', 'panel']
    now, checking, ended, never = (drawn(client_modules, sheets, published=True, **state) for state in ({}, {'changed': True}, {'changed': True, 'ended': True}, {'never': True}))
    covered = [state['listSheet']['badges'].count('Covered') for state in (now, checking, ended, never)]
    # Of three sessions one had something to fix, so two are covered; that one and one of the two were changed since.
    assert covered == [2, 1, 1, 0], covered
    assert 'Covered' in now['panel']['said'] and all('Covered' not in state['panel']['said'] for state in (checking, ended, never))
    for sheet in sheets:
        assert OLD not in checking[sheet]['said'] and checking[sheet]['fine'] == 0, (sheet, checking[sheet])


# The numbers of the changed sessions alone, and any total they are in.
OLD_PLACES = r'\b\d+/[2-7]\b|\b\d+ of [2-7] places|\+ ?[24]\b|\b[24] open|overfilled'


@pytest.fixture(scope='module')
def covered(client_modules):
    kept = {}

    def state(cover, name):
        given = {'checked': {}, 'checking': {'changed': True}, 'counted': {'changed': True, 'counted': True}, 'ended': {'changed': True, 'ended': True},
                 'counted, then ended': {'changed': True, 'counted': True, 'ended': True}}[name]
        if (cover, name) not in kept:
            kept[cover, name] = drawn(client_modules, [x for x in LAYOUTS if not x.startswith('year')], cover=cover, **given)
        return kept[cover, name]
    return state


@pytest.mark.parametrize('layout', [x for x in LAYOUTS if not x.startswith('year')])
def test_places_of_a_changed_session_are_only_what_is_known_after_the_change(covered, layout):
    """Open places counted after the change stand beside the clock; old ones come back only when the check ended without an
    answer; full or overfilled is never said of a session that waits."""
    def places(cover, name):
        state = covered(cover, name)[layout]
        assert 'error' not in state, state
        assert name == 'checked' or state['clocks'] or layout == 'panel' or re.search('checking|not checked', state['said'], re.I), state['said'][:600]
        return re.findall(OLD_PLACES, state['said'])
    for cover in ('open', 'filled', 'over'):
        assert places(cover, 'checking') == [], cover
    for cover in ('filled', 'over'):
        for name in ('counted', 'ended', 'counted, then ended'):
            assert places(cover, name) == [], (cover, name)
    if places('open', 'checked'):
        for name in ('counted', 'ended', 'counted, then ended'):
            assert places('open', name), name


def test_an_action_waits_for_the_new_check(client_modules):
    """The team lead's role comes from the check's own finding: never from one made before the session changed."""
    script = f"""{PRINT_DOM}
const pw=await import({json.dumps((client_modules / 'planner_week.js').as_uri())}),pr=await import({json.dumps((client_modules / 'planner_logic.js').as_uri())}),bc=await import({json.dumps((client_modules / 'wb_cover.js').as_uri())});
let ended=false;pr.setCheckEnded(()=>ended);
const s={{id:'s',start:'2026-10-05T08:00:00Z',end:'2026-10-05T11:00:00Z',participants:[{{id:'a',person_id:'p'}}],type_snapshot:{{definition:{{}}}}}};
const rota=stale=>({{workspace:{{id:'w',status:'draft',validation:{{findings:[{{code:'LEAD_GAP',severity:'error',shift_id:'s',detail:{{required:1,available:0}}}},{{code:'UNAVAILABLE',severity:'error',shift_id:'s',person_id:'p'}}],
  coverage:[{{shift_id:'s',status:'gap',required:1,available_eligible:1,places_needed:1,places_filled:1,places_open:0}}],...(stale?{{stale_shift_ids:['s'],counted_shift_ids:['s']}}:{{}})}}}},shifts:[s]}});
const says=stale=>{{const d=rota(stale);return [pw.roleGap(d,'s',pw.coverOf(d).get('s')),pw.joinsAsLead(d.workspace,'s',{{can_lead:true}}),pw.resolveQueue(d).length,bc.awayKeys(d,'p').length];}};
const out=[says(false),says(true)];ended=true;out.push(says(true));console.log(JSON.stringify(out));process.exit(0);"""
    run = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr[-2000:]
    checked, checking, ended = json.loads(run.stdout)
    assert checked == ['lead', True, 2, 1]
    assert checking == ['', False, 0, 0]
    # What was missing is said again; choosing a lead asks the server first, and nobody joins as one unasked.
    assert ended == ['lead', False, 2, 1]


@pytest.mark.parametrize('layout', ['grid', 'matrix', 'month', 'coverage', 'coveragePaper', 'board', 'hours'])
def test_a_rota_never_checked_does_not_look_checked(never, layout):
    state = never[layout]
    assert 'error' not in state, state
    assert '0/0' not in state['said'] and not re.search(r'\b0 (people|of)', state['said']), state['said'][:600]  # people are on duty; the numbers are not known
    assert state['bars'] == 0 and state['fine'] == 0, state


@pytest.mark.parametrize('layout', ['grid', 'matrix', 'month', 'coverage', 'coveragePaper', 'board', 'hours'])
def test_one_edit_of_a_rota_never_checked_does_not_make_the_rest_look_checked(edited, layout):
    """The server keeps what the edit met: the sessions it did not touch are as unknown as before."""
    state = edited[layout]
    assert 'error' not in state, state
    assert '0/0' not in state['said'] and not re.search(r'\b0 (people|of)', state['said']), state['said'][:600]
    assert state['bars'] == 0 and state['fine'] == 0, state


def of_day(name, day):
    """Whether a day's button is of this day: "3 Oct 2026, …", "Sat 3 Oct 2026, …" or, with numbers on it, "Sun 4, 1/1: 4 Oct 2026, …"."""
    return re.match(rf'(?:[A-Z][a-z]{{2}} )?(?:{day}, [^:]*: )?{day} Oct 2026', name)


def test_a_day_around_a_draft_is_published_only_where_a_publication_covers_it(client_modules):
    """Every layout with days asks the one rule (planner_logic publishedOn): the day before the publication belongs to no
    rota, and the published day never reads as empty."""
    got = drawn(client_modules, ['grid', 'matrix', 'month', 'coverage', 'coveragePaper'], around=True)
    for layout, state in got.items():
        assert 'error' not in state, state
        nobody, issued = ([n for n in state['names'] if of_day(n, day)] for day in (3, 4))
        if layout != 'matrix':  # its heads name the day alone; the card and the key say the rest
            assert nobody and all('outside this rota' in n for n in nobody[:1]) and not any('published' in n for n in nobody), (layout, nobody)
            assert any('published, read-only' in n for n in issued), (layout, issued)
            assert not any('outside this rota' in n for n in issued), (layout, issued)
        assert state['grey'], layout
    for layout in ('month', 'coverage', 'coveragePaper'):
        head = next(n for n in got[layout]['names'] if of_day(n, 4))
        assert '1 session' in head and '0 sessions' not in head, head


def test_coverage_shows_who_is_on_a_published_session_and_leaves_it_out_of_the_drafts_sums(client_modules):
    plain, around = drawn(client_modules, ['coverage'])['coverage'], drawn(client_modules, ['coverage'], around=True)['coverage']
    cell = [c for c in around['cells'] if '4 Oct 2026' in c]
    assert len(cell) == 1 and '1 person, published, read-only' in cell[0], around['cells']
    assert [c for c in around['cells'] if '4 Oct 2026' not in c] == plain['cells']
    assert 'All duties: 3 of 3 places filled' in plain['said'] and 'All duties: 3 of 3 places filled' in around['said'], around['said'][-900:]


def test_a_day_whose_sessions_all_wait_for_their_check_says_no_number(states):
    """"0/0" beside the clock would read as "nobody needed": the numbers of that day are not known."""
    for name in ('checking', 'ended'):
        grid = states[name]['grid']
        assert '0/0' not in grid['said'] and '0 of 0' not in grid['said'], grid['said'][:600]
        assert grid['clocks'], name
    assert '2/2' in states['checked']['grid']['said'] and '1/1' in states['checking']['grid']['said']  # the other day was not touched


def test_a_group_never_closes_over_a_session_that_waits_for_its_check(client_modules):
    """A view that opens the groups with trouble: one opened by hand stays open when its session is edited, and one
    without a known trouble opens while the new check may still find some."""
    said = lambda **state: drawn(client_modules, ['openOnTrouble'], **state)['openOnTrouble']['groups']
    assert said() == {'Clinic broke': 'true', 'Clinic fine': 'false', 'Clinic same': 'false'}
    assert said(flipped=['sv-fine'])['Clinic fine'] == 'true'
    waiting = said(changed=True, flipped=['sv-fine'])
    assert waiting == {'Clinic broke': 'true', 'Clinic fine': 'true', 'Clinic same': 'false'}
    assert said(changed=True) == waiting


@pytest.mark.parametrize('state', [{}, {'changed': True}, {'changed': True, 'ended': True}, {'never': True}], ids=['checked', 'checking', 'ended', 'never'])
def test_every_view_says_who_is_away_without_waiting_for_a_check(client_modules, state):
    """Leave recorded after the last check, while one runs, or on a rota nobody checked: the server sends it with the session."""
    # People names leave from the leave it reads itself (its Leave layer), so it is not asked here.
    views = ['grid', 'matrix', 'hours', 'month', 'board', 'list', 'coverage', 'agenda', 'todayCoverage', 'day', 'panel']
    away = drawn(client_modules, views, away=True, **state)
    for view in views:
        said = away[view].get('said', '')
        assert re.search(r'(away|absent)(?![a-z])|to fix', said, re.I), (view, away[view])
        if view in ('agenda', 'todayCoverage', 'day'):
            assert 'Staff A Example away' in said, (view, said[:400])
        if not state:  # the place that person leaves is open
            assert 'Covered' not in said or view not in ('panel', 'agenda', 'day'), (view, said[:400])
            assert re.search(r'1 open|\+1|0/1|needs cover|to fix', said), (view, said[:400])
    if not state:
        assert '1 open place: a away' in away['panel']['said'], away['panel']['said'][:300]


@pytest.mark.parametrize('state', [{}, {'changed': True}, {'never': True}], ids=['checked', 'checking', 'never'])
@pytest.mark.parametrize('away', [True, 'rotation'], ids=['leave', 'rotation'])
def test_people_marks_a_duty_of_somebody_away_without_waiting_for_a_check(client_modules, away, state):
    """The Leave layer can be off and draws no outside rotation: the duty itself says it, in both looks."""
    views, words = ['peopleToday', 'people', 'peopleCodes'], 'away on another rotation' if away == 'rotation' else 'Unavailable'
    gone, here = drawn(client_modules, views, away=away, **state), drawn(client_modules, views, **state, **({} if state.get('never') else {'cover': 'filled'}))
    for view in views:
        assert words in gone[view].get('said', '') and gone[view]['marks'] > 0, (view, gone[view])
        assert words not in here[view]['said'], view
    absent = drawn(client_modules, views, absent=True, **state)
    for view in views:
        assert 'Reported absent' in absent[view]['said'], (view, absent[view]['said'][:400])


def test_a_published_day_beside_a_draft_names_the_absence_its_head_counts(client_modules):
    away, there = (drawn(client_modules, ['coverage'], around=state)['coverage'] for state in ('away', True))
    assert any('0 people, 1 away, published, read-only' in cell for cell in away['cells']), away['cells']
    # The cell writes who is away; that it is published stands in its name, its day and the key, not under every number.
    assert '1 away' in away['said'] and '· published, read-only' not in away['said'] and '1 to fix' in away['said'], away['said'][:400]
    assert any('1 person, published, read-only' in cell for cell in there['cells']) and ' away' not in there['said'], there['cells']


def test_a_session_with_enough_people_without_the_one_away_stays_covered_and_says_so(client_modules):
    said = drawn(client_modules, ['panel', 'agenda', 'day'], away='spare')
    assert 'Covered, though a is away' in said['panel']['said'], said['panel']['said'][:300]
    assert 'Staff A Example away' in said['agenda']['said'] and '1 open' not in said['agenda']['said'], said['agenda']['said'][:300]
    assert 'Staff A Example away' in said['day']['said'] and '1 open place' not in said['day']['said'], said['day']['said'][:300]


def test_todays_month_marks_a_double_booking_and_its_plus_n_a_missing_role(client_modules):
    plain, booked = (drawn(client_modules, ['todayMonth'], away=False, **state)['todayMonth'] for state in ({'cover': 'filled'}, {'booked': True}))
    assert 'Elsewhere' in booked['said'] and booked['marks'] > 0, booked['said'][:400]
    assert 'Elsewhere' not in plain['said']
    role = drawn(client_modules, ['todayMonth'], role=True)['todayMonth']
    assert 'Needs a skill or supervisor' in role['said'] and role['marks'] > 0, role['said'][:400]


@pytest.mark.parametrize('ended', [False, True])
def test_no_layout_writes_zero_of_zero_where_every_session_waits(client_modules, ended):
    for layout, state in drawn(client_modules, changed=True, ended=ended).items():
        assert '0/0' not in state['said'] and '0 of 0' not in state['said'], (layout, state['said'][:400])


def test_todays_coverage_counts_no_session_as_staffed_without_a_check(client_modules):
    for state in ({'never': True}, {'changed': True}):
        said = drawn(client_modules, ['todayCoverage'], **state)['todayCoverage']['said']
        assert '1 session' in said and ('staffed' not in said if 'never' in state else '1 of 1 sessions' not in said), said[:400]


def test_a_sheet_from_an_old_check_counts_no_places(client_modules):
    """Paper and files have no footer to say "Needs a check". After a rule changed no session is named as changed, and one
    changed session is enough: the List, Coverage and Counts then give no number of places, as every other sheet."""
    sheets, places = ['listSheet', 'coverageSheet', 'countsSheet'], r'\d ?/ ?\d|\d of \d+ places'
    for name, state in drawn(client_modules, sheets).items():
        assert re.search(places, state.get('said', '')), (name, state)
    for old in ({'dated': True}, {'changed': True}, {'never': True}):
        for name, state in drawn(client_modules, sheets, **old).items():
            assert 'error' not in state and not re.search(places, state['said']), (old, name, state)
            assert 'dated' not in old or 'Covered' not in state['said'], (name, state)


def test_a_sheet_counts_only_from_a_check_that_holds(client_modules):
    """The one question behind the sheet's numbers and the line in its heading ("Not checked", "Check out of date")."""
    said = subprocess.run(['node', '--input-type=module', '-e', f"""
import {{paperCounts,hasCheck}} from {json.dumps((client_modules / 'planner_logic.js').as_uri())};
import {{checkWorth}} from {json.dumps((client_modules / 'export_render.js').as_uri())};
const checks=[null,{{}},{{scope:'command_changes',fingerprint:'',stale_shift_ids:['a']}},{{fingerprint:'x',stale_shift_ids:['a']}},{{fingerprint:'x',stale_shift_ids:[]}}];
console.log(JSON.stringify([true,false].map(fresh=>checks.map(validation=>{{const w={{id:'w',status:'draft',validation}},holds=paperCounts(w,fresh);return [holds,checkWorth(hasCheck(w),holds)];}}))));process.exit(0);"""],
                          capture_output=True, text=True, timeout=30)
    assert said.returncode == 0, said.stderr[-2000:]
    none, old = [False, 'Not checked'], [False, 'Check out of date']
    assert json.loads(said.stdout) == [[none, none, none, old, [True, '']], [none, none, none, old, old]]


def test_a_waiting_session_counts_its_people_never_nobody(client_modules):
    """"0" beside the clock would read as nobody on it: its places are not known, its people are."""
    cells = drawn(client_modules, ['coverage'], changed=True)['coverage']['cells']
    assert any('1 person' in cell and 'Checking' in cell for cell in cells) and not any('0 people' in cell for cell in cells), cells


def test_the_list_counts_what_else_is_wrong_after_the_whole_of_what_it_names(client_modules):
    listed = drawn(client_modules, ['list'], absent=True)['list']['said']
    # The two more: the place the absence leaves open and the rule it breaks, counted as every other layout does.
    assert 'Absent · needs cover · 1 more' in listed, listed[:600]


def test_a_coverage_cell_names_every_problem_the_worst_first(client_modules):
    """A double booking beside an open place: both looks say both, in the cell and in its accessible name (QA, #5014)."""
    def said(**state):
        return {view: drawn(client_modules, [view], **state)[view]['said'] for view in ('coverage', 'todayCoverage')}
    for view, text in said(booked=True, cover='open').items():
        assert re.search(r'Double-booked · 2 open', text), (view, text[:900])  # in the cell
        assert re.search(r'1 of 3 places filled, Double-booked, 2 open places|: Double-booked · 2 open 1/3', text), (view, text[:900])  # its name
    for view, text in said(booked=True).items():
        assert 'Double-booked' in text and ' open' not in text, (view, text[:900])
    for view, text in said(booked=True, away=True).items():
        assert '1 away · Double-booked · 1 open' in text, (view, text[:900])


def test_a_locked_session_says_so_in_every_layout(client_modules):
    """Auto-schedule keeps it as it is: the Week's padlock stands on it wherever a layout draws the session; People's
    short codes have it in their name."""
    layouts = ['grid', 'matrix', 'month', 'hours', 'board', 'boardStatus', 'coverage', 'people', 'peopleCodes']
    locked, free = drawn(client_modules, layouts, locked=True), drawn(client_modules, layouts)
    for layout in layouts:
        assert 'error' not in locked[layout], locked[layout]
        assert free[layout]['locks'] == 0, layout
        assert locked[layout]['locks'] == (0 if layout.startswith('people') else 1), layout
        assert re.search(r'\block', locked[layout]['said'], re.I) and not re.search(r'\block', free[layout]['said'], re.I), layout


def test_coverage_names_a_missing_supervisor_beside_the_open_place_and_its_heads_have_room(client_modules):
    said = drawn(client_modules, ['coverage'], short=True)['coverage']
    assert any('Role gap, 1 open place' in cell for cell in said['cells']), said['cells']
    # Two weeks of days leave no room beside the date: what is to fix stands under it, whole.
    assert [True, False] not in said['heads'] and [False, True] in said['heads']


def test_an_empty_check_is_no_check(client_modules):
    """An older server answers {} for a rota without a check, a newer one null: both reads of a rota, whole and short,
    give the page none."""
    script = f"""{PRINT_DOM}
const {{rotaWhole,rotaMeta}}=await import({json.dumps((client_modules / 'api.js').as_uri())});
const read=async v=>(await rotaWhole('w',async()=>({{workspace:{{id:'w',validation:v}},shifts:[]}}))).workspace.validation;
const short=async v=>(await rotaMeta('w',async()=>({{workspace:{{id:'w',validation:v}}}}))).workspace.validation;
console.log(JSON.stringify([await read({{}}),await read({{coverage:[]}}),await read(null),await short({{}}),await short({{valid:true}}),await short(null)]));process.exit(0);"""
    run = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr[-2000:]
    assert json.loads(run.stdout) == [None, {'coverage': []}, None, None, {'valid': True}, None]


# Not narrowed by today's two filters: the panel shows one session, Year asks the server, a comparison shows both rotas whole.
WHOLE = {'panel', 'year', 'yearFill', 'compare'}


@pytest.fixture(scope='module')
def filtered(client_modules):
    return {(only, name): drawn(client_modules, only=only, **given) for only in ('onlyOpen', 'onlyIssues')
            for name, given in {'checked': {}, 'checking': {'changed': True}, 'ended': {'changed': True, 'ended': True}, 'never': {'never': True}}.items()}


@pytest.mark.parametrize('layout', [x for x in LAYOUTS if x not in WHOLE])
def test_a_filter_on_what_a_check_says_keeps_a_session_that_waits_for_it(filtered, layout):
    """Dropped, it would look as if nothing were wrong with it."""
    for (only, name), state in filtered.items():
        assert 'error' not in state[layout], state[layout]
        if name != 'checked':
            if name == 'never' and layout == 'monthDiff':  # lines only for what differs: the days still count every session
                assert '2 sessions' in state[layout]['said'] and '1 session' in state[layout]['said']
                continue
            # No check has read a rota that was never checked: every session waits (today's Day draws the first day alone).
            every = name == 'never' and layout != 'day'
            assert state[layout]['kept'] == ['broke', 'fine', *(['same'] if every else [])], (only, name, state[layout]['said'][:400])
    assert filtered['onlyOpen', 'checked'][layout]['kept'] == []
    assert filtered['onlyIssues', 'checked'][layout]['kept'] == (['broke', 'fine'] if layout == 'day' else ['broke'])  # today's Day has no such filter


def test_every_filter_and_built_in_view_of_the_new_look_keeps_a_waiting_session(client_modules):
    """The filters and the views are the code's own lists, so a new one is asked too."""
    script = f"""{PRINT_DOM}
const url=n=>`{client_modules.as_uri()}/${{n}}.js`,[pr,pl,wd,wv,wb]=await Promise.all(['planner_logic','person_label','wb_dims','wb_view','wb_schedule'].map(n=>import(url(n))));
let ended=false;pr.setCheckEnded(()=>ended);
const shift=(id,h,more={{}})=>({{id,assignment_type_id:'t',type_snapshot:{{name:'Duty',definition:{{}}}},service_ids:['c'],location_id:'l',start:`2026-10-05T${{h}}:00:00Z`,end:`2026-10-05T${{h+2}}:00:00Z`,participants:[{{id:'on-'+id,person_id:'p'}}],...more}});
const shifts=[shift('wrong',10),shift('fine',13),shift('same',16),shift('closed',19,{{closed:true}})];
const rota=stale=>({{workspace:{{id:'w',status:'draft',validation:{{findings:[{{code:'REST_SHORT',severity:'error',message:'x',person_id:'p',shift_id:'wrong'}}],coverage:shifts.slice(0,3).map(s=>({{shift_id:s.id,status:'covered',required:1,places_needed:1,places_filled:1,places_open:0,scheduled:1,available_eligible:1}})),
  ...(stale?{{scope:'command_changes',stale_shift_ids:['wrong','fine','closed']}}:{{}})}}}},shifts}});
const asked=[...wd.STATUS_FILTERS.map(f=>[f.key,{{status:[f.key]}}]),...wv.scheduleBuiltIns(true).filter(b=>b.view.status.length).map(b=>['view '+b.id,b.view]),['all of them',{{status:['breaks','open'],statusMatch:'all'}}]];
const out={{}};for(const [name,part] of asked)for(const [state,stale,over] of [['checked',false,false],['checking',true,false],['ended',true,true],['never',false,false]]){{ended=over;
  const view=Object.assign(wv.scheduleDefaults(),part),dims=wd.dimensions({{catalogues:{{people:[],assignment_types:[],services:[],locations:[]}},data:state==='never'?{{workspace:{{id:'w',status:'draft',validation:null}},shifts}}:rota(stale),times:[],zone:'UTC',name:pl.displayName,test:()=>true}},view),ids=l=>l.map(s=>s.id).sort();
  (out[name]??={{}})[state]=[ids(shifts.filter(dims.matches)),ids(wb.keptSessions({{view,dims}},shifts))];
  view.open='trouble';view.flipped=[];out[name][state].push(dims.isOpen({{key:'g',name:'G',sessions:[shifts[1]]}}));}}
console.log(JSON.stringify(out));process.exit(0);"""
    run = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr[-2000:]
    got = json.loads(run.stdout)
    assert {'breaks', 'open', 'view cover', 'all of them'} <= set(got)
    assert got['breaks']['checked'][:2] == [['wrong'], ['wrong']] and got['open']['checked'][:2] == [[], []]
    for name, states in got.items():
        for state in ('checking', 'ended', 'never'):
            matches, kept, opened = states[state]
            assert matches == kept, (name, state)
            # A lock and overtime are the session's own facts: no check says them.
            assert ({'wrong', 'fine'} <= set(kept)) == (name not in ('locked', 'overtime')), (name, state, kept)
            assert 'closed' not in kept and opened, (name, state)
        assert not states['checked'][2], name


def test_every_filter_on_a_check_asks_the_shared_rule():
    """Each line that narrows sessions by what a check says keeps the waiting ones by the one rule."""
    narrows = re.compile(r'!(?:\w+\.)*only\?*\.(?:open|fix)\|\||!weekView\.only(?:Open|Issues)\|\|')
    lines = [(path.name, number, line) for path in sorted(SRC.glob('*.ts')) for number, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1) if narrows.search(line)]
    assert len(lines) >= 7
    assert not [x[:2] for x in lines if 'waitsForCheck(' not in x[2]]
    # `isStatus` says what is known of a session; a filter asks `keepsStatus`.
    asks = {path.name for path in SRC.glob('*.ts') if re.search(r'\bisStatus\(', path.read_text(encoding='utf-8'))}
    assert asks == {'wb_dims.ts'}


def test_the_list_counts_places_open_beyond_the_one_somebody_away_leaves(client_modules):
    said = {cover: drawn(client_modules, ['list'], absent=True, cover=cover)['list']['said'] for cover in ('open', 'filled')}
    assert 'Absent · needs cover · 1 more' in said['open'], said['open'][:600]
    assert 'Absent · needs cover' in said['filled'] and ' more' not in said['filled'], said['filled'][:600]


# What is wrong with the first session -> the List's Status, and the Coverage of the same session in the CSV and the workbook.
# "1 more" is the second thing; an absence and the place it leaves open are one.
SAID = {
    'double-booked': ({'booked': True}, 'Double-booked', 'Double-booked'),
    'absent': ({'absent': True, 'cover': 'filled'}, 'Absent · needs cover', 'Absent · needs cover'),
    'closed': ({'closed': True}, 'Closed', ''),
    'open places': ({'cover': 'open', 'gap': True}, 'Mandatory headcount gap', 'Mandatory headcount gap'),
    'waiting': ({'changed': True}, 'Checking', 'Checking'),
    'double-booked and absent': ({'booked': True, 'absent': True}, 'Double-booked · 1 more', 'Double-booked'),
    'one double-booked, another absent': ({'booked': True, 'absent': 'b', 'cover': 'filled'}, 'Double-booked · 1 more', 'Double-booked'),
    'absent and open places': ({'absent': True, 'cover': 'open', 'gap': True}, 'Absent · needs cover · 1 more', 'Absent · needs cover'),
    'absent and waiting': ({'absent': True, 'cover': 'filled', 'changed': True}, 'Absent · needs cover · Checking', 'Absent · needs cover · Checking'),
    'double-booked and open places': ({'booked': True, 'cover': 'open', 'gap': True}, 'Double-booked · 1 more', 'Double-booked'),
}


@pytest.mark.parametrize('case', SAID)
def test_the_list_and_the_file_lead_with_the_same_word(client_modules, case):
    state, status, coverage = SAID[case]
    got = drawn(client_modules, ['list'], data=True, **state)
    shift, validation = got['data']['shift'], got['data']['validation']
    assert got['list']['badges'][0] == status, got['list']['badges']
    rows = [{**r, 'start': shift['start'], 'end': shift['end']} for r in validation['coverage'] if r['shift_id'] == 'broke']
    whole = {**validation, 'coverage': rows, 'engine_version': ENGINE_VERSION, 'contracts': check_contracts(), 'scope': None}
    checked = files.earlier_coverage_index(whole, running=True) if state.get('changed') else files.live_coverage_index(whole)
    assert checked is not None and files._coverage_value(shift, checked) == coverage


def test_a_session_with_two_things_wrong_says_both_or_counts_the_rest(client_modules):
    said = drawn(client_modules, ['list', 'agenda', 'matrix'], short=True)
    # The place a missing supervisor leaves open is that gap: named once, not counted as one more.
    assert 'Mandatory qualification gap' in said['list']['said'] and ' more' not in said['list']['said'] and 'Covered · ' not in said['list']['said']
    # A broken rule beside it is a second problem.
    for more in ('and a rule', 'and a pairing'):
        assert 'Mandatory qualification gap · 1 more' in drawn(client_modules, ['list'], short=more)['list']['said'], more
    assert '1 open' in said['agenda']['said'] and said['agenda']['marks'] > drawn(client_modules, ['agenda'], cover='open')['agenda']['marks']
    assert '1 open place, choose who' in said['matrix']['said'] and 'Supervisor to choose' in said['matrix']['said']


def test_a_rota_never_checked_says_so_and_offers_the_check_to_who_may_run_it(client_modules):
    script = f"""{PRINT_DOM}
const pw=await import({json.dumps((client_modules / 'planner_week.js').as_uri())}),asked=[];
const says=(hooks,paper)=>{{pw.weekView.forPrint=!!paper;const n=pw.notChecked(hooks),b=n.querySelector('button');b?.click();return [n.textContent,b?.textContent??''];}};
const checkRota=b=>asked.push(b.tagName);
console.log(JSON.stringify([says({{checkRota}}),says({{}}),says({{checkRota,checking:true}}),says({{checkRota}},true),asked.length]));process.exit(0);"""
    run = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr[-2000:]
    assert json.loads(run.stdout) == [['Not checked yetCheck rota', 'Check rota'], ['Not checked yet', ''], ['Checking…', ''], ['Not checked yet', ''], 1]
