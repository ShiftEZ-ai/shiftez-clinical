from collections.abc import Mapping
from datetime import date, datetime
from copy import deepcopy
import json
import logging
import math
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, Response
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.inspection import inspect
from packages.contracts.schemas import (AutoscheduleAnimationSettings, GENERATION_STOP_REASONS, GenerationOptions,
                                        GenerationScope, JobInput,
                                        OFFLINE_DUTIES_TTL_HOURS_DEFAULT, OFFLINE_DUTIES_TTL_HOURS_LIMITS,
                                        PRINT_MIN_SCALE_DEFAULT, PRINT_MIN_SCALE_LIMITS,
                                        ProposalReconciliation, SCHEDULE_DETAIL_FIELDS, WishSettings)
from packages.domain.time import aware
from packages.domain.rota_summary import normalized_check, normalized_score
from packages.domain.serialization import PLAIN, json_default, json_value
from packages.domain.generation_scope import selected_session_ids
from packages.domain.generation_outcome import GENERATION_RUN_ERROR_RESULTS, coupled_witness, unvalidated_checkpoint
from packages.domain.input_manifest import digest


CHECK_SUMMARY = ('valid', 'error_count', 'warning_count', 'evaluated_at', 'fingerprint', 'engine_version', 'scope',
                 'stale_since', 'stale_shift_ids')
# What the page draws of a score (score.ts: the pill and "Why this score"). The rest, every lost point and rule weight,
# grows with the rota; it stays on the rota's own check.
SCORE_SUMMARY = ('score', 'uncapped_score', 'blocking_count', 'publishable', 'gate', 'components', 'why')
SCORE_SUMMARY_PEOPLE = 5  # "People most affected", as many as the page lists
JOB_SUMMARY_FIELDS = ('required_places', 'filled_places', 'open_places_count',
                      'open_extra_cover_places_count', 'open_extra_cover_session_count')
CATALOGUE_CONVERSION_DETAIL_FIELDS = ('plan', 'proof', 'manifest')
CANDIDATE_EVIDENCE_REF = 'candidate_evidence_ref'
CANDIDATE_EVIDENCE_VERSION = 1
GENERATION_RECOVERY_MARKER = '_checkpoint_recovery'
JOB_RESULT_VISIBILITY = '_result_visible'
JOB_GENERATION_CURRENCY = '_generation_currency'
JOB_INPUT_FIELDS = ('generation_engine', 'strict_weekly_rounds', 'generation_options', 'compiler_version', 'diagnostic_proposal', 'bindings',
                    'generation_scope', 'generation_scope_source', 'run_context', 'currency_hint', 'input_manifest',
                    'quota_policy_limit', 'planning_group_version_id', 'planning_group_id', 'lookahead', 'planning_context',
                    'proof_scope', 'completion', 'planning_population', 'generation_session_ids', 'generation_manifest', 'continuation',
                    'planner_command_kind', 'planner_source_fingerprint', 'planner_expected_revision', 'fill_options',
                    '_deferred_generation', 'sequence_bound')


def json_array_rows(db, value, name, *, strings=False):
    """Expand an array from stored JSON on either supported database."""
    from sqlalchemy import JSON, Text, case, column, func, literal

    if db.bind.dialect.name == 'sqlite':
        return func.json_each(value).table_valued(column('value', Text if strings else JSON)).alias(name)
    array = case((func.json_typeof(value) == 'array', value), else_=literal([], JSON))
    expand = func.json_array_elements_text if strings else func.json_array_elements
    return expand(array).table_valued(column('value', Text if strings else JSON)).render_derived(name=name)


def json_strings(value):
    """Exact strings in JSON-shaped evidence, including keys used as record IDs."""
    todo, found = [value], set()
    while todo:
        part = todo.pop()
        if isinstance(part, dict):
            todo.extend(part.keys())
            todo.extend(part.values())
        elif isinstance(part, (list, tuple)):
            todo.extend(part)
        elif isinstance(part, str):
            found.add(part)
    return found


def bulk_result_rows(result):
    """Recorded bulk replies can populate the two result aliases independently."""
    return (*(result.get('items') or ()), *(result.get('rows') or ()))


def projection_json_value(value):
    """Keep FastAPI's JSON representation while fast-pathing plain projected rows."""
    if type(value) is dict:
        encoded = {}
        for key, child in value.items():
            if isinstance(key, str) and key.startswith('_sa'):
                continue
            key = key if type(key) is str else jsonable_encoder(key)
            encoded[key] = child if type(child) in PLAIN else projection_json_value(child)
        return encoded
    if type(value) is list:
        return [child if type(child) in PLAIN else projection_json_value(child) for child in value]
    return jsonable_encoder(value)


def fast_json_response(value, *, headers=None):
    """Serialize already-projected dicts/lists directly without a full-tree copy."""
    try:
        body = json.dumps(value, default=json_default, ensure_ascii=False,
                          allow_nan=False, separators=(",", ":")).encode("utf-8")
    except TypeError:
        return JSONResponse(projection_json_value(value), headers=headers)
    return Response(content=body, media_type="application/json", headers=headers)


def generation_options_record(options):
    if not isinstance(options, Mapping):
        return None
    value = {k: v for k, v in options.items() if k != 'objective_order'}
    if type(value.get('search_seconds')) is int and value['search_seconds'] in (300, 600):
        value.setdefault('search_minutes', value.pop('search_seconds') // 60)
    if isinstance(value.get('scoring'), dict):
        value['scoring'] = {k: v for k, v in value['scoring'].items() if k != 'tolerance'}
    return value


def generation_defaults_record(options):
    value = generation_options_record(options)
    # Named presets steer individual runs; legacy department settings keep their saved weights.
    if value is not None and 'weight_preset' in value:
        value['weight_preset'] = 'department_defaults'
    return value


def score_summary(score):
    if not isinstance(score, dict):
        return score
    affected = sorted((row for row in (score.get('people') or {}).items() if row[1].get('issues')), key=lambda row: row[1]['score'])
    return {**{k: score[k] for k in SCORE_SUMMARY if k in score}, 'people': dict(affected[:SCORE_SUMMARY_PEOPLE])}


def compact_reply(result):
    """A command reply (and its stored receipt) carries the rota check once, as a summary: at department scale the
    full findings are about 0.5 MB and were sent twice per edit. The full check stays on the rota (GET the workspace)."""
    # An edit's delta replaces the findings and coverage the page holds; the score they lead to must come with them.
    scored = isinstance(result.get('delta'), dict)

    def summary(check):
        if not isinstance(check, dict):
            return check
        kept = {k: check[k] for k in CHECK_SUMMARY if k in check}
        return {**kept, 'score': score_summary(check['score'])} if scored and 'score' in check else kept
    workspace = result.get('workspace')
    if isinstance(workspace, dict) and 'validation' in workspace:
        workspace = {k: v for k, v in workspace.items() if k != 'validation'} if 'validation' in result else {
            **workspace, 'validation': summary(workspace['validation'])}
        result = {**result, 'workspace': workspace}
    if isinstance(result.get('validation'), dict) and 'findings' in result['validation']:
        result = {**result, 'validation': summary(result['validation'])}
    return result


_RECORD_EXCLUSIONS = {
    'publications': ('calendar_lineage',),
    'push_subscription_versions': ('endpoint_ciphertext', 'endpoint_digest', 'p256dh_ciphertext', 'auth_ciphertext'),
    'organisations': ('paused_at', 'paused_reason'),
    'jobs': ('resume_state', 'resume_checkpoint', 'read_metadata', 'result_summary', 'worker_id', 'supersedes'),
    'rotations': ('mentor_id',),
    'requests': ('private_undo_note',),
    'mailbox_connections': ('encrypted_refresh_token', 'encrypted_verifier', 'state_hash'),
    'mailbox_oauth_flows': ('encrypted_refresh_token', 'encrypted_verifier', 'state_hash'),
    'integration_credentials': ('token_ciphertext',),
    'auth_configuration': ('secret_ciphertext', 'previous'),
    'accounts': ('username_normalized', 'email_normalized'),
    'identities': ('subject_normalized',),
    'ai_provider_profiles': ('key_ciphertext',),
    'import_sources': ('content', 'extraction'),
    'feedback_reports': ('screenshot', 'screenshot_media_type'),
    # Draft configuration entries hold department values outside any catalogue's read scope; the item read is
    # the one scoped reader (issue 195).
    'workspaces': ('input_entries',),
}


_PUBLIC_SEARCH_CONTROL = ('minutes', 'stop', 'requeued_at', 'attempts_before_requeue')
_RECORD_PLAN = {}
_SHIFT_LINK_PLAN = {}


def _record_fields(mapper, exclude):
    if private := _RECORD_EXCLUSIONS.get(mapper.local_table.name):
        exclude = (*exclude, *private)
    return [field for field in mapper.column_attrs if field.key not in exclude]


def _record_plan(cls, exclude):
    key = (cls, exclude)
    plan = _RECORD_PLAN.get(key)
    if plan is None:
        from sqlalchemy import Boolean, Date, DateTime, Float, Integer, String, Text
        mapper = inspect(cls)
        table = mapper.local_table.name
        # Preserve mapper.column_attrs order so record() and SQL projections emit identical key order.
        specs = []
        for field in _record_fields(mapper, exclude):
            col_type = field.columns[0].type
            if isinstance(col_type, DateTime):
                kind = 1
            elif isinstance(col_type, Date):
                kind = 2
            elif isinstance(col_type, (String, Text, Integer, Float, Boolean)):
                kind = 0
            else:
                kind = 3
            specs.append((field.key, kind))
        plan = (table, tuple(specs))
        _RECORD_PLAN[key] = plan
    return plan


def record(row, exclude=(), *, replaced=()):
    """`replaced` fields keep their place as None, unread and unconverted; the caller sets each before use."""
    table, specs = _record_plan(type(row), exclude if type(exclude) is tuple else tuple(exclude))
    value = {}
    skip = set(replaced) if replaced else None
    for key, kind in specs:
        if skip is not None and key in skip:
            value[key] = None
            continue
        item = getattr(row, key)
        if kind == 0:
            value[key] = item
        elif kind == 1:
            if item is None:
                value[key] = None
            elif type(item) is datetime:
                value[key] = aware(item).isoformat()
            else:
                value[key] = json_value(item)
        elif kind == 2:
            value[key] = (None if item is None
                          else item.isoformat() if type(item) is date else json_value(item))
        else:
            value[key] = (item if type(item) in PLAIN else {} if item == {} else [] if item == []
                          else json_value(item))
    return _finish_record(table, value, row)


def offline_duties_ttl_hours(display):
    """An unset department uses the default. Invalid stored policy must never enable a copy."""
    ttl = display.get('offline_duties_ttl_hours', OFFLINE_DUTIES_TTL_HOURS_DEFAULT)
    limits = OFFLINE_DUTIES_TTL_HOURS_LIMITS
    return ttl if type(ttl) is int and limits['minimum'] <= ttl <= limits['maximum'] else 0


def _finish_record(table, value, row=None):
    if table == 'requests' and 'withdrawn_approval' in (value.get('details') or {}):
        value['details'] = {key: part for key, part in value['details'].items() if key != 'withdrawn_approval'}
    # Rows written while #4098 was live hold trace and timing keys that no reader uses. They stay out of every answer.
    if table == 'jobs' and isinstance(value.get('read_metadata'), dict):
        value['read_metadata'] = {key: part for key, part in value['read_metadata'].items()
                                  if key not in {'_trace', 'phase_timings', 'recovery_wait'}}
    if table == 'outbox' and isinstance(value.get('payload'), dict):
        value['payload'] = {key: part for key, part in value['payload'].items() if key != '_trace'}
    if table == 'jobs' and value.get('search_control') is not None:
        # The requeue marks let the planner time a continued run's new queue wait and count its restarts per phase.
        control = value['search_control']
        value['search_control'] = ({key: control[key] for key in _PUBLIC_SEARCH_CONTROL if key in control}
                                   if isinstance(control, Mapping) else None)
    if table == "rotations":
        # Bulk rows were detached and never loaded the attachment relationship.
        value['mentor_id'] = row.attachment_mentor_id if row is not None else None
    if table == 'publications' and 'validation' in value:
        value['validation'] = without_round_evidence(value['validation'])
    if table == 'workspaces' and 'validation' in value:
        value['validation'] = normalized_check(value['validation'])
    if table == 'workspaces':
        archived_by_name = None
        if row is not None:
            from sqlalchemy.orm import object_session
            if db := object_session(row):
                from .services.workspace_access import access_record
                value.update(access_record(db, row))
                if row.archived_by:
                    from .models import Identity
                    archived_by_name = db.scalar(select(Identity.display_name).where(Identity.id == row.archived_by))
        value['archived_by_name'] = archived_by_name
        # The durable pre-archive snapshot can contain review/check evidence;
        # expose only lifecycle metadata and keep the full state server-side.
        if isinstance(value.get('archive_state'), dict):
            value['archive_state'] = {key: value['archive_state'][key] for key in (
                'status', 'content_revision', 'visibility', 'purpose', 'worked', 'taken') if key in value['archive_state']}
    if table == 'departments' and 'generation_defaults' in value:
        value['generation_defaults'] = generation_defaults_record(value['generation_defaults'])
    if table == 'departments' and 'wish_settings' in value:
        value['wish_settings'] = WishSettings.model_validate(value['wish_settings'] or {}).model_dump(mode='json')
    if table == 'departments' and 'display_settings' in value:
        ds = value['display_settings'] or {}
        value['autoschedule_animation'] = AutoscheduleAnimationSettings.model_validate(
            ds.get('autoschedule_animation') or {}).model_dump(mode='json')
        raw_scale = ds.get('print_min_scale')
        value['print_min_scale'] = (
            float(raw_scale)
            if isinstance(raw_scale, (int, float)) and not isinstance(raw_scale, bool)
            and math.isfinite(float(raw_scale))
            and PRINT_MIN_SCALE_LIMITS['minimum'] <= float(raw_scale) <= PRINT_MIN_SCALE_LIMITS['maximum']
            else PRINT_MIN_SCALE_DEFAULT
        )
        value['offline_duties_ttl_hours'] = offline_duties_ttl_hours(ds)
    return value


def records_many(db, sources, *, exclude=None, order_by=None, execution_options=None):
    """Read heterogeneous records together, selecting only their public columns."""
    exclude = exclude or {}
    tables, columns = {}, {}
    for name, (cls, _) in sources.items():
        mapper = inspect(cls)
        tables[name] = mapper.local_table.name
        columns[name] = {field.key: field.columns[0] for field in _record_fields(mapper, exclude.get(name, ()))}
    result = {name: [] for name in sources}
    for name, value in _values_many(db, sources, order_by=order_by, projected_columns=columns,
                                    execution_options=execution_options):
        result[name].append(_finish_record(tables[name], value))
    return result


def shift_link_rows(db, ids, *, include_participants, execution_options=None):
    """Read clinics and public assignment records in one typed statement."""
    from sqlalchemy import Date, DateTime, any_, bindparam, null, union_all
    from sqlalchemy.dialects.postgresql import ARRAY
    from .models import Assignment, ShiftService

    if db.get_bind().dialect.name == 'postgresql':
        shift_ids = bindparam('shift_ids', ids, type_=ARRAY(ShiftService.shift_id.type))
        links = ShiftService.shift_id == any_(shift_ids)
        participant_links = Assignment.shift_id == any_(shift_ids)
    else:
        links = ShiftService.shift_id.in_(ids)
        participant_links = Assignment.shift_id.in_(ids)
    if not include_participants:
        query = select(ShiftService.shift_id, ShiftService.service_id).where(links)
        for shift_id, service_id in db.execute(query.execution_options(**(execution_options or {}))):
            yield shift_id, service_id, None
        return

    plan = _SHIFT_LINK_PLAN.get('assignment')
    if plan is None:
        fields = _record_fields(inspect(Assignment), ())
        keys = tuple(field.key for field in fields)
        dt_pairs = tuple((i, field.key) for i, field in enumerate(fields)
                         if isinstance(field.columns[0].type, DateTime))
        date_pairs = tuple((i, field.key) for i, field in enumerate(fields)
                           if isinstance(field.columns[0].type, Date)
                           and not isinstance(field.columns[0].type, DateTime))
        shift_index = keys.index('shift_id')
        assign_cols = tuple(getattr(Assignment, key) for key in keys)
        service_cols = tuple(ShiftService.shift_id if key == 'shift_id' else null() for key in keys)
        plan = (keys, dt_pairs, date_pairs, shift_index, assign_cols, service_cols)
        _SHIFT_LINK_PLAN['assignment'] = plan
    keys, dt_pairs, date_pairs, shift_index, assign_cols, service_cols = plan
    assignments = select(*assign_cols, null()).where(participant_links)
    # Keep the assignment columns first in the UNION so results use their SQLAlchemy types.
    services = select(*service_cols, ShiftService.service_id).where(links)
    rows = db.execute(union_all(assignments, services).execution_options(**(execution_options or {}))).all()
    for row in rows:
        shift_id, service_id = row[shift_index], row[-1]
        if service_id is not None:
            yield shift_id, service_id, None
            continue
        value = dict(zip(keys, row))
        for idx, key in dt_pairs:
            if (item := row[idx]) is not None:
                if type(item) is datetime:
                    value[key] = aware(item).isoformat()
                else:
                    value[key] = json_value(item)
        for idx, key in date_pairs:
            if (item := row[idx]) is not None:
                value[key] = item.isoformat() if type(item) is date else json_value(item)
        yield shift_id, None, value


def rows_many(db, sources, *, order_by=None):
    """Acquire independent typed rows in one statement, without attaching them to the session."""
    result = {name: [] for name in sources}
    for name, value in _values_many(db, sources, order_by=order_by):
        result[name].append(sources[name][0](**value))
    return result


def _values_many(db, sources, *, order_by=None, projected_columns=None, execution_options=None):
    import json
    from sqlalchemy import Boolean, Date, DateTime, JSON, Text, cast, func, literal, union_all
    from . import models as m

    sqlite = db.bind.dialect.name == 'sqlite'
    build = func.json_object if sqlite else func.json_build_object
    order_by = order_by or {}
    queries, converters = [], {}
    for name, (cls, where) in sources.items():
        # Core JSON UNIONs do not receive the Session's ORM loader criteria.
        if issubclass(cls, m.Withdrawable):
            where = where & cls.withdrawn.is_(False)
        elif cls is m.Mentorship:
            from .db import live_mentorship_clause
            where = where & live_mentorship_clause()
        mapper = inspect(cls)
        columns = ((column.key, column) for column in mapper.columns) if projected_columns is None else (
            projected_columns[name].items())
        fields, typed = [], []
        for key, column in columns:
            value = func.json(column) if sqlite and isinstance(column.type, JSON) else column
            fields.extend((literal(key), value))
            if isinstance(column.type, DateTime):
                typed.append((key, datetime.fromisoformat))
            elif isinstance(column.type, Date):
                typed.append((key, date.fromisoformat))
            elif isinstance(column.type, Boolean):
                typed.append((key, bool))
        converters[name] = typed
        # Rank before serialization: private ordering expressions need not be public record fields.
        position = func.row_number().over(order_by=order_by[name]) if name in order_by else literal(0)
        queries.append(select(literal(name).label('source'), cast(build(*fields), Text),
                              position.label('position')).select_from(mapper.persist_selectable).where(where))
    query = union_all(*queries)
    if order_by:
        query = query.order_by('source', 'position')
    if execution_options:
        query = query.execution_options(**execution_options)
    for name, encoded, _ in db.execute(query):
        value = json.loads(encoded)
        for key, convert in converters[name]:
            if (item := value[key]) is not None:
                item = convert(item)
                value[key] = json_default(item) if projected_columns is not None and isinstance(item, date) else item
        # A decoded row already owns its JSON containers.
        yield name, value


def candidate_evidence_count(reference):
    if (isinstance(reference, dict) and type(reference.get('version')) is int
            and reference['version'] == CANDIDATE_EVIDENCE_VERSION
            and type(reference.get('count')) is int and reference['count'] >= 0
            and isinstance(reference.get('digest'), str) and len(reference['digest']) == 64):
        return reference['count']
    return None


def valid_candidate_rows(rows, *, reuse=False):
    """Projection permits implicit duty IDs. Solver reuse needs both keys and the exclusions."""
    from .models import JobCandidateEvidence

    if not isinstance(rows, list):
        return False
    shift_limit = JobCandidateEvidence.__table__.c.shift_id.type.length
    for row in rows:
        if not isinstance(row, dict):
            return False
        shift = row.get('shift_id')
        if shift is not None and (not isinstance(shift, str) or len(shift) > shift_limit or '\0' in shift):
            return False
        if row.get('person_id') is not None and not isinstance(row['person_id'], str):
            return False
        if 'eligible_and_available' in row and type(row['eligible_and_available']) is not bool:
            return False
        exclusions = row.get('exclusions', [])
        if not isinstance(exclusions, list) or any(
                not isinstance(reason, dict) or not isinstance(reason.get('code'), str) for reason in exclusions):
            return False
        if reuse and (not shift or not row.get('person_id') or 'exclusions' not in row
                      or row.get('eligible_and_available') != (not exclusions)):
            return False
    return True


def valid_diagnostic(item):
    return (isinstance(item, dict) and (item.get('shift_id') is None or isinstance(item['shift_id'], str))
            and (item.get('code') is None or isinstance(item['code'], str))
            and ('candidates' not in item or valid_candidate_rows(item['candidates'])))


def valid_proposal_edits(result, *, complete=False):
    """Legacy projections can carry just change counts. Applying edits requires their identities."""
    if not isinstance(result, dict):
        return False
    for key, ids in (('additions', ('shift_id',)), ('removals', ('shift_id', 'assignment_id', 'person_id'))):
        rows = result.get(key, [])
        if not isinstance(rows, list):
            return False
        for row in rows:
            if not isinstance(row, dict) or any(not isinstance(row.get(field), str)
                                                for field in ids if complete or field in row):
                return False
            if key == 'additions' and (complete or 'participant' in row):
                participant = row.get('participant')
                if (not isinstance(participant, dict) or not isinstance(participant.get('person_id'), str)
                        or participant.get('id') is not None and not isinstance(participant['id'], str)):
                    return False
                if complete:
                    from packages.contracts.schemas import ParticipantInput
                    try:
                        ParticipantInput.model_validate({key: participant[key] for key in ParticipantInput.model_fields
                                                         if key in participant})
                    except ValueError:
                        return False
    return True


def valid_validation_evidence(validation):
    if validation.get('valid') is not None and type(validation['valid']) is not bool:
        return False
    findings = validation.get('findings', [])
    if not isinstance(findings, list) or any(not valid_finding(row) for row in findings):
        return False
    report = validation.get('quota_report')
    if report is None:
        return True
    if not isinstance(report, dict):
        return False
    # Recovery reads these as keyed measurements before publishing allocation quality.
    measurements = report.get('_allocation_quality_measurements', [])
    return isinstance(measurements, list) and all(
        isinstance(row, dict) and type(row.get('policy_revision')) is int
        and all(isinstance(row.get(key), str) for key in ('policy_id', 'line_id', 'metric'))
        and type(row.get('worst_deficit')) in (int, float) for row in measurements)


def valid_result_shape(result):
    """Check the containers traversed by projection, including older receipts without a status."""
    if not isinstance(result, dict):
        return False
    for key in ('status', 'solver_status', 'weighted_status', 'stop_reason'):
        if result.get(key) is not None and not isinstance(result[key], str):
            return False
    for key in ('validation', 'summary', 'conflict', 'completion', 'generation_outcome', 'search_stop', 'fix_list_context'):
        if result.get(key) is not None and not isinstance(result[key], dict):
            return False
    if not valid_proposal_edits(result):
        return False
    omitted = result.get('not_applied', [])
    if not isinstance(omitted, list) or any(not isinstance(row, dict) or not isinstance(row.get('input'), str)
                                            for row in omitted):
        return False
    if result.get('conflict') is not None and not valid_diagnostic(result['conflict']):
        return False
    if ('checkpointed' in result and type(result['checkpointed']) is not bool
            or any(result.get(key) is not None and type(result[key]) is not bool
                   for key in ('score_completed', 'diagnostic_proposal', 'resume_available'))):
        return False
    for key, field in (('completion', 'status'), ('search_stop', 'reason'), ('generation_outcome', 'status')):
        value = (result.get(key) or {}).get(field)
        if value is not None and not isinstance(value, str):
            return False
    outcome = result.get('generation_outcome')
    if outcome is not None and outcome.get('candidate') not in ('none', 'valid', 'with_gaps'):
        return False
    context = result.get('fix_list_context') or {}
    if 'focus_ids' in context and not job_ids(context['focus_ids']):
        return False
    validation, summary = result.get('validation') or {}, result.get('summary') or {}
    for part, fields in ((validation, ('score',)), (summary, ('score', 'score_saved', 'score_before'))):
        if any(part.get(key) is not None and not isinstance(part[key], dict) for key in fields):
            return False
    if not valid_validation_evidence(validation):
        return False
    if 'candidate_evidence' in result and not valid_candidate_rows(result['candidate_evidence']):
        return False
    if CANDIDATE_EVIDENCE_REF in result and candidate_evidence_count(result[CANDIDATE_EVIDENCE_REF]) is None:
        return False
    diagnostics = result.get('diagnostics', [])
    if not isinstance(diagnostics, list) or not all(map(valid_diagnostic, diagnostics)):
        return False
    checks = result.get('checks', {})
    return isinstance(checks, dict) and all(map(valid_result_shape, checks.values()))


def valid_finding(row):
    if not isinstance(row, dict):
        return False
    detail = row.get('detail') or {}
    return (isinstance(detail, dict) and (detail.get('transfer_id') is None or isinstance(detail['transfer_id'], str))
            and (row.get('code') is None or isinstance(row['code'], str)))


def public_job_reconciliation(receipt):
    if receipt is not None:
        try:
            ProposalReconciliation.model_validate(receipt)
        except ValidationError:
            # Validation errors include raw inputs, which can contain personal data.
            logging.getLogger(__name__).warning('invalid_job_reconciliation')
            return None
    return receipt


def result_with_public_reconciliation(result):
    if not isinstance(result, dict):
        return None
    if result and 'reconciliation' in result and public_job_reconciliation(result['reconciliation']) is None:
        return {key: value for key, value in result.items() if key != 'reconciliation'}
    return result


def public_generation_result(result, *, can_resume=None):
    if not valid_result_shape(result):
        return None
    if not unvalidated_checkpoint(result):
        if (result and (result.get('lookahead') == 'coupled' or result.get('proof_scope') == 'coupled_completion')
                and not coupled_witness(result)
                and result.get('status') in {'candidate_feasible', 'candidate_with_gaps', 'unknown_time_limit', 'needs_more_time'}):
            facts = ('algorithm_version', 'lookahead', 'proof_scope', 'completion', 'generation_scope',
                     'generation_scope_source', 'planning_group_version_id', 'planning_context', 'on_conflict',
                     'conflict', 'diagnostics', 'diagnostic_proposal', 'stop_reason', 'search_stop', 'search_elapsed_seconds',
                     'continuation', 'generation_manifest', 'resume_available')
            return {**{key: result[key] for key in facts if key in result}, 'status': 'needs_more_time',
                    'solver_status': 'UNKNOWN', 'score_completed': False}
        return result_with_public_reconciliation(result)
    # Older receipts can carry stop and strict proof independently of their private edits.
    stop = result.get('search_stop') or {}
    reason = stop.get('reason')
    conflict = result.get('conflict') or {}
    status = result.get('status')
    terminal_error = status in GENERATION_RUN_ERROR_RESULTS
    strict = (status == 'requirements_conflict' and conflict.get('strict_status') == 'INFEASIBLE'
              and conflict.get('implementation_error') is not True
              and (not result.get('input_fingerprint') or not conflict.get('input_fingerprint')
                   or conflict['input_fingerprint'] == result['input_fingerprint']))
    stopped = reason in GENERATION_STOP_REASONS and reason not in {'optimal', 'model_proven', 'conflict', 'cancelled'}
    if not (strict or terminal_error or stopped):
        return None
    resumable = (result.get('resume_available') if can_resume is None else can_resume) and not terminal_error
    value = {key: result[key] for key in ('algorithm_version', 'on_conflict') if result.get(key) is not None}
    value['status'] = status if strict or terminal_error else 'needs_more_time'
    if strict:
        value['conflict'] = {key: child for key, child in conflict.items() if key != 'candidates'}
    if resumable:
        value['resume_available'] = True
    if reason in GENERATION_STOP_REASONS:
        from .services.generation_resume import search_seconds
        seconds = search_seconds(stop.get('search_seconds'))
        value['search_stop'] = {'reason': reason, 'search_seconds': seconds,
                                'detail': conflict.get('message', '') if strict else ''}
        value['stop_reason'] = result.get('stop_reason') or reason
        value['search_elapsed_seconds'] = seconds
    return value


def clear_generation_recovery_marker(result):
    if not isinstance(result, dict) or GENERATION_RECOVERY_MARKER not in result:
        return result
    return {key: value for key, value in result.items() if key != GENERATION_RECOVERY_MARKER}


def _public_precheck_issues(issues, *, focus=None):
    """Strip precheck sample dicts to minimal reference IDs on read (including stored legacy rows)."""
    if not isinstance(issues, list):
        return issues
    from packages.contracts.schemas import AutoschedulePrecheckReference
    allowed = frozenset(AutoschedulePrecheckReference.model_fields)
    cleaned = []
    for issue in issues:
        if not isinstance(issue, dict):
            cleaned.append(issue)
            continue
        samples = issue.get('samples', [])
        if isinstance(samples, list):
            samples = [
                {k: sample[k] for k in allowed if k in sample}
                for sample in samples
                if isinstance(sample, dict)
                and (focus is None or not sample.get('shift_id') or sample['shift_id'] in focus)
            ]
        cleaned.append({**issue, 'samples': samples})
    return cleaned


def _public_quota_proof(item):
    # The retained proof needs the source identity for comparison. Diagnostic
    # readers get the bound and dates. Approval uses its own checked bindings.
    if item.get('code') != 'QUOTA_STRUCTURAL_SHORTFALL':
        return item
    private = {'quota_bound', 'count_bucket', 'line', 'slot'}
    if item.get('source_kind') == 'fact':
        private.update({'rule_id', 'line_id', 'policy_revision'})
    return {k: v for k, v in item.items() if k not in private}


RANKED_PAGE = 50


def bounded_ranked(report):
    """A ranked turn report as read or sent with a bounded first page."""
    if not isinstance(report, dict) or not isinstance(report.get('rows'), list):
        return report
    rows = report['rows']
    return {**report, 'rows': rows[:RANKED_PAGE], 'row_count': report.get('row_count', len(rows))}


def bounded_ranked_check(check):
    if isinstance(check, dict) and isinstance(check.get('ranked_turns'), dict):
        return {**check, 'ranked_turns': bounded_ranked(check['ranked_turns'])}
    return check



def job_result_summary(result):
    result = public_generation_result(result)
    if result is None:
        return None
    value = {k: v for k, v in result.items()
             if k not in {'candidate_evidence', CANDIDATE_EVIDENCE_REF, 'error', 'error_detail',
                          'checkpoint_assignments', GENERATION_RECOVERY_MARKER}}
    if (error_detail := job_error_detail(result)) is not None:
        value['error_detail'] = error_detail
    if result.get('status') in {'candidate_feasible', 'candidate_with_gaps', 'requirements_conflict',
                               'needs_more_time', 'unknown_time_limit'}:
        from packages.domain.generation_outcome import generation_outcome
        value['generation_outcome'] = generation_outcome(result)
    context = result.get('fix_list_context') or {}
    if 'focus_ids' in context:
        from packages.domain.rota_summary import submission_prerequisite
        value['submission_issue'] = submission_prerequisite(len(context['focus_ids']))
    if 'score' in value and (value.get('scope') or value.get('score_completed') is False):
        value['score'] = None
    if isinstance(value.get('effective_options'), dict):
        value['effective_options'] = generation_options_record(value['effective_options'])
    if isinstance(value.get('summary'), dict):
        value['summary'] = {k: normalized_score(v) if k in {'score_before', 'score_saved', 'score'} else v
                            for k, v in value['summary'].items()}
    if isinstance(value.get('reconciliation'), dict):
        value['reconciliation'] = {key: child[:100] if key in {'changed_facts', 'conflicting_placements'} else child
                                   for key, child in value['reconciliation'].items()}
    validation = value.get('validation')
    if isinstance(validation, dict) and 'score' in validation:
        value['validation'] = {**validation, 'score': None if validation.get('scope') else normalized_score(validation['score'])}
    if isinstance(value.get('validation'), dict):
        value['validation'] = bounded_ranked_check(value['validation'])
    if isinstance(value.get('reconciliation'), dict):
        value['reconciliation'] = bounded_ranked_check(value['reconciliation'])
    if (count := candidate_evidence_count(result.get(CANDIDATE_EVIDENCE_REF))) is not None:
        value['candidate_evidence_count'] = count
    elif 'candidate_evidence' in result:
        value['candidate_evidence_count'] = len(result['candidate_evidence'])
    if 'diagnostics' in result:
        value['diagnostics'] = [{**{k: v for k, v in _public_quota_proof(item).items() if k != 'candidates'},
                                 **({'candidate_count': len(item['candidates'])} if 'candidates' in item else {})}
                                for item in result['diagnostics']]
    if 'new_or_worse_findings' in result:
        value['new_or_worse_findings'] = [_public_quota_proof(item) for item in result['new_or_worse_findings']]
    if 'precheck_issues' in value:
        value['precheck_issues'] = _public_precheck_issues(value['precheck_issues'])
    if 'checks' in result:
        value['checks'] = {phase: job_result_summary(check) for phase, check in result['checks'].items()}
    return value


def scoped_generation_manifest(result, visible):
    """Keep generation provenance private while exposing only caller-visible totals.

    The worker and the immutable job snapshot retain the whole manifest. Public job
    responses must not copy department-wide totals into a planner's response when
    the caller can see only part of the baseline evidence. `visible` is baseline_manifest.visible_run_manifest; without
    it nothing was read, and the answer says neither totals nor a state.
    """
    if not isinstance(result, dict) or not isinstance(result.get('generation_manifest'), dict):
        return result
    manifest = deepcopy(result['generation_manifest'])
    baseline = manifest.get('baseline')
    generation = manifest.get('generation')
    state, manifest_summary = (visible['state'], visible['summary']) if visible else (None, None)
    if manifest_summary is not None:
        saved = baseline.get('manifest') if isinstance(baseline, dict) else None
        hashes = {saved.get('manifest_hash') if isinstance(saved, dict) else saved,
                  generation.get('baseline_manifest_hash') if isinstance(generation, dict) else None}
        if not hashes <= {None, manifest_summary['manifest_hash']}:
            state, manifest_summary = 'damaged', None
    if isinstance(baseline, dict):
        if manifest_summary is None:
            baseline.pop('manifest', None)
        else:
            baseline['manifest'] = deepcopy(manifest_summary)
        if state is not None:
            baseline['manifest_state'] = state
    if isinstance(generation, dict):
        if manifest_summary is None:
            for key in ('baseline_manifest_hash', 'baseline_dependency_count', 'baseline_dependency_counts'):
                generation.pop(key, None)
        else:
            from .baseline_manifest import generation_manifest_fields
            generation.update(generation_manifest_fields(manifest_summary))
    return {**result, 'generation_manifest': manifest}


def job_error_detail(result):
    """Read the public envelope already stored by the worker; do not re-filter it here."""
    if not isinstance(result, dict):
        return None
    detail = result.get('error_detail') or result.get('error')
    if not isinstance(detail, dict) or not isinstance(detail.get('details'), list):
        return None
    return deepcopy(detail)


def reconciliation_metadata(receipt):
    """Use the same compact projection for new receipts and previously saved history."""
    summary = {key: receipt[key] for key in ('id', 'status', 'changed_fact_count',
        'conflicting_placement_count', 'retention_optimal', 'prepared_fingerprint',
        'current_fingerprint', 'validation_current', 'solver_status', 'reconciliation_allowance_exhausted',
        'population_recorded', 'population_people', 'applied_content_revision', 'allocation_quality') if key in receipt}
    if 'validation' in receipt:
        validation = receipt['validation']
        summary['validation'] = {key: validation[key] for key in
                                 ('valid', 'error_count', 'warning_count', 'score', 'fingerprint') if key in validation}
    return summary


def job_result_metadata(result, *, include_error_detail=False):
    """History needs the outcome and counts, never the full proposal or its evidence."""
    result = public_generation_result(result)
    if result is None:
        return None
    value = {'status': result.get('status')}
    if include_error_detail and (error_detail := job_error_detail(result)) is not None:
        value['error_detail'] = error_detail
    for key in ('solver_status', 'search_stop', 'score_completed', 'search_elapsed_seconds', 'allocation_quality'):
        if key in result:
            value[key] = deepcopy(result[key])
    if 'solver_status' in result and 'score' in result:
        value['score'] = None if result.get('score_completed') is False else deepcopy(result['score'])
    if result.get('diagnostic_proposal'):
        from packages.domain.generation_outcome import generation_outcome
        value['generation_outcome'] = generation_outcome(result)
    elif result.get('generation_outcome') is not None:
        value['generation_outcome'] = deepcopy(result['generation_outcome'])
    elif result.get('status') in {'candidate_feasible', 'candidate_with_gaps', 'requirements_conflict',
                                 'needs_more_time', 'unknown_time_limit'}:
        from packages.domain.generation_outcome import generation_outcome
        value['generation_outcome'] = generation_outcome(result)
    if 'additions' in result or 'removals' in result:
        value['change_count'] = len(result.get('additions') or []) + len(result.get('removals') or [])
    elif 'change_count' in result:
        value['change_count'] = result['change_count']
    if result.get('reconciliation') is not None:
        receipt = result['reconciliation']
        value['reconciliation'] = reconciliation_metadata(receipt)
    # applied_content_revision: Recent runs offers Undo on an applied run that is not the latest job (a check after it).
    for key in ('algorithm_version', 'applied_content_revision', 'generation_scope', 'generation_scope_source',
                'planning_group_version_id', 'planning_context', 'lookahead', 'proof_scope', 'completion',
                'stop_reason', 'continuation', 'on_conflict'):
        if key in result:
            value[key] = deepcopy(result[key])
    if result.get('resume_available'):
        value['resume_available'] = True
    if 'diagnostic_proposal' in result:
        value['diagnostic_proposal'] = result['diagnostic_proposal']
    if result.get('applied') is not None:
        value['applied'] = result['applied']
    if result.get('generation_manifest') is not None:
        value['generation_manifest'] = deepcopy(result['generation_manifest'])
    for key, fields in (('validation', ('valid', 'error_count', 'warning_count')),
                        ('summary', JOB_SUMMARY_FIELDS)):
        part = {field: (result.get(key) or {}).get(field) for field in fields}
        if any(v is not None for v in part.values()):
            value[key] = part
    return value


def generation_currency_inputs(snapshot):
    if 'generation_scope' not in snapshot and 'generation_role_bindings' not in snapshot:
        return {}
    return {key: snapshot[key] for key in ('generation_scope', 'generation_scope_source', 'generation_role_bindings')
            if key in snapshot}


def unfrozen_generation_request(snapshot, result=None, *, require_frozen=False):
    # The queue writes its lease token into both fingerprint fields and the launch.
    # Request markers can be lost. Neither an engine nor a launch proves preparation.
    if snapshot.get('_deferred_generation') or 'generation_request' in snapshot:
        return True
    launched = any(isinstance(part, Mapping) and 'generation_manifest' in part for part in (snapshot, result))
    if not require_frozen and not launched and not ('generation_engine' in snapshot and 'generation_options' in snapshot):
        return False  # Jobs predating queue launches may have only the engine and column.
    manifest, context = snapshot.get('input_manifest'), snapshot.get('run_context')
    compiler = snapshot.get('compiler_version')
    token = manifest.get('token') if isinstance(manifest, Mapping) else None
    return not (isinstance(compiler, str) and compiler
                or isinstance(token, str) and token
                or isinstance(context, Mapping) and context.get('basis') == 'frozen_workspace_and_selected_duties'
                or isinstance(snapshot.get('shifts'), list) and job_ids(snapshot.get('focus_ids')))


def job_read_metadata(snapshot, result):
    # Always recorded (None when not recoverable), so a detail read never reloads the frozen input to find it again.
    from .services.generation_sequence import BINDING
    damaged = not isinstance(snapshot, Mapping)
    if damaged:
        snapshot = {'input_manifest': None}  # Damaged frozen input: project the invalid marker, never legacy.
    snapshot = {**snapshot, 'run_context': job_run_context(snapshot) if 'workspace' in snapshot else None}
    if snapshot.get(BINDING):
        snapshot['sequence_bound'] = True
    if 'input_manifest' in snapshot:
        saved = snapshot['input_manifest']
        # A present manifest of any other shape (null included) projects as an empty one, which the shared
        # toolchain check reads as damaged, so history never mistakes it for a legacy row without one.
        snapshot['input_manifest'] = {key: saved[key] for key in ('format', 'token', 'components', 'dirty_hint')
                                      if key in saved} if isinstance(saved, Mapping) else {}
        if snapshot['input_manifest']:
            snapshot.setdefault('currency_hint', snapshot['input_manifest'].get('dirty_hint'))
    result_value = job_result_metadata(result, include_error_detail=True)
    if snapshot.get('generation_manifest') is not None:
        result_value = {**(result_value or {}), 'generation_manifest': deepcopy(snapshot['generation_manifest'])}
    value = {'input_snapshot': {key: snapshot[key] for key in JOB_INPUT_FIELDS if key in snapshot
                                and (snapshot[key] is not None or key in ('generation_engine', 'run_context'))},
             'result': result_value}
    currency = generation_currency_inputs(snapshot)
    # Every generation request freezes its engine. Other jobs and engine-less legacy rows get no stamp.
    if snapshot.get('generation_engine') is not None or currency:
        value[JOB_GENERATION_CURRENCY] = digest(currency)
    if result is not None:
        value[JOB_RESULT_VISIBILITY] = not unvalidated_checkpoint(result)
    if snapshot.get('_generation_authority_pending'):
        value['_generation_authority_pending'] = True
    if damaged or unfrozen_generation_request(snapshot, result_value):
        # The request token is an internal lease value until the worker freezes the inputs.
        value['input_fingerprint'] = None
    elif snapshot.get('fingerprint') is not None:
        value['input_fingerprint'] = snapshot['fingerprint']
    return value


def retain_job_reconciliation(job, receipt, *, result=None, interim=False, applied_revision=None):
    """Store a new receipt with the result, or change only the application state."""
    from .errors import require_compatible_supervision
    require_compatible_supervision(receipt)
    metadata = job.read_metadata
    if metadata is None:
        metadata = job_read_metadata(job.input_snapshot, job.result)
        job.result_summary = refresh_job_result_projection(job)
    projected = {**(metadata.get('result') or {})}
    if receipt is not None:
        receipt_metadata = job_result_metadata({'reconciliation': receipt}).get('reconciliation')
        if receipt_metadata is None:
            projected.pop('reconciliation', None)
        else:
            projected['reconciliation'] = receipt_metadata
    if applied_revision is not None:
        projected['applied_content_revision'] = applied_revision
    job.read_metadata = {**metadata, 'result': projected}
    if result is not None:
        result = {**result, 'reconciliation': receipt}
        if interim:
            from sqlalchemy.orm.attributes import set_committed_value
            # In-session readers see this receipt without flushing the proposal before the final update.
            set_committed_value(job, 'result', result)
        else:
            job.result = result


def job_result_with_reconciliation(job, result):
    """Read current application state with the retained receipt and proposal."""
    metadata = getattr(job, '__dict__', {}).get('read_metadata')
    stored = metadata.get('result') if isinstance(metadata, Mapping) else None
    if result is None or not isinstance(stored, Mapping) or unvalidated_checkpoint(result):
        return result
    if 'applied_content_revision' in stored and result.get('applied_content_revision') != stored['applied_content_revision']:
        result = {**result, 'applied_content_revision': stored['applied_content_revision']}
    receipt, projected = result.get('reconciliation'), stored.get('reconciliation')
    if isinstance(receipt, dict) and isinstance(projected, dict) and projected.get('id') == receipt.get('id'):
        state = {key: projected[key] for key in ('status', 'applied_content_revision')
                 if key in projected and projected[key] != receipt.get(key)}
        if state:
            result = {**result, 'reconciliation': {**receipt, **state}}
    return result


def job_reconciliation_columns():
    """Read just the immutable receipt and the revision used by the application-state guard."""
    from . import models as m
    from sqlalchemy import func
    revision = m.Job.result['applied_content_revision']
    current_revision = func.coalesce(
        m.Job.read_metadata['result', 'applied_content_revision'].as_integer(),
        revision.as_integer())
    return m.Job.result['reconciliation'], revision, current_revision


def projected_input_fingerprint(metadata, load_column, *, require_frozen=False):
    """Only a retained legacy input with no fingerprint key can use the row value."""
    snapshot = metadata.get('input_snapshot')
    if not isinstance(snapshot, Mapping) or unfrozen_generation_request(
            snapshot, metadata.get('result'), require_frozen=require_frozen):
        return None
    if 'input_fingerprint' in metadata:
        value = metadata['input_fingerprint']
        return value if isinstance(value, str) else None
    if 'input_manifest' in snapshot and not snapshot['input_manifest']:
        return None
    return load_column() if snapshot and snapshot != {'run_context': None} else None


def effective_input_fingerprint(row, *, input_snapshot=..., projection=..., deferred=...):
    """Return the semantic fingerprint safe for a job read."""
    def loaded(name):
        state = getattr(row, '_sa_instance_state', None)
        if state is not None and name in state.unloaded:
            return None
        return getattr(row, name, None)

    if deferred is True:
        return None
    # Even both launch copies can be lost before preparation or on refusal.
    # Only consult already selected fields, since receipt batches have a narrower projection.
    fields = getattr(row, '__dict__', {})
    require_frozen = fields.get('kind') == 'generation' and fields.get('status') != 'succeeded'
    if projection is not ...:
        metadata = projection if isinstance(projection, dict) else {}
        return projected_input_fingerprint(metadata, lambda: loaded('input_fingerprint'), require_frozen=require_frozen)
    snapshot = loaded('input_snapshot') if input_snapshot is ... else input_snapshot
    if not isinstance(snapshot, Mapping) or unfrozen_generation_request(
            snapshot, fields.get('result'), require_frozen=require_frozen):
        return None
    metadata = loaded('read_metadata')
    if isinstance(metadata, dict) and 'input_fingerprint' in metadata:
        return metadata['input_fingerprint']
    if isinstance(snapshot, dict) and snapshot.get('fingerprint') is not None:
        return snapshot['fingerprint']
    return loaded('input_fingerprint')


def job_ids(value):
    return isinstance(value, (list, tuple)) and all(isinstance(item, str) for item in value)


def valid_run_selection(selected, focus, scope):
    if not job_ids(focus) or selected is not None and not job_ids(selected):
        return False
    if scope is not None:
        try:
            GenerationScope.model_validate(scope)
        except (ValidationError, TypeError, OverflowError):
            return False
    return True


def damaged_generation_context(snapshot, *, check_policies=False):
    """Missing context in a deferred request or an old row is different from malformed retained fields."""
    if not isinstance(snapshot, Mapping):
        return True
    if snapshot.get('_deferred_generation') is not True and unfrozen_generation_request(snapshot):
        return True
    from .services.generation_resume import valid_continuation
    from packages.domain.solver_resume import valid_preparation_inputs
    if (snapshot.get('generation_engine') == 'cp_sat' and not snapshot.get('_deferred_generation')
            and not valid_preparation_inputs(snapshot)):
        return True
    if 'workspace' in snapshot and not isinstance(snapshot['workspace'], Mapping):
        return True
    # Terminal retention reads quota limits even when the search stopped without a candidate.
    # Admission and continuation leave per-policy row damage to CP-SAT's structured rule checks.
    policies = snapshot.get('policies', [])
    if not isinstance(policies, list):
        return True
    if check_policies:
        for policy in policies:
            if not isinstance(policy, dict) or not isinstance(policy.get('status'), str):
                return True
            if policy['status'] != 'active' or not policy.get('active', True):
                continue
            definition = policy.get('definition')
            rule = definition.get('rule') if isinstance(definition, dict) else None
            if not isinstance(rule, dict):
                return True
            lines = rule.get('lines', [])
            if not isinstance(lines, list) or not all(isinstance(line, dict) for line in lines):
                return True
    if 'continuation' in snapshot and not valid_continuation(snapshot['continuation']):
        return True
    if 'baseline' in snapshot:
        baseline = snapshot['baseline']
        if not isinstance(baseline, Mapping) or not isinstance(baseline.get('id'), str) or not baseline['id']:
            return True
    # Check the same schema used for recovery and search controls before either
    # can consume persisted values. Legacy rows may omit either field.
    try:
        for key in ('generation_options', 'generation_defaults'):
            if key in snapshot:
                GenerationOptions.model_validate(snapshot[key])
        for key in ('generation_request', '_generation_request'):
            if key in snapshot:
                if JobInput.model_validate(snapshot[key]).kind != 'generation':
                    return True
    except (ValidationError, TypeError, OverflowError):
        return True
    if (not valid_run_selection(snapshot.get('generation_session_ids'), snapshot.get('focus_ids', []),
                                snapshot.get('generation_scope'))
            or 'shifts' in snapshot and not isinstance(snapshot['shifts'], list)):
        return True
    return all(key in snapshot for key in ('workspace', 'focus_ids', 'shifts')) and job_run_context(snapshot) is None


def job_run_context(snapshot):
    """A malformed duty header makes the optional context unknown, including during a refusal flush."""
    if not isinstance(snapshot, Mapping):
        return None
    workspace, rows = snapshot.get('workspace'), snapshot.get('shifts')
    ids = selected_session_ids(snapshot)
    if (not isinstance(workspace, Mapping) or not isinstance(rows, (list, tuple))
            or not job_ids(snapshot.get('focus_ids')) or not job_ids(ids)):
        return None
    selected = set(ids)
    shifts = []
    for row in rows:
        if not isinstance(row, Mapping) or not isinstance(row.get('id'), str):
            return None
        if row['id'] in selected:
            if not job_ids(row.get('service_ids')):
                return None
            shifts.append(row)
    if {s['id'] for s in shifts} != selected:
        return None
    try:
        start = date.fromisoformat(str(workspace.get('starts_on')))
        end = date.fromisoformat(str(workspace.get('ends_on')))
        if start >= end:
            return None
        intervals = [(aware(s['start']), aware(s['end'])) for s in shifts]
    except (KeyError, TypeError, AttributeError, ValueError, OverflowError):
        return None
    if any(a >= b for a, b in intervals):
        return None
    return {'scope_window': {'start': start.isoformat(), 'end': end.isoformat()},
            'selection_window': {'start': min(a for a, _ in intervals).isoformat(),
                                 'end': max(b for _, b in intervals).isoformat()} if intervals else None,
            'service_ids': sorted({sid for s in shifts for sid in s['service_ids']}),
            'basis': 'frozen_workspace_and_selected_duties'}


def schedule_projection(data):
    session, participant = SCHEDULE_DETAIL_FIELDS['session'], SCHEDULE_DETAIL_FIELDS['participant']
    shifts = [{**{key: value for key, value in row.items() if key not in session},
               'participants': [{key: value for key, value in p.items() if key not in participant}
                                for p in row['participants']]} for row in data['shifts']]
    workspace = data['workspace']
    if isinstance(workspace.get('validation'), dict):
        workspace = {**workspace, 'validation': schedule_check(workspace['validation'])}
    return {**data, 'workspace': workspace, 'shifts': shifts}


def without_round_evidence(check):
    # Never pass a retained or cached named allocation through a general read.
    if not isinstance(check, dict):
        return check
    value = {key: item for key, item in check.items()
             if key not in ('weekly_rounds', 'rejected_rounds', '_rounds_pending', 'ranked_turns', 'rejected_turns',
                            '_ranked_pending')}
    for key in ('validation', 'original_validation', 'reconciliation'):
        if key in value:
            value[key] = without_round_evidence(value[key])
    if isinstance(value.get('checks'), dict):
        value['checks'] = {phase: without_round_evidence(item) for phase, item in value['checks'].items()}
    return value


def schedule_check(validation):
    check = {k: v for k, v in validation.items() if k not in SCHEDULE_DETAIL_FIELDS['check']}
    if isinstance(check.get('coverage'), list):
        check['coverage'] = [{k: v for k, v in row.items() if k not in SCHEDULE_DETAIL_FIELDS['coverage']}
                             for row in check['coverage']]
    return check


def job_detail_result(kind, result):
    value = job_result_summary(result)
    def visible_check(check):
        from packages.contracts.schemas import JOB_PRIVATE_CHECK_FIELDS
        # Reuse inputs belong to the retained job, not its findings/coverage UI.
        return {key: part for key, part in check.items() if key not in JOB_PRIVATE_CHECK_FIELDS}
    if value is not None:
        if kind == 'validation':
            value = without_round_evidence(visible_check(value))
        if isinstance(value.get('validation'), dict):
            value['validation'] = visible_check(value['validation'])
            if kind != 'generation':
                value['validation'] = without_round_evidence(value['validation'])
        if isinstance(value.get('checks'), dict):
            value['checks'] = {phase: job_detail_result('validation', check) for phase, check in value['checks'].items()}
    if kind == 'feasibility' and value is not None and 'checks' in value:
        # Rule review uses diagnostics and validation; score detail and duplicate findings stay available on demand.
        value['checks'] = {phase: {key: part for key, part in check.items() if key not in {'summary', 'findings'}}
                           for phase, check in value['checks'].items()}
    return value


def refresh_job_result_projection(job):
    result = job.result
    retained = (job.result_summary.get('evidence') if isinstance(result, dict) and CANDIDATE_EVIDENCE_REF in result
                and isinstance(job.result_summary, dict) else None)
    return job_result_projection(job.kind, result, retained_evidence=retained)


# Result keys written after a run completes: application state, its receipts and resume bookkeeping. Everything else is
# the immutable reviewed result (changes, links, validation, status, proofs, history, evidence and diagnostics).
PROPOSAL_RECEIPT_KEYS = frozenset({'reconciliation', 'applied', 'applied_content_revision', 'resume_available',
                                   GENERATION_RECOVERY_MARKER, 'generation_manifest'})
PROPOSAL_DIGEST = 'proposal_digest'
PROPOSAL_DIGEST_VERSION = 2
PROPOSAL_KINDS = ('generation', 'feasibility')


def proposal_content_digest(result):
    """The versioned digest of a stored run result as reviewed, never of a later receipt.

    Candidate rows stored outside the result are bound by their reference's own digest, so the projection written
    with the rows in hand and Apply reading only the stored result digest the same content.
    """
    if not isinstance(result, dict):
        return None
    external = CANDIDATE_EVIDENCE_REF in result
    content = {key: value for key, value in result.items()
               if key not in PROPOSAL_RECEIPT_KEYS and not (external and key == 'candidate_evidence')}
    return {'version': PROPOSAL_DIGEST_VERSION, 'digest': digest(content)}


def job_result_projection(kind, result, *, retained_evidence=None):
    source = result
    result = public_generation_result(result) if kind == 'generation' else result
    if kind != 'generation' and not valid_result_shape(result):
        return None
    if result is None:
        return None

    def counts(rows, fallback=None):
        def empty():
            return {'total': 0, 'eligible': 0, 'reasons': {}}
        value = {'all': empty(), 'shifts': {}, 'shift_id': fallback}
        for row in rows:
            exclusions = row.get('exclusions') or []
            codes = {reason.get('code') for reason in exclusions}
            targets = [value['all']]
            shift = row.get('shift_id', fallback)
            if shift is not None:
                targets.append(value['shifts'].setdefault(shift, empty()))
            for target in targets:
                target['total'] += 1
                target['eligible'] += not exclusions
                for code in codes:
                    target['reasons'][code] = target['reasons'].get(code, 0) + 1
        return value

    def evidence(check):
        return {'candidate_evidence': counts(check.get('candidate_evidence', [])),
                'diagnostics': [counts(item.get('candidates', []), item.get('shift_id'))
                                for item in check.get('diagnostics', [])],
                'checks': {phase: evidence(part) for phase, part in check.get('checks', {}).items()}}
    stats = evidence(result)
    if CANDIDATE_EVIDENCE_REF in result:
        reference = result[CANDIDATE_EVIDENCE_REF]
        stats[CANDIDATE_EVIDENCE_REF] = reference
        if (isinstance(retained_evidence, dict) and retained_evidence.get(CANDIDATE_EVIDENCE_REF) == reference
                and isinstance(retained_evidence.get('candidate_evidence'), dict)):
            stats['candidate_evidence'] = retained_evidence['candidate_evidence']
    projection = {'result': job_detail_result(kind, result), 'evidence': stats}
    if kind in PROPOSAL_KINDS:
        projection[PROPOSAL_DIGEST] = proposal_content_digest(source)
    if kind == 'validation' and 'input_manifest' in result:
        projection['input_manifest'] = result['input_manifest']
    return projection


def job_outcome(status, result):
    """Keep worker completion separate from the schedule it produced; UNKNOWN is never infeasible."""
    from .services.generation_resume import RESUMABLE_GENERATION_RESULTS

    if status in {'failed', 'cancelled'}:
        return status
    if status not in {'succeeded', 'applied'}:
        return None
    result = public_generation_result(result) or {}
    from packages.domain.generation_outcome import generation_outcome
    final = (generation_outcome(result) if result.get('diagnostic_proposal')
             else result.get('generation_outcome') or generation_outcome(result))
    if final['candidate'] == 'valid':
        return 'complete'
    # Compact job reads retain the proposal outcome without the checkpoint envelope.
    if final['candidate'] == 'with_gaps' or result.get('checkpointed'):
        return 'partial'
    if result.get('diagnostic_proposal') and result.get('status') in {'candidate_feasible', 'candidate_with_gaps'}:
        return 'partial'
    outcome = {'requirements_conflict': 'infeasible', 'candidate_with_gaps': 'partial',
               'invalid_inputs': 'failed', 'unsupported_rules': 'failed', 'translation_error': 'failed',
               'model_invalid': 'failed', 'cancelled': 'cancelled'}.get(result.get('status'))
    if outcome:
        return outcome
    validation, summary = result.get('validation') or {}, result.get('summary') or {}
    if validation.get('valid') is False or validation.get('error_count', 0) or summary.get('open_places_count', 0):
        return 'partial'
    if result.get('status') == 'candidate_feasible' or validation.get('valid') is True:
        return 'complete'
    return 'needs_more_time' if result.get('status') in RESUMABLE_GENERATION_RESULTS else 'failed'


def progress_stage(progress):
    """Control state survives damage to the optional display payload."""
    stage = progress.get('stage') if isinstance(progress, dict) else None
    return stage if isinstance(stage, str) else None


def progress_mapping(progress, *, live=False):
    """Display progress can be missing or damaged independently of a valid attempt."""
    from .services.generation_resume import valid_search_seconds

    def rows(items):
        return isinstance(items, list) and all(isinstance(item, dict) for item in items)

    def pairs(items):
        return rows(items) and all(isinstance(item.get('shift_id'), str)
                                   and isinstance(item.get('person_id'), str) for item in items)

    if not isinstance(progress, dict):
        return None
    # Leave disclosure traverses every nested display node, including samples.
    pending = [progress]
    while pending:
        node = pending.pop()
        if isinstance(node, list):
            pending.extend(node)
        elif isinstance(node, dict):
            if any(node.get(key) is not None and not isinstance(node[key], str)
                   for key in ('code', 'person_id', 'shift_id')):
                return None
            if 'start' in node or 'end' in node:
                from packages.domain.time import aware
                for key in ('start', 'end'):
                    if node.get(key) is not None:
                        if not isinstance(node[key], str):
                            return None
                        try:
                            aware(node[key])
                        except (ValueError, OverflowError):
                            return None
            pending.extend(node.values())

    def sequence(row):
        # Early stored events had no ordinal. Every live delta is rebased by the worker.
        return ('seq' not in row and not live) or (type(row.get('seq')) is int and row['seq'] >= 0)

    if ('stage' in progress and not isinstance(progress['stage'], str)
            or not valid_search_seconds(progress.get('elapsed_seconds', 0))
            or type(progress.get('improvements_found', 0)) is not int
            or not isinstance(progress.get('phase_timings', {}), dict)):
        return None
    if progress.get('best_score') is not None:
        from packages.contracts.schemas import AutoscheduleBestScore
        try:
            AutoscheduleBestScore.model_validate(progress['best_score'])
        except ValidationError:
            return None
    events = progress.get('events', [])
    if not rows(events) or any(not sequence(event)
                               or not pairs(event.get('adds', [])) or not pairs(event.get('removes', []))
                               for event in events):
        return None
    solution = progress.get('solution')
    if solution is not None and (not isinstance(solution, dict) or not sequence(solution)
                                 or not pairs(solution.get('pairs'))):
        return None
    issues = progress.get('precheck_issues', [])
    if not rows(issues):
        return None
    for issue in issues:
        samples = issue.get('samples', [])
        if not rows(samples) or any(item.get('shift_id') is not None and not isinstance(item['shift_id'], str)
                                   for item in samples):
            return None
    return progress


VALIDATION_PRIORITY_KEY = 'validation_priority'
INTERNAL_PROGRESS_KEYS = frozenset({VALIDATION_PRIORITY_KEY})


def job_progress_record(progress, *, include_events=False, focus_ids=()):
    progress = progress_mapping(progress)
    if progress is None:
        return None
    public = {key: value for key, value in progress.items() if key not in INTERNAL_PROGRESS_KEYS}
    if not public and any(key in INTERNAL_PROGRESS_KEYS for key in progress):
        return None
    if not include_events:
        return {key: value for key, value in public.items() if key not in {'events', 'solution', 'precheck_issues'}}
    # Older running jobs may still hold organisation-wide published context.
    focus = set(focus_ids) if job_ids(focus_ids) else set()
    value = dict(public)
    if 'precheck_issues' in value:
        value['precheck_issues'] = _public_precheck_issues(value['precheck_issues'], focus=focus)
    if 'events' in value:
        value['events'] = [{**event, **{key: [pair for pair in event.get(key, []) if pair['shift_id'] in focus]
                                      for key in ('adds', 'removes')}} for event in value['events']]
    if value.get('solution') is not None:
        value['solution'] = {**value['solution'], 'pairs': [pair for pair in value['solution']['pairs']
                                                         if pair['shift_id'] in focus]}
    return value


def job_record(row, *, expired=False, include_result=True, include_events=False, include_progress_solution=True,
               input_snapshot=None, result_metadata=..., result_summary=...,
               input_fingerprint=..., include_error_detail=False,
               visible_manifest=None):
    snapshot = row.input_snapshot if input_snapshot is None else input_snapshot
    if isinstance(snapshot, Mapping) and unfrozen_generation_request(snapshot):
        input_fingerprint = None
    elif input_fingerprint is ...:
        input_fingerprint = effective_input_fingerprint(row, input_snapshot=snapshot)
    if not isinstance(snapshot, Mapping):
        snapshot, input_fingerprint = {}, None
    value = record(row, exclude=('input_snapshot', 'result', 'input_fingerprint'))
    if expired:
        from .services.job_slots import CHECK_NOT_STARTED
        value.update(status='failed', error_code=CHECK_NOT_STARTED)
    value['input_fingerprint'] = input_fingerprint
    value['progress'] = job_progress_record(value.get('progress'), include_events=include_events,
                                           focus_ids=snapshot.get('focus_ids') or ())
    if row.kind == 'fill_options' and row.status not in {'queued', 'running'} and value['progress']:
        value['progress'].pop('result', None)
    if value['progress'] is not None and not include_progress_solution and not include_events:
        # The workspace job list needs the current stage and score only. The candidate
        # solution is fetched by the job detail/status endpoints when the planner opens it.
        value['progress'].pop('solution', None)
    result = (row.result if result_summary is ... else result_summary) if include_result else (
        row.result if result_metadata is ... else result_metadata)
    if (result_summary if include_result else result_metadata) is ...:
        result = job_result_with_reconciliation(row, result)
    if row.kind == 'generation':
        from .services.generation_resume import generation_search_receipt
        result = public_generation_result(result)
        result = scoped_generation_manifest(result, visible_manifest)
        control = row.search_control if isinstance(row.search_control, Mapping) else {}
        current, continuation = generation_search_receipt(snapshot, result, control.get('spent_seconds'))
        if continuation is not None:
            value['continuation'] = continuation
            if result is not None:
                result = {**result, 'continuation': continuation, 'search_elapsed_seconds': current}
    error_detail = job_error_detail(result) if include_error_detail else None
    if include_result:
        result = value['result'] = job_result_summary(result)
    else:
        result = value['result'] = job_result_metadata(result)
    manifest = (result or {}).get('generation_manifest')
    if isinstance(manifest, dict) and row.kind == 'generation':
        owner = manifest.get('job')
        if not isinstance(owner, Mapping) or owner.get('id') != row.id or owner.get('run_id') != row.id:
            result.pop('generation_manifest')
            if not include_result and result == {'status': None}:
                result = value['result'] = None
            manifest = None
        elif row.status in {'queued', 'running'} or row.status == 'cancelled' and owner.get('status') != 'cancelled':
            result['generation_manifest'] = {**manifest, 'job': {**owner, 'status': row.status,
                'started_at': row.started_at.isoformat() if row.started_at else None,
                'completed_at': row.completed_at.isoformat() if row.completed_at else None}}
    if not include_result:
        retained = manifest.get('result') if isinstance(manifest, dict) else None
        if isinstance(retained, dict):
            if (count := candidate_evidence_count(retained.get(CANDIDATE_EVIDENCE_REF))) is not None:
                result['candidate_evidence_count'] = count
    if row.kind == 'generation' and input_fingerprint is None and isinstance(value['result'], dict):
        # Queue provenance may also contain the lease token. Redact the response copy only.
        public = value['result']
        if 'input_fingerprint' in public:
            public['input_fingerprint'] = None
        if isinstance(public.get('generation_manifest'), dict):
            public['generation_manifest'] = {**public['generation_manifest'], 'input_fingerprint': None}
    from .services.generation_sequence import BINDING
    if snapshot.get('sequence_bound') or snapshot.get(BINDING):
        value['sequence_bound'] = True
        if value['result'] is not None:
            value['result'].pop('resume_available', None)
    if error_detail is not None:
        value['error_detail'] = error_detail
        if isinstance(value['result'], dict):
            value['result'].pop('error_detail', None)
    value['outcome'] = job_outcome(row.status, result) if row.kind == 'generation' and (
        result is not None or row.status in {'failed', 'cancelled'}) else None
    value['generation_engine'] = snapshot.get('generation_engine', 'legacy') if row.kind == 'generation' else None
    if value['generation_engine'] == 'legacy' and value['result'] is not None:
        from packages.contracts.rule_catalogue import GREEDY_NOT_APPLIED
        value['result'].setdefault('not_applied', deepcopy(GREEDY_NOT_APPLIED))
        # Historical artifacts remain immutable; the stable input ID owns current presentation copy.
        current = {item['input']: item for item in GREEDY_NOT_APPLIED}
        value['result']['not_applied'] = [dict(item, message=current[item['input']]['message'])
            if item.get('input') in current else item for item in value['result']['not_applied']]
    options = snapshot.get('generation_options') if value['generation_engine'] == 'cp_sat' else None
    value['effective_options'] = generation_options_record(options)
    if snapshot.get('generation_scope') is not None:
        value['generation_scope'] = deepcopy(snapshot['generation_scope'])
    for key in ('planning_group_version_id', 'planning_group_id', 'lookahead', 'planning_context', 'proof_scope',
                'completion'):
        if key in (result or {}) or key in snapshot:
            value[key] = deepcopy((result or {}).get(key, snapshot.get(key)))
    if 'stop_reason' in (result or {}):
        value['stop_reason'] = result['stop_reason']
    for key in ('solver_status', 'score', 'search_stop'):
        if row.kind == 'generation' and key in (result or {}):
            value[key] = deepcopy(result[key])
    value['compiler_version'] = snapshot.get('compiler_version')
    value['run_context'] = snapshot.get('run_context')
    if row.kind == 'planner_preview':
        for key in ('planner_command_kind', 'planner_source_fingerprint', 'planner_expected_revision'):
            if key in snapshot:
                value[key] = deepcopy(snapshot[key])
    value['diagnostic_proposal'] = bool(snapshot.get('diagnostic_proposal')
        or (result or {}).get('diagnostic_proposal') or (value['progress'] or {}).get('diagnostic_proposal'))
    if row.kind == 'feasibility':
        from .services.rule_effects import repair_bindings
        bindings = repair_bindings(snapshot.get('bindings'), allow_empty=True)
        value['checked_rules'] = [{'policy_id': b['policy_id'], 'temporary_change': b['temporary_change']}
                                  for b in (bindings or {}).values()]
    return value
