"""黑匣事件哈希链（说明书 15.3）。

每个事件包含 prev_hash 与 event_hash，形成追加式链。
检查点对整个链尾做 HMAC 签名，用于检测重写与截断。
"""
from __future__ import annotations

import hashlib
import hmac

from core.utils import canonical_json

GENESIS_HASH = "0" * 64


def compute_event_hash(
    prev_hash: str,
    event_id: str,
    event_type: str,
    actor: str,
    payload_hash: str,
    created_at: str,
    rule_version: str,
) -> str:
    payload = canonical_json(
        {
            "prev_hash": prev_hash,
            "event_id": event_id,
            "event_type": event_type,
            "actor": actor,
            "payload_hash": payload_hash,
            "created_at": created_at,
            "rule_version": rule_version,
        }
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def checkpoint_signature(key: bytes, seq: int, chain_hash: str) -> str:
    message = f"{seq}:{chain_hash}".encode("utf-8")
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def verify_signature(key: bytes, seq: int, chain_hash: str, signature: str) -> bool:
    return hmac.compare_digest(checkpoint_signature(key, seq, chain_hash), signature)
