"""occupancy-worker: опитування камер, health-check, детекція авто, злиття камер у стан місць.

Головний потік: звіряє камери з БД і потоки go2rtc (за NOTIFY cameras_changed або раз на reconcile_s),
перечитує розмітку (NOTIFY zones_changed), раз на fusion.interval_s зливає спостереження зон у стан місць,
раз на хвилину пише знімок двору для статистики (occupancy_sample) і пише пульс. Кожна увімкнена камера — окремий потік CameraLoop: кадр раз на poll_interval_s →
кеш кадру → health-check → статус у БД → детекція авто на ROI зон → докази по зонах → EMA → Observations.

Запуск:  python -m occupancy.worker
"""
from __future__ import annotations

import logging
import os
from collections import defaultdict
import signal
import socket
import threading
import time

import cv2
import numpy as np
import psycopg

from occupancy import __version__
from occupancy.camera.frames import FrameStore
from occupancy.camera.go2rtc import Go2rtc, Go2rtcError, stream_name, sync
from occupancy.camera.health import CameraHealth, estimate_shift
from occupancy.camera.probe import Diagnosis, diagnose
from occupancy.camera.rtsp import scrub
from occupancy.config import load_config
from occupancy.detect import MODEL_VERSION, YoloxDetector
from occupancy.evidence import Zone, ZoneEvidence, ZoneSmoother, roi, stationary, zone_evidence
from occupancy.fusion import Observation, SpotMachine
from occupancy.secretbox import SecretBox
from occupancy.store.repo import CAMERAS_CHANGED, ZONES_CHANGED, Repo

log = logging.getLogger("occupancy.worker")

# причини, за яких часті запити лише шкодять: невірний пароль і вже ввімкнене блокування на DVR
BACKOFF_KINDS = ("auth", "reset")


class Observations:
    """Останні згладжені спостереження зон від усіх камер (пишуть потоки камер, читає цикл злиття)."""

    def __init__(self):
        self._lock = threading.Lock()
        self._obs: dict[int, tuple[int, float, float, float, float]] = {}  # zone → (cam, p̂, quality, weight, t)

    def put(self, camera_id: int, zone: Zone, p_hat: float, quality: float, t: float) -> None:
        with self._lock:
            self._obs[zone.zone_id] = (camera_id, p_hat, quality, zone.weight, t)

    def get(self, zone_id: int, now: float) -> Observation | None:
        with self._lock:
            v = self._obs.get(zone_id)
        if v is None:
            return None
        cam, p, q, w, t = v
        return Observation(zone_id, cam, p, q, w, max(0.0, now - t))

    def retain(self, zone_ids: set[int]) -> None:
        with self._lock:
            for zid in [z for z in self._obs if z not in zone_ids]:
                del self._obs[zid]


class CameraLoop(threading.Thread):
    def __init__(self, cam: dict, url: str, repo: Repo, go2rtc: Go2rtc, frames: FrameStore, cfg: dict,
                 on_missing_stream=None, diagnose_fn=diagnose, detector: YoloxDetector | None = None,
                 zones_fn=None, observations: Observations | None = None, ecfg: dict | None = None,
                 rcfg: dict | None = None):
        super().__init__(name=f"cam-{cam['id']}", daemon=True)
        self.cam_id = cam["id"]
        self.url = url
        self.poll_s = float(cam["poll_interval_s"])
        self.repo, self.go2rtc, self.frames, self.cfg = repo, go2rtc, frames, cfg
        self.health = CameraHealth(cfg, poll_s=self.poll_s)
        self.on_missing_stream = on_missing_stream or (lambda: None)
        self._halt = threading.Event()
        self._reference: np.ndarray | None = None
        self._reference_reset = bool(cam.get("reference_reset"))
        self.diagnose_fn = diagnose_fn
        self._diag: Diagnosis | None = None   # чому камера не віддає відео (пряма перевірка, рідко)
        self._diag_at: float | None = None
        # детекція: без моделі чи розмітки камера лише стежить за здоров'ям
        self.detector, self.zones_fn, self.observations, self.ecfg = detector, zones_fn, observations, ecfg
        self.smoother = ZoneSmoother(ecfg["ema_alpha"]) if ecfg else None
        self._history: list[list] = []        # детекції кількох попередніх кадрів (фільтр рухомих авто)
        self._next_detect = 0.0               # детекція рідша за опитування: кадр — для здоров'я камери
        self.rcfg = rcfg                      # вибірка для «Перевірки розмітки» (None — не збираємо)
        self._next_review = 0.0

    @property
    def effective_poll_s(self) -> float:
        """Невірний пароль: кожен запит кадру — ще одна невдала спроба входу, а DVR Hikvision блокує
        користувача після кількох таких. Тож доки пароль не виправлено, опитуємо рідко."""
        if self._diag and self._diag.kind in BACKOFF_KINDS:
            return max(self.poll_s, float(self.cfg["auth_backoff_poll_s"]))
        return self.poll_s

    def update(self, cam: dict, url: str) -> None:
        self.poll_s = float(cam["poll_interval_s"])
        self.health.poll_s = self.poll_s
        if url != self.url:  # нова адреса = нова камера з погляду здоров'я
            self.url = url
            self.health = CameraHealth(self.cfg, poll_s=self.poll_s)
            self._diag = self._diag_at = None
            self._history = []
        if cam.get("reference_reset"):
            self._reference_reset = True

    def stop(self) -> None:
        self._halt.set()

    def run(self) -> None:
        log.info("camera %s: started (poll %.1fs)", self.cam_id, self.poll_s)
        while not self._halt.is_set():
            t0 = time.monotonic()
            try:
                self.tick()
            except Exception:  # одна несправна камера не має зупиняти потік назавжди
                log.exception("camera %s: tick failed", self.cam_id)
            self._halt.wait(max(0.2, self.effective_poll_s - (time.monotonic() - t0)))
        log.info("camera %s: stopped", self.cam_id)

    def tick(self) -> None:
        now = time.monotonic()
        img = None
        try:
            jpeg = self.go2rtc.frame_jpeg(stream_name(self.cam_id), timeout=self.cfg["fetch_timeout_s"])
            img = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
            if img is None:
                raise Go2rtcError("пошкоджений кадр")
        except Go2rtcError as e:
            msg = scrub(str(e), self.url)
            if "404" in msg:
                self.on_missing_stream()  # go2rtc перезапускався і «забув» потік — звірити негайно
            verdict = self.health.on_failure(now, self._explain(now, msg))
        else:
            self._diag = self._diag_at = None
            self.frames.save_latest(self.cam_id, jpeg)
            self.repo.record_frame(self.cam_id, img.shape[1], img.shape[0])
            verdict = self.health.on_frame(now, img)
            self._check_reference(now, img, jpeg, verdict.status)
            verdict = self.health.verdict(now)
        if self._halt.is_set():
            return  # камеру вимкнули/видалили під час кадру — статус уже виставив API
        self.repo.set_status(self.cam_id, verdict.status, verdict.reason,
                             verdict.detail if verdict.status != "online" else None)
        self.observe(img if verdict.status == "online" else None)

    def observe(self, img: np.ndarray | None) -> None:
        """Детекція авто і докази по зонах камери. img=None — кадру немає або йому не можна вірити
        (завис, чорний, камеру зрушено): зони отримують quality 0, і їхні місця вирішують інші камери."""
        if not (self.detector and self.zones_fn and self.observations):
            return
        zones = self.zones_fn(self.cam_id)
        if not zones:
            self._history = []
            return
        t = time.time()
        if img is None:
            p_hat = self.smoother.update({z.zone_id: ZoneEvidence(p=0.5, quality=0.0) for z in zones})
            for z in zones:
                self.observations.put(self.cam_id, z, p_hat.get(z.zone_id, 0.5), 0.0, t)
            return
        c = self.ecfg
        # Кадр береться часто (здоров'я камери, мініатюри), а детекція — раз на detect_interval_s: зайнятість
        # змінюється повільно, а процесор спільний з ANPR. Між детекціями спостереження зон просто старіють.
        now_m = time.monotonic()
        if now_m < self._next_detect:
            return
        self._next_detect = now_m + c.get("detect_interval_s", 0)
        h, w = img.shape[:2]
        dets = self.detector.detect(img, roi(zones, w, h, c["roi_margin"]))
        still = stationary(dets, self._history, w, h, c["moving_frac"])
        self._history = (self._history + [dets])[-c["moving_history"]:]
        mean = self.health.last_exposure[0] if self.health.last_exposure else 128
        q_camera = c["night_quality"] if mean < c["night_mean"] else 1.0  # ніч: детектор частіше пропускає
        owners: list[set[int]] = []
        ev = zone_evidence(zones, still, w, h, q_camera, c, owners)
        p_hat = self.smoother.update(ev)
        if self.rcfg and now_m >= self._next_review:
            self._next_review = now_m + self.rcfg["sample_s"]
            fr = c["footprint"]
            fps = [(sorted(owners[i]), d.x0 / w, (d.y1 - (d.y1 - d.y0) * fr) / h, d.x1 / w, d.y1 / h, d.score)
                   for i, d in enumerate(still)]
            self.repo.record_review(self.cam_id, fps, [(z.zone_id, p_hat[z.zone_id], ev[z.zone_id].quality,
                                                         ev[z.zone_id].occluded) for z in zones])
        for z in zones:
            self.observations.put(self.cam_id, z, p_hat[z.zone_id], ev[z.zone_id].quality, t)
        kept = {id(d) for d in still}
        self.frames.save_detections(self.cam_id, {
            "ts": t, "w": w, "h": h, "model": MODEL_VERSION, "q_camera": q_camera,
            "detections": [{"box": [round(d.x0 / w, 4), round(d.y0 / h, 4), round(d.x1 / w, 4), round(d.y1 / h, 4)],
                            "score": round(d.score, 3), "cls": d.cls, "moving": id(d) not in kept} for d in dets],
            "zones": {str(z.spot_id): {"p": ev[z.zone_id].p, "p_hat": round(p_hat[z.zone_id], 3),
                                       "quality": ev[z.zone_id].quality, "cover": ev[z.zone_id].cover,
                                       "occluded": ev[z.zone_id].occluded} for z in zones},
        })

    def _explain(self, now: float, msg: str) -> str:
        """go2rtc на збій відповідає загальною помилкою (часто — порожнім кадром). Щоб адмін бачив точну
        причину («невірний пароль», «невірний шлях»), раз на diagnose_interval_s перевіряємо адресу напряму."""
        if self._diag_at is None or now - self._diag_at >= self.cfg["diagnose_interval_s"]:
            self._diag_at = now
            self._diag = self.diagnose_fn(self.url)
            log.info("camera %s: diagnosis %s: %s", self.cam_id, self._diag.kind, self._diag.text)
        if not self._diag:
            return msg
        if self._diag.kind in BACKOFF_KINDS:
            return (f"{self._diag.text}. Опитування сповільнено до раз на {self.effective_poll_s:.0f} с, "
                    "щоб DVR не заблокував користувача")
        return self._diag.text

    def _check_reference(self, now: float, img: np.ndarray, jpeg: bytes, status: str) -> None:
        path = self.frames.reference_path(self.cam_id)
        if self._reference_reset or not path.exists():
            # чорний/завислий кадр еталоном не робимо; «зрушено» — не про якість кадру, а про розбіжність зі старим
            # еталоном: саме тоді адмін і перезнімає еталон (камеру переналаштували навмисно)
            if status not in ("online", "displaced"):
                return
            self.frames.save_reference(self.cam_id, jpeg)
            self.repo.reference_done(self.cam_id)
            self._reference, self._reference_reset = img, False
            self.health.reset_reference()
            log.info("camera %s: reference frame saved", self.cam_id)
            return
        if not self.health.due_shift_check(now):
            return
        if self._reference is None:
            self._reference = cv2.imread(str(path), cv2.IMREAD_COLOR)
            if self._reference is None:
                return
        shift = estimate_shift(self._reference, img, self.cfg["displacement_min_inliers"])
        self.health.on_shift(now, shift)
        log.info("camera %s: shift check ok=%s dx=%.3f dy=%.3f angle=%.1f inliers=%d", self.cam_id,
                 shift.ok, shift.dx, shift.dy, shift.angle_deg, shift.inliers)


class SpotTracker:
    """Злиття спостережень зон у стан кожного місця (fusion.SpotMachine) і запис у БД."""

    def __init__(self, repo: Repo, observations: Observations, cfg: dict):
        self.repo, self.observations, self.cfg = repo, observations, cfg
        self.machines: dict[int, SpotMachine] = {}
        self.zones_by_spot: dict[int, list[int]] = {}

    def sync_spots(self) -> None:
        """Нові місця — у таблиці стану; уже відомі зберігають свою стейт-машину."""
        for sid, st in self.repo.init_spot_states().items():
            if sid not in self.machines:
                self.machines[sid] = SpotMachine(state=st["state"], since=st["since"], cand=st["state"],
                                                 cand_since=time.time())

    def set_zones(self, zones: dict[int, list[Zone]]) -> None:
        by_spot: dict[int, list[int]] = defaultdict(list)
        for zs in zones.values():
            for z in zs:
                by_spot[z.spot_id].append(z.zone_id)
        self.zones_by_spot = dict(by_spot)
        self.observations.retain({zid for ids in by_spot.values() for zid in ids})

    def tick(self, now: float | None = None) -> int:
        now = time.time() if now is None else now
        c = self.cfg
        rows, transitions = [], []
        for sid, m in self.machines.items():
            obs = [o for zid in self.zones_by_spot.get(sid, ()) if (o := self.observations.get(zid, now))]
            if m.step(now, obs, c):
                transitions.append((sid, m.state, now))
                log.info("spot %s: %s (P=%.2f, W=%.2f)", sid, m.state, m.P, m.W)
            rows.append({"spot_id": sid, "state": m.state, "since": m.since or now, "p": round(m.P, 3),
                         "confidence": round(m.confidence, 3), "coverage": round(m.W, 3), "conflict": m.conflict,
                         "evidence": m.evidence(c["fresh_s"], c["ttl_s"])})
        self.repo.save_spot_states(rows, transitions)
        return len(transitions)


class Worker:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.cam_cfg = cfg["camera"]
        self.repo = Repo(cfg["database_url"], max_size=4)
        self.box = SecretBox()
        self.go2rtc = Go2rtc(cfg["go2rtc_url"])
        self.frames = FrameStore(cfg["data_dir"])
        self.loops: dict[int, CameraLoop] = {}
        self.name = os.environ.get("WORKER_NAME") or socket.gethostname()
        self._stop = threading.Event()
        self._sync_now = threading.Event()
        self._go2rtc_error: str | None = None
        self.detector = self._load_detector(cfg.get("detector", {}))
        self.observations = Observations()
        self.zones: dict[int, list[Zone]] = {}
        self.tracker = SpotTracker(self.repo, self.observations, cfg["fusion"])

    @staticmethod
    def _load_detector(dcfg: dict) -> YoloxDetector | None:
        path = dcfg.get("model")
        if not path or not os.path.exists(path):
            log.error("detector model not found (%s): cars are not detected, spots stay unknown. "
                      "Run scripts/fetch_model.py", path)
            return None
        det = YoloxDetector(path, conf=dcfg["conf"], iou=dcfg["iou"], threads=dcfg.get("threads", 0),
                            device=dcfg.get("device", "auto"))
        log.info("detector %s loaded on %s (input %d, conf %.2f)", MODEL_VERSION,
                 getattr(det.backend, "name", det.device), det.size, det.conf)
        return det

    def load_zones(self) -> None:
        zones: dict[int, list[Zone]] = defaultdict(list)
        for r in self.repo.all_zones():
            zones[r["camera_id"]].append(Zone(r["zone_id"], r["spot_id"], r["polygon"], float(r["weight"])))
        self.zones = dict(zones)
        self.tracker.set_zones(self.zones)
        log.info("zones loaded: %s", {cid: len(zs) for cid, zs in self.zones.items()})

    def reconcile(self) -> None:
        cams = self.repo.list_cameras()
        wanted: dict[int, tuple[dict, str]] = {}
        for cam in cams:
            if not cam["enabled"]:
                continue
            try:
                wanted[cam["id"]] = (cam, self.box.decrypt(cam["rtsp_url_secret"]))
            except RuntimeError as e:
                self.repo.set_status(cam["id"], "offline", "no_frames", str(e))
        try:
            sync(self.go2rtc, {stream_name(i): url for i, (_, url) in wanted.items()})
            self._go2rtc_error = None
        except Go2rtcError as e:
            self._go2rtc_error = str(e)
            log.warning("go2rtc sync failed: %s", e)
        for cid in list(self.loops):
            if cid not in wanted:
                self.loops.pop(cid).stop()
        for cid, (cam, url) in wanted.items():
            if cid in self.loops:
                self.loops[cid].update(cam, url)
            else:
                loop = CameraLoop(cam, url, self.repo, self.go2rtc, self.frames, self.cam_cfg,
                                  on_missing_stream=self._sync_now.set, detector=self.detector,
                                  zones_fn=lambda cid: self.zones.get(cid, []),
                                  observations=self.observations, ecfg=self.cfg["evidence"],
                                  rcfg=self.cfg.get("review"))
                self.loops[cid] = loop
                loop.start()
        known = {c["id"] for c in cams}
        for p in (self.frames.root / "frames").glob("cam_*.jpg"):  # кадри видалених камер
            try:
                if int(p.stem.split("_")[1]) not in known:
                    self.frames.remove(int(p.stem.split("_")[1]))
            except ValueError:
                pass

    def heartbeat(self) -> None:
        self.repo.worker_heartbeat(self.name, os.getpid(), __version__, {
            "cameras": sorted(self.loops), "go2rtc_error": self._go2rtc_error,
            "detector": f"{MODEL_VERSION}@{self.detector.device}" if self.detector else None})

    def run(self) -> None:
        listen = psycopg.connect(self.repo.dsn, autocommit=True)
        listen.execute(f"LISTEN {CAMERAS_CHANGED}")
        listen.execute(f"LISTEN {ZONES_CHANGED}")
        next_reconcile = next_beat = next_fusion = 0.0
        reload_zones, last_sample = True, None
        try:
            while not self._stop.is_set():
                now = time.monotonic()
                if reload_zones:
                    try:
                        self.load_zones()
                        reload_zones = False
                    except Exception:
                        log.exception("loading zones failed")
                if now >= next_reconcile or self._sync_now.is_set():
                    self._sync_now.clear()
                    try:
                        self.reconcile()
                        self.tracker.sync_spots()
                    except Exception:
                        log.exception("reconcile failed")
                    next_reconcile = now + self.cfg["worker"]["reconcile_s"]
                if now >= next_fusion:
                    try:
                        self.tracker.tick()
                        minute = int(time.time() // 60)
                        if minute != last_sample:  # знімок двору для статистики — раз на хвилину
                            self.repo.record_sample()
                            if minute % 1440 == 0 or last_sample is None:  # раз на добу — стара вибірка
                                self.repo.prune_review(self.cfg.get("review", {}).get("keep_days", 30))
                            last_sample = minute
                    except Exception:
                        log.exception("fusion failed")
                    next_fusion = now + self.cfg["fusion"]["interval_s"]
                if now >= next_beat:
                    try:
                        self.heartbeat()
                    except Exception:
                        log.exception("heartbeat failed")
                    next_beat = now + self.cfg["worker"]["heartbeat_s"]
                # чекаємо NOTIFY від API (зміна камер чи розмітки) — не довше секунди, щоб реагувати на стоп
                for n in listen.notifies(timeout=1.0, stop_after=1):
                    if n.channel == ZONES_CHANGED:
                        reload_zones = True
                    else:
                        next_reconcile = 0.0
        finally:
            for loop in self.loops.values():
                loop.stop()
            # дочекатися, поки потоки камер допрацюють поточний кадр: інакше процес завершується посеред
            # інференсу, і ONNX Runtime падає (код 139 при docker stop)
            deadline = time.monotonic() + 7  # docker stop чекає 10 с, потім SIGKILL
            for loop in self.loops.values():
                loop.join(max(0.1, deadline - time.monotonic()))
            listen.close()
            self.repo.close()

    def stop(self, *_) -> None:
        self._stop.set()


def main() -> None:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s [%(threadName)s] %(message)s")
    w = Worker(load_config())
    signal.signal(signal.SIGTERM, w.stop)
    signal.signal(signal.SIGINT, w.stop)
    w.run()


if __name__ == "__main__":
    main()
