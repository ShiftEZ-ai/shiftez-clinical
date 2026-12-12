"""Choosing a duty to swap checks 150 colleagues whose return duties share one time without re-checking every peer."""
import time

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import swaps
from packages.domain import validation
from tests.swap_picker_support import ALWAYS_BLOCKED, DUTY_ONE_BLOCKED, ZOE, seed_department_swap_fixture
from tests.test_performance_budget import python_budget


@pytest.fixture
def picker(h, monkeypatch):
    fixture = seed_department_swap_fixture(h)
    setups = []
    real = validation.validate_session_setup

    def counted(data, shift, *args, **kwargs):
        setups.append(shift['id'])
        return real(data, shift, *args, **kwargs)

    monkeypatch.setattr(validation, 'validate_session_setup', counted)
    h.get('staff', f"/api/swaps/options?assignment_id={fixture['duty2_id']}&kind=exchange")  # warm the app
    setups.clear()
    started = time.process_time()
    result = h.get('staff', f"/api/swaps/options?assignment_id={fixture['duty1_id']}&kind=exchange")
    elapsed = time.process_time() - started
    return fixture, result, setups, elapsed


def test_colleague_eligibility_reuses_unchanged_peer_checks_with_the_same_answers(h, picker):
    fixture, result, setups, _ = picker
    names = {pid: name for name, pid in fixture['by_name'].items()}
    recipients = result['recipients']
    assert len(recipients) == 149
    assert {names.get(r['id']) for r in recipients if not r['eligible']} == {ALWAYS_BLOCKED, DUTY_ONE_BLOCKED}
    assert all(r['findings'] for r in recipients if not r['eligible'])
    # Each colleague's swap re-checks its own two duties; the 147 peers at the return time are checked once.
    assert len(setups) < 10 * len(recipients), len(setups)
    with transaction(h.app.state.engine) as db:
        offered = db.get(m.Shift, db.get(m.Assignment, fixture['duty1_id']).shift_id)
        publication = db.scalar(select(m.Publication).where(m.Publication.workspace_id == offered.workspace_id,
                                                            m.Publication.current.is_(True)))
        shared = swaps.Eligibility(db, publication, audience=True)
        answers = {r['id']: shared.recipient(fixture['duty1_id'], r['id'], kind='exchange') for r in recipients}
        alone = swaps.Eligibility(db, publication, audience=True)
        # The last colleagues reuse the most peer checks; each must match a check that reuses none.
        sample = [r['id'] for r in recipients[-10:]] + [fixture['by_name'][n] for n in (ZOE, DUTY_ONE_BLOCKED, ALWAYS_BLOCKED)]
        for pid in sample:
            alone.peer_checks.clear()
            assert alone.recipient(fixture['duty1_id'], pid, kind='exchange') == answers[pid], names.get(pid)
    assert {pid for pid, answer in answers.items() if answer['eligible']} == {r['id'] for r in recipients if r['eligible']}


@pytest.mark.cpu_budget
def test_colleague_eligibility_cpu_budget(picker):
    *_, elapsed = picker
    assert elapsed < python_budget(3), elapsed
