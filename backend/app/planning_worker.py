"""Consume durable Web planning commands. Start with ``python -m app.planning_worker``."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import logging
import os
from pathlib import Path
import re
from threading import Event, Thread, Timer
import time

import pika
import psycopg
from psycopg.rows import dict_row
from pydantic import ValidationError

from app.api.schemas import CollaborationRevisionRequest, MessageRequest, RequirementsUpdateRequest, RespondRequest
from app.api.service import TripService
from app.auth import Actor, actor_scope
from app.config import get_settings
from app.domain.models import Trip
from app.errors import AppError
from app.memory.scope import owner_scope
from app.retrieval.store import DocumentStore
from app.storage.db import Database, Repository
from app.workflow.graph import TripWorkflow
from app.workflow.task_lease import LeaseLost, TaskLease, bind_lease
from app.workflow.telemetry import insert_event


QUEUE = "xingjian.planning.v1"
INTERRUPTED = "规划执行已中断，正式方案保留。请检查条件后重新规划。"
FAILURE = "规划未完成，正式方案保留。请检查条件后重试。"
CANCELLED = "规划已取消，原正式方案保留。"
TIMED_OUT = "规划超过执行时限，原正式方案保留。"
LEASE_SECONDS = 20
HEARTBEAT_SECONDS = 2
MAX_GENERATIONS = 3
log = logging.getLogger(__name__)


def apply_command(service, trip, kind, body, *, recovery=None):
    if recovery and kind != "isolated_revision":
        return service.recover_conditions(trip, recovery)
    if kind == "plan":
        return service.execute_conditions(trip)
    if kind == "message":
        return service.send_message(trip, MessageRequest.model_validate(body).message)
    if kind == "requirements":
        patch = RequirementsUpdateRequest.model_validate(body)
        return service.update_requirements(trip, patch.requirements, continue_run=True)
    if kind == "confirm":
        decision = RespondRequest.model_validate(body)
        return service.respond(trip, decision.action, decision.requirements_patch)
    if kind == "revision":
        return service.begin_collaboration_revision(trip, CollaborationRevisionRequest.model_validate(body), background=False)
    if kind == "isolated_revision":
        command = CollaborationRevisionRequest.model_validate({key: value for key, value in body.items()
                                                               if key not in {"proposal_patch", "session_id"}})
        kwargs = {"recovery": recovery} if recovery else {}
        return service.workflow.start_isolated_revision(trip, command.base_version_id, command.scope_day_indexes,
                                                        command.instruction, body["session_id"], **kwargs)
    raise ValueError("Unsupported planning command")


def result_state(task, result):
    if task["kind"] in {"revision", "isolated_revision"}:
        if result.get("status") == "reviewing" and result.get("target_id"):
            return "awaiting_confirmation", result["target_id"], None
        return "failed", None, result.get("error") or FAILURE
    candidate = result.get("proposal") or result.get("draft") or {}
    pending = result.get("pending_action") or {}
    if candidate.get("id") and candidate["id"] != task["previous_target_id"] and pending.get("type") in {"plan_confirmation", "proposal_confirmation"}:
        return "awaiting_confirmation", candidate["id"], None
    if pending.get("type") in {"clarification", "requirements_confirmation"} or task["kind"] == "message" and not pending:
        return "needs_input", None, None
    if task["kind"] == "message" and candidate.get("id") == task["previous_target_id"]:
        return "needs_input", None, None
    return "failed", None, pending.get("message") or (result.get("trip") or {}).get("last_error") or FAILURE


class Worker:
    def __init__(self, service, dsn):
        self.service = service
        self.dsn = dsn

    def connect(self):
        return psycopg.connect(self.dsn, autocommit=True, row_factory=dict_row, connect_timeout=5,
                               options="-c statement_timeout=5000 -c lock_timeout=5000")

    def run(self, task_id, deadline=900):
        with closing(self.connect()) as conn:
            task = conn.execute("""
                SELECT t.*,d.payload_json,d.revision_id,d.restore_json,s.current_version_id,s.owner_id
                FROM public.planning_task t JOIN public.planning_dispatch d ON d.task_id=t.id
                JOIN public.shared_trip s ON s.trip_id=t.trip_id WHERE t.id=%s
                """, (task_id,)).fetchone()
            if not task or task["status"] not in {"queued", "running", "cancelling"}:
                return True
            actor = Actor(task["actor_id"])
            with actor_scope(actor), owner_scope(actor.user_id):
                claimed = self.claim(conn, task, deadline)
                if claimed is False:
                    return False
                if claimed is None:
                    return True
                stop, done = Event(), Event()
                lease = TaskLease(self.dsn, task_id, task["execution_generation"], stop)
                heartbeat = Thread(target=self.heartbeat, args=(lease, done), daemon=True)
                watchdog = Timer(max(0, task["remaining"]) + LEASE_SECONDS, os._exit, args=(75,))
                watchdog.daemon = True
                watchdog.start()
                heartbeat.start()
                try:
                    with bind_lease(lease):
                        if task["status"] == "cancelling" or task["expired"]:
                            return self.resolve_stopped(conn, task, lease)
                        if task["status"] == "running" and (not task["graph_json"] or lease.generation > MAX_GENERATIONS):
                            return self.resolve_stopped(conn, task, lease, interrupted=True)
                        self.execute(conn, task)
                    return True
                except LeaseLost:
                    try:
                        return self.resolve_stopped(conn, task, lease)
                    except LeaseLost:
                        return False
                finally:
                    watchdog.cancel()
                    done.set()
                    heartbeat.join(timeout=6)

    def claim(self, conn, task, deadline):
        with conn.transaction():
            latest = conn.execute("""
                SELECT t.status,t.execution_generation,d.graph_json,d.restore_json,s.current_version_id,s.owner_id,
                    COALESCE(t.lease_until>clock_timestamp(),FALSE) AS live,
                    COALESCE(t.execution_deadline<=clock_timestamp(),FALSE) AS expired,
                    GREATEST(0,(EXTRACT(EPOCH FROM (clock_timestamp()-t.lease_until))*1000)::bigint) AS recovery_ms,
                    CASE WHEN submitted.occurred_at IS NOT NULL THEN
                        GREATEST(0,(EXTRACT(EPOCH FROM (clock_timestamp()-submitted.occurred_at))*1000)::bigint)
                    END AS queue_ms
                FROM public.planning_task t JOIN public.planning_dispatch d ON d.task_id=t.id
                JOIN public.shared_trip s ON s.trip_id=t.trip_id
                LEFT JOIN LATERAL (SELECT occurred_at FROM public.planning_trace_event
                    WHERE task_id=t.id AND phase='submitted' ORDER BY id LIMIT 1) submitted ON TRUE
                WHERE t.id=%s FOR UPDATE OF t
                """, (task["id"],)).fetchone()
            task.update(latest)
            if task["status"] not in {"queued", "running", "cancelling"}:
                return None
            if task["live"]:
                return False
            if task["status"] == "queued" and (task["actor_id"] != task["owner_id"] or task["base_version_id"] != task["current_version_id"]):
                self.finish(conn, task, "stale", None, "任务的行程归属或正式版本已变化，请刷新。", expected="queued")
                return None
            if task["status"] == "queued" and task["execution_scope"]:
                member = conn.execute("""
                    SELECT 1 FROM public.trip_proposal p JOIN public.trip_invite i ON i.trip_id=p.trip_id AND i.invitee_id=p.author_id
                    WHERE p.id=%s AND p.trip_id=%s AND p.status='planning' AND i.status='accepted'
                    """, (task["revision_id"], task["trip_id"])).fetchone()
                if not member:
                    self.finish(conn, task, "failed", None, "提案状态或作者权限已变化。", expected="queued")
                    return None
            if task["status"] == "queued":
                if not task["execution_scope"]:
                    trip = self.service.repo.require_trip(task["trip_id"])
                    snapshot = {"trip": trip.model_dump(mode="json"), "conditions": self.service._condition_state(trip)}
                    task["restore_json"] = json.dumps(snapshot, ensure_ascii=False)
                conn.execute("UPDATE public.planning_dispatch SET started_at=clock_timestamp(),restore_json=%s WHERE task_id=%s",
                             (task["restore_json"], task["id"]))
            row = conn.execute("""
                UPDATE public.planning_task SET status=CASE WHEN status='queued' THEN 'running' ELSE status END,
                    execution_generation=execution_generation+1, lease_until=clock_timestamp()+%s*interval '1 second',
                    execution_deadline=COALESCE(execution_deadline,clock_timestamp()+%s*interval '1 second'),
                    updated_at=clock_timestamp() WHERE id=%s RETURNING execution_generation,
                        EXTRACT(EPOCH FROM (execution_deadline-clock_timestamp()))::float8 AS remaining
                """, (LEASE_SECONDS, deadline, task["id"])).fetchone()
            task.update(row)
            starting = task["status"] == "queued"
            insert_event(conn, task["id"], task["execution_generation"], "worker",
                         "claimed" if starting else "taken_over",
                         duration=task["queue_ms"] if starting else task["recovery_ms"])
            return task

    def heartbeat(self, lease, done):
        while not done.wait(HEARTBEAT_SECONDS):
            try:
                with closing(self.connect()) as conn:
                    row = conn.execute("""
                        UPDATE public.planning_task SET lease_until=clock_timestamp()+%s*interval '1 second'
                        WHERE id=%s AND execution_generation=%s AND status='running'
                        AND lease_until>clock_timestamp() AND execution_deadline>clock_timestamp()
                        RETURNING id
                        """, (LEASE_SECONDS, lease.task_id, lease.generation)).fetchone()
                    if row:
                        continue
            except psycopg.Error:
                log.warning("Unable to renew planning lease")
            lease.stopped.set()
            return

    def resolve_stopped(self, conn, task, lease, *, interrupted=False):
        with conn.transaction():
            row = conn.execute("""
                SELECT t.status,t.execution_generation,t.execution_deadline<=clock_timestamp() expired,d.graph_json
                FROM public.planning_task t JOIN public.planning_dispatch d ON d.task_id=t.id WHERE t.id=%s FOR UPDATE OF t
                """, (task["id"],)).fetchone()
            if not row or row["status"] not in {"running", "cancelling"}:
                return True
            if row["execution_generation"] != lease.generation:
                return False
            if not (row["status"] == "cancelling" or row["expired"] or interrupted):
                return False
            status, message = (("cancelled", CANCELLED) if row["status"] == "cancelling" else
                               ("timed_out", TIMED_OUT) if row["expired"] else ("interrupted", INTERRUPTED))
            if not conn.execute("""
                UPDATE public.planning_task SET lease_until=clock_timestamp()+%s*interval '1 second'
                WHERE id=%s AND lease_until>clock_timestamp() RETURNING id
                """, (LEASE_SECONDS, task["id"])).fetchone():
                return False
        cleanup = TaskLease(self.dsn, task["id"], lease.generation, Event(), cleanup=True)
        with bind_lease(cleanup):
            task["graph_json"] = row["graph_json"]
            self.restore(task, status, message)
            self.finish(conn, task, status, None, message, expected=row["status"])
        return True

    def restore(self, task, status="interrupted", message=INTERRUPTED):
        descriptor = json.loads(task["graph_json"]) if task["graph_json"] else None
        if task["execution_scope"]:
            if self.service.repo.get_run(task["id"]):
                self.service.repo.finish_run(task["id"], status, message)
                self.close_tools(task["id"], status)
            return
        if not task["restore_json"]:
            return
        snapshot = json.loads(task["restore_json"])
        trip = Trip.model_validate(snapshot["trip"])
        fresh = self.service.repo.require_trip(trip.id)
        if fresh.last_run_id and (fresh.last_run_id != trip.last_run_id or descriptor):
            run = self.service.repo.get_run(fresh.last_run_id)
            if run:
                self.service.repo.finish_run(fresh.last_run_id, status, message)
                self.close_tools(fresh.last_run_id, status)
        trip.pending_action = None
        trip.last_error = message
        state = snapshot["conditions"]
        for field in ("display_draft_id", "executing_requirements", "latest_requirements", "active_shared_revision"):
            state.pop(field, None)
        state["dispatch_interrupted"] = True
        self.service.repo.save_trip(trip)
        self.service.repo.save_condition_state(trip.id, state)

    def close_tools(self, run_id, status):
        with self.service.repo.db.connect() as conn:
            conn.execute("""
                UPDATE tool_executions SET status=?,error_code=? WHERE run_id=? AND status='running'
                """, ("cancelled" if status=="cancelled" else "failed", "task_"+status, run_id))

    def execute(self, conn, task):
        revision = None
        try:
            payload = json.loads(task["payload_json"])
            if task["execution_scope"]:
                payload["session_id"] = task["id"]
            recovery = json.loads(task["graph_json"]) if task["status"] == "running" else None
            result = apply_command(self.service, task["trip_id"], task["kind"], payload, recovery=recovery)
            status, target, error = result_state(task, result)
            if task["kind"] in {"revision", "isolated_revision"} and status == "awaiting_confirmation":
                revision = result
        except (ValidationError, AppError) as exc:
            if isinstance(exc, AppError) and exc.code == "unsafe_checkpoint":
                self.restore(task)
                status, target, error = "interrupted", None, exc.message
            elif isinstance(exc, AppError) and exc.status_code < 500:
                status, target, error = "failed", None, exc.message
            elif isinstance(exc, ValidationError):
                status, target, error = "failed", None, "规划请求参数不合法。"
            else:
                self.restore(task)
                status, target, error = "interrupted", None, FAILURE
        except psycopg.Error:
            raise
        except Exception as exc:
            log.error("Task %s failed (%s)", task["id"], type(exc).__name__)
            self.restore(task)
            status, target, error = "interrupted", None, FAILURE
        finally:
            self.service._jobs.pop(task["trip_id"], None)
        self.finish(conn, task, status, target, error, revision=revision)

    def finish(self, conn, task, status, target, error, *, revision=None, expected="running"):
        error = str(error)[:500] if error else None
        with conn.transaction():
            if task["execution_scope"]:
                current = conn.execute("SELECT current_version_id FROM public.shared_trip WHERE trip_id=%s FOR UPDATE",
                                       (task["trip_id"],)).fetchone()
                if status not in {"cancelled", "timed_out"} and current["current_version_id"] != task["base_version_id"]:
                    status, error = "stale", "正式版本已更新，请基于当前版本重新生成提案。"
                    revision = {**(revision or {}), "status": "stale", "error": error}
            changed = conn.execute("""
                UPDATE public.planning_task SET status=%s,target_id=%s,error_message=%s,updated_at=CURRENT_TIMESTAMP,lease_until=NULL
                WHERE id=%s AND status=%s AND execution_generation=%s
                   AND (%s='queued' OR lease_until>clock_timestamp())
                   AND (%s IN ('cancelled','timed_out') OR execution_deadline IS NULL OR execution_deadline>clock_timestamp())
                """, (status, target, error, task["id"], expected, task["execution_generation"], expected, status)).rowcount
            if changed != 1:
                raise LeaseLost()
            insert_event(conn, task["id"], task["execution_generation"], "worker", "finished", outcome=status)
            outcome = json.dumps({"status": status, "target_id": target, "error": error}, ensure_ascii=False)
            conn.execute("UPDATE public.planning_dispatch SET restore_json=NULL,graph_json=NULL,result_json=%s WHERE task_id=%s", (outcome, task["id"]))
            if task["revision_id"]:
                projection = revision or {"status": "cancelled" if status == "cancelled" else "failed", "error": error or FAILURE}
                conn.execute("UPDATE public.trip_proposal SET status=%s,result_json=%s WHERE id=%s AND status='planning'",
                             (projection["status"], json.dumps(projection, ensure_ascii=False), task["revision_id"]))


def consume(worker, executor, params, deadline):
    with pika.BlockingConnection(params) as connection:
        channel = connection.channel()
        channel.queue_declare(QUEUE, passive=True)
        channel.basic_qos(prefetch_count=1)
        pending = None

        def delivered(ch, method, properties, body):
            nonlocal pending
            if not re.fullmatch(rb"task_(?:[a-f0-9]{32}|[a-f0-9]{64})", body):
                ch.basic_reject(method.delivery_tag, requeue=False)
                return
            pending = (method.delivery_tag, executor.submit(worker.run, body.decode("ascii"), deadline))

        channel.basic_consume(QUEUE, delivered, auto_ack=False)
        marker = Path(os.environ["TRAVEL_WORKER_READY_FILE"]) if os.getenv("TRAVEL_WORKER_READY_FILE") else None
        if marker:
            marker.touch()
        next_ready = time.monotonic() + 3
        log.info("Planning queue consumer ready")
        try:
            while channel.is_open and connection.is_open:
                connection.process_data_events(time_limit=0.5)
                if marker and time.monotonic() >= next_ready:
                    marker.touch()
                    next_ready = time.monotonic() + 3
                if pending is None or not pending[1].done():
                    continue
                tag, future = pending
                try:
                    complete = future.result()
                except (Exception, LeaseLost) as exc:
                    log.warning("Delivery will be retried (%s)", type(exc).__name__)
                    complete = False
                if complete:
                    channel.basic_ack(tag)
                else:
                    connection.sleep(2)
                    channel.basic_nack(tag, requeue=True)
                pending = None
        finally:
            if marker:
                marker.unlink(missing_ok=True)
            if pending is not None:
                try:
                    pending[1].result()
                except (Exception, LeaseLost):
                    pass


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("pika").setLevel(logging.WARNING)
    settings = get_settings()
    if settings.auth_mode != "internal" or not settings.database_url:
        raise SystemExit("Planning worker requires the Java business profile and PostgreSQL")
    deadline = int(os.getenv("TRAVEL_PLANNING_TASK_TIMEOUT_SECONDS", "900"))
    if not 1 <= deadline <= 1500:
        raise SystemExit("Planning task timeout must be between 1 and 1500 seconds")
    credentials = pika.PlainCredentials(os.getenv("TRAVEL_RABBITMQ_USER", "travel"), os.environ["TRAVEL_RABBITMQ_PASSWORD"])
    params = pika.ConnectionParameters(os.getenv("TRAVEL_RABBITMQ_HOST", "127.0.0.1"),
        int(os.getenv("TRAVEL_RABBITMQ_PORT", "55672")), "xingjian", credentials,
        heartbeat=30, socket_timeout=5, blocked_connection_timeout=10)
    repo = Repository(Database(settings.database_url, schema=settings.database_schema))
    store = DocumentStore(repo, settings)
    workflow = TripWorkflow(settings, repo, store)
    service = TripService(settings, repo, store, workflow)
    worker = Worker(service, settings.database_url)
    try:
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="planning-delivery") as executor:
            while True:
                try:
                    consume(worker, executor, params, deadline)
                except (pika.exceptions.AMQPError, OSError) as exc:
                    log.warning("RabbitMQ unavailable; reconnecting (%s)", type(exc).__name__)
                time.sleep(2)
    finally:
        service._executor.shutdown(wait=True, cancel_futures=True)
        workflow.close()
        repo.db.close()


if __name__ == "__main__":
    main()
