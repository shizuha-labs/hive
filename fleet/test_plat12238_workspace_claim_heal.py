"""PLAT-12238 regression fixtures: out-of-band workspace-claim deletion.

Red-first semantics (pre-fix behaviour): a seat whose workspace claim was
deleted out-of-band wedged wake forever with the generic
``Runtime contract reconciliation failed ... at stage placement
(HTTP 404 Not Found); wake aborted before scale`` — nova carried it from
2026-09-01, nami from 2026-09-25, holding the QA tier at 1 running seat.

The fix has two legs, each pinned here:
  1. the placement read names the missing-claim state (typed
     PlacementUnavailable instead of a raw HTTP status), and
  2. the pre-wake convergence pass re-materializes the claim when no Pod is
     live (replicas == 0), evented as ``workspace_pvc_healed``.
"""
from types import SimpleNamespace
from unittest import mock

from django.test import TestCase
from kubernetes.client.rest import ApiException

from fleet import provisioner
from fleet.models import FleetAgent, FleetAgentEvent
from fleet.placement_contract import PlacementUnavailable, _workspace_claim_or_unavailable


def _api_error(status, reason):
    return ApiException(status=status, reason=reason)


def _deploy_with_pvc_workspace(claim_name='agent-nova-workspace'):
    return SimpleNamespace(
        spec=SimpleNamespace(
            replicas=0,
            template=SimpleNamespace(
                spec=SimpleNamespace(
                    volumes=[
                        SimpleNamespace(
                            name='workspace',
                            persistent_volume_claim=SimpleNamespace(claim_name=claim_name),
                        ),
                        SimpleNamespace(name='broker-sock', persistent_volume_claim=None),
                    ],
                ),
            ),
        ),
    )


class WorkspaceClaimTypedFailureTests(TestCase):
    def test_missing_claim_maps_to_typed_failure(self):
        core = mock.MagicMock()
        core.read_namespaced_persistent_volume_claim.side_effect = _api_error(404, 'Not Found')

        with self.assertRaises(PlacementUnavailable) as ctx:
            _workspace_claim_or_unavailable(core, 'agent-nova-workspace', 'shizuha-fleet')

        self.assertIn('agent-nova-workspace', str(ctx.exception))
        self.assertIn('missing', str(ctx.exception))

    def test_non_404_read_errors_are_rethrown_unmapped(self):
        core = mock.MagicMock()
        core.read_namespaced_persistent_volume_claim.side_effect = _api_error(503, 'Service Unavailable')

        with self.assertRaises(ApiException) as ctx:
            _workspace_claim_or_unavailable(core, 'agent-nova-workspace', 'shizuha-fleet')

        self.assertEqual(ctx.exception.status, 503)

    def test_healthy_claim_reads_through(self):
        core = mock.MagicMock()
        core.read_namespaced_persistent_volume_claim.return_value = SimpleNamespace(
            metadata=SimpleNamespace(uid='claim-uid'),
        )

        claim = _workspace_claim_or_unavailable(core, 'agent-nova-workspace', 'shizuha-fleet')

        self.assertEqual(claim.metadata.uid, 'claim-uid')


class MissingWorkspaceClaimHealTests(TestCase):
    def setUp(self):
        self.agent = FleetAgent.objects.create(
            agent_username='nova',
            agent_id='nova-runtime-id',
            display_name='Nova',
            status=FleetAgent.Status.STOPPED,
            image='registry/shizuha-agent-runtime:current',
        )

    @mock.patch('fleet.provisioner._create_workspace_pvc')
    def test_heal_rematerializes_missing_claim_and_events(self, create_pvc):
        core = mock.MagicMock()
        core.read_namespaced_persistent_volume_claim.side_effect = _api_error(404, 'Not Found')
        deploy = _deploy_with_pvc_workspace()

        self.assertTrue(provisioner._heal_missing_workspace_claim(core, self.agent, 'shizuha-fleet', deploy))

        create_pvc.assert_called_once_with(core, 'shizuha-fleet', self.agent)
        event = FleetAgentEvent.objects.get(agent=self.agent, event_type='workspace_pvc_healed')
        self.assertIn('agent-nova-workspace', event.message)

    @mock.patch('fleet.provisioner._create_workspace_pvc')
    def test_healthy_bind_is_a_no_write_no_op(self, create_pvc):
        core = mock.MagicMock()
        core.read_namespaced_persistent_volume_claim.return_value = SimpleNamespace(
            metadata=SimpleNamespace(uid='claim-uid'),
        )
        deploy = _deploy_with_pvc_workspace()

        self.assertFalse(provisioner._heal_missing_workspace_claim(core, self.agent, 'shizuha-fleet', deploy))

        create_pvc.assert_not_called()
        self.assertFalse(
            FleetAgentEvent.objects.filter(agent=self.agent, event_type='workspace_pvc_healed').exists(),
        )

    @mock.patch('fleet.provisioner._create_workspace_pvc')
    def test_emptydir_workspace_is_never_healed(self, create_pvc):
        deploy = SimpleNamespace(
            spec=SimpleNamespace(
                replicas=0,
                template=SimpleNamespace(
                    spec=SimpleNamespace(volumes=[SimpleNamespace(name='workspace', persistent_volume_claim=None)]),
                ),
            ),
        )
        core = mock.MagicMock()

        self.assertFalse(provisioner._heal_missing_workspace_claim(core, self.agent, 'shizuha-fleet', deploy))

        create_pvc.assert_not_called()
        core.read_namespaced_persistent_volume_claim.assert_not_called()

    @mock.patch('fleet.provisioner._create_workspace_pvc')
    def test_foreign_workspace_claim_is_never_healed(self, create_pvc):
        # A shared/foreign claim name is not the Hive identity claim that
        # _create_workspace_pvc would materialize; heal must not write.
        core = mock.MagicMock()
        core.read_namespaced_persistent_volume_claim.side_effect = _api_error(404, 'Not Found')
        deploy = _deploy_with_pvc_workspace(claim_name='shared-team-workspace')

        self.assertFalse(provisioner._heal_missing_workspace_claim(core, self.agent, 'shizuha-fleet', deploy))

        create_pvc.assert_not_called()
        core.read_namespaced_persistent_volume_claim.assert_not_called()

    @mock.patch('fleet.provisioner._create_workspace_pvc')
    def test_only_the_workspace_volume_is_considered(self, create_pvc):
        # A non-workspace PVC listed first must not be mistaken for the workspace.
        deploy = _deploy_with_pvc_workspace()
        deploy.spec.template.spec.volumes.insert(0, SimpleNamespace(
            name='browser-cache',
            persistent_volume_claim=SimpleNamespace(claim_name='agent-nova-browser'),
        ))
        core = mock.MagicMock()
        core.read_namespaced_persistent_volume_claim.side_effect = _api_error(404, 'Not Found')

        self.assertTrue(provisioner._heal_missing_workspace_claim(core, self.agent, 'shizuha-fleet', deploy))

        core.read_namespaced_persistent_volume_claim.assert_called_once()
        self.assertEqual(core.read_namespaced_persistent_volume_claim.call_args.args[0], 'agent-nova-workspace')
        create_pvc.assert_called_once_with(core, 'shizuha-fleet', self.agent)
