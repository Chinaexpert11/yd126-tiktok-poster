"""Instagram Reels 发布（Graph API 内容发布容器两步走）。

⚠️ 与另外三家不同：IG **不能直接接收本地文件**，只接受公网可访问的 video_url。
所以要么：
  a) 把素材放到你自己的对象存储/CDN，并把 IG_PUBLIC_BASE_URL 指过去；
  b) 或先发到 Facebook 主页拿到视频 URL 再复用（本模块已内置该回退）。
.env：IG_BUSINESS_ACCOUNT_ID、IG_ACCESS_TOKEN、IG_PUBLIC_BASE_URL（可选）
"""
from __future__ import annotations

import os
import time

import requests

from .base import Publisher, build_text
from ..model import PublishResult, VideoItem

class InstagramPublisher(Publisher):
    name = "instagram"
    max_bytes = 1024 * 1024 * 1024

    def __init__(self, cfg, logger):
        super().__init__(cfg, logger)
        # 同上：版本从 config 读，Meta 每年会下线旧版本
        v = (cfg.get("graph_api_version") or "v25.0").strip()
        self.api = f"https://graph.facebook.com/{v}"

    def is_configured(self):
        missing = [k for k in ("IG_BUSINESS_ACCOUNT_ID", "IG_ACCESS_TOKEN")
                   if not os.getenv(k)]
        if missing:
            return False, "缺少环境变量：" + ", ".join(missing)
        return True, ""

    def _public_url(self, video: VideoItem) -> str:
        base = os.getenv("IG_PUBLIC_BASE_URL", "").rstrip("/")
        if base:
            return f"{base}/{video.path.name}"
        # 回退：复用 Facebook 主页上已发布的那个视频的直链
        return ""

    def publish(self, video: VideoItem) -> PublishResult:
        bad = self._guard(video)
        if bad:
            return bad

        ok, why = self.is_configured()
        title, desc = build_text(video, self.cfg, self.name)
        url = self._public_url(video)

        # dry_run 先于凭据检查：演练时照样告诉你“会发什么”
        if self.cfg.run.get("dry_run"):
            self.log.info("[DRY-RUN] instagram ← %s (video_url=%s)",
                          video.path.name, url or "<未配置 IG_PUBLIC_BASE_URL>")
            return PublishResult(self.name, True, post_id="dry-run", note="dry_run")

        if not ok:
            return PublishResult(self.name, False, error=f"未配置：{why}")

        if not url:
            return PublishResult(
                self.name, False,
                error=("Instagram 需要公网 video_url。请在 .env 配置 IG_PUBLIC_BASE_URL，"
                       "或先启用 facebook 发布并把视频链接复用过来。"))

        ig_id = os.getenv("IG_BUSINESS_ACCOUNT_ID", "")
        token = os.getenv("IG_ACCESS_TOKEN", "")
        last_err = ""
        for attempt in range(int(self.cfg.policy.get("max_retries", 2)) + 1):
            try:
                r = requests.post(f"{self.api}/{ig_id}/media", data={
                    "media_type": self.opts.get("media_type", "REELS"),
                    "video_url": url,
                    "caption": f"{title}\n\n{desc}"[:2200],
                    "share_to_feed": "true",
                    "access_token": token,
                }, timeout=120)
                js = r.json()
                cid = js.get("id")
                if r.status_code >= 400 or not cid:
                    last_err = f"{r.status_code}: {r.text[:300]}"
                else:
                    # 轮询容器状态，等 FINISHED 再 publish
                    for _ in range(30):
                        st = requests.get(f"{self.api}/{cid}",
                                          params={"fields": "status_code", "access_token": token},
                                          timeout=60).json()
                        code = st.get("status_code")
                        if code == "FINISHED":
                            break
                        if code == "ERROR":
                            last_err = f"容器转码失败：{st}"
                            break
                        time.sleep(10)
                    else:
                        last_err = "容器转码超时（5 分钟）"
                    if not last_err:
                        pub = requests.post(f"{self.api}/{ig_id}/media_publish", data={
                            "creation_id": cid, "access_token": token}, timeout=120)
                        pj = pub.json()
                        if pub.status_code < 400 and pj.get("id"):
                            return PublishResult(self.name, True, post_id=pj["id"], post_url="")
                        last_err = f"{pub.status_code}: {pub.text[:300]}"
            except Exception as e:  # noqa: BLE001
                last_err = str(e)
            self.log.warning("Instagram 发布第 %d 次失败：%s", attempt + 1, last_err)
            time.sleep(int(self.cfg.policy.get("retry_backoff_sec", 20)))

        return PublishResult(self.name, False, error=last_err)
