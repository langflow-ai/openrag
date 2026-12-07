"""Ownership regressions using harmless child processes, without Docling or Docker."""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

import psutil  # noqa: E402

from tui.managers.docling_manager import DoclingManager  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
POPEN = subprocess.Popen


class ProcessOwnershipTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.children = []

    def tearDown(self):
        for child in self.children:
            if child.poll() is None:
                child.terminate()
            child.wait(timeout=5)
        self.directory.cleanup()

    def spawn(self, *args, **kwargs):
        child = POPEN(
            [sys.executable, "-c", "import signal; signal.pause()"],
            stdout=kwargs.get("stdout", subprocess.DEVNULL),
            stderr=subprocess.STDOUT,
        )
        self.children.append(child)
        return child

    async def start(self, manager):
        with (
            patch("tui.managers.docling_manager.subprocess.Popen", side_effect=self.spawn),
            patch.object(manager, "_start_output_capture"),
        ):
            return await manager.start(port=0, timeout=0)

    async def test_user_service_started_after_preflight_is_untouched(self):
        isolated = DoclingManager(state_dir=self.root / "run")
        self.assertFalse(isolated.is_running())
        with (
            patch("utils.paths.get_tui_dir", return_value=self.root / "user"),
            patch.object(DoclingManager, "_instance", None),
            patch.object(DoclingManager, "_initialized", False),
        ):
            user = DoclingManager()
            self.assertTrue((await self.start(user))[0])
            user_record = user._pid_file.read_text()
            self.assertFalse(isolated.is_running())
            self.assertTrue((await isolated.stop())[0])
            self.assertIsNone(self.children[0].poll())
            self.assertEqual(user._pid_file.read_text(), user_record)
            self.assertTrue((await self.start(isolated))[0])
            self.assertTrue((await isolated.stop())[0])
            self.assertIsNone(self.children[0].poll())
            self.assertEqual(user._pid_file.read_text(), user_record)

    async def test_independent_runs_and_repeated_cleanup(self):
        first = DoclingManager(state_dir=self.root / "first")
        second = DoclingManager(state_dir=self.root / "second")
        self.assertIsNot(first, second)
        self.assertTrue((await self.start(first))[0])
        self.assertTrue((await self.start(second))[0])
        self.assertTrue((await DoclingManager(state_dir=first._tui_dir).stop())[0])
        self.assertTrue((await DoclingManager(state_dir=first._tui_dir).stop())[0])
        self.assertIsNone(self.children[1].poll())
        self.assertTrue(second._pid_file.exists())
        self.assertTrue((await second.stop())[0])

    async def test_failure_after_spawn_can_be_cleaned_up(self):
        manager = DoclingManager(state_dir=self.root / "run")
        with (
            patch("tui.managers.docling_manager.subprocess.Popen", side_effect=self.spawn),
            patch.object(
                manager, "_start_output_capture", side_effect=RuntimeError("startup failed")
            ),
        ):
            self.assertFalse((await manager.start(port=0, timeout=0))[0])
        self.assertIsNone(self.children[0].poll())
        self.assertTrue((await DoclingManager(state_dir=manager._tui_dir).stop())[0])
        self.assertIsNotNone(self.children[0].poll())

    async def test_failure_before_spawn_has_nothing_to_stop(self):
        manager = DoclingManager(state_dir=self.root / "run")
        with patch("tui.managers.docling_manager.subprocess.Popen", side_effect=FileNotFoundError):
            self.assertFalse((await manager.start(port=0, timeout=0))[0])
        self.assertFalse(manager._pid_file.exists())
        self.assertTrue((await manager.stop())[0])

    async def test_pid_reuse_is_rejected_without_deleting_state(self):
        manager = DoclingManager(state_dir=self.root / "run")
        self.assertTrue((await self.start(manager))[0])
        identity = json.loads(manager._pid_file.read_text())
        identity["create_time"] += 1
        record = json.dumps(identity)
        manager._pid_file.write_text(record)
        stopped, message = await DoclingManager(state_dir=manager._tui_dir).stop()
        self.assertFalse(stopped)
        self.assertIn("identity changed", message)
        self.assertIsNone(self.children[0].poll())
        self.assertEqual(manager._pid_file.read_text(), record)

    async def test_unverifiable_state_never_authorizes_a_signal(self):
        manager = DoclingManager(state_dir=self.root / "run")
        child = self.spawn()
        for record in [str(child.pid), "not JSON", "{}", json.dumps({"pid": child.pid})]:
            with self.subTest(record=record):
                manager._pid_file.write_text(record)
                self.assertFalse((await manager.stop())[0])
                self.assertIsNone(child.poll())
                self.assertEqual(manager._pid_file.read_text(), record)

    async def test_private_cli_refuses_to_adopt_an_existing_process(self):
        manager = DoclingManager(state_dir=self.root / "run")
        self.assertTrue((await self.start(manager))[0])
        record = manager._pid_file.read_text()
        result = subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts/docling_ctl.py"),
                "start",
                "--state-dir",
                str(manager._tui_dir),
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("already owns", result.stderr)
        self.assertEqual(manager._pid_file.read_text(), record)
        self.assertIsNone(self.children[0].poll())
        self.assertTrue((await manager.stop())[0])

    async def test_replacement_record_during_stop_is_preserved(self):
        manager = DoclingManager(state_dir=self.root / "run")
        self.assertTrue((await self.start(manager))[0])
        replacement = self.spawn()
        record = json.dumps(
            {"pid": replacement.pid, "create_time": psutil.Process(replacement.pid).create_time()}
        )
        original_wait = psutil.Process.wait

        def replace_record(process, timeout=None):
            manager._pid_file.write_text(record)
            return original_wait(process, timeout=timeout)

        with patch.object(psutil.Process, "wait", replace_record):
            self.assertTrue((await manager.stop())[0])
        self.assertEqual(manager._pid_file.read_text(), record)
        self.assertIsNone(replacement.poll())

    async def test_competing_start_does_not_replace_live_owner_record(self):
        first = DoclingManager(state_dir=self.root / "run")
        self.assertTrue((await self.start(first))[0])
        record = first._pid_file.read_text()
        second = DoclingManager(state_dir=first._tui_dir)
        # Simulate both starts having passed is_running() before either saved.
        with patch.object(second, "is_running", return_value=False):
            started, message = await self.start(second)
        self.assertFalse(started)
        self.assertIn("already owns", message)
        self.assertIsNotNone(self.children[1].poll())  # the competing child was reaped
        self.assertIsNone(self.children[0].poll())  # the owner is untouched
        self.assertEqual(first._pid_file.read_text(), record)
        self.assertTrue((await DoclingManager(state_dir=first._tui_dir).stop())[0])
        self.assertIsNotNone(self.children[0].poll())

    async def test_unpersisted_child_is_reaped(self):
        manager = DoclingManager(state_dir=self.root / "run")
        with patch("tui.managers.docling_manager.json.dump", side_effect=OSError("disk full")):
            self.assertFalse((await self.start(manager))[0])
        self.assertIsNotNone(self.children[0].poll())
        self.assertFalse(manager._pid_file.exists())

    async def test_port_taken_after_preflight_does_not_authorize_stop(self):
        manager = DoclingManager(state_dir=self.root / "run")
        self.assertFalse(manager.is_running())
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            started, _ = await manager.start(host="127.0.0.1", port=listener.getsockname()[1])
            self.assertFalse(started)
            self.assertTrue((await manager.stop())[0])
            self.assertFalse(manager._pid_file.exists())
            with socket.create_connection(listener.getsockname(), timeout=2):
                pass


class RunnerCleanupTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        scripts = self.root / "scripts" / "docling"
        scripts.mkdir(parents=True)
        self.runner = scripts / "run_compat_check.sh"
        self.runner.write_text((ROOT / "scripts/docling/run_compat_check.sh").read_text())
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.calls = self.root / "calls.jsonl"
        self.events = self.root / "events.log"  # started / probe / checker / validator
        self.env = {
            **os.environ,
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "LANGFLOW_IMAGE": "test-image",
            "CALL_LOG": str(self.calls),
            "EVENT_LOG": str(self.events),
        }
        self.write_executable(
            self.bin / "uv",
            """
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
assert '--state-dir' in args, 'unscoped launcher call'
state = args[args.index('--state-dir') + 1]
with open(os.environ['CALL_LOG'], 'a') as f:
    f.write(json.dumps(args) + '\\n')
if 'start' in args:
    Path(state, 'docling-serve.log').write_text('owned log')
    if os.environ.get('START_RC', '0') == '0':
        with open(os.environ['EVENT_LOG'], 'a') as f:
            f.write('started\\n')
    sys.exit(int(os.environ.get('START_RC', '0')))
""",
        )
        self.write_executable(
            self.bin / "docker",
            """
import os, sys
if '-c' in sys.argv:
    print('2.105.0 1.10.0')
    sys.exit(int(os.environ.get('DISCOVERY_RC', '0')))
with open(os.environ['EVENT_LOG'], 'a') as f:
    f.write('validator\\n')
sys.exit(int(os.environ.get('VALIDATION_RC', '0')))
""",
        )
        # Port is unused until the fake launcher "starts"; afterwards HEALTH_MODE
        # selects ok | delayed (first 2 probes fail) | fail | non200.
        self.write_executable(
            self.bin / "curl",
            """
import os, sys
from pathlib import Path
events = Path(os.environ['EVENT_LOG'])
if not events.exists() or 'started' not in events.read_text().split():
    sys.exit(7)
mode = os.environ.get('HEALTH_MODE', 'ok')
with events.open('a') as f:
    f.write('probe\\n')
probes = events.read_text().split().count('probe')
if mode == 'fail' or (mode == 'delayed' and probes <= 2):
    sys.exit(7)
print('503' if mode == 'non200' else '200', end='')
""",
        )
        self.write_executable(self.bin / "jq", "")
        self.write_executable(
            scripts / "check_docling_api.sh",
            """
import os, socket, sys
from pathlib import Path
with open(os.environ['EVENT_LOG'], 'a') as f:
    f.write('checker\\n')
if 'BARRIER_FD' in os.environ:
    with socket.socket(fileno=int(os.environ['BARRIER_FD'])) as barrier:
        barrier.sendall(b'ready')
        barrier.recv(1)
Path(sys.argv[sys.argv.index('-o') + 1]).write_text('{}')
sys.exit(int(os.environ.get('CHECKER_RC', '0')))
""",
        )

    def tearDown(self):
        self.directory.cleanup()

    def write_executable(self, path, source):
        path.write_text(f"#!{sys.executable}\n{source.lstrip()}")
        path.chmod(0o755)

    def launcher_calls(self):
        return [json.loads(line) for line in self.calls.read_text().splitlines()]

    def assert_private_cleanup(self, expected_start=True):
        calls = self.launcher_calls()
        self.assertEqual(sum("start" in call for call in calls), int(expected_start))
        self.assertEqual(sum("stop" in call for call in calls), 1)
        states = {call[call.index("--state-dir") + 1] for call in calls}
        self.assertEqual(len(states), 1)
        self.assertTrue(Path(states.pop()).is_relative_to(self.root))

    def test_completion_and_failures_use_only_private_cleanup(self):
        for overrides, code in [
            ({}, 0),
            ({"START_RC": "1"}, 1),
            ({"CHECKER_RC": "1"}, 1),
            ({"VALIDATION_RC": "1"}, 1),
            ({"DISCOVERY_RC": "1"}, 1),
        ]:
            with self.subTest(overrides=overrides):
                self.calls.unlink(missing_ok=True)
                self.events.unlink(missing_ok=True)
                result = subprocess.run(
                    ["bash", str(self.runner), str(self.root / "out")],
                    env={**self.env, **overrides},
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(result.returncode, code, result.stdout + result.stderr)
                self.assert_private_cleanup(expected_start="DISCOVERY_RC" not in overrides)

    def run_runner(self, **overrides):
        self.calls.unlink(missing_ok=True)
        self.events.unlink(missing_ok=True)
        return subprocess.run(
            ["bash", str(self.runner), str(self.root / "out")],
            env={**self.env, **overrides},
            capture_output=True,
            text=True,
            timeout=20,
        )

    def event_names(self):
        return self.events.read_text().split() if self.events.exists() else []

    def test_immediate_readiness_runs_checker_and_validation(self):
        result = self.run_runner()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        events = self.event_names()
        self.assertEqual(events.count("probe"), 1)
        self.assertIn("checker", events)
        self.assertIn("validator", events)
        self.assert_private_cleanup()

    def test_delayed_readiness_waits_then_proceeds(self):
        result = self.run_runner(HEALTH_MODE="delayed", DOCLING_READY_TIMEOUT="10")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        events = self.event_names()
        self.assertEqual(events.count("probe"), 3)
        self.assertLess(events.index("probe"), events.index("checker"))
        self.assertIn("validator", events)
        self.assert_private_cleanup()

    def test_readiness_timeout_is_a_startup_failure(self):
        for mode in ("fail", "non200"):
            with self.subTest(mode=mode):
                result = self.run_runner(HEALTH_MODE=mode, DOCLING_READY_TIMEOUT="2")
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("did not become ready within 2s", result.stderr)
                self.assertIn("start.log", result.stderr)
                self.assertIn("docling-serve.log", result.stderr)
                self.assertNotIn("NOT COMPATIBLE", result.stdout + result.stderr)
                events = self.event_names()
                self.assertNotIn("checker", events)
                self.assertNotIn("validator", events)
                self.assertGreaterEqual(events.count("probe"), 2)
                self.assert_private_cleanup()
                self.assertEqual((self.root / "out" / "docling-serve.log").read_text(), "owned log")

    def test_launcher_failure_is_reported_before_readiness(self):
        result = self.run_runner(START_RC="1")
        self.assertEqual(result.returncode, 1)
        self.assertIn("failed to start", result.stderr)
        self.assertEqual(self.event_names(), [])
        self.assert_private_cleanup()

    def test_invalid_ready_timeout_fails_clearly(self):
        for value in ("0", "-1", "abc", "1.5"):
            with self.subTest(value=value):
                result = self.run_runner(DOCLING_READY_TIMEOUT=value)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn("invalid DOCLING_READY_TIMEOUT", result.stderr)
                self.assertFalse(self.calls.exists())

    def test_signals_preserve_status_and_use_private_cleanup(self):
        for sig, expected in [(signal.SIGTERM, 143), (signal.SIGINT, 130)]:
            with self.subTest(signal=sig):
                self.calls.unlink(missing_ok=True)
                self.events.unlink(missing_ok=True)
                parent, child = socket.socketpair()
                with parent, child:
                    parent.settimeout(10)
                    process = POPEN(
                        ["bash", str(self.runner), str(self.root / "out")],
                        env={**self.env, "BARRIER_FD": str(child.fileno())},
                        pass_fds=(child.fileno(),),
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                    )
                    try:
                        self.assertEqual(parent.recv(5), b"ready")
                        process.send_signal(sig)
                        parent.sendall(b"x")
                        output, _ = process.communicate(timeout=15)
                        self.assertEqual(process.returncode, expected, output)
                        self.assert_private_cleanup()
                    finally:
                        if process.poll() is None:
                            process.kill()
                            process.communicate(timeout=5)


if __name__ == "__main__":
    unittest.main()
