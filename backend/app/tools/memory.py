"""只读记忆工具：身份和旅行上下文由工作流绑定，模型只提供检索意图。"""

from collections.abc import Callable

from langchain_core.tools import tool

from app.domain.models import TripRequirements
from app.memory.context import build_query
from app.memory.contracts import MemoryTask
from app.memory.manager import MemoryService
from app.tools.registry import bind_tool
from pydantic import BaseModel, ConfigDict, Field


class MemoryToolInput(BaseModel):
    """模型只能表达任务与查询词，未知身份、范围和条件字段全部拒绝。"""

    model_config = ConfigDict(extra="forbid")
    task: MemoryTask = "lookup"
    query: str = Field(default="", max_length=4000)


def create_memory_search_tool(memory: MemoryService, trip_id: str,
                              requirements: Callable[[], TripRequirements], *, use_message_context=False):
    """每次调用从绑定的上下文读取需求；不暴露 owner、主体或伪造条件的参数。"""

    @tool("search_memory", args_schema=MemoryToolInput)
    def search_memory(task: MemoryTask = "lookup", query: str = "") -> dict:
        """读取当前旅行适用的约束与偏好，返回来源、版本、命中理由和待澄清问题。"""
        # 工具只是适配层，生命周期和检索政策仍由 MemoryService 负责。
        request = build_query(requirements(), trip_id=trip_id, task=task, text=query,
                              use_message_context=use_message_context)
        return memory.search(request).model_dump(mode="json")

    return bind_tool(search_memory, trip_id)
