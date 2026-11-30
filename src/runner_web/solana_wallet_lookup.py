"""Bounded, read-only address and native SOL history lookups for Dash."""

from __future__ import annotations

import base64
import binascii
import json
import re
import urllib.request
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from runner_watch.xml_security import read_limited
from runner_web.helius_discovery import _address, _decode, _encode, rpc_request
from runner_web.memecoin_chain_parser import clean_claim
from runner_web.solana_keys import TOKEN_2022_PROGRAM, TOKEN_PROGRAM, is_program_address

METAPLEX_CORE = "CoREENxT6tW1HoK8ypY1SxRMZTcVPm7R94rH4PZNhX7d"
SYSTEM_PROGRAM = "11111111111111111111111111111111"
PUBLIC_RPC = "https://solana-rpc.publicnode.com"
SOLANA_RPC = "https://api.mainnet-beta.solana.com"
HISTORY_LIMIT = 10
PUBLIC_HISTORY_LIMIT = 5
COMMITMENT = "finalized"
NFT_INTERFACES = {"V1_NFT", "V2_NFT", "V1_PRINT", "ProgrammableNFT", "MplCoreAsset"}
Read = Callable[[str, Any], tuple[Any, str]]


def _public_read(url: str, method: str, params: list) -> Any:
    request = urllib.request.Request(
        url,
        data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "RATi/1.0"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        result = json.loads(read_limited(response, max_bytes=1_000_000))
    if not isinstance(result, dict) or result.get("error") or "result" not in result:
        raise ValueError("Incomplete public Solana RPC response")
    return result["result"]


def _public_history(wallet: str) -> dict[str, Any]:
    signatures = _public_read(
        SOLANA_RPC,
        "getSignaturesForAddress",
        [wallet, {"limit": PUBLIC_HISTORY_LIMIT, "commitment": COMMITMENT}],
    )
    if not isinstance(signatures, list) or len(signatures) > PUBLIC_HISTORY_LIMIT:
        raise ValueError("Invalid public history response")

    def transaction(row: Any) -> Any:
        try:
            target = row["signature"]
            if len(_decode(target, 88)) != 64:
                return None
            return _public_read(
                SOLANA_RPC,
                "getTransaction",
                [
                    target,
                    {
                        "encoding": "jsonParsed",
                        "maxSupportedTransactionVersion": 1,
                        "commitment": COMMITMENT,
                    },
                ],
            )
        except (KeyError, OSError, TypeError, ValueError):
            return None

    with ThreadPoolExecutor(max_workers=PUBLIC_HISTORY_LIMIT) as pool:
        entries = list(pool.map(transaction, signatures))
    return {"data": entries, "possibly_more": len(signatures) == PUBLIC_HISTORY_LIMIT}


def _read(method: str, params: Any) -> tuple[Any, str]:
    credits = {"getAccountInfo": 1, "getAsset": 10, "getTransactionsForAddress": 10}
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    helius_history = None
    try:
        reply = rpc_request(body, credits=credits[method], lane="wallet", timeout=5)
        result = reply["result"]
        if method != "getTransactionsForAddress" or (
            isinstance(result, dict) and result.get("data")
        ):
            return result, "Helius"
        if isinstance(result, dict) and result.get("data") == []:
            helius_history = result
    except (KeyError, ValueError):
        if method == "getAsset":
            raise ValueError("Solana asset index unavailable") from None
    if method == "getAccountInfo":
        return _public_read(PUBLIC_RPC, method, params), "Solana PublicNode"
    try:
        return _public_history(params[0]), "Solana mainnet RPC"
    except (OSError, ValueError):
        if helius_history is not None:
            return helius_history, "Helius"
        raise


def _valid_address(value: Any) -> str | None:
    try:
        return _address(value)
    except ValueError:
        return None


def _account(read: Read, address: str) -> tuple[dict | None, int | None, str]:
    result, source = read(
        "getAccountInfo", [address, {"encoding": "jsonParsed", "commitment": COMMITMENT}]
    )
    if not isinstance(result, dict) or "value" not in result:
        raise ValueError("Missing account response")
    value = result["value"]
    if value is not None and not isinstance(value, dict):
        raise ValueError("Invalid account response")
    slot = (result.get("context") or {}).get("slot")
    return value, slot if type(slot) is int else None, source


def _core_asset(data: Any) -> tuple[str, str | None]:
    # Metaplex AssetV1 account layout: key, owner, update authority, Borsh name.
    if not isinstance(data, list) or len(data) != 2 or data[1] != "base64":
        raise ValueError("Unexpected Metaplex Core encoding")
    try:
        raw = base64.b64decode(data[0], validate=True)
    except (binascii.Error, TypeError) as exc:
        raise ValueError("Invalid Metaplex Core bytes") from exc
    if len(raw) < 38 or raw[0] != 1 or raw[33] not in (0, 1, 2):
        raise ValueError("Unsupported Metaplex Core account")
    start = 34 if raw[33] == 0 else 66
    size = int.from_bytes(raw[start : start + 4], "little")
    if start + 4 + size > len(raw):
        raise ValueError("Truncated Metaplex Core account")
    name = clean_claim(raw[start + 4 : start + 4 + size].decode(errors="replace"), 80)
    return _encode(raw[1:33]), name or None


def _asset_index(read: Read, address: str) -> dict[str, Any] | None:
    try:
        asset, source = read("getAsset", {"id": address})
    except (ValueError, OSError):
        return None
    if not isinstance(asset, dict) or asset.get("id") != address:
        return None
    interface = asset.get("interface")
    if interface in NFT_INTERFACES:
        owner = _valid_address((asset.get("ownership") or {}).get("owner"))
        name = ((asset.get("content") or {}).get("metadata") or {}).get("name")
        return {
            "kind": "nft",
            "standard": interface,
            "holder": owner,
            "name": clean_claim(name, 80) if isinstance(name, str) else None,
            "identity_source": source,
        }
    if interface in {"FungibleToken", "FungibleAsset"}:
        return {"kind": "token", "standard": interface, "identity_source": source}
    return None


def _identity(address: str, account: dict | None, source: str, read: Read) -> dict[str, Any]:
    if account is None:
        return _asset_index(read, address) or {"kind": "unknown", "identity_source": source}
    program, data = account.get("owner"), account.get("data")
    if program == SYSTEM_PROGRAM and data == ["", "base64"] and not is_program_address(address):
        return {"kind": "wallet", "holder": address, "identity_source": source}
    if program == METAPLEX_CORE:
        try:
            holder, name = _core_asset(data)
        except ValueError:
            return {"kind": "program_account", "identity_source": source}
        return {
            "kind": "nft",
            "standard": "Metaplex Core",
            "holder": holder,
            "name": name,
            "identity_source": source,
        }
    if program in {TOKEN_PROGRAM, TOKEN_2022_PROGRAM} and isinstance(data, dict):
        parsed = data.get("parsed") or {}
        if parsed.get("type") == "mint":
            if (parsed.get("info") or {}).get("decimals") == 0:
                indexed = _asset_index(read, address)
                if indexed:
                    return indexed
                return {"kind": "unclassified_mint", "identity_source": source}
            return {"kind": "token", "standard": "SPL", "identity_source": source}
        if parsed.get("type") == "account":
            return {"kind": "token_account", "identity_source": source}
    return {"kind": "program_account", "identity_source": source}


def _native_transfer(instruction: Any, wallet: str) -> int:
    if not isinstance(instruction, dict) or instruction.get("program") != "system":
        return 0
    parsed = instruction.get("parsed") or {}
    if parsed.get("type") not in {"transfer", "transferWithSeed"}:
        return 0
    info = parsed.get("info") or {}
    lamports = info.get("lamports")
    if type(lamports) is not int or lamports <= 0:
        return 0
    return lamports * (int(info.get("destination") == wallet) - int(info.get("source") == wallet))


def _balance_change(entry: Any, wallet: str) -> dict[str, Any] | None:
    try:
        tx, meta = entry["transaction"], entry["meta"]
        signature = tx["signatures"][0]
        if len(_decode(signature, 88)) != 64:
            raise ValueError("Invalid signature")
        keys = tx["message"]["accountKeys"]
        accounts = [key.get("pubkey") if isinstance(key, dict) else key for key in keys]
        if wallet not in accounts:
            return None
        index = accounts.index(wallet)
        before, after = meta["preBalances"][index], meta["postBalances"][index]
        if any(type(value) is not int or value < 0 for value in (before, after)):
            raise ValueError("Missing balance evidence")
        fee = meta.get("fee") if index == 0 else 0
        if type(fee) is not int or fee < 0:
            raise ValueError("Missing fee evidence")
        delta = after - before
        if not delta:
            return None
        instructions = list(tx["message"]["instructions"])
        for group in meta.get("innerInstructions") or []:
            instructions.extend(group["instructions"])
        transfer = sum(_native_transfer(item, wallet) for item in instructions)
        cause = "transaction"
        if fee and delta == -fee and (meta.get("err") is not None or not transfer):
            cause = "fee"
        elif meta.get("err") is None and transfer and delta == transfer - fee:
            cause = "transfer_in" if transfer > 0 else "transfer_out"
        block_time = entry.get("blockTime")
        return {
            "signature": signature,
            "transaction_url": f"https://solscan.io/tx/{signature}",
            "slot": entry.get("slot"),
            "block_time": datetime.fromtimestamp(block_time, UTC).isoformat()
            if type(block_time) is int
            else None,
            "before_lamports": before,
            "after_lamports": after,
            "change_lamports": delta,
            "fee_lamports": fee,
            "transfer_lamports": transfer if cause.startswith("transfer") else None,
            "cause": cause,
        }
    except (AttributeError, IndexError, KeyError, OSError, OverflowError, TypeError, ValueError):
        raise ValueError("Incomplete transaction evidence") from None


def _history(read: Read, wallet: str) -> dict[str, Any]:
    options = {
        "transactionDetails": "full",
        "encoding": "jsonParsed",
        "maxSupportedTransactionVersion": 1,
        "commitment": COMMITMENT,
        "sortOrder": "desc",
        "limit": HISTORY_LIMIT,
    }
    try:
        result, source = read("getTransactionsForAddress", [wallet, options])
        rows = result.get("data") if isinstance(result, dict) else None
        if not isinstance(rows, list) or len(rows) > HISTORY_LIMIT:
            raise ValueError("Invalid history page")
    except (ValueError, OSError):
        return {"history_status": "unavailable", "changes": []}
    changes, missing = [], 0
    for row in rows:
        try:
            change = _balance_change(row, wallet)
        except ValueError:
            missing += 1
            continue
        if change is not None:
            changes.append(change)
    return {
        "history_status": "partial" if missing else "available" if rows else "empty_response",
        "history_source": source,
        "transactions_returned": len(rows),
        "transactions_unreadable": missing,
        "history_has_more": bool(result.get("paginationToken") or result.get("possibly_more")),
        "changes": changes,
    }


def lookup_solana(
    address: str,
    *,
    history: bool = False,
    read: Read | None = None,
    at: datetime | None = None,
) -> dict[str, Any]:
    """Resolve an address, and optionally read recent SOL balance changes for its holder."""
    if not _valid_address(address):
        return {"error": "Supply a full Solana address."}
    read = read or _read
    current = at or datetime.now(UTC)
    output = {"address": address, "commitment": COMMITMENT, "checked_at": current.isoformat()}
    try:
        account, slot, source = _account(read, address)
    except (ValueError, OSError):
        return {**output, "kind": "unknown", "identity_status": "unavailable"}
    identity = _identity(address, account, source, read)
    output.update(identity, identity_slot=slot if identity["identity_source"] == source else None)
    holder = output.get("holder")
    if not holder:
        return output
    output["wallet_url"] = f"https://solscan.io/account/{holder}"
    try:
        if holder != address:
            account, slot, source = _account(read, holder)
        lamports = account.get("lamports") if account is not None else 0
        output.update(balance_slot=slot, balance_source=source)
        if type(lamports) is int and lamports >= 0:
            output["balance_lamports"] = lamports
            output["balance_sol"] = sol_amount(lamports)
    except (ValueError, OSError):
        output["balance_status"] = "unavailable"
    if history:
        output.update(_history(read, holder))
    return output


def sol_amount(lamports: int) -> str:
    return format((Decimal(lamports) / 10**9).normalize(), "f")


def _change_reason(change: dict[str, Any]) -> str:
    return {
        "transfer_out": "an outgoing SOL transfer",
        "transfer_in": "an incoming SOL transfer",
        "fee": "a transaction fee",
        "transaction": "a transaction whose full cause I couldn't verify",
    }[change["cause"]]


def _amounts(change: dict[str, Any]) -> str:
    return f"{sol_amount(change['before_lamports'])} to {sol_amount(change['after_lamports'])} SOL"


def wallet_reply(address: str, question: str, *, detailed: bool, at: datetime) -> str:
    """Put verified figures directly into Dash's reply and keep the default to two sentences."""
    identity_only = bool(
        re.search(
            r"\b(?:who\s+(?:owns|holds)|(?:wallet|holder) address|what (?:is|nft is) this)\b",
            question,
            re.IGNORECASE,
        )
    ) and not re.search(
        r"\b(?:balance|change|happened|history|transactions?)\b", question, re.IGNORECASE
    )
    lookup = lookup_solana(address, history=not identity_only, at=at)
    if "error" in lookup:
        return str(lookup["error"])
    if lookup.get("identity_status") == "unavailable":
        return "I couldn't reach Solana to verify that address."
    if lookup["kind"] == "unknown":
        return "I couldn't verify what that address represents on Solana."
    if lookup["kind"] in {"token", "unclassified_mint"}:
        return "That's a token mint. Send a holder's wallet address to check its SOL balance."
    if lookup["kind"] in {"program_account", "token_account"}:
        return "That address belongs to a program or token account on Solana."
    holder = lookup.get("holder")
    if not holder:
        return "I found the NFT, but its holder is unavailable in the current lookup."
    nft_name = lookup.get("name") or "That NFT"
    if identity_only:
        identity = (
            f"{nft_name} is held by {holder}."
            if lookup["kind"] == "nft"
            else ("That's a Solana wallet address.")
        )
        return f"{identity} {lookup['wallet_url']}"
    subject = "The NFT holder" if lookup["kind"] == "nft" else "That wallet"
    checked = datetime.fromisoformat(lookup["checked_at"]).astimezone(UTC)
    balance = (
        f"{subject} had {lookup['balance_sol']} SOL at {checked:%H:%M} UTC."
        if "balance_sol" in lookup
        else f"I couldn't verify the current SOL balance for {subject.lower()}."
    )
    changes = lookup.get("changes") or []
    if not changes:
        history = {
            "available": "I found no SOL change in the transactions returned.",
            "empty_response": "The archive returned no transactions for that address.",
            "partial": "The archive response was incomplete, so I couldn't verify a change.",
        }.get(
            lookup.get("history_status"),
            "The archive was unavailable, so I can't say what changed it.",
        )
        return f"{balance} {history}"
    if detailed:
        count = lookup["transactions_returned"]
        return "\n\n".join(
            [
                f"{balance} The archive returned {count} recent transactions."
                + (" The wallet may have older transactions." if lookup["history_has_more"] else "")
                + (
                    " Some returned entries could not be read."
                    if lookup["transactions_unreadable"]
                    else ""
                ),
                *[
                    f"{_change_time(change)} · {_amounts(change)} · {_change_reason(change)}. "
                    f"{change['transaction_url']}"
                    for change in changes
                ],
            ]
        )
    latest_only = bool(re.search(r"\b(last|latest|most recent)\b", question, re.IGNORECASE))
    if (
        not latest_only
        and lookup["history_status"] == "available"
        and len(changes) > 1
        and len(changes) == lookup["transactions_returned"]
        and all(item["cause"] == "fee" for item in changes)
        and all(
            newer["before_lamports"] == older["after_lamports"]
            for newer, older in zip(changes, changes[1:], strict=False)
        )
    ):
        total = sol_amount(sum(item["fee_lamports"] for item in changes))
        before = sol_amount(changes[-1]["before_lamports"])
        after = sol_amount(changes[0]["after_lamports"])
        return (
            f"{balance} The last {len(changes)} transactions cost {total} SOL in fees, "
            f"taking it from {before} to {after} SOL by {_change_time(changes[0])}. "
            f"{changes[0]['transaction_url']}"
        )
    change = (
        changes[0] if latest_only else max(changes, key=lambda row: abs(row["change_lamports"]))
    )
    qualifier = "latest" if latest_only else "largest recent"
    return (
        f"{balance} The {qualifier} change I could verify was {_amounts(change)} "
        f"({_change_time(change)}, {_change_reason(change)}). {change['transaction_url']}"
    )


def _change_time(change: dict[str, Any]) -> str:
    stamp = change["block_time"]
    return (
        f"{datetime.fromisoformat(stamp):%Y-%m-%d %H:%M} UTC"
        if stamp
        else (f"slot {change['slot']}" if change["slot"] is not None else "an undated transaction")
    )
