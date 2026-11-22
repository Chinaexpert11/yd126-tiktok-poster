"""配置加载：config.yaml + .env，路径统一相对于项目根目录。"""
from __future__ import annotations

import os
from pathlib import Path

import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "config.yaml"


def load_config(path: Path | str = CONFIG_PATH) -> dict:
    load_dotenv(ROOT / ".env", override=False)
    with open(path, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    cfg.setdefault("_root", str(ROOT))
    return cfg


def path_in(cfg: dict, relative: str) -> Path:
    """把 config.yaml 里的相对路径解析成项目内的绝对路径，并自动建目录。"""
    p = Path(relative)
    if not p.is_absolute():
        p = ROOT / p
    return p


def ensure_dirs(cfg: dict) -> None:
    keys = [
        cfg["storage"]["download_dir"],
        cfg["storage"]["inbox_dir"],
        cfg["storage"]["published_dir"],
        cfg["source"]["session_dir"],
        cfg["logging"]["dir"],
    ]
    for rel in keys:
        path_in(cfg, rel).mkdir(parents=True, exist_ok=True)


def env(name: str, default: str = "") -> str:
    return os.getenv(name, default) or default


class Cfg:
    """薄封装，方便 cfg.source.headless 这种链式访问。"""

    def __init__(self, data: dict):
        for k, v in data.items():
            setattr(self, k, Cfg(v) if isinstance(v, dict) else v)

    def get(self, key, default=None):
        return getattr(self, key, default)

    def __repr__(self):
        return f"Cfg({self.__dict__})"


def load() -> Cfg:
    raw = load_config()
    ensure_dirs(raw)
    return Cfg(raw)
