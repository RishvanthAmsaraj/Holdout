"""What a halt does at the brokers (SPEC 4.4, layer 4), and how it starts when little works.

- **Every broker at the same time, under one deadline** (R4r1-12). One that hangs, or a locked store, holds up nothing
  elsewhere: each broker has a thread of its own, which asks first and books afterwards.
- At each: cancel our open orders; ask what else is open there, and cancel what is ours after all (the store closed
  it, or never knew it); wait for the confirmations; then close the positions, if that is wanted (``closing``).
- **Whatever is not certain is said**: an order that may still fill, one that is not ours, a position that is still
  held, a broker that could not be asked, a book in another mode.
- ``halt`` is the way in for the CLI and the API. It writes the halt file before it opens or reads anything else, then
  does what can be done with the parts that open: without the order store the brokers are still asked for open orders
  with ids like ours (R4r1-09, R4r1-10).
"""

from __future__ import annotations

import copy
import sqlite3
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path

from quantradar.core.clock import utcnow
from quantradar.core.storage.sqlite import hurry
from quantradar.core.types import ExecutionMode, OrderStatus
from quantradar.execution.closing import Closer
from quantradar.execution.desk import BrokerDesk, looks_ours, ref, why
from quantradar.execution.killswitch import (
    STORE_WAIT_S,
    HaltReport,
    KillSwitchError,
    Place,
    write_halt_file,
)
from quantradar.execution.oms import OMS
from quantradar.execution.orders import OPEN, OrderRecord, S
from quantradar.execution.records import later
from quantradar.execution.store import FILE_NAME
from quantradar.execution.wire import BrokerUpdate, OrderRef

HALT_WAIT_S = 20.0  # all brokers together: what is not confirmed by then is reported as open
CANCEL_WAIT_S = 5.0  # of which positions wait at most this long for the cancels before they are closed
POLL_S = 0.25  # then 0.5, 1 and 2
NO_ANSWER = "its broker has not answered"


class Halting:
    def __init__(self, oms: OMS, closer: Closer) -> None:
        self.oms, self.closer, self.book, self.mode = oms, closer, oms.book, oms.gate.mode

    def stop(self, reason: str, *, flatten: bool) -> list[Place]:
        """Cancel every open order at every broker, and close the positions of this mode if ``flatten``."""
        with later():  # the vault is asked once, by the kill switch, when all of this is done
            return self._stop(reason, flatten)

    def _stop(self, reason: str, flatten: bool) -> list[Place]:
        until, blind = time.monotonic() + HALT_WAIT_S, []
        try:
            orders = [r for r in self.book.open_orders() if r.purpose != "flatten"]
        except sqlite3.Error as exc:  # the brokers know what is open, and our ids have a form of their own
            orders, said = [], f"it cannot be read, so the brokers alone were asked: {why(exc)}"
            blind = [Place(self.mode.value, "order store", problems=[said])]
        jobs = []
        for mode, broker in self.oms.places():
            place = Place(mode.value, broker)
            mine = [r for r in orders if r.mode is mode and r.broker == broker and r.status is not S.NEW]
            place.may_fill = {r.order_id: NO_ANSWER for r in mine}
            place.filled = {r.order_id: str(r.filled_quantity) for r in mine}
            if flatten and mode is self.mode:
                place.left = self._held_at(mode, broker)
            visit = _Visit(self, place, mode, broker, mine, reason, flatten, until)
            job = threading.Thread(target=visit.run, name=f"halt {mode.value} {broker}", daemon=True)
            job.start()
            jobs.append((job, place))
        here = self._here(orders, reason, flatten, until)
        for job, place in jobs:
            job.join(max(until + 1.0 - time.monotonic(), 0.0))
            seen = copy.copy(place)  # a visit replaces what it says and never changes it, so this stays as it is
            if job.is_alive():
                seen.problems = [*seen.problems, f"it did not answer within {HALT_WAIT_S:g} s"]
            here.append(seen)
        return blind + here + ([] if blind else self._elsewhere({(p.mode, p.broker) for _, p in jobs}, flatten))

    def _held_at(self, mode: ExecutionMode, broker: str) -> dict[str, str]:
        """What our book holds there: left, until its broker has said otherwise."""
        try:
            return {s: f"{q} held, {NO_ANSWER}" for s, q in sorted(self.book.holdings(mode, broker).items())}
        except sqlite3.Error:  # that the store cannot be read is said already
            return {}

    def _here(self, orders: list[OrderRecord], reason: str, flatten: bool, until: float) -> list[Place]:
        """The orders that no real broker has: those not sent yet, and the simulated ones."""
        places: dict[tuple[str, str], Place] = {}
        for rec in orders:
            if rec.broker == "simulated" or rec.status is S.NEW:
                place = places.setdefault((rec.mode.value, "simulated"), Place(rec.mode.value, "simulated"))
                try:
                    after = self.oms.cancel_here(rec, reason)
                    if after.status is S.CANCELED:
                        place.cancelled.append(rec.order_id)
                    elif after.status in OPEN:  # it was sent meanwhile: whoever sends it takes it back
                        place.may_fill[rec.order_id] = f"it is {after.status.value} by now"
                except Exception as exc:
                    place.may_fill[rec.order_id] = why(exc)
        if self.oms.gate.route == "simulated":
            place = places.setdefault((self.mode.value, "simulated"), Place(self.mode.value, "simulated"))
            try:
                if flatten:
                    self.closer.close_out(None, place, reason, until=until)
                else:
                    place.held = {s: str(q) for s, q in sorted(self.book.holdings(self.mode).items())}
            except Exception as exc:
                place.problems.append(f"nothing was closed: {why(exc)}")
        return list(places.values())

    def _elsewhere(self, asked: set[tuple[str, str]], flatten: bool) -> list[Place]:
        """Books in other modes, at brokers that this terminal has no credentials for and no open orders with."""
        out = []
        for mode, broker in sorted(self.book.places()):
            held = {} if (mode.value, broker) in asked else self.book.holdings(mode, broker)
            if held:
                place = Place(mode.value, broker, held={s: str(q) for s, q in sorted(held.items())})
                if flatten and mode is not self.mode:
                    place.left = _not_from_here(place.held, mode, self.mode)
                out.append(place)
        return out


def _not_from_here(held: dict[str, str], mode: ExecutionMode, here: ExecutionMode) -> dict[str, str]:
    how = f"this terminal is in {here.value}: halt again with execution.mode {mode.value}"
    return {s: f"{q} held; {how}" for s, q in held.items()}


class _Visit:
    """One broker's part of a halt, on a thread of its own. It says what it knows as it goes (``place``), always by
    replacing, so whoever stops waiting can read it at any moment."""

    def __init__(
        self,
        halting: Halting,
        place: Place,
        mode: ExecutionMode,
        broker: str,
        mine: list[OrderRecord],
        reason: str,
        flatten: bool,
        until: float,
    ) -> None:
        self.halting, self.place, self.mode, self.broker = halting, place, mode, broker
        self.oms, self.book = halting.oms, halting.book
        self.mine, self.reason, self.flatten, self.until = mine, reason, flatten, until

    def run(self) -> None:
        with later(), hurry(STORE_WAIT_S):
            try:
                desk = self.oms.desk(self.mode, self.broker)
                self.place.venue = desk.adapter.venue
            except Exception as exc:
                self._problem(f"it cannot be asked: {why(exc)}")
                self.place.may_fill = dict.fromkeys(self.place.may_fill, "its broker cannot be asked")
                self.place.left = {
                    s: w.replace(NO_ANSWER, "its broker cannot be asked") for s, w in self.place.left.items()
                }
                return
            try:
                orders = self._cancel(desk)
                self._wait(desk, orders, min(self.until, time.monotonic() + CANCEL_WAIT_S))
                self._close(desk)
                unconfirmed = set(self.place.may_fill)
                self._wait(desk, orders, self.until)
                if self.place.left and set(self.place.may_fill) != unconfirmed:  # what stood in the way is gone
                    self._close(desk)
            except Exception as exc:  # none is expected: whatever is left is named already
                self._problem(why(exc))

    # ------------------------------------------------------------------ orders
    def _cancel(self, desk: BrokerDesk) -> list[OrderRecord]:
        """Ask for every cancel, and book the answers: the orders to follow from here on."""
        answers: dict[str, BrokerUpdate | None] = {}
        for rec in self.mine:  # ask first, whatever the store or the next one is doing
            try:
                answers[rec.order_id] = desk.asked_here(rec, desk.adapter.cancel)
            except Exception as exc:
                self._may_fill(rec.order_id, why(exc))
        others = self._others(desk)
        for rec in self.mine:
            if rec.order_id in answers:
                self._booked(desk, rec, answers[rec.order_id])
        return [*self.mine, *others]

    def _others(self, desk: BrokerDesk) -> list[OrderRecord]:
        """What is open there beside the orders we asked about. Those that are ours after all are cancelled too."""
        try:
            listed = desk.adapter.open_orders()
        except Exception as exc:
            self._problem(f"what else is open there cannot be listed: {why(exc)}")
            return []
        known, found = {r.client_order_id for r in self.mine}, []
        for u in listed:
            if u.client_order_id in known:
                continue
            rec = self._on_record(u.client_order_id)
            if rec is not None and rec.purpose == "flatten":  # a close, on its way
                continue
            if rec is None and not looks_ours(u.client_order_id):
                self.place.not_ours = [*self.place.not_ours, f"{u.symbol or 'order'} {u.broker_order_id}"]
                continue
            name = rec.order_id if rec is not None else f"client id {u.client_order_id}"
            try:
                asked = ref(rec) if rec is not None else OrderRef(u.client_order_id, u.broker_order_id, u.symbol)
                answer = desk.adapter.cancel(asked)
            except Exception as exc:
                self._may_fill(name, why(exc))
                continue
            if rec is not None:
                self._booked(desk, rec, answer)
                found.append(rec)
            elif answer is None or answer.status in OPEN:
                self._may_fill(name, "the store does not know it, and its cancel is not confirmed")
            else:
                self.place.cancelled = [*self.place.cancelled, name]
        return found

    def _on_record(self, client_order_id: str) -> OrderRecord | None:
        try:
            return self.book.by_client_id(client_order_id)
        except Exception:  # the store cannot be read: the form of its id must do
            return None

    def _booked(self, desk: BrokerDesk, rec: OrderRecord, answer: BrokerUpdate | None) -> None:
        """Book an answer. The broker's word counts, also where the store cannot take it now."""
        status: OrderStatus
        try:
            status = desk.answered(rec, answer).status
        except Exception as exc:
            status = answer.status if answer is not None else rec.status
            try:
                known = self.book.current(rec).status
            except Exception:
                known = rec.status
            if known is not status:
                self._problem(f"order {rec.order_id} is {status.value} there, which is not booked: {why(exc)}")
        left = {i: w for i, w in self.place.may_fill.items() if i != rec.order_id}
        if status in OPEN:
            unheard = "its broker does not know it (any more)" if answer is None else "its cancel is not confirmed"
            left[rec.order_id] = unheard
        elif status is S.CANCELED and rec.order_id not in self.place.cancelled:
            self.place.cancelled = [*self.place.cancelled, rec.order_id]
        self.place.may_fill = left

    def _wait(self, desk: BrokerDesk, orders: list[OrderRecord], until: float) -> None:
        """Until every cancel is confirmed, or there is no more time. An order that was on its way may be there now."""
        pause = POLL_S
        while time.monotonic() + pause <= until:
            open_ = [r for r in orders if r.order_id in self.place.may_fill]
            if not open_:
                return
            time.sleep(pause)
            pause = min(2 * pause, 2.0)
            for rec in open_:
                try:
                    now = self.book.current(rec)
                except Exception:
                    now = rec
                try:
                    call = desk.adapter.refresh if now.broker_order_id is not None else desk.adapter.cancel
                    self._booked(desk, now, desk.asked_here(now, call))
                except Exception as exc:
                    self._may_fill(rec.order_id, why(exc))

    # ------------------------------------------------------------------ positions
    def _close(self, desk: BrokerDesk) -> None:
        if self.flatten and self.mode is self.halting.mode:
            self.halting.closer.close_out(desk, self.place, self.reason, until=self.until)
            return
        held = {s: str(q) for s, q in sorted(self.book.holdings(self.mode, self.broker).items())}
        self.place.held = held
        if self.flatten and held:
            self.place.left = _not_from_here(held, self.mode, self.halting.mode)

    def _may_fill(self, name: str, reason: str) -> None:
        self.place.may_fill = {**self.place.may_fill, name: reason}

    def _problem(self, what: str) -> None:
        self.place.problems = [*self.place.problems, what]


# ---------------------------------------------------------------------- the way in
Engage = Callable[[Path | None], HaltReport]


def halt(data_dir: Path, actor: str, reason: str, engage: Engage) -> HaltReport:
    """Halt everything on ``data_dir``: the file first, then ``engage(store)``, which builds what it needs and engages
    the kill switch. ``store`` is None for the data directory's own, or the path of an empty one, to ask the brokers
    without it. Raises ``KillSwitchError`` for anything that did not work; routing is halted all the same."""
    failed = []
    traded_here = (data_dir / FILE_NAME).exists()
    try:
        write_halt_file(data_dir, f"{utcnow().isoformat()} {actor}: {reason}\n")
        done = f"halted by its file in {data_dir}"
    except OSError as exc:
        done = f"NOT HALTED by a file in {data_dir} ({exc})"
        failed.append(done)
    report: HaltReport | None = None
    with hurry(STORE_WAIT_S):
        try:
            report = engage(None)
        except KillSwitchError as exc:
            report = exc.report
            failed.append(str(exc))
        except Exception as exc:
            failed.append(f"{done}; the rest did not open: {why(exc)}")
            with tempfile.TemporaryDirectory(prefix="quantradar-halt-", ignore_cleanup_errors=True) as empty:
                try:
                    report = engage(Path(empty) / FILE_NAME)
                    failed.append("the brokers were asked without the order store: only orders with ids like ours")
                except KillSwitchError as again:
                    report = again.report
                    failed.append(f"without the order store: {again}")
                except Exception as again:
                    failed.append(f"nothing was cancelled: {why(again)}")
    if not traded_here:
        failed.append(
            f"there was no {FILE_NAME} in {data_dir}, so nothing traded there: is it the data directory of your "
            "trading process (QR_DATA_DIR, --data-dir)?"
        )
    if failed:
        raise KillSwitchError("; ".join(failed), report)
    assert report is not None
    return report
