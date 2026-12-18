"""CLI entrypoint for offline long-haul soak gates.

Usage:
    python -m tests.long_haul --sessions 252 --seed 2026 --layout matrix --json
    python -m tests.long_haul --sessions 252 --seed 2026 --layout both --json  # compat alias for matrix
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from datetime import date
import json
import logging
from pathlib import Path
import shutil
import sys
import tempfile
import time
from typing import Any

from . import (
    DEFAULT_START_DATE,
    SoakConfig,
    SyntheticMarket,
    run_pipeline_closure,
    run_soak,
    verify_matrix_size_tier_health,
)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m tests.long_haul",
        description="Offline deterministic EventEdge long-haul soak & invariant gate",
    )
    parser.add_argument("--sessions", type=int, default=252, help="Number of XNYS sessions to run (default: 252)")
    parser.add_argument("--seed", type=int, default=2026, help="Deterministic RNG seed (default: 2026)")
    parser.add_argument(
        "--layout",
        choices=("matrix", "both"),
        default="matrix",
        help="Cohort layout to simulate ('both' kept as compatibility alias for 'matrix', default: matrix)",
    )
    parser.add_argument(
        "--start-date",
        default=DEFAULT_START_DATE.isoformat(),
        help=f"First XNYS session date YYYY-MM-DD (default: {DEFAULT_START_DATE.isoformat()})",
    )
    parser.add_argument("--use-llm", action="store_true", help="Enable deterministic Gemini 4 HTTP stub")
    parser.add_argument("--skip-closure", action="store_true", help="Skip downstream CLI closure checks")
    parser.add_argument("--tmp-dir", default=None, help="Base temporary directory")
    parser.add_argument("--keep-tmp", action="store_true", help="Retain temporary workspace after completion")
    parser.add_argument("--json", action="store_true", help="Emit strict JSON report to stdout")
    args = parser.parse_args(argv)

    if args.sessions <= 0:
        parser.error("--sessions must be > 0")
    if args.json:
        logging.getLogger("tradingagents").setLevel(logging.ERROR)

    start_dt = date.fromisoformat(args.start_date)
    # Keep --layout both as a clean compatibility alias running canonical matrix.
    layouts = ("matrix",)

    tmp_base = Path(args.tmp_dir).resolve() if args.tmp_dir else Path(tempfile.gettempdir()).resolve()
    tmp_base.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="eventedge-soak-", dir=str(tmp_base)))

    t0 = time.monotonic()
    failures: list[str] = []
    runs: dict[str, dict[str, Any]] = {}
    closures: dict[str, dict[str, Any]] = {}

    try:
        # Share one generated SyntheticMarket across layouts so matrix vs isolated compare identically
        market = SyntheticMarket.generate(
            seed=args.seed,
            session_count=args.sessions,
            start_date=start_dt,
        )
        last_session = market.sessions[-1].isoformat()

        for layout in layouts:
            run_dir = work / layout
            report = run_soak(
                run_dir,
                SoakConfig(
                    seed=args.seed,
                    sessions=args.sessions,
                    layout=layout,
                    use_llm=bool(args.use_llm),
                    start_date=start_dt,
                ),
                market=market,
            )
            runs[layout] = report.to_dict()
            if not report.ok:
                failures.append(
                    f"{layout}: {len(report.violations)} invariant violation(s), quick_check={report.quick_check!r}"
                )
            failures.extend(verify_matrix_size_tier_health(report))
            if not args.skip_closure:
                closure = run_pipeline_closure(
                    run_dir,
                    Path(report.db_path),
                    report.gen_id,
                    last_session=last_session,
                    expected_sessions=args.sessions,
                )
                closures[layout] = closure
                if not closure["ok"]:
                    failures.extend(f"{layout} closure: {msg}" for msg in closure["failures"])
    finally:
        if not args.keep_tmp:
            shutil.rmtree(work, ignore_errors=True)

    result = {
        "ok": not failures,
        "seed": args.seed,
        "sessions": args.sessions,
        "start_date": start_dt.isoformat(),
        "layout": args.layout,
        "use_llm": bool(args.use_llm),
        "elapsed_s": round(time.monotonic() - t0, 3),
        "runs": runs,
        "closures": closures,
        "failures": failures,
    }

    if args.json:
        print(json.dumps(result, sort_keys=True, indent=2))
    else:
        status = "PASS" if result["ok"] else "FAIL"
        parts = [
            f"{ly}(fills={runs[ly]['total_fills']}, shorts={runs[ly]['short_fills']}, "
            f"borrows={runs[ly]['borrow_accruals']}, stops={runs[ly]['stop_fills']}, "
            f"divs={runs[ly]['dividends_paid']}, splits={runs[ly]['splits_applied']}, "
            f"p50={runs[ly]['p50_session_ms']}ms, {runs[ly]['elapsed_s']}s)"
            for ly in layouts
        ]
        print(f"Long-haul soak {status} [{args.sessions} sessions, seed={args.seed}, {result['elapsed_s']}s]: " + "; ".join(parts))
        for item in failures:
            print(f"  - {item}", file=sys.stderr)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
