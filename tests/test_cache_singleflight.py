import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from runner_web import main


@pytest.fixture
def cache(monkeypatch):
    monkeypatch.setattr(main, "PROCESS_ROLE", "web")
    monkeypatch.setattr(main, "PUBLIC_SCREEN_DATA_CACHE", {})
    monkeypatch.setattr(main, "PUBLIC_SCREEN_DATA_REFRESHING", set())
    monkeypatch.setattr(main, "PUBLIC_SCREEN_DATA_CONDITION", threading.Condition())
    monkeypatch.setattr(main, "CACHE_BUILD_WAIT_SECONDS", 0.01)
    monkeypatch.setattr(main, "shared_cache_get", lambda key: None)
    writes = []
    monkeypatch.setattr(main, "shared_cache_set", lambda *args: writes.append(args))
    return writes


@pytest.mark.parametrize("expired", [False, True])
def test_timeout_never_steals_a_running_build(cache, expired):
    key, shared = main._public_screen_cache_keys("runners-pulse", "public")
    if expired:
        expiry = time.monotonic() - main.CACHE_STALE_GRACE_SECONDS - 1
        main.PUBLIC_SCREEN_DATA_CACHE[key] = (expiry, {"version": "expired"})
    started = threading.Event()
    release = threading.Event()
    payload = {"version": "fresh"}

    def build():
        started.set()
        assert release.wait(2)
        return payload

    def duplicate():
        pytest.fail("a waiting caller took over the live build")

    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(main._public_screen_data, "runners-pulse", "public", build)
        try:
            assert started.wait(2)
            for _ in range(2):
                with pytest.raises(HTTPException) as caught:
                    main._public_screen_data("runners-pulse", "public", duplicate)
                assert caught.value.status_code == 503
                assert main.PUBLIC_SCREEN_DATA_REFRESHING == {key}
        finally:
            release.set()
        assert first.result(timeout=2) is payload
    assert not main.PUBLIC_SCREEN_DATA_REFRESHING
    assert main._public_screen_data("runners-pulse", "public", duplicate) is payload
    assert cache == [(shared, payload, int(main.PUBLIC_SCREEN_CACHE_TTL_SECONDS))]


def test_worker_owned_stale_input_is_marked_and_never_republished(cache, monkeypatch):
    monkeypatch.setattr(main, "REQUIRE_EDGE_PROXY_SECRET", False)
    key, _ = main._public_screen_cache_keys("runners-pulse", "public")
    stale = {"updated_at": "2026-12-30T17:59:00Z"}
    main.PUBLIC_SCREEN_DATA_CACHE[key] = (time.monotonic() - 2, stale)
    app = FastAPI()
    app.middleware("http")(main.security_headers)

    def pulse():
        return main._public_screen_data("runners-pulse", "public", lambda: {"version": "new"})

    @app.get("/")
    def screen():
        return main._public_screen_data("stock-list", "public", pulse)

    with TestClient(app) as client:
        response = client.get("/")
        assert response.json() == stale
        assert response.headers["X-RATi-Cache"] == "stale"
        assert int(response.headers["X-RATi-Cache-Expired-Seconds"]) >= 2
        assert "no-store" in response.headers["Cache-Control"]
        assert not cache
        assert not main.PUBLIC_SCREEN_DATA_REFRESHING
        assert set(main.PUBLIC_SCREEN_DATA_CACHE) == {key}
        main.PUBLIC_SCREEN_DATA_CACHE[key] = (
            time.monotonic() - main.CACHE_STALE_GRACE_SECONDS,
            stale,
        )
        fresh = client.get("/")
        assert fresh.json() == {"version": "new"}
        assert "X-RATi-Cache" not in fresh.headers
        assert len(cache) == 2


def test_refresh_thread_start_failure_releases_key(cache, monkeypatch):
    key, _ = main._public_screen_cache_keys("ticker-detail", "ONE")
    main.PUBLIC_SCREEN_DATA_CACHE[key] = (time.monotonic() - 1, {"version": "old"})

    def fail_start(self):
        raise RuntimeError("thread unavailable")

    monkeypatch.setattr(threading.Thread, "start", fail_start)
    with pytest.raises(RuntimeError, match="thread unavailable"):
        main._public_screen_data("ticker-detail", "ONE", dict)
    assert not main.PUBLIC_SCREEN_DATA_REFRESHING


def test_worker_warmer_respects_active_build_and_cleans_up_failure(cache, monkeypatch):
    key, _ = main._public_screen_cache_keys("runners-pulse", "public")
    main.PUBLIC_SCREEN_DATA_REFRESHING.add(key)
    attempts = []

    def fail():
        attempts.append(True)
        raise RuntimeError("offline")

    monkeypatch.setattr(main, "_warm_list_charts", lambda: None)
    monkeypatch.setattr(
        main, "_public_screen_refreshers", lambda: [("runners-pulse", "public", fail, 60)]
    )
    main._warm_public_screens_once()
    assert not attempts
    assert main.PUBLIC_SCREEN_DATA_REFRESHING == {key}
    main.PUBLIC_SCREEN_DATA_REFRESHING.clear()
    main._warm_public_screens_once()
    assert attempts == [True]
    assert not main.PUBLIC_SCREEN_DATA_REFRESHING
