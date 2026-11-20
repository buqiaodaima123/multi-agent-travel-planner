"""与向量空间绑定的相关性门槛；由合成开发集校准，保留集只用于验收。"""

from __future__ import annotations

# 只登记实测过的完整空间指纹。变更模型、提供方、维度或编码格式后不沿用旧门槛。
# 数值由 backend/scripts/knowledge_check.py 的开发集比较给出；不是事实正确概率。
CALIBRATED_PROFILES: dict[str, float] = {
    # SiliconFlow Qwen/Qwen3-Embedding-8B / 4096 / travel-text-v1 / kb-title-heading-body-v1。
    # 2026-10-27：15 条合成开发查询选择，原保留集发现的标题误召回单独固化为回归。
    "d02d514f6788447cea62b291be0c09c584994419700109017f7eb916a7653c25": 0.6125,
}


def vector_threshold(settings, space: str) -> float | None:
    """显式配置必须提供相同指纹；未校准空间不凭正相似度放行语义独有结果。"""
    if settings.kb_vector_min_score is not None and settings.kb_profile_fingerprint == space:
        return settings.kb_vector_min_score
    return CALIBRATED_PROFILES.get(space)
