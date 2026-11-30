from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest

from runner_watch.universe import UniverseEntry
from runner_web import db, stock_coverage

NOW = datetime(2026, 11, 30, 15, tzinfo=UTC)


@pytest.fixture(autouse=True)
def isolated_stock_coverage_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_PATH", tmp_path / "stock-coverage.sqlite3")
    monkeypatch.setattr(db, "DATABASE_URL", "")
    monkeypatch.setattr(db, "REQUIRE_DATABASE_URL", False)
    db.init_db()


def test_concurrent_requests_for_share_class_aliases_add_one_shared_stock():
    aliases = ("brk.b", "$BRK-B", " BRK-B ", "$brk.b")

    def request(alias):
        return stock_coverage.request_stock_lookup(alias, at=NOW)

    with ThreadPoolExecutor(max_workers=len(aliases)) as pool:
        requests = list(pool.map(request, aliases))

    assert all(item and item["ticker"] == "BRK-B" for item in requests)
    assert {item["status"] for item in requests} == {"pending"}
    with db.connection() as database:
        assert database.execute("SELECT COUNT(*) FROM stock_coverage").fetchone()[0] == 1
    assert stock_coverage.stock_lookup_status("brk.b")["ticker"] == "BRK-B"
    assert stock_coverage.search_shared_stocks("BRK-B") == []

    stock_coverage.refresh_stock_coverage(
        at=NOW,
        load_directory=lambda: ([UniverseEntry("BRK-B", "Berkshire Hathaway", "NYSE")], []),
    )

    found = stock_coverage.search_shared_stocks("Berkshire")
    assert [item["ticker"] for item in found] == ["BRK-B"]
    assert stock_coverage.stock_lookup_status("BRK-B")["status"] == "covered"


@pytest.mark.parametrize("bad", ["", "$", "1234", "BAD/ID", "ANOTHER WORD", "AB--CD"])
def test_invalid_symbols_do_not_enter_the_lookup_queue(bad):
    assert stock_coverage.request_stock_lookup(bad, at=NOW) is None
    assert stock_coverage.stock_lookup_status(bad) is None
    with db.connection() as database:
        assert database.execute("SELECT COUNT(*) FROM stock_coverage").fetchone()[0] == 0


def test_partial_directory_can_confirm_a_stock_but_cannot_rule_one_out():
    stock_coverage.request_stock_lookup("offb", at=NOW)
    stock_coverage.request_stock_lookup("miss", at=NOW)
    stock_coverage.refresh_stock_coverage(
        at=NOW,
        load_directory=lambda: (
            [UniverseEntry("OFFB", "Off-board Industries", "NASDAQ")],
            ["Could not refresh the other-listed symbol directory"],
        ),
    )

    assert stock_coverage.stock_lookup_status("OFFB")["status"] == "covered"
    assert stock_coverage.stock_lookup_status("MISS")["status"] == "unavailable"
    found = stock_coverage.search_shared_stocks("industries")
    assert [item["ticker"] for item in found] == ["OFFB"]


def test_fresh_sec_listing_is_added_for_all_readers_immediately():
    with db.connection() as database:
        database.execute(
            "INSERT INTO sec_companies(cik,ticker,name,exchange,refreshed_at) VALUES(?,?,?,?,?)",
            (90001, "OFFB", "Off-board Industries", "NYSE", NOW.isoformat()),
        )

    requested = stock_coverage.request_stock_lookup("offb", at=NOW)

    assert requested["status"] == "covered"
    assert requested["source"] == "sec"
    found = stock_coverage.search_shared_stocks("industries")
    assert [item["ticker"] for item in found] == ["OFFB"]


def test_shared_worker_assesses_a_looked_up_name_without_a_board_snapshot():
    with db.connection() as database:
        database.execute(
            "INSERT INTO sec_companies(cik,ticker,name,exchange,refreshed_at) VALUES(?,?,?,?,?)",
            (90001, "OFFB", "Off-board Industries", "NYSE", NOW.isoformat()),
        )
    requested = stock_coverage.request_stock_lookup("OFFB", at=NOW)
    assert stock_coverage.shared_assessment(requested) == {"status": "pending"}

    def collect(symbols, at):
        assert symbols == ["OFFB"]
        return {
            "OFFB": {
                "status": "assessed",
                "captured_at": at.isoformat(),
                "trade_state": "WATCH",
                "rug_level": "HIGH",
            }
        }

    assert stock_coverage.refresh_shared_stock_assessments(
        at=NOW,
        market_active=False,
        collect=collect,
    ) == {"requested": 1, "assessed": 1}
    assessment = stock_coverage.shared_assessment(stock_coverage.stock_lookup_status("OFFB"))
    assert assessment["trade_state"] == "WATCH" and assessment["rug_level"] == "HIGH"


def test_only_complete_directory_absence_marks_a_symbol_not_listed():
    stock_coverage.request_stock_lookup("miss", at=NOW)
    stock_coverage.refresh_stock_coverage(
        at=NOW,
        load_directory=lambda: ([UniverseEntry("OFFB", "Off-board Industries", "NYSE")], []),
    )

    assert stock_coverage.stock_lookup_status("MISS")["status"] == "not_listed"
    assert stock_coverage.search_shared_stocks() == []


def test_provider_error_retries_after_a_delay_without_losing_the_request():
    attempts = []

    def failing_directory():
        attempts.append("failed")
        raise OSError("listing feed unavailable")

    def recovered_directory():
        attempts.append("recovered")
        return [UniverseEntry("TEST", "Test Holdings", "NYSE")], []

    stock_coverage.request_stock_lookup("TEST", at=NOW)
    stock_coverage.refresh_stock_coverage(at=NOW, load_directory=failing_directory)

    assert stock_coverage.stock_lookup_status("TEST")["status"] == "unavailable"
    assert stock_coverage.search_shared_stocks("TEST") == []
    stock_coverage.refresh_stock_coverage(
        at=NOW + timedelta(seconds=1), load_directory=recovered_directory
    )
    assert attempts == ["failed"]
    stock_coverage.refresh_stock_coverage(
        at=NOW + timedelta(hours=1), load_directory=recovered_directory
    )

    assert attempts == ["failed", "recovered"]
    assert stock_coverage.stock_lookup_status("TEST")["status"] == "covered"
    assert [item["ticker"] for item in stock_coverage.search_shared_stocks("Test")] == ["TEST"]


def test_repeated_searches_and_later_directory_failure_keep_existing_coverage():
    stock_coverage.request_stock_lookup("TEST", at=NOW)
    stock_coverage.refresh_stock_coverage(
        at=NOW,
        load_directory=lambda: ([UniverseEntry("TEST", "Test Holdings", "NYSE")], []),
    )
    later = NOW + timedelta(days=7)

    assert stock_coverage.request_stock_lookup("$test", at=later)["status"] == "covered"
    stock_coverage.request_stock_lookup("MISS", at=later)
    stock_coverage.refresh_stock_coverage(
        at=later, load_directory=lambda: ([], ["Directory timed out"])
    )

    assert stock_coverage.stock_lookup_status("TEST")["status"] == "covered"
    assert stock_coverage.stock_lookup_status("MISS")["status"] == "unavailable"
    assert [item["ticker"] for item in stock_coverage.search_shared_stocks()] == ["TEST"]


def test_shared_quotes_rotate_bounded_batches_and_keep_existing_membership(monkeypatch):
    monkeypatch.setattr(stock_coverage, "QUOTE_BATCH_SIZE", 2)
    symbols = ["AAA", "BBB", "CCC"]
    for ticker in [*symbols, "MISS"]:
        stock_coverage.request_stock_lookup(ticker, at=NOW)
    stock_coverage.refresh_stock_coverage(
        at=NOW,
        load_directory=lambda: ([UniverseEntry(symbol, symbol, "NYSE") for symbol in symbols], []),
    )
    batches = []

    def refresh(tickers, at):
        batches.append(tickers)
        return {"requested": len(tickers), "stored": 0, "missing": len(tickers)}

    assert (
        stock_coverage.refresh_shared_stock_quotes(at=NOW, market_active=False, refresh=refresh)[
            "requested"
        ]
        == 2
    )
    assert (
        stock_coverage.refresh_shared_stock_quotes(at=NOW, market_active=False, refresh=refresh)[
            "requested"
        ]
        == 1
    )
    later = NOW + stock_coverage.QUOTE_REFRESH
    assert (
        stock_coverage.refresh_shared_stock_quotes(at=later, market_active=False, refresh=refresh)[
            "requested"
        ]
        == 0
    )
    assert (
        stock_coverage.refresh_shared_stock_quotes(at=later, market_active=True, refresh=refresh)[
            "requested"
        ]
        == 2
    )

    assert batches == [["AAA", "BBB"], ["CCC"], ["AAA", "BBB"]]
    assert {record["ticker"] for record in stock_coverage.search_shared_stocks()} == set(symbols)
