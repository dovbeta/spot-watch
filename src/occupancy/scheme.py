"""Схема двору: проїзди, 58 паркомісць, пішохідні проходи, напрямок руху. Єдине джерело правди про місця:
звідси API бере SVG плану, а таблиця parking_spot — перелік місць (Repo.sync_spots при старті API).

Нумерація: жовті місця 1–37 проти годинникової стрілки від нижнього правого;
кишені К1 (нижня права, знизу вгору), К2 (верхня, справа наліво), К3 (нижня ліва, згори вниз).
id у SVG: S1…S37, K1-1…K3-6. Стан місця — клас групи: free / busy / unknown.
Усі прямі лінії строго горизонтальні або вертикальні; бічні ряди мають однаковий крок.
"""
from __future__ import annotations

import random
from typing import NamedTuple

ROAD = '#8a8f96'
TITLES = {'b': ' — для людей з інвалідністю', 'g': ' — зарядка електромобілів'}
KIND = {'y': 'regular', 'b': 'disabled', 'g': 'ev'}  # клас місця на схемі → parking_spot.kind
STATUS_TITLES = {'busy': ' · зайняте', 'free': ' · вільне', 'unknown': ' · немає даних'}

STYLE = f'''<style>
.road{{fill:{ROAD};stroke:#6b7077;stroke-width:1.5;stroke-linejoin:round}}
.spot{{stroke:#fff;stroke-width:1.5}}
.y{{fill:#fdf3b8}}.b{{fill:#7cc4ea}}.g{{fill:#8ce07c}}
.spot:hover{{fill:#ffb347}}
/* стан: клас free / busy / unknown на групі місця */
.free .spot{{fill:#3ccf78}}
.busy .spot{{fill:#7f2a2a}}
.unknown .spot{{fill:url(#nodata)}}
.lbl{{font-size:10px;fill:#222;text-anchor:middle;dominant-baseline:central;pointer-events:none}}
.free .lbl{{fill:#0b3d20;font-weight:bold}}
.busy .lbl{{fill:#f3dede}}
.unknown .lbl{{fill:#5f646b}}
.leg{{font-size:12px;fill:#2b2f36}}
.leg-h{{font-size:22px;font-weight:bold;fill:#1e8e4e}}
</style>'''

DEFS = '''<defs>
<symbol id="ico-b" viewBox="0 0 24 24"><rect width="24" height="24" rx="4" fill="#1f6fd1"/>
<circle cx="12.5" cy="4.6" r="2.1" fill="#fff"/>
<path d="M11.5 8v6.5h5l2.3 5" fill="none" stroke="#fff" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/>
<path d="M11.5 11h4.5" stroke="#fff" stroke-width="2" stroke-linecap="round"/>
<path d="M8.6 11.2a5 5 0 1 0 6.6 7.3" fill="none" stroke="#fff" stroke-width="2" stroke-linecap="round"/></symbol>
<symbol id="ico-g" viewBox="0 0 24 24"><rect width="24" height="24" rx="4" fill="#263238"/>
<path d="M13.5 3 L6 13.5 h5 l-1.5 7.5 L18 10.5 h-5 z" fill="#ffd400"/></symbol>
<pattern id="nodata" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">
<rect width="6" height="6" fill="#dcdfe3"/><rect width="2" height="6" fill="#bfc3c9"/></pattern>
</defs>'''

# Сітка (координати успадковано від трасування ескізу, тому viewBox не з нуля)
XL0, XL1 = 497, 517          # лівий ряд місць (зовнішній бордюр на XL0)
XR0, XR1 = 948, 968          # правий ряд місць (зовнішній бордюр на XR1)
YT0, YT1 = 78, 99            # верхній ряд місць (зовнішній бордюр на YT0)
Y0, PITCH = 120, 47.5        # перше місце обох бічних рядів, довжина місця
NL, NR = 13, 16
YL_END = Y0 + NL * PITCH     # 737.5
YR_END = Y0 + NR * PITCH     # 880
XI_L, XI_R = 552, 913        # внутрішні бордюри бічних проїздів (обидві смуги 35 px)
Y_INNER_TOP = 165            # звідки починаються «горби»
Y_K2 = 182                   # низ верхньої кишені


class Cell(NamedTuple):
    code: str        # id групи в SVG: S12, K1-3
    number: str      # номер, як підписано на схемі: 12, К1-3
    cls: str         # y / b / g — звичайне / для людей з інвалідністю / зарядка
    x0: float
    y0: float
    x1: float
    y1: float
    rot: bool = False


def cells() -> list[Cell]:
    """Усі місця в порядку нумерації (спершу 1–37, потім К1, К2, К3)."""
    out: list[Cell] = []
    yellow = []
    for i in reversed(range(NR)):                                   # правий ряд, знизу вгору
        yellow.append((XR0, Y0 + i * PITCH, XR1, Y0 + (i + 1) * PITCH))
    top_x = [919, 872, 825, 778, 731, None, 721, 674, 627, 580, 533]  # справа наліво, прохід між 731 і 721
    for a, b in zip(top_x, top_x[1:]):
        if a is not None and b is not None:
            yellow.append((b, YT0 + 2, a, YT1))
    for i in range(NL):                                             # лівий ряд, згори вниз
        yellow.append((XL0, Y0 + i * PITCH, XL1, Y0 + (i + 1) * PITCH))
    out += [Cell(f'S{n}', str(n), 'y', *c) for n, c in enumerate(yellow, 1)]

    # Кишеня К1 (нижня права), знизу вгору; смуга 753–762 — пішохідний прохід
    k1 = [('b', 762, 794), ('g', 730, 753)] + [('y', 573 + j * 22.4, 573 + (j + 1) * 22.4) for j in reversed(range(7))]
    out += [Cell(f'K1-{i}', f'К1-{i}', c, 861, y0, 907, y1) for i, (c, y0, y1) in enumerate(k1, 1)]
    # Кишеня К2 (верхня), справа наліво; 727–737 — пішохідний прохід
    k2 = [('y', 787, 808), ('y', 766, 787), ('b', 737, 766), ('b', 698, 727), ('y', 677, 698), ('y', 656, 677)]
    out += [Cell(f'K2-{i}', f'К2-{i}', c, x0, 137, x1, Y_K2 - 1, True) for i, (c, x0, x1) in enumerate(k2, 1)]
    # Кишеня К3 (нижня ліва), згори вниз
    k3 = [('y', 556 + j * 22.5, 556 + (j + 1) * 22.5) for j in range(5)] + [('b', 668.5, 698)]
    out += [Cell(f'K3-{i}', f'К3-{i}', c, 553, y0, 600, y1) for i, (c, y0, y1) in enumerate(k3, 1)]
    return out


def spots() -> list[dict]:
    """Перелік місць для parking_spot: code, number, kind, sort_order."""
    return [{"code": c.code, "number": c.number, "kind": KIND[c.cls], "sort_order": i}
            for i, c in enumerate(cells(), 1)]


class Scheme:
    def __init__(self, demo: bool = False, seed: int = 7, states: dict[str, str] | None = None):
        """states — реальний стан місць {code: free / busy / unknown} (план для Telegram-бота); з ним, як і в demo,
        місця розфарбовано і є легенда з підсумком."""
        self.out: list[str] = []
        self.demo = demo
        self.states = states
        self.rng = random.Random(seed)
        self.stats = {'free': 0, 'busy': 0, 'unknown': 0}

    def add(self, s: str) -> None:
        self.out.append(s)

    def spot(self, sid, label, cls, x0, y0, x1, y1, rot=False):
        title = label + TITLES.get(cls, '')
        status = ''
        if self.demo:
            status = self.rng.choices(['busy', 'free', 'unknown'], [6, 3, 1])[0]
        elif self.states is not None:
            status = self.states.get(sid, '')
        if status in self.stats:
            self.stats[status] += 1
            title += STATUS_TITLES[status]
        self.add(f'<g id="{sid}" class="{status}"><rect class="spot {cls}" x="{x0}" y="{y0}" '
                 f'width="{x1-x0}" height="{y1-y0}"><title>{title}</title></rect>')
        cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
        if cls in TITLES:                     # спецмісце: значок + зсунутий підпис
            s = 14
            if rot:
                self.add(f'<use href="#ico-{cls}" x="{cx - s/2}" y="{y0 + 3}" width="{s}" height="{s}"/>')
                cy += 8
            else:
                self.add(f'<use href="#ico-{cls}" x="{x0 + 3}" y="{cy - s/2}" width="{s}" height="{s}"/>')
                cx += 8
        tr = f' transform="rotate(-90 {cx} {cy})"' if rot else ''
        self.add(f'<text class="lbl" x="{cx}" y="{cy}"{tr}>{label}</text></g>')

    def walk(self, x0, y0, x1, y1, title='Пішохідний прохід'):
        """Зебра в проміжку; смуги йдуть уздовж довгого боку."""
        self.add(f'<g class="walk"><title>{title}</title>'
                 f'<rect x="{x0}" y="{y0}" width="{x1-x0}" height="{y1-y0}" fill="{ROAD}"/>')
        vert = (y1 - y0) > (x1 - x0)
        a, b = (y0, y1) if vert else (x0, x1)
        n = max(3, round((b - a) / 5))        # ~2.5 px смуга + 2.5 px проміжок
        step = (b - a) / n
        for i in range(n):
            c = a + i * step + step * .2
            if vert:
                self.add(f'<rect x="{x0+1}" y="{c:.1f}" width="{x1-x0-2}" height="{step*.6:.1f}" fill="#fff"/>')
            else:
                self.add(f'<rect x="{c:.1f}" y="{y0+1}" width="{step*.6:.1f}" height="{y1-y0-2}" fill="#fff"/>')
        self.add('</g>')

    def arrow(self, cx, cy, angle):
        """Стрілка розмітки з центром у (cx, cy); angle 0 — вгору, 90 — вправо, 180 — вниз, 270 — вліво."""
        self.add(f'<polygon class="arrow" points="-2,15 2,15 2,-4 6,-4 0,-15 -6,-4 -2,-4" fill="#fff" '
                 f'fill-opacity=".9" transform="translate({cx} {cy}) rotate({angle})"><title>Напрямок руху</title></polygon>')

    def build(self) -> str:
        add = self.add
        add('<svg xmlns="http://www.w3.org/2000/svg" viewBox="470 55 520 850" width="520" height="850" '
            'font-family="Arial, sans-serif">')
        add(STYLE)
        add('<rect x="470" y="55" width="520" height="850" fill="#f3f1ec"/>')
        add(f'<path class="road" d="M{XL0},{YT0} H{XR1} V{YR_END} H{XI_R} V808 Q{XI_R},795 {XI_R-13},795 H860 V573 '
            f'H900 Q{XI_R},573 {XI_R},560 V{Y_INNER_TOP} A51.5,51.5 0 0 0 810,{Y_INNER_TOP} V{Y_K2} H655 V{Y_INNER_TOP} '
            f'A52.5,52.5 0 0 0 {XI_L},{Y_INNER_TOP} V542 Q{XI_L},556 564,556 H600 V700 H{XI_L+14} Q{XI_L},700 {XI_L},714 '
            f'V{YL_END} H{XL0} Z"/>')
        add(DEFS)

        for c in cells():
            self.spot(c.code, c.number, c.cls, c.x0, c.y0, c.x1, c.y1, c.rot)

        self.walk(861, 753.75, 907, 761.25)   # між К1-1 і К1-2
        self.walk(727.75, 137, 736.25, 181)   # між К2-3 і К2-4
        self.walk(721.75, 80, 730.25, 99)     # між 20 і 21

        # Рух проти годинникової: вгору правим проїздом, наліво верхнім, вниз лівим
        for y in (850, 680, 470, 260):
            self.arrow((XI_R + XR0) / 2, y, 0)
        for x in (785, 690):
            self.arrow(x, 118, 270)
        for y in (250, 450, 650):
            self.arrow((XL1 + XI_L) / 2, y, 180)

        if self.demo or self.states is not None:
            self.legend(612, 270)
        add('</svg>')
        return '\n'.join(self.out)

    def legend(self, lx, ly):
        add, stats = self.add, self.stats
        total = sum(stats.values())
        add(f'<rect x="{lx}" y="{ly}" width="236" height="282" rx="10" fill="#fff" stroke="#dcd8cf"/>')
        add(f'<text class="leg-h" x="{lx+14}" y="{ly+34}">{stats["free"]}'
            f'<tspan class="leg" font-weight="normal" dx="6">вільних з {total}</tspan></text>')
        add(f'<line x1="{lx+14}" y1="{ly+50}" x2="{lx+222}" y2="{ly+50}" stroke="#ece8e0"/>')
        ly += 30
        for i, (st, t) in enumerate([('free', 'вільне'), ('busy', 'зайняте'), ('unknown', 'немає даних')]):
            y = ly + 42 + i * 30
            add(f'<g class="{st}"><rect class="spot" x="{lx+14}" y="{y}" width="40" height="20" rx="2"/></g>')
            add(f'<text class="leg" x="{lx+64}" y="{y+14}">{t} — {stats[st]}</text>')
        y = ly + 132
        self.walk(lx + 14, y + 4, lx + 54, y + 16)
        add(f'<text class="leg" x="{lx+64}" y="{y+14}">пішохідний прохід</text>')
        y = ly + 160
        add(f'<rect x="{lx+14}" y="{y}" width="40" height="20" rx="2" fill="{ROAD}"/>')
        self.arrow(lx + 34, y + 10, 90)
        add(f'<text class="leg" x="{lx+64}" y="{y+14}">напрямок руху</text>')
        for i, (ic, t) in enumerate([('b', 'для людей з інвалідністю'), ('g', 'зарядка електромобілів')]):
            y = ly + 192 + i * 24
            add(f'<use href="#ico-{ic}" x="{lx+27}" y="{y}" width="14" height="14"/>'
                f'<text class="leg" x="{lx+64}" y="{y+11}">{t}</text>')
