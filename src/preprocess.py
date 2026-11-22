"""ffmpeg 预处理：把源站素材加工成适合 Shorts/Reels/TikTok 的形态。

为什么要这一步：
  四家平台对「原封不动的纯搬运」都有算法降权，竖版 9:16 + 统一规格 + 自己的片头片尾
  能显著提高进入推荐池的概率，直接影响分成收益。

依赖：ffmpeg / ffprobe 在 PATH 里（没有就自动跳过，不影响主流程）。
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

DEFAULT_FONT = r"C:\Windows\Fonts\msyh.ttc"


class PreprocessError(RuntimeError):
    pass


def _run(cmd: list[str], timeout: int = 1800) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, timeout=timeout)


class Preprocessor:
    def __init__(self, cfg, logger):
        self.cfg = cfg
        self.log = logger
        self.o = (cfg.preprocess if hasattr(cfg, "preprocess") else None) or {}
        self.enabled = bool(self.o.get("enabled", False))
        self.workdir = Path(cfg._root) / self.o.get("workdir", "data/processed")
        self.workdir.mkdir(parents=True, exist_ok=True)

    # ---------------- capability ----------------
    @staticmethod
    def ffmpeg() -> str | None:
        return shutil.which("ffmpeg")

    @staticmethod
    def ffprobe() -> str | None:
        return shutil.which("ffprobe")

    def usable(self) -> tuple[bool, str]:
        if not self.enabled:
            return False, "预处理未启用（config.yaml preprocess.enabled=false）"
        if not self.ffmpeg():
            return False, "未找到 ffmpeg，跳过预处理（不影响发布）"
        return True, ""

    def probe(self, path: Path) -> dict:
        """返回时长/宽高/是否有音轨。失败返回空 dict。"""
        ffprobe = self.ffprobe()
        if not ffprobe:
            return {}
        r = _run([ffprobe, "-v", "quiet", "-print_format", "json",
                  "-show_format", "-show_streams", str(path)], timeout=120)
        if r.returncode != 0:
            return {}
        try:
            js = json.loads(r.stdout.decode("utf-8", "ignore"))
        except Exception:  # noqa: BLE001
            return {}
        out: dict = {}
        for s in js.get("streams", []):
            if s.get("codec_type") == "video" and "width" not in out:
                out["width"] = int(s.get("width", 0))
                out["height"] = int(s.get("height", 0))
            if s.get("codec_type") == "audio":
                out["has_audio"] = True
        try:
            out["duration"] = float(js.get("format", {}).get("duration", 0))
        except Exception:  # noqa: BLE001
            out["duration"] = 0.0
        return out

    # ---------------- core ----------------
    def _normalize_cmd(self, src: Path, dst: Path, with_audio: bool) -> list[str]:
        """缩放→居中铺到模糊背景上（不变形、不留黑边），统一编码参数。"""
        w, h = (str(self.o.get("resolution", "1080x1920")).lower().split("x") + ["1920"])[:2]
        fps = str(self.o.get("fps", 30))
        crf = str(self.o.get("crf", 23))
        sigma = str(self.o.get("blur_sigma", 25))

        fc = (
            f"[0:v]scale={w}:{h}:force_original_aspect_ratio=decrease[fg];"
            f"[0:v]scale={w}:{h}:force_original_aspect_ratio=increase,"
            f"crop={w}:{h},gblur=sigma={sigma}[bg];"
            f"[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1,fps={fps}"
        )
        wm = (self.o.get("watermark_text") or "").strip()
        if wm:
            font = self.o.get("font_file") or DEFAULT_FONT
            # 冒号/反斜杠在 drawtext 里要转义
            safe = wm.replace("\\", "").replace(":", r"\:").replace("'", "")
            fc += (
                f",drawtext=fontfile='{font}':text='{safe}':"
                f"fontcolor=white@0.55:fontsize={int(h)//28}:x=40:y=40"
            )
        fc += "[vout]"

        cmd = ["ffmpeg", "-y", "-i", str(src),
               "-filter_complex", fc, "-map", "[vout]", "-map", "0:a?"]
        if with_audio and self.o.get("audio_normalize", True):
            cmd += ["-af", "loudnorm=I=-14:TP=-1:LRA=11"]
        cmd += ["-c:v", "libx264", "-crf", crf, "-preset", "medium",
                "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
                "-movflags", "+faststart", str(dst)]
        return cmd

    def normalize(self, src: Path, dst: Path) -> Path:
        info = self.probe(src)
        r = _run(self._normalize_cmd(src, dst, info.get("has_audio", True)))
        if r.returncode != 0 or not dst.exists():
            raise PreprocessError(f"转码失败：{r.stderr.decode('utf-8','ignore')[-400:]}")
        self.log.info("  规格归一化完成：%s", dst.name)
        return dst

    def extract_cover(self, src: Path, at_sec: float = 1.0) -> Path | None:
        if not self.o.get("extract_cover", True):
            return None
        dst = src.with_suffix(".jpg")
        r = _run(["ffmpeg", "-y", "-ss", str(at_sec), "-i", str(src),
                  "-frames:v", "1", "-q:v", "2", str(dst)], timeout=300)
        if r.returncode == 0 and dst.exists():
            return dst
        return None

    def _concat(self, parts: list[Path], dst: Path) -> Path:
        """concat 解复用器拼接（所有片段已统一编码参数）。"""
        lst = dst.with_suffix(".txt")
        lst.write_text("".join(f"file '{p.as_posix()}'\n" for p in parts), encoding="utf-8")
        r = _run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(lst),
                  "-c", "copy", "-movflags", "+faststart", str(dst)])
        if r.returncode != 0 or not dst.exists():
            # copy 失败（参数不完全一致）时退化成重编码
            r2 = _run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(lst),
                       "-c:v", "libx264", "-crf", str(self.o.get("crf", 23)),
                       "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
                       "-movflags", "+faststart", str(dst)])
            if r2.returncode != 0:
                raise PreprocessError("拼接片头/片尾失败")
        lst.unlink(missing_ok=True)
        return dst

    def process(self, src: Path, name_hint: str = "") -> Path:
        """主入口：归一化 →（可选）接片头片尾 → 抽封面。返回最终文件路径。"""
        ok, why = self.usable()
        if not ok:
            self.log.debug("跳过预处理：%s", why)
            return src

        base = name_hint or src.stem
        norm = self.workdir / f"{base}_norm.mp4"
        try:
            # 缓存：产物比源文件新就直接复用。
            # 重编码一条 86MB 的竖版视频要 3～4 分钟，中断后重跑时没必要再来一遍。
            # 源文件更新（比如重新下载过）时 mtime 会更大 → 自动失效重编码。
            try:
                if (norm.exists() and norm.stat().st_size > 0
                        and norm.stat().st_mtime >= src.stat().st_mtime):
                    self.log.info("  预处理命中缓存，跳过重编码：%s", norm.name)
                    self.extract_cover(norm)
                    return norm
            except OSError:
                pass
            self.normalize(src, norm)

            intro = (self.o.get("intro_video") or "").strip()
            outro = (self.o.get("outro_video") or "").strip()
            final = norm
            if intro or outro:
                parts: list[Path] = []
                for i, p in enumerate([intro, None, outro]):
                    if not p:
                        parts.append(norm)
                        continue
                    pp = Path(p)
                    if not pp.is_absolute():
                        pp = Path(self.cfg._root) / pp
                    if not pp.exists():
                        self.log.warning("片头/片尾文件不存在，忽略：%s", pp)
                        continue
                    cached = self.workdir / f"_asset_{i}.mp4"
                    if not cached.exists():
                        self.normalize(pp, cached)
                    parts.append(cached)
                if len(parts) > 1:
                    final = self.workdir / f"{base}_final.mp4"
                    self._concat(parts, final)
                    self.log.info("  已拼接片头/片尾：%s", final.name)

            self.extract_cover(final)
            return final
        except PreprocessError as e:
            self.log.warning("预处理失败，改用原文件：%s", e)
            return src
        except Exception as e:  # noqa: BLE001
            self.log.warning("预处理异常，改用原文件：%s", e)
            return src
