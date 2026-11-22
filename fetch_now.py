#!/usr/bin/env python
"""立刻用夸克打开源站 → 等你登录 → 抓素材 → 下载。

    python fetch_now.py            # 最多抓 3 个
    python fetch_now.py 5          # 最多抓 5 个

登录一次后会话长期保存，之后定时任务就不用再登录了。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from src.config import load, path_in  # noqa: E402
from src.pipeline import setup_logging  # noqa: E402
from src.sidecar import write_sidecar  # noqa: E402
from src.yd126 import Yd126Client  # noqa: E402


def main() -> int:
    limit = int(sys.argv[1]) if len(sys.argv) > 1 else 3

    cfg = load()
    log = setup_logging(cfg)
    # 手动这一轮：可见浏览器 + 等人登录
    cfg.source.browser_headless = False
    cfg.source.interactive_login = True
    cfg.source.login_wait_minutes = 15

    cfg.run.dry_run = True          # 只抓+下载，本脚本不发布
    cfg.publish.mode = "browser"

    log.info("浏览器：%s", getattr(cfg.source, "browser", "chromium"))
    log.info("会话目录：%s", path_in(cfg, cfg.source.session_dir))

    with Yd126Client(cfg, log) as c:
        if not c.ensure_login(wait_minutes=15):
            log.error("源站登录失败/超时，没有素材可抓")
            return 1
        mats = c.collect_materials(limit=limit)
        if not mats:
            log.warning("没有抓到任何素材（页面上可能确实还没有可下载的视频）")
            return 2
        ok = []
        for m in mats:
            dest = path_in(cfg, cfg.storage.download_dir) / f"{m['source_id']}.mp4"
            try:
                c.download(m["video_url"], dest, referer=m.get("page_url", ""))
                # 下载时立刻落盘旁车元数据（剧名 + 推广链接 + 推广文案）。
                # 没有它，之后无论走哪条通道发布，内容里都不会有你的推广链接。
                write_sidecar(dest, m)
                ok.append((str(dest), m.get("promo_link") or ""))
            except Exception as e:  # noqa: BLE001
                log.warning("下载失败 %s：%s", m.get("video_url"), e)

    print("\n=== 下载完成 ===")
    for p, link in ok:
        print("  " + p)
        print("     推广链接：" + (link or "⚠️ 无（这个任务页面没给链接，发了也没分成）"))
    print(f"共 {len(ok)} 个，已存入 {path_in(cfg, cfg.storage.download_dir)}")
    print("\n下一步：确认这些视频没问题后，跑 python run_daily.py 发布（先 --dry-run）")
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
