from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

from runner_trading import ledger
from runner_trading.config import USDC, Policy, age, stamp
from runner_trading.providers import Jupiter, ProviderError, QuoteRejected
from runner_trading.strategy import (
    entry_reasons,
    exit_reason,
    non_swap_entry_reasons,
    swap_evidence_reason,
)
from runner_web.db import connection


def saved_rows() -> list[dict[str, Any]]:
    with connection() as db:
        row = db.execute("SELECT value FROM worker_state WHERE key='memecoins_snapshot'").fetchone()
    return (json.loads(row["value"]).get("rows") or []) if row else []


class Trader:
    """A leased account worker. Every external fill has one durable order."""

    def __init__(
        self,
        policy: Policy,
        *,
        mode: str = "paper",
        provider=None,
        live=None,
        clock=None,
        source=saved_rows,
        evidence_enricher=None,
        evidence_cache=None,
    ):
        if mode not in {"paper", "live"} or (mode == "live" and live is None):
            raise ValueError("Live mode requires a configured execution adapter")
        self.policy = policy
        self.mode = mode
        self.clock = clock or (lambda: datetime.now(UTC))
        self.provider = provider or Jupiter(policy, clock=self.clock)
        self.live = live
        self.source = source
        self.evidence_enricher = evidence_enricher
        self.evidence_cache = evidence_cache
        self.identifier = ledger.ensure_account(mode, policy, self.clock())["id"]
        self.token = ""
        self.issues: list[str] = []

    def cycle(self) -> dict:
        token = ledger.acquire(self.identifier, self.clock())
        if not token:
            return {"state": "leased"}
        self.token = token
        errors = self.issues = []
        try:
            if self.mode == "paper":
                ledger.restore_paper_fees(self.identifier, token, self.policy, self.clock())
            board = self.source()
            by_mint = {r["token_address"]: r for r in board if r.get("token_address")}
            # A pending signature always gets a chain check before a new order.
            self.orders(by_mint, recover_only=True)
            if self.live:
                try:
                    self.live.reconcile(self.identifier, self.token, self.clock())
                except ProviderError as exc:
                    errors.append(str(exc))
            self.monitor(by_mint)
            self.risk_limits()
            self.orders(by_mint)
            self.risk_limits()
            # A fill can use the last round trip allowance in the same cycle.
            if self.mode == "paper" and board:
                ledger.restore_paper_fees(self.identifier, token, self.policy, self.clock())
            self.signals(board)
            self.outcomes()
        except (ProviderError, ValueError, LookupError) as exc:
            errors.append(str(exc))
        except Exception:
            # The public heartbeat must not report success or expose private details.
            errors.insert(0, "Trading cycle interrupted")
            raise
        finally:
            try:
                at = self.clock()
                positions = ledger.rows("trading_positions", self.identifier, active=True)
                unavailable = sum(
                    p["mark_state"] != "quoted"
                    or age(p["mark_at"], at) > self.policy.cycle_seconds * 3
                    for p in positions
                )
                pending = ledger.rows("trading_orders", self.identifier, active=True)
                uncertain = sum(o["status"] != "queued" for o in pending)
                retrying = sum(o["attempts"] > 0 for o in pending)
                balance = ledger.account(self.identifier)["sol_lamports"]
                buys = sum(o["side"] == "buy" for o in pending)
                committed = ledger.fee_budget(self.policy, len(positions), buys)
                required = ledger.fee_budget(self.policy, len(positions), buys + 1)
                if balance < committed or (not positions and not buys and balance < required):
                    errors.append(ledger.FEE_BLOCKED)
                health = {
                    "next_entry_lamports": required,
                    "fee_shortfall_lamports": max(0, required - balance),
                    "state": "degraded" if errors or unavailable or uncertain or retrying else "ok",
                    "errors": list(dict.fromkeys(errors))[:8],
                    "positions": len(positions),
                    "unavailable_exits": unavailable,
                    "pending_orders": len(pending),
                    "uncertain_orders": uncertain,
                    "retrying_orders": retrying,
                    "at": stamp(at),
                }
                with ledger.locked(self.identifier, self.token, at) as db:
                    db.execute(
                        "UPDATE trading_accounts SET heartbeat_at=?,health_json=? WHERE id=?",
                        (stamp(at), ledger.encode(health), self.identifier),
                    )
            finally:
                ledger.release(self.identifier, self.token)
        return health

    def monitor(self, board: dict) -> None:
        for pos in ledger.rows("trading_positions", self.identifier, active=True):
            value = None
            try:
                quote = self.provider.quote(pos["mint"], USDC, int(pos["quantity_raw"]))
                gas = self.provider.gas_cost(quote.fee_lamports)
                quote.require_fresh(self.policy, self.clock())
                value = (
                    self.provider.paper_output(quote) if self.mode == "paper" else quote.minimum_raw
                )
                receipt = {**quote.receipt(), "exit_gas_usdc": gas}
                net = max(0, value - gas)
            except (ProviderError, ValueError) as exc:
                self.issues.append(str(exc))
                receipt = {"reason": str(exc)}
                net = None
            ledger.save_mark(self.identifier, self.token, pos["id"], net, receipt, self.clock())
            reason = exit_reason(pos, board.get(pos["mint"]), net, self.policy, self.clock())
            if reason:
                ledger.queue_exit(self.identifier, self.token, pos, reason, self.clock())

    def risk_limits(self) -> None:
        at = self.clock()
        with ledger.locked(self.identifier, self.token, at) as db:
            acc = dict(
                db.execute(
                    "SELECT * FROM trading_accounts WHERE id=?", (self.identifier,)
                ).fetchone()
            )
            positions = db.execute(
                "SELECT mark_usdc,mark_at FROM trading_positions "
                "WHERE account_id=? AND status='open'",
                (self.identifier,),
            ).fetchall()
            missing = any(
                p["mark_usdc"] is None or age(p["mark_at"], at) > self.policy.cycle_seconds * 3
                for p in positions
            )
            if missing:
                # Hold the last complete equity anchor. An unavailable route gets
                # a separate health state and closes the entry gate.
                return
            equity = acc["cash_usdc"] + sum(p["mark_usdc"] for p in positions) - acc["gas_usdc"]
            day_equity = acc["day_equity_usdc"] if acc["day"] == at.date().isoformat() else equity
            peak = max(equity, acc["peak_equity_usdc"])
            reason = ""
            if day_equity - equity >= self.policy.daily_loss_usdc:
                reason = "Daily loss limit reached"
            if equity * 10_000 <= peak * (10_000 - self.policy.max_drawdown_bps):
                reason = "Account drawdown limit reached"
            db.execute(
                "UPDATE trading_accounts SET day=?,day_equity_usdc=?,peak_equity_usdc=? WHERE id=?",
                (at.date().isoformat(), day_equity, peak, self.identifier),
            )
            if reason and not acc["paused"]:
                db.execute(
                    "UPDATE trading_accounts SET paused=1,pause_reason=? WHERE id=?",
                    (reason, self.identifier),
                )
                ledger.event(db, self.identifier, "risk_pause", {"reason": reason}, at)

    def entry_health(self) -> list[str]:
        reasons = ["Restore provider health"] if self.issues else []
        acc = ledger.account(self.identifier)
        if acc["paused"]:
            reasons.append(acc["pause_reason"] or "Entries paused")
        for pos in ledger.rows("trading_positions", self.identifier, active=True):
            if (
                pos["mark_usdc"] is None
                or age(pos["mark_at"], self.clock()) > self.policy.cycle_seconds * 3
            ):
                reasons.append("Refresh every position's exit quote")
                break
        if any(
            o["status"] != "queued"
            for o in ledger.rows("trading_orders", self.identifier, active=True)
        ):
            reasons.append("Resolve the pending chain transaction")
        return reasons

    def signals(self, board: list[dict]) -> None:
        with ledger.locked(self.identifier, self.token, self.clock()) as db:
            for row in board:
                mint, observed = row.get("token_address"), row.get("observed_at")
                if not mint or not observed or not row.get("id") or row.get("network") != "solana":
                    continue
                state = (row.get("early") or {}).get("state", "unknown")
                previous = db.execute(
                    "SELECT * FROM trading_seen WHERE account_id=? AND mint=?",
                    (self.identifier, mint),
                ).fetchone()
                if previous and observed <= previous["observed_at"]:
                    continue
                signal_id = None
                if state == "setup" and (previous is None or previous["state"] != "setup"):
                    signal_id = ledger.key(self.identifier, mint, observed)
                    reasons = entry_reasons(row, self.policy, self.clock())
                    db.execute(
                        """INSERT INTO trading_signals(id,account_id,mint,coin_id,observed_at,
                               state,reason,evidence_json,outcome_due_at) VALUES(?,?,?,?,?,?,?,?,?)
                               ON CONFLICT DO NOTHING""",
                        (
                            signal_id,
                            self.identifier,
                            mint,
                            row["id"],
                            observed,
                            "observed",
                            "; ".join(reasons) or "Risk evidence checked",
                            ledger.encode(row),
                            stamp(self.clock() + timedelta(seconds=self.policy.max_hold_seconds)),
                        ),
                    )
                db.execute(
                    """INSERT INTO trading_seen VALUES(?,?,?,?,?) ON CONFLICT(account_id,mint)
                           DO UPDATE SET state=excluded.state,observed_at=excluded.observed_at,
                           signal_id=excluded.signal_id""",
                    (self.identifier, mint, state, observed, signal_id),
                )
        # Deferred evidence reads and restarts resume the original opportunity.
        with connection() as db:
            waiting = db.execute(
                "SELECT * FROM trading_signals WHERE account_id=? AND state='observed' "
                "ORDER BY observed_at LIMIT 200",
                (self.identifier,),
            ).fetchall()
        current = {row.get("token_address"): row for row in board}
        created = [
            {
                "id": s["id"],
                "mint": s["mint"],
                "observed_at": s["observed_at"],
                "row": current.get(s["mint"], {}),
                "prior_evidence": s["evidence_json"],
            }
            for s in waiting
        ]
        if self.evidence_enricher and not self.entry_health():
            eligible = [
                signal["row"]
                for signal in created
                if not non_swap_entry_reasons(signal["row"], self.policy, self.clock())
                and 0
                <= age(signal["observed_at"], self.clock())
                <= self.policy.entry_timeout_seconds
            ]
            enriched = {
                row["token_address"]: row
                for row in (
                    self.evidence_enricher(eligible, at=self.clock(), policy=self.policy)
                    if eligible
                    else []
                )
            }
            for signal in created:
                if signal["mint"] in enriched:
                    signal["row"] = enriched[signal["mint"]]
        # Give actionable setups the first quotes. Keep observation order within
        # each group and recheck evidence at decision time after provider waits.
        at = self.clock()
        created.sort(key=lambda s: bool(entry_reasons(s["row"], self.policy, at)))
        quoted = 0
        for signal in created:
            expired = not (
                0 <= age(signal["observed_at"], self.clock()) <= self.policy.entry_timeout_seconds
            )
            # Keep the last attempted pool read when a deferred decision times out.
            if expired and not signal["row"].get("_trading_evidence_deferred"):
                previous = json.loads(signal["prior_evidence"])
                if previous.get("_trading_evidence_deferred"):
                    signal["row"] = previous
            deferred = signal["row"].get("_trading_evidence_deferred") and not expired
            reason = "Evidence checked"
            if deferred:
                reason = swap_evidence_reason(signal["row"], self.policy, self.clock()) or (
                    "Waiting for this pool's swap evidence"
                )
            with ledger.locked(self.identifier, self.token, self.clock()) as db:
                db.execute(
                    "UPDATE trading_signals SET evidence_json=?,reason=? "
                    "WHERE id=? AND state='observed'",
                    (
                        ledger.encode(signal["row"]),
                        reason,
                        signal["id"],
                    ),
                )
            if deferred:
                continue
            reasons = entry_reasons(signal["row"], self.policy, self.clock()) + self.entry_health()
            if expired:
                reasons.append("Entry quote window ended")
            elif quoted >= self.policy.max_new_signals:
                reasons.append("Signal quote budget reached")
            else:
                quoted += 1
                try:
                    buy = self.provider.quote(USDC, signal["mint"], self.policy.entry_usdc)
                    units = self.provider.paper_output(buy)
                    cost = buy.input_raw + self.provider.gas_cost(buy.fee_lamports)
                    buy.require_fresh(self.policy, self.clock())
                    with ledger.locked(self.identifier, self.token, self.clock()) as db:
                        db.execute(
                            "UPDATE trading_signals SET baseline_units=?,baseline_cost_usdc=? "
                            "WHERE id=?",
                            (str(units), cost, signal["id"]),
                        )
                except (ProviderError, ValueError) as exc:
                    reasons.append(str(exc))
                    if not isinstance(exc, QuoteRejected):
                        self.issues.append(str(exc))
            if not reasons:
                try:
                    if ledger.reserve_buy(
                        self.identifier, self.token, signal, self.policy, self.clock()
                    ):
                        continue
                except ledger.InsufficientFees as exc:
                    reasons.append(str(exc))
            with ledger.locked(self.identifier, self.token, self.clock()) as db:
                db.execute(
                    "UPDATE trading_signals SET state='skipped',reason=? WHERE id=?",
                    (
                        "; ".join(reasons) or "Account position, cash or exposure limit",
                        signal["id"],
                    ),
                )

    def orders(self, board: dict, *, recover_only: bool = False) -> None:
        orders = ledger.rows("trading_orders", self.identifier, active=True)
        for order in sorted(orders, key=lambda o: (o["side"] == "buy", o["created_at"])):
            if order["status"] != "queued":
                if self.live and recover_only:
                    try:
                        self.live.recover(self.identifier, self.token, order, self.clock())
                    except ProviderError as exc:
                        self.issues.append(str(exc))
                continue
            if recover_only or age(order["ready_at"], self.clock()) < 0:
                continue
            if order["side"] == "buy":
                # Earlier fills in this batch can breach a loss limit after marking.
                self.risk_limits()
                row = board.get(order["mint"], {})
                if row and self.evidence_cache:
                    row = self.evidence_cache(row, at=self.clock())
                reasons = entry_reasons(row, self.policy, self.clock())
                reasons += self.entry_health()
                with connection() as db:
                    balance, committed = ledger.account_fees(db, self.identifier, self.policy)
                    if balance < committed:
                        reasons.append(ledger.FEE_BLOCKED)
                    signal = db.execute(
                        "SELECT observed_at FROM trading_signals WHERE id=?", (order["signal_id"],)
                    ).fetchone()
                observed = signal["observed_at"] if signal else order["created_at"]
                if not 0 <= age(observed, self.clock()) <= self.policy.entry_timeout_seconds:
                    reasons.append("Entry time window ended")
                if reasons:
                    ledger.fail_order(
                        self.identifier, self.token, order["id"], "; ".join(reasons), self.clock()
                    )
                    continue
            try:
                buying = order["side"] == "buy"
                quote = self.provider.quote(
                    USDC if buying else order["mint"],
                    order["mint"] if buying else USDC,
                    int(order["input_raw"]),
                    **({"taker": self.live.wallet} if self.live else {}),
                )
                output = (
                    self.provider.paper_output(quote) if self.mode == "paper" else quote.minimum_raw
                )
                if (
                    not buying
                    and quote.fee_lamports > ledger.account(self.identifier)["sol_lamports"]
                ):
                    raise ProviderError("Insufficient SOL for this exit")
                gas = self.provider.gas_cost(quote.fee_lamports)
                if buying:
                    reverse = self.provider.quote(order["mint"], USDC, output)
                    returned = (
                        self.provider.paper_output(reverse)
                        if self.mode == "paper"
                        else reverse.minimum_raw
                    )
                    exit_gas = self.provider.gas_cost(reverse.fee_lamports)
                    net = returned - gas - exit_gas
                    if net * 10_000 < quote.input_raw * (
                        10_000 - self.policy.max_round_trip_loss_bps
                    ):
                        raise QuoteRejected("The size-specific return quote exceeds the cost limit")
                at = self.clock()
                quote.require_fresh(self.policy, at)
                if buying:
                    reverse.require_fresh(self.policy, at)
                    if not 0 <= age(observed, at) <= self.policy.entry_timeout_seconds:
                        raise QuoteRejected("Entry time window ended")
                if self.live:
                    self.live.prepare(self.identifier, self.token, order, quote, self.clock())
                    # Submission follows the durable commit in the same cycle.
                    # Every failure from this point keeps the saved reservation.
                    prepared = next(
                        o
                        for o in ledger.rows("trading_orders", self.identifier, active=True)
                        if o["id"] == order["id"]
                    )
                    try:
                        self.live.recover(self.identifier, self.token, prepared, self.clock())
                    except (ProviderError, ValueError) as exc:
                        self.issues.append(str(exc))
                else:
                    # Recheck the operator switch after all provider calls.
                    if buying and ledger.account(self.identifier)["paused"]:
                        raise ProviderError("Entries paused")
                    ledger.fill(
                        self.identifier,
                        self.token,
                        order["id"],
                        input_raw=quote.input_raw,
                        output_raw=output,
                        fee_lamports=quote.fee_lamports,
                        gas_usdc=gas,
                        receipt={
                            **quote.receipt(),
                            "mode": "paper",
                            "model": self.policy.paper_model,
                            "filled_output_raw": str(output),
                            "gas_usdc": gas,
                        },
                        at=self.clock(),
                    )
                    if buying:
                        ledger.save_mark(
                            self.identifier,
                            self.token,
                            order["id"],
                            max(0, returned - exit_gas),
                            reverse.receipt(),
                            self.clock(),
                        )
            except (ProviderError, ValueError) as exc:
                if order["side"] == "sell" or not isinstance(exc, QuoteRejected):
                    self.issues.append(str(exc))
                if order["side"] == "buy":
                    ledger.fail_order(
                        self.identifier, self.token, order["id"], str(exc), self.clock()
                    )
                else:
                    with ledger.locked(self.identifier, self.token, self.clock()) as db:
                        db.execute(
                            "UPDATE trading_orders SET attempts=attempts+1,updated_at=?,ready_at=?,"
                            "result_json=? WHERE id=? AND status='queued'",
                            (
                                stamp(self.clock()),
                                stamp(self.clock() + timedelta(seconds=60)),
                                ledger.encode({"reason": str(exc), "retry": True}),
                                order["id"],
                            ),
                        )

    def outcomes(self) -> None:
        with connection() as db:
            due = db.execute(
                "SELECT * FROM trading_signals WHERE account_id=? AND outcome_at IS NULL "
                "AND outcome_due_at<=? ORDER BY outcome_due_at LIMIT ?",
                (self.identifier, stamp(self.clock()), self.policy.max_new_signals),
            ).fetchall()
        for row in due:
            result = {"state": "unavailable", "reason": "Entry quote unavailable"}
            if row["baseline_units"]:
                try:
                    quote = self.provider.quote(row["mint"], USDC, int(row["baseline_units"]))
                    value = self.provider.paper_output(quote) - self.provider.gas_cost(
                        quote.fee_lamports
                    )
                    quote.require_fresh(self.policy, self.clock())
                    result = {
                        "state": "quoted",
                        "net_usdc": value,
                        "pnl_usdc": value - row["baseline_cost_usdc"],
                        "quote": quote.receipt(),
                    }
                except (ProviderError, ValueError) as exc:
                    result = {"state": "unavailable", "reason": str(exc)}
            result["late_seconds"] = max(0, int(age(row["outcome_due_at"], self.clock())))
            with ledger.locked(self.identifier, self.token, self.clock()) as db:
                db.execute(
                    "UPDATE trading_signals SET outcome_at=?,outcome_json=? "
                    "WHERE id=? AND outcome_at IS NULL",
                    (stamp(self.clock()), ledger.encode(result), row["id"]),
                )
