# Real-Payload Contract Fixtures (`tests/fixtures/real_payloads/`)

Compact, anonymized wire-format fixtures mirroring live provider schemas and
edge quirks observed across EventEdge data sources. Replayed offline through the
real parsers in `tests/test_real_payload_contracts.py` with only the HTTP
boundary mocked (`httpx_request`) and live sockets denied.

All files contain zero API keys, secrets, or PII, and every file is kept well
under 50 KiB (repo CI fails > 500 KiB).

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
