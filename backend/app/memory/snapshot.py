"""检索源快照：只检测记录集合变化，不参与记忆召回、相关性或生命周期判定。"""

from hashlib import sha256
import json


def source_fingerprint(records):
    """比较当前范围内的 ID/版本/状态/有效期；只保存哈希，不复制偏好正文到日志。"""
    state = sorted((record.id, record.version, record.status.value, record.updated_at.isoformat(),
                    record.expires_at.isoformat() if record.expires_at else None) for record in records)
    return sha256(json.dumps(state, ensure_ascii=False).encode()).hexdigest()


def context_available(repo, trip_id, context):
    """共享的来源核对：模型发送及人工恢复都不能沿用已变更的记忆集合，不改变检索排序。

    空集合也有指纹，因此暂停期间新增限制会被识别。已选入记录的有效期必须实时检查，
    不能因到期时版本号没有增加而继续使用。正文不参与授权，snapshot 仅来自服务端检索结果。
    """
    from app.context.contracts import ContextError
    from app.context.history import _expired
    from app.memory.scope import current_owner
    try:
        snapshot = context.get("source_snapshot")
        if snapshot:
            if snapshot.get("trip_id") != trip_id:
                return False
            records = repo.list_memories_for_retrieval(owner_id=current_owner(), trip_id=trip_id,
                destination_city=snapshot["destination_city"], subjects=tuple(snapshot["subjects"]))
            if source_fingerprint(records) != snapshot["fingerprint"]:
                return False
        def check(value):
            """只遍历结构对象，不把正文字符串解析为记忆引用。"""
            if isinstance(value, dict):
                if value.get("memory_id"):
                    record = repo.get_memory(value["memory_id"], owner_id=current_owner())
                    if not record or record.version != value.get("version") or record.status.value != "confirmed" or _expired(record.expires_at):
                        return False
                return all(check(child) for child in value.values())
            return all(check(child) for child in value) if isinstance(value, list) else True
        return check(context)
    except ContextError:
        raise
    except Exception as exc:
        raise ContextError("无法核对当前记忆限制集合", code="memory_constraints_unavailable") from exc
