"""Client-side proration basis/weekdays formatting, preservation and quota explanation wording."""
import json
import subprocess


def _run(client_modules, expression, payload=None):
    script = (
        f"const rc=await import({json.dumps((client_modules / 'rule_catalogue.js').as_uri())});"
        f"const f=await import({json.dumps((client_modules / 'forms.js').as_uri())});"
        f"const fi=await import({json.dumps((client_modules / 'findings.js').as_uri())});"
        f"const d=await import({json.dumps((client_modules / 'dom.js').as_uri())});"
        f"const p=JSON.parse(process.argv[1]);console.log(JSON.stringify({expression}));"
    )
    out = subprocess.run(
        ['node', '--input-type=module', '-e', script, json.dumps(payload)],
        capture_output=True, text=True, check=True, timeout=15,
    )
    return json.loads(out.stdout)


def test_proration_setting_words_and_values_format_in_week_order(client_modules):
    result = _run(
        client_modules,
        "(()=>{const ctx={catalogues:{}},names={label:(_,v)=>v,tag:()=>undefined};"
        "d.setWeekStart(6,'UTC');"
        "const sundayFirst={basis:Object.fromEntries(p.bases.map(b=>[b,rc.settingValue(ctx,names,'proration_basis',b)])),"
        "weekdays:rc.settingValue(ctx,names,'proration_weekdays',[0,3,6]),"
        "clearedNull:rc.settingValue(ctx,names,'proration_weekdays',null),"
        "clearedUndef:rc.settingValue(ctx,names,'proration_weekdays',undefined),"
        "clearedEmpty:rc.settingValue(ctx,names,'proration_weekdays',[]),"
        "labels:[rc.settingWords('block_quota','proration_basis'),rc.settingWords('block_quota','proration_weekdays')]};"
        "d.setWeekStart(0,'UTC');"
        "return {...sundayFirst,mondayFirst:rc.settingValue(ctx,names,'proration_weekdays',[0,3,6])};})()",
        {'bases': ['department_days', 'rotation_weekdays', 'countable_session_days', 'eligible_duty_days']},
    )
    assert result['labels'] == ['Proration basis', 'Proration weekdays']
    assert result['basis'] == {
        'department_days': 'Department days',
        'rotation_weekdays': 'Rotation weekdays',
        'countable_session_days': 'Countable session days',
        'eligible_duty_days': 'Eligible duty days',
    }
    assert result['weekdays'] == 'Sunday, Monday, Thursday'
    assert result['mondayFirst'] == 'Monday, Thursday, Sunday'
    assert result['clearedNull'] == 'Every working day'
    assert result['clearedUndef'] == 'Every working day'
    assert result['clearedEmpty'] == 'Every working day'


def test_legacy_block_quota_form_preserves_proration_basis_and_weekdays(client_modules):
    result = _run(
        client_modules,
        "{both:f.preservedProration({proration_basis:'eligible_duty_days',proration_weekdays:[0,3]}),"
        "weekdaysOnly:f.preservedProration({proration_weekdays:[3]}),"
        "nullWeekdays:f.preservedProration({proration_basis:'rotation_weekdays',proration_weekdays:null}),"
        "empty:f.preservedProration({})}",
    )
    assert result == {
        'both': {'proration_basis': 'eligible_duty_days', 'proration_weekdays': [0, 3]},
        'weekdaysOnly': {'proration_weekdays': [3]},
        'nullWeekdays': {'proration_basis': 'rotation_weekdays'},
        'empty': {},
    }


def test_quota_proration_explanation_names_each_basis_and_selected_weekdays(client_modules):
    cases = [
        {'configured_amount': 2, 'amount': 1, 'working_days': 1, 'full_working_days': 5},
        {'configured_amount': 6, 'amount': 3, 'working_days': 2, 'full_working_days': 5, 'basis': 'rotation_weekdays'},
        {'configured_amount': 6, 'amount': 4, 'working_days': 1, 'full_working_days': 2, 'basis': 'countable_session_days',
         'planned_days': 14, 'window_days': 21, 'weekdays': [0, 3]},
        {'configured_amount': 5, 'amount': 3, 'working_days': 1, 'full_working_days': 2, 'basis': 'eligible_duty_days',
         'weekdays': [0, 3, 6]},
        {'configured_amount': 6, 'amount': 6, 'working_days': 2, 'full_working_days': 2, 'basis': 'eligible_duty_days',
         'weekdays': [0, 3]},
        {'configured_amount': 5, 'amount': 5, 'working_days': 0, 'full_working_days': 0, 'basis': 'eligible_duty_days'},
        {'configured_amount': 5, 'amount': 0, 'working_days': 0, 'full_working_days': 0, 'basis': 'eligible_duty_days',
         'planned_days': 3, 'window_days': 7},
    ]
    result = _run(
        client_modules,
        "(()=>{d.setWeekStart(6,'UTC');return p.map(x=>({prorated:fi.prorated(x),calc:fi.prorationCalculation(x)}));})()",
        cases,
    )
    assert result == [
        {'prorated': ' (prorated: 1 of 5 days)', 'calc': '2 prorated by working days'},
        {'prorated': ' (prorated: 2 of 5 days by rotation schedule)', 'calc': '6 prorated by rotation weekdays'},
        {'prorated': ' (prorated: 1 of 2 matching session days, 14 of 21 planned days on Mon, Thu)',
         'calc': '6 prorated by matching session days on Mon, Thu'},
        {'prorated': ' (prorated: 1 of 2 eligible duty days on Sun, Mon, Thu)',
         'calc': '5 prorated by eligible duty days on Sun, Mon, Thu'},
        {'prorated': ' (2 of 2 eligible duty days on Mon, Thu)',
         'calc': '6 prorated by eligible duty days on Mon, Thu'},
        {'prorated': ' (0 of 0 eligible duty days, configured amount retained)',
         'calc': '5 prorated by eligible duty days'},
        {'prorated': ' (prorated: 0 of 0 eligible duty days, 3 of 7 planned days)',
         'calc': '5 prorated by eligible duty days'},
    ]
