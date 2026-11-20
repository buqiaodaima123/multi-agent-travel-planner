"""隔离的交通实网验收入口：发现免费能力；真实查询必须显式给出合成路线和日期。"""

import argparse
import asyncio
from datetime import date
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import Settings
from app.domain.models import Trip, TripRequirements, new_id
from app.mcp.client import connect
from app.storage.db import Database, Repository
from app.tools.base import RunContext
from app.tools.execution import RemoteAudit
from app.tools.tripmatch import MCPTransportProvider, select_request


def shape(value, *, depth=0):
    """只显示字段形态，不输出原始文本、密钥或完整供应商结果。"""
    if depth >= 7:
        return type(value).__name__
    if isinstance(value, dict):
        return {str(key): shape(item, depth=depth + 1) for key, item in list(value.items())[:50]}
    if isinstance(value, list):
        return {"type": "list", "count": len(value), "first": shape(value[0], depth=depth + 1) if value else None}
    return type(value).__name__


async def inspect_connection(settings, *, req=None, modes=(), retain=None, raw_observer=None):
    """仅运行明确选定的只读工具；可选回调只供本地临时验收，不记录到业务日志。"""
    result = {}
    async with connect(settings, RemoteAudit(settings)) as connection:
        connection.raw_observer = raw_observer
        result["protocol_version"] = connection.protocol_version
        result["tools"] = {name: {"inputSchema": tool.inputSchema, "outputSchema": tool.outputSchema}
                           for name, tool in connection.tools.items()}
        for mode in modes:
            name, arguments = select_request(connection, mode, req, "outbound", settings)
            payload = await connection.call(name, arguments)
            result[mode] = shape(payload)
            if retain:
                retain(mode, payload)
    return result


def main():
    """临时库只存执行元数据；通过和失败依据实际返回，不把结构发现冒充交通效果验收。"""
    parser = argparse.ArgumentParser(description="Tripmatch 能力发现、合成查询与契约验收")
    parser.add_argument("--mode", choices=["discover", "probe", "verify"], default="discover")
    parser.add_argument("--origin")
    parser.add_argument("--destination")
    parser.add_argument("--origin-code")
    parser.add_argument("--destination-code")
    parser.add_argument("--date", type=date.fromisoformat)
    parser.add_argument("--transport", choices=["train", "flight", "both"], default="train")
    args = parser.parse_args()
    settings = Settings()
    if not settings.tripmate_mcp_url or not settings.tripmate_mcp_token:
        print("未配置 Tripmatch 地址或 API Key；未发出实网请求。")
        return 2
    if args.mode != "discover" and not (args.origin and args.destination and args.date):
        parser.error("付费查询必须明确指定 --origin、--destination 和 --date")
    codes = dict(settings.tripmate_city_codes)
    if args.origin_code:
        codes[args.origin] = args.origin_code
    if args.destination_code:
        codes[args.destination] = args.destination_code
    # 本次最多两次付费调用，无重试；配置副本只约束检查，不改 .env 或项目服务配置。
    settings = settings.model_copy(update={"tripmate_city_codes": codes, "transport_max_queries": 2,
        "transport_max_cost_credits": 2 * settings.transport_call_cost_credits, "tool_max_retries": 0})
    modes = ["flight", "train"] if args.transport == "both" else [args.transport]
    req = TripRequirements(origin_city=args.origin or "", destination_city=args.destination or "",
                           start_date=args.date, end_date=args.date, duration_days=1, allowed_modes=modes)
    task = Path(__file__).resolve().parents[2] / "work" / "mcp-transport" / "checks" / new_id("check")
    repo = Repository(Database(task / "check.sqlite"))
    trip = repo.create_trip(Trip(requirements=req))
    repo.create_run("check", trip.id, "real", settings.prompt_version)
    runtime = RunContext(repo, trip.id, "check", settings=settings)
    if args.mode == "verify":
        from app.tools.adapters import create_transport_search_tool
        result = runtime.invoke_tool("transport", create_transport_search_tool(MCPTransportProvider(settings),
            lambda: req, trip_id=trip.id), {"direction": "outbound"})
        print({"ok": result.ok, "status": result.status, "code": result.error_code,
               "offers": len((result.data or {}).get("offers", [])),
               "complete_price_offers": sum(item["price_complete"] for item in (result.data or {}).get("offers", [])),
               "warnings": (result.data or {}).get("warnings", []),
               "failures": [item["code"] for item in (result.data or {}).get("failures", [])]})
    else:
        result = runtime.tool_call("transport", "mcp_contract_check", lambda: asyncio.run(inspect_connection(
            settings, req=req, modes=modes if args.mode == "probe" else ())))
        print(result.data if result.ok else {"ok": False, "code": result.error_code})
    repo.finish_run("check", "completed" if result.ok else "failed", error=result.error_code)
    return 0 if result.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
