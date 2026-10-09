"""HTTP API і сторінки порталу: вхід, користувачі, камери (CRUD, перевірка, кадр, статус),
паркомісця і розмітка зон на кадрах камер.

Запуск:  uvicorn occupancy.api.app:app
"""
from __future__ import annotations

import base64
import json
import os
import random
import re
import shutil
import time
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from psycopg.errors import UniqueViolation
from pydantic import BaseModel, Field

from occupancy import __version__, auth, scheme
from occupancy.camera.frames import FrameStore
from occupancy.camera.go2rtc import Go2rtc, Go2rtcError, stream_name
from occupancy.camera.health import REASON_TEXT
from occupancy.camera.probe import grab_frame
from occupancy.camera.rtsp import mask_url, scrub, validate_rtsp_url
from occupancy.config import load_config
from occupancy.secretbox import SecretBox
from occupancy.store.repo import Repo, ZonesConflict
from occupancy.review import review as review_zones
from occupancy.zones import MAX_ZONES, clean_polygon

cfg = load_config()
repo = Repo(cfg["database_url"])
box = SecretBox()
go2rtc = Go2rtc(cfg["go2rtc_url"])
frames = FrameStore(cfg["data_dir"])
STATIC = Path(__file__).parent / "static"
WORKER_STALE_S = 30  # пульс воркера старший — статуси камер у БД вважаються застарілими
repo.sync_spots(scheme.spots())  # перелік місць — зі схеми двору
SCHEME_SVG = scheme.Scheme().build()

app = FastAPI(title="Spot Watch", version=__version__)
app.mount("/assets", StaticFiles(directory=STATIC), name="assets")


# ---------- автентифікація (як у parking_camera) ----------
SESSION_COOKIE = "occ_session"
SESSION_TTL_S = int(cfg.get("auth", {}).get("session_days", 30)) * 86400
COOKIE_SECURE = os.environ.get("AUTH_COOKIE_SECURE", "").lower() in ("1", "true", "yes")
PUBLIC_PATHS = {"/login", "/auth/login", "/auth/logout", "/health", "/favicon.ico", "/favicon.svg"}
_throttle = auth.LoginThrottle()


def _same_origin(request: Request) -> bool:
    """Захист від CSRF для змінних запитів (додатково до SameSite=Lax)."""
    origin = request.headers.get("origin")
    return not origin or urlsplit(origin).netloc == request.headers.get("host")


def _set_session_cookie(response: Response, token: str) -> None:
    response.set_cookie(SESSION_COOKIE, token, max_age=SESSION_TTL_S, httponly=True,
                        samesite="lax", secure=COOKIE_SECURE, path="/")


@app.middleware("http")
async def authenticate(request: Request, call_next):
    """Увесь портал — лише після входу; виняток — PUBLIC_PATHS і стилі сторінки входу."""
    path = request.url.path
    if request.method not in ("GET", "HEAD", "OPTIONS") and not _same_origin(request):
        return JSONResponse({"detail": "cross-origin request blocked"}, status_code=403)
    token = request.cookies.get(SESSION_COOKIE)
    user = None
    if token and path != "/health":
        user = await run_in_threadpool(repo.session_user, auth.token_hash(token), SESSION_TTL_S)
    request.state.user = user
    if user is None and path not in PUBLIC_PATHS and not path.startswith("/assets/"):
        if request.method == "GET" and "text/html" in request.headers.get("accept", ""):
            nxt = path + (f"?{request.url.query}" if request.url.query else "")
            return RedirectResponse(f"/login?next={quote(nxt)}", status_code=303)
        return JSONResponse({"detail": "not authenticated"}, status_code=401)
    response = await call_next(request)
    if user and user.get("renewed"):
        _set_session_cookie(response, token)
    return response


def require(role: str):
    def dep(request: Request) -> dict:
        user = getattr(request.state, "user", None)
        if not user:
            raise HTTPException(401, "not authenticated")
        if not auth.role_at_least(user["role"], role):
            raise HTTPException(403, "Недостатньо прав")
        return user
    return dep


def _public_user(u: dict) -> dict:
    return {"id": u["id"], "username": u["username"], "display_name": u.get("display_name"),
            "role": u["role"], "role_label": auth.ROLE_LABELS.get(u["role"], u["role"])}


class LoginIn(BaseModel):
    username: str
    password: str


class PasswordIn(BaseModel):
    current_password: str
    new_password: str


class UserIn(BaseModel):
    username: str
    password: str
    role: str = "viewer"
    display_name: Optional[str] = None


class UserPatch(BaseModel):
    display_name: Optional[str] = None
    role: Optional[str] = None
    disabled: Optional[bool] = None
    password: Optional[str] = None


@app.post("/auth/login")
def login(body: LoginIn, request: Request, response: Response):
    ip = request.client.host if request.client else "?"
    username = auth.normalize_username(body.username)
    wait = _throttle.retry_after(ip, username)
    if wait:
        raise HTTPException(429, f"Забагато невдалих спроб. Спробуйте через {-(-wait // 60)} хв.",
                            headers={"Retry-After": str(wait)})
    u = repo.get_user_auth(username) if username else None
    if not auth.check_login(u, body.password):
        _throttle.failed(ip, username)
        raise HTTPException(401, "Невірний логін або пароль")
    _throttle.succeeded(ip, username)
    token = auth.new_token()
    repo.create_session(auth.token_hash(token), u["id"], SESSION_TTL_S, ip, request.headers.get("user-agent"))
    _set_session_cookie(response, token)
    return _public_user(u)


@app.post("/auth/logout")
def logout(request: Request, response: Response):
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        repo.delete_session(auth.token_hash(token))
    response.delete_cookie(SESSION_COOKIE, path="/")
    return {"ok": True}


@app.get("/auth/me")
def me(user: dict = Depends(require("viewer"))):
    return _public_user(user)


@app.post("/auth/password")
def change_password(body: PasswordIn, request: Request, user: dict = Depends(require("viewer"))):
    """Зміна власного пароля; інші сесії цього користувача завершуються."""
    if not auth.check_login(repo.get_user_auth(user["username"]), body.current_password):
        raise HTTPException(400, "Поточний пароль невірний")
    try:
        pw = auth.validate_password(body.new_password)
    except ValueError as e:
        raise HTTPException(422, str(e))
    repo.update_user(user["id"], password_hash=auth.hash_password(pw))
    repo.delete_user_sessions(user["id"], keep_token_hash=auth.token_hash(request.cookies.get(SESSION_COOKIE, "")))
    return {"ok": True}


@app.get("/admin/users")
def admin_list_users(_: dict = Depends(require("admin"))):
    return repo.list_users()


@app.post("/admin/users", status_code=201)
def admin_create_user(body: UserIn, _: dict = Depends(require("admin"))):
    try:
        username = auth.validate_username(body.username)
        pw = auth.validate_password(body.password)
        role = auth.validate_role(body.role)
    except ValueError as e:
        raise HTTPException(422, str(e))
    try:
        return repo.create_user(username, auth.hash_password(pw), role, (body.display_name or "").strip() or None)
    except UniqueViolation:
        raise HTTPException(409, f"Користувач {username} вже існує")


@app.patch("/admin/users/{user_id}")
def admin_update_user(user_id: int, body: UserPatch, request: Request, admin: dict = Depends(require("admin"))):
    if not repo.get_user(user_id):
        raise HTTPException(404, "user not found")
    fields = body.model_dump(exclude_unset=True)
    if user_id == admin["id"] and (fields.get("disabled") or fields.get("role", "admin") != "admin"):
        raise HTTPException(400, "Не можна заблокувати себе чи зняти з себе роль адміністратора")
    upd: dict = {}
    try:
        if fields.get("role") is not None:
            upd["role"] = auth.validate_role(fields["role"])
        if fields.get("password") is not None:
            upd["password_hash"] = auth.hash_password(auth.validate_password(fields["password"]))
    except ValueError as e:
        raise HTTPException(422, str(e))
    if "display_name" in fields:
        upd["display_name"] = (fields["display_name"] or "").strip() or None
    if fields.get("disabled") is not None:
        upd["disabled"] = fields["disabled"]
    repo.update_user(user_id, **upd)
    if upd.get("disabled") or "password_hash" in upd:
        keep = auth.token_hash(request.cookies.get(SESSION_COOKIE, "")) if user_id == admin["id"] else None
        repo.delete_user_sessions(user_id, keep_token_hash=keep)
    return repo.get_user(user_id)


@app.delete("/admin/users/{user_id}")
def admin_delete_user(user_id: int, admin: dict = Depends(require("admin"))):
    if user_id == admin["id"]:
        raise HTTPException(400, "Не можна видалити себе")
    if not repo.delete_user(user_id):
        raise HTTPException(404, "user not found")
    return {"ok": True}


# ---------- сторінки ----------
# Сторінки віддаються будь-якому користувачу, що увійшов: права перевіряє API, а auth.js
# (data-min-role на <body>) показує «недостатньо прав» замість сирого JSON.
def _page(name: str) -> FileResponse:
    return FileResponse(STATIC / name, headers={"Cache-Control": "no-cache"})


@app.get("/login", include_in_schema=False)
def login_page():
    return _page("login.html")


@app.get("/", include_in_schema=False)
def index_page():
    return _page("index.html")


@app.get("/cameras", include_in_schema=False)
def cameras_page():
    return _page("cameras.html")


@app.get("/cameras/{camera_id}", include_in_schema=False)
def camera_page(camera_id: int):
    return _page("camera.html")


@app.get("/cameras/{camera_id}/zones", include_in_schema=False)
def zones_page(camera_id: int):
    return _page("zones.html")


@app.get("/stats", include_in_schema=False)
def stats_page():
    return _page("stats.html")


@app.get("/accuracy", include_in_schema=False)
def accuracy_page():
    return _page("accuracy.html")


@app.get("/users", include_in_schema=False)
def users_page():
    return _page("users.html")


@app.get("/favicon.svg", include_in_schema=False)
@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    return FileResponse(STATIC / "favicon.svg", media_type="image/svg+xml")


# ---------- система ----------
def _worker_alive() -> tuple[bool, list[dict]]:
    ws = repo.workers()
    return any(w["age_s"] is not None and w["age_s"] < WORKER_STALE_S for w in ws), ws


@app.get("/health", include_in_schema=False)
def health():
    try:
        repo.ping()
    except Exception:
        return JSONResponse({"ok": False, "db": False}, status_code=503)
    return {"ok": True, "db": True, "version": __version__}


@app.get("/api/system")
def system(_: dict = Depends(require("viewer"))):
    alive, workers = _worker_alive()
    try:
        streams = len(go2rtc.streams())
        g_err = None
    except Go2rtcError as e:
        streams, g_err = None, str(e)
    return {"version": __version__, "worker_alive": alive, "workers": workers,
            "go2rtc": {"ok": g_err is None, "streams": streams, "error": g_err}}


# ---------- камери ----------
class CameraIn(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    rtsp_url: str
    enabled: bool = True
    poll_interval_s: float = Field(default=cfg["camera"]["default_poll_interval_s"], ge=1, le=60)
    note: Optional[str] = Field(default=None, max_length=500)


class CameraPatch(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=60)
    rtsp_url: Optional[str] = None  # не передано — адреса не змінюється (в UI пароль не показується)
    enabled: Optional[bool] = None
    poll_interval_s: Optional[float] = Field(default=None, ge=1, le=60)
    note: Optional[str] = Field(default=None, max_length=500)


class ProbeIn(BaseModel):
    rtsp_url: str


def _url(cam: dict) -> str | None:
    try:
        return box.decrypt(cam["rtsp_url_secret"])
    except RuntimeError:
        return None


def _camera_out(cam: dict, worker_alive: bool) -> dict:
    url = _url(cam)
    out = {k: v for k, v in cam.items() if k != "rtsp_url_secret"}
    out["rtsp_url_masked"] = mask_url(url) if url else "— не вдалося розшифрувати (змінено SECRET_KEY?) —"
    out["status_text"] = REASON_TEXT.get(cam["status_reason"]) if cam["status_reason"] != "waiting" \
        else "очікування першого кадру"
    p = frames.latest_path(cam["id"])
    out["has_frame"] = p.exists()
    out["has_reference"] = frames.reference_path(cam["id"]).exists()
    # статус у БД пише воркер; якщо він не живий — статус нічого не гарантує, і UI має це показати
    out["stale"] = cam["enabled"] and not worker_alive
    return out


def _get_cam(camera_id: int) -> dict:
    cam = repo.get_camera(camera_id)
    if not cam:
        raise HTTPException(404, "Камеру не знайдено")
    return cam


def _clean_name(name: str) -> str:
    name = " ".join(name.split())
    if not name:
        raise HTTPException(422, "Вкажіть назву камери")
    return name


def _encrypt_url(url: str) -> str:
    try:
        return box.encrypt(validate_rtsp_url(url))
    except ValueError as e:
        raise HTTPException(422, str(e))


@app.get("/api/cameras")
def list_cameras(_: dict = Depends(require("operator"))):
    alive, _w = _worker_alive()
    return [_camera_out(c, alive) for c in repo.list_cameras()]


@app.post("/api/cameras", status_code=201)
def create_camera(body: CameraIn, _: dict = Depends(require("admin"))):
    try:
        cam = repo.create_camera(_clean_name(body.name), _encrypt_url(body.rtsp_url), body.enabled,
                                 body.poll_interval_s, (body.note or "").strip() or None)
    except UniqueViolation:
        raise HTTPException(409, "Камера з такою назвою вже існує")
    return _camera_out(cam, _worker_alive()[0])


@app.get("/api/cameras/{camera_id}")
def get_camera(camera_id: int, _: dict = Depends(require("operator"))):
    return _camera_out(_get_cam(camera_id), _worker_alive()[0])


@app.patch("/api/cameras/{camera_id}")
def update_camera(camera_id: int, body: CameraPatch, _: dict = Depends(require("admin"))):
    _get_cam(camera_id)
    f = body.model_dump(exclude_unset=True)
    upd: dict = {}
    if f.get("name") is not None:
        upd["name"] = _clean_name(f["name"])
    if f.get("rtsp_url"):
        upd["rtsp_url_secret"] = _encrypt_url(f["rtsp_url"])
    for k in ("enabled", "poll_interval_s"):
        if f.get(k) is not None:
            upd[k] = f[k]
    if "note" in f:
        upd["note"] = (f["note"] or "").strip() or None
    try:
        cam = repo.update_camera(camera_id, **upd)
    except UniqueViolation:
        raise HTTPException(409, "Камера з такою назвою вже існує")
    if not cam:
        raise HTTPException(404, "Камеру не знайдено")
    if "rtsp_url_secret" in upd:  # стара камера — старий еталон уже не годиться
        frames.remove(camera_id)
    return _camera_out(cam, _worker_alive()[0])


@app.delete("/api/cameras/{camera_id}")
def delete_camera(camera_id: int, _: dict = Depends(require("admin"))):
    if not repo.delete_camera(camera_id):
        raise HTTPException(404, "Камеру не знайдено")
    frames.remove(camera_id)
    return {"ok": True}


def _probe(url: str) -> dict:
    try:
        jpeg, w, h = grab_frame(url)
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "width": w, "height": h,
            "image": "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii")}


@app.post("/api/cameras/test")
def test_new_camera(body: ProbeIn, _: dict = Depends(require("admin"))):
    """Перевірка адреси до збереження: кадр і роздільність або зрозуміла причина відмови."""
    return _probe(body.rtsp_url)


@app.post("/api/cameras/{camera_id}/test")
def test_camera(camera_id: int, _: dict = Depends(require("admin"))):
    url = _url(_get_cam(camera_id))
    if not url:
        return {"ok": False, "error": "Не вдалося розшифрувати адресу: введіть її заново"}
    return _probe(url)


@app.get("/api/cameras/{camera_id}/frame.jpg")
def camera_frame(camera_id: int, fresh: bool = False, _: dict = Depends(require("operator"))):
    """Останній кадр з кешу воркера (швидко) або, з fresh=1, щойно знятий через go2rtc."""
    cam = _get_cam(camera_id)
    if fresh:
        try:
            jpeg = go2rtc.frame_jpeg(stream_name(camera_id), timeout=cfg["camera"]["fetch_timeout_s"] + 4)
        except Go2rtcError as e:
            url = _url(cam)
            raise HTTPException(502, scrub(str(e), url) if url else str(e))
        return Response(jpeg, media_type="image/jpeg",
                        headers={"Cache-Control": "no-store", "X-Frame-Age": "0"})
    p = frames.latest_path(camera_id)
    try:
        st = p.stat()
    except FileNotFoundError:
        raise HTTPException(404, "Кадрів від камери ще немає")
    return FileResponse(p, media_type="image/jpeg",
                        headers={"Cache-Control": "no-store", "X-Frame-Age": f"{time.time() - st.st_mtime:.1f}"})


@app.get("/api/cameras/{camera_id}/reference.jpg")
def camera_reference(camera_id: int, _: dict = Depends(require("operator"))):
    _get_cam(camera_id)
    p = frames.reference_path(camera_id)
    if not p.exists():
        raise HTTPException(404, "Референсного кадру ще немає")
    return FileResponse(p, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@app.post("/api/cameras/{camera_id}/reference")
def reset_reference(camera_id: int, _: dict = Depends(require("admin"))):
    """Наступний якісний кадр стане референсним (після навмисного переналаштування камери)."""
    if not repo.request_reference(camera_id):
        raise HTTPException(404, "Камеру не знайдено")
    return {"ok": True}


@app.get("/api/cameras/{camera_id}/events")
def camera_events(camera_id: int, hours: float = Query(24, gt=0, le=24 * 31),
                  _: dict = Depends(require("operator"))):
    _get_cam(camera_id)
    return repo.status_events(camera_id, hours)


# ---------- паркомісця і розмітка ----------
class ZoneIn(BaseModel):
    spot_id: int
    polygon: list
    weight: float = Field(default=1.0, ge=0, le=2)


class ZonesIn(BaseModel):
    version: int  # zones_version, з якою розмітку відкрили в редакторі
    zones: list[ZoneIn] = Field(max_length=MAX_ZONES)


@app.get("/api/scheme.svg")
def scheme_svg(_: dict = Depends(require("viewer"))):
    """План двору; місце — група з id = parking_spot.code."""
    return Response(SCHEME_SVG, media_type="image/svg+xml", headers={"Cache-Control": "no-cache"})


@app.get("/api/spots")
def list_spots(_: dict = Depends(require("operator"))):
    return repo.list_spots()


@app.get("/api/cameras/{camera_id}/zones")
def get_zones(camera_id: int, _: dict = Depends(require("operator"))):
    z = repo.camera_zones(camera_id)
    if z is None:
        raise HTTPException(404, "Камеру не знайдено")
    return z


@app.put("/api/cameras/{camera_id}/zones")
def save_zones(camera_id: int, body: ZonesIn, _: dict = Depends(require("admin"))):
    """Атомарне збереження всієї розмітки камери (зони, яких немає в запиті, видаляються)."""
    _get_cam(camera_id)
    number = {s["id"]: s["number"] for s in repo.list_spots()}
    seen, zones = set(), []
    for z in body.zones:
        label = f"Місце {number.get(z.spot_id, z.spot_id)}"
        if z.spot_id not in number:
            raise HTTPException(422, f"{label}: такого місця немає")
        if z.spot_id in seen:
            raise HTTPException(422, f"{label}: на одній камері в місця може бути лише одна зона")
        seen.add(z.spot_id)
        try:
            zones.append({"spot_id": z.spot_id, "polygon": clean_polygon(z.polygon), "weight": round(z.weight, 2)})
        except ValueError as e:
            raise HTTPException(422, f"{label}: {e}")
    try:
        version = repo.save_zones(camera_id, body.version, zones)
    except ZonesConflict:
        raise HTTPException(409, "Розмітку цієї камери щойно змінив хтось інший. Перезавантажте сторінку.")
    except ValueError as e:
        raise HTTPException(422, str(e))
    if version is None:
        raise HTTPException(404, "Камеру не знайдено")
    return repo.camera_zones(camera_id)


# ---------- стан місць ----------
STATE_STALE_S = 30  # стан місць, який воркер не оновлював довше, не гарантує нічого


@app.get("/api/occupancy/current")
def occupancy_current(user: dict = Depends(require("viewer"))):
    """Усі місця з поточним станом і підсумок. Мешканцю (viewer) — без доказів з камер."""
    rows = repo.occupancy_current()
    alive, _w = _worker_alive()
    with_evidence = auth.role_at_least(user["role"], "operator")
    spots = []
    for r in rows:
        stale = not alive or r["age_s"] is None or r["age_s"] > STATE_STALE_S
        s = {k: r[k] for k in ("id", "code", "number", "kind", "enabled", "state", "since", "p_occupied",
                               "confidence", "coverage", "conflict", "updated_at")}
        s["stale"] = stale
        if not r["enabled"]:
            s["state"] = "disabled"
        if with_evidence:
            s["evidence"] = r["evidence"]
        spots.append(s)
    summary = {st: sum(1 for s in spots if s["state"] == st) for st in ("free", "occupied", "unknown", "disabled")}
    summary["total"] = len(spots)
    known = summary["free"] + summary["occupied"]
    summary["occupancy"] = round(summary["occupied"] / known, 3) if known else None
    summary["coverage"] = round(known / max(1, summary["total"] - summary["disabled"]), 3)
    return {"spots": spots, "summary": summary, "worker_alive": alive}


@app.get("/api/cameras/{camera_id}/detections")
def camera_detections(camera_id: int, _: dict = Depends(require("operator"))):
    """Що воркер побачив на останньому кадрі камери: рамки авто і докази по зонах (для редактора розмітки)."""
    _get_cam(camera_id)
    d = frames.load_detections(camera_id)
    if d is None:
        raise HTTPException(404, "Детекцій ще немає: немає розмітки, моделі або кадрів")
    d["age_s"] = round(max(0.0, time.time() - d.get("ts", 0)), 1)
    return d


# ---------- статистика ----------
TZ = cfg.get("timezone", "Europe/Kyiv")
MAX_PERIOD_DAYS = 400


def _period(d_from: Optional[str], d_to: Optional[str]) -> tuple[str, str]:
    """Календарні дні [from, to] (YYYY-MM-DD, місцевий час); за замовчуванням — останні 7 днів."""
    today = datetime.now(ZoneInfo(TZ)).date()
    try:
        b = date.fromisoformat(d_to) if d_to else today
        a = date.fromisoformat(d_from) if d_from else b - timedelta(days=6)
    except ValueError:
        raise HTTPException(422, "Дата має бути у форматі РРРР-ММ-ДД")
    if a > b:
        raise HTTPException(422, "Початок періоду пізніше за кінець")
    if (b - a).days >= MAX_PERIOD_DAYS:
        raise HTTPException(422, f"Період не довший за {MAX_PERIOD_DAYS} днів")
    return a.isoformat(), b.isoformat()


def _r(v, n=3):
    return None if v is None else round(float(v), n)


@app.get("/api/stats")
def stats(d_from: Optional[str] = Query(None, alias="from"), d_to: Optional[str] = Query(None, alias="to"),
          _: dict = Depends(require("viewer"))):
    """Заповненість двору за період: підсумок, по годинах (будні / вихідні), по днях, теплокарта день × година.
    Заповненість = зайняті / (зайняті + вільні): місця без даних у знаменник не входять, тому поряд — покриття."""
    a, b = _period(d_from, d_to)
    s = repo.stats(a, b, TZ)
    sm, pk = s["summary"], s["peak"]
    by_hour = {h["hour"]: h for h in s["hourly"]}
    known = [h for h in s["hourly"] if h["occupancy"] is not None]
    hourly = []
    for hr in range(24):
        h = by_hour.get(hr)
        hourly.append({"hour": hr, "weekday": _r(h and h["weekday"]), "weekend": _r(h and h["weekend"]),
                       "occupancy": _r(h and h["occupancy"]), "coverage": _r(h and h["coverage"]),
                       "free_avg": _r(h and h["free_avg"], 1), "samples": h["samples"] if h else 0})
    return {
        "from": a, "to": b, "timezone": TZ,
        "summary": {
            "occupancy": _r(sm["occupancy"]), "coverage": _r(sm["coverage"]),
            "free_avg": _r(sm["free_avg"], 1), "free_min": sm["free_min"], "total": sm["total"],
            "samples": sm["samples"], "collecting_since": sm.get("collecting_since"),
            # частка хвилин періоду (від початку збору), за які є дані — воркер працював
            "completeness": _r(min(1.0, sm["samples"] / float(sm["minutes"]))) if sm["minutes"] and sm["minutes"] > 0
            else None,
            "peak": {"ts": pk["ts"], "occupancy": _r(pk["occupancy"]), "occupied": pk["occupied"], "free": pk["free"]}
            if pk else None,
            "quietest_hour": min(known, key=lambda h: h["occupancy"])["hour"] if known else None,
            "busiest_hour": max(known, key=lambda h: h["occupancy"])["hour"] if known else None,
        },
        "hourly": hourly,
        "daily": [{"day": d["day"], "occupancy": _r(d["occupancy"]), "peak": _r(d["peak"]), "free_min": d["free_min"],
                   "coverage": _r(d["coverage"]), "samples": d["samples"]} for d in s["daily"]],
        "heatmap": [{"dow": c["dow"], "hour": c["hour"], "occupancy": _r(c["occupancy"]),
                     "free_avg": _r(c["free_avg"], 1), "samples": c["samples"]} for c in s["heatmap"]],
    }


@app.get("/api/stats/spots")
def stats_spots(d_from: Optional[str] = Query(None, alias="from"), d_to: Optional[str] = Query(None, alias="to"),
                _: dict = Depends(require("viewer"))):
    """По кожному місцю: частка часу зайнятості (від часу з відомим станом), заїзди, середня стоянка."""
    a, b = _period(d_from, d_to)
    out = []
    for r in repo.spot_stats(a, b, TZ):
        occ, free, unk = float(r["occupied_s"]), float(r["free_s"]), float(r["unknown_s"])
        known = occ + free
        out.append({"id": r["id"], "code": r["code"], "number": r["number"], "kind": r["kind"],
                    "occupied_share": _r(occ / known) if known else None,
                    "known_share": _r(known / (known + unk)) if known + unk else None,
                    "occupied_h": _r(occ / 3600, 2), "arrivals": r["arrivals"],
                    "stay_avg_min": _r(float(r["stay_avg_s"]) / 60, 1) if r["stay_avg_s"] is not None else None})
    return {"from": a, "to": b, "spots": out}


@app.get("/api/spots/{spot_id}/history")
def spot_history(spot_id: int, d_from: Optional[str] = Query(None, alias="from"),
                 d_to: Optional[str] = Query(None, alias="to"), _: dict = Depends(require("viewer"))):
    """Інтервали стану місця за період (таймлайн)."""
    a, b = _period(d_from, d_to)
    if not any(s["id"] == spot_id for s in repo.list_spots()):
        raise HTTPException(404, "Місця не знайдено")
    return {"from": a, "to": b, "timezone": TZ, "intervals": repo.spot_history(spot_id, a, b, TZ)}


@app.get("/api/stats/export.csv")
def stats_csv(d_from: Optional[str] = Query(None, alias="from"), d_to: Optional[str] = Query(None, alias="to"),
              _: dict = Depends(require("viewer"))):
    """Погодинна статистика за період у CSV (роздільник «;», десяткова кома — відкривається в Excel)."""
    a, b = _period(d_from, d_to)

    def num(v, n=3):
        return "" if v is None else f"{float(v):.{n}f}".replace(".", ",")
    lines = ["година;заповненість;вільно (сер.);зайнято (сер.);невідомо (сер.);покриття;хвилин з даними"]
    for r in repo.stats_hourly_rows(a, b, TZ):
        lines.append(";".join([r["hour"], num(r["occupancy"]), num(r["free"], 1), num(r["occupied"], 1),
                               num(r["unknown"], 1), num(r["coverage"]), str(r["samples"])]))
    body = "\ufeff" + "\r\n".join(lines) + "\r\n"  # BOM: інакше Excel не розпізнає UTF-8
    return Response(body, media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="parking_{a}_{b}.csv"'})


# ---------- перевірка точності ----------
GT_STATES = ("free", "occupied", "unseen")
GT_PENDING_TTL_S = 3600
_token_ok = re.compile(r"^[0-9a-f]{32}$").match


def _gt_dir() -> Path:
    return Path(cfg["data_dir"]) / "ground_truth"


def _gt_pending(token: str) -> Path:
    if not _token_ok(token):
        raise HTTPException(404, "Завдання не знайдено")
    return _gt_dir() / "pending" / token


def _gt_cleanup() -> None:
    """Завдання, на які так і не відповіли, — прибираємо через годину."""
    root = _gt_dir() / "pending"
    if not root.exists():
        return
    for d in root.iterdir():
        try:
            if time.time() - d.stat().st_mtime > GT_PENDING_TTL_S:
                shutil.rmtree(d, ignore_errors=True)
        except OSError:
            pass


class GtTaskIn(BaseModel):
    exclude: list[int] = Field(default_factory=list, max_length=100)  # щойно пропущені місця


class GtLabelIn(BaseModel):
    token: str
    state: str


@app.post("/api/accuracy/task")
def gt_task(body: GtTaskIn, _: dict = Depends(require("operator"))):
    """Наступне місце для перевірки: найменше перевірене за добу (з випадковістю), кадри всіх його камер
    копіюються, щоб мітка стосувалась саме того моменту, що й стан системи."""
    _gt_cleanup()
    cands = [c for c in repo.gt_candidates() if c["id"] not in set(body.exclude)] or repo.gt_candidates()
    if not cands:
        raise HTTPException(404, "Немає розмічених місць: спершу розмітьте зони на камерах")
    least = min(c["labels_24h"] for c in cands)
    spot = random.choice([c for c in cands if c["labels_24h"] == least])
    token = uuid.uuid4().hex
    d = _gt_pending(token)
    d.mkdir(parents=True, exist_ok=True)
    cams, ts = [], time.time()
    for z in repo.spot_zones(spot["id"]):
        src = frames.latest_path(z["camera_id"])
        try:
            age = ts - src.stat().st_mtime
            shutil.copyfile(src, d / f"cam_{z['camera_id']}.jpg")
        except OSError:
            continue
        det = frames.load_detections(z["camera_id"]) or {}
        cams.append({"camera_id": z["camera_id"], "camera_name": z["camera_name"], "polygon": z["polygon"],
                     "weight": z["weight"], "age_s": round(age, 1), "night": det.get("q_camera", 1) < 1,
                     "image": f"/api/accuracy/task/{token}/cam_{z['camera_id']}.jpg"})
    if not cams:
        shutil.rmtree(d, ignore_errors=True)
        raise HTTPException(409, f"Немає кадрів від камер місця {spot['number']}")
    task = {"token": token, "ts": ts, "spot_id": spot["id"], "number": spot["number"], "code": spot["code"],
            "kind": spot["kind"], "predicted": spot["state"], "p_occupied": spot["p_occupied"],
            "confidence": spot["confidence"], "evidence": spot["evidence"], "cameras": cams}
    (d / "task.json").write_text(json.dumps(task, ensure_ascii=False), encoding="utf-8")
    return task


@app.get("/api/accuracy/task/{token}/cam_{camera_id}.jpg")
def gt_task_frame(token: str, camera_id: int, _: dict = Depends(require("operator"))):
    p = _gt_pending(token) / f"cam_{camera_id}.jpg"
    if not p.exists():
        raise HTTPException(404, "Кадру немає")
    return FileResponse(p, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})


@app.post("/api/accuracy/label")
def gt_label(body: GtLabelIn, user: dict = Depends(require("operator"))):
    """Відповідь оператора на завдання: мітка в БД, кадри — у data/ground_truth/<id>/."""
    if body.state not in GT_STATES:
        raise HTTPException(422, "Стан має бути free, occupied або unseen")
    d = _gt_pending(body.token)
    try:
        task = json.loads((d / "task.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise HTTPException(404, "Завдання не знайдено або застаріло — візьміть наступне")
    fr = [{"camera_id": c["camera_id"], "file": f"cam_{c['camera_id']}.jpg", "night": c["night"]}
          for c in task["cameras"]]
    label_id = repo.add_label(task["spot_id"], task["ts"], body.state, task["predicted"], task["p_occupied"],
                              task["evidence"], fr, user["username"])
    dest = _gt_dir() / str(label_id)
    shutil.rmtree(dest, ignore_errors=True)
    d.rename(dest)
    return {"id": label_id, "today": repo.labels_today(TZ)}


@app.post("/api/accuracy/skip")
def gt_skip(body: GtLabelIn, _: dict = Depends(require("operator"))):
    shutil.rmtree(_gt_pending(body.token), ignore_errors=True)
    return {"ok": True}


DAY_HOURS = range(7, 20)  # «вдень» для звіту — 07:00–19:59 за місцевим часом


def _verdict(p: float) -> str:
    return "occupied" if p >= cfg["fusion"]["p_occupied"] else "free" if p <= cfg["fusion"]["p_free"] else "unknown"


@app.get("/api/accuracy/report")
def gt_report(d_from: Optional[str] = Query(None, alias="from"), d_to: Optional[str] = Query(None, alias="to"),
              _: dict = Depends(require("operator"))):
    """Точність системи за мітками операторів: загалом, удень/уночі, по місцях і по камерах.
    Точність — частка правильних серед відповідей системи «вільне/зайняте»; «немає даних» — окремо (покриття)."""
    a, b = _period(d_from, d_to)
    rows = repo.labels(a, b, TZ)

    def agg(rs):
        seen = [r for r in rs if r["state"] != "unseen"]
        decided = [r for r in seen if r["predicted"] != "unknown"]
        ok = sum(r["predicted"] == r["state"] for r in decided)
        return {"labels": len(rs), "visible": len(seen), "decided": len(decided), "correct": ok,
                "accuracy": round(ok / len(decided), 3) if decided else None,
                "answered": round(len(decided) / len(seen), 3) if seen else None,
                "false_free": sum(r["state"] == "occupied" and r["predicted"] == "free" for r in decided),
                "false_occupied": sum(r["state"] == "free" and r["predicted"] == "occupied" for r in decided)}

    confusion = {t: {p: sum(r["state"] == t and r["predicted"] == p for r in rows)
                     for p in ("free", "occupied", "unknown")} for t in GT_STATES}
    by_spot = {}
    for r in rows:
        by_spot.setdefault((r["spot_id"], r["number"], r["code"]), []).append(r)
    spots = sorted(({"spot_id": k[0], "number": k[1], "code": k[2], **agg(v)} for k, v in by_spot.items()),
                   key=lambda s: (s["accuracy"] if s["accuracy"] is not None else 2, -s["labels"]))
    # окремо кожна камера: що сказала б вона сама (її p̂ за порогами) — так видно погано намальовану зону
    cams: dict[int, dict] = {}
    names = {c["id"]: c["name"] for c in repo.list_cameras()}
    for r in rows:
        if r["state"] == "unseen":
            continue
        for e in r["evidence"]:
            c = cams.setdefault(e["camera_id"], {"camera_id": e["camera_id"], "camera_name": names.get(e["camera_id"]),
                                                 "labels": 0, "decided": 0, "correct": 0})
            c["labels"] += 1
            v = _verdict(e["p"])
            if v != "unknown" and e.get("omega", 1) > 0:
                c["decided"] += 1
                c["correct"] += v == r["state"]
    for c in cams.values():
        c["accuracy"] = round(c["correct"] / c["decided"], 3) if c["decided"] else None
    night = lambda r: any(f.get("night") for f in r["frames"]) or r["hour"] not in DAY_HOURS  # noqa: E731
    recent = [{k: r[k] for k in ("id", "number", "code", "state", "predicted", "p_occupied", "ts", "labeled_by")}
              for r in rows if r["state"] != "unseen" and r["predicted"] not in ("unknown", r["state"])][:30]
    return {"from": a, "to": b, "total": agg(rows), "day": agg([r for r in rows if not night(r)]),
            "night": agg([r for r in rows if night(r)]), "confusion": confusion, "spots": spots,
            "cameras": sorted(cams.values(), key=lambda c: (c["accuracy"] if c["accuracy"] is not None else 2)),
            "errors": recent, "today": repo.labels_today(TZ)}


@app.get("/api/accuracy/labels/{label_id}/cam_{camera_id}.jpg")
def gt_label_frame(label_id: int, camera_id: int, _: dict = Depends(require("operator"))):
    """Кадр, на якому оператор ставив мітку (для розбору помилок)."""
    p = _gt_dir() / str(label_id) / f"cam_{camera_id}.jpg"
    if not p.exists():
        raise HTTPException(404, "Кадру немає")
    return FileResponse(p, media_type="image/jpeg")


# ---------- перевірка розмітки ----------
@app.get("/api/cameras/{camera_id}/review")
def zones_review(camera_id: int, days: float = Query(7, gt=0, le=30), _: dict = Depends(require("operator"))):
    """Що не так із розміткою камери за останні days діб: статистика зон і підказки (див. occupancy/review.py)."""
    _get_cam(camera_id)
    cz = repo.camera_zones(camera_id)
    d = repo.review_data(camera_id, days)
    zones = [{"zone_id": z["id"], "spot_id": z["spot_id"], "number": z["number"], "polygon": z["polygon"],
              "weight": z["weight"], "other_cameras": z["spot_id"] in d["other_spots"]} for z in cz["zones"]]
    r = review_zones(zones, d["footprints"], d["samples"])
    spot_of = {z["id"]: z["spot_id"] for z in cz["zones"]}
    return {"days": days, "since": d["since"], "moments": d["moments"], "version": cz["version"],
            "zones": {str(spot_of[k]): v for k, v in r["zones"].items()}, "suggestions": r["suggestions"]}


@app.get("/api/spots/{spot_id}/views")
def spot_views(spot_id: int, _: dict = Depends(require("operator"))):
    """Камери, що бачать місце, — найкраща першою (за поточною вагою спостереження ω: якість кадру × вага ракурсу
    × свіжість). Для кожної — контур зони на кадрі; сам кадр — /api/cameras/{id}/frame.jpg (лише operator+)."""
    cur = next((s for s in repo.occupancy_current() if s["id"] == spot_id), None)
    if cur is None:
        raise HTTPException(404, "Місця не знайдено")
    ev = {e["camera_id"]: e for e in cur["evidence"]}
    views = []
    for z in repo.spot_zones(spot_id):
        e = ev.get(z["camera_id"], {})
        p = frames.latest_path(z["camera_id"])
        age = round(time.time() - p.stat().st_mtime, 1) if p.exists() else None
        views.append({"camera_id": z["camera_id"], "camera_name": z["camera_name"], "polygon": z["polygon"],
                      "omega": e.get("omega", 0.0), "p": e.get("p"), "frame_age_s": age})
    views.sort(key=lambda v: (v["frame_age_s"] is None, -v["omega"]))
    return {"spot_id": spot_id, "number": cur["number"], "views": views}
