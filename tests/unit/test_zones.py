"""Перевірка полігонів розмітки і перелік місць зі схеми двору."""
import pytest

from occupancy.scheme import spots
from occupancy.zones import clean_polygon, is_simple, polygon_area


def test_clean_polygon_rounds_and_accepts_convex_and_concave():
    assert clean_polygon([[0.1234567, 0.1], [0.3, 0.1], [0.3, 0.3], [0.1, 0.3]])[0] == [0.12346, 0.1]
    l_shape = [[0.1, 0.1], [0.5, 0.1], [0.5, 0.2], [0.2, 0.2], [0.2, 0.5], [0.1, 0.5]]
    assert len(clean_polygon(l_shape)) == 6


@pytest.mark.parametrize("poly, msg", [
    ([[0, 0], [1, 0], [1, 1]], "4–12 вершин"),
    ([[0, 0]] * 13, "4–12 вершин"),
    ("nope", "4–12 вершин"),
    ([[0, 0], [1, 0], [1, 1], [0]], "парою чисел"),
    ([[0, 0], [1, 0], [1, 1], [0, True]], "парою чисел"),
    ([[0, 0], [1, 0], [1, 1], [0, float("nan")]], "парою чисел"),
    ([[0, 0], [1, 0], [1, 1], [-0.1, 1]], "за межами"),
    ([[0, 0], [1, 0], [1, 1], [1, 1]], "збігаються"),
    ([[0, 0], [0.005, 0], [0.005, 0.005], [0, 0.005]], "надто мала"),
    ([[0, 0], [1, 0.8], [1, 0], [0, 1]], "перетинаються"),        # «метелик»
    ([[0, 0], [1, 0], [0.5, 0], [0.5, 1]], "перетинаються"),      # ребро повертає по собі
])
def test_clean_polygon_rejects(poly, msg):
    with pytest.raises(ValueError, match=msg):
        clean_polygon(poly)


def test_geometry_helpers():
    sq = [[0, 0], [1, 0], [1, 1], [0, 1]]
    assert polygon_area(sq) == 1 and polygon_area(list(reversed(sq))) == 1
    assert is_simple(sq) and not is_simple([[0, 0], [1, 1], [1, 0], [0, 1]])


def test_spots_from_scheme():
    s = spots()
    assert len(s) == 58
    assert len({x["code"] for x in s}) == len({x["number"] for x in s}) == 58
    assert [x["sort_order"] for x in s] == list(range(1, 59))
    assert s[0] == {"code": "S1", "number": "1", "kind": "regular", "sort_order": 1}
    assert {x["code"] for x in s if x["kind"] == "disabled"} == {"K1-1", "K2-3", "K2-4", "K3-6"}
    assert [x["code"] for x in s if x["kind"] == "ev"] == ["K1-2"]



def test_cameras_sorted_naturally():
    from occupancy.store.repo import natural_key
    names = ["P10", "В'їзд", "P2", "P6-2", "P1", "P13", "P6", "p3"]
    assert sorted(names, key=natural_key) == ["P1", "P2", "p3", "P6", "P6-2", "P10", "P13", "В'їзд"]
