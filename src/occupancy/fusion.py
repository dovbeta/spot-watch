"""Злиття спостережень кількох камер у стан місця і стейт-машина місця (ARCHITECTURE.md §4.4–4.5).

Чисті функції, без БД: на вході — згладжені p̂ зон місця з якістю і віком, на виході — стан.

    ω_i = weight_i × quality_i × freshness_i
    L   = Σ ω_i·logit(p̂_i) / Σ ω_i       — зважене СЕРЕДНЄ log-odds (не сума: помилки камер корельовані)
    P   = sigmoid(L),  W = Σ ω_i — «покриття»

W < w_min → кандидат unknown; P ≥ p_occupied → occupied; P ≤ p_free → free; між порогами — без кандидата.
Перехід стану лише після того, як кандидат протримався confirm-час (звільнення — довше: людина вийшла з авто,
тимчасове перекриття). Краще unknown, ніж упевнено неправильний стан.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

STATES = ("free", "occupied", "unknown")


@dataclass(frozen=True)
class Observation:
    zone_id: int
    camera_id: int
    p: float          # згладжена ймовірність зайнятості зони (p̂)
    quality: float    # 0..1
    weight: float     # вага ракурсу (задає адмін)
    age_s: float      # вік спостереження


def logit(p: float) -> float:
    p = min(0.98, max(0.02, p))
    return math.log(p / (1 - p))


def freshness(age_s: float, fresh_s: float, ttl_s: float) -> float:
    if age_s <= fresh_s:
        return 1.0
    return max(0.0, 1 - (age_s - fresh_s) / max(1e-6, ttl_s - fresh_s))


def omega(o: Observation, fresh_s: float, ttl_s: float) -> float:
    return o.weight * o.quality * freshness(o.age_s, fresh_s, ttl_s)


def fuse(obs: list[Observation], fresh_s: float, ttl_s: float) -> tuple[float, float]:
    """(P, W): ймовірність зайнятості місця і сумарна вага спостережень. Без спостережень — (0.5, 0)."""
    ws = [omega(o, fresh_s, ttl_s) for o in obs]
    W = sum(ws)
    if W <= 0:
        return 0.5, 0.0
    L = sum(w * logit(o.p) for w, o in zip(ws, obs)) / W
    return 1 / (1 + math.exp(-L)), W


def candidate(P: float, W: float, cfg: dict) -> str | None:
    if W < cfg["w_min"]:
        return "unknown"
    if P >= cfg["p_occupied"]:
        return "occupied"
    if P <= cfg["p_free"]:
        return "free"
    return None  # між порогами: тримаємо підтверджений стан


def disagree(obs: list[Observation], fresh_s: float, ttl_s: float) -> bool:
    """Дві надійні камери кажуть протилежне — майже завжди помилка розмітки або зсув камери."""
    strong = [o.p for o in obs if omega(o, fresh_s, ttl_s) >= 0.5]
    return any(p > 0.8 for p in strong) and any(p < 0.2 for p in strong)


@dataclass
class SpotMachine:
    state: str = "unknown"
    since: float = 0.0                  # unix-час підтвердженого стану
    cand: str | None = "unknown"
    cand_since: float = 0.0
    disagree_since: float | None = None
    conflict: bool = False
    P: float = 0.5
    W: float = 0.0
    obs: list[Observation] = field(default_factory=list)

    @property
    def confidence(self) -> float:
        return {"occupied": self.P, "free": 1 - self.P}.get(self.state, 0.0)

    def step(self, now: float, obs: list[Observation], cfg: dict) -> bool:
        """Новий набір спостережень місця. True — підтверджений стан змінився."""
        fresh_s, ttl_s = cfg["fresh_s"], cfg["ttl_s"]
        self.obs = obs
        self.P, self.W = fuse(obs, fresh_s, ttl_s)
        c = candidate(self.P, self.W, cfg)
        if c != self.cand:
            self.cand, self.cand_since = c, now
        held = now - self.cand_since
        if disagree(obs, fresh_s, ttl_s):
            self.disagree_since = self.disagree_since if self.disagree_since is not None else now
        else:
            self.disagree_since = None
        self.conflict = self.disagree_since is not None and now - self.disagree_since >= cfg["conflict_after_s"]

        new = None
        if c == "unknown":
            if held >= cfg["unknown_after_s"]:
                new = "unknown"
        elif c is None:
            if held >= cfg["undecided_after_s"]:
                new = "unknown"  # довго «ні те, ні се» — чесно кажемо, що не знаємо
        elif c != self.state:
            need = cfg["confirm_free_s"] if (self.state, c) == ("occupied", "free") else cfg["confirm_occupied_s"]
            if held >= need:
                new = c
        if new and new != self.state:
            self.state, self.since = new, now
            return True
        return False

    def evidence(self, fresh_s: float, ttl_s: float) -> list[dict]:
        return [{"zone_id": o.zone_id, "camera_id": o.camera_id, "p": round(o.p, 3), "quality": round(o.quality, 3),
                 "weight": o.weight, "omega": round(omega(o, fresh_s, ttl_s), 3), "age_s": round(o.age_s, 1)}
                for o in self.obs]
