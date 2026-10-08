"""Пряма перевірка RTSP-адреси (без go2rtc): кадр для форми камери і діагностика для воркера.

Напряму, а не через go2rtc: адміну потрібна зрозуміла причина відмови (пароль, шлях, мережа),
а go2rtc на frame.jpeg у разі збою віддає лише порожню відповідь. Пароль з повідомлень ffmpeg вирізається.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass

import cv2
import numpy as np

from occupancy.camera.rtsp import scrub, validate_rtsp_url

# що шукати в stderr ffmpeg → (код причини, пояснення для адміна)
_HINTS = [
    ("auth", ("401", "unauthorized"), "Невірний логін або пароль камери (або в користувача немає права на перегляд каналу)"),
    ("reset", ("connection reset by peer",),
     "Камера/DVR одразу розриває з'єднання: імовірно, тимчасове блокування після невдалих входів "
     "(Hikvision — до 30 хв) або вичерпано ліміт одночасних підключень"),
    ("path", ("404", "not found"), "Невірний шлях потоку (частина адреси після хоста)"),
    ("refused", ("connection refused",), "Камера відмовила у з'єднанні: перевірте порт RTSP (зазвичай 554)"),
    ("timeout", ("timed out", "timeout", "operation not permitted"), "Камера не відповідає: перевірте IP-адресу і мережу"),
    ("unreachable", ("no route to host", "network is unreachable", "host is unreachable"),
     "Немає маршруту до камери (інша мережа?)"),
    ("dns", ("name or service not known", "failed to resolve", "temporary failure in name resolution"),
     "Невідоме ім'я хоста"),
]

SLOW_KEYFRAMES = ("Камера не віддала кадр за відведений час. Якщо адреса правильна — ймовірно, рідкі ключові кадри: "
                  "встановіть у камері/DVR інтервал I-кадрів 25–50 і вимкніть H.264+/H.265+ (Smart Codec)")


def classify(stderr: str) -> tuple[str, str] | None:
    low = stderr.lower()
    for kind, keys, text in _HINTS:
        if any(k in low for k in keys):
            return kind, text
    return None


def explain(stderr: str) -> str | None:
    c = classify(stderr)
    return c[1] if c else None


def _ffmpeg(name: str) -> str:
    exe = shutil.which(name)
    if not exe:
        raise ValueError(f"На сервері немає {name} — перевірка недоступна")
    return exe


def grab_frame(url: str, timeout_s: float = 25) -> tuple[bytes, int, int]:
    """(jpeg, ширина, висота) або ValueError з поясненням для людини.
    25 с — з запасом на камери/DVR, що шлють ключовий кадр раз на кілька секунд."""
    url = validate_rtsp_url(url)
    cmd = [_ffmpeg("ffmpeg"), "-nostdin", "-hide_banner", "-loglevel", "warning", "-rtsp_transport", "tcp",
           "-timeout", "10000000", "-i", url,
           "-frames:v", "1", "-f", "image2", "-update", "1", "-c:v", "mjpeg", "-q:v", "4", "pipe:1"]
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout_s)  # без shell: адреса — один аргумент
    except subprocess.TimeoutExpired:
        raise ValueError(SLOW_KEYFRAMES)
    err = scrub(p.stderr.decode("utf-8", "replace").strip(), url)
    if p.returncode != 0 or not p.stdout:
        hint = explain(err)
        tail = err.splitlines()[-1][:200] if err else f"код {p.returncode}"
        raise ValueError(f"{hint} ({tail})" if hint else f"Не вдалося отримати кадр: {tail}")
    img = cv2.imdecode(np.frombuffer(p.stdout, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise ValueError("Камера віддала пошкоджений кадр")
    return p.stdout, img.shape[1], img.shape[0]


@dataclass
class Diagnosis:
    kind: str     # ok / auth / path / refused / timeout / unreachable / dns / other
    text: str     # пояснення для адміна (без пароля)


def diagnose(url: str, timeout_s: float = 12) -> Diagnosis:
    """Чому камера не віддає відео: лише RTSP-рукостискання і опис потоку (ffprobe), без декодування кадру.

    Це ще одна спроба входу на камеру, тож воркер викликає її рідко (див. diagnose_interval_s):
    DVR Hikvision блокує користувача після кількох невдалих спроб.
    """
    try:
        url = validate_rtsp_url(url)
        cmd = [_ffmpeg("ffprobe"), "-v", "warning", "-rtsp_transport", "tcp", "-timeout", str(int(timeout_s * 0.8e6)),
               "-select_streams", "v:0", "-show_entries", "stream=codec_name,width,height", "-of", "json", url]
    except ValueError as e:
        return Diagnosis("other", str(e))
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout_s)
    except subprocess.TimeoutExpired:
        return Diagnosis("timeout", "Камера не відповідає: перевірте IP-адресу і мережу")
    err = scrub(p.stderr.decode("utf-8", "replace").strip(), url)
    if p.returncode == 0:
        try:
            s = (json.loads(p.stdout or b"{}").get("streams") or [{}])[0]
        except ValueError:
            s = {}
        desc = f"{s.get('codec_name', '?')} {s.get('width', '?')}×{s.get('height', '?')}"
        return Diagnosis("ok", f"Камера відповідає напряму ({desc}), але go2rtc не отримує з неї кадр. "
                               "Ймовірно, рідкі ключові кадри або H.264+/H.265+: інтервал I-кадрів 25–50, Smart Codec вимкнути")
    c = classify(err)
    if c:
        return Diagnosis(*c)
    tail = err.splitlines()[-1][:200] if err else f"код {p.returncode}"
    return Diagnosis("other", f"Камера не віддає відео: {tail}")
