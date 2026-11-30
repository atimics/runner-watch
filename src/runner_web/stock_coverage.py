"""Shared, listing-verified coverage requested by stock searches."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from threading import Lock

from runner_watch import universe
from runner_web.db import connection
from runner_web.quotes import HOT_SET_LIMIT, normalize_ticker, refresh_hot_quotes

LOOKUPS_PER_CYCLE = 60
PENDING_LIMIT = 500
QUOTE_BATCH_SIZE = min(12, HOT_SET_LIMIT)
VALIDATION_RETRY = timedelta(minutes=15)
NEGATIVE_TTL = timedelta(days=1)
QUOTE_REFRESH = timedelta(minutes=10)
ASSESSMENT_REFRESH = timedelta(minutes=15)
ASSESSMENT_BATCH_SIZE = 8
SEC_MAP_MAX_AGE = timedelta(days=7)
SEC_DIRECTORY = "https://www.sec.gov/files/company_tickers_exchange.json"
NASDAQ_DIRECTORY = "https://www.nasdaqtrader.com/Trader.aspx?id=symboldirdefs"
_ADMISSION_KEY = "stock_coverage_admission"
_LISTING_EXCHANGES = ("Nasdaq", "NYSE", "NYSE American", "Cboe")
_directory_lock = Lock()
_directory_cache: tuple[datetime, list[universe.UniverseEntry], list[str]] | None = None


def _utc(at: datetime | None) -> datetime:
    current = at or datetime.now(UTC)
    return current.astimezone(UTC) if current.tzinfo is not None else current.replace(tzinfo=UTC)


def _listing(database, ticker: str, current: datetime):
    return database.execute(
        "SELECT name,exchange FROM sec_companies WHERE ticker=? AND refreshed_at BETWEEN ? AND ? "
        "AND exchange IN (?,?,?,?) ORDER BY refreshed_at DESC,cik LIMIT 1",
        (ticker, (current - SEC_MAP_MAX_AGE).isoformat(), current.isoformat(), *_LISTING_EXCHANGES),
    ).fetchone()


def stock_lookup_status(ticker: str) -> dict | None:
    symbol = normalize_ticker(ticker)
    if not symbol:
        return None
    with connection() as database:
        row = database.execute("SELECT * FROM stock_coverage WHERE ticker=?", (symbol,)).fetchone()
    return dict(row) if row else None


def request_stock_lookup(ticker: str, *, at: datetime | None = None) -> dict | None:
    """Register one canonical symbol across all chats, users and web instances."""
    symbol = normalize_ticker(ticker)
    if not symbol:
        return None
    current = _utc(at)
    stamp = current.isoformat()
    with connection() as database:
        existing = database.execute(
            "SELECT * FROM stock_coverage WHERE ticker=?", (symbol,)
        ).fetchone()
        if existing and (existing["status"] != "not_listed" or existing["next_lookup_at"] > stamp):
            return dict(existing)

        listing = _listing(database, symbol, current)
        if listing is None:
            # The shared lock keeps the pending limit reliable with concurrent web instances.
            database.execute(
                "INSERT INTO worker_state(key,value,updated_at) VALUES(?,'',?) "
                "ON CONFLICT DO NOTHING",
                (_ADMISSION_KEY, stamp),
            )
            database.execute(
                "UPDATE worker_state SET updated_at=updated_at WHERE key=?", (_ADMISSION_KEY,)
            )
            concurrent = database.execute(
                "SELECT * FROM stock_coverage WHERE ticker=?", (symbol,)
            ).fetchone()
            if concurrent and (
                concurrent["status"] != "not_listed" or concurrent["next_lookup_at"] > stamp
            ):
                return dict(concurrent)
            pending = database.execute(
                "SELECT COUNT(*) FROM stock_coverage WHERE status IN ('pending','unavailable')"
            ).fetchone()[0]
            if pending >= PENDING_LIMIT:
                return {
                    "ticker": symbol,
                    "status": "unavailable",
                    "reason": "queue_full",
                    "updated_at": stamp,
                }
        status = "covered" if listing else "pending"
        database.execute(
            """
            INSERT INTO stock_coverage(ticker,status,name,exchange,source,source_url,
                                       requested_at,updated_at,next_lookup_at,next_quote_at)
            VALUES(?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(ticker) DO UPDATE SET status=excluded.status,name=excluded.name,
                exchange=excluded.exchange,source=excluded.source,source_url=excluded.source_url,
                requested_at=excluded.requested_at,updated_at=excluded.updated_at,
                next_lookup_at=excluded.next_lookup_at,next_quote_at=excluded.next_quote_at
            WHERE stock_coverage.status='not_listed' AND stock_coverage.next_lookup_at<=?
            """,
            (
                symbol,
                status,
                listing["name"] if listing else None,
                listing["exchange"] if listing else None,
                "sec" if listing else None,
                SEC_DIRECTORY if listing else None,
                stamp,
                stamp,
                stamp,
                stamp,
                stamp,
            ),
        )
        row = database.execute("SELECT * FROM stock_coverage WHERE ticker=?", (symbol,)).fetchone()
    return dict(row)


def search_shared_stocks(query: str = "", *, limit: int = 20) -> list[dict]:
    """Find verified additions, leaving the scanner membership and scores separate."""
    text = str(query or "").strip()[:80].lower()
    escaped = "%" + text.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"
    with connection() as database:
        rows = database.execute(
            """
            SELECT c.ticker,c.name,c.exchange,c.source,c.source_url,c.status,c.requested_at,
                   c.updated_at,q.price,q.observed_at AS quote_time,q.source AS price_source,
                   q.previous_close,q.previous_close_basis,q.previous_close_as_of,
                   q.previous_close_status,q.change_pct,q.session
            FROM stock_coverage c
            LEFT JOIN ticker_quotes q ON q.ticker=c.ticker AND q.status='ok'
            WHERE c.status='covered' AND (
                ?='' OR c.ticker=? OR LOWER(c.ticker) LIKE ? ESCAPE '!'
                OR LOWER(c.name) LIKE ? ESCAPE '!'
            )
            ORDER BY CASE WHEN c.ticker=? THEN 0 ELSE 1 END, c.requested_at DESC,c.ticker
            LIMIT ?
            """,
            (
                text,
                normalize_ticker(query),
                escaped,
                escaped,
                normalize_ticker(query),
                max(1, min(int(limit), 100)),
            ),
        ).fetchall()
    return [dict(row) for row in rows]


def _load_listing_directories(current: datetime) -> tuple[list[universe.UniverseEntry], list[str]]:
    """A valid file can confirm membership even if the other directory failed."""
    global _directory_cache
    with _directory_lock:
        if _directory_cache and _directory_cache[0] > current:
            return _directory_cache[1], _directory_cache[2]
        entries = []
        warnings = []
        for url, parser in (
            (universe.NASDAQ_LISTED_URL, universe.parse_nasdaq_listed),
            (universe.OTHER_LISTED_URL, universe.parse_other_listed),
        ):
            try:
                text = universe._download_text(url, timeout=10)
                parsed = parser(text, include_funds=True)
                if not parsed or not text.strip().splitlines()[-1].startswith("File Creation Time"):
                    raise ValueError("Incomplete listing directory")
            except (OSError, ValueError, TypeError):
                warnings.append(url)
            else:
                entries.extend(parsed)
        ttl = VALIDATION_RETRY if warnings else timedelta(hours=6)
        _directory_cache = (current + ttl, entries, warnings)
        return entries, warnings


def refresh_stock_coverage(*, at: datetime | None = None, load_directory=None) -> dict[str, int]:
    """Resolve due requests using current U.S. listings. Absence requires both directories."""
    current = _utc(at)
    stamp = current.isoformat()
    with connection() as database:
        database.execute(
            "DELETE FROM stock_coverage WHERE status IN ('not_listed','unavailable') "
            "AND requested_at<?",
            ((current - timedelta(days=7)).isoformat(),),
        )
        due = database.execute(
            "SELECT ticker,updated_at FROM stock_coverage "
            "WHERE status IN ('pending','unavailable') "
            "AND next_lookup_at<=? ORDER BY next_lookup_at,ticker LIMIT ?",
            (stamp, LOOKUPS_PER_CYCLE),
        ).fetchall()
        sec = {row["ticker"]: _listing(database, row["ticker"], current) for row in due}
    counts = {"checked": len(due), "covered": 0, "unavailable": 0, "not_listed": 0}
    if not due:
        return counts

    directory: dict[str, universe.UniverseEntry] = {}
    incomplete = False
    if any(listing is None for listing in sec.values()):
        try:
            entries, warnings = (
                load_directory()
                if load_directory is not None
                else _load_listing_directories(current)
            )
        except (OSError, ValueError, TypeError):
            entries, warnings = [], ["listing directory unavailable"]
        directory = {normalize_ticker(item.symbol): item for item in entries if item.exchange}
        incomplete = bool(warnings) or not directory

    with connection() as database:
        for row in due:
            ticker = row["ticker"]
            name = exchange = source = url = None
            next_lookup = current
            if listing := sec[ticker]:
                name, exchange = listing["name"], listing["exchange"]
                source, url = "sec", SEC_DIRECTORY
            elif entry := directory.get(ticker):
                name, exchange = entry.name, entry.exchange
                source, url = "nasdaq_trader", NASDAQ_DIRECTORY
            if source:
                status = "covered"
            elif incomplete:
                status = "unavailable"
                next_lookup += VALIDATION_RETRY
            else:
                status = "not_listed"
                next_lookup += NEGATIVE_TTL
            updated = database.execute(
                "UPDATE stock_coverage SET status=?,name=?,exchange=?,source=?,source_url=?,"
                "updated_at=?,next_lookup_at=?,next_quote_at=? WHERE ticker=? AND updated_at=? "
                "AND status IN ('pending','unavailable')",
                (
                    status,
                    name,
                    exchange,
                    source,
                    url,
                    stamp,
                    next_lookup.isoformat(),
                    stamp,
                    ticker,
                    row["updated_at"],
                ),
            )
            counts[status] += updated.rowcount
    return counts


def refresh_shared_stock_quotes(
    *, at: datetime | None = None, market_active: bool = True, refresh=None
) -> dict[str, int]:
    """Rotate a bounded set of verified additions using the existing quote budget."""
    current = _utc(at)
    stamp = current.isoformat()
    with connection() as database:
        rows = database.execute(
            """
            SELECT ticker FROM stock_coverage WHERE status='covered' AND next_quote_at<=?
            AND (?=1 OR last_quote_attempt_at IS NULL)
            ORDER BY next_quote_at,ticker LIMIT ?
            """,
            (stamp, int(market_active), QUOTE_BATCH_SIZE),
        ).fetchall()
        claimed = []
        for row in rows:
            claimed_row = database.execute(
                "UPDATE stock_coverage SET last_quote_attempt_at=?,next_quote_at=? "
                "WHERE ticker=? AND next_quote_at<=? RETURNING ticker",
                (stamp, (current + QUOTE_REFRESH).isoformat(), row["ticker"], stamp),
            ).fetchone()
            if claimed_row:
                claimed.append(claimed_row["ticker"])
    if not claimed:
        return {"requested": 0, "stored": 0, "missing": 0}
    return (refresh or refresh_hot_quotes)(claimed, at=current)


def shared_assessment(coverage: dict) -> dict:
    raw = coverage.get("assessment_json")
    if raw:
        return json.loads(raw)
    return {"status": "pending"}


def refresh_shared_stock_assessments(
    *, at: datetime, market_active: bool, collect=None
) -> dict[str, int]:
    """Give listed lookups the scanner's assessment without adding board candidates."""
    from runner_web.main import collect_shared_stock_assessments

    stamp = at.isoformat()
    due = (at + ASSESSMENT_REFRESH).isoformat()
    claimed = []
    with connection() as database:
        for row in database.execute(
            """
            SELECT ticker, next_assessment_at FROM stock_coverage AS coverage
            WHERE status='covered' AND (next_assessment_at IS NULL OR next_assessment_at<=?)
              AND (?=1 OR next_assessment_at IS NULL)
              AND NOT EXISTS (
                  SELECT 1 FROM scan_snapshots AS scan WHERE scan.ticker=coverage.ticker
                  AND scan.captured_at>=?
              )
            ORDER BY CASE WHEN next_assessment_at IS NULL THEN 0 ELSE 1 END,
                     next_assessment_at,ticker LIMIT ?
            """,
            (
                stamp,
                int(market_active),
                (at - ASSESSMENT_REFRESH).isoformat(),
                ASSESSMENT_BATCH_SIZE,
            ),
        ).fetchall():
            claim = database.execute(
                "UPDATE stock_coverage SET next_assessment_at=? WHERE ticker=? "
                "AND (next_assessment_at IS NULL OR next_assessment_at<=?) RETURNING ticker",
                (due, row["ticker"], stamp),
            ).fetchone()
            if claim:
                claimed.append(claim["ticker"])
    if not claimed:
        return {"requested": 0, "assessed": 0}
    assessments = (collect or collect_shared_stock_assessments)(claimed, at)
    with connection() as database:
        for ticker in claimed:
            item = assessments.get(ticker)
            if item is None:
                database.execute(
                    "UPDATE stock_coverage SET assessment_json=? "
                    "WHERE ticker=? AND next_assessment_at=? AND assessment_json IS NULL",
                    (json.dumps({"status": "insufficient_data", "checked_at": stamp}), ticker, due),
                )
                continue
            database.execute(
                "UPDATE stock_coverage SET assessment_json=? "
                "WHERE ticker=? AND next_assessment_at=?",
                (
                    json.dumps(item),
                    ticker,
                    due,
                ),
            )
    return {"requested": len(claimed), "assessed": len(assessments)}
