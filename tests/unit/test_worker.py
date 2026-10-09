"""Цикл камери воркера з підміненими go2rtc, БД і прямою діагностикою."""
import pytest
from pathlib import Path

import cv2
import numpy as np
import yaml

from occupancy.camera.frames import FrameStore
from occupancy.camera.go2rtc import Go2rtcError
from occupancy.camera.probe import Diagnosis, classify
from occupancy.worker import CameraLoop

CFG = yaml.safe_load((Path(__file__).parents[2] / "configs" / "default.yaml").read_text(encoding="utf-8"))["camera"]
URL = "rtsp://bot:Pa$$w0rd!@192.168.1.111:554/Streaming/Channels/101"


class FakeGo2rtc:
    def __init__(self):
        self.ok = False

    def frame_jpeg(self, name, timeout):
        if not self.ok:
            raise Go2rtcError("камера не віддає відео (go2rtc не зміг підключитися до джерела)")
        img = np.random.default_rng().integers(0, 255, (72, 128, 3), dtype=np.uint8)
        return cv2.imencode(".jpg", img)[1].tobytes()


class FakeRepo:
    def __init__(self):
        self.statuses = []

    def set_status(self, cid, status, reason, error):
        self.statuses.append((status, reason, error))

    def record_frame(self, *a):
        pass

    def reference_done(self, *a):
        pass


def make(tmp_path, diag_kind="auth"):
    calls = []

    def fake_diagnose(url):
        calls.append(url)
        return Diagnosis(diag_kind, "Невірний логін або пароль камери" if diag_kind == "auth" else "інше")
    cam = {"id": 3, "poll_interval_s": 3}
    loop = CameraLoop(cam, URL, FakeRepo(), FakeGo2rtc(), FrameStore(tmp_path), CFG, diagnose_fn=fake_diagnose)
    return loop, calls


def test_generic_go2rtc_error_is_explained_and_auth_slows_polling(tmp_path, monkeypatch):
    loop, calls = make(tmp_path)
    t = [1000.0]
    monkeypatch.setattr("occupancy.worker.time.monotonic", lambda: t[0])
    loop.tick()
    status, reason, error = loop.repo.statuses[-1]
    assert status == "offline" and error.startswith("Невірний логін або пароль") and "Pa$$" not in error
    assert loop.effective_poll_s == CFG["auth_backoff_poll_s"]       # DVR не має заблокувати користувача
    t[0] += 60
    loop.tick()
    assert len(calls) == 1                                           # пряма перевірка — не частіше за інтервал
    t[0] += CFG["diagnose_interval_s"]
    loop.tick()
    assert len(calls) == 2
    loop.go2rtc.ok = True                                            # пароль виправили — звичайний темп
    t[0] += 60
    loop.tick()
    assert loop.repo.statuses[-1][0] == "online" and loop.effective_poll_s == 3


def test_new_url_resets_diagnosis(tmp_path, monkeypatch):
    loop, calls = make(tmp_path)
    monkeypatch.setattr("occupancy.worker.time.monotonic", lambda: 500.0)
    loop.tick()
    loop.update({"id": 3, "poll_interval_s": 3}, URL.replace("bot:", "viewer:"))
    assert loop.effective_poll_s == 3
    loop.tick()
    assert len(calls) == 2  # нова адреса — перевіряємо одразу, не чекаючи інтервалу


def test_reset_also_slows_polling(tmp_path, monkeypatch):
    loop, _ = make(tmp_path, "reset")
    monkeypatch.setattr("occupancy.worker.time.monotonic", lambda: 10.0)
    loop.tick()
    assert loop.effective_poll_s == CFG["auth_backoff_poll_s"]


def test_non_auth_diagnosis_keeps_normal_polling(tmp_path, monkeypatch):
    loop, _ = make(tmp_path, "path")
    monkeypatch.setattr("occupancy.worker.time.monotonic", lambda: 10.0)
    loop.tick()
    assert loop.effective_poll_s == 3 and loop.repo.statuses[-1][2] == "інше"


def test_classify_ffprobe_errors():
    assert classify("method OPTIONS failed: 401Unauthorized")[0] == "auth"
    assert classify("Server returned 404 Not Found")[0] == "path"
    assert classify("Connection refused")[0] == "refused"
    assert classify("Failed reading RTSP data: Connection reset by peer")[0] == "reset"
    assert classify("weird") is None


# ---------- детекція і злиття ----------
from occupancy.detect import Detection  # noqa: E402
from occupancy.evidence import Zone  # noqa: E402
from occupancy.worker import Observations, SpotTracker  # noqa: E402

FULL = yaml.safe_load((Path(__file__).parents[2] / "configs" / "default.yaml").read_text(encoding="utf-8"))


class FakeDetector:
    def __init__(self, dets):
        self.dets, self.rois = dets, []

    def detect(self, img, roi=None):
        self.rois.append(roi)
        return self.dets


def detecting_loop(tmp_path, dets, zones):
    obs = Observations()
    loop = CameraLoop({"id": 3, "poll_interval_s": 3}, URL, FakeRepo(), FakeGo2rtc(), FrameStore(tmp_path), CFG,
                      detector=FakeDetector(dets), zones_fn=lambda cid: zones, observations=obs,
                      ecfg={**FULL["evidence"], "detect_interval_s": 0})
    loop.go2rtc.ok = True
    return loop, obs


def test_camera_detects_parked_car_and_writes_debug(tmp_path):
    # кадр 128×72; зона 1 — ліва половина, зона 2 — права
    zones = [Zone(1, 11, [[0, 0.5], [0.5, 0.5], [0.5, 1], [0, 1]]), Zone(2, 12, [[0.5, 0.5], [1, 0.5], [1, 1], [0.5, 1]])]
    car = Detection(5, 20, 60, 70, 0.9, "car")
    loop, obs = detecting_loop(tmp_path, [car], zones)
    loop.tick()
    assert obs.get(1, 0).p == FULL["evidence"]["p_empty"]          # перший кадр: авто ще «нове»
    loop.tick()
    o1, o2 = obs.get(1, 0), obs.get(2, 0)
    assert o1.p > 0.3 and o2.p == FULL["evidence"]["p_empty"] and o1.camera_id == 3
    d = loop.frames.load_detections(3)
    assert d["w"] == 128 and d["detections"][0]["cls"] == "car" and not d["detections"][0]["moving"]
    assert d["zones"]["11"]["cover"] > 0.45
    assert loop.detector.rois[0] == (0, 28, 128, 72)                # детекція лише на ROI зон (+10 % поля)


def test_camera_failure_gives_zero_quality(tmp_path):
    zones = [Zone(1, 11, [[0, 0], [1, 0], [1, 1], [0, 1]])]
    loop, obs = detecting_loop(tmp_path, [], zones)
    loop.tick()
    assert obs.get(1, 0).quality > 0
    loop.go2rtc.ok = False
    loop.tick()
    assert obs.get(1, 0).quality == 0                                 # місце вирішують інші камери


def test_camera_without_zones_does_not_detect(tmp_path):
    loop, obs = detecting_loop(tmp_path, [], [])
    loop.tick()
    assert loop.detector.rois == [] and loop.frames.load_detections(3) is None


class FakeStateRepo:
    def __init__(self):
        self.saved = []

    def init_spot_states(self):
        return {11: {"state": "unknown", "since": 0.0}, 12: {"state": "free", "since": 0.0}}

    def save_spot_states(self, rows, transitions):
        self.saved.append((rows, transitions))


def test_tracker_fuses_and_records_transitions():
    obs = Observations()
    repo = FakeStateRepo()
    t = SpotTracker(repo, obs, FULL["fusion"])
    t.sync_spots()
    t.set_zones({3: [Zone(1, 11, [[0, 0], [1, 0], [1, 1], [0, 1]])]})
    for now in range(1000, 1020, 2):
        obs.put(3, Zone(1, 11, []), 0.95, 1.0, now)
        t.tick(now)
    rows, _ = repo.saved[-1]
    by = {r["spot_id"]: r for r in rows}
    assert by[11]["state"] == "occupied" and by[11]["evidence"][0]["camera_id"] == 3
    assert any(tr[0] == 11 and tr[1] == "occupied" for _, trs in repo.saved for tr in trs)
    assert by[12]["coverage"] == 0                                    # місце без зон
    t.set_zones({})                                                   # розмітку видалили
    assert obs.get(1, 1020) is None


def test_detection_runs_less_often_than_polling(tmp_path, monkeypatch):
    zones = [Zone(1, 11, [[0, 0], [1, 0], [1, 1], [0, 1]])]
    loop, obs = detecting_loop(tmp_path, [], zones)
    loop.ecfg = {**loop.ecfg, "detect_interval_s": 15}
    t = [100.0]
    monkeypatch.setattr("occupancy.worker.time.monotonic", lambda: t[0])
    for _ in range(5):                       # 5 кадрів за 12 с — одна детекція
        loop.tick()
        t[0] += 3
    assert len(loop.detector.rois) == 1
    t[0] += 3
    loop.tick()
    assert len(loop.detector.rois) == 2
    loop.go2rtc.ok = False                   # збій камери — одразу quality 0, не чекаючи наступної детекції
    loop.tick()
    assert obs.get(1, 0).quality == 0


def test_camera_loop_stops_and_joins(tmp_path):
    loop, _ = make(tmp_path)
    loop.start()
    loop.stop()
    loop.join(5)                 # join() не має ламатися об атрибут зупинки (Thread._stop)
    assert not loop.is_alive()


def test_review_sample_is_recorded_not_on_every_detection(tmp_path, monkeypatch):
    zones = [Zone(1, 11, [[0, 0.5], [0.5, 0.5], [0.5, 1], [0, 1]])]
    car = Detection(5, 20, 60, 70, 0.9, "car")
    loop, _ = detecting_loop(tmp_path, [car], zones)
    loop.rcfg = {"sample_s": 120}
    rec = []
    loop.repo.record_review = lambda cid, fps, zs: rec.append((cid, fps, zs))
    t = [0.0]
    monkeypatch.setattr("occupancy.worker.time.monotonic", lambda: t[0])
    for _ in range(4):                       # 4 детекції за 9 с — одна вибірка
        loop.tick()
        t[0] += 3
    assert len(rec) == 1
    cid, fps, zs = rec[0]
    assert cid == 3 and zs[0][0] == 1 and fps == []        # перша детекція: авто ще «нове» (не нерухоме)
    t[0] += 120
    loop.tick()
    fps = rec[-1][1]
    assert len(rec) == 2 and fps[0][0] == [1] and fps[0][4] == pytest.approx(70 / 72)   # низ footprint = низ рамки


def test_reference_reset_works_for_displaced_camera_but_not_for_bad_frame(tmp_path):
    loop, _ = make(tmp_path)
    img = np.zeros((72, 128, 3), np.uint8)
    loop.frames.save_reference(3, b"old")
    loop._reference_reset = True
    loop._check_reference(0, img, b"bad", "degraded")          # чорний/завислий кадр — не еталон
    assert loop.frames.reference_path(3).read_bytes() == b"old" and loop._reference_reset
    loop.health.shift_streak = 5
    loop._check_reference(0, img, b"new", "displaced")         # камеру переналаштували — новий еталон
    assert loop.frames.reference_path(3).read_bytes() == b"new"
    assert not loop._reference_reset and loop.health.shift_streak == 0
