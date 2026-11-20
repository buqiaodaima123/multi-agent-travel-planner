"""已核验模型规格、角色预算与保守计数。估算始终标明，响应 usage 才是实际用量。"""

from dataclasses import asdict
import json
import math
from urllib.parse import urlsplit
from hashlib import sha256
from functools import lru_cache
from pathlib import Path

from app.context.contracts import Budget, ContextError

DEFAULTS = {
    "coordinator": {"input_limit": 24576, "output_reserve": 4096, "safety_margin": 4096},
    "planner": {"input_limit": 32768, "output_reserve": 16384, "safety_margin": 8192},
    "validator": {"input_limit": 32768, "output_reserve": 8192, "safety_margin": 8192},
    "guide_review": {"input_limit": 32768, "output_reserve": 8192, "safety_margin": 8192},
    "research": {"input_limit": 24576, "output_reserve": 4096, "safety_margin": 4096},
    "transport": {"input_limit": 24576, "output_reserve": 4096, "safety_margin": 4096},
    "repair": {"input_limit": 24576, "output_reserve": 4096, "safety_margin": 4096},
}

# 大窗口（≥ 256K）改用与容量匹配的应用预算。
# 为什么必须分两套：没有配置 tokenizer 时按 UTF-8 字节保守计数，中文 1 字 ≈ 3 个单位；
# coordinator 的系统提示词 + LLMDecision Schema 实测约 19872 单位，占旧预算 24576 的 81%。
# 一次格式修复（按既有规则携带完整无效输出）或一轮交互历史就会触发
# context_required_overflow，用户看到"必保信息超过输入预算"，但这并不是任务太大。
# 窗口 1M 时把应用预算压在 24K 没有收益，只会在正常对话里制造假失败。
LARGE_WINDOW_THRESHOLD = 262144
# 输出预留按 2026-10-29 本机真实调用校准：
#   5 天紧凑行程 planner 实际输出 8.5k / 13.3k tokens，16,384 上限被写满后截断；
#   同行程 validator 7.0k / 7.3k，8,192 上限已用 89%；
#   coordinator 一次追问输出 4,049，4,096 上限已用 99%。
# 输出量随天数与每日景点数线性增长，所以按"实测最坏值 × 约 2 倍"给余量，而不是按典型值。
LARGE_WINDOW_PROFILES = {
    "coordinator": {"input_limit": 65536, "output_reserve": 8192, "safety_margin": 8192},
    "planner": {"input_limit": 131072, "output_reserve": 32768, "safety_margin": 16384},
    "validator": {"input_limit": 65536, "output_reserve": 32768, "safety_margin": 8192},
    "guide_review": {"input_limit": 65536, "output_reserve": 16384, "safety_margin": 8192},
    "research": {"input_limit": 32768, "output_reserve": 4096, "safety_margin": 4096},
    "transport": {"input_limit": 32768, "output_reserve": 4096, "safety_margin": 4096},
    "repair": {"input_limit": 32768, "output_reserve": 4096, "safety_margin": 4096},
}

# 2026-10-29 官方 API 文档：deepseek-flash -> DeepSeek-V4.1-Flash-1017。
# 固定官方文件版本与摘要，不在运行时下载，不把旧 V3 tokenizer 套给 Flash。
FLASH_TOKENIZER_REVISION = "314113f8a7dadb388215396ba5fbee2c610a04d6"
FLASH_TOKENIZER_SHA256 = "c90dfa01249db1be4245780a052ede752e1361c612ac6d08e2bdada7d599476b"
FLASH_TOKENIZER_PATH = Path(__file__).resolve().parents[2] / "assets/tokenizers/deepseek-v4.1-flash/tokenizer.json"


def official_flash(settings):
    parsed = urlsplit(settings.llm_base_url)
    return (parsed.scheme == "https" and parsed.hostname == "api.deepseek.com" and parsed.port in (None, 443)
            and parsed.path.rstrip("/") in ("", "/v1") and not parsed.query and not parsed.fragment
            and parsed.username is None and parsed.password is None and settings.llm_model == "deepseek-flash")


@lru_cache(maxsize=4)
def load_tokenizer(path, modified, size, expected_hash=None):
    """按文件版本复用分词器；内置文件还须匹配已核对的官方摘要。"""
    from tokenizers import Tokenizer
    if expected_hash and sha256(Path(path).read_bytes()).hexdigest() != expected_hash:
        raise ValueError("Bundled tokenizer checksum mismatch")
    return Tokenizer.from_file(path)


def serialized(value):
    """统一稳定 JSON；不先截断 JSON，也不把字符长度冒充模型 tokens。"""
    return json.dumps(value, ensure_ascii=False, default=str, separators=(",", ":"))


def resolve_budget(settings, agent):
    """仅给核验过的官方精确端点使用登记规格；兼容代理或未知模型必须显式配置。

    DeepSeek Flash 的 2026-10-27 /models 返回窗口 1048576、最大输出 393216。
    这是规格登记，不代表此别名以后永不变更；变更服务/别名规格时更新配置或登记版本。
    """
    known = official_flash(settings)
    window = settings.llm_context_window or (1048576 if known else None)
    maximum = settings.llm_max_output_tokens or (393216 if known else None)
    if window is None or maximum is None:
        raise ContextError("无法确认模型容量，请显式配置上下文窗口与最大输出", code="context_window_unconfigured")
    if set(settings.context_profiles) - set(DEFAULTS):
        raise ContextError("上下文预算包含未注册角色", code="context_budget_invalid")
    overrides = settings.context_profiles.get(agent, {})
    if set(overrides) - set(DEFAULTS[agent]) or any(type(value) is not int or value <= 0 for value in overrides.values()):
        raise ContextError("角色上下文预算配置不合法", code="context_budget_invalid")
    # 容量足够大时用大窗口预算；小窗口（含用户显式配置的 32K/128K）继续用保守值，
    # 避免把"给 1M 窗口的默认值"套到小模型上导致配置校验直接失败。
    base_profile = LARGE_WINDOW_PROFILES[agent] if window >= LARGE_WINDOW_THRESHOLD else DEFAULTS[agent]
    profile = {**base_profile, **overrides}
    if profile["input_limit"] + profile["output_reserve"] + profile["safety_margin"] > window or profile["output_reserve"] > maximum:
        raise ContextError("输入预算、输出预留或安全余量超过已配置模型容量", code="context_budget_invalid")
    revision = "verified-2026-10-27" if known and settings.llm_context_window is None and settings.llm_max_output_tokens is None else "explicit"
    # 绑定值只输出指纹，避免自定义地址的路径或用户信息扩散到日志。
    binding = sha256(serialized({"endpoint": settings.llm_base_url, "model": settings.llm_model,
                                "revision": revision, "window": window, "output": maximum}).encode()).hexdigest()
    return Budget(window, maximum, **profile, binding=binding, capacity_source=revision)


class TokenCounter:
    """本地匹配分词器加协议估算；不可用则按 UTF-8 字节保守计数，不宣称精确上界。"""

    def __init__(self, settings, budget):
        """加载本地 tokenizer 不联网、不执行远程代码，匹配失败明确报告降级。"""
        self.tokenizer, self.method, self.reason, self.factor = None, "conservative_bytes", "tokenizer_not_configured", 1.0
        self.tokenizer_source = None
        path = settings.context_tokenizer_path
        bundled = not path and not settings.context_tokenizer_binding and official_flash(settings)
        if bundled:
            path = FLASH_TOKENIZER_PATH
        if path:
            if not bundled and settings.context_tokenizer_binding != budget.binding:
                self.reason = "tokenizer_binding_mismatch"
            else:
                try:
                    stat = path.stat()
                    self.tokenizer = load_tokenizer(str(path), stat.st_mtime_ns, stat.st_size,
                                                   FLASH_TOKENIZER_SHA256 if bundled else None)
                    self.method, self.reason = "matched_text_with_protocol_estimate", None
                    self.tokenizer_source = ({"repository": "deepseek-ai/DeepSeek-V4.1-Flash",
                                              "revision": FLASH_TOKENIZER_REVISION, "sha256": FLASH_TOKENIZER_SHA256}
                                             if bundled else {"source": "configured_local"})
                except Exception:
                    self.reason = "tokenizer_unavailable"

    def content(self, value):
        """按实际将发送的序列化文本计数，类别统计不冒充完整请求总计。"""
        text = value if isinstance(value, str) else serialized(value)
        count = len(self.tokenizer.encode(text).ids) if self.tokenizer else len(text.encode("utf-8"))
        return math.ceil(count * self.factor)

    def request(self, body):
        """计入全部序列化参数、消息、Schema/工具定义和协议余量，故意宁可多算。

        tokenizer 即使匹配也无法复现提供商隐藏 chat template，所以整请求仍标估算。
        JSON 参数名也计入保守估算，避免将 HTTP 字节数称为精确计费 tokens。
        """
        overhead = 128 + 32 * len(body.get("messages", [])) + 256 * len(body.get("tools") or [])
        return self.content(body) + math.ceil(overhead * self.factor)

    def calibrate(self, estimated, actual):
        """真实 usage 仅提高低估后的保守系数，不因一次低用量自动放松后续预算。"""
        if actual and estimated and actual > estimated:
            self.factor *= actual / estimated * 1.1


def validate_request(body, budget, counter, *, required=False):
    """最终请求检查由预组装与真实 HTTP 发送共同调用，工具配对不能按预算拆散。"""
    pending = set()
    for message in body.get("messages", []):
        if message.get("role") == "tool":
            call_id = message.get("tool_call_id")
            if call_id not in pending:
                raise ContextError("工具结果缺少对应调用", code="context_tool_sequence_invalid")
            pending.remove(call_id)
        else:
            if pending:
                raise ContextError("工具调用与结果必须完整配对", code="context_tool_sequence_invalid")
            calls = [item.get("id") for item in message.get("tool_calls") or []]
            if any(not item for item in calls) or len(calls) != len(set(calls)):
                raise ContextError("工具调用标识重复或为空", code="context_tool_sequence_invalid")
            pending.update(calls)
    if pending:
        raise ContextError("工具调用缺少结果", code="context_tool_sequence_invalid")
    total = counter.request(body)
    if total > budget.input_limit or total + budget.output_reserve + budget.safety_margin > budget.window:
        # 消息里直接给出数字与可操作的配置项：用户看到的"必保信息超过输入预算"过去没有
        # 任何数量信息，无法判断是任务太大还是静态提示词/Schema 已经吃掉预算。
        kind = "必保信息" if required else "最终请求"
        raise ContextError(
            f"{kind}超过输入预算：约 {total} 单位 > 上限 {budget.input_limit}"
            "（含系统提示、Schema、工具与协议开销）；请缩小任务范围，"
            "或用 TRAVEL_CONTEXT_PROFILES 提高该角色 input_limit",
            code="context_required_overflow" if required else "context_input_overflow",
            details={"estimated_input": total, "input_limit": budget.input_limit,
                     "count_method": counter.method,
                     "remedy": "shrink_task_or_raise_context_profiles"},
        )
    return total
