from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from runner_web import dash, db
from runner_web.db import connection, init_db
from runner_web.flash_wallet import spend_flash
from runner_web.sectors import (
    companies_missing_sectors,
    refresh_company_sectors,
    sector_board,
    sector_for,
)

NOW = datetime(2026, 9, 11, 15, 0, tzinfo=UTC)


def _fresh() -> str:
    """A price observation the Call gate will accept, which it checks in real time."""
    return datetime.now(UTC).isoformat()


@pytest.fixture(autouse=True)
def dash_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_PATH", tmp_path / "dash.db")
    monkeypatch.setattr("runner_web.quotes._claim_budget", lambda _: False)
    init_db()


def test_dash_gets_one_account_however_often_it_is_ensured():
    first = dash.ensure_dash_account()
    second = dash.ensure_dash_account()

    assert first["handle"] == second["handle"] == dash.DASH_HANDLE
    with connection() as database:
        users = database.execute(
            "SELECT COUNT(*) FROM users WHERE id=?", (dash.DASH_USER_ID,)
        ).fetchone()[0]
        callers = database.execute(
            "SELECT COUNT(*) FROM caller_identities WHERE user_id=?", (dash.DASH_USER_ID,)
        ).fetchone()[0]
        avatars = database.execute(
            "SELECT COUNT(*) FROM comment_avatars WHERE user_id=?", (dash.DASH_USER_ID,)
        ).fetchone()[0]
    assert (users, callers, avatars) == (1, 1, 1)


def test_dash_has_a_fixed_face_rather_than_a_rolled_one():
    first = dash.dash_avatar()
    again = dash.dash_avatar()

    assert first == again
    assert first["name"] == dash.DASH_AVATAR_NAME
    assert first["ability"] == "Pattern Mapper"


def test_dash_is_funded_once_a_day_like_a_person():
    wallet = dash.dash_wallet(at=NOW)
    assert wallet["balance"] == 100
    assert wallet["daily_claim"] == 100

    assert dash.dash_wallet(at=NOW + timedelta(hours=2))["balance"] == 100

    with connection() as database:
        spend_flash(database, dash.DASH_USER_ID, 100, kind="report", reference_id="r1")
    assert dash.dash_wallet(at=NOW + timedelta(hours=3))["balance"] == 0

    tomorrow = dash.dash_wallet(at=NOW + timedelta(days=1))
    assert tomorrow["balance"] == 100


def test_an_empty_wallet_stops_dash_spending():
    from runner_web.flash_wallet import InsufficientFlashError

    dash.dash_wallet(at=NOW)
    with connection() as database:
        spend_flash(database, dash.DASH_USER_ID, 100, kind="report", reference_id="r1")
        with pytest.raises(InsufficientFlashError):
            spend_flash(database, dash.DASH_USER_ID, 10, kind="comment", reference_id="c1")


@pytest.mark.parametrize(
    ("sic", "expected"),
    [
        (2834, "Biotech and pharma"),
        ("8731", "Biotech and pharma"),
        (7372, "Software"),
        (6770, "Blank checks and shells"),
        (1311, "Oil and gas"),
        (4813, "Transport and utilities"),
        (5812, "Retail"),
        (0, None),
        ("", None),
        (None, None),
        ("not a code", None),
    ],
)
def test_sic_codes_group_into_names_people_use(sic, expected):
    assert sector_for(sic) == expected


def _company(cik: int, ticker: str, sic: str | None = None, refreshed: str | None = None) -> None:
    with connection() as database:
        database.execute(
            """
            INSERT INTO sec_companies(cik,ticker,name,exchange,refreshed_at,sic,sector_refreshed_at)
            VALUES(?,?,?,'NASDAQ',?,?,?)
            """,
            (cik, ticker, f"{ticker} Inc", NOW.isoformat(), sic, refreshed),
        )


class FakeEdgar:
    def __init__(self, payloads: dict[int, dict]) -> None:
        self.payloads = payloads
        self.asked: list[str] = []

    def get_json(self, url: str) -> dict:
        self.asked.append(url)
        cik = int(url.rsplit("CIK", 1)[1].split(".")[0])
        if cik not in self.payloads:
            raise RuntimeError("not found")
        return self.payloads[cik]


def test_the_backfill_fills_in_missing_sectors():
    _company(320193, "AAA")
    _company(789019, "BBB")
    client = FakeEdgar(
        {
            320193: {"sic": "2834", "sicDescription": "Pharmaceutical Preparations"},
            789019: {"sic": "7372", "sicDescription": "Prepackaged Software"},
        }
    )

    result = refresh_company_sectors(client, at=NOW)

    assert result == {"checked": 2, "stored": 2, "missing": 0, "failed": 0}
    with connection() as database:
        rows = {
            row["ticker"]: row["sic_description"]
            for row in database.execute("SELECT ticker,sic_description FROM sec_companies")
        }
    assert rows == {"AAA": "Pharmaceutical Preparations", "BBB": "Prepackaged Software"}


def test_a_filer_without_a_sic_is_marked_checked_not_retried_forever():
    _company(1, "CCC")
    client = FakeEdgar({1: {"sicDescription": ""}})

    result = refresh_company_sectors(client, at=NOW)

    assert result["missing"] == 1
    with connection() as database:
        pending = companies_missing_sectors(database, NOW, 10)
    assert pending == []


def test_a_failed_lookup_is_left_for_next_time():
    _company(2, "DDD")
    client = FakeEdgar({})

    result = refresh_company_sectors(client, at=NOW)

    assert result == {"checked": 1, "stored": 0, "missing": 0, "failed": 1}
    # A failure is re-due tomorrow so one bad filer cannot starve the queue.
    with connection() as database:
        assert companies_missing_sectors(database, NOW, 10) == []
        tomorrow = NOW + timedelta(days=1, minutes=1)
        assert [row["ticker"] for row in companies_missing_sectors(database, tomorrow, 10)] == [
            "DDD"
        ]


def test_a_fresh_sector_is_not_looked_up_again_but_a_stale_one_is():
    _company(3, "EEE", sic="2834", refreshed=NOW.isoformat())
    with connection() as database:
        assert companies_missing_sectors(database, NOW, 10) == []
        much_later = NOW + timedelta(days=400)
        assert [row["ticker"] for row in companies_missing_sectors(database, much_later, 10)] == [
            "EEE"
        ]


def test_the_board_groups_by_sector_and_keeps_unknowns_visible():
    _company(10, "BIO", sic="2834", refreshed=NOW.isoformat())
    _company(11, "GENE", sic="8731", refreshed=NOW.isoformat())
    _company(12, "SOFT", sic="7372", refreshed=NOW.isoformat())
    rows = [
        {"ticker": "BIO", "change_pct": 30.0},
        {"ticker": "GENE", "change_pct": 10.0},
        {"ticker": "SOFT", "change_pct": -4.0},
        {"ticker": "WHO", "change_pct": 2.0},
    ]

    with connection() as database:
        board = sector_board(database, rows)

    by_name = {group["sector"]: group for group in board}
    assert by_name["Biotech and pharma"]["count"] == 2
    assert by_name["Biotech and pharma"]["average_change_pct"] == 20.0
    assert by_name["Software"]["average_change_pct"] == -4.0
    assert by_name["Unclassified"]["tickers"] == ["WHO"]
    assert board[0]["sector"] == "Biotech and pharma"


def test_an_empty_board_groups_into_nothing():
    with connection() as database:
        assert sector_board(database, []) == []


def test_the_chat_tools_offer_the_world_and_its_expansion():
    from runner_web.telegram_chat import TOOL_SCHEMA

    names = {tool["name"] for tool in TOOL_SCHEMA}
    assert {"expand", "reply", "react", "hold"} <= names
    # The getter menu is gone: the world carries the summaries and `expand`
    # is the one read verb.
    assert {"market_now", "sector_now", "look_up_ticker"} & names == set()


def _tradeable(ticker: str, price: float = 1.50) -> None:
    """A ticker the scanner has seen recently enough to Call."""
    with connection() as database:
        database.execute(
            """
            INSERT INTO sec_companies(cik,ticker,name,exchange,refreshed_at)
            VALUES(?,?,?,'NASDAQ',?)
            """,
            (abs(hash(ticker)) % 10**6, ticker, f"{ticker} Inc", NOW.isoformat()),
        )
        database.execute(
            """
            INSERT INTO ticker_quotes(
                ticker,price,observed_at,session,previous_close,change_pct,
                source,status,requested_at,collected_at
            ) VALUES(?,?,?,'REGULAR',1.0,?,'yahoo','ok',?,?)
            """,
            (ticker, price, _fresh(), 50.0, _fresh(), _fresh()),
        )


def _move_price(ticker: str, price: float) -> None:
    """Move the price in the lane the shared resolver actually reads."""
    with connection() as database:
        database.execute(
            "UPDATE ticker_quotes SET price=?,observed_at=?,collected_at=? WHERE ticker=?",
            (price, _fresh(), _fresh(), ticker),
        )


@pytest.fixture
def callable_market(monkeypatch):
    """Make _current_call_mark succeed without touching the network."""
    from runner_web import main as web_main
    from runner_web import quotes

    monkeypatch.setattr(quotes, "ticker_quote", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        web_main,
        "ticker_detail_data",
        lambda ticker: {
            "can_publish": True,
            "current": {"price": 1.50, "quote_time": _fresh()},
        },
    )


def test_dash_opens_a_call_at_the_shared_mark(callable_market):
    _tradeable("RUN")
    dash.dash_wallet(at=NOW)

    opened = dash.dash_make_call("$run", at=NOW)

    assert opened["ok"] is True
    assert opened["ticker"] == "RUN"
    assert opened["entry_price"] == 1.5
    with connection() as database:
        row = database.execute("SELECT user_id,ticker,status FROM community_calls").fetchone()
    assert (row["user_id"], row["ticker"], row["status"]) == (dash.DASH_USER_ID, "RUN", "active")


def test_dash_will_not_open_two_calls_on_one_ticker(callable_market):
    _tradeable("RUN")
    dash.dash_wallet(at=NOW)
    dash.dash_make_call("RUN", at=NOW)

    again = dash.dash_make_call("RUN", at=NOW)

    assert again == {"ok": False, "reason": "already_open", "ticker": "RUN"}


def test_dash_runs_out_of_calls_for_the_day(callable_market, monkeypatch):
    monkeypatch.setattr(dash, "DAILY_CALL_LIMIT", 1)
    _tradeable("RUN")
    _tradeable("TWO")
    dash.dash_wallet(at=NOW)
    assert dash.dash_make_call("RUN", at=NOW)["ok"] is True

    second = dash.dash_make_call("TWO", at=NOW)

    assert second["ok"] is False
    assert second["reason"] == "out_of_calls_today"


def test_dash_closes_his_own_call_and_reports_the_move(callable_market):
    _tradeable("RUN")
    dash.dash_wallet(at=NOW)
    dash.dash_make_call("RUN", at=NOW)

    _move_price("RUN", 3.00)
    closed = dash.dash_close_call("RUN", at=NOW)

    assert closed["ok"] is True
    assert closed["return_pct"] == 100.0


def test_closing_nothing_says_so(callable_market):
    dash.dash_wallet(at=NOW)
    assert dash.dash_close_call("NONE", at=NOW)["reason"] == "nothing_open"


def test_a_call_needs_a_price_the_site_would_show(monkeypatch):
    from runner_web import main as web_main
    from runner_web import quotes

    monkeypatch.setattr(quotes, "ticker_quote", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        web_main,
        "ticker_detail_data",
        lambda ticker: {
            "can_publish": True,
            "current": {"price": 1.0, "quote_time": (NOW - timedelta(days=1)).isoformat()},
        },
    )
    dash.dash_wallet(at=NOW)

    refused = dash.dash_make_call("STALE", at=NOW)

    assert refused["ok"] is False
    assert refused["reason"] == "no_fresh_price"


def test_dash_comments_under_his_own_avatar_and_pays_for_it():
    dash.dash_wallet(at=NOW)

    posted = dash.dash_comment("MSGM", "hiss. volume is real, float is not.", at=NOW)

    assert posted["ok"] is True
    assert posted["spent"] == 10
    with connection() as database:
        row = database.execute("SELECT user_id,ticker,source,body FROM ticker_comments").fetchone()
        balance = database.execute(
            "SELECT balance FROM flash_wallets WHERE user_id=?", (dash.DASH_USER_ID,)
        ).fetchone()[0]
    assert row["user_id"] == dash.DASH_USER_ID
    assert row["source"] == "ai_avatar"
    assert row["ticker"] == "MSGM"
    assert balance == 90


def test_dash_stops_commenting_when_the_daily_run_is_used_up(monkeypatch):
    monkeypatch.setattr(dash, "DAILY_COMMENT_LIMIT", 2)
    dash.dash_wallet(at=NOW)
    assert dash.dash_comment("AAA", "one", at=NOW)["ok"] is True
    assert dash.dash_comment("BBB", "two", at=NOW)["ok"] is True

    third = dash.dash_comment("CCC", "three", at=NOW)

    assert third["ok"] is False
    assert third["reason"] == "out_of_comments_today"


def test_an_empty_comment_is_not_posted_or_paid_for():
    dash.dash_wallet(at=NOW)
    assert dash.dash_comment("AAA", "   ", at=NOW)["reason"] == "nothing_to_say"
    with connection() as database:
        assert database.execute("SELECT COUNT(*) FROM ticker_comments").fetchone()[0] == 0


def test_dash_knows_what_he_can_still_afford():
    dash.dash_wallet(at=NOW)
    dash.dash_comment("AAA", "one", at=NOW)

    budget = dash.dash_budget(at=NOW)

    assert budget["balance"] == 90
    assert budget["comments_today"] == 1
    assert budget["comments_left"] == dash.DAILY_COMMENT_LIMIT - 1
    assert budget["can_comment"] is True


def test_dash_earns_flash_from_a_winning_call_so_he_ranks(callable_market):
    """The caller board ranks on Flash earned from Calls, so this is what puts him on it."""
    _tradeable("RUN")
    dash.dash_wallet(at=NOW)
    dash.dash_make_call("RUN", at=NOW)

    _move_price("RUN", 3.00)
    dash.dash_close_call("RUN", at=NOW)

    with connection() as database:
        earned = database.execute(
            "SELECT COUNT(*) FROM flash_transactions WHERE user_id=? AND kind='runner_call_win'",
            (dash.DASH_USER_ID,),
        ).fetchone()[0]
        identity = database.execute(
            "SELECT status FROM caller_identities WHERE user_id=?", (dash.DASH_USER_ID,)
        ).fetchone()["status"]
    assert earned == 1
    assert identity == "active"


def test_recent_runners_reads_the_same_entries_the_alerts_post():
    fresh, old = datetime.now(UTC), datetime.now(UTC) - timedelta(hours=20)
    with connection() as database:
        for ticker, when in (("NEW", fresh), ("OLD", old)):
            database.execute(
                """
                INSERT INTO pulse_entries(
                    ticker,entered_at,scan_run_id,snapshot_id,price,created_at
                ) VALUES(?,?,'run','snap-'||?,1.25,?)
                """,
                (ticker, when.isoformat(), ticker, when.isoformat()),
            )

    result = dash.recent_runners()

    assert [entry["ticker"] for entry in result["entries"]] == ["NEW"]
    assert result["count"] == 1
    assert result["entries"][0]["price_on_entry"] == 1.25


def test_community_now_reports_where_people_put_their_names():
    with connection() as database:
        database.execute(
            "INSERT INTO users(id,username,display_name,status,created_at) "
            "VALUES('u1','u1','U1','active',?)",
            (NOW.isoformat(),),
        )
        for index, (ticker, status) in enumerate(
            [("HOT", "active"), ("HOT", "closed"), ("COOL", "active")]
        ):
            # The table insists a closed Call carries its exit, which is the point.
            exit_price = 1.5 if status == "closed" else None
            exit_at = NOW.isoformat() if status == "closed" else None
            database.execute(
                """
                INSERT INTO community_calls(
                    id,public_id,user_id,ticker,side,entry_price,entry_at,
                    exit_price,exit_at,status,created_at,updated_at
                ) VALUES(?,?,'u1',?,'long',1.0,?,?,?,?,?,?)
                """,
                (
                    f"c{index}",
                    f"p{index}",
                    ticker,
                    NOW.isoformat(),
                    exit_price,
                    exit_at,
                    status,
                    NOW.isoformat(),
                    NOW.isoformat(),
                ),
            )
        database.execute(
            "INSERT INTO comment_avatars(user_id,name,seed,ability_id,level,created_at) "
            "VALUES('u1','N','s','catalyst_scout',1,?)",
            (NOW.isoformat(),),
        )
        database.execute(
            """
            INSERT INTO ticker_comments(
                id,ticker,subject_kind,subject_key,user_id,body,status,created_at
            ) VALUES('m1','HOT','stock','HOT','u1','hi','public',?)
            """,
            (NOW.isoformat(),),
        )

    result = dash.community_now()

    hot = next(row for row in result["most_called"] if row["ticker"] == "HOT")
    assert hot["calls"] == 2
    assert hot["open_calls"] == 1
    assert hot["callers"] == 1
    assert result["most_discussed"][0] == {"ticker": "HOT", "comments": 1}


def test_session_report_says_so_when_nothing_is_frozen_yet():
    result = dash.session_report()

    assert result["found"] is False
    assert "asked_for" in result


def test_session_report_quotes_the_frozen_board(monkeypatch):
    from runner_web import dash as dash_module

    frozen = {
        "label": "Post-market recap",
        "report_day": "2026-09-11",
        "as_of_label": "4:05 PM ET",
        "headline": "MSGM led the watch board",
        "summary": "4 names carried over.",
        "analysis": {
            "headline": "One runner carried a thin group.",
            "points": ["a", "b", "c", "d"],
        },
        "forecast_record": {"label": "2-1", "win_rate": 66.7},
        "leaders": [
            {
                "ticker": "MSGM",
                "change_pct": 34.0,
                "relative_volume": 8.4,
                "eod_forecast": {"target_price": 1.85, "status": "hit"},
                "session_return_pct": 39.4,
            }
        ],
        "desk_comments": [{"name": "Keen Cobalt Mapper", "body": "held its range"}],
    }
    monkeypatch.setattr(
        dash_module,
        "session_report",
        dash_module.session_report,
    )
    import runner_web.market_reports as reports

    monkeypatch.setattr(
        reports,
        "market_reports_overview",
        lambda **_kwargs: {
            "latest": {"post_market": frozen, "pre_market": None},
            "featured": frozen,
        },
    )

    result = dash.session_report("post")

    assert result["found"] is True
    assert result["target_record"] == "2-1"
    assert result["hit_rate"] == 66.7
    assert result["board"][0]["result"] == "hit"
    assert len(result["flash_points"]) == 3
    assert result["desk_comments"][0]["who"] == "Keen Cobalt Mapper"


def test_the_chat_tools_cover_the_whole_board():
    from runner_web import dash
    from runner_web.telegram_chat import TOOL_SCHEMA

    names = {tool["name"] for tool in TOOL_SCHEMA}
    assert {
        "expand",
        "make_call",
        "close_call",
        "comment_on_ticker",
        "my_standing",
    } <= names
    # Every node the world advertises is reachable through expand.
    assert {
        "board",
        "runners",
        "events",
        "community",
        "sector:<name>",
        "report:pre",
        "report:post",
        "ticker:<SYM>",
    } <= set(dash.WORLD_NODES)


def _looked_up(ticker: str = "MSGM"):
    from runner_web.telegram_chat import look_up_ticker

    return look_up_ticker(ticker)


def test_an_unknown_ticker_is_reported_as_unknown():
    assert _looked_up("NOPE")["known"] is False
    assert _looked_up("")["known"] is False


def test_a_lookup_translates_the_scanner_jargon(monkeypatch):
    from runner_web import telegram_chat

    monkeypatch.setattr(
        telegram_chat,
        "_TRADE_STATE_PLAIN",
        telegram_chat._TRADE_STATE_PLAIN,
    )
    assert telegram_chat._TRADE_STATE_PLAIN["MANAGE"] == "already moving, handle with care"
    assert telegram_chat._RUG_PLAIN["guarded"] == "some warning signs"
    assert telegram_chat._TRADE_STATE_PLAIN["AVOID"].startswith("the scanner says")


def test_a_lookup_carries_the_whole_picture(monkeypatch):
    from runner_web import main as web_main
    from runner_web import quotes, telegram_chat

    monkeypatch.setattr(quotes, "ticker_quote", lambda *a, **k: None)
    monkeypatch.setattr(
        web_main,
        "_public_ticker_detail_data",
        lambda ticker: {
            "ticker": "MSGM",
            "company": "Motorsport Games",
            "current": {
                "price": 1.42,
                "change_pct": 34.0,
                "relative_volume": 8.4,
                "trade_state": "MANAGE",
                "rug_level": "guarded",
                "signals": ["Volume acceleration"],
                "risks": ["Thin float"],
            },
            "evidence_gate": {"summary": "Dated 8-K plus volume.", "blockers": []},
            "directional_thesis": {"label": "Up", "horizon": "close", "expected_return_pct": 4.0},
            "external_context": {"active_halt": None},
            "events": [{"form": "8-K", "filed_at": "2026-09-11", "evidence_text": "Contract win"}],
        },
    )
    monkeypatch.setattr(
        web_main,
        "daily_report_for_ticker",
        lambda ticker, viewer=None: {
            "locked": False,
            "headline": "Contract is real",
            "thesis": "Revenue is dated and confirmed.",
            "catalysts": ["Signed contract"],
            "risks": ["Dilution history"],
            "unknowns": ["Margin"],
        },
    )
    monkeypatch.setattr(
        web_main,
        "comments_for_ticker",
        lambda ticker, limit=6: [
            {
                "avatar": {"name": "Wary Obsidian Sentinel", "ability": "Risk Sentinel"},
                "body": "float is thin",
                "created_at": "2026-09-11T12:00:00+00:00",
            }
        ],
    )

    looked = telegram_chat.look_up_ticker("$msgm")

    assert looked["known"] is True
    assert looked["trade_state_means"] == "already moving, handle with care"
    assert looked["rug_means"] == "some warning signs"
    assert looked["research_report"]["headline"] == "Contract is real"
    assert looked["avatar_comments"][0]["who"] == "Wary Obsidian Sentinel"
    assert looked["filings"][0]["what"] == "Contract win"
    assert looked["model_view"]["label"] == "Up"
    assert looked["community"] == {"calls": 0, "open_calls": 0, "callers": 0, "comments": 0}


def test_a_locked_report_is_reported_but_not_read_out(monkeypatch):
    from runner_web import main as web_main
    from runner_web import telegram_chat

    monkeypatch.setattr(
        web_main,
        "daily_report_for_ticker",
        lambda ticker, viewer=None: {"locked": True, "headline": "secret", "thesis": "secret"},
    )

    report = telegram_chat._research_report("MSGM")

    assert report["exists"] is True
    assert report["readable"] is False
    assert "secret" not in str(report)


@pytest.mark.parametrize("change", [14.05, None])
def test_lookup_keeps_the_quote_fields_together_and_updates_age_text(monkeypatch, change):
    from runner_web import main as web_main
    from runner_web import quotes, telegram_chat

    current = {
        "price": 0.94,
        "change_pct": 15.125536,
        "quote_time": "2026-11-07T00:55:00+00:00",
        "captured_at": "2026-11-07T01:00:00+00:00",
        "risks": ["quote is about 187m old", "Thin float"],
    }
    monkeypatch.setattr(telegram_chat, "_utc", lambda: datetime(2026, 11, 7, 11, 4, tzinfo=UTC))
    monkeypatch.setattr(web_main, "_public_ticker_detail_data", lambda _: {"current": current})
    monkeypatch.setattr(
        quotes,
        "market_mark",
        lambda _: {
            "price": 0.9312,
            "change_pct": change,
            "previous_close": 0.8165,
            "previous_close_basis": "regular_session",
            "previous_close_as_of": "2026-11-05T21:00:00+00:00",
            "previous_close_status": "settled" if change is not None else "unsettled",
            "observed_at": "2026-11-07T00:59:00+00:00",
            "age_seconds": 36300,
            "source": "quote",
            "session": "AFTER-HOURS",
        },
    )
    monkeypatch.setattr(telegram_chat, "_research_report", lambda _: None)
    monkeypatch.setattr(telegram_chat, "_avatar_comments", lambda _: [])

    looked = telegram_chat.look_up_ticker("OCGN")

    assert (looked["price"], looked["change_pct"]) == (0.9312, None)
    assert looked["historical_change_pct"] == change
    assert looked["quote_freshness"] == "stale"
    assert looked["previous_close"] == 0.8165
    assert looked["price_as_of"] == "2026-11-07T00:59:00+00:00"
    assert looked["price_age_seconds"] == 36300
    assert looked["risks"] == ["quote is about 605m old", "Thin float"]
    assert looked["assessment_as_of"] == current["captured_at"]
    assert current["risks"][0] == "quote is about 187m old"
    from runner_web.dash_research import render_quote_tags

    annotated, missing = render_quote_tags("[move:OCGN]", {"ticker:OCGN": looked})
    if change is None:
        assert missing == ["OCGN"]
    else:
        assert not missing
        assert "+14.05%" in annotated and "stale historical" in annotated
        assert "2026-11-05 21:00 UTC" in annotated


def test_off_board_share_class_resolves_from_quote_store_and_compares_second_feed(monkeypatch):
    from runner_web import quotes, telegram_chat
    from runner_web.dash_research import canonical_node, render_quote_tags

    stamp = (NOW - timedelta(minutes=2)).isoformat()
    monkeypatch.setattr(telegram_chat, "_utc", lambda: NOW)
    monkeypatch.setattr(quotes, "_utc", lambda at=None: at or NOW)
    with connection() as database:
        old_scan = (NOW - timedelta(hours=2)).isoformat()
        database.execute(
            """
            INSERT INTO scan_runs(
                id,mode,label,feature_schema_version,requested_symbols,liquid_symbols,
                scanned_symbols,candidate_rows,failed_symbols_json,warnings_json,
                started_at,finished_at,captured_at
            ) VALUES('stale-board','penny','test','test',1,1,1,1,'[]','[]',?,?,?)
            """,
            (old_scan, old_scan, old_scan),
        )
        quotes._save_quote(
            database,
            "BRK-B",
            {
                "price": 521.40,
                "observed_at": stamp,
                "requested_at": NOW.isoformat(),
                "previous_close": 520,
                "previous_close_basis": "regular_session",
                "change_pct": 0.27,
                "volume": 10000,
                "status": "ok",
                "source": "yahoo",
            },
        )
        database.execute(
            "INSERT INTO market_bars(source,ticker,interval,bar_time,close,"
            "first_collected_at,last_collected_at) VALUES('massive','BRK-B','1m',?,521.42,?,?)",
            (stamp, stamp, stamp),
        )
    assert canonical_node("ticker:$brk.b") == "ticker:BRK-B"
    row = dash.dash_expand("ticker:$brk.b")
    assert row["known"] and row["quote_as_of"] == stamp
    assert row["trade_state"] is None
    assert row["price_source"] == "yahoo" and row["quote_confidence"] == "corroborated"
    assert row["quote_day_dollar_volume_estimate_usd"] == 5214000
    assert row["change_pct"] == 0.27
    assert row["board_freshness"]["as_of"] == old_scan
    assert row["quote_reconciliation"] == "Scanner board stale; ticker quote fresh."
    tagged, missing = render_quote_tags("[quote:BRK.B]", {"ticker:BRK-B": row})
    assert not missing
    assert "$BRK-B $521.4" in tagged and "yahoo · fresh · corroborated" in tagged


def test_a_saved_target_comes_back_with_its_result():
    from runner_web.telegram_chat import _todays_target

    with connection() as database:
        database.execute(
            """
            INSERT INTO market_session_reports(
                id,report_day,report_type,source_scan_run_id,as_of,headline,summary,
                created_at,updated_at
            ) VALUES('r','2026-09-11','pre_market','scan',?,'h','s',?,?)
            """,
            (NOW.isoformat(), NOW.isoformat(), NOW.isoformat()),
        )
        database.execute(
            """
            INSERT INTO market_report_forecasts(
                report_id,ticker,report_day,reference_price,reference_at,target_price,
                direction,reason,model,contract_version,forecast_at,status,close_price
            ) VALUES('r','MSGM','2026-09-11',1.42,?,1.85,'up','volume','m','v',?,'hit',1.98)
            """,
            (NOW.isoformat(), NOW.isoformat()),
        )

    target = _todays_target("MSGM")

    assert target["target_price"] == 1.85
    assert target["status"] == "hit"
    assert target["close_price"] == 1.98
    assert target["report_day"] == "2026-09-11"
    assert target["reference_at"] == NOW.isoformat()
    assert target["forecast_at"] == NOW.isoformat()
    assert _todays_target("NONE") is None


def test_dash_carries_a_drawn_portrait_and_others_do_not():
    from runner_web.pseudonyms import AVATAR_PORTRAITS, comment_avatar_profile

    portrait = dash.dash_avatar()["portrait"]
    assert portrait == "/static/dash-cheetah.png"
    assert AVATAR_PORTRAITS[dash.DASH_AVATAR_SEED] == portrait
    assert comment_avatar_profile("Someone", "another-seed", "risk_sentinel")["portrait"] is None


def test_the_portrait_file_ships_with_the_app():
    from pathlib import Path

    image = Path(__file__).parents[1] / "web/static/dash-cheetah.png"
    assert image.exists()
    assert image.stat().st_size < 400_000


def test_the_avatar_macro_renders_a_picture_for_dash_and_a_face_for_everyone_else():
    from runner_web.main import templates
    from runner_web.pseudonyms import comment_avatar_profile

    macro = templates.env.get_template("_comment_avatar.html").module.comment_avatar

    drawn = str(macro(dash.dash_avatar()))
    generated = str(macro(comment_avatar_profile("Someone", "another-seed", "risk_sentinel")))

    assert "/static/dash-cheetah.png" in drawn
    assert "comment-avatar-portrait" in drawn
    assert "avatar-tone-" not in drawn
    assert "<img" not in generated
    assert "avatar-tone-" in generated


def test_a_hinted_name_groups_without_a_filed_sic():
    _company(20, "CURE", sic=None, refreshed=NOW.isoformat())
    with connection() as database:
        database.execute(
            "UPDATE sec_companies SET name='CureVax Therapeutics Inc' WHERE ticker='CURE'"
        )
    rows = [{"ticker": "CURE", "change_pct": 12.0}]

    with connection() as database:
        board = sector_board(database, rows)

    assert board[0]["sector"] == "Biotech and pharma"
    assert board[0]["hinted"] is True


def test_an_unknown_name_stays_unclassified():
    _company(21, "ZZZ", sic=None, refreshed=NOW.isoformat())
    rows = [{"ticker": "ZZZ", "change_pct": 1.0}]

    with connection() as database:
        board = sector_board(database, rows)

    assert board[0]["sector"] == "Unclassified"
    assert "hinted" not in board[0]


def test_recent_runners_reports_the_schedule_when_the_market_is_closed(monkeypatch):
    closed = datetime(2026, 9, 12, 15, 0, tzinfo=UTC)  # a Saturday
    monkeypatch.setattr(dash, "_iso", lambda *_: closed.isoformat())

    payload = dash.recent_runners(at=closed)

    assert payload["count"] == 0
    assert "Weekend closed" in payload["note"]
    assert "ET" in payload["note"]
    assert "schedule" not in payload["note"] and "gap" not in payload["note"]


def test_market_now_carries_the_next_open(monkeypatch):
    closed = datetime(2026, 9, 12, 15, 0, tzinfo=UTC)

    def fake_pulse(**_):
        return {"rows": [], "updated_at": None}

    monkeypatch.setattr("runner_web.main._public_pulse_data", fake_pulse)

    payload = dash.market_now(at=closed)

    assert payload["scanner_active"] is False
    assert "ET" in payload["next_open"]
    assert payload["eastern_now"].endswith(" ET")
    assert payload["next_open"] == "Overnight venues at 20:00 ET"
    assert payload["data_state"] == "stored_session"


def test_closed_board_carries_each_quotes_time_and_age(monkeypatch):
    closed = datetime(2026, 11, 7, 11, 6, tzinfo=UTC)
    quoted_at = "2026-11-07T00:59:00+00:00"
    monkeypatch.setattr(
        "runner_web.main._public_pulse_data",
        lambda **_: {
            "rows": [
                {
                    "ticker": "KDK",
                    "price": 1.28,
                    "change_pct": 34.58,
                    "previous_close": 0.9511,
                    "previous_close_basis": "regular_session",
                    "previous_close_as_of": "2026-11-05T21:00:00+00:00",
                    "previous_close_status": "settled",
                    "quote_time": quoted_at,
                    "mark_source": "quote",
                }
            ],
            "updated_at": quoted_at,
        },
    )

    board = dash.market_now(at=closed, page=1)

    assert board["data_state"] == "stored_session"
    assert board["updated_at"] == quoted_at
    assert board["generated_at"] == closed.isoformat()
    assert not board["leaders"] and board["fresh_names"] == 0
    assert board["rows"][0]["quote_as_of"] == quoted_at
    assert board["rows"][0]["price_age_seconds"] == 36420
    assert board["rows"][0]["change_pct"] is None
    assert board["rows"][0]["historical_change_pct"] == 34.58


def test_dash_board_pages_through_more_than_twenty_names(monkeypatch):
    universe = [
        {"ticker": f"X{index}", "quote_time": NOW.isoformat(), "price": 20, "change_pct": 0}
        for index in range(65)
    ]

    def pulse(*, limit, offset):
        return {
            "rows": universe[offset : offset + limit],
            "has_more": offset + limit < len(universe),
        }

    monkeypatch.setattr("runner_web.main._public_pulse_data", pulse)
    first = dash.market_now(NOW, page=1)
    second = dash.market_now(NOW, page=2)
    assert len(first["rows"]) == 50 and first["next_node"] == "board:2"
    assert len(second["rows"]) == 15 and second["rows"][0]["ticker"] == "X50"


def test_the_world_is_one_snapshot_of_everything():
    world = dash.dash_world(at=NOW)

    assert {
        "session",
        "board",
        "runners",
        "events",
        "community",
        "self",
        "changes",
    } <= set(world)
    assert world["session"]["label"]
    assert "any" in world["changes"]


def test_expand_reads_a_node_and_rejects_an_unknown_one():
    assert isinstance(dash.dash_expand("board"), dict)
    assert isinstance(dash.dash_expand("events"), list)
    unknown = dash.dash_expand("nope")
    assert "error" in unknown and "board" in unknown["nodes"]
    assert dash.dash_expand("ticker:NOPE").get("known") is False


def test_deliberate_expand_queues_an_unverified_stock_without_fetching_a_quote(monkeypatch):
    from runner_web import main, quotes, stock_coverage

    reads = []
    monkeypatch.setattr(main, "_public_ticker_detail_data", lambda _: None)
    monkeypatch.setattr(quotes, "market_mark", lambda symbol, *, refresh: reads.append(refresh))

    result = dash.dash_expand("ticker:$new.a")

    assert result["known"] is False and result["quote_freshness"] == "unavailable"
    assert result["stock_coverage"]["ticker"] == "NEW-A"
    assert result["stock_coverage"]["status"] == "pending"
    assert stock_coverage.stock_lookup_status("NEW-A")["status"] == "pending"
    assert reads == [False]


def test_recent_changes_reports_what_landed():
    with connection() as database:
        database.execute(
            "INSERT INTO pulse_entries(ticker,entered_at,scan_run_id,snapshot_id,price,created_at) "
            "VALUES('AAA',?,?,?,?,?)",
            (NOW.isoformat(), "run", "snap", 1.0, NOW.isoformat()),
        )

    changes = dash.recent_changes(at=NOW)

    assert changes["new_runners"] == 1
    assert changes["any"] is True


def test_recent_actions_reads_dashs_chat_log():
    with connection() as database:
        database.execute(
            "INSERT INTO telegram_chat_actions("
            "id,chat_id,message_id,update_id,action,detail,acted_at"
            ") VALUES('a1',123,1,1,'reply','hello',?)",
            (NOW.isoformat(),),
        )

    actions = dash.recent_actions(123)

    assert actions and actions[0]["action"] == "reply"


def test_the_desk_note_waits_for_changes_between_scheduled_reviews(monkeypatch):
    from runner_web import main as web_main

    monkeypatch.setattr(web_main, "DASH_DESK_NOTES_ENABLED", True)
    monkeypatch.setattr(web_main, "OPENROUTER_API_KEY", "test-key")
    monkeypatch.setenv("TELEGRAM_API_TOKEN", "test-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "test-chat")
    monkeypatch.setattr(web_main, "telegram_room_chat_id", lambda: 123)
    sent: list[tuple[int, str]] = []
    monkeypatch.setattr(
        web_main,
        "send_telegram_reply",
        lambda config, chat_id, text, **_: sent.append((chat_id, text)) or 42,
    )
    monkeypatch.setattr(web_main, "dash_world", lambda *a, **k: {"changes": {"any": True}})
    monkeypatch.setattr(
        web_main,
        "_generate_desk_note",
        lambda world, **kw: {"action": "reply", "text": "Something moved."},
    )

    with connection() as database:
        web_main.dash_direction.finish(
            database, web_main.dash_research.research_scope(123), None, NOW, explored=True
        )

    result = web_main.post_dash_desk_note(at=NOW)

    assert result["status"] == "sent"
    assert sent == [(123, "Something moved.")]

    sent.clear()
    monkeypatch.setattr(web_main, "dash_world", lambda *a, **k: {"changes": {"any": False}})
    assert web_main.post_dash_desk_note(at=NOW + timedelta(hours=2))["status"] == "quiet"
    assert sent == []


def _halt_item(
    ticker: str,
    halt: str,
    reason: str,
    resume: str = "",
    *,
    date: str = "09/11/2026",
    resume_date: str | None = None,
) -> str:
    resume_tags = (
        f"<ndaq:ResumptionDate>{resume_date or date}</ndaq:ResumptionDate>"
        f"<ndaq:ResumptionQuoteTime>{resume}</ndaq:ResumptionQuoteTime>"
        f"<ndaq:ResumptionTradeTime>{resume}</ndaq:ResumptionTradeTime>"
        if resume
        else ""
    )
    return (
        f"<item><title>{ticker} Corp</title>"
        f"<ndaq:HaltDate>{date}</ndaq:HaltDate><ndaq:HaltTime>{halt}</ndaq:HaltTime>"
        f"<ndaq:IssueSymbol>{ticker}</ndaq:IssueSymbol>"
        f"<ndaq:IssueName>{ticker} Corp Common Stock</ndaq:IssueName>"
        f"<ndaq:Market>NASDAQ</ndaq:Market><ndaq:ReasonCode>{reason}</ndaq:ReasonCode>"
        f"{resume_tags}</item>"
    )


def _seed_halts(*items: str) -> None:
    from runner_web.nasdaq_halts import refresh_trade_halts

    body = (
        '<?xml version="1.0"?><rss version="2.0" xmlns:ndaq="http://www.nasdaqtrader.com/">'
        f"<channel>{''.join(items)}</channel></rss>"
    ).encode()
    with connection() as database:
        database.execute(
            "UPDATE source_registry SET enabled=1 "
            "WHERE source='nasdaq_trader' AND feed='trade_halts'"
        )
    refresh_trade_halts(download=lambda _url, _timeout: (body, "application/rss+xml"))


def _seed_bar(ticker: str, minute: str, open_: float, high: float, low: float, close: float):
    with connection() as database:
        database.execute(
            "INSERT INTO market_bars(source,ticker,interval,bar_time,open,high,low,close,"
            "volume,first_collected_at,last_collected_at) "
            "VALUES('yahoo',?,'5m',?,?,?,?,?,1000,?,?)",
            (
                ticker,
                f"2026-09-11T{minute}:00+00:00",
                open_,
                high,
                low,
                close,
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )


def test_dash_sees_why_a_halt_happened_when_it_reopens_and_what_followed():
    # NOW is 11:00 ET. WZRD paused twice on volatility; TDIC is waiting on news.
    _seed_halts(
        _halt_item("WZRD", "10:00:00", "LUDP", "10:05:00"),
        _halt_item("WZRD", "10:20:00", "LUDP", "10:25:00"),
        _halt_item("TDIC", "10:50:00", "T1"),
    )
    _seed_bar("WZRD", "13:55", 1.9, 2.0, 1.9, 2.0)
    _seed_bar("WZRD", "14:05", 2.4, 2.6, 2.3, 2.5)
    _seed_bar("WZRD", "14:10", 2.5, 2.5, 2.1, 2.2)
    _seed_bar("WZRD", "14:25", 2.0, 2.1, 1.8, 1.9)

    halts = {entry["ticker"]: entry for entry in dash.recent_halts(at=NOW)}

    wzrd = halts["WZRD"]
    assert wzrd["halts_today"] == 2
    assert wzrd["span_minutes"] == 20
    second, first = wzrd["halts"]
    assert first["reason"] == "volatility pause (limit up / limit down)"
    assert first["state"] == "reopened"
    assert (first["halted_at"], first["resumes_at"]) == ("10:00 ET", "10:05 ET")
    assert first["minutes_halted"] == 5
    assert first["after_reopen"]["before_halt"] == 2.0
    assert first["after_reopen"]["reopen"] == 2.4
    assert first["after_reopen"]["reopen_vs_before_pct"] == 20.0
    assert first["after_reopen"]["high"] == 2.6
    assert first["after_reopen"]["last"] == 1.9
    assert second["after_reopen"]["before_halt"] == 2.2
    assert second["after_reopen"]["reopen"] == 2.0

    tdic = halts["TDIC"]["halts"][0]
    assert tdic["reason"] == "news pending"
    assert tdic["state"] == "resolution unknown, no resume recorded"
    assert tdic["resumes_at"] is None
    assert tdic["minutes_halted"] is None
    assert tdic["minutes_since_halt"] == 10
    assert tdic["resolution"]["feed_gap"] is True
    assert tdic["after_reopen"] is None


def test_updated_halt_versions_share_one_current_state():
    from runner_web.main import _external_event_context

    _seed_halts(_halt_item("EYPT", "10:00:00", "T1"))
    _seed_halts(_halt_item("EYPT", "10:00:00", "T2"))
    _seed_halts(_halt_item("EYPT", "10:00:00", "T3", "10:40:00"))
    with connection() as database:
        rows = [
            dict(row)
            for row in database.execute("SELECT * FROM public_market_events WHERE ticker='EYPT'")
        ]
    assert len(rows) == 3
    for versions in (rows, list(reversed(rows))):
        assert _external_event_context(versions, at=NOW)["active_halt"] is None
        scheduled = _external_event_context(versions, at=NOW - timedelta(minutes=30))
        assert scheduled["active_halt"]["status"] == "resume_announced"
    (entry,) = dash.recent_halts(at=NOW)
    assert entry["halts_today"] == 1
    assert entry["halts"][0]["state"] == "reopened"
    assert entry["halts"][0]["reason_code"] == "T3"
    assert dash.recent_events(at=NOW) == []

    _seed_halts(_halt_item("EYPT", "10:55:00", "LUDP"))
    with connection() as database:
        rows = [
            dict(row)
            for row in database.execute("SELECT * FROM public_market_events WHERE ticker='EYPT'")
        ]
    active = _external_event_context(rows, at=NOW)["active_halt"]
    assert active["payload"]["reason_code"] == "LUDP"
    (entry,) = dash.recent_halts(at=NOW)
    assert entry["halts_today"] == 2
    assert entry["halts"][0]["state"] == "resolution unknown, no resume recorded"
    assert len(dash.recent_events(at=NOW)) == 1


def test_a_scheduled_resume_is_not_read_as_a_reopen():
    _seed_halts(_halt_item("FGL", "10:55:00", "T12", "11:10:00"))

    (entry,) = dash.recent_halts(at=NOW)

    halt = entry["halts"][0]
    assert halt["reason"] == "Nasdaq asked the company for more information"
    assert halt["state"] == "resume scheduled"
    assert halt["resumes_at"] == "11:10 ET"
    assert halt["after_reopen"] is None


def test_unresolved_halts_survive_an_empty_feed_and_the_weekend():
    _seed_halts(_halt_item("TDIC", "10:50:00", "T1"))
    with connection() as database:
        database.execute(
            "UPDATE market_events SET first_collected_at=?,last_collected_at=?",
            ("2026-09-11T14:52:00+00:00", "2026-09-11T23:50:00+00:00"),
        )
    _seed_halts()
    saturday = NOW + timedelta(days=1)

    result = dash.halt_context(at=saturday)

    assert dash.recent_halts(at=NOW)[0]["ticker"] == "TDIC"
    assert result["ticker_count"] == 1
    assert result["halts_today"] == 0
    assert result["carried_over_count"] == result["unresolved_count"] == 1
    (entry,) = result["items"]
    assert entry["halts_today"] == 0
    (halt,) = entry["halts"]
    assert halt["source_halted_at"] == "2026-09-11T14:50:00+00:00"
    assert halt["first_seen_at"] == "2026-09-11T14:52:00+00:00"
    assert halt["last_seen_at"] == "2026-09-11T23:50:00+00:00"
    assert halt["state"] == "resolution unknown, no resume recorded"
    assert halt["resolution"] == {
        "status": "unresolved",
        "resume_at": None,
        "feed_gap": True,
        "evidence": "no_source_resume",
    }
    assert halt["carried_over"] is True
    assert halt["minutes_halted"] is None
    assert halt["minutes_since_halt"] == 1450
    assert halt["after_reopen"] is None
    assert result["today_start"] == "2026-09-12T00:00:00-04:00"
    assert result["window_start"] == "2026-09-06T00:00:00-04:00"
    assert result["window_end"] == "2026-09-12T11:00:00-04:00"
    assert result["session"] == "Weekend closed"
    assert result["coverage"] == "stored_events_only"
    assert result["resolution_policy"] == "A missing feed entry is not a recorded resume"


def test_a_split_disclosure_is_linked_without_inventing_a_resume(monkeypatch):
    from runner_web import dash_sources, nasdaq_halts

    _seed_halts(_halt_item("TDIC", "10:50:00", "T1"))
    filing = {
        "source": "sec",
        "published_at": NOW.isoformat(),
        "accession": "a",
        "title": "8-K: Stock split",
        "source_url": "https://www.sec.gov/example.htm",
    }
    monkeypatch.setattr(dash_sources, "list_sources", lambda *_a, **_k: {"sources": [filing]})
    monkeypatch.setattr(
        dash_sources,
        "read_source",
        lambda *_a: {
            "passages": [{"text": "A reverse stock split will become effective on Monday."}],
        },
    )

    nasdaq_halts.refresh_halt_splits(at=NOW)

    halt = dash.recent_halts(at=NOW)[0]["halts"][0]
    assert halt["corporate_actions"][0]["source_url"] == filing["source_url"]
    assert halt["resolution"]["resume_at"] is None and halt["resolution"]["feed_gap"]


def test_halt_first_seen_survives_reason_and_resume_updates():
    for reason, resume, collected_at in (
        ("T1", "", "2026-09-11T14:01:00+00:00"),
        ("T2", "", "2026-09-11T14:15:00+00:00"),
        ("T3", "10:40:00", "2026-09-11T14:35:00+00:00"),
    ):
        _seed_halts(
            _halt_item("EYPT", "10:00:00", reason, resume).replace(
                "<item>", "<item><pubDate>Fri, 11 Sep 2026 14:00:10 GMT</pubDate>"
            )
        )
        with connection() as database:
            database.execute(
                "UPDATE market_events SET first_collected_at=?,last_collected_at=? "
                "WHERE payload_json LIKE ?",
                (collected_at, collected_at, f'%"reason_code":"{reason}"%'),
            )

    (entry,) = dash.recent_halts(at=NOW)
    (halt,) = entry["halts"]

    assert entry["halts_today"] == 1
    assert halt["reason_code"] == "T3"
    assert halt["source_halted_at"] == "2026-09-11T14:00:00+00:00"
    assert halt["source_published_at"] == "2026-09-11T14:00:10+00:00"
    assert halt["first_seen_at"] == "2026-09-11T14:01:00+00:00"
    assert halt["last_seen_at"] == "2026-09-11T14:35:00+00:00"
    assert halt["resolution"] == {
        "status": "resumed",
        "resume_at": "2026-09-11T14:40:00+00:00",
        "feed_gap": False,
        "evidence": "source_trade_resume_time",
    }
    assert halt["source"] == "nasdaq_trader"
    assert halt["source_url"].startswith("https://www.nasdaqtrader.com/")


def test_prior_day_halt_stays_visible_through_its_recorded_resume_day():
    _seed_halts(_halt_item("OLD", "10:50:00", "T3", "10:30:00", resume_date="09/12/2026"))
    saturday = NOW + timedelta(days=1)

    scheduled = dash.halt_context(at=saturday - timedelta(hours=1))
    assert scheduled["items"][0]["halts"][0]["resolution"]["status"] == "scheduled"
    resumed = dash.halt_context(at=saturday)
    assert resumed["halts_today"] == resumed["unresolved_count"] == 0
    assert resumed["carried_over_count"] == 1
    halt = resumed["items"][0]["halts"][0]
    assert halt["resolution"]["status"] == "resumed"
    assert halt["resolution"]["resume_at"] == "2026-09-12T14:30:00+00:00"
    assert dash.halt_context(at=saturday + timedelta(days=1))["resolved_count"] == 1
    assert dash.halt_context(at=saturday + timedelta(days=7))["items"] == []


def test_friday_resolved_halts_remain_visible_on_saturday():
    _seed_halts(_halt_item("DONE", "10:00:00", "T3", "10:30:00"))
    _seed_bar("DONE", "13:55", 1.9, 2.0, 1.9, 2.0)
    _seed_bar("DONE", "14:30", 2.2, 2.3, 2.1, 2.2)
    _seed_halts()

    context = dash.halt_context(at=NOW + timedelta(days=1))

    assert context["halts_today"] == context["unresolved_count"] == 0
    assert context["carried_over_count"] == context["resolved_count"] == 1
    assert context["scheduled_count"] == 0
    assert context["history_calendar_days"] == 7
    assert context["today_start"] == "2026-09-12T00:00:00-04:00"
    assert context["window_start"] == "2026-09-06T00:00:00-04:00"
    (entry,) = context["items"]
    (halt,) = entry["halts"]
    assert halt["resolution"] == {
        "status": "resumed",
        "resume_at": "2026-09-11T14:30:00+00:00",
        "feed_gap": False,
        "evidence": "source_trade_resume_time",
    }
    assert halt["after_reopen"]["reopen"] == 2.2
    assert halt["after_reopen"]["before_halt"] == 2.0
    assert halt["after_reopen"]["reopen_observed_at"] == "2026-09-11T14:30:00+00:00"
    assert halt["after_reopen"]["last_observed_at"] == "2026-09-11T14:30:00+00:00"


def test_history_expires_resolved_events_but_keeps_older_unresolved_halts():
    _seed_halts(
        _halt_item("DONE", "10:00:00", "T3", "10:30:00"),
        _halt_item("OPEN", "10:00:00", "T1"),
    )

    assert dash.halt_context(at=NOW + timedelta(days=6))["resolved_count"] == 1
    context = dash.halt_context(at=NOW + timedelta(days=7))

    assert [entry["ticker"] for entry in context["items"]] == ["OPEN"]
    assert context["window_start"] == "2026-09-12T00:00:00-04:00"
    assert context["unresolved_count"] == 1
    assert context["resolved_count"] == context["halts_today"] == 0


def test_halt_history_uses_calendar_dates_across_daylight_saving_change():
    context = dash.halt_context(at=datetime(2026, 11, 7, 16, tzinfo=UTC))

    assert context["window_start"] == "2026-11-01T00:00:00-04:00"
    assert context["today_start"] == "2026-11-07T00:00:00-05:00"


def test_resolved_history_cannot_crowd_an_older_unresolved_halt_out_of_the_limit():
    _seed_halts(
        _halt_item("OLD", "19:50:00", "T1", date="09/10/2026"),
        *(_halt_item(f"DONE{number}", "10:00:00", "T3", "10:30:00") for number in range(205)),
    )

    (entry,) = dash.recent_halts(limit=1, at=NOW)

    assert entry["ticker"] == "OLD"
    assert entry["halts_today"] == 0
    assert entry["halts"][0]["resolution"]["status"] == "unresolved"


def test_an_unknown_halt_code_is_passed_through_rather_than_guessed():
    assert dash.halt_reason("ZZ9") == "ZZ9"
    assert dash.halt_reason("") is None


def test_recent_events_read_the_stored_payload():
    _seed_halts(_halt_item("TDIC", "10:50:00", "T1"))

    (event,) = dash.recent_events(at=NOW)

    assert event["headline"] == "TDIC Corp Common Stock"
    assert event["kind"] == "Trading halt · halted · news pending"


def test_the_world_and_expand_include_halts():
    _seed_halts(_halt_item("TDIC", "10:50:00", "T1"))

    assert dash.dash_world(at=NOW)["halts"]["items"][0]["ticker"] == "TDIC"
    assert isinstance(dash.dash_expand("halts")["items"], list)


def _seed_game(event_id, status, start, away_score=None, home_score=None, detail="Scheduled"):
    with connection() as database:
        database.execute(
            "INSERT INTO sports_events(id,provider,external_id,league,name,start_time,status,"
            "status_detail,home_team_id,home_team_name,home_abbreviation,home_record,home_score,"
            "away_team_id,away_team_name,away_abbreviation,away_record,away_score,source_url,"
            "first_collected_at,last_collected_at) "
            "VALUES(?,'espn',?,'mlb','Cubs at Mets',?,?,?,'nym','New York Mets','NYM','80-70',?,"
            "'chc','Chicago Cubs','CHC','75-75',?,'https://espn.com',?,?)",
            (
                event_id,
                event_id,
                start.isoformat(),
                status,
                detail,
                home_score,
                away_score,
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )


def _seed_prediction(event_id, observed, home_probability, selection="home", edge=0.04):
    with connection() as database:
        database.execute(
            "INSERT INTO sports_predictions(id,event_id,model_version,input_hash,selection,"
            "home_probability,away_probability,home_market_probability,"
            "away_market_probability,edge,signal,quality,observed_at) "
            "VALUES(?,?,'m1',?,?,?,?,0.55,0.45,?,'lean','ok',?)",
            (
                f"{event_id}:{observed.isoformat()}",
                event_id,
                observed.isoformat(),
                selection,
                home_probability,
                1 - home_probability,
                edge,
                observed.isoformat(),
            ),
        )


def test_dash_sees_live_games_whats_next_with_the_pregame_lean_and_finals():
    _seed_game("mlb:live", "in", NOW - timedelta(hours=1), 2, 3, "Top 6th")
    _seed_game("mlb:next", "pre", NOW + timedelta(hours=3))
    _seed_game("mlb:done", "post", NOW - timedelta(hours=8), 7, 1, "Final")
    _seed_prediction("mlb:next", NOW - timedelta(hours=2), 0.52)
    _seed_prediction("mlb:next", NOW - timedelta(minutes=5), 0.59)
    # A read taken after the start must never replace the pregame lean.
    _seed_prediction("mlb:live", NOW - timedelta(hours=2), 0.6)
    _seed_prediction("mlb:live", NOW, 0.2, selection="away")

    sports = dash.sports_now(at=NOW)

    (live,) = sports["live"]
    assert live["score"] == "CHC 2, NYM 3"
    assert live["status"] == "Top 6th"
    assert live["model"]["lean"] == "pass"
    (upcoming,) = sports["up_next"]
    assert upcoming["matchup"] == "CHC at NYM"
    assert "score" not in upcoming
    assert upcoming["model"] == {
        "home_win_pct": 59.0,
        "signal": "pass",
        "lean": "pass",
        "observed_at": (NOW - timedelta(minutes=5)).isoformat(),
        "market_basis_status": "comparison as of publication unavailable",
    }
    assert sports["finals"][0]["score"] == "CHC 7, NYM 1"
    assert sports["model_record"]["settled"] == 0


def test_dash_sports_discloses_legacy_comparison_without_a_frozen_price():
    start = NOW - timedelta(hours=4)
    seen = start - timedelta(minutes=10)
    _seed_game("mlb:done", "post", start, 3, 4, "Final")
    _seed_prediction("mlb:done", seen, 0.59)
    _seed_prediction("mlb:done", start + timedelta(minutes=1), 0.2, selection="away")
    with connection() as database:
        database.execute("UPDATE sports_events SET completed=1 WHERE id='mlb:done'")
        database.execute(
            "INSERT INTO sports_odds_snapshots(id,event_id,provider,sportsbook,market,home_odds,"
            "away_odds,snapshot_hash,observed_at) VALUES"
            "('early','mlb:done','espn','Book','moneyline',-110,110,'early',?),"
            "('late','mlb:done','espn','Book','moneyline',-300,200,'late',?)",
            (seen.isoformat(), (start + timedelta(minutes=2)).isoformat()),
        )
        database.execute(
            "UPDATE sports_predictions SET home_market_probability=0.52381 "
            "WHERE event_id='mlb:done' AND observed_at=?",
            (seen.isoformat(),),
        )
    sports = dash.sports_now(at=NOW, league="mlb")
    (final,) = sports["finals"]
    assert final["model"]["lean"] == "pass" and "result" not in final["model"]
    assert final["market_line"]["home_odds"] == -110
    assert final["market_line"]["observed_at"] == seen.isoformat()
    ledger = sports["model_record"]
    assert ledger["wins"] == 1 and ledger["priced"] == 0
    assert ledger["roi_pct"] is None
    assert ledger["historical_price_estimate"]["priced"] == 1
    assert ledger["historical_price_estimate"]["roi_pct"] is None


def test_an_unknown_league_is_named_rather_than_empty():
    assert "error" in dash.sports_now(league="cricket", at=NOW)


def _seed_coins(*coins):
    import json

    from runner_web.memecoins import normalize_memecoins

    rows = normalize_memecoins(
        [
            {
                "id": coin_id,
                "symbol": coin_id[:4],
                "name": coin_id.title(),
                "current_price": 0.01,
                "price_change_percentage_24h": change,
                "total_volume": volume,
                "market_cap": volume * 10,
                "last_updated": NOW.isoformat(),
            }
            for coin_id, change, volume in coins
        ]
    )
    rows[0]["token_address"] = "So1anaMint"
    snapshot = {"rows": rows, "collected_at": NOW.isoformat(), "run_id": "run-1"}
    forensics = {
        "analyzed_events": 1,
        "findings": [{"kind": "bundle", "title": "Bundled launch", "token_address": "So1anaMint"}],
    }
    with connection() as database:
        for key, value in (("memecoins_snapshot", snapshot), ("memecoin_forensics", forensics)):
            database.execute(
                "INSERT INTO worker_state(key,value,updated_at) VALUES(?,?,?)",
                (key, json.dumps(value), NOW.isoformat()),
            )


def test_dash_sees_the_memecoin_board_movers_and_flags(monkeypatch):
    monkeypatch.setenv("MEMECOINS_ENABLED", "true")
    _seed_coins(("dogecoin", -4.0, 900.0), ("pepe", 31.5, 500.0), ("bonk", 2.0, 100.0))

    coins = dash.memecoins_now(at=NOW)

    assert coins["status"] == "ok"
    assert [coin["id"] for coin in coins["most_traded"]] == ["dogecoin", "pepe", "bonk"]
    assert [coin["id"] for coin in coins["top_gainers"]] == ["pepe", "bonk"]
    assert [coin["id"] for coin in coins["top_losers"]] == ["dogecoin"]
    assert coins["flagged"][0]["flags"] == ["Bundled launch"]
    assert coins["calls"] == []


def test_young_pool_uses_a_full_shorter_window_and_displays_liquidity():
    from runner_web.memecoins import _quote_display

    quote = {
        "id": "coin-a",
        "symbol": "A",
        "price": 1,
        "volume_24h": 100000,
        "market_cap": None,
        "pool_address": "pool-a",
        "liquidity_usd": 25000,
        "observed_at": NOW.isoformat(),
        "pool_created_at": (NOW - timedelta(hours=2)).isoformat(),
        "change_24h": 500,
        "change_h6": 300,
        "change_h1": 4,
    }
    row = dash._coin(_quote_display(quote, NOW.isoformat(), NOW))
    assert row["pool_age_seconds"] == 7200
    assert row["change_24h_pct"] is None and row["change_24h_basis"] is None
    assert row["change_window"] == "1h" and row["change_window_pct"] == 4
    assert row["liquidity_usd"] == 25000


def test_a_low_activity_pool_cannot_publish_zero_as_a_flat_move():
    from runner_web.memecoins import _quote_display

    quote = {
        "id": "coin-a",
        "symbol": "A",
        "price": 0.000003388,
        "volume_24h": 3.38,
        "market_cap": None,
        "pool_address": "pool-a",
        "liquidity_usd": 4980,
        "observed_at": NOW.isoformat(),
        "pool_created_at": (NOW - timedelta(days=2)).isoformat(),
        "change_24h": 0,
    }
    row = dash._coin(_quote_display(quote, NOW.isoformat(), NOW))
    assert row["trade_sampling_status"] == "insufficient_trades"
    assert row["change_24h_pct"] is None
    active = {**quote, "volume_24h": 5000, "buys_24h": 12, "sells_24h": 8}
    row = dash._coin(_quote_display(active, NOW.isoformat(), NOW))
    assert row["trade_sampling_status"] == "flat"
    assert row["change_24h_pct"] == 0


def test_a_disabled_memecoin_feed_says_so(monkeypatch):
    monkeypatch.setenv("MEMECOINS_ENABLED", "false")

    coins = dash.memecoins_now(at=NOW)

    assert coins["status"] == "disabled"
    assert coins["most_traded"] == []


def test_expand_finds_a_coin_by_address_and_never_by_its_creator_set_name(monkeypatch):
    import json

    monkeypatch.setenv("MEMECOINS_ENABLED", "true")
    _seed_coins(("pepe", 31.5, 500.0), ("copycat", 2.0, 100.0))
    real = "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"
    copy = "DezXAZuKq8vGmRQCZ3tYkLpWbNe5Hs7Dr2FjAoPcpump"
    with connection() as database:
        saved = database.execute(
            "SELECT value FROM worker_state WHERE key='memecoins_snapshot'"
        ).fetchone()
        snapshot = json.loads(saved["value"])
        for row, address in zip(snapshot["rows"], (real, copy), strict=True):
            row.update(token_address=address, claimed_symbol="BONK", claimed_name="Bonk")
        database.execute(
            "UPDATE worker_state SET value=? WHERE key='memecoins_snapshot'",
            (json.dumps(snapshot),),
        )

    found = dash.dash_expand("coin:" + real)
    assert found["id"] == "pepe"
    assert found["contract_address"] == real
    assert found["symbol"] == real[:6] + "…" + real[-6:]
    assert found["creator_set_name_unverified"] == "BONK"

    by_name = dash.dash_expand("coin:$BONK")
    assert by_name["known"] is False
    assert [row["contract_address"] for row in by_name["same_name_candidates"]] == [real, copy]
    assert "contract address" in by_name["note"]
    assert dash.dash_expand("coin:" + real.lower())["known"] is False
    assert dash.dash_expand("coin:nope")["known"] is False
    # An unknown address is queued for the next cycle, as a board search would.
    unknown = "GQgpzXBbJsqeMuTtNdBpbnicyTQ6dRgSaoKeaNipump"
    looked = dash.dash_expand("coin:" + unknown)
    assert looked["known"] is False and looked["requested"] is True
    assert "Queued" in looked["note"]
    with connection() as database:
        queue = database.execute(
            "SELECT value FROM worker_state WHERE key='memecoin_searched'"
        ).fetchone()
    assert unknown in json.loads(queue["value"])
    assert "requested" not in dash.dash_expand("coin:nope")
    assert set(dash.dash_expand("sports")) >= {"live", "up_next", "finals"}
    assert "sports" in dash.dash_world(at=NOW) and "memecoins" in dash.dash_world(at=NOW)


def test_a_reopen_wakes_dash_even_when_the_halt_itself_is_old_news():
    # Halted at 09:00 ET, reopened at 10:30 ET. NOW is 11:00 ET, so only the
    # reopen falls in the last hour.
    _seed_halts(_halt_item("WZRD", "09:00:00", "T1", "10:30:00"))

    changes = dash.recent_changes(at=NOW)

    assert changes["events"] == 0
    assert changes["reopened_halts"] == 1
    assert changes["any"] is True


def test_a_scheduled_reopen_does_not_wake_dash_early():
    _seed_halts(_halt_item("WZRD", "09:00:00", "T1", "11:30:00"))

    changes = dash.recent_changes(at=NOW)

    assert changes["reopened_halts"] == 0
    assert changes["any"] is False


def test_a_desk_note_cut_off_by_the_token_cap_keeps_only_whole_sentences(monkeypatch):
    from runner_web import main as web_main

    cut = "NCPL flying 246 percent on a fresh 8-K. One memecoin, PvgENd3WRfbuuEsMTj"
    monkeypatch.setattr(web_main, "dash_expand", lambda node: {"known": True, "price": 2})

    def completion(text, finish):
        def generate(body):
            if not any(message["role"] == "tool" for message in body["messages"]):
                return {
                    "choices": [
                        {
                            "message": {
                                "tool_calls": [
                                    {
                                        "id": "lookup",
                                        "type": "function",
                                        "function": {
                                            "name": "expand",
                                            "arguments": '{"node":"ticker:NCPL"}',
                                        },
                                    }
                                ]
                            }
                        }
                    ]
                }
            return {"choices": [{"message": {"content": text}, "finish_reason": finish}]}

        return generate

    monkeypatch.setattr(web_main, "_telegram_chat_completion", completion(cut, "length"))
    assert web_main._generate_desk_note({})["text"] == "NCPL flying 246 percent on a fresh 8-K."
    monkeypatch.setattr(web_main, "_telegram_chat_completion", completion("Up 21.", "length"))
    assert web_main._generate_desk_note({})["action"] == "hold"
    monkeypatch.setattr(web_main, "_telegram_chat_completion", completion(cut, "stop"))
    assert web_main._generate_desk_note({})["text"] == cut


def test_a_retried_update_does_not_comment_or_pay_twice():
    dash.dash_wallet(at=NOW)

    def run():
        return dash.dash_comment("MSGM", "hiss.", at=NOW)

    first = dash.dash_once(77, "comment_on_ticker", "$msgm", run)
    again = dash.dash_once(77, "comment_on_ticker", "MSGM", run)

    assert first["ok"] is True
    assert again["comment_id"] == first["comment_id"]
    assert again["already_done"] is True
    with connection() as database:
        comments = database.execute("SELECT COUNT(*) FROM ticker_comments").fetchone()[0]
        balance = database.execute(
            "SELECT balance FROM flash_wallets WHERE user_id=?", (dash.DASH_USER_ID,)
        ).fetchone()[0]
    assert comments == 1
    assert balance == 90


def test_a_refusal_is_not_remembered_and_another_update_acts_again():
    outcomes = [
        {"ok": False, "reason": "no_fresh_price"},
        {"ok": True, "n": 1},
        {"ok": True, "n": 2},
    ]

    assert dash.dash_once(5, "make_call", "AAA", lambda: outcomes.pop(0))["ok"] is False
    assert dash.dash_once(5, "make_call", "AAA", lambda: outcomes.pop(0))["n"] == 1
    assert dash.dash_once(6, "make_call", "AAA", lambda: outcomes.pop(0))["n"] == 2


def test_dash_model_defaults_to_glm_flash_and_can_be_overridden(monkeypatch):
    from runner_web import main as web_main

    monkeypatch.delenv("DASH_MODEL", raising=False)
    assert web_main._dash_model() == "z-ai/glm-5.3-flash"
    monkeypatch.setenv("DASH_MODEL", "  vendor/other-model ")
    assert web_main._dash_model() == "vendor/other-model"
    monkeypatch.setenv("DASH_MODEL", "  ")
    assert web_main._dash_model() == "z-ai/glm-5.3-flash"


def test_the_desk_note_uses_the_dash_model(monkeypatch):
    from runner_web import main as web_main

    monkeypatch.setenv("DASH_MODEL", "vendor/other-model")
    bodies: list[dict] = []

    def completion(body):
        bodies.append(body)
        return {"choices": [{"message": {"content": "ok."}, "finish_reason": "stop"}]}

    monkeypatch.setattr(web_main, "_telegram_chat_completion", completion)
    web_main._generate_desk_note({"changes": {"any": True}})

    assert bodies[0]["model"] == "vendor/other-model"


def test_the_expand_description_lists_every_node_dash_expand_accepts():
    from runner_web import telegram_chat as chat

    tool = next(t for t in chat.TOOL_SCHEMA if t["name"] == "expand")
    description = tool["description"]

    for node in dash.WORLD_NODES:
        assert node in description
