"""知识库向量空间、正文编码与 float32 持久化格式，不保存业务缓存。"""

from __future__ import annotations

from dataclasses import asdict
from hashlib import sha256
import json
import struct

from app.config import Settings
from app.retrieval.embeddings import Embedder, EmbeddingContractError, EmbeddingSpec, validate_vector

ENCODING_VERSION = "kb-title-heading-body-v1"


def make_embedder(settings: Settings) -> Embedder:
    """真实模式使用现有提供方，只有明确的离线或 hashing 配置采用哈希编码。"""
    if settings.effective_embedding_provider == "hashing":
        from app.memory.vector import HashingEmbedder
        return HashingEmbedder(settings.memory_vector_dim)
    from app.retrieval.embedding_provider import SiliconFlowEmbedder
    return SiliconFlowEmbedder(settings)


def fingerprint(spec: EmbeddingSpec) -> str:
    """包含提供方、模型、维度、索引版本及编码格式；密钥不参与也不出现在标识中。"""
    value = {**asdict(spec), "encoding": ENCODING_VERSION}
    return sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def body_text(chunk: dict) -> str:
    """编码标题和章节以补全语义；索引仍引用原文片段，前缀不改变原文字符位置。"""
    headings = chunk.get("heading_path_json", "[]")
    if isinstance(headings, str):
        headings = json.loads(headings)
    return "\n".join([chunk["title"], " / ".join(headings), chunk["text"]])


def pack_vector(vector, dimension: int) -> bytes:
    """以小端 float32 存储；转换溢出或精度转换后的非法值都明确拒绝。"""
    values = validate_vector(vector, dimension)
    try:
        data = struct.pack(f"<{dimension}f", *values)
    except (OverflowError, struct.error) as exc:
        raise EmbeddingContractError("向量不能编码为 float32") from exc
    unpack_vector(data, dimension)
    return data


def unpack_vector(data: bytes, dimension: int) -> tuple[float, ...]:
    """长度、有限值和非零方向必须有效，不补零、不截断损坏的数据库向量。"""
    if len(data) != dimension * 4:
        raise EmbeddingContractError("持久化向量长度与维度不匹配")
    vector = validate_vector(struct.unpack(f"<{dimension}f", data), dimension)
    if not any(vector):
        raise EmbeddingContractError("持久化向量没有有效方向")
    return vector
