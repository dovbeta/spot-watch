"""Доступ до PostgreSQL: користувачі й сесії, камери, журнал статусів, паркомісця і розмітка, пульс воркера."""
from __future__ import annotations

import logging
import re
import time

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from occupancy.store.migrate import migrate

log = logging.getLogger(__name__)

# ISO UTC з мілісекундами — у такому вигляді час віддається в API
_ISO = "to_char({col} AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS.MS\"+00:00\"')"


def iso(col: str) -> str:
    return _ISO.format(col=col)


def natural_key(name: str) -> list:
    """Ключ «природного» сортування: числа в назві — як числа (P2 < P10, P6 < P6-2 < P7)."""
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", name.casefold())]


CAMERAS_CHANGED = "cameras_changed"  # канал NOTIFY: API змінив камери → воркер перечитує конфіг
ZONES_CHANGED = "zones_changed"      # канал NOTIFY: змінено розмітку камери (payload — id камери)
SPOTS_CHANGED = "spots_changed"      # канал NOTIFY: змінився підтверджений стан місць (payload — кількість)


class ZonesConflict(Exception):
    """Розмітку камери вже змінили після того, як її відкрили в редакторі."""

    def __init__(self, version: int):
        super().__init__(version)
        self.version = version


class Repo:
    def __init__(self, dsn: str, max_size: int = 8, connect_timeout_s: float = 60):
        if not dsn:
            raise ValueError("DATABASE_URL is not set")
        self.dsn = dsn
        # check: «мертві» з'єднання (рестарт PostgreSQL) відкидаються перед видачею з пулу
        self.pool = ConnectionPool(dsn, min_size=1, max_size=max_size, open=False,
                                   check=ConnectionPool.check_connection,
                                   kwargs={"row_factory": dict_row, "autocommit": True})
        deadline = time.time() + connect_timeout_s
        while True:  # БД у контейнері може стартувати пізніше
            try:
                self.pool.open(wait=True, timeout=5)
                break
            except Exception as e:
                if time.time() > deadline:
                    raise
                log.warning("database not ready (%s), retrying", e.__class__.__name__)
                time.sleep(2)
        with self.pool.connection() as c:
            applied = migrate(c)
        if applied:
            log.info("migrations applied: %s", applied)

    def close(self) -> None:
        self.pool.close()

    def _q(self, sql: str, args=()) -> list[dict]:
        with self.pool.connection() as c:
            return c.execute(sql, args).fetchall()

    def _one(self, sql: str, args=()) -> dict | None:
        rows = self._q(sql, args)
        return rows[0] if rows else None

    def ping(self) -> None:
        self._q("SELECT 1")

    # ---------- користувачі та сесії ----------
    _USER_COLS = ("id, username, display_name, role, disabled,"
                  f" {iso('created_at')} AS created_at, {iso('last_login_at')} AS last_login_at,"
                  f" {iso('password_changed_at')} AS password_changed_at")

    def create_user(self, username: str, password_hash: str, role: str,
                    display_name: str | None = None) -> dict:
        """psycopg.errors.UniqueViolation, якщо логін зайнятий."""
        return self._one(f"INSERT INTO users(username, password_hash, role, display_name)"
                         f" VALUES (%s, %s, %s, %s) RETURNING {self._USER_COLS}",
                         (username, password_hash, role, display_name))

    def get_user(self, user_id: int) -> dict | None:
        return self._one(f"SELECT {self._USER_COLS} FROM users WHERE id=%s", (user_id,))

    def get_user_auth(self, username: str) -> dict | None:
        """Користувач разом із хешем пароля — лише для перевірки входу."""
        return self._one(f"SELECT {self._USER_COLS}, password_hash FROM users WHERE username=%s", (username,))

    def list_users(self) -> list[dict]:
        return self._q(f"SELECT {self._USER_COLS}, (SELECT COUNT(*) FROM user_sessions s WHERE s.user_id=users.id"
                       " AND s.expires_at > now()) AS sessions FROM users ORDER BY username")

    def update_user(self, user_id: int, **fields) -> bool:
        """fields: display_name, role, disabled, password_hash (решта ігнорується)."""
        allowed = {k: v for k, v in fields.items() if k in ("display_name", "role", "disabled", "password_hash")}
        if not allowed:
            return self.get_user(user_id) is not None
        sets = [f"{k}=%s" for k in allowed]
        if "password_hash" in allowed:
            sets.append("password_changed_at=now()")
        with self.pool.connection() as c:
            return c.execute(f"UPDATE users SET {', '.join(sets)} WHERE id=%s",
                             list(allowed.values()) + [user_id]).rowcount > 0

    def delete_user(self, user_id: int) -> bool:
        with self.pool.connection() as c:
            return c.execute("DELETE FROM users WHERE id=%s", (user_id,)).rowcount > 0

    def create_session(self, token_hash: str, user_id: int, ttl_s: int,
                       ip: str | None = None, user_agent: str | None = None) -> None:
        with self.pool.connection() as c, c.transaction():
            c.execute("DELETE FROM user_sessions WHERE expires_at < now()")
            c.execute("INSERT INTO user_sessions(token_hash, user_id, expires_at, ip, user_agent)"
                      " VALUES (%s, %s, now() + %s * interval '1 second', %s, %s)",
                      (token_hash, user_id, ttl_s, ip, (user_agent or "")[:300]))
            c.execute("UPDATE users SET last_login_at=now() WHERE id=%s", (user_id,))

    def session_user(self, token_hash: str, ttl_s: int, touch_after_s: int = 600) -> dict | None:
        """Користувач активної сесії (None — немає, прострочена або користувача вимкнено).
        Ковзний термін: сесію, яку не продовжували touch_after_s, продовжуємо на ttl_s (renewed=True)."""
        u = self._one(
            "SELECT u.id, u.username, u.display_name, u.role,"
            " s.last_seen_at < now() - %s * interval '1 second' AS renewed"
            " FROM user_sessions s JOIN users u ON u.id = s.user_id"
            " WHERE s.token_hash=%s AND s.expires_at > now() AND NOT u.disabled", (touch_after_s, token_hash))
        if u and u["renewed"]:
            with self.pool.connection() as c:
                c.execute("UPDATE user_sessions SET last_seen_at=now(), expires_at=now() + %s * interval '1 second'"
                          " WHERE token_hash=%s", (ttl_s, token_hash))
        return u

    def delete_session(self, token_hash: str) -> None:
        with self.pool.connection() as c:
            c.execute("DELETE FROM user_sessions WHERE token_hash=%s", (token_hash,))

    def delete_user_sessions(self, user_id: int, keep_token_hash: str | None = None) -> int:
        with self.pool.connection() as c:
            return c.execute("DELETE FROM user_sessions WHERE user_id=%s AND token_hash IS DISTINCT FROM %s",
                             (user_id, keep_token_hash)).rowcount

    # ---------- камери ----------
    _CAM_COLS = ("id, name, rtsp_url_secret, enabled, poll_interval_s, note, status::text AS status, status_reason,"
                 f" {iso('status_since')} AS status_since, {iso('last_frame_at')} AS last_frame_at, last_error,"
                 f" frame_w, frame_h, {iso('reference_at')} AS reference_at, reference_reset, zones_version,"
                 " (SELECT count(*) FROM observation_zone z WHERE z.camera_id=camera.id) AS zones,"
                 f" {iso('created_at')} AS created_at, {iso('updated_at')} AS updated_at")

    def list_cameras(self) -> list[dict]:
        return sorted(self._q(f"SELECT {self._CAM_COLS} FROM camera"), key=lambda c: natural_key(c["name"]))

    def get_camera(self, camera_id: int) -> dict | None:
        return self._one(f"SELECT {self._CAM_COLS} FROM camera WHERE id=%s", (camera_id,))

    def create_camera(self, name: str, rtsp_url_secret: str, enabled: bool, poll_interval_s: float,
                      note: str | None) -> dict:
        """UniqueViolation, якщо назва зайнята."""
        status = "offline" if enabled else "disabled"
        with self.pool.connection() as c, c.transaction():
            cam = c.execute(
                "INSERT INTO camera(name, rtsp_url_secret, enabled, poll_interval_s, note, status, status_reason)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
                (name, rtsp_url_secret, enabled, poll_interval_s, note, status,
                 "waiting" if enabled else None)).fetchone()
            c.execute("INSERT INTO camera_status_event(camera_id, status, reason) VALUES (%s, %s, %s)",
                      (cam["id"], status, "created"))
            c.execute(f"NOTIFY {CAMERAS_CHANGED}")
        return self.get_camera(cam["id"])

    def update_camera(self, camera_id: int, **fields) -> dict | None:
        """fields: name, rtsp_url_secret, enabled, poll_interval_s, note. Вимкнення/увімкнення одразу
        змінює статус (disabled / offline «очікування»), щоб UI не показував застарілий стан."""
        allowed = {k: v for k, v in fields.items()
                   if k in ("name", "rtsp_url_secret", "enabled", "poll_interval_s", "note")}
        with self.pool.connection() as c, c.transaction():
            cur = c.execute("SELECT enabled FROM camera WHERE id=%s FOR UPDATE", (camera_id,)).fetchone()
            if not cur:
                return None
            sets = [f"{k}=%s" for k in allowed] + ["updated_at=now()"]
            args = list(allowed.values())
            new_status = None
            if "enabled" in allowed and allowed["enabled"] != cur["enabled"]:
                new_status = "offline" if allowed["enabled"] else "disabled"
            elif "rtsp_url_secret" in allowed and cur["enabled"]:
                new_status = "offline"  # нова адреса — старий статус уже нічого не означає
            if new_status:
                sets += ["status=%s", "status_reason=%s", "status_since=now()", "last_error=NULL"]
                args += [new_status, "waiting" if new_status == "offline" else None]
            c.execute(f"UPDATE camera SET {', '.join(sets)} WHERE id=%s", args + [camera_id])
            if new_status:
                c.execute("INSERT INTO camera_status_event(camera_id, status, reason) VALUES (%s, %s, %s)",
                          (camera_id, new_status, "config"))
            c.execute(f"NOTIFY {CAMERAS_CHANGED}")
        return self.get_camera(camera_id)

    def delete_camera(self, camera_id: int) -> bool:
        with self.pool.connection() as c, c.transaction():
            n = c.execute("DELETE FROM camera WHERE id=%s", (camera_id,)).rowcount
            c.execute(f"NOTIFY {CAMERAS_CHANGED}")
        return n > 0

    def request_reference(self, camera_id: int) -> bool:
        with self.pool.connection() as c, c.transaction():
            n = c.execute("UPDATE camera SET reference_reset=true WHERE id=%s", (camera_id,)).rowcount
            c.execute(f"NOTIFY {CAMERAS_CHANGED}")
        return n > 0

    # ---------- паркомісця і розмітка ----------
    def sync_spots(self, spots: list[dict]) -> None:
        """Привести parking_spot у відповідність до схеми двору (occupancy/scheme.py). Місця, яких
        на схемі вже немає, не видаляються: разом з ними зникла б і їхня розмітка на камерах."""
        with self.pool.connection() as c, c.transaction():
            for s in spots:
                c.execute("INSERT INTO parking_spot(code, number, kind, sort_order) VALUES (%s, %s, %s, %s)"
                          " ON CONFLICT (code) DO UPDATE SET number=EXCLUDED.number, kind=EXCLUDED.kind,"
                          " sort_order=EXCLUDED.sort_order, updated_at=now()"
                          " WHERE (parking_spot.number, parking_spot.kind, parking_spot.sort_order)"
                          "   IS DISTINCT FROM (EXCLUDED.number, EXCLUDED.kind, EXCLUDED.sort_order)",
                          (s["code"], s["number"], s["kind"], s["sort_order"]))

    def list_spots(self) -> list[dict]:
        """Місця разом із тим, на яких камерах вони розмічені: [{camera_id, camera_name}]."""
        return self._q(
            "SELECT s.id, s.code, s.number, s.kind, s.sort_order, s.enabled,"
            " COALESCE(jsonb_agg(jsonb_build_object('camera_id', c.id, 'camera_name', c.name) ORDER BY c.name)"
            "   FILTER (WHERE c.id IS NOT NULL), '[]') AS zones"
            " FROM parking_spot s LEFT JOIN observation_zone z ON z.spot_id = s.id"
            " LEFT JOIN camera c ON c.id = z.camera_id"
            " GROUP BY s.id ORDER BY s.sort_order")

    def camera_zones(self, camera_id: int) -> dict | None:
        """Розмітка камери з її версією; None — камери немає."""
        with self.pool.connection() as c:
            cam = c.execute("SELECT zones_version FROM camera WHERE id=%s", (camera_id,)).fetchone()
            if not cam:
                return None
            zones = c.execute(
                f"SELECT z.id, z.spot_id, s.code, s.number, z.polygon, z.weight, {iso('z.updated_at')} AS updated_at"
                " FROM observation_zone z JOIN parking_spot s ON s.id = z.spot_id"
                " WHERE z.camera_id=%s ORDER BY s.sort_order", (camera_id,)).fetchall()
        return {"version": cam["zones_version"], "zones": zones}

    def save_zones(self, camera_id: int, version: int, zones: list[dict]) -> int | None:
        """Замінити всю розмітку камери однією транзакцією: zones — [{spot_id, polygon, weight}].
        Зона місця, що вже було розмічене, оновлюється (зберігає id), решта — додаються/видаляються.
        Повертає нову версію; None — камери немає; ZonesConflict — версія застаріла;
        ValueError — невідоме місце."""
        with self.pool.connection() as c, c.transaction():
            cam = c.execute("SELECT zones_version FROM camera WHERE id=%s FOR UPDATE", (camera_id,)).fetchone()
            if not cam:
                return None
            if cam["zones_version"] != version:
                raise ZonesConflict(cam["zones_version"])
            ids = [z["spot_id"] for z in zones]
            known = {r["id"] for r in c.execute("SELECT id FROM parking_spot WHERE id = ANY(%s)", (ids,))}
            if len(known) != len(set(ids)):
                raise ValueError(f"невідомі місця: {sorted(set(ids) - known)}")
            c.execute("DELETE FROM observation_zone WHERE camera_id=%s AND NOT (spot_id = ANY(%s))", (camera_id, ids))
            for z in zones:
                c.execute("INSERT INTO observation_zone(camera_id, spot_id, polygon, weight) VALUES (%s, %s, %s, %s)"
                          " ON CONFLICT (camera_id, spot_id) DO UPDATE SET polygon=EXCLUDED.polygon,"
                          " weight=EXCLUDED.weight, updated_at=now()"
                          " WHERE (observation_zone.polygon, observation_zone.weight)"
                          "   IS DISTINCT FROM (EXCLUDED.polygon, EXCLUDED.weight)",
                          (camera_id, z["spot_id"], Jsonb(z["polygon"]), z["weight"]))
            c.execute("UPDATE camera SET zones_version = zones_version + 1 WHERE id=%s", (camera_id,))
            c.execute(f"NOTIFY {ZONES_CHANGED}, '{int(camera_id)}'")
        return version + 1

    def all_zones(self) -> list[dict]:
        """Розмітка всіх камер для воркера (лише увімкнені місця)."""
        return self._q("SELECT z.id AS zone_id, z.camera_id, z.spot_id, z.polygon, z.weight"
                       " FROM observation_zone z JOIN parking_spot s ON s.id = z.spot_id WHERE s.enabled"
                       " ORDER BY z.camera_id, s.sort_order")

    # ---------- стан місць (пише воркер) ----------
    def init_spot_states(self) -> dict[int, dict]:
        """Для кожного місця — рядок поточного стану і відкритий інтервал історії (новим — unknown).
        Повертає {spot_id: {state, since}} (since — unix-час), щоб воркер після рестарту продовжив з того ж стану."""
        with self.pool.connection() as c, c.transaction():
            c.execute("INSERT INTO spot_state_current(spot_id) SELECT id FROM parking_spot ON CONFLICT DO NOTHING")
            c.execute("INSERT INTO spot_state_interval(spot_id, state, started_at)"
                      " SELECT cur.spot_id, cur.state, cur.since FROM spot_state_current cur"
                      " WHERE NOT EXISTS (SELECT 1 FROM spot_state_interval i"
                      "                   WHERE i.spot_id = cur.spot_id AND i.ended_at IS NULL)")
            rows = c.execute("SELECT spot_id, state::text AS state, extract(epoch FROM since) AS since"
                             " FROM spot_state_current").fetchall()
        return {r["spot_id"]: {"state": r["state"], "since": float(r["since"])} for r in rows}

    def save_spot_states(self, rows: list[dict], transitions: list[tuple[int, str, float]]) -> None:
        """Один цикл злиття: rows — поточний стан усіх місць ({spot_id, state, since, p, confidence, coverage,
        conflict, evidence}, час — unix), transitions — підтверджені зміни (spot_id, state, at): закриваємо
        відкритий інтервал і відкриваємо новий у тій самій транзакції, що й поточний стан."""
        with self.pool.connection() as c, c.transaction():
            with c.cursor() as cur:
                cur.executemany(
                    "UPDATE spot_state_current SET state=%s, since=to_timestamp(%s), p_occupied=%s, confidence=%s,"
                    " coverage=%s, conflict=%s, evidence=%s, updated_at=now() WHERE spot_id=%s",
                    [(r["state"], r["since"], r["p"], r["confidence"], r["coverage"], r["conflict"],
                      Jsonb(r["evidence"]), r["spot_id"]) for r in rows])
            for spot_id, state, at in transitions:
                c.execute("UPDATE spot_state_interval SET ended_at = greatest(started_at, to_timestamp(%s))"
                          " WHERE spot_id=%s AND ended_at IS NULL", (at, spot_id))
                c.execute("INSERT INTO spot_state_interval(spot_id, state, started_at) VALUES (%s, %s, to_timestamp(%s))",
                          (spot_id, state, at))
            if transitions:
                c.execute(f"NOTIFY {SPOTS_CHANGED}, '{len(transitions)}'")

    def occupancy_current(self) -> list[dict]:
        """Усі місця з поточним станом (для схеми двору); evidence — з назвами камер."""
        return self._q(
            "SELECT s.id, s.code, s.number, s.kind, s.enabled,"
            " COALESCE(cur.state::text, 'unknown') AS state, " + iso("cur.since") + " AS since,"
            " cur.p_occupied, cur.confidence, cur.coverage, cur.conflict, " + iso("cur.updated_at") + " AS updated_at,"
            " extract(epoch FROM now() - cur.updated_at) AS age_s,"
            " (SELECT COALESCE(jsonb_agg(e || jsonb_build_object('camera_name', c.name)), '[]')"
            "    FROM jsonb_array_elements(COALESCE(cur.evidence, '[]')) e"
            "    LEFT JOIN camera c ON c.id = (e->>'camera_id')::int) AS evidence"
            " FROM parking_spot s LEFT JOIN spot_state_current cur ON cur.spot_id = s.id ORDER BY s.sort_order")

    # ---------- статистика ----------
    def record_sample(self) -> None:
        """Знімок двору за поточну хвилину (повторний виклик у ту саму хвилину нічого не змінює)."""
        with self.pool.connection() as c:
            c.execute(
                "INSERT INTO occupancy_sample(ts, total, free, occupied, unknown)"
                " SELECT date_trunc('minute', now()), count(*),"
                "   count(*) FILTER (WHERE cur.state = 'free'), count(*) FILTER (WHERE cur.state = 'occupied'),"
                "   count(*) FILTER (WHERE cur.state IS NULL OR cur.state = 'unknown')"
                " FROM parking_spot s LEFT JOIN spot_state_current cur ON cur.spot_id = s.id WHERE s.enabled"
                " ON CONFLICT (ts) DO NOTHING")

    # Період статистики — календарні дні [d_from, d_to] у часовому поясі двору.
    _PERIOD = ("(%(d_from)s::date)::timestamp AT TIME ZONE %(tz)s",
               "(%(d_to)s::date + 1)::timestamp AT TIME ZONE %(tz)s")
    _OCC = "occupied::float8 / nullif(occupied + free, 0)"        # заповненість: unknown — поза знаменником
    _COV = "(occupied + free)::float8 / nullif(total, 0)"          # покриття: частка місць з надійним станом

    def stats(self, d_from: str, d_to: str, tz: str) -> dict:
        """Заповненість за період: підсумок, профіль по годинах (будні/вихідні), по днях, теплокарта."""
        a, b = self._PERIOD
        args = {"d_from": d_from, "d_to": d_to, "tz": tz}
        win = f"ts >= {a} AND ts < {b}"
        local = "(ts AT TIME ZONE %(tz)s)"
        with self.pool.connection() as c:
            summary = c.execute(
                f"SELECT count(*) AS samples, avg({self._OCC}) AS occupancy, avg({self._COV}) AS coverage,"
                f" avg(free) AS free_avg, min(free) AS free_min, max(total) AS total,"
                # хвилини періоду, відколи взагалі збирається статистика (до того даних і не могло бути)
                f" extract(epoch FROM least(now(), {b}) - greatest({a}, (SELECT min(ts) FROM occupancy_sample))) / 60"
                f"   AS minutes,"
                f" (SELECT {iso('min(ts)')} FROM occupancy_sample) AS collecting_since"
                f" FROM occupancy_sample WHERE {win}", args).fetchone()
            peak = c.execute(
                f"SELECT {iso('ts')} AS ts, {self._OCC} AS occupancy, occupied, free FROM occupancy_sample"
                f" WHERE {win} AND occupied + free > 0 ORDER BY {self._OCC} DESC, ts DESC LIMIT 1", args).fetchone()
            hourly = c.execute(
                f"SELECT extract(hour FROM {local})::int AS hour,"
                f" avg({self._OCC}) FILTER (WHERE extract(isodow FROM {local}) < 6) AS weekday,"
                f" avg({self._OCC}) FILTER (WHERE extract(isodow FROM {local}) >= 6) AS weekend,"
                f" avg({self._OCC}) AS occupancy, avg(free) AS free_avg, avg({self._COV}) AS coverage,"
                f" count(*) AS samples"
                f" FROM occupancy_sample WHERE {win} GROUP BY 1 ORDER BY 1", args).fetchall()
            daily = c.execute(
                f"SELECT to_char({local}, 'YYYY-MM-DD') AS day, avg({self._OCC}) AS occupancy,"
                f" max({self._OCC}) AS peak, min(free) AS free_min, avg({self._COV}) AS coverage, count(*) AS samples"
                f" FROM occupancy_sample WHERE {win} GROUP BY 1 ORDER BY 1", args).fetchall()
            heatmap = c.execute(
                f"SELECT extract(isodow FROM {local})::int AS dow, extract(hour FROM {local})::int AS hour,"
                f" avg({self._OCC}) AS occupancy, avg(free) AS free_avg, count(*) AS samples"
                f" FROM occupancy_sample WHERE {win} GROUP BY 1, 2 ORDER BY 1, 2", args).fetchall()
        return {"summary": summary, "peak": peak, "hourly": hourly, "daily": daily, "heatmap": heatmap}

    def stats_hourly_rows(self, d_from: str, d_to: str, tz: str) -> list[dict]:
        """Погодинні середні за період (для експорту CSV)."""
        a, b = self._PERIOD
        return self._q(
            f"SELECT to_char(date_trunc('hour', ts AT TIME ZONE %(tz)s), 'YYYY-MM-DD HH24:00') AS hour,"
            f" avg({self._OCC}) AS occupancy, avg(free) AS free, avg(occupied) AS occupied, avg(unknown) AS unknown,"
            f" avg({self._COV}) AS coverage, count(*) AS samples"
            f" FROM occupancy_sample WHERE ts >= {a} AND ts < {b} GROUP BY 1 ORDER BY 1",
            {"d_from": d_from, "d_to": d_to, "tz": tz})

    def spot_stats(self, d_from: str, d_to: str, tz: str) -> list[dict]:
        """По кожному місцю за період: скільки часу зайняте / вільне / невідомо, заїзди (вільне → зайняте)
        і середня тривалість стоянки (завершені стоянки, що почались у періоді)."""
        a, b = self._PERIOD
        return self._q(
            f"WITH p AS (SELECT {a} AS a, least(now(), {b}) AS b),"
            " iv AS (SELECT i.*, lag(i.state) OVER (PARTITION BY i.spot_id ORDER BY i.started_at) AS prev,"
            "        greatest(0, extract(epoch FROM least(coalesce(i.ended_at, now()), p.b) - greatest(i.started_at, p.a)))"
            "          AS secs"
            "        FROM spot_state_interval i, p)"
            " SELECT s.id, s.code, s.number, s.kind,"
            "  coalesce(sum(iv.secs) FILTER (WHERE iv.state = 'occupied'), 0) AS occupied_s,"
            "  coalesce(sum(iv.secs) FILTER (WHERE iv.state = 'free'), 0) AS free_s,"
            "  coalesce(sum(iv.secs) FILTER (WHERE iv.state = 'unknown'), 0) AS unknown_s,"
            "  count(*) FILTER (WHERE iv.state = 'occupied' AND iv.prev = 'free'"
            "                   AND iv.started_at >= p.a AND iv.started_at < p.b) AS arrivals,"
            "  avg(extract(epoch FROM iv.ended_at - iv.started_at)) FILTER (WHERE iv.state = 'occupied'"
            "      AND iv.prev = 'free' AND iv.ended_at IS NOT NULL AND iv.started_at >= p.a AND iv.started_at < p.b)"
            "    AS stay_avg_s"
            " FROM parking_spot s CROSS JOIN p LEFT JOIN iv ON iv.spot_id = s.id"
            " GROUP BY s.id, p.a, p.b ORDER BY s.sort_order",
            {"d_from": d_from, "d_to": d_to, "tz": tz})

    def spot_history(self, spot_id: int, d_from: str, d_to: str, tz: str) -> list[dict]:
        """Інтервали стану місця, обрізані межами періоду."""
        a, b = self._PERIOD
        return self._q(
            f"WITH p AS (SELECT {a} AS a, least(now(), {b}) AS b)"
            f" SELECT state::text AS state, {iso('greatest(i.started_at, p.a)')} AS start,"
            f" {iso('least(coalesce(i.ended_at, now()), p.b)')} AS \"end\", i.ended_at IS NULL AS open"
            " FROM spot_state_interval i, p"
            " WHERE i.spot_id = %(spot)s AND i.started_at < p.b AND coalesce(i.ended_at, now()) > p.a"
            " ORDER BY i.started_at", {"d_from": d_from, "d_to": d_to, "tz": tz, "spot": spot_id})

    # ---------- перевірка точності ----------
    def gt_candidates(self) -> list[dict]:
        """Розмічені місця з поточним станом і кількістю міток за добу (для вибору наступного місця)."""
        return self._q(
            "SELECT s.id, s.code, s.number, s.kind, COALESCE(cur.state::text, 'unknown') AS state,"
            " cur.p_occupied, cur.confidence, COALESCE(cur.evidence, '[]') AS evidence,"
            " (SELECT count(*) FROM ground_truth_label g WHERE g.spot_id = s.id"
            "   AND g.created_at > now() - interval '24 hours') AS labels_24h"
            " FROM parking_spot s LEFT JOIN spot_state_current cur ON cur.spot_id = s.id"
            " WHERE s.enabled AND EXISTS (SELECT 1 FROM observation_zone z WHERE z.spot_id = s.id)"
            " ORDER BY s.sort_order")

    def spot_zones(self, spot_id: int) -> list[dict]:
        return self._q("SELECT z.id AS zone_id, z.camera_id, c.name AS camera_name, z.polygon, z.weight"
                       " FROM observation_zone z JOIN camera c ON c.id = z.camera_id"
                       " WHERE z.spot_id = %s ORDER BY c.name", (spot_id,))

    def add_label(self, spot_id: int, ts: float, state: str, predicted: str, p_occupied: float | None,
                  evidence: list, frames: list, labeled_by: str) -> int:
        return self._one(
            "INSERT INTO ground_truth_label(spot_id, ts, state, predicted, p_occupied, evidence, frames, labeled_by)"
            " VALUES (%s, to_timestamp(%s), %s, %s, %s, %s, %s, %s) RETURNING id",
            (spot_id, ts, state, predicted, p_occupied, Jsonb(evidence), Jsonb(frames), labeled_by))["id"]

    def labels(self, d_from: str, d_to: str, tz: str) -> list[dict]:
        """Мітки за період (календарні дні в tz) з номером місця і місцевою годиною."""
        a, b = self._PERIOD
        return self._q(
            f"SELECT g.id, g.spot_id, s.number, s.code, g.state, g.predicted::text AS predicted, g.p_occupied,"
            f" g.evidence, g.frames, g.labeled_by, {iso('g.ts')} AS ts,"
            f" extract(hour FROM g.ts AT TIME ZONE %(tz)s)::int AS hour"
            f" FROM ground_truth_label g JOIN parking_spot s ON s.id = g.spot_id"
            f" WHERE g.ts >= {a} AND g.ts < {b} ORDER BY g.ts DESC LIMIT 20000",
            {"d_from": d_from, "d_to": d_to, "tz": tz})

    def labels_today(self, tz: str) -> int:
        return self._one("SELECT count(*) AS n FROM ground_truth_label"
                         " WHERE (ts AT TIME ZONE %s)::date = (now() AT TIME ZONE %s)::date", (tz, tz))["n"]

    # ---------- перевірка розмітки ----------
    def record_review(self, camera_id: int, footprints: list[tuple], zones: list[tuple]) -> None:
        """footprints: [(zone_ids, x0, y0, x1, y1, score)] нормалізовані; zones: [(zone_id, p_hat, quality, occluded)]."""
        with self.pool.connection() as c, c.transaction():
            with c.cursor() as cur:
                if footprints:
                    cur.executemany("INSERT INTO footprint_sample(ts, camera_id, zone_ids, x0, y0, x1, y1, score)"
                                    " VALUES (now(), %s, %s, %s, %s, %s, %s, %s)",
                                    [(camera_id, list(f[0]), *f[1:]) for f in footprints])
                if zones:
                    # зону могли видалити з розмітки, поки воркер рахував, — такі пропускаємо
                    cur.executemany("INSERT INTO zone_sample(ts, zone_id, p_hat, quality, occluded)"
                                    " SELECT now(), %s, %s, %s, %s WHERE EXISTS"
                                    " (SELECT 1 FROM observation_zone WHERE id = %s)",
                                    [(z[0], z[1], z[2], z[3], z[0]) for z in zones])

    def prune_review(self, keep_days: int) -> None:
        with self.pool.connection() as c:
            c.execute("DELETE FROM footprint_sample WHERE ts < now() - %s * interval '1 day'", (keep_days,))
            c.execute("DELETE FROM zone_sample WHERE ts < now() - %s * interval '1 day'", (keep_days,))

    def review_data(self, camera_id: int, days: float) -> dict:
        """Вибірка камери за останні days діб для «Перевірки розмітки»."""
        with self.pool.connection() as c:
            fps = c.execute("SELECT zone_ids, x0, y0, x1, y1 FROM footprint_sample"
                            " WHERE camera_id=%s AND ts > now() - %s * interval '1 day'", (camera_id, days)).fetchall()
            zs = c.execute("SELECT s.zone_id, s.p_hat, s.quality, s.occluded FROM zone_sample s"
                           " JOIN observation_zone z ON z.id = s.zone_id"
                           " WHERE z.camera_id=%s AND s.ts > now() - %s * interval '1 day'", (camera_id, days)).fetchall()
            span = c.execute(f"SELECT {iso('min(s.ts)')} AS since, count(DISTINCT s.ts) AS moments"
                             " FROM zone_sample s JOIN observation_zone z ON z.id = s.zone_id"
                             " WHERE z.camera_id=%s AND s.ts > now() - %s * interval '1 day'",
                             (camera_id, days)).fetchone()
            other = {r["spot_id"] for r in c.execute(
                "SELECT DISTINCT spot_id FROM observation_zone WHERE camera_id <> %s", (camera_id,)).fetchall()}
        samples: dict[int, list[tuple]] = {}
        for r in zs:
            samples.setdefault(r["zone_id"], []).append((r["p_hat"], r["quality"], r["occluded"]))
        return {"footprints": [{"zone_ids": r["zone_ids"], "box": (r["x0"], r["y0"], r["x1"], r["y1"])} for r in fps],
                "samples": samples, "since": span["since"], "moments": span["moments"], "other_spots": other}

    # ---------- стан камер (пише воркер) ----------
    def record_frame(self, camera_id: int, w: int, h: int) -> None:
        with self.pool.connection() as c:
            c.execute("UPDATE camera SET last_frame_at=now(), frame_w=%s, frame_h=%s WHERE id=%s",
                      (w, h, camera_id))

    def set_status(self, camera_id: int, status: str, reason: str | None, error: str | None) -> None:
        """Записати вердикт health-check. Подія в журнал — лише при зміні статусу чи причини."""
        with self.pool.connection() as c, c.transaction():
            cur = c.execute("SELECT status::text AS status, status_reason, enabled FROM camera"
                            " WHERE id=%s FOR UPDATE", (camera_id,)).fetchone()
            if not cur or not cur["enabled"]:
                return  # камеру видалили/вимкнули, поки воркер брав кадр
            changed = (cur["status"], cur["status_reason"]) != (status, reason)
            c.execute("UPDATE camera SET status=%s, status_reason=%s, last_error=%s,"
                      " status_since=CASE WHEN %s THEN now() ELSE status_since END WHERE id=%s",
                      (status, reason, error, changed, camera_id))
            if changed:
                c.execute("INSERT INTO camera_status_event(camera_id, status, reason) VALUES (%s, %s, %s)",
                          (camera_id, status, reason))

    def reference_done(self, camera_id: int) -> None:
        with self.pool.connection() as c:
            c.execute("UPDATE camera SET reference_at=now(), reference_reset=false WHERE id=%s", (camera_id,))

    def status_events(self, camera_id: int, hours: float) -> dict:
        """Події за останні hours годин + статус на початок вікна (для смуги доступності)."""
        with self.pool.connection() as c:
            before = c.execute(
                "SELECT status::text AS status, reason FROM camera_status_event"
                " WHERE camera_id=%s AND at < now() - %s * interval '1 hour' ORDER BY at DESC LIMIT 1",
                (camera_id, hours)).fetchone()
            events = c.execute(
                f"SELECT status::text AS status, reason, {iso('at')} AS at FROM camera_status_event"
                " WHERE camera_id=%s AND at >= now() - %s * interval '1 hour' ORDER BY at",
                (camera_id, hours)).fetchall()
            now = c.execute(f"SELECT {iso('now()')} AS now").fetchone()["now"]
        return {"initial": before, "events": events, "now": now}

    # ---------- воркер ----------
    def worker_heartbeat(self, name: str, pid: int, version: str, info: dict) -> None:
        with self.pool.connection() as c:
            c.execute("INSERT INTO worker_status(name, pid, version, info) VALUES (%s, %s, %s, %s)"
                      " ON CONFLICT (name) DO UPDATE SET pid=EXCLUDED.pid, version=EXCLUDED.version,"
                      " info=EXCLUDED.info, last_seen_at=now(),"
                      " started_at=CASE WHEN worker_status.pid IS DISTINCT FROM EXCLUDED.pid"
                      "   THEN now() ELSE worker_status.started_at END",
                      (name, pid, version, Jsonb(info)))

    def workers(self) -> list[dict]:
        return self._q(f"SELECT name, pid, version, info, {iso('started_at')} AS started_at,"
                       f" {iso('last_seen_at')} AS last_seen_at,"
                       " extract(epoch FROM now() - last_seen_at) AS age_s FROM worker_status ORDER BY name")
