"""HIVE-671: fail-closed personal-agent connectivity lifecycle."""
from __future__ import annotations

from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, override_settings

from fleet.personal_agents import (
    PersonalAgentConnectivityError,
    resolve_agent_user_id,
    wire_personal_agent_connectivity,
    revoke_personal_agent_connectivity,
    _owner_personal_org_id,
    _connectivity_operation_id,
    _client_message_id,
    _signed_service_headers,
    _RECEIPT_KEY,
)


def _agent(**kwargs):
    a = MagicMock()
    a.id = kwargs.get('id', 'agent-uuid-1')
    a.pk = a.id
    a.owner_id = kwargs.get('owner_id', 42)
    a.identity_user_id = kwargs.get('identity_user_id', 74)
    a.agent_username = kwargs.get('agent_username', 'shizuha-42')
    a.display_name = kwargs.get('display_name', 'Shizuha')
    a.status = kwargs.get('status', 'running')
    a.pending_config = kwargs.get('pending_config', {})
    return a


class ResolveAgentUserIdTests(SimpleTestCase):
    def test_uses_exact_identity_binding(self):
        self.assertEqual(resolve_agent_user_id(_agent(identity_user_id=99)), 99)

    def test_no_username_fallback(self):
        with patch('fleet.personal_agents._rq.get') as get:
            self.assertIsNone(resolve_agent_user_id(_agent(identity_user_id=None)))
            get.assert_not_called()


@override_settings(ADMIN_INTERNAL_SERVICE_TOKEN='hive-svc-token')
class SignedEnvelopeTests(SimpleTestCase):
    def test_envelope_has_signature_timestamp_nonce(self):
        h, body_bytes = _signed_service_headers(
            method='POST', path='/internal/x', body={'a': 1},
        )
        self.assertEqual(h['X-Internal-Service'], 'shizuha-hive')
        self.assertIsInstance(body_bytes, (bytes, bytearray))
        self.assertEqual(h['X-Internal-Service-Token'], 'hive-svc-token')
        self.assertEqual(h['X-Hive-Auth-Version'], 'v1')
        self.assertTrue(h['X-Hive-Timestamp'])
        self.assertTrue(h['X-Hive-Nonce'])
        self.assertTrue(h['X-Hive-Body-SHA256'])
        self.assertTrue(h['X-Hive-Signature'])
        self.assertEqual(len(h['X-Hive-Signature']), 64)

    def test_missing_token_denied(self):
        with override_settings(ADMIN_INTERNAL_SERVICE_TOKEN='', INTERNAL_SERVICE_TOKEN=''):
            with self.assertRaises(PersonalAgentConnectivityError) as ctx:
                _signed_service_headers(method='GET', path='/', body=None)
            self.assertEqual(ctx.exception.code, 'missing_service_token')


@override_settings(ADMIN_INTERNAL_SERVICE_TOKEN='hive-svc-token')
class WireConnectivityTests(SimpleTestCase):
    def test_owner_agent_mismatch_denied(self):
        with self.assertRaises(PersonalAgentConnectivityError) as ctx:
            wire_personal_agent_connectivity(1, _agent(owner_id=2, identity_user_id=9))
        self.assertEqual(ctx.exception.code, 'owner_agent_mismatch')

    def test_get_path_mutate_false_no_writes(self):
        with patch('fleet.personal_agents._rq.post') as post, \
             patch('fleet.personal_agents._rq.get') as get:
            uid = wire_personal_agent_connectivity(
                42, _agent(identity_user_id=74), mutate=False,
            )
            self.assertEqual(uid, 74)
            post.assert_not_called()
            get.assert_not_called()

    @patch('fleet.personal_agents._save_receipt')
    @patch('fleet.personal_agents._load_receipt', return_value={})
    @patch('fleet.personal_agents._owner_personal_org_id', return_value=7)
    @patch('fleet.personal_agents._rq.post')
    def test_happy_path_signed_and_phased(self, post, _org, _load, _save):
        mem = MagicMock(status_code=201, content=b'{}')
        mem.json.return_value = {}
        bind = MagicMock(status_code=200, content=b'{"org_id":7}')
        bind.json.return_value = {'org_id': 7}
        conn = MagicMock(status_code=201, content=b'{"message_id":"m1"}')
        conn.json.return_value = {'message_id': 'm1'}
        post.side_effect = [mem, bind, conn]
        uid = wire_personal_agent_connectivity(42, _agent(identity_user_id=74), mutate=True)
        self.assertEqual(uid, 74)
        # membership → binding provision → connection create
        self.assertEqual(post.call_count, 3)
        paths = []
        for call in post.call_args_list:
            headers = call.kwargs.get('headers')
            self.assertEqual(headers.get('X-Internal-Service'), 'shizuha-hive')
            self.assertIn('X-Hive-Signature', headers)
            self.assertIn('X-Hive-Nonce', headers)
            url = call.args[0] if call.args else call.kwargs.get('url', '')
            paths.append(str(url))
        self.assertTrue(any('provision' in u for u in paths), paths)
        self.assertTrue(any(u.rstrip('/').endswith('agent-connection') or u.endswith('agent-connection/') for u in paths), paths)
        self.assertTrue(_save.called)

    @patch('fleet.personal_agents._save_receipt')
    @patch('fleet.personal_agents._load_receipt', return_value={})
    @patch('fleet.personal_agents._owner_personal_org_id', return_value=7)
    @patch('fleet.personal_agents._rq.post')
    def test_empty_409_membership_not_trusted(self, post, _org, _load, _save):
        mem = MagicMock(status_code=409, content=b'')
        mem.json.side_effect = Exception('empty')
        post.side_effect = [mem]
        with self.assertRaises(PersonalAgentConnectivityError) as ctx:
            wire_personal_agent_connectivity(42, _agent(), mutate=True)
        self.assertEqual(ctx.exception.code, 'membership_conflict_unproven')

    def test_operation_id_stable(self):
        a = _connectivity_operation_id(42, 'aid', 74, 7)
        self.assertEqual(a, _connectivity_operation_id(42, 'aid', 74, 7))
        self.assertEqual(_client_message_id(a), _client_message_id(a))


@override_settings(ADMIN_INTERNAL_SERVICE_TOKEN='hive-svc-token')
class RevokeTests(SimpleTestCase):
    @patch('fleet.personal_agents._save_receipt')
    @patch('fleet.personal_agents._load_receipt', return_value={'operation_id': 'op1'})
    @patch('fleet.personal_agents._rq.post')
    def test_revoke_requires_2xx(self, post, _load, _save):
        post.return_value = MagicMock(status_code=200, content=b'{}')
        self.assertTrue(revoke_personal_agent_connectivity(42, _agent()))
        post.return_value = MagicMock(status_code=500, content=b'err')
        self.assertFalse(revoke_personal_agent_connectivity(42, _agent()))

    def test_revoke_unbound_is_success(self):
        self.assertTrue(
            revoke_personal_agent_connectivity(42, _agent(identity_user_id=None)),
        )

    @patch('fleet.personal_agents._owner_personal_org_id', return_value=7)
    @patch('fleet.personal_agents._save_receipt')
    @patch('fleet.personal_agents._load_receipt')
    @patch('fleet.personal_agents._rq.post')
    def test_revoke_then_delayed_wire_refuses_resurrection(
        self, post, load, save, _org,
    ):
        """Mirror the production revoke -> delayed wire caller sequence."""
        state = {'receipt': {'operation_id': 'op1'}}
        load.side_effect = lambda _agent: dict(state['receipt'])
        save.side_effect = lambda _agent, receipt: state.update(
            receipt=dict(receipt),
        )
        post.return_value = MagicMock(status_code=200, content=b'{}')

        agent = _agent()
        self.assertTrue(revoke_personal_agent_connectivity(42, agent))
        self.assertEqual(state['receipt']['terminal'], 'revoked')

        with self.assertRaises(PersonalAgentConnectivityError) as ctx:
            wire_personal_agent_connectivity(42, agent)
        self.assertEqual(ctx.exception.code, 'connectivity_revoked')


@override_settings(ADMIN_INTERNAL_SERVICE_TOKEN='hive-svc-token')
class MembershipRevokeTests(SimpleTestCase):
    @patch('fleet.personal_agents._save_receipt')
    @patch('fleet.personal_agents._load_receipt')
    @patch('fleet.personal_agents._rq.delete')
    @patch('fleet.personal_agents._rq.post')
    def test_revoke_also_removes_owned_membership(self, post, delete, load, save):
        load.return_value = {
            'operation_id': 'op1',
            'org_id': 7,
            'phases': {'membership': 'done'},
            'membership_http': 201,
            'membership_created_by_hive': True,
        }
        post.return_value = MagicMock(status_code=200, content=b'{}')
        delete.return_value = MagicMock(status_code=204, content=b'')
        self.assertTrue(revoke_personal_agent_connectivity(42, _agent()))
        self.assertTrue(delete.called)
        # Second call short-circuits after membership_revoked phase
        load.return_value = {
            'operation_id': 'op1',
            'org_id': 7,
            'phases': {
                'membership': 'done',
                'revoked': 'done',
                'membership_revoked': 'done',
            },
        }
        post.reset_mock(); delete.reset_mock()
        self.assertTrue(revoke_personal_agent_connectivity(42, _agent()))
        post.assert_not_called()
        delete.assert_not_called()

    @patch('fleet.personal_agents._save_receipt')
    @patch('fleet.personal_agents._load_receipt', return_value={'operation_id': 'op1'})
    @patch('fleet.personal_agents._rq.post')
    def test_revoke_without_membership_phase_skips_admin(self, post, load, save):
        post.return_value = MagicMock(status_code=200, content=b'{}')
        with patch('fleet.personal_agents._rq.delete') as delete:
            self.assertTrue(revoke_personal_agent_connectivity(42, _agent()))
            delete.assert_not_called()


class ReceiptMergeTests(SimpleTestCase):
    def test_merge_receipts_sticky_membership_true(self):
        from fleet.personal_agents import _merge_receipts
        base = {
            'operation_id': 'op1',
            'phases': {'membership': 'done'},
            'membership_created_by_hive': True,
            'receipt_generation': 1,
        }
        loser = {
            'operation_id': 'op1',
            'phases': {'membership': 'done'},
            'membership_created_by_hive': False,
        }
        merged = _merge_receipts(base, loser)
        self.assertTrue(merged['membership_created_by_hive'])
        self.assertEqual(merged['phases']['membership'], 'done')
        self.assertGreaterEqual(merged['receipt_generation'], 2)

    def test_merge_receipts_terminal_sticky(self):
        from fleet.personal_agents import _merge_receipts
        base = {'operation_id': 'op1', 'terminal': 'revoked', 'phases': {'revoked': 'done'}}
        inc = {'operation_id': 'op1', 'phases': {'connect': 'done'}}
        merged = _merge_receipts(base, inc)
        self.assertEqual(merged['terminal'], 'revoked')
        self.assertEqual(merged['phases']['revoked'], 'done')
