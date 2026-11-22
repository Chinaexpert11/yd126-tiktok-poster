#!/usr/bin/env python
"""每日入口：抓取 yd126 素材 → 去重 → 发布到 TikTok / YouTube / Facebook / Instagram。

用法：
    python run_daily.py              # 正常跑一遍
    python run_daily.py --dry-run    # 强制演练（不上传）
    python run_daily.py --live       # 强制真实上传（忽略 config.yaml 的 dry_run）
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from src.config import load  # noqa: E402
from src.pipeline import Pipeline  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="只演练，不真实上传")
    ap.add_argument("--live", action="store_true", help="强制真实上传")
    ap.add_argument("--no-source", action="store_true",
                    help="跳过源站抓取，只发 data/inbox 里的视频")
    args = ap.parse_args()

    cfg = load()
    if args.dry_run:
        cfg.run.dry_run = True
    if args.live:
        cfg.run.dry_run = False

    pipe = Pipeline(cfg)
    if args.no_source:
        pipe.collect_from_source = lambda: []  # type: ignore[assignment]

    summary = pipe.run()

    print("\n=== SUMMARY ===")
    print(f"collected={summary['collected']}  published={summary['published']}  "
          f"dry_run={summary['dry_run']}")
    for d in summary["details"]:
        print(f"  - {d['file']}: {d['platforms']}")
    if not summary["details"]:
        print("  本轮无可发布素材（源站未登录/无新素材/凭据未配置）")
    print(f"report: {summary.get('report_path')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
