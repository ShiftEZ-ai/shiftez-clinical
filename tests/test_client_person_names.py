"""Real compiled client helpers in Node (logic only): every name format, initial and code reads one parser under the
department's title and particle rules, and a shown label that is not the full name keeps it in the spoken name (D75).
Fictional names only."""
from packages.contracts.schemas import LABEL_PART_DEFINITIONS
from tests.test_client_codes_and_credentials import run


def test_one_parser_splits_title_given_and_family_with_its_particle(client_modules):
    got = run(client_modules, 'dom.js', 'input.map(n=>m.nameWords(n))',
              ['Dr Keiko Al Cooper', 'Prof. Layla Haddad', 'د. قرنفل البحري', 'Nico', 'rota-coordinator'])
    assert got[0] == {'title': 'Dr', 'bare': 'Keiko Al Cooper', 'given': ['Keiko'], 'family': 'Al Cooper'}
    assert got[1]['title'] == 'Prof.' and got[1]['given'] == ['Layla'] and got[1]['family'] == 'Haddad'
    assert got[2]['title'] == 'د.' and got[2]['given'] == ['قرنفل'] and got[2]['family'] == 'البحري'
    assert got[3] == {'title': '', 'bare': 'Nico', 'given': [], 'family': 'Nico'}
    assert got[4]['given'] == [] and got[4]['family'] == 'rota-coordinator'


def test_initials_and_codes_follow_the_department_lists(client_modules):
    expression = ("(()=>{const before=[m.initials('Dr Keiko Al Cooper'),m.autoCode('Dr Keiko Al Cooper'),m.autoCode('Pavel AlTurner'),"
                  "m.initials('Mr Kopofiku Orrin')];m.codeRules.titles=['Rev'];m.codeRules.particles=['Ter'];"
                  "const after=[m.initials('Rev Iris Al Walker'),m.autoCode('Iris Al Walker'),m.nameWords('Iris Al Walker').family,"
                  "m.initials('Dr Keiko Al Cooper')];return [before,after];})()")
    before, after = run(client_modules, 'dom.js', expression)
    assert before == ['KA', 'KCO', 'PTU', 'KO']
    assert after == ['IA', 'IAW', 'Walker', 'DK']


def test_label_parts_use_the_particle_and_spoken_names_keep_the_full_name(client_modules):
    expression = ("(()=>{const p={id:'p1',revision:1,display_name:'Dr Keiko Al Cooper',pager:'0000',staff_number:'00000'};"
                  "const f={level:'R2',code:'ZZQ'};return {"
                  "short:m.personLabel(p,{parts:['short','level']},f),bare:m.personLabel(p,{parts:['short'],honorific:'none'},f),"
                  "code:m.personLabel(p,{parts:['code']},f),comma:m.personLabel(p,{parts:['full','pager'],separator:'comma'},f),"
                  "spokenCode:m.spokenName('ZZQ','Dr Keiko Al Cooper'),spokenFull:m.spokenName('Dr Keiko Al Cooper · R2','Dr Keiko Al Cooper'),"
                  "known:m.personName('missing','Dr Nico Miller',{parts:['short'],honorific:'none'})};})()")
    got = run(client_modules, 'person_label.js', expression)
    assert got == {'short': 'Dr K. Al Cooper · R2', 'bare': 'K. Al Cooper', 'code': 'ZZQ', 'comma': 'Dr Keiko Al Cooper, 0000', 'spokenCode': 'ZZQ, Dr Keiko Al Cooper', 'spokenFull': 'Dr Keiko Al Cooper · R2', 'known': 'N. Miller'}


def test_only_labels_that_clash_in_a_view_expand_first_to_given_and_family_then_to_the_full_name(client_modules):
    expression = ("(()=>{const P=(id,n)=>({id,revision:1,display_name:n});"
                  "const a=P('a','Dr Keiko Al Cooper'),b=P('b','Dr Kopofiku Al Cooper'),c=P('c','Keiko Iris Al Cooper'),"
                  "d=P('d','Keiko Nico Al Cooper'),e=P('e','Nico Miller');"
                  "const view=m.distinctNames([a,b,c,d,e,e,undefined],{parts:['short']}),alone=m.distinctNames([a,e],{parts:['short']}),"
                  "full=m.distinctNames([a,b],{parts:['full']});"
                  "return {view:[a,b,c,d,e].map(view),alone:[a,b,e].map(alone),full:[a,b].map(full),nobody:view(undefined)};})()")
    got = run(client_modules, 'person_label.js', expression)
    # a and b share "Dr K. Al Cooper": given and family name tell them apart. c and d still share "Keiko Al Cooper"
    # after that, so they say their full names. e is listed twice but is one person, so it never clashes with itself.
    assert got['view'] == ['Dr Keiko Al Cooper', 'Dr Kopofiku Al Cooper', 'Keiko Iris Al Cooper', 'Keiko Nico Al Cooper', 'N. Miller']
    # Only people in the view count: b outside it keeps the short label, as does a without b.
    assert got['alone'] == ['Dr K. Al Cooper', 'Dr K. Al Cooper', 'N. Miller']
    assert got['full'] == ['Dr Keiko Al Cooper', 'Dr Kopofiku Al Cooper']  # a label without the short part is unchanged
    assert got['nobody'] == 'Unavailable record'


def test_a_name_only_label_drops_the_contact_parts_the_contract_marks_and_rows_expand_alike(client_modules):
    """A duty's supervisor line names them without contact parts (issue 2174): the parts come from the contract's own
    contact-visibility requirement, and clashes read in that label expand the rows' whole label the same way."""
    contact = {k for k, d in LABEL_PART_DEFINITIONS.items() if d.get('requires') == 'contact_visibility'}
    assert 'pager' in contact
    parts = list(LABEL_PART_DEFINITIONS)
    expression = ("(()=>{const P=(id,n,pager)=>({id,revision:1,display_name:n,pager});"
                  "const a=P('a','Dr Keiko Al Cooper','0001'),b=P('b','Dr Kopofiku Al Cooper','0002');"
                  "const label={parts:['short','pager'],separator:'comma'},bare=m.withoutContact(label);"
                  "const rows=m.distinctNames([a,b],label,bare),lines=m.distinctNames([a,b],bare),plain=m.distinctNames([a,b],label);"
                  "return {all:m.withoutContact({parts:input,honorific:'none'}),bare,rows:[a,b].map(rows),"
                  "lines:[a,b].map(lines),plain:[a,b].map(plain)};})()")
    got = run(client_modules, 'person_label.js', expression, parts)
    assert got['all'] == {'parts': [p for p in parts if p not in contact], 'honorific': 'none'}
    assert got['bare'] == {'parts': ['short'], 'separator': 'comma'}
    # Without the pager both say "Dr K. Al Cooper": the line and the row expand alike, and the row keeps its pager.
    assert got['lines'] == ['Dr Keiko Al Cooper', 'Dr Kopofiku Al Cooper']
    assert got['rows'] == ['Dr Keiko Al Cooper, 0001', 'Dr Kopofiku Al Cooper, 0002']
    assert got['plain'] == ['Dr K. Al Cooper, 0001', 'Dr K. Al Cooper, 0002']  # read in the whole label, nothing clashes


def test_paper_labels_strip_honorifics_and_expand_colliding_short_names(client_modules):
    expression = (
        "(()=>{const P=(id,n)=>({id,revision:1,display_name:n});"
        "const a=P('a','Dr. Keiko Al Cooper'),b=P('b','Prof. Kopofiku Al Cooper'),"
        "c=P('c','Dr. Keiko Iris Al Cooper'),d=P('d','Dr. Keiko Nico Al Cooper'),"
        "e=P('e','Dr. Layla Haddad');"
        "const shortPaper=m.paperLabels([a,b,c,d,e],{parts:['short'],honorific:'keep'});"
        "const fullPaper=m.paperLabels([a,b,e],{parts:['full'],honorific:'keep'});"
        "const solo=m.paperLabels([a,e],{parts:['short'],honorific:'keep'});"
        "return {shortPaper:[a,b,c,d,e].map(shortPaper),fullPaper:[a,b,e].map(fullPaper),solo:[a,e].map(solo)};})()"
    )
    got = run(client_modules, 'person_label.js', expression)
    # Honorifics stripped on paper; colliding K. Al Cooper entries expand to distinguishing / full bare names,
    # while non-colliding L. Haddad stays compact without Dr.
    assert got['shortPaper'] == [
        'Keiko Al Cooper',
        'Kopofiku Al Cooper',
        'Keiko Iris Al Cooper',
        'Keiko Nico Al Cooper',
        'L. Haddad',
    ]
    assert got['fullPaper'] == ['Keiko Al Cooper', 'Kopofiku Al Cooper', 'Layla Haddad']
    assert got['solo'] == ['K. Al Cooper', 'L. Haddad']
