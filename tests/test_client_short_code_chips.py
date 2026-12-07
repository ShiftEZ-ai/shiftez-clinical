"""Issue 2252, from the real compiled client in Node (logic only): a grid chip's service and place say their short codes
and carry the records they name (schedule_item.itemParts), and a drawn chip says words, so its grid's day columns widen,
only when one of its parts says a name (itemSaysWords): a blank code, a missing record or a words property. A card says
names and never carries records. Synthetic records only."""
import json
import subprocess


def run(client_modules, body, data):
    script = (f"const si=await import({json.dumps((client_modules/'schedule_item.js').as_uri())});const i=JSON.parse(process.argv[1]);"
              f"console.log(JSON.stringify(({body})));")
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(data)], capture_output=True, text=True, check=True, timeout=15)
    return json.loads(out.stdout)


CTX = {'catalogues': {'assignment_types': [], 'locations': [{'id': 'l1', 'name': 'Fictional Clinic, North', 'short_code': 'ZL1'},
                                                            {'id': 'l2', 'name': 'Fictional Clinic South', 'short_code': ''}],
                      'services': [{'id': 's1', 'name': 'Fictional Alpha Service', 'short_code': 'ZA1'},
                                   {'id': 's2', 'name': 'Fictional Beta Service', 'short_code': 'ZA2'},
                                   {'id': 's3', 'name': 'Fictional Gamma Service', 'short_code': ''}]}}
SESSION = {'id': 'x', 'assignment_type_id': 't', 'type_snapshot': {'name': 'Fictional review', 'short_code': 'FRV'}, 'participants': [],
           'location_id': 'l1', 'service_ids': ['s1', 's2'], 'start': '2026-10-04T05:00:00Z', 'end': '2026-10-04T09:00:00Z'}
CODE = {'key': 'code', 'on': True, 'form': 'chip'}
PLACES = [CODE, {'key': 'service', 'on': True, 'form': 'text'}, {'key': 'location', 'on': True, 'form': 'text'}]
# What a chip (or a card, `card`) draws of the session: each part's key, words and the name it stands for, the codes of
# the records it carries, and whether it says words.
DRAW = """(()=>{const p=si.itemParts(i.ctx,{...i.session,...i.change},'','UTC',i.props,{only:i.card?si.ITEM_DRAWS.card:si.ITEM_DRAWS.chip});
  return {said:p.map(x=>[x.key,x.text,x.name||'',(x.rows||[]).map(r=>r?r.short_code:null)]),words:si.itemSaysWords(p)};})()"""


def draw(client_modules, props, change=None, card=False):
    return run(client_modules, DRAW, {'ctx': CTX, 'session': SESSION, 'props': props, 'change': change or {}, 'card': card})


def test_coded_places_and_services_say_codes_and_keep_the_chip_narrow(client_modules):
    assert draw(client_modules, [CODE]) == {'said': [['code', 'FRV', '', []]], 'words': False}
    assert draw(client_modules, PLACES) == {'said': [
        ['code', 'FRV', '', []],
        ['service', 'ZA1 + ZA2', 'Fictional Alpha Service + Fictional Beta Service', ['ZA1', 'ZA2']],
        ['location', 'ZL1', 'Fictional Clinic, North', ['ZL1']]], 'words': False}


def test_a_drawn_name_says_words(client_modules):
    # One service of two without a code: the part says a name, so the chip is a words chip.
    mixed = draw(client_modules, PLACES, {'service_ids': ['s1', 's3']})
    assert mixed['said'][1] == ['service', 'ZA1 + Fictional Gamma Service', 'Fictional Alpha Service + Fictional Gamma Service', ['ZA1', '']]
    assert mixed['words'] is True
    assert draw(client_modules, PLACES, {'location_id': 'l2'})['words'] is True                     # a blank code
    assert draw(client_modules, PLACES, {'location_id': 'gone'})['words'] is True                   # no such record
    assert draw(client_modules, [CODE, {'key': 'time', 'on': True, 'form': 'text'}])['words'] is True  # a words property


def test_a_card_says_names_and_carries_no_records(client_modules):
    card = draw(client_modules, PLACES, card=True)
    assert ['service', 'Fictional Alpha Service + Fictional Beta Service', '', []] in card['said']
    assert ['location', 'Fictional Clinic, North', '', []] in card['said']
