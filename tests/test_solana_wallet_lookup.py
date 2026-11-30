from __future__ import annotations

from datetime import UTC, datetime

from runner_web import solana_wallet_lookup as lookup
from runner_web.helius_discovery import _encode
from runner_web.solana_keys import TOKEN_PROGRAM

NFT = "Hbq5n8w6ixixD5KkUW1ABym2b8nPGJQBDcvz8x92uy22"
WALLET = "B1jQBmtR6GTqLswUw2q5QPZdjbz7CY6TQarfEbGQ4UFv"
NOW = datetime(2026, 11, 30, 13, 21, tzinfo=UTC)
CORE_DATA = (
    "AZTEz5HQccKwWz1Zl9eljsIi+oNr29G/CRndyR+7yL51AkFfKjbRwDK/ahYAOtuZ5CSx3AV0W/"
    "OWpLpvRG0LTHTYDQAAAFNvcmluIExleGljb25VAAAAaHR0cHM6Ly9nYXRld2F5LnBpbml0LmlvL2lw"
    "ZnMvUW1RVURkSjFuaXlEeDRhR01Ka2VzUW1TSmhpQnEyVFpabmU1TEJUVnNwaFk2Ti8zOTUuanNvbgA="
)


def transaction(*, before=2_000_000_000, after=990_000_000, transfer=1_000_000_000, index=4):
    return {
        "slot": 123,
        "blockTime": int(NOW.timestamp()),
        "transaction": {
            "signatures": [_encode(bytes([index]) * 64)],
            "message": {
                "accountKeys": [{"pubkey": WALLET}, {"pubkey": NFT}],
                "instructions": [
                    {
                        "program": "system",
                        "parsed": {
                            "type": "transfer",
                            "info": {"source": WALLET, "destination": NFT, "lamports": transfer},
                        },
                    }
                ]
                if transfer
                else [],
            },
        },
        "meta": {
            "preBalances": [before, 0],
            "postBalances": [after, transfer],
            "fee": 10_000_000,
            "err": None,
        },
    }


def chain(method, params):
    if method == "getAccountInfo":
        value = (
            {"owner": lookup.METAPLEX_CORE, "data": [CORE_DATA, "base64"], "lamports": 1_529_080}
            if params[0] == NFT
            else {"owner": lookup.SYSTEM_PROGRAM, "data": ["", "base64"], "lamports": 3_850_974}
        )
        return {"value": value, "context": {"slot": 999}}, "Test RPC"
    assert method == "getTransactionsForAddress" and params[0] == WALLET
    assert params[1]["commitment"] == "finalized"
    return {"data": [transaction()]}, "Test archive"


def test_core_asset_follows_holder_and_reconciles_native_transfer_and_fee():
    found = lookup.lookup_solana(NFT, history=True, read=chain, at=NOW)
    assert found["kind"] == "nft" and found["name"] == "Sorin Lexicon"
    assert found["holder"] == WALLET
    assert found["balance_sol"] == "0.003850974"
    assert found["balance_slot"] == 999 and found["balance_source"] == "Test RPC"
    assert found["history_status"] == "available" and found["history_source"] == "Test archive"
    (change,) = found["changes"]
    assert change["cause"] == "transfer_out"
    assert change["before_lamports"] == 2_000_000_000
    assert change["after_lamports"] == 990_000_000
    assert change["fee_lamports"] == 10_000_000
    assert change["transaction_url"] == "https://solscan.io/tx/" + change["signature"]


def test_missing_archive_keeps_current_balance_without_guessing_at_its_history():
    def incomplete(method, params):
        if method == "getTransactionsForAddress":
            return {"data": [None]}, "Test archive"
        return chain(method, params)

    found = lookup.lookup_solana(WALLET, history=True, read=incomplete, at=NOW)
    assert found["kind"] == "wallet" and found["balance_sol"] == "0.003850974"
    assert found["history_status"] == "partial"
    assert found["transactions_unreadable"] == 1 and found["changes"] == []


def test_unreconciled_transfer_remains_unspecified_and_a_fee_can_be_verified():
    incomplete = lookup._balance_change(transaction(after=800_000_000), WALLET)
    assert incomplete["cause"] == "transaction" and incomplete["transfer_lamports"] is None
    fee = transaction(before=100_000_000, after=90_000_000, transfer=0)
    fee["meta"]["err"] = {"InstructionError": [2, 9]}
    assert lookup._balance_change(fee, WALLET)["cause"] == "fee"


def test_spl_mint_does_not_treat_its_owned_account_rent_as_a_wallet_balance():
    def token(method, params):
        assert method == "getAccountInfo"
        return {
            "value": {
                "owner": TOKEN_PROGRAM,
                "lamports": 1_234_500,
                "data": {"parsed": {"type": "mint", "info": {"decimals": 6}}},
            }
        }, "Test RPC"

    result = lookup.lookup_solana(NFT, history=True, read=token, at=NOW)
    assert result["kind"] == "token"
    assert "balance_sol" not in result and "history_status" not in result


def test_public_archive_is_tried_when_a_provider_returns_no_transactions(monkeypatch):
    monkeypatch.setattr(lookup, "rpc_request", lambda *a, **k: {"result": {"data": []}})
    stored = transaction()
    signature = stored["transaction"]["signatures"][0]

    def public(url, method, params):
        assert url == lookup.SOLANA_RPC
        if method == "getSignaturesForAddress":
            assert params[0] == WALLET and params[1]["limit"] == lookup.PUBLIC_HISTORY_LIMIT
            return [{"signature": signature}]
        assert method == "getTransaction" and params[0] == signature
        return stored

    monkeypatch.setattr(lookup, "_public_read", public)
    history = lookup._history(lookup._read, WALLET)
    assert history["history_source"] == "Solana mainnet RPC"
    assert history["changes"][0]["cause"] == "transfer_out"


def test_brief_reply_reconciles_contiguous_fee_changes_and_includes_year(monkeypatch):
    def read(method, params):
        if method == "getTransactionsForAddress":
            return {
                "data": [
                    transaction(before=30_000_000, after=20_000_000, transfer=0, index=1),
                    transaction(before=40_000_000, after=30_000_000, transfer=0, index=2),
                ]
            }, "Test archive"
        return chain(method, params)

    monkeypatch.setattr(lookup, "_read", read)
    reply = lookup.wallet_reply(NFT, "What happened to the wallet?", detailed=False, at=NOW)
    assert "last 2 transactions cost 0.02 SOL in fees" in reply
    assert "from 0.04 to 0.02 SOL by 2026-11-30 13:21 UTC" in reply
