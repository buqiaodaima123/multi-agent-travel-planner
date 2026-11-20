"""记忆阶段 3.1 的业务回归：来源、适用范围、生命周期、版本与旧库升级。"""

from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Barrier

import pytest

from app.errors import ConflictError, InputError
from app.memory import MemoryService
from app.storage.db import Database, Repository
from tests.helpers import FULL_REQ


def test_user_save_scope_and_condition_are_not_widened(repo):
    """来源旅行与适用范围独立，条件未知时不能变成全局偏好。"""
    from app.domain.models import Trip

    trip = repo.create_trip(Trip())
    memory = MemoryService(repo)
    record = memory.save_direct(
        key="pace", value="每天最多两个景点", source_text="我带父母时走慢些",
        trip_id=trip.id, scope="destination", scope_value="成都",
        conditions={"party": "with_parents"},
    )
    assert record.trip_id == trip.id
    assert record.scope_value == "成都"
    assert record.status.value == "confirmed"
    assert memory.active_records(trip_id=trip.id, destination_city="成都") == []
    assert memory.active_records(destination_city="杭州", party="with_parents") == []
    assert [item.id for item in memory.active_records(destination_city="成都", party="with_parents")] == [record.id]

    # 只针对一次旅行的记录不能泄漏到另一趟同目的地旅行。
    scoped = memory.save_direct(
        key="hotel_area", value="靠近车站", source_text="这趟临时需要",
        trip_id=trip.id, scope="trip", scope_value=trip.id,
    )
    assert scoped.id not in {item.id for item in memory.active_records(destination_city="成都")}
    assert scoped.id in {item.id for item in memory.active_records(trip_id=trip.id)}


def test_proposal_confirm_conflict_version_and_deletion(repo):
    """待确认不可使用，同条件节奏冲突须显式编辑；旧版本不能覆盖或删除新值。"""
    memory = MemoryService(repo)
    pending = memory.propose(key="pace", value="轻松节奏", source_text="用户偏好", trip_id=None)
    assert memory.active_records() == []
    assert memory.propose(key="pace", value="轻松节奏", source_text="再次提取", trip_id=None).id == pending.id
    first = memory.confirm(pending.id)
    assert first and first.version == 2 and first.source_kind == "agent_suggestion"

    other = memory.propose(key="pace", value="紧凑节奏", source_text="不确定的新偏好", trip_id=None)
    with pytest.raises(ConflictError):
        memory.confirm(other.id)
    assert memory.get(other.id).status.value == "pending"

    updated = memory.update(first.id, expected_version=first.version, value="适中节奏")
    assert updated and updated.version == 3
    with pytest.raises(ConflictError):
        memory.update(first.id, expected_version=first.version, value="原来的旧请求")
    with pytest.raises(ConflictError):
        memory.delete(first.id, expected_version=first.version)
    assert memory.get(first.id).value == "适中节奏"
    assert memory.delete(first.id, expected_version=updated.version)
    assert memory.get(first.id) is None
    assert memory.active_records() == []


def test_expiry_rejection_owner_and_source_checks(repo):
    """过期或已拒绝内容不生效，工作区隔离与来源旅行检查始终在服务端执行。"""
    alice = MemoryService(repo, owner_id="alice")
    bob = MemoryService(repo, owner_id="bob")
    pending = alice.propose(key="interest", value="自然景观", source_text="候选", trip_id=None)
    assert bob.get(pending.id) is None
    assert bob.list() == []
    assert alice.reject(pending.id).status.value == "rejected"
    with pytest.raises(ConflictError):
        alice.confirm(pending.id)
    with pytest.raises(InputError):
        alice.save_direct(key="interest", value="博物馆", source_text="", trip_id="trip_missing")
    with pytest.raises(InputError):
        alice.save_direct(key="interest", value="博物馆", source_text="", trip_id=None, scope="trip", scope_value="trip_missing")

    future = datetime.now().replace(microsecond=0) + timedelta(days=1)
    saved = alice.save_direct(key="interest", value="博物馆", source_text="", trip_id=None, expires_at=future)
    assert saved.id in {item.id for item in alice.active_records()}
    assert bob.active_records() == []
    # 临时记录过期后即使数据库状态仍为 confirmed，也不能注入 Agent。
    with repo.db.connect() as conn:
        conn.execute("UPDATE memories SET expires_at=? WHERE id=?", ((future - timedelta(days=2)).isoformat(), saved.id))
    assert alice.active_records() == []


def test_existing_memory_table_is_migrated_without_losing_records(tmp_path):
    """已有 v1 数据表首次启动补列，重复启动幂等且原偏好仍可读取。"""
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as conn:
        conn.execute(
            """CREATE TABLE memories (
            id TEXT PRIMARY KEY, key TEXT NOT NULL, value TEXT NOT NULL,
            status TEXT NOT NULL, source_text TEXT NOT NULL DEFAULT '', trip_id TEXT,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL, confirmed_at TEXT)"""
        )
        conn.execute(
            "INSERT INTO memories VALUES (?,?,?,?,?,?,?,?,?)",
            ("mem_old", "pace", "轻松节奏", "confirmed", "旧版确认", None,
             "2026-01-01T00:00:00", "2026-01-01T00:00:00", "2026-01-01T00:00:00"),
        )
    for _ in range(2):
        repo = Repository(Database(path))
        old = MemoryService(repo).get("mem_old")
        assert old and old.value == "轻松节奏"
        assert old.source_kind == "legacy" and old.version == 1
        assert old.scope.value == "global"
    # 旧库升级后的编辑也要能保存快照，不能只保证新增字段可读取。
    memory = MemoryService(repo)
    updated = memory.update("mem_old", expected_version=1, value="适中节奏")
    assert updated.supersedes_version == 1
    assert memory.history("mem_old")[0].record.source_kind == "legacy"


def test_http_explicit_save_and_conditional_update(client):
    """API 用户直接保存、查询和版本编辑；请求不能伪造工作区所有者。"""
    body = {"key": "transport", "value": "少换乘", "source_text": "用户手动填写"}
    denied = client.post("/api/memory", json={**body, "owner_id": "someone_else"})
    assert denied.status_code == 422
    response = client.post("/api/memory", json=body)
    assert response.status_code == 200
    saved = response.json()
    assert saved["status"] == "confirmed" and saved["source_kind"] == "user_direct"
    assert client.get(f"/api/memory/{saved['id']}").json()["value"] == "少换乘"
    updated = client.patch(
        f"/api/memory/{saved['id']}",
        json={"value": "尽量直达", "expected_version": saved["version"]},
    )
    assert updated.status_code == 200 and updated.json()["version"] == 2
    history = client.get(f"/api/memory/{saved['id']}/history")
    assert history.status_code == 200
    assert history.json()["supersedes_version"] == 1
    assert history.json()["revisions"][0]["status"] == "superseded"
    assert history.json()["revisions"][0]["record"]["source_text"] == "用户手动填写"
    stale = client.patch(
        f"/api/memory/{saved['id']}",
        json={"value": "旧请求", "expected_version": saved["version"]},
    )
    assert stale.status_code == 409
    assert client.delete(f"/api/memory/{saved['id']}?expected_version=2").status_code == 200
    assert client.get(f"/api/memory/{saved['id']}").status_code == 404
    assert client.get(f"/api/memory/{saved['id']}/history").status_code == 404


def test_deleted_memory_is_not_reused_after_workflow_resume(service, monkeypatch):
    """检查点可能保留旧文本，但暂停后恢复的规划必须重新读取当前有效记忆。"""
    from app.agents.planner import PlannerAgent

    saved = service.memory.save_direct(
        key="interest", value="喜欢博物馆", source_text="用户明确保存", trip_id=None,
    )
    requirements = {key: value for key, value in FULL_REQ.items() if key != "interests"}
    created = service.create_trip(message="", requirements=requirements)
    assert created["pending_action"]["type"] == "requirements_confirmation"
    hits = service.workflow.get_state(created["trip"]["id"])["memory_context"]["preferences"]
    assert any(hit["memory_id"] == saved.id for hit in hits)
    assert service.memory.delete(saved.id)

    # 用薄包装观察真正传给规划 Agent 的输入，不改规划结果或离线 fixture。
    observed: list[dict] = []
    actual_plan = PlannerAgent.plan

    def capture_plan(self, **kwargs):
        observed.append(kwargs["memory_context"])
        return actual_plan(self, **kwargs)

    monkeypatch.setattr(PlannerAgent, "plan", capture_plan)
    resumed = service.respond(created["trip"]["id"], "confirm", {})
    assert resumed["pending_action"]["type"] == "plan_confirmation"
    assert observed and all(not result["preferences"] for result in observed)


def test_expired_records_do_not_block_new_preferences(repo):
    """旧确认项和旧候选到期后均不妨碍新输入，也不会被自动续期。"""
    memory = MemoryService(repo)
    old = memory.save_direct(key="pace", value="轻松节奏", source_text="旧偏好", trip_id=None)
    pending = memory.propose(key="interest", value="自然景观", source_text="旧建议", trip_id=None)
    past = (datetime.now() - timedelta(days=1)).isoformat()
    with repo.db.connect() as conn:
        conn.execute("UPDATE memories SET expires_at=? WHERE id IN (?,?)", (past, old.id, pending.id))
    fresh = memory.save_direct(key="pace", value="紧凑节奏", source_text="新的偏好", trip_id=None)
    new_pending = memory.propose(key="interest", value="自然景观", source_text="新的建议", trip_id=None)
    assert fresh.id != old.id and new_pending.id != pending.id
    assert [item.id for item in memory.active_records()] == [fresh.id]
    assert memory.get(old.id).expires_at is not None


def test_candidate_dedup_preserves_strength_and_expiry(repo):
    """相同文本改变约束性质或有效期必须成为独立待确认建议。"""
    memory = MemoryService(repo)
    base = {"key": "transport", "value": "不坐夜间航班", "source_text": "明确表达", "trip_id": None}
    soft = memory.propose(**base)
    hard = memory.propose(**base, strength="constraint")
    future = datetime.now().replace(microsecond=0) + timedelta(days=7)
    timed = memory.propose(**base, strength="constraint", expires_at=future)
    assert len({soft.id, hard.id, timed.id}) == 3
    assert hard.strength.value == "constraint" and timed.expires_at == future
    assert memory.propose(**base, strength="constraint", expires_at=future).id == timed.id


def test_conflicting_constraints_require_explicit_edit(repo):
    """同属性限制保守拒绝并提示编辑；多值兴趣和独立属性可以共存。"""
    memory = MemoryService(repo)
    first = memory.save_direct(
        key="transport", value="不接受夜间航班", source_text="原限制", trip_id=None, strength="constraint",
    )
    with pytest.raises(ConflictError) as error:
        memory.save_direct(
            key="transport", value="只接受夜间航班", source_text="相反限制", trip_id=None, strength="constraint",
        )
    assert error.value.code == "memory_conflict"
    assert error.value.details["existing_memory_id"] == first.id
    # 对于同一大类下确实独立的限制，要求用细属性表达，避免猜测兼容性。
    memory.save_direct(key="transport_transfers", value="不换乘", source_text="", trip_id=None, strength="constraint")
    memory.save_direct(key="interest", value="自然景观", source_text="", trip_id=None)
    museum = memory.save_direct(key="interest", value="博物馆", source_text="", trip_id=None)
    with pytest.raises(ConflictError):
        memory.update(museum.id, expected_version=museum.version, key="transport", strength="constraint")
    assert memory.get(museum.id).key == "interest" and memory.history(museum.id) == []


def test_content_revisions_preserve_sources_and_delete_as_one_memory(repo):
    """修改保留当时原文与来源运行，旧内容不可重新激活，删除覆盖全部快照。"""
    from app.domain.models import Trip

    trip = repo.create_trip(Trip())
    repo.create_run("run_memory_source", trip.id, "offline_demo", "v2")
    memory = MemoryService(repo)
    pending = memory.propose(
        key="pace", value="轻松节奏", source_text="请记住我平时喜欢慢一些", trip_id=trip.id,
        source_run_id="run_memory_source",
    )
    saved = memory.confirm(pending.id)
    second = memory.update(saved.id, expected_version=saved.version, value="适中节奏")
    third = memory.update(saved.id, expected_version=second.version, value="紧凑节奏")
    assert third.id == saved.id and third.supersedes_version == second.version
    revisions = memory.history(saved.id)
    assert [item.record.version for item in revisions] == [second.version, saved.version]
    assert [item.superseded_by_version for item in revisions] == [third.version, second.version]
    assert revisions[-1].record.source_text == "请记住我平时喜欢慢一些"
    assert revisions[-1].record.source_run_id == "run_memory_source"
    assert third.source_kind == "user_edit" and third.source_run_id is None
    assert MemoryService(repo, owner_id="other_user").history(saved.id) == []
    assert memory.update(saved.id, expected_version=third.version, value=third.value).version == third.version
    assert [item.value for item in memory.active_records()] == ["紧凑节奏"]
    assert memory.delete(saved.id, expected_version=third.version)
    assert memory.history(saved.id) == []
    with repo.db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM memory_revisions").fetchone()[0] == 0


def test_failed_edit_rolls_back_snapshot_and_current_record(repo):
    """模拟快照插入后主记录更新失败，两者必须一起回滚。"""
    memory = MemoryService(repo)
    saved = memory.save_direct(key="interest", value="自然景观", source_text="原文", trip_id=None)
    with repo.db.connect() as conn:
        conn.execute(
            """CREATE TRIGGER fail_memory_update BEFORE UPDATE ON memories
            WHEN NEW.value='reject_change'
            BEGIN SELECT RAISE(ABORT, 'simulated write failure'); END"""
        )
    with pytest.raises(sqlite3.IntegrityError):
        memory.update(saved.id, expected_version=saved.version, value="reject_change")
    assert memory.get(saved.id).value == "自然景观"
    assert memory.get(saved.id).version == saved.version
    assert memory.history(saved.id) == []


def test_concurrent_conflict_checks_allow_only_one_exclusive_preference(repo):
    """两个请求同时保存相反节奏，策略检查与写入的事务必须串行生效。"""
    memory = MemoryService(repo)
    ready = Barrier(2)

    def save(value):
        """同步起跑模拟并发请求，记录业务拒绝而不吞掉其他错误。"""
        ready.wait(timeout=5)
        try:
            memory.save_direct(key="pace", value=value, source_text="并发保存", trip_id=None)
            return "saved"
        except ConflictError:
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(save, ["轻松节奏", "紧凑节奏"]))
    assert sorted(results) == ["conflict", "saved"]
    assert len(memory.active_records()) == 1


def test_workflow_proposals_keep_source_run_and_conditions(service):
    """协调 Agent 仍只提建议，同时保留条件与本次实际来源运行。"""
    created = service.create_trip(message="请记住我带父母时喜欢轻松节奏", requirements=FULL_REQ)
    candidates = service.memory.list("pending")
    assert len(candidates) == 1
    assert candidates[0].source_run_id == created["trip"]["last_run_id"]
    assert candidates[0].conditions.party == "with_parents"
    assert service.memory.active_records() == []
