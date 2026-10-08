"""Перевірка розмітки камери: полігони зон у нормалізованих координатах кадру (0..1)."""
from __future__ import annotations

import math

MIN_VERTICES, MAX_VERTICES = 4, 12
MIN_AREA = 1e-4      # частка кадру: ~90 px² на 1280×720 — менше означає випадковий клік, а не місце
MAX_ZONES = 200      # на одну камеру
DIGITS = 5           # 1e-5 кадру — точніше за піксель навіть для 4K


def polygon_area(pts: list[list[float]]) -> float:
    return abs(sum(x0 * y1 - x1 * y0 for (x0, y0), (x1, y1) in zip(pts, pts[1:] + pts[:1]))) / 2


def _cross(o, a, b) -> float:
    return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])


def _segments_cross(p1, p2, q1, q2) -> bool:
    """Чи перетинаються відрізки (включно з дотиком і накладанням)."""
    d1, d2 = _cross(q1, q2, p1), _cross(q1, q2, p2)
    d3, d4 = _cross(p1, p2, q1), _cross(p1, p2, q2)
    if ((d1 > 0) != (d2 > 0) and d1 and d2) and ((d3 > 0) != (d4 > 0) and d3 and d4):
        return True

    def on(a, b, c, d):  # c лежить на відрізку ab
        return d == 0 and min(a[0], b[0]) <= c[0] <= max(a[0], b[0]) and min(a[1], b[1]) <= c[1] <= max(a[1], b[1])
    return on(q1, q2, p1, d1) or on(q1, q2, p2, d2) or on(p1, p2, q1, d3) or on(p1, p2, q2, d4)


def is_simple(pts: list[list[float]]) -> bool:
    """Полігон без самоперетинів (несусідні ребра не перетинаються)."""
    n = len(pts)
    edges = [(pts[i], pts[(i + 1) % n]) for i in range(n)]
    for i in range(n):
        for j in range(i + 1, n):
            if j == i + 1 or (i == 0 and j == n - 1):
                continue
            if _segments_cross(*edges[i], *edges[j]):
                return False
    return True


def clean_polygon(raw) -> list[list[float]]:
    """Нормалізований полігон або ValueError з поясненням для адміна."""
    if not isinstance(raw, list) or not MIN_VERTICES <= len(raw) <= MAX_VERTICES:
        raise ValueError(f"зона має містити {MIN_VERTICES}–{MAX_VERTICES} вершин")
    pts = []
    for p in raw:
        if not (isinstance(p, (list, tuple)) and len(p) == 2
                and all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in p)):
            raise ValueError("вершина має бути парою чисел [x, y]")
        x, y = (round(float(v), DIGITS) for v in p)
        if not (0 <= x <= 1 and 0 <= y <= 1):
            raise ValueError("вершина за межами кадру")
        pts.append([x, y])
    if len({tuple(p) for p in pts}) != len(pts):
        raise ValueError("дві вершини збігаються")
    if polygon_area(pts) < MIN_AREA:
        raise ValueError("зона надто мала")
    if not is_simple(pts):
        raise ValueError("сторони зони перетинаються")
    return pts
