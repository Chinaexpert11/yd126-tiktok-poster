#!/usr/bin/env python
"""把已发布完的素材手动归档（写 videos 表 + 挪到 published）。

publish_pending.py 补发成功后不会归档 —— 不归档会导致：
  1) verify_daily 在 videos 表里查不到 → 假报失败；
  2) 明天 uid_seen 拦不住 → 有重复发布风险。
所以补发完必须手动跑一次本脚本。

用法：
    python _archive_uid.py task422982 [task422981 ...]
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from src.config import load, path_in  # noqa: E402
from src.model import VideoItem  # noqa: E402
from src.pipeline import Pipeline  # noqa: E402
from src.sidecar import promo_maps, read_sidecar  # noqa: E402

VIDEO_SUFFIX = {".mp4", ".mov", ".m4v", ".webm", ".avi", ".mkv", ".flv"}


def main() -> int:
    uids = [a for a in sys.argv[1:] if not a.startswith("--")]
    if not uids:
        print(__doc__)
        return 2

    cfg = load()
    p = Pipeline(cfg)
    processed = path_in(cfg, cfg.storage.get("processed_dir", "data/processed"))

    for uid in uids:
        # 优先用预处理产物 xxx_norm.mp4（发布时用的就是它），其次原始 taskX.mp4
        cand = None
        if processed.exists():
            for f in sorted(processed.glob("*")):
                if f.is_file() and f.suffix.lower() in VIDEO_SUFFIX:
                    m = read_sidecar(f)
                    if (m.get("source_id") or "").strip() == uid:
                        cand = f
                        break
        if cand is None:
            d = path_in(cfg, cfg.storage.get("download_dir", "data/downloads"))
            # 源站按集拆出的素材，磁盘文件名是 taskXXXX_epN.mp4，台账 uid 却是
            # taskXXXX#epN（补发通道直接用 downloads 文件，processed 里往往没有
            # 带 source_id 的旁车）。两种写法都要试，否则归档失败 → 下轮重复发。
            for name in (f"{uid}.mp4", f"{uid.replace('#', '_')}.mp4"):
                f = d / name
                if f.exists():
                    cand = f
                    break
        if cand is None:
            print(f"❌ {uid}: 找不到视频文件")
            continue

        meta = read_sidecar(cand)
        plinks, ptexts = promo_maps(meta)
        item = VideoItem(
            uid=uid,
            title=(meta.get("title") or "").strip() or cand.stem,
            path=cand,
            description=(meta.get("promo_text") or "").strip(),
            source_url=(meta.get("promo_link") or "").strip() or (meta.get("page_url") or ""),
            hashtags=list(cfg.publish.get("hashtags", [])),
            size_bytes=cand.stat().st_size,
            promo_links=plinks,
            promo_texts=ptexts,
        )
        p.archive(item)
        print(f"✅ {uid} 已归档 → {item.path}")

    # 确认真的写进 videos 表
    import sqlite3
    c = sqlite3.connect(str(path_in(cfg, cfg.storage.get("state_db", "data/state.db"))))
    for uid in uids:
        row = c.execute("select uid,title,local_path from videos where uid=?", (uid,)).fetchone()
        print("   videos 表:", row if row else f"❌ {uid} 仍未入库")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
