"""Nightly window, queue selection, timeout, and interruption tests."""
from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from config.settings import Settings
from self_update.locking import UpdateLock, UpdateLocked
from self_update.nightly import (
    NightlyRunner,
    in_nightly_window,
    mark_interrupted,
    main,
    parse_nightly_time,
    run_worker,
)
from self_update.report import ReportWriter
from self_update.requests import UpdateRequestManager, UpdateRunManager
from storage.database import Database


class FakeProcess:
    pid = 4321

    def __init__(self, *, timeout: bool = False, returncode: int = 0) -> None:
        self.timeout = timeout
        self.returncode = returncode
        self.terminated = False

    def wait(self, timeout=None):
        if self.timeout:
            raise subprocess.TimeoutExpired("worker", timeout)
        return self.returncode

    def poll(self):
        return self.returncode


class NightlyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.settings = Settings(
            base_dir=self.root,
            data_dir=self.root / "data",
            logs_dir=self.root / "logs",
            db_path=self.root / "data" / "test.db",
            key_dir=self.root / "data" / ".keys",
            offline=True,
            self_update_nightly_time="03:00",
            self_update_total_timeout=1,
        )
        self.db = Database(self.settings.db_path)
        self.requests = UpdateRequestManager(self.db)

    def tearDown(self) -> None:
        self.db.close()
        self.temp.cleanup()

    def _request(self, title: str):
        return self.requests.create(
            source="SELF_REFLECTION", title=title, reason="测试",
            evidence=["conv-1"], acceptance="完成", risk_level="LOW",
        )

    def test_nightly_window_requires_scheduled_hour(self) -> None:
        self.assertTrue(in_nightly_window(datetime(2026, 11, 26, 3, 0), "03:00"))
        self.assertTrue(in_nightly_window(datetime(2026, 11, 26, 3, 59), "03:00"))
        self.assertFalse(in_nightly_window(datetime(2026, 11, 26, 4, 0), "03:00"))
        with self.assertRaises(ValueError):
            parse_nightly_time("25:00")

    def test_no_queued_request_never_spawns_worker(self) -> None:
        spawner = Mock()
        runner = NightlyRunner(
            self.settings,
            spawner=spawner,
            clock=lambda: datetime(2026, 11, 26, 3, 30),
        )
        result = runner.run()
        self.assertEqual(result.status, "NO_REQUEST")
        spawner.assert_not_called()

    def test_daytime_run_never_reads_queue_or_spawns_worker(self) -> None:
        spawner = Mock()
        runner = NightlyRunner(
            self.settings,
            spawner=spawner,
            clock=lambda: datetime(2026, 11, 26, 12, 0),
        )
        self.assertEqual(runner.run().status, "OUTSIDE_WINDOW")
        spawner.assert_not_called()

    def test_only_oldest_queued_request_is_processed(self) -> None:
        first = self._request("first")
        self._request("second")
        spawner = Mock(return_value=FakeProcess())
        runner = NightlyRunner(
            self.settings,
            spawner=spawner,
            clock=lambda: datetime(2026, 11, 26, 3, 30),
        )
        result = runner.run()
        self.assertEqual(result.status, "COMPLETED")
        spawner.assert_called_once_with(first["id"])

    def test_nightly_scheduler_lock_is_separate_from_update_lock(self) -> None:
        runner = NightlyRunner(
            self.settings, clock=lambda: datetime(2026, 11, 26, 3, 30)
        )
        self.assertEqual(runner.lock_path.name, "nightly.lock")
        spawner = Mock()
        runner.spawner = spawner
        with UpdateLock(runner.lock_path):
            with self.assertRaises(UpdateLocked):
                runner.run()
        spawner.assert_not_called()

    def test_worker_cli_refuses_daytime_execution(self) -> None:
        with patch("self_update.nightly.load_settings", return_value=self.settings), patch(
            "self_update.nightly.in_nightly_window", return_value=False
        ), patch("self_update.nightly.SystemCoordinator") as coordinator:
            self.assertEqual(main(["--worker", "req-1"]), 2)
        coordinator.assert_not_called()

    def test_worker_holds_update_lock_through_automatic_apply(self) -> None:
        lock_path = self.settings.data_dir / "self_update" / "update.lock"
        result = SimpleNamespace(
            request={"status": "PENDING_HUMAN"}, run={"id": "run-1"}
        )
        system = Mock()
        system.self_update_release.lock_path = lock_path
        system.self_update_executor.process.return_value = result

        def assert_locked(run_id):
            self.assertEqual(run_id, "run-1")
            with self.assertRaises(UpdateLocked):
                with UpdateLock(lock_path):
                    self.fail("automatic apply ran without the update lock")

        system.self_update_release.approve_automatic_locked.side_effect = assert_locked
        with patch("self_update.nightly.SystemCoordinator", return_value=system):
            returned = run_worker(self.settings, "req-1")
        self.assertIs(returned, result)
        system.self_update_release.approve_automatic_locked.assert_called_once_with("run-1")
        system.shutdown.assert_called_once_with()

    def test_worker_does_not_auto_apply_rejected_result(self) -> None:
        result = SimpleNamespace(
            request={"status": "REJECTED"}, run={"id": "run-1"}
        )
        system = Mock()
        system.self_update_release.lock_path = (
            self.settings.data_dir / "self_update" / "update.lock"
        )
        system.self_update_executor.process.return_value = result
        with patch("self_update.nightly.SystemCoordinator", return_value=system):
            run_worker(self.settings, "req-1")
        system.self_update_release.approve_automatic_locked.assert_not_called()

    def test_approved_interruption_invokes_release_recovery(self) -> None:
        request = self._request("interrupted auto apply")
        self.requests.transition(request["id"], "RUNNING")
        self.requests.transition(request["id"], "PENDING_HUMAN")
        self.requests.transition(request["id"], "APPROVED")
        runs = UpdateRunManager(self.db)
        run = runs.create(request["id"])
        runs.finish(
            run["id"], status="APPROVED",
            release_result={"status": "backed_up", "snapshot_id": "release-1"},
        )
        report = ReportWriter(self.settings).write(
            run, request, status="PENDING_HUMAN"
        )
        runs.finish(run["id"], status="APPROVED", report_path=str(report))
        with patch(
            "self_update.release.ReleaseManager.recover_interrupted_release_locked"
        ) as recover:
            mark_interrupted(self.settings, request["id"], "自动发布总超时")
        recover.assert_called_once_with(run["id"], "自动发布总超时")
        self.assertEqual(self.requests.get(request["id"])["status"], "APPROVED")
        interrupted = runs.get(run["id"])
        self.assertEqual(interrupted["status"], "APPROVED")
        state = json.loads(interrupted["release_result"])
        self.assertEqual(state["status"], "interrupted")
        self.assertEqual(state["snapshot_id"], "release-1")
        self.assertIn("自动处理与发布结果", report.read_text(encoding="utf-8"))

    def test_approved_interruption_before_snapshot_invokes_release_recovery(self) -> None:
        request = self._request("interrupted before backup")
        self.requests.transition(request["id"], "RUNNING")
        self.requests.transition(request["id"], "PENDING_HUMAN")
        self.requests.transition(request["id"], "APPROVED")
        runs = UpdateRunManager(self.db)
        run = runs.create(request["id"])
        runs.finish(
            run["id"], status="APPROVED",
            release_result={"status": "auto_approved"},
        )
        with patch(
            "self_update.release.ReleaseManager.recover_interrupted_release_locked"
        ) as recover:
            mark_interrupted(self.settings, request["id"], "自动发布总超时")
        recover.assert_called_once_with(run["id"], "自动发布总超时")
        self.assertEqual(self.requests.get(request["id"])["status"], "APPROVED")
        self.assertEqual(
            json.loads(runs.get(run["id"])["release_result"])["status"],
            "interrupted",
        )

    def test_timeout_terminates_worker_and_marks_request_rejected(self) -> None:
        request = self._request("timeout")
        process = FakeProcess(timeout=True)
        runner = NightlyRunner(
            self.settings,
            spawner=Mock(return_value=process),
            clock=lambda: datetime(2026, 11, 26, 3, 30),
        )
        with patch.object(runner, "_terminate") as terminate, patch(
            "self_update.nightly.mark_interrupted"
        ) as interrupted:
            result = runner.run()
        self.assertEqual(result.status, "TIMEOUT")
        terminate.assert_called_once_with(process)
        interrupted.assert_called_once()
        self.assertEqual(interrupted.call_args.args[1], request["id"])

    def test_worker_lock_conflict_keeps_request_queued(self) -> None:
        request = self._request("worker lock conflict")
        process = FakeProcess(returncode=75)
        runner = NightlyRunner(
            self.settings,
            spawner=Mock(return_value=process),
            clock=lambda: datetime(2026, 11, 26, 3, 30),
        )
        with patch("self_update.nightly.mark_interrupted") as interrupted:
            result = runner.run()
        self.assertEqual(result.status, "BUSY")
        interrupted.assert_not_called()
        self.assertEqual(self.requests.get(request["id"])["status"], "QUEUED")

    def test_interrupted_request_cleans_recorded_workspace(self) -> None:
        request = self._request("interrupted cleanup")
        self.requests.transition(request["id"], "RUNNING")
        runs = UpdateRunManager(self.db)
        run = runs.create(request["id"])
        workspace_temp = tempfile.TemporaryDirectory(prefix="elysia-update-")
        self.addCleanup(workspace_temp.cleanup)
        worktree = Path(workspace_temp.name) / "worktree"
        worktree.mkdir()
        (worktree / "partial.py").write_text("partial", encoding="utf-8")
        runs.finish(run["id"], status="RUNNING", branch_or_dir=str(worktree))
        mark_interrupted(self.settings, request["id"], "总超时")
        self.assertFalse(Path(workspace_temp.name).exists())
        self.assertEqual(runs.get(run["id"])["status"], "REJECTED")

    def test_interrupted_request_and_run_are_rejected(self) -> None:
        request = self._request("interrupted")
        self.requests.transition(request["id"], "RUNNING")
        run = UpdateRunManager(self.db).create(request["id"])
        mark_interrupted(self.settings, request["id"], "总超时")
        self.assertEqual(self.requests.get(request["id"])["status"], "REJECTED")
        self.assertEqual(UpdateRunManager(self.db).get(run["id"])["status"], "REJECTED")


if __name__ == "__main__":
    unittest.main()
