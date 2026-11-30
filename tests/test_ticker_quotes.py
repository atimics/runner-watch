from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest
from pytest import MonkeyPatch

from runner_watch.market_data import EASTERN, YahooQuoteAdapter, _last_print, session_label
from runner_watch.provider_contracts import (
    DataKind,
    FetchBatch,
    ProviderProvenance,
    ProviderRequest,
    Quote,
)
from runner_watch.provider_registry import ProviderRegistry
from runner_web import db, quotes
from runner_web.db import connection, init_db

TICKER = "PEN"
NOW = datetime(2026, 9, 2, 12, 30, tzinfo=UTC)


@pytest.fixture(autouse=True)
def quote_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_PATH", tmp_path / "quotes.db")
    init_db()
    quotes._BUDGET_CALLS.clear()
    quotes._INFLIGHT.clear()
    yield
    quotes._BUDGET_CALLS.clear()
    quotes._INFLIGHT.clear()


class FakeQuoteAdapter:
    name = "yahoo"
    capabilities = frozenset({DataKind.QUOTES})

    def __init__(self, quote: Quote | None, error: Exception | None = None) -> None:
        self.quote = quote
        self.error = error
        self.calls = 0

    def fetch(self, request: ProviderRequest, progress=None) -> FetchBatch:
        self.calls += 1
        if self.error:
            raise self.error
        collected_at = datetime.now(UTC)
        return FetchBatch(
            request=request,
            status="success" if self.quote else "error",
            provenance=ProviderProvenance(
                provider=self.name,
                feed="ticker_quote",
                locator="fake://quote",
                as_of=self.quote.observed_at if self.quote else collected_at,
                collected_at=collected_at,
            ),
            quotes=(self.quote,) if self.quote else (),
            error=None if self.quote else "no quote",
        )


def test_repeated_base_drift_withholds_the_move_until_a_dated_close_agrees():
    with connection() as database:
        for minute, base in enumerate((1.1, 0.8, 0.8)):
            stamp = (NOW + timedelta(minutes=minute)).isoformat()
            quotes._save_quote(
                database,
                TICKER,
                {
                    "price": 1.2,
                    "previous_close": base,
                    "previous_close_basis": "regular_session",
                    "observed_at": stamp,
                    "requested_at": stamp,
                    "status": "ok",
                    "source": "yahoo",
                },
            )
            saved = quotes._stored_quote(database, TICKER)
            assert saved is not None
            fields = quotes.dash_quote_fields(
                saved, at=NOW + timedelta(minutes=minute), lane="quote"
            )
            assert fields["change_pct"] == (9.09 if minute == 0 else None)
            assert fields["change_basis_status"] == ("settled" if minute == 0 else "unsettled")
            assert fields["change_basis_as_of"] == "2026-09-01T20:00:00+00:00"


def _quote(**overrides) -> Quote:
    return Quote(
        **{"symbol": TICKER, **overrides},
        observed_at=NOW - timedelta(minutes=1),
        last=1.5,
        previous_close=1.2,
        day_high=1.6,
        day_low=1.1,
        volume=42_000,
        session="REGULAR",
    )


def _install(monkeypatch: MonkeyPatch, adapter: FakeQuoteAdapter) -> FakeQuoteAdapter:
    def registry() -> ProviderRegistry:
        built = ProviderRegistry()
        built.register(adapter)
        built.route(DataKind.QUOTES, "yahoo")
        return built

    monkeypatch.setattr(quotes, "_quote_registry", registry)
    return adapter


def test_a_fetched_quote_is_stored_with_the_change_against_the_previous_close(monkeypatch):
    adapter = _install(monkeypatch, FakeQuoteAdapter(_quote()))

    quote = quotes.ticker_quote(TICKER, at=NOW)

    assert adapter.calls == 1
    assert quote["price"] == 1.5
    assert quote["previous_close"] == 1.2
    assert quote["previous_close_basis"] == "regular_session"
    assert quote["previous_close_as_of"] == "2026-09-01T20:00:00+00:00"
    assert quote["change_pct"] == 25.0
    assert quote["session"] == "REGULAR"
    assert quote["fresh"] is True
    assert quote["age_seconds"] == 60
    assert quote["source"] == "yahoo"
    with connection() as database:
        stored = database.execute("SELECT COUNT(*) FROM ticker_quotes").fetchone()[0]
        snapshots = database.execute("SELECT COUNT(*) FROM scan_snapshots").fetchone()[0]
    assert stored == 1
    assert snapshots == 0


def test_a_second_read_inside_the_ttl_does_not_refetch(monkeypatch):
    adapter = _install(monkeypatch, FakeQuoteAdapter(_quote()))

    quotes.ticker_quote(TICKER, at=NOW)
    again = quotes.ticker_quote(TICKER, at=NOW + timedelta(seconds=quotes.QUOTE_TTL_SECONDS - 1))
    after = quotes.ticker_quote(TICKER, at=NOW + timedelta(seconds=quotes.QUOTE_TTL_SECONDS + 1))

    assert adapter.calls == 2
    assert again["price"] == 1.5
    assert after["price"] == 1.5


def test_the_budget_serves_the_stored_quote_instead_of_fetching(monkeypatch):
    adapter = _install(monkeypatch, FakeQuoteAdapter(_quote()))
    quotes.ticker_quote(TICKER, at=NOW)
    monkeypatch.setattr(quotes, "QUOTE_CALLS_PER_MINUTE", 1)

    later = quotes.ticker_quote(TICKER, at=NOW + timedelta(seconds=35))

    assert adapter.calls == 1
    assert later["price"] == 1.5


def test_a_failed_refresh_keeps_the_last_good_quote(monkeypatch):
    good = _install(monkeypatch, FakeQuoteAdapter(_quote()))
    quotes.ticker_quote(TICKER, at=NOW)
    assert good.calls == 1
    _install(monkeypatch, FakeQuoteAdapter(None, error=TimeoutError("slow")))

    later = quotes.ticker_quote(TICKER, at=NOW + timedelta(minutes=40))

    assert later["price"] == 1.5
    assert later["status"] == "ok"
    assert later["fresh"] is False
    with connection() as database:
        error = database.execute(
            "SELECT last_error FROM ticker_quotes WHERE ticker=?", (TICKER,)
        ).fetchone()[0]
    assert error == "ProvidersExhaustedError"


def test_a_provider_with_no_quote_is_recorded_without_a_price(monkeypatch):
    _install(monkeypatch, FakeQuoteAdapter(None))

    quote = quotes.ticker_quote(TICKER, at=NOW)

    assert quote["status"] == "error"
    assert quote["price"] is None
    assert quote["fresh"] is False


def test_a_response_for_another_symbol_is_treated_as_empty(monkeypatch):
    _install(monkeypatch, FakeQuoteAdapter(_quote(symbol="OTHER")))

    quote = quotes.ticker_quote(TICKER, at=NOW)

    assert quote["status"] == "empty"
    assert quote["price"] is None


def test_refresh_can_be_skipped_for_a_cheap_read(monkeypatch):
    adapter = _install(monkeypatch, FakeQuoteAdapter(_quote()))

    assert quotes.ticker_quote(TICKER, at=NOW, refresh=False) is None
    assert adapter.calls == 0


def test_the_adapter_reads_the_last_print_from_a_minute_frame():
    index = pd.to_datetime(
        ["2026-09-02 08:31:00", "2026-09-02 08:32:00", "2026-09-02 08:33:00"]
    ).tz_localize(EASTERN)
    frame = pd.DataFrame(
        {
            "Open": [1.0, 1.1, 1.2],
            "High": [1.05, 1.2, 1.35],
            "Low": [0.95, 1.05, 1.15],
            "Close": [1.02, 1.15, None],
            "Volume": [1_000, 2_000, 0],
        },
        index=index,
    )

    observed_at, values = _last_print(frame)

    assert observed_at == datetime(2026, 9, 2, 8, 32, tzinfo=EASTERN).astimezone(UTC)
    assert values["last"] == 1.15
    assert values["day_high"] == 1.2
    assert values["day_low"] == 0.95
    assert values["volume"] == 3_000
    assert _last_print(pd.DataFrame()) is None


def test_the_adapter_only_serves_quote_requests():
    adapter = YahooQuoteAdapter()

    with pytest.raises(ValueError):
        adapter.fetch(ProviderRequest(kind=DataKind.BARS, symbols=("PEN",), interval="5m"))


@pytest.mark.parametrize(
    ("moment", "expected"),
    [
        (datetime(2026, 9, 2, 5, 0, tzinfo=EASTERN), "PRE-MARKET"),
        (datetime(2026, 9, 2, 10, 0, tzinfo=EASTERN), "REGULAR"),
        (datetime(2026, 9, 2, 17, 0, tzinfo=EASTERN), "AFTER-HOURS"),
        (datetime(2026, 9, 2, 21, 0, tzinfo=EASTERN), "CLOSED"),
        (datetime(2026, 9, 4, 10, 0, tzinfo=EASTERN), "REGULAR"),
        (datetime(2026, 9, 5, 10, 0, tzinfo=EASTERN), "CLOSED"),
    ],
)
def test_session_labels_cover_the_extended_day(moment, expected):
    assert session_label(moment) == expected


def test_the_quote_route_needs_a_known_ticker(monkeypatch):
    from starlette.testclient import TestClient

    from runner_web import main as web_main

    _install(monkeypatch, FakeQuoteAdapter(_quote()))
    client = TestClient(web_main.app, base_url=web_main.APP_ORIGIN)
    try:
        missing = client.get(f"/api/t/{TICKER}/quote")
        with connection() as database:
            database.execute(
                "INSERT INTO sec_companies(cik,ticker,name,exchange,refreshed_at) "
                "VALUES(1,?,'Penny Labs','NASDAQ',?)",
                (TICKER, NOW.isoformat()),
            )
        found = client.get(f"/api/t/{TICKER}/quote")
    finally:
        client.close()

    assert missing.status_code == 404
    assert found.status_code == 200
    assert found.json()["price"] == 1.5
    assert "max-age" in found.headers["cache-control"]


class FakeTicker:
    def __init__(self, frame, daily=None, error: Exception | None = None) -> None:
        self._frame = frame
        self.daily = daily if daily is not None else pd.DataFrame()
        self._error = error
        self.requests = []
        self.metadata = {}

    def get_history_metadata(self):
        return self.metadata

    def history(self, **kwargs):
        self.requests.append(kwargs)
        if self._error:
            raise self._error
        if kwargs.get("interval") == "1d":
            return self.daily
        return self._frame


def _minute_frame() -> pd.DataFrame:
    index = pd.to_datetime(["2026-09-02 08:31:00", "2026-09-02 08:32:00"]).tz_localize(EASTERN)
    return pd.DataFrame(
        {
            "Open": [1.0, 1.1],
            "High": [1.05, 1.2],
            "Low": [0.95, 1.05],
            "Close": [1.02, 1.15],
            "Volume": [1_000, 2_000],
        },
        index=index,
    )


@pytest.mark.parametrize("timezone", [None, EASTERN])
def test_the_adapter_builds_a_canonical_quote_from_yahoo(monkeypatch, timezone):
    import runner_watch.market_data as market_data

    recorded = []
    monkeypatch.setattr(
        market_data.yf,
        "Ticker",
        lambda _symbol: FakeTicker(
            _minute_frame(),
            pd.DataFrame(
                {"Close": [1.0, 1.15]},
                index=pd.date_range("2026-09-01", periods=2, tz=timezone),
            ),
        ),
    )
    adapter = YahooQuoteAdapter(fetch_recorder=recorded.append)

    batch = adapter.fetch(ProviderRequest(kind=DataKind.QUOTES, symbols=(TICKER,)))

    assert batch.status == "success"
    quote = batch.quotes[0]
    assert quote.symbol == TICKER
    assert quote.last == 1.15
    assert quote.previous_close == 1.0
    assert quote.session == "PRE-MARKET"
    assert quote.observed_at == datetime(2026, 9, 2, 8, 32, tzinfo=EASTERN).astimezone(UTC)
    assert batch.provenance.feed == "ticker_quote"
    assert batch.provenance.delayed is True
    assert [fetch.feed for fetch in recorded] == ["ticker_quote"]


def test_the_adapter_records_a_failure_when_yahoo_breaks(monkeypatch):
    import runner_watch.market_data as market_data

    recorded = []
    monkeypatch.setattr(
        market_data.yf,
        "Ticker",
        lambda _symbol: FakeTicker(None, error=OSError("network")),
    )
    adapter = YahooQuoteAdapter(fetch_recorder=recorded.append)

    batch = adapter.fetch(ProviderRequest(kind=DataKind.QUOTES, symbols=(TICKER,)))

    assert batch.status == "error"
    assert batch.quotes == ()
    assert batch.provenance.quality["failed_symbols"] == [TICKER]
    assert any("network" in warning for warning in batch.provenance.warnings)
    assert [fetch.status for fetch in recorded] == ["error"]


def test_a_missing_previous_close_still_yields_a_quote(monkeypatch):
    import runner_watch.market_data as market_data

    monkeypatch.setattr(
        market_data.yf,
        "Ticker",
        lambda _symbol: FakeTicker(_minute_frame()),
    )
    adapter = YahooQuoteAdapter()

    batch = adapter.fetch(ProviderRequest(kind=DataKind.QUOTES, symbols=(TICKER,)))

    assert batch.quotes[0].previous_close is None
    assert batch.quotes[0].last == 1.15
    assert "Yahoo did not report a previous regular close" in batch.provenance.warnings


@pytest.mark.parametrize(
    ("symbol", "price", "regular_close", "extended_close", "expected"),
    [
        ("KDK", 1.28, 0.9511, 1.0501, 34.58),
        ("OCGN", 0.9312, 0.8165, 0.8, 14.05),
    ],
)
@pytest.mark.parametrize("hour", [8, 12, 19])
def test_quote_change_uses_regular_close_for_the_observed_session(
    monkeypatch, symbol, price, regular_close, extended_close, expected, hour
):
    from runner_watch import market_data

    frame = pd.DataFrame(
        {"Close": [price]},
        index=pd.DatetimeIndex(
            [
                datetime(2026, 11, 6, hour, 59, tzinfo=EASTERN),
            ]
        ),
    )
    daily = pd.DataFrame(
        {"Close": [regular_close, 1.28, 1.4]},
        index=pd.date_range(
            "2026-11-05",
            periods=3,
            tz=EASTERN,
        ),
    )
    handle = FakeTicker(frame, daily)
    handle.fast_info = {"previousClose": extended_close}
    monkeypatch.setattr(market_data.yf, "Ticker", lambda _: handle)

    values = quotes._fetch_quote(symbol, datetime(2026, 11, 7, 11, tzinfo=UTC))

    assert values["price"] == price
    assert values["previous_close"] == regular_close
    assert values["change_pct"] == expected
    assert handle.requests[-1]["prepost"] is False
    assert handle.requests[-1]["auto_adjust"] is False


def test_a_failed_regular_close_lookup_keeps_the_observed_price(monkeypatch):
    from runner_watch import market_data

    class MissingDaily(FakeTicker):
        def history(self, **kwargs):
            if kwargs.get("interval") == "1d":
                raise TimeoutError("daily history")
            return super().history(**kwargs)

    monkeypatch.setattr(market_data.yf, "Ticker", lambda _: MissingDaily(_minute_frame()))
    values = quotes._fetch_quote(TICKER, NOW)
    assert values["status"] == "ok"
    assert values["price"] == 1.15
    assert values["change_pct"] is None


@pytest.mark.parametrize(
    ("reference", "rounded", "price", "expected"),
    [
        (0.9511, 0.951, 1.28, 34.58),
        (0.8165, 0.817, 0.9312, 14.05),
    ],
)
@pytest.mark.parametrize("numeric_time", [False, True])
def test_chart_metadata_preserves_the_regular_close_precision(
    monkeypatch, reference, rounded, price, expected, numeric_time
):
    from runner_watch import market_data

    observed = datetime(2026, 11, 6, 19, 59, tzinfo=EASTERN)
    start = datetime(2026, 11, 6, 9, 30, tzinfo=EASTERN)
    handle = FakeTicker(
        pd.DataFrame({"Close": [price]}, index=pd.DatetimeIndex([observed])),
        pd.DataFrame({"Close": [rounded]}, index=pd.date_range("2026-11-05", periods=1)),
    )
    handle.metadata = {
        "range": "1d",
        "dataGranularity": "1m",
        "chartPreviousClose": reference,
        "currentTradingPeriod": {
            "regular": {"start": start.timestamp() if numeric_time else start}
        },
    }
    monkeypatch.setattr(market_data.yf, "Ticker", lambda _: handle)
    result = quotes._fetch_quote("AAA", datetime(2026, 11, 7, 11, tzinfo=UTC))

    assert result["previous_close"] == reference
    assert result["change_pct"] == expected
    assert len(handle.requests) == 1

    with connection() as database:
        quotes._save_quote(database, "AAA", result)
        database.execute(
            "INSERT INTO market_bars(source,ticker,interval,bar_time,close,"
            "first_collected_at,last_collected_at) VALUES('yahoo','AAA','1d',?,?,?,?)",
            ("2026-11-05T05:00:00+00:00", rounded, NOW.isoformat(), NOW.isoformat()),
        )
    monkeypatch.setattr(
        market_data.YahooMarketData,
        "minutes",
        lambda self, symbols: market_data.DownloadResult(
            frames={"AAA": handle._frame}, failed=[], warnings=[]
        ),
    )
    refreshed = quotes.refresh_hot_quotes(["AAA"], at=datetime(2026, 11, 7, 11, 1, tzinfo=UTC))
    assert refreshed["stored"] == 1
    saved = quotes.fresh_quotes(["AAA"])["AAA"]
    assert saved["previous_close"] == reference
    assert saved["change_pct"] == expected


@pytest.mark.parametrize("wrong_date", [False, True])
def test_chart_reference_requires_a_matching_session_and_one_day_range(monkeypatch, wrong_date):
    from runner_watch import market_data

    handle = FakeTicker(
        _minute_frame(),
        pd.DataFrame(
            {"Close": [1.0]},
            index=pd.date_range("2026-09-01", periods=1),
        ),
    )
    handle.metadata = {
        "range": "1d" if wrong_date else "5d",
        "dataGranularity": "1m",
        "chartPreviousClose": 2.0,
        "currentTradingPeriod": {
            "regular": {
                "start": datetime(
                    2026,
                    9,
                    3 if wrong_date else 2,
                    9,
                    30,
                    tzinfo=EASTERN,
                )
            }
        },
    }
    monkeypatch.setattr(market_data.yf, "Ticker", lambda _: handle)
    assert quotes._fetch_quote("AAA", NOW)["previous_close"] == 1.0


def test_the_shared_resolver_prefers_the_freshest_lane(monkeypatch):
    from runner_web.quotes import market_mark, price_marks

    _install(monkeypatch, FakeQuoteAdapter(None))
    scan_at = NOW - timedelta(minutes=40)
    quote_at = NOW - timedelta(minutes=2)
    with connection() as database:
        database.execute(
            """
            INSERT INTO scan_runs(
                id,mode,label,feature_schema_version,requested_symbols,liquid_symbols,
                scanned_symbols,candidate_rows,failed_symbols_json,warnings_json,
                started_at,finished_at,captured_at
            ) VALUES('run','penny','Penny','test',1,1,1,1,'[]','[]',?,?,?)
            """,
            (scan_at.isoformat(), scan_at.isoformat(), scan_at.isoformat()),
        )
        database.execute(
            """
            INSERT INTO scan_snapshots(
                id,ticker,score,stage,session,price,change_pct,momentum_5m_pct,
                momentum_15m_pct,relative_volume,recent_relative_volume,breakout_pct,
                dollar_volume,quote_time,signals_json,risks_json,captured_at,
                scan_run_id,baseline_rank,trade_state
            ) VALUES('snap',?,70.0,'BUILDING','pre',1.0,5.0,1.0,2.0,3.0,3.0,0.5,
                     500000,?,'[]','[]',?,'run',1,'WATCH')
            """,
            (TICKER, scan_at.isoformat(), scan_at.isoformat()),
        )

    with connection() as database:
        only_scan = price_marks(database, TICKER)
    assert [mark[2] for mark in only_scan] == ["scan"]
    assert market_mark(TICKER, at=NOW, refresh=False)["change_pct"] == 5.0

    with connection() as database:
        database.execute(
            """
            INSERT INTO ticker_quotes(
                ticker,price,observed_at,session,source,status,requested_at,collected_at,
                previous_close,change_pct
            ) VALUES(?,1.9,?,'PRE-MARKET','yahoo','ok',?,?,1.0,90.0)
            """,
            (TICKER, quote_at.isoformat(), NOW.isoformat(), NOW.isoformat()),
        )
        both = price_marks(database, TICKER)
    assert [mark[2] for mark in both] == ["quote", "scan"]

    mark = market_mark(TICKER, at=NOW, refresh=False)
    assert mark["price"] == 1.9
    assert mark["source"] == "quote"
    assert mark["age_seconds"] == 120
    assert mark["change_pct"] == 90.0
    assert mark["previous_close"] == 1.0


def test_the_shared_resolver_ignores_a_price_from_the_future(monkeypatch):
    from runner_web.quotes import market_mark

    _install(monkeypatch, FakeQuoteAdapter(None))
    with connection() as database:
        database.execute(
            """
            INSERT INTO ticker_quotes(
                ticker,price,observed_at,session,source,status,requested_at,collected_at
            ) VALUES(?,9.9,?,'REGULAR','yahoo','ok',?,?)
            """,
            (
                TICKER,
                (NOW + timedelta(hours=1)).isoformat(),
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )

    assert market_mark(TICKER, at=NOW, refresh=False) is None


def test_an_unknown_ticker_has_no_mark(monkeypatch):
    from runner_web.quotes import market_mark

    _install(monkeypatch, FakeQuoteAdapter(None))

    assert market_mark("NOTHING", at=NOW, refresh=False) is None
    assert market_mark("", at=NOW, refresh=False) is None
