#!/usr/bin/env python
"""线上挂码复核：已发布出去的视频，**线上描述里挂的到底是不是这个平台的码**。

    python check_live_codes.py                  # 全部 YouTube 记录
    python check_live_codes.py --limit 5        # 只看最近 5 条
    python check_live_codes.py --uid task365776
    python check_live_codes.py --json           # 机器读

为什么需要它（2026-09-27 才补上的一层）：
  oEmbed 200 只能证明「视频公开可见」，**证明不了挂的码对不对**。
  而码挂错是最静默的一类事故 —— 视频照发、播放照涨，但流量记到了
  **别的渠道**头上，等于白发。2026-09-24 就出过两条 YouTube 挂 Facebook 码
  （`ZhJt4m7zViw` / `xbOtxoXqWwo`），是人工比对才发现的，没有任何脚本在查。

做法：抓线上 watch 页面 → 抽出里面所有 ab_short 渠道码 → 和「这条素材在
这个平台**应该**用的码」比对。判据和发布时用的是同一个函数
（`src/publishers/base.py::pick_promo`），不会出现「脚本和标准不一致」。

⚠️ 只读：不发、不改、不删任何线上内容。
⚠️ 隐私：只输出渠道码和布尔判断，**不打印文案全文**。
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
from src.model import VideoItem  # noqa: E402
from src.publishers.base import pick_promo  # noqa: E402
from src.sidecar import promo_maps, read_sidecar  # noqa: E402

# 线上页面里出现的渠道码，形如 abroad.yd126.com/ab_short/reelshort/Th4x8Yeq4Y
#
# ⚠️ 末尾的 (?!\.\.\.) 是 2026-10-11 加的，别删：
#   YouTube 的 watch 页面里同一段描述会出现**多份副本**，其中一份是给
#   meta/预览用的**截断版**，链接被截成 `ab_short/sereal/m...`（只剩首字母）。
#   不加这个断言的话，它会和完整码 `sereal/m0Zs9mU9Bf` 一起被抽出来，
#   于是判成 mixed「对但混了别的码」—— 实际根本没有第二个链接，是同一条的截断影子。
#   （2026-10-11 一轮 3 条 sereal 素材全被这么误报成 FAIL。）
#   只排除紧跟三个点的，普通句号结尾（...link.）不受影响，回溯也不会咬掉末位字符。
LIVE_CODE = re.compile(r"abroad\.yd126\.com/ab_short/([\w\-]+/[\w\-]+)(?!\.\.\.)")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")


def code_of(link: str) -> str:
    """从整条推广链接里取出渠道码（reelshort/Th4x8Yeq4Y）。"""
    m = LIVE_CODE.search(link or "")
    return m.group(1) if m else ""


def fetch(url: str, timeout: int = 30) -> str:
    req = __import__("urllib.request").request.Request(
        url, headers={"User-Agent": UA, "Accept-Language": "en-US,en"})
    with __import__("urllib.request").request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "ignore")


def expected_code(cfg, path: Path, platform: str) -> tuple[str, dict[str, str]]:
    """这条素材在这个平台**应该**挂的码 + 该任务全部平台码（用来查串码）。"""
    meta = read_sidecar(path)
    plinks, ptexts = promo_maps(meta)
    link = (meta.get("promo_link") or "").strip()
    item = VideoItem(
        uid=meta.get("source_id") or path.stem,
        title=(meta.get("title") or "").strip() or path.stem,
        path=path,
        description=(meta.get("promo_text") or "").strip(),
        source_url=link or (meta.get("page_url") or ""),
        hashtags=list(cfg.publish.get("hashtags", [])),
        promo_links=plinks,
        promo_texts=ptexts,
    )
    # 和发布时用同一个函数，避免「校验标准和实际行为不一致」
    return code_of(pick_promo(item, platform)[0]), plinks


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--platform", default="youtube")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--uid", default="")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--sleep", type=float, default=1.5)
    args = ap.parse_args()

    cfg = load()
    db = path_in(cfg, cfg.storage.get("state_db", "data/state.db"))
    con = sqlite3.connect(str(db))
    q = ("select p.video_uid, p.post_url, v.local_path, v.title "
         "from publishes p join videos v on v.uid = p.video_uid "
         "where p.platform=? and p.status='success' order by p.id desc")
    rows = list(con.execute(q, (args.platform,)))
    if args.uid:
        rows = [r for r in rows if r[0] == args.uid]
    if args.limit:
        rows = rows[: args.limit]

    out, bad = [], 0
    for uid, post_url, local_path, title in rows:
        vid = ""
        m = re.search(r"(?:watch\?v=|youtu\.be/)([\w\-]{6,})", post_url or "")
        if m:
            vid = m.group(1)
        rec = {"uid": uid, "title": title, "video_id": vid, "url": post_url}
        if not vid:
            rec["status"] = "no_video_id"
            bad += 1
            out.append(rec)
            continue

        want, plinks = expected_code(cfg, Path(local_path), args.platform)
        try:
            html = fetch(f"https://www.youtube.com/watch?v={vid}")
        except Exception as e:  # 网络/限流：不算通过，明确标出来
            rec.update(status="fetch_error", want=want, error=type(e).__name__)
            bad += 1
            out.append(rec)
            time.sleep(args.sleep)
            continue

        live = sorted(set(LIVE_CODE.findall(html)))
        others = {k: code_of(v) for k, v in plinks.items() if k != args.platform}
        stray = [c for c in live if c != want and c in others.values()]
        unknown = [c for c in live if c != want and c not in others.values()]

        if not live:
            status = "no_link"           # 线上一个码都没有 → 白发
        elif want and want in live and not stray and not unknown:
            status = "ok"
        elif want and want in live and (stray or unknown):
            status = "mixed"             # 对了，但还混着别的码
        else:
            status = "wrong"             # 挂的是别的平台的码
        if status != "ok":
            bad += 1
        rec.update(status=status, want=want, live=live, stray=stray, unknown=unknown)
        out.append(rec)
        time.sleep(args.sleep)

    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 1 if bad else 0

    print("=" * 72)
    print(f"线上挂码复核 —— 平台 {args.platform}，共 {len(out)} 条已发布记录")
    print("ok=挂对 / mixed=对但混了别的码 / wrong=挂错 / no_link=没码 / fetch_error=取不到")
    print("=" * 72)
    for r in out:
        mark = {"ok": "✅", "mixed": "⚠️ ", "wrong": "❌",
                "no_link": "❌", "fetch_error": "⏳", "no_video_id": "⏳"}.get(r["status"], "?")
        print(f"{mark} {r['status']:<12} {r['uid']:<12} {r['video_id']:<12} {(r['title'] or '')[:34]}")
        if r["status"] != "ok":
            print(f"      应为: {r.get('want') or '(空)'}")
            print(f"      线上: {r.get('live') or r.get('error') or '(取不到)'}")
    print("-" * 72)
    print(f"挂对 {len(out) - bad} 条 / 有问题 {bad} 条")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
