"""D3 只读服务：在一个 SQLite 快照内核对发布链，输出日期和条件适用的事实。

候选、撤回或过期值不会作为备用事实回填；未通过检查的发布只给出原因与对象 ID。
每次调用重新校验当前指针、规则、身份、审核及原文，保证暂停后不复用旧的积极结论。
"""

from datetime import datetime, timezone, time
from hashlib import sha256
import json
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from app.errors import AppError, InputError
from app.places.contracts import FactInput, Notice, OpeningHours, Ticket, Reservation
from app.places.query_contracts import (
    PlaceInfoQuery, PlaceInfoResult, FactReference, FactExclusion, NoticeResult, OpeningResult,
)
from app.places.resolution import condition_match, opening_day, merge_opening, resolve_ticket, resolve_reservation
from app.places.service import PlaceService
from app.retrieval.public_contracts import SourcePolicyInput


class PlaceInfoService:
    """接收已验证 Actor，仅查公共发布链，不接受所有者或权限升级参数。"""

    def __init__(self, database, *, clock=None):
        """时钟只供服务端/测试注入，HTTP 和模型不能改变时效判断的现在时间。"""
        self.db = database
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def find_provider(self, actor, provider, external_id, adcode=""):
        """只用唯一外部 ID 关联景点；有行政区码时额外核对市级前缀，不按名称猜测。

        高德 adcode 为区县码，六位市级码的前四位用于同市检查；无法匹配时返回空，
        不套用同名地点。现阶段不自动合并行政区划变更或不同城市编码体系。
        """
        with self.db.connect() as conn:
            row = conn.execute("""SELECT p.id,p.city_code FROM places p JOIN place_provider_ids x ON x.place_id=p.id
                                  WHERE x.provider=? AND x.external_id=?""", (provider, external_id)).fetchone()
            if not row or (adcode and row["city_code"][:4] != adcode[:4]):
                return None
            return row["id"]

    @staticmethod
    def _rows(conn, place_id, ticket_variant):
        """先限定景点与真实公共来源，再取各逻辑事实最近的发布记录，历史不偷偷恢复。"""
        rows = conn.execute("""SELECT p.*,f.fact_type,f.variant_key,f.place_id,v.payload_json,
            d.visibility,d.owner_id,d.trip_id,d.status AS document_status,d.active_version,d.source_url,
            s.content,s.content_hash,s.publication_status,s.published_at AS source_published_at,s.last_checked_at,s.next_check_at,
            c.place_id AS source_place_id,c.place_version AS source_place_version,c.policy_id AS source_policy_id,
            c.policy_version AS source_policy_version,c.state AS source_state,
            policy.active_version AS current_policy_version,pv.payload_json AS policy_json,
            r.decision,r.consumed_at
            FROM place_fact_publications p JOIN place_facts f ON f.id=p.fact_id
            JOIN place_fact_versions v ON v.fact_id=p.fact_id AND v.version=p.version
            JOIN kb_documents d ON d.id=p.source_document_id
            JOIN kb_document_versions s ON s.document_id=d.id AND s.version=p.source_version
            LEFT JOIN kb_public_candidates c ON c.document_id=d.id AND c.version=p.source_version
            LEFT JOIN kb_source_policies policy ON policy.id=p.policy_id
            LEFT JOIN kb_source_policy_versions pv ON pv.policy_id=policy.id AND pv.version=policy.active_version
            JOIN kb_public_reviews r ON r.id=p.review_id
            WHERE f.place_id=? AND d.visibility='public' AND d.owner_id IS NULL AND d.trip_id IS NULL
            AND p.version=(SELECT MAX(other.version) FROM place_fact_publications other WHERE other.fact_id=p.fact_id)
            AND p.status IN ('published','conflicted','needs_review')
            AND (f.fact_type<>'ticket' OR CAST(? AS TEXT) IS NULL OR f.variant_key=?) ORDER BY f.id LIMIT 101""",
            (place_id, ticket_variant, ticket_variant)).fetchall()
        if len(rows) > 100:
            raise InputError("该景点的发布事实超过查询容量，请先整理事实或指定票种")
        return rows

    @staticmethod
    def _source_reason(conn, row, place, body, now):
        """所有下游入口共享同一条发布链边界；失效来源不把值或引文暴露给普通查询。"""
        if row["status"] != "published":
            return "fact_" + row["status"]
        if row["document_status"] != "active" or row["active_version"] != row["source_version"] or row["publication_status"] != "published" or row["source_state"] != "published":
            return "source_unavailable"
        if (row["place_version"] != place.version or row["source_place_version"] != place.version
            or row["source_place_id"] != place.id or row["policy_version"] != row["current_policy_version"]
            or row["source_policy_id"] != row["policy_id"] or row["source_policy_version"] != row["policy_version"]):
            return "source_binding_changed"
        if row["decision"] != "approve" or not row["consumed_at"]:
            return "review_unavailable"
        policy = SourcePolicyInput.model_validate_json(row["policy_json"])
        prefix, target = urlsplit(policy.url_prefix), urlsplit(row["source_url"])
        boundary = prefix.path.rstrip("/")
        if (not policy.enabled or not policy.allow_body_storage or place.id not in policy.place_ids
            or row["fact_type"] not in policy.allowed_fact_types or target.netloc != prefix.netloc
            or target.scheme != prefix.scheme or not (not boundary or target.path == boundary or target.path.startswith(boundary + "/"))):
            return "source_policy_disallows"
        if body.source.document_id != row["source_document_id"] or body.source.version != row["source_version"] or (
            body.source.char_end > len(row["content"]) or row["content"][body.source.char_start:body.source.char_end] != body.source.quote
        ):
            return "source_quote_changed"
        if not row["last_checked_at"] or not row["next_check_at"]:
            return "source_check_unknown"
        checked, next_check = datetime.fromisoformat(row["last_checked_at"]), datetime.fromisoformat(row["next_check_at"])
        if checked.tzinfo is None or next_check.tzinfo is None or checked > now or next_check <= now:
            return "source_stale"
        if conn.execute("""SELECT 1 FROM place_fact_conflicts WHERE status='open' AND
                           ((left_fact_id=? AND left_version=?) OR (right_fact_id=? AND right_version=?))""",
                        (row["fact_id"], row["version"], row["fact_id"], row["version"])).fetchone():
            return "fact_conflicted"
        return None

    def get_info(self, actor, place_id, query: PlaceInfoQuery):
        """一次读取使用一致快照；不要求管理员，但只返回符合公共发布边界的结果。"""
        with self.db.connect() as conn:
            conn.execute("BEGIN")
            return self._resolve(conn, actor, place_id, query)

    def _resolve(self, conn, actor, place_id, query):
        """先过滤范围/条件，再合并各字段；缺失范围不是永久有效，未匹配不压过已匹配规则。"""
        place, now = PlaceService._place(conn, place_id), self.clock()
        result = PlaceInfoResult(place=place, query=query)
        openings, tickets, reservations = [], [], []
        pending = {"opening_hours": False, "ticket": False, "reservation": False}
        for row in self._rows(conn, place_id, query.ticket_variant):
            body = FactInput.model_validate_json(row["payload_json"])
            try:
                reason = self._source_reason(conn, row, place, body, now)
            except (ValueError, TypeError):
                reason = "source_contract_invalid"
            # 即使事实已失效，也先检查明确不适用的日期/人群，避免过期票干扰本来无关的票种。
            matched = condition_match(body.conditions, query.visitor)
            if (body.valid_from and query.visit_date < body.valid_from) or (body.valid_to and query.visit_date > body.valid_to):
                reason = "date_outside_range"
            elif matched == "not_applicable":
                reason = "conditions_not_applicable"
            elif reason is None and (body.valid_from is None or body.valid_to is None):
                reason = "date_range_unspecified"
            elif reason is None and matched == "needs_context":
                reason = "conditions_need_context"
            if reason:
                result.excluded.append(FactExclusion(fact_id=row["fact_id"], version=row["version"], fact_type=row["fact_type"], reason=reason))
                if reason not in {"date_outside_range", "conditions_not_applicable"} and row["fact_type"] in pending:
                    pending[row["fact_type"]] = True
                if reason not in {"date_outside_range", "conditions_not_applicable"} and isinstance(body.value, Notice) and body.value.category == "closure":
                    pending["opening_hours"] = True
                continue
            policy = SourcePolicyInput.model_validate_json(row["policy_json"])
            zone = ZoneInfo(body.value.timezone if isinstance(body.value, OpeningHours) else "Asia/Shanghai")
            reference = FactReference(fact_id=row["fact_id"], version=row["version"], fact_type=row["fact_type"],
                variant_key=row["variant_key"], conditions=body.conditions, valid_from=body.valid_from, valid_to=body.valid_to,
                review_id=row["review_id"], policy_id=row["policy_id"], policy_version=row["policy_version"], place_version=place.version,
                source=body.source, source_url=row["source_url"], institution=policy.institution, published_at=row["source_published_at"],
                last_checked_at=row["last_checked_at"], next_check_at=row["next_check_at"],
                recheck_before_visit=datetime.combine(query.visit_date, time.max, zone) > datetime.fromisoformat(row["next_check_at"]))
            result.facts.append(reference)
            if isinstance(body.value, OpeningHours):
                openings.append((row["fact_id"], opening_day(body.value, query.visit_date, body.valid_from)))
            elif isinstance(body.value, Ticket):
                tickets.append((row["fact_id"], body.variant_key, body.value))
            elif isinstance(body.value, Reservation):
                reservations.append((row["fact_id"], body.value))
            elif isinstance(body.value, Notice):
                result.notices.append(NoticeResult(fact_id=row["fact_id"], category=body.value.category,
                    text=body.value.text, closure_scope=body.value.closure_scope))
        result.opening = merge_opening(openings, pending["opening_hours"])
        result.ticket = resolve_ticket(tickets, pending["ticket"])
        result.reservation = resolve_reservation(reservations, pending["reservation"], query.visit_date,
                                                 now.astimezone(ZoneInfo("Asia/Shanghai")).date())
        closures = [item for item in result.notices if item.category == "closure"]
        if any(item.closure_scope == "whole_place" for item in closures):
            result.opening = OpeningResult(status="closed", timezone=result.opening.timezone,
                fact_ids=[item.fact_id for item in closures if item.closure_scope == "whole_place"], reason="temporary_closure")
        elif any(item.closure_scope == "unspecified" for item in closures):
            result.opening = OpeningResult(reason="closure_scope_unspecified")
        if any(reference.recheck_before_visit for reference in result.facts):
            result.warnings.append("visit_requires_source_recheck")
        if any(item.category == "restriction" or item.closure_scope == "partial" for item in result.notices):
            result.warnings.append("notice_requires_attention")
        # fingerprint 不包含动态的查询时间；来源到期、预约窗口变化或新冲突会改变解析结果。
        result.resolution_fingerprint = sha256(result.model_dump_json(exclude={"resolution_fingerprint"}).encode()).hexdigest()
        return result

    def reference_available(self, payload):
        """历史证据恢复前重算结论，不能只因来源文档仍存在就继续相信旧的价格/开放状态。"""
        try:
            from app.auth import current_actor
            checks = payload.get("checks") or [{"query": payload["query"], "fingerprint": payload["resolution_fingerprint"]}]
            with self.db.connect() as conn:
                conn.execute("BEGIN")
                return all(self._resolve(conn, current_actor(), payload["place_id"], PlaceInfoQuery.model_validate(check["query"])).resolution_fingerprint == check["fingerprint"] for check in checks)
        except (KeyError, ValueError, AppError):
            return False

    def group_info(self, actor, place_id, visit_date, travelers, ticket_variant=None):
        """在一个读快照里按已知成人/儿童/婴儿数量分别解析，再以整数分合计。

        人群类别来自用户明确的人数，不推测儿童年龄、身高或优惠。任何一类价格缺失、
        歧义或币种不适用，都保留全组金额未知，不能把剩余成员当免费补齐。
        """
        from app.places.query_contracts import VisitorContext
        counts = {"成人": travelers.adults, "儿童": travelers.children, "婴儿": travelers.infants}
        results = []
        with self.db.connect() as conn:
            conn.execute("BEGIN")
            for audience, count in counts.items():
                if count > 0:
                    request = PlaceInfoQuery(visit_date=visit_date, visitor=VisitorContext(audience=audience), ticket_variant=ticket_variant)
                    results.append((audience, count, self._resolve(conn, actor, place_id, request)))
        if not results:
            raise InputError("旅行人数必须至少一人")
        opening = merge_opening([(audience, info.opening) for audience, _, info in results], False)
        opening.fact_ids = list(dict.fromkeys(fact_id for _, _, info in results for fact_id in info.opening.fact_ids))
        # 任一同行成员适用整景点闭馆限制时，全组都不能按可参观处理。
        if any(info.opening.status == "closed" for _, _, info in results):
            opening = OpeningResult(status="closed", reason="group_member_closure",
                fact_ids=list(dict.fromkeys(fact_id for _, _, info in results if info.opening.status == "closed" for fact_id in info.opening.fact_ids)))
        total, complete = 0, True
        breakdown = []
        for audience, count, info in results:
            selected = info.ticket.selected
            known = info.ticket.status == "known" and selected is not None and selected.currency == "CNY"
            complete = complete and known
            if known:
                total += selected.amount_minor * count
            breakdown.append({"audience": audience, "count": count, "status": info.ticket.status,
                "amount_minor": selected.amount_minor if known else None,
                "currency": selected.currency if selected else None,
                "variant_key": selected.variant_key if selected else None})
        reservations = [info.reservation for _, _, info in results]
        reservation_status = "required" if any(item.status == "required" for item in reservations) else (
            "not_required" if all(item.status == "not_required" for item in reservations) else "unknown")
        data = {"place_id": place_id, "visit_date": visit_date.isoformat(), "group_counts": counts,
            "opening": opening.model_dump(mode="json"), "ticket_group_minor": total if complete else None,
            "ticket_breakdown": breakdown, "reservation_status": reservation_status,
            "reservation_deadline_passed": any(item.status == "required" and item.booking_window_status == "deadline_passed" for item in reservations),
            "checks": [{"query": info.query.model_dump(mode="json"), "fingerprint": info.resolution_fingerprint} for _, _, info in results],
            "visitor_results": [info.compact() for _, _, info in results]}
        data["resolution_fingerprint"] = sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        data["fact_type"] = "public_fact" if any(info.facts for _, _, info in results) else "unverified"
        return data
