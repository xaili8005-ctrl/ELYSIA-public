"""密钥管理（说明书 14.7、32 节）。

密钥不写入代码，首次运行时生成并保存到本地密钥目录。
生产环境应改用操作系统密钥库/硬件密钥模块；此处为可运行的本地实现。
"""
from __future__ import annotations

import os
import secrets
from pathlib import Path


class KeyManager:
    def __init__(self, key_dir: Path) -> None:
        self.key_dir = Path(key_dir)
        self.key_dir.mkdir(parents=True, exist_ok=True)
        self._cache: dict[str, bytes] = {}

    def _path(self, name: str) -> Path:
        safe = "".join(ch for ch in name if ch.isalnum() or ch in "-_")
        return self.key_dir / f"{safe}.key"

    def get_key(self, name: str = "master") -> bytes:
        if name in self._cache:
            return self._cache[name]
        path = self._path(name)
        if path.exists():
            raw = bytes.fromhex(path.read_text(encoding="utf-8").strip())
        else:
            raw = secrets.token_bytes(32)
            path.write_text(raw.hex(), encoding="utf-8")
            try:
                os.chmod(path, 0o600)
            except OSError:
                # Windows 上 chmod 语义有限，通过目录访问控制补充。
                pass
        self._cache[name] = raw
        return raw

    def rotate(self, name: str = "master") -> bytes:
        raw = secrets.token_bytes(32)
        self._path(name).write_text(raw.hex(), encoding="utf-8")
        self._cache[name] = raw
        return raw
