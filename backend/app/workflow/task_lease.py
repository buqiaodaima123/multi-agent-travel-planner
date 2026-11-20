from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import json
from threading import Event

import psycopg


class LeaseLost(BaseException):
    pass


@dataclass
class TaskLease:
    dsn: str
    task_id: str
    generation: int
    stopped: Event
    cleanup: bool = False

    def check(self):
        if self.stopped.is_set():
            raise LeaseLost()

    def guard(self, conn):
        self.check()
        allowed = ("running", "cancelling") if self.cleanup else ("running",)
        if not conn.execute("""
            SELECT 1 FROM public.planning_task WHERE id=%s AND execution_generation=%s
                AND status=ANY(%s) AND lease_until>clock_timestamp()
                AND (%s OR execution_deadline>clock_timestamp()) FOR SHARE
            """, (self.task_id, self.generation, list(allowed), self.cleanup)).fetchone():
            raise LeaseLost()

    def effect(self):
        self.check()
        with psycopg.connect(self.dsn, connect_timeout=5,
                             options="-c statement_timeout=5000 -c lock_timeout=5000") as conn:
            accepted = conn.execute("""
                UPDATE public.planning_task SET effect_sequence=effect_sequence+1
                WHERE id=%s AND execution_generation=%s AND status='running'
                    AND lease_until>clock_timestamp() AND execution_deadline>clock_timestamp()
                """, (self.task_id, self.generation)).rowcount
            if accepted != 1:
                raise LeaseLost()

    def effects(self):
        with psycopg.connect(self.dsn, connect_timeout=5,
                             options="-c statement_timeout=5000 -c lock_timeout=5000") as conn:
            self.guard(conn)
            row = conn.execute("SELECT effect_sequence FROM public.planning_task WHERE id=%s",
                               (self.task_id,)).fetchone()
            return row[0]

    def record_graph(self, descriptor):
        with psycopg.connect(self.dsn, connect_timeout=5,
                             options="-c statement_timeout=5000 -c lock_timeout=5000") as conn:
            self.guard(conn)
            conn.execute("UPDATE public.planning_dispatch SET graph_json=%s WHERE task_id=%s",
                         (json.dumps(descriptor, ensure_ascii=False), self.task_id))


_lease = ContextVar("planning_task_lease", default=None)
_continuation = ContextVar("planning_task_continuation", default=None)


def current_lease():
    return _lease.get()


def check_lease():
    lease = current_lease()
    if lease:
        lease.check()


def record_effect():
    lease = current_lease()
    if lease:
        lease.effect()


def current_continuation():
    return _continuation.get()


@contextmanager
def bind_lease(lease):
    token = _lease.set(lease)
    try:
        yield
    finally:
        _lease.reset(token)


@contextmanager
def continue_conditions(data):
    token = _continuation.set(data)
    try:
        yield
    finally:
        _continuation.reset(token)
