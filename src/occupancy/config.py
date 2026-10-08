"""Конфіг: YAML (configs/default.yaml або OCCUPANCY_CONFIG) + секрети й адреси зі змінних оточення."""
from __future__ import annotations

import os
from pathlib import Path

import yaml

_DEFAULT = Path(__file__).resolve().parents[2] / "configs" / "default.yaml"


def load_config(path: str | None = None) -> dict:
    path = path or os.environ.get("OCCUPANCY_CONFIG") or _DEFAULT
    cfg = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    for env, key in (("DATABASE_URL", "database_url"), ("GO2RTC_URL", "go2rtc_url"), ("DATA_DIR", "data_dir")):
        if os.environ.get(env):
            cfg[key] = os.environ[env]
    if os.environ.get("DETECTOR_MODEL"):
        cfg.setdefault("detector", {})["model"] = os.environ["DETECTOR_MODEL"]
    if os.environ.get("DETECTOR_DEVICE"):
        cfg.setdefault("detector", {})["device"] = os.environ["DETECTOR_DEVICE"]
    if os.environ.get("DETECTOR_THREADS"):
        cfg.setdefault("detector", {})["threads"] = int(os.environ["DETECTOR_THREADS"])
    return cfg
