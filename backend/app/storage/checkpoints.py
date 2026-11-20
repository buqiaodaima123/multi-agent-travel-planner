"""Checkpoint backend construction and explicit lifecycle management."""
import sqlite3

from langgraph.checkpoint.sqlite import SqliteSaver


def postgres_saver(dsn, schema):
    import psycopg
    from psycopg import sql
    from psycopg.rows import dict_row
    from psycopg_pool import ConnectionPool
    from langgraph.checkpoint.postgres import PostgresSaver
    from app.storage.postgres import schema_name, connection_options
    from app.workflow.task_lease import current_lease
    from langgraph.checkpoint.postgres import _internal
    from contextlib import contextmanager

    class LeasedPostgresSaver(PostgresSaver):
        @contextmanager
        def _cursor(self, *, pipeline=False):
            lease = current_lease()
            if not pipeline or lease is None:
                with super()._cursor(pipeline=pipeline) as cursor:
                    yield cursor
                return
            with self.lock, _internal.get_connection(self.conn) as conn, conn.transaction():
                lease.guard(conn)
                with conn.cursor(binary=True, row_factory=dict_row) as cursor:
                    yield cursor

    schema_name(schema)
    with psycopg.connect(dsn, autocommit=True, connect_timeout=5) as admin:
        admin.execute("SELECT pg_advisory_lock(18736, hashtext(%s))", (schema,))
        try:
            admin.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(schema)))
            pool = ConnectionPool(dsn, min_size=1, max_size=5, timeout=15,
                                  kwargs={**connection_options(schema), "autocommit": True, "connect_timeout":5,
                                          "row_factory": dict_row}, open=True)
            try:
                pool.wait(timeout=15)
                saver = LeasedPostgresSaver(pool)
                saver.setup()
            except BaseException:
                pool.close()
                raise
        finally:
            admin.execute("SELECT pg_advisory_unlock(18736, hashtext(%s))", (schema,))
    return saver, pool


def open_checkpoints(settings):
    dsn = settings.checkpoint_url or settings.database_url
    if dsn:
        return postgres_saver(dsn, settings.checkpoint_schema)
    conn = sqlite3.connect(settings.resolve_checkpoint_path(), check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    return SqliteSaver(conn), conn
