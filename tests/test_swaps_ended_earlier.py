"""One notice, once, for swaps that an earlier release ended without a word when another change was published."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from sqlalchemy import func, select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import published_changes
from apps.worker import main as worker
from .clock_support import freeze_clock
from .test_agreed_swap_continuation import agree, begins, expiry, notices, sign_ins_stay, third_duty, unrelated_change  # noqa: F401
from .test_open_offer_continuation import change_published_by_a_person, give, published_shifts
from .test_open_swaps import (_base_source_pair, _open_swaps_pg_pool, _open_swaps_sqlite_pool, audience_ready, both, h, payload,  # noqa: F401
                              pg)
from .test_staff_swaps import fixed_clock  # noqa: F401
from .governance_support import transition
from .unit_seed import fast_publish, fast_shift, fast_workspace

PEOPLE = ('staff', 'staff_two')


@pytest.fixture
def ended(monkeypatch):
    """Build a swap and publish something else as an earlier release did: the swap keeps its row and nobody hears of it."""
    def build(h, *, kind='exchange', publish=unrelated_change):  # noqa: F811
        publication, first, second, _ = _base_source_pair(h)
        row = agree(h, publication, first, second, kind)
        audience_ready(h)
        with monkeypatch.context() as earlier:
            earlier.setattr(published_changes, 'continue_swaps', lambda *_args: None)
            latest = publish(h, publication)
        audience_ready(h)
        return row, latest
    return build


def look(h):  # noqa: F811
    """A worker that started long enough ago."""
    worker._ended_earlier_due[h.app.state.engine] = 0
    told = worker.tell_swaps_ended_earlier(h.app.state.engine)
    with transaction(h.app.state.engine, write=True) as db:
        worker.dispatch_batch(db)
    return told


def told(h, role):  # noqa: F811
    return [item for item in notices(h, role) if 'ended when the rota changed' in item['title']]


@pytest.mark.parametrize('kind', ['exchange', 'give'])
def test_both_people_hear_it_once_and_nobody_else(both, ended, kind):  # noqa: F811
    h = both  # noqa: F811
    row, latest = ended(h, kind=kind)

    def stored():
        with transaction(h.app.state.engine) as db:
            swap = db.get(m.SwapRequest, row['id'])
            return swap.status, swap.revision, db.scalar(select(func.count()).select_from(m.SwapRequest)), db.scalar(
                select(func.count()).select_from(m.SwapEvent).where(m.SwapEvent.swap_id == row['id']))
    before = stored()
    assert look(h) == 2 and look(h) == 0  # the second look is a worker after a restart
    assert stored() == before
    for role in PEOPLE:
        notice, = told(h, role)
        assert notice['title'] == 'A swap ended when the rota changed'
        assert 'If you still want it, offer it again.' in notice['message']
        own = next(shift for shift in sorted(published_shifts(h, latest), key=lambda shift: shift['start'])
                   if shift['participants'][0]['person_id'] == h.seed['people'][0 if role == 'staff' or kind == 'give' else 1])
        assert notice['link']['shift_id'] == own['id'] and notice['link']['duty_date'] == own['start'][:10]
    assert [told(h, role) for role in ('approver', 'coordinator', 'staff_three')] == [[], [], []]


def test_the_notice_waits_until_no_earlier_release_can_run_beside_this_worker(h, ended, monkeypatch):  # noqa: F811
    ended(h)
    engine = h.app.state.engine
    worker._ended_earlier_due.pop(engine, None)
    assert worker.tell_swaps_ended_earlier(engine) == 0
    now = worker.time.monotonic()
    monkeypatch.setattr(worker.time, 'monotonic', lambda: now + worker.ENDED_EARLIER_SECONDS + 1)
    assert worker.tell_swaps_ended_earlier(engine) == 2
    assert worker._ended_earlier_due[engine] is None


@pytest.mark.postgres
def test_two_workers_send_it_once(pg, ended):  # noqa: F811
    ended(pg)
    engine = pg.app.state.engine
    with transaction(engine) as db:
        found = published_changes.ended_earlier(db, pg.seed['organisation_id'])

    def tell(_):
        with transaction(engine, write=True) as db:
            return sum(published_changes.tell_ended_earlier(db, *key, entries) for key, entries in found.items())
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(tell, range(2))) == [0, 2]
    with transaction(engine) as db:
        assert db.scalar(select(func.count()).select_from(m.Outbox).where(m.Outbox.event_key.like('swap-ended-earlier:%'))) == 2


def test_several_swaps_of_one_person_are_one_notice(h, ended):  # noqa: F811
    def publish(h, publication):  # noqa: F811
        # The third person gives their duty to the first one: a second swap under way, ended by the same publication.
        row = give(h, publication, third_duty(h, publication), 'staff_three', h.seed['people'][0])
        transition(h, transition(h, row, 'accept')['swap'], 'confirm', 'staff_three')
        second = sorted(published_shifts(h, publication), key=lambda shift: shift['start'])[1]
        staged = h.command('coordinator', 'publication.change', {'kind': 'add', 'shift_id': second['id'], 'person_id': h.seed['people'][2],
                                                                'reason': 'A second person helps'}, target=publication)
        sent = h.command('coordinator', 'publication.changes.submit', {'reason': 'Review'}, target=publication,
                         revision=staged['workspace']['revision'])
        return h.lifecycle(h.lifecycle(sent['workspace'], 'approve', 'approver')['workspace'], 'publish')['publication_id']
    ended(h, publish=publish)
    assert look(h) == 3
    notice, = told(h, 'staff')
    assert notice['title'] == '2 swaps ended when the rota changed' and notice['message'].count('2026') == 2
    assert [len(told(h, role)) for role in ('staff_two', 'staff_three')] == [1, 1]


def _offered_since(h, monkeypatch, latest):  # noqa: F811
    duty = min(published_shifts(h, latest), key=lambda shift: shift['start'])['participants'][0]['id']
    transition(h, give(h, latest, duty, recipient=h.seed['people'][2]), 'withdraw')


def _held_by_somebody_else(h, monkeypatch, latest):  # noqa: F811
    duty = min(published_shifts(h, latest), key=lambda shift: shift['start'])['participants'][0]['id']
    change_published_by_a_person(h, latest, duty)


def _access_lost(h, monkeypatch, latest):  # noqa: F811
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Identity, h.seed['identities']['staff_two']).disabled = True


def _duty_begun(h, monkeypatch, latest):  # noqa: F811
    duties = [shift['participants'][0]['id'] for shift in published_shifts(h, latest)]
    later = begins(h, *duties)
    freeze_clock(monkeypatch, lambda: later)


@pytest.mark.parametrize('since', [_offered_since, _held_by_somebody_else, _access_lost, _duty_begun],
                         ids=lambda f: f.__name__.strip('_'))
def test_no_notice_where_offering_it_again_makes_no_sense(h, ended, monkeypatch, since):  # noqa: F811
    _, latest = ended(h)
    since(h, monkeypatch, latest)
    assert look(h) == 0 and told(h, 'staff') == []


def test_no_notice_for_a_swap_whose_deadline_had_passed_before_the_change(h, ended, monkeypatch):  # noqa: F811
    def publish(h, publication):  # noqa: F811
        with transaction(h.app.state.engine) as db:
            swap_id = db.scalar(select(m.SwapRequest.id))
        later = expiry(h, swap_id) + timedelta(hours=1)
        freeze_clock(monkeypatch, lambda: later)
        return unrelated_change(h, publication)
    ended(h, publish=publish)
    assert look(h) == 0


def test_a_rota_in_the_place_of_an_archived_one_takes_over_no_swap_of_it(both, monkeypatch):  # noqa: F811
    """Such a rota names the archived one as its predecessor, as a change does, and can hold the very same duties (#5036)."""
    h = both  # noqa: F811
    publication, first, second, _ = _base_source_pair(h)
    row = agree(h, publication, first, second)
    audience_ready(h)
    with transaction(h.app.state.engine, write=True) as db:  # what publishing the new rota does to the archived one
        archived = db.get(m.Publication, publication)
        archived.current = False
        held = db.get(m.Workspace, archived.workspace_id)
        held.status, held.archived_at = 'superseded', m.now()
    people = h.seed['people']
    w = fast_workspace(h)
    for day, person in ((4, 0), (5, 1), (6, 2)):
        w = fast_shift(h, w, f'2026-10-{day:02}T08:00:00+02:00', f'2026-10-{day:02}T12:00:00+02:00', people=[people[person]])['workspace']
    with monkeypatch.context() as archive:
        archive.setattr(m.Publication, '__init__', lambda self, _init=m.Publication.__init__, **values: _init(
            self, **{**values, 'supersedes_id': publication}))
        latest = fast_publish(h, w)['publication_id']
    audience_ready(h)
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Publication, latest).supersedes_id == publication
        assert db.scalar(select(m.SwapRequest.id).where(m.SwapRequest.reopened_from_id == row['id'])) is None
        assert published_changes._current_version(db, publication) is None
    assert look(h) == 0 and [told(h, role) for role in PEOPLE] == [[], []]
