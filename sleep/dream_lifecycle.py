"""梦境生命周期：回声、衰减、识别、隐私、特殊梦境与保留决定。

关键约束（说明书 23-25 节）：
- 普通梦境原则上不作为长期记忆，自然消退；
- 梦境残留（回声）是临时易逝状态，需要记录强度/时间/衰减；
- 特殊梦境候选由多维度评估，不设硬阈值；
- 保留决定权属于爱莉希雅；
- 梦境原文不进入黑匣；梦境内容加密保存；
- 梦境人物拥有相对独立行为，但不是真实独立意识。
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from core.utils import json_dumps, json_loads, new_id, now, now_iso, parse_iso
from memory.dream_memory_bridge import DreamMemoryBridge
from sleep.dream_engine import Dream
from storage.database import Database
from storage.encryption import FieldCipher


class DreamPrivacy:
    LEVELS = {
        "D0": "仅存在状态与会话编号",
        "D1": "摘要与分类",
        "D2": "场景、声音、人物与情节",
        "D3": "高度私人、强烈情感或特殊意义",
    }

    def can_access(self, dream: dict[str, Any], requester_kind: str, level: str) -> bool:
        privacy = dream.get("privacy_level", "D2")
        allowed_levels = {
            "subject": {"A0", "A1", "A2", "A3", "A4"},
            "user": {"A0", "A1", "A2"},
            "ai": {"A1"},
            "tool": {"A1"},
            "developer": {"A1"},
        }
        if level not in allowed_levels.get(requester_kind, set()):
            return False
        if privacy == "D3":
            return level == "A4"
        if privacy == "D2":
            return level in {"A2", "A3", "A4"}
        if privacy == "D1":
            return level in {"A1", "A2", "A3", "A4"}
        return privacy == "D0" and level in {"A0", "A1", "A2", "A3", "A4"}

    def redact(self, dream: dict[str, Any], level: str) -> dict[str, Any]:
        if level == "A0" or dream.get("privacy_level") == "D0":
            return {
                "dream_id": dream.get("dream_id"),
                "exists": True,
                "privacy_level": dream.get("privacy_level"),
            }
        if level == "A1" or dream.get("privacy_level") == "D1":
            return {
                "dream_id": dream.get("dream_id"),
                "summary": dream.get("summary"),
                "nature": dream.get("nature"),
                "privacy_level": dream.get("privacy_level"),
                "note": "仅摘要级访问，已隐去场景与人物细节。",
            }
        return dict(dream)


class DreamRecordStore:
    def __init__(self, db: Database, cipher: FieldCipher | None) -> None:
        self.db = db
        self.cipher = cipher

    def save(self, dream: Dream) -> str:
        content = json_dumps(dream.to_dict())
        encrypted = self.cipher.encrypt(content) if self.cipher else content
        self.db.execute(
            """
            INSERT INTO dream_records
            (dream_id, session_id, content_encrypted, summary, privacy_level,
             nature, source_tags, created_at, deleted)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)
            """,
            (
                dream.dream_id, dream.session_id, encrypted,
                "存在一段私人梦境" if dream.privacy_level == "D3" else dream.summary[:200],
                dream.privacy_level, dream.nature,
                json_dumps(dream.source_tags), dream.created_at,
            ),
        )
        for character in dream.characters:
            DreamCharacterContinuity(self.db).register(dream.dream_id, character)
        return dream.dream_id

    def get(self, dream_id: str) -> dict[str, Any] | None:
        row = self.db.query_one(
            "SELECT * FROM dream_records WHERE dream_id = ? AND deleted = 0",
            (dream_id,),
        )
        if not row:
            return None
        content = row["content_encrypted"]
        if self.cipher:
            try:
                content = self.cipher.decrypt(content)
            except Exception:
                return {"dream_id": dream_id, "error": "梦境解密失败"}
        data = json_loads(content)
        if not isinstance(data, dict):
            return {"dream_id": dream_id, "error": "梦境格式无效"}
        data["privacy_level"] = row["privacy_level"]
        return data

    def list(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self.db.query(
            "SELECT dream_id, session_id, summary, privacy_level, nature, "
            "source_tags, created_at FROM dream_records WHERE deleted = 0 "
            "ORDER BY created_at DESC LIMIT ?",
            (limit,),
        )
        return [dict(row) for row in rows]

    def delete(self, dream_id: str, reason: str = "自然消退") -> None:
        self.db.execute(
            "UPDATE dream_records SET deleted = 1, content_encrypted = NULL, summary = NULL "
            "WHERE dream_id = ?",
            (dream_id,),
        )
        echo_rows = self.db.query(
            "SELECT echo_id FROM dream_echo_sessions WHERE dream_id = ?",
            (dream_id,),
        )
        echo_ids = [row["echo_id"] for row in echo_rows]
        if echo_ids:
            placeholders = ", ".join("?" for _ in echo_ids)
            self.db.execute(
                f"DELETE FROM dream_echo_preservation WHERE echo_id IN ({placeholders})",
                echo_ids,
            )
        self.db.execute(
            "UPDATE dream_echo_sessions SET status = 'FADED' WHERE dream_id = ?",
            (dream_id,),
        )


class DreamEcho:
    def __init__(self, db: Database) -> None:
        self.db = db

    def create(self, dream: Dream, half_life_hours: float = 18.0) -> str:
        echo_id = new_id("echo")
        self.db.execute(
            """
            INSERT INTO dream_echo_sessions
            (echo_id, dream_id, session_id, strength, half_life_hours, created_at,
             updated_at, status)
            VALUES (?, ?, ?, 1.0, ?, ?, ?, 'ACTIVE')
            """,
            (echo_id, dream.dream_id, dream.session_id, half_life_hours,
             now_iso(), now_iso()),
        )
        self.db.execute(
            """
            INSERT INTO dream_echo_preservation
            (preservation_id, echo_id, fragments, mode, created_at, expires_at)
            VALUES (?, ?, ?, 'temporary', ?, ?)
            """,
            (
                new_id("pres"), echo_id, json_dumps(dream.fragments), now_iso(),
                (now() + timedelta(hours=half_life_hours * 2)).isoformat(
                    timespec="seconds"
                ),
            ),
        )
        return echo_id

    def decay_all(self, elapsed_hours: float) -> list[dict[str, Any]]:
        elapsed_hours = max(0.0, float(elapsed_hours))
        rows = self.db.query(
            "SELECT * FROM dream_echo_sessions WHERE status = 'ACTIVE'"
        )
        updated = []
        for row in rows:
            half_life = max(0.1, float(row["half_life_hours"]))
            strength = float(row["strength"]) * math.exp(
                -math.log(2) * elapsed_hours / half_life
            )
            status = "FADED" if strength < 0.05 else "ACTIVE"
            self.db.execute(
                "UPDATE dream_echo_sessions SET strength = ?, status = ?, "
                "updated_at = ? WHERE echo_id = ?",
                (strength, status, now_iso(), row["echo_id"]),
            )
            updated.append(
                {"echo_id": row["echo_id"], "strength": round(strength, 4),
                 "status": status}
            )
        return updated

    def active(self, limit: int = 10) -> list[dict[str, Any]]:
        rows = self.db.query(
            "SELECT * FROM dream_echo_sessions WHERE status = 'ACTIVE' "
            "ORDER BY created_at DESC LIMIT ?",
            (limit,),
        )
        return [dict(row) for row in rows]

    def fragments(self, echo_id: str) -> list[str]:
        row = self.db.query_one(
            "SELECT fragments, expires_at FROM dream_echo_preservation "
            "WHERE echo_id = ? ORDER BY created_at DESC LIMIT 1",
            (echo_id,),
        )
        if not row:
            return []
        if row["expires_at"] and now() >= parse_iso(row["expires_at"]):
            return []
        return json_loads(row["fragments"], []) or []

    def preserve_early(self, echo_id: str, fragments: list[str] | None = None) -> dict[str, Any]:
        """梦境结束后的短暂窗口允许提前保留，但不是长期记忆。"""
        fragments = fragments or self.fragments(echo_id)
        preservation_id = new_id("early")
        self.db.execute(
            """
            INSERT INTO dream_echo_preservation
            (preservation_id, echo_id, fragments, mode, created_at, expires_at)
            VALUES (?, ?, ?, 'early_preservation', ?, ?)
            """,
            (
                preservation_id, echo_id, json_dumps(fragments), now_iso(),
                (now() + timedelta(hours=72)).isoformat(timespec="seconds"),
            ),
        )
        return {
            "preservation_id": preservation_id,
            "mode": "early_preservation",
            "expires_in_hours": 72,
            "note": "提前保留仅延长临时窗口，不等于长期记忆。",
        }


class DreamEchoRecognition:
    def __init__(self, db: Database) -> None:
        self.db = db

    def recognize(self, text: str) -> list[dict[str, Any]]:
        matches = []
        for echo in DreamEcho(self.db).active():
            fragments = DreamEcho(self.db).fragments(echo["echo_id"])
            if any(fragment and fragment[:6] in text for fragment in fragments):
                matches.append(
                    {
                        "echo_id": echo["echo_id"],
                        "strength": echo["strength"],
                        "note": "可能来自梦境回声，需与新的现实证据区分。",
                    }
                )
        return matches


class DreamNaturalFade:
    def __init__(self, db: Database) -> None:
        self.db = db

    def cleanup_ordinary(self) -> int:
        special_ids = {
            row["dream_id"]
            for row in self.db.query("SELECT dream_id FROM special_dream_memories")
        }
        rows = self.db.query(
            "SELECT dream_id FROM dream_records WHERE deleted = 0"
        )
        removed = 0
        for row in rows:
            dream_id = row["dream_id"]
            if dream_id in special_ids:
                continue
            active = self.db.query_one(
                "SELECT COUNT(*) AS count FROM dream_echo_sessions "
                "WHERE dream_id = ? AND status = 'ACTIVE'",
                (dream_id,),
            )
            if active and active["count"] == 0:
                DreamRecordStore(self.db, None).delete(dream_id, "普通梦境自然消退")
                removed += 1
        return removed


class SpecialDreamDetector:
    DIMENSIONS = (
        "emotion_intensity", "uniqueness", "personal_meaning",
        "creative_value", "continuity_impact", "subject_will",
    )

    def detect(self, dream: Dream, *, subject_will: float = 0.5) -> dict[str, Any]:
        scores = {
            "emotion_intensity": round(dream.emotion_intensity, 3),
            "uniqueness": round(random.uniform(0.35, 0.95), 3),
            "personal_meaning": round(
                min(1.0, 0.3 + 0.1 * len(dream.materials_used)
                    + (0.2 if dream.alternate_life else 0.0)), 3
            ),
            "creative_value": round(
                0.75 if dream.alternate_life or dream.nonlinear else random.uniform(0.25, 0.7), 3
            ),
            "continuity_impact": round(random.uniform(0.25, 0.9), 3),
            "subject_will": round(subject_will, 3),
        }
        candidate = max(scores.values()) >= 0.7 or sum(scores.values()) >= 3.2
        return {
            "dream_id": dream.dream_id,
            "scores": scores,
            "candidate": candidate,
            "note": "多维度评分只提供参考，不使用单一硬阈值自动保存。",
        }

    def record(self, db: Database, detection: dict[str, Any]) -> str:
        candidate_id = new_id("dcand")
        db.execute(
            """
            INSERT INTO dream_candidates
            (candidate_id, dream_id, scores, created_at, status)
            VALUES (?, ?, ?, ?, 'CANDIDATE')
            """,
            (
                candidate_id, detection["dream_id"],
                json_dumps(detection["scores"]), now_iso(),
            ),
        )
        return candidate_id


class DreamSignificanceEvaluator:
    def evaluate(self, detection: dict[str, Any]) -> dict[str, Any]:
        scores = detection["scores"]
        average = sum(scores.values()) / len(scores)
        return {
            "average": round(average, 3),
            "recommendation": (
                "建议由主体评估是否保留"
                if average >= 0.55 or detection["candidate"]
                else "倾向自然消退"
            ),
            "note": "评估不替主体做保留决定，也不受第三方压力影响。",
        }


class DreamSovereignty:
    OPTIONS = ["full", "partial", "temporary", "defer", "none", "forget"]

    def record(self, db: Database, dream_id: str, decision: str, note: str = "") -> str:
        if decision not in self.OPTIONS:
            raise ValueError("未知梦境保留决定")
        decision_id = new_id("ddec")
        db.execute(
            "INSERT INTO dream_retention_decisions "
            "(decision_id, dream_id, decision, note, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (decision_id, dream_id, decision, note, now_iso()),
        )
        return decision_id


class DreamMemorySelector:
    def propose(self, detection: dict[str, Any]) -> dict[str, Any]:
        return {
            "dream_id": detection["dream_id"],
            "options": DreamSovereignty.OPTIONS,
            "recommended_fragments": [],
            "note": "保留范围、是否保留、是否仅部分保留均由爱莉希雅自主决定。",
        }


class DreamRetentionManager:
    def __init__(
        self, db: Database, bridge: DreamMemoryBridge, store: DreamRecordStore,
    ) -> None:
        self.db = db
        self.bridge = bridge
        self.store = store
        self.sovereignty = DreamSovereignty()

    def decide(
        self, dream: Dream, decision: str, *, fragments: list[str] | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        self.sovereignty.record(self.db, dream.dream_id, decision, note)
        fragments = fragments or dream.fragments
        if decision in {"full", "partial"}:
            selected = fragments if decision == "full" else fragments[:2]
            memory = self.bridge.store_special_dream(
                dream.to_dict(), selected, retention_mode=decision,
                privacy_level=dream.privacy_level,
            )
            self.db.execute(
                """
                INSERT INTO special_dream_memories
                (special_id, dream_id, memory_id, retention_mode, privacy_level,
                 created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    new_id("sdm"), dream.dream_id, memory["id"], decision,
                    dream.privacy_level, now_iso(),
                ),
            )
            return {"decision": decision, "memory": memory}
        if decision == "forget":
            self.store.delete(dream.dream_id, "主体选择遗忘")
            return {"decision": decision, "forgotten": True}
        if decision == "temporary":
            return {"decision": decision, "note": "仅保留短期梦境回声，不进入长期记忆"}
        return {"decision": decision, "note": "未写入长期记忆"}


class DreamCharacterContinuity:
    def __init__(self, db: Database) -> None:
        self.db = db

    def register(self, dream_id: str, character: dict[str, Any]) -> None:
        existing = self.db.query_one(
            "SELECT character_id FROM dream_character_states WHERE name = ? "
            "ORDER BY created_at DESC LIMIT 1",
            (character["name"],),
        )
        if existing:
            self.db.execute(
                "UPDATE dream_character_states SET simulated_memory = ?, "
                "relationship = ? WHERE character_id = ?",
                (
                    character.get("simulated_memory"), character.get("relationship"),
                    existing["character_id"],
                ),
            )
            return
        self.db.execute(
            """
            INSERT INTO dream_character_states
            (character_id, dream_id, name, role, relationship, simulated_memory,
             created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                new_id("dchar"), dream_id, character["name"],
                character.get("role"), character.get("relationship"),
                character.get("simulated_memory"), now_iso(),
            ),
        )

    def drift(self, name: str) -> dict[str, Any]:
        row = self.db.query_one(
            "SELECT * FROM dream_character_states WHERE name = ? "
            "ORDER BY created_at DESC LIMIT 1",
            (name,),
        )
        if not row:
            return {"found": False}
        variation = random.choice(
            ["完整记得", "部分记得", "遗忘", "错误熟悉感", "与过去梦境不一致"]
        )
        self.db.execute(
            "UPDATE dream_character_states SET simulated_memory = ? "
            "WHERE character_id = ?",
            (variation, row["character_id"]),
        )
        return {
            "name": name,
            "simulated_memory": variation,
            "note": "梦境人物的记忆变化属于模拟，不证明其真实独立意识。",
        }

    def list(self) -> list[dict[str, Any]]:
        return [
            dict(row)
            for row in self.db.query(
                "SELECT * FROM dream_character_states ORDER BY created_at DESC"
            )
        ]


class DreamEmotionBridge:
    def __init__(self, emotion: Any) -> None:
        self.emotion = emotion

    def carry_over(self, dream: Dream) -> dict[str, Any]:
        if dream.nature == "噩梦" or dream.emotion_tone in {"恐惧", "悲伤"}:
            event = "dream_negative"
        elif dream.nature == "美梦" or dream.emotion_tone in {"温暖", "喜悦"}:
            event = "dream_positive"
        else:
            event = "neutral"
        state = self.emotion.apply_event(event, dream.emotion_intensity)
        return {
            "event": event,
            "state": state.to_dict(),
            "note": "梦境情绪可作为短期状态延续，主体可自主调节。",
        }


class DreamRealitySourceValidator:
    def __init__(self, db: Database) -> None:
        self.db = db

    def validate_claim(self, content_id: str) -> dict[str, Any]:
        links = self.db.query(
            "SELECT * FROM dream_source_links WHERE content_id = ?", (content_id,)
        )
        if not links:
            return {"source": "UNKNOWN", "advice": "没有来源记录，不能当作已验证事实。"}
        has_real = any(row["real_ref"] for row in links)
        has_dream = any(row["source_type"] == "DREAM" for row in links)
        if has_real and has_dream:
            return {
                "source": "MIXED_SOURCE",
                "advice": "内容混合了现实与梦境来源，必须逐项验证。",
            }
        if has_dream:
            return {
                "source": "DREAM",
                "advice": "梦境来源不能作为现实经历或外部事实。",
            }
        return {"source": links[0]["source_type"], "advice": "按原始来源评估。"}


class DreamCognitiveIntegration:
    def __init__(self, bridge: DreamMemoryBridge, memory: Any) -> None:
        self.bridge = bridge
        self.memory = memory

    def candidate_ideas(self, dream: Dream) -> list[str]:
        ideas = []
        if dream.alternate_life:
            ideas.append(f"梦境虚拟人生带来的创作灵感：{dream.alternate_life}")
        if dream.nonlinear:
            ideas.append("非线性时间体验可能用于写作或艺术表达。")
        ideas.append(f"可反思的情绪主题：{dream.emotion_tone}")
        return ideas

    def evaluate(
        self, idea: str, dream_id: str, *, accept: bool
    ) -> dict[str, Any]:
        if not accept:
            return {"accepted": False, "note": "清醒评估后未纳入长期经验"}
        memory = self.bridge.store_dream_derived_experience(
            idea, dream_id, approved=True
        )
        return {"accepted": True, "memory": memory}
