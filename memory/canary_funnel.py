"""Versioned, content-free measurements for the all-off and M02-only canary."""
from collections import Counter
from functools import lru_cache
from hashlib import sha256
import hmac
import json
from pathlib import Path
import re
import subprocess


@lru_cache(maxsize=1)
def code_commit_sha() -> str | None:
    """Resolve once for this process, independent of later checkout changes."""
    try:
        output = subprocess.check_output(
            ["git", "rev-parse", "--verify", "HEAD"],
            cwd=Path(__file__).resolve().parents[1],
            stderr=subprocess.DEVNULL, timeout=2, text=True,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return output if re.fullmatch(r"[0-9a-f]{40}", output) else None


def _digest(key: bytes, domain: bytes, value: bytes) -> str:
    return hmac.new(key, domain + b"\x00" + value, sha256).hexdigest()


def new_turn(context, key: bytes, commit: str, group: str) -> dict:
    request = context.request
    session = request.conversation_id.encode("utf-8")
    turn = request.message_id.encode("utf-8")
    active_history = any(item.role == "user" for item in context.history)
    first_turn = not active_history
    if first_turn and context.history_truncated:
        first_turn = None
    return {
        "turn_id": _digest(key, b"turn", session + b"\x00" + turn),
        "session_hash": _digest(key, b"session", session),
        "code_commit_sha": commit,
        "canary_group": group,
        "first_turn": first_turn,
        "scene": {"scene_domain": None, "route": "bypassed"},
        "authorization": {
            "gate": "not_entered", "candidate_count": None, "permission_excluded": None,
            "dream_excluded": None, "dream_candidates": None, "group_candidate_count": None,
        },
        "recall": {"hit_count": 0, "elapsed_ms": None, "status": "not_entered", "vector_status": "not_entered"},
        "evidence": {"adopted_count": 0, "excluded_reasons": {}},
        "reply": {"model_called": False, "prompt_hash": None, "memory_context_admitted": False,
                  "memory_use_marker": "not_measured"},
    }


def capture_prompt(turn: dict, key: bytes, messages, memory_context: bool) -> None:
    raw = json.dumps(messages, ensure_ascii=False).encode("utf-8")
    turn["reply"].update(model_called=True, prompt_hash=_digest(key, b"prompt", raw),
                         memory_context_admitted=memory_context)


def capture_result(turn: dict, result, reply: str) -> None:
    memory_ids = {item["id"] for item in result.memories}
    accepted = [item for item in result.evidences if item.reference in memory_ids]
    turn["recall"]["hit_count"] = len(memory_ids)
    rejected = Counter(item["evidence_status"] for item in result.memories
                       if item.get("evidence_status") not in {None, "accepted"})
    turn["evidence"] = {"adopted_count": len({item.reference for item in accepted}),
                        "excluded_reasons": dict(rejected)}
    if turn["reply"]["model_called"]:
        literal_hit = any(len(item.claim.strip()) >= 8 and item.claim.strip() in reply for item in accepted)
        turn["reply"]["memory_use_marker"] = "literal_evidence_match" if literal_hit else "unconfirmed"
