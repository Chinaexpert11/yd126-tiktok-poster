"""只读：抓 TikTok Studio 线上作品列表，落盘 logs/_online_dump.json，用于反证某条 id 在线上。

用法: python _online_dump.py
"""
import json
import sys

import sys as _sys
from pathlib import Path

_sys.path.insert(0, str(Path(__file__).resolve().parent))

from src.config import load, path_in  # noqa: E402
from src.pipeline import setup_logging  # noqa: E402
from src.publishers.web import TikTokWebPublisher  # noqa: E402
from check_tiktok_codes import deep_collect, DUMP_JS  # noqa: E402

cfg = load()
log = setup_logging(cfg)
cfg.browser_sessions.headless = True

pub = TikTokWebPublisher(cfg, log)
pub.start()
try:
    page = pub.page
    page.goto("https://www.tiktok.com/tiktokstudio/content", timeout=120000)
    page.wait_for_timeout(6000)
    rows = page.evaluate(DUMP_JS)
    data = deep_collect(page, log)
    if not data and rows:
        data = {r["url"]: r.get("text", "") for r in rows if r.get("url")}
    out = [{"url": u, "text": t} for u, t in data.items()]
    with open("logs/_online_dump.json", "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print("线上作品数:", len(out))
    ids = [a for a in sys.argv[1:]]
    for i in ids:
        hit = [o for o in out if i in o["url"]]
        print(i, "HIT(在线上列表)" if hit else "MISS")
finally:
    # WebPublisher 的生命周期方法叫 close()（stop() 不存在），
    # 写错会让收尾抛 AttributeError，浏览器上下文也无法正常关闭。
    pub.close()
