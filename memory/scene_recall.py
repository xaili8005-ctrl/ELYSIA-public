"""Permission-filtered scene retrieval within a single time budget."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from dataclasses import dataclass
from queue import Empty, Queue
from threading import BoundedSemaphore, Event
from time import monotonic

DOMAINS = {
    "project": ("项目", "工程", "接口", "数据库", "部署", "排期", "流水线", "告警", "迁移"),
    "daily": ("日常", "早餐", "饮食", "作息", "锻炼"),
    "shared": ("共同", "一起", "纪念", "合影", "约定"),
}

def scene_for(query):
    for domain, hints in DOMAINS.items():
        if query.startswith((domain + ":", hints[0] + "：")):
            return domain, query.split(":" if query.startswith(domain + ":") else "：", 1)[1].strip()
    for domain, hints in DOMAINS.items():
        if any(hint in query for hint in hints):
            return domain, query
    return "daily", query

class BudgetExpired(RuntimeError):
    pass


@dataclass(frozen=True)
class SceneResult:
    hits: tuple
    levels: dict
    status: str
    scene_domain: str
    elapsed_ms: float
    fallback_reason: str | None
    allowed_ids: tuple

    def metadata(self):
        return {"status": self.status, "scene_domain": self.scene_domain,
                "elapsed_ms": round(self.elapsed_ms, 3), "fallback_reason": self.fallback_reason,
                "truncated_by_budget": self.status == "timeout"}

class SceneRecall:
    def __init__(self, memory, msm, *, budget=0.3, content_limit=6000):
        self.memory = memory
        self.db = memory.db
        self.msm = msm
        self.budget = budget
        self.content_limit = content_limit
        self.hybrid = True
        self.pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="scene-recall")
        self._slots = BoundedSemaphore(16)

    def close(self):
        self.pool.shutdown(wait=True, cancel_futures=True)

    def _submit(self, action, *args):
        if not self._slots.acquire(blocking=False):
            raise BudgetExpired
        try:
            future = self.pool.submit(action, *args)
        except BaseException:
            self._slots.release()
            raise
        future.add_done_callback(lambda _: self._slots.release())
        return future

    def authorize(self, requester, consent_id, memory_id):
        return self.msm.validate_consent(consent_id, memory_id)[0]

    def permission_queue(self, requester, domain, output, cancelled):
        try:
            rows = self.db.query(
                "SELECT m.id, p.consent_id, p.granted_level FROM memories m "
                "JOIN memory_permissions p ON EXISTS "
                "(SELECT 1 FROM json_each(p.allowed_ids) v WHERE v.value=m.id) "
                "JOIN memory_access_requests a ON a.request_id=p.request_id "
                "WHERE m.subject_id=? AND m.scene_domain=? AND a.requester=? AND a.requester_kind='user' "
                "AND p.scope='content' AND p.granted_level IN ('A2','A3','A4') "
                "AND m.lifecycle NOT IN ('ARCHIVED','DELETED') AND m.source_type!='DREAM' "
                "AND m.privacy_level NOT IN ('D2','D3') AND m.mem_type!='personality' "
                "AND m.protection_level NOT IN ('protected','core') "
                "AND NOT EXISTS (SELECT 1 FROM json_each(m.tags) "
                "WHERE value IN ('scope:group_learning','context:retracted')) "
                "ORDER BY m.rowid, p.issued_at DESC",
                (self.memory.subject_id, domain, requester),
            )
            approved = set()
            for row in rows:
                key = row["id"]
                if cancelled.is_set():
                    break
                if key not in approved and self.authorize(requester, row["consent_id"], key):
                    if cancelled.is_set():
                        break
                    approved.add(key)
                    output.put((key, row["granted_level"], row["consent_id"]))
        except Exception:
            output.put("permission_error")
        finally:
            output.put(None)

    def _still_allowed(self, hit, domain, requester, grants):
        try:
            current = self.memory.get(hit.memory.id)
        except KeyError:
            return False
        return (
            current.version == hit.memory.version
            and current.scene_domain == domain
            and current.lifecycle not in {"ARCHIVED", "DELETED"}
            and current.source_type != "DREAM"
            and current.privacy_level not in {"D2", "D3"}
            and not current.protected
            and not current.is_group_learning
            and "context:retracted" not in current.tags
            and self.authorize(requester, grants[current.id][1], current.id)
        )

    def retrieve(self, query, requester, limit):
        started = monotonic()
        deadline = started + self.budget
        reserve = min(0.025, self.budget / 4)
        domain, terms = scene_for(query)
        progress = Queue()
        cancelled = Event()
        try:
            authorizer = self._submit(self.permission_queue, requester, domain, progress, cancelled)
        except BudgetExpired:
            return SceneResult((), {}, "timeout", domain, 0, "retrieval_busy", ())
        grants = {}
        status = None
        reason = None
        while True:
            wait = deadline - reserve - monotonic()
            if wait <= 0:
                status, reason = "timeout", "authorization_deadline"
                break
            try:
                message = progress.get(timeout=wait)
            except Empty:
                status, reason = "timeout", "authorization_deadline"
                break
            if monotonic() >= deadline:
                status, reason = 'timeout', 'authorization_deadline'
                break
            if message is None:
                break
            if message == "permission_error":
                status, reason = "degraded", "permission_unavailable"
                break
            key, level, consent_id = message
            grants[key] = (level, consent_id)
        cancelled.set()
        authorizer.cancel()
        permitted = list(grants)

        def lexical_or_hybrid(vector_scores):
            hits = self.memory.search(
                terms, limit=limit, allowed_memory_ids=permitted,
                vector_scores=vector_scores, record_access=False, rerank=False,
            )
            # Ranking can overlap a revocation or archive. Recheck before reporting a hit.
            with self.db.locked():
                return tuple(hit for hit in hits if self._still_allowed(hit, domain, requester, grants))

        def submit_timed(action, *args, **kwargs):
            def stamped():
                result = action(*args, **kwargs)
                return monotonic(), result
            return self._submit(stamped)

        def within_budget(future):
            try:
                completed, result = future.result(timeout=max(0.0, deadline - monotonic()))
            except TimeoutError:
                if future.done():
                    completed, result = future.result()
                else:
                    future.cancel()
                    raise BudgetExpired from None
            if completed > deadline:
                raise BudgetExpired
            return result

        hits = ()
        lexical = None
        if permitted:
            try:
                lexical = submit_timed(lexical_or_hybrid, {})
            except BudgetExpired:
                status, reason = "timeout", "retrieval_busy"
        use_vector = permitted and status is None and self.hybrid and self.memory.embeddings is not None
        if use_vector:
            try:
                vectors = submit_timed(self.memory._vector_similarities, terms,
                                       memory_ids=permitted, propagate_error=True)
                scores = within_budget(vectors)
                hits = within_budget(submit_timed(lexical_or_hybrid, scores))
            except BudgetExpired:
                status, reason = "timeout", "retrieval_deadline"
            except Exception:
                status, reason = "degraded", "vector_unavailable"
        if lexical is not None and (not use_vector or status is not None):
            try:
                hits = within_budget(lexical)
            except BudgetExpired:
                status, reason = "timeout", "retrieval_deadline"
            except Exception:
                if status != "timeout":
                    status, reason = "degraded", "lexical_unavailable"
        bounded = []
        remaining = self.content_limit
        for hit in hits:
            size = len(hit.memory.content)
            if size > remaining:
                break
            remaining -= size
            bounded.append(hit)
        return SceneResult(tuple(bounded), {hit.memory.id: grants[hit.memory.id][0] for hit in bounded},
                           status or ("ok" if bounded else "empty"), domain,
                           (monotonic() - started) * 1000, reason, tuple(permitted))
