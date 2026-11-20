"""Python prepares validated candidates and projects Java's official decisions."""
from copy import deepcopy
from datetime import datetime, timedelta
import json

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field

from app.domain.models import ItineraryVersion, VersionStatus, TripStage, now_local, new_id
from app.errors import ConflictError, NotFoundError
from app.tools.base import RunContext

router = APIRouter(prefix="/internal/trips", tags=["internal"])


class PrepareRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target_id: str = Field(min_length=1, max_length=100)
    session_id: str | None = Field(default=None, min_length=37, max_length=69, pattern=r"^task_(?:[a-f0-9]{32}|[a-f0-9]{64})$")


class ProjectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    publication_id: str = Field(min_length=1, max_length=100)
    receipt_id: str = Field(min_length=1, max_length=100)
    version: ItineraryVersion


class Publications:
    def __init__(self, service):
        self.service, self.repo, self.workflow = service, service.repo, service.workflow
        with self.repo.db.connect() as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS publication_receipts (
                id TEXT PRIMARY KEY, trip_id TEXT NOT NULL, target_id TEXT NOT NULL,
                base_id TEXT, payload_json TEXT NOT NULL, expires_at TEXT NOT NULL,
                publication_id TEXT, projected INTEGER NOT NULL DEFAULT 0)""")

    def bootstrap(self, trip_id):
        self.repo.require_trip(trip_id)
        return {"versions": [v.model_dump(mode="json") for v in self.repo.list_versions(trip_id)
                            if v.status.value in {"accepted", "superseded"}],
                "current_version_id": self.repo.require_trip(trip_id).accepted_version_id}

    def prepare(self, trip_id, target_id, session_id=None):
        with self.service._condition_lock:
            view = self.service.view(trip_id)
            if self.service.is_planning(trip_id) or view["condition_updates"]["count"]:
                raise ConflictError("请等待规划完成并应用最新条件后再保存")
            pending = view.get("pending_action") or {}
            trip = self.repo.require_trip(trip_id)
            base = self.repo.get_accepted_version(trip_id)
            state = self.workflow.get_state(trip_id)
            raw = view["proposal"] or view["draft"]
            if session_id:
                if pending or raw:
                    raise ConflictError("请先处理当前旅行草案，再确认同行人的提案")
                snapshot = self.workflow.graph.get_state(self.workflow._config(trip_id, thread_id=session_id))
                state = dict(snapshot.values or {})
                proposal = self.repo.get_proposal(target_id)
                if (not proposal or proposal.trip_id != trip_id or proposal.collaboration_session_id != session_id
                    or state.get("trip_id") != trip_id or state.get("proposal_id") != target_id
                    or not any(isinstance(item.value, dict) and item.value.get("proposal_id") == target_id
                               for task in snapshot.tasks for item in task.interrupts)):
                    raise ConflictError("提案候选不存在或已变化，请重新生成")
            else:
                if pending.get("type") not in {"plan_confirmation", "proposal_confirmation"}:
                    raise ConflictError("当前没有可提交的候选方案")
                if not raw or raw["id"] != target_id:
                    raise ConflictError("候选方案已变化，请刷新后确认")
                proposal = self.repo.get_proposal(target_id) if view["proposal"] else None
            if proposal:
                if not base or base.id != proposal.base_version_id:
                    raise ConflictError("提案基于旧版本，不能提交")
                candidate = ItineraryVersion(trip_id=trip_id, version_number=self.repo.next_version_number(trip_id),
                    days=proposal.to_full_itinerary(base), budget=proposal.budget, issues=proposal.issues,
                    summary=proposal.summary, base_version_id=base.id, revision_scope=proposal.scope_day_indexes,
                    requirements_snapshot=trip.requirements.model_dump(mode="json"),
                    prompt_version=proposal.prompt_version, generation_mode=proposal.generation_mode)
            else:
                candidate = ItineraryVersion.model_validate(raw)
                candidate.base_version_id = base.id if base else None
            from app.tools.transport_freshness import refresh_selected, capture_snapshot
            runtime = RunContext(self.repo, trip_id, session_id or trip.last_run_id or "", settings=self.service.settings,
                                 mode="offline" if trip.offline_mode else "real")
            refreshed = refresh_selected(self.service.settings, runtime, trip.requirements, state, days=candidate.days)
            if refreshed["changed"]:
                raise ConflictError("交通报价已变化，请更新方案后重新确认", code="transport_quote_changed")
            state = {**state, **{k: v for k, v in refreshed.items() if k != "changed"}}
            self.workflow._guard_public_accept(trip, candidate.days, state)
            from app.domain.rules import validate_itinerary, has_errors
            options = {}
            if session_id:
                options = {"windows": {int(index): tuple(datetime.fromisoformat(value) for value in bounds)
                                       for index, bounds in state.get("windows", {}).items()},
                           "travel_times": state.get("routes") or {}}
            errors = validate_itinerary(trip.requirements, candidate.days, candidate.budget,
                self.repo.list_evidence(trip_id), base_days=base.days if proposal else None,
                scope_day_indexes=proposal.scope_day_indexes if proposal else None, strict_scope=bool(proposal), **options)
            if has_errors(errors):
                raise ConflictError("候选方案未通过提交前核验", details=[e.model_dump(mode="json") for e in errors if e.severity.value == "error"])
            candidate.transport_snapshot = capture_snapshot(self.repo, trip, candidate.days)
            if session_id:
                candidate.locked_item_ids = [item.id for day in candidate.days for item in day.items if item.locked]
            candidate.status = VersionStatus.DRAFT
            receipt = {"receipt_id": new_id("receipt"), "target_id": target_id,
                "base_version_id": base.id if base else None, "version": candidate.model_dump(mode="json"),
                "requirements": trip.requirements.model_dump(mode="json"),
                "validated_at": now_local().isoformat(), "expires_at": (now_local()+timedelta(minutes=2)).isoformat(),
                "gate": "proposal_gate" if proposal else "plan_gate", "session_id": session_id}
            with self.repo.db.connect() as conn:
                conn.execute("INSERT INTO publication_receipts(id,trip_id,target_id,base_id,payload_json,expires_at) VALUES(?,?,?,?,?,?)",
                    (receipt["receipt_id"], trip_id, target_id, receipt["base_version_id"], json.dumps(receipt, ensure_ascii=False), receipt["expires_at"]))
            return receipt

    def project(self, trip_id, body):
        """Apply only a signed Java decision; no model or supplier call after the official commit."""
        with self.service._condition_lock:
            self.repo.require_trip(trip_id)
            with self.repo.db.connect() as conn:
                row = conn.execute("SELECT * FROM publication_receipts WHERE id=? AND trip_id=?", (body.receipt_id, trip_id)).fetchone()
            if not row:
                raise NotFoundError("核验凭据不存在")
            receipt = json.loads(row["payload_json"])
            expected = deepcopy(receipt["version"])
            expected["status"] = "accepted"
            actual = body.version.model_dump(mode="json")
            if actual != expected or body.version.trip_id != trip_id:
                raise ConflictError("Java 提交内容与已核验候选不一致")
            if row["publication_id"] and row["publication_id"] != body.publication_id:
                raise ConflictError("核验凭据已用于其他正式提交")
            version = body.version
            with self.repo.db.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                current = conn.execute("SELECT accepted_version_id FROM trips WHERE id=?", (trip_id,)).fetchone()[0]
                if row["projected"] and current != version.id:
                    # An old delivery acknowledgement must never rewind a newer checkpoint.
                    return {"publication_id":body.publication_id,"version_id":version.id,"projected":True}
                if not row["projected"]:
                    if current != receipt["base_version_id"]:
                        raise ConflictError("执行投影基准不一致，需恢复同步")
                    conn.execute("UPDATE versions SET status='superseded' WHERE trip_id=? AND status='accepted'", (trip_id,))
                    conn.execute("INSERT INTO versions(id,trip_id,version_number,status,base_version_id,payload_json,created_at) VALUES(?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET status=excluded.status,payload_json=excluded.payload_json",
                        (version.id,trip_id,version.version_number,"accepted",version.base_version_id,json.dumps(actual,ensure_ascii=False),version.created_at.isoformat()))
                    if receipt["gate"] == "proposal_gate":
                        proposal = self.repo.get_proposal(receipt["target_id"])
                        if proposal:
                            payload = proposal.model_dump(mode="json");payload["status"]="accepted"
                            conn.execute("UPDATE proposals SET status='accepted',payload_json=? WHERE id=?", (json.dumps(payload,ensure_ascii=False),proposal.id))
                    conn.execute("UPDATE trips SET accepted_version_id=?,stage='accepted',pending_action_json=NULL,updated_at=? WHERE id=?", (version.id,now_local().isoformat(),trip_id))
                    conn.execute("UPDATE publication_receipts SET publication_id=?,projected=1 WHERE id=?", (body.publication_id,body.receipt_id))
                    content={"stage":"accepted","publication_id":body.publication_id,
                             "outcome":{"action":"accepted","version_id":version.id,"version_number":version.version_number}}
                    conn.execute("""INSERT INTO interactions(id,trip_id,kind,role,status,content_json,references_json,created_at)
                        VALUES(?,?,'workflow_result','system','completed',?,?,?) ON CONFLICT(id) DO NOTHING""",
                        ("interaction_"+body.publication_id,trip_id,json.dumps(content,ensure_ascii=False),
                         json.dumps([{"kind":"version","id":version.id}]),now_local().isoformat()))
            # Retrying after a crash between the transaction and checkpoint update is safe.
            config = self.workflow._config(trip_id)
            updates = {"stage": "accepted", "draft_version_id": None, "proposal_id": None,
                "transport_refresh_required": False, "draft_edit": False, "draft_requirements_changed": False,
                "outcome": {"action":"accepted","version_id":version.id,"version_number":version.version_number}}
            if receipt.get("session_id"):
                branch = self.workflow.graph.get_state(self.workflow._config(trip_id, thread_id=receipt["session_id"]))
                updates.update({key: value for key, value in branch.values.items()
                                if key in {"outbound", "inbound", "transport_plans", "evidence", "days", "budget", "windows", "pois", "restaurants", "weather", "routes"}})
                updates.update(requirements=receipt["requirements"], isolated_revision=False)
            self.workflow.graph.update_state(config, updates, as_node=receipt["gate"])
            self.workflow.graph.invoke(None, config)
            return {"publication_id":body.publication_id,"version_id":version.id,"projected":True}


@router.get("/{trip_id}/publications/bootstrap")
def bootstrap(trip_id: str, request: Request):
    return request.app.state.publications.bootstrap(trip_id)


@router.post("/{trip_id}/publications/prepare")
def prepare(trip_id: str, body: PrepareRequest, request: Request):
    return request.app.state.publications.prepare(trip_id, body.target_id, body.session_id)


@router.post("/{trip_id}/publications/project")
def project(trip_id: str, body: ProjectRequest, request: Request):
    return request.app.state.publications.project(trip_id, body)
