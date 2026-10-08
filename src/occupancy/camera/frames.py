"""Файловий кеш кадрів у data_dir (спільний том api + worker).

  frames/cam_<id>.jpg     — останній кадр (пише воркер на кожному опитуванні; мініатюри й перегляд в UI)
  reference/cam_<id>.jpg  — референсний кадр для детекції зсуву камери
  frames/cam_<id>.det.json — що воркер побачив на останньому кадрі: рамки авто й докази по зонах (для редактора)
  ground_truth/pending/<token>/ — кадри завдання перевірки точності, поки оператор не відповів
  ground_truth/<label_id>/      — кадри, на яких оператор поставив мітку (еталон і майбутній датасет)

Запис атомарний (tmp + os.replace): API ніколи не віддасть половину файлу.
"""
from __future__ import annotations

import json
import os
from pathlib import Path


class FrameStore:
    def __init__(self, data_dir: str | Path):
        self.root = Path(data_dir)

    def latest_path(self, camera_id: int) -> Path:
        return self.root / "frames" / f"cam_{camera_id}.jpg"

    def reference_path(self, camera_id: int) -> Path:
        return self.root / "reference" / f"cam_{camera_id}.jpg"

    def detections_path(self, camera_id: int) -> Path:
        return self.root / "frames" / f"cam_{camera_id}.det.json"

    @staticmethod
    def _write(path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_bytes(data)
        os.replace(tmp, path)

    def save_latest(self, camera_id: int, jpeg: bytes) -> None:
        self._write(self.latest_path(camera_id), jpeg)

    def save_reference(self, camera_id: int, jpeg: bytes) -> None:
        self._write(self.reference_path(camera_id), jpeg)

    def save_detections(self, camera_id: int, data: dict) -> None:
        self._write(self.detections_path(camera_id), json.dumps(data, ensure_ascii=False).encode())

    def load_detections(self, camera_id: int) -> dict | None:
        try:
            return json.loads(self.detections_path(camera_id).read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            return None

    def remove(self, camera_id: int) -> None:
        for p in (self.latest_path(camera_id), self.reference_path(camera_id), self.detections_path(camera_id)):
            p.unlink(missing_ok=True)
