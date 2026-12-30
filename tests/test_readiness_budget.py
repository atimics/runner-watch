import json
from contextlib import contextmanager
from unittest.mock import MagicMock

from psycopg_pool import PoolTimeout

from runner_web import database, db, operations


def test_exhausted_pool_fails_readiness_before_proxy_timeout(monkeypatch, caplog):
    monkeypatch.setattr(db, "DATABASE_URL", "postgresql://localhost/unused")
    monkeypatch.setattr(db, "REQUIRE_DATABASE_TLS", False)
    pool = MagicMock()
    monkeypatch.setattr(database, "_pool", lambda _: pool)
    pool.connection.return_value.__enter__.side_effect = PoolTimeout("private details")

    response = operations.readiness_api()

    pool.connection.assert_called_once_with(timeout=1.0)
    assert response.status_code == 503
    assert json.loads(response.body) == {"status": "unavailable"}
    assert "readiness_failure error=PoolTimeout" in caplog.text
    assert "private details" not in caplog.text
    assert operations.liveness_api() == {"status": "ok"}


def test_readiness_statement_timeout_is_local_to_the_probe(monkeypatch):
    statements = []

    class Probe:
        backend = "postgres"

        def execute(self, sql):
            statements.append(sql)
            return self

        def fetchone(self):
            return (operations.MIGRATIONS[-1].version,)

    @contextmanager
    def checkout(*, pool_timeout):
        assert pool_timeout == 1.0
        yield Probe()

    monkeypatch.setattr(operations, "connection", checkout)
    assert operations.readiness_api().status_code == 200
    assert statements == [
        "SET LOCAL statement_timeout = '1s'",
        "SELECT MAX(version) FROM schema_migrations",
    ]
