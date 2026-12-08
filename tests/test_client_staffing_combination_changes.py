"""A proposal's staffing combinations in review and history words (staffing_combinations.ts staffingCombinationChanges,
drawn by rule_catalogue.ts changeList and changeTable), from the real compiled client in Node: each group and combination
change is one line, a count of 0 is never said, and the line never reads as only "note or settings"."""
import json
import subprocess

from .test_client_toast_save import FAKE_DOM

NUMBERS = {'min': {'value': 1, 'level': 'mandatory'}, 'max': {'value': 3, 'level': 'mandatory'},
           'apply': {'value': None, 'level': 'medium'}}


def rank(name):
    return {'match': 'all', 'conditions': [{'field': 'category_ids', 'op': 'any', 'values': [name]}]}


def line(lid, groups, combinations):
    return {'id': lid, 'who': None, 'where': None, 'numbers': NUMBERS, 'weekdays': list(range(7)),
            'settings': {'staffing_combinations': {'groups': [rank(g) for g in groups], 'combinations': combinations}}}


BEFORE = [
    # Reordered, one combination added and one removed, and Group B's people changed.
    line('reorder', ['Senior grade', 'Junior grade'], [[2, 0], [1, 1], [0, 2]]),
    # A group added at the end: the saved combinations keep their identity.
    line('grow', ['Senior grade'], [[1], [2]]),
    # The middle group removed with its column: the last group becomes Group B.
    line('shrink', ['Senior grade', 'Nurse grade', 'Theatre grade'], [[1, 1, 0], [1, 0, 1], [2, 0, 0]]),
    # Group A's people changed and Group B removed: by words alone, either A or B could be the removed one.
    line('edit-then-remove', ['Senior grade', 'Nurse grade', 'Theatre grade'], [[1, 1, 0], [1, 0, 1]]),
    # Group A removed and Group B's people changed: the old Group B is now Group A.
    line('remove-then-edit', ['Senior grade', 'Nurse grade', 'Theatre grade'], [[1, 1, 0], [1, 0, 1]]),
    # Only the order of the combinations changed.
    line('reorder-only', ['Senior grade', 'Junior grade'], [[2, 0], [1, 1]]),
    # Group B removed and a new group added at the end in one change.
    line('replace', ['Senior grade', 'Nurse grade', 'Theatre grade'], [[1, 1, 0], [1, 0, 1]]),
]
AFTER = [
    line('reorder', ['Senior grade', 'Registrar grade'], [[1, 1], [2, 0], [1, 0]]),
    line('grow', ['Senior grade', 'Nurse grade'], [[1, 0], [1, 1], [2, 0]]),
    line('shrink', ['Senior grade', 'Theatre grade'], [[2, 0], [1, 1]]),
    line('edit-then-remove', ['Senior2 grade', 'Theatre grade'], [[1, 0], [1, 1]]),
    line('remove-then-edit', ['Nurse2 grade', 'Theatre grade'], [[1, 0], [0, 1]]),
    line('reorder-only', ['Senior grade', 'Junior grade'], [[1, 1], [2, 0]]),
    line('replace', ['Senior grade', 'Theatre grade', 'Porter grade'], [[1, 0, 0], [1, 1, 0]]),
]
SAID = {
    'reorder': ['Group B changed: Junior grade → Registrar grade',
                'Combination 2 (1 A + 1 B) moved to 1st', 'Combination 1 (2 A) moved to 2nd',
                'Added combination 3 (1 A)', 'Removed combination 3 (2 B)'],
    'grow': ['Added Group B (Nurse grade)', 'Added combination 2 (1 A + 1 B)', 'Combination 2 (2 A) moved to 3rd'],
    # The old Group C is now Group B; combination 2 keeps its place, so only the moved one is said.
    'shrink': ['Removed Group B (Nurse grade)', 'Combination 3 (2 A) moved to 1st', 'Removed combination 1 (1 A + 1 B)'],
    # Removing B dropped its count from combination 1; combination 2 (Senior + Theatre) is unchanged.
    'edit-then-remove': ['Group A changed: Senior grade → Senior2 grade', 'Removed Group B (Nurse grade)',
                         'Added combination 1 (1 A)', 'Removed combination 1 (1 A + 1 B)'],
    'remove-then-edit': ['Removed Group A (Senior grade)', 'Group B (now Group A) changed: Nurse grade → Nurse2 grade',
                         'Added combination 1 (1 A)', 'Added combination 2 (1 B)',
                         'Removed combination 1 (1 A + 1 B)', 'Removed combination 2 (1 A + 1 C)'],
    'reorder-only': ['Combination 2 (1 A + 1 B) moved to 1st', 'Combination 1 (2 A) moved to 2nd'],
    'replace': ['Removed Group B (Nurse grade)', 'Added Group C (Porter grade)', 'Added combination 1 (1 A)',
                'Removed combination 1 (1 A + 1 B)'],
}


def said(client_modules, before, after):
    script = FAKE_DOM + f"""
const m=await import({json.dumps((client_modules / 'rule_catalogue.js').as_uri())});
const g=await import({json.dumps((client_modules / 'generated.js').as_uri())});
const {{before,after}}=JSON.parse(process.argv[1]);
const e={{...g.RULE_CATALOGUE_V2.find(x=>x.id==='people_per_session'),rule:null,proposed:null,reach:{{}},people:0,overlaps:0}};
const names={{label:(f,v)=>v,tag:()=>undefined}};
const ctx={{catalogues:{{}},permits:()=>false,me:{{}}}};
const items=node=>[...node.querySelectorAll('.rc-combination-diff')].map(list=>[...list.querySelectorAll('li')].map(li=>li.textContent));
const list=m.changeList(e,before,after,names);
const changes=after.map(l=>({{kind:'changed',line:l,was:before.find(b=>b.id===l.id)}}));
const table=m.changeTable(ctx,e,changes,[],names,()=>{{}});
console.log(JSON.stringify({{
  list:items(list),entries:[...list.querySelectorAll('li.rc-diff-changed')].map(li=>li.childNodes[1].textContent),
  table:items(table),notes:table.querySelectorAll('.rc-prop-note').length,
  added:items(m.changeList(e,[],after,names)),removed:items(m.changeList(e,before,[],names))}}));
"""
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps({'before': before, 'after': after})],
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_review_and_history_say_each_group_and_combination_change(client_modules):
    words = said(client_modules, BEFORE, AFTER)
    expected = [SAID[l['id']] for l in AFTER]
    assert words['list'] == expected
    assert words['table'] == expected
    # Zero counts are left out of every combination.
    assert not any(' 0 ' in text or text.startswith('0 ') for lines in words['list'] for text in lines)
    # Only the combinations changed: the line itself is not called a note or settings change.
    assert all('note or settings' not in entry for entry in words['entries']), words['entries']
    assert words['notes'] == 0
    # A whole line added or removed says its groups and combinations in full.
    assert words['added'][0] == ['Added Group A (Senior grade)', 'Added Group B (Registrar grade)',
                                 'Added combination 1 (1 A + 1 B)', 'Added combination 2 (2 A)',
                                 'Added combination 3 (1 A)']
    assert words['removed'][0] == ['Removed Group A (Senior grade)', 'Removed Group B (Junior grade)',
                                   'Removed combination 1 (2 A)', 'Removed combination 2 (1 A + 1 B)',
                                   'Removed combination 3 (2 B)']


def test_unchanged_combinations_say_nothing(client_modules):
    words = said(client_modules, BEFORE[:1], [{**BEFORE[0], 'note': 'Reworded'}])
    assert words['list'] == [] and words['table'] == []
