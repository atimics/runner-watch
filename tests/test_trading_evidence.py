from copy import deepcopy
from datetime import UTC, datetime, timedelta
from hashlib import sha256

import pytest

from runner_trading import evidence
from runner_trading.config import Policy, stamp
from runner_trading.strategy import entry_reasons, non_swap_entry_reasons
from runner_web import db
from runner_web import helius_discovery as helius
from runner_web import memecoin_evidence as store
from runner_web.memecoin_chain_parser import BUY

AT = datetime(2026, 11, 14, 23, tzinfo=UTC)
MINT = helius._encode(bytes([2]) * 32)
POOL = helius._encode(bytes([3]) * 32)
WALLET = helius._encode(bytes([4]) * 32)


@pytest.fixture(autouse=True)
def database(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_PATH", tmp_path / "evidence.db")
    monkeypatch.setattr(db, "DATABASE_URL", "")
    monkeypatch.setattr(db, "REQUIRE_DATABASE_URL", False)
    monkeypatch.setenv("HELIUS_DAILY_CREDITS", "10000")
    db.init_db()


def candidate(mint=MINT, pool=POOL):
    return {
        "id": "solana:" + mint,
        "network": "solana",
        "venue": "pool",
        "token_address": mint,
        "pool_address": pool,
        "observed_at": stamp(AT),
        "early": {"state": "setup"},
        "real_liquidity_usd": 100_000,
        "ratification": {"ratified": True, "as_of": stamp(AT)},
        "trading_checks": {
            "holder_rules": 7,
            "holder_checked_at": stamp(AT),
            "lock_checked_at": stamp(AT),
            "controls_clean": True,
        },
        "memecoin_assessment": {
            "coverage": {"chain_checked_at": stamp(AT)},
            "risk": {"factors": []},
            "sentiment": {"observed_swaps": 0},
        },
    }


def transaction(index, *, mint=MINT, pool=POOL, seconds=None):
    def balance(amount):
        return {
            "mint": mint,
            "owner": WALLET,
            "uiTokenAmount": {"amount": str(amount), "decimals": 6},
        }

    return {
        "slot": 100 + index,
        "blockTime": int(AT.timestamp()) - (index * 40 if seconds is None else seconds),
        "meta": {
            "err": None,
            "innerInstructions": [],
            "preTokenBalances": [balance(0)],
            "postTokenBalances": [balance(1_000_000)],
        },
        "transaction": {
            "signatures": [helius._encode(bytes([index]) * 64)],
            "message": {
                "instructions": [
                    {
                        "programId": helius.PUMP_SWAP,
                        "accounts": [pool, WALLET, pool, mint],
                        "data": helius._encode(BUY + bytes(24)),
                    }
                ]
            },
        },
    }


def page(entries):
    return {"result": {"data": entries}}


def test_real_finalized_parser_to_entry_and_cached_revalidation():
    calls = []

    def rpc(request):
        calls.append(request)
        return page([transaction(i) for i in (1, 2, 3)])

    original = candidate()
    result = evidence.enrich_candidates([original], at=AT, policy=Policy(), rpc=rpc)[0]
    assert entry_reasons(result, Policy(), AT) == []
    assert original["memecoin_assessment"]["sentiment"]["observed_swaps"] == 0
    options = calls[0]["params"][1]
    assert calls[0]["params"][0] == POOL
    assert options["commitment"] == "finalized" and options["sortOrder"] == "desc"
    assert options["limit"] == 100
    coverage = result["memecoin_assessment"]["coverage"]
    assert coverage["swap_checked_at"] == stamp(AT)
    assert coverage["chain_checked_at"] == stamp(AT)
    cached = evidence.apply_cached_evidence(candidate(), at=AT + timedelta(seconds=30))
    assert entry_reasons(cached, Policy(), AT + timedelta(seconds=30)) == []
    evidence.enrich_candidates(
        [candidate()], at=AT + timedelta(seconds=30), policy=Policy(), rpc=rpc
    )
    assert len(calls) == 1
    with db.connection() as database:
        assert (
            database.execute("SELECT COUNT(*) FROM memecoin_chain_transactions").fetchone()[0] == 3
        )


def v2_transaction(index, name):
    entry = transaction(index)
    ix = entry["transaction"]["message"]["instructions"][0]
    ix["accounts"].extend([POOL] * 12 + [helius.PUMP_SWAP])
    prefix = sha256(f"global:{name}".encode()).digest()[:8]
    ix["data"] = helius._encode(prefix + (1_000_000).to_bytes(8, "little") * 2)
    if name == "sell_v2":
        meta = entry["meta"]
        meta["preTokenBalances"], meta["postTokenBalances"] = (
            meta["postTokenBalances"],
            meta["preTokenBalances"],
        )
    return entry


def test_pumpswap_v2_direct_and_routed_swaps_reach_cached_entry_check():
    entries = [
        v2_transaction(1, "buy_v2"),
        v2_transaction(2, "buy_exact_quote_in_v2"),
        v2_transaction(3, "sell_v2"),
    ]
    routed = entries[-1]
    message = routed["transaction"]["message"]
    routed["meta"]["innerInstructions"] = [{"index": 0, "instructions": message["instructions"]}]
    message["instructions"] = [{"programId": WALLET}]
    result = evidence.enrich_candidates(
        [candidate()], at=AT, policy=Policy(), rpc=lambda _: page(entries)
    )[0]
    assert result["memecoin_assessment"]["sentiment"]["observed_swaps"] == 3
    assert entry_reasons(result, Policy(), AT) == []
    cached = evidence.apply_cached_evidence(candidate(), at=AT)
    assert entry_reasons(cached, Policy(), AT) == []


def test_pumpswap_v2_malformed_receipts_and_wrong_balance_direction_do_not_count():
    entries = [v2_transaction(i, "buy_v2") for i in range(1, 6)]
    short, missing, wrong, _, other = [
        entry["transaction"]["message"]["instructions"][0] for entry in entries
    ]
    short["data"] = helius._encode(helius._decode(short["data"])[:-1])
    missing["accounts"].pop(5)
    wrong["accounts"][-1] = WALLET
    entries[3]["meta"] = v2_transaction(6, "sell_v2")["meta"]
    other["programId"] = evidence.PROGRAMS["pump"]
    result = evidence.enrich_candidates(
        [candidate()], at=AT, policy=Policy(), rpc=lambda _: page(entries)
    )[0]
    assert result["memecoin_assessment"]["sentiment"]["observed_swaps"] == 0
    assert entry_reasons(result, Policy(), AT)


def test_wrong_mint_pool_old_future_and_duplicate_transactions_do_not_count():
    other = helius._encode(bytes([9]) * 32)
    duplicate = transaction(1)
    duplicate["transaction"]["message"]["instructions"] *= 3
    entries = [
        duplicate,
        transaction(2, mint=other),
        transaction(3, pool=other),
        transaction(4, seconds=901),
        transaction(5, seconds=-1),
        transaction(1),
    ]
    result = evidence.enrich_candidates(
        [candidate()], at=AT, policy=Policy(), rpc=lambda _: page(entries)
    )[0]
    assert result["memecoin_assessment"]["sentiment"]["observed_swaps"] == 1
    assert entry_reasons(result, Policy(), AT) == [
        "Recent pool swaps: 1 of 3 distinct transactions (partial sample)"
    ]


def test_successful_empty_page_is_checked_but_does_not_pass_or_repeat():
    calls = []

    def rpc(request):
        calls.append(request)
        return page([])

    result = evidence.enrich_candidates([candidate()], at=AT, policy=Policy(), rpc=rpc)[0]
    assert result["memecoin_assessment"]["coverage"]["swap_state"] == "empty"
    assert not result.get("_trading_evidence_deferred")
    assert entry_reasons(result, Policy(), AT) == ["Pool sample returned no transactions"]
    evidence.enrich_candidates(
        [candidate()], at=AT + timedelta(seconds=59), policy=Policy(), rpc=rpc
    )
    assert len(calls) == 1


@pytest.mark.parametrize(
    "error", [ValueError("provider URL is secret"), store.CreditBudgetReached("budget")]
)
def test_failures_are_cached_deferred_and_do_not_freshen_coverage(error):
    calls = []

    def rpc(request):
        calls.append(request)
        raise error

    for seconds in (0, 30):
        result = evidence.enrich_candidates(
            [candidate()], at=AT + timedelta(seconds=seconds), policy=Policy(), rpc=rpc
        )[0]
        assert result["_trading_evidence_deferred"]
        assert result["memecoin_assessment"]["coverage"]["swap_checked_at"] is None
        assert "secret" not in str(result)
    assert len(calls) == 1


def test_bounded_fairness_puts_unchecked_pool_before_retry():
    rows = [
        candidate(helius._encode(bytes([i]) * 32), helius._encode(bytes([i + 10]) * 32))
        for i in range(2, 5)
    ]
    calls = []

    def rpc(request):
        calls.append(request["params"][0])
        raise ValueError("retry")

    first = evidence.enrich_candidates(rows, at=AT, policy=Policy(), rpc=rpc)
    assert len(calls) == 2 and all(row["_trading_evidence_deferred"] for row in first)
    assert entry_reasons(first[0], Policy(), AT) == ["Pool swap read failed"]
    assert entry_reasons(first[2], Policy(), AT) == ["Pool swap read deferred by cycle limit"]
    evidence.enrich_candidates(rows, at=AT + timedelta(seconds=61), policy=Policy(), rpc=rpc)
    assert len(calls) == 4 and calls[2] == rows[2]["pool_address"]


def test_static_risk_gates_prevent_paid_work_and_global_refresh_is_not_token_coverage():
    row = candidate()
    row["memecoin_assessment"]["sentiment"]["observed_swaps"] = 20
    assert entry_reasons(row, Policy(), AT) == ["Pool swaps not sampled"]
    for field, value in [
        ("ratification", {"ratified": False}),
        ("trading_checks", {}),
        ("real_liquidity_usd", 100),
    ]:
        blocked = {**row, field: value}
        assert non_swap_entry_reasons(blocked, Policy(), AT)
        result = evidence.enrich_candidates(
            [blocked], at=AT, policy=Policy(), rpc=lambda _: pytest.fail("paid read")
        )
        assert result == [blocked]


def test_stale_foreign_cache_and_expired_swaps_never_pass():
    evidence.enrich_candidates(
        [candidate()],
        at=AT,
        policy=Policy(),
        rpc=lambda _: page([transaction(i, seconds=850 + i) for i in (1, 2, 3)]),
    )
    expired = evidence.apply_cached_evidence(candidate(), at=AT + timedelta(seconds=60))
    assert expired["memecoin_assessment"]["sentiment"]["observed_swaps"] == 0
    stale = evidence.apply_cached_evidence(candidate(), at=AT + timedelta(seconds=301))
    assert stale["memecoin_assessment"]["coverage"]["swap_checked_at"] is None
    stream = evidence._stream(candidate())
    state = deepcopy(store.stream_state(stream))
    state["sample"]["mint"] = POOL
    store.save_batch(stream, [], [], state, at=AT)
    foreign = evidence.apply_cached_evidence(candidate(), at=AT)
    assert foreign["memecoin_assessment"]["coverage"]["swap_checked_at"] is None


def test_duplicate_pool_candidates_share_one_read_and_receipt():
    calls = []

    def rpc(request):
        calls.append(request)
        return page([transaction(i) for i in (1, 2, 3)])

    rows = evidence.enrich_candidates([candidate(), candidate()], at=AT, policy=Policy(), rpc=rpc)
    assert len(calls) == 1
    assert all(not entry_reasons(row, Policy(), AT) for row in rows)


def test_default_rpc_preserves_shared_non_price_budget_and_timeout(monkeypatch):
    monkeypatch.setenv("HELIUS_API_KEY", "test-only")
    monkeypatch.setenv("HELIUS_DAILY_CREDITS", "30")
    requests = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def read(self, *_):
            return b'{"result":{"data":[]}}'

    def open_url(request, *, timeout):
        requests.append((request, timeout))
        return Response()

    monkeypatch.setattr(helius.urllib.request, "urlopen", open_url)
    rows = [
        candidate(helius._encode(bytes([i]) * 32), helius._encode(bytes([i + 10]) * 32))
        for i in range(2, 5)
    ]
    evidence.enrich_candidates(rows, at=AT, policy=Policy())
    assert len(requests) == 2 and all(timeout == 8 for _, timeout in requests)
    status = store.budget_status(at=AT)
    assert status["reserved_credits"] == 20 and status["price_reserve"] == 6
    result = evidence.enrich_candidates([rows[2]], at=AT, policy=Policy())[0]
    assert result["_trading_evidence_deferred"]
    assert result["memecoin_assessment"]["coverage"]["swap_state"] == "budget_exhausted"
    assert entry_reasons(result, Policy(), AT) == ["Pool swap credit budget exhausted"]
    assert len(requests) == 2
    store.reserve_credits(10, at=AT, lane="price")
    assert store.budget_status(at=AT)["remaining_credits"] == 0


def test_cached_enrichment_preserves_existing_chain_risk_and_timestamps():
    evidence.enrich_candidates(
        [candidate()],
        at=AT,
        policy=Policy(),
        rpc=lambda _: page([transaction(i) for i in (1, 2, 3)]),
    )
    row = candidate()
    row["memecoin_assessment"]["risk"]["factors"] = [{"kind": "creator_sell"}]
    row["memecoin_assessment"]["coverage"]["chain_checked_at"] = stamp(AT - timedelta(seconds=301))
    updated = evidence.apply_cached_evidence(row, at=AT)
    assert updated["memecoin_assessment"]["risk"]["factors"] == [{"kind": "creator_sell"}]
    assert "A chain risk finding is active" in entry_reasons(updated, Policy(), AT)
    assert "Refresh chain coverage" in entry_reasons(updated, Policy(), AT)
    assert updated["ratification"] == row["ratification"]
    assert updated["trading_checks"] == row["trading_checks"]
    assert updated["observed_at"] == row["observed_at"]


@pytest.mark.parametrize(
    "payload", [{"result": [1]}, {"result": "invalid"}, {"result": {"data": {}}}]
)
def test_malformed_result_is_deferred_with_failure_cooldown(payload):
    calls = []

    def rpc(request):
        calls.append(request)
        return payload

    for seconds in (0, 30):
        result = evidence.enrich_candidates(
            [candidate()], at=AT + timedelta(seconds=seconds), policy=Policy(), rpc=rpc
        )[0]
        assert result["_trading_evidence_deferred"]
        assert result["memecoin_assessment"]["coverage"]["swap_state"] == "failed"
    assert len(calls) == 1


def test_multi_wallet_transaction_keeps_wallet_analysis_but_counts_once():
    tx = transaction(1)
    wallet = helius._encode(bytes([9]) * 32)
    ix = deepcopy(tx["transaction"]["message"]["instructions"][0])
    ix["accounts"][1] = wallet
    tx["transaction"]["message"]["instructions"].append(ix)
    for key in ("preTokenBalances", "postTokenBalances"):
        tx["meta"][key].append({**tx["meta"][key][0], "owner": wallet})
    result = evidence.enrich_candidates(
        [candidate()], at=AT, policy=Policy(), rpc=lambda _: page([tx])
    )[0]
    sentiment = result["memecoin_assessment"]["sentiment"]
    assert sentiment["net_buyers"] == 2
    assert sentiment["observed_swaps"] == 1
    assert entry_reasons(result, Policy(), AT) == [
        "Recent pool swaps: 1 of 3 distinct transactions"
    ]


@pytest.mark.parametrize(
    "kind, reason",
    [
        ("invalid", "No valid pool transactions in the sample (partial sample)"),
        ("unsupported", "No supported pool program found in the sample"),
        ("undecoded", "No matching recent pool swaps decoded"),
    ],
)
def test_receipts_without_matching_swaps_are_distinct_from_empty_reads(kind, reason):
    tx = transaction(1)
    ix = tx["transaction"]["message"]["instructions"][0]
    if kind == "invalid":
        tx["meta"]["err"] = "failed"
    elif kind == "unsupported":
        ix["programId"] = WALLET
    else:
        ix["data"] = helius._encode(bytes(32))
    result = evidence.enrich_candidates(
        [candidate()], at=AT, policy=Policy(), rpc=lambda _: page([tx])
    )[0]
    for row in (result, evidence.apply_cached_evidence(candidate(), at=AT)):
        coverage = row["memecoin_assessment"]["coverage"]
        assert coverage["swap_received"] == 1
        assert coverage["swap_valid"] == (0 if kind == "invalid" else 1)
        assert entry_reasons(row, Policy(), AT) == [reason]


def test_empty_sample_never_uses_an_incidental_count():
    result = evidence.enrich_candidates(
        [candidate()], at=AT, policy=Policy(), rpc=lambda _: page([])
    )[0]
    result["memecoin_assessment"]["sentiment"]["observed_swaps"] = 100
    assert entry_reasons(result, Policy(), AT) == ["Pool sample returned no transactions"]
