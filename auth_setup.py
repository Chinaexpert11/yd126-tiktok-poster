#!/usr/bin/env python
"""凭据获取向导：一步步带你在浏览器里授权，把结果自动写进 .env。

    python auth_setup.py            # 全部跑一遍
    python auth_setup.py youtube    # 只配 YouTube
    python auth_setup.py facebook
    python auth_setup.py tiktok

原理：在本机起一个临时 HTTP 服务（127.0.0.1:8765）接住 OAuth 回调里的 code，
拿到 code 后立刻换成长期令牌写进 .env，然后关掉服务。全程不经过任何第三方。
"""
from __future__ import annotations

import http.server
import socket
import sys
import threading
import urllib.parse
import webbrowser
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
ENV_PATH = ROOT / ".env"
PORT = 8765
REDIRECT_URI = f"http://127.0.0.1:{PORT}/callback"
TIMEOUT_SEC = 300

YT_SCOPE = "https://www.googleapis.com/auth/youtube.upload"
TT_SCOPE = "user.info.basic,video.upload,video.publish"


def graph_version() -> str:
    """Meta Graph API 版本从 config.yaml 读。

    硬编码会过期：v23.0 已于 2026-06-09 停服，Meta 不报错而是静默改路由。
    """
    try:
        import yaml
        cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8")) or {}
        return (cfg.get("graph_api_version") or "v25.0").strip()
    except Exception:  # noqa: BLE001
        return "v25.0"


GRAPH = graph_version()


# ---------------- .env 读写 ----------------
def read_env() -> dict:
    data = {}
    if ENV_PATH.exists():
        for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            data[k.strip()] = v.strip()
    return data


def write_env(pairs: dict):
    """就地更新 .env，保留注释和已有内容。"""
    lines: list[str] = []
    if ENV_PATH.exists():
        lines = ENV_PATH.read_text(encoding="utf-8").splitlines()
    else:
        lines = ["# 由 auth_setup.py 自动生成"]

    seen = set()
    for i, line in enumerate(lines):
        s = line.strip()
        if s and not s.startswith("#") and "=" in s:
            k = s.split("=", 1)[0].strip()
            if k in pairs:
                lines[i] = f"{k}={pairs[k]}"
                seen.add(k)

    for k, v in pairs.items():
        if k not in seen:
            lines.append(f"{k}={v}")

    ENV_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"\n✅ 已写入 .env：{', '.join(pairs)}")


# ---------------- 本地回调服务器 ----------------
class _Handler(http.server.BaseHTTPRequestHandler):
    code: str | None = None
    state_mismatch = False

    def do_GET(self):  # noqa: N802
        q = urllib.parse.urlparse(self.path).query
        params = urllib.parse.parse_qs(q)
        if "code" in params:
            _Handler.code = params["code"][0]
            body = ("<h2>✅ 授权成功，可以关掉这个标签页了</h2>"
                    "<p>令牌已写入 .env，回到终端继续。</p>").encode("utf-8")
        else:
            body = (f"<h2>❌ 回调里没有 code</h2><pre>{q}</pre>").encode("utf-8")

        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def wait_for_code(auth_url: str) -> str | None:
    """起临时服务 → 开浏览器 → 阻塞等回调。"""
    _Handler.code = None
    srv = None
    for _ in range(10):
        try:
            srv = http.server.HTTPServer(("127.0.0.1", PORT), _Handler)
            break
        except OSError:
            time.sleep(0.5)
    if srv is None:
        print(f"❌ 端口 {PORT} 被占用，先关掉占用它的程序再试")
        return None

    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    print(f"\n即将打开浏览器授权……\n{auth_url}\n")
    try:
        webbrowser.open(auth_url)
    except Exception:  # noqa: BLE001
        print("（自动打开浏览器失败，请手动复制上面的链接）")

    print(f"等待回调，最多 {TIMEOUT_SEC} 秒……")
    waited = 0
    while _Handler.code is None and waited < TIMEOUT_SEC:
        time.sleep(1)
        waited += 1
    srv.shutdown()
    srv.server_close()
    return _Handler.code


def ask(prompt: str, default: str = "") -> str:
    hint = f" [{default[:12] + '…' if default else '空'}]" if default else ""
    try:
        v = input(f"{prompt}{hint}: ").strip()
    except (EOFError, KeyboardInterrupt):
        print()  # 非交互环境（管道/定时任务）直接沿用已保存值
        return default
    return v or default


# ---------------- YouTube ----------------
def setup_youtube():
    print("\n" + "=" * 60)
    print("YouTube —— 先准备好 Client ID / Client Secret：")
    print("  1) 开 API：https://console.cloud.google.com/apis/library/youtube.googleapis.com")
    print("  2) 建凭据：https://console.cloud.google.com/apis/credentials")
    print("     → 创建凭据 → OAuth 客户端 ID → 应用类型【桌面应用】")
    print("  3) 若提示配置同意屏幕：用户类型选「外部」，把你的 Google 账号加为测试用户")
    print("  ⚠️ 应用类型必须是「桌面应用」，选 Web 应用会拿不到 refresh_token")
    print("=" * 60)
    env = read_env()
    cid = ask("Client ID", env.get("YT_CLIENT_ID", ""))
    secret = ask("Client Secret", env.get("YT_CLIENT_SECRET", ""))
    if not cid or not secret:
        print("⏭  跳过（缺 Client ID/Secret）")
        return

    url = ("https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode({
        "client_id": cid,
        "redirect_uri": REDIRECT_URI,
        "response_type": "code",
        "scope": YT_SCOPE,
        "access_type": "offline",
        "prompt": "consent",   # 必须，否则第二次起不再发 refresh_token
    }))
    code = wait_for_code(url)
    if not code:
        print("❌ 没拿到授权码")
        return

    r = requests.post("https://oauth2.googleapis.com/token", data={
        "code": code, "client_id": cid, "client_secret": secret,
        "redirect_uri": REDIRECT_URI, "grant_type": "authorization_code",
    }, timeout=30)
    js = r.json()
    if "refresh_token" not in js:
        print(f"❌ 没换到 refresh_token：{js}")
        print("   解决办法：确认 OAuth 客户端类型是「桌面应用」，且 URL 带 prompt=consent")
        return

    write_env({"YT_CLIENT_ID": cid, "YT_CLIENT_SECRET": secret,
               "YT_REFRESH_TOKEN": js["refresh_token"]})

    # 顺手核对一下频道
    tok = requests.post("https://oauth2.googleapis.com/token", data={
        "client_id": cid, "client_secret": secret,
        "refresh_token": js["refresh_token"], "grant_type": "refresh_token"}, timeout=30).json()
    ch = requests.get("https://www.googleapis.com/youtube/v3/channels",
                      params={"part": "snippet", "mine": "true"},
                      headers={"Authorization": f"Bearer {tok['access_token']}"}, timeout=30).json()
    if ch.get("items"):
        print(f"✅ 已绑定到频道：{ch['items'][0]['snippet']['title']}")


# ---------------- Facebook / Instagram ----------------
def setup_facebook():
    print("\n" + "=" * 60)
    print(f"Facebook / Instagram —— 当前 Graph API 版本：{GRAPH}")
    print("  1) 建应用：https://developers.facebook.com/apps/  → 创建应用 → 类型选「企业」")
    print("  2) 取短期令牌：https://developers.facebook.com/tools/explorer/")
    print("     应用选你刚建的 → 取得令牌 → 权限勾上：")
    print("       pages_manage_posts、pages_read_engagement、publish_video、")
    print("       instagram_basic、instagram_content_publish")
    print("  3) App ID / App Secret 在：应用后台 → 设置 → 基本")
    print("  ⚠️ 令牌只有 1 小时；本脚本会把它换成 60 天长期令牌")
    print("=" * 60)
    env = read_env()
    app_id = ask("App ID", env.get("FB_APP_ID", ""))
    app_secret = ask("App Secret", env.get("FB_APP_SECRET", ""))
    short = ask("短期 User Token")
    if not (app_id and app_secret and short):
        print("⏭  跳过（缺 App ID/Secret/短期令牌）")
        return

    r = requests.get(f"https://graph.facebook.com/{GRAPH}/oauth/access_token", params={
        "grant_type": "fb_exchange_token", "client_id": app_id,
        "client_secret": app_secret, "fb_exchange_token": short}, timeout=30).json()
    long_tok = r.get("access_token")
    if not long_tok:
        print(f"❌ 换长期令牌失败：{r}")
        return
    print(f"✅ 已换到长期令牌（有效期约 60 天）")

    pages = requests.get(f"https://graph.facebook.com/{GRAPH}/me/accounts",
                         params={"access_token": long_tok}, timeout=30).json()
    items = pages.get("data", [])
    if not items:
        print("❌ 这个账号下没有可管理的主页")
        return

    print("\n可选主页：")
    for i, p in enumerate(items):
        print(f"  [{i}] {p.get('name')}  (id={p.get('id')})")
    idx = input("选择要发布的主页序号（默认 0）：").strip() or "0"
    try:
        page = items[int(idx)]
    except (ValueError, IndexError):
        page = items[0]

    write_env({"FB_APP_ID": app_id, "FB_APP_SECRET": app_secret,
               "FB_PAGE_ID": page["id"],
               "FB_PAGE_ACCESS_TOKEN": page.get("access_token", long_tok)})
    print(f"✅ 已绑定主页：{page.get('name')}")

    # Instagram 商业号（绑在同一主页下）
    ig = requests.get(f"https://graph.facebook.com/{GRAPH}/{page['id']}",
                      params={"fields": "instagram_business_account",
                              "access_token": page.get("access_token", long_tok)},
                      timeout=30).json()
    igid = ig.get("instagram_business_account", {}).get("id")
    if igid:
        write_env({"IG_BUSINESS_ACCOUNT_ID": igid, "IG_ACCESS_TOKEN": page.get("access_token", long_tok)})
        print(f"✅ 已自动找到绑定的 Instagram 商业号：{igid}")
    else:
        print("⚠️  这个主页没绑 Instagram 商业号。要发 Reels，需要：")
        print("    IG 切到商业/创作者号 → 绑定到该主页 → 再跑一次本向导")

    if not read_env().get("IG_PUBLIC_BASE_URL"):
        print("\n⚠️  Instagram 只吃公网 video_url，还需要在 .env 补 IG_PUBLIC_BASE_URL")
        print("    （素材要先放到一个能公网访问的 OSS/CDN/R2 地址）")


# ---------------- TikTok ----------------
def setup_tiktok():
    print("\n" + "=" * 60)
    print("TikTok —— 先准备好 Client Key / Client Secret：")
    print("  1) 建应用：https://developers.tiktok.com/apps")
    print("  2) 应用后台 → Products → 申请 Content Posting API（Direct Post）")
    print("     权限勾 video.upload、video.publish")
    print("  3) 回调地址（Redirect URI）必须填成：" + REDIRECT_URI)
    print("     没填对的话，授权后会跳到报错页，拿不到 code")
    print("  ⚠️ 未通过审核的应用只能在沙箱里发，正式发布需等 TikTok 审批")
    print("=" * 60)
    env = read_env()
    key = ask("Client Key", env.get("TIKTOK_CLIENT_KEY", ""))
    secret = ask("Client Secret", env.get("TIKTOK_CLIENT_SECRET", ""))
    if not key or not secret:
        print("⏭  跳过（缺 Client Key/Secret）")
        return

    url = ("https://www.tiktok.com/v2/auth/authorize/?" + urllib.parse.urlencode({
        "client_key": key, "scope": TT_SCOPE, "response_type": "code",
        "redirect_uri": REDIRECT_URI, "state": "yd126"}))
    code = wait_for_code(url)
    if not code:
        print("❌ 没拿到授权码")
        return

    r = requests.post("https://open.tiktokapis.com/v2/oauth/token/", json={
        "client_key": key, "client_secret": secret, "code": code,
        "grant_type": "authorization_code", "redirect_uri": REDIRECT_URI,
    }, headers={"Content-Type": "application/json"}, timeout=30)
    js = r.json()
    if js.get("error", {}).get("code") not in ("ok", None, ""):
        print(f"❌ 换 token 失败：{js}")
        return
    d = js.get("data", {})
    if not d.get("access_token"):
        print(f"❌ 响应里没有 access_token：{js}")
        return

    pairs = {"TIKTOK_CLIENT_KEY": key, "TIKTOK_CLIENT_SECRET": secret,
             "TIKTOK_ACCESS_TOKEN": d["access_token"],
             "TIKTOK_OPEN_ID": d.get("open_id", "")}
    if d.get("refresh_token"):
        pairs["TIKTOK_REFRESH_TOKEN"] = d["refresh_token"]
    write_env(pairs)
    print(f"✅ access_token 有效期 {d.get('expires_in', '?')} 秒；"
          f"{'已保存 refresh_token，可自动续期' if d.get('refresh_token') else '⚠️ 没拿到 refresh_token，过期后要重跑本向导'}")


def main() -> int:
    which = (sys.argv[1] if len(sys.argv) > 1 else "all").lower()
    if which in ("all", "youtube"):
        setup_youtube()
    if which in ("all", "facebook", "fb", "instagram", "ig"):
        setup_facebook()
    if which in ("all", "tiktok", "tt"):
        setup_tiktok()

    print("\n" + "=" * 60)
    print("全部完成。下一步：")
    print("  1) python preflight.py     # 确认绿灯")
    print("  2) python login_once.py    # 登录源站（如果还没做）")
    print("  3) python run_daily.py --dry-run")
    print("=" * 60)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
