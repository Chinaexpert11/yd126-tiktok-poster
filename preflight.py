#!/usr/bin/env python
"""环境自检：逐项检查配置、凭据、目录、源站连通性，输出一份待办清单。

    python preflight.py
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from src.config import load  # noqa: E402
from src.publishers import build_all  # noqa: E402
from src.pipeline import setup_logging  # noqa: E402

GREEN, RED, YELLOW, NC = "✅", "❌", "⚠️", ""

# 各平台「已登录」的标志性 Cookie 名。
# 只看名字（明文存库），不看 value（value 是 DPAPI 加密的，也不需要解）。
LOGIN_COOKIES = {
    "youtube": {"LOGIN_INFO", "SAPISID", "APISID", "HSID"},
    "tiktok": {"sessionid", "sessionid_ss", "sid_tt"},
}


def web_session_ok(cfg, platform: str) -> tuple[bool, str]:
    """真正判断网页会话有没有登录 —— 直接读 Chrome profile 的 Cookies 库。

    以前这里只判断「会话目录里有没有文件」，目录建过就报绿灯。
    结果 TikTok 明明没登录（只访问过登录页、profile 有文件）也被报成
    「已登录（有会话）」，会让人以为可以直接发 —— 实际发的时候必然失败。
    """
    need = LOGIN_COOKIES.get(platform, set())
    if not need:
        return True, ""
    sess = Path(cfg._root) / cfg.browser_sessions.get("dir", "data/sessions") / platform
    if not sess.exists():
        return False, "会话目录不存在"
    # 新版 Chrome 在 Default/Network/Cookies，旧版在 Default/Cookies
    for rel in ("Default/Network/Cookies", "Default/Cookies"):
        db = sess / rel
        if not db.exists():
            continue
        try:
            import sqlite3
            # 只读打开，避免和正在运行的浏览器抢锁
            con = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)
            names = {r[0] for r in con.execute("SELECT DISTINCT name FROM cookies")}
            con.close()
        except Exception as e:  # noqa: BLE001
            return False, f"读 cookie 库失败（{type(e).__name__}）"
        hit = names & need
        if hit:
            return True, "cookie: " + ", ".join(sorted(hit))
        return False, "profile 存在但没登录（找不到登录 cookie）"
    return False, "没有 cookie 库（从没登录过）"


def main() -> int:
    cfg = load()
    log = setup_logging(cfg)
    print("\n" + "=" * 60)
    print("yd126-social-poster 环境自检")
    print("=" * 60)

    print("\n[1] 目录")
    for rel in [cfg.storage.download_dir, cfg.storage.inbox_dir,
                cfg.storage.published_dir, cfg.source.session_dir, cfg.logging.dir]:
        p = Path(cfg._root) / rel
        print(f"  {GREEN if p.exists() else RED} {rel}")

    print("\n[2] 源站连通性")
    try:
        import requests
        r = requests.get(cfg.source.income_url, timeout=20,
                         headers={"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0)"})
        print(f"  {GREEN if r.status_code == 200 else RED} {cfg.source.income_url} → HTTP {r.status_code}")
    except Exception as e:  # noqa: BLE001
        print(f"  {RED} 无法访问源站：{e}")

    print("\n[3] 源站登录态")
    ticket_file = Path(cfg._root) / cfg.source.session_dir / ".ticket"
    if ticket_file.exists() and ticket_file.read_text(encoding="utf-8").strip():
        print(f"  {GREEN} 已保存会话票据（{ticket_file}）")
    elif os.getenv("YD126_USERNAME") and os.getenv("YD126_PASSWORD"):
        print(f"  {YELLOW} 已配置账号密码，运行时会自动尝试登录")
    else:
        print(f"  {RED} 尚未登录 → 运行 `python login_once.py` 手动登录一次")

    mode = str(cfg.publish.get("mode", "api")).strip().lower()
    print(f"\n[4] 各平台（发布模式 = {mode}）")
    if mode == "browser":
        print("     网页会话模式：youtube / tiktok 只需浏览器登录，不用开发者应用")
        print("     facebook / instagram 仍需 Graph API 凭据")
    pubs = build_all(cfg, log)
    missing = []
    for name, pub in pubs.items():
        if not pub.enabled:
            print(f"  ⚪ {name}: 未启用")
            continue
        ok, why = pub.is_configured()
        if ok and mode == "browser" and name in ("youtube", "tiktok"):
            has, detail = web_session_ok(cfg, name)
            mark = GREEN if has else YELLOW
            state = f"已登录（{detail}）" if has else f"未登录 → 跑 login_platforms.py {name}"
            print(f"  {mark} {name}: {state}")
            if not has:
                missing.append(name)
            continue
        print(f"  {GREEN if ok else RED} {name}: {'就绪' if ok else why}")
        if not ok:
            missing.append(name)

    print("\n[5] 运行模式")
    print(f"  dry_run = {cfg.run.dry_run} "
          f"({'演练，不会真的上传' if cfg.run.dry_run else '真实上传'})")
    print(f"  每轮最多 {cfg.run.max_videos_per_run} 个视频，"
          f"上传间隔 {cfg.run.delay_between_uploads_sec}s")

    print("\n" + "=" * 60)
    if mode == "browser":
        need_login = [m for m in missing if m in ("youtube", "tiktok")]
        need_api = [m for m in missing if m not in ("youtube", "tiktok")]
        if need_login:
            print(f"① 只需登录一次：{', '.join(need_login)}")
            print("   → python login_platforms.py")
        if need_api:
            print(f"② 需要 Graph API 凭据：{', '.join(need_api)}")
            print("   → python auth_setup.py facebook   （Instagram 会一并带出来）")
        if not missing:
            print("全部就绪。把 config.yaml 的 run.dry_run 改成 false 即可开始真实发布。")
    elif missing:
        print(f"待补齐凭据的平台：{', '.join(missing)}")
        print("→ python auth_setup.py，或打开 .env 填写（模板见 .env.example）")
    else:
        print("凭据齐全。把 config.yaml 的 run.dry_run 改成 false 即可开始真实发布。")
    print("=" * 60 + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
