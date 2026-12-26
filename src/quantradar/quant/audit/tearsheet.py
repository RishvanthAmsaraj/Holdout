"""Tearsheets (P3-11): the certification report as JSON and as one self-contained HTML page (inline SVG
charts, no scripts, every string escaped)."""

from __future__ import annotations

import html
import json
import math
from collections.abc import Sequence
from typing import Any

VERDICT_COLOURS = {"PASS": "#1a7f37", "WARN": "#9a6700", "FAIL": "#cf222e"}


def _fmt(value: Any) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, float):
        return "n/a" if not math.isfinite(value) else f"{value:,.4g}"
    return str(value)


def _polyline(values: Sequence[float], width: int, height: int, pad: int = 4) -> str:
    vals = [v for v in values if v is not None and math.isfinite(v)]
    if len(vals) < 2:
        return ""
    lo, hi = min(vals), max(vals)
    span = hi - lo or 1.0
    step = (width - 2 * pad) / (len(vals) - 1)
    pts = " ".join(
        f"{pad + i * step:.1f},{height - pad - (v - lo) / span * (height - 2 * pad):.1f}" for i, v in enumerate(vals)
    )
    return f'<polyline fill="none" stroke="currentColor" stroke-width="1.5" points="{pts}"/>'


def svg_chart(values: Sequence[float], title: str, width: int = 720, height: int = 180) -> str:
    stride = max(1, len(values) // 1500)  # keep the page small for long histories
    line = _polyline(list(values)[::stride], width, height)
    return (
        f'<figure><figcaption>{html.escape(title)}</figcaption><svg role="img" aria-label="{html.escape(title)}" '
        f'viewBox="0 0 {width} {height}" width="100%" height="{height}">{line}</svg></figure>'
    )


def _table(rows: Sequence[tuple[str, Any]]) -> str:
    body = "".join(f"<tr><th>{html.escape(k)}</th><td>{html.escape(_fmt(v))}</td></tr>" for k, v in rows)
    return f"<table>{body}</table>"


def render_html(report: dict[str, Any]) -> str:
    verdict = str(report.get("verdict", "FAIL"))
    colour = VERDICT_COLOURS.get(verdict, "#57606a")
    metrics = report.get("metrics", {})
    reasons = "".join(f"<li>{html.escape(r)}</li>" for r in report.get("reasons", [])) or "<li>none</li>"
    flags = ", ".join(report.get("data_flags", [])) or "none"
    regimes = "".join(
        "<tr>"
        + "".join(
            f"<td>{html.escape(_fmt(g.get(k)))}</td>"
            for k in ("regime", "bars", "share", "ann_return", "sharpe", "counted")
        )
        + "</tr>"
        for g in report.get("regimes", [])
    )
    thresholds = _table(sorted(report.get("policy", {}).items()))
    costs = _table(sorted(report.get("costs", {}).items()))
    signals = report.get("radar_signals") or {}
    notes = (
        "Radar signals per symbol: " + html.escape(", ".join(f"{k} {v}" for k, v in sorted(signals.items()))) + "<br>\n"
        if signals
        else ""
    )
    influence = report.get("radar_influence_by_symbol") or {}
    if influence:  # the share of bars the radar changed, per symbol (N6, R3r4-03)
        shares = ", ".join(f"{k} {_fmt(float(v))}" for k, v in sorted(influence.items()))
        notes += "Radar influence per symbol (share of bars it changed): " + html.escape(shares) + "<br>\n"
    for c in report.get("columns") or []:  # what each extra column the strategy reads rests on (R3r7-09)
        notes += f"Column {html.escape(str(c.get('column')))}: {html.escape(str(c.get('basis')))}"
        notes += (f" ({html.escape(str(c['by']))})" if c.get("by") else "") + "<br>\n"
    stats = _table(
        [
            ("Annualised Sharpe (net)", metrics.get("sharpe")),
            ("PSR (SR > 0)", report.get("psr")),
            ("DSR", report.get("dsr")),
            ("Trials (registry)", report.get("n_trials")),
            ("Versions of the code among them", report.get("n_versions")),
            ("Results compared (PBO, selection)", report.get("n_compared")),
            ("Families behind the trials", ", ".join(report.get("families") or []) or None),
            ("Datasets the families were evaluated on", report.get("n_datasets")),
            ("Prices", "adjusted for later splits and dividends" if report.get("adjusted", True) else "as paid"),
            ("PBO (CSCV)", report.get("pbo")),
            ("Median OOS Sharpe (CPCV, annualised)", report.get("median_oos_sharpe")),
            ("Minimum track record (bars)", report.get("min_track_record")),
            ("Bars", report.get("n_bars")),
            ("Closed trades", report.get("n_trades")),
            ("Max drawdown", metrics.get("max_drawdown")),
            ("CAGR", metrics.get("cagr")),
            ("Total costs", metrics.get("costs_total")),
            ("Look-ahead audit", report.get("lookahead")),
            ("Event / vectorised parity", report.get("parity")),
            ("Radar influence (lowest symbol)", report.get("radar_influence")),
            ("Perpetual-futures carry", report.get("perpetual")),
            ("Orders decided", ", ".join(report.get("orders") or []) or None),
            ("Capital the costs are for", report.get("capital")),
            ("Policy hash", report.get("policy_hash")),
        ]
    )
    title = f"{report.get('strategy_id')} {report.get('strategy_version', '')}".strip()
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Certification: {html.escape(title)}</title>
<style>
body{{font:14px/1.45 system-ui,-apple-system,Segoe UI,sans-serif;max-width:860px;margin:2rem auto;padding:0 1rem;
color:#1f2328}} h1{{font-size:1.4rem}} .verdict{{display:inline-block;padding:.2rem .7rem;border-radius:4px;
color:#fff;background:{colour};font-weight:600}} table{{border-collapse:collapse;margin:.5rem 0 1.2rem}}
th,td{{text-align:left;padding:.25rem .8rem;border-bottom:1px solid #d0d7de}} figure{{margin:1rem 0;color:#0969da}}
figcaption{{color:#57606a;font-size:.85rem}} code{{font-size:.85rem}}
</style></head><body>
<h1>{html.escape(title)} <span class="verdict">{html.escape(verdict)}</span></h1>
<p>Parameters: <code>{html.escape(json.dumps(report.get("params", {}), sort_keys=True))}</code><br>
Data flags: {html.escape(flags)}<br>
Data: {html.escape(str(report.get("dataset") or "unlabelled"))}, {html.escape(", ".join(report.get("symbols", [])))}
from {html.escape(str(report.get("start", "")))} to {html.escape(str(report.get("end", "")))}
(fingerprint <code>{html.escape(str(report.get("data_hash", "")))}</code>)<br>
{notes}Trial registry: <code>{html.escape(str(report.get("trial_registry", "")))}</code><br>
Certified at {html.escape(str(report.get("created_at", "")))}</p>
<h2>Why</h2><ul>{reasons}</ul>
<h2>Statistics (net of costs)</h2>{stats}
{svg_chart(report.get("equity", []), "Equity (net)")}
{svg_chart(report.get("drawdown", []), "Drawdown")}
<h2>Regimes</h2><table><tr><th>Regime</th><th>Bars</th><th>Share</th><th>Ann. return</th><th>Sharpe</th>
<th>Counted</th></tr>{regimes}</table>
<h2>Cost model ({html.escape(str(report.get("asset_class", "")))} default or costlier)</h2>{costs}
<h2>Policy thresholds</h2>{thresholds}
</body></html>
"""
