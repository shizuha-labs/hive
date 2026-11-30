"""PLAT-9670 fix leg 2 — connect-wake lifecycle miss defers LOUDLY when the
provisioner plane still owns the seat.

Mid-epoch roster projections have dropped seats the provisioner owns
("unknown_agent" for 8 seats ×3 passes), which LOST the starvation clock
exactly when the seat held urgent demand — nothing re-granted or woke on
demand. House rules preserved: operator intent (stopped/archived) still
wins; a policy-resumable row defers with the durable defer so the clock
is preserved.
"""
import os
from unittest import mock

from django.test import TestCase
from rest_framework.test import APIClient

URL = '/hive/api/v1/fleet/internal/connect-wake'
ENV = {'HIVE_CONNECT_WAKE_TOKEN': 'sekrit'}


class WakeEpochFenceTests(TestCase):
    def setUp(self):
        self.client = APIClient()

    def _post(self, **body):
        return self.client.post(
            URL, {'email': 'shion@shizuha.com', **body}, format='json',
            headers={'X-Hive-Wake-Token': 'sekrit'})

    def _row(self, status='hibernated'):
        from fleet.models import FleetAgent

        return FleetAgent.objects.create(
            agent_username='shion', agent_id='platform-uuid-shion',
            status=status,
        )

    def test_resumable_row_202_preserves_the_starvation_clock(self):
        from fleet.wake_defers import outstanding_wake_defers

        row = self._row()
        with mock.patch.dict(os.environ, ENV), \
             mock.patch('fleet.views.list_lifecycle_agents', return_value=[]):
            resp = self._post(reason='connect_dm:c-9670')
        self.assertEqual(resp.status_code, 202)
        self.assertEqual(resp.data['status'], 'epoch_waiting')
        self.assertIn(row.agent_username + '@shizuha.com', outstanding_wake_defers())

    def test_stopped_row_still_refuses_409(self):
        from fleet.wake_defers import outstanding_wake_defers

        self._row(status='stopped')
        with mock.patch.dict(os.environ, ENV), \
             mock.patch('fleet.views.list_lifecycle_agents', return_value=[]):
            resp = self._post()
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.data['status'], 'operator_stopped')
        self.assertEqual(outstanding_wake_defers(), {})

    def test_archived_row_still_refuses_409(self):
        from fleet.models import FleetAgentArchive
        from fleet.wake_defers import outstanding_wake_defers

        self._row()
        FleetAgentArchive.objects.create(agent_username='shion')
        with mock.patch.dict(os.environ, ENV), \
             mock.patch('fleet.views.list_lifecycle_agents', return_value=[]):
            resp = self._post()
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.data['status'], 'archived')
        self.assertEqual(outstanding_wake_defers(), {})

    def test_truly_gone_seat_still_404s(self):
        with mock.patch.dict(os.environ, ENV), \
             mock.patch('fleet.views.list_lifecycle_agents', return_value=[]):
            resp = self._post()
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(resp.data['status'], 'unknown_agent')

    def test_epoch_snapshot_hit_is_untouched(self):
        """A seat present in the epoch snapshot schedules byte-for-byte
        unchanged — the fence only covers the miss."""
        projected = {
            'id': 'id-shion', 'agent_username': 'shion', 'username': 'shion',
            'email': 'shion@shizuha.com', 'enabled': True, 'status': 'running',
        }
        with mock.patch.dict(os.environ, ENV), \
             mock.patch('fleet.views.list_lifecycle_agents', return_value=[projected]):
            resp = self._post()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['status'], 'already_running')
