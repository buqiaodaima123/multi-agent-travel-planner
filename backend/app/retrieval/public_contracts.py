"""D2 管理契约：来源规则、手工公开候选与绑定确定版本的人工审核。"""

from datetime import date, datetime, timezone, timedelta
import posixpath
from typing import Literal
from urllib.parse import urlsplit, urlunsplit, unquote

from pydantic import Field, field_validator, model_validator

from app.places.contracts import Contract

FactType = Literal["opening_hours", "ticket", "reservation", "notice"]


def canonical_url(value: str) -> str:
    """规范化公开 HTTPS 来源标识，不发起网络请求；拒绝容易产生前缀歧义的路径。

    查询串保留，片段移除。域名精确比较而非 endswith；URL 范围仅为存储/审核规则，
    不能代替未来网页读取工具对 DNS、内网地址及逐次重定向的检查。
    """
    if any(char.isspace() or ord(char) < 32 for char in value) or "\\" in value:
        raise ValueError("来源 URL 不能包含空白、控制符或反斜线")
    parsed = urlsplit(value)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("公开来源必须为不带用户信息的 HTTPS URL")
    try:
        if parsed.port not in (None, 443):
            raise ValueError("公开来源只支持 HTTPS 默认端口")
        host = parsed.hostname.encode("idna").decode("ascii").lower()
    except (UnicodeError, ValueError) as exc:
        raise ValueError("来源域名或端口无效") from exc
    if ":" in host or host.endswith("."):
        raise ValueError("来源需要明确的规范域名")
    path = parsed.path or "/"
    decoded = unquote(path)
    if decoded != path and any(token in decoded for token in ("/../", "/./", "\\")):
        raise ValueError("来源路径包含编码歧义")
    if any(code in path.lower() for code in ("%2f", "%5c", "%25")) or "//" in path:
        raise ValueError("来源路径不能包含编码分隔符或重复分隔符")
    if any(part in (".", "..") for part in decoded.split("/")):
        raise ValueError("来源路径不能包含相对路径段")
    normalized = posixpath.normpath(path)
    if path.endswith("/") and normalized != "/":
        normalized += "/"
    return urlunsplit(("https", host, normalized, parsed.query, ""))


class SourcePolicyInput(Contract):
    """规则限制机构、页面范围、景点与字段；允许正文不代表该来源可证明所有事实。"""

    institution: str = Field(min_length=1, max_length=200)
    url_prefix: str = Field(max_length=2000)
    place_ids: list[str] = Field(min_length=1, max_length=100)
    allowed_fact_types: list[FactType] = Field(default_factory=list, max_length=4)
    allow_body_storage: bool = Field(default=True, strict=True)
    check_interval_hours: int = Field(default=24, ge=1, le=8760, strict=True)
    enabled: bool = Field(default=True, strict=True)

    @field_validator("url_prefix")
    @classmethod
    def valid_prefix(cls, value):
        """规则按域名与路径段匹配，规则本身不接受查询串或片段。"""
        if urlsplit(value).query or urlsplit(value).fragment:
            raise ValueError("来源规则前缀不能带查询串或片段")
        return canonical_url(value)

    @field_validator("place_ids")
    @classmethod
    def valid_place_ids(cls, values):
        """绑定明确内部景点 ID，不接受名称或空值代替对象身份。"""
        if any(not item.strip() or len(item) > 100 for item in values) or len(set(values)) != len(values):
            raise ValueError("景点 ID 不可为空、超长或重复")
        return values

    @field_validator("allowed_fact_types")
    @classmethod
    def unique_types(cls, values):
        """不重复保存字段权限，空列表表示仅可发布参考正文。"""
        if len(set(values)) != len(values):
            raise ValueError("允许的事实类型不能重复")
        return values


class SourcePolicyUpdate(SourcePolicyInput):
    """完整替换来源规则；即使扩大范围，也要重新审核依赖旧版的资料。"""

    expected_version: int = Field(ge=1, strict=True)


class PublicDocumentInput(Contract):
    """手工导入公开原文，不接受私人文档 ID、聊天、用户身份或自动发布参数。"""

    policy_id: str = Field(min_length=1, max_length=100)
    place_id: str = Field(min_length=1, max_length=100)
    source_url: str = Field(max_length=2000)
    title: str = Field(min_length=1, max_length=200)
    content: str = Field(min_length=1, max_length=200_000)
    city: str | None = Field(default=None, min_length=1, max_length=100)
    published_at: date | None = None
    fetched_at: datetime

    @field_validator("source_url")
    @classmethod
    def valid_url(cls, value):
        """此入口只保存明确公开来源；网页采集和安全重定向在 E 阶段实现。"""
        return canonical_url(value)

    @field_validator("fetched_at")
    @classmethod
    def aware_fetch_time(cls, value):
        """抓取/人工读取时间必须带时区，不用当前时间伪造未知来源的检查时间。"""
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("获取时间必须带时区")
        value = value.astimezone(timezone.utc)
        if value > datetime.now(timezone.utc) + timedelta(minutes=5):
            raise ValueError("获取时间不能在未来")
        return value


class PublicDocumentUpdate(PublicDocumentInput):
    """预期版本指最新候选版本，当前发布指针在审核通过之前保持原值。"""

    expected_version: int = Field(ge=1, strict=True)


class ReviewInput(Contract):
    """仅管理员可提交人工结论；记录检查项目、理由和预期版本，模型无审核工具。"""

    expected_version: int = Field(ge=1, strict=True)
    expected_policy_version: int = Field(ge=1, strict=True)
    expected_place_version: int = Field(ge=1, strict=True)
    decision: Literal["approve", "reject"]
    checks: list[Literal["source_identity", "body_permission", "evidence_support", "conditions_dates"]] = Field(default_factory=list, max_length=4)
    rationale: str = Field(min_length=10, max_length=4000)

    @model_validator(mode="after")
    def unique_checks(self):
        """审核检查项需要明确给出，是否齐全由文档/事实对应服务分别检查。"""
        if len(set(self.checks)) != len(self.checks):
            raise ValueError("审核检查项不能重复")
        return self


class PublishInput(Contract):
    """发布消费一次审核快照；不允许只提交一个 approved=true 来绕过审核。"""

    review_id: str = Field(min_length=1, max_length=100)
    expected_version: int = Field(ge=1, strict=True)


class RetractInput(Contract):
    """撤回也校验版本并留存原因；不删除已审核正文、来源或历史记录。"""

    expected_version: int = Field(ge=1, strict=True)
    reason: str = Field(min_length=10, max_length=4000)
