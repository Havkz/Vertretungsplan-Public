"""Offline regression tests: no tokens, Discord calls or statistics writes."""

import ast
import logging
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import start


class RestartTests(unittest.TestCase):
    def test_each_bot_restarts_after_exit(self):
        for name, script in start.SCRIPTS:
            for exit_code in (0, 1):
                with self.subTest(bot=name, exit_code=exit_code):
                    process = start.ManagedProcess(name, script, sys.executable)
                    process.proc = Mock(poll=Mock(return_value=exit_code))
                    with patch.object(start.time, "monotonic", return_value=100), \
                            patch.object(start.subprocess, "Popen") as launch:
                        process.check()
                        process.check()
                        launch.assert_not_called()
                    with patch.object(start.time, "monotonic", return_value=110), \
                            patch.object(start.subprocess, "Popen") as launch:
                        process.check()
                        launch.assert_called_once_with(
                            [sys.executable, str(start.BASE_DIR / script)],
                            cwd=str(start.BASE_DIR),
                        )

    def test_crash_loop_recovers_after_cooldown(self):
        process = start.ManagedProcess("test", "test.py", sys.executable)
        process.proc = Mock(poll=Mock(return_value=1))
        process._restart_times = [99] * start.MAX_FAST_RESTARTS
        with patch.object(start.time, "monotonic", return_value=100):
            process.check()
        with patch.object(start.time, "monotonic", return_value=159), \
                patch.object(start.subprocess, "Popen") as launch:
            process.check()
            launch.assert_not_called()
        with patch.object(start.time, "monotonic", return_value=160), \
                patch.object(start.subprocess, "Popen") as launch:
            process.check()
            launch.assert_called_once()
        process.proc = Mock(poll=Mock(return_value=1))
        with patch.object(start.time, "monotonic", return_value=161):
            process.check()
        self.assertEqual(process._restart_at, 171)

    def test_launch_error_does_not_stop_other_bots(self):
        process = start.ManagedProcess("test", "test.py", sys.executable)
        with patch.object(start.time, "monotonic", return_value=100), \
                patch.object(start.subprocess, "Popen", side_effect=OSError("unavailable")):
            process.start()
        self.assertIsNone(process.proc)
        with patch.object(start.time, "monotonic", return_value=160), \
                patch.object(start.subprocess, "Popen") as launch:
            process.check()
            launch.assert_called_once()

    def test_real_subprocess_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / "crash.py"
            script.write_text("raise SystemExit(1)\n", encoding="utf-8")
            process = start.ManagedProcess("test", str(script), sys.executable)
            try:
                process.start()
                first_pid = process.proc.pid
                self.assertEqual(process.proc.wait(timeout=10), 1)
                process.check()
                with patch.object(start.time, "monotonic", return_value=process._restart_at):
                    process.check()
                self.assertNotEqual(process.proc.pid, first_pid)
                self.assertEqual(process.proc.wait(timeout=10), 1)
            finally:
                process.stop()

    def test_presence_retries_and_stops_for_both_bots(self):
        # Load only the entry functions to avoid config, imports and startup side effects.
        login_failure = type("LoginFailure", (Exception,), {})
        intents_failure = type("PrivilegedIntentsRequired", (Exception,), {})
        for script in ("schedule_analytics.py", "schedule_updates.py"):
            for outcome in (OSError("DNS unavailable"), None,
                            login_failure("invalid token"), intents_failure("disabled intent")):
                with self.subTest(bot=script, outcome=outcome):
                    tree = ast.parse((start.BASE_DIR / script).read_text(encoding="utf-8"))
                    functions = [node for node in tree.body if isinstance(node, ast.FunctionDef)
                                 and node.name in ("_run_presence_bot", "_shutdown_presence")]
                    stopped = threading.Event()
                    clients = []

                    def create_client(**kwargs):
                        client = Mock()
                        client.event.side_effect = lambda handler: handler
                        if not clients:
                            client.run.side_effect = outcome
                        else:
                            client.run.side_effect = lambda *args, **kw: stopped.set()
                        clients.append(client)
                        return client

                    namespace = {
                        "discord": SimpleNamespace(
                            Intents=SimpleNamespace(default=SimpleNamespace),
                            Client=create_client, Message=object,
                            LoginFailure=login_failure, PrivilegedIntentsRequired=intents_failure,
                        ),
                        "log": logging.getLogger("restart-test"),
                        "_presence_client": None,
                        "_presence_stop_event": stopped,
                        "_PRESENCE_RETRY_DELAY": 0,
                    }
                    exec(compile(ast.Module(body=functions, type_ignores=[]), script, "exec"), namespace)
                    namespace["_run_presence_bot"]("fake-token")
                    expected_clients = 1 if isinstance(outcome, (login_failure, intents_failure)) else 2
                    self.assertEqual(len(clients), expected_clients)
                    self.assertIsNone(namespace["_presence_client"])
                    stopped.clear()
                    namespace["_shutdown_presence"]()
                    self.assertTrue(stopped.is_set())
                    namespace["_run_presence_bot"]("fake-token")
                    self.assertEqual(len(clients), expected_clients)

    def test_portal_outage_retries_without_restarting_discord(self):
        tree = ast.parse((start.BASE_DIR / "schedule_updates.py").read_text(encoding="utf-8"))
        checker = next(node for node in tree.body
                       if isinstance(node, ast.ClassDef) and node.name == "VertretungsplanChecker")
        method = next(node for node in checker.body
                      if isinstance(node, ast.FunctionDef) and node.name == "start")
        namespace = {"log": logging.getLogger("restart-test"), "time": SimpleNamespace(sleep=Mock())}
        exec(compile(ast.Module(body=[method], type_ignores=[]), "schedule_updates.py", "exec"), namespace)
        for interval, expected_delay in ((300, 300), (1, 60)):
            with self.subTest(interval=interval):
                namespace["time"].sleep.reset_mock()
                instance = SimpleNamespace(
                    _cfg={"moodle_user": "test", "moodle_pass": "test", "check_interval": interval},
                    _client=Mock(login=Mock(side_effect=[False, False, True])),
                    _lehrer=Mock(), _log_startup=Mock(), _loop=Mock(),
                )
                namespace["start"](instance)
                self.assertEqual(instance._client.login.call_count, 3)
                self.assertEqual(namespace["time"].sleep.call_count, 2)
                namespace["time"].sleep.assert_called_with(expected_delay)
                instance._lehrer.aktualisieren.assert_called_once()
                instance._loop.assert_called_once()


if __name__ == "__main__":
    unittest.main()
