#!/usr/bin/env python
"""一条命令回答：**这一轮发出去的东西，是不是真的公开可见、而且挂对了码**。

    python verify_daily.py                # 只查今天（默认）
    python verify_daily.py --date 2026-09-28
    python verify_daily.py --all          # 全量
    python verify_daily.py --json         # 机器读

为什么需要它（2026-09-28）
--------------------------
在此之前，回答「今天发成功了没」要手工敲 6 条命令，顺序还得记对：

    oEmbed 逐个查 YouTube → verify_tiktok_public.py --oembed →
    check_tiktok_captions.py（手写正则判码）→ check_live_codes.py →
    check_tiktok_codes.py → audit_tiktok_ledger.py --write

步骤一多就出错：2026-09-28 判 TikTok 码时用了固定字符窗口切块，
把本轮 3 条**全误报成「没挂码」**（实际都挂对了）—— 差点在报告里写成失败。
**靠人记流程，迟早再出事。**

判据（沿用项目铁律，不另起一套）
--------------------------------
  · 公开可见：YouTube / TikTok **oEmbed 200 且 payload 非空**才算。
    台账 success、日志里有链接，都不算。
  · 挂对码：线上文案里出现的渠道码，必须等于 `pick_promo(平台)` 算出的那个，
    且不混别的码。oEmbed 200 **证明不了**码对不对。
  两条都过才 PASS。

复用而不是重写：YouTube 侧判码用 check_live_codes，TikTok 侧用 check_tiktok_codes，
TikTok oEmbed 用 verify_tiktok_public —— 判据只有一份，不会出现两边标准不一致。

⚠️ 不发、不改、不删任何**线上内容**。
⚠️ 隐私：只输出渠道码和布尔判断，**不打印文案全文**。

台账缺 TikTok id 时怎么办（2026-09-29 修，重要）
------------------------------------------------
TikTok 发布成功后只跳 `/tiktokstudio/content`，**台账 `post_id` 是空的**。
旧版拿空 id 去查 → 一律判 `not_found` + FAIL，本轮 3 条 TikTok **全被误报成「没发出去」**
（实际线上作品 71→74，都发出去了）。差点导致**重复发布**。

现在的行为：
  · 缺 id 时先按**剧名**在线上作品里自动匹配；匹配到就回填台账
    （**只填原本为空的行，不改 status** —— 所以不影响「会不会重发」的判断），再正常校验。
  · 匹配不到 → 判 `UNKNOWN`，**不是 FAIL**。
    UNKNOWN = 前置条件缺失、无法判定，**绝不能当成发布失败去重发**。
  · 想关掉自动回填：`--no-backfill`。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from src.config import load, path_in  # noqa: E402
from src.pipeline import setup_logging  # noqa: E402
from src.publishers.web import TikTokWebPublisher  # noqa: E402
from check_live_codes import LIVE_CODE, code_of, expected_code, fetch  # noqa: E402
from check_tiktok_codes import CONTENT_URL, VIDEO_ID, classify, deep_collect  # noqa: E402
from verify_tiktok_public import judge, oembed  # noqa: E402
# 复用 audit 的剧名匹配/归一逻辑：台账缺 id 时按剧名匹配。
# ⚠️ 判据只有这一份（check_tiktok_codes 也从这里 import），别再各写一遍。
from audit_tiktok_ledger import match_online, norm  # noqa: E402

YT_OEMBED = "https://www.youtube.com/oembed?url=https://www.youtube.com/watch?v={}&format=json"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/128.0 Safari/537.36")


def yt_public(vid: str) -> tuple[str, str]:
    """YouTube oEmbed：200=公开可见 / 403=存在但外部看不到 / 400=id 不存在。"""
    if not vid:
        return "no_video_id", "台账里没有 video id"
    req = urllib.request.Request(YT_OEMBED.format(vid), headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            r.read()
            return "ok", "公开可见"
    except urllib.error.HTTPError as e:
        if e.code == 403:
            return "private", "403 = 存在但外部看不到（私享 / 未发布）"
        if e.code == 400:
            return "missing", "400 = 该 id 不存在"
        return "error", f"HTTP {e.code}"
    except Exception as e:  # noqa: BLE001
        return "error", type(e).__name__


def verdict_of(public: str, code: str) -> str:
    """两条判据都过才算 PASS。"""
    if public == "oembed_dead":
        # TikTok oEmbed 已失效（见 verify_tiktok_public.judge）：量不出来 ≠ 视频有问题。
        # 判成 FAIL 会诱导下一轮重发 → 重复发布，所以只能是「无法判定」。
        return "UNKNOWN"
    if public != "ok":
        return "FAIL"
    return "PASS" if code == "ok" else "FAIL"


# match_online / norm 从 audit_tiktok_ledger 导入（判据只有一份，两边共用）


def backfill_tiktok_id(db, uid: str, url: str) -> bool:
    """把真实作品 id/链接回填进台账。

    ⚠️ **只填 post_id 为空的行，绝不改 status** —— 否则会影响「会不会重发」的判断，
       那才是真正危险的事（重复发布）。
    """
    m = VIDEO_ID.search(url or "")
    if not m:
        return False
    vid = m.group(1)
    try:
        con = sqlite3.connect(str(db))
        row = con.execute(
            "SELECT post_id FROM publishes WHERE video_uid=? AND platform='tiktok'",
            (uid,)).fetchone()
        if row and (row[0] or "").strip():
            con.close()
            return False          # 已经有 id 了，不动
        con.execute(
            "UPDATE publishes SET post_id=?, post_url=? "
            "WHERE video_uid=? AND platform='tiktok'", (vid, url, uid))
        con.commit()
        con.close()
        return True
    except Exception:  # noqa: BLE001
        return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default="")          # 默认今天
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--sleep", type=float, default=1.5)
    ap.add_argument("--no-backfill", action="store_true",
                    help="台账缺 TikTok id 时不自动回填（默认会自动按剧名匹配并回填）")
    args = ap.parse_args()

    cfg = load()
    log = setup_logging(cfg)
    cfg.browser_sessions.headless = True
    day = args.date or time.strftime("%Y-%m-%d")

    db = path_in(cfg, cfg.storage.get("state_db", "data/state.db"))
    con = sqlite3.connect(str(db))
    con.row_factory = sqlite3.Row
    q = ("SELECT p.platform, p.video_uid, p.post_id, p.post_url, p.updated_at, "
         "v.local_path, v.title FROM publishes p JOIN videos v ON v.uid = p.video_uid "
         "WHERE p.status='success' AND p.platform IN ('youtube','tiktok') "
         "ORDER BY p.updated_at DESC")
    rows = [r for r in con.execute(q)]
    con.close()
    if not args.all:
        rows = [r for r in rows if (r["updated_at"] or "").startswith(day)]
    if not rows:
        print(f"{day} 没有 success 记录（加 --all 查全量，或 --date YYYY-MM-DD）")
        return 0

    # TikTok 的码要开一次 Studio 读文案（慢），一次性取完复用
    online: dict[str, str] = {}
    if any(r["platform"] == "tiktok" for r in rows):
        pub = TikTokWebPublisher(cfg, log)
        pub.start()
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
                    log.warning("  第 %d 次打开内容页被打断（%s），重试",
                                attempt + 1, type(e).__name__)
                    p.wait_for_timeout(3000)
            else:
                print("❌ 打不开 Studio 内容页")
                return 1
            online = deep_collect(p, log)
            log.info("线上读到作品 %d 条", len(online))
        finally:
            pub.close()
    by_id = {}
    for u, t in online.items():
        m = VIDEO_ID.search(u)
        if m:
            by_id[m.group(1)] = t

    used_urls: set[str] = set()   # 一条线上作品只能被一条素材占用，防止串号
    out = []
    for r in rows:
        plat, uid, title = r["platform"], r["video_uid"], r["title"] or ""
        rec = {"uid": uid, "platform": plat, "title": title}
        if plat == "youtube":
            vid = ""
            m = _yt_id(r["post_url"] or "")
            vid = m or (r["post_id"] or "")
            rec["video_id"] = vid
            pub_st, pub_note = yt_public(vid)
            rec["public"], rec["public_note"] = pub_st, pub_note
            want, plinks = expected_code(cfg, Path(r["local_path"]), "youtube")
            try:
                live = sorted(set(LIVE_CODE.findall(fetch(f"https://www.youtube.com/watch?v={vid}"))))
            except Exception as e:  # noqa: BLE001
                rec.update(code="fetch_error", want=want, live=[])
                rec["verdict"] = "FAIL"
                out.append(rec)
                time.sleep(args.sleep)
                continue
            others = {k: code_of(v) for k, v in plinks.items() if k != "youtube"}
            rec.update(code=classify(want, live, others), want=want, live=live)
            time.sleep(args.sleep)
        else:  # tiktok
            pid_db = (r["post_id"] or "").strip()      # 台账里记的（刚发布完通常是空的）
            pid = pid_db
            if not pid:                                 # 兜底：从 post_url 里抠
                m2 = VIDEO_ID.search(r["post_url"] or "")
                pid = m2.group(1) if m2 else ""
            url = ""
            # ⚠️ 台账缺 id ≠ 没发出去（2026-09-29 三条全被误报成 not_found 的教训）。
            #    TikTok 发布成功只跳 /tiktokstudio/content，post_id 本来就是空的。
            if not pid:
                hit = match_online(online, title, used_urls)
                if hit:
                    mh = VIDEO_ID.search(hit)
                    pid = mh.group(1) if mh else ""
                    url = hit
                else:
                    rec.update(public="no_id", code="no_id",
                               public_note="台账没记 post_id，线上按剧名也没匹配到 → 无法判定",
                               verdict="UNKNOWN")
                    out.append(rec)
                    continue
            if not url:
                for u in online:
                    m3 = VIDEO_ID.search(u)
                    if m3 and m3.group(1) == pid:
                        url = u
                        break
            # 只要台账 post_id 是空的，这次就顺手补上（无论 id 是从 post_url 抠的
            # 还是按剧名匹配来的）。只填空的、不改 status → 不影响「会不会重发」。
            rec["auto_backfilled"] = False
            if not pid_db and pid and url and not args.no_backfill:
                rec["auto_backfilled"] = backfill_tiktok_id(db, uid, url)
                if rec["auto_backfilled"]:
                    log.info("  台账缺 id，已回填 %s → %s", uid, pid)
            rec["video_id"] = pid
            if not url:
                # 走到这里说明**有 id** 但线上列表里没有 —— 这才是真的没找到。
                rec.update(public="not_found", public_note="有 id，但线上作品列表里没有这条",
                           code="not_found", verdict="FAIL")
                out.append(rec)
                continue
            st, payload = oembed(url)
            vd, _note = judge(st, payload)
            # ⚠️ 隐私边界：TikTok oEmbed 返回的 title **就是那条文案本身**。
            #    boss 拒绝过分享推广文案原文，所以这里**不回显** oEmbed 的 title，
            #    只保留「可见 / 不可见」这个布尔判断。
            rec["public"] = vd
            rec["public_note"] = {"ok": "公开可见", "degraded": "200 但 payload 空 → 还不能公开嵌入",
                                  "missing": "外部看不到 / 不存在",
                                  "ratelimited": "429 限流（不代表不可见）",
                                  "oembed_dead": "TikTok oEmbed 已失效（任意 id 都返同一空壳）"
                                                 "→ 判据失效，无法判定，别重发"}.get(vd, vd)
            want, plinks = expected_code(cfg, Path(r["local_path"]), "tiktok")
            live = sorted(set(LIVE_CODE.findall(by_id.get(pid, ""))))
            others = {k: code_of(v) for k, v in plinks.items() if k != "tiktok"}
            rec.update(code=classify(want, live, others), want=want, live=live)
            time.sleep(3)   # TikTok oEmbed 会限流，拉开间隔
        rec["verdict"] = verdict_of(rec.get("public", ""), rec.get("code", ""))
        out.append(rec)

    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 1 if any(r["verdict"] != "PASS" for r in out) else 0

    scope = "全量" if args.all else day
    print("=" * 74)
    print(f"本轮发布复核（{scope}，共 {len(out)} 条）")
    print("PASS = oEmbed 确认公开可见 **且** 挂的是本平台的码；两条缺一即 FAIL")
    print("=" * 74)
    for r in out:
        mark = {"PASS": "✅", "UNKNOWN": "❓"}.get(r["verdict"], "❌")
        pub_mark = "✅" if r.get("public") == "ok" else "⚠️"
        print(f"{mark} {r['verdict']:<5} {r['platform']:<8} {r['uid']:<12} "
              f"{r.get('video_id') or '(无 id)':<20} {(r['title'] or '')[:24]}")
        print(f"      可见: {pub_mark} {r.get('public')} — {r.get('public_note', '')}")
        print(f"      挂码: {r.get('code')}  应为 {r.get('want') or '(空)'}"
              + (f" / 线上 {r.get('live')}" if r.get("code") != "ok" else ""))
    bad = [r for r in out if r["verdict"] != "PASS"]
    failed = [r for r in bad if r["verdict"] != "UNKNOWN"]
    unknown = [r for r in bad if r["verdict"] == "UNKNOWN"]
    print("-" * 74)
    print(f"PASS {len(out) - len(bad)} 条 / 失败 {len(failed)} 条 / 无法判定 {len(unknown)} 条")
    if failed:
        print("\n⚠️ 以下不算发布成功：")
        for r in failed:
            print(f"   - {r['platform']} {r['uid']} {r.get('video_id')} "
                  f"可见={r.get('public')} 挂码={r.get('code')}")
    if unknown:
        print("\n❓ 以下**无法判定** —— 前置条件缺失，不是发布失败，**千万别去重发**：")
        for r in unknown:
            print(f"   - {r['platform']} {r['uid']} {r.get('video_id')} "
                  f"可见={r.get('public')} 挂码={r.get('code')}")
        print("   处理：先跑 python audit_tiktok_ledger.py --write 回填真实 id，再复核。")
    if not bad:
        print("✅ 本轮全部通过：都公开可见，且挂的都是本平台的码")
    return 1 if bad else 0


def _yt_id(url: str) -> str:
    import re as _re
    m = _re.search(r"(?:watch\?v=|youtu\.be/)([\w\-]{6,})", url or "")
    return m.group(1) if m else ""


if __name__ == "__main__":
    raise SystemExit(main())
