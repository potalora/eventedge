"""Offline tests for `eventedge check-sources --probe-live` and `probe_live_sources()`."""

from __future__ import annotations

import ast
from datetime import date, datetime, time as day_time, timedelta
import json
import os
from pathlib import Path
import socket
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pandas as pd
import pytest

from tradingagents import cli
from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.data_sources import http_client
from tradingagents.strategies.data_sources.cftc_source import (
    COMMODITY_CODES,
    _report_freshness_scope,
)
from tradingagents.strategies.data_sources.drought_monitor_source import (
    DEFAULT_AG_STATES,
    _published_observation_start,
)
from tradingagents.strategies.data_sources.evidence import (
    acquisition_time,
    current_session_date,
)
from tradingagents.strategies.orchestration.data_acquisition import probe_live_sources
from tradingagents.strategies.trading_calendar import (
    exchange_date,
    latest_completed_session,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
GEMINI4_PROFILE = REPO_ROOT / "config" / "profiles" / "gemini4-clean.json"


@pytest.fixture(autouse=True)
def _block_real_sockets_and_reset_env(monkeypatch):
    """Ensure tests are strictly offline and never leak ambient credentials."""
    def _deny_network(*_args, **_kwargs):
        raise AssertionError("real socket access is blocked in offline tests")

    monkeypatch.setattr(socket, "create_connection", _deny_network)
    monkeypatch.setattr(socket.socket, "connect", _deny_network)
    monkeypatch.setattr(socket.socket, "connect_ex", _deny_network)

    for key in (
        *cli.SECRET_ENV_ALLOWLIST,
        "BLOCKED_TICKERS",
    ):
        monkeypatch.delenv(key, raising=False)

    yield
    http_client.close_http_client()


def _set_all_credentials(monkeypatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-secret-value")
    monkeypatch.setenv("ALPACA_API_KEY", "test-alpaca-key")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "test-alpaca-secret")
    monkeypatch.setenv("FINNHUB_API_KEY", "test-finnhub-secret")
    monkeypatch.setenv("FRED_API_KEY", "test-fred-secret")
    monkeypatch.setenv("USDA_NASS_API_KEY", "test-usda-secret")


def _build_mock_transport(
    *,
    alpaca_session: date,
    tier2_end: str,
    cftc_status: int = 200,
    alpaca_status: int = 200,
    alpaca_zero_activity: bool = False,
    gemini_finish_reasons: dict[str, str] | None = None,
    fred_error_with_secret: str | None = None,
    captured_gemini_requests: list[dict[str, Any]] | None = None,
) -> httpx.MockTransport:
    et = ZoneInfo("America/New_York")
    alpaca_bar_ts = datetime.combine(alpaca_session, day_time.min, et).isoformat()

    cftc_scope = _report_freshness_scope(tier2_end, acquisition_time())
    expected_tuesday = date.fromisoformat(cftc_scope["expected_observation_date"])
    cftc_rows = []
    for idx in range(52):
        rep_day = (expected_tuesday - timedelta(weeks=idx)).isoformat()
        for market_name in COMMODITY_CODES.values():
            cftc_rows.append(
                {
                    "market_and_exchange_names": market_name,
                    "report_date_as_yyyy_mm_dd": f"{rep_day}T00:00:00.000",
                    "m_money_positions_long_all": "12000",
                    "m_money_positions_short_all": str(5000 + idx * 10),
                }
            )

    drought_day = _published_observation_start(tier2_end)
    drought_rows = [
        {
            "stateAbbreviation": st,
            "mapDate": drought_day,
            "statisticFormatID": 2,
            "none": 90.0,
            "d0": 10.0,
            "d1": 0.0,
            "d2": 0.0,
            "d3": 0.0,
            "d4": 0.0,
        }
        for st in DEFAULT_AG_STATES
    ]

    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        host = request.url.host or ""

        if host == "data.alpaca.markets":
            if alpaca_status != 200:
                return httpx.Response(alpaca_status, json={"message": "forbidden"})
            if "/corporate-actions" in request.url.path:
                return httpx.Response(
                    200,
                    json={
                        "corporate_actions": {
                            "cash_dividends": [],
                            "forward_splits": [],
                            "reverse_splits": [],
                        },
                        "next_page_token": None,
                    },
                )
            bar = {
                "t": alpaca_bar_ts,
                "o": 580.0,
                "h": 585.0,
                "l": 579.0,
                "c": 584.0,
                "v": 0 if alpaca_zero_activity else 50000000,
                "n": 0 if alpaca_zero_activity else 250000,
            }
            return httpx.Response(
                200,
                json={"bars": {"SPY": [bar]}, "next_page_token": None},
            )

        if host == "publicreporting.cftc.gov":
            if cftc_status != 200:
                return httpx.Response(cftc_status, json={"error": "forbidden"})
            return httpx.Response(200, json=cftc_rows)

        if host == "api.stlouisfed.org":
            if fred_error_with_secret is not None:
                raise httpx.ConnectError(fred_error_with_secret, request=request)
            obs_end = request.url.params.get("observation_end", tier2_end)
            rt = request.url.params.get("realtime_start", obs_end)
            return httpx.Response(
                200,
                json={
                    "count": 1,
                    "offset": 0,
                    "limit": 100000,
                    "observations": [
                        {
                            "date": obs_end,
                            "value": "3.25",
                            "realtime_start": rt,
                            "realtime_end": rt,
                        }
                    ],
                },
            )

        if host == "api.usaspending.gov":
            return httpx.Response(
                200,
                json={"results": [], "page_metadata": {"hasNext": False}},
            )

        if host == "usdmdataservices.unl.edu":
            return httpx.Response(200, json=drought_rows)

        if host == "api.finnhub.io":
            return httpx.Response(200, json={"earningsCalendar": []})

        if host == "generativelanguage.googleapis.com":
            payload = json.loads(request.content.decode("utf-8"))
            model_name = request.url.path.rsplit("/models/", 1)[-1].split(":", 1)[0]
            if captured_gemini_requests is not None:
                captured_gemini_requests.append(
                    {"model": model_name, "body": payload}
                )
            finish_reason = (gemini_finish_reasons or {}).get(model_name, "STOP")
            return httpx.Response(
                200,
                json={
                    "modelVersion": model_name,
                    "responseId": f"resp-{model_name}",
                    "candidates": [
                        {
                            "finishReason": finish_reason,
                            "content": {"parts": [{"text": "OK"}]},
                        }
                    ],
                },
            )

        raise AssertionError(f"Unexpected HTTP request in offline test: {url}")

    return httpx.MockTransport(_handler)


def _install_mock_http_and_yf(
    monkeypatch,
    transport: httpx.MockTransport,
    *,
    yfinance_fail: bool = False,
) -> None:
    client = httpx.Client(transport=transport, follow_redirects=False, trust_env=False)
    monkeypatch.setattr(http_client, "_CLIENT", client)
    monkeypatch.setattr(http_client, "get_http_client", lambda: client)

    import tradingagents.strategies.orchestration.data_acquisition as da

    monkeypatch.setattr(da, "get_http_client", lambda: client)

    import yfinance as yf

    def _fake_download(tickers, start=None, end=None, **_kwargs):
        if yfinance_fail:
            raise RuntimeError("yfinance blocked")
        start_ts = pd.Timestamp(start) if start else pd.Timestamp("2026-12-01")
        end_ts = (pd.Timestamp(end) - timedelta(days=1)) if end else start_ts
        if end_ts < start_ts:
            end_ts = start_ts
        dates = pd.date_range(start_ts, end=end_ts, freq="D")
        return pd.DataFrame(
            {
                "Open": [580.0] * len(dates),
                "High": [585.0] * len(dates),
                "Low": [579.0] * len(dates),
                "Close": [584.0] * len(dates),
                "Volume": [1000] * len(dates),
            },
            index=dates,
        )

    monkeypatch.setattr(yf, "download", _fake_download)


def test_probe_live_all_pass_with_off_season_noaa_usda(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _set_all_credentials(monkeypatch)
    # Winter date ensures NOAA and USDA exercise documented off_season_skipped.
    winter_date = "2026-01-15"
    transport = _build_mock_transport(
        alpaca_session=date.fromisoformat(winter_date),
        tier2_end=winter_date,
    )
    _install_mock_http_and_yf(monkeypatch, transport)

    rc = cli.main(
        [
            "check-sources",
            "--repo-root",
            str(repo),
            "--config-file",
            str(GEMINI4_PROFILE),
            "--date",
            winter_date,
            "--probe-live",
        ]
    )
    out = capsys.readouterr().out
    assert rc == 0
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["probe_live"] is True
    assert payload["session"] == winter_date
    assert payload["failed"] == []
    assert "gemini" not in payload
    assert payload["tier1"]["alpaca_sip"]["ok"] is True
    assert payload["tier1"]["alpaca_sip"]["symbol"] == "SPY"
    assert payload["tier1"]["alpaca_corporate_actions"]["ok"] is True
    assert payload["tier1"]["alpaca_corporate_actions"]["symbol"] == "SPY"
    assert set(payload["tier2"]) == {
        "cftc",
        "drought_monitor",
        "finnhub",
        "fred",
        "noaa",
        "usaspending",
        "usda",
    }
    assert payload["tier2"]["noaa"]["ok"] is True
    assert payload["tier2"]["noaa"]["status"] == "off_season_skipped"
    assert payload["tier2"]["usda"]["ok"] is True
    assert payload["tier2"]["usda"]["status"] == "off_season_skipped"
    for name in ("cftc", "drought_monitor", "finnhub", "fred", "usaspending"):
        assert payload["tier2"][name]["ok"] is True
        assert payload["tier2"][name]["status"] == "ok"
    assert not (repo / "data").exists()


def test_probe_live_off_season_usda_still_requires_api_key(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _set_all_credentials(monkeypatch)
    monkeypatch.delenv("USDA_NASS_API_KEY")
    winter_date = "2026-01-15"
    transport = _build_mock_transport(
        alpaca_session=date.fromisoformat(winter_date),
        tier2_end=winter_date,
    )
    _install_mock_http_and_yf(monkeypatch, transport)

    rc = cli.main(
        [
            "check-sources",
            "--repo-root",
            str(repo),
            "--date",
            winter_date,
            "--probe-live",
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert payload["ok"] is False
    assert payload["tier2"]["usda"]["ok"] is False
    assert payload["tier2"]["usda"]["reason_code"] == "missing_credentials"
    assert "tier2:usda" in payload["failed"]


def test_probe_live_single_tier2_failure_cftc_403_does_not_abort_siblings(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _set_all_credentials(monkeypatch)
    today_str = current_session_date()
    alpaca_sess = latest_completed_session()
    transport = _build_mock_transport(
        alpaca_session=alpaca_sess,
        tier2_end=today_str,
        cftc_status=403,
    )
    _install_mock_http_and_yf(monkeypatch, transport)

    rc = cli.main(
        ["check-sources", "--repo-root", str(repo), "--probe-live"]
    )
    payload = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert payload["ok"] is False
    assert payload["failed"] == ["tier2:cftc"]
    assert payload["tier2"]["cftc"]["ok"] is False
    assert "403" in payload["tier2"]["cftc"]["error"]
    assert payload["tier1"]["alpaca_sip"]["ok"] is True
    for sibling in ("drought_monitor", "finnhub", "fred", "noaa", "usaspending", "usda"):
        assert payload["tier2"][sibling]["ok"] is True


def test_probe_live_alpaca_sip_failure_and_zero_activity_rejection(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _set_all_credentials(monkeypatch)
    today_str = current_session_date()
    alpaca_sess = latest_completed_session()

    for kwargs, expected_failed in (
        ({"alpaca_status": 403}, ["tier1:alpaca_corporate_actions", "tier1:alpaca_sip"]),
        ({"alpaca_zero_activity": True}, ["tier1:alpaca_sip"]),
    ):
        transport = _build_mock_transport(
            alpaca_session=alpaca_sess,
            tier2_end=today_str,
            **kwargs,
        )
        _install_mock_http_and_yf(monkeypatch, transport)

        rc = cli.main(
            ["check-sources", "--repo-root", str(repo), "--probe-live"]
        )
        payload = json.loads(capsys.readouterr().out)
        assert rc == 1
        assert payload["ok"] is False
        assert payload["tier1"]["alpaca_sip"]["ok"] is False
        assert payload["failed"] == expected_failed
        assert payload["tier2"]["fred"]["ok"] is True


def test_probe_live_include_gemini_pass_and_non_stop_fail(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _set_all_credentials(monkeypatch)
    winter_date = "2026-01-15"
    captured: list[dict[str, Any]] = []

    transport_ok = _build_mock_transport(
        alpaca_session=date.fromisoformat(winter_date),
        tier2_end=winter_date,
        captured_gemini_requests=captured,
    )
    _install_mock_http_and_yf(monkeypatch, transport_ok)

    rc_ok = cli.main(
        [
            "check-sources",
            "--repo-root",
            str(repo),
            "--config-file",
            str(GEMINI4_PROFILE),
            "--date",
            winter_date,
            "--probe-live",
            "--include-gemini",
        ]
    )
    payload_ok = json.loads(capsys.readouterr().out)
    assert rc_ok == 0
    assert payload_ok["ok"] is True
    assert set(payload_ok["gemini"]) == {"gemini-4-neon", "gemini-4-hydrogen"}
    assert payload_ok["gemini"]["gemini-4-neon"]["finish_reason"] == "STOP"
    assert payload_ok["gemini"]["gemini-4-hydrogen"]["finish_reason"] == "STOP"
    assert len(captured) == 2
    for req in captured:
        gen_cfg = req["body"]["generationConfig"]
        assert gen_cfg["maxOutputTokens"] >= 65535
        assert gen_cfg["thinkingConfig"] == {"thinkingLevel": "low"}

    transport_fail = _build_mock_transport(
        alpaca_session=date.fromisoformat(winter_date),
        tier2_end=winter_date,
        gemini_finish_reasons={
            "gemini-4-neon": "STOP",
            "gemini-4-hydrogen": "MAX_TOKENS",
        },
    )
    _install_mock_http_and_yf(monkeypatch, transport_fail)

    rc_fail = cli.main(
        [
            "check-sources",
            "--repo-root",
            str(repo),
            "--config-file",
            str(GEMINI4_PROFILE),
            "--date",
            winter_date,
            "--probe-live",
            "--include-gemini",
        ]
    )
    payload_fail = json.loads(capsys.readouterr().out)
    assert rc_fail == 1
    assert payload_fail["ok"] is False
    assert payload_fail["gemini"]["gemini-4-neon"]["ok"] is True
    assert payload_fail["gemini"]["gemini-4-hydrogen"]["ok"] is False
    assert payload_fail["gemini"]["gemini-4-hydrogen"]["reason_code"] == "stream_incomplete"
    assert payload_fail["failed"] == ["gemini:gemini-4-hydrogen"]


def test_include_gemini_without_probe_live_errors_and_invalid_timeout_errors(
    tmp_path: Path, capsys
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()

    rc_no_probe = cli.main(
        ["check-sources", "--repo-root", str(repo), "--include-gemini"]
    )
    captured = capsys.readouterr()
    assert rc_no_probe == 1
    assert captured.out == ""
    assert "--probe-live" in captured.err

    for bad_timeout in ("0", "-2.5", "nan", "inf"):
        rc_bad_t = cli.main(
            [
                "check-sources",
                "--repo-root",
                str(repo),
                "--probe-live",
                "--timeout",
                bad_timeout,
            ]
        )
        cap_t = capsys.readouterr()
        assert rc_bad_t == 1
        assert cap_t.out == ""
        assert "--timeout" in cap_t.err

    for bad_val in (0.0, -1.0, float("nan"), float("inf"), True):
        with pytest.raises(ValueError, match="timeout_s"):
            probe_live_sources(DEFAULT_GENERATION_CONFIG, timeout_s=bad_val)


def test_probe_live_dotenv_allowlist_and_secret_query_redaction(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setenv("ALPACA_API_KEY", "ambient-alpaca-key-OVERRIDE")
    (repo / ".env").write_text(
        "\n".join(
            [
                "ALPACA_API_KEY=dotenv-alpaca-ignored",
                "ALPACA_SECRET_KEY=secret-alpaca-from-dotenv",
                "GEMINI_API_KEY=secret-gemini-from-dotenv",
                "FINNHUB_API_KEY=secret-finnhub-from-dotenv",
                "FRED_API_KEY=secret-fred-from-dotenv",
                "USDA_NASS_API_KEY=secret-usda-from-dotenv",
                "BLOCKED_TICKERS=AAPL,NVDA",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    winter_date = "2026-01-15"
    transport = _build_mock_transport(
        alpaca_session=date.fromisoformat(winter_date),
        tier2_end=winter_date,
        fred_error_with_secret=(
            "ConnectError https://api.stlouisfed.org/fred/series/observations"
            "?series_id=BAMLH0A0HYM2&api_key=secret-fred-from-dotenv failed"
        ),
    )
    _install_mock_http_and_yf(monkeypatch, transport)

    rc = cli.main(
        [
            "check-sources",
            "--repo-root",
            str(repo),
            "--date",
            winter_date,
            "--probe-live",
            "--include-gemini",
        ]
    )
    captured = capsys.readouterr()
    assert rc == 1
    assert os.environ["ALPACA_API_KEY"] == "ambient-alpaca-key-OVERRIDE"
    assert "BLOCKED_TICKERS" not in os.environ

    combined = captured.out + captured.err
    for secret in (
        "ambient-alpaca-key-OVERRIDE",
        "secret-alpaca-from-dotenv",
        "secret-gemini-from-dotenv",
        "secret-finnhub-from-dotenv",
        "secret-fred-from-dotenv",
        "secret-usda-from-dotenv",
        "api_key=",
    ):
        assert secret not in combined

    payload = json.loads(captured.out)
    assert payload["failed"] == ["tier2:fred"]
    assert payload["tier2"]["fred"]["ok"] is False


def test_probe_live_respects_enabled_strategies_and_mapping_usaspending_and_shared_deadline(
    monkeypatch,
) -> None:
    _set_all_credentials(monkeypatch)
    winter_date = "2026-01-15"
    seen_yf_ranges: list[tuple[str, str]] = []
    seen_usa_amounts: list[float] = []

    transport = _build_mock_transport(
        alpaca_session=date.fromisoformat(winter_date),
        tier2_end=winter_date,
    )
    _install_mock_http_and_yf(monkeypatch, transport)

    import yfinance as yf

    orig_dl = yf.download

    def _recording_dl(tickers, start=None, end=None, **kwargs):
        seen_yf_ranges.append((str(start), str(end)))
        return orig_dl(tickers, start=start, end=end, **kwargs)

    monkeypatch.setattr(yf, "download", _recording_dl)

    from tradingagents.strategies.data_sources.usaspending_source import USASpendingSource

    orig_usa = USASpendingSource.get_recent_large_contracts

    def _recording_usa(self, min_amount=50_000_000, **kwargs):
        seen_usa_amounts.append(float(min_amount))
        return orig_usa(self, min_amount=min_amount, **kwargs)

    monkeypatch.setattr(USASpendingSource, "get_recent_large_contracts", _recording_usa)

    from tradingagents.strategies.config import GenerationConfig, USASpendingConfig

    # 1. Subset enabled_strategies only probes cftc, fred (plus both Tier-1 Alpaca sources)
    #    and never calls yfinance.download (Zero-Yahoo R6).
    subset_cfg = GenerationConfig(enabled_strategies=("commodity_macro",))
    res_subset = probe_live_sources(subset_cfg, winter_date, timeout_s=5.0)
    assert res_subset["ok"] is True
    assert set(res_subset["tier2"]) == {"cftc", "fred"}
    assert set(res_subset["tier1"]) == {"alpaca_sip", "alpaca_corporate_actions"}
    assert seen_yf_ranges == []

    # 2. Typed GenerationConfig passes usaspending.min_fetch_amount cleanly
    usa_cfg = GenerationConfig(
        enabled_strategies=("govt_contracts",),
        usaspending=USASpendingConfig(min_fetch_amount=12_345_678.0),
    )
    res_usa = probe_live_sources(usa_cfg, winter_date, timeout_s=5.0)
    assert res_usa["ok"] is True
    assert set(res_usa["tier2"]) == {"fred", "usaspending"}
    assert seen_usa_amounts == [12_345_678.0]
    assert seen_yf_ranges == []


def test_python310_ast_compatibility_for_modified_modules() -> None:
    for rel in (
        "tradingagents/cli.py",
        "tradingagents/strategies/orchestration/data_acquisition.py",
        "tests/test_check_sources_live_probe.py",
    ):
        src = (REPO_ROOT / rel).read_text(encoding="utf-8")
        ast.parse(src, filename=rel, feature_version=(3, 10))
