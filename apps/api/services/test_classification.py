"""Presence of a row explicitly classifies a sign-in or person as test data."""
from sqlalchemy import delete, insert, select

from apps.api import models as m


_TARGET = {m.Identity: m.TestClassification.identity_id, m.Person: m.TestClassification.person_id}


def is_test_identity(value, db=None):
    """Use the same EXISTS predicate for SQL filters and individual Python reads."""
    if value is None:
        return False
    model = value if isinstance(value, type) else type(value)
    key = _TARGET[model]
    marked = select(key).where(key == model.id).correlate_except(m.TestClassification).exists()
    if isinstance(value, type):
        return marked
    return db.scalar(select(marked).select_from(model).where(model.id == value.id)) is True


def classified_ids(db, model, ids):
    return set(db.scalars(select(model.id).where(model.id.in_(ids), is_test_identity(model)))) if ids else set()


def write_classification(db, row, enabled):
    """Change a scoped record's flag and return the prior state for auditing."""
    previous = is_test_identity(row, db)
    if previous == enabled:
        return previous
    target = _TARGET[type(row)]
    if enabled:
        db.execute(insert(m.TestClassification).values({target.key: row.id}))
    else:
        db.execute(delete(m.TestClassification).where(target == row.id))
    return previous
