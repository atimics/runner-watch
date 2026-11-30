import asyncio
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from runner_web import db, memecoin_store, memecoins
from runner_web.db import connection, init_db

AT = datetime(2026, 9, 5, 7, tzinfo=UTC)


def coin(coin_id="dogecoin", **extra):
    return {
        "id": coin_id,
        "symbol": "doge",
        "name": "Dogecoin",
        "current_price": 0.12,
        "market_cap": 18_000_000_000,
        "total_volume": 900_000_000,
        "price_change_percentage_24h": 2.5,
        "last_updated": AT.isoformat(),
        **extra,
    }


@pytest.fixture
def market_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_PATH", tmp_path / "memecoins.db")
    monkeypatch.setattr(db, "DATABASE_URL", "")
    monkeypatch.setattr(db, "REQUIRE_DATABASE_URL", False)
    monkeypatch.setenv("MEMECOINS_ENABLED", "true")
    init_db()


def seed(rows=None, at=AT):
    body = json.dumps(rows if rows is not None else [coin()]).encode()
    with patch.object(
        memecoins,
        "_collect_helius",
        side_effect=lambda **_: (memecoins.normalize_memecoins(json.loads(body)), {}),
    ):
        return memecoins.refresh_memecoins(download=lambda *_: body, at=at)


def test_normalization_uses_coin_ids_and_keeps_tiny_prices():
    rows = memecoins.normalize_memecoins(
        [
            coin("first", current_price=0.0000000000042),
            coin("second"),
            coin("first", current_price=10),
            coin("../bad"),
            coin("zero", current_price=0),
            coin("bool", current_price=True),
            coin("nan", current_price=float("nan")),
            None,
        ]
    )
    assert [row["id"] for row in rows] == ["first", "second"]
    assert rows[0]["price"] == 0.0000000000042
    assert rows[0]["source_url"] == "https://www.coingecko.com/en/coins/first"
    assert rows[0]["symbol"] == rows[1]["symbol"] == "DOGE"


def test_unknown_fields_keep_their_meaning():
    row = memecoins.normalize_memecoins(
        [
            coin(
                total_volume=-1,
                market_cap=float("inf"),
                price_change_percentage_24h=None,
                last_updated="2026-09-05T07:00:00",
            )
        ]
    )[0]
    assert row["volume_24h"] is row["market_cap"] is row["change_24h"] is None
    assert row["observed_at"] is None


@pytest.mark.parametrize(
    "payload", [{"error": "rate limit"}, [], [coin(current_price=-1)], [coin()] * 101]
)
def test_invalid_feed_is_rejected(payload):
    with pytest.raises(ValueError):
        memecoins.normalize_memecoins(payload)


def test_refresh_records_source_and_shares_request_budget(market_db):
    result = seed()
    assert result["status"] == "ok"
    assert (
        memecoins.refresh_memecoins(download=lambda *_: pytest.fail("duplicate fetch"), at=AT)[
            "status"
        ]
        == "cached"
    )
    assert seed(at=AT + timedelta(seconds=300))["status"] == "ok"
    with connection() as database:
        runs = database.execute("SELECT * FROM ingestion_runs WHERE source='helius'").fetchall()
        assert len(runs) == 2
        assert all(row["status"] == "success" and row["received_count"] == 1 for row in runs)
        assert database.execute("SELECT COUNT(*) FROM scan_snapshots").fetchone()[0] == 0
    market = memecoins.memecoin_market(at=AT + timedelta(seconds=301))
    assert market["rows"][0]["price_label"] == "$0.12"
    assert market["rows"][0]["volume_label"] == "$900.00M"
    assert market["status"] == "ok"


def test_source_failure_keeps_saved_snapshot_and_retries_on_cadence(market_db):
    seed()

    def fail(*_):
        raise HTTPError(memecoins.POOL_QUOTES_URL, 429, "Too many requests", {}, None)

    assert (
        memecoins.refresh_memecoins(download=fail, at=AT + timedelta(minutes=5))["status"]
        == "error"
    )
    market = memecoins.memecoin_market(at=AT + timedelta(minutes=6))
    assert market["rows"][0]["price"] == 0.12
    assert market["collected_at"] == AT.isoformat()
    assert market["refresh_failed"] is True
    assert memecoins.memecoin_market(at=AT + timedelta(minutes=16))["status"] == "stale"
    seed(at=AT + timedelta(minutes=20))
    assert memecoins.memecoin_market(at=AT + timedelta(minutes=20))["refresh_failed"] is False


def test_bad_and_empty_responses_preserve_last_success(market_db):
    seed()
    assert seed([], at=AT + timedelta(minutes=5))["status"] == "error"
    assert memecoins.memecoin_market(at=AT + timedelta(minutes=6))["rows"][0]["id"] == "dogecoin"


def test_sort_search_and_stale_times(market_db):
    seed(
        [
            coin(
                "shiba-inu",
                symbol="shib",
                name="Shiba Inu",
                current_price=0.00001234,
                total_volume=3,
                price_change_percentage_24h=-10,
            ),
            coin(
                "pepe", symbol="pepe", name="Pepe", total_volume=5, price_change_percentage_24h=20
            ),
            coin(
                "dogecoin", total_volume=None, price_change_percentage_24h=None, last_updated=None
            ),
            coin("future", total_volume=1, last_updated=(AT + timedelta(hours=1)).isoformat()),
        ]
    )
    market = memecoins.memecoin_market(at=AT)
    assert [row["id"] for row in market["rows"]] == ["pepe", "shiba-inu", "future", "dogecoin"]
    assert market["rows"][-1]["stale"] is True
    assert market["rows"][-2]["stale"] is True
    assert memecoins.memecoin_market(sort="losers", at=AT)["rows"][0]["id"] == "shiba-inu"
    assert memecoins.memecoin_market(sort="gainers", at=AT)["rows"][0]["id"] == "pepe"
    filtered = memecoins.memecoin_market(query=" SHIB ", at=AT)
    assert filtered["total"] == 4 and len(filtered["rows"]) == 1
    assert filtered["rows"][0]["price_label"] == "$0.00001234"
    assert memecoins.memecoin_market(sort="bad", at=AT)["sort"] == "volume"


def test_search_puts_the_typed_address_ahead_of_coins_that_copy_its_name(market_db):
    real = "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"
    copy = "DezXAZuKq8vGmRQCZ3tYkLpWbNe5Hs7Dr2FjAoPcpump"
    rows = memecoins.normalize_memecoins(
        [coin("real", total_volume=1), coin("copy", total_volume=1_000)]
    )
    for row, address in zip(rows, (real, copy), strict=True):
        row.update(token_address=address, claimed_symbol="BONK", claimed_name="Bonk")
    # The copy names itself after the real coin's address tail.
    rows[1]["claimed_name"] = "Bonk " + real[-6:]
    with patch.object(memecoins, "_collect_helius", side_effect=lambda **_: (rows, {})):
        memecoins.refresh_memecoins(download=lambda *_: b"", at=AT)

    by_name = memecoins.memecoin_market(query="bonk", at=AT)["rows"]
    assert [row["id"] for row in by_name] == ["copy", "real"]
    by_address = memecoins.memecoin_market(query=real, at=AT)["rows"]
    assert [row["id"] for row in by_address] == ["real"]
    tail = memecoins.memecoin_market(query=real[-6:], at=AT)["rows"]
    assert [row["id"] for row in tail] == ["real", "copy"]
    assert by_address[0]["symbol"] == real[:6] + "…" + real[-6:]
    assert by_address[0]["name"] == real


def test_pending_disabled_and_failure_before_first_snapshot(market_db, monkeypatch):
    assert memecoins.memecoin_market(at=AT)["status"] == "pending"
    seed([])
    assert memecoins.memecoin_market(at=AT)["status"] == "unavailable"
    monkeypatch.setenv("MEMECOINS_ENABLED", "false")
    assert (
        memecoins.refresh_memecoins(download=lambda *_: pytest.fail("disabled fetch"))["status"]
        == "disabled"
    )
    assert memecoins.memecoin_market(at=AT)["status"] == "disabled"


def test_public_routes_render_prices_and_escape_provider_text(market_db, monkeypatch):
    from runner_web import main

    current = datetime.now(UTC)
    seed(
        [coin(name='<script>alert("coin")</script>', last_updated=current.isoformat())], at=current
    )
    monkeypatch.setattr(main, "enforce_rate", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(main, "current_user", lambda *_: None)
    client = TestClient(main.app)
    try:
        response = client.get("/memecoins")
        assert response.status_code == 200
        assert "$0.12" in response.text
        assert '<script>alert("coin")</script>' not in response.text
        assert "&lt;script&gt;" in response.text
        assert 'class="ticker-list market-memecoins"' in response.text
        assert "?view=list" not in response.text
        assert response.headers["X-Frame-Options"] == "DENY"
        detail = client.get("/memecoins/coin/dogecoin")
        assert detail.status_code == 200
        assert detail.headers["X-Frame-Options"] == "SAMEORIGIN"
        assert "frame-ancestors 'self'" in detail.headers["Content-Security-Policy"]
        data = client.get("/api/memecoins?q=doge&sort=market_cap").json()
        assert data["currency"] == "USD"
        assert data["rows"][0]["id"] == "dogecoin"
        assert data["source"] == "CoinGecko"
    finally:
        client.close()


def test_worker_refresh_runs_in_a_thread_and_cancels(monkeypatch):
    from runner_web import main

    calls = []

    async def run_refresh(function):
        calls.append(function)
        return []

    async def sleep(seconds):
        # Start to start: the sleep is the interval less what the refresh used.
        assert memecoins.REFRESH_SECONDS < seconds <= memecoins.REFRESH_SECONDS + 1
        raise asyncio.CancelledError

    monkeypatch.setattr(main, "run_in_threadpool", run_refresh)
    monkeypatch.setattr(main.asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(main.memecoin_worker())
    # Pending Call orders fill right after each refresh brings a new quote.
    assert calls == [main.refresh_memecoins, main.fill_memecoin_call_orders]


def test_download_uses_public_pool_quote_request(monkeypatch):
    import io

    seen = []

    def open_url(request, timeout):
        seen.append((request, timeout))
        return io.BytesIO(b"[]")

    monkeypatch.setattr(memecoins.urllib.request, "urlopen", open_url)
    assert memecoins._download(memecoins.POOL_QUOTES_URL, 10) == b"[]"
    params = parse_qs(urlparse(seen[0][0].full_url).query)
    assert params == {}
    assert urlparse(seen[0][0].full_url).path.endswith("/networks/solana/pools/multi/")


def test_detail_has_its_quote_receipt_and_optional_market_fields(market_db):
    result = seed(
        [
            coin(
                high_24h=0.13,
                low_24h=0.11,
                fully_diluted_valuation=20_000_000_000,
                circulating_supply=0,
                total_supply=150_000_000_000,
                max_supply=None,
            )
        ]
    )

    detail = memecoins.memecoin_detail("dogecoin", at=AT)

    assert detail is not None
    assert detail["status"] == "ok"
    assert detail["in_current_snapshot"] is True
    assert detail["coin"]["detail_url"] == "/memecoins/coin/dogecoin"
    assert detail["coin"]["price_label"] == "$0.12"
    assert detail["coin"]["volume_label"] == "$900.00M"
    assert detail["coin"]["market_cap_label"] == "$18.00B"
    assert detail["coin"]["high_24h"] == 0.13
    assert detail["coin"]["low_24h"] == 0.11
    assert detail["coin"]["fully_diluted_valuation"] == 20_000_000_000
    assert detail["coin"]["circulating_supply"] == 0
    assert detail["coin"]["total_supply"] == 150_000_000_000
    assert detail["coin"]["max_supply"] is None
    assert detail["evidence"] == {
        "source_url": "https://www.coingecko.com/en/coins/dogecoin",
        "run_id": result["run_id"],
        "observed_at": AT.isoformat(),
        "collected_at": AT.isoformat(),
        "checks": {
            "source_time_known": True,
            "quote_fresh": True,
            "volume_known": True,
            "market_cap_known": True,
        },
    }
    assert detail["history"] == [
        {"observed_at": AT.isoformat(), "collected_at": AT.isoformat(), "price": 0.12}
    ]
    assert memecoins.memecoin_market(at=AT)["rows"][0]["detail_url"] == "/memecoins/coin/dogecoin"


def test_detail_keeps_coin_identity_separate_from_symbols(market_db):
    seed([coin("first", current_price=0.1), coin("second", current_price=0.2)])

    first = memecoins.memecoin_detail("first", at=AT)
    second = memecoins.memecoin_detail("second", at=AT)

    assert first["coin"]["symbol"] == second["coin"]["symbol"] == "DOGE"
    assert first["coin"]["price"] == first["history"][0]["price"] == 0.1
    assert second["coin"]["price"] == second["history"][0]["price"] == 0.2
    assert memecoins.memecoin_detail("DOGE", at=AT) is None
    assert memecoins.memecoin_detail("unknown", at=AT) is None
    assert memecoins.memecoin_detail("../first", at=AT) is None


def test_coin_that_leaves_snapshot_keeps_its_own_receipt_and_freshness(market_db):
    original = seed()
    next_at = AT + timedelta(minutes=5)
    latest = seed([coin("pepe", last_updated=next_at.isoformat())], at=next_at)

    detail = memecoins.memecoin_detail("dogecoin", at=AT + timedelta(minutes=6))

    assert [row["id"] for row in memecoins.memecoin_market(at=next_at)["rows"]] == ["pepe"]
    assert detail["in_current_snapshot"] is False
    assert detail["status"] == "ok"
    assert detail["coin"]["stale"] is False
    assert detail["collected_at"] == AT.isoformat()
    assert detail["evidence"]["run_id"] == original["run_id"]
    assert detail["evidence"]["run_id"] != latest["run_id"]
    stale = memecoins.memecoin_detail("dogecoin", at=AT + timedelta(minutes=16))
    assert stale["status"] == "stale"
    assert stale["coin"]["stale"] is True


def test_history_keeps_real_observations_in_time_order(market_db):
    seed()
    seed(at=AT + timedelta(minutes=5))
    new_at = AT + timedelta(minutes=10)
    seed([coin(current_price=0.14, last_updated=new_at.isoformat())], at=new_at)

    detail = memecoins.memecoin_detail("dogecoin", at=new_at)

    assert [point["observed_at"] for point in detail["history"]] == [
        AT.isoformat(),
        new_at.isoformat(),
    ]
    assert [point["price"] for point in detail["history"]] == [0.12, 0.14]
    assert detail["history"][0]["collected_at"] == (AT + timedelta(minutes=5)).isoformat()


@pytest.mark.parametrize("observed_at", [None, "2026-09-05T07:00:00", "2026-09-05T08:00:00Z"])
def test_history_requires_a_plausible_source_time(market_db, observed_at):
    seed([coin(last_updated=observed_at)])

    detail = memecoins.memecoin_detail("dogecoin", at=AT)

    assert detail["status"] == "stale"
    assert detail["coin"]["stale"] is True
    assert detail["history"] == []


def test_history_storage_and_detail_query_are_bounded(market_db, monkeypatch):
    monkeypatch.setattr(memecoin_store, "MAX_HISTORY_POINTS", 3)
    monkeypatch.setattr(memecoin_store, "MAX_DETAIL_HISTORY", 2)
    for index in range(4):
        collected = AT + timedelta(minutes=index * 5)
        seed([coin(current_price=1 + index, last_updated=collected.isoformat())], at=collected)

    detail = memecoins.memecoin_detail("dogecoin", at=collected, history_limit=10_000)

    assert [point["price"] for point in detail["history"]] == [3, 4]
    with connection() as database:
        assert database.execute("SELECT COUNT(*) FROM memecoin_quote_history").fetchone()[0] == 3
    later = AT + timedelta(days=8)
    seed([coin("pepe", last_updated=later.isoformat())], at=later)
    retired = memecoins.memecoin_detail("dogecoin", at=later)
    assert retired["coin"]["price"] == 4
    assert retired["status"] == "stale"
    assert retired["history"] == []
    with connection() as database:
        assert database.execute("SELECT COUNT(*) FROM memecoin_quote_history").fetchone()[0] == 1
        assert database.execute("SELECT COUNT(*) FROM memecoin_assets").fetchone()[0] == 2


def test_failed_refresh_keeps_detail_receipt_and_disabled_feed_marks_it_stale(
    market_db, monkeypatch
):
    original = seed()
    seed([], at=AT + timedelta(minutes=5))

    detail = memecoins.memecoin_detail("dogecoin", at=AT + timedelta(minutes=6))

    assert detail["refresh_failed"] is True
    assert detail["coin"]["price"] == 0.12
    assert detail["evidence"]["run_id"] == original["run_id"]
    monkeypatch.setenv("MEMECOINS_ENABLED", "false")
    disabled = memecoins.memecoin_detail("dogecoin", at=AT + timedelta(minutes=6))
    assert disabled["status"] == "disabled"
    assert disabled["coin"]["stale"] is True
    assert disabled["evidence"]["checks"]["quote_fresh"] is False


def test_detail_reads_existing_snapshot_before_first_collection_after_upgrade(market_db):
    rows = memecoins.normalize_memecoins([coin()])
    with connection() as database:
        database.execute(
            "INSERT INTO worker_state(key,value,updated_at) VALUES(?,?,?)",
            (
                "memecoins_snapshot",
                json.dumps({"rows": rows, "collected_at": AT.isoformat(), "run_id": "old-run"}),
                AT.isoformat(),
            ),
        )

    detail = memecoins.memecoin_detail("dogecoin", at=AT)

    assert detail["status"] == "ok"
    assert detail["evidence"]["run_id"] == "old-run"
    assert detail["history"] == []


def test_upgrade_keeps_legacy_coin_after_the_first_new_snapshot(market_db, monkeypatch):
    with connection() as database:
        database.execute("DROP TABLE memecoin_quote_history")
        database.execute("DROP TABLE memecoin_assets")
        database.execute("DELETE FROM schema_migrations WHERE version=55")
        database.execute(
            "INSERT INTO worker_state(key,value,updated_at) VALUES(?,?,?)",
            (
                "memecoins_snapshot",
                json.dumps(
                    {
                        "rows": memecoins.normalize_memecoins([coin()]),
                        "collected_at": AT.isoformat(),
                        "run_id": "legacy-run",
                    }
                ),
                AT.isoformat(),
            ),
        )

    init_db()
    later = AT + timedelta(minutes=5)
    seed([coin("pepe", last_updated=later.isoformat())], at=later)
    detail = memecoins.memecoin_detail("dogecoin", at=later)

    assert detail["coin"]["price"] == 0.12
    assert detail["evidence"]["run_id"] == "legacy-run"
    assert detail["in_current_snapshot"] is False
    assert detail["history"] == []


def test_optional_market_fields_reject_invalid_values():
    row = memecoins.normalize_memecoins([coin(high_24h=float("inf"), low_24h=-1, max_supply=True)])[
        0
    ]
    assert row["high_24h"] is row["low_24h"] is row["max_supply"] is None
    assert row["fully_diluted_valuation"] is None


def test_sub_dollar_price_rounds_to_a_complete_label():
    assert memecoins._price_label(0.99999) == "$1"
    assert memecoins._price_label(0.00001234) == "$0.00001234"


def test_pulse_uses_fresh_quotes_with_known_change_and_volume(market_db):
    seed(
        [
            coin("fresh"),
            coin("zero", total_volume=0, price_change_percentage_24h=0),
            coin("old", last_updated=(AT - timedelta(minutes=16)).isoformat()),
            coin("future", last_updated=(AT + timedelta(minutes=2)).isoformat()),
            coin("unknown-time", last_updated=None),
            coin("unknown-volume", total_volume=None),
            coin("unknown-change", price_change_percentage_24h=None),
        ]
    )

    pulse = memecoins.memecoin_market(view="pulse", at=AT)
    radar = memecoins.memecoin_market(view="radar", at=AT)

    assert [row["id"] for row in pulse["rows"]] == ["fresh"]
    assert pulse["view"] == "pulse"
    assert pulse["visible_count"] == 1
    assert pulse["total"] == radar["total"] == 7
    assert pulse["status"] == "ok"
    assert radar["view"] == "radar"
    assert radar["visible_count"] == len(radar["rows"]) == 7
    zero = next(row for row in radar["rows"] if row["id"] == "zero")
    assert zero["trade_sampling_status"] == "insufficient_trades"
    assert zero["change_24h"] is None
    assert memecoins.memecoin_market(at=AT) == radar
    assert memecoins.memecoin_market(view="unknown", at=AT) == radar


def test_pulse_search_and_sort_run_before_the_twenty_quote_limit(market_db):
    seed(
        [
            coin(f"coin-{index:02}", total_volume=index + 1, price_change_percentage_24h=index + 1)
            for index in range(30)
        ]
    )

    pulse = memecoins.memecoin_market(view="pulse", at=AT)
    losers = memecoins.memecoin_market(view="pulse", sort="losers", at=AT)
    found = memecoins.memecoin_market(view="pulse", query=" COIN-00 ", at=AT)
    radar = memecoins.memecoin_market(at=AT)

    assert pulse["visible_count"] == len(pulse["rows"]) == 20
    assert [row["id"] for row in pulse["rows"]] == [
        f"coin-{index:02}" for index in reversed(range(10, 30))
    ]
    assert [row["id"] for row in losers["rows"]] == [f"coin-{index:02}" for index in range(20)]
    assert found["query"] == "COIN-00"
    assert found["visible_count"] == 1 and found["rows"][0]["id"] == "coin-00"
    assert pulse["total"] == losers["total"] == found["total"] == radar["total"] == 30
    assert radar["visible_count"] == 30
    assert memecoins.memecoin_market(view="pulse", query="absent", at=AT)["visible_count"] == 0


def test_empty_pulse_keeps_source_status(market_db, monkeypatch):
    pending = memecoins.memecoin_market(view="pulse", at=AT)
    assert pending["status"] == "pending" and pending["visible_count"] == 0
    seed([])
    unavailable = memecoins.memecoin_market(view="pulse", at=AT)
    assert unavailable["status"] == "unavailable" and unavailable["rows"] == []
    collected = AT + timedelta(minutes=5)
    seed([coin(last_updated=collected.isoformat())], at=collected)
    stale = memecoins.memecoin_market(view="pulse", at=collected + timedelta(minutes=16))
    assert stale["status"] == "stale"
    assert stale["rows"] == [] and stale["visible_count"] == 0 and stale["total"] == 1
    monkeypatch.setenv("MEMECOINS_ENABLED", "false")
    disabled = memecoins.memecoin_market(view="pulse", at=collected)
    assert disabled["status"] == "disabled" and disabled["visible_count"] == 0


def test_board_sparklines_cover_one_day_and_stay_sparkline_sized(market_db, monkeypatch):
    for index in range(60):
        collected = AT + timedelta(minutes=index * 5)
        seed([coin(current_price=1 + index, last_updated=collected.isoformat())], at=collected)
    old = AT - timedelta(days=2)
    seed([coin("pepe", current_price=2, last_updated=old.isoformat())], at=old)

    charts = memecoin_store.memecoin_sparklines(["dogecoin", "pepe", "absent"], at=collected)

    points = charts["dogecoin"]
    assert len(points) == memecoin_store.SPARKLINE_POINTS
    assert points[0]["price"] == 1 and points[-1]["price"] == 60
    assert charts["pepe"] == [] and charts["absent"] == []

    from runner_web import main

    monkeypatch.setattr(main, "now", lambda: collected)
    main.MEMECOIN_CHART_CACHE.clear()
    response = TestClient(main.app).get("/api/memecoins/charts?ids=dogecoin,BAD%20ID,pepe")
    assert response.status_code == 200
    assert set(response.json()["charts"]) == {"dogecoin", "pepe"}


def _impostor_board(real, fake, *, fake_claim, include_real=True, fake_volume=1_000):
    rows = memecoins.normalize_memecoins(
        [coin("real", total_volume=1), coin("fake", total_volume=fake_volume)]
    )
    rows[0].update(token_address=real, claimed_symbol="BONK")
    rows[1].update(token_address=fake, claimed_symbol="BONK", claimed_name=fake_claim)
    if not include_real:
        rows = rows[1:]
    with patch.object(memecoins, "_collect_helius", side_effect=lambda **_: (rows, {})):
        memecoins.refresh_memecoins(download=lambda *_: b"", at=AT)
    return rows


REAL = "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"
FAKE = "FAKEaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa7pump"


def test_searching_the_shown_short_address_never_finds_an_impostor(market_db):
    from runner_web.market_screens import listing
    from runner_web.memecoin_chain_parser import short_address

    short = short_address(REAL)
    rows = _impostor_board(REAL, FAKE, fake_claim=short)
    found = memecoins.memecoin_market(query=short, at=AT)["rows"]
    assert [row["id"] for row in found] == ["real"]
    assert [row["id"] for row in listing("memecoins", rows, query=short)["rows"]] == ["real"]
    # The impostor's address-shaped name is never shown either.
    fake_row = listing("memecoins", rows)["rows"][1]
    assert short not in fake_row["subtitle"]


def test_a_full_address_never_resolves_to_a_coin_that_copied_it(market_db):
    from runner_web import dash

    _impostor_board(REAL, FAKE, fake_claim=REAL, include_real=False)
    assert memecoins.memecoin_market(query=REAL, at=AT)["rows"] == []
    answer = dash.coin_detail(REAL)
    assert answer["known"] is False
    assert "same_name_candidates" not in answer


def test_a_partial_address_matches_only_at_the_ends_and_in_case(market_db):
    # A mint with the fragment in the middle, in another case, and more volume.
    mixed = "Hk" + "dEZxaz" + "a" * 32 + "pump"
    _impostor_board(REAL, mixed, fake_claim="x")
    found = memecoins.memecoin_market(query="DezXAZ", at=AT)["rows"]
    assert [row["id"] for row in found] == ["real"]
    assert memecoins.memecoin_market(query=REAL.lower(), at=AT)["rows"][0]["id"] == "real"


def test_creator_names_are_folded_and_stripped_of_hiding_characters():
    from runner_web.memecoin_chain_parser import clean_claim, display_claim

    assert clean_claim("ＢＯＮＫ", 64) == "BONK"
    assert clean_claim("𝐁𝐎𝐍𝐊", 64) == "BONK"
    assert clean_claim("Boㅤnk⠀", 64) == "Bonk"
    zalgo = "B" + "́" * 60 + "onk"
    assert clean_claim(zalgo, 64) == "B́onk"
    assert display_claim({"claimed_name": REAL}) is None
    assert display_claim({"claimed_name": "DezXAZ…pPB263"}) is None
    assert display_claim({"claimed_name": "Wait... what"}) == "Wait... what"


@pytest.mark.parametrize(
    ("liquidity", "change", "text", "closed"),
    [
        (2514.16, -99.994, "Collapsed: down 99.99% in 24h, $2.51K left in the pool.", True),
        (
            2514.16,
            3.0,
            "Thin pool: $2.51K left in the pool. One trade can move the price a long way.",
            True,
        ),
        (250_000, -95.0, "Collapsed: down 95.00% in 24h.", False),
    ],
)
def test_pool_state_names_a_drained_or_thin_pool(liquidity, change, text, closed):
    state = memecoins.pool_state({"liquidity_usd": liquidity, "change_24h": change})

    assert state == {"text": text, "calls_closed": closed}


def test_pool_state_is_quiet_for_a_healthy_or_unmeasured_pool():
    assert memecoins.pool_state({"liquidity_usd": 250_000, "change_24h": -40.0}) is None
    assert memecoins.pool_state({"change_24h": 3.0}) is None


def test_a_small_bonding_curve_is_early_not_drained():
    state = memecoins.pool_state(
        {"liquidity_usd": 3_000.0, "change_24h": 12.0, "venue": "bonding_curve"}
    )

    assert state["text"].startswith("Early bonding curve: $3.00K in the curve.")
    assert state["calls_closed"] is True


P_DOOM = "ARPwPPWbaj3FYBf6k1Lt2jqRkv9JJUg3Hxav5aHKTEem"


def test_a_searched_address_we_do_not_track_is_queued(market_db, monkeypatch):
    from runner_web import main, memecoin_lookup

    current = datetime.now(UTC)
    seed([coin(last_updated=current.isoformat())], at=current)
    monkeypatch.setattr(main, "enforce_rate", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(main, "current_user", lambda *_: None)
    monkeypatch.setattr(memecoin_lookup, "rpc_request", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(memecoin_lookup, "_download", lambda *_args: b"{}")
    client = TestClient(main.app)

    page = client.get("/memecoins", params={"q": P_DOOM})
    api = client.get("/api/memecoins", params={"q": "no such name"})

    assert page.status_code == 200
    assert "Token Sigil" in page.text and P_DOOM in page.text
    assert "Pending" in page.text
    # A name that matches nothing is not an address, so nothing is queued.
    assert api.json()["requested"] is False
    with connection() as database:
        saved = database.execute(
            "SELECT value FROM worker_state WHERE key='memecoin_searched'"
        ).fetchone()
    assert list(json.loads(saved["value"])) == [P_DOOM]


def test_a_new_search_rechecks_an_address_after_its_queue_window_expires(market_db):
    assert memecoins.request_memecoin(P_DOOM, at=AT)
    later = AT + timedelta(days=8)
    assert memecoins.request_memecoin(P_DOOM, at=later)
    with connection() as database:
        queue = json.loads(
            database.execute(
                "SELECT value FROM worker_state WHERE key='memecoin_searched'"
            ).fetchone()[0]
        )
    assert queue[P_DOOM] == later.isoformat()


def test_the_search_queue_keeps_the_newest_addresses(market_db):
    start = datetime(2026, 9, 26, 12, tzinfo=UTC)
    addresses = [
        "A" + "abcdefghijkmnopqrstuvwxyz"[number] + "1" * 42
        for number in range(memecoins.SEARCHED_SLOTS + 2)
    ]
    for minute, address in enumerate(addresses):
        assert memecoins.request_memecoin(address, at=start + timedelta(minutes=minute))
    assert not memecoins.request_memecoin("not an address")

    with connection() as database:
        saved = json.loads(
            database.execute(
                "SELECT value FROM worker_state WHERE key='memecoin_searched'"
            ).fetchone()["value"]
        )
    assert set(saved) == set(addresses[2:])


def test_an_address_with_no_pool_is_dropped_after_three_misses_and_not_queued_again(market_db):
    start = datetime(2026, 9, 28, 12, tzinfo=UTC)
    junk = "J" + "1" * 43
    real = "R" + "2" * 43
    assert memecoins.request_memecoin(junk, at=start)
    assert memecoins.request_memecoin(real, at=start)
    # Asking again does not renew its place.
    assert memecoins.request_memecoin(junk, at=start + timedelta(minutes=1))

    def queue():
        with connection() as database:
            return memecoins._search_queue(database)

    assert queue()[junk] == start.isoformat()
    for cycle in range(memecoins.SEARCH_MISSES):
        assert junk in queue()
        memecoins._record_search_results(
            {junk}, {real}, at=start + timedelta(minutes=5 * (cycle + 1))
        )
    assert junk not in queue()
    # The address that trades is forgotten from the record, not counted.
    with connection() as database:
        checked = memecoins._state_dict(database, "memecoin_checked")
    assert real not in checked and checked[junk]["misses"] == memecoins.SEARCH_MISSES

    later = start + timedelta(hours=1)
    assert not memecoins.request_memecoin(junk, at=later)
    assert junk not in queue()
    after = start + timedelta(hours=memecoins.SEARCH_DEAD_HOURS + 1)
    assert memecoins.request_memecoin(junk, at=after)
    assert junk in queue()


def test_a_burst_of_new_addresses_from_one_source_cannot_flood_the_queue(market_db):
    start = datetime(2026, 9, 29, 12, tzinfo=UTC)

    def address(number: int) -> str:
        return "B" + "abcdefghijkmnopqrstuvwxyz"[number % 25] + "1" * 42

    dash_limit = memecoins.SEARCH_BURST_LIMITS["dash"]
    for number in range(dash_limit):
        assert memecoins.request_memecoin(address(number), at=start, source="dash")
    assert not memecoins.request_memecoin(address(20), at=start, source="dash")
    # An address already queued is still accepted, and the web board has its own allowance.
    assert memecoins.request_memecoin(address(0), at=start, source="dash")
    assert memecoins.request_memecoin(address(21), at=start, source="web")
    with connection() as database:
        queue = memecoins._search_queue(database)
    assert address(20) not in queue and address(21) in queue
    # Five minutes later Dash may add again.
    later = start + timedelta(seconds=memecoins.SEARCH_BURST_SECONDS + 1)
    assert memecoins.request_memecoin(address(20), at=later, source="dash")
