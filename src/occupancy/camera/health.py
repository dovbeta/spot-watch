"""Health-check камери (ARCHITECTURE.md §4.2): чисті функції + стан однієї камери між кадрами.

Принцип: краще «камера несправна» (і далі — «невідомо» для її місць), ніж впевнено неправильний стан.
Статуси: online · degraded (кадр завис / чорний / засвічений) · offline (кадрів немає) ·
displaced (камеру зрушили відносно референсного кадру; розмітка вже не збігається).
"""
from __future__ import annotations

from dataclasses import dataclass, field

import cv2
import numpy as np

_SMALL = (160, 90)  # зменшений кадр для порівняння «завис чи ні»


def small_gray(frame: np.ndarray) -> np.ndarray:
    g = frame if frame.ndim == 2 else cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    return cv2.resize(g, _SMALL, interpolation=cv2.INTER_AREA).astype(np.float32)


def frame_diff(a: np.ndarray, b: np.ndarray) -> float:
    """Середня абсолютна різниця зменшених кадрів (0..255). У живої камери шум сенсора й годинник OSD
    дають ненульову різницю навіть на нерухомій сцені; у «завислого» потоку кадри побітово однакові."""
    return float(np.mean(np.abs(a - b)))


def exposure(frame: np.ndarray) -> tuple[float, float]:
    """(середня яскравість, контраст = std) по зменшеному сірому кадру."""
    g = small_gray(frame)
    return float(g.mean()), float(g.std())


@dataclass
class Shift:
    ok: bool             # чи вистачило збігів для вердикту
    dx: float = 0.0      # зсув у частках ширини кадру
    dy: float = 0.0
    angle_deg: float = 0.0
    inliers: int = 0

    @property
    def magnitude(self) -> float:
        return float(np.hypot(self.dx, self.dy))


def _prep(frame: np.ndarray, width: int = 640) -> np.ndarray:
    g = frame if frame.ndim == 2 else cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    if g.shape[1] != width:
        g = cv2.resize(g, (width, round(g.shape[0] * width / g.shape[1])), interpolation=cv2.INTER_AREA)
    return cv2.equalizeHist(g)


def estimate_shift(reference: np.ndarray, frame: np.ndarray, min_inliers: int = 25) -> Shift:
    """Наскільки поточний кадр зсунутий/повернутий відносно референсного.

    ORB-ознаки + RANSAC (estimateAffinePartial2D): авто, що приїхали/поїхали, — викиди, а нерухомий фон
    (будинки, бордюри, стовпи) дає узгоджене перетворення. Мало збігів (ніч проти денного еталона, туман)
    → ok=False: вердикту немає, і це НЕ вважається зсувом.
    """
    a, b = _prep(reference), _prep(frame)
    orb = cv2.ORB_create(nfeatures=1500)
    ka, da = orb.detectAndCompute(a, None)
    kb, db = orb.detectAndCompute(b, None)
    if da is None or db is None or len(ka) < min_inliers or len(kb) < min_inliers:
        return Shift(ok=False)
    matches = cv2.BFMatcher(cv2.NORM_HAMMING, crossCheck=True).match(da, db)
    if len(matches) < min_inliers:
        return Shift(ok=False, inliers=len(matches))
    src = np.float32([ka[m.queryIdx].pt for m in matches])
    dst = np.float32([kb[m.trainIdx].pt for m in matches])
    m, inl = cv2.estimateAffinePartial2D(src, dst, method=cv2.RANSAC, ransacReprojThreshold=3.0)
    n = int(inl.sum()) if inl is not None else 0
    if m is None or n < min_inliers:
        return Shift(ok=False, inliers=n)
    w = a.shape[1]
    # зсув центру кадру (а не лише трансляція матриці: поворот навколо кута теж зсуває розмітку)
    cx, cy = w / 2, a.shape[0] / 2
    nx = m[0, 0] * cx + m[0, 1] * cy + m[0, 2]
    ny = m[1, 0] * cx + m[1, 1] * cy + m[1, 2]
    angle = float(np.degrees(np.arctan2(m[1, 0], m[0, 0])))
    return Shift(ok=True, dx=(nx - cx) / w, dy=(ny - cy) / w, angle_deg=angle, inliers=n)


@dataclass
class Verdict:
    status: str                  # online / degraded / offline / displaced
    reason: str | None = None    # машинний код причини (для UI): frozen, dark, overexposed, no_frames, shifted
    detail: str | None = None    # людський опис для UI


REASON_TEXT = {
    "no_frames": "немає кадрів",
    "frozen": "зображення не змінюється (потік завис)",
    "dark": "чорний кадр (закритий об'єктив або немає відео)",
    "overexposed": "кадр засвічений",
    "shifted": "камеру зрушено відносно референсного кадру — розмітка може не збігатися",
}


@dataclass
class CameraHealth:
    """Стан здоров'я однієї камери між кадрами. Викликається воркером після кожної спроби взяти кадр."""
    cfg: dict
    last_ok_at: float | None = None
    started_at: float | None = None
    last_error: str | None = None
    _prev_small: np.ndarray | None = field(default=None, repr=False)
    same_count: int = 0
    last_exposure: tuple[float, float] | None = None
    shift_streak: int = 0
    last_shift: Shift | None = None
    last_shift_check: float | None = None
    poll_s: float = 0.0              # інтервал опитування камери: рідке опитування не має виглядати як «офлайн»

    def on_failure(self, now: float, error: str) -> Verdict:
        self.started_at = self.started_at or now
        self.last_error = error
        return self.verdict(now)

    def on_frame(self, now: float, frame: np.ndarray) -> Verdict:
        self.started_at = self.started_at or now
        self.last_ok_at = now
        self.last_error = None
        sm = small_gray(frame)
        if self._prev_small is not None and self._prev_small.shape == sm.shape \
                and frame_diff(sm, self._prev_small) < self.cfg["frozen_max_diff"]:
            self.same_count += 1
        else:
            self.same_count = 0
        self._prev_small = sm
        self.last_exposure = (float(sm.mean()), float(sm.std()))
        return self.verdict(now)

    def due_shift_check(self, now: float) -> bool:
        return self.last_shift_check is None or now - self.last_shift_check >= self.cfg["displacement_check_s"]

    def on_shift(self, now: float, shift: Shift) -> None:
        """Результат порівняння з референсним кадром. Без вердикту (ok=False) лічильник не змінюється."""
        self.last_shift_check = now
        self.last_shift = shift
        if not shift.ok:
            return
        moved = shift.magnitude > self.cfg["displacement_max_shift"] or abs(shift.angle_deg) > 2.0
        self.shift_streak = self.shift_streak + 1 if moved else 0

    def reset_reference(self) -> None:
        self.shift_streak = 0
        self.last_shift = None
        self.last_shift_check = None

    def verdict(self, now: float) -> Verdict:
        c = self.cfg
        ref = self.last_ok_at if self.last_ok_at is not None else self.started_at
        # кадр береться раз на poll_s і може йти до fetch_timeout_s: поріг не менший за два пропущені опитування
        offline_after = max(c["offline_after_s"], 2 * self.poll_s + c.get("fetch_timeout_s", 0))
        if ref is None or now - ref > offline_after or (self.last_ok_at is None and self.last_error):
            # ще жодного кадру після старту і вже є помилка — одразу offline, не чекаємо таймауту
            return Verdict("offline", "no_frames", self.last_error or REASON_TEXT["no_frames"])
        if self.last_ok_at is None:
            return Verdict("offline", "no_frames", "очікування першого кадру")
        if self.shift_streak >= c["displacement_confirm"]:
            s = self.last_shift
            return Verdict("displaced", "shifted",
                           f"{REASON_TEXT['shifted']} (зсув {s.magnitude * 100:.1f} %, поворот {s.angle_deg:.1f}°)")
        if self.same_count + 1 >= c["frozen_frames"]:
            return Verdict("degraded", "frozen", REASON_TEXT["frozen"])
        mean, std = self.last_exposure
        if mean < c["dark_mean"] and std < c["dark_std"]:
            return Verdict("degraded", "dark", REASON_TEXT["dark"])
        if mean > c["bright_mean"] and std < c["bright_std"]:
            return Verdict("degraded", "overexposed", REASON_TEXT["overexposed"])
        return Verdict("online")
