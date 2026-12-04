"""字段级加密与完整性校验。

说明：为保证零第三方依赖可直接运行，这里使用
HMAC-SHA256 + SHA256 计数器密钥流做占位实现。
它提供加密与防篡改能力，但不等于生产级 AES-GCM；
正式部署应替换为 cryptography 的 AES-GCM 或操作系统密钥库。
"""
from __future__ import annotations

import hashlib
import hmac
import secrets

from core.utils import sha256_hex


class FieldCipher:
    VERSION = "dh1"

    def __init__(self, key: bytes) -> None:
        if not key:
            raise ValueError("加密密钥不能为空")
        self._key = key

    def _stream(self, nonce: bytes, length: int) -> bytes:
        output = bytearray()
        counter = 0
        while len(output) < length:
            block = hashlib.sha256(
                self._key + nonce + counter.to_bytes(8, "big")
            ).digest()
            output.extend(block)
            counter += 1
        return bytes(output[:length])

    def _mac(self, nonce: bytes, cipher: bytes) -> str:
        return hmac.new(self._key, nonce + cipher, hashlib.sha256).hexdigest()

    def encrypt(self, plaintext: str) -> str:
        data = plaintext.encode("utf-8")
        nonce = secrets.token_bytes(12)
        stream = self._stream(nonce, len(data))
        cipher = bytes(a ^ b for a, b in zip(data, stream))
        mac = self._mac(nonce, cipher)
        return f"{self.VERSION}:{nonce.hex()}:{cipher.hex()}:{mac}"

    def decrypt(self, token: str) -> str:
        try:
            version, nonce_hex, cipher_hex, mac = token.split(":", 3)
        except ValueError as exc:
            raise ValueError("密文格式无效") from exc
        if version != self.VERSION:
            raise ValueError("不支持的密文版本")
        nonce = bytes.fromhex(nonce_hex)
        cipher = bytes.fromhex(cipher_hex)
        if not hmac.compare_digest(self._mac(nonce, cipher), mac):
            raise ValueError("密文完整性校验失败")
        stream = self._stream(nonce, len(cipher))
        return bytes(a ^ b for a, b in zip(cipher, stream)).decode("utf-8")


def content_hash(text: str) -> str:
    return sha256_hex(text)
