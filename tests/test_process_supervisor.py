import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

from self_update.locking import UpdateLock


_WORKER = """
import os, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(str(os.getpid()).encode())
HTTPServer(('127.0.0.1', int(sys.argv[1])), Handler).serve_forever()
"""


@unittest.skipUnless(os.name == "nt", "Windows process supervision")
class ProcessSupervisorTests(unittest.TestCase):
    def test_restarts_process_respects_release_lock_and_pause_and_stops_crash_loop(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            state = Path(folder)
            lock, paused = state / "release.lock", state / "paused"
            config = state / "config.json"
            root = Path(__file__).resolve().parents[1]
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with socket.socket() as listener, socket.socket() as failed_listener:
                listener.bind(("127.0.0.1", 0))
                failed_listener.bind(("127.0.0.1", 0))
                port = listener.getsockname()[1]
                failed_port = failed_listener.getsockname()[1]
            config.write_text(json.dumps({
                "root": str(root), "state_dir": folder, "release_lock": str(lock),
                "services": [
                    {"name": "test", "port": port,
                     "command": [sys.executable, "-c", _WORKER, str(port)]},
                    {"name": "failing", "port": failed_port,
                     "command": [sys.executable, "-c", "raise SystemExit(1)"]},
                ],
            }), encoding="utf-8")
            command = [sys.executable, "-m", "scripts.process_supervisor", "--config", str(config)]
            supervisor = subprocess.Popen(command, cwd=root, creationflags=subprocess.CREATE_NO_WINDOW)

            def pid():
                try:
                    with opener.open(f"http://127.0.0.1:{port}", timeout=0.5) as response:
                        return int(response.read())
                except (OSError, urllib.error.URLError):
                    return None

            def wait_for(predicate, seconds=35):
                deadline = time.monotonic() + seconds
                while time.monotonic() < deadline:
                    value = predicate()
                    if value:
                        return value
                    time.sleep(0.1)
                log = state / "supervisor.log"
                self.fail(log.read_text(encoding="utf-8") if log.exists() else "no supervisor log")

            try:
                first = wait_for(pid)
                self.assertEqual(subprocess.run(command, cwd=root, timeout=5).returncode, 0)
                wait_for(lambda: "stopped restarting after three launches" in
                         (state / "supervisor.log").read_text(encoding="utf-8"))
                with UpdateLock(lock):
                    os.kill(first, signal.SIGTERM)
                    wait_for(lambda: pid() is None)
                    time.sleep(2.5)
                    self.assertIsNone(pid())
                second = wait_for(pid)
                self.assertNotEqual(first, second)
                paused.touch()
                os.kill(second, signal.SIGTERM)
                wait_for(lambda: pid() is None)
                time.sleep(4.5)
                self.assertIsNone(pid())
                paused.unlink()
                third = wait_for(pid)
                self.assertNotEqual(second, third)
                log = (state / "supervisor.log").read_text(encoding="utf-8")
                self.assertEqual(log.count("failing launch requested"), 3)
            finally:
                supervisor.kill()
                supervisor.wait(timeout=5)
                if remaining := pid():
                    os.kill(remaining, signal.SIGTERM)
