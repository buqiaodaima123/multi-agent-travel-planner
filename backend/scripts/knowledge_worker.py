"""独立知识索引 worker：默认轮询；--once 处理当前就绪任务后退出。"""

from __future__ import annotations

import argparse
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import Settings
from app.retrieval.indexing import IndexWorker
from app.retrieval.repository import KnowledgeRepository
from app.storage.db import Database


def main() -> int:
    """仅此命令启动后台索引；不自动切换离线模式，也不输出文档正文。"""
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="执行持久化知识库索引任务")
    parser.add_argument("--once", action="store_true", help="处理当前就绪任务后退出；延迟重试保留在队列")
    parser.add_argument("--retry-failed", action="store_true", help="显式重试当前空间已失败任务，修正配置后使用")
    parser.add_argument("--rebuild", action="store_true", help="显式重建当前空间，清理该空间向量并重置现有任务")
    args = parser.parse_args()
    try:
        settings = Settings()
        repo = KnowledgeRepository(Database(settings.database_url or settings.resolve_database_path(), schema=settings.database_schema))
        worker = IndexWorker(repo, settings)
    except Exception as exc:
        print(f"worker 未启动：{type(exc).__name__}；请检查 Embedding 配置。")
        return 2
    if args.retry_failed or args.rebuild:
        with repo.transaction() as conn:
            if args.rebuild:
                conn.execute("DELETE FROM kb_vectors WHERE embedding_fingerprint=?", (worker.space,))
            conn.execute("UPDATE kb_jobs SET status='pending',attempts=0,next_attempt_at=?,error_code=NULL,lease_token=NULL,lease_until=NULL WHERE "
                         + ("status IN ('failed','succeeded','running','pending')" if args.rebuild else "status='failed'")
                         + " AND dedup_key LIKE ?", (worker.queue.clock().isoformat(), "%:" + worker.space))
    print(f"索引空间：{worker.space}；离线模式：{settings.offline_demo}", flush=True)
    try:
        while True:
            result = worker.step()
            if result:
                print(f"{result.job_id}: {result.status}，新编码 {result.encoded_chunks}，复用 {result.reused_chunks}，错误 {result.error_code or '-'}", flush=True)
            elif args.once:
                counts = worker.queue.status_counts(worker.space)
                print(f"当前空间任务状态：{counts}", flush=True)
                return 1 if counts.get("failed") else 2 if counts.get("pending") or counts.get("running") else 0
            else:
                time.sleep(2)
    except KeyboardInterrupt:
        print("worker 已停止；未完成任务保留，租约到期后可恢复。")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
