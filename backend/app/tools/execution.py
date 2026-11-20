"""工具执行租约与截止时间；仅保存通信元数据，不保存参数或私人结果正文。"""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from time import monotonic, time

from app.errors import ToolError


TOOL_SCHEMA = """
CREATE TABLE IF NOT EXISTS tool_executions (
    call_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(id),
    agent TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at REAL NOT NULL,
    deadline_at REAL NOT NULL,
    elapsed_ms INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 1,
    error_code TEXT
);
CREATE INDEX IF NOT EXISTS idx_tool_execution_run ON tool_executions(run_id,status);
CREATE TABLE IF NOT EXISTS mcp_requests (
    id TEXT PRIMARY KEY,
    parent_call_id TEXT NOT NULL REFERENCES tool_executions(call_id),
    run_id TEXT NOT NULL REFERENCES runs(id),
    tool_name TEXT NOT NULL,
    business INTEGER NOT NULL,
    reserved_credits INTEGER NOT NULL,
    status TEXT NOT NULL,
    error_code TEXT
);
CREATE INDEX IF NOT EXISTS idx_mcp_request_run ON mcp_requests(run_id,business);
"""


@dataclass
class ExecutionScope:
    """单次工具的合作式截止时间；I/O 使用剩余时间，迟到结果在上层被丢弃。"""

    deadline: float
    cancelled: object
    call_id: str | None = None
    runtime: object = None

    def remaining(self):
        """先检查持久化取消状态，再计算剩余秒数，禁止过期后开始下一次外部请求。"""
        from app.workflow.task_lease import check_lease
        check_lease()
        if self.cancelled():
            raise ToolError("tool_cancelled", "工具调用已取消，返回值不可继续使用")
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise ToolError("tool_timeout", "工具执行超过时间预算，返回值不可继续使用")
        return remaining


_scope = ContextVar("tool_execution_scope", default=None)


def remaining_timeout(configured):
    """把连接/读取阶段及多请求操作限制在当前工具剩余预算内；独立服务调用保持原配置。"""
    scope = _scope.get()
    return min(configured, scope.remaining()) if scope else configured


def check_execution():
    """在解析结束、批次之间及交回业务层之前检查截止时间，防止迟到成功污染证据。"""
    scope = _scope.get()
    if scope:
        scope.remaining()


@contextmanager
def execution_scope(seconds, cancelled, *, call_id=None, runtime=None):
    """同线程执行以继承 Actor/记忆分区/父交互，避免后台线程超时后继续写业务数据。"""
    scope = ExecutionScope(monotonic() + seconds, cancelled, call_id, runtime)
    token = _scope.set(scope)
    try:
        scope.remaining()
        yield scope
        scope.remaining()
    finally:
        _scope.reset(token)


@contextmanager
def suboperation_scope(seconds, *, reserve_seconds=2):
    """分段搜索提前结束子操作，给父工具留出汇总已完成结果的时间；沿用同一调用账本。"""
    parent=_scope.get()
    if parent is None:
        yield
        return
    duration=min(seconds,parent.remaining()-reserve_seconds)
    if duration<=0:raise ToolError('journey_search_time_exhausted','本轮已无剩余分段查询时间')
    with execution_scope(duration,parent.cancelled,call_id=parent.call_id,runtime=parent.runtime):
        yield


class RemoteAudit:
    """MCP 子请求沿用父工具预算，单独记录真实付费次数，不嵌套开启另一工具租约。"""

    def __init__(self, settings):
        """配置来自服务端，外部工具不能自行提高积分或次数额度。"""
        self.settings = settings

    def start(self, name, *, business):
        """先占额度再请求；超时计为可能已执行，禁止自动返还额度后重复付费。"""
        from app.domain.models import new_id
        scope = _scope.get()
        if not scope or not scope.runtime or not scope.call_id:
            raise ToolError("mcp_runtime_required", "MCP 调用必须绑定工具执行上下文")
        scope.remaining()
        rt, identity = scope.runtime, new_id("mcp")
        rt._authorize()
        credits = self.settings.transport_call_cost_credits if business else 0
        with rt.repo.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT status FROM tool_executions WHERE call_id=? AND run_id=?", (scope.call_id, rt.run_id)).fetchone()
            if not row or row[0] != "running":
                raise ToolError("tool_cancelled", "父工具调用已失效")
            if business and conn.execute("SELECT 1 FROM mcp_requests WHERE run_id=? AND error_code='mcp_supplier_insufficient_balance' LIMIT 1",(rt.run_id,)).fetchone():
                raise ToolError('mcp_supplier_insufficient_balance','本轮已确认供应商余额不足，停止后续付费查询')
            count, used = conn.execute("SELECT COUNT(*),COALESCE(SUM(reserved_credits),0) FROM mcp_requests WHERE run_id=? AND business=1", (rt.run_id,)).fetchone()
            if business and (count >= self.settings.transport_max_queries or used + credits > self.settings.transport_max_cost_credits):
                raise ToolError("mcp_request_budget_exceeded", "交通外部请求次数或预计积分预算已用尽")
            conn.execute("INSERT INTO mcp_requests VALUES (?,?,?,?,?,?,?,NULL)",
                         (identity, scope.call_id, rt.run_id, name, int(business), credits, "running"))
        return identity

    def finish(self, identity, status, error_code=None):
        """只记录元数据；付费请求执行后解包失败也应明确记录，不复制远端错误正文。"""
        scope = _scope.get()
        if not scope or not scope.runtime:
            return
        rt = scope.runtime
        with rt.repo.db.connect() as conn:
            conn.execute("UPDATE mcp_requests SET status=?,error_code=? WHERE id=? AND run_id=?",
                         (status, error_code, identity, rt.run_id))

    def timing(self, identity, method, *, business, status, error_code, elapsed_ms):
        """逐阶段耗时不含参数、URL、凭证或结果正文。"""
        scope = _scope.get()
        if scope and scope.runtime:
            scope.runtime.event('transport', 'mcp_request', '交通接口阶段耗时',
                status='ok' if status == 'ok' else 'failed', duration_ms=elapsed_ms,
                payload={'request_id':identity, 'method':method, 'business':business,
                         'status':status, 'error_code':error_code})


class ToolLedger:
    """基于业务库原子预留次数和时间；节点重建运行时不会重置预算。"""

    def __init__(self, runtime):
        """复用运行上下文，所有入口均由运行时检查旅行、运行及请求身份。"""
        self.runtime = runtime

    def start(self, call_id, agent, tool_name):
        """同一运行仅允许一个在途工具，防止并发请求各自消耗相同的剩余时间。"""
        rt, now = self.runtime, time()
        with rt.repo.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            # 崩溃/重启后不重新执行旧调用：耗尽租约按已预留时间计费并标为失败。
            conn.execute("""UPDATE tool_executions SET status='failed', error_code='tool_timeout',
                elapsed_ms=CAST((deadline_at-started_at)*1000 AS INTEGER)
                WHERE run_id=? AND status='running' AND deadline_at<=?""", (rt.run_id, now))
            if conn.execute("SELECT 1 FROM tool_executions WHERE run_id=? AND status='running'", (rt.run_id,)).fetchone():
                raise ToolError("tool_run_busy", "本次运行已有工具执行中，请等待或取消")
            used = conn.execute("SELECT COALESCE(SUM(elapsed_ms),0) FROM tool_executions WHERE run_id=?", (rt.run_id,)).fetchone()[0]
            timeout = (rt.settings.transport_tool_timeout_seconds
                       if tool_name in {'search_transport', 'budget_compare_transport'} else rt.settings.tool_timeout_seconds)
            seconds = min(timeout, rt.settings.tool_total_seconds - used / 1000)
            if seconds <= 0:
                raise ToolError("tool_time_budget_exceeded", "本次运行的工具累计时间预算已用尽")
            changed = conn.execute("UPDATE runs SET tool_calls=tool_calls+1 WHERE id=? AND tool_calls<?",
                                  (rt.run_id, rt.settings.max_tool_calls_per_run)).rowcount
            if not changed:
                raise ToolError("tool_call_budget_exceeded", "本次运行的工具调用次数预算已用尽")
            conn.execute("""INSERT INTO tool_executions
                (call_id,run_id,agent,tool_name,status,started_at,deadline_at) VALUES (?,?,?,?,'running',?,?)""",
                (call_id, rt.run_id, agent, tool_name, now, now + seconds))
        return seconds

    def cancelled(self, call_id):
        """只允许仍持有租约的调用交回结果；外部取消及重启回收都会使原调用失去资格。"""
        with self.runtime.repo.db.connect() as conn:
            row = conn.execute("SELECT status FROM tool_executions WHERE call_id=? AND run_id=?",
                               (call_id, self.runtime.run_id)).fetchone()
        return not row or row[0] != "running"

    def retry(self, call_id):
        """重试也占实际调用额度；不延长初始截止时间，不另设嵌套重试预算。"""
        rt = self.runtime
        with rt.repo.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT status FROM tool_executions WHERE call_id=? AND run_id=?", (call_id, rt.run_id)).fetchone()
            if not row or row[0] != "running":
                raise ToolError("tool_cancelled", "工具调用已取消")
            if not conn.execute("UPDATE runs SET tool_calls=tool_calls+1 WHERE id=? AND tool_calls<?",
                                (rt.run_id, rt.settings.max_tool_calls_per_run)).rowcount:
                raise ToolError("tool_call_budget_exceeded", "工具重试次数预算已用尽")
            conn.execute("UPDATE tool_executions SET attempts=attempts+1 WHERE call_id=?", (call_id,))

    def finish(self, call_id, status, elapsed_ms, error_code=None):
        """比较当前租约状态再完成，已取消或被回收的调用不能改回成功。"""
        with self.runtime.repo.db.connect() as conn:
            return bool(conn.execute("""UPDATE tool_executions SET status=?,elapsed_ms=?,error_code=?
                WHERE call_id=? AND run_id=? AND status='running'""",
                (status, elapsed_ms, error_code, call_id, self.runtime.run_id)).rowcount)

    def cancel(self, call_id):
        """取消仅撤销结果使用资格；同步底层 I/O 仍由网络超时退出，不声称强制终止线程。"""
        with self.runtime.repo.db.connect() as conn:
            maximum, minimum = ('GREATEST', 'LEAST') if self.runtime.repo.db.dialect == 'postgres' else ('MAX', 'MIN')
            return bool(conn.execute(f"""UPDATE tool_executions SET status='cancelled',error_code='tool_cancelled',
                elapsed_ms={maximum}(0,CAST(({minimum}(?,deadline_at)-started_at)*1000 AS INTEGER))
                WHERE call_id=? AND run_id=? AND status='running'""", (time(), call_id, self.runtime.run_id)).rowcount)
