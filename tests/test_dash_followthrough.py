from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import timedelta
from io import BytesIO
from urllib.error import HTTPError

import pytest

from runner_watch.edgar import EdgarClient
from runner_watch.ingestion import SourceFetch
from runner_watch.source_catalog import DEFAULT_SOURCE_POLICIES
from runner_web import dash_jobs, dash_research, dash_sources, db, main
from runner_web.db import connection, init_db
from runner_web.ingestion import record_source_fetch, register_source
from runner_web.telegram import TelegramConfig, TelegramDeliveryError, send_reply
from tests.test_dash_research import NOW, SCOPE, run, thesis, turn


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_PATH", tmp_path / "followthrough.db")
    monkeypatch.setenv("TELEGRAM_CHANNEL_INTERVAL_SECONDS", "0")
    init_db()


def job(identity="desk-test"):
    with connection() as database:
        return dict(
            database.execute("SELECT * FROM dash_research_jobs WHERE id=?", (identity,)).fetchone()
        )


def desk(monkeypatch, sender):
    monkeypatch.setattr(main, "DASH_DESK_NOTES_ENABLED", True)
    monkeypatch.setattr(main, "DASH_DECISIONS_ENABLED", False)
    monkeypatch.setattr(main, "OPENROUTER_API_KEY", "fixture")
    monkeypatch.setenv("TELEGRAM_API_TOKEN", "fixture")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "fixture")
    monkeypatch.setattr(main, "telegram_room_chat_id", lambda: -100)
    monkeypatch.setattr(main, "dash_world", lambda *a: {"changes": {"any": False}})
    monkeypatch.setattr(main, "send_telegram_reply", sender)


def test_confirmed_reply_preserves_the_selected_preview():
    payloads = []

    def receive(request, **kwargs):
        payloads.append(json.loads(request.data))
        return BytesIO(b'{"ok":true,"result":{"message_id":42}}')

    receipt = send_reply(
        TelegramConfig("fixture", "-100"),
        -100,
        "A finding.",
        html="<b>A finding.</b>",
        preview_url="https://app.test/stock/TEST",
        confirmed=True,
        opener=receive,
    )
    assert receipt == 42
    assert payloads[0]["link_preview_options"] == {
        "url": "https://app.test/stock/TEST",
        "prefer_large_media": True,
    }


def test_restart_resumes_evidence_then_commits_note_and_finding_together():
    reads = []
    with pytest.raises(StopIteration):
        run(
            [
                turn(("expand", {"node": "ticker:TEST"})),
                turn(("remember_thesis", thesis(status="closed"))),
            ],
            job_key="desk-test",
            job_chat_id=-100,
            expand=lambda node: reads.append(node) or {"price": 2},
            proactive=True,
        )
    assert dash_research.notebook(SCOPE, NOW) == []
    assert json.loads(job()["state_json"])["notes"]["ticker:TEST"]["status"] == "closed"
    result, _ = run(
        [
            turn(("expand", {"node": "ticker:TEST"})),
            turn(("reply", {"text": "The new volume changed my view."})),
        ],
        job_key="desk-test",
        job_chat_id=-100,
        proactive=True,
        expand=lambda node: pytest.fail("The saved recent check is available"),
        at_override=NOW + timedelta(minutes=1),
    )
    assert result["action"] == "reply"
    assert reads == ["ticker:TEST"]
    assert dash_research.notebook(SCOPE, NOW)[0]["status"] == "closed"
    with connection() as database:
        assert database.execute("SELECT COUNT(*) FROM telegram_outbox").fetchone()[0] == 1
    again, requests = run([], job_key="desk-test", job_chat_id=-100, proactive=True)
    assert again == result and requests == []


def test_research_completion_records_outcome_and_finish_time():
    finished = NOW + timedelta(seconds=42)
    result, _ = run(
        [turn(("reply", {"text": "The evidence supports waiting."}))],
        job_key="desk-test",
        clock=lambda: finished,
    )
    assert result["research"]["outcome"] == "answered"
    assert result["research"]["status"] == "complete"
    assert result["research"]["attempts"] == 1
    assert result["research"]["started_at"] == NOW.isoformat()
    assert result["research"]["completed_at"] == finished.isoformat()
    assert job()["updated_at"] == finished.isoformat()
    assert json.loads(job()["result_json"]) == result


def test_terminal_research_failure_stays_distinct_from_reply_delivery(monkeypatch):
    monkeypatch.setattr(dash_jobs, "MAX_ATTEMPTS", 1)
    result, _ = run([{}, {}], job_key="desk-test")
    assert result["action"] == "reply"
    assert result["research"]["outcome"] == "incomplete"
    assert result["research"]["stop_reason"] == "empty_response"
    assert job()["status"] == "complete"
    again, requests = run([], job_key="desk-test")
    assert again == result
    assert requests == []


def test_failed_attempt_backoff_starts_when_the_attempt_finishes():
    finished = NOW + timedelta(seconds=40)
    result, _ = run([{}, {}], job_key="desk-test", clock=lambda: finished)
    assert result["action"] == "retry"
    assert job()["updated_at"] == finished.isoformat()
    assert job()["next_at"] == (finished + timedelta(seconds=60)).isoformat()
    assert dash_jobs.claim("desk-test", SCOPE, "chat", NOW + timedelta(seconds=61)) is None


def test_desk_failure_remains_visible_and_does_not_send(monkeypatch):
    desk(monkeypatch, lambda *a, **k: pytest.fail("No completed finding"))
    monkeypatch.setattr(dash_jobs, "MAX_ATTEMPTS", 1)
    monkeypatch.setattr(main, "_telegram_chat_completion", lambda body: {"choices": []})
    result = main.post_dash_desk_note(at=NOW)
    assert result["status"] == "research_incomplete"
    assert result["research"]["outcome"] == "incomplete"
    assert result["research"]["stop_reason"] == "empty_response"
    assert dash_jobs.active_desk_key(SCOPE) is None


def test_reasoning_context_returns_only_to_the_model():
    first = turn(("expand", {"node": "board"}))
    message = first["choices"][0]["message"]
    reasoning = {
        "reasoning": "private test reasoning",
        "reasoning_content": "private provider reasoning",
        "reasoning_details": [{"type": "reasoning.encrypted", "data": "opaque-signature"}],
    }
    message.update(reasoning, provider_internal="must not be forwarded")
    result, requests = run(
        [first, turn(("reply", {"text": "The check is complete."}))], job_key="desk-test"
    )
    assistant = requests[1]["messages"][2]
    for key, value in reasoning.items():
        assert assistant[key] == value
    assert "provider_internal" not in assistant
    serialized = json.dumps([result, job()])
    assert "private test reasoning" not in serialized
    assert "private provider reasoning" not in serialized
    assert "opaque-signature" not in serialized


def test_atomic_queue_failure_preserves_the_original_due_note(monkeypatch):
    dash_research.save_thesis(
        SCOPE, thesis(), {"ticker:TEST": {"price": 1}}, NOW - timedelta(hours=2)
    )
    monkeypatch.setattr(
        dash_jobs, "enqueue_cards", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("queue"))
    )
    with pytest.raises(RuntimeError, match="queue"):
        run(
            [
                turn(("expand", {"node": "ticker:TEST"})),
                turn(
                    ("remember_thesis", thesis(status="closed")),
                    ("reply", {"text": "The view changed."}),
                ),
            ],
            job_key="desk-test",
            job_chat_id=-100,
            proactive=True,
        )
    assert dash_research.notebook(SCOPE, NOW)[0]["status"] == "watching"
    assert job()["status"] == "pending"


def test_delivery_retries_the_frozen_finding_after_review_closes(monkeypatch):
    run(
        [
            turn(("expand", {"node": "ticker:TEST"})),
            turn(
                ("remember_thesis", thesis(status="closed")),
                ("reply", {"text": "My view changed."}),
            ),
        ],
        job_key="desk-test",
        job_chat_id=-100,
        proactive=True,
    )
    calls = []

    def sender(*args, **kwargs):
        calls.append(args[2])
        assert kwargs["confirmed"] is True
        if len(calls) == 1:
            raise TelegramDeliveryError("retry", retry_after=60)
        return 42

    desk(monkeypatch, sender)
    monkeypatch.setattr(
        main, "_generate_desk_note", lambda world: pytest.fail("Finding already saved")
    )
    assert main.post_dash_desk_note(at=NOW)["status"] == "retry"
    assert main.post_dash_desk_note(at=NOW + timedelta(minutes=2))["status"] == "sent"
    assert calls == ["My view changed.", "My view changed."]
    assert main.post_dash_desk_note(at=NOW + timedelta(hours=2))["status"] == "quiet"
    with connection() as database:
        assert database.execute("SELECT message_id FROM telegram_outbox").fetchone()[0] == 42


def test_uncertain_delivery_retains_a_finding_for_receipt_review(monkeypatch):
    run(
        [turn(("expand", {"node": "board"})), turn(("reply", {"text": "A useful finding."}))],
        job_key="desk-test",
        job_chat_id=-100,
        proactive=True,
    )
    desk(monkeypatch, lambda *a, **k: None)
    assert main.post_dash_desk_note(at=NOW)["status"] == "uncertain"
    with connection() as database:
        row = database.execute("SELECT status,text FROM telegram_outbox").fetchone()
        assert row["status"] == "uncertain" and row["text"] == "A useful finding."


def test_unavailable_review_and_ready_finding_finish_independently():
    for node in ("ticker:GONE", "ticker:TEST", "ticker:LATER"):
        dash_research.save_thesis(
            SCOPE, thesis(node), {node: {"price": 1}}, NOW - timedelta(hours=2)
        )
    result, _ = run(
        [
            turn(("expand", {"node": "ticker:GONE"}), ("expand", {"node": "ticker:TEST"})),
            turn(
                (
                    "finish_review",
                    {
                        "node": "ticker:GONE",
                        "outcome": "deferred_source",
                        "reason": "Source is unavailable.",
                    },
                ),
                ("remember_thesis", thesis()),
                (
                    "reply",
                    {
                        "text": (
                            "The fresh evidence supports my view.\n"
                            "[review:ticker:TEST]\n[review:ticker:GONE]"
                        )
                    },
                ),
            ),
        ],
        proactive=True,
        expand=lambda n: {"known": False} if n.endswith("GONE") else {"price": 2},
    )
    assert result["action"] == "reply"
    notes = {n["node"]: n for n in dash_research.notebook(SCOPE, NOW)}
    assert notes["ticker:GONE"]["review_outcome"] == "deferred_source"
    assert notes["ticker:TEST"]["review_outcome"] == "finding_ready"
    assert notes["ticker:LATER"]["review_outcome"] == "incomplete"
    assert notes["ticker:LATER"]["reviewed_at"] == (NOW - timedelta(hours=2)).isoformat()


def test_empty_model_output_preserves_unfinished_review():
    dash_research.save_thesis(
        SCOPE, thesis(), {"ticker:TEST": {"price": 1}}, NOW - timedelta(hours=2)
    )
    empty = {"choices": [{"message": {"content": ""}}]}
    result, _ = run([empty, empty], proactive=True, allow_text=True)
    assert result["why"] == "research_incomplete"
    assert dash_research.notebook(SCOPE, NOW)[0]["review_outcome"] == "incomplete"


def test_job_claim_and_spending_limit(monkeypatch):
    first = dash_jobs.claim("desk-test", SCOPE, "desk", NOW)
    assert dash_jobs.claim("desk-test", SCOPE, "desk", NOW) is None
    dash_jobs.release("desk-test", first["token"], NOW)
    monkeypatch.setattr(dash_jobs, "MAX_ATTEMPTS", 1)
    result, requests = run(
        [],
        job_key="desk-test",
        job_chat_id=-100,
        proactive=True,
        at_override=NOW + timedelta(minutes=2),
    )
    assert result["why"] == "research_incomplete" and requests == []
    assert job()["status"] == "complete"


def store_source(*, url=None, text=None, ticker="TEST"):
    url = url or "https://www.sec.gov/Archives/edgar/data/1/000000000126000001/exhibit.htm"
    stamp = NOW.isoformat()
    with connection() as database:
        database.execute(
            "INSERT INTO sec_filings(accession,cik,ticker,company,form,kind,sentiment,score,title,"
            "filed_at,filing_url,created_at,updated_at) "
            "VALUES(?,1,?,'Test','8-K','filing','neutral',"
            "0,'Contract terms',?,?,?,?) ON CONFLICT DO NOTHING",
            (ticker, ticker, stamp, url.rsplit("/", 1)[0] + "/index.htm", stamp, stamp),
        )
    register_source(
        next(
            p for p in DEFAULT_SOURCE_POLICIES if p.source == "sec" and p.feed == "filing_document"
        )
    )
    record_source_fetch(
        replace(
            SourceFetch.success(
                source="sec",
                feed="filing_document",
                locator=url,
                started_at=NOW,
                payload=(
                    text
                    or "<html><p>A pilot contract.</p>"
                    "<p>Payment terms: $5 million after acceptance.</p>"
                    "<p>Acceptance requires regulatory approval.</p></html>"
                ).encode(),
                content_type="text/html",
            ),
            finished_at=NOW,
        )
    )
    return url


def test_source_passages_include_terms_dates_and_exact_version():
    url = store_source()
    listing = dash_sources.list_sources("TEST")
    assert len(listing["sources"]) == 1
    ref = listing["sources"][0]
    read = dash_sources.read_source(ref, "payment terms")
    assert read["source_url"] == url and read["published_at"] == NOW.isoformat()
    assert "Payment terms: $5 million after acceptance." in str(read["passages"])
    assert "regulatory approval" in str(read["passages"])
    assert read["content_hash"] == ref["content_hash"]
    rendered, missing = dash_sources.render_citations(
        "My view " + read["citation"], {"source:" + ref["evidence_id"]: read}
    )
    assert url in rendered and not missing


def test_source_access_tracks_approval_and_ticker_identity():
    store_source()
    assert dash_sources.list_sources("OTHER")["sources"] == []
    ref = dash_sources.list_sources("TEST")["sources"][0]
    with connection() as database:
        database.execute(
            "UPDATE source_registry SET display_policy='internal_review_only' WHERE source='sec'"
        )
    assert dash_sources.list_sources("TEST")["sources"] == []
    assert "error" in dash_sources.read_source(ref, "payment")


def test_source_read_requires_a_listed_id_and_citations_require_a_passage():
    result, requests = run(
        [
            turn(("read_source", {"evidence_id": "guess", "question": "payment"})),
            turn(("reply", {"text": "A claim [source:guess]"})),
            turn(("reply", {"text": "The source check remains open."})),
        ]
    )
    assert "returned by list_sources" in requests[1]["messages"][-1]["content"]
    assert "Read the cited sources" in requests[2]["messages"][-1]["content"]
    assert result["text"] == "The source check remains open."


def test_full_source_tool_path_saves_reference_with_the_view():
    store_source()
    ref = dash_sources.list_sources("TEST")["sources"][0]
    result, _ = run(
        [
            turn(("expand", {"node": "ticker:TEST"}), ("list_sources", {"ticker": "TEST"})),
            turn(("read_source", {"evidence_id": ref["evidence_id"], "question": "payment"})),
            turn(
                ("remember_thesis", thesis()),
                (
                    "reply",
                    {
                        "text": "The payment depends on approval. [source:"
                        + ref["evidence_id"]
                        + "]\n[review:ticker:TEST]"
                    },
                ),
            ),
        ],
        at_override=NOW + timedelta(days=1),
    )
    assert ref["source_url"] in result["text"]
    assert (
        dash_research.notebook(SCOPE, NOW + timedelta(days=1))[0]["source_references"][0][
            "content_hash"
        ]
        == ref["content_hash"]
    )


def test_confirmed_reply_handles_rate_limits_and_parse_fallback():
    config = TelegramConfig("fixture", "-100")

    def limited(request, **kw):
        raise HTTPError(
            request.full_url, 429, "limited", {}, BytesIO(b'{"parameters":{"retry_after":120}}')
        )

    with pytest.raises(TelegramDeliveryError) as caught:
        send_reply(config, -100, "Finding", confirmed=True, opener=limited)
    assert caught.value.status == "retry" and caught.value.retry_after == 120
    payloads = []

    def receive(request, **kw):
        payloads.append(json.loads(request.data))
        if len(payloads) == 1:
            return BytesIO(b'{"ok":false,"error_code":400,"description":"parse error"}')
        return BytesIO(b'{"ok":true,"result":{"message_id":123}}')

    assert (
        send_reply(config, -100, "Finding", html="<b>Finding</b>", confirmed=True, opener=receive)
        == 123
    )
    assert payloads[0]["parse_mode"] == "HTML" and "parse_mode" not in payloads[1]


@pytest.mark.parametrize("intermediate", [False, True])
def test_old_checkpoint_keeps_context_and_refreshes_market_evidence(intermediate):
    with pytest.raises(StopIteration):
        run([turn(("expand", {"node": "ticker:TEST"}))], job_key="chat-test")
    if intermediate:
        with pytest.raises(StopIteration):
            run(
                [turn(("expand", {"node": "ticker:TEST"}))],
                job_key="chat-test",
                at_override=NOW + timedelta(minutes=4),
            )
    reads = []
    result, requests = run(
        [
            turn(("expand", {"node": "ticker:TEST"})),
            turn(("reply", {"text": "The latest check supports caution."})),
        ],
        job_key="chat-test",
        at_override=NOW + timedelta(minutes=6),
        expand=lambda node: reads.append(node) or {"price": 3},
    )
    assert result["action"] == "reply" and reads == ["ticker:TEST"]
    context = json.loads(requests[0]["messages"][1]["content"])
    assert context["earlier_checks"]["ticker:TEST"]["price"] == 2
    assert "ticker:TEST" not in context["collected_evidence"]


def test_exhausted_research_keeps_the_prior_view_open(monkeypatch):
    dash_research.save_thesis(
        SCOPE, thesis(), {"ticker:TEST": {"price": 1}}, NOW - timedelta(hours=2)
    )
    monkeypatch.setattr(dash_jobs, "MAX_ATTEMPTS", 1)
    result, _ = run(
        [
            turn(("expand", {"node": "ticker:TEST"})),
            turn(("remember_thesis", thesis(status="closed", thesis="A changed view."))),
        ],
        job_key="desk-test",
        job_chat_id=-100,
        proactive=True,
    )
    assert result["why"] == "research_incomplete"
    note = dash_research.notebook(SCOPE, NOW)[0]
    assert note["status"] == "watching" and note["thesis"] == thesis()["thesis"]
    assert note["pending_view"]["thesis"] == "A changed view."
    assert note["review_outcome"] == "incomplete"
    assert job()["status"] == "complete"


def test_restart_after_a_lost_lease_reclaims_one_research_job():
    old = dash_jobs.claim("desk-test", SCOPE, "desk", NOW)
    new = dash_jobs.claim("desk-test", SCOPE, "desk", NOW + timedelta(minutes=6))
    assert new["token"] != old["token"]
    with pytest.raises(RuntimeError, match="lease"):
        dash_jobs.finish("desk-test", old["token"], SCOPE, {"action": "hold"}, {}, NOW)
    assert job()["status"] == "pending"


def test_quiet_review_retains_its_outcome_beside_a_material_finding():
    for node in ("ticker:TEST", "ticker:QUIET"):
        dash_research.save_thesis(
            SCOPE, thesis(node), {node: {"price": 1}}, NOW - timedelta(hours=2)
        )
    run(
        [
            turn(("expand", {"node": "ticker:TEST"}), ("expand", {"node": "ticker:QUIET"})),
            turn(
                (
                    "finish_review",
                    {"node": "ticker:QUIET", "outcome": "reviewed_quiet", "reason": "Same view."},
                ),
                ("remember_thesis", thesis()),
                (
                    "reply",
                    {"text": "A useful change.\n[review:ticker:TEST]\n[review:ticker:QUIET]"},
                ),
            ),
        ],
        proactive=True,
    )
    notes = {n["node"]: n for n in dash_research.notebook(SCOPE, NOW)}
    assert notes["ticker:QUIET"]["review_outcome"] == "reviewed_quiet"
    assert notes["ticker:TEST"]["review_outcome"] == "finding_ready"


def test_document_version_and_approval_are_both_required():
    url = store_source()
    ref = dash_sources.list_sources("TEST")["sources"][0]
    with connection() as database:
        database.execute(
            "INSERT INTO source_documents(source,source_url,content_hash,content_type,content,"
            "first_collected_at,last_collected_at) VALUES('sec',?,'unapproved','text/plain',?,?,?)",
            (url, b"Unreviewed replacement", NOW.isoformat(), NOW.isoformat()),
        )
    listed = dash_sources.list_sources("TEST")["sources"]
    assert len(listed) == 1 and listed[0]["content_hash"] == ref["content_hash"]
    assert "error" in dash_sources.read_source({**ref, "content_hash": "unapproved"}, "replacement")


def test_document_size_budget_covers_compressed_content(monkeypatch):
    store_source(text="<p>" + "Large document. " * 1000 + "</p>")
    ref = dash_sources.list_sources("TEST")["sources"][0]
    monkeypatch.setattr(dash_sources, "MAX_SEC_RESPONSE_BYTES", 1000)
    assert "smaller stored extract" in dash_sources.read_source(ref, "document")["error"]


def test_large_sec_body_returns_small_passages_from_the_verified_version(monkeypatch):
    monkeypatch.setattr(dash_sources, "MAX_DOCUMENT_BYTES", 1000)
    store_source(
        text="<html><p>"
        + "Background. " * 1000
        + "</p><p>Milestone payment: $2 million.</p><p>Subject to regulatory approval.</p></html>"
    )
    listing = dash_sources.list_sources("TEST")
    assert listing["filings"][0]["text_status"] == "ready"
    read = dash_sources.read_source(listing["sources"][0], "milestone payment")
    assert read["query_matched"] and read["partial"]
    assert len(read["passages"]) == 3
    assert "regulatory approval" in read["passages"][-1]["text"]


def test_filing_lookup_queues_missing_primary_text_and_worker_makes_it_readable():
    url = store_source()
    with connection() as database:
        database.execute("DELETE FROM source_documents")
    first = dash_sources.list_sources("TEST", at=NOW)
    assert first["sources"] == [] and first["filings"][0]["text_status"] == "queued"

    class Edgar:
        def filing_document_text(self, filing):
            assert filing.accession == "TEST"
            return store_source(), ""

    assert dash_sources.archive_queued_filings(Edgar(), at=NOW) == 1
    assert dash_sources.archive_queued_filings(Edgar(), at=NOW) == 0
    ready = dash_sources.list_sources("TEST", at=NOW)
    assert ready["filings"][0]["text_status"] == "ready"
    assert dash_sources.read_source(ready["sources"][0], "payment")["source_url"] == url


def test_ticker_filing_queues_and_cites_standalone_edgar_document(monkeypatch):
    from runner_web import telegram_chat

    accession = "0001477932-26-007314"
    prefix = "https://www.sec.gov/Archives/edgar/data/1590715/000147793226007314/"
    index_url = prefix + accession + "-index.htm"
    body_url = prefix + "arec_8ka.htm"
    event = {
        "accession": accession,
        "form": "8-K/A",
        "filed_at": NOW.isoformat(),
        "title": "Form 8-K/A",
        "filing_url": index_url,
        "evidence_text": "Open the filing for details.",
    }
    with connection() as database:
        database.execute(
            "INSERT INTO sec_filings(accession,cik,ticker,company,form,kind,sentiment,score,title,"
            "filed_at,filing_url,created_at,updated_at) "
            "VALUES(?,1590715,'AREC','American Resources','8-K/A','filing','neutral',"
            "0,'Form 8-K/A',?,?,?,?)",
            (accession, NOW.isoformat(), index_url, NOW.isoformat(), NOW.isoformat()),
        )
    monkeypatch.setattr(main, "_public_ticker_detail_data", lambda _: {"events": [event]})
    monkeypatch.setattr("runner_web.quotes.market_mark", lambda _: None)
    assert telegram_chat.look_up_ticker("AREC")["filings"][0]["text_status"] == "queued"

    index = (
        '<table summary="Document Format Files">'
        f'<tr><td>1</td><td>Current report</td><td><a href="/ix?doc='
        f'{body_url.removeprefix("https://www.sec.gov")}">'
        "arec_8ka.htm</a></td><td>8-K/A</td></tr>"
        f'<tr><td></td><td>Complete submission</td><td><a href="{prefix}{accession}.txt">'
        "Full submission</a></td><td></td></tr></table>"
    ).encode()
    body = (
        b"<html><p>Explanatory Note</p><p>This amendment corrects the reference to the "
        b"annual report for the fiscal year ended December 31, 2024.</p>"
        b"<p>Item 4.02 Non-Reliance on Previously-Issued Financial Statements</p>"
        b"<p>The Audit Committee determined that the consolidated financial statements for "
        b"the year ended December 31, 2025 should no longer be relied upon.</p>"
        b"<p>The required restatement was identified during a reaudit of the company's "
        b"consolidated financial statements.</p></html>"
    )
    requested = []

    def download(request, timeout):
        requested.append(request.full_url)
        return BytesIO({index_url: index, body_url: body}[request.full_url])

    monkeypatch.setattr("runner_watch.edgar.urllib.request.urlopen", download)
    client = EdgarClient(fetch_recorder=record_source_fetch, max_requests_per_second=1_000_000)
    assert dash_sources.archive_queued_filings(client, at=main.now()) == 1
    assert requested == [index_url, body_url]
    looked = telegram_chat.look_up_ticker("AREC")
    (preview,) = looked["filings"]
    assert preview["text_status"] == "ready" and preview["source_url"] == body_url
    assert preview["what"].startswith("Item 4.02")
    assert len(preview["passages"]) == 3
    assert "corrects" in preview["passages"][0]["text"]
    assert "no longer be relied upon" in preview["passages"][1]["text"]

    result, _ = run(
        [turn(("reply", {"text": "The filing describes a restatement " + preview["citation"]}))],
        evidence={"ticker:AREC": looked},
    )
    assert body_url in result["text"]
    result, _ = run(
        [
            turn(("read_source", {"evidence_id": preview["evidence_id"], "question": "reaudit"})),
            turn(("reply", {"text": "The filing describes a reaudit " + preview["citation"]})),
        ],
        evidence={"ticker:AREC": looked},
    )
    assert body_url in result["text"]

    with connection() as database:
        database.execute("UPDATE source_registry SET enabled=0 WHERE source='sec'")
    assert "passages" not in telegram_chat.look_up_ticker("AREC")["filings"][0]


def test_filing_fetch_failure_reports_retry_and_preserves_filing_identity():
    url = store_source()
    with connection() as database:
        database.execute("DELETE FROM source_documents")
    event = {"accession": "TEST", "filing_url": url, "filed_at": NOW.isoformat()}
    assert dash_sources.filing_previews([event], at=NOW)[0]["text_status"] == "queued"

    class Edgar:
        def filing_document_text(self, filing):
            raise OSError("temporarily unavailable")

    assert dash_sources.archive_queued_filings(Edgar(), at=NOW) == 0
    retry = dash_sources.filing_previews([event], at=NOW)[0]
    assert retry["text_status"] == "upstream_unavailable"
    assert retry["text_retry_at"] == (NOW + timedelta(minutes=15)).isoformat()
    assert dash_sources.archive_queued_filings(Edgar(), at=NOW + timedelta(minutes=1)) == 0
    assert (
        dash_sources.filing_previews([event], at=NOW + timedelta(minutes=15))[0]["text_status"]
        == "queued"
    )


def test_filing_worker_polls_the_queue_independently(monkeypatch):
    calls = []

    async def threadpool(callback, client, *, at):
        calls.append((callback, client.attempts))

    async def stop(seconds):
        assert seconds == 15
        raise asyncio.CancelledError

    monkeypatch.setattr(main, "run_in_threadpool", threadpool)
    monkeypatch.setattr(main.asyncio, "sleep", stop)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(main.edgar_filing_text_worker())
    assert calls == [(dash_sources.archive_queued_filings, 1)]


def test_reply_quote_tag_uses_stored_source_age_and_confidence():
    result, _ = run(
        [
            turn(("reply", {"text": "Saved print: [quote:TEST]"})),
        ],
        evidence={
            "ticker:TEST": {
                "known": True,
                "price": 2,
                "quote_as_of": NOW.isoformat(),
                "price_source": "yahoo",
                "quote_freshness": "stale",
                "quote_confidence": "uncorroborated",
            }
        },
    )
    assert "$TEST $2" in result["text"]
    assert "UTC · yahoo · stale · uncorroborated" in result["text"]


def test_waiting_research_leaves_room_for_new_questions():
    from runner_web.telegram_chat import pending_updates

    with connection() as database:
        for update in (1, 2):
            database.execute(
                "INSERT INTO telegram_updates(update_id,payload_json,status,received_at) "
                "VALUES(?,'{}','pending',?)",
                (update, NOW.isoformat()),
            )
    claim = dash_jobs.claim("telegram:1", SCOPE, "chat", NOW)
    dash_jobs.release("telegram:1", claim["token"], NOW)
    with connection() as database:
        assert [row["update_id"] for row in pending_updates(database, limit=1, now=NOW)] == [2]
        assert [
            row["update_id"]
            for row in pending_updates(database, limit=1, now=NOW + timedelta(minutes=1))
        ] == [1]


def test_source_terms_keep_nearby_qualifications():
    store_source(
        text="<html>"
        + "".join(f"<p>Introduction {i}.</p>" for i in range(6))
        + "<p>Payment terms: five million dollars.</p><p>Subject to regulatory approval.</p>"
        + "<p>Other terms.</p></html>"
    )
    ref = dash_sources.list_sources("TEST")["sources"][0]
    result = dash_sources.read_source(ref, "What are the payment terms?")
    assert result["query_matched"] is True
    assert "Subject to regulatory approval." in str(result["passages"])
    assert result["partial"] is True


def test_source_read_covers_distinct_terms_and_can_page_the_stored_text():
    store_source(
        text="<html><p>Opening statement.</p><p>Restatement of prior results.</p>"
        "<p>Appendix introduction.</p><p>More notes.</p>"
        "<p>Trading suspension begins on Monday.</p><p>Closing statement.</p></html>"
    )
    ref = dash_sources.list_sources("TEST")["sources"][0]
    result = dash_sources.read_source(ref, "restatement suspension")
    assert {2, 5} <= set(result["coverage"]["returned_passages"])
    assert result["coverage"]["query_matching_passages"] == 2
    assert result["coverage"]["total_passages"] == 6
    page = dash_sources.read_source(ref, "", start_passage=3)
    assert page["coverage"]["returned_passages"] == [3, 4, 5]
    assert page["coverage"]["next_start_passage"] == 6


def test_unavailable_source_can_retire_an_existing_view():
    dash_research.save_thesis(
        SCOPE, thesis(), {"ticker:TEST": {"price": 1}}, NOW - timedelta(hours=2)
    )
    result, _ = run(
        [
            turn(("expand", {"node": "ticker:TEST"})),
            turn(
                (
                    "finish_review",
                    {
                        "node": "ticker:TEST",
                        "outcome": "retired",
                        "reason": "The source was retired.",
                    },
                ),
                ("hold", {"why": "View retired."}),
            ),
        ],
        proactive=True,
        expand=lambda node: {"known": False},
    )
    assert result["action"] == "hold"
    note = dash_research.notebook(SCOPE, NOW)[0]
    assert note["status"] == "closed" and note["review_outcome"] == "retired"
    assert dash_research.due_notes([note], NOW + timedelta(hours=2)) == []
