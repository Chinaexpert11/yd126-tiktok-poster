#!/usr/bin/env python
"""一次性登录各平台网页版 —— 不用申请任何开发者应用。

    python login_platforms.py            # 依次登录 youtube、tiktok
    python login_platforms.py youtube    # 只登录 YouTube

会为每个平台弹出一个可见浏览器，你像平时一样登录（含短信验证、两步验证）。
登录成功后脚本自动检测到并关掉，会话存在 data/sessions/<平台>/，长期复用。
之后 run_daily.py 就能走网页上传，不再需要 OAuth 应用。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from src.config import load  # noqa: E402
from src.pipeline import setup_logging  # noqa: E402
from src.publishers import WEB  # noqa: E402


def main() -> int:
    cfg = load()
    log = setup_logging(cfg)

    # 手动登录必须看得见浏览器
    cfg.browser_sessions.headless = False
    cfg.browser_sessions.wait_minutes = 15

    wanted = [a.lower() for a in sys.argv[1:]] or list(WEB)
    unknown = [w for w in wanted if w not in WEB]
    if unknown:
        print(f"未知平台：{', '.join(unknown)}。网页模式目前只支持：{', '.join(WEB)}")
        print("（facebook / instagram 走 Graph API，请用 auth_setup.py facebook）")

    results: dict[str, bool] = {}
    for name in wanted:
        cls = WEB.get(name)
        if not cls:
            continue
        print("\n" + "=" * 60)
        print(f"[{name}] 即将打开浏览器，请登录……")
        print("=" * 60)
        pub = cls(cfg, log)
        try:
            pub.start()
            results[name] = pub.ensure_login()
        except Exception as e:  # noqa: BLE001
            log.error("%s 登录过程异常：%s", name, e)
            results[name] = False
        finally:
            pub.close()

    print("\n" + "=" * 60)
    for name, ok in results.items():
        print(f"  {'✅' if ok else '❌'} {name}")
    print("=" * 60)
    if all(results.values()) and results:
        print("\n全部登录完成。下一步：")
        print("  python run_daily.py --dry-run    # 先演练")
        print("  然后把 config.yaml 的 run.dry_run 改成 false")
    else:
        print("\n有平台没登录成功，重跑本脚本即可（已登录的会自动跳过等待）。")
    return 0 if results and all(results.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
