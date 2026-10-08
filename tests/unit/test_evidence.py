"""Докази по зонах (footprint, cover, призначення, якість), NMS і тайли детектора."""
import numpy as np
import pytest
import yaml
from pathlib import Path

from occupancy.detect import Detection, nms, tiles
from occupancy.evidence import (Zone, ZoneEvidence, ZoneSmoother, clip_to_rect, cover, footprint, roi,
                                smoothstep, stationary, zone_evidence)
from occupancy.zones import polygon_area

CFG = yaml.safe_load((Path(__file__).parents[2] / "configs" / "default.yaml").read_text(encoding="utf-8"))["evidence"]
W, H = 1000, 1000


def box(x0, y0, x1, y1, score=0.9):
    return Detection(x0, y0, x1, y1, score, "car")


def rect_zone(zid, x0, y0, x1, y1, spot=None):
    return Zone(zid, spot or zid, [[x0 / W, y0 / H], [x1 / W, y0 / H], [x1 / W, y1 / H], [x0 / W, y1 / H]])


def test_clip_and_cover():
    sq = [[0, 0], [10, 0], [10, 10], [0, 10]]
    assert polygon_area(clip_to_rect(sq, (5, 5, 20, 20))) == pytest.approx(25)
    assert clip_to_rect(sq, (20, 20, 30, 30)) == []
    l_shape = [[0, 0], [10, 0], [10, 4], [4, 4], [4, 10], [0, 10]]           # увігнутий
    assert polygon_area(clip_to_rect(l_shape, (0, 0, 10, 10))) == pytest.approx(polygon_area(l_shape))
    assert polygon_area(clip_to_rect(l_shape, (5, 5, 10, 10))) == pytest.approx(0, abs=1e-9)
    assert cover(sq, 100, (0, 0, 5, 10)) == pytest.approx(1.0)                 # прямокутник цілком у зоні
    assert cover(sq, 100, (0, 0, 5, 10), of_rect=False) == pytest.approx(0.5)  # частка зони
    assert footprint(box(0, 0, 10, 100), 0.4) == (0, 60, 10, 100)


def test_smoothstep_and_roi():
    assert smoothstep(0.15, 0.45, 0.1) == 0 and smoothstep(0.15, 0.45, 0.5) == 1
    assert smoothstep(0.15, 0.45, 0.3) == pytest.approx(0.5)
    zs = [rect_zone(1, 100, 200, 300, 400), rect_zone(2, 600, 100, 700, 300)]
    assert roi(zs, W, H, 0.05) == (50, 50, 750, 450)
    assert roi([], W, H) is None


def test_car_in_zone_and_empty_zone():
    zs = [rect_zone(1, 0, 500, 200, 700), rect_zone(2, 300, 500, 500, 700)]
    ev = zone_evidence(zs, [box(10, 400, 190, 690)], W, H, 1.0, CFG)   # авто стоїть у зоні 1
    assert ev[1].p == pytest.approx(0.9, abs=0.01) and ev[1].cover > 0.45
    assert ev[2].p == CFG["p_empty"] and ev[2].quality == 1.0


def test_car_in_zone_drawn_longer_than_car():
    # паралельне паркування: місце намальоване з запасом, авто займає лише третину його довжини
    zs = [rect_zone(1, 0, 500, 900, 700)]
    ev = zone_evidence(zs, [box(300, 300, 600, 690)], W, H, 1.0, CFG)
    assert ev[1].p > 0.85


def test_tall_car_body_does_not_occupy_neighbour():
    # кузов високого авто з зони 1 налазить на зону 2 (вище на кадрі), але footprint — лише в зоні 1
    zs = [rect_zone(1, 0, 600, 300, 900), rect_zone(2, 0, 300, 300, 600)]
    ev = zone_evidence(zs, [box(0, 250, 300, 880)], W, H, 1.0, CFG)
    assert ev[1].p > 0.8
    assert ev[2].p == CFG["p_empty"]
    # зону 2 закриває кузов авто із зони 1: «порожньо» там — слабкий доказ
    assert ev[2].occluded > 0.9 and ev[2].quality < 0.1


def test_car_across_two_spots_occupies_both():
    zs = [rect_zone(1, 0, 500, 200, 700), rect_zone(2, 200, 500, 400, 700)]
    ev = zone_evidence(zs, [box(100, 300, 300, 700)], W, H, 1.0, CFG)  # рівно посередині
    assert ev[1].p > 0.5 and ev[2].p > 0.5


def test_car_mostly_in_one_spot_does_not_take_the_other():
    zs = [rect_zone(1, 0, 500, 200, 700), rect_zone(2, 200, 500, 400, 700)]
    ev = zone_evidence(zs, [box(20, 300, 230, 700)], W, H, 1.0, CFG)   # трохи заїхав на зону 2
    assert ev[1].p > 0.8 and ev[2].p == CFG["p_empty"]


def test_small_zone_and_camera_quality():
    tiny = rect_zone(1, 0, 0, 20, 20)
    ev = zone_evidence([tiny], [], W, H, 0.7, CFG)
    assert ev[1].quality == pytest.approx(0.7 * 0.2)


def test_moving_cars_ignored():
    parked, moving = box(100, 100, 200, 200), box(500, 500, 600, 600)
    history = [[box(102, 101, 201, 199), box(400, 500, 500, 600)]]
    assert stationary([parked, moving], history, W, H, 0.03) == [parked]
    assert stationary([parked], [], W, H, 0.03) == []      # нове авто рахується з наступного кадру


def test_smoother_keeps_estimate_when_frame_is_untrusted():
    s = ZoneSmoother(0.4)
    assert s.update({1: ZoneEvidence(0.9, 1)})[1] == 0.9
    assert s.update({1: ZoneEvidence(0.1, 1)})[1] == pytest.approx(0.58)
    assert s.update({1: ZoneEvidence(0.5, 0)})[1] == pytest.approx(0.58)  # кадр без довіри не тягне p̂
    assert s.update({}) == {}                                              # зону видалили з розмітки


def test_nms_drops_duplicates_and_tile_halves():
    b = np.array([[0, 0, 100, 100], [5, 5, 105, 105], [0, 0, 60, 100], [300, 300, 400, 400]], np.float32)
    s = np.array([0.9, 0.8, 0.7, 0.6])
    assert nms(b, s, 0.5) == [0, 3]
    assert nms(np.zeros((0, 4)), np.zeros(0), 0.5) == []


def test_tiles_cover_roi_with_overlap():
    ts = tiles(0, 0, 1920, 600, 640)
    assert len(ts) == 2 and ts[0][0] == 0 and ts[-1][2] == 1920
    assert ts[0][2] > ts[1][0]                      # перекриття
    assert tiles(0, 0, 800, 600, 640) == [(0, 0, 800, 600)]


def test_parked_car_missed_for_a_few_frames_is_still_parked():
    parked = box(100, 100, 200, 200)
    history = [[parked], [], [], []]                         # детектор пропустив авто на трьох кадрах
    assert stationary([parked], history[-CFG["moving_history"]:], W, H, CFG["moving_frac"]) == [parked]



def test_backend_choice_falls_back_to_cpu(monkeypatch):
    import occupancy.detect as d

    class NoGpu:
        def __init__(self, path):
            raise RuntimeError("OpenVINO не бачить GPU")

    class Cpu:
        device = "CPU"

        def __init__(self, path, threads):
            self.threads = threads
    monkeypatch.setattr(d, "_OpenVinoGpu", NoGpu)
    monkeypatch.setattr(d, "_OrtCpu", Cpu)
    assert d.make_backend("m.onnx", "auto", 2).device == "CPU"     # немає GPU — тихо на CPU
    assert d.make_backend("m.onnx", "CPU", 2).threads == 2
    with pytest.raises(RuntimeError):
        d.make_backend("m.onnx", "GPU")                             # явний GPU — без підміни
    monkeypatch.setattr(d, "_OpenVinoGpu", lambda path: type("G", (), {"device": "GPU"})())
    assert d.make_backend("m.onnx", "auto").device == "GPU"
