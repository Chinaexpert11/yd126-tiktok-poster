"""每日流水线：抓取 → 去重 → 下载 → 多平台发布 → 出报告。"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path

from . import config as config_mod
from .config import path_in
from .model import PublishResult, VideoItem
from .preprocess import Preprocessor
from .publishers import build_all
from .publishers.base import build_text, is_promo_link, pick_promo
from .sidecar import move_sidecar, promo_maps, read_sidecar, sidecar_path, write_sidecar
from .state import Store
from .yd126 import SourceError, Yd126Client

VIDEO_SUFFIX = {".mp4", ".mov", ".m4v", ".webm", ".avi", ".mkv", ".flv"}


def setup_logging(cfg) -> logging.Logger:
    log_dir = path_in(cfg, cfg.logging.get("dir", "logs"))
    log_dir.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("yd126")
    logger.setLevel(getattr(logging, str(cfg.logging.get("level", "INFO")).upper(), logging.INFO))
    logger.handlers.clear()
    fmt = logging.Formatter("%(asctime)s | %(levelname)-7s | %(message)s", "%H:%M:%S")
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    logger.addHandler(sh)
    stamp = datetime.now().strftime("%Y%m%d")
    fh = logging.FileHandler(log_dir / f"run_{stamp}.log", encoding="utf-8")
    fh.setFormatter(fmt)
    logger.addHandler(fh)
    return logger


def safe_name(s: str) -> str:
    return re.sub(r"[^\w\u4e00-\u9fa5.-]+", "_", (s or "").strip())[:60] or "video"


def cap_picked(picked: list[dict], cap: int) -> list[dict]:
    """按**总条数**兜底截断（cap<=0 表示不限）。

    2026-10-25：改成「每部剧发全部免费集」之后，3 部剧可能一次产出 20-30 条，
    单条 TT+YT 上传约 12 分钟 → 一轮 4-6 小时，还会撞 YouTube 日上传上限。
    被截掉的集不用管：去重是「剧名#epN」级的，下一轮会重新挑中并接着发。
    """
    if cap and cap > 0 and len(picked) > cap:
        return picked[:cap]
    return picked


def drama_key(name: str) -> str:
    """把剧名归一化成去重用的键。

    同一部剧的不同语种版本，剧名可能被写成
    "The Queen Who Never Aged" / "La reina que no envejece"，
    但旁车里的 drama_name 是同一个英文原名 —— 所以直接按 drama_name 归一即可。
    这里只做「大小写 + 空白 + 收尾标点」的归一，不做翻译，避免误合并。
    """
    s = (name or "").strip().lower()
    s = re.sub(r"\s+", " ", s)
    s = s.strip(" \t\r\n.,;:!?\"'“”‘’《》()[]")
    return s


def published_drama_keys(published_dir: Path) -> dict[str, str]:
    """扫描已归档素材的旁车，返回 {剧名键: 首次发布的 uid}。

    用旁车而不是台账表：videos 表里没有 drama_name 字段，
    而每次归档都会把 .mp4 和 .mp4.json 一起搬进 published/，
    50 条旁车全都在（实测 0 条缺失），够可靠且不用改表结构。
    """
    out: dict[str, str] = {}
    if not published_dir.exists():
        return out
    for fn in sorted(published_dir.iterdir()):
        if not fn.name.endswith(".mp4.json"):
            continue
        try:
            with fn.open(encoding="utf-8") as fh:
                meta = json.load(fh)
        except Exception:  # noqa: BLE001
            continue
        key = drama_key(meta.get("drama_name") or "")
        if key and key not in out:
            out[key] = str(meta.get("source_id") or fn.name[:-8])
    return out


def published_units(published_dir: Path) -> dict[str, str]:
    """扫描已归档素材的旁车，返回 {剧名键#epN: uid}。

    2026-10-12 新增：热门剧要「把免费集全发上来」，所以去重粒度从「剧」细到「剧+集」。
    老旁车没有 episode 字段 → 一律按第 1 集（`#ep1`），所以历史素材不会因为这次改动
    被重新当成「没发过」而重复发布。
    """
    out: dict[str, str] = {}
    if not published_dir.exists():
        return out
    for fn in sorted(published_dir.iterdir()):
        if not fn.name.endswith(".mp4.json"):
            continue
        try:
            with fn.open(encoding="utf-8") as fh:
                meta = json.load(fh)
        except Exception:  # noqa: BLE001
            continue
        key = drama_key(meta.get("drama_name") or "")
        if not key:
            continue
        try:
            ep = int(meta.get("episode") or 1)
        except Exception:  # noqa: BLE001
            ep = 1
        unit = f"{key}#ep{ep}"
        if unit not in out:
            out[unit] = str(meta.get("source_id") or fn.name[:-8])
    return out


def unit_key(drama_name: str, episode: int = 1) -> str:
    """剧+集 的去重键。剧名归一化不了时返回空串（不参与去重）。"""
    k = drama_key(drama_name)
    if not k:
        return ""
    return f"{k}#ep{int(episode or 1)}"


def load_hot_dramas(cfg) -> dict[str, dict]:
    """读热门剧清单（analyze_views.py 产出），返回 {剧名键: 条目}。

    文件不存在 / 坏了 → 返回空 dict（不热门），绝不因为清单缺失就崩掉或停发。
    """
    strat = cfg.get("strategy", {}) or {}
    rel = strat.get("hot_dramas_file", "data/hot_dramas.json") if hasattr(strat, "get") \
        else "data/hot_dramas.json"
    try:
        # ⚠️ 必须相对 cfg._root 解析，不能用 config.path_in()（它写死项目 ROOT）——
        #    否则测试会去读真实项目里的 data/hot_dramas.json，测试结果就跟着线上数据飘。
        root = Path(getattr(cfg, "_root", "") or Path(__file__).resolve().parents[1])
        p = Path(rel)
        if not p.is_absolute():
            p = root / p
        if not p.exists():
            return {}
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}
    out: dict[str, dict] = {}
    items = data.get("dramas", data) if isinstance(data, dict) else data
    if isinstance(items, dict):
        items = [{"name": k, **(v if isinstance(v, dict) else {})} for k, v in items.items()]
    for it in items or []:
        if not isinstance(it, dict):
            continue
        k = drama_key(it.get("name") or it.get("drama_name") or "")
        if k:
            out[k] = it
    return out


class Pipeline:
    def __init__(self, cfg=None):
        self.cfg = cfg or config_mod.load()
        self.log = setup_logging(self.cfg)
        st = self.cfg.storage
        # 这几个路径以前是写死的字符串，导致换配置/跑测试时仍会写到真实项目里。
        # 统一从 config.yaml 的 storage 段取，可覆盖。
        self.store = Store(path_in(self.cfg, st.get("state_db", "data/state.db")))
        self.lock_file = st.get("lock_file", "data/run.lock")
        self.reports_dir = self.cfg.get("reports", {}).get("dir", "reports")
        self.download_dir = path_in(self.cfg, st.get("download_dir", "data/downloads"))
        self.inbox_dir = path_in(self.cfg, st.get("inbox_dir", "data/inbox"))
        self.published_dir = path_in(self.cfg, st.get("published_dir", "data/published"))
        self.download_dir.mkdir(parents=True, exist_ok=True)
        self.inbox_dir.mkdir(parents=True, exist_ok=True)
        self.published_dir.mkdir(parents=True, exist_ok=True)
        self.pre = Preprocessor(self.cfg, self.log)
        self.results: list[dict] = []
        self.report_lines: list[str] = []
        # 已发布剧名的缓存（每轮只扫一次 published/ 旁车目录）
        self._drama_cache: dict[str, str] | None = None
        self._unit_cache: dict[str, str] | None = None
        # 热门剧清单（analyze_views.py 产出：自己频道播放量 + 源站「爆款」标签）
        self.hot_dramas = load_hot_dramas(self.cfg)
        if self.hot_dramas:
            self.log.info("热门剧清单：%d 部（%s）", len(self.hot_dramas),
                          self.cfg.get("strategy", {}).get("hot_dramas_file",
                                                           "data/hot_dramas.json"))

    def _strategy(self, key: str, default=None):
        s = self.cfg.get("strategy", {}) or {}
        return s.get(key, default) if hasattr(s, "get") else default

    def is_hot(self, drama_name: str) -> bool:
        """这部剧在不在热门清单里（决定要不要把免费集全发）。"""
        if not self._strategy("all_free_episodes", True):
            return False
        k = drama_key(drama_name)
        return bool(k and k in self.hot_dramas)

    def _all_episodes_mode(self) -> bool:
        """是否对**所有**剧都发全部免费集（2026-10-25 用户要求）。

        由 `strategy.non_hot_episodes <= 0` 打开：0 = 不限集数。
        ⚠️ 千万别写成 `int(x or 1)` —— 0 会被 `or` 悄悄变成 1，
           配置里写 0 却只发第 1 集，这种「配了不生效」最难查。
        """
        if not self._strategy("all_free_episodes", True):
            return False
        raw = self._strategy("non_hot_episodes", 1)
        try:
            n = 1 if raw is None else int(raw)
        except (TypeError, ValueError):
            n = 1
        return n <= 0

    # ------------- 剧集级去重 -------------
    # 源站会把一部剧拆成多个 task：英语原版 / 西语配音 / 葡语配音……
    # 它们的 source_id、drama_id、视频二进制哈希**全都不一样**，
    # 所以 uid / file_hash 两级去重都拦不住 —— 会出现「同一天连发三条画面一样」。
    # 判据用旁车里的 drama_name：同一部剧的各语种版本共用同一个英文原名。
    def _published_dramas(self) -> dict[str, str]:
        if self._drama_cache is None:
            self._drama_cache = published_drama_keys(self.published_dir)
        return self._drama_cache

    def _published_units(self) -> dict[str, str]:
        if self._unit_cache is None:
            self._unit_cache = published_units(self.published_dir)
        return self._unit_cache

    def _dedupe_by_drama(self, mats: list[dict]) -> list[dict]:
        """同一部剧只保留一个版本；**热门剧 / 全量集数模式例外** —— 保留它的每一集。

        2026-10-12 用户要求「火的视频把他的免费集都发上来」。
        2026-10-25 用户要求「一部剧要把能上传的全都上传，让观众一直追」
        → `strategy.non_hot_episodes: 0` 打开全量模式，**所有剧**都按集发。
        判据分两条通道：
          · 集级去重（`剧名#epN`）：热门剧，或全量集数模式下的所有剧；
          · 剧级去重（老铁律）：其余情况，防「同一天连发三条画面一样」。
        """
        if not self.cfg.policy.get("dedupe_same_drama", True):
            return mats
        # ⚠️ 这里必须用**独立的 batch 集合**记录本轮已选，绝不能写进 hist。
        # hist 是 self._published_dramas() 返回的缓存字典，is_new() 复用它。
        # 2026-10-07 踩过：把本轮选中的剧写进 hist 后，紧接着 is_new() 一查
        # 「本轮刚选中的剧」被当成「已发布过」，两条全被自己拦掉 → 本轮 0 发布。
        hist = self._published_dramas()
        hist_units = self._published_units()
        batch: set[str] = set()
        batch_units: set[str] = set()
        ep_picked: dict[str, int] = {}
        max_ep = int(self._strategy("max_episodes_per_drama", 0) or 0)
        out: list[dict] = []
        for m in mats:
            name = (m.get("drama_name") or "").strip()
            key = drama_key(name)
            if not key:
                out.append(m)
                continue
            try:
                ep = int(m.get("episode") or 1)
            except Exception:  # noqa: BLE001
                ep = 1

            # ---- 集级去重：热门剧，或「全量集数」模式下的所有剧 ----
            if self.is_hot(name) or self._all_episodes_mode():
                unit = f"{key}#ep{ep}"
                if unit in hist_units:
                    self.log.info("  跳过《%s》第 %d 集：该集已发过（%s）",
                                  name, ep, hist_units[unit])
                    continue
                if unit in batch_units:
                    self.log.info("  跳过《%s》第 %d 集：本轮已选过", name, ep)
                    continue
                if max_ep and ep_picked.get(key, 0) >= max_ep:
                    self.log.info("  跳过《%s》第 %d 集：该剧本轮已达上限 %d 集",
                                  name, ep, max_ep)
                    continue
                batch_units.add(unit)
                ep_picked[key] = ep_picked.get(key, 0) + 1
                out.append(m)
                continue

            # ---- 非热门剧：老铁律，一部剧只发一版 ----
            if key in hist:
                self.log.info("  跳过《%s》：该剧已发过（%s），不再发第二版",
                              name, hist[key])
                continue
            if key in batch:
                self.log.info("  跳过《%s》：本轮已选过该剧的其它语种版本", name)
                continue
            batch.add(key)
            out.append(m)
        return out

    # ------------- step 1: 采集 -------------
    def collect_from_source(self) -> list[VideoItem]:
        items: list[VideoItem] = []
        limit = int(self.cfg.run.get("max_videos_per_run", 3))
        # ⚠️ 多抓一些再过滤：源站每次都从最新的任务开始给。如果只按 limit 抓前 3 条，
        # 而这 3 条早就发过了，就会永远停在「抓到的全发过 → 一条都发不出去」，
        # 还每天白下 100+MB。所以按 limit+extra 去抓，过滤掉已发布的，再取前 limit 条。
        extra = int(self.cfg.run.get("source_scan_extra", 10))
        scan = limit + extra
        english_only = bool(self._strategy("english_only", False))
        # ⚠️ 不能写 `int(... or 1)`：配置写 0（= 全部免费集）会被 `or` 吃成 1。
        _raw_non_hot = self._strategy("non_hot_episodes", 1)
        try:
            non_hot_eps = 1 if _raw_non_hot is None else int(_raw_non_hot)
        except (TypeError, ValueError):
            non_hot_eps = 1
        all_free = bool(self._strategy("all_free_episodes", True))
        max_ep = int(self._strategy("max_episodes_per_drama", 0) or 0)

        def episode_picker(m: dict) -> int:
            """这部剧要抓几集：全量模式/热门剧抓全部免费集（或上限），其余按 non_hot_episodes。"""
            if all_free and (self.is_hot((m.get("drama_name") or "").strip())
                             or non_hot_eps <= 0):
                return max_ep if max_ep else 0     # 0 = 不限
            return max(1, non_hot_eps)

        try:
            with Yd126Client(self.cfg, self.log) as client:
                wait_min = int(self.cfg.source.get("login_wait_minutes", 10))
                if not client.ensure_login(wait_minutes=wait_min):
                    self.log.warning("源站未登录，跳过抓取")
                    return items
                mats = client.collect_materials(limit=scan, english_only=english_only,
                                                episode_picker=episode_picker)
                fresh = [m for m in mats if not self.store.uid_seen(m["source_id"])]
                n_uid = len(fresh)
                fresh = self._dedupe_by_drama(fresh)
                # ⚠️ 这里按**剧**截断，不是按条 —— 一部热门剧可能一次产出 7 集，
                #    按条截断会把它的第 2..7 集全砍掉，正好违背「免费集都发」的要求。
                picked: list[dict] = []
                dramas_done = 0
                seen_drama: set[str] = set()
                for m in fresh:
                    k = drama_key((m.get("drama_name") or "").strip()) or m["source_id"]
                    if k not in seen_drama:
                        if dramas_done >= limit:
                            continue
                        seen_drama.add(k)
                        dramas_done += 1
                    picked.append(m)
                # 2026-10-25 新增：按**总条数**兜底截断。
                # 「每部剧发全部免费集」之后，3 部剧 × 7-10 集 = 20-30 条，
                # 单条 TT+YT 上传约 12 分钟 → 一轮 4-6 小时，还会撞 YouTube 日上传上限。
                # 所以按剧挑完之后再按 max_videos_total 截一刀；被截掉的集**下一轮会接着发**
                # （去重是「剧名#epN」级的：已发的不会重发，没发的还会被重新挑中）。
                cap = int(self.cfg.run.get("max_videos_total", 0) or 0)
                if cap and len(picked) > cap:
                    self.log.info("本轮总条数上限 %d：%d 条截到 %d 条（其余下一轮继续）",
                                  cap, len(picked), cap)
                picked = cap_picked(picked, cap)
                self.log.info("源站返回 %d 条，未发布 %d 条，去重后 %d 条；"
                              "本次取 %d 部剧共 %d 个素材下载",
                              len(mats), n_uid, len(fresh), dramas_done, len(picked))
                for m in picked:
                    dest = self.download_dir / f"{safe_name(m['source_id'])}.mp4"
                    # 2026-11-11：一轮中途被强杀/驱动崩溃后重跑，已落盘的素材
                    # 不必重下（高码率单条可能要几十分钟），复用文件、照写旁车。
                    if dest.exists() and dest.stat().st_size >= 10240:
                        self.log.info("  已存在，跳过下载：%s (%.1f MB)",
                                      dest.name, dest.stat().st_size / 1e6)
                    else:
                        try:
                            client.download(m["video_url"], dest,
                                            referer=m.get("page_url", ""))
                        except Exception as e:  # noqa: BLE001
                            self.log.warning("下载失败 %s：%s", m.get("video_url"), e)
                            continue
                    # 关键：把推广链接/文案/剧名落盘成旁车元数据。
                    # 不写的话，素材一旦走 inbox 兜底通道（或手工搬运），
                    # 元数据就丢了 —— 发出去的视频没有你的链接，分成算不到你头上。
                    sc = write_sidecar(dest, m)
                    plinks, ptexts = promo_maps(m)
                    self.log.info("  旁车元数据 → %s（默认推广链接：%s）",
                                  sc.name if sc else "写入失败",
                                  m.get("promo_link") or "⚠️ 无")
                    if plinks:
                        self.log.info("  分平台链接：%s",
                                      " | ".join(f"{k}={v.rsplit('/', 1)[-1]}"
                                                 for k, v in plinks.items()))
                    # 平台给的推广文案里已经带了推广链接和 #NetShort。
                    # 通用话题标签（#shorts #fyp）另外再拼上去 —— 话题不是零和的，
                    # 多几个不影响平台那个标签，反而多一份曝光入口。
                    promo = (m.get("promo_text") or "").strip()
                    items.append(VideoItem(
                        uid=m["source_id"],
                        title=m.get("title") or m["source_id"],
                        path=dest,
                        description=promo,
                        source_url=m.get("promo_link") or m.get("page_url", ""),
                        hashtags=list(self.cfg.publish.get("hashtags", [])),
                        size_bytes=dest.stat().st_size,
                        promo_links=plinks,
                        promo_texts=ptexts,
                    ))
        except SourceError as e:
            self.log.warning("源站抓取中断：%s", e)
        except Exception as e:  # noqa: BLE001
            self.log.error("源站抓取异常：%s", e)
            self.log.debug(traceback.format_exc())
        return items

    def collect_from_inbox(self) -> list[VideoItem]:
        """兜底通道：手工丢进 data/inbox 的 mp4 也会被发布。

        这里读视频旁边的 .json 旁车（下载时写下的），把剧名、推广链接、
        推广文案恢复出来。**没有旁车 = 发布内容里不会有推广链接**，
        观众点不进来、分成算不到你头上，所以缺了要显式告警，不能静默放过。
        """
        out = []
        for p in sorted(self.inbox_dir.glob("*")):
            if not (p.is_file() and p.suffix.lower() in VIDEO_SUFFIX):
                continue
            meta = read_sidecar(p)
            promo = (meta.get("promo_text") or "").strip()
            link = (meta.get("promo_link") or "").strip()
            plinks, ptexts = promo_maps(meta)
            title = (meta.get("title") or "").strip() or p.stem
            if meta:
                self.log.info("  %s ← 读到旁车元数据（剧名：%s｜默认推广链接：%s｜分平台 %d 套）",
                              p.name, title, link or "⚠️ 无", len(plinks))
            else:
                self.log.warning("  %s 没有旁车元数据 → 本条发布内容里不会有推广链接，"
                                 "分成无法归因。建议删掉它，或补一个同名 .json。", p.name)
            out.append(VideoItem(
                uid=meta.get("source_id") or ("inbox_" + safe_name(p.stem)),
                title=title,
                path=p,
                description=promo,
                source_url=link or (meta.get("page_url") or ""),
                hashtags=list(self.cfg.publish.get("hashtags", [])),
                size_bytes=p.stat().st_size,
                promo_links=plinks,
                promo_texts=ptexts,
            ))
        if out:
            self.log.info("inbox 兜底通道：%d 个文件", len(out))
        return out

    # ------------- step 2: 过滤 -------------
    def is_new(self, item: VideoItem) -> bool:
        min_bytes = int(self.cfg.policy.get("min_file_bytes", 102400))
        if item.size_bytes and item.size_bytes < min_bytes:
            self.log.warning("跳过过小文件：%s (%dB)", item.path.name, item.size_bytes)
            return False
        # 在这里就把 hash 算好并存进 item，归档时直接用。
        # 归档时 item.path 已经指向预处理产出的新文件（xxx_norm.mp4），
        # 那时再算 hash 会得到一个完全不同的值，下一轮拿刚下载的原始文件来比
        # 永远比不中 —— 去重形同虚设，每天都会重发同一批视频。
        try:
            item.file_hash = Store.file_hash(item.path)
        except Exception:  # noqa: BLE001
            item.file_hash = ""
        if self.cfg.policy.get("dedupe_by", "file_hash") == "file_hash" and item.file_hash:
            if self.store.hash_seen(item.file_hash):
                self.log.info("已发布过（hash 命中），跳过：%s", item.path.name)
                return False
        if self.store.uid_seen(item.uid):
            self.log.info("已发布过（uid 命中），跳过：%s", item.uid)
            return False
        # 剧集级去重（见 _dedupe_by_drama 的说明）：inbox 兜底通道同样要挡，
        # 否则手工丢进去的同一部剧的不同语种版本照样会被连发。
        if self.cfg.policy.get("dedupe_same_drama", True):
            try:
                meta = read_sidecar(item.path) or {}
            except Exception:  # noqa: BLE001
                meta = {}
            name = (meta.get("drama_name") or "").strip()
            key = drama_key(name)
            try:
                ep = int(meta.get("episode") or 1)
            except Exception:  # noqa: BLE001
                ep = 1
            # 热门剧 或 「全量集模式」（non_hot_episodes<=0）都要按「剧+集」判重，
            # 各集都能发。这里曾经只判 is_hot，导致 _dedupe_by_drama 放行了 8 集、
            # accept() 又把它们全当「同一部剧已发过」拒掉 → 本次待发布 0 个。
            if key and (self.is_hot(name) or self._all_episodes_mode()):
                # 热门剧/全量集：按「剧+集」判重，各集都能发
                u = f"{key}#ep{ep}"
                if u in self._published_units():
                    self.log.info("已发布过《%s》第 %d 集（%s），跳过：%s",
                                  name, ep, self._published_units()[u], item.path.name)
                    return False
            elif key and key in self._published_dramas():
                self.log.info("已发布过同一部剧《%s》（%s），跳过：%s",
                              name, self._published_dramas()[key], item.path.name)
                return False
        return True

    # ------------- step 3: 发布 -------------
    def publish(self, item: VideoItem, only: set[str] | None = None) -> list[PublishResult]:
        """发布到各平台。only 非空时只发指定平台（补发用，见 publish_pending.py）。"""
        pubs = build_all(self.cfg, self.log)
        hashtags = list(self.cfg.publish.get("hashtags", []))
        item.hashtags = item.hashtags or hashtags
        dry = bool(self.cfg.run.get("dry_run"))
        results = []
        for name, pub in pubs.items():
            if only is not None and name not in only:
                continue
            if not pub.enabled:
                continue
            # 台账查重：这个素材在这个平台已经成功发过了就别再发。
            # 缺了这一步，只要有一轮是部分失败（比如 TikTok 挂了、YouTube 成功），
            # 下一轮会把 YouTube 也重发一遍 —— 账号上出现重复视频。
            if self.store.publish_done(item.uid, name):
                self.log.info("%s 已成功发布过（台账命中），跳过", name)
                results.append(PublishResult(name, True, note="already_done"))
                continue
            ok, why = pub.is_configured()
            if not ok and not dry:
                # 「没配凭据」是没做，不是做失败了：记成 skipped，
                # 别污染失败统计，也别让它在下一轮被当成待重试的失败项
                self.log.warning("%s 未配置，跳过：%s", name, why)
                self.store.mark(item.uid, name, "skipped", error=f"未配置：{why}")
                results.append(PublishResult(name, False, error=f"未配置：{why}", note="skipped"))
                continue
            # ⚠️ 硬性闸门：这条内容在该平台最终发出去的文案里**必须**含推广链接。
            #    分成按「观众从你给的链接点进来」归因 —— 链接丢了这条视频就白发了。
            #    实测（2026-09-24）task364033 / task364020 详情页默认链接被读成空串，
            #    于是 YouTube 只能回落 `source_url=""` → 描述里一个链接都没有。
            #    这里**宁可记成 failed（下一轮会重试）也不发一条没链接的视频**：
            #    链接读空通常是「读太早」的瞬时问题，重试一般就能拿到。
            _link = pick_promo(item, name)[0]
            _t, _d = build_text(item, self.cfg, name)
            if not (_link and is_promo_link(_link) and _link in _d):
                msg = ("该平台文案里没有推广链接（链接读不到），拒绝发布以免白发；"
                       "下一轮会重试")
                self.log.error("%s ❌ %s", name, msg)
                if not dry:
                    self.store.mark(item.uid, name, "failed", error=msg)
                results.append(PublishResult(name, False, error=msg, note="no_promo_link"))
                continue
            try:
                res = pub.publish(item)
            except Exception as e:  # noqa: BLE001
                res = PublishResult(name, False, error=f"{type(e).__name__}: {e}")
                self.log.debug(traceback.format_exc())
            results.append(res)
            if not dry:
                self.store.mark(item.uid, name,
                                "success" if res.ok else "failed",
                                res.post_id, res.post_url, res.error)
            self.log.info("%s → %s %s", name, "✅" if res.ok else "❌",
                          res.post_url or res.error or res.note)
            if not dry:
                time.sleep(int(self.cfg.run.get("delay_between_uploads_sec", 45)))
        return results

    # ------------- step 4: 归档 -------------
    def archive(self, item: VideoItem):
        h = item.file_hash or ""
        if not h:
            try:
                h = Store.file_hash(item.path)
            except Exception:  # noqa: BLE001
                h = ""
        target = self.published_dir / item.path.name
        if item.path.parent != self.published_dir:
            sc_old = sidecar_path(item.path)
            try:
                item.path.replace(target)
                item.path = target
                # 旁车跟着视频一起归档。不搬的话，published 里的素材就查不到
                # 它当初是哪个任务、推广链接是什么了。
                if sc_old.exists():
                    sc_old.replace(self.published_dir / sc_old.name)
            except Exception:  # noqa: BLE001
                target = item.path
        self.store.add_video(item.uid, item.source_url, item.title,
                             str(target), target.stat().st_size if target.exists() else 0, h)

    # ------------- main -------------
    def run(self) -> dict:
        started = datetime.now()
        # 并发锁：防止上一次还没跑完，定时任务又起一个，导致同一素材被发两遍。
        # 关键：必须能识别「僵尸锁」——上一轮进程崩溃/被杀时锁不会被清理，
        # 若无条件跳过，这个每天跑的任务会从此永久静默失效。
        lock_path = path_in(self.cfg, self.lock_file)
        if lock_path.exists() and self._lock_is_alive(lock_path):
            self.log.warning("上一次运行仍在进行（pid=%s），本次跳过，避免重复发布",
                             lock_path.read_text(encoding="utf-8").strip() or "?")
            return {"started": started.isoformat(timespec="seconds"), "dry_run": True,
                    "collected": 0, "published": 0, "details": [], "stats": {},
                    "duration_sec": 0.0, "skipped": "上一轮仍在执行"}
        if lock_path.exists():
            self.log.warning("发现僵尸锁（进程已消失），自动清除后继续")
            lock_path.unlink(missing_ok=True)

        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
        except FileExistsError:
            self.log.warning("抢锁失败，本次跳过")
            return {"started": started.isoformat(timespec="seconds"), "dry_run": True,
                    "collected": 0, "published": 0, "details": [], "stats": {},
                    "duration_sec": 0.0, "skipped": "抢锁失败"}
        try:
            return self._run_body(started)
        finally:
            try:
                lock_path.unlink(missing_ok=True)
            except Exception:  # noqa: BLE001
                pass

    def _lock_is_alive(self, lock_path: Path) -> bool:
        """锁里的 pid 还活着吗？同时兜底：锁存在超过 ttl 也视为僵尸。"""
        ttl = int(self.cfg.run.get("lock_ttl_sec", 7200))
        try:
            age = time.time() - lock_path.stat().st_mtime
            if age > ttl:
                return False
            pid = int((lock_path.read_text(encoding="utf-8").strip() or "0"))
            if pid <= 0:
                return False
        except Exception:  # noqa: BLE001
            return False

        if os.name == "nt":
            return self._win_pid_alive(pid)
        try:
            os.kill(pid, 0)  # 信号 0：只探测进程是否存在
            return True
        except (ProcessLookupError, PermissionError):
            return False

    @staticmethod
    def _win_pid_alive(pid: int) -> bool:
        """Windows 下探测进程存活。

        不用 tasklist：中文 Windows 上它的输出是 GBK，Python 3.13 的解码线程
        会抛 UnicodeDecodeError。直接走 Win32 API 更干净。
        """
        try:
            import ctypes
            from ctypes import wintypes

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            k32.OpenProcess.restype = wintypes.HANDLE
            handle = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if handle:
                k32.CloseHandle(handle)
                return True
            return False
        except Exception:  # noqa: BLE001
            # 兜底：解析不到就当作已消失，宁可重复跑一次也不要永久卡死
            return False

    def _run_body(self, started: datetime) -> dict:
        dry = bool(self.cfg.run.get("dry_run"))
        self.log.info("=" * 62)
        self.log.info("yd126-social-poster 开始  %s  (dry_run=%s)",
                      started.strftime("%Y-%m-%d %H:%M:%S"), dry)
        self.log.info("=" * 62)

        items = self.collect_from_source()
        if not items:
            items = self.collect_from_inbox()

        todo = [i for i in items if self.is_new(i)]
        self.log.info("本次待发布：%d 个（采集到 %d 个）", len(todo), len(items))

        for item in todo:
            self.log.info("-" * 62)
            self.log.info("处理素材：%s (%s)", item.title, item.path.name)
            # 预处理：统一竖版规格 / 加片头片尾 / 抽封面（没 ffmpeg 会自动原样放过）
            new_path = self.pre.process(item.path, safe_name(item.title))
            if new_path != item.path:
                # 预处理产出的文件名变了（taskX.mp4 → taskX_norm.mp4），
                # 旁车元数据必须跟着搬，否则归档/发布时链接就找不回来了。
                move_sidecar(item.path, new_path)
                item.path = new_path
                item.size_bytes = new_path.stat().st_size
            res = self.publish(item)
            if dry:
                # 演练模式绝不能写台账、更不能归档 ——
                # 否则一次 --dry-run 就把素材标成「已发布」，真实那一轮全部跳过，
                # 用户会以为流水线坏了。演练就该是完全无副作用的。
                self.log.info("（演练模式：不写台账、不归档，素材保持可发布状态）")
            else:
                self.archive(item)
            self.results.append({
                "uid": item.uid,
                "title": item.title,
                "file": item.path.name,
                "platforms": {r.platform: ("success" if r.ok and r.note != "already_done"
                                           else ("already" if r.note == "already_done"
                                                 else ("skipped" if r.note == "skipped"
                                                       else f"failed: {r.error}")))
                              for r in res},
                # 评论区推广链接的投放结果（发布成功之后的附加动作，失败不影响发布）
                "comments": {r.platform: (r.comment or "") for r in res if r.comment},
            })

        summary = {
            "started": started.isoformat(timespec="seconds"),
            "dry_run": dry,
            "collected": len(items),
            "published": len(todo),
            "details": self.results,
            "stats": self.store.stats(),
            "duration_sec": round((datetime.now() - started).total_seconds(), 1),
        }
        self.store.close()
        self._write_report(summary)
        return summary

    def _write_report(self, summary: dict):
        out_dir = path_in(self.cfg, self.reports_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        lines = [
            f"# 运行报告 {summary['started']}",
            "",
            f"- dry_run: **{summary['dry_run']}**（true = 只演练，未真实上传）",
            f"- 采集素材: {summary['collected']}",
            f"- 本轮处理: {summary['published']}",
            f"- 耗时: {summary['duration_sec']}s",
            "",
        ]
        for d in summary["details"]:
            lines.append(f"## {d['title']}  `{d['file']}`")
            for plat, st in d["platforms"].items():
                c = (d.get("comments") or {}).get(plat, "")
                lines.append(f"- {plat}: {st}" + (f" ｜ 评论: {c}" if c else ""))
            lines.append("")
        stats = summary["stats"]
        lines.append("## 累计台账")
        lines.append("")
        for k, v in stats.items():
            lines.append(f"- {k}: {v}")
        stamp = datetime.now().strftime("%Y%m%d_%H%M")
        p = out_dir / f"report_{stamp}.md"
        p.write_text("\n".join(lines), encoding="utf-8")
        summary["report_path"] = str(p)
        summary["report_html"] = str(self._write_html_report(out_dir, stamp, summary))
        self.log.info("报告已写入：%s / %s", p.name, Path(summary['report_html']).name)

    @staticmethod
    def _write_html_report(out_dir: Path, stamp: str, summary: dict) -> Path:
        """生成一份可直接双击打开的 HTML 报告。"""
        badge = ("<span class='b warn'>演练模式 · 未真实上传</span>"
                 if summary["dry_run"] else "<span class='b ok'>真实上传</span>")
        rows = []
        for d in summary["details"]:
            cm = d.get("comments") or {}

            def _cm_cell(plat: str) -> str:
                c = cm.get(plat, "")
                if not c:
                    return "<td class='file'>—</td>"
                if c == "ok":
                    return "<td class='ok'>已发评论+置顶</td>"
                if c.startswith("failed"):
                    return f"<td class='bad'>评论失败</td>"
                return f"<td class='file'>{c}</td>"

            cells = "".join(
                f"<tr><td>{plat}</td><td class='{'ok' if st in ('success', 'already') else 'bad'}'>"
                f"{'成功' if st == 'success' else ('已发布过，跳过' if st == 'already' else st)}</td>"
                f"{_cm_cell(plat)}</tr>"
                for plat, st in d["platforms"].items())
            rows.append(
                f"<div class='card'><h3>{d['title']}</h3>"
                f"<p class='file'>{d['file']}</p><table>{cells}</table></div>")
        cards = "".join(rows) or "<p class='empty'>本轮无可发布素材（源站未登录 / 无新素材 / 凭据未配置）</p>"

        stats = "".join(f"<li><b>{k}</b>：{v}</li>" for k, v in summary["stats"].items())
        html = f"""<!doctype html><meta charset="utf-8"><title>运行报告 {stamp}</title>
<style>
 body{{font-family:-apple-system,'Segoe UI',sans-serif;background:#f6f7f9;color:#1c1e21;
       margin:0;padding:32px}}
 .wrap{{max-width:760px;margin:0 auto}}
 h1{{font-size:22px;margin:0 0 4px}} .sub{{color:#65676b;font-size:13px;margin-bottom:20px}}
 .b{{display:inline-block;padding:3px 10px;border-radius:12px;font-size:12px;font-weight:600}}
 .b.ok{{background:#e3f9e9;color:#147a35}} .b.warn{{background:#fff4d6;color:#8a5a00}}
 .meta{{display:flex;gap:20px;background:#fff;border:1px solid #e4e6eb;border-radius:10px;
        padding:14px 18px;margin-bottom:18px;font-size:14px}}
 .card{{background:#fff;border:1px solid #e4e6eb;border-radius:10px;padding:16px 18px;
        margin-bottom:14px}}
 .card h3{{margin:0 0 2px;font-size:16px}} .file{{color:#65676b;font-size:12px;margin:0 0 10px}}
 table{{width:100%;border-collapse:collapse;font-size:13px}}
 td{{padding:6px 0;border-top:1px solid #f0f2f5}} td:last-child{{text-align:right;font-weight:600}}
 .ok{{color:#147a35}} .bad{{color:#b42318}} .empty{{color:#65676b;font-size:14px}}
 ul{{font-size:13px;color:#444}}
</style>
<div class="wrap">
 <h1>yd126-social-poster 运行报告</h1>
 <div class="sub">{summary['started']} · 耗时 {summary['duration_sec']}s {badge}</div>
 <div class="meta"><span>采集 <b>{summary['collected']}</b></span>
   <span>本轮处理 <b>{summary['published']}</b></span></div>
 {cards}
 <div class="card"><h3>累计台账</h3><ul>{stats}</ul></div>
</div>"""
        hp = out_dir / f"report_{stamp}.html"
        hp.write_text(html, encoding="utf-8")
        return hp


def main():
    cfg = config_mod.load()
    p = Pipeline(cfg)
    summary = p.run()
    print("\n=== SUMMARY ===")
    print(f"collected={summary['collected']} published={summary['published']} "
          f"dry_run={summary['dry_run']}")
    for d in summary["details"]:
        print(f"  - {d['file']}: {d['platforms']}")
    print(f"report: {summary.get('report_path')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
