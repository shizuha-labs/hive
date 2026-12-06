"""Per-enabled-agent Grok provider/capacity Prometheus exposition."""
from __future__ import annotations

from django.conf import settings
from django.utils import timezone

from hive_platform.models import TokenEntry, TokenPool
from hive_platform.token_coordinator import quota_routing_eligible

from .models import FleetAgent


def _scopes_for(agent: FleetAgent) -> list[tuple[str, str]]:
    if agent.owner_id is not None:
        return [(TokenPool.OwnerKind.USER, str(agent.owner_id))]
    scopes = [(TokenPool.OwnerKind.ORG, TokenPool.ORG_OWNER_ID)]
    fleet_owner = str(getattr(settings, 'HIVE_FLEET_OWNER_USER_ID', '') or '').strip()
    if fleet_owner:
        scopes.insert(0, (TokenPool.OwnerKind.USER, fleet_owner))
    return scopes


def _enabled_grok_agents():
    enabled_statuses = (FleetAgent.Status.RUNNING, FleetAgent.Status.HIBERNATED)
    for agent in FleetAgent.objects.filter(
        status__in=enabled_statuses,
    ).order_by('agent_username'):
        method = str((agent.mcp_config or {}).get('execution_method') or '').strip()
        if method == 'grok_build':
            yield agent


def _has_routable_xai_capacity(agent: FleetAgent, *, now) -> bool:
    entries = (
        TokenEntry.objects
        .active_for_scopes(_scopes_for(agent), TokenPool.Provider.XAI, now=now)
        .select_related('pool')
    )
    return any(quota_routing_eligible(entry, now=now) for entry in entries)


def _live_deployment_names() -> set[str] | None:
    """Names of agent deployments, or None when the cluster cannot be read.

    None means "do not discriminate" so a kube outage does not relabel every
    seat as registry drift. An empty set means the census succeeded and no
    agent deployment exists.
    """
    try:
        from .provisioner import fleet_namespace, get_k8s_client
        _, apps, _ = get_k8s_client()
        items = apps.list_namespaced_deployment(
            fleet_namespace(), _request_timeout=(3, 5),
        ).items
    except Exception:
        return None
    return {
        item.metadata.name
        for item in items
        if item.metadata and str(item.metadata.name or '').startswith('agent-')
    }


def to_prometheus(*, now=None, deployment_names: set[str] | None = None) -> str:
    now = now or timezone.now()
    if deployment_names is None:
        deployment_names = _live_deployment_names()
    lines = [
        '# HELP shizuha_agent_provider_healthy Model provider reachable (1) or unavailable (0).',
        '# TYPE shizuha_agent_provider_healthy gauge',
        '# HELP shizuha_agent_capacity_unavailable Provider credential/quota capacity unavailable (1).',
        '# TYPE shizuha_agent_capacity_unavailable gauge',
        '# HELP hive_model_fallback_active Platform-managed model fallback armed for this seat (1) or not (0).',
        '# TYPE hive_model_fallback_active gauge',
        '# HELP shizuha_agent_registry_drift Seat has no matching deployment (1). Not a capacity signal.',
        '# TYPE shizuha_agent_registry_drift gauge',
    ]
    for agent in _enabled_grok_agents():
        labels = f'agent="{agent.agent_username}",backend="grok_build"'
        missing = (
            deployment_names is not None
            and agent.deployment_name not in deployment_names
        )
        if missing:
            lines.append(f'shizuha_agent_provider_healthy{{{labels}}} 0')
            lines.append(f'shizuha_agent_capacity_unavailable{{{labels}}} 0')
            lines.append(f'shizuha_agent_registry_drift{{{labels}}} 1')
        else:
            healthy = 1 if _has_routable_xai_capacity(agent, now=now) else 0
            lines.append(f'shizuha_agent_provider_healthy{{{labels}}} {healthy}')
            lines.append(f'shizuha_agent_capacity_unavailable{{{labels}}} {1 - healthy}')
            lines.append(f'shizuha_agent_registry_drift{{{labels}}} 0')
        # PLAT-13235: the platform-managed tail stays visible per seat even
        # when the seat has no deployment. Drift is not capacity, and it is
        # not a reason to hide the fallback chain.
        chain = [s for s in (agent.model_fallbacks or []) if isinstance(s, dict)]
        tail_model = str(chain[0].get('model') or '') if chain else ''
        fb_labels = (
            f'seat="{agent.agent_username}",from="{agent.model or ""}",to="{tail_model}"'
        )
        lines.append(f'hive_model_fallback_active{{{fb_labels}}} {1 if tail_model else 0}')
    return '\n'.join(lines) + '\n'
