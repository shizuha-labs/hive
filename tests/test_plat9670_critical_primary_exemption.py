"""PLAT-9670 fix leg 1 — critical-primary demand fence in the KV-residency lease paths.

A page-fenced critical primary (the ShizuhaCriticalAgentDown set) owning
personal in_progress/in_review assignments must not be scaled off when KV
residency is TTL-protected: the worthiness signal already existed
(`assigned_tasks` via ``_actionable_buckets_for_personal_keep``), the
residency paths simply ignored demand when the pool was full (the live
shion face: 6 assigned in_progress tasks, desired=0, no automated wake).
"""
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from fleet.model_lease import (
    PoolMember,
    critical_primary_agents,
    critical_primary_demand_holders,
    reconcile_model_lease,
)


class _NoCache:
    """Deterministic tick cache: nothing cached, nothing persisted."""

    def get(self, key):
        return None

    def set(self, *args, **kwargs):
        pass


def _config(model='GLM-5.3-Flash', members=('holder-a', 'holder-b', 'shion')):
    return [{
        'model_id': model, 'enabled': True, 'members': list(members),
        'max_holders': 2, 'min_hold_seconds': 300, 'max_hold_seconds': 3600,
        'idle_release_seconds': 900,
    }]


def _agent(name, **extra):
    row = {
        'id': f'id-{name}', 'agent_username': name, 'username': name,
        'email': f'{name}@shizuha.com', 'model': 'GLM-5.3-Flash',
        'effective_model': 'GLM-5.3-Flash', 'enabled': False,
        'status': 'hibernated',
    }
    row.update(extra)
    return row


def _board():
    return {
        'model': 'GLM-5.3-Flash', 'leased': True,
        'max_holders': 2, 'admission_capacity': 2,
        'holders': [
            {'principal': 'agent-holder-a', 'lease_id': 'l-a', 'held_for_s': 10, 'idle_for_s': 5},
            {'principal': 'agent-holder-b', 'lease_id': 'l-b', 'held_for_s': 10, 'idle_for_s': 5},
        ],
        'residency': {
            'full': True,
            'principals': ['agent-holder-a', 'agent-holder-b'],
            'grantable': 0,
        },
        'governed_principals': ['agent-holder-a', 'agent-holder-b', 'agent-shion'],
        'eligible_principals': ['agent-holder-a', 'agent-holder-b'],
    }


class ParsingTests(SimpleTestCase):
    def test_string_parsing_strips_and_dedupes(self):
        with override_settings(HIVE_CRITICAL_PRIMARY_AGENTS=' shion, ICHI ,shion '):
            self.assertEqual(critical_primary_agents(), {'shion', 'ichi'})

    def test_list_form_accepted(self):
        with override_settings(HIVE_CRITICAL_PRIMARY_AGENTS=['shion', '']):
            self.assertEqual(critical_primary_agents(), {'shion'})

    def test_unset_is_empty(self):
        self.assertEqual(critical_primary_agents(), set())


class DemandFenceUnitTests(SimpleTestCase):
    BUCKETS = ('ready', 'open', 'todo', 'needs_triage', 'in_progress', 'in_review')

    def _members(self):
        return [
            PoolMember(username='holder-a', email='holder-a@shizuha.com', teams=(), last_held_at=0.0),
            PoolMember(username='holder-b', email='holder-b@shizuha.com', teams=(), last_held_at=0.0),
            PoolMember(username='shion', email='shion@shizuha.com', teams=('engineering',), last_held_at=0.0),
            PoolMember(username='idle-admin', email='idle-admin@shizuha.com', teams=('engineering',), last_held_at=0.0),
        ]

    def test_listed_seat_with_personal_wip_is_fenced(self):
        workload = {'shion@shizuha.com': {'in_progress': 2}}
        with override_settings(HIVE_CRITICAL_PRIMARY_AGENTS='shion'):
            fenced = critical_primary_demand_holders(
                members=self._members(),
                workload_by_email=workload,
                actionable_buckets=self.BUCKETS,
            )
        self.assertEqual(fenced, {'shion'})

    def test_listed_but_idle_seat_is_not_fenced(self):
        workload = {'shion@shizuha.com': {'in_progress': 2}}
        with override_settings(HIVE_CRITICAL_PRIMARY_AGENTS='shion, idle-admin'):
            fenced = critical_primary_demand_holders(
                members=self._members(),
                workload_by_email=workload,
                actionable_buckets=self.BUCKETS,
            )
        self.assertEqual(fenced, {'shion'})  # idle-admin listed but carries no cards

    def test_unlisted_seat_is_never_fenced(self):
        workload = {'shion@shizuha.com': {'in_progress': 2}}
        fenced = critical_primary_demand_holders(
            members=self._members(),
            workload_by_email=workload,
            actionable_buckets=self.BUCKETS,
        )
        self.assertEqual(fenced, set())

    def test_agents_shizuha_io_cards_match_shizuha_com_projection(self):
        members = [PoolMember(username='shion', email='shion@shizuha.com', teams=(), last_held_at=0.0)]
        workload = {'shion@agents.shizuha.io': {'in_progress': 1}}
        with override_settings(HIVE_CRITICAL_PRIMARY_AGENTS='shion'):
            fenced = critical_primary_demand_holders(
                members=members,
                workload_by_email=workload,
                actionable_buckets=self.BUCKETS,
            )
        self.assertEqual(fenced, {'shion'})


class ResidencyLeaseScaleHoldTests(SimpleTestCase):
    BUCKETS = ('ready', 'open', 'todo', 'needs_triage', 'in_progress', 'in_review')
    NOW = 1_000_000.0

    def _tick(self, *, workload, fence):
        rows = [
            _agent('holder-a', status='running', enabled=True),
            _agent('holder-b', status='running', enabled=True),
            _agent('shion', status='running', enabled=True, busy=True),
        ]
        client = _FakeClient()
        with override_settings(HIVE_CRITICAL_PRIMARY_AGENTS=fence), \
             patch('fleet.model_lease.cache', _NoCache()), \
             patch('fleet.model_lease.persist_retired_fleet_model_remaps', return_value=[]), \
             patch('fleet.model_lease.all_pool_configs', return_value=_config()):
            result = reconcile_model_lease(
                agents=rows,
                email_to_teams={
                    'shion@shizuha.com': {'engineering'},
                    'holder-a@shizuha.com': set(),
                    'holder-b@shizuha.com': set(),
                },
                workload_by_team={},
                actionable_buckets=self.BUCKETS,
                client=client, now=self.NOW, apply=False,
                workload_by_email=workload,
                unread_by_email={}, alerts_by_email={},
            )
        return result

    def test_fenced_busy_seat_survives_ttl_protected_residency(self):
        result = self._tick(workload={'shion@shizuha.com': {'in_progress': 2}}, fence='shion')
        self.assertIs(result['scale']['shion'], True)
        self.assertTrue(any(
            'SCALE hold' in line and 'agent-shion' in line and 'reason=critical_primary' in line
            for line in result['log']
        ), result['log'])

    def test_fenced_seat_without_cards_schedules_unchanged(self):
        result = self._tick(workload={'shion@shizuha.com': {}}, fence='shion')
        self.assertIs(result['scale']['shion'], False)

    def test_no_fence_replicates_the_shion_page(self):
        result = self._tick(workload={'shion@shizuha.com': {'in_progress': 2}}, fence='')
        self.assertIs(result['scale']['shion'], False)
        self.assertTrue(any(
            'SCALE off' in line and 'agent-shion' in line and 'reason=kv_residency_full' in line
            for line in result['log']
        ), result['log'])

    def test_quiet_member_is_still_scaled_off_under_the_fence(self):
        """The fence is demand-fenced, not keep-warm: a member without cards
        still schedules to zero even on a page-fenced pool."""
        rows = [
            _agent('holder-a', status='running', enabled=True),
            _agent('holder-b', status='running', enabled=True),
            _agent('shion', status='running', enabled=True, busy=True),
            _agent('waiter'),
        ]
        client = _FakeClient()
        with override_settings(HIVE_CRITICAL_PRIMARY_AGENTS='shion'), \
             patch('fleet.model_lease.cache', _NoCache()), \
             patch('fleet.model_lease.persist_retired_fleet_model_remaps', return_value=[]), \
             patch('fleet.model_lease.all_pool_configs', return_value=_config()):
            result = reconcile_model_lease(
                agents=rows,
                email_to_teams={
                    'shion@shizuha.com': {'engineering'},
                    'holder-a@shizuha.com': set(),
                    'holder-b@shizuha.com': set(),
                    'waiter@shizuha.com': set(),
                },
                workload_by_team={},
                actionable_buckets=self.BUCKETS,
                client=client, now=self.NOW, apply=False,
                workload_by_email={'shion@shizuha.com': {'in_progress': 2}},
                unread_by_email={}, alerts_by_email={},
            )
        self.assertIs(result['scale']['shion'], True)
        self.assertIs(result['scale']['waiter'], False)


class _FakeClient:
    """Tick surface: canned board plus the set_eligible/set_governed writes;
    board mutations (grant/revoke) only happen with apply=True."""

    def __init__(self, boards=None):
        self.boards = {'GLM-5.3-Flash': _board()} if boards is None else boards

    def board(self, model):
        return self.boards.get(model)

    def set_eligible(self, model, principals):
        return True

    def set_governed(self, model, principals):
        return True
