"""动态航空地点检索：城市与机场使用各自身份，不维护应用内城市编码表。"""
from datetime import datetime
import re
from time import monotonic
from typing import Literal

import httpx
from pydantic import BaseModel

from app.errors import ToolError
from app.tools.execution import check_execution, remaining_timeout

ENDPOINT = "https://autocomplete.travelpayouts.com/places2"
SOURCE = "https://support.travelpayouts.com/hc/en-us/articles/203956153-API-for-mobile-apps"
# 仅缓存公共地点元数据，不含用户身份、凭证、日期或报价。重启后自动重新查询。
_CACHE = {}
CACHE_SECONDS = 86400


def normalize_name(name):
    return name.strip().removesuffix("市").casefold()


class AviationLocation(BaseModel):
    query: str
    code: str
    name: str
    kind: Literal["city", "airport"]
    city_code: str
    city_name: str = ""
    country_code: str = ""
    country_name: str = ""
    state_code: str = ""
    source_url: str = SOURCE
    retrieved_at: str


class AviationLocationResolver:
    def __init__(self, *, transport=None, cache=None):
        self.transport = transport
        self.cache = _CACHE if cache is None else cache

    def resolve(self, query, *, required_kind=None):
        term = query.strip().removesuffix("市")
        if not term:
            raise ToolError("aviation_location_not_found", "请先明确出发地和目的地城市")
        key = (required_kind+":" if required_kind else "") + normalize_name(term)
        cached = self.cache.get(key)
        if cached and cached[0] > monotonic():
            return cached[1].model_copy(update={"query":query})
        code_query = bool(re.fullmatch(r"[A-Za-z]{3}", term))
        airport_query = bool(re.search(r"机场|機場|\bairport\b", term, re.I))
        kinds = ["city","airport"] if code_query else ["airport"] if airport_query else ["city"]
        if required_kind is not None:
            if required_kind not in {"city","airport"}:raise ValueError("unsupported location kind")
            kinds = [required_kind]
        params = [("term",term),("locale","zh-Hans"),*[("types[]",kind) for kind in kinds]]
        from app.workflow.telemetry import external_call
        try:
            with external_call("airport_catalog","lookup"), httpx.Client(timeout=remaining_timeout(4),trust_env=False,transport=self.transport) as client:
                response = client.get(ENDPOINT,params=params)
                check_execution()
                response.raise_for_status()
                data = response.json()
                if not isinstance(data,list):
                    raise ToolError("aviation_location_invalid_response", "航空地点检索未返回可用的地点资料")
        except httpx.HTTPError:
            raise ToolError("aviation_location_unavailable", "航空地点检索服务暂未完成查询，请重试；不能据此判断没有航班") from None
        except ValueError:
            raise ToolError("aviation_location_invalid_response", "航空地点检索未返回可用的地点资料") from None
        candidates = {}
        for row in data:
            if not isinstance(row,dict) or row.get("type") not in kinds:
                continue
            code = row.get("code","")
            if not isinstance(code,str) or not re.fullmatch(r"[A-Z]{3}",code):
                continue
            kind = row["type"]
            city_code = code if kind=="city" else row.get("city_code","")
            if not isinstance(city_code,str) or not re.fullmatch(r"[A-Z]{3}",city_code):
                continue
            candidate = AviationLocation(query=query,code=code,name=str(row.get("name") or code),kind=kind,
                city_code=city_code,city_name=str(row.get("city_name") or row.get("name") or ""),
                country_code=str(row.get("country_code") or ""),country_name=str(row.get("country_name") or ""),
                state_code=str(row.get("state_code") or ""),retrieved_at=datetime.now().isoformat(timespec="seconds"))
            candidates[(kind,code)] = candidate
        found = list(candidates.values())
        if code_query:
            found = [c for c in found if c.code == term.upper()]
            # 同一码同时代表城市和机场时，未指定机场的输入保留城市范围。
            cities = [c for c in found if c.kind=="city"]
            if cities and required_kind is None:found=cities
        exact = [c for c in found if normalize_name(c.name)==normalize_name(term)]
        if exact:
            found = exact
        if not found:
            raise ToolError("aviation_location_not_found", f"未查到“{query}”对应的航空地点，请补充城市名及国家/地区；不会自动替换为其他城市")
        if len(found)>1:
            choices = "；".join(f"{c.name}（{c.country_name or c.country_code} {c.state_code}，{c.code}）" for c in found[:6])
            raise ToolError("aviation_location_ambiguous", f"“{query}”匹配到多个航空地点：{choices}。请说明国家、地区或选择对应的三字码",details={"candidates":[c.model_dump() for c in found]})
        selected = found[0]
        if len(self.cache)>=512:
            self.cache.pop(next(iter(self.cache)))
        self.cache[key] = (monotonic()+CACHE_SECONDS,selected)
        return selected.model_copy(deep=True)


def flight_location(name, settings, resolver=None):
    """显式部署覆盖仍有效；默认始终查航空地点服务，不依赖硬编码城市。"""
    override = settings.tripmate_city_codes.get(name,settings.tripmate_city_codes.get(name.strip().removesuffix("市")))
    if override is not None:
        if not re.fullmatch(r"[A-Z]{3}",override):
            raise ToolError("transport_city_code_required", "显式配置的航空城市编码无效")
        return AviationLocation(query=name,code=override,name=name,kind="city",city_code=override,
            city_name=name,source_url="",retrieved_at=datetime.now().isoformat(timespec="seconds"))
    return (resolver or AviationLocationResolver()).resolve(name)
