from __future__ import annotations

import argparse
import contextlib
import io
import json
import multiprocessing
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts import workspace_supervisor as supervisor


SOURCE_ROOT = Path(__file__).resolve().parents[1]


def _concurrent_claim_worker(root: str, task_id: str, path: str, queue) -> None:
    try:
        supervisor.configure_root(Path(root))
        args = argparse.Namespace(
            task_id=task_id,
            session_id=task_id,
            agent_id="",
            agent="test-worker",
            paths=[path],
            note="concurrent lock regression",
        )
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = supervisor.command_claim(args)
        queue.put((task_id, code, ""))
    except Exception as error:  # pragma: no cover - reported through the queue
        queue.put((task_id, 99, repr(error)))


class WorkspaceSupervisorTests(unittest.TestCase):
    def setUp(self) -> None:
        self._original_root = supervisor.ROOT
        self._temporary = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._temporary.name).resolve()
        supervisor.configure_root(self.root)
        self.save_state(
            {
                "version": 1,
                "created_at": supervisor.now(),
                "baseline": {"head": "test-head", "dirty_paths": []},
                "claims": [],
            }
        )

    def tearDown(self) -> None:
        supervisor.configure_root(self._original_root)
        self._temporary.cleanup()

    def save_state(self, state: dict) -> None:
        supervisor.save_state(state)

    def add_claim(
        self,
        task_id: str = "owner",
        session_id: str = "owner-session",
        paths: list[str] | None = None,
        agent_id: str = "",
    ) -> None:
        args = argparse.Namespace(
            task_id=task_id,
            session_id=session_id,
            agent_id=agent_id,
            agent="general-purpose",
            paths=paths or ["claimed.txt"],
            note="test claim",
        )
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = supervisor.command_claim(args)
        self.assertEqual(code, 0)

    def add_raw_claim(
        self,
        task_id: str,
        session_id: str,
        paths: list[str],
        agent_id: str = "",
    ) -> None:
        with supervisor.state_lock():
            state = supervisor._load_state_unlocked()
            claim = {
                "task_id": task_id,
                "session_id": session_id,
                "agent": "test",
                "paths": paths,
                "note": "raw fixture",
                "created_at": supervisor.now(),
            }
            if agent_id:
                claim["agent_id"] = agent_id
            state["claims"].append(claim)
            supervisor._save_state_unlocked(state)

    def run_hook(self, event: dict) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        stdin = io.StringIO(json.dumps(event, ensure_ascii=False))
        with (
            mock.patch.object(sys, "stdin", stdin),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            code = supervisor.command_hook(argparse.Namespace())
        return code, stdout.getvalue(), stderr.getvalue()

    def pre_tool(
        self,
        tool_name: str,
        tool_input: dict,
        *,
        session_id: str = "owner-session",
        agent_id: str = "",
        cwd: Path | None = None,
    ) -> tuple[int, str, str]:
        return self.run_hook(
            {
                "hook_event_name": "PreToolUse",
                "tool_name": tool_name,
                "tool_input": tool_input,
                "session_id": session_id,
                "agent_id": agent_id,
                "cwd": str(cwd or self.root),
            }
        )

    def test_normalize_path_rejects_traversal_absolute_and_control_plane(self) -> None:
        for raw in ("../outside.txt", "docs/../file.txt", str(self.root / "file.txt")):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                supervisor.normalize_path(raw)
        for raw in (".git/config", ".qoder/settings.json"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                supervisor.normalize_path(raw)
        self.assertEqual(
            supervisor.normalize_path(".git/info/exclude").lower(), ".git/info/exclude"
        )

    def test_workspace_relative_rejects_traversal_and_symlink_escape(self) -> None:
        self.assertEqual(
            supervisor.workspace_relative(str(self.root / "nested" / "file.txt"), self.root),
            "nested/file.txt",
        )
        self.assertIsNone(supervisor.workspace_relative("../outside.txt", self.root))
        outside = self.root.parent / f"{self.root.name}-outside"
        outside.mkdir()
        link = self.root / "escape-link"
        try:
            link.symlink_to(outside, target_is_directory=True)
        except OSError as error:
            self.skipTest(f"symlink unavailable: {error}")
        with self.assertRaises(ValueError):
            supervisor.normalize_path("escape-link/secret.txt")
        self.assertIsNone(
            supervisor.workspace_relative(str(link / "secret.txt"), self.root)
        )

    def test_external_runtime_file_is_limited_to_one_exact_path(self) -> None:
        relative = "runtime/qq-bridge-config.json"
        expected = supervisor.EXTERNAL_RUNTIME_PATHS[relative]
        self.assertEqual(supervisor.normalize_path(relative), relative)
        self.assertEqual(supervisor.workspace_relative(str(expected), self.root), relative)
        self.assertIsNone(
            supervisor.workspace_relative(str(expected.with_name("other.json")), self.root)
        )
        self.add_claim(paths=[relative])
        code, _, stderr = self.pre_tool(
            "Edit",
            {
                "file_path": str(expected),
                "old_string": "before",
                "new_string": "after",
            },
        )
        self.assertEqual(code, 0, stderr)
        code, _, stderr = self.pre_tool(
            "Edit",
            {
                "file_path": str(expected.with_name("other.json")),
                "old_string": "before",
                "new_string": "after",
            },
        )
        self.assertEqual(code, 2)
        self.assertIn("path_outside_workspace", stderr)

    def test_direct_control_plane_is_not_exempt(self) -> None:
        code, _, stderr = self.pre_tool(
            "Write",
            {"file_path": str(self.root / ".qoder" / "settings.json"), "content": "{}"},
        )
        self.assertEqual(code, 2)
        self.assertIn("control_plane_not_claimable", stderr)

        self.add_claim(paths=[".git/info/exclude"])
        code, _, stderr = self.pre_tool(
            "Edit",
            {"file_path": str(self.root / ".git" / "info" / "exclude"), "old_string": "a", "new_string": "b"},
        )
        self.assertEqual(code, 0, stderr)

    def test_bind_and_release_require_the_owning_session(self) -> None:
        self.add_claim()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            bind = supervisor.command_bind(
                argparse.Namespace(task_id="owner", session_id="intruder", agent_id="")
            )
            release = supervisor.command_release(
                argparse.Namespace(task_id="owner", session_id="intruder", paths=None)
            )
        self.assertEqual(bind, 1)
        self.assertEqual(release, 1)
        self.assertEqual(len(supervisor.load_state()["claims"]), 1)

        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            bind = supervisor.command_bind(
                argparse.Namespace(task_id="owner", session_id="owner-session", agent_id="")
            )
            release = supervisor.command_release(
                argparse.Namespace(task_id="owner", session_id="owner-session", paths=None)
            )
        self.assertEqual(bind, 0)
        self.assertEqual(release, 0)
        self.assertEqual(supervisor.load_state()["claims"], [])

    def test_session_id_is_mandatory_for_claim_bind_and_release(self) -> None:
        parser = supervisor.build_parser()
        commands = (
            ["claim", "--task-id", "x", "--agent", "Qoder", "--paths", "x.txt"],
            ["bind", "--task-id", "x"],
            ["release", "--task-id", "x"],
        )
        for command in commands:
            with self.subTest(command=command[0]), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    parser.parse_args(command)

    def test_subagent_stop_does_not_release_parent_claims(self) -> None:
        self.add_claim(task_id="parent", session_id="parent-session", paths=["parent.txt"])
        self.add_claim(
            task_id="child",
            session_id="child-agent",
            paths=["child.txt"],
            agent_id="child-agent",
        )
        self.add_claim(
            task_id="child-agent",
            session_id="parent-session",
            paths=["parent-task-id.txt"],
        )
        code, _, stderr = self.run_hook(
            {
                "hook_event_name": "SubagentStop",
                "session_id": "parent-session",
                "agent_id": "child-agent",
                "cwd": str(self.root),
            }
        )
        self.assertEqual(code, 0, stderr)
        remaining = {claim["task_id"] for claim in supervisor.load_state()["claims"]}
        self.assertEqual(remaining, {"parent", "child-agent"})

    def test_session_end_releases_only_the_parent_session(self) -> None:
        self.add_claim(task_id="parent", session_id="parent-session", paths=["parent.txt"])
        self.add_claim(
            task_id="child",
            session_id="child-agent",
            paths=["child.txt"],
            agent_id="child-agent",
        )
        code, _, stderr = self.run_hook(
            {
                "hook_event_name": "SessionEnd",
                "session_id": "parent-session",
                "agent_id": "child-agent",
                "cwd": str(self.root),
            }
        )
        self.assertEqual(code, 0, stderr)
        remaining = {claim["task_id"] for claim in supervisor.load_state()["claims"]}
        self.assertEqual(remaining, {"child"})

    def test_file_changed_writer_must_match_owner(self) -> None:
        self.add_claim()
        base = {
            "hook_event_name": "FileChanged",
            "file_path": str(self.root / "claimed.txt"),
            "cwd": str(self.root),
        }
        code, stdout, stderr = self.run_hook({**base, "session_id": "owner-session"})
        self.assertEqual(code, 0, stderr)
        self.assertEqual(stdout, "")

        code, stdout, stderr = self.run_hook({**base, "session_id": "intruder"})
        self.assertEqual(code, 0, stderr)
        self.assertIn("CONFLICT", json.loads(stdout)["hookSpecificOutput"]["additionalContext"])

        code, stdout, stderr = self.run_hook(base)
        self.assertEqual(code, 0, stderr)
        self.assertIn("UNVERIFIED", json.loads(stdout)["hookSpecificOutput"]["additionalContext"])

        code, stdout, stderr = self.run_hook(
            {**base, "session_id": "owner-session", "agent_id": "other-agent"}
        )
        self.assertEqual(code, 0, stderr)
        self.assertIn("CONFLICT", json.loads(stdout)["hookSpecificOutput"]["additionalContext"])

    def test_pretooluse_exceptions_fail_closed_but_other_events_do_not(self) -> None:
        event = {
            "hook_event_name": "PreToolUse",
            "tool_name": "Write",
            "tool_input": {"file_path": str(self.root / "claimed.txt"), "content": "x"},
            "session_id": "owner-session",
            "cwd": str(self.root),
        }
        with mock.patch.object(supervisor, "load_state", side_effect=RuntimeError("boom")):
            code, _, stderr = self.run_hook(event)
            self.assertEqual(code, 2)
            self.assertIn("boom", stderr)
            code, _, stderr = self.run_hook(
                {
                    "hook_event_name": "FileChanged",
                    "file_path": str(self.root / "claimed.txt"),
                    "session_id": "owner-session",
                    "cwd": str(self.root),
                }
            )
            self.assertEqual(code, 1)
            self.assertIn("boom", stderr)

    def test_pretooluse_missing_input_and_path_traversal_fail_closed(self) -> None:
        code, _, _ = self.pre_tool("Write", {})
        self.assertEqual(code, 2)
        code, _, stderr = self.pre_tool(
            "Write", {"file_path": str(self.root / ".." / "outside.txt"), "content": "x"}
        )
        self.assertEqual(code, 2)
        self.assertIn("path_outside_workspace", stderr)

    def test_supervisor_exemption_requires_one_complete_command(self) -> None:
        exact = "python scripts/workspace_supervisor.py status"
        self.assertTrue(supervisor.assess_bash_command(exact, self.root).read_only)
        code, _, stderr = self.pre_tool("Bash", {"command": exact}, session_id="reader")
        self.assertEqual(code, 0, stderr)

        bypasses = (
            "python scripts/workspace_supervisor.py status; touch escaped.txt",
            "python scripts/workspace_supervisor.py status && touch escaped.txt",
            "python scripts/workspace_supervisor.py status | tee escaped.txt",
            "python scripts/workspace_supervisor.py status > escaped.txt",
            "python scripts/workspace_supervisor.py status\nrm escaped.txt",
            "python other/workspace_supervisor.py status",
            "python scripts/workspace_supervisor.py status extra",
        )
        for command in bypasses:
            with self.subTest(command=command):
                self.assertFalse(supervisor.assess_bash_command(command, self.root).read_only)
        code, _, stderr = self.pre_tool(
            "Bash", {"command": bypasses[0]}, session_id="reader"
        )
        self.assertEqual(code, 2, stderr)

    def test_bash_known_writes_are_authorized_by_target_path(self) -> None:
        self.add_claim(paths=["claimed.txt"])
        code, _, stderr = self.pre_tool(
            "Bash", {"command": "echo data > claimed.txt"}
        )
        self.assertEqual(code, 0, stderr)
        code, _, stderr = self.pre_tool("Bash", {"command": "touch other.txt"})
        self.assertEqual(code, 2)
        self.assertIn("bash_path_not_claimed", stderr)
        code, _, stderr = self.pre_tool(
            "Bash", {"command": "touch claimed.txt && touch other.txt"}
        )
        self.assertEqual(code, 2)
        code, _, stderr = self.pre_tool(
            "Bash", {"command": "git status"}, session_id="reader"
        )
        self.assertEqual(code, 0, stderr)

    def test_compound_cd_cannot_change_the_authorized_target_directory(self) -> None:
        (self.root / "nested").mkdir()
        self.add_claim(paths=["file.txt"])
        command = "cd nested && touch file.txt"
        assessment = supervisor.assess_bash_command(command, self.root)
        self.assertTrue(assessment.fail_closed)
        code, _, stderr = self.pre_tool("Bash", {"command": command})
        self.assertEqual(code, 2)
        self.assertIn("bash_cd_with_segments_unsupported", stderr)

    def test_git_commit_is_allowlisted_only_with_active_claim(self) -> None:
        self.add_claim(paths=["claimed.txt"])
        command = "git commit -m 'fix: supervised commit'"
        assessment = supervisor.assess_bash_command(command, self.root)
        self.assertFalse(assessment.read_only)
        self.assertTrue(assessment.git_commit, assessment)
        self.assertFalse(assessment.fail_closed)
        code, _, stderr = self.pre_tool("Bash", {"command": command})
        self.assertEqual(code, 0, stderr)

        code, _, stderr = self.pre_tool(
            "Bash", {"command": command}, session_id="unclaimed-session"
        )
        self.assertEqual(code, 2)
        self.assertIn("git_commit_not_claimed", stderr)

        for forbidden in (
            "git commit --amend",
            "git commit --no-verify",
            "git commit --no-gpg-sign",
            "git reset --hard",
            "git clean -f",
        ):
            with self.subTest(command=forbidden):
                self.assertTrue(
                    supervisor.assess_bash_command(forbidden, self.root).fail_closed
                )

    def test_formal_release_commands_are_narrowly_allowlisted(self) -> None:
        for command in (
            "curl -sS --max-time 3 http://127.0.0.1:8765/health",
            "tasklist /FI \"IMAGENAME eq elysia_frontend.exe\"",
            "netstat -ano -p tcp",
            "sha256sum frontend/build/windows/x64/runner/Release/elysia_frontend.exe",
        ):
            with self.subTest(command=command):
                self.assertTrue(supervisor.assess_bash_command(command, self.root).read_only)
        self.assertTrue(
            supervisor.assess_bash_command(
                "curl -X POST http://127.0.0.1:8765/health", self.root
            ).fail_closed
        )

        backup = supervisor.assess_bash_command(
            "python scripts/maintenance.py backup", self.root
        )
        self.assertEqual(backup.paths, ("data/backups",))
        kill = supervisor.assess_bash_command("taskkill /PID 1234 /F", self.root)
        self.assertEqual(kill.release_action, "process_control")
        self.assertEqual(
            supervisor.assess_bash_command(
                "taskkill //PID 1234 //F", self.root
            ).release_action,
            "process_control",
        )
        self.assertTrue(
            supervisor.assess_bash_command(
                "taskkill /IM python.exe /F", self.root
            ).fail_closed
        )
        start = supervisor.assess_bash_command(
            "powershell -NoProfile -ExecutionPolicy Bypass -File "
            "scripts/start_elysia.ps1",
            self.root,
        )
        self.assertEqual(start.release_action, "service_start")
        self.assertTrue(
            supervisor.assess_bash_command(
                "powershell -NoProfile -ExecutionPolicy Bypass -File "
                "scripts/unknown.ps1",
                self.root,
            ).fail_closed
        )
        push = supervisor.assess_bash_command("git push origin master", self.root)
        self.assertEqual(push.release_action, "git_push")
        self.assertTrue(
            supervisor.assess_bash_command(
                "git push --force origin master", self.root
            ).fail_closed
        )

        self.add_claim(paths=["scripts/"])
        code, _, stderr = self.pre_tool(
            "Bash", {"command": "taskkill /PID 1234 /F"}
        )
        self.assertEqual(code, 0, stderr)
        code, _, stderr = self.pre_tool(
            "Bash",
            {"command": "powershell -NoProfile -ExecutionPolicy Bypass -File "
             "scripts/start_elysia.ps1"},
        )
        self.assertEqual(code, 0, stderr)
        code, _, stderr = self.pre_tool(
            "Bash",
            {"command": "taskkill /PID 1234 /F"},
            session_id="unclaimed-session",
        )
        self.assertEqual(code, 2)
        self.assertIn("release_action_not_claimed", stderr)

    def test_formal_deploy_module_requires_exact_release_action_and_claim(self) -> None:
        module = "logs.formal_deploy_20261130.deploy"
        for phase in ("preflight", "switch", "verify", "rollback"):
            with self.subTest(phase=phase):
                assessment = supervisor.assess_bash_command(
                    f"python -m {module} {phase}", self.root
                )
                self.assertFalse(assessment.read_only)
                self.assertEqual(assessment.release_action, "formal_deploy")
        for executable in ("python3", "py"):
            with self.subTest(executable=executable):
                self.assertEqual(
                    supervisor.assess_bash_command(
                        f"{executable} -m {module} preflight", self.root
                    ).release_action,
                    "formal_deploy",
                )
        for command in (
            f"python -m {module}.other preflight",
            f"python -m {module} status",
            f"python -m {module} preflight extra",
            f"FORMAL_DEPLOY=1 python -m {module} preflight",
            f"python -m {module} preflight && python -m {module} verify",
        ):
            with self.subTest(command=command):
                self.assertTrue(supervisor.assess_bash_command(command, self.root).fail_closed)

        code, _, stderr = self.pre_tool(
            "Bash", {"command": f"python -m {module} preflight"}
        )
        self.assertEqual(code, 2)
        self.assertIn("release_action_not_claimed", stderr)

        self.add_claim(paths=["scripts/"])
        code, _, stderr = self.pre_tool(
            "Bash", {"command": f"python -m {module} preflight"}
        )
        self.assertEqual(code, 0, stderr)

    def test_unknown_bash_writes_fail_closed_even_with_a_claim(self) -> None:
        self.add_claim(paths=["scripts/"])
        for command in ("python scripts/unknown.py", "npm install", "perl -pi -e s/a/b/ claimed.txt"):
            with self.subTest(command=command):
                assessment = supervisor.assess_bash_command(command, self.root)
                self.assertTrue(assessment.fail_closed)
                code, _, stderr = self.pre_tool("Bash", {"command": command})
                self.assertEqual(code, 2)
                self.assertIn("无法安全识别", stderr)

    def test_flutter_commands_require_all_shared_runtime_resources(self) -> None:
        commands = (
            "dart run lib/main.dart",
            "dart test",
            "dart pub get",
            "flutter analyze",
            "flutter test",
            "flutter build windows --debug",
            "flutter run -d windows",
            "flutter pub get",
        )
        for command in commands:
            with self.subTest(command=command):
                code, _, stderr = self.pre_tool("Bash", {"command": command})
                self.assertEqual(code, 2)
                self.assertIn("flutter_runtime_not_exclusive", stderr)

        self.add_claim(paths=list(supervisor.FLUTTER_RUNTIME_PATHS))
        for command in commands:
            with self.subTest(command=command):
                code, _, stderr = self.pre_tool("Bash", {"command": command})
                self.assertEqual(code, 0, stderr)
        code, _, stderr = self.pre_tool("Bash", {"command": "dart analyze"})
        self.assertEqual(code, 0, stderr)

    def test_flutter_runtime_rejects_foreign_resource_ownership(self) -> None:
        self.add_claim(paths=list(supervisor.FLUTTER_RUNTIME_PATHS))
        self.add_raw_claim(
            "foreign-runtime",
            "foreign-session",
            ["frontend/windows/flutter/ephemeral/foreign.bin"],
        )
        code, _, stderr = self.pre_tool("Bash", {"command": "flutter test"})
        self.assertEqual(code, 2)
        self.assertIn("flutter_runtime_not_exclusive", stderr)

    def test_flutter_resource_list_contains_generated_shared_outputs(self) -> None:
        self.assertIn("frontend/.flutter-plugins-dependencies", supervisor.FLUTTER_RUNTIME_PATHS)
        self.assertIn("frontend/windows/flutter/ephemeral/", supervisor.FLUTTER_RUNTIME_PATHS)
        self.assertIn(
            "frontend/windows/flutter/generated_plugin_registrant.cc",
            supervisor.FLUTTER_RUNTIME_PATHS,
        )

    def test_concurrent_claim_read_modify_write_does_not_lose_updates(self) -> None:
        context = multiprocessing.get_context("spawn")
        queue = context.Queue()
        processes = []
        expected = {f"concurrent-{index}" for index in range(8)}
        for task_id in sorted(expected):
            process = context.Process(
                target=_concurrent_claim_worker,
                args=(str(self.root), task_id, f"concurrent/{task_id}.txt", queue),
            )
            process.start()
            processes.append(process)
        for process in processes:
            process.join(30)
        if any(process.is_alive() for process in processes):
            for process in processes:
                if process.is_alive():
                    process.terminate()
                    process.join(5)
            self.fail("concurrent claim workers did not finish")
        results = [queue.get(timeout=5) for _ in processes]
        queue.close()
        queue.join_thread()
        self.assertEqual({task_id for task_id, _, _ in results}, expected)
        for task_id, code, error in results:
            with self.subTest(task_id=task_id):
                self.assertEqual(code, 0, error)
        claims = supervisor.load_state()["claims"]
        self.assertEqual({claim["task_id"] for claim in claims}, expected)

    def test_save_state_is_atomic_and_cleans_unique_temporary_files(self) -> None:
        state = supervisor.load_state()
        state["claims"].append(
            {
                "task_id": "unicode",
                "session_id": "session",
                "agent": "test",
                "paths": ["文档/说明.txt"],
                "note": "原子写入",
                "created_at": supervisor.now(),
            }
        )
        self.save_state(state)
        self.assertEqual(supervisor.load_state(), state)
        self.assertEqual(list(supervisor.STATE_DIR.glob("*.tmp")), [])
        self.assertEqual(list(supervisor.STATE_DIR.glob(".*.tmp")), [])

    def test_standard_streams_are_utf8_even_under_gbk_environment(self) -> None:
        self.add_claim(paths=["文档/说明.txt"])
        environment = os.environ.copy()
        environment["PYTHONIOENCODING"] = "gbk"
        result = subprocess.run(
            [
                sys.executable,
                str(SOURCE_ROOT / "scripts" / "workspace_supervisor.py"),
                "--root",
                str(self.root),
                "status",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=environment,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", errors="replace"))
        self.assertIn("文档/说明.txt", result.stdout.decode("utf-8"))

    def test_git_exclude_keeps_project_hook_settings_visible(self) -> None:
        git_marker = SOURCE_ROOT / ".git"
        git_dir = git_marker
        if git_marker.is_file():
            pointer = git_marker.read_text(encoding="utf-8").strip()
            self.assertTrue(pointer.startswith("gitdir:"))
            git_dir = Path(pointer.split(":", 1)[1].strip())
            if not git_dir.is_absolute():
                git_dir = SOURCE_ROOT / git_dir
            common = git_dir / "commondir"
            if common.is_file():
                shared = Path(common.read_text(encoding="utf-8").strip())
                git_dir = shared if shared.is_absolute() else git_dir / shared
        exclude = git_dir.resolve() / "info" / "exclude"
        lines = {
            line.strip()
            for line in exclude.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        }
        self.assertIn(".qoder/supervisor/", lines)
        self.assertIn(".qoder/settings.local.json", lines)
        self.assertNotIn(".qoder/", lines)
        self.assertNotIn(".qoder/settings.json", lines)


if __name__ == "__main__":
    unittest.main()
