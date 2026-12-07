"""Retain the exact generated candidate evidence with its completed job."""
import csv
import io
import json

from sqlalchemy import delete, insert
from sqlalchemy.exc import DBAPIError

from apps.api.db import _write_timeouts
from apps.api.models import JobCandidateEvidence
from apps.api.serialization import CANDIDATE_EVIDENCE_REF, CANDIDATE_EVIDENCE_VERSION, job_result_projection
from apps.api.workspace_baselines import generation_manifest
from packages.domain.input_manifest import digest


def prepare_evidence_rows(db, job_id, evidence):
    if not evidence:
        return []
    batches = []
    for start in range(0, len(evidence), 1000):
        rows = enumerate(evidence[start:start + 1000], start)
        if db.get_bind().dialect.name == 'postgresql':
            buffer = io.StringIO()
            # PostgreSQL CSV distinguishes an unquoted NULL from a quoted empty string.
            writer = csv.writer(buffer, quoting=csv.QUOTE_NOTNULL)
            writer.writerows((job_id, ordinal, row.get('shift_id'), json.dumps(row)) for ordinal, row in rows)
            batches.append(buffer.getvalue())
        else:
            batches.append([{'job_id': job_id, 'ordinal': ordinal, 'shift_id': row.get('shift_id'), 'payload': row}
                            for ordinal, row in rows])
    return batches


def _copy_evidence(connection, batches):
    statement = 'COPY job_candidate_evidence (job_id, ordinal, shift_id, payload) FROM STDIN (FORMAT CSV)'
    driver = connection.dialect.loaded_dbapi
    try:
        with connection.connection.driver_connection.cursor() as cursor:
            if state := connection.info.get('rota_write'):
                _write_timeouts(connection, cursor, state)
            with cursor.copy(statement) as stream:
                for batch in batches:
                    stream.write(batch)
    except driver.Error as error:
        raise DBAPIError.instance(statement, None, error, driver.Error, hide_parameters=True) from error


def prepare_completed_candidate_evidence(db, job, baseline, result):
    evidence = (result or {}).get('candidate_evidence')
    has_evidence = isinstance(evidence, list)
    if has_evidence:
        result = {key: value for key, value in result.items() if key != 'candidate_evidence'}
        result[CANDIDATE_EVIDENCE_REF] = {'version': CANDIDATE_EVIDENCE_VERSION, 'count': len(evidence),
                                          'digest': digest(evidence)}
    manifest = generation_manifest(baseline, job.input_snapshot, job=job,
                                   requester_id=job.requested_by, result=result, status=job.status)
    if has_evidence:
        job.result_summary = job_result_projection(job.kind, {**result, 'candidate_evidence': evidence})
    return result, manifest, prepare_evidence_rows(db, job.id, evidence if has_evidence else None)


def persist_completed_candidate_evidence(db, job, batches):
    replace = 'attempts_before_requeue' in (job.search_control or {})
    if not batches and not replace:
        return
    connection = db.connection()
    table = JobCandidateEvidence.__table__
    if replace:
        # Replace the clash phase's rows in the same transaction as the new result and reference.
        connection.execute(delete(table).where(table.c.job_id == job.id))
    if not batches:
        return
    if connection.dialect.name == 'postgresql':
        _copy_evidence(connection, batches)
    else:
        statement = insert(table)
        for batch in batches:
            connection.execute(statement, batch)
