# Long-Haul Soak & Invariant Testing (`tests/long_haul`)

Offline, deterministic, zero-new-dependency simulation infrastructure that exercises the real EventEdge daily pipeline across full 1-year (252+ XNYS session) horizons.

## What It Exercises

- **Real production code**: `DailyRunner`, `SessionExecutor`, `PortfolioLedger`, `GenerationDB` (SQLite v3 WAL), `GenerationManager` (`run_history` rollover past 100 sessions), `LLMAnalyzer`, `PortfolioCommittee`, `operational_report`, and downstream CLI commands (`status`, `report`, `audit`, `ablate --dry-run`, `prediction-lab`).
- **Boundary-only virtual adapters**:
  - `virtual_exchange.py`: real `exchange_calendars` (`XNYS`) calendar spanning holidays, 13:00 ET half-days, DST flips, growing-season boundaries, and 2026->2027 year rollover; multi-regime OHLCV (rally, VIX>25 drawdown + flash dips hitting resting stops, >5% open-gap chase triggers, 2:1 splits, ex->pay cash dividends); realistic payloads for all 5 active strategies; deterministic Gemini 4 `httpx.MockTransport` exercising thought-part filtering, structured JSON, and HTTP 503 retries.
  - `faults.py`: declarative fault schedule (Tier-2 single-source outage + recovery, HTTP 429 rate-limit burst, mid-P0 crash rollback atomicity + clean retry, byte-identical idempotent replay of SQLite + `-wal`, post-close `cutoff-late` carry-forward, and candidate-only missing-bar quarantine).
  - `oracle.py`: every-session exact-`Decimal` conservation (`cash + holdings + receivables == net_equity`), lot/fill/stop/7-day cooldown checks, `PRAGMA quick_check` / `foreign_key_check`, and `normalized_db_state_hash()` for counterfactual future-mutation causality proofs.

## Running Locally

### Fast PR suite (unmarked, runs in standard CI)

```bash
uv run --offline --with pytest python -m pytest -q tests/test_long_haul_soak.py -m 'not soak'
```

### Full 252-session soak suite (`@pytest.mark.soak`)

```bash
uv run --offline --with pytest python -m pytest -q tests/test_long_haul_soak.py -m soak
```

Override seed or session count via environment variables:

```bash
EVENTEDGE_SOAK_SEED=42 EVENTEDGE_SOAK_SESSIONS=252 \
  uv run --offline --with pytest python -m pytest -q tests/test_long_haul_soak.py -m soak
```

### Pre-cutover CLI gate (pairs with `scripts/dress_rehearsal.py --json`)

```bash
uv run --offline python -m tests.long_haul --sessions 252 --seed 2026 --layout both --json
```

Exits `0` on pass and `1` on any invariant violation or downstream CLI failure.
