"""Шар БД на справжньому PostgreSQL: TEST_DATABASE_URL (окрема тестова база — таблиці очищаються!)."""
import os

import psycopg
import pytest
from psycopg.errors import UniqueViolation

DSN = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL not set")


@pytest.fixture
def repo():
    from occupancy.store.repo import Repo
    r = Repo(DSN, max_size=2)
    with r.pool.connection() as c:
        c.execute("TRUNCATE camera, camera_status_event, worker_status, users, observation_zone, parking_spot,"
                  " spot_state_current, spot_state_interval, occupancy_sample, ground_truth_label, footprint_sample, zone_sample"
                  " RESTART IDENTITY CASCADE")
    yield r
    r.close()


def _events(repo, cid):
    return [(e["status"], e["reason"]) for e in repo.status_events(cid, 1)["events"]]


def test_migrations_idempotent(repo):
    from occupancy.store.repo import Repo
    Repo(DSN, max_size=1).close()
    assert repo._one("SELECT count(*) AS n FROM schema_migrations")["n"] >= 1


def test_camera_lifecycle_and_status_journal(repo):
    cam = repo.create_camera("Північ", "enc", True, 3, None)
    assert cam["status"] == "offline" and cam["status_reason"] == "waiting"
    with pytest.raises(UniqueViolation):
        repo.create_camera("Північ", "enc2", True, 3, None)
    cid = cam["id"]
    repo.set_status(cid, "online", None, None)
    repo.set_status(cid, "online", None, None)              # той самий статус — без нового запису
    repo.set_status(cid, "degraded", "frozen", "завис")
    repo.set_status(cid, "degraded", "dark", "чорний")      # інша причина — новий запис
    assert _events(repo, cid) == [("offline", "created"), ("online", None),
                                  ("degraded", "frozen"), ("degraded", "dark")]
    assert repo.get_camera(cid)["last_error"] == "чорний"
    # вимкнення: статус ставить API одразу; запізнілий вердикт воркера не перезаписує його
    assert repo.update_camera(cid, enabled=False)["status"] == "disabled"
    repo.set_status(cid, "online", None, None)
    assert repo.get_camera(cid)["status"] == "disabled"
    on = repo.update_camera(cid, enabled=True)
    assert (on["status"], on["status_reason"]) == ("offline", "waiting")
    # нова адреса — статус скидається; лише назва — ні
    repo.set_status(cid, "online", None, None)
    assert repo.update_camera(cid, name="Північ-2")["status"] == "online"
    assert repo.update_camera(cid, rtsp_url_secret="enc-new")["status"] == "offline"
    repo.record_frame(cid, 1920, 1080)
    c = repo.get_camera(cid)
    assert (c["frame_w"], c["frame_h"]) == (1920, 1080) and c["last_frame_at"]
    assert repo.request_reference(cid) and repo.get_camera(cid)["reference_reset"]
    repo.reference_done(cid)
    c = repo.get_camera(cid)
    assert not c["reference_reset"] and c["reference_at"]
    assert repo.delete_camera(cid) and repo.get_camera(cid) is None and not repo.delete_camera(cid)
    assert repo.update_camera(cid, name="x") is None


def test_changes_notify_worker(repo):
    with psycopg.connect(DSN, autocommit=True) as listen:
        listen.execute("LISTEN cameras_changed")
        cam = repo.create_camera("Схід", "enc", True, 3, None)
        repo.update_camera(cam["id"], poll_interval_s=5)
        repo.delete_camera(cam["id"])
        got = list(listen.notifies(timeout=2, stop_after=3))
    assert [n.channel for n in got] == ["cameras_changed"] * 3


def test_worker_heartbeat(repo):
    repo.worker_heartbeat("w1", 10, "0.1.0", {"cameras": [1]})
    repo.worker_heartbeat("w1", 10, "0.1.0", {"cameras": [1, 2]})
    w = repo.workers()
    assert len(w) == 1 and w[0]["info"] == {"cameras": [1, 2]} and w[0]["age_s"] < 5


SQ = [[0.1, 0.1], [0.3, 0.1], [0.3, 0.3], [0.1, 0.3]]


def test_sync_spots_idempotent(repo):
    from occupancy.scheme import spots
    repo.sync_spots(spots())
    repo.sync_spots(spots())
    got = repo.list_spots()
    assert len(got) == 58 and got[0]["code"] == "S1" and got[0]["zones"] == []
    assert [s["sort_order"] for s in got] == list(range(1, 59))  # редактор будує з нього «ряд»
    # перейменування на схемі оновлює номер, id місця (і його розмітка) лишаються
    changed = [dict(s, number="1A") if s["code"] == "S1" else s for s in spots()]
    repo.sync_spots(changed)
    assert repo.list_spots()[0]["number"] == "1A" and repo.list_spots()[0]["id"] == got[0]["id"]


def test_zones_save_upsert_conflict_and_cascade(repo):
    from occupancy.scheme import spots
    from occupancy.store.repo import ZonesConflict
    repo.sync_spots(spots())
    s1, s2 = (s["id"] for s in repo.list_spots()[:2])
    a = repo.create_camera("A", "enc", True, 3, None)["id"]
    b = repo.create_camera("B", "enc", True, 3, None)["id"]
    assert repo.camera_zones(a) == {"version": 0, "zones": []} and repo.camera_zones(999) is None
    with psycopg.connect(DSN, autocommit=True) as listen:
        listen.execute("LISTEN zones_changed")
        assert repo.save_zones(a, 0, [{"spot_id": s1, "polygon": SQ, "weight": 1.0},
                                      {"spot_id": s2, "polygon": SQ, "weight": 0.5}]) == 1
        got = list(listen.notifies(timeout=2, stop_after=1))
    assert got[0].payload == str(a)
    z = repo.camera_zones(a)
    assert z["version"] == 1 and [(x["code"], x["polygon"], x["weight"]) for x in z["zones"]] ==         [("S1", SQ, 1.0), ("S2", SQ, 0.5)]
    zid = z["zones"][0]["id"]
    with pytest.raises(ZonesConflict):
        repo.save_zones(a, 0, [])
    with pytest.raises(ValueError):
        repo.save_zones(a, 1, [{"spot_id": 99999, "polygon": SQ, "weight": 1.0}])
    assert repo.camera_zones(a)["version"] == 1                 # невдале збереження нічого не змінило
    # повторне збереження: зона S1 оновлюється на місці (той самий id), S2 видаляється
    moved = [[x + 0.1, y] for x, y in SQ]
    assert repo.save_zones(a, 1, [{"spot_id": s1, "polygon": moved, "weight": 1.0}]) == 2
    z = repo.camera_zones(a)["zones"]
    assert [(x["id"], x["polygon"]) for x in z] == [(zid, moved)]
    # те саме місце на іншій камері — окрема зона; місце знає обидві камери
    repo.save_zones(b, 0, [{"spot_id": s1, "polygon": SQ, "weight": 1.0}])
    assert [c["camera_name"] for c in repo.list_spots()[0]["zones"]] == ["A", "B"]
    assert repo.get_camera(a)["zones"] == 1 and repo.get_camera(a)["zones_version"] == 2
    assert repo.save_zones(a, 2, []) == 3 and repo.camera_zones(a)["zones"] == []
    repo.delete_camera(b)                                         # зони камери видаляються разом з нею
    assert repo.list_spots()[0]["zones"] == []


def test_spot_states_and_history(repo):
    from occupancy.scheme import spots
    repo.sync_spots(spots())
    s1 = repo.list_spots()[0]["id"]
    st = repo.init_spot_states()
    assert len(st) == 58 and st[s1]["state"] == "unknown"
    assert repo.init_spot_states() == st                               # повторно — без нових інтервалів
    assert repo._one("SELECT count(*) AS n FROM spot_state_interval")["n"] == 58
    cam = repo.create_camera("A", "enc", True, 3, None)["id"]
    row = {"spot_id": s1, "state": "occupied", "since": 1_800_000_000.0, "p": 0.91, "confidence": 0.91,
           "coverage": 1.0, "conflict": False, "evidence": [{"zone_id": 1, "camera_id": cam, "p": 0.91}]}
    with psycopg.connect(DSN, autocommit=True) as listen:
        listen.execute("LISTEN spots_changed")
        repo.save_spot_states([row], [(s1, "occupied", 1_800_000_000.0)])
        assert list(listen.notifies(timeout=2, stop_after=1))[0].payload == "1"
    repo.save_spot_states([dict(row, state="free", since=1_800_000_060.0)], [(s1, "free", 1_800_000_060.0)])
    hist = repo._q("SELECT state::text AS state, extract(epoch FROM started_at) AS a, extract(epoch FROM ended_at) AS b"
                   " FROM spot_state_interval WHERE spot_id=%s ORDER BY started_at", (s1,))
    assert [h["state"] for h in hist] == ["unknown", "occupied", "free"]
    assert float(hist[1]["a"]) == 1_800_000_000 and float(hist[1]["b"]) == 1_800_000_060 and hist[2]["b"] is None
    cur = repo.occupancy_current()[0]
    assert cur["state"] == "free" and cur["evidence"][0]["camera_name"] == "A" and cur["age_s"] < 5
    # рестарт воркера продовжує з того ж стану
    assert repo.init_spot_states()[s1] == {"state": "free", "since": 1_800_000_060.0}


def _ts(s):
    """Київський час (UTC+3 у жовтні) → unix."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    return datetime.fromisoformat(s).replace(tzinfo=ZoneInfo("Europe/Kyiv")).timestamp()


def test_stats_hourly_daily_and_local_days(repo):
    rows = []
    # пт 2026-10-02: 10:00–10:59 заповнено на 3/4 (2 місця без даних), 23:00 — 1/4; сб 10-10 10:00 — усе зайняте
    for day, hour, occ, free, unk in (("2026-10-02", 10, 3, 1, 2), ("2026-10-02", 23, 1, 3, 2), ("2026-10-03", 10, 6, 0, 0)):
        for m in range(60):
            rows.append((_ts(f"{day}T{hour:02d}:{m:02d}:00"), 6, free, occ, unk))
    with repo.pool.connection() as c, c.cursor() as cur:
        cur.executemany("INSERT INTO occupancy_sample VALUES (to_timestamp(%s), %s, %s, %s, %s)", rows)
    s = repo.stats("2026-10-02", "2026-10-03", "Europe/Kyiv")
    assert s["summary"]["samples"] == 180
    assert float(s["summary"]["occupancy"]) == pytest.approx((0.75 + 0.25 + 1.0) / 3)
    h = {r["hour"]: r for r in s["hourly"]}
    assert set(h) == {10, 23}                                    # 23:00 за Києвом — не наступна доба UTC
    assert float(h[10]["weekday"]) == pytest.approx(0.75) and float(h[10]["weekend"]) == 1.0
    assert h[23]["weekend"] is None
    d = {r["day"]: r for r in s["daily"]}
    assert set(d) == {"2026-10-02", "2026-10-03"} and float(d["2026-10-02"]["peak"]) == 0.75
    assert {(c["dow"], c["hour"]) for c in s["heatmap"]} == {(5, 10), (5, 23), (6, 10)}
    assert s["peak"]["occupancy"] == 1.0 and s["peak"]["ts"].startswith("2026-10-03T07:59")
    assert repo.stats("2026-10-03", "2026-10-03", "Europe/Kyiv")["summary"]["samples"] == 60
    csv = repo.stats_hourly_rows("2026-10-02", "2026-10-02", "Europe/Kyiv")
    assert [r["hour"] for r in csv] == ["2026-10-02 10:00", "2026-10-02 23:00"]


def test_record_sample_once_per_minute(repo):
    from occupancy.scheme import spots
    repo.sync_spots(spots())
    repo.init_spot_states()
    repo.record_sample()
    repo.record_sample()
    r = repo._q("SELECT total, unknown FROM occupancy_sample")
    assert r == [{"total": 58, "unknown": 58}]


def test_spot_stats_and_history(repo):
    from occupancy.scheme import spots
    repo.sync_spots(spots())
    s1 = repo.list_spots()[0]["id"]
    ivs = [("unknown", "2026-10-02T08:00", "2026-10-02T09:00"), ("free", "2026-10-02T09:00", "2026-10-02T10:00"),
           ("occupied", "2026-10-02T10:00", "2026-10-02T12:00"), ("free", "2026-10-02T12:00", "2026-10-02T13:00"),
           ("occupied", "2026-10-02T13:00", "2026-10-03T01:00"), ("unknown", "2026-10-03T01:00", "2026-10-03T02:00"),
           ("occupied", "2026-10-03T02:00", None)]                # заїзд після «невідомо» — не рахується
    with repo.pool.connection() as c, c.cursor() as cur:
        cur.executemany("INSERT INTO spot_state_interval(spot_id, state, started_at, ended_at)"
                        " VALUES (%s, %s, to_timestamp(%s), to_timestamp(%s))",
                        [(s1, st, _ts(a), _ts(b) if b else None) for st, a, b in ivs])
    st = next(r for r in repo.spot_stats("2026-10-02", "2026-10-02", "Europe/Kyiv") if r["id"] == s1)
    # 2 жовтня: зайняте 10–12 і 13–24 = 13 год, вільне 9–10 і 12–13 = 2 год, невідомо 0–9 (з 8:00) = 1 год
    assert float(st["occupied_s"]) == 13 * 3600 and float(st["free_s"]) == 2 * 3600
    assert float(st["unknown_s"]) == 3600 and st["arrivals"] == 2
    assert float(st["stay_avg_s"]) == pytest.approx((2 + 12) / 2 * 3600)
    h = repo.spot_history(s1, "2026-10-03", "2026-10-03", "Europe/Kyiv")
    assert [x["state"] for x in h] == ["occupied", "unknown", "occupied"]
    assert h[0]["start"].startswith("2026-10-02T21:00") and h[-1]["open"]


def test_ground_truth_labels(repo):
    from occupancy.scheme import spots
    repo.sync_spots(spots())
    repo.init_spot_states()
    s1, s2 = (s["id"] for s in repo.list_spots()[:2])
    cam = repo.create_camera("A", "enc", True, 3, None)["id"]
    repo.save_zones(cam, 0, [{"spot_id": s1, "polygon": SQ, "weight": 1.0}])
    c = repo.gt_candidates()
    assert [x["id"] for x in c] == [s1] and c[0]["labels_24h"] == 0 and c[0]["state"] == "unknown"
    assert repo.spot_zones(s1)[0]["camera_name"] == "A"
    import time
    lid = repo.add_label(s1, time.time(), "free", "free", 0.1, [{"camera_id": cam, "p": 0.1}],
                         [{"camera_id": cam, "file": "cam_1.jpg"}], "op")
    assert repo.gt_candidates()[0]["labels_24h"] == 1 and repo.labels_today("Europe/Kyiv") == 1
    from datetime import datetime
    from zoneinfo import ZoneInfo
    today = datetime.now(ZoneInfo("Europe/Kyiv")).date().isoformat()
    rows = repo.labels(today, today, "Europe/Kyiv")
    assert rows[0]["id"] == lid and rows[0]["number"] == "1" and rows[0]["evidence"][0]["p"] == 0.1
    assert repo.labels("2020-01-01", "2020-01-02", "Europe/Kyiv") == []


def test_review_samples(repo):
    from occupancy.scheme import spots
    repo.sync_spots(spots())
    s1 = repo.list_spots()[0]["id"]
    a = repo.create_camera("A", "enc", True, 3, None)["id"]
    b = repo.create_camera("B", "enc", True, 3, None)["id"]
    repo.save_zones(a, 0, [{"spot_id": s1, "polygon": SQ, "weight": 1.0}])
    repo.save_zones(b, 0, [{"spot_id": s1, "polygon": SQ, "weight": 1.0}])
    za = repo.camera_zones(a)["zones"][0]["id"]
    repo.record_review(a, [([za], 0.1, 0.2, 0.3, 0.3, 0.9), ([], 0.5, 0.5, 0.6, 0.6, 0.8)], [(za, 0.9, 1.0, 0.1), (99999, 0.5, 1, 0)])
    d = repo.review_data(a, 7)
    assert [f["zone_ids"] for f in d["footprints"]] == [[za], []] and d["footprints"][0]["box"][2] == pytest.approx(0.3)
    assert d["samples"] == {za: [(pytest.approx(0.9), 1.0, pytest.approx(0.1))]}   # неіснуючу зону пропущено
    assert d["moments"] == 1 and d["since"] and d["other_spots"] == {s1}
    with repo.pool.connection() as c:
        c.execute("UPDATE footprint_sample SET ts = now() - interval '40 days'")
        c.execute("UPDATE zone_sample SET ts = now() - interval '40 days'")
    repo.prune_review(30)
    assert repo.review_data(a, 30)["footprints"] == [] and repo.review_data(a, 30)["samples"] == {}
