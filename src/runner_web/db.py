from __future__ import annotations

import json
import os
import secrets
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from urllib.parse import parse_qs, parse_qsl, urlencode, urlparse, urlunparse

from runner_trading.schema import migrate as migrate_trading
from runner_watch.source_catalog import DEFAULT_SOURCE_POLICIES
from runner_web.ai_kol import (
    DEFAULT_FLASH_MODEL,
    FLASH,
    actor_snapshot,
    flash_version_snapshot,
    model_display_name,
)
from runner_web.database import (
    DatabaseConnection,
    close_database_pool,
    initialize_sqlite,
    open_database,
)
from runner_web.pseudonyms import (
    ADJECTIVES,
    ANIMALS,
    ensure_comment_avatar,
    ensure_scoped_alias,
    migrate_comment_aliases_to_glyphs,
)

DATABASE_PATH = Path(os.getenv("DATABASE_PATH", "data/runner-watch.db"))
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
REQUIRE_DATABASE_URL = os.getenv("REQUIRE_DATABASE_URL", "0") == "1"
REQUIRE_DATABASE_TLS = os.getenv("REQUIRE_DATABASE_TLS", "0") == "1"
ALLOW_NEWER_DATABASE_SCHEMA = os.getenv("ALLOW_NEWER_DATABASE_SCHEMA", "0") == "1"
MIGRATION_LOCK_ID = 7_348_195_620_341_977_301


def database_identity() -> str:

    if DATABASE_URL:
        digest = sha256(DATABASE_URL.encode()).hexdigest()[:12]
        return f"postgres:{digest}"
    return f"sqlite:{DATABASE_PATH}"


def database_tls_enabled(database_url: str) -> bool:
    if not database_url:
        return False
    values = parse_qs(urlparse(database_url).query).get("sslmode", [])
    return bool(values and values[-1].lower() in {"require", "verify-ca", "verify-full"})


def database_url_with_required_tls(database_url: str) -> str:

    if not database_url:
        raise RuntimeError("DATABASE_URL must require TLS in this deployment")
    if database_tls_enabled(database_url):
        return database_url

    parsed = urlparse(database_url)
    parameters = parse_qsl(parsed.query, keep_blank_values=True)
    if any(key.lower() == "sslmode" for key, _value in parameters):
        raise RuntimeError("DATABASE_URL must require TLS in this deployment")

    parameters.append(("sslmode", "require"))
    return urlunparse(parsed._replace(query=urlencode(parameters)))


def _columns(db: DatabaseConnection, table: str) -> set[str]:
    if db.backend == "postgres":
        rows = db.execute(
            """
            SELECT column_name
            FROM information_schema.columns
            WHERE table_schema=current_schema() AND table_name=?
            """,
            (table,),
        ).fetchall()
        return {str(row["column_name"]) for row in rows}
    return {str(row[1]) for row in db.execute(f"PRAGMA table_info({table})").fetchall()}


def _ensure_column(db: DatabaseConnection, table: str, definition: str) -> None:
    name = definition.split()[0]
    if name not in _columns(db, table):
        db.execute(f"ALTER TABLE {table} ADD COLUMN {definition}")


def _seed_source_registry(db: DatabaseConnection) -> None:
    timestamp = datetime.now(UTC).isoformat()
    db.executemany(
        """
        INSERT INTO source_registry(
            source,feed,title,owner,terms_url,credential_env,
            expected_cadence_seconds,stale_after_seconds,schedule,
            storage_policy,display_policy,attribution,review_status,enabled,
            created_at,updated_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(source,feed) DO UPDATE SET
            title=excluded.title,owner=excluded.owner,terms_url=excluded.terms_url,
            credential_env=excluded.credential_env,
            expected_cadence_seconds=excluded.expected_cadence_seconds,
            stale_after_seconds=excluded.stale_after_seconds,schedule=excluded.schedule,
            storage_policy=excluded.storage_policy,display_policy=excluded.display_policy,
            attribution=excluded.attribution,review_status=excluded.review_status,
            enabled=excluded.enabled,
            updated_at=excluded.updated_at
        """,
        [
            (
                policy.source,
                policy.feed,
                policy.title,
                policy.owner,
                policy.terms_url,
                policy.credential_env,
                policy.expected_cadence_seconds,
                policy.stale_after_seconds,
                policy.schedule,
                policy.storage_policy,
                policy.display_policy,
                policy.attribution,
                policy.review_status,
                int(policy.enabled),
                timestamp,
                timestamp,
            )
            for policy in DEFAULT_SOURCE_POLICIES
        ],
    )


@contextmanager
def connection(*, pool_timeout: float | None = None) -> Iterator[DatabaseConnection]:
    if REQUIRE_DATABASE_URL and not DATABASE_URL:
        raise RuntimeError("DATABASE_URL is required in this deployment")
    database_url = (
        database_url_with_required_tls(DATABASE_URL) if REQUIRE_DATABASE_TLS else DATABASE_URL
    )
    with open_database(database_url, DATABASE_PATH, pool_timeout=pool_timeout) as db:
        yield db


def _migration_001_baseline(db: DatabaseConnection) -> None:
    with db:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id TEXT PRIMARY KEY,
                username TEXT UNIQUE NOT NULL,
                display_name TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS passkeys (
                credential_id BLOB PRIMARY KEY,
                user_id TEXT NOT NULL REFERENCES users(id),
                public_key BLOB NOT NULL,
                sign_count INTEGER NOT NULL DEFAULT 0,
                device_type TEXT,
                backed_up INTEGER NOT NULL DEFAULT 0,
                transports TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL,
                last_used_at TEXT
            );
            CREATE TABLE IF NOT EXISTS auth_challenges (
                token TEXT PRIMARY KEY,
                user_id TEXT REFERENCES users(id),
                kind TEXT NOT NULL,
                challenge BLOB NOT NULL,
                expires_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sessions (
                token_hash TEXT PRIMARY KEY,
                user_id TEXT NOT NULL REFERENCES users(id),
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS scan_snapshots (
                id TEXT PRIMARY KEY,
                ticker TEXT NOT NULL,
                score REAL NOT NULL,
                stage TEXT NOT NULL,
                session TEXT NOT NULL,
                price REAL NOT NULL,
                change_pct REAL NOT NULL,
                momentum_5m_pct REAL NOT NULL,
                momentum_15m_pct REAL NOT NULL,
                relative_volume REAL,
                recent_relative_volume REAL,
                breakout_pct REAL NOT NULL,
                dollar_volume REAL NOT NULL,
                quote_time TEXT NOT NULL,
                signals_json TEXT NOT NULL,
                risks_json TEXT NOT NULL,
                captured_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS scan_snapshots_captured
                ON scan_snapshots(captured_at DESC);
            CREATE TABLE IF NOT EXISTS signals (
                id TEXT PRIMARY KEY,
                public_id TEXT UNIQUE NOT NULL,
                snapshot_id TEXT NOT NULL REFERENCES scan_snapshots(id),
                user_id TEXT NOT NULL REFERENCES users(id),
                thesis TEXT NOT NULL,
                horizon TEXT NOT NULL,
                invalidation TEXT NOT NULL,
                disclosure TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'public',
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS signals_created ON signals(created_at DESC);
            CREATE TABLE IF NOT EXISTS reports (
                id TEXT PRIMARY KEY,
                signal_id TEXT NOT NULL REFERENCES signals(id),
                user_id TEXT NOT NULL REFERENCES users(id),
                reason TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(signal_id, user_id)
            );
            CREATE TABLE IF NOT EXISTS watches (
                user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                ticker TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY(user_id, ticker)
            );
            CREATE INDEX IF NOT EXISTS watches_ticker ON watches(ticker);
            CREATE TABLE IF NOT EXISTS activity_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                profile_id TEXT NOT NULL,
                ticker TEXT NOT NULL,
                event_type TEXT NOT NULL,
                weight REAL NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS activity_events_profile_time
                ON activity_events(profile_id,created_at DESC);
            CREATE INDEX IF NOT EXISTS activity_events_ticker_time
                ON activity_events(ticker,created_at DESC);
            CREATE TABLE IF NOT EXISTS ticker_hearts (
                profile_id TEXT NOT NULL,
                ticker TEXT NOT NULL,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY(profile_id,ticker)
            );
            CREATE INDEX IF NOT EXISTS ticker_hearts_rank
                ON ticker_hearts(active,ticker,updated_at DESC);
            CREATE TABLE IF NOT EXISTS radar_seen (
                profile_id TEXT NOT NULL,
                ticker TEXT NOT NULL,
                last_seen_at TEXT NOT NULL,
                PRIMARY KEY(profile_id,ticker)
            );
            CREATE TABLE IF NOT EXISTS alpha_reports (
                id TEXT PRIMARY KEY,
                ticker TEXT NOT NULL,
                evidence_key TEXT NOT NULL,
                status TEXT NOT NULL,
                model TEXT,
                headline TEXT,
                summary TEXT,
                catalysts_json TEXT NOT NULL DEFAULT '[]',
                risks_json TEXT NOT NULL DEFAULT '[]',
                watch_json TEXT NOT NULL DEFAULT '[]',
                sources_json TEXT NOT NULL DEFAULT '[]',
                error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(ticker,evidence_key)
            );
            CREATE INDEX IF NOT EXISTS alpha_reports_ticker_time
                ON alpha_reports(ticker,created_at DESC);
            CREATE TABLE IF NOT EXISTS research_commissions (
                id TEXT PRIMARY KEY,
                public_id TEXT UNIQUE NOT NULL,
                user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                ticker TEXT NOT NULL,
                evidence_key TEXT NOT NULL,
                status TEXT NOT NULL,
                requested_model TEXT NOT NULL,
                model TEXT,
                headline TEXT,
                summary TEXT,
                catalysts_json TEXT NOT NULL DEFAULT '[]',
                risks_json TEXT NOT NULL DEFAULT '[]',
                watch_json TEXT NOT NULL DEFAULT '[]',
                sources_json TEXT NOT NULL DEFAULT '[]',
                usage_json TEXT NOT NULL DEFAULT '{}',
                error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                completed_at TEXT
            );
            CREATE INDEX IF NOT EXISTS research_commissions_created
                ON research_commissions(created_at DESC);
            CREATE INDEX IF NOT EXISTS research_commissions_ticker
                ON research_commissions(ticker,completed_at DESC);
            CREATE UNIQUE INDEX IF NOT EXISTS research_commissions_running
                ON research_commissions(user_id,ticker) WHERE status='running';
            CREATE TABLE IF NOT EXISTS sec_companies (
                cik INTEGER NOT NULL,
                ticker TEXT NOT NULL,
                name TEXT NOT NULL,
                exchange TEXT NOT NULL,
                refreshed_at TEXT NOT NULL,
                PRIMARY KEY(cik, ticker)
            );
            CREATE INDEX IF NOT EXISTS sec_companies_ticker ON sec_companies(ticker);
            CREATE TABLE IF NOT EXISTS sec_filings (
                accession TEXT PRIMARY KEY,
                cik INTEGER NOT NULL,
                ticker TEXT NOT NULL,
                company TEXT NOT NULL,
                form TEXT NOT NULL,
                kind TEXT NOT NULL,
                sentiment TEXT NOT NULL,
                score REAL NOT NULL,
                title TEXT NOT NULL,
                filed_at TEXT NOT NULL,
                filing_url TEXT NOT NULL,
                actor TEXT,
                actor_title TEXT,
                transaction_codes TEXT NOT NULL DEFAULT '',
                transaction_shares REAL,
                transaction_price REAL,
                transaction_value REAL,
                price REAL,
                change_pct REAL,
                relative_volume REAL,
                market_score REAL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS sec_filings_filed ON sec_filings(filed_at DESC);
            CREATE INDEX IF NOT EXISTS sec_filings_score ON sec_filings(score DESC);
            CREATE INDEX IF NOT EXISTS sec_filings_ticker ON sec_filings(ticker, filed_at DESC);
            CREATE TABLE IF NOT EXISTS sec_outcomes (
                accession TEXT PRIMARY KEY REFERENCES sec_filings(accession) ON DELETE CASCADE,
                base_price REAL NOT NULL,
                base_at TEXT NOT NULL,
                price_1h REAL,
                return_1h_pct REAL,
                observed_1h_at TEXT,
                price_1d REAL,
                return_1d_pct REAL,
                observed_1d_at TEXT,
                price_5d REAL,
                return_5d_pct REAL,
                observed_5d_at TEXT,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS sec_outcomes_base_at ON sec_outcomes(base_at DESC);
            CREATE TABLE IF NOT EXISTS worker_state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS ingestion_runs (
                id TEXT PRIMARY KEY,
                source TEXT NOT NULL,
                feed TEXT NOT NULL,
                locator TEXT NOT NULL,
                status TEXT NOT NULL,
                requested_count INTEGER NOT NULL DEFAULT 0,
                received_count INTEGER NOT NULL DEFAULT 0,
                content_hash TEXT,
                content_type TEXT,
                metadata_json TEXT NOT NULL DEFAULT '{}',
                error TEXT,
                started_at TEXT NOT NULL,
                finished_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS ingestion_runs_source_time
                ON ingestion_runs(source,feed,finished_at DESC);
            CREATE INDEX IF NOT EXISTS ingestion_runs_status_time
                ON ingestion_runs(status,finished_at DESC);
            CREATE TABLE IF NOT EXISTS ingestion_items (
                run_id TEXT NOT NULL REFERENCES ingestion_runs(id) ON DELETE CASCADE,
                item_key TEXT NOT NULL,
                status TEXT NOT NULL,
                payload_json TEXT NOT NULL DEFAULT '{}',
                error TEXT,
                PRIMARY KEY(run_id,item_key)
            );
            CREATE INDEX IF NOT EXISTS ingestion_items_key
                ON ingestion_items(item_key,run_id);
            CREATE TABLE IF NOT EXISTS source_item_state (
                source TEXT NOT NULL,
                feed TEXT NOT NULL,
                item_key TEXT NOT NULL,
                status TEXT NOT NULL,
                payload_json TEXT NOT NULL DEFAULT '{}',
                error TEXT,
                parser_version TEXT,
                attempt_count INTEGER NOT NULL DEFAULT 1,
                first_seen_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL,
                processed_at TEXT,
                PRIMARY KEY(source,feed,item_key)
            );
            CREATE INDEX IF NOT EXISTS source_item_state_status
                ON source_item_state(source,feed,status,last_seen_at DESC);
            CREATE TABLE IF NOT EXISTS source_registry (
                source TEXT NOT NULL,
                feed TEXT NOT NULL,
                title TEXT NOT NULL,
                owner TEXT NOT NULL,
                terms_url TEXT,
                credential_env TEXT,
                expected_cadence_seconds INTEGER,
                stale_after_seconds INTEGER,
                schedule TEXT NOT NULL DEFAULT 'event',
                storage_policy TEXT NOT NULL,
                display_policy TEXT NOT NULL,
                attribution TEXT,
                review_status TEXT NOT NULL DEFAULT 'review_required',
                enabled INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY(source,feed)
            );
            CREATE TABLE IF NOT EXISTS security_quotes (
                source TEXT NOT NULL,
                feed TEXT NOT NULL,
                ticker TEXT NOT NULL,
                observed_at TEXT NOT NULL,
                bid REAL,
                ask REAL,
                bid_size REAL,
                ask_size REAL,
                last_trade REAL,
                exchange TEXT,
                conditions_json TEXT NOT NULL DEFAULT '[]',
                payload_json TEXT NOT NULL DEFAULT '{}',
                first_run_id TEXT NOT NULL REFERENCES ingestion_runs(id),
                last_run_id TEXT NOT NULL REFERENCES ingestion_runs(id),
                first_collected_at TEXT NOT NULL,
                last_collected_at TEXT NOT NULL,
                PRIMARY KEY(source,feed,ticker,observed_at)
            );
            CREATE INDEX IF NOT EXISTS security_quotes_ticker_time
                ON security_quotes(ticker,observed_at DESC);
            CREATE TABLE IF NOT EXISTS market_events (
                source TEXT NOT NULL,
                feed TEXT NOT NULL,
                event_id TEXT NOT NULL,
                version TEXT NOT NULL,
                ticker TEXT NOT NULL,
                event_type TEXT NOT NULL,
                event_at TEXT NOT NULL,
                published_at TEXT,
                effective_at TEXT,
                status TEXT NOT NULL,
                source_url TEXT NOT NULL,
                payload_json TEXT NOT NULL DEFAULT '{}',
                first_run_id TEXT NOT NULL REFERENCES ingestion_runs(id),
                last_run_id TEXT NOT NULL REFERENCES ingestion_runs(id),
                first_collected_at TEXT NOT NULL,
                last_collected_at TEXT NOT NULL,
                PRIMARY KEY(source,feed,event_id,version)
            );
            CREATE INDEX IF NOT EXISTS market_events_ticker_time
                ON market_events(ticker,event_at DESC);
            CREATE INDEX IF NOT EXISTS market_events_type_time
                ON market_events(event_type,event_at DESC);
            CREATE TABLE IF NOT EXISTS issuer_facts (
                id TEXT PRIMARY KEY,
                source TEXT NOT NULL,
                feed TEXT NOT NULL,
                cik INTEGER NOT NULL,
                concept TEXT NOT NULL,
                value REAL NOT NULL,
                unit TEXT NOT NULL,
                period_start TEXT,
                period_end TEXT NOT NULL,
                filed_at TEXT NOT NULL,
                accession TEXT NOT NULL,
                form TEXT,
                source_tag TEXT,
                payload_json TEXT NOT NULL DEFAULT '{}',
                first_run_id TEXT NOT NULL REFERENCES ingestion_runs(id),
                last_run_id TEXT NOT NULL REFERENCES ingestion_runs(id),
                first_collected_at TEXT NOT NULL,
                last_collected_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS issuer_facts_cik_concept_filed
                ON issuer_facts(cik,concept,filed_at DESC);
            CREATE TABLE IF NOT EXISTS entity_links (
                id TEXT PRIMARY KEY,
                source TEXT NOT NULL,
                feed TEXT NOT NULL,
                external_id TEXT NOT NULL,
                cik INTEGER,
                ticker TEXT NOT NULL,
                confidence REAL NOT NULL,
                method TEXT NOT NULL,
                valid_from TEXT,
                valid_to TEXT,
                payload_json TEXT NOT NULL DEFAULT '{}',
                first_run_id TEXT NOT NULL REFERENCES ingestion_runs(id),
                last_run_id TEXT NOT NULL REFERENCES ingestion_runs(id),
                first_collected_at TEXT NOT NULL,
                last_collected_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS entity_links_ticker
                ON entity_links(ticker,confidence DESC);
            CREATE INDEX IF NOT EXISTS entity_links_external
                ON entity_links(source,external_id);
            CREATE TABLE IF NOT EXISTS macro_observations (
                source TEXT NOT NULL,
                feed TEXT NOT NULL,
                series_id TEXT NOT NULL,
                observation_date TEXT NOT NULL,
                vintage_date TEXT NOT NULL,
                value REAL NOT NULL,
                payload_json TEXT NOT NULL DEFAULT '{}',
                first_run_id TEXT NOT NULL REFERENCES ingestion_runs(id),
                last_run_id TEXT NOT NULL REFERENCES ingestion_runs(id),
                first_collected_at TEXT NOT NULL,
                last_collected_at TEXT NOT NULL,
                PRIMARY KEY(source,series_id,observation_date,vintage_date)
            );
            CREATE INDEX IF NOT EXISTS macro_observations_series_date
                ON macro_observations(series_id,observation_date DESC,vintage_date DESC);
            CREATE TABLE IF NOT EXISTS scan_runs (
                id TEXT PRIMARY KEY,
                mode TEXT NOT NULL,
                label TEXT NOT NULL,
                feature_schema_version TEXT NOT NULL,
                requested_symbols INTEGER NOT NULL,
                liquid_symbols INTEGER NOT NULL,
                scanned_symbols INTEGER NOT NULL,
                candidate_rows INTEGER NOT NULL,
                failed_symbols_json TEXT NOT NULL,
                warnings_json TEXT NOT NULL,
                started_at TEXT NOT NULL,
                finished_at TEXT NOT NULL,
                captured_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS scan_runs_captured
                ON scan_runs(captured_at DESC);
            CREATE TABLE IF NOT EXISTS scan_outcomes (
                snapshot_id TEXT PRIMARY KEY REFERENCES scan_snapshots(id) ON DELETE CASCADE,
                ticker TEXT NOT NULL,
                base_price REAL NOT NULL,
                base_at TEXT NOT NULL,
                price_1h REAL,
                return_1h_pct REAL,
                observed_1h_at TEXT,
                price_1d REAL,
                return_1d_pct REAL,
                observed_1d_at TEXT,
                price_5d REAL,
                return_5d_pct REAL,
                observed_5d_at TEXT,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS scan_outcomes_base_at
                ON scan_outcomes(base_at DESC);
            CREATE TABLE IF NOT EXISTS market_bars (
                source TEXT NOT NULL,
                ticker TEXT NOT NULL,
                interval TEXT NOT NULL,
                bar_time TEXT NOT NULL,
                open REAL,
                high REAL,
                low REAL,
                close REAL,
                volume REAL,
                first_collected_at TEXT NOT NULL,
                last_collected_at TEXT NOT NULL,
                PRIMARY KEY(source,ticker,interval,bar_time)
            );
            CREATE INDEX IF NOT EXISTS market_bars_ticker_time
                ON market_bars(ticker,interval,bar_time DESC);
            CREATE TABLE IF NOT EXISTS source_documents (
                source TEXT NOT NULL,
                source_url TEXT NOT NULL,
                content_hash TEXT NOT NULL,
                content_type TEXT,
                content_encoding TEXT NOT NULL DEFAULT 'identity',
                content BLOB NOT NULL,
                first_collected_at TEXT NOT NULL,
                last_collected_at TEXT NOT NULL,
                PRIMARY KEY(source_url,content_hash)
            );
            CREATE INDEX IF NOT EXISTS source_documents_fetched
                ON source_documents(last_collected_at DESC);
            CREATE TABLE IF NOT EXISTS ranker_models (
                id TEXT PRIMARY KEY,
                feature_schema_version TEXT NOT NULL,
                horizon TEXT NOT NULL,
                model_kind TEXT NOT NULL,
                weights_json TEXT NOT NULL,
                metrics_json TEXT NOT NULL,
                training_start TEXT NOT NULL,
                training_end TEXT NOT NULL,
                training_groups INTEGER NOT NULL,
                training_rows INTEGER NOT NULL,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS ranker_models_created
                ON ranker_models(created_at DESC);
            CREATE TABLE IF NOT EXISTS ranker_predictions (
                snapshot_id TEXT NOT NULL REFERENCES scan_snapshots(id) ON DELETE CASCADE,
                model_id TEXT NOT NULL REFERENCES ranker_models(id),
                score REAL NOT NULL,
                rank INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY(snapshot_id,model_id)
            );
            CREATE INDEX IF NOT EXISTS ranker_predictions_model_rank
                ON ranker_predictions(model_id,rank);
            """
        )

        for definition in (
            "scan_run_id TEXT REFERENCES scan_runs(id)",
            "baseline_rank INTEGER",
            "range_position REAL",
            "stale_minutes REAL",
            "session_volume INTEGER",
            "average_volume INTEGER",
            "average_dollar_volume REAL",
            "catalyst_kind TEXT",
            "catalyst_form TEXT",
            "catalyst_sentiment TEXT",
            "catalyst_score REAL",
            "catalyst_filed_at TEXT",
            "momentum_previous_5m_pct REAL",
            "momentum_acceleration_pct REAL",
            "intraday_volatility_pct REAL",
            "vwap_position_pct REAL",
            "pullback_from_high_pct REAL",
            "close_location REAL",
            "recent_dollar_volume REAL",
            "scoring_version TEXT",
        ):
            _ensure_column(db, "scan_snapshots", definition)
        for definition in (
            "barrier_label TEXT",
            "barrier_hit_at TEXT",
            "barrier_ambiguous INTEGER",
            "upper_barrier_pct REAL",
            "lower_barrier_pct REAL",
            "horizon_minutes INTEGER",
            "max_favorable_pct REAL",
            "max_adverse_pct REAL",
            "price_60m REAL",
            "return_60m_pct REAL",
            "observed_60m_at TEXT",
        ):
            _ensure_column(db, "scan_outcomes", definition)
        for definition in (
            "probability_up REAL",
            "probability_down REAL",
            "probability_timeout REAL",
            "expected_return_pct REAL",
        ):
            _ensure_column(db, "ranker_predictions", definition)
        _ensure_column(db, "sec_filings", "parser_version TEXT NOT NULL DEFAULT 'legacy'")
        _ensure_column(db, "watches", "last_seen_at TEXT")
        _ensure_column(db, "users", "plan TEXT NOT NULL DEFAULT 'free'")
        _ensure_column(
            db,
            "source_documents",
            "content_encoding TEXT NOT NULL DEFAULT 'identity'",
        )
        db.execute(
            "CREATE INDEX IF NOT EXISTS scan_snapshots_run_rank "
            "ON scan_snapshots(scan_run_id,baseline_rank)"
        )


def _migration_002_topic_snapshots(db: DatabaseConnection) -> None:
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS topic_snapshots (
            topic TEXT PRIMARY KEY,
            source TEXT NOT NULL,
            as_of TEXT NOT NULL,
            collected_at TEXT NOT NULL,
            delayed INTEGER,
            payload_json TEXT NOT NULL,
            warnings_json TEXT NOT NULL DEFAULT '[]',
            error TEXT,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS topic_snapshots_collected
            ON topic_snapshots(collected_at DESC);
        """
    )


def _migration_003_ai_kol(db: DatabaseConnection) -> None:

    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS kol_predictors (
            id TEXT PRIMARY KEY,
            slug TEXT UNIQUE NOT NULL,
            display_name TEXT NOT NULL,
            emoji TEXT NOT NULL,
            description TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'shadow',
            visible INTEGER NOT NULL DEFAULT 0,
            contract_version TEXT NOT NULL,
            upper_barrier_pct REAL NOT NULL,
            lower_barrier_pct REAL NOT NULL,
            horizon_minutes INTEGER NOT NULL,
            min_probability_up REAL NOT NULL,
            min_expected_return_pct REAL NOT NULL,
            abandon_probability_up REAL NOT NULL,
            abandon_expected_return_pct REAL NOT NULL,
            max_calls_per_scan INTEGER NOT NULL,
            max_active_calls INTEGER NOT NULL,
            paper_notional REAL NOT NULL,
            round_trip_cost_bps REAL NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS kol_calls (
            id TEXT PRIMARY KEY,
            predictor_id TEXT NOT NULL REFERENCES kol_predictors(id),
            model_id TEXT NOT NULL REFERENCES ranker_models(id),
            snapshot_id TEXT NOT NULL REFERENCES scan_snapshots(id) ON DELETE CASCADE,
            scan_run_id TEXT NOT NULL REFERENCES scan_runs(id) ON DELETE CASCADE,
            ticker TEXT NOT NULL,
            contract_version TEXT NOT NULL,
            upper_barrier_pct REAL NOT NULL,
            lower_barrier_pct REAL NOT NULL,
            horizon_minutes INTEGER NOT NULL,
            status TEXT NOT NULL,
            confidence REAL NOT NULL,
            expected_return_pct REAL NOT NULL,
            entry_price REAL NOT NULL,
            entry_at TEXT NOT NULL,
            last_price REAL NOT NULL,
            last_mark_at TEXT NOT NULL,
            unrealized_return_pct REAL NOT NULL DEFAULT 0,
            exit_price REAL,
            exit_at TEXT,
            realized_return_pct REAL,
            net_return_pct REAL,
            paper_notional REAL NOT NULL,
            round_trip_cost_bps REAL NOT NULL,
            paper_pnl REAL,
            close_reason TEXT,
            benchmark_label TEXT,
            benchmark_return_60m_pct REAL,
            benchmark_at TEXT,
            max_favorable_pct REAL NOT NULL DEFAULT 0,
            max_adverse_pct REAL NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(predictor_id,snapshot_id)
        );
        CREATE UNIQUE INDEX IF NOT EXISTS kol_calls_one_active_ticker
            ON kol_calls(predictor_id,ticker) WHERE status='active';
        CREATE INDEX IF NOT EXISTS kol_calls_ticker_time
            ON kol_calls(ticker,created_at DESC);
        CREATE INDEX IF NOT EXISTS kol_calls_predictor_time
            ON kol_calls(predictor_id,created_at DESC);
        CREATE INDEX IF NOT EXISTS kol_calls_status_time
            ON kol_calls(status,updated_at DESC);
        CREATE TABLE IF NOT EXISTS kol_call_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            call_id TEXT NOT NULL REFERENCES kol_calls(id) ON DELETE CASCADE,
            event_type TEXT NOT NULL,
            event_at TEXT NOT NULL,
            price REAL,
            return_pct REAL,
            payload_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE INDEX IF NOT EXISTS kol_call_events_call_time
            ON kol_call_events(call_id,event_at);
        """
    )


def _migration_004_rug_risk(db: DatabaseConnection) -> None:

    timestamp = datetime.now(UTC).isoformat()
    for definition in (
        "setup_score REAL",
        "rug_score REAL",
        "rug_level TEXT",
        "trade_state TEXT",
        "state_reason TEXT",
        "hard_veto INTEGER NOT NULL DEFAULT 0",
        "crash_candidate INTEGER NOT NULL DEFAULT 0",
        "drawdown_20d_pct REAL",
        "drawdown_90d_pct REAL",
        "drawdown_52w_pct REAL",
        "rebound_from_20d_low_pct REAL",
        "risk_factors_json TEXT NOT NULL DEFAULT '[]'",
        "issuer_risk_json TEXT NOT NULL DEFAULT '{}'",
    ):
        _ensure_column(db, "scan_snapshots", definition)
    for definition in (
        "post_transaction_shares REAL",
        "stake_change_pct REAL",
        "is_10b5_1 INTEGER NOT NULL DEFAULT 0",
        "direct_ownership INTEGER",
        "footnotes TEXT NOT NULL DEFAULT ''",
        "beneficial_ownership_pct REAL",
        "beneficial_shares REAL",
        "reporting_person_types TEXT NOT NULL DEFAULT ''",
    ):
        _ensure_column(db, "sec_filings", definition)
    db.execute(
        "CREATE INDEX IF NOT EXISTS scan_snapshots_trade_state "
        "ON scan_snapshots(trade_state,rug_score,captured_at DESC)"
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS scan_snapshots_crash "
        "ON scan_snapshots(crash_candidate,drawdown_52w_pct,captured_at DESC)"
    )
    db.execute(
        """
        INSERT OR IGNORE INTO kol_predictors(
            id,slug,display_name,emoji,description,status,visible,contract_version,
            upper_barrier_pct,lower_barrier_pct,horizon_minutes,min_probability_up,
            min_expected_return_pct,abandon_probability_up,
            abandon_expected_return_pct,max_calls_per_scan,max_active_calls,
            paper_notional,round_trip_cost_bps,created_at,updated_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            "kol-flash",
            "flash",
            "Flash",
            "⚡",
            "The public runner champion backed by the latest calibrated ranker.",
            "champion",
            1,
            "runner-8-4-60-v1",
            8.0,
            4.0,
            60,
            0.55,
            0.0,
            0.25,
            -1.0,
            1,
            3,
            1000.0,
            50.0,
            timestamp,
            timestamp,
        ),
    )


def _migration_005_performance_indexes(db: DatabaseConnection) -> None:

    db.execute(
        "CREATE INDEX IF NOT EXISTS scan_snapshots_ticker_state_captured "
        "ON scan_snapshots(ticker,captured_at DESC,trade_state) "
        "WHERE trade_state IS NOT NULL"
    )
    db.execute(
        """
        CREATE INDEX IF NOT EXISTS market_events_risk_ticker_time
        ON market_events(ticker,event_at DESC)
        WHERE event_type IN (
            'trading_halt','reverse_split','corporate_action','security_action'
        )
        """
    )


def _migration_006_identity_research(db: DatabaseConnection) -> None:

    _ensure_column(
        db,
        "sec_filings",
        "beneficial_owner_names TEXT NOT NULL DEFAULT ''",
    )
    for definition in (
        "thesis TEXT",
        "company_profile_json TEXT NOT NULL DEFAULT '{}'",
        "people_json TEXT NOT NULL DEFAULT '[]'",
        "filing_context_json TEXT NOT NULL DEFAULT '[]'",
        "unknowns_json TEXT NOT NULL DEFAULT '[]'",
        "research_mode TEXT NOT NULL DEFAULT 'evidence_only'",
    ):
        _ensure_column(db, "research_commissions", definition)


def _migration_007_pulse_attention(db: DatabaseConnection) -> None:

    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS pulse_profile_state (
            profile_id TEXT NOT NULL,
            ticker TEXT NOT NULL,
            entered_at TEXT NOT NULL,
            first_seen_at TEXT,
            last_seen_at TEXT,
            inspected_at TEXT,
            notified_at TEXT,
            PRIMARY KEY(profile_id,ticker,entered_at)
        );
        CREATE INDEX IF NOT EXISTS pulse_profile_state_profile_entry
            ON pulse_profile_state(profile_id,entered_at DESC);
        CREATE INDEX IF NOT EXISTS pulse_profile_state_ticker_entry
            ON pulse_profile_state(ticker,entered_at DESC);
        """
    )


def _sync_flash_actor(db: DatabaseConnection) -> None:

    row = db.execute("SELECT * FROM kol_predictors WHERE id=?", (FLASH.id,)).fetchone()
    if not row:
        raise RuntimeError("The Flash KOL seed is missing")
    current = dict(row)
    expected = {
        "slot": FLASH.slot,
        "ladder_position": FLASH.ladder_position,
        "inference_provider": FLASH.provider,
        "inference_model": FLASH.model,
        "display_name": FLASH.display_name,
        "emoji": FLASH.emoji,
        "description": FLASH.description,
    }
    if all(current.get(key) == value for key, value in expected.items()):
        return
    timestamp = datetime.now(UTC).isoformat()
    assigned_at = (
        current.get("model_assigned_at")
        if current.get("inference_model") == FLASH.model
        else timestamp
    ) or timestamp
    db.execute(
        """
        UPDATE kol_predictors SET
            slot=?,ladder_position=?,inference_provider=?,inference_model=?,
            model_assigned_at=?,display_name=?,emoji=?,description=?,updated_at=?
        WHERE id=?
        """,
        (
            FLASH.slot,
            FLASH.ladder_position,
            FLASH.provider,
            FLASH.model,
            assigned_at,
            FLASH.display_name,
            FLASH.emoji,
            FLASH.description,
            timestamp,
            FLASH.id,
        ),
    )


def _migration_008_flash_actor(db: DatabaseConnection) -> None:

    for definition in (
        "slot TEXT",
        "ladder_position INTEGER",
        "inference_provider TEXT",
        "inference_model TEXT",
        "model_assigned_at TEXT",
    ):
        _ensure_column(db, "kol_predictors", definition)
    _sync_flash_actor(db)
    for definition in (
        "actor_id TEXT",
        "actor_snapshot_json TEXT NOT NULL DEFAULT '{}'",
    ):
        _ensure_column(db, "research_commissions", definition)
    known_flash_models = {DEFAULT_FLASH_MODEL, FLASH.model, "z-ai/glm-5.3"}
    historical = db.execute(
        """
        SELECT id,requested_model,model FROM research_commissions
        WHERE actor_id IS NULL
        """
    ).fetchall()
    for row in historical:
        requested_model = str(row["requested_model"])
        returned_model = str(row["model"] or "")
        if requested_model not in known_flash_models and returned_model not in known_flash_models:
            continue
        snapshot = actor_snapshot(FLASH)
        snapshot["model"] = requested_model
        snapshot["model_label"] = model_display_name(requested_model)
        db.execute(
            """
            UPDATE research_commissions SET actor_id=?,actor_snapshot_json=? WHERE id=?
            """,
            (
                FLASH.id,
                json.dumps(snapshot, separators=(",", ":")),
                row["id"],
            ),
        )
    _ensure_column(
        db,
        "kol_calls",
        "actor_snapshot_json TEXT NOT NULL DEFAULT '{}'",
    )
    legacy_call_snapshot = actor_snapshot(FLASH)
    legacy_call_snapshot["attribution"] = "backfilled_at_flash_slot_launch"
    legacy_call_snapshot["authorship"] = "deterministic_signal_policy"
    db.execute(
        """
        UPDATE kol_calls SET actor_snapshot_json=?
        WHERE predictor_id=? AND actor_snapshot_json='{}'
        """,
        (
            json.dumps(legacy_call_snapshot, separators=(",", ":")),
            FLASH.id,
        ),
    )
    db.execute("DROP INDEX IF EXISTS research_commissions_running")
    db.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS research_commissions_running_actor
        ON research_commissions(user_id,ticker,actor_id) WHERE status='running'
        """
    )


def _migration_009_request_path_indexes(db: DatabaseConnection) -> None:

    db.executescript(
        """
        CREATE INDEX IF NOT EXISTS market_events_event_time
            ON market_events(event_at DESC,last_collected_at DESC);
        CREATE INDEX IF NOT EXISTS sec_filings_created
            ON sec_filings(created_at DESC);
        CREATE INDEX IF NOT EXISTS scan_runs_candidate_captured
            ON scan_runs(captured_at DESC) WHERE candidate_rows>0;
        """
    )


def _migration_010_radar_indexes(db: DatabaseConnection) -> None:

    db.executescript(
        """
        CREATE INDEX IF NOT EXISTS scan_snapshots_ticker_captured
            ON scan_snapshots(ticker,captured_at DESC);
        CREATE INDEX IF NOT EXISTS market_events_ticker_event_time
            ON market_events(ticker,event_at DESC,last_collected_at DESC);
        CREATE INDEX IF NOT EXISTS sec_filings_ticker_filed_score
            ON sec_filings(ticker,filed_at DESC,score DESC);
        """
    )


def _migration_011_ticker_feedback(db: DatabaseConnection) -> None:

    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS ticker_reactions (
            profile_id TEXT NOT NULL,
            ticker TEXT NOT NULL,
            reaction TEXT NOT NULL CHECK(reaction IN ('bull','bear')),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY(profile_id,ticker)
        );
        CREATE INDEX IF NOT EXISTS ticker_reactions_ticker_reaction
            ON ticker_reactions(ticker,reaction,updated_at DESC);
        CREATE TABLE IF NOT EXISTS comment_pseudonyms (
            user_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            pseudonym TEXT UNIQUE NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS ticker_comments (
            id TEXT PRIMARY KEY,
            ticker TEXT NOT NULL,
            user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            body TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'public' CHECK(status IN ('public','hidden')),
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS ticker_comments_ticker_time
            ON ticker_comments(ticker,status,created_at DESC);
        """
    )


def _migration_012_chart_structure(db: DatabaseConnection) -> None:

    for definition in (
        "opening_range_position REAL",
        "opening_range_breakout_pct REAL",
        "support_distance_pct REAL",
        "support_strength REAL",
        "resistance_distance_pct REAL",
        "resistance_strength REAL",
        "fib_retracement_pct REAL",
        "fib_level_distance_pct REAL",
        "structure_available INTEGER NOT NULL DEFAULT 0",
        "fibonacci_available INTEGER NOT NULL DEFAULT 0",
    ):
        _ensure_column(db, "scan_snapshots", definition)


def _migration_013_comment_pseudonyms(db: DatabaseConnection) -> None:

    db.execute(
        """
        CREATE TABLE IF NOT EXISTS comment_pseudonyms (
            user_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            pseudonym TEXT UNIQUE NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )


def _migration_014_thesis_cases(db: DatabaseConnection) -> None:

    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS thesis_cases (
            id TEXT PRIMARY KEY,
            public_id TEXT UNIQUE NOT NULL,
            user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            ticker TEXT NOT NULL,
            source_kind TEXT NOT NULL DEFAULT 'short_note'
                CHECK(source_kind IN ('short_note','community_comment')),
            source_comment_id TEXT REFERENCES ticker_comments(id) ON DELETE SET NULL,
            thesis TEXT NOT NULL,
            horizon_minutes INTEGER NOT NULL,
            reference_price REAL,
            reference_at TEXT NOT NULL,
            invalidation TEXT NOT NULL,
            risks_json TEXT NOT NULL DEFAULT '[]',
            questions_json TEXT NOT NULL DEFAULT '[]',
            confidence REAL,
            status TEXT NOT NULL DEFAULT 'active'
                CHECK(status IN ('active','closed','archived')),
            final_outcome TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            closed_at TEXT
        );
        CREATE INDEX IF NOT EXISTS thesis_cases_user_status_time
            ON thesis_cases(user_id,status,updated_at DESC);
        CREATE INDEX IF NOT EXISTS thesis_cases_ticker_status_time
            ON thesis_cases(ticker,status,updated_at DESC);
        CREATE UNIQUE INDEX IF NOT EXISTS thesis_cases_active_source_comment
            ON thesis_cases(user_id,source_comment_id)
            WHERE source_comment_id IS NOT NULL AND status='active';
        CREATE TABLE IF NOT EXISTS thesis_case_revisions (
            id TEXT PRIMARY KEY,
            case_id TEXT NOT NULL REFERENCES thesis_cases(id) ON DELETE CASCADE,
            revision_no INTEGER NOT NULL,
            source_comment_id TEXT REFERENCES ticker_comments(id) ON DELETE SET NULL,
            thesis TEXT NOT NULL,
            horizon_minutes INTEGER NOT NULL,
            reference_price REAL,
            reference_at TEXT NOT NULL,
            invalidation TEXT NOT NULL,
            risks_json TEXT NOT NULL,
            questions_json TEXT NOT NULL,
            confidence REAL,
            status TEXT NOT NULL,
            final_outcome TEXT,
            change_note TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE(case_id,revision_no)
        );
        CREATE INDEX IF NOT EXISTS thesis_case_revisions_case_time
            ON thesis_case_revisions(case_id,created_at DESC);
        CREATE TABLE IF NOT EXISTS thesis_case_updates (
            id TEXT PRIMARY KEY,
            case_id TEXT NOT NULL REFERENCES thesis_cases(id) ON DELETE CASCADE,
            kind TEXT NOT NULL,
            direction TEXT NOT NULL
                CHECK(direction IN ('strengthened','weakened','unchanged','unknown')),
            summary TEXT NOT NULL,
            recommended_action TEXT NOT NULL,
            confidence_before REAL,
            confidence_after REAL,
            citations_json TEXT NOT NULL DEFAULT '[]',
            evidence_fingerprint TEXT NOT NULL,
            deterministic_veto_json TEXT NOT NULL DEFAULT '{}',
            model_provider TEXT,
            model_name TEXT,
            model_version TEXT,
            created_at TEXT NOT NULL,
            UNIQUE(case_id,evidence_fingerprint)
        );
        CREATE INDEX IF NOT EXISTS thesis_case_updates_case_time
            ON thesis_case_updates(case_id,created_at DESC);
        CREATE TABLE IF NOT EXISTS thesis_case_seen (
            user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            case_id TEXT NOT NULL REFERENCES thesis_cases(id) ON DELETE CASCADE,
            last_seen_at TEXT NOT NULL,
            PRIMARY KEY(user_id,case_id)
        );
        """
    )


def _migration_015_evidence_claims(db: DatabaseConnection) -> None:

    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS evidence_claims (
            id TEXT PRIMARY KEY,
            ticker TEXT NOT NULL,
            claim_key TEXT NOT NULL,
            claim_type TEXT NOT NULL,
            summary TEXT NOT NULL,
            direction TEXT NOT NULL
                CHECK(direction IN ('supports','risks','neutral')),
            primary_source_type TEXT NOT NULL,
            primary_source_url TEXT,
            occurred_at TEXT NOT NULL,
            first_collected_at TEXT NOT NULL,
            last_collected_at TEXT NOT NULL,
            source_count INTEGER NOT NULL DEFAULT 1,
            payload_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(ticker,claim_key)
        );
        CREATE INDEX IF NOT EXISTS evidence_claims_ticker_collected
            ON evidence_claims(ticker,first_collected_at DESC);
        CREATE INDEX IF NOT EXISTS evidence_claims_ticker_occurred
            ON evidence_claims(ticker,occurred_at DESC);
        CREATE TABLE IF NOT EXISTS evidence_claim_sources (
            claim_id TEXT NOT NULL REFERENCES evidence_claims(id) ON DELETE CASCADE,
            source_key TEXT NOT NULL,
            source_type TEXT NOT NULL,
            source_url TEXT,
            title TEXT NOT NULL,
            occurred_at TEXT NOT NULL,
            collected_at TEXT NOT NULL,
            payload_json TEXT NOT NULL DEFAULT '{}',
            PRIMARY KEY(claim_id,source_key)
        );
        CREATE INDEX IF NOT EXISTS evidence_claim_sources_url
            ON evidence_claim_sources(source_url);
        CREATE TABLE IF NOT EXISTS thesis_case_claims (
            case_id TEXT NOT NULL REFERENCES thesis_cases(id) ON DELETE CASCADE,
            claim_id TEXT NOT NULL REFERENCES evidence_claims(id) ON DELETE CASCADE,
            linked_at TEXT NOT NULL,
            PRIMARY KEY(case_id,claim_id)
        );
        CREATE INDEX IF NOT EXISTS thesis_case_claims_claim
            ON thesis_case_claims(claim_id,case_id);
        """
    )


def _migration_016_research_stages(db: DatabaseConnection) -> None:

    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS research_stage_runs (
            id TEXT PRIMARY KEY,
            commission_id TEXT NOT NULL
                REFERENCES research_commissions(id) ON DELETE CASCADE,
            stage TEXT NOT NULL,
            stage_order INTEGER NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('complete','failed')),
            provider TEXT NOT NULL,
            model TEXT NOT NULL,
            prompt_version TEXT NOT NULL,
            input_fingerprint TEXT NOT NULL,
            actor_snapshot_json TEXT NOT NULL,
            output_json TEXT NOT NULL DEFAULT '{}',
            usage_json TEXT NOT NULL DEFAULT '{}',
            error TEXT,
            created_at TEXT NOT NULL,
            completed_at TEXT NOT NULL,
            UNIQUE(commission_id,stage,input_fingerprint)
        );
        CREATE INDEX IF NOT EXISTS research_stage_runs_commission_order
            ON research_stage_runs(commission_id,stage_order);
        CREATE INDEX IF NOT EXISTS research_stage_runs_model_time
            ON research_stage_runs(provider,model,completed_at DESC);
        """
    )


def _migration_017_case_outcomes(db: DatabaseConnection) -> None:

    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS thesis_case_outcomes (
            case_id TEXT PRIMARY KEY REFERENCES thesis_cases(id) ON DELETE CASCADE,
            ticker TEXT NOT NULL,
            base_price REAL NOT NULL,
            base_at TEXT NOT NULL,
            horizon_minutes INTEGER NOT NULL,
            due_at TEXT NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('pending','complete')),
            end_price REAL,
            observed_at TEXT,
            return_pct REAL,
            return_direction TEXT CHECK(return_direction IN ('up','down','flat')),
            max_favorable_pct REAL,
            max_adverse_pct REAL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS thesis_case_outcomes_status_due
            ON thesis_case_outcomes(status,due_at);
        CREATE INDEX IF NOT EXISTS thesis_case_outcomes_ticker_due
            ON thesis_case_outcomes(ticker,due_at);
        """
    )


def _migration_018_research_policy_outcomes(db: DatabaseConnection) -> None:

    for definition in (
        "case_id TEXT REFERENCES thesis_cases(id)",
        "case_effect TEXT",
        "market_view TEXT",
        "model_confidence REAL",
        "policy_version TEXT",
    ):
        _ensure_column(db, "research_commissions", definition)
    db.executescript(
        """
        CREATE INDEX IF NOT EXISTS research_commissions_case_time
            ON research_commissions(case_id,completed_at DESC);
        CREATE INDEX IF NOT EXISTS research_commissions_policy_model
            ON research_commissions(policy_version,model,completed_at DESC);
        """
    )


def _migration_019_repair_thesis_case_sources(db: DatabaseConnection) -> None:

    _ensure_column(
        db,
        "thesis_cases",
        "source_kind TEXT NOT NULL DEFAULT 'short_note' "
        "CHECK(source_kind IN ('short_note','community_comment'))",
    )
    _ensure_column(
        db,
        "thesis_cases",
        "source_comment_id TEXT REFERENCES ticker_comments(id) ON DELETE SET NULL",
    )
    _ensure_column(
        db,
        "thesis_case_revisions",
        "source_comment_id TEXT REFERENCES ticker_comments(id) ON DELETE SET NULL",
    )
    db.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS thesis_cases_active_source_comment
        ON thesis_cases(user_id,source_comment_id)
        WHERE source_comment_id IS NOT NULL AND status='active'
        """
    )


def _migration_020_user_positions(db: DatabaseConnection) -> None:

    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS user_positions (
            id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            ticker TEXT NOT NULL,
            entry_price REAL NOT NULL CHECK(entry_price>0),
            entry_at TEXT NOT NULL,
            exit_price REAL CHECK(exit_price IS NULL OR exit_price>0),
            exit_at TEXT,
            status TEXT NOT NULL DEFAULT 'active'
                CHECK(status IN ('active','closed')),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            CHECK(
                (status='active' AND exit_price IS NULL AND exit_at IS NULL)
                OR (status='closed' AND exit_price IS NOT NULL AND exit_at IS NOT NULL)
            )
        );
        CREATE INDEX IF NOT EXISTS user_positions_user_ticker_time
            ON user_positions(user_id,ticker,entry_at DESC);
        CREATE INDEX IF NOT EXISTS user_positions_user_status_time
            ON user_positions(user_id,status,updated_at DESC);
        CREATE INDEX IF NOT EXISTS ticker_comments_public_time
            ON ticker_comments(status,created_at DESC);
        """
    )


def _migration_021_short_data(db: DatabaseConnection) -> None:

    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS short_data_cache (
            ticker TEXT PRIMARY KEY,
            short_interest_pct_float REAL,
            short_interest_shares REAL,
            days_to_cover REAL,
            short_interest_settlement_date TEXT,
            borrow_fee_pct REAL,
            shares_available REAL,
            borrow_observed_at TEXT,
            source TEXT NOT NULL,
            source_url TEXT,
            collected_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS short_data_cache_collected
            ON short_data_cache(collected_at DESC);
        """
    )
    for definition in (
        "short_interest_pct_float REAL",
        "short_interest_shares REAL",
        "days_to_cover REAL",
        "short_interest_settlement_date TEXT",
        "borrow_fee_pct REAL",
        "shares_available REAL",
        "borrow_observed_at TEXT",
        "short_data_source TEXT",
        "short_data_url TEXT",
        "short_data_collected_at TEXT",
    ):
        _ensure_column(db, "scan_snapshots", definition)


def _migration_022_public_calls_and_flash(db: DatabaseConnection) -> None:

    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS community_calls (
            id TEXT PRIMARY KEY,
            public_id TEXT UNIQUE NOT NULL,
            user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            ticker TEXT NOT NULL,
            side TEXT NOT NULL DEFAULT 'long' CHECK(side IN ('long')),
            entry_price REAL NOT NULL CHECK(entry_price>0),
            entry_at TEXT NOT NULL,
            exit_price REAL CHECK(exit_price IS NULL OR exit_price>0),
            exit_at TEXT,
            status TEXT NOT NULL DEFAULT 'active'
                CHECK(status IN ('active','closed')),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            CHECK(
                (status='active' AND exit_price IS NULL AND exit_at IS NULL)
                OR (status='closed' AND exit_price IS NOT NULL AND exit_at IS NOT NULL)
            )
        );
        CREATE UNIQUE INDEX IF NOT EXISTS community_calls_one_active
            ON community_calls(user_id,ticker) WHERE status='active';
        CREATE INDEX IF NOT EXISTS community_calls_user_status_time
            ON community_calls(user_id,status,updated_at DESC);
        CREATE INDEX IF NOT EXISTS community_calls_ticker_status_time
            ON community_calls(ticker,status,updated_at DESC);
        """
    )
    for definition in (
        "trigger TEXT NOT NULL DEFAULT 'commission'",
        "evidence_snapshot_json TEXT NOT NULL DEFAULT '{}'",
        "evidence_as_of TEXT",
        "citations_json TEXT NOT NULL DEFAULT '[]'",
    ):
        _ensure_column(db, "research_commissions", definition)
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS flash_report_requests (
            id TEXT PRIMARY KEY,
            report_id TEXT NOT NULL REFERENCES research_commissions(id) ON DELETE CASCADE,
            user_id TEXT REFERENCES users(id) ON DELETE SET NULL,
            trigger TEXT NOT NULL CHECK(trigger IN ('commission','community_auto')),
            created_new INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS flash_report_requests_report_time
            ON flash_report_requests(report_id,created_at DESC);
        CREATE INDEX IF NOT EXISTS flash_report_requests_user_time
            ON flash_report_requests(user_id,created_at DESC);
        """
    )


def _migration_023_private_flash_commissions(db: DatabaseConnection) -> None:

    db.execute("DROP INDEX IF EXISTS research_commissions_running_shared")
    db.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS research_commissions_running_actor
        ON research_commissions(user_id,ticker,actor_id) WHERE status='running'
        """
    )


def _migration_024_stripe_billing(db: DatabaseConnection) -> None:

    for definition in (
        "stripe_customer_id TEXT",
        "stripe_subscription_id TEXT",
        "stripe_subscription_status TEXT NOT NULL DEFAULT 'none'",
        "stripe_subscription_price_id TEXT",
        "stripe_current_period_end TEXT",
        "stripe_cancel_at_period_end INTEGER NOT NULL DEFAULT 0",
        "billing_updated_at TEXT",
    ):
        _ensure_column(db, "users", definition)
    db.executescript(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS users_stripe_customer
            ON users(stripe_customer_id) WHERE stripe_customer_id IS NOT NULL;
        CREATE UNIQUE INDEX IF NOT EXISTS users_stripe_subscription
            ON users(stripe_subscription_id) WHERE stripe_subscription_id IS NOT NULL;
        CREATE TABLE IF NOT EXISTS stripe_webhook_events (
            event_id TEXT PRIMARY KEY,
            event_type TEXT NOT NULL,
            received_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS stripe_webhook_events_type_time
            ON stripe_webhook_events(event_type,received_at DESC);
        """
    )


def _migration_025_flash_wallet(db: DatabaseConnection) -> None:

    for definition in (
        "visibility TEXT NOT NULL DEFAULT 'private'",
        "published_at TEXT",
    ):
        _ensure_column(db, "research_commissions", definition)
    for definition in (
        "source TEXT NOT NULL DEFAULT 'user'",
        "generation_model TEXT",
    ):
        _ensure_column(db, "ticker_comments", definition)
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS flash_wallets (
            user_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            balance INTEGER NOT NULL DEFAULT 0 CHECK(balance>=0),
            last_claim_on TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS flash_transactions (
            id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            amount INTEGER NOT NULL CHECK(amount<>0),
            kind TEXT NOT NULL,
            reference_id TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE(user_id,kind,reference_id)
        );
        CREATE INDEX IF NOT EXISTS flash_transactions_user_time
            ON flash_transactions(user_id,created_at DESC);
        CREATE INDEX IF NOT EXISTS research_commissions_public_time
            ON research_commissions(visibility,published_at DESC);
        """
    )


def _migration_026_daily_report_alpha(db: DatabaseConnection) -> None:

    for definition in (
        "report_day TEXT",
        "exclusive_until TEXT",
    ):
        _ensure_column(db, "research_commissions", definition)
    db.executescript(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS research_commissions_daily_actor
            ON research_commissions(ticker,actor_id,report_day)
            WHERE report_day IS NOT NULL AND status IN ('running','complete');
        CREATE INDEX IF NOT EXISTS research_commissions_daily_visibility
            ON research_commissions(report_day,visibility,exclusive_until);
        """
    )


def _migration_031_scalable_scan_storage(db: DatabaseConnection) -> None:

    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS pulse_entries (
            ticker TEXT NOT NULL,
            entered_at TEXT NOT NULL,
            scan_run_id TEXT NOT NULL,
            snapshot_id TEXT NOT NULL,
            price REAL,
            created_at TEXT NOT NULL,
            PRIMARY KEY(ticker,entered_at)
        );
        CREATE INDEX IF NOT EXISTS pulse_entries_ticker_time
            ON pulse_entries(ticker,entered_at DESC);
        CREATE INDEX IF NOT EXISTS pulse_entries_time
            ON pulse_entries(entered_at DESC);

        CREATE TABLE IF NOT EXISTS ranker_training_examples (
            snapshot_id TEXT PRIMARY KEY,
            scan_run_id TEXT NOT NULL,
            ticker TEXT NOT NULL,
            feature_schema_version TEXT NOT NULL,
            expected_candidates INTEGER NOT NULL,
            captured_at TEXT NOT NULL,
            feature_vector_json TEXT NOT NULL,
            baseline_score_milli INTEGER NOT NULL,
            barrier_label TEXT,
            outcome_return_bp INTEGER,
            labeled_at TEXT
        );
        CREATE INDEX IF NOT EXISTS ranker_training_examples_schema_time
            ON ranker_training_examples(feature_schema_version,captured_at DESC,scan_run_id);
        CREATE INDEX IF NOT EXISTS ranker_training_examples_labeled_time
            ON ranker_training_examples(feature_schema_version,captured_at DESC)
            WHERE barrier_label IS NOT NULL;

        CREATE INDEX IF NOT EXISTS market_bars_collected
            ON market_bars(last_collected_at);
        """
    )

    cutoff = (datetime.now(UTC) - timedelta(days=6)).isoformat()
    db.execute(
        """
        WITH recent_runs AS (
            SELECT id,captured_at FROM scan_runs
            WHERE candidate_rows>0 AND captured_at>=?
        ),
        prior_run AS (
            SELECT id,captured_at FROM scan_runs
            WHERE candidate_rows>0 AND captured_at<?
            ORDER BY captured_at DESC,id DESC LIMIT 1
        ),
        ordered_source AS (
            SELECT id,captured_at FROM recent_runs
            UNION ALL
            SELECT id,captured_at FROM prior_run
        ),
        ordered_runs AS (
            SELECT id,captured_at,
                   LAG(id) OVER (ORDER BY captured_at,id) AS previous_run_id
            FROM ordered_source
        )
        INSERT INTO pulse_entries(
            ticker,entered_at,scan_run_id,snapshot_id,price,created_at
        )
        SELECT current.ticker,current.captured_at,current.scan_run_id,
               current.id,current.price,current.captured_at
        FROM ordered_runs run
        JOIN scan_snapshots current ON current.scan_run_id=run.id
        LEFT JOIN scan_snapshots previous
          ON previous.scan_run_id=run.previous_run_id
         AND previous.ticker=current.ticker
        WHERE run.captured_at>=? AND previous.id IS NULL
        ON CONFLICT(ticker,entered_at) DO NOTHING
        """,
        (cutoff, cutoff, cutoff),
    )


def _migration_027_gdpr_privacy(db: DatabaseConnection) -> None:

    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS public_aliases (
            scope TEXT NOT NULL,
            user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            alias TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY(scope,user_id),
            UNIQUE(scope,alias)
        );
        CREATE INDEX IF NOT EXISTS public_aliases_user
            ON public_aliases(user_id,scope);
        """
    )
    comment_threads = db.execute("SELECT DISTINCT user_id,ticker FROM ticker_comments").fetchall()
    for row in comment_threads:
        ensure_scoped_alias(db, str(row["user_id"]), f"comment:{row['ticker']}")
    for table in (
        "activity_events",
        "ticker_hearts",
        "radar_seen",
        "pulse_profile_state",
        "ticker_reactions",
        "comment_pseudonyms",
    ):
        db.execute(f"DELETE FROM {table}")


def _migration_028_caller_identities(db: DatabaseConnection) -> None:

    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS caller_identities (
            id TEXT PRIMARY KEY,
            handle TEXT NOT NULL UNIQUE,
            user_id TEXT REFERENCES users(id) ON DELETE SET NULL,
            status TEXT NOT NULL CHECK(status IN ('active','tombstoned')),
            claim_cost_cents INTEGER,
            payment_reference TEXT UNIQUE,
            claimed_at TEXT,
            deleted_at TEXT,
            CHECK(
                (status='active' AND user_id IS NOT NULL AND claimed_at IS NOT NULL)
                OR
                (status='tombstoned' AND user_id IS NULL AND claimed_at IS NULL)
            )
        );
        CREATE INDEX IF NOT EXISTS caller_identities_owner
            ON caller_identities(user_id,claimed_at) WHERE user_id IS NOT NULL;
        CREATE TABLE IF NOT EXISTS caller_identity_claims (
            id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            caller_identity_id TEXT REFERENCES caller_identities(id),
            payment_reference TEXT UNIQUE,
            claim_cost_cents INTEGER NOT NULL,
            free_claim INTEGER NOT NULL DEFAULT 0 CHECK(free_claim IN (0,1)),
            claimed_at TEXT NOT NULL
        );
        CREATE UNIQUE INDEX IF NOT EXISTS caller_identity_one_free_claim
            ON caller_identity_claims(user_id) WHERE free_claim=1;
        CREATE INDEX IF NOT EXISTS caller_identity_claims_owner
            ON caller_identity_claims(user_id,claimed_at);
        """
    )
    _ensure_column(
        db,
        "community_calls",
        "caller_identity_id TEXT REFERENCES caller_identities(id)",
    )
    migrated_at = datetime.now(UTC).isoformat()
    owners = db.execute(
        "SELECT DISTINCT user_id FROM community_calls WHERE caller_identity_id IS NULL"
    ).fetchall()
    for owner in owners:
        caller_identity_id = _migrated_caller_identity(db, str(owner["user_id"]), migrated_at)
        db.execute(
            "UPDATE community_calls SET caller_identity_id=? "
            "WHERE user_id=? AND caller_identity_id IS NULL",
            (caller_identity_id, owner["user_id"]),
        )
    db.execute(
        "CREATE INDEX IF NOT EXISTS community_calls_caller_time "
        "ON community_calls(caller_identity_id,updated_at DESC)"
    )


def _migration_029_signal_caller_identities(db: DatabaseConnection) -> None:

    _ensure_column(
        db,
        "signals",
        "caller_identity_id TEXT REFERENCES caller_identities(id)",
    )
    migrated_at = datetime.now(UTC).isoformat()
    owners = db.execute(
        "SELECT DISTINCT user_id FROM signals "
        "WHERE user_id IS NOT NULL AND caller_identity_id IS NULL"
    ).fetchall()
    for owner in owners:
        caller_identity_id = _migrated_caller_identity(db, str(owner["user_id"]), migrated_at)
        db.execute(
            "UPDATE signals SET caller_identity_id=? "
            "WHERE user_id=? AND caller_identity_id IS NULL",
            (caller_identity_id, owner["user_id"]),
        )
    db.execute(
        "CREATE INDEX IF NOT EXISTS signals_caller_identity "
        "ON signals(caller_identity_id,created_at DESC)"
    )


def _migrated_caller_identity(
    db: DatabaseConnection,
    user_id: str,
    claimed_at: str,
) -> str:

    existing = db.execute(
        "SELECT id FROM caller_identities "
        "WHERE user_id=? AND status='active' ORDER BY claimed_at,id LIMIT 1",
        (user_id,),
    ).fetchone()
    if existing:
        return str(existing["id"])
    handles = [f"{adjective}-{animal}" for adjective in ADJECTIVES for animal in ANIMALS]
    secrets.SystemRandom().shuffle(handles)
    for handle in handles:
        identity_id = str(uuid.uuid4())
        inserted = db.execute(
            """
            INSERT INTO caller_identities(
                id,handle,user_id,status,claim_cost_cents,claimed_at
            ) VALUES(?,?,?,'active',0,?) ON CONFLICT DO NOTHING
            """,
            (identity_id, handle, user_id, claimed_at),
        )
        if inserted.rowcount == 0:
            continue
        db.execute(
            """
            INSERT INTO caller_identity_claims(
                id,user_id,caller_identity_id,claim_cost_cents,free_claim,claimed_at
            ) VALUES(?,?,?,0,1,?)
            """,
            (str(uuid.uuid4()), user_id, identity_id, claimed_at),
        )
        return identity_id
    raise RuntimeError("The caller-ID name space is full")


def _migration_030_drop_passive_tracking(db: DatabaseConnection) -> None:

    db.executescript(
        """
        DROP TABLE IF EXISTS activity_events;
        DROP TABLE IF EXISTS ticker_hearts;
        DROP TABLE IF EXISTS radar_seen;
        DROP TABLE IF EXISTS pulse_profile_state;
        DROP TABLE IF EXISTS ticker_reactions;
        DROP TABLE IF EXISTS comment_pseudonyms;
        """
    )


def _migration_032_sports_domain(db: DatabaseConnection) -> None:

    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS sports_events (
            id TEXT PRIMARY KEY,
            provider TEXT NOT NULL,
            external_id TEXT NOT NULL,
            league TEXT NOT NULL,
            season_type TEXT NOT NULL DEFAULT 'unknown',
            name TEXT NOT NULL,
            start_time TEXT NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('pre','in','post')),
            status_detail TEXT NOT NULL,
            completed INTEGER NOT NULL DEFAULT 0,
            home_team_id TEXT NOT NULL,
            home_team_name TEXT NOT NULL,
            home_abbreviation TEXT NOT NULL,
            home_record TEXT,
            home_score REAL,
            away_team_id TEXT NOT NULL,
            away_team_name TEXT NOT NULL,
            away_abbreviation TEXT NOT NULL,
            away_record TEXT,
            away_score REAL,
            venue TEXT NOT NULL DEFAULT '',
            location TEXT NOT NULL DEFAULT '',
            source_url TEXT NOT NULL,
            first_collected_at TEXT NOT NULL,
            last_collected_at TEXT NOT NULL,
            UNIQUE(provider,league,external_id)
        );
        CREATE INDEX IF NOT EXISTS sports_events_league_start
            ON sports_events(league,start_time,status);

        CREATE TABLE IF NOT EXISTS sports_odds_snapshots (
            id TEXT PRIMARY KEY,
            event_id TEXT NOT NULL REFERENCES sports_events(id) ON DELETE CASCADE,
            provider TEXT NOT NULL,
            sportsbook TEXT NOT NULL,
            market TEXT NOT NULL CHECK(market IN ('moneyline')),
            home_odds INTEGER,
            away_odds INTEGER,
            home_open_odds INTEGER,
            away_open_odds INTEGER,
            spread REAL,
            total REAL,
            snapshot_hash TEXT NOT NULL,
            observed_at TEXT NOT NULL,
            UNIQUE(event_id,provider,market,snapshot_hash)
        );
        CREATE INDEX IF NOT EXISTS sports_odds_event_time
            ON sports_odds_snapshots(event_id,observed_at DESC);

        CREATE TABLE IF NOT EXISTS sports_predictions (
            id TEXT PRIMARY KEY,
            event_id TEXT NOT NULL REFERENCES sports_events(id) ON DELETE CASCADE,
            model_version TEXT NOT NULL,
            input_hash TEXT NOT NULL,
            selection TEXT NOT NULL CHECK(selection IN ('home','away','pass')),
            home_probability REAL NOT NULL,
            away_probability REAL NOT NULL,
            home_market_probability REAL,
            away_market_probability REAL,
            edge REAL,
            signal TEXT NOT NULL,
            quality TEXT NOT NULL,
            evidence_json TEXT NOT NULL DEFAULT '[]',
            risks_json TEXT NOT NULL DEFAULT '[]',
            observed_at TEXT NOT NULL,
            UNIQUE(event_id,model_version,input_hash)
        );
        CREATE INDEX IF NOT EXISTS sports_predictions_event_time
            ON sports_predictions(event_id,observed_at DESC);

        CREATE TABLE IF NOT EXISTS sports_picks (
            id TEXT PRIMARY KEY,
            public_id TEXT UNIQUE NOT NULL,
            user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            caller_identity_id TEXT NOT NULL REFERENCES caller_identities(id),
            event_id TEXT NOT NULL REFERENCES sports_events(id),
            market TEXT NOT NULL CHECK(market IN ('moneyline')),
            selection TEXT NOT NULL CHECK(selection IN ('home','away')),
            line REAL,
            american_odds INTEGER NOT NULL CHECK(american_odds<>0),
            sportsbook TEXT NOT NULL,
            odds_observed_at TEXT NOT NULL,
            prediction_id TEXT REFERENCES sports_predictions(id) ON DELETE SET NULL,
            status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','settled','void')),
            result TEXT CHECK(result IS NULL OR result IN ('win','loss','push','void')),
            return_units REAL,
            settled_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(user_id,event_id,market)
        );
        CREATE INDEX IF NOT EXISTS sports_picks_event_time
            ON sports_picks(event_id,created_at DESC);
        CREATE INDEX IF NOT EXISTS sports_picks_caller_time
            ON sports_picks(caller_identity_id,created_at DESC);
        """
    )


def _migration_033_one_automatic_caller_name(db: DatabaseConnection) -> None:

    rows = db.execute(
        """
        SELECT id,user_id FROM caller_identities
        WHERE user_id IS NOT NULL AND status='active'
        ORDER BY user_id,claimed_at,id
        """
    ).fetchall()
    canonical_by_user: dict[str, str] = {}
    retired_at = datetime.now(UTC).isoformat()
    for row in rows:
        user_id = str(row["user_id"])
        identity_id = str(row["id"])
        canonical_id = canonical_by_user.setdefault(user_id, identity_id)
        if identity_id == canonical_id:
            continue
        for table in ("community_calls", "signals", "sports_picks"):
            if "caller_identity_id" in _columns(db, table):
                db.execute(
                    f"UPDATE {table} SET caller_identity_id=? WHERE caller_identity_id=?",
                    (canonical_id, identity_id),
                )
        db.execute(
            "UPDATE caller_identity_claims SET caller_identity_id=NULL WHERE caller_identity_id=?",
            (identity_id,),
        )
        db.execute(
            """
            UPDATE caller_identities
            SET user_id=NULL,status='tombstoned',claim_cost_cents=NULL,
                payment_reference=NULL,claimed_at=NULL,deleted_at=?
            WHERE id=?
            """,
            (retired_at, identity_id),
        )
    db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS caller_identities_one_active_per_user "
        "ON caller_identities(user_id) "
        "WHERE user_id IS NOT NULL AND status='active'"
    )


def _migration_034_sports_performance_history(db: DatabaseConnection) -> None:

    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS sports_player_appearances (
            id TEXT PRIMARY KEY,
            event_id TEXT NOT NULL REFERENCES sports_events(id) ON DELETE CASCADE,
            league TEXT NOT NULL,
            team_id TEXT NOT NULL,
            team_name TEXT NOT NULL,
            team_abbreviation TEXT NOT NULL,
            player_id TEXT NOT NULL,
            player_name TEXT NOT NULL,
            position TEXT NOT NULL DEFAULT '',
            starter INTEGER NOT NULL DEFAULT 0,
            won INTEGER NOT NULL CHECK(won IN (0,1)),
            stats_json TEXT NOT NULL DEFAULT '{}',
            collected_at TEXT NOT NULL,
            UNIQUE(event_id,player_id)
        );
        CREATE INDEX IF NOT EXISTS sports_player_league_history
            ON sports_player_appearances(league,player_id,event_id);
        CREATE INDEX IF NOT EXISTS sports_player_team_history
            ON sports_player_appearances(league,team_id,event_id);
        """
    )


def _migration_035_sports_news(db: DatabaseConnection) -> None:

    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS sports_news_articles (
            id TEXT PRIMARY KEY,
            event_id TEXT NOT NULL REFERENCES sports_events(id) ON DELETE CASCADE,
            provider TEXT NOT NULL,
            external_id TEXT NOT NULL,
            team_side TEXT NOT NULL CHECK(team_side IN ('home','away','both')),
            source_name TEXT NOT NULL,
            headline TEXT NOT NULL,
            summary TEXT NOT NULL DEFAULT '',
            source_url TEXT NOT NULL,
            published_at TEXT NOT NULL,
            collected_at TEXT NOT NULL,
            UNIQUE(event_id,provider,external_id)
        );
        CREATE INDEX IF NOT EXISTS sports_news_event_time
            ON sports_news_articles(event_id,published_at DESC);
        """
    )


def _migration_036_sports_request_indexes(db: DatabaseConnection) -> None:

    db.executescript(
        """
        CREATE INDEX IF NOT EXISTS sports_events_start_league
            ON sports_events(start_time,league,completed);
        """
    )


def _sync_flash_version(db: DatabaseConnection) -> None:

    version = flash_version_snapshot(FLASH)
    existing = db.execute("SELECT * FROM flash_versions WHERE id=?", (version["id"],)).fetchone()
    timestamp = datetime.now(UTC).isoformat()
    if existing:
        row = dict(existing)
        if str(row["configuration_fingerprint"]) != version["configuration_fingerprint"]:
            raise RuntimeError(
                f"Flash version {version['id']!r} changed configuration. "
                "Set a new FLASH_VERSION_ID before starting the app."
            )
        db.execute(
            "UPDATE flash_versions SET status='active',retired_at=NULL WHERE id=?",
            (version["id"],),
        )
    else:
        db.execute(
            """
            INSERT INTO flash_versions(
                id,public_label,actor_id,status,provider,requested_model,
                allowed_resolved_model,prompt_version,context_version,
                risk_policy_version,output_schema_version,pipeline_version,
                forecast_contract_version,configuration_fingerprint,
                launched_at,created_at
            ) VALUES(?,?,?,'active',?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                version["id"],
                version["public_label"],
                version["actor_id"],
                version["provider"],
                version["requested_model"],
                version["allowed_resolved_model"],
                version["prompt_version"],
                version["context_version"],
                version["risk_policy_version"],
                version["output_schema_version"],
                version["pipeline_version"],
                version["forecast_contract_version"],
                version["configuration_fingerprint"],
                timestamp,
                timestamp,
            ),
        )
    db.execute(
        """
        UPDATE flash_versions SET status='retired',retired_at=COALESCE(retired_at,?)
        WHERE id<>? AND status='active'
        """,
        (timestamp, version["id"]),
    )


def _migration_037_flash_forecast_record(db: DatabaseConnection) -> None:

    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS flash_versions (
            id TEXT PRIMARY KEY,
            public_label TEXT NOT NULL,
            actor_id TEXT NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('active','retired')),
            provider TEXT NOT NULL,
            requested_model TEXT NOT NULL,
            allowed_resolved_model TEXT NOT NULL,
            prompt_version TEXT NOT NULL,
            context_version TEXT NOT NULL,
            risk_policy_version TEXT NOT NULL,
            output_schema_version TEXT NOT NULL,
            pipeline_version TEXT NOT NULL,
            forecast_contract_version TEXT NOT NULL,
            configuration_fingerprint TEXT NOT NULL,
            launched_at TEXT NOT NULL,
            retired_at TEXT,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS flash_versions_status_time
            ON flash_versions(status,launched_at DESC);

        CREATE TABLE IF NOT EXISTS flash_forecasts (
            id TEXT PRIMARY KEY,
            report_id TEXT NOT NULL UNIQUE
                REFERENCES research_commissions(id) ON DELETE CASCADE,
            version_id TEXT NOT NULL REFERENCES flash_versions(id),
            actor_snapshot_json TEXT NOT NULL,
            provider TEXT NOT NULL,
            requested_model TEXT NOT NULL,
            resolved_model TEXT NOT NULL,
            provider_request_id TEXT,
            ticker TEXT NOT NULL,
            exchange TEXT NOT NULL DEFAULT '',
            evidence_key TEXT NOT NULL,
            evidence_as_of TEXT NOT NULL,
            direction TEXT NOT NULL CHECK(direction IN ('up','down','no_call')),
            probability_up REAL NOT NULL CHECK(probability_up>=0 AND probability_up<=1),
            reason TEXT NOT NULL,
            start_price REAL CHECK(start_price IS NULL OR start_price>0),
            start_at TEXT,
            price_source TEXT,
            market_session TEXT,
            contract_version TEXT NOT NULL,
            target_session_date TEXT,
            eligibility TEXT NOT NULL CHECK(eligibility IN ('eligible','unscored')),
            ineligibility_reason TEXT,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS flash_forecasts_version_time
            ON flash_forecasts(version_id,created_at DESC);
        CREATE INDEX IF NOT EXISTS flash_forecasts_ticker_time
            ON flash_forecasts(ticker,created_at DESC);

        CREATE TABLE IF NOT EXISTS flash_forecast_outcomes (
            forecast_id TEXT PRIMARY KEY REFERENCES flash_forecasts(id) ON DELETE CASCADE,
            status TEXT NOT NULL
                CHECK(status IN ('pending','resolved','no_call','void','under_review')),
            classification TEXT CHECK(classification IS NULL OR classification IN ('hit','miss')),
            miss_reason TEXT CHECK(
                miss_reason IS NULL OR miss_reason IN ('wrong_way','no_meaningful_move')
            ),
            end_price REAL CHECK(end_price IS NULL OR end_price>0),
            observed_at TEXT,
            return_pct REAL,
            signed_move_pct REAL,
            max_favorable_pct REAL,
            max_adverse_pct REAL,
            bar_source TEXT,
            bar_fingerprint TEXT,
            corporate_action_state TEXT,
            void_reason TEXT,
            first_checked_at TEXT,
            resolved_at TEXT,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS flash_forecast_outcomes_status_time
            ON flash_forecast_outcomes(status,updated_at);

        CREATE TABLE IF NOT EXISTS flash_evaluation_events (
            id TEXT PRIMARY KEY,
            forecast_id TEXT NOT NULL REFERENCES flash_forecasts(id) ON DELETE CASCADE,
            event_type TEXT NOT NULL
                CHECK(event_type IN ('created','resolved','voided','reviewed','corrected')),
            payload_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS flash_evaluation_events_forecast_time
            ON flash_evaluation_events(forecast_id,created_at);
        """
    )
    _ensure_column(
        db,
        "research_commissions",
        "flash_version_id TEXT REFERENCES flash_versions(id)",
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS research_commissions_flash_version "
        "ON research_commissions(flash_version_id,created_at DESC)"
    )
    _sync_flash_version(db)


def _migration_038_sports_bookmaker_odds(db: DatabaseConnection) -> None:

    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS sports_bookmaker_odds (
            id TEXT PRIMARY KEY,
            event_id TEXT NOT NULL REFERENCES sports_events(id) ON DELETE CASCADE,
            provider TEXT NOT NULL,
            sportsbook_key TEXT NOT NULL,
            sportsbook TEXT NOT NULL,
            market TEXT NOT NULL CHECK(market IN ('moneyline')),
            home_odds INTEGER NOT NULL CHECK(home_odds<>0),
            away_odds INTEGER NOT NULL CHECK(away_odds<>0),
            home_probability REAL NOT NULL,
            away_probability REAL NOT NULL,
            source_updated_at TEXT,
            quote_hash TEXT NOT NULL,
            observed_at TEXT NOT NULL,
            UNIQUE(event_id,provider,sportsbook_key,quote_hash)
        );
        CREATE INDEX IF NOT EXISTS sports_bookmaker_odds_event_book_time
            ON sports_bookmaker_odds(event_id,sportsbook_key,observed_at DESC);
        CREATE INDEX IF NOT EXISTS sports_bookmaker_odds_event_source_time
            ON sports_bookmaker_odds(event_id,source_updated_at DESC);
        """
    )


def _migration_039_sports_ai_forecasts(db: DatabaseConnection) -> None:

    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS sports_ai_forecasts (
            id TEXT PRIMARY KEY,
            report_id TEXT NOT NULL UNIQUE
                REFERENCES research_commissions(id) ON DELETE CASCADE,
            event_id TEXT NOT NULL REFERENCES sports_events(id) ON DELETE CASCADE,
            league TEXT NOT NULL CHECK(league IN ('mlb','nfl','nba','nhl')),
            actor_id TEXT NOT NULL,
            actor_snapshot_json TEXT NOT NULL,
            provider TEXT NOT NULL,
            requested_model TEXT NOT NULL,
            resolved_model TEXT NOT NULL,
            ladder_position INTEGER NOT NULL CHECK(ladder_position>=1),
            ladder_size INTEGER NOT NULL CHECK(ladder_size>=ladder_position),
            evidence_fingerprint TEXT NOT NULL,
            selection TEXT NOT NULL CHECK(selection IN ('home','away','pass')),
            home_probability REAL NOT NULL
                CHECK(home_probability>=0 AND home_probability<=1),
            away_probability REAL NOT NULL
                CHECK(away_probability>=0 AND away_probability<=1),
            confidence TEXT NOT NULL CHECK(confidence IN ('low','medium','high')),
            reason TEXT NOT NULL,
            contract_version TEXT NOT NULL,
            observed_at TEXT NOT NULL,
            start_time TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'open'
                CHECK(status IN ('open','settled','void')),
            result TEXT CHECK(result IS NULL OR result IN ('win','loss','pass','void')),
            brier_score REAL CHECK(brier_score IS NULL OR (brier_score>=0 AND brier_score<=1)),
            settled_at TEXT
        );
        CREATE INDEX IF NOT EXISTS sports_ai_forecasts_event_time
            ON sports_ai_forecasts(event_id,observed_at DESC);
        CREATE INDEX IF NOT EXISTS sports_ai_forecasts_model_league
            ON sports_ai_forecasts(actor_id,resolved_model,league,status,start_time);
        """
    )


def _migration_040_comment_glyph_avatars(db: DatabaseConnection) -> None:

    migrate_comment_aliases_to_glyphs(db)


def _migration_041_persistent_comment_avatars(db: DatabaseConnection) -> None:

    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS comment_avatars (
            user_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            name TEXT NOT NULL UNIQUE,
            seed TEXT NOT NULL UNIQUE,
            ability_id TEXT NOT NULL CHECK(ability_id IN (
                'catalyst_scout','risk_sentinel','filing_sleuth',
                'pattern_mapper','liquidity_reader','countervoice'
            )),
            level INTEGER NOT NULL DEFAULT 1 CHECK(level>=1),
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS comment_avatars_ability
            ON comment_avatars(ability_id,level);
        """
    )
    for row in db.execute("SELECT id FROM users WHERE status='active'").fetchall():
        ensure_comment_avatar(db, str(row["id"]))


def _migration_042_comment_generation_requests(db: DatabaseConnection) -> None:

    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS comment_generation_requests (
            id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            idempotency_key_hash TEXT NOT NULL,
            ticker TEXT NOT NULL,
            comment_id TEXT UNIQUE REFERENCES ticker_comments(id) ON DELETE SET NULL,
            status TEXT NOT NULL CHECK(status IN ('pending','completed','failed')),
            error_status INTEGER,
            error_detail TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(user_id,idempotency_key_hash)
        );
        CREATE INDEX IF NOT EXISTS comment_generation_requests_status_time
            ON comment_generation_requests(status,updated_at);
        """
    )


def _migration_043_ranker_training_provenance(db: DatabaseConnection) -> None:

    _ensure_column(
        db,
        "ranker_training_examples",
        "training_origin TEXT NOT NULL DEFAULT 'live'",
    )
    _ensure_column(
        db,
        "ranker_training_examples",
        "provenance_json TEXT NOT NULL DEFAULT '{}'",
    )
    db.execute(
        """
        CREATE INDEX IF NOT EXISTS ranker_training_examples_origin_time
        ON ranker_training_examples(training_origin,captured_at DESC)
        """
    )


def _migration_044_golf_leaderboards(db: DatabaseConnection) -> None:

    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS sports_golf_events (
            id TEXT PRIMARY KEY,
            provider TEXT NOT NULL,
            external_id TEXT NOT NULL,
            tour TEXT NOT NULL,
            name TEXT NOT NULL,
            start_time TEXT NOT NULL,
            end_time TEXT NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('pre','in','post')),
            status_detail TEXT NOT NULL,
            completed INTEGER NOT NULL DEFAULT 0,
            venue TEXT NOT NULL DEFAULT '',
            location TEXT NOT NULL DEFAULT '',
            source_url TEXT NOT NULL,
            first_collected_at TEXT NOT NULL,
            last_collected_at TEXT NOT NULL,
            UNIQUE(provider,tour,external_id)
        );
        CREATE INDEX IF NOT EXISTS sports_golf_events_time
            ON sports_golf_events(start_time,end_time,status);

        CREATE TABLE IF NOT EXISTS sports_golf_leaderboard (
            event_id TEXT NOT NULL
                REFERENCES sports_golf_events(id) ON DELETE CASCADE,
            player_id TEXT NOT NULL,
            player_name TEXT NOT NULL,
            country TEXT NOT NULL DEFAULT '',
            position INTEGER,
            position_display TEXT NOT NULL,
            score REAL,
            score_display TEXT NOT NULL,
            through_display TEXT NOT NULL DEFAULT '',
            round_number INTEGER,
            round_display TEXT NOT NULL DEFAULT '',
            collected_at TEXT NOT NULL,
            PRIMARY KEY(event_id,player_id)
        );
        CREATE INDEX IF NOT EXISTS sports_golf_leaderboard_rank
            ON sports_golf_leaderboard(event_id,position,player_name);
        """
    )


def _migration_083_golf_market_context(db: DatabaseConnection) -> None:
    db.execute(
        "ALTER TABLE sports_golf_events "
        "ADD COLUMN scoring_format TEXT NOT NULL DEFAULT 'stroke_play'"
    )
    db.execute("ALTER TABLE sports_golf_events ADD COLUMN teams_json TEXT NOT NULL DEFAULT '[]'")
    db.execute(
        "ALTER TABLE sports_golf_leaderboard ADD COLUMN rounds_json TEXT NOT NULL DEFAULT '[]'"
    )


def _migration_088_golf_match_results(db: DatabaseConnection) -> None:
    db.execute("ALTER TABLE sports_golf_events ADD COLUMN matches_json TEXT NOT NULL DEFAULT '[]'")


def _migration_045_sports_comments(db: DatabaseConnection) -> None:

    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS sports_comments (
            id TEXT PRIMARY KEY,
            event_id TEXT NOT NULL REFERENCES sports_events(id) ON DELETE CASCADE,
            user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            body TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'public' CHECK(status IN ('public','hidden')),
            created_at TEXT NOT NULL,
            source TEXT NOT NULL DEFAULT 'user',
            generation_model TEXT
        );
        CREATE INDEX IF NOT EXISTS sports_comments_event_time
            ON sports_comments(event_id,status,created_at DESC);
        """
    )


def _migration_046_customer_llm_routing(db: DatabaseConnection) -> None:

    for definition in (
        "inference_scope TEXT NOT NULL DEFAULT 'managed'",
        "inference_route_json TEXT NOT NULL DEFAULT '{}'",
        "customer_inference INTEGER NOT NULL DEFAULT 0",
    ):
        _ensure_column(db, "research_commissions", definition)
    db.executescript(
        """
        DROP INDEX IF EXISTS research_commissions_daily_actor;
        CREATE UNIQUE INDEX IF NOT EXISTS research_commissions_daily_managed
            ON research_commissions(ticker,actor_id,report_day)
            WHERE report_day IS NOT NULL AND status IN ('running','complete')
                AND inference_scope='managed';
        CREATE UNIQUE INDEX IF NOT EXISTS research_commissions_daily_customer
            ON research_commissions(user_id,ticker,actor_id,report_day)
            WHERE report_day IS NOT NULL AND status IN ('running','complete')
                AND inference_scope<>'managed';

        CREATE TABLE IF NOT EXISTS llm_edge_connectors (
            id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            name TEXT NOT NULL,
            token_hash TEXT NOT NULL UNIQUE,
            status TEXT NOT NULL DEFAULT 'active'
                CHECK(status IN ('active','revoked')),
            last_seen_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS llm_edge_connectors_user
            ON llm_edge_connectors(user_id,status,updated_at DESC);

        CREATE TABLE IF NOT EXISTS user_llm_routes (
            user_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            policy TEXT NOT NULL DEFAULT 'managed'
                CHECK(policy IN ('managed','prefer_customer','customer_only')),
            route_kind TEXT NOT NULL DEFAULT 'managed'
                CHECK(route_kind IN ('managed','edge')),
            model TEXT NOT NULL DEFAULT '',
            connector_id TEXT REFERENCES llm_edge_connectors(id) ON DELETE SET NULL,
            last_checked_at TEXT,
            last_error TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS llm_edge_jobs (
            id TEXT PRIMARY KEY,
            commission_id TEXT NOT NULL UNIQUE
                REFERENCES research_commissions(id) ON DELETE CASCADE,
            user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            connector_id TEXT NOT NULL
                REFERENCES llm_edge_connectors(id) ON DELETE CASCADE,
            status TEXT NOT NULL DEFAULT 'pending'
                CHECK(status IN ('pending','claimed','complete','failed')),
            model TEXT NOT NULL,
            request_json TEXT NOT NULL,
            request_fingerprint TEXT NOT NULL,
            response_json TEXT,
            claimed_at TEXT,
            lease_expires_at TEXT,
            completed_at TEXT,
            error TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS llm_edge_jobs_claim
            ON llm_edge_jobs(connector_id,status,created_at);
        CREATE INDEX IF NOT EXISTS llm_edge_jobs_commission
            ON llm_edge_jobs(commission_id,status);
        """
    )


def _migration_047_scorecard_and_release_indexes(db: DatabaseConnection) -> None:

    db.executescript(
        """
        CREATE INDEX IF NOT EXISTS research_commissions_release_due
            ON research_commissions(exclusive_until)
            WHERE status='complete' AND report_day IS NOT NULL
              AND visibility<>'public' AND exclusive_until IS NOT NULL;
        CREATE INDEX IF NOT EXISTS research_commissions_flash_version_status
            ON research_commissions(flash_version_id,status)
            WHERE flash_version_id IS NOT NULL;
        CREATE INDEX IF NOT EXISTS kol_calls_predictor_exit_resolved
            ON kol_calls(predictor_id,exit_at,id)
            WHERE net_return_pct IS NOT NULL;
        """
    )


def _migration_048_shared_comment_subjects(db: DatabaseConnection) -> None:

    for table in ("ticker_comments", "comment_generation_requests"):
        _ensure_column(
            db,
            table,
            "subject_kind TEXT NOT NULL DEFAULT 'stock' "
            "CHECK(subject_kind IN ('stock','sports_game'))",
        )
        _ensure_column(db, table, "subject_key TEXT NOT NULL DEFAULT ''")
        db.execute(f"UPDATE {table} SET subject_key=ticker WHERE subject_key='' ")
    db.executescript(
        """
        CREATE INDEX IF NOT EXISTS ticker_comments_subject_time
            ON ticker_comments(subject_kind,subject_key,status,created_at DESC);
        CREATE INDEX IF NOT EXISTS comment_generation_requests_subject_time
            ON comment_generation_requests(subject_kind,subject_key,status,updated_at DESC);
        """
    )


def _migration_049_legal_identity_review(db: DatabaseConnection) -> None:

    _ensure_column(db, "sec_filings", "actor_cik INTEGER")
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS filing_people (
            id TEXT PRIMARY KEY,
            display_name TEXT NOT NULL,
            normalized_name TEXT NOT NULL,
            sec_person_cik INTEGER,
            entity_type TEXT NOT NULL DEFAULT 'person_candidate',
            review_status TEXT NOT NULL DEFAULT 'pending'
                CHECK(review_status IN ('pending','approved','rejected')),
            review_note TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS filing_people_name
            ON filing_people(normalized_name,review_status);
        CREATE INDEX IF NOT EXISTS filing_people_sec_cik
            ON filing_people(sec_person_cik) WHERE sec_person_cik IS NOT NULL;
        CREATE TABLE IF NOT EXISTS filing_person_issuer_links (
            person_id TEXT NOT NULL REFERENCES filing_people(id) ON DELETE CASCADE,
            ticker TEXT NOT NULL,
            issuer_cik INTEGER NOT NULL,
            source_accession TEXT NOT NULL REFERENCES sec_filings(accession) ON DELETE CASCADE,
            filing_role TEXT NOT NULL,
            confidence REAL NOT NULL CHECK(confidence>=0 AND confidence<=1),
            review_status TEXT NOT NULL DEFAULT 'pending'
                CHECK(review_status IN ('pending','approved','rejected')),
            review_note TEXT,
            first_seen_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL,
            PRIMARY KEY(person_id,ticker,source_accession)
        );
        CREATE INDEX IF NOT EXISTS filing_person_links_ticker
            ON filing_person_issuer_links(ticker,review_status,confidence DESC);
        CREATE TABLE IF NOT EXISTS legal_case_candidates (
            id TEXT PRIMARY KEY,
            source TEXT NOT NULL,
            feed TEXT NOT NULL,
            external_case_id TEXT NOT NULL,
            person_id TEXT NOT NULL REFERENCES filing_people(id) ON DELETE CASCADE,
            ticker TEXT NOT NULL,
            issuer_cik INTEGER NOT NULL,
            case_number TEXT NOT NULL,
            case_title TEXT NOT NULL,
            court TEXT,
            jurisdiction_type TEXT,
            party_name TEXT NOT NULL,
            party_role TEXT,
            case_type TEXT,
            nature_of_suit TEXT,
            filed_at TEXT,
            closed_at TEXT,
            case_status TEXT,
            source_url TEXT NOT NULL,
            name_match_confidence REAL NOT NULL
                CHECK(name_match_confidence>=0 AND name_match_confidence<=1),
            match_method TEXT NOT NULL,
            review_status TEXT NOT NULL DEFAULT 'pending'
                CHECK(review_status IN ('pending','approved','rejected')),
            risk_label TEXT NOT NULL DEFAULT 'unknown'
                CHECK(risk_label IN ('unknown','watch','material')),
            review_note TEXT,
            payload_json TEXT NOT NULL DEFAULT '{}',
            first_run_id TEXT NOT NULL REFERENCES ingestion_runs(id),
            last_run_id TEXT NOT NULL REFERENCES ingestion_runs(id),
            first_collected_at TEXT NOT NULL,
            last_collected_at TEXT NOT NULL,
            UNIQUE(source,feed,external_case_id,person_id,ticker)
        );
        CREATE INDEX IF NOT EXISTS legal_case_candidates_review
            ON legal_case_candidates(review_status,last_collected_at DESC);
        CREATE INDEX IF NOT EXISTS legal_case_candidates_ticker
            ON legal_case_candidates(ticker,review_status,risk_label,filed_at DESC);
        """
    )


def _migration_050_market_session_reports(db: DatabaseConnection) -> None:

    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS market_session_reports (
            id TEXT PRIMARY KEY,
            report_day TEXT NOT NULL,
            report_type TEXT NOT NULL
                CHECK(report_type IN ('pre_market','post_market')),
            source_scan_run_id TEXT NOT NULL,
            comparison_scan_run_id TEXT,
            as_of TEXT NOT NULL,
            headline TEXT NOT NULL,
            summary TEXT NOT NULL,
            metrics_json TEXT NOT NULL DEFAULT '{}',
            leaders_json TEXT NOT NULL DEFAULT '[]',
            turns_json TEXT NOT NULL DEFAULT '[]',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(report_day,report_type)
        );
        CREATE INDEX IF NOT EXISTS market_session_reports_day
            ON market_session_reports(report_day DESC,report_type);
        """
    )


def _migration_051_public_source_policy_gate(db: DatabaseConnection) -> None:
    create_view = (
        "CREATE OR REPLACE VIEW" if db.backend == "postgres" else "CREATE VIEW IF NOT EXISTS"
    )
    db.execute(
        f"""
        {create_view} public_market_events AS
        SELECT events.*
        FROM market_events events
        JOIN ingestion_runs runs ON runs.id=events.last_run_id
        JOIN source_registry registry
          ON registry.source=runs.source AND registry.feed=runs.feed
        WHERE registry.enabled=1
          AND registry.review_status='approved'
          AND registry.display_policy!='internal_review_only'
        """
    )


def _migration_052_security_controls(db: DatabaseConnection) -> None:

    _ensure_column(db, "sessions", "authenticated_at TEXT")
    _ensure_column(db, "users", "registration_invite_hash TEXT")
    db.executescript(
        """
        CREATE INDEX IF NOT EXISTS sessions_user_authenticated
            ON sessions(user_id,authenticated_at DESC);
        CREATE UNIQUE INDEX IF NOT EXISTS users_registration_invite
            ON users(registration_invite_hash)
            WHERE registration_invite_hash IS NOT NULL;
        """
    )


def _migration_053_sports_market_observation_history(db: DatabaseConnection) -> None:

    _ensure_column(db, "sports_odds_snapshots", "source_observed_at TEXT")
    _ensure_column(db, "sports_odds_snapshots", "market_state_hash TEXT")
    _ensure_column(db, "sports_predictions", "input_state_hash TEXT")
    db.execute(
        """
        UPDATE sports_odds_snapshots
        SET source_observed_at=COALESCE(source_observed_at,observed_at),
            market_state_hash=COALESCE(market_state_hash,snapshot_hash)
        WHERE source_observed_at IS NULL OR market_state_hash IS NULL
        """
    )
    db.execute(
        """
        UPDATE sports_predictions SET input_state_hash=input_hash
        WHERE input_state_hash IS NULL
        """
    )
    db.executescript(
        """
        CREATE INDEX IF NOT EXISTS sports_odds_event_source_time
            ON sports_odds_snapshots(event_id,source_observed_at DESC);
        CREATE INDEX IF NOT EXISTS sports_predictions_event_state_time
            ON sports_predictions(event_id,model_version,input_state_hash,observed_at DESC);
        """
    )


def _migration_054_market_report_forecasts(db: DatabaseConnection) -> None:

    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS market_report_forecast_jobs (
            report_id TEXT PRIMARY KEY REFERENCES market_session_reports(id) ON DELETE CASCADE,
            report_day TEXT NOT NULL,
            status TEXT NOT NULL
                CHECK(status IN ('queued','running','complete','expired','failed')),
            attempts INTEGER NOT NULL DEFAULT 0,
            lease_token TEXT,
            lease_until TEXT,
            request_json TEXT NOT NULL,
            response_id TEXT,
            last_error TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS market_report_forecasts (
            report_id TEXT NOT NULL REFERENCES market_session_reports(id) ON DELETE CASCADE,
            ticker TEXT NOT NULL,
            report_day TEXT NOT NULL,
            reference_price REAL,
            reference_at TEXT,
            target_price REAL CHECK(target_price>0),
            direction TEXT NOT NULL CHECK(direction IN ('up','down','pass')),
            reason TEXT NOT NULL,
            model TEXT NOT NULL,
            contract_version TEXT NOT NULL,
            forecast_at TEXT NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('pending','hit','miss','pass','review')),
            close_price REAL,
            close_bar_at TEXT,
            close_source TEXT,
            close_interval TEXT,
            close_collected_at TEXT,
            settled_at TEXT,
            review_reason TEXT,
            PRIMARY KEY(report_id,ticker)
        );
        CREATE INDEX IF NOT EXISTS market_report_forecasts_pending
            ON market_report_forecasts(status,report_day);
        """
    )


def _migration_055_memecoin_quote_history(db: DatabaseConnection) -> None:
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS memecoin_assets (
            coin_id TEXT PRIMARY KEY,
            quote_json TEXT NOT NULL,
            collected_at TEXT NOT NULL,
            run_id TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS memecoin_quote_history (
            coin_id TEXT NOT NULL REFERENCES memecoin_assets(coin_id) ON DELETE CASCADE,
            observed_at TEXT NOT NULL,
            collected_at TEXT NOT NULL,
            price DOUBLE PRECISION NOT NULL CHECK(price>0),
            run_id TEXT NOT NULL,
            features_json TEXT,
            PRIMARY KEY(coin_id,observed_at)
        );
        CREATE INDEX IF NOT EXISTS memecoin_quote_history_time
            ON memecoin_quote_history(observed_at DESC,coin_id);
        """
    )
    legacy = db.execute("SELECT value FROM worker_state WHERE key='memecoins_snapshot'").fetchone()
    if legacy is None:
        return
    try:
        snapshot = json.loads(legacy["value"])
    except (TypeError, ValueError):
        return
    if (
        not isinstance(snapshot, dict)
        or not isinstance(snapshot.get("rows"), list)
        or not snapshot.get("collected_at")
        or not snapshot.get("run_id")
    ):
        return
    for coin in snapshot["rows"][:100]:
        if not isinstance(coin, dict) or not coin.get("id"):
            continue
        db.execute(
            """
            INSERT INTO memecoin_assets(coin_id,quote_json,collected_at,run_id)
            VALUES(?,?,?,?) ON CONFLICT(coin_id) DO NOTHING
            """,
            (
                coin["id"],
                json.dumps(coin),
                snapshot["collected_at"],
                snapshot["run_id"],
            ),
        )


def _migration_056_memecoin_calls(db: DatabaseConnection) -> None:
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS memecoin_calls (
            public_id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            caller_identity_id TEXT NOT NULL REFERENCES caller_identities(id),
            coin_id TEXT NOT NULL,
            symbol TEXT NOT NULL,
            name TEXT NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('active','closed')),
            entry_price DOUBLE PRECISION NOT NULL CHECK(entry_price>0),
            entry_at TEXT NOT NULL,
            entry_evidence TEXT NOT NULL,
            exit_price DOUBLE PRECISION CHECK(exit_price>0),
            exit_at TEXT,
            exit_evidence TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            CHECK((status='active' AND exit_price IS NULL AND exit_at IS NULL
                    AND exit_evidence IS NULL)
                OR (status='closed' AND exit_price IS NOT NULL AND exit_at IS NOT NULL
                    AND exit_evidence IS NOT NULL))
        );
        CREATE UNIQUE INDEX IF NOT EXISTS memecoin_calls_one_active
            ON memecoin_calls(user_id,coin_id) WHERE status='active';
        CREATE INDEX IF NOT EXISTS memecoin_calls_coin_time
            ON memecoin_calls(coin_id,updated_at DESC);
        CREATE INDEX IF NOT EXISTS memecoin_calls_caller_time
            ON memecoin_calls(caller_identity_id,updated_at DESC);
        """
    )


def _migration_057_content_notices(db: DatabaseConnection) -> None:
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS content_notices (
            id TEXT PRIMARY KEY,
            report_id TEXT REFERENCES research_commissions(id) ON DELETE CASCADE,
            comment_id TEXT REFERENCES ticker_comments(id) ON DELETE CASCADE,
            kind TEXT NOT NULL CHECK(kind IN
                ('correction','holdings','compensation','issuer_relationship','sponsorship')),
            text TEXT NOT NULL,
            reason TEXT,
            recorded_by TEXT NOT NULL CHECK(recorded_by IN ('author','operator')),
            dedup_key TEXT NOT NULL,
            created_at TEXT NOT NULL,
            CHECK((report_id IS NOT NULL AND comment_id IS NULL)
                OR (report_id IS NULL AND comment_id IS NOT NULL)),
            CHECK(kind != 'correction' OR (reason IS NOT NULL AND length(reason)>0))
        );
        CREATE INDEX IF NOT EXISTS content_notices_report
            ON content_notices(report_id,created_at,id);
        CREATE INDEX IF NOT EXISTS content_notices_comment
            ON content_notices(comment_id,created_at,id);
        CREATE UNIQUE INDEX IF NOT EXISTS content_notices_author_report
            ON content_notices(report_id,dedup_key) WHERE recorded_by='author';
        CREATE UNIQUE INDEX IF NOT EXISTS content_notices_author_comment
            ON content_notices(comment_id,dedup_key) WHERE recorded_by='author';
        """
    )


def _migration_058_memecoin_chain_evidence(db: DatabaseConnection) -> None:
    db.executescript(
        """
        UPDATE source_registry SET enabled=0
            WHERE feed='memecoins' AND source IN ('coingecko','geckoterminal');
        CREATE TABLE IF NOT EXISTS memecoin_chain_transactions (
            signature TEXT PRIMARY KEY, slot BIGINT NOT NULL, observed_at TEXT NOT NULL,
            evidence_json TEXT NOT NULL, evidence_sha256 TEXT NOT NULL,
            collected_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS memecoin_chain_transactions_time
            ON memecoin_chain_transactions(observed_at,signature);
        CREATE TABLE IF NOT EXISTS memecoin_chain_events (
            event_id TEXT PRIMARY KEY, kind TEXT NOT NULL, token_address TEXT,
            wallet TEXT, pool_address TEXT, observed_at TEXT NOT NULL,
            signature TEXT NOT NULL, evidence_json TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS memecoin_chain_events_token
            ON memecoin_chain_events(token_address,observed_at);
        CREATE INDEX IF NOT EXISTS memecoin_chain_events_wallet
            ON memecoin_chain_events(wallet,observed_at);
        CREATE INDEX IF NOT EXISTS memecoin_chain_events_kind
            ON memecoin_chain_events(kind,observed_at);
        CREATE TABLE IF NOT EXISTS memecoin_chain_cursors (
            stream TEXT PRIMARY KEY, state_json TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS memecoin_chain_gaps (
            stream TEXT NOT NULL, start_time BIGINT NOT NULL, end_time BIGINT NOT NULL,
            reason TEXT NOT NULL, recorded_at TEXT NOT NULL,
            PRIMARY KEY(stream,start_time,end_time)
        );
        CREATE TABLE IF NOT EXISTS memecoin_helius_budget (
            day TEXT PRIMARY KEY, reserved_credits INTEGER NOT NULL,
            request_count INTEGER NOT NULL, updated_at TEXT NOT NULL
        );
        """
    )


def _migration_059_market_report_commentary(db: DatabaseConnection) -> None:

    _ensure_column(db, "market_session_reports", "analysis_json TEXT")
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS market_report_commentary_jobs (
            report_id TEXT PRIMARY KEY REFERENCES market_session_reports(id) ON DELETE CASCADE,
            report_day TEXT NOT NULL,
            report_type TEXT NOT NULL
                CHECK(report_type IN ('pre_market','post_market')),
            status TEXT NOT NULL
                CHECK(status IN ('queued','running','complete','failed')),
            attempts INTEGER NOT NULL DEFAULT 0,
            lease_token TEXT,
            lease_until TEXT,
            request_json TEXT,
            response_id TEXT,
            last_error TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS market_report_commentary_jobs_status
            ON market_report_commentary_jobs(status,created_at);
        CREATE TABLE IF NOT EXISTS market_report_comments (
            report_id TEXT NOT NULL REFERENCES market_session_reports(id) ON DELETE CASCADE,
            voice_id TEXT NOT NULL,
            position INTEGER NOT NULL,
            body TEXT NOT NULL,
            model TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY(report_id,voice_id)
        );
        CREATE INDEX IF NOT EXISTS market_report_comments_order
            ON market_report_comments(report_id,position);
        """
    )


def _migration_060_ticker_quotes(db: DatabaseConnection) -> None:

    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS ticker_quotes (
            ticker TEXT PRIMARY KEY,
            price REAL,
            observed_at TEXT,
            session TEXT,
            previous_close REAL,
            change_pct REAL,
            day_high REAL,
            day_low REAL,
            volume DOUBLE PRECISION,
            source TEXT NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('ok','empty','error')),
            last_error TEXT,
            requested_at TEXT NOT NULL,
            collected_at TEXT
        );
        CREATE INDEX IF NOT EXISTS ticker_quotes_requested
            ON ticker_quotes(requested_at DESC);
        """
    )


def _migration_061_forecast_rounds(db: DatabaseConnection) -> None:

    _ensure_column(db, "market_report_forecast_jobs", "rounds INTEGER NOT NULL DEFAULT 0")
    _ensure_column(db, "market_report_forecasts", "reference_source TEXT")


def _migration_062_telegram_runner_alerts(db: DatabaseConnection) -> None:

    db.execute(
        """
        CREATE TABLE IF NOT EXISTS telegram_alert_state (
            id INTEGER PRIMARY KEY,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS telegram_alert_deliveries (
            ticker TEXT NOT NULL,
            entered_at TEXT NOT NULL,
            status TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            detail TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY(ticker,entered_at)
        )
        """
    )
    db.execute(
        """
        CREATE INDEX IF NOT EXISTS telegram_alert_deliveries_status
            ON telegram_alert_deliveries(status,updated_at DESC)
        """
    )


def _migration_063_telegram_chat(db: DatabaseConnection) -> None:

    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS telegram_updates (
            update_id BIGINT PRIMARY KEY,
            chat_id BIGINT,
            message_id BIGINT,
            payload_json TEXT NOT NULL,
            status TEXT NOT NULL
                CHECK(status IN ('pending','handled','skipped','failed')),
            attempts INTEGER NOT NULL DEFAULT 0,
            last_error TEXT,
            received_at TEXT NOT NULL,
            handled_at TEXT
        );
        CREATE INDEX IF NOT EXISTS telegram_updates_pending
            ON telegram_updates(status,update_id);
        CREATE TABLE IF NOT EXISTS telegram_engagements (
            chat_id BIGINT NOT NULL,
            user_id BIGINT NOT NULL,
            replies_left INTEGER NOT NULL,
            expires_at TEXT NOT NULL,
            muted_until TEXT,
            opened_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY(chat_id,user_id)
        );
        CREATE TABLE IF NOT EXISTS telegram_chat_actions (
            id TEXT PRIMARY KEY,
            chat_id BIGINT NOT NULL,
            message_id BIGINT,
            update_id BIGINT,
            action TEXT NOT NULL CHECK(action IN ('reply','react','hold')),
            detail TEXT,
            acted_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS telegram_chat_actions_recent
            ON telegram_chat_actions(chat_id,acted_at DESC);
        CREATE UNIQUE INDEX IF NOT EXISTS telegram_chat_actions_once
            ON telegram_chat_actions(update_id,action);
        """
    )


def _migration_064_company_sectors(db: DatabaseConnection) -> None:

    _ensure_column(db, "sec_companies", "sic TEXT")
    _ensure_column(db, "sec_companies", "sic_description TEXT")
    _ensure_column(db, "sec_companies", "sector_refreshed_at TEXT")
    db.executescript(
        """
        CREATE INDEX IF NOT EXISTS sec_companies_sector
            ON sec_companies(sic_description,ticker);
        """
    )


def _migration_065_telegram_channel_posts(db: DatabaseConnection) -> None:

    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS telegram_channel_state (
            kind TEXT PRIMARY KEY,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS telegram_channel_posts (
            kind TEXT NOT NULL,
            subject TEXT NOT NULL,
            status TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            detail TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY(kind, subject)
        );
        CREATE INDEX IF NOT EXISTS telegram_channel_posts_status
            ON telegram_channel_posts(kind, status, updated_at DESC);
        """
    )


def _migration_066_market_actors(db: DatabaseConnection) -> None:

    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS market_actors (
            id TEXT PRIMARY KEY,
            kind TEXT NOT NULL CHECK(kind IN ('person','cluster')),
            domain TEXT NOT NULL CHECK(domain IN ('stock','coin')),
            stable_key TEXT NOT NULL UNIQUE,
            user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            display_name TEXT NOT NULL,
            ability_id TEXT NOT NULL,
            avatar_seed TEXT NOT NULL UNIQUE,
            portrait_status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS market_actors_domain
            ON market_actors(domain,updated_at DESC);
        CREATE TABLE IF NOT EXISTS actor_ties (
            id TEXT PRIMARY KEY,
            actor_id TEXT NOT NULL REFERENCES market_actors(id) ON DELETE CASCADE,
            subject_kind TEXT NOT NULL CHECK(subject_kind IN ('stock','coin')),
            subject_key TEXT NOT NULL,
            role TEXT NOT NULL,
            direction TEXT NOT NULL,
            weight REAL,
            as_of TEXT NOT NULL,
            evidence_kind TEXT NOT NULL,
            evidence_id TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE(actor_id,subject_kind,subject_key,role,direction,evidence_kind,evidence_id)
        );
        CREATE INDEX IF NOT EXISTS actor_ties_subject
            ON actor_ties(subject_kind,subject_key,as_of DESC);
        CREATE INDEX IF NOT EXISTS actor_ties_actor
            ON actor_ties(actor_id,as_of DESC);
        CREATE TABLE IF NOT EXISTS actor_cluster_members (
            actor_id TEXT NOT NULL REFERENCES market_actors(id) ON DELETE CASCADE,
            wallet TEXT NOT NULL,
            evidence_kind TEXT NOT NULL,
            evidence_id TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY(actor_id,wallet)
        );
        CREATE INDEX IF NOT EXISTS actor_cluster_members_wallet
            ON actor_cluster_members(wallet);
        CREATE TABLE IF NOT EXISTS market_actor_portraits (
            actor_id TEXT PRIMARY KEY REFERENCES market_actors(id) ON DELETE CASCADE,
            content_type TEXT NOT NULL,
            bytes BLOB NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS market_actor_comments (
            id TEXT PRIMARY KEY,
            actor_id TEXT NOT NULL REFERENCES market_actors(id) ON DELETE CASCADE,
            subject_key TEXT NOT NULL DEFAULT '',
            body TEXT NOT NULL,
            generation_model TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS market_actor_comments_actor
            ON market_actor_comments(actor_id,created_at DESC);
        CREATE INDEX IF NOT EXISTS market_actor_comments_day
            ON market_actor_comments(created_at);
        """
    )


def _migration_068_memecoin_replays(db: DatabaseConnection) -> None:
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS memecoin_replay_cases (
            coin_id TEXT PRIMARY KEY REFERENCES memecoin_assets(coin_id),
            requested_at TEXT NOT NULL, processed_at TEXT, latest_id TEXT,
            lease_token TEXT, lease_until TEXT, last_error TEXT
        );
        CREATE TABLE IF NOT EXISTS memecoin_replays (
            id TEXT PRIMARY KEY,
            coin_id TEXT NOT NULL REFERENCES memecoin_assets(coin_id),
            payload_json TEXT NOT NULL, gif_bytes BLOB NOT NULL,
            gif_sha256 TEXT NOT NULL, created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS memecoin_replays_coin ON memecoin_replays(coin_id,created_at);
        CREATE TABLE IF NOT EXISTS memecoin_replay_posts (
            coin_id TEXT PRIMARY KEY REFERENCES memecoin_assets(coin_id),
            replay_id TEXT REFERENCES memecoin_replays(id), chat_id TEXT NOT NULL,
            status TEXT NOT NULL CHECK(status IN
                ('baseline','pending','sending','sent','retry','uncertain','failed')),
            attempts INTEGER NOT NULL DEFAULT 0, message_id BIGINT,
            retry_at TEXT, last_error TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS memecoin_replay_posts_queue
            ON memecoin_replay_posts(status,created_at);
        INSERT INTO memecoin_replay_cases(coin_id,requested_at)
            SELECT coin_id,collected_at FROM memecoin_assets WHERE 1=1
            ON CONFLICT(coin_id) DO NOTHING;
        INSERT INTO memecoin_replay_posts(coin_id,chat_id,status,created_at,updated_at)
            SELECT coin_id,'','baseline',collected_at,collected_at FROM memecoin_assets WHERE 1=1
            ON CONFLICT(coin_id) DO NOTHING;
        """
    )


def _migration_074_telegram_outbox(db: DatabaseConnection) -> None:
    db.executescript("""
        CREATE TABLE IF NOT EXISTS telegram_outbox (
            id TEXT PRIMARY KEY, chat_id TEXT NOT NULL, text TEXT NOT NULL,
            position INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
            message_id BIGINT, retry_at TEXT, last_error TEXT,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS telegram_outbox_pending
            ON telegram_outbox(chat_id,status,created_at);
        CREATE TABLE IF NOT EXISTS telegram_outbox_items (
            kind TEXT NOT NULL, subject TEXT NOT NULL, ticker TEXT NOT NULL,
            card_json TEXT NOT NULL, outbox_id TEXT REFERENCES telegram_outbox(id),
            PRIMARY KEY(kind,subject)
        );
        CREATE INDEX IF NOT EXISTS telegram_outbox_items_message
            ON telegram_outbox_items(outbox_id);
        CREATE TABLE IF NOT EXISTS telegram_channel_schedule (
            chat_id TEXT PRIMARY KEY, next_at TEXT NOT NULL, budget_day TEXT NOT NULL,
            used INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS telegram_ticker_schedule (
            chat_id TEXT NOT NULL, ticker TEXT NOT NULL, next_at TEXT NOT NULL,
            PRIMARY KEY(chat_id,ticker)
        );
        CREATE TABLE IF NOT EXISTS telegram_sec_seen (accession TEXT PRIMARY KEY);
        INSERT INTO telegram_sec_seen(accession) SELECT accession FROM sec_filings WHERE 1=1
            ON CONFLICT(accession) DO NOTHING;
    """)
    _ensure_column(db, "memecoin_replay_posts", "caption_text TEXT")


@dataclass(frozen=True, slots=True)
class Migration:
    version: int
    name: str
    apply: Callable[[DatabaseConnection], None]


def _migration_067_coin_evidence_pruning(db: DatabaseConnection) -> None:
    db.executescript(
        """
        CREATE INDEX IF NOT EXISTS memecoin_chain_events_signature
            ON memecoin_chain_events(signature);
        CREATE INDEX IF NOT EXISTS memecoin_chain_events_time
            ON memecoin_chain_events(observed_at,event_id);
        CREATE INDEX IF NOT EXISTS memecoin_chain_gaps_time
            ON memecoin_chain_gaps(recorded_at);
        """
    )


def _migration_069_stock_map_evidence(db: DatabaseConnection) -> None:
    _ensure_column(db, "sec_filings", "evidence_json TEXT")
    db.execute(
        "CREATE INDEX IF NOT EXISTS sec_filings_ticker_history "
        "ON sec_filings(ticker,filed_at DESC,accession DESC)"
    )


def _migration_070_story_and_identity(db: DatabaseConnection) -> None:
    """Persistent story identity (#245) and participant identity claims (#248).

    Opaque IDs stay fixed while names, portraits, membership and labels change
    around them. Claims keep the period they describe separate from when RATi
    learned them; an unknown start date stays unknown.
    """

    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS participant_entities (
            id TEXT PRIMARY KEY,
            kind TEXT NOT NULL CHECK(kind IN ('person','organization','provisional_group')),
            status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','merged','archived')),
            revision INTEGER NOT NULL DEFAULT 1,
            dedupe_key TEXT UNIQUE,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS participant_entities_kind
            ON participant_entities(kind,updated_at DESC);

        CREATE TABLE IF NOT EXISTS participant_references (
            id TEXT PRIMARY KEY,
            entity_id TEXT NOT NULL REFERENCES participant_entities(id) ON DELETE CASCADE,
            kind TEXT NOT NULL CHECK(kind IN
                ('name','wallet','filing','league','tag','legacy_actor')),
            value TEXT NOT NULL,
            chain TEXT,
            network TEXT,
            issuing_system TEXT,
            observed_from TEXT,
            observed_until TEXT,
            learned_at TEXT NOT NULL,
            source_kind TEXT,
            source_id TEXT,
            review_status TEXT NOT NULL DEFAULT 'unreviewed'
                CHECK(review_status IN ('unreviewed','reviewed','disputed')),
            UNIQUE(id,entity_id,kind,value,chain,issuing_system)
        );
        CREATE INDEX IF NOT EXISTS participant_references_entity
            ON participant_references(entity_id,kind);
        CREATE INDEX IF NOT EXISTS participant_references_value
            ON participant_references(kind,value);

        CREATE TABLE IF NOT EXISTS participant_claims (
            id TEXT PRIMARY KEY,
            subject_entity_id TEXT NOT NULL REFERENCES participant_entities(id) ON DELETE CASCADE,
            relationship TEXT NOT NULL CHECK(relationship IN (
                'same_participant','shared_operator','control','ownership',
                'custody','funding','employment','sponsorship')),
            object_entity_id TEXT REFERENCES participant_entities(id) ON DELETE CASCADE,
            object_reference_id TEXT REFERENCES participant_references(id) ON DELETE SET NULL,
            state TEXT NOT NULL DEFAULT 'proposed'
                CHECK(state IN ('proposed','accepted','disputed','retracted')),
            valid_from TEXT,
            valid_until TEXT,
            learned_at TEXT NOT NULL,
            evidence_kind TEXT,
            evidence_id TEXT,
            origin TEXT,
            policy_version TEXT NOT NULL DEFAULT 'identity-claims-v1',
            review_note TEXT,
            supersedes_claim_id TEXT REFERENCES participant_claims(id),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            CHECK(state IN ('accepted','disputed','retracted')
                OR object_entity_id IS NOT NULL OR object_reference_id IS NOT NULL)
        );
        CREATE INDEX IF NOT EXISTS participant_claims_subject
            ON participant_claims(subject_entity_id,state);
        CREATE INDEX IF NOT EXISTS participant_claims_object
            ON participant_claims(object_entity_id,state);

        CREATE TABLE IF NOT EXISTS identity_resolution_events (
            id TEXT PRIMARY KEY,
            kind TEXT NOT NULL CHECK(kind IN ('group','split','combined_avatar')),
            result_entity_id TEXT REFERENCES participant_entities(id) ON DELETE SET NULL,
            status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','superseded')),
            note TEXT,
            created_at TEXT NOT NULL,
            learned_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS identity_resolution_events_result
            ON identity_resolution_events(result_entity_id,status);

        CREATE TABLE IF NOT EXISTS identity_resolution_members (
            resolution_id TEXT NOT NULL REFERENCES identity_resolution_events(id) ON DELETE CASCADE,
            entity_id TEXT NOT NULL REFERENCES participant_entities(id),
            role TEXT NOT NULL CHECK(role IN ('parent','current')),
            PRIMARY KEY(resolution_id,entity_id)
        );
        CREATE INDEX IF NOT EXISTS identity_resolution_members_entity
            ON identity_resolution_members(entity_id);

        CREATE TABLE IF NOT EXISTS ticker_stories (
            id TEXT PRIMARY KEY,
            market TEXT NOT NULL CHECK(market IN ('stocks','memecoins','sports')),
            subject_kind TEXT NOT NULL CHECK(subject_kind IN ('ticker','coin','game')),
            subject_key TEXT NOT NULL,
            story_key TEXT NOT NULL UNIQUE,
            question TEXT NOT NULL,
            opened_at TEXT NOT NULL,
            opening_reference_kind TEXT,
            opening_reference_id TEXT,
            revisit_trigger TEXT,
            next_review_at TEXT,
            status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','resolved')),
            outcome TEXT,
            resolved_at TEXT,
            current_version INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            CHECK((status='open' AND outcome IS NULL AND resolved_at IS NULL)
                OR (status='resolved' AND outcome IS NOT NULL AND resolved_at IS NOT NULL))
        );
        CREATE INDEX IF NOT EXISTS ticker_stories_subject
            ON ticker_stories(market,subject_key,status,updated_at DESC);

        CREATE TABLE IF NOT EXISTS ticker_story_updates (
            id TEXT PRIMARY KEY,
            story_id TEXT NOT NULL REFERENCES ticker_stories(id) ON DELETE CASCADE,
            version INTEGER NOT NULL,
            kind TEXT NOT NULL CHECK(kind IN
                ('report','fact','correction','reveal','review','close')),
            note TEXT,
            reference_kind TEXT,
            reference_id TEXT,
            correction_of_update_id TEXT REFERENCES ticker_story_updates(id),
            applies_from TEXT,
            created_at TEXT NOT NULL,
            UNIQUE(story_id,version)
        );
        CREATE INDEX IF NOT EXISTS ticker_story_updates_story
            ON ticker_story_updates(story_id,version DESC);

        CREATE TABLE IF NOT EXISTS ticker_story_links (
            story_id TEXT NOT NULL REFERENCES ticker_stories(id) ON DELETE CASCADE,
            link_kind TEXT NOT NULL CHECK(link_kind IN ('call','follow')),
            link_id TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY(story_id,link_kind,link_id)
        );
        CREATE INDEX IF NOT EXISTS ticker_story_links_link
            ON ticker_story_links(link_kind,link_id);
        """
    )
    _ensure_column(db, "market_actors", "entity_id TEXT REFERENCES participant_entities(id)")
    db.execute("CREATE INDEX IF NOT EXISTS market_actors_entity ON market_actors(entity_id)")
    _ensure_column(db, "research_commissions", "identity_revision INTEGER")
    _backfill_participant_identity(db)


def _backfill_participant_identity(db: DatabaseConnection) -> None:
    """Give every existing market actor an entity and its observed references.

    Deterministic IDs keep this idempotent across restarts, and existing
    handles, avatars and deep links stay exactly where they are: the entity
    layer attaches to `market_actors` without replacing it.
    """

    from runner_web.identity import link_market_actors

    link_market_actors(db)


def _migration_071_typed_research_subjects(db: DatabaseConnection) -> None:
    _ensure_column(db, "research_commissions", "subject_type TEXT NOT NULL DEFAULT 'stock'")
    _ensure_column(db, "research_commissions", "subject_id TEXT")
    db.execute("UPDATE research_commissions SET subject_id=ticker WHERE subject_id IS NULL")
    db.execute(
        "CREATE INDEX IF NOT EXISTS research_commissions_subject "
        "ON research_commissions(subject_type,subject_id,report_day)"
    )


def _migration_072_client_errors(db: DatabaseConnection) -> None:
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS client_errors (
            id TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            message TEXT NOT NULL,
            source TEXT,
            line INTEGER,
            column_number INTEGER,
            stack TEXT,
            page_url TEXT NOT NULL,
            user_agent TEXT,
            release TEXT,
            client_ip_hash TEXT,
            seen_count INTEGER NOT NULL DEFAULT 1,
            first_seen_at TEXT NOT NULL,
            seen_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS client_errors_seen
            ON client_errors(seen_at DESC);
        """
    )


def _migration_073_market_event_time_index(db: DatabaseConnection) -> None:
    """The public_market_events view filters and orders by event_at with no
    usable index, which made every pulse scoring build scan the table."""

    db.executescript(
        """
        CREATE INDEX IF NOT EXISTS market_events_event_time
            ON market_events(event_at DESC,last_collected_at DESC);
        """
    )


def _migration_075_price_gap_forecasts(db: DatabaseConnection) -> None:
    """The \"fill in this gap\" dataset: projected price between bars, then scored.

    One row per (ticker, model, anchor). The prediction is written once and never
    rewritten; when the missing bars arrive the row is resolved with the actual
    path and its error, so the pair can train the gap model later.
    """

    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS price_gap_forecasts (
            ticker TEXT NOT NULL,
            model_version TEXT NOT NULL,
            anchor_time TEXT NOT NULL,
            anchor_kind TEXT NOT NULL CHECK(anchor_kind IN ('bar','quote')),
            anchor_price REAL NOT NULL,
            session TEXT NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('live','lagging','stale')),
            latency_seconds INTEGER NOT NULL,
            step_minutes INTEGER NOT NULL,
            horizon_minutes INTEGER NOT NULL,
            predicted_path_json TEXT NOT NULL,
            band_json TEXT NOT NULL,
            features_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            resolved_at TEXT,
            actual_path_json TEXT,
            abs_error REAL,
            pct_error REAL,
            max_pct_error REAL,
            covered INTEGER,
            PRIMARY KEY(ticker,model_version,anchor_time)
        );
        CREATE INDEX IF NOT EXISTS price_gap_forecasts_open
            ON price_gap_forecasts(resolved_at,anchor_time);
        CREATE INDEX IF NOT EXISTS price_gap_forecasts_ticker
            ON price_gap_forecasts(ticker,anchor_time DESC);
        """
    )


def _migration_076_price_gap_market_open(db: DatabaseConnection) -> None:
    """Record whether a gap happened while the market was open.

    Bars legitimately stop over a weekend, and those long flat stretches are the
    most useful gap examples. The stored state stays about bar lateness; this
    column carries the honest \"market closed\" wording.
    """

    _ensure_column(db, "price_gap_forecasts", "market_open INTEGER NOT NULL DEFAULT 1")


def _migration_077_gap_ranker_models(db: DatabaseConnection) -> None:
    """The tiny next-bar ranker behind the dashed gap line.

    A model is only promoted to active when it beats always guessing the commoner
    direction on held-out bars; otherwise it is kept as a shadow and the line
    stays flat.
    """

    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS gap_ranker_models (
            id TEXT PRIMARY KEY,
            feature_schema_version TEXT NOT NULL,
            model_kind TEXT NOT NULL,
            weights_json TEXT NOT NULL,
            metrics_json TEXT NOT NULL,
            training_start TEXT NOT NULL,
            training_end TEXT NOT NULL,
            training_rows INTEGER NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('shadow','active','retired')),
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS gap_ranker_models_status
            ON gap_ranker_models(status,created_at DESC);
        """
    )


def _migration_078_label_resolution(db: DatabaseConnection) -> None:
    """Say whether an outcome was resolved or ambiguous, and which contract it used.

    A bar that touches both barriers is labelled conservatively; until now that
    ambiguity was not carried into training, so a coin flip was learned as a
    fact. Predictions also record the barrier contract they were made under, so
    changing the barriers later is a new version rather than a reinterpretation.
    """

    _ensure_column(db, "scan_outcomes", "barrier_resolution TEXT")
    _ensure_column(db, "ranker_training_examples", "barrier_resolution TEXT")
    _ensure_column(db, "ranker_predictions", "label_contract TEXT")


def _migration_079_outcome_retries(db: DatabaseConnection) -> None:
    """Retry bookkeeping, so one unpriceable row cannot hold the whole queue.

    The collector used to re-select the oldest unresolved rows every cycle and
    skip the ones whose prices were still missing, so those rows kept their place
    at the head of the batch while newer observations waited behind them.
    """

    _ensure_column(db, "scan_outcomes", "attempts INTEGER NOT NULL DEFAULT 0")
    _ensure_column(db, "scan_outcomes", "next_attempt_at TEXT")
    _ensure_column(db, "scan_outcomes", "last_attempt_at TEXT")


def _migration_080_gam_ranker_models(db: DatabaseConnection) -> None:
    """The additive (GAM) challenger: integer tables, its losses, and its status.

    Promoted only when it beats the incumbent logistic model on the same held-out
    groups, so the artifact and the comparison are stored together.
    """

    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS gam_ranker_models (
            id TEXT PRIMARY KEY,
            feature_schema_version TEXT NOT NULL,
            model_kind TEXT NOT NULL,
            artifact_json TEXT NOT NULL,
            metrics_json TEXT NOT NULL,
            training_rows INTEGER NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('shadow','active','retired')),
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS gam_ranker_models_status
            ON gam_ranker_models(status,created_at DESC);
        """
    )


def _migration_081_tree_ranker_models(db: DatabaseConnection) -> None:
    """The integer tree ensemble: exported tables, its losses, and its status.

    Promoted only when it beats the incumbent on the same held-out groups, so the
    artifact and the comparison that justified serving it are stored together.
    """

    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS tree_ranker_models (
            id TEXT PRIMARY KEY,
            feature_schema_version TEXT NOT NULL,
            model_kind TEXT NOT NULL,
            artifact_json TEXT NOT NULL,
            metrics_json TEXT NOT NULL,
            training_rows INTEGER NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('shadow','active','retired')),
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS tree_ranker_models_status
            ON tree_ranker_models(status,created_at DESC);
        """
    )


def _migration_082_scoring_integrity(db: DatabaseConnection) -> None:
    """Repair known legacy ambiguity/zero-fill errors without inventing outcomes."""

    db.executescript(
        """
        UPDATE scan_outcomes SET barrier_resolution='ambiguous'
        WHERE barrier_ambiguous=1;
        UPDATE ranker_training_examples SET barrier_resolution='ambiguous'
        WHERE EXISTS (
            SELECT 1 FROM scan_outcomes o
            WHERE o.snapshot_id=ranker_training_examples.snapshot_id
              AND (o.barrier_ambiguous=1 OR o.barrier_resolution='ambiguous')
        );
        UPDATE ranker_training_examples SET outcome_return_bp=NULL
        WHERE EXISTS (
            SELECT 1 FROM scan_outcomes o
            WHERE o.snapshot_id=ranker_training_examples.snapshot_id AND o.return_60m_pct IS NULL
        );
        UPDATE ranker_training_examples SET barrier_resolution='unverified_legacy'
        WHERE training_origin='historical_replay' AND barrier_resolution IS NULL;
        """
    )


def _migration_084_report_spotlight(db: DatabaseConnection) -> None:
    _ensure_column(db, "market_session_reports", "spotlight_json TEXT")


def _migration_098_report_sources(db: DatabaseConnection) -> None:
    _ensure_column(db, "market_session_reports", "sources_json TEXT")
    _ensure_column(db, "market_session_reports", "version_token TEXT")


def _migration_085_attention_shadow(db: DatabaseConnection) -> None:
    # Independent receipts survive ordinary scan and market-bar pruning.
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS attention_trial_runs(
            id TEXT PRIMARY KEY, scan_run_id TEXT NOT NULL UNIQUE,
            model_id TEXT NOT NULL, model_sha256 TEXT NOT NULL,
            policy TEXT NOT NULL, contract_json TEXT NOT NULL,
            evidence_as_of TEXT NOT NULL, saved_at TEXT, day TEXT NOT NULL,
            entry_at TEXT, end_at TEXT, deadline_at TEXT,
            status TEXT NOT NULL, expected_rows INTEGER NOT NULL,
            build_sha TEXT NOT NULL, error TEXT
        );
        CREATE INDEX IF NOT EXISTS attention_trial_run_status
            ON attention_trial_runs(status,day);
        CREATE TABLE IF NOT EXISTS attention_trial_predictions(
            run_id TEXT NOT NULL, ticker TEXT NOT NULL, snapshot_id TEXT NOT NULL,
            inputs_json TEXT NOT NULL, vector_json TEXT NOT NULL, evidence_json TEXT NOT NULL,
            reason TEXT NOT NULL, probability REAL, baseline_market REAL NOT NULL,
            candidate_market REAL NOT NULL, baseline_score REAL NOT NULL,
            candidate_score REAL NOT NULL, baseline_rank INTEGER NOT NULL,
            candidate_rank INTEGER NOT NULL, baseline_market_rank INTEGER NOT NULL,
            candidate_market_rank INTEGER NOT NULL, urgent INTEGER NOT NULL,
            outcome_status TEXT NOT NULL, target INTEGER, outcome_json TEXT,
            next_attempt_at TEXT, attempts INTEGER NOT NULL DEFAULT 0,
            last_attempt_at TEXT, last_error TEXT,
            PRIMARY KEY(run_id,ticker)
        );
        CREATE INDEX IF NOT EXISTS attention_trial_pending
            ON attention_trial_predictions(outcome_status,next_attempt_at,ticker);
        CREATE TABLE IF NOT EXISTS attention_trial_bars(
            ticker TEXT NOT NULL, bar_time TEXT NOT NULL, sha256 TEXT NOT NULL,
            observed_at TEXT NOT NULL, payload_json TEXT NOT NULL,
            PRIMARY KEY(ticker,bar_time,sha256)
        );
        """
    )


def _migration_086_sports_opinion_factors(db: DatabaseConnection) -> None:
    _ensure_column(db, "sports_predictions", "factors_json TEXT NOT NULL DEFAULT '{}'")


def _migration_087_sports_prediction_market_snapshots(db: DatabaseConnection) -> None:
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS sports_prediction_market_snapshots (
            id TEXT PRIMARY KEY,
            event_id TEXT NOT NULL REFERENCES sports_events(id) ON DELETE CASCADE,
            source TEXT NOT NULL CHECK(source IN ('kalshi','polymarket')),
            source_event_id TEXT NOT NULL,
            source_market_id TEXT NOT NULL,
            away_probability REAL NOT NULL CHECK(away_probability BETWEEN 0 AND 1),
            home_probability REAL NOT NULL CHECK(home_probability BETWEEN 0 AND 1),
            source_updated_at TEXT NOT NULL,
            source_url TEXT NOT NULL,
            price_basis TEXT NOT NULL,
            observed_at TEXT NOT NULL,
            quote_hash TEXT NOT NULL,
            UNIQUE(event_id,source,quote_hash)
        );
        CREATE INDEX IF NOT EXISTS sports_prediction_market_event_time
            ON sports_prediction_market_snapshots(event_id,source,observed_at DESC);
        CREATE TABLE IF NOT EXISTS sports_team_game_stats (
            event_id TEXT NOT NULL REFERENCES sports_events(id) ON DELETE CASCADE,
            side TEXT NOT NULL CHECK(side IN ('away','home')),
            stats_json TEXT NOT NULL,
            observed_at TEXT NOT NULL,
            PRIMARY KEY(event_id,side)
        );
        """
    )


def _migration_089_prediction_tickers(db: DatabaseConnection) -> None:
    _ensure_column(
        db, "sports_prediction_market_snapshots", "quality TEXT NOT NULL DEFAULT 'legacy'"
    )
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS sports_golf_analysis (
            event_id TEXT NOT NULL REFERENCES sports_golf_events(id) ON DELETE CASCADE,
            input_hash TEXT NOT NULL,
            captured_at TEXT NOT NULL,
            snapshot_json TEXT NOT NULL,
            PRIMARY KEY(event_id,input_hash)
        );
        CREATE INDEX IF NOT EXISTS sports_golf_analysis_time
            ON sports_golf_analysis(event_id,captured_at DESC);
        CREATE TABLE IF NOT EXISTS prediction_contract_quotes (
            event_id TEXT NOT NULL,
            contract_key TEXT NOT NULL,
            outcome_key TEXT NOT NULL,
            source TEXT NOT NULL,
            observed_at TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            PRIMARY KEY(event_id,contract_key,outcome_key,source,observed_at)
        );
        CREATE INDEX IF NOT EXISTS prediction_contract_event_time
            ON prediction_contract_quotes(event_id,observed_at DESC);
        """
    )


def _migration_090_sports_market_activity(db: DatabaseConnection) -> None:
    _ensure_column(
        db, "sports_prediction_market_snapshots", "metadata_json TEXT NOT NULL DEFAULT '{}'"
    )


def _migration_091_memecoin_call_orders(db: DatabaseConnection) -> None:
    """Staked memecoin Calls that fill at the next quote.

    A request becomes an order; the first quote observed after it fills the
    order. Entry and exit can no longer use a quote the caller has already
    seen move.
    """

    _ensure_column(db, "memecoin_calls", "stake INTEGER NOT NULL DEFAULT 0")
    _ensure_column(db, "memecoin_calls", "settled_flash INTEGER")
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS memecoin_call_orders (
            order_id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            caller_identity_id TEXT NOT NULL REFERENCES caller_identities(id),
            coin_id TEXT NOT NULL,
            kind TEXT NOT NULL CHECK(kind IN ('open','close')),
            call_public_id TEXT,
            stake INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL CHECK(status IN ('pending','filled','cancelled')),
            requested_at TEXT NOT NULL,
            resolved_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE UNIQUE INDEX IF NOT EXISTS memecoin_call_orders_one_pending
            ON memecoin_call_orders(user_id,coin_id) WHERE status='pending';
        CREATE INDEX IF NOT EXISTS memecoin_call_orders_pending
            ON memecoin_call_orders(status,requested_at);
        """
    )


def _migration_092_memecoin_early_features(db: DatabaseConnection) -> None:
    """Each saved quote keeps the features its early reading used.

    Tested later against what the coin did next, they show which signals come
    before a run and which before a rug.
    """

    _ensure_column(db, "memecoin_quote_history", "features_json TEXT")


def _migration_093_filing_items(db: DatabaseConnection) -> None:
    """8-K item numbers from the EDGAR feed, so a delisting notice (3.01) is seen."""

    _ensure_column(db, "sec_filings", "items TEXT NOT NULL DEFAULT ''")


def _migration_094_trust_access_requests(db: DatabaseConnection) -> None:
    """Requests to read the private RATi Rules, from checked GitHub accounts."""

    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS trust_access_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            github_login TEXT NOT NULL,
            github_id BIGINT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL CHECK(status IN ('pending','granted','declined')),
            checks_json TEXT NOT NULL DEFAULT '{}',
            ip_hash TEXT NOT NULL DEFAULT '',
            requested_at TEXT NOT NULL,
            decided_at TEXT
        );
        CREATE INDEX IF NOT EXISTS trust_access_requests_account
            ON trust_access_requests(github_id,status);
        """
    )


def _migration_096_dash_turn_mutations(db: DatabaseConnection) -> None:
    """What Dash already did for one Telegram update, so a retried turn does not repeat it."""

    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS dash_turn_mutations (
            update_id BIGINT NOT NULL,
            tool TEXT NOT NULL,
            ticker TEXT NOT NULL,
            result_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY(update_id,tool,ticker)
        );
        """
    )


def _migration_097_dash_decisions(db: DatabaseConnection) -> None:
    """Each decision-model answer for Dash, so its thresholds can be tuned later."""

    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS dash_decisions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            update_id BIGINT,
            kind TEXT NOT NULL,
            source TEXT NOT NULL,
            action TEXT,
            answers_json TEXT,
            plan_json TEXT,
            model TEXT,
            cost REAL,
            error TEXT,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS dash_decisions_recent
            ON dash_decisions(kind,created_at DESC);
        CREATE INDEX IF NOT EXISTS dash_decisions_update
            ON dash_decisions(update_id);
        """
    )


def _migration_095_ratification_records(db: DatabaseConnection) -> None:
    """Each change in a Ratified result, with the rules version and the facts used."""

    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS ratification_records (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            market TEXT NOT NULL,
            subject TEXT NOT NULL,
            rules_version TEXT NOT NULL,
            rules_digest TEXT NOT NULL,
            ratified INTEGER NOT NULL,
            met INTEGER NOT NULL,
            total INTEGER NOT NULL,
            result_json TEXT NOT NULL,
            facts_json TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS ratification_records_subject
            ON ratification_records(market,subject,recorded_at);
        CREATE TABLE IF NOT EXISTS ratification_latest (
            market TEXT NOT NULL,
            subject TEXT NOT NULL,
            fingerprint TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            PRIMARY KEY (market,subject)
        );
        """
    )


def _migration_099_transition_alerts(db: DatabaseConnection) -> None:
    """The last tag per name, and the state changes waiting to be told."""

    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS transition_state (
            market TEXT NOT NULL,
            subject TEXT NOT NULL,
            tag TEXT NOT NULL,
            ratified INTEGER,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (market,subject)
        );
        CREATE TABLE IF NOT EXISTS transition_events (
            key TEXT PRIMARY KEY,
            market TEXT NOT NULL,
            subject TEXT NOT NULL,
            event TEXT NOT NULL,
            score REAL NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            payload_json TEXT NOT NULL,
            day TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS transition_events_pending
            ON transition_events(status,market,day);
        """
    )


def _migration_100_onchain_wallet_snapshots(db: DatabaseConnection) -> None:
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS onchain_wallet_snapshots (
            address TEXT PRIMARY KEY,
            payload_json TEXT,
            error TEXT,
            refresh_after TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        """
    )


def _migration_101_wallet_backfills(db: DatabaseConnection) -> None:
    _ensure_column(db, "memecoin_helius_budget", "wallet_credits INTEGER NOT NULL DEFAULT 0")
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS onchain_wallet_backfills (
            address TEXT PRIMARY KEY,
            state_json TEXT NOT NULL DEFAULT '{}',
            next_read_at TEXT NOT NULL,
            lease_until TEXT NOT NULL,
            lease_token TEXT,
            error TEXT,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS onchain_wallet_backfills_due
            ON onchain_wallet_backfills(next_read_at,lease_until);
        """
    )


def _migration_102_token_discoveries(db: DatabaseConnection) -> None:
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS token_discoveries (
            mint TEXT PRIMARY KEY,
            status TEXT NOT NULL CHECK(status IN ('review','tracked','rejected')),
            first_seen_at TEXT NOT NULL,
            admitted_at TEXT,
            watch_read_at TEXT,
            checked_at TEXT,
            result_json TEXT,
            receipt_json TEXT,
            fingerprint TEXT,
            submitter_id TEXT REFERENCES users(id) ON DELETE SET NULL,
            claimed_at TEXT,
            reward_eligible INTEGER NOT NULL DEFAULT 0,
            reward_amount INTEGER NOT NULL DEFAULT 0 CHECK(reward_amount>=0),
            rewarded_at TEXT,
            rejection_index INTEGER
        );
        CREATE INDEX IF NOT EXISTS token_discoveries_watch ON token_discoveries(status,checked_at);
        CREATE INDEX IF NOT EXISTS token_discoveries_submitter
            ON token_discoveries(submitter_id,claimed_at);
        CREATE TABLE IF NOT EXISTS token_rejections (
            leaf_index INTEGER PRIMARY KEY,
            mint TEXT NOT NULL,
            leaf_json TEXT NOT NULL,
            evidence_json TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS token_rejections_mint ON token_rejections(mint,leaf_index);
        CREATE TABLE IF NOT EXISTS token_rejection_nodes (
            height INTEGER NOT NULL,
            node_index INTEGER NOT NULL,
            hash TEXT NOT NULL,
            PRIMARY KEY(height,node_index)
        );
        CREATE TABLE IF NOT EXISTS token_rejection_roots (
            tree_size INTEGER PRIMARY KEY,
            root_hash TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        );
        """
    )


def _migration_103_replay_objects(db: DatabaseConnection) -> None:
    _ensure_column(db, "memecoin_replays", "gif_object_key TEXT")
    _ensure_column(db, "ingestion_runs", "details_pruned_at TEXT")
    db.executescript(
        """
        CREATE INDEX IF NOT EXISTS replay_gifs_pending ON memecoin_replays(id)
            WHERE gif_object_key IS NULL;
        CREATE INDEX IF NOT EXISTS ingestion_runs_started ON ingestion_runs(started_at,id);
        CREATE INDEX IF NOT EXISTS ingestion_details_pending ON ingestion_runs(started_at,id)
            WHERE details_pruned_at IS NULL;
        """
    )


def _migration_104_api_credits(db: DatabaseConnection) -> None:
    db.executescript("""
        CREATE TABLE api_accounts (
            user_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            paid_credits INTEGER NOT NULL DEFAULT 0 CHECK(paid_credits>=0),
            month TEXT NOT NULL, day TEXT NOT NULL,
            free_month_used INTEGER NOT NULL DEFAULT 0 CHECK(free_month_used BETWEEN 0 AND 1000),
            free_day_used INTEGER NOT NULL DEFAULT 0 CHECK(free_day_used BETWEEN 0 AND 100)
        );
        CREATE TABLE api_keys (
            id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            name TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE,
            created_at TEXT NOT NULL, revoked_at TEXT
        );
        CREATE INDEX api_keys_user ON api_keys(user_id);
        CREATE TABLE api_requests (
            id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            fingerprint TEXT NOT NULL, operation TEXT NOT NULL, parameters TEXT NOT NULL,
            status TEXT NOT NULL, free_cost INTEGER NOT NULL, paid_cost INTEGER NOT NULL,
            month TEXT NOT NULL, day TEXT NOT NULL, result_json TEXT, error TEXT,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE INDEX api_requests_user ON api_requests(user_id,status);
        CREATE INDEX api_requests_queue ON api_requests(status,updated_at);
        CREATE TABLE api_topups (
            id TEXT PRIMARY KEY, user_id TEXT REFERENCES users(id) ON DELETE SET NULL,
            request_key TEXT NOT NULL, dollars INTEGER NOT NULL, credits INTEGER NOT NULL,
            requirements TEXT NOT NULL, resource TEXT NOT NULL, status TEXT NOT NULL,
            proof_hash TEXT UNIQUE, proof_json TEXT, settlement_json TEXT,
            network TEXT, transaction_id TEXT, lease_until TEXT NOT NULL,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            UNIQUE(user_id,request_key), UNIQUE(network,transaction_id)
        );
        CREATE INDEX api_topups_user ON api_topups(user_id,created_at);
        CREATE TABLE api_payment_claims (
            id TEXT PRIMARY KEY, order_id TEXT NOT NULL REFERENCES api_topups(id) ON DELETE CASCADE
        );
        CREATE TABLE api_job_guard (id INTEGER PRIMARY KEY);
        INSERT INTO api_job_guard(id) VALUES(1);
        CREATE TABLE api_provider_budget (day TEXT PRIMARY KEY, credits INTEGER NOT NULL);
    """)


def _migration_105_dash_research_jobs(db: DatabaseConnection) -> None:
    db.executescript("""
        CREATE TABLE dash_research_jobs (
            id TEXT PRIMARY KEY, scope TEXT NOT NULL, kind TEXT NOT NULL,
            status TEXT NOT NULL, state_json TEXT NOT NULL DEFAULT '{}',
            result_json TEXT NOT NULL DEFAULT '{}', attempts INTEGER NOT NULL DEFAULT 0,
            next_at TEXT NOT NULL DEFAULT '', lease_token TEXT NOT NULL DEFAULT '',
            lease_until TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX dash_research_jobs_scope ON dash_research_jobs(scope,kind,status);
        CREATE UNIQUE INDEX dash_research_one_desk ON dash_research_jobs(scope)
            WHERE kind='desk' AND status='pending';
    """)


def _migration_107_quote_reference_basis(db: DatabaseConnection) -> None:
    _ensure_column(db, "ticker_quotes", "previous_close_basis TEXT")


def _migration_108_sec_filing_previews(db: DatabaseConnection) -> None:
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS sec_filing_previews (
            accession TEXT PRIMARY KEY REFERENCES sec_filings(accession) ON DELETE CASCADE,
            source_url TEXT NOT NULL,
            content_hash TEXT NOT NULL,
            headline TEXT NOT NULL,
            passages_json TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    db.execute(
        "UPDATE worker_state SET updated_at=? WHERE key>=? AND key<?",
        (datetime.now(UTC).isoformat(), "dash_sec_document:", "dash_sec_document:~"),
    )


def _migration_109_release_sec_filing_queue(db: DatabaseConnection) -> None:
    db.execute(
        "UPDATE worker_state SET updated_at=? WHERE key LIKE ? ESCAPE '!'",
        (datetime.now(UTC).isoformat(), "dash!_sec!_document:%"),
    )


def _migration_110_dash_sports_decision_receipts(db: DatabaseConnection) -> None:
    _ensure_column(db, "sports_predictions", "decision_receipt_json TEXT")


def _migration_111_dash_story_pilot(db: DatabaseConnection) -> None:
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS dash_filing_windows (
            accession TEXT PRIMARY KEY REFERENCES sec_filings(accession) ON DELETE CASCADE,
            accepted_at TEXT NOT NULL,
            comparison_json TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS dash_filing_windows_accepted ON dash_filing_windows(accepted_at);
        CREATE TABLE IF NOT EXISTS dash_story_pilot (
            session_date TEXT PRIMARY KEY,
            story_kind TEXT NOT NULL,
            draft_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            review_at TEXT NOT NULL,
            reviewed_at TEXT,
            review_json TEXT,
            feedback_json TEXT,
            story_key TEXT UNIQUE
        );
        """
    )


def _migration_112_shared_stock_coverage(db: DatabaseConnection) -> None:
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS stock_coverage (
            ticker TEXT PRIMARY KEY,
            status TEXT NOT NULL CHECK(status IN ('pending','covered','unavailable','not_listed')),
            name TEXT,
            exchange TEXT,
            source TEXT,
            source_url TEXT,
            requested_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            next_lookup_at TEXT NOT NULL,
            last_quote_attempt_at TEXT,
            next_quote_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS stock_coverage_due
            ON stock_coverage(status,next_lookup_at,ticker);
        CREATE INDEX IF NOT EXISTS stock_coverage_quote_due
            ON stock_coverage(status,next_quote_at,ticker);
        CREATE INDEX IF NOT EXISTS stock_coverage_recent
            ON stock_coverage(status,requested_at DESC,ticker);
        """
    )


def _migration_113_quote_basis_and_shared_assessments(db: DatabaseConnection) -> None:
    _ensure_column(db, "ticker_quotes", "previous_close_as_of TEXT")
    _ensure_column(db, "ticker_quotes", "previous_close_status TEXT")
    _ensure_column(db, "stock_coverage", "assessment_json TEXT")
    _ensure_column(db, "stock_coverage", "next_assessment_at TEXT")


MIGRATIONS = (
    Migration(1, "baseline", _migration_001_baseline),
    Migration(2, "topic_snapshots", _migration_002_topic_snapshots),
    Migration(3, "ai_kol", _migration_003_ai_kol),
    Migration(4, "rug_risk", _migration_004_rug_risk),
    Migration(5, "performance_indexes", _migration_005_performance_indexes),
    Migration(6, "identity_research", _migration_006_identity_research),
    Migration(7, "pulse_attention", _migration_007_pulse_attention),
    Migration(8, "flash_actor", _migration_008_flash_actor),
    Migration(9, "request_path_indexes", _migration_009_request_path_indexes),
    Migration(10, "radar_indexes", _migration_010_radar_indexes),
    Migration(11, "ticker_feedback", _migration_011_ticker_feedback),
    Migration(12, "chart_structure", _migration_012_chart_structure),
    Migration(13, "comment_pseudonyms", _migration_013_comment_pseudonyms),
    Migration(14, "thesis_cases", _migration_014_thesis_cases),
    Migration(15, "evidence_claims", _migration_015_evidence_claims),
    Migration(16, "research_stages", _migration_016_research_stages),
    Migration(17, "case_outcomes", _migration_017_case_outcomes),
    Migration(18, "research_policy_outcomes", _migration_018_research_policy_outcomes),
    Migration(19, "repair_thesis_case_sources", _migration_019_repair_thesis_case_sources),
    Migration(20, "user_positions", _migration_020_user_positions),
    Migration(21, "short_data", _migration_021_short_data),
    Migration(22, "public_calls_and_flash", _migration_022_public_calls_and_flash),
    Migration(23, "private_flash_commissions", _migration_023_private_flash_commissions),
    Migration(24, "stripe_billing", _migration_024_stripe_billing),
    Migration(25, "flash_wallet", _migration_025_flash_wallet),
    Migration(26, "daily_report_alpha", _migration_026_daily_report_alpha),
    Migration(27, "gdpr_privacy", _migration_027_gdpr_privacy),
    Migration(28, "caller_identities", _migration_028_caller_identities),
    Migration(29, "signal_caller_identities", _migration_029_signal_caller_identities),
    Migration(30, "drop_passive_tracking", _migration_030_drop_passive_tracking),
    Migration(31, "scalable_scan_storage", _migration_031_scalable_scan_storage),
    Migration(32, "sports_domain", _migration_032_sports_domain),
    Migration(33, "one_automatic_caller_name", _migration_033_one_automatic_caller_name),
    Migration(34, "sports_performance_history", _migration_034_sports_performance_history),
    Migration(35, "sports_news", _migration_035_sports_news),
    Migration(36, "sports_request_indexes", _migration_036_sports_request_indexes),
    Migration(37, "flash_forecast_record", _migration_037_flash_forecast_record),
    Migration(38, "sports_bookmaker_odds", _migration_038_sports_bookmaker_odds),
    Migration(39, "sports_ai_forecasts", _migration_039_sports_ai_forecasts),
    Migration(40, "comment_glyph_avatars", _migration_040_comment_glyph_avatars),
    Migration(41, "persistent_comment_avatars", _migration_041_persistent_comment_avatars),
    Migration(42, "comment_generation_requests", _migration_042_comment_generation_requests),
    Migration(43, "ranker_training_provenance", _migration_043_ranker_training_provenance),
    Migration(44, "golf_leaderboards", _migration_044_golf_leaderboards),
    Migration(45, "sports_comments", _migration_045_sports_comments),
    Migration(46, "customer_llm_routing", _migration_046_customer_llm_routing),
    Migration(47, "scorecard_and_release_indexes", _migration_047_scorecard_and_release_indexes),
    Migration(48, "shared_comment_subjects", _migration_048_shared_comment_subjects),
    Migration(49, "legal_identity_review", _migration_049_legal_identity_review),
    Migration(50, "market_session_reports", _migration_050_market_session_reports),
    Migration(51, "public_source_policy_gate", _migration_051_public_source_policy_gate),
    Migration(52, "security_controls", _migration_052_security_controls),
    Migration(
        53,
        "sports_market_observation_history",
        _migration_053_sports_market_observation_history,
    ),
    Migration(54, "market_report_forecasts", _migration_054_market_report_forecasts),
    Migration(55, "memecoin_quote_history", _migration_055_memecoin_quote_history),
    Migration(56, "memecoin_calls", _migration_056_memecoin_calls),
    Migration(57, "content_notices", _migration_057_content_notices),
    Migration(58, "memecoin_chain_evidence", _migration_058_memecoin_chain_evidence),
    Migration(59, "market_report_commentary", _migration_059_market_report_commentary),
    Migration(60, "ticker_quotes", _migration_060_ticker_quotes),
    Migration(61, "forecast_rounds", _migration_061_forecast_rounds),
    Migration(62, "telegram_runner_alerts", _migration_062_telegram_runner_alerts),
    Migration(63, "telegram_chat", _migration_063_telegram_chat),
    Migration(64, "company_sectors", _migration_064_company_sectors),
    Migration(65, "telegram_channel_posts", _migration_065_telegram_channel_posts),
    Migration(66, "market_actors", _migration_066_market_actors),
    Migration(67, "coin_evidence_pruning", _migration_067_coin_evidence_pruning),
    Migration(68, "memecoin_replays", _migration_068_memecoin_replays),
    Migration(69, "stock_map_evidence", _migration_069_stock_map_evidence),
    Migration(70, "story_and_identity", _migration_070_story_and_identity),
    Migration(71, "typed_research_subjects", _migration_071_typed_research_subjects),
    Migration(72, "client_errors", _migration_072_client_errors),
    Migration(73, "market_event_time_index", _migration_073_market_event_time_index),
    Migration(74, "telegram_outbox", _migration_074_telegram_outbox),
    Migration(75, "price_gap_forecasts", _migration_075_price_gap_forecasts),
    Migration(76, "price_gap_market_open", _migration_076_price_gap_market_open),
    Migration(77, "gap_ranker_models", _migration_077_gap_ranker_models),
    Migration(78, "label_resolution", _migration_078_label_resolution),
    Migration(79, "outcome_retries", _migration_079_outcome_retries),
    Migration(80, "gam_ranker_models", _migration_080_gam_ranker_models),
    Migration(81, "tree_ranker_models", _migration_081_tree_ranker_models),
    Migration(82, "scoring_integrity", _migration_082_scoring_integrity),
    Migration(83, "golf_market_context", _migration_083_golf_market_context),
    Migration(84, "report_spotlight", _migration_084_report_spotlight),
    Migration(85, "attention_shadow", _migration_085_attention_shadow),
    Migration(86, "sports_opinion_factors", _migration_086_sports_opinion_factors),
    Migration(
        87, "sports_prediction_market_snapshots", _migration_087_sports_prediction_market_snapshots
    ),
    Migration(88, "golf_match_results", _migration_088_golf_match_results),
    Migration(89, "prediction_tickers", _migration_089_prediction_tickers),
    Migration(90, "sports_market_activity", _migration_090_sports_market_activity),
    Migration(91, "memecoin_call_orders", _migration_091_memecoin_call_orders),
    Migration(92, "memecoin_early_features", _migration_092_memecoin_early_features),
    Migration(93, "filing_items", _migration_093_filing_items),
    Migration(94, "trust_access_requests", _migration_094_trust_access_requests),
    Migration(95, "ratification_records", _migration_095_ratification_records),
    Migration(96, "dash_turn_mutations", _migration_096_dash_turn_mutations),
    Migration(97, "dash_decisions", _migration_097_dash_decisions),
    Migration(98, "report_sources", _migration_098_report_sources),
    Migration(99, "transition_alerts", _migration_099_transition_alerts),
    Migration(100, "onchain_wallet_snapshots", _migration_100_onchain_wallet_snapshots),
    Migration(101, "wallet_backfills", _migration_101_wallet_backfills),
    Migration(102, "token_discoveries", _migration_102_token_discoveries),
    Migration(103, "replay_objects", _migration_103_replay_objects),
    Migration(104, "api_credits", _migration_104_api_credits),
    Migration(105, "dash_research_jobs", _migration_105_dash_research_jobs),
    Migration(106, "solana_trading", migrate_trading),
    Migration(107, "quote_reference_basis", _migration_107_quote_reference_basis),
    Migration(108, "sec_filing_previews", _migration_108_sec_filing_previews),
    Migration(109, "release_sec_filing_queue", _migration_109_release_sec_filing_queue),
    Migration(110, "dash_sports_decision_receipts", _migration_110_dash_sports_decision_receipts),
    Migration(111, "dash_story_pilot", _migration_111_dash_story_pilot),
    Migration(112, "shared_stock_coverage", _migration_112_shared_stock_coverage),
    Migration(
        113, "quote_basis_and_shared_assessments", _migration_113_quote_basis_and_shared_assessments
    ),
)


def _acquire_migration_lock(db: DatabaseConnection) -> bool:

    if db.backend == "postgres":
        db.execute(
            "SELECT pg_advisory_lock(?)",
            (MIGRATION_LOCK_ID,),
        ).fetchone()
        return True
    return False


def _release_migration_lock(db: DatabaseConnection) -> None:
    db.execute(
        "SELECT pg_advisory_unlock(?)",
        (MIGRATION_LOCK_ID,),
    ).fetchone()


def _apply_migrations(db: DatabaseConnection) -> None:
    locked = _acquire_migration_lock(db)
    try:
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                applied_at TEXT NOT NULL
            )
            """
        )
        applied = {
            int(row["version"]): str(row["name"])
            for row in db.execute("SELECT version,name FROM schema_migrations").fetchall()
        }
        known_versions = {migration.version for migration in MIGRATIONS}
        unknown = sorted(set(applied) - known_versions)
        if unknown and not ALLOW_NEWER_DATABASE_SCHEMA:
            raise RuntimeError(f"Database has migrations newer than this app: {unknown}")
        for migration in MIGRATIONS:
            applied_name = applied.get(migration.version)
            if applied_name is not None:
                if applied_name != migration.name:
                    raise RuntimeError(
                        f"Migration {migration.version} is recorded as {applied_name!r}, "
                        f"expected {migration.name!r}"
                    )
                continue
            migration.apply(db)
            db.execute(
                "INSERT INTO schema_migrations(version,name,applied_at) VALUES(?,?,?)",
                (migration.version, migration.name, datetime.now(UTC).isoformat()),
            )

            if db.backend == "postgres":
                db.commit()
    except BaseException:
        if locked:
            db.rollback()
        raise
    finally:
        if locked:
            _release_migration_lock(db)


def init_db() -> None:

    if not DATABASE_URL:
        initialize_sqlite(DATABASE_PATH)
    with connection() as db:
        _apply_migrations(db)
        _sync_flash_actor(db)
        _sync_flash_version(db)
        _seed_source_registry(db)


def main() -> None:

    try:
        init_db()
    finally:
        close_database_pool()
