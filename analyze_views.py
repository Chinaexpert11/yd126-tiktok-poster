#!/usr/bin/env python
"""看看哪些剧观看多 —— 产出「热门剧清单」，决定谁要发全部免费集。

    python analyze_views.py                  # 全量分析，写 data/hot_dramas.json
    python analyze_views.py --top 10         # 只取前 10 部当热门
    python analyze_views.py --dry-run        # 只打印，不写文件
    python analyze_views.py --no-source      # 跳过源站「爆款」扫描（快）

数据来源（用户 2026-10-12 选的是「两者结合」）：
  ① 自己频道的**真实播放量**
     · YouTube：公开 watch 页面里的 viewCount（纯 HTTP，不需要登录）
     · TikTok ：Studio 内部接口 `creator/manage/item_list/v1` 的 play_count
                （需要 TikTok 登录会话；浏览器打开 Studio 内容页时被动捕获）
  ② 源站首页任务卡片上的**「爆款」徽标**（平台自己给的流行度信号）

输出 data/hot_dramas.json：
    {"generated_at": "...", "dramas": [{"name": ..., "score": ..., "why": ...}]}
Pipeline 会读它：清单里的剧 → 免费集全发；不在清单里 → 只发第 1 集。

⚠️ 只读：不发、不改、不删任何线上内容。
⚠️ 隐私：只统计播放量数字和剧名，不打印推广文案全文。
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from src.config import load, path_in  # noqa: E402
from src.pipeline import drama_key, setup_logging  # noqa: E402

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")

# YouTube watch 页面里的播放量： "viewCount":{"simpleText":"1,234 views"}
YT_VIEWS = re.compile(r'"viewCount":\{"videoViewCountRenderer":\{"viewCount":'
                      r'\{"simpleText":"([^"]+)"')
YT_VIEWS_ALT = re.compile(r'"viewCount":\{"simpleText":"([^"]+)"')


def parse_count(s: str) -> int:
    """把 '1.2K views' / '1,234 views' / '3.4M' 解析成整数。"""
    s = (s or "").strip()
    m = re.match(r"([\d.,]+)\s*([KMB]?)", s, re.I)
    if not m:
        return 0
    num = m.group(1).replace(",", "")
    try:
        v = float(num)
    except ValueError:
        return 0
    mult = {"": 1, "K": 1_000, "M": 1_000_000, "B": 1_000_000_000}
    return int(v * mult.get(m.group(2).upper(), 1))


def norm(s: str) -> str:
    return re.sub(r"[^0-9a-zA-Z\u4e00-\u9fff\u0e00-\u0e7f\u0600-\u06ff]+",
                  "", (s or "")).lower()


def fetch(url: str, timeout: int = 30) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA,
                                               "Accept-Language": "en-US,en"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "ignore")


# ---------------- ①-a YouTube 播放量（纯 HTTP） ----------------
def youtube_views(video_ids: list[str], log, sleep: float = 1.2) -> dict[str, int]:
    out: dict[str, int] = {}
    for i, vid in enumerate(video_ids, 1):
        try:
            html = fetch(f"https://www.youtube.com/watch?v={vid}")
        except Exception as e:  # noqa: BLE001
            log.warning("  YouTube %s 取播放量失败：%s", vid, type(e).__name__)
            continue
        m = YT_VIEWS.search(html) or YT_VIEWS_ALT.search(html)
        if m:
            out[vid] = parse_count(m.group(1))
        if i % 10 == 0:
            log.info("  YouTube 播放量进度 %d/%d", i, len(video_ids))
        time.sleep(sleep)
    return out


# ---------------- ①-b TikTok 播放量（Studio 内部接口） ----------------
def tiktok_views(cfg, log) -> dict[str, dict]:
    """打开 Studio 内容页，被动捕获 item_list 接口，返回 {item_id: {...}}。"""
    from src.publishers.web import TikTokWebPublisher

    cfg.browser_sessions.headless = True
    pub = TikTokWebPublisher(cfg, log)
    items: dict[str, dict] = {}
    pub.start()
    try:
        if not pub.ensure_login():
            log.warning("  TikTok 未登录 → 跳过 TikTok 播放量")
            return {}
        p = pub.page

        def on_resp(resp):
            if "creator/manage/item_list" not in (resp.url or ""):
                return
            try:
                j = resp.json()
            except Exception:  # noqa: BLE001
                return
            for it in (j.get("item_list") or []):
                iid = str(it.get("item_id") or "")
                if iid:
                    items[iid] = {
                        "desc": it.get("desc") or "",
                        "play_count": int(str(it.get("play_count") or "0").replace(",", "")
                                          or 0),
                        "like_count": int(str(it.get("like_count") or "0").replace(",", "")
                                          or 0),
                        "create_time": int(it.get("create_time") or 0),
                    }

        p.on("response", on_resp)
        p.goto("https://www.tiktok.com/tiktokstudio/content",
               wait_until="commit", timeout=120000)
        p.wait_for_timeout(12000)
        for _ in range(12):                  # 边滚边累积（列表懒加载）
            p.mouse.wheel(0, 1600)
            p.wait_for_timeout(1500)
    finally:
        pub.close()
    log.info("  TikTok 拿到 %d 条作品的播放量", len(items))
    return items


# ---------------- ② 源站「爆款」徽标 ----------------
def source_hits(cfg, log, english_only: bool) -> set[str]:
    from src.yd126 import Yd126Client

    out: set[str] = set()
    try:
        with Yd126Client(cfg, log) as c:
            c.ensure_login(wait_minutes=0)
            for card in c.scan_home_cards(english_only=english_only):
                if not card.get("hit"):
                    continue
                titles = card.get("titles") or []
                for t in titles:
                    k = drama_key(t)
                    if k:
                        out.add(k)
    except Exception as e:  # noqa: BLE001
        log.warning("  源站「爆款」扫描失败（不影响主流程）：%s", type(e).__name__)
    log.info("  源站爆款剧：%d 部", len(out))
    return out


# ---------------- 主流程 ----------------
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--top", type=int, default=15, help="取前 N 部当热门剧")
    ap.add_argument("--min-views", type=int, default=0,
                    help="总播放量低于此值的剧不进热门（默认 0 = 不设门槛）")
    ap.add_argument("--dry-run", action="store_true", help="只打印，不写文件")
    ap.add_argument("--no-source", action="store_true", help="跳过源站爆款扫描")
    ap.add_argument("--no-youtube", action="store_true")
    ap.add_argument("--no-tiktok", action="store_true")
    args = ap.parse_args()

    cfg = load()
    log = setup_logging(cfg)
    strat = cfg.get("strategy", {}) or {}
    english_only = bool(strat.get("english_only", True))

    # ---- 台账：uid → 各平台 post_id / title / 旁车 ----
    db = path_in(cfg, cfg.storage.get("state_db", "data/state.db"))
    con = sqlite3.connect(str(db))
    rows = list(con.execute(
        "select p.video_uid, p.platform, p.post_id, p.post_url, v.title, v.local_path "
        "from publishes p join videos v on v.uid = p.video_uid "
        "where p.status='success'"))
    con.close()

    # 旁车：uid → drama_name / episode / 语言
    pub_dir = path_in(cfg, cfg.storage.get("published_dir", "data/published"))
    meta_by_uid: dict[str, dict] = {}
    for fn in sorted(pub_dir.glob("*.mp4.json")):
        try:
            m = json.loads(fn.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        uid = str(m.get("source_id") or fn.name[:-8])
        meta_by_uid.setdefault(uid, m)

    per_uid: dict[str, dict] = {}
    for uid, platform, post_id, post_url, title, local_path in rows:
        rec = per_uid.setdefault(uid, {"title": title or "", "yt": "", "tt": ""})
        if platform == "youtube":
            vid = (post_id or "").strip()
            if not vid:
                mm = re.search(r"(?:watch\?v=|youtu\.be/)([\w\-]{6,})", post_url or "")
                vid = mm.group(1) if mm else ""
            rec["yt"] = vid
        elif platform == "tiktok":
            rec["tt"] = (post_id or "").strip()

    log.info("台账里 success 素材 %d 个（YT %d / TT %d）", len(per_uid),
             sum(1 for v in per_uid.values() if v["yt"]),
             sum(1 for v in per_uid.values() if v["tt"]))

    # ---- 拉播放量 ----
    yt_views: dict[str, int] = {}
    if not args.no_youtube:
        vids = [v["yt"] for v in per_uid.values() if v["yt"]]
        log.info("拉 YouTube 播放量（%d 条）…", len(vids))
        yt_views = youtube_views(vids, log)

    tt_items: dict[str, dict] = {}
    if not args.no_tiktok:
        log.info("拉 TikTok 播放量…")
        tt_items = tiktok_views(cfg, log)

    hits = set() if args.no_source else source_hits(cfg, log, english_only)

    # ---- 汇总到「剧」 ----
    now = time.time()
    agg: dict[str, dict] = {}
    for uid, rec in per_uid.items():
        meta = meta_by_uid.get(uid) or {}
        name = (meta.get("drama_name") or rec["title"] or "").strip()
        k = drama_key(name)
        if not k:
            continue
        a = agg.setdefault(k, {"name": name, "yt": 0, "tt": 0, "videos": 0,
                               "newest": 0, "best": 0, "hit": k in hits})
        a["videos"] += 1
        v_yt = yt_views.get(rec["yt"], 0) if rec["yt"] else 0
        v_tt = 0
        ct = 0
        if rec["tt"] and rec["tt"] in tt_items:
            v_tt = tt_items[rec["tt"]]["play_count"]
            ct = tt_items[rec["tt"]]["create_time"]
        if not rec["tt"]:
            # TikTok 台账 post_id 常为空 → 按标题在 Studio 列表里匹配
            want = norm(meta.get("title") or rec["title"])
            if want:
                for iid, it in tt_items.items():
                    if want and want in norm(it["desc"]):
                        v_tt = it["play_count"]
                        ct = it["create_time"]
                        break
        a["yt"] += v_yt
        a["tt"] += v_tt
        a["best"] = max(a["best"], v_yt + v_tt)
        if ct:
            a["newest"] = max(a["newest"], ct)

    out_rows = []
    for k, a in agg.items():
        total = a["yt"] + a["tt"]
        age_days = max(1.0, (now - a["newest"]) / 86400.0) if a["newest"] else 30.0
        vpd = total / age_days
        # 评分：播放量/天 为主；源站爆款给 1.5 倍加成（用户选的是「两者结合」）
        score = vpd * (1.5 if a["hit"] else 1.0)
        why = []
        if a["hit"]:
            why.append("源站爆款")
        if total:
            why.append(f"自己频道 {total} 播放（{vpd:.1f}/天）")
        out_rows.append({
            "name": a["name"], "drama_key": k,
            "views_youtube": a["yt"], "views_tiktok": a["tt"],
            "views_total": total, "views_per_day": round(vpd, 2),
            "videos": a["videos"], "source_hit": a["hit"],
            "score": round(score, 2), "why": "；".join(why) or "无数据",
        })
    out_rows.sort(key=lambda r: r["score"], reverse=True)

    hot = [r for r in out_rows if r["views_total"] >= args.min_views][: args.top]
    hot_keys = {r["drama_key"] for r in hot}

    print("=" * 78)
    print(f"哪些剧观看多 —— 共 {len(out_rows)} 部已发布过，取前 {len(hot)} 部作为「热门剧」")
    print("=" * 78)
    print(f"{'#':>3} {'剧名':<46} {'YT':>6} {'TT':>6} {'播放/天':>8} {'爆款':>5}")
    for i, r in enumerate(out_rows[: max(args.top * 2, 25)], 1):
        mark = "★" if r["drama_key"] in hot_keys else " "
        print(f"{mark}{i:>3} {r['name'][:44]:<46} {r['views_youtube']:>6} "
              f"{r['views_tiktok']:>6} {r['views_per_day']:>8.1f} "
              f"{'是' if r['source_hit'] else '—':>5}")
    print("-" * 78)
    print("★ = 进热门清单 → 这部剧的免费集会**全部**上传；其余只发第 1 集")
    no_data = sum(1 for r in out_rows if r["views_total"] == 0)
    if no_data:
        print(f"⚠️ {no_data} 部剧没取到任何播放量（可能是新发、或被限流），已按 0 计。")

    payload = {
        "generated_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "policy": {"top": args.top, "min_views": args.min_views,
                   "english_only": english_only,
                   "rank_by": "views_per_day × (源站爆款 ? 1.5 : 1)"},
        "dramas": [{"name": r["name"], "drama_key": r["drama_key"],
                    "score": r["score"], "views_total": r["views_total"],
                    "views_per_day": r["views_per_day"], "videos": r["videos"],
                    "source_hit": r["source_hit"], "why": r["why"]} for r in hot],
        "all": out_rows,
    }
    dest = path_in(cfg, strat.get("hot_dramas_file", "data/hot_dramas.json"))
    if args.dry_run:
        print(f"\n（--dry-run：未写入 {dest}）")
    else:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n✅ 已写入 {dest}（热门剧 {len(hot)} 部）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
