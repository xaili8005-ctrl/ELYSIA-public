"""行为执行与交互系统（说明书 11、39 节）。

把主体决定转化为实际动作，执行前必须经过权限检查与 Guardian 边界检查。
默认工具为本地安全工具；外部/付费/破坏性操作需要明确授权。
"""
from __future__ import annotations

import inspect
from dataclasses import dataclass, field
from datetime import datetime, time as dtime
from typing import Any, Callable

from blackbox.blackbox_manager import BlackboxManager
from core.utils import new_id, now_iso, parse_iso
from guardian.guardian import GuardianInterface
from permissions.permission_manager import PermissionManager


@dataclass
class Tool:
    name: str
    description: str
    handler: Callable[..., Any]
    risk: str = "low"
    external: bool = False
    requires_payment: bool = False
    destructive: bool = False
    placeholder: bool = False


class PermissionChecker:
    def __init__(
        self, permissions: PermissionManager, guardian: GuardianInterface
    ) -> None:
        self.permissions = permissions
        self.guardian = guardian

    def check(
        self,
        *,
        action_type: str,
        scope: str,
        token_id: str | None = None,
        external: bool = False,
        payment: bool = False,
        destructive: bool = False,
        has_user_authorization: bool = False,
    ) -> tuple[bool, str, str]:
        allowed, reason, risk = self.guardian.check_action(
            action_type,
            external=external,
            payment=payment,
            destructive=destructive,
            has_authorization=has_user_authorization,
        )
        if not allowed:
            return False, reason, risk
        if token_id:
            ok, token_reason, _ = self.permissions.validate(
                token_id, scope, consume=True
            )
            if not ok:
                return False, token_reason, risk
        return True, "允许", risk


class ToolManager:
    def __init__(self, blackbox: BlackboxManager | None = None) -> None:
        self.tools: dict[str, Tool] = {}
        self.blackbox = blackbox
        self.register(
            Tool(
                "knowledge_lookup",
                "本地知识检索（模拟）",
                self._knowledge_lookup,
                placeholder=True,
            )
        )
        self.register(
            Tool(
                "note_write",
                "写入本地笔记（内部）",
                self._note_write,
                placeholder=True,
            )
        )
        self.register(
            Tool(
                "send_external_message",
                "发送外部消息（需要授权）",
                self._external_placeholder,
                risk="high",
                external=True,
                placeholder=True,
            )
        )

    def register(self, tool: Tool) -> None:
        self.tools[tool.name] = tool

    @staticmethod
    def _failure_reason(result: Any) -> str | None:
        """识别工具明确失败契约，避免把失败结果包装成 ok=True。"""
        if result is False:
            return "工具返回失败"
        if not isinstance(result, dict):
            return None
        if result.get("ok") is False or result.get("success") is False:
            return str(result.get("error") or "工具明确返回失败")
        for key in ("sent", "written", "delivered", "completed"):
            if result.get(key) is False:
                return f"工具未完成 {key} 动作"
        status = str(result.get("status") or "").strip().lower()
        if status in {"failed", "failure", "error", "blocked", "denied", "cancelled", "canceled"}:
            return str(result.get("error") or f"工具状态为 {status}")
        if result.get("error"):
            return str(result["error"])
        return None

    def _knowledge_lookup(self, query: str) -> dict[str, Any]:
        return {
            "query": query,
            "result": f"本地知识库中没有关于「{query}」的已验证外部资料。",
            "source_type": "SYSTEM_INFERENCE",
        }

    def _note_write(self, content: str) -> dict[str, Any]:
        return {"written": True, "preview": content[:80]}

    def _external_placeholder(self, content: str) -> dict[str, Any]:
        return {
            "sent": False,
            "note": "外部发送为占位实现，需要配置真实渠道与授权。",
        }

    @staticmethod
    def _accepts_idempotency_key(handler: Callable[..., Any]) -> bool:
        try:
            parameters = inspect.signature(handler).parameters.values()
        except (TypeError, ValueError):
            return False
        return any(
            parameter.name == "idempotency_key"
            or parameter.kind == inspect.Parameter.VAR_KEYWORD
            for parameter in parameters
        )

    def call(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        checker: PermissionChecker,
        token_id: str | None = None,
        has_user_authorization: bool = False,
        idempotency_key: str | None = None,
        authorization_check: Callable[[Tool, dict[str, Any]], bool] | None = None,
    ) -> dict[str, Any]:
        tool = self.tools.get(name)
        if not tool:
            return {"ok": False, "error": f"未知工具：{name}"}
        if authorization_check is not None and not authorization_check(tool, arguments):
            if self.blackbox:
                self.blackbox.record(
                    "action_blocked", actor="action_system",
                    summary=f"工具 {name} 超出当前授权或授权已失效", risk="high",
                )
            return {"ok": False, "error": "资源授权已失效或不覆盖当前操作"}
        allowed, reason, risk = checker.check(
            action_type=name,
            scope=f"tool:{name}",
            token_id=token_id,
            external=tool.external,
            payment=tool.requires_payment,
            destructive=tool.destructive,
            has_user_authorization=has_user_authorization,
        )
        if not allowed:
            if self.blackbox:
                self.blackbox.record(
                    "action_blocked", actor="action_system",
                    summary=f"工具 {name} 被拒绝", risk=risk, result=reason,
                )
            return {"ok": False, "error": reason}
        try:
            call_arguments = dict(arguments)
            if idempotency_key and self._accepts_idempotency_key(tool.handler):
                call_arguments["idempotency_key"] = idempotency_key
            result = tool.handler(**call_arguments)
            failure_reason = self._failure_reason(result)
            if self.blackbox:
                self.blackbox.record(
                    "tool_called", actor="action_system",
                    summary=f"调用工具 {name}", risk=tool.risk,
                    result=str(result)[:160],
                    payload={"idempotency_key": idempotency_key},
                )
            if tool.placeholder:
                return {
                    "ok": False,
                    "placeholder": True,
                    "error": "占位工具不产生真实效果",
                    "result": result,
                }
            if failure_reason is not None:
                return {"ok": False, "error": failure_reason, "result": result}
            return {"ok": True, "result": result}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}


class TaskExecutor:
    def __init__(self, tools: ToolManager, checker: PermissionChecker) -> None:
        self.tools = tools
        self.checker = checker

    def execute_step(
        self, step: dict[str, Any], *, token_id: str | None = None,
        has_user_authorization: bool = False,
        idempotency_key: str | None = None,
        authorization_check: Callable[[Tool, dict[str, Any]], bool] | None = None,
    ) -> dict[str, Any]:
        tool_name = step.get("tool", "note_write")
        arguments = step.get("arguments", {})
        outcome = self.tools.call(
            tool_name, arguments, checker=self.checker, token_id=token_id,
            has_user_authorization=has_user_authorization,
            idempotency_key=idempotency_key, authorization_check=authorization_check,
        )
        return {
            "step": step.get("title", tool_name),
            "idempotency_key": idempotency_key,
            **outcome,
        }


# 手册 8.2 主动交流原因分类
PROACTIVE_KINDS = ("daily", "task_reminder", "learning_share",
                   "emotion", "progress", "will")


def _parse_window(window: str) -> tuple[dtime, dtime] | None:
    """解析允许时间段 "09:00-22:00"；非法视为不限制。"""
    try:
        start_s, end_s = (window or "").split("-")
        start = dtime(int(start_s.split(":")[0]), int(start_s.split(":")[1]))
        end = dtime(int(end_s.split(":")[0]), int(end_s.split(":")[1]))
        return start, end
    except (ValueError, IndexError):
        return None


def _naive(dt: datetime) -> datetime:
    """parse_iso 会保留时区信息，与 datetime.now() 相减前需归一化。"""
    if dt.tzinfo is not None:
        return dt.astimezone().replace(tzinfo=None)
    return dt


@dataclass
class ProactiveAction:
    """主动交流提议（手册 8.1-8.5）：原因分类 + 权限闸 + 行为审计。

    权限策略限制的是外部行为的执行（时间段/每日上限/最短间隔/类型），
    不改写主体人格意愿本身；被抑制的提议也会登记审计行。
    """

    enabled: bool = False
    last_message: str | None = None
    # 权限闸与审计（由 SystemCoordinator 装配后注入；未注入时仅受 enabled 控制）
    db: Any = None
    subject_id: str = "elysia"
    daily_max: int = 5
    min_interval_seconds: int = 3600
    window: str = "09:00-22:00"
    allowed_kinds: tuple[str, ...] = PROACTIVE_KINDS
    # 语气层：(kind, 意图原文) -> 她自己的话；返回空表示此刻选择沉默。
    # 只在权限闸通过之后才调用（不为注定被抑制的提议白花一次模型调用），
    # 且只作用于 propose 的自动组稿，propose_message 的固定内容不经过它。
    voice: Callable[[str, str], str | None] | None = None

    # ---- 审计（手册 8.5） ----
    def _audit(
        self, kind: str, message: str, status: str, decision: str,
        stamp: str, *, action_id: str | None = None,
    ) -> None:
        if self.db is None:
            return
        self.db.execute(
            """
            INSERT INTO proactive_actions
            (action_id, subject_id, kind, message, status, decision,
             created_at, executed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                action_id or new_id("act"), self.subject_id, kind, message, status,
                decision, stamp, stamp if status == "EXECUTED" else None,
            ),
        )

    # ---- 权限闸（手册 8.3） ----
    def _within_window(self, now_dt: datetime) -> bool:
        parsed = _parse_window(self.window)
        if parsed is None:
            return True
        start, end = parsed
        current = now_dt.time()
        if start <= end:
            return start <= current <= end
        return current >= start or current <= end  # 跨午夜时间段

    def _gate_check(self, kind: str, now_dt: datetime) -> tuple[bool, str]:
        if kind not in self.allowed_kinds:
            return False, f"类型 {kind} 未在允许清单中"
        if not self._within_window(now_dt):
            return False, f"当前时间不在允许时间段 {self.window} 内"
        if self.db is not None:
            today = now_dt.date().isoformat()
            # PENDING 是生成期间的占位，必须与 EXECUTED 一起占额度并参与间隔判断。
            row = self.db.query_one(
                "SELECT COUNT(*) AS n FROM proactive_actions WHERE subject_id = ? "
                "AND status IN ('EXECUTED', 'PENDING') "
                "AND COALESCE(executed_at, created_at) LIKE ?",
                (self.subject_id, f"{today}%"),
            )
            if row and int(row["n"]) >= self.daily_max:
                return False, f"已达每日主动交流上限 {self.daily_max}"
            last = self.db.query_one(
                "SELECT MAX(CASE WHEN status = 'EXECUTED' THEN executed_at "
                "ELSE created_at END) AS last_at FROM proactive_actions "
                "WHERE subject_id = ? AND status IN ('EXECUTED', 'PENDING')",
                (self.subject_id,),
            )
            if last and last["last_at"]:
                try:
                    # 自家时间戳直接 fromisoformat：naive 进 naive 出，
                    # 不经 parse_iso 的时区推断（会按 UTC 转本地造成偏移）
                    last_dt = datetime.fromisoformat(last["last_at"])
                except ValueError:
                    last_dt = parse_iso(last["last_at"])
                elapsed = (_naive(now_dt) - _naive(last_dt)).total_seconds()
                if elapsed < self.min_interval_seconds:
                    return False, (
                        f"距上次主动交流仅 {int(elapsed)} 秒，"
                        f"未达最短间隔 {self.min_interval_seconds} 秒"
                    )
        return True, "通过全部权限闸"

    # ---- 原因分类与提议（手册 8.1/8.2） ----
    def _compose(
        self, emotion: dict[str, Any], goals: list[dict[str, Any]]
    ) -> tuple[str, str]:
        if goals:
            return "task_reminder", f"我想继续推进之前的目标：{goals[0].get('title')}。"
        if emotion.get("dimensions", {}).get("stress", 0) > 0.6:
            return "emotion", "我注意到自己有些紧绷，想先整理一下再做决定。"
        return "daily", "我在安静地运行，也在留意是否有值得继续思考的事情。"

    def propose(
        self, emotion: dict[str, Any], goals: list[dict[str, Any]],
        *, now_dt: datetime | None = None, voice: Callable[[str, str], str | None] | None = None,
    ) -> str | None:
        if not self.enabled:
            return None
        kind, message = self._compose(emotion, goals)
        return self._propose(kind, message, now_dt=now_dt, voice=self.voice if voice is None else voice)

    def propose_message(
        self, kind: str, message: str, *, now_dt: datetime | None = None,
    ) -> str | None:
        """提议一条指定内容的主动交流：与 propose 共用同一套权限闸与审计。"""
        return self._propose(kind, message, now_dt=now_dt, voice=None)

    def _reserve(
        self, kind: str, message: str, stamp: str, now_dt: datetime,
        *, has_voice: bool,
    ) -> tuple[str, bool, str]:
        """原子复查权限闸并占位；生成期间的 PENDING 也消耗额度。"""
        action_id = new_id("act")
        if self.db is None:
            return action_id, *self._gate_check(kind, now_dt)
        with self.db.transaction(immediate=True):
            allowed, decision = self._gate_check(kind, now_dt)
            status = "SUPPRESSED"
            if allowed:
                status = "PENDING" if has_voice else "EXECUTED"
            self._audit(
                kind, message, status, decision, stamp, action_id=action_id,
            )
        return action_id, allowed, decision

    def _finish_reservation(
        self, action_id: str, message: str, status: str,
        decision: str, stamp: str,
    ) -> None:
        if self.db is None:
            return
        with self.db.transaction(immediate=True):
            updated = self.db.execute(
                "UPDATE proactive_actions SET message = ?, status = ?, decision = ?, "
                "executed_at = ? WHERE action_id = ? AND status = 'PENDING'",
                (
                    message, status, decision,
                    stamp if status == "EXECUTED" else None, action_id,
                ),
            )
            if updated.rowcount != 1:
                raise RuntimeError("主动交流占位已失效，拒绝重复写入审计")

    def _propose(
        self, kind: str, message: str, *, now_dt: datetime | None,
        voice: Callable[[str, str], str | None] | None,
    ) -> str | None:
        if not self.enabled:
            return None
        now_dt = now_dt or datetime.now()
        # 审计与闸门共用同一时间轴（注入 now_dt 时两者一致）
        stamp = (
            now_dt.isoformat(timespec="seconds")
            if now_dt.tzinfo is None else now_iso()
        )
        action_id, allowed, decision = self._reserve(
            kind, message, stamp, now_dt, has_voice=voice is not None,
        )
        if not allowed:
            self.last_message = None
            return None
        if voice is None:
            self.last_message = message
            return message

        original_message = message
        try:
            spoken = voice(kind, message)
        except Exception:
            # 生成失败必须释放 PENDING 占位，不能白耗每日名额或阻塞后续提议。
            spoken = None
            decision = "措辞生成失败，已释放交流额度"
        else:
            if not spoken:
                decision = "她此刻选择沉默"
        if not spoken:
            self._finish_reservation(
                action_id, original_message, "SUPPRESSED", decision, stamp,
            )
            self.last_message = None
            return None

        message = spoken
        try:
            self._finish_reservation(
                action_id, message, "EXECUTED", decision, stamp,
            )
        except Exception:
            # 最终审计写入失败时尽力释放占位，避免永久卡住额度闸。
            try:
                self._finish_reservation(
                    action_id, original_message, "SUPPRESSED",
                    "交流审计写入失败，已释放额度", stamp,
                )
            except Exception:
                pass
            raise
        self.last_message = message
        return message

    def recent_actions(self, limit: int = 20) -> list[dict[str, Any]]:
        """行为审计查询：最近的主动交流决定（含被抑制的）。"""
        if self.db is None:
            return []
        rows = self.db.query(
            "SELECT * FROM proactive_actions WHERE subject_id = ? "
            "ORDER BY created_at DESC LIMIT ?",
            (self.subject_id, limit),
        )
        return [dict(row) for row in rows]


@dataclass
class SocialManager:
    relationships: dict[str, dict[str, Any]] = field(default_factory=dict)

    def update_relationship(self, person: str, *, trust: float, note: str = "") -> None:
        record = self.relationships.setdefault(
            person, {"person": person, "trust": 0.5, "notes": []}
        )
        record["trust"] = max(0.0, min(1.0, trust))
        if note:
            record["notes"].append(note)

    def list(self) -> list[dict[str, Any]]:
        return list(self.relationships.values())


class ActionManager:
    def __init__(
        self, permissions: PermissionManager, guardian: GuardianInterface,
        blackbox: BlackboxManager,
    ) -> None:
        self.checker = PermissionChecker(permissions, guardian)
        self.tools = ToolManager(blackbox)
        self.executor = TaskExecutor(self.tools, self.checker)
        self.proactive = ProactiveAction()
        self.social = SocialManager()

    def execute_plan(
        self, steps: list[dict[str, Any]], *, token_id: str | None = None,
        has_user_authorization: bool = False,
        on_step: Callable[[dict[str, Any], dict[str, Any]], None] | None = None,
        authorization_check: Callable[[Tool, dict[str, Any]], bool] | None = None,
    ) -> list[dict[str, Any]]:
        results = []
        for step in steps:
            outcome = self.executor.execute_step(
                step, token_id=token_id,
                has_user_authorization=has_user_authorization,
                idempotency_key=step.get("idempotency_key"),
                authorization_check=authorization_check,
            )
            if on_step:
                on_step(step, outcome)
            results.append(outcome)
        return results
