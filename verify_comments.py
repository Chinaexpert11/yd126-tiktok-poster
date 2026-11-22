#!/usr/bin/env python
"""只读线上复核：某条视频的评论区里，有没有我们那条带推广链接的评论。

铁律：发布/补评论脚本自己的结论不算数 —— 必须重新开一个会话去线上数。
YouTube 侧：滚到评论区，按「忽略空白」匹配推广链接，并读出置顶状态。
TikTok  侧：打开评论面板，数 [data-e2e='comment-level-1'] 里的推广链接。

    python verify_comments.py                                   # 默认 TikTok 那条
    python verify_comments.py --platform youtube lCBH03muu8E
    python verify_comments.py --platform youtube               # 全部 YouTube
    python verify_comments.py --platform tiktok               # 全部 TikTok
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
from src.publishers.web import (TikTokWebPublisher,  # noqa: E402
                                YouTubeWebPublisher)

YT_SCROLL_TO_COMMENTS = r"""
() => {
  const c = document.querySelector('#comments') || document.querySelector('ytd-comments');
  if (c) { c.scrollIntoView({block: 'start'}); return true; }
  window.scrollBy(0, 1200); return false;
}
"""


def _squash(s: str) -> str:
    return re.sub(r"\s+", "", s or "")


def rows_for(cfg, platform: str) -> list[dict]:
    db = path_in(cfg, cfg.storage.get("state_db", "data/state.db"))
    con = sqlite3.connect(str(db))
    con.row_factory = sqlite3.Row
    try:
        rs = [dict(r) for r in con.execute(
            "select p.video_uid, p.post_id, p.post_url, v.title, v.local_path "
            "from publishes p join videos v on v.uid = p.video_uid "
            "where p.platform=? and p.status='success' order by p.id desc", (platform,))]
    finally:
        con.close()
    return rs


def yt_vid(r: dict) -> str:
    pid = (r.get("post_id") or "").strip()
    if pid:
        return pid
    m = re.search(r"(?:youtu\.be/|[?&]v=)([\w-]{6,})", r.get("post_url") or "")
    return m.group(1) if m else ""


def check_youtube(cfg, log, pub, vid: str, want_link: str) -> dict:
    p = pub.page
    try:
        p.goto(f"https://www.youtube.com/watch?v={vid}",
               wait_until="domcontentloaded", timeout=90000)
    except Exception:  # noqa: BLE001
        pass
    p.wait_for_timeout(4000)
    out: dict = {}
    # ⚠️ 评论发出去后，**服务端要几秒到几分钟才对「新开的会话」可见**
    # （实测 2026-10-12：批处理结束 65 秒后抽验，8 条全查不到；
    #   8 分钟后再查，同 8 条全都在）。所以这里要多轮 + 中途 reload，
    #   否则会把「已发但还没传播到」误判成「没发」——又是一次假阴性。
    for r in range(6):
        try:
            p.evaluate(YT_SCROLL_TO_COMMENTS)
        except Exception:  # noqa: BLE001
            pass
        p.wait_for_timeout(3000)
        try:
            out = p.evaluate(r"""
            () => {
              const sq = (s) => (s || '').replace(/\s+/g, '');
              // ⚠️ 新版 YouTube 里一条评论 = ytd-comment-thread-renderer
              //    里嵌一个 ytd-comment-view-model。两个选择器都取会把同一条
              //    评论数两遍（实测 评论数=2 实际只有 1 条）。
              //    计数只认外层 thread-renderer；文本对照两个都查。
              const outer = [...document.querySelectorAll('ytd-comment-thread-renderer')];
              const all = [...document.querySelectorAll(
                 'ytd-comment-thread-renderer, ytd-comment-view-model')];
              const textOf = (t) => {
                const bodyEl = t.querySelector('#comment-content')
                              || t.querySelector('ytd-attributed-string') || t;
                return (bodyEl.innerText || '').replace(/\s+/g, ' ').trim();
              };
              const pinned = /Pin|置顶/.test((outer[0]||{}).innerText || '');
              const threads = all.map(t => ({
                  author: ((t.querySelector('#author-text')||{}).innerText||'').trim(),
                  text: textOf(t),
                  pinned: /Pin|置顶/.test(t.innerText || ''),
              })).filter((t, i, a) =>
                  !a.slice(0, i).some(x => x.text && x.text === t.text));
              const desc = (document.querySelector('#description')
                         || document.querySelector('#description-inline-expander')
                         || {}).innerText || '';
              return {threadsN: outer.length, threads: threads.slice(0, 6),
                      descHasLink: false, descHead: desc.slice(0, 60),
                      ourPinned: pinned};
            }
            """) or {}
        except Exception:  # noqa: BLE001
            out = {}
        if out.get("threadsN") and any(t.get("text") for t in out.get("threads", [])):
            break
        # 第 3、5 轮还没渲染出来：重载一次页面，逼它重新去服务端取评论区
        if r in (2, 4):
            try:
                p.goto(f"https://www.youtube.com/watch?v={vid}",
                       wait_until="domcontentloaded", timeout=90000)
            except Exception:  # noqa: BLE001
                pass
            p.wait_for_timeout(4000)
    want = _squash(want_link)
    hits = [t for t in out.get("threads", []) if want and want in _squash(t.get("text", ""))]
    out["hasWanted"] = bool(hits)
    out["hitN"] = len(hits)
    out["want"] = want_link
    out["pinnedHasWanted"] = bool(hits) and all(t.get("pinned") for t in hits)
    out["descHasWanted"] = False   # 简介不算，钢厂里只说评论区
    return out


def check_tiktok(cfg, log, pub, url: str, want_link: str) -> dict:
    """复核一条 TikTok 视频的评论区。

    ⚠️ 两个坑（2026-10-12 实测）：
      1) 评论面板**默认不渲染**，单次 `_try_click(COMMENT_OPEN)` 经常点不开；
         必须用 `_tt_open_comment_panel()`（重试到输入框出现为止）。
      2) `[data-e2e='comment-count']` **数字是假的/不更新** ——
         实测 countText=0 但评论区里明明有 1 条我们的评论。
         所以评论数只能当参考，**判据必须是评论文本里有没有我们的链接**。
    """
    p = pub.page
    if not pub._tt_open_video_page(url):
        return {"err": "打不开视频页"}
    panel = pub._tt_open_comment_panel()
    p.wait_for_timeout(2500)
    info: dict = {"panel": panel}
    for r in range(3):
        try:
            info = p.evaluate(r"""
            () => {
              const sq = (s) => (s || '').replace(/\s+/g, '');
              const items = Array.from(document.querySelectorAll("[data-e2e='comment-level-1']"))
                 .map(e => (e.innerText || '').replace(/\s+/g, ' ').slice(0, 160).trim());
              return {n: items.length, items: items.slice(0, 5),
                      count: ((document.querySelector("[data-e2e='comment-count']")||{}).innerText||'').trim(),
                      bodySquash: sq(document.body.innerText || '')};
            }
            """) or {}
            info["panel"] = panel
        except Exception:  # noqa: BLE001
            info = {"panel": panel}
        if info.get("n"):
            break
        if not pub._tt_open_comment_panel():
            break
        p.wait_for_timeout(2500)
    want = _squash(want_link)
    hits = [t for t in info.get("items", []) if want and want in _squash(t)]
    info["hasWanted"] = bool(hits)
    info["hitN"] = len(hits)
    info["want"] = want_link
    return info


def promo_link_for(cfg, platform: str, local_path: str, uid: str = "") -> str:
    """这条素材在该平台上**该用**的推广链接。

    ⚠️ 一定不能拿旁车的 `promo_link`（那是**默认码**）当期望值：
    平台标签是按任务变的，多数任务只有默认一套码，但少数任务
    （如 shortmax 渠道）有 Facebook/TikTok/**YouTube**/Instagram 四个独立码。
    实测 2026-10-12：评论用的是 YouTube 专属码 78hNSls1RW，
    而旁车默认码是 msk5JFFNle —— 拿默认码去核对会一直误报「没看到」。
    这里必须走 `pick_promo(video, platform)`，和发布器用同一套逻辑。
    """
    from src.model import VideoItem
    from src.publishers.base import pick_promo
    from src.sidecar import read_sidecar
    p = Path(local_path)
    meta = read_sidecar(p) if p.exists() else {}
    link = (meta.get("promo_link") or "").strip()
    v = VideoItem(
        uid=uid or (meta.get("uid") or ""),
        title=meta.get("title") or "",
        path=p,
        description=(meta.get("promo_text") or "").strip(),
        source_url=link or (meta.get("page_url") or ""),
        hashtags=[],
        promo_links=(meta.get("promo_links") or {}),
        promo_texts=(meta.get("promo_texts") or {}),
    )
    got, _text = pick_promo(v, platform)
    return (got or "").strip()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("target", nargs="?", default="", help="video id / 视频URL；留空=全部")
    ap.add_argument("--platform", choices=["youtube", "tiktok"], default="tiktok")
    ap.add_argument("--uid", default="", help="只查某条素材")
    ap.add_argument("--sample", type=int, default=0,
                    help="随机抽 N 条复核（用于抽查，不必全查）")
    args = ap.parse_args()

    cfg = load()
    log = setup_logging(cfg)
    rows = rows_for(cfg, args.platform)
    if args.uid:
        rows = [r for r in rows if r["video_uid"] == args.uid]
    if args.target:
        rows = [r for r in rows
                if args.target in (r["post_id"] or "") or args.target in (r["post_url"] or "")]
    if not rows:
        print("没有匹配的已发布记录")
        return 1
    if args.sample and args.sample < len(rows):
        import random
        rows = random.sample(rows, args.sample)
        print(f"（随机抽 {len(rows)} 条复核）")

    cls = YouTubeWebPublisher if args.platform == "youtube" else TikTokWebPublisher
    pub = cls(cfg, log)
    ok_n = miss_n = 0
    try:
        pub.start()
        if not pub.ensure_login():
            print("❌ 未登录")
            return 1
        for i, r in enumerate(rows, 1):
            want = promo_link_for(cfg, args.platform, r["local_path"] or "", r["video_uid"] or "")
            head = f"[{i}/{len(rows)}] {r['video_uid']} {(r['title'] or '')[:30]}"
            if args.platform == "youtube":
                vid = yt_vid(r)
                if not vid:
                    print(f"{head} ⚠️ 无 video id，跳过")
                    continue
                out = check_youtube(cfg, log, pub, vid, want)
            else:
                url = (r["post_url"] or "").strip() or (
                    f"https://www.tiktok.com/@{pub._handle()}/video/{r['post_id']}")
                out = check_tiktok(cfg, log, pub, url, want)
            good = bool(out.get("hasWanted"))
            ok_n += int(good)
            miss_n += int(not good)
            print(f"{head} {'✅ 评论在' if good else '⚠️ 评论里没看到'} "
                  f"评论数={out.get('n') or out.get('threadsN') or '?'} "
                  f"匹配={out.get('hitN', 0)} "
                  f"含链接评论已置顶={out.get('pinnedHasWanted')} "
                  f"链接={want[:60]}")
            if not good:
                firsts = out.get("threads") or out.get("items") or []
                for t in firsts[:3]:
                    txt = t.get("text") if isinstance(t, dict) else t
                    print(f"      现存评论：{str(txt)[:110]!r}")
    finally:
        pub.close()

    print(f"\n复核完成：✅ {ok_n} / ⚠️ {miss_n}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
