"""Offline historical qualification fixture for reconciliation and fee tests.

The retired buy protocol is not shipped by the application. This fixture
reproduces historical broker/order evidence only with the synthetic broker.
"""

import asyncio
import time
import uuid

from kairos import htf, qualification_data, settlement
from kairos.alpaca_engine import AlpacaEngine
from kairos.alpaca_transport import PendingAlpacaData
from kairos.domain import TERMINAL, SafetyError, dec, floor
from kairos.fees import FeeUnavailable
from kairos.strategies import limit_price


class QualificationFixtureEngine(AlpacaEngine):
    async def qualify_paper(self, confirmation, previous_id=None):
        if self.kraken.session is not None:
            raise AssertionError("Historical qualification fixtures cannot connect to a broker")
        additional = confirmation == "ONE ADDITIONAL ALPACA PAPER ATTEMPT"
        recheck = confirmation == "ONE POST-FIX PAPER QUALIFICATION"
        fee_recheck = confirmation == "ONE FEE-FIX PAPER QUALIFICATION"
        recheck_key = (
            "paper-qualification-fee-recheck" if fee_recheck else "paper-qualification-recheck"
        )
        no_submit = confirmation == "ONE NO-SUBMISSION PAPER QUALIFICATION"
        if (
            confirmation != "ONE ALPACA PAPER ROUND TRIP"
            and not additional
            and not recheck
            and not fee_recheck
            and not no_submit
        ):
            raise SafetyError("Explicit one-round-trip paper authorization required")
        generation = self.stop_generation
        async with self.lock:
            previous = self.store.get("paper-qualification")
            orders = self.orders()
            if no_submit:
                claim = self.store.get("paper-qualification-recheck") or {}
                attempt = htf.snapshot(self).get("entry_attempt")
                if (
                    not previous
                    or previous.get("id") != previous_id
                    or previous.get("status") != "interrupted; manual reconciliation required"
                    or not previous.get("run_id")
                    or claim.get("id") != previous_id
                    or not previous.get("after_recovery_of")
                    or claim.get("previous_id") != previous["after_recovery_of"]
                    or self.store.get("paper-qualification-no-submit-recheck")
                    or len(orders) != 3
                    or any(
                        o.get("run_id") == previous["run_id"] or o.get("htf_id") == previous_id
                        for o in orders
                    )
                    or any(o["status"] not in TERMINAL for o in orders)
                    or attempt
                    and (
                        attempt.get("order_id") is not None
                        or attempt.get("position", {}).get("id") != previous_id
                    )
                ):
                    raise SafetyError(
                        "One no-submission qualification requires the exact failed post-fix claim with no attributed orders"
                    )
            elif recheck or fee_recheck:
                recovery = (
                    self.store.get(
                        "paper-qualification-fee-exit"
                        if fee_recheck
                        else "paper-qualification-exit"
                    )
                    or {}
                )
                if fee_recheck:
                    claim = self.store.get("paper-qualification-no-submit-recheck") or {}
                    if (
                        not previous
                        or previous.get("failure_type") != "FeeUnavailable"
                        or claim.get("id") != previous_id
                        or not previous.get("no_submission_retry_of")
                        or claim.get("previous_id") != previous["no_submission_retry_of"]
                        or previous.get("recovery_order_id") != recovery.get("order_id")
                        or dec(recovery.get("filled", 0))
                        != dec(recovery.get("broker_quantity", -1))
                    ):
                        raise SafetyError(
                            "One fee-fix qualification requires the exact recovered fee-interrupted check"
                        )
                if (
                    not previous
                    or previous.get("id") != previous_id
                    or previous.get("status")
                    != "manual exit recovery; normal qualification incomplete"
                    or self.store.get(recheck_key)
                    or len(orders) != (5 if fee_recheck else 3)
                    or any(o["status"] not in TERMINAL for o in orders)
                    or recovery.get("qualification_id") != previous_id
                    or recovery.get("status")
                    not in {"settled", "exit attempted; reconciliation pending"}
                    or recovery.get("order_status") != "closed"
                    or dec(recovery.get("filled", 0)) <= 0
                    or orders[-1]["id"] != recovery.get("order_id")
                    or orders[-1]["side"] != "sell"
                    or orders[-1]["status"] != "closed"
                    or orders[-1]["filled"] != recovery.get("filled")
                    or orders[-2]["run_id"] != previous.get("run_id")
                    or orders[-2].get("htf_id") != previous_id
                    or orders[-2]["side"] != "buy"
                    or orders[-2]["status"] != "closed"
                    or orders[0]["status"] != "canceled"
                    or dec(orders[0]["filled"]) != 0
                ):
                    raise SafetyError(
                        "One post-fix qualification requires the confirmed retained recovery and its exact prior ID"
                    )
            elif additional:
                permitted = bool(
                    previous
                    and not previous.get("retry_of")
                    and len(orders) == 1
                    and orders[0]["run_id"] == previous.get("run_id")
                    and orders[0]["side"] == "buy"
                    and orders[0]["maker"]
                    and orders[0]["status"] == "canceled"
                    and dec(orders[0]["filled"]) == 0
                )
                if not permitted:
                    raise SafetyError(
                        "One additional attempt requires the original tracked buy confirmed canceled and unfilled"
                    )
            elif previous or orders:
                raise SafetyError("Qualification already claimed; no automatic repeat")
            if (
                not self.ready
                or self.running
                or self.shutting_down
                or self.recovery_required
                or self.last_error
                or not self.is_flat()
                or htf.snapshot(self).get("position")
                or htf.snapshot(self).get("entry_attempt")
                and not no_submit
                or self.settings["strategy"] != "htf"
                or self.settings["htf_policy"] != "pullback-v1"
                or self.settings["pair"] != "alpaca:BTC/USD"
                or not self.kraken.allow_paper
            ):
                raise SafetyError(
                    "Qualification requires a paused, reconciled, unused flat BTC paper run with legacy policy"
                )
            pair = self.resolve(self.settings["pair"])
            entry_deadline = time.monotonic() + qualification_data.WAIT_SECONDS

            async def prepare_entry():
                await self.reconcile_account()
                await self.refresh_fees()
                await self.valuation(True)
                book = await self.kraken.book(pair)
                book.fresh(self.settings["stale_seconds"])
                price = pair.price(book.bids[0][0], "buy")
                budget = min(
                    dec(25), self.limits()[0], settlement.entry_budget(self, book.asks[0][0])
                )
                # Leave one native quantum for the planned base-currency reserve.
                volume = floor(
                    (budget / price - pair.lot) / (1 + self.fees.reserve(pair) / 10000), pair.lot
                )
                if volume < 2 * htf.minimum_volume(pair, price):
                    raise SafetyError(
                        "Qualification budget cannot leave a tradeable exit after fees/rounding"
                    )
                return book, price, budget, volume

            book, price, budget, volume = await qualification_data.run(
                self,
                prepare_entry,
                generation=generation,
                deadline=entry_deadline,
                leg="entry preparation",
                armed=False,
            )
            if self.stop_generation != generation or self.shutting_down:
                raise SafetyError("Qualification canceled by Stop")
            before = self.ledger()
            record = {
                "id": str(uuid.uuid4()),
                "status": "started",
                "at": self.clock(),
                "cash_before": str(self.balance("USD")),
                "posted_fees_before": dict(before["fees"]),
                "budget": str(budget),
                "fees_pending_before": self.fee_settlement_pending,
                "market_rules": {
                    k: str(getattr(pair, k)) for k in ("tick", "lot", "minimum", "cost_minimum")
                },
            }
            if no_submit:
                record["no_submission_retry_of"] = previous["id"]
            if additional:
                record["retry_of"] = previous["id"]
            if recheck or fee_recheck:
                record["after_recovery_of"] = previous["id"]
            # Retain the original failed claim and atomically claim the explicitly authorized retry.
            with self.store.db:
                if additional or no_submit:
                    self.store._put("paper-qualification:" + previous["id"], previous)
                if no_submit:
                    self.store._put(
                        "paper-qualification-no-submit-recheck",
                        {"id": record["id"], "previous_id": previous_id},
                    )
                if recheck or fee_recheck:
                    archive = (
                        "paper-qualification-before-fee-recheck:"
                        if fee_recheck
                        else "paper-qualification-before-recheck:"
                    )
                    self.store._put(archive + previous["id"], previous)
                    self.store._put(recheck_key, {"id": record["id"], "previous_id": previous_id})
                self.store._put("paper-qualification", record)
            self.running, self.paper_armed = True, True
            try:
                self.execution_purpose = (
                    f"execution-qualification:{record['id']}; excluded from strategy trial"
                )
                run = self.ensure_run()
                record["run_id"] = run["id"]
                self.update_operating_state()
                self.emit_state()
                plan = {
                    "id": record["id"],
                    "side": "buy",
                    "entry_limit": str(price),
                    "stop": str(price * dec(".97")),
                    "opened_at": self.clock(),
                    "deadline": self.clock() + 3600,
                    "exit_reason": None,
                }
                state = htf.snapshot(self)
                if no_submit and state.get("entry_attempt"):
                    self.event(
                        "qualification",
                        {
                            "message": "Unsubmitted prior plan retained for audit",
                            "previous_id": previous_id,
                            "entry_attempt": state["entry_attempt"],
                        },
                    )
                state.update(position=None, entry_attempt={"position": plan, "order_id": None})
                self.store.put(htf.key(self), state)
                self.event(
                    "qualification",
                    {"message": "Authorized one paper round trip; not a strategy signal", **record},
                )

                async def submit_entry():
                    await self.refresh_fees()
                    current = await self.kraken.book(pair)
                    # The claimed passive limit and quantity stay frozen; no chase.
                    await self.place(pair, "buy", volume, price, current, maker=True)

                await qualification_data.run(
                    self,
                    submit_entry,
                    generation=generation,
                    deadline=entry_deadline,
                    leg="entry",
                    armed=True,
                )
                deadline = time.monotonic() + 60
                while self.orders(active=True) and time.monotonic() < deadline:
                    if self.stop_generation != generation or not self.running or self.shutting_down:
                        raise SafetyError(
                            "Qualification canceled by Stop; tracked order needs reconciliation"
                        )
                    await asyncio.sleep(3)
                    # A working order can reserve cash. Poll its confirmed execution,
                    # not a cross-endpoint account snapshot that assumes settled cash.
                    for order in self.orders(active=True):
                        await self.refresh_order(order)
                    htf.reconcile_entry(self)
                if self.orders(active=True):
                    await self.cancel_active()
                await self.reconcile_account()
                if self.stop_generation != generation or not self.running or self.shutting_down:
                    raise SafetyError("Qualification canceled by Stop; no exit submitted")
                held = htf.quantity(self, pair)
                record["entry_filled"] = str(
                    sum(
                        dec(o["filled"])
                        for o in self.orders()
                        if o["side"] == "buy" and o.get("run_id") == run["id"]
                    )
                )
                record["entry_owned"] = str(held)
                if held:

                    async def submit_exit():
                        # Re-read ownership and replan only the still-unsubmitted
                        # reduction. A stale preflight is not a second order attempt.
                        await self.reconcile_account()
                        owned = htf.quantity(self, pair)
                        await self.refresh_fees()
                        current = await self.kraken.book(pair)
                        current.fresh(self.settings["stale_seconds"])
                        limit = limit_price(current, "sell", self.settings["slippage_bps"])
                        quantity = floor(min(owned, self.limits()[0] / limit), pair.lot)
                        if htf.below_minimum(pair, quantity, limit):
                            raise SafetyError(
                                "Qualification residual cannot be sold; retained, no dust-clearing buy"
                            )
                        await self.place(pair, "sell", quantity, limit, current, exit_only=True)

                    await qualification_data.run(
                        self,
                        submit_exit,
                        generation=generation,
                        deadline=time.monotonic() + qualification_data.WAIT_SECONDS,
                        leg="exit",
                        armed=True,
                    )
                    await self.reconcile_account()
                if not htf.quantity(self, pair):
                    saved = htf.snapshot(self)
                    saved["position"] = None
                    self.store.put(htf.key(self), saved)
                record.update(
                    status=(
                        (
                            "execution complete; fee settlement pending"
                            if self.fee_settlement_pending
                            else "complete"
                        )
                        if self.is_flat()
                        else "residual retained"
                    )
                    if held
                    else "no entry fill; round trip untested",
                    cash_after=str(self.balance("USD")),
                    ended_at=self.clock(),
                )
                record["execution_complete"] = bool(
                    held and self.is_flat() and not self.orders(active=True)
                )
                record["posted_fees_after"] = dict(self.ledger()["fees"])
                if self.ledger()["initial"] != before["initial"]:
                    raise SafetyError("Qualification allocation baseline changed")
            except (Exception, asyncio.CancelledError) as exc:
                record.update(
                    status="interrupted; manual reconciliation required",
                    ended_at=self.clock(),
                    failure_type=type(exc).__name__,
                    failure_reason=str(exc)
                    if isinstance(exc, (PendingAlpacaData, FeeUnavailable))
                    else "Qualification interrupted; inspect orders and diagnostics",
                )
                self.recovery_required = True
                if self.last_error != "Audit/storage failure; manual recovery required":
                    self.last_error = "Paper qualification interrupted; automatic checks continue; review the recorded attempt"
                raise
            finally:
                self.execution_purpose = None
                self.running, self.paper_armed = False, False
                self.recovery_required = (
                    self.recovery_required or bool(self.orders(active=True)) or not self.is_flat()
                )
                self.store.put("paper-qualification", record)
                self.event(
                    "qualification",
                    {"message": "Qualification ended; paused and unarmed", **record},
                )
                self.update_operating_state()
                if self.operations.alerts:
                    self.operations.alerts.send("execution qualification ended; engine paused")
                self.emit_state()
