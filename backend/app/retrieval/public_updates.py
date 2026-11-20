"""D2 公共管理服务：手工公开原文、来源政策和人工审核后的原子发布。

普通用户与 Agent 不持有管理工具；这里不采集网页，也不从私人文档复制公共副本。
候选新版本不改变当前发布指针；只有绑定版本的人工审核才能执行发布事务。
"""

from datetime import datetime, timezone, timedelta
from hashlib import sha256
import json
from urllib.parse import urlsplit
from uuid import uuid4

from app.auth import Actor
from app.errors import ConflictError, InputError, NotFoundError
from app.places.service import PlaceService
from app.retrieval.chunking import chunk_document, normalize_content
from app.retrieval.public_contracts import PublicDocumentInput, PublicDocumentUpdate, SourcePolicyInput, SourcePolicyUpdate
from app.retrieval.public_review import PublicReviewMixin
from app.retrieval.public_state import event, invalidate_document
from app.retrieval.repository import KnowledgeRepository
from app.retrieval.schema import enqueue_index, insert_chunks, utc_now


class PublicUpdateService(PublicReviewMixin):
    """只接收服务端 Actor；权限、来源、版本和发布状态在短写事务内统一检查。"""

    def __init__(self, database):
        """复用知识库事务入口，不在数据库写事务内请求模型或外部网站。"""
        self.db = database
        self.repo = KnowledgeRepository(database)

    @staticmethod
    def _policy(conn, policy_id, version=None):
        """规则历史不可变；只有当前启用版本可支持新的审核或发布。"""
        row = conn.execute("""SELECT p.active_version,v.* FROM kb_source_policies p
                              JOIN kb_source_policy_versions v ON v.policy_id=p.id
                              AND v.version=COALESCE(?,p.active_version) WHERE p.id=?""", (version, policy_id)).fetchone()
        if row is None:
            raise NotFoundError("来源规则或版本不存在")
        return {"id": policy_id, "version": row["version"], "active_version": row["active_version"],
                "rule": SourcePolicyInput.model_validate_json(row["payload_json"]),
                "created_by": row["created_by"], "created_at": row["created_at"]}

    @staticmethod
    def _policy_places(conn, body):
        """规则必须绑定真实内部景点，名称相似或域名允许都不能代替对象匹配。"""
        for place_id in body.place_ids:
            PlaceService._place(conn, place_id)

    @staticmethod
    def _binding(policy, place_id, source_url):
        """URL 按精确域名与路径段匹配，拒绝 example.org.evil 或 /place-other 混入。"""
        rule = policy["rule"]
        if not rule.enabled or not rule.allow_body_storage:
            raise InputError("来源规则未启用或不允许保存正文")
        if place_id not in rule.place_ids:
            raise InputError("来源规则不适用于该景点")
        prefix, target = urlsplit(rule.url_prefix), urlsplit(source_url)
        boundary = prefix.path.rstrip("/")
        if target.netloc != prefix.netloc or target.scheme != prefix.scheme or not (
            not boundary or target.path == boundary or target.path.startswith(boundary + "/")
        ):
            raise InputError("来源 URL 不在规则允许的页面范围")

    def create_policy(self, actor: Actor, body: SourcePolicyInput):
        """管理员建立显式来源策略；仅文档型来源可以不给任何结构化字段权限。"""
        PlaceService._admin(actor)
        policy_id = "policy_" + uuid4().hex
        with self.repo.transaction() as conn:
            self._policy_places(conn, body)
            conn.execute("INSERT INTO kb_source_policies(id,active_version) VALUES(?,1)", (policy_id,))
            conn.execute("INSERT INTO kb_source_policy_versions VALUES(?,1,?,?,?)",
                         (policy_id, body.model_dump_json(), actor.user_id, utc_now()))
            event(conn, actor, "policy", policy_id, 1, "created", "explicit_source_policy")
            return self._policy(conn, policy_id)

    def update_policy(self, actor: Actor, policy_id, body: SourcePolicyUpdate):
        """追加规则版本并收回旧规则的公共发布；不能只改白名单而让旧审核继续有效。"""
        PlaceService._admin(actor)
        payload = SourcePolicyInput.model_validate(body.model_dump(exclude={"expected_version"}))
        with self.repo.transaction() as conn:
            old = self._policy(conn, policy_id)
            if old["active_version"] != body.expected_version:
                raise ConflictError("来源规则版本已变化")
            self._policy_places(conn, payload)
            version = old["version"] + 1
            conn.execute("INSERT INTO kb_source_policy_versions VALUES(?,?,?,?,?)",
                         (policy_id, version, payload.model_dump_json(), actor.user_id, utc_now()))
            conn.execute("UPDATE kb_source_policies SET active_version=? WHERE id=?", (version, policy_id))
            docs = conn.execute("SELECT DISTINCT document_id FROM kb_public_candidates WHERE policy_id=? AND state='published'", (policy_id,)).fetchall()
            for row in docs:
                invalidate_document(conn, actor, row["document_id"], "source_policy_changed")
            event(conn, actor, "policy", policy_id, version, "updated", "source_policy_changed")
            return self._policy(conn, policy_id)

    def get_policy(self, actor: Actor, policy_id, version=None):
        """审核管理可查看规则历史，普通用户没有规则管理读取入口。"""
        PlaceService._admin(actor)
        with self.db.connect() as conn:
            return self._policy(conn, policy_id, version)

    def list_policies(self, actor: Actor):
        """管理侧列出当前规则；超过上限明确要求按已知 ID 读取，不隐式丢弃条目。"""
        PlaceService._admin(actor)
        with self.db.connect() as conn:
            rows = conn.execute("SELECT id FROM kb_source_policies ORDER BY id LIMIT 101").fetchall()
            if len(rows) > 100:
                raise InputError("来源规则超过 100 条，请按规则 ID 读取")
            return [self._policy(conn, row["id"]) for row in rows]

    @staticmethod
    def _candidate(conn, document_id, version=None):
        """管理员按显式版本读取候选；当前发布指针与最新编辑版本分开返回。"""
        row = conn.execute("""SELECT d.id,d.active_version,d.source_url,d.canonical_url,d.status AS document_status,s.latest_version,
                              v.*,c.place_id,c.place_version,c.policy_id,c.policy_version,c.state,c.created_by
                              FROM kb_public_sources s JOIN kb_documents d ON d.id=s.document_id
                              JOIN kb_public_candidates c ON c.document_id=d.id AND c.version=COALESCE(?,s.latest_version)
                              JOIN kb_document_versions v ON v.document_id=c.document_id AND v.version=c.version
                              WHERE d.id=? AND d.visibility='public' AND d.owner_id IS NULL AND d.trip_id IS NULL""",
                           (version, document_id)).fetchone()
        if row is None:
            raise NotFoundError("公共候选或版本不存在")
        return dict(row)

    def _doc_context(self, conn, document_id, version, *, candidate=True):
        """重查当前规则、身份和原文，防止审核后对象变化或把旧来源版本拿来重新核验。"""
        doc = self._candidate(conn, document_id, version)
        if doc["document_status"] != "active":
            raise ConflictError("公共资料已被隔离，不能审核或发布")
        if candidate:
            if doc["latest_version"] != version or doc["state"] != "candidate":
                raise ConflictError("只允许审核/发布最新的待审候选")
        elif doc["state"] != "published" or doc["active_version"] != version or doc["publication_status"] != "published":
            raise ConflictError("事实来源必须是当前已发布公共版本")
        place = PlaceService._place(conn, doc["place_id"])
        policy = self._policy(conn, doc["policy_id"])
        if policy["version"] != doc["policy_version"] or place.version != doc["place_version"]:
            raise ConflictError("来源规则或景点身份已变化，请建立新候选再审核")
        self._binding(policy, place.id, doc["source_url"])
        if not doc["next_check_at"] or datetime.fromisoformat(doc["next_check_at"]) <= datetime.now(timezone.utc):
            raise InputError("来源已超过检查周期，请重新读取并提交新的公开候选")
        return doc, policy, place

    @staticmethod
    def _save_candidate(conn, actor, document_id, version, body, content, policy, place):
        """仅保存候选正文/分块，不创建索引任务，也不改变已发布指针或事实状态。"""
        metadata = {"title": body.title, "kind": "public_reference", "source_kind": "manual_public_source",
                    "source_url": body.source_url, "city": body.city}
        conn.execute("""INSERT INTO kb_document_versions(document_id,version,content,content_hash,metadata_json,
                      published_at,fetched_at,last_checked_at,next_check_at,publication_status,index_status)
                      VALUES(?,?,?,?,?,?,?,?,?,'candidate','pending')""",
                     (document_id, version, content, sha256(content.encode()).hexdigest(), json.dumps(metadata, ensure_ascii=False),
                      body.published_at.isoformat() if body.published_at else None, body.fetched_at.isoformat(),
                      body.fetched_at.isoformat(), (body.fetched_at + timedelta(hours=policy["rule"].check_interval_hours)).isoformat()))
        conn.execute("""INSERT INTO kb_public_candidates(document_id,version,place_id,place_version,policy_id,
                      policy_version,state,created_by) VALUES(?,?,?,?,?,?,'candidate',?)""",
                     (document_id, version, place.id, place.version, policy["id"], policy["version"], actor.user_id))
        insert_chunks(conn, chunk_document(document_id, version, content))
        event(conn, actor, "document", document_id, version, "candidate_created", "manual_public_source")

    def create_candidate(self, actor: Actor, body: PublicDocumentInput):
        """只接受手工公开原文；规范 URL 全局去重，私人导入不经过这条通道。"""
        PlaceService._admin(actor)
        content = normalize_content(body.content)
        if not content:
            raise InputError("公开正文不能为空")
        with self.repo.transaction() as conn:
            policy, place = self._policy(conn, body.policy_id), PlaceService._place(conn, body.place_id)
            self._binding(policy, place.id, body.source_url)
            if conn.execute("SELECT 1 FROM kb_public_sources WHERE canonical_url=?", (body.source_url,)).fetchone():
                raise ConflictError("该公开 URL 已有候选，请使用已有公共文档的版本编辑入口")
            document_id, now = "pub_" + uuid4().hex, utc_now()
            conn.execute("""INSERT INTO kb_documents(id,visibility,title,kind,source_kind,source_url,canonical_url,
                          city,active_version,status,created_at,updated_at)
                          VALUES(?,'public',?,'public_reference','manual_public_source',?,?,?,1,'active',?,?)""",
                         (document_id, body.title, body.source_url, body.source_url, body.city, now, now))
            conn.execute("INSERT INTO kb_public_sources VALUES(?,?,1)", (document_id, body.source_url))
            self._save_candidate(conn, actor, document_id, 1, body, content, policy, place)
            return self._candidate(conn, document_id)

    def update_candidate(self, actor: Actor, document_id, body: PublicDocumentUpdate):
        """候选版本 CAS 与当前发布指针分开；相同内容/元数据不重复切块或提交编码。"""
        PlaceService._admin(actor)
        content = normalize_content(body.content)
        if not content:
            raise InputError("公开正文不能为空")
        with self.repo.transaction() as conn:
            old = self._candidate(conn, document_id)
            if old["latest_version"] != body.expected_version:
                raise ConflictError("公共候选版本已变化")
            if old["canonical_url"] != body.source_url or old["place_id"] != body.place_id or old["policy_id"] != body.policy_id:
                raise InputError("公开 URL、景点和规则归属不能通过版本编辑转移")
            policy, place = self._policy(conn, body.policy_id), PlaceService._place(conn, body.place_id)
            self._binding(policy, place.id, body.source_url)
            metadata = json.loads(old["metadata_json"])
            if (old["state"] in {"candidate", "published"} and old["content"] == content
                and metadata["title"] == body.title and metadata.get("city") == body.city
                and old["published_at"] == (body.published_at.isoformat() if body.published_at else None)
                and old["policy_version"] == policy["version"] and old["place_version"] == place.version
                and old["next_check_at"] and datetime.fromisoformat(old["next_check_at"]) > datetime.now(timezone.utc)):
                # 单纯重复导入不代表又完成了一次来源检查，保留原检查时间，不虚构新鲜度。
                return {**old, "unchanged": True}
            version = old["latest_version"] + 1
            conn.execute("UPDATE kb_public_candidates SET state='superseded' WHERE document_id=? AND state='candidate'", (document_id,))
            conn.execute("UPDATE kb_public_sources SET latest_version=? WHERE document_id=?", (version, document_id))
            self._save_candidate(conn, actor, document_id, version, body, content, policy, place)
            return self._candidate(conn, document_id)

    def get_candidate(self, actor: Actor, document_id, version=None):
        """候选和未公开历史只能由管理员读取，不调用普通文档权限适配器开后门。"""
        PlaceService._admin(actor)
        with self.db.connect() as conn:
            return self._candidate(conn, document_id, version)

    def list_candidates(self, actor: Actor, place_id=None):
        """只列公共候选元数据，正文通过明确 ID/版本读取；超限要求缩小到景点。"""
        PlaceService._admin(actor)
        with self.db.connect() as conn:
            sql = """SELECT c.* FROM kb_public_candidates c JOIN kb_public_sources s
                     ON s.document_id=c.document_id AND s.latest_version=c.version"""
            params = []
            if place_id is not None:
                sql += " WHERE c.place_id=?"
                params.append(place_id)
            rows = conn.execute(sql + " ORDER BY c.document_id LIMIT 101", params).fetchall()
            if len(rows) > 100:
                raise InputError("公共候选超过 100 条，请指定景点缩小范围")
            return [dict(row) for row in rows]

    def publish_document(self, actor: Actor, document_id, body):
        """核对审核快照后原子切换正文、失效旧事实与旧租约，并提交新版本索引意图。"""
        PlaceService._admin(actor)
        with self.repo.transaction() as conn:
            snapshot, doc, policy, place = self._document_snapshot(conn, document_id, body.expected_version)
            review = self._approved(conn, "document", document_id, body, snapshot)
            invalidate_document(conn, actor, document_id, "source_version_changed")
            conn.execute("UPDATE kb_public_candidates SET state='superseded' WHERE document_id=? AND state='invalidated'", (document_id,))
            conn.execute("UPDATE kb_public_candidates SET state='published' WHERE document_id=? AND version=?", (document_id, body.expected_version))
            conn.execute("UPDATE kb_document_versions SET publication_status='published' WHERE document_id=? AND version=?", (document_id, body.expected_version))
            metadata = json.loads(doc["metadata_json"])
            conn.execute("""UPDATE kb_documents SET active_version=?,title=?,city=?,updated_at=? WHERE id=?""",
                         (body.expected_version, metadata["title"], metadata.get("city"), utc_now(), document_id))
            conn.execute("UPDATE kb_document_versions SET index_status='superseded' WHERE document_id=? AND version<>?", (document_id, body.expected_version))
            enqueue_index(conn, document_id, None, body.expected_version)
            self._consume(conn, review["id"])
            event(conn, actor, "document", document_id, body.expected_version, "published", review["rationale"])
            return {"document_id": document_id, "version": body.expected_version, "status": "published", "index_status": "pending"}

    def retract_document(self, actor: Actor, document_id, body):
        """撤回当前公开正文；索引、引用与依赖事实同事务失效，不删除历史凭据。"""
        PlaceService._admin(actor)
        with self.repo.transaction() as conn:
            doc = self._candidate(conn, document_id, body.expected_version)
            if doc["active_version"] != body.expected_version or doc["state"] != "published":
                raise ConflictError("只能撤回当前已发布公共版本")
            invalidate_document(conn, actor, document_id, "document_retracted")
            conn.execute("UPDATE kb_public_candidates SET state='retracted' WHERE document_id=? AND version=?", (document_id, body.expected_version))
            event(conn, actor, "document", document_id, body.expected_version, "retracted", body.reason)
            return {"document_id": document_id, "version": body.expected_version, "status": "retracted"}

    def history(self, actor: Actor, kind, target_id):
        """管理员读取审核与发布轨迹；记录绑定确定对象版本，不提供普通用户审计旁路。"""
        PlaceService._admin(actor)
        with self.db.connect() as conn:
            return {"reviews": [dict(row) for row in conn.execute("SELECT * FROM kb_public_reviews WHERE target_type=? AND target_id=? ORDER BY created_at,id", (kind, target_id))],
                    "events": [dict(row) for row in conn.execute("SELECT * FROM kb_public_events WHERE target_type=? AND target_id=? ORDER BY id", (kind, target_id))]}
