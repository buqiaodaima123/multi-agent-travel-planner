"""景点身份和候选事实服务：在短事务内校验权限、版本、来源，再原子写入。"""

from __future__ import annotations

from datetime import date
import json
from uuid import uuid4

from app.auth import Actor
from app.errors import AppError, ConflictError, InputError, NotFoundError
from app.places.contracts import FactInput, FactRecord, FactUpdate, PlaceInput, PlaceRecord, PlaceUpdate
from app.retrieval.schema import utc_now
from app.storage.db import Database
from app.storage.postgres import INTEGRITY_ERRORS


class PlaceService:
    """身份供已验证用户读取；只有服务端管理员能维护身份和未发布事实。"""

    def __init__(self, database: Database):
        """复用业务数据库与升级事务，不另建第二套知识库连接管理。"""
        self.db = database

    @staticmethod
    def _admin(actor: Actor) -> None:
        """检查可信 Actor，而非 HTTP 参数；本地默认身份也没有隐式管理权。"""
        if not actor.is_admin:
            raise AppError("需要景点资料管理权限", code="forbidden", status_code=403)

    @staticmethod
    def _place(conn, place_id: str) -> PlaceRecord:
        """身份与事实读取共用存在性检查，不允许产生悬空景点事实。"""
        row = conn.execute("SELECT * FROM places WHERE id=?", (place_id,)).fetchone()
        if row is None:
            raise NotFoundError("景点不存在")
        return PlaceRecord(**json.loads(row["payload_json"]), id=row["id"], version=row["version"],
                           created_at=row["created_at"], updated_at=row["updated_at"])

    @staticmethod
    def _providers(conn, place_id: str, body: PlaceInput) -> None:
        """外部平台 ID 在全局唯一；冲突返回 409，绝不按名称静默合并或迁移归属。"""
        conn.execute("DELETE FROM place_provider_ids WHERE place_id=?", (place_id,))
        try:
            conn.executemany("INSERT INTO place_provider_ids(provider,external_id,place_id) VALUES(?,?,?)",
                             [(item.provider, item.external_id, place_id) for item in body.provider_ids])
        except INTEGRITY_ERRORS as exc:
            raise ConflictError("外部平台 ID 已绑定其他景点，请先核对身份") from exc

    def create(self, actor: Actor, body: PlaceInput) -> PlaceRecord:
        """创建新身份，不依据名称推测是否重复；外部 ID 冲突会回滚整次创建。"""
        self._admin(actor)
        place_id, now = "place_" + uuid4().hex, utc_now()
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("""INSERT INTO places(id,name,city_code,payload_json,version,created_at,updated_at)
                            VALUES(?,?,?,?,1,?,?)""",
                         (place_id, body.name, body.city_code, body.model_dump_json(), now, now))
            self._providers(conn, place_id, body)
            return self._place(conn, place_id)

    def update(self, actor: Actor, place_id: str, body: PlaceUpdate) -> PlaceRecord:
        """完整替换身份元数据；同事务 CAS 与外部 ID 唯一约束防止并发误绑定。"""
        self._admin(actor)
        payload = PlaceInput.model_validate(body.model_dump(exclude={"expected_version"}))
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            old = self._place(conn, place_id)
            if old.version != body.expected_version:
                raise ConflictError("景点身份版本已变化，请重新读取")
            conn.execute("UPDATE places SET name=?,city_code=?,payload_json=?,version=version+1,updated_at=? WHERE id=?",
                         (body.name, body.city_code, payload.model_dump_json(), utc_now(), place_id))
            self._providers(conn, place_id, payload)
            # 对象身份是公共审核快照的一部分；改名、坐标或平台绑定后重新核对来源。
            from app.retrieval.public_state import invalidate_place
            invalidate_place(conn, actor, place_id)
            return self._place(conn, place_id)

    def get(self, actor: Actor, place_id: str) -> PlaceRecord:
        """读取基础身份，不附带未发布候选事实或推断出的营业、票价信息。"""
        with self.db.connect() as conn:
            return self._place(conn, place_id)

    def find(self, actor: Actor, *, city_code: str, name: str | None = None,
             provider: str | None = None, external_id: str | None = None) -> list[PlaceRecord]:
        """按城市返回最多 101 个身份以检测范围过大；别名匹配只返回候选列表。"""
        if bool(provider) != bool(external_id):
            raise InputError("平台名与外部 ID 必须同时提供")
        with self.db.connect() as conn:
            sql, params = "SELECT p.id FROM places p WHERE p.city_code=?", [city_code]
            if name is not None:
                aliases = ("jsonb_array_elements_text(p.payload_json::jsonb->'aliases') a(value)"
                           if self.db.dialect == "postgres" else "json_each(p.payload_json,'$.aliases') a")
                sql += f" AND (p.name=? OR EXISTS (SELECT 1 FROM {aliases} WHERE a.value=?))"
                params += [name, name]
            if provider is not None:
                sql += " AND EXISTS (SELECT 1 FROM place_provider_ids x WHERE x.place_id=p.id AND x.provider=? AND x.external_id=?)"
                params += [provider, external_id]
            rows = conn.execute(sql + " ORDER BY p.id LIMIT 101", params).fetchall()
            if len(rows) > 100:
                raise InputError("景点范围超过 100 条，请补充名称或外部平台 ID")
            return [self._place(conn, row["id"]) for row in rows]

    @staticmethod
    def _source(conn, body: FactInput) -> None:
        """仅接受公共、未隔离来源的确定版本，逐字核对区间。

        这里证明“引文存在”，并不证明字段提取正确、来源权威或属于该景点；这些
        判断留给 D2 发布审核。私人资料即使由管理员创建，也不能作为公共事实依据。
        """
        source = body.source
        row = conn.execute("""SELECT v.content FROM kb_documents d JOIN kb_document_versions v
                              ON v.document_id=d.id WHERE d.id=? AND v.version=? AND d.visibility='public'
                              AND d.owner_id IS NULL AND d.trip_id IS NULL AND d.status='active'
                              AND v.publication_status IN ('candidate','published')""",
                           (source.document_id, source.version)).fetchone()
        if row is None:
            raise InputError("候选事实必须引用有效的公共来源版本")
        if source.char_end > len(row["content"]) or row["content"][source.char_start:source.char_end] != source.quote:
            raise InputError("事实引文与来源版本的原文区间不一致")

    @staticmethod
    def _save_revision(conn, actor: Actor, fact_id: str, version: int, body: FactInput) -> None:
        """只追加事实版本，保存操作者、类型化值和精确原文依据，不改写历史记录。"""
        conn.execute("""INSERT INTO place_fact_versions(fact_id,version,payload_json,valid_from,valid_to,
                      source_document_id,source_version,char_start,char_end,created_by,created_at)
                      VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                     (fact_id, version, body.model_dump_json(), str(body.valid_from) if body.valid_from else None,
                      str(body.valid_to) if body.valid_to else None, body.source.document_id, body.source.version,
                      body.source.char_start, body.source.char_end, actor.user_id, utc_now()))

    @staticmethod
    def _fact(conn, place_id: str, fact_id: str, version: int | None = None,
              visit_date: date | None = None) -> FactRecord:
        """历史版本显式读取；日期结果仅说明声明区间，不等于当日可用或已经核实。"""
        row = conn.execute("""SELECT f.*,v.version,v.payload_json,v.created_by,v.created_at AS revision_at
                               FROM place_facts f JOIN place_fact_versions v ON v.fact_id=f.id
                               AND v.version=COALESCE(?,f.active_version) WHERE f.id=? AND f.place_id=?""",
                           (version, fact_id, place_id)).fetchone()
        if row is None:
            raise NotFoundError("景点事实或版本不存在")
        body = FactInput.model_validate_json(row["payload_json"])
        publication = conn.execute("SELECT status FROM place_fact_publications WHERE fact_id=? AND version=?", (fact_id, row["version"])).fetchone()
        applicability = "not_evaluated"
        if visit_date is not None:
            if ((body.valid_from and visit_date < body.valid_from) or (body.valid_to and visit_date > body.valid_to)):
                applicability = "outside_declared_range"
            elif body.valid_from is None or body.valid_to is None:
                applicability = "unspecified"
            else:
                applicability = "within_declared_range"
        return FactRecord(**body.model_dump(), id=fact_id, place_id=place_id, version=row["version"],
                          active_version=row["active_version"], date_applicability=applicability,
                          publication_status=publication["status"] if publication else "unreviewed",
                          created_at=row["revision_at"], created_by=row["created_by"])

    def create_fact(self, actor: Actor, place_id: str, body: FactInput) -> FactRecord:
        """候选可并存，包括成人/儿童票和不同日期规则，矛盾也不静默覆盖旧候选。"""
        self._admin(actor)
        fact_id = "fact_" + uuid4().hex
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._place(conn, place_id)
            self._source(conn, body)
            conn.execute("""INSERT INTO place_facts(id,place_id,fact_type,variant_key,active_version,status,created_at)
                            VALUES(?,?,?,?,1,'candidate',?)""",
                         (fact_id, place_id, body.value.fact_type, body.variant_key, utc_now()))
            self._save_revision(conn, actor, fact_id, 1, body)
            return self._fact(conn, place_id, fact_id)

    def update_fact(self, actor: Actor, place_id: str, fact_id: str, body: FactUpdate) -> FactRecord:
        """追加候选版本并原子移动指针；改变类型/票种须新建事实，避免历史身份漂移。"""
        self._admin(actor)
        payload = FactInput.model_validate(body.model_dump(exclude={"expected_version"}))
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            old = self._fact(conn, place_id, fact_id)
            if old.version != body.expected_version:
                raise ConflictError("候选事实版本已变化，请重新读取")
            if old.variant_key != body.variant_key or old.value.fact_type != body.value.fact_type:
                raise InputError("事实类型和 variant_key 不可修改，请新建候选")
            self._source(conn, payload)
            version = old.version + 1
            self._save_revision(conn, actor, fact_id, version, payload)
            conn.execute("UPDATE place_facts SET active_version=? WHERE id=?", (version, fact_id))
            return self._fact(conn, place_id, fact_id)

    def get_fact(self, actor: Actor, place_id: str, fact_id: str, version: int | None = None) -> FactRecord:
        """候选正文和历史只允许管理员读取，避免借历史引用绕过发布边界。"""
        self._admin(actor)
        with self.db.connect() as conn:
            return self._fact(conn, place_id, fact_id, version)

    def list_facts(self, actor: Actor, place_id: str, *, visit_date: date | None = None,
                   fact_type: str | None = None, variant_key: str | None = None) -> list[FactRecord]:
        """管理侧列出当前候选并标注日期范围；超过容量要求细化条件，不静默截断。"""
        self._admin(actor)
        with self.db.connect() as conn:
            self._place(conn, place_id)
            sql, params = "SELECT id FROM place_facts WHERE place_id=?", [place_id]
            for field, value in (("fact_type", fact_type), ("variant_key", variant_key)):
                if value is not None:
                    sql += f" AND {field}=?"  # 列名来自固定内部枚举，值仍使用参数绑定。
                    params.append(value)
            rows = conn.execute(sql + " ORDER BY id LIMIT 101", params).fetchall()
            if len(rows) > 100:
                raise InputError("候选范围超过 100 条，请补充事实类型与 variant_key")
            return [self._fact(conn, place_id, row["id"], visit_date=visit_date) for row in rows]
