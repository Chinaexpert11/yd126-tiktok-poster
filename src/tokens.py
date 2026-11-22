"""令牌缓存：把有时效的 access_token 连同到期时间落到 data/tokens.json。

主要给 TikTok 用 —— 它的 access_token 只有 24 小时，
不做自动续期的话，定时任务第二天必然全线失败。
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

_LOCK = threading.Lock()


class TokenCache:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _load(self) -> dict:
        if not self.path.exists():
            return {}
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return {}

    def _save(self, data: dict) -> None:
        self.path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    def get(self, key: str) -> tuple[str, float]:
        """返回 (token, expires_at_epoch)。不存在则 ('', 0)。"""
        with _LOCK:
            d = self._load().get(key, {})
            return d.get("access_token", ""), float(d.get("expires_at", 0))

    def put(self, key: str, token: str, expires_in: int, extra: dict | None = None) -> None:
        with _LOCK:
            data = self._load()
            rec = data.get(key, {})
            rec.update({
                "access_token": token,
                # 提前 5 分钟判定过期，留出刷新窗口
                "expires_at": time.time() + max(int(expires_in) - 300, 60),
                "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            })
            if extra:
                rec.update(extra)
            data[key] = rec
            self._save(data)

    def valid(self, key: str) -> str:
        tok, exp = self.get(key)
        return tok if tok and time.time() < exp else ""
