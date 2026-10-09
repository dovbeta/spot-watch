"""Докази по зонах однієї камери (ARCHITECTURE.md §4.3): чисті функції, без БД і моделі.

Для кожної зони z і детекції d:  cover(z, d) = area(footprint_d ∩ z) / min(area(z), area(footprint_d)),
де footprint — нижня частина рамки (асфальт під авто): під кутом камери кузов високого авто «налазить» на сусіднє
місце, а колеса — ні. Нормування на меншу з площ: авто, що цілком стоїть у зоні, намальованій з запасом
(місце довше за авто, паралельне паркування), — повний доказ, як і велике близьке авто, що накриває малу зону.
Авто «займає» зону з найбільшим cover і будь-яку іншу з cover ≥ share × max (стоїть на двох місцях).
p_z = max_d conf_d · smoothstep(lo, hi, cover) або p_empty, якщо авто в зоні немає.
quality_z = q_camera × q_size × q_visible; q_visible (частка зони, не закрита кузовами авто з інших зон)
застосовується лише до «порожньо»: авто, яке видно в зоні, — надійний доказ і з перекриттям.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from occupancy.detect import Detection
from occupancy.zones import polygon_area

Rect = tuple[float, float, float, float]


@dataclass(frozen=True)
class Zone:
    zone_id: int
    spot_id: int
    polygon: list[list[float]]   # нормалізовані 0..1
    weight: float = 1.0


@dataclass
class ZoneEvidence:
    p: float                     # ймовірність, що зона зайнята, за цим кадром
    quality: float               # наскільки цьому кадру можна вірити для цієї зони (0..1)
    cover: float = 0.0           # перекриття з призначеним авто (для UI і налагодження)
    occluded: float = 0.0        # частка зони, закрита авто з інших зон


def footprint(d: Detection, frac: float) -> Rect:
    return d.x0, d.y1 - (d.y1 - d.y0) * frac, d.x1, d.y1


def clip_to_rect(poly: list[list[float]], r: Rect) -> list[list[float]]:
    """Sutherland–Hodgman: частина полігона (може бути увігнутим) усередині прямокутника."""
    x0, y0, x1, y1 = r
    edges = ((0, x0, 1), (0, x1, -1), (1, y0, 1), (1, y1, -1))  # (вісь, межа, напрямок «всередину»)
    out = [list(p) for p in poly]
    for axis, b, s in edges:
        if not out:
            break
        src, out = out, []
        for i, cur in enumerate(src):
            prev = src[i - 1]
            cin, pin = (cur[axis] - b) * s >= 0, (prev[axis] - b) * s >= 0
            if cin != pin:
                t = (b - prev[axis]) / (cur[axis] - prev[axis])
                out.append([prev[0] + t * (cur[0] - prev[0]), prev[1] + t * (cur[1] - prev[1])])
            if cin:
                out.append(cur)
    return out


def cover(poly_px: list[list[float]], area_px: float, r: Rect, of_rect: bool = True) -> float:
    """Частка перекриття зони і прямокутника: від меншої з двох площ (of_rect) або від площі зони."""
    if area_px <= 0 or r[2] <= r[0] or r[3] <= r[1]:
        return 0.0
    part = clip_to_rect(poly_px, r)
    if len(part) < 3:
        return 0.0
    base = min(area_px, (r[2] - r[0]) * (r[3] - r[1])) if of_rect else area_px
    return min(1.0, polygon_area(part) / base)


def smoothstep(lo: float, hi: float, x: float) -> float:
    t = min(1.0, max(0.0, (x - lo) / (hi - lo)))
    return t * t * (3 - 2 * t)


def to_px(zone: Zone, w: int, h: int) -> list[list[float]]:
    return [[x * w, y * h] for x, y in zone.polygon]


def roi(zones: list[Zone], w: int, h: int, margin: float = 0.05) -> tuple[int, int, int, int] | None:
    """Прямокутник навколо всіх зон камери + поле: детектор не витрачає час на небо й газони."""
    if not zones:
        return None
    xs = [x for z in zones for x, _ in z.polygon]
    ys = [y for z in zones for _, y in z.polygon]
    return (max(0, int((min(xs) - margin) * w)), max(0, int((min(ys) - margin) * h)),
            min(w, math.ceil((max(xs) + margin) * w)), min(h, math.ceil((max(ys) + margin) * h)))


def stationary(dets: list[Detection], history: list[list[Detection]], w: int, h: int, frac: float) -> list[Detection]:
    """Лише авто, що стоять: центр поряд (< frac діагоналі) з якоюсь детекцією одного з попередніх кадрів.
    Авто, що проїжджає чи паркується, на цьому кадрі не враховується; нове — з наступного кадру."""
    lim = frac * math.hypot(w, h)
    prev = [p.center for frame in history for p in frame]
    return [d for d in dets if any(math.dist(d.center, c) < lim for c in prev)]


def zone_evidence(zones: list[Zone], dets: list[Detection], w: int, h: int, q_camera: float,
                  cfg: dict, owners: list | None = None) -> dict[int, ZoneEvidence]:
    """Докази за один кадр: {zone_id: ZoneEvidence}. dets — уже відфільтровані (лише нерухомі).
    owners (якщо передано) заповнюється зонами кожного авто: [set(zone_id), …] у порядку dets."""
    geo = {z.zone_id: to_px(z, w, h) for z in zones}
    area = {zid: polygon_area(g) for zid, g in geo.items()}
    fp = [footprint(d, cfg["footprint"]) for d in dets]
    covers = [{zid: cover(geo[zid], area[zid], f) for zid in geo} for f in fp]
    assigned: dict[int, list[int]] = {zid: [] for zid in geo}   # zone → індекси авто
    owner: list[set[int]] = []                                  # авто → його зони
    for i, cv in enumerate(covers):
        best = max(cv.values(), default=0.0)
        zs = {zid for zid, c in cv.items() if best > 0.02 and c >= cfg["share"] * best and c > 0}
        owner.append(zs)
        for zid in zs:
            assigned[zid].append(i)
    if owners is not None:
        owners[:] = owner
    out = {}
    for z in zones:
        zid = z.zone_id
        q_size = min(1.0, max(0.2, area[zid] / cfg["min_area_px"]))
        p, cov = cfg["p_empty"], 0.0
        for i in assigned[zid]:
            v = dets[i].score * smoothstep(cfg["cover_lo"], cfg["cover_hi"], covers[i][zid])
            if v > p:
                p, cov = v, covers[i][zid]
        # кузови авто, що стоять в інших зонах (а не в цій), закривають цю зону від камери
        occl = min(1.0, sum(cover(geo[zid], area[zid], (d.x0, d.y0, d.x1, d.y1), of_rect=False)
                            for i, d in enumerate(dets) if zid not in owner[i] and owner[i]))
        q = q_camera * q_size * (1.0 if p > cfg["p_empty"] else 1.0 - occl)
        out[zid] = ZoneEvidence(p=round(p, 3), quality=round(q, 3), cover=round(cov, 3), occluded=round(occl, 3))
    return out


@dataclass
class ZoneSmoother:
    """Часове згладжування EMA по зонах камери: p̂ = α·p + (1−α)·p̂₋₁ (один кадр не перемикає стан)."""
    alpha: float
    p_hat: dict[int, float] = field(default_factory=dict)

    def update(self, ev: dict[int, ZoneEvidence]) -> dict[int, float]:
        for zid, e in ev.items():
            prev = self.p_hat.get(zid)
            # кадр без довіри (quality 0) не має тягнути p̂ до «порожньо»
            if e.quality <= 0 and prev is not None:
                continue
            self.p_hat[zid] = e.p if prev is None else self.alpha * e.p + (1 - self.alpha) * prev
        for zid in list(self.p_hat):
            if zid not in ev:
                del self.p_hat[zid]
        return dict(self.p_hat)
