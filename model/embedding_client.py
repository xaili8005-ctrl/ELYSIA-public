"""向量嵌入客户端：可插拔的向量检索能力（解决长期记忆召回的语义鸿沟）。

对应说明书：
- 第 30、31 节：模型接口层的统一适配与降级；
- 第 8 章 MFRS：检索公式 A=0.30Q+0.25F+0.20U+0.15I+0.10C 中的相关度
  由本模块提供的语义相似度与词面相关度混合而成（实现层，不改公式）。

设计要点：
1. DeepSeek 官方 API 不提供 embeddings 端点，因此远程嵌入走
   通用 OpenAI 兼容 /embeddings 协议（SiliconFlow bge-m3、智谱、
   OpenAI、本地推理服务等均可通过 base_url+model 配置接入）。
2. 未配置嵌入密钥或远程调用失败时，降级为本地字符 n-gram 哈希向量：
   零第三方依赖，确定性可复现，覆盖词面/语序/错别字鲁棒性，
   但不具备真正的同义词语义桥接能力（宠物↔猫）。
3. 向量以 float32 紧凑存入 SQLite（memory_vectors 表），
   检索时全量内存扫描 + 余弦相似度（当前库容量 <1e4 条，足够）。
"""
from __future__ import annotations

import hashlib
import http.client
import json
import math
import struct
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Sequence

from core.utils import keywords, tokenize
from model.usage import UsageUnavailable, attempt_scope, request_id


@dataclass(slots=True)
class EmbeddingResult:
    vector: list[float]
    model: str
    remote: bool
    fallback: bool = False
    error: str | None = None


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    """余弦相似度；零向量返回 0。"""
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a <= 0 or norm_b <= 0:
        return 0.0
    sim = dot / (norm_a * norm_b)
    return sim if math.isfinite(sim) else 0.0


def pack_vector(vector: Sequence[float]) -> bytes:
    """float32 紧凑序列化，供 SQLite BLOB 存储。"""
    return struct.pack(f"<{len(vector)}f", *vector)


def unpack_vector(blob: bytes) -> list[float]:
    count = len(blob) // 4
    return list(struct.unpack(f"<{count}f", blob[: count * 4]))


class LocalHashEmbedding:
    """本地字符 n-gram 哈希嵌入（零依赖降级实现）。

    将字符 bigram/unigram 经 hashing trick 投影到固定维度，
    L2 归一化。确定性、离线可用；不具备同义词语义能力。
    """

    provider = "local-hash"

    def __init__(self, dim: int = 256) -> None:
        self.dim = max(64, dim)
        self.model = f"local-hash-{self.dim}"

    def embed(self, texts: list[str]) -> list[EmbeddingResult]:
        results: list[EmbeddingResult] = []
        for text in texts:
            vec = [0.0] * self.dim
            tokens = tokenize(text or "")
            for token in tokens:
                for gram in self._grams(token):
                    index = int(hashlib.md5(gram.encode("utf-8")).hexdigest()[:8], 16)
                    vec[index % self.dim] += 1.0
            norm = math.sqrt(sum(x * x for x in vec))
            if norm > 0:
                vec = [x / norm for x in vec]
            results.append(
                EmbeddingResult(vector=vec, model=self.model, remote=False)
            )
        return results

    @staticmethod
    def _grams(token: str) -> list[str]:
        grams = [token]
        grams.extend(token[i: i + 2] for i in range(len(token) - 1))
        return grams


class OpenAICompatibleEmbedding:
    """OpenAI 兼容 /embeddings 适配器（标准库 urllib）。"""

    provider = "openai-compatible"

    def __init__(
        self,
        api_key: str,
        base_url: str,
        model: str,
        *,
        timeout: float = 20.0,
        max_retries: int = 1,
        batch_size: int = 16,
        usage_ledger=None,
    ) -> None:
        self.api_key = api_key.strip()
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self.max_retries = max(0, max_retries)
        self.batch_size = max(1, batch_size)
        self.usage_ledger = usage_ledger

    @property
    def available(self) -> bool:
        return bool(self.api_key)

    def embed(self, texts: list[str]) -> list[EmbeddingResult]:
        results: list[EmbeddingResult] = []
        # 分批请求，避免超长输入触发限流
        for start in range(0, len(texts), self.batch_size):
            batch = [
                (text or "")[:2000] for text in texts[start: start + self.batch_size]
            ]
            batch_results = self._embed_batch(batch)
            results.extend(batch_results)
        return results

    def _embed_batch(self, batch: list[str]) -> list[EmbeddingResult]:
        payload = json.dumps({
            "model": self.model,
            "input": batch,
            "encoding_format": "float",
        }).encode("utf-8")
        last_error = ""
        logical_request = request_id()
        for attempt in range(self.max_retries + 1):
            try:
                request = urllib.request.Request(
                    f"{self.base_url}/embeddings",
                    data=payload,
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {self.api_key}",
                    },
                    method="POST",
                )
                with attempt_scope(self.usage_ledger, logical_request, "embedding", "internal", "backend",
                                   self.provider, self.model) as meter:
                    with urllib.request.urlopen(request, timeout=self.timeout) as resp:
                        body = json.loads(resp.read().decode("utf-8"))
                    if meter:
                        meter.capture(body)
                    if not isinstance(body.get("data"), list):
                        raise ValueError("远程嵌入未返回向量列表")
                    items = sorted(body["data"], key=lambda d: d.get("index", 0))
                    vectors = [item.get("embedding", []) for item in items]
                while len(vectors) < len(batch):
                    vectors.append([])
                return [
                    EmbeddingResult(vector=vec, model=self.model, remote=True)
                    for vec in vectors
                ]
            except UsageUnavailable as exc:
                last_error = str(exc)
                break
            except (
                urllib.error.URLError,
                TimeoutError,
                KeyError,
                ValueError,
                OSError,
                http.client.HTTPException,
            ) as exc:
                # OSError 覆盖 ConnectionResetError/RemoteDisconnected，
                # HTTPException 覆盖 IncompleteRead 等传输中断。
                last_error = str(exc)
                if attempt < self.max_retries:
                    time.sleep(0.5 * (attempt + 1))
        return [
            EmbeddingResult(vector=[], model=self.model, remote=True,
                            fallback=True, error=last_error)
            for _ in batch
        ]


class EmbeddingManager:
    """嵌入统一入口：远程优先，失败或未配置时本地降级。

    - remote_ok：远程通道是否真正可用（配置了 Key 且最近调用成功过）；
    - 健康探测失败会熔断一段时间（cooldown），避免每次检索都打无效请求。
    """

    COOLDOWN_SECONDS = 300.0

    def __init__(
        self,
        api_key: str = "",
        base_url: str = "",
        model: str = "",
        *,
        dim: int = 256,
        timeout: float = 20.0,
        max_retries: int = 1,
        usage_ledger=None,
    ) -> None:
        self.remote: OpenAICompatibleEmbedding | None = None
        if api_key.strip():
            self.remote = OpenAICompatibleEmbedding(
                api_key, base_url, model,
                timeout=timeout, max_retries=max_retries,
                usage_ledger=usage_ledger,
            )
        self.local = LocalHashEmbedding(dim=dim)
        self._lock = threading.Lock()
        self._remote_healthy = self.remote is not None and self.remote.available
        self._cooldown_until = 0.0

    @property
    def remote_ok(self) -> bool:
        """当前是否具备真语义（远程）嵌入能力。"""
        with self._lock:
            return self.remote is not None and self._remote_healthy

    @property
    def model_name(self) -> str:
        return self.remote.model if self.remote_ok else self.local.model

    def _mark_unhealthy(self) -> None:
        with self._lock:
            self._remote_healthy = False
            self._cooldown_until = time.time() + self.COOLDOWN_SECONDS

    def _maybe_recover(self) -> None:
        with self._lock:
            if self.remote and not self._remote_healthy and time.time() >= self._cooldown_until:
                self._remote_healthy = self.remote.available

    def embed(self, texts: list[str]) -> list[EmbeddingResult]:
        if not texts:
            return []
        self._maybe_recover()
        if self.remote_ok and self.remote:
            results = self.remote.embed(texts)
            if results and not any(r.fallback for r in results):
                return results
            # 远程失败 → 熔断并降级本地
            self._mark_unhealthy()
        return self.local.embed(texts)
