"""AT06: setup-lite keeps operator-confirmed evidence partial, persistent, and honest."""

from __future__ import annotations

import asyncio
from dataclasses import replace
import hashlib
import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from pyocd_debug_mcp.adapters.swd_interface import session_metadata
from pyocd_debug_mcp.capabilities.policy import CapabilityPolicyRepository, Tier
from pyocd_debug_mcp.hardware_inventory import snapshot_from_validation_inventory
from pyocd_debug_mcp.probe_inventory import registered_provider_ids
from pyocd_debug_mcp.setup_flow.preflight import PreflightInventory, ProbeCandidate
from pyocd_debug_mcp.setup_flow.validate import ValidationInventory, ValidationProbe

from tests.tiered_acceptance_support import (
    DeterministicTargetBackend,
    assert_lite_raw_warning,
    confirmed_lite_policy,
    fixture,
    isolated_project,
    public_call,
    public_text,
    tiered_test_server,
)

import pytest


BOARD = "lite_board"
_PROBE_UID = "LITE-ACCEPTANCE-PROBE"
_PROBE_PROVIDER = "cmsisdap"


def _batch_payload(text: str) -> dict[str, object]:
    """Decode the public batch body while retaining its human safe-exit reminder."""

    payload = json.loads(text.split("\n", 1)[0])
    if not isinstance(payload, dict):
        raise AssertionError(f"batch response must be an object: {payload!r}")
    return payload


def _child_setup_response(batch: dict[str, object]) -> dict[str, object]:
    """Extract the JSON setup result returned by the public one-child fallback."""

    completed = batch.get("completed")
    if batch.get("status") in {"batch_failed", "batch_pending"}:
        if completed != []:
            raise AssertionError(f"stopped setup must have no successful prefix: {batch!r}")
        child = batch.get("failure")
    elif isinstance(completed, list) and len(completed) == 1:
        child = completed[0]
    else:
        raise AssertionError(f"setup fallback did not run exactly one child: {batch!r}")
    if not isinstance(child, dict) or child.get("tool_name") not in {
        "board_setup",
        "board_fix_setup",
    }:
        raise AssertionError(f"unexpected setup fallback child: {child!r}")
    result = child.get("result")
    # The nested MCP dispatcher serializes its FastMCP text content rather
    # than flattening it.  Both shapes are public batch output forms.
    if isinstance(result, list) and len(result) == 1 and isinstance(result[0], dict):
        result = result[0].get("text")
    if not isinstance(result, str):
        raise AssertionError(f"setup child did not return JSON text: {child!r}")
    payload = json.loads(result)
    if not isinstance(payload, dict):
        raise AssertionError(f"setup child response must be an object: {payload!r}")
    return payload


def _phase_codes(response: dict[str, object]) -> set[str]:
    observed = response.get("observed")
    records = observed.get("phase_records") if isinstance(observed, dict) else None
    if not isinstance(records, list):
        return set()
    return {
        str(record["code"])
        for record in records
        if isinstance(record, dict) and isinstance(record.get("code"), str)
    }


def _minimal_local_pdf(root: Path, name: str) -> Path:
    """Make local evidence bytes only; this is not a profile/map authority fixture."""

    path = root / name
    path.write_bytes(b"%PDF-1.4\n% tiered acceptance local datasheet\n")
    return path


def _setup_inventory() -> SimpleNamespace:
    """One stable synthetic probe inventory, consumed through public setup_overview."""

    inventory = ValidationInventory(
        probes=(
            ValidationProbe(
                _PROBE_UID,
                "Tiered acceptance CMSIS-DAP",
                _PROBE_PROVIDER,
                _PROBE_UID,
            ),
        )
    )
    snapshot = snapshot_from_validation_inventory(inventory)
    return SimpleNamespace(
        snapshot=lambda: snapshot,
        validation_inventory=lambda: inventory,
    )


def _ready_setup_preflight() -> PreflightInventory:
    """A server-selected exact target with intentionally absent support authority.

    The visible overview remains responsible for assigning the probe.  This
    deterministic dependency merely prevents a target-research branch from
    obscuring the tier-specific connection prerequisite under test.
    """

    return PreflightInventory(
        probes=(
            ProbeCandidate(
                _PROBE_UID,
                "Tiered acceptance CMSIS-DAP",
                _PROBE_PROVIDER,
                _PROBE_UID,
            ),
        ),
        built_in_targets=("nrf52840",),
        exact_detected_targets=("nrf52840",),
    )


def _accepted_setup_plan(
    testcase: unittest.TestCase,
    server: object,
    *,
    display_name: str,
    target_tier: str,
    datasheet: Path,
    mcu_part_number: str = "NO-PACK-PART",
) -> tuple[str, dict[str, object], dict[str, object]]:
    """Walk the visible overview/load/plan protocol and return its exact fallback."""

    overview = json.loads(public_text(server, "setup_overview", {"board_names": [display_name]}))
    testcase.assertEqual(overview["status"], "setup_routes_ready")
    routes = overview.get("routes")
    testcase.assertIsInstance(routes, list)
    testcase.assertEqual(len(routes), 1)
    route = routes[0]
    testcase.assertIsInstance(route, dict)
    board_id = route.get("board_id")
    template = route.get("plan_action_parameters_template")
    testcase.assertIsInstance(board_id, str)
    testcase.assertIsInstance(template, dict)
    assert isinstance(board_id, str)
    assert isinstance(template, dict)

    loaded = json.loads(
        public_text(
            server,
            "load_setup_tool",
            {"board_id": board_id, "tool_name": "board_setup-plan"},
        )
    )
    testcase.assertEqual(loaded["status"], "setup_tool_loaded")
    # The all-NULL initialisation is intentionally routed through MCP even
    # though it returns operator-facing text rather than a JSON data envelope.
    public_text(
        server,
        "board_setup-plan",
        {
            "board_id": None,
            "hypothesis": None,
            "strategy": None,
            "hypothesis_made": None,
            "strategy_evaluated": None,
            "expected_fail_return": None,
            "expected_success_return": None,
            "max_calls": None,
            "max_calls_buffer": None,
            "action_parameters": None,
            "user_permission": None,
        },
    )
    action = {
        **template,
        "target_tier": target_tier,
        "mcu_part_number": mcu_part_number,
        "requires_uart": False,
        "serial_baudrate": None,
        "serial_id": None,
        "datasheet_path": str(datasheet),
    }
    accepted = json.loads(
        public_text(
            server,
            "board_setup-plan",
            {
                "board_id": board_id,
                "hypothesis": (
                    "The local datasheet and the operator-confirmed containment facts are "
                    "sufficient for the requested setup-lite policy."
                ),
                "strategy": (
                    "Run the one bounded setup attempt, preserve its exact continuation, "
                    "and use the paired repair only after the server accepts confirmation."
                ),
                "hypothesis_made": True,
                "strategy_evaluated": True,
                "expected_fail_return": (
                    "setup-full reports the missing verified device-support prerequisite"
                ),
                "expected_success_return": "setup-lite commits only confirmed local geometry",
                "max_calls": 1,
                "max_calls_buffer": 0,
                "action_parameters": action,
                "user_permission": "one-time",
            },
        )
    )
    testcase.assertEqual(accepted["status"], "plan_accepted")
    fallback = accepted.get("stable_client_fallback")
    testcase.assertIsInstance(fallback, dict)
    assert isinstance(fallback, dict)
    testcase.assertEqual(fallback.get("tool_name"), "action_batch")
    return board_id, action, accepted


class TieredLiteEvidenceAcceptanceTests(unittest.TestCase):
    @pytest.mark.mvp
    def test_public_lite_safe_memory_remains_plan_gated_while_raw_is_warned(self) -> None:
        """AT06: partial map evidence cannot silently satisfy a safe-operation prerequisite."""

        with isolated_project() as root, tiered_test_server(root) as server:
            confirmation = fixture("lite_confirmation.json")
            policies = CapabilityPolicyRepository(root)
            policies.commit(
                BOARD,
                Tier.SETUP_LITE,
                map_snapshot={
                    "board_id": BOARD,
                    "regions": confirmation["regions"],
                    "flash": confirmation["flash"],
                },
                evidence={"confirmed_regions": confirmation["regions"]},
            )
            backend = DeterministicTargetBackend()
            server.configure_tiered_test_seams(
                backend=backend,
                auto_target_resolver=lambda _board: "nrf52840",
                policy_repository=policies,
            )
            handle = backend.open(board=None, unique_id="lite-probe", target="nrf52840")
            server._promote_open_session(BOARD, handle, gate_reason="acceptance fixture")
            try:
                for address in (0x20000000, 0x00000000):
                    with self.subTest(address=hex(address)):
                        raw = public_call(
                            server,
                            "read_memory_raw",
                            {"board_id": BOARD, "address": address},
                        )
                        self.assertEqual(raw["status"], "ok")
                        assert_lite_raw_warning(self, raw, "read_memory_raw")
                before_safe = list(backend.calls)
                with self.assertRaisesRegex(Exception, "read_memory_address-plan"):
                    asyncio.run(
                        server.mcp.call_tool(
                            "read_memory_address",
                            {"board_id": BOARD, "address": 0x20000000},
                        )
                    )
                self.assertEqual(
                    [call for call in backend.calls if call[0] == "read_memory"],
                    [call for call in before_safe if call[0] == "read_memory"],
                    "safe route must not reach a target before its public plan prerequisite",
                )
                guide = {
                    "board_id": None,
                    "hypothesis": None,
                    "strategy": None,
                    "hypothesis_made": None,
                    "strategy_evaluated": None,
                    "expected_fail_return": None,
                    "expected_success_return": None,
                    "max_calls": None,
                    "max_calls_buffer": None,
                    "action_parameters": None,
                    "user_permission": None,
                }
                public_text(server, "read_memory_address-plan", guide)

                def read_once(address: int) -> dict[str, object]:
                    accepted = json.loads(
                        public_text(
                            server,
                            "read_memory_address-plan",
                            {
                                "board_id": BOARD,
                                "hypothesis": "The requested word belongs to the confirmed map.",
                                "strategy": "Read exactly one 32-bit word through the returned fallback.",
                                "hypothesis_made": True,
                                "strategy_evaluated": True,
                                "expected_fail_return": "The server reports containment refusal.",
                                "expected_success_return": "The bounded mapped word is returned.",
                                "max_calls": 1,
                                "max_calls_buffer": 0,
                                "action_parameters": {
                                    "address": address,
                                    "width": 32,
                                    "length": 4,
                                },
                            },
                        )
                    )
                    self.assertEqual(accepted["status"], "plan_accepted")
                    fallback = accepted["stable_client_fallback"]
                    self.assertIsInstance(fallback, dict)
                    assert isinstance(fallback, dict)
                    batch = _batch_payload(
                        public_text(server, fallback["tool_name"], fallback["arguments"])
                    )
                    expected_status = "batch_completed" if address == 0x20000000 else "batch_failed"
                    self.assertEqual(batch["status"], expected_status, batch)
                    completed = batch["completed"]
                    self.assertIsInstance(completed, list)
                    assert isinstance(completed, list)
                    child = completed[0] if completed else batch["failure"]
                    self.assertIsInstance(child, dict)
                    assert isinstance(child, dict)
                    self.assertEqual(child["tool_name"], "read_memory_address")
                    result = child["result"]
                    self.assertIsInstance(result, str)
                    decoded = json.loads(str(result).split("\n", 1)[0])
                    self.assertIsInstance(decoded, dict)
                    return decoded

                contained = read_once(0x20000000)
                self.assertEqual(contained["status"], "ok")
                self.assertEqual(contained["operation"], "read_memory_address")
                refused = read_once(0x40000000)
                self.assertEqual(refused["status"], "refused")
                self.assertEqual(refused["operation"], "read_memory_address")
                self.assertIn("map", refused["message"])
            finally:
                server.disconnect(BOARD)

    def test_public_lite_escalation_uses_local_confirmation_when_full_support_is_unavailable(
        self,
    ) -> None:
        """AT06/C05: full's pack prerequisite cannot suppress a valid lite confirmation path.

        This follows the real visible setup-overview -> loaded plan -> accepted
        stable-client fallback -> continuation -> paired-repair protocol.  It
        deliberately has an exact preflight target but no reviewed binding or
        installed pack for ``NO-PACK-PART``.  That absence must block setup-full
        with a named prerequisite, while setup-lite may attach non-destructively
        and commit only the operator-confirmed partial map.
        """

        self.assertIn(_PROBE_PROVIDER, registered_provider_ids())
        with isolated_project() as root, tiered_test_server(root) as server:
            backend = DeterministicTargetBackend()
            server.configure_tiered_test_seams(backend=backend)
            with (
                patch.object(server, "_hardware_inventory", _setup_inventory()),
                patch.object(
                    server._setup_workflow,
                    "inventory_provider",
                    side_effect=lambda _input: _ready_setup_preflight(),
                ),
            ):
                lite_board, _action, accepted = _accepted_setup_plan(
                    self,
                    server,
                    display_name="Local-confirmed lite board",
                    target_tier="setup-lite",
                    datasheet=_minimal_local_pdf(root, "lite-local.pdf"),
                )
                fallback = accepted["stable_client_fallback"]
                assert isinstance(fallback, dict)
                initial = CapabilityPolicyRepository(root).resolve(lite_board)
                setup_batch = _batch_payload(
                    public_text(server, str(fallback["tool_name"]), fallback["arguments"])
                )
                self.assertEqual(setup_batch["status"], "batch_pending", setup_batch)
                pending = _child_setup_response(setup_batch)
                self.assertEqual(pending["status"], "setup_research_required", pending)
                self.assertTrue(
                    any(
                        call[0] == "open"
                        and call[1]["unique_id"] == f"{_PROBE_PROVIDER}:{_PROBE_UID}"
                        for call in backend.calls
                    ),
                    backend.calls,
                )
                self.assertIn(("close", _PROBE_UID), backend.calls)
                self.assertIn("setup/lite-confirmation-required", _phase_codes(pending))
                self.assertEqual(initial.tier, Tier.NO_SETUP)
                waiting = CapabilityPolicyRepository(root).resolve(lite_board)
                self.assertTrue(waiting.setup_incomplete)
                self.assertEqual(waiting.tier, Tier.NO_SETUP)

                confirmation = fixture("lite_confirmation.json")
                continuation = json.loads(
                    public_text(
                        server,
                        "continue_setup",
                        {
                            "board_id": lite_board,
                            "continuation_id": pending["continuation_id"],
                            "response": {
                                key: value
                                for key, value in confirmation.items()
                                if key != "schema_version"
                            },
                        },
                    )
                )
                self.assertEqual(continuation["accepted"], "lite_confirmation")
                paired = accepted["paired_action_fallbacks"]
                self.assertIsInstance(paired, list)
                self.assertEqual(len(paired), 1)
                repair_call = paired[0]["call"]
                self.assertIsInstance(repair_call, dict)
                assert isinstance(repair_call, dict)
                repaired_batch = _batch_payload(
                    public_text(
                        server,
                        str(repair_call["tool_name"]),
                        repair_call["arguments"],
                    )
                )
                self.assertEqual(repaired_batch["status"], "batch_completed", repaired_batch)
                completed = _child_setup_response(repaired_batch)
                self.assertEqual(completed["status"], "setup_completed", completed)
                lite = public_call(server, "get_capabilities", {"board_id": lite_board})
                self.assertEqual(lite["tier"], "setup-lite")
                self.assertEqual(
                    lite["identity"],
                    {"assertion": "trusted-not-proven", "capability": None},
                )
                self.assertEqual(
                    CapabilityPolicyRepository(root).resolve(lite_board).map_snapshot,
                    confirmed_lite_policy(lite_board),
                )

                full_board, _full_action, full_accepted = _accepted_setup_plan(
                    self,
                    server,
                    display_name="Missing-support full board",
                    target_tier="setup-full",
                    datasheet=_minimal_local_pdf(root, "full-local.pdf"),
                )
                full_fallback = full_accepted["stable_client_fallback"]
                assert isinstance(full_fallback, dict)
                full_batch = _batch_payload(
                    public_text(
                        server,
                        str(full_fallback["tool_name"]),
                        full_fallback["arguments"],
                    )
                )
                self.assertEqual(full_batch["status"], "batch_failed", full_batch)
                full_failure = _child_setup_response(full_batch)
                self.assertEqual(full_failure["status"], "setup_blocked", full_failure)
                self.assertIn("setup/reviewed-support-not-found", _phase_codes(full_failure))
                full_state = CapabilityPolicyRepository(root).resolve(full_board)
                self.assertEqual(full_state.tier, Tier.NO_SETUP)
                self.assertTrue(full_state.setup_incomplete)

    def test_public_batch_stops_at_its_first_failed_step(self) -> None:
        """A failed step ends the batch: earlier results are kept and later steps never run."""

        with isolated_project() as root, tiered_test_server(root) as server:
            backend = DeterministicTargetBackend()
            server.configure_tiered_test_seams(
                backend=backend, auto_target_resolver=lambda _board: "nrf52840"
            )
            with patch.object(server, "_hardware_inventory", _setup_inventory()):
                public_text(
                    server,
                    "connect",
                    {"board_id": "board", "probe_uid": _PROBE_UID, "target": "nrf52840"},
                )
            backend.calls.clear()
            actions = [
                {
                    "tool_name": "write_memory_raw",
                    "arguments": {"board_id": "board", "address": 0x20000000, "value": 7},
                },
                {
                    "tool_name": "read_memory_raw",
                    "arguments": {"board_id": "board", "address": -1},
                },
                {
                    "tool_name": "write_memory_raw",
                    "arguments": {"board_id": "board", "address": 0x20000004, "value": 9},
                },
            ]
            batch = _batch_payload(
                public_text(server, "action_batch", {"board_id": "board", "actions": actions})
            )
            self.assertEqual(batch["status"], "batch_failed", batch)
            self.assertEqual(batch["failure"]["index"], 1)
            self.assertEqual([entry["index"] for entry in batch["completed"]], [0])
            writes = [call for call in backend.calls if call[0] == "write_memory"]
            self.assertEqual([call[2:] for call in writes], [(0x20000000, 7, 32)])
            server.disconnect("board")

    def test_public_no_setup_connect_takes_a_device_pack_and_never_with_a_target(self) -> None:
        """A device pack reaches the backend with no target; a named target takes no pack."""

        class CatalogueBackend(DeterministicTargetBackend):
            def open(self, **kwargs):
                # A real generic session reports the exact target its catalogue names.
                handle = super().open(**kwargs)
                missing = None if kwargs.get("pack_path") else "stm32l476rgtx"
                metadata = replace(session_metadata(handle), catalogue_target=missing)
                return replace(handle, metadata=metadata)

        with isolated_project() as root, tiered_test_server(root) as server:
            backend = CatalogueBackend()
            server.configure_tiered_test_seams(backend=backend)
            pack = root / "vendor.pack"
            pack.write_bytes(b"device pack")
            request = {"board_id": "board", "probe_uid": _PROBE_UID}
            with patch.object(server, "_hardware_inventory", _setup_inventory()):
                generic = public_text(server, "connect", request)
                # The generic connection names the missing exact target and the next call.
                self.assertIn("exact target 'stm32l476rgtx'", generic)
                self.assertIn("device_pack", generic)
                with self.assertRaisesRegex(ValueError, "disconnect first"):
                    server.connect("board", probe_uid=_PROBE_UID, device_pack=str(pack))
                server.disconnect("board")
                with self.assertRaisesRegex(ValueError, "never both"):
                    server.connect(
                        "board", probe_uid=_PROBE_UID, target="nrf52840", device_pack=str(pack)
                    )
                exact = public_text(server, "connect", {**request, "device_pack": str(pack)})
            opened = [call[1] for call in backend.calls if call[0] == "open"]
            self.assertEqual(len(opened), 2, opened)
            self.assertIsNone(opened[0]["pack_path"])
            self.assertIsNone(opened[1]["target"])
            self.assertEqual(opened[1]["pack_path"], pack.resolve())
            digest = hashlib.sha256(b"device pack").hexdigest()
            self.assertEqual(opened[1]["pack_sha256"], digest)
            self.assertNotIn("is not installed", exact)
            server.disconnect("board")

    def test_public_lite_setup_completes_from_only_what_the_server_shows(self) -> None:
        """Setup-lite must be finishable by a client that knows only the server's replies.

        Every answer below is built from the question the server returned: its
        listed required fields and its own example. No fixture supplies the shape.
        """

        with isolated_project() as root, tiered_test_server(root) as server:
            server.configure_tiered_test_seams(backend=DeterministicTargetBackend())
            with (
                patch.object(server, "_hardware_inventory", _setup_inventory()),
                patch.object(
                    server._setup_workflow,
                    "inventory_provider",
                    side_effect=lambda _input: _ready_setup_preflight(),
                ),
            ):
                board, _action, accepted = _accepted_setup_plan(
                    self,
                    server,
                    display_name="Server-guided lite board",
                    target_tier="setup-lite",
                    datasheet=_minimal_local_pdf(root, "guided-lite.pdf"),
                )
                fallback = accepted["stable_client_fallback"]
                assert isinstance(fallback, dict)
                asked = _child_setup_response(
                    _batch_payload(
                        public_text(server, str(fallback["tool_name"]), fallback["arguments"])
                    )
                )
                self.assertEqual(asked["status"], "setup_research_required", asked)
                form = asked["accepted_response"]
                assert isinstance(form, dict)
                required = form["response_schema"]["required"]
                example = form["response_example"]
                self.assertTrue(required, form)
                answer = {name: example[name] for name in required}

                def reply(response: dict[str, object]) -> str:
                    return public_text(
                        server,
                        "continue_setup",
                        {
                            "board_id": board,
                            "continuation_id": asked["continuation_id"],
                            "response": response,
                        },
                    )

                # A wrong answer names the wrong field and leaves setup open.
                dropped = required[-1]
                with self.assertRaisesRegex(Exception, rf"missing fields: response\.{dropped}"):
                    reply({name: value for name, value in answer.items() if name != dropped})
                flash = answer["flash"]
                assert isinstance(flash, dict)
                for row in ("0x0-0x1000", {"start": "0x0"}, {"start": "0x1000", "end": "0x0"}):
                    with self.assertRaisesRegex(Exception, r"flash\.erase_sectors\[0\]"):
                        reply({**answer, "flash": {**flash, "erase_sectors": [row]}})
                self.assertEqual(json.loads(reply(answer))["accepted"], "lite_confirmation")

                paired = accepted["paired_action_fallbacks"]
                assert isinstance(paired, list)
                repair_call = paired[0]["call"]
                assert isinstance(repair_call, dict)
                finished = _child_setup_response(
                    _batch_payload(
                        public_text(server, str(repair_call["tool_name"]), repair_call["arguments"])
                    )
                )
                self.assertEqual(finished["status"], "setup_completed", finished)
                capabilities = public_call(server, "get_capabilities", {"board_id": board})
                self.assertEqual(capabilities["tier"], "setup-lite")

    def test_public_lite_setup_reuses_a_board_that_is_already_connected(self) -> None:
        """Setup on a connected board keeps that session when the target is answered."""

        class ProviderReportingBackend(DeterministicTargetBackend):
            def open(self, **kwargs):
                # A real session reports its probe's provider; the plain fake does not.
                handle = super().open(**kwargs)
                metadata = replace(session_metadata(handle), probe_family=_PROBE_PROVIDER)
                return replace(handle, metadata=metadata)

            def read_memory(self, handle, address, width_bits, **kwargs):
                value = super().read_memory(handle, address, width_bits, **kwargs)
                return 0x410FC241 if address == 0xE000ED00 else value  # Cortex-M4 CPUID

        with isolated_project() as root, tiered_test_server(root) as server:
            backend = ProviderReportingBackend()
            server.configure_tiered_test_seams(backend=backend)
            with patch.object(server, "_hardware_inventory", _setup_inventory()):
                overview = json.loads(
                    public_text(server, "setup_overview", {"board_names": ["Connected lite board"]})
                )
                board = overview["routes"][0]["board_id"]
                public_text(
                    server,
                    "connect",
                    {"board_id": board, "probe_uid": _PROBE_UID, "target": "nrf52840"},
                )
                _board, _action, accepted = _accepted_setup_plan(
                    self,
                    server,
                    display_name="Connected lite board",
                    target_tier="setup-lite",
                    datasheet=_minimal_local_pdf(root, "connected-lite.pdf"),
                    mcu_part_number="nRF52840-QIAA",
                )
                fallback = accepted["stable_client_fallback"]
                assert isinstance(fallback, dict)
                asked = _child_setup_response(
                    _batch_payload(
                        public_text(server, str(fallback["tool_name"]), fallback["arguments"])
                    )
                )
                self.assertEqual(asked["status"], "setup_research_required", asked)
                choice = asked["accepted_response"]["alternatives"][0]
                answer = {**choice["response"], "pyocd_target": choice["eligible_targets"][0]}
                reply = json.loads(
                    public_text(
                        server,
                        "continue_setup",
                        {
                            "board_id": board,
                            "continuation_id": asked["continuation_id"],
                            "response": answer,
                        },
                    )
                )
                self.assertEqual(reply["status"], "setup_continuation_accepted", reply)
                opens = [call for call in backend.calls if call[0] == "open"]
                self.assertEqual(len(opens), 1, "setup must reuse the user's live session")
                server.disconnect(board)

    def test_public_lite_escalation_refuses_changed_uid_before_profile_commit(self) -> None:
        """The registered-provider positive never grants a changed probe identity."""

        test_case = self
        observed_handles = []
        closed_handles = []

        class ChangedProbeBackend(DeterministicTargetBackend):
            def open(self, **kwargs):
                handle = super().open(**kwargs)
                metadata = session_metadata(handle)
                changed_uid = "FR04-CHANGED-PROBE"
                changed_handle = replace(
                    handle,
                    probe_uid=changed_uid,
                    metadata=replace(metadata, probe_uid=changed_uid),
                )
                observed_handles.append((handle, changed_handle))
                # Prove the immutable identity premise before production consumes it.
                test_case.assertEqual(handle.probe_uid, _PROBE_UID)
                test_case.assertEqual(metadata.probe_uid, _PROBE_UID)
                test_case.assertEqual(changed_handle.probe_uid, changed_uid)
                test_case.assertEqual(session_metadata(changed_handle).probe_uid, changed_uid)
                test_case.assertNotEqual(session_metadata(changed_handle).probe_uid, _PROBE_UID)
                test_case.assertEqual(
                    session_metadata(changed_handle).runtime_token, metadata.runtime_token
                )
                test_case.assertEqual(
                    replace(session_metadata(changed_handle), probe_uid=metadata.probe_uid),
                    metadata,
                )
                test_case.assertEqual(
                    replace(changed_handle, probe_uid=handle.probe_uid, metadata=metadata),
                    handle,
                )
                return changed_handle

            def close(self, handle):
                closed_handles.append(handle)
                super().close(handle)

        self.assertIn(_PROBE_PROVIDER, registered_provider_ids())
        with isolated_project() as root, tiered_test_server(root) as server:
            backend = ChangedProbeBackend()
            server.configure_tiered_test_seams(backend=backend)
            with (
                patch.object(server, "_hardware_inventory", _setup_inventory()),
                patch.object(
                    server._setup_workflow,
                    "inventory_provider",
                    side_effect=lambda _input: _ready_setup_preflight(),
                ),
            ):
                board_id, _action, accepted = _accepted_setup_plan(
                    self,
                    server,
                    display_name="Changed probe lite board",
                    target_tier="setup-lite",
                    datasheet=_minimal_local_pdf(root, "changed-probe-local.pdf"),
                )
                initial = CapabilityPolicyRepository(root).resolve(board_id)
                profiles = root / ".firm" / "boards"
                before = {
                    path.relative_to(profiles): path.read_bytes()
                    for path in profiles.rglob("*")
                    if path.is_file()
                }
                fallback = accepted["stable_client_fallback"]
                failed_batch = _batch_payload(
                    public_text(server, str(fallback["tool_name"]), fallback["arguments"])
                )
                self.assertEqual(len(observed_handles), 1, observed_handles)
                _original_handle, changed_handle = observed_handles[0]
                self.assertEqual(changed_handle.probe_uid, "FR04-CHANGED-PROBE")
                self.assertEqual(session_metadata(changed_handle).probe_uid, "FR04-CHANGED-PROBE")
                self.assertEqual(len(closed_handles), 1, closed_handles)
                self.assertIs(closed_handles[0], changed_handle)
                self.assertEqual(failed_batch["status"], "batch_failed", failed_batch)
                failed = _child_setup_response(failed_batch)
                self.assertEqual(failed["status"], "setup_connection_failed", failed)
                self.assertIn("setup/live-connect-failed", _phase_codes(failed))
                self.assertIn("probe identity changed", failed["agent_prompt"])
                self.assertEqual(
                    {
                        path.relative_to(profiles): path.read_bytes()
                        for path in profiles.rglob("*")
                        if path.is_file()
                    },
                    before,
                )
                state = CapabilityPolicyRepository(root).resolve(board_id)
                self.assertEqual(state.tier, Tier.NO_SETUP)
                self.assertTrue(state.setup_incomplete)
                self.assertEqual(state.map_snapshot, initial.map_snapshot)
                self.assertEqual(state.profile_snapshot, initial.profile_snapshot)
                self.assertTrue(any(call[0] == "open" for call in backend.calls), backend.calls)
                self.assertIn(("close", "FR04-CHANGED-PROBE"), backend.calls)
                self.assertFalse(
                    any(
                        call[0] in {"read_memory", "write_memory", "flash"}
                        for call in backend.calls
                    ),
                    backend.calls,
                )


if __name__ == "__main__":
    unittest.main()
