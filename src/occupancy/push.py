"""Стан двору — в Домовик (domovyk.co.ua), звідки його бачать мешканці ОСББ через бота й асистента.

Домовик до локальної мережі ЖК доступу не має, тож з'єднання відкриває лише цей процес: вихідний HTTPS-запит
зі знімком стану при кожній зміні і не рідше разу на HEARTBEAT_S (тоді знімок править і за «живий»).
Кадрів і номерів авто знімок не містить — лише місця, їхній стан і скільки камер на зв'язку. План двору
(PNG тієї ж схеми, що в порталі й боті) надсилається окремо — коли Домовик попросить, бо в нього стара версія.
Кадр місця — лише на запит мешканця: окремий потік тримає вихідний long-poll, забирає запити «кадр місця N»
і відповідає обрізаним кадром з контуром зони, як бот Spot Watch. Нічого іншого на прохання Домовика не робить.
Контракт — docs/yard-parking.md у репозиторії Домовика.

Запуск:  python -m occupancy.push   (DOMOVYK_URL, DOMOVYK_YARD_TOKEN — з `npm run yard:token` Домовика;
без токена процес просто чекає)
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import signal
import threading
import urllib.error
import urllib.request
from collections import deque
from datetime import datetime, timezone

from occupancy.camera.frames import FrameStore

from occupancy import live
from occupancy.bot import effective_state, plan_png, plan_svg, render_spot
from occupancy.config import load_config
from occupancy.store.repo import Repo

log = logging.getLogger("occupancy.push")

CHECK_S = 2          # як часто дивимося, чи змінився стан
HEARTBEAT_S = 30     # знімок без змін — не рідше; Домовик вважає зв'язок втраченим після 2 хв тиші
MAX_BACKOFF_S = 60
PLAN_MIN_S = 10      # план (~100–200 КБ) — не частіше; між ними Домовик показує попередній
SNAPSHOT_PATH = "/integrations/yard/v1/snapshot"
PLAN_PATH = "/integrations/yard/v1/plan"
FRAMES_PATH = "/integrations/yard/v1/frame-requests"
POLL_S = 25          # long-poll запитів кадрів; Домовик тримає його не довше 25 с
FRAMES_PER_MIN = 30  # більше кадрів за хвилину не віддаємо, хоч би що просив Домовик


class PushError(Exception):
    pass


# ---------- без мережі і БД (тестується окремо) ----------
def plan_version(svg: str) -> str:
    return hashlib.sha256(svg.encode()).hexdigest()[:16]


def build_snapshot(spots: list[dict], cameras: list[dict], alive: bool, now: datetime | None = None,
                   plan: str | None = None) -> dict:
    """Знімок для Домовика. Стан уже «людський»: застарілий чи без живого воркера — unknown, як і в боті."""
    out = []
    for s in spots:
        state = effective_state(s, alive)
        out.append({"code": s["code"], "label": s["number"], "kind": s["kind"], "enabled": s["enabled"],
                    "state": state if state in ("free", "occupied") else "unknown",
                    "since": s["since"] if state in ("free", "occupied") else None})
    tracked = [c for c in cameras if c["enabled"]]
    return {
        "schema": 1,
        "capturedAt": (now or datetime.now(timezone.utc)).isoformat(timespec="seconds"),
        "workerAlive": alive,
        "cameras": {"total": len(tracked), "online": sum(1 for c in tracked if alive and c["status"] == "online")},
        "spots": out,
        **({"planVersion": plan} if plan else {}),
    }


def fingerprint(snapshot: dict) -> str:
    """Те, зміна чого варта негайного надсилання: усе, крім часу знімка."""
    return json.dumps({k: v for k, v in snapshot.items() if k != "capturedAt"}, sort_keys=True, ensure_ascii=False)


def validate_url(url: str) -> str:
    url = url.strip().rstrip("/")
    if not url.startswith("https://") and not url.startswith("http://localhost") and not url.startswith("http://127.0.0.1"):
        raise ValueError("DOMOVYK_URL має бути https:// (http — лише localhost для розробки)")
    return url


# ---------- мережа ----------
class Domovyk:
    def __init__(self, base_url: str, token: str):
        self.base, self.token = validate_url(base_url), token

    def put_snapshot(self, snapshot: dict) -> dict:
        """Відповідь Домовика: {"ok": true, "planWanted": bool}."""
        return json.loads(self._request("PUT", SNAPSHOT_PATH, json.dumps(snapshot, ensure_ascii=False).encode(),
                                        {"Content-Type": "application/json"}) or b"{}")

    def put_plan(self, version: str, png: bytes) -> None:
        self._request("PUT", PLAN_PATH, png, {"Content-Type": "image/png", "X-Plan-Version": version})

    def frame_requests(self, wait_s: int) -> list[dict]:
        """[{"id": …, "spot": код місця}] — нові запити кадрів; порожньо, якщо за wait_s нічого не надійшло."""
        body = self._request("GET", f"{FRAMES_PATH}?wait={wait_s}", None, {}, timeout=wait_s + 15)
        return json.loads(body or b"{}").get("requests", [])

    def put_frame(self, request_id: str, jpeg: bytes, captured_at: str | None) -> None:
        headers = {"Content-Type": "image/jpeg", **({"X-Frame-Captured-At": captured_at} if captured_at else {})}
        self._request("PUT", f"{FRAMES_PATH}/{request_id}", jpeg, headers, gone_ok=True)

    def fail_frame(self, request_id: str, reason: str) -> None:
        self._request("POST", f"{FRAMES_PATH}/{request_id}/fail", json.dumps({"reason": reason}).encode(),
                      {"Content-Type": "application/json"}, gone_ok=True)

    def _request(self, method: str, path: str, body: bytes | None, headers: dict, timeout: float = 30,
                 gone_ok: bool = False) -> bytes:
        req = urllib.request.Request(self.base + path, method=method, data=body,
                                     headers={**headers, "Authorization": f"Bearer {self.token}"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if gone_ok and e.code == 410:   # мешканець уже не чекає кадру — повторювати нічого
                return b""
            detail = e.read(300).decode("utf-8", "replace")
            raise PushError(f"HTTP {e.code}: {detail}") from None
        except (urllib.error.URLError, OSError) as e:  # у тексті немає токена — лише причина
            raise PushError(str(e)) from None


class Pusher:
    def __init__(self, repo, client: Domovyk, clock=None, render_plan=None):
        self.repo, self.client = repo, client
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.render_plan = render_plan or plan_png
        self.plan_wanted: tuple[str, list, bool] | None = None   # версія і стан, для яких Домовик чекає план
        self.last_plan_at: datetime | None = None
        self.stop_event = threading.Event()
        self.last_sent: str | None = None
        self.last_sent_at: datetime | None = None
        self.failures = 0

    def stop(self, *_):
        self.stop_event.set()

    def tick(self) -> bool:
        """Надсилає знімок, якщо стан змінився чи час серцебиття. True — надіслано."""
        alive, _ = live.worker_alive(self.repo)
        now = self.clock()
        spots = self.repo.occupancy_current()
        version = plan_version(plan_svg(spots, alive))
        snap = build_snapshot(spots, self.repo.list_cameras(), alive, now, version)
        fp = fingerprint(snap)
        due = self.last_sent_at is None or (now - self.last_sent_at).total_seconds() >= HEARTBEAT_S
        sent = False
        if fp != self.last_sent or due:
            reply = self.client.put_snapshot(snap)
            if self.failures:
                log.info("зв'язок з Домовиком відновлено")
            self.last_sent, self.last_sent_at, self.failures = fp, now, 0
            self.plan_wanted = (version, spots, alive) if reply.get("planWanted") else None
            sent = True
        self._send_plan(now)
        return sent

    def _send_plan(self, now: datetime) -> None:
        """План — для стану з останнього прийнятого знімка, і не частіше PLAN_MIN_S."""
        if not self.plan_wanted:
            return
        if self.last_plan_at and (now - self.last_plan_at).total_seconds() < PLAN_MIN_S:
            return
        version, spots, alive = self.plan_wanted
        self.last_plan_at = now   # і при невдачі: дорогий рендер не повторюємо щотіку
        self.client.put_plan(version, self.render_plan(spots, alive))
        self.plan_wanted = None

    def run(self) -> None:
        log.info("надсилаю стан двору в %s", self.client.base)
        while not self.stop_event.is_set():
            wait = CHECK_S
            try:
                self.tick()
            except PushError as e:
                # Накопичені знімки не дозаповнюємо: актуальний лише останній, його й надішлемо після паузи
                self.failures += 1
                wait = min(MAX_BACKOFF_S, CHECK_S * 2 ** min(self.failures, 5))
                (log.warning if self.failures <= 3 else log.debug)("Домовик: %s (повтор через %s с)", e, wait)
            except Exception:  # збій БД тощо — не падаємо, пробуємо знову
                log.exception("знімок двору")
                wait = MAX_BACKOFF_S
            self.stop_event.wait(wait)


class FrameFailure(Exception):
    """Причина, яку Домовик перекладе мешканцю: unknown_spot, no_view, camera_offline, rate_limited."""


class FrameResponder:
    """Відповідає на запити кадрів з Домовика: місце за кодом → найкраща камера → кадр з контуром зони."""

    def __init__(self, repo, frames: FrameStore, client: Domovyk, clock=None):
        self.repo, self.frames, self.client = repo, frames, client
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.recent: deque[datetime] = deque()
        self.stop_event = threading.Event()

    def stop(self, *_):
        self.stop_event.set()

    def render(self, code: str) -> tuple[bytes, str | None]:
        spot = next((s for s in self.repo.occupancy_current() if s["code"] == code), None)
        if spot is None:
            raise FrameFailure("unknown_spot")
        alive, _ = live.worker_alive(self.repo)
        v = live.spot_views(self.repo, self.frames, spot["id"])
        if not v or not v["views"]:
            raise FrameFailure("no_view")
        state = effective_state(v["spot"], alive)
        for view in v["views"]:
            if view["frame_age_s"] is None:
                continue
            path = self.frames.latest_path(view["camera_id"])
            try:
                jpeg = render_spot(path.read_bytes(), view["polygon"], state)
                taken = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat(timespec="seconds")
            except (OSError, ValueError) as e:   # файл саме замінюють чи битий — пробуємо наступну камеру
                log.warning("camera %s frame: %s", view["camera_id"], e)
                continue
            return jpeg, taken
        raise FrameFailure("camera_offline")

    def handle(self, request: dict) -> None:
        now = self.clock()
        while self.recent and (now - self.recent[0]).total_seconds() > 60:
            self.recent.popleft()
        try:
            if len(self.recent) >= FRAMES_PER_MIN:
                raise FrameFailure("rate_limited")
            self.recent.append(now)
            jpeg, taken = self.render(str(request.get("spot", "")))
        except FrameFailure as e:
            self.client.fail_frame(request["id"], str(e))
            return
        self.client.put_frame(request["id"], jpeg, taken)

    def run(self) -> None:
        failures = 0
        while not self.stop_event.is_set():
            try:
                for request in self.client.frame_requests(POLL_S):
                    self.handle(request)
                failures = 0
            except PushError as e:
                failures += 1
                wait = min(MAX_BACKOFF_S, CHECK_S * 2 ** min(failures, 5))
                (log.warning if failures <= 3 else log.debug)("кадри, Домовик: %s (повтор через %s с)", e, wait)
                self.stop_event.wait(wait)
            except Exception:
                log.exception("запит кадру")
                self.stop_event.wait(MAX_BACKOFF_S)


def main() -> None:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    token = os.environ.get("DOMOVYK_YARD_TOKEN", "").strip()
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    if not token:  # сервіс є в compose завжди; без токена — не падаємо в циклі перезапусків, а чекаємо
        log.info("DOMOVYK_YARD_TOKEN не задано — надсилання в Домовик вимкнене")
        stop.wait()
        return
    cfg = load_config()
    repo = Repo(cfg["database_url"], max_size=3)
    client = Domovyk(os.environ.get("DOMOVYK_URL", "https://domovyk.co.ua"), token)
    pusher = Pusher(repo, client)
    responder = FrameResponder(repo, FrameStore(cfg["data_dir"]), client)

    def stop_all(*_):
        pusher.stop()
        responder.stop()

    signal.signal(signal.SIGTERM, stop_all)
    signal.signal(signal.SIGINT, stop_all)
    threading.Thread(target=responder.run, name="frames", daemon=True).start()
    pusher.run()


if __name__ == "__main__":
    main()
