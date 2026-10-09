"""«Перевірка розмітки»: що за накопиченими спостереженнями не так із зонами камери (чисті функції).

Вхід — вибірка воркера за кілька днів: де стояли нерухомі авто (footprint — нижня частина рамки, де колеса)
і до яких зон їх віднесено, та p̂ / якість / закритість кожної зони. Вихід — статистика зон і підказки:

  shift     — авто в зоні стоять здебільшого поза нею: запропонований зсув контуру (перевірено на тих самих
              авто: після зсуву вони всередині, а авто сусідніх зон — ні);
  straddle  — авто часто стоять на межі двох зон: межа між місцями проведена не там;
  occluded  — зону часто закриває сусіднє авто: знизити вагу або розмітити місце на іншій камері;
  uncertain — детектор на зоні часто невпевнений (p̂ між порогами);
  empty     — за весь період у зоні жодного авто: можливо, зона не там, де місце.

Нічого не застосовується саме: люди паркуються криво, і зона «попливла» б за ними. Рішення — за адміном.
"""
from __future__ import annotations

from collections import Counter
from statistics import median

from occupancy.evidence import clip_to_rect
from occupancy.zones import polygon_area

DEFAULTS = {
    "min_samples": 360,       # спостережень зони (~12 год при вибірці раз на 2 хв), менше — статистики не робимо
    "min_footprints": 20,     # авто в зоні для висновків про геометрію
    "inside_bad": 0.6,        # медіана частки footprint усередині зони нижче — зона зміщена
    "shift_gain": 0.15,       # зсув пропонуємо, лише якщо частка всередині зросте щонайменше на стільки
    "neighbor_steal": 0.1,    # ...і зсунута зона не «забирає» авто сусідніх зон (їхня частка всередині не зросте більше)
    "straddle_share": 0.3,
    "occluded_mean": 0.5,
    "uncertain_share": 0.35,
    "p_occupied": 0.7,
    "p_free": 0.3,
}


def inside_share(poly: list[list[float]], box: tuple[float, float, float, float]) -> float:
    """Частка прямокутника (footprint), що лежить усередині полігона зони."""
    area = (box[2] - box[0]) * (box[3] - box[1])
    if area <= 0:
        return 0.0
    part = clip_to_rect(poly, box)
    return min(1.0, polygon_area(part) / area) if len(part) >= 3 else 0.0


def centroid(poly: list[list[float]]) -> tuple[float, float]:
    return sum(p[0] for p in poly) / len(poly), sum(p[1] for p in poly) / len(poly)


def shifted(poly: list[list[float]], dx: float, dy: float) -> list[list[float]]:
    """Зсув полігона з утриманням у межах кадру."""
    xs, ys = [p[0] for p in poly], [p[1] for p in poly]
    dx = min(1 - max(xs), max(-min(xs), dx))
    dy = min(1 - max(ys), max(-min(ys), dy))
    return [[round(x + dx, 5), round(y + dy, 5)] for x, y in poly]


def _mean(v: list[float]) -> float:
    return sum(v) / len(v) if v else 0.0


def review(zones: list[dict], footprints: list[dict], samples: dict[int, list[tuple]], cfg: dict | None = None) -> dict:
    """zones: [{zone_id, spot_id, number, polygon, weight, other_cameras}];
    footprints: [{zone_ids, box: (x0, y0, x1, y1)}]; samples: {zone_id: [(p_hat, quality, occluded), …]}."""
    c = {**DEFAULTS, **(cfg or {})}
    by_zone: dict[int, list[dict]] = {z["zone_id"]: [] for z in zones}
    for f in footprints:
        for zid in f["zone_ids"]:
            if zid in by_zone:
                by_zone[zid].append(f)
    stats, sugg = {}, []
    for z in zones:
        zid, poly, num = z["zone_id"], z["polygon"], z["number"]
        ss = samples.get(zid, [])
        fps = by_zone[zid]
        inside = [inside_share(poly, f["box"]) for f in fps]
        st = {
            "samples": len(ss), "footprints": len(fps),
            "occupied": round(_mean([s[0] >= c["p_occupied"] for s in ss]), 3) if ss else None,
            "uncertain": round(_mean([c["p_free"] < s[0] < c["p_occupied"] for s in ss]), 3) if ss else None,
            "occluded": round(_mean([s[2] for s in ss]), 3) if ss else None,
            "inside": round(median(inside), 3) if inside else None,
            "straddle": round(_mean([len(f["zone_ids"]) > 1 for f in fps]), 3) if fps else None,
        }
        stats[zid] = st
        base = {"zone_id": zid, "spot_id": z["spot_id"], "number": num}
        enough = len(ss) >= c["min_samples"]
        geom = len(fps) >= c["min_footprints"]

        # 1. зона зміщена відносно того, де реально стоять колеса
        if geom and st["inside"] < c["inside_bad"]:
            cx, cy = centroid(poly)
            vx = median((f["box"][0] + f["box"][2]) / 2 for f in fps) - cx
            vy = median((f["box"][1] + f["box"][3]) / 2 for f in fps) - cy
            # авто лише сусідніх зон (спільні — ті, що стоять на межі, — не рахуються ні тут, ні там)
            others = [f for o in zones if o["zone_id"] != zid for f in by_zone[o["zone_id"]] if zid not in f["zone_ids"]]
            steal_now = _mean([inside_share(poly, f["box"]) for f in others]) if others else 0.0
            best = None
            for k in (1.0, 0.75, 0.5, 0.25):
                cand = shifted(poly, vx * k, vy * k)
                gain = _mean([inside_share(cand, f["box"]) for f in fps])
                steal = _mean([inside_share(cand, f["box"]) for f in others]) if others else 0.0
                if steal - steal_now <= c["neighbor_steal"] and (best is None or gain > best[1]):
                    best = (cand, gain)
            now = _mean(inside)
            if best and best[1] - now >= c["shift_gain"]:
                sugg.append({**base, "kind": "shift", "severity": "warn",
                             "text": f"Місце {num}: колеса авто здебільшого поза зоною ({round(now * 100)} % "
                                     f"усередині). Зсунутий контур накриває їх на {round(best[1] * 100)} %.",
                             "action": {"polygon": best[0]}})
        # 2. авто на межі двох місць
        if geom and st["straddle"] >= c["straddle_share"]:
            nb = Counter(o for f in fps if len(f["zone_ids"]) > 1 for o in f["zone_ids"] if o != zid)
            other = next((o["number"] for o in zones if nb and o["zone_id"] == nb.most_common(1)[0][0]), None)
            sugg.append({**base, "kind": "straddle", "severity": "warn",
                         "text": f"Місце {num}: {round(st['straddle'] * 100)} % авто стоять на межі"
                                 f"{f' з місцем {other}' if other else ' з сусідньою зоною'} — межа між місцями, "
                                 "ймовірно, проведена не там.", "action": None})
        # 3. зону часто закриває сусіднє авто
        if enough and st["occluded"] >= c["occluded_mean"] and z["weight"] > 0.3:
            sugg.append({**base, "kind": "occluded", "severity": "info",
                         "text": f"Місце {num}: зону в середньому закрито на {round(st['occluded'] * 100)} % — "
                                 "звідси «вільно» майже нічого не означає. "
                                 + ("Знизьте вагу: місце бачить ще інша камера." if z["other_cameras"]
                                    else "Знизьте вагу і розмітьте місце на іншій камері, якщо вона його бачить."),
                         "action": {"weight": 0.3}})
        # 4. детектор часто невпевнений
        elif enough and st["uncertain"] >= c["uncertain_share"] and z["weight"] > 0.5:
            sugg.append({**base, "kind": "uncertain", "severity": "info",
                         "text": f"Місце {num}: {round(st['uncertain'] * 100)} % часу детектор не впевнений "
                                 "(далеко, обрізане краєм кадру, закрите деревом?). Знизьте вагу ракурсу.",
                         "action": {"weight": 0.4}})
        # 5. жодного авто за період (якщо зону не закриває сусід: тоді авто звідси просто не видно)
        if enough and not fps and st["occupied"] == 0 and st["occluded"] < c["occluded_mean"] \
                and st["uncertain"] < c["uncertain_share"]:
            sugg.append({**base, "kind": "empty", "severity": "info",
                         "text": f"Місце {num}: за весь період у зоні жодного авто. Якщо місцем користуються — "
                                 "зона, ймовірно, не там.", "action": None})
    order = {"shift": 0, "straddle": 1, "occluded": 2, "uncertain": 3, "empty": 4}
    sugg.sort(key=lambda s: (order[s["kind"]], s["number"]))
    return {"zones": stats, "suggestions": sugg}
