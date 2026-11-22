"""Facebook 主页视频发布（Graph API）。

准备：Meta 开发者后台 → 应用 → 取 Page Access Token
权限：pages_manage_posts、pages_read_engagement、publish_video
.env 填 FB_PAGE_ID 与 FB_PAGE_ACCESS_TOKEN。
（长期令牌：把短期令牌换成 60 天长期令牌，生产环境建议用 System User Token）
"""
from __future__ import annotations

import os
import time

import requests

from .base import Publisher, build_text
from ..model import PublishResult, VideoItem

class FacebookPublisher(Publisher):
    name = "facebook"
    max_bytes = 10 * 1024 * 1024 * 1024

    def __init__(self, cfg, logger):
        super().__init__(cfg, logger)
        # Meta 的 API 版本会过期（v23.0 已于 2026-06-09 停服），从 config 读，别硬编码
        v = (cfg.get("graph_api_version") or "v25.0").strip()
        self.api = f"https://graph-video.facebook.com/{v}"

    def is_configured(self):
        missing = [k for k in ("FB_PAGE_ID", "FB_PAGE_ACCESS_TOKEN") if not os.getenv(k)]
        if missing:
            return False, "缺少环境变量：" + ", ".join(missing)
        return True, ""

    def publish(self, video: VideoItem) -> PublishResult:
        bad = self._guard(video)
        if bad:
            return bad

        ok, why = self.is_configured()
        title, desc = build_text(video, self.cfg, self.name)

        # dry_run 先于凭据检查：演练时照样告诉你“会发什么”
        if self.cfg.run.get("dry_run"):
            return self.dry(video, title, desc)

        if not ok:
            return PublishResult(self.name, False, error=f"未配置：{why}")

        page_id = os.getenv("FB_PAGE_ID", "")
        token = os.getenv("FB_PAGE_ACCESS_TOKEN", "")
        last_err = ""
        for attempt in range(int(self.cfg.policy.get("max_retries", 2)) + 1):
            try:
                with open(video.path, "rb") as f:
                    r = requests.post(
                        f"{self.api}/{page_id}/videos",
                        data={
                            "title": title,
                            "description": desc[:5000],
                            "access_token": token,
                        },
                        files={"source": (video.path.name, f, "video/mp4")},
                        timeout=1800,
                    )
                js = r.json()
                if r.status_code < 400 and js.get("id"):
                    return PublishResult(self.name, True, post_id=js["id"],
                                         post_url=f"https://www.facebook.com/{js['id']}")
                last_err = f"{r.status_code}: {r.text[:300]}"
            except Exception as e:  # noqa: BLE001
                last_err = str(e)
            self.log.warning("Facebook 上传第 %d 次失败：%s", attempt + 1, last_err)
            time.sleep(int(self.cfg.policy.get("retry_backoff_sec", 20)))

        return PublishResult(self.name, False, error=last_err)
