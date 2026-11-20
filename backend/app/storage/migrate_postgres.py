"""Offline, atomic SQLite -> PostgreSQL import, with content verification.

Stop writers first. Inputs must be consistent SQLite backup snapshots. Empty
destination schemas are mandatory; an identical completed import is a no-op.
Never merges owners or overwrites existing PostgreSQL business data.
"""
from hashlib import sha256
from copy import deepcopy
import json
from pathlib import Path
import sqlite3

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.checkpoint.postgres import PostgresSaver

from app.storage.db import Database, SCHEMA_VERSION
from app.storage.checkpoints import postgres_saver
from app.storage.postgres import schema_name


def file_hash(path):
    digest = sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sqlite_snapshot(source, target):
    source, target = Path(source).resolve(), Path(target).resolve()
    if not source.is_file() or target.exists():
        raise ValueError("Source must exist and backup destination must be new")
    target.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(source.as_uri() + "?mode=ro", uri=True) as reader, sqlite3.connect(target) as writer:
        reader.backup(writer)
        if writer.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RuntimeError("SQLite backup integrity check failed")


def _digest(rows):
    digest, count = sha256(), 0
    for row in rows:
        values = [bytes(v).hex() if isinstance(v, (bytes, memoryview)) else v for v in row]
        digest.update(json.dumps(values, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode())
        digest.update(b"\n")
        count += 1
    return count, digest.hexdigest()


def _tables(source):
    return [r[0] for r in source.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]


def _ordered(source, tables):
    remaining = {t: {r[2] for r in source.execute(f'PRAGMA foreign_key_list("{t}")') if r[2] != t} for t in tables}
    ordered = []
    while remaining:
        ready = sorted(t for t, deps in remaining.items() if deps <= set(ordered))
        if not ready:
            raise RuntimeError("Unresolved source table dependencies")
        for table in ready:
            ordered.append(table)
            del remaining[table]
    return ordered


def _import_business(source, dest):
    tables = _tables(source)
    existing = {r["table_name"] for r in dest.execute("SELECT table_name FROM information_schema.tables WHERE table_schema=current_schema()")}
    unknown = set(tables) - existing
    if unknown:
        raise RuntimeError(f"Destination schema is missing source tables: {sorted(unknown)}")
    for table in existing - {"schema_revision", "sqlite_imports"}:
        if dest.execute(sql.SQL("SELECT 1 FROM {} LIMIT 1").format(sql.Identifier(table))).fetchone():
            raise RuntimeError("Destination is not empty; automatic overwrite is forbidden")
    counts = {}
    for table in _ordered(source, tables):
        fields = source.execute(f'PRAGMA table_info("{table}")').fetchall()
        names = [r[1] for r in fields]
        columns = sql.SQL(",").join(map(sql.Identifier, names))
        insert = sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
            sql.Identifier(table), columns, sql.SQL(",").join(sql.Placeholder() for _ in names))
        rows = source.execute(f'SELECT * FROM "{table}"')
        with dest.cursor() as cursor:
            while batch := rows.fetchmany(250):
                cursor.executemany(insert, batch)
        # Sort by primary key, including self-referencing interaction sequence.
        keys = [r[1] for r in sorted(fields, key=lambda r: r[5]) if r[5]]
        if not keys:
            raise RuntimeError(f"Source table has no stable key: {table}")
        order = sql.SQL(",").join(map(sql.Identifier, keys))
        select = sql.SQL("SELECT {} FROM {} ORDER BY {}").format(columns, sql.Identifier(table), order)
        expected = _digest(source.execute(select.as_string(dest)))
        with dest.cursor(row_factory=psycopg.rows.tuple_row) as cursor:
            cursor.execute(select)
            actual = _digest(cursor)
        if expected != actual:
            raise RuntimeError(f"Content verification failed: {table}")
        counts[table] = actual[0]
        for field in fields:
            # Only three current tables use identity columns. Detect via PG,
            # not from the largest ID of an arbitrary text-keyed table.
            sequence = dest.execute("SELECT pg_get_serial_sequence(%s,%s) AS name", (table, field[1])).fetchone()["name"]
            if sequence:
                maximum = dest.execute(sql.SQL("SELECT max({}) AS n FROM {}").format(sql.Identifier(field[1]), sql.Identifier(table))).fetchone()["n"]
                dest.execute("SELECT setval(%s::regclass,%s,%s)", (sequence, maximum or 1, maximum is not None))
    dangling = dest.execute("""SELECT t.id FROM trips t LEFT JOIN versions v ON v.id=t.accepted_version_id
        WHERE t.accepted_version_id IS NOT NULL AND (v.id IS NULL OR v.trip_id<>t.id) LIMIT 1""").fetchone()
    if dangling:
        raise RuntimeError("Invalid accepted version pointer in source")
    return counts


def _import_checkpoints(source, dest):
    old, new = SqliteSaver(source), PostgresSaver(dest)
    old.setup()
    if dest.execute("SELECT 1 FROM checkpoints LIMIT 1").fetchone() or dest.execute("SELECT 1 FROM checkpoint_writes LIMIT 1").fetchone():
        raise RuntimeError("Checkpoint destination is not empty")
    # SQLite can contain mutable snapshots with the same channel version. PG
    # blobs are immutable per version. Give conflicting values deterministic
    # suffixes, preserving scheduling comparisons and archiving original bytes.
    variants = {}
    for item in old.list(None):
        c = item.config['configurable']
        for channel, version in item.checkpoint['channel_versions'].items():
            key = (c['thread_id'], c['checkpoint_ns'], channel, version)
            value_hash = (sha256(old.serde.dumps_typed(item.checkpoint['channel_values'][channel])[1]).hexdigest()
                          if channel in item.checkpoint['channel_values'] else 'absent')
            variants.setdefault(key, set()).add(value_hash)
    conflicts = {key for key, values in variants.items() if len(values) > 1}
    def normalized(item):
        result = deepcopy(item.checkpoint)
        c = item.config['configurable']
        for channel, version in list(result['channel_versions'].items()):
            if (c['thread_id'], c['checkpoint_ns'], channel, version) not in conflicts:
                continue
            if not isinstance(version, str):
                raise RuntimeError('Conflicting non-string checkpoint versions require manual migration')
            value_hash = (sha256(old.serde.dumps_typed(result['channel_values'][channel])[1]).hexdigest()
                          if channel in result['channel_values'] else 'absent')
            new_version = version + '.sqlite_' + value_hash
            result['channel_versions'][channel] = new_version
            for seen in result['versions_seen'].values():
                if seen.get(channel) == version:
                    seen[channel] = new_version
        return result
    if conflicts:
        dest.execute('''CREATE TABLE IF NOT EXISTS checkpoint_import_originals (
            thread_id TEXT NOT NULL, checkpoint_ns TEXT NOT NULL, checkpoint_id TEXT NOT NULL,
            type TEXT NOT NULL, payload BYTEA NOT NULL,
            PRIMARY KEY(thread_id,checkpoint_ns,checkpoint_id))''')
    total, normalized_count = 0, 0
    # SQLite stores complete values in each checkpoint; populate every referenced
    # channel version, so historical states remain readable in Postgres too.
    for item in old.list(None):
        parent = item.parent_config or {"configurable": {k: v for k, v in item.config["configurable"].items() if k != "checkpoint_id"}}
        checkpoint = normalized(item)
        new.put(parent, checkpoint, item.metadata, checkpoint["channel_versions"])
        if checkpoint != item.checkpoint:
            c = item.config['configurable']
            dest.execute('INSERT INTO checkpoint_import_originals VALUES(%s,%s,%s,%s,%s)',
                         (c['thread_id'], c['checkpoint_ns'], c['checkpoint_id'], *old.serde.dumps_typed(item.checkpoint)))
            normalized_count += 1
        # Preserve the original JSON metadata, including historical writes, rather
        # than depending on backend-specific metadata filtering or enrichment.
        config = item.config["configurable"]
        dest.execute("UPDATE checkpoints SET metadata=%s WHERE thread_id=%s AND checkpoint_ns=%s AND checkpoint_id=%s",
                     (Jsonb(item.metadata), config["thread_id"], config["checkpoint_ns"], config["checkpoint_id"]))
        total += 1
    # Preserve original write indexes, including negative interrupt/error slots.
    # put_writes would re-enumerate sparse indexes and change task write identity.
    rows = source.execute("SELECT thread_id,checkpoint_ns,checkpoint_id,task_id,idx,channel,type,value FROM writes")
    writes = 0
    with dest.cursor() as cursor:
        while batch := rows.fetchmany(250):
            cursor.executemany("""INSERT INTO checkpoint_writes
                (thread_id,checkpoint_ns,checkpoint_id,task_id,idx,channel,type,blob)
                VALUES(%s,%s,%s,%s,%s,%s,%s,%s)""", batch)
            writes += len(batch)
    # Read back through the actual saver, verifying values, parent links,
    # metadata and pending writes, rather than counting raw database rows only.
    for item in old.list(None):
        actual = new.get_tuple(item.config)
        if actual is None or actual.checkpoint != normalized(item) or actual.parent_config != item.parent_config or actual.pending_writes != item.pending_writes:
            changed = [k for k in item.checkpoint if actual and actual.checkpoint.get(k) != item.checkpoint[k]]
            changed_values = [k for k,v in item.checkpoint['channel_values'].items() if actual and actual.checkpoint['channel_values'].get(k) != v]
            raise RuntimeError(f"Checkpoint content mismatch: {item.config['configurable']['checkpoint_id']}; fields={changed}; channels={changed_values}; parent={bool(actual and actual.parent_config == item.parent_config)}; writes={bool(actual and actual.pending_writes == item.pending_writes)}")
        if any(actual.metadata.get(k) != v for k, v in item.metadata.items()):
            raise RuntimeError("Checkpoint metadata mismatch")
    return {"checkpoints": total, "writes": writes, "normalized_checkpoints": normalized_count}


def migrate(database_snapshot, checkpoint_snapshot, dsn, *, schema="agent", checkpoint_schema="agent_checkpoint"):
    schema_name(schema)
    schema_name(checkpoint_schema)
    if schema == checkpoint_schema or schema == "public" or checkpoint_schema == "public":
        raise ValueError("Separate, non-public business and checkpoint schemas are required")
    fingerprint = sha256((file_hash(database_snapshot) + file_hash(checkpoint_snapshot)).encode()).hexdigest()
    database = Database(dsn, schema=schema)
    database.close()
    _, pool = postgres_saver(dsn, checkpoint_schema)
    pool.close()
    with sqlite3.connect(database_snapshot) as source, sqlite3.connect(checkpoint_snapshot) as checkpoint, psycopg.connect(dsn, row_factory=dict_row) as dest:
        if source.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
            raise RuntimeError("Upgrade a copy of the source schema before importing")
        if source.execute("PRAGMA foreign_key_check").fetchone():
            raise RuntimeError("Source has foreign key violations")
        # One SQL transaction spans both schemas. Failure leaves no partial data.
        dest.execute("SELECT pg_advisory_xact_lock(18735, hashtext(%s))", (schema,))
        dest.execute(sql.SQL("SET LOCAL search_path TO {}").format(sql.Identifier(schema)))
        dest.execute("CREATE TABLE IF NOT EXISTS sqlite_imports (fingerprint TEXT PRIMARY KEY, result JSONB NOT NULL, completed_at TIMESTAMPTZ NOT NULL DEFAULT now())")
        previous = dest.execute("SELECT fingerprint,result FROM sqlite_imports").fetchone()
        if previous:
            if previous["fingerprint"] != fingerprint:
                raise RuntimeError("A different SQLite source has already been imported")
            return {"already_imported": True, **previous["result"]}
        counts = _import_business(source, dest)
        dest.execute(sql.SQL("SET LOCAL search_path TO {}").format(sql.Identifier(checkpoint_schema)))
        checkpoint_counts = _import_checkpoints(checkpoint, dest)
        result = {"tables": counts, **checkpoint_counts}
        dest.execute(sql.SQL("INSERT INTO {}.sqlite_imports(fingerprint,result) VALUES(%s,%s::jsonb)").format(sql.Identifier(schema)),
                     (fingerprint, json.dumps(result)))
        return result
