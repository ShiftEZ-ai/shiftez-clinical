import type {QuotaReport} from './quotas.js';
import type { TypeDefinition, SeriesDefinition, DateSetMarker, PublishedScheduleSummary, ScheduleSession, ReviewedRuleChanges } from './generated.js';
/** A named date on a day (date_set_markers of the schedule and calendar reads). */
export type {DateSetMarker};

// Catalogue rows have heterogeneous, schema-validated attributes. Privileged writes
// are validated again by the server, not trusted from this read-view adapter.
export interface Row { id: string; revision: number; name?: string; display_name?: string; [key: string]: any }
/** A person's row, branded by type only (nothing at run time): `labelOf` refuses it, so a person is named through
 *  person_label.ts (their label, or `fullNameOf` for the full name), never as a record (audit C19). */
declare const personRow: unique symbol;
export type PersonRow = Row & { readonly [personRow]: true };
/** Any row that is not a person's (what `labelOf` takes). */
export type NotPerson = { readonly [personRow]?: never };
export interface Catalogues { [kind: string]: Row[]; people: PersonRow[] }
export interface Me {
  identity_id: string; display_name: string; roles: string[]; person_id: string | null;
  /** Current active staff binding for personal swap consent, checked by the server. */
  staff_swap_access: boolean;
  organisation: Row & {name: string; timezone: string; week_start: number};
  can_edit_organisation_settings: boolean;
  /** The optional features that are on for this organisation (feature_flags.py): their rollout and its own choice. */
  features: string[];
  /** The organisation's setting, told to whoever may remove a leaver's personal details; null for everyone else. */
  clear_leaver_absence_notes?: boolean | null;
  department: Row & {name: string; offline_duties_ttl_hours?: number}; environment: string; deployment: string; production_qualified: boolean;
  /** The running server version, and release (version+commit: apps/api/version.py build()); the bundle's own is WEB_RELEASE. */
  version: string; release: string;
  /** The department's rule catalogue: 1 until its rules are converted to one rule per idea, then 2 (server-resolved). */
  catalogue_version: 1 | 2;
  /** Whether new supervision formats may be written in this release (reader-first stage sets false). */
  supervision_writes?: boolean;
  /** Whether ranked fair turns may be written in this release (reader-first stage sets false). */
  candidate_tier_writes?: boolean;
  /** Whether separate overtime limits for each line may be written in this release (reader-first stage sets false). */
  overtime_line_limit_writes?: boolean;
  /** Actions this person may currently decide for themselves (a self-approval permission covers them). */
  self_approval?: string[];
  /** In a training programme of this department: Programmes shows them My training. */
  trainee?: boolean;
  /** Set when this app manages the person's sign-in (they can change their password here). */
  account?: {username: string} | null;
  /** The department's duty types, light (id, created, explicit colour): their colours for roles without catalogues. */
  duty_types?: {id: string; created_at: string; colour: string}[];
}
export interface Finding {code: string; message: string; severity: string; shift_id?: string; person_id?: string; start?: string; end?: string; rule_id?: string; detail?: Record<string, unknown>;
  /** The rule's window reaches outside the rota (look-back/look-ahead); `reach` is set by plainFindings from the rota's start. */
  outside_rota?: boolean; window?: {start: string; end: string}; reach?: 'before' | 'after'}
export interface Evaluation {valid: boolean; error_count: number; warning_count: number; findings: Finding[]; coverage: Row[]; fingerprint?: string; quota_report?: QuotaReport}
export type PlannerSession = ScheduleSession & {context?: boolean; approvedLeaveFor?: string; leave_status_unknown?: boolean};
export interface WorkspaceData {/** For paper from a check that is out of date: what it counted is not said, what it found open is (schedule_facts.ts). */ old_check?:boolean;/** An edit's reply named newer scheduling inputs than this copy was read with: they are not drawn until it is read again (edit_delta.ts). */ inputs_behind?: boolean; /** Only the days in view (app.ts readWindow): never used for whole-rota work. */ partial?: boolean; /** The rota's compact health from a window or a newer check or edit. */ health?: {fresh?: boolean; summary?: Row}; workspace: Row; shifts: PlannerSession[]; current_fingerprint: string; current_input_revision: number; current_availability_revision: number; approvals: Row[]; review_items?: Row[]; wishes?: Row[]; review_progress: {route: {name:string;mode:string;route_id:string|null}|null;steps:Row[];pending_step:Row|null;complete:boolean;stale_inputs?:boolean;
    can_decide?:boolean;can_decide_as_self?:boolean;decision_delegations?:{id:string;expires_at:string}[];decision_reason?:string|null};
  /** Schedule: a draft drawn inside the published layer. Days outside the draft are read-only context; sessions with
   *  `context: true` are published ones (grey, read-only). `published`: the days [from, until) a publication is in force. */
  context?: boolean; published?: [string,string][];
  /** The server filtered the published participants for this viewer, so the list cannot be used to count staffing. */
  participantsFiltered?: boolean;
  /** The server's contributor test for the viewer (any edit, swap party or alias): approving is self-approval. */
  reviewer_involved?: boolean;
  /** For whoever can publish it: rules changed since its review, and rules in force that its check does not use. */
  rule_changes?: ReviewedRuleChanges | null;
  /** The swap this amendment carries out; its check's scope is `published_changes`. */
  swap_id?: string | null;
  /** The department's named dates in view, by day (date_sets.ts dateMarks): from the published window's read. */
  date_set_markers?: Record<string,DateSetMarker[]>}
export type DutyRevisions=Pick<WorkspaceData,'current_input_revision'|'current_availability_revision'>;
export interface PublicData extends DutyRevisions {summary?: PublishedScheduleSummary; publication: Row; snapshot: {workspace: Row; shifts: Row[]; timezone: string; people: Record<string, Row>; locations: Record<string, Row>; services: Record<string, Row>}; original_validation: unknown; /** Current absences on its issued duties (published_operational.py), apart from the issued check. */ operational?: Row}
