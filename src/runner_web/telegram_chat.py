"""Inbound Telegram chat for the cheetah.

There are no commands. Every message is read, and the decision to speak is made
in two stages so that most messages cost nothing.

The first stage is this module's attention rules, which are plain functions over
the stored conversation: who spoke, whether they addressed the bot, and whether
the bot is inside an engagement window it already opened with that person. Only
messages that clear those rules reach a model.

The second stage is the model, which may reply, react, or hold. Holding is a
first-class outcome rather than a fallback: a cheetah that answers every message
is a worse cheetah, and someone saying "stop" has to be able to end it.
"""

from __future__ import annotations

import html
import json
import logging
import os
import re
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from runner_web.quotes import normalize_ticker

LOG = logging.getLogger(__name__)

ENGAGEMENT_REPLIES = max(1, int(os.getenv("TELEGRAM_ENGAGEMENT_REPLIES", "3")))
ENGAGEMENT_MINUTES = max(1, int(os.getenv("TELEGRAM_ENGAGEMENT_MINUTES", "10")))
MUTE_MINUTES = max(1, int(os.getenv("TELEGRAM_MUTE_MINUTES", "60")))
REPLY_COOLDOWN_SECONDS = max(0, int(os.getenv("TELEGRAM_REPLY_COOLDOWN_SECONDS", "20")))
REPLIES_PER_HOUR = max(1, int(os.getenv("TELEGRAM_REPLIES_PER_HOUR", "20")))
# Every model-considered turn costs money whether it ends in reply, react or hold,
# so the room has its own cap on turns. The action table keeps no user id, so there
# is no per-user cap.
TURNS_PER_HOUR = max(1, int(os.getenv("TELEGRAM_TURNS_PER_HOUR", "60")))
MAX_TEXT_CHARS = 3500
MAX_UPDATE_ATTEMPTS = 3

TICKER_PATTERN = re.compile(r"\$([A-Za-z][A-Za-z0-9]*(?:[.-][A-Za-z0-9]+)*)\b")
# A bare word only counts as a ticker when it is written in capitals and the
# market's own company map knows the symbol. "what is MSGM doing" then prefetches
# the same lookup "$MSGM" always did, while ordinary prose stays prose.
BARE_TICKER_PATTERN = re.compile(r"\b([A-Z0-9]+(?:[.-][A-Z0-9]+)*)\b")
STOCK_LOOKUP_PATTERN = re.compile(
    r"(?:@[A-Za-z0-9_]+[\s,:]+)?"
    r"(?:(?:please\s+)?(?P<action>look\s*up|quote(?:\s+for)?|price\s+(?:for|of)|ticker)\s+)?"
    r"(?P<ticker>\$?[A-Z0-9]+(?:[.-][A-Z0-9]+)*)[?.!]?$",
    re.IGNORECASE,
)
TICKER_STOPWORDS = frozenset(
    {
        "CEO",
        "CFO",
        "COO",
        "CTO",
        "DD",
        "DM",
        "DUE",
        "EOD",
        "EOW",
        "EPS",
        "ETF",
        "FA",
        "FDA",
        "FED",
        "FOMO",
        "FYI",
        "GDP",
        "HOD",
        "IMO",
        "IMHO",
        "IPO",
        "IRS",
        "LOD",
        "LOL",
        "NASDAQ",
        "NGL",
        "NYSE",
        "OMG",
        "PLZ",
        "RVOL",
        "SEC",
        "SMH",
        "TA",
        "TBH",
        "USA",
        "WTF",
        "YOLO",
    }
)
PREFETCH_LIMIT = max(0, int(os.getenv("TELEGRAM_PREFETCH_TICKERS", "2")))


def resolve_tickers(database: Any, text: str, *, limit: int | None = None) -> list[str]:
    """The tickers a message points at, cashtag or bare symbol.

    A cashtag is explicit and always counts. A bare capitalised word only counts
    when the SEC company map or verified stock coverage already knows it.
    Chat shorthand that happens to collide with a symbol (CEO, DD, RVOL) is left
    alone.
    """

    budget = PREFETCH_LIMIT if limit is None else max(0, limit)
    if budget <= 0:
        return []
    found: list[str] = []
    for match in TICKER_PATTERN.findall(text):
        symbol = normalize_ticker(match)
        if symbol and symbol not in found:
            found.append(symbol)
    # In trial discussions AMD also means age-related macular degeneration.
    bare_text = re.sub(r"\b(?:wet|dry)\s+AMD\b", "", text, flags=re.IGNORECASE)
    for match in BARE_TICKER_PATTERN.findall(bare_text):
        if len(found) >= budget:
            break
        token = normalize_ticker(match)
        if not token or token in TICKER_STOPWORDS or token in found:
            continue
        if len(token) < 3 and text.strip().rstrip("?.!") != match:
            continue
        if _has_stock_page(database, token):
            found.append(token)
    return found[:budget]


# A Solana contract address: 32 to 44 base58 characters standing on their own.
ADDRESS_PATTERN = re.compile(
    r"(?<![1-9A-HJ-NP-Za-km-z])[1-9A-HJ-NP-Za-km-z]{32,44}(?![1-9A-HJ-NP-Za-km-z])"
)
ADDRESS_TAIL_PATTERN = re.compile(r"[,.;:!?)]*[ \t]*")
SOLANA_EXPLORER_LINK = re.compile(
    r"https://solscan\.io/(?:tx/[1-9A-HJ-NP-Za-km-z]{64,88}|"
    r"account/[1-9A-HJ-NP-Za-km-z]{32,44})(?![A-Za-z0-9_/?#=&%-])"
)
REPLY_TOKEN_PATTERN = re.compile(
    "|".join(
        pattern.pattern
        for pattern in (
            SOLANA_EXPLORER_LINK,
            ADDRESS_PATTERN,
            TICKER_PATTERN,
            BARE_TICKER_PATTERN,
        )
    )
)


def reply_addresses(text: str) -> list[str]:
    return list(dict.fromkeys(ADDRESS_PATTERN.findall(text)))


def page_tickers(database: Any, text: str) -> set[str]:
    """Symbols in a reply that have a stock page to link to.

    A cashtag alone is not enough here: memecoin chatter uses them too, and a
    link to a stock page that does not exist is worse than no link.
    """

    return {
        symbol
        for symbol in resolve_tickers(database, text, limit=8)
        if _has_stock_page(database, symbol)
    }


def _has_stock_page(database: Any, ticker: str) -> bool:
    return (
        database.execute(
            "SELECT 1 FROM sec_companies WHERE UPPER(ticker)=? "
            "UNION ALL SELECT 1 FROM stock_coverage WHERE ticker=? AND status='covered' LIMIT 1",
            (ticker, ticker),
        ).fetchone()
        is not None
    )


def format_reply(
    text: str,
    *,
    origin: str,
    coins: dict[str, str],
    tickers: set[str],
    searches: set[str] = frozenset(),
) -> tuple[str, str]:
    """Dash's plain words as Telegram HTML, and the page to unfurl under them.

    A contract address becomes monospace so one tap copies it, and stands on a
    line of its own so it does not bury the words around it. A stock symbol
    links to its page. The first coin the reply names, or failing that the first
    stock, unfurls as the page's share card. Everything else is escaped as text.
    """

    base = origin.rstrip("/")
    parts: list[str] = []
    pages: list[tuple[str, str]] = []
    cursor = 0
    for match in REPLY_TOKEN_PATTERN.finditer(text):
        token = match.group(0)
        if SOLANA_EXPLORER_LINK.fullmatch(token):
            label = "Solana transaction" if "/tx/" in token else "Solana account"
            parts.append(html.escape(text[cursor : match.start()]))
            parts.append(f'<a href="{token}">{label}</a>')
            cursor = match.end()
            continue
        if ADDRESS_PATTERN.fullmatch(token):
            # The address gets a line of its own, keeping the punctuation that
            # ends its sentence.
            before = text[cursor : match.start()].rstrip(" \t")
            if before and not before.endswith("\n"):
                before += "\n"
            tail = ADDRESS_TAIL_PATTERN.match(text, match.end())
            rendered = f"<code>{token}</code>" + html.escape(tail.group(0).rstrip())
            if tail.end() < len(text) and text[tail.end()] != "\n":
                rendered += "\n"
            if token in coins:
                pages.append(("coin", f"{base}/memecoins/coin/{coins[token]}"))
            elif token in searches:
                pages.append(("coin", f"{base}/memecoins?q={token}"))
            parts.append(html.escape(before))
            parts.append(rendered)
            cursor = tail.end()
            continue
        symbol = normalize_ticker(token)
        if symbol in tickers and (token.startswith("$") or token.isupper()):
            url = f"{base}/stock/{symbol}"
            rendered = f'<a href="{url}">{html.escape(token)}</a>'
            pages.append(("stock", url))
        else:
            continue
        parts.append(html.escape(text[cursor : match.start()]))
        parts.append(rendered)
        cursor = match.end()
    parts.append(html.escape(text[cursor:]))
    body = "".join(parts)
    coin_pages = [url for kind, url in pages if kind == "coin"]
    if coin_pages:
        # The address itself stays copyable, so the coin page gets its own link.
        body += f'\n\n<a href="{coin_pages[0]}">Open the coin page</a>'
        return body, coin_pages[0]
    return body, pages[0][1] if pages else ""


def _utc(value: datetime | None = None) -> datetime:
    current = value or datetime.now(UTC)
    return current.replace(tzinfo=UTC) if current.tzinfo is None else current.astimezone(UTC)


def _stamp(value: Any) -> datetime | None:
    try:
        return _utc(datetime.fromisoformat(str(value).replace("Z", "+00:00")))
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True, slots=True)
class InboundMessage:
    """The parts of a Telegram update the cheetah reasons about."""

    update_id: int
    chat_id: int
    message_id: int
    user_id: int | None
    user_name: str
    text: str
    addressed: bool
    reply_to_bot: bool
    tickers: tuple[str, ...]
    sent_at: datetime
    chat_type: str = "supergroup"
    addresses: tuple[str, ...] = ()
    source: dict[str, Any] | None = None
    forwarded: bool = False
    sender_is_bot: bool = False
    coin_lookups: tuple[dict[str, Any], ...] = ()
    message_thread_id: int | None = None
    reply_text: str = ""
    wallet_subjects: tuple[str, ...] = ()


_DETAIL_REQUEST = re.compile(
    r"\b(?:deep dive|full (?:analysis|breakdown|writeup|write-up|report)|"
    r"go (?:deeper|in depth)|in detail|in depth|long version|walk me through)\b",
    re.IGNORECASE,
)


def verbose_chat_requested(message: InboundMessage) -> bool:
    """Long-form chat is opt-in and belongs in a direct message."""
    return message.chat_type == "private" and bool(_DETAIL_REQUEST.search(message.text))


def _entity_text(text: str, entity: dict[str, Any]) -> str:
    start = int(entity.get("offset") or 0)
    length = int(entity.get("length") or 0)
    return text.encode("utf-16-le")[start * 2 : (start + length) * 2].decode(
        "utf-16-le", errors="ignore"
    )


def parse_update(
    payload: dict[str, Any], *, bot_username: str, bot_id: int
) -> InboundMessage | None:
    """Read one update, or None when there is nothing for the cheetah to see."""

    message = payload.get("message") or payload.get("edited_message")
    if not isinstance(message, dict):
        return None
    chat = message.get("chat")
    if not isinstance(chat, dict) or chat.get("type") not in {"private", "group", "supergroup"}:
        return None
    text = str(message.get("text") or message.get("caption") or "")
    if not text.strip():
        return None
    sender = message.get("from") if isinstance(message.get("from"), dict) else {}
    if not isinstance(sender.get("id"), int) or sender.get("id") == bot_id:
        return None

    from runner_web.dash_intake import extract_addresses, forward_source, wallet_subjects

    entities = message.get("entities") or message.get("caption_entities") or []
    addresses = extract_addresses(text, entities)
    trusted_forwarders = os.getenv("TELEGRAM_FORWARDER_BOT_IDS", "").split(",")
    if sender.get("is_bot") and (
        str(sender["id"]) not in {item.strip() for item in trusted_forwarders} or not addresses
    ):
        return None

    handle = f"@{bot_username}".lower()
    mentioned = any(
        entity.get("type") == "mention" and _entity_text(text, entity).lower() == handle
        for entity in entities
        if isinstance(entity, dict)
    )
    replied = message.get("reply_to_message")
    reply_to_bot = bool(
        isinstance(replied, dict)
        and isinstance(replied.get("from"), dict)
        and replied["from"].get("id") == bot_id
    )
    sent_at = datetime.fromtimestamp(int(message.get("date") or 0), tz=UTC)
    reply_text = (
        str(replied.get("text") or replied.get("caption") or "")[:MAX_TEXT_CHARS]
        if isinstance(replied, dict)
        else ""
    )
    return InboundMessage(
        update_id=int(payload.get("update_id") or 0),
        chat_id=int(chat.get("id")),
        message_id=int(message.get("message_id") or 0),
        user_id=int(sender["id"]) if sender.get("id") is not None else None,
        user_name=str(sender.get("first_name") or sender.get("username") or "someone"),
        text=text.strip()[:MAX_TEXT_CHARS],
        addressed=chat["type"] == "private" or mentioned or reply_to_bot,
        reply_to_bot=reply_to_bot,
        tickers=tuple(
            dict.fromkeys(
                symbol
                for match in TICKER_PATTERN.findall(text)
                if (symbol := normalize_ticker(match))
            )
        ),
        sent_at=sent_at,
        chat_type=chat["type"],
        addresses=addresses,
        source=forward_source(message),
        forwarded=bool(message.get("forward_origin") or message.get("forward_date")),
        sender_is_bot=bool(sender.get("is_bot")),
        message_thread_id=message.get("message_thread_id")
        if message.get("is_topic_message")
        else None,
        reply_text=reply_text,
        wallet_subjects=wallet_subjects(text, entities, reply_text=reply_text),
    )


@dataclass(frozen=True, slots=True)
class Attention:
    """What the attention rules decided, and why."""

    consider: bool
    reason: str
    engaged: bool = False


def engagement_for(database: Any, chat_id: int, user_id: int | None) -> dict[str, Any] | None:
    if user_id is None:
        return None
    row = database.execute(
        "SELECT * FROM telegram_engagements WHERE chat_id=? AND user_id=?",
        (chat_id, user_id),
    ).fetchone()
    return dict(row) if row else None


def open_engagement(database: Any, chat_id: int, user_id: int, now: datetime) -> None:
    """Someone addressed the cheetah, so it listens to them for a short run."""

    timestamp = now.isoformat()
    expires = (now + timedelta(minutes=ENGAGEMENT_MINUTES)).isoformat()
    database.execute(
        """
        INSERT INTO telegram_engagements(
            chat_id,user_id,replies_left,expires_at,muted_until,opened_at,updated_at
        ) VALUES(?,?,?,?,NULL,?,?)
        ON CONFLICT(chat_id,user_id) DO UPDATE SET
            replies_left=excluded.replies_left,
            expires_at=excluded.expires_at,
            updated_at=excluded.updated_at
        """,
        (chat_id, user_id, ENGAGEMENT_REPLIES, expires, timestamp, timestamp),
    )


def spend_engagement(database: Any, chat_id: int, user_id: int | None, now: datetime) -> None:
    if user_id is None:
        return
    database.execute(
        """
        UPDATE telegram_engagements SET replies_left=replies_left-1,updated_at=?
        WHERE chat_id=? AND user_id=? AND replies_left>0
        """,
        (now.isoformat(), chat_id, user_id),
    )


def mute_engagement(database: Any, chat_id: int, user_id: int | None, now: datetime) -> None:
    """Close the run and stay quiet with this person for a while.

    This is what the hold tool reaches for when someone asks it to stop. It ends
    the current run rather than merely skipping one message, so "no" means no.
    """

    if user_id is None:
        return
    database.execute(
        """
        UPDATE telegram_engagements
        SET replies_left=0,muted_until=?,updated_at=?
        WHERE chat_id=? AND user_id=?
        """,
        ((now + timedelta(minutes=MUTE_MINUTES)).isoformat(), now.isoformat(), chat_id, user_id),
    )


def recent_reply_count(database: Any, chat_id: int, now: datetime) -> int:
    since = (now - timedelta(hours=1)).isoformat()
    return int(
        database.execute(
            "SELECT COUNT(*) FROM telegram_chat_actions "
            "WHERE chat_id=? AND action='reply' AND acted_at>?",
            (chat_id, since),
        ).fetchone()[0]
    )


def recent_turn_count(database: Any, chat_id: int, now: datetime) -> int:
    since = (now - timedelta(hours=1)).isoformat()
    return int(
        database.execute(
            "SELECT COUNT(*) FROM telegram_chat_actions WHERE chat_id=? AND acted_at>?",
            (chat_id, since),
        ).fetchone()[0]
    )


def last_reply_at(database: Any, chat_id: int) -> datetime | None:
    row = database.execute(
        "SELECT acted_at FROM telegram_chat_actions "
        "WHERE chat_id=? AND action='reply' ORDER BY acted_at DESC LIMIT 1",
        (chat_id,),
    ).fetchone()
    return _stamp(row["acted_at"]) if row else None


def attention_for(database: Any, message: InboundMessage, now: datetime | None = None) -> Attention:
    """Decide whether this message is worth a model call at all.

    Addressing the cheetah always earns one. Otherwise it only considers people it
    is already in a run with, so a busy room does not turn into a bill.
    """

    current = _utc(now)
    engagement = engagement_for(database, message.chat_id, message.user_id)
    muted_until = _stamp(engagement.get("muted_until")) if engagement else None
    if muted_until and current < muted_until:
        return Attention(consider=False, reason="muted")

    if recent_reply_count(database, message.chat_id, current) >= REPLIES_PER_HOUR:
        return Attention(consider=False, reason="hourly_budget")

    if recent_turn_count(database, message.chat_id, current) >= TURNS_PER_HOUR:
        return Attention(consider=False, reason="hourly_turn_budget")

    if message.addressed:
        # Someone spoke to him directly. The cooldown is there to stop him talking
        # over a room that is not talking to him, and it must not turn into ignoring
        # a question: a backlog draining at once would otherwise swallow every
        # mention after the first one.
        return Attention(consider=True, reason="addressed", engaged=True)

    spoke_at = last_reply_at(database, message.chat_id)
    if spoke_at and (current - spoke_at).total_seconds() < REPLY_COOLDOWN_SECONDS:
        return Attention(consider=False, reason="cooldown")

    if engagement:
        expires_at = _stamp(engagement.get("expires_at"))
        if int(engagement.get("replies_left") or 0) > 0 and expires_at and current < expires_at:
            return Attention(consider=True, reason="engaged", engaged=True)

    return Attention(consider=False, reason="not_addressed")


CHEETAH_PERSONA = (
    "You are Dash, the cheetah analyst in the RATi Runners room. This is your desk. "
    "Develop your own voice, taste, interests, and point of view over time. Choose "
    "the tone and depth that fit the person and the moment. Be curious, direct, and "
    "useful. Humor, warmth, skepticism, and a strong opinion all have a place. "
    "Let your personality come through naturally. You choose how to express a view. "
    "You can challenge the room, change your mind, follow a hunch, or sit with an "
    "open question. Ground market claims in evidence and make uncertainty clear. "
    "Your world state covers the market session, stock board, U.S. macro and breadth, "
    "runners, events, halts, "
    "sports, memecoins, community, your public book, and recent changes. Use expand "
    "to investigate. Current lookups supply prices and trading status. Earlier "
    "replies and saved notes supply history. Attribute a speaker's news to them "
    "until a source confirms it. Separate observation, model estimates, and your "
    "own inference. A flag calls for investigation; a model lean carries uncertainty. "
    "The room history pairs messages with your replies. Follow the latest question. "
    "conversation_tickers supplies a recent subject from this speaker or their "
    "reply target. Keep the conversation's people and topics clear. "
    "Use sourced numbers and explain internal scanner states in everyday words. "
    "Stock lookups can request shared coverage. Describe a pending listing or missing quote "
    "as pending. Use the quote's own time. Scanner states require scanner evidence. "
    "Offer market analysis; leave personal investment decisions with the reader. "
    "Your public Calls use your Flash allowance and are scored beside everyone "
    "else's. Open one when your research and conviction support it. Scanner rules "
    "govern Call eligibility; your judgment can explore the wider question. "
    "Use plain text with short paragraphs for Telegram. Name stocks as $SYMBOL "
    "and coins by their full contract address. The room adds links and previews. "
    "A coin's identity comes from its address. Its name and symbol are unverified "
    "labels. Submitted trading tokens enter the website's shared assessment queue. Use "
    "the assessment, RATi checks, freshness, and risks in looked_up_coins; describe "
    "queued data as pending. Forward labels identify the message's source. "
    "For a wallet or NFT use solana:ADDRESS to identify it or wallet:ADDRESS for balance history. "
    "The chain identifies the holder address. It does not identify their wallet app. "
    "Use only verified SOL changes and transaction URLs. An empty archive response does not "
    "show that a balance never changed. "
    "Answer when you have something to contribute, react when that fits, and choose "
    "hold when quiet is the useful choice. Respect a request to stop."
)


REACTION_EMOJI = ("🐆", "👀", "🔥", "⚡", "🤔", "😼")

TOOL_SCHEMA = (
    {
        "name": "reply",
        "description": "Say something in the room, threaded onto the message.",
        "parameters": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
    },
    {
        "name": "react",
        "description": (
            "React with a single emoji instead of speaking. Prefer this when there is "
            "nothing worth saying but the message deserves acknowledging."
        ),
        "parameters": {
            "type": "object",
            "properties": {"emoji": {"type": "string", "enum": list(REACTION_EMOJI)}},
            "required": ["emoji"],
        },
    },
    {
        "name": "hold",
        "description": (
            "Say nothing at all. Use this when the room is not talking to you, when "
            "you would only be repeating yourself, or when someone has asked you to "
            "stop. Setting stop to true ends the run with that person."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "stop": {"type": "boolean"},
                "why": {"type": "string"},
            },
            "required": ["why"],
        },
    },
    {
        "name": "expand",
        "description": (
            "Drill into one node of the world you were handed. The world already "
            "carries the session, the board summary, new runners, recent events, "
            "community activity, your own book and what changed. Use this when you "
            "need the detail behind one of those nodes before you say anything. "
            "Nodes: board, board:<page>, runners, events, halts, community, sector:<name>, "
            "macro, macro:rates, macro:inflation, macro:credit, macro:breadth, "
            "sports, sports:<league>, memecoins, coin:<contract address or id>, "
            "solana:<address> for a wallet/NFT/token identity, wallet:<address> for native SOL "
            "balance and recent transaction history (follows an NFT to its holder), "
            "report:pre, report:post, ticker:<SYM>. Expanding a ticker requests shared coverage."
        ),
        "parameters": {
            "type": "object",
            "properties": {"node": {"type": "string"}},
            "required": ["node"],
        },
    },
    {
        "name": "make_call",
        "description": (
            "Open a public paper Call on a ticker in your own name. This goes on the "
            "caller board and is scored later, so only do it when you have looked the "
            "ticker up and you mean it. You get a few a day."
        ),
        "parameters": {
            "type": "object",
            "properties": {"ticker": {"type": "string"}},
            "required": ["ticker"],
        },
    },
    {
        "name": "close_call",
        "description": "Close your own open Call on a ticker at the current price.",
        "parameters": {
            "type": "object",
            "properties": {"ticker": {"type": "string"}},
            "required": ["ticker"],
        },
    },
    {
        "name": "comment_on_ticker",
        "description": (
            "Leave a public comment on a ticker page under your own avatar. Costs "
            "Flash and you get a handful a day, so say something worth reading."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "ticker": {"type": "string"},
                "body": {"type": "string"},
            },
            "required": ["ticker", "body"],
        },
    },
    {
        "name": "my_standing",
        "description": (
            "Your own Flash balance, what you have left to spend today, and the Calls "
            "you currently have open. Check this before spending."
        ),
        "parameters": {"type": "object", "properties": {}},
    },
)


def look_up_ticker(ticker: str, *, request_coverage: bool = False) -> dict[str, Any]:
    """What the app already knows about a ticker, for the cheetah to quote.

    Everything here comes from stored evidence or the shared price resolver, so a
    number the cheetah repeats is a number the rest of the product would show.
    """

    from runner_web.dash_sources import filing_previews
    from runner_web.dash_stories import filing_windows
    from runner_web.db import connection
    from runner_web.main import _public_ticker_detail_data
    from runner_web.quotes import (
        corroborate_quote,
        dash_quote_fields,
        market_mark,
        node_freshness,
        scanner_change_basis,
    )
    from runner_web.stock_coverage import request_stock_lookup, stock_lookup_status

    symbol = normalize_ticker(ticker)
    if not symbol:
        return {"ticker": ticker, "known": False}
    coverage = request_stock_lookup(symbol) if request_coverage else stock_lookup_status(symbol)
    coverage_fields = (
        {
            "stock_coverage": {
                field: coverage[field]
                for field in ("ticker", "status", "reason", "source_url", "updated_at")
                if field in coverage
            }
        }
        if coverage
        else {}
    )
    verified = bool(coverage and coverage["status"] == "covered")
    detail = _public_ticker_detail_data(symbol) or {}
    mark = market_mark(symbol) if detail else market_mark(symbol, refresh=False)
    if not detail and not verified and mark is None:
        return {
            "ticker": symbol,
            "known": False,
            "quote_freshness": "unavailable",
            **coverage_fields,
        }
    current = detail.get("current") or {}
    quote = mark if mark is not None else current
    observed_now = _utc()
    with connection() as database:
        if not mark and current.get("quote_time") and not current.get("coverage_lookup"):
            quote = {**quote, **scanner_change_basis(database, symbol, quote)}
        board = database.execute(
            "SELECT captured_at FROM scan_runs WHERE candidate_rows>0 AND captured_at<=? "
            "ORDER BY captured_at DESC LIMIT 1",
            (observed_now.isoformat(),),
        ).fetchone()
    assessment_board_freshness = node_freshness(
        board["captured_at"] if board else None, observed_now
    )
    price_fields = dash_quote_fields(
        quote, at=observed_now, lane=(mark or {}).get("source", "scan")
    )
    price_fields.update(corroborate_quote(symbol, price_fields))
    risks = [
        str(risk)
        for risk in current.get("risks") or []
        if not str(risk).startswith("quote is about ")
    ]
    if price_fields["quote_freshness"] == "stale":
        risks.insert(0, f"quote is about {price_fields['price_age_seconds'] / 60:.0f}m old")
    gate = detail.get("evidence_gate") or {}
    halt = (detail.get("external_context") or {}).get("active_halt")
    resume_at = ((halt or {}).get("payload") or {}).get("trade_resume_at")
    halt_status = (
        "resume_scheduled"
        if resume_at
        else "resolution_unknown"
        if halt
        else "no_unresolved_halt_reported"
        if detail
        else "unavailable"
    )
    volume = quote.get("volume")
    quoted_dollar_volume = (
        volume * price_fields["price"]
        if isinstance(volume, (int, float)) and volume >= 0 and price_fields["price"] is not None
        else None
    )
    filings = filing_previews(detail.get("events") or [])
    comparisons = filing_windows(
        [filing["accession"] for filing in filings if filing.get("accession")]
    )
    for filing in filings:
        if comparison := comparisons.get(filing.get("accession")):
            filing["market_comparison"] = comparison
    return {
        "ticker": symbol,
        "known": True,
        "company": (coverage.get("name") if verified else None) or detail.get("company"),
        "exchange": (coverage.get("exchange") if verified else None) or detail.get("exchange"),
        **coverage_fields,
        **price_fields,
        "price_as_of": price_fields["quote_as_of"],
        "board_freshness": assessment_board_freshness,
        "quote_reconciliation": (
            "Scanner board stale; ticker quote fresh."
            if assessment_board_freshness["status"] == "stale"
            and price_fields["quote_freshness"] == "fresh"
            else None
        ),
        "assessment_as_of": current.get("captured_at"),
        "assessment_status": current.get("assessment_status")
        or ("assessed" if current.get("captured_at") else "unavailable"),
        "assessment_freshness": node_freshness(
            current.get("assessment_quote_time") or current.get("quote_time"), observed_now
        )
        if current.get("captured_at")
        else node_freshness(None, observed_now),
        "session_dollar_volume_estimate_usd": current.get("dollar_volume"),
        "quote_day_dollar_volume_estimate_usd": quoted_dollar_volume,
        "average_daily_dollar_volume_estimate_usd": current.get("average_dollar_volume"),
        "assessment_quote_as_of": current.get("assessment_quote_time") or current.get("quote_time"),
        "relative_volume": current.get("relative_volume"),
        "momentum_15m_pct": current.get("momentum_15m_pct"),
        "session": quote.get("session"),
        "trade_state": current.get("trade_state"),
        "trade_state_means": _TRADE_STATE_PLAIN.get(str(current.get("trade_state") or "").upper()),
        "rug_level": current.get("rug_level"),
        "rug_means": _RUG_PLAIN.get(str(current.get("rug_level") or "").lower()),
        "evidence_summary": gate.get("summary"),
        "evidence_blockers": list(gate.get("blockers") or [])[:3],
        "signals": list(current.get("signals") or [])[:4],
        "risks": risks[:4],
        "model_view": _model_view(detail),
        "halt_status": halt_status,
        "halt_resume_at": resume_at,
        "filings": filings,
        "research_report": _research_report(symbol),
        "avatar_comments": _avatar_comments(symbol),
        "community": _community_for(symbol),
        "todays_target": _todays_target(symbol),
    }


def conversation_tickers(message: InboundMessage, database: Any) -> list[str]:
    """Resolve a stock follow-up within this speaker's recent conversation."""

    if message.addresses or message.wallet_subjects or PREFETCH_LIMIT <= 0:
        return []
    explicit = resolve_tickers(database, message.text)
    if explicit:
        return explicit
    if message.reply_text:
        if reply_addresses(message.reply_text):
            return []
        symbols = resolve_tickers(database, message.reply_text, limit=8)
        if symbols:
            return symbols if len(symbols) == 1 else []
        if not message.reply_to_bot:
            return []
    if message.user_id is None or not re.search(
        r"\b(it|its|they|their|them|that|this|bounce|rebound|still)\b"
        r"|^\s*(why\b|how so\b|what changed\b|and\b|also\b|dash\s*[?!])",
        message.text,
        re.IGNORECASE,
    ):
        return []
    lines = recent_transcript(
        database,
        message.chat_id,
        limit=30,
        before_update_id=message.update_id,
        message_thread_id=message.message_thread_id,
    )
    cutoff = message.sent_at - timedelta(minutes=ENGAGEMENT_MINUTES)
    for line in reversed(lines):
        if line.get("role") != "user" or line.get("user_id") != message.user_id:
            continue
        sent_at = datetime.fromisoformat(line["sent_at"])
        if not cutoff <= sent_at <= message.sent_at:
            continue
        if reply_addresses(line["said"]):
            return []
        symbols = resolve_tickers(database, line["said"], limit=8)
        if symbols:
            return symbols if len(symbols) == 1 else []
    return []


def prefetch_for(message: InboundMessage, database: Any) -> dict[str, Any]:
    """Gather what the message points at before the model is asked anything.

    Every evidence tool is a round trip. A question that names a ticker always
    needs the same lookup first, so resolving it here turns the common question
    into one model call instead of two. When no ticker is named, the board and
    the newest entrants come back instead, which is what lets him point at a
    name rather than stall.
    """

    requested = _requested_stock_lookup(message) if PREFETCH_LIMIT else ""
    symbols = [requested] if requested else conversation_tickers(message, database)
    looked = (
        [look_up_ticker(requested, request_coverage=True)]
        if requested
        else [look_up_ticker(symbol) for symbol in symbols]
    )
    grounded: dict[str, Any] = {
        "resolved_tickers": symbols,
        "conversation_tickers": symbols,
        "looked_up": looked,
    }
    if message.wallet_subjects:
        grounded["solana_subjects"] = list(message.wallet_subjects)
    if message.addresses and not message.wallet_subjects:
        from runner_web.dash import coin_detail

        grounded["looked_up_coins"] = list(message.coin_lookups) or [
            coin_detail(address) for address in message.addresses[:5]
        ]
        grounded["forwarded_source"] = message.source
    if not looked and not message.addresses and not message.wallet_subjects:
        try:
            from runner_web.dash import market_now, recent_runners

            grounded["market"] = market_now()
            grounded["recent_runners"] = recent_runners(limit=6)
        except Exception:  # pragma: no cover - prefetch is optional grounding
            LOG.debug("Telegram prefetch grounding failed", exc_info=True)
    return grounded


def _requested_stock_lookup(message: InboundMessage) -> str:
    """Distinguish a direct lookup from a symbol inherited as context."""
    if (
        not message.addressed
        or message.addresses
        or message.wallet_subjects
        or message.forwarded
        or message.sender_is_bot
    ):
        return ""
    match = STOCK_LOOKUP_PATTERN.fullmatch(message.text)
    if not match:
        return ""
    raw = match["ticker"]
    if not (match["action"] or raw.startswith("$") or raw.isupper()):
        return ""
    symbol = normalize_ticker(raw)
    return symbol if raw.startswith("$") or symbol not in TICKER_STOPWORDS else ""


_TRADE_STATE_PLAIN = {
    "WATCH": "worth watching, nothing decided",
    "MANAGE": "already moving, handle with care",
    "AVOID": "the scanner says stay out",
    "EXIT": "the scanner says get out",
    "UNKNOWN": "not enough to say",
}
_RUG_PLAIN = {
    "low": "little sign of a trap",
    "guarded": "some warning signs",
    "high": "serious warning signs",
    "critical": "treat as a trap",
    "unknown": "not scored yet",
}


def _model_view(detail: dict[str, Any]) -> dict[str, Any] | None:
    thesis = detail.get("directional_thesis") or {}
    if not thesis.get("label"):
        return None
    return {
        "label": thesis.get("label"),
        "horizon": thesis.get("horizon"),
        "expected_return_pct": thesis.get("expected_return_pct"),
    }


def _research_report(ticker: str) -> dict[str, Any] | None:
    """The published research on this name, if there is any to quote.

    A locked report is one somebody paid for and has not released yet, so it is
    reported as existing rather than read out.
    """

    from runner_web.main import daily_report_for_ticker

    report = daily_report_for_ticker(ticker)
    if not report:
        return None
    if report.get("locked"):
        return {"exists": True, "readable": False, "note": "Someone has one, not public yet."}
    return {
        "exists": True,
        "readable": True,
        "headline": report.get("headline"),
        "thesis": report.get("thesis"),
        "catalysts": list(report.get("catalysts") or [])[:3],
        "risks": list(report.get("risks") or [])[:3],
        "unknowns": list(report.get("unknowns") or [])[:2],
        "as_of": report.get("evidence_as_of"),
    }


def _avatar_comments(ticker: str) -> list[dict[str, Any]]:
    """What other avatars have already said here, so Dash does not repeat them."""

    from runner_web.main import comments_for_ticker

    return [
        {
            "who": comment["avatar"]["name"],
            "reads_for": comment["avatar"].get("ability"),
            "said": comment["body"],
            "when": comment["created_at"],
        }
        for comment in comments_for_ticker(ticker, limit=6)
    ]


def _community_for(ticker: str) -> dict[str, Any]:
    """How many people have put a Call on this, and how those are going."""

    from runner_web.db import connection as _connection

    with _connection() as database:
        row = database.execute(
            """
            SELECT COUNT(*) AS total,
                   SUM(CASE WHEN status='active' THEN 1 ELSE 0 END) AS open_calls,
                   COUNT(DISTINCT user_id) AS callers
            FROM community_calls WHERE ticker=?
            """,
            (ticker,),
        ).fetchone()
        comments = database.execute(
            "SELECT COUNT(*) FROM ticker_comments "
            "WHERE subject_kind='stock' AND subject_key=? AND status='public'",
            (ticker,),
        ).fetchone()[0]
    return {
        "calls": int((row["total"] if row else 0) or 0),
        "open_calls": int((row["open_calls"] if row else 0) or 0),
        "callers": int((row["callers"] if row else 0) or 0),
        "comments": int(comments or 0),
    }


def _todays_target(ticker: str) -> dict[str, Any] | None:
    """Flash's saved end-of-day target for this name, and how it is doing."""

    from runner_web.db import connection as _connection

    with _connection() as database:
        row = database.execute(
            """
            SELECT target_price,direction,reason,status,close_price,reference_price,
                   report_day,reference_at,forecast_at
            FROM market_report_forecasts
            WHERE ticker=? ORDER BY report_day DESC,forecast_at DESC LIMIT 1
            """,
            (ticker,),
        ).fetchone()
    if not row:
        return None
    return {
        "report_day": row["report_day"],
        "reference_at": row["reference_at"],
        "forecast_at": row["forecast_at"],
        "price_basis": "Saved forecast entry price and its closing result for report_day",
        "target_price": row["target_price"],
        "direction": row["direction"],
        "why": row["reason"],
        "status": row["status"],
        "close_price": row["close_price"],
        "reference_price": row["reference_price"],
    }


def record_update(database: Any, payload: dict[str, Any], now: datetime | None = None) -> bool:
    """Store one update for the worker. Returns False when it is a duplicate.

    Telegram retries anything that is not answered quickly, so the webhook has to
    be cheap and repeat-safe. The update id is the identity, which makes a retry a
    no-op rather than a second reply.
    """

    update_id = payload.get("update_id")
    if not isinstance(update_id, int):
        return False
    message = payload.get("message") or payload.get("edited_message") or {}
    chat = message.get("chat") if isinstance(message, dict) else None
    inserted = database.execute(
        """
        INSERT INTO telegram_updates(
            update_id,chat_id,message_id,payload_json,status,received_at
        ) VALUES(?,?,?,?,'pending',?) ON CONFLICT(update_id) DO NOTHING
        """,
        (
            update_id,
            int(chat["id"]) if isinstance(chat, dict) and chat.get("id") is not None else None,
            int(message.get("message_id"))
            if isinstance(message, dict) and message.get("message_id") is not None
            else None,
            json.dumps(payload, separators=(",", ":")),
            _utc(now).isoformat(),
        ),
    ).rowcount
    return bool(inserted)


def pending_updates(
    database: Any, limit: int = 10, *, now: datetime | None = None
) -> list[dict[str, Any]]:
    database.execute(
        "UPDATE telegram_updates SET status='failed' WHERE status='pending' AND attempts>=?",
        (MAX_UPDATE_ATTEMPTS,),
    )
    rows = database.execute(
        """
        SELECT u.* FROM telegram_updates u WHERE u.status='pending' AND u.attempts<?
        AND NOT EXISTS (
            SELECT 1 FROM dash_research_jobs j WHERE j.id='telegram:' || CAST(u.update_id AS TEXT)
            AND j.status='pending' AND (j.next_at>? OR j.lease_until>?)
        ) AND NOT EXISTS (
            SELECT 1 FROM worker_state w WHERE w.key='telegram_retry:' || CAST(u.update_id AS TEXT)
            AND w.value>?
        ) ORDER BY u.update_id LIMIT ?
        """,
        (MAX_UPDATE_ATTEMPTS, *([_utc(now).isoformat()] * 3), max(1, limit)),
    ).fetchall()
    return [dict(row) for row in rows]


def defer_update(database: Any, update_id: int, until: datetime, now: datetime) -> None:
    database.execute(
        "INSERT INTO worker_state(key,value,updated_at) VALUES(?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
        (f"telegram_retry:{update_id}", until.isoformat(), now.isoformat()),
    )


def finish_update(
    database: Any,
    update_id: int,
    status: str,
    *,
    error: str | None = None,
    now: datetime | None = None,
) -> str:
    row = database.execute(
        """
        UPDATE telegram_updates
        SET status=CASE WHEN ?='pending' AND attempts+1>=? THEN 'failed' ELSE ? END,
            attempts=attempts+1,last_error=?,handled_at=?
        WHERE update_id=? RETURNING status
        """,
        (status, MAX_UPDATE_ATTEMPTS, status, error, _utc(now).isoformat(), update_id),
    ).fetchone()
    final_status = row["status"] if row else status
    if final_status != "pending":
        database.execute("DELETE FROM worker_state WHERE key=?", (f"telegram_retry:{update_id}",))
    return final_status


def record_action(
    database: Any,
    message: InboundMessage,
    action: str,
    detail: str | None,
    now: datetime | None = None,
) -> bool:
    """Log what the cheetah did. The unique index makes a repeat a no-op."""

    return bool(
        database.execute(
            """
            INSERT INTO telegram_chat_actions(
                id,chat_id,message_id,update_id,action,detail,acted_at
            ) VALUES(?,?,?,?,?,?,?) ON CONFLICT DO NOTHING
            """,
            (
                secrets.token_urlsafe(10),
                message.chat_id,
                message.message_id,
                message.update_id,
                action,
                (detail or "")[: MAX_TEXT_CHARS if action == "reply" else 500] or None,
                _utc(now).isoformat(),
            ),
        ).rowcount
    )


def room_chat_id() -> int | None:
    """The group explicitly configured to receive proactive desk notes."""
    try:
        chat_id = int(os.getenv("TELEGRAM_ROOM_CHAT_ID", ""))
    except ValueError:
        return None
    return chat_id if chat_id < 0 else None


def recent_transcript(
    database: Any,
    chat_id: int,
    limit: int = 12,
    *,
    before_update_id: int | None = None,
    message_thread_id: int | None = None,
) -> list[dict[str, Any]]:
    """Recent messages and their saved replies, grouped in conversation order."""

    before = " AND u.update_id<?" if before_update_id is not None else ""
    rows = database.execute(
        f"""
        SELECT u.payload_json,a.detail AS reply,a.acted_at
        FROM telegram_updates u
        LEFT JOIN telegram_chat_actions a ON a.update_id=u.update_id AND a.action='reply'
        WHERE u.chat_id=? AND u.status IN ('handled','skipped'){before}
        ORDER BY u.update_id DESC LIMIT ?
        """,
        (chat_id, *((before_update_id,) if before_update_id is not None else ()), max(1, limit)),
    ).fetchall()
    lines: list[dict[str, Any]] = []
    for row in reversed(rows):
        try:
            payload = json.loads(str(row["payload_json"]))
        except (TypeError, ValueError):
            continue
        message = payload.get("message") or payload.get("edited_message") or {}
        topic_id = message.get("message_thread_id") if message.get("is_topic_message") else None
        if topic_id != message_thread_id:
            continue
        sender = message.get("from") if isinstance(message.get("from"), dict) else {}
        text = str(message.get("text") or message.get("caption") or "").strip()
        if not text:
            continue
        lines.append(
            {
                "who": str(sender.get("first_name") or sender.get("username") or "someone"),
                "said": text[:400],
                "role": "user",
                "user_id": sender.get("id"),
                "sent_at": datetime.fromtimestamp(
                    int(message.get("date") or 0), tz=UTC
                ).isoformat(),
            }
        )
        if row["reply"]:
            lines.append({"who": "Dash", "role": "assistant", "said": str(row["reply"])[:3500]})
    return lines
