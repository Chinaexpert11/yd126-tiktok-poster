"""只发一条：把 inbox 里指定素材走**真实**发布逻辑发到 YouTube（用于验证上传器修复）。

    python publish_one.py task351397

不走台账（不会 mark/archive），所以可以反复试，也不会影响 run_daily 的去重状态。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from src.config import load  # noqa: E402
from src.pipeline import Pipeline, setup_logging  # noqa: E402
from src.publishers.base import build_text  # noqa: E402
from src.publishers.web import YouTubeWebPublisher  # noqa: E402


def main() -> int:
    needle = sys.argv[1] if len(sys.argv) > 1 else "task351397"
    cfg = load()
    cfg.run.dry_run = False
    cfg.browser_sessions.headless = False
    log = setup_logging(cfg)

    pipe = Pipeline(cfg)
    items = pipe.collect_from_inbox()
    target = [i for i in items if needle in i.path.name or needle in i.uid]
    if not target:
        print("没找到 %r；inbox 里有：%s" % (needle, [i.path.name for i in items]))
        return 1
    item = target[0]

    title, desc = build_text(item, cfg)
    print("目标文件 :", item.path.name, f"({item.size_bytes/1e6:.1f} MB)")
    print("uid      :", item.uid)
    print("标题     :", title)
    print("推广链接 :", item.source_url)
    print("描述含链接:", "✅" if "ab_short" in desc else "❌ 没有链接！")
    print("-" * 60)
    print(desc[:400])
    print("-" * 60)

    pub = YouTubeWebPublisher(cfg, log)
    res = pub.publish(item)
    print("=" * 60)
    print(f"ok={res.ok}  post_id={res.post_id!r}  url={res.post_url!r}")
    if res.error:
        print("error =", res.error)
    print("=" * 60)
    return 0 if res.ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
