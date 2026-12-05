"""An action a role can never take is decided once, in dom.ts roleAction, for every screen: a reader who may take it
gets it; a reader with a stake in the record (owner, co-editor or assignee) sees it disabled with the reason in words;
anyone else does not see it. Real compiled dom.ts in Node with a small fake DOM."""
import json
import subprocess

from .test_client_menu_keep import SELECTORS
from .test_client_not_yet_reason import AFTER
from .test_client_toast_save import FAKE_DOM


def test_a_role_action_is_offered_shown_disabled_with_its_reason_or_hidden(client_modules):
    script = FAKE_DOM + SELECTORS + AFTER + f"""
const dom=await import({json.dumps((client_modules / 'dom.js').as_uri())});
const make=()=>{{const b=document.createElement('button');body.append(b);return b;}};
const why='Only approvers change this';
const may=dom.roleAction(make(),true,true,why),stake=dom.roleAction(make(),false,true,why),none=dom.roleAction(make(),false,false,why);
const described=b=>(b.getAttribute('aria-describedby')||'').split(' ').filter(Boolean).map(id=>body.querySelector('#'+id)?.textContent).join(' ');
console.log(JSON.stringify({{may:{{disabled:may.disabled,described:described(may)}},stake:{{disabled:stake.disabled,described:described(stake)}},none}}));
process.exit(0);
"""
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == {'may': {'disabled': False, 'described': ''},
                                      'stake': {'disabled': True, 'described': 'Only approvers change this'},
                                      'none': None}
