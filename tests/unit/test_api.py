"""API порталу без БД: репозиторій, go2rtc і ffmpeg підмінені."""
import importlib
import sys

import pytest
from cryptography.fernet import Fernet
from psycopg.errors import UniqueViolation

from occupancy import auth


class FakeRepo:
    def __init__(self, *a, **kw):
        self.users, self.sessions, self.cams, self.ref_requests = {}, {}, {}, []
        self.worker_age = 1.0
        self.spots, self.zones, self.zones_version = [], {}, {}  # zones: (cam, spot) → zone

    def ping(self):
        pass

    # --- користувачі ---
    def _pub(self, u):
        return {k: v for k, v in u.items() if k != "password_hash"} if u else None

    def create_user(self, username, password_hash, role, display_name=None):
        if self.get_user_auth(username):
            raise UniqueViolation()
        uid = len(self.users) + 1
        self.users[uid] = {"id": uid, "username": username, "display_name": display_name, "role": role,
                           "disabled": False, "password_hash": password_hash, "last_login_at": None}
        return self._pub(self.users[uid])

    def get_user(self, uid):
        return self._pub(self.users.get(uid))

    def get_user_auth(self, username):
        return next((dict(u) for u in self.users.values() if u["username"] == username), None)

    def list_users(self):
        return [self._pub(u) for u in self.users.values()]

    def update_user(self, uid, **f):
        self.users[uid].update(f)
        return True

    def delete_user(self, uid):
        return self.users.pop(uid, None) is not None

    def create_session(self, th, uid, ttl, ip=None, ua=None):
        self.sessions[th] = uid

    def session_user(self, th, ttl):
        u = self.users.get(self.sessions.get(th))
        if not u or u["disabled"]:
            return None
        return {"id": u["id"], "username": u["username"], "display_name": u["display_name"],
                "role": u["role"], "renewed": False}

    def delete_session(self, th):
        self.sessions.pop(th, None)

    def delete_user_sessions(self, uid, keep_token_hash=None):
        self.sessions = {k: v for k, v in self.sessions.items() if v != uid or k == keep_token_hash}

    # --- камери ---
    def list_cameras(self):
        return [dict(c) for c in sorted(self.cams.values(), key=lambda c: c["name"])]

    def get_camera(self, cid):
        c = self.cams.get(cid)
        return dict(c) if c else None

    def create_camera(self, name, secret, enabled, poll, note):
        if any(c["name"] == name for c in self.cams.values()):
            raise UniqueViolation()
        cid = len(self.cams) + 1
        self.cams[cid] = {"id": cid, "name": name, "rtsp_url_secret": secret, "enabled": enabled,
                          "poll_interval_s": poll, "note": note,
                          "status": "offline" if enabled else "disabled",
                          "status_reason": "waiting" if enabled else None,
                          "status_since": "2026-10-07T10:00:00.000+00:00",
                          "last_frame_at": None, "last_error": None, "frame_w": None, "frame_h": None,
                          "reference_at": None, "reference_reset": False}
        return self.get_camera(cid)

    def update_camera(self, cid, **f):
        if cid not in self.cams:
            return None
        if "name" in f and any(c["name"] == f["name"] and c["id"] != cid for c in self.cams.values()):
            raise UniqueViolation()
        if "enabled" in f:
            self.cams[cid]["status"] = "offline" if f["enabled"] else "disabled"
        self.cams[cid].update(f)
        return self.get_camera(cid)

    def delete_camera(self, cid):
        return self.cams.pop(cid, None) is not None

    def request_reference(self, cid):
        self.ref_requests.append(cid)
        return cid in self.cams

    def status_events(self, cid, hours):
        return {"initial": None, "events": [], "now": "2026-10-07T10:00:00.000+00:00"}

    # --- місця і розмітка ---
    def sync_spots(self, spots):
        self.spots = [{"id": i, **s, "enabled": True} for i, s in enumerate(spots, 1)]

    def list_spots(self):
        return [{**s, "zones": [{"camera_id": c, "camera_name": self.cams[c]["name"]}
                                for (c, sid) in self.zones if sid == s["id"]]} for s in self.spots]

    def camera_zones(self, cid):
        if cid not in self.cams:
            return None
        return {"version": self.zones_version.get(cid, 0),
                "zones": [{"id": i, "number": str(z["spot_id"]), **z}
                          for i, ((c, _), z) in enumerate(sorted(self.zones.items()), 1) if c == cid]}

    def save_zones(self, cid, version, zones):
        from occupancy.store.repo import ZonesConflict
        if cid not in self.cams:
            return None
        if self.zones_version.get(cid, 0) != version:
            raise ZonesConflict(self.zones_version.get(cid, 0))
        self.zones = {k: v for k, v in self.zones.items() if k[0] != cid}
        for z in zones:
            self.zones[(cid, z["spot_id"])] = dict(z)
        self.zones_version[cid] = version + 1
        return version + 1

    def occupancy_current(self):
        states = getattr(self, "states", {})
        return [{"id": sp["id"], "code": sp["code"], "number": sp["number"], "kind": sp["kind"],
                 "enabled": sp["enabled"], "state": states.get(sp["id"], "unknown"), "since": None,
                 "p_occupied": 0.5, "confidence": 0, "coverage": 0, "conflict": False, "updated_at": None,
                 "age_s": 1.0, "evidence": [{"camera_id": 1, "p": 0.9}]} for sp in self.spots]

    def stats(self, a, b, tz):
        self.stats_args = (a, b, tz)
        return {"summary": {"samples": 120, "occupancy": 0.5, "coverage": 0.4, "free_avg": 3.0, "free_min": 1,
                            "total": 58, "minutes": 100.0},
                "peak": {"ts": "2026-10-08T10:00:00.000+00:00", "occupancy": 0.9, "occupied": 9, "free": 1},
                "hourly": [{"hour": 9, "weekday": 0.6, "weekend": None, "occupancy": 0.6, "free_avg": 2.0,
                            "coverage": 0.4, "samples": 60},
                           {"hour": 22, "weekday": 0.2, "weekend": None, "occupancy": 0.2, "free_avg": 8.0,
                            "coverage": 0.4, "samples": 60}],
                "daily": [], "heatmap": []}

    def stats_hourly_rows(self, a, b, tz):
        return [{"hour": "2026-10-08 09:00", "occupancy": 0.6, "free": 2.0, "occupied": 3.0, "unknown": 1.0,
                 "coverage": 0.4, "samples": 60}]

    def spot_stats(self, a, b, tz):
        return [{"id": 1, "code": "S1", "number": "1", "kind": "regular", "occupied_s": 3600, "free_s": 3600,
                 "unknown_s": 0, "arrivals": 2, "stay_avg_s": 1800}]

    def spot_history(self, sid, a, b, tz):
        return [{"state": "free", "start": "x", "end": "y", "open": True}]

    # --- перевірка точності ---
    def gt_candidates(self):
        return [{"id": 12, "code": "S12", "number": "12", "kind": "regular", "state": "occupied", "p_occupied": 0.9,
                 "confidence": 0.9, "evidence": [{"camera_id": 1, "p": 0.9, "omega": 1.0}],
                 "labels_24h": len(getattr(self, "gt", []))}]

    def spot_zones(self, sid):
        return [{"zone_id": 1, "camera_id": 1, "camera_name": "Двір", "polygon": [[0, 0], [1, 0], [1, 1], [0, 1]],
                 "weight": 1.0}]

    def add_label(self, spot_id, ts, state, predicted, p, evidence, frames, by):
        self.gt = getattr(self, "gt", [])
        self.gt.append({"id": len(self.gt) + 1, "spot_id": spot_id, "number": "12", "code": "S12", "state": state,
                        "predicted": predicted, "p_occupied": p, "evidence": evidence, "frames": frames,
                        "labeled_by": by, "ts": "2026-10-08T10:00:00.000+00:00", "hour": 13})
        return len(self.gt)

    def labels(self, a, b, tz):
        return list(reversed(getattr(self, "gt", [])))

    def labels_today(self, tz):
        return len(getattr(self, "gt", []))

    def review_data(self, cid, days):
        self.review_args = (cid, days)
        box = (0.12, 0.26, 0.28, 0.4)                                   # колеса нижче зони SQ
        return {"footprints": [{"zone_ids": [1], "box": box}] * 30,
                "samples": {1: [(0.9, 1.0, 0.0)] * 400}, "since": "2026-10-01T10:00:00.000+00:00",
                "moments": 400, "other_spots": set()}

    def workers(self):
        return [{"name": "worker", "age_s": self.worker_age}]


class FakeGo2rtc:
    def __init__(self):
        self.fail = None

    def frame_jpeg(self, name, timeout=6):
        if self.fail:
            from occupancy.camera.go2rtc import Go2rtcError
            raise Go2rtcError(self.fail)
        return b"\xff\xd8fresh"

    def streams(self):
        return {"cam_1": "rtsp://x"}


@pytest.fixture
def api(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    import occupancy.store.repo as repo_mod
    monkeypatch.setattr(repo_mod, "Repo", FakeRepo)
    monkeypatch.setenv("SECRET_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    sys.modules.pop("occupancy.api.app", None)
    mod = importlib.import_module("occupancy.api.app")
    mod.go2rtc = FakeGo2rtc()
    r = mod.repo
    r.create_user("admin", auth.hash_password("admin-pass"), "admin")
    r.create_user("op", auth.hash_password("op-pass-1"), "operator")
    r.create_user("view", auth.hash_password("view-pass"), "viewer")

    def client(user=None):
        c = TestClient(mod.app, base_url="http://portal:8000")
        if user:
            pw = {"admin": "admin-pass", "op": "op-pass-1", "view": "view-pass"}[user]
            assert c.post("/auth/login", json={"username": user, "password": pw}).status_code == 200
        return c
    yield mod, r, client
    sys.modules.pop("occupancy.api.app", None)


CAM = {"name": "Двір, північ", "rtsp_url": "rtsp://admin:S3cret@192.168.1.10:554/Streaming/Channels/101"}


def test_login_required_everywhere(api):
    _, _, client = api
    c = client()
    assert c.get("/health").json()["ok"]
    assert c.get("/api/cameras").status_code == 401
    r = c.get("/cameras/3", headers={"accept": "text/html"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login?next=/cameras/3"
    assert c.get("/login").status_code == 200 and c.get("/assets/app.css").status_code == 200


def test_camera_crud_and_password_never_leaks(api):
    mod, r, client = api
    a = client("admin")
    res = a.post("/api/cameras", json=CAM)
    assert res.status_code == 201
    cam = res.json()
    assert "S3cret" not in res.text and "rtsp_url_secret" not in cam
    assert cam["rtsp_url_masked"] == "rtsp://admin:***@192.168.1.10:554/Streaming/Channels/101"
    assert cam["status"] == "offline" and cam["status_text"] == "очікування першого кадру"
    assert "S3cret" not in r.cams[1]["rtsp_url_secret"]  # у БД — лише зашифровано
    assert mod.box.decrypt(r.cams[1]["rtsp_url_secret"]) == CAM["rtsp_url"]
    assert a.post("/api/cameras", json=CAM).status_code == 409
    assert a.post("/api/cameras", json={**CAM, "name": "x", "rtsp_url": "exec:rm -rf /"}).status_code == 422
    assert a.post("/api/cameras", json={**CAM, "name": "x", "poll_interval_s": 0.1}).status_code == 422
    assert "S3cret" not in a.get("/api/cameras").text
    # редагування без адреси не змінює адресу
    secret = r.cams[1]["rtsp_url_secret"]
    upd = a.patch("/api/cameras/1", json={"name": "  Двір,   південь ", "poll_interval_s": 5}).json()
    assert upd["name"] == "Двір, південь" and upd["poll_interval_s"] == 5 and r.cams[1]["rtsp_url_secret"] == secret
    assert a.patch("/api/cameras/1", json={"enabled": False}).json()["status"] == "disabled"
    new = a.patch("/api/cameras/1", json={"rtsp_url": "rtsp://10.0.0.9/new"}).json()
    assert new["rtsp_url_masked"] == "rtsp://10.0.0.9/new"
    assert a.delete("/api/cameras/1").json()["ok"] and a.get("/api/cameras/1").status_code == 404
    assert a.delete("/api/cameras/1").status_code == 404


def test_camera_roles(api):
    _, r, client = api
    a, o, v = client("admin"), client("op"), client("view")
    a.post("/api/cameras", json=CAM)
    assert v.get("/api/cameras").status_code == 403          # мешканець не бачить камер
    assert v.get("/api/cameras/1/frame.jpg").status_code == 403
    assert o.get("/api/cameras").status_code == 200
    assert o.get("/api/cameras/1/events").status_code == 200
    for call in (lambda c: c.post("/api/cameras", json={**CAM, "name": "y"}),
                 lambda c: c.patch("/api/cameras/1", json={"enabled": False}),
                 lambda c: c.delete("/api/cameras/1"),
                 lambda c: c.post("/api/cameras/test", json={"rtsp_url": CAM["rtsp_url"]}),
                 lambda c: c.post("/api/cameras/1/reference")):
        assert call(o).status_code == 403
    assert a.post("/api/cameras/1/reference").json()["ok"] and r.ref_requests == [1]


def test_cross_origin_write_blocked(api):
    _, _, client = api
    a = client("admin")
    assert a.post("/api/cameras", json=CAM, headers={"origin": "http://evil.example"}).status_code == 403


def test_probe_endpoints(api, monkeypatch):
    mod, _, client = api
    a = client("admin")
    seen = []

    def fake_grab(url):
        seen.append(url)
        if "bad" in url:
            raise ValueError("Невірний логін або пароль камери")
        return b"\xff\xd8jpeg", 1920, 1080
    monkeypatch.setattr(mod, "grab_frame", fake_grab)
    ok = a.post("/api/cameras/test", json={"rtsp_url": CAM["rtsp_url"]}).json()
    assert ok["ok"] and ok["width"] == 1920 and ok["image"].startswith("data:image/jpeg;base64,")
    bad = a.post("/api/cameras/test", json={"rtsp_url": "rtsp://bad/x"}).json()
    assert not bad["ok"] and "пароль" in bad["error"]
    a.post("/api/cameras", json=CAM)
    assert a.post("/api/cameras/1/test").json()["ok"] and seen[-1] == CAM["rtsp_url"]  # збережена адреса


def test_frames_and_worker_staleness(api):
    mod, r, client = api
    o = client("op")
    client("admin").post("/api/cameras", json=CAM)
    assert o.get("/api/cameras/1/frame.jpg").status_code == 404
    mod.frames.save_latest(1, b"\xff\xd8cached")
    res = o.get("/api/cameras/1/frame.jpg")
    assert res.content == b"\xff\xd8cached" and float(res.headers["x-frame-age"]) < 5
    assert o.get("/api/cameras/1/frame.jpg?fresh=1").content == b"\xff\xd8fresh"
    mod.go2rtc.fail = "go2rtc HTTP 500: rtsp://admin:S3cret@192.168.1.10 timeout"
    err = o.get("/api/cameras/1/frame.jpg?fresh=1")
    assert err.status_code == 502 and "S3cret" not in err.text
    assert o.get("/api/cameras").json()[0]["has_frame"] and not o.get("/api/cameras").json()[0]["stale"]
    r.worker_age = 120  # воркер не живий — статуси позначаються застарілими
    assert o.get("/api/cameras").json()[0]["stale"]
    assert not o.get("/api/system").json()["worker_alive"]


SQ = [[0.1, 0.1], [0.3, 0.1], [0.3, 0.3], [0.1, 0.3]]


def test_scheme_and_spots(api):
    _, _, client = api
    v, o = client("view"), client("op")
    svg = v.get("/api/scheme.svg")
    assert svg.status_code == 200 and svg.headers["content-type"].startswith("image/svg+xml")
    assert '<g id="S12"' in svg.text and '<g id="K3-6"' in svg.text
    assert v.get("/api/spots").status_code == 403
    spots = o.get("/api/spots").json()
    assert len(spots) == 58 and spots[0]["code"] == "S1" and spots[37]["number"] == "К1-1"
    assert client("admin").get("/cameras/1/zones", headers={"accept": "text/html"}).status_code == 200


def test_zones_save_and_version_conflict(api):
    _, r, client = api
    a, o = client("admin"), client("op")
    a.post("/api/cameras", json=CAM)
    assert o.get("/api/cameras/1/zones").json() == {"version": 0, "zones": []}
    body = {"version": 0, "zones": [{"spot_id": 12, "polygon": SQ}, {"spot_id": 13, "polygon": SQ, "weight": 0.5}]}
    assert o.put("/api/cameras/1/zones", json=body).status_code == 403   # оператор лише дивиться
    res = a.put("/api/cameras/1/zones", json=body)
    assert res.status_code == 200
    d = res.json()
    assert d["version"] == 1 and [z["spot_id"] for z in d["zones"]] == [12, 13] and d["zones"][1]["weight"] == 0.5
    # другий редактор з тією самою старою версією не перетирає розмітку
    assert a.put("/api/cameras/1/zones", json=body).status_code == 409
    spot12 = next(s for s in o.get("/api/spots").json() if s["id"] == 12)
    assert spot12["zones"] == [{"camera_id": 1, "camera_name": CAM["name"]}]
    # без зони в запиті — видаляється
    assert a.put("/api/cameras/1/zones", json={"version": 1, "zones": []}).json() == {"version": 2, "zones": []}
    assert a.put("/api/cameras/9/zones", json={"version": 0, "zones": []}).status_code == 404
    assert o.get("/api/cameras/9/zones").status_code == 404


@pytest.mark.parametrize("zones, msg", [
    ([{"spot_id": 999, "polygon": SQ}], "такого місця немає"),
    ([{"spot_id": 1, "polygon": SQ}, {"spot_id": 1, "polygon": SQ}], "лише одна зона"),
    ([{"spot_id": 38, "polygon": SQ[:3]}], "Місце К1-1: зона має містити 4–12 вершин"),
    ([{"spot_id": 1, "polygon": [[0, 0], [1, 0.8], [1, 0], [0, 1]]}], "перетинаються"),
    ([{"spot_id": 1, "polygon": [[0, 0], [1.5, 0], [1, 1], [0, 1]]}], "за межами кадру"),
])
def test_zones_invalid(api, zones, msg):
    _, r, client = api
    a = client("admin")
    a.post("/api/cameras", json=CAM)
    res = a.put("/api/cameras/1/zones", json={"version": 0, "zones": zones})
    assert res.status_code == 422 and msg in res.json()["detail"]
    assert r.zones == {}


def test_occupancy_current_hides_evidence_from_residents(api):
    _, r, client = api
    r.states = {1: "occupied", 2: "free", 3: "free"}
    r.spots[3]["enabled"] = False
    v, o = client("view"), client("op")
    d = v.get("/api/occupancy/current").json()
    assert d["summary"] == {"free": 2, "occupied": 1, "unknown": 54, "disabled": 1, "total": 58,
                            "occupancy": 0.333, "coverage": 0.053}
    assert d["spots"][3]["state"] == "disabled" and "evidence" not in d["spots"][0] and not d["spots"][0]["stale"]
    assert o.get("/api/occupancy/current").json()["spots"][0]["evidence"] == [{"camera_id": 1, "p": 0.9}]
    r.worker_age = 120                               # воркер не живий — стан не гарантований
    assert v.get("/api/occupancy/current").json()["spots"][0]["stale"]


def test_camera_detections(api):
    mod, _, client = api
    a, v = client("admin"), client("view")
    a.post("/api/cameras", json=CAM)
    assert a.get("/api/cameras/1/detections").status_code == 404
    assert v.get("/api/cameras/1/detections").status_code == 403
    mod.frames.save_detections(1, {"ts": 0, "detections": [], "zones": {}})
    assert a.get("/api/cameras/1/detections").json()["age_s"] > 0


def test_stats_endpoints(api):
    _, r, client = api
    v = client("view")                                           # статистика — і для мешканців
    d = v.get("/api/stats?from=2026-10-01&to=2026-10-07").json()
    assert r.stats_args == ("2026-10-01", "2026-10-07", "Europe/Kyiv")
    sm = d["summary"]
    assert sm["completeness"] == 1.0 and sm["quietest_hour"] == 22 and sm["busiest_hour"] == 9
    assert len(d["hourly"]) == 24 and d["hourly"][9]["weekday"] == 0.6 and d["hourly"][0]["samples"] == 0
    assert v.get("/api/stats").status_code == 200                # за замовчуванням — 7 днів
    a, b, _tz = r.stats_args
    from datetime import date
    assert (date.fromisoformat(b) - date.fromisoformat(a)).days == 6
    assert v.get("/api/stats?from=2026-10-07&to=2026-10-01").status_code == 422
    assert v.get("/api/stats?from=08.10.2026").status_code == 422
    assert v.get("/api/stats?from=2024-01-01&to=2026-01-01").status_code == 422
    sp = v.get("/api/stats/spots").json()["spots"][0]
    assert sp["occupied_share"] == 0.5 and sp["stay_avg_min"] == 30 and sp["arrivals"] == 2
    assert v.get("/api/spots/1/history").json()["intervals"][0]["open"]
    assert v.get("/api/spots/999/history").status_code == 404
    csv = v.get("/api/stats/export.csv?from=2026-10-08&to=2026-10-08")
    assert csv.headers["content-disposition"].endswith('parking_2026-10-08_2026-10-08.csv"')
    assert csv.content.startswith("﻿година;".encode())
    assert "2026-10-08 09:00;0,600;2,0;3,0;1,0;0,400;60" in csv.text
    assert client().get("/api/stats").status_code == 401


def test_accuracy_task_label_and_report(api):
    mod, r, client = api
    a, o, v = client("admin"), client("op"), client("view")
    a.post("/api/cameras", json=CAM)
    assert v.post("/api/accuracy/task", json={}).status_code == 403
    assert o.post("/api/accuracy/task", json={}).status_code == 409          # кадрів від камери ще немає
    mod.frames.save_latest(1, b"\xff\xd8frame")
    t = o.post("/api/accuracy/task", json={}).json()
    assert t["number"] == "12" and t["predicted"] == "occupied" and t["cameras"][0]["camera_name"] == "Двір"
    assert o.get(t["cameras"][0]["image"]).content == b"\xff\xd8frame"      # знімок, а не живий кадр
    mod.frames.save_latest(1, b"\xff\xd8newer")
    assert o.get(t["cameras"][0]["image"]).content == b"\xff\xd8frame"
    assert o.post("/api/accuracy/label", json={"token": t["token"], "state": "maybe"}).status_code == 422
    res = o.post("/api/accuracy/label", json={"token": t["token"], "state": "free"}).json()
    assert res == {"id": 1, "today": 1}
    assert o.post("/api/accuracy/label", json={"token": t["token"], "state": "free"}).status_code == 404  # уже використано
    assert o.get("/api/accuracy/labels/1/cam_1.jpg").content == b"\xff\xd8frame"
    assert r.gt[0]["frames"] == [{"camera_id": 1, "file": "cam_1.jpg", "night": False}] and r.gt[0]["labeled_by"] == "op"
    t2 = o.post("/api/accuracy/task", json={}).json()
    o.post("/api/accuracy/label", json={"token": t2["token"], "state": "occupied"})
    t3 = o.post("/api/accuracy/task", json={}).json()
    assert o.post("/api/accuracy/skip", json={"token": t3["token"], "state": "skip"}).json()["ok"]
    assert o.get(t3["cameras"][0]["image"]).status_code == 404
    assert o.get("/api/accuracy/task/../../etc/cam_1.jpg").status_code == 404
    rep = o.get("/api/accuracy/report").json()
    assert rep["total"]["labels"] == 2 and rep["total"]["accuracy"] == 0.5 and rep["total"]["false_occupied"] == 1
    assert rep["confusion"]["free"]["occupied"] == 1 and rep["confusion"]["occupied"]["occupied"] == 1
    assert rep["cameras"][0]["accuracy"] == 0.5 and rep["spots"][0]["number"] == "12"
    assert rep["day"]["labels"] == 2 and rep["errors"][0]["state"] == "free"


def test_zones_review(api):
    _, r, client = api
    a, v = client("admin"), client("view")
    a.post("/api/cameras", json=CAM)
    a.put("/api/cameras/1/zones", json={"version": 0, "zones": [{"spot_id": 12, "polygon": SQ}]})
    assert v.get("/api/cameras/1/review").status_code == 403
    d = a.get("/api/cameras/1/review?days=7").json()
    assert r.review_args == (1, 7) and d["moments"] == 400 and d["version"] == 1
    assert d["zones"]["12"]["footprints"] == 30
    s = d["suggestions"][0]
    assert s["kind"] == "shift" and s["spot_id"] == 12 and len(s["action"]["polygon"]) == 4
    assert a.get("/api/cameras/1/review?days=90").status_code == 422
    assert a.get("/api/cameras/9/review").status_code == 404


def test_spot_views_best_camera_first(api):
    mod, r, client = api
    a, v = client("admin"), client("view")
    a.post("/api/cameras", json=CAM)
    a.post("/api/cameras", json={**CAM, "name": "Друга"})
    r.spot_zones = lambda sid: [{"zone_id": 1, "camera_id": 1, "camera_name": "Двір", "polygon": SQ, "weight": 1.0},
                                {"zone_id": 2, "camera_id": 2, "camera_name": "Друга", "polygon": SQ, "weight": 1.0}]
    real = r.occupancy_current
    r.occupancy_current = lambda: [dict(s, evidence=[{"camera_id": 1, "p": 0.9, "omega": 0.3},
                                                     {"camera_id": 2, "p": 0.95, "omega": 0.8}]) for s in real()]
    mod.frames.save_latest(1, b"\xff\xd8a")
    mod.frames.save_latest(2, b"\xff\xd8b")
    assert v.get("/api/spots/1/views").status_code == 403          # мешканцям — без кадрів з камер
    d = a.get("/api/spots/1/views").json()
    assert [x["camera_id"] for x in d["views"]] == [2, 1] and d["views"][0]["polygon"] == SQ
    assert d["views"][0]["frame_age_s"] is not None
    assert a.get("/api/spots/999/views").status_code == 404
