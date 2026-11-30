from __future__ import annotations

import asyncio
import logging
import os
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from runner_web.congressional_disclosures import (
    house_disclosures_enabled,
    refresh_house_disclosures,
)
from runner_web.db import connection
from runner_web.discovery_sources import (
    apewisdom_social_enabled,
    bluesky_search_enabled,
    discovery_sources_enabled,
    discovery_watchlist,
    gdelt_news_enabled,
    refresh_apewisdom_social,
    refresh_bluesky_social,
    refresh_gdelt_news,
    refresh_yahoo_news,
    yahoo_news_enabled,
)
from runner_web.free_risk_sources import (
    free_legal_sources_enabled,
    refresh_free_legal_sources,
)
from runner_web.nasdaq_halts import refresh_halt_splits, refresh_trade_halts
from runner_web.sec_delistings import refresh_delisting_notices

LOG = logging.getLogger(__name__)


def _state(worker: str, error: str = "") -> None:
    timestamp = datetime.now(UTC).isoformat()
    try:
        with connection() as database:
            for key, value in (
                (f"{worker}_last_run", timestamp),
                (f"{worker}_last_error", error[:500]),
            ):
                database.execute(
                    """
                    INSERT INTO worker_state(key,value,updated_at) VALUES(?,?,?)
                    ON CONFLICT(key) DO UPDATE SET
                        value=excluded.value,updated_at=excluded.updated_at
                    """,
                    (key, value, timestamp),
                )
    except Exception:
        LOG.debug("Could not record %s worker state", worker, exc_info=True)


EASTERN = ZoneInfo("America/New_York")
DISCOVERY_INTERVAL_SECONDS = max(15, int(os.getenv("DISCOVERY_INTERVAL_SECONDS", "30")))
FREE_LEGAL_INTERVAL_SECONDS = max(
    3_600,
    int(os.getenv("FREE_LEGAL_INTERVAL_SECONDS", "86400")),
)
HOUSE_DISCLOSURE_INTERVAL_SECONDS = max(
    300,
    int(os.getenv("HOUSE_DISCLOSURE_INTERVAL_SECONDS", "900")),
)


def trade_halts_enabled() -> bool:
    return os.getenv("NASDAQ_TRADE_HALTS_ENABLED", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def extended_us_session_is_open(value: datetime | None = None) -> bool:
    eastern = (value or datetime.now(UTC)).astimezone(EASTERN)
    minutes = eastern.hour * 60 + eastern.minute
    return eastern.weekday() < 5 and 4 * 60 <= minutes < 20 * 60


async def trading_halt_worker() -> None:
    next_actions = datetime.min.replace(tzinfo=UTC)
    while True:
        if trade_halts_enabled() and extended_us_session_is_open():
            try:
                await asyncio.to_thread(refresh_trade_halts)
                _state("trading_halts")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _state("trading_halts", str(exc))
                LOG.warning("Nasdaq halt refresh failed: %s", exc)
            current = datetime.now(UTC)
            if current >= next_actions:
                next_actions = current + timedelta(minutes=10)
                try:
                    await asyncio.to_thread(refresh_halt_splits, at=current)
                except Exception:
                    LOG.warning("Halt corporate actions refresh failed", exc_info=True)
        await asyncio.sleep(60)


DELISTING_INTERVAL_SECONDS = 12 * 3600


async def delisting_notice_worker() -> None:
    """Twice a day, the last 90 days of delisting notices from EDGAR full-text search."""

    await asyncio.sleep(45)
    while True:
        try:
            await asyncio.to_thread(refresh_delisting_notices)
            _state("delisting_notices")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _state("delisting_notices", str(exc))
            LOG.warning("Delisting notice sweep failed: %s", exc)
        await asyncio.sleep(DELISTING_INTERVAL_SECONDS)


async def house_disclosure_worker() -> None:

    await asyncio.sleep(35)
    while True:
        started = asyncio.get_running_loop().time()
        if house_disclosures_enabled():
            try:
                await asyncio.to_thread(refresh_house_disclosures)
                _state("house_disclosures")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _state("house_disclosures", str(exc))
                LOG.warning("House disclosure refresh failed: %s", exc)
        elapsed = asyncio.get_running_loop().time() - started
        await asyncio.sleep(max(30, HOUSE_DISCLOSURE_INTERVAL_SECONDS - elapsed))


async def discovery_source_worker() -> None:

    await asyncio.sleep(25)
    cursor = 0
    while True:
        started = asyncio.get_running_loop().time()
        if discovery_sources_enabled():
            try:
                watchlist = await asyncio.to_thread(discovery_watchlist, 30)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                LOG.warning("Discovery watchlist refresh failed: %s", exc)
                watchlist = []
            if watchlist:
                target = watchlist[cursor % len(watchlist)]
                cursor += 1
                calls = []
                labels = []
                if yahoo_news_enabled():
                    calls.append(
                        asyncio.to_thread(
                            refresh_yahoo_news,
                            target["ticker"],
                            target["company"],
                        )
                    )
                    labels.append("Yahoo news")
                if gdelt_news_enabled():
                    calls.append(
                        asyncio.to_thread(
                            refresh_gdelt_news,
                            target["ticker"],
                            target["company"],
                        )
                    )
                    labels.append("GDELT")
                if bluesky_search_enabled():
                    calls.append(asyncio.to_thread(refresh_bluesky_social, target["ticker"]))
                    labels.append("Bluesky")
                results = await asyncio.gather(
                    *calls,
                    return_exceptions=True,
                )
                errors = [
                    f"{source}: {result}"
                    for source, result in zip(labels, results, strict=True)
                    if isinstance(result, Exception)
                ]
                if errors:
                    _state("discovery_sources", "; ".join(errors))
                    for error in errors:
                        LOG.warning("%s discovery refresh failed", error)
                else:
                    _state("discovery_sources")
        elapsed = asyncio.get_running_loop().time() - started
        await asyncio.sleep(max(5, DISCOVERY_INTERVAL_SECONDS - elapsed))


async def apewisdom_source_worker() -> None:

    await asyncio.sleep(15)
    next_legal_refresh = 0.0
    while True:
        if apewisdom_social_enabled():
            try:
                watchlist = await asyncio.to_thread(discovery_watchlist, 30)
                if watchlist:
                    await asyncio.to_thread(refresh_apewisdom_social, watchlist)
                _state("apewisdom")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _state("apewisdom", str(exc))
                LOG.warning("ApeWisdom social refresh failed: %s", exc)
        loop_time = asyncio.get_running_loop().time()
        if free_legal_sources_enabled() and loop_time >= next_legal_refresh:
            try:
                await asyncio.to_thread(refresh_free_legal_sources)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                LOG.warning("Free legal source refresh failed: %s", exc)
            finally:
                next_legal_refresh = loop_time + FREE_LEGAL_INTERVAL_SECONDS
        await asyncio.sleep(900)
