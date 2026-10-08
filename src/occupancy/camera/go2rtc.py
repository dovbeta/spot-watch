"""Клієнт go2rtc: кадри камер і синхронізація списку потоків з БД.

Джерело правди — таблиця camera. Потоки, якими керує система, називаються cam_<id>; чужі потоки
(напр., тестові з go2rtc.yaml) не чіпаємо. go2rtc тримає потоки в пам'яті, тож після його рестарту
воркер відновлює їх при наступній звірці.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request

PREFIX = "cam_"


def stream_name(camera_id: int) -> str:
    return f"{PREFIX}{camera_id}"


class Go2rtcError(RuntimeError):
    pass


class Go2rtc:
    def __init__(self, base_url: str):
        self.base = base_url.rstrip("/")

    def _req(self, method: str, path: str, params: dict, timeout: float) -> bytes:
        url = f"{self.base}{path}?{urllib.parse.urlencode(params)}"
        try:
            with urllib.request.urlopen(urllib.request.Request(url, method=method), timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            body = e.read()[:300].decode("utf-8", "replace").strip()
            raise Go2rtcError(f"go2rtc HTTP {e.code}: {body or e.reason}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            reason = getattr(e, "reason", e)
            raise Go2rtcError(f"go2rtc недоступний або камера не відповідає: {reason}") from None

    def frame_jpeg(self, name: str, timeout: float = 6) -> bytes:
        data = self._req("GET", "/api/frame.jpeg", {"src": name}, timeout)
        if not data:  # go2rtc відповідає 200 без тіла, якщо не зміг підключитися до камери
            raise Go2rtcError("камера не віддає відео (go2rtc не зміг підключитися до джерела)")
        if not data.startswith(b"\xff\xd8"):
            raise Go2rtcError("go2rtc повернув не JPEG")
        return data

    def streams(self, timeout: float = 3) -> dict[str, str | None]:
        """{ім'я: url першого джерела} для всіх потоків go2rtc."""
        data = json.loads(self._req("GET", "/api/streams", {}, timeout) or b"{}") or {}
        out = {}
        for name, info in data.items():
            prods = (info or {}).get("producers") or []
            out[name] = prods[0].get("url") if prods and isinstance(prods[0], dict) else None
        return out

    def put_stream(self, name: str, src: str, timeout: float = 5) -> None:
        try:
            self._req("PUT", "/api/streams", {"name": name, "src": src}, timeout)
        except Go2rtcError as e:
            # go2rtc створює потік у пам'яті, а потім пробує дописати його в go2rtc.yaml. Конфіг змонтовано
            # лише для читання навмисно: інакше адреси з паролями камер лежали б на диску відкритим текстом.
            if "read-only file system" not in str(e):
                raise

    def delete_stream(self, name: str, timeout: float = 5) -> None:
        self._req("DELETE", "/api/streams", {"src": name}, timeout)


def plan_sync(desired: dict[str, str], actual: dict[str, str | None]) -> tuple[list[str], list[str]]:
    """Що змінити в go2rtc: (створити/перестворити, видалити). Лише потоки з префіксом cam_."""
    put = [n for n, url in desired.items() if actual.get(n, object()) != url]
    delete = [n for n in actual if n.startswith(PREFIX) and n not in desired]
    return sorted(put), sorted(delete)


def sync(client: Go2rtc, desired: dict[str, str]) -> tuple[list[str], list[str]]:
    actual = client.streams()
    put, delete = plan_sync(desired, actual)
    for n in delete:
        client.delete_stream(n)
    for n in put:
        if n in actual:  # зміна адреси: PUT не замінює джерело існуючого потоку
            client.delete_stream(n)
        client.put_stream(n, desired[n])
    return put, delete
