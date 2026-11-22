#!/usr/bin/env python
"""把「某个平台还没成功」的素材补发一遍（只发那一个平台）。

    python publish_pending.py tiktok              # 补发所有 tiktok 还没成功的素材
    python publish_pending.py tiktok --limit 3    # 最多补 3 条
    python publish_pending.py tiktok --dry-run    # 只演练，不上传、不写台账
    python publish_pending.py tiktok --uid task331672

## 为什么需要这个脚本

台账的去重是**素材级**的：一个素材只要进过 `videos` 表（发过任何平台），
`collect_from_source()` 和 `is_new()` 都会把它挡掉。

后果：某素材 **YouTube 成功、TikTok 失败**（比如当时 TikTok 没登录），
下一轮 `run_daily.py` 根本不会把它放进待办队列 —— **TikTok 永远不会被重试**。
（`tests/test_pipeline.py` 的 [6] 只验证了「失败不会被写成 success」，
没覆盖「采集阶段就把整条素材挡掉」这一层，所以一直没暴露。）

本脚本绕过采集过滤，直接针对指定平台补发。
发布成功会正常写台账（`status=success`），之后 `run_daily.py` 也不会重发。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from src.config import load, path_in  # noqa: E402
from src.model import VideoItem  # noqa: E402
from src.pipeline import Pipeline, setup_logging  # noqa: E402
from src.publishers.base import build_text, pick_promo  # noqa: E402
from src.sidecar import promo_maps, read_sidecar  # noqa: E402

VIDEO_SUFFIX = {".mp4", ".mov", ".m4v", ".webm", ".avi", ".mkv", ".flv"}

# strategy.english_only 的判据词表。2026-10-25 加这道闸门的原因：
# 采集通道（collect_from_source）会按 english_only 过滤语种，但本脚本**绕过采集**，
# 直接扫 downloads 目录 —— 于是西语素材 task373296 一直躺在待补发清单里，
# 差一点就被发出去（用户明确要求只发英语）。
_EN_LANGS = {"英语", "英文", "english", "en", "eng", "en-us", "en_us"}


def lang_allowed(cfg, meta: dict) -> bool:
    """english_only 打开时，非英语素材一律不许补发。

    没有 language 字段的（老旁车 / 没旁车）**放行**：宁可交给后面
    「没有推广链接就跳过」去挡，也不要因为缺字段把正常素材误杀。
    """
    if not bool(cfg.strategy.get("english_only", False)):
        return True
    lang = str(meta.get("language") or "").strip().lower()
    if not lang:
        return True
    return lang in _EN_LANGS


def gather(cfg, platform: str) -> list[VideoItem]:
    """扫 downloads / inbox / published，按 uid 去重，挑出该平台还没成功的。

    同一素材可能同时躺在 downloads、inbox、published 三处，
    优先用 downloads（原始素材），其次 inbox，最后 published（预处理后的）。
    """
    seen: dict[str, VideoItem] = {}
    order = (("download_dir", "data/downloads"),
             ("inbox_dir", "data/inbox"),
             ("published_dir", "data/published"))
    for key, fb in order:
        d = path_in(cfg, cfg.storage.get(key, fb))
        if not d.exists():
            continue
        for p in sorted(d.glob("*")):
            if not (p.is_file() and p.suffix.lower() in VIDEO_SUFFIX):
                continue
            meta = read_sidecar(p)
            uid = (meta.get("source_id") or "").strip() or ("file_" + p.stem)
            if uid in seen:
                continue
            if not lang_allowed(cfg, meta):
                print(f"   ⏭ 跳过非英语素材：{uid}（{meta.get('language')}）")
                continue
            plinks, ptexts = promo_maps(meta)
            seen[uid] = VideoItem(
                uid=uid,
                title=(meta.get("title") or "").strip() or p.stem,
                path=p,
                description=(meta.get("promo_text") or "").strip(),
                source_url=(meta.get("promo_link") or "").strip()
                or (meta.get("page_url") or ""),
                hashtags=list(cfg.publish.get("hashtags", [])),
                size_bytes=p.stat().st_size,
                promo_links=plinks,
                promo_texts=ptexts,
            )
    return list(seen.values())


def main() -> int:
    argv = sys.argv[1:]
    positional = [a for a in argv if not a.startswith("--")]
    if not positional:
        print(__doc__)
        return 2
    platform = positional[0].lower()

    limit = 0
    if "--limit" in argv:
        i = argv.index("--limit")
        if i + 1 < len(argv):
            limit = int(argv[i + 1])
    only_uid = ""
    if "--uid" in argv:
        i = argv.index("--uid")
        if i + 1 < len(argv):
            only_uid = argv[i + 1]
    dry = "--dry-run" in argv

    cfg = load()
    log = setup_logging(cfg)
    if dry:
        cfg.run.dry_run = True

    # cfg 是薄封装（Cfg），只有 .get / 属性访问，没有 .items() —— 用 vars() 取平台名
    plats = cfg.publish.platforms
    names = list(vars(plats).keys()) if hasattr(plats, "__dict__") else []
    enabled = [n for n in names if (plats.get(n) or {}).get("enabled")]
    if platform not in enabled:
        print(f"❌ 平台 {platform} 没启用（当前启用：{', '.join(enabled) or '无'}）")
        print("   要补发就先把 config.yaml 里 publish.platforms.%s.enabled 改成 true" % platform)
        return 2

    pipe = Pipeline(cfg)
    try:
        items = gather(cfg, platform)
        todo = [i for i in items if not pipe.store.publish_done(i.uid, platform)]
        if only_uid:
            todo = [i for i in todo if i.uid == only_uid]
        if limit:
            todo = todo[:limit]

        print(f"扫描到素材 {len(items)} 个；其中 {platform} 还没成功的 {len(todo)} 个"
              f"{'（dry-run，不会真发）' if dry else ''}")
        if not todo:
            print(f"✅ 没有需要补发的 —— {platform} 都已经成功了。")
            return 0

        for it in todo:
            link, _body = pick_promo(it, platform)
            _t, desc = build_text(it, cfg, platform)
            print(f"\n▸ {it.uid}  ({it.path.parent.name}/{it.path.name})")
            print(f"   剧名     : {it.title}")
            print(f"   将用的链接: {link or '❌ 无（这条发出去不计分成）'}")
            if not link:
                print("   ⚠️ 跳过：没有推广链接，发了也白发")
                continue
            res = pipe.publish(it, only={platform})
            for r in res:
                print(f"   → {r.platform} {'✅' if r.ok else '❌'} "
                      f"{r.post_url or r.error or r.note}")
        return 0
    finally:
        pipe.store.close()


if __name__ == "__main__":
    raise SystemExit(main())
