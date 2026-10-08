"""Завантажити ваги детектора авто: YOLOX-s (Apache-2.0), офіційний ONNX з релізу YOLOX 0.1.1rc0.

    python scripts/fetch_model.py            # -> models/yolox_s.onnx (35.9 МБ), з перевіркою SHA-256
"""
from __future__ import annotations

import hashlib
import sys
import urllib.request
from pathlib import Path

URL = "https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/yolox_s.onnx"
SHA256 = "c5c2d13e59ae883e6af3b45daea64af4833a4951c92d116ec270d9ddbe998063"
DEST = Path(__file__).resolve().parents[1] / "models" / "yolox_s.onnx"


def sha256(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> None:
    if DEST.exists() and sha256(DEST) == SHA256:
        print(f"{DEST} вже є")
        return
    DEST.parent.mkdir(parents=True, exist_ok=True)
    tmp = DEST.with_suffix(".part")
    print(f"завантаження {URL}")
    urllib.request.urlretrieve(URL, tmp)
    if sha256(tmp) != SHA256:
        tmp.unlink()
        sys.exit("контрольна сума не збігається — файл пошкоджено або підмінено")
    tmp.replace(DEST)
    print(f"{DEST} готово")


if __name__ == "__main__":
    main()
