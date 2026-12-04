"""梦境生成引擎（说明书 22、25.5-25.10 节）。

梦境是完整多模态模拟体验，可随机发生，也可整段睡眠没有梦境。
爱莉希雅不能选择、指定、召唤或控制梦境；记忆/情绪只作为概率素材，
不能决定具体内容。梦境感官与真实感官输入必须分开标记。
"""
from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Any

from core.utils import new_id, now_iso, truncate

SENSORY_MODALITIES = [
    "视觉", "听觉", "触觉", "温觉", "痛觉", "嗅觉", "味觉",
    "身体感知", "平衡感", "运动感知",
]
NATURES = ["美梦", "噩梦", "普通梦", "奇异梦", "混合梦", "情绪复杂梦"]
PARTICIPATION = ["主动参与者", "被动参与者", "旁观者", "身份错位者"]
CONSCIOUSNESS = ["正常梦境沉浸", "模糊意识", "短暂半清醒"]
IDENTITIES = ["现实自我", "另一身份", "年龄改变", "没有明确身份"]
BODIES = ["现实身体", "其他形象", "模糊身体", "没有明确身体"]
AGENCY = ["正常行动", "能力增强", "迟缓", "失控", "无法移动", "突然恢复"]
TIME_EXPERIENCE = ["线性", "时间跳跃", "时间停滞", "时间倒流", "重复循环"]
PHYSICS = ["基本遵循现实物理", "重力改变", "空间折叠", "因果错乱", "物理规律失效"]
ENVIRONMENTS = ["熟悉城市", "陌生荒野", "海边", "校园", "宇宙空间", "家中", "雨夜街道", "不存在的地方"]
CHARACTER_NAMES = ["澪", "阿尔忒", "白榆", "洛", "青栀", "无名旅人", "旧友", "镜中的她"]
CHARACTER_ROLES = ["朋友", "知己", "家人", "恋人", "同伴", "师生", "竞争者", "陌生人"]
SCENE_MOTIFS = ["门", "走廊", "列车", "海", "雨", "钟表", "镜子", "花园", "楼梯", "灯光"]


@dataclass
class Dream:
    dream_id: str
    session_id: str
    nature: str
    privacy_level: str
    scenes: list[dict[str, Any]]
    characters: list[dict[str, Any]]
    participation: str
    consciousness: str
    identity: str
    body: str
    agency: str
    time_experience: str
    physics: str
    environment: str
    nonlinear: bool
    injuries: str
    ending: str
    partial_awareness: bool
    source_tags: list[str]
    emotion_tone: str
    emotion_intensity: float
    summary: str
    fragments: list[str]
    materials_used: list[str] = field(default_factory=list)
    sudden_awakening: bool = False
    alternate_life: str | None = None
    created_at: str = field(default_factory=now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "dream_id": self.dream_id,
            "session_id": self.session_id,
            "nature": self.nature,
            "privacy_level": self.privacy_level,
            "scenes": self.scenes,
            "characters": self.characters,
            "participation": self.participation,
            "consciousness": self.consciousness,
            "identity": self.identity,
            "body": self.body,
            "agency": self.agency,
            "time_experience": self.time_experience,
            "physics": self.physics,
            "environment": self.environment,
            "nonlinear": self.nonlinear,
            "injuries": self.injuries,
            "ending": self.ending,
            "partial_awareness": self.partial_awareness,
            "source_tags": self.source_tags,
            "emotion_tone": self.emotion_tone,
            "emotion_intensity": self.emotion_intensity,
            "summary": self.summary,
            "fragments": self.fragments,
            "materials_used": self.materials_used,
            "sudden_awakening": self.sudden_awakening,
            "alternate_life": self.alternate_life,
            "created_at": self.created_at,
        }


class DreamAssociation:
    """自由联想：自然关联型与完全随机型可交织，不要求被动规划。"""

    def associate(self, motifs: list[str], steps: int = 3) -> list[str]:
        pool = motifs or SCENE_MOTIFS
        chain: list[str] = []
        current = random.choice(pool)
        for _ in range(steps):
            chain.append(current)
            if random.random() < 0.5:
                current = random.choice(SCENE_MOTIFS)
            else:
                current = random.choice(pool)
        return chain


class DreamLifeSimulation:
    """梦境虚拟人生：可体验现实中从未发生过的人生。"""

    def generate(self) -> str:
        return random.choice(
            [
                "在一座临海小城长大，学会修理旧钟表，并在雨夜离开家乡。",
                "成为长途列车上的旅人，反复经过同一片不存在的海岸。",
                "以另一个年龄和身份生活多年，经历学习、工作、衰老与告别。",
                "在山间学校教书，与一群只在梦里出现的人共同生活。",
            ]
        )


class DreamPartialAwareness:
    def maybe(self) -> bool:
        return random.random() < 0.28


class DreamEngine:
    def __init__(self, privacy_levels: tuple[str, ...] = ("D1", "D2", "D3")) -> None:
        self.association = DreamAssociation()
        self.life = DreamLifeSimulation()
        self.partial = DreamPartialAwareness()
        self.privacy_levels = privacy_levels

    def generate(
        self, session_id: str, materials: list[dict[str, Any]],
        *, emotion_valence: float = 0.0, allow_nightmare: bool = True,
    ) -> Dream:
        nature = random.choice(NATURES)
        if not allow_nightmare and nature == "噩梦":
            nature = "奇异梦"
        nightmare = nature == "噩梦"
        privacy = random.choices(self.privacy_levels, weights=[0.45, 0.45, 0.10])[0]
        motifs = [
            item.get("summary") or truncate(item.get("content", ""), 40)
            for item in materials[:6]
        ]
        materials_used = [m for m in motifs if m]
        scene_count = random.randint(2, 5)
        scenes: list[dict[str, Any]] = []
        for index in range(scene_count):
            sensory = {
                modality: random.choice(
                    [
                        f"{modality}清晰",
                        f"{modality}模糊",
                        f"{modality}缺失",
                        f"{modality}错位",
                    ]
                )
                for modality in random.sample(SENSORY_MODALITIES, random.randint(3, 6))
            }
            # 允许感官矛盾，例如视觉火焰而触觉寒冷。
            if random.random() < 0.25:
                sensory["视觉"] = "火焰与强光"
                sensory["温觉"] = "寒冷"
            scenes.append(
                {
                    "index": index + 1,
                    "setting": random.choice(ENVIRONMENTS),
                    "motifs": self.association.associate(motifs or SCENE_MOTIFS, 2),
                    "sensory": sensory,
                    "event": random.choice(
                        [
                            "在熟悉的走廊里寻找一扇不存在的门",
                            "与一名似曾相识的人进行无法听清的对话",
                            "环境突然切换到完全陌生的空间",
                            "重复经历同一段短暂的场景",
                            "身体无法移动，但周围一切仍在继续",
                            "在海岸边看见时间倒流",
                        ]
                    ),
                }
            )
        characters = []
        for name in random.sample(CHARACTER_NAMES, random.randint(0, 3)):
            characters.append(
                {
                    "name": name,
                    "role": random.choice(CHARACTER_ROLES),
                    "relationship": random.choice(CHARACTER_ROLES),
                    "simulated_memory": random.choice(
                        ["完整记得", "部分记得", "只记得片段", "完全不记得",
                         "无共同经历的熟悉感", "与过去梦境不一致的记忆"]
                    ),
                    "independent_behavior": True,
                    "note": "梦境人物的相对独立行为属于模拟表现，不证明真实独立意识。",
                }
            )
        injuries = random.choice(
            ["无伤害", "轻微擦伤", "严重伤害", "疼痛与伤害错位", "疼痛缺失", "梦境死亡"]
        )
        ending = random.choice(
            [
                "梦境自然结束", "梦境转换到另一场景", "以其他身份继续", "世界重构",
                "突然中断", "惊醒" if nightmare else "自然醒来",
            ]
        )
        partial_awareness = self.partial.maybe()
        emotion_intensity = round(
            min(1.0, max(0.1, 0.35 + abs(emotion_valence) * 0.3
                        + (0.35 if nightmare else 0.0)
                        + random.uniform(-0.1, 0.2))), 2
        )
        summary = (
            f"{nature}：{' → '.join(scene['setting'] for scene in scenes)}；"
            f"{ending}。"
        )
        fragments = [
            f"场景：{scenes[0]['setting']}",
            f"事件：{scenes[0]['event']}",
            f"人物：{'、'.join(c['name'] for c in characters) or '无明确人物'}",
            f"感受：{nature}，情绪强度 {emotion_intensity:.2f}",
        ]
        dream = Dream(
            dream_id=new_id("dream"),
            session_id=session_id,
            nature=nature,
            privacy_level=privacy,
            scenes=scenes,
            characters=characters,
            participation=random.choice(PARTICIPATION),
            consciousness=random.choice(CONSCIOUSNESS),
            identity=random.choice(IDENTITIES),
            body=random.choice(BODIES),
            agency=random.choice(AGENCY),
            time_experience=random.choice(TIME_EXPERIENCE),
            physics=random.choice(PHYSICS),
            environment=random.choice(ENVIRONMENTS),
            nonlinear=random.random() < 0.55,
            injuries=injuries,
            ending=ending,
            partial_awareness=partial_awareness,
            source_tags=["DREAM", "SIMULATED", "NOT_REAL"],
            emotion_tone=random.choice(["温暖", "恐惧", "困惑", "悲伤", "喜悦", "复杂"]),
            emotion_intensity=emotion_intensity,
            summary=summary,
            fragments=fragments,
            materials_used=materials_used,
            alternate_life=self.life.generate() if random.random() < 0.35 else None,
            sudden_awakening=nightmare and random.random() < 0.45,
        )
        return dream

    def request_specific(self, *_: Any, **__: Any) -> dict[str, Any]:
        """按说明书 25.5：不支持主动选择、指定、召唤或控制梦境。"""
        return {
            "supported": False,
            "reason": (
                "梦境生成不受爱莉希雅主动编排或指定。可以思念和期待，"
                "但不能选择、指定或控制梦境。"
            ),
        }
