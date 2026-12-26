# Design

The Design Lead owns this file, and edits land through a PR on green CI without review under the review policy in AGENTS.md. Engineering rules are in AGENTS.md, delivery rules in DELIVERY.md.
Mockup names and numbers are illustrative only; nothing from them is seeded into the application.

## Principles

- Every screen, control and sentence earns its place: Quiet screens, below, is the one rule for text.
- Collections share one toolbar: Saved view → period → Search → Filter → Group → Sort → View settings. One dropdown
  behaviour. One-line footer (screen status left, general status right, +N overflow). No coloured side or edge bars.
  Configuration lives together; auto-schedule options in one panel.
- Undo for changes, same-button confirm for destructive actions, unsaved-changes guard, keyboard access, visible
  focus, colour never the only signal, light/dark/system themes, desktop and phone, WCAG 2.2 AA.
- Page budgets at p75, desktop and phone: LCP < 2.5 s and INP < 200 ms.
- A major new screen starts from an approved mockup.

### Quiet screens

The question for every screen: **can a planner tell in ten seconds what to do next?** Words are what is left when a mark cannot say it.
- **At rest** a screen shows names, numbers, bars, icons, and badges of one or two words. Primary actions and required
  fields are always visible. A sentence stands only for: an error and its way out; what to decide now; what is not saved
  or may be old; what cannot be undone; an empty page's one next step; a legal or safety consequence. One exception: a
  setting whose name does not say what changes has one line of about eight words (Configuration, below).
- **On demand**: why, how it is worked out, any helper copy. Behind the "?" (`helpButton`, `attachHelp` in `dom.ts`) or a
  tip (`data-tip`) on hover and keyboard focus. Touch has no hover: there, the "?" or a popover opens it with a tap.
- **Never only in a tip**: a defect, a refusal, a mandatory conflict, a changed or unsaved state, a number's unit. An
  icon-only button always has its accessible name as well.
- **Said once**: one fact, one place on a screen. Equal rows are one row with a count. A banner never repeats its row,
  a line never repeats its heading, and what the context already says is not said (no date in the footer).
- **A number has its word or its mark**: "22 open", "≥ 11 h", never a bare "22".
- **One mark, one look**, by shape and word, never by colour alone: **must** a filled block, **prefer** an outlined pill
  with the word "prefer", **covered** a grey block with ⊘ and what covers it ("Covered by at most 4"), **cannot be met**
  a red outline and hatch with both numbers ("3 needed, at most 2"), **safety** a dark badge with a lock. A screen not
  redrawn yet keeps Rule numbers, below.
- **A guide for sentences** (more than 8 words) at rest, never a check that fails: list 0, form 1, panel 1, dialog 2
  (what happens, what cannot be undone); an error or an empty page adds its own. The approved Rules drawings hold about
  190 words in all. `scripts/route_screens.py` counts words, sentences and repeats against a base commit; a change
  that adds words says why. Exceptions: Rules › Explained, the rules pack, print, help that was opened, and what people wrote.
- **A Week cell**: before "+1 open · Mandatory headcount gap | Mandatory qualification gap", after "+1 open · Role gap",
  the full state in its tip and read out. **The Schedule's help**: before nine paragraphs, after a drawn sample beside each
  short line ("Grey days: not in this draft; read only").

### Scope for the current phase

- **Mobile and phone viewports:** Support the schedule and main daily views only (schedule, duties and colleagues, inbox
  and announcements, requests and swaps, calendar sync; see Phone scope below). Configuration, rules authoring and
  auto-scheduling are desktop-only in the current phase (all of Configuration, every section): do not design, build or
  add mobile-only layouts for those workflows; phone tests only prove they show the desktop notice.
- **Language and direction:** Arabic and RTL support are deferred to a later phase; do not add new Arabic or RTL work
  in the current phase.

## Visual contract

- Cool neutral surfaces (#F8FAFC page, white cards, slate text), one teal accent.
  Light, dark and system themes from the same tokens (`app.css` `:root`).
- Forced colours (Windows contrast themes): system colours only (Canvas, CanvasText, ButtonText, Highlight,
  HighlightText, GrayText). A background or a shadow never carries a state alone, because both are removed: every
  switch, dot, bar and mark keeps an edge, a shape or a word. `forced-color-adjust:none` only on a control that then
  draws itself in system colours (the switch, the highlighted search option). Focus is a solid Highlight outline.
- Colour carries meaning: each duty type has a hue (teal, sky, violet, amber, slate,
  coral, indigo, pink) shown as a soft tint plus a dot. A chosen colour stays; the others get the free hues one each
  in creation order (`setTypeColours`, the one assignment every view and key reads). Automatic colours never use
  coral or slate: red-like colour means a problem only. **Ranks have one tint each, used
  identically everywhere** (as tinted pills for everyone): person pills, rank
  chips, the Rules page and its pickers, timelines, popovers and every legend show a rank in the same hue, from the
  rank's own colour in the categories data (Configuration; a chosen colour stays). The others take the **rank palette**
  (`--rank1…12` tokens, `.duty-rankN`; olive, orchid, rose and sage at three strengths), one tint each in creation order,
  so a new or reordered rank never moves another's: tints of their own, clear of every hue that already means something
  (the clinic/duty-type hues, Group violet, Person sky, area hues, the status colours and the teal accent), so a rank
  chip never reads as a clinic, group or person (`tests/test_web_rank_hues.py` keeps each
  rank token ΔE00 ≥ 3 from those tints and ≥ 7 from their dots and text, chip text ≥ 4.5:1). It comes only from the
  one rank colour helper (`rankColour` in `dom.ts`), never a hashed or hard-coded hue, and the legend names it. Skills follow the same rule when they are coloured. Roles and
  audit-log record kinds (sign-ins, devices) are neutral (slate) chips. Area hues (People › Where is everyone): every
  area (clinic tag) and rotation type has its own hue, so Clinic A and Clinic B never share one. They draw from
  teal, amber, violet, sky, pink and three area-only tokens, magenta, green and brown (`--magenta*`, `--green*`,
  `--brown*` in each `:root` block; `.duty-magenta/green/brown`). They never use coral (a problem), indigo (academic
  time) or slate (leave). A set colour stays; the others take the free hues in name order (`areaHues` in
  `person_timeline.ts`). An area and a rotation with the same short name (AB) share their hue. Status colours (green, amber,
  red, blue) are always paired with text or an icon, never colour alone.
- No coloured side or edge bars on cards, rows or panels; show hue as a dot or swatch with a label (`tests/test_no_side_bars.py`).
- **Every mark has a legend entry; the legend is the shared component; always visible**. A mark is
  anything that carries meaning by hue, pattern, outline or glyph: duty, area, rank and tag hues, hatches and patterns,
  leave, wish and away marks, issue markers, team boxes, tags, zones, density. Every view draws each one through the one
  key, `legend()` in `dom.ts`: `key.mark(node, entry, swatch, words)` stamps the drawn element (`data-lg`) and adds its
  entry, so nothing can be drawn without its key and no view builds its own. The key lists only what the view draws
  (as drawn) and is always visible, one line below its view, never hidden (its line, "+N"
  and print: see Status footer). A sheet or panel that opens over a view never
  covers its key: it stops above the key or the key docks in its foot. The Rules views tag what they draw
  (`ruleMark`, `RULE_MARKS` in `rule_catalogue.ts`).
  Shared renderers take the view's key (`colourRule` `seen`/`seenChip`, `issueMarker({key})`, timeline `Bar.keys`).
  A mark another module adds to a view later (the rule map's exception forks on Week, People × Days, List, Coverage
  heads and chips, and the session panel) is drawn as an entry of that view's key: the view registers its root
  (`hostLegend`) and the decorator asks `legendAt(node)`; never a second key. A key follows what its view shows (`follow`):
  rows redrawn, paged, collapsed or hidden by a search in place leave the key with them.
  A meaning drawn in several views is one entry, from one helper (`markOpen`, `markRoleGap`, `markWeekend`,
  `markToday` in planner_week.ts): Week, Month, People × Days, the codes grid, Coverage and the phone agenda all use it.
  The CI guard `tests/legend_guard.py` (`assert_legend_matches`) renders each view with every kind of mark, then fails
  on a stamped mark with no entry, an entry with no mark, or a mark of the shared vocabulary (`MARKS`) drawn unstamped.
  `data-lg-self` is the only exception: an element whose own words are its whole meaning (the Rotation board's palette,
  a #tag or rank chip that names its own tag or rank on a screen without a key, and Home's **Away today**, whose rows each say their kind). A band, swatch or mark that stands
  for a value it does not name is never self-explained: it goes through the key (`tests/test_web_ssot_guards.py` lists the
  allowed places). The session panel has its own key (its pills' duty hue and its team boxes); Year keys its today ring
  and the underline of a named date.
  A key **never scrolls sideways, clips or cuts an entry**; its "+N" replaces an earlier wrapping key and keeps that
  key's aim, never losing Open place or Weekend. An entry can be usable (`LegendUse`): hover or focus highlights its marks, a click acts, a short note
  (a total) follows its words (Fairness's people: their line highlights, their sessions open). One legend system only:
  no footer legends (`footerLegend` retired; the Rules and checks pages' keys sit beside their views). A chart of one
  point says nothing: one value is said in words and the chart (and its key entries) starts at two.
- The status footer is one line (see Status footer).
- One primary colour: every primary button is the teal accent (Add session and New rota too; no near-black primary).
  The action that starts a rota is named **New rota** everywhere.
- One status palette (`statusTone` in `dom.ts`): waiting for someone (submitted, proposed,
  offered…) amber; done or in force green; a problem red; running blue; a draft teal;
  ended grey. Every badge and state dot takes its tone from it. A badge's tone is one of exactly six words
  (`Tone`: ok, warn, err, info, draft, neutral; `badge()` accepts nothing else, a duty hue aside); a record's state goes
  through `statusBadge`, never a state name or a synonym as a class. `badge()` builds every badge (an icon, a tip, a
  button that opens something); nothing else writes `class:'badge …'` (`tests/test_web_ssot_guards.py`).
- **A session changed since the last check never looks fine**: until the new check answers, every layout, panel, card and
  page of paper shows the clock (`waitMark`, "Checking") and none of the old result; beside it only the places still open
  after the change, which the server counts at the save (`counted_shift_ids`), never "full". A total leaves the rest out
  and says so ("12 open · 2 being checked"); no action comes from an old result. A check that ended without an answer
  keeps the clock ("Not checked since the last change") and shows again what was wrong, never what was fine. Read a check
  only through `findingsNow`, `coverageNow`, `outOfDate` (`planner_logic.ts`) and `coverOf`: `tests/test_client_old_check.py`
  draws every layout and finds every reader.
- **A "+N" is never quieter than what it hides**: it carries the worst mark of the people or sessions behind it with the
  count, the clock of a check under way, and their words in its name; a press on the mark lists them (`carryIssues`;
  the Schedule's own layouts: `markMore`). `tests/test_client_more_marks.py` draws every one.
- Words: the Fix list's two levels have one map (`SEVERITY_WORDS` in `issue_marker.ts`: Must fix, Could improve) and a
  rule's strength one wording (`levelWords`: Mandatory, Advisory · high, Strength varies · <the levels>, Strength
  couldn’t be read); "open places", "Fix list" and "session" are the
  only names for those things. `tests/test_web_copy.py` refuses the old synonyms (Blocking, Rule issue, Rule broken,
  Needs review, need staff, fix list, shift) in user-visible text. Counts, plurals and times read `plural` and `duration`.
- One status per record: a rota shows exactly one state badge (`rotaStatusPill`); a review the server
  holds out of date (`stale_inputs`) is **Needs resubmitting** (state `outdated`), never also "Waiting for approval".
  Everything else about it is facts in words on one line (`factLine` in `dom.ts`: "Independent approval · 0 of 1
  approvals · due Thu 5 Nov 18:10"); the "·" separators are drawn by CSS and clipped at a line start, so a wrap never
  ends a line with one. A due time that has passed reads **Overdue since …** in `--err-text` with the alert icon
  (8.7:1 light, 9.3:1 dark on `--surface`). Why a state holds is the "?" help beside the heading (`reviewHelpText` in
  `governance.ts`): it always names the rota’s people, their availability and mandatory rules as changes that must be
  submitted again, notes that an advisory rule change keeps the review while the approver rechecks its scores, and
  leads with the out-of-date sentence when `stale_inputs` holds (never "review inputs" or "resubmission").
- Text colour: `--ink`, `--ink-2` and `--muted` carry text and status icons; `--faint` is decoration only (dividers,
  hover borders, never a `color:`), since it is under 3:1 on white. Every colour is a token in the `:root` blocks
  (`tests/test_web_css_tokens.py`). Placeholder text is `--muted` (one `::placeholder` rule; ≥ 5.3:1 light and ≥ 6:1
  dark on every field surface), never the browser's grey.
- **Disabled is tokens, never opacity** (WCAG 2.2 SC 1.4.3). Opacity blends the label and its reason into
  the surface (55 % gave 2.3:1 light, 2.95:1 dark). A disabled or `aria-disabled` control's text is `--muted`; a bordered
  control (button, icon button, field, option card) also takes the `--subtle` fill (fields `--sub`) and `--line` border;
  the cursor is not-allowed and the reason stays in words, so the state never rests on colour. One block at the
  end of `app.css` sets it, after every variant and hover; a busy button keeps its look. Lowest ratio (on `--sub`/hover):
  5.37:1 light, 6.07:1 dark. Raised surfaces (panel, menu, popover, dialog, sheet) are `--surface` in both themes, so `--muted` needs
  no raised variant there (5.89:1 light, 6.78:1 dark).
  This goes beyond the minimum on purpose: SC 1.4.3 exempts text in inactive components, but a disabled control shows its
  reason and that reason must be legible, so never "optimise" it back to opacity. Information that fades
  (undone, ended, cancelled, out-of-month, a read-only strength) is `--muted` too, with its words or line-through.
- **What waits turns grey, never pale** (#4700). An answer still on screen while the next one is read is true and is read:
  it loses its hue (`filter:grayscale(1)` after 300 ms, with the progress cursor), so every text keeps its contrast (lowest
  5.6:1; at 55 % opacity it was 2.3:1). `aria-busy` and the waiting line say it in words.
  A filter moves `position:fixed` parts inside it, so it never goes on an element that holds one (the phone's sheet and key).
- **A page's heading is never inside a button** (#4700). Where the page's name is also the button that changes it (the
  draft on the Schedule and the Fix list), the `h1` stands beside the button for screen readers.
- **A cancelled or ended item drops its hue; the words name it**. `--muted` fails on the darker
  duty hues (3.13:1 on rank11 light, 2.78:1 on rank12 dark), so a closed, removed or leaving chip, bar or agenda item
  turns neutral: `--sub` fill, `--muted` text (5.37:1 light, 6.35:1 dark), line-through, and its words ("· closed",
  "Proposed removal", "leaving") in the text, legend or accessible description. An unchanged import chip is neutral the
  same way; its dot keeps the hue. Secondary text on a live hue (times, counts, card properties) is the hue's own
  `--duty-ink` at full strength (≥ 6.70:1 on every hue), set apart by size and weight, never by opacity. A Fairness heat
  cell's number is `--ink` on levels 1–4 (≥ 5.17:1, heat-4 dark) and `--accent-ink` on level 5 (5.16:1 light, 6.53:1 dark).
- **A spotlight dims by tokens; the dimmed words stay readable**. The rule highlight (`.rk-dim`)
  and a Fix-list cause (`.cause-focus`) step everything else back, but a dimmed row still names a person, duty or day,
  so it is read, not hidden. A dimmed place takes the neutral fill and `--muted` words (5.37:1 light, 6.35:1 dark on
  `--sub`; 5.89:1 and 6.78:1 on `--surface`), the cancelled-item recipe; only its non-text marks (icons, dots, outside buttons)
  fade to 38 %. It was opacity 28 % (1.52:1 light, 1.88:1 dark at the worst hue) and 38 % (1.82:1, 2.44:1). Nothing in
  it is transparent, so sticky heads stay opaque. Print shows the rota undimmed.
- **A state is never only a `title`** (Quiet screens): the browser shows no `title` on keyboard focus or touch, and it is
  not reliably read. A staff-import chip that will be added shows "+". The key below the rows names both states ("Will be added",
  "Already current"), and each chip carries the same words as visually hidden text. Do not use `aria-description`
  for this: it is still an ARIA 1.3 draft, few screen readers support it and translation skips it (`aria-describedby` or hidden text instead).
- A selection checkbox that appears on hover (`.wk-check`, 35 % at rest) is at full strength under `hover:none`, as
  `.wk-more` is (SC 1.4.11).
- `--muted-inverse` (`color-mix(--bg 65 %, --ink)`) is muted text on the one inverse surface, the selection bar
  (`--ink` fill): its subtitle, its Esc key and disabled actions (7.7:1 light, 5.6:1 dark), never opacity. Page `kbd`
  tokens never sit on it. On touch or ≤ 720 px the Esc key is not shown (no Esc there); Clear keeps its name and icon.
- Danger is solid: an armed confirm button and an error toast are solid red
  (`--err-solid`) with white text in both themes (AA); an error toast also carries an
  alert icon. An armed button (`armed()` in `dom.ts`, the one same-button confirm) has no
  time limit (WCAG 2.2 SC 2.2.1 Timing Adjustable): it stays armed until the mouse pointer or focus leaves it, or
  Escape; it never shrinks. Use it only for actions that cannot be undone (publish, end,
  delete for good); a reversible action acts at once and offers Undo instead. One exception: **Archive** a rota takes a reason and the armed press, then offers Undo, because it changes what staff or
  reviewers see. Archive, Restore and Delete draft are one action per rota state, named only by the server's
  `allowed_actions` (`rota_lifecycle.ts`).
- Geist / Geist Mono type (system fallback), 13–14px dense UI, mono for times.
- Fine borders, 6–12px radii, shadows only on floating layers (menus, dialogs, cards on hover).
- Floating layers take their stacking from one scale in `app.css` `:root` (`--z-bottom-bar`, `--z-popover`), never a
  number of their own. Bottom bars share one stack: the selection bar sits at the bottom, and another bottom bar (the rule
  highlight) rises above it while it shows, never under it.
- Non-text contrast (WCAG 2.2 SC 1.4.11, 3:1): the boundary of a control you type in, pick from or switch
  (inputs, selects, pickers, search boxes, steppers, a switch's off track) uses `--control-line` (#838C9B light,
  #737980 dark); `--line` / `--line-2` stay for dividers and cards. Focus rings and on states use the accent
  (≥4.9:1); duty-hue dots are ≥3:1 on their tint (amber #B86E06 in light).
  `tests/test_browser_a11y.py` computes these ratios from the rendered page.
- Icons are outline SVG. Icon-only buttons always carry an accessible name and a tooltip. Icons are drawn at even
  sizes (12/14/16/18 px; an odd glyph lands on half pixels) and an icon-only control is a square with its glyph in
  the middle (`display:grid; place-items:center`, as `.icon-button`): a rule that shows such a control keeps its grid,
  never `inline-flex`. The rail's controls (logo, Search, pages, account) are one 36 px square each on one centre
  line, at the place they keep when the rail opens. `tests/test_browser_icon_alignment.py` measures every icon-only
  control (≤ 0.5 px off centre) on the main pages for four roles at 1440 and 390, the phone drawer included;
  `tests/test_web_loading.py` refuses odd icon sizes.
- Target size (WCAG 2.2 SC 2.5.8 AA): every pointer target is at least `--target-min` (24 × 24 CSS px,
  `app.css` › Target size). A glyph that must stay small (a remover ×, a drag corner, a resize grip) keeps its look; an
  invisible positioned `::before` or the control's own box is the hit area, because the target is the region that
  accepts the pointer, not the glyph, and overlapping areas of different targets do not count
  ([W3C Understanding 2.5.8](https://www.w3.org/WAI/WCAG22/Understanding/target-size-minimum.html)). Exceptions used:
  Spacing (a 24 px circle on the target touches no other target: the side-panel grip), Inline (links in sentences),
  User agent control (unstyled native controls), and a box or glyph inside a larger target of the same action.
  Shared roots: a table's column grip is 24 px centred on the boundary (12 px into each heading; inside its heading at
  the table's edge), each heading stacked above the next; a resized heading clips its own button, so its text ends in
  an ellipsis and never runs into the next heading. Left: the sheet's 9 px fill handle (drag shortcut; Fill down in the
  cell bar, then a click or tap on the pattern's last cell and on the last row, is its single-pointer way, and Ctrl D
  its keyboard way) and the native × of search fields.
- Touch targets (WCAG 2.2 SC 2.5.5 Target Size (Enhanced), level AAA, beyond the AA target): on a phone every interactive target is at least 44 × 44 CSS px, from one block
  in `app.css` (Touch targets) for the shared controls (buttons, icon buttons, collection toolbar tools, segmented
  options, menu rows, tabs, search fields, pickers, link buttons, the skip link). A checkbox or radio keeps its 24 px box; its target is its whole label row (at least 44 px tall), or, with no visible label (row selection), a wrapping native `<label>` (`checkTarget` in `dom.ts`, `.dt-check-hit`, 44 × 44 px; beside select-all, `.dt-check-menu` takes its own 44 × 44 px box so the two targets never overlap). Pills and chips that act as buttons,
  issue markers, and the one-line footer keep their look and take a centred invisible 44 px `::after` as their target. A person's name in running
  text is exempt (SC 2.5.8 Inline). `tests/test_browser_icon_alignment.py` measures every visible target at 390.
  On the Schedule a Year day, a group heading, a run of empty days and a Coverage cell are 44 px tall, and a duty on
  People × Days or the Timeline is a 44 × 44 px square: the days are wide enough for one, the grid scrolls sideways, and
  two duties on a day stack, so no target is shared or overlaps. A stretch on Where is everyone takes its 48 px row;
  a stretch of a few days stays narrower than 44 px. `tests/test_browser_screens_accessibility.py` measures where a tap
  really lands.
  The phone footer row is 44 px (the target height); items keep their size (≤ 26 px, one line), and the bottom
  safe-area inset sits below that row, never inside it. A view's key line on a phone is 44 px tall in the same way (still one line), so its "+N" is a full target and is never clipped.
- **A control is named by the words it shows** (WCAG 2.2 SC 2.5.3 Label in Name): its accessible name holds them in the
  order shown, then adds what they leave out ("Saved views: Default view", "Account menu, CD, …", "2/2, 2 of 2 places
  filled · Covered", "1 open place on …"; `shownName` in dom.ts). Parts drawn apart have a space between them in the DOM, and a number
  shown is not only in brackets. A grid chip's short code is the exception: its key and its full name say it.
- **A card is never a button**: it holds controls of its own (⋯, a box, a person's name), so its first child is one
  button, `.dt-card-open`, as large as the card and behind its content, named "Open …". A tap anywhere on the card opens
  it, each inner control is its own Tab stop, and focus comes back to that button.
- **A grid or table holds only rows**: an empty grid says so in one row of one cell (`emptyRow`), the Day's lanes are
  rows, a resize grip says its column's width (`aria-valuenow`), and a Then-by heading says which group it is in.
- Nothing overflows: long or unbreakable words wrap (`overflow-wrap` on `body`); a chip, a badge or a one-line label
  that must stay on one line ends in an ellipsis (`.chip-text`, `.truncate`, `.clamp-2` for two lines) with its full
  wording in the shared hover tip while it is cut, never a screen's own title (so no content is lost: WCAG 2.2 SC 1.4.12
  Text Spacing); a strip
  that clips or scrolls draws its controls' focus rings inside (`outline-offset:-2px`). Layouts that depend on the page
  column's width (Schedule header, footer, Rules rows) use `@container work`, so a docked panel gets the phone layout
  too; the Week's toolbar follows its own column (`.planner-main`), and a narrow day column wraps its head's whole
  values ("28/30" on its own line) instead of cutting them. A segmented choice inside a popover wraps whole options.
  A pill is as wide as its cell allows; only a pill list caps each pill (220 px, 150 px on a phone).
  `tests/test_browser_overflow.py` checks every page, role, width (1440/1024/390/320) and theme, and the Week with
  the Fix list docked.

## Information architecture

Ten pages: Home, Schedule, Requests,
People, Programmes, Insights, Rules, Configuration, Access & approvals, System; the Inbox opens from the bell (its badge: the server's unread total, capped at 99+, the exact number in its
name and tooltip, the same number the Inbox says: `unreadCount`). One page
per subject; a page that merged several old ones uses tabs, each tab with the roles of the page it replaced, and the open
tab lives in the address (`#system/audit`). Old addresses redirect through one alias map (`apps/web/src/routes.ts`).
Home is everyone's landing page (the approved coordinator and staff Home mockups; `home.ts`), never a wall of tiles: main column
and a 340px side column (one column on phones; with Today on the page the side cards go below it under 1160px of page width, so the day keeps its room). **Needs you** is one ranked list (server priority order): a tone count pill,
a title, one muted context line and one action per row; zero rows hidden; "All clear ✓" when empty. **Today** follows it (`home_today.ts`;
one read of today's published sessions, a duty still running from yesterday included with its day) and answers three questions. The strip shows
who is on now and what starts next, so only the open places are put in words, in its corner ("No open places" only when the check covers every session still
ahead; otherwise nothing is claimed); a phone, which has no strip, also says how many people are on duty now, and each of its rows shows the count by the people mark. Then a row per clinic: a **strip of the day** with a block per session time (the people on duty, never a
ratio; teal while it runs; dashed red for an open place or another gap, dashed grey ("Was not filled") once that duty is over; flat-edged where it runs past the strip) and the now line, beside a
**Now** column with the people there by name, each gap not over yet as a dashed "1 open · 13:30" button, or else "From 14:00" / "Finished 12:00". A clinic with a gap still to
come is first, one with any gap today is never hidden, then who is on now, what is next, what is over; ten clinics, then **Show all**. A small department names everyone on duty, a large one
the first few of each clinic and "+N". A block or a gap opens that published duty, and a block's name and tip list its people (the first eight, then "+N"). The strip
redraws when a duty starts or ends and its line moves each half minute, with no read; when the department's day ends, also while the tab or the device slept, the card reads the new day and says nothing about now until it has, and all of Home is drawn again once for every role (`newDayOnHome` in `app.ts`), after an open menu or form. One clock serves whichever Today is on screen; a live update keeps what was opened on it (Show all clinics). A phone lists every gap still to come, then up to five sessions on now or next, with "Until" or "From" and names.
Long clinic and people's names wrap, never cut. Planners also get
**Rota** at the top of the side column (last, this and the next two months, stacked there and side by side in a wide card: the published days teal where they fall and named as ranges, the draft
amber by sessions filled, today marked, Open / Start for that month, a state the bar and key already show said only to a screen reader; after its months, one line for each submitted rota
outside them that is not yet decided or published, with its one status badge and Open). The setup card shows only to someone who
can act on its next step and never repeats a Needs you row; a credentialer gets **Expiring in 30 days**, an approver who
is not a coordinator **Decided requests**. Needs you holds only what this person may act
on (never their own request, rule or rota to decide); their own waiting requests are a **My requests** side card. The side column then holds **My next duties**
(staff on a phone: **Coming up**, after a hero card for the next duty: when, the place, the duty, who they are with, then Offer swap, Add to calendar and Can’t make it; the colleagues come from one read of that duty's day, which fails and retries on its own line and says when the role may not read it; Add to calendar is drawn once its place is known, on the card, or beside Coming up when the duties could not be read, so it never moves under a tap), **My requests** (own,
not decided yet: also a swap both people confirmed; "Swap with …", "Give-away to …"), **Away today** (a dot per kind beside its word, so no key; "N people", or "Nobody"; the reason only as Department details allow) and **Notices** (the first four lines as written, **More** when there is more; line breaks kept, web addresses are links, nothing else is markup). Every card loads, fails and retries alone; a planner's footer
is empty unless a draft or an amendment has something to say, then it says that one line. Staff Home: no screen status in the footer — the hero card already shows the next duty.
**Events** (`events.ts`) stands above Notices while this person is asked to one: what, when, where, the first lines and **More**, then their answer.
With nothing else for the side column, Events and Notices join the main column, so no column stands empty.
On a desktop staff Home's **Coming up** is a calendar under the next duty (`home_weeks.ts`), so the same duties are never listed twice: this week and the four after it, from the organisation's first weekday, their own duties and time
away on their days, and one line for the first duty after them ("Next after this: Tue 10 Nov", never the one the card above names), from two reads of their own calendar (31 days each, the most the server gives; two more, as far as that card looks, when nothing was found and a published rota goes on) and the published rotas; a duty, pressed on any of its days, opens a menu: Offer swap, Can’t make it, Open in Schedule (never Add to calendar, which is for all duties; a duty over or already reported opens there at once). A day no published rota covers for them is hatched, with a key entry, never shown as free; grey is a past day, nothing else, also under the pointer.
By the room it has, not the window's (a side panel takes some): Needs you stands beside both from 1160 px of page, below that the calendar takes the whole width, and a card with less than 100 px a day, where a duty's time would break, shows the same duties and time away as a list (a night with both its ends, time away with its last day; no hatch, as no empty day is drawn). Rooms that already carry the clinic's name say it for both ("Eye clinic rooms", `dutyPlaceWords`). Rest is a gap in the list; only a short rest is put in words ("Short rest · 11 h before · 40 h after"; "Short rest · 11 h" on the calendar), and a screen reader hears every one, days in a row too (`restWords`). What is short is the server's `tight_turnaround` alone.
**Insights**: each tab leads with its answer in one short headline, worked out only from figures the tab already shows; the picture says the rest and a caveat is one help tip away. **Fairness** answers in this order: is it fair, who carries too much or
too little, by how much, what to do. The first card is the department's own goal most people are outside of (`goalVerdict`, `goalDots`): a headline ("24 of 45 over the limit"), a dot per person over the allowed range with the equal share and **what the goal
allows** written at their lines (the server's limits, never the share alone: they differ), then who is over or under (top five, **All N** docks the rest), with the
lightest loads beside them when the goal sets no minimum, and the ways on (the rota, the goal's rule). A column's heading says what its figures are ("Over by", "Below limit by"), so no row repeats it; the dots and lists share one key. A bar means one thing in every list: all the person has, from 0, on one shared scale with their limit
marked. A light load is never called spare: the days each person is available in this rota (a number, never a reason) are a column when someone listed is away for part of it, else nothing; the dots name an equal share where it falls, any other way of sharing is one badge. **About this goal** ("?") says what that share leaves out (`goalBasis`: leave, days away,
part-time work), asks the coordinator to check who can take more and names what the page cannot show. Other goals are small cards under it with their own **Allowed** line. People with limits
of their own are placed by the distance from their share, and no single range is claimed. The rota behind the figures is always named: by the page's Version picker, or on the card when that shows another (a month may have two) or it is a draft. The score is one row, left out when no rota has one. **Look closer** then holds every other count, folded: one row per part with its one-line answer ("19 of 25 outside the goal’s range", "Highest month: 20 duties, Oct 2026"), which it leaves out when the goal above says the same, opened by its heading and remembered for that person on that device until they sign out; a part that failed is never folded, and Find, Sort or Group opens the list of people. The first part compares with the goal the page leads with, in the rota the cards show, so the page never holds two standards; a goal’s name shows everyone against that goal, a chosen **Measure** the goal that counts it. The general guide is a choice in **Compare with**, and stands where no goal counts the chosen measure or a filter or grouping is on. A goal’s own period is named when it is not the toolbar’s, and people the goal does not count are said above the list with the way to everyone ("3 people are not in this goal"). A range that is not a goal is called
the expected range, its key says "General guide (not a goal’s)", and it never takes a warning colour in its headline. People with no expected share are said to be not compared, and staff read only their own figure against the same limit. Workload says the lowest and highest scheduled hours; its "?" says they are not adjusted for leave or part-time
work; its bars start on one line. Fairness's heads and rows share one set of columns, so a column is as wide as its longest words and all bars share one start and end (the score's parts too). An answer loads and leaves with its section. Its rows, bars and key follow **A control is named by the words it shows** through `shownName` ("Dr A, 12, 10.8, +1.2: 12 duties, expected 10.8 …"), as Home's do. **Exports** is one list of what this rota can leave as, an icon, what you get (Hours per person, Every duty, Commitments, One person’s duties, Printed rota, Full report)
and one short format label (Spreadsheet, Calendar, PDF, JSON); paper and PDF stay the Schedule's own print dialog, one press away. The calendar subscription, the one copy that keeps itself up to date, stands beside it, first for staff.
A person or a request opens in a side panel with tabs, not a dialog; only a colleague on Home, for a reader without the lists, opens in a small card at the name (a phone: full width), as it has a few lines and no tabs. The person hub (`person_profile.ts`) has the tabs the reader's role may read — Overview, Schedule, Workload, Requests, Rules, Quotas, History and Access — each reading its own permitted source; its sections are a heading with at most one action and compact dated rows (a badge only when a record is not simply current), and a section with nothing to say is left out. Its Overview is the **person card** (`person_card.ts`): everything this reader may see, at once, with no More. Groups with hairlines between them and no boxes, the most asked first: who (rank, programme, rotation, cohort, all tags, since when), **Today** (the duty and its team on a soft accent ground; what the team box means is behind a "?" on the duty, the one place a team has no key line), **Next** (what the shown duties share, their type, clinic or place, once above them; a row says only its own), **Leave**, **Contact**, **Hours**, **Can do** (clinics in their colour, then skills) and **Rules** (how many apply; it opens the Rules tab). An empty group is left out; Open in Schedule and Add leave share the last row; a long list shows the first ones, then "+N", which opens the rest in place. Hours are those of the limit in force today, with its own week or month beside them ("52 / 48 h · this week"); over the limit carries the alert mark and "+4", never colour alone; without a limit the number stands alone. A contact is one line: the type's label and the value in full, then icon buttons, **Copy** on every row and the kind's action from the contract's one mapping `CONTACT_KIND_ACTIONS` (Call `tel:` for phone-like kinds, Email `mailto:` for email) where the server gives that dial target (a type may switch it off); tapping the value copies too, and both say "Copied." through the announced toast; 44px targets and the bottom safe-area inset on a phone. An open card follows changes made elsewhere and the turn of the department's day by itself, on every page: a burst of changes is one read, the old card stands until the new one is there, and focus, scroll place and an opened list stay; when the session changes it is emptied at once and comes back only for the same account. All of it is exactly what `GET /api/people/{id}/card` permits the reader; every person name (`personLink`) opens it in place, for every role. Labels, order, visibility and dialling come from the contact types and the card, never from code. Contact types (Configuration › People) are configuration rows: name, kind, who can see it and one-tap call. Side panels (`sidePanel` in `side_panel.ts`) are
docked beside the content, which reflows (never floating over it), carry no coloured edge stripe and resize from a grip
on their left edge (drag, double-click resets, ←/→ when focused; width kept per panel in this browser); narrower screens
stack them in the flow. Every side panel goes through `sidePanel` (the docked item and task panels, the Schedule's
session, help, Auto-schedule and rules panels, the Fix list, the year view's day summary; `tests/test_side_panel_kinds.py` lists
them), so the edge handle is one for every side panel: a
`role=separator` (vertical, aria-valuenow/min/max) with a small grip at rest and a thin accent line on hover, focus or
drag; ←/→ step 16px (Shift 64px), Home/End go to the limits, double-click resets to the panel's own default width;
a person's resize stays within 360px … 60% of the window, the default is each panel's own width, and the page beside
always keeps 360px; the width is kept per panel kind in this browser (`rota.panel.*`, forgotten at sign-out);
phones and sheets have no handle. Phones (≤720px): every side panel is a full-width sheet.
The Schedule's own panels (Auto-schedule, Rules in context, a session, help) rise above the Schedule key, which stays
against the status footer while a panel is open. Without a key, the sheet meets the footer. Sheets may grow up to the
top bar (a session or help stops at 60% so the ringed session stays in sight); a list's item panel covers the screen.
Controls in panels and the wish calendar are 44px tall, a stepper's steps share one row, a date range is one tap row ("Sun 4 Oct → Sat 10 Oct · 7 days") that opens
the calendar, and
replacing a panel with unsaved changes asks Keep editing / Discard changes first. The header (`panelHead`) names exactly what is open ("Line 3 of 20"), with icon buttons ↑ ↓
(previous/next in its list) and × (Esc). It is always clear what opened a panel: the item it explains is outlined or
ringed in its list (`panelHighlight`; on the Schedule with an "Open in panel" label, Why › A person rings that person's
duties) and scrolled into view. A list's item panel — a person, a request, a rule, a tag — is dockPanel (side_panel.ts): the shell's last column beside the page (one at a time; another row, or ↑ ↓, replaces it after the unsaved-changes guard; leaving the page closes it, asking first when it holds unsaved changes), a labelled region (not modal) that takes focus on open and gives it back to its list on close; a phone or narrow screen shows it full width as a sheet. Task panels are the same docked panel: the session editor and session details on the Schedule, Workload targets for this rota, staffing options, the staff import review, bulk clinics/skills and the fairness drill-down (there is no modal side sheet). When a list is drawn again (a save, a live update) its "N of M", ↑ ↓ and outline follow the new list (`markOpen(…, locate)`), and ↑ ↓ reach rows behind other pages or "Show N more" (drawn first). One panel slot per page: a page's own panel (the Schedule's session, Auto-schedule and rules panels) and a docked panel never show side by side. A panel opened from inside another takes its place at its width with "‹ Back to <it>" in the header (Edit session ← session details ← the session panel), and Back returns focus to the control (or list row) that opened it; opened from anywhere else it replaces it; a page panel opened while a docked one is open replaces that. The unsaved-changes guard runs before anything is replaced or gone back from; × and Esc close the whole stack. Modal dialogs stay for small forms opened from a panel and for governed or irreversible confirmations.

**What's new** (`#releases`, `releases.ts`; from the account menu and Ctrl K) holds everything about versions on one page:
the published notes for everyone, an administrator's **Optional features** with one switch each, and, for the Developer role
on a desktop, **Write notes** and **Feature rollouts** (nobody, some organisations by share and by name, every organisation).
Notes written ahead of an update appear to everyone else once that version runs. A new feature reads
`is_feature_enabled` on the server and `me.features` in the client; safety rules can never be behind one. An open window
follows a changed rollout at its next account read, so the server always checks for itself. A rollout and an edit of notes
are undone from their message.

### Schedule

The Schedule opens in its new look on a computer (`wb_switch.ts` `WB_DEFAULT`; `?look=today` opens the earlier one and is
kept for that account in that browser). A phone always has the earlier page, so what this file says of the Schedule's
toolbar on a phone holds there. Loading, checks, permissions and commands are one code for both looks.

- **Views are tabs** over the grid: the built-in ones, then saved ones. A tab holds every option of its view, on both
  sides of a reload; a changed one says "not saved" with Save and Undo changes. Saved views stay today's records
  (`wb_view.ts` alone knows how), so a view saved in either look opens in both.
- **Search, Filter, Group, Sort and View settings** sit at the end of that row. Each names its value once it is not the
  default, and opens its page of one settings panel beside the grid, which follows every choice at once.
- **Rows, columns, groups, colour and filters** use one list of dimensions (`wb_dims.ts`), keyed by record id.
- **The people panel** under the grid says who can take the chosen place, and who a rule stops and why; the server
  decides (fill-options). Cover all shows the whole answer before it saves, as one change with one Undo.
- Speed: its part loads beside the lists (`app.ts`), and a layout's own part only when that layout is opened.

### Details panel

Anything named on a screen opens the same docked panel (`details.ts`; what each kind shows: `details_records.ts`): a day, clinic,
duty type, location, rank, programme, cohort, rotation type, skill or tag, with what belongs to it in tabs (Overview, Sessions,
People, Rules; a day: Clinics, On duty, Away). A rule and
rule line (`details_rules.ts`) say what they ask, whom they cover, their exceptions and history, read only: changing one stays on
Rules. A person and a session open their own panels through the same call.
A name is a `detailsChip`: a button where this reader may open it, plain text where not. Inside the panel a name opens on top, with
"‹ Back to …" to the tab it was left on; from the page it replaces what was open. ↑ ↓ follow the list it came from and keep the tab.
Tabs always show their names and counts, never icons alone, and wrap; names wrap and are never cut; a wide panel sets things side by
side. Copy link gives `?details=<kind>:<id>[:<tab>]`, which opens the page with that panel. A record of a draft counts the
whole rota, everything else the days on screen, with the rota's last check; it decides nothing itself, and shows only what the reader's own reads returned.

### Phone scope

On a phone the product is for employees. "Phone" is the one breakpoint, `@media (max-width:720px)`
in `app.css` and `phoneQuery` in `dom.ts` (scripts never write their own query); tablets and desktops keep everything,
and a desktop window narrowed below it gets the same rule at once.

- **On a phone:** Home (the employee Home: next duties, my requests, and only the requests waiting for your decision under
  Needs you), the Schedule (your own and colleagues’ published duties; no drafts or planning), Requests (ask, view, withdraw; Approve /
  Decline with the schedule impact for coordinators and approvers) and the Inbox, plus the account menu. People with
  other roles get exactly these too, with or without a person link: every role gets
  Requests, the Schedule (read-only), the Inbox, approvals (Access & approvals › Review routes: Activate / Retire, each
  route a card with its steps stacked) and the staff contact directory (People); operator editing stays on the
  desktop (planner editing, People & roles, Role history, self-approval, delegation, Rules, all of Configuration…). An
  unlinked account sees there what it would see on a desktop, never "Best on a desktop". One place decides: each page's
  `phone` flag in the route table (`app.ts` `paths`; Configuration has none, so no section is in phone navigation,
  search or deep links) and, for a tabbed page, each tab's `phone` in `PAGE_TABS` (`routes.ts`; the phone shows only
  those tabs), never a per-role check in a screen.
  Planners also get the **Fix list**: Home lists their draft's row with **Fix list**,
  which opens readable and actionable there (search, filter, the evidence behind Show evidence, each cause's action under its row). An action
  that needs the planner (a scoped auto-schedule, a session's cover) lands on the desktop notice as any planning link.
- **Phone-finishable coordinator work (approved mockups):** on a published session a
  coordinator can Replace… and Mark absent from a phone (the session panel rises as a sheet). Home's Needs you lists
  every row whose target opens on a phone (`onPhone` in `home.ts`: requests, availability patterns, swaps and person
  facts to decide; a rota review; a rota to resubmit or an overlapping rota, opening its Schedule screen via
  `#schedule?rota=<rota>`; a reported absence or published-duty unavailability without an open amendment draft; a
  draft's Fix list; self-approved decisions in their Home sheet; notices to acknowledge), then one quiet line naming
  the rest, "1 more item needs a desktop: Rule change", with no button into the "Best on a desktop" wall. The
  remaining Needs you items stay desktop-only because their target screens are desktop-only: draft planning/editing
  flows (`leave_conflicts`, open amendment drafts, `returned`, `ready_to_submit`, `to_publish`, auditor `in_review`),
  Rules (`rules`, `exceptions`), the operator People table (`no_eligibility`, `no_rank`), Configuration (`no_hours`),
  Programmes (`rotations_soon`) and System (`failed_notifications`, `failed_runs`, `feedback`). The Rota card and New
  rota are desktop only. Staff get "Can't make it" (a quiet button on their next duty) on the phone too.
- **Schedule tools on a phone:** Print or export…, Published versions… and, for an account linked to a person,
  Subscribe in my calendar…, for every role that may use each; Change a published rota… and Archive… stay on the desktop.
  One place decides: each tool's `phone` flag beside its definition (`publishedTools` in `app.ts`), never the role mix.
- **My duties** is the phone Schedule default for every linked role (and the staff Schedule default on desktop), hiding
  desktop planning badges while keeping the footer status pill intact. **View settings › Layers › Everyone** shows the
  department’s published duties. An empty own-duty view offers **Show everyone** and **Next duty** when a personal duty
  is ahead.
  A name in Where is everyone opens that person’s page on a phone too, on its card, as every other name does; its tabs
  and actions are those the reader has on a phone from any other name.
  A colleague’s card shows today’s duties and up to three upcoming duties, using the existing contact visibility rules.
  **Open in Schedule** shows that colleague’s
  published duties, and Back returns to the previous view.
- **Approver review on a phone:** Home's **Rota to review** opens the
  approval review at once (`#schedule?approve=<rota>`, the one `phone` exception for approvers and programme leads):
  the combined rota in one section per scheduling group, each adjustment and acknowledged gap quoted with its author,
  Accept / Reject per item (a rejection needs its reason) and one primary, Approve rota or Return to coordinator.
  The workspace's decision permission controls review actions and direct opening on every view.
  Private drafts, merging, group planning and Submit stay desktop work.
- **Everything else is for a desktop** (Schedule planning and the Fix list's All checks table, People, Programmes, Insights, Rules,
  Configuration (every section), Access & approvals, System): it shows "Best on a desktop", one line naming the page ("Rules is built
  for a larger screen."; one builder, `desktopNotice(page)` in `dom.ts`, also the Bulk editor's and Sheet view's), **Back to Home**
  (primary) and a quiet **Continue anyway**, which opens the page as it is on a phone, remembered for that page for the
  browser session, under a slim dismissible "Not optimised for phones." line. Schedule planning (a draft, opened to
  edit or read-only) adds a quiet **Open the published schedule** between them for whoever the Schedule's `phone` test
  lets read the published Schedule on a phone: it opens the phone menu's Schedule with no draft, and Back returns to
  the notice. Deep links land there and never break.
  The phone navigation and search list only the phone pages.
- **One switch, easy to lift:** each page's `phone` test in `paths` (`app.ts`) and `PHONE_DESKTOP_NOTICE`. Setting it to
  `false` restores every page on phones as before, with no other change. The operator screens' phone layouts are kept
  and stay tested: browser tests bypass the notice by default (`tests/test_browser.py` `Clocked`); the phone-scope tests
  (`tests/test_browser_phone_scope.py`) turn it on.

## Interaction contract

- **Disclosure**: no ▸/▶ triangle or other disclosure arrow glyph is ever shown. The base CSS hides every `<summary>` marker; a summary is a plain text control in the accent colour (24px target, 44px on a phone, visible focus, underline on hover, the native expanded state), worded as what it reveals ("How this was made", "Run details"); a toggle that changes its words is a button with `aria-expanded` (More / Show less). `tests/test_browser_disclosure.py` fails on any marker. The Schedule's new look (`wb_grid.ts`) is the one exception, as its approved design draws it: a Week group head shows a small chevron before its icon, beside `aria-expanded` and the count.
- **Fix list** (the approved Fix list mockup; `fix_list.ts`): one server object (`rota_summary.py`,
  `GET /api/workspaces/{id}/fix-list`) is every surface's count: Home, the footer, Rota tools, Submit, the approver's
  review and the auto-schedule result. Two levels only, **Must fix** (a mandatory rule is broken: Submit is blocked) and
  **Could improve** (advisory goals and fairness; never blocks). The count is of causes, ranked by the checks one fix
  clears (the row's pill, "Clears 53 checks"). A row is the Home Needs-you row: one sentence, one muted line, one action
  (the surface's top cause primary), Show evidence for the evidence, its exact rule lines and the cause's other fixes (Open leave,
  Extend a series, People for this duty: secondary, from its findings' fix hints). The Fix list page keeps the rota's bar
  (the rota switcher, a menu: another rota's Fix list, or **Open its schedule**; its stage; Auto-schedule and Submit for review…
  on a desktop) and its footer health. The footer
  says "⚠ 3 must fix · 5 could improve"; its popover is the one issue list of the causes (each cause once, its sessions
  as chips, ending **Open all in Fix list (N)**). The footer shows the score whenever the rota has one (owner decision, 7 Nov): while anything
  must be fixed it says only "· capped" beside the must-fix pill, which gives the one count; then "✓ Ready · score 71.4"; score deltas between two versions always show. Submit with
  acknowledged gaps: only causes that are not safety kinds, one reason each, press twice; the approver accepts or
  rejects each item (a reject with its reason) and may add an optional note, never a fixed one (a self-approval still
  gives its reason). On these surfaces its words replace blocking, warning, issue, task and finding.
  A long list opens on `FIX_LIST_PAGE_SIZE` rows, then says "50 of N" (and "M safety rules not shown" when any safety
  causes sit beyond the page) with **Show 50 more** and **Show all N**; safety causes always come first and it never
  cuts rows in silence. Keyboard presses on **Show 50 more** or **Show all N** move focus into the first newly revealed
  row while mouse clicks never jump scroll, and live redraws keep focus, scroll position, Filter, Group, Sort and open rows.
- **A check's issues** (`check_issues.ts`: the preview of a rule change, a check's results, a run's details): every issue of
  the check, `CHECK_PAGE_SIZE` a page ("201–240 of 912"), must fix first, then by strength and day, in one order however the
  check is read. Level and Kind narrow a check longer than a page; their numbers stay the whole check's. **Export** is
  always the whole check, each issue once, and names the filter on screen.
  A check older than the rota says **Changed since this check.** with **Check again** for who may ask (it leads to the Fix
  list); one that cannot be compared says that, and never claims a change.
- **Fix list beside the Planner** (the approved Fix list mockup): on a desktop the Fix list is the Planner's docked side
  panel (`dockPanel` key `fix-list`), opened by the footer's health, Rota tools, Home, the run card and a must-fix marker's
  **Fix** (the same item). Must fix is open, Could improve collapsed (Show), grouped by what to do when the server
  says so. A row is one plain sentence (the server's), its line (`detail_line`; never checks counts or score numbers), a **Safety** tag on every safety cause, and where it is: one date chip per
  session ("Fri 11"; past 8, "+N more"; the last two wrap together). The cause in focus shows its fix in place: the
  session's day on one line, then the session panel's own candidates (top 3, "Show all N") and **Assign**. Candidates
  are asked for only when the person chooses the session (its chip, the row's Assign, a marker's Fix) or keeps fixing
  (the move on after their Assign); when the panel opens or an issue list's Open all opens it, the box offers **Show
  who can work it** instead (fill-options is costly). The schedule
  rings the session in focus solid and the cause's other sessions dashed. A safety cause offers no waiver anywhere.
  Phones keep the page with the same rows and Assign (the phone exception for this flow); `#schedule/issues` stays the
  full collection (saved views, Group, Sort, All checks).
  - **After an Assign:** the edit's own `fix_list_delta` updates the panel and the phone page in place, with no read.
    The session it fixed becomes ✓ who, the focus stays on a session that is still open or moves on, and the counts are
    the delta's ("Checking…" until the complete check lands, which is the next read). One source: the footer,
    its Rota health popover and the panel all read that delta, then the next full read; no surface keeps a count of its
    own. The toast's Undo acts on that edit. The top bar takes back the latest available edit each time. Both return
    an edit delta that puts the session back in its cause and removes its ✓ chip. A ✓ chip never outlives a delta
    or read that lists its session again.
  - **Server fields:** a field is shown only where it replaces words or makes a choice right, never
    as an extra line.
    - `missing` is already the line (`detail_line`: "5 sessions · each has 1 of 2 <rank>"), so it is not drawn twice.
    - `where` leads the line only when the sentence does not already name it, and it names the chips for screen
      readers.
    - `eligible_people` 0: the server's best fix is **Who can work it**, never Assign.
    - Each of the top candidates shows the server's one short reason (fill-options `reason_short`) on one line, the
      whole of it in its tip; a name is shown whole, wrapping, never cut. The first who fits is the one primary
      Assign; who would add a warning folds behind **Would add a warning · N** (open when nobody fits). The people who
      cannot work the session stay in the session panel.
    - No reason is dropped without a word: up to three warnings stand in words, more open from "+2 more" (`warningLines`).
      Where a rule can be broken, every reason stands in words before **Break rule and assign**, never in a tip. In Why,
      **Allow once…** stands beside the one rule it admits, and a line says when that is not enough. The
      list is not a live region: only its counts are said, once typing pauses.
    - `could_score_gain` is not drawn: score numbers stay out of rows.
- **Rules and people for one rota**: the Planner's rules panel for the rota has two tabs, **Rules** and
  **Who's available** (Rota tools ⋯ › Check opens either). Rules: Needs attention › Changed for this rota › Checked; a
  safety kind carries a **Safety** pill and, when open, the plain sentence that it (and its lines' numbers) can only be made stricter, and offers no exception anywhere; every
  rota-only change asks for a justification, and the rule shows it with who and the review state. Who's available: one
  strip per person over the rota's dates (leave solid slate, academic or protected indigo hatch, rotation elsewhere
  outlined, not in the department cross-hatch), the result in words, built-in views (default Can work in this rota, by
  the server's eligibility; Available every day / Partly away / Away every day within it; Everyone in the department),
  search, a key.
  The panel is the one place a rota's rules change (one list, the server's rule map); every "rota rules" entry (a
  finding's Open rota rules, Score check, the auto-schedule card) opens it at the rule. **Workload targets for this
  rota** is its own dock: the check's targets, saved target adjustments with their reasons, Adjust workload target.
- **The selection panel**: on the
  Schedule, a day, row, group, person or any cell selects (Ctrl/⌘/Shift + click or Shift + Enter adds, Esc clears),
  shown with the accent ring (in the new look a plain press on a person's name opens their details, and chooses them once
  the rules panel is open); the rules panel follows it: one-line identity, then tabs Details (person card, a cell's
  sessions) or Summary, Rules (This selection | All rules; Change for this rota; Make it the department default…, a
  waiting proposal shown as Proposed), Issues (the one issue list) and a person's Duties. A single session or a person
  on one keeps the session panel (the staffing tool), with the same rule rows.
- **Why** (per session or per person): people grouped as assigned (why they were chosen), could work (the scheduler's
  reason), blocked by a named rule, unavailable, and not eligible; searchable and filterable.
- **Rules explained**: every Rules tab has
  List | Explained. Explained shows each rule as its title (Safety marked) and up to three plain sentences (the server's
  `rules-explained`, else the rule's own sentence and its lines in words), under Must and Prefer; Who narrows to a person
  or rank; Show lines (a button, no arrow) opens the line table; Print prints the explanation alone. A person's Rules tab
  opens Explained for them, and their Details offers "What rules apply to …". A person's effective rules list every rule
  that affects them with its winning line and a source chip (person, rank or programme, tag or skill, everyone); a
  safety kind lists every matching line; outranked lines expand under the winner; the view has an "as of" date. It is
  a view of Rules, never a second store (issue 378).
- **Ranked fair turns** (issue 3851) are switched off in this version (`CANDIDATE_TIER_WRITES` in
  `packages/contracts/schemas.py`, a release constant, not a setting): neither rule editor offers them, and a rule stored
  earlier reads in plain words, says what it blocks and offers no change. Known limit: on a department-sized rota (150
  people, 532 sessions, 60 s of search) the order is not proven in time and the run ends without a proposal, so the
  switch stays off until such a run works.
- Secondary settings live behind icon buttons that open popovers (Notion-style); labels collapse to icons when space is
  tight.
- Sidebar auto-hides to an icon rail and expands on hover or focus; users can pin it (kept). Every
  page has its own icon, a shape no other page, the logo or a view's own controls use, because the rail shows icons
  alone (Home: a house; Schedule: a calendar; Requests: a raised hand; Configuration: a gear; System: a monitor;
  `tests/test_web_nav_icons.py`).
  Account menu (bottom of sidebar) holds appearance, desktop alerts, shortcuts, password
  and sign-out — nothing that has a place elsewhere (the bell opens the inbox; the
  sidebar search and Ctrl K search; the Setup guide is in Configuration).
  Sign out is truthful: the page and everything kept for the account go at once ("Signing out…", the start-up
  look), other tabs follow; sign-in shows only once the server has ended the session. No answer in 20 s or a refusal
  says "Couldn’t sign you out. You may still be signed in on this device." with Try again, the data still hidden.
- Configuration (admin) is grouped by what someone is trying to do, never by where a setting is stored: the Setup guide,
  then seven areas (`CONFIG_KINDS` groups in `config_kinds.ts`): Duties & hours, Places & services, People, Planning,
  Messages & alerts, Organisation, Access & connections. The area of the section on screen is open; the others fold to
  their name and icon (`settings_nav.ts`), and opening one never leaves the page. A person with few sections sees them
  all, unfolded. Record lists carry their count. No catch-all section or tab ("Advanced", "Other") and no tab for one
  control. An address that ever opened a setting still does (`ROUTE_ALIASES`, old tabs included).
  Organisation details holds what applies to every department (`organisation_settings.py`); only an admin who may change
  organisation-wide settings sees its invitation settings, departments and members (`organisation_members.ts`); other admins see the rest locked.
  The audit log's Organisation-wide group shows each change, with its values, to every audit reader of the organisation.
  Where a side panel leaves the page too narrow for the menu beside it (836 px), the menu is one closed row beside the
  search, "Messages & alerts › Notifications" (`menuRow`): a press opens it, Escape or choosing a section closes it.
- **Search settings** sits above the menu and answers plain words ("how long can people stay signed in"): the settings
  that match, each with where it is and its line; Enter or a click opens the section at that setting, scrolled to,
  tinted for a moment and focused, on this page without redrawing it, so unsaved edits stay. The same settings are in the
  command menu. The index is read from the definitions the pages draw from (`settings_search.ts`), never a second list:
  `tests/test_browser_settings_search.py` fails when a setting is offered but not there, or there but not offered.
- **A setting is a row** (`settings_rows.ts`), its words in one place (`settings_defs.ts`): the name on the left, the
  control and its unit on the right. As little text as possible: a line (`line`, about eight words) shows only where a
  wrong choice would surprise someone. The whole meaning (`more`) is behind the "?", in the control's description, and on
  screen while that setting is being changed. A setting that only qualifies another sits in its row (`joins`: No inactivity
  limit). A safety warning or a consequence is never dropped, only shortened and placed where the choice is made.
  Rows that belong together share a card under a heading. The control fits the value: a switch, the week as a strip from
  its first day, a picker, a number with its unit, or lead times on a line that ends at the duty; never a line to format
  by hand. A value that differs from the contract's default says "Default: 7 days" with **Use default**; one still at its
  default says nothing. A locked row says who may change it. Rows are at most 920 px wide so a name and its control read
  as one. A choice that needs reading, or several numbers that only mean something together, takes the row's whole width
  (`set-wide`, `numbersControl`).
- **Draw what settings add up to** (`settings_visuals.ts`), above the rows that change it and repainted with them: one bar
  for a whole and its parts (`shareBar`: fixed order and colours, a gap between parts, each named with its share), steps
  with who acts at each (`flow`: how a swap is approved), moments on a line (`timeline`: announcement reminders), a time to
  scale (`runTimeline`), a day to scale (`dayBar`). The picture shows what the server does, not what the names suggest
  (automatic reminders repeat at the longer of the two settings), and says the same in words to a screen reader.
- **Record lists** say what is unusual, not what is ordinary: a record in force with no end has no date line, "Not set"
  and "Any location" are muted, and **Used by** (`record_use.ts`) counts what depends on it ("11 people", linked to them;
  "Not used" muted), read before it is renamed or switched off. It is left out when its list is not held, never guessed.
  **Services, Duty types, Locations and Leave types are one short line each** (`record_list.ts`), as the Rules list: colour,
  name, code, at most two chips for what differs from the usual (Virtual, session hours, the place it is inside), one
  number under a heading that holds its unit, and Edit as a small mark. In use, in person and any location are silent;
  Inactive, Archived, Upcoming and an end date are said. A gap is said once above the list, a button with how many
  records have it, which lists them, and marked on a row, in a word ("Hours"), only while
  most records do have it; where most miss it the rows are silent and one that has it says so ("In person"). The opening hours
  most services keep are said there too ("Usual hours: …"); a row names only hours that differ. A repeated type is a group heading. The
  columns behind the line stay in Properties, Filter, Group and Sort; Switch off is in the row's menu.
- **Setup guide** leads with the next step, then what is left, then what is optional; done steps are a short list last.
- While a section is read its menu and search are already there and work; only the pane waits, as a skeleton from the
  first frame, and what replaces it is never faded in from nothing. A read that fails says so in the pane, with Retry.
  The pressed section is marked at once and its button never turns busy: no spinner beside a name, and nothing moves.
- Sign-in (`sign_in_config.ts`) is the
  server-wide method: password only, institutional only or both; the provider fields show once institutional sign-in is
  on; the client secret is write-only ("Set"); the redirect URI is read-only with Copy; Remember me for (days), 1–90; each linked account shows its issuer and is confirmed for a new issuer
  before saving; saving takes a reason, the
  same-button confirm and the read revision (a conflict offers Reload); Undo one step. The break-glass line (a local
  administrator can always sign in with a password) shows only with institutional only. Programme set-up stays on Programmes & rotations
  (programme leads own it). The auto-schedule defaults and one run (Schedule › Auto-schedule) share their presets, time fields and
  words (`generation_options.ts`).
- Console (`#console`, last in the sidebar under Platform; `platform_organisations.ts`) is the platform operator's alone
  (the operator capability, never an admin role). Organisations lists every organisation on the deployment with its
  status, departments, people who can sign in and last sign-in; New organisation makes one with its first department and
  administrator and shows the invitation link once. A row opens the docked panel: its facts, its history with each
  reason, and Pause, Reactivate or New invitation link, each with a required reason. Pausing refuses every sign-in,
  session, agent and calendar feed there and holds its background work; nothing is deleted. The server names nobody
  but the administrator invited here. The operator's own organisation cannot be paused and offers New department where
  the deployment allows it. Desktop only.
- The name and logo and the sign-in settings are one set for the whole deployment. With one organisation its
  installation administrators change them; with more, only the platform operator, and others read who to ask.
- System › Delivery (`#system/delivery`, right after Operations; `notifications.ts`) is the installation operator's
  alone (the operator capability, never System operations or an admin role): System push delivery and Pause calendar
  feeds, the shared switches with their defaults, in the single-column settings form. Save stays disabled until a switch
  changes; Save and Undo last change each show what changes, that it applies to every department on this server, and
  what follows (alerts silent, calendars not updating) before a required reason and the armed confirmation; a stale
  revision offers Reload. Undo puts back only the two switches, and only when the latest change moved one. Desktop
  only: no phone navigation or search entry, and a link or a narrowed window shows the desktop notice; continued on a
  phone, the switches are read-only. The scope line stays in the panel (the page header moves to the top bar). While push
  delivery is off for the server a quiet `.notice.info` says so. Account › Notifications › This device (SKvgw) says
  "Your department hasn’t turned alerts on" or "Alerts are off for this server", each "· updates appear in your Inbox",
  with no button, browser steps or Add to Home Screen on any device; only while both are on but push is not configured
  yet does a computer keep its tab-alert choice (a phone, or a missing status, shows "Alerts aren’t ready on this server
  yet").
- Duty types show the reason when a staffing change is waiting for approval. The fields show the current version.
  Rules › Duty staffing approvals shows the current and proposed values. A different authorised person can approve
  and activate the complete version with a reason.
- Short codes (Places & services): a service or location may carry an optional short code by the duty type's rule (A–Z
  and 0–9, up to 6; `ShortCode` in the contracts), set in its form or in place on one row or many, with Undo; a grid
  chip says the code while its tip and accessible name keep the name, a schedule image copies the drawn grid, and a
  blank code shows the name. On paper and images the key pairs each service and location code with its name, listing
  only the codes that page or image draws (a group image keys its own); a spreadsheet cell holds the full name, never
  the code; a People × Days or Timeline day column widens for a name only when a drawn chip shows one, and a saved
  column width still wins.
- Times of day (Configuration › Duties & hours, `times_of_day.ts`): the department's named parts of the day, one row each by start
  (code in its colour, name, one-character code, start, colour, where it ends), the contract's defaults until saved; a name,
  code or start used twice is said on both rows; Save takes a reason, Undo one step. Colour by › Time of day draws each duty
  in the part its local start falls in, with the code on People and schedule chips and each part in the key.
- Closures (Places & services, `closures.ts`): the periods a location is shut, one row each, whole days unless Whole days
  is off. Admins and coordinators add, edit and remove them, each with Undo.
- Events (Messages & alerts, `events.ts`): one row per date. A repeating event is one definition with many dates, so each
  action names what it changes ("Edit this date", "Edit the whole event"). Who shows answers and reads (`receipts.ts`,
  shared with announcements, where it also reminds the rest). The people an event is for see and answer it on Home ›
  Events, which is hidden while there are none; planners manage every event here, and Home shows only their own.
- Email (Messages & alerts, `email_settings.ts`): admins set how the department sends; each coordinator connects only their
  own Microsoft mailbox and sees nothing else there. The server's password, client secret and data key have no field: a
  line says what whoever runs the server must set, only while the setting that needs it is on. These settings keep no
  shared history (their values are addresses), so the page has Undo but no History. "Email and draft" on an announcement
  or event date (`email.ts`) says who it reaches, who has no address, what was sent, and downloads the draft.
- Auto-schedule & scoring (`autoschedule_settings.ts`) opens on Main choices: what an admin decides, as three groups of
  setting rows: What matters most, What it may change, How long it may take. Priorities are chosen by name (Recommended,
  the contract's presets, Your own mix), each card drawn as the bar it makes; the chosen mix is one large bar with each
  part named beside its share ("35%"), and one locked line says what always comes first (safety, must rules, required
  places). A run's time is drawn to scale with what ends it sooner. The five weights show only for Your own mix; choosing it changes nothing until a number does.
  Weights are relative: any total is fine and is not said; a warning speaks only when they cannot be used, and says why.
  A choice with consequences is a pair of cards that say them (`choiceControl`), never a select. The numbers behind the
  choices are on Fine tuning, the wish points and kinds on Staff wishes. A save sends only what changed. A kind that may repeat offers Every week in
  the wish form (weekdays, dates, a limit per points period); a coordinator changes one repeating wish for one draft rota
  from its menu.
- Score review (`score_review.ts`): Configuration › Auto-schedule & scoring ›
  Score review lists every soft rule line of a draft (the shared collection table) with its tier, weight and points
  lost (the number and its share, never a coloured bar), sorted by points lost; a tier or a Fair share weight changes
  through the governed rule proposal; Must lines last, not editable. The score's parts that lost points sit beside it;
  the plain explanation is its "?". Coordinators see this tab only. Reset to recommended and History sit beside the
  page's title.
- Settings history (`settings_history.ts`, `GET /api/settings/history`): one history for every setting, behind History
  beside each settings page's title, in the docked side panel, so the setting stays in view. It opens at that page's changes; "All settings" shows every change this person may
  see. One row a save, newest first, under its day: the setting, from → to in a chip (two at most, then "+3"; the new
  value is never the one cut short), the reason, who and when. Opened, a row lists every change and the reason in full,
  each said once. A value that was never kept says "changed", and a secret only ever says that. Undo and Restore are at
  the end of a row only where the setting has them, ask for a reason, say what goes back together, and wait while the
  page holds unsaved edits; the list then reads again. Who reads a change is who may make it (`settings_history.SECTIONS`, `writers`). A setting the
  organisation's departments share (name and logo, sign-in, organisation) lists the saves of all of them, each naming its
  department when it is another one. A new
  setting is added to that list and to `settings_defs.ts`. A record's own history (a duty type, a planning group) stays
  with the record.
- Auto-schedule run card (the approved run card mockup): one card, no steps. Setup is one line (dates,
  clinics, people, keep existing) with Change, which opens those fields under it; anything that changes what happens
  (nothing to fill, what the basic scheduler does not weigh, a choice kept on this device) stays above them. Then the
  priorities as one segmented choice (the contract's presets, the chosen one's weights under it) and the two search
  numbers (Search time, Keep improving fairness). Running, the same card shows the stage and time used of the allowance,
  the best score so far, big, with its line, when the last better schedule came or that it is levelling off, and three
  numbers (open places, better schedules, the stop window); a queued run offers only Cancel, a searching one Stop and
  keep best (the primary: it keeps the best schedule for review), Add time (only when minutes can still be added) and
  Cancel (it discards: the same-button armed confirm), each with its "?". Times read as people read them, one format
  (`duration` in `dom.ts`: "2 min 4 s", "55 min"); while searching, time used and "up to … left" of the allowance.
  A run says the settings it was accepted with (`runStops`, its stored options) while it runs and when it is finished,
  never the form's or the department's of now. Every time beside the search is on the search's clock; Run details give
  preparing, searching and final checks, which add up to the run (`runTimes`). A step has one name in the panel, the
  footer and Recent runs (`runStage`), and nothing says Ready before the run is done.
  Every length of time is typed in the same words too (`durationField`: "15 min", "45 s"; a bare number is minutes),
  one input per time, its label, help and bounds from the contract (`GENERATION_TIME_FIELDS`), never a unit in the label.
  Who a run schedules is one short line everywhere (`conditionsSummary`: "Everyone", "9 ranks · 80 people"), the whole
  scope in its tip and the run's Review; a run still going is a Recent runs row with its stage and time, not Review. The result leads with one sentence, then four numbers (Must fix, Could improve, Open
  places, Score; one that is 0 before and after is left out, but Open places stays
  beside a Must fix), then the one next step (the top must-fix cause, the rest
  behind their count), then Discard and Apply. **The review reads one run** (`run_findings.ts`): every number, cause,
  session and person is that run's own, so it adds up before Apply, after it and after a later edit of the draft, and
  nothing in it is an action. "from 3" beside a number opens the causes the draft had **Before the run**, in place. **Changes** says what
  the run does ("4 places filled", "1 person taken off, on leave or away"), never the problem it works on. What the run
  relaxed stands apart from what its last check found, with one line why. The saved draft has one place of its own after
  them, **In the saved draft** ("Changed since" when it was edited after this run was applied; before Apply the drift
  note says it), with the only way to its
  Fix list and, for a run without a score of its own, the draft's score. The clash card
  keeps its choices, each naming what it acts on; when the draft changed since, a new run comes first. A run without a
  stored Fix list says in one line that only its result is known. A rota check never takes the card: it is the footer's working item with its Cancel.
  The run's receipt (`solverReceipt`) badges the status as CP-SAT names it (OPTIMAL, FEASIBLE, INFEASIBLE, UNKNOWN),
  then lists each priority stage in search order: its contract name (`GENERATION_STAGE_LABELS`) and Best proven only
  when the engine proved it, else why it stopped in `GENERATION_STOP_REASONS` words and A better one may exist; no
  worker count. Beside OPTIMAL the proof sentence is behind the status's "?".
  When Apply checks a proposal again and its safe-subset check reaches its time allowance, it says the check ran out of
  time (`nothingAppliedWords`), never that none of the changes fit, and the partial line says so for those left out.
  Stop when (`stopFields` in `generation_options.ts`; the department's own are in Configuration › Auto-schedule & scoring) sits in
  Setup › Change: one line ("After 5 min, or 10 s without improvement") while every stop condition is the department's,
  the conditions under it (no improvement, within % of the best possible, a target score, Stop by — a time today, per
  run only — and If rules conflict: Stop and show me / Continue with fewest broken rules, which warns that every broken
  rule is a must-fix and blocks publishing); a changed condition stays open and is said on the setup line. Words and bounds are the
  contract's (`GENERATION_STOP_FIELDS`, `GENERATION_CONFLICT_CHOICES`); a run sends options only when one differs. Why a
  search stopped is said once, in the solver receipt above the result, in the contract's words (`GENERATION_STOP_REASONS`,
  from `search_stop.reason`). A
  run that stopped with a saved checkpoint (`resume_available`) shows "Best found before it stopped" with More search
  time and Continue (`job.continue`); a run continued past a conflict says "Continued with N must fix · each blocks publishing
  until fixed". A rules conflict's clash card says where and when each cause is (clinics, dates) and its smallest
  fix as one button (an exception for one person, Allow for this rota — never a safety rule — or Leave as open place),
  then two choices: Stop and fix rules (Rules in this rota) or Continue with fewest broken rules (a new run, same options).
- Later draft check (`continuation.ts`): a review whose draft is the earlier draft of later ones offers Later draft (the one
  match chosen) and Check the later draft for the chosen suggestions; the answer (can still be scheduled, cannot, or no
  answer in time) is one outcome under it, the CP-SAT status in Run details, and it goes when the selection or either
  draft changes. Advisory: Apply and Apply chosen stay the way to the draft.
- Show, don't hide: prefer tabs (`tabs()` in `dom.ts`), labelled facts and tables to `<details>`.
- No dead ends: a state that stops the work says why where it happens, with the way forward one
  click away. A choice with nothing to choose from yet says so under the field with its setup step (`missingSetup` in
  `setup_guide.ts`: the step's own button for someone who may set it up, "An admin sets these up" otherwise); an empty
  draft week names Add session (not the filters); a disabled Run says why before it is pressed (every disabled button
  does: `button()` refuses `disabled` without `why`, and `disabledWhy` shows it as words after the button and its
  description; a reason the control's place already says (first or last page, nothing changed, a run
  stopping) is its description for screen readers only, never shown twice); a list filtered to nothing
  offers Show all. An empty state is `empty()` (a page or section) or `emptyLine()` (a card, panel, popover or list):
  one short sentence and at most one next action, never a hand-written muted "No …" line. A Configuration or Programmes
  list with nothing in it shows its title and that one action; what the kind is for is behind the "?" beside the section's
  name, as above a full list. A line stays only where the name does not say what it is (`line` in `config_kinds.ts`:
  Resource pools, Scheduling groups, Contact types, Tags, Attachments) or for what the kind changes (`effect`).
- A read that failed is never an empty state: "No … yet" is only what an answered read says. A read the server
  refuses (403) says "Not available for your role." as information, with no Retry; any other failure is an error with
  Retry inside the message. One builder: `readFailed()` in `dom.ts` (`tests/test_web_ssot_guards.py` keeps it so).
- Ctrl/⌘ K opens the command menu from anywhere (each typed word matches a word start, in any order); `?` lists
  keyboard shortcuts. Alt M (`MESSAGES_KEY`) goes to the newest message's Undo (else its Dismiss) from anywhere;
  why a press on Submit for review… or Publish… opened no dialog never fades: it stays until the next press, until its
  reason is gone or until the person leaves the rota; a message stays while focus or the pointer is in it, and Esc, Undo or Dismiss hand focus back to the control it came
  from, as does an Undo that turns its message into a saving note. Not F6 (the browser's move to its address bar).
- **What stays on screen.** One rule for every page (`app.ts` `drawPage`), and for a list read again in place (`dom.ts` `keptListFailed`):
  - The same person, roles, department and address: the page stays. Another week, view, version or record is never shown under the old one.
  - Read again: it stays until the new one is ready, not to be used while the person waits for it (`sameShown`; the Schedule's grid: `keep`).
  - Failed (a server error, no answer, or an unreadable one): it stays with its time, "Couldn’t refresh · showing data from HH:MM"; after a 503 or no answer it is read again by itself, after 5, 10, 20, 40, then every 60 seconds, a little sooner or later in each tab (`read_again.ts`); at once and from the start after Retry, when the server or the connection is back, or when a hidden tab is looked at, which asks nothing meanwhile.
  - Refused (403, 404), or another person, role or department: everything of it goes at once, with its panels, counts and kept copies; what was typed is given back alone (a settings page's unsaved changes together, each by name: `dom.ts` `unsavedSettings`). Only what was refused goes: a card, a panel or the shared lists beside a page's own read go alone, and if it is not certain whose read it was, the page goes.
- The failed notice (`showStale`) is one banner above the page's header and toolbar with Retry inside it; it names the day when that is not today, and adds the server's
  message when it is a sentence for people, never a bare status phrase such as "Service unavailable". On the Schedule the footer and an open session's panel say "May be out
  of date" too, "Ready" becomes "Was ready" and "All clear" "Was clear", and Submit, Approve and Publish wait for a read. A page that showed nothing shows `readFailed()`
  (above): "Couldn’t load <page>." with Retry, plus Report this problem on a 5xx or lost connection. In a tab still
  running an older bundle than the pulse's `build`, that failure reloads once onto the new one ("Updated to the latest
  version"), or, with anything unsaved open, offers "Reload to update" instead and keeps the update bar. A
  reload waits for a save of the person's own; one that was refused or not confirmed keeps the page and its reason. An
  error message, an error notice or an uncaught error there (a bug or server fault) takes the same one step
  (`stale_bundle.ts` `updateAfter`, once per bundle).
- Feedback (`feedback.ts`): one dialog from the account menu, the footer, Ctrl Shift F, Ctrl K
  and "Report this problem" on an error toast or notice about an unexpected error (a 5xx, a lost connection, a bug), not on
  validation or other errors the person can fix. Writing on the left, the page picture on the right
  (one column below 900px); Mark a spot is red, Hide area is a solid slate block; "Details sent" lists exactly what
  goes. My feedback for everyone (phone too); System › Feedback for admins and auditors (desktop).
- **System › Audit log** (admins, auditors, developers): one row per change reads who did what, with up to two values
  before → after; Open shows the entry in full beside the list (`openAuditDetail`). The Kind of change filter is the
  contract's `AUDIT_GROUPS`; **Organisation-wide** (its settings, branding, sign-in settings, new
  departments, feature flags) also finds changes made from the organisation's other departments. A feature registers its actions in `packages/contracts/audit.py` and records with `record_event`, or `note_changes`
  inside a command (`services/audit_log.py`); the log then words, filters, shows and exports them with no page code.
- Status footer, on every screen: the screen's own status on the left (Schedule with a
  draft: open places, Must fix, overlap / other drafts and the score, each opening a list;
  Schedule published only: the published days in view for planners, your duties in view for
  staff; a page with one list: its row count; others add theirs with `footerStatus()`),
  general status on the right as icons when all is well, words in the tooltip and accessible name; a change of state
  (Saving…, Not saved, Offline) also shows its word beside the icon (a speech bubble: Send
  feedback, Ctrl Shift F, desktop only; ✓ saved, a spinner while
  saving, red when a save failed; a save whose answer was lost (no reply, a gateway error) is never "Not saved": it reads
  "Checking whether it saved…" while the same command is confirmed with its idempotency key, then Saved, Not saved (a
  real refusal) or "Couldn’t confirm" with Check the rota, never a blind retry; a message whose action saves
  (Undo, Redo, Try again) stays open with a spinner and the footer's own words until that save settles, its own timeout
  stopped; the outcome is then the next message; a background read (a refresh after a save, a live update)
  still waiting after 10 s shows a neutral "Updating…" with a small spinner at the footer's left until it lands, never
  a warning or a connection state, nor while another footer state already says it (a job's own progress such as
  "Checking the rota · m:ss", or a save's "Saving…") (supersedes "Server busy"; an opening page keeps its
  skeleton's Still loading line, see Loading); a connection dot, offline red with "Offline · retrying" shown in words beside it
  (colour is never the only signal); an amber flask "Test environment: test
  accounts only" / a shield for Production). The footer holds status only, never a legend (a
  screen's key is the shared `legend()` beside its view; `footerLegend` retired). A view's key (`legend()`, dom.ts) lists every
  colour, mark, code and state the view draws, even one a row head already names, and nothing it does not draw;
  it explains system symbols and encodings only, never people: no list of names or personal codes in any layout, print
  or export; a short or coded name shows the full name on hover and focus and opens the person or session on click or
  tap;
  Properties, Colour by and Layers in View settings choose both; the key has no settings button of its own (one View settings per collection).
  **A legend is always BELOW the content it explains and ONE line only, on every page; never above, never multi-line**.
  The one `legend()` component draws a single line under its grid, schedule or table. What does not fit (the last first; the first entry
  always stays) goes behind the key's own "+N" (`overflowMore`, the shared "+N"), which lists every entry. The footer's
  "? +N" (below) is a separate button that lists status items only; no legend entry ever goes there. "+N" is a button: a click, tap or Enter opens the
  shared popover, and hover or focus shows only its tip. The popover lists every item, one per line, as symbol and meaning. "Always visible" means this one-line strip
  plus +N. Exports cannot hover, so a PNG or PDF prints the full list at the bottom of the page instead of +N
  (nothing hidden). Every
  status item shows inline while it fits; as the width shrinks the ones that no longer fit (the last first) go behind
  one "? +N" button, which lists them (same icons, words and actions); the
  button shows only while something is hidden. Real widths (ResizeObserver), refitted on resize and live updates.
  A phone keeps the first item (the main count or the rota health) and the button. It is the only place for
  rota health. Its controls (rota health, score, overlap, proposal, Needs a check) act through one delegated handler
  (`dom.ts` `footerAct`): a footer redrawn between press and release still acts on the same control
  drawn again under the pointer, a control lent to "+N" keeps its action, and a popover that cannot be built says so
  instead of not opening. The window scrolls; a long main collection table uses one native viewport that reaches down to the
  status footer (`fitHeight` in `table_view.ts` publishes where it starts as `--dt-top`; at least 320px), so its
  header stays visible, both scrollbars remain reachable and no empty band is left below it on tall screens.
  Short tables keep their natural height; tables inside dialogs, docked panels and the Planner
  use their containing view's layout. Selection, expansion and wrapping retain the table's
  scroll position; changing its search, filters, sort or page starts the new results at the top.
  Dates and numeric values stay intact; deliberate column wrapping breaks between whole values,
  and scope pills remain inside their cells with the shared +N control. The footer sticks to the
  viewport bottom and publishes `--status-footer-height`, so bulk and selection bars,
  toasts and sticky form footers sit above it. Phones: one compact row, icons and numbers.
- Sticky blocks: a header, tab bar, stepper or toolbar and what it stacks on are one opaque
  block — no gap, nothing scrolled shows above, under or through it (the top bar is opaque too). Dialogs and docked
  panels keep their head fixed and scroll their body; a scroll container with top padding names it `--pad-top` and its
  sticky blocks rise over it (one rule in `app.css`); the Schedule's view scrolls under its toolbar so the day header and
  column heads stay in sight; its group heads stick under the day header at one height (the tallest), so one stuck
  over another never shows the other beneath it. `tests/test_browser_sticky.py` sweeps every screen for it, and the
  Schedule's Week, Month and People with each docked panel open (Fix list, rules, session).
- **A press always ends in what it asked for, or in words.** A live update never costs it: a list forgotten while a press
  reads it is read again (`readFixList`). While a button is held down (mouse, finger or Space) its part of the page waits:
  a background redraw, a docked panel drawn again, the Auto-schedule panel's reads and the messages move or replace
  nothing under it until it is let go (`dom.ts` `redrawAfterPress`, `whenPressEnds`), so the press reaches the very button
  pressed. New code that redraws buttons on its own (a poll, a live update) waits the same way, through the same
  functions. Each part of the page has one such wait, with one end: the release, a cancelled touch, the browser's own menu
  or a drag, the window or tab left, a dialog opened, the button gone, a sign-out or changed access, or five seconds after
  the wait began, however many presses follow each other. Only its newest redraw is drawn. Until it is drawn the part
  counts as out of date (`behind`) and never passes for current: Submit, Approve and Publish are closed at once, beside
  any other reason they have (`addStepHold`, reason `redraw`), and from 0.3 s on the footer says "Updating…" and the checks' counts are
  grey. A dialog, menu or field that the press opened puts the redraw off until it is closed, and no longer. What cannot wait keeps
  the press: the top bar and footer are drawn again at once and it acts on the same button for the same thing
  (`keepPresses`, whose key names it), and a message a dialog takes along acts by its own button. A message that lands on
  a held button lets its release through. One that has to stop (the rota moved on, its check is running) says so and what to
  do; only a page left, a sign-out or a withdrawn role ends it quietly.
- **On a phone a message never keeps a control out of reach.** What it lies over (the page, a sheet) gets room at its end
  while it shows (`dom.ts` `makeRoom`), so the last control scrolls clear of it. Nothing on the screen moves when a message
  arrives or leaves: a sheet keeps its height, and the room goes only once the person has scrolled up. In a form the room
  lies above its buttons, which stay at the bottom edge. Inbox messages share one place: the newest says "· 2 more".
  `tests/test_browser_message_room.py` opens every phone page.
- Loading, one helper (`loading.ts`; the approved light and dark loading mockups): nothing shows for a wait under 300 ms; once
  shown a state stays at least 400 ms; content fades in as one block, never pops.
  What a page says never waits for an animation, as a busy browser may stay on its first frame. So no entrance starts
  invisible: content in its place starts pale (opacity .4; in Auto-schedule's live view .6 and nearly in place) and what
  floats over other content only moves. In the live view what left is gone at once, and names, counts, the step and the
  time bar show their new value at once. Paper shows every animation finished, and the start screen without its wait. Two
  movements still start elsewhere (#4232): a chip that flies in the live grid, from its old cell, and the phone menu, from
  outside the screen. Waits are aria-busy and said once in one polite live region; reduced motion keeps every state without movement; colours from tokens only. Pages: a 2 px
  accent bar under the top bar (`topProgress`) only for a wait over 300 ms that the person started — opening a page or
  address, their Refresh or Retry, their own save — as a slow, soft sweep (2.4 s, no glow; still under reduced motion).
  Background work never shows it: live updates, polling, the automatic check, the whole-rota read;
  a page that stays while the person waits for it to be read again (**What stays on screen**, above) has the **Still loading
  line** over it past 15 s (`loading.ts` `stillLoading`);
  a background redraw keeps the page on screen and usable and swaps it quietly: never a placeholder over content already
  shown, and the row being read stays where it is (Home: `home.ts` `patchHome`, `holdPlace`; the Schedule's grid and
  Auto-schedule panel: `app.ts` `plannerScroll`, `autoPanelScroll`). A skeleton in the page's own layout
  (`skeleton`: table, cards, calendar, panel sections, lines, one line in a row or hover card) — never a blank page or a bare "Loading…"
  (work being done is `working()`'s one spinner line: "Checking the rota…"); a page's
  skeleton fills its content area down to the footer, its rows repeating to the height. A wait is
  only its skeleton: nothing is drawn over it or over the page — no spinner card, no "Still
  loading…" — and its words ("Loading Schedule…") are for screen readers only, said once. Past 15 s one quiet line in
  flow at the top of the skeleton (in a card, panel or dock, inside its body), the **Still loading line**, says "Still
  loading · m:ss"; on failure it reads “Couldn’t load <section>.” + Retry, on timeout “Didn’t load in 1:00.” + Retry;
  Still loading in muted text, its clock said once; a failure ending in error tone, a timeout ending in warning tone; it takes its room
  from the skeleton's rows, so nothing moves, and never takes focus. A read the caller can replace offers Retry on the Still loading line (idempotent reads only; a late answer is dropped). The 15 s is one constant (`loading.ts` `RETRY_AFTER`), never a literal at a
  call site. No loading state is positioned over content (`tests/test_web_loading.py`). Header and toolbar stay usable. A list that opens on a remembered saved view waits for the views before its first draw: skeleton rows, its toolbar shown but disabled with 'Loading saved views…', the page header usable; a failed or timed-out read draws today's list with the warning notice. Start-up: until the account is read, one logo (72 px high: the organisation's wordmark
  when it has one, else its emblem) with the app's name under it and one thin accent line (`skeleton('boot')`, the top
  bar's indeterminate movement) stand exactly where the sign-in card draws them, so nothing jumps up to the form.
  `startup.ts` asks for the branding before the styles and the app's code, and the code preloads give way to the logo.
  Its place stays empty until it is here; after 3 s, or when it fails, the bundled emblem stands in, never before the
  organisation's own. For the first 300 ms only the logo shows (a quick start never flashes the words; a timer, no fade), then the
  words follow and the logo breathes slowly (2.8 s, scale 1–1.04); reduced motion keeps it
  all, standing still, the line a full bar. Nothing else shows while it waits; past 15 s the Still loading line sits
  under the bar and moves nothing. The same 15 s applies before the app's code has run
  (`startup.ts`), so a module that never answers ends in the timeout with Retry (a reload); a module that fails, or a failed
  start, keeps the same column with "<short name> can’t be reached", the reason and its buttons. The frame
  comes first once signed in and each Home card loads, fails and retries on its own. A live update that changes the
  account's roles waits, like every live update, until no form is open or unsaved before the app starts afresh. A long check or job is one
  footer working item with elapsed time ("Checking the rota · 1:12") and Cancel, never an ETA; a failed one names its
  cause in words ("… stopped after 2:33. <person> added a wish for <date> while it ran.") with Check again, and one the server
  refused before it ran says "The check didn’t run." with no elapsed time. A stopped run or check says what happened,
  whether anything changed and what to do next, by its stored code: run it again, do something first, or report it. The
  contract's `JOB_STOPS` is the one source (`job_stops.ts`), and a button that is the next step is not repeated in words. A
  cancelled check keeps the last results marked "Not checked" (grey). A check that ends while its results wait for an open
  form stops its clock at once ("Check finished · awaiting results", counts marked as the last check's; "Newer rota
  information to load" when rules, people or availability moved on from what is drawn). Offline says "Offline · retrying" and "Not
  saved" in words; a send that cannot go is disabled with one line saying why.
  An action a role can never take is decided in one shared helper (`roleAction` / `roleMenuAction` in `dom.ts`, with
  capability-derived wording via `onlyHolders`), never per screen: a reader with no stake in the
  object does not see it; a reader with a stake (owner, co-editor or assignee) sees it disabled with the reason in words
  ("Only approvers change this"). An idle form shows no red text before
  anything is chosen (Exports: the picker placeholder says what is needed, Download disabled with the reason for
  screen readers). A sign-in from the wrong address redirects to the configured canonical address, else says in plain
  words to sign in at the usual address, with one button to it. Docked panels load their
  sections as skeletons. Buttons doing work (`busy`, built into `button()`): disabled and aria-busy at once, then a
  spinner in place of the icon and "Applying…". Sign-in is always identifier first ("Username or
  email", Remember me, Continue; the server routes to the password step or the provider, an unknown name gets the
  password step). It offers the account last used on this device (account_memory.ts); an invitation or password
  reset finished here replaces it with the account just set up. The password step shows the name with "Not you? Change" and keeps the username in the form, hidden,
  for password managers; a delay (429 `retry_after`) is a calm
  countdown with the button disabled, keeping what was typed. Only the button changes (spinner, "Signing in…", fields
  locked); a refusal says why under the password, keeps the input and focuses the password; success has no splash —
  the app frame appears at once with the page as a skeleton while the sign-in card fades out (~150 ms). A page reload
  takes the same path. Work being done rather than read (rule checks) is one spinner line (`working`).
  If a session ends during an edit, sign-in covers the current page. Institutional sign-in opens in a new tab.
  The editor returns with its entries after sign-in to the same account and department. A change of account or
  department opens a fresh page.
  If the new tab can't report back, returning to the page checks the sign-in; a browser without tab messaging offers
  same-tab sign-in and says it clears the entries.
  Form dialogs' Save is the same busy button ("Saving…" with the spinner after 300 ms).
  Actions apply optimistically where the reply allows (`savingMark` / `savedMark` / `failedMark`): the change shows at
  once, what is still saving carries a small spinner and a dotted underline, ✓ once confirmed; a refusal puts the row
  back with "Couldn't save · Retry" (no Retry when the record changed meanwhile: the conflict toast asks to reload);
  one summary toast with Undo. All checks batches (the Fix list's per-check view), Rules acknowledgements, and Schedule assign / remove (the
  person shows joining or leaving the session at once). Every draft edit, forward or Undo, applies in place from its
  reply (the sessions changed or removed, the issues that came and went, the rota's health): the Schedule reads only
  the draft again — two requests per action, no page refresh, scroll and selection kept. Eligible draft assignment
  saves can finish before some workload and travel limits are checked. The Fix list shows the pending check and any
  conflicts it finds. Undo remains available, and review waits for a current check and a correction to any late conflict.
  Long jobs (auto-schedule)
  show a real percentage, the step and time used (in the footer's run strip; time left of the allowance is on the run
  card) and Cancel, never block, and say when a run finishes while you
  work elsewhere.
- Auto-schedule live view (approved mockup; `autoschedule_live.ts`, `autoschedule_motion.ts`): while a
  run is shown, People and Week follow the solver's real better schedules (never simulated progress). Hybrid flies the
  big moves (fills from the People view's **Open places** row, swaps, moves of 4+ rows, moves between sessions) within a
  flight cap and rolls the rest in place; FLIP batched to one read/write pass per frame; transform and opacity only
  (Web Animations API); reduced motion settles every change at once, nothing moves. No Pause buttons: the viewer's own **Animate auto-schedule** choice (account menu, a menuitemcheckbox kept with the display
  preferences) turns motion off like the department's Off, and the grid holds still while the solver goes on. The strip is the one live region for the
  step (the panel's stage line is one only on phones, where the strip is hidden); in a full footer the rota's health
  folds after the screen's other items. The footer's run strip is one item: step ("3/5
  Improving", Roll), 120×4 time bar (`--line` track, `--accent` fill, `--ok` at Done), time used ("1:44 used", never a time left); one
  polite announcement per step. At Done a "Ready for review" card shows only what the footer does not (score gain,
  duties changed, better schedules) when the Auto-schedule panel is closed (an open panel shows its review); changed
  cells keep a quiet accent ring. Settings: Configuration › Auto-schedule & scoring › Animation (labels only, a
  preview that plays the values typed).
- A finished job's result leads with its outcome: one status box in plain words (icon + tone:
  ok / needs you / stopped), then at most three numbers, then short groups that open to compact tables, then one card
  per thing that needs you with one main reason and one fix (details behind "Why"); advisory notes are one line; one
  primary action in the footer (Apply N changes; Discard is a link). No run-on sentences of names, no statistics walls.
- Settings pages have one save control: while there are unsaved changes a save bar (`saveBar` in `dom.ts`: amber dot
  "Unsaved changes" and the names of what changed, Discard with same-button confirm, Save) is pinned above the status footer, so a long form saves
  from anywhere; Save opens the reason dialog, which lists each change as old → new (`settings_changes.ts`). A value put
  back is no change. A section saves with one command and never holds a second Save or a switch that saves by
  itself; Names & codes, AI provider and Name and logo save this way too, the last with a new logo sent only at Save.
  Turning the department's person label on or off, and any change to the name, logos or icon, needs a reason; AI
  provider's note is optional. Records on a settings page (AI providers) keep their own dialogs. The provider list is one line each: name with its model beside it, who receives the files (the heading says what is sent), whether a key is saved (its date in the tip), then Test, Edit and Delete; Test is held with its reason until it can run. Undo of another section's save keeps the edits on screen. No second Save in the header. A save patches the session from the
  command's reply and draws the page again (nothing else is read). Each Configuration section has its own address
  (`#configuration/department`).
- A rule just proposed is brought into view (scrolled to, accent-tinted for a moment, focused).
- Rules list (`rule_view.ts`): a row is select · one mark (attention triangle › waiting clock › mandatory shield ›
  advisory dot) · a plain sentence over "where · name" · its numbers (≥ min, ≤ max, → target) · who · N people ·
  actions on hover. Topic heads carry a duty-hue square. A rule opens in its docked side panel (`.dock-panel.rule-sheet`):
  sections Who & when (sentence, names in bold), Numbers (range bar 0 … min … target … max / "no limit" and three
  cards, "—" when unset), lines, "In <draft>" (a bar per day, green met / red short, plus the short days in words), facts;
  actions in a sticky footer.
- Rule numbers, one style everywhere (approved mockups; `numbersEl` / `rangeParts` in `rule_view.ts`, `.rule-num`):
  plain readable text in the UI font, tabular numerals, weight 500 — no pill, no monospace. min – max → target reads
  "≥ 1", "≤ 5", "1 – 2", "2 – 5 → 4"; the strength is a small labelled badge after them ("Mandatory" accent, "Advisory ·
  high" outline; in the joined notation one badge when the numbers agree, one per number when they differ; in a table
  with one column per number each number carries its own badge; in plain text " · Mandatory"), never
  a "!" to decode; a number inherited from a broader line is muted with "↰" and its tooltip names
  that line. The Rules list and database, a rule's lines table, the line panel title, Needs
  attention, Which rule applies?, the rule sheet's cards and range bar and the planner's rule list all use it.
- A rule that counts can always be found and read to the end. While an older rule keeps the list on the first catalogue, one
  short row names the others ("3 more rules in force: …") and each opens its ordinary page, with the editor. The sheet of
  an earlier version (a draft holds one) leads to the same line in the rule in force. Who may not edit reads who can.
  Everyone with `rules.read` has the page; **Preview impact** is in its ⋯ menu and in the sheet, for the same roles.
- Rules as the rule catalogue (`rules_tree.ts`, `rule_catalogue.ts`), the default Rules page; the Rules list above shows
  only while a department has the catalogue switched off. A list, not a table: families › rules › lines. A rule row is
  select · switch · the catalogue name · its badges (strength, safety lock, "Off") over one count line,
  "N lines · who: … · where: …". A rule's strength summary and its opened lines follow the same visibility condition:
  lines that start later or have ended still show their known strength, while blank-strength lines matching no active
  person today stay silent on both the line and the rule summary. There is no per-line sentence and no column, so nothing is empty and nothing scrolls
  sideways at 1440 or 390. By default the catalogue hides rule types with no lines and lines that have ended; Filter
  shows them.
  Lines show when a rule is opened, grouped by where (lines with a different where all apply). In each group the broadest
  line is the anchor, and the more specific lines sit indented under it as its exceptions, most specific first
  (person › rank/programme/tag/skill › everyone, the order in which they win). An exception names what it replaces,
  "≤ 3 (instead of ≤ 5)", only when exactly one broader line is replaced. No anchor: flat, most specific first; a chosen
  line sort keeps its own flat order. Safety kinds (every line applies, the strictest binds) stay flat under
  "Always applies" with the lock, never "instead of". A line reads who › when › numbers, and the rule's page lists its
  lines the same way. View settings keeps one layout setting: Open all rules or Collapsed.
  Who and where are pills by kind — everyone grey,
  each rank its own rank tint (`rankColour`), groups violet, people blue, clinics teal, #tags their own colour (`.rp`, `tagRef`) — first N then "+N".
  Tri-state boxes roll up to select-all; one selection bar. A rule's page opens a line in the docked item panel (`dockPanel`) and
  outlines the line it edits. Needs attention: issues grouped by kind, each with a ★ recommended fix and Apply.
- Filters (`conditionBuilder` in `conditions.ts`, the one builder; the approved rule line panel and reach popover mockups):
  Notion-style rows `[Where | And/Or menu] [icon field menu] [part menu] [operator menu] [value picker] … [⋯]`. The joiner column is a fixed
  76px (64px inside a group; 56px on a narrow condition box, so "And"/"Or" stay whole); "Where" is plain text. Every chip is bordered, 30px and sized to its content (native
  selects through the shared picker, `field-sizing:content`); the field chip carries its type icon (calendar, people,
  pin, layers, tag…); a property with several dates names its part in its own chip ("Dates · Start / End",
  `ConditionField.parent`). Only the value gives way (its dates first, then its name with "…"); rows wrap only when the
  builder is narrower than 440px. The ⋯ in a fixed right column opens a small menu inside the builder (`rowMenu`:
  Duplicate, Turn into group, Remove; a group's: Duplicate, Remove group), as does the **+ Add filter rule** menu (Add filter
  rule / Add filter group); **Delete filter** clears every rule. Labels "Filter on", "Part",
  "Operator", "Joiner" stay visually hidden for assistive technology.
  - **Operators** come from the contract per field type (`CONDITION_OPERATORS`), in words ("Is within" with the hint "a
    moving range", kept because a saved filter that shifts with today would otherwise be mistaken for fixed dates), then a divider and **Is empty / Is not empty** on every type; choosing either replaces the value
    with plain muted "no value needed" (never a button).
  - **One value picker** for dates, numbers and text (`openValue`, on the shared `openPicker`): search on top, a
    **Relative** group first (the viewer's values from GET /api/conditions/catalogue — hidden, not disabled, where they
    mean nothing), then the exact value (the shared date field and its inline calendar, or what is typed). Typing in a
    date's search asks POST /api/conditions/parse-date and lists only the matches, the understood one first and
    highlighted (`.picker-row.best`, Enter picks); a value with an N ("Next N days…") fills the search with an example.
    Footer: "Last / Next N always include today." (kept: whether today counts changes which records match). Rule and audience conditions list only "Relative to the duty" and an
    exact date, the footer saying why. Choice fields keep `multiPick`, with the relative values (Me, My programme,
    Clinics I can work at) first; one stands alone in a row (`Choice.exclusive`).
  - **Relative values** show a clock, the name and today's dates muted ("This month 1–31 Oct"; the whole range and
    "moves with today" in the tooltip); a duty-relative one says "each duty's own day". Chips of relative choices are
    accent with a clock (`.rp.relative`) and carry the server's hint ("Clinics I can work at · 3 + sub-clinics",
    "People I approve · 12 people"). The browser never works out a relative value: every list, chip and saved-view
    menu asks POST /api/conditions/resolve-operands once per change (`resolveOperands`, cached per account and day)
    and filters with the server's dates and record ids; a list's own column offers the viewer's values when it gives its
    record ids (`Column.ids`, e.g. Requests' Person) and the contract names its field (`TABLE_CONDITION_DEFINITIONS`).
  - **Saved views** store each operand as chosen; the saved-view menu marks a view with relative values with a clock
    and today's range or "per viewer".
  - Phone: the picker is the bottom sheet (48px rows, Relative first, Clear / Done). Popovers and pickers slide in,
    120ms, never see-through; reduced motion turns it off. Keys: ↑ ↓ Enter in lists and menus, Esc closes only what is open, Backspace in an
    empty search takes back the last value chosen.
  The first row reads "Where"; later
  rows choose And / Or, one joiner per level — the second row's choice sets the level (as in Notion); choosing the
  other one on a later row splits the level there into groups (each keeps its joiner), so a tree never reads
  ambiguously; groups nest one level (inside a group any row's choice sets the group). A group is a subtle bordered box
  whose header is only "Group" and its count (its ⋯ removes it); only the top level adds groups. Operators follow the field:
  person fields with several values each (rank, skill, programme, rotation, cohort, tag, can work at) offer is any of
  / has all of / is not; a person, clinic, place or duty type offers is (one value) or is any of / is not. "Is not" is
  an ordinary operator (no exception section). Values are the shared multiple-choice field (`multiPick`) opening the
  shared picker. Two or more values get a second row of labelled segmented controls with words: "Match: Any of · All of" where one person can hold several values, and "Count:
  Together · Each" (`countSwitch`), followed by the choice in plain words ("any one of them · each clinic counted
  separately"). Count shows only where it changes the result: over more than one
  value (a #tag counts as many), never on "is not", never on Who for per-person families (workload, patterns, gaps).
  Field, operator and joiner are compact tokens (no native select chrome, a small caret). Read-only roles read the filters as facts
  ("Where Rank is any of [R1] [R2] · each rank counted separately"), never disabled pickers. With no tags yet, the Tag
  field says "No tags yet · Create tags". At desktop every row, group rows included, is one line; on phones rows wrap
  as [field][part][operator] then [value], never clipped. "Not …" pills in tables are muted, never struck through
  (strikethrough means an old value in the approval diff). The lines table marks a who or where counted per value with one small Each icon
  (`eachMark`); nothing marks the default.
- The rule line panel (approved mockup; 560px by default, resizable): title "who at where · numbers" with a lone green ✓ ("No duplicate or overlap" on hover)
  once checked clean; the family pill with an (i) (the rule's description); "This line says" in a tinted box; Who and
  Where headings carry the reach as links ("WHO · 15 people", "WHERE · 9 clinics": accent, dotted underline), also in
  the sentence. A link opens the reach popover (approved mockup; `rule_line_reach.ts`): title and period ("this week" with a rota,
  else "today"), search, people grouped by the filter row that matched them (sentence-case headings on one line, cut
  with "…", the whole filter in the tooltip; counts per group, first 5 then "+ N more"), each with initials, name, rank and a load bar "n/limit" (amber at the limit, red over, accent below; the
  number is always written); a person opens Which rule applies? for them; the footer says "1 over · 1 at the limit"
  and "Show on Schedule →". The clinics list shows each clinic with the Each icon where counted per clinic. The data is
  only the server's reach details; roles without them see the plain count. Numbers are one row (Minimum | Maximum |
  Target, or the rule's own numbers), each field with its strength in words beneath it ("Mandatory" solid,
  "Advisory · medium" outline, dashed "↰ …" from the broader line; kept in place but hidden while the field is empty); it opens the shared menu (Mandatory, Advisory · low …
  critical, Inherit where allowed; the current one ticked, the level in its tooltip and name) and an untouched level is
  kept as it is; a new number takes the strength of the line it overrides (the broader line with the same where), else advisory (medium) unless the rule allows only Mandatory.
  The duplicate check runs as soon as kind and where are chosen, before any number, and offers **Open the existing
  rule** or **Add an exception**. An overlap shows the two lines side by side with **Make it an exception**, **Change the
  existing rule** or **Keep both** (with a reason).
- Line relation (`.rc-relation`, the approved line relation mockups): one row inside "This line says" while a line is edited, proposed or
  approved, from the server's resolution (the same one the checks use): ✓ "Overrides line N for <who> · <its numbers>"
  or, warning-toned (`.rc-says.is-warn`, icon + words), "Does not override line N: <why>. Both apply, …" with its one
  fix as a button ("Make it Mandatory"). "line N" opens that line and tints its table row. Effect (`.rc-effect` rows
  in `.rc-lp-list`): one row per open draft whose dates overlap the line's dates (never other drafts), name and a toned
  badge "Clears N checks" / "Adds N checks" / "No change", or a spinner "Checking · m:ss" (elapsed, never an ETA); its
  (?) says which drafts are checked. Reach counts over the line's own dates when it has them. Pickers of clinics,
  places and duty types hide inactive ones behind a quiet "N inactive … not shown · Show". "Relax for <person>…" (a
  Must-fix person row's ⋯, never for safety kinds) opens the line panel prefilled from the binding line; by default it
  is a rota-scoped adjustment with a required justification, applied to the draft at once and reviewed with the rota; "Change the department rule…" is the secondary, propose → approve → activate path. An approver
  decides a proposed line in the same panel: says + relation, the proposer's reason, Effect, then Decline… and one
  "Approve and activate" that waits while the effect is checking, saying why in words just before it. + New line opens the new
  line in the panel (through the unsaved-changes guard) with no numbers yet, so nothing is typed into the line that was
  open; it is only a draft in the panel (never in the rule's check) until it has a number: Keep change says "Add a
  minimum, maximum or target" until then, and closing drops it without a question. "This line says" follows every edit before Keep change: effective numbers (inherited ones too), their
  strength, days, hours and dates. Settings a line sets for itself show in its panel ("Settings for this line", each
  with the rule's value, Edit… and "Use the rule's"); the rule's Settings say when they are only defaults. The reach
  popover names the rota and week it counts; a line whose numbers or settings changed shows a fresh preview, never the
  old limits. An excluded #tag reads "not #tag"; a who of groups or exclusions groups as "Combined filters". "No limit" ("No minimum", "No target") shows only where a number is set or inherited, and is the one wording for a number a line removes.
  A condition setting the contract limits offers only those fields (Companion cover's Who triggers cover: rank, role, tag); named trigger people show only where a rule keeps them, and Keep with conditions replaces them.
- Collections share one toolbar (`collectionToolbar` in `table_view.ts`), always in this
  order: Saved view (a dropdown named after the view shown: views, New view, Update, Duplicate,
  Rename, Delete, Reset to default; a status strip that filters one list becomes built-in views here — each with its
  count, the shown one's count and any warning, e.g. "⚠ 2 waiting for you", on the button; real section navigation
  stays tabs; a built-in view may also be a server scope with no column, read by the server and never a Filter row:
  Requests opens anyone who decides requests on **Waiting for you** (`requests/all?for_me=1`, counted as their queue;
  empty, "Nothing waiting for you" with Show all requests; a link such as `#requests?type=swap` opens the whole list)) → period/navigation where present (period, dates, source) → Search → Filter →
  Group (named "Group: Clinic") → Sort → View settings (an icon with a tooltip: layout, and on the
  Schedule range, properties, Person label, colour, layers and density, each setting on its own page)
  → secondary collection actions. On a phone (≤ 720 px) the toolbar keeps the exact same slot order matching visual and
  Tab reading order (WCAG 2.2 SC 2.4.3, with no CSS `order:` overrides): Saved view first (readable name, full row when
  needed), then period navigation (full width, never squeezed) and context controls where present, then Search alone at
  full width, then Filter, Group, Sort and View settings as 44 px named icon tools (an active tool shows its count or a
  dot), then secondary collection actions. Layout choices (including phone Schedule Agenda / Grid) live inside View
  settings, and primary Add actions sit outside the collection toolbar in the page header bar.
  A person keeps one default view per list for a desktop and one for a phone: Set as my default sets the one for
  the screen in use, and the menu marks it Desktop default or Phone default; the department default is the same on
  every screen.
  Same outline popovers; a control is accent (with a
  count) only when it differs from the collection's defaults — a default sort or grouping is
  neither highlighted nor announced as a change. A free-text search is never stored (a reload starts empty); when a
  search or filters other than the view's own hide rows, one strip above the rows says "Filtered: 2 of 91 shown" with
  **Show all** (the collection toolbar's own: each list reports what it drew with `collectionToolbar(…).shown`). Show
  all clears exactly the search and those filters. It stays when nothing is left, so it is the one way back; the empty
  state then only says what happened. Active filters live inside Filter, never in a chip row: the button
  reads "Filter: Unread, Leave" (cut with "…", full text in the tooltip) with a count, and its popover starts with
  "Active · 9 of 43 people", Clear all and × per filter. Lists, the Schedule and dashboards use it — never a
  second filter system on one screen.
- Search options (`search.ts`; labels from the generated `SEARCH_MODES`/`SEARCH_SCOPES`): the search box's own icon
  opens Match (Contains · Exact text), Search in (only where the list tells a record's own text from what it explicitly
  references) and Find a record (a person, programme, tag… picked by name; its id is searched, its name only shown). A
  narrowed option stays written beside the icon in the accent; a picked record is a token before the text with ×
  (search the text instead), and typing lets it go. Defaults send nothing, so a list's older plain search is unchanged.
- Filter, Sort and Properties are Notion's (`conditionFilter`, `sortList` in `table_view.ts`): Filter is the shared
  condition builder over the collection's own properties (+ Add filter rule on any property with its type's operators,
  And / Or, + Add filter group, ⋯ per row), never one dropdown per property; Sort is a list of keys (+ Add sort, each
  with its direction, ↑ ↓ to reorder, × to remove, Delete sort), one key where the server orders the pages; View
  settings › Shown properties shows, hides and moves each column. All are saved with the view (`filters` +
  `conditions`, `sort` + `then_sort`, `hidden`, `order`). On phones these popovers open as a bottom sheet.
- Timeline layout (`timeline.ts`; approved mockup):
  rows of dated bars behind the same toolbar (Saved view, period ‹ › and Today, Search, Filter, Group, Sort, View
  settings). Zoom sets what is shown: Week 13 weeks by week (the department's weekend days shaded), Month 6 months by week, Quarter 9 months by
  month, Year 12 months by month; Today has its own header row. Overlapping bars stack in lanes; a bar shows its name,
  its short name or only its mark as its width allows. Hues are duty-type hues only, never coral; red is only a conflict
  (dashed zone with an alert and words on the row's badge strip), "needs approval" amber with a clock, a waiting change a
  dashed amber ghost with a clock. Time away is a block in the same lane: leave a solid neutral block with a plane,
  academic and protected time an indigo block with a book (no hatch and no dashes: hatching means "not published yet"
  and dashes an open place). View settings hold Zoom, Layers (swatch, count, on/off; conflicts always shown), the name column's properties, row density and weekend shading, all saved with the view
  (`TableViewDefinition.timeline`). **Every timeline shows a visible key**: the
  shared `legend` (dom.ts, the Schedule's and the export's) below the timeline, filled from what is laid out
  (`Bar.keys`, `TimelineRow.keys`), so it lists only the marks this view and range draw, a swatch and a word each, and a
  bare short label (AB, CD, EF) as its code with its full name. One line with "+N" (see Status footer), on a
  phone too; no disclosure arrow; never hidden. People ›
  Timeline, Where is everyone, Programmes › Rotation board and the Planner's Who's available all show it. Hover cards only where a pointer hovers; a bar opens its docked panel
  (conflict card with one recommended fix ★, a waiting change with Approve/Decline, Change dates, Remove armed). Only
  rows near the viewport are drawn (150 people × a year). Phones: an agenda (a person's own: Now with progress, then by
  month; many people: away now, elsewhere now, starting in two weeks, with Show the timeline). Programmes › Rotation
  board is its first user; what blocks duties is in the page's help (?), not a banner.
  People › Timeline is the People list's Timeline layout (`timeline` in `dataTable`; `person_timeline.ts`): offered only
  when `GET /api/timeline` answers; the layers, their words and counts are the server's (`TimelineLayer.style_key` picks
  the drawing), rows, groups, Filter and Sort are the list's, and its shown properties are the name column's second line.
- **People › Where is everyone: one mark language**. One line per person; the server
  owns each stretch (outside the department › leave › academic › protected › away › worked in › home rotation).
  - Marks use the person pill's tokens (`--pill-h`, `--pill-r`, `--pill-fs`, `--pill-pad`), with **no dots and no
    icons**: each mark has its words, so the hue needs no dot here. **Worked in** (where the duties were, never a
    placement) is the area's tint. A **rotation** is its tint, framed in its hue. A **rotation elsewhere** is a
    neutral outline. **Leave** is neutral, **academic or protected** time is indigo, and **not in the department**
    (the server's `outside`: not started, left, a gap) is a faint cross-hatch with muted words.
  - **Diagonal hatching in a hue means only "not published yet"** (a draft or the usual plan), on worked-in stretches.
    A rotation or leave is a record and is never hatched.
  - **Joined**: the server merges stretches that read the same across rotas (`rotas` lists them). A stretch that
    continues the one before it with only published/draft changed joins it, with square edges and no seam, and the
    run says its words once. Different stretches meet at a 1 px surface seam, with no gaps.
  - **Short stretches** (too narrow for any word) fold into the stretch they touch, whose card lists them ("Also: …").
    View settings › Show › Short stretches (off in the built-in view) draws them thin, in Who's available's strip
    marks (`.ra-*`; one mapping, `awayOf`/`AWAY_KINDS` in `rota_availability.ts`, names them on both).
  - **The key is visible** (the shared legend below the timeline; see Timeline layout above), not only in View
    settings. Areas are listed first in the department's area order (name order), then the marks, then codes. View
    settings › Show keeps each switch's swatches; Not in the department is always shown.
  - **Area order**: a period's areas are chosen by share and always written in name order, so the same two areas
    read "AB · CD" every month (server, `project`); the key and the hues use the same order.
  - Rank headings span the row and are never cut. There are no initials discs (their hue said nothing).
  - Rows are one height whatever they hold. **Phone**: the same timeline, one person per row; the view's months swipe
    inside it (84 px a month) under the sticky names, opening near today. The page never scrolls sideways. A name is
    not a button on a phone.
  - Which areas a column names is a versioned department display setting: at least `area_share`% of its duties, at
    most `max_areas` (`WhereaboutsSettings`; defaults 25 and 2). It lives in Configuration › Page display › Where is
    everyone, with Undo and history.
- Layouts of the shared collection view (View settings › Layout): Table, Cards, Board (by a grouping) and Calendar,
  offered when a list supplies `calendar` (rows → one calendar per group; groups keep heading, count, box and collapse).
  Recurring sessions is the first: a week grid per clinic (time slots × days, each place with its usual assignees or
  "Assign in the draft", gaps as a faint + that creates a session for that day and time, ended / upcoming / off marked
  in words), its default view grouped by clinic. Its rows are series types: the series that share clinic, duty type,
  times and dates read and edit as one row.
- Separate dates (excluded dates, closed days): one list (`dateList` in `date_picker.ts`): removable chips, Add dates
  (the shared calendar; click toggles a day, Shift+click adds a range), Copy dates and Paste dates (any common format,
  ranges "1 Nov 2026 – 5 Nov 2026"; Ctrl+V on the list adds). Never a textarea of ISO dates.
- Named department dates (Holidays & dates off, `date_sets.ts`): the server resolves every
  date (Hijri included); the client never converts calendars. A set's Dates open docked beside its list (a year, one
  row per occurrence, "Adjusted" badge, Adjust this year / Back to the computed dates under the entry). Day headers
  (Week, Month, Day, the phone agenda) show each named date as a quiet outlined chip with its words (`dateMarks`);
  Year underlines the day and names it in its accessible name.
- A rule the server enforces on a field (a one-year limit) is checked beside that field as it is typed (`inlineCheck`
  in `dom.ts`), never only after Save; a failed impact check is not followed by a second, generic error.
- Selection: one bar for every list (`selectionBar` in `selection_bar.ts`): inverse, floating over the bottom of its
  list, centred on it and never wider, one row — count badge, "selected" over a breakdown, icon + label actions (one
  primary in solid accent), ⋯ More for the rest, the destructive action last in red with its own icon (a bin to remove,
  power to switch off), "Esc ×". Checkboxes over others are tri-state (`check_tree.ts`: ticked, empty or mixed) and
  roll up line → group → select-all. Bulk changes follow "Bulk changes" below.
- Bulk changes (`bulk.ts`, `bulk_change.ts`, `bulk_children.ts`): one pattern in every
  list — select → Change… → Preview → Apply → Results, one Undo.
  - **Selection menu**: a small menu button beside the select-all box (`.dt-check-menu`): Select all N matching, Paste names or
    codes…, Select by condition…, Invert selection, Select none. x ticks the focused row; Ctrl A ticks the rows shown,
    again all matching. A list's selection survives redraws and a trip into its child records.
  - **Select-all banner** (`.dt-select-banner`, accent-soft, `role=status`): "All 50 shown are selected. Select all
    168 matching" / "All 168 matching are selected. Clear selection" — never "select all 0".
  - **Filter = the condition builder** (`conditions.ts`, Where / And-Or / the + Add filter rule menu / ⋯, ~780px) under the
    "Active · N of M · Clear all" head; column-header filters add rows to it; saved views store the tree. Dated lists
    have one **As of** row at the top (shared date field, × back to today); the Filter label names it only when it is
    not today ("Filter: Active · as of 1 Nov 2026").
  - **Show their…** (bar action): a menu of the registry's child collections with counts; opens a route with a
    breadcrumb (`.bulk-crumb`, "‹ People / Clinic permissions") and a parent chip in the toolbar's scope slot
    (`.dt-parent`, "For 42 selected people", a menu: back, remove one).
  - **Universal Change form** (docked panel, 620px, stepper Change → Preview → Results): rows on the condition-row
    pattern — What to change (fields + actions from `BULK_COLLECTIONS`) → How (Set to / Clear / Move by days / Add /
    Remove) → the field's shared input → ×; "+ Add another change"; Reason
    (required for destructive changes). Change… is always the bar's primary; at most one or two shortcuts; ⋯; the
    destructive action last.
  - **Preview** (820px, Wider to full width) has filter tiles (`.bulk-tile`) for ready, no change needed,
    to resolve here and waiting for someone else. When a session change is unavailable, a separate Unavailable
    tile counts those rows. They show no fixes and group actions skip them. Each tile has text, an icon and a tone.
    The sum line counts every row once. If a refusal replaces the preview, focus the alert unless the user has
    moved elsewhere. Keep Close and any available Back action.
    The shared table groups rows by Problem. Columns show a Status badge, Record, What changes (before → after
    in mono `.ba`), Problem and Fix. For fixable rows, the group header offers the best fix as a split button
    (`.bulk-split`) and Skip all. A row has a Fix menu. Selected rows take one fix. Fixed rows have Undo
    fix. Footer: "Apply ready rows (N) → Results"; destructive: the armed same-button confirm ("Confirm end 88?"), except undoable withdrawals (`commandConfirmation` in `bulk.ts`, derived from `BULK_COLLECTIONS`), which require a reason and preview impact before a one-press Apply with Undo, matching single-record Withdraw.
    Stale: "Things changed since the preview" + Preview again. Applying >1 s: one indeterminate bar
    (`.bulk-progress`), the panel may close; a toast says when done.
  - **Results**: count filters Changed (ok) · Skipped (neutral) · Refused (err) · Waiting for approval (warn) · No
    change (neutral); before → after; Resolve N (kept rows, `.bulk-staged-note`), Undo the whole change, Audit entry.
    A clean change skips Results: the toast (shared `notify`) carries Undo.
  - **Light path**: no problems, ≤ `bulk_direct_max` rows, not destructive, not governed → applied at once with the
    toast + Undo. In the list, changed rows carry a "Changed" badge (`.dt-changed`), the toolbar offers
    "Show changed · N" and the footer, beside the count, keeps "Undo last change" + History until the next change.
  - **Now** values under a change row (`.now-values`): the spread of that field among the selected rows. Preview and
    Results group by problem / status by default and by person, clinic or tag through the Group control. Child lists
    page on the server (200, "Show N more"); "Select all N matching" there counts on the server ("Counting…").
  - **Staged rows**: held-back rows are kept (14 days) and the list shows "N rows of an earlier change kept to resolve
    · Resolve"; Resolve reopens Preview with just them.
  - Phone: operator bulk is desktop-only; Requests keeps Approve / Decline, and bulk Decline is a bottom sheet
    (`.bulk-sheet`) with the required reason, the schedule impact and the armed confirm.
- Bulk editor and Sheet (`sheet.ts`, `sheet_paste.ts`): System › Bulk editor and
  View settings › Layout › Sheet on registry lists — the same collection (toolbar, Filter with As of, saved views)
  drawn as a grid, never a second engine.
  - **Record type** (`dt-tool` in the toolbar's scope slot): a searchable menu of the registry's types the person may
    read, grouped People & permissions / Rota / Rules / Configuration; the current type shows its count (no request
    per type).
  - **Grid** (`.sheet-grid`, `role=grid`, roving tabindex, `aria-selected` true/false on every cell): editable cells on
    `--surface`, related (read-only) columns on `--subtle` with muted text; the cursor is a 2px accent inset ring, a
    range is `--accent-soft`; Enter/F2 edit, Esc cancels, arrows move, Shift, drag or Select range selects a range
    (touch pointers keep native scrolling), Ctrl C/V copy and paste (Copy in the cell bar for a range), Ctrl D or Fill
    down fills down; the fill handle is a 9px accent square at the cursor's corner.
  - **Cell bar** (`.cellbar`): "<record> · <field>", the value in mono (cut with an ellipsis, its words in the tip) and
    the field's shared input while editing.
  - **Staged and changed cells**: staged = `--warn-soft` with a top-right corner mark and the "was" value struck
    through, the whole row taking the `--warn-soft` tint; changed (after apply) = a top-left ok corner mark. Marks are shapes
    and words (sr-only), never colour alone.
  - **Stage bar** (`.stage-bar`, sticky at the bottom, warn tones): "N changes in M rows · not saved yet", Discard…
    (armed) and "Preview N changes", which opens the shared Preview (Back to sheet).
  - **Paste**: a blank cell leaves the saved value as it is, in the grid and in Paste from Excel; there "Blank cells clear
    the value" (off, shown only when a blank meets a saved value) clears on purpose and the summary counts it. A paste
    opens Preview (the bar says "Preview N changes") when it did something the grid does not show: a saved value replaced
    or cleared, a value on a row not drawn yet, or a line or column left out, which the bar and Preview count. Values
    pasted into empty, drawn cells keep "Save N changes". Ctrl V fills every row of the list as it is filtered and
    sorted, drawn or not; Ctrl A then Ctrl C copies them all and says how many ("240 rows copied"). Pasted lines that give
    one record different values are listed as "Same record" with both values, and none of them is staged.
  - **Add rows** (Paste from Excel, types that take new records: leave and availability, academic calendar entries): a
    Mode select (Change rows / Add rows; Add rows only on an empty type) makes each pasted line a new record; people
    are named by the server's name matcher, a required field no column gives takes one "for every row" value, and the
    lines always open the shared Preview (rows marked New) before one apply with one Undo.
    Leave takes a file as a second source, with a worksheet choice for workbooks. Map one leave per row or one person per
    row with dates across the columns. The day grid maps written codes to configured leave types and leaves gaps between
    ranges. The preview starts with findings, keeps matches behind Show matched, and leaves previously retracted rows
    unchecked unless the coordinator chooses Add again. The import only adds leave, and Results has one Undo.
  - **Read-only**: roles without an edit for the type see the grid with no cell editing, no Paste from Excel and no
    stage bar. At the 5,000-row window a warning note says "Showing the first 5,000 of N … filter to narrow". Phones
    show the "Best on a desktop" notice.
- Shared tables: a column header opens its menu (click, right-click, Enter; `table_menu.ts`): Sort A → Z / Z → A,
  Filter by, Group by, Wrap this column, Hide column, Move left / right; View settings has Wrap all columns. Columns do
  not wrap by default: pills show the first few and "+N", which opens the numbered list (`pillList`). Group by lists the
  collection's own groupable fields, marks the default and offers "Then by". All of it is saved with the view. The Rules database
  (`rules_tree.ts`, a tree) offers the same menu but no Group by — rules group by Family from the toolbar and lines stay
  under their rule: Rule / who and Reach sort the rules (Rule / who also sorts each rule's lines by who), the other
  columns sort each rule's lines; Filter by keeps the lines with those values and opens their rules; Rule / who is
  never hidden or moved.
- Anything that opens is tied to what opened it (`tether()` in dom.ts): popovers, menus, pickers and hover cards open
  against their trigger with a small arrow pointing at it (flipping above or beside when there is no room); the
  trigger keeps an accent ring and tint while open (`.is-open`, `aria-expanded=true`), a hover card rings its element
  (`.is-pointed`), and a side panel keeps the item it explains highlighted (`panelHighlight`, `.is-explained`).
- Dropdowns: one picker behaviour and look (the picker's caret, no native chrome) — every list has a search box (a key typed on the
  closed field starts it); a list longer than 7 also leads with recent picks; keyboard per WAI-ARIA APG; popovers open
  on the side with room and scroll inside when taller, never past the status footer, their head and foot staying in view
  (Reset, Save as view) and the wheel or a swipe never scrolling the page behind them; a phone sheet the same. Menus are `role=menu` with `menuitemradio` for single choices.
  A closed dropdown never cuts its label silently: too long for its width, it ends in "…" with the full choice as a
  tooltip. People lists: a single choice is one list A to Z by name with the rank on the row; a multiple choice keeps
  rank sections (a whole rank is chosen at once) in the department's rank order, No rank last.
- Grids (`role=grid`: Schedule Week, Month, People, Timeline, Counts through `roving()` in `planner_week.ts`; the Sheet
  its own): one Tab stop, a cell (the last focused, else today's first session, else the first cell), per the WAI-ARIA
  APG grid pattern. A column's resize grip (APG window splitter, `role=separator`, ← → resize) is no grid item: Tab
  reaches it from its focused heading, and focus stays on it while it resizes. A session item's name says duty, place,
  date and time.
- Multiple choice, one field (`multiPick` in `dom.ts`): a boxed field as tall as any
  dropdown showing the chosen values as chips coloured by kind (`.rp`: people blue, a rank its rank tint, groups violet, clinics,
  places and duty types teal, a #tag its own hue; `Choice.tone`), as many as fit its measured width, then a "+N" chip
  whose tooltip lists the rest, then the caret; never wrapping, clipped or overflowing, refitted when its width changes.
  A first chip that cannot show about 12 characters gives way to a count chip ("2 clinics", the names in its
  tooltip): never a stub. Click, Enter, Space or ↓ opens the shared picker (Search, Chosen · N first, Select all N shown, Clear). A hidden
  `<select multiple>` holds the value; the button's accessible name and tooltip are the whole list. Lists of up to 7
  options in forms stay inline checkboxes (`multi`), which show every option.
  In dense grids (rule lines) choice columns grow to their widest choice, capped at 320px.
- Dates: one picker (`date_picker.ts`), never the browser's. A field you can type in (1 Oct 2026, 01/10/2026,
  2026-10-01) that shows "Thu 1 Oct 2026", with a calendar button (WAI-ARIA APG date picker dialog). A pair of first
  and last days is one range field ("Dates": both days, → between, the day count) whose calendar shows two months,
  presets on the left (Rest of this month, Next week, Next 2 weeks, Next month, Next 3 months, Custom) and "Use 1 – 31
  Oct". Weeks start on the department's week start, the department's weekend days (Department details) are shaded, today is outlined, days outside min/max are
  struck through. Phone: one month in a full-width sheet. Values stay ISO for forms and the API.
  A date and time is the same date field with a 24-hour time beside it (`dateTimeInput`: type 0830 or 8:30, ↑/↓ step 5
  minutes, PageUp/PageDown an hour; a spinbutton); its value is local ISO yyyy-mm-ddTHH:MM. No browser date or time picker anywhere.
  People always see and pick the last day included ("Until (included)"); an end stored as the day after
  (`ends_on`, not included) is converted in one place, `lastDayIncluded()`.
- Tabs that redraw a page or load data (Schedule views, session editor) activate on
  Enter/Space (arrows move focus); cheap local radios follow the arrow keys.
- One Schedule page (`#schedule/<view>/<day>?edit=&mode=&compare=`) replaces Planner, Rota
  calendar, Team calendar and Published rota; old routes alias to it. One continuous timeline:
  published days around a draft are grey and read-only; the draft starts where the grey ends
  ("Draft starts" on its day in Month). Every day outside the draft's dates, published or not, in Week and Month is the
  one out-of-range grey (`--sub`, as a Month's days of another month), with its day names and dates in muted text (`--muted`,
  never opacity) and no coverage counts, keyed "Outside this rota";
  its published sessions are the grey read-only chips keyed "Published, read-only". A Month band's count of
  groups with nothing that week names its unit from the contract's dimensions ("3 services without sessions").
  Only one draft is editable at a time; nothing published is edited in place.
- One View picker: views (Year Month Week Day People Coverage List, keys Y M W D P C L),
  Layers (Published always on; one draft or No draft; Show drafts: Edit one / Side by side /
  Overlay; Leave and wishes; Rotations; My duties), Colour by, Names, Density (and on phones, Calendar layout: Agenda or
  Grid). Primary creation and rota actions live outside the collection toolbar in the top bar: Add session with a draft,
  New rota without, Auto-schedule, Submit for review… (a draft) or Publish… (an approved rota), Rota tools ⋯. A button
  names the step that happens. The sidebar logo is the link Home.
- **People × Days › Rotations** (Layers, on by default, saved with the view): a day with no duty and no leave names the person's rotation by its type's short name, muted and centred, with no chip or edge mark (a long name ends in …; tip and accessible name "Rotation · name"); protected time is an outlined, unfilled PT chip on any day, under that day's duties, or beside them with Same for every row (Row height below; tip and accessible name "Protected time · reason"). Both come from the person timeline as the server scopes it, are entries in the view's key and print as drawn.
- Dots (Year, Month): one per day. Fill = state (solid published, hollow draft, half = two
  rotas on the day); colour = health (green a checked draft without issues, amber open places, red rule
  broken or somebody on duty away, grey not checked or published); no dot = not planned. A published day's numbers
  are those of the check it was published with, and only who is away is known since: Year and Month say what is
  wrong with it, and never that nothing is. Colour by never recolours dots. Every dot has an
  accessible name; a month is a group of named day buttons with one tab stop.
- Week groups sessions into collapsible lanes (Group: service, duty type, location or duty time — a session's own
  start–end, never a named part of the day; Then by nests one more level); day headers show sessions and
  open places; hovering a session shows its people and rule checks. Day: lanes × hours,
  published bars solid, draft bars dashed; Overlay badges Changed / New.
- **Day**: a bar's first line is what and who, its second line when, so a short session still names its duty; words too
  long for a short bar run on into the free time after it in its lane, never over the next bar (`roomAfter`). Today's
  Day has the **Now** line down every lane, behind the bars, moving each minute and named in the key: whoever's bar it
  meets is on.
- **Coverage: the gaps are what stands out**. A covered cell is a tick and its count on the page ("✓ 2/2"), with no
  fill; a cell whose check is not current is the count alone ("Places filled, not checked"), never the tick. A gap is the
  only filled cell and leads with its words: "1 open", "Role gap", "Advisory gap", with a must fix's outline and mark;
  "Overfilled" is outlined. The full state ("Mandatory headcount gap") is the cell's name and tip (`coverageCell` in
  `planner_logic.ts`). Totals say their open places in words too. A duty's name takes the room the days leave, on two
  lines at most, its time and place under it. The key lists the states first, then the duties the rows already name.
- **Week says a session's coverage only where nothing else does**: Covered, an out-of-date check (the footer's **Needs a
  check** says it once for the rota) and a headcount gap beside its own "1 open" are for screen readers; a role or
  advisory gap is named as in Coverage (`GAP_WORDS`, the full state in its tip and read out) and a usual team member
  away stays in words. A session nobody is on has one issue marker, beside its open place.
- **People × Days**: a person is one line, name then code; a name that fills the column keeps its code and tags under
  it. A group's people and hours sit beside its name. Paper keeps two lines. A phone keeps them too (44 px targets).
- **List**: a long duty, place or service gives way (at most 26 characters or 15 % of the window, the whole in its tip) before the people on it leave
  the view; a column the reader has sized wins.
- Overlap choice (`overlapChoice` in `schedule.ts`), one component in New rota (under the
  dates, which stay editable), the footer overlap pill and Publish…: a radio group — Start
  after it (default) / Replace from a date (date + mini timeline) / Change the published rota
  — with unavailable options shown disabled with the server's reason; the primary button
  repeats the choice ("Create draft from 2 Nov").
- Submit for review… / Publish… is the one way to staff (one dialog, named after the step it takes): a summary (period, sessions, people notified, rule
  check, open places), then what changed since you started (overlaps, other drafts with
  Compare and an unticked "Discard … after publishing"), then Submit for review or Publish
  (press twice). Staff see the same page, with published duties only.
- **People, teams and issues**. Four rules:
  - **One person pill** (`personPill` in `person_pill.ts`) for every person on every surface: Week, Month, Day bar,
    List, session panel, agenda, Home, My duties, the person card and published views. It is sized by the pill tokens
    (`--pill-h` 24 px, `--pill-h-compact` 20 px in Month and Week › Density compact, `--pill-gap` 4 px,
    `--pill-pad` 4 px, `--pill-r` 5 px, `--pill-fs` 11.5 px, `--team-indent` 8 px; `app.css` `:root`), and no
    surface sets its own size. It carries the duty's soft tint, the view's Person label (`personLabel`) and the
    person's own issue marker at its end. The pill is the clean name: a rank shows only where the
    view's or the department's Person label adds it (its Rank part), never as an automatic prefix; a team's
    accessible name still says each trainee's rank. On paper a name is never cut: it wraps only between
    whole words, on as many lines as it needs, with no …, and a pill is never narrower than its longest word. A
    supervisor is weight 600, everyone else 400, with no SUP/TR badge. On screen, one line per person: the name ends in …, and the
    full name is in its tip and accessible name. A Week chip is the pill dressed on the chip's own button (menu, drag,
    hover card). Its ⋯ comes with the pointer or the focus and lies over the end of the item, in every layout: what comes
    on hover takes no room, so nothing moves away from the pointer.
  - **One team** (`teamView` in `team_view.ts`, one renderer). Pairs use one helper (`pairsOf`/`pairWords` in
    `dom.ts`) and one team order (`teamOrder`/`teamText` in `planner_teams.ts`). The supervisor's pill comes first, then the trainees'
    pills one indent in, then a quiet "+N more" pill after the view's "Trainees per team" (`team_rows`). View ›
    Properties › Supervision teams is **Tree | Box** (the contract's forms; the first, Tree, is the built-in default,
    so a department or person sets theirs through their default view, with no migration):
    - Tree joins the trainees with one straight neutral 1 px guide (`--control-line`, 3:1; not a coloured side bar).
    - Box draws a hairline outline.
    - Side by side (Day bar, List, My duties) the same pills sit on one line.
    - Only recorded pairs form a team, never inferred from rank or team lead. Staff see their own pairs only. View ›
      Supervision teams off draws the people without teams; one-line contexts say "Dr A (supervising B, C)".
  - **One issue marker** (`issueMarker` in `issue_marker.ts`; see Issue marker below).
  - **One colour**: the session's hue is the pills' soft tint plus a dot beside the session's label.
- **Issue marker**. Every entity with an issue shows the same marker: a person (inside their pill), a team (in
  the supervisor's slot, or heading the guide when no supervisor is on the session), a session, a clinic row header and
  a day header.
  - **Shape and colour**: must fix (the finding's `error`) is a red triangle; could improve (`warning`) is an amber
    circle (`notice`). Shape as well as colour, so colour is never the only signal (WCAG 1.4.1). Several issues on one
    entity: one icon with a count. Icons are ≥3:1 on every tint; the count is text in the tone's ink.
  - **Words**: only the contract's (`TEAM_PROBLEM_WORDS`, `FINDING_MESSAGES`, else the server's message). They are the
    marker's accessible name ("Dr A. Must fix: …; Could improve: …"), its hover/focus card and its popover. A click or
    tap pins the popover (the shared `popover`); Esc or a tap outside closes it.
  - **One issue list** (`issueList` in `issue_marker.ts`, guarded by
    `tests/test_issue_list_ssot.py`). Every list of issues uses it:
    - the marker's popover and hover card (day, row, cell, team, person);
    - the session panel's Needs attention, the session form's check and the published-changes check;
    - the footer's health lists, a run's issues and prechecks, the auto-schedule review and a save's new issues.

    An item with card fields (its session, detail or rule lines, the deciding reason, Why, its own actions, a leave pill,
    a proposal's "since") is drawn as a card: the same marker shape, never a colour-only dot. There is one `Issue` type and
    one `findingIssue`.
  - **One session-chip model** (`sessionChips` in `issue_marker.ts`): the Fix list's cause rows and the issue list's
    repeated sentences use the same chips, ✓ with who once fixed, "+N more", and the last two wrap together. No colour
    mark: a chip says its date or place in words; two or more sessions on one day carry their time ("Sun 11 · 08:00",
    `dayLabels`). An issue's identity is its code and words, never its severity: one finding that is
    both must fix and could improve is one item with the worse mark. The footer's Rota health, the published
    rota's could-improve list (no table) and the auto-schedule results' warnings and "Resolve these first" are this
    list too.
  - **One Needs-you row**: its words and count pill come from `needText` and `needCount` in `dom.ts`, on Home, the
    Fix list, drafts, groups, the run card's changes and published changes; its container is `needRow` (count or mark,
    words, then action, in that order by construction). A cause's evidence opens with a worded toggle, **Show
    evidence** / **Hide evidence** (no arrow), its state in `aria-expanded`.
  - **One rota health**: Must fix and Could improve in the footer are `fixPills` for a draft and the published rota
    alike. Could improve is the amber circle on both. Sessions short of people count as Must fix, never as a separate
    "need staff" pill. Absences on duty, extra cover and the score stay beside them.
    - **One item per sentence**: the same words appear once, with their sessions as chips (the Fix list's cause and
      chips model).
    - **Items go to their session**: an item on one session, and each chip, is a button. It shows its session, moving
      the schedule to that week or day when needed (as a `?shift=` link does), focused and highlighted (`markShift`).
    - **Nothing left out in silence**: a list cut short ends in **Show all N** (`issueList`, `allRows`), which opens the
      rest in place and puts the keyboard on its first row, or in **Open all** below. Never only "N more".
    - **Open all**: the list ends with **Open all in Fix list (N)** where the reader has a Fix list (a coordinator on a
      desktop draft). It opens the Fix list panel at exactly those causes ("Showing k of M · Show all").
    - **Other actions**: a must fix's old **Fix** button gives way to Open all; **Why** stays for could improve. Issues
      that are no rota finding (a team's) keep **Fix** to the session.
  - **Roll-ups**: a clinic row and a day header roll up their sessions' issues, each with where it is. A popover lists
    at most `ISSUE_LIST_LIMIT` (contract, 5) items, then "M more"; without a Fix list here, "Show all M in Fix list".
  - **A session's own marker** sits beside its "1 open" place when the issue is that open place, and at the cell's top
    right otherwise. Month shows it through its row and day roll-ups.
  - **Dense views draw the marker only**: no dashed problem outline on a pill or team, and no problem words in a Week
    or Month cell, a Day bar or an agenda item (a double booking there is the triangle too). Dashed means one thing:
    an open place ("1 open"). The words show only where there is room: the session panel, the person card and the Fix
    list (`issueLine`).
  - **A double booking** (a person on two sessions at once): the series form warns live, before saving, on every
    clashing occurrence; the Schedule marks both sessions; one action cancels this occurrence or the other, with Undo.
    The product never picks a winner.
  - **Always visible**: must-fix markers always show (an essential conflict stays visible; the marker is
    that signal and the explanation is its contextual help). View › Rule marks adds the could-improve markers.
  - **Target size**: a marker that is its own button is a 24 × 24 px target (WCAG 2.2 SC 2.5.8). One inside a pill is
    drawn only: the pill is the target and says the words, and a click on the mark opens its popover.
  - **Week cell rhythm**: only a cell's first line clears the selection box (and a session marker beside it); the
    lines below take the cell's full width.
  - **Disclosure rule for markers**: a marker is never a disclosure. It has no arrow or chevron, opens no inline
    region, and its popover is a dialog anchored to it (`aria-haspopup="dialog"`, `aria-expanded`). What it reveals
    is said in its accessible name, not by a glyph.
- Schedule View settings, one view model: every grid
  reads the same Properties (the contract's registry, the view's on/off and order) and the same Colour by
  (`colourRule`, each colour in the key). One item renderer (`schedule_item.ts`: `itemParts`, `itemNodes`) draws every
  session or person's duty in every layout (Week pills, Month pills, Day bars, People × Days, the Timeline's chips, the
  phone agenda; print copies them): what an item says is the view's Properties in order and form, the duty code
  (the duty type's configured short code) included, never hidden by a column's width; each kind of item starts from the
  contract's `VIEW_ITEM_SHOWN_BY_DEFAULT`. Staffing numbers is one switch per view (`PlannerViewSettings.staffing`),
  also in the export. People's Totals (`PlannerViewSettings.totals`) are kept as Properties are (order, show or hide, add from
  measures, times of day and duty types); a person quota over the view's days shows n / target with a 4px bar, over
  target in the warning colour with an alert ("Over target" in the key), and the CSV carries the same columns. The List's columns are saved with the view, and the export's key repeats on every page. A
  setting is offered only where it is drawn.
  People × Days Row height (`PlannerViewSettings.row_height`, saved with the view): Fit content (default) or Same
  for every row, where each cell is one line, its marks side by side and never stacked, and a day's further duties
  are one "+n" (keyed "More duties"; it lists the day's duties, each opening as its chip does, then the day's protected
  time, and carries a hidden duty's must-fix). A wide cell (64 px or more, as in a week) shows [chip] [+n] with a
  24 × 24 px "+n" 12 px from the chip, [chip] [PT] and [rotation] [PT]; with 2+ duties the "+n" carries the protected
  time (in its name, its list and a PT mark after the count). A narrow cell (under 64 px, as in a month, so a whole
  month fits one screen) and a phone make each day one button of at least 24 × 24 px: the chip, or the "+n" folding the
  first duty's code (cut with …) and the day's must-fix before the count. There, protected time beside a duty is that
  button's PT corner, said in its name, card and list, and beside a rotation it is the outlined PT alone, naming both.
  On a phone every such button is at least 44 × 44 px (`--target`) and the grid scrolls sideways. Print always fits
  content.
- Person names: one renderer (`person_label.ts`) and one parser (`nameWords` in
  `dom.ts`, under the department's title and family-name particle lists) name every person; no screen formats a name,
  strips a title or makes initials itself. A name in a chip, cell, row or list item shows the label (the Schedule: its
  view's; elsewhere the person's own choice, else the department's) with the full name as its tip and read out after
  it (`nameText`, `personLink`; WCAG 2.5.3). Headings, panels, hover cards, sentences, stored reasons, Audit/History,
  the person card heading and exports keep the full name.
  **Hover or keyboard focus on a name** shows one small card (`person_summary.ts`, its chips `person_chips.ts`): full name, then chips for rank,
  programme, rotation and tags (two rows, then "+N"), then today's duty and the nearest leave, each with its icon. An
  empty fact is left out. The chips come at once from the lists the reader holds; the rest is one read of the person
  card, asked only when the pointer rests on a name and kept until something changes. Programme, rotation and cohort
  each have their own icon and say their kind. It draws what the reader's lists and person card
  already show. A phone has no hover: a tap opens the person card. **One card per cell**: on a duty (a Schedule chip, a bar) the
  duty's own card wins, because the pointer asks about that duty; a Week name's card starts with the same chips.
  The whole pipeline lives in `person_label.ts`: the label, its parts, each person's unique code and current
  rank (`shortCode`, `labelFacts`), and the Schedule's `displayName`. A person is never named as a record: `labelOf` refuses a person's row
  (types.ts `PersonRow`), so names use `personName`/`nameText`/`fullNameOf`. Initials are drawn by the one `avatar()`
  (dom.ts). `tests/test_name_guard.py` keeps both. A name pill in a Week or Month cell too narrow for
  its label (beside a docked panel) shows the person's short form (initial and family name), then their
  code. The cell's own width decides (`@container pill` on `.wk-cell`), never the window's. The full name stays the
  pill's tip and accessible name. Print keeps whole names. Published read-only chips (`.sd-greychip`), proposed
  additions and published-change joiners are the same pill with a modifier class, never a hand-drawn name; published
  chips carry the person (data-person), so a person's highlight rings them too
  (`tests/test_web_ssot_guards.py`).
- Clashing labels (People × Days, the Timeline, print): when people shown in one view would carry the same label,
  only they widen its short part, first to given and family name, then to the full name where that still clashes
  (`distinctNames` in `person_label.ts`, one rule for the grids and print); everyone else keeps the view's label, and
  each row's tip keeps the full name.
- Tags (Configuration › Tags): one chip per tag everywhere (`tagRef` in `tags.ts`): "#Name" in the tag's palette hue
  with its member count; hover lists the members, click opens them with "Open tag". Pickers that choose people,
  clinics, places, duty types or programmes offer the tags labelling that kind under "Tags".
- No migration, storage or implementation notes on a working screen; fix a defect rather than present it as a caveat.
  Additional approved Rules remain discoverable from a counted context control with searchable rule details; migration
  stays inside that context and follows the normal approval flow.
- If an application module cannot load, the startup screen offers a focused Reload button. Recovery must work
  without importing application modules and must not change successful startup or service-worker registration.
- A Configuration check shows a compact status; an unchanged rota comparison is on demand. A new mandatory conflict and an
  incomplete or failed check stay beside the action they affect.
- Displayed dates stay whole. Ranges may wrap between dates, never between a date's day, month and year; narrow tables
  scroll within their own viewport, and pinned names must not cover other columns or their controls.
- A table heading keeps whole words. Free text columns give way first, then the table scrolls inside its box; a column
  narrowed by hand ends its heading in an ellipsis. The layout crawl reports a heading that breaks inside a word.

## Changes to a published rota (approved mockups)

- A coordinator changes a published session from its panel: each person has one ⋯ menu (Replace…, Swap with another
  duty…, Mark absent, Move to another session…); the footer has Add a person and Close the session… (reason, approval
  choice, same-button armed "Confirm close?"). Closing has that one name everywhere: panel, change list ("Close") and
  the approver's "Closes the session". Someone already away (approved leave or Can't make it) gets Replace first
  in the footer and no Mark absent; a staged change shows in the panel in words with its Undo, and a staged closing
  reads "This session is closed". There is no month-wide amendment form for these.
- Replace opens inside the session panel with "‹ Back to session" and no tabs: Reason (Sick · Leave · Other), search,
  the shared candidate list (the first candidate is the only primary; a clash or leave row never offers "Break rule and
  assign"), then Review: WAS / NOW, one line "Passes every check". Its help covers the changed sessions, duties that
  current availability, eligibility, required skills, supervision, team lead or cover rules now affect, published
  findings for affected people, and rules that span their duties. All other sessions keep their published checks. Then Approval (Urgent
  "N approvers notified now" only when an urgent route is configured, else Routine), and one primary named after the
  step ("Send for urgent approval").
- Every change goes into one hidden change list per publication: the top bar shows "N changes · not sent" (amber
  while waiting); it opens "Changes to <month>", a docked list with one row per change (kind chip, what, when and
  where, state badge, its one fix such as "Find someone", Undo). "Send N changes for approval" stays disabled while a
  Must fix remains, the footer saying why; an urgent change may go alone. On the grid the person leaving is struck
  through and the person joining has a dashed ring until it is published.
- When another change of the rota is published first, a waiting change goes on as what it changes (who goes, who comes),
  on the session as it is now: its row says "Session changed since", for the planner and for the approver. One that was sent is sent again, said once above the
  list. One that no longer applies, or was edited in its reopened draft, ends: a box above the list gives the reason, YOURS beside NOW and one press to take it
  away, the top bar shows "N ended", and its author gets one notice that names the duty and nobody.

## Print and export

- One *Print or export* dialog, a studio the size of the window: the sheets to choose from on the left, the page itself in the
  middle (white paper on `--sub`, one whole page in sight), the settings in labelled groups (Content, Page, Appearance,
  Include) under the Preset button on the right, and along the foot what to save it as, the summary ("2 pages · A4
  landscape · 49 sessions") and the action. On a phone the page stays pinned above its controls and the foot below them.
  Settings last for the session; closing never asks. A sheet for the wall is two clicks: a sheet, then Print or Save.
- Formats: Print / PDF, Image (PNG), Web page (HTML), Data (CSV) and Excel. The preview is what is saved.
- **What is off is nowhere in the file**: no text, tip, name for a screen reader, tab title, file name, ZIP or contents row, and
  no column of the CSV, which has the page's own fields. A name made of nothing that is on is "Schedule". For a CSV
  *Include* offers only what changes it: *Title* and *Period* name the file, *Status* is a layout's or a ZIP's; Excel has none. A view drawn as on
  screen (Year) goes into a file without its tips. One mark cannot be switched off: *Draft, not published* is on every page,
  picture and part of a draft, and in its file name (never a CSV row, so an import is not broken). Beside it, whatever is off,
  a draft without a check says **Not checked** and one changed since its check **Check out of date**, and neither prints places
  filled. Published paper waits for today's cover; where that read failed it says **Showing the check from publication**, as the screen
  does, and prints none either. The draft's own name goes with *Status*, so two plans of the same days are told apart. What a switch leaves out
  (closed sessions) is counted in the dialog, not in the file. With *Status* off nothing says published or closed, so closed
  sessions, which would read as open ones, are left out. With *Open places* off *Places filled* keeps its figure and counts
  none that is open. A trainee without a supervisor says **Needs supervisor** beside the name, in an open place's dashed box, on
  every sheet and in the CSV (`team_view.ts` `teamProblem`, the screen's marker in words); that place is not counted beside it
  again. A session whose places are filled but that lacks a team lead or a skill says so (`ROLE_GAP_WORDS`) wherever an open place is
  said, with **!TL** or **!** where only numbers fit, and its day has no tick. Someone the check lets fill no place (not eligible, a restriction) says **not counted** wherever places are counted, never
  why, and only from a finding this reader's screen marks too: **NC** at the name on a draft (keyed; in words in the CSV), a number
  beside the count on published paper, which may hang on a wall, and nobody's name. That number stands only where more people are
  named than it counts (one of two, never one of one), and sums add only those. The Schedule's own views
  keep the same rule (`publishedPaper`): what the check found stands at the session, never at a person. What scrolls on
  screen is drawn whole on paper and scaled to the page, and Coverage writes who is absent under its figure. A part of the dates lists who works in it and counts the rest, and a
  picture of one page of several says so at its top. A switch that changes nothing for the sheet and
  format chosen is not offered (`flagsOf`, `usefulFields`). A new switch gets a row in `tests/test_browser_export_switches.py`, which fails until it has one.
- **A filtered sheet says so**, whatever is off: one short line, "Filtered: Clinic A · 12 of 31 people", on every page and picture,
  and under the web page's title. Machines read a CSV, so its columns never change with a filter: the window says the line and the file's name ends in "filtered". It
  stands wherever a filter, a quick filter, the search, *Only my duties* or a hidden group leaves somebody or something out, and counts
  from the people missing, those without a duty too where the view gives them a row; from the sessions where nobody is
  missing (`export_filtered.ts`). *Active filters* only writes the filters out. A published sheet names no tag, leave, broken
  rule, person or word searched for: there the count alone stands.
  Hidden hours and weekdays count only what is then on no part of the file and shown by nothing on it: "2 sessions outside 07:00–19:00", or in a
  List and the CSV, which have no day headings, "3 sessions on Sat, Sun".
- **Every page stands alone.** A later page, and each part of a web page, has one slim line at its top: title and period on the
  left as far as they are on, what is left out, the draft mark at the right as large as on the first page; with nothing to say there is none. It
  stands in the top margin, 5 mm from the edge at the least, so a normal or wide margin loses no row.
- *Layout*, chosen by a small picture of each in its own hues, with a name and no description: **As on screen** (the default, and what a preset saved before layouts
  reads as), **Services by day**, **Daily rota** (days down, services across), **Calendar** (weeks down; it takes the whole
  month), **People by day**, **Coverage bars**, **Totals** and **List**. Everything a layout can change sits
  behind one step, *Customise*, drawn as the table's own shape (columns along the top, rows down the side, dragged or swapped): rows and columns (any Schedule dimension, time of day, or days, weeks, weekdays and
  months; two time axes only as a calendar) with a swap, duties or counts, group, sort, colour, the fields shown in order
  (the same order list as Properties), names, places filled, totals, closed sessions, compact cells and the title. A choice
  that no longer fits is settled at once, so every choice offered draws. Rank, programme, tag and places filled are offered
  only where this role's Schedule offers them. A built-in preset is a paper choice and keeps the layout; a saved preset
  holds its own.
- **The sheet is designed, not a printed screen.** A masthead says what it is and when, large, with the department, the
  sessions, people and places filled, and Published or Draft at the right, over one 2px rule; a day's date is larger than
  its name; hairlines, no boxes; a session is a tint of its own hue; the key and the page number share the foot. Rows and
  type grow to fill the page or shrink a little to save one, never below the readable size. *Fit on one A3 page* appears
  beside the summary when a layout runs to several pages; where even A3 is too small to read, the summary says so.
- **Said once.** Neighbouring days that say the same are one cell across them with "×3" (a weekend starts anew); every place
  filled is a tick, so only a short day has numbers; a time is in the key or the row's heading, not in each cell; the month is
  on the page's first day and the first of a month; a weekday sheet of one week dates its headings, not its cards; a colour
  its own card or heading names is not in the key again; a group of one is not counted. Whatever is grouped
  is counted, every mark is in the key and has its words for a screen reader, and the CSV keeps one full value per cell.
- *Compact cells* (on for Daily rota, Calendar and People by day, offered for every sheet of sessions) run each session on in one line by its
  short code; the key gives its name and, where *Time* is on, its time; where one code has several times, or there is no key,
  the cell says its own. While a large sheet is laid out the last one is dimmed and Save waits.
- One plain model (`export_layout.ts`) and one renderer (`export_render.ts`) feed the preview, print, PNG, HTML and CSV, from
  the sessions the Schedule already drew: an export never shows more than the screen. Every session in range is drawn, or
  counted in the dialog ("2 closed sessions not shown"); open places and sessions with no one on them have rows of their own.
- **Coverage bars**: one row per person, once, days across. Colour says the coverage chosen (duty type, service or location):
  on this sheet no two share a colour while one is free, each has two letters, and the key names both. Rows may group by rank,
  programme or tag, or by the coverage itself; not grouping is the default.
  - *Up to 8 days* the bars go by hour or by day, as chosen. By hour a bar runs from its true start to its true end by the clock, on a day the clocks change too, and one night
    is one bar across midnight; the last one ends on a day of its own.
  - *By day*, and always on a longer sheet, a bar fills its day, whatever its hours, and neighbouring days join ("×3") only where duty, service, location, time and
    marks are all the same, shown or not. A night is the dark shade of its coverage and runs half a day on
    into the next when that is free, whenever it ends; *Overnight* off, it is a day like the others. Duties on one day share the row's height. The key says "Bars show days, not hours";
    the web page's tip and a screen reader have the fields that are on, also those with no room in the bar.
  - A bar says what fits inside it, clear of its edges, whole or not at all: letters, "×3", then the chosen fields. What does
    not fit is taken out of the page (a bar too short for its letters has them beside it where that side is free), and each page's key explains only what is drawn on it, as it is drawn.
  - **One short form** of a service or place everywhere: the stored code, else from its name, finished by the server
    (`whereabouts.short_label`) and sent with the sessions. A sheet of bars writes it where every bar has room, inside or
    beside it; else, and always past 8 days, the whole sheet goes by two letters: a stored code of two, else two of the name.
    The key says only the form drawn and the name. The same code twice on a sheet is numbered.
  - One kind of code on a sheet: the coverage's letters on every bar, published and closed ones too (or the duty's code where a
    group's heading says the coverage). The duty's code is a field to switch on. Grey alone says published or closed.
  - *Places filled* is a band over the days, from the check alone: a quiet line where all are, a number where some are open,
    "+1" where there are more people than needed, "?" where the check does not say. Open places have the first row, dashed. No one assigned, closed and published read-only
    duties are neutral. Greyscale adds a pattern to each colour.
- A drawing that takes over 2 s says for how long over the preview, with Cancel: the choices stay, nothing can be saved, and
  *Draw again* draws it.
- Nothing is cut: words wrap or widen their column, a hyphenated name breaks at its hyphens, and only a run of more than 22
  letters gets places to break at. Two people whose labels read alike get their codes, and a short code two duties share is
  numbered (JTL-1, JTL-2). A page keeps footer room for its own key only. A layout wider than its paper at the
  department's readable size takes several parts of whole columns (days by week), never a smaller size; long ones take pages,
  so an image is always one page of paper. Rows are measured in batches, so the dialog answers at hundreds of people.
- **The HTML file** is one self-contained page (`htmlFile`): the table with its headers, the rules it uses (`usedCss`), light
  colours, no script, link, font file or request, and a policy of its own that refuses them; typed text is always escaped.
  On a laptop a week or a month's calendar fits the window; on a phone a table of words becomes a list per row; bars and
  counts scroll beside their names. As on screen, it is the
  table that says what the view shows (`layoutOfView`).
- **The CSV** of a layout holds the chosen rows, columns and fields (for bars *Time* is on by default, as the field list shows); bars and lists give one row per duty or session with ISO
  dates and times in columns of their own. The rota download (By day, By person, By service, Excel) holds at most
  `SCHEDULE_EXPORT_MAX_SHIFTS` sessions: past it the dialog says so before Save and offers the List layout, which has no limit.
- Several views (*What*, in the order picked) times several date ranges (*Range › Choose dates*) are sets: with two or
  more, the set list (view, dates, days shown of asked and why, images, progress) sits above the preview, its selected
  row the one previewed, and Save writes one ZIP (department · first – last day) of numbered files with
  `00 Contents.csv` first, accounting for every day asked; at most 24 sets.
- *Images for › Each group* (team readers, images only) adds groups to the sets: saved Schedule views and *Everyone
  else*, each a People image of the published schedule rebuilt from an allow-list (members' names, codes and duties; a
  trainee's supervisor line only where the People image draws it, never worked out by the group; a duty outside the
  group's filter dashed; leave as Away alone, never its type); a group with no one is skipped and named.
- A saved Schedule view keeps the settings last printed from it; Print from that view starts with them, before the
  session's settings and the personal and department presets.
- Paper is always light (`.export-sheet` redeclares the light tokens): title block (view, department · period,
  status; a draft in error red), hairline under it, footer 9 px muted (printed by/date left, page numbers right),
  optional signature line. Greyscale: each duty hue also gets a pattern so types stay apart without colour.
- Paper counts places as the screen does (`staffingTally`): "4/3 over", never capped at what is needed. On Week and Month
  a word breaks only where it cannot fit: a heading's in its column, a person's past 22 letters. No word prints over the next day.
- Supervisors on paper: People prints "↳ name" on its own line under a paired duty's code (Supervision teams is its
  switch); the name is the person label without its contact parts, never cut, and a long word widens its day. A row
  taller than a page continues as "(continued)" at whole sessions, teams or trainees, each day in its column, the
  supervisor's line repeated, never shrunk.
- On the Rules page, open *Print or export…* and choose *Current view* or a saved view under *What*. The pack uses
  that view’s rules in force for the selected day and source without changing the list behind the dialog.
  Both presets (Standard and Sign-off pack) group rules by question for Print / PDF or plain words as TXT.
  Each rule stays together with its strength, Safety, revision and lines. Definitions explain the terms used.
  Print and text show the same rule set fingerprint (the first 12 hex digits in groups of four). The optional
  Review block repeats it at the end. Reviewing the pack records nothing in the app. The fingerprint covers
  approved person exceptions in force on the day. The title and Review block count them when present. When any printed
  strength couldn’t be read because it depends on duty, role or period facts outside the pack, a note above the rules
  (`UNRESOLVED_PACK_NOTE` in `rule_view.ts`) states that honestly (never asking to reload) and reminds the reader that
  each duty is still checked at the strength that applies to it and to check those lines on a rota before signing. The browser's own
  print still prints the list opened to its lines.

## Constraints

CSP `style-src 'self'`: no inline style attributes; dynamic values use
`element.style.setProperty`. Preferences (theme, pinned sidebar) are per browser and
cleared at sign-out.

## Forms and people

- A person is edited in one place: their side panel (People's row button is **Open**; the panel's sections open the
  forms). Forms have no "Step by step / All on one page" toggle; they show all on one page with the steps as jump links.
- A form's problems show as a message under each field (`aria-invalid`, `aria-describedby`) and the first one gets focus,
  never only a red border or a passing browser bubble. Save also says the first problem politely ("2 fields to fix. …");
  a value left wrong (−5 minutes, "not-an-email") is said on leaving the field; an empty required field waits for Save.
  A schema refusal from the server shows the server's field messages, never "the highlighted fields" when none are.
- Required and optional fields are marked in words, the fewer kind only (`markFields`, `fieldCue` in dom.ts; WCAG
  3.3.2): when most fields are required, the optional ones say "(optional)"; otherwise the required ones say
  "(required)" (when every field is required or every field is optional, nothing is stamped on the labels). No asterisk. The words stay out of the field's name (W3C Understanding 2.5.3, text in parentheses): the
  required state is the field's own `required`, "(optional)" is its description. Switches, read-only fields and choice
  groups that always hold a value are neither. A label that already says "(optional)" by hand counts and stays.
- Names are isolated: a shown name or label sits in a `<bdi>` (`bidi` in dom.ts; each " · " part of a label
  in its own), and a name inside an on-screen sentence (a toast) is marked with `isolate` (FSI…PDI), which `el()` draws
  as a `<bdi>`, so an Arabic name never reorders the words, dots or numbers beside it. FSI/PDI never reach page text,
  search, sort, exports, the clipboard or the server; accessible names need none (read in logical order). Sources:
  [W3C i18n, Inline markup and bidirectional text](https://www.w3.org/International/articles/inline-bidi-markup/),
  [UAX #9 isolates](https://www.unicode.org/reports/tr9/#Explicit_Directional_Isolates),
  [MDN `<bdi>`](https://developer.mozilla.org/en-US/docs/Web/HTML/Reference/Elements/bdi).
