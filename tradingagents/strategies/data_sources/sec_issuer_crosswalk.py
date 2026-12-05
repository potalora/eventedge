"""Offline builder for an optional SEC legal-name crosswalk JSON.

SEC ``data.sec.gov/files/company_tickers.json`` has only ``cik_str``, ``ticker``,
and ``title`` — NO UEIs. Output populates ``verified_legal_name_issuers`` ONLY;
native 12-char ``recipient_uei`` from USASpending remains mandatory at match time.
Never auto-fetched during ``eventedge run``.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
from typing import Any, Iterable, Mapping

from tradingagents.strategies.data_sources.award_identity import canonical_crosswalk_sha256, load_verified_crosswalk
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.http_client import stream_bounded_bytes
from tradingagents.strategies.orchestration._io import atomic_write_text, load_json_strict

SEC_COMPANY_TICKERS_URL = "https://data.sec.gov/files/company_tickers.json"
SEC_USER_AGENT_ENV = "EVENTEDGE_SEC_USER_AGENT"
REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_OUTPUT_PATH = Path.home() / ".cache" / "eventedge" / "govt_contracts_sec_crosswalk.json"
_TICKER_RE = re.compile(r"^[A-Z0-9][A-Z0-9.-]{0,15}$")


def canonical_legal_name(value: object) -> str:
    """Normalize exact legal entity name for deterministic lookup (never substring)."""
    if not isinstance(value, str):
        return ""
    text = re.sub(r"\s+-\s+", " ", re.sub(r"[,]", " ", value.strip().upper()))
    return " ".join(tok.rstrip(".") for tok in text.split() if tok.rstrip("."))


def fetch_sec_company_tickers(
    *, user_agent: str | None = None, timeout: float = 30.0, max_bytes: int = 8 * 1024 * 1024, client: Any = None,
) -> dict[str, Any]:
    """Fetch SEC ``company_tickers.json``; requires ``EVENTEDGE_SEC_USER_AGENT``."""
    ua = (user_agent if user_agent is not None else os.environ.get(SEC_USER_AGENT_ENV, "")).strip()
    if not ua:
        raise SourceFetchError(f"{SEC_USER_AGENT_ENV} is required for SEC EDGAR requests", reason_code="provider_error")
    status, _, body = stream_bounded_bytes(
        SEC_COMPANY_TICKERS_URL, headers={"User-Agent": ua, "Accept": "application/json"},
        timeout=timeout, max_bytes=max_bytes, provider="sec_edgar", client=client,
    )
    if status != 200:
        raise SourceFetchError("SEC company_tickers request failed", reason_code="http_error", http_status=status)
    try:
        decoded = body.decode("utf-8")
        if not decoded.lstrip().startswith("{"):
            raise ValueError("expected JSON object")
        payload = load_json_strict(decoded, max_bytes=max_bytes)
    except (UnicodeDecodeError, ValueError):
        raise SourceFetchError("SEC company_tickers response invalid", reason_code="invalid_response") from None
    if not isinstance(payload, dict):
        raise SourceFetchError("SEC company_tickers response invalid", reason_code="invalid_response")
    return payload


def build_sec_legal_name_crosswalk(
    raw_tickers: Mapping[str, Any] | Iterable[Mapping[str, Any]],
    *, base_crosswalk: Mapping[str, Any] | None = None, reviewed_on: str | None = None,
) -> dict[str, Any]:
    """Build hash-verifiable crosswalk JSON; omits ambiguous/duplicate legal names."""
    if isinstance(raw_tickers, Mapping):
        rows: Iterable[Any] = raw_tickers.values()
    elif isinstance(raw_tickers, (list, tuple)):
        rows = raw_tickers
    else:
        raise ValueError("raw_tickers must be a mapping or sequence of SEC issuer records")
    stamp = reviewed_on or datetime.now(timezone.utc).date().isoformat()
    base = load_verified_crosswalk() if base_crosswalk is None else base_crosswalk
    base_legal = dict(base.get("verified_legal_name_issuers") or {})
    seen, ambiguous, rows_seen, invalid = {}, set(), 0, 0
    for row in rows:
        rows_seen += 1
        if not isinstance(row, Mapping) or isinstance(row.get("cik_str"), bool) or not isinstance(row.get("cik_str"), (int, str)):
            invalid += 1
            continue
        cik_digits = str(row["cik_str"]).strip()
        ticker = row["ticker"].strip().upper() if isinstance(row.get("ticker"), str) else ""
        title = row["title"].strip() if isinstance(row.get("title"), str) else ""
        canon = canonical_legal_name(title)
        if not cik_digits.isdigit() or len(cik_digits) > 10 or not canon or not _TICKER_RE.fullmatch(ticker):
            invalid += 1
            continue
        if canon in ambiguous:
            continue
        if canon in seen:
            del seen[canon]
            ambiguous.add(canon)
            continue
        cik = f"{int(cik_digits):010d}"
        seen[canon] = {
            "cik": cik, "issuer_name": title, "reviewed_on": stamp, "ticker": ticker,
            "provenance": [f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={cik}", SEC_COMPANY_TICKERS_URL],
        }
    merged = {**seen, **base_legal}
    return {
        "version": f"govt_contracts_sec_legal_names_{stamp}",
        "base_crosswalk_version": str(base.get("base_crosswalk_version") or base.get("version") or "none"),
        "verified_uei_issuers": dict(base.get("verified_uei_issuers") or {}),
        "verified_uei_no_listed_target": dict(base.get("verified_uei_no_listed_target") or {}),
        "verified_legal_name_issuers": dict(sorted(merged.items())),
        "metadata": {
            "source": SEC_COMPANY_TICKERS_URL, "generated_on": stamp, "contains_ueis": False,
            "uei_requirement": "SEC company_tickers.json contains only cik_str/ticker/title and NO UEIs; native 12-char recipient_uei remains mandatory at match time.",
            "rows_seen": rows_seen, "sec_entries_added": len(merged) - len(base_legal),
            "preserved_base_legal_names": len(base_legal),
            "ambiguous_or_duplicate_omitted": len(ambiguous), "invalid_rows_skipped": invalid,
        },
    }


def write_sec_crosswalk(
    doc: Mapping[str, Any], output_path: Path | str = DEFAULT_OUTPUT_PATH, *, repo_root: Path | str = REPO_ROOT,
) -> tuple[Path, Path, str]:
    """Write crosswalk JSON + ``.sha256`` sidecar strictly outside ``repo_root``."""
    raw_target = Path(output_path).expanduser()
    if raw_target.is_symlink():
        raise ValueError(f"Refusing to write SEC crosswalk through symlink: {raw_target}")
    target, root = raw_target.resolve(), Path(repo_root).expanduser().resolve()
    if target == root or target.is_relative_to(root):
        raise ValueError(f"Refusing to write SEC crosswalk inside repository tree: {target}")
    sidecar = target.with_name(f"{target.name}.sha256")
    if sidecar.is_symlink():
        raise ValueError(f"Refusing to write SHA-256 sidecar through symlink: {sidecar}")
    digest = canonical_crosswalk_sha256(doc)
    payload = json.dumps(doc, sort_keys=True, separators=(",", ":"), allow_nan=False)
    atomic_write_text(target, payload)
    atomic_write_text(sidecar, f"{digest}  {target.name}\n")
    return target, sidecar, digest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build offline SEC legal-name crosswalk outside the repo.")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUTPUT_PATH, help="Output JSON path outside repo.")
    target, sidecar, digest = write_sec_crosswalk(build_sec_legal_name_crosswalk(fetch_sec_company_tickers()), parser.parse_args(argv).out)
    print(json.dumps({"path": str(target), "sha256_path": str(sidecar), "sha256": digest}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
