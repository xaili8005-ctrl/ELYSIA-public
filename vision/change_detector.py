"""纯 Pillow 轻量本地画面变化检测（64-bit dHash + 32x32 灰度 MSE）。

用于在持续观察模式下过滤静止画面与微噪点，避免独显或云端 VLM 被无效唤醒。
"""
from __future__ import annotations

import io
from dataclasses import dataclass

from PIL import Image


@dataclass(frozen=True, slots=True)
class ChangeResult:
    changed: bool
    dhash_distance: int
    mse: float
    reason: str


def compute_dhash(img: Image.Image) -> int:
    """计算 64-bit 差异哈希（9x8 灰度图横向梯度）。"""
    small = img.convert("L").resize((9, 8), Image.Resampling.BILINEAR)
    pixels = list(small.get_flattened_data() if hasattr(small, "get_flattened_data") else small.getdata())
    bits = 0
    for row in range(8):
        offset = row * 9
        for col in range(8):
            bits = (bits << 1) | (1 if pixels[offset + col] > pixels[offset + col + 1] else 0)
    return bits


def compute_gray_32x32(img: Image.Image) -> list[int]:
    small = img.convert("L").resize((32, 32), Image.Resampling.BILINEAR)
    return list(small.get_flattened_data() if hasattr(small, "get_flattened_data") else small.getdata())


def hamming_distance(a: int, b: int) -> int:
    return (a ^ b).bit_count()


def compute_mse(a: list[int], b: list[int]) -> float:
    if not a or len(a) != len(b):
        return 0.0
    total = sum((x - y) * (x - y) for x, y in zip(a, b))
    return total / len(a)


class ChangeDetector:
    """双指标本地变化检测器：dHash 汉明距离 OR 灰度 MSE 超过阈值即判定为显著变化。"""

    def __init__(self, *, dhash_threshold: int = 6, mse_threshold: float = 180.0) -> None:
        self.dhash_threshold = max(1, dhash_threshold)
        self.mse_threshold = max(1.0, mse_threshold)
        self._last_hash: int | None = None
        self._last_gray: list[int] | None = None

    def reset(self) -> None:
        self._last_hash = None
        self._last_gray = None

    def evaluate(self, jpeg_bytes: bytes) -> ChangeResult:
        with Image.open(io.BytesIO(jpeg_bytes)) as img:
            current_hash = compute_dhash(img)
            current_gray = compute_gray_32x32(img)

        if self._last_hash is None or self._last_gray is None:
            self._last_hash = current_hash
            self._last_gray = current_gray
            return ChangeResult(changed=True, dhash_distance=64, mse=0.0, reason="initial_frame")

        dist = hamming_distance(self._last_hash, current_hash)
        mse = compute_mse(self._last_gray, current_gray)
        changed = dist >= self.dhash_threshold or mse >= self.mse_threshold
        if changed:
            self._last_hash = current_hash
            self._last_gray = current_gray
            reason = "dhash" if dist >= self.dhash_threshold else "mse"
        else:
            reason = "static"
        return ChangeResult(changed=changed, dhash_distance=dist, mse=round(mse, 2), reason=reason)
