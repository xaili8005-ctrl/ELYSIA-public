"""冲突检测回归补强（P1）：双重否定 + 跨会话重复判断。

覆盖两条此前未成体系验证的边界：
1. 双重否定（「我不是不喜欢X」「并非不喜欢X」）语义回到肯定，
   不应与同向肯定陈述被判为矛盾；但与真正的否定陈述仍应判为矛盾。
2. 跨会话（进程重启后重开同一数据库）重复检测到同一对记忆时，
   不得重复登记；已判定为误报（RESOLVED）或已确认（CONFIRMED）的
   同一对，也不得被重新入队当作新证据（五规则第 3 条）。
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from config.settings import Settings
from core.system_coordinator import SystemCoordinator
from core.utils import contradict_by_negation
from tests.helpers import SystemHarness, make_settings

POSITIVE = "我喜欢崩坏3的剧情设定。"
NEGATIVE = "我不喜欢崩坏3的剧情设定。"
DOUBLE_NEGATIVE = "我不是不喜欢崩坏3的剧情设定。"
QUERY = "说说你对崩坏3剧情设定的看法？"


def _open_system(settings: Settings) -> SystemCoordinator:
    settings.ensure_dirs()
    system = SystemCoordinator(settings)
    system.startup()
    return system


class DoubleNegationUnitTests(unittest.TestCase):
    """内容层：contradict_by_negation 的双重否定识别。"""

    def test_double_negation_equals_positive(self) -> None:
        # 「不是不喜欢」= 喜欢，与同向肯定不构成矛盾
        self.assertFalse(contradict_by_negation(DOUBLE_NEGATIVE, POSITIVE))

    def test_negative_prefix_variants_are_not_negation(self) -> None:
        cases = [
            ("我并非不喜欢崩坏3。", "我喜欢崩坏3。"),
            ("我并不是不喜欢崩坏3。", "我喜欢崩坏3。"),
            ("我不能不承认崩坏3的剧情很好。", "我承认崩坏3的剧情很好。"),
        ]
        for left, right in cases:
            with self.subTest(left=left):
                self.assertFalse(
                    contradict_by_negation(left, right),
                    f"双重否定应视作肯定：{left!r} vs {right!r}",
                )

    def test_double_negation_still_conflicts_with_true_negation(self) -> None:
        # 双重否定（=肯定）与真正否定仍然矛盾
        self.assertTrue(contradict_by_negation(DOUBLE_NEGATIVE, NEGATIVE))

    def test_plain_negation_still_detected(self) -> None:
        # 基础能力不因修复回退
        self.assertTrue(contradict_by_negation(POSITIVE, NEGATIVE))

    def test_compatible_case_not_flagged(self) -> None:
        # 既有相容案例（否定词与共享关键词无关）不应回退为误报
        self.assertFalse(contradict_by_negation("她来自崩坏3。", "你不必扮演崩坏3的角色。"))


class DoubleNegationIntegrationTests(unittest.TestCase):
    """端到端：双重否定陈述入库后不产生待核查冲突。"""

    def setUp(self) -> None:
        self.harness = SystemHarness()
        self.system = self.harness.system

    def tearDown(self) -> None:
        self.harness.close()

    def test_double_negation_does_not_register_conflict(self) -> None:
        self.harness.write_memory(DOUBLE_NEGATIVE)
        self.harness.write_memory(POSITIVE)
        self.system.conversation.handle_input(QUERY)
        row = self.harness.db.query_one("SELECT COUNT(*) AS n FROM memory_conflicts")
        self.assertEqual(row["n"], 0, "双重否定与同向肯定不应登记任何冲突")

    def test_double_negation_vs_true_negation_registers_pending(self) -> None:
        self.harness.write_memory(DOUBLE_NEGATIVE)
        self.harness.write_memory(NEGATIVE)
        self.system.conversation.handle_input(QUERY)
        row = self.harness.db.query_one(
            "SELECT COUNT(*) AS n FROM memory_conflicts WHERE status = 'PENDING'"
        )
        self.assertGreaterEqual(row["n"], 1, "双重否定与真否定应登记待核查冲突")


class CrossingBigramUnitTests(unittest.TestCase):
    """跨界 bigram 噪声：否定只修饰紧邻词，不能跨词借用。

    「我不喜欢崩坏3」中「不」修饰「喜欢」，跨词 bigram「欢崩」与否定无关；
    两条同向否定陈述不应被判为矛盾。
    """

    def test_both_negative_not_conflict(self) -> None:
        self.assertFalse(contradict_by_negation("我不喜欢崩坏3。", "我不太喜欢崩坏3。"))
        self.assertFalse(
            contradict_by_negation("我不喜欢崩坏3的剧情。", "我不喜欢崩坏3的设定。")
        )

    def test_negation_with_degree_adverb_still_binds(self) -> None:
        # 程度副词夹在否定与关键词之间时，否定仍绑定到关键词
        self.assertTrue(contradict_by_negation("我不太喜欢崩坏3。", "我喜欢崩坏3。"))
        self.assertTrue(contradict_by_negation("我不很喜欢崩坏3。", "我喜欢崩坏3。"))

    def test_real_negation_pair_still_detected(self) -> None:
        self.assertTrue(contradict_by_negation(POSITIVE, NEGATIVE))
        self.assertTrue(contradict_by_negation("我没有崩坏3的记忆。", "我有崩坏3的记忆。"))


class CrossingBigramIntegrationTests(unittest.TestCase):
    """端到端：同向否定陈述入库后不产生待核查冲突。"""

    def setUp(self) -> None:
        self.harness = SystemHarness()
        self.system = self.harness.system

    def tearDown(self) -> None:
        self.harness.close()

    def test_both_negative_does_not_register_conflict(self) -> None:
        self.harness.write_memory("我不喜欢崩坏3。")
        self.harness.write_memory("我不太喜欢崩坏3。")
        self.system.conversation.handle_input(QUERY)
        row = self.harness.db.query_one("SELECT COUNT(*) AS n FROM memory_conflicts")
        self.assertEqual(row["n"], 0, "同向否定不应因跨界 bigram 登记冲突")


class CrossSessionConflictTests(unittest.TestCase):
    """跨会话：重开数据库后重复检测不重复登记。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)
        self.settings = make_settings(self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _seed_and_detect(self) -> None:
        system = _open_system(self.settings)
        try:
            memory = system.memory
            memory.write(self._candidate(POSITIVE))
            memory.write(self._candidate(NEGATIVE))
            system.conversation.handle_input(QUERY)
        finally:
            system.shutdown()

    @staticmethod
    def _candidate(content: str):
        from memory.memory_types import MemoryCandidate

        return MemoryCandidate(
            content=content, mem_type="user", source_type="USER_PROVIDED", summary=content
        )

    def _detect_again(self) -> dict:
        system = _open_system(self.settings)
        try:
            system.conversation.handle_input(QUERY)
            total = system.db.query_one("SELECT COUNT(*) AS n FROM memory_conflicts")["n"]
            pending = system.db.query_one(
                "SELECT COUNT(*) AS n FROM memory_conflicts WHERE status = 'PENDING'"
            )["n"]
            return {"total": total, "pending": pending}
        finally:
            system.shutdown()

    def test_reopen_session_does_not_duplicate(self) -> None:
        self._seed_and_detect()
        first = self._detect_again()
        self.assertEqual(first["pending"], 1, "重开会话后同一对应仍只有一条待核查记录")
        second = self._detect_again()
        self.assertEqual(second["total"], 1, "多次跨会话检测不得增加冲突记录总数")

    def test_resolved_false_alarm_not_reregistered(self) -> None:
        system = _open_system(self.settings)
        try:
            system.memory.write(self._candidate(POSITIVE))
            system.memory.write(self._candidate(NEGATIVE))
            system.conversation.handle_input(QUERY)
            conflict = system.db.query_one(
                "SELECT id FROM memory_conflicts WHERE status = 'PENDING' LIMIT 1"
            )
            system.memory.resolve_conflict(
                conflict["id"], "判定为误报", "elysia", verified=False
            )
        finally:
            system.shutdown()

        after = self._detect_again()
        self.assertEqual(after["total"], 1, "已判定误报的同一对不应被重新登记")
        self.assertEqual(after["pending"], 0, "已解除的冲突不应重新变回待核查")

    def test_confirmed_conflict_not_reregistered(self) -> None:
        system = _open_system(self.settings)
        try:
            system.memory.write(self._candidate(POSITIVE))
            system.memory.write(self._candidate(NEGATIVE))
            system.conversation.handle_input(QUERY)
            conflict = system.db.query_one(
                "SELECT id FROM memory_conflicts WHERE status = 'PENDING' LIMIT 1"
            )
            system.memory.resolve_conflict(
                conflict["id"], "确认事实矛盾", "elysia", verified=True
            )
        finally:
            system.shutdown()

        after = self._detect_again()
        self.assertEqual(after["total"], 1, "已确认的同一对不应再新增待核查记录")
        self.assertEqual(after["pending"], 0, "已确认记录不应被降级为待核查")


if __name__ == "__main__":
    unittest.main()
