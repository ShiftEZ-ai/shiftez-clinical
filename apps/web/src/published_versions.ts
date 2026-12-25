import {formatDate,type Tone} from './dom.js';
import {lastIncludedDate} from './date_picker.js';

export interface PublishedVersionRow {
  id: string;
  name?: string | null;
  sequence: number;
  starts_on: string;
  ends_on: string;
  effective_until?: string | null;
  current?: boolean;
  /** Its rota is archived: still the rota's last version, but no longer what anybody reads on the schedule. */
  archived?: boolean;
  supersedes_id?: string | null;
}

export interface PublishedVersionsContext {
  /** Department today (YYYY-MM-DD), e.g. from departmentToday(). */
  today: string;
  /** Inclusive calendar days (YYYY-MM-DD) currently shown in Schedule, if any. */
  displayedDays?: readonly string[];
  /** Focal calendar day (YYYY-MM-DD) in Schedule, if any. */
  displayedDay?: string;
  /** Currently open historical publication ID, if viewing a superseded version. */
  activePublicationId?: string;
}

export type PublishedVersionMatch = 'displayed' | 'today' | 'upcoming' | 'past';

export interface OrderedPublishedVersion<T extends PublishedVersionRow = PublishedVersionRow> {
  publication: T;
  groupId: string;
  groupIndex: number;
  isGroupStart: boolean;
  rotaName: string;
  startsOn: string;
  endsOn: string;
  currentForRota: boolean;
  match: PublishedVersionMatch;
  badgeLabel: 'Current for this rota' | 'Superseded' | 'Archived';
  badgeTone: Extract<Tone, 'ok' | 'neutral'>;
  contextLabel: '' | 'In view' | 'Covers today' | 'Viewing now';
}

const MATCH_RANK: Record<PublishedVersionMatch, number> = {
  displayed: 0,
  today: 1,
  upcoming: 2,
  past: 3,
};

/** Published now: the rota's current version, and the rota not archived. */
const inForce = (p: Pick<PublishedVersionRow, 'current' | 'archived'>): boolean => Boolean(p.current) && !p.archived;

const dayOnly = (value: string | null | undefined): string => (value ? String(value).slice(0, 10) : '');

/** Effective half-open [starts_on, end) span for a publication (respecting partial replacement via effective_until). */
export function publicationSpan(p: Pick<PublishedVersionRow, 'starts_on' | 'ends_on' | 'effective_until'>): [string, string] {
  const start = dayOnly(p.starts_on);
  const rawEnd = dayOnly(p.ends_on);
  const until = dayOnly(p.effective_until);
  const end = until && until > start ? until : rawEnd;
  return [start, end];
}

/** Human-readable inclusive date span for a published version, e.g. "4 Oct 2026 – 13 Oct 2026". */
export function publishedVersionPeriod(p: Pick<PublishedVersionRow, 'starts_on' | 'ends_on' | 'effective_until'>, zone: string): string {
  const [start, end] = publicationSpan(p);
  const last = lastIncludedDate(end);
  return last <= start ? formatDate(start, zone) : `${formatDate(start, zone)} – ${formatDate(last, zone)}`;
}

const coversDay = (span: readonly [string, string], day: string): boolean => !!day && span[0] <= day && day < span[1];

function compareVersions<T extends PublishedVersionRow>(a: T, b: T): number {
  const currentDiff = (b.current ? 1 : 0) - (a.current ? 1 : 0);
  if (currentDiff) return currentDiff;
  const seqDiff = Number(b.sequence) - Number(a.sequence);
  if (seqDiff) return seqDiff;
  return String(a.id).localeCompare(String(b.id));
}

function lineageRootId<T extends PublishedVersionRow>(row: T, byId: ReadonlyMap<string, T>): string {
  let cur: T = row;
  const seen = new Set<string>([cur.id]);
  while (cur.supersedes_id) {
    const parent = byId.get(cur.supersedes_id);
    if (!parent || seen.has(parent.id)) {
      if (parent && seen.has(parent.id)) return [...seen].sort()[0];
      break;
    }
    seen.add(parent.id);
    cur = parent;
  }
  return cur.id;
}

/**
 * Group published versions by rota lineage and order them for Published versions:
 * displayed period > department today > closest upcoming > most recent past,
 * with each rota's current/newest version first and Current qualified to that rota.
 * Preserves caller input without mutating rows.
 */
export function orderPublishedVersions<T extends PublishedVersionRow>(
  rows: readonly T[],
  context: PublishedVersionsContext,
): OrderedPublishedVersion<T>[] {
  if (!rows.length) return [];

  const today = dayOnly(context.today);
  const rawDisplayed = (context.displayedDays || []).map(dayOnly).filter(Boolean);
  const focusDay = dayOnly(context.displayedDay) || (rawDisplayed.length === 1 ? rawDisplayed[0] : '');
  const displayedDays = rawDisplayed.length ? rawDisplayed : focusDay ? [focusDay] : [];
  const activeId = context.activePublicationId || '';

  const byId = new Map<string, T>();
  for (const row of rows) byId.set(row.id, row);

  const grouped = new Map<string, T[]>();
  for (const row of rows) {
    const key = lineageRootId(row, byId);
    const bucket = grouped.get(key);
    if (bucket) bucket.push(row);
    else grouped.set(key, [row]);
  }

  interface RankedGroup {
    groupId: string;
    versions: T[];
    head: T;
    span: [string, string];
    hasCurrent: boolean;
    match: PublishedVersionMatch;
    coversFocus: boolean;
    coversToday: boolean;
    overlapCount: number;
  }

  const groups: RankedGroup[] = [];
  for (const [groupId, members] of grouped) {
    const versions = [...members].sort(compareVersions);
    const head = versions[0];
    const span = publicationSpan(head);
    const overlapCount = displayedDays.reduce((n, d) => n + (coversDay(span, d) ? 1 : 0), 0);
    const coversFocus = coversDay(span, focusDay);
    const coversToday = coversDay(span, today);
    const match: PublishedVersionMatch =
      overlapCount > 0
        ? 'displayed'
        : coversToday
          ? 'today'
          : today && span[0] > today
            ? 'upcoming'
            : 'past';
    groups.push({
      groupId,
      versions,
      head,
      span,
      hasCurrent: inForce(head),
      match,
      coversFocus,
      coversToday,
      overlapCount,
    });
  }

  groups.sort((a, b) => {
    const tierDiff = MATCH_RANK[a.match] - MATCH_RANK[b.match];
    if (tierDiff) return tierDiff;
    const currentDiff = (b.hasCurrent ? 1 : 0) - (a.hasCurrent ? 1 : 0);
    if (currentDiff) return currentDiff;
    if (a.match === 'displayed') {
      const focusDiff = (b.coversFocus ? 1 : 0) - (a.coversFocus ? 1 : 0);
      if (focusDiff) return focusDiff;
      const todayDiff = (b.coversToday ? 1 : 0) - (a.coversToday ? 1 : 0);
      if (todayDiff) return todayDiff;
      const overlapDiff = b.overlapCount - a.overlapCount;
      if (overlapDiff) return overlapDiff;
      const startDiff = a.span[0].localeCompare(b.span[0]);
      if (startDiff) return startDiff;
    } else if (a.match === 'today') {
      const startDiff = a.span[0].localeCompare(b.span[0]);
      if (startDiff) return startDiff;
    } else if (a.match === 'upcoming') {
      const startDiff = a.span[0].localeCompare(b.span[0]);
      if (startDiff) return startDiff;
      const endDiff = a.span[1].localeCompare(b.span[1]);
      if (endDiff) return endDiff;
    } else {
      const endDiff = b.span[1].localeCompare(a.span[1]);
      if (endDiff) return endDiff;
      const startDiff = b.span[0].localeCompare(a.span[0]);
      if (startDiff) return startDiff;
    }
    const seqDiff = Number(b.head.sequence) - Number(a.head.sequence);
    if (seqDiff) return seqDiff;
    return String(a.head.id).localeCompare(String(b.head.id));
  });

  const ordered: OrderedPublishedVersion<T>[] = [];
  groups.forEach((group, groupIndex) => {
    const fallbackName = (group.head.name || '').trim() || 'Published rota';
    group.versions.forEach((p, idx) => {
      const [startsOn, endsOn] = publicationSpan(p);
      const currentForRota = inForce(p);
      const contextLabel: OrderedPublishedVersion<T>['contextLabel'] =
        activeId && p.id === activeId && !currentForRota
          ? 'Viewing now'
          : currentForRota && group.match === 'displayed'
            ? 'In view'
            : currentForRota && group.match === 'today'
              ? 'Covers today'
              : '';
      ordered.push({
        publication: p,
        groupId: group.groupId,
        groupIndex,
        isGroupStart: idx === 0,
        rotaName: (p.name || '').trim() || fallbackName,
        startsOn,
        endsOn,
        currentForRota,
        match: group.match,
        badgeLabel: currentForRota ? 'Current for this rota' : p.archived ? 'Archived' : 'Superseded',
        badgeTone: currentForRota ? 'ok' : 'neutral',
        contextLabel,
      });
    });
  });

  return ordered;
}

export interface InsightsPublicationContext {
  /** Department today (YYYY-MM-DD), e.g. from departmentToday(). */
  today: string;
  /** Shared Insights target month ('YYYY-MM'), e.g. from Fairness or focus rota. */
  month?: string;
  /** Whether the target month was explicitly chosen by the user in Insights. */
  explicitMonth?: boolean;
  /** Active Insights half-open period window [starts_on, ends_on), e.g. from Fairness. */
  period?: readonly [string, string] | null;
  /** Whether the Insights period window was explicitly chosen without picking a specific month. */
  explicitPeriod?: boolean;
}

const MONTH_KEY = /^\d{4}-\d{2}$/;

function monthDays(month: string): string[] {
  if (!MONTH_KEY.test(month)) return [];
  const y = Number(month.slice(0, 4)), m = Number(month.slice(5, 7));
  if (!Number.isInteger(y) || m < 1 || m > 12) return [];
  const total = new Date(Date.UTC(y, m, 0)).getUTCDate();
  const out: string[] = [];
  for (let d = 1; d <= total; d++) out.push(`${month}-${String(d).padStart(2, '0')}`);
  return out;
}

function overlapsPeriod(span: readonly [string, string], period: readonly [string, string]): boolean {
  const start = dayOnly(period[0]), end = dayOnly(period[1]);
  return !!start && !!end && span[0] < end && span[1] > start;
}

/**
 * Order published versions for Insights › Workload and › Exports so all three Insights tabs
 * (Fairness, Workload, Exports) align on the same current period instead of opening on a
 * future test rota returned first by /api/publications (highest sequence).
 *
 * Priority:
 * - Explicit Insights period (when chosen without a month): active publications overlapping
 *   that period first (covering today > closest upcoming > most recent past), then the rest.
 * - Otherwise: publications overlapping the shared Insights month (default: department today's
 *   month, preferring the version covering today) > covering today > publications overlapping
 *   the active Insights period (closest upcoming > most recent past) > closest upcoming > most
 *   recent past. Active (current) versions always rank ahead of superseded versions.
 * Preserves caller input without mutating rows.
 */
export function orderInsightsPublications<T extends PublishedVersionRow>(
  rows: readonly T[],
  context: InsightsPublicationContext,
): T[] {
  if (!rows.length) return [];
  const today = dayOnly(context.today);
  const period = context.period && context.period[0] && context.period[1] ? context.period : null;

  if (context.explicitPeriod && period && !context.explicitMonth) {
    const inside: T[] = [], outside: T[] = [];
    for (const row of rows) (overlapsPeriod(publicationSpan(row), period) ? inside : outside).push(row);
    return [
      ...orderPublishedVersions(inside, {today}).map(x => x.publication),
      ...orderPublishedVersions(outside, {today}).map(x => x.publication),
    ];
  }

  const month = context.month && MONTH_KEY.test(context.month) ? context.month : (today ? today.slice(0, 7) : '');
  const days = month ? monthDays(month) : [];
  const focusDay = today && (!month || today.slice(0, 7) === month) ? today : (days[0] || '');
  const ordered = orderPublishedVersions(rows, {today, displayedDays: days, displayedDay: focusDay || undefined});

  if (ordered[0] && (ordered[0].match === 'displayed' || ordered[0].match === 'today')) {
    return ordered.map(x => x.publication);
  }

  if (period) {
    const inside: T[] = [], outside: T[] = [];
    for (const row of rows) (overlapsPeriod(publicationSpan(row), period) ? inside : outside).push(row);
    if (inside.length) {
      return [
        ...orderPublishedVersions(inside, {today}).map(x => x.publication),
        ...orderPublishedVersions(outside, {today}).map(x => x.publication),
      ];
    }
  }

  return ordered.map(x => x.publication);
}

/** Pick the default published version for Insights › Workload and › Exports without mutating rows. */
export function defaultInsightsPublication<T extends PublishedVersionRow>(
  rows: readonly T[],
  context: InsightsPublicationContext,
): T | null {
  return orderInsightsPublications(rows, context)[0] ?? null;
}
