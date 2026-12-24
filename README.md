# EventEdge

An autonomous event-driven paper-trading research system running 5 active strategies across a 16-book `matrix` layout (4 time horizons × 4 portfolio sizes: `$5k`, `$10k`, `$50k`, `$100k`). This is a personal research project.

## What it does

Strategies screen macro, agricultural, federal contract, earnings, and supply-chain events at the market close. An LLM portfolio committee synthesizes one horizon-level decision per time horizon (4 calls per session), and a deterministic `PortfolioPolicy` sizes and stages next-session-open orders across the 16 scenario books (`$5k`/`$10k` strictly long-only via `SIZE_PROFILES.short_eligible=False`; `$50k`/`$100k` short-eligible using live IBKR short-stock borrow rates in `config/profiles/gemini4-clean.json`, while `RiskGateSettings.long_only=True` remains the fail-closed Python default).

<p align="center">
  <img src="assets/autoresearch.svg" style="width: 100%; height: auto;">
</p>

## Strategy coverage

EventEdge enables 5 event-driven strategies defined in `ACTIVE_STRATEGIES` (`tradingagents/strategies/config.py`):

- **`earnings_call`**: Earnings calendar surprises and news/estimate clustering, prioritized deterministically by EPS surprise magnitude, liquidity/market cap, recency, and symbol hash (never alphabetically). Valid numeric EPS surprises are retained even when news count is zero (`numeric_surprise_only`).
- **`supply_chain`**: Company news and peer spillover hypotheses across a configurable 25-bellwether universe (`DEFAULT_SUPPLY_CHAIN_UNIVERSE`).
- **`govt_contracts`**: New federal contract awards from USASpending, attributed strictly through a hash-pinned 12-character UEI crosswalk (`config/govt_contracts_uei_crosswalk.json`). Unresolved or substring-only matches remain `journal_only`.
- **`weather_ag`**: NOAA daily weather anomalies (22 primary Corn Belt ASOS stations, active April–September and explicitly `off_season_skipped` October–March), USDA NASS crop conditions, and US Drought Monitor severity across all 16 `weather_ag` tickers (`AG_TICKERS_FULL`).
- **`commodity_macro`**: CFTC Commitments of Traders (COT) positioning extremes and FRED macro regime alignment.

## Data sources

EventEdge runs a **Zero-Yahoo live architecture** over a single shared in-process `httpx.Client` (`tradingagents/strategies/data_sources/http_client.py`, `tradingagents/strategies/_io.py`, `tradingagents/strategies/data_sources/registry.py`):

- **Tier-1 accounting & execution (fail-closed):**
  - **Alpaca SIP (`alpaca_sip`)**: Primary raw daily bars (`feed=sip`, `adjustment=raw`), requiring session close + 15 minutes and validating symbol, session timestamp, pagination, OHLC, finite volume, and positive trade count. Zero-activity, invalid, or missing bars fail closed with no fallback.
  - **Alpaca Corporate Actions v1 & SIP Total-Return Benchmarks (`AlpacaCorporateActionsSource`)**: Splits and USD cash dividends via Alpaca `/v1/corporate-actions`, plus same-vintage `adjustment="all"` SIP benchmark total-return closes (`SPY`, `BIL`, `VTI`, `VT`) chained cleanly across skipped sessions.
- **Tier-2 strategy sources (per-strategy circuit breakers):**
  - **Finnhub (`finnhub`)**: Earnings calendar, company news, and company peers under bounded rate-limit/retry policy.
  - **Alpaca SIP Research History**: Split-adjusted close history for the 19 core live tickers (`SPY`, `SHY`, `TLT`, plus all 16 `weather_ag` tickers in `AG_TICKERS_FULL`) and 61-session candidate volatility history.
  - **USASpending (`usaspending`)**: Federal `new_awards_only` obligations and recipient UEIs (up to `300` award detail lookups per session).
  - **NOAA (`noaa`)**: NCEI Access v1 daily summaries (`TMAX`, `TMIN`, `PRCP`) for 22 Corn Belt ASOS stations during the April–September growing season.
  - **USDA NASS (`usda`)**: Weekly crop condition progress across corn, soybeans, and wheat.
  - **US Drought Monitor (`drought_monitor`)**: State-level categorical drought severity.
  - **CFTC COT (`cftc`)**: Commitments of Traders Disaggregated Futures Only positioning via CFTC's official public Socrata Open Data API (`publicreporting.cftc.gov/resource/72hh-3qpy.json`, zero API key) with report-date freshness validation.
  - **FRED (`fred`)**: Macro time series (`VIXCLS`, credit spreads, yield curve) with vintage awareness over the shared `httpx.Client` under bounded timeouts and chunk-level wall-clock deadlines.
- **Tier-2 optional enrichment (`EnrichmentSource`) & short-stock borrow (`IBKRBorrowSource`):**
  - **Finnhub Profiles + Static ETF Map (`enrichment`)**: Direct Finnhub `/stock/profile2` company metadata (sector, USD market cap) and zero-HTTP static ETF profiles (`SPY`, `BIL`, `GLD`, `SLV`, `DBA`, etc.).
  - **Interactive Brokers Short-Stock Borrow Feed (`ibkr_borrow`)**: Anonymous stdlib `ftplib.FTP` snapshot from `ftp2.interactivebrokers.com/usa.txt` (user `shortstock`, zero API key, strict `#BOF` freshness + `#EOF` exact row-count validation + 16 MiB cap). Cached at most once per session for `$50k`/`$100k` short eligibility (`borrow_cost_reject_above: 0.05` and `available > 0`, rejecting HTB/unshortable candidates before staging so they never consume `max_positions` slots) and TX 1 open-short ACT/365 borrow accrual. `$5k`/`$10k` books remain strictly long-only (`0` FTP calls); an IBKR FTP outage degrades gracefully (new shorts reject `borrow_unavailable`, existing open shorts accrue the conservative `0.30` fallback rate, and all long trades/exits/stops run unaffected).

## Models and transport

EventEdge uses direct Google AI Studio Gemini 4 API transport (authenticating via `GEMINI_API_KEY` with `GOOGLE_API_KEY` fallback, profile `config/profiles/gemini4-clean.json`) over the shared in-process `httpx.Client` (`tradingagents/strategies/data_sources/http_client.py`) with bounded retries and strict `finishReason == STOP` / thought-part validation:

- **`gemini-4-neon` (`high` thinking level)**: Unstructured thesis analysis and 1-call-per-horizon portfolio committee synthesis (`PortfolioCommittee.synthesize_horizon()`, 4 committee calls per session).
- **`gemini-4-hydrogen` (`high` thinking level)**: Bounded structured assessments for `commodity_macro` and `weather_ag`.

Model roles, effort levels, and strategy/risk parameters are frozen per generation via `GenerationConfig` (`tradingagents/strategies/config.py`). Production automated learning is disabled.

## Storage, execution, and fault isolation

- **Unified SQLite storage:** Each generation stores all authoritative state in a single WAL-mode `generation.sqlite3` (`tradingagents/strategies/state/generation_db.py`), with 29 tables (12 shared + 17 cohort) + 1 `accounting_state` VIEW across shared once-per-session tables (`signals`, `marks`, `corporate_actions`, `outcomes`, `candidate_input_issues`, `skipped_events`, etc.) and cohort-scoped tables indexed by `cohort_id`. Readers snapshot state safely via `sqlite3.Connection.backup()`.
- **Atomic 2-TX daily pipeline:** `DailyRunner` (`tradingagents/strategies/orchestration/daily_pipeline.py`) commits cross-cohort Tier-1 P0 execution atomically in TX 1 (`BEGIN IMMEDIATE`), runs Phases 2–4A DB-read-only, and commits all 12 staging tables (including `staging_runs`) atomically in TX 2 (or commits deterministic protective exits & resting stops via the Protective-Exit Fallback TX without writing `staging_runs` on Tier-2 outages, keeping the session retryable).
- **Tier-1 vs. Tier-2 fault isolation:** Tier-1 accounting/execution (`SessionExecutor`, `alpaca_sip`, `AlpacaCorporateActionsSource`) fails closed on missing or inconsistent evidence. Tier-2 research/enrichment failures trigger per-strategy circuit breakers (`evaluate_strategy_circuit_breaker()`), marking only affected strategies `unavailable` without aborting sibling strategies or invalidating portfolio accounting.
- **T+1 execution and open trimming:** Close-observed signals stage intents for the next exact XNYS session open. Prior exits and open-gap stops settle before new entries. If a T+1 open fill price (including 10 bps adverse slippage) exceeds allowed notional while the adverse overnight gap is within `max_open_chase_pct` (5%), `ExecutionBridge` deterministically trims `fill_qty` down to the allowed notional (rejecting if `fill_qty < 1` or adverse gap > 5%).
- **Single portable CLI & in-process reporting:** `python -m tradingagents.cli` (or installed `eventedge`) runs daily cohorts in-process under one non-blocking `fcntl.flock` (`data/eventedge.lock`), loads only the 8 allowlisted secret keys from `.env`, emits rotating logs to `data/logs/eventedge.log`, and writes deterministic `docs/reports/{session}-{gen_id}-operational-report.{json,md}` directly from `generation.sqlite3`.
- **Forward-test protocol:** The primary portfolio is `horizon_3m_size_100k` ($100k, 3-month horizon); the remaining 15 books are dependent sensitivity scenarios. The [forward-test protocol](docs/research/2026-10-09-forward-test-protocol.md) fixes 30/60/90-session diagnostic readouts and requires at least 252 valid out-of-sample returns against `SPY` (with `VTI`, `VT`, and `BIL` comparisons) before any strong alpha claim.

<p align="center">
  <img src="assets/daily-cycle.svg" style="width: 100%; height: auto;">
</p>

## Setup and operations

```bash
git clone <this repo>
cd <repo>
pip install .            # or pip install -e . for development
cp .env.example .env     # configure the 8 secret keys (Gemini, Alpaca SIP, Finnhub, FRED, USDA)
```

Key operational commands (via `python -m tradingagents.cli` or installed `eventedge`):

```bash
# Start a new generation from a frozen GenerationConfig profile
python -m tradingagents.cli start "description of what changed" \
  --config-file config/profiles/gemini4-clean.json

# Run the daily cycle in-process for active generation(s)
# (exits 0 with zero stdout on clean/degraded completion, holidays, or pre-close)
python -m tradingagents.cli run --repo-root /path/to/repo
python -m tradingagents.cli run --repo-root /path/to/repo --date 2026-07-31

# Read-only status from generation.sqlite3 (deterministic --json with zero volatile timestamps)
python -m tradingagents.cli status --repo-root /path/to/repo --json

# Read-only re-render of docs/reports/{session}-{gen_id}-operational-report.{json,md}
python -m tradingagents.cli report --repo-root /path/to/repo --date 2026-07-31

# Check credentials and Tier-2 source availability (read-only), or run live source-drift probes
python -m tradingagents.cli check-sources --repo-root /path/to/repo
python -m tradingagents.cli check-sources --repo-root /path/to/repo --probe-live --include-gemini

# Retire a generation while preserving generation.sqlite3
python -m tradingagents.cli retire gen_007 --repo-root /path/to/repo --reason "superseded"

# Isolated 2-session pre-cutover dress rehearsal (zero writes to live state)
python scripts/dress_rehearsal.py --repo-root /path/to/repo --json
```

Portable systemd units (`deploy/systemd/trade.service`, `deploy/systemd/trade.timer`, and `deploy/systemd/install.sh`) schedule weekdays at `18:00 America/New_York` via `@REPO_ROOT@` / `@RUN_USER@` templating.
