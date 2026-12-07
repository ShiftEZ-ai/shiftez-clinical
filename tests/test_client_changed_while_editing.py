"""Shared changed-while-editing notice (changed_while_editing.ts): live pulse deferral immediately warns open forms
for matching scopes, ignores unrelated scopes and detached forms, handles STALE_REVISION refusals through the same
notice without weakening overwrite protection, clears cleanly on Reload, and cleans up on session reset."""
import json
import subprocess
from pathlib import Path

from tests.test_client_form_answers import FORM_DOM

SRC = Path(__file__).resolve().parents[1] / 'apps/web/src'


def test_changed_while_editing_helper_lifecycle_in_node(client_modules):
    script = FORM_DOM + r"""
globalThis.window=Object.assign(new EventTarget(),{setTimeout,clearTimeout,innerHeight:900,innerWidth:1440,scrollY:0,
  location:{origin:'http://localhost',pathname:'/',hash:'',href:'http://localhost/'}});
const api=await import(""" + json.dumps((client_modules / 'api.js').as_uri()) + r""");
const dom=await import(""" + json.dumps((client_modules / 'dom.js').as_uri()) + r""");
const mod=await import(""" + json.dumps((client_modules / 'changed_while_editing.js').as_uri()) + r""");

const makeSlot=()=>{const s=dom.el('div',{});document.body.append(s);return s;};
const out={};

// 1. Immediate appearance on matching live pulse; no false trigger on unrelated scope or mismatched id.
let reloads=0;
const s1=makeSlot();
const w1=mod.watchChangedWhileEditing({slot:s1,what:'department settings',scopes:['settings'],id:'dept-1',
  reload:()=>{reloads++;}});
mod.notifyChangedWhileEditing([{scope:'requests',id:null}]);
out.unrelatedScope=s1.children.length;
mod.notifyChangedWhileEditing([{scope:'settings',id:'dept-2'}]);
out.unrelatedId=s1.children.length;
mod.notifyChangedWhileEditing([{scope:'settings',id:'dept-1'}]);
const liveNotice=s1.children[0];
out.live={
  shown:!!liveNotice,
  cls:liveNotice?.className,
  role:liveNotice?.getAttribute('role'),
  text:liveNotice?.textContent,
  hasReload:!!liveNotice?.querySelector('button'),
};

// 2. Clicking Reload runs reload callback and clears the notice.
liveNotice.querySelector('button').click();
await settle();
out.afterReload={reloads,remaining:s1.children.length};

// 3. Reload returning false (e.g., leave guard cancelled) keeps the notice visible.
let cancelReloads=0;
const sCancel=makeSlot();
const wCancel=mod.watchChangedWhileEditing({slot:sCancel,what:'Where is everyone settings',scopes:['settings'],
  reload:()=>{cancelReloads++;return false;}});
mod.notifyChangedWhileEditing([{scope:'settings',id:null}]);
sCancel.children[0].querySelector('button').click();
await settle();
out.cancelledReload={cancelReloads,stillShown:sCancel.children.length===1};
wCancel.stop();sCancel.remove();

// 4. Async check(): false does not show; true shows immediately; detached form is ignored and unregistered.
let checkResult=false,checks=0;
const s2=makeSlot();
mod.watchChangedWhileEditing({slot:s2,what:'notification settings',scopes:['settings'],
  reload:()=>{},check:async()=>{checks++;return checkResult;}});
mod.notifyChangedWhileEditing([{scope:'settings',id:null}]);
await settle();
out.checkFalse={checks,shown:s2.children.length};
checkResult=true;
mod.notifyChangedWhileEditing([{scope:'settings',id:null}]);
await settle();
out.checkTrue={checks,shown:s2.children.length,role:s2.children[0]?.getAttribute('role')};
const sDetached=makeSlot();
let detachedChecks=0;
mod.watchChangedWhileEditing({slot:sDetached,what:'sign-in settings',scopes:['settings'],
  reload:()=>{},check:async()=>{detachedChecks++;return true;}});
sDetached.remove();
mod.notifyChangedWhileEditing([{scope:'settings',id:null}]);
await settle();
out.detached={detachedChecks,shown:sDetached.children.length};

// 5. STALE_REVISION fallback uses the same shared notice (role=alert); other errors return false.
const s3=makeSlot();
const w3=mod.watchChangedWhileEditing({slot:s3,what:'sign-in settings',scopes:['settings','access'],reload:()=>{}});
out.otherError=w3.refused(new api.ApiError('VALIDATION','Bad value',422));
out.otherShown=s3.children.length;
out.staleHandled=w3.refused(new api.ApiError('STALE_REVISION','Changed elsewhere',409));
const staleNotice=s3.children[0];
out.stale={
  cls:staleNotice?.className,
  role:staleNotice?.getAttribute('role'),
  text:staleNotice?.textContent,
  reloadLabel:staleNotice?.querySelector('button')?.textContent,
};

// 6. Cleanup on onSessionReset clears active watchers, existing notices, and cancels in-flight checks.
let resolveLate;
const s4=makeSlot();
mod.watchChangedWhileEditing({slot:s4,what:'times of day',scopes:['settings'],reload:()=>{},
  check:()=>new Promise(r=>{resolveLate=r;})});
mod.notifyChangedWhileEditing([{scope:'settings',id:null}]);
await settle();
api.clearSessionState();
resolveLate(true);
await settle();
out.afterReset={s3Cleared:s3.children.length,s4NotShown:s4.children.length};
// A subsequent pulse after session reset must not re-trigger cleared watchers.
mod.notifyChangedWhileEditing([{scope:'settings',id:null}]);
await settle();
out.afterResetPulse={s1:s1.children.length,s2:s2.children.length,s3:s3.children.length,s4:s4.children.length};

console.log(JSON.stringify(out));process.exit(0);"""
    run = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr
    got = json.loads(run.stdout)
    assert got['unrelatedScope'] == 0
    assert got['unrelatedId'] == 0
    assert got['live']['shown'] is True
    assert got['live']['cls'] == 'notice warning'
    assert got['live']['role'] == 'status'
    assert 'Someone else changed the department settings while you were editing' in got['live']['text']
    assert got['live']['hasReload'] is True
    assert got['afterReload'] == {'reloads': 1, 'remaining': 0}
    assert got['cancelledReload'] == {'cancelReloads': 1, 'stillShown': True}
    assert got['checkFalse'] == {'checks': 1, 'shown': 0}
    assert got['checkTrue'] == {'checks': 2, 'shown': 1, 'role': 'status'}
    assert got['detached'] == {'detachedChecks': 0, 'shown': 0}
    assert got['otherError'] is False and got['otherShown'] == 0
    assert got['staleHandled'] is True
    assert got['stale']['cls'] == 'notice warning'
    assert got['stale']['role'] == 'alert'
    assert 'Someone else changed the sign-in settings' in got['stale']['text']
    assert got['stale']['reloadLabel'] == 'Reload'
    assert got['afterReset'] == {'s3Cleared': 0, 's4NotShown': 0}
    assert got['afterResetPulse'] == {'s1': 0, 's2': 0, 's3': 0, 's4': 0}


def test_only_shared_helper_renders_settings_changed_while_editing_notice():
    """Single source of truth: no separate settings stale-notice builders remain across apps/web/src."""
    owners = [p.name for p in sorted(SRC.glob('*.ts')) if p.name != 'generated.ts'
              and 'Someone else changed the ' in p.read_text(encoding='utf-8')]
    assert owners == ['changed_while_editing.ts'], owners
    for name in ('app.ts', 'times_of_day.ts', 'notifications.ts', 'sign_in_config.ts', 'integrations.ts'):
        text = (SRC / name).read_text(encoding='utf-8')
        assert 'watchChangedWhileEditing(' in text, f'{name} must use watchChangedWhileEditing'
    assert 'function settingsMoved(' not in (SRC / 'app.ts').read_text(encoding='utf-8')
