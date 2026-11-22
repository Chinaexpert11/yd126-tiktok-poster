"""素材旁车元数据（sidecar）。

## 为什么必须有这个东西

平台给的「推广链接 / 推广文案 / 剧名」**只存在于任务详情页里**，下载完就没了。
而流水线有两条素材入口：

    A) collect_from_source —— 抓取时能同时拿到元数据，没问题；
    B) collect_from_inbox  —— 兜底通道，只能看到文件名（task331672.mp4）。

一旦素材从 downloads 被搬进 inbox（或者你自己丢个 mp4 进去），
元数据就丢了 → 发出去的视频**没有推广链接** → 观众点不进来 → 分成算不到你头上。

所以：**下载时就把元数据写成同名 .json 落在视频旁边**，两条通道都能读到。

命名规则：`task331672.mp4` → `task331672.mp4.json`
（用「原名 + .json」而不是「换后缀」，这样视频和旁车永远同名同目录，
 也不会跟别的 .json 撞名。）
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

# 旁车里保留的字段。多写的字段一律丢弃，避免把乱七八糟的东西带进发布文案。
FIELDS = (
    "source_id",      # 台账主键，如 task331672
    "task_id",        # 平台任务 id
    "title",          # 发布用标题（优先取真剧名）
    "drama_name",     # 中文剧名（如 "The Hidden Queen: ..."）
    "drama_id",       # 剧方剧 ID
    "online_at",      # 上线时间
    "language",       # 语言
    # 第几集（2026-10-12 新增）。详情页有「剧集信息」条，热门剧要把免费集全发；
    # 老旁车没有这个字段 → 一律按第 1 集处理。
    "episode",
    "episode_count",  # 这部剧一共给了多少集（免费集总数）
    "page_url",       # 详情页地址
    "promo_link",     # 短剧推广链接（平台建议：放视频评论区置顶）
    "app_promo_link", # APP 推广链接（平台建议：放个人账号主页）
    "promo_text",     # 平台给的整段推广文案（里面自带链接和 #NetShort）
    # 分平台的一套链接/文案（详情页 Facebook/TikTok/Instagram 三个标签各一套，
    # 链接不同 —— 发 TikTok 必须用 tiktok 那套，否则挂的是别的渠道的码）。
    # 结构：{"tiktok": "https://abroad.yd126.com/ab_short/...", "facebook": ...}
    "promo_links",
    "promo_texts",
)


def sidecar_path(video: Path) -> Path:
    return Path(str(video) + ".json")


def write_sidecar(video: Path, meta: dict) -> Path | None:
    """把元数据写到视频旁边。失败不抛异常 —— 元数据丢了不该让整条流水线挂掉。"""
    try:
        video = Path(video)
        # promo_links / promo_texts 是 dict，不能像字符串那样 `or ""` 兜底，
        # 否则读到 None 时会变成空字符串，下游 .get() 直接 AttributeError。
        payload = {}
        for k in FIELDS:
            v = meta.get(k)
            payload[k] = v if isinstance(v, dict) else (v or "")
        payload["_video"] = video.name
        p = sidecar_path(video)
        p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return p
    except Exception:  # noqa: BLE001
        return None


def read_sidecar(video: Path) -> dict:
    """读旁车；没有 / 坏了就返回 {}，调用方按「无元数据」处理。"""
    p = sidecar_path(video)
    if not p.exists():
        return {}
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def move_sidecar(old: Path, new: Path) -> Path | None:
    """视频换了文件名/目录时（如预处理产出 xxx_norm.mp4），把旁车也复制一份过去。

    ⚠️ 必须是**复制**，不能是移动。
    原始素材（比如 data/inbox 里的那个 mp4）会留在原地，它的旁车也得留在原地 ——
    否则下一轮再读到它时就变成「没有元数据」，发出去的视频会**丢掉推广链接**，
    分成就算不到你头上。实测踩过：跑到一半中断后重跑，inbox 里
    `task331672.mp4.json` 已经被搬走，链接直接没了。
    """
    old_sc = sidecar_path(Path(old))
    if not old_sc.exists():
        return None
    try:
        new_sc = sidecar_path(Path(new))
        new_sc.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(old_sc, new_sc)
        return new_sc
    except Exception:  # noqa: BLE001
        return None


def has_promo(video: Path) -> bool:
    """这个素材到底带没带推广链接？用来在报告里标红提醒。"""
    m = read_sidecar(video)
    return bool((m.get("promo_link") or "").strip() or (m.get("promo_text") or "").strip())


def promo_maps(meta: dict) -> tuple[dict[str, str], dict[str, str]]:
    """从旁车里取出分平台的 (链接表, 文案表)，key 统一成小写平台名。

    旁车是老格式（没有这两个字段）时返回两个空 dict，
    调用方自然回落到 promo_link / promo_text —— 不会因为缺字段报错。
    """
    def _clean(d) -> dict[str, str]:
        out: dict[str, str] = {}
        if isinstance(d, dict):
            for k, v in d.items():
                if isinstance(v, str) and v.strip():
                    out[str(k).strip().lower()] = v.strip()
        return out

    return _clean(meta.get("promo_links")), _clean(meta.get("promo_texts"))
