"""Migrate stopped local services from consistent backups; never prints secrets."""
import argparse
from datetime import datetime
from pathlib import Path
import socket
import subprocess
import sys
from urllib.parse import quote

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))
from app.storage.migrate_postgres import migrate, sqlite_snapshot


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--legacy", action="store_true", help="Archive the old local_user workspace in separate schemas")
    parser.add_argument("--backup-dir", type=Path)
    args = parser.parse_args()
    for port in (8081, 8011, 8010):
        with socket.socket() as probe:
            try:
                probe.bind(("127.0.0.1", port))
            except OSError:
                raise SystemExit(f"Stop the service on {port} before migration")
    config = dict(line.split("=", 1) for line in (ROOT / "server/.env.local").read_text().splitlines() if "=" in line and not line.startswith("#"))
    dsn = f"postgresql://travel:{quote(config['TRAVEL_DB_PASSWORD'], safe='')}@127.0.0.1:55432/travel"
    backup = args.backup_dir or ROOT / "work" / ("postgres-migration-" + datetime.now().strftime("%Y%m%d-%H%M%S"))
    backup.mkdir(parents=True, exist_ok=True)
    dump = backup / "postgres-before.sql"
    if not dump.exists():
        with dump.open("wb") as output:
            subprocess.run(["docker", "exec", "xingjian-business-postgres-1", "pg_dump", "-U", "travel", "-d", "travel"], stdout=output, check=True)
    source = ROOT / ("backend/data" if args.legacy else "server/data/agent")
    prefix = "legacy" if args.legacy else "business"
    db, checkpoints = backup / f"{prefix}-travel.db", backup / f"{prefix}-checkpoints.sqlite"
    if not db.exists():
        sqlite_snapshot(source / "travel.db", db)
    if not checkpoints.exists():
        sqlite_snapshot(source / "checkpoints.sqlite", checkpoints)
    schema, checkpoint_schema = ("legacy_agent", "legacy_checkpoint") if args.legacy else ("agent", "agent_checkpoint")
    result = migrate(db, checkpoints, dsn, schema=schema, checkpoint_schema=checkpoint_schema)
    print({"schema": schema, "tables": len(result["tables"]), "rows": sum(result["tables"].values()),
           "checkpoints": result["checkpoints"], "pending_writes": result["writes"],
           "already_imported": result.get("already_imported", False), "backup": str(backup)}, flush=True)


if __name__ == "__main__":
    main()
