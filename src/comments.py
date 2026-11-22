"""评论台账：记录「哪条视频已经在评论区放过推广链接」。

为什么单独一个文件而不是写进 state.db：
  · 评论是**发布成功之后的附加动作**，失败不该影响发布台账的语义
    （publishes.status 只表示「视频发出去没有」）；
  · 历史约 100 条视频要补评论，需要一个能断点续跑、能一眼看出进度的清单；
  · 加表要改 state.db 结构，风险比加一个 json 大得多。

结构：
    {
      "youtube:Q3VMQZCXtok": {"uid": "task380553", "at": "...", "ok": true, "pinned": true},
      "tiktok:7695495213023808788": {...}
    }
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path


class CommentLedger:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.data: dict[str, dict] = {}
        self._load()

    def _load(self):
        try:
            if self.path.exists():
                d = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(d, dict):
                    self.data = d
        except Exception:  # noqa: BLE001
            self.data = {}

    @staticmethod
    def key(platform: str, post_id: str) -> str:
        return f"{(platform or '').strip().lower()}:{(post_id or '').strip()}"

    def has(self, platform: str, post_id: str) -> bool:
        rec = self.data.get(self.key(platform, post_id)) or {}
        return bool(rec.get("ok"))

    def get(self, platform: str, post_id: str) -> dict:
        return self.data.get(self.key(platform, post_id)) or {}

    def mark(self, platform: str, post_id: str, uid: str, ok: bool,
             pinned: bool = False, note: str = ""):
        k = self.key(platform, post_id)
        if not k.strip(":"):
            return
        self.data[k] = {
            "uid": uid,
            "at": datetime.now().isoformat(timespec="seconds"),
            "ok": bool(ok),
            "pinned": bool(pinned),
            "note": note[:200],
        }

    def save(self):
        """落盘。

        ⚠️⚠️ **必须「读-改-写」，绝不能整字典直接覆盖。**
        实测 2026-10-12 的血案：发布器（`web.py`）和补发脚本
        （`backfill_comments.py`）**各持有一个 CommentLedger 实例**，
        两边都往同一个 json 写**整字典**。于是：
          · 发布器写「成功」 → 文件更新；
          · 外层脚本随后写自己那份「失败」 → 用它启动时的旧快照
            整字典覆盖 → 发布器刚写的成功记录**全部被抹掉**。
        TikTok 那一轮 16 条已线上复核通过的评论就这样人间蒸发
        （幸好评论本身发在平台上了，靠幂等检查才没重发）。

        改法：先读盘上最新内容 → 用自己这份 merge（自己的键优先）→
        写临时文件再原子 rename。
        """
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            disk: dict = {}
            try:
                if self.path.exists():
                    d = json.loads(self.path.read_text(encoding="utf-8"))
                    if isinstance(d, dict):
                        disk = d
            except Exception:  # noqa: BLE001
                disk = {}
            merged = dict(disk)
            merged.update(self.data)      # 自己这份的键优先
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            tmp.write_text(json.dumps(merged, ensure_ascii=False, indent=2),
                           encoding="utf-8")
            tmp.replace(self.path)        # 原子替换，避免写一半的脏文件
        except Exception:  # noqa: BLE001
            pass

    def __len__(self):
        return len(self.data)
