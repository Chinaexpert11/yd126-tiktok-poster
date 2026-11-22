"""YouTube Data API v3 — 断点续传上传（resumable upload）。

准备：Google Cloud Console 建 OAuth「桌面应用」客户端，
scope = https://www.googleapis.com/auth/youtube.upload，
拿 refresh_token 后填进 .env 的 YT_REFRESH_TOKEN。
"""
from __future__ import annotations

import json
import os
import time

import requests

from .base import Publisher, build_text
from ..model import PublishResult, VideoItem

TOKEN_URL = "https://oauth2.googleapis.com/token"
UPLOAD_URL = "https://www.googleapis.com/upload/youtube/v3/videos"


class YouTubePublisher(Publisher):
    name = "youtube"
    max_bytes = 256 * 1024 * 1024 * 1024  # 256GB

    def _env_ok(self):
        need = ["YT_CLIENT_ID", "YT_CLIENT_SECRET", "YT_REFRESH_TOKEN"]
        missing = [k for k in need if not os.getenv(k)]
        return missing

    def is_configured(self):
        missing = self._env_ok()
        if missing:
            return False, "缺少环境变量：" + ", ".join(missing)
        return True, ""

    def _access_token(self) -> str:
        r = requests.post(TOKEN_URL, data={
            "client_id": os.getenv("YT_CLIENT_ID"),
            "client_secret": os.getenv("YT_CLIENT_SECRET"),
            "refresh_token": os.getenv("YT_REFRESH_TOKEN"),
            "grant_type": "refresh_token",
        }, timeout=30)
        if r.status_code >= 400:
            raise RuntimeError(f"刷新 access_token 失败 {r.status_code}: {r.text[:300]}")
        return r.json()["access_token"]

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

        size = video.path.stat().st_size
        token = self._access_token()

        meta = {
            "snippet": {
                "title": title[:100],
                "description": desc[:5000],
                "tags": (video.hashtags or [])[:15],
                "categoryId": str(self.opts.get("category_id", "24")),
            },
            "status": {
                "privacyStatus": self.opts.get("privacy", "public"),
                "selfDeclaredMadeForKids": bool(self.opts.get("made_for_kids", False)),
                "embeddable": True,
            },
        }
        init = requests.post(
            f"{UPLOAD_URL}?uploadType=resumable&part=snippet,status",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json; charset=UTF-8",
                "X-Upload-Content-Length": str(size),
                "X-Upload-Content-Type": "video/*",
            },
            data=json.dumps(meta, ensure_ascii=False).encode("utf-8"),
            timeout=60,
        )
        if init.status_code >= 400:
            return PublishResult(self.name, False, error=f"初始化上传失败 {init.status_code}: {init.text[:300]}")
        session_url = init.headers.get("Location")
        if not session_url:
            return PublishResult(self.name, False, error="未拿到 resumable session URL")

        # 简易重试：整文件重传（YouTube 支持按 256KB 分片续传，这里够用）
        for attempt in range(int(self.cfg.policy.get("max_retries", 2)) + 1):
            try:
                with open(video.path, "rb") as f:
                    up = requests.put(
                        session_url,
                        headers={
                            "Authorization": f"Bearer {token}",
                            "Content-Length": str(size),
                            "Content-Type": "video/*",
                        },
                        data=f,
                        timeout=3600,
                    )
                if up.status_code in (200, 201):
                    vid = up.json().get("id", "")
                    return PublishResult(self.name, True, post_id=vid,
                                         post_url=f"https://youtu.be/{vid}")
                err = f"{up.status_code}: {up.text[:300]}"
            except Exception as e:  # noqa: BLE001
                err = str(e)
            self.log.warning("YouTube 上传第 %d 次失败：%s", attempt + 1, err)
            time.sleep(int(self.cfg.policy.get("retry_backoff_sec", 20)))

        return PublishResult(self.name, False, error=err)
