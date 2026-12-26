"""A :has() rule never restyles the whole page.

When an element is added or removed, the browser restyles what the subjects of every rule with `:has()` before its subject
could match, for all such rules together. One subject that names nothing (`body:has(.x) .y>:not(.z)`), or that names
something every page is full of (`div`, `span`, `.pchip`), makes each added element restyle the page: 2,645 elements for
one toast on a month of 830 sessions. Name the subject's class, or put the `:has()` on the subject itself
(tests/test_browser_perf.py counts the elements)."""
import re

from .test_web_css_tokens import PUBLIC

# Every style file: some are linked by index.html, the others load with the page that needs them.
SHEETS = {path.name: path.read_text(encoding='utf-8') for path in sorted((PUBLIC / 'assets').glob('*.css'))}

# What a Schedule holds hundreds of: by tag, by an attribute (looked up by its name alone, whatever the value) or by class.
PLENTIFUL = {'', '*', 'div', 'span', 'b', 'small', 'strong', 'button', 'input', 'label', 'svg', '[role=tab]', '[role=row]',
             '[role=gridcell]', '[aria-hidden]', '[aria-hidden=true]', '.icon', '.wb-icon', '.sr-only', '.pchip', '.pchip-name',
             '.wk-cell', '.wk-cell-mark'}


def split(text, separators):
    """`text` split at `separators` outside brackets."""
    parts, depth, start = [], 0, 0
    for i, c in enumerate(text):
        depth += (c in '([') - (c in ')]')
        if not depth and c in separators:
            parts.append(text[start:i])
            start = i + 1
    return [p.strip() for p in [*parts, text[start:]] if p.strip()]


def compounds(selector):
    return split(selector, ' >~+')


def named(compound):
    """What the browser can look `compound` up by: each :is()/:where() choice apart, other pseudo-classes left out."""
    choices = re.search(r':(?:is|where)\(((?:[^()]|\([^()]*\))*)\)', compound)
    if choices:
        rest = compound[:choices.start()] + compound[choices.end():]
        return [n for c in split(choices[1], ',') for n in named(compounds(c)[-1] + rest)]
    bare = compound
    while (less := re.sub(r'::?[\w-]+(\([^()]*\))?', '', bare)) != bare:
        bare = less
    return [bare]


def selectors(css):
    css = re.sub(r'/\*.*?\*/', '', css, flags=re.S)
    return [s for head in re.findall(r'([^{};]+)\{', css) if not head.strip().startswith('@') for s in split(head, ',')]


def broad(selector):
    *before, subject = compounds(selector)
    return any(':has(' in c for c in before) and bool(PLENTIFUL & set(named(subject)))


def test_the_check_reads_selectors_as_the_browser_does():
    for selector in ('body:has(.dock-panel) .t td.a>:not(.b,.c)', '.page:not(:has(>div>.x))>div:has(>.y)', '.n:has(>.b)>span',
                     '.c:has(.l) .pchip', '.p:has(>.t)>:is(.pchip-name,.pl-narrow)', 'html:has(dialog:modal) :is(.a,div)', '.f:has(>.x)>label',
                     '.l:has([role=tab]:nth-of-type(9)) [role=tab]', '.c:has(.x)>.y>[aria-hidden]', '.t:is(:hover,:has(.x))>.y>svg:first-child'):
        assert broad(selector), selector
    for selector in ('.t>span:has(~.b)', 'body:has(.dock-panel) .t :is(.button,.why)', '.n:is(.a,.b)>span', '.a:has(>.b) td.c',
                     'html:has(.x) #main', '.a:has(+.b) [data-col=when]', '.page>div:has(>.y):not(:has(>.x))',
                     '.f>label:has(~.x)', '.l:has([role=tab]:nth-of-type(9)) .tab-one'):
        assert not broad(selector), selector


def test_no_has_rule_has_a_subject_the_page_is_full_of():
    offenders = [f'{sheet}: {s}' for sheet, css in SHEETS.items() for s in selectors(css) if broad(s)]
    assert not offenders, "name the subject's class, or put :has() on the subject itself:\n" + '\n'.join(offenders)
