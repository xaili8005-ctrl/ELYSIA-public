"""Local model-usage ledger. Stores accounting metadata, never request content."""

from __future__ import annotations

from contextlib import contextmanager
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import sqlite3
import time
import uuid


SCHEMA = """
CREATE TABLE IF NOT EXISTS model_attempts (
    id TEXT PRIMARY KEY, request_id TEXT NOT NULL, started_at REAL NOT NULL,
    feature TEXT NOT NULL, trigger TEXT NOT NULL, channel TEXT NOT NULL,
    provider TEXT NOT NULL, model TEXT NOT NULL, outcome TEXT NOT NULL,
    input_tokens INTEGER, output_tokens INTEGER, total_tokens INTEGER,
    cached_input_tokens INTEGER, latency_ms INTEGER,
    price_snapshot TEXT, estimated_cost TEXT, extra_kind TEXT
);
CREATE INDEX IF NOT EXISTS model_attempts_time ON model_attempts(started_at);
"""


class UsageUnavailable(RuntimeError):
    def __init__(self) -> None:
        super().__init__("模型用量账本不可用，无法可靠计量本次调用。")


# 任何单次模型请求都受超时约束，远短于此值；超过即视为进程中断遗留。
STALE_ATTEMPT_SECONDS = 300.0


def request_id() -> str:
    return uuid.uuid4().hex


def token_count(value):
    return value if type(value) is int and 0 <= value < 2**63 else None


def token_fields(usage):
    usage = usage if isinstance(usage, dict) else {}
    incoming = token_count(usage.get("prompt_tokens", usage.get("input_tokens")))
    outgoing = token_count(usage.get("completion_tokens", usage.get("output_tokens")))
    total = token_count(usage.get("total_tokens"))
    if total is None and incoming is not None and outgoing is not None:
        total = token_count(incoming + outgoing)
    details = usage.get("prompt_tokens_details", usage.get("input_tokens_details"))
    cached = token_count(usage.get("prompt_cache_hit_tokens"))
    if cached is None and isinstance(details, dict):
        cached = token_count(details.get("cached_tokens"))
    if incoming is not None and cached is not None and cached > incoming:
        cached = None
    return incoming, outgoing, total, cached


def cost_estimate(price, tokens):
    incoming, outgoing, _, cached = tokens
    if not price or incoming is None or outgoing is None:
        return None
    ordinary = Decimal(price["input_per_million"])
    if "cached_input_per_million" in price and cached is None and incoming:
        return None
    cached_rate = Decimal(price.get("cached_input_per_million", price["input_per_million"]))
    hit = cached or 0
    cost = ((incoming - hit) * ordinary + hit * cached_rate + outgoing * Decimal(price["output_per_million"]))
    return str(cost / 1_000_000)


class UsageLedger:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)

    def _write(self, sql, args):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(self.path, timeout=0.5)
            try:
                connection.executescript(SCHEMA)
                with connection:
                    connection.execute(sql, args)
            finally:
                connection.close()
        except (OSError, sqlite3.Error) as exc:
            raise UsageUnavailable() from exc

    def _price(self, provider, model):
        path = self.path.with_name("model-usage-prices.json")
        try:
            table = json.loads(path.read_text(encoding="utf-8-sig"))
            entry = table["models"][f"{provider}/{model}"]
            currency = table["currency"]
            if not isinstance(currency, str) or len(currency) != 3 or not currency.isascii() or not currency.isalpha():
                return None
            rate = {"currency": currency.upper()}
            for field in ("input_per_million", "output_per_million", "cached_input_per_million"):
                if field not in entry and field == "cached_input_per_million":
                    continue
                parsed = Decimal(str(entry[field]))
                if not parsed.is_finite() or parsed < 0 or parsed > 10**9:
                    return None
                rate[field] = str(parsed)
            return rate
        except (OSError, ValueError, TypeError, KeyError, InvalidOperation):
            return None

    def start(self, request, feature, trigger, channel, provider, model, *, extra_kind=None):
        attempt = UsageAttempt(self, request, feature, trigger, channel, provider, model, extra_kind)
        attempt.begin()
        return attempt

    def local(self, request, feature, trigger, channel, provider, model):
        self._write(
            "INSERT INTO model_attempts (id,request_id,started_at,feature,trigger,channel,provider,model,outcome) "
            "VALUES (?,?,?,?,?,?,?,?,'local')",
            (request_id(), request, time.time(), feature, trigger, channel, provider, model),
        )

    def close_pending(self, grace_seconds: float = STALE_ATTEMPT_SECONDS) -> int:
        """Mark attempts left pending by a dead process as interrupted (unknown usage)."""
        if not self.path.exists():
            return 0
        cutoff = time.time() - grace_seconds
        try:
            connection = sqlite3.connect(self.path, timeout=0.5)
            try:
                with connection:
                    cursor = connection.execute(
                        "UPDATE model_attempts SET outcome='interrupted' "
                        "WHERE outcome='pending' AND started_at<?", (cutoff,))
                    return cursor.rowcount
            finally:
                connection.close()
        except (OSError, sqlite3.Error):
            return 0


class UsageAttempt:
    def __init__(self, ledger, request, feature, trigger, channel, provider, model, extra_kind):
        self.ledger = ledger
        self.labels = (feature, trigger, channel, provider, model)
        self.request = request
        self.extra_kind = extra_kind
        self.price = ledger._price(provider, model)
        self.tokens = token_fields(None)
        self.id = None

    def begin(self):
        self.ledger.close_pending()
        self.id = request_id()
        self.started = time.perf_counter()
        self.ledger._write(
            "INSERT INTO model_attempts (id,request_id,started_at,feature,trigger,channel,provider,model,outcome,"
            "price_snapshot,extra_kind) VALUES (?,?,?,?,?,?,?,?,'pending',?,?)",
            (self.id, self.request, time.time(), *self.labels,
             json.dumps(self.price) if self.price else None, self.extra_kind),
        )

    def capture(self, payload):
        self.tokens = token_fields(payload.get("usage") if isinstance(payload, dict) else None)

    def finish(self, outcome):
        self.ledger._write(
            "UPDATE model_attempts SET outcome=?,input_tokens=?,output_tokens=?,total_tokens=?,cached_input_tokens=?,"
            "latency_ms=?,estimated_cost=? WHERE id=?",
            (outcome, *self.tokens, round((time.perf_counter() - self.started) * 1000),
             cost_estimate(self.price, self.tokens), self.id),
        )

    def next_transport(self):
        self.finish("failed")
        self.tokens = token_fields(None)
        self.begin()


def ledger_for_data(data_dir):
    return UsageLedger(Path(data_dir) / "model-usage.sqlite3")


@contextmanager
def attempt_scope(ledger, request, feature, trigger, channel, provider, model, *, extra_kind=None):
    attempt = ledger.start(request, feature, trigger, channel, provider, model,
                           extra_kind=extra_kind) if ledger else None
    try:
        yield attempt
    except Exception:
        if attempt is not None:
            attempt.finish("failed")
        raise
    else:
        if attempt is not None:
            attempt.finish("ok")
