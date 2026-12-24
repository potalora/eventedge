# Real-Payload Contract Fixtures (`tests/fixtures/real_payloads/`)

Compact, scrubbed wire-format fixtures covering both (a) curated parser edge-case
fixtures and (b) genuine captured live wire payloads across all 16 EventEdge
providers. Replayed offline through the real HTTP/SDK adapters via the lean,
pytest-free `replay.py` harness with live sockets and native `curl_cffi` denied.

All files contain zero API keys, secrets, host paths, emails, or PII. Every file
in `tests/fixtures/real_payloads/` is kept under 50 KiB (and every file in
`tests/fixtures/real_market_tape/` under 250 KiB; repo CI enforces a 500 KiB
ceiling). SHA-256 digests and capture metadata for genuine wire fixtures live in
`manifest.json`.

## Harness & Index

| File | Role |
| --- | --- |
| `manifest.json` | SHA-256, byte size, `observed_at`, provider, and row count index for every genuine captured wire fixture below |
| `replay.py` | Lean pytest-free offline HTTP (`httpx.HTTPTransport.handle_request`) + `yfinance` + virtual-clock replay harness |

## Genuine Captured Wire Fixtures (Indexed in `manifest.json`)

| Fixture | Provider / Endpoint | Key Real-Wire Characteristics |
| --- | --- | --- |
| `alpaca_sip_bars_23_5_paginated.json` | Alpaca SIP `/v2/stocks/bars` | 3-page pagination (`limit=10`, real `next_page_token`), 15 symbols, ET-midnight `2026-12-07T05:00:00Z` timestamps |
| `alpaca_corporate_actions_live.json` | Alpaca `/v1/corporate-actions` | Real `cash_dividends` (payable dates + UUID ids), `forward_splits` (`CRWD 4:1`, `XLE 2:1`), `reverse_splits` (`AGL 1:25`, `WEAT 1:5`) |
| `yfinance_multiindex_ohlcv_vix_actions.json.gz` | Yahoo Finance (`yfinance.download`) | Real MultiIndex `(Price, Ticker)` OHLCV + Dividends/Splits/Capital Gains for `SPY, AAPL, NVDA` and `^VIX` |
| `yfinance_ticker_info_equity_etf.json` | Yahoo Finance (`Ticker.get_info()`) | Real equity (`AAPL`, `LMT`) vs ETF (`SPY`, `DBA`) info dicts |
| `gemini4_generate_content_live.json` | Google AI Studio Gemini 4 `:generateContent` | Real HTTP 200 responses from `gemini-4-neon` and `gemini-4-hydrogen` with `thought: true` parts, `finishReason: STOP`, `usageMetadata` |
| `sec_company_tickers_slice.json` | SEC EDGAR `company_tickers.json` | Real 32-issuer slice (`cik_str`, `ticker`, `title`) incl. `AAPL, LMT, GD, BAH, ACN, OMC, BA, NVDA, CBRL, MDLN` |
| `usaspending_live_dec2026_mixed.json` | USASpending `/api/v2/search/spending_by_award/` | Real Dec 2026 (`2026-11-08..2026-12-08`, >=$50M) 10-award batch (`MDLN`, `GE`, 7 reviewed non-listed, `CHRISTMAN COMPANY, THE`) |
| `usaspending_live_award_detail.json` | USASpending `/api/v2/awards/{id}/` | Real award detail (`CONT_AWD_47PB5227C0001_4740_-NONE-_-NONE-`) where `parent_recipient_uei == recipient_uei` (`LPUNTBN4CNK3`) |
| `cftc_72hh_3qpy_52w.json.gz` | CFTC Socrata `72hh-3qpy.json` | Real 55-week (`2025-11-18..2026-12-01`) disaggregated futures across all 5 `COMMODITY_CODES` (275 rows) |
| `fred_all9_series_18m.json.gz` | FRED `/fred/series/observations` | Real 18-month history (`2025-06-01..2026-12-08`) for all 12 `SERIES_MAP` series with holiday `"."` observations preserved |
| `noaa_ncei_access_2026_apr_may.csv.gz` | NOAA NCEI Access v1 `daily-summaries` | Real 35-day (`2026-04-01..2026-05-05`) daily CSV across all 22 `CORN_BELT_STATIONS` (770 rows, 128 trace `T` flags) |
| `usda_nass_2026_season.json.gz` | USDA NASS QuickStats `api_GET` | Real 2026 season `CORN`, `SOYBEANS`, `WHEAT` condition rows across 10 `AG_STATES` (970 rows) |
| `drought_monitor_52w.json.gz` | USDM `GetDroughtSeverityStatisticsByAreaPercent` | Real 52-week (`2025-11-25..2026-12-01`) camelCase categorical (`statisticFormatID=2`) across all 10 `DEFAULT_AG_STATES` |
| `finnhub_live_earnings_news_peers.json` | Finnhub `/calendar/earnings`, `/company-news`, `/stock/peers` | Real Dec 2026 earnings calendar (40 entries), `AAPL`/`LMT` company news, and peer lists |
| `finra_short_interest_live.json` | FINRA `consolidatedShortInterest` POST | Real `2026-11-13` settlement rows for 15 symbols incl. `AAPL, ACN, BA, BAH, CBRL, CF, DE, GD` |
| `ken_french_3f_5f_live.json.gz` | Ken French 3-Factor & 5-Factor ZIP/CSV | Real `F-F_Research_Data_Factors.csv` and `F-F_Research_Data_5_Factors_2x3.csv` headers, last 24 monthly rows, and annual footers |
| `kalshi_live_markets.json` | Kalshi v2 `/trade-api/v2/markets` | Real open v2 markets slice (incl. MVE cross-category books and pagination `cursor`) |
| `polymarket_live_markets.json` | Polymarket Gamma `/markets` + CLOB `/book` & `/midpoint` | Real Gamma binary markets + live CLOB orderbook & midpoint sample |

## Edge-Case Contract Fixtures

| Fixture | Provider / Format | Key Wire Quirks Covered |
| --- | --- | --- |
| `usaspending_search_mixed.json` | USASpending `/api/v2/search/spending_by_award/` | Mixed listed issuer (`ZFN2JJXBLZT3`), reviewed private contractor (`J7M9HPTGJ1S9`), unverified contractor (`UNVR9999TEST`), naive `Last Modified Date`, nullable `Start Date`/`Description` |
| `usaspending_award_detail_unverified.json` | USASpending `/api/v2/awards/{id}/` | `parent_recipient_name` populated with empty `parent_recipient_uei: ""` |
| `usaspending_search_missing_obligation.json` | USASpending search edge | Null `Award Amount` and `Base Obligation Date` |
| `cftc_72hh_3qpy_all5.json` | CFTC Socrata `72hh-3qpy.json` | `T00:00:00.000` midnight ISO timestamps, numeric string positions (`"92294"`), all 5 `COMMODITY_CODES`, `2026-11-24` -> `2026-12-01` Fri 15:30 ET rollover |
| `cftc_72hh_3qpy_edge_cases.json` | CFTC Socrata edge cases | Underscore/malformed numeric strings, conflicting duplicate `(market, date)`, missing required fields |
| `kalshi_markets_unfiltered.json` | Kalshi v2 `/trade-api/v2/markets` | `KXMVECROSSCATEGORY` `0/0` & `0/100` zero-volume sentinel books (cents + `_dollars`/`_fp`) alongside priced binary `KXFED`/`KXWTI` markets |
| `polymarket_gamma_and_clob.json` | Polymarket Gamma `/markets` + CLOB `/book` & `/midpoint` | Stringified JSON `outcomes`/`outcomePrices`/`clobTokenIds`, reversed `["No","Yes"]`, one-sided/empty books, `/midpoint` 404 fallback |
| `ken_french_factors.csv` | Ken French ZIP/CSV (`F-F_Research_Data_Factors.csv`) | Preamble text, copyright rows, multi-table headers (monthly + annual), blank separator lines |
| `ken_french_factors_sentinel.csv` | Ken French missing-data sentinel | `-99.99` and `-999` missing-data sentinel values in monthly table |
| `finra_short_interest_post.json` | FINRA `consolidatedShortInterest` POST | `settlementDate`, `accountingYearMonthNumber`, `Record-Total`/`Record-Offset`/`Record-Limit`/`Total-Records-On-Page` headers, null `daysToCoverQuantity` fallback |
| `fred_vintage_observations.json` | FRED `/fred/series/observations` | Vintage `realtime_start`/`realtime_end`, `"."` missing values, and out-of-order observations |
| `drought_monitor_categorical.json` | USDM `GetDroughtSeverityStatisticsByAreaPercent` | Camel-case categorical JSON (`statisticFormatID: 2`) across all 10 `DEFAULT_AG_STATES` + cumulative `statisticFormatID: 1` rejection case |
| `noaa_ncei_april_daily.csv` | NOAA NCEI Access `daily-summaries` CSV | All 22 `CORN_BELT_STATIONS`, `TMAX`/`TMIN`/`PRCP`, trace `T`, `-9999` missing, `Q` quality exclusion, April >15 frost event |
| `usda_nass_crop_condition.json` | USDA NASS QuickStats `api_GET` | Weekly `CORN` condition across 10 `AG_STATES` + `(D)` suppressed value edge case |
| `finnhub_earnings_news_peers.json` | Finnhub `/calendar/earnings`, `/company-news`, `/stock/peers` | Numeric EPS surprise with 0 news (`numeric_surprise_only`), `null` `epsActual`/`epsEstimate`, epoch `datetime` news, peer array |
| `ibkr_shortstock_usa_sample.txt` | IBKR FTP `ftp2.interactivebrokers.com/usa.txt` | Exact `#BOF`/`#SYM`/`#EOF` pipe-delimited short-stock borrow feed (`AAPL`, `LMT`, `DE`, `BA`, `NVDA`, `BRK B`/`BF B` share classes, HTB `>5%`, `0`-available, `NA` fee, non-USD `EUR`) |
