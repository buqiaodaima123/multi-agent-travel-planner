"""协调 Agent：意图识别、需求补全、修改范围解析。

离线演示使用规则解析；真实模式使用 LLM 结构化输出。两条路径都只写入
用户明确表达的信息，不猜测日期、预算、酒店位置。
"""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.agents.base import LLMClient
from app.config import Settings
from app.domain.models import (
    BudgetScope,
    MemoryConditions,
    MemoryScope,
    MemoryStrength,
    Pace,
    TripRequirements,
    TripStage,
    deep_merge,
)
from app.errors import ConfigurationError, ModelOutputError
from app.domain.requirements_patch import RequirementsPatch
from app.memory.context import extract_travel_context, explicit_preferences
from app.tools.base import RunContext

CN_DIGITS = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def cn_number(text: str) -> int | None:
    text = text.strip()
    if text.isdigit():
        return int(text)
    if "十" in text:
        parts = text.split("十", 1)
        tens = CN_DIGITS.get(parts[0], 1) if parts[0] else 1
        ones = CN_DIGITS.get(parts[1], 0) if len(parts) > 1 and parts[1] else 0
        return tens * 10 + ones
    if text in CN_DIGITS:
        return CN_DIGITS[text]
    return None


class RevisionIntent(BaseModel):
    """局部修改范围及补问；输出不得携带未定义的控制命令。"""

    model_config = ConfigDict(extra="forbid")
    scope_day_indexes: list[int] = []
    instruction: str = ""
    questions: list[str] = []


class MemorySuggestion(BaseModel):
    """模型只提出候选；条件和范围必须随内容一起进入待确认记录。"""

    model_config = ConfigDict(extra="forbid")

    key: str
    value: str
    subject: str = "self"
    scope: MemoryScope = MemoryScope.GLOBAL
    scope_value: str = ""
    conditions: MemoryConditions = Field(default_factory=MemoryConditions)
    strength: MemoryStrength = MemoryStrength.PREFERENCE


class LLMDecision(BaseModel):
    """协调结果使用可检查的需求补丁，未知字段在 LLM 格式修复入口被拒绝。"""

    model_config = ConfigDict(extra="forbid")

    intent: Literal["plan", "revise", "clarify", "edit_requirements"] = "plan"
    requirements_patch: RequirementsPatch = Field(default_factory=RequirementsPatch)
    revision: RevisionIntent | None = None
    questions: list[str] = []
    memory_suggestion: MemorySuggestion | None = None
    destination_suggestions: list[str] = Field(default_factory=list,description="仅说省份时，结合天数、兴趣、出发地给2至3条候选路线及取舍；这是待选择的推荐，不冒充已查询的车票或用户已确认城市")


class CoordinatorDecision(BaseModel):
    intent: Literal["plan", "revise", "clarify", "edit_requirements"] = "plan"
    requirements: TripRequirements
    revision: RevisionIntent | None = None
    questions: list[str] = []
    memory_suggestion: MemorySuggestion | None = None
    mode: str = "offline_rule"
    patch_fields: list[str] = []


def normalize_requirements(req: TripRequirements) -> TripRequirements:
    """补齐日期/时长，处理 HH:MM 形式的时间。"""
    if req.start_date and req.end_date and not req.duration_days:
        req.duration_days = req.days
    if req.start_date and req.duration_days and not req.end_date:
        req.end_date = req.start_date + timedelta(days=max(1, req.duration_days) - 1)
    if req.end_date and req.duration_days and not req.start_date:
        req.start_date = req.end_date - timedelta(days=max(1, req.duration_days) - 1)
    if req.start_date and req.earliest_departure and req.earliest_departure.date() != req.start_date:
        # 若传的是纯时间，则挂到出发日期
        if (req.earliest_departure.year, req.earliest_departure.month, req.earliest_departure.day) == (1900, 1, 1):
            req.earliest_departure = datetime.combine(req.start_date, req.earliest_departure.time())
    if req.end_date and req.latest_return and req.latest_return.date() != req.end_date:
        if (req.latest_return.year, req.latest_return.month, req.latest_return.day) == (1900, 1, 1):
            req.latest_return = datetime.combine(req.end_date, req.latest_return.time())
    return req


def _parse_date_text(text: str) -> date | None:
    text = text.strip()
    match = re.match(r"(20\d{2})[-/年](\d{1,2})[-/月](\d{1,2})日?", text)
    if match:
        return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    match = re.match(r"(\d{1,2})月(\d{1,2})[日号]", text)
    if match:
        return date(date.today().year, int(match.group(1)), int(match.group(2)))
    return None


def _find_dates(message: str) -> list[date]:
    patterns = [
        r"(20\d{2}[-/年]\d{1,2}[-/月]\d{1,2}日?)",
        r"(\d{1,2}月\d{1,2}[日号])",
    ]
    found: list[date] = []
    for pattern in patterns:
        for match in re.finditer(pattern, message):
            parsed = _parse_date_text(match.group(1))
            if parsed and parsed not in found:
                found.append(parsed)
    return found


def _parse_time_after(message: str, keyword_pattern: str) -> time | None:
    pattern = (
        keyword_pattern
        + r"[^0-9]{0,12}(?:(上午|早上|早晨|凌晨|下午|晚上|傍晚|夜间)\s*)?"
        + r"(\d{1,2})\s*[:：点]\s*(\d{1,2})?"
    )
    match = re.search(pattern, message)
    if not match:
        return None
    period = match.group(1) or ""
    hour = int(match.group(2))
    minute = int(match.group(3) or 0)
    if hour > 23 or minute > 59:
        return None
    if period in {"下午", "晚上", "傍晚", "夜间"} and hour < 12:
        hour += 12
    if period == "凌晨" and hour == 12:
        hour = 0
    return time(hour, minute)


def _extract_revision_scope(message: str, total_days: int) -> list[int]:
    targets: list[int] = []
    for match in re.finditer(r"第([一二两三四五六七八九十\d]{1,3})天|(首日)|(最后一天)", message):
        if match.group(1):
            number = cn_number(match.group(1))
            if not number:
                continue
            index = number - 1
        elif match.group(2):
            index = 0
        else:
            index = max(0, total_days - 1) if total_days else 0
        tail = message[match.end() : match.end() + 8]
        head = message[max(0, match.start() - 6) : match.start()]
        if any(word in tail for word in ("别动", "不动", "不改", "保留", "不变")):
            continue
        if "除了" in head:
            continue
        if index not in targets:
            targets.append(index)
    if any(phrase in message for phrase in ("全部重排", "都改", "整体重排")):
        targets = list(range(total_days)) if total_days else targets
    return sorted(targets)


def _extract_patch(message: str, req: TripRequirements) -> dict[str, Any]:
    # 长期习惯、假设场景只用于提出记忆建议，不当成本次旅行的需求。
    # 离线规则无法可靠区分混合句；要求用户将本次选择单独说明。
    if re.search(r"记住|以后|平时|通常|如果|假如", message):
        return {}
    patch: dict[str, Any] = {}
    if re.search(r"公交|地铁|公共交通", message) and not re.search(r"不坐|不用|不要.*(?:公交|地铁)", message):
        patch["local_transport_preference"] = "public"
    elif re.search(r"打车优先|优先打车|全程打车", message):
        patch["local_transport_preference"] = "taxi"
    elif re.search(r"步行优先|优先步行", message):
        patch["local_transport_preference"] = "walk"
    dates = _find_dates(message)
    if dates:
        patch["start_date"] = dates[0]
        if len(dates) >= 2:
            patch["end_date"] = dates[1]
    duration_match = re.search(r"(?<!第)(?<!最后)(?:玩|共|去|旅行)?\s*([一二两三四五六七八九十\d]{1,3})\s*天", message)
    if duration_match:
        number = cn_number(duration_match.group(1))
        if number and 1 <= number <= 14:
            patch["duration_days"] = number

    city_end = r"(?=玩|旅游|旅行|共|[一二两三四五六七八九十\d]{1,3}天|[，,。；;\s]|$)"
    origin_match = re.search(
        r"从([\u4e00-\u9fa5]{2,12}?)(?:出发)?(?:去|到|飞往|前往)([\u4e00-\u9fa5]{2,12}?)" + city_end,
        message,
    )
    if origin_match:
        patch["origin_city"] = origin_match.group(1)
        patch["destination_city"] = origin_match.group(2)
    else:
        dest_match = re.search(
            r"(?:目的地(?:是|为|[:：])?|去|到|飞往|前往)([\u4e00-\u9fa5]{2,12}?)" + city_end, message
        )
        # “和朋友去旅行/带父母去度假”补充的是场景，动作名不能覆盖已有目的地。
        if dest_match and dest_match.group(1) not in {"旅行", "旅游", "度假", "出差", "游玩", "玩耍"}:
            patch["destination_city"] = dest_match.group(1)
        origin_only = re.search(r"从([\u4e00-\u9fa5]{2,8}?)出发", message)
        if origin_only:
            patch["origin_city"] = origin_only.group(1)

    travelers: dict[str, int] = {}
    people_match = re.search(r"(?:我们|一共|同行)?\s*([一二两三四五六七八九十\d]{1,3})\s*(?:个)?人", message)
    if people_match:
        number = cn_number(people_match.group(1))
        if number and 0 < number <= 20:
            travelers["adults"] = number
    if "一家三口" in message:
        travelers["adults"] = 2
        travelers["children"] = 1
    if re.search(r"带孩子|带一个孩子|带小孩|亲子", message):
        travelers.setdefault("children", 1)
        if "adults" not in travelers and req.travelers.adults:
            travelers["adults"] = req.travelers.adults
    if travelers:
        patch["travelers"] = travelers

    budget_match = re.search(r"预算(?:改为|改成|调整为|控制在|是|为|约)?\s*[¥￥]?\s*(\d+(?:\.\d+)?)\s*(万)?\s*(?:元|块)?", message)
    if not budget_match:
        # 房费、门票等项目金额不能被误读成用户整趟预算。
        budget_match = re.search(r"(?:人均|控制在|不超过|上限|最多)\s*(\d+(?:\.\d+)?)\s*(万)?\s*(?:元|块)?", message)
    if not budget_match:
        budget_match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*(万)?\s*(?:元|块)(?:预算)?[。！]?\s*", message)
    if budget_match:
        amount = float(budget_match.group(1))
        if budget_match.group(2):
            amount *= 10000
        patch["budget"] = amount
        patch["budget_scope"] = "per_person" if "人均" in message else "total"
        patch["budget_mode"] = "known"
    elif re.search(r"(?:预算|费用)(?:还|暂时|暂|也|都)?(?:不清楚|不知道|没想好|没定|未定|不确定)|不知道.*(?:预算|多少钱|花多少)|(?:帮我|先|请).{0,5}(?:估算|算算|算一下).{0,5}(?:预算|费用|多少钱)?", message):
        patch["budget_mode"] = "estimate"
    if re.search(r"经济型|经济一些|省钱|穷游", message):
        patch["spending_style"] = "economy"
    elif re.search(r"舒适型|住舒服|住得舒服|舒适一些|酒店.*舒服", message):
        patch["spending_style"] = "comfort"
    elif re.search(r"适中消费|标准消费|普通标准", message):
        patch["spending_style"] = "standard"
    room_match = re.search(r"([一二三四五六七八九两\d]+)\s*间(?:房|客房|酒店)", message)
    if room_match:
        patch["accommodation_rooms"] = cn_number(room_match.group(1))

    hotel: dict[str, Any] = {}
    if re.search(r"酒店(?:已经|已)?订|已订.*酒店|住.*酒店|酒店.*已订", message):
        hotel["booked"] = True
    hotel_name = re.search(
        r"(?:订的是|订了|预订了|住的是|住在|入住|住)([^，。,；;\n]{2,40}?(?:酒店|宾馆|民宿))",
        message,
    )
    if hotel_name:
        hotel["booked"] = True
        hotel["name"] = hotel_name.group(1).strip()
    address = re.search(r"酒店(?:位置)?(?:在|位于)([^，。；;\n]{2,30})", message)
    if address:
        hotel["address"] = address.group(1).strip()
    if hotel:
        patch["hotel"] = hotel

    interests: list[str] = []
    interest_keywords = {
        "自然景观": ("自然", "山水", "风景"),
        "博物馆": ("博物馆", "展览"),
        "人文古迹": ("人文", "古迹", "历史"),
        "美食": ("美食", "小吃", "吃"),
        "摄影": ("拍照", "摄影", "出片"),
        "亲子": ("亲子", "孩子"),
        "购物": ("购物", "逛街"),
    }
    for value, keywords in interest_keywords.items():
        if any(keyword in message for keyword in keywords):
            interests.append(value)
    if "喜欢自然景观" in message and "自然景观" not in interests:
        interests.append("自然景观")
    if interests:
        patch["interests"] = interests

    if any(word in message for word in ("节奏轻松", "轻松", "慢一点", "慢慢", "不赶")):
        patch["pace"] = Pace.RELAXED.value
    elif any(word in message for word in ("紧凑", "多去几个", "排满")):
        patch["pace"] = Pace.INTENSIVE.value

    earliest = _parse_time_after(message, r"最早(?:可)?(?:出发|出门|走)?")
    latest = _parse_time_after(message, r"(?:最晚|必须|需要)[^0-9]{0,10}(?:到家|回家|返回|回来)?")
    start_date = patch.get("start_date") or req.start_date
    end_date = patch.get("end_date") or req.end_date
    if earliest and start_date:
        patch["earliest_departure"] = datetime.combine(start_date, earliest)
    if latest and end_date:
        patch["latest_return"] = datetime.combine(end_date, latest)
    # 单独时间表达：例如“最早6:30，最晚22:00”但补丁里还没有日期
    if earliest and not start_date:
        patch["_earliest_time"] = earliest.strftime("%H:%M")
    if latest and not end_date:
        patch["_latest_time"] = latest.strftime("%H:%M")
    context = extract_travel_context(message)
    if context:
        patch["travel_context"] = context
    return patch


def _clean_patch(patch: dict[str, Any]) -> dict[str, Any]:
    allowed = {
        "origin_city", "home_location", "destination_city", "destination_region", "destination_landmarks", "start_date", "end_date", "duration_days",
        "earliest_departure", "latest_return", "travelers", "budget", "budget_scope",
        "budget_mode", "spending_style", "accommodation_rooms",
        "interests", "pace", "hotel", "max_transfers", "allowed_modes", "hubs",
        "purchased", "notes", "additional_requirements", "local_transport_preference", "travel_context", "preference_overrides",
    }
    result: dict[str, Any] = {}
    for key, value in patch.items():
        if key in allowed and (value is not None or key=='max_transfers'):
            result[key] = value
    return result


def _apply_patch(req: TripRequirements, patch: dict[str, Any]) -> TripRequirements:
    cleaned = _clean_patch(patch)
    # 金额补丁意味着重新给定预算；显式模式优先，允许用户从估算切回有上限规划。
    if "budget" in cleaned and "budget_mode" not in cleaned:
        cleaned["budget_mode"] = "known"
    data = deep_merge(req.model_dump(mode="json"), cleaned)
    if 'max_transfers' in cleaned and cleaned['max_transfers'] is None:
        data['max_transfers']=None
    for field, date_field in (
        ("earliest_departure", "start_date"),
        ("latest_return", "end_date"),
    ):
        value = data.get(field)
        if isinstance(value, str) and re.fullmatch(r"\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?", value):
            if data.get(date_field):
                data[field] = f"{data[date_field]}T{value}"
            else:
                # 只有时间没有日期时无法构成 datetime，保留为空并让补问流程处理
                data.pop(field, None)
    # 纯时间补丁：在日期已知时挂到对应日期
    if "_earliest_time" in patch and data.get("start_date"):
        data["earliest_departure"] = f"{data['start_date']}T{patch['_earliest_time']}"
    if "_latest_time" in patch and data.get("end_date"):
        data["latest_return"] = f"{data['end_date']}T{patch['_latest_time']}"
    try:
        updated = TripRequirements.model_validate(data)
        updated._offline_demo = req._offline_demo
        # 先验证再生成覆盖项，非法兴趣/交通列表应返回需求格式错误，而非拼接异常。
        # 仅取补丁实际字段，req 的默认节奏不能成为覆盖依据。
        explicit = updated.model_dump(mode="json", include=set(cleaned))
        updated.preference_overrides = {**req.preference_overrides, **explicit_preferences(explicit)}
    except ValidationError as exc:
        raise ModelOutputError(f"需求补丁不合法：{exc}", code="requirements_patch_invalid") from exc
    return normalize_requirements(updated)


class CoordinatorAgent:
    def __init__(self, settings: Settings, llm: LLMClient) -> None:
        self.settings = settings
        self.llm = llm

    def decide(
        self,
        *,
        req: TripRequirements,
        message: str,
        stage: TripStage,
        accepted_summary: str,
        runtime: RunContext,
        memory_context: dict[str, Any] | None = None,
        collection_only: bool = False,
    ) -> CoordinatorDecision:
        if self.settings.offline_demo:
            return self._offline(req, message, stage, accepted_summary)
        if not self.llm.available:
            raise ConfigurationError(
                "未配置 LLM_API_KEY，无法调用协调 Agent；请填写 .env，或显式开启 TRAVEL_OFFLINE_DEMO=1。"
            )
        payload = {
            "today": date.today().isoformat(),
            "trip_stage": stage.value,
            "user_message": message,
            "requirements": req.model_dump(mode="json"),
            "missing_required": [m.model_dump() for m in req.required_missing()],
            "accepted_itinerary_summary": accepted_summary,
            "memory_context": memory_context or {},
            "collection_only": collection_only,
        }
        decision = self.llm.invoke_json(
            agent="coordinator",
            prompt_name="coordinator",
            payload=payload,
            schema=LLMDecision,
        )
        patch = decision.requirements_patch.to_patch()
        updated = _apply_patch(req, patch)
        revision = decision.revision
        if revision and revision.scope_day_indexes:
            total = updated.days or len(revision.scope_day_indexes)
            revision.scope_day_indexes = sorted({i for i in revision.scope_day_indexes if 0 <= i < max(1, total)})
        questions = list(dict.fromkeys(
            [m.question for m in updated.required_missing()] + list(decision.questions)
            + (list(revision.questions) if revision else [])
        ))
        intent = decision.intent
        from app.domain.destination import is_region
        if is_region(updated.destination_city or updated.destination_region) and not updated.destination_landmarks:
            questions.extend(decision.destination_suggestions)
            if decision.destination_suggestions:
                questions.append("更倾向哪条路线？也可以让我按你的偏好推荐一条，再给你确认。")
            intent="clarify"
        if intent not in {"plan", "revise", "clarify", "edit_requirements"}:
            intent = "plan"
        if stage in {TripStage.ACCEPTED, TripStage.AWAITING_PLAN} and revision and revision.scope_day_indexes:
            intent = "revise"
        return CoordinatorDecision(
            intent=intent,
            requirements=updated,
            revision=revision,
            questions=questions,
            memory_suggestion=decision.memory_suggestion,
            mode="llm",
            patch_fields=sorted(set(_clean_patch(patch)) | ({"budget_mode"} if "budget" in patch else set())),
        )

    def _offline(self, req: TripRequirements, message: str, stage: TripStage, accepted_summary: str) -> CoordinatorDecision:
        patch = _extract_patch(message, req)
        updated = _apply_patch(req, patch) if patch else req.model_copy(deep=True)
        total_days = updated.days or req.days
        is_revision = stage in {TripStage.ACCEPTED, TripStage.AWAITING_PLAN} and any(
            word in message for word in ("改", "换", "调整", "重排", "变成", "别动", "不动")
        )
        revision: RevisionIntent | None = None
        questions: list[str] = []
        if is_revision:
            scope = _extract_revision_scope(message, total_days)
            scope = [index for index in scope if 0 <= index < max(1, total_days)]
            revision = RevisionIntent(scope_day_indexes=scope, instruction=message)
            if not scope:
                questions.append(f"请说明要修改哪一天（这次旅行共 {total_days} 天，例如“只改第二天”）。")
        questions.extend(m.question for m in updated.required_missing())
        questions = list(dict.fromkeys(questions))
        memory = None
        # 离线规则只提取明显的长期偏好；“这次”场景留在本次需求中。
        if "记住" in message and not any(marker in message for marker in ("这次", "本次", "这趟", "不要记住")):
            party_condition = MemoryConditions(
                party="with_parents" if "带父母" in message else "with_children" if "带孩子" in message else None
            )
            if "轻松" in message or "慢" in message:
                memory = MemorySuggestion(key="pace", value="轻松节奏", conditions=party_condition)
            elif "自然" in message:
                memory = MemorySuggestion(key="interest", value="自然景观", conditions=party_condition)
        intent: Literal["plan", "revise", "clarify", "edit_requirements"]
        if is_revision:
            intent = "revise"
        elif updated.required_missing():
            intent = "clarify"
        else:
            intent = "plan"
        return CoordinatorDecision(
            intent=intent,
            requirements=updated,
            revision=revision,
            questions=questions,
            memory_suggestion=memory,
            mode="offline_rule",
            patch_fields=sorted(k for k in patch if not k.startswith("_")),
        )

def apply_requirements_patch(req: TripRequirements, patch: dict[str, Any]) -> TripRequirements:
    """供人工编辑/部分更新使用：合并后统一规范化日期。"""
    return _apply_patch(req, patch)
