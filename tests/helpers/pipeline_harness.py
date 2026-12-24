"""Shared RealWireReplay / DailyRunner test harness helpers (zero boundary mocks)."""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime, time, timezone
from decimal import Decimal
import hashlib
import json
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import httpx
import pandas as pd
import pytest

from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.config import CohortConfig, GenerationConfig
from tradingagents.strategies.data_sources import usaspending_source
from tradingagents.strategies.data_sources.ibkr_borrow_source import (
    BorrowSnapshot,
    IBKRBorrowSource,
    parse_ibkr_shortstock_usa,
)
from tradingagents.strategies.data_sources.registry import DataSourceRegistry
from tradingagents.strategies.execution.alpaca_daily_bar import AlpacaHistoricalSIPSource
from tradingagents.strategies.execution.models import AccountSnapshot, MarketBar
from tradingagents.strategies.execution.price_source import (
    AlpacaCorporateActionsSource,
    AlpacaSIPPriceSource,
)
from tradingagents.strategies.orchestration import daily_pipeline
from tradingagents.strategies.orchestration.data_acquisition import DataAcquisitionService
from tradingagents.strategies.trading_calendar import previous_session

ET = ZoneInfo("America/New_York")
DEFAULT_TEST_COMMIT = "b" * 40


def after_close(session: date, hour: int = 17, minute: int = 0) -> datetime:
    return datetime.combine(session, time(hour, minute), ET).astimezone(timezone.utc)


def json_resp(req: httpx.Request, payload: Any, *, status: int = 200) -> httpx.Response:
    body = json.dumps(payload).encode("utf-8")
    return httpx.Response(
        status,
        headers={"Content-Type": "application/json", "Content-Length": str(len(body))},
        content=body,
        request=req,
    )


def trailing_sessions(end_session: date, count: int) -> list[date]:
    days = [end_session]
    cur = end_session
    for _ in range(count - 1):
        cur = previous_session(cur)
        days.append(cur)
    return sorted(days)


def alpaca_bar(session: date, *, close: float, volume: int, trades: int = 500) -> dict[str, Any]:
    stamp = datetime.combine(session, time.min, ET).astimezone(timezone.utc)
    return {
        "t": stamp.isoformat().replace("+00:00", "Z"),
        "o": close,
        "h": round(close * 1.02, 4),
        "l": round(close * 0.98, 4),
        "c": close,
        "v": volume,
        "n": trades,
    }


def real_price_source(now_utc: datetime) -> AlpacaSIPPriceSource:
    return AlpacaSIPPriceSource(
        sip_source=AlpacaHistoricalSIPSource(),
        actions_source=AlpacaCorporateActionsSource(now=lambda: now_utc),
        now=lambda: now_utc,
    )


def patch_pipeline_clock(monkeypatch: pytest.MonkeyPatch, now_utc: datetime) -> None:
    class _FixedDateTime(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return now_utc if tz is None else now_utc.astimezone(tz)

    monkeypatch.setattr(daily_pipeline, "datetime", _FixedDateTime)


def patch_usaspending_clock(monkeypatch: pytest.MonkeyPatch, obs_utc: datetime) -> None:
    class _FixedObs(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return obs_utc if tz is None else obs_utc.astimezone(tz)

    monkeypatch.setattr(usaspending_source, "datetime", _FixedObs)


def make_gemini_responder(
    prompts_seen: list[str] | None = None,
    *,
    selected_tickers: list[str] | None = None,
    strategy: str = "earnings_call",
    direction: str = "long",
    score: float = 0.80,
    confidence: float = 0.78,
) -> Any:
    def _respond(_model: str, body: dict[str, Any]) -> str:
        prompt_parts: list[str] = []
        for item in body.get("contents", []):
            for part in item.get("parts", []):
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    prompt_parts.append(part["text"])
        prompt_text = "\n".join(prompt_parts)
        if prompts_seen is not None:
            prompts_seen.append(prompt_text)

        sys_text = ""
        sys_inst = body.get("systemInstruction")
        if isinstance(sys_inst, dict):
            sys_text = " ".join(
                str(p.get("text", ""))
                for p in sys_inst.get("parts", [])
                if isinstance(p, dict)
            )
        combined = f"{sys_text}\n{prompt_text}".lower()
        if "portfolio committee" in combined or "contributing_strategies" in combined:
            tickers = selected_tickers or ["AAPL", "MSFT"]
            chosen = [tk for tk in tickers if tk in prompt_text]
            return json.dumps(
                [
                    {
                        "ticker": tk,
                        "direction": direction,
                        "confidence": confidence,
                        "rationale": f"Verified liquid catalyst for {tk}.",
                        "contributing_strategies": [strategy],
                        "regime_alignment": "aligned",
                    }
                    for tk in chosen
                ]
            )
        return json.dumps(
            {
                "direction": direction,
                "score": score,
                "reasoning": "Strong revenue beat and raised full-year guidance.",
                "evidence_claim": "Quarterly EPS beat estimates and management raised guidance.",
            }
        )

    return _respond


def two_horizon_cohorts(
    state_dir: Path, *, use_llm: bool, size_profile: str = "50k"
) -> list[CohortConfig]:
    return [
        CohortConfig(
            name=f"horizon_30d_size_{size_profile}",
            state_dir=str(state_dir / f"horizon_30d_size_{size_profile}"),
            horizon="30d",
            size_profile=size_profile,
            use_llm=use_llm,
        ),
        CohortConfig(
            name=f"horizon_3m_size_{size_profile}",
            state_dir=str(state_dir / f"horizon_3m_size_{size_profile}"),
            horizon="3m",
            size_profile=size_profile,
            use_llm=use_llm,
        ),
    ]


def register_generation(
    repo_root: Path,
    gen_id: str,
    cfg: GenerationConfig,
    created_session: date,
    *,
    commit: str = DEFAULT_TEST_COMMIT,
    description: str = "",
) -> Path:
    state_dir = repo_root / "data" / "generations" / gen_id
    state_dir.mkdir(parents=True, exist_ok=True)
    raw_cfg = cfg.canonical_json().encode("utf-8")
    cfg_path = state_dir / "generation-config.json"
    cfg_path.write_bytes(raw_cfg)
    (state_dir.parent / "manifest.json").write_text(
        json.dumps(
            {
                "generations": [
                    {
                        "gen_id": gen_id,
                        "git_commit": commit,
                        "git_branch": "main",
                        "worktree_path": "",
                        "state_dir": str(state_dir),
                        "config_file": str(cfg_path),
                        "config_sha256": hashlib.sha256(raw_cfg).hexdigest(),
                        "created_at": f"{created_session.isoformat()}T00:00:00+00:00",
                        "status": "active",
                        "description": description or f"Test generation {gen_id}",
                        "run_history": [],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    return state_dir


def single_day_alpaca_bar_symbols(requests: list[tuple[str, str]]) -> set[str]:
    requested: set[str] = set()
    for _method, url in requests:
        parsed = urlparse(url)
        if parsed.hostname != "data.alpaca.markets" or parsed.path != "/v2/stocks/bars":
            continue
        qs = parse_qs(parsed.query)
        start_d = (qs.get("start") or [""])[0][:10]
        end_d = (qs.get("end") or [start_d])[0][:10]
        if start_d and start_d == end_d:
            for raw in qs.get("symbols", []):
                requested.update(s.strip().upper() for s in raw.split(",") if s.strip())
    return requested


def yfinance_requested_symbols(calls: list[dict[str, Any]]) -> set[str]:
    requested: set[str] = set()
    for call in calls:
        for tk in call.get("tickers") or ():
            requested.add(str(tk).strip().upper())
    return requested


def make_close_history(
    step: float, *, end: date, length: int = 62, base: float = 100.0
) -> pd.DataFrame:
    closes = [base]
    for idx in range(length - 1):
        signed_step = step if idx % 2 == 0 else -step
        closes.append(closes[-1] * (1.0 + signed_step))
    return pd.DataFrame(
        {"Close": closes},
        index=pd.DatetimeIndex(trailing_sessions(end, len(closes))),
    )


def make_market_bar(
    ticker: str,
    session: date,
    close: Decimal = Decimal("100"),
    *,
    open_price: Decimal | None = None,
    high: Decimal | None = None,
    low: Decimal | None = None,
    source: str = "fixture",
    fetched_at: datetime | None = None,
) -> MarketBar:
    o = open_price if open_price is not None else close
    return MarketBar(
        ticker=ticker,
        session=session,
        open=o,
        high=high if high is not None else max(o, close) + Decimal("1"),
        low=low if low is not None else max(Decimal("0.01"), min(o, close) - Decimal("1")),
        close=close,
        source=source,
        fetched_at=fetched_at or after_close(session),
        adjusted=False,
    )


def make_account_snapshot(
    ledger: Any,
    epoch_id: str,
    session: date,
    valuation_at: datetime | None = None,
) -> AccountSnapshot:
    account = ledger.account_state()
    zero = Decimal("0")
    return AccountSnapshot(
        snapshot_id=f"fixture-{ledger.cohort_id}-{session.isoformat()}",
        cohort_id=ledger.cohort_id,
        epoch_id=epoch_id,
        session=session,
        valuation_at=valuation_at or after_close(session),
        cash=account.cash,
        long_market_value=account.long_market_value,
        short_liability=account.short_liability,
        gross_exposure=account.long_market_value + account.short_liability,
        net_exposure=account.long_market_value - account.short_liability,
        margin_used=account.margin_used,
        buying_power=account.buying_power,
        realized_pnl=zero,
        unrealized_pnl=zero,
        gross_equity=account.net_equity,
        slippage_cost=zero,
        commission_cost=zero,
        other_fees=zero,
        borrow_cost=zero,
        financing_cost=zero,
        dividend_cash=zero,
        net_equity=account.net_equity,
        high_water_mark=account.high_water_mark,
        valid=True,
        invalid_reason="",
    )


def empty_data_acquisition(
    config: GenerationConfig = DEFAULT_GENERATION_CONFIG,
    price_source: Any = None,
) -> DataAcquisitionService:
    return DataAcquisitionService(config, registry=DataSourceRegistry(), price_source=price_source)


_IBKR_SAMPLE_PATH = Path(__file__).resolve().parents[1] / "fixtures" / "real_payloads" / "ibkr_shortstock_usa_sample.txt"


def format_ibkr_shortstock_payload(
    observed_at: datetime,
    *,
    overrides: Mapping[str, tuple[str, str]] | None = None,
    extra_rows: Sequence[str] = (),
) -> str:
    """Render an exact-format IBKR ``usa.txt`` wire string stamped at ``observed_at``."""
    et_now = observed_at.astimezone(ET)
    base_lines = _IBKR_SAMPLE_PATH.read_text(encoding="utf-8").splitlines()
    header = base_lines[1]
    body = list(base_lines[2:-1])
    if overrides:
        norm_overrides = {str(k).strip().upper(): v for k, v in overrides.items()}
        updated: list[str] = []
        seen: set[str] = set()
        for line in body:
            parts = line.split("|")
            sym = parts[0].strip().upper()
            if sym in norm_overrides:
                fee_pct, avail = norm_overrides[sym]
                parts[6] = fee_pct
                parts[7] = avail
                updated.append("|".join(parts))
                seen.add(sym)
            else:
                updated.append(line)
        for sym, (fee_pct, avail) in sorted(norm_overrides.items()):
            if sym not in seen:
                updated.append(f"{sym}|USD|{sym} CORP|999999|XXXXXXX99999|3.5000|{fee_pct}|{avail}|BBG000TEST01|")
        body = updated
    body.extend(extra_rows)
    return "\n".join([f"#BOF|{et_now:%Y.%m.%d}|{et_now:%H:%M:%S}", header, *body, f"#EOF|{len(body)}"]) + "\n"


def offline_borrow_source(
    now_or_fn: datetime | Callable[[], datetime] | None = None,
    *,
    overrides: Mapping[str, tuple[str, str]] | None = None,
    extra_rows: Sequence[str] = (),
) -> IBKRBorrowSource:
    """Return a real ``IBKRBorrowSource`` parsing real offline IBKR wire text (zero sockets)."""

    class _OfflineIBKRBorrowSource(IBKRBorrowSource):
        def fetch_snapshot(self, now: datetime | None = None) -> BorrowSnapshot:
            instant = (
                now
                if now is not None
                else (now_or_fn() if callable(now_or_fn) else (now_or_fn or datetime.now(timezone.utc)))
            )
            return parse_ibkr_shortstock_usa(
                format_ibkr_shortstock_payload(instant, overrides=overrides, extra_rows=extra_rows),
                fetched_at=instant,
                max_age=self._max_age,
            )

    return _OfflineIBKRBorrowSource()
