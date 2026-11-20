"""集中定义 Agent 的职责、输入输出和当前执行方式。

LangGraph 负责调度与正式状态写入，Agent 只返回任务结果。目录不保存旅行数据，
也不创建带历史的全局实例。研究和交通目前是工具工作流；后续接入 @tool 时，
再显式增加模型决策任务，不能把尚未执行的查询写成成功结果。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from types import MappingProxyType
from typing import Literal

from app.errors import ConfigurationError


@dataclass(frozen=True)
class AgentDefinition:
    """不可变的角色契约；只描述职责，不包含用户资料、密钥或运行状态。"""

    name: str
    label: str
    responsibility: str
    execution: Literal["model", "tool_workflow"]
    inputs: tuple[str, ...]
    output_contract: str
    # 一个角色可承担多个任务，但不能通过提示词名字切换到其他角色的职责。
    prompt_tasks: tuple[str, ...]
    # 有边界的工具决策任务：每轮输出一个动作，由代码执行并回传 observation。
    react_tasks: tuple[str, ...] = ()
    react_output: str = ""


# 前五个角色对应规划主链；攻略评审按需执行。只读目录避免请求修改全局角色定义。
AGENTS = MappingProxyType({
    "coordinator": AgentDefinition(
        name="coordinator", label="需求协调", execution="model",
        responsibility="识别意图、补全需求并提出任务范围，交给工作流决定状态流转。",
        inputs=("user_message", "requirements", "missing_required", "trip_stage",
                "accepted_itinerary_summary", "memory_context", "today", "task_context", "collection_only", "recent_messages"),
        output_contract="LLMDecision", prompt_tasks=("coordinator",),
    ),
    "research": AgentDefinition(
        name="research", label="资料研究", execution="tool_workflow",
        responsibility="查询本次旅行资料，保留来源、时效、失败和未核验信息。",
        inputs=("requirements", "当前任务", "本次旅行资料库", "工具结果"),
        output_contract="ResearchResult", prompt_tasks=("research",),
        react_tasks=("research_react",), react_output="ReactAction",
    ),
    "transport": AgentDefinition(
        name="transport", label="交通比较", execution="tool_workflow",
        responsibility="查询候选，由确定性代码检查接续、时间窗与费用后给出范围内推荐。",
        inputs=("requirements", "已购票", "报价证据", "组合计算结果"),
        output_contract="TransportBundle", prompt_tasks=("transport",),
        react_tasks=("transport_react",), react_output="ReactAction",
    ),
    "planner": AgentDefinition(
        name="planner", label="行程规划", execution="model",
        responsibility="根据证据生成草案或指定日期的修改草案，不写入正式版本。",
        inputs=("requirements", "candidate_pois", "weather", "travel_times", "windows",
                "selected_transport", "documents", "memory_context", "locked_items",
                "base_itinerary", "scope_day_indexes", "instruction", "previous_issues", "memory_effects",
                "max_sights_per_day", "cost_currency", "cost_scope", "budget_guidance", "current_request", "task_context", "base_version_id"),
        output_contract="PlanOut", prompt_tasks=("planner", "revision"),
    ),
    "validator": AgentDefinition(
        name="validator", label="约束核验", execution="model",
        responsibility="复核体验与证据冲突，补充问题，不推翻确定性规则检查。",
        inputs=("requirements", "days", "budget", "windows", "evidence",
                "scope_day_indexes", "rule_issues", "memory_context", "memory_effects", "max_sights_per_day",
                "current_request", "task_context", "base_version_id", "locked_items"),
        output_contract="IssuesOut", prompt_tasks=("validator",),
    ),
    "guide_review": AgentDefinition(
        name="guide_review", label="攻略评审", execution="model",
        responsibility="按本次约束评审攻略，引用原文与外部证据，不覆盖原攻略或行程。",
        inputs=("requirements", "windows", "document", "chunks", "external_evidence", "retrieval", "memory_context",
                "current_request", "task_context"),
        output_contract="GuideReviewOut", prompt_tasks=("guide_review",),
    ),
    "repair": AgentDefinition(
        name="repair", label="返工修复", execution="tool_workflow",
        responsibility="依据结构化问题选择补查或局部修复动作，不放宽用户硬条件。",
        inputs=("requirements", "issues", "repair_issues", "available_tools", "action_log",
                "hard_constraints", "selected_transport", "current_request", "task_context"),
        output_contract="ReactResult", prompt_tasks=("repair",),
        react_tasks=("repair_react", "budget_react"), react_output="ReactAction",
    ),
})


def get_agent_definition(name: str) -> AgentDefinition:
    """只接受已注册角色；配置错误在模型调用之前失败。"""
    try:
        return AGENTS[name]
    except KeyError as exc:
        raise ConfigurationError(f"未注册的 Agent：{name}", code="agent_not_registered") from exc


def validate_model_task(agent: str, prompt_name: str, schema_name: str) -> AgentDefinition:
    """检查任务归属及输出契约，防止角色越界或接收错误的结构化输出。

    研究/交通还没有模型工具循环，所以当前不允许直接调用模型生成查询结果。
    输出类型用名称关联，避免目录反向导入各 Agent 而形成循环依赖；实际内容仍由
    LLMClient 中传入的 Pydantic schema 校验。
    """
    definition = get_agent_definition(agent)
    if definition.execution != "model":
        raise ConfigurationError(
            f"{definition.label}当前由工具工作流执行，尚未开放模型任务",
            code="agent_model_task_unavailable",
        )
    if prompt_name not in definition.prompt_tasks:
        raise ConfigurationError(
            f"{definition.label}不能执行提示词任务：{prompt_name}", code="agent_task_mismatch",
        )
    if schema_name != definition.output_contract:
        raise ConfigurationError(
            f"{definition.label}应返回 {definition.output_contract}，收到 {schema_name}",
            code="agent_output_contract_mismatch",
        )
    return definition


def validate_react_task(agent: str, prompt_name: str, schema_name: str) -> AgentDefinition:
    """校验有限工具循环的任务归属；未声明 react 任务的角色不能进入模型决策。"""
    definition = get_agent_definition(agent)
    if prompt_name not in definition.react_tasks:
        raise ConfigurationError(
            f"{definition.label}没有声明工具决策任务：{prompt_name}",
            code="agent_react_task_unavailable",
        )
    if definition.react_output and schema_name != definition.react_output:
        raise ConfigurationError(
            f"{definition.label}的工具决策应返回 {definition.react_output}，收到 {schema_name}",
            code="agent_output_contract_mismatch",
        )
    return definition


def describe_agents() -> list[dict]:
    """返回可检查的框架定义；不触发模型、工具或记忆读取。"""
    return [{**asdict(definition), "formal_state_owner": "workflow"} for definition in AGENTS.values()]
