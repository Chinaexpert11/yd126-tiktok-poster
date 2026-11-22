from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class VideoItem:
    uid: str
    title: str
    path: Path
    description: str = ""
    source_url: str = ""
    hashtags: list[str] = field(default_factory=list)
    size_bytes: int = 0
    # 原始素材文件（预处理之前）的 hash，去重就认它。
    # 不能等到归档时再算 —— 那时文件已经被预处理改过名、改了内容，
    # 算出来的 hash 跟下一轮「刚下载完的原始文件」对不上，去重会永久失效。
    file_hash: str = ""
    # ---- 分平台推广链接 ----
    # 任务详情页底部有 Facebook / TikTok / Instagram 三个标签，
    # **每个标签给的「短剧推广链接」是不一样的**（同一个剧、不同渠道码）。
    # 实测同一个任务：Facebook=M0umY6JlNW、TikTok=XTAtn8C6ZC、Instagram=HwZXjrynpT。
    # 以前只读默认标签（Facebook）的链接，等于发到 TikTok 的内容挂的是 Facebook 的码。
    # key 用小写平台名：facebook / tiktok / instagram（youtube 没有对应标签，
    # 取不到就回落到 source_url）。
    promo_links: dict[str, str] = field(default_factory=dict)
    promo_texts: dict[str, str] = field(default_factory=dict)


@dataclass
class PublishResult:
    platform: str
    ok: bool
    post_id: str = ""
    post_url: str = ""
    error: str = ""
    note: str = ""
    # 评论（推广链接）投放结果："" = 未开启；"ok" / "pinned" / "failed: ..."
    # 2026-10-12 新增：平台官方建议把短剧推广链接放在视频评论区置顶。
    # 评论失败**不影响**发布是否成功（发布成功就是成功）。
    comment: str = ""
