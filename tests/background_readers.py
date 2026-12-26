"""Every function of the background worker that opens the database, and the test case that runs it.

Some tables hold rows that can only be read once a transaction has named its organisation. A reader that has not named it
gets no rows and no error, so nothing would look wrong. Each case therefore runs its readers as in production and fails
when one of them reads such a table too early (`watched`). A new function that opens the database belongs in this list:
tests/test_worker_background_readers.py says so, and its case then has to run it."""
import ast
from contextlib import contextmanager
import importlib
from pathlib import Path
import re
import sys

from sqlalchemy import event, text
from sqlalchemy.orm import Session

from apps.api import models as m

ROOT = Path(__file__).resolve().parents[1]
WORKER = ROOT / 'apps/worker'
SERVICES = [ROOT / 'apps/api/services' / name for name in ('generation_sequence.py', 'read_projection_warming.py')]
PATHS = [*WORKER.glob('*.py'), *SERVICES, *(ROOT / 'apps/api/services' / name for name in ('swaps.py', 'published_changes.py'))]

READERS = {
    'main.process_one': 'main loop',
    'main.dispatch_pending': 'main loop',
    'main.dispatch_due': 'main loop',
    'main.catch_up_dropped_alerts': 'main loop',
    'main.due_cover_checks': 'main loop',
    'main.switched_off_jobs': 'main loop',
    'main.oldest_queued_job': 'main loop',
    'main.check_admitted': 'main loop',
    'main.claim_pending': 'main loop',
    'main.heartbeat': 'main loop',
    'main.prune_security_state': 'main loop',
    'main.prune_feedback_screenshots': 'main loop',
    'main.prune_bulk_staged': 'main loop',
    'main.prune_generation_state': 'main loop',
    'main.fill_supersessions': 'main loop',
    'main._supersessions_done': 'main loop',
    'main._mark_supersessions_done': 'main loop',
    'push_delivery.dispatch_pending': 'main loop',
    'push_delivery.claim_pending': 'main loop',
    'push_delivery._send': 'main loop',
    'email_delivery.dispatch_one': 'main loop',
    'read_projection_warming.warm_one': 'main loop',
    'read_projection_warming._organisations': 'main loop',
    'read_projection_warming._warm_organisation': 'main loop',
    'read_projection_warming.warm_process': 'start',
    'main.prepare_deferred_generation': 'generation',
    'main.persist_generation_candidate': 'generation',
    'main.persist_evidence_portion': 'generation',
    'main.persist_generation_terminal': 'generation',
    'main.prepare_generation_finish': 'generation',
    'generation_preparation.candidate_evidence_for_followup': 'generation',
    'generation_sequence.run_step': 'generation_sequence',
    'main.validation_source_changed': 'validation',
    'workspace_merge.run': 'merge_apply',
    'main.recover_lost_jobs': 'lost run',
    'main.note_recovery_wait': 'lost run',
    'main.end_lease': 'lost run',
    'main.hand_over_job': 'orderly stop',
    'main.resume_refused_offers': 'refused offers',
    'main.watch_agreed_swaps': 'agreed swaps',
    'main.tell_swaps_ended_earlier': 'swaps ended earlier',
    'score_check.score_check_pending': 'file reading',
    'score_check.process_one': 'file reading',
    'score_check._run': 'file reading',
    'score_check._audit': 'file reading',
}

# Readers inside a transaction of one of those, named here because they must run too.
WITHIN = {
    'main.lost_jobs': 'main loop',
    'main.queued_job_available': 'main loop',
    'main.dispatch_batch': 'main loop',
    'cover_alerts.due_checks': 'main loop',
    'cover_alerts.prepare': 'main loop',
    'cover_alerts.organisations_with_dropped': 'main loop',
    'main.organisations_to_notify': 'main loop',
    'push_delivery.next_batch': 'main loop',
    'cover_alerts.catch_up': 'dropped alerts',
    'push_delivery.claim_batch': 'main loop',
    'email_delivery.dispatch': 'main loop',
    'main.claim_job': 'validation',
    'main.finish_job': 'validation',
    'main.recover_job': 'lost run',
    'swaps.compute_audience': 'swap_audience',
    'swaps.Eligibility': 'swap_audience',
    'swaps.store_audience': 'swap_audience',
    'swaps.organisations_with_refused_automation': 'refused offers',
    'swaps.refused_automation': 'refused offers',
    'swaps.resume_audience': 'refused offers',
    'swaps.check_agreed': 'agreed swaps',
    'swaps.settle_agreed': 'agreed swaps',
    'swaps.organisations_with_agreed': 'agreed swaps',
    'swaps.agreed_to_watch': 'agreed swaps',
    'swaps.watch_agreed': 'agreed swaps',
    'published_changes.organisations_with_ended_earlier': 'swaps ended earlier',
    'published_changes.ended_earlier': 'swaps ended earlier',
    'published_changes.tell_ended_earlier': 'swaps ended earlier',
    'catalogue_proof.run': 'catalogue_proof',
    'workspace_merge.execute': 'merge_apply',
    'score_check.claim_job': 'file reading',
}


def guard_published_rotas(owner):
    """Switch on row security for published rotas as a later migration will. Their tables are then guarded ones too."""
    with owner.begin() as db:
        for table in importlib.import_module('migrations.versions.0170_published_rota_ownership').TABLES:
            db.exec_driver_sql(f'ALTER TABLE {table} ENABLE ROW LEVEL SECURITY')
            db.exec_driver_sql(f'ALTER TABLE {table} FORCE ROW LEVEL SECURITY')


def defined(paths):
    return {f'{path.stem}.{node.name}': node for path in paths for node in ast.parse(path.read_text(encoding='utf-8')).body
            if isinstance(node, (ast.FunctionDef, ast.ClassDef))}


def opens_the_database():
    """The functions of the source with a transaction or a connection of their own."""
    return {name for name, function in defined([*WORKER.glob('*.py'), *SERVICES]).items()
            if isinstance(function, ast.FunctionDef) and any(
                    isinstance(node, ast.Call) and (
                        isinstance(node.func, ast.Name) and node.func.id in ('transaction', 'retry_write', 'liveness_write', 'Session')
                        or isinstance(node.func, ast.Attribute) and node.func.attr in ('connect', 'begin')
                        and isinstance(node.func.value, ast.Name) and node.func.value.id == 'engine')
                    for node in ast.walk(function))}


class Watched:
    def __init__(self):
        self.functions = set()  # what sent a statement
        self.reads = []  # (guarded table, the organisation named by then or None, the worker function)
        self.rows = []  # (the organisation of the session, the department of the published rules it loaded)

    @property
    def organisations(self):
        return {named for _, named, _ in self.reads}

    def check(self, case):
        early = sorted({(table, where) for table, named, where in self.reads if not named})
        assert not early, f'Read before the organisation was named: {early}'
        listed = {name for name, runs in (READERS | WITHIN).items() if runs == case}
        missing = (listed & defined(PATHS).keys()) - self.functions
        assert not missing, f'The case “{case}” did not run {sorted(missing)}'


@contextmanager
def watched(engine):
    """Record what the worker's functions read through this engine, with the guarded tables taken from the database."""
    with engine.connect() as db:
        guarded = set(db.scalars(text("SELECT relname FROM pg_class WHERE relforcerowsecurity AND relnamespace = "
                                      "(SELECT oid FROM pg_namespace WHERE nspname = current_schema())")))
    assert 'publication_rules' in guarded
    seen, files = Watched(), {str(path): path.stem for path in PATHS}

    def before_statement(connection, cursor, statement, parameters, context, executemany):
        frame, inner = sys._getframe(1), None
        while frame is not None:
            if stem := files.get(frame.f_code.co_filename):
                name = f"{stem}.{frame.f_code.co_qualname.split('.')[0]}"
                seen.functions.add(name)
                inner = inner or name
            frame = frame.f_back
        for table in guarded.intersection(re.findall(r'\w+', statement)):
            named = cursor.connection.execute("SELECT current_setting('rota.organisation_id', true)").fetchone()[0]
            seen.reads.append((table, named or None, inner))

    def after_load(session, instance):
        if isinstance(instance, m.PublicationRules):
            seen.rows.append((session.info.get('rota_organisation_id'), instance.department_id))

    event.listen(engine, 'before_cursor_execute', before_statement)
    event.listen(Session, 'loaded_as_persistent', after_load)
    try:
        yield seen
    finally:
        event.remove(Session, 'loaded_as_persistent', after_load)
        event.remove(engine, 'before_cursor_execute', before_statement)
