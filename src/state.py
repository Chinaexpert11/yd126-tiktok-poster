"""SQLite 去重与发布台账。

两张表：
  videos    — 素材（来源 id、本地文件、hash）
  publishes — 每个 (素材, 平台) 的发布状态，保证重试不重复发
"""
from __future__ import annotations

import hashlib
import sqlite3
from datetime import datetime
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS videos (
  uid          TEXT PRIMARY KEY,
  source_url   TEXT,
  title        TEXT,
  local_path   TEXT,
  file_hash    TEXT,
  size_bytes   INTEGER,
  created_at   TEXT
);
CREATE TABLE IF NOT EXISTS publishes (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  video_uid    TEXT NOT NULL,
  platform     TEXT NOT NULL,
  status       TEXT NOT NULL,      -- pending | success | failed | skipped
  post_id      TEXT,
  post_url     TEXT,
  error        TEXT,
  updated_at   TEXT,
  UNIQUE(video_uid, platform)
);
CREATE INDEX IF NOT EXISTS idx_pub_status ON publishes(status);
"""


class Store:
    def __init__(self, db_path: Path):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(db_path))
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    # ---------- videos ----------
    @staticmethod
    def file_hash(path: Path, chunk: int = 1 << 20) -> str:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for b in iter(lambda: f.read(chunk), b""):
                h.update(b)
        return h.hexdigest()[:32]

    def add_video(self, uid: str, source_url: str, title: str,
                  local_path: str, size_bytes: int, file_hash: str) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO videos VALUES (?,?,?,?,?,?,?)",
            (uid, source_url, title, local_path, file_hash, size_bytes,
             datetime.now().isoformat(timespec="seconds")),
        )
        self.conn.commit()

    def hash_seen(self, file_hash: str) -> bool:
        cur = self.conn.execute("SELECT 1 FROM videos WHERE file_hash=? LIMIT 1", (file_hash,))
        return cur.fetchone() is not None

    def uid_seen(self, uid: str) -> bool:
        cur = self.conn.execute("SELECT 1 FROM videos WHERE uid=? LIMIT 1", (uid,))
        return cur.fetchone() is not None

    def get_video(self, uid: str):
        cur = self.conn.execute("SELECT * FROM videos WHERE uid=?", (uid,))
        return cur.fetchone()

    # ---------- publishes ----------
    def publish_done(self, video_uid: str, platform: str) -> bool:
        cur = self.conn.execute(
            "SELECT 1 FROM publishes WHERE video_uid=? AND platform=? AND status='success'",
            (video_uid, platform),
        )
        return cur.fetchone() is not None

    def mark(self, video_uid: str, platform: str, status: str,
             post_id: str = "", post_url: str = "", error: str = "") -> None:
        self.conn.execute(
            """INSERT INTO publishes (video_uid, platform, status, post_id, post_url, error, updated_at)
               VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(video_uid, platform) DO UPDATE SET
                 status=excluded.status, post_id=excluded.post_id,
                 post_url=excluded.post_url, error=excluded.error,
                 updated_at=excluded.updated_at""",
            (video_uid, platform, status, post_id, post_url, error,
             datetime.now().isoformat(timespec="seconds")),
        )
        self.conn.commit()

    def enrich_post(self, video_uid: str, platform: str,
                    post_id: str, post_url: str) -> bool:
        """把后来解析出来的真实 post_id/post_url **补写**进 publishes。

        ⚠️ 只填空、绝不清空：`mark()` 的 ON CONFLICT 分支会用 excluded 值整体覆盖，
        拿空串去 mark 会把已有的 post_id 擦掉。所以这里用显式 UPDATE + 空值守卫。
        背景：TikTok 发布后只跳 Studio 通用页，`_upload` 拿不到视频 id，
        真实链接是 `comment_on` 里 `_resolve_posted_video_url` 解析出来的 ——
        不落库的话，补发/审计脚本永远找不到这些视频（2026-10-12 实测 7 条）。
        """
        if not (post_id or "").strip():
            return False
        cur = self.conn.execute(
            """UPDATE publishes SET post_id=?, post_url=?, updated_at=?
               WHERE video_uid=? AND platform=? AND status='success'
                 AND (post_id IS NULL OR post_id='')""",
            (post_id.strip(), (post_url or "").strip(),
             datetime.now().isoformat(timespec="seconds"), video_uid, platform),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def stats(self) -> dict:
        out = {}
        for row in self.conn.execute(
            "SELECT platform, status, COUNT(*) c FROM publishes GROUP BY platform, status"
        ):
            out.setdefault(row["platform"], {})[row["status"]] = row["c"]
        cur = self.conn.execute("SELECT COUNT(*) c FROM videos")
        out["_videos"] = cur.fetchone()["c"]
        return out

    def close(self):
        self.conn.close()
