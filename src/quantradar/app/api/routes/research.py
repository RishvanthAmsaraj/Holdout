"""Certification reports, what was tried for them, and their tearsheets (rendered server-side with escaped text, served
sandboxed)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

import numpy as np
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

from quantradar.app.api.main import AppContext
from quantradar.app.api.security import TEARSHEET_CSP
from quantradar.core.clock import bar_day
from quantradar.core.storage.sqlite import session
from quantradar.quant.audit.tearsheet import render_html
from quantradar.quant.audit.trials import TrialRegistry

router = APIRouter(prefix="/certifications", tags=["research"])

SUMMARY_KEYS = (
    "strategy_id", "strategy_version", "params", "verdict", "reasons", "data_flags", "dsr", "psr", "pbo",
    "median_oos_sharpe", "n_trials", "n_bars", "n_trades", "lookahead", "asset_class", "dataset", "symbols",
    "start", "end", "radar_influence", "radar_influence_by_symbol", "families", "parity", "perpetual",
    "created_at", "metrics", "regimes", "min_track_record", "policy",
    "held_back",
)  # fmt: skip


def _rows(ctx: AppContext, limit: int, row_id: int | None = None) -> list[Any]:
    if not ctx.certifications_db.is_file():
        return []
    with session(ctx.certifications_db) as conn:
        if row_id is not None:
            return conn.execute(
                "SELECT id, report_json, policy_hash FROM certifications WHERE id = ?", (row_id,)
            ).fetchall()
        return conn.execute(
            "SELECT id, report_json, policy_hash FROM certifications ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()


def _days(report: Mapping[str, Any]) -> dict[str, Any]:
    """The first and the last day of the bars: a daily one is named by its own day, not by the moment it ended. An old
    certificate that does not say so much is given as it is (R5h-02)."""
    try:
        told = [datetime.fromisoformat(str(report[k])) for k in ("start", "end")]
        between = max(1, int(report["n_bars"]) - 1)
    except (KeyError, TypeError, ValueError):
        return {k: report.get(k) for k in ("start", "end")}
    first, last = (at if at.tzinfo else at.replace(tzinfo=UTC) for at in told)
    daily = last - first >= timedelta(hours=20) * between
    return {k: (bar_day(at) if daily else at.date()).isoformat() for k, at in (("start", first), ("end", last))}


@router.get("")
def certifications(request: Request, limit: int = Query(20, ge=1, le=200)) -> dict[str, Any]:
    """The most recent certification reports (newest first), summarised."""
    out = []
    for row in _rows(request.app.state.ctx, limit):
        report = json.loads(row["report_json"])
        told = {k: report.get(k) for k in SUMMARY_KEYS} | _days(report)
        out.append({"id": row["id"], "policy_hash": row["policy_hash"], **told})
    return {"count": len(out), "certifications": out}


@router.get("/{row_id}/tried")
def tried(request: Request, row_id: int, points: int = Query(160, ge=10, le=1000)) -> dict[str, Any]:
    """Every variant tried on the certification's bars, as the return it had added up to by each of at most ``points``
    moments, evenly spaced; the certified one is marked."""
    ctx: AppContext = request.app.state.ctx
    rows = _rows(ctx, 1, row_id)
    if not rows:
        raise HTTPException(status_code=404, detail="no such certification")
    report = json.loads(rows[0]["report_json"])
    path = ctx.data_dir / "research" / "trials.db"
    out = []
    for trial, returns in TrialRegistry(path).tried(report["families"], report["data_hash"]) if path.is_file() else []:
        curve = np.cumprod(1.0 + returns) - 1.0
        at = np.unique(np.linspace(0, len(curve) - 1, min(points, len(curve))).round().astype(int))
        chosen = trial.family == report["strategy_id"] and trial.params == report["params"]
        out.append(
            {
                "family": trial.family,
                "params": trial.params,
                "sharpe": trial.sharpe,
                "chosen": chosen,
                "curve": [round(float(x), 6) for x in curve[at]],
            }
        )
    return {"count": len(out), **_days(report), "tried": out}


@router.get("/{row_id}/tearsheet", response_class=HTMLResponse)
def tearsheet(request: Request, row_id: int) -> HTMLResponse:
    rows = _rows(request.app.state.ctx, 1, row_id)
    if not rows:
        raise HTTPException(status_code=404, detail="no such certification")
    page = render_html(json.loads(rows[0]["report_json"]))
    return HTMLResponse(page, headers={"Content-Security-Policy": TEARSHEET_CSP})
