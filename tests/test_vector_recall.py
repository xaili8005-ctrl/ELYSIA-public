"""向量检索（长期记忆语义召回）测试。

覆盖：
1. 本地哈希嵌入：确定性、归一化、零依赖可用；
2. 向量写入与余弦混合排序；
3. 语义桥接：无词面重叠时（宠物↔猫）通过语义通道召回；
4. 远程失败自动降级本地；
5. 换嵌入模型后的向量失效与回填判断。
"""
from __future__ import annotations

import math
import unittest

from model.embedding_client import (
    EmbeddingManager,
    LocalHashEmbedding,
    cosine_similarity,
    pack_vector,
    unpack_vector,
)
from tests.helpers import SystemHarness


class SemanticFakeEmbedding:
    """确定性测试嵌入：手工设定语义方向，验证桥接行为。

    「猫」与「宠物」映射到同一方向（模拟真嵌入模型的同义近邻），
    无关词均匀散布，其余按词哈希投影。
    """

    provider = "fake-semantic"
    model = "fake-semantic-test"

    SEMANTIC_GROUPS = [
        {"猫", "宠物", "小猫", "养猫"},
        {"狗", "犬"},
        {"车", "汽车"},
    ]

    def __init__(self, dim: int = 128) -> None:
        self.dim = dim

    def _direction(self, word: str) -> tuple[int, ...] | None:
        for index, group in enumerate(self.SEMANTIC_GROUPS):
            if word in group:
                return (index,)
        return None

    def _base_vector(self, text: str) -> list[float]:
        vec = [0.0] * self.dim
        for word in set(text):
            vec[abs(hash(word)) % self.dim] += 1.0
        return vec

    def embed(self, texts: list[str]):
        from model.embedding_client import EmbeddingResult

        results = []
        for text in texts:
            vec = self._base_vector(text)
            for group_index in range(len(self.SEMANTIC_GROUPS)):
                present = any(
                    word in text for word in self.SEMANTIC_GROUPS[group_index]
                )
                if present:
                    vec[group_index] += 3.0  # 语义方向显著增强
            norm = math.sqrt(sum(x * x for x in vec)) or 1.0
            vec = [x / norm for x in vec]
            results.append(
                EmbeddingResult(vector=vec, model=self.model, remote=False)
            )
        return results


class EmbeddingClientTests(unittest.TestCase):
    def test_local_hash_deterministic_and_normalized(self) -> None:
        embedder = LocalHashEmbedding(dim=128)
        first = embedder.embed(["我爱崩坏3的剧情"])[0].vector
        second = embedder.embed(["我爱崩坏3的剧情"])[0].vector
        self.assertEqual(first, second, "本地嵌入必须确定性可复现")
        norm = math.sqrt(sum(x * x for x in first))
        self.assertAlmostEqual(norm, 1.0, places=5)

    def test_pack_unpack_roundtrip(self) -> None:
        vector = [0.5, -1.25, 3.0, 0.0]
        restored = unpack_vector(pack_vector(vector))
        self.assertEqual(len(restored), len(vector))
        for original, recovered in zip(vector, restored):
            self.assertAlmostEqual(original, recovered, places=5)

    def test_cosine_similarity(self) -> None:
        self.assertAlmostEqual(cosine_similarity([1, 0], [1, 0]), 1.0)
        self.assertAlmostEqual(cosine_similarity([1, 0], [0, 1]), 0.0)
        self.assertAlmostEqual(cosine_similarity([], []), 0.0)


class ManagerFallbackTests(unittest.TestCase):
    def test_no_key_falls_back_to_local(self) -> None:
        manager = EmbeddingManager(api_key="")
        result = manager.embed(["测试"])[0]
        self.assertFalse(result.remote)
        self.assertEqual(manager.model_name, manager.local.model)
        self.assertFalse(manager.remote_ok)

    def test_remote_failure_degrades_to_local(self) -> None:
        class BrokenRemote:
            model = "broken"
            available = True

            def embed(self, texts):
                from model.embedding_client import EmbeddingResult

                return [
                    EmbeddingResult(vector=[], model=self.model, remote=True,
                                    fallback=True, error="503")
                    for _ in texts
                ]

        manager = EmbeddingManager(api_key="dummy", base_url="http://x", model="m")
        manager.remote = BrokenRemote()  # type: ignore[assignment]
        manager._remote_healthy = True
        result = manager.embed(["测试"])[0]
        self.assertFalse(manager.remote_ok, "远程失败后应熔断降级")
        self.assertTrue(result.vector, "降级后仍应产出本地向量")


class VectorRecallTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = SystemHarness()
        self.system = self.harness.system
        self.memory = self.system.memory
        self.memory.embeddings = SemanticFakeEmbedding()

    def tearDown(self) -> None:
        self.harness.close()

    def _reembed(self) -> None:
        """用测试嵌入重算全库向量（绕过真实 API）。"""
        rows = self.memory.db.query(
            "SELECT id, content FROM memories WHERE lifecycle != 'DELETED'"
        )
        results = self.memory.embeddings.embed([r["content"] for r in rows])
        for row, result in zip(rows, results):
            self.memory.db.execute(
                "INSERT INTO memory_vectors "
                "(id, memory_id, dim, vector, model, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(memory_id) DO UPDATE SET vector = excluded.vector",
                (
                    f"vec_test_{row['id'][-6:]}", row["id"], len(result.vector),
                    pack_vector(result.vector), result.model, "2026-01-01T00:00:00",
                ),
            )

    def test_write_stores_vector(self) -> None:
        memory = self.harness.write_memory("我最喜欢的颜色是粉色。")
        row = self.harness.db.query_one(
            "SELECT * FROM memory_vectors WHERE memory_id = ?", (memory.id,)
        )
        self.assertIsNotNone(row, "写入记忆应同步存储向量")
        self.assertEqual(row["model"], "fake-semantic-test")

    def test_embedding_releases_outer_write_guard_and_discard_after_deletion(self) -> None:
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        from unittest.mock import patch

        entered, release = Event(), Event()
        content = "synthetic blocked embedding"
        embed = self.memory.embeddings.embed

        def blocked(texts):
            if texts == [content]:
                entered.set()
                if not release.wait(5):
                    raise TimeoutError("test embedding was not released")
            return embed(texts)

        def write_guarded():
            with self.system.subject.important_write_guard() as allowed:
                self.assertTrue(allowed)
                with self.memory.db.transaction(immediate=True):
                    return self.harness.write_memory(content)

        def delete_during_embedding():
            row = self.memory.db.query_one("SELECT id FROM memories WHERE content=?", (content,))
            self.memory.delete(row["id"], reason="test", authorized_by="elysia")
            return row["id"]

        with patch.object(self.memory.embeddings, "embed", side_effect=blocked), ThreadPoolExecutor(2) as pool:
            writer = pool.submit(write_guarded)
            try:
                self.assertTrue(entered.wait(3))
                memory_id = pool.submit(delete_during_embedding).result(timeout=2)
            finally:
                release.set()
            self.assertEqual(writer.result(timeout=3).id, memory_id)
        self.assertIsNone(self.memory.db.query_one("SELECT 1 FROM memory_vectors WHERE memory_id=?", (memory_id,)))

    def test_outer_rollback_discards_pending_embeddings(self) -> None:
        from unittest.mock import patch

        with patch.object(self.memory.embeddings, "embed", wraps=self.memory.embeddings.embed) as embed:
            with self.assertRaisesRegex(RuntimeError, "abort"):
                with self.memory.db.transaction(immediate=True):
                    memory = self.harness.write_memory("synthetic rolled-back memory")
                    raise RuntimeError("abort")
            embed.assert_not_called()
        self.assertIsNone(self.memory.db.query_one("SELECT 1 FROM memories WHERE id=?", (memory.id,)))

    def test_memory_deleted_before_outer_commit_is_not_sent_for_embedding(self) -> None:
        from unittest.mock import patch

        with patch.object(self.memory.embeddings, "embed", wraps=self.memory.embeddings.embed) as embed:
            with self.memory.db.transaction(immediate=True):
                memory = self.harness.write_memory("synthetic deleted before commit")
                self.memory.delete(memory.id, reason="test", authorized_by="elysia")
            embed.assert_not_called()

    def test_semantic_bridge_recalls_without_lexical_overlap(self) -> None:
        self.harness.write_memory("我曾经养过一只名叫小白的猫。")
        self._reembed()
        # 查询「宠物」与记忆「猫」零词面重叠（无共有的 ≥2 字词），
        # 仅靠语义通道（fake 嵌入中 猫≈宠物）召回。
        results = self.memory.search("我以前养过什么宠物？", limit=5)
        self.assertTrue(results, "应至少返回候选")
        top_contents = [item.memory.content for item in results[:2]]
        self.assertTrue(
            any("小白的猫" in content for content in top_contents),
            f"语义桥接应把猫记忆排进前2：{top_contents}",
        )

    def test_search_works_without_vector_layer(self) -> None:
        # 关闭向量层后检索必须照常工作（纯词面降级）
        self.memory.embeddings = None
        self.harness.write_memory("我喜欢崩坏3的剧情设定。")
        results = self.memory.search("崩坏3剧情", limit=3)
        self.assertTrue(
            any("崩坏3" in item.memory.content for item in results)
        )

    def test_dim_mismatch_skips_vector_signal(self) -> None:
        """维度不匹配的向量必须视为「无信号」，不得用 0 稀释词面相关度。"""
        memory = self.harness.write_memory("我曾经养过一只名叫小白的猫。")
        # 写入一条与当前嵌入维度不一致（1024 维）的假向量，模拟换模型未回填
        self.memory.db.execute(
            "INSERT INTO memory_vectors (id, memory_id, dim, vector, model, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(memory_id) DO UPDATE SET "
            "dim = excluded.dim, vector = excluded.vector, model = excluded.model",
            ("vec_bad_dim", memory.id, 1024, pack_vector([0.1] * 1024),
             "wrong-model", "2026-01-01T00:00:00"),
        )
        # 当前 provider 是 128 维：维度不等 → 该记忆不应进入相似度映射
        sims = self.memory._vector_similarities("我以前养过什么宠物？")
        self.assertNotIn(memory.id, sims, "维度不匹配的向量不应产生相似度信号")
        # 检索仍照常返回（词面通道不受影响）
        results = self.memory.search("我以前养过什么宠物？", limit=5)
        self.assertTrue(
            any("小白的猫" in item.memory.content for item in results),
            "维度不匹配不应导致记忆被稀释出检索结果",
        )

    def test_delete_cleans_orphan_vectors(self) -> None:
        """删除记忆必须同步清理向量副本，不留孤儿行。"""
        memory = self.harness.write_memory("待删除的向量记忆。")
        row = self.harness.db.query_one(
            "SELECT COUNT(*) AS n FROM memory_vectors WHERE memory_id = ?",
            (memory.id,),
        )
        self.assertEqual(row["n"], 1)
        self.memory.delete(
            memory.id, reason="清理测试", authorized_by="elysia", force=True
        )
        row = self.harness.db.query_one(
            "SELECT COUNT(*) AS n FROM memory_vectors WHERE memory_id = ?",
            (memory.id,),
        )
        self.assertEqual(row["n"], 0, "删除后向量副本应被同步清理")

    def test_same_dimension_different_model_skips_vector_signal(self) -> None:
        memory = self.harness.write_memory("我喜欢在雨天读散文。")
        query = "雨天读书"
        self.assertIn(memory.id, self.memory._vector_similarities(query))
        self.memory.db.execute(
            "UPDATE memory_vectors SET model = ? WHERE memory_id = ?", ("old-model", memory.id),
        )
        self.assertNotIn(memory.id, self.memory._vector_similarities(query))
        self.assertEqual(self.memory.search(query, limit=1)[0].memory.id, memory.id)

    def test_backfill_does_not_overwrite_existing_vector_on_fallback(self) -> None:
        from scripts.backfill_vectors import backfill

        memory = self.harness.write_memory("我喜欢在雨天读散文。")
        previous = self.harness.db.query_one(
            "SELECT model, vector FROM memory_vectors WHERE memory_id = ?", (memory.id,),
        )
        embedder = EmbeddingManager(api_key="dummy", base_url="http://unused", model="new-model")
        from unittest.mock import Mock
        embedder.remote = Mock(available=True, embed=Mock(return_value=[]))
        embedder.remote.model = "new-model"
        self.memory.embeddings = embedder
        self.assertFalse(backfill(self.memory))
        self.assertFalse(backfill(self.memory))  # 熔断期间重跑，也不能回填成本地哈希。
        current = self.harness.db.query_one(
            "SELECT model, vector FROM memory_vectors WHERE memory_id = ?", (memory.id,),
        )
        self.assertEqual(tuple(previous), tuple(current))

    def test_vector_failure_does_not_block_write(self) -> None:
        """向量层故障不得阻断记忆写入主流程（事务内静默降级）。"""
        class BrokenEmbedding:
            model = "broken"

            def embed(self, texts):
                raise RuntimeError("embedding service down")

        self.memory.embeddings = BrokenEmbedding()
        memory = self.harness.write_memory("向量层故障时的记忆。")
        stored = self.harness.db.query_one(
            "SELECT lifecycle FROM memories WHERE id = ?", (memory.id,)
        )
        self.assertIsNotNone(stored, "向量故障后记忆本体必须仍写入成功")
        self.assertEqual(stored["lifecycle"], "ACTIVE")

    def test_vector_model_change_detected_by_backfill(self) -> None:
        self.harness.write_memory("旧向量记忆。")
        self._reembed()
        # 模拟更换嵌入模型：改写 model 字段后，回填判定应发现不一致
        self.memory.db.execute(
            "UPDATE memory_vectors SET model = 'old-model'"
        )
        row = self.harness.db.query_one(
            "SELECT COUNT(*) AS n FROM memory_vectors WHERE model != ?",
            (self.memory.embeddings.model,),
        )
        self.assertGreaterEqual(row["n"], 1, "换模型后应能识别需要回填的向量")


if __name__ == "__main__":
    unittest.main()
