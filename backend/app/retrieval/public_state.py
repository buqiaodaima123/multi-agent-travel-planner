"""公共状态的事务辅助函数：撤回同时阻止索引写回，并失效依赖事实及冲突。"""

from app.retrieval.schema import utc_now


def event(conn, actor, kind, target_id, version, action, reason):
    """只记对象、操作者及业务理由，不复制文档正文或私人上下文。"""
    conn.execute("""INSERT INTO kb_public_events(target_type,target_id,target_version,action,actor_id,reason,created_at)
                    VALUES(?,?,?,?,?,?,?)""", (kind, target_id, version, action, actor.user_id, reason, utc_now()))


def resolve_conflicts(conn, actor, fact_id, version, reason):
    """撤回/来源失效可结束相关冲突，但不自动恢复另一条事实，仍需重新审核发布。"""
    conn.execute("""UPDATE place_fact_conflicts SET status='resolved',resolution=?,resolved_by=?,resolved_at=?
                    WHERE status='open' AND ((left_fact_id=? AND left_version=?) OR (right_fact_id=? AND right_version=?))""",
                 (reason, actor.user_id, utc_now(), fact_id, version, fact_id, version))


def invalidate_facts(conn, actor, document_id, reason):
    """来源切换与旧事实失效必须在同一事务提交，不能把新正文检查时间套到旧值上。"""
    rows = conn.execute("""SELECT fact_id,version FROM place_fact_publications WHERE source_document_id=?
                           AND status IN ('published','conflicted')""", (document_id,)).fetchall()
    for row in rows:
        conn.execute("UPDATE place_fact_publications SET status='needs_review',reason=? WHERE fact_id=? AND version=?",
                     (reason, row["fact_id"], row["version"]))
        resolve_conflicts(conn, actor, row["fact_id"], row["version"], reason)
        event(conn, actor, "fact", row["fact_id"], row["version"], "invalidated", reason)


def invalidate_document(conn, actor, document_id, reason):
    """撤回所有曾公开版本，普通正文、引用、RAG 和旧 worker 租约随事务一起失效。"""
    rows = conn.execute("SELECT version FROM kb_public_candidates WHERE document_id=? AND state='published'", (document_id,)).fetchall()
    conn.execute("UPDATE kb_public_candidates SET state='invalidated' WHERE document_id=? AND state='published'", (document_id,))
    conn.execute("""UPDATE kb_document_versions SET publication_status='quarantined'
                    WHERE document_id=? AND publication_status='published'""", (document_id,))
    conn.execute("""UPDATE kb_jobs SET status='cancelled',lease_until=NULL,lease_token=NULL
                    WHERE target_id=? AND status IN ('pending','running')""", (document_id,))
    invalidate_facts(conn, actor, document_id, reason)
    for row in rows:
        event(conn, actor, "document", document_id, row["version"], "invalidated", reason)


def invalidate_place(conn, actor, place_id):
    """身份变更使原页面对象核验过期，收回依赖该身份的公共资料；同名不能替代身份。"""
    rows = conn.execute("SELECT DISTINCT document_id FROM kb_public_candidates WHERE place_id=? AND state='published'", (place_id,)).fetchall()
    for row in rows:
        invalidate_document(conn, actor, row["document_id"], "place_identity_changed")
