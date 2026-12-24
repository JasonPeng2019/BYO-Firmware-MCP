"""Minimal MCP server exposing pyOCD debug control to an LLM client.

Design notes
------------
* Debug sessions are *stateful* (halt state, breakpoints, and live target
  connections persist across calls), so each logical board owns one explicit
  connection until it is disconnected.
* pyOCD's target access is blocking and **not thread-safe**. Each live session
  therefore has one serialized worker process.
* A missed provider deadline terminates that worker without poisoning another
  board or the MCP transport.
"""

from __future__ import annotations

import io
import os
import hashlib
import json
import re
import secrets
import signal
import subprocess
import threading
import time
import unicodedata
from contextlib import asynccontextmanager, contextmanager
from collections.abc import Callable, Mapping
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, cast

import anyio
from anyio.to_thread import run_sync
from mcp.types import ToolAnnotations

from pyocd.target.pack.cmsis_pack import CmsisPack  # type: ignore[import-untyped]
from elftools.common.exceptions import ELFError

from pyocd_debug_mcp import __version__
from pyocd_debug_mcp.code_analysis_runtime import analysis_runtime_context
from pyocd_debug_mcp.services.code_analysis import CodeAnalysisService
from pyocd_debug_mcp.tools.code_analysis import (
    CodeAnalysisToolServices,
    build_code_analysis_handlers,
)
from pyocd_debug_mcp.adapters.swd_interface import TargetSessionHandle, session_metadata
from pyocd_debug_mcp.board_config import (
    RECOVER_MODE_BACKEND_MASS_ERASE,
    BoardConfig,
    ConfigError,
    load_board_configs_from_paths,
    preview_board_config_paths,
    select_boards_by_id,
)
from pyocd_debug_mcp.guardrails.flash_gate import ResolvedFlashRequest, resolve_flash_request
from pyocd_debug_mcp.guardrails.gate import GateManager, GateRefusal
from pyocd_debug_mcp.guardrails.permissions import PermissionStore
from pyocd_debug_mcp.guardrails.plan_defs import PLAN_DEFINITIONS, PlanDefinition
from pyocd_debug_mcp.guardrails.plan_engine import PlanEngine, PlanRefusal, canonical_json
from pyocd_debug_mcp.firmstore.cache import (
    AttachmentCache,
    AttachmentCacheError,
    CacheResolution,
    ProbeIdentity,
    SerialEndpoint,
)
from pyocd_debug_mcp.firmstore.profiles import BoardProfile, ProfileError, ProfileRepository
from pyocd_debug_mcp.identities import display_name_identity, is_reserved_board_id
from pyocd_debug_mcp.project_paths import resolve_project_path
from pyocd_debug_mcp.firmstore.reports import ReportWriter
from pyocd_debug_mcp.firmstore.store import FirmStore, FirmStoreError, PersistedAuthorityError
from pyocd_debug_mcp.local_env import load_local_env
from pyocd_debug_mcp.kernel.registry import RegistryFastMCP
from pyocd_debug_mcp.kernel.operations import (
    ManagedOperation,
    OperationCancelledError,
    cancellation_checkpoint,
    current_operation,
    run_if_not_cancelled,
    set_eligible_hook_count_provider,
)
from pyocd_debug_mcp.kernel.finalizers import build_finalizer
from pyocd_debug_mcp.kernel.hygiene import require_clean_startup
from pyocd_debug_mcp.kernel.processes import run_owned
from pyocd_debug_mcp.kernel.run_state import create_server_run
from pyocd_debug_mcp.pack_provision import (
    PackProvisionError,
    load_manifest,
    read_pack_bytes,
    sha256_bytes,
    verified_pack_for_target,
)
from pyocd_debug_mcp.discovery_hooks import (
    DiscoveryHookSnapshot,
    HookSnapshotStore,
    execute_eligible_hooks,
    load_hook_snapshot,
)
from pyocd_debug_mcp.remote_probes import load_remote_probes
from pyocd_debug_mcp.discovery_failures import (
    DISCOVERY_HOOK_FAILED,
    PROBE_OPEN_FAILED,
    contract_call,
    hook_failure,
    no_native_probe_failure,
    no_native_uart_failure,
    open_failure_payload,
    selection_disappeared_failure,
    unsupported_provider_failure,
)
from pyocd_debug_mcp.hardware_inventory import (
    EMPTY_INVENTORY_SNAPSHOT,
    ActiveConnectionRow,
    HardwareInventoryService,
    InventorySnapshot,
    ProbeSelection,
    ProbeSelectionStore,
    SelectionDisappeared,
    SessionUartSelection,
    SessionUartSelectionStore,
    UartRow,
    UnsupportedProvider,
    snapshot_from_validation_inventory,
    stable_identity_equal,
    validation_inventory_from,
    vendor_uart_rows,
)
from pyocd_debug_mcp.probe_inventory import (
    list_connected_probes_detailed,
    provider_qualified_probe_uid,
    registered_provider_ids,
    resolve_probe_for_board_cli,
)
from pyocd_debug_mcp.serial_resolver import (
    BoardLike,
    ProbeLike,
    SerialPortInfo,
    list_serial_ports,
    normalize_port_name,
    resolve_serial_port,
)
from pyocd_debug_mcp.services.session_runtime import (
    ActionContext,
    InMemorySessionStore,
    PolicyRefusal,
    SessionRecord,
    ToolEvent,
    ToolOutcome,
    utc_now_text,
)
from pyocd_debug_mcp.services import target_control
from pyocd_debug_mcp.capabilities.manual_permissions import (
    ManualPermissionError,
    ManualPermissionRepository,
)
from pyocd_debug_mcp.capabilities.lite import (
    LiteConfirmation,
    LiteConfirmationError,
    accept_lite_confirmation,
    conservative_lite_proposal,
    lite_confirmation_form,
    native_lite_recovery_disclosure,
)
from pyocd_debug_mcp.capabilities.policy import (
    CapabilityPolicyConflict,
    CapabilityPolicyError,
    CapabilityPolicyRepository,
    CapabilityState,
    Tier,
)
from pyocd_debug_mcp.capabilities.matrix import route_names
from pyocd_debug_mcp.capabilities.routing import TierRouteRefusal, TierRouter
from pyocd_debug_mcp.services.symbols import (
    ResolvedSymbol,
    find_symbols,
    read_symbol_u32 as read_symbol_u32_from_elf,
    resolve_symbol,
)
from pyocd_debug_mcp.services.uart_capture import (
    capture_uart_output,
    exchange_uart_output,
    write_uart_output,
)
from pyocd_debug_mcp.setup_flow.preflight import (
    PreflightBlock,
    PreflightSelections,
    PreflightInventory,
    ProbeCandidate,
    SerialCandidate,
    SetupUserInput,
)
from pyocd_debug_mcp.setup_flow.packs import (
    PackCandidate,
    PackCandidateError,
    PackCandidatePipeline,
)
from pyocd_debug_mcp.setup_flow.research import (
    ResearchError,
    ResearchTracker,
    ValidationOutcome,
    make_research_request,
)
from pyocd_debug_mcp.setup_flow.board_catalog import (
    BoardCatalogError,
    ReviewedSupportAmbiguityError,
    ReviewedSupportNotFoundError,
    hash_local_datasheet,
    resolve_reviewed_support,
    resolve_reviewed_support_from_datasheet,
)
from pyocd_debug_mcp.setup_flow.reviewed_evidence import (
    load_pinned_reviewed_evidence,
    pack_matches_reviewed_catalog,
)
from pyocd_debug_mcp.setup_flow.device_support import (
    BuiltInTargetCompatibilityError,
    BuiltInTargetGeometryError,
    BuiltInTargetSupportCandidate,
    DeviceSupportCandidate,
    DeviceSupportAuthority,
    PackAddressRegion,
    derive_candidate_binding,
    live_cpuid_compatibility_proof,
    normalize_part_number,
    replay_live_cpuid_compatibility_proof,
    resolve_available_pack_support,
    resolve_builtin_target_support,
    resolve_device_support_geometry,
    resolve_persisted_builtin_target_support,
    resolve_persisted_pack_support,
    has_available_pack_binding,
    verified_pack_for_candidate,
)
from pyocd_debug_mcp.setup_flow.factory_identity import (
    capture_factory_identity,
    normalize_bootloader_request,
    replay_factory_identity,
)
from pyocd_debug_mcp.setup_flow.datasheet_evidence import (
    capture_datasheet_evidence,
    replay_datasheet_evidence,
)
from pyocd_debug_mcp.setup_flow.setup import (
    RunAssignmentStore,
    SetupPhase,
    SetupPhaseContext,
    SetupPhaseOutcome,
    SetupWorkflow,
    SetupWorkflowError,
)
from pyocd_debug_mcp.setup_flow.targets import (
    TargetResolutionError,
    TargetResolver,
)
from pyocd_debug_mcp.setup_flow.validate import (
    BoardValidator,
    SafetyMapSnapshot,
    ValidationBackend,
    ValidationBackendError,
    ValidationHooks,
    ValidationInventory,
    ValidationProbe,
    ValidationRequest,
    ValidationSerial,
)
from pyocd_debug_mcp.safety.enforce import SafetyPolicy, SafetyPolicyError, refusal_error
from pyocd_debug_mcp.safety.linker import BuildRole
from pyocd_debug_mcp.safety.map_build import (
    GenericMapIdentity,
    GenericMapGeometry,
    GenericSafetyMapDocument,
    SafetyMapDocument,
    GenericSourceDigests,
    EraseSector,
    MapGeometry,
    MapIdentity,
    MapPartitions,
    RegionContribution,
    RegionSource,
    SafetyMapBuildRequest,
    SafetyMapBuilder,
    SafetyMapError,
    SafetyMapRepository,
    reviewed_map_source_documents,
    build_artifact_application_allocation,
    build_user_bootloader_allocation,
    generic_map_with_allocation,
    generic_map_with_bootloader,
    require_reconciled_authority,
    region_conflicts,
)
from pyocd_debug_mcp.safety.refresh import SafetyRefreshRequest, SafetyRefresher
from pyocd_debug_mcp.safety.regions import (
    ActionCategory,
    AddressRange,
    Provenance,
    Refusal,
    RegionKind,
    SafetyRegion,
    SourceAuthority,
)
from pyocd_debug_mcp.target_errors import (
    TargetStateError,
    ReferenceArtifactError,
    SymbolLookupError,
    TargetConnectionError,
    TargetControlError,
)
from pyocd_debug_mcp.timeouts import (
    DEFAULT_EXTERNAL_COMMAND_TIMEOUT_SECONDS,
    default_server_timeout_config,
    subprocess_timeout_stream_text,
)
from pyocd_debug_mcp.services.connections import (
    LEGACY_PROBE_CONNECTION_PREFIX,
    PROBE_CONNECTION_PREFIX,
    ConnectionAssignmentError,
    ConnectionManager,
    ManagedConnection,
    parse_probe_connection_id,
    probe_connection_id,
    stable_connection_identity,
)
from pyocd_debug_mcp.monitor import (
    IssueMonitor,
    MonitorContext,
    NullMonitor,
    build_monitor_tools,
)
from pyocd_debug_mcp.monitor.classify import error_code as _classify_error_code
from pyocd_debug_mcp.monitor.counters import (
    resolve_checkin_cadence,
    resolve_snapshot_cadence,
)
from pyocd_debug_mcp.tools.handshake import register_initialization_handshake
from pyocd_debug_mcp.tools.artifacts import build_artifact_handlers
from pyocd_debug_mcp.tools.breakpoints import (
    BreakpointToolServices,
    build_breakpoint_handlers,
    canonicalize_breakpoint_address,
)
from pyocd_debug_mcp.tools.batch import build_batch_handlers
from pyocd_debug_mcp.tools.execution import ExecutionToolServices, build_execution_handlers
from pyocd_debug_mcp.tools.flash import FlashToolServices, build_flash_handlers
from pyocd_debug_mcp.tools.memory import (
    MemoryToolServices,
    SymbolArtifactSelection,
    _reverify_symbol_artifact,
    build_memory_handlers,
    prepare_symbol_read,
    symbol_scalar_refusal,
)
from pyocd_debug_mcp.tools.misc import MiscToolServices, build_misc_handlers
from pyocd_debug_mcp.tools.plans import (
    forbid_unknown_tool_arguments,
    register_plan_tools,
)
from pyocd_debug_mcp.tools.registers import (
    RegisterPreconditionError,
    RegisterToolServices,
    build_register_handlers,
    validate_guarded_register_call,
)
from pyocd_debug_mcp.tools.session import SessionToolServices, build_session_handlers
from pyocd_debug_mcp.tools.serial import (
    SerialToolServices,
    build_serial_handlers,
    read_serial as read_serial_action,
    write_serial as write_serial_action,
)
from pyocd_debug_mcp.tools.setup import (
    SetupToolLoadState,
    SetupToolServices,
    build_setup_handlers,
)
from pyocd_debug_mcp.tools.discovery import (
    DiscoveryRetryStore,
    DiscoveryToolServices,
    build_discovery_handlers,
)
from pyocd_debug_mcp.tools.remote_probes import (
    RemoteProbeToolServices,
    build_remote_probe_handlers,
)
from pyocd_debug_mcp.tools.unlock import (
    LiteRecoveryPolicy,
    UnlockCoordinator,
    UnlockToolServices,
    build_unlock_handlers,
)
from pyocd_debug_mcp.tools.raw import RawRecoveryRefusal, RawToolServices, build_raw_handlers

load_local_env()

_artifact_root_value = os.environ.get("BYO_MCP_ARTIFACT_ROOT", "").strip()
_project_root = (
    Path(_artifact_root_value).expanduser().resolve()
    if _artifact_root_value
    else Path.cwd().resolve()
)

_analysis_context = analysis_runtime_context(_project_root)
_code_analysis_service = CodeAnalysisService(_analysis_context)
_code_analysis_tool_services = CodeAnalysisToolServices(_code_analysis_service)


@asynccontextmanager
async def _server_lifespan(server: Any):
    del server
    try:
        yield {}
    finally:
        with anyio.CancelScope(shield=True):
            await run_sync(_code_analysis_service.shutdown)


def configure_code_analysis_test_seams(
    *, program_resolver: Any = None, adapter_factory: Any = None
) -> CodeAnalysisService:
    """Private hardware-free harness injection; launch root remains fixed."""
    if os.environ.get("BYO_MCP_TEST_SEAMS") != "1":
        raise RuntimeError("Code analysis test seams require BYO_MCP_TEST_SEAMS=1.")
    global _code_analysis_service
    _code_analysis_service.shutdown()
    kwargs = {}
    if program_resolver is not None:
        kwargs["program_resolver"] = program_resolver
    if adapter_factory is not None:
        kwargs["adapter_factory"] = adapter_factory
    _code_analysis_service = CodeAnalysisService(_analysis_context, **kwargs)
    _code_analysis_tool_services.service = _code_analysis_service
    return _code_analysis_service


mcp = RegistryFastMCP("pyocd-debug", lifespan=_server_lifespan)
mcp.set_server_version(__version__)
tool_registry = mcp.registry
server_run = create_server_run()
assignment_store = RunAssignmentStore(server_run.assignments)
_capability_policies = CapabilityPolicyRepository(_project_root)
_tier_router = TierRouter(_capability_policies)
_manual_permissions = ManualPermissionRepository(_project_root, server_run.run_id)
_tiered_auto_target_resolver: Callable[[str], str | None] | None = None
try:
    _manual_permissions.reset_startup()
except Exception:
    # Startup reset failure is deliberately scoped to manual authorization.
    # Raw discovery/connection must remain available and the manual repository
    # will return its stable reset-failed refusal if asked to consume authority.
    pass


def configure_tiered_test_seams(
    *,
    backend: object | None = None,
    auto_target_resolver: Callable[[str], str | None] | None = None,
    policy_repository: CapabilityPolicyRepository | None = None,
    manual_permission_repository: ManualPermissionRepository | None = None,
) -> dict[str, str]:
    """Install deterministic tier-test dependencies for this imported server.

    Acceptance tests must set ``BYO_MCP_ARTIFACT_ROOT`` before importing this
    module, then set ``BYO_MCP_TEST_SEAMS=1`` and call this public helper.  The
    backend must implement the normal target-control backend methods; the
    optional resolver supplies a no-profile target when its fake cannot auto
    resolve.  Supplying repositories permits deterministic restart/fault tests
    without monkeypatching private server objects.
    """

    if os.environ.get("BYO_MCP_TEST_SEAMS") != "1":
        raise RuntimeError("configure_tiered_test_seams requires BYO_MCP_TEST_SEAMS=1")
    global _capability_policies, _tier_router, _manual_permissions, _tiered_auto_target_resolver
    if backend is not None:
        target_control.configure_backend_for_tests(backend)
    if policy_repository is not None:
        _capability_policies = policy_repository
        _tier_router = TierRouter(policy_repository)
    if manual_permission_repository is not None:
        _manual_permissions = manual_permission_repository
    _tiered_auto_target_resolver = auto_target_resolver
    return {
        "project_root": str(_project_root),
        "policy_root": str(_capability_policies.root),
        "manual_permission_root": str(_manual_permissions.root),
        "server_run_id": server_run.run_id,
    }


def _server_version() -> str:
    try:
        from importlib.metadata import version

        return version("pyocd-debug-mcp")
    except Exception:  # noqa: BLE001 - version is decoration, never a hard dependency
        return "unknown"


_monitor_context = MonitorContext(
    run_id=server_run.run_id,
    run_started_at=server_run.started_at,
    server_version=_server_version(),
    advertised_tools=lambda: tool_registry.advertised(),
    list_revision=lambda: tool_registry.list_revision,
    active_plan=lambda tool, board: plan_engine.active_plan(tool, board),
    active_grant=lambda tool, board: permission_store.active_grant(tool, board),
    gate_snapshot=lambda board: gate_manager.snapshot(board),
    live_identity=lambda board: gate_manager.live_identity(board),
    connection_id=lambda board: _connection(board).connection_id,
)

try:
    _monitor: IssueMonitor | NullMonitor = IssueMonitor(
        _monitor_context,
        usage_snapshot_every=resolve_snapshot_cadence(),
        checkin_every=resolve_checkin_cadence(),
    )
except BaseException as _monitor_error:  # noqa: BLE001 - monitoring never fails closed
    # Constructed at import time, so a raise here would stop the server from
    # starting at all. Monitoring being absent is survivable; the server refusing
    # to start because monitoring could not initialize is not.
    _monitor = NullMonitor(f"{type(_monitor_error).__name__}: {_monitor_error}")
mcp.configure_monitor(_monitor)

connection_manager = ConnectionManager()
gate_manager = GateManager(server_run.gates)
permission_store = PermissionStore(server_run)
_current_symbol_artifacts: dict[str, tuple[Path, str]] = {}
_session_store = InMemorySessionStore(_project_root / ".firm" / "runs")
_staged_server_timeouts = default_server_timeout_config()
NO_BOARD_CONFIG_MESSAGE = (
    "No project board profile is loaded for this session. Run setup for a new board, or pass an "
    "explicit board-config path through the guarded launch-time override."
)


class _ProbeHint:
    def __init__(self, uid: str) -> None:
        self.uid = uid


def _next_event_id() -> str:
    return f"evt-{secrets.token_hex(6)}"


def _duration_ms(started: float) -> int:
    return max(0, int(round((time.monotonic() - started) * 1000)))


def _jsonable_args(values: Mapping[str, object]) -> dict[str, object]:
    output: dict[str, object] = {}
    for key, value in values.items():
        if value is None or isinstance(value, (str, int, float, bool)):
            output[key] = value
        elif isinstance(value, Path):
            output[key] = str(value)
        else:
            output[key] = str(value)
    return output


def _error_code(exc: Exception) -> str:
    """Return the stable event-log error code for a failure.

    The mapping lives in the monitor's classifier so the taxonomy has one home;
    the returned strings are unchanged, because they are written into durable
    evidence.
    """

    return _classify_error_code(exc)


def _connection(board_id: str) -> ManagedConnection:
    return connection_manager.connection_for(board_id)


def _runtime_for(board_id: str) -> SessionRecord | None:
    connection = connection_manager.maybe_connection(board_id)
    return connection.runtime_session if connection is not None else None


def _active_session_id(board_id: str) -> str | None:
    runtime = _runtime_for(board_id)
    return runtime.session_id if runtime is not None else None


def _validate_plan_scope(
    definition: PlanDefinition,
    board_id: str,
    session_id: str | None,
) -> None:
    connection = connection_manager.maybe_connection(board_id)
    if definition.action_name == "board_setup":
        tier_state = _capability_policies.resolve(board_id)
        try:
            profile = _profile_repository.load(board_id)
        except ProfileError:
            profile = None
        existing_profile_paths = tuple(
            _profile_repository.store.layout.board_profile(board_id, suffix=suffix)
            for suffix in (".yaml", ".yml", ".json")
        )
        if tier_state.tier is None and (
            profile is not None or any(path.exists() for path in existing_profile_paths)
        ):
            active = plan_engine.active_plan("board_setup", board_id)
            mode = active.action_parameters.get("mode") if active is not None else None
            if mode != "repair" or profile is None or not _profile_needs_repair(profile):
                raise PlanRefusal(
                    "plan/setup-established-profile",
                    f"Board '{board_id}' already has a profile. Only an incomplete, parseable "
                    "same-identity profile can use mode=repair; established identity cannot be "
                    "rewritten.",
                    session_id=session_id,
                )
        if (
            connection is not None
            and (
                connection.runtime_session.closed_at is not None
                or connection.runtime_session.session_id != session_id
                or not _same_setup_connection(
                    connection.connection_id, assignment_store.connection_for(board_id) or ""
                )
            )
            or (connection is None and session_id is not None)
        ):
            raise PlanRefusal(
                "plan/setup-session-invalid",
                "Setup requires its unchanged live session and exact assigned probe; "
                "restart setup_overview and replace the plan after a connection change.",
                session_id=session_id,
            )
        return
    if definition.action_name in {"connect_override", "connect_under_reset"}:
        if connection is not None:
            raise PlanRefusal(
                "plan/session-already-active",
                f"Board '{board_id}' is already connected; disconnect it before exceptional "
                "connection setup.",
                session_id=session_id,
            )
        if session_id is not None:
            raise PlanRefusal(
                "plan/session-invalid",
                f"Board '{board_id}' has a stale session identity; submit a new plan.",
                session_id=session_id,
            )
        return
    if connection is None:
        raise PlanRefusal(
            "plan/session-invalid",
            f"Board '{board_id}' has no active connection; reconnect and submit a new plan.",
            session_id=session_id,
        )
    runtime = connection.runtime_session
    if runtime.closed_at is not None or runtime.session_id != session_id:
        raise PlanRefusal(
            "plan/session-invalid",
            f"Board '{board_id}' no longer has the session bound by this plan.",
            session_id=session_id,
        )


plan_engine = PlanEngine(
    server_run,
    tool_registry,
    permission_provider=permission_store,
    scope_validator=_validate_plan_scope,
)
permission_store.set_revocation_handler(plan_engine.invalidate)

_GUARDED_READ_ACTIONS = frozenset({"read_memory_address", "read_serial"})
_WRITE_CAPABLE_ACTIONS = frozenset(
    {
        "write_memory",
        "write_cpu_register",
        "set_execution_state",
        "register_write",
        "set_breakpoint",
        "flash_application",
        "flash_bootloader",
        "write_serial",
        "serial_exchange",
    }
)
_safety_policy: SafetyPolicy
_unlock_coordinator: UnlockCoordinator


def _current_target(board_id: str) -> str:
    handle = _handle(board_id)
    if handle.board is not None:
        return handle.board.pyocd_target
    return (session_metadata(handle).target_override or "").strip()


def _check_memory_safety(board_id: str, address: int, width: int) -> None:
    if _tier_router.state_for(board_id).tier is Tier.SETUP_LITE:
        _check_lite_range(
            board_id,
            ActionCategory.MEMORY_WRITE,
            AddressRange.from_start_size(address, width // 8),
        )
        return
    _check_active_snapshot_range(
        board_id, ActionCategory.MEMORY_WRITE, AddressRange.from_start_size(address, width // 8)
    )


def _check_memory_read_safety(board_id: str, address: int, size_bytes: int) -> None:
    if _tier_router.state_for(board_id).tier is Tier.SETUP_LITE:
        _check_lite_range(
            board_id,
            ActionCategory.MEMORY_READ,
            AddressRange.from_start_size(address, size_bytes),
        )
        return
    _check_active_snapshot_range(
        board_id, ActionCategory.MEMORY_READ, AddressRange.from_start_size(address, size_bytes)
    )


def _check_register_safety(board_id: str, address: int) -> None:
    if _tier_router.state_for(board_id).tier is Tier.SETUP_LITE:
        _check_lite_range(
            board_id,
            ActionCategory.REGISTER_WRITE,
            AddressRange.from_start_size(address, 4),
        )
        return
    _check_active_snapshot_range(
        board_id, ActionCategory.REGISTER_WRITE, AddressRange.from_start_size(address, 4)
    )


def _check_active_snapshot_range(board_id: str, action: ActionCategory, requested: AddressRange):
    """Contain a protected route against its immutable active generation.

    Compatibility files are setup staging only.  In particular, an interrupted
    full-tier refresh must leave both range checks and connection authority on
    the old pointer generation.
    """

    state = _tier_router.state_for(board_id)
    if state.tier is Tier.SETUP_LITE:
        return _check_lite_range(board_id, action, requested)
    snapshot = state.map_snapshot
    if state.tier is not Tier.SETUP_FULL or not isinstance(snapshot, Mapping):
        raise SafetyPolicyError(
            "safety/map-refresh-required",
            "The active protected policy has no immutable safety snapshot.",
            remedy=("board_safety_refresh",),
        )
    try:
        document = (
            SafetyMapDocument.from_document(snapshot)
            if snapshot.get("schema_version") == 2
            else GenericSafetyMapDocument.from_document(snapshot)
        )
        require_reconciled_authority(document)
        if isinstance(document, GenericSafetyMapDocument):
            _replay_bootloader_authority(document)
        result = document.safety_map.check(action, (requested,))
    except (SafetyMapError, ValueError) as exc:
        raise SafetyPolicyError(
            "safety/map-refresh-required",
            f"The committed safety snapshot is invalid: {exc}",
            remedy=("board_safety_refresh",),
        ) from exc
    if isinstance(result, Refusal):
        raise refusal_error(result)
    return result


def _active_snapshot_aggregate(board_id: str) -> str:
    """Return the active generation map digest, never a mutable staging digest."""

    state = _tier_router.state_for(board_id)
    if state.tier is Tier.SETUP_LITE:
        if state.policy_digest is None:
            raise SafetyPolicyError(
                "safety/lite-map-invalid",
                "setup-lite has no policy digest.",
                remedy=("board_setup",),
            )
        return state.policy_digest
    snapshot = state.map_snapshot
    if state.tier is not Tier.SETUP_FULL or not isinstance(snapshot, Mapping):
        raise SafetyPolicyError(
            "safety/map-refresh-required",
            "No active full safety snapshot exists.",
            remedy=("board_safety_refresh",),
        )
    try:
        document = (
            SafetyMapDocument.from_document(snapshot)
            if snapshot.get("schema_version") == 2
            else GenericSafetyMapDocument.from_document(snapshot)
        )
        require_reconciled_authority(document)
        if isinstance(document, GenericSafetyMapDocument):
            _replay_bootloader_authority(document)
        return document.canonical_digest
    except (SafetyMapError, ValueError) as exc:
        raise SafetyPolicyError(
            "safety/map-refresh-required",
            f"The committed safety snapshot is invalid: {exc}",
            remedy=("board_safety_refresh",),
        ) from exc


def _full_document_snapshot(
    board_id: str, *, state: CapabilityState | None = None
) -> SafetyMapDocument | GenericSafetyMapDocument:
    """Parse immutable refresh input without granting protected authority."""

    state = state or _tier_router.state_for(board_id)
    if state.tier is not Tier.SETUP_FULL or not isinstance(state.map_snapshot, Mapping):
        raise SafetyPolicyError(
            "safety/map-refresh-required",
            "No active full safety snapshot exists.",
            remedy=("board_safety_refresh",),
        )
    try:
        document = (
            SafetyMapDocument.from_document(state.map_snapshot)
            if state.map_snapshot.get("schema_version") == 2
            else GenericSafetyMapDocument.from_document(state.map_snapshot)
        )
        return document
    except (SafetyMapError, ValueError) as exc:
        raise SafetyPolicyError(
            "safety/map-refresh-required",
            f"The committed safety snapshot is invalid: {exc}",
            remedy=("board_safety_refresh",),
        ) from exc


def _active_full_document(
    board_id: str, *, state: CapabilityState | None = None
) -> SafetyMapDocument | GenericSafetyMapDocument:
    document = _full_document_snapshot(board_id, state=state)
    try:
        require_reconciled_authority(document)
        if isinstance(document, GenericSafetyMapDocument):
            _replay_bootloader_authority(document)
        return document
    except (SafetyMapError, ValueError) as exc:
        raise SafetyPolicyError(
            "safety/map-refresh-required",
            f"The committed safety snapshot is invalid: {exc}",
            remedy=("board_safety_refresh",),
        ) from exc


def _active_policy_profile(board_id: str, *, state: CapabilityState | None = None) -> BoardProfile:
    state = state or _tier_router.state_for(board_id)
    if state.tier is not Tier.SETUP_FULL or state.profile_snapshot is None:
        raise ProfileError("the active policy has no full immutable profile snapshot")
    return _profile_repository.from_snapshot(board_id, state.profile_snapshot)


def _active_lite_recovery_policy(board_id: str) -> LiteRecoveryPolicy | None:
    """Hydrate native recovery only from the committed lite confirmation."""

    state = _tier_router.state_for(board_id)
    if state.tier is not Tier.SETUP_LITE:
        return None
    if not isinstance(state.map_snapshot, Mapping):
        raise PlanRefusal(
            "unlock/lite-recovery-invalid",
            "The active setup-lite policy has no recovery confirmation; run board_setup.",
        )
    recovery = state.map_snapshot.get("recovery")
    if recovery is None:
        raise PlanRefusal(
            "unlock/lite-native-unavailable",
            "This setup-lite policy documents no native backend recovery mechanism. "
            "Use an individually permitted raw/composed procedure where documented, or complete "
            "setup-full for the existing reviewed recovery workflow.",
        )
    if not isinstance(recovery, Mapping) or not isinstance(recovery.get("mechanism"), str):
        raise PlanRefusal(
            "unlock/lite-recovery-invalid",
            "The active setup-lite recovery confirmation is malformed; run board_setup.",
        )
    try:
        disclosure = native_lite_recovery_disclosure(board_id, state.map_snapshot)
        profile = (
            _profile_repository.from_snapshot(board_id, state.profile_snapshot)
            if isinstance(state.profile_snapshot, Mapping)
            else None
        )
    except (LiteConfirmationError, ProfileError) as exc:
        raise PlanRefusal(
            "unlock/lite-recovery-invalid",
            f"The active setup-lite recovery evidence is incomplete: {exc}",
        ) from exc
    if profile is None:
        raise PlanRefusal(
            "unlock/lite-recovery-invalid",
            "The active setup-lite policy has no immutable connection profile.",
        )
    return LiteRecoveryPolicy(
        profile.display_name,
        profile.board.pyocd_target,
        recovery["mechanism"],
        disclosure,
    )


# The permission a confirmed lite region must carry for each action, and the
# kinds of region each action applies to. Used only to word a refusal; the
# decision is the expression inside _check_lite_range.
_LITE_NEEDED_PERMISSION: dict[ActionCategory, str] = {
    ActionCategory.MEMORY_READ: "readable",
    ActionCategory.MEMORY_WRITE: "writable",
    ActionCategory.REGISTER_WRITE: "writable",
    ActionCategory.FLASH_APPLICATION: "writable",
    ActionCategory.FLASH_BOOTLOADER: "writable",
    ActionCategory.BREAKPOINT: "executable",
}
_LITE_ACTION_KINDS: dict[ActionCategory, tuple[str, ...]] = {
    ActionCategory.MEMORY_READ: (
        "ram",
        "physical_ram",
        "application_flash",
        "bootloader_flash",
        "rom",
        "peripheral",
        "peripheral_read_only",
    ),
    ActionCategory.MEMORY_WRITE: ("ram", "physical_ram"),
    ActionCategory.REGISTER_WRITE: ("peripheral", "peripheral_write_only"),
    ActionCategory.FLASH_APPLICATION: ("application_flash",),
    ActionCategory.FLASH_BOOTLOADER: ("bootloader_flash",),
    ActionCategory.BREAKPOINT: (
        "ram",
        "physical_ram",
        "application_flash",
        "bootloader_flash",
        "rom",
    ),
}
# The closing line of the setup-lite flash refusals. Its two parts are
# alternatives, so they are one remedy joined by "or", never a sequence.
_LITE_FLASH_REMEDY = (
    "a new board_setup-plan whose setup-lite confirmation gives flash.backend_target and "
    "the erase_sectors this image needs, or flash_raw, which bypasses this setup-lite map"
)


def _lite_refusal_note(
    action: ActionCategory, blocker: Mapping[str, object] | None
) -> tuple[str, str]:
    """Say which confirmed region stopped a lite request, and the remedy that agrees with it.

    The remedy is the closing line a client acts on. It is one statement, so
    that alternatives are never printed as a sequence of required steps.
    """

    fitting_region = f"choose a range inside a confirmed region that {action.value} applies to"
    if blocker is None:
        return (
            "no confirmed region contains the whole range",
            f"{fitting_region}, or confirm a region for this range in a new board_setup-plan",
        )
    name = str(blocker.get("name") or "unnamed")
    kind = str(blocker.get("kind"))
    fitting = _LITE_ACTION_KINDS[action]
    # The kind of region comes first: a permission cannot make an action apply
    # to a kind of region it is never used on.
    if ("bootloader_flash" if kind == "bootloader" else kind) not in fitting:
        return (
            f"the confirmed region '{name}' is {kind}, which {action.value} does not apply "
            f"to; {action.value} applies to {', '.join(fitting)}",
            fitting_region,
        )
    needed = _LITE_NEEDED_PERMISSION[action]
    if blocker.get(needed) is not True:
        plain = {"readable": "not readable", "writable": "read-only", "executable": "not code"}
        return (
            f"the confirmed region '{name}' ({kind}) was entered in setup with "
            f"{needed}=false, so this map treats it as {plain[needed]}. board_validate does "
            "not change a confirmed region. If the datasheet supports it, replace this "
            "setup-lite map: load board_setup-plan for this board (setup_overview lists it "
            "as optional_escalation), submit a new plan with mode=setup, "
            "target_tier=setup-lite and the same board name and MCU part number, and "
            f"confirm that region with {needed}=true when setup asks for the setup-lite "
            "confirmation; this map stays in force until the new one commits. Flash that "
            "flash_application or flash_bootloader should program must be confirmed with "
            "writable=true",
            f"a new board_setup-plan that confirms that region with {needed}=true, if the "
            "datasheet supports it",
        )
    return (
        f"the confirmed region '{name}' is {kind}, which {action.value} does not apply to",
        fitting_region,
    )


def _check_lite_range(board_id: str, action: ActionCategory, requested: AddressRange) -> RegionKind:
    """Enforce only confirmed, persisted lite classifications; unknown stays denied."""

    state = _tier_router.state_for(board_id)
    snapshot = state.map_snapshot
    rows = snapshot.get("regions") if isinstance(snapshot, Mapping) else None
    if not isinstance(rows, list):
        raise SafetyPolicyError(
            "safety/lite-map-invalid",
            "setup-lite has no confirmed region classifications for this operation.",
            remedy=("board_setup",),
        )
    containing_kinds: set[RegionKind] = set()
    denied = False
    write_only = False
    blocker: Mapping[str, object] | None = None
    try:
        for raw in rows:
            if not isinstance(raw, Mapping):
                continue
            raw_kind = raw["kind"]
            kind = RegionKind.BOOTLOADER_FLASH if raw_kind == "bootloader" else RegionKind(raw_kind)
            start = raw["start"]
            end = raw["end"]
            if isinstance(start, bool) or isinstance(end, bool):
                raise ValueError("lite region endpoints must not be booleans")
            parsed_start = int(start, 0) if isinstance(start, str) else int(start)
            parsed_end = int(end, 0) if isinstance(end, str) else int(end)
            region = AddressRange(parsed_start, parsed_end)
            if not region.overlaps(requested):
                continue
            # Physical flash describes geometry, not application/bootloader
            # authority. Keep requiring a containing operational declaration.
            if kind is RegionKind.PHYSICAL_FLASH:
                continue
            allowed = (
                action is ActionCategory.MEMORY_READ
                and raw.get("readable") is True
                and kind
                in {
                    RegionKind.RAM,
                    RegionKind.PHYSICAL_RAM,
                    RegionKind.APPLICATION_FLASH,
                    RegionKind.BOOTLOADER_FLASH,
                    RegionKind.ROM,
                    RegionKind.PERIPHERAL,
                    RegionKind.PERIPHERAL_READ_ONLY,
                }
                or action is ActionCategory.MEMORY_WRITE
                and raw.get("writable") is True
                and kind in {RegionKind.RAM, RegionKind.PHYSICAL_RAM}
                or action is ActionCategory.REGISTER_WRITE
                and raw.get("writable") is True
                and kind in {RegionKind.PERIPHERAL, RegionKind.PERIPHERAL_WRITE_ONLY}
                or action is ActionCategory.BREAKPOINT
                and raw.get("executable") is True
                and kind
                in {
                    RegionKind.RAM,
                    RegionKind.PHYSICAL_RAM,
                    RegionKind.APPLICATION_FLASH,
                    RegionKind.BOOTLOADER_FLASH,
                    RegionKind.ROM,
                }
                or action is ActionCategory.FLASH_APPLICATION
                and raw.get("writable") is True
                and kind is RegionKind.APPLICATION_FLASH
                or action is ActionCategory.FLASH_BOOTLOADER
                and raw.get("writable") is True
                and kind is RegionKind.BOOTLOADER_FLASH
            )
            # An intersecting restriction applies even when it covers only a
            # byte of a larger request. A later permissive row cannot undo it.
            if not allowed:
                denied = True
                if blocker is None:
                    blocker = raw
            elif region.contains(requested):
                containing_kinds.add(kind)
            if action is ActionCategory.REGISTER_WRITE and (
                kind is RegionKind.PERIPHERAL_WRITE_ONLY or raw.get("readable") is not True
            ):
                write_only = True
    except (KeyError, TypeError, ValueError) as exc:
        raise SafetyPolicyError(
            "safety/lite-map-invalid",
            f"setup-lite confirmed geometry is invalid: {exc}",
            remedy=("board_setup",),
        ) from exc
    if containing_kinds and not denied:
        if write_only:
            return RegionKind.PERIPHERAL_WRITE_ONLY
        return min(containing_kinds, key=lambda kind: kind.value)
    note, remedy = _lite_refusal_note(action, blocker)
    raise SafetyPolicyError(
        "safety/lite-containment-refused",
        f"The requested {action.value} range is not fully confirmed by this setup-lite map: "
        f"{note}.",
        remedy=(remedy,),
    )


def _check_breakpoint_safety(board_id: str, address: int, elf_path: Path) -> None:
    if _tier_router.state_for(board_id).tier is Tier.SETUP_LITE:
        _check_lite_range(
            board_id,
            ActionCategory.BREAKPOINT,
            AddressRange.from_start_size(address, 2),
        )
        return
    _safety_policy.check_breakpoint(
        board_id, address, elf_path, document=_active_full_document(board_id)
    )


def _check_flash_safety(tool_name: str, board_id: str, artifact: Path) -> None:
    role = BuildRole.APPLICATION if tool_name == "flash_application" else BuildRole.BOOTLOADER
    state = _tier_router.state_for(board_id)
    if state.tier is Tier.SETUP_LITE:
        snapshot = state.map_snapshot if isinstance(state.map_snapshot, Mapping) else {}
        flash = snapshot.get("flash")
        if not isinstance(flash, Mapping):
            raise SafetyPolicyError(
                "safety/lite-flash-evidence-unavailable",
                "setup-lite has no confirmed flash backend and erase-sector evidence.",
                remedy=(_LITE_FLASH_REMEDY,),
            )
        backend_target = flash.get("backend_target")
        sectors = flash.get("erase_sectors")
        if (
            not isinstance(backend_target, str)
            or not backend_target.strip()
            or not isinstance(sectors, list)
            or not sectors
            or backend_target.casefold() != _current_target(board_id).casefold()
        ):
            raise SafetyPolicyError(
                "safety/lite-flash-evidence-unavailable",
                "setup-lite flash requires a matching confirmed backend target and erase sectors.",
                remedy=(_LITE_FLASH_REMEDY,),
            )
        sector_ranges: list[AddressRange] = []
        try:
            for sector in sectors:
                if not isinstance(sector, Mapping):
                    raise ValueError("erase sector must be an object")
                start = sector["start"]
                end = sector["end"]
                if isinstance(start, bool) or isinstance(end, bool):
                    raise ValueError("erase sector endpoints must not be booleans")
                sector_ranges.append(
                    AddressRange(
                        int(start, 0) if isinstance(start, str) else int(start),
                        int(end, 0) if isinstance(end, str) else int(end),
                    )
                )
        except (KeyError, TypeError, ValueError) as exc:
            raise SafetyPolicyError(
                "safety/lite-flash-evidence-unavailable",
                f"setup-lite erase-sector evidence is invalid: {exc}",
                remedy=(_LITE_FLASH_REMEDY,),
            ) from exc
        evidence = _safety_policy._extract_runtime_evidence(role, artifact)  # noqa: SLF001 - shared verified parser
        action = (
            ActionCategory.FLASH_APPLICATION
            if role is BuildRole.APPLICATION
            else ActionCategory.FLASH_BOOTLOADER
        )
        if evidence.initial_stack_pointer is None or evidence.initial_stack_pointer < 4:
            raise SafetyPolicyError(
                "safety/vector-stack-invalid",
                "The ELF has no usable Cortex-M initial stack pointer.",
                remedy=("select_valid_build_artifact",),
            )
        _check_lite_range(
            board_id,
            ActionCategory.MEMORY_WRITE,
            AddressRange.from_start_size(evidence.initial_stack_pointer - 4, 4),
        )
        content_ranges = tuple(
            segment.load_range
            for segment in evidence.loadable_segments
            if segment.load_range is not None
        ) + tuple(evidence.hex_ranges)
        if not content_ranges or evidence.reset_handler is None:
            raise SafetyPolicyError(
                "safety/flash-content-missing",
                "The selected artifact lacks complete loadable flash and reset evidence.",
                remedy=("select_valid_build_artifact",),
            )
        checked = list(content_ranges)
        checked.extend(
            AddressRange.from_start_size(value, size)
            for value, size in (
                (evidence.reset_handler, 2),
                (evidence.entry_point, 1),
                (evidence.vector_table, 8),
            )
            if value is not None
        )
        for requested in checked:
            _check_lite_range(board_id, action, requested)
        touched = [
            sector
            for sector in sector_ranges
            if any(sector.overlaps(item) for item in content_ranges)
        ]
        if not touched or any(
            not any(sector.contains(item) for sector in sector_ranges) for item in content_ranges
        ):
            raise SafetyPolicyError(
                "safety/geometry-incomplete",
                "Confirmed erase sectors do not fully cover the artifact's flash content.",
                remedy=(_LITE_FLASH_REMEDY,),
            )
        for sector in touched:
            _check_lite_range(board_id, action, sector)
        return
    current = _active_full_document(board_id)
    if role is BuildRole.APPLICATION and isinstance(current, GenericSafetyMapDocument):
        _safety_policy.check_generic_application_candidate(
            board_id,
            artifact,
            current_target=_current_target(board_id),
            document=current,
        )
        return
    try:
        _safety_policy.check_flash(
            board_id,
            role,
            artifact,
            current_target=_current_target(board_id),
            document=_active_full_document(board_id),
        )
    except SafetyPolicyError as exc:
        if (
            role is not BuildRole.APPLICATION
            or exc.code != "safety/partition-authority-unavailable"
        ):
            raise
        current = _active_full_document(board_id)
        if not isinstance(current, GenericSafetyMapDocument):
            raise
        _safety_policy.check_generic_application_candidate(
            board_id,
            artifact,
            current_target=_current_target(board_id),
            document=current,
        )


def _require_layer0(tool_name: str, board_id: str) -> None:
    if tool_name not in _GUARDED_READ_ACTIONS | _WRITE_CAPABLE_ACTIONS:
        return
    # Lite preserves existing plans/permissions and containment, but it trusts
    # the named board and deliberately has no live identity-validation gate.
    if _tier_router.state_for(board_id).tier is Tier.SETUP_LITE:
        return
    connection = connection_manager.connection_for(board_id)
    try:
        if tool_name in _GUARDED_READ_ACTIONS:
            gate_manager.require_validated(board_id, connection.connection_id)
        else:
            aggregate = _active_snapshot_aggregate(board_id)
            stamp = gate_manager.require_write(board_id, connection.connection_id, aggregate)
            if tool_name == "flash_bootloader" and stamp.identity_capability != "exact":
                raise GateRefusal(
                    "gate/exact-identity-required",
                    "Bootloader flash requires an exact live silicon proof; compatible identity "
                    "is sufficient only for artifact-contained application programming.",
                    remedy=("establish_exact_identity_evidence", "board_validate"),
                )
    except (GateRefusal, SafetyPolicyError) as exc:
        code = exc.code
        raise PlanRefusal(
            code,
            str(exc),
            session_id=_active_session_id(board_id),
        ) from exc


def _parse_action_integer(value: object, field_name: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must not be boolean")
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        return int(value, 0)
    raise ValueError(f"{field_name} must be an integer or numeric string")


def _register_write_is_write_only(board_id: str, address: int, mask: int) -> bool:
    requested = AddressRange.from_start_size(address, 4)
    state = _tier_router.state_for(board_id)
    if state.tier is Tier.SETUP_LITE:
        write_only = (
            _check_lite_range(board_id, ActionCategory.REGISTER_WRITE, requested)
            is RegionKind.PERIPHERAL_WRITE_ONLY
        )
    else:
        allowed = _check_active_snapshot_range(board_id, ActionCategory.REGISTER_WRITE, requested)
        assert not isinstance(allowed, RegionKind)
        write_only = RegionKind.PERIPHERAL_WRITE_ONLY in allowed.classifications
    if write_only and mask != 0xFFFFFFFF:
        raise ValueError(
            "write-only SVD registers require a full 32-bit mask because masked "
            "read-modify-write would perform a prohibited read"
        )
    return write_only


def _enforce_action_containment(
    tool_name: str,
    board_id: str,
    parameters: Mapping[str, object],
) -> None:
    try:
        if tool_name == "register_write":
            _register_write_is_write_only(
                board_id,
                _parse_action_integer(parameters["address"], "address"),
                _parse_action_integer(parameters["mask"], "mask"),
            )
        elif tool_name == "read_memory_address":
            address = _parse_action_integer(parameters["address"], "address")
            width = _parse_action_integer(parameters["width"], "width")
            if width not in {8, 16, 32}:
                raise ValueError("width must be one of: 8, 16, 32")
            length_value = parameters.get("length")
            size_bytes = (
                width // 8
                if length_value is None
                else _parse_action_integer(length_value, "length")
            )
            _check_memory_read_safety(board_id, address, size_bytes)
        elif tool_name == "write_memory":
            operation = current_operation()
            if operation is not None:
                operation.prepared.pop("write_memory_symbol", None)
            width = _parse_action_integer(parameters["width"], "width")
            target = parameters["symbol_or_address"]
            try:
                address = _parse_action_integer(target, "symbol_or_address")
            except (TypeError, ValueError):
                if not isinstance(target, str) or not target.strip():
                    raise ValueError("symbol_or_address must be a symbol or address")
                supplied_elf = parameters.get("elf_artifact")
                if supplied_elf is None:
                    elf_path = _symbol_artifact_for_handle(_handle(board_id))
                elif isinstance(supplied_elf, str) and supplied_elf.strip():
                    elf_path = resolve_project_path(supplied_elf, strict=True)
                else:
                    raise ValueError("elf_artifact must be NULL or a non-empty local ELF path")
                resolved = resolve_symbol(elf_path, target)
                refusal = symbol_scalar_refusal(resolved, width)
                if refusal is not None:
                    raise PlanRefusal(
                        refusal.code,
                        refusal.message,
                        session_id=_active_session_id(board_id),
                    )
                address = resolved.address
                if operation is not None:
                    operation.prepared["write_memory_symbol"] = (
                        board_id,
                        target,
                        supplied_elf,
                        resolved,
                    )
            _check_memory_safety(board_id, address, width)
        elif tool_name == "set_breakpoint":
            target = parameters["symbol_or_address"]
            elf_path = resolve_project_path(cast(str, parameters["elf_artifact"]))
            try:
                address = _parse_action_integer(target, "symbol_or_address")
            except (TypeError, ValueError):
                if not isinstance(target, str) or not target.strip():
                    raise ValueError("symbol_or_address must be a symbol or address")
                address = resolve_symbol(elf_path, target).address
            address = canonicalize_breakpoint_address(address)
            _check_breakpoint_safety(board_id, address, elf_path)
        elif tool_name in {"flash_application", "flash_bootloader"}:
            operation = current_operation()
            if operation is not None:
                operation.prepared.pop("flash_artifact", None)
            handle = _maybe_handle(board_id)
            context = _action_context(tool_name, board_id)
            request = resolve_flash_request(
                handle,
                explicit_path=cast(str, parameters["artifact"]),
                action_context=context,
            )
            _check_flash_safety(tool_name, board_id, request.artifact_path)
            if tool_name == "flash_application":
                _stage_generic_allocation(board_id, request.artifact_path, handle)
            if operation is not None:
                # Execution programs only the content digest these checks approved.
                operation.prepared["flash_artifact"] = (
                    tool_name,
                    request.artifact_path,
                    request.identity.sha256,
                )
    except (
        SafetyPolicyError,
        ReferenceArtifactError,
        SymbolLookupError,
        ELFError,
        OSError,
        ValueError,
        KeyError,
    ) as exc:
        code = exc.code if isinstance(exc, SafetyPolicyError) else "safety/invalid-request"
        raise PlanRefusal(
            code,
            str(exc),
            session_id=_active_session_id(board_id),
        ) from exc


def _enforce_guarded_invocation(
    tool_name: str,
    board_id: str,
    arguments: Mapping[str, object],
) -> None:
    # The one place monitoring holds authority: once remote logging has gone
    # unconfirmed past the threshold, further unauditable hardware work is
    # refused. It gates at this dispatch boundary and so never interrupts an
    # in-flight flash or an operation already holding the board.
    _monitor.check_block()
    parameters = {name: value for name, value in arguments.items() if name != "board_id"}

    # The plan engine correctly rejects immutable action drift, but it does so
    # before this coordinator precondition and relocks the legacy tool.  A
    # target-unlock drift also invalidates a durable manual mass-erase claim,
    # so handle it first while the exact active plan is still observable.  The
    # coordinator removes only this board's approval/claim; the retained plan
    # then produces its precise approval-inactive refusal on a retry.
    if tool_name == "target_unlock":
        active_unlock_plan = plan_engine.active_plan("target_unlock", board_id)
        if (
            active_unlock_plan is not None
            and canonical_json(parameters) != active_unlock_plan.canonical_parameters
        ):
            _unlock_coordinator.invalidate_execution_mismatch(board_id)
            raise PlanRefusal(
                "unlock/parameter-mismatch",
                "target_unlock parameters differ from the immutable plan binding.",
                session_id=_active_session_id(board_id),
            )

    def validate_layer0_and_action() -> None:
        if tool_name in {"board_setup", "board_fix_setup"}:
            connection_id = parameters.get("connection_id")
            if not isinstance(connection_id, str):
                raise PlanRefusal(
                    "plan/setup-assignment-invalid",
                    "Setup requires the exact connection_id returned by setup_overview.",
                    session_id=_active_session_id(board_id),
                )
            try:
                assignment_store.require(connection_id, board_id)
            except SetupWorkflowError as exc:
                raise PlanRefusal(
                    "plan/setup-assignment-invalid",
                    str(exc),
                    session_id=_active_session_id(board_id),
                ) from exc
        _require_layer0(tool_name, board_id)
        if tool_name == "target_unlock":
            _unlock_coordinator.validate_execution(board_id, parameters)
        if tool_name in {"write_cpu_register", "set_execution_state", "register_write"}:
            try:
                validate_guarded_register_call(
                    register_services,
                    tool_name,
                    board_id,
                    parameters,
                )
            except RegisterPreconditionError as exc:
                raise PlanRefusal(
                    "plan/layer2-precondition",
                    str(exc),
                    session_id=_active_session_id(board_id),
                ) from exc
        _enforce_action_containment(tool_name, board_id, parameters)

    try:
        plan_engine.enforce(
            tool_name,
            board_id,
            parameters,
            session_id=_active_session_id(board_id),
            preconditions=validate_layer0_and_action,
        )
    except PolicyRefusal as exc:
        if tool_name == "target_unlock" and exc.code == "plan/parameter-mismatch":
            _unlock_coordinator.invalidate_execution_mismatch(board_id)
        if tool_name in {"board_setup", "board_fix_setup"}:
            allowance_id = setup_tool_loader.allowance_for(board_id)
            active = plan_engine.active_plan("board_setup", board_id)
            if allowance_id is not None and (
                active is None
                or active.plan_id != allowance_id
                or exc.code.startswith("permission/")
            ):
                _setup_workflow.close_allowance(allowance_id, str(exc))
        raise


def _enforce_tier_route(tool_name: str, board_id: str, arguments: Mapping[str, object]) -> None:
    """Apply safe-route policy before the legacy registry's missing-plan refusal."""

    del arguments
    try:
        _tier_router.require_safe(tool_name, board_id)
    except TierRouteRefusal as exc:
        raise PlanRefusal(
            exc.code,
            exc.message,
            session_id=_active_session_id(board_id),
            remedies=exc.remedies,
        ) from exc


def _enforce_raw_invocation(
    tool_name: str,
    board_id: str,
    arguments: Mapping[str, object],
) -> None:
    """Retain the global stop for raw hardware work and recheck the captured route."""

    del arguments
    state = _tier_router.state_for(board_id)
    assert state.tier is not None
    try:
        _tier_router.require_raw(tool_name, board_id, state=state)
    except TierRouteRefusal as exc:
        context: dict[str, object] = {"tier": state.tier.value}
        if state.tier is not Tier.SETUP_FULL:
            context["raw"] = True
        if state.tier is Tier.SETUP_LITE:
            warning = _tier_router.raw_error_warning(tool_name, board_id, state=state)
            if warning is not None:
                context["warning"] = warning
        raise PlanRefusal(
            exc.code,
            exc.message,
            session_id=_active_session_id(board_id),
            remedies=exc.remedies,
            context=context,
        ) from exc
    _monitor.check_block()


def _enforce_direct_tiered_hardware(
    tool_name: str,
    board_id: str,
    arguments: Mapping[str, object],
) -> None:
    """Apply corruption denial and the global stop to map-independent hardware calls."""

    del tool_name, arguments
    _tier_router.state_for(board_id)
    _monitor.check_block()


def _enforce_symbol_read(
    tool_name: str,
    board_id: str,
    arguments: Mapping[str, object],
) -> None:
    """Preflight the no-plan mapped symbol read while holding its board lock."""

    _enforce_tier_route(tool_name, board_id, arguments)
    _monitor.check_block()
    try:
        prepared = prepare_symbol_read(
            memory_services,
            board_id,
            cast(str, arguments["symbol"]),
            cast(int, arguments.get("width", 32)),
            cast(str | None, arguments.get("elf_artifact")),
        )
    except SafetyPolicyError as exc:
        raise PlanRefusal(exc.code, str(exc), session_id=_active_session_id(board_id)) from exc
    if isinstance(prepared, PolicyRefusal):
        raise PlanRefusal(prepared.code, prepared.message, session_id=_active_session_id(board_id))
    operation = current_operation()
    if operation is not None:
        operation.prepared["read_memory_symbol_artifact"] = prepared[0]


def _enforce_board_validation_route(
    tool_name: str,
    board_id: str,
    arguments: Mapping[str, object],
) -> None:
    """Require a committed protected tier; only FULL may prove silicon identity."""

    del tool_name, arguments
    state = _tier_router.state_for(board_id)
    assert state.tier is not None
    if state.tier not in {Tier.SETUP_LITE, Tier.SETUP_FULL}:
        raise PlanRefusal(
            "tier/wrong-route",
            "Run setup-lite or setup-full before validating this board's connection and policy.",
            session_id=_active_session_id(board_id),
        )
    _monitor.check_block()


def _supported_registers_for(board_id: str) -> tuple[str, ...]:
    with connection_manager.lock_for(board_id):
        return target_control.supported_core_registers(_handle(board_id))


def _masked_register_write(
    board_id: str,
    address: int,
    mask: int,
    value: int,
) -> str:
    with connection_manager.lock_for(board_id):
        normalized_args = {
            "board_id": board_id,
            "address": address,
            "mask": mask,
            "value": value,
        }

        def operation() -> str:
            handle = _handle(board_id)
            if _register_write_is_write_only(board_id, address, mask):
                target_control.write_memory(handle, address, value, 32)
                return (
                    f"Write-only peripheral register 0x{address:08X}: wrote "
                    f"0x{value:08X} with a full mask and no preceding read."
                )
            prior = target_control.read_memory(handle, address, 32)
            updated = (prior & ~mask) | (value & mask)
            target_control.write_memory(handle, address, updated, 32)
            return (
                f"Peripheral register 0x{address:08X}: 0x{prior:08X} -> "
                f"0x{updated:08X} with mask 0x{mask:08X}."
            )

        return _run_logged_tool(board_id, "register_write", normalized_args, operation)


def _action_context(tool_name: str, board_id: str) -> ActionContext:
    return ActionContext(
        source="server",
        action_name=tool_name,
        session_id=_active_session_id(board_id),
    )


def _record_event(
    tool_name: str,
    normalized_args: Mapping[str, object],
    *,
    outcome_kind: ToolOutcome,
    error_code: str | None,
    duration_ms: int,
    details: dict[str, object] | None = None,
    board_id: str,
    session: SessionRecord | None = None,
    probe_uid: str | None = None,
    route_used: str | None = None,
) -> ToolEvent:
    runtime = session
    event = ToolEvent(
        event_id=_next_event_id(),
        session_id=runtime.session_id if runtime is not None else None,
        timestamp=utc_now_text(),
        tool_name=tool_name,
        board_id=board_id,
        probe_uid=probe_uid
        if probe_uid is not None
        else (runtime.probe_uid if runtime is not None else None),
        route_used=route_used
        if route_used is not None
        else (runtime.route_used if runtime is not None else None),
        normalized_args=_jsonable_args(normalized_args),
        outcome_kind=outcome_kind,
        error_code=error_code,
        duration_ms=duration_ms,
        details=details or {},
    )
    if runtime is None:
        _session_store.append_global_event(event)
    else:
        _session_store.append_event(runtime, event)
    return event


def _format_refusal(refusal: PolicyRefusal, *, session_id: str | None) -> str:
    return f"Refused [{refusal.code}]: {refusal.message} session_id={session_id or '(none)'}"


def _refuse_invalid_argument(
    tool_name: str,
    normalized_args: Mapping[str, object],
    *,
    code: str,
    message: str,
    started: float,
    board_id: str,
    session: SessionRecord | None,
) -> str:
    refusal = PolicyRefusal(code, message)
    _record_event(
        tool_name,
        normalized_args,
        outcome_kind=ToolOutcome.REFUSED,
        error_code=refusal.code,
        duration_ms=_duration_ms(started),
        details={"message": refusal.message},
        board_id=board_id,
        session=session,
    )
    return _format_refusal(refusal, session_id=_active_session_id(board_id))


def _parse_int(text: str) -> int:
    """Parse an int from a string, accepting hex (0x...), binary, or decimal."""
    return int(text, 0)


def _word_size_is_valid(word_size: int) -> bool:
    return word_size in {8, 16, 32}


def _run_cmd(
    cmd: list[str],
    timeout_seconds: float = DEFAULT_EXTERNAL_COMMAND_TIMEOUT_SECONDS,
) -> tuple[int, str, str]:
    # pyOCD's probe table contains Unicode status glyphs. On Windows its child
    # stdout can otherwise inherit a legacy code page and abort midway through
    # enumeration, silently hiding every probe after the first non-ASCII row.
    child_env = os.environ.copy()
    child_env["PYTHONIOENCODING"] = "utf-8"
    try:
        result = run_owned(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            env=child_env,
            text=False,
            timeout=timeout_seconds,
        )
    except FileNotFoundError:
        executable = cmd[0] if cmd else "<unknown>"
        return 127, "", f"command not found: {executable}"
    except subprocess.TimeoutExpired as exc:
        return (
            124,
            subprocess_timeout_stream_text(exc.stdout),
            f"command timed out after {timeout_seconds:.0f}s: {' '.join(cmd)}",
        )
    stdout = bytes(result.stdout or b"").decode("utf-8", errors="replace")
    stderr = bytes(result.stderr or b"").decode("utf-8", errors="replace")
    return result.returncode, stdout, stderr


def resolve_board_config(
    board_id: str | None,
    board_config: str | None,
    *,
    allow_environment_overrides: bool = True,
) -> BoardConfig | None:
    """Resolve a project-local profile or an explicit guarded config file.

    The checkout intentionally ships no board-profile fallback. Environment
    overrides participate only in guarded/manual launch paths.
    """
    environment_board = os.environ.get("PYOCD_BOARD_ID") if allow_environment_overrides else None
    bid = (board_id or environment_board or "").strip()
    if not bid:
        return None
    environment_config = (
        os.environ.get("PYOCD_BOARD_CONFIG") if allow_environment_overrides else None
    )
    extra = board_config or environment_config or None
    if extra is None:
        repository = globals().get("_profile_repository")
        if isinstance(repository, ProfileRepository):
            try:
                return repository.load(bid).board
            except ProfileError:
                # A project can contain a pre-schema-v2 board config while a
                # capability generation supplies the tier evidence.  Keep the
                # historical config reader available for that narrow
                # compatibility route; the capability policy still decides
                # whether any hardware action is permitted.
                paths = preview_board_config_paths(repository.store.layout.boards)
                try:
                    return select_boards_by_id(load_board_configs_from_paths(paths), [bid])[0]
                except ConfigError:
                    pass
        raise ConfigError(
            f"Board profile '{bid}' was not found in the configured artifact root. "
            "Run board setup first."
        )
    boards = select_boards_by_id(load_board_configs_from_paths([Path(extra)]), [bid])
    return boards[0]


def format_board_info(b: BoardConfig) -> str:
    """Render a loaded board definition's facts as a stable text block."""
    lines = [
        f"board_id: {b.board_id}",
        f"display_name: {b.display_name}",
        f"mcu_family: {b.mcu_family}",
        f"probe_family: {b.probe_family}",
        f"pyocd_target: {b.pyocd_target}",
        f"default_baudrate: {b.default_baudrate}",
        (
            f"test_read_address: 0x{b.test_addr:08X}"
            if b.test_addr is not None
            else "test_read_address: (not configured)"
        ),
        f"requires_recover_validation: {b.requires_recover_validation}",
        f"recover_mode: {b.recover_mode or '(none)'}",
    ]
    if b.silicon_id_addr is not None and b.silicon_id_expected is not None:
        width_nibbles = b.silicon_id_width_bits // 4
        lines.append(
            f"silicon_id: addr=0x{b.silicon_id_addr:08X} "
            f"expected=0x{b.silicon_id_expected:0{width_nibbles}X} "
            f"({b.silicon_id_label or 'silicon identity'})"
        )
    if b.uart_note:
        lines.append(f"uart_note: {b.uart_note}")
    return "\n".join(lines)


def _resolve_probe_uid_for_connect(
    board: BoardConfig | None,
    unique_id: str | None,
    *,
    allow_environment_override: bool = True,
) -> str | None:
    env_uid = os.environ.get("PYOCD_PROBE_UID") or None if allow_environment_override else None
    selector = unique_id if unique_id is not None else env_uid
    if selector is not None:
        selector = selector.strip()
        if not selector or selector.casefold() == "null":
            raise ValueError("probe_uid must name a current probe; use JSON null to omit it")
        inventory = _validation_inventory()
        snapshot = snapshot_from_validation_inventory(inventory)
        # Opaque assignment/session tokens retain their provider and exact identity.
        if selector.casefold().startswith(
            (PROBE_CONNECTION_PREFIX, LEGACY_PROBE_CONNECTION_PREFIX, "session:")
        ):
            selection = _probe_selection_store.resolve(selector, snapshot)
            if selection.unique_id is None:
                return selection.connection_id
            resolved_uid = selection.unique_id
            if not resolved_uid.casefold().startswith(selection.provider.casefold() + ":"):
                resolved_uid = f"{selection.provider}:{resolved_uid}"
            return resolved_uid
        provider, separator, provider_uid = selector.partition(":")
        qualified = bool(separator and provider.casefold() in registered_provider_ids())
        candidates = [
            probe
            for probe in inventory.probes
            if not qualified or probe.probe_family.casefold() == provider.casefold()
        ]
        uid_text = provider_uid if qualified else selector
        exact = [
            probe
            for probe in candidates
            if stable_identity_equal(selector, probe.usb_serial)
            or stable_identity_equal(selector, probe.probe_id)
            or (qualified and stable_identity_equal(uid_text, probe.usb_serial))
        ]
        # Keep pyOCD's supported partial UID input, but expand it to a single full
        # selector here; return_first must never decide an ambiguous caller intent.
        matches = exact or [
            probe
            for probe in candidates
            if uid_text and uid_text.casefold() in (probe.usb_serial or probe.probe_id).casefold()
        ]
        if len(matches) != 1:
            raise RuntimeError(
                "Probe selector is absent or ambiguous in current inventory; call "
                "setup_overview and select the intended probe explicitly."
            )
        resolved_uid = matches[0].usb_serial or matches[0].probe_id
        if qualified and not resolved_uid.casefold().startswith(provider.casefold() + ":"):
            return f"{provider}:{resolved_uid}"
        return resolved_uid
    if board is None:
        raise RuntimeError(
            "An unassigned raw board label requires an explicit probe_uid; call "
            "setup_overview to assign the intended physical connection first."
        )

    resolution = resolve_probe_for_board_cli(
        board,
        run_cmd=_run_cmd,
        allow_single_fallback=True,
    )
    if resolution.probe is None:
        reroute = (
            " Rerun setup routing to choose the current physical connection."
            if resolution.probes
            else ""
        )
        raise RuntimeError(
            f"Probe resolution failed for {board.display_name}: {resolution.note}.{reroute}"
        )
    if not resolution.probe.uid:
        remedy = (
            "Initialize connect_override-plan for a deliberate exceptional manual probe "
            "selection; do not add an override to normal connect."
            if not allow_environment_override
            else "Supply the planned probe UID through guarded connect_override."
        )
        raise RuntimeError(
            f"Probe resolution for {board.display_name} did not yield a unique id. {remedy}"
        )
    return provider_qualified_probe_uid(resolution.probe.family, resolution.probe.uid)


def _assigned_probe_uid_for_connect(board_id: str) -> str | None:
    """Return this run's explicit setup probe UID, never a broad-profile fallback.

    Assumption: setup_overview's assignment is the user's current physical binding
    for this server run.  Normal connect must honor it; reconnecting a missing
    binding must fail rather than silently selecting a similarly described probe.
    """

    assigned = assignment_store.connection_for(board_id)
    if assigned is None:
        return None
    # Site 4 stays on `_validation_inventory()` per the guide, so it inherits hooks
    # through the unified service without taking a second, independent scan.
    snapshot = snapshot_from_validation_inventory(_validation_inventory())
    try:
        # Re-derive the recorded selection rather than parsing the token: the exact
        # pyOCD selector for a UID-less provider is not recoverable from the string.
        selection = _probe_selection_store.resolve(assigned, snapshot)
    except SelectionDisappeared as exc:
        # Preserve the site-specific sentence (it names the board, which the typed
        # exception's own `.reason` cannot) alongside `.reason` itself, so nothing
        # the plain-text version said is lost by routing through the structured
        # payload.
        failure = selection_disappeared_failure(
            f"The assigned probe for {board_id} is no longer present; rerun setup "
            f"routing to choose the current physical connection. ({exc.reason})"
        )
        raise RuntimeError(
            f"{failure.code}: {failure.message} {' '.join(failure.remedies)}"
        ) from exc
    except UnsupportedProvider as exc:
        failure = unsupported_provider_failure(
            exc.provider, registered_providers=exc.registered_providers
        )
        raise RuntimeError(
            f"{failure.code}: {failure.message} {' '.join(failure.remedies)}"
        ) from exc
    # The legacy inventory shape cannot carry hook provenance, so drift for a
    # hook-discovered selection is checked against the admitted hook set instead.
    _require_unchanged_hook_source(board_id, selection)
    if selection.unique_id is not None:
        return provider_qualified_probe_uid(selection.provider, selection.unique_id)
    # A UID-less live session is identified only by its exact session token, which is
    # what the downstream provider already expects for this run.
    return selection.connection_id


def _connect_selector_matches(selector: str | None, connection: ManagedConnection) -> bool:
    """Compare an already-resolved native selector with the live connection."""

    if selector is None:
        return False
    metadata = session_metadata(connection.handle)
    provider, separator, uid = selector.partition(":")
    if separator and provider.casefold() in registered_provider_ids():
        if (
            metadata.probe_family not in {None, "unknown"}
            and provider.casefold() != str(metadata.probe_family).casefold()
        ):
            return False
        selector = uid
    return (
        stable_identity_equal(selector, metadata.probe_uid) or selector == connection.connection_id
    )


def _require_unchanged_hook_source(board_id: str, selection: ProbeSelection) -> None:
    """Refuse a hook-discovered selection whose hook has changed or gone away."""

    if selection.hook_source_sha256 is None:
        return
    hook_ids = {
        token.split(":", 1)[1] for token in selection.provenance if token.startswith("hook:")
    }
    current = {hook.hook_id: hook.file_sha256 for hook in _hook_snapshot_store.current().hooks}
    for hook_id in hook_ids:
        if current.get(hook_id) != selection.hook_source_sha256:
            raise RuntimeError(
                f"The assigned probe for {board_id} is no longer present; the hook that "
                "discovered it changed or was removed. Call refresh_discovery_hooks and "
                "rerun setup routing to choose the current physical connection. "
                "(discovery/hook-source-changed)"
            )


def _resolved_probe_uid_for_connection(connection_id: str) -> str:
    """Turn an opaque server-issued connection token into an exact pyOCD selector.

    Replaces treating everything after `probe:` as a `unique_id`, which is wrong for a
    session-scoped selection. Resolution is against a fresh snapshot, so a token whose
    hardware has gone is refused rather than passed to pyOCD as a stale UID.
    """

    try:
        snapshot = _hardware_inventory.snapshot()
    except Exception as exc:  # noqa: BLE001 - resolution must fail typed, never raw
        raise TargetControlError(f"connection inventory could not be resolved: {exc}") from exc
    try:
        selection = _probe_selection_store.resolve(connection_id, snapshot)
    except SelectionDisappeared as exc:
        # `exc.reason` is this site's entire original message -- there was no extra
        # site-specific prose beyond it, so it is what "preserve the existing text"
        # means here.
        failure = selection_disappeared_failure(exc.reason)
        raise TargetControlError(
            f"{failure.code}: {failure.message} {' '.join(failure.remedies)}"
        ) from exc
    except UnsupportedProvider as exc:
        failure = unsupported_provider_failure(
            exc.provider, registered_providers=exc.registered_providers
        )
        raise TargetControlError(
            f"{failure.code}: {failure.message} {' '.join(failure.remedies)}"
        ) from exc
    return (
        provider_qualified_probe_uid(selection.provider, selection.unique_id)
        if selection.unique_id is not None
        else selection.connection_id
    )


def _handle(board_id: str) -> TargetSessionHandle:
    """Return the named board's live session handle or raise if disconnected."""

    return connection_manager.handle_for(board_id)


def _maybe_handle(board_id: str) -> TargetSessionHandle | None:
    connection = connection_manager.maybe_connection(board_id)
    return connection.handle if connection is not None else None


def _promote_open_session(
    board_id: str,
    handle: TargetSessionHandle,
    *,
    gate_reason: str,
) -> ManagedConnection:
    """Atomically promote one newly opened worker into the board connection table.

    The caller transfers ownership of ``handle`` on entry.  Promotion commits only
    after the runtime record, exact assignment, and gate invalidation all succeed.
    Any failure rolls back only this transaction's assignment and always attempts to
    release both the runtime record and worker.  Cleanup diagnostics are chained as
    the cause of the unchanged primary exception, which keeps the package's Python
    3.10 contract without hiding either failure.
    """

    runtime: SessionRecord | None = None
    assignment: ManagedConnection | None = None
    try:
        metadata = session_metadata(handle)
        connection_id = stable_connection_identity(handle)
        runtime = _session_store.start_session(
            board_id=board_id,
            connection_id=connection_id,
            probe_uid=metadata.probe_uid,
            route_used=metadata.route_used,
        )
        assignment = connection_manager.assign(
            board_id,
            handle,
            runtime,
            connection_id=connection_id,
        )
        gate_manager.clear(board_id, gate_reason)
        return assignment
    except BaseException as primary:
        cleanup_errors: list[str] = []
        if assignment is not None:
            try:
                connection_manager.clear_if_current(board_id, assignment)
            except BaseException as exc:  # continue releasing every owned resource
                cleanup_errors.append(f"assignment rollback: {type(exc).__name__}: {exc}")
        if runtime is not None:
            try:
                _session_store.close_session(runtime)
            except BaseException as exc:  # the worker still must be released
                cleanup_errors.append(f"runtime close: {type(exc).__name__}: {exc}")
        try:
            target_control.close_session(handle)
        except BaseException as exc:  # preserve primary and report cleanup uncertainty
            cleanup_errors.append(f"worker close: {type(exc).__name__}: {exc}")
        if cleanup_errors:
            cleanup = RuntimeError(
                "Post-open promotion cleanup reported: " + "; ".join(cleanup_errors)
            )
            raise primary from cleanup
        raise


def _no_setup_device_pack(
    device_pack: str, *, target: str | None, no_setup: bool
) -> tuple[Path, str]:
    """Check one caller-supplied device pack file before a no-setup connect.

    The pack supplies device support only, for the exact target the selected probe's
    board catalogue names; the adapter takes the target from the probe and refuses a
    pack that does not define it. A named target never takes a pack, so the explicit
    raw-target route accepts exactly what it did before.
    """

    if not no_setup:
        raise ValueError("device_pack is only for a no-setup board.")
    if target is not None:
        raise ValueError(
            "device_pack supplies device support for the exact target this probe's board "
            "catalogue names; pass device_pack or target, never both."
        )
    try:
        path = resolve_project_path(device_pack, strict=True)
        if path.suffix.casefold() != ".pack":
            raise ValueError("device_pack must be the path of a CMSIS device pack (.pack) file.")
        return path, sha256_bytes(read_pack_bytes(path))
    except (OSError, PackProvisionError) as exc:
        raise ValueError(f"device_pack cannot be read: {exc}") from exc


def _connect_impl(
    board_id: str,
    unique_id: str | None = None,
    target: str | None = None,
    board_config: str | None = None,
    *,
    allow_environment_overrides: bool,
    allow_missing_profile: bool = False,
    device_pack: str | None = None,
) -> str:
    """Assign one connected probe session to the required logical board.

    Args:
        board_id: Required logical board identity. It selects the project-local
            profile previously created by setup.
        unique_id: Whole or partial probe serial/unique ID for the guarded override path.
        target: Target type override, e.g. the exact agent-resolved pyOCD target name. Takes
            precedence over a board config. Omit to use the selected board's
            target (when ``board_id`` is given), else the ``PYOCD_TARGET``
            environment variable, else pyOCD auto-detection.
        board_config: Path to an extra board-config file for the guarded override path.
        allow_environment_overrides: Whether guarded/manual launch-time override variables may
            participate. Public normal connect always passes false.
        device_pack: No-setup only, and never with ``target``: a CMSIS device pack file
            that defines the exact target the selected probe's board catalogue names.
    """
    with connection_manager.lock_for(board_id):
        started = time.monotonic()
        normalized_args: dict[str, object] = {
            "unique_id": unique_id,
            "target": target,
            "board_id": board_id,
            "board_config": board_config,
        }
        if device_pack is not None:
            normalized_args["device_pack"] = device_pack
        existing = connection_manager.maybe_connection(board_id)
        if existing is not None:
            if device_pack is not None:
                raise ValueError(
                    "This board is already connected; disconnect first, then connect with "
                    "device_pack."
                )
            if unique_id is not None:
                requested_uid = _resolve_probe_uid_for_connect(None, unique_id)
                if not _connect_selector_matches(requested_uid, existing):
                    raise ValueError(
                        "The requested probe differs from this board's live connection; disconnect first."
                    )
            if target is not None and target.casefold() != _current_target(board_id).casefold():
                raise ValueError(
                    "The requested target differs from this board's live connection; disconnect first."
                )
            result = f"Board '{board_id}' is already connected."
            _record_event(
                "connect",
                normalized_args,
                outcome_kind=ToolOutcome.SUCCESS,
                error_code=None,
                duration_ms=_duration_ms(started),
                details={"status": "already-connected"},
                board_id=board_id,
                session=existing.runtime_session,
            )
            return result

        board = None
        uid = None
        tgt = None
        try:
            policy_state = _tier_router.state_for(board_id)
            protected_profile: BoardProfile | None = None
            # A no-setup connection is target-only.  Inactive compatibility
            # profiles must not become an identity assertion by accident.
            no_setup_target_only = policy_state.tier is Tier.NO_SETUP and allow_missing_profile
            device_pack_path: Path | None = None
            device_pack_sha256: str | None = None
            if device_pack is not None:
                device_pack_path, device_pack_sha256 = _no_setup_device_pack(
                    device_pack, target=target, no_setup=no_setup_target_only
                )
            if policy_state.tier in {Tier.SETUP_LITE, Tier.SETUP_FULL}:
                if policy_state.profile_snapshot is None:
                    raise ProfileError(
                        "protected capability policy has no committed profile snapshot"
                    )
                protected_profile = _profile_repository.from_snapshot(
                    board_id, policy_state.profile_snapshot
                )
                board = protected_profile.board
            elif not no_setup_target_only:
                try:
                    board = resolve_board_config(
                        board_id,
                        board_config,
                        allow_environment_overrides=allow_environment_overrides,
                    )
                except ConfigError:
                    if not allow_missing_profile:
                        raise
                    board = None
            assigned_uid = (
                _assigned_probe_uid_for_connect(board_id)
                if not allow_environment_overrides and unique_id is None
                else None
            )
            # The recorded assignment already resolved against current inventory.
            # Do not reinterpret its full UID as a partial caller selector in a
            # second scan if that probe disappears between scans.
            uid = (
                assigned_uid
                if assigned_uid is not None
                else _resolve_probe_uid_for_connect(
                    board, unique_id, allow_environment_override=allow_environment_overrides
                )
            )
            for owner in connection_manager.assigned_board_ids():
                connection = connection_manager.maybe_connection(owner)
                if connection is not None and _connect_selector_matches(uid, connection):
                    raise ConnectionAssignmentError(
                        f"The selected probe is busy in this server, assigned to '{owner}'."
                    )
            tgt = (
                target
                or (board.pyocd_target if board else None)
                or (
                    _tiered_auto_target_resolver(board_id)
                    if board is None and _tiered_auto_target_resolver is not None
                    else None
                )
                or (os.environ.get("PYOCD_TARGET") if allow_environment_overrides else None)
                or None
            )
            if device_pack_path is not None and tgt is not None:
                raise ValueError(
                    "device_pack supplies device support only for the target this probe's "
                    "board catalogue names, and this board already resolves a target."
                )
            try:
                stored_profile = protected_profile
                if stored_profile is None and not no_setup_target_only:
                    stored_profile = _profile_repository.load(board_id)
            except ProfileError:
                # ``resolve_board_config`` can deliberately select a valid
                # legacy board-config document here.  It has no v2 profile
                # metadata (packs/PDSC authority), so connect it normally but
                # do not fabricate those stronger facts.  If no board was
                # resolved, preserve the established fail-closed profile
                # failure for a claimed v2 path.
                if (
                    board is None
                    and _profile_repository.store.layout.board_profile(board_id).is_file()
                ):
                    raise
                selected_pack = None
                selected_pdsc_device = None
            else:
                selected_pack = (
                    _verified_pack_for_profile(stored_profile)
                    if stored_profile is not None
                    else None
                )
                selected_pdsc_device = (
                    stored_profile.device_support["pdsc_device"]
                    if selected_pack is not None
                    and stored_profile is not None
                    and stored_profile.device_support is not None
                    else None
                )
                if selected_pack is not None and stored_profile is not None:
                    if (
                        target is not None
                        and target.casefold() != stored_profile.board.pyocd_target.casefold()
                    ):
                        raise ValueError(
                            "generic profile target override must match its exact PDSC target"
                        )
                    tgt = stored_profile.board.pyocd_target
            # A saved profile's pack and a no-setup device pack never occur together.
            pack_path = device_pack_path
            pack_sha256 = device_pack_sha256
            if selected_pack is not None:
                pack_path = selected_pack.path
                pack_sha256 = selected_pack.spec.sha256
            handle = target_control.open_session(
                board=board,
                unique_id=uid,
                target=tgt,
                server_timeouts=_staged_server_timeouts,
                pack_path=pack_path,
                pack_sha256=pack_sha256,
                pdsc_device=selected_pdsc_device,
            )
        except Exception as exc:  # noqa: BLE001 - preserve the original connect error
            # Discovery already succeeded: the probe was found and named. This is an
            # action failure, so the recorded diagnostic carries driver/contention/
            # firmware/physical checks and deliberately no hook contract call -- looping
            # back to discovery would send the agent to rewrite a working hook.
            open_failure = (
                open_failure_payload(
                    PROBE_OPEN_FAILED,
                    detail=str(exc),
                    identity=uid,
                )
                if isinstance(exc, TargetConnectionError)
                else None
            )
            _record_event(
                "connect",
                normalized_args,
                outcome_kind=ToolOutcome.FAILED,
                error_code=_error_code(exc),
                duration_ms=_duration_ms(started),
                details=(
                    {"message": str(exc), "open_failure": open_failure}
                    if open_failure is not None
                    else {"message": str(exc)}
                ),
                board_id=board_id,
                probe_uid=uid,
                route_used=None,
            )
            raise

        try:
            assignment = _promote_open_session(
                board_id,
                handle,
                gate_reason="new connection requires board_validate",
            )
        except Exception as exc:
            _record_event(
                "connect",
                normalized_args,
                outcome_kind=ToolOutcome.FAILED,
                error_code=(
                    "connection/already-assigned"
                    if isinstance(exc, ConnectionAssignmentError)
                    else _error_code(exc)
                ),
                duration_ms=_duration_ms(started),
                details={"message": str(exc)},
                board_id=board_id,
                probe_uid=session_metadata(handle).probe_uid,
            )
            raise
        runtime_session = assignment.runtime_session
        suffix = f" [board config: {board.board_id}]" if board else ""
        metadata = session_metadata(handle)
        board_name = metadata.board_name or "<unknown>"
        result = (
            f"Connected to board '{board_name}' via probe "
            f"{metadata.probe_uid or '(unknown)'} via {metadata.route_used}.{suffix} "
            f"session_id={runtime_session.session_id}"
        )
        # The backend halts the core on attach unless the profile asks for attach mode.
        if ((board.debug_connect_mode if board else None) or "halt") != "attach":
            result = (
                f"{result}\nThe core is now halted: connecting stops the running firmware, "
                "so it does no work and prints nothing until you call resume (or "
                "reset_and_run to restart it). get_state shows the current state."
            )
        target_note: str | None = None
        if metadata.catalogue_target is not None:
            target_note = (
                "This connection is generic because the exact target "
                f"'{metadata.catalogue_target}' that this probe's board catalogue names is not "
                "installed. Memory, registers and run control work; flash_raw is refused. To "
                "flash, do not name another chip's target. Get the CMSIS device family pack "
                f"(a .pack file) that defines '{metadata.catalogue_target}' from the silicon "
                "vendor or the Arm/Keil pack index, call disconnect, then call connect with "
                "the same probe_uid, no target, and device_pack set to that file's path."
            )
        elif device_pack is not None:
            target_note = (
                f"Using the exact target '{metadata.target_override}' that this probe's "
                "board catalogue names, with the flash algorithm from the supplied device "
                "pack. This asserts no silicon or package identity."
            )
        if target_note is not None:
            result = f"{result}\n{target_note}"
        _record_event(
            "connect",
            normalized_args,
            outcome_kind=ToolOutcome.SUCCESS,
            error_code=None,
            duration_ms=_duration_ms(started),
            details={"board_name": board_name},
            board_id=board_id,
            session=runtime_session,
        )
        return result


@mcp.tool()
def connect(
    board_id: str,
    probe_uid: str | None = None,
    target: str | None = None,
    device_pack: str | None = None,
) -> str:
    """Connect an assigned board, or deliberately select a no-setup raw probe.

    A new raw label requires probe_uid (a current full or unambiguous partial UID)
    or a setup_overview assignment. The string "null" is invalid; JSON null omits
    the selector. Raw target overrides do not assert silicon/package identity.
    device_pack is a CMSIS device pack file for the exact target the probe's board
    catalogue names when that target is not installed; it is never combined with
    target. Setup-lite/full use their saved profile and accept no override.
    Connecting halts the core unless the profile's connect mode is attach; the reply
    says so. Call resume, or reset_and_run, to let the firmware run again.
    """

    state = _tier_router.state_for(board_id)
    if state.tier is Tier.NO_SETUP:
        return _connect_impl(
            board_id,
            unique_id=probe_uid,
            target=target,
            allow_environment_overrides=False,
            allow_missing_profile=True,
            device_pack=device_pack,
        )
    if probe_uid is not None or target is not None or device_pack is not None:
        raise TierRouteRefusal(
            "tier/wrong-route",
            "Only a no-setup board may supply probe_uid, target or device_pack to connect; "
            "use its configured profile route.",
            ("connect",),
        )
    return _connect_impl(board_id, allow_environment_overrides=False)


def _connect_override_impl(
    board_id: str,
    unique_id: str | None = None,
    target: str | None = None,
    board_config: str | None = None,
) -> str:
    """Connect exceptionally and bind validation to this run's actual session."""

    with connection_manager.lock_for(board_id):
        result = _connect_impl(
            board_id,
            unique_id,
            target,
            board_config,
            allow_environment_overrides=True,
            allow_missing_profile=True,
        )
        connection = connection_manager.connection_for(board_id)
        try:
            bindings = assignment_store.bindings()
            if bindings.get(connection.connection_id, board_id) != board_id:
                raise SetupWorkflowError(
                    "The exceptional connection is assigned to another logical board."
                )
            bindings = {key: owner for key, owner in bindings.items() if owner != board_id}
            bindings[connection.connection_id] = board_id
            # This is a live run assignment, not a saved profile edit. The normal
            # loader, equality check and stamp must all name the actual session.
            _replace_setup_assignments(bindings, "exceptional connection requires board_validate")
        except BaseException:
            cleared = connection_manager.clear_if_current(board_id, connection)
            if cleared is not None:
                _close_evicted_validation_connection(
                    board_id, cleared, gate_reason="exceptional assignment failed"
                )
            raise
        return result


def _connect_under_reset_impl(
    board_id: str,
    probe_uid: str | None,
    target_override: str | None,
) -> str:
    """Open and assign one session using physical reset-line attach."""

    with connection_manager.lock_for(board_id):
        started = time.monotonic()
        normalized_args: dict[str, object] = {
            "board_id": board_id,
            "probe_uid": probe_uid,
            "target_override": target_override,
        }
        if connection_manager.maybe_connection(board_id) is not None:
            return _refuse_invalid_argument(
                "connect_under_reset",
                normalized_args,
                code="connection/already-active",
                message=f"Board '{board_id}' is already connected; disconnect it first.",
                started=started,
                board_id=board_id,
                session=_runtime_for(board_id),
            )
        # This recovery route is intentionally isolated from launch-time
        # overrides. Protected tiers hydrate their profile only from the
        # active capability generation, never from a staged compatibility file.
        policy_state = _tier_router.state_for(board_id)
        if policy_state.tier in {Tier.SETUP_LITE, Tier.SETUP_FULL}:
            if policy_state.profile_snapshot is None:
                raise ProfileError("protected capability policy has no committed profile snapshot")
            stored_profile = _profile_repository.from_snapshot(
                board_id, policy_state.profile_snapshot
            )
            board = stored_profile.board
        else:
            board = resolve_board_config(board_id, None, allow_environment_overrides=False)
            try:
                stored_profile = _profile_repository.load(board_id)
            except ProfileError:
                stored_profile = None
        resolved_uid = _resolve_probe_uid_for_connect(
            board, probe_uid, allow_environment_override=False
        )
        resolved_target = target_override or (board.pyocd_target if board else None)
        if stored_profile is None:
            if _profile_repository.store.layout.board_profile(board_id).is_file():
                raise ProfileError("board profile is unreadable")
            selected_pack = None
            selected_pdsc_device = None
        else:
            selected_pack = _verified_pack_for_profile(stored_profile)
            selected_pdsc_device = (
                stored_profile.device_support["pdsc_device"]
                if selected_pack is not None and stored_profile.device_support is not None
                else None
            )
            if selected_pack is not None:
                if (
                    target_override is not None
                    and target_override.casefold() != stored_profile.board.pyocd_target.casefold()
                ):
                    raise ValueError(
                        "generic profile target override must match its exact PDSC target"
                    )
                resolved_target = stored_profile.board.pyocd_target
        try:
            handle = target_control.connect_under_reset(
                board=board,
                unique_id=resolved_uid,
                target=resolved_target,
                server_timeouts=_staged_server_timeouts,
                pack_path=(selected_pack.path if selected_pack is not None else None),
                pack_sha256=(selected_pack.spec.sha256 if selected_pack is not None else None),
                pdsc_device=selected_pdsc_device,
            )
            assignment = _promote_open_session(
                board_id,
                handle,
                gate_reason="new connection requires board_validate",
            )
            runtime = assignment.runtime_session
        except Exception as exc:  # noqa: BLE001 - preserve typed backend failure
            _record_event(
                "connect_under_reset",
                normalized_args,
                outcome_kind=ToolOutcome.FAILED,
                error_code=_error_code(exc),
                duration_ms=_duration_ms(started),
                details={"message": str(exc)},
                board_id=board_id,
                probe_uid=resolved_uid,
            )
            raise
        _record_event(
            "connect_under_reset",
            normalized_args,
            outcome_kind=ToolOutcome.SUCCESS,
            error_code=None,
            duration_ms=_duration_ms(started),
            details={"target_state": "halted", "reset_line_released": True},
            board_id=board_id,
            session=runtime,
        )
        return (
            f"Connected under physical reset to board '{board_id}' via "
            f"{session_metadata(handle).route_used}; target halted and reset line released."
        )


@mcp.tool()
def disconnect(board_id: str) -> str:
    """Close only the named board's debug session and release its probe."""

    with connection_manager.lock_for(board_id):
        connection = connection_manager.maybe_connection(board_id)
        if connection is None:
            assignment_store.clear_board(board_id)
            gate_manager.clear(board_id, "disconnect requested")
            plan_engine.invalidate_board(board_id, "board disconnected")
            unlock = globals().get("_unlock_coordinator")
            if isinstance(unlock, UnlockCoordinator):
                unlock.invalidate_board(board_id)
            workflow = globals().get("_setup_workflow")
            if isinstance(workflow, SetupWorkflow):
                workflow.revoke(board_id)
            loader = globals().get("setup_tool_loader")
            if isinstance(loader, SetupToolLoadState):
                loader.clear_allowance(board_id)
            _clear_setup_continuation(board_id)
            started = time.monotonic()
            result = "Not connected."
            _record_event(
                "disconnect",
                {"board_id": board_id},
                outcome_kind=ToolOutcome.SUCCESS,
                error_code=None,
                duration_ms=_duration_ms(started),
                details={"status": "not-connected"},
                board_id=board_id,
            )
            return result

        started = time.monotonic()
        gate_manager.clear(board_id, "board disconnected")
        assignment_store.clear_board(board_id)
        plan_engine.invalidate_board(board_id, "board disconnected")
        unlock = globals().get("_unlock_coordinator")
        if isinstance(unlock, UnlockCoordinator):
            unlock.invalidate_board(board_id)
        workflow = globals().get("_setup_workflow")
        if isinstance(workflow, SetupWorkflow):
            workflow.disconnect(connection.connection_id)
        loader = globals().get("setup_tool_loader")
        if isinstance(loader, SetupToolLoadState):
            loader.clear_allowance(board_id)
        _clear_setup_continuation(board_id)
        cleared = connection_manager.clear_if_current(board_id, connection)
        if cleared is None:
            raise RuntimeError(
                f"Board '{board_id}' connection changed while disconnecting; retry disconnect."
            )
        _finish_disconnect_cleanup(board_id, cleared, started=started)
        return f"Disconnected board '{board_id}'."


def _finish_disconnect_cleanup(
    board_id: str,
    connection: ManagedConnection,
    *,
    started: float,
) -> None:
    """Close both resources and report success only after both are confirmed closed."""

    failures: list[tuple[str, Exception]] = []
    try:
        target_control.close_session(connection.handle)
    except Exception as exc:  # noqa: BLE001 - runtime cleanup must still run
        failures.append(("worker close", exc))
    try:
        _session_store.close_session(connection.runtime_session)
    except Exception as exc:  # noqa: BLE001 - preserve and report cleanup uncertainty
        failures.append(("runtime close", exc))

    if failures:
        if len(failures) == 1:
            failure = failures[0][1]
        else:
            failure = RuntimeError(
                "Disconnect cleanup reported: "
                + "; ".join(
                    f"{stage}: {type(error).__name__}: {error}" for stage, error in failures
                )
            )
        try:
            _record_event(
                "disconnect",
                {"board_id": board_id},
                outcome_kind=ToolOutcome.FAILED,
                error_code=_error_code(failure),
                duration_ms=_duration_ms(started),
                details={"message": str(failure)},
                board_id=board_id,
                session=connection.runtime_session,
            )
        except Exception as event_error:  # preserve the resource failure object/type
            raise failure from event_error
        if len(failures) == 1:
            raise failure
        raise failure from failures[0][1]

    _record_event(
        "disconnect",
        {"board_id": board_id},
        outcome_kind=ToolOutcome.SUCCESS,
        error_code=None,
        duration_ms=_duration_ms(started),
        board_id=board_id,
        session=connection.runtime_session,
    )


@mcp.tool()
def get_board_info(board_id: str) -> str:
    """Return the facts from the board config the session was opened with.

    Reports the project-local profile active for this session —
    pyOCD target, MCU and probe family, recover policy, silicon-id expectation,
    default UART baud, and the smoke-test read address. Returns a notice when
    ``connect`` was called without a ``board_id`` (raw-target mode), where these
    facts were not loaded.
    """
    with connection_manager.lock_for(board_id):

        def operation() -> str:
            connection = connection_manager.maybe_connection(board_id)
            if connection is None:
                return f"Board '{board_id}' is not connected. Call `connect` first."
            handle = connection.handle
            tier_state = _tier_router.state_for(board_id)
            if tier_state.tier is Tier.NO_SETUP:
                metadata = session_metadata(handle)
                return "\n".join(
                    (
                        f"board_id: {board_id}",
                        "identity_assertion: not-asserted",
                        f"live_target: {metadata.target_override or '<backend-auto>'}",
                        f"probe_uid: {metadata.probe_uid or '<unknown>'}",
                        "configured_profile: inactive for explicit no-setup policy",
                    )
                )
            b = handle.board
            if b is None:
                return NO_BOARD_CONFIG_MESSAGE
            return format_board_info(b)

        return _run_logged_tool(board_id, "get_board_info", {"board_id": board_id}, operation)


@mcp.tool()
def get_capabilities(board_id: str) -> str:
    """Return the explicit tier and preferred safe/raw routes for one named board."""

    # A discovery response must not combine a prior gate stamp with a newly
    # replaced capability pointer. Use the same per-board operation lock as
    # protected dispatch, and accept a full identity proof only when it binds
    # the active immutable aggregate and live connection.
    with connection_manager.lock_for(board_id):
        state = _capability_policies.resolve(board_id)
        connection = connection_manager.maybe_connection(board_id)
        stamp = gate_manager.snapshot(board_id)
        aggregate: str | None = None
        if state.tier is Tier.SETUP_FULL:
            try:
                aggregate = _active_snapshot_aggregate(board_id)
            except SafetyPolicyError:
                aggregate = None
        live_identity = (
            stamp.identity_capability
            if (
                aggregate is not None
                and connection is not None
                and stamp is not None
                and stamp.connection_id == connection.connection_id
                and stamp.map_digest == aggregate
                and stamp.identity_capability in {"exact", "compatible"}
            )
            else None
        )
        native_recovery_backend_available = False
        if state.tier in {Tier.SETUP_LITE, Tier.SETUP_FULL} and connection is not None:
            if state.tier is Tier.SETUP_LITE:
                recovery = (
                    state.map_snapshot.get("recovery")
                    if isinstance(state.map_snapshot, Mapping)
                    else None
                )
                mechanism = recovery.get("mechanism") if isinstance(recovery, Mapping) else None
            else:
                profile = (
                    state.profile_snapshot if isinstance(state.profile_snapshot, Mapping) else {}
                )
                # Ordinary setup records no mechanism; probe the typed backend primitive.
                mechanism = (
                    profile.get("recover_mode") or RECOVER_MODE_BACKEND_MASS_ERASE
                    if isinstance(profile, Mapping)
                    else None
                )
            if isinstance(mechanism, str):
                try:
                    native_recovery_backend_available = target_control.supports_recovery(
                        connection.handle, mechanism
                    )
                except Exception:  # diagnostics never turn an uncertain backend into support
                    native_recovery_backend_available = False
        payload = _tier_router.capabilities(
            board_id,
            project_root=_project_root,
            identity_capability=live_identity,
            native_recovery_backend_available=native_recovery_backend_available,
            state=state,
        )
        bootloader = (
            state.map_snapshot.get("bootloader_policy")
            if isinstance(state.map_snapshot, Mapping)
            else None
        )
        if isinstance(bootloader, Mapping):
            factory = bootloader.get("factory_identity")
            if isinstance(factory, Mapping) and isinstance(factory.get("research"), Mapping):
                payload["identity"]["coverage"] = factory["research"]["identity_coverage"]
                payload["identity"]["exact_meaning"] = (
                    "same individually identified supported target"
                )
                payload["identity"]["package_identity"] = "not inferred from device-group/UID/size"
    try:
        manual_ready, manual_error = _manual_permissions.readiness
        if not manual_ready:
            raise ManualPermissionError(
                "reset-failed", manual_error or "startup reset did not complete"
            )
        payload["manual_permissions"] = {
            "root": str(_manual_permissions.root),
            "epoch_status": "ready",
            "downgrade": {
                "state": _manual_permissions.status("downgrade").state,
                "skill": "$downgrade",
            },
            "mass_erase": {
                "state": _manual_permissions.status("mass-erase").state,
                "skill": "$mass-erase",
            },
        }
    except ManualPermissionError as exc:
        payload["manual_permissions"] = {
            "root": str(_manual_permissions.root),
            "epoch_status": "reset-failed",
            "error": str(exc),
        }
    return json.dumps(payload, sort_keys=True)


@mcp.tool()
def unlock_operator(board_id: str, action: str, grant_id: str) -> str:
    """Issue one run-local token from a human-invoked `$downgrade` manual grant."""

    try:
        if action != "downgrade":
            raise ManualPermissionError(
                "wrong-action",
                "unlock_operator supports only downgrade; safe mass erase uses its disclosure flow.",
            )
        state = _tier_router.state_for(board_id)
        if state.tier is Tier.NO_SETUP or state.policy_digest is None:
            raise TierRouteRefusal(
                "tier/wrong-route", "This board is already no-setup; no downgrade is available."
            )
        token = _manual_permissions.issue_downgrade_token(board_id, grant_id, state.policy_digest)
    except (ManualPermissionError, TierRouteRefusal) as exc:
        return _manual_refusal_payload(board_id, action, exc)
    return json.dumps(
        {
            "schema_version": 1,
            "status": "operator_permission_issued",
            "action": "downgrade",
            "board_id": board_id,
            "grant_id": grant_id,
            "permission": token,
            "server_run_id": server_run.run_id,
            "policy_digest": state.policy_digest,
        },
        sort_keys=True,
    )


@mcp.tool()
def downgrade(board_id: str, permission: str) -> str:
    """Consume one manual downgrade token and atomically return the board to no-setup."""

    try:
        with connection_manager.lock_for(board_id), _capability_policies.lock_for(board_id):
            state = _tier_router.state_for(board_id)
            if state.tier is Tier.NO_SETUP or state.policy_digest is None:
                raise TierRouteRefusal(
                    "tier/wrong-route", "This board is already no-setup; no downgrade is available."
                )
            _manual_permissions.consume_downgrade(board_id, permission, state.policy_digest)
            # Keep digest-bound consumption and publication in one policy
            # transaction. Neither step performs hardware/network work.
            committed = _capability_policies.downgrade_to_no_setup(board_id, expected_state=state)
            gate_manager.clear(board_id, "manual downgrade committed")
            plan_engine.invalidate_board(board_id, "manual downgrade committed")
            _unlock_coordinator.invalidate_board(board_id)
            return json.dumps(
                {
                    "schema_version": 1,
                    "status": "downgraded",
                    "board_id": board_id,
                    "tier": committed.tier.value if committed.tier is not None else None,
                    "policy_status": committed.status,
                    "policy_digest": committed.policy_digest,
                    "setup_incomplete": True,
                },
                sort_keys=True,
            )
    except (ManualPermissionError, TierRouteRefusal) as exc:
        return _manual_refusal_payload(board_id, "downgrade", exc)


def _manual_refusal_payload(board_id: str, action: str, exc: Exception) -> str:
    code = (
        exc.code if isinstance(exc, (ManualPermissionError, TierRouteRefusal)) else "manual/refused"
    )
    if isinstance(exc, ManualPermissionError) and not code.startswith("manual/"):
        code = f"manual/{code}"
    return json.dumps(
        {
            "schema_version": 1,
            "status": "refused",
            "code": code,
            "board_id": board_id,
            "action": action,
            "project_root": str(_project_root),
            "message": str(exc),
            "remedies": [f"Ask the human to invoke ${action}."]
            if action in {"downgrade", "mass-erase"}
            else [],
        },
        sort_keys=True,
    )


def _require_loaded_board(handle: TargetSessionHandle) -> BoardConfig:
    if handle.board is None:
        raise RuntimeError(NO_BOARD_CONFIG_MESSAGE)
    return handle.board


def _uart_row_as_port(row: UartRow) -> SerialPortInfo:
    """Present one inventory row in the shape every serial caller already consumes."""

    return SerialPortInfo(
        device=row.port_path,
        description=row.description,
        manufacturer="",
        product="",
        interface="",
        hwid="",
        serial_number=row.usb_serial or "",
        location="",
        vid=row.vid,
        pid=row.pid,
    )


def _resolve_serial_port_for_session(
    handle: TargetSessionHandle,
    *,
    override: str | None,
) -> SerialPortInfo:
    """Keep cache admission failures actionable on every managed UART route."""

    try:
        return _resolve_serial_port_from_inventory(handle, override=override)
    except (AttachmentCacheError, PersistedAuthorityError) as exc:
        path = _attachment_cache.path
        raise RuntimeError(
            f"uart/attachment-cache-unavailable: Automatic UART selection refused because "
            f"attachment hints at '{path}' could not be read or admitted: {exc}. "
            "Stop processes using this non-authority attachment-hint file; back up its "
            f"contents and move aside only '{path}'. Restart the server and explicitly "
            "reconfirm this board's UART selection through board_setup before retrying "
            "automatic serial operations."
        ) from exc


def _resolve_serial_port_from_inventory(
    handle: TargetSessionHandle,
    *,
    override: str | None,
) -> SerialPortInfo:
    """Resolve this board's serial endpoint immediately before a UART action.

    This is the hot path: it runs before `read_serial`, `write_serial`,
    `serial_exchange`, and the `on_exit` finalizer. It never persists or blindly reuses a
    `COM3` / `/dev/tty*` string -- the path is re-derived from a stable identity every
    time, because a port path is not an identity.

    Takes `_hardware_inventory.uart_snapshot()`, not `.snapshot()` -- the full snapshot
    also runs `native_probes()` (a real `pyocd list --probes` subprocess), which would
    put a probe-enumeration call on every UART action regardless of hooks. Under the §0
    gating rule a UART hook runs only when pyserial reports nothing, so a machine with a
    working native port pays no subprocess cost here at all, for probes or for hooks.
    """

    board = _require_loaded_board(handle)
    try:
        snapshot = _hardware_inventory.uart_snapshot()
    except Exception as exc:  # noqa: BLE001 - UART resolution must fail typed, never raw
        raise RuntimeError(f"UART inventory could not be resolved: {exc}") from exc
    if not snapshot.native_uart_available and not snapshot.uarts:
        raise RuntimeError("pyserial is not installed")

    board_id = getattr(board, "board_id", "") or ""
    metadata = session_metadata(handle)
    probe_uid = metadata.probe_uid

    # 1. An explicit planned override selects a listed port without changing ownership.
    if override is None:
        # 2. A recorded selection is re-resolved to its *current* path.
        resolved = _resolve_recorded_uart(
            board_id,
            ProbeIdentity(str(metadata.probe_family or "unknown"), probe_uid or None),
            snapshot,
        )
        if resolved is not None:
            return resolved

    ports = [_uart_row_as_port(row) for row in snapshot.uarts]
    if not ports:
        raise RuntimeError("No serial ports detected")

    if override is None:
        # Filter before every scoring/vendor path: even a strong metadata match
        # cannot automatically borrow another board's actively confirmed cable.
        owners = {
            record.uart_key: record.board_id
            for record in _attachment_cache.load_records()
            if record.confirmed and record.revoked_at is None and record.board_id != board_id
        }
        eligible = []
        excluded = []
        for port in ports:
            key = SerialEndpoint(port.device, port.serial_number, port.vid, port.pid).stable_key()
            if key in owners:
                excluded.append(f"{port.device} is confirmed for board {owners[key]}")
            else:
                eligible.append(port)
        ports = eligible
        if not ports:
            raise _automatic_uart_unavailable(board_id, snapshot, "; ".join(excluded))

    # 3. Fall back to the existing scoring only when there is no recorded selection.
    probe = _ProbeHint(probe_uid) if probe_uid else None
    resolution = resolve_serial_port(
        board=cast(BoardLike, board),
        ports=ports,
        probe=cast(ProbeLike | None, probe),
        override=override,
        # Port count alone is not evidence of a board link. Metadata and vendor
        # matches still support first use, including legitimate non-USB UARTs.
        allow_single_fallback=False,
        run_cmd=_run_cmd,
        interactive=False,
    )
    if resolution.port is None:
        if override is None:
            raise _automatic_uart_unavailable(board_id, snapshot, resolution.note)
        raise RuntimeError(f"Serial port resolution failed: {resolution.note}")
    _record_uart_selection(board_id, resolution.port, snapshot, explicit=override is not None)
    return resolution.port


def _automatic_uart_unavailable(
    board_id: str,
    snapshot: InventorySnapshot,
    reason: str,
) -> RuntimeError:
    visible = ", ".join(f"{row.port_path} ({row.description})" for row in snapshot.uarts) or "none"
    return RuntimeError(
        f"uart/automatic-selection-refused: Cannot associate a serial adapter with board "
        f"{board_id} automatically: {reason}. Ports visible now: {visible}. "
        "Ask the user which adapter to use. For a deliberate per-action choice, submit a new "
        "read_serial-plan, write_serial-plan, or serial_exchange-plan with port set explicitly, "
        "then call the paired action with the same port. This does not change a saved pairing. "
        "To confirm this board's adapter permanently, rerun board_setup."
    )


def _saved_uart_unavailable(
    board_id: str,
    identity: str,
    snapshot: InventorySnapshot,
    reason: str,
) -> RuntimeError:
    visible = ", ".join(f"{row.port_path} ({row.description})" for row in snapshot.uarts) or "none"
    return RuntimeError(
        f"uart/saved-adapter-unavailable: Board {board_id}'s saved serial adapter "
        f"({identity}) is unavailable: {reason}. Ports visible now: {visible}. "
        "If unplugged, reconnect it and retry; a stable USB identity is found even "
        "when its port path changes. To use a different listed port, submit a new "
        "read_serial-plan, write_serial-plan, or serial_exchange-plan for the intended "
        "operation with port set explicitly, then call the paired action with the same "
        "port. Ask the user which adapter to use when more than one port is listed. "
        "To change the saved adapter permanently or restore a revoked selection, "
        "rerun board_setup."
    )


def _resolve_recorded_uart(
    board_id: str,
    probe: ProbeIdentity,
    snapshot: InventorySnapshot,
) -> SerialPortInfo | None:
    """Re-derive this board's recorded endpoint against a fresh snapshot.

    Returns None for an unrecorded board or a run-local inference that needs fresh
    scoring. Missing, revoked, or ambiguous explicit/confirmed selections must
    never become permission to score another port.
    """

    if not board_id:
        return None
    rows_by_path = {normalize_port_name(row.port_path): row for row in snapshot.uarts}
    # Stable endpoints live in AttachmentCache, keyed on (usb_serial, vid, pid); it only
    # ever *reports* port_path, so a path change between runs is handled for free.
    endpoints = [
        SerialEndpoint(row.port_path, row.usb_serial, row.vid, row.pid)
        for row in snapshot.uarts
        if row.identity_scope == "stable"
    ]
    records = [record for record in _attachment_cache.load_records() if record.board_id == board_id]
    if probe.is_stable:
        cached = _attachment_cache.resolve(board_id, probe, endpoints)
        if cached.reused and cached.port_path:
            row = rows_by_path.get(normalize_port_name(cached.port_path))
            if row is not None:
                return _uart_row_as_port(row)
        if cached.reason != "no_record":
            identity = ", ".join(sorted({record.uart_usb_serial for record in records}))
            raise _saved_uart_unavailable(
                board_id, identity or "recorded USB identity", snapshot, cached.reason
            )
    elif records:
        raise _saved_uart_unavailable(
            board_id,
            ", ".join(sorted({record.uart_usb_serial for record in records})),
            snapshot,
            "the current probe has no stable identity to match the saved attachment",
        )
    # Session-local endpoints must never reach AttachmentCache -- `_validated_identity`
    # raises for them, and that refusal is the boundary. They use the run-scoped map.
    selection = _session_uart_selections.recorded(board_id)
    session_row = _session_uart_selections.resolve(board_id, snapshot)
    if session_row is not None:
        return _uart_row_as_port(session_row)
    if selection is not None and selection.explicit:
        raise _saved_uart_unavailable(
            board_id,
            f"{selection.port_path}: {selection.description}",
            snapshot,
            "the session-selected endpoint disappeared or became ambiguous",
        )
    return None


def _record_uart_selection(
    board_id: str,
    port: SerialPortInfo,
    snapshot: InventorySnapshot,
    *,
    explicit: bool,
) -> None:
    """Remember run-local provenance; only a deliberate override authorizes reuse."""

    if not board_id:
        return
    row = next(
        (
            item
            for item in snapshot.uarts
            if normalize_port_name(item.port_path) == normalize_port_name(port.device)
        ),
        None,
    )
    if row is None or row.identity_scope != "session":
        # A stable endpoint is the AttachmentCache's business, not this map's.
        return
    _session_uart_selections.record(
        SessionUartSelection(
            board_id=board_id,
            port_path=row.port_path,
            description=row.description,
            provenance=row.provenance,
            explicit=explicit,
        )
    )


def _run_logged_tool(
    board_id: str,
    tool_name: str,
    normalized_args: Mapping[str, object],
    operation: Callable[[], str],
) -> str:
    started = time.monotonic()
    runtime = _runtime_for(board_id)
    try:
        result = operation()
    except Exception as exc:  # noqa: BLE001 - preserve the original tool failure
        _record_event(
            tool_name,
            normalized_args,
            outcome_kind=ToolOutcome.FAILED,
            error_code=_error_code(exc),
            duration_ms=_duration_ms(started),
            details={"message": str(exc)},
            board_id=board_id,
            session=runtime,
        )
        raise

    _record_event(
        tool_name,
        normalized_args,
        outcome_kind=ToolOutcome.SUCCESS,
        error_code=None,
        duration_ms=_duration_ms(started),
        board_id=board_id,
        session=runtime,
    )
    return result


def _complete_effect(effect: Callable[[], None], result: str) -> str:
    effect()
    return result


@mcp.tool()
def get_state(board_id: str) -> str:
    """Return the current core run state (e.g. HALTED, RUNNING, RESET)."""
    with connection_manager.lock_for(board_id):

        def operation() -> str:
            return target_control.get_state(_handle(board_id))

        return _run_logged_tool(board_id, "get_state", {"board_id": board_id}, operation)


@mcp.tool()
def halt(board_id: str) -> str:
    """Halt the core."""
    with connection_manager.lock_for(board_id):

        def operation() -> str:
            return _complete_effect(lambda: target_control.halt(_handle(board_id)), "Halted.")

        return _run_logged_tool(board_id, "halt", {"board_id": board_id}, operation)


@mcp.tool()
def resume(board_id: str) -> str:
    """Resume execution of the core."""
    with connection_manager.lock_for(board_id):

        def operation() -> str:
            return _complete_effect(lambda: target_control.resume(_handle(board_id)), "Resumed.")

        return _run_logged_tool(board_id, "resume", {"board_id": board_id}, operation)


@mcp.tool()
def step(board_id: str) -> str:
    """Step once, reporting a confirmed single-step halt, HALTED state and PC.

    Owned breakpoints are suspended and restored. Incomplete steps or uncertain
    restoration raise a tool error; unchanged PC is valid for a self-branch.
    """
    with connection_manager.lock_for(board_id):

        def operation() -> str:
            return (
                f"Stepped. pc=0x{target_control.step(_handle(board_id)):08X} "
                "state=HALTED stop_reason=single_step"
            )

        return _run_logged_tool(board_id, "step", {"board_id": board_id}, operation)


@mcp.tool()
def reset(board_id: str, halt_after: bool = True) -> str:
    """Reset the target.

    Args:
        halt_after: If True, halt at the reset vector (reset-and-halt).
            If False, reset and let the target run.
    """
    with connection_manager.lock_for(board_id):

        def operation() -> str:
            return _complete_effect(
                lambda: target_control.reset(_handle(board_id), halt_after=halt_after),
                "Reset and halted." if halt_after else "Reset and running.",
            )

        return _run_logged_tool(
            board_id,
            "reset",
            {"board_id": board_id, "halt_after": halt_after},
            operation,
        )


@mcp.tool()
def read_core_register(board_id: str, name: str) -> str:
    """Read a core register by name (e.g. "pc", "sp", "r0", "xpsr").

    Returns the value as a hex string.
    """
    with connection_manager.lock_for(board_id):

        def operation() -> str:
            return f"0x{target_control.read_core_register(_handle(board_id), name):08X}"

        return _run_logged_tool(
            board_id,
            "read_core_register",
            {"board_id": board_id, "name": name},
            operation,
        )


@mcp.tool()
def write_core_register(board_id: str, name: str, value: str) -> str:
    """Write a core register by name. ``value`` may be hex (0x...) or decimal."""
    with connection_manager.lock_for(board_id):

        def operation() -> str:
            return _complete_effect(
                lambda: target_control.write_core_register(
                    _handle(board_id), name, _parse_int(value)
                ),
                f"Wrote {value} to {name}.",
            )

        return _run_logged_tool(
            board_id,
            "write_core_register",
            {"board_id": board_id, "name": name, "value": value},
            operation,
        )


@mcp.tool()
def read_memory(board_id: str, address: str, word_size: int = 32) -> str:
    """Read a single value from memory.

    Args:
        address: Memory address, hex (0x...) or decimal.
        word_size: Transfer size in bits: 8, 16, or 32.
    """
    with connection_manager.lock_for(board_id):
        started = time.monotonic()
        normalized_args = {
            "board_id": board_id,
            "address": address,
            "word_size": word_size,
        }
        if not _word_size_is_valid(word_size):
            return _refuse_invalid_argument(
                "read_memory",
                normalized_args,
                code="memory/invalid-word-size",
                message="word_size must be one of: 8, 16, 32.",
                started=started,
                board_id=board_id,
                session=_runtime_for(board_id),
            )

        def operation() -> str:
            value = target_control.read_memory(_handle(board_id), _parse_int(address), word_size)
            return f"0x{value:0{word_size // 4}X}"

        return _run_logged_tool(
            board_id,
            "read_memory",
            normalized_args,
            operation,
        )


@mcp.tool()
def read_memory_block(board_id: str, address: str, length: int) -> str:
    """Read ``length`` bytes from memory starting at ``address``.

    Returns the bytes as a space-separated hex string.
    """
    with connection_manager.lock_for(board_id):
        started = time.monotonic()
        normalized_args = {"board_id": board_id, "address": address, "length": length}
        if length <= 0:
            return _refuse_invalid_argument(
                "read_memory_block",
                normalized_args,
                code="memory/invalid-length",
                message="length must be > 0.",
                started=started,
                board_id=board_id,
                session=_runtime_for(board_id),
            )

        def operation() -> str:
            values = target_control.read_memory_block(
                _handle(board_id), _parse_int(address), length
            )
            return " ".join(f"{byte:02X}" for byte in values)

        return _run_logged_tool(board_id, "read_memory_block", normalized_args, operation)


@mcp.tool()
def read_symbol_u32(board_id: str, elf_path: str, symbol_name: str) -> str:
    """Resolve ``symbol_name`` in ``elf_path`` and read its 32-bit value from target memory."""
    with connection_manager.lock_for(board_id):
        normalized_args = {
            "board_id": board_id,
            "elf_path": elf_path,
            "symbol_name": symbol_name,
        }

        def operation() -> str:
            resolved = read_symbol_u32_from_elf(_handle(board_id), elf_path, symbol_name)
            if resolved.value_u32 is None:  # pragma: no cover - service always populates this field
                raise RuntimeError(
                    f"Resolved symbol '{symbol_name}' did not produce a 32-bit value."
                )
            resolved_path = resolve_project_path(elf_path)
            return (
                f"Symbol {resolved.name} from {resolved_path} "
                f"@0x{resolved.address:08X} size={resolved.size} type={resolved.type} "
                f"value_u32=0x{resolved.value_u32:08X}"
            )

        return _run_logged_tool(board_id, "read_symbol_u32", normalized_args, operation)


@mcp.tool()
def write_memory(
    board_id: str,
    symbol_or_address: str | int,
    value: object,
    width: int = 32,
    allow_address_fallback: bool = False,
    reason: str | None = None,
    elf_artifact: str | None = None,
) -> str:
    """Write a planned symbol using its ELF, or a justified mapped raw address."""

    return memory_tool_handlers["write_memory"](
        board_id,
        symbol_or_address,
        value,
        width,
        allow_address_fallback,
        reason,
        elf_artifact,
    )


def _symbol_artifact_for_handle(handle: TargetSessionHandle) -> Path:
    if handle.board is None:
        raise ReferenceArtifactError(
            "Symbol access requires a connected board with canonical firmware metadata."
        )
    binding = _current_symbol_artifacts.get(handle.board.board_id)
    if binding is not None:
        artifact, expected_digest = binding
        try:
            actual_digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
        except OSError as exc:
            raise ReferenceArtifactError(
                f"Current symbol artifact is unreadable: {artifact}"
            ) from exc
        if actual_digest != expected_digest:
            raise ReferenceArtifactError(f"Current symbol artifact changed after flash: {artifact}")
        return artifact
    raise ReferenceArtifactError(
        "No current-project ELF/AXF is bound in this Server Run. Pass the project's local symbol "
        "artifact as elf_artifact; no implicit firmware is substituted for project "
        "symbols."
    )


def _prepare_flashed_symbol_artifact(
    tool_name: str, board_id: str, artifact: Path
) -> tuple[Path, str]:
    del tool_name, board_id
    if artifact.suffix.casefold() in {".elf", ".axf"}:
        elf_artifact = artifact
    else:
        companions = tuple(
            path for suffix in (".elf", ".axf") if (path := artifact.with_suffix(suffix)).is_file()
        )
        if len(companions) != 1:
            raise ReferenceArtifactError(
                "Cannot bind symbols for HEX flash without exactly one same-stem ELF or AXF."
            )
        elf_artifact = companions[0]
    try:
        resolved = elf_artifact.expanduser().resolve(strict=True)
        digest = hashlib.sha256(resolved.read_bytes()).hexdigest()
    except OSError as exc:
        raise ReferenceArtifactError(
            f"Cannot prepare the current application ELF before flash: {elf_artifact}"
        ) from exc
    return resolved, digest


def _bind_flashed_symbol_artifact(board_id: str, binding: object) -> None:
    if not isinstance(binding, tuple) or len(binding) != 2:
        raise TypeError("Invalid prepared symbol artifact binding.")
    artifact, digest = binding
    if not isinstance(artifact, Path) or not isinstance(digest, str):
        raise TypeError("Invalid prepared symbol artifact binding.")
    _current_symbol_artifacts[board_id] = (artifact, digest)


@mcp.tool()
def set_breakpoint(board_id: str, address: str) -> str:
    """Set a hardware/software breakpoint at ``address``."""
    with connection_manager.lock_for(board_id):

        def operation() -> str:
            return _complete_effect(
                lambda: target_control.set_breakpoint(_handle(board_id), _parse_int(address)),
                f"Breakpoint set at {address}.",
            )

        return _run_logged_tool(
            board_id,
            "set_breakpoint",
            {"board_id": board_id, "address": address},
            operation,
        )


@mcp.tool()
def remove_breakpoint(board_id: str, address: str) -> str:
    """Remove the breakpoint at ``address``."""
    with connection_manager.lock_for(board_id):

        def operation() -> str:
            return _complete_effect(
                lambda: target_control.remove_breakpoint(_handle(board_id), _parse_int(address)),
                f"Breakpoint removed at {address}.",
            )

        return _run_logged_tool(
            board_id,
            "remove_breakpoint",
            {"board_id": board_id, "address": address},
            operation,
        )


@mcp.tool()
def flash_firmware(
    board_id: str,
    path: str | None = None,
    halt_after_reset: bool = False,
) -> str:
    """Flash firmware through the shared target-control service layer.

    Args:
        path: Optional explicit artifact path. When omitted, resolve the default
            flash artifact for the connected session's loaded board config.
            Returns the resolved path in the success text.
        halt_after_reset: If True, leave the target halted after flashing.
            If False, reset and let it run.
    """
    with connection_manager.lock_for(board_id):
        started = time.monotonic()
        runtime = _runtime_for(board_id)
        normalized_args: dict[str, object] = {
            "board_id": board_id,
            "path": path,
            "halt_after_reset": halt_after_reset,
            "artifact_source": "default" if path is None else "explicit",
            "artifact_path": path,
        }
        handle = connection_manager.maybe_connection(board_id)
        pending_handle = handle.handle if handle is not None else None
        try:
            request = resolve_flash_request(
                pending_handle,
                explicit_path=path,
                action_context=_action_context("flash_firmware", board_id),
            )
            active_handle = _handle(board_id)
            normalized_args.update(request.identity.as_log_fields())
            flashed, result = target_control.flash_firmware(
                active_handle,
                request.artifact_path,
                halt_after_reset=halt_after_reset,
                artifact_sha256=request.identity.sha256,
            )
            state = result.target_state
        except PolicyRefusal as exc:
            _record_event(
                "flash_firmware",
                normalized_args,
                outcome_kind=ToolOutcome.REFUSED,
                error_code=exc.code,
                duration_ms=_duration_ms(started),
                details={"message": exc.message},
                board_id=board_id,
                session=runtime,
            )
            return _format_refusal(exc, session_id=_active_session_id(board_id))
        except Exception as exc:  # noqa: BLE001 - preserve backend failure text
            _record_event(
                "flash_firmware",
                normalized_args,
                outcome_kind=ToolOutcome.FAILED,
                error_code=_error_code(exc),
                duration_ms=_duration_ms(started),
                details={"message": str(exc)},
                board_id=board_id,
                session=runtime,
            )
            raise

        _record_event(
            "flash_firmware",
            normalized_args,
            outcome_kind=ToolOutcome.SUCCESS,
            error_code=None,
            duration_ms=_duration_ms(started),
            details={"programming": result.programming_summary(), "target_state": state},
            board_id=board_id,
            session=runtime,
        )
        suffix = (
            f"target left {state}."
            if state != "reset_state_unconfirmed"
            else "final reset state is unconfirmed; reconnect and check target state before use."
        )
        return (
            f"Flashed {flashed} via {session_metadata(active_handle).route_used}; "
            f"read back and verified {result.verified_bytes} addressed bytes; {suffix}"
        )


@mcp.tool()
def read_serial(
    board_id: str,
    expected_text: str | None = None,
    read_seconds: float = 3.0,
    baudrate: int | None = None,
    port: str | None = None,
    reset_on_open: bool = False,
) -> str:
    """Capture bounded UART output through the planned board-scoped UART service."""

    services = SerialToolServices(
        runtime_for=_runtime_for,
        active_session_id=_active_session_id,
        duration_ms=_duration_ms,
        record_event=_record_event,
        format_refusal=_format_refusal,
        handle_for=_handle,
        resolve_port=_resolve_serial_port_for_session,
        capture_uart=lambda *args, **kwargs: capture_uart_output(*args, **kwargs),
        write_uart=lambda *args, **kwargs: write_uart_output(*args, **kwargs),
        exchange_uart=lambda *args, **kwargs: exchange_uart_output(*args, **kwargs),
        reset_target=lambda handle: target_control.reset(handle, halt_after=False),
        no_board_config_message=NO_BOARD_CONFIG_MESSAGE,
    )
    return read_serial_action(
        services,
        board_id,
        expected_text,
        read_seconds,
        baudrate,
        port,
        reset_on_open,
    )


@mcp.tool()
def write_serial(
    board_id: str,
    text: str,
    baudrate: int | None = None,
    port: str | None = None,
    append_newline: bool = False,
    timeout_seconds: float = 1.0,
) -> str:
    """Write bounded UTF-8 text through the planned board-scoped UART service."""

    services = SerialToolServices(
        runtime_for=_runtime_for,
        active_session_id=_active_session_id,
        duration_ms=_duration_ms,
        record_event=_record_event,
        format_refusal=_format_refusal,
        handle_for=_handle,
        resolve_port=_resolve_serial_port_for_session,
        capture_uart=lambda *args, **kwargs: capture_uart_output(*args, **kwargs),
        write_uart=lambda *args, **kwargs: write_uart_output(*args, **kwargs),
        exchange_uart=lambda *args, **kwargs: exchange_uart_output(*args, **kwargs),
        reset_target=lambda handle: target_control.reset(handle, halt_after=False),
        no_board_config_message=NO_BOARD_CONFIG_MESSAGE,
    )
    return write_serial_action(
        services,
        board_id,
        text,
        baudrate,
        port,
        append_newline,
        timeout_seconds,
    )


_legacy_connect = connect
_legacy_disconnect = disconnect
_legacy_get_board_info = get_board_info
_legacy_get_state = get_state
_legacy_halt = halt
_legacy_resume = resume
_legacy_step = step
_legacy_reset = reset
_legacy_read_core_register = read_core_register
_legacy_write_core_register = write_core_register

session_tool_handlers = build_session_handlers(
    SessionToolServices(
        connect=_legacy_connect,
        connect_override=_connect_override_impl,
        disconnect=_legacy_disconnect,
        get_board_info=_legacy_get_board_info,
        get_state=_legacy_get_state,
    )
)
execution_tool_handlers = build_execution_handlers(
    ExecutionToolServices(
        halt=_legacy_halt,
        resume=_legacy_resume,
        step=_legacy_step,
        reset=lambda board_id, halt_after: _legacy_reset(board_id, halt_after=halt_after),
        connect_under_reset=_connect_under_reset_impl,
    )
)
register_services = RegisterToolServices(
    supported_registers=_supported_registers_for,
    read_register=_legacy_read_core_register,
    write_register=lambda board_id, name, value: _legacy_write_core_register(
        board_id, name, str(value)
    ),
    masked_register_write=_masked_register_write,
    check_register_write=_check_register_safety,
)
register_tool_handlers = build_register_handlers(register_services)


def _prepared_symbol_write_for(
    board_id: str,
    symbol: str,
    elf_artifact: str | None,
) -> ResolvedSymbol | None:
    """Consume the symbol resolved by this invocation's guarded containment pass."""

    operation = current_operation()
    if operation is None:
        return None
    prepared = operation.prepared.pop("write_memory_symbol", None)
    if prepared is None:
        raise RuntimeError("Guarded symbol write has no prepared containment result.")
    prepared_board, prepared_symbol, prepared_elf, resolved = cast(
        tuple[str, str, str | None, ResolvedSymbol], prepared
    )
    if prepared_board != board_id or prepared_symbol != symbol or prepared_elf != elf_artifact:
        raise RuntimeError("Prepared symbol write does not match the guarded invocation.")
    return resolved


def _read_memory_with_symbol_tracking(handle: Any, address: int, width: int) -> int:
    # A handler can still refuse a changed ELF after dispatch preflight. Reset
    # cleanup is appropriate only once this read actually enters the backend.
    operation = current_operation()
    if operation is not None and operation.tool_name == "read_memory_symbol":
        selection = cast(SymbolArtifactSelection, operation.prepared["read_memory_symbol_artifact"])
        refusal = _reverify_symbol_artifact(memory_services, handle, selection)
        if refusal is not None:
            raise PlanRefusal(
                refusal.code,
                refusal.message,
                session_id=_active_session_id(cast(str, operation.board_id)),
            )
        operation.prepared["read_memory_symbol_io_started"] = True
    return target_control.read_memory(handle, address, width)


memory_services = MemoryToolServices(
    runtime_for=_runtime_for,
    active_session_id=_active_session_id,
    duration_ms=_duration_ms,
    record_event=_record_event,
    format_refusal=_format_refusal,
    handle_for=_handle,
    symbol_artifact_for=_symbol_artifact_for_handle,
    find_symbols=lambda artifact, query: find_symbols(artifact, query),
    resolve_symbol=resolve_symbol,
    read_target_memory=_read_memory_with_symbol_tracking,
    read_target_block=target_control.read_memory_block,
    write_target_memory=target_control.write_memory,
    check_memory_read=_check_memory_read_safety,
    check_memory_write=_check_memory_safety,
    prepared_symbol_for=_prepared_symbol_write_for,
)
memory_tool_handlers = build_memory_handlers(memory_services)


class _PendingGenericAllocation:
    __slots__ = ("expected_map_digest", "artifact_digest", "connection_id", "document")

    def __init__(
        self,
        expected_map_digest: str,
        artifact_digest: str,
        connection_id: str,
        document: GenericSafetyMapDocument,
    ) -> None:
        self.expected_map_digest = expected_map_digest
        self.artifact_digest = artifact_digest
        self.connection_id = connection_id
        self.document = document


_pending_generic_allocations: dict[str, _PendingGenericAllocation] = {}


def _stage_generic_allocation(
    board_id: str,
    artifact: Path,
    pending_handle: object,
) -> None:
    _pending_generic_allocations.pop(board_id, None)
    # Lite flash uses its confirmed artifact/sector containment, not full-tier
    # generic allocation authority. Other tiers still require a full document.
    if _tier_router.state_for(board_id).tier is Tier.SETUP_LITE:
        return
    current = _active_full_document(board_id)
    if not isinstance(current, GenericSafetyMapDocument):
        return
    if not isinstance(pending_handle, TargetSessionHandle):
        raise SafetyPolicyError(
            "safety/session-missing",
            "Generic application allocation requires the active validated target session.",
            remedy=("connect", "board_validate"),
        )
    _, artifact_sectors = _safety_policy.check_generic_application_candidate(
        board_id,
        artifact,
        current_target=_current_target(board_id),
        document=current,
    )
    profile = _active_policy_profile(board_id)
    if profile.mcu_part_number is None:
        raise SafetyMapError("generic profile has no exact MCU part number")
    if profile.device_support is None:
        raise SafetyMapError("generic profile has no persisted device-support authority")
    support = _replay_profile_device_support(profile)
    geometry = resolve_device_support_geometry(support, _profile_repository.store)
    if geometry.driver_proof_digest is None:
        raise SafetyPolicyError(
            "safety/driver-unbounded",
            "The selected pack does not prove bounded sector erase/program behavior.",
            remedy=("board_safety_refresh",),
        )
    physical_sectors = tuple(item.address_range for item in current.geometry.erase_sectors)
    selected = set(artifact_sectors)
    prior_digest: str | None = None
    if current.deployment_policy != {"kind": "none"}:
        selected.update(
            AddressRange(int(item["start"]), int(item["end"]))
            for item in cast(list[dict[str, int]], current.deployment_policy["sectors"])
        )
        prior_digest = cast(str, current.deployment_policy["allocation_digest"])
    first = min(physical_sectors.index(item) for item in selected)
    last = max(physical_sectors.index(item) for item in selected)
    allocation_sectors = physical_sectors[first : last + 1]
    allocation_range = AddressRange(allocation_sectors[0].start, allocation_sectors[-1].end)
    if current.partitions.application is not None and current.partitions.application.contains(
        allocation_range
    ):
        return
    artifact_digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
    policy = build_artifact_application_allocation(
        allocation_sectors,
        driver_proof_digest=geometry.driver_proof_digest,
        creation_map_digest=current.canonical_digest,
        creation_artifact_digest=artifact_digest,
        parent_allocation_digest=prior_digest,
    )
    allocated = generic_map_with_allocation(current, policy)
    connection = connection_manager.connection_for(board_id)
    _pending_generic_allocations[board_id] = _PendingGenericAllocation(
        current.canonical_digest,
        artifact_digest,
        connection.connection_id,
        allocated,
    )


def _prepare_generic_allocation(
    tool_name: str,
    board_id: str,
    artifact: Path,
    pending_handle: object,
) -> _PendingGenericAllocation | None:
    del pending_handle
    if tool_name != "flash_application":
        return None
    if _tier_router.state_for(board_id).tier is Tier.SETUP_LITE:
        _pending_generic_allocations.pop(board_id, None)
        return None
    current = _active_full_document(board_id)
    if not isinstance(current, GenericSafetyMapDocument):
        return None
    pending = _pending_generic_allocations.pop(board_id, None)
    if pending is None:
        if current.partitions.application is not None:
            return None
        raise SafetyPolicyError(
            "safety/allocation-proof-missing",
            "The pre-execution artifact allocation proof is unavailable.",
            remedy=("replace_flash_plan",),
        )
    connection = connection_manager.connection_for(board_id)
    if (
        pending.expected_map_digest != current.canonical_digest
        or pending.connection_id != connection.connection_id
        or pending.artifact_digest != hashlib.sha256(artifact.read_bytes()).hexdigest()
    ):
        raise SafetyPolicyError(
            "safety/allocation-proof-stale",
            "The board, map, or artifact changed after allocation validation.",
            remedy=("replace_flash_plan",),
        )
    return pending


def _commit_generic_allocation(board_id: str, pending: object) -> None:
    if not isinstance(pending, _PendingGenericAllocation):
        raise TypeError("invalid generic deployment allocation")
    state = _capability_policies.resolve(board_id)
    active = _active_full_document(board_id, state=state)
    if (
        state.tier is not Tier.SETUP_FULL
        or state.profile_snapshot is None
        or not isinstance(active, GenericSafetyMapDocument)
        or active.canonical_digest != pending.expected_map_digest
    ):
        raise SafetyPolicyError(
            "safety/allocation-proof-stale",
            "The active protected policy changed before deployment allocation commit.",
            remedy=("replace_flash_plan",),
        )
    projected = _safety_repository.load_current(board_id)
    if not isinstance(projected, GenericSafetyMapDocument):
        raise SafetyPolicyError(
            "safety/allocation-proof-stale",
            "The compatibility map is no longer a generic deployment policy.",
            remedy=("replace_flash_plan",),
        )
    selected = pending.document
    projection_commit_required = True
    if projected.canonical_digest != pending.expected_map_digest:
        try:
            replayed = generic_map_with_allocation(active, projected.deployment_policy)
            valid_successor = (
                replayed.canonical_digest == projected.canonical_digest
                and projected.canonical_digest == pending.document.canonical_digest
            )
        except (AttributeError, SafetyMapError, TypeError, ValueError):
            valid_successor = False
        if not valid_successor:
            raise SafetyPolicyError(
                "safety/allocation-proof-stale",
                "The compatibility map changed incompatibly before deployment allocation commit.",
                remedy=("replace_flash_plan",),
            )
        # A previous projection-first process may have persisted this exact
        # direct successor without advancing the authoritative generation.
        # Its parent/digests/geometry were replayed above, so adopt it rather
        # than discarding one-way ownership or widening it again.
        selected = projected
        projection_commit_required = False
    # The immutable capability generation is the protected-route authority;
    # publish the one-way allocation there before updating its compatibility
    # projection or touching hardware. A projection-first failure would leave
    # later recovery validating against the old active snapshot.
    try:
        with _capability_policies.lock_for(board_id):
            _capability_policies.commit(
                board_id,
                Tier.SETUP_FULL,
                setup_incomplete=state.setup_incomplete,
                profile_snapshot=state.profile_snapshot,
                map_snapshot=selected.to_document(),
                evidence=state.evidence,
                retained_generations=state.retained_generations,
                expected_state=state,
            )
            if projection_commit_required:
                _safety_repository.commit_if_current(
                    board_id, pending.expected_map_digest, pending.document
                )
            connection = connection_manager.maybe_connection(board_id)
            if connection is not None:
                gate_manager.refresh_map_stamp(
                    board_id, connection.connection_id, selected.canonical_digest
                )
    except CapabilityPolicyConflict as exc:
        raise SafetyPolicyError(
            "safety/allocation-proof-stale", str(exc), remedy=("replace_flash_plan",)
        ) from exc


def _clear_generic_allocation(board_id: str) -> None:
    _pending_generic_allocations.pop(board_id, None)


def _resolve_admitted_flash_request(
    handle: TargetSessionHandle | None,
    artifact: str,
    context: ActionContext,
) -> ResolvedFlashRequest:
    """Resolve the flash artifact bound to this invocation's guarded containment pass.

    Containment, allocation and the plan's artifact binding approved one content
    digest; execution refuses other content instead of silently re-approving it.
    """

    request = resolve_flash_request(handle, explicit_path=artifact, action_context=context)
    operation = current_operation()
    if operation is None:
        return request
    prepared = operation.prepared.pop("flash_artifact", None)
    if prepared is None:
        raise RuntimeError("Guarded flash has no prepared containment result.")
    prepared_tool, prepared_path, prepared_sha256 = cast(tuple[str, Path, str], prepared)
    if prepared_tool != context.action_name:
        raise RuntimeError("Prepared flash artifact does not match the guarded invocation.")
    if prepared_path != request.artifact_path or prepared_sha256 != request.identity.sha256:
        raise PolicyRefusal(
            "flash/artifact-changed",
            f"Flash artifact {request.artifact_path} changed after its containment and "
            f"allocation checks (sha256 {request.identity.sha256}, approved "
            f"{prepared_sha256}); nothing was reset, erased or programmed. Let the build "
            "finish, then flash the artifact again.",
            session_id=context.session_id,
        )
    return request


flash_services = FlashToolServices(
    runtime_for=_runtime_for,
    active_session_id=_active_session_id,
    duration_ms=_duration_ms,
    record_event=_record_event,
    format_refusal=_format_refusal,
    action_context=_action_context,
    maybe_handle_for=_maybe_handle,
    handle_for=_handle,
    resolve_request=_resolve_admitted_flash_request,
    flash_target=lambda handle, artifact, artifact_sha256: target_control.flash_firmware(
        handle,
        artifact,
        halt_after_reset=False,
        artifact_sha256=artifact_sha256,
    ),
    check_flash_support=lambda handle, artifact, artifact_sha256: (
        target_control.check_flash_support(handle, artifact, artifact_sha256=artifact_sha256)
    ),
    error_code=_error_code,
    validate_flash=_check_flash_safety,
    prepare_symbol_artifact=_prepare_flashed_symbol_artifact,
    bind_symbol_artifact=_bind_flashed_symbol_artifact,
    prepare_generic_allocation=_prepare_generic_allocation,
    commit_generic_allocation=_commit_generic_allocation,
    clear_generic_allocation=_clear_generic_allocation,
)
flash_tool_handlers = build_flash_handlers(flash_services)

serial_services = SerialToolServices(
    runtime_for=_runtime_for,
    active_session_id=_active_session_id,
    duration_ms=_duration_ms,
    record_event=_record_event,
    format_refusal=_format_refusal,
    handle_for=_handle,
    resolve_port=_resolve_serial_port_for_session,
    capture_uart=lambda *args, **kwargs: capture_uart_output(*args, **kwargs),
    write_uart=lambda *args, **kwargs: write_uart_output(*args, **kwargs),
    exchange_uart=lambda *args, **kwargs: exchange_uart_output(*args, **kwargs),
    reset_target=lambda handle: target_control.reset(handle, halt_after=False),
    no_board_config_message=NO_BOARD_CONFIG_MESSAGE,
)
serial_tool_handlers = build_serial_handlers(serial_services)

breakpoint_services = BreakpointToolServices(
    runtime_for=_runtime_for,
    active_session_id=_active_session_id,
    duration_ms=_duration_ms,
    record_event=_record_event,
    format_refusal=_format_refusal,
    handle_for=_handle,
    resolve_symbol=resolve_symbol,
    set_target_breakpoint=target_control.set_breakpoint,
    remove_target_breakpoint=target_control.remove_breakpoint,
    check_breakpoint=_check_breakpoint_safety,
)
breakpoint_tool_handlers = build_breakpoint_handlers(breakpoint_services)

misc_tool_handlers = build_misc_handlers(
    MiscToolServices(
        runtime_for=_runtime_for,
        duration_ms=_duration_ms,
        record_event=_record_event,
    )
)
artifact_tool_handlers = build_artifact_handlers()

for _legacy_name in (
    "connect",
    "disconnect",
    "get_board_info",
    "get_state",
    "halt",
    "resume",
    "step",
    "reset",
    "read_core_register",
    "write_core_register",
    "read_memory",
    "read_memory_block",
    "read_symbol_u32",
    "write_memory",
    "set_breakpoint",
    "remove_breakpoint",
    "flash_firmware",
    "read_serial",
    "write_serial",
):
    mcp.remove_tool(_legacy_name)

for _handler_name, _handler in (
    session_tool_handlers
    | execution_tool_handlers
    | register_tool_handlers
    | memory_tool_handlers
    | flash_tool_handlers
    | serial_tool_handlers
    | breakpoint_tool_handlers
    | misc_tool_handlers
    | artifact_tool_handlers
).items():
    mcp.add_tool(
        _handler,
        name=_handler_name,
        description=_handler.__doc__,
        structured_output=False,
    )

raw_tool_handlers = build_raw_handlers(
    RawToolServices(
        router=lambda: _tier_router,
        global_stop=_monitor.check_block,
        handle_for=_handle,
        read_memory=target_control.read_memory,
        read_block=target_control.read_memory_block,
        write_memory=target_control.write_memory,
        write_register=target_control.write_core_register,
        set_breakpoint=target_control.set_breakpoint,
        reset=lambda handle, halt_after: target_control.reset(handle, halt_after=halt_after),
        flash=lambda handle, artifact, base_address: target_control.flash_firmware(
            handle, artifact, halt_after_reset=False, base_address=base_address
        ),
        recover=lambda handle, mechanism: target_control.recover_target(
            handle, recover_mode=mechanism
        ),
        capture_uart=lambda *args, **kwargs: capture_uart_output(*args, **kwargs),
        write_uart=lambda *args, **kwargs: write_uart_output(*args, **kwargs),
        exchange_uart=lambda *args, **kwargs: exchange_uart_output(*args, **kwargs),
        # Resolve at call time: raw handlers register before the unlock
        # coordinator/finalizer is constructed below.
        finalize_recovery=lambda board_id: _finalize_unlock_recovery(board_id),
        authorize_recovery=lambda board_id, mechanism: _authorize_raw_recovery(board_id, mechanism),
    )
)


def _raw_refusal_context(operation: str, board_id: str) -> Mapping[str, object]:
    """Enrich dispatcher-time raw refusals from the same current tier snapshot."""

    state = _tier_router.state_for(board_id)
    assert state.tier is not None
    payload: dict[str, object] = {"tier": state.tier.value}
    if state.tier is not Tier.SETUP_FULL:
        payload["raw"] = True
    try:
        warning = _tier_router.raw_error_warning(operation, board_id, state=state)
    except TierRouteRefusal:
        warning = None
    if warning is not None:
        payload["warning"] = warning
    return payload


def _tiered_batch_child_result(
    board_id: str,
    tool_name: str,
    result: Any,
) -> Any:
    """Give setup-lite safe fallback children their versioned result envelope.

    Safe tools predate tier routing and retain their human-readable Layer-2
    reply at the direct/full surface.  A static MCP client reaches a newly
    admitted setup-lite safe operation through an ``action_batch`` fallback,
    though, and needs a stable machine-readable result to distinguish an
    allowed mapped action from a late containment refusal.  Keep that narrow
    adaptation at the tier/batch boundary so legacy full child payloads remain
    byte-for-byte compatible.
    """

    if tool_name not in route_names("safe") or not isinstance(result, str):
        return result
    state = _tier_router.state_for(board_id)
    if state.tier is not Tier.SETUP_LITE:
        return result
    body = result.split("\n", 1)[0]
    refusal = re.fullmatch(r"Refused \[([^]]+)\]: (.*?)(?: session_id=.*)?", body)
    payload: dict[str, object] = {
        "schema_version": 1,
        "board_id": board_id,
        "tier": state.tier.value,
        "operation": tool_name,
    }
    if refusal is not None:
        payload.update(
            {
                "status": "refused",
                "code": refusal.group(1),
                "message": refusal.group(2),
            }
        )
    else:
        payload.update({"status": "ok", "result": body})
    return json.dumps(payload, sort_keys=True)


def _tiered_batch_child_error(
    board_id: str,
    tool_name: str,
    error: BaseException,
) -> Any | None:
    """Preserve a late lite safety refusal, with its own code, as a structured failed child.

    Plan submission intentionally does not grant a range forever: the guarded
    child rechecks the immutable map just before target I/O.  That recheck is a
    normal tiered refusal. The batch must retain it and stop before the next
    child, just as it does for an unnormalized dispatch exception.
    """

    if tool_name not in route_names("safe"):
        return None
    state = _tier_router.state_for(board_id)
    if state.tier is not Tier.SETUP_LITE:
        return None
    # The MCP layer wraps a handler's exception, so the refusal is its cause.
    refusal: BaseException | None = error
    while refusal is not None and not isinstance(refusal, SafetyPolicyError):
        refusal = refusal.__cause__
    if refusal is None:
        return None
    return json.dumps(
        {
            "schema_version": 1,
            "status": "refused",
            "code": refusal.code,
            "board_id": board_id,
            "tier": state.tier.value,
            "operation": tool_name,
            "message": str(error).split("\n", 1)[0],
        },
        sort_keys=True,
    )


if set(raw_tool_handlers) != set(route_names("raw")):
    raise RuntimeError("raw handler registration does not match the tier route inventory")
for _raw_name, _raw_handler in raw_tool_handlers.items():
    mcp.add_tool(
        _raw_handler,
        name=_raw_name,
        description=_raw_handler.__doc__,
        structured_output=False,
    )
    forbid_unknown_tool_arguments(mcp, _raw_name)
    mcp.configure_layer2(_raw_name)
    mcp.configure_json_refusals(_raw_name, context=_raw_refusal_context)
    mcp.configure_route_guard(_raw_name, guard=_enforce_raw_invocation)
    mcp.configure_guarded_dispatch(
        _raw_name,
        guard=_enforce_raw_invocation,
        lock_for_board=lambda board_id: connection_manager.lock_for(board_id),
    )

# FastMCP ignores unknown fields by default. Normal connect must fail closed rather than silently
# dropping manual override fields, including when it is dispatched as an action_batch child.
forbid_unknown_tool_arguments(mcp, "connect")
forbid_unknown_tool_arguments(mcp, "collect_build_artifacts")

LAYER2_ACTIONS = tuple(
    session_tool_handlers
    | execution_tool_handlers
    | register_tool_handlers
    | memory_tool_handlers
    | flash_tool_handlers
    | serial_tool_handlers
    | breakpoint_tool_handlers
    | misc_tool_handlers
)
for _layer2_action in LAYER2_ACTIONS:
    mcp.configure_layer2(_layer2_action)

# The target-unlock coordinator owns its additional one-time disclosure
# handshake below, but it remains a ``safe`` row in the same inventory.
GUARDED_ACTIONS = tuple(name for name in route_names("safe") if name != "target_unlock")
for _guarded_action in GUARDED_ACTIONS:
    tool_registry.configure(
        _guarded_action,
        hidden=True,
        locked=True,
        prerequisite=f"{_guarded_action}-plan",
    )
    mcp.configure_guarded_dispatch(
        _guarded_action,
        guard=_enforce_guarded_invocation,
        lock_for_board=lambda board_id: connection_manager.lock_for(board_id),
    )
    mcp.configure_route_guard(_guarded_action, guard=_enforce_tier_route)

for _direct_hardware_action in route_names("direct"):
    mcp.configure_route_guard(_direct_hardware_action, guard=_enforce_direct_tiered_hardware)
    mcp.configure_guarded_dispatch(
        _direct_hardware_action,
        guard=_enforce_direct_tiered_hardware,
        lock_for_board=lambda board_id: connection_manager.lock_for(board_id),
    )

# Symbol resolution is local metadata, but this path proceeds to a mapped memory
# read; it must not bypass raw/no-setup route precedence.
mcp.configure_route_guard("read_memory_symbol", guard=_enforce_tier_route)
mcp.configure_guarded_dispatch(
    "read_memory_symbol",
    guard=_enforce_symbol_read,
    lock_for_board=lambda board_id: connection_manager.lock_for(board_id),
)

plan_tool_handlers = register_plan_tools(
    mcp,
    plan_engine,
    (PLAN_DEFINITIONS[action] for action in GUARDED_ACTIONS),
    _active_session_id,
)


def _built_in_target_names() -> set[str]:
    from pyocd.target.builtin import BUILTIN_TARGETS  # type: ignore[reportMissingImports]

    return {str(name).casefold() for name in BUILTIN_TARGETS}


def _installed_setup_target_candidates(part_number: str) -> tuple[str, ...]:
    """Inventory installed part compatibility and usable static geometry.

    Use the same conservative metadata check as admission and persisted replay.
    Research evidence and live compatibility checks are still required.
    """

    eligible: list[str] = []
    for target in sorted(_built_in_target_names()):
        try:
            resolve_builtin_target_support(part_number, target)
        except PackProvisionError:
            continue
        eligible.append(target)
    return tuple(eligible)


def _target_names() -> tuple[str, ...]:
    # Use pyOCD's pinned in-process registry.  Parsing its human-formatted CLI
    # table was locale-dependent on Windows and could turn a supported target
    # into an empty inventory when a description contained non-ASCII text.
    names = _built_in_target_names()
    for pack in load_manifest(_firm_store.layout.pack_manifest):
        names.update(target.casefold() for target in pack.provides_targets)
    return tuple(sorted(names))


def _active_connection_rows() -> tuple[ActiveConnectionRow, ...]:
    """Describe every probe this process already has open.

    pyOCD inventory intentionally omits probes already opened by this process.
    Validation must still be able to select and stamp the server-owned active
    connection. A hardware UID remains the stable inventory key; a UID-less
    provider is represented only by its exact live, session-local connection ID.

    `assigned_board_ids()` snapshots the key set under lock and releases it before
    this loop re-acquires the lock per board via `connection_for`. A board that
    disconnects in the gap would make `connection_for` raise `BoardNotConnectedError`
    mid-iteration; `maybe_connection` and skipping `None` closes that TOCTOU -- a
    board that vanished between the two calls simply isn't reported as active,
    which is correct, since it no longer is.
    """

    rows: list[ActiveConnectionRow] = []
    for board_id in connection_manager.assigned_board_ids():
        connection = connection_manager.maybe_connection(board_id)
        if connection is None:
            continue
        handle = connection.handle
        metadata = session_metadata(handle)
        probe_uid = (metadata.probe_uid or "").strip()
        probe_id = probe_uid or connection.connection_id
        board = handle.board
        description = str(metadata.probe_description or "").strip()
        if not description:
            description = (
                board.display_name if board is not None else f"Active connection {probe_id}"
            )
        rows.append(
            ActiveConnectionRow(
                probe_id=probe_id,
                probe_uid=probe_uid or None,
                description=description,
                probe_family=str(metadata.probe_family or "unknown"),
            )
        )
    return tuple(rows)


def _validation_inventory(snapshot: InventorySnapshot | None = None) -> ValidationInventory:
    """Legacy inventory shape, now served by the one unified inventory service.

    Accepts an already-taken snapshot so an operation that also needs hook or native
    diagnostics can satisfy "one snapshot per operation" without scanning twice. Callers
    that pass nothing behave exactly as before.
    """

    if snapshot is not None:
        return validation_inventory_from(snapshot)
    return _hardware_inventory.validation_inventory()


def _selection_for_validation_probe(
    connection_id: str,
    probe: ValidationProbe,
    snapshot: InventorySnapshot,
) -> ProbeSelection:
    """Record what a handed-out connection token refers to.

    Prefers the snapshot row, which carries provenance and hook source. Falls back to
    the legacy inventory shape's own fields so a caller supplying only a
    `ValidationInventory` still gets a usable, native-provenance selection.
    """

    matches = [
        item
        for item in snapshot.probes
        if item.probe_id == probe.probe_id and item.provider == probe.probe_family
    ]
    if len(matches) > 1:
        raise SelectionDisappeared(
            connection_id,
            "The probe UID is ambiguous across native observations; disconnect probes "
            "sharing that UID and rerun setup_overview to choose one distinguishable connection.",
        )
    row = matches[0] if matches else None
    if row is not None:
        return ProbeSelection.from_row(connection_id, row)
    return ProbeSelection(
        connection_id=connection_id,
        provider=probe.probe_family,
        unique_id=probe.usb_serial,
        stable_identity=probe.usb_serial,
        provenance=("native",),
        hook_source_sha256=None,
        identity_scope="stable" if probe.usb_serial else "session",
    )


def _validation_target_supported(target: str) -> bool | None:
    normalized = target.casefold()
    if normalized in _built_in_target_names():
        return True
    try:
        return (
            verified_pack_for_target(
                normalized,
                manifest_path=_firm_store.layout.pack_manifest,
                packs_dir=_firm_store.layout.pack_files,
            )
            is not None
        )
    except PackProvisionError:
        # A declaration or stale process-global registration is not authority.
        # Missing, changed, or ambiguous pinned bytes must fail closed.
        return False


class _ValidationConnection:
    __slots__ = (
        "handle",
        "owned",
        "board_id",
        "promoted",
        "assignment",
        "transport_lost",
    )

    def __init__(
        self,
        handle: TargetSessionHandle,
        owned: bool,
        *,
        board_id: str | None = None,
        promoted: bool = False,
        assignment: ManagedConnection | None = None,
    ) -> None:
        self.handle = handle
        self.owned = owned
        self.board_id = board_id
        self.promoted = promoted
        self.assignment = assignment
        self.transport_lost = False


def _replay_profile_device_support(profile) -> DeviceSupportAuthority:
    device_support = getattr(profile, "device_support", None)
    part_number = getattr(profile, "mcu_part_number", None)
    if device_support is None or part_number is None:
        raise PackProvisionError("generic profile has no exact device-support authority")
    if device_support.get("kind") == "resolved_builtin_target":
        return resolve_persisted_builtin_target_support(part_number, device_support)
    return resolve_persisted_pack_support(_profile_repository.store, part_number, device_support)


def _verified_pack_for_profile(profile):
    """Return the exact replayed pack for a generic profile, if one is required."""

    device_support = getattr(profile, "device_support", None)
    if device_support is None:
        return None
    candidate = _replay_profile_device_support(profile)
    if candidate.to_authority_document() != dict(device_support):
        raise PackProvisionError("generic profile no longer matches its exact support binding")
    if isinstance(candidate, BuiltInTargetSupportCandidate):
        return None
    return verified_pack_for_candidate(candidate, _profile_repository.store)


def _validation_connect(profile, probe: ValidationProbe, timeout: float) -> object:
    existing = connection_manager.maybe_connection(profile.board_id)
    if existing is not None:
        if not _connection_matches_probe(existing.connection_id, probe):
            raise TargetConnectionError(
                "The selected validation probe does not match the board's exact active "
                "connection assignment."
            )
        if (
            existing.runtime_session.closed_at is not None
            or (session_metadata(existing.handle).target_override or "").casefold()
            != profile.board.pyocd_target.casefold()
        ):
            raise TargetConnectionError(
                "The active validation session is closed or its backend target differs from "
                "the saved profile target. Disconnect and select the reviewed target."
            )
        return _ValidationConnection(
            existing.handle,
            False,
            board_id=profile.board_id,
            assignment=existing,
        )
    saved_policy = (
        getattr(profile.board, "debug_protocol", None),
        profile.board.debug_connect_mode or "attach",
        profile.board.debug_clock_hz,
    )
    # A successful setup policy is a learned connection fact, not a fallback
    # hint. Replay it exactly rather than first probing a different route.
    attempts = [saved_policy]
    last_error: TargetConnectionError | None = None
    handle: TargetSessionHandle | None = None
    selected_pack = _verified_pack_for_profile(profile)
    for protocol, mode, frequency in attempts:
        try:
            handle = target_control.open_session(
                board=profile.board,
                unique_id=(
                    provider_qualified_probe_uid(probe.probe_family, probe.usb_serial)
                    if probe.usb_serial is not None
                    else probe.probe_id
                ),
                target=profile.board.pyocd_target,
                server_timeouts=_staged_server_timeouts,
                protocol=protocol,
                connect_mode=mode,
                frequency_hz=frequency,
                operation_timeout_seconds=timeout,
                pack_path=(selected_pack.path if selected_pack is not None else None),
                pack_sha256=(selected_pack.spec.sha256 if selected_pack is not None else None),
                pdsc_device=(
                    profile.device_support["pdsc_device"]
                    if selected_pack is not None and profile.device_support is not None
                    else None
                ),
            )
        except TargetConnectionError as exc:
            last_error = exc
            continue
        break
    if handle is None:
        assert last_error is not None
        raise last_error
    assignment = _promote_open_session(
        profile.board_id,
        handle,
        gate_reason="validation connection not yet stamped",
    )
    return _ValidationConnection(
        handle,
        False,
        board_id=profile.board_id,
        promoted=True,
        assignment=assignment,
    )


def _validation_read(connection: object, address: int, width: int, timeout: float) -> int:
    validation = cast(_ValidationConnection, connection)
    try:
        return target_control.read_memory(
            validation.handle,
            address,
            width,
            operation_timeout_seconds=timeout,
        )
    except TargetConnectionError:
        validation.transport_lost = True
        raise


def _close_evicted_validation_connection(
    board_id: str,
    connection: ManagedConnection,
    *,
    gate_reason: str,
) -> None:
    """Release every resource after exact validation-assignment eviction."""

    try:
        gate_manager.clear(board_id, gate_reason)
    finally:
        try:
            _session_store.close_session(connection.runtime_session)
        finally:
            target_control.close_session(connection.handle)


def _validation_close(connection: object) -> None:
    validation = cast(_ValidationConnection, connection)
    if validation.owned:
        target_control.close_session(validation.handle)
        return
    if validation.transport_lost and validation.board_id is not None:
        captured = validation.assignment
        if captured is None or captured.handle is not validation.handle:
            return
        cleared = connection_manager.clear_if_current(validation.board_id, captured)
        if cleared is None:
            return
        _close_evicted_validation_connection(
            validation.board_id,
            cleared,
            gate_reason="validation transport lost",
        )
        return
    if validation.promoted and validation.board_id is not None:
        # Keep only a connection whose successful validation stamped this exact
        # assignment.  A failed bootstrap validation releases the probe and
        # session immediately so repair can retry without host intervention.
        assigned = connection_manager.maybe_connection(validation.board_id)
        stamp = gate_manager.snapshot(validation.board_id)
        mismatch = None
        if assigned is not None:
            probe_identity = session_metadata(assigned.handle).probe_uid or assigned.connection_id
            mismatch = gate_manager.current_mismatch(
                validation.board_id,
                assigned.connection_id,
                probe_identity,
            )
        if (
            assigned is validation.assignment
            and assigned is not None
            and assigned.handle is validation.handle
            and (stamp is None or stamp.connection_id != assigned.connection_id)
            and mismatch is None
        ):
            cleared = connection_manager.clear_if_current(validation.board_id, assigned)
            if cleared is not None:
                _close_evicted_validation_connection(
                    validation.board_id,
                    cleared,
                    gate_reason="validation connection was not stamped",
                )


def _validation_capture(
    serial: ValidationSerial,
    baudrate: int,
    duration: float,
    max_bytes: int,
) -> str:
    return capture_uart_output(
        serial.port_path,
        baudrate,
        duration,
        None,
        reopen_attempts=0,
        max_bytes=max_bytes,
    ).text


_firm_store = FirmStore(_project_root)
_profile_repository = ProfileRepository(_firm_store)
_attachment_cache = AttachmentCache(_firm_store)
_report_writer = ReportWriter(_firm_store)
_safety_repository = SafetyMapRepository(_firm_store)
_safety_builder = SafetyMapBuilder(_safety_repository)

# Hook configuration is not authority, so it lives beside the stores rather than on
# ServerRun, whose clear_authority() would wipe it. Empty until a refresh loads a
# manifest, which is what keeps the no-manifest path identical to before.
_hook_snapshot_store = HookSnapshotStore()


def _discovery_hook_root() -> Path:
    """The one directory the server designates for project hooks."""

    return _firm_store.layout.discovery_hooks


def _load_discovery_hook_snapshot() -> DiscoveryHookSnapshot:
    """Read the manifests fresh. Only `refresh_discovery_hooks` calls this."""

    return load_hook_snapshot(_discovery_hook_root())


def _remote_probes_registry_path() -> Path:
    """The one file the server designates for registered remote-probe endpoints."""

    return _firm_store.layout.remote_probes


# The single inventory service. Every discovery call site funnels here, so the hook
# gating decision in `snapshot()` cannot be bypassed by adding a new caller.
_hardware_inventory = HardwareInventoryService(
    native_probes=lambda: list_connected_probes_detailed(_run_cmd),
    native_uarts=list_serial_ports,
    active_connections=_active_connection_rows,
    hook_snapshot=_hook_snapshot_store.current,
    vendor_uarts=lambda: vendor_uart_rows(_run_cmd),
    remote_probes=lambda: load_remote_probes(_remote_probes_registry_path()),
)

# Run-scoped, memory-only. A retry ticket is not authority, so it is not on ServerRun.
_discovery_retry_store = DiscoveryRetryStore(server_run.run_id)
_probe_selection_store = ProbeSelectionStore()
_session_uart_selections = SessionUartSelectionStore()

# Point the operation timeout budget at the live hook snapshot store. A provider
# callable, not an import: operations.py is imported by registry.py which is imported
# here, so any reverse import would be a cycle. Counts are zero until a refresh loads a
# manifest, which is what makes the resolver safe to call during startup.
set_eligible_hook_count_provider(_hook_snapshot_store.eligible_counts)


def _on_discovery_hooks_refreshed(snapshot: DiscoveryHookSnapshot) -> None:
    """React to a refresh that replaced the admitted hook set.

    Selections recorded against the previous hook set are dropped rather than re-derived:
    a refresh can change which hook found a device, or remove the hook entirely, and
    silently keeping a selection would let a stale row survive its source.
    """

    del snapshot
    _probe_selection_store.clear()
    _session_uart_selections.clear()


def _safety_continuation(prefix: str) -> str:
    return f"{prefix}-{secrets.token_hex(8)}"


def _derive_reviewed_safety_map(board_id: str, *, profile: BoardProfile | None = None):
    """Reproduce one complete candidate from profile plus packaged reviewed evidence."""

    profile = profile or _profile_repository.load(board_id)
    profile_document = profile.to_document()
    datasheet_digest = profile_document.get("datasheet_sha256")
    if not isinstance(datasheet_digest, str) or not datasheet_digest.strip():
        raise SafetyMapError("the profile has no reviewed datasheet SHA-256 anchor")
    try:
        catalog = resolve_reviewed_support(
            profile.mcu_part_number or "",
            datasheet_digest,
        )
    except BoardCatalogError as exc:
        raise SafetyMapError(
            "the profile lacks one unambiguous reviewed MCU/datasheet authority"
        ) from exc
    bundle = load_pinned_reviewed_evidence(catalog, datasheet_digest)
    erase = bundle.reconciliation.erase_geometry
    if erase is None:
        raise SafetyMapError("reviewed evidence has no reconciled erase geometry")
    device_support, reviewed_official = reviewed_map_source_documents(catalog, bundle)
    contributions = tuple(
        RegionContribution(
            region.to_safety_region(),
            (
                RegionSource.REVIEWED_DEVICE_SUPPORT,
                RegionSource.REVIEWED_OFFICIAL_EVIDENCE,
                RegionSource.GEOMETRY,
            ),
        )
        for region in bundle.reconciliation.regions
    )
    return _safety_builder.derive(
        SafetyMapBuildRequest(
            board_id,
            MapIdentity(
                profile.mcu_part_number or "",
                profile.board.pyocd_target,
                catalog.board_type,
            ),
            profile_document,
            device_support,
            reviewed_official,
            MapGeometry(
                AddressRange(catalog.flash_start, catalog.flash_end),
                AddressRange(catalog.ram_start, catalog.ram_end),
                erase_origin=erase.erase_origin,
                erase_size=erase.erase_size,
            ),
            MapPartitions(catalog.application_partition, catalog.bootloader_partition),
            contributions,
        )
    )


def _derive_generic_safety_map(
    board_id: str,
    *,
    profile: BoardProfile | None = None,
    prior: GenericSafetyMapDocument | None = None,
) -> GenericSafetyMapDocument:
    """Build a read/debug-only schema-v3 map from a replayed pack binding."""

    profile = profile or _profile_repository.load(board_id)
    if profile.mcu_part_number is None or profile.device_support is None:
        raise SafetyMapError("profile lacks a resolved generic device-support source")
    candidate = _replay_profile_device_support(profile)
    if profile.device_support != candidate.to_authority_document():
        raise SafetyMapError("profile generic device-support source no longer matches the registry")
    if profile.board.pyocd_target.casefold() != candidate.pyocd_target.casefold():
        raise SafetyMapError("profile target no longer matches the generic device-support source")
    geometry = resolve_device_support_geometry(candidate, _profile_repository.store)
    cpu_system_regions = geometry.cpu_system_regions
    if not cpu_system_regions:
        try:
            replay_live_cpuid_compatibility_proof(
                address=profile.board.silicon_id_addr,
                expected=profile.board.silicon_id_expected,
                mask=profile.board.silicon_id_mask,
                width_bits=profile.board.silicon_id_width_bits,
                label=profile.board.silicon_id_label,
            )
        except PackProvisionError:
            pass
        else:
            cpu_system_regions = (
                PackAddressRegion("Arm Cortex-M system control space", 0xE0000000, 0xE0100000),
            )
    profile_document = profile.to_document()
    datasheet_digest = profile_document.get("datasheet_sha256")
    if not isinstance(datasheet_digest, str) or not datasheet_digest:
        raise SafetyMapError("profile has no server-computed local datasheet digest")
    datasheet_ref = profile_document.get("datasheet_ref")
    if not isinstance(datasheet_ref, str) or not datasheet_ref:
        raise SafetyMapError("generic profile has no captured datasheet evidence reference")
    try:
        datasheet_evidence = replay_datasheet_evidence(
            _profile_repository.store, datasheet_ref, datasheet_digest
        )
    except ValueError as exc:
        raise SafetyMapError(f"generic datasheet evidence is not current: {exc}") from exc
    flash_regions = geometry.flash_regions or (
        PackAddressRegion("application flash", geometry.flash_start, geometry.flash_end, "rx"),
    )
    ram_regions = geometry.ram_regions or (
        PackAddressRegion("default RAM", geometry.ram_start, geometry.ram_end, "rwx"),
    )
    map_geometry = GenericMapGeometry(
        tuple(AddressRange(item.start, item.end) for item in flash_regions),
        tuple(AddressRange(item.start, item.end) for item in ram_regions),
        erase_sectors=tuple(
            EraseSector(AddressRange(start, end), "internal")
            for start, end in geometry.erase_sectors
        )
        if geometry.driver_proof_digest is not None
        else (),
        erase_available=bool(geometry.erase_sectors and geometry.driver_proof_digest),
    )
    source = candidate.to_authority_document()
    provenance = (
        Provenance(
            SourceAuthority.DEVICE_SUPPORT,
            (
                f"builtin-target:{candidate.geometry_sha256}"
                if isinstance(candidate, BuiltInTargetSupportCandidate)
                else f"pack:{candidate.pack_sha256}"
            ),
            (
                f"installed built-in target {candidate.pyocd_target}"
                if isinstance(candidate, BuiltInTargetSupportCandidate)
                else f"verified PDSC leaf {candidate.pdsc_device}"
            ),
        ),
    )
    deployment_policy: Mapping[str, object] = {"kind": "none"}
    partitions = MapPartitions(None)
    deployment_regions: tuple[SafetyRegion, ...] = ()
    if prior is None:
        map_path = _safety_repository.path(board_id)
        try:
            loaded = _safety_repository.load_current(board_id)
        except SafetyMapError as exc:
            if map_path.is_file():
                raise SafetyMapError(
                    "existing generic map is unreadable; refusing to discard possible one-way "
                    "deployment ownership"
                ) from exc
            loaded = None
        prior = loaded if isinstance(loaded, GenericSafetyMapDocument) else None
        # Bootloader ownership can only be inherited from the committed
        # generation. A compatibility projection is never admission authority.
        state = _capability_policies.resolve(board_id)
        committed = (
            GenericSafetyMapDocument.from_document(state.map_snapshot)
            if state.tier is Tier.SETUP_FULL
            and isinstance(state.map_snapshot, Mapping)
            and state.map_snapshot.get("schema_version") == 3
            else None
        )
        if committed is not None:
            prior = committed
        elif prior is not None and prior.bootloader_policy is not None:
            raise SafetyMapError("mutable map projection cannot establish bootloader ownership")
    bootloader_policy = prior.bootloader_policy if prior is not None else None
    if bootloader_policy is not None:
        if (
            prior is None
            or prior.identity.support_id != candidate.support_id
            or geometry.driver_proof_digest != bootloader_policy["driver_proof_digest"]
        ):
            raise SafetyMapError("existing bootloader ownership no longer matches verified support")
        partitions = MapPartitions(None, prior.partitions.bootloader)
        deployment_regions = tuple(
            item for item in prior.regions if item.kind is RegionKind.BOOTLOADER_FLASH
        )
    if (
        isinstance(prior, GenericSafetyMapDocument)
        and prior.deployment_policy.get("kind") == "artifact_application_allocation"
    ):
        if prior.identity.support_id != candidate.support_id:
            raise SafetyMapError(
                "existing generic deployment ownership is bound to different device support"
            )
        if (
            geometry.driver_proof_digest is None
            or prior.deployment_policy.get("driver_proof_digest") != geometry.driver_proof_digest
        ):
            raise SafetyMapError(
                "existing generic deployment ownership no longer matches the bounded flash driver"
            )
        # Construction revalidates allocation digests and exact-sector containment
        # against the newly derived geometry; refresh may preserve but never widen it.
        deployment_policy = dict(prior.deployment_policy)
        partitions = prior.partitions
        assert partitions.application is not None
        deployment_regions = (
            *deployment_regions,
            SafetyRegion(
                "artifact-defined application allocation",
                RegionKind.APPLICATION_FLASH,
                partitions.application,
                (
                    Provenance(
                        SourceAuthority.DERIVED,
                        str(deployment_policy["allocation_digest"]),
                        "server-derived artifact erase-sector allocation",
                    ),
                ),
            ),
        )
    regions = (
        *(
            SafetyRegion(
                f"pack flash: {item.name}",
                RegionKind.PHYSICAL_FLASH,
                AddressRange(item.start, item.end),
                provenance,
            )
            for item in flash_regions
        ),
        *(
            SafetyRegion(
                f"pack RAM: {item.name}",
                RegionKind.PHYSICAL_RAM,
                AddressRange(item.start, item.end),
                provenance,
            )
            for item in ram_regions
        ),
        *(
            SafetyRegion(
                f"writable pack RAM: {item.name}",
                RegionKind.RAM,
                AddressRange(item.start, item.end),
                provenance,
            )
            for item in ram_regions
        ),
        *(
            SafetyRegion(
                f"pack ROM: {item.name}",
                RegionKind.ROM,
                AddressRange(item.start, item.end),
                provenance,
                executable=True,
            )
            for item in geometry.rom_regions
        ),
        *(
            SafetyRegion(
                f"pack SVD peripheral: {item.name}",
                (
                    RegionKind.PROHIBITED
                    if item.prohibited
                    else RegionKind.PERIPHERAL
                    if item.readable and item.writable
                    else RegionKind.PERIPHERAL_READ_ONLY
                    if item.readable
                    else RegionKind.PERIPHERAL_WRITE_ONLY
                ),
                AddressRange(item.start, item.end),
                provenance,
            )
            for item in geometry.peripheral_regions
            if item.readable or item.writable or item.prohibited
        ),
        *(
            SafetyRegion(
                f"pack SVD write-only access: {item.name}",
                RegionKind.PERIPHERAL_WRITE_ONLY,
                AddressRange(item.start, item.end),
                provenance,
            )
            for item in geometry.peripheral_regions
            if item.prohibited and item.writable and not item.readable
        ),
        *(
            SafetyRegion(
                item.name,
                RegionKind.CPU_SYSTEM,
                AddressRange(item.start, item.end),
                provenance,
            )
            for item in cpu_system_regions
        ),
        *deployment_regions,
    )
    return GenericSafetyMapDocument(
        board_id,
        GenericMapIdentity(
            profile.mcu_part_number,
            candidate.pyocd_target,
            candidate.support_id,
            candidate.to_authority_document()["kind"],
        ),
        source,
        GenericSourceDigests.build(
            profile=profile_document,
            device_support=source,
            datasheet_evidence=datasheet_evidence.source_document(),
            deployment_policy=deployment_policy,
        ),
        map_geometry,
        partitions,
        deployment_policy,
        regions,
        bootloader_policy,
    )


def _generic_bootloader_geometry(document: GenericSafetyMapDocument) -> dict[str, Any]:
    source = document.authority_source
    candidate = (
        resolve_persisted_builtin_target_support(document.identity.mcu_part_number, source)
        if document.identity.authority_kind == "resolved_builtin_target"
        else resolve_persisted_pack_support(
            _profile_repository.store, document.identity.mcu_part_number, source
        )
    )
    geometry = resolve_device_support_geometry(candidate, _profile_repository.store)
    if (
        geometry.driver_proof_digest is None
        or not geometry.erase_sectors
        or geometry.erase_sectors
        != tuple(
            (item.address_range.start, item.address_range.end)
            for item in document.geometry.erase_sectors
        )
    ):
        raise SafetyMapError(
            "bootloader authority requires unchanged verified bounded flash geometry"
        )
    return {
        "driver_proof_digest": geometry.driver_proof_digest,
        "flash_size": sum(end - start for start, end in geometry.erase_sectors),
        "memory_ranges": [
            (item.start, item.end)
            for item in (*document.geometry.physical_flash, *document.geometry.physical_ram)
        ],
    }


def _replay_bootloader_authority(
    document: GenericSafetyMapDocument,
    *,
    reader=None,
    probe_identity: str | None = None,
) -> None:
    policy = document.bootloader_policy
    if policy is None:
        return
    try:
        geometry = _generic_bootloader_geometry(document)
        if policy["driver_proof_digest"] != geometry.pop("driver_proof_digest"):
            raise SafetyMapError("bootloader flash driver changed since admission")
        replay_factory_identity(
            _profile_repository.store,
            policy["factory_identity"],
            reader=reader,
            probe_identity=probe_identity,
            **geometry,
        )
    except (SafetyMapError, PackProvisionError, TargetControlError, ValueError, OSError) as exc:
        gate_manager.clear(document.board_id, "captured bootloader factory proof no longer replays")
        raise SafetyMapError(f"bootloader factory proof unavailable: {exc}") from exc


def _require_map_authority(document) -> None:
    """Replay one map's exact reviewed or active-project device authority."""

    if isinstance(document, GenericSafetyMapDocument):

        def replay_generic(part: str) -> DeviceSupportAuthority:
            if document.authority_source.get("kind") == "resolved_builtin_target":
                return resolve_persisted_builtin_target_support(part, document.authority_source)
            return resolve_persisted_pack_support(
                _profile_repository.store, part, document.authority_source
            )

        require_reconciled_authority(
            document,
            generic_support_resolver=replay_generic,
        )
        _replay_bootloader_authority(document)
    else:
        require_reconciled_authority(document)


def _require_current_reviewed_map(document) -> None:
    """Validate a mutable setup candidate without making it active authority.

    Setup staging still needs the baseline map validator. Protected connection,
    containment, validation, and refresh paths instead consume the immutable
    pointer snapshot and call ``_require_map_authority`` directly.
    """

    _require_map_authority(document)


def _derive_safety_map(
    board_id: str,
    *,
    profile: BoardProfile | None = None,
    prior: GenericSafetyMapDocument | None = None,
):
    """Re-derive from explicit authority, or legacy staging when requested."""

    profile = profile or _profile_repository.load(board_id)
    return (
        _derive_generic_safety_map(board_id, profile=profile, prior=prior)
        if profile.device_support is not None
        else _derive_reviewed_safety_map(board_id, profile=profile)
    )


_safety_policy = SafetyPolicy(
    _safety_repository,
    # A committed generation owns the profile/map pair for every protected
    # operation. Replaying its authority is still mandatory, but a mutable
    # compatibility profile must not redefine it before a refresh commits.
    authority_verifier=_require_map_authority,
)


def _restamp_after_refresh(board_id: str, map_digest: str, identity_changed: bool) -> None:
    # Compatibility profile files are projections, never active protected
    # authority. Pointer publication owns the transition; this hook only
    # maintains the volatile identity stamp for an already-live session.
    if identity_changed:
        gate_manager.clear(board_id, "stable map identity changed during safety refresh")
        return
    connection = connection_manager.maybe_connection(board_id)
    if connection is not None:
        gate_manager.refresh_map_stamp(board_id, connection.connection_id, map_digest)


def _has_current_live_identity(board_id: str) -> bool:
    connection = connection_manager.maybe_connection(board_id)
    identity = gate_manager.live_identity(board_id)
    return bool(
        connection is not None
        and identity is not None
        and identity.connection_id == connection.connection_id
    )


_safety_refresher = SafetyRefresher(
    _firm_store,
    derive=_derive_safety_map,
    has_live_identity=_has_current_live_identity,
    on_commit=_restamp_after_refresh,
)


def _policy_recovery_route(board_id: str) -> Mapping[str, object] | None:
    if _capability_policies.resolve(board_id).hardware_allowed:
        return None
    return _capability_policies.recovery_requirements(board_id)


def _run_board_policy_restore(
    board_id: str, generation_backup_path: str | None
) -> Mapping[str, object]:
    """Host-only exact restoration; never replay a live stamp from before corruption."""

    with connection_manager.lock_for(board_id):
        recovery = _capability_policies.recovery_requirements(board_id)
        blocked: dict[str, object] = {
            "status": "policy_restore_blocked",
            "board_id": board_id,
            "agent_prompt": recovery["prerequisite"],
            "recovery": recovery,
            "validation_required": True,
            "ready_for_code": False,
        }
        if generation_backup_path is None:
            return blocked
        reason = "committed-policy restoration requires fresh validation"
        gate_manager.clear(board_id, reason)
        plan_engine.invalidate_board(board_id, reason)
        _unlock_coordinator.invalidate_board(board_id)
        _setup_workflow.revoke(board_id)
        setup_tool_loader.clear_allowance(board_id)
        _clear_setup_continuation(board_id)
        try:
            restored = _capability_policies.restore_committed_generation(
                board_id, generation_backup_path
            )
        except (CapabilityPolicyError, OSError, ValueError) as exc:
            return blocked | {"reason": str(exc)}
        try:
            # Overview must be able to load the restored profile before it can
            # issue fresh validation. Replay only the trusted snapshot, never
            # incorporate possibly altered compatibility identity or ownership.
            if restored.profile_snapshot is not None:
                paths = [
                    _firm_store.layout.board_profile(board_id, suffix=suffix)
                    for suffix in (".yaml", ".yml", ".json")
                    if _firm_store.layout.board_profile(board_id, suffix=suffix).exists()
                ]
                if len(paths) > 1:
                    raise CapabilityPolicyError(
                        "Multiple compatibility profiles exist for this board. The operator must "
                        "resolve the duplicate files, then repeat this exact backup restoration."
                    )
                profile_path = paths[0] if paths else _firm_store.layout.board_profile(board_id)
                _firm_store.atomic_write_json(profile_path, restored.profile_snapshot)
            if restored.tier is Tier.SETUP_FULL and restored.map_snapshot is not None:
                _firm_store.atomic_write_json(
                    _safety_repository.path(board_id), restored.map_snapshot
                )
        except (CapabilityPolicyError, FirmStoreError, OSError, ValueError) as exc:
            return blocked | {
                "generation_restored": True,
                "reason": str(exc),
                "agent_prompt": (
                    f"Exact committed authority is restored, but compatibility replay is incomplete: {exc}. "
                    "Resolve this filesystem prerequisite, then repeat board_policy_restore with "
                    "the same exact backup before overview/validation. Hardware readiness remains closed."
                ),
                "retry_call": {
                    "tool": "board_policy_restore",
                    "arguments": {
                        "board_id": board_id,
                        "generation_backup_path": generation_backup_path,
                    },
                },
            }
        return {
            "status": "policy_restore_completed",
            "board_id": board_id,
            "tier": restored.tier.value if restored.tier is not None else None,
            "policy_digest": restored.policy_digest,
            "generation_id": restored.generation_id,
            "validation_required": True,
            "ready_for_code": False,
            "agent_prompt": (
                "Restored the exact committed generation without changing its pointer or ownership. "
                "Replayed its trusted compatibility projections. "
                "Use setup_overview and fresh board_validate before protected access."
            ),
            "next_call": {"tool": "setup_overview", "arguments": {}},
        }


def _admit_user_bootloader(
    board_id: str,
    document: GenericSafetyMapDocument,
    value: object,
) -> GenericSafetyMapDocument:
    request = normalize_bootloader_request(value)
    connection = connection_manager.connection_for(board_id)
    assignment = assignment_store.connection_for(board_id)
    if assignment is None:
        raise ValueError("bootloader admission requires the current setup_overview assignment")
    assignment_store.require(assignment, board_id)
    gate_manager.require_write(board_id, connection.connection_id, document.canonical_digest)
    if _current_target(board_id).casefold() != document.identity.pyocd_target.casefold():
        raise ValueError(
            "bootloader admission target does not match the committed supported target"
        )
    bounds = AddressRange(request["start"], request["end"])
    sectors = tuple(
        item.address_range
        for item in document.geometry.erase_sectors
        if item.address_range.overlaps(bounds)
    )
    if (
        not sectors
        or not document.geometry.contains_flash(bounds)
        or sectors[0].start != bounds.start
        or sectors[-1].end != bounds.end
        or any(left.end != right.start for left, right in zip(sectors, sectors[1:]))
        or len(sectors) == len(document.geometry.erase_sectors)
    ):
        raise ValueError(
            "bootloader bounds must be a proper subset of contiguous exact flash erase sectors"
        )
    MapPartitions(document.partitions.application, bounds)
    if document.bootloader_policy is not None and document.partitions.bootloader != bounds:
        raise ValueError("existing bootloader ownership cannot be replaced or resized")
    geometry = _generic_bootloader_geometry(document)
    driver = geometry.pop("driver_proof_digest")
    metadata = session_metadata(connection.handle)
    if document.bootloader_policy is not None:
        # A failed repeat must not retain an exact stamp after observing a
        # different unit. Even a successful repeat requires fresh validation.
        gate_manager.clear(board_id, "rechecking captured bootloader factory identity")
    factory = capture_factory_identity(
        _profile_repository.store,
        request,
        probe_identity=metadata.probe_uid or connection.connection_id,
        reader=lambda address, width: target_control.read_memory(connection.handle, address, width),
        **geometry,
    )
    if document.bootloader_policy is not None:
        if factory != document.bootloader_policy["factory_identity"]:
            raise ValueError("existing bootloader evidence/unit cannot be replaced")
        return document
    policy = build_user_bootloader_allocation(
        sectors,
        driver_proof_digest=driver,
        support_id=document.identity.support_id,
        creation_map_digest=document.canonical_digest,
        factory_identity=factory,
    )
    return generic_map_with_bootloader(document, policy)


def _run_board_safety_refresh(
    board_id: str,
    user_bootloader: Mapping[str, object] | None = None,
) -> Mapping[str, object]:
    with connection_manager.lock_for(board_id):
        return _refresh_safety_map_locked(board_id, user_bootloader)


def _refresh_safety_map_locked(
    board_id: str,
    user_bootloader: Mapping[str, object] | None,
) -> Mapping[str, object]:
    """Replay stable authority and optionally admit documented bounded bootloader ownership."""

    tier_state = _tier_router.state_for(board_id)
    if user_bootloader is not None and tier_state.tier is not Tier.SETUP_FULL:
        return _safety_refresher.blocked(
            SafetyRefreshRequest(board_id, _safety_continuation("safety-refresh")),
            "user bootloader admission requires ordinary generic FULL setup and live validation",
        ).to_payload()
    if tier_state.tier is Tier.SETUP_LITE:
        # Lite has no derived full map to rebuild.  Its operator-confirmed
        # geometry and provenance are the active immutable generation; replay
        # them verbatim so a maintenance call cannot silently replace partial
        # facts with mutable legacy artifacts or an extractor guess.
        return {
            "schema_version": 1,
            "status": "safety_refresh_replayed",
            "board_id": board_id,
            "tier": Tier.SETUP_LITE.value,
            "policy_digest": tier_state.policy_digest,
            "map_snapshot": dict(tier_state.map_snapshot or {}),
            "evidence": dict(tier_state.evidence or {}),
            "message": "Replayed the active setup-lite confirmation without changing it.",
        }
    if tier_state.tier is not Tier.SETUP_FULL:
        return _safety_refresher.blocked(
            SafetyRefreshRequest(board_id, _safety_continuation("safety-refresh")),
            "the board has no active setup-full immutable policy",
        ).to_payload()
    request = SafetyRefreshRequest(board_id, _safety_continuation("safety-refresh"))
    try:
        profile = _active_policy_profile(board_id, state=tier_state)
        # An older generator is invalid protected authority, but its immutable
        # snapshot must remain readable so this maintenance remedy can rederive
        # current authority from the committed profile and reviewed evidence.
        previous = _full_document_snapshot(board_id, state=tier_state)
        candidate = _derive_safety_map(
            board_id,
            profile=profile,
            prior=previous if isinstance(previous, GenericSafetyMapDocument) else None,
        )
        if user_bootloader is not None:
            if not isinstance(candidate, GenericSafetyMapDocument):
                raise ValueError("user bootloader admission requires a generic FULL map")
            candidate = _admit_user_bootloader(board_id, candidate, user_bootloader)
        if candidate.board_id != board_id:
            raise SafetyMapError("derived memory map belongs to a different board")
        # Derivation stays outside the disk lock. Conditional publication and
        # its compatibility projection/stamp share one short transaction, so
        # stale work cannot resurrect a completed downgrade or restamp it.
        with _capability_policies.lock_for(board_id):
            _capability_policies.commit(
                board_id,
                Tier.SETUP_FULL,
                profile_snapshot=profile.to_document(),
                map_snapshot=candidate.to_document(),
                evidence=tier_state.evidence,
                expected_state=tier_state,
            )
            _safety_repository.commit(board_id, candidate)
            identity_changed = previous.identity != candidate.identity or (
                isinstance(previous, GenericSafetyMapDocument)
                and isinstance(candidate, GenericSafetyMapDocument)
                and previous.bootloader_policy != candidate.bootloader_policy
            )
            _restamp_after_refresh(board_id, candidate.canonical_digest, identity_changed)
    except (
        CapabilityPolicyError,
        ProfileError,
        SafetyMapError,
        SafetyPolicyError,
        GateRefusal,
        TargetControlError,
        PackProvisionError,
        SetupWorkflowError,
        ValueError,
        OSError,
    ) as exc:
        return _safety_refresher.blocked(request, str(exc)).to_payload()
    connection = connection_manager.maybe_connection(board_id)
    stamp = gate_manager.snapshot(board_id)
    live = bool(
        connection is not None
        and not identity_changed
        and stamp is not None
        and stamp.connection_id == connection.connection_id
        and stamp.map_digest == candidate.canonical_digest
    )
    return {
        "status": "safety_refresh_completed",
        "agent_prompt": (
            "Safety refresh replayed the active immutable profile and reviewed evidence. "
            + (
                "The current live identity proof remains bound to the refreshed map."
                if live
                else "Run board_validate before protected planning."
            )
        ),
        "choices": [],
        "observed": {
            "board_id": board_id,
            "changed_groups": [] if previous == candidate else ["immutable_evidence_replayed"],
            "map_digest": candidate.canonical_digest,
            "drift_classification": "fresh" if previous == candidate else "reviewed_source_change",
            "validation_required": not live,
            "next_action": "continue_current_workflow" if live else "board_validate",
        },
        "constraints": [
            "Refresh replays only the active immutable generation and reviewed evidence.",
            "Mutable setup staging files do not authorize protected operations.",
        ],
        "rejected_candidates": [],
        "accepted_response": None,
        "validation_plan": [] if live else ["board_validate"],
    }


_REQUIRED_BASE_SAFETY_KINDS = frozenset(
    {
        RegionKind.PROHIBITED,
        RegionKind.PERIPHERAL,
        RegionKind.CPU_SYSTEM,
        RegionKind.PHYSICAL_FLASH,
        RegionKind.PHYSICAL_RAM,
        RegionKind.RAM,
    }
)


def _missing_base_safety_kinds(
    regions: tuple[SafetyRegion, ...], *, generic: bool = False
) -> tuple[str, ...]:
    present = {item.kind for item in regions}
    required = (
        {RegionKind.PHYSICAL_FLASH, RegionKind.PHYSICAL_RAM, RegionKind.RAM}
        if generic
        else _REQUIRED_BASE_SAFETY_KINDS
    )
    return tuple(sorted(kind.value for kind in required - present))


def _validation_safety_snapshot(
    profile: BoardProfile,
    document: SafetyMapDocument | GenericSafetyMapDocument,
) -> SafetyMapSnapshot:
    """Validate one profile/map pair without consulting mutable compatibility paths."""

    _require_map_authority(document)
    missing_kinds = _missing_base_safety_kinds(
        document.regions, generic=isinstance(document, GenericSafetyMapDocument)
    )
    if missing_kinds:
        return SafetyMapSnapshot(
            True,
            False,
            reason=(
                "The safety map lacks required base classifications "
                f"{', '.join(missing_kinds)}. Run board_safety_refresh."
            ),
        )
    if (
        document.identity.mcu_part_number != profile.mcu_part_number
        or document.identity.pyocd_target != profile.board.pyocd_target
    ):
        return SafetyMapSnapshot(
            True,
            False,
            document.canonical_digest,
            "The safety-map identity does not match the profile. Run board_safety_refresh.",
        )
    return SafetyMapSnapshot(
        True,
        True,
        document.canonical_digest,
        "Profile and current safety map agree.",
    )


def _load_validation_safety_map(profile: BoardProfile) -> SafetyMapSnapshot:
    try:
        # Compatibility artifacts can be staged for a future setup. Ordinary
        # validation must use only the active generation which the current
        # pointer chose. Setup-full supplies its exact candidate explicitly.
        active_profile = _active_policy_profile(profile.board_id)
        document = _active_full_document(profile.board_id)
        return _validation_safety_snapshot(active_profile, document)
    except (SafetyMapError, SafetyPolicyError, ProfileError, ValueError) as exc:
        return SafetyMapSnapshot(
            False,
            False,
            reason=f"Safety map is missing or inconsistent; run board_safety_refresh: {exc}",
        )


def _known_provider_for_board(
    board_id: str, *, candidate_profile: BoardProfile | None = None
) -> str | None:
    """Best-available provider for a board, for rebuilding a provisional connection_id.

    M3 (FIX 8 addendum): `_stamp_validation_session` and `_record_validation_mismatch`
    used to mint `f"probe:{probe_uid}"` directly -- a third and fourth construction
    site step 0b's "one canonical mint" criterion never actually reached, and two of
    them were not even casefolded. Both feed `assignment_store.run_if_current`, which
    does exact string-key comparison (not the fuzzy `_same_setup_connection`), so the
    provisional key rebuilt here must reproduce `_setup_overview`'s stored canonical
    key byte-for-byte or the match silently (and correctly) reports the assignment as
    changed. Prefers the live connection's own session metadata (freshest, and always
    correct when present); falls back to the board's configured profile probe_family
    when the connection has already gone (a rare race between a live validation read
    and the stamp/mismatch bookkeeping that follows it). Returns `None` only when
    neither source is available, in which case the caller must not guess.
    """

    connection = connection_manager.maybe_connection(board_id)
    if connection is not None:
        provider = str(session_metadata(connection.handle).probe_family or "").strip()
        if provider:
            return provider
    if candidate_profile is not None:
        profile = candidate_profile
    else:
        try:
            profile = _active_policy_profile(board_id)
        except ProfileError:
            return None
    provider = str(getattr(profile.board, "probe_family", "") or "").strip()
    return provider or None


def _provisional_setup_connection_id(
    board_id: str,
    probe_id: str,
    probe_uid: str | None,
    *,
    candidate_profile: BoardProfile | None = None,
) -> str:
    """Rebuild the exact connection_id `_setup_overview` would have minted for this probe.

    Used only to re-verify a `run_if_current` assignment match, so it must reproduce
    the stored key byte-for-byte or the check safely (and correctly) reports the
    assignment as changed. A UID-less live session's `probe_id` already IS its exact
    connection_id (a `session:...` token), so it passes through unchanged rather than
    being provider-qualified -- session tokens are never provider-qualified.
    """

    if probe_uid is None:
        return probe_id
    provider = _known_provider_for_board(board_id, candidate_profile=candidate_profile)
    if provider is None:
        # Neither a live connection nor the board's profile can name a provider (a
        # race this rare -- the connection vanished between the live read and this
        # call, and the profile is unreadable too). Fall back to the legacy,
        # provider-less form: since C12/D11 it carries a structurally distinct prefix
        # (`LEGACY_PROBE_CONNECTION_PREFIX`, never `PROBE_CONNECTION_PREFIX`), so it
        # cannot match a canonical stored key even in principle, and
        # `run_if_current` safely reports "assignment changed" rather than guessing a
        # provider that might be wrong.
        return f"{LEGACY_PROBE_CONNECTION_PREFIX}{probe_uid.strip().casefold()}"
    return probe_connection_id(provider, probe_uid)


def _stamp_validation_session(
    board_id: str,
    validation_run: str,
    probe_id: str,
    probe_uid: str | None,
    observed_mcu: str,
    map_digest: str,
    candidate_profile: BoardProfile | None = None,
) -> bool:
    connection = connection_manager.maybe_connection(board_id)
    stable_probe = (probe_uid or probe_id).strip()
    if connection is None:
        return False
    connected_probe_uid = session_metadata(connection.handle).probe_uid
    if connected_probe_uid and connected_probe_uid.casefold() != stable_probe.casefold():
        return False
    if connected_probe_uid is None and connection.connection_id != stable_probe:
        return False
    provisional_connection_id = _provisional_setup_connection_id(
        board_id,
        probe_id,
        probe_uid,
        candidate_profile=candidate_profile,
    )
    try:
        profile = candidate_profile or _active_policy_profile(board_id)
        capability = "exact"
        if profile.device_support is not None and profile.mcu_part_number is not None:
            proof = _replay_profile_device_support(profile).identity_proof
            if proof is None:
                proof = replay_live_cpuid_compatibility_proof(
                    address=profile.board.silicon_id_addr,
                    expected=profile.board.silicon_id_expected,
                    mask=profile.board.silicon_id_mask,
                    width_bits=profile.board.silicon_id_width_bits,
                    label=profile.board.silicon_id_label,
                )
            capability = proof.capability
            committed = _capability_policies.resolve(board_id)
            document = (
                _active_full_document(board_id) if committed.tier is Tier.SETUP_FULL else None
            )
            if (
                isinstance(document, GenericSafetyMapDocument)
                and document.bootloader_policy is not None
            ):
                try:
                    _replay_bootloader_authority(
                        document,
                        probe_identity=stable_probe,
                        reader=lambda address, width: target_control.read_memory(
                            connection.handle, address, width
                        ),
                    )
                except SafetyMapError as exc:
                    raise ValidationBackendError(
                        "validation_blocked",
                        "validation/factory-proof-unavailable",
                        f"{exc}. Select the originally identified supported unit and restore its "
                        "exact captured source evidence, then run fresh board_validate.",
                    ) from exc
                capability = "exact"
    except (
        ProfileError,
        PackProvisionError,
        SafetyMapError,
        SafetyPolicyError,
        TargetControlError,
        ValueError,
        OSError,
    ):
        return False
    try:
        assignment_store.run_if_current(
            provisional_connection_id,
            board_id,
            lambda: run_if_not_cancelled(
                lambda: gate_manager.stamp_validation(
                    board_id=board_id,
                    connection_id=connection.connection_id,
                    probe_identity=stable_probe,
                    observed_mcu=observed_mcu,
                    identity_capability=capability,
                    validation_run=validation_run,
                    map_digest=map_digest,
                )
            ),
        )
    except SetupWorkflowError:
        return False
    return True


def _record_validation_mismatch(
    board_id: str,
    validation_run: str,
    probe_id: str,
    probe_uid: str | None,
    expected_mcu: str,
    observed_mcu: str,
) -> bool:
    def commit_mismatch() -> None:
        assignment_store.clear_board(board_id)
        connection = connection_manager.maybe_connection(board_id)
        stable_probe = (probe_uid or probe_id).strip()
        connection_id = (
            connection.connection_id
            if connection is not None
            else _provisional_setup_connection_id(board_id, probe_id, probe_uid)
        )
        gate_manager.record_mismatch(
            board_id=board_id,
            connection_id=connection_id,
            probe_identity=stable_probe,
            expected_mcu=expected_mcu,
            observed_mcu=observed_mcu,
            validation_run=validation_run,
        )

    provisional_connection_id = _provisional_setup_connection_id(board_id, probe_id, probe_uid)
    try:
        assignment_store.run_if_current(
            provisional_connection_id,
            board_id,
            lambda: run_if_not_cancelled(commit_mismatch),
        )
    except SetupWorkflowError:
        return False
    return True


def _rollback_validation_session(board_id: str, validation_run: str) -> None:
    """Remove only the failed validation's newly created live authority and connection."""

    with connection_manager.lock_for(board_id):
        if not gate_manager.rollback_validation(board_id, validation_run):
            return
        connection = connection_manager.maybe_connection(board_id)
        if connection is None:
            return
        connection_manager.clear(board_id)
        try:
            target_control.close_session(connection.handle)
        finally:
            _session_store.close_session(connection.runtime_session)


def _active_validation_connection_id(board_id: str) -> str | None:
    """Expose only this run's exact assigned, open session to probe selection."""

    connection = connection_manager.maybe_connection(board_id)
    if (
        connection is None
        or connection.runtime_session.closed_at is not None
        or assignment_store.connection_for(board_id) != connection.connection_id
    ):
        return None
    return connection.connection_id


_board_validator = BoardValidator(
    _profile_repository,
    _report_writer,
    ValidationBackend(
        _validation_inventory,
        _validation_target_supported,
        _validation_connect,
        _validation_read,
        _validation_capture,
        _validation_close,
        active_connection_id=_active_validation_connection_id,
    ),
    hooks=ValidationHooks(
        _load_validation_safety_map,
        _stamp_validation_session,
        _record_validation_mismatch,
        _rollback_validation_session,
    ),
    cancellation_checkpoint=cancellation_checkpoint,
    lock_for_board=connection_manager.lock_for,
)


def _normalized_target_identity(value: str) -> str:
    return "".join(character for character in value.casefold() if character.isalnum())


def _stable_identity_equal(left: str | None, right: str | None) -> bool:
    """Compare stable USB identifiers without conflating mutable display labels.

    The policy now lives in `hardware_inventory` so the inventory merge rules and these
    setup comparison helpers cannot drift apart. Re-exported here unchanged.
    """

    return stable_identity_equal(left, right)


def _connection_matches_probe(
    connection_id: str,
    probe: ProbeCandidate | ValidationProbe,
) -> bool:
    """FIX 8 (C7/D8): a canonical token must match this probe's provider, not just its UID.

    Without the provider check, a `connection_id` minted for one provider's row would
    also match a different provider's row reporting the same UID text -- silently
    selecting the wrong physical device. A legacy two-part token has no provider to
    check, so it falls back to the pre-provider-qualification behavior (UID text
    only), same tolerance every other comparison helper in this module gives it.
    """

    candidate = connection_id.strip()
    parsed = parse_probe_connection_id(candidate)
    if parsed is not None:
        provider, uid = parsed
        if provider.casefold() != probe.probe_family.strip().casefold():
            return False
        return _stable_identity_equal(uid, probe.probe_id) or _stable_identity_equal(
            uid, probe.usb_serial
        )
    if candidate.casefold().startswith(LEGACY_PROBE_CONNECTION_PREFIX):
        candidate = candidate.split(":", 1)[1]
    return _stable_identity_equal(candidate, probe.probe_id) or _stable_identity_equal(
        candidate, probe.usb_serial
    )


_setup_research = ResearchTracker()
_setup_target_overrides: dict[str, str] = {}
_setup_attachment_overrides: dict[str, tuple[str | None, str, int | None]] = {}
_setup_builtin_candidates: dict[str, BuiltInTargetSupportCandidate] = {}
_setup_selections_by_board: dict[str, PreflightSelections] = {}
_setup_lite_confirmations: dict[str, LiteConfirmation] = {}
_setup_tiers: dict[str, Tier] = {}
_setup_policy_bases: dict[tuple[str, str], CapabilityState] = {}
_setup_pack_pipelines: dict[
    tuple[str, str, tuple[str | None, str, int | None] | None],
    tuple[PackCandidatePipeline, list[tuple[str | None, str, int | None]]],
] = {}


def _setup_policy_base(context: SetupPhaseContext) -> CapabilityState:
    """Pin one setup continuation to the policy that preceded its live work."""
    key = (context.user_input.board_id, context.continuation_id)
    if key not in _setup_policy_bases:
        _setup_policy_bases[key] = _capability_policies.resolve(context.user_input.board_id)
    return _setup_policy_bases[key]


@contextmanager
def _setup_policy_transaction(context: SetupPhaseContext):
    expected = _setup_policy_base(context)
    with _capability_policies.lock_for(context.user_input.board_id):
        _capability_policies.require_current(context.user_input.board_id, expected)
        yield


def _commit_setup_core(
    context: SetupPhaseContext,
    fields: Mapping[str, object],
    connect: Callable[[str, str | None], None],
) -> BoardProfile:
    staged = _profile_repository.stage_core(fields)
    try:
        connect(staged.profile.board.pyocd_target, None)
    except Exception as exc:
        raise TargetResolutionError(
            "target/live-connect-failed",
            f"Live target connection failed before profile commit: {exc}",
        ) from exc
    cancellation_checkpoint()
    with _setup_policy_transaction(context):
        return _profile_repository.commit_core(staged)


class _ResolvedGenericSetupSupport:
    """Ephemeral generic setup result; intentionally has no persisted authority state."""

    __slots__ = ("candidate", "datasheet_path", "datasheet_sha256")

    def __init__(
        self,
        candidate: DeviceSupportAuthority,
        datasheet_path: Path,
        datasheet_sha256: str,
    ) -> None:
        self.candidate = candidate
        self.datasheet_path = datasheet_path
        self.datasheet_sha256 = datasheet_sha256


def _is_generic_support(value: object) -> bool:
    return isinstance(value, _ResolvedGenericSetupSupport)


def _resolve_setup_support(user_input: SetupUserInput):
    """Resolve registered device support for setup."""

    path, digest = hash_local_datasheet(Path(user_input.datasheet_path))
    pending_builtin = _setup_builtin_candidates.get(user_input.board_id)
    if pending_builtin is not None:
        if normalize_part_number(pending_builtin.part_number) != normalize_part_number(
            user_input.mcu_part_number
        ):
            raise PackProvisionError("pending built-in target belongs to a different MCU part")
        return _ResolvedGenericSetupSupport(pending_builtin, path, digest)
    try:
        existing_generic = _profile_repository.load(user_input.board_id)
    except ProfileError:
        existing_generic = None
    if existing_generic is not None and existing_generic.device_support is not None:
        if normalize_part_number(existing_generic.mcu_part_number or "") != normalize_part_number(
            user_input.mcu_part_number
        ):
            raise PackProvisionError("existing generic profile belongs to a different MCU part")
        if existing_generic.to_document().get("datasheet_sha256") != digest:
            raise PackProvisionError("setup datasheet does not match the existing generic profile")
        return _ResolvedGenericSetupSupport(
            _replay_profile_device_support(existing_generic), path, digest
        )
    try:
        candidate = resolve_available_pack_support(
            _profile_repository.store, user_input.mcu_part_number
        )
    except PackProvisionError:
        if has_available_pack_binding(_profile_repository.store, user_input.mcu_part_number):
            # A registered generic binding whose bytes, PDSC leaf, or target
            # proof no longer verify is an authority failure, not a reason to
            # inherit a reference-board catalog policy.
            raise
        # Catalog authority is compatibility-only. A fresh logical board must
        # never inherit a development-board partition, wiring, or attach policy
        # merely because its MCU and datasheet happen to match. Existing
        # catalog-backed profiles can still be repaired through their original
        # authority path.
        try:
            existing = _profile_repository.load(user_input.board_id)
        except ProfileError:
            existing = None
        if existing is None or existing.device_support is not None:
            raise ReviewedSupportNotFoundError(
                "Fresh setup requires an exact verified generic device-support binding"
            )
        return resolve_reviewed_support_from_datasheet(user_input.mcu_part_number, path)
    return _ResolvedGenericSetupSupport(candidate, path, digest)


def _setup_inventory(user_input: SetupUserInput) -> PreflightInventory:
    support: object | None
    try:
        support = _resolve_setup_support(user_input)
    except (ReviewedSupportNotFoundError, ReviewedSupportAmbiguityError):
        # A valid PDF with no pre-existing support is the normal generic
        # onboarding path. Preflight will issue bounded agent research after
        # physical probe/UART choices are settled.
        support = None
    except PackProvisionError as exc:
        return PreflightInventory(
            blocking_error=PreflightBlock(
                "setup/device-support-invalid",
                f"The previously pinned exact device-support record failed replay: {exc}",
            )
        )
    except (BoardCatalogError, OSError, ValueError) as exc:
        return PreflightInventory(
            blocking_error=PreflightBlock(
                "setup/datasheet-evidence-invalid",
                f"The local official datasheet could not be accepted: {exc}",
            )
        )
    generic = _is_generic_support(support)
    generic_support = cast(_ResolvedGenericSetupSupport, support) if generic else None
    catalog = None if generic or support is None else cast(Any, support).catalog
    validation_inventory = _validation_inventory()
    probes = tuple(
        ProbeCandidate(
            probe.probe_id,
            probe.description,
            probe.probe_family,
            probe.usb_serial,
        )
        for probe in validation_inventory.probes
    )
    selected_probes = tuple(
        probe for probe in probes if _connection_matches_probe(user_input.connection_id, probe)
    )
    # connection_id is an explicit immutable setup-plan identity. Zero matches
    # must remain empty rather than falling back to a different attached probe.
    probes = selected_probes
    serial = tuple(
        SerialCandidate(
            port.serial_id,
            port.port_path,
            port.description,
            port.usb_serial,
            port.vid,
            port.pid,
            external_adapter=not any(
                _stable_identity_equal(port.usb_serial, probe.usb_serial)
                for probe in probes
                if probe.usb_serial is not None
            ),
            provably_mapped=any(
                _stable_identity_equal(port.usb_serial, probe.usb_serial)
                for probe in probes
                if probe.usb_serial is not None
            ),
        )
        for port in validation_inventory.serial_ports
    )
    if user_input.serial_id:
        serial = tuple(
            item for item in serial if _stable_identity_equal(user_input.serial_id, item.serial_id)
        )
    if len(probes) == 1 and probes[0].usb_serial:
        matching_serial = tuple(
            item for item in serial if _stable_identity_equal(probes[0].usb_serial, item.usb_serial)
        )
        if matching_serial:
            serial = matching_serial
    cache_resolution = CacheResolution(False, "no_record")
    if len(probes) == 1 and serial:
        cache_resolution = _attachment_cache.resolve(
            user_input.board_id,
            ProbeIdentity(probes[0].probe_family, probes[0].usb_serial),
            [
                SerialEndpoint(item.port_path, item.usb_serial, item.vid, item.pid)
                for item in serial
            ],
        )
    targets = _target_names()
    manifest_specs = tuple(load_manifest(_firm_store.layout.pack_manifest))
    manifest_targets = tuple(
        sorted({target.casefold() for pack in manifest_specs for target in pack.provides_targets})
    )
    exact: tuple[str, ...] = ()
    # A fresh profile has no board YAML yet, but a complete reviewed catalog entry is itself
    # authoritative for the exact pyOCD target. Package suffixes such as ``-QIAA`` must not
    # force an unnecessary agent research round trip when the exact built-in target is present.
    if generic_support is not None:
        reviewed_target = generic_support.candidate.pyocd_target.casefold()
        pack_backed = False
        support_present = True
    elif catalog is not None:
        reviewed_target = catalog.pyocd_target.casefold()
        pack_backed = bool(catalog.pyocd_pack_filename and catalog.pyocd_pack_sha256)
        support_present = reviewed_target in targets if not pack_backed else False
    else:
        reviewed_target = ""
        pack_backed = False
        support_present = False
    if catalog is not None and pack_backed:
        try:
            selected_pack = verified_pack_for_target(reviewed_target)
            support_present = selected_pack is not None and pack_matches_reviewed_catalog(
                selected_pack, cast(Any, catalog)
            )
        except PackProvisionError as exc:
            return PreflightInventory(
                probes=probes,
                serial_ports=serial,
                cache_resolution=cache_resolution,
                built_in_targets=tuple(
                    target for target in targets if target not in manifest_targets
                ),
                manifest_targets=manifest_targets,
                blocking_error=PreflightBlock(
                    "setup/reviewed-pack-unavailable",
                    "The reviewed local device-support pack is missing, conflicting, or failed "
                    f"integrity verification: {exc}",
                ),
            )
        if not support_present:
            return PreflightInventory(
                probes=probes,
                serial_ports=serial,
                cache_resolution=cache_resolution,
                built_in_targets=tuple(
                    target for target in targets if target not in manifest_targets
                ),
                manifest_targets=manifest_targets,
                blocking_error=PreflightBlock(
                    "setup/reviewed-pack-unavailable",
                    "The reviewed target has no provider in the local pinned pack manifests. "
                    "Run the documented host pack provisioning step; do not research or download "
                    "a replacement during board setup.",
                ),
            )
    if generic_support is not None and support_present:
        exact = (reviewed_target,)
    elif (
        catalog is not None
        and user_input.mcu_part_number == catalog.package_part_number
        and support_present
    ):
        exact = (reviewed_target,)
    target_override = _setup_target_overrides.get(user_input.board_id)
    if target_override is not None and support_present:
        if target_override == reviewed_target:
            exact = (target_override,)
    return PreflightInventory(
        probes=probes,
        serial_ports=serial,
        cache_resolution=cache_resolution,
        built_in_targets=tuple(target for target in targets if target not in manifest_targets),
        manifest_targets=manifest_targets,
        exact_detected_targets=exact,
        installed_target_candidates=(
            _installed_setup_target_candidates(user_input.mcu_part_number) if not exact else ()
        ),
        # PreflightEngine is pure and has no server access, so it only renders these.
        hook_contract_call=contract_call("probe"),
        uart_hook_contract_call=contract_call("uart"),
    )


def _mcu_family(mcu_part_number: str, target: str) -> str:
    normalized = _normalized_target_identity(mcu_part_number)
    return normalized or _normalized_target_identity(target)


def _borrow_setup_handle(
    board_id: str,
    probe_uid: str,
    target: str,
) -> TargetSessionHandle | None:
    """Borrow only this setup plan's unchanged session, probe, and backend target."""

    connection = connection_manager.maybe_connection(board_id)
    if connection is None:
        return None
    active = plan_engine.active_plan("board_setup", board_id)
    if (
        active is None
        or active.session_id != connection.runtime_session.session_id
        or connection.runtime_session.closed_at is not None
        or not _same_setup_connection(
            connection.connection_id, str(active.action_parameters["connection_id"])
        )
        # Callers pass either the probe's own id or its provider-qualified selector.
        or not (
            _stable_identity_equal(probe_uid, session_metadata(connection.handle).probe_uid)
            or _connect_selector_matches(probe_uid, connection)
        )
        or (
            session_metadata(connection.handle).target_override or _current_target(board_id)
        ).casefold()
        != target.casefold()
    ):
        raise TargetConnectionError(
            "The live session, probe, or backend target differs from setup. Disconnect, "
            "call setup_overview, and submit a new plan for the intended target."
        )
    return connection.handle


def _borrowed_setup_policy(handle: TargetSessionHandle) -> tuple[str | None, str, int | None]:
    """Reuse known attachment facts rather than claiming a newly attempted policy."""

    board = handle.board
    return (
        board.debug_protocol if board is not None else None,
        (board.debug_connect_mode or "attach") if board is not None else "attach",
        board.debug_clock_hz if board is not None else None,
    )


def _setup_lite_connection_phase(context: SetupPhaseContext) -> SetupPhaseOutcome:
    """Attach and record only trusted operator facts for setup-lite.

    This deliberately bypasses catalog/pack resolution and live silicon proof:
    those are setup-full authority requirements.  It still verifies that the
    selected probe can open the selected backend target and captures the local
    datasheet bytes before a compatibility profile is staged.
    """

    _setup_policy_base(context)
    user_input = context.user_input
    target = context.preflight.selected_target
    probe = context.preflight.selected_probe
    if target is None or probe is None or probe.probe_family == "unknown":
        return SetupPhaseOutcome.stop(
            "setup_connection_failed",
            "setup/connection-input-missing",
            "A recognized selected probe and backend target are required before setup-lite.",
        )
    try:
        evidence = capture_datasheet_evidence(
            _profile_repository.store, Path(user_input.datasheet_path)
        )
    except (OSError, ValueError) as exc:
        return SetupPhaseOutcome.stop(
            "setup_blocked",
            "setup/datasheet-evidence-invalid",
            f"The local datasheet could not be captured for setup-lite: {exc}",
        )
    board = BoardConfig(
        board_id=user_input.board_id,
        display_name=user_input.display_name,
        mcu_family=_mcu_family(user_input.mcu_part_number, target),
        probe_family=probe.probe_family,
        pyocd_target=target,
        probe_type=probe.description,
        probe_hint_terms=(),
        serial_hint_terms=(),
        test_addr=None,
        default_baudrate=user_input.serial_baudrate or 115200,
    )
    opened: list[TargetSessionHandle] = []

    def connect(candidate_target: str, _pack_path: str | None) -> None:
        borrowed = _borrow_setup_handle(
            user_input.board_id, probe.usb_serial or probe.probe_id, candidate_target
        )
        handle = borrowed or target_control.open_session(
            board=board,
            unique_id=(
                provider_qualified_probe_uid(probe.probe_family, probe.usb_serial)
                if probe.usb_serial is not None
                else probe.probe_id
            ),
            target=candidate_target,
            server_timeouts=_staged_server_timeouts,
        )
        opened.append(handle)
        try:
            selected_probe_uid = probe.usb_serial or probe.probe_id
            if not _stable_identity_equal(selected_probe_uid, session_metadata(handle).probe_uid):
                raise TargetConnectionError(
                    "live setup-lite probe identity changed during connection"
                )
        finally:
            if borrowed is None:
                target_control.close_session(handle)

    try:
        existing = _profile_repository.load(user_input.board_id)
    except ProfileError:
        existing = None
    try:
        if existing is None:
            committed = _commit_setup_core(
                context,
                {
                    "board_id": user_input.board_id,
                    "display_name": user_input.display_name,
                    "mcu_part_number": user_input.mcu_part_number,
                    "mcu_family": _mcu_family(user_input.mcu_part_number, target),
                    "probe_family": probe.probe_family,
                    "pyocd_target": target,
                    **(
                        {"serial_baudrate": user_input.serial_baudrate}
                        if user_input.requires_uart
                        else {}
                    ),
                },
                connect,
            )
        else:
            if (
                existing.mcu_part_number != user_input.mcu_part_number
                or _profile_name_key(existing.display_name)
                != _profile_name_key(user_input.display_name)
                or existing.board.pyocd_target.casefold() != target.casefold()
            ):
                raise ProfileError(
                    "setup-lite inputs do not match the established profile identity"
                )
            connect(target, None)
            committed = existing
        cancellation_checkpoint()
        with _setup_policy_transaction(context):
            committed = _profile_repository.commit_optional(
                _profile_repository.stage_optional(
                    user_input.board_id,
                    {
                        "datasheet_sha256": evidence.sha256,
                        "datasheet_ref": evidence.reference,
                    },
                )
            )
    except Exception as exc:  # setup must not activate staged facts before policy commit
        return SetupPhaseOutcome.stop(
            "setup_connection_failed",
            "setup/live-connect-failed",
            f"Live setup-lite connection failed before profile commit: {exc}",
        )
    return SetupPhaseOutcome.success(
        "setup-lite-core-profile-committed-after-connect",
        profile=committed.source_path.name,
        live_connections=len(opened),
        datasheet_sha256=evidence.sha256,
    )


def _setup_connection_phase(context: SetupPhaseContext) -> SetupPhaseOutcome:
    _setup_policy_base(context)
    is_lite = _setup_target_tier(context.user_input.board_id) is Tier.SETUP_LITE
    if is_lite:
        return _setup_lite_connection_phase(context)
    try:
        support = _resolve_setup_support(context.user_input)
        generic = _is_generic_support(support)
        generic_support = cast(_ResolvedGenericSetupSupport, support) if generic else None
        catalog = None if generic else cast(Any, support).catalog
        legacy_catalog = cast(Any, catalog)
        actual_datasheet_hash = support.datasheet_sha256
        generic_geometry = (
            resolve_device_support_geometry(generic_support.candidate, _profile_repository.store)
            if generic_support is not None
            else None
        )
        generic_pack = (
            verified_pack_for_candidate(generic_support.candidate, _profile_repository.store)
            if generic_support is not None
            and isinstance(generic_support.candidate, DeviceSupportCandidate)
            else None
        )
    except (BoardCatalogError, PackProvisionError, OSError, ValueError) as exc:
        return SetupPhaseOutcome.stop(
            "setup_blocked",
            getattr(exc, "code", "setup/catalog-evidence-mismatch"),
            f"The exact MCU and server-hashed datasheet did not match verified device support: {exc}",
        )
    try:
        existing = _profile_repository.load(context.user_input.board_id)
    except ProfileError:
        existing = None
    target = context.preflight.selected_target
    probe = context.preflight.selected_probe
    if target is None or probe is None:
        return SetupPhaseOutcome.stop(
            "setup_connection_failed",
            "setup/connection-input-missing",
            "Target or probe resolution is incomplete; stop before committing a profile.",
        )
    expected_target = (
        generic_support.candidate.pyocd_target
        if generic_support is not None
        else legacy_catalog.pyocd_target
    )
    if target.casefold() != expected_target.casefold() or probe.probe_family == "unknown":
        if probe.probe_family == "unknown":
            remedy = (
                "The debug probe provider could not be identified. Choose a recognized pyOCD "
                "probe provider before retrying setup."
            )
        else:
            remedy = (
                "The selected target does not match the resolved MCU/device support. "
                "Use the server-derived target before retrying setup."
            )
        return SetupPhaseOutcome.stop(
            "setup_connection_failed",
            "setup/catalog-route-mismatch",
            remedy,
            details={
                "selected_target": target,
                "expected_target": expected_target,
                "selected_probe_family": probe.probe_family,
            },
        )

    if existing is not None and (
        (
            existing.mcu_part_number is not None
            and existing.mcu_part_number != context.user_input.mcu_part_number
        )
        or _profile_name_key(existing.display_name)
        != _profile_name_key(context.user_input.display_name)
        or existing.board.pyocd_target.casefold() != target.casefold()
    ):
        return SetupPhaseOutcome.stop(
            "setup_connection_failed",
            "setup/existing-profile-identity-mismatch",
            "Repair inputs do not match the established profile identity. Stop rather than "
            "rewriting the profile; restart from setup_overview with the recorded board name.",
            details={
                "expected_display_name": existing.display_name,
                "expected_mcu_part_number": existing.mcu_part_number,
                "expected_target": existing.board.pyocd_target,
            },
        )

    opened: list[TargetSessionHandle] = []
    captured_datasheet_ref: str | None = None
    identity_proof = (
        None
        if is_lite
        else (generic_support.candidate.identity_proof if generic_support is not None else None)
    )
    setup_board = BoardConfig(
        board_id=context.user_input.board_id,
        display_name=context.user_input.display_name,
        mcu_family=_mcu_family(context.user_input.mcu_part_number, target),
        probe_family=probe.probe_family,
        pyocd_target=target,
        probe_type=probe.description,
        probe_hint_terms=(),
        serial_hint_terms=(),
        test_addr=(
            None
            if is_lite
            else (
                generic_geometry.flash_start
                if generic_geometry is not None
                else legacy_catalog.test_read_address
            )
        ),
        silicon_id_addr=(
            None
            if is_lite
            else (
                identity_proof.address
                if identity_proof is not None
                else (None if generic else legacy_catalog.silicon_id_address)
            )
        ),
        silicon_id_expected=(
            None
            if is_lite
            else (
                identity_proof.expected
                if identity_proof is not None
                else (None if generic else legacy_catalog.silicon_id_expected)
            )
        ),
        silicon_id_mask=(
            None
            if is_lite
            else (
                identity_proof.mask
                if identity_proof is not None
                else (None if generic else legacy_catalog.silicon_id_mask)
            )
        ),
        silicon_id_width_bits=(
            32
            if is_lite
            else (
                identity_proof.width_bits
                if identity_proof is not None
                else (32 if generic else legacy_catalog.silicon_id_width_bits)
            )
        ),
        silicon_id_label=(
            ""
            if is_lite
            else (
                identity_proof.label
                if identity_proof is not None
                else ("" if generic else legacy_catalog.silicon_id_label or "")
            )
        ),
        default_baudrate=(115200 if generic else legacy_catalog.default_baudrate),
        debug_protocol=None,
        debug_connect_mode=(None if generic else legacy_catalog.debug_connect_mode),
        debug_clock_hz=(None if generic else legacy_catalog.debug_clock_hz),
    )

    def connect(candidate_target: str, _pack_path: str | None) -> None:
        nonlocal captured_datasheet_ref, setup_board
        if generic:
            selected_policy = _setup_attachment_overrides.get(context.user_input.board_id)
            attempts = (
                (selected_policy,)
                if selected_policy is not None
                else (
                    (None, "attach", None),
                    (None, "attach", 1_000_000),
                    (None, "under-reset", 1_000_000),
                )
            )
        else:
            attempts = ((None, legacy_catalog.debug_connect_mode, legacy_catalog.debug_clock_hz),)
        handle: TargetSessionHandle | None = None
        borrowed: TargetSessionHandle | None = None
        last_error: TargetConnectionError | None = None
        for protocol, mode, frequency in attempts:
            try:
                borrowed = _borrow_setup_handle(
                    context.user_input.board_id,
                    probe.usb_serial or probe.probe_id,
                    candidate_target,
                )
                if borrowed is not None:
                    protocol, mode, frequency = _borrowed_setup_policy(borrowed)
                handle = borrowed or target_control.open_session(
                    board=setup_board,
                    unique_id=(
                        provider_qualified_probe_uid(probe.probe_family, probe.usb_serial)
                        if probe.usb_serial is not None
                        else probe.probe_id
                    ),
                    target=candidate_target,
                    server_timeouts=_staged_server_timeouts,
                    protocol=protocol,
                    connect_mode=mode,
                    frequency_hz=frequency,
                    pack_path=(generic_pack.path if generic_pack is not None else None),
                    pack_sha256=(generic_pack.spec.sha256 if generic_pack is not None else None),
                    pdsc_device=(
                        cast(
                            DeviceSupportCandidate,
                            cast(_ResolvedGenericSetupSupport, support).candidate,
                        ).pdsc_device
                        if generic
                        and isinstance(
                            cast(_ResolvedGenericSetupSupport, support).candidate,
                            DeviceSupportCandidate,
                        )
                        else None
                    ),
                )
            except TargetConnectionError as exc:
                last_error = exc
                continue
            if generic:
                _setup_attachment_overrides[context.user_input.board_id] = (
                    protocol,
                    mode or "attach",
                    frequency,
                )
            break
        if handle is None:
            assert last_error is not None
            raise last_error
        opened.append(handle)
        try:
            selected_probe_uid = probe.usb_serial or probe.probe_id
            if not _stable_identity_equal(selected_probe_uid, session_metadata(handle).probe_uid):
                raise BoardCatalogError(
                    "Live debug connection identity changed during setup; stop before reading "
                    "silicon or committing a profile. Restart setup_overview with the current "
                    "friendly connection inventory."
                )
            if (
                not is_lite
                and generic_support is not None
                and generic_support.candidate.identity_proof is None
            ):
                observed_cpuid = target_control.read_memory(handle, 0xE000ED00, 32)
                proof = live_cpuid_compatibility_proof(observed_cpuid)
                if isinstance(generic_support.candidate, BuiltInTargetSupportCandidate):
                    generic_support.candidate = generic_support.candidate.with_identity_proof(
                        observed_cpuid
                    )
                    optional_fields["device_support"] = (
                        generic_support.candidate.to_authority_document()
                    )
                setup_board = replace(
                    setup_board,
                    silicon_id_addr=proof.address,
                    silicon_id_expected=proof.expected,
                    silicon_id_mask=proof.mask,
                    silicon_id_width_bits=proof.width_bits,
                    silicon_id_label=proof.label,
                )
                optional_fields.update(
                    {
                        "silicon_id_address": proof.address,
                        "silicon_id_expected": proof.expected,
                        "silicon_id_mask": proof.mask,
                        "silicon_id_width_bits": proof.width_bits,
                        "silicon_id_label": proof.label,
                    }
                )
            if not is_lite and setup_board.silicon_id_addr is not None:
                observed = target_control.read_memory(
                    handle, setup_board.silicon_id_addr, setup_board.silicon_id_width_bits
                )
                expected = setup_board.silicon_id_expected
                assert expected is not None
                assert setup_board.silicon_id_mask is not None
                if (observed & setup_board.silicon_id_mask) != (
                    expected & setup_board.silicon_id_mask
                ):
                    raise BoardCatalogError(
                        "Live silicon identity did not match the reviewed board catalog "
                        f"(observed 0x{observed:08X}, expected 0x{expected:08X})."
                    )
            if not is_lite:
                assert setup_board.test_addr is not None
                target_control.read_memory(handle, setup_board.test_addr, 32)
            evidence = capture_datasheet_evidence(
                _profile_repository.store, Path(context.user_input.datasheet_path)
            )
            if evidence.sha256 != actual_datasheet_hash:
                raise BoardCatalogError("datasheet bytes changed during live setup")
            captured_datasheet_ref = evidence.reference
        finally:
            if borrowed is None:
                target_control.close_session(handle)

    optional_fields = {
        **(
            {"test_read_address": setup_board.test_addr}
            if setup_board.test_addr is not None
            else {}
        ),
        "datasheet_sha256": actual_datasheet_hash,
        "datasheet_ref": (
            _profile_repository.store.layout.datasheet_evidence(actual_datasheet_hash)
            .relative_to(_profile_repository.store.layout.project_root)
            .as_posix()
        ),
        **(
            {"device_support": generic_support.candidate.to_authority_document()}
            if (
                not is_lite
                and generic_support is not None
                and generic_support.candidate.identity_proof is not None
            )
            else {}
        ),
        **(
            {"debug_connect_mode": legacy_catalog.debug_connect_mode}
            if not generic and legacy_catalog.debug_connect_mode is not None
            else {}
        ),
        **(
            {"debug_clock_hz": legacy_catalog.debug_clock_hz}
            if not generic and legacy_catalog.debug_clock_hz is not None
            else {}
        ),
        **(
            {
                "silicon_id_address": setup_board.silicon_id_addr,
                "silicon_id_expected": setup_board.silicon_id_expected,
                "silicon_id_mask": setup_board.silicon_id_mask,
                "silicon_id_width_bits": setup_board.silicon_id_width_bits,
                "silicon_id_label": setup_board.silicon_id_label,
            }
            if not is_lite and setup_board.silicon_id_addr is not None
            else {}
        ),
    }
    try:
        if existing is None:
            committed = _commit_setup_core(
                context,
                {
                    "board_id": context.user_input.board_id,
                    "display_name": context.user_input.display_name,
                    "mcu_part_number": context.user_input.mcu_part_number,
                    "mcu_family": _mcu_family(context.user_input.mcu_part_number, target),
                    "probe_family": probe.probe_family,
                    "pyocd_target": target,
                    **(
                        {"serial_baudrate": context.user_input.serial_baudrate}
                        if context.user_input.requires_uart
                        else {}
                    ),
                },
                connect,
            )
        else:
            # A repair never trusts the old partial commit as current hardware proof.
            # Re-run the same bounded live identity/read checks before enriching it.
            connect(target, None)
            committed = existing
        if generic:
            protocol, mode, frequency = _setup_attachment_overrides[context.user_input.board_id]
            if protocol is not None:
                optional_fields["debug_protocol"] = protocol
            optional_fields["debug_connect_mode"] = mode
            if frequency is not None:
                optional_fields["debug_clock_hz"] = frequency
        cancellation_checkpoint()
        with _setup_policy_transaction(context):
            committed = _profile_repository.commit_optional(
                _profile_repository.stage_optional(
                    context.user_input.board_id,
                    optional_fields,
                )
            )
        if captured_datasheet_ref != committed.to_document().get("datasheet_ref"):
            raise BoardCatalogError("captured datasheet evidence was not committed canonically")
    except Exception as exc:  # noqa: BLE001 - workflow records the typed terminal result
        current: BaseException | None = exc
        connection_failure = False
        seen: set[int] = set()
        while current is not None and id(current) not in seen:
            seen.add(id(current))
            if isinstance(current, TargetConnectionError):
                connection_failure = True
                break
            current = current.__cause__ or current.__context__
        return SetupPhaseOutcome.stop(
            "setup_connection_failed",
            "setup/live-connect-failed",
            (
                "The previously live-tested target attachment failed before profile commit. "
                f"Check the probe/cabling and restart setup: {exc}"
                if generic and connection_failure
                else f"Live connection failed before the profile could be committed: {exc}"
            ),
        )
    return SetupPhaseOutcome.success(
        "setup/core-profile-committed-after-connect",
        profile=committed.source_path.name,
        live_connections=len(opened),
        datasheet_sha256=actual_datasheet_hash,
        attachment_policy={
            "protocol": committed.board.debug_protocol,
            "connect_mode": committed.board.debug_connect_mode,
            "frequency_hz": committed.board.debug_clock_hz,
        },
    )


def _validate_for_setup(context: SetupPhaseContext, request: ValidationRequest):
    """Bind a connection created by this exact validation call, never an external reconnect."""

    board_id = context.user_input.board_id
    active = plan_engine.active_plan("board_setup", board_id)
    previous_session = _active_session_id(board_id)
    result = _board_validator.validate(request)
    current_session = _active_session_id(board_id)
    if current_session != previous_session:
        if active is None or previous_session is not None or current_session is None:
            raise SetupWorkflowError(
                "The session changed outside setup's owned connection transition"
            )
        _borrowed = connection_manager.maybe_connection(board_id)
        if (
            _borrowed is None
            or not _same_setup_connection(_borrowed.connection_id, context.user_input.connection_id)
            or _current_target(board_id).casefold()
            != (context.preflight.selected_target or "").casefold()
        ):
            raise SetupWorkflowError("Setup validation attached a different probe or target")
        plan_engine.bind_setup_session(
            board_id,
            active.plan_id,
            previous_session_id=previous_session,
            session_id=current_session,
        )
    return result


def _setup_validation_phase(context: SetupPhaseContext) -> SetupPhaseOutcome:
    if _setup_target_tier(context.user_input.board_id) is Tier.SETUP_LITE:
        return SetupPhaseOutcome.success(
            "setup-lite-trusts-named-board",
            capability_level="trusted-not-proven",
        )
    selected_probe = context.preflight.selected_probe
    result = _validate_for_setup(
        context,
        ValidationRequest(
            context.user_input.board_id,
            selected_probe.probe_id if selected_probe is not None else None,
        ),
    )
    configuration_only = (
        result.status == "validation_blocked"
        and result.code == "validation/live-identity-evidence-missing"
        and result.observed.get("capability_level") == "connected_diagnostics_only"
    )
    if (
        result.status == "validation_passed"
        or configuration_only
        or (
            result.status == "validation_incomplete"
            and result.code == "validation/safety-missing"
            and "silicon_actual" in result.observed
        )
    ):
        return SetupPhaseOutcome.success(
            "setup/non-destructive-hardware-validation-passed",
            validation_status=result.status,
            capability_level=(
                "connected_diagnostics_only" if configuration_only else "identity_verified"
            ),
            validation_report=str(result.report_paths.report),
        )
    return SetupPhaseOutcome.stop(
        "setup_validation_failed",
        "setup/validation-failed",
        result.agent_prompt,
        details={"validation_status": result.status, "validation_code": result.code},
    )


def _build_automatic_catalog_safety(context: SetupPhaseContext):
    """Build the first v2 map only after pinned independent authorities agree."""

    _setup_policy_base(context)
    profile = _profile_repository.load(context.user_input.board_id)
    if getattr(profile, "device_support", None) is not None:
        _datasheet_path, current_digest = hash_local_datasheet(
            Path(context.user_input.datasheet_path)
        )
        profile_digest = profile.to_document().get("datasheet_sha256")
        if current_digest != profile_digest:
            raise SafetyMapError(
                "datasheet bytes changed after profile acceptance; restart setup with one stable local PDF"
            )
        candidate = _derive_generic_safety_map(context.user_input.board_id)
        cancellation_checkpoint()
        with _setup_policy_transaction(context):
            _safety_repository.commit(context.user_input.board_id, candidate)
        return candidate
    profile_document = profile.to_document()
    datasheet_digest = profile_document.get("datasheet_sha256")
    if not isinstance(datasheet_digest, str) or not datasheet_digest.strip():
        raise BoardCatalogError("profile has no server-computed datasheet digest")
    catalog = resolve_reviewed_support(profile.mcu_part_number or "", datasheet_digest)
    if profile.mcu_part_number != catalog.package_part_number:
        raise BoardCatalogError(
            "profile MCU part number is not the exact reviewed package variant; repair the "
            "profile from the user's exact package marking before safety setup"
        )
    _datasheet_path, current_digest = hash_local_datasheet(Path(context.user_input.datasheet_path))
    if current_digest != datasheet_digest:
        raise BoardCatalogError(
            "datasheet bytes changed after profile acceptance; restart setup with one stable "
            "local PDF"
        )
    load_pinned_reviewed_evidence(catalog, datasheet_digest)
    candidate = _derive_reviewed_safety_map(context.user_input.board_id)
    cancellation_checkpoint()
    with _setup_policy_transaction(context):
        _safety_repository.commit(context.user_input.board_id, candidate)
    return candidate


def _setup_safety_research_phase(context: SetupPhaseContext) -> SetupPhaseOutcome:
    if _setup_target_tier(context.user_input.board_id) is Tier.SETUP_LITE:
        confirmation = _setup_lite_confirmations.get(context.user_input.board_id)
        if confirmation is None:
            proposal = conservative_lite_proposal(
                resolve_project_path(context.user_input.datasheet_path)
            )
            return SetupPhaseOutcome.stop(
                "setup_research_required",
                "setup/lite-confirmation-required",
                "Review the conservative local datasheet proposal and provide the exact "
                "setup-lite confirmation. Unknown geometry must remain omitted.",
                details={
                    "exact_response_fields": ["decision", "regions", "flash", "recovery"],
                    "lite_proposal": proposal,
                    **lite_confirmation_form(),
                },
            )
        return SetupPhaseOutcome.success(
            "setup/lite-confirmed-geometry",
            confirmed_region_count=confirmation.region_count,
            capability_level="trusted-not-proven",
        )
    try:
        artifacts = _safety_repository.load_current(context.user_input.board_id)
        _require_current_reviewed_map(artifacts)
    except (SafetyMapError, ValueError) as exc:
        try:
            artifacts = _build_automatic_catalog_safety(context)
        except (
            BoardCatalogError,
            ProfileError,
            SafetyMapError,
            OSError,
            ValueError,
        ) as build_exc:
            return SetupPhaseOutcome.stop(
                "setup_safety_incomplete",
                "setup/safety-setup-required",
                "Authoritative safety evidence could not be built automatically. Resolve the "
                "reported evidence issue before continuing setup.",
                details={"reason": str(build_exc), "prior_reason": str(exc)},
            )
    return SetupPhaseOutcome.success(
        "setup/safety-sources-verified",
        map_digest=artifacts.canonical_digest,
        source_groups=list(artifacts.source_digests.to_document()),
    )


def _setup_safety_map_phase(context: SetupPhaseContext) -> SetupPhaseOutcome:
    if _setup_target_tier(context.user_input.board_id) is Tier.SETUP_LITE:
        confirmation = _setup_lite_confirmations.get(context.user_input.board_id)
        if confirmation is None:
            return SetupPhaseOutcome.stop(
                "setup_safety_incomplete",
                "setup/lite-confirmation-missing",
                "Provide the server-requested setup-lite confirmation before committing a map.",
            )
        return SetupPhaseOutcome.success(
            "setup/lite-map-consistent",
            region_count=confirmation.region_count,
        )
    try:
        artifacts = _safety_repository.load_current(context.user_input.board_id)
        _require_current_reviewed_map(artifacts)
        conflicts = region_conflicts(artifacts.regions)
    except (SafetyMapError, ValueError) as exc:
        return SetupPhaseOutcome.stop(
            "setup_safety_incomplete",
            "setup/safety-map-incomplete",
            "The safety map is incomplete. Run board_safety_refresh before validation.",
            details={"reason": str(exc)},
        )
    if conflicts:
        return SetupPhaseOutcome.stop(
            "setup_safety_incomplete",
            "setup/safety-map-conflict",
            "The safety map has a region conflict. Resolve the reported safety sources and "
            "rerun board_safety_refresh.",
            details={"conflicts": conflicts},
        )
    missing_kinds = _missing_base_safety_kinds(
        artifacts.regions, generic=isinstance(artifacts, GenericSafetyMapDocument)
    )
    if missing_kinds:
        return SetupPhaseOutcome.stop(
            "setup_safety_incomplete",
            "setup/safety-map-kinds-missing",
            "The safety map lacks required prohibited, CPU/system, peripheral, flash, or RAM "
            "classifications. Resolve the authoritative evidence and rerun board_safety_refresh.",
            details={"missing_kinds": list(missing_kinds)},
        )
    return SetupPhaseOutcome.success(
        "setup/safety-map-consistent",
        map_digest=artifacts.canonical_digest,
        region_count=len(artifacts.regions),
    )


def _setup_commit_phase(context: SetupPhaseContext) -> SetupPhaseOutcome:
    board_id = context.user_input.board_id
    expected_policy = _setup_policy_base(context)
    target_tier = _setup_target_tier(board_id)
    if target_tier is Tier.SETUP_LITE:
        confirmation = _setup_lite_confirmations.get(board_id)
        if confirmation is None:
            return SetupPhaseOutcome.stop(
                "setup_safety_incomplete",
                "setup/lite-confirmation-missing",
                "Provide the server-requested setup-lite confirmation before committing a policy.",
            )
        try:
            profile = _profile_repository.load(board_id)
            confirmed_regions = confirmation.evidence.get("confirmed_regions")
            confirmed_flash = confirmation.evidence.get("flash")
            if not isinstance(confirmed_regions, list) or not isinstance(confirmed_flash, Mapping):
                raise LiteConfirmationError("confirmed lite evidence is incomplete")
            policy_map: dict[str, object] = {
                "board_id": board_id,
                "regions": confirmed_regions,
                "flash": confirmed_flash,
            }
            if confirmation.evidence.get("recovery") is not None:
                policy_map["recovery"] = confirmation.evidence["recovery"]
            with _setup_policy_transaction(context):
                _capability_policies.commit(
                    board_id,
                    target_tier,
                    profile_snapshot=profile.to_document(),
                    # Keep exact operator evidence; normalized geometry is an
                    # in-memory containment aid, not a rewritten confirmation.
                    map_snapshot=policy_map,
                    evidence=confirmation.evidence,
                    expected_state=expected_policy,
                )
        except Exception as exc:  # noqa: BLE001 - setup records terminal policy failures
            return SetupPhaseOutcome.stop(
                "setup_validation_failed",
                "setup/lite-policy-commit-failed",
                f"The confirmed setup-lite policy could not be committed: {exc}",
            )
        return SetupPhaseOutcome.success(
            "setup-lite-policy-committed",
            capability_level="trusted-not-proven",
            confirmed_region_count=confirmation.region_count,
        )
    expected_ref = (
        _firm_store.layout.safety_reference_prefix(board_id) / "memory_map.yaml"
    ).as_posix()
    try:
        with _setup_policy_transaction(context):
            profile = _profile_repository.load(board_id)
            if profile.safety_ref != expected_ref:
                cancellation_checkpoint()
                profile = _profile_repository.commit_safety_ref(
                    _profile_repository.stage_safety_ref(board_id, expected_ref)
                )
        # The profile and map have been staged for this setup attempt, but the
        # active capability pointer must not move until validation succeeds.
        # Give the validator these exact parsed candidates explicitly rather
        # than asking its ordinary active-policy hooks to read them early.
        artifacts = _safety_repository.load_current(board_id)
        candidate_safety_map = _validation_safety_snapshot(profile, artifacts)
        probe = context.preflight.selected_probe
        result = _validate_for_setup(
            context,
            ValidationRequest(
                board_id,
                probe.probe_id if probe is not None else None,
                candidate_profile=profile,
                candidate_safety_map=candidate_safety_map,
            ),
        )
    except Exception as exc:  # noqa: BLE001 - setup records the terminal report
        return SetupPhaseOutcome.stop(
            "setup_validation_failed",
            "setup/safety-reference-commit-failed",
            f"Safety reference or final validation failed: {exc}",
        )
    configuration_only = (
        result.status == "validation_blocked"
        and result.code == "validation/live-identity-evidence-missing"
        and result.observed.get("capability_level") == "connected_diagnostics_only"
    )
    if result.status != "validation_passed" and not configuration_only:
        return SetupPhaseOutcome.stop(
            "setup_validation_failed",
            "setup/final-validation-failed",
            result.agent_prompt,
            details={"validation_status": result.status, "validation_code": result.code},
        )
    try:
        with _setup_policy_transaction(context):
            _capability_policies.commit(
                board_id,
                target_tier,
                profile_snapshot=profile.to_document(),
                map_snapshot=artifacts.to_document(),
                evidence={"source": "setup", "tier": target_tier.value},
                expected_state=expected_policy,
            )
    except CapabilityPolicyConflict as exc:
        return SetupPhaseOutcome.stop("setup_validation_failed", "setup/policy-changed", str(exc))
    return SetupPhaseOutcome.success(
        (
            "setup/safety-reference-committed-configuration-only"
            if configuration_only
            else "setup/safety-reference-committed-and-validated"
        ),
        safety_ref=profile.safety_ref,
        validation_status=result.status,
        capability_level=(
            "connected_diagnostics_only" if configuration_only else "identity_verified"
        ),
        validation_report=str(result.report_paths.report),
    )


def _confirm_setup_cache(user_input: SetupUserInput, decision) -> None:
    probe = decision.selected_probe
    serial = decision.selected_serial
    if probe is None or serial is None:
        return
    probe_identity = ProbeIdentity(probe.probe_family, probe.usb_serial)
    endpoint = SerialEndpoint(serial.port_path, serial.usb_serial, serial.vid, serial.pid)
    if probe_identity.is_stable and endpoint.has_stable_identity:
        _attachment_cache.confirm(user_input.board_id, probe_identity, endpoint)


def _run_board_validation(request: ValidationRequest) -> Mapping[str, object]:
    """Reuse tier connection/policy checks without giving LITE identity authority."""

    board_id = request.board_id
    state = _tier_router.require_safe("board_validate", board_id)
    if state.tier is Tier.SETUP_FULL:
        return _board_validator.validate(request).to_payload()

    # Resolving the committed generation already replays/validates the exact
    # partial map. LITE has no identity gate to stamp or restore from a report.
    assert state.tier is Tier.SETUP_LITE
    if state.profile_snapshot is None or request.probe_id is None:
        raise TargetConnectionError(
            "LITE validation requires its saved profile and current assignment."
        )
    profile = _profile_repository.from_snapshot(board_id, state.profile_snapshot)
    cancellation_checkpoint()
    connection = connection_manager.maybe_connection(board_id)
    try:
        if connection is None:
            connect(board_id)
            connection = connection_manager.connection_for(board_id)
        else:
            selector = _assigned_probe_uid_for_connect(board_id)
            if not _connect_selector_matches(selector, connection):
                raise TargetConnectionError(
                    "The assigned probe differs from this live connection; "
                    "disconnect and rerun setup_overview."
                )
        if (
            connection.runtime_session.closed_at is not None
            or not _selected_setup_connection_matches(request.probe_id, connection)
            or (
                session_metadata(connection.handle).target_override or _current_target(board_id)
            ).casefold()
            != profile.board.pyocd_target.casefold()
        ):
            raise TargetConnectionError(
                "The live session, probe, or backend target differs from the saved LITE binding. "
                "Disconnect, rerun setup_overview, and validate the intended board."
            )
        # A fresh non-mutating provider call is required even for an already open
        # handle. Saved metadata/capabilities alone cannot show a live connection.
        target_state = target_control.get_state(connection.handle)
        cancellation_checkpoint()
        assignment_store.require(request.probe_id, board_id)
        if connection_manager.maybe_connection(board_id) is not connection:
            raise TargetConnectionError(
                "The connection changed during LITE validation; retry validation."
            )
    except BaseException as exc:
        # LITE has no FULL gate that could contain a mismatched/failed handle.
        # Use normal disconnection to revoke plans and release only this handle.
        if connection is not None and connection_manager.maybe_connection(board_id) is connection:
            try:
                disconnect(board_id)
            except Exception as cleanup_error:
                raise exc from cleanup_error
        raise
    return {
        "status": "validation_passed",
        "code": "validation/lite-binding-checked",
        "continuation_id": _safety_continuation("validation"),
        "agent_prompt": (
            "The assigned LITE connection and confirmed partial policy are usable. Identity remains "
            "trusted-not-proven; no immutable silicon identity or FULL gate was established. "
            "Use the advertised contained operations with their required plans and permissions."
        ),
        "choices": [],
        "observed": {
            "board_id": board_id,
            "tier": state.tier.value,
            "identity_assertion": "trusted-not-proven",
            "identity_capability": None,
            "server_run_id": server_run.run_id,
            "connection_id": connection.connection_id,
            "session_id": connection.runtime_session.session_id,
            "probe_id": request.probe_id,
            "target": profile.board.pyocd_target,
            "target_state": target_state,
            "policy_digest": state.policy_digest,
            "map_kind": "partial",
        },
        "constraints": [
            "This checks the current LITE binding, not immutable MCU/package identity.",
            "Only confirmed ranges and capabilities are available; plans and permissions still apply.",
            "Validation does not write memory, flash, recover, use UART, or change policy.",
        ],
        "rejected_candidates": [],
        "accepted_response": None,
        "validation_plan": [
            "Replay the committed partial policy.",
            "Resolve the current assigned probe and saved backend target.",
            "Read the live target state without mutation.",
        ],
    }


def _native_build_guidance(safety_boundary: str) -> dict[str, object]:
    """Describe the general build helper; it needs no board facts, so every tier gets it."""

    from pyocd_debug_mcp.native_build import command_template

    return {
        "authority": "advisory_only",
        "primary_workflow": "general_native_build_helper",
        "guidance": (
            "First inspect the project's build files and discover its real build executable, "
            "SDK/toolchain, arguments, working directory, and outputs. Prefer a compatible "
            "local installation; if none exists, normal network acquisition is allowed. Then "
            "replace the generic template values and put the exact build argv after '--'. "
            "The helper executes it directly without a shell, inherits the environment and "
            "network by default, accepts repeatable --env KEY=VALUE overrides, a bounded "
            "--timeout-seconds, and arbitrary --artifact ROLE=PATH outputs. It verifies known "
            "ELF/HEX formats, reports opaque outputs honestly, and records map provenance "
            "without claiming unprovable ELF/map "
            "coherence. The server never selects a provider, SDK root, compiler, target, or "
            "installation layout. Use --offline only when intentionally requested; it applies "
            "best-effort common-client environment guards, not a network sandbox."
        ),
        "general_build_helper": command_template(),
        "artifact_collection": {
            "tool": "collect_build_artifacts",
            "arguments_template": {
                "output_dir": "<new-or-empty-collection-dir>",
                "elf_path": "<native-build ELF when produced>",
                "hex_path": None,
                "bin_path": None,
                "map_path": "<matching native-build linker map>",
                "expected_roles": ["elf", "map"],
            },
            "purpose": (
                "Normalize explicit outputs from any build system into canonical hashed "
                "artifacts. Collection does not build, search, validate, or authorize."
            ),
        },
        "safety_boundary": safety_boundary,
        "dependency_resolution": (
            "The agent resolves the project's actual build entry point and dependencies from "
            "project metadata and available host tools. Prefer a compatible local resource; "
            "when none exists, normal installation or network acquisition is allowed. Then "
            "pass the resulting exact command/environment to the generic helper."
        ),
    }


def _get_setup_status(board_id: str) -> Mapping[str, object]:
    """Return a non-authoritative setup barrier for external orchestration."""

    tier_state = _capability_policies.resolve(board_id)
    if not tier_state.hardware_allowed:
        recovery = _capability_policies.recovery_requirements(board_id)
        return {
            "status": "setup_not_ready",
            "board_id": board_id,
            "configuration_ready": False,
            "live_session_ready": False,
            "ready_for_code": False,
            "ready_for_flash_planning": False,
            "ready_for_uart_work": False,
            "uart_attachment_ready": False,
            "identity_capability": None,
            "tier": None,
            "policy_status": "corrupt",
            "policy_digest": None,
            "remedy": recovery["prerequisite"],
            "recovery": recovery,
            "project_root": str(_project_root),
        }
    # Explicit lower tiers never consult compatibility profile/map paths.  A
    # named no-setup board is intentionally usable through raw routes; a lite
    # board carries its own immutable partial facts.  Treating either as a
    # missing full profile would falsely demand refresh and, worse, make a
    # pre-pointer compatibility write authoritative.
    if tier_state.tier in {Tier.NO_SETUP, Tier.SETUP_LITE}:
        assert tier_state.tier is not None
        connection = connection_manager.maybe_connection(board_id)
        routes = _tier_router.capabilities(board_id, project_root=_project_root)["capabilities"]
        lite = tier_state.tier is Tier.SETUP_LITE
        return {
            "status": "setup_lite_ready" if lite else "raw_ready",
            "board_id": board_id,
            "configuration_ready": True,
            "live_session_ready": connection is not None,
            "ready_for_code": False,
            "ready_for_flash_planning": any(
                isinstance(row, Mapping)
                and row.get("family") == "flash-application"
                and row.get("available") is True
                for row in routes
            ),
            "ready_for_uart_work": False,
            "uart_attachment_ready": False,
            "identity_capability": None,
            "configuration_reason": (
                "confirmed immutable setup-lite policy" if lite else "explicit no-setup raw policy"
            ),
            "remedy": (
                "Use the advertised contained setup-lite routes or raw routes with their warning."
                if lite
                else "Raw routes are available after connect; choose setup-lite or setup-full to add safe routes."
            ),
            "tier": tier_state.tier.value,
            "policy_status": tier_state.status,
            "policy_digest": tier_state.policy_digest,
            "setup_incomplete": tier_state.setup_incomplete,
            "capabilities": routes,
            # The handshake sends every tier here for the build helper.
            "build_guidance": _native_build_guidance(
                "Build guidance is advisory and not safety authority. Compiling and "
                "linking touch no hardware; do not put a flash or debug command after '--'. "
                "To program the result, use the flash route that capabilities in this status "
                "reports for this board; a raw route applies no safety-map containment and "
                "succeeds only when every addressed byte reads back."
            ),
            "project_root": str(_project_root),
        }
    configuration_ready = False
    configuration_reason = "schema-v2 profile or current safety evidence is missing"
    aggregate: str | None = None
    profile: BoardProfile | None = None
    try:
        if tier_state.tier is not Tier.SETUP_FULL:
            raise SafetyMapError("the committed policy is not a full safety tier")
        if tier_state.profile_snapshot is None or tier_state.map_snapshot is None:
            raise SafetyMapError("the committed full policy lacks a profile or map snapshot")
        profile = _profile_repository.from_snapshot(board_id, tier_state.profile_snapshot)
        artifacts = (
            SafetyMapDocument.from_document(tier_state.map_snapshot)
            if tier_state.map_snapshot.get("schema_version") == 2
            else GenericSafetyMapDocument.from_document(tier_state.map_snapshot)
        )
        require_reconciled_authority(artifacts)
        if (
            profile.safety_ref
            != (_firm_store.layout.safety_reference_prefix(board_id) / "memory_map.yaml").as_posix()
        ):
            configuration_reason = "profile does not reference the current safety map"
        elif region_conflicts(artifacts.regions):
            configuration_reason = "current safety map has unresolved region conflicts"
        elif missing_kinds := (
            _missing_base_safety_kinds(artifacts.regions, generic=True)
            if isinstance(artifacts, GenericSafetyMapDocument)
            else _missing_base_safety_kinds(artifacts.regions)
        ):
            configuration_reason = (
                "current safety map lacks required base classifications: "
                + ", ".join(missing_kinds)
            )
        else:
            aggregate = _active_snapshot_aggregate(board_id)
            configuration_ready = True
            configuration_reason = "profile and safety evidence are current"
    except (ProfileError, SafetyMapError, SafetyPolicyError, ValueError) as exc:
        configuration_reason = str(exc)

    connection = connection_manager.maybe_connection(board_id)
    stamp = gate_manager.snapshot(board_id)
    live_session_ready = bool(
        configuration_ready
        and aggregate is not None
        and connection is not None
        and stamp is not None
        and stamp.connection_id == connection.connection_id
        and stamp.map_digest == aggregate
    )
    identity_capability = (
        stamp.identity_capability if live_session_ready and stamp is not None else None
    )
    ready_for_flash_planning = bool(
        live_session_ready and identity_capability in {"exact", "compatible"}
    )
    uart_attachment_ready = False
    uart_reason = "UART attachment has not been resolved for this live board connection"
    resolved_uart: dict[str, object] | None = None
    resolved_probe: dict[str, object] | None = None
    uart_hook_contract_call: Mapping[str, object] | None = None
    if profile is not None and connection is not None:
        try:
            # One snapshot for this operation, shared by the UART readiness check and the
            # hook diagnostics below.
            status_snapshot = _hardware_inventory.snapshot()
            inventory = _validation_inventory(status_snapshot)
            endpoints = [
                SerialEndpoint(item.port_path, item.usb_serial, item.vid, item.pid)
                for item in inventory.serial_ports
            ]
            probe_uid = getattr(connection.handle, "probe_uid", None)
            if isinstance(probe_uid, str) and probe_uid.strip():
                resolved_probe = {
                    "probe_uid": probe_uid,
                    "connection_id": connection.connection_id,
                    "probe_family": profile.board.probe_family,
                }
            resolution = _attachment_cache.resolve(
                board_id,
                ProbeIdentity(profile.board.probe_family, probe_uid),
                endpoints,
            )
            direct_matches = [
                item
                for item in inventory.serial_ports
                if _stable_identity_equal(probe_uid, item.usb_serial)
            ]
            selected_uart = next(
                (
                    item
                    for item in inventory.serial_ports
                    if resolution.reused
                    and resolution.port_path
                    and item.port_path.casefold() == resolution.port_path.casefold()
                ),
                direct_matches[0] if len(direct_matches) == 1 else None,
            )
            uart_attachment_ready = selected_uart is not None
            if uart_attachment_ready:
                uart_reason = "A stable UART attachment resolves to one current port"
                assert selected_uart is not None
                resolved_uart = {
                    "serial_id": selected_uart.serial_id,
                    "usb_serial": selected_uart.usb_serial,
                    "port_path": selected_uart.port_path,
                    "vid": selected_uart.vid,
                    "pid": selected_uart.pid,
                }
            elif len(inventory.serial_ports) == 0:
                # UART is required for this board, native discovery found nothing, and a
                # hook is the remaining option. Ambiguity is deliberately *not* a hook
                # case, so the >1 branch below keeps the friendly-selection flow.
                failure = no_native_uart_failure(
                    hook_diagnostics=tuple(status_snapshot.hook_diagnostic_rows()),
                )
                uart_reason = "No UART port is currently visible"
                uart_hook_contract_call = failure.hook_contract_call
            elif len(inventory.serial_ports) > 1:
                uart_reason = "UART attachment is ambiguous; confirm one friendly choice in setup"
        except Exception as exc:  # noqa: BLE001 - readiness is diagnostic, never authority
            uart_reason = f"UART attachment could not be resolved: {exc}"
    if not configuration_ready:
        remedy = (
            "Complete board_setup if no profile exists. If the profile exists but stable safety "
            "evidence is missing, invalid, old, or changed, run board_safety_refresh."
        )
    elif connection is None:
        remedy = "Connect this board and run board_validate in the current Server Run."
    elif not live_session_ready:
        remedy = "Run board_validate for the current board connection."
    elif not ready_for_flash_planning:
        remedy = (
            "Setup is ready for bounded diagnostics, but application flash remains unavailable "
            "until validation obtains replayable exact or processor-compatible live identity."
        )
    else:
        remedy = "Setup is ready; normal guarded plans may now be used."
    build_guidance: dict[str, object] | None = None
    if profile is not None and profile.mcu_part_number:
        build_guidance = _native_build_guidance(
            "Build guidance is advisory and not safety authority. Optionally collect the "
            "selected output, then submit the matching flash plan, which binds that artifact. "
            "The flash action revalidates its bytes and complete containment before target "
            "mutation and requires exact or processor-compatible live identity for an "
            "application (bootloader/recovery authority remains separate). Use "
            "board_safety_refresh only for a stable-map problem."
        )
    status: dict[str, object] = {
        "status": "setup_ready" if live_session_ready else "setup_not_ready",
        "board_id": board_id,
        "configuration_ready": configuration_ready,
        "live_session_ready": live_session_ready,
        "identity_capability": identity_capability,
        "ready_for_flash_planning": ready_for_flash_planning,
        "ready_for_code": configuration_ready and live_session_ready,
        "uart_attachment_ready": uart_attachment_ready,
        "ready_for_uart_work": (
            configuration_ready and live_session_ready and uart_attachment_ready
        ),
        "uart_reason": uart_reason,
        "resolved_uart": resolved_uart,
        "resolved_probe": resolved_probe,
        "configuration_reason": configuration_reason,
        "remedy": remedy,
        "build_guidance": build_guidance,
        "tier": tier_state.tier.value if tier_state.tier is not None else None,
        "policy_status": tier_state.status,
        "policy_digest": tier_state.policy_digest,
        "setup_incomplete": tier_state.setup_incomplete,
        "project_root": str(_project_root),
    }
    if uart_hook_contract_call is not None:
        status["uart_hook_contract_call"] = dict(uart_hook_contract_call)
    return status


def _profile_name_key(value: str) -> str:
    return display_name_identity(value)


def _profile_needs_repair(profile: BoardProfile) -> bool:
    """Return whether setup must restore missing durable reviewed evidence."""

    digest = profile.to_document().get("datasheet_sha256")
    expected_ref = (
        _firm_store.layout.safety_reference_prefix(profile.board_id) / "memory_map.yaml"
    ).as_posix()
    return profile.safety_ref != expected_ref or not isinstance(digest, str)


def _replace_setup_assignments(
    bindings: Mapping[str, str],
    reason: str,
    *,
    drop_omitted_active: bool = False,
) -> None:
    """Replace provisional routing and revoke authority whose binding changed."""

    previous = assignment_store.bindings()
    replacement = dict(bindings)

    # setup_overview may legitimately be called for one board while other boards are already
    # connected and validated. Omission is not a disconnect request: retain every omitted active
    # one-to-one binding unless the new overview explicitly reuses that board or connection.
    # This keeps independent multi-board sessions alive while the agent works on them in turn.
    if not drop_omitted_active:
        replacement_boards = set(replacement.values())
        for connected_board in connection_manager.assigned_board_ids():
            if connected_board in replacement_boards:
                continue
            previous_connection = next(
                (
                    connection_id
                    for connection_id, board_id in previous.items()
                    if board_id == connected_board
                ),
                None,
            )
            if previous_connection is None or previous_connection in replacement:
                continue
            replacement[previous_connection] = connected_board
    if previous == replacement:
        return
    previous_by_board = {board_id: connection_id for connection_id, board_id in previous.items()}
    replacement_by_board = {
        board_id: connection_id for connection_id, board_id in replacement.items()
    }
    affected = {
        board_id
        for board_id in set(previous_by_board) | set(replacement_by_board)
        if previous_by_board.get(board_id) != replacement_by_board.get(board_id)
    }
    workflow = globals().get("_setup_workflow")
    if isinstance(workflow, SetupWorkflow):
        for board_id in affected:
            workflow.revoke(board_id)

    def replacement_owner(connection: ManagedConnection) -> str | None:
        for candidate, board_id in replacement.items():
            if _selected_setup_connection_matches(candidate, connection):
                return board_id
        return None

    # A provisional reassignment must retire any conflicting physical session before
    # publishing the new one-to-one mapping. Otherwise always-visible read/reset tools
    # could still reach the probe through its former logical board.
    for connected_board in connection_manager.assigned_board_ids():
        connection = connection_manager.connection_for(connected_board)
        if replacement_owner(connection) == connected_board:
            continue
        affected.add(connected_board)
        if isinstance(workflow, SetupWorkflow):
            workflow.revoke(connected_board)
        with connection_manager.lock_for(connected_board):
            current = connection_manager.maybe_connection(connected_board)
            if current is not connection:
                continue
            connection_manager.clear(connected_board)
            gate_manager.clear(connected_board, reason)
            try:
                target_control.close_session(connection.handle)
            finally:
                _session_store.close_session(connection.runtime_session)
    assignment_store.replace(replacement)
    for board_id in affected:
        plan_engine.invalidate_board(board_id, reason)
        gate_manager.clear(board_id, reason)
        loader = globals().get("setup_tool_loader")
        if isinstance(loader, SetupToolLoadState):
            loader.clear_allowance(board_id)
        _clear_setup_continuation(board_id)


def _same_setup_connection(left: str, right: str) -> bool:
    """Compare server-issued setup connection IDs without broad target inference.

    FIX 8 (C7/D8): a canonical (provider-qualified) token on both sides must match on
    BOTH provider and UID, or two different providers reporting identical UID text
    would compare equal again -- exactly the collision this format exists to prevent.
    A legacy two-part `probe:{uid}` token has no provider to check, so it is tolerated
    on read and compared on UID text alone against either side -- deliberately
    provider-blind for a legacy input, since equality against an already-minted token
    is a narrower, lower-risk operation than *selecting* a row from a snapshot (see
    `hardware_inventory.derive_selection_from_token`, which refuses an ambiguous
    legacy token instead of guessing).
    """

    if left.casefold() == right.casefold():
        return True
    left_parsed = parse_probe_connection_id(left)
    right_parsed = parse_probe_connection_id(right)
    if left_parsed is not None and right_parsed is not None:
        left_provider, left_uid = left_parsed
        right_provider, right_uid = right_parsed
        return left_provider.casefold() == right_provider.casefold() and _stable_identity_equal(
            left_uid, right_uid
        )
    # C12/D11: canonical-vs-legacy is now a prefix, not a colon count, so "both sides
    # are some kind of probe token" has to be checked explicitly here -- a canonical
    # token no longer shares a prefix with a legacy one, so neither
    # `left.startswith(...)` alone would catch both shapes.
    left_is_probe_token = left_parsed is not None or left.casefold().startswith(
        LEGACY_PROBE_CONNECTION_PREFIX
    )
    right_is_probe_token = right_parsed is not None or right.casefold().startswith(
        LEGACY_PROBE_CONNECTION_PREFIX
    )
    if not (left_is_probe_token and right_is_probe_token):
        return False
    # At least one side is a legacy two-part token (or malformed): compare UID text
    # only, matching the tolerance this helper has always had for that shape.
    left_uid = left_parsed[1] if left_parsed is not None else left.split(":", 1)[1]
    right_uid = right_parsed[1] if right_parsed is not None else right.split(":", 1)[1]
    return _stable_identity_equal(left_uid, right_uid)


def _setup_connection_key(connection_id: str) -> str:
    """Canonical dedup key for one server-issued setup connection identity.

    FIX 8 (C7/D8): provider-qualified. Normalizes only the UID portion (decimal
    leading zeros), and never collapses two different providers into one key --
    `_setup_overview`'s dedup loop is exactly what silently dropped a real, distinct
    probe when two providers reported the same UID text.
    """

    normalized = connection_id.strip().casefold()
    parsed = parse_probe_connection_id(connection_id)
    if parsed is not None:
        provider, uid = parsed
        uid = uid.casefold()
        if uid.isdecimal():
            uid = uid.lstrip("0") or "0"
        return f"{PROBE_CONNECTION_PREFIX}{provider.casefold()}:{uid}"
    if not normalized.startswith(LEGACY_PROBE_CONNECTION_PREFIX):
        return normalized
    # Legacy two-part token (or malformed input): no provider to key on. Scope the
    # existing decimal-leading-zero rule to the uid text alone, same as before -- this
    # never conflates two DIFFERENT canonical keys (they carry the distinct
    # `PROBE_CONNECTION_PREFIX` above), but two distinct providers hidden behind the
    # same legacy token remain genuinely ambiguous by construction (see
    # `derive_selection_from_token`, which refuses rather than guesses in that case).
    probe_identity = normalized.split(":", 1)[1]
    if probe_identity.isdecimal():
        probe_identity = probe_identity.lstrip("0") or "0"
    return f"{LEGACY_PROBE_CONNECTION_PREFIX}{probe_identity}"


def _selected_setup_connection_matches(
    selected_connection: str,
    connection: ManagedConnection,
) -> bool:
    """Match a selected inventory row to a live connection's immutable probe identity."""

    if _same_setup_connection(selected_connection, connection.connection_id):
        return True
    probe_uid = (session_metadata(connection.handle).probe_uid or "").strip()
    if not probe_uid:
        return False
    provider = str(session_metadata(connection.handle).probe_family or "unknown")
    return _same_setup_connection(
        selected_connection,
        probe_connection_id(provider, probe_uid),
    )


def _proposed_board_id(display_name: str, existing: set[str]) -> str:
    ascii_name = unicodedata.normalize("NFKD", display_name).encode("ascii", "ignore").decode()
    stem = re.sub(r"[^a-z0-9]+", "_", ascii_name.casefold()).strip("_")[:48]
    if not stem:
        stem = f"board_{hashlib.sha256(display_name.encode('utf-8')).hexdigest()[:8]}"
    if is_reserved_board_id(stem):
        stem += "_board"
    candidate = stem
    counter = 2
    while candidate in existing:
        suffix = f"_{counter}"
        candidate = f"{stem[: 64 - len(suffix)]}{suffix}"
        counter += 1
    return candidate


def _no_native_probe_overview(
    profile_rows: list[dict[str, object]],
    serial_rows: list[dict[str, object]],
    inventory_error: str | None,
    snapshot: InventorySnapshot,
    *,
    board_names: list[str],
) -> Mapping[str, object]:
    """Report a missing debugger as a missing debugger, with an exact way forward.

    This is where hook guidance has to begin: with one requested board name and zero
    visible probes, `len(validated_names) > len(connection_rows)` is true, so without an
    explicit zero test the agent is told it has a board-naming ambiguity and no route is
    ever built.
    """

    _replace_setup_assignments({}, "setup overview found no debug connection")
    hook_rows = snapshot.hook_diagnostic_rows()
    # `hook_failures` is not filtered by kind, and this overview's business is only the
    # *probe* side: it fires because zero probes are visible, not because of anything a
    # UART hook did. A UART-only failure (no probe hook configured or failed at all) is
    # not evidence about probes, so it must not be reported as one -- that would send
    # the agent to get_discovery_hook_contract(kind="probe") to fix a hook that isn't
    # even the one that failed. When failures of both kinds exist in the same snapshot,
    # the probe failure is the one this payload is about; the UART failure is not lost,
    # it stays present verbatim in hook_diagnostics below for a careful reader.
    probe_failures = tuple(
        execution for execution in snapshot.hook_failures if execution.kind == "probe"
    )
    if probe_failures:
        # A probe hook was configured and did not work. That is a different problem
        # from "no hook exists yet", and the remedy is repair-and-refresh, not
        # write-a-hook.
        first = probe_failures[0]
        failure = hook_failure(
            first.failure_code or DISCOVERY_HOOK_FAILED,
            "probe",
            hook_diagnostics=tuple(hook_rows),
            retry_id=_issue_overview_retry("probe", board_names),
        )
    else:
        # No probe-kind hook failed -- whether none is configured, or a UART-only hook
        # is what failed instead. Both are indistinguishable from "no hook has been
        # written yet" on the probe side, so the standard no-native-probe guidance
        # (which still offers the probe hook contract) is correct here.
        failure = no_native_probe_failure(
            native_diagnostics=snapshot.native_probe_diagnostics.diagnostic_row(),
            hook_diagnostics=tuple(hook_rows),
            retry_id=_issue_overview_retry("probe", board_names),
        )
    payload: dict[str, object] = {
        "status": "setup_no_probe",
        "code": failure.code,
        "agent_prompt": failure.message,
        "profiles": profile_rows,
        "connections": [],
        "serial_choices": serial_rows,
        "inventory_error": inventory_error,
        "routes": [],
    }
    for key, value in failure.to_payload().items():
        if key not in {"code", "agent_prompt", "kind"}:
            payload[key] = value
    return payload


def _issue_overview_retry(kind: str, board_names: list[str]) -> str:
    """Mint the ticket that replays this exact overview once a hook is working."""

    context = _discovery_retry_store.issue(
        kind,
        retry_tool="setup_overview",
        retry_arguments={"board_names": list(board_names)} if board_names else {},
    )
    return context.retry_id


def _setup_overview(
    board_names: list[str] | None,
    connection_assignments: Mapping[str, str] | None = None,
) -> Mapping[str, object]:
    """Give an agent the complete startup route without asking the user for internals."""

    try:
        profiles = _profile_repository.load_all()
        seen_names: set[str] = set()
        for profile in profiles:
            key = _profile_name_key(profile.display_name)
            if key in seen_names:
                raise ProfileError(
                    f"Duplicate display name {profile.display_name!r}; rename one board profile."
                )
            seen_names.add(key)
    except ProfileError as exc:
        return {
            "status": "setup_overview_blocked",
            "agent_prompt": (
                f"The board-profile index is invalid: {exc}. Explain the profile problem plainly "
                "and stop before hardware access. Do not expose this payload or internal paths."
            ),
            "profiles": [],
            "connections": [],
            "routes": [],
        }
    profile_rows: list[dict[str, object]] = []
    by_name: dict[str, tuple[BoardProfile, str, str]] = {}
    for profile in profiles:
        complete = False
        reason = "incomplete profile; repair is required"
        route_kind = "repair"
        tier_state = _capability_policies.resolve(profile.board_id)
        if tier_state.tier is None:
            route_kind = "policy-restore"
            reason = "committed policy is corrupt; exact trusted backup restoration is required"
        elif tier_state.tier is Tier.NO_SETUP:
            complete = True
            route_kind = "no-setup"
            reason = "explicit no-setup policy; raw connect and raw operations are available"
        elif tier_state.tier is Tier.SETUP_LITE:
            complete = True
            route_kind = "lite"
            reason = "explicit setup-lite policy; only its confirmed contained routes are available"
        elif not _profile_needs_repair(profile):
            route_kind = "refresh"
            try:
                artifacts = _safety_repository.load_current(profile.board_id)
                _require_current_reviewed_map(artifacts)
                complete = not region_conflicts(artifacts.regions)
                route_kind = "validate" if complete else "refresh"
                reason = (
                    "profile and safety map are present; validate this run"
                    if complete
                    else "safety map has conflicts; board_safety_refresh is required"
                )
            except (SafetyMapError, ValueError) as exc:
                reason = f"safety evidence is incomplete: {exc}"
        profile_rows.append(
            {
                "board_id": profile.board_id,
                "display_name": profile.display_name,
                "mcu_part_number": profile.mcu_part_number,
                "configuration_complete": complete,
                "route_reason": reason,
            }
        )
        by_name[_profile_name_key(profile.display_name)] = (profile, route_kind, reason)

    # One snapshot per operation. Taken once here and threaded through, never re-taken,
    # so probe rows and UART rows in this response always come from the same scan.
    snapshot = EMPTY_INVENTORY_SNAPSHOT
    try:
        snapshot = _hardware_inventory.snapshot()
        inventory = _validation_inventory(snapshot)
        connection_rows_by_identity: dict[str, dict[str, object]] = {}
        for probe in inventory.probes:
            connection_id = (
                probe_connection_id(probe.probe_family, probe.usb_serial)
                if probe.usb_serial is not None
                else probe.probe_id
            )
            key = _setup_connection_key(connection_id)
            if key in connection_rows_by_identity:
                continue
            # Record what this opaque token refers to before handing it to an agent, so
            # it can later be re-derived against a fresh snapshot rather than parsed.
            _probe_selection_store.record(
                _selection_for_validation_probe(connection_id, probe, snapshot)
            )
            connection_rows_by_identity[key] = {
                "connection_id": connection_id,
                "friendly_name": probe.choice().label,
                "probe_family": probe.probe_family,
            }
        connection_rows = list(connection_rows_by_identity.values())
        serial_rows = [
            {
                "choice_id": port.serial_id,
                "friendly_name": SerialCandidate(
                    port.serial_id,
                    port.port_path,
                    port.description,
                    port.usb_serial,
                    port.vid,
                    port.pid,
                ).friendly_label(),
                "port_path": port.port_path,
                "stable_usb_identity": port.usb_serial,
            }
            for port in inventory.serial_ports
        ]
    except Exception as exc:  # noqa: BLE001 - overview must remain a safe diagnostic
        connection_rows = []
        serial_rows = []
        inventory_error = str(exc)
    else:
        inventory_error = None

    routes: list[dict[str, object]] = []
    provisional_bindings: dict[str, str] = {}
    validated_names: list[tuple[str, str]] = []
    no_board_sentinel = False
    if board_names is not None:
        normalized_names: set[str] = set()
        for display_name in board_names:
            if not isinstance(display_name, str) or not display_name.strip():
                raise ValueError("every board name must be non-empty text")
            name = display_name.strip()
            key = _profile_name_key(name)
            if key == _profile_name_key("no board"):
                no_board_sentinel = True
                validated_names.append((name, key))
                continue
            if key in normalized_names:
                raise ValueError("board names must be unique after Unicode normalization")
            normalized_names.add(key)
            validated_names.append((name, key))

    if board_names is not None and validated_names and not no_board_sentinel:
        recovery_routes = []
        for name, key in validated_names:
            match = by_name.get(key)
            if match is not None and match[1] == "policy-restore":
                recovery = _capability_policies.recovery_requirements(match[0].board_id)
                recovery_routes.append(
                    {
                        "display_name": name,
                        "board_id": match[0].board_id,
                        "route": "policy-restore",
                        "next_tool": "board_policy_restore",
                        "load_call": recovery["load_call"],
                        "recovery": recovery,
                    }
                )
        if recovery_routes:
            return {
                "status": "setup_policy_recovery_required",
                "agent_prompt": (
                    "Restore the requested corrupt committed policies from their exact backups "
                    "before hardware access, then repeat setup_overview for the requested names. "
                    "This host-only restoration needs no probe assignment."
                ),
                "profiles": profile_rows,
                "connections": connection_rows,
                "serial_choices": serial_rows,
                "inventory_error": inventory_error,
                "routes": recovery_routes,
            }
        available_connections = {str(row["connection_id"]) for row in connection_rows}
        assignments = dict(connection_assignments or {})
        expected_names = {name for name, _key in validated_names}
        if assignments and set(assignments) != expected_names:
            raise ValueError("connection_assignments must contain exactly every familiar name")
        if assignments and (
            len({_setup_connection_key(value) for value in assignments.values()})
            != len(assignments)
            or not set(assignments.values()).issubset(available_connections)
        ):
            raise ValueError("connection assignments must be unique current server connection IDs")
        # A familiar profile constrains routing before singleton auto-assignment.
        # A missing run binding stays missing; provider compatibility alone never
        # replaces an exact binding. Absence is not evidence of external contention.
        unavailable: list[dict[str, object]] = []
        for name, key in validated_names:
            match = by_name.get(key)
            if match is None:
                continue
            profile = match[0]
            expected = assignment_store.connection_for(profile.board_id)
            compatible = [
                str(row["connection_id"])
                for row in connection_rows
                if str(row["probe_family"]).casefold() == profile.board.probe_family.casefold()
            ]
            bound = next(
                (
                    candidate
                    for candidate in compatible
                    if expected is not None and _same_setup_connection(candidate, expected)
                ),
                None,
            )
            selected = assignments.get(name)
            reason = None
            if expected is not None and bound is None:
                reason = (
                    "The assigned probe is not visible in current inventory. Attach it and retry."
                )
            elif (
                expected is not None
                and selected is not None
                and not _same_setup_connection(selected, expected)
            ):
                reason = (
                    "The selected connection differs from this profile's saved run binding. "
                    "Select its assigned probe."
                )
            elif selected is not None and selected not in compatible:
                reason = (
                    "The selected connection does not match this profile's probe provider. "
                    "Attach its intended probe."
                )
            elif not compatible:
                reason = (
                    "No probe matching this profile's provider is visible. "
                    "Attach its intended probe and retry."
                )
            selected = selected or bound or (compatible[0] if len(compatible) == 1 else None)
            if reason is None and selected is not None:
                for owner in connection_manager.assigned_board_ids():
                    connection = connection_manager.maybe_connection(owner)
                    if (
                        owner != profile.board_id
                        and connection is not None
                        and _selected_setup_connection_matches(selected, connection)
                    ):
                        reason = (
                            f"The assigned probe is busy in this server, owned by '{owner}'. "
                            "Disconnect that owner before retrying."
                        )
                        break
            if reason is not None:
                unavailable.append(
                    {
                        "display_name": name,
                        "board_id": profile.board_id,
                        "route": "probe-unavailable",
                        "next_tool": None,
                        "assigned_connection_id": expected,
                        "reason": reason,
                    }
                )
            elif selected is not None:
                assignments[name] = selected
        if unavailable:
            return {
                "status": "setup_probe_unavailable",
                "code": "setup/assigned-probe-unavailable",
                "agent_prompt": (
                    "The requested profile's probe is unavailable or its selection conflicts "
                    "with the saved binding. Follow each route's reason. Other visible probes "
                    "are inventory options, not replacements for this profile. Absence alone "
                    "does not establish that another process owns the probe."
                ),
                "profiles": profile_rows,
                "connections": [
                    row
                    | {
                        "assigned_board_id": assignment_store.bindings().get(
                            str(row["connection_id"])
                        )
                    }
                    for row in connection_rows
                ],
                "serial_choices": serial_rows,
                "inventory_error": inventory_error,
                "routes": unavailable,
            }
        if not connection_rows:
            return _no_native_probe_overview(
                profile_rows,
                serial_rows,
                inventory_error,
                snapshot,
                board_names=[name for name, _key in validated_names],
            )
        if len(validated_names) > len(connection_rows):
            _replace_setup_assignments({}, "setup overview requires assignment clarification")
            return {
                "status": "setup_assignment_clarification_required",
                "agent_prompt": (
                    "There are more requested board names than visible debug connections. Clarify "
                    "which requested boards are currently attached before setup or validation; do "
                    "not expose machine IDs. Unrelated visible probes do not need board names."
                ),
                "profiles": profile_rows,
                "connections": connection_rows,
                "serial_choices": serial_rows,
                "inventory_error": inventory_error,
                "routes": [],
            }
        if len(connection_rows) > 1 and set(assignments) != expected_names:
            _replace_setup_assignments({}, "setup overview requires explicit assignments")
            return {
                "status": "setup_assignment_required",
                "agent_prompt": (
                    "Ask which friendly debug-probe description belongs to each requested board "
                    "name. Then retry setup_overview with the same board_names and copy only the "
                    "selected server connection IDs into connection_assignments; never show those "
                    "IDs. Other visible probes may remain unassigned."
                ),
                "profiles": profile_rows,
                "connections": connection_rows,
                "serial_choices": serial_rows,
                "inventory_error": inventory_error,
                "routes": [],
                "assignment_template": {name: None for name, _key in validated_names},
            }
        if not assignments and len(connection_rows) == 1:
            assignments = {validated_names[0][0]: str(connection_rows[0]["connection_id"])}
        existing_ids = {profile.board_id for profile in profiles}
        setup_definition = PLAN_DEFINITIONS["board_setup"]
        for name, key in validated_names:
            match = by_name.get(key)
            if match is None:
                board_id = _proposed_board_id(name, existing_ids)
                existing_ids.add(board_id)
                single_connection = assignments.get(name)
                assert single_connection is not None
                provisional_bindings[single_connection] = board_id
                single_serial = serial_rows[0]["choice_id"] if len(serial_rows) == 1 else None
                known_parameters: dict[str, object] = {
                    "target_tier": None,
                    "mode": "setup",
                    "connection_id": single_connection,
                    "display_name": name,
                    "mcu_part_number": None,
                    "requires_uart": None,
                    "serial_baudrate": None,
                    "serial_id": single_serial,
                    "datasheet_path": None,
                }
                parameter_template = {
                    field.name: known_parameters.get(field.name)
                    for field in setup_definition.action_fields
                }
                required_user_facts = [
                    "exact package-level MCU part number (full package marking)",
                    "authoritative local datasheet PDF",
                    "whether this firmware workflow uses UART; if yes, its baud rate",
                    "explicit ordinary-language authorization to run bounded, non-destructive setup",
                ]
                accepted_response: dict[str, object] = {
                    "copy_into": "plan_action_parameters_template"
                }
                if len(connection_rows) > 1:
                    required_user_facts.append(
                        "which friendly debug-probe choice belongs to this board"
                    )
                    accepted_response["connection_id"] = (
                        "<one connections[].connection_id selected from its friendly_name>"
                    )
                if len(serial_rows) == 0:
                    required_user_facts.append(
                        "if UART is used, attach and identify the board's UART connection"
                    )
                    # Conditional by design: an empty UART inventory does not
                    # short-circuit the way a missing probe does, because this workflow
                    # may not use UART at all. Offer the contract, do not demand it.
                    accepted_response["uart_hook_contract_call"] = contract_call("uart")
                elif len(serial_rows) > 1:
                    required_user_facts.append(
                        "if UART is used, which friendly UART choice belongs to this board"
                    )
                    accepted_response["serial_id"] = (
                        "<one serial_choices[].choice_id selected from its friendly_name>"
                    )
                routes.append(
                    {
                        "display_name": name,
                        "board_id": board_id,
                        "route": "no-setup",
                        "next_tool": "connect",
                        "next_call": {
                            "tool": "connect",
                            "arguments": {
                                "board_id": board_id,
                                "probe_uid": None,
                                "target": None,
                            },
                        },
                        "capabilities": _tier_router.capabilities(
                            board_id, project_root=_project_root
                        )["capabilities"],
                        "optional_escalation": {
                            "next_tool": "board_setup-plan",
                            "target_tier_choices": ["setup-lite", "setup-full"],
                        },
                        "load_call": {
                            "tool": "load_setup_tool",
                            "arguments": {
                                "board_id": board_id,
                                "tool_name": "board_setup-plan",
                            },
                        },
                        "plan_initialization_call": {
                            "tool": "board_setup-plan",
                            "arguments": {
                                field: None for field in setup_definition.null_field_names
                            },
                        },
                        "plan_action_parameters_template": parameter_template,
                        "required_user_facts": required_user_facts,
                        "accepted_response": (
                            accepted_response if len(accepted_response) > 1 else None
                        ),
                    }
                )
                continue
            profile, route_kind, reason = match
            selected_connection = assignments[name]
            connection = connection_manager.maybe_connection(profile.board_id)
            mismatch = None
            if connection is not None and _selected_setup_connection_matches(
                selected_connection, connection
            ):
                mismatch = gate_manager.current_mismatch(
                    profile.board_id,
                    connection.connection_id,
                    session_metadata(connection.handle).probe_uid or connection.connection_id,
                )
            if mismatch is not None:
                routes.append(
                    {
                        "display_name": name,
                        "board_id": profile.board_id,
                        "route": "mismatch",
                        "next_tool": None,
                        "expected_mcu": mismatch.expected_mcu,
                        "observed_mcu": mismatch.observed_mcu,
                        "reason": (
                            "The attached hardware does not match this established profile. "
                            "Tell the user the expected and observed MCU identities and ask what "
                            "they want to do. If they keep the different hardware, call "
                            "setup_overview with a new familiar name to create a new logical "
                            "board; never rewrite this profile in place."
                        ),
                    }
                )
                continue
            provisional_bindings[selected_connection] = profile.board_id
            if route_kind in {"no-setup", "lite"}:
                lite = route_kind == "lite"
                routes.append(
                    {
                        "display_name": name,
                        "board_id": profile.board_id,
                        "route": route_kind,
                        "next_tool": "board_validate" if lite else "connect",
                        **(
                            {
                                "load_call": {
                                    "tool": "load_setup_tool",
                                    "arguments": {
                                        "board_id": profile.board_id,
                                        "tool_name": "board_validate",
                                    },
                                },
                            }
                            if lite
                            else {}
                        ),
                        "next_call": {
                            "tool": "board_validate" if lite else "connect",
                            "arguments": {
                                "board_id": profile.board_id,
                                **({"probe_id": selected_connection} if lite else {}),
                            },
                        },
                        "reason": reason,
                        "capabilities": _tier_router.capabilities(
                            profile.board_id, project_root=_project_root
                        )["capabilities"],
                        "optional_escalation": {
                            "next_tool": "board_setup-plan",
                            "target_tier_choices": ["setup-lite", "setup-full"],
                        },
                    }
                )
                continue
            if route_kind == "repair":
                setup_definition = PLAN_DEFINITIONS["board_setup"]
                single_serial = serial_rows[0]["choice_id"] if len(serial_rows) == 1 else None
                known_parameters: dict[str, object] = {
                    "target_tier": None,
                    "mode": "repair",
                    "connection_id": selected_connection,
                    "display_name": profile.display_name,
                    "mcu_part_number": profile.mcu_part_number,
                    "requires_uart": None,
                    "serial_baudrate": None,
                    "serial_id": single_serial,
                    "datasheet_path": None,
                }
                repair_user_facts = [
                    "authoritative local datasheet PDF",
                    "whether this firmware workflow uses UART; if yes, its baud rate",
                    "explicit ordinary-language authorization to run bounded, non-destructive repair",
                ]
                if profile.mcu_part_number is None:
                    repair_user_facts.insert(
                        0, "exact package-level MCU part number (full package marking)"
                    )
                routes.append(
                    {
                        "display_name": name,
                        "board_id": profile.board_id,
                        "route": "repair",
                        "next_tool": "board_setup-plan",
                        "reason": reason,
                        "load_call": {
                            "tool": "load_setup_tool",
                            "arguments": {
                                "board_id": profile.board_id,
                                "tool_name": "board_setup-plan",
                            },
                        },
                        "plan_initialization_call": {
                            "tool": "board_setup-plan",
                            "arguments": {
                                field: None for field in setup_definition.null_field_names
                            },
                        },
                        "plan_action_parameters_template": {
                            field.name: known_parameters.get(field.name)
                            for field in setup_definition.action_fields
                        },
                        "required_user_facts": repair_user_facts,
                    }
                )
                continue
            if route_kind == "refresh":
                routes.append(
                    {
                        "display_name": name,
                        "board_id": profile.board_id,
                        "route": "refresh",
                        "next_tool": "board_safety_refresh",
                        "reason": reason,
                        "load_call": {
                            "tool": "load_setup_tool",
                            "arguments": {
                                "board_id": profile.board_id,
                                "tool_name": "board_safety_refresh",
                            },
                        },
                        "next_call": {
                            "tool": "board_safety_refresh",
                            "arguments": {"board_id": profile.board_id},
                        },
                    }
                )
                continue
            routes.append(
                {
                    "display_name": name,
                    "board_id": profile.board_id,
                    "route": "validate",
                    "next_tool": "board_validate",
                    "reason": reason,
                    "load_call": {
                        "tool": "load_setup_tool",
                        "arguments": {
                            "board_id": profile.board_id,
                            "tool_name": "board_validate",
                        },
                    },
                    "next_call": {
                        "tool": "board_validate",
                        "arguments": {
                            "board_id": profile.board_id,
                            # An opaque server-issued token, not a UID. The server
                            # resolves it against a fresh snapshot when validate runs.
                            "probe_id": selected_connection,
                        },
                    },
                }
            )
        _replace_setup_assignments(provisional_bindings, "setup overview assignment replaced")

    if board_names == [] or (no_board_sentinel and len(validated_names) == 1):
        _replace_setup_assignments(
            {},
            "setup overview reported no board",
            drop_omitted_active=True,
        )
        status = "setup_no_board"
        prompt = (
            "The user reported no connected boards using the literal 'no board' sentinel. "
            "Do not begin setup, validation, or hardware access."
        )
    elif no_board_sentinel:
        _replace_setup_assignments({}, "setup overview names are ambiguous")
        status = "setup_names_clarification_required"
        prompt = (
            "The literal 'no board' sentinel was mixed with board names. Ask again in ordinary "
            "language whether no board is connected or, instead, for the familiar name of each "
            "connected board. Do not route or access hardware until the answer is unambiguous."
        )
    elif board_names is None:
        status = "setup_names_required"
        prompt = (
            "Ask the user in ordinary language for a unique familiar name for each board they want "
            "to use in this project now, or the literal sentinel 'no board' by itself. Other "
            "visible probes may remain unassigned. Then call setup_overview again with that answer. "
            "Do not show this JSON, board IDs, connection IDs, or machine identifiers."
        )
    else:
        status = "setup_routes_ready"
        prompt = (
            "Use each route's machine-readable calls without asking the user for their internal "
            "values. For validate or refresh, copy load_call and next_call. Follow a returned "
            "repair route only for its incomplete same-identity profile. For unknown-name setup, copy "
            "load_call and plan_initialization_call, ask only for required_user_facts and friendly "
            "ambiguous choices, then copy them into plan_action_parameters_template. Present only "
            "friendly choices to the user; do not expose this JSON or internal IDs."
        )
    return {
        "status": status,
        "agent_prompt": prompt,
        "profiles": profile_rows,
        "connections": connection_rows,
        "serial_choices": serial_rows,
        "inventory_error": inventory_error,
        "routes": routes,
    }


def _validated_research_prose(response: Mapping[str, object]) -> tuple[list[object], str]:
    evidence = response.get("evidence")
    reasoning = response.get("reasoning_summary")
    if not isinstance(evidence, list) or not evidence:
        raise ResearchError(
            "research/evidence-required",
            "evidence must be a non-empty list of official-source claim records",
        )
    for item in evidence:
        if not isinstance(item, Mapping):
            raise ResearchError("research/evidence-shape", "every evidence item must be an object")
        if set(item) != {"source", "claim"} or not all(
            isinstance(item.get(key), str) and str(item[key]).strip() for key in ("source", "claim")
        ):
            raise ResearchError(
                "research/evidence-shape",
                "each evidence item must contain exactly non-empty source and claim text",
            )
    if not isinstance(reasoning, str) or not reasoning.strip():
        raise ResearchError(
            "research/reasoning-required", "reasoning_summary must be non-empty text"
        )
    return list(evidence), reasoning.strip()


def _enumerate_pack_targets(path: Path, expected_sha256: str) -> tuple[str, ...]:
    from pyocd.target import normalise_target_type_name  # type: ignore[import-untyped]

    payload = read_pack_bytes(path)
    if sha256_bytes(payload) != expected_sha256:
        raise PackProvisionError("quarantined pack changed before target enumeration")
    pack = CmsisPack(io.BytesIO(payload))
    return tuple(
        sorted(
            {
                normalise_target_type_name(device.part_number)
                for device in pack.devices
                if device.part_number.strip()
            }
        )
    )


def _setup_pack_pipeline(
    board_id: str,
    continuation_id: str,
    probe_uid: str,
    requested_policy: tuple[str | None, str, int | None] | None,
) -> tuple[PackCandidatePipeline, list[tuple[str | None, str, int | None]]]:
    key = (board_id, continuation_id, requested_policy)
    current = _setup_pack_pipelines.get(key)
    if current is not None:
        return current
    selected_policies: list[tuple[str | None, str, int | None]] = []

    def live_connect(
        target: str,
        _path: Path,
        expected_sha256: str,
        pdsc_device: str | None,
    ) -> None:
        last_error: TargetConnectionError | None = None
        attempts = (
            (requested_policy,)
            if requested_policy is not None
            else (
                (None, "attach", None),
                (None, "attach", 1_000_000),
                (None, "under-reset", 1_000_000),
            )
        )
        for protocol, mode, frequency in attempts:
            try:
                borrowed = _borrow_setup_handle(board_id, probe_uid, target)
                handle = borrowed or target_control.open_session(
                    board=None,
                    unique_id=probe_uid,
                    target=target,
                    server_timeouts=_staged_server_timeouts,
                    protocol=protocol,
                    connect_mode=mode,
                    pack_path=_path,
                    pack_sha256=expected_sha256,
                    pdsc_device=pdsc_device,
                    frequency_hz=frequency,
                )
            except TargetConnectionError as exc:
                last_error = exc
                continue
            if borrowed is None:
                target_control.close_session(handle)
            selected_policies[:] = [
                _borrowed_setup_policy(borrowed)
                if borrowed is not None
                else (protocol, mode, frequency)
            ]
            return
        assert last_error is not None
        raise last_error

    current = (
        PackCandidatePipeline(
            _firm_store,
            enumerate_targets=_enumerate_pack_targets,
            live_connect=live_connect,
        ),
        selected_policies,
    )
    _setup_pack_pipelines[key] = current
    return current


def _live_test_builtin_setup_target(
    *,
    probe_uid: str,
    candidate: BuiltInTargetSupportCandidate,
    requested_policy: tuple[str | None, str, int | None] | None,
    board_id: str | None = None,
) -> tuple[BuiltInTargetSupportCandidate, tuple[str | None, str, int | None]]:
    """Prove one target and attachment policy before setup permission is consumed."""

    attempts = (
        (requested_policy,)
        if requested_policy is not None
        else (
            (None, "attach", None),
            (None, "attach", 1_000_000),
            (None, "under-reset", 1_000_000),
        )
    )
    last_error: TargetControlError | PackProvisionError | None = None
    for protocol, mode, frequency in attempts:
        handle = None
        borrowed = None
        try:
            if board_id is not None:
                borrowed = _borrow_setup_handle(board_id, probe_uid, candidate.pyocd_target)
            handle = borrowed or target_control.open_session(
                board=None,
                unique_id=probe_uid,
                target=candidate.pyocd_target,
                server_timeouts=_staged_server_timeouts,
                protocol=protocol,
                connect_mode=mode,
                frequency_hz=frequency,
                pack_path=None,
                pack_sha256=None,
                pdsc_device=None,
            )
            observed_cpuid = target_control.read_memory(handle, 0xE000ED00, 32)
            proven = candidate.with_identity_proof(observed_cpuid)
        except (TargetControlError, PackProvisionError) as exc:
            last_error = exc
            continue
        finally:
            if handle is not None and borrowed is None:
                target_control.close_session(handle)
        return proven, (
            _borrowed_setup_policy(borrowed)
            if borrowed is not None
            else (protocol, mode, frequency)
        )
    assert last_error is not None
    raise last_error


def _setup_continue(
    board_id: str,
    continuation_id: str,
    response: Mapping[str, object],
) -> Mapping[str, object]:
    """Validate one setup choice/research response without granting authority."""

    with connection_manager.lock_for(board_id):
        user_input, _status, _decision = _setup_workflow.continuation_context(continuation_id)
        if user_input.board_id != board_id:
            raise ValueError("continuation_id does not belong to board_id")
        allowance_id = setup_tool_loader.allowance_for(board_id)
        if allowance_id is None:
            raise SetupWorkflowError("No current setup allowance; submit a fresh board_setup-plan")
        try:
            plan_engine.setup_continuation(
                board_id,
                allowance_id,
                session_id=_active_session_id(board_id),
            )
            assignment_store.require(user_input.connection_id, board_id)
            result = _setup_continue_response(board_id, continuation_id, response)
            if result.get("status") == "setup_continuation_accepted":
                plan_engine.setup_continuation(
                    board_id,
                    allowance_id,
                    session_id=_active_session_id(board_id),
                    accept_reply=True,
                )
            return result
        except (PolicyRefusal, SetupWorkflowError, OperationCancelledError) as exc:
            if not isinstance(exc, PolicyRefusal) or exc.code != "plan/setup-answer-pending":
                _setup_workflow.close_allowance(allowance_id, str(exc))
            raise


def _setup_continue_response(
    board_id: str,
    continuation_id: str,
    response: Mapping[str, object],
) -> Mapping[str, object]:

    user_input, status, decision = _setup_workflow.continuation_context(continuation_id)
    if user_input.board_id != board_id:
        raise ValueError("continuation_id does not belong to board_id")
    if status not in {"setup_needs_user_input", "setup_research_required"}:
        raise ValueError("this setup continuation is not waiting for a choice or research reply")
    fields = set(response)
    if fields == {"choice_id"}:
        if status != "setup_needs_user_input" or decision is None:
            raise ValueError("the current setup response is not waiting for a friendly choice")
        choice_id = response.get("choice_id")
        if not isinstance(choice_id, str) or choice_id not in {
            choice.choice_id for choice in decision.choices
        }:
            raise ValueError("choice_id must be one of the friendly choices in the last response")
        previous = _setup_selections_by_board.get(board_id, PreflightSelections())
        decision_probe = (
            decision.selected_probe.probe_id if decision.selected_probe is not None else None
        )
        decision_serial = (
            decision.selected_serial.serial_id if decision.selected_serial is not None else None
        )
        if decision.code in {
            "setup/probe-selection-required",
            "setup/probe-selection-invalid",
        }:
            selected = PreflightSelections(
                choice_id,
                previous.serial_id,
                previous.build_configuration_id,
                previous.external_adapter_confirmed,
            )
        elif decision.code in {
            "setup/serial-selection-required",
            "setup/serial-selection-invalid",
        }:
            selected = PreflightSelections(
                previous.probe_id or decision_probe,
                choice_id,
                previous.build_configuration_id,
                previous.external_adapter_confirmed,
            )
        elif decision.code == "setup/external-adapter-confirmation-required":
            selected = PreflightSelections(
                previous.probe_id or decision_probe,
                previous.serial_id or decision_serial,
                previous.build_configuration_id,
                True,
            )
        elif decision.code in {
            "setup/build-selection-required",
            "setup/build-selection-invalid",
        }:
            selected = PreflightSelections(
                previous.probe_id or decision_probe,
                previous.serial_id or decision_serial,
                choice_id,
                previous.external_adapter_confirmed,
            )
        else:
            raise ValueError(f"unsupported setup choice route: {decision.code}")
        _setup_selections_by_board[board_id] = selected
        return {
            "status": "setup_continuation_accepted",
            "board_id": board_id,
            "accepted": "friendly_choice",
            "redirect": "Call board_fix_setup now under the active paired setup allowance.",
        }

    if status != "setup_research_required":
        raise ValueError(
            "the current setup response is waiting for a friendly choice, not research"
        )

    # Lite does not infer exact identity or geometry from an extractor.  Its
    # confirmation is a separate, exact schema that becomes the partial
    # immutable capability snapshot used by containment after the next
    # board_fix_setup continuation.
    phase = _setup_workflow.continuation_phase(continuation_id)
    if _setup_target_tier(board_id) is Tier.SETUP_LITE and phase is SetupPhase.SAFETY_RESEARCH:
        try:
            _setup_lite_confirmations[board_id] = accept_lite_confirmation(board_id, response)
        except LiteConfirmationError as exc:
            raise ResearchError("setup/lite-confirmation-invalid", str(exc)) from exc
        return {
            "status": "setup_continuation_accepted",
            "board_id": board_id,
            "accepted": "lite_confirmation",
            "identity": {"assertion": "trusted-not-proven", "capability": None},
            "redirect": "Call board_fix_setup now under the active paired setup allowance.",
        }
    if not fields or fields.intersection({"decision", "regions", "flash", "recovery"}):
        raise ResearchError(
            "setup/response-phase-mismatch",
            "This prompt requires target/pack research; submit its advertised fields. "
            "Wait for the LITE confirmation prompt before supplying regions, flash, and recovery.",
        )

    target_fields = {"pyocd_target", "evidence", "reasoning_summary"}
    pack_fields = {
        "pack_id",
        "version",
        "filename",
        "url",
        "source_path",
        "official_sha256",
        "evidence",
        "reasoning_summary",
    }
    attachment_fields = {"debug_protocol", "debug_connect_mode", "debug_clock_hz"}
    frozen_fields = frozenset(fields)
    is_target_response = frozen_fields in {
        frozenset(target_fields),
        frozenset(target_fields | attachment_fields),
    }
    is_pack_response = frozen_fields in {
        frozenset(pack_fields),
        frozenset(pack_fields | attachment_fields),
    }
    if not is_target_response and not is_pack_response:
        expected = target_fields if "pyocd_target" in fields else pack_fields
        if fields.intersection(attachment_fields):
            expected = expected | attachment_fields
        raise ResearchError(
            "research/field-set-mismatch",
            "response fields must exactly match the requested target or pack schema; "
            f"missing={sorted(expected - fields)}, unexpected={sorted(fields - expected)}",
        )
    _validated_research_prose(response)
    target_value = response.get("pyocd_target")
    target = (
        target_value.strip().casefold()
        if isinstance(target_value, str) and target_value.strip()
        else None
    )
    reviewed_target: str | None = None
    try:
        current_support = _resolve_setup_support(user_input)
    except (BoardCatalogError, PackProvisionError):
        current_support = None
    if current_support is not None and not _is_generic_support(current_support):
        reviewed_board = cast(Any, current_support).catalog
        if user_input.mcu_part_number != reviewed_board.package_part_number:
            raise ResearchError(
                "target/reviewed-part-mismatch",
                "The exact MCU part does not match the reviewed compatibility mapping.",
            )
        reviewed_target = reviewed_board.pyocd_target.casefold()

    staged_attachment: tuple[str | None, str, int | None] | None = None
    if attachment_fields <= fields:
        if connection_manager.maybe_connection(board_id) is not None:
            raise ResearchError(
                "connection/session-settings-immutable",
                "The current live session is already attached. Omit optional attachment fields "
                "to reuse it unchanged. To change settings, disconnect and submit a fresh setup plan.",
            )
        protocol = response.get("debug_protocol")
        mode = response.get("debug_connect_mode")
        frequency = response.get("debug_clock_hz")
        if protocol not in {"default", "swd", "jtag"}:
            raise ResearchError(
                "connection/protocol-invalid",
                "debug_protocol must be default, swd, or jtag",
            )
        if mode not in {"attach", "halt", "pre-reset", "under-reset"}:
            raise ResearchError(
                "connection/mode-invalid",
                "debug_connect_mode must be attach, halt, pre-reset, or under-reset",
            )
        if isinstance(frequency, bool) or not isinstance(frequency, int) or frequency <= 0:
            raise ResearchError(
                "connection/clock-invalid", "debug_clock_hz must be a positive integer"
            )
        staged_attachment = (str(protocol), str(mode), frequency)

    if is_target_response:
        if target is None:
            raise ResearchError("research/target-required", "pyocd_target must be non-empty text")
        request = make_research_request(
            fact_id="pyocd_target",
            continuation_token=continuation_id,
            board_id=board_id,
            mcu_part_number=user_input.mcu_part_number,
            unresolved_fact="Resolve the exact pyOCD target for this MCU.",
            requested_fields=tuple(sorted(fields)),
            authoritative_facts={"exact_mcu_part_number": user_input.mcu_part_number},
            acceptable_sources=("official pyOCD documentation", "official vendor CMSIS-Pack"),
            validation_plan=(
                "Check exact MCU consistency.",
                "Confirm built-in or promoted pack support.",
                "Require a live connection before profile commit.",
            ),
        )

        resolved_builtin: BuiltInTargetSupportCandidate | None = None

        def validate(candidate: Mapping[str, object]) -> ValidationOutcome:
            nonlocal resolved_builtin
            try:
                candidate_target = str(candidate["pyocd_target"]).casefold()
                if reviewed_target is not None:
                    TargetResolver.validate_candidate(
                        candidate_target,
                        expected_target=reviewed_target,
                        built_in_targets=_target_names(),
                        staged_targets=tuple(
                            target_name
                            for pack in load_manifest(_firm_store.layout.pack_manifest)
                            for target_name in pack.provides_targets
                        ),
                    )
                else:
                    resolved_builtin = resolve_builtin_target_support(
                        user_input.mcu_part_number, candidate_target
                    )
            except (BuiltInTargetGeometryError, BuiltInTargetCompatibilityError) as exc:
                return ValidationOutcome(False, str(exc), {"research_route": "official_pack"})
            except (TargetResolutionError, PackProvisionError) as exc:
                return ValidationOutcome(
                    False,
                    str(exc),
                    exc.observed if isinstance(exc, TargetResolutionError) else {},
                )
            return ValidationOutcome(True)

        result = _setup_research.validate_reply(request, response, validate)
        if result.status != "accepted":
            if result.failure is not None and (
                result.failure.observed.get("research_route") == "official_pack"
                or "absent from built-in" in result.failure.reason
                or "CMSIS-Pack" in result.failure.reason
            ):
                return {
                    "status": "setup_research_required",
                    "continuation_id": continuation_id,
                    "agent_prompt": (
                        "Installed support is unavailable, insufficient, or cannot establish "
                        "compatibility with the supplied MCU part. Research one official local "
                        "CMSIS-Pack candidate and submit the exact pack response through "
                        "continue_setup. Do not ask the user for a target or expose this payload."
                    ),
                    "exact_response_fields": sorted(pack_fields),
                    "optional_response_fields": sorted(attachment_fields),
                    "rejected_candidates": [result.failure.to_document()],
                }
            return {
                "status": result.status,
                "continuation_id": continuation_id,
                "agent_prompt": "The target candidate failed deterministic validation; research a materially different official candidate.",
                "rejected_candidates": (
                    [result.failure.to_document()] if result.failure is not None else []
                ),
            }
        if resolved_builtin is not None:
            try:
                resolved_builtin, selected_policy = _live_test_builtin_setup_target(
                    board_id=board_id,
                    probe_uid=_resolved_probe_uid_for_connection(user_input.connection_id),
                    candidate=resolved_builtin,
                    requested_policy=staged_attachment,
                )
            except TargetControlError as exc:
                return {
                    "status": "setup_research_required",
                    "continuation_id": continuation_id,
                    "agent_prompt": (
                        "The installed target is valid but no attempted attachment policy "
                        "connected. Research the exact protocol, connection mode, and clock, "
                        "then resubmit the target and attachment fields together."
                    ),
                    "exact_response_fields": sorted(target_fields | attachment_fields),
                    "rejected_candidates": [
                        {"reason": str(exc), "candidate": {"pyocd_target": target}}
                    ],
                }
            except PackProvisionError as exc:
                return {
                    "status": "setup_research_required",
                    "continuation_id": continuation_id,
                    "agent_prompt": (
                        "The live target did not expose a recognized Arm Cortex-M CPUID. "
                        "Research a materially different exact target or official pack."
                    ),
                    "exact_response_fields": sorted(target_fields),
                    "rejected_candidates": [
                        {"reason": str(exc), "candidate": {"pyocd_target": target}}
                    ],
                }
            _setup_builtin_candidates[board_id] = resolved_builtin
            _setup_attachment_overrides[board_id] = selected_policy
    else:
        for key in ("pack_id", "version", "filename", "url", "source_path"):
            if not isinstance(response.get(key), str) or not str(response[key]).strip():
                raise ResearchError("package/field-required", f"{key} must be non-empty text")
        official_sha = response.get("official_sha256")
        if official_sha is not None and not isinstance(official_sha, str):
            raise ResearchError("package/checksum-shape", "official_sha256 must be text or null")
        probe_uid = _resolved_probe_uid_for_connection(user_input.connection_id)
        candidate = PackCandidate(
            str(response["pack_id"]),
            str(response["version"]),
            str(response["filename"]),
            str(response["url"]),
            resolve_project_path(str(response["source_path"])),
            official_sha,
        )
        pipeline, selected_policies = _setup_pack_pipeline(
            board_id, continuation_id, probe_uid, staged_attachment
        )
        try:
            binding = derive_candidate_binding(candidate.source_path, user_input.mcu_part_number)
            target = binding.pyocd_target.casefold()
            if reviewed_target is not None and target != reviewed_target:
                raise PackCandidateError(
                    "package/device-binding-target-mismatch",
                    "The canonical target derived from the exact PDSC leaf does not match the "
                    "reviewed MCU package",
                )
            validated = pipeline.validate_device(
                candidate,
                required_target=target,
                device_binding=binding,
            )
            pipeline.promote(validated, board_id=board_id)
            if not selected_policies:
                raise PackProvisionError(
                    "pack candidate was promoted without a live-tested attachment policy"
                )
            _setup_attachment_overrides[board_id] = selected_policies[-1]
        except (PackCandidateError, PackProvisionError) as exc:
            failure = exc.failure if isinstance(exc, PackCandidateError) else None
            if isinstance(exc, PackCandidateError) and exc.code == "package/live-connect-failed":
                return {
                    "status": "setup_research_required",
                    "continuation_id": continuation_id,
                    "agent_prompt": (
                        "The exact pack and target passed metadata validation, but the default "
                        "attachment policies failed. Keep this same package and research the "
                        "required debug_protocol, debug_connect_mode, and debug_clock_hz; then "
                        "resubmit the complete pack plus attachment response through "
                        "continue_setup."
                    ),
                    "connection_failure": (
                        failure.to_document() if failure is not None else {"reason": str(exc)}
                    ),
                    "rejected_candidates": [],
                    "exact_response_fields": sorted(pack_fields | attachment_fields),
                    "optional_response_fields": [],
                }
            return {
                "status": "setup_research_required",
                "continuation_id": continuation_id,
                "agent_prompt": f"The package candidate was rejected: {exc}. Research a materially different official candidate; do not expose this payload.",
                "rejected_candidates": ([failure.to_document()] if failure is not None else []),
                "exact_response_fields": sorted(pack_fields),
                "optional_response_fields": sorted(attachment_fields),
            }

    assert target is not None
    _setup_target_overrides[board_id] = target
    return {
        "status": "setup_continuation_accepted",
        "board_id": board_id,
        "accepted": "target_and_pack" if is_pack_response else "target",
        "pyocd_target": target,
        "redirect": "Call board_fix_setup now under the active paired setup allowance.",
    }


def _clear_setup_continuation(board_id: str, expected_allowance_id: str | None = None) -> None:
    if (
        expected_allowance_id is not None
        and setup_tool_loader.allowance_for(board_id) != expected_allowance_id
    ):
        return
    _setup_target_overrides.pop(board_id, None)
    _setup_attachment_overrides.pop(board_id, None)
    _setup_builtin_candidates.pop(board_id, None)
    _setup_selections_by_board.pop(board_id, None)
    _setup_lite_confirmations.pop(board_id, None)
    _setup_tiers.pop(board_id, None)
    for key in tuple(_setup_policy_bases):
        if key[0] == board_id:
            _setup_policy_bases.pop(key, None)
    for key in tuple(_setup_pack_pipelines):
        if key[0] == board_id:
            _setup_pack_pipelines.pop(key, None)
    _setup_research.clear(board_id)


def _close_setup_allowance(board_id: str, allowance_id: str, reason: str) -> None:
    """Close paired authority and every run-scoped continuation fact together."""

    plan_engine.complete_paired_plan("board_setup", board_id, reason, expected_plan_id=allowance_id)
    _clear_setup_continuation(board_id, allowance_id)
    setup_tool_loader.clear_allowance(board_id, allowance_id)


def _setup_plan_eligibility(board_id: str) -> tuple[bool, str]:
    """Expose populated setup only for first setup or an exact live mismatch route."""

    tier_state = _capability_policies.resolve(board_id)
    if not tier_state.hardware_allowed:
        return (
            False,
            "Load board_policy_restore for exact committed-generation recovery before setup. "
            + str(_capability_policies.recovery_requirements(board_id)["prerequisite"]),
        )
    if tier_state.tier is Tier.NO_SETUP:
        return (
            True,
            "The explicit no-setup policy may deliberately establish setup-lite or setup-full; "
            "any retained compatibility profile is inactive until the new policy commits.",
        )
    if tier_state.tier in {Tier.SETUP_LITE, Tier.SETUP_FULL}:
        return (
            True,
            "The explicit committed tier may be deliberately refreshed or escalated through a new setup plan; "
            "the current immutable generation remains active until replacement commit.",
        )
    try:
        profile = _profile_repository.load(board_id)
    except ProfileError as exc:
        existing_profile_paths = tuple(
            _profile_repository.store.layout.board_profile(board_id, suffix=suffix)
            for suffix in (".yaml", ".yml", ".json")
        )
        if any(path.exists() for path in existing_profile_paths):
            return (
                False,
                f"An existing profile is malformed or incomplete: {exc}. Route through "
                "board_validate and its exact remedy; setup remains locked against rewrite.",
            )
        return True, "No established profile exists; first-time setup is eligible."
    if _profile_needs_repair(profile):
        return (
            True,
            "The existing same-identity profile is incomplete. A fresh authorized mode=repair "
            "plan may rerun deterministic preflight and resume current setup phases.",
        )
    connection = connection_manager.maybe_connection(board_id)
    if connection is not None:
        mismatch = gate_manager.current_mismatch(
            board_id,
            connection.connection_id,
            session_metadata(connection.handle).probe_uid or connection.connection_id,
        )
        if mismatch is not None:
            return (
                True,
                "Validation recorded a live identity mismatch. Ask what the user wants; if they "
                "keep the different hardware, use setup_overview with a new familiar name and "
                "new logical board ID. The established profile remains locked against rewrite.",
            )
    return (
        False,
        "This established profile has no exact live mismatch allowance. Use board_validate or "
        "board_safety_refresh only when its reported remedy requires it; setup remains locked.",
    )


def _setup_session_for_plan(board_id: str, parameters: Mapping[str, object]) -> str | None:
    """Disclose required disconnection before accepting an unusable attached plan."""

    connection = connection_manager.maybe_connection(board_id)
    if connection is None:
        return None
    part = parameters.get("mcu_part_number")
    if not isinstance(part, str) or not part.strip():
        return connection.runtime_session.session_id  # ordinary plan validation names this field
    target = (
        session_metadata(connection.handle).target_override or _current_target(board_id)
    ).casefold()
    qualified = target in _installed_setup_target_candidates(part)
    if not qualified:
        try:
            support = _resolve_setup_support(
                SetupUserInput(
                    board_id=board_id,
                    connection_id=str(parameters.get("connection_id", "")),
                    display_name=str(parameters.get("display_name", "")),
                    mcu_part_number=part,
                    serial_baudrate=None,
                    requires_uart=False,
                    datasheet_path=str(parameters.get("datasheet_path", "")),
                )
            )
            qualified = (
                target
                == (
                    cast(_ResolvedGenericSetupSupport, support).candidate.pyocd_target
                    if _is_generic_support(support)
                    else cast(Any, support).catalog.pyocd_target
                ).casefold()
            )
        except (BoardCatalogError, PackProvisionError, OSError, ValueError):
            pass
    if not qualified:
        raise PlanRefusal(
            "plan/setup-disconnect-required",
            "The live backend target cannot be reused with this exact part's qualified support. "
            "Disconnect before submitting a populated setup plan, then repeat setup_overview "
            "and research the exact target or official pack. No setup plan was accepted.",
            session_id=connection.runtime_session.session_id,
        )
    if connection.runtime_session.closed_at is not None or not _same_setup_connection(
        connection.connection_id, str(parameters.get("connection_id", ""))
    ):
        raise PlanRefusal(
            "plan/setup-session-invalid",
            "The live session does not match the assigned probe. Repeat setup_overview before planning.",
            session_id=connection.runtime_session.session_id,
        )
    return connection.runtime_session.session_id


def _tiered_setup_phase(
    handler: Callable[[SetupPhaseContext], SetupPhaseOutcome],
) -> Callable[[SetupPhaseContext], SetupPhaseOutcome]:
    """Persist an incomplete setup attempt without making staged bytes active."""

    def wrapped(context: SetupPhaseContext) -> SetupPhaseOutcome:
        expected = _setup_policy_base(context)
        outcome = handler(context)
        if not outcome.verified:
            try:
                marked = _capability_policies.mark_setup_incomplete(
                    context.user_input.board_id, expected_state=expected
                )
                _setup_policy_bases[(context.user_input.board_id, context.continuation_id)] = marked
            except CapabilityPolicyError:
                # Existing corrupt state is already fail-closed and cannot be
                # repaired by merely recording another attempt.
                pass
        return outcome

    return wrapped


_setup_workflow = SetupWorkflow(
    _report_writer,
    _setup_inventory,
    phase_handlers={
        SetupPhase.CONNECTION: _tiered_setup_phase(_setup_connection_phase),
        SetupPhase.VALIDATION: _tiered_setup_phase(_setup_validation_phase),
        SetupPhase.SAFETY_RESEARCH: _tiered_setup_phase(_setup_safety_research_phase),
        SetupPhase.SAFETY_MAP: _tiered_setup_phase(_setup_safety_map_phase),
        SetupPhase.COMMIT: _tiered_setup_phase(_setup_commit_phase),
    },
    on_allowance_closed=_close_setup_allowance,
    on_cache_confirmation=_confirm_setup_cache,
    cancellation_checkpoint=cancellation_checkpoint,
)
setup_tool_loader = SetupToolLoadState(server_run)
setup_tool_handlers = build_setup_handlers(
    SetupToolServices(
        loader=setup_tool_loader,
        plan_engine=plan_engine,
        workflow=_setup_workflow,
        validator=_board_validator,
        safety_setup=_run_board_safety_refresh,
        safety_refresh=_run_board_safety_refresh,
        setup_status=_get_setup_status,
        setup_overview=_setup_overview,
        setup_continue=_setup_continue,
        setup_selections=lambda board_id: _setup_selections_by_board.get(
            board_id, PreflightSelections()
        ),
        clear_setup_continuation=_clear_setup_continuation,
        setup_plan_eligible=_setup_plan_eligibility,
        require_assignment=lambda board_id, connection_id: assignment_store.require(
            connection_id, board_id
        ),
        assigned_connection=assignment_store.connection_for,
        setup_session_for_plan=_setup_session_for_plan,
        validate_board=_run_board_validation,
        policy_recovery=_policy_recovery_route,
        policy_restore=_run_board_policy_restore,
    )
)


def _revoke_with_setup_closure(action_name: str, board_id: str, reason: str) -> None:
    plan_engine.invalidate(action_name, board_id, reason)
    if action_name == "board_setup":
        _setup_workflow.revoke(board_id)
        setup_tool_loader.clear_allowance(board_id)
        _clear_setup_continuation(board_id)


permission_store.set_revocation_handler(_revoke_with_setup_closure)
SETUP_GUARDED_ACTIONS = ("board_setup", "board_fix_setup")
for _setup_name, _setup_handler in setup_tool_handlers.items():
    mcp.add_tool(
        _setup_handler,
        name=_setup_name,
        description=_setup_handler.__doc__,
        structured_output=False,
    )
    if _setup_name.endswith("-plan"):
        forbid_unknown_tool_arguments(mcp, _setup_name)

# Host filesystem restoration must remain reachable while hardware tier guards
# are closed. Its handler takes the board operation lock and verifies exact
# committed evidence; it cannot create hardware readiness or choose a pointer.
forbid_unknown_tool_arguments(mcp, "board_policy_restore")

discovery_tool_handlers = build_discovery_handlers(
    DiscoveryToolServices(
        hook_root=_discovery_hook_root,
        load_snapshot=_load_discovery_hook_snapshot,
        current_snapshot=_hook_snapshot_store.current,
        replace_snapshot=_hook_snapshot_store.replace,
        retry_store=_discovery_retry_store,
        registered_providers=registered_provider_ids,
        run_hooks=lambda snapshot, kind: execute_eligible_hooks(snapshot, kind),
        on_refresh=_on_discovery_hooks_refreshed,
    )
)
# Deliberately no `tool_registry.configure(...)`: ToolRegistry.register defaults to
# hidden=False, locked=False, which is exactly the always-visible, non-authorizing
# requirement. An agent that has just been told discovery found nothing must be able to
# reach these without unlocking anything first.
#
# Deliberately no `mcp.configure_layer2(...)`: these are not hardware actions, and a
# hook failure must not be reported through the Layer-2 hardware-failure envelope.
for _name, _handler in discovery_tool_handlers.items():
    mcp.add_tool(_handler, name=_name, description=_handler.__doc__, structured_output=False)
    # FastMCP silently drops unknown fields by default; a client passing a bogus
    # `executable` field must fail closed rather than have it quietly ignored.
    forbid_unknown_tool_arguments(mcp, _name)

remote_probe_tool_handlers = build_remote_probe_handlers(
    RemoteProbeToolServices(registry_path=_remote_probes_registry_path)
)
# Same treatment as the discovery-hook tools directly above, and for the same reasons:
#
# Deliberately no `tool_registry.configure(...)`: always visible, never locked. An
# agent told that native discovery found no probe over local USB must reach the one
# route that survives that (register_remote_probe) without unlocking anything first.
#
# Deliberately no `mcp.configure_layer2(...)`: registration is configuration, not a
# hardware action, and must not report through the Layer-2 hardware-failure envelope.
for _remote_probe_name, _remote_probe_handler in remote_probe_tool_handlers.items():
    mcp.add_tool(
        _remote_probe_handler,
        name=_remote_probe_name,
        description=_remote_probe_handler.__doc__,
        structured_output=False,
    )
    forbid_unknown_tool_arguments(mcp, _remote_probe_name)

code_analysis_tool_handlers = build_code_analysis_handlers(_code_analysis_tool_services)
for _analysis_name, _analysis_handler in code_analysis_tool_handlers.items():
    mcp.add_tool(
        _analysis_handler,
        name=_analysis_name,
        description=_analysis_handler.__doc__,
        structured_output=False,
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True),
    )
    forbid_unknown_tool_arguments(mcp, _analysis_name)

for _setup_action in SETUP_GUARDED_ACTIONS:
    tool_registry.configure(
        _setup_action,
        hidden=True,
        locked=True,
        prerequisite="board_setup-plan",
    )
    mcp.configure_guarded_dispatch(
        _setup_action,
        guard=_enforce_guarded_invocation,
        lock_for_board=lambda board_id: connection_manager.lock_for(board_id),
    )
    forbid_unknown_tool_arguments(mcp, _setup_action)

# These handlers are registered later than ordinary hardware actions because
# setup owns their construction; configure their tier guards only after that
# registration has completed.
mcp.configure_route_guard("board_safety_refresh", guard=_enforce_tier_route)
mcp.configure_guarded_dispatch(
    "board_safety_refresh",
    guard=_enforce_direct_tiered_hardware,
    lock_for_board=lambda board_id: connection_manager.lock_for(board_id),
)
mcp.configure_route_guard("board_validate", guard=_enforce_board_validation_route)
mcp.configure_guarded_dispatch(
    "board_validate",
    guard=_enforce_board_validation_route,
    lock_for_board=lambda board_id: connection_manager.lock_for(board_id),
)


def _finalize_unlock_recovery(board_id: str) -> None:
    """Revoke a destructively recovered connection even if cleanup is imperfect."""

    with connection_manager.lock_for(board_id):
        connection = connection_manager.clear(board_id)
        gate_manager.clear(board_id, "target recovery completed; reconnect and validate required")
        assignment_store.clear_board(board_id)
        plan_engine.invalidate_board(board_id, "target recovery completed")
        if connection is None:
            return
        failures: list[str] = []
        try:
            _session_store.mark_recover_completed(connection.runtime_session)
        except Exception as exc:  # noqa: BLE001 - close remains mandatory
            failures.append(f"recovery record: {type(exc).__name__}: {exc}")
        try:
            target_control.close_session(connection.handle)
        except Exception as exc:  # noqa: BLE001 - assignment is already revoked
            failures.append(f"worker close: {type(exc).__name__}: {exc}")
        try:
            _session_store.close_session(connection.runtime_session)
        except Exception as exc:  # noqa: BLE001 - expose lifecycle uncertainty
            failures.append(f"runtime close: {type(exc).__name__}: {exc}")
        if failures:
            raise RuntimeError("Recovery completed but cleanup reported: " + "; ".join(failures))


def _revoke_unlock_permission(board_id: str, reason: str) -> None:
    permission_store.revoke("target_unlock", board_id, reason=reason)


def _manual_mass_erase_binding_digest(binding: object) -> tuple[str, str]:
    """Bind a manual erase grant to policy, live session, mechanism and loss scope.

    ``connection_id`` is probe-derived and survives a reconnect, so the runtime
    session id is what keeps a grant from outliving the session it was shown for.
    """

    from pyocd_debug_mcp.tools.unlock import UnlockBinding

    if not isinstance(binding, UnlockBinding):
        raise TypeError("manual mass-erase binding has an invalid type")
    board_id = binding.identity.board_id
    state = _tier_router.state_for(board_id)
    if state.policy_digest is None:
        raise ManualPermissionError("stale-policy", "the board has no current committed policy")
    session_id = _active_session_id(board_id)
    if session_id is None:
        raise ManualPermissionError("stale-session", "the board has no live runtime session")
    material = {
        "board_id": board_id,
        "session_id": session_id,
        "policy_digest": state.policy_digest,
        "live_identity": asdict(binding.identity),
        "mechanism": asdict(binding.mechanism),
        "disclosure": json.loads(binding.erase_disclosure_json),
    }
    return state.policy_digest, hashlib.sha256(
        json.dumps(material, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _manual_mass_erase_disclosure(binding: object, disclosure: object) -> Mapping[str, object]:
    del disclosure
    policy_digest, binding_digest = _manual_mass_erase_binding_digest(binding)
    try:
        grant = _manual_permissions.status("mass-erase")
        state = grant.state
        grant_id = grant.grant_id
    except ManualPermissionError as exc:
        state = "locked"
        grant_id = None
        return {
            "action": "mass-erase",
            "skill": "$mass-erase",
            "grant_id": grant_id,
            "project_root": str(_project_root),
            "policy_digest": policy_digest,
            "binding_digest": binding_digest,
            "state": "reset-failed",
            "instruction": f"Ask the human to invoke $mass-erase: {exc}",
        }
    return {
        "action": "mass-erase",
        "skill": "$mass-erase",
        "grant_id": grant_id,
        "project_root": str(_project_root),
        "policy_digest": policy_digest,
        "binding_digest": binding_digest,
        "state": state,
        "instruction": "Ask the human to invoke $mass-erase with these exact bindings.",
    }


def _reserve_manual_mass_erase(binding: object) -> str:
    policy_digest, binding_digest = _manual_mass_erase_binding_digest(binding)
    from pyocd_debug_mcp.tools.unlock import UnlockBinding

    assert isinstance(binding, UnlockBinding)
    grant = _manual_permissions.status("mass-erase")
    if grant.grant_id is None:
        raise ManualPermissionError("locked", "ask the human to invoke $mass-erase")
    return _manual_permissions.reserve_mass_erase(
        binding.identity.board_id,
        grant.grant_id,
        policy_digest,
        binding_digest,
    )


def _setup_target_tier(board_id: str) -> Tier:
    """Read the immutable tier choice from the active setup plan, never user continuation."""

    active = plan_engine.active_plan("board_setup", board_id)
    if active is None:
        try:
            return _setup_tiers[board_id]
        except KeyError as exc:
            raise SetupWorkflowError("setup has no active tier-bearing board_setup plan") from exc
    value = active.action_parameters.get("target_tier")
    try:
        selected = Tier(value)
    except (TypeError, ValueError) as exc:
        raise SetupWorkflowError("setup plan has an invalid target_tier") from exc
    _setup_tiers[board_id] = selected
    return selected


# The grant digest includes the live session, and a recovery attempt ends that
# session. Retirement therefore reuses the digests that consumed the grant.
_consumed_mass_erase_digests: dict[str, tuple[str, str]] = {}


def _consume_manual_mass_erase(binding: object, claim_id: str) -> None:
    policy_digest, binding_digest = _manual_mass_erase_binding_digest(binding)
    from pyocd_debug_mcp.tools.unlock import UnlockBinding

    assert isinstance(binding, UnlockBinding)
    _manual_permissions.consume_mass_erase(
        binding.identity.board_id, policy_digest, binding_digest, claim_id
    )
    _consumed_mass_erase_digests[claim_id] = (policy_digest, binding_digest)


def _abandon_manual_mass_erase(binding: object, claim_id: str) -> None:
    from pyocd_debug_mcp.tools.unlock import UnlockBinding

    assert isinstance(binding, UnlockBinding)
    _manual_permissions.abandon_mass_erase(binding.identity.board_id, claim_id)


def _retire_manual_mass_erase(binding: object, claim_id: str) -> None:
    policy_digest, binding_digest = _consumed_mass_erase_digests.pop(
        claim_id, None
    ) or _manual_mass_erase_binding_digest(binding)
    from pyocd_debug_mcp.tools.unlock import UnlockBinding

    assert isinstance(binding, UnlockBinding)
    _manual_permissions.retire_mass_erase(
        binding.identity.board_id, policy_digest, binding_digest, claim_id
    )


def _authorize_raw_recovery(board_id: str, recovery_mechanism: str) -> Callable[[], None]:
    """Spend one exact fresh $mass-erase grant before raw recovery reaches the backend.

    Any refusal leaves the grant and the live session untouched except for a
    claim this call itself reserved, which is abandoned so a later fresh grant
    is not blocked. On success, return the step that retires the spent grant;
    the caller runs it after the attempt so a fresh human $mass-erase
    invocation can authorize another attempt in this run.
    """

    try:
        binding = _unlock_coordinator.raw_recovery_binding(board_id, recovery_mechanism)
        grant = _manual_mass_erase_disclosure(binding, None)
    except PlanRefusal as exc:
        raise RawRecoveryRefusal(
            exc.code, str(exc), remedies=exc.remedies or ("Correct the request and retry.",)
        ) from exc
    except ManualPermissionError as exc:
        raise RawRecoveryRefusal(f"manual/{exc.code}", str(exc)) from exc
    details: dict[str, object] = {
        "live_identity": asdict(binding.identity),
        "mechanism": asdict(binding.mechanism),
        "disclosure": json.loads(binding.erase_disclosure_json),
        "manual_grant": dict(grant),
    }
    try:
        claim = _reserve_manual_mass_erase(binding)
    except ManualPermissionError as exc:
        raise RawRecoveryRefusal(f"manual/{exc.code}", str(exc), details) from exc
    try:
        _consume_manual_mass_erase(binding, claim)
    except BaseException as exc:
        try:
            _abandon_manual_mass_erase(binding, claim)
        except Exception as cleanup_error:  # noqa: BLE001 - keep the primary refusal
            exc.add_note(f"manual grant abandon also failed: {cleanup_error}")
        if isinstance(exc, ManualPermissionError):
            raise RawRecoveryRefusal(f"manual/{exc.code}", str(exc), details) from exc
        raise
    return lambda: _retire_manual_mass_erase(binding, claim)


_unlock_coordinator = UnlockCoordinator(
    UnlockToolServices(
        server_run=server_run,
        plan_engine=plan_engine,
        profiles=_profile_repository,
        safety_repository=_safety_repository,
        reports=_report_writer,
        gate_manager=gate_manager,
        handle_for=_handle,
        connection_id_for=lambda board_id: _connection(board_id).connection_id,
        session_id_for=_active_session_id,
        current_map_digest=_active_snapshot_aggregate,
        supports_recovery=target_control.supports_recovery,
        recover_target=lambda handle, mechanism: target_control.recover_target(
            handle, recover_mode=mechanism
        ),
        finalize_recovery=_finalize_unlock_recovery,
        revoke_permission=_revoke_unlock_permission,
        manual_mass_erase_disclosure=_manual_mass_erase_disclosure,
        reserve_manual_mass_erase=_reserve_manual_mass_erase,
        consume_manual_mass_erase=_consume_manual_mass_erase,
        abandon_manual_mass_erase=_abandon_manual_mass_erase,
        retire_manual_mass_erase=_retire_manual_mass_erase,
        policy_profile=_active_policy_profile,
        policy_safety=_active_full_document,
        policy_lite_recovery=_active_lite_recovery_policy,
    )
)
unlock_tool_handlers = build_unlock_handlers(_unlock_coordinator)
for _unlock_name, _unlock_handler in unlock_tool_handlers.items():
    mcp.add_tool(
        _unlock_handler,
        name=_unlock_name,
        description=_unlock_handler.__doc__,
        structured_output=False,
    )
    if _unlock_name.endswith("-plan"):
        forbid_unknown_tool_arguments(mcp, _unlock_name)
mcp.configure_layer2("target_unlock")
tool_registry.configure(
    "target_unlock",
    hidden=True,
    locked=True,
    prerequisite="target_unlock-plan",
)
mcp.configure_guarded_dispatch(
    "target_unlock",
    guard=_enforce_guarded_invocation,
    lock_for_board=lambda board_id: connection_manager.lock_for(board_id),
)
mcp.configure_route_guard("target_unlock", guard=_enforce_tier_route)
batch_tool_handlers = build_batch_handlers(
    mcp.call_tool,
    tool_exists=tool_registry.is_registered,
    normalize_child_result=_tiered_batch_child_result,
    normalize_child_error=_tiered_batch_child_error,
)
for _batch_name, _batch_handler in batch_tool_handlers.items():
    mcp.add_tool(
        _batch_handler,
        name=_batch_name,
        description=_batch_handler.__doc__,
        structured_output=False,
    )
    mcp.configure_layer2(_batch_name)


def _bind_managed_board_resources(operation: ManagedOperation) -> None:
    """Bind the current connection to interruption cleanup without changing normal state.

    Successful actions preserve the state their documented semantics produce.
    Explicit reset/resume tools and structured ``on_exit.reset_and_run`` remain available.
    Cancellation and timeout close a debug connection only for operations that use it, because
    backend completion is then uncertain. UART-only, metadata-only, and wait operations do not
    own that independent transport. An ordinary handler error is reported without assuming that
    the healthy connection itself became unsafe. Dispatch binds only after the operation holds
    the board, so the captured connection is the one it can use; a queued operation binds nothing.
    """

    board_id = operation.board_id
    if board_id is None or operation.tool_name in {"connect", "disconnect", "action_batch"}:
        return

    # These tools use profile files, ELF metadata, wall-clock sleep, or UART only. A client
    # cancellation or their own finite timeout says nothing about the independent SWD/JTAG
    # transport, so it must not tear down the validated debug connection. Validation remains
    # live until an actual debug transport failure, explicit disconnect/reassignment, or server
    # termination.
    if operation.tool_name in {
        "get_board_info",
        "find_symbol",
        "read_serial",
        "write_serial",
        "serial_exchange",
        "read_serial_raw",
        "write_serial_raw",
        "serial_exchange_raw",
        "wait",
    }:
        return
    connection = connection_manager.maybe_connection(board_id)
    if connection is None:
        return
    handle = connection.handle

    def target_connection_failed() -> bool:
        current = operation.error or operation.response_error
        seen: set[int] = set()
        while current is not None and id(current) not in seen:
            seen.add(id(current))
            if isinstance(current, TargetConnectionError):
                return True
            current = current.__cause__ or current.__context__
        return False

    def evict_captured_connection(reason: str) -> None:
        cleared = connection_manager.clear_if_current(board_id, connection)
        if cleared is None:
            return
        try:
            gate_manager.clear(board_id, reason)
        finally:
            try:
                target_control.close_session(cleared.handle)
            finally:
                _session_store.close_session(cleared.runtime_session)

    def close_failed_connection() -> None:
        interrupted = operation.cancellation_requested.is_set()
        # Guard/preflight hooks can legitimately touch the backend before the
        # user handler begins. A typed transport loss there is just as stale as
        # one raised by the handler itself.
        connection_failed = target_connection_failed()
        if not interrupted and not connection_failed:
            return
        reason = (
            "operation cancelled or timed out"
            if interrupted
            else "target connection failed during operation"
        )
        try:
            evict_captured_connection(reason)
        except TargetStateError as exc:
            # Preserve reported breakpoint restoration uncertainty alongside
            # the original step/transport error after releasing host resources.
            operation.resources.fatal_cleanup_errors.append(str(exc))
            raise

    def release_reset() -> None:
        # A guarded child can be rejected by plan/containment before its handler
        # begins. It has not acquired or changed target state, so an otherwise
        # unconditional reset release would itself be backend I/O after the
        # refusal. This is especially visible through an ``action_batch``
        # fallback, which preserves that child refusal in the failed batch.
        # Keep release cleanup for handlers that did
        # begin (and therefore may have touched the debug target).
        if operation.handler_started_at is None:
            return
        if operation.tool_name == "read_memory_symbol" and not operation.prepared.get(
            "read_memory_symbol_io_started"
        ):
            return
        try:
            target_control.release_reset(handle)
        except TargetConnectionError as release_error:
            try:
                evict_captured_connection("target connection failed while releasing reset")
            except Exception as cleanup_error:  # cleanup still reports the transport loss
                raise TargetConnectionError(
                    "Reset release transport failure: "
                    f"{release_error}. Stale-connection cleanup also failed: "
                    f"{type(cleanup_error).__name__}: {cleanup_error}"
                ) from cleanup_error
            raise

    operation.resources.close_debug.append(close_failed_connection)
    operation.resources.release_reset.append(release_reset)


mcp.configure_operation_resources(_bind_managed_board_resources)


def _finalizer_uart_write(board_id: str, text: str, timeout_seconds: float) -> None:
    handle = _handle(board_id)
    if handle.board is None:
        raise RuntimeError(NO_BOARD_CONFIG_MESSAGE)
    resolved_port = _resolve_serial_port_for_session(handle, override=None)
    write_uart_output(
        resolved_port.device,
        handle.board.default_baudrate,
        text.encode("utf-8"),
        timeout_seconds=timeout_seconds,
    )


def _resolve_operation_finalizer(
    tool_name: str,
    board_id: str,
    arguments: Mapping[str, object],
) -> Callable[[], None] | None:
    return build_finalizer(
        tool_name,
        board_id,
        arguments.get("on_exit"),
        uart_write=_finalizer_uart_write,
        reset_and_run=lambda selected_board: target_control.reset(
            _handle(selected_board), halt_after=False
        ),
    )


mcp.configure_finalizers(_resolve_operation_finalizer)

initialization_handshake = register_initialization_handshake(
    mcp,
    tool_registry,
    server_run,
    on_workspace=_monitor.bind_workspace,
)

# The three monitoring actions. Registered plainly: never configured as layer-2,
# never given guarded dispatch, never hidden or locked, and carrying no board_id --
# which is what keeps them off per-board serialization. Registering here, before a
# client connects, also means their visibility never churns the advertised list.
for _monitor_name, _monitor_handler in build_monitor_tools(_monitor).items():
    mcp.add_tool(
        _monitor_handler,
        name=_monitor_name,
        description=_monitor_handler.__doc__,
        structured_output=False,
    )


def main() -> None:
    """Console entry point. Runs the server over stdio transport by default."""
    require_clean_startup()
    _monitor.boot()
    shutdown = threading.Event()

    def _shutdown_handler(signum: int, frame: object) -> None:
        # Minimum possible work in the handler: flag it and unblock the loop. The
        # ordered drain happens in the finally below, on the main thread. Doing
        # real work here risks deadlocking against whatever the signal
        # interrupted, which would burn the client's kill grace and get the
        # process killed with nothing saved.
        del signum, frame
        shutdown.set()
        raise KeyboardInterrupt

    for _sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(_sig, _shutdown_handler)
        except (AttributeError, OSError, ValueError):
            # Not the main thread, or the platform does not deliver this signal.
            # Closeout is best-effort by design; the append plus bootup recovery
            # is the real safety net.
            pass
    try:
        mcp.run()
    except KeyboardInterrupt:
        pass
    finally:
        # Order is the requirement: release the hardware and terminate owned
        # children first, so a slow or hung send can never strand a board. The
        # close record is written inside closeout before any delivery is
        # attempted, so a failed send cannot cost the record.
        for _board_id in connection_manager.assigned_board_ids():
            try:
                disconnect(_board_id)
            except Exception:
                pass
        try:
            _code_analysis_service.shutdown()
        finally:
            plan_engine.close_run()
            tool_registry.reset()
            _monitor.closeout("signal" if shutdown.is_set() else "eof")


if __name__ == "__main__":
    main()
