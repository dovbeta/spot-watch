"""Поточний стан двору для читачів поза воркером (портал, Telegram-бот): чи живий воркер і камери, що бачать місце."""
from __future__ import annotations

import time

from occupancy.camera.frames import FrameStore

WORKER_STALE_S = 30  # пульс воркера старший — статуси камер у БД вважаються застарілими
STATE_STALE_S = 30   # стан місць, який воркер не оновлював довше, не гарантує нічого


def worker_alive(repo) -> tuple[bool, list[dict]]:
    ws = repo.workers()
    return any(w["age_s"] is not None and w["age_s"] < WORKER_STALE_S for w in ws), ws


def spot_views(repo, frames: FrameStore, spot_id: int) -> dict | None:
    """Камери, що бачать місце, — найкраща першою (за поточною вагою спостереження ω: якість кадру × вага ракурсу
    × свіжість; камери без кадру — в кінці). Для кожної — контур зони на кадрі. None — місця немає."""
    cur = next((s for s in repo.occupancy_current() if s["id"] == spot_id), None)
    if cur is None:
        return None
    ev = {e["camera_id"]: e for e in cur["evidence"]}
    views = []
    for z in repo.spot_zones(spot_id):
        e = ev.get(z["camera_id"], {})
        p = frames.latest_path(z["camera_id"])
        try:
            age = round(time.time() - p.stat().st_mtime, 1)
        except FileNotFoundError:
            age = None
        views.append({"camera_id": z["camera_id"], "camera_name": z["camera_name"], "polygon": z["polygon"],
                      "omega": e.get("omega", 0.0), "p": e.get("p"), "frame_age_s": age})
    views.sort(key=lambda v: (v["frame_age_s"] is None, -v["omega"]))
    return {"spot": cur, "views": views}
