"""官方 FlyAI 只读查询；按用户选定的搜索价口径生成可用于预算比较的住宿费用。"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from math import isfinite
import os
from pathlib import Path
import shutil
import re
import subprocess
from threading import Event, Thread
from urllib.parse import urlsplit

from app.config import PROJECT_ROOT
from app.domain.hotel_quotes import stay_binding
from app.domain.models import HotelQuote, now_local
from app.errors import ToolError
from app.tools.execution import check_execution, remaining_timeout


INTEGRATION_DIR = PROJECT_ROOT / "integrations" / "flyai"
MAX_RESPONSE_BYTES = 262144
SOURCE = "飞猪 AI 酒店搜索"
PRICE_NOTE = "住宿按搜索价/间/晚 × 房间数 × 实际住宿晚数计入预算；未预订，具体房型和库存待选。"
# 项目用于维持消费标准的筛选政策，不把供应商星级当作入住条件保证。
STYLE_STARS = {"economy": "1,2", "standard": "3,4", "comfort": "4,5"}
STYLE_GRADES = {"economy": {"经济型", "一星级", "二星级"},
                "standard": {"舒适型", "高档型", "三星级", "四星级"},
                "comfort": {"高档型", "豪华型", "四星级", "五星级"}}


def nightly_search_price(value):
    """只接受明确的人民币单个价格；区间、空值和其他币种不参与费用计算。"""
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r'\s*(?:[¥￥]\s*|CNY\s*)?((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?)\s*(?:元)?\s*(?:起)?\s*', value)
    if not match:
        return None
    amount = Decimal(match.group(1).replace(',', ''))
    return amount if 0 < amount <= Decimal('1000000') else None


def search_price_quotes(search, req, outbound=None, inbound=None):
    """金额只从白名单搜索字段派生；日期、人数、间数始终取服务端旅行条件。"""
    binding = stay_binding(req, outbound, inbound)
    encoded = json.loads(json.dumps(binding, default=lambda x: x.model_dump(mode="json")
                                   if hasattr(x, "model_dump") else x.isoformat()))
    if search.get('query') != encoded:
        raise ToolError('flyai_binding_mismatch', '酒店搜索结果与本次住宿条件不一致')
    retrieved = datetime.fromisoformat(search['retrieved_at'])
    nights = (binding['check_out'] - binding['check_in']).days
    if nights <= 0:
        return []
    quotes = []
    for row in search['candidates']:
        amount = nightly_search_price(row['price_display'])
        if (amount is None or not row['location']
                or row['star'] not in STYLE_GRADES[req.spending_style.value]):
            continue
        total = (amount * binding['rooms'] * nights).quantize(Decimal('0.01'))
        identity = sha256(json.dumps([row['provider_hotel_id'], encoded, search['retrieved_at'], str(amount)],
                                    ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:24]
        quotes.append(HotelQuote(**binding, quote_id='flyai_' + identity,
            hotel_name=row['hotel_name'], room_type='按搜索价核算，具体房型待选',
            total_price=float(total), currency='CNY', price_complete=True, available=None,
            price_basis='search_price', nightly_price=float(amount), location=row['location'],
            source_name=SOURCE, source_url=row['detail_url'], retrieved_at=retrieved,
            valid_until=retrieved + timedelta(minutes=10)))
    return quotes


def _safe_url(value, domains):
    if not isinstance(value, str) or len(value) > 4096:
        return ""
    try:
        parts = urlsplit(value)
        host = parts.hostname or ""
        if (parts.scheme == "https" and not parts.username and not parts.password
                and parts.port in {None, 443}
                and any(host == d or host.endswith("." + d) for d in domains)):
            return value
    except ValueError:
        pass
    return ""


def _text(value, limit=300):
    return value[:limit] if isinstance(value, str) else ""


def parse_hotels(raw, binding):
    """只解释官方 search-hotel 的字段，不接受响应自行提供的完整报价或可订标记。"""
    if not isinstance(raw, dict) or type(raw.get("status")) is not int:
        raise ToolError("flyai_contract_invalid", "飞猪搜索响应不符合已核对的契约")
    if raw["status"] != 0:
        raise ToolError("flyai_service_failed", "飞猪搜索未成功，请检查账号权限或稍后重试")
    data = raw.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("itemList"), list):
        raise ToolError("flyai_contract_invalid", "飞猪搜索响应缺少酒店列表")
    rows = data["itemList"]
    if len(rows) > 100:
        raise ToolError("flyai_contract_invalid", "飞猪搜索返回酒店数量超出允许范围")
    candidates, rejected, seen = [], 0, set()
    for row in rows:
        if not isinstance(row, dict) or not _text(row.get("name")) or not _text(row.get("shId")):
            rejected += 1
            continue
        identity = _text(row["shId"], 100)
        if identity in seen:
            continue
        seen.add(identity)
        location = None
        try:
            lat, lon = float(row.get("latitude")), float(row.get("longitude"))
            if isfinite(lat) and isfinite(lon) and -90 <= lat <= 90 and -180 <= lon <= 180:
                location = {"name": _text(row["name"]), "lat": lat, "lon": lon,
                            "address": _text(row.get("address"))}
        except (ValueError, TypeError, OverflowError):
            pass
        candidates.append({
            "provider_hotel_id": identity, "hotel_name": _text(row["name"]),
            "location": location, "star": _text(row.get("star"), 50),
            "price_display": _text(row.get("price"), 80), "total_price": None,
            "price_complete": False, "available": None, "price_note": PRICE_NOTE,
            "detail_url": _safe_url(row.get("detailUrl"), ("feizhu.com", "fliggy.com", "taobao.com")),
            "image_url": _safe_url(row.get("mainPic"), ("alicdn.com",)),
        })
    if rows and not candidates:
        raise ToolError("flyai_contract_invalid", "飞猪返回的酒店记录均不符合契约")
    return {
        "status": "partial" if candidates else "empty", "source_name": SOURCE,
        "query": binding, "retrieved_at": now_local().isoformat(),
        "quotes": [], "candidates": candidates[:20], "rejected_records": rejected,
        "system_message": _text(raw.get("systemMessage"), 800),
        "unsupported_constraints": ["rooms", "travelers", "spending_style"],
        "missing_quote_fields": ["room_type", "availability", "occupancy", "total_price_including_taxes"],
        "price_note": PRICE_NOTE,
    }


def _invoke_cli(arguments, key, seconds):
    """密钥只传给子进程环境；不经 shell，不打印 stderr，输出有字节数和耗时上限。"""
    cli = INTEGRATION_DIR / "node_modules" / "@fly-ai" / "flyai-cli" / "dist" / "flyai-bundle.cjs"
    # 本机 Node 24 在 CLI 正常输出后触发 libuv 退出断言；Windows 使用项目内固定 Node 22。
    local_node = INTEGRATION_DIR / "node_modules" / "node-win-x64" / "bin" / "node.exe"
    node = str(local_node) if os.name == "nt" and local_node.is_file() else shutil.which("node")
    if not cli.is_file() or not node:
        raise ToolError("flyai_cli_not_installed", "请先安装项目 integrations/flyai 中的官方 CLI 依赖")
    allowed = {"PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "HOME", "USERPROFILE", "APPDATA",
               "LOCALAPPDATA", "TEMP", "TMP", "LANG", "LC_ALL", "TZ"}
    env = {k: v for k, v in os.environ.items() if k.upper() in allowed}
    env["FLYAI_API_KEY"] = key
    output, exceeded = bytearray(), Event()
    try:
        with subprocess.Popen([node, str(cli), *arguments], cwd=INTEGRATION_DIR, env=env,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0) as process:
            def collect():
                try:
                    while chunk := process.stdout.read(16384):
                        if len(output) + len(chunk) > MAX_RESPONSE_BYTES:
                            exceeded.set()
                            process.kill()
                            break
                        output.extend(chunk)
                except OSError:
                    exceeded.set()
                    process.kill()
            reader = Thread(target=collect, daemon=True)
            reader.start()
            try:
                process.wait(timeout=seconds)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
                raise ToolError("flyai_timeout", "飞猪搜索超时，未采用任何返回结果") from None
            finally:
                reader.join()
            if exceeded.is_set():
                raise ToolError("flyai_response_too_large", "飞猪搜索响应超出大小限制")
            if process.returncode:
                raise ToolError("flyai_cli_failed", "飞猪官方 CLI 未正常完成")
    except OSError:
        raise ToolError("flyai_cli_failed", "无法启动飞猪官方 CLI") from None
    check_execution()
    # 供应商意外回显凭证时直接拒绝，不能把它写入证据或前端。
    if key.encode() in output:
        raise ToolError("flyai_contract_invalid", "飞猪搜索返回了不应保存的内容")
    try:
        return json.loads(output)
    except (ValueError, UnicodeError, RecursionError):
        raise ToolError("flyai_contract_invalid", "飞猪搜索返回非 JSON 内容") from None


def search_hotels(settings, req, outbound=None, inbound=None,*,near_poi=None):
    if settings.offline_demo:
        raise ToolError("flyai_offline_disabled", "离线演示不会调用飞猪真实服务")
    key = settings.flyai_api_key.get_secret_value().strip()
    if not key:
        raise ToolError("flyai_not_configured", "未配置 FLYAI_API_KEY")
    binding = stay_binding(req, outbound, inbound)
    if (not binding["city"] or binding["check_in"] is None or binding["check_out"] is None
            or binding["check_in"] < now_local().date() or binding["check_out"] <= binding["check_in"]):
        raise ToolError("flyai_stay_invalid", "飞猪酒店搜索需要未来的有效入住、离店日期和城市")
    arguments = ["search-hotel", "--dest-name", binding["city"],
                 "--check-in-date", binding["check_in"].isoformat(),
                 "--check-out-date", binding["check_out"].isoformat(),
                 "--hotel-types", "酒店", "--hotel-stars", STYLE_STARS[req.spending_style.value],
                 "--sort", "price_asc"]
    if near_poi:arguments.extend(['--poi-name',near_poi])
    from app.workflow.telemetry import external_call
    with external_call("flyai", "search_hotel"):
        raw = _invoke_cli(arguments, key, remaining_timeout(settings.tool_timeout_seconds))
        binding = json.loads(json.dumps(binding, default=lambda x: x.model_dump(mode="json")
                                       if hasattr(x, "model_dump") else x.isoformat()))
        search = parse_hotels(raw, binding)
    quotes = search_price_quotes(search, req, outbound, inbound)
    search['quotes'] = [q.model_dump(mode='json') for q in quotes]
    search['status'] = 'ok' if quotes else search['status']
    by_name = {q.hotel_name: q for q in quotes}
    from app.domain.hotel_quotes import quote_note
    for row in search['candidates']:
        q = by_name.get(row['hotel_name'])
        row.update(budget_eligible=bool(q), total_price=q.total_price if q else None,
                   calculation_note=quote_note(q) if q else '价格、位置或住宿标准不满足本次核算要求')
    return search


def hotel_search_tool(settings, req, outbound, inbound, trip_id,*,near_poi=None):
    from langchain_core.tools import tool
    from app.tools.adapters import EmptyInput
    from app.tools.registry import bind_tool

    @tool("search_hotel_candidates", args_schema=EmptyInput)
    def query():
        """按服务端绑定日期搜索飞猪酒店，并按搜索价、间数、晚数核算住宿费用。"""
        return search_hotels(settings, req, outbound, inbound,near_poi=near_poi)

    return bind_tool(query, trip_id)


if __name__ == "__main__":
    import argparse
    from app.config import Settings
    from app.domain.models import TripRequirements

    parser = argparse.ArgumentParser(description="只读验证飞猪酒店搜索及搜索价住宿费用核算")
    parser.add_argument("--city", required=True)
    parser.add_argument("--check-in", required=True)
    parser.add_argument("--check-out", required=True)
    args = parser.parse_args()
    try:
        result = search_hotels(Settings(), TripRequirements(destination_city=args.city,
                               start_date=args.check_in, end_date=args.check_out))
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except ToolError as exc:
        print(json.dumps({"code": exc.code, "message": exc.message}, ensure_ascii=False))
        raise SystemExit(1)
