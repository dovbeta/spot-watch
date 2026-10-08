"""Генератор SVG-схеми двору (сама схема — occupancy/scheme.py, її ж віддає портал).

    python scripts/gen_parking_scheme.py                          # -> parking_scheme.svg
    python scripts/gen_parking_scheme.py parking_demo.svg --demo  # випадкові стани + легенда
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))  # працює й без pip install -e .
from occupancy.scheme import Scheme  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('output', nargs='?', default='parking_scheme.svg')
    ap.add_argument('--demo', action='store_true', help='випадкові стани місць і легенда')
    ap.add_argument('--seed', type=int, default=7, help='зерно для --demo')
    args = ap.parse_args()
    Path(args.output).write_text(Scheme(args.demo, args.seed).build(), encoding='utf-8')
    print(f'{args.output} written')


if __name__ == '__main__':
    main()
