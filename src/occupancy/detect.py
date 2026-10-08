"""Детектор авто: YOLOX (Apache-2.0), без torch. На відеокарті Intel — OpenVINO (GPU), інакше ONNX Runtime на CPU.

Модель — офіційний yolox_s.onnx з релізу YOLOX 0.1.1rc0 (COCO, вхід 640×640, без нормалізації),
див. scripts/fetch_model.py. Детекція — лише на ROI (прямокутник навколо всіх зон камери + поле),
довгий ROI ріжеться на тайли з перекриттям, щоб далекі авто не стискалися до кількох пікселів.
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np

log = logging.getLogger(__name__)

# COCO: car, motorcycle, bus, truck
VEHICLE_CLASSES = {2: "car", 3: "motorcycle", 5: "bus", 7: "truck"}
MAX_TALL = 2.2  # висота/ширина рамки, вище якої «авто» — це стовп, труба чи стіна (крім мотоцикла)
MODEL_VERSION = "yolox_s-0.1.1rc0"


@dataclass(frozen=True)
class Detection:
    x0: float          # рамка в пікселях кадру
    y0: float
    x1: float
    y1: float
    score: float
    cls: str

    @property
    def center(self) -> tuple[float, float]:
        return (self.x0 + self.x1) / 2, (self.y0 + self.y1) / 2


def nms(boxes: np.ndarray, scores: np.ndarray, iou: float, contain: float = 0.7) -> list[int]:
    """Індекси рамок, що лишаються після non-maximum suppression (boxes: N×4 xyxy). Окрім перекриття
    IoU > iou, прибирає рамку, що на contain і більше лежить усередині впевненішої: тайл, який розрізав
    авто, дає ще й «половинку» того самого авто з малим IoU."""
    order = scores.argsort()[::-1]
    keep = []
    area = (boxes[:, 2] - boxes[:, 0]) * (boxes[:, 3] - boxes[:, 1])
    while order.size:
        i = order[0]
        keep.append(int(i))
        xx0 = np.maximum(boxes[i, 0], boxes[order[1:], 0])
        yy0 = np.maximum(boxes[i, 1], boxes[order[1:], 1])
        xx1 = np.minimum(boxes[i, 2], boxes[order[1:], 2])
        yy1 = np.minimum(boxes[i, 3], boxes[order[1:], 3])
        inter = np.clip(xx1 - xx0, 0, None) * np.clip(yy1 - yy0, 0, None)
        ov = inter / (area[i] + area[order[1:]] - inter + 1e-9)
        inside = inter / (area[order[1:]] + 1e-9)
        order = order[1:][(ov <= iou) & (inside < contain)]
    return keep


def tiles(x0: int, y0: int, x1: int, y1: int, size: int, overlap: float = 0.2) -> list[tuple[int, int, int, int]]:
    """Поділ ROI на тайли не довші за ~1.5 входу моделі (з перекриттям), щоб авто не зменшувались надто."""
    w, h = x1 - x0, y1 - y0
    nx = max(1, int(np.ceil(w / (size * 1.5))))
    ny = max(1, int(np.ceil(h / (size * 1.5))))
    tw, th = w / (nx - (nx - 1) * overlap), h / (ny - (ny - 1) * overlap)
    out = []
    for j in range(ny):
        for i in range(nx):
            tx0 = x0 + i * tw * (1 - overlap)
            ty0 = y0 + j * th * (1 - overlap)
            out.append((int(tx0), int(ty0), int(min(x1, tx0 + tw)), int(min(y1, ty0 + th))))
    return out


class _OrtCpu:
    """ONNX Runtime на CPU."""
    device = "CPU"

    def __init__(self, model_path: str, threads: int):
        import onnxruntime as ort  # імпорт тут: API (і тести без моделі) onnxruntime не потребують
        opts = ort.SessionOptions()
        if threads:
            opts.intra_op_num_threads = threads
        self.session = ort.InferenceSession(model_path, opts, providers=["CPUExecutionProvider"])
        self.input = self.session.get_inputs()[0].name
        self.size = int(self.session.get_inputs()[0].shape[2])

    def run(self, blob: np.ndarray) -> np.ndarray:
        return self.session.run(None, {self.input: blob})[0]


class _OpenVinoGpu:
    """OpenVINO на вбудованій відеокарті Intel. Тиха черга (GPU_QUEUE_THROTTLE=LOW): CPU не крутиться в очікуванні
    GPU — на i5-10310U ~5 мс CPU на прохід замість ~50 (і ~800 мс, якби інференс ішов на CPU)."""
    device = "GPU"

    def __init__(self, model_path: str):
        import openvino as ov
        core = ov.Core()
        if not any(d.startswith("GPU") for d in core.available_devices):  # GPU або GPU.0, GPU.1…
            raise RuntimeError("OpenVINO не бачить GPU (немає /dev/dri/renderD128 або рантайму Intel OpenCL)")
        self.model = core.compile_model(model_path, "GPU", {"PERFORMANCE_HINT": "LATENCY",
                                                            "GPU_QUEUE_THROTTLE": "LOW"})
        self.request = self.model.create_infer_request()
        self.size = int(self.model.input(0).get_partial_shape()[2].get_length())
        self.name = core.get_property("GPU", "FULL_DEVICE_NAME")

    def run(self, blob: np.ndarray) -> np.ndarray:
        return self.request.infer({0: blob})[self.model.output(0)]


def make_backend(model_path: str, device: str = "auto", threads: int = 0):
    """device: auto — GPU, якщо доступний, інакше CPU; GPU — лише GPU (помилка, якщо немає); CPU — лише CPU."""
    device = (device or "auto").upper()
    if device in ("AUTO", "GPU"):
        try:
            return _OpenVinoGpu(model_path)
        except Exception as e:  # noqa: BLE001 — будь-яка причина (немає пакета, пристрою, драйвера) = CPU
            if device == "GPU":
                raise
            log.info("detector: GPU unavailable (%s), using CPU", str(e).splitlines()[0][:160])
    return _OrtCpu(model_path, threads)


class YoloxDetector:
    def __init__(self, model_path: str | Path, conf: float = 0.3, iou: float = 0.5, threads: int = 0,
                 device: str = "auto"):
        self.backend = make_backend(str(model_path), device, threads)
        self.device = self.backend.device
        self.size = self.backend.size
        self.conf, self.iou = conf, iou
        self._grid, self._stride = self._grids(self.size)
        self._lock = threading.Lock()  # один інференс за раз: усі ядра віддаємо одному кадру

    @staticmethod
    def _grids(size: int) -> tuple[np.ndarray, np.ndarray]:
        grids, strides = [], []
        for s in (8, 16, 32):
            n = size // s
            xv, yv = np.meshgrid(np.arange(n), np.arange(n))
            grids.append(np.stack((xv, yv), 2).reshape(-1, 2))
            strides.append(np.full((n * n, 1), s))
        return np.concatenate(grids).astype(np.float32), np.concatenate(strides).astype(np.float32)

    def _infer(self, img: np.ndarray) -> np.ndarray:
        """Сирі детекції авто на одному зображенні: N×6 (x0, y0, x1, y1, score, cls) у його пікселях."""
        h, w = img.shape[:2]
        r = min(self.size / h, self.size / w)
        padded = np.full((self.size, self.size, 3), 114, np.uint8)
        padded[:int(h * r), :int(w * r)] = cv2.resize(img, (int(w * r), int(h * r)), interpolation=cv2.INTER_LINEAR)
        blob = padded.transpose(2, 0, 1)[None].astype(np.float32)
        with self._lock:
            out = self.backend.run(blob)[0]
        xy = (out[:, :2] + self._grid) * self._stride
        wh = np.exp(np.clip(out[:, 2:4], None, 10)) * self._stride
        cls_ids = np.array(sorted(VEHICLE_CLASSES))
        cls_scores = out[:, 5 + cls_ids] * out[:, 4:5]
        best = cls_scores.argmax(1)
        score = cls_scores[np.arange(len(out)), best]
        m = score >= self.conf
        if not m.any():
            return np.zeros((0, 6), np.float32)
        boxes = np.concatenate([xy[m] - wh[m] / 2, xy[m] + wh[m] / 2], 1) / r
        return np.concatenate([boxes, score[m, None], cls_ids[best[m], None]], 1)

    def detect(self, frame: np.ndarray, roi: tuple[int, int, int, int] | None = None) -> list[Detection]:
        """Авто на кадрі (лише в межах roi, якщо задано) у пікселях кадру."""
        H, W = frame.shape[:2]
        x0, y0, x1, y1 = roi or (0, 0, W, H)
        parts = []
        tl = tiles(x0, y0, x1, y1, self.size)
        # Як у SAHI: тайли — для дрібних далеких авто, прохід по всьому ROI — для великих, які тайли розрізають.
        # Рамку з тайла, що впирається у внутрішній край тайла, відкидаємо: це шматок авто, ціле дасть
        # сусідній тайл (перекриття) або повний прохід.
        for k, (tx0, ty0, tx1, ty1) in enumerate(([(x0, y0, x1, y1)] if len(tl) > 1 else []) + tl):
            d = self._infer(frame[ty0:ty1, tx0:tx1])
            if not len(d):
                continue
            d[:, [0, 2]] += tx0
            d[:, [1, 3]] += ty0
            if len(tl) > 1 and k > 0:
                e = 3  # px
                cut = (((d[:, 0] <= tx0 + e) & (tx0 > x0)) | ((d[:, 2] >= tx1 - e) & (tx1 < x1))
                       | ((d[:, 1] <= ty0 + e) & (ty0 > y0)) | ((d[:, 3] >= ty1 - e) & (ty1 < y1)))
                d = d[~cut]
            parts.append(d)
        if not parts:
            return []
        d = np.concatenate(parts)
        if y1 < H:
            # низ рамки на нижній межі ROI — авто обрізане ROI: його колеса нижче, поза зонами, а «низ»
            # рамки (footprint) хибний. Обрізане зверху чи збоку лишаємо: колеса видно, footprint правильний.
            d = d[d[:, 3] < y1 - 3]
        d[:, [0, 2]] = d[:, [0, 2]].clip(0, W)
        d[:, [1, 3]] = d[:, [1, 3]].clip(0, H)
        tall = (d[:, 3] - d[:, 1]) > MAX_TALL * (d[:, 2] - d[:, 0])
        d = d[~tall | (d[:, 5] == 3)]
        keep = nms(d[:, :4], d[:, 4], self.iou)  # авто на стику тайлів знайдено двічі
        return [Detection(*map(float, d[i, :5]), VEHICLE_CLASSES[int(d[i, 5])]) for i in keep]
