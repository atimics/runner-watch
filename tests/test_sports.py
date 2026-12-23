from __future__ import annotations

import asyncio
import io
import json
import urllib.error
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi import HTTPException, Request

from runner_web import db
from runner_web import main as web_main
from runner_web import sports as sports_module
from runner_web.db import connection, init_db
from runner_web.flash_wallet import (
    CALL_WIN_FLASH_CAP,
    claim_daily_flash,
    memecoin_call_reward,
    runner_call_reward,
    sports_call_reward,
    wallet_for_user,
)
from runner_web.main import (
    create_sports_comment,
    home,
    origin_for_request,
    product_for_request,
    sports_alpha_api,
    sports_alpha_page,
    sports_game_legacy_page,
    sports_game_page,
    sports_home,
    sports_pulse_api,
    sports_radar_api,
    sports_radar_page,
    sports_receipts_legacy_page,
    sports_receipts_page,
)
from runner_web.market_screens import listing
from runner_web.sports import (
    SLATE_HISTORY_ROWS,
    collect_stored_player_appearances,
    create_sports_pick,
    fetch_league,
    fetch_league_history_chunk,
    golf_event,
    golf_market_context,
    golf_slate,
    implied_probability,
    no_vig_probabilities,
    normalize_event,
    normalize_golf_event,
    normalize_news_articles,
    normalize_player_appearances,
    predict_event,
    settle_picks,
    settle_sports_ai_forecasts,
    sports_ai_tournament,
    sports_alpha,
    sports_alpha_board,
    sports_event,
    sports_flash_evidence,
    sports_pulse,
    sports_radar,
    sports_slate,
    store_events,
    store_golf_events,
    store_news_articles,
    store_player_appearances,
    validate_sports_ai_forecast,
)


def request(
    host: str = "sports.rati.chat",
    path: str = "/",
    *,
    forwarded_host: str | None = None,
    edge_secret: str | None = None,
) -> Request:
    headers = [(b"host", host.encode())]
    if forwarded_host:
        headers.append((b"x-forwarded-host", forwarded_host.encode()))
    if edge_secret:
        headers.append((b"x-rati-edge-secret", edge_secret.encode()))
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": path,
            "headers": headers,
            "scheme": "https",
            "server": (host, 443),
            "client": ("127.0.0.1", 1234),
            "query_string": b"",
        }
    )


def sample_event(*, completed: bool = False) -> dict[str, object]:
    state = "post" if completed else "pre"
    return {
        "id": "401000001",
        "name": "Away Club at Home Club",
        "season": {"year": 2026, "type": 2, "slug": "regular-season"},
        "date": (datetime.now(UTC) + timedelta(hours=4)).isoformat(),
        "status": {
            "type": {
                "state": state,
                "completed": completed,
                "shortDetail": "Final" if completed else "7:00 PM",
            }
        },
        "competitions": [
            {
                "competitors": [
                    {
                        "homeAway": "home",
                        "score": "5" if completed else "0",
                        "team": {
                            "id": "1",
                            "displayName": "Home Club",
                            "abbreviation": "HOM",
                        },
                        "records": [{"name": "overall", "summary": "60-40"}],
                    },
                    {
                        "homeAway": "away",
                        "score": "3" if completed else "0",
                        "team": {
                            "id": "2",
                            "displayName": "Away Club",
                            "abbreviation": "AWY",
                        },
                        "records": [{"name": "overall", "summary": "48-52"}],
                    },
                ],
                "venue": {"fullName": "Receipt Park", "address": {"city": "Test City"}},
                "odds": [
                    {
                        "provider": {"name": "Example Book"},
                        "moneyline": {
                            "home": {"close": {"odds": "-130"}, "open": {"odds": "-125"}},
                            "away": {"close": {"odds": "+115"}, "open": {"odds": "+110"}},
                        },
                        "spread": -1.5,
                        "overUnder": 8.5,
                    }
                ],
            }
        ],
    }


def sample_golf_event() -> dict[str, object]:
    current = datetime.now(UTC)
    holes = [{"value": 4, "displayValue": "E", "period": hole} for hole in range(1, 19)]
    return {
        "id": "401811964",
        "name": "TOUR Championship",
        "date": (current - timedelta(days=1)).isoformat(),
        "endDate": (current + timedelta(days=2)).isoformat(),
        "status": {"type": {"state": "in", "completed": False, "shortDetail": "Round 2"}},
        "competitions": [
            {
                "venue": {
                    "fullName": "East Lake Golf Club",
                    "address": {"city": "Atlanta", "state": "GA"},
                },
                "competitors": [
                    {
                        "id": "5076021",
                        "order": 1,
                        "score": "-10",
                        "athlete": {
                            "id": "5076021",
                            "displayName": "Ryan Gerard",
                            "flag": {"alt": "USA"},
                        },
                        "linescores": [
                            {
                                "period": 1,
                                "value": 65,
                                "displayValue": "-5",
                                "linescores": holes,
                            },
                            {
                                "period": 2,
                                "value": 65,
                                "displayValue": "-5",
                                "linescores": holes,
                            },
                        ],
                    },
                    {
                        "id": "4364873",
                        "order": 2,
                        "score": "-8",
                        "athlete": {
                            "id": "4364873",
                            "displayName": "Viktor Hovland",
                            "flag": {"alt": "Norway"},
                        },
                        "linescores": [
                            {
                                "period": 2,
                                "value": 67,
                                "displayValue": "-3",
                                "linescores": holes,
                            }
                        ],
                    },
                ],
            }
        ],
    }


@pytest.fixture
def sports_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_PATH", tmp_path / "sports.db")
    init_db()


def test_moneyline_probabilities_remove_the_vig() -> None:
    assert implied_probability(150) == pytest.approx(0.4)
    assert implied_probability(-150) == pytest.approx(0.6)
    home, away = no_vig_probabilities(-110, -110)
    assert home == pytest.approx(0.5)
    assert away == pytest.approx(0.5)


def test_nba_fetch_discovers_the_next_scheduled_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, Any, Any, str]] = []

    def fake_range(league, start, end, *, feed):
        calls.append((league, start, end, feed))
        return []

    monkeypatch.setattr(sports_module, "_fetch_league_range", fake_range)
    current = datetime(2026, 8, 30, 12, tzinfo=UTC)

    fetch_league("nba", current)
    fetch_league("mlb", current)

    assert calls[0][2] == current.date() + timedelta(days=3)
    assert calls[1][1] == current.date() + timedelta(days=4)
    assert calls[1][2] == current.date() + timedelta(days=45)
    assert calls[2][2] == current.date() + timedelta(days=3)

    calls.clear()
    nearby = [{"id": "nba:nearby"}]

    def fake_nearby(league, start, end, *, feed):
        calls.append((league, start, end, feed))
        return nearby

    monkeypatch.setattr(sports_module, "_fetch_league_range", fake_nearby)

    assert fetch_league("nba", current) == nearby
    assert len(calls) == 1


def test_league_range_walks_one_day_per_scoreboard_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    urls: list[str] = []
    recorded: list[Any] = []

    def fake_urlopen(request: Any, timeout: int) -> io.BytesIO:
        urls.append(request.full_url)
        return io.BytesIO(json.dumps({"events": [sample_event()]}).encode())

    monkeypatch.setattr(sports_module.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(sports_module, "record_source_fetch", recorded.append)
    start = datetime(2026, 9, 19, tzinfo=UTC).date()

    events = sports_module._fetch_league_range(
        "mlb", start, start + timedelta(days=2), feed=sports_module.FEED
    )

    assert urls == [
        "https://site.api.espn.com/apis/site/v2/sports/baseball/mlb/scoreboard"
        f"?dates={day:%Y%m%d}&limit=100"
        for day in (start, start + timedelta(days=1), start + timedelta(days=2))
    ]
    # The same event served on every day is stored once.
    assert [event["external_id"] for event in events] == ["401000001"]
    assert len(recorded) == 1
    assert recorded[0].status == "success"


def test_league_range_records_partial_when_some_days_fail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded: list[Any] = []

    def fake_urlopen(request: Any, timeout: int) -> io.BytesIO:
        if "dates=20260920" in request.full_url:
            raise urllib.error.HTTPError(request.full_url, 400, "Bad Request", {}, None)
        return io.BytesIO(json.dumps({"events": []}).encode())

    monkeypatch.setattr(sports_module.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(sports_module, "record_source_fetch", recorded.append)
    start = datetime(2026, 9, 19, tzinfo=UTC).date()

    events = sports_module._fetch_league_range(
        "mlb", start, start + timedelta(days=1), feed=sports_module.FEED
    )

    assert events == []
    assert recorded[0].status == "partial"
    assert "2026-09-20" in recorded[0].metadata["day_errors"]


def test_league_range_raises_only_when_every_day_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded: list[Any] = []

    def fake_urlopen(request: Any, timeout: int) -> io.BytesIO:
        raise urllib.error.HTTPError(request.full_url, 400, "Bad Request", {}, None)

    monkeypatch.setattr(sports_module.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(sports_module, "record_source_fetch", recorded.append)
    start = datetime(2026, 9, 19, tzinfo=UTC).date()

    with pytest.raises(RuntimeError):
        sports_module._fetch_league_range(
            "mlb", start, start + timedelta(days=1), feed=sports_module.FEED
        )

    assert recorded[0].status == "error"


def test_scoreboard_event_becomes_a_source_bound_prediction() -> None:
    event = normalize_event("mlb", sample_event())
    assert event is not None
    assert event["id"] == "mlb:401000001"
    assert event["home_odds"] == -130
    prediction = predict_event(event)
    assert prediction["model_version"] == "team-form-v1"
    assert prediction["home_probability"] > prediction["away_probability"]
    assert prediction["evidence"]
    assert prediction["risks"]


def test_golf_tournament_becomes_a_ranked_pga_leaderboard(sports_db) -> None:
    event = normalize_golf_event(sample_golf_event())

    assert event is not None
    assert event["id"] == "golf:401811964"
    assert event["name"] == "TOUR Championship"
    assert event["status"] == "in"
    assert event["leaderboard"][0]["player_name"] == "Ryan Gerard"
    assert event["leaderboard"][0]["score_display"] == "-10"
    assert event["leaderboard"][0]["round_number"] == 2
    assert event["leaderboard"][0]["through_display"] == "F"

    event["status"] = "pre"
    event["status_detail"] = "Scheduled"

    stored = store_golf_events([event])
    slate = golf_slate()

    assert stored == {"events": 1, "entrants": 2}
    assert slate["display_count"] == 1
    assert slate["entrant_count"] == 2
    assert slate["events"][0]["venue"] == "East Lake Golf Club"
    assert slate["events"][0]["display_status"] == "Round 2 complete"
    assert [player["player_name"] for player in slate["events"][0]["leaderboard"]] == [
        "Ryan Gerard",
        "Viktor Hovland",
    ]


def test_presidents_cup_shows_team_points_and_match_play_context(sports_db) -> None:
    current = datetime.now(UTC)
    raw = {
        "id": "401824815",
        "name": "Presidents Cup",
        "date": (current + timedelta(hours=2)).isoformat(),
        "endDate": (current + timedelta(days=4)).isoformat(),
        "status": {"type": {"state": "pre", "completed": False}},
        "competitions": [
            {
                "startDate": (current + timedelta(hours=8)).isoformat(),
                "endDate": (current + timedelta(days=5)).isoformat(),
                "competitors": [
                    {
                        "id": "1",
                        "type": "team",
                        "score": "0",
                        "team": {"displayName": "USA", "abbreviation": "USA"},
                    },
                    {
                        "id": "3",
                        "type": "team",
                        "score": "0",
                        "team": {"displayName": "International", "abbreviation": "INTL"},
                    },
                ],
            },
            {
                "id": "match-1",
                "type": {"id": "4"},
                "startDate": (current - timedelta(hours=2)).isoformat(),
                "status": {"type": {"state": "post", "completed": True}},
                "competitors": [
                    {
                        "type": "pair",
                        "team": {"shortDisplayName": "USA"},
                        "score": "1 Up",
                        "winner": True,
                    },
                    {
                        "type": "pair",
                        "team": {"shortDisplayName": "International"},
                        "winner": False,
                    },
                ],
            },
            {
                "id": "match-2",
                "type": {"id": "5"},
                "startDate": (current + timedelta(days=1)).isoformat(),
                "status": {"type": {"state": "pre", "completed": False}},
                "competitors": [
                    {"type": "pair", "team": {"shortDisplayName": "USA"}},
                    {"type": "pair", "team": {"shortDisplayName": "International"}},
                ],
            },
        ],
    }
    event = normalize_golf_event(raw)
    assert event is not None
    assert event["scoring_format"] == "match_play"
    assert event["leaderboard"] == []
    assert event["start_time"] == current + timedelta(hours=8)
    store_golf_events([event])

    saved = golf_event(event["id"])
    assert saved is not None
    assert [team["name"] for team in saved["teams"]] == ["USA", "International"]
    context = golf_market_context(saved)
    assert context["format"] == "match_play"
    assert [match["result"] for match in saved["matches"]] == ["USA · 1 Up", "Scheduled"]
    assert len(context["sessions"]) == 2
    response = sports_game_page(event["id"], request(path=f"/game/{event['id']}"), None)
    assert response.status_code == 200
    assert b"USA vs International" in response.body
    assert b"Match results and schedule" in response.body
    assert b"Win ranking pending" in response.body
    assert b"USA \xc2\xb7 1 Up" in response.body
    assert b"Scheduled" in response.body
    assert b"Official matches and scoring" in response.body


def test_golf_pairings_use_named_players_from_matching_leaderboard() -> None:
    leaderboard = {
        "events": [
            {"id": "other-event", "competitions": [[{"id": "other-match"}]]},
            {
                "id": "401824815",
                "competitions": [
                    [
                        {
                            "id": "match-1",
                            "competitors": [
                                {
                                    "team": {"id": "1"},
                                    "roster": [
                                        {"athlete": {"displayName": "Scottie Scheffler"}},
                                        {"athlete": {"displayName": "Sam Burns"}},
                                    ],
                                },
                                {
                                    "team": {"id": "3"},
                                    "roster": [
                                        {"athlete": {"displayName": "Sungjae Im"}},
                                        {"athlete": {"displayName": "Min Woo Lee"}},
                                    ],
                                },
                            ],
                        }
                    ]
                ],
            },
        ]
    }
    pairings = sports_module._golf_pairings_from_leaderboard(leaderboard, "401824815")
    assert pairings["match-1"]["1"] == ["Scottie Scheffler", "Sam Burns"]
    assert pairings["match-1"]["3"] == ["Sungjae Im", "Min Woo Lee"]
    assert sports_module._golf_pairings_from_leaderboard(leaderboard, "another-event") == {}


def test_fetch_golf_uses_structured_leaderboard_for_match_players(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    event = {
        "external_id": "401824815",
        "scoring_format": "match_play",
        "leaderboard": [],
        "matches": [
            {
                "id": "12094",
                "sides": [{"team_id": "1", "players": []}, {"team_id": "3", "players": []}],
            }
        ],
    }
    leaderboard = {
        "events": [
            {
                "id": "401824815",
                "competitions": [
                    [
                        {
                            "id": "12094",
                            "competitors": [
                                {
                                    "team": {"id": "1"},
                                    "roster": [{"athlete": {"displayName": "Scottie Scheffler"}}],
                                },
                                {
                                    "team": {"id": "3"},
                                    "roster": [{"athlete": {"displayName": "Sungjae Im"}}],
                                },
                            ],
                        }
                    ]
                ],
            }
        ]
    }
    urls: list[str] = []

    def fake_urlopen(request: Any, timeout: int) -> io.BytesIO:
        urls.append(request.full_url)
        payload = {"events": [{"id": "401824815"}]} if len(urls) == 1 else leaderboard
        return io.BytesIO(json.dumps(payload).encode())

    monkeypatch.setattr(sports_module.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(sports_module, "normalize_golf_event", lambda _raw: event)
    monkeypatch.setattr(sports_module, "record_source_fetch", lambda _receipt: None)

    assert sports_module.fetch_golf() == [event]
    assert urls[1] == (
        "https://site.web.api.espn.com/apis/site/v2/sports/golf/leaderboard"
        "?league=pga&event=401824815"
    )
    assert event["matches"][0]["sides"][0]["players"] == ["Scottie Scheffler"]
    assert event["matches"][0]["sides"][1]["players"] == ["Sungjae Im"]


def test_golf_tied_match_does_not_name_a_winner() -> None:
    matches = sports_module._golf_matches(
        [
            {
                "id": "tie",
                "startDate": datetime.now(UTC).isoformat(),
                "status": {"type": {"state": "post", "completed": True}},
                "competitors": [
                    {"type": "pair", "team": {"shortDisplayName": "USA"}, "score": "AS"},
                    {"type": "pair", "team": {"shortDisplayName": "International"}, "score": "AS"},
                ],
            }
        ]
    )
    assert matches[0]["result"] == "Halved"


def test_golf_slate_carries_the_latest_cup_quotes_and_detail_keeps_the_history(
    sports_db,
) -> None:
    from runner_web import golf_markets

    current = datetime.now(UTC)
    raw = {
        "id": "401824815",
        "name": "Presidents Cup fixture",
        "date": (current + timedelta(days=2)).isoformat(),
        "endDate": (current + timedelta(days=5)).isoformat(),
        "status": {"type": {"state": "pre", "completed": False}},
        "competitions": [{"competitors": []}],
    }
    event = normalize_golf_event(raw)
    assert event is not None and event["id"] == "golf:401824815"
    store_golf_events([event])
    golf_markets.store_quotes(
        [
            {
                "event_id": event["id"],
                "contract_key": "winner",
                "outcome_key": "usa",
                "source": "kalshi",
                "probability": 0.8 + step / 100,
                "observed_at": (current - timedelta(hours=10 - step)).isoformat(),
                "quality": "quoted",
            }
            for step in range(5)
        ]
    )

    listed = next(item for item in golf_slate()["events"] if item["id"] == event["id"])
    detail = golf_event(event["id"])

    assert len(listed["contract_quotes"]) == 1
    assert listed["contract_quotes"][0]["probability"] == pytest.approx(0.84)
    assert len(detail["contract_quotes"]) == 5


def test_finished_golf_keeps_round_leaders_and_shipley_score(sports_db) -> None:
    current = datetime.now(UTC)
    holes = [{"period": hole, "value": 4} for hole in range(1, 19)]

    def player(name: str, place: int, score: str, strokes: list[int]) -> dict[str, Any]:
        return {
            "id": str(place),
            "order": place,
            "score": score,
            "athlete": {"displayName": name},
            "linescores": [
                {
                    "period": number,
                    "value": value,
                    "displayValue": str(value - 71),
                    "linescores": holes,
                }
                for number, value in enumerate(strokes, 1)
            ],
        }

    raw = {
        "id": "biltmore-fixture",
        "name": "Biltmore Championship Asheville",
        "date": (current - timedelta(days=6)).isoformat(),
        "endDate": (current - timedelta(days=3)).isoformat(),
        "status": {"type": {"state": "post", "completed": True}},
        "competitions": [
            {
                "competitors": [
                    player("Jacob Bridgeman", 1, "-26", [66, 67, 64, 61]),
                    player("Ricky Castillo", 3, "-23", [69, 62, 65, 65]),
                    player("Neal Shipley", 4, "-23", [65, 62, 65, 69]),
                ]
            }
        ],
    }
    event = normalize_golf_event(raw)
    assert event is not None
    store_golf_events([event])
    saved = golf_event(event["id"])
    assert saved is not None
    context = golf_market_context(saved)
    assert context["leaders"][0]["player_name"] == "Jacob Bridgeman"
    assert context["rounds"][2]["leader_names"] == ["Neal Shipley"]
    assert context["rounds"][3]["low_names"] == ["Jacob Bridgeman"]
    shipley = next(
        player for player in saved["leaderboard"] if player["player_name"] == "Neal Shipley"
    )
    assert shipley["position_display"] == "T3"
    assert [card["strokes"] for card in shipley["rounds"]] == [65, 62, 65, 69]
    assert saved["id"] in [entry["id"] for entry in golf_slate()["events"]]
    assert [
        row["id"] for row in listing("sports", golf_slate()["events"], query="Shipley")["rows"]
    ] == [saved["id"]]

    response = sports_game_page(event["id"], request(path=f"/game/{event['id']}"), None)
    assert b"LEADER AFTER R4" in response.body
    assert b"Leader after round" in response.body
    assert b"Neal Shipley" in response.body
    assert b"69" in response.body


def test_sports_ai_forecast_contract_is_a_separate_winner_probability() -> None:
    event = normalize_event("mlb", sample_event())
    assert event is not None
    evidence = {
        "teams": {"home": event["home"], "away": event["away"]},
    }

    forecast = validate_sports_ai_forecast(
        {
            "selection": "HOM",
            "home_probability": 61,
            "away_probability": 39,
            "confidence": "medium",
            "reason": "Home form is stronger, but the missing lineup keeps this close.",
        },
        evidence,
    )

    assert forecast["selection"] == "home"
    assert forecast["home_probability"] == pytest.approx(0.61)
    assert forecast["away_probability"] == pytest.approx(0.39)
    assert forecast["contract_version"] == "sports-moneyline-v1"
    with pytest.raises(ValueError, match="conflicts"):
        validate_sports_ai_forecast(
            {
                "selection": "away",
                "home_probability": 0.7,
                "away_probability": 0.3,
                "reason": "Contradictory output.",
            },
            evidence,
        )
    with pytest.raises(ValueError, match="sum to 1"):
        validate_sports_ai_forecast(
            {
                "selection": "home",
                "home_probability": 0.8,
                "away_probability": 0.8,
                "reason": "Invalid probability total.",
            },
            evidence,
        )


def test_sports_ai_forecast_record_rejects_a_late_prediction(sports_db) -> None:
    event = normalize_event("mlb", sample_event())
    assert event is not None
    store_events([event])
    _, evidence = sports_flash_evidence(str(event["id"]))
    forecast = validate_sports_ai_forecast(
        {
            "selection": "home",
            "home_probability": 0.6,
            "away_probability": 0.4,
            "reason": "Home form is stronger.",
        },
        evidence,
    )

    with connection() as database, pytest.raises(ValueError, match="completed before"):
        sports_module.record_sports_ai_forecast(
            database,
            report_id="late-report",
            evidence=evidence,
            forecast=forecast,
            actor=web_main.actor_snapshot(),
            resolved_model=web_main.FLASH.model,
            observed_at=str(evidence["start_time"]),
        )


def test_preseason_game_is_never_promoted_as_an_edge() -> None:
    raw = sample_event()
    raw["season"] = {"year": 2026, "type": 1, "slug": "preseason"}
    event = normalize_event("nfl", raw)
    assert event is not None
    prediction = predict_event(event)
    assert prediction["selection"] == "pass"
    assert prediction["signal"] == "pass"
    assert prediction["edge"] is None


def test_unknown_season_is_not_eligible_and_records_are_labeled_overall() -> None:
    raw = sample_event()
    raw["season"] = {}
    event = normalize_event("mlb", raw)
    assert event is not None

    prediction = predict_event(event)

    assert prediction["selection"] == "pass"
    assert prediction["signal"] == "pass"
    assert any("competition type is not verified" in risk for risk in prediction["risks"])
    assert any("Overall season records" in evidence for evidence in prediction["evidence"])
    assert all(" away," not in evidence for evidence in prediction["evidence"])


def test_ai_prediction_cannot_be_created_after_a_game_starts(sports_db) -> None:
    event = normalize_event("mlb", sample_event(completed=True))
    assert event is not None
    store_events([event])

    with pytest.raises(HTTPException, match="Reports close when the game starts"):
        web_main._create_research_commission(
            "unused-user",
            web_main._sports_report_key(str(event["id"])),
        )


def test_recent_team_news_is_attached_only_to_promoted_matchups(sports_db) -> None:
    event = normalize_event("mlb", sample_event())
    assert event is not None
    collected_at = datetime(2026, 8, 26, 18, 0, tzinfo=UTC)
    payload = {
        "articles": [
            {
                "id": "team-news-1",
                "headline": "Home Club starter returns before the series opener",
                "description": "The starter was activated Wednesday.",
                "published": "2026-08-26T17:30:00Z",
                "source": "AP",
                "links": {"web": {"href": "https://example.test/home-club-news"}},
                "categories": [{"type": "team", "team": {"id": "1"}}],
            },
            {
                "id": "unrelated-news",
                "headline": "Another club makes a move",
                "published": "2026-08-26T17:00:00Z",
                "links": {"web": {"href": "https://example.test/other-club-news"}},
                "categories": [{"type": "team", "team": {"id": "99"}}],
            },
        ]
    }

    articles = normalize_news_articles([event], payload, collected_at)

    assert len(articles) == 1
    assert articles[0]["event_id"] == event["id"]
    assert articles[0]["team_side"] == "home"
    assert articles[0]["source_name"] == "AP"
    store_events([event], observed_at=collected_at)
    assert store_news_articles(articles) == 1
    detail = sports_event(str(event["id"]))
    assert detail is not None
    assert detail["news_count"] == 1
    assert detail["news"][0]["headline"].startswith("Home Club starter")

    pass_raw = sample_event()
    pass_raw["season"] = {"year": 2026, "type": 1, "slug": "preseason"}
    pass_event = normalize_event("mlb", pass_raw)
    assert pass_event is not None
    assert normalize_news_articles([pass_event], payload, collected_at) == []


def test_event_linked_recap_stays_with_previous_game_and_builds_series_context(
    sports_db,
) -> None:
    collected_at = datetime(2026, 8, 27, 2, 30, tzinfo=UTC)
    previous_raw = sample_event(completed=True)
    previous_raw["id"] = "401816681"
    previous_raw["date"] = "2026-08-26T22:45:00Z"
    previous_raw["competitions"][0]["competitors"][0]["score"] = "1"
    previous_raw["competitions"][0]["competitors"][1]["score"] = "13"
    previous = normalize_event("mlb", previous_raw)
    assert previous is not None
    previous["home_odds"] = None
    previous["away_odds"] = None

    upcoming_raw = sample_event()
    upcoming_raw["id"] = "401816695"
    upcoming_raw["date"] = "2026-08-27T17:05:00Z"
    upcoming = normalize_event("mlb", upcoming_raw)
    assert upcoming is not None

    payload = {
        "articles": [
            {
                "id": "49737429",
                "headline": "Away Club rolls past Home Club in the series opener",
                "published": "2026-08-27T02:01:31Z",
                "source": "AP",
                "links": {"web": {"href": "https://example.test/recap?gameId=401816681"}},
                "categories": [
                    {"type": "team", "team": {"id": "1"}},
                    {"type": "team", "team": {"id": "2"}},
                    {"type": "event", "event": {"id": "401816681"}},
                ],
            }
        ]
    }

    articles = normalize_news_articles([previous, upcoming], payload, collected_at)

    assert [article["event_id"] for article in articles] == [previous["id"]]
    store_events([previous, upcoming], observed_at=collected_at)
    stale = {**articles[0], "id": "stale-link", "event_id": upcoming["id"]}
    store_news_articles([stale])
    store_news_articles(
        articles,
        replace_event_ids=[str(previous["id"]), str(upcoming["id"])],
    )

    detail = sports_event(str(upcoming["id"]))
    assert detail is not None
    assert detail["news"] == []
    assert detail["context"]["back_to_back"] is True
    assert detail["context"]["series_game_number"] == 2
    assert detail["context"]["series_game_count"] == 2
    assert detail["context"]["previous_meeting"]["id"] == previous["id"]
    assert detail["context"]["previous_meeting"]["recap"]["external_id"] == "49737429"
    assert detail["context"]["head_to_head"]["away_wins"] == 1
    assert detail["context"]["recent_form"][0]["record"] == "1-0"
    assert detail["context"]["recent_form"][1]["record"] == "0-1"
    assert detail["context"]["recent_form"][0]["short_rest"] is True
    assert "since last start" in detail["context"]["recent_form"][0]["rest_label"]

    response = sports_game_page(
        str(upcoming["id"]),
        request(path=f"/game/{upcoming['id']}"),
        None,
    )

    # The shared screen exposes game content and keeps provider internals server-side.
    assert b"market-screen.css" in response.body
    assert b'aria-label="Market"' in response.body
    assert b"source_error" not in response.body
    assert b"The Odds API" not in response.body


def test_paper_pick_freezes_odds_and_settles(sports_db) -> None:
    event = normalize_event("mlb", sample_event())
    assert event is not None
    store_events([event])
    with connection() as database:
        database.execute(
            "INSERT INTO users(id,username,display_name,status,created_at) "
            "VALUES('user-1','member_1','Member','active',?)",
            (datetime.now(UTC).isoformat(),),
        )
    pick = create_sports_pick("user-1", event["id"], "home")
    assert pick["american_odds"] == -130
    assert pick["status"] == "open"
    assert "-" in pick["caller_handle"]

    board = sports_alpha_board("mlb")
    assert board["active_calls"] == 1
    assert board["rows"][0]["ticker"] == "HOM"
    assert board["rows"][0]["price_label"].endswith("¢")
    assert board["calls"][0]["entry_label"] == "-130"

    final_event = normalize_event("mlb", sample_event(completed=True))
    assert final_event is not None
    store_events([final_event])
    retry = create_sports_pick("user-1", event["id"], "away")
    assert retry["id"] == pick["id"]
    assert retry["selection"] == "home"
    assert settle_picks() == 1
    with connection() as database:
        settled = database.execute(
            "SELECT * FROM sports_picks WHERE id=?", (pick["id"],)
        ).fetchone()
        rewards = database.execute(
            "SELECT amount,kind,reference_id FROM flash_transactions WHERE user_id=?",
            ("user-1",),
        ).fetchall()
    assert settled["result"] == "win"
    assert settled["return_units"] == pytest.approx(100 / 130, abs=0.0001)
    expected_reward = sports_call_reward(-130)
    assert [tuple(reward) for reward in rewards] == [
        (expected_reward, "sports_call_win", pick["id"])
    ]
    assert wallet_for_user("user-1")["balance"] == expected_reward

    assert settle_picks() == 0
    assert wallet_for_user("user-1")["balance"] == expected_reward

    settled_board = sports_alpha_board("mlb")
    assert settled_board["active_calls"] == 0
    assert settled_board["calls"][0]["status"] == "win"
    assert settled_board["calls"][0]["return_label"].endswith("u")
    assert settled_board["calls"][0]["reward_label"] == f"+{expected_reward} Flash"


def test_odds_and_predictions_preserve_a_b_a_market_reversals(sports_db) -> None:
    observed_at = datetime.now(UTC)
    event = normalize_event("mlb", sample_event())
    assert event is not None

    store_events([event], observed_at=observed_at)
    event["home_odds"] = -170
    event["away_odds"] = 145
    store_events([event], observed_at=observed_at + timedelta(minutes=1))
    event["home_odds"] = -130
    event["away_odds"] = 115
    store_events([event], observed_at=observed_at + timedelta(minutes=2))
    store_events([event], observed_at=observed_at + timedelta(minutes=3))

    with connection() as database:
        odds = database.execute(
            """
            SELECT home_odds,away_odds FROM sports_odds_snapshots
            WHERE event_id=? ORDER BY observed_at,id
            """,
            (event["id"],),
        ).fetchall()
        predictions = database.execute(
            """
            SELECT input_hash,input_state_hash FROM sports_predictions
            WHERE event_id=? ORDER BY observed_at,id
            """,
            (event["id"],),
        ).fetchall()

    assert [(row["home_odds"], row["away_odds"]) for row in odds] == [
        (-130, 115),
        (-170, 145),
        (-130, 115),
    ]
    assert len(predictions) == 3
    assert predictions[0]["input_state_hash"] == predictions[2]["input_state_hash"]
    assert predictions[0]["input_hash"] != predictions[2]["input_hash"]


@pytest.mark.parametrize("line_age_minutes", [0, 75])
def test_dash_seals_the_decision_line_and_prices_the_same_lean(sports_db, line_age_minutes):
    from runner_web import dash
    from runner_web.odds_api import CONSENSUS_SPORTSBOOK, PROVIDER

    observed = datetime.now(UTC)
    event = normalize_event("mlb", sample_event())
    assert event is not None
    starts = event["start_time"]
    line_at = (observed - timedelta(minutes=line_age_minutes)).isoformat()
    event.update(
        odds_provider=PROVIDER,
        sportsbook=CONSENSUS_SPORTSBOOK,
        home_odds=-100,
        away_odds=100,
        market_is_consensus=True,
        market_book_count=3,
        odds_source_updated_at=line_at,
        bookmaker_moneylines=[
            {
                "sportsbook_key": "a",
                "sportsbook": "Book A",
                "home_odds": -115,
                "away_odds": 110,
                "home_probability": 0.53,
                "away_probability": 0.47,
                "last_update": line_at,
            }
        ],
    )
    store_events([event], observed_at=observed)
    with connection() as database:
        database.execute(
            "INSERT INTO sports_odds_snapshots(id,event_id,provider,sportsbook,market,home_odds,"
            "away_odds,snapshot_hash,observed_at) VALUES('later',?,'espn','Book B','moneyline',"
            "-300,220,'later',?)",
            (event["id"], (observed + timedelta(minutes=5)).isoformat()),
        )
        database.execute(
            "UPDATE sports_events SET completed=1,status='post',home_score=5,away_score=3 "
            "WHERE id=?",
            (event["id"],),
        )
    card = dash.sports_now(at=starts + timedelta(hours=2))
    (final,) = card["finals"]
    if line_age_minutes:
        assert final["market_line"]["status"] == "unavailable"
        assert final["decision"]["bookmaker_offer"] is None
        assert "market_disagreement_home_pp" not in final["model"]
        assert card["model_record"]["forecast_quality"]["paired_games"] == 0
        return
    assert final["market_line"]["home_odds"] == -100
    assert final["latest_market_line"]["home_odds"] == -300
    assert final["decision"]["bookmaker_offer"]["odds"] == -115
    assert final["decision"]["published_at"] == observed.isoformat()
    assert final["model"]["result"] == "win"
    ledger = card["model_record"]
    assert ledger["publication_price_record"]["priced"] == 1
    assert ledger["publication_price_record"]["roi_pct"] is None
    assert ledger["publication_price_record"]["minimum_priced_for_roi"] == 30
    assert ledger["forecast_quality"]["paired_games"] == 1
    assert ledger["forecast_quality"]["paired_market_brier"] == 0.25


def test_canceled_game_voids_an_open_pick(sports_db) -> None:
    event = normalize_event("mlb", sample_event())
    assert event is not None
    store_events([event])
    with connection() as database:
        database.execute(
            "INSERT INTO users(id,username,display_name,status,created_at) "
            "VALUES('void-user','void_member','Void Member','active',?)",
            (datetime.now(UTC).isoformat(),),
        )
    pick = create_sports_pick("void-user", str(event["id"]), "home")

    canceled_raw = sample_event()
    canceled_raw["status"]["type"] = {
        "state": "post",
        "completed": False,
        "shortDetail": "Canceled",
    }
    canceled = normalize_event("mlb", canceled_raw)
    assert canceled is not None
    store_events([canceled])

    assert settle_picks() == 1
    with connection() as database:
        stored = database.execute(
            "SELECT status,result,return_units FROM sports_picks WHERE id=?",
            (pick["id"],),
        ).fetchone()
    assert (stored["status"], stored["result"], stored["return_units"]) == (
        "void",
        "void",
        0.0,
    )


def test_concurrent_pick_conflict_returns_the_stored_pick(monkeypatch) -> None:
    existing = {
        "id": "existing-pick",
        "user_id": "race-user",
        "event_id": "mlb:race",
        "market": "moneyline",
        "selection": "home",
        "caller_handle": "steady-otter",
    }

    class Result:
        def __init__(self, row=None, rowcount: int = -1) -> None:
            self.row = row
            self.rowcount = rowcount

        def fetchone(self):
            return self.row

    class Database:
        def execute(self, statement, _parameters=()):
            if "JOIN caller_identities" in statement:
                return Result(existing)
            if "SELECT * FROM sports_picks" in statement:
                return Result(None)
            if "SELECT * FROM sports_events" in statement:
                return Result(
                    {
                        "id": "mlb:race",
                        "status": "pre",
                        "home_abbreviation": "HOM",
                        "away_abbreviation": "AWY",
                    }
                )
            if "INSERT INTO sports_picks" in statement:
                return Result(rowcount=0)
            raise AssertionError(statement)

    @contextmanager
    def fake_connection():
        yield Database()

    monkeypatch.setattr(sports_module, "connection", fake_connection)
    monkeypatch.setattr(sports_module, "_latest_bookmaker_rows", lambda *_args: [])
    monkeypatch.setattr(sports_module, "_market_comparison", lambda *_args: {})
    monkeypatch.setattr(
        sports_module,
        "_latest_odds",
        lambda *_args: {"home_odds": -130, "away_odds": 115},
    )
    monkeypatch.setattr(
        sports_module,
        "_paper_moneyline",
        lambda *_args, **_kwargs: {
            "home_odds": -130,
            "away_odds": 115,
            "sportsbook": "Test Book",
            "observed_at": datetime.now(UTC).isoformat(),
        },
    )
    monkeypatch.setattr(
        sports_module,
        "ensure_caller_identity_with_database",
        lambda *_args: {"id": "caller", "handle": "steady-otter"},
    )
    monkeypatch.setattr(sports_module, "_latest_prediction", lambda *_args: None)

    result = create_sports_pick("race-user", "mlb:race", "home")

    assert result == existing


def test_paper_pick_rejects_an_old_moneyline(sports_db) -> None:
    event = normalize_event("mlb", sample_event())
    assert event is not None
    observed_at = datetime.now(UTC) - timedelta(hours=3)
    store_events([event], observed_at=observed_at)
    with connection() as database:
        database.execute(
            "INSERT INTO users(id,username,display_name,status,created_at) "
            "VALUES('stale-user','stale_member','Stale Member','active',?)",
            (datetime.now(UTC).isoformat(),),
        )

    detail = sports_event(str(event["id"]))
    assert detail is not None
    assert detail["paper_odds"] is None
    with pytest.raises(ValueError, match="fresh moneyline"):
        create_sports_pick("stale-user", str(event["id"]), "home")


def test_started_game_closes_picks_before_offering_login(sports_db) -> None:
    raw = sample_event()
    raw["date"] = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    for competitor in raw["competitions"][0]["competitors"]:
        competitor["score"] = ""
    event = normalize_event("mlb", raw)
    assert event is not None
    store_events([event])

    detail = sports_event(str(event["id"]))
    assert detail is not None
    assert detail["view_state"] == {
        "label": "Game started",
        "detail": "Score pending from ESPN",
        "started": True,
        "score_available": False,
        "pick_state": "closed",
        "picks_open": False,
    }

    response = sports_game_page(
        str(event["id"]),
        request(path=f"/game/{event['id']}"),
        None,
    )

    # The shared screen exposes game content and keeps provider internals server-side.
    assert b"market-screen.css" in response.body
    assert b'aria-label="Market"' in response.body
    assert b"source_error" not in response.body
    assert b"The Odds API" not in response.body


def test_sports_comments_use_the_shared_flash_funded_generator(
    sports_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    event = normalize_event("mlb", sample_event())
    assert event is not None
    store_events([event])
    user_id = "sports-comment-user"
    created_at = datetime.now(UTC).isoformat()
    with connection() as database:
        database.execute(
            "INSERT INTO users(id,username,display_name,status,created_at) VALUES(?,?,?,?,?)",
            (user_id, "sports_comment", "Sports Comment", "active", created_at),
        )
    claim_daily_flash(user_id)
    monkeypatch.setattr(web_main, "require_origin", lambda _request: None)
    monkeypatch.setattr(web_main, "require_user", lambda _session: {"id": user_id})
    monkeypatch.setattr(web_main, "OPENROUTER_API_KEY", "sports-comment-test-key")
    monkeypatch.setattr(
        web_main,
        "_generate_sports_comment_text",
        lambda _event_id, *, avatar: (
            f"The {avatar['ability_id']} read favors the verified matchup edge.",
            "test/sports-comment-model",
        ),
    )

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    comment_request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": f"/api/comments/game/{event['id']}",
            "headers": [(b"idempotency-key", b"sports-comment-request-0001")],
            "client": ("127.0.0.1", 4300),
        },
        receive=receive,
    )

    response = asyncio.run(create_sports_comment(str(event["id"]), comment_request, None))
    payload = json.loads(response.body)

    assert response.status_code == 201
    assert payload["comment"]["ai_generated"] is True
    assert payload["comment"]["generation_model"] == "test/sports-comment-model"
    assert payload["balance"] == 90
    with connection() as database:
        row = database.execute(
            "SELECT subject_kind,subject_key,source FROM ticker_comments"
        ).fetchone()
    assert dict(row) == {
        "subject_kind": "sports_game",
        "subject_key": event["id"],
        "source": "ai_avatar",
    }


def test_pick_api_invalidates_game_and_alpha_caches(monkeypatch: pytest.MonkeyPatch) -> None:
    invalidated: list[tuple[str, ...]] = []
    monkeypatch.setattr(web_main, "require_origin", lambda _request: None)
    monkeypatch.setattr(web_main, "require_user", lambda _session: {"id": "cache-user"})
    monkeypatch.setattr(web_main, "enforce_rate", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        web_main,
        "create_sports_pick",
        lambda *_args: {"id": "pick-1", "selection": "home"},
    )
    monkeypatch.setattr(
        web_main,
        "_invalidate_public_screen_data",
        lambda scope, identity: invalidated.append((scope, identity)),
    )
    monkeypatch.setattr(
        web_main,
        "_invalidate_sports_alpha_data",
        lambda: invalidated.append(("sports-alpha",)),
    )

    response = web_main.create_sports_pick_api(
        "event-1",
        web_main.SportsPickPayload(selection="home"),
        request(),
        "session-token",
    )

    assert response.status_code == 201
    assert invalidated == [("sports-game", "event-1"), ("sports-alpha",)]


def test_sports_alpha_counts_calls_beyond_the_feed_limit(sports_db) -> None:
    event = normalize_event("mlb", sample_event())
    assert event is not None
    store_events([event])
    with connection() as database:
        for index in range(12):
            database.execute(
                "INSERT INTO users(id,username,display_name,status,created_at) VALUES(?,?,?,?,?)",
                (
                    f"count-user-{index}",
                    f"count_member_{index}",
                    f"Count Member {index}",
                    "active",
                    datetime.now(UTC).isoformat(),
                ),
            )
    for index in range(12):
        create_sports_pick(f"count-user-{index}", str(event["id"]), "home")

    board = sports_alpha_board("mlb", limit=1)

    assert len(board["calls"]) == 10
    assert board["total_calls"] == 12
    assert board["active_calls"] == 12
    assert board["rows"][0]["total_calls"] == 12


def test_sports_call_reward_scales_with_frozen_odds() -> None:
    assert sports_call_reward(None) == 0
    assert sports_call_reward(-400) < sports_call_reward(-130)
    assert sports_call_reward(-130) < sports_call_reward(150)
    assert sports_call_reward(1000) == CALL_WIN_FLASH_CAP


def test_losing_sports_call_does_not_earn_flash(sports_db) -> None:
    event = normalize_event("mlb", sample_event())
    assert event is not None
    store_events([event])
    with connection() as database:
        database.execute(
            "INSERT INTO users(id,username,display_name,status,created_at) "
            "VALUES('loser','loser','Loser','active',?)",
            (datetime.now(UTC).isoformat(),),
        )
    create_sports_pick("loser", event["id"], "away")

    final_event = normalize_event("mlb", sample_event(completed=True))
    assert final_event is not None
    store_events([final_event])

    assert settle_picks() == 1
    assert wallet_for_user("loser")["balance"] == 0
    with connection() as database:
        reward_count = database.execute(
            "SELECT COUNT(*) AS count FROM flash_transactions WHERE user_id='loser'"
        ).fetchone()["count"]
    assert reward_count == 0


def test_bovada_odds_show_feed_attribution_and_freeze_on_paper_pick(sports_db) -> None:
    event = normalize_event("mlb", sample_event())
    assert event is not None
    event.update(
        {
            "odds_provider": "the-odds-api",
            "sportsbook": "Bovada",
            "home_odds": -132,
            "away_odds": 117,
            "home_open_odds": None,
            "away_open_odds": None,
        }
    )
    observed_at = datetime.now(UTC)
    store_events([event], observed_at=observed_at)
    with connection() as database:
        database.execute(
            "INSERT INTO users(id,username,display_name,status,created_at) "
            "VALUES('bovada-user','bovada_member','Bovada Member','active',?)",
            (datetime.now(UTC).isoformat(),),
        )

    detail = sports_event(str(event["id"]))
    assert detail is not None
    assert detail["odds"]["source_label"] == "Bovada via The Odds API"
    assert detail["odds_history"][0]["source_label"] == "Bovada via The Odds API"

    pick = create_sports_pick("bovada-user", str(event["id"]), "home")
    assert pick["sportsbook"] == "Bovada"
    assert pick["odds_observed_at"] == observed_at.isoformat()

    response = sports_game_page(
        str(event["id"]),
        request(path=f"/game/{event['id']}"),
        None,
    )
    assert response.status_code == 200

    # The shared screen exposes game content and keeps provider internals server-side.
    assert b"market-screen.css" in response.body
    assert b'aria-label="Market"' in response.body
    assert b"source_error" not in response.body
    assert b"Source: Bovada via The Odds API" in response.body


def test_sports_host_gets_the_sports_product(sports_db, monkeypatch) -> None:
    monkeypatch.setattr(web_main, "OPENROUTER_API_KEY", "server-test-key")
    event = normalize_event("mlb", sample_event())
    assert event is not None
    store_events([event])
    golf_event = normalize_golf_event(sample_golf_event())
    assert golf_event is not None
    store_golf_events([golf_event])
    sports_request = request()
    assert product_for_request(sports_request) == "sports"
    response = home(sports_request, None)
    assert response.status_code == 200

    golf_response = home(sports_request, None, league="golf")
    assert golf_response.status_code == 200

    detail = sports_event(event["id"])
    assert detail is not None
    detail_response = sports_game_page(event["id"], request(path=f"/game/{event['id']}"), None)
    assert detail_response.status_code == 200

    path_response = sports_game_page(
        event["id"],
        request(host="localhost", path=f"/sports/game/{event['id']}"),
        None,
    )
    assert path_response.status_code == 307
    assert path_response.headers["location"] == f"{web_main.SPORTS_ORIGIN}/game/{event['id']}"

    # The shared screen exposes game content and keeps provider internals server-side.
    assert b"market-screen.css" in detail_response.body
    assert b'aria-label="Market"' in detail_response.body
    assert b"source_error" not in detail_response.body
    assert b"The Odds API" not in detail_response.body
    assert b"market-screen.css" in golf_response.body
    assert b'aria-label="Market"' in golf_response.body
    assert b"source_error" not in golf_response.body
    assert b"The Odds API" not in golf_response.body
    assert b"market-screen.css" in response.body
    assert b'aria-label="Market"' in response.body
    assert b"source_error" not in response.body
    assert b"The Odds API" not in response.body


def test_legacy_sports_routes_cannot_redirect_to_user_input(sports_db) -> None:
    event = normalize_event("mlb", sample_event())
    assert event is not None
    store_events([event])
    runners_request = request(host="runners.rati.chat")
    untrusted = "//untrusted.example/%2f.."

    page_redirects = (
        (sports_home(runners_request, None, league=untrusted, view=untrusted), "/"),
        (sports_radar_page(runners_request, None, league=untrusted), "/?view=changed"),
        (sports_alpha_page(runners_request, None, league=untrusted), "/?view=calls"),
        (
            sports_receipts_legacy_page(runners_request, None, league=untrusted),
            "/?view=calls",
        ),
    )
    for response, path in page_redirects:
        assert response.status_code == 307
        assert response.headers["location"] == f"{web_main.SPORTS_ORIGIN}{path}"
        assert "untrusted.example" not in response.headers["location"]

    legacy_api_responses = (
        sports_pulse_api(runners_request, league=untrusted, view=untrusted, limit=1),
        sports_radar_api(runners_request, league=untrusted, limit=1),
        sports_alpha_api(runners_request, league=untrusted, limit=1),
    )
    assert all(response.status_code == 200 for response in legacy_api_responses)
    assert all("location" not in response.headers for response in legacy_api_responses)

    game_redirect = sports_game_legacy_page(str(event["id"]))
    assert game_redirect.headers["location"] == (f"{web_main.SPORTS_ORIGIN}/game/{event['id']}")
    with pytest.raises(HTTPException) as error:
        sports_game_legacy_page("//untrusted.example")
    assert error.value.status_code == 404


def test_game_page_handles_winner_without_market_gap(sports_db) -> None:
    event = normalize_event("mlb", sample_event())
    assert event is not None
    store_events([event])
    with connection() as database:
        database.execute(
            "UPDATE sports_predictions SET edge=NULL WHERE event_id=?",
            (event["id"],),
        )

    response = sports_game_page(
        event["id"],
        request(path=f"/game/{event['id']}"),
        None,
    )

    assert response.status_code == 200

    # The shared screen exposes game content and keeps provider internals server-side.
    assert b"market-screen.css" in response.body
    assert b'aria-label="Market"' in response.body
    assert b"source_error" not in response.body
    assert b"The Odds API" not in response.body


def test_game_page_tolerates_minimal_cached_event_data(
    sports_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    event = normalize_event("mlb", sample_event())
    assert event is not None
    store_events([event])
    detail = sports_event(str(event["id"]))
    assert detail is not None
    monkeypatch.setattr(
        web_main,
        "_public_screen_data",
        lambda *_args, **_kwargs: {"event": detail},
    )

    response = sports_game_page(str(event["id"]), request(path=f"/game/{event['id']}"), None)

    assert response.status_code == 200
    assert b"Game thread" not in response.body
    assert b"<textarea" not in response.body


def test_slate_builds_fixed_side_edge_history(sports_db) -> None:
    first_raw = sample_event()
    first = normalize_event("mlb", first_raw)
    assert first is not None
    store_events([first], observed_at=datetime(2026, 8, 26, 18, 0, tzinfo=UTC))

    second_raw = sample_event()
    moneyline = second_raw["competitions"][0]["odds"][0]["moneyline"]
    moneyline["home"]["close"]["odds"] = "-150"
    moneyline["away"]["close"]["odds"] = "+130"
    second = normalize_event("mlb", second_raw)
    assert second is not None
    store_events([second], observed_at=datetime(2026, 8, 26, 18, 10, tzinfo=UTC))

    event = next(item for item in sports_slate("mlb")["events"] if item["id"] == first["id"])
    history = event["edge_history"]

    assert history["side"] == "home"
    assert history["team"] == "HOM"
    assert [point["edge_pct"] for point in history["points"]] == [5.4, 2.2]
    assert all("model_pct" in point and "market_pct" in point for point in history["points"])
    assert history["change_pct"] == -3.2
    assert len(history["plot_points"].split()) == 2
    assert "fell 3.2 points" in history["label"]


def test_slate_carries_only_the_newest_prediction_rows(sports_db) -> None:
    """The list needs the latest row of each series; all of them made a 10 MB payload."""

    for step in range(SLATE_HISTORY_ROWS + 4):
        raw = sample_event()
        moneyline = raw["competitions"][0]["odds"][0]["moneyline"]
        moneyline["home"]["close"]["odds"] = str(-120 - step * 5)
        moneyline["away"]["close"]["odds"] = str(100 + step * 5)
        stored = normalize_event("mlb", raw)
        assert stored is not None
        store_events(
            [stored],
            observed_at=datetime(2026, 8, 26, 18, 0, tzinfo=UTC) + timedelta(minutes=step * 10),
        )

    event = next(item for item in sports_slate("mlb")["events"] if item["id"] == stored["id"])
    history = event["prediction_history"]

    assert len(history) == SLATE_HISTORY_ROWS
    assert history[-1]["observed_at"] == event["prediction"]["observed_at"]
    assert [row["observed_at"] for row in history] == sorted(row["observed_at"] for row in history)
    assert len(event["edge_history"]["points"]) == SLATE_HISTORY_ROWS + 4


def test_slate_database_query_count_does_not_grow_per_event(
    sports_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    events = []
    for number in range(12):
        raw = sample_event()
        raw["id"] = f"401100{number:03d}"
        event = normalize_event("mlb", raw)
        assert event is not None
        events.append(event)
    store_events(events)

    statements: list[str] = []

    class CountingDatabase:
        def __init__(self, database: Any) -> None:
            self.database = database

        def execute(self, statement: str, parameters: Any = ()):
            statements.append(" ".join(statement.split()))
            return self.database.execute(statement, parameters)

    @contextmanager
    def counted_connection():
        with connection() as database:
            yield CountingDatabase(database)

    monkeypatch.setattr(sports_module, "connection", counted_connection)

    assert len(sports_slate("mlb")["events"]) >= len(events)
    assert len(statements) == 8  # Includes one batched prediction-market query.


def test_sports_pulse_hides_passes_and_radar_keeps_real_moves(sports_db) -> None:
    promoted_raw = sample_event()
    promoted = normalize_event("mlb", promoted_raw)
    assert promoted is not None
    store_events([promoted], observed_at=datetime(2026, 8, 26, 18, 0, tzinfo=UTC))

    moved_raw = sample_event()
    moneyline = moved_raw["competitions"][0]["odds"][0]["moneyline"]
    moneyline["home"]["close"]["odds"] = "-105"
    moneyline["away"]["close"]["odds"] = "-105"
    moved = normalize_event("mlb", moved_raw)
    assert moved is not None
    store_events([moved], observed_at=datetime(2026, 8, 26, 18, 10, tzinfo=UTC))

    pass_raw = sample_event()
    pass_raw["id"] = "401000002"
    pass_raw["season"] = {"year": 2026, "type": 1, "slug": "preseason"}
    passed = normalize_event("nfl", pass_raw)
    assert passed is not None
    store_events([passed])

    pulse = sports_pulse()
    assert [event["id"] for event in pulse["events"]] == [promoted["id"]]
    assert pulse["hidden_count"] == 1
    assert pulse["events"][0]["signal_team_name"] == "Home Club"
    assert pulse["events"][0]["signal_abbreviation"] == "HOM"
    assert pulse["events"][0]["signal_coin_tone"] in range(5)
    assert pulse["events"][0]["model_winner_abbreviation"] == "HOM"
    assert pulse["events"][0]["model_winner_opponent_abbreviation"] == "AWY"
    assert pulse["events"][0]["model_winner_opponent_team_name"] == "Away Club"
    assert pulse["events"][0]["model_winner_label"] in {"SLIGHT EDGE", "PROJECTED"}
    assert pulse["events"][0]["model_winner_detail_label"] in {
        "BASELINE LEAN",
        "BASELINE WINNER",
    }
    assert pulse["events"][0]["model_winner_aria_action"] in {
        "has a slight model edge over",
        "is projected to beat",
    }
    assert pulse["events"][0]["projected_home_score"] > pulse["events"][0]["projected_away_score"]
    assert (
        pulse["events"][0]["model_winner_projected_score_display"]
        == (pulse["events"][0]["projected_home_score_display"])
    )

    full_slate_request = sports_pulse(view="all")
    assert full_slate_request["view"] == "signals"
    assert [event["id"] for event in full_slate_request["events"]] == [promoted["id"]]

    radar = sports_radar()
    assert radar["events"][0]["id"] == promoted["id"]
    assert radar["events"][0]["radar_kind"] == "market"


def test_nba_pulse_explains_the_offseason_without_promoting_preseason(
    sports_db,
) -> None:
    raw = sample_event()
    raw["id"] = "401902644"
    raw["date"] = (datetime.now(UTC) + timedelta(days=30)).isoformat()
    raw["season"] = {"year": 2027, "type": 1, "slug": "preseason"}
    event = normalize_event("nba", raw)
    assert event is not None
    store_events([event])

    pulse = sports_pulse("nba")

    assert pulse["events"] == []
    assert pulse["scanned_count"] == 1
    assert pulse["hidden_count"] == 1
    assert pulse["empty_state"] == {
        "kind": "season-break",
        "title": "NBA is between seasons.",
        "detail": (
            "The next scheduled game is AWY at HOM. Pulse will wait for regular-season "
            "records and fresh market consensus before publishing a projection."
        ),
        "next_start_time": event["start_time"].isoformat(),
        "status_label": "Next NBA game scheduled",
    }


def test_pulse_separates_model_favorite_from_value_edge(sports_db) -> None:
    raw = sample_event()
    competitors = raw["competitions"][0]["competitors"]
    competitors[0]["records"][0]["summary"] = "60-73"
    competitors[1]["records"][0]["summary"] = "82-51"
    moneyline = raw["competitions"][0]["odds"][0]["moneyline"]
    moneyline["home"]["close"]["odds"] = "+180"
    moneyline["away"]["close"]["odds"] = "-215"
    event = normalize_event("mlb", raw)
    assert event is not None
    store_events([event])

    card = sports_pulse()["events"][0]

    assert card["signal_abbreviation"] == "HOM"
    assert card["model_winner_abbreviation"] == "AWY"
    assert card["model_winner_opponent_abbreviation"] == "HOM"
    assert card["model_winner_probability_pct"] > 50
    assert card["projected_away_score"] > card["projected_home_score"]
    assert card["model_winner_projected_score_display"] == card["projected_away_score_display"]
    assert card["projected_score_basis"] == "market total"


def test_pulse_groups_repeated_series_after_the_strongest_game(sports_db) -> None:
    first = normalize_event("mlb", sample_event())
    assert first is not None
    second_raw = sample_event()
    second_raw["id"] = "401000002"
    second_raw["date"] = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    second = normalize_event("mlb", second_raw)
    assert second is not None
    store_events([first, second])

    pulse = sports_pulse("mlb")

    assert pulse["model_record"]["sample"]["target"] == 250
    assert pulse["signal_count"] == 2
    assert pulse["display_count"] == 1
    assert len(pulse["events"]) == 1
    assert pulse["events"][0]["series_more_count"] == 1
    assert pulse["events"][0]["series_more"][0]["id"] == second["id"]


def test_radar_groups_repeated_series_changes(sports_db) -> None:
    first_raw = sample_event()
    second_raw = sample_event()
    second_raw["id"] = "401000002"
    second_raw["date"] = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    first = normalize_event("mlb", first_raw)
    second = normalize_event("mlb", second_raw)
    assert first is not None and second is not None
    store_events([first, second], observed_at=datetime.now(UTC))

    for raw in (first_raw, second_raw):
        moneyline = raw["competitions"][0]["odds"][0]["moneyline"]
        moneyline["home"]["close"]["odds"] = "-105"
        moneyline["away"]["close"]["odds"] = "-105"
    moved_first = normalize_event("mlb", first_raw)
    moved_second = normalize_event("mlb", second_raw)
    assert moved_first is not None and moved_second is not None
    store_events(
        [moved_first, moved_second],
        observed_at=datetime.now(UTC) + timedelta(minutes=10),
    )

    radar = sports_radar("mlb")

    assert radar["change_count"] == 2
    assert radar["display_count"] == 1
    assert len(radar["events"]) == 1
    assert radar["events"][0]["series_more_count"] == 1


def test_sports_alpha_builds_team_and_player_win_rate_history(sports_db) -> None:
    payload = {
        "boxscore": {
            "players": [
                {
                    "team": {"id": "1", "displayName": "Home Club", "abbreviation": "HOM"},
                    "statistics": [
                        {
                            "labels": ["PTS"],
                            "athletes": [
                                {
                                    "athlete": {"id": "p1", "displayName": "Home Player"},
                                    "position": {"abbreviation": "P"},
                                    "starter": True,
                                    "stats": ["20"],
                                }
                            ],
                        }
                    ],
                },
                {
                    "team": {"id": "2", "displayName": "Away Club", "abbreviation": "AWY"},
                    "statistics": [
                        {
                            "labels": ["PTS"],
                            "athletes": [
                                {
                                    "athlete": {"id": "p2", "displayName": "Away Player"},
                                    "position": {"abbreviation": "P"},
                                    "starter": True,
                                    "stats": ["10"],
                                }
                            ],
                        }
                    ],
                },
            ]
        }
    }
    for event_number in range(1, 4):
        raw = sample_event(completed=True)
        raw["id"] = f"40100000{event_number}"
        event = normalize_event("mlb", raw)
        assert event is not None
        store_events([event])
        store_player_appearances(normalize_player_appearances(event, payload))

    alpha = sports_alpha("mlb")
    home_team = next(team for team in alpha["teams"] if team["abbreviation"] == "HOM")
    player = next(row for row in alpha["players"] if row["player_id"] == "p1")
    assert home_team["win_rate"] == 60.0
    assert home_team["history"]
    assert home_team["history_points"][0]["at"]
    assert player["win_rate"] == 100.0
    assert player["games"] == 3
    assert player["history_points"][-1]["rate"] == 100.0
    assert alpha["model"]["games"] == 3
    assert alpha["model"]["history_points"]
    assert alpha["model"]["sample"]["label"] == "VERY EARLY SAMPLE"
    assert alpha["model"]["sample"]["target"] == 250
    assert len(alpha["model"]["receipts"]) == 3
    assert alpha["model"]["receipts"][0]["receipt_id"]


def test_game_page_keeps_player_context_and_flash_inside_the_matchup(
    sports_db, monkeypatch
) -> None:
    monkeypatch.setattr(web_main, "OPENROUTER_API_KEY", "server-test-key")
    payload = {
        "boxscore": {
            "players": [
                {
                    "team": {"id": "1", "displayName": "Home Club", "abbreviation": "HOM"},
                    "statistics": [
                        {
                            "labels": ["PTS"],
                            "athletes": [
                                {
                                    "athlete": {"id": "p1", "displayName": "Home Player"},
                                    "position": {"abbreviation": "P"},
                                    "starter": True,
                                    "stats": ["20"],
                                }
                            ],
                        }
                    ],
                },
                {
                    "team": {"id": "2", "displayName": "Away Club", "abbreviation": "AWY"},
                    "statistics": [
                        {
                            "labels": ["PTS"],
                            "athletes": [
                                {
                                    "athlete": {"id": "p2", "displayName": "Away Player"},
                                    "position": {"abbreviation": "P"},
                                    "starter": True,
                                    "stats": ["10"],
                                }
                            ],
                        }
                    ],
                },
            ]
        }
    }
    for number, days_ago in enumerate((2, 1), start=1):
        raw = sample_event(completed=True)
        raw["id"] = f"40120000{number}"
        raw["date"] = (datetime.now(UTC) - timedelta(days=days_ago)).isoformat()
        past_event = normalize_event("mlb", raw)
        assert past_event is not None
        store_events([past_event])
        store_player_appearances(normalize_player_appearances(past_event, payload))

    upcoming_raw = sample_event()
    upcoming_raw["id"] = "401200003"
    upcoming = normalize_event("mlb", upcoming_raw)
    assert upcoming is not None
    store_events([upcoming])

    detail = sports_event(str(upcoming["id"]))
    assert detail is not None
    home = next(team for team in detail["matchup_players"] if team["side"] == "home")
    assert home["players"][0]["name"] == "Home Player"
    assert home["players"][0]["games"] == 2
    assert home["players"][0]["wins"] == 2
    assert home["players"][0]["last_stats_label"] == "PTS 20"

    fingerprint, evidence = sports_flash_evidence(str(upcoming["id"]))
    assert len(fingerprint) == 64
    assert evidence["subject_type"] == "sports_game"
    assert evidence["event_id"] == upcoming["id"]
    assert evidence["players"][0]["players"]
    assert "market_comparison" in evidence
    assert all("caller_handle" not in item for item in evidence["public_picks"].values())

    response = sports_game_page(
        str(upcoming["id"]),
        request(path=f"/game/{upcoming['id']}"),
        None,
    )

    # The shared screen exposes game content and keeps provider internals server-side.
    assert b"market-screen.css" in response.body
    assert b'aria-label="Market"' in response.body
    assert b"source_error" not in response.body
    assert b"The Odds API" not in response.body


def test_sports_flash_uses_a_sports_only_contract_and_frozen_numbers(monkeypatch) -> None:
    captured: dict[str, Any] = {}
    evidence = {
        "subject_type": "sports_game",
        "winner": {"team_name": "Home Club", "model_probability_pct": 60.0},
        "prediction": {
            "model_version": "team-form-v1",
            "home_probability": 0.6,
            "away_probability": 0.4,
            "edge_pct": 5.0,
        },
        "odds": {"home": -130, "away": 115, "home_open": -125, "away_open": 110},
        "market_comparison": {},
        "teams": {
            "home": {"id": "1", "name": "Home Club", "abbreviation": "HOM"},
            "away": {"id": "2", "name": "Away Club", "abbreviation": "AWY"},
        },
        "sources": [],
    }
    generated = {
        "headline": "Home Club owns the frozen baseline",
        "model_summary": "The frozen baseline gives Home Club a 60% win probability.",
        "market_context": "Bovada lists Home Club at -130.",
        "form_context": ["Recent form is context only."],
        "availability_unknowns": ["The lineup is not confirmed."],
        "news_context": [],
        "risks": ["The baseline does not know the starter."],
        "what_changes_call": ["A confirmed starter change could alter the context."],
        "sports_forecast": {
            "selection": "home",
            "home_probability": 0.62,
            "away_probability": 0.38,
            "confidence": "medium",
            "reason": "The full evidence gives Home Club a narrow edge.",
        },
        "sources": [],
        "citations": [],
    }

    def fake_urlopen(request: Any, timeout: int) -> io.BytesIO:
        captured["body"] = json.loads(request.data)
        return io.BytesIO(
            json.dumps(
                {
                    "choices": [{"message": {"content": json.dumps(generated)}}],
                    "model": "deepseek/deepseek-v4.1-flash",
                }
            ).encode()
        )

    monkeypatch.setattr(web_main.urllib.request, "urlopen", fake_urlopen)
    report, _, _ = web_main._generate_openrouter_report("server-key", evidence, "sports-user")

    body = captured["body"]
    request_payload = json.loads(body["messages"][1]["content"])
    assert "stock forecast" not in body["messages"][0]["content"].lower()
    assert "company_profile" not in request_payload["output"]
    assert "forecast" not in request_payload["output"]
    assert "sports_forecast" in request_payload["output"]
    assert "evaluation_contract" not in request_payload
    assert request_payload["model_contract"]["version"] == "team-form-v1"
    assert report["thesis"] == generated["model_summary"]
    assert report["summary"] == generated["market_context"]
    assert report["company_profile"] == {}
    assert report["forecast"] is None
    assert report["sports_forecast"]["selection"] == "home"

    invented = {**generated, "model_summary": "The baseline gives Home Club a 61% chance."}
    with pytest.raises(ValueError, match="frozen probability"):
        web_main._normalize_sports_openrouter_report(invented, evidence)


@pytest.mark.parametrize("ending", ["win", "canceled", "abandoned", "missing_score", "tie"])
def test_sports_flash_uses_the_shared_daily_report_lifecycle(
    sports_db, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    event = normalize_event("mlb", sample_event())
    assert event is not None
    store_events([event])
    timestamp = datetime.now(UTC).isoformat()
    with connection() as database:
        database.execute(
            "INSERT INTO users(id,username,display_name,status,created_at) "
            "VALUES('sports-user','sports_user','Sports User','active',?)",
            (timestamp,),
        )
        database.execute(
            "INSERT INTO flash_wallets(user_id,balance,created_at,updated_at) "
            "VALUES('sports-user',200,?,?)",
            (timestamp, timestamp),
        )

    def fake_report(_key, evidence, _user_id, *, actor):
        assert evidence["subject_type"] == "sports_game"
        return (
            {
                "headline": "HOM has the cleaner setup",
                "thesis": "The model prefers HOM, but the price leaves real uncertainty.",
                "summary": "Team form and the current market both support a close HOM lean.",
                "company_profile": {"what_it_does": "must not leak into sports"},
                "people": [{"name": "must not leak"}],
                "filings": [{"form": "must not leak"}],
                "catalysts": ["Home form is stronger."],
                "risks": ["The edge is small."],
                "watch": ["Watch the moneyline."],
                "unknowns": ["Lineups are not confirmed."],
                "sources": evidence["sources"],
                "citations": [],
                "sports_forecast": {
                    "contract_version": "sports-moneyline-v1",
                    "selection": "home",
                    "home_probability": 0.61,
                    "away_probability": 0.39,
                    "confidence": "medium",
                    "reason": "Home form is stronger, but missing lineups keep uncertainty high.",
                },
            },
            actor.model,
            {},
        )

    monkeypatch.setattr(web_main, "OPENROUTER_API_KEY", "test-key")
    monkeypatch.setattr(web_main, "_generate_openrouter_report", fake_report)
    commission, created = web_main._create_research_commission(
        "sports-user", web_main._sports_report_key(str(event["id"]))
    )
    assert created is True
    assert commission["subject_type"] == "sports_game"
    assert commission["nav_product"] == "sports"

    report = web_main._run_research_commission(str(commission["id"]))
    assert report["status"] == "complete"
    assert report["ticker"] == "HOM"
    assert report["company"] == "Away Club at Home Club"
    assert report["company_profile"] == {}
    assert report["people"] == []
    assert report["filing_context"] == []
    assert report["sports_forecast"]["selection"] == "home"
    assert report["sports_forecast"]["selected_abbreviation"] == "HOM"
    daily = web_main.daily_report_for_sports_game(str(event["id"]), "sports-user")
    assert daily is not None
    assert daily["locked"] is False
    with connection() as database:
        balance = database.execute(
            "SELECT balance FROM flash_wallets WHERE user_id='sports-user'"
        ).fetchone()["balance"]
        frozen = database.execute(
            "SELECT * FROM sports_ai_forecasts WHERE report_id=?",
            (commission["id"],),
        ).fetchone()
    assert balance == 100
    assert frozen["selection"] == "home"
    assert frozen["resolved_model"] == web_main.FLASH.model
    assert frozen["ladder_position"] == 1
    assert frozen["ladder_size"] == 4

    final_event = normalize_event("mlb", sample_event(completed=True))
    assert final_event is not None
    if ending == "canceled":
        final_event.update(status="pre", status_detail="Canceled", completed=False)
    elif ending == "abandoned":
        final_event["status_detail"] = "Abandoned"
    elif ending == "missing_score":
        final_event["away"]["score"] = None
    elif ending == "tie":
        final_event["away"]["score"] = final_event["home"]["score"]
    store_events([final_event])
    assert settle_sports_ai_forecasts() == 1
    assert settle_sports_ai_forecasts() == 0
    settled_report = web_main.get_commission(str(commission["public_id"]))
    assert settled_report is not None
    forecast = settled_report["sports_forecast"]
    tournament = sports_ai_tournament("mlb")
    slot = tournament["slots"][0]
    assert slot["open"] == 0
    if ending != "win":
        assert forecast["result"] == "void"
        assert forecast["brier_score"] is None
        assert slot["scored"] == 0
        assert slot["accuracy"] is None
        return

    assert forecast["result"] == "win"
    assert forecast["brier_score"] == pytest.approx(0.1521)
    assert len(tournament["slots"]) == 4
    assert tournament["slots"][0]["status"] == "champion"
    assert tournament["slots"][0]["scored"] == 1
    assert tournament["slots"][0]["accuracy"] == 100.0
    assert tournament["slots"][1]["status"] == "open"


def test_finished_game_seals_the_last_pregame_prediction_and_market(sports_db) -> None:
    start = datetime(2026, 8, 26, 20, 0, tzinfo=UTC)
    pregame_at = start - timedelta(hours=1)
    postgame_at = start + timedelta(hours=3)

    pregame_raw = sample_event()
    pregame_raw["date"] = start.isoformat()
    pregame_event = normalize_event("mlb", pregame_raw)
    assert pregame_event is not None
    store_events([pregame_event], observed_at=pregame_at)

    with connection() as database:
        pregame_prediction = database.execute(
            "SELECT input_hash FROM sports_predictions WHERE event_id=?",
            (pregame_event["id"],),
        ).fetchone()
    assert pregame_prediction is not None

    final_raw = sample_event(completed=True)
    final_raw["date"] = start.isoformat()
    final_raw["competitions"][0]["competitors"][0]["records"][0]["summary"] = "61-40"
    final_raw["competitions"][0]["odds"][0]["moneyline"]["home"]["close"]["odds"] = "-170"
    final_raw["competitions"][0]["odds"][0]["moneyline"]["away"]["close"]["odds"] = "+145"
    final_event = normalize_event("mlb", final_raw)
    assert final_event is not None
    store_events([final_event], observed_at=postgame_at)

    detail = sports_event(str(final_event["id"]))
    assert detail is not None
    assert detail["prediction"]["observed_at"] == pregame_at.isoformat()
    with connection() as database:
        event_rows = database.execute(
            "SELECT * FROM sports_events WHERE id=?", (final_event["id"],)
        ).fetchall()
        listed = sports_module._event_rows(database, event_rows)[0]
    assert listed["prediction"]["id"] == detail["prediction"]["id"]
    factors = detail["prediction"]["factors"]
    reconstructed_home = sum(
        (
            factors["baseline_pct"],
            factors["home_record_delta_pp"],
            factors["home_venue_delta_pp"],
            factors["home_clamp_delta_pp"],
        )
    )
    assert reconstructed_home == pytest.approx(
        detail["prediction"]["home_probability"] * 100, abs=0.001
    )
    assert factors["home_record"] == {"wins": 60, "losses": 40}
    assert detail["receipt"]["sealed"] is True
    assert detail["receipt"]["input_hash"] == pregame_prediction["input_hash"]
    assert detail["receipt"]["outcome"]["final_score"] == "AWY 3 – HOM 5"
    assert detail["odds"]["observed_at"] == pregame_at.isoformat()
    assert [row["observed_at"] for row in detail["odds_history"]] == [pregame_at.isoformat()]

    response = sports_game_page(
        str(final_event["id"]),
        request(path=f"/game/{final_event['id']}"),
        None,
    )

    # The shared screen exposes game content and keeps provider internals server-side.
    assert b"market-screen.css" in response.body
    assert b'aria-label="Market"' in response.body
    assert b"source_error" not in response.body
    assert b"The Odds API" not in response.body


def test_team_and_player_profiles_link_saved_games_and_appearances(sports_db) -> None:
    event = normalize_event("mlb", sample_event(completed=True))
    assert event is not None
    store_events([event])
    appearances = normalize_player_appearances(
        event,
        {
            "boxscore": {
                "players": [
                    {
                        "team": {"id": "1"},
                        "statistics": [
                            {
                                "labels": ["H"],
                                "athletes": [
                                    {
                                        "athlete": {
                                            "id": "sample-player",
                                            "displayName": "Sample Hitter",
                                        },
                                        "position": {"abbreviation": "OF"},
                                        "stats": ["2"],
                                    }
                                ],
                            }
                        ],
                    }
                ]
            }
        },
    )
    store_player_appearances(appearances)

    team = sports_module.sports_team_profile("espn", "mlb", "1")
    player = sports_module.sports_player_profile("espn", "mlb", "sample-player")
    assert team is not None and player is not None
    assert team["name"] == "Home Club"
    assert team["games"][0]["href"] == f"/game/{event['id']}"
    assert team["players"][0]["href"] == "/player/espn/mlb/sample-player"
    assert player["teams"][0]["href"] == "/team/espn/mlb/1"
    assert player["games"][0]["opponent"] == "Away Club"
    assert player["games"][0]["score"] == "H 2"
    assert sports_module.sports_team_profile("espn", "mlb", "unknown") is None

    game_response = sports_game_page(str(event["id"]), request(path=f"/game/{event['id']}"), None)
    assert b"/team/espn/mlb/1" in game_response.body
    team_response = web_main.sports_team_page(
        "espn", "mlb", "1", request(path="/team/espn/mlb/1"), None
    )
    assert b"Sample Hitter" in team_response.body
    player_response = web_main.sports_player_page(
        "espn", "mlb", "sample-player", request(path="/player/espn/mlb/sample-player"), None
    )
    assert b"Home Club" in player_response.body


def test_golf_player_profile_links_a_saved_tournament(sports_db) -> None:
    event = normalize_golf_event(sample_golf_event())
    assert event is not None
    store_golf_events([event])
    player = sports_module.sports_player_profile("espn", "golf", "5076021")
    assert player is not None
    assert player["name"] == "Ryan Gerard"
    assert player["games"][0]["href"] == f"/game/{event['id']}"
    response = web_main.sports_player_page(
        "espn", "golf", "5076021", request(path="/player/espn/golf/5076021"), None
    )
    assert b"TOUR Championship" in response.body


def test_sports_alpha_fetches_history_only_for_ranked_players(sports_db) -> None:
    def athletes(prefix: str) -> list[dict[str, Any]]:
        return [
            {
                "athlete": {"id": f"{prefix}{index}", "displayName": f"{prefix} Player {index}"},
                "position": {"abbreviation": "P"},
                "starter": True,
                "stats": [str(20 - index)],
            }
            for index in range(5)
        ]

    payload = {
        "boxscore": {
            "players": [
                {
                    "team": {"id": "1", "displayName": "Home Club", "abbreviation": "HOM"},
                    "statistics": [{"labels": ["PTS"], "athletes": athletes("Home")}],
                },
                {
                    "team": {"id": "2", "displayName": "Away Club", "abbreviation": "AWY"},
                    "statistics": [{"labels": ["PTS"], "athletes": athletes("Away")}],
                },
            ]
        }
    }
    for event_number in range(1, 4):
        raw = sample_event(completed=True)
        raw["id"] = f"40200000{event_number}"
        event = normalize_event("mlb", raw)
        assert event is not None
        store_events([event])
        store_player_appearances(normalize_player_appearances(event, payload))

    alpha = sports_alpha("mlb", limit=3)

    assert len(alpha["players"]) == 3
    assert alpha["coverage"]["player_count"] == 10
    assert [player["name"] for player in alpha["players"]] == [
        "Home Player 0",
        "Home Player 1",
        "Home Player 2",
    ]


def test_sports_history_backfill_moves_through_older_chunks(
    sports_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []

    def fake_range(league, start, end, *, feed):
        calls.append((league, start, end, feed))
        return []

    monkeypatch.setattr(sports_module, "_fetch_league_range", fake_range)
    current = datetime(2026, 8, 26, 20, tzinfo=UTC)

    assert fetch_league_history_chunk("mlb", current) == []
    assert fetch_league_history_chunk("mlb", current) == []
    assert calls[0][2] == current.date() - timedelta(days=2)
    assert calls[1][2] == calls[0][2] - timedelta(days=sports_module.HISTORY_CHUNK_DAYS)


def test_empty_player_boxscore_is_checked_only_once(
    sports_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = sample_event(completed=True)
    event = normalize_event("mlb", raw)
    assert event is not None
    store_events([event])
    monkeypatch.setattr(sports_module, "fetch_player_appearances", lambda _event: [])

    first = collect_stored_player_appearances("mlb")
    second = collect_stored_player_appearances("mlb")

    assert first["events"] == 1
    assert second["events"] == 0


def test_sports_host_uses_the_sports_shell_for_alpha(sports_db) -> None:
    event = normalize_event("mlb", sample_event())
    assert event is not None
    store_events([event])
    with connection() as database:
        for index in range(3):
            database.execute(
                "INSERT INTO users(id,username,display_name,status,created_at) VALUES(?,?,?,?,?)",
                (
                    f"alpha-user-{index}",
                    f"alpha_member_{index}",
                    f"Alpha Member {index}",
                    "active",
                    datetime.now(UTC).isoformat(),
                ),
            )
    for index in range(3):
        create_sports_pick(f"alpha-user-{index}", str(event["id"]), "home")

    radar_response = home(request(path="/"), None, view="changed")
    alpha_response = home(request(path="/"), None, view="calls")
    receipts_response = sports_receipts_page(request(path="/receipts"), None)
    assert radar_response.status_code == 200
    assert alpha_response.status_code == 200
    assert receipts_response.status_code == 307
    assert receipts_response.headers["location"] == "/?view=calls"

    # The shared screen exposes game content and keeps provider internals server-side.
    assert b"market-screen.css" in alpha_response.body
    assert b'aria-label="Market"' in alpha_response.body
    assert b"source_error" not in alpha_response.body
    assert b"The Odds API" not in alpha_response.body
    assert b"market-screen.css" in radar_response.body
    assert b'aria-label="Market"' in radar_response.body
    assert b"source_error" not in radar_response.body
    assert b"The Odds API" not in radar_response.body


def test_game_pages_reuse_the_cached_model_record(sports_db, monkeypatch) -> None:
    event = normalize_event("mlb", sample_event())
    assert event is not None
    store_events([event])
    sports_module._MODEL_RECORD_CACHE.clear()
    original = sports_module._build_model_alpha
    calls = 0

    def counted(league: str) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return original(league)

    monkeypatch.setattr(sports_module, "_build_model_alpha", counted)

    assert sports_event(str(event["id"])) is not None
    assert sports_event(str(event["id"])) is not None
    assert calls == 1


def test_sports_alpha_page_reuses_warmed_result(sports_db, monkeypatch) -> None:
    web_main.PUBLIC_SCREEN_DATA_CACHE.clear()
    web_main.PUBLIC_SCREEN_DATA_REFRESHING.clear()
    monkeypatch.setattr(web_main, "shared_cache_get", lambda _name: None)
    monkeypatch.setattr(web_main, "shared_cache_set", lambda *_args: None)
    original = web_main.sports_slate
    calls = 0

    def counted(league: str = "all", limit: int = 24) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return original(league, limit)

    monkeypatch.setattr(web_main, "sports_slate", counted)

    first = home(request(path="/"), None, view="calls")
    second = home(request(path="/"), None, view="calls")

    assert first.status_code == 200
    assert second.body == first.body
    assert calls == 1


def test_cloudflare_forwarded_host_selects_the_public_product(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(web_main, "EDGE_PROXY_SECRET_VALUE", "test-edge-secret")
    spoofed_request = request(
        host="runner-watch-ratimics.fly.dev",
        forwarded_host="sports.rati.chat",
    )
    assert product_for_request(spoofed_request) == "runners"

    sports_request = request(
        host="runner-watch-ratimics.fly.dev",
        forwarded_host="sports.rati.chat",
        edge_secret="test-edge-secret",
    )
    assert product_for_request(sports_request) == "sports"
    assert origin_for_request(sports_request) == "https://sports.rati.chat"

    unknown_request = request(
        host="runner-watch-ratimics.fly.dev",
        forwarded_host="not-rati.example",
        edge_secret="test-edge-secret",
    )
    assert product_for_request(unknown_request) == "runners"


def test_all_markets_share_one_call_win_flash_cap() -> None:
    assert runner_call_reward(3) == 30
    assert runner_call_reward(100) == CALL_WIN_FLASH_CAP
    assert memecoin_call_reward(30) == 30
    assert memecoin_call_reward(900) == CALL_WIN_FLASH_CAP
    assert runner_call_reward(-5) == 0
    assert memecoin_call_reward(None) == 0


def test_golf_uses_shared_detail_and_canonical_link(sports_db):
    event = normalize_golf_event(sample_golf_event())
    store_golf_events([event])
    response = sports_game_page(event["id"], request(path=f"/game/{event['id']}"), None)
    assert response.status_code == 200
    assert b"market-screen.css" in response.body
    assert b"TOUR Championship" in response.body
    assert b"Ryan Gerard" in response.body
    assert b"Viktor Hovland" in response.body
    assert b"<td>-10</td>" in response.body
    redirect = sports_game_page(
        event["id"], request(host="runners.rati.chat", path=f"/game/{event['id']}"), None
    )
    assert redirect.status_code == 307
    assert redirect.headers["location"] == f"{web_main.SPORTS_ORIGIN}/game/{event['id']}"


def test_sports_call_preview_line_and_saved_result_on_actual_routes(sports_db, monkeypatch):
    from fastapi.testclient import TestClient

    event = normalize_event("mlb", sample_event())
    store_events([event])
    with connection() as database:
        for user in ("home-player", "away-player"):
            database.execute(
                "INSERT INTO users(id,username,display_name,status,created_at) VALUES(?,?,?,?,?)",
                (user, user, user, "active", datetime.now(UTC).isoformat()),
            )
    current = {"id": "home-player", "username": "home-player", "display_name": "Player"}
    monkeypatch.setattr(web_main, "current_user", lambda *a: current)
    monkeypatch.setattr(web_main, "require_user", lambda *a: current)
    monkeypatch.setattr(web_main, "require_origin", lambda *a: None)
    monkeypatch.setattr(web_main, "enforce_rate", lambda *a, **kw: None)
    monkeypatch.setattr(web_main, "_public_screen_data", lambda kind, key, build: build())
    client = TestClient(web_main.app, base_url=web_main.SPORTS_ORIGIN)
    endpoint = f"/api/screens/sports/{event['id']}/detail"
    route = f"/api/calls/game/{event['id']}"
    try:
        for side, user in [("home", "home-player"), ("away", "away-player")]:
            current["id"] = user
            preview = client.get(endpoint).json()
            action = next(a for a in preview["actions"] if a["body"]["selection"] == side)
            wrong = {**action["body"], "expected_odds": 999}
            assert client.post(route, json=wrong).status_code == 409
            assert client.get(endpoint).json()["call"]["status"] == "none"
            assert client.post(route, json=action["body"]).status_code == 201
            record = client.get(endpoint).json()["call"]
            assert record["choice"] == f"{sports_event(event['id'])[side + '_team_name']} wins"
            assert str(action["body"]["expected_odds"]) in record["entry"]
            assert record["choice"] in client.get(f"/game/{event['id']}").text
        store_events([normalize_event("mlb", sample_event(completed=True))])
        assert settle_picks() == 2
        for user, result in [("home-player", "Win"), ("away-player", "Loss")]:
            current["id"] = user
            for _ in range(2):
                record = client.get(endpoint).json()["call"]
                assert record["outcome"] == result
                assert record["status"] == "closed"
                assert (
                    record["reward"]
                    == f"{sports_call_reward(-130) if result == 'Win' else 0} Flash"
                )
                assert record["reward"] in client.get(f"/game/{event['id']}").text
        assert settle_picks() == 0
    finally:
        client.close()


def test_scoreboard_team_stats_are_saved_on_game_detail(sports_db) -> None:
    raw = sample_event(completed=True)
    for competitor in raw["competitions"][0]["competitors"]:
        side = competitor["homeAway"]
        competitor["statistics"] = [
            {"name": "hits", "displayValue": "9" if side == "home" else "7"},
            {"name": "errors", "displayValue": "0" if side == "home" else "1"},
        ]
    event = normalize_event("mlb", raw)
    assert event is not None
    store_events([event])
    detail = sports_event(event["id"])
    assert detail is not None
    assert detail["team_stats"] == {
        "away": {"hits": "7", "errors": "1"},
        "home": {"hits": "9", "errors": "0"},
    }
    response = sports_game_page(event["id"], request(path=f"/game/{event['id']}"), None)
    assert b"Game statistics" in response.body
    assert b"Hits" in response.body


def test_confirmed_participant_refreshes_identity_and_prediction(sports_db) -> None:
    event = normalize_event("mlb", sample_event())
    assert event is not None
    confirmed = dict(event["away"])
    event["away"].update(id="-2", name="TBD", abbreviation="TBD")
    at = datetime.now(UTC)
    store_events([event], observed_at=at)
    pending = sports_event(event["id"])
    assert pending["away_team_id"] == "-2"
    assert pending["prediction"] is None
    assert pending["view_state"]["pick_state"] == "unavailable"
    with pytest.raises(ValueError, match="Team identities are pending"):
        create_sports_pick("user-1", event["id"], "away")

    event["away"] = confirmed
    store_events([event], observed_at=at + timedelta(seconds=1))
    saved = sports_event(event["id"])
    assert saved["away_team_id"] == confirmed["id"]
    assert saved["away_team_name"] == confirmed["name"]
    assert saved["away_abbreviation"] == confirmed["abbreviation"]
    assert saved["prediction"] is not None

    # A new participant changes the model inputs even when the records match.
    event["away"].update(id="3", name="Replacement Club", abbreviation="NEW")
    store_events([event], observed_at=at + timedelta(seconds=2))
    replacement = sports_event(event["id"])
    assert replacement["away_team_id"] == "3"
    assert replacement["away_abbreviation"] == "NEW"
    assert replacement["prediction"]["id"] != saved["prediction"]["id"]
