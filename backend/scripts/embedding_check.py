"""阶段 4.1 实网冒烟验收：仅发送合成旅行文本，不读取数据库，不生成报告文件。

项目根目录执行：.venv/Scripts/python.exe backend/scripts/embedding_check.py
需先配置 EMBEDDING_API_KEY，关闭离线演示；运行会调用真实模型并产生提供方用量。
这是一组小型同义/跨语言检索验收，不代替完整 RAG 评测或误召回阈值标定。
"""

from __future__ import annotations

import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.config import Settings
from app.domain.models import PreferenceMemory
from app.memory.contracts import MemoryQuery
from app.memory.ranking import Ranker, RankingWeights
from app.memory.retrieval import retrieve
from app.memory.vector import VectorCache
from app.retrieval.embedding_provider import SiliconFlowEmbedder


# 全部使用普通偏好和无任务属性映射的 custom key，不让结构化规则代替语义检索。
DOCUMENTS = (
    ("pace", "每天只安排一两个地方，中途多留休息时间"),
    ("food", "用餐选择纯植物食材，不要肉类和鱼虾"),
    ("culture", "喜欢参观历史文物展览，了解当地古代文明"),
    ("hotel", "住宿希望远离喧闹街区，晚上安静好睡觉"),
    ("rail", "城市之间优先选择铁路，不喜欢坐飞机"),
)
CASES = (
    ("pace", "行程别排得太满，想悠闲地逛"),
    ("food", "吃素有哪些适合我的餐馆"),
    ("culture", "I enjoy museums and ancient artifacts."),
    ("hotel", "I need a quiet place to sleep away from nightlife."),
    ("rail", "I prefer trains over air travel."),
)


def run_checks(settings: Settings) -> int:
    """通过生产检索代码验证排名；任一降级或错误排名都失败，不伪报联网成功。"""
    if settings.effective_embedding_provider != "siliconflow" or not settings.memory_vector_enabled:
        print("未执行：请设置 TRAVEL_OFFLINE_DEMO=0、TRAVEL_EMBEDDING_PROVIDER=siliconflow、TRAVEL_MEMORY_VECTOR_ENABLED=1。")
        return 2
    if not settings.embedding_configured:
        print("未执行：请在本地 .env 中填写 EMBEDDING_API_KEY（或 SILICONFLOW_API_KEY）。")
        return 2
    records = [PreferenceMemory(id=ref, key="custom", value=text, status="confirmed") for ref, text in DOCUMENTS]
    vectors = VectorCache(embedder=SiliconFlowEmbedder(settings), max_entries=settings.memory_vector_cache_entries)
    # 向量单独排序，避免 BM25 碰巧命中掩盖模型错误；再校验生产混合排序。
    semantic_ranker = Ranker(weights=RankingWeights(structured=0, keyword=0, vector=1))
    production_ranker = Ranker.from_settings(settings)
    passed = 0
    for expected, text in CASES:
        query = MemoryQuery(text=text, top_k=1)
        semantic = retrieve(records, query, ranker=semantic_ranker, vectors=vectors)
        if semantic.diagnostics.vector_status != "ok":
            print(f"失败：{expected}，向量通道 {semantic.diagnostics.vector_status} / {semantic.diagnostics.vector_error}")
            return 1  # 已知服务故障立即停止，避免继续产生无效请求。
        mixed = retrieve(records, query, ranker=production_ranker, vectors=vectors)
        pure_hit = semantic.preferences[0].memory_id if semantic.preferences else None
        mixed_hit = mixed.preferences[0].memory_id if mixed.preferences else None
        ok = pure_hit == mixed_hit == expected and mixed.diagnostics.vector_status == "ok"
        passed += int(ok)
        print(f"{'通过' if ok else '失败'}：{expected}，语义首位={pure_hit}，混合首位={mixed_hit}")
    print(f"实网合成检索验收：{passed}/{len(CASES)}；未读取或修改用户记忆。")
    return 0 if passed == len(CASES) else 1


def main() -> int:
    """独立命令显式调用外部服务；配置错误只报告类别，避免回显敏感配置。"""
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    try:
        settings = Settings()
    except ValueError:
        print("配置无效：请检查 Embedding 的维度、批量大小和超时等环境变量。")
        return 2
    return run_checks(settings)


if __name__ == "__main__":
    raise SystemExit(main())
