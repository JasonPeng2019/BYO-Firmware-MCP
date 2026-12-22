from __future__ import annotations

import hashlib
import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from pyocd_debug_mcp.adapters import swd_pyocd
from pyocd_debug_mcp.adapters.swd_pyocd import PyOCDSWDInterface
from pyocd_debug_mcp.board_config import BoardConfig
from pyocd_debug_mcp.target_errors import ResetLineUnavailableError


def board(family: str = "jlink") -> BoardConfig:
    return BoardConfig(
        board_id="fake",
        display_name="Fake board",
        mcu_family="fake",
        probe_family=family,
        pyocd_target="fake_target",
        probe_type=family,
        probe_hint_terms=("fake",),
        serial_hint_terms=("fake",),
        test_addr=0,
    )


class FakeTarget:
    def __init__(self) -> None:
        self.part_number = "fake_target"
        self.halt_calls = 0

    def halt(self) -> None:
        self.halt_calls += 1

    @staticmethod
    def get_state() -> object:
        return SimpleNamespace(name="HALTED")


class FakeProbe:
    def __init__(self, *, reset_supported: bool = True) -> None:
        self.unique_id = "probe-1"
        self.description = "Fake J-Link"
        self._link = object()
        self.reset_values: list[bool] = []
        if not reset_supported:
            self.assert_reset = None  # type: ignore[assignment]

    def assert_reset(self, asserted: bool) -> None:
        self.reset_values.append(asserted)


class FakeSession:
    def __init__(
        self, *, open_error: Exception | None = None, reset_supported: bool = True
    ) -> None:
        self.probe = FakeProbe(reset_supported=reset_supported)
        self.target = FakeTarget()
        self.board = SimpleNamespace(name="Fake target board")
        self.open_error = open_error
        self.open_calls = 0
        self.close_calls = 0

    def open(self) -> None:
        self.open_calls += 1
        if self.open_error is not None:
            raise self.open_error

    def close(self) -> None:
        self.close_calls += 1


class JLinkOneSessionWorkerTests(unittest.TestCase):
    def test_open_uses_pyocd_selected_provider_without_temporary_dll_replacement(self) -> None:
        session = FakeSession()
        original_link = session.probe._link
        interface = PyOCDSWDInterface()

        with (
            patch.object(interface, "_choose_session", return_value=session),
            patch.object(interface, "_verify_session_pack_source", return_value=None),
            patch.object(swd_pyocd, "verified_pack_for_target", return_value=None),
        ):
            handle = interface.open(
                board=board(),
                unique_id=session.probe.unique_id,
                target="fake_target",
                operation_timeout_seconds=1.0,
            )

        self.assertIs(session.probe._link, original_link)
        self.assertEqual(session.open_calls, 1)
        interface.close(handle)
        self.assertEqual(session.close_calls, 1)

    def test_default_route_attaches_generically_when_catalogue_target_is_missing(self) -> None:
        session = FakeSession()
        interface = PyOCDSWDInterface()
        attempted: list[object] = []

        def choose_session(*, probe_uid: str | None, options: dict[str, object]) -> FakeSession:
            attempted.append(options.get("target_override"))
            if options.get("target_override") != "cortex_m":
                # pyOCD takes the board's catalogue target, which is not installed.
                raise swd_pyocd.TargetSupportError("Target type stm32l476rgtx not recognized.")
            return session

        with (
            patch.dict(os.environ),
            patch.object(interface, "_choose_session", side_effect=choose_session),
            patch.object(swd_pyocd, "verified_pack_for_target", return_value=None),
        ):
            os.environ.pop("PYOCD_TARGET", None)
            # A target the caller named is refused as before, never substituted.
            with self.assertRaises(swd_pyocd.TargetSupportError):
                interface.open(board=None, unique_id="probe-1", target="stm32l476rgtx")
            handle = interface.open(board=None, unique_id="probe-1", target=None)

        self.assertEqual(attempted, ["stm32l476rgtx", None, "cortex_m"])
        self.assertEqual(handle.target_override, "cortex_m")
        self.assertEqual(session.open_calls, 1)
        interface.close(handle)
        self.assertEqual(session.close_calls, 1)

    def test_device_pack_takes_its_target_from_the_probe_catalogue(self) -> None:
        fixtures = Path(__file__).with_name("fixtures") / "nordic"
        pack_path = fixtures / "NordicSemiconductor.nRF_DeviceFamilyPack.8.44.1.pack"
        pack_sha256 = hashlib.sha256(pack_path.read_bytes()).hexdigest()
        session = FakeSession()
        session.probe.associated_board_info = SimpleNamespace(target="nRF52840_xxAA")
        interface = PyOCDSWDInterface()
        seen: list[object] = []

        def choose_session(*, probe_uid: str | None, options: dict[str, object]) -> FakeSession:
            # During the open, the catalogue's target is bound to the pack's own device.
            device = swd_pyocd.TARGET["nrf52840_xxaa"]._pack_device
            seen.append((options.get("target_override"), device.part_number))
            session.target = type("PackTarget", (FakeTarget,), {"_pack_device": device})()
            return session

        with (
            patch.dict(os.environ),
            patch.dict(swd_pyocd.TARGET),
            patch.object(swd_pyocd, "_choose_unique_probe", return_value=session.probe),
            patch.object(interface, "_choose_session", side_effect=choose_session),
        ):
            os.environ.pop("PYOCD_TARGET", None)
            swd_pyocd.TARGET.pop("nrf52840_xxaa", None)
            handle = interface.open(
                board=None,
                unique_id="probe-1",
                target=None,
                pack_path=pack_path,
                pack_sha256=pack_sha256,
            )
            # The pack's target is bound for the open only, never left installed.
            self.assertNotIn("nrf52840_xxaa", swd_pyocd.TARGET)
            # A pack that does not define the catalogue's target supplies nothing.
            session.probe.associated_board_info = SimpleNamespace(target="stm32l476rgtx")
            with self.assertRaisesRegex(swd_pyocd.TargetInputError, "does not define exactly one"):
                interface.open(
                    board=None,
                    unique_id="probe-1",
                    target=None,
                    pack_path=pack_path,
                    pack_sha256=pack_sha256,
                )

        self.assertEqual(seen, [("nrf52840_xxaa", "nRF52840_xxAA")])
        self.assertEqual(handle.target_override, "nrf52840_xxaa")
        self.assertEqual(session.open_calls, 1)
        interface.close(handle)

    def test_device_pack_is_refused_unless_the_catalogue_target_is_missing(self) -> None:
        interface = PyOCDSWDInterface()
        probe = FakeProbe()
        pack = {"pack_path": Path("unread.pack"), "pack_sha256": "0" * 64}

        with (
            patch.dict(os.environ),
            patch.object(swd_pyocd, "_choose_unique_probe", return_value=probe),
            patch.object(interface, "_choose_session") as choose_session,
        ):
            os.environ.pop("PYOCD_TARGET", None)
            # This probe names no board, so there is no exact target to supply.
            with self.assertRaisesRegex(swd_pyocd.TargetInputError, "names no target"):
                interface.open(board=None, unique_id="probe-1", target=None, **pack)
            # An installed catalogue target needs no pack and takes none.
            probe.associated_board_info = SimpleNamespace(target="cortex_m")
            with self.assertRaisesRegex(swd_pyocd.TargetInputError, "already installed"):
                interface.open(board=None, unique_id="probe-1", target=None, **pack)
            # A target the launch environment names is a named target: no pack.
            os.environ["PYOCD_TARGET"] = "cortex_m"
            with self.assertRaisesRegex(swd_pyocd.TargetInputError, "PYOCD_TARGET"):
                interface.open(board=None, unique_id="probe-1", target=None, **pack)

        choose_session.assert_not_called()

    def test_flash_refusal_on_a_generic_session_names_the_missing_exact_target(self) -> None:
        session = FakeSession()
        session.probe.associated_board_info = SimpleNamespace(target="stm32l476rgtx")
        session.board = SimpleNamespace(name="NUCLEO-L476RG", target_type="cortex_m")
        memory_map = SimpleNamespace(get_region_for_address=lambda address, core: None)
        target = SimpleNamespace(part_number="cortex_m", memory_map=memory_map)
        image = SimpleNamespace(ranges=((0x08000000, 0x08000100),))

        missing = swd_pyocd.uninstalled_catalogue_target(session)
        self.assertEqual(missing, "stm32l476rgtx")
        with self.assertRaises(swd_pyocd.FlashTargetSupportError) as refused:
            swd_pyocd._require_flash_support(target, image, missing)
        message = str(refused.exception)
        self.assertIn("nothing was reset, erased or programmed", message)
        self.assertIn("Do not name another chip's target", message)
        self.assertIn("'stm32l476rgtx'", message)
        self.assertIn("device_pack", message)

        # A session on a real target, or a probe that names no board, has nothing missing.
        session.board = SimpleNamespace(name="NUCLEO-L476RG", target_type="stm32l476rgtx")
        self.assertIsNone(swd_pyocd.uninstalled_catalogue_target(session))
        self.assertIsNone(swd_pyocd.uninstalled_catalogue_target(FakeSession()))

    def test_connect_under_reset_and_release_reset_use_the_selected_probe(self) -> None:
        session = FakeSession()
        interface = PyOCDSWDInterface()

        with (
            patch.object(interface, "_choose_session", return_value=session),
            patch.object(interface, "_verify_session_pack_source", return_value=None),
            patch.object(swd_pyocd, "verified_pack_for_target", return_value=None),
        ):
            handle = interface.connect_under_reset(
                board=board(),
                unique_id=session.probe.unique_id,
                target="fake_target",
                operation_timeout_seconds=1.0,
            )
            interface.release_reset(handle)

        self.assertEqual(session.target.halt_calls, 1)
        self.assertEqual(session.probe.reset_values, [False])
        interface.close(handle)

    def test_release_reset_fails_honestly_when_probe_has_no_control(self) -> None:
        session = FakeSession(reset_supported=False)
        handle = swd_pyocd.TargetSessionHandle(
            session=session,
            board=board(),
            probe_uid=session.probe.unique_id,
            route_used=swd_pyocd.ROUTE_PYOCD_NATIVE,
            target_override="fake_target",
        )

        with self.assertRaises(ResetLineUnavailableError):
            PyOCDSWDInterface().release_reset(handle)


if __name__ == "__main__":
    unittest.main()
