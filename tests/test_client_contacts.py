"""The client's contact words and visibility check (contacts.ts), in Node against the server's own disclosure filter
(services/contacts.py `permits`): for every role, mode and self/colleague case they agree, so the card offers an empty
contact for editing exactly when the server would show it. Synthetic ids only."""
import json
import subprocess

from apps.api.auth import Actor
from apps.api.services import contacts
from packages.contracts import schemas as s

MODES = [{'mode': 'everyone'}, {'mode': 'self_and_admins'}, {'mode': 'roles', 'roles': []},
         *({'mode': 'roles', 'roles': [r]} for r in s.ROLE_NAMES), {'mode': 'roles', 'roles': ['coordinator', 'admin']}]


def run(client_modules, expression, payload):
    script = (f"globalThis.document={{cookie:''}};const m=await import({json.dumps((client_modules/'contacts.js').as_uri())});"
              f"const input=JSON.parse((await import('node:fs')).readFileSync(0,'utf8'));console.log(JSON.stringify({expression}));")
    # stdin, not argv: the all-roles payload exceeds Windows' 32K command line (WinError 206)
    out = subprocess.run(['node', '--input-type=module', '-e', script], input=json.dumps(payload), capture_output=True, text=True, check=True, timeout=15)
    return json.loads(out.stdout)


def test_visibility_matches_the_server_filter_for_every_role_and_mode(client_modules):
    cases = [{'roles': [role], 'person_id': me, 'visibility': v, 'target': 'person-a'}
             for role in s.ROLE_NAMES for me in ('person-a', 'person-b', None) for v in MODES]
    got = run(client_modules, 'input.map(c=>m.contactVisibleTo(c.visibility,{roles:c.roles,person_id:c.person_id},c.target))', cases)
    want = [contacts.permits(Actor('i', 'd', 'o', 'Synthetic reader', frozenset(c['roles']), c['person_id'], 's'), c['visibility'], c['target'])
            for c in cases]
    assert got == want


def test_audience_words_name_the_roles_and_every_mode(client_modules):
    got = run(client_modules, 'input.map(v=>m.contactAudience(v))',
              [{'mode': 'everyone'}, {'mode': 'self_and_admins'}, {'mode': 'roles', 'roles': ['coordinator', 'admin']}, {'mode': 'roles', 'roles': []}, None])
    assert got == ['Everyone', 'Only the person and admins', 'Coordinator, Admin', 'Nobody', 'Only the person and admins']


def test_every_contact_kind_has_exactly_one_entry_in_the_action_mapping():
    """CONTACT_KIND_ACTIONS is the one mapping the card reads: keyed by every contact kind of the contract, no more."""
    import typing
    kinds = set(typing.get_args(s.ContactTypeInput.model_fields['kind'].annotation))
    assert set(s.CONTACT_KIND_ACTIONS) == kinds
    assert set(s.CONTACT_KIND_ACTIONS.values()) <= {'call', 'email', None}


def test_contact_autocomplete_marks_only_own_contact_kinds(client_modules):
    """WCAG 2.2 SC 1.3.5 (H98): own contact inputs map each contract kind to its HTML autofill token; others stay off."""
    import typing
    kinds = sorted(typing.get_args(s.ContactTypeInput.model_fields['kind'].annotation))
    got = run(client_modules,
              '{keys:Object.keys(m.CONTACT_AUTOCOMPLETE).sort(),own:Object.fromEntries(input.map(k=>[k,m.contactAutocomplete(k,true)])),'
              'other:Object.fromEntries(input.map(k=>[k,m.contactAutocomplete(k,false)]))}',
              kinds)
    assert got['keys'] == kinds
    assert got['own'] == {'email': 'email', 'extension': 'tel-extension', 'pager': 'off', 'phone': 'tel'}
    assert got['other'] == {k: 'off' for k in kinds}


def test_contact_label_helpers_align_list_and_card_labels(client_modules):
    """S-43: People list columns and person card rows read the same configured contact-type label."""
    default_phone = next(t['name'] for t in s.DEFAULT_CONTACT_TYPES if t['legacy_field'] == 'work_phone')
    got = run(client_modules,
              '{fromDisclosed:m.legacyContactLabel("work_phone",input.disclosed,input.types,input.fallback),'
              'fromType:m.legacyContactLabel("work_phone",[],input.types,input.fallback),'
              'fromFallback:m.legacyContactLabel("work_phone",[],[],input.fallback),'
              'card:m.contactTypeLabel(input.disclosed[0],"Fallback")}',
              {'disclosed': [{'legacy_field': 'work_phone', 'name': 'On-call mobile'}],
               'types': [{'legacy_field': 'work_phone', 'name': 'Configured phone'}],
               'fallback': default_phone})
    assert got == {'fromDisclosed': 'On-call mobile', 'fromType': 'Configured phone',
                   'fromFallback': default_phone, 'card': 'On-call mobile'}
