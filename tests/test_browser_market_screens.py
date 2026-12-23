from __future__ import annotations

import importlib.util
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from playwright.sync_api import Page, expect

from runner_web.market_screens import detail, listing

ROOT = Path(__file__).parents[1]
spec = importlib.util.spec_from_file_location(
    "screen_fixtures", ROOT / "tests/test_market_screens.py"
)
fixtures = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixtures)
pytestmark = pytest.mark.browser


def open_screen(page, screen, user=None):
    html = fixtures.render(screen, user)
    html = re.sub(
        r'<link rel="stylesheet" href="/static/([^"?]+)[^"]*">',
        lambda m: "<style>" + (ROOT / "web/static" / m[1]).read_text() + "</style>",
        html,
    )
    html = re.sub(
        r'<script src="/static/(market-screen|stock-indicator|sigil-hover|ticker-row)'
        r'\.js[^\"]*"[^>]*></script>',
        lambda m: "<script>" + (ROOT / "web/static" / (m[1] + ".js")).read_text() + "</script>",
        html,
    )
    page.route("http://app.test/", lambda r: r.fulfill(content_type="text/html", body=html))
    page.route("**/api/screens/**", lambda r: r.fulfill(json={"points": []}))
    page.route("**/api/pulse/charts", lambda r: r.fulfill(json={"charts": {}}))
    page.goto("http://app.test/")


@pytest.mark.parametrize("width", [320, 390, 1280])
def test_stock_quote_times_stay_visible_and_age_with_focus(page: Page, width, tmp_path):
    now = datetime(2026, 11, 7, 16, tzinfo=UTC)
    page.clock.install(time=now)
    page.set_viewport_size({"width": width, "height": 844})
    screen = listing(
        "stocks",
        [
            {
                **fixtures.sample("stocks"),
                "quote_time": (now - timedelta(seconds=54143)).isoformat(),
            },
            {**fixtures.sample("stocks"), "ticker": "NONE", "quote_time": None},
        ],
        at=now,
    )
    open_screen(page, screen)
    expect(page.locator(".stock-session-note")).to_contain_text("Stock scanner off")
    old, unknown = page.locator("[data-quote-time]").all()
    expect(old).to_contain_text("Quote Nov 06 · 19:57:37 ET")
    expect(old).to_contain_text("Stale · 15h 2m old")
    expect(unknown).to_contain_text("Quote time unavailable")
    expect(unknown).to_contain_text("Age unknown")
    assert old.bounding_box()["height"] >= 16
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    ticker = page.locator("a.ticker").first
    ticker.focus()
    page.clock.fast_forward(120000)
    expect(ticker).to_be_focused()
    expect(old).to_contain_text("Stale · 15h 4m old")
    page.route("http://app.test/", lambda route: route.abort())
    ticker.evaluate("el => el.blur()")
    page.clock.fast_forward(60000)
    expect(old).to_contain_text("Stale · 15h 5m old")
    links = page.get_by_role("navigation", name="Market").get_by_role("link").all()
    boxes = [link.bounding_box() for link in links]
    assert all(
        left["x"] + left["width"] <= right["x"]
        for left, right in zip(boxes, boxes[1:], strict=False)
    )
    page.screenshot(path=str(tmp_path / f"stock-quote-times-{width}.png"), full_page=True)


@pytest.mark.parametrize("width", [390, 1280])
def test_first_token_search_fills_the_existing_detail_facts(page: Page, width, tmp_path):
    address = "ARPwPPWbaj3FYBf6k1Lt2jqRkv9JJUg3Hxav5aHKTEem"
    basics = {
        "address": address,
        "name": "Sample token",
        "symbol": "SAMPLE",
        "status": "ready",
        "checked_at": "2026-10-10T12:00:00+00:00",
        "slot": 12345,
        "facts": [
            {"label": "Token program", "value": "SPL Token"},
            {"label": "Supply", "value": "18446744073.709551615"},
            {"label": "Decimals", "value": "9"},
            {"label": "Mint authority", "value": "Revoked"},
            {"label": "Freeze authority", "value": address, "address": True},
            {"label": "Metadata edits", "value": "Locked"},
            {"label": "Metadata update authority", "value": address, "address": True},
            {"label": "Price · GeckoTerminal", "value": "$0.0000123"},
        ],
    }
    screen = detail(
        "memecoins",
        {
            "coin": {**fixtures.sample("memecoins"), "token_address": address},
            "token_lookup": basics,
        },
    )
    page.set_viewport_size({"width": width, "height": 844})
    open_screen(page, screen)
    facts = page.locator("[data-facts]")
    expect(facts).to_contain_text("Sample token")
    expect(facts).to_contain_text(address)
    expect(facts).to_contain_text("18446744073.709551615")
    expect(facts).to_contain_text("Locked")
    expect(page.locator(".detail")).to_have_count(1)
    expect(page.locator('[href="/wallets"]')).to_have_count(0)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.screenshot(path=str(tmp_path / f"token-basics-{width}.png"), full_page=True)


def test_token_search_names_render_as_text_and_typeahead_opens_details(page: Page):
    address = "ARPwPPWbaj3FYBf6k1Lt2jqRkv9JJUg3Hxav5aHKTEem"
    basics = {
        "address": address,
        "name": '<img src=x onerror="window.tokenScript=true">',
        "status": "pending",
        "facts": [{"label": "Mint authority", "value": "Pending"}],
    }
    screen = detail("memecoins", {"coin": fixtures.sample("memecoins"), "token_lookup": basics})
    open_screen(page, screen)
    expect(page.locator("[data-facts]")).to_contain_text(basics["name"])
    assert page.evaluate("window.tokenScript === undefined")
    reads = []

    def submit(route):
        reads.append(route.request.url)
        route.fulfill(content_type="text/html", body=fixtures.render(screen))

    page.route("http://app.test/memecoins?*", submit)
    page.clock.install()
    page.get_by_role("combobox").fill(address)
    expect(page.get_by_text("Press Enter to open token details.")).to_be_visible()
    page.clock.fast_forward(1000)
    assert reads == []
    page.get_by_role("combobox").press("Enter")
    expect(page).to_have_url(re.compile(r"/memecoins\?.*q=" + address))
    assert len(reads) == 1


@pytest.mark.parametrize("market", ["stocks", "memecoins", "sports"])
@pytest.mark.parametrize("width", [390, 1280])
def test_list_layout_and_navigation_are_shared(page: Page, market, width):
    page.set_viewport_size({"width": width, "height": 844})
    open_screen(page, listing(market, [fixtures.sample(market)]))
    expect(page.get_by_role("navigation", name="Market").get_by_role("link")).to_have_count(5)
    expect(
        page.get_by_role("navigation", name="Market").get_by_role("link", name="Trading")
    ).to_have_attribute("href", re.compile(r"/trading$"))
    expect(
        page.get_by_role("navigation", name="Market").get_by_role("link", name="Reports")
    ).to_be_visible()
    expect(page.locator(".ticker-list")).to_be_visible()
    expect(page.locator(".ticker")).to_have_count(1)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert page.locator(".ticker").first.bounding_box()["y"] < 450
    expect(page.get_by_text(fixtures.SENTINEL)).to_have_count(0)


@pytest.mark.parametrize("width", [390, 1280])
def test_top_sports_rank_leads_and_fits_the_board(page: Page, width: int):
    now = datetime.now(UTC)
    event = {
        **fixtures.sample("sports"),
        "id": "nba:pick",
        "status": "pre",
        "start_time": (now + timedelta(hours=2)).isoformat(),
        "view_state": {"started": False, "score_available": False, "label": "Upcoming"},
        "prediction": {
            "signal": "watch",
            "selection": "away",
            "away_probability": 0.61,
            "home_probability": 0.39,
            "away_market_probability": 0.53,
            "home_market_probability": 0.47,
            "edge": 0.08,
            "observed_at": now.isoformat(),
        },
    }
    lower = {
        **event,
        "id": "nba:lower",
        "prediction": {
            **event["prediction"],
            "signal": "lean",
            "away_market_probability": 0.58,
            "home_market_probability": 0.42,
            "edge": 0.03,
        },
    }
    page.set_viewport_size({"width": width, "height": 844})
    open_screen(page, listing("sports", [lower, event]))

    expect(page.locator(".ticker").first).to_have_attribute(
        "href", re.compile(r"^/game/nba:pick(\?|$)")
    )
    expect(page.locator(".ticker").first.locator(".rank-detail")).to_contain_text(
        "61% win · +8.0 pp vs odds"
    )
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert page.locator(".ticker").first.bounding_box()["y"] < 450


def test_tag_filter_chips_hide_and_show_rows(page: Page):
    items = [fixtures.scored_stock(), {**fixtures.sample("stocks"), "ticker": "SLOW"}]
    open_screen(page, listing("stocks", items))
    expect(page.locator(".ticker")).to_have_count(2)
    page.get_by_role("button", name=re.compile("running")).click()
    expect(page.locator(".ticker:visible")).to_have_count(1)
    page.get_by_role("button", name=re.compile("running")).click()
    expect(page.locator(".ticker:visible")).to_have_count(2)


@pytest.mark.parametrize("width", [320, 390, 768, 1280])
@pytest.mark.parametrize("scores", [(68, 72), (119, 123)])
def test_sports_leader_is_larger_and_score_stays_on_right(page: Page, width, scores):
    event = fixtures.sample("sports")
    event.update(away_score=scores[0], home_score=scores[1])
    event["prediction"] = {
        "home_probability": 0.4,
        "away_probability": 0.6,
        "selection": "home",
        "signal": "watch",
    }
    page.set_viewport_size({"width": width, "height": 844})
    open_screen(page, listing("sports", [event]))
    expect(page.locator(".sports-team.is-highlighted")).to_have_text("NYK")
    expect(page.locator(".prediction-glyph [role=img]")).to_have_attribute(
        "aria-label",
        re.compile(r"BOS: sentiment pending a fresh model and comparable market price"),
    )
    expect(page.locator(".ticker-value strong")).to_have_text(f"{scores[0]} – {scores[1]}")
    identity = page.locator(".ticker-name").bounding_box()
    score = page.locator(".ticker-value").bounding_box()
    assert score["x"] >= identity["x"] + identity["width"]
    digits = page.locator(".ticker-value strong").bounding_box()
    assert digits["x"] >= identity["x"] + identity["width"]
    forecast = page.locator(".sports-forecast").bounding_box()
    assert forecast["x"] >= score["x"] + score["width"]
    tag = page.locator(".sports-matchup > .tag").bounding_box()
    assert tag["x"] + tag["width"] <= identity["x"]
    expect(page.locator(".sports-identity > .sports-league")).to_contain_text("NBA")
    assert page.locator(".ticker-list > *").count() == 1
    sizes = page.locator(".sports-team").evaluate_all(
        "teams => teams.map(team => parseFloat(getComputedStyle(team).fontSize))"
    )
    assert sizes[1] > sizes[0]
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.locator(".sports-matchup").focus()
    assert page.locator(".sports-matchup").evaluate("el => el === document.activeElement")


@pytest.mark.parametrize("width", [320, 390, 768, 1280])
def test_sports_row_uses_stock_spacing_and_glyph_size(page: Page, width):
    page.set_viewport_size({"width": width, "height": 844})
    measure = """row => {
        const style = getComputedStyle(row);
        const glyph = row.querySelector('.ticker-score').getBoundingClientRect();
        return [style.minHeight, style.padding, style.columnGap, glyph.width, glyph.height];
    }"""
    open_screen(page, listing("stocks", [fixtures.scored_stock()]))
    stock_layout = page.locator(".ticker").evaluate(measure)
    page.unroute("http://app.test/")
    event = fixtures.sample("sports")
    event.update(away_score=5, home_score=3, league="mlb")
    open_screen(page, listing("sports", [event]))
    assert page.locator(".ticker").evaluate(measure) == stock_layout
    if width <= 760:
        assert page.locator(".ticker").bounding_box()["height"] <= 62
    assert page.locator(".ticker-list > *").count() == 1


def game_with_forecasts():
    now = datetime.now(UTC)
    event = fixtures.sample("sports")
    event.update(
        id="nfl:123",
        league="nfl",
        away_abbreviation="ATL",
        away_team_name="Atlanta Falcons",
        home_abbreviation="GB",
        home_team_name="Green Bay Packers",
        away_score=7,
        home_score=7,
        start_time=(now + timedelta(minutes=5)).isoformat(),
        prediction={
            "observed_at": now.isoformat(),
            "model_version": "team-form-v1",
            "home_probability": 0.5914,
            "away_probability": 0.4086,
            "home_market_probability": 0.6846,
            "away_market_probability": 0.3154,
            "selection": "away",
            "signal": "watch",
            "edge": 0.0932,
            "factors": {
                "home_probability_pct": 59.14,
                "home_record_delta_pp": 3.64,
                "home_venue_delta_pp": 5.5,
                "home_clamp_delta_pp": 0,
            },
        },
    )
    event["prediction_history"] = [
        {**event["prediction"], "observed_at": (now - timedelta(minutes=10)).isoformat()},
        event["prediction"],
    ]
    return event


@pytest.mark.parametrize("width", [320, 390, 1280])
def test_value_row_opens_the_same_team_chart_and_glyph(page: Page, width):
    event = game_with_forecasts()
    board = listing("sports", [event])
    page.set_viewport_size({"width": width, "height": 844})
    open_screen(page, board)
    expect(page.locator(".sports-row-opinion")).to_have_text("ATL · +9.3 points vs market")
    expect(page.locator(".prediction-glyph .indicator-glyph")).to_have_attribute(
        "aria-label", re.compile("ATL: RATi 9.3 pp above Sportsbook")
    )
    assert page.locator(".ticker-list > *").count() == 1
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    screen = detail("sports", event, outcome="away", contract="winner")
    href = board["rows"][0]["href"]
    page.route(
        "http://app.test" + href,
        lambda r: r.fulfill(content_type="text/html", body=fixtures.render(screen)),
    )
    page.locator(".sports-matchup").click()
    expect(page).to_have_url("http://app.test" + href)
    expect(page.locator(".prediction-outcomes a[aria-current]")).to_contain_text("ATL")
    expect(page.locator(".prediction-gap")).to_contain_text("ATL · RATi − market")
    expect(page.locator(".prediction-gap")).to_contain_text("+9.3 pp")
    expect(page.get_by_role("region", name="ATL probability history")).to_be_visible()


@pytest.mark.parametrize("width", [320, 390, 1280])
def test_sports_detail_uses_one_outcome_and_market_gap(page: Page, width):
    event = game_with_forecasts()
    page.set_viewport_size({"width": width, "height": 844})
    open_screen(page, detail("sports", event, outcome="home"))
    opinion = page.get_by_role("region", name="Outcome market")
    expect(opinion.locator(".prediction-outcomes a[aria-current]")).to_contain_text("GB")
    expect(opinion.locator(".prediction-quote")).to_contain_text("59.1%")
    expect(opinion.locator(".prediction-quote")).to_contain_text("68.5%")
    expect(opinion.locator(".prediction-gap")).to_contain_text("-9.3 pp")
    expect(opinion.locator(".prediction-gap")).to_contain_text("Below Sportsbook")
    chart = opinion.get_by_role("region", name="GB probability history")
    expect(chart.get_by_role("img")).to_be_visible()
    expect(chart.locator("path")).to_have_count(2)
    glyph = opinion.locator(".indicator-glyph")
    expect(glyph).to_have_attribute("data-sentiment", "negative")
    expect(glyph).to_have_attribute("aria-label", re.compile("GB: RATi 9.3 pp below Sportsbook"))
    opinion.get_by_text("Sentiment, attention, and risk", exact=True).click()
    reading = opinion.locator("[data-sports-indicator-reading]")
    expect(reading).to_contain_text("GB: RATi 9.3 pp below Sportsbook")
    expect(reading).to_contain_text("Model and market limits apply")
    opinion.get_by_text("Model, data, and settlement", exact=True).click()
    expect(opinion.locator(".prediction-factors")).to_contain_text("Season record")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

    # Each outcome link changes the whole comparison, including its chart.
    other_screen = detail("sports", event, outcome="away")
    html = fixtures.render(other_screen)
    page.route(
        "http://app.test/?contract=winner&outcome=away",
        lambda r: r.fulfill(content_type="text/html", body=html),
    )
    opinion.get_by_role("link", name=re.compile(r"ATL 40.9%")).click()
    expect(page.locator(".prediction-quote")).to_contain_text("40.9%")
    expect(page.locator(".prediction-gap")).to_contain_text("+9.3 pp")
    expect(page.locator(".prediction-glyph .indicator-glyph")).to_have_attribute(
        "data-sentiment", "positive"
    )
    expect(page.get_by_role("region", name="ATL probability history")).to_be_visible()


def test_sports_detail_poll_refreshes_selected_outcome_and_chart(page: Page):
    page.clock.install()
    event = game_with_forecasts()
    event["prediction"]["observed_at"] = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    event["prediction_history"] = [event["prediction"]]
    screen = detail("sports", event)
    assert screen["refresh_url"].endswith("?contract=winner&outcome=away")
    open_screen(page, screen)
    expect(page.locator(".prediction-history")).to_contain_text("1 saved time")
    updated = {
        **event,
        "prediction": {
            **event["prediction"],
            "observed_at": datetime.now(UTC).isoformat(),
            "away_market_probability": 0.5,
            "home_market_probability": 0.5,
        },
    }
    updated["prediction_history"] = [event["prediction"], updated["prediction"]]
    next_screen = detail("sports", updated, outcome="away")
    next_screen["opinion_html"] = fixtures.web.templates.env.get_template(
        "_sports_opinion.html"
    ).render(screen=next_screen)
    page.route("http://app.test" + screen["refresh_url"], lambda r: r.fulfill(json=next_screen))
    page.clock.fast_forward(60000)
    expect(page.locator(".prediction-history")).to_contain_text("2 saved times")
    expect(page.locator(".prediction-quote")).to_contain_text("50.0%")
    expect(page.locator(".prediction-gap")).to_contain_text("-9.1 pp")
    expect(page.locator(".prediction-outcomes a[aria-current]")).to_contain_text("ATL")


def test_cup_full_page_refresh_keeps_outcome_when_value_moves_to_other_side(page: Page):
    now = datetime.now(UTC).isoformat()
    event = {
        "id": "golf:401824815",
        "name": "Presidents Cup",
        "analysis": {
            "captured_at": now,
            "model_version": "cup-ranking-v1",
            "prediction": {
                "usa": 0.6,
                "international": 0.3,
                "tie": 0.1,
                "expected_usa": 16,
                "expected_international": 14,
            },
        },
        "contract_quotes": [
            {
                "contract_key": "winner-half-tie",
                "outcome_key": "international",
                "source": "polymarket",
                "probability": 0.25,
                "observed_at": now,
            }
        ],
    }
    screen = detail("sports", event, contract="winner-half-tie")
    page.clock.install()
    open_screen(page, screen)
    expect(page.locator(".prediction-outcomes a[aria-current]")).to_contain_text("International")
    event["contract_quotes"][0]["probability"] = 0.45
    updated = detail("sports", event, contract="winner-half-tie", outcome="international")
    url = "http://app.test" + screen["surface_url"]
    page.route(url, lambda r: r.fulfill(content_type="text/html", body=fixtures.render(updated)))
    with page.expect_response(url):
        page.clock.fast_forward(60000)
    expect(page.locator(".prediction-outcomes a[aria-current]")).to_contain_text("International")
    expect(page.locator(".prediction-gap")).to_contain_text("-10.0 pp")
    expect(page.get_by_role("region", name="International probability history")).to_be_visible()


def test_narrow_stock_rows_align_values_above_the_quote_time(page: Page):
    page.set_viewport_size({"width": 390, "height": 844})
    open_screen(page, listing("stocks", [fixtures.scored_stock()]))
    row = page.locator(".ticker").first
    expect(row).to_be_visible()
    box = row.bounding_box()
    assert box is not None and box["height"] <= 96
    selectors = (".ticker-trend", ".ticker-name", ".ticker-value", ".ticker-score")
    children = [row.locator(selector).bounding_box() for selector in selectors]
    children = [item for item in children if item is not None]
    centers = [item["y"] + item["height"] / 2 for item in children]
    assert max(centers) - min(centers) <= 4
    timestamp = row.locator("[data-quote-time]").bounding_box()
    assert timestamp["y"] >= max(item["y"] + item["height"] for item in children)


def test_chart_renders_real_points_and_empty_history(page: Page):
    screen = detail("memecoins", {"coin": fixtures.sample("memecoins"), "history": []})
    screen.pop("refresh_url")
    screen["series"] = [
        {"time": "2026-09-12T12:00:00Z", "value": 1},
        {"time": "2026-09-12T13:00:00Z", "value": 2},
    ]
    open_screen(page, screen)
    expect(page.get_by_role("img", name=re.compile("Price history:"))).to_be_visible()
    assert page.locator(".chart-line").get_attribute("d").startswith("M")
    screen["series"] = []
    page.unroute("http://app.test/")
    open_screen(page, screen)
    expect(page.get_by_text("Price history will appear here.")).to_be_visible()
    expect(page.locator(".price-chart")).to_be_hidden()


def test_call_requires_confirmation_and_keeps_internal_error_private(page: Page):
    screen = detail("memecoins", {"coin": fixtures.sample("memecoins"), "can_call": True})
    screen.pop("refresh_url")
    submitted = []

    def record(route):
        submitted.append(route.request.post_data_json)
        route.fulfill(status=409, json={"detail": fixtures.SENTINEL})

    page.route("**/api/memecoins/*/calls", record)
    open_screen(page, screen, {"id": "test-user"})
    page.get_by_role("button", name="Make Call", exact=True).click()
    assert submitted == []
    page.get_by_role("button", name="Cancel", exact=True).click()
    assert submitted == []
    page.get_by_role("button", name="Make Call", exact=True).click()
    page.get_by_role("button", name="Confirm Call", exact=True).click()
    expect(page.locator("[data-action-status]")).to_have_text(
        "Please try again when the price is current."
    )
    assert submitted == [{"expected_price": fixtures.sample("memecoins")["price"]}]
    expect(page.get_by_text(fixtures.SENTINEL)).to_have_count(0)


screen_client = fixtures.screen_client


@pytest.mark.parametrize("market", ["memecoins", "sports"])
@pytest.mark.parametrize("view", ["list", "map", "detail"])
@pytest.mark.parametrize("width", [390, 1280])
def test_actual_routes_refresh_pending_values(
    page: Page, screen_client, monkeypatch, market, view, width
):
    from urllib.parse import urlsplit

    from runner_web import main as web

    coin = {**fixtures.sample("memecoins"), "stale": True}
    event = fixtures.sample("sports")
    event.update(status="pre", away_score=0, home_score=0)
    event["view_state"].update(score_available=False, label="Game started")
    monkeypatch.setattr(web, "memecoin_market", lambda **kw: {"rows": [coin]})
    monkeypatch.setattr(web, "market_actor_map", lambda *a: {})
    monkeypatch.setattr(
        web,
        "_memecoin_detail_payload",
        lambda *a: {"coin": coin, "calls": [], "can_call": not coin["stale"]},
    )
    monkeypatch.setattr(web, "product_for_request", lambda *a: market)
    monkeypatch.setattr(web, "sports_slate", lambda *a: {"events": [event]})
    monkeypatch.setattr(web, "sports_event", lambda *a: event)

    def serve(route):
        url = urlsplit(route.request.url)
        response = screen_client.get(url.path + ("?" + url.query if url.query else ""))
        route.fulfill(
            status=response.status_code,
            headers=dict(response.headers),
            body=response.content,
        )

    page.route("http://app.test/**", serve)
    page.set_viewport_size({"width": width, "height": 844})
    page.clock.install()
    path = (
        "/memecoins/coin/solana-test"
        if market == "memecoins" and view == "detail"
        else "/game/nba:123"
        if view == "detail"
        else f"/memecoins?view={view}"
        if market == "memecoins"
        else f"/?league=nba&view={view}"
    )
    page.goto("http://app.test" + path)
    surface = page.locator("[data-live-surface]")
    pending = "Price paused" if market == "memecoins" else "Score pending"
    expect(surface.get_by_text(pending, exact=True).first).to_be_visible()
    for price, away, home in [(0.000020, 72, 68), (0.000021, 74, 70)]:
        coin.update(stale=False, price=price)
        event.update(status="in", away_score=away, home_score=home)
        event["view_state"].update(score_available=True, label="Live")
        page.clock.fast_forward(60000)
        expected = f"${price:.6f}".rstrip("0") if market == "memecoins" else f"{away} – {home}"
        expect(
            page.locator("[data-live-surface]").get_by_text(expected, exact=True)
        ).to_be_visible()
        expect(page.locator("[data-live-surface]").get_by_text(pending, exact=True)).to_have_count(
            0
        )
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    expect(page.get_by_text(fixtures.SENTINEL)).to_have_count(0)


changing_detail = fixtures.changing_detail


@pytest.fixture
def live_detail_page(page, screen_client, changing_detail):
    from urllib.parse import urlsplit

    def serve(route):
        url = urlsplit(route.request.url)
        response = screen_client.get(url.path + ("?" + url.query if url.query else ""))
        route.fulfill(
            status=response.status_code, headers=dict(response.headers), body=response.content
        )

    page.route("http://app.test/**", serve)
    page.clock.install()
    return page


@pytest.mark.parametrize(
    "market,subject,path",
    [
        ("stocks", "OPK", "/stock/OPK"),
        ("memecoins", "solana-test", "/memecoins/coin/solana-test"),
    ],
)
@pytest.mark.parametrize("width", [390, 1280])
def test_actual_detail_refresh_keeps_call_confirmation_and_focus(
    live_detail_page, changing_detail, market, subject, path, width
):
    page = live_detail_page
    page.set_viewport_size({"width": width, "height": 844})
    submissions = []

    def commit(route):
        submissions.append(route.request.post_data_json)
        changing_detail["active"] = False
        route.fulfill(json={"call": {"status": "closed"}})

    page.route("**/api/*calls/**/close", commit)
    page.goto("http://app.test" + path)
    expect(page.locator("[data-call-outcome]")).to_contain_text(["+4.0%"])
    # The Call record reads as one line: every fact shares a baseline, with the
    # share link trailing them rather than sitting under the list.
    labels = page.locator(".call-record .facts dt")
    expect(labels).to_have_count(2)
    tops = labels.evaluate_all(
        "nodes => nodes.map(node => Math.round(node.getBoundingClientRect().top))"
    )
    assert len(set(tops)) == 1, tops
    record = page.locator(".call-record").bounding_box()
    # Entry and status share a row; the actions may wrap under them on mobile.
    assert record["height"] < 120, record
    share = page.locator(".call-record .call-share")
    if share.count():
        expect(share).to_be_visible()
        assert share.bounding_box()["y"] < record["y"] + record["height"]
    for price, value in [(3, "+100.0%"), (4.5, "+200.0%")]:
        changing_detail["price"] = price
        page.clock.fast_forward(60000)
        expect(page.locator("[data-value]")).to_have_text(f"${price:.2f}")
        expect(page.locator("[data-call-outcome]")).to_contain_text([value])
    page.get_by_role("button", name="Close Call", exact=True).click()
    confirm = page.get_by_role("button", name="Confirm Call", exact=True)
    expect(confirm).to_be_focused()
    changing_detail["price"] = 6
    page.clock.fast_forward(60000)
    expect(page.locator("[data-value]")).to_have_text("$6.00")
    expect(page.locator(".call-confirm")).to_be_visible()
    expect(confirm).to_be_focused()
    # Memecoin Calls close at the next quote, so their terms name no price.
    terms = page.locator("[data-confirm-terms]")
    expect(terms).to_contain_text("next quote" if market == "memecoins" else "$4.5")
    confirm.click()
    expect(page.locator("[data-confirm-status]")).to_contain_text("confirm again")
    assert submissions == []
    expect(terms).to_contain_text("next quote" if market == "memecoins" else "$6")
    confirm.click()
    expect(page.get_by_role("button", name="Make Call", exact=True)).to_be_visible()
    assert submissions == [{"expected_price": 6}]
    expect(page.get_by_role("button", name="Close Call", exact=True)).to_have_count(0)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_coin_paused_action_recovers_and_settlement_preserves_dialog(
    live_detail_page, changing_detail
):
    page = live_detail_page
    changing_detail["paused"] = True
    page.goto("http://app.test/memecoins/coin/solana-test")
    expect(page.get_by_text("Price paused", exact=True)).to_be_visible()
    expect(page.get_by_role("button", name="Close Call", exact=True)).to_have_count(0)
    changing_detail["paused"] = False
    page.clock.fast_forward(60000)
    page.get_by_role("button", name="Close Call", exact=True).click()
    expect(page.locator(".call-confirm")).to_be_visible()
    changing_detail["active"] = False
    page.clock.fast_forward(60000)
    expect(page.get_by_role("button", name="Make Call", exact=True)).to_be_visible()
    expect(page.locator(".call-confirm")).to_be_visible()
    page.get_by_role("button", name="Confirm Call", exact=True).click()
    expect(page.locator("[data-confirm-status]")).to_contain_text("This Call has changed")


@pytest.mark.parametrize(
    "market,subject,path",
    [
        ("stocks", "OPK", "/stock/OPK"),
        ("memecoins", "solana-test", "/memecoins/coin/solana-test"),
    ],
)
def test_late_detail_response_is_discarded_after_navigation(
    live_detail_page, screen_client, changing_detail, market, subject, path
):
    page = live_detail_page
    page.goto("http://app.test" + path)
    expect(page.locator("[data-call-outcome]")).to_contain_text(["+4.0%"])
    held = []
    endpoint = f"/api/screens/{market}/{subject}/detail"
    page.route("http://app.test" + endpoint, lambda route: held.append(route))
    changing_detail["price"] = 9
    with page.expect_request("http://app.test" + endpoint):
        page.clock.fast_forward(60000)
    page.evaluate("history.pushState({}, '', '/stock/OTHER')")
    with page.expect_response("http://app.test" + endpoint):
        held[0].fulfill(json=screen_client.get(endpoint).json())
    # Yield through a frame after the fetch continuation.
    page.clock.run_for(20)
    expect(page.locator("[data-value]")).to_have_text("$1.56")
    expect(page.locator("[data-call-outcome]")).to_contain_text(["+4.0%"])


@pytest.mark.parametrize("market", ["stocks", "memecoins", "sports"])
@pytest.mark.parametrize("width", [390, 1280])
def test_call_record_shows_only_entry_and_status(page, market, width):
    raw = fixtures.sample(market)
    saved = {
        "status": "closed",
        "entry_price": 1.5,
        "exit_price": 3,
        "entry_at": "2026-09-11T18:00:00Z",
        "flash_reward": 100,
    }
    if market == "sports":
        saved = {
            "status": "settled",
            "selection": "away",
            "american_odds": 130,
            "created_at": "2026-09-11T18:00:00Z",
            "result": "loss",
            "reward_flash": 0,
        }
        screen = detail(market, raw, my_pick=saved)
    else:
        data = {"coin": raw} if market == "memecoins" else {"ticker": "OPK", "current": raw}
        screen = detail(market, data, active_call=saved)
    page.set_viewport_size({"width": width, "height": 844})
    open_screen(page, screen)
    record = page.get_by_role("region", name="Your Call")
    expect(record).to_be_visible()
    # Entry and status only: the choice, settlement terms and reward were noise.
    expect(record.locator("dt")).to_have_text(["Entry", "Status"])
    expect(record.locator("[data-call-entry]")).to_contain_text(screen["call"]["entry"])
    expect(record.locator("[data-call-outcome]")).to_contain_text(screen["call"]["outcome"])
    expect(record.locator("[data-call-choice]")).to_have_count(0)
    expect(record.locator("[data-call-terms]")).to_have_count(0)
    expect(record.locator("[data-call-reward]")).to_have_count(0)
    # A settled Call has nothing left to close.
    expect(record.get_by_role("button", name="Close Call")).to_have_count(0)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


@pytest.mark.parametrize("width", [390, 1280])
def test_an_open_call_offers_the_way_out_and_does_not_overflow(page, width):
    screen = detail(
        "stocks",
        {"ticker": "OPK", "current": fixtures.sample("stocks")},
        active_call={
            "status": "active",
            "entry_price": 2.28,
            "entry_at": "2026-09-11T18:00:00Z",
            "public_id": "call-1",
        },
    )
    page.set_viewport_size({"width": width, "height": 844})
    open_screen(page, screen, user={"id": "reader", "username": "reader", "display_name": "Reader"})

    record = page.get_by_role("region", name="Your Call")
    expect(record).to_be_visible()
    expect(record.get_by_role("button", name="Close Call")).to_be_visible()
    # The close control lives with the Call, not duplicated below it.
    expect(page.locator("[data-screen-actions]").locator("[data-action]")).to_have_count(0)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


@pytest.mark.parametrize("width", [320, 1280])
@pytest.mark.parametrize("end,expected", [(100.01, "+0.01%"), (200, "+100%"), (100, "+0%")])
def test_chart_scopes_magnitude_and_period_separately_from_daily_quote(page, width, end, expected):
    screen = detail("stocks", {"ticker": "OPK", "current": fixtures.sample("stocks")})
    screen.pop("refresh_url")
    screen.pop("chart_url")
    screen["series"] = [
        {"time": "2026-09-10T12:00:00Z", "value": 100},
        {"time": "2026-09-12T12:00:00Z", "value": end},
    ]
    page.set_viewport_size({"width": width, "height": 844})
    open_screen(page, screen)
    label = page.locator(".price-chart").get_attribute("aria-label")
    assert "$100.00 →" in label
    assert expected in label
    assert "Sep 10" in label and "Sep 12" in label
    expect(page.locator("[data-chart-summary]")).to_have_count(0)
    expect(page.locator("[data-chart-start]")).to_have_count(0)
    expect(page.locator("[data-chart-end]")).to_have_count(0)
    expect(page.locator("[data-change]")).to_have_text("+5.4%")
    # The move is already next to the price, so the scope line is just the date.
    scope = page.locator(".quote-scope")
    expect(scope).not_to_contain_text("Daily change")
    # The sample quote is stamped now, so any month will do.
    expect(scope.locator(".quote-time")).to_contain_text(
        re.compile(r"Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec")
    )
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_a_stock_header_reads_ticker_then_company_like_the_quote(page):
    """The left side mirrors the price block: the ticker leads, the company name
    sits under it the way the date sits under the price."""

    screen = detail(
        "stocks",
        {
            "ticker": "BRR",
            "company": "Silvia, Inc.",
            "current": fixtures.sample("stocks"),
        },
    )
    page.set_viewport_size({"width": 1280, "height": 844})
    open_screen(page, screen)

    heading = page.locator(".asset-heading")
    ticker = heading.locator("h1")
    company = heading.locator(".asset-name")
    expect(ticker).to_have_text("BRR")
    expect(company).to_have_text("Silvia, Inc.")
    assert company.bounding_box()["y"] > ticker.bounding_box()["y"]
    expect(page.locator(".quote-scope")).not_to_contain_text("Daily change")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_the_barrier_forecast_is_three_labelled_chances(page):
    """A reader gets the contract and the odds, not one blended number."""

    screen = detail("stocks", {"ticker": "OPK", "current": fixtures.sample("stocks")})
    screen.pop("refresh_url")
    screen.pop("chart_url")
    screen["item"]["runner_probability"] = 0.34
    screen["item"]["runner_probability_down"] = 0.41
    screen["item"]["runner_probability_timeout"] = 0.25
    screen["item"]["probability_contract"] = "+8% before -4% within 60 minutes"
    page.set_viewport_size({"width": 1280, "height": 844})
    open_screen(page, screen)

    line = page.locator("[data-chance-line]")
    expect(line).to_be_visible()
    expect(line.locator("[data-chance-up]")).to_have_text("34% upper first")
    expect(line.locator("[data-chance-down]")).to_have_text("41% lower first")
    expect(line.locator("[data-chance-timeout]")).to_have_text("25% neither")
    expect(line.locator("[data-chance-contract]")).to_have_text("+8% before -4% within 60 minutes")


def test_a_page_without_probabilities_shows_no_forecast_line(page):
    screen = detail("stocks", {"ticker": "OPK", "current": fixtures.sample("stocks")})
    screen.pop("refresh_url")
    screen.pop("chart_url")
    screen["item"].pop("runner_probability", None)
    page.set_viewport_size({"width": 390, "height": 844})
    open_screen(page, screen)

    expect(page.locator("[data-chance-line]")).to_have_count(0)


def test_the_gap_is_drawn_as_an_honest_dashed_stretch(page):
    """Past the last saved bar the chart keeps going, but as a dashed projection
    with a band and a label, never as invented candles."""

    screen = detail("stocks", {"ticker": "OPK", "current": fixtures.sample("stocks")})
    screen.pop("refresh_url")
    screen.pop("chart_url")
    screen["series"] = [
        {"time": "2026-09-12T12:00:00Z", "value": 100},
        {"time": "2026-09-12T12:05:00Z", "value": 101},
    ]
    screen["gap"] = {
        "anchor_time": "2026-09-12T12:05:00Z",
        "anchor_price": 101,
        "state": "stale",
        "market_open": False,
        "latency_seconds": 3600,
        "gap_minutes": 60,
        "band_pct": 0.4,
        "label": "Market closed · dashed line is our flat projection (±0.4%)",
        "path": [
            {"time": "2026-09-12T12:35:00Z", "price": 101, "low": 100.8, "high": 101.2},
            {"time": "2026-09-12T13:05:00Z", "price": 101, "low": 100.6, "high": 101.4},
        ],
    }
    open_screen(page, screen)
    line = page.locator(".chart-gap-line")
    # A flat projection is a horizontal dashed line, so it has no height of its
    # own to be "visible" by; assert its geometry and dash pattern instead.
    expect(line).to_have_count(1)
    dash = line.evaluate("node => getComputedStyle(node).strokeDasharray")
    assert dash.replace("px", "").startswith("5"), dash
    expect(page.locator(".chart-gap-band")).to_be_visible()
    # The projection explains itself to screen readers instead of carrying a
    # line of jargon under the chart.
    expect(page.locator(".chart-gap-note")).to_have_count(0)
    # The dashed stretch runs from the last bar to the clock, so the axis now
    # reaches the right edge instead of stopping at the saved data.
    offsets = [float(value) for value in re.findall(r"[ML]([-\d.]+),", line.get_attribute("d"))]
    assert offsets[0] != offsets[-1]
    assert offsets[-1] == pytest.approx(792, abs=1)
    label = page.locator(".price-chart").get_attribute("aria-label")
    assert "projection" in label


def test_single_chart_point_and_empty_refresh_clear_old_period(page):
    screen = detail("memecoins", {"coin": fixtures.sample("memecoins")})
    screen.pop("refresh_url")
    screen["series"] = [{"time": "2026-09-12T12:00:00Z", "value": 0.000018}]
    open_screen(page, screen)
    expect(page.locator(".chart-point")).to_be_visible()
    expect(page.locator(".price-chart")).to_have_attribute(
        "aria-label", re.compile("One saved price: \\$0\\.000018.*Sep 12")
    )
    screen["series"] = []
    page.unroute("http://app.test/")
    open_screen(page, screen)
    expect(page.locator(".price-chart")).to_be_hidden()
    expect(page.locator("[data-chart-status]")).to_have_text("Price history will appear here.")


def test_the_chart_is_drawn_in_the_colours_of_the_action_tag(page: Page):
    """A reader should see where a name turned from watch to setup to running
    without reading a table, so the line is split into one run per tag."""

    screen = detail("stocks", {"current": fixtures.scored_stock(), "ticker": "AAA"})
    screen.pop("refresh_url", None)
    screen.pop("chart_url", None)
    screen["series"] = [
        {"time": "2026-09-14T12:00:00Z", "value": 1},
        {"time": "2026-09-14T13:00:00Z", "value": 2},
        {"time": "2026-09-15T12:00:00Z", "value": 3},
        {"time": "2026-09-15T13:00:00Z", "value": 4},
        {"time": "2026-09-16T12:00:00Z", "value": 5},
        {"time": "2026-09-16T13:00:00Z", "value": 6},
    ]
    screen["states"] = [
        {"time": "2026-09-14T00:00:00Z", "tone": "watch"},
        {"time": "2026-09-15T06:00:00Z", "tone": "setup"},
        {"time": "2026-09-16T06:00:00Z", "tone": "running"},
    ]
    open_screen(page, screen)

    expect(page.locator(".chart-state.state-watch")).to_have_count(1)
    expect(page.locator(".chart-state.state-setup")).to_have_count(1)
    expect(page.locator(".chart-state.state-running")).to_have_count(1)
    legend = page.locator("[data-chart-state-legend] button")
    expect(legend).to_have_count(3)
    expect(legend).to_have_text(["Running", "Setup", "Watch"])
    expect(page.locator(".chart-state-label")).to_have_count(0)
    # Runs join up rather than leaving a gap at each change.
    watch_end = page.locator(".chart-state.state-watch").get_attribute("d").split("L")[-1]
    setup_start = page.locator(".chart-state.state-setup").get_attribute("d")
    assert setup_start.startswith("M" + watch_end)


def test_a_chart_without_state_history_keeps_one_plain_line(page: Page):
    screen = detail("stocks", {"current": fixtures.scored_stock(), "ticker": "AAA"})
    screen.pop("refresh_url", None)
    screen.pop("chart_url", None)
    screen["series"] = [
        {"time": "2026-09-16T12:00:00Z", "value": 1},
        {"time": "2026-09-16T13:00:00Z", "value": 2},
    ]
    screen["states"] = []
    open_screen(page, screen)

    expect(page.locator(".chart-state")).to_have_count(0)
    expect(page.locator(".chart-state-label")).to_have_count(0)
    expect(page.locator("[data-chart-state-legend]")).to_be_hidden()
    assert page.locator(".chart-line").get_attribute("d").startswith("M")


def _row(ticker: str, score: float) -> dict:
    row = {**fixtures.scored_stock(), "ticker": ticker, "score": score}
    row["score_detail"] = {
        "score": score,
        "penalties": [],
        "drivers": [
            {"key": "market", "label": "Market scanner", "value": score * 0.6},
            {"key": "news", "label": "News", "value": score * 0.4},
        ],
    }
    return row


def test_the_score_pie_reads_as_three_styles(page: Page):
    """Large and solid, large and ringed, small and ringed - told apart by size
    and fill before any number is read."""

    open_screen(page, listing("stocks", [_row("AAA", 88), _row("BBB", 52), _row("CCC", 24)]))

    bands = page.locator(".ticker-score")
    expect(bands).to_have_count(3)
    assert [bands.nth(i).get_attribute("data-band") for i in range(3)] == ["3", "2", "1"]
    sizes = [bands.nth(i).locator(".score-pie").bounding_box()["width"] for i in range(3)]
    assert sizes[0] == sizes[1] > sizes[2], sizes
    # The top band fills solid; the others have their middle taken out.
    masks = [
        bands.nth(i)
        .locator(".score-pie")
        .evaluate("el => getComputedStyle(el).webkitMaskImage || getComputedStyle(el).maskImage")
        for i in range(3)
    ]
    assert "gradient" not in (masks[0] or "none")
    assert all("gradient" in (mask or "") for mask in masks[1:])


def test_the_announced_row_wears_the_new_halo(page: Page):
    """The halo marks what the channel was most recently told, not what this
    reader happens not to have seen - one fact, the same for everyone, and it
    survives a reload."""

    rows = [_row("AAA", 88), _row("BBB", 52)]
    rows[0]["announced"] = True
    open_screen(page, listing("stocks", rows))

    expect(page.locator(".ticker.is-new")).to_have_count(1)
    expect(page.locator(".ticker.is-new")).to_have_attribute("href", "/stock/AAA")


@pytest.mark.parametrize("market", ["stocks", "memecoins", "sports"])
def test_search_remembers_viewed_items_and_clears_history(page, market):
    source = fixtures.sample(market)
    payload = {"coin": source, "history": []} if market == "memecoins" else source
    screen = detail(market, payload)
    open_screen(page, screen)
    search = page.get_by_role("combobox")
    search.click()
    expect(page.get_by_text("Recently viewed", exact=True)).to_be_visible()
    option = page.get_by_role("option")
    expect(option).to_have_count(1)
    expect(option).to_contain_text(screen["item"]["name"])
    expect(option).to_have_attribute("href", screen["item"]["href"])
    page.reload()
    page.get_by_role("combobox").click()
    expect(page.get_by_role("option")).to_have_count(1)
    page.get_by_role("button", name="Clear recently viewed").click()
    expect(page.get_by_role("option")).to_have_count(0)
    expect(page.get_by_text("Items you view will appear here.")).to_be_visible()
    page.get_by_role("combobox").press("Escape")
    expect(page.locator(".search-popup")).to_be_hidden()


def test_board_refresh_updates_status_without_interrupting_search(page: Page, monkeypatch):
    page.clock.install()
    clock = {
        "session": "regular",
        "eastern_now": "2026-08-24T15:59:00",
        "label": "Regular",
        "data_note": "Live",
        "scanner_active": True,
    }
    monkeypatch.setitem(fixtures.web.templates.env.globals, "market_clock", clock)
    screen = listing("stocks", [])
    screen["updated_label"] = "1m ago"
    open_screen(page, screen)
    expect(page.locator(".topbar .clock")).to_contain_text("REG")
    search = page.get_by_role("combobox")
    search.focus()
    clock.update(session="after", eastern_now="2026-08-24T16:00:00")
    screen["updated_label"] = "2m ago"
    page.route(
        "http://app.test/",
        lambda route: route.fulfill(content_type="text/html", body=fixtures.render(screen)),
    )
    page.clock.fast_forward(60000)
    expect(page.locator(".topbar .clock b")).to_have_text("AH")
    expect(page.locator(".topbar .clock")).to_contain_text("16:00 ET")
    expect(page.locator(".topbar .fresh")).to_contain_text("2m ago")
    expect(search).to_be_focused()
    screen["updated_label"] = ""
    page.clock.fast_forward(60000)
    expect(page.locator(".topbar .fresh")).to_have_count(0)
    expect(search).to_be_focused()


@pytest.mark.parametrize("market,query", [("stocks", "TE"), ("sports", "NYK")])
@pytest.mark.parametrize("width", [390, 1280])
def test_search_typeahead_keyboard_and_mobile_layout(page, width, market, query, tmp_path):
    page.set_viewport_size({"width": width, "height": 844})
    open_screen(page, listing(market, []))
    matches = listing(market, [fixtures.sample(market)])
    page.route(
        "http://app.test/?*",
        lambda route: route.fulfill(content_type="text/html", body=fixtures.render(matches)),
    )
    search = page.get_by_role("combobox")
    search.fill(query)
    expect(page.get_by_role("option")).to_have_count(1)
    expect(page.get_by_role("option")).to_contain_text(matches["rows"][0]["name"])
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.screenshot(path=str(tmp_path / f"search-{market}-{width}.png"))
    search.press("ArrowDown")
    expect(page.get_by_role("option")).to_have_attribute("aria-selected", "true")
    href = matches["rows"][0]["href"]
    page.route(f"http://app.test{href}", lambda route: route.fulfill(body="Selected result"))
    search.press("Enter")
    expect(page).to_have_url(f"http://app.test{href}")


def test_search_handles_storage_and_network_failure(page):
    page.add_init_script(
        "Storage.prototype.getItem = () => {throw new Error('blocked')};"
        "Storage.prototype.setItem = () => {throw new Error('blocked')};"
    )
    open_screen(page, listing("stocks", []))
    page.route("http://app.test/?*", lambda route: route.fulfill(status=503))
    search = page.get_by_role("combobox")
    search.fill("TEST")
    expect(page.get_by_text("Press Enter to search.")).to_be_visible()
    search.fill("")
    expect(page.get_by_text("Recently viewed", exact=True)).to_be_visible()
    page.locator(".brand").focus()
    expect(page.locator(".search-popup")).to_be_hidden()


def test_search_ignores_late_matches_and_keeps_history_in_view_order(page):
    page.add_init_script("""localStorage.setItem('rati:recently-viewed:stocks:v1', JSON.stringify([
      {name:'OLD', subtitle:'Older view', href:'/stock/OLD'},
      {name:'OPK', subtitle:'Previous name', href:'/stock/OPK'},
      {name:'Unsafe', href:'https://other.test/stock/BAD'}
    ]));""")
    open_screen(page, detail("stocks", {"ticker": "OPK", "current": fixtures.sample("stocks")}))
    search = page.get_by_role("combobox")
    search.click()
    expect(page.get_by_role("option")).to_have_count(2)
    expect(page.get_by_role("option").first).to_contain_text("OPK")
    expect(page.get_by_role("option").last).to_contain_text("OLD")
    page.evaluate("""() => {
      const original = window.fetch; window.searchResponses = {};
      window.fetch = (url, options) => new URL(url, location.href).searchParams.has('q')
        ? new Promise(resolve => {
          window.searchResponses[new URL(url).searchParams.get('q')] = resolve;
        })
        : original(url, options);
    }""")
    search.fill("OLD")
    page.wait_for_function("Boolean(window.searchResponses.OLD)")
    search.fill("NEW")
    page.wait_for_function("Boolean(window.searchResponses.NEW)")
    for ticker in ["NEW", "OLD"]:
        html = fixtures.render(listing("stocks", [{**fixtures.sample("stocks"), "ticker": ticker}]))
        page.evaluate(
            "([ticker, html]) => window.searchResponses[ticker](new Response(html))",
            [ticker, html],
        )
    expect(page.get_by_role("option")).to_have_count(1)
    expect(page.get_by_role("option")).to_contain_text("NEW")
    search.press("Escape")
    expect(page.locator(".search-popup")).to_be_hidden()


@pytest.mark.parametrize("width", [320, 390, 1280])
def test_memecoin_list_uses_shared_glyph_with_readable_unknowns(page: Page, width):
    from tests.test_memecoin_indicator import assessed_coin

    page.set_viewport_size({"width": width, "height": 844})
    coins = [
        assessed_coin(id="low", score=24, rug_score=10),
        assessed_coin(id="mid", score=58),
        assessed_coin(id="high", score=80, rug_score=70),
        fixtures.sample("memecoins"),
    ]
    open_screen(page, listing("memecoins", coins))
    # Memecoins draw the Well: one size, attention a gauge, its score printed below.
    glyphs = page.locator(".indicator-glyph--well")
    expect(glyphs).to_have_count(4)
    sizes = {round(glyphs.nth(i).locator("svg").bounding_box()["width"]) for i in range(4)}
    assert len(sizes) == 1
    expect(glyphs.locator(".well-score-label")).to_have_text(["24", "58", "80", "—"])
    lengths = [
        glyphs.nth(i).evaluate(
            "el => [...el.querySelectorAll('.well-slice')]"
            ".reduce((sum, arc) => sum + arc.getTotalLength(), 0)"
        )
        for i in range(3)
    ]
    assert lengths[0] < lengths[1] < lengths[2]
    expect(glyphs.nth(3).locator(".well-slice")).to_have_count(0)
    expect(glyphs.nth(3)).to_have_attribute("data-mix", "unknown")
    expect(glyphs.nth(3)).to_have_accessible_name(re.compile("Attention unavailable"))
    # The stock row: a sparkline cell for every coin, no caption under the glyph.
    expect(page.locator(".ticker .mini-chart")).to_have_count(4)
    expect(page.get_by_text("Market quote", exact=True)).to_have_count(0)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


@pytest.mark.parametrize("width", [320, 390, 1280])
def test_golf_score_and_glyph_share_the_team_row_columns(page: Page, width):
    event = {
        "id": "golf:401824815",
        "name": "Presidents Cup",
        "scoring_format": "match_play",
        "status": "in",
        "start_time": datetime.now(UTC).isoformat(),
        "teams": [
            {"name": "USA", "points": 3, "points_display": "3"},
            {"name": "International", "points": 2, "points_display": "2"},
        ],
    }
    page.set_viewport_size({"width": width, "height": 844})
    open_screen(page, listing("sports", [event]))
    expect(page.locator(".sports-team.is-highlighted")).to_have_text("USA")
    name = page.locator(".ticker-name").bounding_box()
    score = page.locator(".sports-score").bounding_box()
    glyph = page.locator(".sports-forecast").bounding_box()
    assert score["x"] >= name["x"] + name["width"]
    assert glyph["x"] >= score["x"] + score["width"]
    assert abs(glyph["y"] + glyph["height"] / 2 - score["y"] - score["height"] / 2) < 4
    assert page.locator(".ticker-list > *").count() == 1
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_a_memecoin_chart_is_drawn_in_its_tag_colours(page: Page):
    """Memecoins carry the same tags, saved with each quote, so their chart
    turns colour where the coin turned from untagged to setup to running."""

    screen = detail("memecoins", {"coin": fixtures.sample("memecoins")})
    screen.pop("refresh_url", None)
    screen["series"] = [
        {"time": f"2026-09-27T12:{minute:02d}:00Z", "value": value}
        for minute, value in ((0, 1), (5, 1.1), (10, 1.3), (15, 1.6), (20, 2.2), (25, 3))
    ]
    screen["states"] = [
        {"time": "2026-09-27T11:55:00Z", "tone": "none"},
        {"time": "2026-09-27T12:07:00Z", "tone": "setup"},
        {"time": "2026-09-27T12:17:00Z", "tone": "running"},
    ]
    open_screen(page, screen)

    expect(page.locator(".chart-state.state-setup")).to_have_count(1)
    expect(page.locator(".chart-state.state-running")).to_have_count(1)
    # The untagged start stays the plain line and is not in the legend.
    none = page.locator(".chart-state.state-none")
    assert none.count() == 0 or none.first.evaluate("n => getComputedStyle(n).stroke") == "none"
    expect(page.locator("[data-chart-state-legend] button")).to_have_text(["Running", "Setup"])


def test_a_stretch_without_prices_is_a_hole_not_a_line(page: Page):
    """Weeks with no saved prices break the line and are shaded, so a reader does
    not take one long straight segment for a steady move. Overnights stay joined."""

    screen = detail("stocks", {"current": fixtures.scored_stock(), "ticker": "AAA"})
    screen.pop("refresh_url", None)
    screen.pop("chart_url", None)
    days = [1, 2, 3, 20, 21, 22]
    screen["series"] = [
        {"time": f"2026-09-{day:02}T{hour}:00:00Z", "value": day + hour / 100}
        for day in days
        for hour in (14, 15, 16)
    ]
    open_screen(page, screen)

    expect(page.locator(".chart-hole-band")).to_have_count(1)
    expect(page.locator(".chart-hole-line")).to_have_count(1)
    assert page.locator(".chart-line").get_attribute("d").count("M") == 2
    assert page.locator(".chart-area").get_attribute("d").count("Z") == 2
    band = page.locator(".chart-hole-band")
    expect(band.locator("title")).to_have_text("No saved prices, Sep 3 to Sep 20")
    label = page.locator(".price-chart").get_attribute("aria-label")
    assert "One stretch has no saved prices." in label
