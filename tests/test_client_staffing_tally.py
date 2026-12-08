"""Staffing tally helper (planner_logic.ts), uncapped coverage projection (planner_week.ts coverOf),
and live auto-schedule tally parity (autoschedule_live.ts rowsView) — real compiled client modules in Node."""
import json
import subprocess

from .test_client_autoschedule_live import node


def tally(client_modules, items, sessions=None):
    arg = json.dumps({'items': items, 'sessions': sessions})
    return node(client_modules, 'planner_logic.js', (
        f"const {{items,sessions}}={arg};"
        "const out=sessions==null?m.staffingTally(items):m.staffingTally(items,sessions);"
        "console.log(JSON.stringify({tally:out,words:m.staffingWords(out),gridWords:m.staffingWords(out,', ')}));"
    ))


def cover_of(client_modules, shift, row, *, participants_filtered=False):
    data = {'workspace': {'validation': {'coverage': [row]}}, 'shifts': [shift],
            'participantsFiltered': participants_filtered}
    script = (f"const m=await import({json.dumps((client_modules / 'planner_week.js').as_uri())});"
              "const c=m.coverOf(JSON.parse(process.argv[1])).get('s');"
              "console.log(JSON.stringify({required:c.required,available:c.available,open:c.open,gap:c.gap}));")
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(data)],
                         capture_output=True, text=True, check=True, timeout=15)
    return json.loads(out.stdout)


def test_staffing_tally_overfilled_exact_underfilled_and_mixed_days(client_modules):
    # Single-session overfill: 7 assigned on a session needing 2 -> 7/2, not short, over, bar clamped at 100%.
    over = tally(client_modules, [{'required': 2, 'available': 7, 'open': 0}])
    assert over == {
        'tally': {'have': 7, 'need': 2, 'filled': 2, 'open': 0, 'short': False, 'over': True, 'pct': 100},
        'words': '7 of 2 places filled · overfilled',
        'gridWords': '7 of 2 places filled, overfilled',
    }

    # Mixed day: Session A (7/2) + Session B (0/2) => 7/4, STILL SHORT because Session B has 2 open places!
    mixed = tally(client_modules, [
        {'required': 2, 'available': 7, 'open': 0},
        {'required': 2, 'available': 0, 'open': 2},
    ])
    assert mixed == {
        'tally': {'have': 7, 'need': 4, 'filled': 2, 'open': 2, 'short': True, 'over': True, 'pct': 50},
        'words': '7 of 4 places filled · 2 open places',
        'gridWords': '7 of 4 places filled, 2 open places',
    }

    # Exact fill: 2/2.
    exact = tally(client_modules, [{'required': 2, 'available': 2, 'open': 0}])
    assert exact == {
        'tally': {'have': 2, 'need': 2, 'filled': 2, 'open': 0, 'short': False, 'over': False, 'pct': 100},
        'words': '2 of 2 places filled',
        'gridWords': '2 of 2 places filled',
    }

    # Underfilled: 1/2.
    under = tally(client_modules, [{'required': 2, 'available': 1, 'open': 1}])
    assert under == {
        'tally': {'have': 1, 'need': 2, 'filled': 1, 'open': 1, 'short': True, 'over': False, 'pct': 50},
        'words': '1 of 2 places filled',
        'gridWords': '1 of 2 places filled',
    }

    # Composition gap (headcount met but 1 open place for skill/supervision): still short.
    skill_gap = tally(client_modules, [{'required': 2, 'available': 2, 'open': 1}])
    assert skill_gap['tally'] == {'have': 2, 'need': 2, 'filled': 1, 'open': 1, 'short': True, 'over': False, 'pct': 50}

    # Empty day and session without a configured minimum.
    assert tally(client_modules, [], 0)['tally'] == {'have': 0, 'need': 0, 'filled': 0, 'open': 0, 'short': False, 'over': False, 'pct': 0}
    assert tally(client_modules, [{'required': 0, 'available': 0, 'open': 0}], 1)['tally'] == {
        'have': 0, 'need': 0, 'filled': 0, 'open': 0, 'short': False, 'over': False, 'pct': 100
    }


def test_cover_of_keeps_uncapped_overfill_and_respects_skill_shortfalls_and_absences(client_modules):
    seven_people = [{'id': f'a{i}', 'person_id': f'p{i}'} for i in range(7)]
    over_row = {'shift_id': 's', 'status': 'covered', 'required': 2, 'scheduled': 7, 'available_eligible': 7,
                'places_needed': 2, 'places_filled': 2, 'places_open': 0}
    assert cover_of(client_modules, {'id': 's', 'participants': seven_people}, over_row) == {
        'required': 2, 'available': 7, 'open': 0, 'gap': False
    }

    # Post-check absence reduces the overfilled count truthfully, and only opens a gap once below required.
    one_away = {'id': 's', 'participants': seven_people, 'absence_reports': [{'person_id': 'p0'}]}
    assert cover_of(client_modules, one_away, over_row) == {'required': 2, 'available': 6, 'open': 0, 'gap': False}
    six_away = {'id': 's', 'participants': seven_people,
                'absence_reports': [{'person_id': f'p{i}'} for i in range(6)]}
    assert cover_of(client_modules, six_away, over_row) == {'required': 2, 'available': 1, 'open': 1, 'gap': True}

    # Skill/composition shortfall keeps places_filled (1/2) rather than basic headcount (2/2).
    skill_row = {'shift_id': 's', 'status': 'gap', 'required': 2, 'scheduled': 2, 'available_eligible': 2,
                 'places_needed': 2, 'places_filled': 1, 'places_open': 1}
    assert cover_of(client_modules, {'id': 's', 'participants': seven_people[:2]}, skill_row) == {
        'required': 2, 'available': 1, 'open': 1, 'gap': True
    }

    # No-minimum session stays at 0/0 rather than falsely inflating overfill.
    no_min = {'shift_id': 's', 'status': 'not_staffed', 'required': 0, 'scheduled': 3, 'available_eligible': 3,
              'places_needed': 0, 'places_filled': 0, 'places_open': 0}
    assert cover_of(client_modules, {'id': 's', 'participants': seven_people[:3]}, no_min) == {
        'required': 0, 'available': 0, 'open': 0, 'gap': False
    }


def test_live_autoschedule_counts_match_staffing_tally_for_overfill_and_mixed_days(client_modules):
    """rowsView live count cells (autoschedule_live.ts) show uncapped counts, toggle .over when overfilled,
    and keep .short when another session in the same tally cell is still underfilled."""
    options = json.dumps((client_modules / 'generation_options.js').as_uri())
    out = node(client_modules, 'autoschedule_live.js', (
        "const makeCell=(sessions,label)=>{const attrs={'aria-label':label},classes=new Set(['pg-cell','sg-count']);"
        "return {dataset:{count:'',sessions},textContent:'',classes,attrs,"
        "classList:{toggle:(c,v)=>{v?classes.add(c):classes.delete(c);return v;},contains:c=>classes.has(c)},"
        "setAttribute(k,v){attrs[k]=String(v);},getAttribute(k){return attrs[k]??null;},animate(){return {};}};};"
        "const single=makeCell('sA','Day 1: 1 of 2 places filled');"
        "const mixed=makeCell('sA sB','Day 1: 1 of 4 places filled');"
        "const grid={classList:{contains:c=>c==='ct-grid'},"
        "querySelectorAll:s=>s==='[data-count]'?[single,mixed]:[]};"
        "const cov=new Map([['sA',{required:2,available:1}],['sB',{required:2,available:0}]]);"
        "const g={cover:id=>cov.get(id),cells:()=>[],name:()=>'',more(){}};"
        "const ctx={shift:()=>undefined,day:()=>'2026-10-04',duty:()=>({code:'C',hue:'teal',name:'Clinic',time:''}),name:p=>p,label:p=>p};"
        "const view=m.rowsView(grid,ctx,g),settings=(await import(" + options + ")).animationSettings(undefined);"
        "const run=ops=>{const q=[];m.play(view,ops,settings,{add:x=>q.push(x)},true);for(const x of q)x.write?.();};"
        "const snap=n=>({text:n.textContent,short:n.classes.has('short'),over:n.classes.has('over'),label:n.getAttribute('aria-label')});"
        # Fill sA from 1 -> 2 (exact on single, still short on mixed)
        "run([{t:'fill',s:'sA',p:'p1'}]);const at2={single:snap(single),mixed:snap(mixed)};"
        # Overfill sA to 7 people while sB stays at 0 (single -> 7/2 over; mixed -> 7/4 short, NOT over)
        "run(['p2','p3','p4','p5','p6'].map(p=>({t:'fill',s:'sA',p})));const at7={single:snap(single),mixed:snap(mixed)};"
        # Fill sB to 2 -> mixed becomes 9/4 over and clears short!
        "run([{t:'fill',s:'sB',p:'q1'},{t:'fill',s:'sB',p:'q2'}]);const filledB={single:snap(single),mixed:snap(mixed)};"
        "console.log(JSON.stringify({at2,at7,filledB}));"
    ))
    assert out['at2']['single'] == {'text': '2/2', 'short': False, 'over': False, 'label': 'Day 1: 2 of 2 places filled'}
    assert out['at2']['mixed'] == {'text': '2/4', 'short': True, 'over': False, 'label': 'Day 1: 2 of 4 places filled'}
    assert out['at7']['single'] == {'text': '7/2', 'short': False, 'over': True, 'label': 'Day 1: 7 of 2 places filled, overfilled'}
    assert out['at7']['mixed'] == {'text': '7/4', 'short': True, 'over': False, 'label': 'Day 1: 7 of 4 places filled, 2 open places'}
    assert out['filledB']['mixed'] == {'text': '9/4', 'short': False, 'over': True, 'label': 'Day 1: 9 of 4 places filled, overfilled'}
