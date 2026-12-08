"""Bounded, content-free M02 observations for explicitly approved private sessions."""
from collections import Counter
from contextlib import closing
from datetime import timedelta
import json
import logging
from pathlib import Path
from queue import Empty, Full, Queue
import sqlite3
from threading import Event, Thread
from time import monotonic
from uuid import uuid4

from core.utils import now
from memory.m02_freetext import FreeTextRecordInput, evaluate, extract
from memory.canary_funnel import new_turn

logger = logging.getLogger(__name__)
_MAX_INPUT = 4096
_MAX_DB_BYTES = 64 * 1024 * 1024
_RETENTION_DAYS = 7


class M02ShadowObserver:
    def __init__(self, audit_path, memory_path, conversations, owner_private, *,
                 parser_enabled=True, canary_identity=None):
        self.parser_enabled = parser_enabled
        self.canary_identity = canary_identity
        self.path = Path(audit_path)
        self.memory_path = Path(memory_path)
        self.conversations = frozenset(conversations)
        self.owner_private = owner_private
        self._queue = Queue(maxsize=32)
        self._stop = Event()
        self._warned = False
        self._worker = Thread(target=self._run, name="m02-shadow", daemon=True)
        self._worker.start()

    def _eligible(self, context):
        request = context.request
        session = request.conversation_id
        return (
            not self._stop.is_set() and session in self.conversations
            and (session == "default" or (session.startswith("qq:private:") and self.owner_private(session)))
            and request.message_id and context.reference_at and context.history_available
            and context.quoted_message is None and len(request.text) <= _MAX_INPUT
        )

    def begin_canary(self, context):
        if self.canary_identity and self._eligible(context):
            return new_turn(context, *self.canary_identity)
        return None

    def observe(self, context):
        if not self.parser_enabled or not self._eligible(context):
            return
        recent = tuple(item for item in context.history[-6:]
                       if item.role == "user" and not item.content_truncated
                       and item.quote_status is None and len(item.content) <= _MAX_INPUT)
        self._enqueue("m02", (context.request, context.reference_at, recent))

    def record_canary(self, turn):
        self._enqueue("funnel", turn)

    def _enqueue(self, category, data):
        try:
            self._queue.put_nowait((category, data))
        except Full:
            self._warn_once()

    def close(self):
        self._stop.set()
        self._worker.join(timeout=2)

    def _warn_once(self):
        if not self._warned:
            logger.warning("M02 shadow observation unavailable; samples dropped")
            self._warned = True

    def _run(self):
        prune_at = 0.0
        while not self._stop.is_set():
            if monotonic() >= prune_at:
                prune_at = monotonic() + 3600
                try:
                    if self.path.is_file():
                        self._record(None)
                except Exception:
                    self._warn_once()
            try:
                category, data = self._queue.get(timeout=0.1)
            except Empty:
                continue
            try:
                if category == "funnel":
                    self._record(None, data)
                else:
                    self._record(self._summarize(*data))
            except Exception:
                self._warn_once()
            finally:
                self._queue.task_done()

    @staticmethod
    def _summarize(request, timestamp, history):
        current = FreeTextRecordInput(request.message_id, request.text, "USER_PROVIDED",
                                      request.message_id, timestamp, timestamp)
        claims = extract(current)

        def resolve(record, claim):
            if record.source_ref and record.raw_text[claim.source_start:claim.source_end] == claim.source_text:
                return {"session": request.conversation_id}
            return None

        categories = Counter()
        sources = [current, *(FreeTextRecordInput(
            item.message_id, item.content, "USER_PROVIDED", item.message_id,
            item.created_at, item.created_at,
        ) for item in history)]
        for old in sources:
            categories.update(row["category"] for row in evaluate(old, current, resolve)["comparisons"])
        return {
            "parser_version": "d4-v1.3",
            "claims": len(claims),
            "modalities": Counter(claim.modality for claim in claims),
            "polarities": Counter(claim.polarity for claim in claims),
            "categories": categories,
        }

    def _record(self, stats, turn=None):
        if self.path.resolve() == self.memory_path.resolve() or (
            self.path.exists() and self.memory_path.exists() and self.path.samefile(self.memory_path)
        ):
            raise ValueError("M02 shadow store cannot share the memory database")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        stamp = now()
        with closing(sqlite3.connect(self.path, timeout=0.25)) as db:
            db.execute("PRAGMA journal_mode=MEMORY")
            db.execute("PRAGMA secure_delete=ON")
            page_size = db.execute("PRAGMA page_size").fetchone()[0]
            limit = _MAX_DB_BYTES // page_size
            if db.execute("PRAGMA page_count").fetchone()[0] > limit:
                raise sqlite3.DatabaseError("M02 shadow store is at capacity")
            db.execute(f"PRAGMA max_page_count={limit}")
            with db:
                db.execute(
                    "CREATE TABLE IF NOT EXISTS observations ("
                    "id TEXT PRIMARY KEY, recorded_at TEXT NOT NULL, metrics TEXT NOT NULL)"
                )
                db.execute("CREATE INDEX IF NOT EXISTS idx_observations_date ON observations(recorded_at)")
                cutoff = (stamp - timedelta(days=_RETENTION_DAYS)).isoformat()
                db.execute("DELETE FROM observations WHERE recorded_at < ?", (cutoff,))
                if turn is not None or db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='canary_turns'"
                ).fetchone():
                    db.execute(
                        "CREATE TABLE IF NOT EXISTS canary_turns ("
                        "turn_id TEXT NOT NULL, session_hash TEXT NOT NULL, code_commit_sha TEXT NOT NULL, "
                        "canary_group TEXT NOT NULL, recorded_at TEXT NOT NULL, metrics TEXT NOT NULL, "
                        "PRIMARY KEY(turn_id, canary_group, code_commit_sha))"
                    )
                    db.execute("CREATE INDEX IF NOT EXISTS idx_canary_turns_date ON canary_turns(recorded_at)")
                    db.execute("DELETE FROM canary_turns WHERE recorded_at < ?", (cutoff,))
            if turn is not None:
                keys = ("turn_id", "session_hash", "code_commit_sha", "canary_group")
                metrics = {key: value for key, value in turn.items() if key not in keys}
                with db:
                    db.execute("INSERT OR IGNORE INTO canary_turns VALUES (?,?,?,?,?,?)",
                               (*[turn[key] for key in keys], stamp.isoformat(),
                                json.dumps(metrics, sort_keys=True)))
            if stats is not None:
                with db:
                    db.execute("INSERT INTO observations VALUES (?,?,?)",
                               (uuid4().hex, stamp.isoformat(), json.dumps(stats, sort_keys=True)))
