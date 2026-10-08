"""Злиття камер і стейт-машина місця (ARCHITECTURE.md §4.4–4.5)."""
from pathlib import Path

import pytest
import yaml

from occupancy.fusion import Observation, SpotMachine, candidate, freshness, fuse

CFG = yaml.safe_load((Path(__file__).parents[2] / "configs" / "default.yaml").read_text(encoding="utf-8"))["fusion"]


def ob(p, q=1.0, w=1.0, age=0.0, zid=1, cam=1):
    return Observation(zid, cam, p, q, w, age)


def test_architecture_example():
    # §4.4: місце 12, камера 1 перекрита (ω 0.32, p 0.30), камера 3 вночі (ω 0.56, p 0.93) → зайняте
    P, W = fuse([ob(0.30, q=0.32), ob(0.93, q=0.70, w=0.8, zid=2, cam=3)], 10, 60)
    assert W == pytest.approx(0.88) and P == pytest.approx(0.79, abs=0.01)
    assert candidate(P, W, CFG) == "occupied"


def test_mean_not_sum_and_uncertain_camera_dilutes():
    one = fuse([ob(0.9)], 10, 60)[0]
    assert fuse([ob(0.9), ob(0.9, zid=2)], 10, 60)[0] == pytest.approx(one)   # друга така сама — не впевненіше
    assert 0.5 < fuse([ob(0.9), ob(0.5, zid=2)], 10, 60)[0] < one


def test_freshness_and_no_data():
    assert freshness(5, 10, 60) == 1 and freshness(35, 10, 60) == pytest.approx(0.5) and freshness(90, 10, 60) == 0
    assert fuse([], 10, 60) == (0.5, 0.0)
    assert candidate(0.99, 0.2, CFG) == "unknown"
    assert candidate(0.5, 1, CFG) is None


def run(m, obs, t0, t1, step=2):
    changes = []
    t = t0
    while t <= t1:
        if m.step(t, obs, CFG):
            changes.append((t - t0, m.state))
        t += step
    return changes


def test_state_machine_confirmation_and_asymmetry():
    m = SpotMachine()
    assert run(m, [ob(0.95)], 0, 40, step=1) == [(CFG["confirm_occupied_s"], "occupied")]
    # звільнення підтверджується довше, ніж заїзд
    ch = run(m, [ob(0.05)], 100, 160, step=1)
    assert ch == [(CFG["confirm_free_s"], "free")]
    assert m.since == 100 + CFG["confirm_free_s"]


def test_short_glitch_does_not_flip_state():
    m = SpotMachine(state="occupied", since=0, cand="occupied")
    assert run(m, [ob(0.05)], 0, 10) == []          # 10 с «вільно» — замало
    assert run(m, [ob(0.95)], 12, 40) == [] and m.state == "occupied"


def test_lost_cameras_lead_to_unknown_after_timeout():
    m = SpotMachine(state="free", since=0, cand="free")
    assert run(m, [], 0, 50) == []                  # коротка втрата — показуємо останній стан
    assert run(m, [], 52, 70) and m.state == "unknown"


def test_undecided_for_long_becomes_unknown():
    m = SpotMachine(state="occupied", since=0, cand="occupied")
    ch = run(m, [ob(0.5)], 0, 400, step=10)
    assert ch == [(CFG["undecided_after_s"], "unknown")]


def test_conflict_flag():
    m = SpotMachine()
    obs = [ob(0.95), ob(0.05, zid=2, cam=2)]
    run(m, obs, 0, 200, step=10)
    assert not m.conflict
    run(m, obs, 210, 400, step=10)
    assert m.conflict
    m.step(410, [ob(0.95)], CFG)
    assert not m.conflict


def test_evidence_and_confidence():
    m = SpotMachine(state="occupied", cand="occupied")
    m.step(0, [ob(0.9, q=0.5, age=35)], CFG)
    e = m.evidence(CFG["fresh_s"], CFG["ttl_s"])
    w = round(0.5 * freshness(35, CFG["fresh_s"], CFG["ttl_s"]), 3)
    assert e == [{"zone_id": 1, "camera_id": 1, "p": 0.9, "quality": 0.5, "weight": 1.0, "omega": w, "age_s": 35.0}]
    assert 0 < w < 0.5
    assert m.confidence == pytest.approx(m.P)
