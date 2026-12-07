"""keepFocus's matching (app.ts, focus_key.ts sameControl) from the real compiled client in Node: after a redraw, focus
goes back to the same control by kind and name, and where the name repeats, by its row; it never guesses."""
import json
import subprocess


def same(client_modules, had, found):
    script = (f"const m=await import({json.dumps((client_modules/'focus_key.js').as_uri())});const i=JSON.parse(process.argv[1]);"
              "console.log(JSON.stringify(m.sameControl(i.had,i.found)));")
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps({'had': had, 'found': found})],
                         capture_output=True, text=True, check=True, timeout=15)
    return json.loads(out.stdout)


def key(kind, name, row='', focus_key=None):
    item = {'kind': kind, 'name': name, 'row': row}
    if focus_key is not None:
        item['key'] = focus_key
    return item


def test_the_same_control_is_found_by_kind_and_name(client_modules):
    found = [key('button', 'Filter'), key('input:checkbox', 'View settings: Week'), key('button', 'View settings: Week')]
    assert same(client_modules, key('button', 'View settings: Week'), found) == 2
    assert same(client_modules, key('a', 'View settings: Week'), found) == -1  # another kind is another control
    assert same(client_modules, key('button', 'Gone'), found) == -1


def test_a_repeated_name_is_told_apart_by_its_row_and_never_guessed(client_modules):
    found = [key('input:checkbox', 'Select session', 's1'), key('input:checkbox', 'Select session', 's2')]
    assert same(client_modules, key('input:checkbox', 'Select session', 's2'), found) == 1
    assert same(client_modules, key('input:checkbox', 'Select session', 's3'), found) == -1
    # One control of that name: its row may have been redrawn under a new id, and it is still that control.
    assert same(client_modules, key('input:checkbox', 'Select session', 's3'), found[:1]) == 0
    # No row to tell them apart: not guessed either (Design Lead on 99adb216e).
    assert same(client_modules, key('button', 'Open'), [key('button', 'Open'), key('button', 'Open')]) == -1


def test_a_control_renamed_by_the_redraw_is_found_as_the_only_one_of_its_kind_in_its_row(client_modules):
    # A rota check landing renames a focused duty chip (it now breaks a rule); its row is its assignment (issue 2072).
    had = key('button', 'Person B, Clinic session, absent', 'a2')
    found = [key('button', 'Person A, Clinic session', 'a1'), key('button', 'Person B, Clinic session, breaks a rule: Leave', 'a2')]
    assert same(client_modules, had, found) == 1
    # Never guessed: two of its kind in the row, none in its row, no row, or another kind.
    assert same(client_modules, had, found + [key('button', 'Remove', 'a2')]) == -1
    assert same(client_modules, key('button', 'Gone', 'a3'), found) == -1
    assert same(client_modules, key('button', 'Gone'), [key('button', 'Open')]) == -1
    assert same(client_modules, key('a', 'Gone', 'a2'), found) == -1
    # A control that kept its name still wins over a renamed one in its row.
    assert same(client_modules, key('button', 'Person A, Clinic session', 'a2'), found) == 0


def test_a_renamed_toolbar_or_header_control_is_found_by_its_stable_focus_key(client_modules):
    had = key('button', 'View settings: Calendar, Week', focus_key='schedule:View settings')
    found = [
        key('button', 'Filter: Active (1 active)', focus_key='schedule:Filter'),
        key('button', 'View settings: List, Week', focus_key='schedule:View settings'),
    ]
    assert same(client_modules, had, found) == 1
    # Never guessed when the key repeats or the kind differs.
    assert same(client_modules, had, found + [key('button', 'View settings', focus_key='schedule:View settings')]) == -1
    assert same(client_modules, key('a', 'View settings', focus_key='schedule:View settings'), found) == -1
    # Row disambiguates a repeated key inside two rows.
    row_found = [
        key('button', 'Current rank', 'r1', focus_key='col:rank'),
        key('button', 'Current rank', 'r2', focus_key='col:rank'),
    ]
    assert same(client_modules, key('button', 'Current rank (sorted)', 'r2', focus_key='col:rank'), row_found) == 1
