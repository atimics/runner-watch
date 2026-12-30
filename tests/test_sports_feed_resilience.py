import io
import urllib.error
from datetime import UTC, datetime

import pytest

from runner_web import sports


@pytest.mark.parametrize("code", [401, 403, 429])
def test_denial_stops_date_walk_and_retries_on_next_refresh(monkeypatch, code):
    recorded = []
    requests = []

    def fetch(request, timeout):
        requests.append(request.full_url)
        raise urllib.error.HTTPError(request.full_url, code, "Denied", {}, None)

    monkeypatch.setattr(sports, "record_source_fetch", recorded.append)
    monkeypatch.setattr(sports.urllib.request, "urlopen", fetch)
    for _ in range(2):
        with pytest.raises(RuntimeError, match=f"HTTP Error {code}"):
            sports.fetch_league("nba")
    assert len(requests) == 2
    assert [item.status for item in recorded] == ["error", "error"]
    assert recorded[0].metadata["attempted_days"] == 1
    assert recorded[0].metadata["skipped_days"] == 4


def test_partial_preview_survives_denial_without_skipping_history(monkeypatch):
    recorded = []
    requests = []
    now = datetime(2026, 12, 30, tzinfo=UTC)

    def fetch(request, timeout):
        requests.append(request.full_url)
        if len(requests) % 2 == 0:
            raise urllib.error.HTTPError(request.full_url, 403, "Forbidden", {}, None)
        return io.BytesIO(b'{"events":[{"external_id":"1"}]}')

    monkeypatch.setattr(sports, "normalize_event", lambda league, raw: raw)
    monkeypatch.setattr(sports, "record_source_fetch", recorded.append)
    monkeypatch.setattr(sports.urllib.request, "urlopen", fetch)
    monkeypatch.setattr(sports, "_history_cursor", lambda league, current: now.date())
    monkeypatch.setattr(sports, "_advance_history_cursor", lambda *a: pytest.fail("skipped days"))

    assert sports.fetch_league("nba", now) == [{"external_id": "1"}]
    assert recorded[0].status == "partial"
    assert recorded[0].metadata["skipped_days"] == 3
    with pytest.raises(RuntimeError, match="HTTP Error 403"):
        sports.fetch_league_history_chunk("nba", now)
    assert recorded[1].status == "error"
    assert len(requests) == 4


def test_failed_check_never_refreshes_saved_slate_or_marks_a_season_break(monkeypatch):
    import sqlite3
    from contextlib import closing, nullcontext
    from datetime import timedelta

    now = datetime.now(UTC)
    saved = now - timedelta(hours=1)
    checked = now - timedelta(minutes=2)
    with closing(sqlite3.connect(":memory:")) as database:
        database.row_factory = sqlite3.Row
        database.execute("CREATE TABLE sports_events (id, league, start_time, status)")
        database.execute(
            "CREATE TABLE ingestion_runs (source,feed,locator,status,finished_at,error)"
        )
        database.execute(
            "INSERT INTO sports_events VALUES (?,?,?,?)",
            ("nba:1", "nba", (now + timedelta(days=8)).isoformat(), "pre"),
        )
        monkeypatch.setattr(sports, "connection", lambda: nullcontext(database))
        monkeypatch.setattr(sports, "_event_rows", lambda db, rows: [dict(row) for row in rows])
        monkeypatch.setattr(sports, "_model_alpha", lambda league: {})

        def record(league, status, at):
            database.execute(
                "INSERT INTO ingestion_runs VALUES (?,?,?,?,?,?)",
                (
                    sports.SOURCE,
                    sports.FEED,
                    sports._scoreboard_url(league, at.date()),
                    status,
                    at.isoformat(),
                    "HTTP Error 403" if status == "error" else None,
                ),
            )

        record("nba", "success", saved)
        assert sports.sports_slate("nba")["source_health"] == "stale"
        record("nba", "error", checked)
        record("nhl", "success", now)
        assert sports.sports_slate("all")["source_health"] == "error"
        assert sports.sports_slate("nhl")["source_health"] == "ok"
        slate = sports.sports_slate("nba")
        assert slate["updated_at"] == saved.isoformat()
        assert slate["source_checked_at"] == checked.isoformat()
        assert slate["source_status"] == slate["source_health"] == "error"
        assert slate["source_error"] == "HTTP Error 403"
        assert slate["events"][0]["id"] == "nba:1"
        assert sports.sports_pulse("nba")["empty_state"]["kind"] == "source-unavailable"
        record("mlb", "error", checked)
        assert sports.sports_slate("mlb")["updated_at"] is None
        record("nba", "success", now)
        assert sports.sports_slate("nba")["source_health"] == "ok"
