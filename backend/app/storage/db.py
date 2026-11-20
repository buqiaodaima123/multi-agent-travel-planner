"""业务与执行仓储。业务部署使用 PostgreSQL，SQLite 保留用于独立本地与单元测试。"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterator, Sequence

from app.auth import current_actor

from app.domain.models import (
    ChangeProposal,
    DocumentRecord,
    Evidence,
    ItineraryVersion,
    MemoryRevision,
    MemoryStatus,
    PreferenceMemory,
    ProposalStatus,
    RunEvent,
    Trip,
    VersionStatus,
    now_local,
)
from app.errors import ConflictError, NotFoundError
from app.storage.postgres import INTEGRITY_ERRORS


SCHEMA = """
CREATE TABLE IF NOT EXISTS transport_candidate_items (
    trip_id TEXT NOT NULL,direction TEXT NOT NULL,run_id TEXT NOT NULL,ordinal INTEGER NOT NULL,
    candidate_id TEXT NOT NULL,route_type TEXT NOT NULL,group_price REAL,price_complete INTEGER NOT NULL,
    arrive_hotel TEXT,leave_hotel TEXT,access_cost REAL NOT NULL,fee_unknown INTEGER NOT NULL,
    feasible INTEGER NOT NULL,time_feasible INTEGER NOT NULL,availability_status TEXT NOT NULL,payload_json TEXT NOT NULL,
    PRIMARY KEY(trip_id,direction,candidate_id)
);
CREATE INDEX IF NOT EXISTS idx_transport_candidate_page ON transport_candidate_items(trip_id,direction,run_id,ordinal);
CREATE TABLE IF NOT EXISTS transport_candidates (
    trip_id TEXT NOT NULL, direction TEXT NOT NULL, run_id TEXT NOT NULL,
    requirements_json TEXT NOT NULL, coverage_json TEXT NOT NULL, payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL, PRIMARY KEY(trip_id,direction)
);
CREATE TABLE IF NOT EXISTS planning_cache (
    trip_id TEXT NOT NULL, cache_key TEXT NOT NULL, payload_json TEXT NOT NULL,
    expires_at REAL NOT NULL, PRIMARY KEY(trip_id,cache_key)
);
CREATE TABLE IF NOT EXISTS trip_condition_state (
    trip_id TEXT PRIMARY KEY,
    state_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS trips (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL DEFAULT 'local_user',
    title TEXT NOT NULL,
    stage TEXT NOT NULL,
    requirements_json TEXT NOT NULL,
    requirements_confirmed INTEGER NOT NULL DEFAULT 0,
    accepted_version_id TEXT,
    pending_action_json TEXT,
    last_run_id TEXT,
    offline_mode INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS evidence (
    id TEXT PRIMARY KEY,
    trip_id TEXT NOT NULL,
    run_id TEXT,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_evidence_trip ON evidence(trip_id);
CREATE TABLE IF NOT EXISTS versions (
    id TEXT PRIMARY KEY,
    trip_id TEXT NOT NULL,
    version_number INTEGER NOT NULL,
    status TEXT NOT NULL,
    base_version_id TEXT,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_versions_trip ON versions(trip_id, status);
CREATE TABLE IF NOT EXISTS proposals (
    id TEXT PRIMARY KEY,
    trip_id TEXT NOT NULL,
    base_version_id TEXT NOT NULL,
    status TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_proposals_trip ON proposals(trip_id, status);
CREATE TABLE IF NOT EXISTS documents (
    id TEXT PRIMARY KEY,
    trip_id TEXT NOT NULL,
    title TEXT NOT NULL,
    kind TEXT NOT NULL,
    source TEXT NOT NULL,
    content TEXT NOT NULL,
    published_at TEXT,
    chunk_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_documents_trip ON documents(trip_id);
CREATE TABLE IF NOT EXISTS chunks (
    id TEXT PRIMARY KEY,
    document_id TEXT NOT NULL,
    trip_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    text TEXT NOT NULL,
    char_start INTEGER NOT NULL,
    char_end INTEGER NOT NULL,
    page INTEGER,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chunks_doc ON chunks(document_id);
CREATE INDEX IF NOT EXISTS idx_chunks_trip ON chunks(trip_id);
CREATE TABLE IF NOT EXISTS memories (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL DEFAULT 'local_user',
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    status TEXT NOT NULL,
    subject TEXT NOT NULL DEFAULT 'self',
    scope TEXT NOT NULL DEFAULT 'global',
    scope_value TEXT NOT NULL DEFAULT '',
    conditions_json TEXT NOT NULL DEFAULT '{}',
    strength TEXT NOT NULL DEFAULT 'preference',
    source_kind TEXT NOT NULL DEFAULT 'agent_suggestion',
    source_text TEXT NOT NULL DEFAULT '',
    source_run_id TEXT,
    trip_id TEXT,
    version INTEGER NOT NULL DEFAULT 1,
    supersedes_version INTEGER,
    expires_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    confirmed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_memories_status ON memories(status);
CREATE TABLE IF NOT EXISTS memory_revisions (
    memory_id TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
    version INTEGER NOT NULL,
    record_json TEXT NOT NULL,
    superseded_by_version INTEGER NOT NULL,
    archived_at TEXT NOT NULL,
    PRIMARY KEY (memory_id, version)
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    trip_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    agent TEXT NOT NULL,
    event_type TEXT NOT NULL,
    status TEXT NOT NULL,
    summary TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    duration_ms INTEGER,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_trip ON events(trip_id, id);
CREATE INDEX IF NOT EXISTS idx_events_run ON events(run_id);
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    trip_id TEXT NOT NULL,
    status TEXT NOT NULL,
    mode TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    model_calls INTEGER NOT NULL DEFAULT 0,
    tool_calls INTEGER NOT NULL DEFAULT 0,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_runs_trip ON runs(trip_id, started_at);
CREATE TABLE IF NOT EXISTS publication_receipts (
    id TEXT PRIMARY KEY, trip_id TEXT NOT NULL, target_id TEXT NOT NULL,
    base_id TEXT, payload_json TEXT NOT NULL, expires_at TEXT NOT NULL,
    publication_id TEXT, projected INTEGER NOT NULL DEFAULT 0
);
"""

# 结构版本。每次改 SCHEMA 必须 +1，并在 COLUMN_SPECS 里补齐对应列。
SCHEMA_VERSION = 9

# 迁移用的**全量**列清单，必须与 SCHEMA 中 memories 的列一致。
# 旧实现只列"后来新增的列"，结果漏掉 source_text / confirmed_at：真实旧库缺这两列时
# SELECT * 后读 row["source_text"] 直接 KeyError。现在改成全量清单 + 测试保证
# "旧表 = 当前表 − 新列"也能启动，避免清单与建表语句再次漂移。
COLUMN_SPECS: dict[str, dict[str, str]] = {
    "trips": {"owner_id": "TEXT NOT NULL DEFAULT 'local_user'"},
    "memories": {
        "owner_id": "TEXT NOT NULL DEFAULT 'local_user'",
        "key": "TEXT NOT NULL DEFAULT ''",
        "value": "TEXT NOT NULL DEFAULT ''",
        "status": "TEXT NOT NULL DEFAULT 'pending'",
        "subject": "TEXT NOT NULL DEFAULT 'self'",
        "scope": "TEXT NOT NULL DEFAULT 'global'",
        "scope_value": "TEXT NOT NULL DEFAULT ''",
        "conditions_json": "TEXT NOT NULL DEFAULT '{}'",
        "strength": "TEXT NOT NULL DEFAULT 'preference'",
        "source_kind": "TEXT NOT NULL DEFAULT 'legacy'",
        "source_text": "TEXT NOT NULL DEFAULT ''",
        "source_run_id": "TEXT",
        "trip_id": "TEXT",
        "version": "INTEGER NOT NULL DEFAULT 1",
        "supersedes_version": "INTEGER",
        "expires_at": "TEXT",
        "created_at": "TEXT NOT NULL DEFAULT ''",
        "updated_at": "TEXT NOT NULL DEFAULT ''",
        "confirmed_at": "TEXT",
    },
}


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _iso(value: datetime | date | None) -> str | None:
    return value.isoformat() if value is not None else None


class Database:
    def __init__(self, path: Path | str, *, schema: str = "agent") -> None:
        self.dialect = "postgres" if str(path).startswith(("postgresql://", "postgres://")) else "sqlite"
        self._postgres = None
        if self.dialect == "postgres":
            from app.storage.postgres import PostgresDatabase
            self._postgres = PostgresDatabase(str(path), schema)
            return
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._backup_before_upgrade()
        self.init_schema()

    def _backup_before_upgrade(self) -> None:
        """旧数据库结构升级前用 SQLite backup 保存一致快照，包括 WAL 中已提交的数据。

        不覆盖已有备份，不把复制主文件当成 WAL 数据库备份。备份保留在数据库旁，
        属于升级恢复资料；新空库和已升级库不会重复创建。
        """
        if not self.path.exists() or self.path.stat().st_size == 0:
            return
        from uuid import uuid4
        with sqlite3.connect(self.path) as source:
            previous = source.execute("PRAGMA user_version").fetchone()[0]
            has_data = source.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchone()
            if previous >= SCHEMA_VERSION or not has_data:
                return
            backup_path = self.path.with_name(self.path.name + f".pre-kb-v{SCHEMA_VERSION}.{uuid4().hex[:8]}.bak")
            with sqlite3.connect(backup_path) as target:
                source.backup(target)
                if target.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise RuntimeError("迁移备份校验失败，停止升级")

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        if self._postgres is not None:
            with self._postgres.connect() as conn:
                yield conn
            return
        conn = sqlite3.connect(self.path, timeout=15, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def close(self):
        if self._postgres is not None:
            self._postgres.close()

    def init_schema(self) -> None:
        """建表 + 版本化迁移。

        顺序固定：先 `CREATE TABLE IF NOT EXISTS`（新库一次建全），再按全量列清单补齐
        旧库缺列，最后写 `user_version`。任何一步失败都不会把版本号抬高，下次启动会重试。
        """
        if self._postgres is not None:
            self._postgres.init_schema()
            return
        # 延迟导入，避免 retrieval 的兼容导出与主 Repository 在模块加载时循环依赖。
        from app.retrieval.schema import KB_SCHEMA, migrate_legacy_documents
        from app.places.schema import PLACE_SCHEMA
        from app.retrieval.public_schema import PUBLIC_SCHEMA
        from app.context.history import HISTORY_SCHEMA
        from app.context.summary import SUMMARY_SCHEMA
        from app.tools.execution import TOOL_SCHEMA
        with self.connect() as conn:
            previous = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if previous > SCHEMA_VERSION:
                raise RuntimeError("数据库版本高于当前程序版本，不能降级打开")
            # executescript 自带隐式提交，所以把 BEGIN 放入脚本；后续列迁移、资料导入
            # 和版本号写入都处于同一事务，任一步失败由 connect 回滚。
            conn.executescript("BEGIN IMMEDIATE;\n" + SCHEMA + KB_SCHEMA + PLACE_SCHEMA + PUBLIC_SCHEMA + HISTORY_SCHEMA + SUMMARY_SCHEMA + TOOL_SCHEMA)
            for table, columns in COLUMN_SPECS.items():
                existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
                for name, definition in columns.items():
                    if name not in existing:
                        conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_memories_owner_status ON memories(owner_id, status)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_memories_scope ON memories(owner_id, status, scope)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_trips_owner ON trips(owner_id,created_at)")
            try:
                # 并发下禁止两个 run 分配到同一个版本号；旧库若已有重复数据则跳过，
                # 由 save_version 的完整性错误兜底，不在这里删除用户数据。
                conn.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS ux_versions_trip_no ON versions(trip_id, version_number)"
                )
            except sqlite3.IntegrityError:
                pass
            if previous < 3:
                migrate_legacy_documents(conn)
            if previous != SCHEMA_VERSION:
                # PRAGMA 不支持参数绑定；SCHEMA_VERSION 是模块内整型常量，不来自外部输入。
                conn.execute(f"PRAGMA user_version = {int(SCHEMA_VERSION)}")


class Repository:
    def __init__(self, database: Database, *, _memory_conn: sqlite3.Connection | None = None) -> None:
        self.db = database
        self._memory_conn = _memory_conn

    @contextmanager
    def memory_transaction(self) -> Iterator["Repository"]:
        """为上层记忆规则提供事务边界，本层不决定哪些偏好互相冲突。

        BEGIN IMMEDIATE 在“读取现有记录→运行上层策略→写入”之前获取写锁。
        因此策略留在记忆模块也不会产生两个请求同时通过检查的竞态；嵌套调用
        复用同一连接，由最外层负责提交或回滚。
        """
        if self._memory_conn is not None:
            yield self
            return
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            yield Repository(self.db, _memory_conn=conn)

    @contextmanager
    def _memory_connection(self) -> Iterator[sqlite3.Connection]:
        """记忆读写优先复用已开启的事务，普通读取仍使用短连接。"""
        if self._memory_conn is not None:
            yield self._memory_conn
        else:
            with self.db.connect() as conn:
                yield conn

    # ---------- trips ----------
    def save_transport_candidates(self,trip_id,direction,run_id,req,options,coverage):
        if not self.get_trip(trip_id):raise NotFoundError('旅行不存在')
        with self.db.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            conn.execute('DELETE FROM transport_candidate_items WHERE trip_id=? AND direction=?',(trip_id,direction))
            conn.execute('''INSERT INTO transport_candidates VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(trip_id,direction) DO UPDATE SET run_id=excluded.run_id,
                requirements_json=excluded.requirements_json,coverage_json=excluded.coverage_json,
                payload_json=excluded.payload_json,created_at=excluded.created_at''',
                (trip_id,direction,run_id,req.model_dump_json(),json.dumps(coverage,ensure_ascii=False),
                 '[]',now_local().isoformat()))
            def rows():
                for index,option in enumerate(options):
                    access=sum(step.cost for step in option.door_to_door if step.kind!='main')
                    unknown=any('费用未知' in step.note or '费用未计入' in step.note for step in option.door_to_door)
                    yield (trip_id,direction,run_id,index,option.id,option.route_type,option.group_price,int(option.price_complete),
                        option.arrive_hotel.isoformat() if option.arrive_hotel else None,
                        option.leave_hotel.isoformat() if option.leave_hotel else None,access,int(unknown),
                        int(option.feasible),int(option.time_feasible),option.availability_status,option.model_dump_json())
            conn.executemany('INSERT INTO transport_candidate_items VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',rows())

    def transport_candidate_summaries(self,trip_id,direction,run_id):
        if not self.get_trip(trip_id):raise NotFoundError('旅行不存在')
        with self.db.connect() as conn:
            return [dict(row) for row in conn.execute('''SELECT candidate_id,route_type,group_price,price_complete,
                arrive_hotel,leave_hotel,access_cost,fee_unknown,feasible,time_feasible,availability_status
                FROM transport_candidate_items WHERE trip_id=? AND direction=? AND run_id=? ORDER BY ordinal''',
                (trip_id,direction,run_id)).fetchall()]

    def transport_candidate_payloads(self,trip_id,direction,run_id,identities):
        if not self.get_trip(trip_id):raise NotFoundError('旅行不存在')
        if not identities:return {}
        placeholders=','.join('?' for _ in identities)
        with self.db.connect() as conn:
            return {row[0]:row[1] for row in conn.execute(f'''SELECT candidate_id,payload_json FROM transport_candidate_items
                WHERE trip_id=? AND direction=? AND run_id=? AND candidate_id IN ({placeholders})''',
                (trip_id,direction,run_id,*identities)).fetchall()}

    def transport_candidates(self,trip_id,direction):
        if not self.get_trip(trip_id):raise NotFoundError('旅行不存在')
        with self.db.connect() as conn:
            row=conn.execute('SELECT * FROM transport_candidates WHERE trip_id=? AND direction=?',(trip_id,direction)).fetchone()
        return dict(row) if row else None

    def read_planning_cache(self, trip_id, key):
        from time import time
        self.require_trip(trip_id)
        with self.db.connect() as conn:
            row = conn.execute("SELECT payload_json FROM planning_cache WHERE trip_id=? AND cache_key=? AND expires_at>?",
                               (trip_id, key, time())).fetchone()
        return json.loads(row[0]) if row else None

    def write_planning_cache(self, trip_id, key, payload, ttl):
        from time import time
        self.require_trip(trip_id)
        with self.db.connect() as conn:
            conn.execute("DELETE FROM planning_cache WHERE trip_id=? AND expires_at<=?", (trip_id, time()))
            conn.execute("INSERT INTO planning_cache VALUES (?,?,?,?) ON CONFLICT(trip_id,cache_key) DO UPDATE SET payload_json=excluded.payload_json,expires_at=excluded.expires_at",
                         (trip_id, key, _json(payload), time() + ttl))
    def get_condition_state(self, trip_id: str) -> dict[str, Any]:
        self.require_trip(trip_id)
        with self.db.connect() as conn:
            row = conn.execute("SELECT state_json FROM trip_condition_state WHERE trip_id=?", (trip_id,)).fetchone()
        return json.loads(row[0]) if row else {}

    def save_condition_state(self, trip_id: str, state: dict[str, Any]) -> None:
        self.require_trip(trip_id)
        with self.db.connect() as conn:
            conn.execute("INSERT INTO trip_condition_state VALUES (?,?) ON CONFLICT(trip_id) DO UPDATE SET state_json=excluded.state_json",
                         (trip_id, _json(state)))

    def require_trip(self, trip_id: str) -> Trip:
        """旅行和它的派生资源共用同一所有者检查，未知 ID 与越权统一为 404。"""
        trip = self.get_trip(trip_id)
        if trip is None:
            raise NotFoundError("旅行不存在或无权访问")
        return trip

    def create_trip(self, trip: Trip) -> Trip:
        """所有者来自服务端上下文，调用者传入的 Trip.owner_id 不具有授权效力。"""
        trip.owner_id = current_actor().user_id
        with self.db.connect() as conn:
            conn.execute(
                """INSERT INTO trips
                (id, title, stage, requirements_json, requirements_confirmed,
                 accepted_version_id, pending_action_json, last_run_id, offline_mode,
                 last_error, created_at, updated_at, owner_id)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    trip.id,
                    trip.title,
                    trip.stage.value,
                    _json(trip.requirements.model_dump(mode="json")),
                    int(trip.requirements_confirmed),
                    trip.accepted_version_id,
                    _json(trip.pending_action) if trip.pending_action else None,
                    trip.last_run_id,
                    int(trip.offline_mode),
                    trip.last_error,
                    _iso(trip.created_at),
                    _iso(trip.updated_at),
                    trip.owner_id,
                ),
            )
        return trip

    def _row_to_trip(self, row: sqlite3.Row) -> Trip:
        return Trip.model_validate(
            {
                "id": row["id"],
                "owner_id": row["owner_id"],
                "title": row["title"],
                "stage": row["stage"],
                "requirements": json.loads(row["requirements_json"]),
                "requirements_confirmed": bool(row["requirements_confirmed"]),
                "accepted_version_id": row["accepted_version_id"],
                "pending_action": json.loads(row["pending_action_json"]) if row["pending_action_json"] else None,
                "last_run_id": row["last_run_id"],
                "offline_mode": bool(row["offline_mode"]),
                "last_error": row["last_error"],
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }
        )

    def get_trip(self, trip_id: str) -> Trip | None:
        from app.workflow.revision_scope import revision_trip
        branch = revision_trip()
        if branch and branch.id == trip_id and branch.owner_id == current_actor().user_id:
            return branch.model_copy(deep=True)
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM trips WHERE id = ? AND owner_id=?", (trip_id, current_actor().user_id)).fetchone()
        return self._row_to_trip(row) if row else None

    def list_trips(self, limit: int = 50) -> list[Trip]:
        with self.db.connect() as conn:
            rows = conn.execute("SELECT * FROM trips WHERE owner_id=? ORDER BY created_at DESC LIMIT ?", (current_actor().user_id, limit)).fetchall()
        return [self._row_to_trip(row) for row in rows]

    def save_trip(self, trip: Trip) -> Trip:
        from app.workflow.revision_scope import revision_trip, save_revision_trip
        branch = revision_trip()
        if branch and branch.id == trip.id and branch.owner_id == current_actor().user_id:
            if trip.accepted_version_id != branch.accepted_version_id:
                raise ConflictError("独立提案不能修改正式版本")
            return save_revision_trip(trip.model_copy(deep=True))
        current = self.require_trip(trip.id)
        if getattr(self, "java_publication_managed", False) and trip.accepted_version_id != current.accepted_version_id:
            raise ConflictError("正式版本指针只能应用 Java 的提交决定", code="java_publication_required")
        trip.updated_at = datetime.now().replace(microsecond=0)
        with self.db.connect() as conn:
            conn.execute(
                """UPDATE trips SET title=?, stage=?, requirements_json=?, requirements_confirmed=?,
                accepted_version_id=?, pending_action_json=?, last_run_id=?, offline_mode=?,
                last_error=?, updated_at=? WHERE id=? AND owner_id=?""",
                (
                    trip.title,
                    trip.stage.value,
                    _json(trip.requirements.model_dump(mode="json")),
                    int(trip.requirements_confirmed),
                    trip.accepted_version_id,
                    _json(trip.pending_action) if trip.pending_action else None,
                    trip.last_run_id,
                    int(trip.offline_mode),
                    trip.last_error,
                    _iso(trip.updated_at),
                    trip.id,
                    current_actor().user_id,
                ),
            )
        return trip

    # ---------- evidence ----------
    def save_evidence(self, items: Sequence[Evidence]) -> None:
        from app.workflow.revision_scope import revision_branch
        branch = revision_branch()
        for trip_id in {item.trip_id for item in items}:
            self.require_trip(trip_id)
        with self.db.connect() as conn:
            for item in items:
                if branch and item.trip_id == branch.trip.id and item.id in branch.evidence:
                    continue
                conn.execute(
                    """INSERT INTO evidence (id, trip_id, run_id, payload_json, created_at) VALUES (?,?,?,?,?)
                    ON CONFLICT(id) DO UPDATE SET trip_id=excluded.trip_id,run_id=excluded.run_id,
                    payload_json=excluded.payload_json,created_at=excluded.created_at""",
                    (item.id, item.trip_id, item.payload.get("_run_id", ""), _json(item.model_dump(mode="json")), _iso(item.retrieved_at)),
                )

    def list_evidence(self, trip_id: str) -> list[Evidence]:
        self.require_trip(trip_id)
        with self.db.connect() as conn:
            rows = conn.execute("SELECT payload_json FROM evidence WHERE trip_id = ? ORDER BY created_at", (trip_id,)).fetchall()
        return [self.sanitize_evidence(Evidence.model_validate(json.loads(row["payload_json"]))) for row in rows]

    def get_evidence(self, evidence_id: str) -> Evidence | None:
        from app.workflow.revision_scope import revision_branch
        branch = revision_branch()
        if branch and branch.trip.owner_id == current_actor().user_id and evidence_id in branch.evidence:
            return branch.evidence[evidence_id].model_copy(deep=True)
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT e.payload_json FROM evidence e JOIN trips t ON t.id=e.trip_id WHERE e.id=? AND t.owner_id=?",
                (evidence_id, current_actor().user_id),
            ).fetchone()
        return self.sanitize_evidence(Evidence.model_validate(json.loads(row["payload_json"]))) if row else None

    def sanitize_evidence(self, evidence: Evidence) -> Evidence:
        """引用失效时保留历史占位，移除旧正文；检查点恢复也必须经过此方法。"""
        if evidence.kind == "place_info":
            from app.places.query import PlaceInfoService
            from app.domain.models import EvidenceStatus, FactType
            trip = self.get_trip(evidence.trip_id)
            counts = {"成人": trip.requirements.travelers.adults, "儿童": trip.requirements.travelers.children,
                      "婴儿": trip.requirements.travelers.infants} if trip else None
            if counts != evidence.payload.get("group_counts") or not PlaceInfoService(self.db).reference_available(evidence.payload):
                return evidence.model_copy(update={"status": EvidenceStatus.UNKNOWN, "fact_type": FactType.UNVERIFIED,
                    "summary": "公共景点事实已变化或失效", "citation": "来源已变化，请重新查询",
                    "payload": {"place_id": evidence.payload.get("place_id"), "source_unavailable": True}})
            return evidence
        if evidence.kind != "document":
            return evidence
        from app.retrieval.repository import KnowledgeRepository
        from app.domain.models import EvidenceStatus
        document_id = evidence.payload.get("document_id")
        version = evidence.payload.get("document_version", 1)
        if document_id and KnowledgeRepository(self.db).reference_available(
            current_actor(), document_id, version, evidence.payload.get("chunk_id"), trip_id=evidence.trip_id
        ):
            return evidence
        return evidence.model_copy(update={
            "summary": "来源已删除、已更新或不可访问", "citation": "来源已失效",
            "status": EvidenceStatus.UNKNOWN,
            "payload": {"document_id": document_id, "document_version": version, "source_unavailable": True},
        })

    # ---------- versions ----------
    def next_version_number(self, trip_id: str) -> int:
        self.require_trip(trip_id)
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(version_number), 0) AS n FROM versions WHERE trip_id = ?",
                (trip_id,),
            ).fetchone()
        return int(row["n"]) + 1

    def save_version(self, version: ItineraryVersion) -> ItineraryVersion:
        self.require_trip(version.trip_id)
        if getattr(self, "java_publication_managed", False):
            if version.status.value in {"accepted", "superseded"}:
                raise ConflictError("Python 只生成候选版本，正式快照由 Java 管理", code="java_publication_required")
            with self.db.connect() as conn:
                protected = conn.execute("SELECT 1 FROM versions WHERE trip_id=? AND (id=? OR version_number=?) AND status IN ('accepted','superseded')",
                    (version.trip_id,version.id,version.version_number)).fetchone()
            if protected:
                raise ConflictError("不能覆盖 Java 已提交的版本投影", code="java_publication_required")
        with self.db.connect() as conn:
            try:
                conn.execute(
                    """INSERT INTO versions
                    (id, trip_id, version_number, status, base_version_id, payload_json, created_at)
                    VALUES (?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET trip_id=excluded.trip_id,
                    version_number=excluded.version_number,status=excluded.status,base_version_id=excluded.base_version_id,
                    payload_json=excluded.payload_json,created_at=excluded.created_at""",
                    (
                        version.id,
                        version.trip_id,
                        version.version_number,
                        version.status.value,
                        version.base_version_id,
                        _json(version.model_dump(mode="json")),
                        _iso(version.created_at),
                    ),
                )
            except INTEGRITY_ERRORS as exc:
                # 唯一索引兜底：并发分配版本号时必须显式失败，不能静默产生两个 v1。
                raise ConflictError("版本号已被占用，请重试本次操作") from exc
        return version

    def get_version(self, version_id: str) -> ItineraryVersion | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT v.payload_json,v.status FROM versions v JOIN trips t ON t.id=v.trip_id WHERE v.id=? AND t.owner_id=?",
                (version_id, current_actor().user_id),
            ).fetchone()
        # 正式提交会原子更新旧版本的状态列；正文快照可能仍写着 accepted。
        # 读取统一以状态列为准，避免历史引用把已替代版本再次标成当前接受版本。
        return ItineraryVersion.model_validate({**json.loads(row["payload_json"]), "status": row["status"]}) if row else None

    def get_accepted_version(self, trip_id: str) -> ItineraryVersion | None:
        self.require_trip(trip_id)
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT payload_json FROM versions WHERE trip_id = ? AND status = 'accepted' ORDER BY version_number DESC LIMIT 1",
                (trip_id,),
            ).fetchone()
        return ItineraryVersion.model_validate(json.loads(row["payload_json"])) if row else None

    def list_versions(self, trip_id: str) -> list[ItineraryVersion]:
        self.require_trip(trip_id)
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT payload_json,status FROM versions WHERE trip_id = ? ORDER BY version_number, created_at", (trip_id,)
            ).fetchall()
        # 列表与单条读取使用相同的当前状态，正文仍保留原来的不可变计划内容。
        return [ItineraryVersion.model_validate({**json.loads(row["payload_json"]), "status": row["status"]}) for row in rows]

    def set_version_status(self, version_id: str, status: VersionStatus) -> None:
        if getattr(self, "java_publication_managed", False):
            existing = self.get_version(version_id)
            if status.value in {"accepted", "superseded"} or (existing and existing.status.value in {"accepted", "superseded"}):
                raise ConflictError("正式版本状态只能应用 Java 的提交决定", code="java_publication_required")
        if not self.get_version(version_id):
            raise NotFoundError("行程版本不存在或无权访问")
        with self.db.connect() as conn:
            row = conn.execute("SELECT payload_json FROM versions WHERE id = ?", (version_id,)).fetchone()
            if not row:
                return
            payload = json.loads(row["payload_json"])
            payload["status"] = status.value
            conn.execute(
                "UPDATE versions SET status = ?, payload_json = ? WHERE id = ?",
                (status.value, _json(payload), version_id),
            )

    def accept_version(self, trip_id: str, version: ItineraryVersion) -> ItineraryVersion:
        """事务内接受草稿版本，并作废旧版本。"""
        if getattr(self, "java_publication_managed", False):
            raise ConflictError("正式提交权属于 Java，Python 仅接受版本投影", code="java_publication_required")
        self.require_trip(trip_id)
        if version.trip_id != trip_id or not self.get_version(version.id):
            raise NotFoundError("行程版本不属于当前旅行")
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            # 与正式保存共用写锁，阻止检查通过后、提交前管理员恰好撤回公共来源。
            self._require_public_facts_current(trip_id, version.days)
            from app.tools.transport_freshness import require_snapshot
            require_snapshot(conn, trip_id, version)
            conn.execute(
                "UPDATE versions SET status = 'superseded' WHERE trip_id = ? AND status = 'accepted'",
                (trip_id,),
            )
            version.status = VersionStatus.ACCEPTED
            conn.execute(
                "UPDATE versions SET status = 'accepted', payload_json = ? WHERE id = ?",
                (_json(version.model_dump(mode="json")), version.id),
            )
            conn.execute(
                "UPDATE trips SET accepted_version_id = ?, stage = 'accepted', pending_action_json = NULL, updated_at = ? WHERE id = ?",
                (version.id, _iso(datetime.now().replace(microsecond=0)), trip_id),
            )
        return version

    def commit_proposal(
        self,
        *,
        trip_id: str,
        proposal: ChangeProposal,
        new_version: ItineraryVersion,
        expected_accepted_version_id: str | None,
    ) -> tuple[bool, str]:
        """原子提交提案：校验基准版本仍是当前正式版本。"""
        if getattr(self, "java_publication_managed", False):
            raise ConflictError("正式提交权属于 Java，Python 仅接受版本投影", code="java_publication_required")
        self.require_trip(trip_id)
        if proposal.trip_id != trip_id or new_version.trip_id != trip_id:
            raise NotFoundError("提案或行程版本不属于当前旅行")
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT accepted_version_id FROM trips WHERE id = ?", (trip_id,)).fetchone()
            current = row["accepted_version_id"] if row else None
            if current != expected_accepted_version_id or current != proposal.base_version_id:
                conn.execute(
                    "UPDATE proposals SET status = 'conflict', payload_json = ? WHERE id = ?",
                    (
                        _json(
                            {**proposal.model_dump(mode="json"), "status": ProposalStatus.CONFLICT.value}
                        ),
                        proposal.id,
                    ),
                )
                return False, "版本冲突：提案基于旧版本，当前正式行程已变化"
            self._require_public_facts_current(trip_id, new_version.days)
            from app.tools.transport_freshness import require_snapshot
            require_snapshot(conn, trip_id, new_version)
            conn.execute(
                "UPDATE versions SET status = 'superseded' WHERE trip_id = ? AND status = 'accepted'",
                (trip_id,),
            )
            new_version.status = VersionStatus.ACCEPTED
            conn.execute(
                "UPDATE versions SET status = 'accepted', payload_json = ? WHERE id = ?",
                (_json(new_version.model_dump(mode="json")), new_version.id),
            )
            conn.execute(
                "UPDATE proposals SET status = 'accepted', payload_json = ? WHERE id = ?",
                (
                    _json({**proposal.model_dump(mode="json"), "status": ProposalStatus.ACCEPTED.value}),
                    proposal.id,
                ),
            )
            conn.execute(
                "UPDATE trips SET accepted_version_id = ?, stage = 'accepted', pending_action_json = NULL, updated_at = ? WHERE id = ?",
                (new_version.id, _iso(datetime.now().replace(microsecond=0)), trip_id),
            )
        return True, ""

    def _require_public_facts_current(self, trip_id, days):
        """正式版本提交的公共规则底线，仓储直接调用也不能绕过，且不请求外部服务。"""
        from app.places.planning import validate_public_places
        from app.domain.models import Severity
        trip = self.require_trip(trip_id)
        issues, _ = validate_public_places(trip.requirements, days, self.list_evidence(trip_id), self.db, trip_id=trip_id)
        errors = [item for item in issues if item.severity == Severity.ERROR]
        if errors:
            raise ConflictError("公共景点事实已变化或安排不符合当前规则，请重新规划后确认",
                                details=[item.model_dump(mode="json") for item in errors])

    # ---------- proposals ----------
    def save_proposal(self, proposal: ChangeProposal) -> ChangeProposal:
        self.require_trip(proposal.trip_id)
        with self.db.connect() as conn:
            conn.execute(
                """INSERT INTO proposals
                (id, trip_id, base_version_id, status, payload_json, created_at)
                VALUES (?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET trip_id=excluded.trip_id,
                base_version_id=excluded.base_version_id,status=excluded.status,
                payload_json=excluded.payload_json,created_at=excluded.created_at""",
                (
                    proposal.id,
                    proposal.trip_id,
                    proposal.base_version_id,
                    proposal.status.value,
                    _json(proposal.model_dump(mode="json")),
                    _iso(proposal.created_at),
                ),
            )
        return proposal

    def get_proposal(self, proposal_id: str) -> ChangeProposal | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT p.payload_json FROM proposals p JOIN trips t ON t.id=p.trip_id WHERE p.id=? AND t.owner_id=?",
                (proposal_id, current_actor().user_id),
            ).fetchone()
        return ChangeProposal.model_validate(json.loads(row["payload_json"])) if row else None

    def list_proposals(self, trip_id: str) -> list[ChangeProposal]:
        self.require_trip(trip_id)
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT payload_json FROM proposals WHERE trip_id = ? ORDER BY created_at", (trip_id,)
            ).fetchall()
        return [ChangeProposal.model_validate(json.loads(row["payload_json"])) for row in rows]

    def set_proposal_status(self, proposal_id: str, status: ProposalStatus) -> None:
        if not self.get_proposal(proposal_id):
            raise NotFoundError("修改提案不存在或无权访问")
        with self.db.connect() as conn:
            row = conn.execute("SELECT payload_json FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
            if not row:
                return
            payload = json.loads(row["payload_json"])
            payload["status"] = status.value
            conn.execute(
                "UPDATE proposals SET status = ?, payload_json = ? WHERE id = ?",
                (status.value, _json(payload), proposal_id),
            )

    # ---------- documents: 兼容旧调用，统一读取新知识库 ----------
    @staticmethod
    def _knowledge_record(doc) -> DocumentRecord:
        """把新正文视图转换成旧工作流字段；版本信息仍完整保留。"""
        return DocumentRecord(
            id=doc.id, trip_id=doc.trip_id or "", title=doc.title, kind=doc.kind,
            source=doc.source_kind, content=doc.content, published_at=doc.published_at,
            source_url=doc.source_url,
            created_at=doc.created_at, chunk_count=len(doc.chunks), version=doc.version,
            index_status=doc.index_status,
            visibility=doc.visibility,
        )

    def list_documents(self, trip_id: str, *, include_general: bool = False) -> list[DocumentRecord]:
        """旅行列表默认只含该旅行资料；检索可显式包含本人的通用资料。"""
        from app.retrieval.repository import KnowledgeRepository
        kb = KnowledgeRepository(self.db)
        actor = current_actor()
        return [self._knowledge_record(kb.get(actor, item.id))
                for item in kb.list(actor, trip_id=trip_id, include_general=include_general)]

    def get_document(self, document_id: str) -> DocumentRecord | None:
        """旧入口同样经过所有者校验，不再读取遗留 documents 表。"""
        from app.retrieval.repository import KnowledgeRepository
        try:
            return self._knowledge_record(KnowledgeRepository(self.db).get(current_actor(), document_id))
        except NotFoundError:
            return None

    def list_chunks(self, document_id: str) -> list[dict[str, Any]]:
        """只返回当前正文版本的片段，更新后旧片段立即退出兼容检索。"""
        from app.retrieval.repository import KnowledgeRepository
        doc = KnowledgeRepository(self.db).get(current_actor(), document_id)
        return [c.model_dump() for c in doc.chunks]

    def list_trip_chunks(self, trip_id: str) -> list[dict[str, Any]]:
        """通过同一权限适配层展开旅行资料，避免新旧 SQL 各维护一套规则。"""
        return [{**chunk, "title": doc.title, "published_at": _iso(doc.published_at)}
                for doc in self.list_documents(trip_id) for chunk in self.list_chunks(doc.id)]

    # ---------- memory ----------
    @staticmethod
    def _memory_values(memory: PreferenceMemory) -> tuple[Any, ...]:
        """SQL 字段顺序集中维护，条件 JSON 稳定序列化以便一致地恢复领域对象。"""
        return (
            memory.owner_id, memory.key, memory.value, memory.status.value,
            memory.subject, memory.scope.value, memory.scope_value,
            json.dumps(memory.conditions.model_dump(exclude_none=True), ensure_ascii=False, sort_keys=True),
            memory.strength.value, memory.source_kind, memory.source_text, memory.trip_id,
            memory.source_run_id, memory.version, memory.supersedes_version,
            _iso(memory.expires_at), _iso(memory.created_at),
            _iso(memory.updated_at), _iso(memory.confirmed_at),
        )

    def add_memory(self, memory: PreferenceMemory) -> PreferenceMemory:
        """只保存经过上层策略检查的记录，不包含任何偏好类别的业务规则。"""
        with self._memory_connection() as conn:
            conn.execute(
                """INSERT INTO memories
                (id, owner_id, key, value, status, subject, scope, scope_value,
                 conditions_json, strength, source_kind, source_text, trip_id,
                 source_run_id, version, supersedes_version, expires_at,
                 created_at, updated_at, confirmed_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (memory.id, *self._memory_values(memory)),
            )
        return memory

    def _row_to_memory(self, row: sqlite3.Row) -> PreferenceMemory:
        return PreferenceMemory.model_validate(
            {
                "id": row["id"],
                "owner_id": row["owner_id"],
                "key": row["key"],
                "value": row["value"],
                "status": row["status"],
                "subject": row["subject"],
                "scope": row["scope"],
                "scope_value": row["scope_value"],
                "conditions": json.loads(row["conditions_json"]),
                "strength": row["strength"],
                "source_kind": row["source_kind"],
                "source_text": row["source_text"],
                "source_run_id": row["source_run_id"],
                "trip_id": row["trip_id"],
                "version": row["version"],
                "supersedes_version": row["supersedes_version"],
                "expires_at": row["expires_at"],
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
                "confirmed_at": row["confirmed_at"],
            }
        )

    def list_memories(self, status: str | None = None, *, owner_id: str = "local_user") -> list[PreferenceMemory]:
        with self._memory_connection() as conn:
            if status:
                rows = conn.execute("SELECT * FROM memories WHERE owner_id=? AND status=? ORDER BY created_at DESC", (owner_id, status)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM memories WHERE owner_id=? ORDER BY created_at DESC", (owner_id,)).fetchall()
        return [self._row_to_memory(row) for row in rows]

    def list_memories_for_retrieval(
        self,
        *,
        owner_id: str,
        trip_id: str | None = None,
        destination_city: str = "",
        subjects: Sequence[str] = ("self",),
    ) -> list[PreferenceMemory]:
        """检索专用预过滤：把"肯定不适用"的记录留在 SQL 里，减少进入评分的记录数。

        范围条件刻意对"未知上下文"放行：

        * `destination_city=""` 时保留全部 destination 记录——它们要作为"条件未知"
          返回给用户澄清，不能在这里被当成不匹配删掉；
        * `trip_id is None` 时同理保留 trip 记录。

        过期判断不在 SQL 做：检索层要按原因计数（诊断），把 expired 计入 excluded。
        排序加 `id` 作为次序键，避免同一秒创建的多条记录顺序不稳定。
        """
        placeholders = ",".join("?" for _ in subjects)
        query = f"""
            SELECT * FROM memories
            WHERE owner_id = ? AND status = ?
              AND subject IN ({placeholders})
              AND (
                    scope = 'global'
                 OR (scope = 'destination' AND (? = '' OR scope_value = ?))
                 OR (scope = 'trip' AND (CAST(? AS TEXT) IS NULL OR scope_value = ?))
              )
            ORDER BY created_at DESC, id ASC
        """
        params: list[Any] = [owner_id, MemoryStatus.CONFIRMED.value, *subjects]
        params.extend([destination_city, destination_city, trip_id, trip_id])
        with self._memory_connection() as conn:
            rows = conn.execute(query, tuple(params)).fetchall()
        return [self._row_to_memory(row) for row in rows]

    def get_memory(self, memory_id: str, *, owner_id: str = "local_user") -> PreferenceMemory | None:
        with self._memory_connection() as conn:
            row = conn.execute("SELECT * FROM memories WHERE id=? AND owner_id=?", (memory_id, owner_id)).fetchone()
        return self._row_to_memory(row) if row else None

    def update_memory(
        self, memory: PreferenceMemory, *, expected_version: int, archive_previous: bool = False,
    ) -> PreferenceMemory:
        """条件更新与旧内容快照原子保存；冲突判断由上层在同一事务中先完成。"""
        memory.updated_at = now_local()
        memory.version = expected_version + 1
        with self.memory_transaction() as tx, tx._memory_connection() as conn:
            previous = tx.get_memory(memory.id, owner_id=memory.owner_id)
            if not previous or previous.version != expected_version:
                raise ConflictError("记忆已被其他操作更新，请刷新后重试")
            if archive_previous:
                # 保存旧内容及当时来源，再标明后继版本；任何一步失败都会整体回滚。
                memory.supersedes_version = previous.version
                conn.execute(
                    """INSERT INTO memory_revisions
                    (memory_id, version, record_json, superseded_by_version, archived_at)
                    VALUES (?,?,?,?,?)""",
                    (memory.id, previous.version, previous.model_dump_json(),
                     memory.version, _iso(memory.updated_at)),
                )
            cursor = conn.execute(
                """UPDATE memories SET
                key=?, value=?, status=?, subject=?, scope=?, scope_value=?,
                conditions_json=?, strength=?, source_text=?, source_kind=?, source_run_id=?,
                version=?, supersedes_version=?, expires_at=?,
                updated_at=?, confirmed_at=?
                WHERE id=? AND owner_id=? AND version=?""",
                (memory.key, memory.value, memory.status.value, memory.subject,
                 memory.scope.value, memory.scope_value,
                 json.dumps(memory.conditions.model_dump(exclude_none=True), ensure_ascii=False, sort_keys=True),
                 memory.strength.value, memory.source_text, memory.source_kind, memory.source_run_id,
                 memory.version, memory.supersedes_version,
                 _iso(memory.expires_at), _iso(memory.updated_at), _iso(memory.confirmed_at),
                 memory.id, memory.owner_id, expected_version),
            )
            if cursor.rowcount != 1:
                raise ConflictError("记忆已被其他操作更新，请刷新后重试")
        return memory

    def memory_history(self, memory_id: str, *, owner_id: str = "local_user") -> list[MemoryRevision]:
        """历史快照必须通过当前记录的所有者校验，不能单靠 ID 读取他人历史。"""
        with self._memory_connection() as conn:
            rows = conn.execute(
                """SELECT r.* FROM memory_revisions r JOIN memories m ON m.id=r.memory_id
                WHERE r.memory_id=? AND m.owner_id=? ORDER BY r.version DESC""",
                (memory_id, owner_id),
            ).fetchall()
        return [MemoryRevision(
            record=PreferenceMemory.model_validate_json(row["record_json"]),
            superseded_by_version=row["superseded_by_version"], archived_at=row["archived_at"],
        ) for row in rows]

    def delete_memory(self, memory_id: str, *, owner_id: str = "local_user", expected_version: int | None = None) -> bool:
        """用户删除直接移除正文；后续检索必须以此表重新核对有效性。"""
        with self._memory_connection() as conn:
            if expected_version is None:
                cursor = conn.execute("DELETE FROM memories WHERE id=? AND owner_id=?", (memory_id, owner_id))
            else:
                cursor = conn.execute(
                    "DELETE FROM memories WHERE id=? AND owner_id=? AND version=?",
                    (memory_id, owner_id, expected_version),
                )
        return cursor.rowcount > 0

    # ---------- events ----------
    def add_event(self, event: RunEvent) -> RunEvent:
        self.require_trip(event.trip_id)
        with self.db.connect() as conn:
            if not event.seq:
                row = conn.execute(
                    "SELECT COALESCE(MAX(seq), 0) AS m FROM events WHERE trip_id = ?", (event.trip_id,)
                ).fetchone()
                event.seq = int(row["m"]) + 1
            cursor = conn.execute(
                """INSERT INTO events
                (run_id, trip_id, seq, agent, event_type, status, summary, payload_json, duration_ms, created_at)
                VALUES (?,?,?,?,?,?,?,?,?,?) RETURNING id""",
                (
                    event.run_id,
                    event.trip_id,
                    event.seq,
                    event.agent,
                    event.event_type,
                    event.status,
                    event.summary,
                    _json(event.payload),
                    event.duration_ms,
                    _iso(event.created_at),
                ),
            )
            event.id = int(cursor.fetchone()[0])
        return event

    def list_events(self, trip_id: str, after_id: int | None = None, limit: int = 500) -> list[RunEvent]:
        self.require_trip(trip_id)
        with self.db.connect() as conn:
            if after_id:
                rows = conn.execute(
                    "SELECT * FROM events WHERE trip_id = ? AND id > ? ORDER BY id LIMIT ?",
                    (trip_id, after_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM events WHERE trip_id = ? ORDER BY id LIMIT ?", (trip_id, limit)
                ).fetchall()
        return [
            RunEvent(
                id=row["id"],
                run_id=row["run_id"],
                trip_id=row["trip_id"],
                seq=row["seq"],
                agent=row["agent"],
                event_type=row["event_type"],
                status=row["status"],
                summary=row["summary"],
                payload=json.loads(row["payload_json"]),
                duration_ms=row["duration_ms"],
                created_at=row["created_at"],
            )
            for row in rows
        ]

    # ---------- runs ----------
    def create_run(self, run_id: str, trip_id: str, mode: str, prompt_version: str) -> None:
        self.require_trip(trip_id)
        with self.db.connect() as conn:
            conn.execute(
                """INSERT INTO runs (id, trip_id, status, mode, prompt_version, started_at)
                VALUES (?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET status=excluded.status,
                mode=excluded.mode,prompt_version=excluded.prompt_version,started_at=excluded.started_at""",
                (run_id, trip_id, "running", mode, prompt_version, _iso(datetime.now().replace(microsecond=0))),
            )

    def increment_run(self, run_id: str, *, model_calls: int = 0, tool_calls: int = 0,
                      prompt_tokens: int = 0, completion_tokens: int = 0) -> None:
        if not self.get_run(run_id):
            raise NotFoundError("运行不存在或无权访问")
        with self.db.connect() as conn:
            conn.execute(
                """UPDATE runs SET model_calls = model_calls + ?, tool_calls = tool_calls + ?,
                prompt_tokens = prompt_tokens + ?, completion_tokens = completion_tokens + ? WHERE id = ?""",
                (model_calls, tool_calls, prompt_tokens, completion_tokens, run_id),
            )

    def mark_run_running(self, run_id: str) -> None:
        if not self.get_run(run_id):
            raise NotFoundError("运行不存在或无权访问")
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE runs SET status = 'running', finished_at = NULL WHERE id = ?",
                (run_id,),
            )

    def finish_run(self, run_id: str, status: str, error: str | None = None) -> None:
        if not self.get_run(run_id):
            raise NotFoundError("运行不存在或无权访问")
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE runs SET status = ?, finished_at = ?, error = ? WHERE id = ?",
                (status, _iso(datetime.now().replace(microsecond=0)), error, run_id),
            )

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT r.* FROM runs r JOIN trips t ON t.id=r.trip_id WHERE r.id=? AND t.owner_id=?",
                (run_id, current_actor().user_id),
            ).fetchone()
        return dict(row) if row else None

    def list_runs(self, trip_id: str, limit: int = 20) -> list[dict[str, Any]]:
        self.require_trip(trip_id)
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM runs WHERE trip_id = ? ORDER BY started_at DESC LIMIT ?", (trip_id, limit)
            ).fetchall()
        return [dict(row) for row in rows]


def conn_chunk_count(row: sqlite3.Row) -> int:
    keys = row.keys()
    return int(row["chunk_count"]) if "chunk_count" in keys else 0
