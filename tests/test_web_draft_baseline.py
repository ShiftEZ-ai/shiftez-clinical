"""Draft Snapshot dialogs (New rota, Refresh draft baseline) and B014's terminal job states, in Node: no browser."""
import json
import re
import subprocess
from pathlib import Path
from typing import get_args

import pytest

from packages.contracts import schemas as s

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / 'apps/web/src'


def node(client_modules, body):
    script = (f"const DIR={json.dumps(str(client_modules))};const {{pathToFileURL}}=await import('node:url');"
              "const mod=f=>import(pathToFileURL(DIR+'/'+f).href);" + body)
    run = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, encoding='utf-8', timeout=30)
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


FREEZABLE = [x for x in s.BASELINE_SOURCE_NAMES if x not in {'people', 'calendars'}]  # groups offered in New rota


def test_baseline_groups_are_the_freezable_list(client_modules):
    out = node(client_modules, "const m=await mod('draft_baseline.js');console.log(JSON.stringify(m.BASELINE_SOURCES.map(x=>x[0])));")
    assert out == FREEZABLE, out
    assert 'Calendars and availability' not in (WEB / 'forms.ts').read_text(encoding='utf-8')
    assert 'People and memberships' not in (WEB / 'draft_baseline.ts').read_text(encoding='utf-8')


def test_refresh_offers_a_decision_only_for_conflicts_and_apply_only_for_department_changes(client_modules):
    out = node(client_modules, """const m=await mod('draft_baseline.js');
const plans=[[],[{status:'draft'}],[{status:'department'},{status:'same'}],[{status:'conflict'},{status:'draft'}]]
  .map(changes=>m.refreshPlan({changes}));
const labels=[{source:'rules',status:'conflict',mandatory:true},{source:'display',status:'conflict'},{source:'rules',status:'department',mandatory:true},
  {source:'rules',status:'conflict',mandatory:true,rule_changes:[{baseline_known:false}]},{source:'rules',status:'conflict',mandatory:false}].map(m.changeLabel);
console.log(JSON.stringify({plans,labels,decided:m.SAFETY_DECIDED,undecided:m.UNDECIDED}));""")
    none, draft_only, plain, conflicts = out['plans']
    empty = 'No department changes since this baseline was saved'
    assert none == draft_only == {'empty': empty, 'decide': False, 'apply': False, 'count': 0, 'missing': ''}, out
    assert plain == {'empty': '', 'decide': False, 'apply': True, 'count': 2, 'missing': ''}, out
    assert conflicts == {'empty': '', 'decide': True, 'apply': True, 'count': 1, 'missing': ''}, out
    # Issue 1030: a conflict between advisory rules only says so; one with a mandatory or safety rule keeps its label.
    assert out['labels'] == ['Conflict · mandatory', 'Conflict', 'Department changed',
                             'Conflict', 'Conflict · advisory'], out
    assert out['decided'] == 'Use department (required)'
    assert out['undecided'] == 'Choose an outcome for each conflict'


def test_unknown_groups_can_be_recorded_without_counting_them_as_changes(client_modules):
    plans = node(client_modules, """const m=await mod('draft_baseline.js');
const unknown_omitted_sources=['duties','calendars','auto','people'];
const unknown_sources=[...unknown_omitted_sources,'display'];
console.log(JSON.stringify([
  m.refreshPlan({unknown_omitted_sources}),
  m.refreshPlan({unknown_omitted_sources,unknown_sources:[]}),
  ...[[],[{status:'draft'}],[{source:'display',status:'department'},{status:'conflict'}]]
    .map(changes=>m.refreshPlan({changes,unknown_sources,unknown_omitted_sources}))]));""")
    legacy, complete, unknown, draft_only, mixed = plans
    assert legacy == {'empty': '', 'decide': False, 'apply': True, 'count': 0,
                      'missing': 'Duties and places, Calendars, Auto-schedule settings, People'}
    assert complete == {'empty': 'No department changes since this baseline was saved', 'decide': False,
                        'apply': False, 'count': 0, 'missing': ''}
    assert unknown == draft_only == {**legacy, 'missing': legacy['missing'] + ', Display defaults'}
    assert mixed == {**unknown, 'count': 2, 'decide': True}


def test_review_decisions_follow_the_reported_backing_value_and_saved_history(client_modules):
    result = node(client_modules, """const {reviewGroups}=await mod('draft_baseline.js');
const score={source:'score',status:'department',settings_changes:[{baseline_known:true}]};
const auto={...score,source:'auto',status:'conflict'},link=c=>({...c,decision_group:'generation_defaults'});
const display={...score,source:'display',settings_changes:[{baseline_known:false}]};
const decision=rows=>reviewGroups(rows).map(g=>[g.source,g.items.map(c=>c.source),g.required,g.conflict,g.hasDecision]);
console.log(JSON.stringify([decision([score,auto]),decision([link(auto),link(score),display]),
  decision([link(score),link({...auto,settings_changes:display.settings_changes})]),
  decision([{source:'rules',status:'department',safety:true}]),
  decision([{source:'duties',status:'department',keep_available:true},
            {source:'calendars',status:'department',keep_available:false}])]));""")
    assert result == [
        [['score', ['score'], False, False, True], ['auto', ['auto'], False, True, True]],
        [['auto', ['auto', 'score'], False, True, True], ['display', ['display'], True, False, True]],
        [['score', ['score', 'auto'], True, True, True]],
        [['rules', ['rules'], True, False, True]],
        [['duties', ['duties'], False, False, True], ['calendars', ['calendars'], True, False, True]],
    ]


# D-068: the owner ruled helper text out of exactly these dialogs; system words never reach them.
GONE = ['Review the frozen snapshot', 'The preview is read-only until', 'No source groups have changed',
        'Refresh the draft baseline after reviewing', 'frozen snapshot', 'source group', 'department inputs',
        'Nothing has changed since', 'No conflicts to decide']


def test_draft_dialogs_carry_no_helper_text():
    text = ''.join((WEB / f).read_text(encoding='utf-8') for f in ('app.ts', 'forms.ts', 'draft_baseline.ts'))
    for words in GONE:
        assert words.lower() not in text.lower(), words


def test_uncovered_dates_nearest_first(client_modules):
    out = node(client_modules, """const m=await mod('draft_baseline.js');
const gaps=[{starts_on:'2026-01-01',ends_on:'2026-01-05'},{starts_on:'2026-03-20',ends_on:'2026-03-22'},
  {starts_on:'2026-02-25',ends_on:'2026-03-01'},{starts_on:'2026-03-09',ends_on:'2026-03-10'}];
console.log(JSON.stringify({order:m.nearestGaps(gaps,'2026-03-01','2026-03-08').map(g=>g.starts_on),shown:m.GAPS_SHOWN,same:gaps[0].starts_on}));""")
    assert out['order'] == ['2026-02-25', '2026-03-09', '2026-03-20', '2026-01-01'], out
    assert out['shown'] == 2 and out['same'] == '2026-01-01', out  # never sorts the caller's list


def test_days_an_archived_published_rota_keeps_are_cut_out_of_the_uncovered_dates(client_modules):
    out = node(client_modules, """const m=await mod('draft_baseline.js');
const gap={starts_on:'2026-10-01',ends_on:'2026-10-20',suggested_name:'Rota 1–19 Oct 2026'},cut=(...t)=>
  m.withoutDays([gap],t.map(([starts_on,ends_on])=>({starts_on,ends_on}))).map(g=>[g.starts_on,g.ends_on,g.suggested_name||null]);
console.log(JSON.stringify({none:cut(),beside:cut(['2026-09-20','2026-10-01'],['2026-10-20','2026-10-25']),
  middle:cut(['2026-10-04','2026-10-11']),start:cut(['2026-09-25','2026-10-05']),two:cut(['2026-10-04','2026-10-06'],['2026-10-15','2026-10-30']),
  all:cut(['2026-10-01','2026-10-20']),same:gap.ends_on}));""")
    whole = ['2026-10-01', '2026-10-20', 'Rota 1–19 Oct 2026']
    assert out == {'none': [whole], 'beside': [whole], 'middle': [['2026-10-01', '2026-10-04', None], ['2026-10-11', '2026-10-20', None]],
                   'start': [['2026-10-05', '2026-10-20', None]],
                   'two': [['2026-10-01', '2026-10-04', None], ['2026-10-06', '2026-10-15', None]], 'all': [], 'same': '2026-10-20'}, out


def test_draft_dialogs_use_the_shared_controls():
    forms, app = (WEB / 'forms.ts').read_text(encoding='utf-8'), (WEB / 'app.ts').read_text(encoding='utf-8')
    new_rota = forms[forms.index('Draft creation freezes'):forms.index("'Create draft',e=>")]
    refresh = app[app.index('async function refreshDraftBaseline('):app.index('async function captureDraftBaseline(')]
    for part in (new_rota, refresh):
        assert not re.search(r"class:'[^']*\b(choice|baseline-)", part)  # design-system helpers only
        assert "el('select'" not in part and "type:'radio'" not in part
    # Routine fields first; the baseline is the last, quiet section, its custom scope behind Advanced.
    assert new_rota.index('form.append(baseline)') > new_rota.index('automate.wrap,context!.wrap);')
    assert "el('summary',{},'Advanced')" in new_rota
    assert 'withoutDays<' in new_rota and 'list.archived_days' in new_rota
    assert "nearestGaps(" in new_rota and 'GAPS_SHOWN' in new_rota
    # Refresh: no boilerplate description, no hash shown, an empty required reason and the shared select.
    assert "formDialog('Refresh draft baseline',message" in refresh and "previousReason===undefined?'':" in refresh
    assert 'snapshot_hash}' not in refresh and 'comparison_hash}' not in refresh
    assert "area('Reason',previousReason??'')" in refresh and 'reason.input.required=true' in refresh
    assert 'select(`Decision for' in refresh and 'if(!plan.apply)' in refresh
    # Apply waits until every conflict is decided, saying why beside it (no explanatory paragraph).
    assert 'b.disabled=open' in refresh and "aria-describedby',why.id" in refresh and 'UNDECIDED' in refresh
    assert 'note(plan.empty' in refresh and refresh.count('note(') == 1
    # A safety conflict has one outcome: said as text and sent as use_department, never a one-value picker.
    assert "if(required){fixed[source]='use_department';return SAFETY_DECIDED;}" in refresh
    assert 'disabled:true' not in refresh and 'decisions:{...fixed,' in refresh
    # New rota: the heading says Advanced once; the plural agrees; no recurring-sessions line under Start from.
    assert 'Advanced · Custom scope' not in forms and "plural(n,'group')" in new_rota and "'it depends':'they depend'" in new_rota
    assert "missingSetup(ctx,'recurring_series')" not in forms and "hint:'None set up yet · Configuration'" in forms


TERMINAL = [x for x in get_args(s.CatalogueProofJob.model_fields['status'].annotation) if x not in ('queued', 'running')]
WAIT = """
globalThis.window={setTimeout:f=>setTimeout(f,0),clearTimeout,addEventListener(){},removeEventListener(){},dispatchEvent:()=>true};
globalThis.Event=class{constructor(t){this.type=t;}};globalThis.location={hash:''};globalThis.history={pushState(){},replaceState(){}};
globalThis.document={cookie:''};
let reads=0;globalThis.fetch=async()=>{reads++;return new Response(JSON.stringify({job:{id:'j',status:reads<2?'running':FINAL}}),{status:200});};
const api=await mod('api.js');
const followed=await api.awaitJob({id:'j',status:'queued'},{every:1});const after={reads,watched:api.watchedJobs()};
reads=0;const already=await api.awaitJob({id:'k',status:FINAL},{every:1});
console.log(JSON.stringify({followed:followed?.status,after,already:already?.status,alreadyReads:reads,watched:api.watchedJobs()}));
"""


@pytest.mark.parametrize('final', TERMINAL)
def test_every_terminal_job_status_ends_the_wait(client_modules, final):
    """B014, generic: whatever terminal status the contract adds, a wait ends on it and releases its watch."""
    out = node(client_modules, f"const FINAL={json.dumps(final)};" + WAIT)
    assert out['followed'] == final and out['after'] == {'reads': 2, 'watched': []}, out
    assert out['already'] == final and out['alreadyReads'] == 0 and out['watched'] == [], out


READER = """const m=await mod('draft_baseline.js');
const asks=[],drawn=[];
const reader=m.evidenceReader((filter,offset)=>new Promise((answer,refuse)=>asks.push({filter,offset,answer,refuse})),
  e=>e.kind,v=>drawn.push([v.status,v.rows.map(r=>r.id),v.page?.total??null]));
const page=(ids,o={})=>({items:ids.map(id=>({id})),total:4,has_more:true,manifest:{id:'one'},...o});
const settle=()=>new Promise(done=>setTimeout(done,0));
const last=()=>drawn.at(-1);
"""


def test_only_the_newest_evidence_request_draws(client_modules):
    out = node(client_modules, READER + """
reader.show({source:'rules',mode:''});reader.show({source:'duties',mode:'live'});
asks[1].answer(page(['new']));await settle();asks[0].answer(page(['late']));await settle();const answered=last();
reader.show({source:'',mode:''});reader.show({source:'',mode:'live'});
asks[3].answer(page(['kept']));await settle();asks[2].refuse({kind:'failed'});await settle();const refused=last();
reader.more();reader.stop();asks[4].answer(page(['closed']));await settle();const stopped=last();
reader.show({source:'',mode:''});const count=drawn.length;asks[5].refuse({kind:'ignore'});await settle();
console.log(JSON.stringify({answered,refused,stopped,quiet:drawn.length===count,sent:asks.map(a=>[a.filter.source,a.filter.mode,a.offset])}));""")
    assert out['answered'] == ['ready', ['new'], 4] and out['refused'] == ['ready', ['kept'], 4], out
    assert out['stopped'] == ['loading', ['kept'], 4] and out['quiet'], out  # a closed panel is never drawn again
    assert out['sent'] == [['rules', '', 0], ['duties', 'live', 0], ['', '', 0], ['', 'live', 0], ['', 'live', 1], ['', '', 0]]


def test_a_failed_evidence_page_keeps_the_rows_and_retry_reads_that_page(client_modules):
    out = node(client_modules, READER + """
reader.show({source:'rules',mode:''});asks[0].answer(page(['a','b']));await settle();
reader.more();asks[1].refuse({kind:'failed'});await settle();const failed=last();
reader.more();asks[2].answer(page(['c','d'],{has_more:false}));await settle();const retried=last();
reader.more();asks[3].answer(page(['z'],{manifest:{id:'two'}}));await settle();const again=asks[4]&&[asks[4].filter.source,asks[4].offset];
asks[4].answer(page(['x'],{manifest:{id:'two'},total:1}));await settle();const replaced=last();
reader.more();asks[5].refuse({kind:'missing'});await settle();const missing=last();reader.none();
console.log(JSON.stringify({failed,retried,offsets:asks.map(a=>a.offset),again,replaced,missing,none:last()}));""")
    assert out['failed'] == ['failed', ['a', 'b'], 4] and out['retried'] == ['ready', ['a', 'b', 'c', 'd'], 4], out
    # A baseline replaced between two pages starts over: the rows of two baselines are never mixed.
    assert out['again'] == ['rules', 0] and out['replaced'] == ['ready', ['x'], 1], out
    assert out['offsets'] == [0, 2, 2, 4, 0, 1] and out['missing'] == out['none'] == ['missing', [], None], out


def test_evidence_filters_offer_every_source_and_mode(client_modules):
    out = node(client_modules, """const m=await mod('draft_baseline.js');
console.log(JSON.stringify({sources:m.EVIDENCE_SOURCES,modes:m.EVIDENCE_MODES,said:m.EVIDENCE_MODES.map(x=>m.evidenceModeLabel(x.value)),
  derived:m.evidenceSourceLabel('derived')}));""")
    assert sorted(value for value, _ in out['sources']) == sorted([*s.BASELINE_SOURCE_NAMES, 'derived'])
    assert [mode['value'] for mode in out['modes']] == list(get_args(s.BaselineDependencyMode))
    assert [mode['label'] for mode in out['modes']] == out['said'] and len(set(out['said'])) == len(out['said'])
    assert out['modes'][0] == {'value': 'captured', 'label': 'Captured', 'hint': 'Includes captured safety'}
    assert out['derived'] == 'Derived inputs'


def test_evidence_counts_say_the_filtered_rows_out_of_all_of_them(client_modules):
    out = node(client_modules, """const m=await mod('draft_baseline.js');
const manifest={dependency_count:12,captured_count:6,live_count:3,safety_overlay_count:1,derived_count:2};
console.log(JSON.stringify([m.evidenceSummary({total:12,manifest},false),m.evidenceSummary({total:2,manifest},true),
  m.evidenceSummary({total:0,manifest:{...manifest,dependency_count:1,captured_count:0,live_count:0,safety_overlay_count:0,derived_count:1}},true),
  m.evidenceSummary({total:0,manifest:null},false)]));""")
    split = 'All rows: 6 captured · 3 live · 1 safety overlay · 2 derived'
    assert out == [{'count': '12 rows', 'split': split}, {'count': '2 of 12 rows', 'split': split},
                   {'count': '0 of 1 row', 'split': 'All rows: 1 derived'}, {'count': '0 rows', 'split': ''}]


def test_evidence_rows_read_by_name_then_by_kind(client_modules):
    from apps.api.baseline_manifest import DEPARTMENT_KINDS, OTHER_KINDS
    kinds = sorted({*DEPARTMENT_KINDS, *OTHER_KINDS})
    out = node(client_modules, f"const kinds={json.dumps(kinds)};" + """
const m=await mod('draft_baseline.js'),{singularOf}=await mod('config_kinds.js');
const lists={people:{p:{display_name:'Synthetic Person'}},categories:{c:{name:'Synthetic rank'}},assignment_types:{t:{name:'Synthetic duty'}},
  memberships:{k:{person_id:'p',category_id:'c'},gone:{person_id:'unlisted',category_id:'c'}}};
const record=(list,id)=>lists[list]?.[id],names={record,singular:singularOf,named:(list,id)=>record(list,id).name||record(list,id).display_name};
const row=(kind,id,more={})=>m.evidenceRow({row_id:id,metadata:{entity_kind:kind,...more}},names);
console.log(JSON.stringify({rows:[row('types','t'),row('people','p'),row('memberships','k'),row('memberships','gone'),row('types','0123456789ab'),
  row('policies','x',{label:'Synthetic label'})],kinds:Object.fromEntries(kinds.map(k=>[k,row(k,'0123456789ab').title]))}));""")
    assert out['rows'] == [
        {'title': 'Synthetic duty', 'detail': 'Duty type'}, {'title': 'Synthetic Person', 'detail': 'Person'},
        {'title': 'Synthetic Person · Synthetic rank', 'detail': 'Rank held'},
        {'title': 'Synthetic rank', 'detail': 'Rank held'},  # a person the lists do not hold is never named
        {'title': 'Duty type', 'detail': 'Ref 01234567'}, {'title': 'Synthetic label', 'detail': 'Rule'}]
    # Every kind the server can list has words of its own: never a raw key, never the fallback.
    assert not [kind for kind, title in out['kinds'].items() if title == 'Record' or '_' in title], out['kinds']
    assert len(set(out['kinds'].values())) == len(kinds), out['kinds']


def test_draft_baseline_helpers_preserve_unknown_stored_values(client_modules):
    out = node(client_modules, """const m=await mod('draft_baseline.js');
const manifest={dependency_count:13,captured_count:6,live_count:3,safety_overlay_count:1,derived_count:2};
const groups=m.reviewGroups([{source:'future_source',status:'future_status',snapshot_hash:'a',department_hash:'b',
  draft_hash:'a',safety:false,mandatory:false,decision_group:'future_group'}]);
console.log(JSON.stringify({
  source:m.evidenceSourceLabel('future_source'),
  mode:m.evidenceModeLabel('future_mode'),
  summary:m.evidenceSummary({total:13,manifest},false),
  status:m.changeLabel({source:'future_source',status:'future_status'}),
  groupName:groups[0].name,
  plan:m.refreshPlan({changes:[{status:'future_status'}],unknown_sources:['future_source']}),
}));""")
    assert out['source'] == 'Future_source'
    assert out['mode'] == 'future_mode'
    assert out['summary'] == {
        'count': '13 rows',
        'split': 'All rows: 6 captured · 3 live · 1 safety overlay · 2 derived · 1 other',
    }
    assert out['status'] == 'future_status'
    assert out['groupName'] == 'Future_group'
    assert out['plan']['count'] == 1 and out['plan']['missing'] == 'Future_source' and out['plan']['apply'] is True


def test_a_department_change_is_said_in_a_line_before_its_table(client_modules):
    """#4627: "1 department change" opens with what changed, by kind and way, never with field names; what only this draft
    changed is not the department's."""
    def field(key, before, after):
        return {'field': key, 'label': key, 'baseline': before, 'department': after, 'draft': before, 'baseline_known': True}
    def record(catalogue, name, *fields):
        return {'catalogue': catalogue, 'key': catalogue, 'id': name, 'name': name, 'fields': list(fields)}
    changes = [
        {'source': 'duties', 'status': 'department', 'catalogue_changes': [
            record('recurring_series', 'Monday clinic', field('name', None, 'Monday clinic')),
            record('recurring_series', 'Friday clinic', field('name', None, 'Friday clinic')),
            record('locations', 'Old room', field('name', 'Old room', None)),
            record('assignment_types', 'Ward round', field('definition.minimum_staff', 1, 2))]},
        {'source': 'rules', 'status': 'draft', 'rule_changes': [{'id': 'r', 'name': 'Own', 'baseline': ['a'], 'department': ['b'], 'draft': ['c'], 'baseline_known': True}]},
        {'source': 'receipts', 'status': 'department'}]
    out = node(client_modules, f"const m=await mod('draft_baseline.js');console.log(JSON.stringify(m.departmentChangeLines({json.dumps(changes)},(list,n)=>n+' '+list)));")
    assert out == ['2 recurring_series added: Monday clinic, Friday clinic', '1 locations removed: Old room',
                   '1 assignment_types changed: Ward round', 'Scheduler version changed']
