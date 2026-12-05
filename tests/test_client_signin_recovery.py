"""The account boundary shared by password and institutional sign-in recovery."""
import json
import subprocess


def run_client(client_modules, body):
    module = (client_modules / 'signin_recovery.js').as_uri()
    script = f"""const m=await import({json.dumps(module)});
    const storage=new Map();
    globalThis.sessionStorage={{
      getItem:key=>storage.get(key)??null,
      setItem:(key,value)=>storage.set(key,value),
      removeItem:key=>storage.delete(key)
    }};
    {body}"""
    result = subprocess.run(['node', '--input-type=module', '-e', script],
                            capture_output=True, text=True, check=True, timeout=15)
    return json.loads(result.stdout)


def test_recovery_keeps_an_editor_only_for_the_same_account_and_department(client_modules):
    assert run_client(client_modules, """
      const key=(identity_id,id)=>m.recoveryAccountKey({identity_id,department:{id}});
      const original=key('account-a','department-a');
      console.log(JSON.stringify([
        key('account-a','department-a')===original,
        key('account-b','department-a')===original,
        key('account-a','department-b')===original
      ]));
    """) == [True, False, False]


def test_provider_completion_signals_only_its_attempt_and_clears_tab_storage(client_modules):
    assert run_client(client_modules, """
      const id='10000000-0000-4000-8000-000000000001';
      const otherId='10000000-0000-4000-8000-000000000002';
      const origin='https://app.test';
      const launch=m.providerRecoveryTab(new URL(m.providerRecoveryLink(id,true),origin),false);
      const redirect=new URL(m.providerRecoveryStart(launch.id,launch.remember),origin);
      const hash=redirect.searchParams.get('next');
      const returned=new URL('/'+hash,origin);
      const unpaired=m.providerRecoveryTab(returned,false);
      m.rememberProviderRecovery(launch.id);
      const mismatched=m.providerRecoveryTab(new URL('/'+hash.replace(id,otherId),origin),false);
      const choice=m.providerRecoveryTab(new URL('/',origin),true);
      const ordinary=m.providerRecoveryTab(new URL('/',origin),false);
      const complete=m.providerRecoveryTab(returned,false);
      const values=[...storage.values()];
      const channel=m.providerRecoveryChannel(id);
      const received=new Promise(resolve=>channel.onmessage=event=>resolve(event.data));
      m.finishProviderRecovery(otherId,'Another attempt ended');
      m.finishProviderRecovery(complete.id,true);
      const result=await received;
      channel.close();
      console.log(JSON.stringify([launch,redirect.searchParams.get('remember_me'),unpaired,
        mismatched,choice,ordinary,complete,values,result,storage.size]));
    """) == [
        {'id': '10000000-0000-4000-8000-000000000001', 'launch': True, 'remember': True},
        'true', None, None,
        {'id': '10000000-0000-4000-8000-000000000001', 'launch': False, 'remember': False},
        None,
        {'id': '10000000-0000-4000-8000-000000000001', 'launch': False, 'remember': False},
        ['10000000-0000-4000-8000-000000000001'], True, 0,
    ]
