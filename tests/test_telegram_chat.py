from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from runner_web import db
from runner_web import telegram_chat as chat
from runner_web.db import connection, init_db

NOW = datetime(2026, 9, 11, 15, 0, tzinfo=UTC)
CHAT = -1002222222222
ALICE = 4242
BOT_ID = 7849797828
BOT = "DashRATiBot"


@pytest.fixture(autouse=True)
def chat_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_PATH", tmp_path / "chat.db")
    init_db()


def _update(
    text: str,
    *,
    update_id: int = 1,
    user_id: int | None = ALICE,
    mention: bool = False,
    reply_to_bot: bool = False,
    chat_type: str = "supergroup",
    is_bot: bool = False,
) -> dict:
    entities = []
    body = text
    if mention:
        body = f"@{BOT} {text}"
        entities = [{"type": "mention", "offset": 0, "length": len(BOT) + 1}]
    message: dict = {
        "message_id": 900 + update_id,
        "date": int(NOW.timestamp()),
        "chat": {"id": CHAT, "type": chat_type},
        "from": {"id": user_id, "first_name": "Alice", "is_bot": is_bot},
        "text": body,
    }
    if entities:
        message["entities"] = entities
    if reply_to_bot:
        message["reply_to_message"] = {"from": {"id": BOT_ID, "is_bot": True}}
    return {"update_id": update_id, "message": message}


def _parse(payload: dict):
    return chat.parse_update(payload, bot_username=BOT, bot_id=BOT_ID)


def test_a_plain_group_message_is_read_but_not_addressed():
    message = _parse(_update("anyone watching MSGM"))

    assert message is not None
    assert message.addressed is False
    assert message.user_name == "Alice"
    assert message.chat_id == CHAT


def test_a_mention_and_a_reply_both_count_as_addressing():
    assert _parse(_update("you awake", mention=True)).addressed is True
    assert _parse(_update("and this", reply_to_bot=True)).addressed is True
    assert _parse(_update("and this", reply_to_bot=True)).reply_to_bot is True


def test_tickers_are_picked_out_of_the_text():
    message = _parse(_update("what about $msgm and $VTAK and $msgm again"))

    assert message.tickers == ("MSGM", "VTAK")


def test_a_bare_known_symbol_resolves_like_a_cashtag():
    with connection() as database:
        database.execute(
            "INSERT INTO sec_companies(cik,ticker,name,exchange,refreshed_at) "
            "VALUES(?,?,?,'NASDAQ',?)",
            (1, "MSGM", "Motorsport Games", NOW.isoformat()),
        )
        assert chat.resolve_tickers(database, "what is MSGM doing") == ["MSGM"]
        assert chat.resolve_tickers(database, "$msgm again") == ["MSGM"]


def test_bare_words_that_are_not_known_symbols_are_left_alone():
    with connection() as database:
        assert chat.resolve_tickers(database, "the CEO said IT and DD were fine") == []
        assert chat.resolve_tickers(database, "watching ZZZZ") == []


def test_trial_language_keeps_amd_as_a_medical_term():
    with connection() as database:
        database.execute(
            "INSERT INTO sec_companies(cik,ticker,name,exchange,refreshed_at) "
            "VALUES(?,?,?,'NASDAQ',?)",
            (1, "AMD", "Advanced Micro Devices", NOW.isoformat()),
        )
        assert chat.resolve_tickers(database, "Second Phase 3 wet AMD trial") == []
        assert chat.resolve_tickers(database, "dry AMD treatment") == []
        assert chat.resolve_tickers(database, "What about AMD?") == ["AMD"]
        assert chat.resolve_tickers(database, "Compare $AMD with wet AMD trial stocks") == ["AMD"]


def _save_turn(database, payload, reply=""):
    chat.record_update(database, payload, NOW)
    chat.finish_update(database, payload["update_id"], "handled", now=NOW)
    if reply:
        chat.record_action(database, _parse(payload), "reply", reply, NOW)


def test_eypt_followups_refresh_the_same_stock(monkeypatch):
    calls = []
    monkeypatch.setattr(
        chat,
        "look_up_ticker",
        lambda ticker: calls.append(ticker) or {"ticker": ticker, "price": len(calls)},
    )
    with connection() as database:
        _save_turn(database, _update("What do you think about $EYPT?"), "$EYPT last 0.53.")
        for index, text in enumerate(
            [
                "It missed its main goal in a second Phase 3 wet AMD trial",
                "Short term bounce possible? They are cutting 53% of workforce",
                "Dash ??",
            ],
            start=2,
        ):
            payload = _update(text, update_id=index)
            grounded = chat.prefetch_for(_parse(payload), database)
            assert grounded["conversation_tickers"] == ["EYPT"]
            assert grounded["looked_up"] == [{"ticker": "EYPT", "price": index - 1}]
            _save_turn(database, payload, "Still watching.")
    assert calls == ["EYPT", "EYPT", "EYPT"]


@pytest.mark.parametrize(
    ("history", "followup", "expected"),
    [
        ("$EYPT", "$MSGM instead", ["MSGM"]),
        ("$EYPT", "What's moving across the market?", []),
        ("$EYPT and $MSGM", "Can it bounce?", []),
        ("$EYPT", "Thanks!", []),
    ],
)
def test_context_follows_an_explicit_topic(history, followup, expected):
    with connection() as database:
        _save_turn(database, _update(history))
        message = _parse(_update(followup, update_id=2))
        assert chat.conversation_tickers(message, database) == expected


@pytest.mark.parametrize("boundary", ["speaker", "chat", "topic", "expired", "future"])
def test_context_stays_with_the_recent_speaker_and_topic(boundary):
    original = _update("$EYPT")
    followup = _update("Can it bounce?", update_id=2)
    if boundary == "speaker":
        original["message"]["from"]["id"] = ALICE + 1
    elif boundary == "chat":
        original["message"]["chat"]["id"] = CHAT - 1
    elif boundary == "topic":
        original["message"]["message_thread_id"] = 55
        original["message"]["is_topic_message"] = True
    elif boundary == "expired":
        original["message"]["date"] -= (chat.ENGAGEMENT_MINUTES + 1) * 60
    else:
        original["update_id"] = 3
    with connection() as database:
        _save_turn(database, original, "$EYPT is moving.")
        assert chat.conversation_tickers(_parse(followup), database) == []


def test_other_speakers_keep_their_own_topic():
    with connection() as database:
        _save_turn(database, _update("$EYPT"))
        _save_turn(database, _update("$MSGM", update_id=2, user_id=ALICE + 1))
        followup = _parse(_update("Can it bounce?", update_id=3))
        assert chat.conversation_tickers(followup, database) == ["EYPT"]


def test_an_explicit_reply_supplies_the_subject():
    payload = _update("Can it bounce?", reply_to_bot=True)
    payload["message"]["message_thread_id"] = 55
    payload["message"]["is_topic_message"] = True
    payload["message"]["reply_to_message"]["text"] = "$EYPT last 0.53."
    message = _parse(payload)
    assert message.reply_text == "$EYPT last 0.53."
    assert message.message_thread_id == 55
    with connection() as database:
        assert chat.conversation_tickers(message, database) == ["EYPT"]


def test_a_reply_to_dash_keeps_the_subject_when_his_reply_omits_the_ticker():
    payload = _update("Short term bounce possible?", update_id=3, reply_to_bot=True)
    payload["message"]["reply_to_message"]["text"] = "Second Phase 3 miss. Last 0.52."
    payload["message"]["message_thread_id"] = 901
    with connection() as database:
        _save_turn(database, _update("What about $EYPT?"), "$EYPT last 0.53.")
        _save_turn(database, _update("It missed its trial", update_id=2))
        assert chat.conversation_tickers(_parse(payload), database) == ["EYPT"]


def test_a_coin_topic_ends_the_previous_stock_subject():
    with connection() as database:
        _save_turn(database, _update("$EYPT"))
        _save_turn(database, _update(CA, update_id=2))
        assert (
            chat.conversation_tickers(_parse(_update("Can it bounce?", update_id=3)), database)
            == []
        )
        assert chat.conversation_tickers(_parse(_update(CA, update_id=3)), database) == []


def test_prefetch_looks_up_a_named_ticker(monkeypatch):
    from runner_web import telegram_chat

    calls: list[str] = []
    monkeypatch.setattr(
        telegram_chat,
        "look_up_ticker",
        lambda symbol: calls.append(symbol) or {"ticker": symbol, "known": True},
    )
    message = _parse(_update("$msgm is moving"))

    with connection() as database:
        grounded = telegram_chat.prefetch_for(message, database)

    assert calls == ["MSGM"]
    assert grounded["looked_up"] == [{"ticker": "MSGM", "known": True}]
    assert "market" not in grounded


def test_an_addressed_ticker_search_requests_server_coverage(monkeypatch):
    from runner_web import main, quotes, stock_coverage

    monkeypatch.setattr(main, "_public_ticker_detail_data", lambda _: None)
    monkeypatch.setattr(quotes, "market_mark", lambda symbol, *, refresh: None)

    with connection() as database:
        chat.prefetch_for(_parse(_update("$NEW-A is moving")), database)
        assert stock_coverage.stock_lookup_status("NEW-A") is None
        result = chat.prefetch_for(_parse(_update("look up new.a", mention=True)), database)

    assert result["resolved_tickers"] == ["NEW-A"]
    assert result["looked_up"][0]["stock_coverage"]["status"] == "pending"
    assert stock_coverage.stock_lookup_status("NEW-A")["status"] == "pending"


def test_prefetch_hands_over_the_board_when_no_ticker_is_named(monkeypatch):
    from runner_web import dash, telegram_chat

    monkeypatch.setattr(dash, "market_now", lambda: {"session": "Pre-market"})
    monkeypatch.setattr(dash, "recent_runners", lambda limit=8: {"count": 0, "entries": []})
    message = _parse(_update("whats moving"))

    with connection() as database:
        grounded = telegram_chat.prefetch_for(message, database)

    assert grounded["looked_up"] == []
    assert grounded["market"] == {"session": "Pre-market"}
    assert grounded["recent_runners"] == {"count": 0, "entries": []}


@pytest.mark.parametrize(
    "payload",
    [
        {"update_id": 1},
        {"update_id": 1, "message": {"chat": {"id": 1, "type": "private"}, "text": "hi"}},
        {"update_id": 1, "message": {"chat": {"id": 1, "type": "channel"}, "text": "hi"}},
    ],
)
def test_updates_the_cheetah_should_not_see_are_dropped(payload):
    assert _parse(payload) is None


def test_another_bot_is_ignored():
    assert _parse(_update("beep", is_bot=True)) is None


def test_the_cheetah_ignores_the_room_until_it_is_addressed():
    with connection() as database:
        plain = chat.attention_for(database, _parse(_update("just chatting")), NOW)
    assert plain.consider is False
    assert plain.reason == "not_addressed"


def test_being_addressed_opens_a_run_that_covers_later_messages():
    with connection() as database:
        first = chat.attention_for(database, _parse(_update("hey", mention=True, update_id=1)), NOW)
        assert first.consider is True
        assert first.reason == "addressed"
        chat.open_engagement(database, CHAT, ALICE, NOW)

        later = NOW + timedelta(minutes=1)
        followup = chat.attention_for(database, _parse(_update("and also", update_id=2)), later)

    assert followup.consider is True
    assert followup.reason == "engaged"


def test_a_run_is_spent_after_a_few_replies():
    later = NOW + timedelta(minutes=1)
    with connection() as database:
        chat.open_engagement(database, CHAT, ALICE, NOW)
        for _ in range(chat.ENGAGEMENT_REPLIES):
            chat.spend_engagement(database, CHAT, ALICE, later)
        spent = chat.attention_for(database, _parse(_update("still there", update_id=9)), later)

    assert spent.consider is False
    assert spent.reason == "not_addressed"


def test_a_run_expires_on_its_own():
    with connection() as database:
        chat.open_engagement(database, CHAT, ALICE, NOW)
        stale = NOW + timedelta(minutes=chat.ENGAGEMENT_MINUTES + 1)
        expired = chat.attention_for(database, _parse(_update("hello", update_id=3)), stale)

    assert expired.consider is False


def test_holding_with_stop_mutes_that_person():
    with connection() as database:
        chat.open_engagement(database, CHAT, ALICE, NOW)
        chat.mute_engagement(database, CHAT, ALICE, NOW)
        soon = NOW + timedelta(minutes=1)
        muted = chat.attention_for(database, _parse(_update("oi", mention=True, update_id=4)), soon)

    assert muted.consider is False
    assert muted.reason == "muted"


def test_a_mute_lifts_after_its_window():
    with connection() as database:
        chat.open_engagement(database, CHAT, ALICE, NOW)
        chat.mute_engagement(database, CHAT, ALICE, NOW)
        after = NOW + timedelta(minutes=chat.MUTE_MINUTES + 1)
        lifted = chat.attention_for(
            database, _parse(_update("hi", mention=True, update_id=5)), after
        )

    assert lifted.consider is True


def _log_reply(database, update_id: int, at: datetime) -> None:
    chat.record_action(database, _parse(_update("x", update_id=update_id)), "reply", "hi", at)


def test_a_cooldown_holds_the_cheetah_back_right_after_it_speaks():
    with connection() as database:
        chat.open_engagement(database, CHAT, ALICE, NOW)
        _log_reply(database, 100, NOW)
        straight_after = NOW + timedelta(seconds=max(1, chat.REPLY_COOLDOWN_SECONDS - 5))
        blocked = chat.attention_for(
            database, _parse(_update("again", update_id=6)), straight_after
        )
    assert blocked.consider is False
    assert blocked.reason == "cooldown"


def test_a_direct_mention_outranks_the_cooldown():
    """Two people asking at once must both get a look.

    The cooldown exists to stop the cheetah talking over a room that is not
    talking to him. Applied to a mention it turns into ignoring a question.
    """

    with connection() as database:
        _log_reply(database, 101, NOW)
        straight_after = NOW + timedelta(seconds=1)
        asked = chat.attention_for(
            database, _parse(_update("are you online", mention=True, update_id=7)), straight_after
        )
    assert asked.consider is True
    assert asked.reason == "addressed"


def test_an_hourly_budget_caps_the_cheetah():
    with connection() as database:
        for index in range(chat.REPLIES_PER_HOUR):
            _log_reply(database, 200 + index, NOW - timedelta(minutes=30))
        capped = chat.attention_for(
            database, _parse(_update("more", mention=True, update_id=7)), NOW
        )
    assert capped.consider is False
    assert capped.reason == "hourly_budget"


def test_an_hourly_turn_budget_counts_holds_and_reacts_too():
    with connection() as database:
        for index in range(chat.TURNS_PER_HOUR):
            action = ("hold", "react")[index % 2]
            chat.record_action(
                database,
                _parse(_update("x", update_id=300 + index)),
                action,
                None,
                NOW - timedelta(minutes=30),
            )
        capped = chat.attention_for(
            database, _parse(_update("more", mention=True, update_id=8)), NOW
        )
        later = chat.attention_for(
            database,
            _parse(_update("more", mention=True, update_id=9)),
            NOW + timedelta(minutes=31),
        )
    assert capped.consider is False
    assert capped.reason == "hourly_turn_budget"
    assert later.consider is True


def test_an_update_is_stored_once_however_often_telegram_retries():
    payload = _update("hello")
    with connection() as database:
        assert chat.record_update(database, payload, NOW) is True
        assert chat.record_update(database, payload, NOW) is False
        stored = database.execute("SELECT COUNT(*) FROM telegram_updates").fetchone()[0]
    assert stored == 1


def test_an_action_is_recorded_once_per_update():
    message = _parse(_update("hello"))
    with connection() as database:
        assert chat.record_action(database, message, "reply", "hi", NOW) is True
        assert chat.record_action(database, message, "reply", "hi", NOW) is False


def test_the_transcript_reads_oldest_first_and_skips_empty_messages():
    with connection() as database:
        for index, text in enumerate(["first", "second", "third"], start=1):
            chat.record_update(database, _update(text, update_id=index), NOW)
        chat.record_update(
            database,
            {"update_id": 50, "message": {"chat": {"id": CHAT, "type": "supergroup"}}},
            NOW,
        )
        database.execute("UPDATE telegram_updates SET status='handled'")
        lines = chat.recent_transcript(database, CHAT)

    assert [line["said"] for line in lines] == ["first", "second", "third"]
    assert {line["who"] for line in lines} == {"Alice"}


def test_transcript_pairs_replies_with_questions_and_stops_at_the_current_turn():
    with connection() as database:
        _save_turn(database, _update("What about $EYPT?"), "$EYPT last 0.53.")
        _save_turn(database, _update("Can it bounce?", update_id=2), "Watching the volume.")
        _save_turn(database, _update("Later question", update_id=3), "Later answer")
        lines = chat.recent_transcript(database, CHAT, before_update_id=3)
    assert [(line["role"], line["said"]) for line in lines] == [
        ("user", "What about $EYPT?"),
        ("assistant", "$EYPT last 0.53."),
        ("user", "Can it bounce?"),
        ("assistant", "Watching the volume."),
    ]


def test_transcript_reads_the_selected_telegram_topic():
    with connection() as database:
        _save_turn(database, _update("Main room"), "Main reply")
        payload = _update("Topic question", update_id=2)
        payload["message"]["message_thread_id"] = 55
        payload["message"]["is_topic_message"] = True
        _save_turn(database, payload, "Topic reply")
        lines = chat.recent_transcript(database, CHAT, message_thread_id=55)
    assert [line["said"] for line in lines] == ["Topic question", "Topic reply"]


def _client():
    from starlette.testclient import TestClient

    from runner_web import main as web_main

    return TestClient(web_main.app, base_url=web_main.APP_ORIGIN)


def test_the_webhook_is_invisible_without_a_configured_secret(monkeypatch):
    from runner_web import main as web_main

    monkeypatch.setattr(web_main, "TELEGRAM_WEBHOOK_SECRET", "")
    client = _client()
    try:
        response = client.post("/telegram/webhook", json=_update("hi"))
    finally:
        client.close()

    assert response.status_code == 404


def test_the_webhook_rejects_a_wrong_or_missing_secret(monkeypatch):
    from runner_web import main as web_main

    monkeypatch.setattr(web_main, "TELEGRAM_WEBHOOK_SECRET", "correct-horse")
    client = _client()
    try:
        missing = client.post("/telegram/webhook", json=_update("hi"))
        wrong = client.post(
            "/telegram/webhook",
            json=_update("hi"),
            headers={"X-Telegram-Bot-Api-Secret-Token": "battery-staple"},
        )
    finally:
        client.close()

    assert missing.status_code == 404
    assert wrong.status_code == 404
    with connection() as database:
        assert database.execute("SELECT COUNT(*) FROM telegram_updates").fetchone()[0] == 0


def test_the_webhook_stores_an_update_and_a_retry_changes_nothing(monkeypatch):
    from runner_web import main as web_main

    monkeypatch.setattr(web_main, "TELEGRAM_WEBHOOK_SECRET", "correct-horse")
    headers = {"X-Telegram-Bot-Api-Secret-Token": "correct-horse"}
    client = _client()
    try:
        first = client.post("/telegram/webhook", json=_update("hello"), headers=headers)
        retry = client.post("/telegram/webhook", json=_update("hello"), headers=headers)
    finally:
        client.close()

    assert first.status_code == 200
    assert retry.status_code == 200
    with connection() as database:
        assert database.execute("SELECT COUNT(*) FROM telegram_updates").fetchone()[0] == 1


def test_malformed_bodies_are_refused(monkeypatch):
    from runner_web import main as web_main

    monkeypatch.setattr(web_main, "TELEGRAM_WEBHOOK_SECRET", "correct-horse")
    headers = {"X-Telegram-Bot-Api-Secret-Token": "correct-horse"}
    client = _client()
    try:
        broken = client.post("/telegram/webhook", content=b"{not json", headers=headers)
        listy = client.post("/telegram/webhook", json=[1, 2, 3], headers=headers)
    finally:
        client.close()

    assert broken.status_code == 400
    assert listy.status_code == 400


class _Sent:
    def __init__(self) -> None:
        self.replies: list[tuple[int, str, int | None]] = []
        self.reactions: list[tuple[int, int, str]] = []


@pytest.fixture
def wired(monkeypatch):
    from runner_web import main as web_main

    sent = _Sent()
    monkeypatch.setattr(web_main, "_telegram_identity", lambda: (BOT, BOT_ID))
    monkeypatch.setattr(
        web_main,
        "telegram_config_from_env",
        lambda: __import__("runner_web.telegram", fromlist=["TelegramConfig"]).TelegramConfig(
            bot_token="token", chat_id=str(CHAT)
        ),
    )
    monkeypatch.setattr(
        web_main,
        "send_telegram_reply",
        lambda config, chat_id, text, reply_to_message_id=None, **_: sent.replies.append(
            (chat_id, text, reply_to_message_id)
        ),
    )
    monkeypatch.setattr(
        web_main,
        "set_telegram_reaction",
        lambda config, chat_id, message_id, emoji: sent.reactions.append(
            (chat_id, message_id, emoji)
        ),
    )
    return sent


def test_an_unaddressed_message_costs_nothing_and_says_nothing(wired, monkeypatch):
    from runner_web import main as web_main

    calls: list[Any] = []
    with connection() as database:
        chat.record_update(database, _update("just talking amongst ourselves"), NOW)

    result = web_main.run_telegram_chat(lambda *args: calls.append(args) or {}, at=NOW)

    assert calls == []
    assert result["skipped"] == 1
    assert wired.replies == []


def test_being_addressed_earns_a_reply_and_opens_a_run(wired):
    from runner_web import main as web_main

    with connection() as database:
        chat.record_update(database, _update("what is MSGM doing", mention=True), NOW)

    result = web_main.run_telegram_chat(
        lambda message, transcript: {"action": "reply", "text": "hiss. it is moving"}, at=NOW
    )

    assert result["replied"] == 1
    assert wired.replies == [(CHAT, "hiss. it is moving", 901)]
    with connection() as database:
        run = chat.engagement_for(database, CHAT, ALICE)
    assert run["replies_left"] == chat.ENGAGEMENT_REPLIES - 1


def test_group_prose_uses_the_same_evidence_validation(monkeypatch):
    web_main = _no_prefetch(monkeypatch)
    responses = iter(
        [
            {"choices": [{"message": {"content": f"{CA} is running."}, "finish_reason": "stop"}]},
            {
                "choices": [
                    {"message": {"content": "I need a fresh lookup."}, "finish_reason": "stop"}
                ]
            },
        ]
    )
    monkeypatch.setattr(web_main, "_telegram_chat_completion", lambda body: next(responses))
    result = web_main._generate_telegram_turn(_parse(_update("what now", mention=True)), [])
    assert result["text"] == "I need a fresh lookup."
    assert result["research"]["outcome"] == "answered"


def test_lost_group_acknowledgement_is_terminal_and_never_resends(wired, monkeypatch):
    from runner_web import dash_jobs
    from runner_web import main as web_main
    from runner_web.telegram import TelegramDeliveryError

    with connection() as database:
        chat.record_update(database, _update("hey", mention=True), NOW)
    claim = dash_jobs.claim("telegram:1", "chat:test", "chat", NOW)
    answer = {"action": "reply", "text": "A frozen answer."}
    dash_jobs.finish("telegram:1", claim["token"], "chat:test", answer, {}, NOW)
    sends = []

    def uncertain(*args, **kwargs):
        sends.append(args[2])
        assert kwargs["confirmed"] is True
        raise TelegramDeliveryError("uncertain")

    monkeypatch.setattr(web_main, "send_telegram_reply", uncertain)
    result = web_main.run_telegram_chat(lambda *args: answer, at=NOW)
    web_main.run_telegram_chat(lambda *args: answer, at=NOW + timedelta(minutes=5))
    assert result["delivery_uncertain"] == 1
    assert sends == ["A frozen answer."]
    with connection() as database:
        row = database.execute("SELECT status,last_error FROM telegram_updates").fetchone()
    assert row["status"] == "failed" and row["last_error"] == "telegram_uncertain"
    assert (
        dash_jobs.completed_result("telegram:1", "chat:test")["delivery"]["status"] == "uncertain"
    )


def test_group_rate_limit_waits_then_retries_once(wired, monkeypatch):
    from runner_web import main as web_main
    from runner_web.telegram import TelegramDeliveryError

    with connection() as database:
        chat.record_update(database, _update("hey", mention=True), NOW)
    calls = []

    def sender(*args, **kwargs):
        calls.append(args[2])
        if len(calls) == 1:
            raise TelegramDeliveryError("retry", retry_after=120)
        return 42

    monkeypatch.setattr(web_main, "send_telegram_reply", sender)

    def generate(*args):
        return {"action": "reply", "text": "An answer."}

    assert web_main.run_telegram_chat(generate, at=NOW)["delivery_retry"] == 1
    assert web_main.run_telegram_chat(generate, at=NOW + timedelta(seconds=119))["seen"] == 0
    assert web_main.run_telegram_chat(generate, at=NOW + timedelta(seconds=121))["replied"] == 1
    assert calls == ["An answer.", "An answer."]


def test_chat_timestamps_follow_generation_and_acknowledgement(wired, monkeypatch):
    from runner_web import main as web_main

    instant = [NOW]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant[0]

    monkeypatch.setattr(web_main, "datetime", Clock)
    with connection() as database:
        chat.record_update(database, _update("hey", mention=True), NOW)

    def generate(*args):
        instant[0] += timedelta(seconds=40)
        return {"action": "reply", "text": "An answer."}

    def send(*args, **kwargs):
        instant[0] += timedelta(seconds=5)
        return 42

    monkeypatch.setattr(web_main, "send_telegram_reply", send)
    web_main.run_telegram_chat(generate)
    with connection() as database:
        handled = database.execute("SELECT handled_at FROM telegram_updates").fetchone()[0]
        acted = database.execute("SELECT acted_at FROM telegram_chat_actions").fetchone()[0]
    assert handled == acted == (NOW + timedelta(seconds=45)).isoformat()


def test_exhausted_chat_errors_are_terminal(wired):
    from runner_web import main as web_main

    with connection() as database:
        chat.record_update(database, _update("hey", mention=True), NOW)

    def fail(*args):
        raise RuntimeError("private failure")

    for i in range(chat.MAX_UPDATE_ATTEMPTS + 1):
        web_main.run_telegram_chat(fail, at=NOW + timedelta(minutes=i))
    with connection() as database:
        row = database.execute("SELECT status,attempts,last_error FROM telegram_updates").fetchone()
    assert row["status"] == "failed" and row["attempts"] == chat.MAX_UPDATE_ATTEMPTS
    assert row["last_error"] == "RuntimeError"


def test_group_followup_history_only_contains_the_short_reply(wired):
    from runner_web import main as web_main

    text = "My take: the move needs stronger volume. " * 35
    text += "I would change my mind if fresh volume supported the breakout."
    with connection() as database:
        chat.record_update(database, _update("Explain your take", mention=True), NOW)
    result = web_main.run_telegram_chat(
        lambda message, transcript: {"action": "reply", "text": text}, at=NOW
    )
    assert result["replied"] == 1
    with connection() as database:
        transcript = chat.recent_transcript(database, CHAT, before_update_id=2)
    assert (
        transcript[-1]["said"]
        == "My take: the move needs stronger volume. ".strip()
        + " My take: the move needs stronger volume."
    )
    assert "breakout" not in transcript[-1]["said"]


def test_every_mention_in_one_backlog_gets_an_answer(wired):
    """A batch of updates is not one instant.

    Telegram delivers a backlog in a burst, so a tick can carry several
    messages. Judging them all against a single timestamp made each one look
    simultaneous with the reply before it, and the cooldown ate the lot.
    """

    from runner_web import main as web_main

    with connection() as database:
        chat.record_update(database, _update("whats up", mention=True, update_id=1), NOW)
        chat.record_update(database, _update("you there", update_id=2), NOW)
        chat.record_update(database, _update("are you online", mention=True, update_id=3), NOW)

    result = web_main.run_telegram_chat(
        lambda message, transcript: {"action": "reply", "text": f"hiss at {message.update_id}"}
    )

    assert result["replied"] == 2
    assert [text for _, text, _ in wired.replies] == ["hiss at 1", "hiss at 3"]


def test_a_spent_tick_leaves_model_turns_pending_but_still_skips(wired, monkeypatch):
    from runner_web import main as web_main

    monkeypatch.setattr(web_main, "TELEGRAM_TICK_SECONDS", 0)
    calls: list[Any] = []
    with connection() as database:
        chat.record_update(database, _update("hi", mention=True, update_id=1), NOW)
        chat.record_update(database, _update("chatter", update_id=2), NOW)

    result = web_main.run_telegram_chat(lambda *a: calls.append(a) or {"action": "hold"}, at=NOW)

    assert calls == []
    assert result["skipped"] == 1
    with connection() as database:
        rows = {
            r["update_id"]: r["status"]
            for r in database.execute("SELECT update_id,status FROM telegram_updates").fetchall()
        }
    assert rows == {1: "pending", 2: "skipped"}


def test_a_passed_over_message_records_why(wired):
    from runner_web import main as web_main

    with connection() as database:
        chat.record_update(database, _update("nothing to do with the bot"), NOW)

    web_main.run_telegram_chat(lambda *args: {"action": "hold"}, at=NOW)

    with connection() as database:
        row = database.execute(
            "SELECT status,last_error FROM telegram_updates WHERE update_id=1"
        ).fetchone()
    assert row["status"] == "skipped"
    assert row["last_error"] == "not_addressed"


def test_the_cheetah_can_react_instead_of_speaking(wired):
    from runner_web import main as web_main

    with connection() as database:
        chat.record_update(database, _update("look at this", mention=True), NOW)

    result = web_main.run_telegram_chat(
        lambda message, transcript: {"action": "react", "emoji": "👀"}, at=NOW
    )

    assert result["reacted"] == 1
    assert wired.reactions == [(CHAT, 901, "👀")]
    assert wired.replies == []


def test_holding_with_stop_silences_the_cheetah_for_that_person(wired):
    from runner_web import main as web_main

    with connection() as database:
        chat.record_update(database, _update("not now please", mention=True), NOW)

    result = web_main.run_telegram_chat(
        lambda message, transcript: {"action": "hold", "why": "asked to stop", "stop": True},
        at=NOW,
    )

    assert result["held"] == 1
    assert wired.replies == []
    with connection() as database:
        later = NOW + timedelta(minutes=1)
        follow = chat.attention_for(
            database, _parse(_update("hey", mention=True, update_id=2)), later
        )
    assert follow.consider is False
    assert follow.reason == "muted"


def test_a_failed_turn_leaves_the_update_for_another_go(wired):
    from runner_web import main as web_main

    def explode(message, transcript):
        raise RuntimeError("provider down")

    with connection() as database:
        chat.record_update(database, _update("hey", mention=True), NOW)

    web_main.run_telegram_chat(explode, at=NOW)

    with connection() as database:
        row = database.execute("SELECT status,attempts,last_error FROM telegram_updates").fetchone()
    assert row["status"] == "pending"
    assert row["attempts"] == 1
    assert row["last_error"] == "RuntimeError"


def test_without_a_model_the_cheetah_holds(wired):
    from runner_web import main as web_main

    with connection() as database:
        chat.record_update(database, _update("hey", mention=True), NOW)

    result = web_main.run_telegram_chat(None, at=NOW)

    assert result["held"] == 1
    assert wired.replies == []


def _tool_turn(name: str, arguments: dict[str, Any], call_id: str = "call-1") -> dict[str, Any]:
    return {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": call_id,
                            "type": "function",
                            "function": {
                                "name": name,
                                "arguments": json.dumps(arguments),
                            },
                        }
                    ],
                }
            }
        ]
    }


def test_the_turn_hands_the_model_what_was_prefetched(monkeypatch):
    from runner_web import main as web_main

    monkeypatch.setattr(
        web_main,
        "telegram_prefetch_for",
        lambda message, database: {
            "resolved_tickers": ["MSGM"],
            "looked_up": [{"ticker": "MSGM", "known": True}],
        },
    )
    calls: list[dict[str, Any]] = []

    def completion(body):
        calls.append(body)
        return _tool_turn("reply", {"text": "MSGM is moving."})

    monkeypatch.setattr(web_main, "_telegram_chat_completion", completion)

    decision = web_main._generate_telegram_turn(_parse(_update("$msgm", mention=True)), [])

    assert {key: decision[key] for key in ("action", "text")} == {
        "action": "reply",
        "text": "MSGM is moving.",
    }
    assert len(calls) == 1
    request = json.loads(json.dumps(calls[0]))
    system_message = request["messages"][0]
    assert system_message["role"] == "system"
    assert isinstance(system_message["content"], str)
    assert "world state" in system_message["content"]
    assert "plain text" in system_message["content"]
    assert "already_looked_up" in calls[0]["messages"][1]["content"]


def test_a_reply_that_names_an_unlooked_ticker_gets_one_chance_to_correct(monkeypatch):
    from runner_web import main as web_main

    with connection() as database:
        database.execute(
            "INSERT INTO sec_companies(cik,ticker,name,exchange,refreshed_at) "
            "VALUES(?,?,?,'NASDAQ',?)",
            (1, "MSGM", "Motorsport Games", NOW.isoformat()),
        )
    monkeypatch.setattr(
        web_main,
        "telegram_prefetch_for",
        lambda message, database: {"resolved_tickers": [], "looked_up": []},
    )
    scripted = [
        _tool_turn("reply", {"text": "MSGM is up 30%."}),
        _tool_turn("reply", {"text": "That stock still needs a fresh lookup."}, call_id="call-2"),
    ]
    calls: list[dict[str, Any]] = []

    def completion(body):
        calls.append(body)
        return scripted.pop(0)

    monkeypatch.setattr(web_main, "_telegram_chat_completion", completion)

    decision = web_main._generate_telegram_turn(
        _parse(_update("what about that one", mention=True)), []
    )

    assert {key: decision[key] for key in ("action", "text")} == {
        "action": "reply",
        "text": "That stock still needs a fresh lookup.",
    }
    assert len(calls) == 2


CA = "7GCihgDB8fe6KNjn2MYtkzZcRjQy3t9GHdC8uHYmW2hr"


def test_a_reply_makes_addresses_copyable_and_links_the_coin_page():
    body, preview = chat.format_reply(
        f"watch {CA} <here> & $BONK",
        origin="https://runners.test/",
        coins={CA: "chain-abc"},
        tickers=set(),
    )

    assert f"<code>{CA}</code>" in body
    # Text around the markup is escaped, and an unknown cashtag stays text.
    assert "&lt;here&gt; &amp; $BONK" in body
    assert body.endswith(
        '<a href="https://runners.test/memecoins/coin/chain-abc">Open the coin page</a>'
    )
    assert preview == "https://runners.test/memecoins/coin/chain-abc"


def test_an_address_gets_its_own_line():
    body, _ = chat.format_reply(
        f"New launch {CA}, up 40% on thin volume. Hiss.",
        origin="https://runners.test",
        coins={},
        tickers=set(),
    )

    assert body == f"New launch\n<code>{CA}</code>,\nup 40% on thin volume. Hiss."


def test_an_address_already_on_its_own_line_is_left_alone():
    text = f"Watching this one:\n{CA}\nno flags yet"
    body, _ = chat.format_reply(text, origin="https://runners.test", coins={}, tickers=set())

    assert body == f"Watching this one:\n<code>{CA}</code>\nno flags yet"


def test_a_reply_links_stocks_with_pages_and_unfurls_the_first():
    body, preview = chat.format_reply(
        "MSGM and $msgm, not CEO", origin="https://runners.test", coins={}, tickers={"MSGM"}
    )

    assert body == (
        '<a href="https://runners.test/stock/MSGM">MSGM</a> and '
        '<a href="https://runners.test/stock/MSGM">$msgm</a>, not CEO'
    )
    assert preview == "https://runners.test/stock/MSGM"


def test_an_unknown_address_is_still_copyable_but_not_linked():
    body, preview = chat.format_reply(CA, origin="https://runners.test", coins={}, tickers=set())

    assert body == f"<code>{CA}</code>"
    assert preview == ""


def test_only_stocks_with_a_page_are_linked():
    with connection() as database:
        database.execute(
            "INSERT INTO sec_companies(cik,ticker,name,exchange,refreshed_at) "
            "VALUES(?,?,?,'NASDAQ',?)",
            (1, "MSGM", "Motorsport Games", NOW.isoformat()),
        )
        assert chat.page_tickers(database, "$MSGM beats $BONK") == {"MSGM"}


def test_only_verified_shared_stock_coverage_resolves_bare_tickers():
    stamp = NOW.isoformat()
    with connection() as database:
        database.executemany(
            "INSERT INTO stock_coverage(ticker,status,requested_at,updated_at,"
            "next_lookup_at,next_quote_at) VALUES(?,?,?,?,?,?)",
            [
                ("FOUND", "covered", stamp, stamp, stamp, stamp),
                ("WAITING", "pending", stamp, stamp, stamp, stamp),
            ],
        )
        assert chat.resolve_tickers(database, "FOUND and WAITING") == ["FOUND"]
        assert chat.page_tickers(database, "$FOUND and $WAITING") == {"FOUND"}


def test_the_room_gets_a_formatted_reply(wired, monkeypatch):
    from runner_web import main as web_main

    calls = []
    monkeypatch.setattr(
        web_main,
        "send_telegram_reply",
        lambda config, chat_id, text, **kwargs: calls.append((text, kwargs)),
    )
    monkeypatch.setattr(
        web_main,
        "memecoin_market",
        lambda **_: {"rows": [{"id": "chain-abc", "token_address": CA}]},
    )
    with connection() as database:
        chat.record_update(database, _update("anything new?", mention=True), NOW)

    web_main.run_telegram_chat(
        lambda message, transcript: {"action": "reply", "text": f"look at {CA}"}, at=NOW
    )

    text, kwargs = calls[0]
    assert text == f"look at {CA}"
    assert f"<code>{CA}</code>" in kwargs["html"]
    assert kwargs["preview_url"].endswith("/memecoins/coin/chain-abc")


def test_a_coin_off_the_live_board_still_links_to_its_saved_page(wired, monkeypatch):
    from runner_web import main as web_main
    from runner_web.market_actors import coin_subject_key

    calls = []
    monkeypatch.setattr(
        web_main,
        "send_telegram_reply",
        lambda config, chat_id, text, **kwargs: calls.append(kwargs),
    )
    monkeypatch.setattr(web_main, "memecoin_market", lambda **_: {"rows": []})
    saved = coin_subject_key(CA)
    with connection() as database:
        database.execute(
            "INSERT INTO memecoin_assets(coin_id,quote_json,collected_at,run_id) VALUES(?,?,?,?)",
            (saved, "{}", NOW.isoformat(), "run"),
        )
        chat.record_update(database, _update("anything new?", mention=True), NOW)

    web_main.run_telegram_chat(
        lambda message, transcript: {"action": "reply", "text": f"look at {CA}"}, at=NOW
    )

    assert calls[0]["preview_url"].endswith(f"/memecoins/coin/{saved}")


def _no_prefetch(monkeypatch):
    from runner_web import main as web_main

    monkeypatch.setattr(
        web_main,
        "telegram_prefetch_for",
        lambda message, database: {"resolved_tickers": [], "looked_up": []},
    )
    return web_main


def test_a_reply_that_names_an_unlooked_address_gets_one_chance_to_correct(monkeypatch):
    web_main = _no_prefetch(monkeypatch)
    scripted = [
        _tool_turn("reply", {"text": f"{CA} is running."}),
        _tool_turn("reply", {"text": "I have not looked at that coin."}, call_id="call-2"),
    ]
    calls: list[dict[str, Any]] = []

    def completion(body):
        calls.append(body)
        return scripted.pop(0)

    monkeypatch.setattr(web_main, "_telegram_chat_completion", completion)

    decision = web_main._generate_telegram_turn(_parse(_update("what now", mention=True)), [])

    assert {key: decision[key] for key in ("action", "text")} == {
        "action": "reply",
        "text": "I have not looked at that coin.",
    }
    assert len(calls) == 2


def test_a_missing_tool_action_retries_the_turn(monkeypatch):
    web_main = _no_prefetch(monkeypatch)
    scripted = [{"choices": []}, _tool_turn("reply", {"text": "Checking that question."})]
    monkeypatch.setattr(web_main, "_telegram_chat_completion", lambda body: scripted.pop(0))

    result = web_main._generate_telegram_turn(_parse(_update("$EYPT", mention=True)), [])

    assert {key: result[key] for key in ("action", "text")} == {
        "action": "reply",
        "text": "Checking that question.",
    }
    assert scripted == []


def test_repeated_missing_actions_keep_research_pending(monkeypatch):
    web_main = _no_prefetch(monkeypatch)
    calls = []
    monkeypatch.setattr(
        web_main, "_telegram_chat_completion", lambda body: calls.append(body) or {"choices": []}
    )

    result = web_main._generate_telegram_turn(_parse(_update("$EYPT", mention=True)), [])

    assert result["action"] == "retry" and result["why"] == "research_pending"
    assert result["research"]["stop_reason"] == "empty_response"
    assert result["research"]["failures"][0]["tool"] == "complete"
    assert len(calls) == 2


@pytest.mark.parametrize("writer", ["tools", "decision"])
def test_both_reply_paths_receive_the_followup_lookup(monkeypatch, writer):
    from runner_web import main as web_main
    from runner_web.dash_decisions import TurnPlan

    monkeypatch.setattr(chat, "look_up_ticker", lambda ticker: {"ticker": ticker, "price": 0.52})
    with connection() as database:
        _save_turn(database, _update("What about $EYPT?"), "$EYPT last 0.53.")
        transcript = chat.recent_transcript(database, CHAT, before_update_id=2)
    message = _parse(_update("Short term bounce possible?", update_id=2))
    contexts = []

    def completion(body):
        contexts.append(json.loads(body["messages"][1]["content"]))
        if writer == "tools":
            return _tool_turn("reply", {"text": "$EYPT last 0.52."})
        return {"choices": [{"message": {"content": "$EYPT last 0.52."}}]}

    monkeypatch.setattr(web_main, "_telegram_chat_completion", completion)
    if writer == "tools":
        result = web_main._generate_telegram_turn(message, transcript)
    else:
        result = web_main._write_telegram_reply(message, transcript, TurnPlan("reply", "test"), NOW)
    assert {key: result[key] for key in ("action", "text")} == {
        "action": "reply",
        "text": "$EYPT last 0.52.",
    }
    assert len(contexts) == 1
    assert contexts[0]["already_looked_up"]["looked_up"] == [{"ticker": "EYPT", "price": 0.52}]
    assert contexts[0]["room"]["recent"][1]["role"] == "assistant"


def test_an_address_the_model_expanded_is_not_corrected(monkeypatch):
    web_main = _no_prefetch(monkeypatch)
    monkeypatch.setattr(web_main, "dash_expand", lambda node: {"found": False})
    scripted = [
        _tool_turn("expand", {"node": f"coin:{CA}"}),
        _tool_turn("reply", {"text": f"{CA} is running."}, call_id="call-2"),
    ]
    calls: list[dict[str, Any]] = []

    def completion(body):
        calls.append(body)
        return scripted.pop(0)

    monkeypatch.setattr(web_main, "_telegram_chat_completion", completion)

    decision = web_main._generate_telegram_turn(_parse(_update("what now", mention=True)), [])

    assert {key: decision[key] for key in ("action", "text")} == {
        "action": "reply",
        "text": f"{CA} is running.",
    }
    assert len(calls) == 2


def test_a_rerun_turn_does_not_repeat_a_comment(monkeypatch):
    web_main = _no_prefetch(monkeypatch)
    made: list[str] = []

    def comment(ticker, body, at=None):
        made.append(ticker)
        return {"ok": True, "comment_id": f"c{len(made)}"}

    monkeypatch.setattr(web_main, "dash_comment", comment)
    monkeypatch.setattr(web_main, "dash_expand", lambda node: {"known": True, "price": 2})
    message = _parse(_update("say something", mention=True))

    for _ in range(2):
        scripted = [
            _tool_turn("expand", {"node": "ticker:MSGM"}, call_id="lookup"),
            _tool_turn("comment_on_ticker", {"ticker": "MSGM", "body": "hiss"}),
            _tool_turn("react", {"emoji": "x"}, call_id="call-2"),
        ]
        monkeypatch.setattr(
            web_main, "_telegram_chat_completion", lambda body, s=scripted: s.pop(0)
        )
        web_main._generate_telegram_turn(message, [])

    assert made == ["MSGM"]


def test_the_worker_only_touches_the_wallet_when_there_is_work(wired, monkeypatch):
    import asyncio

    from runner_web import main as web_main

    wallets: list[int] = []
    monkeypatch.setattr(web_main, "dash_wallet", lambda *a, **k: wallets.append(1) or {})

    def drain(*a, **k):
        with connection() as database:
            database.execute("UPDATE telegram_updates SET status='handled'")
        return {}

    monkeypatch.setattr(web_main, "run_telegram_chat", drain)
    monkeypatch.setattr(web_main, "TELEGRAM_WALLET_IDLE_SECONDS", 10_000)
    sleeps = {"n": 0}
    real_sleep = asyncio.sleep

    async def fake_sleep(seconds):
        sleeps["n"] += 1
        if sleeps["n"] > 4:
            raise asyncio.CancelledError
        await real_sleep(0)

    monkeypatch.setattr(web_main.asyncio, "sleep", fake_sleep)
    with connection() as database:
        chat.record_update(database, _update("hi", mention=True, update_id=1), NOW)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(web_main.telegram_chat_worker())

    # The first pass has work; later passes stay inside the idle window.
    assert len(wallets) == 1


def test_detailed_chat_requires_a_direct_message():
    from dataclasses import replace

    group = _parse(_update("give me the full analysis", mention=True))
    assert not chat.verbose_chat_requested(group)
    private = replace(group, chat_type="private")
    assert chat.verbose_chat_requested(private)
    assert not chat.verbose_chat_requested(replace(private, text="How's it going?"))
