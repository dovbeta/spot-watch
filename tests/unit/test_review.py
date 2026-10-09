"""«Перевірка розмітки»: підказки за накопиченими footprint авто і станом зон."""
import pytest

from occupancy.review import DEFAULTS, inside_share, review, shifted

SQ = [[0.2, 0.2], [0.4, 0.2], [0.4, 0.4], [0.2, 0.4]]          # зона 1
NEXT = [[0.4, 0.2], [0.6, 0.2], [0.6, 0.4], [0.4, 0.4]]        # сусідня зона 2 праворуч


def zone(zid, poly, num, weight=1.0, other=False):
    return {"zone_id": zid, "spot_id": 100 + zid, "number": num, "polygon": poly, "weight": weight,
            "other_cameras": other}


def fp(box, zones=(1,)):
    return {"zone_ids": list(zones), "box": box}


def busy(n=DEFAULTS["min_samples"], p=0.9, occl=0.0):
    return [(p, 1.0, occl)] * n


def kinds(r):
    return [s["kind"] for s in r["suggestions"]]


def test_geometry_helpers():
    assert inside_share(SQ, (0.25, 0.25, 0.35, 0.35)) == pytest.approx(1)
    assert inside_share(SQ, (0.3, 0.25, 0.5, 0.35)) == pytest.approx(0.5)
    assert shifted(SQ, 0.7, 0)[1][0] == 1.0                     # не виходить за межі кадру


def test_well_drawn_zone_has_no_suggestions():
    fps = [fp((0.22, 0.3, 0.38, 0.39))] * 30
    r = review([zone(1, SQ, "12")], fps, {1: busy()})
    assert r["suggestions"] == [] and r["zones"][1]["inside"] == pytest.approx(1) and r["zones"][1]["occupied"] == 1


def test_shifted_zone_gets_a_corrected_contour():
    # колеса авто стабільно нижче зони (зону намалювали по кузову, а не по асфальту)
    fps = [fp((0.22, 0.36, 0.38, 0.48))] * 30
    r = review([zone(1, SQ, "12")], fps, {1: busy()})
    s = r["suggestions"][0]
    assert s["kind"] == "shift" and s["number"] == "12"
    new = s["action"]["polygon"]
    assert new[0][1] > SQ[0][1]                                  # контур зсунуто вниз, до коліс
    assert inside_share(new, (0.22, 0.36, 0.38, 0.48)) > 0.6


def test_shift_is_not_suggested_if_it_would_take_neighbours_cars():
    # «наші» авто стоять поза зоною праворуч — рівно там, де вже стоять авто сусідньої зони
    ours = [fp((0.42, 0.25, 0.58, 0.38), (1, 2))] * 30
    theirs = [fp((0.42, 0.25, 0.58, 0.38), (2,))] * 30
    r = review([zone(1, SQ, "12"), zone(2, NEXT, "13")], ours + theirs, {1: busy(), 2: busy()})
    assert "shift" not in kinds(r)
    st = next(s for s in r["suggestions"] if s["kind"] == "straddle")
    assert st["number"] == "12" and "13" in st["text"]


def test_too_little_data_means_no_conclusions():
    fps = [fp((0.22, 0.36, 0.38, 0.48))] * 5
    r = review([zone(1, SQ, "12")], fps, {1: busy(10)})
    assert r["suggestions"] == [] and r["zones"][1]["footprints"] == 5


def test_occluded_uncertain_and_empty_zones():
    zs = [zone(1, SQ, "12", other=True), zone(2, NEXT, "13"), zone(3, [[0.7, 0.7], [0.9, 0.7], [0.9, 0.9], [0.7, 0.9]], "14")]
    r = review(zs, [], {1: busy(p=0.08, occl=0.8), 2: busy(p=0.5), 3: busy(p=0.08)})
    by = {s["number"]: s for s in r["suggestions"]}
    assert by["12"]["kind"] == "occluded" and by["12"]["action"] == {"weight": 0.3} and "інша камера" in by["12"]["text"]
    assert by["13"]["kind"] == "uncertain" and by["13"]["action"] == {"weight": 0.4}
    assert by["14"]["kind"] == "empty" and by["14"]["action"] is None


def test_already_lowered_weight_is_not_suggested_again():
    r = review([zone(1, SQ, "12", weight=0.3)], [], {1: busy(p=0.5, occl=0.8)})
    assert "occluded" not in kinds(r) and "uncertain" not in kinds(r)
