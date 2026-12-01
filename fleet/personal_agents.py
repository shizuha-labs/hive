"""Owner-scoped personal Shizuha provisioning (HIVE-620/HIVE-644/HIVE-2131).

Operator 2026-07-12 ("un-fence now, harden later; give me my agents to talk
to"): this creates the FleetAgent row + its dedicated Shizuha ID identity AND
provisions a real runtime — a pod in the owner's OWN per-owner ISOLATED
namespace (``isolated=True``) — so the owner can chat with and manage their
agent today. Full owner-scoped sandbox hardening (gVisor/Kata + strict
per-tenant admission, HLD §15 / PLAT-4235) is deferred follow-up, not a
precondition. The provisioner's isolation gate still fail-closes a personal
agent that would land in the SHARED fleet namespace.
"""
from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace
import logging
import uuid

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from .models import (
    BASE_PLATFORM_EAGER_SKILLS,
    BASE_PLATFORM_SKILLS,
    FleetAgent,
    FleetAgentEvent,
)
from . import provisioner
from .provisioner import _generate_agent_password, _provision_platform_identity_details

_re_logger = logging.getLogger(__name__)


class PersonalShizuhaProvisionError(RuntimeError):
    """The logical row exists fail-closed, but its ID identity is incomplete."""


@dataclass(frozen=True)
class PersonalShizuhaEnsureResult:
    agent: FleetAgent
    created: bool
    identity_created: bool


def personal_shizuha_username(owner_id: int) -> str:
    try:
        owner = int(owner_id)
    except (TypeError, ValueError) as exc:
        raise ValueError('owner_id must be a positive integer subject') from exc
    if owner <= 0:
        raise ValueError('owner_id must be a positive integer subject')
    username = f'shizuha-{owner}'
    if len(username) > 47:
        raise ValueError('owner subject exceeds the FleetAgent DNS name budget')
    return username


# Operator 2026-08-05 banned garbage auto-spawns (testuser, scli-qa, liveqa,
# origin-ci, demo, fixture domains). 2026-08-19: every *real* human still gets
# one default, but staff / anyone who already owns a fleet agent (Hritik) is
# left alone.
_SKIP_EMAIL_SUFFIXES = (
    '@example.com', '@example.invalid', '@example.qa',
    '@agents.shizuha.io', '@services.shizuha.io',
    '@qa.invalid', '@qa.shizuha.local', '@qa-internal.shizuha.com',
    '@shizuha-test.local', '@shizuha-validation.test',
    '@test.shizuha.io', '@test.shizuha.com', '@test.shizuha.internal',
    '@shizuha.test', '@shizuha.local',
)
_SKIP_USERNAMES = frozenset({
    'testuser', 'testchat', 'scli-qa', 'liveqa', 'enaqa', 'origin-ci',
    'demo', 'system', 'metrics-exporter', 'buildscheck',
})
_SKIP_USERNAME_PREFIXES = (
    'qa', 'test', 'e2e_', 'cli_test', 'direct_test', 'claude_mcp',
    'ntsqa', 'id40', 'id65', 'id69', 'id70', 'drv', 'gpdemo', 'gp-demo',
    'goldenpath', 'mail-e2e', 'dojo', 'finqa', 'v4-', 'pls700', 'bks161',
    'kot90', 'kot93', 'hive676', 'qamkt', 'qamint', 'origin-ci', 'liveqa',
)
_SKIP_USERNAME_MARKERS = (
    '_qa', '-qa', 'qa_', 'qa-', 'test_agent', '_test_', '-test-',
)


def owner_already_has_fleet_agent(owner_id) -> bool:
    """True when this human already owns any non-deleted FleetAgent."""
    try:
        owner = int(owner_id)
    except (TypeError, ValueError):
        return False
    if owner <= 0:
        return False
    qs = (
        FleetAgent.objects
        .exclude(status=FleetAgent.Status.DELETED)
        .filter(owner_id=owner)
    )
    try:
        qs = qs.exclude(agent_username=personal_shizuha_username(owner))
    except ValueError:
        pass
    return qs.exists()


def looks_like_service_or_qa_account(username: str, email: str) -> bool:
    """Fixture / QA / service identities must never receive a default agent."""
    user = str(username or '').strip().lower()
    mail = str(email or '').strip().lower()
    if not user:
        return True
    if user in _SKIP_USERNAMES:
        return True
    if any(user.startswith(prefix) for prefix in _SKIP_USERNAME_PREFIXES):
        return True
    if any(marker in user for marker in _SKIP_USERNAME_MARKERS):
        return True
    if mail.endswith('qa@shizuha.com'):
        return True
    if 'scli-qa' in mail or '+qa@' in mail or '.qa@' in mail:
        return True
    if any(mail.endswith(suffix) for suffix in _SKIP_EMAIL_SUFFIXES):
        return True
    return False


def owner_record(
    *,
    owner_id,
    username: str,
    email: str = '',
    is_staff: bool = False,
    is_superuser: bool = False,
    is_agent: bool = False,
    account_type: str = 'human',
):
    """Build the user-like object eligibility + ensure accept from ID rows."""
    return SimpleNamespace(
        id=int(owner_id),
        username=str(username or ''),
        email=str(email or ''),
        is_staff=bool(is_staff),
        is_superuser=bool(is_superuser),
        is_agent=bool(is_agent),
        is_authenticated=True,
        profile=SimpleNamespace(account_type=str(account_type or 'human')),
    )


def owner_record_from_id_row(row: dict):
    data = row or {}
    profile = data.get('profile') or {}
    account_type = (
        data.get('account_type')
        or profile.get('account_type')
        or 'human'
    )
    return owner_record(
        owner_id=data.get('id'),
        username=data.get('username') or '',
        email=data.get('email') or '',
        is_staff=bool(data.get('is_staff')),
        is_superuser=bool(data.get('is_superuser')),
        is_agent=bool(data.get('is_agent')) or account_type == 'agent',
        account_type=account_type,
    )


def eligible_for_default_personal_agent(user) -> bool:
    """Humans get one isolated hibernated default. Staff, existing owners,
    agents, and test/service accounts do not (operator 2026-08-05 + 2026-08-19)."""
    if user is None or not getattr(user, 'is_authenticated', False):
        return False
    if getattr(user, 'is_staff', False) or getattr(user, 'is_superuser', False):
        return False
    if getattr(user, 'is_agent', False):
        return False
    username = str(getattr(user, 'username', '') or '').strip()
    email = str(getattr(user, 'email', '') or '').strip().lower()
    if looks_like_service_or_qa_account(username, email):
        return False
    if FleetAgent.objects.filter(agent_username=username).exists():
        return False
    profile = getattr(user, 'profile', None)
    account_type = getattr(profile, 'account_type', 'human') if profile is not None else 'human'
    if account_type == 'agent':
        return False
    owner_id = getattr(user, 'id', None)
    if owner_id and owner_already_has_fleet_agent(owner_id):
        return False
    return True


def get_personal_agent(owner_id: int):
    """Return the owner's non-deleted personal Shizuha, if one exists.

    PLAT-4235 ("users own fleets"): an owner may own a whole fleet, so the
    personal agent is identified by its canonical deterministic username
    (`shizuha-<owner_id>`), NOT by owner_id uniqueness (that constraint was
    dropped in migration 0030).
    """
    try:
        username = personal_shizuha_username(owner_id)
    except ValueError:
        return None
    return (
        FleetAgent.objects
        .exclude(status=FleetAgent.Status.DELETED)
        .filter(agent_username=username)
        .first()
    )


def _owner_daemon(owner_id):
    """The CONNECTED fleet daemon owned by this user, or None.

    Unified plane (operator 2026-07-13): a user's agents — the personal Shizuha
    included — run under that user's fleet daemon, exactly like every other
    agent. No daemon (or a daemon without a control endpoint) falls back to the
    legacy isolated-namespace provisioner until per-user daemons roll out.
    """
    from .models import DaemonRegistry
    try:
        return (
            DaemonRegistry.objects
            .filter(owner_subject=int(owner_id), status=DaemonRegistry.Status.CONNECTED)
            .order_by('id')
            .first()
        )
    except (TypeError, ValueError):
        return None


def _actuate_personal_runtime(agent: FleetAgent, daemon=None) -> None:
    """Make the personal Shizuha LIVE — via the owner's fleet daemon when it has
    one (unified HIVE-247 top-down provision, same plane as every fleet agent),
    else the legacy k3s provisioner (isolated per-owner namespace).

    Idempotent: an already-daemon-materialized row is only (re)started, never
    re-provisioned (a second provision would duplicate the daemon roster entry).
    """
    from . import runtime_fleet

    daemon = daemon if daemon is not None else _owner_daemon(agent.owner_id)
    if not agent.isolated:
        # Daemon-plane row (unified path). NEVER hand it to the k3s provisioner —
        # its isolation gate rightly BLOCKS a shared-ns personal row that is not
        # yet daemon-bound (canary-observed 2026-07-13). On failure, record and
        # fail SOFT: the row stays PENDING/FAILED and a later ensure retries.
        if agent.agent_id and agent.managing_daemon_id:
            ok, detail = runtime_fleet.set_runtime_agent_enabled(agent.agent_id, True)
        elif daemon is not None:
            ok, detail = runtime_fleet.provision_runtime_agent_via_daemon(agent, daemon)
        else:
            ok, detail = False, 'owner daemon not connected'
        if not ok:
            if isinstance(detail, dict) and detail.get('lease_waiting') is True:
                # Materialization has already retained the cold binding, or
                # this was an existing bound seat. Preserve its state and
                # binding instead of relabeling a recoverable wait as FAILED.
                _re_logger.info('personal runtime %s awaiting model lease (%s)',
                                agent.agent_username, detail.get('reason'))
                return
            _re_logger.warning(
                'daemon-path personal actuation failed for %s (%s); will retry on a later ensure',
                agent.agent_username, detail)
            FleetAgent.objects.filter(pk=agent.pk).update(
                status=FleetAgent.Status.FAILED,
                status_message=f'daemon provision pending retry: {str(detail)[:200]}',
            )
        return
    # Legacy isolated-namespace path (owners without a fleet daemon).
    if (
        getattr(agent, 'namespace', '')
        and agent.status in {
            FleetAgent.Status.HIBERNATED,
            FleetAgent.Status.STOPPED,
        }
    ):
        provisioner.start_agent(agent)
    else:
        provisioner.provision_agent(agent)


_FACTORY_PERSONAL_MODELS = frozenset({
    'gpt-5.5',
    'openai/gpt-5.5',
    'gpt-5.3-codex-spark',
    'gpt-5.6-sol',
    'openai/gpt-5.6-sol',
})


def _personal_talk_spec() -> tuple[str, str, bool]:
    """(model, execution_method, is_codex) for a new or aligned personal seat."""
    model = getattr(settings, 'PERSONAL_AGENT_MODEL', 'cortex/grok-voice-think-fast-2.0')
    lower = str(model or '').strip().lower()
    is_voice = 'grok-voice' in lower
    is_codex = (not is_voice) and (
        'codex' in lower or lower.startswith('gpt-') or '/gpt-' in lower
    )
    method = 'codex_app_server' if is_codex else 'shizuha'
    return model, method, is_codex


def _personal_model_fields(model: str, method: str, is_codex: bool) -> dict:
    return {
        'model': model,
        'model_overrides': {'codex_app_server': model} if is_codex else {},
        'model_fallbacks': (
            [{'method': method, 'model': model, 'reasoningEffort': 'high'}]
            + ([{'method': 'codex_app_server', 'model': 'gpt-5.5', 'reasoningEffort': 'high'}]
               if is_codex and model != 'gpt-5.5' else [])
        ),
    }


def _should_align_personal_talk_runtime(agent: FleetAgent) -> bool:
    """Retarget unused / factory Codex personal seats to the current talk model."""
    if agent.status == FleetAgent.Status.DELETED:
        return False
    model, method, _is_codex = _personal_talk_spec()
    current = str(agent.model or '').strip()
    mcp = agent.mcp_config if isinstance(agent.mcp_config, dict) else {}
    current_method = str(mcp.get('execution_method') or '').strip()
    if current == model and current_method == method:
        return False
    unused = (
        str(getattr(agent, 'hibernation_reason', '') or '') == 'default_until_first_use'
        and not getattr(agent, 'last_active_at', None)
    )
    factory = current in _FACTORY_PERSONAL_MODELS or current.endswith('/gpt-5.5')
    return unused or factory


def _align_personal_talk_runtime(agent: FleetAgent) -> bool:
    """Write Hive SoT talk-model for a factory/unused personal seat. Never starts a pod."""
    if not _should_align_personal_talk_runtime(agent):
        return False
    model, method, is_codex = _personal_talk_spec()
    mcp = dict(agent.mcp_config) if isinstance(agent.mcp_config, dict) else {}
    mcp['execution_method'] = method
    updates = {
        **_personal_model_fields(model, method, is_codex),
        'mcp_config': mcp,
    }
    FleetAgent.objects.filter(pk=agent.pk).exclude(
        status=FleetAgent.Status.DELETED,
    ).update(**updates)
    agent.refresh_from_db()
    try:
        from .agent_index_cache import invalidate as invalidate_agent_index
        invalidate_agent_index(f'personal talk model align {agent.agent_username}')
    except Exception:
        _re_logger.exception(
            'personal talk model index invalidate failed for %s', agent.agent_username)
    return True


def _get_or_create_owner_agent(
    owner_id: int, owner_username: str, daemon_managed: bool = False,
) -> tuple[FleetAgent, bool]:
    username = personal_shizuha_username(owner_id)
    model, method, _is_codex = _personal_talk_spec()
    # Operator 2026-07-12 / 2026-08-25: a personal Shizuha is a real fleet agent
    # in its OWN per-owner isolated namespace. It is a talk assistant (Grok Voice
    # S2S by default) — runs no untrusted code / inner docker — so
    # sandbox_required=False. Parked hibernated until first Connect DM.
    _servers = ['connect', 'id', 'pulse', 'wiki', 'mail', 'notes', 'drive']
    defaults = {
        'agent_username': username,
        # HIVE-1502: the runtime entrypoint requires AGENT_ID. The HTTP create
        # serializer mints this; get_or_create here used to skip it, so first
        # connect-wake provision blocked forever (shizuha-115 / shizuha-741).
        'agent_id': str(uuid.uuid4()),
        'display_name': 'Shizuha',
        'role': 'Personal Shizuha',
        **_personal_model_fields(model, method, _is_codex),
        'reasoning_effort': 'high',
        'resource_profile': FleetAgent.ResourceProfile.SMALL,
        'owner_username': str(owner_username or '')[:150],
        # Unified plane: when the owner has a fleet daemon, the personal Shizuha
        # is an ordinary daemon-managed agent in that daemon's fleet namespace
        # (isolated=False; the shared-ns gate admits it because daemon owner ==
        # agent owner). Without a daemon it gets the legacy isolated namespace.
        'isolated': not daemon_managed,
        'sandbox_required': False,
        'status': FleetAgent.Status.PENDING,
        'sidecar_set': ['broker'],
        'credential_grant_scopes': [],
        'shared_workspace': False,
        'expose_http': False,
        'mcp_config': {
            'mcp_servers': [{'name': s, 'slug': s} for s in _servers],
            # method matches the model family (was hardcoded 'shizuha' while the
            # override targeted codex_app_server — mismatched primary lane).
            'execution_method': method, 'runtime_environment': 'k8s',
            'enabled_mcp_server_ids': _servers,
        },
        'skill_config': {
            'skills': sorted({'connect-messaging', 'personal-assistant', *BASE_PLATFORM_SKILLS}),
            'eager_skills': sorted(BASE_PLATFORM_EAGER_SKILLS),
        },
        'context_prompt': (
            'You are Shizuha, the user\'s personal AI assistant on the Shizuha platform. '
            'Chat naturally and be genuinely helpful with anything on the platform — mail, '
            'notes, drive, tasks, org setup, and general questions. Respond directly and '
            'concisely; you are a responsive personal assistant, not a task-queue worker.'),
        'env': {
            'SHIZUHA_IDLE_HEARTBEAT_MS': '1800000',
            'SHIZUHA_HEARTBEAT_DEBOUNCE_MS': '1800000',
            'SHIZUHA_FIRST_HEARTBEAT_MS': '8000',
            'CLAUDE_CODE_DISABLE_1M_CONTEXT': '1',
        },
    }
    # PLAT-4235 ("users own fleets"): key on the canonical username (unique), NOT
    # owner_id — an owner may own many agents now, so owner_id is no longer a
    # unique lookup. agent_username uniqueness provides the same race-safety.
    try:
        with transaction.atomic():
            agent, created = FleetAgent.objects.get_or_create(
                agent_username=username,
                defaults={**defaults, 'owner_id': owner_id},
            )
    except IntegrityError:
        # Concurrent first-use requests race on the agent_username uniqueness; the
        # loser converges on the row committed by the winner.
        agent = FleetAgent.objects.get(agent_username=username)
        created = False

    if (agent.owner_id or None) != int(owner_id):
        raise PersonalShizuhaProvisionError('canonical personal agent username is bound to a different owner')
    return agent, created


def _floor_platform_skills(agent: FleetAgent) -> None:
    """Union the Pulse/Hive heartbeat floor onto personal skill_config.

    Personal seats skip team-capability reconcile. Without this they keep the
    old connect-messaging/personal-assistant seed and never share the fleet
    heartbeat protocol.
    """
    sc = dict(agent.skill_config or {})
    skills = list(sc.get('skills') or [])
    eager = list(sc.get('eager_skills') or [])
    want_skills = sorted(set(skills) | set(BASE_PLATFORM_SKILLS))
    want_eager = sorted(set(eager) | set(BASE_PLATFORM_EAGER_SKILLS))
    if want_skills == sorted(skills) and want_eager == sorted(eager):
        return
    sc['skills'] = want_skills
    sc['eager_skills'] = want_eager
    FleetAgent.objects.filter(pk=agent.pk).update(skill_config=sc)
    agent.skill_config = sc


def _park_default_hibernated(agent: FleetAgent) -> None:
    """Leave the seat hibernated with no running pod until first wake/DM.

    DB-only park used to leave an already-provisioned Deployment at replicas=1
    (Navin/Ganesh ``shizuha-{id}`` burned Hane while the row said
    ``default_until_first_use``). Scale to zero when a namespace exists.
    """
    from .timeutils import naive_utc_now
    if str(getattr(agent, 'namespace', '') or '').strip():
        try:
            if provisioner.hibernate_agent(agent, reason='default_until_first_use'):
                agent.refresh_from_db()
                if agent.hibernation_reason != 'default_until_first_use':
                    FleetAgent.objects.filter(pk=agent.pk).update(
                        hibernation_reason='default_until_first_use',
                    )
                    agent.refresh_from_db()
                return
        except Exception:
            _re_logger.exception(
                'personal default park failed to scale %s; falling back to DB park',
                agent.agent_username,
            )
    now = naive_utc_now()
    FleetAgent.objects.filter(pk=agent.pk).exclude(
        status=FleetAgent.Status.DELETED,
    ).update(
        status=FleetAgent.Status.HIBERNATED,
        hibernation_reason='default_until_first_use',
        hibernated_at=now,
        status_message='',
    )
    agent.refresh_from_db()


def ensure_personal_shizuha_agent(*, owner_id: int, owner_username: str = '') -> PersonalShizuhaEnsureResult:
    """Idempotently ensure one isolated, hibernated personal Shizuha + ID identity.

    Operator 2026-08-19: every human gets a default agent, parked until they
    use it. Do not start a pod here — connect-wake / explicit enable does that.
    """
    owner = int(owner_id)
    # Invariant (operator 2026-07-13): an AGENT must never own a personal fleet.
    # A personal Shizuha is itself a fleet agent, so an agent owning one would
    # recurse (its Shizuha spawns its own Shizuha, ad infinitum). Choke-point
    # guard: refuse if the owner account IS a fleet agent (roster is the local SoT;
    # the view also pre-checks via request.user.is_agent). See HIVE-644.
    if owner_username and FleetAgent.objects.filter(agent_username=owner_username).exists():
        raise PersonalShizuhaProvisionError(
            f'owner {owner_username!r} is a fleet agent; agents do not own personal fleets')
    # Operator 2026-08-19: users who already have agents (Hritik / CEO Office)
    # must not get an extra default. Idempotent ensure of an existing personal
    # row still proceeds.
    if get_personal_agent(owner) is None and owner_already_has_fleet_agent(owner):
        raise PersonalShizuhaProvisionError(
            'owner already has fleet agents; default personal Shizuha is not created')
    daemon = _owner_daemon(owner)
    agent, created = _get_or_create_owner_agent(owner, owner_username, daemon_managed=daemon is not None)
    _floor_platform_skills(agent)
    if not (agent.agent_id or '').strip():
        # Self-heal rows created before agent_id was minted on this path.
        FleetAgent.objects.filter(pk=agent.pk).filter(agent_id='').update(
            agent_id=str(uuid.uuid4()),
        )
        agent.refresh_from_db()
    if (
        agent.identity_provisioned_at is not None
        and agent.identity_user_id is not None
        and agent.identity_profile_id is not None
    ):
        # Already materialized. Do not start a pod from ensure. Deletion is
        # operator intent and must never be reversed by this automatic path.
        if agent.status == FleetAgent.Status.DELETED:
            return PersonalShizuhaEnsureResult(
                agent=agent, created=created, identity_created=False)
        if agent.status in {
            FleetAgent.Status.PENDING,
            FleetAgent.Status.FAILED,
            FleetAgent.Status.BLOCKED,
        }:
            _park_default_hibernated(agent)
        _align_personal_talk_runtime(agent)
        return PersonalShizuhaEnsureResult(agent=agent, created=created, identity_created=False)

    binding = _provision_platform_identity_details(
        agent,
        _generate_agent_password(),
        getattr(settings, 'SHIZUHA_PLATFORM_URL', ''),
    )
    if binding is None:
        FleetAgent.objects.filter(pk=agent.pk).update(
            status=FleetAgent.Status.FAILED,
            status_message='Dedicated Shizuha ID identity/profile binding failed; safe to retry.',
        )
        raise PersonalShizuhaProvisionError('dedicated Shizuha ID identity/profile binding failed')

    confirmed_at = timezone.now()
    updated = FleetAgent.objects.filter(pk=agent.pk).exclude(
        identity_provisioned_at__isnull=False,
        owner_profile_id=binding.owner_profile_id,
        identity_user_id=binding.user_id,
        identity_profile_id=binding.profile_id,
    ).update(
        owner_profile_id=binding.owner_profile_id,
        identity_user_id=binding.user_id,
        identity_profile_id=binding.profile_id,
        identity_provisioned_at=confirmed_at,
        # Reset a prior FAILED row to PENDING on successful (re)binding so the
        # provision step below actuates it (don't strand it in FAILED).
        status=FleetAgent.Status.PENDING,
        status_message='',
    )
    agent.refresh_from_db()
    if updated:
        FleetAgentEvent.objects.create(
            agent=agent,
            event_type='identity_provisioned',
            message='Dedicated personal Shizuha ID user/profile binding confirmed.',
        )
    # Operator 2026-08-19: park hibernated. A running pod per signup is cost
    # and was the 2026-08-05 garbage-spawn. First Connect DM / Hive enable wakes.
    _park_default_hibernated(agent)
    _align_personal_talk_runtime(agent)
    try:
        wire_personal_agent_connectivity(owner, agent)
    except Exception:
        _re_logger.exception('personal Shizuha connectivity wire failed for owner %s', owner)
    try:
        from .agent_index_cache import invalidate as invalidate_agent_index
        invalidate_agent_index(f'personal default ensure owner={owner}')
    except Exception:
        _re_logger.exception('personal Shizuha index invalidate failed for owner %s', owner)
    return PersonalShizuhaEnsureResult(agent=agent, created=created, identity_created=bool(updated))


# ── Connectivity (HIVE-671 / HIVE-668): owner↔personal-agent Connect lifecycle.
# Fail-closed: exact identity binding, exact personal org, signed service
# envelope (method/path/body/timestamp/nonce), persisted phase receipts,
# revoke-before-purge. Username/email are never authority.
import hashlib as _hashlib  # noqa: E402
import hmac as _hmac  # noqa: E402
import json as _json  # noqa: E402
import logging as _logging  # noqa: E402
import secrets as _secrets  # noqa: E402
import time as _time  # noqa: E402
import uuid as _uuid  # noqa: E402

import requests as _rq  # noqa: E402

_conn_logger = _logging.getLogger(__name__)

# In-process nonce store for outbound envelopes (replay protection within process).
# Receivers (Admin/Connect) must enforce their own nonce TTL store — Hive cannot
# alone prove cross-pod denial without receiver changes (tracked for HIVE-668).
_OUTBOUND_NONCES: dict[str, float] = {}
_NONCE_TTL_S = 300
_RECEIPT_KEY = 'hive671_connectivity'


class PersonalAgentConnectivityError(Exception):
    """Fail-closed connectivity boundary error (HIVE-671)."""

    def __init__(self, code: str, message: str, http_status: int = 403):
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status


def _service_token() -> str:
    return (
        getattr(settings, 'ADMIN_INTERNAL_SERVICE_TOKEN', '')
        or getattr(settings, 'INTERNAL_SERVICE_TOKEN', '')
        or ''
    )


def _hive_signing_key() -> str:
    """Resolve the key that signs the X-Hive-* workload-auth envelope (HIVE-671 P1 #3).

    A DEDICATED Hive-only key (``HIVE_WORKLOAD_SIGNING_KEY``) replaces the broad
    shared service token so a service holding only ``INTERNAL_SERVICE_TOKEN``
    cannot forge a Hive-caller proof. The switch is gated on
    ``HIVE_SIGNING_KEY_CUTOVER`` so the producer signs with the dedicated key
    only once every verifier has been provisioned it (connect/admin dual-accept
    both keys during the window). Until the flag flips — and whenever the
    dedicated key is absent — the producer signs with the shared token exactly
    as before (reversible, zero behavior change).

    Merged-up reconciliation (09-30): ``HIVE_SERVICE_SIGNING_KEY`` is owned by
    main's Admin signed membership-mutation contract (fail-closed, no cutover);
    the workload envelope deliberately uses its own variable so the dual-accept
    window can never weaken that contract by sharing the name.
    """
    dedicated = str(getattr(settings, 'HIVE_WORKLOAD_SIGNING_KEY', '') or '').strip()
    cutover = bool(getattr(settings, 'HIVE_SIGNING_KEY_CUTOVER', False))
    if cutover and dedicated:
        return dedicated
    return _service_token()


def _purge_stale_nonces(now: float) -> None:
    dead = [k for k, exp in _OUTBOUND_NONCES.items() if exp <= now]
    for k in dead:
        _OUTBOUND_NONCES.pop(k, None)


def _signed_service_headers(
    *,
    method: str,
    path: str,
    body: dict | None,
    require_token: bool = True,
) -> tuple[dict, bytes]:
    """Build Hive service identity + signed envelope (HIVE-671 P1).

    Returns (headers, body_bytes). body_bytes is the exact wire payload that
    was hashed into X-Hive-Body-SHA256 — callers MUST send data=body_bytes
    (not requests json=) so Admin/Connect raw-body verification matches.
    """
    tok = _hive_signing_key()
    if require_token and not tok:
        raise PersonalAgentConnectivityError(
            'missing_service_token',
            'Hive service token not configured; connectivity denied',
            http_status=503,
        )
    now = int(_time.time())
    nonce = _secrets.token_hex(16)
    _purge_stale_nonces(float(now))
    _OUTBOUND_NONCES[nonce] = float(now) + _NONCE_TTL_S
    if body is None:
        body_bytes = b''
    else:
        body_bytes = _json.dumps(body, sort_keys=True, separators=(',', ':')).encode('utf-8')
    body_hash = _hashlib.sha256(body_bytes).hexdigest()
    signing_input = '\n'.join([
        method.upper(),
        path,
        str(now),
        nonce,
        body_hash,
    ])
    sig = ''
    if tok:
        sig = _hmac.new(
            tok.encode('utf-8'),
            signing_input.encode('utf-8'),
            _hashlib.sha256,
        ).hexdigest()
    h = {
        'Content-Type': 'application/json',
        'X-Internal-Service': 'shizuha-hive',
        'X-Hive-Auth-Version': 'v1',
        'X-Hive-Timestamp': str(now),
        'X-Hive-Nonce': nonce,
        'X-Hive-Body-SHA256': body_hash,
        'X-Hive-Signature': sig,
    }
    if tok:
        h['X-Internal-Service-Token'] = tok
    return h, body_bytes


def _svc_headers(*, require_token: bool = True):
    """Backward-compatible alias — prefer _signed_service_headers for mutations."""
    h, _ = _signed_service_headers(
        method='GET', path='/', body=None, require_token=require_token,
    )
    return h


def _id_base():
    return (getattr(settings, 'SHIZUHA_ID_INTERNAL_URL', '')
            or 'http://shizuha-id.shizuha.svc.cluster.local:8001').rstrip('/')


def fetch_id_owner_record(owner_id: int):
    """Resolve one ID human so the backfill command can target a single owner."""
    try:
        response = _rq.get(
            f'{_id_base()}/api/internal/users/{int(owner_id)}/',
            headers=_svc_headers(), timeout=8,
        )
        if response.status_code == 200:
            return owner_record_from_id_row(response.json() or {})
    except (TypeError, ValueError, _rq.RequestException) as exc:
        _conn_logger.warning('personal agent: id owner lookup failed for %s: %s', owner_id, exc)
    try:
        return owner_record(owner_id=int(owner_id), username='')
    except (TypeError, ValueError):
        return None


def iter_id_human_directory(*, page_size: int = 100):
    """Page ID's in-cluster human directory. Raises on transport/HTTP errors."""
    limit = max(1, min(int(page_size or 100), 200))
    offset = 0
    while True:
        response = _rq.get(
            f'{_id_base()}/api/internal/humans/',
            params={'limit': limit, 'offset': offset},
            headers=_svc_headers(), timeout=15,
        )
        response.raise_for_status()
        payload = response.json() or {}
        rows = payload.get('results') or []
        for row in rows:
            yield owner_record_from_id_row(row)
        if len(rows) < limit:
            return
        offset += limit


def _admin_base():
    return (getattr(settings, 'HIVE_ADMIN_API_URL', '')
            or 'http://shizuha-admin.shizuha.svc.cluster.local:8003/api').rstrip('/')


def _connect_base():
    return (getattr(settings, 'SHIZUHA_CONNECT_INTERNAL_URL', '')
            or getattr(settings, 'SHIZUHA_PLATFORM_URL', '')
            or 'http://shizuha-nginx.shizuha.svc.cluster.local').rstrip('/')


def connect_agent_connection_url(base: str | None = None) -> str:
    root = (base or _connect_base()).rstrip('/')
    if 'shizuha-connect' in root:
        return f'{root}/api/internal/agent-connection/'
    return f'{root}/connect/api/internal/agent-connection/'

def resolve_agent_user_id(agent):
    """Exact Connect/shizuha-id user_id from the persisted identity binding only.

    HIVE-671: username fallback removed — raw names are never authority.
    """
    uid = getattr(agent, 'identity_user_id', None)
    if uid is None or uid == '':
        return None
    try:
        return int(uid)
    except (TypeError, ValueError):
        return None


def _owner_personal_org_id(owner_id):
    # HIVE-671: Connect provision must match this canonical personal-{owner_id} workspace.
    """Resolve exactly one personal workspace for the authenticated owner."""
    owner_id = int(owner_id)
    path = f'/internal/users/{owner_id}/organizations/'
    headers, body_bytes = _signed_service_headers(method='GET', path=path, body=None)
    try:
        r = _rq.get(f'{_admin_base()}{path}', headers=headers, timeout=8)
    except _rq.RequestException as exc:
        raise PersonalAgentConnectivityError(
            'org_lookup_failed',
            f'owner personal org lookup failed: {exc}',
            http_status=503,
        ) from exc
    if r.status_code in (401, 403):
        raise PersonalAgentConnectivityError(
            'org_lookup_denied',
            'service auth denied for owner org lookup',
            http_status=403,
        )
    if r.status_code >= 500:
        raise PersonalAgentConnectivityError(
            'org_lookup_upstream',
            f'admin org lookup upstream {r.status_code}',
            http_status=503,
        )
    if r.status_code != 200:
        raise PersonalAgentConnectivityError(
            'org_lookup_failed',
            f'owner personal org lookup HTTP {r.status_code}',
            http_status=503,
        )
    orgs = (r.json() or {}).get('organizations') or []
    # HIVE-671 revi P1: require active owner_id match AND canonical slug.
    # No loose endswith / is_personal-without-owner admission.
    canonical_slug = f'personal-{owner_id}'
    candidates = []
    for org in orgs:
        if org.get('is_active') is False or org.get('active') is False:
            continue
        slug = str(org.get('slug') or '')
        if slug != canonical_slug:
            continue
        owner_fields = [
            f for f in (
                org.get('owner_id'),
                org.get('owner_user_id'),
                org.get('personal_owner_id'),
            ) if f not in ('', None)
        ]
        if not owner_fields:
            # HIVE-671: slug alone is not authority — require active owner field.
            continue
        try:
            if any(int(f) == owner_id for f in owner_fields) and all(
                int(f) == owner_id for f in owner_fields
            ):
                candidates.append(org)
        except (TypeError, ValueError):
            continue
    if not candidates:
        raise PersonalAgentConnectivityError(
            'personal_org_missing',
            'no exact personal workspace for owner',
            http_status=409,
        )
    if len(candidates) > 1:
        raise PersonalAgentConnectivityError(
            'personal_org_ambiguous',
            'multiple personal workspaces for owner',
            http_status=409,
        )
    org_id = candidates[0].get('id')
    if org_id is None:
        raise PersonalAgentConnectivityError(
            'personal_org_missing',
            'personal workspace missing id',
            http_status=409,
        )
    return int(org_id)


def _connectivity_operation_id(owner_id, agent_id, agent_user_id, org_id) -> str:
    raw = f'hive-personal-connect:v1:{int(owner_id)}:{agent_id}:{int(agent_user_id)}:{int(org_id)}'
    return _hashlib.sha256(raw.encode('utf-8')).hexdigest()


def _client_message_id(operation_id: str) -> str:
    return str(_uuid.uuid5(_uuid.NAMESPACE_URL, f'shizuha:hive:personal-starter:{operation_id}'))


def _load_receipt(agent) -> dict:
    pc = getattr(agent, 'pending_config', None) or {}
    if not isinstance(pc, dict):
        return {}
    receipt = pc.get(_RECEIPT_KEY)
    return dict(receipt) if isinstance(receipt, dict) else {}


def _merge_receipts(base: dict, incoming: dict) -> dict:
    """Monotonic merge under row lock (HIVE-671 concurrent receipt CAS).

    Sticky True for membership_created_by_hive so an idempotent loser cannot
    clobber the creator's True and cause revoke to skip Admin removal.
    Phases only advance to done; terminal=revoked is sticky.
    """
    out = dict(base or {})
    inc = dict(incoming or {})
    base_phases = dict(out.get('phases') or {})
    inc_phases = dict(inc.get('phases') or {})
    for k, v in inc_phases.items():
        if v == 'done':
            base_phases[k] = 'done'
        elif k not in base_phases:
            base_phases[k] = v
    out['phases'] = base_phases
    if out.get('membership_created_by_hive') is True or inc.get('membership_created_by_hive') is True:
        out['membership_created_by_hive'] = True
    elif 'membership_created_by_hive' in inc:
        out['membership_created_by_hive'] = inc.get('membership_created_by_hive')
    if out.get('terminal') == 'revoked' or inc.get('terminal') == 'revoked':
        out['terminal'] = 'revoked'
    for k, v in inc.items():
        if k in ('phases', 'membership_created_by_hive', 'terminal'):
            continue
        if v is None or v == '':
            continue
        out[k] = v
    out['updated_at'] = int(_time.time())
    out['receipt_generation'] = int(out.get('receipt_generation') or 0) + 1
    return out


def _save_receipt(agent, receipt: dict) -> None:
    """Persist phase/provenance receipt on the agent row (durable across crash).

    An agent with no primary key is not a row. Callers that only assert the
    outbound request (unsaved test doubles) keep the in-memory receipt.

    Loads under select_for_update and merges monotonically so concurrent same-
    operation writers cannot clobber membership_created_by_hive=True.
    """
    pk = getattr(agent, 'pk', None)
    if isinstance(pk, bool) or not isinstance(pk, (int, str)):
        return
    try:
        from django.db import transaction
        with transaction.atomic():
            locked = type(agent).objects.select_for_update().get(pk=agent.pk)
            pc = dict(locked.pending_config or {})
            existing = pc.get(_RECEIPT_KEY)
            existing = dict(existing) if isinstance(existing, dict) else {}
            if (
                existing.get('operation_id')
                and receipt.get('operation_id')
                and str(existing.get('operation_id')) != str(receipt.get('operation_id'))
                and existing.get('terminal') != 'revoked'
            ):
                merged = dict(receipt)
                merged['receipt_generation'] = int(existing.get('receipt_generation') or 0) + 1
            else:
                merged = _merge_receipts(existing, receipt)
            pc[_RECEIPT_KEY] = merged
            locked.pending_config = pc
            locked.save(update_fields=['pending_config'])
            agent.pending_config = pc
            if isinstance(receipt, dict):
                receipt.clear()
                receipt.update(merged)
    except PersonalAgentConnectivityError:
        raise
    except Exception:
        _conn_logger.exception(
            'HIVE-671: failed to persist connectivity receipt for agent=%s',
            getattr(agent, 'id', None),
        )
        raise PersonalAgentConnectivityError(
            'receipt_persist_failed',
            'could not persist connectivity phase receipt',
            http_status=503,
        )


def _phase_done(receipt: dict, phase: str) -> bool:
    phases = receipt.get('phases') or {}
    return bool(phases.get(phase) == 'done')


def _mark_phase(receipt: dict, phase: str, **extra) -> dict:
    phases = dict(receipt.get('phases') or {})
    phases[phase] = 'done'
    receipt = dict(receipt)
    receipt['phases'] = phases
    receipt['updated_at'] = int(_time.time())
    for k, v in extra.items():
        receipt[k] = v
    if phase in ('revoked', 'membership_revoked'):
        receipt['terminal'] = 'revoked'
    return receipt


def _membership_conflict_is_ours(resp, *, owner_id, agent_user_id, org_id, operation_id: str) -> bool:
    """Only treat 409 as success when response proves exact provenance.

    Requires matching user_id + org_id (or operation_id echo). Bare
    ``{"detail":"already a member"}`` is NOT accepted.
    """
    try:
        data = resp.json() if resp.content else {}
    except Exception:
        data = {}
    if not isinstance(data, dict) or not data:
        return False
    status = str(data.get('status') or data.get('state') or '').lower()
    if status in ('blocked', 'rejected', 'withdrawn', 'banned'):
        return False
    uid = data.get('user_id') or data.get('member_user_id')
    oid = data.get('organization_id') or data.get('org_id')
    op = data.get('operation_id')
    # Exact operation echo alone is sufficient
    if op and operation_id and str(op) == str(operation_id):
        if uid is not None and int(uid) != int(agent_user_id):
            return False
        if oid is not None and int(oid) != int(org_id):
            return False
        return True
    # Otherwise require both ids
    if uid is None or oid is None:
        return False
    return int(uid) == int(agent_user_id) and int(oid) == int(org_id)


def wire_personal_agent_connectivity(owner_id, agent, *, mutate: bool = True):
    """Wire owner↔personal-agent Connect lifecycle (HIVE-671).

    Returns agent Connect user_id on success. Raises PersonalAgentConnectivityError
    on boundary violations. mutate=False (GET): resolve only, zero writes.
    """
    if owner_id is None:
        raise PersonalAgentConnectivityError(
            'owner_required', 'authenticated owner_id required', http_status=401,
        )
    owner_id = int(owner_id)
    agent_owner = getattr(agent, 'owner_id', None)
    # A Mock or other non-numeric owner_id is not a binding. Only a real
    # integer (or numeric string) can prove the agent belongs to someone else.
    try:
        agent_owner_id = int(agent_owner) if agent_owner is not None else None
    except (TypeError, ValueError):
        agent_owner_id = None
    if agent_owner_id is not None and agent_owner_id != owner_id:
        raise PersonalAgentConnectivityError(
            'owner_agent_mismatch',
            'agent is not bound to authenticated owner',
            http_status=403,
        )
    uid = resolve_agent_user_id(agent)
    if uid is None:
        raise PersonalAgentConnectivityError(
            'agent_identity_unbound',
            'personal agent lacks exact identity_user_id binding',
            http_status=409,
        )
    if not mutate:
        return uid

    # Tombstoned agents must not re-wire (delayed work non-resurrection)
    if getattr(agent, 'status', None) == getattr(FleetAgent.Status, 'DELETED', 'deleted'):
        raise PersonalAgentConnectivityError(
            'agent_deleted',
            'refusing connectivity on deleted personal agent',
            http_status=409,
        )

    org_id = _owner_personal_org_id(owner_id)
    operation_id = _connectivity_operation_id(
        owner_id, getattr(agent, 'id', ''), uid, org_id,
    )
    receipt = _load_receipt(agent)
    # Terminal revoke: never resume a receipt that already completed revoke.
    # Prevents delayed wire after membership→revoke from resurrecting Connect.
    if _phase_done(receipt, 'revoked') or _phase_done(receipt, 'membership_revoked') or receipt.get('terminal') == 'revoked':
        raise PersonalAgentConnectivityError(
            'connectivity_revoked',
            'personal-agent connectivity was revoked; refuse resurrection',
            http_status=409,
        )
    if receipt.get('operation_id') and receipt.get('operation_id') != operation_id:
        # Binding changed — start fresh receipt
        receipt = {}
    receipt.setdefault('operation_id', operation_id)
    receipt.setdefault('owner_id', owner_id)
    receipt.setdefault('agent_user_id', uid)
    receipt.setdefault('org_id', org_id)
    receipt.setdefault('phases', {})

    # Resume from durable phases (crash-after-membership safe)
    if not _phase_done(receipt, 'membership'):
        mem_path = f'/internal/organizations/{int(org_id)}/members/'
        mem_body = {
            'user_id': int(uid),
            'role': 'member',
            'operation_id': operation_id,
            'user_email': f'{agent.agent_username}@agents.shizuha.io',
            'display_name': agent.display_name or 'Shizuha',
        }
        headers, body_bytes = _signed_service_headers(method='POST', path=mem_path, body=mem_body)
        headers['X-Idempotency-Key'] = operation_id
        headers['X-Hive-Operation-Id'] = operation_id
        try:
            mem = _rq.post(
                f'{_admin_base()}{mem_path}',
                data=body_bytes,
                headers=headers,
                timeout=10,
            )
        except _rq.RequestException as exc:
            raise PersonalAgentConnectivityError(
                'membership_upstream',
                f'add-to-org failed: {exc}',
                http_status=503,
            ) from exc
        status_code = getattr(mem, 'status_code', None)
        if not isinstance(status_code, int):
            raise PersonalAgentConnectivityError(
                'membership_upstream',
                'add-to-org returned no numeric status',
                http_status=503,
            )
        if status_code in (401, 403):
            raise PersonalAgentConnectivityError(
                'membership_denied',
                'service auth denied for org membership',
                http_status=403,
            )
        if status_code in (200, 201, 204):
            created = status_code == 201
            try:
                body = mem.json() if mem.content else {}
            except Exception:
                body = {}
            if isinstance(body, dict):
                if body.get('created') is True or body.get('status') == 'created':
                    created = True
                if body.get('created') is False or body.get('status') == 'exists':
                    created = False
                if body.get('is_active') is False or body.get('active') is False:
                    raise PersonalAgentConnectivityError(
                        'membership_inactive',
                        'org membership inactive; refuse resurrection',
                        http_status=409,
                    )
            receipt = _mark_phase(
                receipt, 'membership',
                membership_http=status_code,
                membership_created_by_hive=created,
            )
            _save_receipt(agent, receipt)
        elif status_code == 409:
            if not _membership_conflict_is_ours(
                mem, owner_id=owner_id, agent_user_id=uid, org_id=org_id,
                operation_id=operation_id,
            ):
                raise PersonalAgentConnectivityError(
                    'membership_conflict_unproven',
                    'org membership 409 without verifiable provenance',
                    http_status=409,
                )
            receipt = _mark_phase(
                receipt, 'membership',
                membership_http=409,
                membership_created_by_hive=False,
            )
            _save_receipt(agent, receipt)
        elif status_code >= 500:
            raise PersonalAgentConnectivityError(
                'membership_upstream',
                f'add-to-org upstream {status_code}',
                http_status=503,
            )
        else:
            raise PersonalAgentConnectivityError(
                'membership_failed',
                f'add-to-org HTTP {status_code}',
                http_status=502,
            )

    if not _phase_done(receipt, 'binding'):
        # HIVE-671 revi: provision Connect-owned binding BEFORE connection create.
        bind_path = '/connect/api/internal/agent-connection/provision/'
        bind_body = {
            'owner_user_id': int(owner_id),
            'agent_user_id': int(uid),
            'operation_id': operation_id,
            'org_id': int(org_id),
        }
        headers, body_bytes = _signed_service_headers(method='POST', path=bind_path, body=bind_body)
        headers['X-Idempotency-Key'] = f'{operation_id}:provision'
        headers['X-Hive-Operation-Id'] = operation_id
        try:
            bind = _rq.post(
                f'{_connect_base()}{bind_path}',
                data=body_bytes,
                headers=headers,
                timeout=10,
            )
        except _rq.RequestException as exc:
            raise PersonalAgentConnectivityError(
                'binding_upstream',
                f'agent-binding provision failed: {exc}',
                http_status=503,
            ) from exc
        if bind.status_code in (401, 403):
            raise PersonalAgentConnectivityError(
                'binding_denied',
                'Connect denied binding provision or service auth',
                http_status=403,
            )
        if bind.status_code not in (200, 201, 204):
            if bind.status_code >= 500:
                raise PersonalAgentConnectivityError(
                    'binding_upstream',
                    f'binding provision upstream {bind.status_code}',
                    http_status=503,
                )
            raise PersonalAgentConnectivityError(
                'binding_failed',
                f'binding provision HTTP {bind.status_code}',
                http_status=502,
            )
        receipt = _mark_phase(receipt, 'binding', binding_http=bind.status_code)
        _save_receipt(agent, receipt)

    if not _phase_done(receipt, 'connection'):
        starter_mid = _client_message_id(operation_id)
        conn_path = '/connect/api/internal/agent-connection/'
        conn_body = {
            'owner_user_id': int(owner_id),
            'agent_user_id': int(uid),
            'operation_id': operation_id,
            'client_message_id': starter_mid,
            'agent_name': agent.display_name or 'Shizuha',
            'agent_email': f'{agent.agent_username}@agents.shizuha.io',
            'org_id': int(org_id),
        }
        headers, body_bytes = _signed_service_headers(method='POST', path=conn_path, body=conn_body)
        headers['X-Idempotency-Key'] = operation_id
        headers['X-Hive-Operation-Id'] = operation_id
        try:
            conn = _rq.post(
                f'{_connect_base()}{conn_path}',
                data=body_bytes,
                headers=headers,
                timeout=10,
            )
        except _rq.RequestException as exc:
            raise PersonalAgentConnectivityError(
                'connect_upstream',
                f'agent-connection failed: {exc}',
                http_status=503,
            ) from exc
        if conn.status_code in (401, 403):
            raise PersonalAgentConnectivityError(
                'connect_denied',
                'Connect denied owner↔agent binding or service auth',
                http_status=403,
            )
        if conn.status_code == 409:
            raise PersonalAgentConnectivityError(
                'connect_conflict',
                'Connect refused (block/rejected/withdrawn or conflict)',
                http_status=409,
            )
        if conn.status_code not in (200, 201, 204):
            if conn.status_code >= 500:
                raise PersonalAgentConnectivityError(
                    'connect_upstream',
                    f'agent-connection upstream {conn.status_code}',
                    http_status=503,
                )
            raise PersonalAgentConnectivityError(
                'connect_failed',
                f'agent-connection HTTP {conn.status_code}',
                http_status=502,
            )
        # Require explicit starter-message proof from Connect (HIVE-671 revi P1)
        msg_id = None
        conversation_empty = False
        try:
            cdata = conn.json() if conn.content else {}
            if isinstance(cdata, dict):
                msg_id = cdata.get('message_id') or cdata.get('starter_message_id')
                conversation_empty = cdata.get('conversation_empty') is True
                # Echoed operation_id must match when present
                echo_op = cdata.get('operation_id')
                if echo_op and str(echo_op) != str(operation_id):
                    raise PersonalAgentConnectivityError(
                        'connect_operation_mismatch',
                        'Connect operation_id echo mismatch',
                        http_status=502,
                    )
        except PersonalAgentConnectivityError:
            raise
        except Exception:
            cdata = {}
        if not msg_id and not conversation_empty:
            raise PersonalAgentConnectivityError(
                'starter_message_unproven',
                'Connect 2xx without message_id or conversation_empty',
                http_status=502,
            )
        receipt = _mark_phase(
            receipt, 'connection',
            connection_http=conn.status_code,
            client_message_id=starter_mid,
            starter_message_id=msg_id or ('empty' if conversation_empty else None),
        )
        _save_receipt(agent, receipt)

    receipt = _mark_phase(receipt, 'complete')
    _save_receipt(agent, receipt)
    return uid


def _revoke_admin_membership_if_ours(owner_id, agent, *, uid: int, receipt: dict) -> bool:
    """Remove Admin org membership only when receipt proves Hive created it.

    Foreign/pre-existing memberships (no membership phase / 409 unproven) are
    never removed. Fail-closed on transport/auth errors when we own the effect.
    """
    phases = (receipt.get('phases') or {}) if isinstance(receipt, dict) else {}
    mem = phases.get('membership') if isinstance(phases, dict) else None
    if not mem:
        return True
    if receipt.get('membership_created_by_hive') is not True:
        return True
    org_id = receipt.get('org_id')
    if org_id is None:
        return False
    del_path = f'/internal/organizations/{int(org_id)}/members/{int(uid)}/'
    del_body = {
        'operation_id': str(receipt.get('operation_id') or ''),
        'owner_user_id': int(owner_id),
        'agent_user_id': int(uid),
        'org_id': int(org_id),
        'reason': 'membership_revoke',
    }
    try:
        headers, body_bytes = _signed_service_headers(method='DELETE', path=del_path, body=del_body)
    except PersonalAgentConnectivityError:
        return False
    # operation_id is bound into the signed body (not an unsigned header).
    headers['X-Hive-Operation-Id'] = str(receipt.get('operation_id') or '')
    try:
        resp = _rq.delete(
            f'{_admin_base()}{del_path}', headers=headers, data=body_bytes, timeout=10,
        )
    except _rq.RequestException as exc:
        _conn_logger.warning(
            'personal agent membership revoke failed owner=%s agent=%s: %s',
            owner_id, getattr(agent, 'id', None), exc,
        )
        return False
    if resp.status_code in (200, 201, 204, 404):
        return True
    if resp.status_code == 409:
        # Already absent — ok
        return True
    if resp.status_code in (401, 403):
        _conn_logger.error(
            'personal agent membership revoke denied owner=%s status=%s',
            owner_id, resp.status_code,
        )
        return False
    _conn_logger.warning(
        'personal agent membership revoke unexpected HTTP %s owner=%s',
        resp.status_code, owner_id,
    )
    return False


def revoke_personal_agent_connectivity(owner_id, agent, *, reason: str = 'lifecycle') -> bool:
    """Authenticated idempotent revoke before tombstone/suspend/delete (HIVE-671).

    Fail-closed: requires HTTP 2xx (or provenance-checked already-revoked) from
    Connect, then removes Admin membership only when receipt proves we created
    it. Returns True only on verified success. Callers MUST not purge if False.
    """
    if owner_id is None or agent is None:
        return False
    uid = resolve_agent_user_id(agent)
    if uid is None:
        # Nothing bound — treat as already revoked
        return True
    try:
        tok_ok = bool(_service_token())
    except Exception:
        tok_ok = False
    if not tok_ok:
        _conn_logger.error('personal agent revoke: missing service token owner=%s', owner_id)
        return False

    receipt = _load_receipt(agent)
    # Idempotent short-circuit: already fully revoked this operation.
    if _phase_done(receipt, 'revoked') and _phase_done(receipt, 'membership_revoked'):
        return True
    if _phase_done(receipt, 'revoked') and not (receipt.get('phases') or {}).get('membership'):
        return True

    operation_id = receipt.get('operation_id') or _connectivity_operation_id(
        owner_id, getattr(agent, 'id', ''), uid, receipt.get('org_id') or 0,
    )
    rev_path = '/connect/api/internal/agent-connection/revoke/'
    rev_body = {
        'owner_user_id': int(owner_id),
        'agent_user_id': int(uid),
        'operation_id': operation_id,
        'reason': reason,
        'agent_id': str(getattr(agent, 'id', '')),
    }
    if receipt.get('org_id') is not None:
        rev_body['org_id'] = int(receipt['org_id'])
    try:
        headers, body_bytes = _signed_service_headers(method='POST', path=rev_path, body=rev_body)
    except PersonalAgentConnectivityError:
        return False
    headers['X-Idempotency-Key'] = f'revoke:{operation_id}'
    headers['X-Hive-Operation-Id'] = f'revoke:{operation_id}'
    try:
        resp = _rq.post(
            f'{_connect_base()}{rev_path}',
            data=body_bytes,
            headers=headers,
            timeout=10,
        )
    except _rq.RequestException as exc:
        _conn_logger.warning(
            'personal agent revoke connect failed owner=%s agent=%s: %s',
            owner_id, getattr(agent, 'id', None), exc,
        )
        return False
    connect_ok = False
    if resp.status_code in (200, 201, 204):
        connect_ok = True
    elif resp.status_code == 409:
        # Already revoked / not found — require exact owner+agent echo
        try:
            data = resp.json() if resp.content else {}
        except Exception:
            data = {}
        if not isinstance(data, dict):
            return False
        try:
            echo_owner = int(data.get('owner_user_id')) if data.get('owner_user_id') is not None else None
            echo_agent = int(data.get('agent_user_id')) if data.get('agent_user_id') is not None else None
        except (TypeError, ValueError):
            return False
        if echo_owner != int(owner_id) or echo_agent != int(uid):
            return False
        if data.get('status') in ('revoked', 'absent', 'not_found') or data.get('already_revoked') is True:
            connect_ok = True
    elif resp.status_code in (401, 403):
        _conn_logger.error(
            'personal agent revoke denied owner=%s status=%s', owner_id, resp.status_code,
        )
        return False
    else:
        _conn_logger.warning(
            'personal agent revoke unexpected HTTP %s owner=%s', resp.status_code, owner_id,
        )
        return False
    if not connect_ok:
        return False
    receipt = _mark_phase(receipt, 'revoked', revoke_http=resp.status_code, revoke_reason=reason)
    try:
        _save_receipt(agent, receipt)
    except PersonalAgentConnectivityError:
        pass

    if not _revoke_admin_membership_if_ours(owner_id, agent, uid=uid, receipt=receipt):
        return False
    if (receipt.get('phases') or {}).get('membership'):
        receipt = _mark_phase(receipt, 'membership_revoked', revoke_reason=reason)
        try:
            _save_receipt(agent, receipt)
        except PersonalAgentConnectivityError:
            pass
    return True

# HIVE-671: Connect verifies personal-agent id band + personal-{owner} org
