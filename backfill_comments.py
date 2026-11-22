#!/usr/bin/env python
"""给**已经发布过**的视频补发评论区推广链接（2026-10-12 用户要求）。

背景：平台官方建议「短剧推广链接放推广平台视频评论区置顶」。
之前只写在简介里 —— 观众点不到，于是「有观看量、没链接点击、没分成」。
这个脚本把历史约 100 条视频逐条补上评论（可选置顶）。

    python backfill_comments.py --dry-run            # 先看要处理哪些，不发
    python backfill_comments.py --platform youtube --limit 1   # 只试 1 条
    python backfill_comments.py                      # 全量补发（YouTube + TikTok）

特性：
  · 断点续跑：已评论过的（`data/comment_ledger.json`）自动跳过；
  · 限速：默认每条之间停 `--sleep` 秒，降低风控风险；
  · 幂等：同一条视频不会重复评论；
  · 只发评论，**绝不**改动视频本身（不删、不改描述、不改可见性）。

⚠️ 这是**写操作**（真的会在你的视频下发评论）。先跑 --dry-run 或 --limit 1 确认。
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from src.config import load, path_in  # noqa: E402
from src.comments import CommentLedger  # noqa: E402
from src.model import VideoItem  # noqa: E402
from src.pipeline import setup_logging  # noqa: E402
from src.sidecar import promo_maps, read_sidecar, sidecar_path  # noqa: E402


def build_item(uid: str, title: str, local_path: str) -> VideoItem:
    p = Path(local_path)
    meta = read_sidecar(p) if p.exists() else {}
    plinks, ptexts = promo_maps(meta)
    link = (meta.get("promo_link") or "").strip()
    return VideoItem(
        uid=uid,
        title=(meta.get("title") or title or uid),
        path=p,
        description=(meta.get("promo_text") or "").strip(),
        source_url=link or (meta.get("page_url") or ""),
        hashtags=[],
        promo_links=plinks,
        promo_texts=ptexts,
    )


def load_rows(cfg, platform: str) -> list[dict]:
    db = path_in(cfg, cfg.storage.get("state_db", "data/state.db"))
    con = sqlite3.connect(str(db))
    con.row_factory = sqlite3.Row
    rows = [dict(r) for r in con.execute(
        "select p.video_uid, p.post_id, p.post_url, v.title, v.local_path "
        "from publishes p join videos v on v.uid = p.video_uid "
        "where p.platform=? and p.status='success' order by p.id desc", (platform,))]
    con.close()
    return rows


def tiktok_url_map(cfg) -> dict[str, str]:
    """从 logs/tiktok_ledger_audit.json 读 uid → 线上视频链接（补 post_id 缺失）。"""
    out: dict[str, str] = {}
    f = Path(cfg._root) / "logs" / "tiktok_ledger_audit.json"
    try:
        d = json.loads(f.read_text(encoding="utf-8"))
        for m in d.get("matched") or []:
            if m.get("uid") and m.get("url"):
                out[m["uid"]] = m["url"]
    except Exception:  # noqa: BLE001
        pass
    return out


def main() -> int:
    # ⚠️ stdout 重定向到文件时 Python 默认是**块缓冲**（8KB 才落一次盘）。
    # 实测 2026-10-12：脚本被杀时缓冲区没刷 → 台账都写了 14 条，日志却是空的，
    # 排查时完全瞎掉。改成行缓冲，每行立刻可见。
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:  # noqa: BLE001
        pass

    ap = argparse.ArgumentParser()
    ap.add_argument("--platform", default="", help="youtube / tiktok；留空 = 两个都做")
    ap.add_argument("--limit", type=int, default=0, help="每个平台最多处理几条")
    ap.add_argument("--uid", default="", help="只处理某一条素材")
    ap.add_argument("--sleep", type=float, default=12.0, help="两条之间的间隔秒数")
    ap.add_argument("--cooldown", type=float, default=300.0,
                    help="TikTok 视频页连续打不开时，自动暂停多少秒（默认 300）")
    ap.add_argument("--max-cooldowns", type=int, default=8,
                    help="最多自动冷却几次；超过就停下来交给人处理")
    ap.add_argument("--dry-run", action="store_true", help="只列清单，不发评论")
    ap.add_argument("--skip-failed", action="store_true",
                    help="连上次评论失败的也跳过（默认会重试失败项）")
    args = ap.parse_args()

    cfg = load()
    log = setup_logging(cfg)
    if not (cfg.publish.get("comment", {}) or {}).get("enabled", False):
        print("⚠️ config.yaml 里 publish.comment.enabled = false，评论功能没开。")
        print("   仍然继续（本次是显式补发），但请确认这是你要的。")

    platforms = [args.platform] if args.platform else ["youtube", "tiktok"]
    led = CommentLedger(Path(cfg._root) / "data" / "comment_ledger.json")
    tt_map = tiktok_url_map(cfg)

    print("=" * 74)
    print("历史视频补发评论 —— 评论区放该平台专属的短剧推广链接")
    print(f"评论台账已有 {len(led)} 条记录")
    print("=" * 74)

    grand_ok = grand_skip = grand_fail = 0
    for platform in platforms:
        rows = load_rows(cfg, platform)
        if args.uid:
            rows = [r for r in rows if r["video_uid"] == args.uid]

        todo = []
        for r in rows:
            post_id = (r["post_id"] or "").strip()
            post_url = (r["post_url"] or "").strip()
            if platform == "tiktok":
                if not post_id:
                    u = tt_map.get(r["video_uid"], "")
                    if u:
                        post_url = u
                        post_id = u.rstrip("/").rsplit("/", 1)[-1]
                else:
                    post_url = post_url or f"https://www.tiktok.com/@chinaexpert11/video/{post_id}"
            if platform == "youtube" and not post_id:
                m = re.search(r"(?:watch\?v=|youtu\.be/)([\w\-]{6,})", post_url)
                post_id = m.group(1) if m else ""
            if not post_id:
                continue
            # 只有**成功**过的才跳过；失败过的默认要重试（补发本来就该重试失败项）。
            # --skip-failed 时连失败过的也跳过（想先跑一遍「只补没碰过的」时用）。
            # 「视频已删除」是终态：oEmbed 400、主页/Studio 都没有，永远发不了，
            # 每轮重试只是白烧两次页面加载——直接永久跳过。
            rec = led.get(platform, post_id)
            if rec.get("ok") or (rec and args.skip_failed):
                grand_skip += 1
                continue
            if (rec.get("note") or "").startswith("视频已删除"):
                grand_skip += 1
                continue
            todo.append({**r, "post_id": post_id, "post_url": post_url})

        if args.limit:
            todo = todo[: args.limit]

        print(f"\n--- {platform}：已发布 {len(rows)} 条 → 需要补评论 {len(todo)} 条"
              f"（已跳过 {len(rows) - len(todo)}）---")
        for t in todo[:80]:
            print(f"   · {t['video_uid']:<14} {t['post_id']:<22} {(t['title'] or '')[:36]}")
        if len(todo) > 80:
            print(f"   … 还有 {len(todo) - 80} 条")

        if args.dry_run or not todo:
            continue

        # ---- 单会话循环，别每条都开一次浏览器 ----
        if platform == "youtube":
            from src.publishers.web import YouTubeWebPublisher as P
        else:
            from src.publishers.web import TikTokWebPublisher as P

        pub = P(cfg, log)
        pub.start()
        try:
            if not pub.ensure_login():
                print(f"❌ {platform} 未登录，跳过（先跑 login_platforms.py {platform}）")
                continue
            page_block_streak = 0   # 连续多少个视频页打不开（TikTok 限流特征）
            cooldowns = 0           # 已自动冷却几次
            streak: list[str] = []  # 连续同因失败（熔断用）
            for i, t in enumerate(todo, 1):
                # ---- TikTok 视频页限流时的自我冷却 ----
                # 实测 2026-10-12：连续访问约 13 个视频页后，TikTok 就开始
                # 返回打不开的页面（URL 对，但 `feed-video` 不渲染）。
                # 这时候不该把它记成失败（评论根本没试）一路狂奔，
                # 而该停下来歇几分钟再续，否则既污染台账又延长限流。
                if platform == "tiktok" and page_block_streak >= 2:
                    if cooldowns >= args.max_cooldowns:
                        print(f"  ⛔ 已自动冷却 {cooldowns} 次仍打不开 TikTok 视频页"
                              f"（剩 {len(todo) - i + 1} 条）—— 限流没缓解，"
                              f"先停，过 30 分钟以上再跑")
                        break
                    cooldowns += 1
                    print(f"  🧊 TikTok 视频页连续打不开，自动冷却 "
                          f"{int(args.cooldown)} 秒（第 {cooldowns} 次）…")
                    time.sleep(args.cooldown)
                    page_block_streak = 0
                    streak = []

                item = build_item(t["video_uid"], t["title"], t["local_path"])
                text = pub.comment_text(item)
                if not text:
                    print(f"  [{i}/{len(todo)}] {t['video_uid']} ⚠️ 没有可用的推广链接，跳过")
                    grand_fail += 1
                    continue
                try:
                    ok, note = pub.comment_on(item, t["post_id"], t["post_url"])
                except Exception as e:  # noqa: BLE001
                    ok, note = False, f"{type(e).__name__}: {e}"
                print(f"  [{i}/{len(todo)}] {t['video_uid']:<14} "
                      f"{'✅' if ok else '❌'} {note}", flush=True)
                if ok:
                    grand_ok += 1
                    page_block_streak = 0
                else:
                    grand_fail += 1
                    # 视频页打不开属于限流，不写失败台账（下轮还会重试）
                    if "没能打开 TikTok 视频页" in note:
                        page_block_streak += 1
                    else:
                        page_block_streak = 0
                        led.mark(platform, t["post_id"], t["video_uid"], False, False, note)
                        led.save()
                # ---- 浏览器/页面没了就别再硬撑 ----
                # 实测 2026-10-12：一轮被中断后，Chrome 进程还活着但页面已关闭，
                # 循环又把后面 42 条全记成 `TargetClosedError` 失败 ——
                # 既污染台账（看着像试过 42 次），又白跑。
                if "TargetClosed" in note or "BrowserClosed" in note:
                    print(f"  ⛔ 浏览器会话已关闭，停止本平台（剩 {len(todo) - i} 条未处理）")
                    break

                # ---- 熔断：连续多条同因失败说明是系统性问题，别把整批烧光 ----
                if ok:
                    streak = []
                else:
                    streak.append(note)
                    if len(streak) >= 6 and page_block_streak == 0:
                        print(f"  ⛔ 连续 {len(streak)} 条失败（{note[:60]}），"
                              f"先停止排查；剩 {len(todo) - i} 条未处理")
                        break
                if i < len(todo):
                    time.sleep(args.sleep)
        finally:
            pub.close()

    print("\n" + "=" * 74)
    print(f"补评论结束：成功 {grand_ok} / 跳过 {grand_skip} / 失败 {grand_fail}")
    print(f"评论台账：{Path(cfg._root) / 'data' / 'comment_ledger.json'}")
    if args.dry_run:
        print("（--dry-run：一条都没发）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
