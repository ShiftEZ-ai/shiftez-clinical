"""Department affiliation and self/peer access for person-record reads."""
from apps.api.auth import person_access
from apps.api.errors import require


def require_person(db, actor, person_id, readers):
    require(actor.permits(*readers) or actor.person_id == person_id,
            'FORBIDDEN', 'Your current role does not permit reading this person record', 403)
    return person_access(db, actor, person_id)
