"""Elysia HTTP + WebSocket 服务层（最小实现）。

用途：为 Flutter 前端（P3）提供与 Python 主体核心的通信接口。
原则：
- 只做协议适配，人格与决策逻辑全部留在主体核心（前端不是主体）。
- HTTP/WebSocket 使用标准库；视频预处理依赖 requirements.txt 中的 imageio-ffmpeg。
- 默认仅绑定本机回环地址（127.0.0.1），可用 DH_HTTP_HOST 改为局域网地址
  （如 0.0.0.0 或热点 IP）供手机直连，非回环监听必须配置 DH_API_TOKEN。
- 不修改任何现有模块，通过 SystemCoordinator 装配主体。

HTTP 接口一览（全部返回 JSON）：
    GET  /health                 存活探针（唯一免鉴权接口）
    GET  /status                 主体完整状态（人格/情绪/睡眠/AIS）
    GET  /self-update/runs       自更新运行历史与熔断状态
    GET  /self-update/runs/<id>  脱敏的运行详情和早报
    GET  /memories?query=关键词  记忆检索（只读）
    GET  /history?limit=20       会话历史补发（按会话从数据库读取）
    GET  /presentation           表现层状态（情绪/动作/语音能力，只读）
    POST /chat  {"message": ...} 发送消息并获取回复（含表现状态）
    POST /video/analyze          分析本机视频路径（抽帧 + 语音转写）
    POST /links/audit            记录链接安全审查、用户决定与打开结果
    POST /shutdown {"token":..}  优雅停止（需 DH_SHUTDOWN_TOKEN，缺省禁用）

WebSocket 实时通道：
    GET /ws?token=...  Upgrade: websocket
    客户端 → 服务端（JSON 文本帧）：
        {"type": "chat", "message": "..."}   → {"type": "chat", ...}
        {"type": "status"}                   → {"type": "status", "data": {...}}
        {"type": "memories", "query": "..."} → {"type": "memories", ...}
        {"type": "history", "limit": 20}     → {"type": "history", "data": {...}}
        {"type": "presentation"}             → {"type": "presentation", "data": {...}}
        {"type": "ping"}                     → {"type": "pong"}
    也支持标准 ping/pong 控制帧与 close 帧。

鉴权方式（任一即可）：
    Authorization: Bearer <token>
    X-Auth-Token: <token>
    /ws?token=<token>
未配置 DH_API_TOKEN 时仅允许回环监听；非回环监听会拒绝启动。

Web 前端支持：
    仅允许同源或本机/受信监听主机的 Origin，并回显具体 Origin。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import json
import logging
import os
import ipaddress
import re
import secrets
import socket
import ssl
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urljoin, urlparse, urlsplit, urlunsplit

from config.settings import http_listener_config, load_settings
from core.heartbeat import Heartbeat
from language.quoted_message import UNSUPPORTED_TYPES, quote_data
from core.system_coordinator import SystemCoordinator
from interaction.presentation import build_presentation
from interaction.conversation_manager import ClientMessageConflictError
from learning.group_materials import (
    AuditUnavailable,
    GroupMaterialError,
    GroupMaterialManager,
    InvalidTransition,
    MaterialExpired,
    PolicyError,
    VersionConflict,
)
from memory.group_memory import GroupMemoryError, ScopeBoundaryViolationError
from memory.group_memory_bridge import CORRECT, RETRACT_ALL, GroupMemoryActions, is_group_memory_command
from model.video_processor import VideoProcessingError
from vision import CameraCaptureError, VisionError
from self_update.admin import AdminManager
from self_update.redaction import redact_report

GROUP_MEMORY_ROUTES = {
    f"/internal/qq-group/memory/{operation}": operation
    for operation in ("observe", "command", "context")
}
PUBLIC_SAFE_ROUTES = {
    ("GET", "/memories/public-safe"), ("POST", "/memories/public-safe"),
    ("POST", "/memories/public-safe/revoke"),
}
SELF_UPDATE_RUNS_PATH = "/self-update/runs"
SELF_UPDATE_RUN_ID = re.compile(r"update_run_[0-9a-f]{16}")

# WebSocket 握手固定 GUID（RFC 6455）
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
# 单帧上限，防止恶意客户端用超大长度耗尽内存
WS_MAX_FRAME_BYTES = 1 << 20
# 分片拼接后的单条消息上限，避免通过很多小帧绕过单帧限制
WS_MAX_MESSAGE_BYTES = 1 << 20
HTTP_MAX_BODY_BYTES = 1 << 16
HTTP_SHUTDOWN_TIMEOUT_SECONDS = 3.0
LINK_AUDIT_ACTORS = {"user", "elysia"}
LINK_AUDIT_DECISIONS = {"blocked", "cancelled", "confirmed"}
LINK_AUDIT_RESULTS = {"not_opened", "pending", "opened", "failed", "unverified"}
LINK_AUDIT_STAGES = {"decision", "result"}
LINK_AUDIT_RULE_VERSION = "1.2.0"
LINK_PROPOSAL_PATTERN = re.compile(r"lop_[0-9a-f]{32}")
LINK_MAX_REDIRECTS = 5
LINK_PROBE_TIMEOUT_SECONDS = 3.0
LINK_RECOVERY_EVENT_LIMIT = 1000
LINK_PROPOSAL_TTL_SECONDS = 300
LINK_SHORT_HOSTS = {
    "bit.ly", "buff.ly", "cutt.ly", "goo.gl", "is.gd", "ow.ly",
    "rebrand.ly", "shorturl.at", "t.co", "tinyurl.com",
}
LINK_SENSITIVE_WORDS = {
    "account", "auth", "checkout", "login", "password", "payment",
    "private-key", "security", "seed", "signin", "verify", "wallet",
}
LINK_LOCAL_HOST_SUFFIXES = (
    ".localhost", ".localtest.me", ".local", ".localdomain", ".internal",
    ".intranet", ".lan", ".corp", ".home.arpa", ".test", ".invalid",
)


class RequestBodyError(ValueError):
    pass


class RequestBodyTooLarge(RequestBodyError):
    pass


def ws_accept_key(client_key: str) -> str:
    """计算 Sec-WebSocket-Accept：SHA1(key + GUID) 的 Base64。"""
    digest = hashlib.sha1((client_key + WS_GUID).encode("utf-8")).digest()
    return base64.b64encode(digest).decode("ascii")


def ws_encode_frame(payload: bytes, opcode: int = 0x1) -> bytes:
    """编码服务端 → 客户端帧（服务端帧不掩码）。"""
    header = bytes([0x80 | opcode])
    length = len(payload)
    if length < 126:
        header += bytes([length])
    elif length < 65536:
        header += bytes([126]) + length.to_bytes(2, "big")
    else:
        header += bytes([127]) + length.to_bytes(8, "big")
    return header + payload


def _read_exact(stream, size: int) -> bytes:
    data = b""
    while len(data) < size:
        chunk = stream.read(size - len(data))
        if not chunk:
            raise ConnectionError("WebSocket 连接已断开")
        data += chunk
    return data


def ws_read_frame(stream, *, require_mask: bool = False) -> tuple[bool, int, bytes]:
    """读取一帧，返回 (fin, opcode, payload)。客户端帧需掩码，服务端帧不掩码。"""
    first, second = _read_exact(stream, 2)
    fin = bool(first & 0x80)
    opcode = first & 0x0F
    masked = bool(second & 0x80)
    if require_mask and not masked:
        raise ValueError("客户端 WebSocket 帧必须掩码")
    if first & 0x70:
        raise ValueError("不支持 WebSocket RSV 位")
    if opcode not in (0, 1, 2, 8, 9, 10):
        raise ValueError("无效 WebSocket opcode")
    length = second & 0x7F
    if opcode >= 8 and (not fin or length > 125):
        raise ValueError("无效 WebSocket 控制帧")
    if length == 126:
        length = int.from_bytes(_read_exact(stream, 2), "big")
    elif length == 127:
        length = int.from_bytes(_read_exact(stream, 8), "big")
    if length > WS_MAX_FRAME_BYTES:
        raise ValueError("WebSocket 帧超过大小上限")
    mask = _read_exact(stream, 4) if masked else b""
    payload = _read_exact(stream, length) if length else b""
    if masked and mask:
        payload = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
    return fin, opcode, payload


class _QuietThreadingHTTPServer(ThreadingHTTPServer):
    """WebSocket 长连接会频繁正常断开，连接类异常不作为服务端错误刷屏。"""

    daemon_threads = False
    block_on_close = True

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._active_sockets_lock = threading.Lock()
        self._active_sockets: set[socket.socket] = set()

    def process_request_thread(self, request, client_address) -> None:
        if isinstance(request, socket.socket):
            with self._active_sockets_lock:
                self._active_sockets.add(request)
        try:
            super().process_request_thread(request, client_address)
        finally:
            if isinstance(request, socket.socket):
                with self._active_sockets_lock:
                    self._active_sockets.discard(request)

    def shutdown_active_sockets(self) -> None:
        with self._active_sockets_lock:
            sockets = list(self._active_sockets)
        for sock in sockets:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def service_actions(self) -> None:
        super().service_actions()
        cleanup = getattr(self, "trace_cleanup", None)
        if cleanup is None or time.monotonic() < getattr(self, "trace_cleanup_after", 0):
            return
        self.trace_cleanup_after = time.monotonic() + 3600
        try:
            cleanup()
        except Exception:
            print("[http] turn trace cleanup failed")

    def handle_error(self, request, client_address) -> None:
        import sys

        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)

    def server_close(self, timeout: float = HTTP_SHUTDOWN_TIMEOUT_SECONDS) -> list[threading.Thread]:
        self.socket.close()
        threads = vars(self).get("_threads")
        if threads is None:
            return []
        deadline = time.monotonic() + max(0.0, timeout)
        pending = threads.pop_all()
        for thread in pending:
            thread.join(max(0.0, deadline - time.monotonic()))
        return [thread for thread in pending if thread.is_alive()]


class _QuietThreadingHTTPServerV6(_QuietThreadingHTTPServer):
    address_family = socket.AF_INET6


class ElysiaHTTPServer:
    """把主体核心包装成 HTTP 服务；线程安全由 Database 层锁保证。"""

    def __init__(self, system: SystemCoordinator | None = None,
                 host: str = "127.0.0.1", port: int = 8765,
                 api_token: str | None = None) -> None:
        self.system = system or self._build_system()
        self._owns_system = system is None
        self.host = host
        self.port = port
        self.shutdown_token = os.environ.get("DH_SHUTDOWN_TOKEN", "")
        # 接口鉴权：显式传入优先，其次读 DH_API_TOKEN；为空表示不启用
        self.api_token = (api_token if api_token is not None
                          else os.environ.get("DH_API_TOKEN", "")) or ""
        if not self._is_loopback_host(host) and not self.api_token:
            raise ValueError("非回环监听必须配置 DH_API_TOKEN")
        self._http: _QuietThreadingHTTPServer | None = None
        self._shutdown_lock = threading.Lock()
        self._shutdown_started = False
        self._shutdown_complete = threading.Event()
        self._ws_sessions: dict[BaseHTTPRequestHandler, str] = {}
        self._ws_sessions_lock = threading.Lock()
        self.system.conversation.on_resumed_reply = self._send_resumed_reply
        # 所有在线的 WebSocket 连接（含尚未发过 chat 的）：主动发言推给它们
        self._ws_connections: set[BaseHTTPRequestHandler] = set()
        self._ws_connections_lock = threading.Lock()
        self._review_attempts: dict[str, list[float]] = {}
        self._review_attempts_lock = threading.Lock()
        self._link_proposals: dict[str, dict] = {}
        self._link_proposals_lock = threading.RLock()
        self._link_proposal_secret = self._load_link_proposal_secret()
        self._recover_link_proposals()
        self.system.event_bus.subscribe("proactive.message", self._on_proactive_message)
        self.heartbeat = (
            Heartbeat(self.system, private_connected=self._private_frontend_connected)
            if self.system.settings.heartbeat_enabled else None
        )

    @staticmethod
    def _build_system() -> SystemCoordinator:
        system = SystemCoordinator(load_settings())
        system.startup()
        return system

    # ---- 路由处理：全部只调用主体门面的公开方法 -----------------------

    def handle_health(self) -> tuple[int, dict]:
        return 200, {"ok": True, "service": "elysia-http"}

    def handle_status(self) -> tuple[int, dict]:
        status = self.system.elysia.status()
        status["code_commit_sha"] = getattr(self.system, "code_commit_sha", None)
        # 表现状态与主体快照一并下发，前端不必自行推导情绪→表现
        status["presentation"] = self._presentation()
        return 200, status

    def handle_self_update_runs(self, run_id: str | None = None) -> tuple[int, dict]:
        settings = self.system.settings
        runs = self.system.self_update_runs
        reports = self.system.self_update_reports
        release = self.system.self_update_release
        admin = AdminManager(settings, self.system.update_requests, runs, reports, release)
        secrets = (
            self.api_token, self.shutdown_token, settings.model_api_key,
            settings.embedding_api_key, settings.self_update_reviewer_api_key,
            settings.qq_group_ingest_token, settings.qq_group_review_token,
            settings.qq_group_id_key, settings.qq_group_memory_id_key, settings.qq_owner_person_key,
        )

        def summary(row: dict) -> dict:
            return {
                "run_id": row["run_id"],
                "request_id": row["request_id"],
                "title": redact_report(str(row["title"]), secrets),
                "risk": row["risk"],
                "status": row["status"],
                "started_at": row["started_at"],
            }

        if run_id is None:
            return 200, {
                "runs": [summary(row) for row in admin.list()],
                "auto_apply_halted": release.is_auto_apply_halted(),
                "auto_apply_enabled": settings.self_update_auto_apply,
            }
        if not SELF_UPDATE_RUN_ID.fullmatch(run_id) or (run := runs.get(run_id)) is None:
            return 404, {"error": "更新运行不存在"}
        try:
            report = reports.read(run_id)
        except ValueError:
            return 404, {"error": "早报不存在"}
        return 200, {
            **summary(admin.run_summary(run)),
            "finished_at": run.get("finished_at"),
            "report": redact_report(report, secrets) if report is not None else None,
        }

    def handle_presentation(self) -> tuple[int, dict]:
        return 200, self._presentation()

    def handle_sleep_status(self) -> tuple[int, dict]:
        """睡眠状态只读快照：仅返回元数据与近期会话摘要，不含梦境正文。"""
        sleep = self.system.sleep
        return 200, {
            **sleep.status(),
            "today_sleep_count": sleep.today_sleep_count(),
            "recent_sessions": sleep.sleep_history(5),
        }

    def handle_dreams(self, limit: int = 10) -> tuple[int, dict]:
        """脱敏梦境列表：固定使用 user/A2 权限过滤与脱敏，不暴露 D3 原文。"""
        bounded = max(1, min(int(limit), 50))
        dreams = self.system.sleep.dreams(bounded, requester_kind="user", level="A2")
        return 200, {"count": len(dreams), "dreams": dreams}

    def handle_sleep_consider(self, data: dict) -> tuple[int, dict]:
        """触发一次爱莉希雅自主入睡评估；是否入睡仍由爱莉希雅本人决定。"""
        dry_run = data.get("dry_run")
        result = self.system.elysia.auto_sleep_check(
            dry_run=bool(dry_run) if dry_run is not None else None,
        )
        return 200, result

    def handle_sleep_wake(self, data: dict) -> tuple[int, dict]:
        """手动唤醒正在睡眠中的主体并恢复待处理消息队列。"""
        reason = str((data or {}).get("reason") or "服务端手动唤醒")
        return 200, self.system.elysia.wake(reason=reason)

    def _private_frontend_handlers(self) -> list:
        with self._ws_sessions_lock:
            return [
                handler for handler, session in self._ws_sessions.items()
                if session == "default" and ipaddress.ip_address(handler.client_address[0]).is_loopback
            ]

    def _private_frontend_connected(self) -> bool:
        return bool(self._private_frontend_handlers())

    def _presentation(self, expression: str = "", action: str = "idle",
                      interaction: str = "idle") -> dict:
        """组装表现状态：只读情绪与表达内容，不写回主体。"""
        return build_presentation(
            self.system.elysia.emotion.describe(),
            expression=expression,
            action=action,
            interaction=interaction,
        )

    def handle_memories(self, query: str, limit: int = 5, *, include_meta: bool = False) -> tuple[int, dict]:
        scene_recall = getattr(getattr(self.system, "cognition", None), "scene_recall", None)
        if scene_recall is not None:
            retrieved = scene_recall.retrieve(query, "api_client", max(1, min(limit, 50)))
            results = [{
                "id": hit.memory.id,
                "content": hit.memory.content,
                "source_type": hit.memory.source_type,
                "confidence": hit.memory.confidence,
                "score": round(hit.score, 4),
                "granted_level": retrieved.levels[hit.memory.id],
            } for hit in retrieved.hits]
            payload = {"query": query, "count": len(results), "results": results}
            if include_meta:
                payload["meta"] = retrieved.metadata()
            return 200, payload
        results = []
        for hit in self.system.memory.search(query, limit=max(1, min(limit, 50))):
            approved = self.system.elysia.request_memory_access(
                "api_client", [hit.memory.id], purpose="接口记忆检索",
            )
            for item in approved["items"]:
                if approved["granted_level"] == "A1":
                    results.append({**item, "granted_level": "A1"})
                    continue
                results.append({
                    "id": item["id"],
                    "content": item["content"],
                    "source_type": item["source_type"],
                    "confidence": hit.memory.confidence,
                    "score": round(hit.score, 4),
                    "granted_level": approved["granted_level"],
                })
        return 200, {
            "query": query,
            "count": len(results),
            "results": results,
        }

    def handle_chat(self, message: str, conversation_id: str = "default", *,
                    client_message_id: str | None = None, quoted_message=None) -> tuple[int, dict]:
        if not self._valid_conversation_id(conversation_id):
            return 400, {"error": "conversation_id must be a nonempty string of at most 128 characters"}
        if quoted_message is not None:
            if (not conversation_id.startswith("qq:private:") or not isinstance(client_message_id, str)
                    or not client_message_id.startswith("qq:")):
                return 400, {"error": "quoted_message requires a QQ private conversation"}
            try:
                quoted_message = quote_data(quoted_message)
            except ValueError:
                return 400, {"error": "invalid quoted_message"}
        if not message or not message.strip():
            if quoted_message is None:
                return 400, {"error": "message 不能为空"}
        if len(message) > 16384:
            return 400, {"error": "message 不能超过 16384 个字符"}
        if client_message_id is not None and not self._valid_conversation_id(client_message_id):
            return 400, {"error": "无效的客户端消息 ID"}
        # 经会话管理器保存双方原文，供下一轮工作记忆读取。
        try:
            result = self.system.conversation.handle_input(
                message.strip(), conversation_id=conversation_id, client_message_id=client_message_id,
                **({"quoted_message": quoted_message} if quoted_message is not None else {}),
            )
        except ClientMessageConflictError as exc:
            return 409, {"error": str(exc)}
        return 200, self._chat_payload(result)

    def _chat_payload(self, result: dict) -> dict:
        return {
            "queued": bool(result.get("queued")),
            "message_id": result.get("message_id"),
            "client_message_id": result.get("client_message_id"),
            "reply_id": result.get("reply_id"),
            "reply": result["reply"],
            "trust_state": result["trust_state"],
            "memories_written": result["memories_written"],
            "model": result["model"],
            "fallback": result["fallback"],
            "notes": result["notes"],
            "sources": result.get("sources", []),
            "link_open_requests": result.get("link_open_requests", []),
            "language": result.get("language", {}),
            # 回复即「正在表达」：前端据此切说话状态并触发本地播报
            "presentation": self._presentation(
                expression=result["reply"], action="idle" if result.get("queued") else "speaking",
                interaction="chatting",
            ),
        }

    def handle_private_bridge_trace(self, data: dict) -> tuple[int, dict]:
        session, event_id = data.get("conversation_id"), data.get("event_id")
        flags = ("has_quote", "quote_found", "model_called")
        required_keys = {"conversation_id", "event_id", *flags}
        rewritten = data.get("reply_guard_rewritten", False)
        if (not isinstance(session, str) or not re.fullmatch(r"qq:private:[0-9]{1,20}", session)
                or not isinstance(event_id, str) or not re.fullmatch(r"qq:[0-9a-f]{64}", event_id)
                or not required_keys <= data.keys() <= required_keys | {"reply_guard_rewritten"}
                or any(type(data.get(key)) is not bool for key in flags)
                or type(rewritten) is not bool
                or (rewritten and not data["model_called"])
                or (data["quote_found"] and not data["has_quote"])):
            return 400, {"error": "invalid private bridge trace"}
        trace_id = self.system.conversation.record_bridge_trace(session, event_id,
                                                                reply_guard_rewritten=rewritten,
                                                                **{key: data[key] for key in flags})
        return 200, {"trace_id": trace_id}

    def handle_private_unsupported(self, data: dict) -> tuple[int, dict]:
        session, event_id = data.get("conversation_id"), data.get("event_id")
        types, received_at = data.get("types"), data.get("received_at")
        if (set(data) != {"conversation_id", "event_id", "types", "received_at"}
                or not isinstance(session, str) or not re.fullmatch(r"qq:private:[0-9]{1,20}", session)
                or not isinstance(event_id, str) or not re.fullmatch(r"qq:[0-9a-f]{64}", event_id)
                or not isinstance(types, list) or not 1 <= len(types) <= len(UNSUPPORTED_TYPES)
                or any(not isinstance(kind, str) or kind not in UNSUPPORTED_TYPES for kind in types)
                or type(received_at) not in (int, float) or not 0 < received_at < 253402300799):
            return 400, {"error": "invalid private unsupported message marker"}
        self.system.conversation.record_private_unsupported(
            session, event_id, sorted(set(types)), datetime.fromtimestamp(received_at, timezone.utc).isoformat())
        return 200, {"ok": True}

    def handle_video_analyze(self, file_path: str, question: str = "") -> tuple[int, dict]:
        if not file_path.strip():
            return 400, {"error": "缺少本地视频路径"}
        result = self.system.elysia.analyze_video(file_path.strip(), question.strip())
        filename = os.path.basename(file_path.strip())
        message_id, reply_id = self.system.conversation.record_display_turn(f"分析视频：{filename}", result)
        return 200, {
            "message_id": message_id,
            "reply_id": reply_id,
            "reply": result["reply"],
            "model": result["model"],
            "fallback": result["fallback"],
            "notes": result["notes"],
            "sources": result["sources"],
            "duration_seconds": result["duration_seconds"],
            "frames_analyzed": result["frames_analyzed"],
            "transcript": result["transcript"],
            "presentation": self._presentation(
                expression=result["reply"], action="speaking",
                interaction="chatting",
            ),
        }

    def handle_vision_devices(self) -> tuple[int, dict]:
        return 200, {"devices": self.system.elysia.list_vision_devices()}

    def handle_vision_snapshot(self, data: dict) -> tuple[int, dict]:
        question = str(data.get("question", "")).strip()
        camera_index = data.get("camera_index")
        if isinstance(camera_index, bool):
            raise ValueError("camera_index 不能为布尔值")
        idx = int(camera_index) if camera_index is not None else None
        if idx is not None and idx < 0:
            raise ValueError("camera_index 不能为负数")
        if len(question) > 1000:
            raise ValueError("question 长度不能超过 1000 字符")
        raw_b64 = data.get("image_base64")
        if raw_b64:
            import binascii
            try:
                frame_bytes = base64.b64decode(str(raw_b64), validate=True)
            except (binascii.Error, ValueError) as exc:
                raise ValueError("image_base64 不是合法的 Base64 编码") from exc
        else:
            frame_bytes = None
        result = self.system.elysia.look_around(
            question, camera_index=idx, frame_bytes=frame_bytes
        )
        prompt_label = f"看看外面：{question}" if question else "看看外面的景象"
        message_id, reply_id = self.system.conversation.record_display_turn(
            prompt_label, result
        )
        return 200, {
            "message_id": message_id,
            "reply_id": reply_id,
            "reply": result["reply"],
            "description": result["description"],
            "backend": result["backend"],
            "model": result["model"],
            "fallback": result["fallback"],
            "width": result["width"],
            "height": result["height"],
            "presentation": self._presentation(
                expression=result["reply"], action="speaking",
                interaction="chatting",
            ),
        }

    def handle_vision_watch_status(self) -> tuple[int, dict]:
        return 200, self.system.elysia.vision_watch_status()

    def handle_vision_watch_start(self, data: dict) -> tuple[int, dict]:
        camera_index = data.get("camera_index")
        max_minutes = data.get("max_minutes")
        if isinstance(camera_index, bool):
            raise ValueError("camera_index 不能为布尔值")
        if isinstance(max_minutes, bool):
            raise ValueError("max_minutes 不能为布尔值")
        idx = int(camera_index) if camera_index is not None else None
        if idx is not None and idx < 0:
            raise ValueError("camera_index 不能为负数")
        max_cap = max(1, int(getattr(self.system.settings, "vision_watch_max_minutes", 30)))
        mins = max(1, min(int(max_minutes), max_cap)) if max_minutes is not None else None

        def _on_share(reply_text: str, _res: Any) -> None:
            self._broadcast_ws({
                "type": "proactive",
                "kind": "vision_watch",
                "reply": reply_text,
                "message": reply_text,
                "presentation": self._presentation(
                    expression=reply_text, action="speaking", interaction="chatting"
                ),
            })

        status = self.system.elysia.start_vision_watch(
            camera_index=idx, max_minutes=mins, on_share=_on_share
        )
        return 200, status

    def handle_vision_watch_stop(self, data: dict) -> tuple[int, dict]:
        reason = str(data.get("reason", "user_requested")).strip() or "user_requested"
        return 200, self.system.elysia.stop_vision_watch(reason=reason)

    def handle_vision_watch_preview(self) -> tuple[int, dict]:
        jpeg = self.system.elysia.vision_preview_jpeg()
        if not jpeg:
            return 200, {"available": False, "image_base64": None}
        return 200, {
            "available": True,
            "image_base64": base64.b64encode(jpeg).decode("ascii"),
        }

    def _load_link_proposal_secret(self) -> str:
        row = self.system.db.query_one(
            "SELECT value FROM runtime_flags WHERE key = 'link_proposal_secret'"
        )
        if row and row["value"]:
            return row["value"]
        secret = secrets.token_hex(32)
        self.system.db.execute(
            "INSERT OR REPLACE INTO runtime_flags (key, value, updated_at) "
            "VALUES ('link_proposal_secret', ?, ?)",
            (secret, datetime.now(timezone.utc).isoformat()),
        )
        return secret

    def _sign_link_proposal(self, details: dict, expires_at: float) -> str:
        payload = {
            "proposal_id": details["proposal_id"],
            "request_id": details["request_id"],
            "url_sha256": details["url_sha256"],
            "final_url_sha256": details["final_url_sha256"],
            "actor": details["actor"],
            "expires_at": expires_at,
        }
        body = base64.urlsafe_b64encode(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        ).rstrip(b"=").decode("ascii")
        signature = hmac.new(
            self._link_proposal_secret.encode(), body.encode("ascii"), hashlib.sha256
        ).hexdigest()
        return f"{body}.{signature}"

    def _verify_link_proposal(self, token: object) -> dict | None:
        if not isinstance(token, str) or token.count(".") != 1:
            return None
        body, signature = token.split(".", 1)
        expected = hmac.new(
            self._link_proposal_secret.encode(), body.encode("ascii"), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(signature, expected):
            return None
        try:
            padding = "=" * (-len(body) % 4)
            payload = json.loads(base64.urlsafe_b64decode(body + padding))
        except (ValueError, json.JSONDecodeError, UnicodeDecodeError):
            return None
        if not isinstance(payload, dict):
            return None
        try:
            expired = float(payload.get("expires_at", 0)) <= time.time()
        except (TypeError, ValueError):
            return None
        if expired:
            return None
        return payload

    def _recover_link_proposals(self) -> None:
        """从现有黑匣恢复近期 pending 决策，服务重启后仍可完成结果关联。"""
        try:
            blackbox = self.system.elysia.blackbox
            events = blackbox.read_audit(
                approved_by=blackbox.subject_id,
                purpose="链接打开决策恢复",
                limit=LINK_RECOVERY_EVENT_LIMIT,
                include_payload=True,
            )
        except Exception:
            # 恢复失败时结果请求会因找不到决策而明确失败，不能放行打开。
            return
        with self._link_proposals_lock:
            for event in reversed(events):
                if event.get("event_type") != "link_open_audit":
                    continue
                payload = event.get("payload", {})
                details = payload.get("payload", {}) if isinstance(payload, dict) else {}
                if not isinstance(details, dict):
                    continue
                proposal_id = details.get("proposal_id")
                if not isinstance(proposal_id, str) or not LINK_PROPOSAL_PATTERN.fullmatch(proposal_id):
                    continue
                if details.get("stage") == "decision":
                    if details.get("decision") == "confirmed" and details.get("result") == "pending":
                        self._link_proposals[proposal_id] = {
                            **details,
                            "event_id": event["event_id"],
                            "completed_result": None,
                            "result_event_id": None,
                        }
                elif details.get("stage") == "result":
                    proposal = self._link_proposals.get(proposal_id)
                    if proposal is not None:
                        proposal["completed_result"] = details.get("result")
                        proposal["result_event_id"] = event["event_id"]

    @staticmethod
    def _is_public_address(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
            address = address.ipv4_mapped
        return (
            address.is_global
            and not address.is_multicast
            and not address.is_unspecified
            and not address.is_reserved
        )

    @classmethod
    def _resolve_public_addresses(cls, host: str, port: int) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        addresses: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
        for info in infos:
            raw_address = info[4][0].split("%", 1)[0]
            address = ipaddress.ip_address(raw_address)
            if not cls._is_public_address(address):
                raise ValueError("域名解析到内网、保留或非公网地址")
            addresses.append(address)
        if not addresses:
            raise ValueError("域名未解析到公网 A/AAAA 地址")
        return addresses

    @staticmethod
    def _is_ip_literal(host: str) -> bool:
        if ":" in host or re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", host):
            return True
        labels = host.split(".")
        numeric = re.compile(r"(?:0x[0-9a-f]{1,8}|[0-9]{1,10})", re.IGNORECASE)
        return bool(labels) and (
            all(numeric.fullmatch(label) for label in labels)
            or numeric.fullmatch(labels[-1]) is not None
        )

    @staticmethod
    def _is_valid_host(host: str) -> bool:
        if not host or len(host) > 253 or host.endswith("."):
            return False
        label_pattern = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
        return all(label_pattern.fullmatch(label) for label in host.split("."))

    def _review_link_url(self, url: str, *, verify_network: bool) -> tuple[dict | None, list[str]]:
        reasons: list[str] = []
        if not url or len(url) > 2048:
            reasons.append("链接必须是非空且不超过 2048 个字符的字符串")
        if any(character.isspace() or ord(character) < 0x20 or ord(character) == 0x7f for character in url):
            reasons.append("链接包含空白或控制字符")
        if "\\" in url:
            reasons.append("链接包含浏览器解析歧义字符")
        if re.search(r"%(?:0[0-9a-f]|1[0-9a-f]|7f)", url, re.IGNORECASE):
            reasons.append("链接包含编码后的控制字符")
        try:
            parsed = urlsplit(url)
            scheme = parsed.scheme.lower()
            host = (parsed.hostname or "").lower()
            port = parsed.port
        except (UnicodeError, ValueError):
            return None, ["链接无法解析"]
        if scheme not in {"http", "https"}:
            reasons.append("只允许 HTTP 或 HTTPS 链接")
        if not parsed.netloc or not host:
            reasons.append("链接缺少有效主机")
        if parsed.username is not None or parsed.password is not None:
            reasons.append("链接包含账号或密码信息")
        if parsed.netloc.endswith(":"):
            reasons.append("链接端口无效")
        if port is not None and not 1 <= port <= 65535:
            reasons.append("链接端口无效")
        if host.endswith("."):
            host = host[:-1]
        if "%" in host or not re.fullmatch(r"[\x21-\x7e]+", host):
            reasons.append("主机包含编码歧义")
        if self._is_ip_literal(host):
            reasons.append("不允许直接打开 IP 地址链接")
        if host in {"localhost", "localhost.localdomain", "localtest.me"} or host.endswith(LINK_LOCAL_HOST_SUFFIXES):
            reasons.append("不允许直接打开本机或局域网主机链接")
        if not self._is_valid_host(host):
            reasons.append("主机格式无效")
        if reasons:
            return None, reasons

        effective_port = port or (443 if scheme == "https" else 80)
        authority = f"[{host}]" if ":" in host else host
        if port is not None:
            authority += f":{port}"
        normalized_url = urlunsplit((scheme, authority, parsed.path or "/", parsed.query, ""))
        final_url = normalized_url
        if verify_network:
            try:
                self._resolve_public_addresses(host, effective_port)
                final_url = self._probe_redirect_chain(normalized_url)
            except (OSError, http.client.HTTPException, ValueError) as exc:
                return None, [f"无法确认公网最终导航目标：{exc}"]
        return {
            "normalized_url": normalized_url,
            "scheme": scheme,
            "host": host,
            "port": effective_port,
            "final_url": final_url,
        }, []

    def _request_target(
        self,
        review: dict,
        addresses: list[ipaddress.IPv4Address | ipaddress.IPv6Address],
    ) -> tuple[int, str | None]:
        """探测已审核 URL，连接固定到本次验证过的公网地址。

        HTTPConnection 仍保留原始主机名，因此 Host 头和 HTTPS SNI/证书校验
        都针对原域名；实际 TCP 连接不再按域名二次解析。
        """
        parsed = urlsplit(review["normalized_url"])
        target = urlunsplit(("", "", parsed.path or "/", parsed.query, ""))
        last_error: OSError | http.client.HTTPException | None = None
        for address in addresses:
            connection: http.client.HTTPConnection | None = None
            raw_socket: socket.socket | None = None
            response = None
            try:
                raw_socket = socket.create_connection(
                    (str(address), review["port"]),
                    timeout=LINK_PROBE_TIMEOUT_SECONDS,
                )
                if review["scheme"] == "https":
                    raw_socket = ssl.create_default_context().wrap_socket(
                        raw_socket,
                        server_hostname=review["host"],
                    )
                connection = http.client.HTTPConnection(
                    review["host"],
                    review["port"],
                    timeout=LINK_PROBE_TIMEOUT_SECONDS,
                )
                connection.sock = raw_socket
                connection.request(
                    "GET",
                    target,
                    headers={
                        "User-Agent": "Elysia-Link-Safety/1.2",
                        "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
                        "Range": "bytes=0-0",
                        "Connection": "close",
                    },
                )
                response = connection.getresponse()
                return response.status, response.getheader("Location")
            except (OSError, http.client.HTTPException) as exc:
                last_error = exc
            finally:
                if response is not None:
                    response.close()
                if connection is not None:
                    connection.close()
                elif raw_socket is not None:
                    raw_socket.close()
        if last_error is not None:
            raise last_error
        raise OSError("域名未解析到可连接的公网 A/AAAA 地址")

    def _probe_redirect_chain(self, url: str) -> str:
        current = url
        redirects = {301, 302, 303, 307, 308}
        for _ in range(LINK_MAX_REDIRECTS + 1):
            review, reasons = self._review_link_url(current, verify_network=False)
            if review is None:
                raise ValueError("；".join(reasons))
            addresses = self._resolve_public_addresses(review["host"], review["port"])
            status, location = self._request_target(review, addresses)
            if status in redirects:
                if not location:
                    raise ValueError("重定向缺少 Location")
                current = urljoin(current, location)
                continue
            if 300 <= status < 400:
                raise ValueError("无法确认的重定向响应")
            return review["normalized_url"]
        raise ValueError("重定向次数超过限制")

    @staticmethod
    def _link_risk(review: dict) -> tuple[str, list[str]]:
        reasons: list[str] = []
        parsed = urlsplit(review["normalized_url"])
        host = review["host"]
        scheme = review["scheme"]
        if scheme == "http":
            reasons.append("链接使用明文 HTTP，传输内容可能被窃听或篡改")
        if host in LINK_SHORT_HOSTS:
            reasons.append("这是短链接，最终目标需要在打开前复核重定向链")
        if any(label.startswith("xn--") for label in host.split(".")):
            reasons.append("域名包含 Punycode 编码，可能存在同形异义字符")
        if parsed.port is not None and parsed.port != (443 if scheme == "https" else 80):
            reasons.append("链接使用了非标准端口")
        if len(host.split(".")) > 4:
            reasons.append("域名包含异常多的子域名")
        target_text = f"{host}{parsed.path}".lower()
        if any(word in target_text for word in LINK_SENSITIVE_WORDS):
            reasons.append("链接路径或域名涉及登录、支付、钱包等敏感操作")
        if review["final_url"] != review["normalized_url"]:
            reasons.append("链接会重定向到另一个最终目标")
        return ("medium" if reasons else "low"), reasons

    def _record_link_audit_event(self, details: dict) -> str | None:
        try:
            return self.system.elysia.blackbox.record(
                "link_open_audit",
                actor=details["actor"],
                summary=f"链接审查：{details['host']} -> {details['decision']}",
                decision=f"{details['stage']}:{details['decision']}:{details['result']}",
                risk=details["risk"],
                rule_version=details["rule_version"],
                result=details["result"],
                payload=details,
            )
        except Exception:
            return None

    def handle_link_audit(self, payload: dict) -> tuple[int, dict]:
        if not isinstance(payload, dict):
            return 400, {"error": "请求体必须是 JSON 对象"}
        stage = payload.get("stage")
        decision = payload.get("decision")
        result = payload.get("result")
        proposal_id = payload.get("proposal_id")
        if not isinstance(stage, str) or stage not in LINK_AUDIT_STAGES:
            return 400, {"error": "stage 无效"}
        if not isinstance(decision, str) or decision not in LINK_AUDIT_DECISIONS:
            return 400, {"error": "decision 无效"}
        if not isinstance(result, str) or result not in LINK_AUDIT_RESULTS:
            return 400, {"error": "result 无效"}

        if stage == "result":
            required = {"proposal_id", "proposal_token", "decision", "result", "stage"}
            if set(payload) != required:
                return 400, {"error": "result 阶段只接受服务端签发的 proposal 与打开结果"}
            if not isinstance(proposal_id, str) or not LINK_PROPOSAL_PATTERN.fullmatch(proposal_id):
                return 400, {"error": "proposal_id 无效"}
            proposal_token = payload.get("proposal_token")
            if decision != "confirmed" or result not in {"opened", "failed", "unverified"}:
                return 400, {"error": "result 阶段只接受已确认链接的打开结果"}
            with self._link_proposals_lock:
                proposal = self._link_proposals.get(proposal_id)
                if proposal is None:
                    return 409, {"error": "confirmed pending 决策不存在或无法恢复"}
                if proposal["completed_result"] is not None:
                    return 409, {"error": "该链接提案已使用，不能重复提交"}
                claims = self._verify_link_proposal(proposal_token)
                bound_fields = (
                    "proposal_id", "request_id", "url_sha256",
                    "final_url_sha256", "actor",
                )
                if (
                    claims is None
                    or proposal.get("proposal_token") != proposal_token
                    or any(claims.get(field) != proposal.get(field) for field in bound_fields)
                ):
                    return 409, {"error": "链接提案签名无效、已过期或与原始请求不匹配"}
                details = {
                    "proposal_id": proposal_id,
                    "actor": proposal["actor"],
                    "url_sha256": proposal["url_sha256"],
                    "scheme": proposal["scheme"],
                    "host": proposal["host"],
                    "risk": proposal["risk"],
                    "reasons": proposal["reasons"],
                    "decision": "confirmed",
                    "result": result,
                    "stage": "result",
                    "rule_version": proposal["rule_version"],
                    "source_sha256": proposal["source_sha256"],
                    "final_url_sha256": proposal["final_url_sha256"],
                }
                event_id = self._record_link_audit_event(details)
                if not event_id:
                    return 503, {"error": "链接结果未写入审计，confirmed pending 决策仍可恢复"}
                proposal["completed_result"] = result
                proposal["result_event_id"] = event_id
            return 200, {"ok": True, "proposal_id": proposal_id, "event_id": event_id}

        allowed_fields = {
            "url", "actor", "decision", "result", "stage", "rule_version", "source",
            "request_id",
        }
        if not set(payload) <= allowed_fields:
            return 400, {"error": "decision 阶段包含无效或伪造字段"}
        request_id = payload.get("request_id")
        if decision == "confirmed":
            if not self._valid_conversation_id(request_id):
                return 400, {"error": "confirmed decision 必须包含有效 request_id"}
        elif "request_id" in payload:
            return 400, {"error": "非 confirmed decision 不接受 request_id"}
        else:
            request_id = None
        url = payload.get("url")
        if not isinstance(url, str) or not url or len(url) > 2048:
            return 400, {"error": "url 必须是非空且不超过 2048 个字符的字符串"}
        actor = payload.get("actor")
        if not isinstance(actor, str) or actor not in LINK_AUDIT_ACTORS:
            return 400, {"error": "actor 无效"}
        rule_version = payload.get("rule_version")
        if rule_version != LINK_AUDIT_RULE_VERSION:
            return 400, {"error": "rule_version 无效"}
        source = payload.get("source", "")
        if not isinstance(source, str) or len(source) > 120:
            return 400, {"error": "source 无效"}
        expected = "pending" if decision == "confirmed" else "not_opened"
        if result != expected:
            return 400, {"error": "decision 与 result 不匹配"}

        review, reasons = self._review_link_url(url, verify_network=decision == "confirmed")
        if review is None:
            if decision != "blocked":
                return 400, {"error": "链接目标不安全", "reasons": reasons}
            try:
                parsed = urlsplit(url)
                scheme = parsed.scheme.lower()
                host = (parsed.hostname or "").lower()
            except (UnicodeError, ValueError):
                scheme, host = "", ""
            if not re.fullmatch(r"[a-z][a-z0-9+.-]{0,15}", scheme):
                scheme = "invalid"
            if not re.fullmatch(r"[\x21-\x7e]{1,253}", host):
                host = ""
            risk = "high"
            canonical_reasons = list(dict.fromkeys(reasons))
            final_url = url
        else:
            risk, canonical_reasons = self._link_risk(review)
            scheme = review["scheme"]
            host = review["host"]
            final_url = review["final_url"]
        try:
            url_bytes = url.encode("utf-8", errors="surrogatepass")
            source_bytes = source.encode("utf-8", errors="surrogatepass")
            final_bytes = final_url.encode("utf-8", errors="surrogatepass")
        except UnicodeEncodeError:
            return 400, {"error": "url 无法解析"}
        proposal_id = "lop_" + secrets.token_hex(16) if decision == "confirmed" else None
        expires_epoch = time.time() + LINK_PROPOSAL_TTL_SECONDS if decision == "confirmed" else None
        expires_at = (
            datetime.fromtimestamp(expires_epoch, timezone.utc).isoformat(timespec="seconds")
            if expires_epoch is not None else None
        )
        details = {
            "proposal_id": proposal_id,
            "request_id": request_id,
            "actor": actor,
            "url_sha256": hashlib.sha256(url_bytes).hexdigest(),
            "scheme": scheme,
            "host": host,
            "risk": risk,
            "reasons": canonical_reasons,
            "decision": decision,
            "result": result,
            "stage": "decision",
            "rule_version": rule_version,
            "source_sha256": hashlib.sha256(source_bytes).hexdigest() if source else "",
            "final_url_sha256": hashlib.sha256(final_bytes).hexdigest(),
            "expires_at": expires_at,
        }
        proposal_token = (
            self._sign_link_proposal(details, expires_epoch)
            if expires_epoch is not None else None
        )
        if proposal_token is not None:
            details["proposal_token"] = proposal_token
        with self._link_proposals_lock:
            if proposal_id in self._link_proposals:
                return 409, {"error": "proposal_id 已存在"}
            event_id = self._record_link_audit_event(details)
            if not event_id:
                return 503, {"error": "链接审计写入失败，链接未打开"}
            if decision == "confirmed":
                self._link_proposals[proposal_id] = {
                    **details,
                    "event_id": event_id,
                    "completed_result": None,
                    "result_event_id": None,
                }
        response = {
            "ok": True,
            "event_id": event_id,
            "risk": risk,
            "reasons": canonical_reasons,
        }
        if proposal_id is not None:
            response["proposal_id"] = proposal_id
            response["proposal_token"] = proposal_token
            response["request_id"] = request_id
            response["expires_at"] = expires_at
        return 200, response

    def handle_group_memory(self, operation: str, data: dict) -> tuple[int, dict]:
        fusion = self.system.memory_fusion
        empty = {"group_memory": [], "owner_public_profile": [], "halted": False}
        if fusion is None or not self.system.settings.memory_fusion_enabled:
            return 200, empty if operation == "context" else {"changed": False}
        group, user = data.get("group_id"), data.get("user_id")
        value = data.get("query" if operation == "context" else "text")
        if (
            type(group) not in {int, str} or type(user) not in {int, str}
            or not isinstance(value, str) or len(value) > 4000
        ):
            return 400, {"error": "群记忆请求格式无效"}
        try:
            if operation == "context":
                query = GroupMaterialManager.sanitize_explicit_text(value) if value.strip() else ""
                result = fusion.retrieve_for_group(group, user, query)
                if fusion.group_retrieval_halted(group):
                    return 200, empty | {"halted": True}
                return 200, {
                    "halted": False,
                    "group_memory": [
                        {"category": hit.semantic_type, "text": hit.content[:240]}
                        for hit in result["group_memory"]
                    ],
                    "owner_public_profile": [
                        {"category": item["category"], "text": item["public_statement"]}
                        for item in result["owner_public_profile"]
                    ],
                }
            actions = GroupMemoryActions(fusion.group_store, group)
            if operation == "observe":
                if is_group_memory_command(value) or not value.strip():
                    return 200, {"changed": False}
                name = data.get("display_name", "")
                if not isinstance(name, str) or len(name) > 128:
                    return 400, {"error": "群记忆显示名格式无效"}
                name = GroupMaterialManager.sanitize_explicit_text(name) if name.strip() else ""
                text = GroupMaterialManager.sanitize_explicit_text(value)
                return 200, {"changed": actions.observe(user, text, display_name=name)}
            admin = data.get("admin") is True  # Attested by the authenticated Bridge.
            if value == RETRACT_ALL and not admin:
                return 403, {"error": "群记忆全部撤回需要群管理权限"}
            if value.startswith((CORRECT + " ", CORRECT + "：", CORRECT + ":")):
                claim = GroupMaterialManager.sanitize_explicit_text(value[len(CORRECT):].lstrip(" ：:"))
                value = f"{CORRECT}：{claim}"
            return 200, {"changed": actions.command(user, value, admin=admin)}
        except ScopeBoundaryViolationError:
            return 200, empty | {"halted": True}
        except (GroupMemoryError, GroupMaterialError):
            return 400, {"error": "群记忆请求未通过校验"}

    def handle_public_safe(self, method: str, path: str, data: dict) -> tuple[int, dict]:
        profiles = self.system.public_safe_profiles
        if profiles is None or not self.system.settings.memory_fusion_enabled:
            return 503, {"error": "公开默契未启用"}
        if method == "GET":
            return 200, {"profiles": profiles.list()}
        profile_id = data.get("profile_id")
        if profile_id is not None and (not isinstance(profile_id, str) or not profile_id.strip()):
            return 400, {"error": "公开默契 ID 无效"}
        if path.endswith("/revoke"):
            if not profile_id and data.get("all") is not True:
                return 400, {"error": "请指定公开默契 ID 或显式撤回全部"}
            return 200, {"revoked": profiles.revoke(profile_id)}
        if profile_id:
            return 200, {"profile": profiles.approve(profile_id)}
        source_id = data.get("source_memory_id")
        if source_id is not None and (not isinstance(source_id, str) or not source_id.strip()):
            return 400, {"error": "源记忆 ID 无效"}
        return 200, {"profile": profiles.add(
            data.get("public_statement", ""), category=data.get("category", "PUBLIC_PREFERENCE"),
            source_memory_id=source_id, approval_source="admin_api",
        )}

    def handle_group_material_ingest(self, data: dict) -> tuple[int, dict]:
        if set(data) != {"group_id", "message_id", "text"}:
            return 400, {"error": "内部投递字段无效"}
        group_id = data["group_id"]
        message_id = data["message_id"]
        text = data["text"]
        if isinstance(group_id, bool) or not isinstance(group_id, (int, str)):
            return 400, {"error": "group_id 无效"}
        if isinstance(message_id, bool) or not isinstance(message_id, (int, str)):
            return 400, {"error": "message_id 无效"}
        if not isinstance(text, str):
            return 400, {"error": "text 无效"}
        try:
            material = self.system.group_materials.ingest_explicit(
                raw_group_id=group_id,
                raw_message_id=message_id,
                text=text,
            )
        except AuditUnavailable:
            return 503, {"error": "审计不可用，材料未接收"}
        except PolicyError as exc:
            return 403, {"error": str(exc)}
        except GroupMaterialError as exc:
            return 400, {"error": str(exc)}
        return 200, {
            "ok": True,
            "material_id": material["id"],
            "status": material["status"],
            "duplicate": material.get("duplicate", False),
        }

    def handle_group_review_list(
        self, status: str | None = None, limit: int = 20
    ) -> tuple[int, dict]:
        items = self.system.group_materials.list_review(status=status, limit=limit)
        return 200, {"count": len(items), "items": items}

    def handle_group_review_detail(self, material_id: str) -> tuple[int, dict]:
        if not re.fullmatch(r"qqm_[0-9a-f]{24}", material_id):
            return 400, {"error": "材料 ID 无效"}
        try:
            return 200, self.system.group_materials.get_review(material_id)
        except KeyError:
            return 404, {"error": "材料不存在"}

    def handle_group_review_decision(self, material_id: str, data: dict) -> tuple[int, dict]:
        if not re.fullmatch(r"qqm_[0-9a-f]{24}", material_id):
            return 400, {"error": "材料 ID 无效"}
        if not set(data) <= {"decision", "expected_version", "reason_code"}:
            return 400, {"error": "审阅字段无效"}
        decision = data.get("decision")
        version = data.get("expected_version")
        if decision not in {"approve", "reject", "revoke"}:
            return 400, {"error": "审阅决定无效"}
        if isinstance(version, bool) or not isinstance(version, int) or version < 1:
            return 400, {"error": "expected_version 无效"}
        manager = self.system.group_materials
        if decision == "approve":
            material = manager.approve_material(
                material_id, expected_version=version, reviewer="local_admin"
            )
        elif decision == "reject":
            material = manager.reject_material(
                material_id,
                expected_version=version,
                reviewer="local_admin",
                reason_code=data.get("reason_code", "HUMAN_REJECTED"),
            )
        else:
            material = manager.revoke_material(
                material_id, expected_version=version, reviewer="local_admin"
            )
        return 200, manager.review_payload(material)

    def handle_group_review_withdraw(self, material_id: str, data: dict) -> tuple[int, dict]:
        if not re.fullmatch(r"qqm_[0-9a-f]{24}", material_id):
            return 400, {"error": "材料 ID 无效"}
        if set(data) != {"expected_version"}:
            return 400, {"error": "撤回字段无效"}
        version = data["expected_version"]
        if isinstance(version, bool) or not isinstance(version, int) or version < 1:
            return 400, {"error": "expected_version 无效"}
        manager = self.system.group_materials
        material = manager.withdraw_material(
            material_id,
            expected_version=version,
            actor="qq_group_reviewer",
            decided_by="local_admin",
            reason_code="ADMIN_WITHDREW",
        )
        return 200, manager.review_payload(material)

    def handle_group_policy_create(self, data: dict) -> tuple[int, dict]:
        if set(data) != {"group_id"} or isinstance(data["group_id"], bool) or not isinstance(data["group_id"], (int, str)):
            return 400, {"error": "group_id 无效"}
        manager = self.system.group_materials
        group_key = manager.derive_group_key(data["group_id"], self.system.settings.qq_group_id_key)
        return 200, manager.create_policy(group_key)

    def handle_group_policy_list(self) -> tuple[int, dict]:
        items = self.system.group_materials.list_policies()
        return 200, {"count": len(items), "items": items}

    def handle_group_policy_detail(self, group_key: str) -> tuple[int, dict]:
        policy = self.system.group_materials.get_policy(group_key)
        if policy is None:
            return 404, {"error": "群策略不存在"}
        return 200, policy

    def handle_group_policy_configure(self, group_key: str, data: dict) -> tuple[int, dict]:
        required = {
            "notice_version", "notice_text", "announced_at", "objection_until",
            "withdrawal_route", "admin_authorized_at", "enabled", "expected_version",
        }
        if set(data) != required or not isinstance(data["enabled"], bool):
            return 400, {"error": "群策略字段无效"}
        policy = self.system.group_materials.configure_policy(
            group_key,
            notice_version=data["notice_version"],
            notice_text=data["notice_text"],
            announced_at=data["announced_at"],
            objection_until=data["objection_until"],
            withdrawal_route=data["withdrawal_route"],
            admin_authorized_at=data["admin_authorized_at"],
            enabled=data["enabled"],
            expected_version=data["expected_version"],
        )
        return 200, policy

    def handle_group_policy_state(self, group_key: str, data: dict) -> tuple[int, dict]:
        if set(data) != {"enabled", "expected_version"} or not isinstance(data["enabled"], bool):
            return 400, {"error": "群策略状态字段无效"}
        policy = self.system.group_materials.set_policy_enabled(
            group_key,
            enabled=data["enabled"],
            expected_version=data["expected_version"],
        )
        return 200, policy

    def handle_group_policy_revoke(self, group_key: str, data: dict) -> tuple[int, dict]:
        if set(data) != {"expected_version"}:
            return 400, {"error": "撤销字段无效"}
        policy = self.system.group_materials.revoke_policy(
            group_key, expected_version=data["expected_version"], reviewer="local_admin"
        )
        return 200, policy

    def handle_group_review_audit(self, limit: int = 50) -> tuple[int, dict]:
        items = self.system.group_materials.review_audit(limit=limit)
        return 200, {"count": len(items), "items": items}

    def handle_history(self, limit: int = 20, conversation_id: str = "default",
                       client_message_id: str | None = None) -> tuple[int, dict]:
        if not self._valid_conversation_id(conversation_id):
            return 400, {"error": "无效的会话 ID"}
        if client_message_id is not None and not self._valid_conversation_id(client_message_id):
            return 400, {"error": "无效的客户端消息 ID"}
        items = self.system.conversation.display_history(
            conversation_id, max(1, min(limit, 50)), client_message_id)
        return 200, {"count": len(items), "items": items}

    @staticmethod
    def _valid_conversation_id(value: object) -> bool:
        return isinstance(value, str) and bool(value.strip()) and len(value) <= 128

    def _send_resumed_reply(self, message: str, result: dict, conversation_id: str) -> None:
        payload = {"type": "resumed_chat", "message": message, **self._chat_payload(result)}
        with self._ws_sessions_lock:
            handlers = [handler for handler, session in self._ws_sessions.items() if session == conversation_id]
        for handler in handlers:
            with self._ws_sessions_lock:
                if self._ws_sessions.get(handler) != conversation_id:
                    continue
                try:
                    self._ws_send_json(handler, payload)
                except (OSError, ValueError):
                    self._ws_sessions.pop(handler, None)

    def _broadcast_ws(self, payload: dict[str, Any]) -> None:
        """向所有已连接的前端 WebSocket 会话广播消息。"""
        with self._ws_connections_lock:
            handlers = list(self._ws_connections)
        for handler in handlers:
            try:
                self._ws_send_json(handler, payload)
            except (OSError, ValueError):
                with self._ws_connections_lock:
                    self._ws_connections.discard(handler)
                with self._ws_sessions_lock:
                    self._ws_sessions.pop(handler, None)

    def _on_proactive_message(self, event) -> None:
        """她主动说话：推给所有在线前端（已由心跳写入对话历史，离线也不丢）。"""
        content = str(event.payload.get("content") or "")
        if not content:
            return
        payload = {
            "type": "proactive",
            "queued": False,
            "message_id": None,
            "client_message_id": None,
            "reply_id": event.payload.get("message_id"),
            "reply": content,
            "trust_state": None,
            "memories_written": [],
            "model": None,
            "fallback": False,
            "notes": [],
            "sources": [],
            "language": {},
            "presentation": self._presentation(
                expression=content, action="speaking", interaction="chatting",
            ),
        }
        scoped = event.payload.get("conversation_id") == "default"
        if scoped:
            handlers = self._private_frontend_handlers()
        else:
            with self._ws_connections_lock:
                handlers = list(self._ws_connections)
        for handler in handlers:
            try:
                self._ws_send_json(handler, payload)
            except (OSError, ValueError):
                with self._ws_connections_lock:
                    self._ws_connections.discard(handler)
                if scoped:
                    with self._ws_sessions_lock:
                        self._ws_sessions.pop(handler, None)

    # ---- 鉴权与 WebSocket ---------------------------------------------

    @staticmethod
    def _redact_log_tokens(line: str) -> str:
        def redact(match: re.Match) -> str:
            key = match.group(1)
            decoded = key
            for _ in range(3):
                next_value = unquote(decoded)
                if next_value == decoded:
                    break
                decoded = next_value
            if "token" in decoded.lower():
                return f"{key}=***"
            return match.group(0)

        return re.sub(r"([^&\s\"']+)=([^&\s\"']+)", redact, line)

    @staticmethod
    def _provided_token(handler: BaseHTTPRequestHandler, *, allow_query: bool = True) -> str:
        provided = handler.headers.get("X-Auth-Token", "") or ""
        auth = handler.headers.get("Authorization", "") or ""
        if not provided and auth.lower().startswith("bearer "):
            provided = auth[7:].strip()
        if not provided and allow_query:
            query = parse_qs(urlparse(handler.path).query)
            provided = (query.get("token") or [""])[0]
        return provided

    def _authorized(self, handler: BaseHTTPRequestHandler, *, require_header: bool = False) -> bool:
        """token 鉴权；未配置 api_token 时放行（仍只监听回环地址）。"""
        if not self.api_token:
            return not require_header
        return hmac.compare_digest(
            self._provided_token(handler, allow_query=not require_header), self.api_token,
        )

    def _ingest_authorized(self, handler: BaseHTTPRequestHandler, *, memory_route: bool = False) -> bool:
        token = self.system.settings.qq_group_ingest_token
        if len(token) < 16:
            return False
        try:
            loopback = ipaddress.ip_address(handler.client_address[0]).is_loopback
        except ValueError:
            loopback = False
        if memory_route:
            loopback = handler.client_address[0] in {"127.0.0.1", "::1"}
        return loopback and hmac.compare_digest(self._provided_token(handler, allow_query=not memory_route), token)

    def _public_safe_authorized(self, handler: BaseHTTPRequestHandler) -> bool:
        if handler.client_address[0] not in {"127.0.0.1", "::1"}:
            return False
        provided = self._provided_token(handler, allow_query=False)
        return bool(self.api_token and hmac.compare_digest(provided, self.api_token)) or self._review_authorized(handler)

    def _review_authorized(self, handler: BaseHTTPRequestHandler) -> bool:
        token = self.system.settings.qq_group_review_token
        if len(token) < 16:
            return False
        try:
            loopback = ipaddress.ip_address(handler.client_address[0]).is_loopback
        except ValueError:
            loopback = False
        if not loopback:
            return False
        try:
            host = urlsplit("//" + handler.headers.get("Host", "")).hostname
        except ValueError:
            return False
        if not host or not self._is_loopback_host(host):
            return False
        now = time.monotonic()
        key = handler.client_address[0]
        with self._review_attempts_lock:
            recent = [stamp for stamp in self._review_attempts.get(key, []) if now - stamp < 60]
            if len(recent) >= 60:
                self._review_attempts[key] = recent
                return False
            recent.append(now)
            self._review_attempts[key] = recent
        return hmac.compare_digest(
            self._provided_token(handler, allow_query=False), token
        )

    @staticmethod
    def _is_loopback_host(host: str) -> bool:
        if host.lower() == "localhost":
            return True
        try:
            return ipaddress.ip_address(host).is_loopback
        except ValueError:
            return False

    def _hostname_allowed(self, hostname: str | None) -> bool:
        if not hostname:
            return False
        hostname = hostname.lower()
        try:
            address = ipaddress.ip_address(hostname)
        except ValueError:
            pass
        else:
            return address.is_loopback if self._is_loopback_host(self.host) else True
        allowed = {"localhost", socket.gethostname().lower()}
        if not self._is_loopback_host(self.host) and self.host not in {"0.0.0.0", "::"}:
            allowed.add(self.host.lower())
        return hostname in allowed

    def _endpoint_allowed(self, value: str, default_port: int) -> bool:
        try:
            parsed = urlsplit("//" + value) if "://" not in value else urlsplit(value)
            port = parsed.port or default_port
        except ValueError:
            return False
        expected_port = self._http.server_port if self._http is not None else self.port
        return self._hostname_allowed(parsed.hostname) and port == expected_port

    def _request_allowed(self, handler: BaseHTTPRequestHandler) -> bool:
        host = handler.headers.get("Host", "")
        origin = handler.headers.get("Origin")
        if not self._endpoint_allowed(host, 80):
            return False
        return origin is None or self._endpoint_allowed(origin, 443 if origin.startswith("https:") else 80)

    @staticmethod
    def _parse_limit(value: object, default: int) -> int:
        try:
            return int(value if value is not None else default)
        except (TypeError, ValueError) as exc:
            raise RequestBodyError("limit 必须是整数") from exc

    def _ws_send_json(self, handler: BaseHTTPRequestHandler, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._ws_send_frame(handler, body, 0x1)

    @staticmethod
    def _ws_send_frame(handler: BaseHTTPRequestHandler, payload: bytes, opcode: int) -> None:
        with handler.ws_send_lock:
            handler.wfile.write(ws_encode_frame(payload, opcode))
            handler.wfile.flush()

    def _ws_dispatch(self, message: str, handler: BaseHTTPRequestHandler | None = None) -> dict:
        """处理一条 WebSocket 文本消息，返回要发回的 JSON 对象。"""
        try:
            data = json.loads(message)
        except (json.JSONDecodeError, TypeError):
            return {"type": "error", "error": "消息不是合法 JSON"}
        if not isinstance(data, dict):
            return {"type": "error", "error": "消息必须是 JSON 对象"}
        kind = str(data.get("type") or "chat")
        session = data.get("conversation_id", "default")
        if kind in {"chat", "history"}:
            if not self._valid_conversation_id(session):
                return {"type": "error", "error": "无效的会话 ID"}
            if kind == "chat" and handler is not None:
                with self._ws_sessions_lock:
                    self._ws_sessions[handler] = session
        if kind == "ping":
            return {"type": "pong"}
        if kind == "status":
            code, payload = self.handle_status()
            if code != 200:
                return {"type": "error", "error": payload.get("error", "状态获取失败")}
            return {"type": "status", "data": payload}
        if kind == "memories":
            query = str(data.get("query") or "").strip()
            if not query:
                return {"type": "error", "error": "缺少 query"}
            try:
                limit = self._parse_limit(data.get("limit", 5), 5)
            except RequestBodyError as exc:
                return {"type": "error", "error": str(exc)}
            code, payload = self.handle_memories(query, limit)
            return {"type": "memories", "data": payload}
        if kind == "history":
            try:
                limit = self._parse_limit(data.get("limit", 20), 20)
            except RequestBodyError as exc:
                return {"type": "error", "error": str(exc)}
            code, payload = self.handle_history(limit, session)
            return {"type": "history", "data": payload}
        if kind == "presentation":
            code, payload = self.handle_presentation()
            return {"type": "presentation", "data": payload}
        if kind == "chat":
            code, payload = self.handle_chat(
                str(data.get("message", "")), session, client_message_id=data.get("client_message_id"),
            )
            if code != 200:
                return {"type": "error", "error": payload.get("error", "对话失败")}
            return {"type": "chat", **payload}
        return {"type": "error", "error": f"未知消息类型 {kind}"}

    def _serve_websocket(self, handler: BaseHTTPRequestHandler) -> None:
        """完成 RFC 6455 握手后进入帧循环（一个连接占一个线程）。"""
        parsed = urlparse(handler.path)
        if parsed.path != "/ws":
            handler._send(404, {"error": f"未知 WebSocket 路径 {parsed.path}"})
            return
        if not self._authorized(handler):
            handler._send(401, {"error": "未授权：缺少或错误的认证 token"})
            return
        if not self._request_allowed(handler):
            handler._send(403, {"error": "请求 Host 或 Origin 不受信任"})
            return
        client_key = handler.headers.get("Sec-WebSocket-Key", "")
        version = handler.headers.get("Sec-WebSocket-Version", "")
        if not client_key:
            handler._send(400, {"error": "缺少 Sec-WebSocket-Key"})
            return
        if version != "13":
            handler._send(426, {"error": "仅支持 Sec-WebSocket-Version: 13"})
            return

        handler.wfile.write(
            (
                "HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {ws_accept_key(client_key)}\r\n"
                "\r\n"
            ).encode("latin-1")
        )
        handler.wfile.flush()
        # 握手完成后连接交给本循环，禁止 http.server 再解析下一个请求
        handler.close_connection = True
        handler.ws_send_lock = threading.Lock()
        self._ws_send_json(handler, {"type": "ready", "service": "elysia-ws"})
        with self._ws_connections_lock:
            self._ws_connections.add(handler)
        if self.system.autonomy is not None:
            with self._ws_sessions_lock:
                self._ws_sessions[handler] = "default"
        # 连接/断开留痕：排查时能看到客户端何时在线、何时掉线
        print(f"[ws] 已连接 {handler.client_address[0]}:{handler.client_address[1]}",
              flush=True)

        try:
            self._ws_receive(handler)
        finally:
            with self._ws_connections_lock:
                self._ws_connections.discard(handler)
            with self._ws_sessions_lock:
                self._ws_sessions.pop(handler, None)
            print(f"[ws] 已断开 {handler.client_address[0]}:{handler.client_address[1]}",
                  flush=True)

    def _ws_receive(self, handler: BaseHTTPRequestHandler) -> None:
        buffer = b""
        fragmented = False
        while True:
            try:
                fin, opcode, payload = ws_read_frame(handler.rfile, require_mask=True)
            except (ConnectionError, OSError):
                break
            except ValueError as exc:
                self._ws_send_json(handler, {"type": "error", "error": str(exc)})
                self._ws_send_frame(handler, (1002).to_bytes(2, "big"), 0x8)
                break
            if opcode == 0x8:  # close
                try:
                    self._ws_send_frame(handler, payload, 0x8)
                except OSError:
                    pass
                break
            if opcode == 0x9:  # ping
                self._ws_send_frame(handler, payload, 0xA)
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode == 0x2:
                self._ws_send_frame(handler, (1003).to_bytes(2, "big"), 0x8)
                break
            if opcode in (0x0, 0x1, 0x2):
                if opcode == 0x0:
                    if not fragmented:
                        self._ws_send_json(handler, {"type": "error", "error": "意外的续帧"})
                        break
                    buffer += payload
                else:
                    if fragmented:
                        self._ws_send_json(
                            handler,
                            {"type": "error", "error": "分片消息尚未结束，不能开始新的数据帧"},
                        )
                        break
                    buffer = payload
                if len(buffer) > WS_MAX_MESSAGE_BYTES:
                    self._ws_send_json(
                        handler,
                        {"type": "error", "error": "WebSocket 消息超过大小上限"},
                    )
                    break
                if not fin:
                    fragmented = True
                    continue
                try:
                    message = buffer.decode("utf-8")
                except UnicodeDecodeError:
                    self._ws_send_frame(handler, (1007).to_bytes(2, "big"), 0x8)
                    break
                buffer = b""
                fragmented = False
                try:
                    response = self._ws_dispatch(message, handler)
                except Exception as exc:
                    # 异常正文可能含用户内容或凭证，只记录类型。
                    logging.getLogger(__name__).error("WebSocket 业务失败：%s", type(exc).__name__)
                    response = {"type": "error", "error": "本次请求处理失败，请稍后重试"}
                    try:
                        request = json.loads(message)
                        client_id = request.get("client_message_id") if isinstance(request, dict) else None
                        if self._valid_conversation_id(client_id):
                            response["client_message_id"] = client_id
                    except (ValueError, TypeError):
                        pass
                self._ws_send_json(handler, response)
                continue
            self._ws_send_json(handler, {"type": "error", "error": f"不支持的 opcode {opcode}"})
            break
    # ---- HTTP 骨架 ----------------------------------------------------

    def _make_handler(self) -> type:
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _cors_origin(self) -> str:
                origin = self.headers.get("Origin")
                if origin and outer._request_allowed(self):
                    return origin
                return ""

            def _read_json_body(self, max_bytes: int = HTTP_MAX_BODY_BYTES) -> dict:
                if self.headers.get_all("Transfer-Encoding"):
                    self.close_connection = True
                    raise RequestBodyError("不支持 Transfer-Encoding，请使用 Content-Length")
                lengths = self.headers.get_all("Content-Length", [])
                if len(lengths) > 1 or (lengths and not re.fullmatch(r"[0-9]{1,20}", lengths[0].strip())):
                    self.close_connection = True
                    raise RequestBodyError("Content-Length 必须是单个非负十进制整数")
                length = int(lengths[0]) if lengths else 0
                if length > max_bytes:
                    self.close_connection = True
                    raise RequestBodyTooLarge(f"请求体不能超过 {max_bytes} 字节")
                previous_timeout = self.connection.gettimeout()
                deadline = time.monotonic() + 10
                body = bytearray()
                try:
                    while len(body) < length:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise TimeoutError
                        self.connection.settimeout(remaining)
                        part = self.rfile.read1(min(65536, length - len(body)))
                        if not part:
                            self.close_connection = True
                            raise RequestBodyError("请求体不完整")
                        body.extend(part)
                except TimeoutError as exc:
                    self.close_connection = True
                    raise RequestBodyError("请求体读取超时") from exc
                finally:
                    self.connection.settimeout(previous_timeout)
                try:
                    data = json.loads(body.decode("utf-8") or "{}")
                except (UnicodeDecodeError, RecursionError) as exc:
                    raise RequestBodyError("请求体必须是有效的 UTF-8 JSON 对象") from exc
                if not isinstance(data, dict):
                    raise RequestBodyError("请求体必须是 JSON 对象")
                return data

            def _send(self, code: int, payload: dict, *, no_store: bool = False) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                if self.close_connection:
                    self.send_header("Connection", "close")
                if no_store:
                    self.send_header("Cache-Control", "no-store")
                origin = self._cors_origin()
                if origin:
                    self.send_header("Access-Control-Allow-Origin", origin)
                    self.send_header("Vary", "Origin")
                self.end_headers()
                self.wfile.write(body)
                self.wfile.flush()
                if self.close_connection:
                    try:
                        self.connection.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass

            def do_OPTIONS(self) -> None:  # noqa: N802（浏览器 CORS 预检，免鉴权）
                if not outer._request_allowed(self):
                    self._send(403, {"error": "请求 Host 或 Origin 不受信任"})
                    return
                self.send_response(204)
                origin = self._cors_origin()
                if origin:
                    self.send_header("Access-Control-Allow-Origin", origin)
                    self.send_header("Vary", "Origin")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header(
                    "Access-Control-Allow-Headers",
                    "Authorization, X-Auth-Token, Content-Type",
                )
                self.send_header("Access-Control-Max-Age", "86400")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def _dispatch(self, method: str) -> None:
                parsed = urlparse(self.path)
                route = (method, parsed.path)
                self_update_route = parsed.path == SELF_UPDATE_RUNS_PATH or parsed.path.startswith(
                    SELF_UPDATE_RUNS_PATH + "/"
                )
                if not outer._request_allowed(self):
                    self._send(403, {"error": "请求 Host 或 Origin 不受信任"})
                    return
                # 内部投递与人工审阅分别使用独立凭据，不能复用普通 API token。
                internal_ingest = route == ("POST", "/internal/qq-group/materials")
                memory_operation = GROUP_MEMORY_ROUTES.get(parsed.path) if method == "POST" else None
                public_safe = route in PUBLIC_SAFE_ROUTES
                review_route = parsed.path.startswith("/admin/qq-group/")
                if public_safe:
                    if not outer._public_safe_authorized(self):
                        self.close_connection = True
                        self._send(401, {"error": "公开默契管理需要回环请求和管理凭据"})
                        return
                elif review_route:
                    if not outer._review_authorized(self):
                        self.close_connection = True
                        self._send(401, {"error": "未授权：群审阅凭据无效"})
                        return
                elif internal_ingest or memory_operation:
                    authorized = (outer._ingest_authorized(self, memory_route=True)
                                  if memory_operation else outer._ingest_authorized(self))
                    if not authorized:
                        self.close_connection = True
                        self._send(401, {"error": "未授权：群材料投递凭据无效"})
                        return
                elif parsed.path != "/health" and not outer._authorized(
                    self, require_header=self_update_route,
                ):
                    self.close_connection = True
                    self._send(401, {"error": "未授权：缺少或错误的认证 token"})
                    return
                try:
                    review_material = re.fullmatch(
                        r"/admin/qq-group/materials/(qqm_[0-9a-f]{24})(?:/(decision|withdraw))?",
                        parsed.path,
                    )
                    review_policy = re.fullmatch(
                        r"/admin/qq-group/policies/([A-Za-z0-9_-]{8,128})(?:/(state|revoke))?",
                        parsed.path,
                    )
                    if route == ("GET", "/health"):
                        code, payload = outer.handle_health()
                    elif route == ("GET", "/status"):
                        code, payload = outer.handle_status()
                    elif route == ("GET", SELF_UPDATE_RUNS_PATH):
                        code, payload = outer.handle_self_update_runs()
                    elif self_update_route:
                        if method == "GET":
                            code, payload = outer.handle_self_update_runs(parsed.path[len(SELF_UPDATE_RUNS_PATH) + 1:])
                        else:
                            code, payload = 404, {"error": "未知路由"}
                    elif route == ("GET", "/runtime/autonomy") and outer.system.autonomy is not None:
                        code, payload = 200, outer.system.autonomy.status()
                    elif route == ("GET", "/runtime/autonomy/report") and outer.system.autonomy is not None:
                        hours = (parse_qs(parsed.query).get("hours") or ["24"])[0]
                        if hours not in {"24", "168"}:
                            code, payload = 400, {"error": "hours 必须为 24 或 168"}
                        else:
                            code, payload = 200, outer.system.autonomy.report(int(hours))
                    elif route in {("POST", "/runtime/autonomy/stop"), ("POST", "/runtime/autonomy/resume")} \
                            and outer.system.autonomy is not None:
                        if not ipaddress.ip_address(self.client_address[0]).is_loopback:
                            code, payload = 403, {"error": "调度控制只允许回环请求"}
                        elif not outer.api_token or not hmac.compare_digest(
                            outer._provided_token(self, allow_query=False), outer.api_token,
                        ):
                            code, payload = 401, {"error": "调度控制需要认证请求头"}
                        else:
                            self._read_json_body(1024)
                            if parsed.path.endswith("/stop"):
                                code, payload = 200, outer.system.autonomy.stop(outer._private_frontend_connected())
                            else:
                                code, payload = 200, outer.system.autonomy.resume()
                    elif route == ("GET", "/presentation"):
                        code, payload = outer.handle_presentation()
                    elif route == ("GET", "/api/sleep/status"):
                        code, payload = outer.handle_sleep_status()
                    elif route == ("GET", "/api/dreams"):
                        qs = parse_qs(parsed.query)
                        limit = outer._parse_limit((qs.get("limit") or ["10"])[0], 10)
                        code, payload = outer.handle_dreams(limit)
                    elif route == ("POST", "/api/sleep/consider"):
                        code, payload = outer.handle_sleep_consider(self._read_json_body(2048))
                    elif route == ("POST", "/api/sleep/wake"):
                        code, payload = outer.handle_sleep_wake(self._read_json_body(2048))
                    elif route == ("GET", "/memories"):
                        qs = parse_qs(parsed.query)
                        query = (qs.get("query") or [""])[0]
                        if not query:
                            code, payload = 400, {"error": "缺少 query 参数"}
                        else:
                            limit = outer._parse_limit((qs.get("limit") or ["5"])[0], 5)
                            include_meta = (qs.get("include_meta") or ["0"])[0] == "1"
                            if include_meta:
                                code, payload = outer.handle_memories(query, limit, include_meta=True)
                            else:
                                code, payload = outer.handle_memories(query, limit)
                    elif route == ("GET", "/history"):
                        qs = parse_qs(parsed.query, keep_blank_values=True)
                        limit = outer._parse_limit((qs.get("limit") or ["20"])[0], 20)
                        code, payload = outer.handle_history(
                            limit, (qs.get("conversation_id") or ["default"])[0],
                            (qs.get("client_message_id") or [None])[0])
                    elif route == ("GET", "/admin/qq-group/materials"):
                        qs = parse_qs(parsed.query, keep_blank_values=True)
                        status = (qs.get("status") or [None])[0]
                        limit = outer._parse_limit((qs.get("limit") or ["20"])[0], 20)
                        code, payload = outer.handle_group_review_list(status, limit)
                    elif review_material and method == "GET" and review_material.group(2) is None:
                        code, payload = outer.handle_group_review_detail(review_material.group(1))
                    elif review_material and method == "POST" and review_material.group(2) in {"decision", "withdraw"}:
                        data = self._read_json_body(16384)
                        if review_material.group(2) == "decision":
                            code, payload = outer.handle_group_review_decision(review_material.group(1), data)
                        else:
                            code, payload = outer.handle_group_review_withdraw(review_material.group(1), data)
                    elif route == ("GET", "/admin/qq-group/policies"):
                        code, payload = outer.handle_group_policy_list()
                    elif review_policy and method == "GET" and review_policy.group(2) is None:
                        code, payload = outer.handle_group_policy_detail(review_policy.group(1))
                    elif route == ("POST", "/admin/qq-group/policies"):
                        code, payload = outer.handle_group_policy_create(self._read_json_body(16384))
                    elif review_policy and method == "POST" and review_policy.group(2) is None:
                        code, payload = outer.handle_group_policy_configure(
                            review_policy.group(1), self._read_json_body(16384)
                        )
                    elif review_policy and method == "POST" and review_policy.group(2) in {"state", "revoke"}:
                        data = self._read_json_body(16384)
                        if review_policy.group(2) == "state":
                            code, payload = outer.handle_group_policy_state(review_policy.group(1), data)
                        else:
                            code, payload = outer.handle_group_policy_revoke(review_policy.group(1), data)
                    elif route == ("GET", "/admin/qq-group/audits"):
                        limit = outer._parse_limit((parse_qs(parsed.query).get("limit") or ["50"])[0], 50)
                        code, payload = outer.handle_group_review_audit(limit)
                    elif route == ("POST", "/chat"):
                        data = self._read_json_body()
                        if data.get("quoted_message") is not None and not ipaddress.ip_address(self.client_address[0]).is_loopback:
                            code, payload = 403, {"error": "quoted_message requires loopback"}
                        else:
                            code, payload = outer.handle_chat(
                                str(data.get("message", "")), data.get("conversation_id", "default"),
                                client_message_id=data.get("client_message_id"),
                                **({"quoted_message": data["quoted_message"]} if data.get("quoted_message") is not None else {}),
                            )
                    elif route == ("POST", "/internal/qq-private/trace"):
                        if not ipaddress.ip_address(self.client_address[0]).is_loopback:
                            code, payload = 403, {"error": "private bridge trace requires loopback"}
                        else:
                            code, payload = outer.handle_private_bridge_trace(self._read_json_body(2048))
                    elif route == ("POST", "/internal/qq-private/unsupported"):
                        if not ipaddress.ip_address(self.client_address[0]).is_loopback:
                            code, payload = 403, {"error": "private unsupported marker requires loopback"}
                        else:
                            code, payload = outer.handle_private_unsupported(self._read_json_body(2048))
                    elif route == ("POST", "/video/analyze"):
                        if not ipaddress.ip_address(self.client_address[0]).is_loopback:
                            self.close_connection = True
                            self._send(403, {"error": "本地视频路径仅允许本机客户端访问"})
                            return
                        data = self._read_json_body(16384)
                        code, payload = outer.handle_video_analyze(
                            str(data.get("path", "")),
                            str(data.get("question", "")),
                        )
                    elif route[1].startswith("/vision/"):
                        if not ipaddress.ip_address(self.client_address[0]).is_loopback:
                            self.close_connection = True
                            self._send(403, {"error": "摄像头视觉接口仅允许本机回环访问"}, no_store=True)
                            return
                        if route == ("GET", "/vision/devices"):
                            code, payload = outer.handle_vision_devices()
                        elif route == ("POST", "/vision/snapshot"):
                            data = self._read_json_body(2_097_152)
                            code, payload = outer.handle_vision_snapshot(data)
                        elif route == ("GET", "/vision/watch/status"):
                            code, payload = outer.handle_vision_watch_status()
                        elif route == ("POST", "/vision/watch/start"):
                            data = self._read_json_body(8192)
                            code, payload = outer.handle_vision_watch_start(data)
                        elif route == ("POST", "/vision/watch/stop"):
                            data = self._read_json_body(8192)
                            code, payload = outer.handle_vision_watch_stop(data)
                        elif route == ("GET", "/vision/watch/preview"):
                            code, payload = outer.handle_vision_watch_preview()
                        else:
                            code, payload = 404, {"error": f"未知路由 {method} {parsed.path}"}
                        self._send(code, payload, no_store=True)
                        return
                    elif memory_operation:
                        code, payload = outer.handle_group_memory(memory_operation, self._read_json_body(16384))
                    elif public_safe:
                        code, payload = outer.handle_public_safe(
                            method, parsed.path, self._read_json_body(8192) if method == "POST" else {},
                        )
                    elif internal_ingest:
                        data = self._read_json_body(16384)
                        code, payload = outer.handle_group_material_ingest(data)
                    elif route == ("POST", "/links/audit"):
                        data = self._read_json_body(8192)
                        code, payload = outer.handle_link_audit(data)
                    elif route == ("POST", "/shutdown"):
                        if not ipaddress.ip_address(self.client_address[0]).is_loopback:
                            self.close_connection = True
                            self._send(403, {"error": "shutdown 仅允许本机回环访问"})
                            return
                        data = self._read_json_body(16384)
                        token = data.get("token")
                        if (
                            outer.shutdown_token
                            and isinstance(token, str)
                            and hmac.compare_digest(token, outer.shutdown_token)
                        ):
                            code, payload = 200, {"ok": True, "note": "正在停止"}
                            self.close_connection = True
                            try:
                                self._send(code, payload)
                            finally:
                                threading.Thread(target=outer.close, name="elysia-http-shutdown").start()
                            return
                        else:
                            code, payload = 403, {"error": "shutdown 未启用或 token 错误"}
                    else:
                        code, payload = 404, {"error": f"未知路由 {method} {parsed.path}"}
                except (VideoProcessingError, CameraCaptureError, VisionError, json.JSONDecodeError, RequestBodyError, ValueError) as exc:
                    code, payload = (413 if isinstance(exc, RequestBodyTooLarge) else 400), {"error": str(exc)}
                except (VersionConflict, InvalidTransition) as exc:
                    code, payload = 409, {"error": str(exc)}
                except MaterialExpired as exc:
                    code, payload = 410, {"error": str(exc)}
                except AuditUnavailable as exc:
                    code, payload = 503, {"error": str(exc)}
                except PolicyError as exc:
                    code, payload = 403, {"error": str(exc)}
                except GroupMaterialError as exc:
                    code, payload = 400, {"error": str(exc)}
                except Exception as exc:  # 统一错误出口：给消息不给堆栈
                    code, payload = 500, {"error": f"{type(exc).__name__}: {exc}"}
                if self_update_route and code >= 500:
                    payload = {"error": "无法读取自更新运行"}
                self._send(code, payload, no_store=self_update_route)

            def do_GET(self) -> None:  # noqa: N802（http.server 命名约定）
                if (self.headers.get("Upgrade", "") or "").lower() == "websocket":
                    outer._serve_websocket(self)
                    return
                self._dispatch("GET")

            def do_POST(self) -> None:  # noqa: N802
                self._dispatch("POST")

            def log_message(self, fmt: str, *args) -> None:  # 精简访问日志
                # 访问日志中的 token 查询参数一律脱敏，避免明文泄露到日志文件
                line = f"[http] {self.address_string()} {fmt % args}"
                print(outer._redact_log_tokens(line))

        return Handler

    def start(self, blocking: bool = False) -> None:
        server_class = (
            _QuietThreadingHTTPServerV6 if ":" in self.host else _QuietThreadingHTTPServer
        )
        self._http = server_class((self.host, self.port), self._make_handler())
        self._http.trace_cleanup = self.system.conversation.prune_turn_traces
        if not blocking:
            # 非阻塞模式：必须在后台线程跑事件循环，否则连接只进内核
            # 队列而无人处理，客户端会全部超时。
            threading.Thread(
                target=self._http.serve_forever, daemon=True, name="elysia-http"
            ).start()
        display_host = f"[{self.host}]" if ":" in self.host else self.host
        print(f"[http] 爱莉希雅服务已启动 http://{display_host}:{self._http.server_port}")
        if self.api_token:
            print("[http] 接口鉴权已启用（DH_API_TOKEN）")
        elif self.host in ("127.0.0.1", "localhost", "::1"):
            print("[http] 接口鉴权未启用：仅限本机回环访问")
        else:
            print("[http] 接口鉴权未启用：正在监听局域网，请注意暴露风险")
        self.system.group_materials.start()
        if self.heartbeat is not None:
            self.heartbeat.start()
            jobs = ["通知投递"]
            if self.system.settings.heartbeat_decay_interval_seconds > 0:
                jobs.append("记忆衰减")
            if self.system.settings.heartbeat_research_interval_seconds > 0:
                jobs.append("自主研究")
            if self.system.settings.heartbeat_sleep_interval_seconds > 0:
                jobs.append("自主睡眠评估")
            if self.system.settings.heartbeat_dream_echo_interval_seconds > 0:
                jobs.append("梦境回声衰减")
            if (self.system.settings.proactive_enabled
                    and self.system.settings.proactive_interval_seconds > 0):
                jobs.append("主动交流")
            print(f"[heartbeat] 心跳已启动（每 {self.heartbeat.tick_seconds:g} 秒一拍）："
                  + "、".join(jobs))
        if blocking:
            try:
                self._http.serve_forever()
            finally:
                # BaseServer.shutdown() requires a serve loop running on another thread.
                self._close(serving=False)

    def stop(self) -> None:
        self.close()

    def serve_forever(self) -> None:
        if self._http is None:
            self.start(blocking=True)
        else:
            self._shutdown_complete.wait()

    def close(self) -> None:
        self._close(serving=True)

    def _close(self, *, serving: bool) -> None:
        current_ident = threading.get_ident()
        with self._shutdown_lock:
            if self._shutdown_started:
                owner_ident = getattr(self, "_shutdown_thread_ident", None)
                should_wait = owner_ident is not None and owner_ident != current_ident
            else:
                self._shutdown_started = True
                self._shutdown_thread_ident = current_ident
                should_wait = False
        if should_wait:
            self._shutdown_complete.wait()
            return
        if self._shutdown_thread_ident != current_ident:
            return

        deadline = time.monotonic() + HTTP_SHUTDOWN_TIMEOUT_SECONDS
        pending = []
        if self._http is not None:
            if serving:
                self._http.shutdown()
            with self._ws_connections_lock:
                handlers = set(self._ws_connections)
            with self._ws_sessions_lock:
                handlers.update(self._ws_sessions)
            for handler in handlers:
                handler.close_connection = True
                try:
                    handler.connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            self._http.shutdown_active_sockets()
            pending = self._http.server_close(
                timeout=max(0.0, deadline - time.monotonic())
            )

        heartbeat_pending = False
        if self.heartbeat is not None:
            try:
                self.heartbeat.stop(timeout=max(0.0, deadline - time.monotonic()))
            except TimeoutError:
                heartbeat_pending = True
                logging.getLogger(__name__).warning("心跳仍在运行，将在退出后关闭共享资源")

        if pending or heartbeat_pending:
            threading.Thread(
                target=self._finish_shutdown, args=(pending, heartbeat_pending),
                name="elysia-http-cleanup", daemon=False,
            ).start()
        else:
            self._finish_shutdown(pending, heartbeat_pending)

    def _finish_shutdown(self, pending: list[threading.Thread], heartbeat_pending: bool) -> None:
        try:
            if heartbeat_pending:
                while True:
                    try:
                        self.heartbeat.stop(timeout=10.0)
                        break
                    except TimeoutError:
                        continue
            for thread in pending:
                thread.join()
            if self._owns_system:
                self.system.shutdown()
            else:
                self.system.group_materials.stop()
        finally:
            self._shutdown_complete.set()


def main() -> None:
    # stdout 重定向到文件时默认块缓冲，启动横幅会滞留缓冲区导致日志为空；
    # 改为按行刷新（同时统一 UTF-8，避免 Windows 控制台 GBK 乱码）。
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
        sys.stderr.reconfigure(encoding="utf-8", line_buffering=True)
    host, port = http_listener_config()
    if host not in ("127.0.0.1", "localhost", "::1") and not os.environ.get("DH_API_TOKEN"):
        print("[http] 启动失败：监听非回环地址必须配置 DH_API_TOKEN")
        raise SystemExit(2)
    server = ElysiaHTTPServer(host=host, port=port)
    try:
        server.start(blocking=True)
    except KeyboardInterrupt:
        pass
    finally:
        server.close()
        print("[http] 服务已停止，主体安全关闭")


if __name__ == "__main__":
    main()
