import cv2
import numpy as np
import pytest
import yaml
from pathlib import Path

from occupancy.camera.health import CameraHealth, estimate_shift

CFG = yaml.safe_load((Path(__file__).parents[2] / "configs" / "default.yaml").read_text(encoding="utf-8"))["camera"]


def scene(seed=1, w=1280, h=720):
    """Синтетичний «двір»: багато контрастних прямокутників (будинки, авто) + текстура."""
    rng = np.random.default_rng(seed)
    img = np.full((h, w, 3), 90, np.uint8)
    for _ in range(160):
        x, y = int(rng.integers(0, w - 60)), int(rng.integers(0, h - 60))
        cv2.rectangle(img, (x, y), (x + int(rng.integers(15, 90)), y + int(rng.integers(15, 90))),
                      tuple(int(c) for c in rng.integers(0, 255, 3)), -1)
    return img


def noisy(img, seed):
    n = np.random.default_rng(seed).normal(0, 4, img.shape)
    return np.clip(img + n, 0, 255).astype(np.uint8)


def test_online_then_offline_after_timeout():
    h = CameraHealth(CFG)
    img = scene()
    assert h.on_frame(0, noisy(img, 0)).status == "online"
    assert h.on_failure(3, "timeout").status == "online"          # один збій — ще не offline
    v = h.on_failure(CFG["offline_after_s"] + 1, "go2rtc HTTP 500")
    assert v.status == "offline" and "500" in v.detail
    assert h.on_frame(CFG["offline_after_s"] + 4, noisy(img, 1)).status == "online"


def test_offline_immediately_when_never_connected():
    h = CameraHealth(CFG)
    assert h.on_failure(0, "401").status == "offline"


def test_frozen_stream_detected_but_noisy_static_scene_is_not():
    img = scene()
    live = CameraHealth(CFG)
    for i in range(CFG["frozen_frames"] + 5):  # нерухома сцена, але шум сенсора — це жива камера
        v = live.on_frame(i * 3, noisy(img, i))
    assert v.status == "online"
    frozen = CameraHealth(CFG)
    for i in range(CFG["frozen_frames"]):
        v = frozen.on_frame(i * 3, img)
    assert (v.status, v.reason) == ("degraded", "frozen")
    assert frozen.on_frame(100, noisy(img, 5)).status == "online"  # потік ожив


def test_black_and_overexposed_frames():
    h = CameraHealth(CFG)
    assert h.on_frame(0, np.full((720, 1280, 3), 3, np.uint8)).reason == "dark"
    h = CameraHealth(CFG)
    assert h.on_frame(0, np.full((720, 1280, 3), 252, np.uint8)).reason == "overexposed"
    # нічна сцена з ІЧ: темна, але контрастна — це нормальний кадр
    night = (scene() * 0.25).astype(np.uint8)
    assert CameraHealth(CFG).on_frame(0, night).status == "online"


def shifted(img, dx, dy, angle=0.0):
    h, w = img.shape[:2]
    m = cv2.getRotationMatrix2D((w / 2, h / 2), angle, 1.0)
    m[:, 2] += (dx, dy)
    return cv2.warpAffine(img, m, (w, h), borderMode=cv2.BORDER_REPLICATE)


def test_estimate_shift():
    ref = scene()
    same = estimate_shift(ref, noisy(ref, 3))
    assert same.ok and same.magnitude < 0.005
    s = estimate_shift(ref, shifted(ref, 64, 0))  # 5 % ширини
    assert s.ok and s.dx == pytest.approx(0.05, abs=0.01)
    r = estimate_shift(ref, shifted(ref, 0, 0, angle=4))
    assert r.ok and abs(r.angle_deg) == pytest.approx(4, abs=0.7)
    blank = estimate_shift(ref, np.full_like(ref, 128))  # нема з чим порівнювати — без вердикту
    assert not blank.ok


def test_displacement_needs_confirmation():
    h = CameraHealth(CFG)
    ref = scene()
    moved = shifted(ref, 80, 30)
    h.on_frame(0, noisy(moved, 0))
    h.on_shift(0, estimate_shift(ref, moved))
    assert h.verdict(0).status == "online"         # одна перевірка — ще не вердикт
    h.on_frame(300, noisy(moved, 1))
    h.on_shift(300, estimate_shift(ref, moved))
    v = h.verdict(300)
    assert v.status == "displaced" and "зсув" in v.detail
    h.on_frame(600, noisy(moved, 2))
    h.on_shift(600, estimate_shift(ref, np.full_like(ref, 128)))  # без вердикту стан не змінюється
    assert h.verdict(600).status == "displaced"
    h.reset_reference()
    assert h.verdict(600).status == "online"



def test_slow_polling_is_not_offline():
    from occupancy.camera.health import CameraHealth
    h = CameraHealth(CFG, poll_s=10)
    img = np.random.default_rng(1).integers(0, 255, (90, 160, 3), dtype=np.uint8)
    h.on_frame(0, img)
    assert h.verdict(15).status == "online"            # кадр раз на 10 с: 15 с без кадру — ще норма
    assert h.verdict(2 * 10 + CFG["fetch_timeout_s"] + 1).status == "offline"
    assert CameraHealth(CFG).verdict(0) and CameraHealth(CFG, poll_s=3).poll_s == 3
