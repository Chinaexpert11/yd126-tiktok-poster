#!/usr/bin/env python
"""TikTok 线上挂码复核：发出去的作品，**线上文案里挂的是不是 TikTok 自己的码**。

    python check_tiktok_codes.py                 # 全部 tiktok=success 的记录
    python check_tiktok_codes.py --uid task364033
    python check_tiktok_codes.py --json          # 机器读

为什么需要它（2026-09-28 补上）
------------------------------
YouTube 侧早就有 check_live_codes.py，TikTok 侧一直**没有等价物** —— 只能跑
check_tiktok_captions.py 拿到一堆纯文本后**手写正则**去判。2026-09-28 就这么判错过：
用固定 4000 字符窗口切块 → 相邻条目文案互串 → 本轮 3 条**全被误报成"没挂码"**。
（另：视频 id 是 **19 位**，正则写 \\d{16} 一行都匹配不到 → 静默输出空结果，
看着像"都通过了"。）

本脚本从**结构上**消除这类误判：
  1. 文案取自每条作品**自己的 DOM 行容器**，不是从扁平文本里切块 → 不存在串块。
  2. 认 id 用 `video/(\\d{15,25})`，不写死位数。
  3. 判据和发布时用同一个函数 `pick_promo(..., 'tiktok')`，不会两套标准。

⚠️ 只读：不发、不改、不删任何线上内容。
⚠️ 隐私：只输出渠道码和布尔判断，**不打印文案全文**。
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from src.config import load, path_in  # noqa: E402
from src.pipeline import setup_logging  # noqa: E402
from src.publishers.web import TikTokWebPublisher  # noqa: E402
from check_live_codes import LIVE_CODE, code_of, expected_code  # noqa: E402
# 台账缺 id 时按剧名在线上匹配（与 verify_daily 共用同一份判据）
from audit_tiktok_ledger import match_online  # noqa: E402

CONTENT_URL = "https://www.tiktok.com/tiktokstudio/content"
# ⚠️ TikTok 作品 id 是 19 位（见过 7689019599647575317 / 7690689929902345490）。
#    写死位数会一行都匹配不到 → 脚本静默输出空结果、看着像"全通过"。
VIDEO_ID = re.compile(r"/video/(\d{15,25})")


def classify(want: str, live: list[str], others: dict[str, str]) -> str:
    """给定期望码 / 线上实际出现的码 / 该任务别的平台的码，判定挂码状态。

    ok      只挂了自己的码，且没混别的
    mixed   挂了自己的码，但还混着别的码（别处串进来的）
    wrong   挂的是别的平台的码（或自己那条根本没挂上）
    no_link 一个码都没有 → 白发
    """
    live = [c for c in live if c]
    if not live:
        return "no_link"
    stray = [c for c in live if c != want and c in others.values()]
    unknown = [c for c in live if c != want and c not in others.values()]
    if want and want in live and not stray and not unknown:
        return "ok"
    if want and want in live and (stray or unknown):
        return "mixed"
    return "wrong"


# 每条作品：找 /video/ 链接 → 往上爬到**只含这一个视频链接**的最紧行容器 → 取整行文本。
# 关键：整行文本属于这一条作品，不做任何"切块"，所以不存在相邻作品文案互串。
DUMP_JS = r"""
() => {
  const out = [];
  document.querySelectorAll('a[href*="/video/"]').forEach(a => {
    const url = a.href.split('?')[0];
    let box = a;
    // 一直往上爬，直到父级会带进第二个视频链接为止 —— 那我们就停在这条作品的
    // 最紧行容器上，innerText 里不会混入别的作品。
    for (let i = 0; i < 8 && box.parentElement; i++) {
      const parent = box.parentElement;
      if (parent.querySelectorAll('a[href*="/video/"]').length !== 1) break;
      box = parent;
    }
    const text = (box.innerText || '').replace(/\s+/g, ' ').trim();
    out.push({url: url, text: text});
  });
  return out;
}
"""

SCROLL_JS = r"""
() => {
  // ⚠️ 作品列表在**内层 div** 里滚，滚 window 一点用都没有（见 audit_tiktok_ledger.py）
  let best = null;
  document.querySelectorAll('div').forEach(el => {
    if (el.scrollHeight - el.clientHeight > 200 && el.clientHeight > 100) {
      if (!best || el.scrollHeight > best.scrollHeight) best = el;
    }
  });
  if (best) {
    best.scrollTop += Math.max(400, best.clientHeight - 80);
    return {ok: true, top: best.scrollTop, scrollH: best.scrollHeight};
  }
  window.scrollBy(0, 1200);
  return {ok: false};
}
"""


def deep_collect(p, log, max_rounds: int = 40) -> dict[str, str]:
    """滚内层容器 + **边滚边累积**（虚拟化会卸载滚出视口的行）。"""
    collected: dict[str, str] = {}

    def absorb(rows: list) -> int:
        n = 0
        for r in rows or []:
            u = r.get("url", "")
            if u and u not in collected:
                collected[u] = r.get("text", "")
                n += 1
        return n

    for _ in range(30):                      # 先等首屏渲染（懒加载）
        p.wait_for_timeout(3000)
        try:
            if absorb(p.evaluate(DUMP_JS)):
                break
        except Exception:  # noqa: BLE001
            continue

    idle = 0
    for rnd in range(max_rounds):
        try:
            p.evaluate(SCROLL_JS)
        except Exception:  # noqa: BLE001
            p.mouse.wheel(0, 2500)
        p.wait_for_timeout(1800)
        try:
            new = absorb(p.evaluate(DUMP_JS))
        except Exception:  # noqa: BLE001
            continue
        log.info("  第 %d 次滚动：累计 %d 条（新增 %d）", rnd + 1, len(collected), new)
        if new == 0:
            idle += 1
            if idle >= 4:
                break
        else:
            idle = 0
    return collected


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--uid", default="")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    cfg = load()
    log = setup_logging(cfg)
    cfg.browser_sessions.headless = True

    db = path_in(cfg, cfg.storage.get("state_db", "data/state.db"))
    con = sqlite3.connect(str(db))
    con.row_factory = sqlite3.Row
    q = ("SELECT p.video_uid, p.post_id, p.post_url, v.local_path, v.title "
         "FROM publishes p JOIN videos v ON v.uid = p.video_uid "
         "WHERE p.platform='tiktok' AND p.status='success' ORDER BY p.id DESC")
    ledger = [r for r in con.execute(q)]
    con.close()
    if args.uid:
        ledger = [r for r in ledger if r["video_uid"] == args.uid]
    print(f"台账里 tiktok=success 的记录：{len(ledger)} 条")

    # ---- 线上：深度滚动，取每条作品整行文本 ----
    pub = TikTokWebPublisher(cfg, log)
    pub.start()
    online: dict[str, str] = {}
    try:
        if not pub.ensure_login():
            print("❌ 没登录，先跑 python login_platforms.py tiktok")
            return 1
        p = pub.page
        for attempt in range(3):
            try:
                p.goto(CONTENT_URL, wait_until="commit", timeout=120000)
                break
            except Exception as e:  # noqa: BLE001
                log.warning("  第 %d 次打开内容页被打断（%s），重试", attempt + 1,
                            type(e).__name__)
                p.wait_for_timeout(3000)
        else:
            print("❌ 打不开 Studio 内容页")
            return 1
        online = deep_collect(p, log)
        print(f"线上读到作品：{len(online)} 条\n")
    finally:
        pub.close()

    snap = Path("logs/snapshots")
    snap.mkdir(parents=True, exist_ok=True)
    (snap / "tiktok_codes_raw.json").write_text(
        json.dumps([{"url": u, "len": len(t)} for u, t in online.items()],
                   ensure_ascii=False, indent=2), encoding="utf-8")

    by_id = {}
    for u, t in online.items():
        m = VIDEO_ID.search(u)
        if m:
            by_id[m.group(1)] = (u, t)

    out, bad, unknown = [], 0, 0
    used: set[str] = set()      # 一条线上作品只能被一条素材占用（防串号）
    for r in ledger:
        uid, title = r["video_uid"], r["title"] or ""
        pid = (r["post_id"] or "").strip()
        # 认作品：优先用台账回填的真实 id；没有再从 post_url 里抠；
        # 两个都没有 → 按**剧名**在线上匹配（TikTok 发布完本来就没 id）
        url, text = "", ""
        if pid and pid in by_id:
            url, text = by_id[pid]
        elif not pid and r["post_url"]:
            m = VIDEO_ID.search(r["post_url"] or "")
            if m and m.group(1) in by_id:
                url, text = by_id[m.group(1)]
        if not url:
            hit = match_online(online, title, used)
            if hit:
                url, text = hit, online.get(hit, "")

        rec = {"uid": uid, "title": title, "post_id": pid, "url": url}
        if not url:
            # ⚠️ 缺 id 且按剧名也匹配不到 → **无法判定**，不是「线上没这条」。
            #    2026-09-29：3 条刚发布的被误报成 not_found，差点导致重复发布。
            rec["status"] = "no_id"
            unknown += 1
            out.append(rec)
            continue

        want, plinks = expected_code(cfg, Path(r["local_path"]), "tiktok")
        live = sorted(set(LIVE_CODE.findall(text)))
        others = {k: code_of(v) for k, v in plinks.items() if k != "tiktok"}
        st = classify(want, live, others)
        if st != "ok":
            bad += 1
        rec.update(status=st, want=want, live=live)
        out.append(rec)

    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 1 if bad else 0

    print("=" * 72)
    print("TikTok 线上挂码复核")
    print("ok=挂对 / mixed=对但混了别的码 / wrong=挂错 / no_link=没码")
    print("not_found=有 id 但线上没这条 / no_id=台账没 id 且匹配不到 → 无法判定（不是没发）")
    print("=" * 72)
    mark = {"ok": "✅", "mixed": "⚠️ ", "wrong": "❌",
            "no_link": "❌", "not_found": "⏳", "no_id": "❓"}
    for r in out:
        print(f"{mark.get(r['status'], '?')} {r['status']:<10} {r['uid']:<12} "
              f"{r.get('post_id') or '(无 id)':<20} {(r['title'] or '')[:30]}")
        if r["status"] != "ok":
            print(f"      应为: {r.get('want') or '(空)'}")
            if r["status"] == "no_id":
                # 措辞要准：不是「线上找不到」，是「台账没 id，无从比对」
                print("      线上: （台账没记 id，无从比对）")
            else:
                print(f"      线上: {r.get('live') if 'live' in r else '线上找不到这条作品'}")
    print("-" * 72)
    print(f"挂对 {len(out) - bad - unknown} 条 / 有问题 {bad} 条 / 无法判定 {unknown} 条")
    if unknown:
        print("\n❓ 无法判定 = 台账没记 post_id 且按剧名也匹配不到，"
              "**不是没发出去，千万别重发**。")
        print("   处理：先跑 python audit_tiktok_ledger.py --write 回填真实 id。")
    return 1 if (bad or unknown) else 0


if __name__ == "__main__":
    raise SystemExit(main())
