"""Render the immutable metric-v2 generation report as a self-contained email."""

from __future__ import annotations

from html import escape
import math
from typing import Any, Iterable
from tradingagents.strategies.metrics.availability import ratio_display, RATIO_REQUIREMENTS

from tradingagents.dashboard import data_loaders as dl
from tradingagents.dashboard.benchmark_tables import (
    ETF_COMPARISON_TITLE, ETF_COMPARISON_DISCLOSURE, ETF_COMPARISON_COLUMNS, etf_comparison_rows,
)

HEADLINE_TITLE = "Four $100k horizon books"
PANEL_LABEL = "Equal-weighted scenario panel"
DEPENDENCE_DISCLOSURE = (
    "Dependent scenario portfolios: shared signals and market data mean the "
    "books are not independent observations and are not combined fund AUM."
)
STRESS_TEST_LABEL = "$5k/$10k/$50k concentration stress tests"
SHARPE_LABEL = "Annualized daily net Sharpe"
INFORMATION_RATIO_LABEL = "Annualized matched-benchmark information ratio"
ACCURACY_LABEL = "Directional accuracy (5 XNYS sessions)"
INSUFFICIENT_HISTORY = RATIO_REQUIREMENTS


def _pct(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return "—"
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return "—"
    return f"{numeric:+.2%}" if math.isfinite(numeric) else "—"


def _metric(value: Any, *, insufficient: bool = False) -> str:
    fallback = INSUFFICIENT_HISTORY if insufficient else "—"
    if value is None or isinstance(value, bool):
        return fallback
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return fallback
    return f"{numeric:.2f}" if math.isfinite(numeric) else fallback


def _book_rows(books: dict[str, Any]) -> str:
    rows = []
    for cohort_id, book in sorted(books.items()):
        rows.append(
            "<tr>"
            f"<td>{escape(cohort_id)}</td>"
            f"<td>{_pct(book.get('total_return'))}</td>"
            f"<td>{escape(ratio_display(book, 'annualized_daily_net_sharpe'))}</td>"
            f"<td>{escape(ratio_display(book, 'annualized_matched_information_ratio'))}</td>"
            f"<td>{_pct(book.get('directional_accuracy_5d'))}</td>"
            f"<td>{escape(str(book.get('valid_sessions', '—')))}</td>"
            "</tr>"
        )
    return (
        "".join(rows)
        or '<tr><td colspan="6">No governed metric books available.</td></tr>'
    )


def _evidence_rows(books: dict[str, Any]) -> str:
    rows = []
    for cohort_id, book in sorted(books.items()):
        rows.append(
            "<tr>"
            f"<td>{escape(cohort_id)}</td><td>{escape(str(book.get('valuation_at', 'Unavailable')))}</td>"
            f"<td>{escape(str(book.get('benchmark_at', 'Unavailable')))}</td>"
            f"<td>{_pct(book.get('matched_benchmark_return'))}</td>"
            f"<td>{_metric(book.get('gross_weight'))}</td><td>{_metric(book.get('net_weight'))}</td>"
            f"<td>{escape(str(book.get('cumulative_costs', 'Unavailable')))}</td>"
            "</tr>"
        )
    return (
        "".join(rows)
        or '<tr><td colspan="7">No governed metric evidence available.</td></tr>'
    )


def _benchmark_rows(series: dict[str, Any]) -> str:
    rows = []
    for cohort_id, item in sorted(series.items()):
        benchmarks = item.get("benchmarks", {}) if isinstance(item, dict) else {}
        for symbol in sorted({"SPY", "BIL", "VTI", "VT"} | set(benchmarks)):
            observations = (
                benchmarks.get(symbol, []) if isinstance(benchmarks, dict) else []
            )
            latest = observations[-1] if observations else {}
            rows.append(
                f"<tr><td>{escape(cohort_id)}</td><td>{escape(symbol)}</td>"
                f"<td>{escape(str(latest.get('observed_at', 'Unavailable')))}</td>"
                f"<td>{escape(str(latest.get('close', 'Unavailable')))}</td></tr>"
            )
    return (
        "".join(rows)
        or '<tr><td colspan="4">Persisted benchmark observations unavailable.</td></tr>'
    )


def _etf_comparison_table(report: dict[str, Any]) -> str:
    header = "".join(f"<th>{escape(column)}</th>" for column in ETF_COMPARISON_COLUMNS)
    rows = "".join("<tr>" + "".join(f"<td>{escape(row[column])}</td>" for column in ETF_COMPARISON_COLUMNS) + "</tr>"
                   for row in etf_comparison_rows(report))
    return f"<table><thead><tr>{header}</tr></thead><tbody>{rows}</tbody></table>"


def _report_section(report: dict[str, Any]) -> str:
    epoch = report.get("epoch") or {}
    panel = report.get("scenario_panel")
    panel_value = _pct(panel.get("total_return")) if panel else "Unavailable"
    panel_note = (
        ""
        if panel
        else escape(str(report.get("scenario_panel_unavailable_reason", "unavailable")))
    )
    headline = dict(report.get("headline_books", {}) or {})
    stress = dict(report.get("stress_tests", {}) or {})
    series = dict(report.get("cohort_series", {}) or {})
    epoch_id = epoch.get("epoch_id", "No available metric epoch")
    return f"""
    <section>
      <h2>{HEADLINE_TITLE}</h2>
      <p><strong>{PANEL_LABEL}:</strong> {panel_value} {panel_note}</p>
      <p class="muted">{DEPENDENCE_DISCLOSURE}</p>
      <p class="muted">Metric epoch: {escape(str(epoch_id))}; Schema v2.</p>
      <table><thead><tr><th>Book</th><th>Net return</th><th>{SHARPE_LABEL}</th><th>{INFORMATION_RATIO_LABEL}</th><th>{ACCURACY_LABEL}</th><th>Valid sessions</th></tr></thead>
      <tbody>{_book_rows(headline)}</tbody></table>
    </section>
    <section>
      <h2>{ETF_COMPARISON_TITLE}</h2>
      <p class="muted">{ETF_COMPARISON_DISCLOSURE}</p>
      {_etf_comparison_table(report)}
    </section>
    <section>
      <h2>{STRESS_TEST_LABEL}</h2>
      <p class="muted">These are concentration stress tests, not combined capital or fund AUM.</p>
      <table><thead><tr><th>Book</th><th>Net return</th><th>{SHARPE_LABEL}</th><th>{INFORMATION_RATIO_LABEL}</th><th>{ACCURACY_LABEL}</th><th>Valid sessions</th></tr></thead>
      <tbody>{_book_rows(stress)}</tbody></table>
    </section>
    <section>
      <h2>Persisted valuation, benchmark, exposure, and cost evidence</h2>
      <table><thead><tr><th>Book</th><th>Valuation timestamp</th><th>Benchmark timestamp</th><th>Matched benchmark return</th><th>Gross exposure</th><th>Net exposure</th><th>Costs</th></tr></thead>
      <tbody>{_evidence_rows({**headline, **stress})}</tbody></table>
      <h3>Persisted benchmark observations (SPY/BIL/VTI/VT)</h3>
      <table><thead><tr><th>Book</th><th>Benchmark</th><th>Benchmark timestamp</th><th>Close</th></tr></thead>
      <tbody>{_benchmark_rows(series)}</tbody></table>
    </section>"""


def _render_one_generation(gen_meta: dict[str, Any], date: str) -> str:
    report = gen_meta.get("metric_report")
    if report is None:
        report = dl.load_generation_metrics(gen_meta["gen_id"], gen_meta["state_dir"])
    description = escape(str(gen_meta.get("description", "")))
    return f'<div class="gen"><h1>{escape(str(gen_meta.get("gen_id", "?")))}</h1><p>{escape(date)} {description}</p>{_report_section(report)}</div>'


def render_dashboard_html(
    gen_metadatas: Iterable[dict[str, Any]], date: str
) -> str:
    """Render only persisted metric-v2 evidence."""
    gens = list(gen_metadatas)
    body = (
        "".join(_render_one_generation(item, date) for item in gens)
        if gens
        else "<p>No active generations to report.</p>"
    )
    return f"""<!doctype html><html><head><title>EventEdge Daily — {escape(date)}</title><style>
body{{background:#0e1117;color:#fafafa;font:14px sans-serif;margin:auto;max-width:900px;padding:24px}} section,.gen{{background:#1a1d24;padding:16px;margin:16px 0;border-radius:8px}} table{{width:100%;border-collapse:collapse}}th,td{{padding:8px;border-bottom:1px solid #333;text-align:left}}.muted{{color:#a1a1aa}}
</style></head><body><h1>EventEdge Daily</h1>{body}</body></html>"""
