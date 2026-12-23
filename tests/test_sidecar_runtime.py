"""The compiled-sidecar entry point keeps the installer contract executable."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import types
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pyocd_debug_mcp import __version__
from pyocd_debug_mcp import sidecar


class SidecarRuntimeTests(unittest.TestCase):
    def test_serve_delivers_validated_analysis_context_before_server_import(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            context = sidecar.RuntimeContext(
                root, root, sidecar.RuntimeContract(__version__, 1, 1, 1, 1, 1), __version__
            )
            calls = []
            server = types.ModuleType("pyocd_debug_mcp.server")
            server.main = lambda: calls.append("server")
            with (
                patch.object(sidecar, "_install_runtime_context", return_value=context),
                patch(
                    "pyocd_debug_mcp.code_analysis_runtime.configure_analysis_runtime",
                    side_effect=lambda value: calls.append(value),
                ),
                patch("pyocd_debug_mcp.adapters.swd_process.ProcessIsolatedSWDInterface"),
                patch("pyocd_debug_mcp.services.target_control.configure_backend_for_runtime"),
                patch.dict(sys.modules, {"pyocd_debug_mcp.server": server}),
            ):
                self.assertEqual(
                    sidecar._serve(
                        sidecar.build_parser().parse_args(
                            [
                                "serve",
                                "--project-root",
                                str(root),
                                "--runtime-root",
                                str(root),
                                "--launcher-version",
                                __version__,
                                "--workflow-protocol",
                                "1",
                            ]
                        )
                    ),
                    0,
                )
            self.assertEqual(calls[0].project_root, root.resolve())
            self.assertEqual(calls[0].runtime_root, root.resolve())
            self.assertTrue(calls[0].managed)
            self.assertEqual(calls[1], "server")

    @staticmethod
    def _release_manifest() -> dict[str, object]:
        return {
            "schema": 1,
            "product": "byo",
            "version": __version__,
            "sidecar_protocol": 1,
            "worker_protocol": 1,
            "workflow_protocol": 1,
            "capsule_schema": 1,
            "project_state_schema": 1,
        }

    def test_manual_permission_command_emits_one_json_result_and_refuses_reuse(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            project = root / "project"
            runtime = root / "runtime"
            project.mkdir()
            runtime.mkdir()
            (project / ".agent-workspace" / "runtime" / "manual-permissions").mkdir(parents=True)
            (project / ".agent-workspace" / "manifest.json").write_text(
                json.dumps({"schema": 1, "product": "byo", "workflow_protocol": 1}),
                encoding="utf-8",
            )
            (runtime / "release-manifest.json").write_text(
                json.dumps(self._release_manifest()), encoding="utf-8"
            )
            permissions = project / ".agent-workspace" / "runtime" / "manual-permissions"
            (permissions / "epoch.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "server_run_id": "server-run-1",
                        "created_at": "2026-09-17T00:00:00Z",
                    }
                ),
                encoding="utf-8",
            )
            for action in ("downgrade", "mass-erase"):
                (permissions / f"{action}.json").write_text(
                    json.dumps(
                        {
                            "schema_version": 1,
                            "action": action,
                            "state": "locked",
                            "server_run_id": "server-run-1",
                            "grant_id": None,
                            "board_id": None,
                            "policy_digest": None,
                            "binding_digest": None,
                            "claim_id": None,
                            "created_at": "2026-09-17T00:00:00Z",
                        }
                    ),
                    encoding="utf-8",
                )
            command = [
                "manual-permission",
                "--project-root",
                str(project),
                "--runtime-root",
                str(runtime),
                "--launcher-version",
                __version__,
                "--workflow-protocol",
                "1",
                "--action",
                "downgrade",
                "--board-id",
                "board-1",
                "--policy-digest",
                "a" * 64,
            ]
            original_cwd = Path.cwd()
            try:
                first = io.StringIO()
                with contextlib.redirect_stdout(first):
                    self.assertEqual(sidecar.main(command), 0)
                second = io.StringIO()
                with contextlib.redirect_stdout(second):
                    self.assertEqual(sidecar.main(command), 1)
            finally:
                os.chdir(original_cwd)

            self.assertEqual(len(first.getvalue().splitlines()), 1)
            self.assertEqual(json.loads(first.getvalue())["status"], "manual_grant_unlocked")
            self.assertEqual(len(second.getvalue().splitlines()), 1)
            self.assertEqual(json.loads(second.getvalue())["code"], "manual/already-reserved")

    def test_native_build_helper_works_in_the_callers_folder_not_the_runtime(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            project = root / "project"
            runtime = root / "runtime"
            (project / ".agent-workspace").mkdir(parents=True)
            runtime.mkdir()
            (project / ".agent-workspace" / "manifest.json").write_text(
                json.dumps({"schema": 1, "product": "byo", "workflow_protocol": 1}),
                encoding="utf-8",
            )
            (runtime / "release-manifest.json").write_text(
                json.dumps(self._release_manifest()), encoding="utf-8"
            )
            # The launcher starts the helper as its own process, in the caller's folder.
            helper = [
                sys.executable,
                "-m",
                "pyocd_debug_mcp.sidecar",
                "native-build",
                "--project-root",
                str(project),
                "--runtime-root",
                str(runtime),
                "--launcher-version",
                __version__,
                "--workflow-protocol",
                "1",
                "--",
                "--project-dir",
                ".",
                "--cwd",
                ".",
                "--artifact",
                "note=note.txt",
            ]
            write_note = [sys.executable, "-c", "open('build/note.txt', 'w').write('built')"]

            relative = subprocess.run(
                [*helper, "--build-dir", "build", "--", *write_note],
                cwd=project,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(relative.returncode, 0, relative.stderr)
            evidence = json.loads(relative.stdout.splitlines()[-1])
            note = project / "build" / "note.txt"
            self.assertTrue(Path(evidence["cwd"]).samefile(project))
            self.assertTrue(Path(evidence["artifacts"]["note"]).samefile(note))

            refused = subprocess.run(
                [*helper, "--build-dir", str(runtime / "build"), "--", *write_note],
                cwd=project,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(refused.returncode, 2, refused.stderr)
            self.assertIn("inside the BYO runtime", refused.stderr)
            self.assertEqual(sorted(os.listdir(runtime)), ["release-manifest.json"])


if __name__ == "__main__":
    unittest.main()
