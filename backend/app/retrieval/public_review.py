"""人工审核与事实发布：审核快照一次消费，冲突保留双方，任何失效都不静默恢复。"""

from hashlib import sha256
import json
from uuid import uuid4

from app.errors import ConflictError, InputError, NotFoundError
from app.places.contracts import FactInput
from app.places.service import PlaceService
from app.retrieval.public_state import event, resolve_conflicts
from app.retrieval.schema import utc_now


def snapshot_hash(payload):
    """审核绑定确定的正文、规则、身份和指针状态；不依赖模型自报置信度。"""
    return sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def overlaps(left, right):
    """日期与数值条件能证明互斥时允许并存；自然语言人群不擅自判定为互斥。

    未知边界按可能重叠处理。成人/儿童等正常票种由 variant_key 区分；同票种但只写
    两段不同文字条件时不能证明不存在冲突，留给管理员重新整理条件或撤回一方。
    """
    if (left.valid_to and right.valid_from and left.valid_to < right.valid_from) or (
        right.valid_to and left.valid_from and right.valid_to < left.valid_from
    ):
        return False
    for low, high in (("min_age", "max_age"), ("min_height_cm", "max_height_cm")):
        l_low, l_high = getattr(left.conditions, low), getattr(left.conditions, high)
        r_low, r_high = getattr(right.conditions, low), getattr(right.conditions, high)
        if (l_high is not None and r_low is not None and l_high < r_low) or (
            r_high is not None and l_low is not None and r_high < l_low
        ):
            return False
    return True


class PublicReviewMixin:
    """与 PublicUpdateService 共用事务及来源检查；不单独暴露模型可调用的审核工具。"""

    def _document_snapshot(self, conn, document_id, version):
        """候选审核包括当前发布指针，防止审核之后被撤回/替换仍沿用旧批准。"""
        doc, policy, place = self._doc_context(conn, document_id, version)
        current = conn.execute("SELECT publication_status FROM kb_document_versions WHERE document_id=? AND version=?",
                               (document_id, doc["active_version"])).fetchone()[0]
        snapshot = snapshot_hash({"document": doc, "policy_version": policy["version"], "place_version": place.version,
                                  "current_publication_status": current})
        return snapshot, doc, policy, place

    def _fact_snapshot(self, conn, place_id, fact_id, version):
        """事实审核只接受当前已发布来源，且必须是本景点、该规则允许的字段。"""
        fact = PlaceService._fact(conn, place_id, fact_id, version)
        if fact.active_version != version:
            raise ConflictError("只允许审核/发布最新候选事实版本")
        body = FactInput.model_validate(fact.model_dump(include=set(FactInput.model_fields)))
        doc, policy, place = self._doc_context(conn, body.source.document_id, body.source.version, candidate=False)
        PlaceService._source(conn, body)
        if place.id != place_id:
            raise InputError("事实与来源页面绑定的景点不一致")
        if body.value.fact_type not in policy["rule"].allowed_fact_types:
            raise InputError("来源规则不允许该结构化事实字段")
        publication = conn.execute("SELECT * FROM place_fact_publications WHERE fact_id=? AND version=?", (fact_id, version)).fetchone()
        if publication and publication["status"] in {"published", "retracted", "superseded"}:
            raise ConflictError("该事实版本已经发布或撤回，请新建候选版本")
        snapshot = snapshot_hash({"fact": body.model_dump(mode="json"), "document": doc,
                                  "place_version": place.version, "policy_version": policy["version"],
                                  "publication": dict(publication) if publication else None})
        return snapshot, body, doc, policy, place

    @staticmethod
    def _review_versions(body, policy, place):
        """页面与对象归属检查所依据的版本由管理员明确确认，不能审核时自动接受新版本。"""
        if body.expected_policy_version != policy["version"] or body.expected_place_version != place.version:
            raise ConflictError("审核使用的来源规则或景点身份版本已过期")

    @staticmethod
    def _save_review(conn, actor, kind, target_id, body, snapshot, basis):
        """审核结论绑定哈希快照并保留理由；实际发布另行消费这条记录。"""
        review_id = "review_" + uuid4().hex
        conn.execute("""INSERT INTO kb_public_reviews(id,target_type,target_id,target_version,snapshot_hash,
                      snapshot_json,decision,checks_json,rationale,reviewer_id,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                     (review_id, kind, target_id, body.expected_version, snapshot, json.dumps(basis, ensure_ascii=False), body.decision,
                      json.dumps(body.checks), body.rationale, actor.user_id, utc_now()))
        event(conn, actor, kind, target_id, body.expected_version, "review_" + body.decision, body.rationale)
        return {"review_id": review_id, "decision": body.decision, "version": body.expected_version,
                "snapshot_hash": snapshot, "reviewer_id": actor.user_id}

    def review_document(self, actor, document_id, body):
        """人工核对页面对象及正文保存权限；公开参考正文不自动获得事实权威性。"""
        PlaceService._admin(actor)
        with self.repo.transaction() as conn:
            snapshot, doc, policy, place = self._document_snapshot(conn, document_id, body.expected_version)
            self._review_versions(body, policy, place)
            if body.decision == "approve" and not {"source_identity", "body_permission"}.issubset(body.checks):
                raise InputError("文档批准必须确认来源对象与正文保存权限")
            review = self._save_review(conn, actor, "document", document_id, body, snapshot,
                                       self._review_basis(doc, policy, place))
            if body.decision == "reject":
                conn.execute("UPDATE kb_public_candidates SET state='rejected' WHERE document_id=? AND version=?", (document_id, body.expected_version))
                conn.execute("UPDATE kb_document_versions SET publication_status='quarantined' WHERE document_id=? AND version=?", (document_id, body.expected_version))
            return review

    def review_fact(self, actor, place_id, fact_id, body):
        """人工逐项确认提取值受引文支持、条件及日期正确；不执行模型自我批准。"""
        PlaceService._admin(actor)
        with self.repo.transaction() as conn:
            snapshot, value, doc, policy, place = self._fact_snapshot(conn, place_id, fact_id, body.expected_version)
            self._review_versions(body, policy, place)
            if body.decision == "approve" and not {"source_identity", "evidence_support", "conditions_dates"}.issubset(body.checks):
                raise InputError("事实批准必须确认来源对象、原文支持与适用条件/日期")
            basis = {**self._review_basis(doc, policy, place), "fact": value.model_dump(mode="json")}
            return self._save_review(conn, actor, "fact", fact_id, body, snapshot, basis)

    @staticmethod
    def _review_basis(doc, policy, place):
        """保存当时的身份与规则快照；旧身份被编辑后仍能重建审核依据，不复制整份正文。"""
        return {"document_id": doc["document_id"], "document_version": doc["version"],
                "content_hash": doc["content_hash"], "metadata": json.loads(doc["metadata_json"]),
                "policy_id": policy["id"], "policy_version": policy["version"],
                "policy": policy["rule"].model_dump(mode="json"), "place": place.model_dump(mode="json")}

    @staticmethod
    def _approved(conn, kind, target_id, body, snapshot):
        """审核一次性消费，限定目标/版本/快照，并且后来的拒绝能使旧批准失效。"""
        review = conn.execute("SELECT * FROM kb_public_reviews WHERE id=?", (body.review_id,)).fetchone()
        latest = conn.execute("""SELECT id FROM kb_public_reviews WHERE target_type=? AND target_id=?
                                 AND target_version=? ORDER BY rowid DESC LIMIT 1""", (kind, target_id, body.expected_version)).fetchone()
        if not review or not latest or latest["id"] != review["id"] or (
            review["target_type"] != kind or review["target_id"] != target_id or review["target_version"] != body.expected_version
            or review["decision"] != "approve" or review["consumed_at"] is not None or review["snapshot_hash"] != snapshot
        ):
            raise ConflictError("审核未批准、已消费或目标快照已变化，请重新审核")
        return review

    @staticmethod
    def _consume(conn, review_id):
        """发布或发现冲突都消耗审核，不能在状态变化后重放旧结论。"""
        conn.execute("UPDATE kb_public_reviews SET consumed_at=? WHERE id=?", (utc_now(), review_id))

    @staticmethod
    def _conflict_peers(conn, place_id, fact_id, body):
        """同景点、类型、变体的重叠候选不能覆盖已发布不同值；不同日期/票种可并存。"""
        rows = conn.execute("""SELECT p.*,v.payload_json FROM place_fact_publications p
                               JOIN place_facts f ON f.id=p.fact_id JOIN place_fact_versions v
                               ON v.fact_id=p.fact_id AND v.version=p.version WHERE f.place_id=? AND f.fact_type=?
                               AND f.variant_key=? AND f.id<>? AND p.status IN ('published','conflicted')""",
                            (place_id, body.value.fact_type, body.variant_key, fact_id)).fetchall()
        peers = []
        for row in rows:
            other = FactInput.model_validate_json(row["payload_json"])
            if overlaps(body, other) and (body.value != other.value or body.conditions != other.conditions):
                peers.append(row)
        return peers

    def publish_fact(self, actor, place_id, fact_id, body):
        """发布单条已审核事实；冲突落库且双方停止发布，返回 conflict 供管理员处理。

        冲突不能抛出导致整个事务回滚，否则原先事实仍看似可信且冲突依据消失。
        因此正常返回显式 conflict 状态；解决方式为带理由撤回一方，再重新审核另一方。
        """
        PlaceService._admin(actor)
        with self.repo.transaction() as conn:
            snapshot, value, doc, policy, place = self._fact_snapshot(conn, place_id, fact_id, body.expected_version)
            review = self._approved(conn, "fact", fact_id, body, snapshot)
            if conn.execute("""SELECT 1 FROM place_fact_conflicts WHERE status='open' AND
                               (left_fact_id=? OR right_fact_id=?)""", (fact_id, fact_id)).fetchone():
                raise ConflictError("事实仍有未解决冲突，请先明确撤回冲突的一方")
            peers = self._conflict_peers(conn, place_id, fact_id, value)
            status = "conflicted" if peers else "published"
            conn.execute("""INSERT INTO place_fact_publications(fact_id,version,status,review_id,source_document_id,
                          source_version,policy_id,policy_version,place_version,published_at,reason)
                          VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(fact_id,version) DO UPDATE SET
                          status=excluded.status,review_id=excluded.review_id,published_at=excluded.published_at,reason=excluded.reason""",
                         (fact_id, body.expected_version, status, review["id"], doc["document_id"], doc["version"],
                          policy["id"], policy["version"], place.version, utc_now() if not peers else None,
                          "overlapping_values" if peers else None))
            conflicts = []
            for peer in peers:
                conflict_id = "conflict_" + uuid4().hex
                conn.execute("""INSERT INTO place_fact_conflicts(id,left_fact_id,left_version,right_fact_id,
                              right_version,status,reason,created_at) VALUES(?,?,?,?,?,'open','overlapping_values',?)""",
                             (conflict_id, peer["fact_id"], peer["version"], fact_id, body.expected_version, utc_now()))
                conn.execute("UPDATE place_fact_publications SET status='conflicted',reason='overlapping_values' WHERE fact_id=? AND version=?", (peer["fact_id"], peer["version"]))
                event(conn, actor, "fact", peer["fact_id"], peer["version"], "conflicted", conflict_id)
                conflicts.append(conflict_id)
            # 同一逻辑事实的旧版本只在新版本确实发布后退出；发现冲突时旧版本也不可继续作为权威值。
            conn.execute("""UPDATE place_fact_publications SET status=?,reason='fact_version_replaced'
                            WHERE fact_id=? AND version<>? AND status='published'""",
                         ("needs_review" if peers else "superseded", fact_id, body.expected_version))
            self._consume(conn, review["id"])
            event(conn, actor, "fact", fact_id, body.expected_version, status, review["rationale"])
            return {"fact_id": fact_id, "version": body.expected_version,
                    "status": "conflict" if peers else "published", "conflict_ids": conflicts,
                    "usable_for_planning": False}  # 日期解析/规划消费由 D3 实现。

    def retract_fact(self, actor, place_id, fact_id, body):
        """明确撤回某个已发布/冲突版本，保留原因并结束相关冲突，不自动恢复对方。"""
        PlaceService._admin(actor)
        with self.repo.transaction() as conn:
            PlaceService._fact(conn, place_id, fact_id, body.expected_version)
            publication = conn.execute("SELECT status FROM place_fact_publications WHERE fact_id=? AND version=?", (fact_id, body.expected_version)).fetchone()
            if not publication or publication["status"] not in {"published", "conflicted", "needs_review"}:
                raise ConflictError("该事实版本没有可撤回的发布记录")
            conn.execute("UPDATE place_fact_publications SET status='retracted',reason=? WHERE fact_id=? AND version=?", (body.reason, fact_id, body.expected_version))
            resolve_conflicts(conn, actor, fact_id, body.expected_version, body.reason)
            event(conn, actor, "fact", fact_id, body.expected_version, "retracted", body.reason)
            return {"fact_id": fact_id, "version": body.expected_version, "status": "retracted"}

    def publication_state(self, actor, place_id, fact_id):
        """管理侧查看各版本审核/发布及未解决冲突；普通用户不直接读取这些候选正文。"""
        PlaceService._admin(actor)
        with self.db.connect() as conn:
            PlaceService._fact(conn, place_id, fact_id)
            return {"publications": [dict(row) for row in conn.execute("SELECT * FROM place_fact_publications WHERE fact_id=? ORDER BY version", (fact_id,))],
                    "conflicts": [dict(row) for row in conn.execute("SELECT * FROM place_fact_conflicts WHERE left_fact_id=? OR right_fact_id=? ORDER BY created_at,id", (fact_id, fact_id))]}
