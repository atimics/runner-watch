"""Dash's account and what he can see.

Dash reads the room in Telegram, but answering "what is going on in the market"
needs him to see the same board everyone else does, and doing anything about it
needs him to be somebody in the system rather than a voice attached to nothing.

He gets a real account for that reason. The machine already plays the daily
Calls game from its own account so its record is comparable to a human's, and
Dash follows the same pattern: one users row, one caller identity, one comment
avatar, one Flash wallet. Everything he does then runs on the same rails as
everyone else, is paid for out of the same daily allowance, and shows up in the
same places, rather than living in a parallel set of tables nobody audits.
"""

from __future__ import annotations

import json
import os
import secrets
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from runner_web.db import connection
from runner_web.flash_wallet import claim_daily_flash
from runner_web.pseudonyms import comment_avatar_profile

DASH_USER_ID = "dash-cheetah"
DASH_HANDLE = "dash"
DASH_DISPLAY_NAME = "Dash"
DASH_AVATAR_NAME = "Swift Amber Cheetah"
DASH_AVATAR_SEED = "d45ha1cheetah7b2e9f04c6183ad5e27"
DASH_AVATAR_ABILITY = "pattern_mapper"
DASH_COMMENT_MODEL = "dash-cheetah"


def _iso(value: datetime | None = None) -> str:
    return (value or datetime.now(UTC)).isoformat()


def dash_avatar() -> dict[str, Any]:
    """Dash's face, fixed rather than rolled.

    Everyone else gets a random avatar on first comment. Dash is a character
    people are meant to recognise, so his seed is pinned and his comments always
    render the same way.
    """

    return comment_avatar_profile(DASH_AVATAR_NAME, DASH_AVATAR_SEED, DASH_AVATAR_ABILITY, level=1)


def ensure_dash_account(database: Any = None) -> dict[str, Any]:
    """Create or return Dash's account, caller identity and avatar."""

    if database is None:
        with connection() as database:
            return ensure_dash_account(database)
    timestamp = _iso()
    database.execute(
        """
        INSERT INTO users(id,username,display_name,status,created_at)
        VALUES(?,?,?,'active',?) ON CONFLICT DO NOTHING
        """,
        (DASH_USER_ID, DASH_HANDLE, DASH_DISPLAY_NAME, timestamp),
    )
    database.execute(
        """
        INSERT INTO caller_identities(
            id,handle,user_id,status,claim_cost_cents,claimed_at
        ) VALUES(?,?,?,'active',0,?) ON CONFLICT DO NOTHING
        """,
        (DASH_USER_ID, DASH_HANDLE, DASH_USER_ID, timestamp),
    )
    database.execute(
        """
        INSERT INTO comment_avatars(user_id,name,seed,ability_id,level,created_at)
        VALUES(?,?,?,?,1,?) ON CONFLICT DO NOTHING
        """,
        (DASH_USER_ID, DASH_AVATAR_NAME, DASH_AVATAR_SEED, DASH_AVATAR_ABILITY, timestamp),
    )
    return {
        "user_id": DASH_USER_ID,
        "handle": DASH_HANDLE,
        "display_name": DASH_DISPLAY_NAME,
        "avatar": dash_avatar(),
    }


def dash_wallet(at: datetime | None = None) -> dict[str, Any]:
    """Dash's balance, claiming the day's allowance if it is still there.

    He is funded the same way a person is: one hundred a day, no more. That is
    what keeps him from commissioning reports all afternoon, and it means an
    inaccurate Dash runs out while an accurate one pays for himself.
    """

    ensure_dash_account()
    wallet, _claimed = claim_daily_flash(DASH_USER_ID, at=at)
    return wallet


def market_now(at: datetime | None = None, *, page: int | None = None) -> dict[str, Any]:
    """What is going on right now, in the terms the board already uses.

    This is assembled from stored scanner output and the frozen session reports
    rather than from anything Dash decides, so when he describes the tape he is
    describing the same thing the site shows.
    """

    from runner_web.main import _public_pulse_data
    from runner_web.market_clock import market_clock
    from runner_web.market_reports import market_reports_overview
    from runner_web.quotes import DASH_QUOTE_MAX_AGE_SECONDS, node_freshness

    current = at or datetime.now(UTC)
    clock = market_clock(current)
    page_size = 50
    board = _public_pulse_data(limit=page_size, offset=((page or 1) - 1) * page_size)
    priced = _stock_board_marks(board.get("rows") or [], current)
    rows = [
        {
            "ticker": row.get("ticker"),
            "company": row.get("company"),
            **row["dash_quote"],
            "relative_volume": row.get("relative_volume"),
            "session_dollar_volume_estimate_usd": row.get("dollar_volume"),
            "liquidity_as_of": row.get("feature_as_of") or row.get("captured_at"),
            "pulse_label": row.get("pulse_label"),
        }
        for row in priced
    ]
    changes = [
        float(row["change_pct"]) for row in rows if isinstance(row.get("change_pct"), (int, float))
    ]
    movers = sorted(
        (row for row in rows if isinstance(row.get("change_pct"), (int, float))),
        key=lambda row: float(row["change_pct"]),
        reverse=True,
    )
    featured = market_reports_overview(current, history_limit=0).get("featured")
    board_freshness = node_freshness(
        board.get("scanner_captured_at", board.get("updated_at")), current
    )
    board_quote_freshness = node_freshness(board.get("updated_at"), current)
    fresh_names = sum(row["quote_freshness"] == "fresh" for row in rows)
    return {
        "session": clock["label"],
        "session_note": clock["data_note"],
        "eastern_now": clock["eastern_now"][11:16] + " ET",
        "next_open": f"{clock['next_label']} at {_eastern(_when(clock['next_at']))}",
        "scanner_active": clock["scanner_active"],
        "generated_at": current.isoformat(),
        "data_state": "stored_session" if not clock["scanner_active"] else "delayed",
        "data_note": (
            "Scanner board is stale. Ticker lookups use a separate quote lane that can be fresh."
            if board_freshness["status"] == "stale"
            else "Saved session board; each row carries its quote time."
            if not clock["scanner_active"]
            else clock["data_note"]
        ),
        "board_freshness": board_freshness,
        "board_quote_freshness": board_quote_freshness,
        "board_size": len(rows),
        "scanner_names": (board.get("stats") or {}).get("runners", len(rows)),
        "priced_names": sum(row["price"] is not None for row in rows),
        "fresh_names": fresh_names,
        "fresh_names_with_settled_change": len(changes),
        "quote_max_age_minutes": DASH_QUOTE_MAX_AGE_SECONDS // 60,
        "next_node": f"board:{(page or 1) + 1}" if board.get("has_more") else None,
        **({"page": page, "rows": rows} if page is not None else {}),
        "green": sum(value > 0 for value in changes),
        "red": sum(value < 0 for value in changes),
        "average_change_pct": round(sum(changes) / len(changes), 2) if changes else None,
        "updated_at": board.get("updated_at"),
        "leaders": [row for row in movers[:5] if row["change_pct"] > 0],
        "laggards": [row for row in reversed(movers[-3:]) if row["change_pct"] < 0],
        "latest_report": (
            {
                "label": featured.get("label"),
                "day": featured.get("report_day"),
                "headline": featured.get("headline"),
                "flash_take": (featured.get("analysis") or {}).get("headline"),
                "record": (featured.get("forecast_record") or {}).get("label"),
            }
            if featured
            else None
        ),
    }


def _stock_board_marks(rows: list[dict[str, Any]], at: datetime) -> list[dict[str, Any]]:
    from runner_web.quotes import dash_quote_fields, scanner_change_basis

    result = []
    with connection() as database:
        for row in rows:
            lane = row.get("mark_source") or "scan"
            basis = scanner_change_basis(database, row["ticker"], row) if lane == "scan" else {}
            quote = dash_quote_fields({**row, **basis}, at=at, lane=lane)
            result.append({**row, "dash_quote": quote})
    return result


def sector_now(sector: str | None = None, at: datetime | None = None) -> dict[str, Any]:
    """The board grouped by sector, or one sector on its own.

    Sectors come from the SIC code SEC publishes per filer, backfilled a little
    at a time. Names that have not been looked up yet are reported as
    unclassified rather than quietly folded into a group they may not belong to.
    """

    from runner_web.main import _public_pulse_data
    from runner_web.sectors import sector_board

    current = at or datetime.now(UTC)
    rows = [
        {
            **row,
            **row["dash_quote"],
        }
        for row in _stock_board_marks(_public_pulse_data(limit=50).get("rows") or [], current)
    ]
    with connection() as database:
        board = sector_board(database, rows)
    if sector:
        wanted = str(sector).strip().lower()
        matched = [group for group in board if wanted in str(group["sector"]).lower()]
        return {
            "asked_for": sector,
            "matched": bool(matched),
            "sectors": matched,
            "available": [group["sector"] for group in board],
        }
    return {"asked_for": None, "matched": bool(board), "sectors": board[:8]}


DAILY_CALL_LIMIT = max(0, int(os.getenv("DASH_DAILY_CALL_LIMIT", "3")))
DAILY_COMMENT_LIMIT = max(0, int(os.getenv("DASH_DAILY_COMMENT_LIMIT", "5")))


def _acted_today(database: Any, kinds: tuple[str, ...], now: datetime) -> int:
    day_start = datetime.combine(now.date(), datetime.min.time(), tzinfo=UTC).isoformat()
    placeholders = ",".join("?" for _ in kinds)
    return int(
        database.execute(
            f"SELECT COUNT(*) FROM flash_transactions "
            f"WHERE user_id=? AND kind IN ({placeholders}) AND created_at>=?",
            (DASH_USER_ID, *kinds, day_start),
        ).fetchone()[0]
    )


def dash_budget(at: datetime | None = None) -> dict[str, Any]:
    """What Dash can still afford and still allowed to do today.

    The wallet alone would let him spend the whole allowance on the first thing
    anybody asked for. These caps spread it across the day so being asked the
    same question ten times does not empty him.
    """

    now = at or datetime.now(UTC)
    wallet = dash_wallet(at=now)
    with connection() as database:
        comments = _acted_today(database, ("comment_generation",), now)
        calls = database.execute(
            "SELECT COUNT(*) FROM community_calls WHERE user_id=? AND entry_at>=?",
            (
                DASH_USER_ID,
                datetime.combine(now.date(), datetime.min.time(), tzinfo=UTC).isoformat(),
            ),
        ).fetchone()[0]
    return {
        "balance": wallet["balance"],
        "comments_today": comments,
        "comments_left": max(0, DAILY_COMMENT_LIMIT - comments),
        "calls_today": int(calls),
        "calls_left": max(0, DAILY_CALL_LIMIT - int(calls)),
        "can_comment": wallet["balance"] >= 10 and comments < DAILY_COMMENT_LIMIT,
        "can_call": int(calls) < DAILY_CALL_LIMIT,
    }


def dash_once(update_id: int | None, tool: str, ticker: str, act: Any) -> dict[str, Any]:
    """Run one mutation once per Telegram update.

    A turn that fails later goes back to pending and runs again. The first run's
    result is stored, so the rerun gets it back instead of posting or paying
    twice. Only a success is stored: a refusal may work on the next try.
    """

    if update_id is None:
        return act()
    symbol = str(ticker).strip().upper().lstrip("$")
    key = (int(update_id), tool, symbol)
    with connection() as database:
        row = database.execute(
            "SELECT result_json FROM dash_turn_mutations WHERE update_id=? AND tool=? AND ticker=?",
            key,
        ).fetchone()
    if row:
        return {**json.loads(row["result_json"]), "already_done": True}
    result = act()
    if result.get("ok"):
        with connection() as database:
            database.execute(
                "INSERT INTO dash_turn_mutations(update_id,tool,ticker,result_json,created_at) "
                "VALUES(?,?,?,?,?) ON CONFLICT DO NOTHING",
                (*key, json.dumps(result, default=str), _iso()),
            )
    return result


def dash_make_call(ticker: str, at: datetime | None = None) -> dict[str, Any]:
    """Open a public Call as Dash, on the same terms as anyone else.

    It goes through the shared mark so he is stamped at the price the site would
    show, and it settles and scores through the ordinary path. His Calls count on
    the caller board because he earns Flash from them like a person does, which
    is the whole reason the record is worth anything.
    """

    from runner_web.calls import active_call_for_user, create_call
    from runner_web.main import _current_call_mark

    now = at or datetime.now(UTC)
    symbol = str(ticker).strip().upper().lstrip("$")
    budget = dash_budget(at=now)
    if not budget["can_call"]:
        return {"ok": False, "reason": "out_of_calls_today", "budget": budget}
    ensure_dash_account()
    if active_call_for_user(DASH_USER_ID, symbol):
        return {"ok": False, "reason": "already_open", "ticker": symbol}
    try:
        mark = _current_call_mark(symbol)
    except Exception as exc:
        return {"ok": False, "reason": "no_fresh_price", "detail": type(exc).__name__}
    call = create_call(
        DASH_USER_ID, symbol, entry_price=mark["price"], entry_at=mark["observed_at"]
    )
    if not call:
        return {"ok": False, "reason": "not_created", "ticker": symbol}
    return {
        "ok": True,
        "ticker": symbol,
        "entry_price": mark["price"],
        "entry_at": mark["observed_at"],
        "price_age_seconds": mark.get("age_seconds"),
        "public_id": call.get("public_id"),
    }


def dash_close_call(ticker: str, at: datetime | None = None) -> dict[str, Any]:
    """Close Dash's open Call on a ticker at the current mark."""

    from runner_web.calls import active_call_for_user, close_call
    from runner_web.main import _current_call_mark

    symbol = str(ticker).strip().upper().lstrip("$")
    ensure_dash_account()
    open_call = active_call_for_user(DASH_USER_ID, symbol)
    if not open_call:
        return {"ok": False, "reason": "nothing_open", "ticker": symbol}
    try:
        mark = _current_call_mark(symbol)
    except Exception as exc:
        return {"ok": False, "reason": "no_fresh_price", "detail": type(exc).__name__}
    closed = close_call(
        DASH_USER_ID,
        str(open_call["public_id"]),
        exit_price=mark["price"],
        exit_at=mark["observed_at"],
    )
    if not closed:
        return {"ok": False, "reason": "already_closed", "ticker": symbol}
    return {
        "ok": True,
        "ticker": symbol,
        "exit_price": mark["price"],
        "return_pct": closed.get("return_pct"),
        "flash_reward": closed.get("flash_reward"),
    }


def dash_open_calls() -> list[dict[str, Any]]:
    """Dash's own open positions, so he can talk about what he is holding."""

    from runner_web.calls import caller_call_rows, calls_from_rows

    rows = [row for row in caller_call_rows(DASH_HANDLE) if row["status"] == "active"]
    return [
        {
            "ticker": call.get("ticker"),
            "entry_price": call.get("entry_price"),
            "entry_at": call.get("entry_at"),
            "return_pct": call.get("return_pct"),
        }
        for call in calls_from_rows(rows)
    ]


def dash_comment(ticker: str, body: str, at: datetime | None = None) -> dict[str, Any]:
    """Post a public comment on a ticker as Dash, paid for out of his allowance.

    It is written into the same table a person's avatar comment goes to, with the
    same AI-avatar authorship label, so a reader can tell who is speaking and the
    comment carries the usual disclosure the rest of the product applies.
    """

    from runner_web.flash_wallet import COMMENT_COST, InsufficientFlashError, spend_flash

    now = at or datetime.now(UTC)
    symbol = str(ticker).strip().upper().lstrip("$")
    text = " ".join(str(body).split())[:240]
    if not symbol or not text:
        return {"ok": False, "reason": "nothing_to_say"}
    budget = dash_budget(at=now)
    if budget["comments_left"] <= 0:
        return {"ok": False, "reason": "out_of_comments_today", "budget": budget}
    ensure_dash_account()
    comment_id = secrets.token_urlsafe(10)
    try:
        with connection() as database:
            spend_flash(
                database,
                DASH_USER_ID,
                COMMENT_COST,
                kind="comment_generation",
                reference_id=comment_id,
            )
            database.execute(
                """
                INSERT INTO ticker_comments(
                    id,ticker,subject_kind,subject_key,user_id,body,status,created_at,
                    source,generation_model
                ) VALUES(?,?,'stock',?,?,?,'public',?,'ai_avatar',?)
                """,
                (
                    comment_id,
                    symbol,
                    symbol,
                    DASH_USER_ID,
                    text,
                    now.isoformat(),
                    DASH_COMMENT_MODEL,
                ),
            )
    except InsufficientFlashError:
        return {"ok": False, "reason": "out_of_flash", "budget": budget}
    return {
        "ok": True,
        "ticker": symbol,
        "comment_id": comment_id,
        "body": text,
        "spent": COMMENT_COST,
    }


def recent_runners(limit: int = 8, at: datetime | None = None) -> dict[str, Any]:
    """Names that entered the board recently, newest first.

    The scanner records a row the first time a ticker appears, which is what the
    alert digest posts from. Dash reads the same record so "what just showed up"
    and what got posted to the channel are the same list. When the scanner is
    off, the note carries the session and the next open instead of an empty
    list.
    """

    from runner_web.market_clock import market_clock

    now = at or datetime.now(UTC)
    since = (now - timedelta(hours=12)).isoformat()
    with connection() as database:
        rows = database.execute(
            """
            SELECT e.ticker,e.entered_at,e.price,
                   (SELECT c.name FROM sec_companies c WHERE c.ticker=e.ticker LIMIT 1) AS company
            FROM pulse_entries e WHERE e.entered_at>?
            ORDER BY e.entered_at DESC LIMIT ?
            """,
            (since, max(1, min(limit, 20))),
        ).fetchall()
    clock = market_clock(now)
    payload = {
        "window_hours": 12,
        "count": len(rows),
        "entries": [
            {
                "ticker": str(row["ticker"]),
                "company": row["company"],
                "entered_at": row["entered_at"],
                "price_on_entry": row["price"],
            }
            for row in rows
        ],
    }
    if not rows and not clock["scanner_active"]:
        payload["note"] = (
            f"The scanner is not live: {clock['label']}. "
            f"{clock['next_label']} at {clock['next_at'][11:16]} ET."
        )
    return payload


def community_now(limit: int = 8) -> dict[str, Any]:
    """Where people are actually putting their names, not just where price moved.

    Calls and comments are the part of the board that is human rather than
    scanned, so this is how Dash can tell the room what it is itself paying
    attention to instead of only what the tape did.
    """

    with connection() as database:
        calls = database.execute(
            """
            SELECT ticker,COUNT(*) AS total,
                   SUM(CASE WHEN status='active' THEN 1 ELSE 0 END) AS open_calls,
                   COUNT(DISTINCT user_id) AS callers
            FROM community_calls GROUP BY ticker ORDER BY total DESC LIMIT ?
            """,
            (max(1, min(limit, 20)),),
        ).fetchall()
        comments = database.execute(
            """
            SELECT subject_key AS ticker,COUNT(*) AS total
            FROM ticker_comments
            WHERE subject_kind='stock' AND status='public'
            GROUP BY subject_key ORDER BY total DESC LIMIT ?
            """,
            (max(1, min(limit, 20)),),
        ).fetchall()
    return {
        "most_called": [
            {
                "ticker": str(row["ticker"]),
                "calls": int(row["total"] or 0),
                "open_calls": int(row["open_calls"] or 0),
                "callers": int(row["callers"] or 0),
            }
            for row in calls
        ],
        "most_discussed": [
            {"ticker": str(row["ticker"]), "comments": int(row["total"] or 0)} for row in comments
        ],
    }


def session_report(which: str | None = None) -> dict[str, Any]:
    """The frozen pre-market or post-market report, as the site shows it.

    These are the two moments the product commits to something in writing: the
    watch board and Flash's targets before the open, and the same board with the
    win-loss after the close. Dash quotes them rather than recomputing, so what
    he says in the room matches the page someone can go and read.
    """

    from runner_web.market_reports import market_reports_overview

    wanted = str(which or "").strip().lower()
    overview = market_reports_overview(history_limit=0)
    latest = overview.get("latest") or {}
    if wanted.startswith("pre"):
        report = latest.get("pre_market")
    elif wanted.startswith("post"):
        report = latest.get("post_market")
    else:
        report = overview.get("featured")
    if not report:
        return {"found": False, "asked_for": which, "note": "No session report is frozen yet."}
    analysis = report.get("analysis") or {}
    record = report.get("forecast_record") or {}
    return {
        "found": True,
        "label": report.get("label"),
        "day": report.get("report_day"),
        "as_of": report.get("as_of_label"),
        "headline": report.get("headline"),
        "summary": report.get("summary"),
        "flash_take": analysis.get("headline"),
        "flash_points": list(analysis.get("points") or [])[:3],
        "target_record": record.get("label"),
        "hit_rate": record.get("win_rate"),
        "board": [
            {
                "ticker": leader.get("ticker"),
                "change_pct": leader.get("change_pct"),
                "relative_volume": leader.get("relative_volume"),
                "target": (leader.get("eod_forecast") or {}).get("target_price"),
                "result": (leader.get("eod_forecast") or {}).get("status"),
                "session_return_pct": leader.get("session_return_pct"),
            }
            for leader in (report.get("leaders") or [])[:6]
        ],
        "desk_comments": [
            {"who": comment.get("name"), "said": comment.get("body")}
            for comment in (report.get("desk_comments") or [])[:3]
        ],
    }


# ---------------------------------------------------------------------------
# The world Dash observes and acts on.
#
# The chat used to hand him a menu of getter tools and ask which one to call.
# Instead he gets one snapshot of the market, the room and his own book, and the
# only read verb is `expand`: drill into one node of the world he already has.
# Actions (reply, react, call, comment) write back through the ordinary rails,
# so continuity lives in the world rather than in the prompt.
# ---------------------------------------------------------------------------

WORLD_NODES = (
    "board",
    "board:<page>",
    "macro",
    "macro:rates",
    "macro:inflation",
    "macro:credit",
    "macro:breadth",
    "runners",
    "events",
    "halts",
    "community",
    "sector:<name>",
    "sports",
    "sports:<league>",
    "memecoins",
    "coin:<contract address or id>",
    "solana:<address>",
    "wallet:<address>",
    "report:pre",
    "report:post",
    "ticker:<SYM>",
)


def recent_events(limit: int = 6, at: datetime | None = None) -> list[dict[str, Any]]:
    """Halts, coverage and social spikes from the last six hours, newest first."""

    from runner_web.nasdaq_halts import latest_halt_versions

    current = at or datetime.now(UTC)
    cutoff = (current - timedelta(hours=6)).isoformat()
    with connection() as database:
        rows = database.execute(
            """
            SELECT source,feed,event_id,version,ticker,event_type,status,event_at,
                   source_url,payload_json,first_collected_at,last_collected_at
            FROM public_market_events
            WHERE event_at>?
              AND event_type IN ('trading_halt','news_article','social_spike')
            ORDER BY event_at DESC,last_collected_at DESC LIMIT 200
            """,
            (cutoff,),
        ).fetchall()
    events = []
    for row in latest_halt_versions([dict(row) for row in rows]):
        if row["event_type"] == "trading_halt" and row["status"] == "resume_announced":
            continue
        payload = _payload(row["payload_json"])
        event_type = str(row["event_type"] or "event")
        ticker = str(row["ticker"] or "").upper()
        if event_type == "trading_halt":
            kind = f"Trading halt · {row['status']}" if row["status"] else "Trading halt"
            reason = halt_reason(payload.get("reason_code"))
            if reason:
                kind = f"{kind} · {reason}"
            headline = str(payload.get("issue_name") or f"${ticker} halted")
        elif event_type == "news_article":
            kind = "News"
            headline = str(payload.get("title") or "New company coverage")
        else:
            kind = f"{payload.get('network_label') or 'Social'} spike"
            headline = f"{payload.get('mention_count') or 0} mentions"
        events.append(
            {
                "kind": kind,
                "ticker": ticker,
                "headline": headline,
                "event_at": row["event_at"],
                "source": row["source"],
                "url": row["source_url"],
            }
        )
    return events[: max(1, min(int(limit), 20))]


EASTERN = ZoneInfo("America/New_York")

# Nasdaq's halt reason codes, in the words a person would use. An unknown code is
# passed through as-is rather than guessed at.
HALT_REASONS = {
    "T1": "news pending",
    "T2": "news released",
    "T3": "news and resumption times",
    "T5": "single-stock trading pause",
    "T6": "extraordinary market activity",
    "T8": "ETF halt",
    "T12": "Nasdaq asked the company for more information",
    "H4": "not in compliance with listing rules",
    "H9": "not current in its filings",
    "H10": "SEC trading suspension",
    "H11": "regulatory concern",
    "O1": "operations halt",
    "IPO1": "IPO not yet trading",
    "M": "volatility pause",
    "M1": "corporate action",
    "M2": "quotation not available",
    "LUDP": "volatility pause (limit up / limit down)",
    "LUDS": "volatility pause (straddle)",
    "MWC1": "market-wide circuit breaker, level 1",
    "MWC2": "market-wide circuit breaker, level 2",
    "MWC3": "market-wide circuit breaker, level 3",
    "MWC0": "market-wide circuit breaker carried over",
    "D": "security deleted",
}


def _payload(value: Any) -> dict[str, Any]:
    """market_events stores its payload as JSON text."""

    if isinstance(value, dict):
        return value
    try:
        parsed = json.loads(value or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _when(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value or ""))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _eastern(value: datetime | None) -> str | None:
    return value.astimezone(EASTERN).strftime("%H:%M ET") if value else None


def halt_reason(code: Any) -> str | None:
    key = str(code or "").strip().upper()
    if not key:
        return None
    return HALT_REASONS.get(key, key)


def _pct(value: float | None, base: float | None) -> float | None:
    if value is None or not base:
        return None
    return round((value / base - 1) * 100, 2)


def _after_reopen(
    bars: list[dict[str, Any]], halted_at: datetime, resumed_at: datetime | None
) -> dict[str, Any] | None:
    """How the stock traded once it reopened, from the saved 5 minute bars.

    The reference is the last close before the halt. Nothing is returned when
    the stock has not reopened or no bar has landed since, so Dash says he has
    not seen it rather than inventing a move.
    """

    if resumed_at is None:
        return None
    before = [bar for bar in bars if bar["at"] < halted_at]
    after = [bar for bar in bars if bar["at"] >= resumed_at]
    if not after:
        return None
    reference = before[-1]["close"] if before else None
    first = after[0]["open"] if after[0]["open"] is not None else after[0]["close"]
    highs = [bar["high"] for bar in after if bar["high"] is not None]
    lows = [bar["low"] for bar in after if bar["low"] is not None]
    last = after[-1]["close"]
    return {
        "before_halt": reference,
        "reopen": first,
        "high": max(highs) if highs else None,
        "low": min(lows) if lows else None,
        "last": last,
        "reopen_vs_before_pct": _pct(first, reference),
        "last_vs_before_pct": _pct(last, reference),
        "last_vs_reopen_pct": _pct(last, first),
        "bars": len(after),
        "as_of": _eastern(after[-1]["at"]),
        "reopen_observed_at": after[0]["at"].isoformat(),
        "last_observed_at": after[-1]["at"].isoformat(),
    }


def recent_halts(limit: int = 8, at: datetime | None = None) -> list[dict[str, Any]]:
    """Seven calendar days of halts, plus older unresolved/scheduled events.

    Source event time and collection time have separate fields. An old halt
    without a source resume remains unresolved, even if it leaves the feed.
    Latest versions and first sightings are selected before the history limit.
    """

    from runner_web.nasdaq_halts import latest_halt_versions

    current = (at or datetime.now(UTC)).astimezone(UTC)
    local_start = current.astimezone(EASTERN).replace(hour=0, minute=0, second=0, microsecond=0)
    day_start = local_start.astimezone(UTC)
    history_start = (local_start - timedelta(days=6)).astimezone(UTC)
    with connection() as database:
        # Ingestion writes valid JSON on both backends. SQLite also tolerates
        # a malformed legacy payload as an unresolved event.
        resume_time = (
            "payload_json::jsonb ->> 'trade_resume_at'"
            if database.backend == "postgres"
            else "CASE WHEN json_valid(payload_json) "
            "THEN json_extract(payload_json,'$.trade_resume_at') END"
        )
        rows = database.execute(
            f"""
            WITH versions AS (
                SELECT source,ticker,event_type,status,event_at,published_at,source_url,
                       payload_json,first_collected_at,last_collected_at,
                       MIN(first_collected_at) OVER (
                           PARTITION BY source,ticker,event_at
                       ) AS first_seen_at,
                       ROW_NUMBER() OVER (
                           PARTITION BY source,ticker,event_at
                           ORDER BY last_collected_at DESC,first_collected_at DESC
                       ) AS version_rank
                FROM public_market_events
                WHERE event_type='trading_halt' AND event_at<=?
            ), current_halts AS (
                SELECT *,{resume_time} AS resume_at FROM versions WHERE version_rank=1
            )
            SELECT * FROM current_halts
            WHERE event_at>=? OR resume_at IS NULL OR resume_at>=?
            ORDER BY CASE WHEN resume_at IS NULL OR resume_at>? THEN 0 ELSE 1 END,
                     event_at DESC,last_collected_at DESC
            LIMIT 200
            """,
            (
                current.isoformat(),
                history_start.isoformat(),
                history_start.isoformat(),
                current.isoformat(),
            ),
        ).fetchall()
        by_ticker: dict[str, list[dict[str, Any]]] = {}
        for row in latest_halt_versions([dict(row) for row in rows]):
            ticker = str(row["ticker"] or "").upper()
            halted_at = _when(row["event_at"])
            if not ticker or halted_at is None:
                continue
            payload = _payload(row["payload_json"])
            by_ticker.setdefault(ticker, []).append(
                {
                    "halted_at": halted_at,
                    "resumed_at": _when(payload.get("trade_resume_at")),
                    "reason_code": str(payload.get("reason_code") or "") or None,
                    "issue_name": payload.get("issue_name"),
                    "pause_price": payload.get("pause_threshold_price"),
                    "source": row["source"],
                    "source_url": row["source_url"],
                    "source_published_at": row["published_at"],
                    "first_seen_at": row["first_seen_at"],
                    "last_seen_at": row["last_collected_at"],
                }
            )
        if not by_ticker:
            return []
        by_ticker = dict(
            sorted(
                by_ticker.items(),
                key=lambda item: (
                    any(
                        halt["resumed_at"] is None or halt["resumed_at"] > current
                        for halt in item[1]
                    ),
                    item[1][0]["halted_at"],
                ),
                reverse=True,
            )[: max(1, min(int(limit), 20))]
        )
        symbols = tuple(by_ticker)
        placeholders = ",".join("?" for _ in symbols)
        earliest = min(halt["halted_at"] for halts in by_ticker.values() for halt in halts)
        actions = database.execute(
            f"""
            SELECT ticker,event_type,event_at,source,source_url,payload_json
            FROM public_market_events
            WHERE ticker IN ({placeholders})
              AND event_type IN ('reverse_split','reverse_split_disclosure',
                                 'corporate_action','security_action')
              AND event_at BETWEEN ? AND ?
            ORDER BY event_at DESC,last_collected_at DESC LIMIT 200
            """,
            (*symbols, (earliest - timedelta(days=3)).isoformat(), current.isoformat()),
        ).fetchall()
        # An unresolved halt can be months old. Price history stays within the
        # seven-day display window, with at most 20 tickers and 42,000 bars.
        tickers = [
            ticker
            for ticker, halts in by_ticker.items()
            if any(halt["resumed_at"] and halt["resumed_at"] <= current for halt in halts)
        ]
        bar_rows = []
        if tickers:
            placeholders = ",".join("?" for _ in tickers)
            bar_rows = database.execute(
                f"""
                SELECT ticker,bar_time,open,high,low,close FROM market_bars
                WHERE source='yahoo' AND interval='5m' AND ticker IN ({placeholders})
                  AND bar_time>=? AND bar_time<=? AND close IS NOT NULL
                ORDER BY bar_time DESC LIMIT 42000
                """,
                (
                    *tickers,
                    (history_start - timedelta(minutes=30)).isoformat(),
                    current.isoformat(),
                ),
            ).fetchall()
    bars: dict[str, list[dict[str, Any]]] = {}
    for row in reversed(bar_rows):
        moment = _when(row["bar_time"])
        if moment is None:
            continue
        bars.setdefault(str(row["ticker"]).upper(), []).append(
            {
                "at": moment,
                "open": row["open"],
                "high": row["high"],
                "low": row["low"],
                "close": row["close"],
            }
        )

    entries = []
    for ticker, halts in by_ticker.items():
        described = []
        for halt in halts:
            resumed_at = halt["resumed_at"]
            linked_actions = {}
            for action in actions:
                action_at = _when(action["event_at"])
                if (
                    action["ticker"] != ticker
                    or action_at is None
                    or not (
                        halt["halted_at"] - timedelta(days=3)
                        <= action_at
                        <= min(
                            halt["halted_at"] + timedelta(days=7),
                            resumed_at + timedelta(days=1) if resumed_at else current,
                        )
                    )
                ):
                    continue
                payload = _payload(action["payload_json"])
                linked_actions.setdefault(
                    (action["event_type"], action["event_at"]),
                    {
                        "kind": payload.get("action_type") or action["event_type"],
                        "effective_date": payload.get("effective_date"),
                        "event_at": action["event_at"],
                        "split_ratio": payload.get("split_ratio"),
                        "source": action["source"],
                        "source_url": action["source_url"],
                    },
                )
            carried_over = halt["halted_at"] < day_start
            if resumed_at is None:
                resolution = "unresolved"
                state = "resolution unknown, no resume recorded"
            elif resumed_at > current:
                resolution = "scheduled"
                state = "resume scheduled"
            else:
                resolution = "resumed"
                state = "reopened"
            described.append(
                {
                    "halted_at": _eastern(halt["halted_at"]),
                    "source_halted_at": halt["halted_at"].isoformat(),
                    "source_published_at": halt["source_published_at"],
                    "first_seen_at": halt["first_seen_at"],
                    "last_seen_at": halt["last_seen_at"],
                    "source": halt["source"],
                    "source_url": halt["source_url"],
                    "carried_over": carried_over,
                    "reason": halt_reason(halt["reason_code"]),
                    "reason_code": halt["reason_code"],
                    "state": state,
                    "resumes_at": _eastern(resumed_at),
                    "resolution": {
                        "status": resolution,
                        "resume_at": resumed_at.isoformat() if resumed_at else None,
                        "feed_gap": resumed_at is None,
                        "evidence": (
                            "source_trade_resume_time" if resumed_at else "no_source_resume"
                        ),
                    },
                    "corporate_actions": list(linked_actions.values())[:3],
                    "minutes_halted": (
                        None
                        if resumed_at is None
                        else round(
                            (
                                min(resumed_at or current, current) - halt["halted_at"]
                            ).total_seconds()
                            / 60
                        )
                    ),
                    "minutes_since_halt": round((current - halt["halted_at"]).total_seconds() / 60),
                    "pause_price": halt["pause_price"],
                    "after_reopen": _after_reopen(
                        bars.get(ticker, []),
                        halt["halted_at"],
                        resumed_at if state == "reopened" else None,
                    ),
                }
            )
        first = halts[-1]["halted_at"]
        latest = halts[0]["halted_at"]
        entries.append(
            {
                "ticker": ticker,
                "name": halts[0]["issue_name"],
                "halts_today": sum(halt["halted_at"] >= day_start for halt in halts),
                "carried_over_count": sum(halt["halted_at"] < day_start for halt in halts),
                "span_minutes": round((latest - first).total_seconds() / 60),
                "halts": described,
            }
        )
    return entries


def halt_context(limit: int = 8, at: datetime | None = None) -> dict[str, Any]:
    """Describe the date window alongside the stored halt results."""

    from runner_web.market_clock import market_clock

    current = at or datetime.now(UTC)
    start = current.astimezone(EASTERN).replace(hour=0, minute=0, second=0, microsecond=0)
    history_start = start - timedelta(days=6)
    entries = recent_halts(limit=limit, at=current)
    return {
        "items": entries,
        "ticker_count": len(entries),
        "halts_today": sum(entry["halts_today"] for entry in entries),
        "carried_over_count": sum(entry["carried_over_count"] for entry in entries),
        "unresolved_count": sum(
            halt["resolution"]["status"] == "unresolved"
            for entry in entries
            for halt in entry["halts"]
        ),
        "resolved_count": sum(
            halt["resolution"]["status"] == "resumed"
            for entry in entries
            for halt in entry["halts"]
        ),
        "scheduled_count": sum(
            halt["resolution"]["status"] == "scheduled"
            for entry in entries
            for halt in entry["halts"]
        ),
        "today_start": start.isoformat(),
        "window_start": history_start.isoformat(),
        "window_end": current.astimezone(EASTERN).isoformat(),
        "history_calendar_days": 7,
        "session": market_clock(current)["label"],
        "scope": (
            "Seven Eastern calendar days of starts/resumes plus older unresolved/scheduled halts"
        ),
        "coverage": "stored_events_only",
        "counts_scope": "displayed_items",
        "history_limit": 200,
        "ticker_limit": max(1, min(int(limit), 20)),
        "resolution_policy": "A missing feed entry is not a recorded resume",
    }


def _eastern_time(value: Any) -> str | None:
    moment = _when(value)
    return moment.astimezone(EASTERN).strftime("%a %H:%M ET") if moment else None


def _game_outcome(row: dict[str, Any], selection: str) -> str | None:
    home, away = row.get("home_score"), row.get("away_score")
    if (
        not row.get("completed")
        or home is None
        or away is None
        or selection not in {"home", "away"}
    ):
        return None
    if not (home or away):
        return None
    if home == away:
        return "push"
    return "win" if (home > away) == (selection == "home") else "loss"


DASH_SPORTS_PREDICTION = """
SELECT p.id FROM sports_predictions p
WHERE p.event_id=e.id AND p.observed_at<=e.start_time AND p.observed_at<=?
ORDER BY p.observed_at DESC,p.id DESC LIMIT 1
"""
DASH_SPORTS_LINE = """
SELECT o.id FROM sports_odds_snapshots o
WHERE o.event_id=e.id AND o.observed_at<=e.start_time AND o.observed_at<={cutoff}
  AND o.home_odds<>0 AND o.away_odds<>0
ORDER BY o.observed_at DESC,o.id DESC LIMIT 1
"""


def _game(row: dict[str, Any]) -> dict[str, Any]:
    from runner_web.sports import decision_quote_current, no_vig_probabilities

    away = str(row["away_abbreviation"] or row["away_team_name"])
    home = str(row["home_abbreviation"] or row["home_team_name"])
    game: dict[str, Any] = {
        "id": row["id"],
        "league": str(row["league"]).upper(),
        "matchup": f"{away} at {home}",
        "away": {"name": row["away_team_name"], "record": row["away_record"]},
        "home": {"name": row["home_team_name"], "record": row["home_record"]},
        "starts_at": _eastern_time(row["start_time"]),
        "status": row["status_detail"],
        "market_line": {"status": "unavailable"},
    }
    latest_line = None
    if row["line_as_of"]:
        market_home, market_away = no_vig_probabilities(row["home_odds"], row["away_odds"])
        latest_line = {
            "status": "available",
            "basis": "latest pregame context",
            "provider": row["line_provider"],
            "sportsbook": row["sportsbook"],
            "observed_at": row["line_as_of"],
            "source_as_of": row.get("line_source_as_of") or row["line_as_of"],
            "home_odds": row["home_odds"],
            "away_odds": row["away_odds"],
            "home_win_pct_no_vig": round(market_home * 100, 1),
            "away_win_pct_no_vig": round(market_away * 100, 1),
        }
        game["market_line"] = latest_line
    reference = None
    if receipt := _payload(row.get("decision_receipt_json")):
        reference = receipt.get("reference")
        if reference and not decision_quote_current(
            row["prediction_as_of"], reference["source_as_of"]
        ):
            reference = None
        offer = receipt.get("offer")
        if not reference or (
            offer and not decision_quote_current(row["prediction_as_of"], offer["source_as_of"])
        ):
            offer = None
        game["decision"] = {
            "id": row["prediction_id"],
            "model_version": row["model_version"],
            "published_at": row["prediction_as_of"],
            "rule_version": receipt["rule_version"],
            "price_status": receipt["price_status"]
            if offer or receipt["price_status"] != "priced"
            else "stale_reference_or_offer",
            "bookmaker_offer": offer,
        }
        game["market_line"] = {"status": "unavailable", "basis": "at model publication"}
        if reference:
            game["market_line"].update(
                reference,
                status="available",
                home_win_pct_no_vig=round(reference["home_probability"] * 100, 1),
                away_win_pct_no_vig=round((1 - reference["home_probability"]) * 100, 1),
            )
        if latest_line and (
            not reference
            or row["line_id"] != reference["snapshot_id"]
            or row["line_source_as_of"] != reference["source_as_of"]
        ):
            game["latest_market_line"] = latest_line
    if row["status"] != "pre" and row["away_score"] is not None and row["home_score"] is not None:
        game["score"] = f"{away} {row['away_score']:g}, {home} {row['home_score']:g}"
    if row["prediction_as_of"]:
        side = str(row["selection"])
        model = {
            "home_win_pct": round(float(row["home_probability"]) * 100, 1),
            "signal": row["signal"],
            "lean": row[f"{side}_team_name"] if side in {"home", "away"} else "pass",
            "observed_at": row["prediction_as_of"],
        }
        if not reference and row["home_market_probability"] is not None:
            model["market_basis_status"] = "comparison as of publication unavailable"
            model.update(signal="pass", lean="pass")
            side = "pass"
        elif reference and (probability := reference.get("home_probability")) is not None:
            model["market_home_win_pct"] = round(float(probability) * 100, 1)
            model["market_disagreement_home_pp"] = round(
                (float(row["home_probability"]) - float(probability)) * 100, 1
            )
        if row["edge"] is not None and "market_basis_status" not in model:
            model["edge_pct"] = round(float(row["edge"]) * 100, 1)
        if result := _game_outcome(row, side):
            model["result"] = result
        game["model"] = model
    return game


def _forecast_scores(rows: list[tuple[float, float | None, int]]) -> dict[str, Any]:
    n = len(rows)
    paired = [(p, market, outcome) for p, market, outcome in rows if market is not None]
    bands = defaultdict(list)
    for p, market, outcome in paired:
        bands[min(9, int(p * 10))].append((p, market, outcome))

    def brier(sample, column):
        return (
            round(sum((row[column] - row[-1]) ** 2 for row in sample) / len(sample), 4)
            if sample
            else None
        )

    return {
        "games": n,
        "accuracy_pct": round(100 * sum((p >= 0.5) == outcome for p, _, outcome in rows) / n, 1)
        if n
        else None,
        "brier": brier(rows, 0),
        "paired_games": len(paired),
        "paired_model_brier": brier(paired, 0),
        "paired_market_brier": brier(paired, 1),
        "calibration": [
            {
                "home_probability_band_pct": [10 * band, 10 * (band + 1)],
                "games": len(sample),
                "model_home_pct": round(100 * sum(row[0] for row in sample) / len(sample), 1),
                "market_home_pct": round(100 * sum(row[1] for row in sample) / len(sample), 1),
                "actual_home_pct": round(100 * sum(row[-1] for row in sample) / len(sample), 1),
            }
            for band, sample in sorted(bands.items())
        ],
    }


def _sports_lean_record(database: Any, current: datetime, league: str | None) -> dict[str, Any]:
    from runner_web.odds_api import CONSENSUS_SPORTSBOOK
    from runner_web.sports import (
        HISTORY_TARGET_DAYS,
        MINIMUM_MODEL_ROI_GAMES,
        _american_profit,
        decision_quote_current,
        model_roi,
        no_vig_probabilities,
    )

    cutoff = (current - timedelta(days=HISTORY_TARGET_DAYS)).isoformat()
    rows = database.execute(
        f"""
        SELECT e.completed,e.home_score,e.away_score,e.league,p.selection,p.signal,p.model_version,
               p.home_probability,p.home_market_probability,p.decision_receipt_json,p.observed_at,
               o.home_odds,o.away_odds,o.sportsbook
        FROM sports_events e
        JOIN sports_predictions p ON p.id=({DASH_SPORTS_PREDICTION})
        LEFT JOIN sports_odds_snapshots o ON p.decision_receipt_json IS NULL AND o.id=(
            {DASH_SPORTS_LINE.format(cutoff="p.observed_at")}
        )
        WHERE e.start_time>=? AND e.start_time<=? AND e.completed=1
            AND e.status='post' AND e.season_type NOT IN ('preseason','pre-season')
            {"AND e.league=?" if league else ""}
        """,
        (current.isoformat(), cutoff, current.isoformat(), *((league,) if league else ())),
    ).fetchall()

    directional = Counter()
    portfolio = Counter()
    excluded = Counter()
    legacy_priced = legacy_paired = frozen_paired_leans = 0
    units = 0.0
    forecasts: list[tuple[float, float | None, int]] = []
    cohorts = defaultdict(list)
    for row in rows:
        side = row["selection"]
        outcome = _game_outcome(dict(row), "home")
        if outcome is None:
            excluded["missing_final"] += 1
            continue
        receipt = _payload(row["decision_receipt_json"])
        reference = receipt.get("reference") or {}
        valid_reference = decision_quote_current(row["observed_at"], reference.get("source_as_of"))
        if reference and not valid_reference:
            excluded["stale_market_reference"] += 1
            side = "pass"
            reference = {}
        market = reference.get("home_probability")
        if outcome == "push":
            excluded["ties_from_probability_scores"] += 1
        else:
            forecast = (row["home_probability"], market, int(outcome == "win"))
            forecasts.append(forecast)
            cohorts[(row["league"], row["model_version"])].append(forecast)

        if side == "pass":
            excluded["pass"] += 1
            continue
        result = (
            outcome
            if side == "home" or outcome == "push"
            else ("loss" if outcome == "win" else "win")
        )
        directional[result] += 1
        if receipt:
            frozen_paired_leans += market is not None
            offer = receipt.get("offer")
            profit = (
                _american_profit(offer["odds"])
                if offer
                and valid_reference
                and decision_quote_current(row["observed_at"], offer.get("source_as_of"))
                else None
            )
            if profit is None:
                excluded["stale_bookmaker_offer" if offer else receipt["price_status"]] += 1
            else:
                portfolio[result] += 1
                units += profit if result == "win" else -1.0 if result == "loss" else 0.0
            continue

        excluded["no_publication_receipt"] += 1
        prediction_market = row["home_market_probability"]
        if prediction_market is None:
            continue
        legacy_paired += 1
        line_market, _ = no_vig_probabilities(row["home_odds"], row["away_odds"])
        if (
            line_market is not None
            and abs(line_market - prediction_market) <= 0.001
            and row["sportsbook"] != CONSENSUS_SPORTSBOOK
            and _american_profit(row[f"{side}_odds"]) is not None
        ):
            legacy_priced += 1

    priced = sum(portfolio.values())
    portfolio_roi = model_roi(units, priced)
    return {
        "basis": "Last saved pregame prediction per completed regular-season or playoff game",
        "window_start": cutoff,
        "settled": sum(directional.values()),
        "wins": directional["win"],
        "losses": directional["loss"],
        "pushes": directional["push"],
        "paired_model_and_market": frozen_paired_leans,
        "paired_basis": "Leans with a reference frozen at publication",
        "priced": priced,
        "roi_pct": portfolio_roi,
        "minimum_priced_for_roi": MINIMUM_MODEL_ROI_GAMES,
        "forecast_quality": {
            **_forecast_scores(forecasts),
            "paired_basis": "Same eligible games and reference available at publication",
            "by_league_and_model": [
                {
                    "league": league_key,
                    "model_version": model,
                    **{k: v for k, v in _forecast_scores(sample).items() if k != "calibration"},
                }
                for (league_key, model), sample in sorted(cohorts.items())
            ],
        },
        "publication_price_record": {
            "basis": "Flat one-unit paper return at the saved bookmaker offer",
            "evaluation": "descriptive results; predictive edge unvalidated",
            "priced": priced,
            "roi_pct": portfolio_roi,
            "minimum_priced_for_roi": MINIMUM_MODEL_ROI_GAMES,
            "net_units": round(units, 4) if portfolio_roi is not None else None,
            "wins": portfolio["win"],
            "losses": portfolio["loss"],
            "pushes": portfolio["push"],
            "exclusions": dict(excluded),
        },
        "historical_price_estimate": {
            "basis": "Historical reconstruction from matching bookmaker prices",
            "paired": legacy_paired,
            "priced": legacy_priced,
            "roi_pct": None,
        },
    }


def sports_now(
    limit: int = 6, league: str | None = None, at: datetime | None = None
) -> dict[str, Any]:
    """Live games, what starts next with the model's pregame read, and recent finals.

    The model read is the last one taken before the start, the same rule the
    Sports board uses, so a lean is never rewritten after the game begins.
    """

    from runner_web.sports import LEAGUES

    current = at or datetime.now(UTC)
    cap = max(1, min(int(limit), 20))
    parameters: list[Any] = [
        current.isoformat(),
        current.isoformat(),
        (current - timedelta(hours=12)).isoformat(),
        (current + timedelta(hours=24)).isoformat(),
    ]
    league_filter = ""
    if league:
        key = league.strip().lower()
        if key not in LEAGUES:
            return {"error": "unknown league", "leagues": sorted(LEAGUES)}
        league_filter = " AND e.league=?"
        parameters.append(key)
        league = key
    with connection() as database:
        rows = [
            dict(row)
            for row in database.execute(
                f"""
                SELECT e.id,e.league,e.start_time,e.status,e.status_detail,e.completed,
                       e.home_team_name,e.home_abbreviation,e.home_record,e.home_score,
                       e.away_team_name,e.away_abbreviation,e.away_record,e.away_score,
                       p.selection,p.home_probability,p.home_market_probability,p.edge,p.signal,
                       p.id AS prediction_id,p.model_version,p.decision_receipt_json,
                       p.observed_at AS prediction_as_of,o.id AS line_id,
                       o.observed_at AS line_as_of,o.source_observed_at AS line_source_as_of,
                       o.provider AS line_provider,o.sportsbook,o.home_odds,o.away_odds
                FROM sports_events e
                LEFT JOIN sports_predictions p ON p.id=({DASH_SPORTS_PREDICTION})
                LEFT JOIN sports_odds_snapshots o ON o.id=({DASH_SPORTS_LINE.format(cutoff="?")})
                WHERE e.start_time>=? AND e.start_time<=?{league_filter}
                ORDER BY e.start_time,e.id LIMIT 200
                """,
                tuple(parameters),
            ).fetchall()
        ]
        live = [row for row in rows if row["status"] == "in"][:cap]
        upcoming = [row for row in rows if row["status"] == "pre"][:cap]
        finals = [row for row in reversed(rows) if row["status"] == "post"][:cap]
        record = _sports_lean_record(database, current, league)
    return {
        "live": [_game(row) for row in live],
        "up_next": [_game(row) for row in upcoming],
        "finals": [_game(row) for row in finals],
        "model_record": record,
    }


def _coin(row: dict[str, Any]) -> dict[str, Any]:
    from runner_web.memecoin_chain_parser import display_claim

    claimed = display_claim(row)
    window, change, change_key, minutes = next(
        (
            (label, row[key], key, minutes)
            for label, key, minutes in (
                ("24h", "change_24h", 1440),
                ("6h", "change_h6", 360),
                ("1h", "change_h1", 60),
                ("5m", "change_m5", 5),
            )
            if row.get(key) is not None
        ),
        (None, None, None, 0),
    )
    observed = _when(row.get("observed_at"))
    change_at = _when(row.get("change_observed_at")) or observed
    basis_at = row.get(f"{change_key}_basis_at") if change_key else None
    change_is_current = not row.get("stale") and observed == change_at
    move = round(float(change), 2) if change is not None else None
    return {
        "id": row["id"],
        "contract_address": row.get("token_address"),
        "pool_address": row.get("pool_address"),
        "symbol": row["symbol"],
        # Launch text is the creator's own claim and can copy a famous coin.
        "creator_set_name_unverified": claimed,
        "price": row.get("price_label") or row.get("price"),
        "quote_as_of": row.get("observed_at"),
        "price_source": row.get("source"),
        "quote_confidence": "uncorroborated" if row.get("source") else "source_unknown",
        "quote_freshness": "timestamp_unknown"
        if observed is None
        else "stale"
        if row.get("stale")
        else "fresh",
        "pool_created_at": row.get("pool_created_at"),
        "pool_age_seconds": row.get("pool_age_seconds"),
        "change_window": window,
        "change_window_pct": move if change_is_current else None,
        "historical_change_window_pct": move if not change_is_current else None,
        "change_as_of": change_at.isoformat() if change_at else None,
        "change_basis": ("same_pool_saved_price" if basis_at else "provider_reported_window")
        if change_key
        else None,
        "change_basis_as_of": basis_at,
        "change_expected_window_start": (change_at - timedelta(minutes=minutes)).isoformat()
        if change_key and change_at
        else None,
        "change_24h_basis": row.get("change_24h_basis"),
        "change_24h_basis_at": row.get("change_24h_basis_at"),
        "liquidity_usd": row.get("liquidity_usd"),
        "liquidity": row.get("liquidity_label"),
        "change_24h_pct": (
            round(float(row["change_24h"]), 2)
            if change_is_current and row.get("change_24h") is not None
            else None
        ),
        "volume_24h": row.get("volume_label"),
        "volume_24h_usd": row.get("volume_24h"),
        "trade_sampling_status": row.get("trade_sampling_status"),
        "swaps_24h": row.get("swaps_24h"),
        "market_cap": row.get("market_cap_label"),
        "flags": [finding.get("title") for finding in row.get("findings") or []][:3],
    }


def memecoins_now(limit: int = 6, at: datetime | None = None) -> dict[str, Any]:
    """The memecoin board: most traded, biggest moves, on-chain flags and open Calls."""

    from runner_web.memecoin_calls import memecoin_calls
    from runner_web.memecoins import memecoin_market

    current = at or datetime.now(UTC)
    cap = max(1, min(int(limit), 20))
    market = memecoin_market(sort="volume", at=current)
    rows = [row for row in market["rows"] if not row["stale"]]
    moving = [coin for row in rows if (coin := _coin(row))["change_24h_pct"] is not None]
    moving.sort(key=lambda row: row["change_24h_pct"])
    calls = [
        {
            "symbol": call["symbol"],
            "caller": call["caller_handle"],
            "status": call["status"],
            "return_pct": call["return_pct"],
        }
        for call in memecoin_calls(limit=cap)
    ]
    return {
        "status": market["status"],
        "as_of": _eastern_time(market.get("collected_at")),
        "coins_tracked": market["total"],
        "most_traded": [_coin(row) for row in rows[:cap]],
        "top_gainers": [row for row in reversed(moving[-3:]) if row["change_24h_pct"] > 0],
        "top_losers": [row for row in moving[:3] if row["change_24h_pct"] < 0],
        "flagged": [_coin(row) for row in rows if row.get("findings")][:cap],
        "calls": calls,
    }


def coin_detail(query: str, *, at: datetime | None = None) -> dict[str, Any]:
    """One coin by contract address or coin id, with a short price trail.

    A symbol or name never resolves to a coin: any launch can copy one. It
    returns the matching contract addresses so the reader picks by address.
    """

    from runner_web.market_actors import coin_subject_key
    from runner_web.memecoin_chain_parser import display_claim, looks_like_address
    from runner_web.memecoins import memecoin_detail, memecoin_market, request_memecoin

    wanted = query.strip()
    rows = memecoin_market(sort="volume", at=at)["rows"]
    # Solana addresses are case sensitive, so they match exactly as given.
    by_address = next((row for row in rows if row.get("token_address") == wanted), None)
    is_address = looks_like_address(wanted)
    # A saved coin can leave the board. Search still queues it for another quote.
    queued = bool(is_address and request_memecoin(wanted, source="dash", at=at))
    requested = queued and by_address is None
    coin_id = (
        by_address["id"]
        if by_address
        else (coin_subject_key(wanted) if is_address else wanted.lower())
    )
    detail = memecoin_detail(str(coin_id), at=at)
    if detail is None:
        # An address that is not on the board is unknown. It never falls back
        # to names, or a coin could answer for another by copying its address.
        name = "" if looks_like_address(wanted) else wanted.lstrip("$").casefold()
        candidates = [
            {
                "contract_address": row.get("token_address"),
                "creator_set_name_unverified": display_claim(row),
                "volume_24h": row.get("volume_label"),
            }
            for row in rows
            if name and name == str(display_claim(row) or "").casefold()
        ][:10]
        # An address not on the board is queued, as a board search would: the
        # worker quotes it next cycle, so Dash can say it is being looked up.
        return {
            "known": False,
            "query": query,
            **(
                {
                    "requested": True,
                    "note": (
                        "Queued in the website's shared assessment queue. RATi checks "
                        "for a trading pool on its next quote cycle, usually about five minutes."
                    ),
                }
                if requested
                else {}
            ),
            **(
                {
                    "same_name_candidates": candidates,
                    "note": "Names are creator-set and can be copied. Ask by contract address.",
                }
                if candidates
                else {}
            ),
        }
    coin = detail["coin"]
    trail = detail.get("history") or []
    return {
        "known": True,
        **_coin(coin),
        "status": detail["status"],
        "requested": requested,
        "stale": bool(coin.get("stale")) or detail["status"] != "ok",
        "observed_at": coin.get("observed_at"),
        "real_liquidity_usd": coin.get("real_liquidity_usd"),
        "attention_score": coin.get("attention_score"),
        "assessment": coin.get("memecoin_assessment"),
        "ratification": coin.get("ratification"),
        "safety_checks": coin.get("trading_checks"),
        "liquidity_burn_check": coin.get("liquidity_lock"),
        "liquidity_escrow": coin.get("liquidity_escrow") or {"status": "unchecked"},
        "risks": coin.get("risks") or [],
        "high_24h": coin.get("high_24h"),
        "low_24h": coin.get("low_24h"),
        "findings": coin.get("findings") or [],
        "price_trail": trail[-24:],
    }


def recent_changes(hours: int = 1, at: datetime | None = None) -> dict[str, Any]:
    """What landed since the last look, so Dash can decide whether to speak.

    This is the proactive trigger: the hourly note plays only when the counts are
    not all zero.
    """

    current = at or datetime.now(UTC)
    cutoff = (current - timedelta(hours=max(1, hours))).isoformat()
    with connection() as database:
        runners = database.execute(
            "SELECT COUNT(*) AS n FROM pulse_entries WHERE entered_at>?", (cutoff,)
        ).fetchone()["n"]
        events = database.execute(
            """
            SELECT COUNT(*) AS n FROM public_market_events
            WHERE event_at>? AND event_type IN ('trading_halt','news_article','social_spike')
              AND NOT (event_type='trading_halt' AND status='resume_announced')
            """,
            (cutoff,),
        ).fetchone()["n"]
        reports = database.execute(
            "SELECT COUNT(*) AS n FROM market_session_reports WHERE created_at>?", (cutoff,)
        ).fetchone()["n"]
        # A reopen is stored on the halt row, dated by the halt, so it is found by
        # its resume time rather than event_at. Halts can run for days.
        resumed = database.execute(
            """
            SELECT payload_json FROM public_market_events
            WHERE event_type='trading_halt' AND status='resume_announced' AND event_at>?
            ORDER BY event_at DESC LIMIT 500
            """,
            ((current - timedelta(days=3)).isoformat(),),
        ).fetchall()
        public_reports = database.execute(
            """
            SELECT COUNT(*) AS n FROM research_commissions
            WHERE status='complete' AND visibility='public'
              AND COALESCE(customer_inference,0)=0
              AND COALESCE(published_at,completed_at,created_at)>?
            """,
            (cutoff,),
        ).fetchone()["n"]
    since = datetime.fromisoformat(cutoff)
    reopened = sum(
        1
        for row in resumed
        if (moment := _when(_payload(row["payload_json"]).get("trade_resume_at")))
        and since < moment <= current
    )
    return {
        "window_hours": max(1, hours),
        "new_runners": int(runners or 0),
        "events": int(events or 0),
        "reopened_halts": reopened,
        "session_reports": int(reports or 0),
        "public_reports": int(public_reports or 0),
        "any": bool(runners or events or reopened or reports or public_reports),
    }


def recent_actions(chat_id: int, limit: int = 8) -> list[dict[str, Any]]:
    """What Dash last did in this room, newest first.

    The action log is the anti-repetition memory: the model sees its own recent
    replies and reactions instead of being told in the prompt not to repeat.
    """

    with connection() as database:
        rows = database.execute(
            """
            SELECT action,detail,acted_at FROM telegram_chat_actions
            WHERE chat_id=? ORDER BY acted_at DESC LIMIT ?
            """,
            (int(chat_id), max(1, min(int(limit), 20))),
        ).fetchall()
    return [dict(row) for row in rows]


def dash_self(at: datetime | None = None) -> dict[str, Any]:
    """Dash's own book: balance, budget, open Calls and what he just did."""

    current = at or datetime.now(UTC)
    with connection() as database:
        calls = database.execute(
            """
            SELECT ticker,status,entry_price,entry_at,updated_at
            FROM community_calls WHERE user_id=?
            ORDER BY created_at DESC LIMIT 5
            """,
            (DASH_USER_ID,),
        ).fetchall()
    return {
        "budget": dash_budget(at=current),
        "recent_calls": [dict(row) for row in calls],
    }


def dash_world(at: datetime | None = None) -> dict[str, Any]:
    """One snapshot of everything Dash can see this turn."""

    current = at or datetime.now(UTC)
    from runner_web.macro_feed import macro_snapshot, material_macro_changes
    from runner_web.market_clock import market_clock

    clock = market_clock(current)
    macro = macro_snapshot(current)
    changes = recent_changes(at=current)
    changes["macro"] = material_macro_changes(macro, current - timedelta(hours=1))
    return {
        "session": {
            "label": clock["label"],
            "eastern_now": clock["eastern_now"],
            "scanner_active": clock["scanner_active"],
            "next_label": clock["next_label"],
            "next_at": clock["next_at"],
            "data_note": clock["data_note"],
        },
        "board": market_now(current),
        "macro": macro,
        "runners": recent_runners(limit=6, at=current),
        "events": recent_events(limit=6, at=current),
        "halts": halt_context(limit=6, at=current),
        "sports": sports_now(limit=4, at=current),
        "memecoins": memecoins_now(limit=5, at=current),
        "community": community_now(limit=6),
        "self": dash_self(current),
        "changes": changes,
    }


def dash_expand(node: str | None) -> dict[str, Any]:
    """Drill into one world node. A ticker lookup can request shared coverage."""

    key = str(node or "").strip().lower()
    if key in {"", "world", "all"}:
        return dash_world()
    if key in {"board", "market", "market_now"}:
        return market_now(page=1)
    if key.startswith("board:") and key[6:].isdigit() and len(key[6:]) <= 4:
        return market_now(page=max(1, int(key[6:])))
    if key == "macro" or key.startswith("macro:"):
        from runner_web.macro_feed import MACRO_SECTIONS, macro_snapshot

        section = key.partition(":")[2]
        if section and section not in MACRO_SECTIONS:
            return {"error": "unknown macro section", "sections": list(MACRO_SECTIONS)}
        return macro_snapshot(section=section or None)
    if key.startswith("sector"):
        asked = key.split(":", 1)[1].strip() if ":" in key else None
        return sector_now(asked or None)
    if key in {"runners", "recent_runners"}:
        return recent_runners()
    if key in {"community", "community_now"}:
        return community_now()
    if key in {"events", "news"}:
        return recent_events(limit=20)
    if key in {"halts", "halt"}:
        return halt_context(limit=20)
    if key.startswith("sports"):
        asked = key.split(":", 1)[1].strip() if ":" in key else None
        return sports_now(limit=12, league=asked or None)
    if key in {"memecoins", "coins", "crypto"}:
        return memecoins_now(limit=20)
    if key.startswith("coin:"):
        # Solana addresses are case sensitive, so read them from the original text.
        return coin_detail(str(node).strip().split(":", 1)[1])
    if key.startswith(("solana:", "wallet:")):
        from runner_web.solana_wallet_lookup import lookup_solana

        return lookup_solana(str(node).partition(":")[2].strip(), history=key.startswith("wallet:"))
    if key.startswith("report"):
        which = key.split(":", 1)[1].strip() if ":" in key else None
        return session_report(which or None)
    if key == "ticker" or key.startswith("ticker:"):
        symbol = key.partition(":")[2].strip()
        if not symbol:
            return {"error": "ticker node needs a symbol, e.g. ticker:MSGM"}
        from runner_web.telegram_chat import look_up_ticker

        return look_up_ticker(symbol, request_coverage=True)
    return {"error": "unknown node", "nodes": list(WORLD_NODES)}
