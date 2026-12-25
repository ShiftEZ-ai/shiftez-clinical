"""Stored rules with a date relative to the duty: found for the Rules pages, a rota and the host. Reads only. The pages get
the rules without a number (rule_numbers.py), the damaged ones (rule_damage.py) and the limits the app ends
(rule_lines.limits_running_out) in the same list."""
from datetime import timedelta

from sqlalchemy import Text, cast, func, or_, select

from apps.api import models as m
from packages.contracts.schemas import DUTY_RELATIVE_TOKENS, LIMIT_RAN_OUT, LIMIT_RUN_OUT_FIX, LIMIT_RUNS_OUT, RULE_DAMAGED_COPY_FIX
from packages.domain import rule_damage
from packages.domain.duty_relative_dates import notices, within
from packages.domain.rule_lines import ENDING_DAYS, ending_facts, fingerprint, limits_running_out, seeded_policies

from . import independence, rule_numbers
from .schedule import LIVE, planned_rotas

_POLICY = ('id', 'department_id', 'name', 'kind', 'status', 'active', 'starts_on', 'ends_on', 'definition')
_FACT = ('id', 'department_id', 'kind', 'person_id', 'status', 'on', 'starts_on', 'ends_on', 'data', 'request_id')


def _mentions(column):
    # The database finds the few candidates by text; the condition tree itself then decides.
    return or_(*(cast(column, Text).like(f'%"{token}"%') for token in sorted(DUTY_RELATIVE_TOKENS)))


def stored(connection, department_ids=None, *, statuses=('active', 'proposed'), fact_columns=_FACT):
    """Each such rule with its notices, for these departments. Named columns only, so the host can read an older schema
    (`fact_columns`: the ones it has)."""
    found = []
    for cls, names, body in ((m.Policy, _POLICY, m.Policy.definition), (m.SchedulingFact, [name for name in _FACT if name in fact_columns], m.SchedulingFact.data)):
        query = select(*(getattr(cls, name) for name in names)).where(_mentions(body), cls.status.in_(statuses)).order_by(cls.id)
        if department_ids is not None:
            query = query.where(cls.department_id.in_(department_ids))
        for row in connection.execute(query).mappings():
            found.extend({**notice, 'department_id': row['department_id']} for notice in notices(dict(row)))
    return found


def department_rows(db, department_id, statuses, *, facts=True):
    """Every rule and personal limit of a department in these states, as stored: (rules, personal limits). The one read for
    everything that is said about them."""
    def rows(cls, names):
        return [dict(row) for row in db.execute(select(*(getattr(cls, name) for name in names)).where(
            cls.department_id == department_id, cls.status.in_(statuses)).order_by(cls.id)).mappings()]
    return rows(m.Policy, (*_POLICY, 'revision')), rows(m.SchedulingFact, (*_FACT, 'revision', 'calendar_entry_id')) if facts else []


def damaged_safety_rules(db, workspace, *, captured=True):
    """The rules on a day of this rota that protect someone, or may, and that are damaged or not known to this version. The
    check may leave such a rule out, so its findings cannot stand for it, and no acknowledgement can waive it.

    Read are the rules in force now with the default lines kept beside them, the personal limits, what the rota changes of
    rules for itself, and (`captured`) the rules it still has from when it was made. The last are as large as the check's own
    inputs: a caller that holds a check of these same inputs leaves them out."""
    policies, facts = department_rows(db, workspace.department_id, ('active',))
    seeds = [dict(row) for row in db.execute(select(m.PolicySeedLine.policy_id, m.PolicySeedLine.policy_revision, m.PolicySeedLine.line).where(
        m.PolicySeedLine.department_id == workspace.department_id, m.PolicySeedLine.policy_id.in_([row['id'] for row in policies]))).mappings()]
    found = [*_with_default_lines(policies, seeds), *(notice for row in facts for notice in rule_damage.notices(row)),
             *rule_damage.change_notices(workspace.id, workspace.rule_adjustments, workspace.target_overrides)]
    if captured:
        kept, kept_seeds = _captured_rules(db, workspace)
        in_force = {row['id'] for row in policies if row['active']}  # said above, as they are now
        found += [{**notice, 'correction': RULE_DAMAGED_COPY_FIX}
                  for notice in _with_default_lines([row for row in kept if row['id'] not in in_force], kept_seeds)]
    return [notice for notice in found if notice['mandatory'] and within(notice, workspace.starts_on, workspace.ends_on)
            and notice['workspace_id'] in (None, workspace.id)]


def _with_default_lines(policies, seeds):
    """The notices of these rules, and of each healthy one once more with its default lines."""
    seeded, found, healthy = {seed['policy_id'] for seed in seeds}, [], []
    for row in policies:
        said = rule_damage.notices(row)
        found += said
        if row['id'] in seeded and not said and row.get('active', True):
            healthy.append(row)
    return found + [notice for row in seeded_policies(healthy, seeds) for notice in rule_damage.notices(row)]


def _captured_rules(db, workspace):
    """The rules of its department an unpublished rota has from when it was made: (rules, their default lines)."""
    from apps.api import snapshots
    from .workspace_inputs import apply_input_entries
    _, payload = snapshots._verified_baseline(db, workspace)
    if payload is None:
        return [], []
    saved = snapshots._baseline_inputs_view(payload)
    if workspace.input_entries:
        apply_input_entries(saved, workspace.input_entries, workspace.department_id)
    return ([row for row in saved.get('policies') or () if row['department_id'] == workspace.department_id and row['status'] == 'active'],
            saved.get('policy_seed_lines') or [])


def _said(db, department_id, statuses):
    """What is said about them: (dates relative to the duty and damaged rules, limits without a number, the rules a limit may run out in)."""
    from .scoring_defaults import seeded_rows
    policies, facts = department_rows(db, department_id, statuses)
    return ([notice for row in [*policies, *facts] for notice in [*notices(row), *rule_damage.notices(row)]],
            rule_numbers.described(policies, facts, lambda rows: seeded_rows(db, rows)),
            [row for row in policies if row['kind'] == 'catalogue' and row['status'] == 'active' and row['active']])


def _running_out(db, department_id, rules, periods, today):
    """{key: a notice for each mandatory limit the app ends before `until`} for the periods {key: (first day, until)}. One that
    somebody let end under Needs attention has none, nor has one so far ahead that it is not listed there yet: every notice
    leads to where it can be settled. Whether it has run out is said of `today()`; that, the rotas being planned and the
    acknowledgements are read only when there is such a limit."""
    out = {key: [] for key in periods}
    if not any(limits_running_out(row, day, until) for day, until in periods.values() for row in rules):
        return out
    now = today()
    planned = db.scalar(select(func.max(m.Workspace.ends_on)).where(*planned_rotas(department_id, now)))
    listed = max(now + timedelta(days=ENDING_DAYS + 2), planned or now)
    found = [(key, row, row['definition']['rule']['lines'][n], n) for key, (day, until) in periods.items()
             for row in rules for n in limits_running_out(row, max(day, now), min(until, listed))]
    facts = {line['id']: ending_facts(line, now) for _, _, line, _ in found}
    prints = {line['id']: fingerprint({'kind': 'ending', 'catalogue_id': row['definition']['rule']['id'], 'line_ids': [line['id']],
                                       'facts': facts[line['id']]}, {line['id']: line}) for _, row, line, _ in found}
    settled = set(db.scalars(select(m.RuleAcknowledgement.fingerprint).where(
        m.RuleAcknowledgement.department_id == department_id, m.RuleAcknowledgement.fingerprint.in_(prints.values()))))
    for key, row, line, n in found:
        if prints[line['id']] in settled:
            continue
        over = facts[line['id']]['days'] < 0
        out[key].append({'rule_id': row['id'], 'name': row['name'], 'status': row['status'], 'source_kind': 'policy', 'person_id': None,
                         'workspace_id': None, 'catalogue_id': row['definition']['rule']['id'], 'line': n, 'line_id': line['id'],
                         'effect': 'ran_out' if over else 'runs_out', 'mandatory': True, 'starts_on': str(line['starts_on']),
                         'ends_on': str(line['ends_on']), 'message': LIMIT_RAN_OUT if over else LIMIT_RUNS_OUT, 'correction': LIMIT_RUN_OUT_FIX})
    return out


def department_notices(db, department_id, day, *, waiting=True, ended=False):
    """In force or waiting, for the Rules pages; a line whose dates have passed is left out (not on its own rule's page, which
    an older rota opens: `ended`), and so is a rule of one rota. With the rules that have no number (rule_numbers.py)."""
    dated, numberless, rules = _said(db, department_id, ('active', 'proposed') if waiting else ('active',))
    running_out = _running_out(db, department_id, rules, {'': (day, day + timedelta(days=ENDING_DAYS + 2))}, lambda: day)['']
    return [notice for notice in rule_numbers.one_each([
        *(notice for notice in dated if ended or within(notice, day)), *rule_numbers.true_on(numberless, day, ended=ended), *running_out])
        if notice['workspace_id'] is None]


def rota_notices(db, department_id, workspaces):
    """{rota id: the rules in force that can apply on its days}: one read for any number of rotas. The rules as they are
    now, so a corrected or retired one is gone at once, before the rota is checked again. A limit that runs out is said of the
    rotas being planned that have a day after it, however far ahead; a published one keeps the rules it was checked with."""
    dated, numberless, rules = _said(db, department_id, ('active',))
    running_out = _running_out(db, department_id, rules, {
        workspace.id: (workspace.starts_on, workspace.ends_on) for workspace in workspaces if workspace.status in LIVE},
                               lambda: independence.today(db, department_id))
    return {workspace.id: [notice for notice in rule_numbers.one_each([
        *(notice for notice in dated if within(notice, workspace.starts_on, workspace.ends_on)),
        *rule_numbers.true_on(numberless, workspace.starts_on, workspace.ends_on), *running_out.get(workspace.id, [])])
        if notice['workspace_id'] in (None, workspace.id)] for workspace in workspaces}
