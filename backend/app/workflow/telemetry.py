from contextlib import contextmanager
from contextvars import ContextVar
from decimal import Decimal, InvalidOperation
from functools import lru_cache
import json
import logging
import os
import re
from time import perf_counter
from uuid import uuid4

import psycopg
from psycopg_pool import ConnectionPool

from app.workflow.task_lease import current_lease


log = logging.getLogger(__name__)
node_scope = ContextVar("planning_trace_node", default=None)
run_scope = ContextVar("planning_trace_run", default=None)


def safe_name(value, limit=80):
    return value if isinstance(value, str) and len(value) <= limit and re.fullmatch(r"[A-Za-z0-9_./:-]+", value) else None


@lru_cache(maxsize=4)
def pricing(raw):
    try:
        entries = json.loads(raw, parse_float=Decimal)
        if not isinstance(entries, dict):
            raise ValueError()
        rates = {}
        for model, item in entries.items():
            if not isinstance(item, dict) or not safe_name(model, 160):
                raise ValueError()
            value = tuple(Decimal(str(item[key])) for key in ("input", "output"))
            if any(not number.is_finite() or not 0 <= number <= 10**9 for number in value):
                raise ValueError()
            rates[model] = value
        return rates
    except (InvalidOperation, ValueError, KeyError, TypeError):
        log.warning("Invalid TRAVEL_MODEL_RATES_CNY; model cost estimates disabled")
        return {}


def insert_event(conn, task, generation, component, phase, *, name=None, outcome=None, duration=None):
    conn.execute("""
        INSERT INTO public.planning_trace_event(task_id,generation,component,phase,name,outcome,duration_ms)
        VALUES (%s,%s,%s,%s,%s,%s,%s)
        """, (task, generation, component, phase, name, outcome, duration))


@lru_cache(maxsize=1)
def writer(dsn):
    return ConnectionPool(dsn, min_size=0, max_size=3, timeout=1, open=True,
                          kwargs={"autocommit": True, "connect_timeout": 2,
                                  "options": "-c statement_timeout=1500 -c lock_timeout=1000"})


def write(sql, params):
    lease = current_lease()
    if not lease:
        return
    try:
        with writer(lease.dsn).connection() as conn:
            conn.execute(sql, params)
    except psycopg.Error as exc:
        log.warning("Planning telemetry write failed (%s)", type(exc).__name__)


def event(component, phase, *, name=None, outcome=None, duration=None):
    lease = current_lease()
    if lease:
        write("""INSERT INTO public.planning_trace_event(task_id,generation,component,phase,name,outcome,duration_ms)
                 VALUES (%s,%s,%s,%s,%s,%s,%s)""",
              (lease.task_id, lease.generation, component, phase, safe_name(name), safe_name(outcome, 32), duration))


class Call:
    def __init__(self, service, operation, *, run=None, agent=None, model=None, credits=None, lazy=False):
        self.lease = current_lease()
        self.identity = None
        self.service, self.operation = service, safe_name(operation) or "unknown"
        self.run, self.agent = safe_name(run or run_scope.get(), 100), safe_name(agent or node_scope.get(), 32)
        self.model = safe_name(model, 160)
        self.credits = credits
        self.rates = pricing(os.getenv("TRAVEL_MODEL_RATES_CNY", "{}")).get(self.model) if self.model else None
        self.started = None
        self.tokens = (None, None)
        self.error_code = None
        if not lazy:
            self.start()

    def start(self):
        if not self.lease or self.identity:
            return
        self.started, self.identity = perf_counter(), uuid4()
        write("""
            INSERT INTO public.planning_service_call
                (id,task_id,generation,run_id,agent,service,operation,model,reserved_credits,input_cny_per_million,output_cny_per_million)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            """, (self.identity, self.lease.task_id, self.lease.generation, self.run, self.agent, self.service,
                  self.operation, self.model, self.credits, *(self.rates or (None, None))))

    def finish(self, outcome):
        if not self.identity:
            return
        input_tokens, output_tokens = self.tokens
        estimate = None
        if self.rates and input_tokens is not None and output_tokens is not None:
            estimate = (input_tokens*self.rates[0] + output_tokens*self.rates[1]) / 1_000_000
        write("""
            UPDATE public.planning_service_call
            SET outcome=%s,error_code=%s,input_tokens=%s,output_tokens=%s,estimated_cny=%s,duration_ms=%s
            WHERE id=%s AND outcome='started'
            """, (outcome, safe_name(self.error_code), input_tokens, output_tokens, estimate,
                  round((perf_counter()-self.started)*1000), self.identity))


@contextmanager
def external_call(service, operation, **fields):
    call = Call(service, operation, **fields)
    try:
        yield call
    except BaseException as exc:
        call.error_code = getattr(exc, "code", type(exc).__name__)
        call.finish("failed" if isinstance(exc, Exception) else "unknown")
        raise
    else:
        call.finish("failed" if call.error_code else "ok")
