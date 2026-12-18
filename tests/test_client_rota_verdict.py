"""The shared rotaOutdated helper follows the authoritative detail verdict when one is loaded, and review help names
people, availability, mandatory rules, and advisory score rechecks in plain words."""
import json
import subprocess

from .test_client_autoschedule_live import FAKE_DOM, GLOBALS

ALWAYS_HELP = (
    'If a change to the rota’s people, their availability or a mandatory rule reaches its duties or a rule applied '
    'to them (such as a quota, a leave buffer or rotation leave) after it is submitted, it must be submitted again. '
    'A change that reaches neither, or a change to an advisory rule, keeps the review, and the approver rechecks '
    'its scores.'
)
NAMED_REASON = 'Approved meeting overlaps a duty on 4 October.'
OUTDATED_LEAD = (
    'Rules, people or availability changed after it was submitted, so it can’t be approved. '
    'Decisions stay recorded. The coordinator reopens it, checks it and submits it again.'
)


def run(client_modules, row, detail):
    script = (f"globalThis.document={{cookie:''}};const m=await import({json.dumps((client_modules/'dom.js').as_uri())});"
              "console.log(JSON.stringify(m.rotaOutdated(JSON.parse(process.argv[1]), JSON.parse(process.argv[2]))));")
    result = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(row), json.dumps(detail)],
                            capture_output=True, text=True, check=True, timeout=15)
    return json.loads(result.stdout)


def test_rota_outdated_covers_stale_inputs_and_detail_presence_matrix(client_modules):
    row = {'status': 'approved', 'outdated': True}
    assert run(client_modules, row, {'review_progress': {'stale_inputs': True}}) is True
    assert run(client_modules, row, {'review_progress': {'stale_inputs': False}}) is False
    assert run(client_modules, row, {'review_progress': {}}) is False
    assert run(client_modules, row, None) is True
    assert run(client_modules, {**row, 'outdated': False}, None) is False
    assert run(client_modules, {'status': 'approved'}, None) is False


def test_review_help_names_people_availability_and_mandatory_rules(client_modules):
    script = (
        GLOBALS + FAKE_DOM + "document.createElementNS=(ns,t)=>new N(t);"
        "N.prototype.addEventListener=function(){};"
        f"const gov=await import({json.dumps((client_modules/'governance.js').as_uri())});"
        "const ctx={me:{organisation:{timezone:'UTC'},roles:['approver']},catalogues:{policies:[]}};"
        "const base={workspace:{rule_adjustments:[]},review_progress:{route:{name:'Independent approval (built-in)',"
        "mode:'routine',route_id:null},steps:[{key:'s1',label:'Independent approval',role:'approver',"
        "approved_count:0,approvals_required:1,complete:false,due_at:null}],pending_step:{key:'s1',"
        "label:'Independent approval',role:'approver',approved_count:0,approvals_required:1,complete:false,due_at:null},"
        "complete:false}};"
        "const tipOf=node=>node.all().find(n=>n.getAttribute('aria-label')==='About this review')?.getAttribute('data-tip')??null;"
        "const current=gov.reviewPanel(ctx,{...base,review_progress:{...base.review_progress,stale_inputs:false}});"
        "const stale=gov.reviewPanel(ctx,{...base,review_progress:{...base.review_progress,stale_inputs:true}});"
        "const named=gov.reviewPanel(ctx,{...base,review_progress:{...base.review_progress,stale_inputs:true,"
        f"resubmit_reason:{json.dumps(NAMED_REASON)}}}}});"
        "console.log(JSON.stringify({fnCurrent:gov.reviewHelpText(false),fnStale:gov.reviewHelpText(true),"
        "panelCurrent:tipOf(current),panelStale:tipOf(stale),panelNamed:tipOf(named)}));"
    )
    result = subprocess.run(['node', '--input-type=module', '-e', script],
                            capture_output=True, text=True, check=True, timeout=15)
    got = json.loads(result.stdout)
    # Issue 2470: a named reason replaces the generic lead; without one the generic lead stays.
    assert got.pop('panelNamed') == (f'{NAMED_REASON} It can’t be approved. Decisions stay recorded. '
                                     f'The coordinator reopens it, checks it and submits it again. {ALWAYS_HELP}')
    assert got['fnCurrent'] == ALWAYS_HELP
    assert got['panelCurrent'] == ALWAYS_HELP
    assert got['fnStale'] == f'{OUTDATED_LEAD} {ALWAYS_HELP}'
    assert got['panelStale'] == f'{OUTDATED_LEAD} {ALWAYS_HELP}'
    for text in got.values():
        lowered = text.lower()
        assert 'people' in lowered and 'availability' in lowered and 'mandatory rule' in lowered
        assert 'advisory rule' in lowered and 'rechecks its scores' in lowered
        assert 'review inputs' not in lowered and 'resubmission' not in lowered
