from __future__ import annotations

import ipaddress
import sqlite3
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

from core.heartbeat import Heartbeat
from learning.group_materials import MaterialExpired
from model.model_manager import BREAKER_COOLDOWN_SECONDS, ModelHealth
from scripts.qq_group import GroupChat
from server.http_api import ElysiaHTTPServer
from tests.helpers import SystemHarness


class WebSocketSessionSecurityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = SystemHarness()
        self.addCleanup(self.harness.close)
        self.server = ElysiaHTTPServer(system=self.harness.system, port=0)

    def test_resumed_reply_check_and_send_are_atomic_against_rebinding(self) -> None:
        handler = Mock()
        self.server._ws_sessions[handler] = "A"
        send_started = threading.Event()
        release_send = threading.Event()
        rebind_started = threading.Event()
        rebound = threading.Event()
        errors: list[BaseException] = []

        def blocking_send(target, payload):
            send_started.set()
            if not release_send.wait(5):
                raise TimeoutError("send release timed out")

        def rebind():
            try:
                rebind_started.set()
                with self.server._ws_sessions_lock:
                    self.server._ws_sessions[handler] = "B"
                rebound.set()
            except BaseException as exc:
                errors.append(exc)

        with patch.object(self.server, "_ws_send_json", side_effect=blocking_send):
            sender = threading.Thread(
                target=self.server._send_resumed_reply,
                args=("queued", {
                    "reply": "回复", "trust_state": "UNKNOWN",
                    "memories_written": [], "model": None, "fallback": False,
                    "notes": [],
                }, "A"),
            )
            sender.start()
            try:
                self.assertTrue(send_started.wait(5))
                rebinder = threading.Thread(target=rebind)
                rebinder.start()
                self.assertTrue(rebind_started.wait(5))
                self.assertFalse(rebound.wait(0.1))
            finally:
                release_send.set()
                sender.join(5)
                if "rebinder" in locals():
                    rebinder.join(5)

        self.assertEqual(errors, [])
        self.assertEqual(self.server._ws_sessions[handler], "B")


    def test_stop_closes_idle_connections_with_timeout(self) -> None:
        idle_handler = Mock()
        self.server._ws_connections.add(idle_handler)
        self.server._ws_sessions.clear()
        self.server.heartbeat = None
        http_server = Mock()
        http_server.server_close.return_value = []
        self.server._http = http_server

        with patch.object(self.server.system.group_materials, "stop"):
            self.server.stop()

        idle_handler.connection.shutdown.assert_called_once()
        self.assertTrue(idle_handler.close_connection)
        http_server.server_close.assert_called_once()
        self.assertIn("timeout", http_server.server_close.call_args.kwargs)


class QQWorkerResilienceTests(unittest.TestCase):
    def test_worker_backs_off_and_continues_after_transient_errors(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        with patch.dict(
            "os.environ", {"ELYSIA_QQ_GROUP_MODEL_KEY": "group-test-key"}
        ):
            cfg = {
                "self_id": 10,
                "peer_id": 11,
                "event_token": "test",
                "qq_token": "test",
                "qq_url": "http://qq",
                "elysia_url": "http://private-backend",
                "database": f"{temporary.name}/events.db",
                "group": {
                    "enabled": True,
                    "id": 20,
                    "admins": [12],
                    "blacklist": [99],
                    "model": {
                        "base_url": "https://group-model.test/v1",
                        "name": "group-test",
                    },
                },
            }
            group = GroupChat(cfg, lambda *args, **kwargs: {})
            self.addCleanup(group.db.close)
            outcomes = [
                RuntimeError("first failure"),
                RuntimeError("second failure"),
                RuntimeError("third failure"),
                True,
                KeyboardInterrupt("stop test"),
            ]
            progress = []
            with patch.object(
                group, "process_one", side_effect=outcomes
            ) as process_one, patch(
                "scripts.qq_group.time.sleep", side_effect=lambda _: progress.append(group.worker_health()["status"])
            ) as sleep, patch.object(group.proactive, "tick"):
                with self.assertRaises(KeyboardInterrupt):
                    group.worker()

        self.assertEqual(process_one.call_count, 5)
        self.assertEqual(progress, ["retrying", "retrying", "repeated_failures"])
        self.assertEqual(group.worker_health()["consecutive_failures"], 0)
        self.assertEqual(
            [call.args[0] for call in sleep.call_args_list],
            [0.5, 1.0, 2.0],
        )


class GroupMaterialTTLTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = SystemHarness()
        self.addCleanup(self.harness.close)
        self.harness.settings.qq_group_learning_enabled = True
        self.manager = self.harness.system.group_materials
        self.now = datetime.now(timezone.utc)
        self.manager.clock = lambda: self.now

    def _pending_material(self) -> dict:
        group_key = "c" * 32
        self.manager.create_policy(group_key)
        self.manager.configure_policy(
            group_key,
            notice_version="notice-ttl",
            notice_text="显式提交，人工审阅。",
            announced_at=(self.now - timedelta(days=2)).isoformat(),
            objection_until=(self.now - timedelta(days=1)).isoformat(),
            withdrawal_route="联系群管理员撤回",
            admin_authorized_at=(self.now - timedelta(days=2)).isoformat(),
            enabled=True,
            expected_version=1,
        )
        received = self.manager.create_material(
            group_key,
            sanitized_text="TTL 锁内复核测试",
            idempotency_key="a" * 64,
        )
        extracting = self.manager.claim_extraction(
            received["id"], expected_version=1
        )
        return self.manager.complete_extraction(
            received["id"],
            expected_version=extracting["version"],
            draft={
                "title": "TTL 假设",
                "statement": "TTL 过期后不得写入",
                "tags": [],
                "confidence": 0.2,
            },
        )

    def test_ttl_is_rechecked_immediately_before_memory_write(self) -> None:
        pending = self._pending_material()
        original_validate = self.manager._validate_draft

        def expire_during_validation(draft):
            validated = original_validate(draft)
            self.now += timedelta(seconds=self.manager.draft_ttl_seconds + 1)
            return validated

        with patch.object(
            self.manager, "_validate_draft", side_effect=expire_during_validation
        ):
            with self.assertRaises(MaterialExpired):
                self.manager.approve_material(
                    pending["id"],
                    expected_version=pending["version"],
                    reviewer="reviewer",
                )

        self.assertEqual(self.manager.get_material(pending["id"])["status"],
                         "PENDING_REVIEW")


class ConversationIdempotencyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = SystemHarness()
        self.addCleanup(self.harness.close)
        self.system = self.harness.system
        self.conversation = self.system.conversation

    def test_assistant_write_failure_reuses_cached_model_result(self) -> None:
        model_calls = 0
        assistant_attempts = 0
        original_record = self.conversation._record

        def model_reply(*args, **kwargs):
            nonlocal model_calls
            model_calls += 1
            return {
                "reply": "cached-reply",
                "trust_state": "CONFIDENT",
                "memories_written": [],
                "model": "test",
                "fallback": False,
                "notes": [],
                "sources": [],
                "language": {},
            }

        def flaky_record(role, content, metadata=None, *, record_id=None):
            nonlocal assistant_attempts
            if role == "assistant":
                assistant_attempts += 1
                if assistant_attempts == 1:
                    raise sqlite3.OperationalError("assistant write failed")
            return original_record(role, content, metadata, record_id=record_id)

        with patch.object(self.system.elysia, "chat", side_effect=model_reply), patch.object(
            self.conversation, "_record", side_effect=flaky_record
        ):
            with self.assertRaisesRegex(sqlite3.OperationalError, "assistant write failed"):
                self.conversation.handle_input(
                    "幂等缓存测试", client_message_id="cache-1"
                )
            retried = self.conversation.handle_input(
                "幂等缓存测试", client_message_id="cache-1"
            )

        self.assertEqual(model_calls, 1)
        self.assertEqual(assistant_attempts, 2)
        self.assertEqual(retried["reply"], "cached-reply")
        self.assertTrue(retried["reply_id"])


class ModelBreakerTests(unittest.TestCase):
    def test_half_open_allows_only_one_concurrent_probe(self) -> None:
        assignment_reached = threading.Event()
        release_assignment = threading.Event()

        class PausedAssignmentHealth(ModelHealth):
            armed = False

            def __init__(self, provider: str) -> None:
                super().__init__(provider)
                self._opened_at = None

            @property
            def opened_at(self):
                return self._opened_at

            @opened_at.setter
            def opened_at(self, value) -> None:
                if self.armed:
                    assignment_reached.set()
                    if not release_assignment.wait(5):
                        raise TimeoutError("probe assignment release timed out")
                self._opened_at = value

        health = PausedAssignmentHealth("test")
        for _ in range(3):
            health.record_failure("failed")
        health.opened_at = time.monotonic() - BREAKER_COOLDOWN_SECONDS - 1
        health.armed = True
        try:
            with ThreadPoolExecutor(max_workers=20) as pool:
                futures = [
                    pool.submit(health.allow_request) for _ in range(20)
                ]
                self.assertTrue(assignment_reached.wait(5))
                threading.Event().wait(0.05)
                release_assignment.set()
                allowed = [future.result(timeout=5) for future in futures]
        finally:
            release_assignment.set()

        self.assertEqual(sum(allowed), 1)
        health.record_success()
        self.assertTrue(health.allow_request())


class EventBusDeliveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = SystemHarness()
        self.addCleanup(self.harness.close)
        self.system = self.harness.system
        self.heartbeat = Heartbeat(self.system)

    def test_failed_subscriber_requeues_until_next_heartbeat_succeeds(self) -> None:
        attempts = 0

        def flaky_subscriber(event):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("subscriber failed")

        self.system.event_bus.subscribe("notification", flaky_subscriber)
        note = self.system.conversation.notifications.push("retry-notification")

        first = self.heartbeat._deliver()

        self.assertEqual(first, [])
        self.assertEqual(
            [item.notification_id for item in self.system.conversation.notifications.pending],
            [note.notification_id],
        )
        second = self.heartbeat._deliver()
        self.assertEqual(attempts, 2)
        self.assertEqual(len(second), 1)
        self.assertEqual(self.system.conversation.notifications.pending, [])


class LogRedactionTests(unittest.TestCase):
    def test_encoded_token_parameter_names_are_masked(self) -> None:
        line = (
            '[http] 127.0.0.1 "GET /memories?%74oken=secret-a&TOKEN=secret-b'
            '&access%5Ftoken=secret-c&%2574oken=secret-d&query=ok HTTP/1.1" 200'
        )

        redacted = ElysiaHTTPServer._redact_log_tokens(line)

        for secret in ("secret-a", "secret-b", "secret-c", "secret-d"):
            self.assertNotIn(secret, redacted)
        self.assertIn("query=ok", redacted)


class LinkProposalSecurityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = SystemHarness()
        self.addCleanup(self.harness.close)
        self.server = ElysiaHTTPServer(system=self.harness.system, port=0)
        self.resolve = patch.object(
            self.server,
            "_resolve_public_addresses",
            return_value=[ipaddress.ip_address("93.184.216.34")],
        )
        self.request = patch.object(
            self.server, "_request_target", return_value=(200, None)
        )
        self.resolve.start()
        self.request.start()
        self.addCleanup(self.resolve.stop)
        self.addCleanup(self.request.stop)

    def _decision(self, request_id: str = "client-request") -> tuple[int, dict]:
        return self.server.handle_link_audit({
            "url": "https://example.com/path",
            "actor": "user",
            "decision": "confirmed",
            "result": "pending",
            "stage": "decision",
            "rule_version": "1.2.0",
            "request_id": request_id,
        })

    def _result(self, proposal_id: str, token: str) -> tuple[int, dict]:
        return self.server.handle_link_audit({
            "proposal_id": proposal_id,
            "proposal_token": token,
            "decision": "confirmed",
            "result": "opened",
            "stage": "result",
        })

    def test_server_issues_signed_proposal_bound_to_request(self) -> None:
        code, body = self._decision()

        self.assertEqual(code, 200)
        self.assertNotEqual(body["proposal_id"], "client-request")
        self.assertEqual(body["request_id"], "client-request")
        self.assertTrue(body["proposal_token"])
        self.assertTrue(body["expires_at"])

    def test_forged_token_and_cross_request_substitution_are_rejected(self) -> None:
        _, first = self._decision("request-one")
        _, second = self._decision("request-two")

        forged = first["proposal_token"][:-1] + ("0" if first["proposal_token"][-1] != "0" else "1")
        self.assertNotEqual(self._result(first["proposal_id"], forged)[0], 200)
        self.assertNotEqual(
            self._result(second["proposal_id"], first["proposal_token"])[0],
            200,
        )

    def test_expired_and_replayed_proposals_are_rejected(self) -> None:
        _, proposal = self._decision()
        with patch("server.http_api.time.time", return_value=2_000_000_000):
            self.assertNotEqual(
                self._result(proposal["proposal_id"], proposal["proposal_token"])[0],
                200,
            )

        _, fresh = self._decision("fresh-request")
        self.assertEqual(self._result(fresh["proposal_id"], fresh["proposal_token"])[0], 200)
        self.assertNotEqual(
            self._result(fresh["proposal_id"], fresh["proposal_token"])[0],
            200,
        )


if __name__ == "__main__":
    unittest.main()
