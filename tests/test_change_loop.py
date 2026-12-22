"""Routing, artifact selection, truthful flash state and recovery cleanup."""

from __future__ import annotations
import contextlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch
from pyocd_debug_mcp.adapters import swd_pyocd
from pyocd_debug_mcp.adapters.swd_interface import TargetSessionHandle
from pyocd_debug_mcp.adapters.swd_pyocd import PyOCDSWDInterface
from pyocd_debug_mcp.capabilities.policy import Tier
from pyocd_debug_mcp.flash_image import FlashImage, FlashResult, verify_flash_image
from pyocd_debug_mcp.kernel.operations import (
    FLASH_OPERATION_TIMEOUT_SECONDS,
    operation_timeout_seconds,
)
from pyocd_debug_mcp.services.connections import BoardNotConnectedError, ConnectionManager
from pyocd_debug_mcp import server
from pyocd_debug_mcp.services.session_runtime import ActionContext, SessionRecord, ToolOutcome
from pyocd_debug_mcp.target_errors import FlashVerificationError
from pyocd_debug_mcp.tools.flash import FlashToolServices, build_flash_handlers
from pyocd_debug_mcp.tools.raw import build_raw_handlers


class ChangeLoopSpecTests(unittest.TestCase):
    def _flash_application(self, backend_result: object) -> tuple[list[dict[str, object]], str]:
        """Run the flash tool over a backend that returns ``backend_result``."""

        root = Path("test-run")
        runtime = SessionRecord(
            "session",
            "profile-board",
            "connection",
            "probe",
            "fake",
            "now",
            root,
            root / "events",
            root / "summary",
        )
        events: list[dict[str, object]] = []
        request = SimpleNamespace(
            artifact_path=Path("firmware.elf"),
            identity=SimpleNamespace(
                sha256="digest", as_log_fields=lambda: {"artifact_sha256": "digest"}
            ),
        )
        services = FlashToolServices(
            runtime_for=lambda _board: runtime,
            active_session_id=lambda _board: "session",
            duration_ms=lambda _started: 1,
            record_event=lambda *_args, **kwargs: events.append(kwargs),
            format_refusal=lambda refusal, **_kwargs: str(refusal),
            action_context=lambda tool, board: ActionContext("test", tool, board),
            maybe_handle_for=lambda _board: None,
            handle_for=lambda _board: object(),
            resolve_request=lambda *_args: request,
            flash_target=lambda *_args: (Path("firmware.elf"), backend_result),
            error_code=lambda _exc: "flash/backend",
        )
        handler = build_flash_handlers(services)["flash_application"]
        return events, handler("profile-board", "firmware.elf")

    def test_cl003_flash_tool_logs_and_explains_unconfirmed_state_without_running_claim(
        self,
    ) -> None:
        # Programming is proven by readback; only the final reset is unconfirmed.
        verified = FlashResult(((0x0800_0000, 0x0800_0004),), "reset_state_unconfirmed")
        events, reply = self._flash_application(verified)

        self.assertIn("reset state is unconfirmed", reply)
        self.assertIn("reconnect and check target state", reply)
        self.assertNotIn("target left running", reply)
        self.assertEqual(events[-1]["outcome_kind"], ToolOutcome.SUCCESS)
        self.assertEqual(
            events[-1]["details"],
            {
                "programming": verified.programming_summary(),
                "target_state": "reset_state_unconfirmed",
                "safety_map_checked": True,
            },
        )

    def test_cl003_flash_that_does_not_read_back_is_reported_as_failed(self) -> None:
        image = FlashImage(((0x0800_0000, b"\x01\x02\x03\x04"),))
        # The chip still reads as erased, so programming is not verified.
        with self.assertRaisesRegex(FlashVerificationError, "expected 0x01, read 0xFF"):
            verify_flash_image(image, lambda _address, size: [0xFF] * size)
        verify_flash_image(image, lambda _address, size: [1, 2, 3, 4][:size])

        # A backend reply without readback proof is a failed flash, never a success.
        with self.assertRaises(FlashVerificationError):
            self._flash_application("running")

    def test_cl003_real_adapter_fails_a_flash_that_does_not_read_back(self) -> None:
        data = b"\x01\x02\x03\x04"
        flash_region = SimpleNamespace(
            is_flash=True, flash=SimpleNamespace(is_valid=True), end=0x0800_FFFF
        )
        target = Mock()
        target.memory_map = SimpleNamespace(get_region_for_address=lambda *_: flash_region)
        target.get_state.return_value = SimpleNamespace(name="RUNNING")
        session = SimpleNamespace(target=target)
        handle = TargetSessionHandle(session, None, "probe", "route", None)
        with (
            tempfile.TemporaryDirectory() as project,
            patch.object(swd_pyocd, "_backend_stdout_to_stderr", contextlib.nullcontext),
            patch.object(swd_pyocd, "FileProgrammer") as programmer,
        ):
            firmware = Path(project, "app.bin")
            firmware.write_bytes(data)

            def flash() -> FlashResult:
                return PyOCDSWDInterface().flash(
                    handle, firmware, halt_after_reset=False, base_address=0x0800_0000
                )

            # The programmer returns normally, but the chip still reads as erased.
            target.read_memory_block8.side_effect = lambda _address, size: [0xFF] * size
            with self.assertRaisesRegex(FlashVerificationError, "expected 0x01, read 0xFF"):
                flash()
            programmer.return_value.program.assert_called_once()
            # Readback failed, so the adapter stopped before the final reset.
            self.assertEqual(
                target.mock_calls,
                [call.reset_and_halt(), call.read_memory_block8(0x0800_0000, 4)],
            )

            # The same flash is reported as verified once the chip reads back the artifact.
            target.read_memory_block8.side_effect = lambda _address, size: list(data[:size])
            self.assertEqual(flash(), FlashResult(((0x0800_0000, 0x0800_0004),), "running"))

    def test_cl003_project_relative_firmware_gets_its_disclosed_time_budget(self) -> None:
        with tempfile.TemporaryDirectory() as project:
            image = Path(project, "large.bin")
            image.write_bytes(bytes(512 * 1024))
            base = {"base_address": "0x08000000"}
            absolute = operation_timeout_seconds(
                "flash_application", {**base, "artifact": str(image)}
            )
            raw_absolute = operation_timeout_seconds("flash_raw", {**base, "artifact": str(image)})
            # The installed server does not run in the project folder.
            with patch.dict(os.environ, {"BYO_MCP_ARTIFACT_ROOT": project}):
                relative = operation_timeout_seconds(
                    "flash_application", {**base, "artifact": "large.bin"}
                )
                raw_relative = operation_timeout_seconds(
                    "flash_raw", {**base, "artifact": "large.bin"}
                )

        self.assertGreater(absolute, FLASH_OPERATION_TIMEOUT_SECONDS)
        self.assertEqual(relative, absolute)
        self.assertGreater(raw_absolute, FLASH_OPERATION_TIMEOUT_SECONDS)
        self.assertEqual(raw_relative, raw_absolute)

    def test_cl003_raw_flash_takes_a_relative_artifact_from_the_project(self) -> None:
        proof = FlashResult(((0x0800_0000, 0x0800_0004),), "running")
        router = SimpleNamespace(
            state_for=lambda _board: SimpleNamespace(tier=Tier.NO_SETUP),
            require_raw=lambda *_args, **_kwargs: None,
            raw_error_warning=lambda *_args, **_kwargs: None,
        )
        services = SimpleNamespace(
            router=router,
            global_stop=lambda: None,
            handle_for=lambda _board: object(),
            flash=lambda _handle, path, _base: (path, proof),
        )
        flash_raw = build_raw_handlers(services)["flash_raw"]
        with tempfile.TemporaryDirectory() as project:
            image = Path(project, "app.bin")
            image.write_bytes(b"\x01\x02\x03\x04")
            expected = str(image.resolve())
            # The installed server does not run in the project folder.
            with patch.dict(os.environ, {"BYO_MCP_ARTIFACT_ROOT": project}):
                answer = json.loads(flash_raw("board", "app.bin", "0x08000000"))

        self.assertEqual(answer["status"], "ok", answer)
        self.assertEqual(answer["result"]["artifact"], expected)


class RecoveryCleanupRegressionTests(unittest.TestCase):
    def test_successful_recovery_closes_both_resources_and_requires_fresh_connection(self) -> None:
        manager = ConnectionManager()
        handle = TargetSessionHandle(None, None, "probe", "route", None)
        root = Path("test-run")
        runtime = SessionRecord(
            "session",
            "board",
            "connection",
            "probe",
            "route",
            "now",
            root,
            root / "events",
            root / "summary",
        )
        manager.assign("board", handle, runtime)
        gate = Mock()
        assignments = Mock()
        plans = Mock()
        sessions = Mock()

        with (
            patch.object(server, "connection_manager", manager),
            patch.object(server, "gate_manager", gate),
            patch.object(server, "assignment_store", assignments),
            patch.object(server, "plan_engine", plans),
            patch.object(server, "_session_store", sessions),
            patch.object(server.target_control, "close_session") as close_target,
        ):
            server._finalize_unlock_recovery("board")

        with self.assertRaises(BoardNotConnectedError):
            manager.handle_for("board")
        close_target.assert_called_once_with(handle)
        sessions.mark_recover_completed.assert_called_once_with(runtime)
        sessions.close_session.assert_called_once_with(runtime)
        gate.clear.assert_called_once_with(
            "board", "target recovery completed; reconnect and validate required"
        )
        assignments.clear_board.assert_called_once_with("board")
        plans.invalidate_board.assert_called_once_with("board", "target recovery completed")
