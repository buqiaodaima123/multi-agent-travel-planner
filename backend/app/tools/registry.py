"""服务端维护的工具权限清单；工具正文和模型参数不能增加能力或变更调用角色。"""

from dataclasses import dataclass
from types import MappingProxyType
from app.auth import current_actor
from app.memory.scope import current_owner


@dataclass(frozen=True)
class ToolPolicy:
    """工具执行政策；业务只读允许派生索引缓存，但不允许修改用户确认或正式计划。"""

    roles: frozenset[str]
    source: str
    output: str
    read_only: bool = True
    retry_codes: frozenset[str] = frozenset()


@dataclass(frozen=True)
class BoundTool:
    """服务端工厂生成的能力票据；模型只能提供参数，不能构造或更换绑定资源。"""

    tool: object
    trip_id: str
    actor: object
    memory_owner: str
    cache_scope: dict | None = None

    @property
    def name(self):
        """兼容 LangChain 工具名，但执行权限只读取当前服务端注册表。"""
        return self.tool.name

    @property
    def args_schema(self):
        """输入 Schema 来自服务端工厂，调用者不能通过参数放宽字段。"""
        return self.tool.args_schema

    @property
    def args(self):
        """兼容 LangChain 的可检查参数清单；权限仍只来自服务端政策。"""
        return self.tool.args

    def invoke(self, arguments):
        """兼容现有直接工具测试；正式业务统一通过 RunContext.invoke_tool 校验票据。"""
        return self.tool.invoke(arguments)


def bind_tool(tool, trip_id, *, cache_scope=None):
    """创建时冻结可信身份和旅行；运行时逐项核对，阻断同名异旅行工具替换。"""
    return BoundTool(tool, trip_id, current_actor(), current_owner(), cache_scope)


TOOL_POLICIES = MappingProxyType({
    "amap_resolve_destination": ToolPolicy(frozenset({"coordinator"}), "高德目的地定位", "dict"),
    "search_memory": ToolPolicy(frozenset({"coordinator", "research", "transport", "planner", "validator", "guide_review"}), "用户记忆", "MemoryResult"),
    "search_knowledge": ToolPolicy(frozenset({"research", "guide_review"}), "知识库", "KnowledgeToolOutput"),
    "read_knowledge_document": ToolPolicy(frozenset({"guide_review"}), "用户资料", "KnowledgeToolOutput"),
    "get_place_info": ToolPolicy(frozenset({"research", "planner", "validator", "guide_review"}), "公共景点事实库", "dict"),
    "amap_poi_search": ToolPolicy(frozenset({"research"}), "高德地图 POI", "list[PoiInfo]", retry_codes=frozenset({"amap_network_error", "amap_service_unavailable"})),
    "amap_nearby_search": ToolPolicy(frozenset({"research"}), "高德周边地点", "list[PoiInfo]"),
    "amap_weather": ToolPolicy(frozenset({"research"}), "高德天气", "list[WeatherDay]", retry_codes=frozenset({"amap_network_error", "amap_service_unavailable"})),
    "amap_geocode_hotel": ToolPolicy(frozenset({"research"}), "高德地理编码", "GeoPoint"),
    "amap_route": ToolPolicy(frozenset({"research"}), "高德路径规划", "RouteLeg"),
    "amap_local_route": ToolPolicy(frozenset({"research", "planner", "transport"}), "高德公交地铁与步行路径", "RouteLeg"),
    # 只用于交通 Agent 补查车站/机场到酒店或家的末段接驳；起终点由服务端绑定。
    # repair 角色只在返工节点内运行，仍只能调用这一条已绑定查询。
    "amap_transfer_route": ToolPolicy(frozenset({"transport", "repair"}), "高德末段接驳", "dict"),
    "search_transport": ToolPolicy(frozenset({"transport"}), "交通服务", "TransportQueryResult"),
    "budget_query_hotels": ToolPolicy(frozenset({"repair"}), "酒店报价服务", "dict"),
    "search_hotel_quotes": ToolPolicy(frozenset({"transport"}), "酒店报价服务", "list[HotelQuote]"),
    "search_hotel_candidates": ToolPolicy(frozenset({"transport"}), "飞猪 AI 酒店搜索", "dict"),
    "budget_query_hotel_routes": ToolPolicy(frozenset({"repair"}), "高德酒店接驳与费用比较", "dict"),
    "budget_query_public_transport": ToolPolicy(frozenset({"repair"}), "高德公共交通与费用比较", "dict"),
    "budget_compare_transport": ToolPolicy(frozenset({"repair"}), "交通查询与费用比较", "dict"),
    "budget_evaluate": ToolPolicy(frozenset({"repair"}), "预算约束比较", "dict"),
})
