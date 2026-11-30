"""라이브 Sabre 없이 CLI 제어와 공통 엔진 연결을 검증한다."""
import io
import json
import os
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import sabre_cli as cli


class PauseTest(unittest.TestCase):
    def test_commands_and_shared_wait(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(cli, "LOGS_DIR", Path(tmp)):
            root = Path(tmp)
            self.assertFalse(cli.request_pause(True)["ok"])
            cli._write_json(root / "batch.lock", {"pid": os.getpid(), "pauseControl": True})
            changes = []
            pause = cli.FilePause(root / f"pause_{os.getpid()}", changes.append)
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(cli.main(["--pause"]), 0)
            self.assertEqual(json.loads(output.getvalue())["status"], "pause_requested")
            self.assertTrue(pause.is_set())
            stop = threading.Event()
            done = threading.Event()
            worker = threading.Thread(target=lambda: (cli.t.wait_for_resume(stop, pause), done.set()))
            worker.start()
            try:
                self.assertFalse(done.wait(0.15))
                self.assertTrue(cli.request_pause(False)["ok"])
                self.assertTrue(done.wait(2))
            finally:
                stop.set()
                worker.join(2)
            self.assertEqual(changes, [True, False])
            cli._write_json(root / "batch.lock", {"pid": os.getpid()})
            self.assertFalse(cli.request_pause(True)["ok"])

    def test_main_wiring_status_and_cleanup(self):
        route = {"routeGroup": "ICN-TAO", "region": "TAO", "origin": "ICN",
                 "destination": "TAO", "airline": "KE", "depFlight": "KE843",
                 "retFlight": "KE844", "days": [2], "endDate": "2026-12-02"}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def run(*args, **kwargs):
                self.assertTrue(cli.request_pause(True)["ok"])
                self.assertTrue(kwargs["pause"].is_set())
                status = cli.read_batch_status(logs_dir=root)
                self.assertEqual(status["status"], "paused")
                self.assertNotIn("finishedAt", status)
                self.assertTrue(cli.request_pause(False)["ok"])
                self.assertFalse(kwargs["pause"].is_set())
                raise RuntimeError("simulated failure")
            with patch.object(cli, "LOGS_DIR", root), patch.object(cli.c, "load_routes", return_value=[route]), \
                 patch.object(cli, "load_config", return_value={"outputRoot": str(root)}), \
                 patch.object(cli.t, "run_job", side_effect=run), redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(["--all", "--start", "2026-12-01"]), 1)
            self.assertFalse((root / "batch.lock").exists())
            self.assertFalse(list(root.glob("pause_*")))

    def test_malformed_lock_is_not_deleted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "batch.lock").touch()
            self.assertEqual(cli._read_active_lock(root), -1)
            self.assertTrue((root / "batch.lock").exists())

    def test_paused_dead_process_is_crashed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cli._write_json(root / "batch_20261126.json", {"status": "paused", "pid": 123, "ok": True})
            with patch.object(cli, "_pid_alive", return_value=False):
                self.assertEqual(cli.read_batch_status("20261126", root)["status"], "crashed")

    def test_dead_lock_preserved_and_completion_race_returns_json(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(cli, "LOGS_DIR", Path(tmp)):
            root = Path(tmp)
            cli._write_json(root / "batch.lock", {"pid": 123})
            with patch.object(cli, "_pid_alive", return_value=False):
                self.assertEqual(cli._read_active_lock(root), -1)
            self.assertTrue((root / "batch.lock").exists())
            (root / "batch.lock").unlink()
            with patch.object(cli, "_read_active_lock", return_value=123):
                self.assertFalse(cli.request_pause(True)["ok"])

    def test_pause_does_not_load_routes_or_login(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(cli, "LOGS_DIR", Path(tmp)), \
             patch.object(cli.c, "load_routes") as routes, patch.object(cli.t, "launch_and_login") as login, \
             redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["--pause"]), 1)
            routes.assert_not_called()
            login.assert_not_called()


if __name__ == "__main__":
    unittest.main()
