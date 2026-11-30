from __future__ import annotations

import logging
import math
import os
import re
import threading
from collections import deque
from datetime import UTC, date, datetime, timedelta
from functools import lru_cache
from typing import Any

from runner_watch.market_data import (
    EASTERN,
    YahooMarketData,
    YahooQuoteAdapter,
    _last_print,
    session_label,
)
from runner_watch.provider_contracts import DataKind, ProviderRequest
from runner_watch.provider_registry import ProviderRegistry
from runner_web.db import connection
from runner_web.ingestion import record_source_fetch

LOG = logging.getLogger(__name__)

QUOTE_TTL_SECONDS = max(5, int(os.getenv("TICKER_QUOTE_TTL_SECONDS", "30")))
QUOTE_CALLS_PER_MINUTE = max(1, int(os.getenv("TICKER_QUOTE_CALLS_PER_MINUTE", "40")))
QUOTE_TIMEOUT_SECONDS = max(2.0, float(os.getenv("TICKER_QUOTE_TIMEOUT_SECONDS", "8")))
QUOTE_MAX_AGE = timedelta(minutes=int(os.getenv("TICKER_QUOTE_MAX_AGE_MINUTES", "30")))
DASH_QUOTE_MAX_AGE_SECONDS = 60 * max(1, int(os.getenv("DASH_QUOTE_MAX_AGE_MINUTES", "15")))
_TICKER = re.compile(r"(?=.{1,12}$)[A-Z0-9]+(?:-[A-Z0-9]+)*")

_BUDGET_LOCK = threading.Lock()
_BUDGET_CALLS: deque[datetime] = deque()
_INFLIGHT_LOCK = threading.Lock()
_INFLIGHT: set[str] = set()


def _utc(value: datetime | None = None) -> datetime:
    current = value or datetime.now(UTC)
    return current.replace(tzinfo=UTC) if current.tzinfo is None else current.astimezone(UTC)


def _stamp(value: Any) -> datetime | None:
    try:
        return _utc(datetime.fromisoformat(str(value).replace("Z", "+00:00")))
    except (TypeError, ValueError):
        return None


def normalize_ticker(value: Any) -> str:
    symbol = str(value or "").strip().upper().removeprefix("$").replace(".", "-")
    return symbol if _TICKER.fullmatch(symbol) and any(c.isalpha() for c in symbol) else ""


def dash_quote_fields(quote: dict[str, Any], *, at: datetime, lane: str) -> dict[str, Any]:
    """A stored print and its price basis. Only timely moves count as current."""
    from runner_web.attention import finite_number

    price = finite_number(quote.get("price"))
    if price is not None and price <= 0:
        price = None
    observed = _stamp(quote.get("observed_at") or quote.get("quote_time"))
    age = (at - observed).total_seconds() if price is not None and observed else None
    if age is None:
        freshness = "unavailable" if price is None else "timestamp_unknown"
    elif age < 0:
        freshness = "timestamp_unknown"
    else:
        freshness = "stale" if age > DASH_QUOTE_MAX_AGE_SECONDS else "fresh"
    source = quote.get("price_source") or ("yahoo" if lane == "scan" else None)
    base = _positive_price(quote.get("previous_close"))
    basis_at = _stamp(quote.get("previous_close_as_of"))
    basis_status = quote.get("previous_close_status") or "unavailable"
    change = (
        _change_pct(price, base)
        if basis_status == "settled" and observed and basis_at and basis_at < observed
        else None
    )
    return {
        "price": price,
        "quote_as_of": observed.isoformat() if observed else None,
        "price_age_seconds": int(age) if age is not None and age >= 0 else None,
        "price_source": source,
        "price_lane": lane if price is not None else None,
        "quote_freshness": freshness,
        "quote_confidence": ("uncorroborated" if source else "source_unknown") if price else None,
        "previous_close": base,
        "change_basis": (
            "previous regular-session close"
            if quote.get("previous_close_basis") == "regular_session"
            else quote.get("previous_close_basis")
        ),
        "change_basis_as_of": basis_at.isoformat() if basis_at else None,
        "change_basis_status": basis_status,
        "change_pct": change if freshness == "fresh" else None,
        "historical_change_pct": change if freshness == "stale" else None,
    }


def node_freshness(value: Any, at: datetime) -> dict[str, Any]:
    observed = _stamp(value)
    age = int((at - observed).total_seconds()) if observed and observed <= at else None
    return {
        "as_of": observed.isoformat() if observed else None,
        "age_seconds": age,
        "status": (
            "unavailable"
            if age is None
            else "fresh"
            if age <= DASH_QUOTE_MAX_AGE_SECONDS
            else "stale"
        ),
    }


@lru_cache(maxsize=32)
def _previous_session_close(session_day: date) -> tuple[date, datetime] | None:
    from runner_web.data_health import recent_stock_closes, stock_session_open_for_day

    opened = stock_session_open_for_day(session_day.isoformat())
    return recent_stock_closes(opened - timedelta(seconds=1), count=1)[0] if opened else None


def _daily_close(database: Any, ticker: str, session_day: date) -> float | None:
    row = database.execute(
        "SELECT close FROM market_bars WHERE ticker=? AND source='yahoo' AND interval='1d' "
        "AND bar_time>=? AND bar_time<? ORDER BY bar_time DESC LIMIT 1",
        (ticker, session_day.isoformat(), (session_day + timedelta(days=1)).isoformat()),
    ).fetchone()
    return _positive_price(row["close"]) if row else None


def scanner_change_basis(database: Any, ticker: str, quote: dict[str, Any]) -> dict[str, Any]:
    observed = _stamp(quote.get("quote_time") or quote.get("observed_at"))
    reference = _previous_session_close(observed.astimezone(EASTERN).date()) if observed else None
    if reference is None:
        return {}
    base = _daily_close(database, ticker, reference[0])
    inferred = _change_pct(quote.get("price"), base)
    raw_change = quote.get("change_pct")
    if base is None or inferred is None or not isinstance(raw_change, (float, int)):
        return {}
    return {
        "previous_close": base,
        "previous_close_basis": "regular_session",
        "previous_close_as_of": reference[1].isoformat(),
        "previous_close_status": "settled" if abs(inferred - raw_change) <= 0.03 else "unsettled",
    }


def corroborate_quote(ticker: str, quote: dict[str, Any]) -> dict[str, Any]:
    """Compare a saved close from the same interval and a different provider."""
    source, observed, price = (quote[key] for key in ("price_source", "quote_as_of", "price"))
    if not source or not observed or not price or quote["quote_freshness"] == "timestamp_unknown":
        return {}
    interval = "5m" if quote["price_lane"] == "scan" else "1m"
    with connection() as database:
        matches = database.execute(
            "SELECT source,close FROM market_bars WHERE ticker=? AND bar_time=? "
            "AND interval=? AND source<>? AND source IN ('yahoo','massive') ORDER BY source",
            (ticker, observed, interval, source),
        ).fetchall()
    for match in matches:
        other = _positive_price(match["close"])
        if other is not None:
            return {
                "quote_confidence": (
                    "corroborated"
                    if math.isclose(price, other, rel_tol=0.005)
                    else "sources_differ"
                ),
                "corroboration": {
                    "source": match["source"],
                    "price": other,
                    "observed_at": observed,
                    "interval": interval,
                },
            }
    return {}


def _claim_budget(now: datetime) -> bool:

    window = now - timedelta(seconds=60)
    with _BUDGET_LOCK:
        while _BUDGET_CALLS and _BUDGET_CALLS[0] <= window:
            _BUDGET_CALLS.popleft()
        if len(_BUDGET_CALLS) >= QUOTE_CALLS_PER_MINUTE:
            return False
        _BUDGET_CALLS.append(now)
        return True


def _quote_registry() -> ProviderRegistry:
    registry = ProviderRegistry()
    registry.register(
        YahooQuoteAdapter(fetch_recorder=record_source_fetch, timeout=QUOTE_TIMEOUT_SECONDS)
    )
    registry.route(DataKind.QUOTES, "yahoo")
    return registry


def _stored_quote(database: Any, ticker: str) -> dict[str, Any] | None:
    row = database.execute("SELECT * FROM ticker_quotes WHERE ticker=?", (ticker,)).fetchone()
    return dict(row) if row else None


def _save_quote(database: Any, ticker: str, values: dict[str, Any]) -> None:
    values = dict(values)
    observed = _stamp(values.get("observed_at"))
    base = _positive_price(values.get("previous_close"))
    reference = _previous_session_close(observed.astimezone(EASTERN).date()) if observed else None
    prior = _stored_quote(database, ticker) if reference else None
    prior = prior or {}
    prior_at = _stamp(prior.get("observed_at"))
    same_session = bool(
        observed
        and prior_at
        and observed.astimezone(EASTERN).date() == prior_at.astimezone(EASTERN).date()
    )
    if base and reference and values.get("previous_close_basis") == "regular_session":
        date_hint = values.get("previous_close_date")
        stamp = reference[1].isoformat()
        prior_base = _positive_price(prior.get("previous_close"))
        drift = prior_base is not None and not math.isclose(prior_base, base, rel_tol=0.005)
        pending = same_session and (drift or prior.get("previous_close_status") == "unsettled")
        daily = _daily_close(database, ticker, reference[0])
        settled = (not date_hint or date_hint == reference[0]) and (
            math.isclose(daily, base, rel_tol=0.005) if daily is not None else not pending
        )
        values.update(
            previous_close_as_of=stamp if not date_hint or date_hint == reference[0] else None,
            previous_close_status="settled" if settled else "unsettled",
            change_pct=_change_pct(values.get("price"), base) if settled else None,
        )
    elif values.get("status") == "ok":
        if same_session and prior.get("previous_close_status") in {"settled", "unsettled"}:
            for field in (
                "previous_close",
                "previous_close_basis",
                "previous_close_as_of",
                "previous_close_status",
            ):
                values[field] = prior.get(field)
        else:
            values["previous_close_status"] = "unavailable"
        values["change_pct"] = (
            _change_pct(values.get("price"), values.get("previous_close"))
            if values["previous_close_status"] == "settled"
            else None
        )
    columns = (
        "price",
        "observed_at",
        "session",
        "previous_close",
        "previous_close_basis",
        "previous_close_as_of",
        "previous_close_status",
        "change_pct",
        "day_high",
        "day_low",
        "volume",
        "source",
        "status",
        "last_error",
        "requested_at",
        "collected_at",
    )
    assignments = ",".join(f"{name}=excluded.{name}" for name in columns)
    saved = database.execute(
        f"""
        INSERT INTO ticker_quotes(ticker,{",".join(columns)})
        VALUES({",".join("?" for _ in range(len(columns) + 1))})
        ON CONFLICT(ticker) DO UPDATE SET {assignments}
        WHERE ticker_quotes.status<>'ok'
           OR (excluded.status='ok' AND (
               ticker_quotes.observed_at IS NULL OR excluded.observed_at>=ticker_quotes.observed_at
           ))
        """,
        (ticker, *(values.get(name) for name in columns)),
    )
    if not saved.rowcount:
        database.execute(
            "UPDATE ticker_quotes SET requested_at=?,last_error=? "
            "WHERE ticker=? AND (requested_at IS NULL OR requested_at<=?)",
            (values["requested_at"], values.get("last_error"), ticker, values["requested_at"]),
        )


def _change_pct(price: Any, previous_close: Any) -> float | None:
    try:
        last, base = float(price), float(previous_close)
    except (TypeError, ValueError):
        return None
    if base <= 0:
        return None
    return round((last / base - 1) * 100, 2)


def _public_quote(row: dict[str, Any] | None, now: datetime) -> dict[str, Any] | None:

    if not row:
        return None
    observed_at = _stamp(row.get("observed_at"))
    age = (now - observed_at).total_seconds() if observed_at else None
    return {
        "ticker": str(row["ticker"]),
        "price": row.get("price"),
        "observed_at": row.get("observed_at"),
        "session": row.get("session"),
        "previous_close": row.get("previous_close"),
        "previous_close_basis": row.get("previous_close_basis"),
        "previous_close_as_of": row.get("previous_close_as_of"),
        "previous_close_status": row.get("previous_close_status"),
        "change_pct": row.get("change_pct")
        if row.get("previous_close_status") == "settled"
        else None,
        "day_high": row.get("day_high"),
        "day_low": row.get("day_low"),
        "volume": row.get("volume"),
        "source": row.get("source"),
        "status": row.get("status"),
        "collected_at": row.get("collected_at"),
        "age_seconds": int(age) if age is not None else None,
        "fresh": bool(age is not None and age <= QUOTE_MAX_AGE.total_seconds()),
    }


def _fetch_quote(ticker: str, now: datetime) -> dict[str, Any]:

    values: dict[str, Any] = {
        "source": "yahoo",
        "requested_at": now.isoformat(),
        "status": "error",
        "last_error": None,
    }
    try:
        batch = _quote_registry().fetch(ProviderRequest(kind=DataKind.QUOTES, symbols=(ticker,)))
        quote = next((item for item in batch.quotes if item.symbol == ticker), None)
    except Exception as exc:
        values["last_error"] = type(exc).__name__
        return values
    if quote is None:
        values.update(status="empty", last_error="no_quote")
        return values
    values.update(
        price=quote.last,
        observed_at=quote.observed_at.isoformat(),
        session=quote.session,
        previous_close=quote.previous_close,
        previous_close_date=quote.previous_close_date,
        previous_close_basis="regular_session" if quote.previous_close is not None else None,
        change_pct=_change_pct(quote.last, quote.previous_close),
        day_high=quote.day_high,
        day_low=quote.day_low,
        volume=quote.volume,
        status="ok",
        collected_at=batch.provenance.collected_at.isoformat(),
    )
    return values


def ticker_quote(
    ticker: str,
    *,
    at: datetime | None = None,
    refresh: bool = True,
    ttl_seconds: int | None = None,
) -> dict[str, Any] | None:

    symbol = str(ticker).strip().upper()
    if not symbol:
        return None
    now = _utc(at)
    ttl = QUOTE_TTL_SECONDS if ttl_seconds is None else max(0, ttl_seconds)
    with connection() as database:
        stored = _stored_quote(database, symbol)
    requested_at = _stamp(stored.get("requested_at")) if stored else None
    if stored and requested_at and (now - requested_at).total_seconds() < ttl:
        return _public_quote(stored, now)
    if not refresh or not _claim_budget(now):
        return _public_quote(stored, now)
    with _INFLIGHT_LOCK:
        if symbol in _INFLIGHT:
            return _public_quote(stored, now)
        _INFLIGHT.add(symbol)
    try:
        values = _fetch_quote(symbol, now)
        with connection() as database:
            _save_quote(database, symbol, values)
            saved = _stored_quote(database, symbol)
    finally:
        with _INFLIGHT_LOCK:
            _INFLIGHT.discard(symbol)
    return _public_quote(saved, now)


HOT_SET_LIMIT = max(1, int(os.getenv("HOT_QUOTE_LIMIT", "30")))


def fresh_quotes(tickers: list[str]) -> dict[str, dict[str, Any]]:
    """The stored quote row for each of these tickers, keyed by ticker."""

    symbols = sorted({str(item).strip().upper() for item in tickers if str(item).strip()})
    if not symbols:
        return {}
    found: dict[str, dict[str, Any]] = {}
    with connection() as database:
        for group in (symbols[index : index + 200] for index in range(0, len(symbols), 200)):
            placeholders = ",".join("?" for _ in group)
            rows = database.execute(
                f"SELECT * FROM ticker_quotes WHERE status='ok' AND ticker IN ({placeholders})",
                group,
            ).fetchall()
            for raw in rows:
                row = dict(raw)
                found[str(row["ticker"])] = row
    return found


def refresh_hot_quotes(tickers: list[str], at: datetime | None = None) -> dict[str, int]:
    """Refresh a small hot set in one batched request rather than one call per ticker.

    The per-ticker lane suits a page view, where one name is wanted right now. Keeping
    the whole board warm that way would spend a request per name every cycle, so the
    hot set rides a single batched download instead.
    """

    symbols = sorted({str(item).strip().upper() for item in tickers if str(item).strip()})[
        :HOT_SET_LIMIT
    ]
    if not symbols:
        return {"requested": 0, "stored": 0, "missing": 0}
    now = _utc(at)
    if not _claim_budget(now):
        return {"requested": len(symbols), "stored": 0, "missing": len(symbols)}
    client = YahooMarketData(
        batch_size=len(symbols), timeout=QUOTE_TIMEOUT_SECONDS, fetch_recorder=record_source_fetch
    )
    try:
        result = client.minutes(symbols)
    except Exception:
        return {"requested": len(symbols), "stored": 0, "missing": len(symbols)}
    stored = 0
    timestamp = now.isoformat()
    with connection() as database:
        for symbol in symbols:
            frame = result.frames.get(symbol)
            print_row = _last_print(frame) if frame is not None else None
            if print_row is None:
                continue
            observed_at, values = print_row
            if not observed_at <= now:
                continue
            previous = _previous_close_for(database, symbol, observed_at.astimezone(EASTERN).date())
            _save_quote(
                database,
                symbol,
                {
                    "price": values["last"],
                    "observed_at": observed_at.isoformat(),
                    "session": session_label(observed_at.astimezone(EASTERN)),
                    "previous_close": previous,
                    "previous_close_basis": "regular_session" if previous is not None else None,
                    "change_pct": _change_pct(values["last"], previous),
                    "day_high": values["day_high"],
                    "day_low": values["day_low"],
                    "volume": values["volume"],
                    "source": "yahoo",
                    "status": "ok",
                    "last_error": None,
                    "requested_at": timestamp,
                    "collected_at": timestamp,
                },
            )
            stored += 1
    return {
        "requested": len(symbols),
        "stored": stored,
        "missing": len(symbols) - stored,
    }


def _previous_close_for(database: Any, ticker: str, session_day: date) -> float | None:
    """The prior session's close, so a batched mark can carry a move as well as a price.

    Preserve a verified regular-close reference for the same quote date. Otherwise
    use the daily bar for the immediately preceding trading session.
    """

    row = database.execute(
        "SELECT previous_close,previous_close_basis,previous_close_status,observed_at "
        "FROM ticker_quotes "
        "WHERE ticker=? AND status='ok'",
        (ticker,),
    ).fetchone()
    observed_at = _stamp(row["observed_at"]) if row else None
    if (
        observed_at
        and observed_at.astimezone(EASTERN).date() == session_day
        and row["previous_close_basis"] == "regular_session"
        and row["previous_close_status"] == "settled"
    ):
        stored = _positive_price(row["previous_close"])
        if stored is not None:
            return stored
    reference = _previous_session_close(session_day)
    return _daily_close(database, ticker, reference[0]) if reference else None


def _positive_price(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        price = float(value)
    except (TypeError, ValueError):
        return None
    return round(price, 4) if math.isfinite(price) and round(price, 4) > 0 else None


def price_marks(
    database: Any,
    ticker: str,
    *,
    since: datetime | None = None,
    until: datetime | None = None,
) -> list[tuple[datetime, float, str]]:
    """Every stored price observation for a ticker, newest first.

    The on-demand quote lane and the scanner both observe prices on their own cadence.
    Callers that need "the best price we know right now" should read this rather than
    reaching for one lane, so a Call, a saved target and the page all agree.
    """

    return [
        (mark["observed_at"], mark["price"], mark["source"])
        for mark in _price_observations(database, ticker, since=since, until=until)
    ]


def _price_observations(
    database: Any,
    ticker: str,
    *,
    since: datetime | None = None,
    until: datetime | None = None,
) -> list[dict[str, Any]]:
    """Keep each price, change and reference from the same stored observation."""

    symbol = str(ticker).strip().upper()
    if not symbol:
        return []
    marks: list[dict[str, Any]] = []

    def offer(raw_price: Any, raw_stamp: Any, source: str, row: Any) -> None:
        price, observed_at = _positive_price(raw_price), _stamp(raw_stamp)
        if price is None or observed_at is None:
            return
        if since is not None and observed_at < since:
            return
        if until is not None and observed_at > until:
            return
        marks.append(
            {
                "observed_at": observed_at,
                "price": price,
                "source": source,
                "price_source": row["price_source"],
                "change_pct": row["change_pct"],
                "previous_close": row["previous_close"],
                "previous_close_basis": row["previous_close_basis"],
                "previous_close_as_of": row["previous_close_as_of"],
                "previous_close_status": row["previous_close_status"],
                "volume": row["volume"],
            }
        )

    quote = database.execute(
        "SELECT price,observed_at,change_pct,previous_close,previous_close_basis,volume,"
        "previous_close_as_of,previous_close_status,"
        "source AS price_source FROM ticker_quotes "
        "WHERE ticker=? AND status='ok'",
        (symbol,),
    ).fetchone()
    if quote:
        offer(quote["price"], quote["observed_at"], "quote", quote)
    snapshot = database.execute(
        """
        SELECT price,quote_time,change_pct,NULL AS previous_close,NULL AS volume,
               'regular_session' AS previous_close_basis,'yahoo' AS price_source,
               NULL AS previous_close_as_of,NULL AS previous_close_status
        FROM scan_snapshots
        WHERE ticker=? ORDER BY captured_at DESC LIMIT 1
        """,
        (symbol,),
    ).fetchone()
    if snapshot:
        scan = dict(snapshot)
        scan.update(scanner_change_basis(database, symbol, scan))
        offer(scan["price"], scan["quote_time"], "scan", scan)
    return sorted(
        marks, key=lambda mark: (mark["observed_at"], mark["price"], mark["source"]), reverse=True
    )


def market_mark(
    ticker: str,
    *,
    at: datetime | None = None,
    refresh: bool = True,
) -> dict[str, Any] | None:
    """The freshest price we know for a ticker, with its age and where it came from."""

    symbol = str(ticker).strip().upper()
    if not symbol:
        return None
    now = _utc(at)
    if refresh:
        try:
            ticker_quote(symbol, at=now)
        except Exception:
            LOG.debug("Quote refresh failed for %s", symbol, exc_info=True)
    with connection() as database:
        marks = _price_observations(database, symbol, until=now)
    if not marks:
        return None
    mark = marks[0]
    observed_at = mark["observed_at"]
    return {
        **mark,
        "ticker": symbol,
        "observed_at": observed_at.isoformat(),
        "age_seconds": max(0, int((now - observed_at).total_seconds())),
        "session": session_label(observed_at.astimezone(EASTERN)),
    }


def market_session(at: datetime | None = None) -> str:
    return session_label(_utc(at).astimezone(EASTERN))
