"""Run Stock Radar's scripted E3 acceptance scenario offline."""

import argparse
from pathlib import Path
import sys
from tempfile import gettempdir
from uuid import uuid4

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [
    str(PROJECT_ROOT / "src"),
    str(PROJECT_ROOT / "tests" / "agents"),
]

from stock_radar.__main__ import main as stock_radar_main


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", nargs="?", type=Path)
    args = parser.parse_args()
    output = args.output or Path(gettempdir()) / f"stock-radar-hw5-run-{uuid4().hex}.json"
    result = stock_radar_main(
        [
            "E3",
            "--scenario",
            "stock_radar_scenario:accept",
            "--mode",
            "fixture",
            "--export",
            str(output),
        ]
    )
    print(f"Audit written to: {output}")
    return result


if __name__ == "__main__":
    raise SystemExit(main())
