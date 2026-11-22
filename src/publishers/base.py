"""发布器公共基类 + 文案渲染。"""
from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import urlparse

from ..model import PublishResult, VideoItem


# 平台给的所有推广链接（abroad.yd126.com/ab_short/...）
PROMO_LINK_ANY = re.compile(r"https?://abroad\.yd126\.com/ab_short/[\w/.\-]+")


def promo_app_code(link: str) -> tuple[str, str]:
    """从推广链接里拆出 (app, code)：`.../ab_short/<app>/<code>`。

    2026-10-25 新增，给「口令式 CTA」用：TikTok 的文案/评论里链接**不可点击**，
    观众只能看到一串 https，转化率接近 0。所以要在文案最前面写一句
    「打开 X app 搜口令 YYYY」—— 这个动作不需要点任何链接。
    """
    try:
        parts = [x for x in urlparse(link or "").path.split("/") if x]
        if len(parts) >= 3 and parts[0] == "ab_short":
            return parts[1], parts[2]
    except Exception:  # noqa: BLE001
        pass
    return "", ""


def pick_promo(video: VideoItem, platform: str = "") -> tuple[str, str]:
    """挑出该平台该用的 (推广链接, 推广文案)。

    任务详情页底部有一排平台标签，**每个标签各给一套渠道码**，
    所以发到哪个平台就要用哪个平台的链接 —— 挂错了等于把这条内容的流量
    记到别的渠道上。

    ⚠️ 标签是**按任务变的**（2026-09-24 实测）：多数任务是
    Facebook / TikTok / Instagram（3 个），少数任务是
    Facebook / TikTok / **YouTube** / Instagram（4 个，`shortmax` 渠道见过）。
    所以 youtube **有**专属码的时候必须用它，没有才回落默认（source_url）。
    抓取侧靠 `yd126.py::_tag_promo_tabs()` 结构发现，不写死名单。

    找不到平台专属的那套时也回落到默认，绝不返回空链接 ——
    链接丢了这条视频就白发。

    ⚠️ 一个容易漏的坑：平台专属**链接**有、平台专属**文案**没有时，
    如果直接拿默认文案当正文，那段文案里嵌的是**别的平台**的链接，
    结果这条内容同时挂着两个渠道码（而且默认那个通常排在更显眼的位置）。
    所以这种情况下要把正文里的 ab_short 链接统一换成该平台的。
    """
    key = (platform or "").strip().lower()
    links = video.promo_links or {}
    texts = video.promo_texts or {}
    default_link = (video.source_url or "").strip()
    link = (links.get(key) or "").strip() or default_link

    text = (texts.get(key) or "").strip()
    if not text:
        text = (video.description or "").strip()
        if text and link and link != default_link:
            text = PROMO_LINK_ANY.sub(link, text)
    return link, text


def build_text(video: VideoItem, cfg, platform: str = "") -> tuple[str, str]:
    """返回 (title, description)，已按平台安全长度裁剪。

    这里有一条**硬性保证**：只要这个素材有推广链接（video.source_url 是
    abroad.yd126.com/ab_short/... 这种），最终 description 里一定含这条链接。
    因为分成是按「观众从你的链接进来」算的 —— 链接丢了，这条视频就白发了。
    平台给的推广文案通常自带链接；万一带漏了，这里补一行兜底。

    platform 传发布器名字（youtube / tiktok / facebook / instagram），
    用来挑该平台的专属链接与文案；不传就用默认那套。
    """
    p = cfg.publish
    max_len = int(p.get("max_title_len", 90))
    tags = list(video.hashtags or p.get("hashtags", []))
    tag = tags[0] if tags else ""

    raw_title = (video.title or "Untitled").strip()
    title = p.get("title_template", "{title} #{tag}").format(title=raw_title, tag=tag)
    title = re.sub(r"\s+", " ", title).strip()
    if not tag:
        # 模板是 "{title} #{tag}"，tag 为空时会留下一个孤零零的 "#"
        title = re.sub(r"[#\s]+$", "", title).strip()
    if len(title) > max_len:
        title = title[: max_len - 1].rstrip() + "…"

    link, body = pick_promo(video, platform)

    # ---- 口令式 CTA（2026-10-25）----
    # 为什么加：TikTok 的简介和评论里，链接是**纯文本、不可点击**（平台限制）。
    # 观众看到一长串 https 只能手动复制到浏览器 —— 手机上这个动作的流失率极高，
    # 于是出现「有播放量、零点击、零分成」。真正可执行的动作是「打开 app 搜口令」，
    # 口令本身是 6 位短码，比复制 URL 容易得多。
    cta = ""
    cta_tpl = str(p.get("cta_template") or "").strip()
    if cta_tpl and link and is_promo_link(link):
        app, code = promo_app_code(link)
        if code:
            cta = cta_tpl.format(app=app, code=code)

    hashtags = " ".join("#" + t.lstrip("#") for t in tags)
    desc_tpl = p.get("description_template",
                     "{title}\n\n{cta}\n\n{description}\n\n{hashtags}")
    desc = desc_tpl.format(
        title=raw_title, cta=cta, description=body or "", hashtags=hashtags
    ).strip()

    # 平台给的推广文案里话题标签写成 "# NetShort"（井号后有空格），
    # 这样平台不会把它识别成话题，等于白发一个标签。统一收紧。
    desc = re.sub(r"#\s+", "#", desc)

    # ---- 推广链接兜底：描述里没出现链接就补上 ----
    if link and is_promo_link(link) and link not in desc:
        line = str(p.get("link_line", "👉 Watch more: {link}")).format(link=link)
        desc = f"{desc}\n\n{line}".strip()
    return title, re.sub(r"\n{3,}", "\n\n", desc).strip()


def is_promo_link(url: str) -> bool:
    """是不是平台给的推广链接（只有这种链接的点击才算你的分成）。"""
    return bool(re.match(r"https?://abroad\.yd126\.com/ab_short/", url or ""))


class Publisher:
    name = "base"
    # 该平台能接受的最大文件（字节），超出先跳过并提示
    max_bytes = 500 * 1024 * 1024

    def __init__(self, cfg, logger):
        self.cfg = cfg
        self.log = logger
        self.opts = cfg.publish.platforms.get(self.name, {}) or {}

    @property
    def enabled(self) -> bool:
        return bool(self.opts.get("enabled", False))

    def is_configured(self) -> tuple[bool, str]:
        """子类覆写：检查凭据是否齐全，返回 (ok, 缺失项说明)。"""
        raise NotImplementedError

    def publish(self, video: VideoItem) -> PublishResult:
        raise NotImplementedError

    def _guard(self, video: VideoItem):
        p = Path(video.path)
        if not p.exists():
            return PublishResult(self.name, False, error=f"文件不存在：{p}")
        if p.stat().st_size > self.max_bytes:
            return PublishResult(
                self.name, False,
                error=f"文件 {p.stat().st_size/1e6:.1f}MB 超过该平台上限 {self.max_bytes/1e6:.0f}MB")
        return None

    def dry(self, video: VideoItem, title: str, desc: str) -> PublishResult:
        self.log.info("[DRY-RUN] %s ← %s | 标题: %s", self.name, video.path.name, title)
        return PublishResult(self.name, True, post_id="dry-run",
                             post_url="", note="dry_run（未真实上传）")
