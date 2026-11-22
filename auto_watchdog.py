#!/usr/bin/env python
"""定时任务入口：跑一轮 run_daily → 不管成败都关机；但**卡死会超时强杀**。

为什么需要它（2026-10-25 实测两次）：
  流水线会卡在「已点击发布，等待发布结果……」这一步（YouTube 侧确认回调不来），
  日志静止、进程空转，视频其实**已经发出去了**（oEmbed 200 可验），
  但这一轮剩下的素材就全废了，而且机器永远不会关机。

看门狗的三条职责：
  1. 跑之前先过两道闸门：已有 run.lock（另一轮在跑）→ 不动；源站会话过期 → **不关机**
     （要留着机器让人工重新登录）。
  2. 正常结束 → 记退出码 → 关机。
  3. 超过 --timeout-min 还没结束 → 强杀进程树 → 记一笔 → 照常关机。
     （卡住时视频多半已发出，杀了不亏；剩下的素材下一轮会被重新挑中。）

用法：
    python auto_watchdog.py                 # 默认 210 分钟上限
    python auto_watchdog.py --timeout-min 60 --no-shutdown   # 调试用
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PY = sys.executable
LOG = ROOT / "logs" / "auto_run.log"


def log(msg: str) -> None:
    line = f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} [watchdog] {msg}"
    print(line, flush=True)
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception:  # noqa: BLE001
        pass


def session_alive() -> bool:
    """源站登录票据还在不在，且**还没过期**。

    两个都不能信：
      - preflight 的「登录态 ✅」只看 data/session/.ticket 文件在不在；
      - 只看 cookie 名字也不行 —— 过期的 abroad_ticket 仍留在 Cookies 库里
        （约 30 天寿命），只看名字会让看门狗误判会话有效，白跑一轮空采集。
    expires_utc 是 Windows FILETIME（1601-01-01 起的微秒）；0 = 会话级 cookie。
    """
    p = ROOT / "data" / "session" / "Default" / "Network" / "Cookies"
    if not p.exists():
        return False
    try:
        con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
        rows = list(con.execute(
            "select expires_utc from cookies where name = 'abroad_ticket'"))
        con.close()
    except Exception:  # noqa: BLE001
        return False
    if not rows:
        return False
    now = time.time()
    for (exp,) in rows:
        if not exp:                       # 会话级 cookie：浏览器开着就有效
            return True
        if exp / 1_000_000 - 11_644_473_600 > now:
            return True
    return False


def kill_tree(pid: int) -> None:
    """杀掉整个进程树（含 Chromium 子进程），Windows 用 taskkill /T。"""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                           capture_output=True, timeout=60)
        else:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
    except Exception as e:  # noqa: BLE001
        log(f"强杀失败: {type(e).__name__}: {e}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--timeout-min", type=int, default=210)
    ap.add_argument("--no-shutdown", action="store_true")
    args = ap.parse_args()

    lock = ROOT / "data" / "run.lock"
    if lock.exists():
        log(f"发现 {lock.name}（另一轮在跑）→ 跳过，且**不关机**")
        return 2
    if not session_alive():
        log("源站会话已过期（无 abroad_ticket）→ 跳过上传，**不关机**（留机器给人登录）")
        return 3

    started = time.time()
    log(f"开始跑 run_daily.py（上限 {args.timeout_min} 分钟）")
    proc = subprocess.Popen([PY, "run_daily.py"], cwd=str(ROOT),
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    timed_out = False
    while proc.poll() is None:
        if time.time() - started > args.timeout_min * 60:
            timed_out = True
            log(f"超过 {args.timeout_min} 分钟仍未结束 → 判定卡死，强杀进程树")
            kill_tree(proc.pid)
            try:
                proc.wait(timeout=60)
            except Exception:  # noqa: BLE001
                pass
            break
        time.sleep(15)

    dur = (time.time() - started) / 60
    if timed_out:
        log(f"本轮结束（超时强杀），耗时 {dur:.0f} 分钟")
    else:
        log(f"本轮结束，退出码 {proc.returncode}，耗时 {dur:.0f} 分钟")

    if args.no_shutdown:
        log("--no-shutdown：不关机")
        return 0
    log("120 秒后关机（shutdown /s /t 120）")
    subprocess.run(["shutdown", "/s", "/f", "/t", "120",
                    "/c", "yd126 upload finished - auto shutdown in 2 min"],
                   capture_output=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
