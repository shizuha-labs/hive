"""PLAT-14281: the deferred-wake coordinator fixes.

The connect-wake DEFER promises "reconcile grants when a slot frees". The
pre-fix passes armed a registry entry when a wake could not be granted
immediately but (a) no grant or revoke boundary consumed it, (b) the
reconcile backstop freed slots without firing the event-path reconcile, and
(c) a lease revoke could strip a seat that still holds assigned work (TTL
revoke ~20-30m post-grant mid-work — scale-down events landed verbatim on
the card). Together those left a work-holding seat at replicas=0 while the
stale entry aged into the 24h rot bound and re-fired as a page about
starvation that no longer existed.

Durable surface (Hive coordinator):

1. every grant/revoke boundary consumes the deferred-wake registry entry
   (release primitive clears every projected wake spelling of the seat);
2. flip-on-slot-free reconciliation fires when the backstop tick ended
   with net capacity instead of waiting for the sweep cadence;
3. assigned work does not block rotation. A wide keep-fence failed
   the idle-rotation contract (quiet holders with ready work must
   yield). Max-hold and idle handoff still revoke.
"""

from __future__ import annotations

from unittest import mock

from django.test import TestCase

from fleet import model_lease, wake_defers
from fleet.model_lease import decide_lease
from fleet.wake_defers import outstanding_wake_defers

NOW = 1_000_000.0


def _member(username='ryo', email='ryo@shizuha.com'):
    return model_lease.PoolMember(username=username, email=email,
                                  teams=('engineering',), last_held_at=0.0)


def _pool():
    """Holder plus a non-holder waiter.

    Rotation only fires when someone who is not already holding is waiting
    (``others_waiting``). A fixture whose only member is the holder hits
    "nobody is waiting" and keeps — that is not a rotation case.
    """
    return [_member('ryo'), _member('scout', email='scout@shizuha.com')]


def _holder(principal='agent-ryo', held_for_s=2_500.0, idle_for_s=1_800.0,
            lease_id='lease-1'):
    return {'principal': principal, 'held_for_s': held_for_s,
            'idle_for_s': idle_for_s, 'lease_id': lease_id}


class AssignedWorkDoesNotBlockRotationTests(TestCase):
    """Assigned work does not override max-hold or idle rotation.

    The wide fence (keep every assigned holder) failed the existing
    idle-rotation tests: a quiet holder with ready work must still
    yield. Consume-on-release and flip-on-slot-free are the stall fix.
    """

    def test_assigned_work_does_not_block_max_hold_rotation(self):
        # Max-hold is the parked-seat fairness bound. A quiet assigned
        # holder past that bound still yields to a waiter.
        decision = decide_lease(
            now=NOW, members=_pool(), wants={'ryo', 'scout'}, current=_holder(),
            min_hold_seconds=1_800.0, max_hold_seconds=2_400.0,
            idle_release_seconds=900.0, running={'ryo', 'scout'},
            personal={'ryo', 'scout'}, assigned={'ryo'}, reserved=set(),
        )
        self.assertEqual(decision.action, 'revoke')
        self.assertIn('max hold', decision.reason)

    def test_drained_quiet_holder_still_rotates(self):
        # Past min-hold, idle, no assigned work, a waiter is waiting.
        decision = decide_lease(
            now=NOW, members=_pool(), wants={'ryo', 'scout'}, current=_holder(),
            min_hold_seconds=1_800.0, max_hold_seconds=5_400.0,
            idle_release_seconds=900.0, running={'ryo', 'scout'},
            personal={'scout'}, assigned=set(), reserved=set(),
        )
        self.assertEqual(decision.action, 'revoke')

    def test_drained_max_hold_holder_still_rotates(self):
        decision = decide_lease(
            now=NOW, members=_pool(), wants={'ryo', 'scout'}, current=_holder(),
            min_hold_seconds=1_800.0, max_hold_seconds=2_400.0,
            idle_release_seconds=900.0, running={'ryo', 'scout'},
            personal={'scout'}, assigned=set(), reserved=set(),
        )
        self.assertEqual(decision.action, 'revoke')
        self.assertIn('max hold', decision.reason)


class ReleaseConsumesDeferredWakeTests(TestCase):
    """Consume-on-revoke: the release primitive clears the seat's clock."""

    def setUp(self):
        wake_defers._save({'defers': {}})

    def tearDown(self):
        wake_defers._save({'defers': {}})

    def test_release_clears_every_projected_wake_spelling(self):
        for key in ('ryo', 'ryo@shizuha.com', 'ryo@agents.shizuha.io'):
            wake_defers.record_wake_defer(key, reason='connect_dm', now=NOW - 600)
        with mock.patch('fleet.model_lease.CortexLeaseClient.yield_homes',
                               return_value=True), \
             mock.patch('fleet.model_lease.CortexLeaseClient.board',
                               return_value={'holders': [_holder()]}), \
             mock.patch('fleet.model_lease.CortexLeaseClient.revoke',
                               return_value=True), \
             mock.patch('fleet.wake_defers.reconcile_deferred_wakes'):
            model_lease.release_leases_for_agent('ryo', reason='agent stopped')
        self.assertEqual(outstanding_wake_defers(now=NOW), {})

    def test_no_release_leaves_the_registry_alone(self):
        # yield_homes False and an unreadable board: nothing was released,
        # so the deferral clock must stay. A successful yield is itself a
        # release (it frees the KV home) and does consume the clock.
        wake_defers.record_wake_defer('ryo', reason='connect_dm', now=NOW - 600)
        with mock.patch('fleet.model_lease.CortexLeaseClient.yield_homes',
                               return_value=False), \
             mock.patch('fleet.model_lease.CortexLeaseClient.board',
                               return_value=None):
            model_lease.release_leases_for_agent('ryo', reason='agent stopped')
        self.assertEqual(outstanding_wake_defers(now=NOW), {'ryo': NOW - 600})
