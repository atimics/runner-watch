"""Value the saved portfolios of entities directly linked to one stock."""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any, Literal

from runner_web.db import connection
from runner_web.entity_view import entity_view
from runner_web.quotes import _positive_price, _stamp
from runner_web.stock_map import FORMS, filing_events


def _saved_prices(database: Any, tickers: list[str], *, at: datetime | None = None) -> list[dict]:
    """Read both saved quote lanes in batches, with the same mark rules as Calls."""
    prices: dict[str, dict] = {}
    now = at or datetime.now(UTC)
    known_at = now.isoformat()
    for start in range(0, len(tickers), 200):
        batch = tickers[start : start + 200]
        placeholders = ",".join("?" for _ in batch)
        quotes = database.execute(
            f"SELECT ticker,price,observed_at FROM ticker_quotes "
            f"WHERE ticker IN ({placeholders}) AND status='ok' "
            "AND observed_at<=? AND requested_at<=?",
            (*batch, known_at, known_at),
        ).fetchall()
        scans = database.execute(
            "SELECT ticker,price,quote_time AS observed_at FROM ("
            "SELECT ticker,price,quote_time,ROW_NUMBER() OVER "
            "(PARTITION BY ticker ORDER BY captured_at DESC,id DESC) AS rank "
            f"FROM scan_snapshots WHERE ticker IN ({placeholders}) "
            "AND captured_at<=? AND quote_time<=?) ranked WHERE rank=1",
            (*batch, known_at, known_at),
        ).fetchall()
        for row in [*quotes, *scans]:
            price, stamp = _positive_price(row["price"]), _stamp(row["observed_at"])
            if price is None or stamp is None or stamp > now:
                continue
            ticker = row["ticker"]
            if ticker not in prices or stamp.isoformat() > prices[ticker]["observed_at"]:
                prices[ticker] = {
                    "ticker": ticker,
                    "price": price,
                    "observed_at": stamp.isoformat(),
                }
    return list(prices.values())


_FORMS = ",".join("?" for _ in FORMS)
_VISIBLE = f"form IN ({_FORMS}) AND filed_at<=? AND created_at<=? AND updated_at<=?"


def _candidate_accessions(database: Any, ciks: list[str], known_at: str) -> list[str]:
    """Match all requested CIKs in one pass, returning only primary keys.

    actor_cik alone misses joint filers and individual stake reporters. Compare
    normalized identities rather than searching every byte for each CIK. Parsed
    filing events still decide which reporters belong to each transaction.
    """
    if database.backend == "postgres":
        wanted = "SELECT json_array_elements_text(?::json)"
        # Legacy evidence is text. Casting every row to JSON would let a single
        # malformed filing outside the cluster abort the entire lookup.
        evidence = """
            EXISTS (
                SELECT 1 FROM regexp_matches(
                    evidence_json,
                    '"cik"[[:space:]]*:[[:space:]]*("[0-9]+"|[0-9]+)[[:space:]]*[,}]', 'g'
                ) AS reporter(parts)
                WHERE ltrim(trim(both '"' from reporter.parts[1]), '0') IN (SELECT cik FROM wanted)
            )
        """
    else:
        wanted = "SELECT value FROM json_each(?)"
        evidence = " OR ".join(
            f"""EXISTS (
                SELECT 1 FROM json_each(
                    CASE WHEN json_valid(evidence_json) THEN evidence_json END, '$.{field}'
                ) AS reporter
                WHERE CASE WHEN reporter.type = 'object'
                    THEN ltrim(json_extract(reporter.value, '$.cik'), '0') END
                    IN (SELECT cik FROM wanted)
            )"""
            for field in ("owners", "positions")
        )
    # Most individual lookups have very few reporters. Reject non-matching
    # text cheaply before decoding, then check the full identity as usual.
    # Keep this filter bounded even for a whole board of reporters.
    hints = ciks if len(ciks) <= 4 else []
    if hints:
        contains = "strpos" if database.backend == "postgres" else "instr"
        prefilter = " OR ".join(f"{contains}(evidence_json, ?) > 0" for _ in hints)
        evidence = f"(({prefilter}) AND ({evidence}))"
    rows = database.execute(
        f"WITH wanted(cik) AS ({wanted}) "
        f"SELECT accession FROM sec_filings WHERE {_VISIBLE} "
        f"AND (CAST(actor_cik AS TEXT) IN (SELECT cik FROM wanted) OR {evidence})",
        (json.dumps(ciks), *FORMS, known_at, known_at, known_at, *hints),
    )
    return [row["accession"] for row in rows]


def _filings(
    column: Literal["ticker", "accession"], keys: list[str], known_at: str
) -> Iterator[dict]:
    """Read indexed batches. Release the checkout before decoding any evidence."""
    for start in range(0, len(keys), 200):
        batch = keys[start : start + 200]
        placeholders = ",".join("?" for _ in batch)
        with connection() as database:
            rows = database.execute(
                f"SELECT * FROM sec_filings WHERE {column} IN ({placeholders}) AND {_VISIBLE}",
                (*batch, *FORMS, known_at, known_at, known_at),
            ).fetchall()
        for row in rows:
            yield dict(row)


def cluster_worth(ticker: str) -> dict:
    """Stock -> exact reporting identities -> all of those identities' saved stocks.

    Read the full saved filing set, independently of map or event pagination.
    Parsed identities decide membership after the candidate lookup.
    """
    return cluster_worths([ticker])[ticker]


def cluster_worths(tickers: list[str], *, at: datetime | None = None) -> dict[str, dict]:
    """Value a candidate set with one shared filing and saved-price read."""
    symbols = list(dict.fromkeys(tickers))
    if not symbols:
        return {}
    known_at = (at or datetime.now(UTC)).isoformat()
    people_by_symbol: dict[str, dict[str, dict]] = {symbol: {} for symbol in symbols}
    all_events: dict[str, dict] = {}
    roots: set[str] = set()
    for row in _filings("ticker", symbols, known_at):
        roots.add(row["accession"])
        people = people_by_symbol[row["ticker"]]
        for event in filing_events(row):
            all_events[event["id"]] = event
            for person in event["people"]:
                people.setdefault(person["id"], person)

    all_people = {identity for people in people_by_symbol.values() for identity in people}
    ciks = sorted(identity[4:] for identity in all_people if identity.startswith("sec:"))
    if ciks:
        with connection() as database:
            candidates = _candidate_accessions(database, ciks, known_at)
        remaining = [key for key in candidates if key not in roots]
        for row in _filings("accession", remaining, known_at):
            try:
                events = filing_events(row)
            except json.JSONDecodeError:
                # A text match from a truncated document is not a verified identity.
                continue
            for event in events:
                if any(person["id"] in all_people for person in event["people"]):
                    all_events[event["id"]] = event

    price_symbols = sorted({event["ticker"] for event in all_events.values()})
    with connection() as database:
        prices = _saved_prices(database, price_symbols, at=at)
    events_by_person: dict[str, list[dict]] = defaultdict(list)
    for event in all_events.values():
        for person in event["people"]:
            if person["id"] in all_people:
                events_by_person[person["id"]].append(event)
    result = {}
    for symbol, people in people_by_symbol.items():
        events = {event["id"]: event for identity in people for event in events_by_person[identity]}
        result[symbol] = cluster_summary(
            symbol, list(people.values()), list(events.values()), prices
        )
    return result


def cluster_summary(
    ticker: str, people: list[dict], events: list[dict], prices: list[dict]
) -> dict:
    people_by_id = {person["id"]: person for person in people}
    by_person: dict[str, dict[str, dict]] = defaultdict(dict)
    for event in events:
        for person in event["people"]:
            if person["id"] in people_by_id:
                by_person[person["id"]][event["id"]] = event
    members = []
    stocks: dict[str, dict] = {}
    for identity, person in people_by_id.items():
        portfolio = entity_view(list(by_person[identity].values()), prices, identity)
        holdings = []
        for stock in portfolio["stocks"]:
            symbol, value = stock["ticker"], stock["value"]
            holdings.append({"ticker": symbol, "value": value})
            combined = stocks.setdefault(symbol, {"ticker": symbol, "values": [], "tracked": 0})
            combined["tracked"] += 1
            if value is not None:
                combined["values"].append(value)
        members.append(
            {
                "id": identity,
                "name": person["name"],
                "value": portfolio["value"],
                "covered": portfolio["covered"],
                "tracked": portfolio["tracked"],
                "holdings": holdings,
            }
        )
    values = [member["value"] for member in members if member["value"] is not None]
    stamps = [price["observed_at"] for price in prices if price.get("observed_at")]
    return {
        "ticker": ticker,
        "value": sum(values) if values else None,
        "basis": "Tracked stock holdings at latest saved prices",
        "entity_count": len(members),
        "covered": sum(member["covered"] for member in members),
        "tracked": sum(member["tracked"] for member in members),
        "stock_count": len(stocks),
        "prices_from": min(stamps) if stamps else None,
        "prices_to": max(stamps) if stamps else None,
        "members": sorted(
            members,
            key=lambda member: (-(member["value"] or 0), member["name"], member["id"]),
        ),
        "stocks": sorted(
            [
                {
                    "ticker": symbol,
                    "value": sum(stock["values"]) if stock["values"] else None,
                    "covered": len(stock["values"]),
                    "tracked": stock["tracked"],
                }
                for symbol, stock in stocks.items()
            ],
            key=lambda stock: (-(stock["value"] or 0), stock["ticker"]),
        ),
    }
