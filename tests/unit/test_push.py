"""Надсилання стану двору в Домовик без мережі і БД: клієнт і репозиторій підмінені."""
from datetime import datetime, timedelta, timezone

import pytest

from occupancy import push

T0 = datetime(2026, 10, 9, 11, 2, tzinfo=timezone.utc)


def spot(number, state="free", kind="regular", enabled=True, age_s=1.0):
    return {"id": hash(number), "code": f"S{number}", "number": number, "kind": kind, "enabled": enabled,
            "state": state, "since": "2026-10-09T10:00:00.000+00:00", "age_s": age_s}


CAMS = [{"enabled": True, "status": "online"}, {"enabled": True, "status": "offline"},
        {"enabled": False, "status": "disabled"}]


class FakeRepo:
    def __init__(self):
        self.spots = [spot("1"), spot("2", "occupied"), spot("К1-3", kind="ev"), spot("4", enabled=False)]
        self.worker_age = 1.0

    def workers(self):
        return [{"name": "worker", "age_s": self.worker_age}]

    def occupancy_current(self):
        return self.spots

    def list_cameras(self):
        return CAMS


class FakeClient:
    base = "https://domovyk.test"

    def __init__(self):
        self.sent, self.plans, self.fail = [], [], False
        self.stored_plan = None

    def put_snapshot(self, snap):
        if self.fail:
            raise push.PushError("HTTP 502")
        self.sent.append(snap)
        return {"ok": True, "planWanted": snap.get("planVersion") != self.stored_plan}

    def put_plan(self, version, png):
        self.plans.append((version, png))
        self.stored_plan = version


def render(spots, alive):
    return b"\x89PNG" + ",".join(s["state"] for s in spots).encode()


def pusher(repo, client, now):
    return push.Pusher(repo, client, clock=lambda: now[0], render_plan=render)


def test_snapshot_shape():
    snap = push.build_snapshot(FakeRepo().spots, CAMS, True, T0)
    assert snap["capturedAt"] == "2026-10-09T11:02:00+00:00"
    assert snap["cameras"] == {"total": 2, "online": 1}
    assert snap["spots"][0] == {"code": "S1", "label": "1", "kind": "regular", "enabled": True, "state": "free",
                                "since": "2026-10-09T10:00:00.000+00:00"}
    assert snap["spots"][3]["state"] == "unknown"           # не відстежується → без стану
    assert snap["spots"][2]["kind"] == "ev"


def test_stale_state_is_unknown():
    spots = [spot("1", age_s=600)]
    assert push.build_snapshot(spots, CAMS, True, T0)["spots"][0] == {
        "code": "S1", "label": "1", "kind": "regular", "enabled": True, "state": "unknown", "since": None}
    dead = push.build_snapshot([spot("1")], CAMS, False, T0)
    assert dead["workerAlive"] is False and dead["spots"][0]["state"] == "unknown"
    assert dead["cameras"]["online"] == 0


def test_sends_on_change_and_heartbeat_only():
    repo, client, now = FakeRepo(), FakeClient(), [T0]
    p = pusher(repo, client, now)
    assert p.tick() is True                                  # перший знімок — завжди
    now[0] += timedelta(seconds=5)
    assert p.tick() is False                                 # без змін
    repo.spots[0] = spot("1", "occupied")
    assert p.tick() is True                                  # змінився стан — одразу
    now[0] += timedelta(seconds=push.HEARTBEAT_S)
    assert p.tick() is True                                  # серцебиття
    assert len(client.sent) == 3


def test_failed_send_is_retried():
    repo, client = FakeRepo(), FakeClient()
    p = pusher(repo, client, [T0])
    client.fail = True
    with pytest.raises(push.PushError):
        p.tick()
    client.fail = False
    assert p.tick() is True                                  # невдалий не вважається надісланим


@pytest.mark.parametrize("url,ok", [("https://domovyk.co.ua/", True), ("http://localhost:4100", True),
                                    ("http://domovyk.co.ua", False), ("ftp://x", False)])
def test_url_must_be_https(url, ok):
    if ok:
        assert push.validate_url(url) == url.rstrip("/")
    else:
        with pytest.raises(ValueError):
            push.validate_url(url)


def test_plan_sent_when_wanted_and_throttled(monkeypatch):
    monkeypatch.setattr(push, "plan_svg", lambda spots, alive: ",".join(s["state"] for s in spots))
    repo, client, now = FakeRepo(), FakeClient(), [T0]
    p = pusher(repo, client, now)
    p.tick()
    assert len(client.plans) == 1                            # у Домовика плану не було
    assert client.plans[0][1].startswith(b"\x89PNG")
    now[0] += timedelta(seconds=3)
    repo.spots[0] = spot("1", "occupied")
    p.tick()
    assert len(client.plans) == 1                            # змінився, але не раніше PLAN_MIN_S
    now[0] += timedelta(seconds=push.PLAN_MIN_S)
    p.tick()                                                 # знімок той самий — план дочекався черги
    assert len(client.plans) == 2 and client.plans[1][1].endswith(b"occupied,occupied,free,free")
    now[0] += timedelta(seconds=push.HEARTBEAT_S)
    p.tick()
    assert len(client.plans) == 2                            # версія збігається — план не потрібен
