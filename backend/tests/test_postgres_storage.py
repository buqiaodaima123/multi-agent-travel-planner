"""Real PostgreSQL contracts. Opt in with TRAVEL_TEST_POSTGRES_DSN.

Each test owns random schemas; public/agent/legacy schemas are never cleared.
"""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import os
import sqlite3
from uuid import uuid4

import psycopg
from psycopg import sql
import pytest

from app.api.service import TripService
from app.config import Settings
from app.retrieval.store import DocumentStore
from app.storage.db import Database, Repository
from app.storage.migrate_postgres import migrate, sqlite_snapshot
from app.workflow.graph import TripWorkflow
from tests.helpers import create_trip, confirm_requirements
from tests.test_java_publication import (
    test_prepare_has_no_publication_and_java_projection_is_idempotent,
    test_projection_rejects_tampering_and_wrong_base,
    test_projection_recovers_checkpoint_gap,
    test_java_projection_supports_next_collaborative_revision,
)


@pytest.fixture
def pg_settings(tmp_path):
    dsn = os.environ.get("TRAVEL_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("TRAVEL_TEST_POSTGRES_DSN is required for real PostgreSQL tests")
    suffix = uuid4().hex
    settings = Settings(_env_file=None, offline_demo=True, llm_api_key="", amap_api_key="", data_dir=tmp_path,
                        database_url=dsn, checkpoint_url=dsn,
                        database_schema="test_agent_" + suffix, checkpoint_schema="test_cp_" + suffix)
    try:
        yield settings
    finally:
        with psycopg.connect(dsn, autocommit=True) as conn:
            for name in (settings.database_schema, settings.checkpoint_schema):
                assert name.startswith(("test_agent_", "test_cp_"))
                conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(name)))


def make_service(settings):
    repo = Repository(Database(settings.database_url or settings.resolve_database_path(), schema=settings.database_schema))
    store = DocumentStore(repo, settings)
    return TripService(settings, repo, store, TripWorkflow(settings, repo, store))


def close_service(service):
    service._executor.shutdown(wait=True)
    service.workflow.close()
    service.repo.db.close()


@pytest.fixture
def service(pg_settings):
    service = make_service(pg_settings)
    try:
        yield service
    finally:
        close_service(service)


def test_qmark_literals_percent_and_rollback(service):
    db = service.repo.db
    with db.connect() as conn:
        row = conn.execute("SELECT '?' AS literal, ? AS value, '50%' AS percent", ("安全?100%",)).fetchone()
        assert row[0] == row["literal"] == "?"
        assert dict(row) == {"literal": "?", "value": "安全?100%", "percent": "50%"}
        literal, value, percent = row
        assert (literal, value, percent) == ('?', '安全?100%', '50%')
    with pytest.raises(RuntimeError):
        with db.connect() as conn:
            conn.execute("INSERT INTO trip_condition_state VALUES(?,?)", ("rollback", "{}"))
            raise RuntimeError("injected failure")
    with db.connect() as conn:
        assert conn.execute("SELECT 1 FROM trip_condition_state WHERE trip_id='rollback'").fetchone() is None


def test_write_transactions_serialize_check_then_update(service):
    db = service.repo.db
    with db.connect() as conn:
        conn.execute("INSERT INTO trip_condition_state VALUES('counter','0')")
    def increment(_):
        with db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            n = int(conn.execute("SELECT state_json FROM trip_condition_state WHERE trip_id='counter'").fetchone()[0])
            conn.execute("UPDATE trip_condition_state SET state_json=? WHERE trip_id='counter'", (str(n + 1),))
    with ThreadPoolExecutor(max_workers=4) as workers:
        list(workers.map(increment, range(16)))
    with db.connect() as conn:
        assert conn.execute("SELECT state_json FROM trip_condition_state WHERE trip_id='counter'").fetchone()[0] == "16"


def test_mcp_budget_reservation_and_tool_cancellation(service):
    from app.domain.models import new_id
    from app.errors import ToolError
    from app.tools.base import RunContext
    from app.tools.execution import ToolLedger, RemoteAudit, execution_scope
    trip = create_trip(service)['trip']['id']
    run = new_id('run')
    service.repo.create_run(run, trip, 'offline_demo', service.settings.prompt_version)
    runtime = RunContext(service.repo, trip, run, mode='offline', settings=service.settings)
    ledger = ToolLedger(runtime)
    call = new_id('tool_call')
    seconds = ledger.start(call, 'transport', 'search_transport')
    service.settings.transport_max_queries = 1
    audit = RemoteAudit(service.settings)
    with execution_scope(seconds, lambda: ledger.cancelled(call), call_id=call, runtime=runtime):
        initialized = audit.start('initialize', business=False)
        audit.finish(initialized, 'ok')
        quoted = audit.start('searchTrainTickets', business=True)
        audit.finish(quoted, 'failed', 'mcp_timeout')
        with pytest.raises(ToolError) as error:
            audit.start('searchTrainTickets', business=True)
        assert error.value.code == 'mcp_request_budget_exceeded'
    assert ledger.cancel(call)
    assert ledger.cancelled(call)
    assert not ledger.finish(call, 'ok', 1)
    with service.repo.db.connect() as conn:
        count, credits = conn.execute('SELECT count(*),sum(reserved_credits) FROM mcp_requests WHERE run_id=?', (run,)).fetchone()
        assert count == 2 and credits == service.settings.transport_call_cost_credits


def test_migration_preserves_interrupt_and_resume(pg_settings, tmp_path):
    local = pg_settings.model_copy(update={"database_url": "", "checkpoint_url": "", "data_dir": tmp_path / "source"})
    local.data_dir.mkdir()
    source = make_service(local)
    try:
        trip = create_trip(source)["trip"]["id"]
        old = confirm_requirements(source, trip)
        checkpoint = source.workflow.graph.get_state({"configurable": {"thread_id": trip}})
        pending = source.workflow.get_pending(trip)
    finally:
        close_service(source)
    db_copy, cp_copy = tmp_path / "travel-backup.db", tmp_path / "checkpoint-backup.db"
    sqlite_snapshot(local.resolve_database_path(), db_copy)
    sqlite_snapshot(local.resolve_checkpoint_path(), cp_copy)
    # Reproduce an old SQLite snapshot mutated without incrementing its channel
    # version. All values must survive PG's immutable blob representation.
    from langgraph.checkpoint.sqlite import SqliteSaver
    with sqlite3.connect(cp_copy) as conn:
        saver = SqliteSaver(conn)
        items = list(saver.list(None))
        chosen = next(item for item in items[1:] if 'research_warnings' in item.checkpoint['channel_values'])
        payload = deepcopy(chosen.checkpoint)
        payload['channel_values']['research_warnings'] = ['migration collision regression']
        encoding, blob = saver.serde.dumps_typed(payload)
        c = chosen.config['configurable']
        conn.execute('UPDATE checkpoints SET type=?,checkpoint=? WHERE thread_id=? AND checkpoint_ns=? AND checkpoint_id=?',
                     (encoding, blob, c['thread_id'], c['checkpoint_ns'], c['checkpoint_id']))
    args = dict(schema=pg_settings.database_schema, checkpoint_schema=pg_settings.checkpoint_schema)
    result = migrate(db_copy, cp_copy, pg_settings.database_url, **args)
    assert result["tables"]["trips"] == 1 and result["checkpoints"] > 1 and result["writes"] > 1
    assert result['normalized_checkpoints'] > 0
    assert migrate(db_copy, cp_copy, pg_settings.database_url, **args)["already_imported"]
    restored = make_service(pg_settings)
    try:
        view = restored.view(trip)
        assert view["draft"] == old["draft"]
        snapshot = restored.workflow.graph.get_state({"configurable": {"thread_id": trip}})
        assert snapshot.values == checkpoint.values and snapshot.next == checkpoint.next
        assert restored.workflow.get_pending(trip) == pending
        saved = restored.save_trip(trip, view["draft"]["id"])
        assert saved["accepted_version"]["id"] == old["draft"]["id"]
        assert restored.workflow.get_pending(trip) is None
    finally:
        close_service(restored)
    restarted = make_service(pg_settings)
    try:
        assert restarted.view(trip)["accepted_version"]["id"] == old["draft"]["id"]
        with restarted.repo.db.connect() as conn:
            assert conn.execute("SELECT max(id) FROM events").fetchone()[0] > result["tables"]["events"]
    finally:
        close_service(restarted)


def test_failed_import_rolls_back_both_schemas(pg_settings, tmp_path):
    local = pg_settings.model_copy(update={"database_url": "", "checkpoint_url": "", "data_dir": tmp_path / "bad_source"})
    local.data_dir.mkdir()
    source = make_service(local)
    try:
        trip = create_trip(source)["trip"]["id"]
    finally:
        close_service(source)
    with sqlite3.connect(local.resolve_database_path()) as conn:
        conn.execute("UPDATE trips SET accepted_version_id='missing'")
    with pytest.raises(RuntimeError, match="accepted version pointer"):
        migrate(local.resolve_database_path(), local.resolve_checkpoint_path(), pg_settings.database_url,
                schema=pg_settings.database_schema, checkpoint_schema=pg_settings.checkpoint_schema)
    with psycopg.connect(pg_settings.database_url) as conn:
        assert conn.execute(sql.SQL("SELECT count(*) FROM {}.trips").format(sql.Identifier(pg_settings.database_schema))).fetchone()[0] == 0
        assert conn.execute(sql.SQL("SELECT count(*) FROM {}.checkpoints").format(sql.Identifier(pg_settings.checkpoint_schema))).fetchone()[0] == 0
