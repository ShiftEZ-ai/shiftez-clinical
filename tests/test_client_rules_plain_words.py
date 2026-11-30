"""The Rules page's plain words: the department's rules explained (questions in their order, each rule's level, safety,
revision, sentence and lines, then the conflicts) as plain text, and the Print or export pack saved as TXT for a view's
scope. Real compiled rules_tree.ts and rules_pack.ts in Node."""
import json
import re
import subprocess

from packages.contracts import schemas as s


def test_rules_text_reads_every_question_in_order_with_its_rules_lines_and_conflicts(client_modules):
    rules = {
        'at': '2026-11-28',
        'groups': [{'key': 'b', 'letter': 'B', 'label': 'Who works when', 'order': 2},
                   {'key': 'a', 'letter': 'A', 'label': 'How many people', 'order': 1},
                   {'key': 'z', 'letter': 'Z', 'label': 'Nothing here', 'order': 3}],
        'rules': [{'rule_id': 'r1', 'catalogue_id': 'c1', 'question_group': 'b', 'safety': True, 'level': 'mandatory',
                   'summary_sentence': 'Rest 11 hours between duties.', 'line_ids': ['l1']},
                  {'rule_id': 'r2', 'catalogue_id': 'c2', 'question_group': 'a', 'safety': False, 'level': 'advisory',
                   'summary_sentence': '', 'unexplained': True},
                  {'rule_id': 'r3', 'question_group': 'later', 'safety': False, 'level': 'advisory',
                   'summary_sentence': 'A rule under a newer question.', 'summary_short': 'Newer'}],
        'conflicts': [{'conflict_id': 'k1', 'sentence': 'Two lines set different maximums.', 'line_ids': ['l1', 'l2'],
                       'rule_ids': ['r1'], 'line_refs': [1, 2], 'reach': {'sessions_count': 3}}],
    }
    script = f"""const tree=await import({json.dumps((client_modules / 'rules_tree.js').as_uri())});
const d={json.dumps(rules)};
const text=tree.rulesText(d,r=>r.summary_short||r.rule_id,r=>r.rule_id==='r1'?['Everyone in all clinics · every day']:[]);
console.log(JSON.stringify(text.split('\\n')));process.exit(0);"""
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, encoding='utf-8', timeout=30)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == [
        'Rules on 28 Nov 2026', '',
        # Questions in their order; one with no rules is left out.
        'A. How many people', '',
        # A rule the server cannot explain says so; its check still applies.
        'r2 · Advisory', 'Can’t explain this rule right now. Its check still applies.', '',
        'B. Who works when', '',
        'r1 · Mandatory · Safety', 'Rest 11 hours between duties.', '- Everyone in all clinics · every day', '',
        # A rule under a question this client does not know is still in the file.
        'Newer · Advisory', 'A rule under a newer question.', '',
        'Conflicts', '', '- Two lines set different maximums. Lines #1 and #2.', '',
    ]


def _rank_line():
    return {'id': 'l1', 'who': {'match': 'all', 'conditions': [{'field': 'category_ids', 'op': 'any', 'values': ['k1']}]},
            'where': None, 'numbers': {'max': {'value': 5, 'level': 'mandatory'}}, 'measure': 'duties',
            'period': {'kind': 'calendar_week'}, 'weekdays': list(range(7)), 'settings': {}}


def _pack(client_modules, runs):
    """Saves the pack as TXT for each run ({entries in view order, preset, draft, all: an unfiltered view, many: more
    rules than the server's limit}) through a fresh host; the server stub returns the in-force rules among the ids asked
    for (all of them when no scope is sent), with a fingerprint of exactly the rules returned."""
    script = f"""globalThis.document={{cookie:'',addEventListener(){{}}}};globalThis.window=globalThis;const asked=[];
globalThis.addEventListener=()=>{{}};globalThis.location={{hash:''}};globalThis.history={{pushState(){{}},replaceState(){{}}}};
globalThis.matchMedia=()=>({{matches:false,addEventListener(){{}}}});
globalThis.fetch=async p=>{{const u=new URL(String(p),'http://x/'),scoped=u.searchParams.has('rule_ids'),ids=u.searchParams.getAll('rule_ids');
  asked.push({{ids:scoped?ids:null,workspace:u.searchParams.get('workspace_id')}});
  const rules=[{{rule_id:'r1',catalogue_id:'workload_limit',question_group:'a',safety:false,level:'mandatory',revision:3,
    summary_sentence:'Seniors work at most 5 duties a week.',line_ids:['l1']}}].filter(r=>!scoped||ids.includes(r.rule_id));
  return new Response(JSON.stringify({{at:'2026-11-28',groups:[{{key:'a',letter:'A',label:'How many people',order:1}}],rules,conflicts:[],
    fingerprint:!scoped||ids.join('+')==='r1+r9'?'a1b2c3d4e5f6a7b8':'0c0c0c0c0c0c9999'}}),{{status:200}});}};
const m=await import({json.dumps((client_modules / 'rule_catalogue.js').as_uri())});
const g=await import({json.dumps((client_modules / 'generated.js').as_uri())});
const v=await import({json.dumps((client_modules / 'rule_view.js').as_uri())});
const pk=await import({json.dumps((client_modules / 'rules_pack.js').as_uri())});
const p=JSON.parse(process.argv[1]),cat=g.RULE_CATALOGUE_V2,base=cat.find(e=>e.id==='workload_limit'),[o1,o2]=cat.filter(e=>e.id!=='workload_limit');
const ctx={{me:{{display_name:'Rota lead',department:{{name:'Department'}}}},catalogues:{{categories:[{{id:'k1',name:'Senior',description:'Senior staff on the rota'}}],tags:[]}}}};
const names=m.namer(ctx),wrap=(e,rule)=>({{...e,rule,proposed:null,reach:{{}},people:0,overlaps:0}});
const e1=wrap(base,{{id:'r1',definition:{{rule:{{lines:[p.line],settings:{{}}}}}}}});
// A proposal (no rule yet) and an ended rule the server leaves out: the view lists both, the pack counts them.
const all={{e1,e2:wrap(o1,null),e3:wrap(o2,{{id:'r9',definition:{{rule:{{lines:[]}}}}}})}};
const out=[];
for(const run of p.runs){{
  const source=run.draft?{{kind:'snapshot',workspace_id:'w1',baseline_id:'b1',captured_at:'2026-11-20'}}:null;
  const host=pk.rulesPackHost({{ctx,data:{{day:'2026-11-28',source}},names,views:[],sourceLabel:run.draft?'Winter draft, as captured 20 Nov 2026':undefined,
    scope:()=>({{name:'Workload',filters:run.all?[]:['Search: senior'],all:!!run.all,
      entries:run.many?Array.from({{length:g.DEPARTMENT_EXPLAINED_RULE_ID_LIMIT+1}},(_,i)=>wrap(o1,{{id:'m'+i,definition:{{rule:{{lines:[]}}}}}})):run.entries.map(k=>all[k])}})}});
  const print={{...pk.RULE_PRESETS.find(x=>x.id===run.preset).print,format:'text',view_id:null}};
  out.push(await host.paged.pages(print).catch(e=>({{error:e.message}})));}}
const words=m.lineWords(e1,p.line,names,Infinity,m.settingsOf(e1));
console.log(JSON.stringify({{out,asked,words,name:base.name,description:base.description||'',
  level:m.ruleLevels(e1,[p.line]).map(v.levelWords).join(' and '),reading:[v.levelWords('mandatory'),v.levelTip('mandatory')],
  whoWins:m.whoWins({{safety:false,mixed_safety:false}}),fp:pk.ruleSet('a1b2c3d4e5f6a7b8'),limit:g.DEPARTMENT_EXPLAINED_RULE_ID_LIMIT}}));process.exit(0);"""
    payload = json.dumps({'line': _rank_line(), 'runs': runs})
    out = subprocess.run(['node', '--input-type=module', '-e', script, payload], capture_output=True, text=True,
                         encoding='utf-8', timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_the_sign_off_pack_saves_the_views_rules_in_force_with_revisions_definitions_and_a_review(client_modules):
    got = _pack(client_modules, [{'entries': ['e1', 'e2', 'e3'], 'preset': 'builtin:rules-signoff'}])
    (pack,) = got['out']
    # Only the view's rules are asked for, sorted, so a scope always reads the same way.
    assert got['asked'] == [{'ids': ['r1', 'r9'], 'workspace': None}]
    assert got['fp'] == 'A1B2 C3D4 E5F6'
    assert pack['name'] == 'Rules 2026-11-28 Workload.txt'
    assert pack['summary'] == ('1 rule · Rules 2026-11-28 Workload.txt'
                               ' · 2 rules in this view are not in force and are left out')
    lines = pack['text'].split('\n')
    printed = lines.pop()
    assert re.fullmatch(r'Printed \d{1,2} \w{3,4} \d{4},? \d{2}:\d{2} by Rota lead', printed), printed
    kind = f"- {got['name']}" + (f": {got['description']}" if got['description'] else '')
    assert lines == [
        'Workload', 'Department · Rules on 28 Nov 2026 · Live rules', 'Filtered: Search: senior',
        '1 rule · Rule set A1B2 C3D4 E5F6', '',
        'A. How many people', '',
        f"{got['name']} · {got['level']} · rev 3", 'Seniors work at most 5 duties a week.', f"- {got['words']}", '',
        # Definitions come only from what the printed rules use: their strengths, how their lines combine, their
        # kinds and the records their lines name (people never).
        'Definitions', '',
        'Reading these rules', f"- {got['reading'][0]}: {got['reading'][1]}", f"- Lines of other rules: {got['whoWins']}", '',
        'Rule kinds', kind, '',
        'Terms', '- Rank · Senior: Senior staff on the rota', '',
        'Review', 'This record does not approve, change or activate any rule.',
        'Reviewer: ________________  Role: ________________', 'Date: ________________  Signature: ________________',
        'Decision: [ ] Agree  [ ] Agree with comments  [ ] Do not agree',
        'Comments: ________________________________', '________________________________',
        'Reviewed rule set A1B2 C3D4 E5F6 · 1 rule · Rules on 28 Nov 2026', '',
    ]


def test_the_same_scope_gives_the_same_rule_set_and_a_draft_is_named_not_in_force(client_modules):
    got = _pack(client_modules, [
        {'entries': ['e1', 'e3'], 'preset': 'builtin:rules'},
        # The same rules listed in another order (another sort) are the same rule set.
        {'entries': ['e3', 'e1'], 'preset': 'builtin:rules'},
        # A different scope is a different rule set.
        {'entries': ['e1'], 'preset': 'builtin:rules'},
        {'entries': ['e1'], 'preset': 'builtin:rules', 'draft': True},
    ])
    same, reordered, other, draft = got['out']
    assert got['asked'] == [{'ids': ['r1', 'r9'], 'workspace': None}, {'ids': ['r1', 'r9'], 'workspace': None},
                            {'ids': ['r1'], 'workspace': None}, {'ids': ['r1'], 'workspace': 'w1'}]
    sets = [next(x for x in p['text'].split('\n') if 'Rule set' in x) for p in (same, reordered, other)]
    assert sets == ['1 rule · Rule set A1B2 C3D4 E5F6'] * 2 + ['1 rule · Rule set 0C0C 0C0C 0C0C']
    # Standard leaves the review block out; Definitions stay.
    assert 'Review' not in same['text'].split('\n') and 'Definitions' in same['text'].split('\n')
    assert draft['name'] == 'Rules 2026-11-28 Workload (draft, not in force).txt'
    assert draft['text'].split('\n')[1] == ('Department · Rules on 28 Nov 2026 · '
                                            'Winter draft, as captured 20 Nov 2026 · not in force')


def test_an_unfiltered_view_sends_no_scope_and_a_view_over_the_servers_limit_says_so(client_modules):
    got = _pack(client_modules, [{'entries': ['e1', 'e2', 'e3'], 'preset': 'builtin:rules', 'all': True},
                                 {'many': True, 'preset': 'builtin:rules'}])
    whole, over = got['out']
    # Every rule in force: the whole read, with no rule ids in the query (a full list would make it long).
    assert got['asked'] == [{'ids': None, 'workspace': None}]
    lines = whole['text'].split('\n')
    assert lines[:4] == ['Workload', 'Department · Rules on 28 Nov 2026 · Live rules', '1 rule · Rule set A1B2 C3D4 E5F6', '']
    assert whole['summary'] == ('1 rule · Rules 2026-11-28 Workload.txt'
                                ' · 2 rules in this view are not in force and are left out')
    # The limit comes from the contracts, and a view over it asks for nothing.
    assert got['limit'] == s.DEPARTMENT_EXPLAINED_RULE_ID_LIMIT
    assert over == {'error': f'This view lists more than {s.DEPARTMENT_EXPLAINED_RULE_ID_LIMIT} rules. '
                             'Narrow it with Search or Filter to print it.'}
