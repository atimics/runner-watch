import json
import os
import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from unittest.mock import Mock
from urllib.parse import urlsplit

import pytest

from runner_web import cluster_worth as cluster
from runner_web.database import DatabaseConnection, postgres_statement


def _seed(db):
    db.execute(
        "CREATE TEMP TABLE sec_filings (accession TEXT PRIMARY KEY, ticker TEXT, "
        "form TEXT DEFAULT '4', actor_cik INTEGER, evidence_json TEXT, "
        "filed_at TEXT DEFAULT '2026-01-01', created_at TEXT DEFAULT '2026-01-01', "
        "updated_at TEXT DEFAULT '2026-01-01', filing_url TEXT, actor TEXT DEFAULT 'Fund')"
    )
    db.executemany(
        "INSERT INTO sec_filings (accession,ticker,actor_cik,evidence_json) VALUES (?,?,?,?)",
        [
            ("legacy", "ROOT", 101, None),
            (
                "joint",
                "JOINT",
                888,
                json.dumps(
                    {
                        "owners": [{"cik": 888}, {"cik": "000101"}],
                        "transactions": [{"line": 1}],
                    }
                ),
            ),
            ("stake", "STAKE", None, '{"positions":[{"cik":201}]}'),
            ("substring", "NO", 1101, '{"owners":[{"cik":1101}]}'),
            ("price", "NO", None, '{"positions":[{"shares":101}]}'),
            ("truncated", "NO", None, '{"owners":[{"cik":999},'),
            ("invalid", "NO", None, "unavailable"),
        ],
    )
    db.execute(
        "INSERT INTO sec_filings (accession,ticker,actor_cik,updated_at) "
        "VALUES ('future','NO',101,'2026-05-01')"
    )


def _assert_candidates(db, *, small=False):
    _seed(db)
    ciks = ["101", "201"] if small else [str(i) for i in range(101, 202)]
    matches = cluster._candidate_accessions(db, ciks, "2026-02-01")
    assert sorted(matches) == ["joint", "legacy", "stake"]


@pytest.mark.parametrize("small", [True, False])
def test_sqlite_matches_joint_and_stake_reporters_in_one_pass(small):
    with closing(sqlite3.connect(":memory:")) as raw:
        calls = []
        raw.set_trace_callback(calls.append)
        _assert_candidates(DatabaseConnection(raw, "sqlite"), small=small)
        queries = [sql for sql in calls if "FROM sec_filings" in sql]
        assert len(queries) == 1
        assert " LIKE " not in queries[0]
        assert ("instr(" in queries[0]) is small


def test_postgres_binds_one_reporter_set():
    db = Mock(backend="postgres")
    db.execute.return_value = []
    ciks = [str(i) for i in range(1, 1001)]
    cluster._candidate_accessions(db, ciks, "2026-02-01")
    db.execute.assert_called_once()
    sql, params = db.execute.call_args.args
    translated = postgres_statement(sql)
    assert " LIKE " not in translated
    assert "regexp_matches(" in translated
    assert translated.count("%s") == len(params)
    assert json.loads(params[0]) == ciks


@pytest.mark.skipif(not os.getenv("TRADING_TEST_DATABASE_URL"), reason="needs PostgreSQL")
@pytest.mark.parametrize("small", [True, False])
def test_postgres_matches_joint_and_stake_reporters(small):
    import psycopg

    url = os.environ["TRADING_TEST_DATABASE_URL"]
    assert urlsplit(url).hostname in {"localhost", "127.0.0.1"}
    with psycopg.connect(url) as raw:
        _assert_candidates(DatabaseConnection(raw, "postgres"), small=small)


def test_filing_parsing_releases_checkout(monkeypatch):
    checked_out = False
    parsed = []
    original = cluster.filing_events

    @contextmanager
    def connection():
        nonlocal checked_out
        assert not checked_out
        checked_out = True
        try:
            yield db
        finally:
            checked_out = False

    def parse(row):
        assert not checked_out
        parsed.append(row["accession"])
        return original(row)

    monkeypatch.setattr(cluster, "connection", connection)
    monkeypatch.setattr(cluster, "filing_events", parse)
    monkeypatch.setattr(cluster, "_saved_prices", lambda *args, **kwargs: [])
    with closing(sqlite3.connect(":memory:")) as raw:
        db = DatabaseConnection(raw, "sqlite")
        _seed(db)
        db.execute(
            "INSERT INTO sec_filings (accession,ticker,actor_cik,evidence_json) "
            "VALUES ('bad','BROKEN',101,'invalid')"
        )
        result = cluster.cluster_worths(["ROOT"], at=datetime(2026, 2, 1, tzinfo=UTC))
    assert parsed[0] == "legacy"
    assert sorted(parsed[1:]) == ["bad", "joint"]
    assert {stock["ticker"] for stock in result["ROOT"]["stocks"]} == {"ROOT", "JOINT"}
