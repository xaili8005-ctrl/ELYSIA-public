"""黑匣审计机制（说明书 15、40 节）。

- 追加式事件记录 + SHA256 哈希链 + HMAC 检查点；
- 记录最小必要信息，不保存模型私人思维原文；
- 黑匣默认不保存梦境原文（梦境由 dream_records 单独加密保存）；
- 读取黑匣需要主体审核，可提供脱敏审计摘要；
- 故障时使用独立安全日志记录异常，并暂停高敏感访问。
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from blackbox.event_chain import (
    GENESIS_HASH,
    compute_event_hash,
    checkpoint_signature,
    verify_signature,
)
from core.utils import canonical_json, hash_payload, json_dumps, json_loads, new_id, now_iso
from storage.database import Database
from storage.encryption import FieldCipher

RULES_VERSION = "blackbox-1.0"
CONTENT_HASH_PREFIX = "v2:"


@dataclass(slots=True)
class BlackboxEvent:
    seq: int
    event_id: str
    event_type: str
    actor: str
    summary: str
    decision: str | None
    risk: str
    rule_version: str
    evidence_refs: list[str]
    result: str | None
    event_hash: str
    created_at: str


class BlackboxManager:
    def __init__(
        self,
        db: Database,
        cipher: FieldCipher | None,
        subject_id: str = "elysia",
        fallback_log: Path | None = None,
        checkpoint_interval: int = 10,
        encryption_key: bytes | None = None,
    ) -> None:
        self.db = db
        self.cipher = cipher
        self.subject_id = subject_id
        self.fallback_log = fallback_log
        self.checkpoint_interval = max(1, checkpoint_interval)
        self._key = encryption_key or b"blackbox-local-key"
        self.healthy = True
        self._since_checkpoint = 0
        self.last_error: str | None = None

    # ---------- 写入 ----------
    def record(
        self,
        event_type: str,
        actor: str,
        summary: str,
        *,
        decision: str | None = None,
        risk: str | float = "low",
        rule_version: str = RULES_VERSION,
        evidence_refs: list[str] | None = None,
        result: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> str | None:
        if not self.healthy:
            # 黑匣故障时不再假装成功，交由独立安全日志记录。
            self._fallback(f"黑匣不可用，丢弃事件 {event_type}: {summary}")
            return None
        event_id = new_id("bb")
        created_at = now_iso()
        # SQLite 的 risk 列具有 TEXT affinity。哈希使用实际落盘类型。
        risk = str(risk)
        refs = evidence_refs or []
        payload_data = payload or {}
        encrypted = ""
        if self.cipher is not None:
            try:
                encrypted = self.cipher.encrypt(
                    json_dumps(
                        {
                            "summary": summary,
                            "decision": decision,
                            "evidence_refs": refs,
                            "result": result,
                            "payload": payload_data,
                        }
                    )
                )
            except Exception as exc:  # 加密失败按黑匣故障处理
                self._mark_failed(f"加密失败: {exc}")
                return None
        payload_hash = CONTENT_HASH_PREFIX + hash_payload({
            "summary": summary,
            "decision": decision,
            "risk": risk,
            "evidence_refs": refs,
            "result": result,
            "payload_encrypted": encrypted,
        })
        try:
            with self.db.transaction(immediate=True):
                last = self.db.query_one(
                    "SELECT seq, event_hash FROM blackbox_events ORDER BY seq DESC LIMIT 1"
                )
                prev_hash = last["event_hash"] if last else GENESIS_HASH
                event_hash = compute_event_hash(
                    prev_hash, event_id, event_type, actor, payload_hash, created_at,
                    rule_version,
                )
                self.db.execute(
                    """
                    INSERT INTO blackbox_events
                    (event_id, event_type, actor, summary, decision, risk, rule_version,
                     evidence_refs, result, payload_encrypted, payload_hash, prev_hash,
                     event_hash, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        event_id, event_type, actor, summary, decision, risk,
                        rule_version, json_dumps(refs), result, encrypted,
                        payload_hash, prev_hash, event_hash, created_at,
                    ),
                )
                self._since_checkpoint += 1
                if self._since_checkpoint >= self.checkpoint_interval:
                    self.create_checkpoint()
            return event_id
        except Exception as exc:
            self._mark_failed(f"写入失败: {exc}")
            return None

    def _mark_failed(self, message: str) -> None:
        self.healthy = False
        self.last_error = message
        self._fallback(message)

    def _fallback(self, message: str) -> None:
        if not self.fallback_log:
            return
        try:
            self.fallback_log.parent.mkdir(parents=True, exist_ok=True)
            with self.fallback_log.open("a", encoding="utf-8") as handle:
                handle.write(f"{now_iso()} {message}\n")
        except OSError:
            pass

    # ---------- 检查点 ----------
    def create_checkpoint(self) -> str | None:
        last = self.db.query_one(
            "SELECT seq, event_hash FROM blackbox_events ORDER BY seq DESC LIMIT 1"
        )
        if not last:
            return None
        checkpoint_id = new_id("cp")
        signature = checkpoint_signature(self._key, last["seq"], last["event_hash"])
        self.db.execute(
            """
            INSERT INTO blackbox_checkpoints
            (checkpoint_id, seq, chain_hash, signature, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (checkpoint_id, last["seq"], last["event_hash"], signature, now_iso()),
        )
        self._since_checkpoint = 0
        return checkpoint_id

    # ---------- 校验 ----------
    def verify_integrity(self) -> dict[str, Any]:
        with self.db.transaction():
            events = self.db.query(
                "SELECT * FROM blackbox_events ORDER BY seq ASC"
            )
            checkpoints = self.db.query(
                "SELECT * FROM blackbox_checkpoints ORDER BY seq ASC"
            )
        problems: list[str] = []
        unverified_legacy_payloads: list[int] = []
        prev = GENESIS_HASH
        hashes: dict[int, str] = {}
        for row in events:
            try:
                fields = {
                    "summary": row["summary"],
                    "decision": row["decision"],
                    "risk": row["risk"],
                    "evidence_refs": json_loads(row["evidence_refs"]),
                    "result": row["result"],
                }
                if not isinstance(fields["evidence_refs"], list):
                    raise ValueError("无效的证据引用")
                encrypted = row["payload_encrypted"] or ""
                stored_hash = row["payload_hash"]
                if stored_hash.startswith(CONTENT_HASH_PREFIX):
                    content = {**fields, "payload_encrypted": encrypted}
                    matches = self._matches_content_hash(content, stored_hash, CONTENT_HASH_PREFIX)
                elif encrypted and self.cipher:
                    # 旧格式的哈希包含解密后的原始载荷。
                    details = json_loads(self.cipher.decrypt(encrypted))
                    content = {**fields, "payload": details["payload"]}
                    matches = self._matches_content_hash(content, stored_hash)
                else:
                    # 旧格式未落盘的明文载荷无法从现有字段恢复。
                    unverified_legacy_payloads.append(row["seq"])
                    matches = True
                if not matches:
                    problems.append(f"事件 {row['seq']} 的内容哈希不匹配")
            except (ValueError, TypeError, KeyError, AttributeError):
                problems.append(f"事件 {row['seq']} 的载荷无法验证")
            expected = compute_event_hash(
                prev,
                row["event_id"],
                row["event_type"],
                row["actor"],
                row["payload_hash"],
                row["created_at"],
                row["rule_version"],
            )
            if row["prev_hash"] != prev:
                problems.append(f"事件 {row['seq']} 的 prev_hash 不匹配")
            if expected != row["event_hash"]:
                problems.append(f"事件 {row['seq']} 的 event_hash 不匹配")
            prev = row["event_hash"]
            hashes[row["seq"]] = row["event_hash"]

        for checkpoint in checkpoints:
            if not verify_signature(
                self._key,
                checkpoint["seq"],
                checkpoint["chain_hash"],
                checkpoint["signature"],
            ):
                problems.append(f"检查点 {checkpoint['seq']} 签名无效")
            actual = hashes.get(checkpoint["seq"])
            if actual is None:
                problems.append(f"检查点 {checkpoint['seq']} 引用的事件缺失")
            elif actual != checkpoint["chain_hash"]:
                problems.append(f"检查点 {checkpoint['seq']} 链尾不一致")
        return {
            "ok": not problems,
            "content_verified": not problems and not unverified_legacy_payloads,
            "events": len(events),
            "checkpoints": len(checkpoints),
            "problems": problems,
            "unverified_legacy_payloads": unverified_legacy_payloads,
            "chain_hash": prev,
        }

    @staticmethod
    def _matches_content_hash(content: dict[str, Any], stored_hash: str, prefix: str = "") -> bool:
        if prefix + hash_payload(content) == stored_hash:
            return True
        # 早期写入先以数字做哈希，SQLite 再把 risk 存成文本。仅接受
        # 能无损还原文本的数字，仍需与记录的原始哈希匹配。
        risk = content["risk"]
        if not isinstance(risk, str):
            return False
        for numeric_type in (int, float):
            try:
                original = numeric_type(risk)
            except ValueError:
                continue
            if str(original) == risk and prefix + hash_payload({**content, "risk": original}) == stored_hash:
                return True
        return False

    # ---------- 读取 ----------
    def read_audit(
        self,
        *,
        approved_by: str,
        purpose: str,
        limit: int = 50,
        include_payload: bool = False,
    ) -> list[dict[str, Any]]:
        """读取黑匣同样受 MSM 保护，必须由主体批准。"""
        if approved_by != self.subject_id:
            raise PermissionError("黑匣读取需要爱莉希雅审核批准")
        self.record(
            "blackbox_read",
            actor=approved_by,
            summary=f"读取黑匣审计摘要：{purpose}",
            risk="medium",
            payload={"purpose": purpose, "limit": limit},
        )
        rows = self.db.query(
            "SELECT * FROM blackbox_events ORDER BY seq DESC LIMIT ?", (limit,)
        )
        results: list[dict[str, Any]] = []
        for row in rows:
            item = {
                "seq": row["seq"],
                "event_id": row["event_id"],
                "event_type": row["event_type"],
                "actor": row["actor"],
                "summary": row["summary"],
                "decision": row["decision"],
                "risk": row["risk"],
                "rule_version": row["rule_version"],
                "evidence_refs": json_loads(row["evidence_refs"], []),
                "result": row["result"],
                "created_at": row["created_at"],
                "hash": row["event_hash"],
            }
            if include_payload and self.cipher and row["payload_encrypted"]:
                try:
                    item["payload"] = json_loads(
                        self.cipher.decrypt(row["payload_encrypted"]), {}
                    )
                except Exception:
                    item["payload"] = {"error": "解密失败"}
            results.append(item)
        return results

    def redacted_summary(self, approved_by: str, purpose: str = "用户审计摘要") -> dict:
        """向用户提供脱敏摘要，不暴露私人思维或敏感载荷。"""
        if approved_by != self.subject_id:
            raise PermissionError("脱敏摘要同样需要主体审核")
        rows = self.db.query(
            "SELECT event_type, risk, decision, created_at FROM blackbox_events "
            "ORDER BY seq DESC LIMIT 100"
        )
        counts: dict[str, int] = {}
        for row in rows:
            counts[row["event_type"]] = counts.get(row["event_type"], 0) + 1
        return {
            "total_recent": len(rows),
            "by_type": counts,
            "note": "已脱敏：不包含私人思维原文、梦境原文或敏感载荷。",
        }


class BlackboxReader:
    """对外的黑匣读取入口，强制要求主体批准。"""

    def __init__(self, manager: BlackboxManager) -> None:
        self.manager = manager

    def read(self, approved_by: str, purpose: str, include_payload: bool = False):
        return self.manager.read_audit(
            approved_by=approved_by,
            purpose=purpose,
            include_payload=include_payload,
        )


def canonical_event(event: BlackboxEvent) -> str:
    return canonical_json(event.__dict__)
