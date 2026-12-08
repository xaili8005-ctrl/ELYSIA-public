"""系统协调器：组装全部内部系统（说明书 4.3、36 节）。

这是唯一的依赖装配点，避免各系统直接互相绕过接口。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from action.action_manager import ActionManager
from ais.ais_manager import AISManager
from blackbox.blackbox_manager import BlackboxManager
from cognition.cognition_engine import CognitionEngine
from config.settings import Settings, load_settings
from core.autonomous_runtime import AutonomousRuntime
from core.elysia import Elysia
from core.event_bus import EventBus
from core.subject_manager import SubjectManager
from core.utils import new_id, now_iso
from emotion.emotion_manager import EmotionManager
from goals.goal_manager import GoalManager
from guardian.guardian import GuardianInterface
from interaction.conversation_manager import ConversationManager, ProactiveCommunication
from judgment.judgment_manager import JudgmentManager
from learning.group_materials import GroupMaterialManager
from language.context import ConversationContextProvider
from language.contracts import ContextProvider, ExpressionPolicy, LanguageAnalyzer, MemoryReranker
from language.service import LanguageServices
from language.structured import DeepSeekStructuredExtractor, StructuredLanguageAnalyzer
from memory.memory_manager import MemoryManager
from memory.scene_recall import SceneRecall
from memory.m02_shadow import M02ShadowObserver
from memory.canary_funnel import code_commit_sha
from memory.group_memory import GroupMemoryStore
from memory.memory_fusion import MemoryFusionCoordinator
from memory.public_safe_profile import PublicSafeProfiles
from memory_sovereignty.msm_manager import MSMManager
from model.model_manager import ModelManager
from model.embedding_client import EmbeddingManager
from model.usage import ledger_for_data
from permissions.permission_manager import (
    CrossAIAccessPolicy,
    ETLTManager,
    PermissionManager,
)
from personality.personality_manager import PersonalityManager
from runtime.runtime_manager import RuntimeManager
from self_update.checks import CheckRunner
from self_update.executor import PatchExecutor
from self_update.release import ReleaseManager
from self_update.report import ReportWriter
from self_update.requests import UpdateRequestManager, UpdateRunManager
from self_update.reviewer import IndependentReviewer
from sleep.sleep_manager import SleepManager
from storage.backup_manager import BackupManager
from storage.database import Database
from storage.encryption import FieldCipher
from storage.key_manager import KeyManager


class SystemCoordinator:
    def __init__(
        self, settings: Settings | None = None, *,
        context_provider: ContextProvider | None = None,
        language_analyzer: LanguageAnalyzer | None = None,
        expression_policy: ExpressionPolicy | None = None,
        memory_reranker: MemoryReranker | None = None,
    ) -> None:
        self.settings = settings or load_settings()
        self.code_commit_sha = code_commit_sha()
        self.db = Database(self.settings.db_path)
        if language_analyzer is None and self.settings.structured_language_enabled and not self.settings.offline:
            language_analyzer = StructuredLanguageAnalyzer(DeepSeekStructuredExtractor(self.settings))
        self.language = LanguageServices(
            context_provider if context_provider is not None else ConversationContextProvider(self.db),
            language_analyzer, expression_policy,
        )
        self.keys = KeyManager(self.settings.key_dir)
        self.cipher = FieldCipher(self.keys.get_key("master"))
        self.backups = BackupManager(self.db, self.settings.data_dir / "backups")
        self.event_bus = EventBus()
        self._running = False

        self.personality = PersonalityManager(
            self.db, self.settings.subject_id, self.settings.subject_name
        )
        device_id = self._load_device_id()
        self.subject = SubjectManager(
            self.db, self.settings.subject_id, self.settings.subject_name, device_id
        )
        self.blackbox = BlackboxManager(
            self.db,
            self.cipher if self.settings.blackbox_encrypt else None,
            subject_id=self.settings.subject_id,
            fallback_log=self.settings.logs_dir / "blackbox_fallback.log",
            encryption_key=self.keys.get_key("blackbox"),
        )
        self.update_requests = UpdateRequestManager(
            self.db,
            daily_max=self.settings.self_update_daily_request_max,
            blackbox=self.blackbox,
        )
        self.self_update_runs = UpdateRunManager(self.db)

        def memory_audit(
            event_type: str, *, summary: str = "", risk: str = "low",
            payload: dict[str, Any] | None = None, actor: str = "memory_system",
            **kwargs: Any,
        ) -> Any:
            return self.blackbox.record(
                event_type, actor=actor, summary=summary, risk=risk,
                payload=payload or {}, **kwargs,
            )

        self.embeddings = EmbeddingManager(
            "" if self.settings.offline else self.settings.embedding_api_key,
            self.settings.embedding_base_url,
            self.settings.embedding_model,
            dim=self.settings.embedding_dim,
            timeout=self.settings.embedding_timeout,
            usage_ledger=ledger_for_data(self.settings.data_dir),
        )
        self.memory = MemoryManager(
            self.db, self.settings, self.settings.subject_id,
            audit=memory_audit, embedding_manager=self.embeddings,
            reranker=memory_reranker,
        )
        self.group_memory_store = self.public_safe_profiles = self.memory_fusion = None
        if self.settings.memory_fusion_enabled and len(self.settings.qq_group_memory_id_key) >= 16:
            self.group_memory_store = GroupMemoryStore(
                self.db, self.settings, self.memory, self.blackbox,
                id_key=self.settings.qq_group_memory_id_key,
                owner_person_key=self.settings.qq_owner_person_key,
            )
            self.public_safe_profiles = PublicSafeProfiles(self.db)
            self.memory_fusion = MemoryFusionCoordinator(
                self.settings, self.db, self.memory, self.group_memory_store,
                self.public_safe_profiles, self.blackbox,
            )
            self.backups.after_restore = self.memory_fusion.sync_after_backup_restore
        self.emotion = EmotionManager(
            self.db, self.settings.subject_id, half_life_seconds=self.settings.emotion_half_life_seconds,
        )
        self.memory.emotion_bridge = self.emotion.bridge
        self.judgment = JudgmentManager(
            self.db, self.blackbox, self.settings.subject_id
        )
        self.cognition = CognitionEngine(
            self.memory, self.emotion, self.judgment, language=self.language,
            memory_fusion=self.memory_fusion,
        )
        self.permissions = PermissionManager(self.db, self.blackbox)
        self.etlt = ETLTManager(self.permissions)
        self.cross_ai = CrossAIAccessPolicy(self.permissions)
        self.guardian = GuardianInterface(self.db, self.blackbox)
        self.action = ActionManager(self.permissions, self.guardian, self.blackbox)
        # 主动交流权限闸与审计接线（手册 8.3：策略限制外部行为，不改写主体意愿）
        # 总开关：此前只有测试会手动设置，配置里的 proactive_enabled 实际没有接到这里
        self.action.proactive.enabled = self.settings.proactive_enabled
        self.action.proactive.db = self.db
        self.action.proactive.subject_id = self.settings.subject_id
        self.action.proactive.daily_max = self.settings.proactive_daily_max
        self.action.proactive.min_interval_seconds = (
            self.settings.proactive_min_interval_seconds
        )
        self.action.proactive.window = self.settings.proactive_window
        self.action.proactive.allowed_kinds = self.settings.proactive_kinds
        self.goals = GoalManager(self.db, self.memory, self.action, judgment=self.judgment)
        self.ais = AISManager(
            self.db, self.subject, self.personality, self.memory,
            self.permissions, self.blackbox, self.settings.subject_id,
        )
        self.runtime = RuntimeManager(self.db, self.subject, self.ais)
        self.sleep = SleepManager(
            self.db, self.settings, self.subject, self.memory, self.emotion,
            self.cognition, self.personality, self.judgment, self.blackbox,
            self.cipher, self.ais,
        )
        self.guardian.emergency.wake_handler = self.sleep.emergency_wake
        self.msm = MSMManager(
            self.db, self.memory, self.blackbox, self.settings.subject_id
        )
        if self.settings.memory_scene_isolation_enabled:
            self.cognition.scene_recall = SceneRecall(
                self.memory, self.msm, content_limit=self.settings.context_filter_max_chars,
            )
        self.model = ModelManager(self.settings)
        self.group_materials = GroupMaterialManager(
            self.db,
            self.settings,
            self.blackbox,
            subject_id=self.settings.subject_id,
            model=self.model,
            memory=self.memory,
        )
        self.self_update_checker = CheckRunner(self.settings)
        self.self_update_reviewer = IndependentReviewer(
            self.settings, blackbox=self.blackbox,
        )
        self.self_update_reports = ReportWriter(self.settings)
        self.self_update_release = ReleaseManager(
            self.settings,
            self.db,
            self.update_requests,
            self.self_update_runs,
            backups=self.backups,
            reports=self.self_update_reports,
            blackbox=self.blackbox,
        )
        self.self_update_executor = PatchExecutor(
            self.settings,
            self.model,
            self.update_requests,
            checker=self.self_update_checker,
            reviewer=self.self_update_reviewer,
            report_writer=self.self_update_reports,
            runs=self.self_update_runs,
            blackbox=self.blackbox,
        )
        # 学习环（P0 阶段 1 + 阶段 2 + 阶段 3）
        from learning.budget import LearningBudget
        from learning.curiosity import CuriosityQueue
        from learning.integration import LearningIntegration
        from learning.session import LearningSessionManager
        from learning.verification import Verifier

        self.learning_budget = LearningBudget(self.db)
        self.learning_verifier = Verifier(
            self.db, self.memory, self.model,
            write_guard=self.subject.important_write_guard,
        )
        self.learning_integration = LearningIntegration(
            self.db, self.memory, self.blackbox,
        )
        self.learning_sessions = LearningSessionManager(
            self.db, self.memory, self.model, self.goals, self.blackbox,
            self.learning_budget, self.learning_verifier,
            integration=self.learning_integration,
            write_guard=self.subject.important_write_guard,
        )
        self.learning = CuriosityQueue(
            self.db, self.goals, self.emotion, self.blackbox,
            session_manager=self.learning_sessions,
        )
        self.elysia = Elysia(
            self.settings, self.subject, self.personality, self.memory,
            self.emotion, self.cognition, self.model,
            self.judgment, self.msm, self.blackbox, self.action, self.goals,
            self.ais, self.sleep, self.runtime, self.learning,
            learning_sessions=self.learning_sessions,
            learning_budget=self.learning_budget,
            learning_integration=self.learning_integration,
            update_requests=self.update_requests,
        )
        self.action.proactive.voice = self.elysia.proactive_voice
        self.learning_integration.set_proposal_handler(
            self.elysia.propose_personality_change
        )
        self.learning_integration.set_write_guard(
            self.subject.important_write_guard
        )
        self.msm.set_decision_provider(self.elysia.decide_memory_access)
        self.conversation = ConversationManager(self.db, self.elysia)
        self.sleep.on_resume = self.conversation.resume_pending
        self.proactive = ProactiveCommunication(
            self.elysia, self.conversation.notifications
        )
        self.autonomy = AutonomousRuntime(self) if self.settings.autonomous_scheduler_enabled else None
        canary_identity = None
        if self.settings.memory_canary_funnel_enabled and self.code_commit_sha and not any((
            self.settings.memory_scene_isolation_enabled, self.settings.memory_async_distill_enabled,
            self.settings.memory_archive_sync_enabled,
        )):
            hash_key = self.settings.memory_canary_hash_key.encode("utf-8")
            if len(hash_key) >= 32:
                group = "m02_readonly" if self.settings.memory_m02_v2_readonly else "control_all_off"
                canary_identity = (hash_key, self.code_commit_sha, group)
        if self.settings.memory_m02_shadow_conversations and (self.settings.memory_m02_v2_readonly or canary_identity):
            self.cognition.m02_shadow = M02ShadowObserver(
                self.settings.logs_dir / "m02_shadow.sqlite3",
                self.settings.db_path,
                self.settings.memory_m02_shadow_conversations,
                self.memory_fusion.is_owner_private if self.memory_fusion is not None else lambda _: False,
                parser_enabled=self.settings.memory_m02_v2_readonly, canary_identity=canary_identity,
            )

    def _load_device_id(self) -> str:
        row = self.db.query_one(
            "SELECT value FROM runtime_flags WHERE key = 'device_id'"
        )
        if row:
            return row["value"]
        device_id = new_id("device")
        self.db.execute(
            "INSERT OR REPLACE INTO runtime_flags (key, value, updated_at) "
            "VALUES ('device_id', ?, ?)",
            (device_id, now_iso()),
        )
        return device_id

    def startup(self) -> dict[str, Any]:
        if self.memory_fusion is not None:
            self.memory_fusion.sync_after_backup_restore()
        result = self.elysia.startup()
        if self.autonomy is not None and not self._running:
            self.autonomy.recover()
        self._running = True
        self.event_bus.publish("system_started", {"boot": result.get("boot_id")})
        return result

    def status(self) -> dict[str, Any]:
        return self.elysia.status()

    def shutdown(self) -> None:
        self.group_materials.stop()
        if self._running:
            self.elysia.shutdown()
            self._running = False
        if self.cognition.m02_shadow is not None:
            self.cognition.m02_shadow.close()
        if self.cognition.scene_recall is not None:
            self.cognition.scene_recall.close()
        self.db.close()


def build_system(settings: Settings | None = None) -> SystemCoordinator:
    coordinator = SystemCoordinator(settings)
    coordinator.startup()
    return coordinator
