from __future__ import annotations

import contextlib
import unittest
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

from pyocd.core.memory_map import FlashRegion, MemoryMap, RamRegion
from pyocd.core.target import Target
from pyocd.coresight.dap import DP_RDBUFF
from pyocd.probe.aggregator import PROBE_CLASSES

from pyocd_debug_mcp.adapters import swd_pyocd
from pyocd_debug_mcp.adapters.swd_interface import TargetSessionHandle
from pyocd_debug_mcp.adapters.swd_pyocd import PyOCDSWDInterface
from pyocd_debug_mcp.target_errors import TargetControlError, TargetStateError


def hardware_breakpoint(
    *,
    enabled: bool = True,
    comp_register_addr: int = 0xE0002008,
) -> SimpleNamespace:
    return SimpleNamespace(
        type=SimpleNamespace(name="HW"),
        enabled=enabled,
        comp_register_addr=comp_register_addr,
    )


def software_breakpoint(
    *,
    enabled: bool = True,
    original_instr: int = 0x1234,
) -> SimpleNamespace:
    return SimpleNamespace(
        type=SimpleNamespace(name="SW"),
        enabled=enabled,
        original_instr=original_instr,
    )


class FakeAccessPort:
    def __init__(self, target: FakeTarget) -> None:
        self.target = target

    def read_memory(self, address: int, width: int, *, now: bool) -> object:
        self.target.calls.append(("ap.read_memory", address))
        self.target.raw_read_widths.append((width, now))
        error = self.target.raw_read_errors.pop(0) if self.target.raw_read_errors else None
        if error is not None:
            raise error
        return self.target.raw_memory_values.get(address, self.target.raw_instruction)


class FakeTarget:
    def __init__(
        self,
        *,
        accepted: bool = True,
        initially_realized: object | None = None,
        realized_after_flush: object | None = None,
        manager_flush_errors: tuple[Exception | None, ...] = (),
        target_flush_errors: tuple[Exception | None, ...] = (),
        remove_errors: tuple[Exception | None, ...] = (),
        find_errors: tuple[Exception | None, ...] = (),
        remove_effective: bool = True,
        sw_restore_effective: bool = True,
        disable_hw_on_remove: bool = True,
        clear_hw_comparator_on_remove: bool = True,
        hw_disable_before_flush_error: bool = False,
        raw_instruction: object = 0xBE00,
        comparator_value: object = 1,
        raw_read_errors: tuple[Exception | None, ...] = (),
        memory_map: MemoryMap | None = None,
        hw_supported: bool = True,
        hw_available: int = 2,
    ) -> None:
        self.accepted = accepted
        self.realized = initially_realized
        self.realized_after_flush = realized_after_flush
        self.manager_flush_errors = list(manager_flush_errors)
        self.target_flush_errors = list(target_flush_errors)
        self.remove_errors = list(remove_errors)
        self.find_errors = list(find_errors)
        self.remove_effective = remove_effective
        self.sw_restore_effective = sw_restore_effective
        self.disable_hw_on_remove = disable_hw_on_remove
        self.clear_hw_comparator_on_remove = clear_hw_comparator_on_remove
        self.hw_disable_before_flush_error = hw_disable_before_flush_error
        self.raw_instruction = raw_instruction
        self.raw_memory_values: dict[int, object] = {0xE0002008: comparator_value}
        self.raw_read_errors = list(raw_read_errors)
        self.raw_read_widths: list[tuple[int, bool]] = []
        self.pending_mutation: str | None = None
        self.calls: list[tuple[str, int | None]] = []
        self.requested_types: list[Target.BreakpointType] = []
        self.selected_core_or_raise = SimpleNamespace(
            bp_manager=FakeBreakpointManager(self),
            ap=FakeAccessPort(self),
            memory_map=memory_map
            if memory_map is not None
            else MemoryMap(RamRegion(start=0, length=0x10000)),
            fpb=SimpleNamespace(
                can_support_address=lambda _address: hw_supported,
                available_breakpoints=hw_available,
            ),
        )

    def set_breakpoint(self, address: int, type: Target.BreakpointType) -> bool:
        self.requested_types.append(type)
        self.calls.append(("set_breakpoint", address))
        if self.accepted:
            self.pending_mutation = "install"
        return self.accepted

    def flush(self) -> None:
        self.calls.append(("flush", None))
        error = self.target_flush_errors.pop(0) if self.target_flush_errors else None
        if error is not None:
            raise error

    def find_breakpoint(self, address: int) -> object | None:
        self.calls.append(("find_breakpoint", address))
        error = self.find_errors.pop(0) if self.find_errors else None
        if error is not None:
            raise error
        return self.realized

    def remove_breakpoint(self, address: int) -> None:
        self.calls.append(("remove_breakpoint", address))
        error = self.remove_errors.pop(0) if self.remove_errors else None
        if error is not None:
            raise error
        self.pending_mutation = "remove"


class FakeBreakpointManager:
    def __init__(self, target: FakeTarget) -> None:
        self.target = target

    def flush(self) -> None:
        self.target.calls.append(("breakpoint_manager.flush", None))
        error = (
            self.target.manager_flush_errors.pop(0) if self.target.manager_flush_errors else None
        )
        if error is not None:
            if (
                self.target.pending_mutation == "remove"
                and self.target.hw_disable_before_flush_error
            ):
                breakpoint = cast(Any, self.target.realized)
                if breakpoint is not None and swd_pyocd._breakpoint_kind(breakpoint) == "hw":
                    breakpoint.enabled = False
            raise error
        if self.target.pending_mutation == "install":
            self.target.realized = self.target.realized_after_flush
        elif self.target.pending_mutation == "remove" and self.target.remove_effective:
            if self.target.realized is not None:
                breakpoint = cast(Any, self.target.realized)
                kind = swd_pyocd._breakpoint_kind(breakpoint)
                if kind == "sw" and self.target.sw_restore_effective:
                    self.target.raw_instruction = breakpoint.original_instr
                elif kind == "hw" and self.target.disable_hw_on_remove:
                    breakpoint.enabled = False
                    if self.target.clear_hw_comparator_on_remove:
                        self.target.raw_memory_values[breakpoint.comp_register_addr] = 0
            self.target.realized = None
        self.target.pending_mutation = None


def handle_for(target: Any) -> TargetSessionHandle:
    return TargetSessionHandle(
        session=SimpleNamespace(target=target),
        board=None,
        probe_uid=None,
        route_used=swd_pyocd.ROUTE_PYOCD_NATIVE,
        target_override=None,
    )


class BreakpointInstallationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.quiet_patch = patch.object(
            swd_pyocd,
            "_backend_stdout_to_stderr",
            contextlib.nullcontext,
        )
        self.quiet_patch.start()

    def tearDown(self) -> None:
        self.quiet_patch.stop()

    def test_success_is_reported_only_after_flush_and_realization(self) -> None:
        target = FakeTarget(realized_after_flush=hardware_breakpoint())

        PyOCDSWDInterface().set_breakpoint(handle_for(target), 0x5679)

        self.assertEqual(
            target.calls,
            [
                ("find_breakpoint", 0x5678),
                ("set_breakpoint", 0x5678),
                ("breakpoint_manager.flush", None),
                ("find_breakpoint", 0x5678),
                ("flush", None),
            ],
        )

    def test_jlink_call_that_ends_with_a_write_is_followed_by_a_debug_port_read(self) -> None:
        # Found on the Nordic board: a J-Link holds the write that ends a hardware
        # breakpoint, halt, resume or memory write until the next debug-port
        # transfer, and pyOCD's flush() does not send it. The core ran past the
        # new breakpoint and get_state said RUNNING until a later call touched
        # the chip. Other probes are unchanged: every other test here uses a
        # session with no J-Link and a target with no debug port.
        class FakeJLink:
            pass

        target = FakeTarget(realized_after_flush=hardware_breakpoint())
        for name in ("halt", "resume", "write_memory"):
            setattr(target, name, lambda *_args, name=name: target.calls.append((name, None)))
        setattr(
            target,
            "dp",
            SimpleNamespace(read_reg=lambda address: target.calls.append(("dp.read_reg", address))),
        )
        handle = handle_for(target)
        handle.session.probe = FakeJLink()
        interface = PyOCDSWDInterface()

        with patch.dict(PROBE_CLASSES, {"jlink": FakeJLink}):
            for call in (
                lambda: interface.set_breakpoint(handle, 0x5678),
                lambda: interface.halt(handle),
                lambda: interface.resume(handle),
                lambda: interface.write_memory(handle, 0x20000000, 1, 32),
            ):
                target.calls.clear()
                call()
                self.assertEqual(target.calls[-1], ("dp.read_reg", DP_RDBUFF))
                self.assertEqual(target.calls.count(("dp.read_reg", DP_RDBUFF)), 1)

    def test_manager_flush_failure_rolls_back_but_reports_uncertain_provider_state(self) -> None:
        backend_error = RuntimeError("provider failed")
        target = FakeTarget(
            realized_after_flush=hardware_breakpoint(),
            manager_flush_errors=(backend_error, None),
        )

        with self.assertRaisesRegex(
            TargetStateError,
            "uncertain.*manager/provider flush failed.*Disconnect, power-cycle.*reflash/restore",
        ) as caught:
            PyOCDSWDInterface().set_breakpoint(handle_for(target), 0x1234)

        self.assertIs(caught.exception.__cause__, backend_error)
        self.assertEqual(
            target.calls,
            [
                ("find_breakpoint", 0x1234),
                ("set_breakpoint", 0x1234),
                ("breakpoint_manager.flush", None),
                ("remove_breakpoint", 0x1234),
                ("breakpoint_manager.flush", None),
                ("flush", None),
                ("find_breakpoint", 0x1234),
            ],
        )

    def test_successful_software_install_requires_raw_bkpt_instruction(self) -> None:
        target = FakeTarget(
            realized_after_flush=software_breakpoint(),
            raw_instruction=0xBE00,
        )

        PyOCDSWDInterface().set_breakpoint(handle_for(target), 0x1234)

        self.assertIn(("ap.read_memory", 0x1234), target.calls)
        self.assertEqual(target.raw_read_widths, [(16, True)])

    def test_software_install_raw_mismatch_reports_verified_rollback(self) -> None:
        target = FakeTarget(
            realized_after_flush=software_breakpoint(),
            raw_instruction=0x1234,
        )

        with self.assertRaisesRegex(
            TargetStateError,
            "could not be proven in physical code memory.*Rollback verified.*does not require reflashing",
        ) as caught:
            PyOCDSWDInterface().set_breakpoint(handle_for(target), 0x1234)

        self.assertEqual(target.calls.count(("ap.read_memory", 0x1234)), 2)
        self.assertNotIn("Disconnect", str(caught.exception))
        self.assertEqual(target.raw_instruction, 0x1234)

    def test_writable_flash_requests_hardware_explicitly(self) -> None:
        target = FakeTarget(
            memory_map=MemoryMap(
                FlashRegion(start=0x1000, length=0x1000, blocksize=0x100, access="rwx")
            ),
            realized_after_flush=hardware_breakpoint(),
        )
        PyOCDSWDInterface().set_breakpoint(handle_for(target), 0x1235)
        self.assertEqual(target.requested_types, [Target.BreakpointType.HW])

    def test_missing_fpb_does_not_allow_writable_flash_software_fallback(self) -> None:
        target = FakeTarget(
            memory_map=MemoryMap(
                FlashRegion(start=0x1000, length=0x1000, blocksize=0x100, access="rwx")
            ),
        )
        target.selected_core_or_raise.fpb = None
        with self.assertRaisesRegex(TargetControlError, "Hardware breakpoints are unavailable"):
            PyOCDSWDInterface().set_breakpoint(handle_for(target), 0x1234)
        self.assertEqual(target.requested_types, [])

    def test_all_hardware_slots_in_use_does_not_fall_back_to_software(self) -> None:
        target = FakeTarget(
            memory_map=MemoryMap(
                FlashRegion(start=0x1000, length=0x1000, blocksize=0x100, access="rwx")
            ),
            hw_available=0,
        )
        with self.assertRaisesRegex(
            TargetControlError,
            "Hardware breakpoint capacity exhausted.*No code-memory write was attempted",
        ):
            PyOCDSWDInterface().set_breakpoint(handle_for(target), 0x1234)
        # The refusal comes before any install request, flush or raw memory access.
        self.assertEqual(target.requested_types, [])
        self.assertEqual(target.calls, [("find_breakpoint", 0x1234)])

    def test_successful_removal_canonicalizes_flushes_and_verifies_absence(self) -> None:
        target = FakeTarget(initially_realized=hardware_breakpoint())

        PyOCDSWDInterface().remove_breakpoint(handle_for(target), 0x5679)

        self.assertEqual(
            target.calls,
            [
                ("find_breakpoint", 0x5678),
                ("remove_breakpoint", 0x5678),
                ("breakpoint_manager.flush", None),
                ("flush", None),
                ("find_breakpoint", 0x5678),
                ("ap.read_memory", 0xE0002008),
            ],
        )

    def test_silent_sw_removal_restore_mismatch_requires_recovery(self) -> None:
        target = FakeTarget(
            initially_realized=software_breakpoint(original_instr=0x1234),
            sw_restore_effective=False,
            raw_instruction=0xBE00,
        )

        with self.assertRaisesRegex(
            TargetStateError,
            "raw instruction is 0xBE00.*Disconnect, restore/reflash",
        ):
            PyOCDSWDInterface().remove_breakpoint(handle_for(target), 0x1234)

    def test_hw_remove_retry_cannot_hide_uncleared_comparator(self) -> None:
        primary = RuntimeError("comparator clear write failed")
        target = FakeTarget(
            initially_realized=hardware_breakpoint(),
            manager_flush_errors=(primary, None),
            hw_disable_before_flush_error=True,
            clear_hw_comparator_on_remove=False,
            comparator_value=0x12345679,
        )

        with self.assertRaisesRegex(
            TargetStateError,
            "hardware comparator remains programmed.*Disconnect, power-cycle.*revalidate",
        ) as caught:
            PyOCDSWDInterface().remove_breakpoint(handle_for(target), 0x1234)

        self.assertIs(caught.exception.__cause__, primary)


if __name__ == "__main__":
    unittest.main()
