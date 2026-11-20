"""攻略评审：区分“值得保留 / 可能问题 / 待核实 / 建议修改”，保留原文引用。

评审本身不修改用户攻略或正式行程。离线模式使用确定性时间窗、开放日与票价检查；
真实模式使用 LLM，但引用仍需落在文档片段或外部证据上。
"""

from __future__ import annotations

import re
from datetime import datetime, time, timedelta
from typing import Any

from pydantic import BaseModel, Field

from app.agents.base import LLMClient
from app.agents.research import ResearchAgent
from app.agents.transport import TransportAgent
from app.config import Settings
from app.domain.models import (
    DayPlan,
    Evidence,
    FactType,
    GuideReview,
    PoiInfo,
    ReviewItem,
    Severity,
    TripRequirements,
    TripStage,
    new_id,
)
from app.domain.rules import compute_playable_windows
from app.errors import ConflictError, NotFoundError
from app.retrieval.store import DocumentStore, SHORT_DOC_THRESHOLD
from app.storage.db import Repository
from app.tools.base import RunContext
from app.tools.adapters import create_knowledge_tools
from app.context.contracts import ContextError
from app.context.history import InteractionHistory, interaction_scope
from app.memory.context import build_query

CN_DIGITS = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
DAY_HEAD_RE = re.compile(r"(?:第([一二两三四五六七八九十\d]{1,3})天|Day\s*(\d+)|D(\d+))", re.IGNORECASE)
TIME_RE = re.compile(r"(\d{1,2})\s*[:：]\s*(\d{2})")


class ReviewItemOut(BaseModel):
    # 评审条目引用原文即可，不需要复述整段攻略；限长防止单份长文档把输出预留写满。
    text: str = Field(max_length=400)
    severity: str = Field(default="info", max_length=20)
    day_index: int | None = None
    evidence_ids: list[str] = Field(default_factory=list)
    citations: list[str] = Field(default_factory=list)
    confidence: str = Field(default="medium", max_length=20)


class GuideReviewOut(BaseModel):
    summary: str = Field(default="", max_length=400)
    keeps: list[ReviewItemOut] = Field(default_factory=list)
    problems: list[ReviewItemOut] = Field(default_factory=list)
    to_verify: list[ReviewItemOut] = Field(default_factory=list)
    suggestions: list[ReviewItemOut] = Field(default_factory=list)


def _cn_number(text: str) -> int | None:
    if text.isdigit():
        return int(text)
    if text in CN_DIGITS:
        return CN_DIGITS[text]
    if text.startswith("十") and len(text) == 1:
        return 10
    return None


class GuideReviewService:
    def __init__(self, settings: Settings, repo: Repository, store: DocumentStore, workflow: Any) -> None:
        self.settings = settings
        self.repo = repo
        self.store = store
        self.workflow = workflow

    def review(self, trip_id: str, document_id: str) -> GuideReview:
        """记录按需评审的操作与资料版本；评审不是接受行程，也不能授权修改资料。"""
        self.repo.require_trip(trip_id)
        doc = self.repo.get_document(document_id)
        if not doc or doc.trip_id not in {"", trip_id}:
            raise NotFoundError("资料不存在或不属于该旅行")
        history = InteractionHistory(self.repo)
        references = [{"kind": "document", "id": doc.id, "version": doc.version}]
        identity = history.append(trip_id, kind="user_review_request", role="user", status="submitted",
            content={"operation": "review_document"}, references=references)
        try:
            with interaction_scope(identity):
                review = self._review(trip_id, document_id, expected_version=doc.version)
        except Exception as exc:
            history.append(trip_id, parent_id=identity, kind="review_result", role="system", status="failed",
                content={"error_code": getattr(exc, "code", "review_failed")}, references=references)
            raise
        # 暂不缓存含原文引文的评审响应；只保留执行模式与数量，防止历史入口回显已撤回资料。
        history.append(trip_id, parent_id=identity, kind="review_result", role="assistant", status="completed",
            content={"mode": review.mode, "accepted_plan": False,
                     "counts": {key: len(getattr(review, key)) for key in ("keeps", "problems", "to_verify", "suggestions")}},
            references=references)
        return review

    def _review(self, trip_id: str, document_id: str, *, expected_version=None) -> GuideReview:
        """沿用现有评审、工具查询、预算及失败降级流程。"""
        trip = self.repo.get_trip(trip_id)
        if not trip:
            raise NotFoundError(f"旅行不存在：{trip_id}")
        doc = self.repo.get_document(document_id)
        if not doc or doc.trip_id not in {"", trip_id}:
            raise NotFoundError("资料不存在或不属于该旅行")
        if expected_version is not None and doc.version != expected_version:
            raise ConflictError("资料已更新，请基于当前版本重新评审")
        req = trip.requirements
        if not req.start_date or not req.days:
            raise ConflictError("请先补全旅行日期，才能按实际可游玩时段评审攻略")
        windows, evidence = self._context(trip, req)
        # 外部工具查询期间可能有人编辑或删除资料；不得继续拿最初缓存的正文评审。
        current_doc = self.repo.get_document(document_id)
        if current_doc is None:
            raise NotFoundError("资料已删除或不可访问")
        if current_doc.version != doc.version:
            raise ConflictError("资料已更新，请基于当前版本重新评审")
        # 评审资料读取也要受同一工具租约/预算控制；模型与规则评审复用这次运行。
        run_id = new_id("run")
        self.repo.create_run(run_id, trip_id, "offline_demo" if self.settings.offline_demo else "real",
                             self.settings.prompt_version)
        runtime = RunContext(self.repo, trip_id, run_id,
                             mode="offline" if self.settings.offline_demo else "real", settings=self.settings)
        query = " ".join([req.destination_city, *req.interests, "景点 交通 预约 开放 酒店"])
        retrieval_info = {"operation": "read_document"}
        def record_retrieval(found):
            """只把状态带入评审结果，正文继续使用有版本和位置的片段。"""
            retrieval_info.clear()
            retrieval_info.update(found.model_dump(mode="json", exclude={"items"}))
        # 对短攻略的评审是明确的全文阅读；搜索接口始终按问题判断相关性。
        tools = create_knowledge_tools(self.store, trip_id, document_id=doc.id, on_result=record_retrieval)
        selected = ("read_knowledge_document" if len(doc.content) <= SHORT_DOC_THRESHOLD else "search_knowledge")
        inputs = {} if selected == "read_knowledge_document" else {"query": query, "k": 6}
        call = runtime.invoke_tool("guide_review", tools[selected], inputs, fact_type=FactType.USER_DOCUMENT)
        if not call.ok:
            self.repo.finish_run(run_id, "failed", error=call.error_code)
            raise ContextError(call.error_message, code=call.error_code or "knowledge_read_failed")
        chunks = call.data["chunks"]
        if not chunks:
            call = runtime.invoke_tool("guide_review", tools["search_knowledge"],
                                       {"query": req.destination_city or doc.title, "k": 6},
                                       fact_type=FactType.USER_DOCUMENT)
            if not call.ok:
                self.repo.finish_run(run_id, "failed", error=call.error_code)
                raise ContextError(call.error_message, code=call.error_code or "knowledge_read_failed")
            chunks = call.data["chunks"]
        if not self.settings.offline_demo and self.settings.llm_configured:
            try:
                runtime.event("guide_review", "knowledge_retrieval", "已读取评审资料", payload=retrieval_info)
                review = self._llm_review(trip_id, doc, req, windows, evidence, chunks, runtime, retrieval_info)
                review.retrieval = retrieval_info
                self.repo.finish_run(run_id, "completed")
                runtime.event("guide_review", "review", "攻略评审完成", payload={"mode": "llm"})
                return review
            except ContextError:
                self.repo.finish_run(run_id, "failed", error="context_guard_rejected")
                raise
            except Exception as exc:
                self.repo.finish_run(run_id, "failed", error=str(exc)[:800])
                runtime.event(
                    "guide_review",
                    "review",
                    f"模型评审失败，改用确定性检查：{exc}",
                    status="warning",
                    payload={"error": str(exc)[:400]},
                )
                review = self._rule_review(trip_id, doc, req, windows, evidence, chunks)
                review.to_verify.append(
                    ReviewItem(
                        text=f"模型评审未能完成（{type(exc).__name__}），以下仅为确定性检查结果，语义部分未核验。",
                        severity=Severity.WARNING,
                        confidence="low",
                    )
                )
                review.mode = "offline_rule_fallback"
                review.retrieval = retrieval_info
                return review
        review = self._rule_review(trip_id, doc, req, windows, evidence, chunks)
        review.retrieval = retrieval_info
        self.repo.finish_run(run_id, "completed")
        return review

    # ---------- context ----------
    def _context(
        self, trip, req: TripRequirements
    ) -> tuple[dict[int, tuple[datetime, datetime]], list[Evidence]]:
        state = self.workflow.get_state(trip.id)
        windows: dict[int, tuple[datetime, datetime]] = {}
        for index, value in (state.get("windows") or {}).items():
            windows[int(index)] = (datetime.fromisoformat(value[0]), datetime.fromisoformat(value[1]))
        accepted = self.repo.get_accepted_version(trip.id)
        if not windows and accepted:
            windows = {day.day_index: (day.window_start, day.window_end) for day in accepted.days}
        evidence = self.repo.list_evidence(trip.id)
        if not windows:
            run_id = new_id("run")
            self.repo.create_run(
                run_id, trip.id, "offline_demo" if self.settings.offline_demo else "real", self.settings.prompt_version
            )
            runtime = RunContext(self.repo, trip.id, run_id, mode="offline" if self.settings.offline_demo else "real", settings=self.settings)
            bundle = TransportAgent(self.settings, runtime, self._amap()).plan(req)
            for ev in bundle.evidence:
                ev.trip_id = trip.id
            self.repo.save_evidence(bundle.evidence)
            if bundle.outbound is None or bundle.inbound is None:
                self.repo.finish_run(run_id, "failed", error="no transport for guide review")
                raise ConflictError("尚无可用的交通/时间窗，请先完成交通查询或行程规划后再评审攻略")
            windows = bundle.windows
            self.repo.finish_run(run_id, "completed")
        if not windows:
            raise ConflictError("尚无可游玩时间窗，无法评审攻略")
        poi_evidence = [ev for ev in evidence if ev.kind == "poi" and ev.status.value == "ok"]
        if not poi_evidence:
            run_id = new_id("run")
            self.repo.create_run(
                run_id, trip.id, "offline_demo" if self.settings.offline_demo else "real", self.settings.prompt_version
            )
            runtime = RunContext(self.repo, trip.id, run_id, mode="offline" if self.settings.offline_demo else "real", settings=self.settings)
            research = ResearchAgent(self.settings, self.store, self._amap()).run(req, runtime)
            for ev in research.evidence:
                ev.trip_id = trip.id
            self.repo.save_evidence(research.evidence)
            self.repo.finish_run(run_id, "completed")
            evidence = self.repo.list_evidence(trip.id)
        return windows, evidence

    def _amap(self):
        if self.settings.offline_demo or not self.settings.amap_configured:
            return None
        from app.tools.amap import AmapClient

        return AmapClient(self.settings.amap_api_key, timeout=self.settings.tool_timeout_seconds)

    # ---------- deterministic ----------
    def _rule_review(
        self,
        trip_id: str,
        doc,
        req: TripRequirements,
        windows: dict[int, tuple[datetime, datetime]],
        evidence: list[Evidence],
        chunks: list[Any],
    ) -> GuideReview:
        review = GuideReview(
            document_id=doc.id,
            trip_id=trip_id,
            mode="offline_rule",
            summary="",
        )
        stale = self.store.is_stale(doc)
        if stale:
            review.stale_warning = (
                f"攻略发布日期为 {doc.published_at.isoformat() if doc.published_at else '未知'}，"
                f"超过 {self.settings.guide_stale_days} 天时效阈值或缺少日期，时效可信度降低"
            )
        poi_map = {ev.title: ev for ev in evidence if ev.kind == "poi" and ev.status.value == "ok"}
        blocks = self._split_days(doc.content)
        if not blocks:
            review.to_verify.append(
                ReviewItem(
                    text="无法从攻略中解析出按天安排，未做逐日时间窗检查；请人工核对。",
                    severity=Severity.WARNING,
                    confidence="low",
                )
            )
        for day_index, block in blocks:
            citation = self._citation_for(block, chunks)
            if day_index >= req.days:
                review.problems.append(
                    ReviewItem(
                        text=f"攻略包含第 {day_index + 1} 天安排，但本次旅行只有 {req.days} 天（含往返交通），该日不存在。",
                        severity=Severity.ERROR,
                        day_index=day_index,
                        citations=[citation] if citation else [],
                        confidence="high",
                    )
                )
                continue
            window = windows.get(day_index)
            times = self._times(block)
            if window and times:
                window_start, window_end = window
                first, last = min(times), max(times)
                if first < window_start.time():
                    review.problems.append(
                        ReviewItem(
                            text=f"第 {day_index + 1} 天攻略从 {first.strftime('%H:%M')} 开始，但当天实际可游玩时间从 {window_start.strftime('%H:%M')} 才开始，早到时段无法完成。",
                            severity=Severity.ERROR,
                            day_index=day_index,
                            citations=[citation] if citation else [],
                            confidence="high",
                        )
                    )
                if last > window_end.time():
                    review.problems.append(
                        ReviewItem(
                            text=f"第 {day_index + 1} 天攻略安排到 {last.strftime('%H:%M')}，但 {window_end.strftime('%H:%M')} 前必须离开/到达酒店，后续安排不可行。",
                            severity=Severity.ERROR,
                            day_index=day_index,
                            citations=[citation] if citation else [],
                            confidence="high",
                        )
                    )
            date_value = req.start_date + timedelta(days=day_index)
            for name, poi_ev in poi_map.items():
                if not self._mentioned(name, block):
                    continue
                payload = poi_ev.payload
                if date_value.weekday() in (payload.get("closed_weekdays") or []):
                    review.problems.append(
                        ReviewItem(
                            text=f"攻略把「{name}」安排在 {date_value.isoformat()}，但资料显示该日闭馆。",
                            severity=Severity.ERROR,
                            day_index=day_index,
                            evidence_ids=[poi_ev.id],
                            citations=[citation] if citation else [],
                            confidence="high",
                        )
                    )
                else:
                    review.keeps.append(
                        ReviewItem(
                            text=f"「{name}」出现在第 {day_index + 1} 天，开放日与时间窗内可保留（仍需预约前核对）。",
                            severity=Severity.INFO,
                            day_index=day_index,
                            evidence_ids=[poi_ev.id],
                            citations=[citation] if citation else [],
                            confidence="medium",
                        )
                    )
                self._check_ticket_claim(review, block, name, poi_ev, day_index, citation)
            if "不用预约" in block or "无需预约" in block or "现场买票" in block:
                required = [
                    name for name, ev in poi_map.items()
                    if self._mentioned(name, block) and ev.payload.get("reservation") in {"required", "unknown"}
                ]
                if required:
                    review.problems.append(
                        ReviewItem(
                            text="攻略称无需预约，但以下景点需要预约或预约规则未核验："
                            + "、".join(required)
                            + "。",
                            severity=Severity.WARNING,
                            day_index=day_index,
                            evidence_ids=[poi_map[name].id for name in required],
                            citations=[citation] if citation else [],
                            confidence="medium",
                        )
                    )
            if "周一" in block and "开放" in block:
                monday_closed = [
                    name for name, ev in poi_map.items()
                    if self._mentioned(name, block) and 0 in (ev.payload.get("closed_weekdays") or [])
                ]
                if monday_closed:
                    review.problems.append(
                        ReviewItem(
                            text="攻略称周一开放，但资料显示这些点位周一闭馆：" + "、".join(monday_closed) + "。",
                            severity=Severity.ERROR,
                            day_index=day_index,
                            evidence_ids=[poi_map[name].id for name in monday_closed],
                            citations=[citation] if citation else [],
                            confidence="high",
                        )
                    )
        for ev in evidence:
            if ev.status.value == "failed":
                review.to_verify.append(
                    ReviewItem(
                        text=f"{ev.title}查询失败：{ev.failure_message or ev.summary}；该部分无法用实时资料核验。",
                        severity=Severity.WARNING,
                        evidence_ids=[ev.id],
                        confidence="low",
                    )
                )
        unknown_reservation = [
            ev for ev in poi_map.values() if ev.payload.get("reservation") == "unknown"
        ]
        if unknown_reservation:
            review.to_verify.append(
                ReviewItem(
                    text="以下景点的预约/开放规则未核实，出发前需查询发布方：" + "、".join(ev.title for ev in unknown_reservation[:5]),
                    severity=Severity.WARNING,
                    evidence_ids=[ev.id for ev in unknown_reservation[:5]],
                    confidence="low",
                )
            )
        if not review.problems:
            review.problems.append(
                ReviewItem(
                    text="未发现与本次时间窗、闭馆日或票价的硬冲突；这不等于所有主张都已核验。",
                    severity=Severity.INFO,
                    confidence="medium",
                )
            )
        review.suggestions.append(
            ReviewItem(
                text="建议不要直接把攻略当作已确认行程；先按实际到达/离开时间删减，再生成修改提案预览差异。",
                severity=Severity.INFO,
                confidence="high",
            )
        )
        review.citations = [chunk.citation for chunk in chunks]
        review.summary = (
            f"确定性检查：发现 {sum(1 for i in review.problems if i.severity == Severity.ERROR)} 个硬冲突、"
            f"{len(review.to_verify)} 项待核实；评审不会自动修改攻略或行程。"
        )
        if stale and review.stale_warning:
            review.summary += review.stale_warning + "。"
        return review

    def _split_days(self, content: str) -> list[tuple[int, str]]:
        matches = list(DAY_HEAD_RE.finditer(content))
        if not matches:
            return []
        blocks: list[tuple[int, str]] = []
        for index, match in enumerate(matches):
            number_text = match.group(1) or match.group(2) or match.group(3) or ""
            number = _cn_number(number_text)
            if not number:
                continue
            end = matches[index + 1].start() if index + 1 < len(matches) else len(content)
            blocks.append((number - 1, content[match.start():end]))
        return blocks

    def _times(self, block: str) -> list[time]:
        result: list[time] = []
        for match in TIME_RE.finditer(block):
            hour, minute = int(match.group(1)), int(match.group(2))
            if 0 <= hour <= 23 and 0 <= minute <= 59:
                result.append(time(hour, minute))
        return result

    def _mentioned(self, name: str, block: str) -> bool:
        if name in block:
            return True
        aliases = {
            re.sub(r"[（(].*?[）)]", "", name),
            name.split("·")[0],
        }
        for suffix in ("国家湿地公园", "国家森林公园", "风景区", "博物馆", "故居", "公园"):
            if name.endswith(suffix):
                aliases.add(name[: -len(suffix)])
        aliases.add(re.sub(r"^中国", "", re.sub(r"[（(].*?[）)]", "", name)))
        return any(alias and len(alias) >= 2 and alias in block for alias in aliases)

    def _check_ticket_claim(
        self,
        review: GuideReview,
        block: str,
        name: str,
        ev: Evidence,
        day_index: int,
        citation: str | None,
    ) -> None:
        ticket = ev.payload.get("ticket_price")
        if ticket is None:
            return
        if "免费" in block and float(ticket) > 0:
            review.problems.append(
                ReviewItem(
                    text=f"攻略称「{name}」免费，但资料显示门票约 ¥{float(ticket):.0f}。",
                    severity=Severity.ERROR,
                    day_index=day_index,
                    evidence_ids=[ev.id],
                    citations=[citation] if citation else [],
                    confidence="high",
                )
            )
            return
        alias = re.sub(r"[（(].*?[）)]", "", name)
        match = re.search(re.escape(alias) + r"[^。\n]{0,30}?(\d+)\s*元", block)
        if match and abs(float(ticket) - float(match.group(1))) > 1:
            review.problems.append(
                ReviewItem(
                    text=f"攻略写「{name}」约 ¥{match.group(1)}，资料显示 ¥{float(ticket):.0f}，票价以发布方为准。",
                    severity=Severity.WARNING,
                    day_index=day_index,
                    evidence_ids=[ev.id],
                    citations=[citation] if citation else [],
                    confidence="medium",
                )
            )

    def _citation_for(self, block: str, chunks: list[Any]) -> str | None:
        for chunk in chunks:
            if block.strip()[:40] in chunk.text or chunk.text[:40] in block:
                return chunk.citation
        return chunks[0].citation if chunks else None

    # ---------- LLM ----------
    def _llm_review(
        self,
        trip_id: str,
        doc,
        req: TripRequirements,
        windows: dict[int, tuple[datetime, datetime]],
        evidence: list[Evidence],
        chunks: list[Any],
        runtime: RunContext,
        retrieval_info: dict[str, Any] | None = None,
    ) -> GuideReview:
        llm = LLMClient(self.settings, runtime)
        payload = {
            "current_request": "按本次旅行的真实条件评审指定资料，明确引用及评审覆盖范围",
            "memory_context": self.workflow.memory.search(build_query(req, trip_id=trip_id, task="guide_review")).model_dump(mode="json"),
            "retrieval": retrieval_info or {},
            "requirements": req.model_dump(mode="json"),
            "windows": [
                {"day_index": index, "start": start.isoformat(), "end": end.isoformat()}
                for index, (start, end) in sorted(windows.items())
            ],
            "document": {
                "id": doc.id,
                "version": doc.version,
                "visibility": doc.visibility,
                "source_url": doc.source_url,
                "title": doc.title,
                "published_at": doc.published_at.isoformat() if doc.published_at else None,
                "stale": self.store.is_stale(doc),
            },
            "chunks": [
                {"document_id": chunk.document_id, "document_version": chunk.document_version,
                 "char_start": chunk.char_start, "char_end": chunk.char_end, "chunk_id": chunk.chunk_id,
                 "citation": chunk.citation, "text": chunk.text, "stale": chunk.stale}
                for chunk in chunks
            ],
            "external_evidence": [
                {
                    "id": ev.id,
                    "kind": ev.kind,
                    "title": ev.title,
                    "summary": ev.summary,
                    "status": ev.status.value,
                    "fact_type": ev.fact_type.value,
                    "citation": ev.citation,
                }
                for ev in evidence
                if ev.kind in {"poi", "weather", "transport", "route"}
            ],
        }
        output = llm.invoke_json(
            agent="guide_review",
            prompt_name="guide_review",
            payload=payload,
            schema=GuideReviewOut,
        )
        review = GuideReview(
            document_id=doc.id,
            trip_id=trip_id,
            summary=output.summary,
            mode="llm",
        )
        known_citations = {chunk.citation for chunk in chunks}
        for field_name in ("keeps", "problems", "to_verify", "suggestions"):
            target = getattr(review, field_name)
            for item in getattr(output, field_name):
                try:
                    severity = Severity(item.severity)
                except ValueError:
                    severity = Severity.WARNING
                citations = [c for c in item.citations if c in known_citations]
                if item.citations and not citations:
                    review.to_verify.append(
                        ReviewItem(
                            text="模型引用了无法定位的攻略片段，该条结论不可追溯。",
                            severity=Severity.WARNING,
                            confidence="low",
                        )
                    )
                    continue
                target.append(
                    ReviewItem(
                        text=item.text,
                        severity=severity,
                        day_index=item.day_index,
                        evidence_ids=item.evidence_ids,
                        citations=citations,
                        confidence=item.confidence if item.confidence in {"high", "medium", "low"} else "low",  # type: ignore[arg-type]
                    )
                )
        if self.store.is_stale(doc):
            review.stale_warning = "攻略发布日期缺失或较旧，时效可信度降低"
        review.citations = [chunk.citation for chunk in chunks]
        return review
