"""Sink contract and the shared plain-text templates.

Sinks receive a typed ``RadarAlertEvent`` and render it themselves; the engine never pre-formats chat
text. Delivery is at-least-once (the outbox retries), so every sink passes the ``alert_id`` along as an
idempotency key. Alerts never contain position sizing.
"""

from __future__ import annotations

from string import Template
from typing import Protocol

from quantradar.core.events import RadarAlertEvent
from quantradar.radar.sanitize import scrub

SCHEMA = "radar.alert.v1"


class SinkError(RuntimeError):
    def __init__(self, message: str, *, retryable: bool = True, retry_after_s: float | None = None) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.retry_after_s = retry_after_s


class Sink(Protocol):
    name: str

    async def send(self, alert: RadarAlertEvent) -> None: ...


SIGNAL_TEMPLATE = Template("$title\n$thesis\nHorizon: $horizon$levels$track")
TRIGGER_TEMPLATE = Template("$title\n$thesis")
DIGEST_TEMPLATE = Template("$title\n$meta$sections")


def _fmt(value: float | None) -> str:
    return "-" if value is None else f"{value:,.6g}"


def title(alert: RadarAlertEvent) -> str:
    if alert.kind == "signal":
        direction = alert.direction.value.upper() if alert.direction else "?"
        conv = f"{alert.conviction:.0%}" if alert.conviction is not None else "?"
        return f"Signal: {alert.symbol} {direction} (conviction {conv})"
    if alert.kind == "trigger" and alert.trigger:
        return f"{'Stop touched' if alert.trigger.trigger == 'STOP' else 'Target reached'}: {alert.symbol}"
    return "Daily radar digest"


def _line(value: object) -> str:
    """One clean line: a field can never add lines (a forged "SYSTEM:" line) or carry hidden characters."""
    return str(scrub("" if value is None else str(value)))


def render_text(alert: RadarAlertEvent) -> str:
    """Plain text (title on the first line); callers escape it for their own markup dialect. Every field is
    rendered as one scrubbed line, so the template alone decides the line structure."""
    if alert.kind == "signal":
        lv = alert.levels
        levels = f"\nEntry {_fmt(lv.entry)} | Stop {_fmt(lv.stop)} | Target {_fmt(lv.target)}" if lv.entry else ""
        tr = alert.track_record
        unscored = f" ({tr.n_unscored} more had no recorded price)" if tr and tr.n_unscored else ""
        track = ""
        if tr and tr.n and tr.hit_rate_net is not None:
            track = (
                f"\nTrack record ({tr.horizon}, net of costs): {tr.hit_rate_net:.0%} hit rate over {tr.n} signals"
                f"{unscored}"
            )
        elif tr and tr.n_unscored:  # none scored yet: say so, with the unscored count next to n (round 4 N5)
            track = f"\nTrack record ({tr.horizon}, net of costs): no scored signals yet{unscored}"
        return SIGNAL_TEMPLATE.substitute(
            title=_line(title(alert)),
            thesis=_line(alert.thesis),
            horizon=_line(alert.horizon),
            levels=levels,
            track=track,
        )
    if alert.kind == "trigger":
        return TRIGGER_TEMPLATE.substitute(title=_line(title(alert)), thesis=_line(alert.thesis))
    meta = " | ".join(_line(m) for m in alert.sections.get("meta", []))
    sections = "\n".join(
        f"\n{_line(name.replace('_', ' ').capitalize())}:\n" + "\n".join(f"- {_line(line)}" for line in lines)
        for name, lines in alert.sections.items()
        if name != "meta"
    )
    return DIGEST_TEMPLATE.substitute(title=title(alert), meta=meta, sections=sections)


def legacy_record(alert: RadarAlertEvent) -> dict[str, str]:
    """The legacy ``alerts_queue.txt`` line (kind/title/body) plus ``alert_id`` and ``schema``."""
    text = render_text(alert)
    head, _, body = text.partition("\n")
    return {"kind": alert.kind, "title": head, "body": body, "alert_id": alert.alert_id, "schema": SCHEMA}
