from __future__ import annotations

from datetime import datetime
from typing import Any

from runner_trading.config import Policy, age, number


def non_swap_entry_reasons(row: dict[str, Any], policy: Policy, at: datetime) -> list[str]:
    """Check existing risk gates before spending on candidate swap evidence."""
    reasons = []
    if row.get("network") != "solana" or row.get("venue") != "pool":
        reasons.append("A graduated Solana pool is required")
    if (row.get("early") or {}).get("state") != "setup":
        reasons.append("Waiting for SETUP")
    if not 0 <= age(row.get("observed_at"), at) <= policy.evidence_max_age_seconds:
        reasons.append("Refresh the price evidence")
    ratification = row.get("ratification") or {}
    if not ratification.get("ratified"):
        reasons.append("Complete the nine risk checks")
    if not 0 <= age(ratification.get("as_of"), at) <= policy.evidence_max_age_seconds:
        reasons.append("Refresh the risk checks")
    assessment = row.get("memecoin_assessment") or {}
    coverage = assessment.get("coverage") or {}
    if not 0 <= age(coverage.get("chain_checked_at"), at) <= policy.evidence_max_age_seconds:
        reasons.append("Refresh chain coverage")
    if (assessment.get("risk") or {}).get("factors"):
        reasons.append("A chain risk finding is active")
    checks = row.get("trading_checks") or {}
    if (
        checks.get("holder_rules") != 7
        or not 0 <= age(checks.get("holder_checked_at"), at) <= policy.holder_max_age_seconds
    ):
        reasons.append("Refresh wallet concentration with rules 7")
    if not checks.get("controls_clean"):
        reasons.append("Read mint and freeze controls")
    if not 0 <= age(checks.get("lock_checked_at"), at) <= 3600:
        reasons.append("Refresh the pool lock check")
    try:
        liquidity = number(row.get("real_liquidity_usd")) * 1_000_000
        if liquidity < policy.min_real_liquidity_usdc:
            reasons.append("Real liquidity is below the strategy limit")
        if policy.entry_usdc * 10_000 > liquidity * policy.max_entry_pool_bps:
            reasons.append("Entry is too large for the pool")
    except ValueError:
        reasons.append("Read real pool liquidity")
    return reasons


def swap_evidence_reason(row: dict[str, Any], policy: Policy, at: datetime) -> str | None:
    """Only report a swap count for a current sample of this exact mint and pool."""
    assessment = row.get("memecoin_assessment") or {}
    coverage = assessment.get("coverage") or {}
    state = coverage.get("swap_state")
    if state not in ("sampled", "empty"):
        return {
            "failed": "Pool swap read failed",
            "budget_exhausted": "Pool swap credit budget exhausted",
            "cycle_limit": "Pool swap read deferred by cycle limit",
            "checked": "Refresh this pool's swap evidence",
        }.get(state, "Pool swaps not sampled")
    if (
        coverage.get("swap_token_address") != row.get("token_address")
        or not row.get("pool_address")
        or coverage.get("swap_pool_address") != row.get("pool_address")
        or not 0 <= age(coverage.get("swap_checked_at"), at) <= policy.evidence_max_age_seconds
    ):
        return "Refresh this pool's swap evidence"
    suffix = " (partial sample)" if coverage.get("swap_partial") else ""
    if state == "empty":
        if coverage.get("swap_received") == 0:
            return "Pool sample returned no transactions" + suffix
        if coverage.get("swap_valid") == 0:
            return "No valid pool transactions in the sample" + suffix
        if coverage.get("swap_program_seen") is False:
            return "No supported pool program found in the sample" + suffix
        return "No matching recent pool swaps decoded" + suffix
    swaps = (assessment.get("sentiment") or {}).get("observed_swaps")
    if type(swaps) is not int or swaps < 0:
        return "Refresh this pool's swap evidence"
    if swaps < 3:
        return f"Recent pool swaps: {swaps} of 3 distinct transactions" + suffix
    return None


def entry_reasons(row: dict[str, Any], policy: Policy, at: datetime) -> list[str]:
    """All entry gates use dated evidence. Exit decisions have their own rules."""
    reasons = non_swap_entry_reasons(row, policy, at)
    swap_reason = swap_evidence_reason(row, policy, at)
    if swap_reason:
        reasons.append(swap_reason)
    return reasons


def exit_reason(
    position: dict[str, Any],
    row: dict[str, Any] | None,
    net_value: int | None,
    policy: Policy,
    at: datetime,
) -> str | None:
    if position.get("exit_requested"):
        return "Operator requested exit"
    if age(position["opened_at"], at) >= policy.max_hold_seconds:
        return "Holding time reached"
    if row and (row.get("early") or {}).get("state") == "avoid":
        return "Risk state changed to AVOID"
    if row and ((row.get("memecoin_assessment") or {}).get("risk") or {}).get("factors"):
        return "Chain risk finding"
    if net_value is not None:
        cost = position["cost_usdc"] + position["entry_fee_usdc"]
        if net_value * 10_000 <= cost * (10_000 - policy.stop_loss_bps):
            return "Loss limit reached"
        if net_value * 10_000 >= cost * (10_000 + policy.take_profit_bps):
            return "Profit target reached"
    return None
