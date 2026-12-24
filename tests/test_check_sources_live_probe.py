"""Offline tests for `eventedge check-sources --probe-live` and `probe_live_sources()`."""
from __future__ import annotations

from datetime import date, datetime, time as day_time, timedelta, timezone
import ftplib
import json
import os
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest

from tests.conftest import deny_live_sockets
from tests.helpers.pipeline_harness import format_ibkr_shortstock_payload
from tradingagents import cli
from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.config import GenerationConfig, USASpendingConfig
from tradingagents.strategies.data_sources import http_client, request_policy
from tradingagents.strategies.data_sources.cftc_source import COMMODITY_CODES, _report_freshness_scope
from tradingagents.strategies.data_sources.drought_monitor_source import DEFAULT_AG_STATES, _published_observation_start
from tradingagents.strategies.data_sources.evidence import acquisition_time, current_session_date
from tradingagents.strategies.data_sources.usaspending_source import USASpendingSource
from tradingagents.strategies.orchestration import data_acquisition as da
from tradingagents.strategies.orchestration.data_acquisition import probe_live_sources
from tradingagents.strategies.trading_calendar import latest_completed_session

REPO_ROOT = Path(__file__).resolve().parents[1]
GEMINI4_PROFILE = REPO_ROOT / "config" / "profiles" / "gemini4-clean.json"


@pytest.fixture(autouse=True)
def _isolate_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    deny_live_sockets(monkeypatch)
    request_policy._HISTORY.clear()
    for key in (*cli.SECRET_ENV_ALLOWLIST, "BLOCKED_TICKERS"):
        monkeypatch.delenv(key, raising=False)
    yield
    http_client.close_http_client()
    request_policy._HISTORY.clear()


def _set_creds(monkeypatch: pytest.MonkeyPatch) -> None:
    for k, v in (
        ("GEMINI_API_KEY", "test-gemini-secret-value"), ("ALPACA_API_KEY", "test-alpaca-key"),
        ("ALPACA_SECRET_KEY", "test-alpaca-secret"), ("FINNHUB_API_KEY", "test-finnhub-secret"),
        ("FRED_API_KEY", "test-fred-secret"), ("USDA_NASS_API_KEY", "test-usda-secret"),
    ):
        monkeypatch.setenv(k, v)


def _install_mock_http(
    monkeypatch: pytest.MonkeyPatch,
    *,
    alpaca_session: date,
    tier2_end: str,
    cftc_status: int = 200,
    alpaca_status: int = 200,
    alpaca_zero_activity: bool = False,
    gemini_finish_reasons: dict[str, str] | None = None,
    fred_error_with_secret: str | None = None,
    captured_gemini: list[dict[str, Any]] | None = None,
    ibkr_ftp_error: bool = False,
) -> None:
    bar_ts = datetime.combine(alpaca_session, day_time.min, ZoneInfo("America/New_York")).isoformat()
    exp_tue = date.fromisoformat(_report_freshness_scope(tier2_end, acquisition_time())["expected_observation_date"])
    cftc_rows = [
        {"market_and_exchange_names": m, "report_date_as_yyyy_mm_dd": f"{(exp_tue - timedelta(weeks=i)).isoformat()}T00:00:00.000",
         "m_money_positions_long_all": "12000", "m_money_positions_short_all": str(5000 + i * 10)}
        for i in range(52) for m in COMMODITY_CODES.values()
    ]
    drought_day = _published_observation_start(tier2_end)
    drought_rows = [
        {"stateAbbreviation": st, "mapDate": drought_day, "statisticFormatID": 2, "none": 90.0, "d0": 10.0, "d1": 0.0, "d2": 0.0, "d3": 0.0, "d4": 0.0}
        for st in DEFAULT_AG_STATES
    ]

    def _handler(req: httpx.Request) -> httpx.Response:
        host = req.url.host or ""
        if host == "data.alpaca.markets":
            if alpaca_status != 200:
                return httpx.Response(alpaca_status, json={"message": "forbidden"})
            if "/corporate-actions" in req.url.path:
                return httpx.Response(200, json={"corporate_actions": {"cash_dividends": [], "forward_splits": [], "reverse_splits": []}, "next_page_token": None})
            bar = {"t": bar_ts, "o": 580.0, "h": 585.0, "l": 579.0, "c": 584.0,
                   "v": 0 if alpaca_zero_activity else 50_000_000, "n": 0 if alpaca_zero_activity else 250_000}
            return httpx.Response(200, json={"bars": {"SPY": [bar]}, "next_page_token": None})
        if host == "publicreporting.cftc.gov":
            return httpx.Response(cftc_status, json={"error": "forbidden"} if cftc_status != 200 else cftc_rows)
        if host == "api.stlouisfed.org":
            if fred_error_with_secret is not None:
                raise httpx.ConnectError(fred_error_with_secret, request=req)
            obs_end = req.url.params.get("observation_end", tier2_end)
            rt = req.url.params.get("realtime_start", obs_end)
            return httpx.Response(200, json={"count": 1, "offset": 0, "limit": 100000, "observations": [{"date": obs_end, "value": "3.25", "realtime_start": rt, "realtime_end": rt}]})
        if host == "api.usaspending.gov":
            return httpx.Response(200, json={"results": [], "page_metadata": {"hasNext": False}})
        if host == "usdmdataservices.unl.edu":
            return httpx.Response(200, json=drought_rows)
        if host == "api.finnhub.io":
            return httpx.Response(200, json={"earningsCalendar": []})
        if host == "generativelanguage.googleapis.com":
            body = json.loads(req.content.decode("utf-8"))
            model = req.url.path.rsplit("/models/", 1)[-1].split(":", 1)[0]
            if captured_gemini is not None:
                captured_gemini.append({"model": model, "body": body})
            fr = (gemini_finish_reasons or {}).get(model, "STOP")
            return httpx.Response(200, json={"modelVersion": model, "responseId": f"r-{model}", "candidates": [{"finishReason": fr, "content": {"parts": [{"text": "OK"}]}}]})
        raise AssertionError(f"Unexpected HTTP request: {req.url}")

    client = httpx.Client(transport=httpx.MockTransport(_handler), follow_redirects=False, trust_env=False)
    monkeypatch.setattr(http_client, "_CLIENT", client)
    monkeypatch.setattr(http_client, "get_http_client", lambda: client)
    monkeypatch.setattr(da, "get_http_client", lambda: client)

    class _MockIBKRFTP:
        def connect(self, host: str = "", port: int = 21, timeout: float | None = None) -> str:
            del host, port, timeout
            if ibkr_ftp_error:
                raise ftplib.error_temp("421 IBKR FTP offline")
            return "220 mock"

        def login(self, user: str = "", passwd: str = "") -> str:
            del user, passwd
            return "230 ok"

        def set_pasv(self, val: bool) -> None:
            del val

        def retrbinary(self, cmd: str, callback: Any, blocksize: int = 8192) -> str:
            del cmd, blocksize
            payload = format_ibkr_shortstock_payload(datetime.now(timezone.utc)).encode("utf-8")
            callback(payload)
            return "226 complete"

        def quit(self) -> str:
            return "221 bye"

        def close(self) -> None:
            return None

    monkeypatch.setattr(ftplib, "FTP", _MockIBKRFTP)


def test_probe_live_all_pass_off_season_and_missing_usda_key(tmp_path: Path, monkeypatch, capsys) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _set_creds(monkeypatch)
    winter = "2026-01-15"
    _install_mock_http(monkeypatch, alpaca_session=date.fromisoformat(winter), tier2_end=winter)

    all_five_cfg = repo / "all_five.json"
    all_five_cfg.write_text(
        json.dumps(
            {
                "enabled_strategies": [
                    "earnings_call",
                    "supply_chain",
                    "govt_contracts",
                    "weather_ag",
                    "commodity_macro",
                ],
                "risk_gate": {"long_only": False},
            }
        ),
        encoding="utf-8",
    )

    rc = cli.main(["check-sources", "--repo-root", str(repo), "--config-file", str(all_five_cfg), "--date", winter, "--probe-live"])
    p = json.loads(capsys.readouterr().out)
    assert rc == 0 and p["ok"] is True and p["failed"] == [] and "gemini" not in p and not (repo / "data").exists()
    assert p["tier1"]["alpaca_sip"]["ok"] is True and p["tier1"]["alpaca_corporate_actions"]["ok"] is True
    assert p["tier2"]["noaa"]["status"] == "off_season_skipped" and p["tier2"]["usda"]["status"] == "off_season_skipped"
    assert p["optional"]["ibkr_borrow"]["ok"] is True and p["optional"]["ibkr_borrow"]["symbols"] >= 20

    # IBKR borrow FTP outage is non-blocking optional and never fails check-sources --probe-live.
    _install_mock_http(monkeypatch, alpaca_session=date.fromisoformat(winter), tier2_end=winter, ibkr_ftp_error=True)
    rc_opt = cli.main(["check-sources", "--repo-root", str(repo), "--config-file", str(all_five_cfg), "--date", winter, "--probe-live"])
    p_opt = json.loads(capsys.readouterr().out)
    assert rc_opt == 0 and p_opt["ok"] is True and p_opt["failed"] == []
    assert p_opt["optional"]["ibkr_borrow"]["ok"] is False

    _install_mock_http(monkeypatch, alpaca_session=date.fromisoformat(winter), tier2_end=winter)
    monkeypatch.delenv("USDA_NASS_API_KEY")
    rc2 = cli.main(["check-sources", "--repo-root", str(repo), "--date", winter, "--probe-live"])
    p2 = json.loads(capsys.readouterr().out)
    assert rc2 == 1 and p2["tier2"]["usda"]["reason_code"] == "missing_credentials" and "tier2:usda" in p2["failed"]
    assert p2["optional"]["ibkr_borrow"]["status"] == "skipped_long_only"


def test_probe_live_tier1_and_tier2_failure_isolation(tmp_path: Path, monkeypatch, capsys) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _set_creds(monkeypatch)
    today_str, alpaca_sess = current_session_date(), latest_completed_session()

    _install_mock_http(monkeypatch, alpaca_session=alpaca_sess, tier2_end=today_str, cftc_status=403)
    rc = cli.main(["check-sources", "--repo-root", str(repo), "--probe-live"])
    p = json.loads(capsys.readouterr().out)
    assert rc == 1 and p["failed"] == ["tier2:cftc"] and p["tier1"]["alpaca_sip"]["ok"] is True
    assert all(p["tier2"][s]["ok"] for s in ("drought_monitor", "finnhub", "fred", "noaa", "usaspending", "usda"))

    for kw, expected in (
        ({"alpaca_status": 403}, ["tier1:alpaca_corporate_actions", "tier1:alpaca_sip"]),
        ({"alpaca_zero_activity": True}, ["tier1:alpaca_sip"]),
    ):
        _install_mock_http(monkeypatch, alpaca_session=alpaca_sess, tier2_end=today_str, **kw)
        assert cli.main(["check-sources", "--repo-root", str(repo), "--probe-live"]) == 1
        out = json.loads(capsys.readouterr().out)
        assert out["failed"] == expected and out["tier2"]["fred"]["ok"] is True


def test_probe_live_gemini_and_cli_arg_guards(tmp_path: Path, monkeypatch, capsys) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _set_creds(monkeypatch)
    winter = "2026-01-15"
    captured: list[dict[str, Any]] = []
    _install_mock_http(monkeypatch, alpaca_session=date.fromisoformat(winter), tier2_end=winter, captured_gemini=captured)

    rc = cli.main(["check-sources", "--repo-root", str(repo), "--config-file", str(GEMINI4_PROFILE), "--date", winter, "--probe-live", "--include-gemini"])
    p = json.loads(capsys.readouterr().out)
    assert rc == 0 and set(p["gemini"]) == {"gemini-4-neon", "gemini-4-hydrogen"} and len(captured) == 2
    assert all(r["body"]["generationConfig"]["maxOutputTokens"] >= 65535 and r["body"]["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "low"} for r in captured)

    _install_mock_http(monkeypatch, alpaca_session=date.fromisoformat(winter), tier2_end=winter, gemini_finish_reasons={"gemini-4-neon": "STOP", "gemini-4-hydrogen": "MAX_TOKENS"})
    rc_fail = cli.main(["check-sources", "--repo-root", str(repo), "--config-file", str(GEMINI4_PROFILE), "--date", winter, "--probe-live", "--include-gemini"])
    pf = json.loads(capsys.readouterr().out)
    assert rc_fail == 1 and pf["failed"] == ["gemini:gemini-4-hydrogen"] and pf["gemini"]["gemini-4-hydrogen"]["reason_code"] == "stream_incomplete"

    assert cli.main(["check-sources", "--repo-root", str(repo), "--include-gemini"]) == 1
    assert "--probe-live" in capsys.readouterr().err
    for bad in ("0", "-2.5", "nan", "inf"):
        assert cli.main(["check-sources", "--repo-root", str(repo), "--probe-live", "--timeout", bad]) == 1
        assert "--timeout" in capsys.readouterr().err
    for bad_val in (0.0, -1.0, float("nan"), float("inf"), True):
        with pytest.raises(ValueError, match="timeout_s"):
            probe_live_sources(DEFAULT_GENERATION_CONFIG, timeout_s=bad_val)


def test_probe_live_dotenv_redaction_enabled_subset_and_zero_yahoo(tmp_path: Path, monkeypatch, capsys) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setenv("ALPACA_API_KEY", "ambient-alpaca-OVERRIDE")
    (repo / ".env").write_text(
        "ALPACA_API_KEY=dotenv-ignored\nALPACA_SECRET_KEY=sec-alp\nGEMINI_API_KEY=sec-gem\n"
        "FINNHUB_API_KEY=sec-fin\nFRED_API_KEY=sec-fred\nUSDA_NASS_API_KEY=sec-usda\nBLOCKED_TICKERS=AAPL\n",
        encoding="utf-8",
    )
    winter = "2026-01-15"
    _install_mock_http(monkeypatch, alpaca_session=date.fromisoformat(winter), tier2_end=winter,
                       fred_error_with_secret="ConnectError https://api.stlouisfed.org/fred/series/observations?api_key=sec-fred failed")
    rc = cli.main(["check-sources", "--repo-root", str(repo), "--date", winter, "--probe-live", "--include-gemini"])
    cap = capsys.readouterr()
    assert rc == 1 and os.environ["ALPACA_API_KEY"] == "ambient-alpaca-OVERRIDE" and "BLOCKED_TICKERS" not in os.environ
    for secret in ("ambient-alpaca-OVERRIDE", "sec-alp", "sec-gem", "sec-fin", "sec-fred", "sec-usda", "api_key="):
        assert secret not in (cap.out + cap.err)
    assert json.loads(cap.out)["failed"] == ["tier2:fred"]

    # Zero-Yahoo + enabled_strategies subset + USASpending min_fetch_amount forwarding.
    import yfinance as yf
    monkeypatch.setattr(yf, "download", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("Zero-Yahoo violated")))
    _set_creds(monkeypatch)
    _install_mock_http(monkeypatch, alpaca_session=date.fromisoformat(winter), tier2_end=winter)
    res_sub = probe_live_sources(GenerationConfig(enabled_strategies=("commodity_macro",)), winter, timeout_s=5.0)
    assert res_sub["ok"] is True and set(res_sub["tier2"]) == {"cftc", "fred"}

    seen_usa: list[float] = []
    orig_usa = USASpendingSource.get_recent_large_contracts
    monkeypatch.setattr(USASpendingSource, "get_recent_large_contracts", lambda self, min_amount=50_000_000, **kw: (seen_usa.append(float(min_amount)), orig_usa(self, min_amount=min_amount, **kw))[1])
    res_usa = probe_live_sources(GenerationConfig(enabled_strategies=("govt_contracts",), usaspending=USASpendingConfig(min_fetch_amount=12_345_678.0)), winter, timeout_s=5.0)
    assert res_usa["ok"] is True and seen_usa == [12_345_678.0]


def test_probe_live_optional_ibkr_runs_after_gemini_capped_and_unwraps_nested_autoresearch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1 #3: optional IBKR borrow probe runs AFTER Gemini under <=5s max_attempts=1 and unwraps autoresearch."""
    _set_creds(monkeypatch)
    winter = "2026-01-15"
    _install_mock_http(monkeypatch, alpaca_session=date.fromisoformat(winter), tier2_end=winter)

    # Nested dict {"autoresearch": {"risk_gate": {"long_only": True}}} skips IBKR borrow cleanly.
    ftp_calls: list[str] = []

    class _ForbidFTP:
        def connect(self, *_a: Any, **_kw: Any) -> str:
            ftp_calls.append("connect")
            raise AssertionError("IBKR FTP must not be called when nested autoresearch.risk_gate.long_only is True")

    monkeypatch.setattr(ftplib, "FTP", _ForbidFTP)
    nested_cfg = {
        "autoresearch": {
            "enabled_strategies": ["commodity_macro"],
            "risk_gate": {"long_only": True},
        }
    }
    res_nested = probe_live_sources(nested_cfg, winter, timeout_s=5.0)
    assert res_nested["ok"] is True
    assert res_nested["optional"]["ibkr_borrow"]["status"] == "skipped_long_only"
    # Plain mapping omitting risk_gate.long_only also defaults fail-closed to skipped_long_only.
    res_omitted = probe_live_sources({"enabled_strategies": ["commodity_macro"]}, winter, timeout_s=5.0)
    assert res_omitted["ok"] is True
    assert res_omitted["optional"]["ibkr_borrow"]["status"] == "skipped_long_only"
    assert ftp_calls == []

    # Verify strict execution order: Gemini completes BEFORE optional IBKR borrow runs,
    # and IBKR optional probe uses capped sub-budget (<= 5s, max_attempts=1) without failing Gemini/overall ok.
    events: list[str] = []
    ibkr_attempts: list[float] = []
    orig_gemini = da._probe_gemini_models

    def _tracked_gemini(cfg: Any, deadline: float) -> dict[str, dict[str, Any]]:
        events.append("gemini_start")
        out = orig_gemini(cfg, deadline)
        events.append("gemini_done")
        return out

    class _SlowFailingFTP:
        def connect(self, host: str = "", port: int = 21, timeout: float | None = None) -> str:
            del host, port
            events.append("ibkr_connect")
            ibkr_attempts.append(float(timeout or 0.0))
            raise ftplib.error_temp("421 simulated transient FTP timeout")

        def close(self) -> None:
            return None

    monkeypatch.setattr(da, "_probe_gemini_models", _tracked_gemini)
    monkeypatch.setattr(ftplib, "FTP", _SlowFailingFTP)

    short_cfg = GenerationConfig.from_dict(json.loads(GEMINI4_PROFILE.read_text(encoding="utf-8")))
    res = probe_live_sources(short_cfg, winter, timeout_s=30.0, include_gemini=True)
    assert res["ok"] is True and res["failed"] == []
    assert res["gemini"]["gemini-4-neon"]["ok"] is True
    assert res["optional"]["ibkr_borrow"]["ok"] is False
    # Must execute strictly AFTER Gemini finishes, with exactly 1 attempt and timeout <= 5.0s.
    assert events == ["gemini_start", "gemini_done", "ibkr_connect"]
    assert len(ibkr_attempts) == 1 and 0.0 < ibkr_attempts[0] <= 5.0
