#!/usr/bin/env python
"""只做一件事：打开可见浏览器，让你手动登录一次，把会话存进 data/session。

之后每日自动化就复用这个会话，不需要再登录。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from src.config import load  # noqa: E402
from src.pipeline import setup_logging  # noqa: E402
from src.yd126 import Yd126Client  # noqa: E402


def main() -> int:
    cfg = load()
    log = setup_logging(cfg)
    # 手动登录必须看得见浏览器：config.yaml 为了定时任务设的是 headless=true，
    # 这里强制改回可见 + 允许等待人工登录，只影响本脚本。
    cfg.source.browser_headless = False
    cfg.source.interactive_login = True
    with Yd126Client(cfg, log) as c:
        ok = c.ensure_login(wait_minutes=15)
    print("\n登录状态：", "✅ 会话已保存" if ok else "❌ 未成功")
    print("会话目录：", Path(cfg._root) / cfg.source.session_dir)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
