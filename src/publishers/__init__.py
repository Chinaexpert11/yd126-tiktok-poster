from .base import Publisher, build_text
from .facebook import FacebookPublisher
from .instagram import InstagramPublisher
from .tiktok import TikTokPublisher
from .youtube import YouTubePublisher
from .web import TikTokWebPublisher, WebPublisher, YouTubeWebPublisher

# 官方 API 实现（需要去开发者后台建应用拿凭据）
ALL = {
    "tiktok": TikTokPublisher,
    "youtube": YouTubePublisher,
    "facebook": FacebookPublisher,
    "instagram": InstagramPublisher,
}

# 网页会话实现（只需在浏览器里登录一次，不用申请任何开发者应用）
WEB = {
    "youtube": YouTubeWebPublisher,
    "tiktok": TikTokWebPublisher,
}


def build_all(cfg, logger):
    """按 publish.mode 选实现：browser 模式下 youtube/tiktok 换成网页版。"""
    mode = str((cfg.publish.get("mode") if hasattr(cfg, "publish") else "") or "api").strip().lower()
    table = dict(ALL)
    if mode == "browser":
        table.update(WEB)
        logger.info("发布模式 = browser（网页会话）：youtube / tiktok 走网页上传；"
                    "facebook / instagram 仍需 Graph API 凭据")
    elif mode != "api":
        logger.warning("未知的 publish.mode=%r，回退到 api 模式", mode)
    return {name: cls(cfg, logger) for name, cls in table.items()}


__all__ = ["Publisher", "build_text", "ALL", "WEB", "build_all",
           "TikTokPublisher", "YouTubePublisher", "FacebookPublisher",
           "InstagramPublisher", "WebPublisher", "YouTubeWebPublisher", "TikTokWebPublisher"]
