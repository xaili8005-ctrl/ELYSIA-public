from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from config.settings import Settings, http_listener_config, load_dotenv


class HttpListenerConfigTests(unittest.TestCase):
    def _write_env(self, root: Path, content: str) -> Path:
        path = root / ".env"
        path.write_text(content, encoding="utf-8")
        return path

    def test_reads_quoted_host_and_port_from_env_file(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            env_path = self._write_env(
                root,
                "# listener\nDH_HTTP_HOST = \"0.0.0.0\"\nDH_HTTP_PORT = '9876'\n",
            )
            with patch.dict(os.environ, {}, clear=True):
                self.assertEqual(http_listener_config(env_path), ("0.0.0.0", 9876))

    def test_inline_comments_do_not_break_listener_values(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            env_path = self._write_env(
                root,
                'DH_HTTP_HOST="0.0.0.0" # HTTP listener\n'
                "DH_HTTP_PORT=9876 # backend port\n",
            )
            with patch.dict(os.environ, {}, clear=True):
                self.assertEqual(http_listener_config(env_path), ("0.0.0.0", 9876))

    def test_export_expansion_and_quoted_escapes_follow_dotenv_rules(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            env_path = self._write_env(
                root,
                r'''export DH_HTTP_HOST="127.0.0.1" # listener
DH_PORT=9876
DH_HTTP_PORT=${DH_PORT} # expanded port
QUOTED="a\"b"
SINGLE='${DH_PORT} # literal'
ESCAPED="C:\Temp\Elysia"
HASH=abc#123
''',
            )
            with patch.dict(os.environ, {}, clear=True):
                load_dotenv(env_path)
                self.assertEqual(os.environ["DH_HTTP_PORT"], "9876")
                self.assertEqual(os.environ["QUOTED"], 'a"b')
                self.assertEqual(os.environ["SINGLE"], "${DH_PORT} # literal")
                self.assertEqual(os.environ["ESCAPED"], r"C:\Temp\Elysia")
                self.assertEqual(os.environ["HASH"], "abc#123")

    def test_process_environment_takes_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            env_path = self._write_env(
                root, "DH_HTTP_HOST=127.0.0.1\nDH_HTTP_PORT=8765\n",
            )
            with patch.dict(
                os.environ, {"DH_HTTP_HOST": "::1", "DH_HTTP_PORT": "9999"},
                clear=True,
            ):
                self.assertEqual(http_listener_config(env_path), ("::1", 9999))

    def test_defaults_apply_when_values_are_missing(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            env_path = Path(temporary) / ".env"
            with patch.dict(os.environ, {}, clear=True):
                self.assertEqual(http_listener_config(env_path), ("127.0.0.1", 8765))

    def test_invalid_port_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for value in ("0", "65536", "not-a-port"):
                with self.subTest(value=value):
                    env_path = self._write_env(root, f"DH_HTTP_PORT={value}\n")
                    with patch.dict(os.environ, {}, clear=True):
                        with self.assertRaises(ValueError):
                            http_listener_config(env_path)

    def test_startup_resolver_runs_outside_project_directory(self) -> None:
        script = Path(__file__).resolve().parents[1] / "scripts" / "start_elysia.ps1"
        source = script.read_text(encoding="utf-8-sig")
        match = re.search(r"\$resolver = @'\r?\n(.*?)\r?\n'@", source, re.DOTALL)
        self.assertIsNotNone(match)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "project"
            root.mkdir()
            (root / "config").mkdir()
            project_root = Path(__file__).resolve().parents[1]
            shutil.copyfile(
                project_root / "config" / "settings.py",
                root / "config" / "settings.py",
            )
            (root / ".env").write_text(
                "DH_HTTP_HOST=\"::\"\nDH_HTTP_PORT='9876'\n", encoding="utf-8",
            )
            environment = os.environ.copy()
            environment.pop("DH_HTTP_HOST", None)
            environment.pop("DH_HTTP_PORT", None)
            result = subprocess.run(
                [sys.executable, "-c", match.group(1), str(root), str(root / ".env")],
                cwd=temporary,
                env=environment,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"host": "::", "port": 9876})

    @unittest.skipUnless(os.name == "nt", "PowerShell startup path is Windows-only")
    def test_startup_resolver_runs_through_powershell(self) -> None:
        script = Path(__file__).resolve().parents[1] / "scripts" / "start_elysia.ps1"
        source = script.read_text(encoding="utf-8-sig")
        match = re.search(r"\$resolver = @'\r?\n(.*?)\r?\n'@", source, re.DOTALL)
        self.assertIsNotNone(match)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "project with spaces"
            root.mkdir()
            (root / "config").mkdir()
            project_root = Path(__file__).resolve().parents[1]
            shutil.copyfile(
                project_root / "config" / "settings.py",
                root / "config" / "settings.py",
            )
            env_path = root / ".env"
            env_path.write_text(
                "DH_HTTP_HOST=\"::\"\nDH_HTTP_PORT='9876'\n", encoding="utf-8",
            )
            environment = os.environ.copy()
            environment.pop("DH_HTTP_HOST", None)
            environment.pop("DH_HTTP_PORT", None)

            def quote(value: object) -> str:
                return "'" + str(value).replace("'", "''") + "'"

            command = (
                "$resolver = @'\n" + match.group(1) + "\n'@\n"
                f"& {quote(sys.executable)} -c $resolver "
                f"{quote(root)} {quote(env_path)}"
            )
            result = subprocess.run(
                ["powershell.exe", "-NoProfile", "-Command", command],
                cwd=temporary,
                env=environment,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"host": "::", "port": 9876})

    def test_startup_script_delegates_to_backend_parser(self) -> None:
        script = Path(__file__).resolve().parents[1] / "scripts" / "start_elysia.ps1"
        source = script.read_text(encoding="utf-8-sig")
        self.assertIn("from config.settings import http_listener_config", source)
        self.assertNotIn("ReadLines($EnvFile)", source)


class AutonomySettingsTests(unittest.TestCase):
    def test_heartbeat_is_disabled_by_default(self) -> None:
        with (
            patch.dict(os.environ, {}, clear=True),
            patch("config.settings.http_listener_config", return_value=("127.0.0.1", 8765)),
        ):
            settings = Settings.from_env()
        self.assertFalse(settings.heartbeat_enabled)


class ReviewerSettingsTests(unittest.TestCase):
    def test_default_reviewer_is_a_distinct_deepseek_model(self) -> None:
        with (
            patch.dict(os.environ, {}, clear=True),
            patch("config.settings.http_listener_config", return_value=("127.0.0.1", 8765)),
        ):
            settings = Settings.from_env()
        self.assertEqual(settings.model_provider, "deepseek")
        self.assertEqual(settings.model_name, "deepseek-flash")
        self.assertEqual(settings.self_update_reviewer_provider, "deepseek")
        self.assertEqual(settings.self_update_reviewer_model, "deepseek-v4-pro")
        self.assertEqual(
            settings.self_update_reviewer_api_key_env, "DEEPSEEK_REVIEWER_API_KEY"
        )
        self.assertEqual(
            settings.self_update_reviewer_base_url, "https://api.deepseek.com/v1"
        )
        self.assertFalse(settings.self_update_reviewer_proxy_fallback_direct)
        self.assertEqual(settings.self_update_reviewer_timeout, 60.0)

    def test_reviewer_key_proxy_and_timeout_are_configurable(self) -> None:
        environment = {
            "DH_MODEL_PROVIDER": "deepseek",
            "DH_MODEL_NAME": "deepseek-flash",
            "DH_SELF_UPDATE_REVIEWER_PROVIDER": "deepseek",
            "DH_SELF_UPDATE_REVIEWER_MODEL": "deepseek-v4-pro",
            "DH_SELF_UPDATE_REVIEWER_API_KEY_ENV": "CUSTOM_REVIEWER_KEY",
            "CUSTOM_REVIEWER_KEY": "test-secret",
            "DH_SELF_UPDATE_REVIEWER_BASE_URL": "https://reviewer.example/v1",
            "DH_SELF_UPDATE_REVIEWER_PROXY_URL": "http://127.0.0.1:7897",
            "DH_SELF_UPDATE_REVIEWER_PROXY_FALLBACK_DIRECT": "false",
            "DH_SELF_UPDATE_REVIEWER_TIMEOUT": "75",
        }
        with (
            patch.dict(os.environ, environment, clear=True),
            patch("config.settings.http_listener_config", return_value=("127.0.0.1", 8765)),
        ):
            settings = Settings.from_env()
        self.assertEqual(settings.self_update_reviewer_api_key, "test-secret")
        self.assertEqual(
            settings.self_update_reviewer_proxy_url, "http://127.0.0.1:7897"
        )
        self.assertFalse(settings.self_update_reviewer_proxy_fallback_direct)
        self.assertEqual(settings.self_update_reviewer_timeout, 75.0)


if __name__ == "__main__":
    unittest.main()
