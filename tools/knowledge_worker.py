"""One locked graph worker, with explicit bounded concurrency across independent rooms."""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import os
import signal
from contextlib import AsyncExitStack
from pathlib import Path
from uuid import uuid4

from chatwaifu_runtime.config.settings import load_settings
from chatwaifu_runtime.knowledge.indexer import KnowledgeIndexer
from chatwaifu_runtime.persistence.database import Database
from chatwaifu_runtime.persistence.sqlite_harness_metrics import SQLiteHarnessMetricsRepository
from chatwaifu_runtime.persistence.sqlite_knowledge import SQLiteKnowledgeRepository
from chatwaifu_runtime.persistence.sqlite_knowledge_graph import SQLiteKnowledgeGraph
from chatwaifu_runtime.providers.admission import ModelAdmission, work_class
from chatwaifu_runtime.providers.metering import ModelTrace, model_scope
from chatwaifu_runtime.providers.model_config import ModelConfigurationService
from dotenv import dotenv_values


class _WorkerConfigurationChanged(Exception):
    """Drain this invocation instead of switching providers during an episode."""


async def run(
    config: Path,
    environment: Path,
    rebuild_index: bool = False,
    *,
    concurrency: int | None = None,
    reuse_vectors: bool = False,
) -> None:
    settings = load_settings(config, environment)
    if settings.knowledge.local_only:
        print("knowledge_local_only: graph queue preserved", flush=True)
        return
    if not settings.knowledge.enabled or settings.knowledge.neo4j_password is None:
        raise RuntimeError("knowledge_worker_not_configured")
    if reuse_vectors and not rebuild_index:
        raise ValueError("reuse_vectors_requires_rebuild")
    if concurrency is None:
        legacy = os.environ.get("CW2_KNOWLEDGE_CONCURRENCY") or dotenv_values(environment).get(
            "CW2_KNOWLEDGE_CONCURRENCY"
        )
        if legacy and legacy != "1" and not rebuild_index:
            print("knowledge_concurrency_requires_explicit_flag: graph queue preserved", flush=True)
            return
        concurrency = 1
    if not 1 <= concurrency <= 3 or (rebuild_index and concurrency != 1):
        raise ValueError("invalid_knowledge_concurrency")

    # The optional graph SDK must never be started in local-only mode.
    from chatwaifu_runtime.knowledge.adapters.graphiti_index import GraphitiIndex

    async with AsyncExitStack() as stack:
        db = Database(settings.database_path, settings.storage)
        await db.open()
        stack.push_async_callback(db.close)
        models = ModelConfigurationService(db, settings)
        await models.start()
        models.admission = ModelAdmission(background_slots=concurrency)
        models.usage_observer = SQLiteHarnessMetricsRepository(db).record_usage
        sources = SQLiteKnowledgeRepository(db)
        graph = SQLiteKnowledgeGraph(
            db,
            sources,
            history_limit=settings.knowledge.history_daily_limit,
            history_enabled=settings.knowledge.history_enabled,
        )
        index = GraphitiIndex(
            settings.knowledge.neo4j_uri,
            settings.knowledge.neo4j_user,
            settings.knowledge.neo4j_password.get_secret_value(),
            models,
            source_allowed=sources.may_disclose,
        )
        stack.push_async_callback(index.close)
        current = asyncio.current_task()
        assert current is not None
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, current.cancel)
            stack.callback(loop.remove_signal_handler, sig)

        if rebuild_index:
            from chatwaifu_runtime.knowledge.rebuild import rebuild

            if reuse_vectors:
                await index.prepare_reuse(await graph.rebuild_groups())
            work_class.set("historical")
            with model_scope(ModelTrace(owner="local", job_id=str(uuid4()))):
                print(json.dumps(await rebuild(graph, index)))
            return

        await index.start()
        initial = models.get("embedding"), models.get("memory_extraction")
        reload_lock = asyncio.Lock()

        async def consume() -> None:
            worker = KnowledgeIndexer(graph, index)
            while True:
                async with reload_lock:
                    if load_settings(config, environment).knowledge != settings.knowledge:
                        raise _WorkerConfigurationChanged
                    await models.reload()
                    if (models.get("embedding"), models.get("memory_extraction")) != initial:
                        raise _WorkerConfigurationChanged
                if not await worker.run_once():
                    await asyncio.sleep(5)  # Idle queue poll, including shared provider cooldown.

        try:
            async with asyncio.TaskGroup() as group:
                for _ in range(concurrency):
                    group.create_task(consume())
        except* _WorkerConfigurationChanged:
            print("knowledge_config_changed: graph queue preserved", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--env", type=Path, required=True)
    parser.add_argument("--rebuild", action="store_true")
    parser.add_argument("--reuse-vectors", action="store_true")
    parser.add_argument("--concurrency", type=int, choices=range(1, 4))
    args = parser.parse_args()
    if args.reuse_vectors and not args.rebuild:
        parser.error("--reuse-vectors requires --rebuild")
    if args.rebuild and args.concurrency not in (None, 1):
        parser.error("--rebuild is single-worker only")
    lock_path = args.config.parent / "knowledge-worker.lock"
    with lock_path.open("a") as lock:
        lock_path.chmod(0o600)
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            asyncio.run(
                run(
                    args.config,
                    args.env,
                    args.rebuild,
                    concurrency=args.concurrency,
                    reuse_vectors=args.reuse_vectors,
                )
            )
        except asyncio.CancelledError:
            pass


if __name__ == "__main__":
    main()
