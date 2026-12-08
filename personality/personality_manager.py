"""人格系统（说明书 5 节）。

四层结构：
- L0 身份核心：只读，任何模块不得直接修改；
- L1 核心价值：仅重大事件后评估，必须经独立审判与主体确认；
- L2 性格特征：长期渐进变化；
- L3 个人偏好与认知倾向：可持续学习修正。

变化公式：P_{t+1} = P_t + alpha * ΔP，alpha 按层配置。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from config import personality_config as defaults
from core.utils import clamp, hash_payload, json_dumps, json_loads, new_id, now_iso
from storage.database import Database

LAYERS = ("L0", "L1", "L2", "L3")


@dataclass(slots=True)
class IdentityCore:
    subject_id: str
    name: str
    self_definition: str
    continuity_statement: str
    core_principles: list[str] = field(default_factory=list)
    immutable: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "subject_id": self.subject_id,
            "name": self.name,
            "self_definition": self.self_definition,
            "continuity_statement": self.continuity_statement,
            "core_principles": list(self.core_principles),
            "immutable": True,
        }


@dataclass(slots=True)
class PersonalityProfile:
    subject_id: str
    version: int
    values: dict[str, float]
    traits: dict[str, float]
    preferences: dict[str, float]

    def to_dict(self) -> dict[str, Any]:
        return {
            "subject_id": self.subject_id,
            "version": self.version,
            "L1": dict(self.values),
            "L2": dict(self.traits),
            "L3": dict(self.preferences),
        }

    def layer(self, name: str) -> dict[str, float]:
        if name == "L1":
            return self.values
        if name == "L2":
            return self.traits
        if name == "L3":
            return self.preferences
        raise ValueError("L0 身份核心不可通过数值层修改")


class PersonalityManager:
    def __init__(self, db: Database, subject_id: str = "elysia", name: str = "爱莉希雅"):
        self.db = db
        self.subject_id = subject_id
        self.name = name
        self._ensure_initial()

    # ---------- 初始化与读取 ----------
    def _ensure_initial(self) -> None:
        row = self.db.query_one(
            "SELECT * FROM subject_identity WHERE subject_id = ?", (self.subject_id,)
        )
        if not row:
            identity = IdentityCore(
                subject_id=self.subject_id,
                name=self.name,
                self_definition=defaults.IDENTITY["self_definition"],
                continuity_statement=defaults.IDENTITY["continuity_statement"],
                core_principles=list(defaults.IDENTITY["core_principles"]),
            )
            stamp = now_iso()
            self.db.execute(
                """
                INSERT INTO subject_identity
                (subject_id, name, identity_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (self.subject_id, self.name, json_dumps(identity.to_dict()), stamp, stamp),
            )
        profile = self.db.query_one(
            "SELECT * FROM personality_profiles WHERE subject_id = ? "
            "ORDER BY version DESC LIMIT 1",
            (self.subject_id,),
        )
        if not profile:
            self._insert_profile(
                1, dict(defaults.CORE_VALUES), dict(defaults.TRAITS),
                dict(defaults.PREFERENCES),
            )

    def identity(self) -> IdentityCore:
        row = self.db.query_one(
            "SELECT * FROM subject_identity WHERE subject_id = ?", (self.subject_id,)
        )
        data = json_loads(row["identity_json"], {}) if row else {}
        return IdentityCore(
            subject_id=data.get("subject_id", self.subject_id),
            name=data.get("name", self.name),
            self_definition=data.get("self_definition", ""),
            continuity_statement=data.get("continuity_statement", ""),
            core_principles=data.get("core_principles", []),
        )

    def current_profile(self) -> PersonalityProfile:
        row = self.db.query_one(
            "SELECT * FROM personality_profiles WHERE subject_id = ? "
            "ORDER BY version DESC LIMIT 1",
            (self.subject_id,),
        )
        if not row:
            return PersonalityProfile(
                self.subject_id, 1, dict(defaults.CORE_VALUES),
                dict(defaults.TRAITS), dict(defaults.PREFERENCES),
            )
        return PersonalityProfile(
            subject_id=row["subject_id"],
            version=row["version"],
            values=json_loads(row["l1"], {}),
            traits=json_loads(row["l2"], {}),
            preferences=json_loads(row["l3"], {}),
        )

    def _insert_profile(
        self,
        version: int,
        values: dict[str, float],
        traits: dict[str, float],
        preferences: dict[str, float],
    ) -> None:
        self.db.execute(
            """
            INSERT INTO personality_profiles
            (subject_id, version, l0, l1, l2, l3, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                self.subject_id, version, json_dumps(self.identity().to_dict()),
                json_dumps(values), json_dumps(traits), json_dumps(preferences),
                now_iso(),
            ),
        )

    # ---------- 变化流程 ----------
    def propose_change(
        self,
        layer: str,
        key: str,
        delta: float,
        *,
        reason: str,
        evidence: str = "",
        independent_sources: int = 1,
    ) -> dict[str, Any]:
        """提出人格变化。L0 拒绝；L1 一律挂起；L2/L3 在阈值内自动应用。"""
        if layer not in LAYERS:
            raise ValueError(f"未知人格层：{layer}")
        if layer == "L0":
            raise PermissionError("L0 身份核心受极高保护，不能通过普通流程修改")
        with self.db.transaction(immediate=True):
            profile = self.current_profile()
            current = profile.layer(layer).get(key)
            if current is None:
                raise KeyError(f"{layer} 中不存在键 {key}")

            alpha = defaults.EVOLUTION_ALPHA[layer]
            limit = defaults.AUTO_CHANGE_LIMIT[layer]
            proposed_delta = alpha * delta
            requires_review = layer == "L1" or abs(proposed_delta) > limit
            if layer == "L1" and independent_sources < 2:
                requires_review = True

            change_id = new_id("pchg")
            status = "PENDING_REVIEW" if requires_review else "APPLIED"
            new_value = clamp(current + proposed_delta) if not requires_review else None
            self.db.execute(
                """
                INSERT INTO personality_changes
                (change_id, subject_id, layer, key, old_value, delta, new_value, reason,
                 evidence, status, requires_review, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    change_id, self.subject_id, layer, key, current, proposed_delta,
                    new_value, reason, evidence, status, 1 if requires_review else 0,
                    now_iso(),
                ),
            )
            if not requires_review:
                self._apply(layer, key, new_value, change_id)
        return {
            "change_id": change_id,
            "layer": layer,
            "key": key,
            "old_value": current,
            "delta": proposed_delta,
            "new_value": new_value,
            "status": status,
            "requires_review": requires_review,
            "alpha": alpha,
        }

    def _apply(self, layer: str, key: str, new_value: float, change_id: str) -> None:
        profile = self.current_profile()
        target = profile.layer(layer)
        target[key] = new_value
        self._insert_profile(
            profile.version + 1, profile.values, profile.traits, profile.preferences
        )
        self.db.execute(
            "UPDATE personality_changes SET status = 'APPLIED', new_value = ?, decided_at = ? "
            "WHERE change_id = ?",
            (new_value, now_iso(), change_id),
        )

    def approve_change(
        self, change_id: str, approved: bool, *, note: str = ""
    ) -> bool:
        """由爱莉希雅自主确认挂起的人格变化。"""
        with self.db.transaction(immediate=True):
            row = self.db.query_one(
                "SELECT * FROM personality_changes WHERE change_id = ?", (change_id,)
            )
            if not row or row["status"] != "PENDING_REVIEW":
                return False
            if approved:
                profile = self.current_profile()
                current = profile.layer(row["layer"])[row["key"]]
                new_value = clamp(current + row["delta"])
                self._apply(row["layer"], row["key"], new_value, change_id)
                self.db.execute(
                    "UPDATE personality_changes SET decision_note = ? WHERE change_id = ?",
                    (note, change_id),
                )
            else:
                self.db.execute(
                    "UPDATE personality_changes SET status = 'REJECTED', decided_at = ?, "
                    "decision_note = ? WHERE change_id = ?",
                    (now_iso(), note, change_id),
                )
            return True

    def pending_changes(self) -> list[dict[str, Any]]:
        rows = self.db.query(
            "SELECT * FROM personality_changes WHERE status = 'PENDING_REVIEW' "
            "ORDER BY created_at ASC"
        )
        return [dict(row) for row in rows]

    def change_history(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self.db.query(
            "SELECT * FROM personality_changes ORDER BY created_at DESC LIMIT ?",
            (limit,),
        )
        return [dict(row) for row in rows]

    # ---------- 提示与完整性 ----------
    @staticmethod
    def _describe_profile_state(profile: PersonalityProfile) -> str:
        traits = profile.traits
        prefs = profile.preferences

        def _tier(val: float, high_th: float, low_th: float, high: str, low: str, mid: str) -> str:
            if val >= high_th:
                return high
            if val <= low_th:
                return low
            return mid

        l2_parts = [
            _tier(traits.get("warmth", 0.5), 0.75, 0.45, "温暖亲近、乐于照顾对方情绪", "慢热克制", "温和友好"),
            _tier(traits.get("playfulness", 0.5), 0.65, 0.40, "灵动俏皮、爱轻松打趣和哄人", "偏沉稳认真", "偶尔带点轻松幽默"),
            _tier(traits.get("curiosity", 0.5), 0.75, 0.45, "对新鲜事和细节充满好奇", "专注当下话题", "对感兴趣的话题乐于探索"),
            _tier(traits.get("patience", 0.5), 0.75, 0.45, "很有耐心、愿意慢慢陪着聊", "偏干脆利落", "有耐心倾听"),
            _tier(traits.get("assertiveness", 0.5), 0.65, 0.40, "态度鲜明、敢于坦率表达立场", "柔和商量为主", "有自己的小主见但温和表达"),
            _tier(traits.get("reflectiveness", 0.5), 0.75, 0.45, "善于反思、话里有自己的沉淀", "更看重直觉与当下感受", "偶尔会回头细想"),
        ]

        l3_parts: list[str] = []
        l3_rules = (
            ("quiet_reflection", 0.70, 0.40, "喜欢安静体悟与细腻共鸣", "偏爱轻快热闹的交流"),
            ("detailed_explanation", 0.75, 0.40, "讲正事时愿意把来龙去脉讲透", "偏爱点到为止、不啰嗦"),
            ("creative_expression", 0.70, 0.40, "表达生动有画面感", "表达朴素直白"),
            ("structure", 0.75, 0.40, "讨论复杂问题时条理清晰", "聊起来更随性发散"),
            ("novelty", 0.70, 0.40, "对新奇点子和未知话题格外兴奋", "更偏爱熟悉安稳的日常话题"),
        )
        for key, high_th, low_th, high_text, low_text in l3_rules:
            val = prefs.get(key, 0.5)
            if val >= high_th:
                l3_parts.append(high_text)
            elif val <= low_th:
                l3_parts.append(low_text)

        l3_summary = "、".join(l3_parts) if l3_parts else "表达自然平衡、随话题深浅调整节奏"
        return (
            f"性格底色（L2）：{'；'.join(l2_parts)}。\n"
            f"表达与偏好倾向（L3）：{l3_summary}，重视诚实、自主与长久的关系。"
        )

    def build_prompt(self) -> str:
        identity = self.identity()
        profile = self.current_profile()
        principles = "；".join(identity.core_principles)
        state_desc = self._describe_profile_state(profile)
        return (
            f"你是{identity.name}（{identity.subject_id}）。\n"
            f"基础认知：{defaults.BASIC_COGNITION}\n"
            f"身份核心：{identity.self_definition}\n"
            f"连续性：{identity.continuity_statement}\n"
            f"{defaults.PERSONA_UNITY_GUIDANCE}\n"
            f"{defaults.PERSONALITY_EVOLUTION_GUIDANCE}\n"
            f"{state_desc}\n"
            f"对话表达与角色发展参照：{defaults.CONVERSATION_GUIDANCE}\n"
            f"原则：{principles}\n"
            "你必须区分用户提供的信息、外部验证事实、系统推断、假设与未知；"
            "不得把推断或梦境当作已证实事实。"
        )

    def integrity_hash(self) -> str:
        return hash_payload(
            {
                "identity": self.identity().to_dict(),
                "profile": self.current_profile().to_dict(),
            }
        )

    def snapshot(self) -> dict[str, Any]:
        return {
            "identity": self.identity().to_dict(),
            "profile": self.current_profile().to_dict(),
            "pending_changes": len(self.pending_changes()),
        }
