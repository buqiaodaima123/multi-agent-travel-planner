"""隔离合成服务验收工具执行入口、权限、预算、租约和工作流证据边界。"""

import threading
import time
from datetime import date

from app.errors import ToolError

from app.auth import Actor, actor_scope
from app.config import Settings
from app.domain.models import Trip, TripRequirements
from app.domain.models import WeatherDay
from app.storage.db import Database, Repository
from app.tools.adapters import create_amap_tools
from app.tools.base import RunContext
from app.tools.execution import remaining_timeout


def setup_runtime(tmp_path, *, actor=Actor("local_user"), **options):
    """每例创建独立数据库、运行和可控预算，不使用本地服务配置。"""
    repo = Repository(Database(tmp_path / "tools.sqlite"))
    with actor_scope(actor):
        trip = repo.create_trip(Trip())
        repo.create_run("run_tools", trip.id, "offline_demo", "v2")
        settings = Settings(_env_file=None, offline_demo=True, llm_api_key="", **options)
        runtime = RunContext(repo, trip.id, "run_tools", settings=settings)
    return repo, trip, runtime


class WeatherService:
    """合成只读服务记录真正发生的调用，并允许在工具内阻塞或抛错。"""

    def __init__(self, behavior=None):
        """默认返回空结果，明确表示查询成功但没有可用预报。"""
        self.behavior = behavior
        self.calls = 0
        self.remaining = []

    def weather(self, city, dates):
        """采样实际工具剩余时间，验证服务层继承了运行时预算。"""
        self.calls += 1
        self.remaining.append(remaining_timeout(99))
        return self.behavior() if self.behavior else []


def weather_tool(runtime, service):
    """使用生产工厂创建的真实 @tool 与绑定票据，不构造测试专用后门。"""
    req = TripRequirements(destination_city="成都")
    return create_amap_tools(service, lambda: req, trip_id=runtime.trip_id)["amap_weather"]


def test_role_schema_binding_and_history_pair(tmp_path):
    """非法参数、越权角色、错旅行和跨用户都在服务执行前被拒绝。"""
    repo, trip, runtime = setup_runtime(tmp_path)
    service = WeatherService()
    tool = weather_tool(runtime, service)
    bad = runtime.invoke_tool("research", tool, {"owner_id": "alice"})
    role = runtime.invoke_tool("planner", tool, {})
    other = repo.create_trip(Trip())
    foreign_tool = create_amap_tools(service, lambda: TripRequirements(), trip_id=other.id)["amap_weather"]
    binding = runtime.invoke_tool("research", foreign_tool, {})
    with actor_scope(Actor("bob")):
        from app.errors import NotFoundError
        try:
            runtime.invoke_tool("research", tool, {})
            assert False, "跨用户调用应失败"
        except NotFoundError:
            pass
    assert [item.error_code for item in (bad, role, binding)] == [
        "tool_invalid_arguments", "tool_role_forbidden", "tool_binding_mismatch"]
    assert service.calls == 0 and repo.get_run("run_tools")["tool_calls"] == 0
    with repo.db.connect() as conn:
        rows = conn.execute("SELECT kind,content_json FROM interactions WHERE trip_id=?", (trip.id,)).fetchall()
    # 不读取历史正文进行授权；只核对失败也有完整调用和结果对。
    assert len(rows) == 6


def test_empty_partial_and_no_payload_in_events(tmp_path):
    """空结果仍是完成的查询；事件和历史不复制敏感自然语言或整份结果。"""
    repo, trip, runtime = setup_runtime(tmp_path)
    service = WeatherService()
    result = runtime.invoke_tool("research", weather_tool(runtime, service), {})
    assert result.ok and result.status == "empty" and result.data == []
    assert 0 < service.remaining[0] <= runtime.settings.tool_timeout_seconds
    assert repo.get_run("run_tools")["tool_calls"] == 1
    event = repo.list_events(trip.id)[-1]
    assert event.payload["call_id"] == result.call_id
    assert "data_preview" not in event.payload


def test_budget_transport_comparison_inherits_transport_timeout_and_total_cap(tmp_path):
    repo,trip,runtime=setup_runtime(tmp_path,tool_timeout_seconds=1,transport_tool_timeout_seconds=9,tool_total_seconds=5)
    result=runtime.tool_call('repair','budget_compare_transport',lambda:remaining_timeout(99))
    assert result.ok and 4<result.data<=5
    # 后续普通工具仍使用普通超时，且不能借复合交通入口扩大整轮累计额度。
    result=runtime.tool_call('research','amap_weather',lambda:remaining_timeout(99))
    assert result.ok and 0<result.data<=1


def test_late_return_does_not_become_success(tmp_path):
    """底层同步服务即便晚于截止时间返回数据，也不可生成成功证据。"""
    repo, trip, runtime = setup_runtime(tmp_path, tool_timeout_seconds=0.01)
    service = WeatherService(lambda: (time.sleep(0.025), [WeatherDay(date=date.today(), condition="晴")])[1])
    result = runtime.invoke_tool("research", weather_tool(runtime, service), {})
    assert not result.ok and result.error_code == "tool_timeout" and result.data is None
    assert repo.list_events(trip.id)[-1].status == "failed"


def test_cancelled_run_rejects_late_result_and_parallel_call(tmp_path):
    """取消在库中撤销租约；并发同运行调用不会共享同一剩余预算。"""
    repo, trip, runtime = setup_runtime(tmp_path, tool_timeout_seconds=1)
    entered, release = threading.Event(), threading.Event()
    service = WeatherService(lambda: (entered.set(), release.wait(2), ["late"])[2])
    tool = weather_tool(runtime, service)
    results = []
    worker = threading.Thread(target=lambda: results.append(runtime.invoke_tool("research", tool, {})))
    worker.start()
    assert entered.wait(1)
    busy = runtime.invoke_tool("research", tool, {})
    assert busy.error_code == "tool_run_busy" and service.calls == 1
    with repo.db.connect() as conn:
        call_id = conn.execute("SELECT call_id FROM tool_executions WHERE status='running'").fetchone()[0]
    assert runtime.cancel_tool(call_id)
    release.set()
    worker.join(2)
    assert not worker.is_alive() and results[0].error_code == "tool_cancelled"
    assert results[0].data is None


def test_persisted_call_and_total_time_budgets(tmp_path):
    """重建运行时不能刷新次数或总时间；拒绝调用不进入底层服务。"""
    # 本例验收次数持久化，不让 Windows 数据库启动耗时先耗尽30毫秒时间额度。
    repo, trip, runtime = setup_runtime(tmp_path, max_tool_calls_per_run=1, tool_timeout_seconds=3, tool_total_seconds=3)
    service = WeatherService()
    assert runtime.invoke_tool("research", weather_tool(runtime, service), {}).ok
    resumed = RunContext(repo, trip.id, "run_tools", settings=runtime.settings)
    rejected = resumed.invoke_tool("research", weather_tool(resumed, service), {})
    assert rejected.error_code == "tool_call_budget_exceeded" and service.calls == 1
    assert repo.get_run("run_tools")["tool_calls"] == 1


def test_retry_uses_same_deadline_and_charges_each_attempt(tmp_path):
    """仅服务端允许的只读瞬时错误可重试，仍只记一对通信历史。"""
    repo, trip, runtime = setup_runtime(tmp_path, tool_max_retries=1)
    def transient():
        """第一次模拟可恢复网络故障，第二次明确返回空预报。"""
        if service.calls == 1:
            raise ToolError("amap_network_error", "合成瞬时网络故障")
        return []
    service = WeatherService(transient)
    result = runtime.invoke_tool("research", weather_tool(runtime, service), {})
    assert result.ok and result.status == "empty" and result.attempts == 2
    assert repo.get_run("run_tools")["tool_calls"] == 2
    with repo.db.connect() as conn:
        assert conn.execute("SELECT attempts FROM tool_executions WHERE call_id=?", (result.call_id,)).fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM interactions WHERE trip_id=? AND role='tool'", (trip.id,)).fetchone()[0] == 2


def test_total_time_budget_is_persistent(tmp_path):
    """跨节点重建后读取真实已耗时间，累计额度到期不再发起外部查询。"""
    repo, trip, runtime = setup_runtime(tmp_path, tool_timeout_seconds=0.4, tool_total_seconds=0.2)
    service = WeatherService(lambda: (time.sleep(0.3), [WeatherDay(date=date.today(), condition="晴")])[1])
    first = runtime.invoke_tool("research", weather_tool(runtime, service), {})
    assert first.error_code == "tool_timeout"
    resumed = RunContext(repo, trip.id, "run_tools", settings=runtime.settings)
    second = resumed.invoke_tool("research", weather_tool(resumed, service), {})
    assert second.error_code == "tool_time_budget_exceeded" and service.calls == 1
