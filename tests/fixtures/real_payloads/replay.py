"""Lean, pytest-free offline HTTP/SDK replay harness for genuine captured EventEdge wires.

Mounts once at ``httpx.HTTPTransport.handle_request`` (failing closed on async HTTP,
raw sockets, native ``curl_cffi``, and any unmatched URL), closes the shared
``http_client`` singleton on enter/exit, patches ``yfinance`` cleanly, injects a
virtual monotonic clock/sleep for ``request_policy`` / ``finnhub_source`` / ``llm_utils``,
and sets temporary offline dummy API keys.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import ExitStack
import copy
import csv
from datetime import date, datetime, time as day_time, timedelta, timezone
import ftplib
import gzip
import io
import json
import os
from pathlib import Path
import socket
import tempfile
import threading
import time as _real_time
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

import httpx
import pandas as pd

REAL_PAYLOADS_DIR = Path(__file__).resolve().parent
MARKET_TAPE_DIR = REAL_PAYLOADS_DIR.parent / "real_market_tape"
_ET = ZoneInfo("America/New_York")
_DEFAULT_DUMMY_ENV: dict[str, str] = {
    "ALPACA_API_KEY": "offline-alpaca-key",
    "ALPACA_SECRET_KEY": "offline-alpaca-secret",
    "FINNHUB_API_KEY": "offline-finnhub-key",
    "FRED_API_KEY": "offline-fred-key",
    "USDA_NASS_API_KEY": "offline-usda-key",
    "GEMINI_API_KEY": "offline-gemini-key",
    "GEMINI_BASE_URL": "https://generativelanguage.googleapis.com/v1beta",
    "EVENTEDGE_SEC_USER_AGENT": "EventEdgeOfflineTest/1.0 (offline@example.invalid)",
}
_FIPS_TO_STATE = {
    "19": "IA", "17": "IL", "20": "KS", "31": "NE", "27": "MN",
    "18": "IN", "39": "OH", "46": "SD", "38": "ND", "29": "MO",
}
_CACHE: dict[Path, Any] = {}


def _load_fixture(path: Path) -> Any:
    if path not in _CACHE:
        raw = gzip.decompress(path.read_bytes()) if path.name.endswith(".gz") else path.read_bytes()
        _CACHE[path] = json.loads(raw) if path.name.endswith((".json", ".json.gz")) else raw.decode("utf-8")
    return _CACHE[path]


def _load_market_tape() -> dict[str, dict[str, dict[str, str]]]:
    key = MARKET_TAPE_DIR / "_indexed_tape"
    if key not in _CACHE:
        by_ticker: dict[str, dict[str, dict[str, str]]] = {}
        for name in ("market_tape_1y.csv.gz", "market_tape_1y_part2.csv.gz"):
            text = _load_fixture(MARKET_TAPE_DIR / name)
            for row in csv.DictReader(io.StringIO(text)):
                by_ticker.setdefault(row["ticker"], {})[row["date"]] = row
        _CACHE[key] = by_ticker
    return _CACHE[key]


def load_captured_yfinance_frame(kind: str = "equities") -> pd.DataFrame:
    """Reconstruct the real captured yfinance MultiIndex DataFrame (``equities`` or ``vix``)."""
    spec = _load_fixture(REAL_PAYLOADS_DIR / "yfinance_multiindex_ohlcv_vix_actions.json.gz")[kind]
    cols = pd.MultiIndex.from_tuples([tuple(c) for c in spec["columns"]], names=spec.get("column_names"))
    idx = pd.to_datetime(spec["index"])
    idx.name = spec.get("index_name")
    df = pd.DataFrame(spec["data"], index=idx, columns=cols)
    for col, dtype in zip(cols, spec.get("dtypes", [])):
        try:
            df[col] = df[col].astype(dtype)
        except Exception:
            pass
    return df


class VirtualMonotonicClock:
    """Thread-safe virtual monotonic clock advancing in 0ms wall time on ``sleep(dt)``."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._now = _real_time.monotonic()
        self.slept_seconds = 0.0

    def monotonic(self) -> float:
        with self._lock:
            return self._now

    def sleep(self, seconds: float) -> None:
        dt = float(seconds)
        if dt > 0:
            with self._lock:
                self._now += dt
                self.slept_seconds += dt


class _VirtualTimeModule:
    def __init__(self, clock: VirtualMonotonicClock) -> None:
        self._clock = clock

    def monotonic(self) -> float:
        return self._clock.monotonic()

    def sleep(self, seconds: float) -> None:
        self._clock.sleep(seconds)

    def __getattr__(self, name: str) -> Any:
        return getattr(_real_time, name)


def _parse_usdm_date(text: str) -> str:
    if "/" in text:
        m, d, y = text.split("/")
        return f"{int(y):04d}-{int(m):02d}-{int(d):02d}"
    return text[:10]


def _assert_gemini4_contract(req: httpx.Request, body: dict[str, Any]) -> str:
    path = req.url.path
    assert path.startswith("/v1beta/models/") and path.endswith(":generateContent"), path
    api_key = req.headers.get("x-goog-api-key", "")
    assert isinstance(api_key, str) and api_key.strip(), "missing x-goog-api-key header"
    assert "key" not in req.url.params, "Gemini API key must never be sent in query string"
    gen_cfg = body.get("generationConfig")
    assert isinstance(gen_cfg, dict), "missing generationConfig"
    assert not ({"temperature", "topP", "topK"} & set(gen_cfg)), f"forbidden Gemini 4 params: {sorted(gen_cfg)}"
    max_out = gen_cfg.get("maxOutputTokens")
    assert type(max_out) is int and max_out >= 65535, f"maxOutputTokens must be >= 65535, got {max_out!r}"
    tcfg = gen_cfg.get("thinkingConfig")
    assert isinstance(tcfg, dict), "missing thinkingConfig"
    assert "thinkingBudget" not in tcfg, "forbidden thinkingBudget sent to Gemini 4"
    assert tcfg.get("thinkingLevel") in {"low", "medium", "high", "xhigh"}, f"invalid thinkingLevel: {tcfg!r}"
    return path[len("/v1beta/models/"):-len(":generateContent")]


class RealWireReplay:
    """Context manager mounting offline HTTP/SDK replay for all 16 EventEdge providers."""

    def __init__(
        self,
        *,
        session_date: str | None = None,
        now: datetime | None = None,
        cache_dir: Path | None = None,
        alpaca_paginated: bool = False,
        use_yf_fixture: bool = False,
        ticker_aliases: Mapping[str, str] | None = None,
        gemini_responder: Callable[[str, dict[str, Any]], str] | None = None,
        http_override: Callable[[httpx.Request], httpx.Response | None] | None = None,
        ibkr_borrow_override: Callable[[], str] | None = None,
        extra_env: Mapping[str, str] | None = None,
    ) -> None:
        self.session_date = session_date
        self.now = now
        self._cache_dir = cache_dir
        self.alpaca_paginated = alpaca_paginated
        self.use_yf_fixture = use_yf_fixture
        self.ticker_aliases = dict(ticker_aliases or {})
        self.gemini_responder = gemini_responder
        self.http_override = http_override
        self.ibkr_borrow_override = ibkr_borrow_override
        self.extra_env = dict(extra_env or {})
        self.clock = VirtualMonotonicClock()
        self.requests: list[tuple[str, str]] = []
        self.yfinance_calls: list[dict[str, Any]] = []
        self._stack = ExitStack()
        self._tmp_dir: tempfile.TemporaryDirectory[str] | None = None

    def __enter__(self) -> RealWireReplay:
        from tradingagents.strategies import runtime_deadline
        from tradingagents.strategies.data_sources import http_client, llm_utils
        from tradingagents.strategies.data_sources import (
            cftc_source, drought_monitor_source, enrichment_source, evidence,
            finnhub_source, fred_source, noaa_yearly_source,
            request_policy, usaspending_source, usda_source,
        )
        from tradingagents.strategies.execution import alpaca_daily_bar, price_source
        from tradingagents.strategies.orchestration import data_acquisition
        import yfinance as yf

        http_client.close_http_client()
        request_policy._HISTORY.clear()
        self._stack.callback(http_client.close_http_client)
        self._stack.callback(request_policy._HISTORY.clear)

        if self._cache_dir is None:
            self._tmp_dir = tempfile.TemporaryDirectory(prefix="eventedge-replay-")
            cache_root = Path(self._tmp_dir.name)
            self._stack.callback(self._tmp_dir.cleanup)
        else:
            cache_root = Path(self._cache_dir)
            cache_root.mkdir(parents=True, exist_ok=True)

        env_updates = {**_DEFAULT_DUMMY_ENV, "EVENTEDGE_YFINANCE_CACHE_DIR": str(cache_root), **self.extra_env}
        self._stack.enter_context(patch.dict(os.environ, env_updates, clear=False))

        # Deny raw sockets + native curl_cffi
        def _deny_sock(*_a: Any, **_kw: Any) -> Any:
            raise AssertionError("Live network socket call forbidden during RealWireReplay")

        def _deny_curl(*_a: Any, **_kw: Any) -> Any:
            raise AssertionError("Live native curl_cffi call forbidden during RealWireReplay")

        for target, attr in ((socket.socket, "connect"), (socket.socket, "connect_ex"),
                             (socket, "create_connection"), (socket, "getaddrinfo")):
            self._stack.enter_context(patch.object(target, attr, _deny_sock))
        try:
            import curl_cffi
            self._stack.enter_context(patch.object(curl_cffi.Curl, "perform", _deny_curl))
            self._stack.enter_context(patch.object(curl_cffi.AsyncCurl, "add_handle", _deny_curl))
        except ImportError:
            pass

        # Virtual monotonic clock / 0ms sleep (keeps real PROVIDER_LIMITS intact)
        vtime = _VirtualTimeModule(self.clock)
        for mod in (request_policy, finnhub_source, llm_utils, runtime_deadline, data_acquisition,
                    price_source, drought_monitor_source, cftc_source, enrichment_source,
                    fred_source, noaa_yearly_source, usda_source, usaspending_source):
            if hasattr(mod, "time"):
                self._stack.enter_context(patch.object(mod, "time", vtime))
        self._stack.enter_context(patch.object(alpaca_daily_bar, "clock_time", vtime))

        # Optional deterministic session / acquisition clock patching across by-value imports
        if self.session_date is not None or self.now is not None:
            eff_now = self.now or datetime.combine(
                date.fromisoformat(self.session_date or "2026-12-08"), day_time(17, 0), _ET
            ).astimezone(timezone.utc)
            eff_sess = self.session_date or eff_now.astimezone(_ET).date().isoformat()
            eff_iso = eff_now.isoformat()
            for mod in (evidence, cftc_source, drought_monitor_source, usda_source, usaspending_source):
                self._stack.enter_context(patch.object(mod, "current_session_date", lambda s=eff_sess: s))
            for mod in (evidence, cftc_source, drought_monitor_source, usda_source, enrichment_source):
                if hasattr(mod, "acquisition_time"):
                    self._stack.enter_context(patch.object(mod, "acquisition_time", lambda i=eff_iso: i))
            self._stack.enter_context(patch.object(noaa_yearly_source, "current_vintage_date", lambda s=eff_sess: s))
            self._stack.enter_context(patch.object(noaa_yearly_source, "_now", lambda n=eff_now: n))
            self._stack.enter_context(patch.object(price_source, "_utc_now", lambda n=eff_now: n))

        # Single HTTP mount + fail-closed async HTTP
        self._stack.enter_context(
            patch.object(httpx.HTTPTransport, "handle_request", lambda _transport, req: self._handle_request(req))
        )

        async def _deny_async(_transport: Any, req: httpx.Request) -> httpx.Response:
            raise AssertionError(f"Async HTTP transport forbidden in offline replay: {req.method} {req.url}")

        self._stack.enter_context(patch.object(httpx.AsyncHTTPTransport, "handle_async_request", _deny_async))

        # yfinance SDK boundary
        self._stack.enter_context(patch.object(yf, "download", lambda *a, **kw: self._yf_download(*a, **kw)))
        self._stack.enter_context(patch.object(yf.Ticker, "get_info", lambda ticker_obj, *a, **kw: self._yf_get_info(ticker_obj, *a, **kw)))
        self._stack.enter_context(patch.object(yf.Ticker, "info", property(lambda ticker_obj: self._yf_get_info(ticker_obj))))
        self._stack.enter_context(patch.object(yf.utils, "is_isin", lambda _x: False))

        # IBKR anonymous FTP short-stock borrow boundary (zero live sockets)
        replay = self

        class _OfflineIBKRFTP:
            def __init__(self, *_a: Any, **_kw: Any) -> None:
                self._host = ""

            def connect(self, host: str = "", port: int = 21, timeout: float | None = None) -> str:
                del port, timeout
                assert host == "ftp2.interactivebrokers.com", f"Unexpected FTP host: {host!r}"
                self._host = host
                return "220 offline IBKR FTP"

            def login(self, user: str = "", passwd: str = "") -> str:
                del passwd
                assert user == "shortstock", f"Unexpected FTP user: {user!r}"
                return "230 logged in"

            def set_pasv(self, val: bool) -> None:
                assert val is True

            def retrbinary(self, cmd: str, callback: Callable[[bytes], None], blocksize: int = 8192) -> str:
                assert cmd == "RETR usa.txt", f"Unexpected FTP command: {cmd!r}"
                replay.requests.append(("FTP", f"ftp://{self._host}/usa.txt"))
                raw_text = replay._ibkr_shortstock_payload()
                data = raw_text.encode("utf-8")
                for offset in range(0, len(data), max(1, blocksize)):
                    callback(data[offset : offset + blocksize])
                return "226 Transfer complete"

            def quit(self) -> str:
                return "221 Goodbye"

            def close(self) -> None:
                return None

        self._stack.enter_context(patch.object(ftplib, "FTP", _OfflineIBKRFTP))
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self._stack.close()

    def _json_resp(self, req: httpx.Request, payload: Any, *, status: int = 200, headers: dict[str, str] | None = None) -> httpx.Response:
        body = json.dumps(payload).encode("utf-8")
        hdrs = {"Content-Type": "application/json", "Content-Length": str(len(body)), **(headers or {})}
        return httpx.Response(status, headers=hdrs, content=body, request=req)

    def _bytes_resp(self, req: httpx.Request, body: bytes, *, content_type: str = "application/octet-stream", status: int = 200) -> httpx.Response:
        return httpx.Response(status, headers={"Content-Type": content_type, "Content-Length": str(len(body))}, content=body, request=req)

    def _handle_request(self, req: httpx.Request) -> httpx.Response:
        self.requests.append((req.method.upper(), str(req.url)))
        if self.http_override is not None:
            overridden = self.http_override(req)
            if overridden is not None:
                return overridden

        host, path, params = req.url.host, req.url.path, req.url.params
        if host == "generativelanguage.googleapis.com":
            body = json.loads(req.content.decode("utf-8"))
            model = _assert_gemini4_contract(req, body)
            captured = _load_fixture(REAL_PAYLOADS_DIR / "gemini4_generate_content_live.json")
            entry = captured.get(model) or captured["gemini-4-neon"]
            resp_doc = copy.deepcopy(entry["response"])
            if self.gemini_responder is not None:
                text = self.gemini_responder(model, body)
                parts = resp_doc["candidates"][0]["content"]["parts"]
                thought_parts = [p for p in parts if p.get("thought") is True]
                resp_doc["candidates"][0]["content"]["parts"] = thought_parts + [{"text": text}]
            return self._json_resp(req, resp_doc, status=int(entry["http_status"]))

        if host == "data.alpaca.markets" and path == "/v2/stocks/bars":
            return self._handle_alpaca_bars(req, params)
        if host == "data.alpaca.markets" and path == "/v1/corporate-actions":
            return self._handle_alpaca_corp_actions(req, params)
        if host == "data.sec.gov" and path == "/files/company_tickers.json":
            assert req.headers.get("user-agent", "").strip(), "SEC EDGAR requires User-Agent"
            return self._json_resp(req, _load_fixture(REAL_PAYLOADS_DIR / "sec_company_tickers_slice.json"))
        if host == "api.usaspending.gov" and path.endswith("/search/spending_by_award/"):
            return self._json_resp(req, _load_fixture(REAL_PAYLOADS_DIR / "usaspending_live_dec2026_mixed.json"))
        if host == "api.usaspending.gov" and "/awards/" in path:
            detail = _load_fixture(REAL_PAYLOADS_DIR / "usaspending_live_award_detail.json")
            award_key = path.rstrip("/").split("/awards/", 1)[1]
            if award_key == detail.get("generated_unique_award_id"):
                return self._json_resp(req, detail)
            mixed = _load_fixture(REAL_PAYLOADS_DIR / "usaspending_live_dec2026_mixed.json")
            for row in mixed.get("results", []):
                if row.get("generated_internal_id") == award_key:
                    doc = copy.deepcopy(detail)
                    doc["id"] = row["internal_id"]
                    doc["generated_unique_award_id"] = award_key
                    doc["piid"] = row["Award ID"]
                    doc["recipient"] = {
                        "recipient_hash": row["recipient_id"],
                        "recipient_name": row["Recipient Name"],
                        "recipient_uei": row["Recipient UEI"],
                        "parent_recipient_name": row["Recipient Name"],
                        "parent_recipient_uei": row["Recipient UEI"],
                    }
                    return self._json_resp(req, doc)
            raise AssertionError(f"Unmatched USASpending award detail ID: {award_key!r}")
        if host == "publicreporting.cftc.gov" and path.endswith("/72hh-3qpy.json"):
            rows = _load_fixture(REAL_PAYLOADS_DIR / "cftc_72hh_3qpy_52w.json.gz")
            if self.session_date:
                rows = [r for r in rows if r["report_date_as_yyyy_mm_dd"][:10] <= self.session_date]
            return self._json_resp(req, rows)
        if host == "api.stlouisfed.org" and path == "/fred/series/observations":
            return self._handle_fred(req, params)
        if host == "www.ncei.noaa.gov" and path == "/access/services/data/v1":
            return self._handle_noaa(req, params)
        if host == "quickstats.nass.usda.gov" and path.startswith("/api/api_GET"):
            return self._handle_usda(req, params)
        if host == "usdmdataservices.unl.edu" and "GetDroughtSeverityStatisticsByAreaPercent" in path:
            return self._handle_usdm(req, params)
        if host == "api.finnhub.io":
            return self._handle_finnhub(req, path, params)
        raise AssertionError(f"Unmatched offline HTTP request: {req.method} {req.url}")

    def _handle_alpaca_bars(self, req: httpx.Request, params: httpx.QueryParams) -> httpx.Response:
        start_day = params.get("start", "")[:10]
        end_day = params.get("end", start_day)[:10]
        if self.alpaca_paginated:
            pages = _load_fixture(REAL_PAYLOADS_DIR / "alpaca_sip_bars_23_5_paginated.json")["pages"]
            token = params.get("page_token")
            page = None
            if not token:
                page = pages[0]
            else:
                for idx, prev in enumerate(pages[:-1]):
                    if prev.get("next_page_token") == token:
                        page = pages[idx + 1]
                        break
            if page is None:
                raise AssertionError(f"Unknown Alpaca page_token: {token!r}")
            req_syms = {s.strip() for s in params.get("symbols", "").split(",") if s.strip()}
            filtered_bars = {
                sym: [row for row in rows if not start_day or start_day <= row["t"][:10] <= end_day]
                for sym, rows in page["bars"].items()
                if not req_syms or sym in req_syms
            }
            return self._json_resp(req, {"bars": filtered_bars, "next_page_token": page["next_page_token"]})
        tape = _load_market_tape()
        adj = (params.get("adjustment") or "raw").strip().lower()
        symbols = [s.strip() for s in params.get("symbols", "").split(",") if s.strip()]
        bars: dict[str, list[dict[str, Any]]] = {}
        for sym in symbols:
            src_sym = self.ticker_aliases.get(sym, sym)
            day_map = tape.get(src_sym, {})
            cum_after: dict[str, float] = {}
            if adj in ("split", "dividend"):
                factor = 1.0
                for d_str in sorted(day_map, reverse=True):
                    cum_after[d_str] = factor
                    sp = day_map[d_str].get("split")
                    if sp:
                        factor *= float(sp)
            matched = []
            for d_str in sorted(day_map):
                if start_day <= d_str <= end_day:
                    r = day_map[d_str]
                    raw_o, raw_h, raw_l, raw_c = float(r["o"]), float(r["h"]), float(r["l"]), float(r["c"])
                    if adj == "split":
                        f = cum_after[d_str]
                        o, h, l, c = raw_o / f, raw_h / f, raw_l / f, raw_c / f
                    elif adj == "all":
                        c = float(r["adj_close"])
                        scale = (c / raw_c) if raw_c > 0 else 1.0
                        o, h, l = raw_o * scale, raw_h * scale, raw_l * scale
                    elif adj == "dividend":
                        c = float(r["adj_close"]) * cum_after[d_str]
                        scale = (c / raw_c) if raw_c > 0 else 1.0
                        o, h, l = raw_o * scale, raw_h * scale, raw_l * scale
                    else:
                        o, h, l, c = raw_o, raw_h, raw_l, raw_c
                    matched.append({
                        "t": r["t"], "o": o, "h": h,
                        "l": l, "c": c,
                        "v": int(float(r["v"])), "n": int(float(r["n"])),
                    })
            if matched:
                bars[sym] = matched
        return self._json_resp(req, {"bars": bars, "next_page_token": None})

    def _handle_alpaca_corp_actions(self, req: httpx.Request, params: httpx.QueryParams) -> httpx.Response:
        doc = _load_fixture(MARKET_TAPE_DIR / "corp_actions_1y.json.gz")
        req_syms = {s.strip() for s in params.get("symbols", "").split(",") if s.strip()}
        req_types = {t.strip() for t in params.get("types", "").split(",") if t.strip()}
        start_d, end_d = params.get("start", "0000-01-01"), params.get("end", "9999-12-31")
        out: dict[str, list[dict[str, Any]]] = {}
        type_map = {"cash_dividend": "cash_dividends", "forward_split": "forward_splits", "reverse_split": "reverse_splits"}
        for tkey, plural in type_map.items():
            if req_types and tkey not in req_types:
                continue
            rows = doc["corporate_actions"].get(plural, [])
            out[plural] = [
                r for r in rows
                if (not req_syms or r.get("symbol") in req_syms)
                and start_d <= str(r.get("process_date") or r.get("ex_date") or "") <= end_d
            ]
        return self._json_resp(req, {"corporate_actions": out, "next_page_token": None})

    def _handle_fred(self, req: httpx.Request, params: httpx.QueryParams) -> httpx.Response:
        series_id = params.get("series_id", "")
        all_fred = _load_fixture(REAL_PAYLOADS_DIR / "fred_all9_series_18m.json.gz")
        if series_id not in all_fred:
            raise AssertionError(f"Unmatched FRED series_id: {series_id!r}")
        src = copy.deepcopy(all_fred[series_id])
        obs_start = params.get("observation_start", "0000-01-01")
        rt_start = params.get("realtime_start") or src.get("realtime_start", "1900-01-01")
        rt_end = params.get("realtime_end") or src.get("realtime_end", "9999-12-31")
        obs_end = min(params.get("observation_end", "9999-12-31"), rt_end)
        if self.session_date:
            obs_end = min(obs_end, self.session_date)
        obs = [
            {**o, "realtime_start": rt_start, "realtime_end": rt_end}
            for o in src["observations"]
            if obs_start <= o["date"] <= obs_end
        ]
        src["realtime_start"], src["realtime_end"] = rt_start, rt_end
        src["observations"] = obs
        src["count"] = len(obs)
        return self._json_resp(req, src)

    def _handle_noaa(self, req: httpx.Request, params: httpx.QueryParams) -> httpx.Response:
        text = _load_fixture(REAL_PAYLOADS_DIR / "noaa_ncei_access_2026_apr_may.csv.gz")
        start_d, end_d = params.get("startDate", "0000-01-01"), params.get("endDate", "9999-12-31")
        stations = {s.strip() for s in params.get("stations", "").split(",") if s.strip()}
        reader = csv.reader(io.StringIO(text))
        header = next(reader)
        out = io.StringIO()
        writer = csv.writer(out, quoting=csv.QUOTE_ALL)
        writer.writerow(header)
        for row in reader:
            if row and (not stations or row[0] in stations) and start_d <= row[1] <= end_d:
                writer.writerow(row)
        return self._bytes_resp(req, out.getvalue().encode("utf-8"), content_type="text/csv")

    def _handle_usda(self, req: httpx.Request, params: httpx.QueryParams) -> httpx.Response:
        comm = params.get("commodity_desc", "").upper()
        all_usda = _load_fixture(REAL_PAYLOADS_DIR / "usda_nass_2026_season.json.gz")
        if comm not in all_usda:
            raise AssertionError(f"Unmatched USDA commodity_desc: {comm!r}")
        rows = all_usda[comm]["data"]
        year = params.get("year")
        states = set(params.get_list("state_alpha"))
        filtered = [
            r for r in rows
            if (not year or str(r.get("year")) == str(year))
            and (not states or r.get("state_alpha") in states)
            and (not self.session_date or str(r.get("week_ending", "")) <= self.session_date)
        ]
        return self._json_resp(req, {"data": filtered})

    def _handle_usdm(self, req: httpx.Request, params: httpx.QueryParams) -> httpx.Response:
        rows = _load_fixture(REAL_PAYLOADS_DIR / "drought_monitor_52w.json.gz")
        wanted_states = {_FIPS_TO_STATE.get(code.strip(), code.strip()) for code in params.get("aoi", "").split(",") if code.strip()}
        start_d = _parse_usdm_date(params.get("startdate", "0000-01-01"))
        end_d = _parse_usdm_date(params.get("enddate", "9999-12-31"))
        filtered = [
            r for r in rows
            if (not wanted_states or r.get("stateAbbreviation") in wanted_states)
            and start_d <= str(r.get("mapDate", ""))[:10] <= end_d
        ]
        return self._json_resp(req, filtered)

    def _handle_finnhub(self, req: httpx.Request, path: str, params: httpx.QueryParams) -> httpx.Response:
        fh = _load_fixture(REAL_PAYLOADS_DIR / "finnhub_live_earnings_news_peers.json")
        if path.endswith("/calendar/earnings"):
            return self._json_resp(req, fh["earnings_calendar"])
        if path.endswith("/company-news"):
            return self._json_resp(req, fh["company_news"].get(params.get("symbol", ""), []))
        if path.endswith("/stock/peers"):
            sym = params.get("symbol", "")
            return self._json_resp(req, fh["stock_peers"].get(sym, [sym] if sym else []))
        if path.endswith("/stock/profile2"):
            from tradingagents.strategies.data_sources.enrichment_source import KNOWN_ETF_SYMBOLS

            sym = params.get("symbol", "").strip().upper()
            if not sym or sym in KNOWN_ETF_SYMBOLS:
                return self._json_resp(req, {})
            infos = _load_fixture(REAL_PAYLOADS_DIR / "yfinance_ticker_info_equity_etf.json")
            src_sym = self.ticker_aliases.get(sym, sym)
            info = infos.get(src_sym)
            if info is not None:
                if str(info.get("quoteType", "")).upper() == "ETF":
                    return self._json_resp(req, {})
                cap = info.get("marketCap")
                return self._json_resp(req, {
                    "ticker": sym,
                    "name": info.get("shortName") or f"{sym} Corp",
                    "finnhubIndustry": info.get("industry") or info.get("sector") or "Industrials",
                    "marketCapitalization": round(float(cap) / 1_000_000.0, 2) if cap else 10000.0,
                })
            return self._json_resp(req, {
                "ticker": sym,
                "name": f"{sym} Corporation",
                "finnhubIndustry": "Industrials",
                "marketCapitalization": 50000.0,
            })
        raise AssertionError(f"Unmatched Finnhub path: {path}")

    def _yf_download(self, tickers: Any, **kwargs: Any) -> pd.DataFrame:
        req_list = [tickers] if isinstance(tickers, str) else list(tickers)
        self.yfinance_calls.append({"tickers": req_list, **{k: v for k, v in kwargs.items() if k in ("start", "end", "auto_adjust", "actions")}})
        start_s = str(kwargs.get("start") or "0000-01-01")[:10]
        end_s = str(kwargs.get("end") or "9999-12-31")[:10]
        if self.use_yf_fixture:
            df = load_captured_yfinance_frame("vix" if req_list == ["^VIX"] else "equities")
            mask = (df.index >= pd.Timestamp(start_s)) & (df.index < pd.Timestamp(end_s))
            df = df.loc[mask]
            keep = [c for c in df.columns if c[1] in req_list]
            return df[keep].copy()

        tape = _load_market_tape()
        auto_adj = bool(kwargs.get("auto_adjust", False))
        include_actions = bool(kwargs.get("actions", False))
        fields = ["Open", "High", "Low", "Close", "Volume"]
        if not auto_adj:
            fields.append("Adj Close")
        if include_actions:
            fields.extend(["Dividends", "Stock Splits"])

        all_dates: set[str] = set()
        per_tk: dict[str, dict[str, dict[str, str]]] = {}
        for tk in req_list:
            src_tk = self.ticker_aliases.get(tk, tk)
            if src_tk in tape:
                rows = {d: r for d, r in tape[src_tk].items() if start_s <= d < end_s}
                per_tk[tk] = rows
                all_dates.update(rows)
        if not all_dates:
            return pd.DataFrame()
        sorted_dates = sorted(all_dates)
        idx = pd.to_datetime(sorted_dates)
        idx.name = "Date"
        data: dict[tuple[str, str], list[float]] = {}
        for field in fields:
            for tk in req_list:
                rows = per_tk.get(tk, {})
                col_vals: list[float] = []
                for d in sorted_dates:
                    r = rows.get(d)
                    if r is None:
                        col_vals.append(float("nan"))
                    elif field == "Open":
                        col_vals.append(float(r["o"]))
                    elif field == "High":
                        col_vals.append(float(r["h"]))
                    elif field == "Low":
                        col_vals.append(float(r["l"]))
                    elif field == "Close":
                        col_vals.append(float(r["adj_close"]) if auto_adj else float(r["c"]))
                    elif field == "Adj Close":
                        col_vals.append(float(r["adj_close"]))
                    elif field == "Volume":
                        col_vals.append(float(r["v"]))
                    elif field == "Dividends":
                        col_vals.append(float(r["div"]) if r["div"] else 0.0)
                    elif field == "Stock Splits":
                        col_vals.append(float(r["split"]) if r["split"] else 0.0)
                data[(field, tk)] = col_vals
        df = pd.DataFrame(data, index=idx)
        df.columns = pd.MultiIndex.from_tuples(df.columns, names=["Price", "Ticker"])
        return df

    def _ibkr_shortstock_payload(self) -> str:
        if self.ibkr_borrow_override is not None:
            return self.ibkr_borrow_override()
        raw = _load_fixture(REAL_PAYLOADS_DIR / "ibkr_shortstock_usa_sample.txt")
        eff_now = self.now
        if eff_now is None and self.session_date is not None:
            eff_now = datetime.combine(
                date.fromisoformat(self.session_date), day_time(17, 0), _ET
            ).astimezone(timezone.utc)
        if eff_now is None:
            eff_now = datetime.now(timezone.utc)
        et_now = eff_now.astimezone(_ET)
        lines = raw.splitlines()
        if lines and lines[0].startswith("#BOF|"):
            lines[0] = f"#BOF|{et_now:%Y.%m.%d}|{et_now:%H:%M:%S}"
        return "\n".join(lines) + "\n"

    def _yf_get_info(self, ticker_obj: Any, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        sym = getattr(ticker_obj, "ticker", "")
        infos = _load_fixture(REAL_PAYLOADS_DIR / "yfinance_ticker_info_equity_etf.json")
        if sym in infos:
            return copy.deepcopy(infos[sym])
        src_sym = self.ticker_aliases.get(sym)
        if src_sym and src_sym in infos:
            out = copy.deepcopy(infos[src_sym])
            out["symbol"] = sym
            return out
        raise KeyError(f"Unmatched yfinance Ticker.get_info symbol: {sym!r}")
