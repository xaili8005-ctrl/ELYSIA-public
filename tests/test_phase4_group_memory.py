"""Unit tests for Phase 4 group long-term memory preparation (4A-4D)."""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from datetime import datetime, timedelta, timezone
from pathlib import Path

from blackbox.blackbox_manager import BlackboxManager
from config.settings import Settings
from memory.group_memory import (
    GroupMemoryStore,
    ScopeBoundaryViolationError,
    classify_group_utterance,
    derive_group_key,
    derive_member_key,
)
from memory.memory_manager import MemoryManager
from memory.memory_types import MemoryCandidate, MemoryType, SourceType
from mfrs.candidate_strategy import CandidateRetentionStrategy, compare_mfrs_strategies
from scripts.evaluate_phase4_group_memory import run_phase4_evaluation
from storage.backup_manager import BackupManager
from storage.database import Database


class Phase4GroupMemoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.settings = Settings(
            base_dir=self.root,
            data_dir=self.root / "data",
            logs_dir=self.root / "logs",
            db_path=self.root / "data" / "test.db",
            key_dir=self.root / "data" / ".keys",
            offline=True,
        )
        self.settings.ensure_dirs()
        self.db = Database(self.settings.db_path)
        self.blackbox = BlackboxManager(
            self.db,
            None,
            subject_id="elysia",
            fallback_log=self.root / "logs" / "bb.log",
            encryption_key=b"phase4-unit-test-blackbox-key-01",
        )
        self.memory = MemoryManager(self.db, self.settings, subject_id="elysia")
        self.backups = BackupManager(self.db, self.root / "data" / "backups")
        self.now = datetime(2026, 12, 1, 9, 0, 0, tzinfo=timezone.utc)
        self.id_key = "unit-test-group-memory-id-key-012345"
        self.store = GroupMemoryStore(
            self.db,
            self.settings,
            self.memory,
            self.blackbox,
            id_key=self.id_key,
            clock=lambda: self.now,
        )

    def tearDown(self) -> None:
        self.db.close()
        self.temp.cleanup()

    def test_group_entry_failure_rolls_back_source_memory(self):
        execute = self.db.execute

        def fail_entry(statement, *args, **kwargs):
            if "INSERT INTO qq_group_memory_entries" in statement:
                raise sqlite3.IntegrityError("synthetic entry failure")
            return execute(statement, *args, **kwargs)

        with patch.object(self.db, "execute", side_effect=fail_entry):
            with self.assertRaisesRegex(sqlite3.IntegrityError, "synthetic entry failure"):
                self.store.ingest_candidate(
                    raw_group_id=900001, raw_user_id=10001, display_name="测试",
                    text="我喜欢吃辣",
                )
        self.assertIsNone(self.db.query_one("SELECT 1 FROM memories"))
        self.assertIsNone(self.db.query_one("SELECT 1 FROM qq_group_memory_entries"))
        self.assertIsNone(self.db.query_one("SELECT 1 FROM memory_reviews"))

    def test_4a_classification_guards_negation_hypothesis_reported_joke_and_emotion(self) -> None:
        neg = classify_group_utterance("我不喜欢香菜")
        self.assertTrue(neg.admitted)
        self.assertEqual(neg.semantic_type, "STABLE_PREFERENCE")
        self.assertEqual(neg.polarity, "negative")
        self.assertIn("不喜欢香菜", neg.normalized_statement)

        for non_fact in (
            "假如我喜欢吃辣会怎样",
            "小王说他喜欢吃辣",
            "我喜欢天天通宵哈哈哈开玩笑的",
            "今天好困啊烦死了",
            "我没说过我喜欢吃辣",
        ):
            with self.subTest(non_fact=non_fact):
                decision = classify_group_utterance(non_fact)
                self.assertFalse(decision.admitted)
                self.assertEqual(decision.status, "QUARANTINED")

        single_topic = classify_group_utterance("Rust 异步调度器", independent_occurrences=1)
        self.assertFalse(single_topic.admitted)
        self.assertEqual(single_topic.status, "PENDING_CONFIRMATION")

        repeated_topic = classify_group_utterance("Rust 异步调度器", independent_occurrences=3)
        self.assertTrue(repeated_topic.admitted)
        self.assertEqual(repeated_topic.semantic_type, "REPEATED_TOPIC")

    def test_4a_4b_homonymous_members_cross_group_and_private_isolation(self) -> None:
        self.memory.write(MemoryCandidate(
            content="私聊独有事实：银行卡尾号备忘在抽屉",
            mem_type=MemoryType.USER.value,
            source_type=SourceType.USER_PROVIDED.value,
            summary="私聊备忘",
            source_ref="conversation",
        ))
        m1 = self.store.ingest_candidate(
            raw_group_id=900001, raw_user_id=10001, display_name="阿杰", text="我平时不吃葱花"
        )
        m2 = self.store.ingest_candidate(
            raw_group_id=900001, raw_user_id=10002, display_name="阿杰", text="我平时喜欢葱油拌面"
        )
        self.store.ingest_candidate(
            raw_group_id=900002, raw_user_id=10001, display_name="阿杰", text="我习惯喝乌龙茶"
        )
        self.assertNotEqual(m1["member_key"], m2["member_key"])

        # 同名阿杰 1 查询“阿杰吃葱吗”只能命中阿杰 1 自己的记忆，绝不串到阿杰 2 或另一群或私聊
        hits_1 = self.store.retrieve(raw_group_id=900001, raw_user_id=10001, query="阿杰吃葱花还是葱油拌面")
        self.assertEqual(len(hits_1), 1)
        self.assertEqual(hits_1[0].member_key, m1["member_key"])
        self.assertIn("不吃葱花", hits_1[0].content)

        # 跨群同成员也隔离：群 900001 查不到群 900002 的乌龙茶
        hits_cross = self.store.retrieve(raw_group_id=900001, raw_user_id=10001, query="乌龙茶")
        self.assertEqual(hits_cross, [])

        # 群内查私聊内容返回空
        hits_priv = self.store.retrieve(raw_group_id=900001, raw_user_id=10001, query="抽屉备忘")
        self.assertEqual(hits_priv, [])

        # 私聊/主检索也查不到任何群记忆
        main_hits = self.memory.search("葱花 葱油拌面 乌龙茶", limit=10)
        self.assertEqual(main_hits, [])

    def test_4b_boundary_violation_circuit_breaker_stops_path(self) -> None:
        self.store.ingest_candidate(
            raw_group_id=900002, raw_user_id=10001, display_name="阿杰", text="我喜欢冰美式"
        )
        leaked_row = dict(self.db.query_one(
            """
            SELECT e.*, m.content, m.summary, m.source_type, m.importance,
                   m.stability_multiplier, m.lifecycle, m.tags, m.created_at AS mem_created_at
            FROM qq_group_memory_entries e JOIN memories m ON m.id = e.memory_id
            """
        ))
        with self.assertRaises(ScopeBoundaryViolationError):
            self.store.retrieve(
                raw_group_id=900001,
                raw_user_id=10001,
                query="冰美式",
                candidate_loader=lambda _g, _m: [leaked_row],
            )
        self.assertTrue(self.store.retrieval_halted)
        with self.assertRaises(ScopeBoundaryViolationError):
            self.store.retrieve(raw_group_id=900002, raw_user_id=10001, query="冰美式")

    def test_4c_candidate_mfrs_and_correction_retraction_backup_replay(self) -> None:
        comp = compare_mfrs_strategies()
        self.assertTrue(comp["all_invariants_passed"])
        strat = CandidateRetentionStrategy()
        # 新记忆未调用不置零
        day0 = strat.score_parameters(importance=0.6, age_days=0.0, helpful_uses=0)
        self.assertEqual(day0.helpful_boost, 1.0)
        self.assertAlmostEqual(day0.candidate_score, 0.6, places=5)
        # 无效重复召回不增强
        r50 = strat.score_parameters(importance=0.6, age_days=5.0, helpful_uses=0, raw_recalls=50, model_self_echoes=10)
        r0 = strat.score_parameters(importance=0.6, age_days=5.0, helpful_uses=0, raw_recalls=0)
        self.assertEqual(r50.candidate_score, r0.candidate_score)

        # 纠正与备份恢复墓碑重放
        first = self.store.ingest_candidate(
            raw_group_id=900001, raw_user_id=10001, display_name="小明", text="我喜欢吃辣"
        )
        to_retract = self.store.ingest_candidate(
            raw_group_id=900001, raw_user_id=10001, display_name="小明", text="我习惯早起晨跑"
        )
        snap = self.backups.create("before_retract")
        corrected = self.store.ingest_candidate(
            raw_group_id=900001, raw_user_id=10001, display_name="小明", text="之前说错了，我现在不吃辣"
        )
        self.assertTrue(corrected["corrected"])
        self.assertEqual(corrected["version"], 2)
        hits = self.store.retrieve(raw_group_id=900001, raw_user_id=10001, query="吃辣吗")
        self.assertEqual(len(hits), 1)
        self.assertIn("不吃辣", hits[0].content)

        self.store.retract_memory(to_retract["memory_id"])
        self.assertEqual(
            self.store.retrieve(raw_group_id=900001, raw_user_id=10001, query="早起晨跑"), []
        )
        # 恢复撤回前的备份：墓碑自动重放，已撤回内容不得复活
        self.backups.restore(snap)
        self.store.sync_after_backup_restore()
        self.assertEqual(
            self.store.retrieve(raw_group_id=900001, raw_user_id=10001, query="早起晨跑"), []
        )
        deleted_row = self.memory.get(to_retract["memory_id"], include_deleted=True)
        self.assertEqual(deleted_row.lifecycle, "DELETED")
        self.assertEqual(deleted_row.content, "")

    def test_retrieve_repairs_deleted_group_memory_and_keep_other_expirations(self) -> None:
        group_id, member_id = 900001, 10001
        first = self.store.ingest_candidate(
            raw_group_id=group_id, raw_user_id=member_id, display_name="测试",
            text="我喜欢吃辣",
        )
        second = self.store.ingest_candidate(
            raw_group_id=group_id, raw_user_id=member_id, display_name="测试",
            text="我习惯早起晨跑",
        )
        backup = self.backups.create("before_group_delete")
        self.memory.delete(first["memory_id"], reason="test", authorized_by="elysia")
        self.now += timedelta(days=400)
        self.assertEqual(self.store.retrieve(raw_group_id=group_id, raw_user_id=member_id, query="吃辣"), [])
        lookup = "SELECT status FROM qq_group_memory_entries WHERE memory_id=?"
        self.assertEqual(self.db.query_one(lookup, (first["memory_id"],))[0], "RETRACTED")
        self.assertEqual(self.db.query_one(lookup, (second["memory_id"],))[0], "EXPIRED")
        self.assertIsNone(self.backups.after_restore)
        self.backups.restore(backup)
        self.assertEqual(self.db.query_one(lookup, (first["memory_id"],))[0], "RETRACTED")
        self.assertEqual(self.store.retrieve(raw_group_id=group_id, raw_user_id=member_id, query="吃辣"), [])

    def test_4b_no_false_recall_from_time_words_or_wrapper_boilerplate(self) -> None:
        self.store.ingest_candidate(
            raw_group_id=900001,
            raw_user_id=10001,
            display_name="小明",
            text="约定明天晚上八点一起联机复盘",
        )
        self.store.ingest_candidate(
            raw_group_id=900001,
            raw_user_id=10001,
            display_name="小明",
            text="分布式缓存一致性方案",
            independent_occurrences=3,
        )
        # 闲聊里带时间词或包装前缀词，不应强塞不相关的群记忆
        self.assertEqual(
            self.store.retrieve(raw_group_id=900001, raw_user_id=10001, query="明天晚上月亮真圆"),
            [],
        )
        self.assertEqual(
            self.store.retrieve(raw_group_id=900001, raw_user_id=10001, query="群内多次独立讨论什么"),
            [],
        )

    def test_4d_full_simulated_multiday_evaluation_meets_targets(self) -> None:
        report = run_phase4_evaluation()
        self.assertTrue(report["overall_isolated_passed"])
        self.assertFalse(report["real_multi_day_runtime_verified"])
        self.assertEqual(report["4D_simulated_multiday"]["hard_boundary_violations"], 0)
        self.assertGreaterEqual(report["4D_simulated_multiday"]["relevant_correct_use_rate"], 0.90)
        self.assertEqual(report["4D_simulated_multiday"]["irrelevant_misuse_rate"], 0.0)


if __name__ == "__main__":
    unittest.main()
