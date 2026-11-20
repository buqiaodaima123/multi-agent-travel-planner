"""阶段 3.1-3.5：适用性过滤、混合召回、显式排序与可解释诊断。

一次检索固定走五步，顺序不能随意调整，因为每一步都在收紧或解释"什么算适用"：

1. **数据库预过滤**（`Repository.list_memories_for_retrieval`）：按 owner / status /
   subject / 范围先在 SQL 里缩小集合，避免把整个记忆表拉进内存。范围条件对"未知上下文"
   做了保留（见该方法的注释），避免把"可能适用、需要澄清"的记录误删。
2. **适用性判定**：主体、范围、条件、有效期。**未知条件不算满足**，只进 `needs_context`
   并生成澄清问题；已知不匹配直接排除。
3. **三路召回**：任务属性（`TASK_KEYS`）、BM25（含同义词扩展）、可配置的语义/离线哈希向量。
4. **双通道分流**：`constraints` 不参与相关性排名与字符预算（安全约束不能被 top-k 挤掉），
   必须完整进入冲突检查；`preferences` 才受 top_k 与字符预算约束。
5. **诊断与确定性排序**：记录"看了多少、按原因排除了多少、各通道命中多少"，
   并对所有输出列表做稳定排序，保证同一查询两次结果完全一致。

单值偏好先按适用范围选择；剩余普通偏好再按三路加权分和范围排序。
硬限制完整返回，不参与偏好排名及预算。
"""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import asdict

from app.domain.models import (
    MemoryScope,
    MemoryStatus,
    MemoryStrength,
    PreferenceMemory,
    now_local,
)
from app.memory.aliases import LABELS, alias_tokens, canonical_value, query_expansion
from app.memory.contracts import (
    MemoryConflict,
    MemoryContext,
    MemoryDiagnostics,
    MemoryExclusion,
    MemoryHit,
    MemoryQuery,
    MemoryResult,
    MemorySource,
)
from app.memory.ranking import DEFAULT_RANKER, Ranker
from app.memory.text import tokens
from app.memory.vector import VectorCache, cosine
from app.retrieval.embeddings import EmbeddingContractError, EmbeddingUnavailableError, validate_vector

__all__ = ["LABELS", "TASK_KEYS", "applicability", "retrieve"]

# 每个角色本次真正关心的属性；其他属性即使命中也只是噪声。
TASK_KEYS: dict[str, tuple[str, ...]] = {
    "coordinator": ("pace", "interest", "hotel_area", "transport", "diet", "mobility", "accessibility"),
    "planner": ("pace", "interest", "hotel_area", "transport", "diet", "mobility", "accessibility"),
    "research": ("interest", "pace", "mobility", "accessibility"),
    "transport": ("transport", "mobility", "accessibility"),
    "validator": ("pace", "interest", "hotel_area", "transport", "diet", "mobility", "accessibility"),
    "guide_review": ("pace", "interest", "diet", "mobility", "accessibility"),
    "lookup": (),
}

# 固定顺序：诊断字典的键顺序稳定，便于比较两次结果是否一致。
EXCLUSION_REASONS: tuple[str, ...] = (
    "status", "expired", "subject", "scope", "conditions", "irrelevant", "constraint_cap",
)
_SAMPLE_LIMIT = 5
# 向量只是"模糊召回"，相似度太低时不应把记录变成候选，否则会把无关内容硬塞进上下文。
_VECTOR_FLOOR = 0.15


def _doc_text(record: PreferenceMemory) -> str:
    """参与召回与向量化的文本：属性名 + 中文标签 + 正文 + 全部同义词。

    同义词进文档而不是进查询，是为了让"记录写 relaxed、用户说轻松"也能词面命中；
    记录正文本身不变，展示与引用仍用用户原文。
    """
    synonyms = " ".join(alias_tokens(record.key, record.value))
    return f"{record.key} {LABELS.get(record.key, '')} {record.value} {synonyms}"


def _query_terms(text: str) -> list[str]:
    """查询词项 = 原文分词 + 同义扩展分词；排序去重保证浮点求和顺序稳定。"""
    terms = tokens(text)
    for extra in query_expansion(text):
        terms.extend(tokens(extra))
    return sorted(set(terms))


def applicability(
    record: PreferenceMemory, context: MemoryContext
) -> tuple[list[str], list[str], str | None]:
    """判定一条记忆对本次查询是否适用。

    返回 `(命中理由, 缺失条件, 排除原因)`：排除原因为 None 表示"可进入排序"，
    缺失条件非空表示"可能适用但条件未知"，由调用方放进 needs_context。
    """
    if record.subject not in context.subjects:
        return [], [], "subject"
    reasons, missing = ["主体匹配"], []
    target = context.trip_id if record.scope == MemoryScope.TRIP else context.destination_city
    if record.scope != MemoryScope.GLOBAL:
        if not target:
            missing.append("旅行" if record.scope == MemoryScope.TRIP else "目的地")
        elif record.scope_value != target:
            return [], [], "scope"
    reasons.append(f"适用范围：{record.scope.value}")
    for field, label in (("party", "同行场景"), ("purpose", "旅行目的")):
        expected, actual = getattr(record.conditions, field), getattr(context.conditions, field)
        if expected is not None:
            if actual is None:
                missing.append(label)
            elif expected != actual:
                return [], [], "conditions"
            else:
                reasons.append(f"{label}匹配：{expected}")
    return reasons, missing, None


def _hit(record: PreferenceMemory, reasons: list[str], score: float = 0.0) -> MemoryHit:
    """从数据库快照构造引用与版本，不由 LLM 编造命中依据。"""
    return MemoryHit(
        memory_id=record.id, version=record.version, key=record.key, value=record.value,
        strength=record.strength, subject=record.subject, scope=record.scope,
        scope_value=record.scope_value, conditions=record.conditions, expires_at=record.expires_at,
        source=MemorySource(
            kind=record.source_kind, text=record.source_text,
            trip_id=record.trip_id, run_id=record.source_run_id,
        ),
        reasons=reasons, score=round(score, 4),
    )


def _keyword_scores(records: list[PreferenceMemory], query: str) -> dict[str, float]:
    """在候选集上计算 BM25；idf 按"包含该词的文档数"统计，不是出现次数。"""
    terms = _query_terms(query)
    if not records or not terms:
        return {}
    documents = [Counter(tokens(_doc_text(record))) for record in records]
    lengths = [sum(document.values()) for document in documents]
    average = sum(lengths) / len(lengths) or 1
    doc_count = len(documents)
    k1, b = 1.5, 0.75
    scores: dict[str, float] = {}
    for record, document, length in zip(records, documents, lengths):
        score = 0.0
        for term in terms:  # terms 已排序 -> 累加顺序稳定
            frequency = document.get(term, 0)
            if not frequency:
                continue
            df = sum(1 for other in documents if term in other)
            inverse = math.log(1 + (doc_count - df + 0.5) / (df + 0.5))
            score += inverse * (frequency * (k1 + 1)) / (
                frequency + k1 * (1 - b + b * length / average)
            )
        if score > 0:
            scores[record.id] = round(score, 6)
    return scores


def _vector_scores(
    records: list[PreferenceMemory], query: str, vectors: VectorCache | None
) -> tuple[dict[str, float], str, str | None]:
    """向量通道；返回 `(分数, 状态, 错误码)`，失败时丢弃本轮所有向量得分。"""
    if vectors is None:
        return {}, "disabled", None
    text = (query or "").strip()
    if not text or not records:
        return {}, "disabled", None
    try:
        # 本轮空间必须一致。即使提供方绕过缓存校验，也在召回边界再次验证输出。
        spec = vectors.spec
        query_vector = validate_vector(vectors.embed(text), spec.dimension)
        scores: dict[str, float] = {}
        encoded = vectors.get_many([(record.id, record.version, _doc_text(record)) for record in records])
        for record, vector in zip(records, encoded):
            if vector is None:
                return {}, "unavailable", "embedding_unavailable"
            similarity = cosine(query_vector, validate_vector(vector, spec.dimension))
            if similarity > 0:
                scores[record.id] = round(similarity, 6)
        if vectors.spec != spec:
            raise EmbeddingContractError("检索期间 Embedding 空间发生变化")
        return scores, "ok", None
    except EmbeddingContractError:
        # 不接受半轮向量结果；完整回落到属性/BM25，避免失败记录位置影响排序。
        return {}, "invalid", "embedding_contract_invalid"
    except EmbeddingUnavailableError as exc:
        return {}, "unavailable", exc.code
    except Exception:  # 外部嵌入实现可能失败：降级为仅 BM25，不中断检索
        return {}, "unavailable", "embedding_unavailable"


def _specificity(hit: MemoryHit) -> int:
    """同一单值偏好优先本次旅行、指定目的地，再比较已满足的限定条件数量。"""
    return {MemoryScope.GLOBAL: 0, MemoryScope.DESTINATION: 10, MemoryScope.TRIP: 20}[hit.scope] + len(
        hit.conditions.model_dump(exclude_none=True)
    )


def retrieve(
    records: list[PreferenceMemory],
    query: MemoryQuery,
    *,
    ranker: Ranker = DEFAULT_RANKER,
    vectors: VectorCache | None = None,
) -> MemoryResult:
    """只组装本次输入，不更改长期记录，也不把命中宣称为已执行约束。"""
    result = MemoryResult(task=query.task)
    keys = tuple(query.keys) or TASK_KEYS[query.task]
    diagnostics = MemoryDiagnostics(
        task_keys=list(keys),
        weights=ranker.weights.as_dict(),
        excluded={reason: 0 for reason in EXCLUSION_REASONS},
    )
    now = now_local()
    eligible: list[tuple[PreferenceMemory, list[str], list[str]]] = []
    samples: list[MemoryExclusion] = []

    def exclude(record: PreferenceMemory, reason: str) -> None:
        """计数 + 保留少量样本；样本用于回答“这条为什么没被召回”。"""
        diagnostics.excluded[reason] = diagnostics.excluded.get(reason, 0) + 1
        if len(samples) < _SAMPLE_LIMIT:
            samples.append(MemoryExclusion(memory_id=record.id, key=record.key, reason=reason))  # type: ignore[arg-type]

    for record in records:
        if record.status != MemoryStatus.CONFIRMED:
            exclude(record, "status")
            continue
        if record.expires_at and record.expires_at <= now:
            exclude(record, "expired")
            continue
        reasons, missing, rejection = applicability(record, query.context)
        if rejection is not None:
            exclude(record, rejection)
            continue
        eligible.append((record, reasons, missing))
    diagnostics.considered = len(records)

    candidates = [record for record, _, _ in eligible]
    lexical = _keyword_scores(candidates, query.text)
    similarity, vector_status, vector_error = (
        _vector_scores(candidates, query.text, vectors) if ranker.vector_enabled else ({}, "disabled", None)
    )
    diagnostics.vector_status = vector_status  # type: ignore[assignment]
    diagnostics.vector_error = vector_error
    if vectors is not None and ranker.vector_enabled:
        try:
            diagnostics.vector_space = asdict(vectors.spec)
        except Exception:
            # 缺配置/无效空间已经由 vector_status 与 vector_error 表达，不虚构空间信息。
            pass
    diagnostics.keyword_hits = len(lexical)
    # 只统计超过召回阈值的记录一次，避免后面的命中分支重复计数。
    diagnostics.vector_hits = 0

    hits: list[MemoryHit] = []
    for record, reasons, missing in eligible:
        structured = any(record.key == key or record.key.startswith(key + "_") for key in keys)
        keyword = lexical.get(record.id, 0.0)
        vector = similarity.get(record.id, 0.0)
        vector_relevant = vector >= _VECTOR_FLOOR
        mandatory = record.strength == MemoryStrength.CONSTRAINT and (
            query.task in {"coordinator", "planner", "validator"}
            or structured
            or keyword > 0
            or vector_relevant
        )
        if not (structured or keyword > 0 or vector_relevant or mandatory):
            exclude(record, "irrelevant")
            continue
        if structured:
            diagnostics.structured_hits += 1
            reasons.append("任务属性匹配")
        if keyword > 0:
            reasons.append("查询词项匹配（BM25）")
        if vector_relevant:
            diagnostics.vector_hits += 1
            reasons.append("向量相似召回")
        hit = _hit(record, reasons, ranker.score(structured=structured, keyword=keyword, vector=vector))
        if missing:
            hit.reasons.append("条件未知：" + "、".join(missing))
            result.needs_context.append(hit)
            if mandatory:
                result.questions.append(f"请补充{'、'.join(missing)}，以判断已保存的限制“{record.value}”是否适用。")
            continue
        hits.append(hit)

    diagnostics.excluded_samples = samples

    # 所有适用硬限制都参与后续冲突检查与执行。检索预算只能裁剪软偏好；
    # 不能为了缩短模型输入丢掉限制。旧 max_constraints 参数仅兼容读取，不再生效。
    constraints = sorted(
        [hit for hit in hits if hit.strength == MemoryStrength.CONSTRAINT],
        key=lambda item: (-_specificity(item), item.key, item.value, item.memory_id),
    )

    # 本次明确要求与已保存限制不一致：必须问用户，不能静默按其中一方执行。
    for hit in constraints:
        explicit = query.context.overrides.get(hit.key)
        if explicit is not None and canonical_value(hit.key, explicit) != canonical_value(hit.key, hit.value):
            result.conflicts.append(
                MemoryConflict(
                    memory_ids=[hit.memory_id],
                    key=hit.key,
                    current_value=explicit,
                    question=(
                        f"本次{LABELS.get(hit.key, hit.key)}要求“{explicit}”与已保存限制“{hit.value}”不同，"
                        "请调整本次要求或在记忆管理中修改限制。"
                    ),
                )
            )

    for index, left in enumerate(constraints):
        for right in constraints[index + 1:]:
            if left.key == right.key and canonical_value(left.key, left.value) != canonical_value(
                right.key, right.value
            ):
                result.conflicts.append(
                    MemoryConflict(
                        memory_ids=[left.memory_id, right.memory_id],
                        key=left.key,
                        question=f"同时适用的限制“{left.value}”与“{right.value}”需要核对，请在记忆管理中合并或修改。",
                    )
                )

    candidates_out: list[MemoryHit] = []
    overridden: list[MemoryHit] = []
    constrained_keys = {hit.key for hit in constraints}
    for hit in hits:
        if hit.strength == MemoryStrength.CONSTRAINT:
            hit.reasons.append("明确限制单独返回，不参与偏好数量裁剪")
            continue
        explicit = query.context.overrides.get(hit.key)
        if explicit is not None and canonical_value(hit.key, explicit) != canonical_value(hit.key, hit.value):
            hit.reasons.append("本次明确要求优先，长期偏好保持不变")
            overridden.append(hit)
        else:
            if explicit is not None:
                # 本次选择与长期偏好一致：它不是"被覆盖"，而是"被确认"，仍应作为输入。
                hit.reasons.append("本次明确要求与长期偏好一致")
            candidates_out.append(hit)

    # 先处理单值节奏的范围覆盖，再按相关性截取；多值兴趣不互相覆盖。
    # 同分时的次序键刻意不用 memory_id 作第一判据：id 是随机生成的，
    # 用它排序会让"同一组记忆、不同插入顺序"得到不同结果。属性名与正文更稳定。
    ordered = sorted(
        candidates_out, key=lambda item: (-_specificity(item), -item.score, item.key, item.value, item.memory_id)
    )
    pace = [hit for hit in ordered if hit.key == "pace" and hit.key not in constrained_keys]
    ambiguous = bool(pace) and len(
        {canonical_value("pace", hit.value) for hit in pace if _specificity(hit) == _specificity(pace[0])}
    ) > 1
    if ambiguous:
        result.conflicts.append(
            MemoryConflict(
                memory_ids=[hit.memory_id for hit in pace],
                key="pace",
                question="同时适用的节奏偏好不同，请明确本次希望采用的节奏。",
            )
        )
    selected: list[MemoryHit] = []
    for hit in ordered:
        if hit.key in constrained_keys:
            hit.reasons.append("同属性已有明确限制，普通偏好不覆盖限制")
            overridden.append(hit)
        elif hit.key == "pace" and (ambiguous or hit is not pace[0]):
            hit.reasons.append("单值偏好被更具体范围覆盖，或仍需澄清")
            overridden.append(hit)
        else:
            selected.append(hit)

    for hit in sorted(
        selected, key=lambda item: (-item.score, -_specificity(item), item.key, item.value, item.memory_id)
    ):
        # 预算按"整条命中"的序列化长度计：注入给模型的是完整对象（id/version/source/reasons），
        # 只按正文长度估算会系统性地低估实际传输量。
        cost = len(hit.model_dump_json())
        if len(result.preferences) >= query.top_k or result.preference_char_count + cost > query.preference_char_budget:
            result.omitted_preferences += 1
            continue
        result.preferences.append(hit)
        result.preference_char_count += cost

    # 完整限制集合与稳定排序的偏好结果分别返回；冲突与问题也保留供前端解释。
    result.constraints = constraints
    result.overridden = sorted(overridden, key=lambda item: (-_specificity(item), item.key, item.value, item.memory_id))
    result.needs_context = sorted(
        result.needs_context, key=lambda item: (-_specificity(item), item.key, item.value, item.memory_id)
    )
    result.questions = list(dict.fromkeys(result.questions + [conflict.question for conflict in result.conflicts]))
    result.diagnostics = diagnostics
    return result
