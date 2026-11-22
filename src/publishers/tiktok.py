"""TikTok Content Posting API (Direct Post)。

准备：developers.tiktok.com 建应用 → 申请 video.upload / video.publish
→ 走 OAuth 拿 access_token（有效期 24h，需定期刷新；生产环境建议做自动续期）。
沙箱联调时 publish 结果只在 TikTok 沙箱可见。
"""
from __future__ import annotations

import os
import time
from pathlib import Path

import requests

from .base import Publisher, build_text
from ..model import PublishResult, VideoItem
from ..tokens import TokenCache

INIT_URL = "https://open.tiktokapis.com/v2/post/publish/video/init/"
TOKEN_URL = "https://open.tiktokapis.com/v2/oauth/token/"


class TikTokPublisher(Publisher):
    name = "tiktok"
    max_bytes = 512 * 1024 * 1024  # 4GB 是标称上限，这里保守取 512MB

    def __init__(self, cfg, logger):
        super().__init__(cfg, logger)
        self.cache = TokenCache(Path(cfg._root) / "data" / "tokens.json")

    def is_configured(self):
        missing = [k for k in ("TIKTOK_ACCESS_TOKEN",) if not os.getenv(k)]
        if missing:
            return False, "缺少环境变量：" + ", ".join(missing)
        return True, ""

    def _token(self) -> str:
        """优先用缓存里没过期的；过期就用 refresh_token 自动续期。

        TikTok 的 access_token 只有 24 小时，这是定时任务能不能长期跑的关键。
        """
        fresh = self.cache.valid("tiktok")
        if fresh:
            return fresh

        refresh = os.getenv("TIKTOK_REFRESH_TOKEN", "")
        if not refresh:
            return os.getenv("TIKTOK_ACCESS_TOKEN", "")   # 没 refresh 就只能硬用

        try:
            r = requests.post(TOKEN_URL, json={
                "client_key": os.getenv("TIKTOK_CLIENT_KEY", ""),
                "client_secret": os.getenv("TIKTOK_CLIENT_SECRET", ""),
                "grant_type": "refresh_token",
                "refresh_token": refresh,
            }, headers={"Content-Type": "application/json"}, timeout=30)
            js = r.json()
            d = js.get("data", {})
            if d.get("access_token"):
                self.cache.put("tiktok", d["access_token"], int(d.get("expires_in", 86400)),
                               {"open_id": d.get("open_id", "")})
                self.log.info("TikTok access_token 已自动续期（%s 秒）", d.get("expires_in"))
                # 回写 .env，下次冷启动也能直接用
                try:
                    from auth_setup import write_env
                    write_env({"TIKTOK_ACCESS_TOKEN": d["access_token"]})
                except Exception:  # noqa: BLE001
                    os.environ["TIKTOK_ACCESS_TOKEN"] = d["access_token"]
                else:
                    os.environ["TIKTOK_ACCESS_TOKEN"] = d["access_token"]
                return d["access_token"]
            self.log.warning("TikTok 续期失败：%s", js)
        except Exception as e:  # noqa: BLE001
            self.log.warning("TikTok 续期异常：%s", e)

        return os.getenv("TIKTOK_ACCESS_TOKEN", "")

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

        token = os.getenv("TIKTOK_ACCESS_TOKEN", "")
        size = video.path.stat().st_size
        caption = f"{title}\n\n{desc}"[:2200]

        body = {
            "post_info": {
                "title": caption,
                "privacy_level": self.opts.get("privacy", "PUBLIC_TO_EVERYONE"),
                "disable_comment": not bool(self.opts.get("allow_comment", True)),
                "disable_duet": False,
                "disable_stitch": False,
                "video_cover_timestamp_ms": 1000,
            },
            "source_info": {
                "source": "FILE_UPLOAD",
                "video_size": size,
                "chunk_size": size,
                "total_chunk_count": 1,
            },
        }
        r = requests.post(INIT_URL, json=body, headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=UTF-8",
        }, timeout=60)
        if r.status_code >= 400 or r.json().get("error", {}).get("code") not in ("ok", "", None):
            return PublishResult(self.name, False, error=f"init 失败 {r.status_code}: {r.text[:300]}")

        data = r.json().get("data", {})
        upload_url, publish_id = data.get("upload_url"), data.get("publish_id")
        if not upload_url:
            return PublishResult(self.name, False, error=f"init 未返回 upload_url：{r.text[:300]}")

        last_err = ""
        for attempt in range(int(self.cfg.policy.get("max_retries", 2)) + 1):
            try:
                with open(video.path, "rb") as f:
                    up = requests.put(
                        upload_url,
                        headers={
                            "Content-Type": "video/mp4",
                            "Content-Range": f"bytes 0-{size - 1}/{size}",
                            "Content-Length": str(size),
                        },
                        data=f,
                        timeout=1800,
                    )
                if up.status_code in (200, 201, 204):
                    return PublishResult(self.name, True, post_id=publish_id or "",
                                         post_url="", note="已提交，TikTok 审核后公开")
                last_err = f"{up.status_code}: {up.text[:300]}"
            except Exception as e:  # noqa: BLE001
                last_err = str(e)
            self.log.warning("TikTok 上传第 %d 次失败：%s", attempt + 1, last_err)
            time.sleep(int(self.cfg.policy.get("retry_backoff_sec", 20)))

        return PublishResult(self.name, False, error=last_err)
