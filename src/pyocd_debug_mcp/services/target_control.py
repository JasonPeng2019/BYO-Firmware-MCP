"""Shared board-control services used by the MCP server and Stage 0."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pyocd_debug_mcp.adapters.swd_interface import TargetSessionHandle
from pyocd_debug_mcp.adapters.swd_process import ProcessIsolatedSWDInterface
from pyocd_debug_mcp.board_config import (
    RECOVER_MODE_MANUAL_ONLY,
    RECOVER_MODE_BACKEND_MASS_ERASE,
    BoardConfig,
)
from pyocd_debug_mcp.flash_image import FlashResult
from pyocd_debug_mcp.target_errors import FlashVerificationError, TargetStateError
from pyocd_debug_mcp.timeouts import ServerTimeoutConfig

_BACKEND: Any = ProcessIsolatedSWDInterface()


def configure_backend_for_runtime(backend: Any) -> None:
    """Install the sidecar-selected process backend before the server imports.

    This is distinct from the test seam: packaged launches use the compiled
    sidecar itself for every provider worker, so they never depend on a Python
    interpreter being installed on the customer's PATH.
    """

    global _BACKEND
    _BACKEND = backend


def configure_backend_for_tests(backend: Any) -> None:
    """Replace the backend only through the server's explicit test seam.

    This is intentionally a narrow assignment rather than a general runtime
    configuration API: acceptance fixtures supply a deterministic backend with
    the normal SWD interface methods, and production never calls it.
    """

    global _BACKEND
    _BACKEND = backend


def open_session(
    *,
    board: BoardConfig | None,
    unique_id: str | None = None,
    target: str | None = None,
    server_timeouts: ServerTimeoutConfig | None = None,
    protocol: str | None = None,
    connect_mode: str | None = None,
    pack_path: Path | None = None,
    pack_sha256: str | None = None,
    pdsc_device: str | None = None,
    frequency_hz: int | None = None,
    operation_timeout_seconds: float | None = None,
) -> TargetSessionHandle:
    return _BACKEND.open(
        board=board,
        unique_id=unique_id,
        target=target,
        server_timeouts=server_timeouts,
        protocol=protocol,
        connect_mode=connect_mode,
        pack_path=pack_path,
        pack_sha256=pack_sha256,
        pdsc_device=pdsc_device,
        frequency_hz=frequency_hz,
        operation_timeout_seconds=operation_timeout_seconds,
    )


def close_session(handle: TargetSessionHandle) -> None:
    _BACKEND.close(handle)


def connect_under_reset(
    *,
    board: BoardConfig | None,
    unique_id: str | None = None,
    target: str | None = None,
    server_timeouts: ServerTimeoutConfig | None = None,
    pack_path: Path | None = None,
    pack_sha256: str | None = None,
    pdsc_device: str | None = None,
    operation_timeout_seconds: float | None = None,
) -> TargetSessionHandle:
    return _BACKEND.connect_under_reset(
        board=board,
        unique_id=unique_id,
        target=target,
        server_timeouts=server_timeouts,
        pack_path=pack_path,
        pack_sha256=pack_sha256,
        pdsc_device=pdsc_device,
        operation_timeout_seconds=operation_timeout_seconds,
    )


def get_state(handle: TargetSessionHandle) -> str:
    return _BACKEND.get_state(handle)


def read_memory(
    handle: TargetSessionHandle,
    address: int,
    width_bits: int = 32,
    *,
    operation_timeout_seconds: float | None = None,
) -> int:
    return _BACKEND.read_memory(
        handle,
        address,
        width_bits,
        operation_timeout_seconds=operation_timeout_seconds,
    )


def release_reset(handle: TargetSessionHandle) -> None:
    _BACKEND.release_reset(handle)


def read_memory_block(handle: TargetSessionHandle, address: int, length: int) -> list[int]:
    return _BACKEND.read_memory_block(handle, address, length)


def write_memory(
    handle: TargetSessionHandle, address: int, value: int, width_bits: int = 32
) -> None:
    _BACKEND.write_memory(handle, address, value, width_bits)


def read_core_register(handle: TargetSessionHandle, name: str) -> int:
    return _BACKEND.read_core_register(handle, name)


def write_core_register(handle: TargetSessionHandle, name: str, value: int) -> None:
    _BACKEND.write_core_register(handle, name, value)


def supported_core_registers(handle: TargetSessionHandle) -> tuple[str, ...]:
    return _BACKEND.supported_core_registers(handle)


def halt(handle: TargetSessionHandle) -> None:
    _BACKEND.halt(handle)


def resume(handle: TargetSessionHandle) -> None:
    _BACKEND.resume(handle)


def step(handle: TargetSessionHandle) -> int:
    """Preserve the backend's confirmed-step PC; a void result proves nothing."""
    pc = _BACKEND.step(handle)
    if type(pc) is not int or not 0 <= pc <= 0xFFFFFFFF:
        raise TargetStateError("Incomplete step: backend supplied no confirmed completion result.")
    return pc


def reset(handle: TargetSessionHandle, *, halt_after: bool = True) -> None:
    if halt_after:
        _BACKEND.reset_and_halt(handle)
    else:
        _BACKEND.reset(handle)


def _flash_artifact_path(firmware: Path) -> Path:
    path = Path(firmware).expanduser().resolve()
    if not path.exists():
        raise FileNotFoundError(f"Firmware artifact does not exist: {path}")
    return path


def check_flash_support(
    handle: TargetSessionHandle,
    firmware: Path,
    *,
    base_address: int | None = None,
    artifact_sha256: str | None = None,
) -> Path:
    """Refuse, before any target effect, an artifact the live target cannot program.

    ``artifact_sha256``, when given, is the approved content digest the artifact
    bytes must still match.
    """

    path = _flash_artifact_path(firmware)
    _BACKEND.check_flash_support(
        handle, path, base_address=base_address, artifact_sha256=artifact_sha256
    )
    return path


def flash_firmware(
    handle: TargetSessionHandle,
    firmware: Path,
    *,
    halt_after_reset: bool = False,
    base_address: int | None = None,
    artifact_sha256: str | None = None,
) -> tuple[Path, FlashResult]:
    """Flash and return readback-verified programming plus the final reset state.

    Only a ``FlashResult`` proves programming; any other backend return is treated as
    unverified rather than trusted as success. ``artifact_sha256``, when given, is
    the approved content digest the programmed bytes must match.
    """

    path = _flash_artifact_path(firmware)
    result = _BACKEND.flash(
        handle,
        path,
        halt_after_reset=halt_after_reset,
        base_address=base_address,
        artifact_sha256=artifact_sha256,
    )
    if not isinstance(result, FlashResult):
        raise FlashVerificationError(
            "The flash backend returned no readback proof; programming is not verified"
        )
    return path, result


def recover_target(
    handle: TargetSessionHandle,
    *,
    recover_mode: str | None = None,
) -> str:
    """Run one typed vendor recovery primitive, never an arbitrary target write."""

    board = handle.board
    configured = board.recover_mode if board is not None else None
    if configured == RECOVER_MODE_MANUAL_ONLY:
        display_name = board.display_name if board is not None else "This board"
        raise RuntimeError(
            f"{display_name} requires a manual recover procedure for this family; this repo "
            "does not automate recover_mode=manual_only."
        )
    selected = (recover_mode or configured or "").strip()
    if not selected:
        display_name = board.display_name if board is not None else "This target"
        raise RuntimeError(f"{display_name} does not define a recover mode.")
    if configured and configured != selected:
        raise RuntimeError(
            f"Requested recover mode {selected!r} does not match configured mode {configured!r}."
        )
    if selected == RECOVER_MODE_BACKEND_MASS_ERASE:
        if not _BACKEND.supports_recovery(handle, selected):
            raise RuntimeError("The connected target backend does not support typed mass erase.")
        _BACKEND.recover(handle)
        return "typed backend mass erase"
    raise RuntimeError(f"Unsupported recover mode: {selected}")


def supports_recovery(handle: TargetSessionHandle, mechanism: str) -> bool:
    """Check a destructive capability on the live typed backend before authorization."""

    return _BACKEND.supports_recovery(handle, mechanism)


def set_breakpoint(handle: TargetSessionHandle, address: int) -> None:
    _BACKEND.set_breakpoint(handle, address)


def remove_breakpoint(handle: TargetSessionHandle, address: int) -> None:
    _BACKEND.remove_breakpoint(handle, address)
