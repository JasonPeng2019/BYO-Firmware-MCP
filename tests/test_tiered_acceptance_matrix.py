"""AT05: exhaustive raw/safe matrix routing and full-tier refusal precedence."""

from __future__ import annotations

import json
import unittest

from pyocd_debug_mcp.capabilities.policy import (
    CapabilityPolicyError,
    CapabilityPolicyRepository,
    Tier,
)
from pyocd_debug_mcp.capabilities.routing import TierRouteRefusal, TierRouter

from tests.tiered_acceptance_support import (
    DeterministicTargetBackend,
    assert_refusal,
    confirmed_lite_policy,
    isolated_project,
    known_good_full_policy,
    public_call,
    public_text,
    tiered_test_server,
)


RAW_TO_SAFE = {
    "read_memory_raw": "read_memory_address",
    "write_memory_raw": "write_memory",
    "register_write_raw": "register_write",
    "write_cpu_register_raw": "write_cpu_register",
    "set_execution_state_raw": "set_execution_state",
    "set_breakpoint_raw": "set_breakpoint",
    "reset_and_halt_raw": "reset_and_halt",
    "flash_raw": "flash_application",
    "read_serial_raw": "read_serial",
    "write_serial_raw": "write_serial",
    "serial_exchange_raw": "serial_exchange",
    "target_unlock_raw": "target_unlock",
}
FULL_BOARD = "legacy_full"


class TieredMatrixAcceptanceTests(unittest.TestCase):
    """The central matrix must make the same decision for every raw family."""

    def setUp(self) -> None:
        self._project = isolated_project()
        self.root = self._project.__enter__()
        self.addCleanup(self._project.__exit__, None, None, None)
        self.repository = CapabilityPolicyRepository(self.root)
        self.router = TierRouter(self.repository)
        self.repository.resolve("raw_board")
        self.repository.commit(
            "lite_board",
            Tier.SETUP_LITE,
            map_snapshot=confirmed_lite_policy("lite_board"),
            evidence={"source": "confirmed"},
        )
        full_profile, full_map = known_good_full_policy()
        self.repository.commit(
            FULL_BOARD,
            Tier.SETUP_FULL,
            profile_snapshot=full_profile,
            map_snapshot=full_map,
            evidence={"identity": "exact"},
        )

    def test_corrupt_policy_refuses_both_raw_and_safe_before_any_other_guard(self) -> None:
        """AT05: damaged committed policy is never a fallback to raw capability."""

        corrupted = self.repository.board_root("corrupt_board")
        corrupted.mkdir(parents=True)
        (corrupted / "current.json").write_text("not-json", encoding="utf-8")
        for operation, method in (
            ("read_memory_raw", self.router.require_raw),
            ("read_memory_address", self.router.require_safe),
        ):
            with self.subTest(operation=operation), self.assertRaises(TierRouteRefusal) as raised:
                method(operation, "corrupt_board")
            self.assertEqual(raised.exception.code, "tier/corrupt-policy")

    def test_lost_setup_record_stays_blocked_until_its_exact_backup_is_restored(self) -> None:
        """A damaged committed record is repaired only from the backup its pointer names."""

        original = self.repository.resolve(FULL_BOARD)
        pointer = json.loads(self.repository.pointer_path(FULL_BOARD).read_text(encoding="utf-8"))
        generation = (
            self.repository.board_root(FULL_BOARD)
            / "generations"
            / f"{pointer['generation_id']}.json"
        )
        backup = self.root / "generation-backup.json"
        backup.write_bytes(generation.read_bytes())
        generation.unlink()

        with self.assertRaises(TierRouteRefusal) as raised:
            self.router.require_safe("read_memory_address", FULL_BOARD)
        self.assertEqual(raised.exception.code, "tier/corrupt-policy")
        needed = self.repository.recovery_requirements(FULL_BOARD)
        self.assertEqual(needed["generation_id"], pointer["generation_id"])
        self.assertEqual(needed["next_call"]["tool"], "board_policy_restore")

        altered = self.root / "altered-backup.json"
        altered.write_bytes(backup.read_bytes() + b" ")
        with self.assertRaises(CapabilityPolicyError):
            self.repository.restore_committed_generation(FULL_BOARD, str(altered))
        self.assertFalse(generation.exists())

        restored = self.repository.restore_committed_generation(FULL_BOARD, str(backup))
        self.assertEqual(restored, original)
        self.assertEqual(self.repository.resolve(FULL_BOARD), original)

    def test_public_restore_repairs_the_record_without_reviving_old_readiness(self) -> None:
        """The public repair route restores the exact record and demands fresh validation."""

        original = self.repository.resolve(FULL_BOARD)
        pointer = json.loads(self.repository.pointer_path(FULL_BOARD).read_text(encoding="utf-8"))
        generation = (
            self.repository.board_root(FULL_BOARD)
            / "generations"
            / f"{pointer['generation_id']}.json"
        )
        committed = generation.read_bytes()
        backup = self.root / "generation-backup.json"
        backup.write_bytes(committed)
        request = {"board_id": FULL_BOARD}

        with tiered_test_server(self.root) as server:
            fake = DeterministicTargetBackend()
            server.configure_tiered_test_seams(backend=fake, policy_repository=self.repository)
            handle = fake.open(board=None, unique_id="restore-probe", target="nrf52840")
            connection = server._promote_open_session(
                FULL_BOARD, handle, gate_reason="AT05 readiness before the record is lost"
            )
            try:
                server.gate_manager.stamp_validation(
                    board_id=FULL_BOARD,
                    connection_id=connection.connection_id,
                    probe_identity="restore-probe",
                    observed_mcu="nRF52840",
                    validation_run="validation-before-loss",
                    map_digest="map-before-loss",
                )
                # While the record is intact, this readiness admits a guarded read.
                server._require_layer0("read_memory_address", FULL_BOARD)

                generation.unlink()
                with self.assertRaisesRegex(Exception, "corrupt committed") as lost:
                    public_text(server, "read_memory_address", request)
                self.assertIn("board_policy_restore", str(lost.exception))

                load = {**request, "tool_name": "board_policy_restore"}
                loaded = json.loads(public_text(server, "load_setup_tool", load))
                self.assertEqual(loaded["status"], "setup_tool_loaded", loaded)
                self.assertEqual(loaded["recovery"]["generation_id"], pointer["generation_id"])

                restore = {**request, "generation_backup_path": str(backup)}
                restored = json.loads(public_text(server, "board_policy_restore", restore))
                self.assertEqual(restored["status"], "policy_restore_completed", restored)
                self.assertIs(restored["validation_required"], True)
                self.assertIs(restored["ready_for_code"], False)
                self.assertEqual(generation.read_bytes(), committed)
                self.assertEqual(self.repository.resolve(FULL_BOARD), original)

                # The readiness from before the loss no longer admits the same guarded read.
                self.assertIsNone(server.gate_manager.snapshot(FULL_BOARD))
                with self.assertRaisesRegex(Exception, "requires fresh validation") as stale:
                    server._require_layer0("read_memory_address", FULL_BOARD)
                self.assertEqual(stale.exception.code, "gate/validation-required")
            finally:
                server.disconnect(FULL_BOARD)

    def test_every_full_raw_tool_is_refused_by_the_public_mcp_dispatch_before_schema_or_io(
        self,
    ) -> None:
        """AT05: all matrix raw rows take the same public full-tier route.

        Only ``board_id`` is supplied deliberately.  Registry route guards must
        reject full-tier raw access before tool-specific parsing can turn one
        matrix row into a validation error (or, worse, touch a backend).
        """

        with tiered_test_server(self.root) as server:
            server.configure_tiered_test_seams(policy_repository=self.repository)
            for raw, safe in RAW_TO_SAFE.items():
                with self.subTest(raw=raw, safe=safe):
                    payload = public_call(server, raw, {"board_id": FULL_BOARD})
                    assert_refusal(self, payload, "tier/wrong-route", operation=raw)
                    self.assertEqual(payload["board_id"], FULL_BOARD, payload)
                    self.assertEqual(payload["tier"], "setup-full", payload)
                    self.assertIn(safe, payload["message"], payload)

    def test_every_safe_matrix_row_is_publicly_refused_in_no_setup_before_plan_or_schema(
        self,
    ) -> None:
        """AT05: no safe family may turn an absent policy into a plan/schema loophole."""

        with tiered_test_server(self.root) as server:
            server.configure_tiered_test_seams(policy_repository=self.repository)
            for raw, safe in RAW_TO_SAFE.items():
                with self.subTest(raw=raw, safe=safe):
                    # Safe tools retain their historical text-error transport,
                    # unlike frozen JSON raw refusals.  The public MCP call
                    # must nevertheless reach the tier guard before each
                    # tool's otherwise-required schema fields are examined.
                    import asyncio

                    with self.assertRaisesRegex(Exception, "no safety map") as raised:
                        asyncio.run(server.mcp.call_tool(safe, {"board_id": "raw_board"}))
                    self.assertIn("raw operation", str(raised.exception))

    def test_lower_tier_status_carries_the_build_helper_the_handshake_names(self) -> None:
        """The handshake sends every tier to get_setup_status.build_guidance to build."""

        with tiered_test_server(self.root) as server:
            server.configure_tiered_test_seams(policy_repository=self.repository)
            for board, tier in (("raw_board", "no-setup"), ("lite_board", "setup-lite")):
                with self.subTest(board=board):
                    request = {"board_id": board}
                    status = json.loads(public_text(server, "get_setup_status", request))
                    self.assertEqual(status["tier"], tier, status)
                    guidance = status["build_guidance"]
                    self.assertIn("--", guidance["general_build_helper"]["argv_template"])
                    self.assertEqual(
                        guidance["artifact_collection"]["tool"], "collect_build_artifacts"
                    )


if __name__ == "__main__":
    unittest.main()
