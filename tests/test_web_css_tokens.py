"""Colours come from tokens (DESIGN.md: "Tokens first; components use tokens only"; audit X-05, X-26, X-32).

Source scans of the app's linked stylesheets: every hex colour lives in a token block, so a rule written after them cannot keep a light-only
literal that stays the same in dark mode; the dark tokens written twice (the explicit [data-theme=dark] block and the
prefers-color-scheme copy for "system") stay identical; and badges have exactly one tone vocabulary (dom.ts Tone)."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PUBLIC = ROOT / 'apps/web/public'
SHEETS = {href: (PUBLIC / href.lstrip('/')).read_text(encoding='utf-8')
          for href in re.findall(r'<link\b[^>]*href="(/assets/[^"?]+\.css)"', (PUBLIC / 'index.html').read_text(encoding='utf-8'))}
CSS = SHEETS['/assets/app.css']
ALL_CSS = '\n'.join(SHEETS.values())
DOM = (ROOT / 'apps/web/src/dom.ts').read_text(encoding='utf-8')
HEX = re.compile(r'#[0-9a-fA-F]{3,8}\b')


def block(start):
    """The text of the `{…}` block that opens at the first `{` after `start` (balanced braces)."""
    i = CSS.index('{', CSS.index(start))
    depth = 0
    for j in range(i, len(CSS)):
        depth += {'{': 1, '}': -1}.get(CSS[j], 0)
        if depth == 0:
            return CSS[i + 1:j]
    raise AssertionError(f'unbalanced block after {start}')


def declarations(text):
    return sorted(d.strip() for d in text.replace('\n', '').split(';') if d.strip())


def test_the_two_dark_token_blocks_are_identical():
    explicit = block(':root[data-theme=dark]')
    system = block('@media (prefers-color-scheme:dark){:root:not([data-theme=light])')
    system = system[system.index('{') + 1:system.rindex('}')]
    assert declarations(explicit) == declarations(system)


def test_no_hex_colour_outside_the_token_blocks():
    tokens_end = CSS.index('/* ---------- Base ---------- */')
    offenders = []
    for path, text in SHEETS.items():
        start = tokens_end if path == '/assets/app.css' else 0
        for n, line in enumerate(text[start:].splitlines(), text[:start].count('\n') + 1):
            # A mask's opaque stop is not a colour anyone sees (mask-image only reads alpha).
            literal = [h for h in HEX.findall(line) if not ('mask-image' in line and h == '#000')]
            if literal:
                offenders.append(f'{path}:{n}: {", ".join(literal)}')
    assert not offenders, 'use a token from the :root blocks instead:\n' + '\n'.join(offenders)


def test_badges_have_one_tone_vocabulary():
    tones = re.search(r"export type Tone=([^;]+);", DOM).group(1)
    allowed = set(re.findall(r"'(\w+)'", tones))
    assert allowed == {'ok', 'warn', 'err', 'info', 'draft', 'neutral'}
    named = set(re.findall(r'\.badge\.([a-z]+)\b', ALL_CSS))
    # Any other .badge.<word> is a layout or kind class, never a second word for a tone.
    synonyms = {'success', 'warning', 'error', 'published', 'approved', 'covered', 'submitted', 'queued', 'gap',
                'failed', 'running', 'superseded', 'cancelled'}
    assert not named & synonyms, named & synonyms
    assert allowed - {'draft', 'neutral'} <= named | {'neutral'}


def test_all_css_vars_defined():
    """FE-04: a `var(--x)` with no definition computes to `initial` (square corners, no fill); every custom property used
    is declared in a linked stylesheet or set at run time by the client (`style.setProperty('--x', …)`)."""
    ts = ''.join(p.read_text(encoding='utf-8') for p in (ROOT / 'apps/web/src').glob('*.ts'))
    defined = set(re.findall(r'(--[\w-]+)\s*:', ALL_CSS)) | set(re.findall(r"""['"`](--[\w-]+)""", ts))
    used = set(re.findall(r'var\(\s*(--[\w-]+)', ALL_CSS))
    assert not used - defined, sorted(used - defined)


def _luminance(hex_colour):
    h = hex_colour.lstrip('#')
    channels = [int(h[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    r, g, b = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _contrast(a, b):
    x, y = sorted([_luminance(a), _luminance(b)])
    return (y + 0.05) / (x + 0.05)


def test_placeholder_text_is_4_5_to_1_on_every_field_background_in_both_themes():
    """QA-120 (WCAG 2.2 SC 1.4.3): placeholder text is information. The one ::placeholder rule reads a token, and that
    token is at least 4.5:1 on every surface a field is drawn on, in light and in both dark blocks."""
    rules = re.findall(r'(?:^|[}\s])::placeholder\{([^}]*)\}', ALL_CSS)
    assert len(rules) == 1, rules
    token = re.search(r'color:var\((--[\w-]+)\)', rules[0]).group(1)
    assert 'opacity:1' in rules[0]
    blocks = {'light': block(':root,.export-sheet'), 'dark': block(':root[data-theme=dark]'),
              'system dark': block('@media (prefers-color-scheme:dark){:root:not([data-theme=light])')}
    low = {}
    for theme, text in blocks.items():
        values = dict(re.findall(r'(--[\w-]+):(#[0-9A-Fa-f]{6})\b', text))
        for bg in ('--surface', '--subtle', '--sub', '--hover', '--bg'):
            ratio = _contrast(values[token], values[bg])
            if ratio < 4.5:
                low[f'{theme} {token} on {bg}'] = round(ratio, 2)
    assert not low, low


def test_the_chosen_segment_has_a_3_to_1_boundary_against_its_track_in_both_themes():
    """D-076 / X-1 (WCAG 2.2 SC 1.4.11): the selected option of every segmented control is told from its track by a
    boundary of at least 3:1, not by a background two shades apart. One rule draws it for every segmented control."""
    rules = re.findall(r'\.segmented button\[aria-checked=true\][^{]*\{([^}]*)\}', CSS)
    assert len(rules) == 1, rules
    token = re.search(r'inset 0 0 0 1px var\((--[\w-]+)\)', rules[0]).group(1)
    blocks = {'light': block(':root,.export-sheet'), 'dark': block(':root[data-theme=dark]'),
              'system dark': block('@media (prefers-color-scheme:dark){:root:not([data-theme=light])')}
    low = {}
    for theme, text in blocks.items():
        values = dict(re.findall(r'(--[\w-]+):(#[0-9A-Fa-f]{6})\b', text))
        for bg in ('--sub', '--surface'):  # the track, and the chosen option's own fill
            ratio = _contrast(values[token], values[bg])
            if ratio < 3:
                low[f'{theme} {token} on {bg}'] = round(ratio, 2)
    assert not low, low


def test_pressed_weekdays_and_property_grips_meet_3_to_1_in_both_themes():
    """D-059 (SC 1.4.11): a pressed weekday is told by its accent border, and the Properties drag grip (an operable icon)
    is drawn in a 3:1 token, on --surface in light and both dark blocks."""
    pressed = re.search(r'\.vs-days button\[aria-pressed=true\][^{]*\{[^}]*border-color:var\((--[\w-]+)\)', CSS).group(1)
    grip = re.search(r'\.vs-prop \.grip\{[^}]*color:var\((--[\w-]+)\)', CSS).group(1)
    blocks = {'light': block(':root,.export-sheet'), 'dark': block(':root[data-theme=dark]'),
              'system dark': block('@media (prefers-color-scheme:dark){:root:not([data-theme=light])')}
    low = {}
    for theme, text in blocks.items():
        values = dict(re.findall(r'(--[\w-]+):(#[0-9A-Fa-f]{6})\b', text))
        for token in (pressed, grip):
            ratio = _contrast(values[token], values['--surface'])
            if ratio < 3:
                low[f'{theme} {token}'] = round(ratio, 2)
    assert not low, low


def test_month_days_outside_the_range_read_at_4_5_to_1_in_both_themes():
    """WCAG 2.2 SC 1.4.3: a Month's days of the last or next month are told apart by their grey, their month word and
    their empty cells, never faded with opacity; their day number and month word take a token that keeps 4.5:1 on that
    grey (--sub) in light and in both dark blocks."""
    faded = [s for s, b in re.findall(r'([^{}]*\.mo-out[^{}]*)\{([^{}]*)\}', CSS) if 'opacity' in b]
    assert not faded, faded
    number = re.search(r'\.wk-day\.mo-out \.wk-day-top strong[^{]*\{color:var\((--[\w-]+)\)', CSS).group(1)
    word = re.search(r'\.wk-day-top>span:not\(\.wk-cov\)\{color:var\((--[\w-]+)\)', CSS).group(1)
    blocks = {'light': block(':root,.export-sheet'), 'dark': block(':root[data-theme=dark]'),
              'system dark': block('@media (prefers-color-scheme:dark){:root:not([data-theme=light])')}
    low = {}
    for theme, text in blocks.items():
        values = dict(re.findall(r'(--[\w-]+):(#[0-9A-Fa-f]{6})\b', text))
        for token in {number, word}:
            ratio = _contrast(values[token], values['--sub'])
            if ratio < 4.5:
                low[f'{theme} {token} on --sub'] = round(ratio, 2)
    assert not low, low


def test_more_icon_button_meets_3_to_1_and_dots_stroke_is_legible():
    """S-13 (WCAG 2.2 SC 1.4.11): More (⋯) icon buttons use a >= 3:1 foreground token in light and both dark blocks,
    and the dots glyph uses a stroke width thick enough to render solidly at 16 px."""
    icon_btn = re.search(r'\.icon-button\{[^}]*color:var\((--[\w-]+)\)', CSS).group(1)
    dt_more = re.search(r'\.dt-more\{[^}]*color:var\((--[\w-]+)\)', CSS).group(1)
    dots_stroke = float(re.search(r'\.icon\[data-icon=dots\]\{[^}]*stroke-width:([\d.]+)', CSS).group(1))
    assert dots_stroke >= 3.0, dots_stroke
    blocks = {'light': block(':root,.export-sheet'), 'dark': block(':root[data-theme=dark]'),
              'system dark': block('@media (prefers-color-scheme:dark){:root:not([data-theme=light])')}
    low = {}
    for theme, text in blocks.items():
        values = dict(re.findall(r'(--[\w-]+):(#[0-9A-Fa-f]{6})\b', text))
        for token in {icon_btn, dt_more}:
            for bg in ('--surface', '--subtle', '--sub'):
                ratio = _contrast(values[token], values[bg])
                if ratio < 3:
                    low[f'{theme} {token} on {bg}'] = round(ratio, 2)
    assert not low, low


def test_focus_visible_indicators_meet_3_to_1_in_both_themes():
    """WCAG 2.2 SC 1.4.11 / 2.4.7 / 2.4.13: every :focus-visible outline or stroke token meets >= 3:1 contrast on page
    surfaces in light and both dark blocks, and low-contrast --accent-ring is never used as a sole :focus-visible
    indicator (paired only with a >= 3:1 border or inset ring)."""
    blocks = {'light': block(':root,.export-sheet'), 'dark': block(':root[data-theme=dark]'),
              'system dark': block('@media (prefers-color-scheme:dark){:root:not([data-theme=light])')}
    palettes = {theme: dict(re.findall(r'(--[\w-]+):(#[0-9A-Fa-f]{6})\b', text)) for theme, text in blocks.items()}
    surfaces = ('--surface', '--bg', '--sub', '--hover')

    def low_contrast(token):
        return {f'{theme} {token} on {bg}': (0.0 if token not in pal else round(_contrast(pal[token], pal[bg]), 2))
                for theme, pal in palettes.items() for bg in surfaces
                if token not in pal or _contrast(pal[token], pal[bg]) < 3}

    css = re.sub(r'/\*.*?\*/', '', ALL_CSS, flags=re.S)
    expected = {'.wish-day:focus-visible', '.fx-hit:focus-visible+.fx-point', '.fx-link:focus-visible',
                '.fx-drow:focus-visible', '.fx-bar-col:focus-visible', '.rule-item:focus-visible'}
    seen = set()
    failures = []
    for raw_selector, body in re.findall(r'([^{}]+)\{([^{}]*)\}', css):
        selector = ' '.join(raw_selector.split())
        if ':focus-visible' not in selector:
            continue
        parts = {p.strip() for p in selector.split(',')}
        seen |= parts & expected
        decls = {}
        for part in body.split(';'):
            if ':' in part:
                prop, val = part.split(':', 1)
                decls[prop.strip().lower()] = val.strip()
        for prop in ('outline', 'outline-color', 'stroke'):
            val = decls.get(prop, '')
            for token in re.findall(r'var\(\s*(--[\w-]+)', val):
                bad = low_contrast(token)
                if bad:
                    failures.append(f'{selector} -> {prop}:{val} ({bad})')
        if 'var(--accent-ring)' in body:
            companion_tokens = []
            for prop in ('border-color', 'outline', 'outline-color', 'stroke', 'box-shadow'):
                companion_tokens.extend(t for t in re.findall(r'var\(\s*(--[\w-]+)', decls.get(prop, ''))
                                        if t != '--accent-ring')
            if not any(not low_contrast(t) for t in companion_tokens):
                failures.append(f'{selector} -> uses --accent-ring without a >=3:1 focus indicator ({body})')
    assert expected <= seen, f'missing expected :focus-visible selectors: {sorted(expected - seen)}'
    assert not failures, 'low-contrast :focus-visible indicators:\n' + '\n'.join(failures)
