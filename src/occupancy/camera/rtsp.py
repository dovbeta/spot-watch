"""RTSP-адреси камер: перевірка і маскування пароля.

Перевірка суворіша, ніж «будь-який URL»: адреса потрапляє в go2rtc, а той підтримує джерела
`exec:`/`ffmpeg:` (запуск команд на сервері). Тому дозволено лише rtsp/rtsps без пробілів і «#»
(у go2rtc після «#» йдуть параметри джерела).
"""
from __future__ import annotations

import re
from urllib.parse import urlsplit, urlunsplit

ALLOWED_SCHEMES = ("rtsp", "rtsps")
_BAD_CHARS = re.compile(r"[\s#\x00-\x1f\x7f]")


def validate_rtsp_url(url: str) -> str:
    url = (url or "").strip()
    if not url:
        raise ValueError("Вкажіть RTSP-адресу камери")
    if len(url) > 1000:
        raise ValueError("Адреса задовга")
    if _BAD_CHARS.search(url):
        raise ValueError("Адреса містить пробіли, «#» або керівні символи (у паролі «#» пишіть як %23)")
    try:
        parts = urlsplit(url)
        port = parts.port  # ValueError, якщо порт не число
    except ValueError:
        raise ValueError("Некоректна адреса")
    if parts.scheme.lower() not in ALLOWED_SCHEMES:
        raise ValueError("Підтримуються лише адреси rtsp:// або rtsps://")
    if not parts.hostname:
        raise ValueError("В адресі немає хоста камери")
    if port is not None and not 0 < port < 65536:
        raise ValueError("Некоректний порт")
    return url


def mask_url(url: str) -> str:
    """rtsp://admin:secret@10.0.0.5/stream → rtsp://admin:***@10.0.0.5/stream (для UI і логів)."""
    try:
        p = urlsplit(url)
    except ValueError:
        return "***"
    if p.password is None:
        return url
    netloc = f"{p.username}:***@{p.hostname}" + (f":{p.port}" if p.port else "")
    return urlunsplit((p.scheme, netloc, p.path, p.query, p.fragment))


def scrub(text: str, url: str) -> str:
    """Прибрати з повідомлення (stderr ffmpeg, помилка go2rtc) адресу і пароль камери."""
    if not text:
        return text
    text = text.replace(url, mask_url(url))
    try:
        pw = urlsplit(url).password
    except ValueError:
        pw = None
    return text.replace(pw, "***") if pw else text
