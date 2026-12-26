"""Version-bound, JSON-safe prepared CP-SAT models and solution hints."""
import hashlib
import json
import base64
import contextlib
import gc
import gzip
import io
import threading

from ortools import __version__ as solver_version
from ortools.sat.python import cp_model

from .solver_rules import COMPILER_VERSION, compatibility_issues
from .input_manifest import duty_authority_changes, live_safety_scope_inputs, quota_advice_inputs


PREPARATION_FORMAT = 20
JSON_SCALAR_TYPES = (str, int, float, bool, type(None))
# Private keys are transient unless they carry rule semantics or approved source provenance.
SEMANTIC_PREPARATION_KEYS = frozenset({
    '_advisory_catalogue_slot', '_allocation_strengths', '_apply_quality', '_catalogue_v2_materialized', '_catalogue_sources',
    '_catalogue_source_id', '_captured_locations', '_current_locations', '_current_openings', '_preview_openings',
    '_current_safety_scope', '_current_safety_scope_inputs', '_skip_safety_scope', '_safety_person_tags',
    '_scoped_cover_key', '_series_write_types', '_todays_lists',
    '_count_scope', '_draft_type_safety', '_quota_full_window', '_protected_interval',
    '_draft_exclusions', '_duty_capabilities', '_duty_categories', '_duty_programmes', '_duty_places', '_fact_person_id', '_fact_source',
    '_lead_count_sources', '_lead_source', '_live_validity_changes', '_live_zero', '_live_zero_line_ids',
    '_live_mandatory_recheck',
    '_legacy_shadow_rows', '_legacy_own_lines',
    '_quota_line_indices', '_quota_template_people', '_zero_max_projection',
    '_overtime_authority', '_overtime_current_offers', '_overtime_observations', '_overtime_fact', '_overtime_request', '_overtime_source', '_overtime_dates',
    '_overtime_holders', '_overtime_series', '_overtime_source_line',
    '_source_default_only', '_source_identity', '_source_index', '_source_policy_id',
    '_solver_provenance',
    '_v2_source', '_v2_department_lines', '_v2_policy_delta', '_v2_source_lines', '_v2_source_default', '_v2_row_indices',
    '_v2_row_templates', '_v2_changed_scope', '_v2_changed_dates', '_v2_setting_edits',
    '_v2_validation_definition', '_v2_base_variants', '_v2_base_exclusions', '_v2_rule_numbers',
    '_who_group',
})
# Cover compiler and validator compatibility composes with the general format version.
_PREPARATION_SEMANTICS = {'scoped_cover_format': 2}


# The worker's check lane and main thread pack and read checkpoints concurrently; GC state is process-wide.
_pause_lock = threading.Lock()
_pause_count = 0
_gc_was_enabled = False


@contextlib.contextmanager
def paused_cycle_collection():
    """Checkpoints build and read millions of acyclic containers; cyclic GC passes there doubled the CPU cost.

    A pass also stops every thread, so a worker's write must not hold the lock all saves share through one."""
    global _pause_count, _gc_was_enabled
    with _pause_lock:
        if _pause_count == 0:
            # Only the first pause records the caller's setting; the last one out restores it.
            _gc_was_enabled = gc.isenabled()
            gc.disable()
        _pause_count += 1
    try:
        yield
    finally:
        with _pause_lock:
            _pause_count -= 1
            if _pause_count == 0 and _gc_was_enabled:
                _gc_was_enabled = False
                gc.enable()


JSON_PIECE = 1 << 20  # characters of one text, or entries of one list


def _json_pieces(value, depth=4):
    """json.dumps(value) in pieces: a large model's text and its tables never exist a second and third time as a whole."""
    def encode(part):
        return json.dumps(part, ensure_ascii=False, separators=(',', ':'))

    if type(value) is dict and value and depth:
        for position, (key, item) in enumerate(value.items()):
            yield (',' if position else '{') + encode({key: 0})[1:-2]  # the key as JSON writes it, with its colon
            yield from _json_pieces(item, depth - 1)
        yield '}'
    elif type(value) in (str, list) and len(value) > JSON_PIECE:
        opening, closing = ('"', '"') if type(value) is str else ('[', ']')
        yield opening
        for start in range(0, len(value), JSON_PIECE):
            yield (',' if start and type(value) is list else '') + encode(value[start:start + JSON_PIECE])[1:-1]
        yield closing
    else:
        yield encode(value)


def compress_state(state):
    """Encode the immutable preparation as JSON inside the existing gzip envelope."""
    buffer = io.BytesIO()
    with gzip.GzipFile(fileobj=buffer, mode='wb', compresslevel=1, mtime=0) as compressed:
        for piece in _json_pieces(state):
            compressed.write(piece.encode('utf-8'))
        # Match the sync flush the old text wrapper wrote before gzip closed.
        compressed.flush()
    return {'encoding': 'gzip', 'data': base64.b64encode(buffer.getbuffer()).decode('ascii'),
            'key': state.get('key')}


def decompress_state(state, *, check=None):
    """Read compressed preparation and legacy raw JSON checkpoints."""
    if check is not None:
        check()
    if state is None:
        return state
    if not isinstance(state, dict):
        raise ValueError('Invalid prepared-state envelope')
    checkpoint = state.get('checkpoint')
    if checkpoint is not None and not isinstance(checkpoint, dict):
        raise ValueError('Invalid prepared-state checkpoint')
    if 'encoding' not in state:
        restored = state if 'checkpoint' not in state else {key: value for key, value in state.items() if key != 'checkpoint'}
    else:
        if state['encoding'] != 'gzip':
            raise ValueError('Unsupported prepared-state encoding')
        # Only the JSON read builds the large container graph; plain and empty states skip the pause.
        with (paused_cycle_collection(),
              gzip.GzipFile(fileobj=io.BytesIO(base64.b64decode(state['data'], validate=True))) as compressed):
            restored = json.load(compressed)
        if not isinstance(restored, dict) or restored.get('key') != state.get('key'):
            raise ValueError('Prepared-state envelope does not match its contents')
    if check is not None:
        check()
    if not checkpoint or ('key' in checkpoint and checkpoint['key'] != restored.get('key')):
        return restored
    immutable = {'model', 'prepared', 'key'}
    if 'key' not in checkpoint:
        immutable.update({'strict_conflict', 'provisional', 'confirmed'})
    merged = {**restored, **{name: value for name, value in checkpoint.items() if name not in immutable}}
    if (merged.get('hint') != restored.get('hint') and ('key' not in checkpoint or 'provisional' not in checkpoint)
            and merged.get('hint')):
        merged['provisional'] = True
        # A changed legacy hint does not carry the old hint's translated edits.
        if 'result' not in checkpoint:
            merged.pop('result', None)
    return merged


def valid_preparation_inputs(snapshot):
    """Check the frozen mappings consumed when computing a native preparation key."""
    return (isinstance(snapshot.get('fingerprint'), str) and bool(snapshot['fingerprint'])
            and all(isinstance(snapshot.get(key, {}), dict)
                    for key in ('organisation', 'department', 'departments', 'input_manifest', 'generation_defaults'))
            and all(isinstance(row, dict) for row in snapshot.get('departments', {}).values()))


def resume_key(snapshot, options, feasibility_only, diagnostic_proposal, *, legacy=False):
    """Bind both checkpoint formats to checked rules. Incompatible inputs have no reusable key."""
    # Workers can request a key outside generation. Bare identity projections have no scheduling window.
    if (snapshot.get('workspace') or {}).get('starts_on') and compatibility_issues({'policies': [], **snapshot}):
        return None
    return _checked_resume_key(snapshot, options, feasibility_only, diagnostic_proposal,
                               advice=quota_advice_inputs(snapshot), legacy=legacy)


def raw_personal_conversion(snapshot):
    """Older models could broaden a personal conversion or omit raw protection entirely."""
    return not snapshot.get('_catalogue_v2_materialized') and has_active_personal_scope(snapshot)


def has_active_personal_scope(snapshot):
    """Personal protection and conversions still govern placements after materialization."""
    # A conversion link survives when early writers supplied no per-number pins.
    for fact in snapshot.get('scheduling_facts') or ():
        if fact.get('status', 'active') != 'active' or not fact.get('on', True):
            continue
        if fact.get('kind') == 'protected_time' and (fact.get('person_id') or fact.get('event_occurrence_id')):
            return True
        body = fact.get('data', fact)
        if (fact.get('person_id') and isinstance(body, dict) and isinstance(line := body.get('line'), dict)
                and (line.get('source_bindings') or snapshot.get('source_bindings'))):
            return True
    return False


def _checked_resume_key(snapshot, options, feasibility_only, diagnostic_proposal, *, advice, legacy=False):
    from packages.contracts.schemas import GENERATION_RUNTIME_ALIASES, GENERATION_RUNTIME_OPTIONS
    semantic = options.model_dump(mode='json')
    runtime = GENERATION_RUNTIME_OPTIONS | GENERATION_RUNTIME_ALIASES.keys() | {'search_seconds'}
    for name in runtime:
        semantic.pop(name, None)
    inputs = {name: value for name, value in snapshot.items()
              if not name.startswith('_') and name not in {
                  'generation_options', 'generation_defaults', 'generation_options_overridden', 'diagnostic_proposal',
                  'continuation', 'generation_manifest',
                  # Provenance only: the entries it names already change the model's inputs (issue 195).
                  'effective_inputs'}}
    if raw_personal_conversion(snapshot):
        inputs['_personal_scope_format'] = 2
    for name in ('_overtime_authority', '_overtime_current_offers', '_overtime_observations'):
        if name in snapshot:
            inputs[name] = snapshot[name]
    if live_scope := live_safety_scope_inputs(snapshot):
        inputs['_current_safety_scope_inputs'] = live_scope
    if authority := duty_authority_changes(snapshot):
        inputs['_duty_authority'] = authority
    version, prospective, skills = advice
    if prospective:
        inputs['_series_write_types'] = prospective
    if skills:
        inputs['_duty_capabilities'] = skills
    # Both key formats restore the saved precheck, including from pre-upgrade snapshots.
    if version:
        inputs['_quota_advice_version'] = version
    if legacy and 'quota_advice' in (hint := inputs.get('input_manifest', {}).get('dirty_hint', {})):
        # Preserve pre-upgrade keys for unrelated drafts. This cache hint did not exist then.
        inputs['input_manifest'] = {**inputs['input_manifest'],
                                    'dirty_hint': {k: v for k, v in hint.items() if k != 'quota_advice'}}
    if not legacy:
        # Currency hints trigger re-reading inputs. They are not inputs to the prepared model.
        for field, hints in (
            ('organisation', {'input_revision', 'availability_revision'}),
            ('department', {'catalogue_revision'}),
            ('input_manifest', {'dirty_hint'}),
        ):
            if field in inputs:
                inputs[field] = {name: value for name, value in inputs[field].items() if name not in hints}
        if 'departments' in inputs:
            inputs['departments'] = {
                ident: {name: value for name, value in row.items() if name != 'catalogue_revision'}
                for ident, row in inputs['departments'].items()
            }
    defaults = {name: value for name, value in snapshot.get('generation_defaults', {}).items() if name not in runtime}
    return hashlib.sha256(json.dumps({
        'format': PREPARATION_FORMAT, 'inputs': inputs, 'defaults': defaults,
        'fingerprint': snapshot['fingerprint'], 'compiler': COMPILER_VERSION,
        'solver': solver_version, 'options': semantic,
        'feasibility_only': feasibility_only,
        **_PREPARATION_SEMANTICS,
    }, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _private_digest_value(value):
    # ponytail: JSON states tuples as lists and sets as sorted lists, so only those container types can share a
    # digest; frozen job inputs are JSON already. If a private input ever needs the distinction, digest pack() output.
    if isinstance(value, (set, frozenset)):
        return sorted(json.dumps(item, sort_keys=True, default=_private_digest_value) for item in value)
    raise TypeError


def in_memory_preparation_key(snapshot, options, feasibility_only, diagnostic_proposal, *, key=None):
    """Identity of a prepared model reused within one process; None when it cannot be stated exactly.

    The tenant scope is explicit, and semantic private inputs count even when a direct caller left the fingerprint
    unchanged. `resume_key` is unchanged so persisted checkpoints keep their keys."""
    organisation = snapshot.get('organisation') or {}
    department = snapshot.get('department') or {}
    workspace = snapshot.get('workspace') or {}
    private = {name: snapshot[name] for name in sorted(SEMANTIC_PREPARATION_KEYS) if name in snapshot}
    # The persisted key already includes the applicable, normalized prospective definitions.
    private.pop('_series_write_types', None)
    key = key or resume_key(snapshot, options, feasibility_only, diagnostic_proposal)
    if not key:
        return None
    try:
        private_digest = hashlib.sha256(json.dumps(
            private, sort_keys=True, separators=(',', ':'), default=_private_digest_value).encode()).hexdigest()
    except (TypeError, ValueError):
        return None
    return (organisation.get('id'), department.get('id') or workspace.get('department_id'), workspace.get('id'),
            key, private_digest)


def checkpoint_strict_conflict(checkpoint, key, fingerprint):
    if not key or checkpoint.get('key') != key:
        return None
    conflict = checkpoint.get('strict_conflict')
    # `proven` describes the named explanation. The strict solve can prove infeasibility without finding a core.
    if (isinstance(conflict, dict) and conflict.get('strict_status') == 'INFEASIBLE'
            and conflict.get('implementation_error') is False and conflict.get('input_fingerprint') == fingerprint):
        return conflict
    return None


def pack(value):
    """Encode only data and linear expressions; never persist executable Python objects."""
    if type(value) in JSON_SCALAR_TYPES:
        return value
    if isinstance(value, dict):
        # The common string map can be encoded without copying its entries into pairs first.
        if all(isinstance(key, str) for key in value):
            return {'mapping': {key: pack(item) for key, item in value.items()
                                if not key.startswith('_') or key in SEMANTIC_PREPARATION_KEYS}}
        return {'mapping': [[pack(key), pack(item)] for key, item in value.items()
                            if not isinstance(key, str) or not key.startswith('_') or key in SEMANTIC_PREPARATION_KEYS]}
    if isinstance(value, list):
        return [pack(item) for item in value]
    if isinstance(value, cp_model.IntVar):
        return {'variable': value.index}
    if isinstance(value, cp_model.LinearExpr):
        flat = cp_model.FlatIntExpr(value)
        return {'expression': [[variable.index for variable in flat.vars], list(flat.coeffs), flat.offset]}
    if isinstance(value, (tuple, set)):
        return {'tuple' if isinstance(value, tuple) else 'set': [pack(item) for item in value]}
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise TypeError(f'Unsupported prepared-model data: {type(value).__name__}')


class _NotPlain(Exception):
    pass


def _plain(value):
    """Copy a subtree that is already JSON, minus transient keys, without pack()'s per-node wrappers."""
    kind = type(value)
    if kind is dict:
        if not all(type(key) is str for key in value):
            raise _NotPlain
        return {key: item if type(item) in JSON_SCALAR_TYPES else _plain(item) for key, item in value.items()
                if not key.startswith('_') or key in SEMANTIC_PREPARATION_KEYS}
    if kind is list:
        return [item if type(item) in JSON_SCALAR_TYPES else _plain(item) for item in value]
    if kind in JSON_SCALAR_TYPES:
        return value
    # Solver objects, tuples, sets and subclasses keep pack()'s typed encoding.
    raise _NotPlain


def pack_field(value):
    """Encode one top-level preparation field; a JSON-only field is one string that restore parses afresh."""
    if type(value) in JSON_SCALAR_TYPES:
        return value
    try:
        return {'json': json.dumps(_plain(value), ensure_ascii=False, separators=(',', ':'))}
    except _NotPlain:
        return pack(value)


def unpack(value, model, *, check=None):
    # One wrapper per referenced variable, scoped to this restore (never shared between models).
    return _unpack(value, model, {}, check, {})


def _variable(index, model, variables, check):
    if type(index) is not int:
        raise ValueError('Invalid prepared-model variable index')
    if index not in variables:
        if check is not None:
            check()
        variables[index] = model.get_int_var_from_proto_index(index)
    return variables[index]


def _unpack(value, model, variables, check, strings):
    if type(value) is str:
        return strings.setdefault(value, value)
    if isinstance(value, list):
        return [_unpack(item, model, variables, check, strings) for item in value]
    if not isinstance(value, dict):
        return value
    if 'variable' in value:
        return _variable(value['variable'], model, variables, check)
    if 'expression' in value:
        indices, coefficients, offset = value['expression']
        return cp_model.LinearExpr.weighted_sum(
            [_variable(index, model, variables, check) for index in indices], coefficients) + offset
    if 'json' in value:
        # A string never aliases the caller's checkpoint, so restored data may be changed.
        if type(value['json']) is not str:
            raise ValueError('Invalid prepared-model data')
        return json.loads(value['json'])
    if 'mapping' in value:
        mapping = value['mapping']
        if isinstance(mapping, dict):
            if not all(isinstance(key, str) for key in mapping):
                raise ValueError('Invalid prepared-model data')
            return {key: _unpack(item, model, variables, check, strings) for key, item in mapping.items()}
        return {_unpack(key, model, variables, check, strings): _unpack(item, model, variables, check, strings) for key, item in mapping}
    if 'tuple' in value:
        return tuple(_unpack(item, model, variables, check, strings) for item in value['tuple'])
    if 'set' in value:
        return set(_unpack(item, model, variables, check, strings) for item in value['set'])
    raise ValueError('Invalid prepared-model data')


@paused_cycle_collection()
def prepared_state(key, prepared):
    model = prepared['model']
    fields = {name: value for name, value in prepared.items() if name != 'model'}
    if all(isinstance(name, str) for name in fields):
        packed = {'mapping': {name: pack_field(value) for name, value in fields.items()
                              if not name.startswith('_') or name in SEMANTIC_PREPARATION_KEYS}}
    else:
        packed = pack(fields)
    return {'key': key, 'model': str(model.proto), 'prepared': packed, 'hint': [], 'has_solution': False}


@paused_cycle_collection()
def restore(state, key, *, check=None):
    if check is not None:
        check()
    if not key or not state or state.get('key') != key or not state.get('model'):
        return None
    model = cp_model.CpModel()
    if not model.proto.parse_text_format(state['model']):
        raise ValueError('Invalid prepared CP-SAT model')
    if check is not None:
        check()
    if model.validate():
        raise ValueError('Invalid prepared CP-SAT model')
    if check is not None:
        check()
    model.rebuild_constant_map()
    if check is not None:
        check()
    restored = unpack(state['prepared'], model, check=check)
    if check is not None:
        check()
    return {**restored, 'model': model}
