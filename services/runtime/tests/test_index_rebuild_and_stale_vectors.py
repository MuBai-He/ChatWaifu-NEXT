"""Tests for index rebuild orchestration, stale text vector searchability, and fences."""

# pyright: reportPrivateUsage=false
from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

import httpx2
import pytest
from chatwaifu_protocol.memory import MemoryRecord, PrivacyLevel
from chatwaifu_runtime.config.settings import Settings, StorageConfig
from chatwaifu_runtime.index_orchestration.contracts import (
    DomainRebuildState,
    OverallRebuildState,
)
from chatwaifu_runtime.index_orchestration.service import IndexRebuildService
from chatwaifu_runtime.persistence.database import Database
from chatwaifu_runtime.persistence.migrations import MIGRATIONS
from chatwaifu_runtime.persistence.sqlite_memory_repository import SQLiteMemoryRepository
from chatwaifu_runtime.persistence.sqlite_photo_memory import SQLitePhotoMemoryRepository
from chatwaifu_runtime.persistence.sqlite_photo_semantic import SQLitePhotoSemanticAdapter
from chatwaifu_runtime.persistence.sqlite_semantic_memory import SQLiteSemanticMemoryIndex
from chatwaifu_runtime.photo_memory.ports import (
    DocumentRepresentationKind,
    EmbeddingDescriptor,
    EmbeddingModality,
    PhotoEmbeddingInput,
)
from chatwaifu_runtime.photo_memory.semantic import PhotoSemanticService
from chatwaifu_runtime.providers.model_config import ModelConfigurationService, ModelRoleConfig

from services.runtime.tests.photo_support import seed_photo

_seed_photo = partial(seed_photo, caption="query", color=(255, 0, 0))


async def _seed_memory_record(
    test_db: Database,
    *,
    text: str = "Test memory",
    namespace: str = "character/default/user/local",
    state: str = "active",
) -> MemoryRecord:
    session_id = str(uuid4())
    turn_id = str(uuid4())
    event_id = str(uuid4())
    mem_id = uuid4()
    source_id = uuid4()
    now = datetime.now(UTC).isoformat()
    sc_json = json.dumps(
        {
            "provider_id": "test",
            "connection_id": str(uuid4()),
            "principal_scope": "local",
            "chat_type": "direct",
            "conversation_key": "k",
            "sender_key": "s",
        }
    )
    async with test_db.transaction() as conn:
        await conn.execute(
            """
            INSERT INTO sessions (
                session_id, character_id, state,
                conversation_state, revision, next_sequence,
                created_at, updated_at
            ) VALUES (?, 'default', 'ready', 'idle', 0, 1, ?, ?)
            """,
            (session_id, now, now),
        )
        await conn.execute(
            """
            INSERT INTO turns (
                turn_id, session_id, role, committed_text,
                created_at, source_context_json
            ) VALUES (?, ?, 'user', ?, ?, ?)
            """,
            (turn_id, session_id, text, now, sc_json),
        )
        await conn.execute(
            """
            INSERT INTO events (
                event_id, session_id, sequence, event_type, schema_version,
                occurred_at, source, payload_json, envelope_json
            ) VALUES (?, ?, 1, 'user.turn_committed', '1.0', ?, 'test', '{}', '{}')
            """,
            (event_id, session_id, now),
        )
        await conn.execute(
            """
            INSERT INTO memory_records(
                memory_id, namespace, kind, subject_id, predicate, value_json,
                text, normalized_text, search_terms, observed_at, valid_from,
                confidence, importance, sensitivity, state, pinned,
                created_at, updated_at
            ) VALUES (
                ?, ?, 'semantic.fact', 'user',
                'preference', 'null', ?,
                ?, ?, ?, ?,
                0.9, 0.8, 'private', ?, 0, ?, ?
            )
            """,
            (
                str(mem_id),
                namespace,
                text,
                text.lower(),
                text.lower(),
                now,
                now,
                state,
                now,
                now,
            ),
        )
        await conn.execute(
            """
            INSERT INTO memory_sources(
                source_id, memory_id, source_event_id, session_id, turn_id,
                source_kind, created_at
            ) VALUES (?, ?, ?, ?, ?, 'user_turn', ?)
            """,
            (str(source_id), str(mem_id), str(event_id), session_id, turn_id, now),
        )
    return MemoryRecord(
        memory_id=mem_id,
        namespace=namespace,
        kind="semantic.fact",
        subject_id="user",
        predicate="preference",
        value=None,
        text=text,
        source_event_ids=[UUID(event_id)],
        observed_at=datetime.fromisoformat(now),
        valid_from=datetime.fromisoformat(now),
        confidence=0.9,
        importance=0.8,
        sensitivity=PrivacyLevel.PRIVATE,
        state=state,  # type: ignore[arg-type]
        created_at=datetime.fromisoformat(now),
        updated_at=datetime.fromisoformat(now),
    )


@pytest.fixture
async def test_db(tmp_path: Path):
    db_path = tmp_path / "test_rebuild.db"
    storage = StorageConfig(database_path=db_path)
    db = Database(db_path, storage)
    await db.open()
    try:
        yield db
    finally:
        await db.close()


class FakeEmbeddingService:
    def __init__(
        self,
        vector_space_id: str = "space_a",
        dimension: int = 4,
        fingerprint: str = "fp_a",
        semantic_capability: bool = True,
    ) -> None:
        self.vector_space_id = vector_space_id
        self.dimension = dimension
        self.fingerprint = fingerprint
        self.semantic_capability = semantic_capability
        self.embed_calls: list[list[PhotoEmbeddingInput | str]] = []

    def describe(self) -> EmbeddingDescriptor:
        return EmbeddingDescriptor(
            supported_modalities=frozenset([EmbeddingModality.TEXT]),
            vector_space_id=self.vector_space_id,
            semantic_capability=self.semantic_capability,
            enabled=True,
            opaque_fingerprint=self.fingerprint,
        )

    def embedding_fingerprint(self) -> str:
        return self.fingerprint

    async def embed(self, inputs: Any) -> list[list[float]]:
        self.embed_calls.append(list(inputs))
        vectors: list[list[float]] = []
        for item in inputs:
            text = (item.text or "") if isinstance(item, PhotoEmbeddingInput) else str(item)
            val = float(len(text) % 10 + 1)
            vec = [val] * self.dimension
            norm = sum(x * x for x in vec) ** 0.5
            vectors.append([x / norm for x in vec])
        return vectors


@pytest.mark.asyncio
async def test_photo_recall_reuses_only_the_same_vector_space(test_db: Database) -> None:
    """Dimensions alone are insufficient. A compatible space can still be reused."""
    repo = SQLitePhotoMemoryRepository(test_db)
    adapter = SQLitePhotoSemanticAdapter(test_db)
    photo = await _seed_photo(test_db, repo, title="red roof", description="red roof house")

    # Old model generated a 4-dim vector in "space_old"
    old_vector = [0.5, 0.5, 0.5, 0.5]
    await adapter.upsert_embedding(
        "local",
        "ayachi_nene",
        photo.photo_id,
        photo.sha256,
        DocumentRepresentationKind.PHOTO_DESCRIPTION_V1.value,
        "space_old",
        "fp_old",
        1,
        old_vector,
    )

    # Now user switches embedding model to new model (also 4-dim, but "space_new")
    new_provider = FakeEmbeddingService(
        vector_space_id="space_new", dimension=4, fingerprint="fp_new"
    )
    service = PhotoSemanticService(adapter, cast(Any, new_provider))
    service.start()

    assert await service.search("local", "ayachi_nene", "red roof house") == ([], False)
    new_provider.vector_space_id = "space_old"
    matches, ambiguous = await service.search("local", "ayachi_nene", "red roof house")
    assert len(matches) == 1
    assert matches[0].photo_id == photo.photo_id
    assert matches[0].score >= 0.55
    assert ambiguous is False


@pytest.mark.asyncio
async def test_incompatible_dimensions_skipped_in_photo_search(test_db: Database) -> None:
    """Old model vectors with incompatible dimensions are skipped without crashing."""
    repo = SQLitePhotoMemoryRepository(test_db)
    adapter = SQLitePhotoSemanticAdapter(test_db)
    photo = await _seed_photo(test_db, repo)

    # Old model generated a 3-dim vector
    old_vector = [0.577, 0.577, 0.577]
    await adapter.upsert_embedding(
        "local",
        "ayachi_nene",
        photo.photo_id,
        photo.sha256,
        DocumentRepresentationKind.PHOTO_DESCRIPTION_V1.value,
        "space_old",
        "fp_old",
        1,
        old_vector,
    )

    # New model produces 4-dim vectors
    new_provider = FakeEmbeddingService(
        vector_space_id="space_old", dimension=4, fingerprint="fp_new"
    )
    service = PhotoSemanticService(adapter, cast(Any, new_provider))
    service.start()

    # Query has 4 dimensions; 3-dim stored vector must be skipped!
    matches, _ = await service.search("local", "ayachi_nene", "red roof")
    assert len(matches) == 0


@pytest.mark.asyncio
async def test_memory_recall_reuses_only_the_active_model_fingerprint(test_db: Database) -> None:
    """An old vector is reusable after switching back, never across incompatible spaces."""
    provider = FakeEmbeddingService(vector_space_id="space_old", dimension=4, fingerprint="fp_old")
    mem_index = SQLiteSemanticMemoryIndex(test_db, cast(Any, provider))

    # Save memory record under old model
    rec = await _seed_memory_record(test_db, text="I love matcha latte")
    await mem_index.upsert(rec)

    # Switch provider to fp_new (same 4-dim)
    provider.fingerprint = "fp_new"
    provider.vector_space_id = "space_new"

    assert await mem_index.search("matcha latte", [rec.namespace], limit=5) == []
    provider.fingerprint = "fp_old"
    provider.vector_space_id = "space_old"
    results = await mem_index.search("matcha latte", [rec.namespace], limit=5)
    assert len(results) == 1
    assert results[0].memory_id == rec.memory_id
    assert results[0].score > 0.0


@pytest.mark.asyncio
async def test_incompatible_dimension_skipped_in_memory_search(test_db: Database) -> None:
    """Structured memory skips vectors of mismatched dimensions."""
    provider = FakeEmbeddingService(vector_space_id="space_old", dimension=3, fingerprint="fp_old")
    mem_index = SQLiteSemanticMemoryIndex(test_db, cast(Any, provider))

    rec = await _seed_memory_record(test_db, text="Likes cats")
    await mem_index.upsert(rec)

    # Switch provider to 5-dim
    provider.dimension = 5  # The dimension guard also applies within one space.

    results = await mem_index.search("cats", [rec.namespace], limit=5)
    assert len(results) == 0


@pytest.mark.asyncio
async def test_index_rebuild_singleflight_and_both_domains(test_db: Database) -> None:
    """Manual rebuild orchestrates both memory and photo domains in singleflight."""
    repo = SQLitePhotoMemoryRepository(test_db)
    adapter = SQLitePhotoSemanticAdapter(test_db)
    mem_repo = SQLiteMemoryRepository(test_db)
    provider = FakeEmbeddingService(
        vector_space_id="space_active", dimension=4, fingerprint="fp_active"
    )
    mem_index = SQLiteSemanticMemoryIndex(test_db, cast(Any, provider))
    photo_sem = PhotoSemanticService(adapter, cast(Any, provider))

    # Seed 2 memory records and 1 photo
    await _seed_memory_record(test_db, text="Coffee lover")
    await _seed_memory_record(test_db, text="Tea lover")
    await _seed_photo(test_db, repo)

    orchestrator = IndexRebuildService(
        cast(Any, provider),
        mem_repo,
        mem_index,
        repo,
        photo_sem,
        adapter,
    )

    # Start rebuild
    status = await orchestrator.start_rebuild()
    assert status.state == OverallRebuildState.RUNNING

    # Calling start_rebuild again while running returns same status (singleflight!)
    status_dup = await orchestrator.start_rebuild()
    assert status_dup.job_id == status.job_id

    # Wait for completion
    for _ in range(50):
        await asyncio.sleep(0.05)
        current = orchestrator.get_status()
        if current.state in (OverallRebuildState.COMPLETED, OverallRebuildState.FAILED):
            break

    final_status = orchestrator.get_status()
    assert final_status.state == OverallRebuildState.COMPLETED
    assert final_status.domains["memory"].state == DomainRebuildState.COMPLETED
    assert final_status.domains["memory"].indexed_count >= 1
    assert final_status.domains["memory"].failed_count == 0
    assert final_status.domains["photo"].state == DomainRebuildState.COMPLETED
    assert final_status.domains["photo"].indexed_count == 1
    assert final_status.domains["photo"].failed_count == 0


@pytest.mark.asyncio
async def test_deleted_records_not_resurrected_during_rebuild(test_db: Database) -> None:
    """Records or photos deleted during rebuild cannot be resurrected in projection."""
    repo = SQLitePhotoMemoryRepository(test_db)
    adapter = SQLitePhotoSemanticAdapter(test_db)
    mem_repo = SQLiteMemoryRepository(test_db)

    # Provider delays embedding to simulate slow network call
    class SlowEmbeddingProvider(FakeEmbeddingService):
        async def embed(self, inputs: Any) -> list[list[float]]:
            await asyncio.sleep(0.1)
            return await super().embed(inputs)

    provider = SlowEmbeddingProvider(
        vector_space_id="space_active", dimension=4, fingerprint="fp_active"
    )
    mem_index = SQLiteSemanticMemoryIndex(test_db, cast(Any, provider))
    photo_sem = PhotoSemanticService(adapter, cast(Any, provider))

    photo = await _seed_photo(test_db, repo)
    mem_rec = await _seed_memory_record(test_db, text="Delete me")
    mem_id = mem_rec.memory_id

    orchestrator = IndexRebuildService(
        cast(Any, provider),
        mem_repo,
        mem_index,
        repo,
        photo_sem,
        adapter,
    )

    # Start rebuild task
    await orchestrator.start_rebuild()

    # Immediately delete both memory record and photo before slow embedding finishes
    async with test_db.transaction() as conn:
        await conn.execute(
            "UPDATE memory_records SET state = 'tombstoned' WHERE memory_id = ?",
            (str(mem_id),),
        )
        await conn.execute("DELETE FROM photo_assets WHERE photo_id = ?", (str(photo.photo_id),))

    # Wait for completion
    for _ in range(50):
        await asyncio.sleep(0.05)
        current = orchestrator.get_status()
        if current.state in (OverallRebuildState.COMPLETED, OverallRebuildState.FAILED):
            break

    # Verify no embeddings exist for the deleted photo or tombstoned memory
    photo_embeddings = await adapter.list_embeddings(
        "local", "ayachi_nene", DocumentRepresentationKind.PHOTO_DESCRIPTION_V1.value
    )
    assert not any(p_id == photo.photo_id for p_id, _ in photo_embeddings)

    async with test_db.transaction() as conn:
        cursor = await conn.execute(
            "SELECT * FROM memory_embeddings WHERE memory_id = ?", (str(mem_id),)
        )
        rows = list(await cursor.fetchall())
        assert len(rows) == 0


@pytest.mark.asyncio
async def test_model_route_change_cancels_running_rebuild_safely(test_db: Database) -> None:
    """Changing embedding model route during rebuild cancels old job safely."""
    repo = SQLitePhotoMemoryRepository(test_db)
    adapter = SQLitePhotoSemanticAdapter(test_db)
    mem_repo = SQLiteMemoryRepository(test_db)

    class HangingEmbeddingProvider(FakeEmbeddingService):
        async def embed(self, inputs: Any) -> list[list[float]]:
            await asyncio.sleep(10.0)
            return await super().embed(inputs)

    provider = HangingEmbeddingProvider(
        vector_space_id="space_initial", dimension=4, fingerprint="fp_initial"
    )
    mem_index = SQLiteSemanticMemoryIndex(test_db, cast(Any, provider))
    photo_sem = PhotoSemanticService(adapter, cast(Any, provider))

    await _seed_photo(test_db, repo)
    orchestrator = IndexRebuildService(
        cast(Any, provider),
        mem_repo,
        mem_index,
        repo,
        photo_sem,
        adapter,
    )

    await orchestrator.start_rebuild()
    assert orchestrator.get_status().state == OverallRebuildState.RUNNING

    # User changes model route
    provider.fingerprint = "fp_switched"
    provider.vector_space_id = "space_switched"
    orchestrator.on_model_route_change()

    assert orchestrator.get_status().state == OverallRebuildState.CANCELLED


@pytest.mark.asyncio
async def test_manual_rebuild_visits_more_than_management_page_and_reports_progress(
    test_db: Database,
) -> None:
    repo = SQLitePhotoMemoryRepository(test_db)
    adapter = SQLitePhotoSemanticAdapter(test_db)
    mem_repo = SQLiteMemoryRepository(test_db)
    provider = FakeEmbeddingService()
    for i in range(505):
        await _seed_memory_record(test_db, text=f"pagination record {i}")
    original = provider.embed
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def embed(inputs: Any) -> list[list[float]]:
        nonlocal calls
        calls += 1
        if calls == 501:
            entered.set()
            await release.wait()
        return await original(inputs)

    provider.embed = embed
    service = IndexRebuildService(
        cast(Any, provider),
        mem_repo,
        SQLiteSemanticMemoryIndex(test_db, cast(Any, provider)),
        repo,
        PhotoSemanticService(adapter, cast(Any, provider)),
        adapter,
    )
    try:
        await service.start_rebuild()
        # Reaching item 501 includes 500 real SQLite commits. This bounds a
        # deadlock, rather than imposing a ten-second batch performance SLA.
        await asyncio.wait_for(entered.wait(), 60)
        progress = service.get_status().domains["memory"]
        assert progress.total_count == 505
        assert progress.indexed_count == 500
        release.set()
        task = service._active_task
        assert task is not None
        await asyncio.wait_for(task, 15)
        assert service.get_status().state == OverallRebuildState.COMPLETED
        assert service.get_status().domains["memory"].indexed_count == 505
        assert len(await test_db.fetchall("SELECT * FROM memory_embeddings")) == 505
        assert service.get_status().to_dict()["schema_version"] == "1.0"
    finally:
        release.set()
        await service.stop()


@pytest.mark.asyncio
async def test_memory_commit_rechecks_route_after_waiting_for_database(test_db: Database) -> None:
    record = await _seed_memory_record(test_db)
    provider = FakeEmbeddingService(fingerprint="old")
    index = SQLiteSemanticMemoryIndex(test_db, cast(Any, provider))
    entered, release, returning = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original = provider.embed

    async def embed(inputs: Any) -> list[list[float]]:
        result = await original(inputs)
        entered.set()
        await release.wait()
        returning.set()
        return result

    provider.embed = embed
    task = asyncio.create_task(index.upsert(record))
    await asyncio.wait_for(entered.wait(), 1)
    async with test_db.transaction():
        release.set()
        await asyncio.wait_for(returning.wait(), 1)
        provider.fingerprint = "new"
    await task
    assert not await test_db.fetchall("SELECT * FROM memory_embeddings")


async def test_rebuild_retains_both_spaces_until_content_or_eligibility_changes(
    test_db: Database,
) -> None:
    repo = SQLitePhotoMemoryRepository(test_db)
    photo = await _seed_photo(test_db, repo)
    rec = await _seed_memory_record(test_db)
    provider = FakeEmbeddingService()
    adapter = SQLitePhotoSemanticAdapter(test_db)
    memory = SQLiteSemanticMemoryIndex(test_db, cast(Any, provider))
    photos = PhotoSemanticService(adapter, cast(Any, provider))
    service = IndexRebuildService(
        cast(Any, provider), SQLiteMemoryRepository(test_db), memory, repo, photos, adapter
    )

    async def rebuild(space: str) -> int:
        provider.vector_space_id = "space_" + space
        provider.fingerprint = "fp_" + space
        provider.embed_calls.clear()
        await service.start_rebuild()
        assert service._active_task is not None
        await asyncio.wait_for(service._active_task, 5)
        assert service.get_status().state == OverallRebuildState.COMPLETED
        return len(provider.embed_calls)

    assert await rebuild("a") == 2
    assert await rebuild("b") == 2
    assert await rebuild("a") == 0
    assert len(await test_db.fetchall("SELECT * FROM photo_embeddings")) == 2
    assert len(await test_db.fetchall("SELECT * FROM memory_embeddings")) == 2
    await test_db.execute("UPDATE memory_records SET pinned=1")
    assert await rebuild("a") == 0
    await test_db.execute("UPDATE memory_records SET text='corrected'")
    await test_db.execute("UPDATE photo_assets SET caption='corrected'")
    assert not await memory.search("old", [rec.namespace], 2)
    assert await photos.search("local", "ayachi_nene", "old") == ([], False)
    # A caller holding the pre-correction snapshot cannot send or restore it.
    await memory.upsert(rec)
    assert not await photos.ensure_current(
        "local", "ayachi_nene", photo, provider.describe(), photos.route_generation
    )
    assert not provider.embed_calls
    assert await rebuild("a") == 2
    assert await rebuild("b") == 2
    await test_db.execute("UPDATE memory_records SET sensitivity='sensitive'")
    await repo.delete("local", "ayachi_nene", photo.photo_id)
    assert await rebuild("a") == 0
    assert not await test_db.fetchall("SELECT * FROM photo_embeddings")
    assert not await test_db.fetchall("SELECT * FROM memory_embeddings")


async def test_inflight_memory_query_and_photo_write_recheck_snapshots(test_db: Database) -> None:
    provider = FakeEmbeddingService()
    memory = SQLiteSemanticMemoryIndex(test_db, cast(Any, provider))
    rec = await _seed_memory_record(test_db)
    await memory.upsert(rec)
    repo = SQLitePhotoMemoryRepository(test_db)
    photo = await _seed_photo(test_db, repo)
    photos = PhotoSemanticService(SQLitePhotoSemanticAdapter(test_db), cast(Any, provider))
    original = provider.embed

    async def embed(inputs: Any) -> list[list[float]]:
        result = await original(inputs)
        if isinstance(inputs[0], str):
            provider.fingerprint = "changed"
        else:
            await test_db.execute("UPDATE photo_assets SET description='edited'")
        return result

    provider.embed = embed
    assert not await memory.search("find", [rec.namespace], 5)
    assert not await photos.ensure_current(
        "local", "ayachi_nene", photo, provider.describe(), photos.route_generation
    )
    assert not await test_db.fetchall("SELECT * FROM photo_embeddings")


async def test_remote_embedding_reorders_only_a_complete_valid_permutation(
    test_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    models = ModelConfigurationService(test_db, Settings(config_dir=tmp_path))
    await models.start()
    route = ModelRoleConfig(
        role="embedding",
        provider="openai_compatible",
        model="model-a",
        base_url="https://example.invalid",
        updated_at=datetime.now(UTC),
    )
    await models.update(route)
    first = {"index": 0, "embedding": [1.0, 0.0]}
    second = {"index": 1, "embedding": [0.0, 1.0]}
    data: list[object] = [second, first]

    async def post(client: httpx2.AsyncClient, url: str, **kwargs: object) -> httpx2.Response:
        return httpx2.Response(200, request=httpx2.Request("POST", url), json={"data": data})

    monkeypatch.setattr(httpx2.AsyncClient, "post", post)
    assert await models.embed(["one", "two"]) == [[1.0, 0.0], [0.0, 1.0]]
    for invalid in (
        [first],
        [first, second, 3],
        [first, None],
        [first, {"embedding": [0, 1]}],
        *([first, {**second, "index": index}] for index in (0, -1, True, 2, "1", 1.0)),
        *([first, {**second, "embedding": value}] for value in ([1], [0, 0], [1, False])),
    ):
        data = list(invalid)
        with pytest.raises(RuntimeError):
            await models.embed(["one", "two"])

    async def change_route(
        client: httpx2.AsyncClient, url: str, **kwargs: object
    ) -> httpx2.Response:
        await models.update(route.model_copy(update={"model": "model-b"}))
        await models.update(route)
        return httpx2.Response(
            200, request=httpx2.Request("POST", url), json={"data": [first, second]}
        )

    monkeypatch.setattr(httpx2.AsyncClient, "post", change_route)
    with pytest.raises(RuntimeError, match="embedding_route_changed"):
        await models.embed(["one", "two"])


async def test_existing_photo_projection_survives_schema_upgrade(tmp_path: Path) -> None:
    path = tmp_path / "legacy.db"
    db = Database(path, StorageConfig(), migrations=[m for m in MIGRATIONS if m[0] <= 52])
    await db.open()
    try:
        photo = await _seed_photo(db, SQLitePhotoMemoryRepository(db))
        await db.execute(
            "INSERT INTO photo_embeddings VALUES(?, 'photo_description_v1', 'local', "
            "'ayachi_nene', 'space_a', 'fp_a', 7, '[0.5,0.5,0.5,0.5]', '2026-01-01')",
            (str(photo.photo_id),),
        )
    finally:
        await db.close()
    db = Database(path, StorageConfig())
    await db.open()
    try:
        assert not await db.fetchall("PRAGMA foreign_key_check")
        adapter = SQLitePhotoSemanticAdapter(db)
        provider = FakeEmbeddingService()
        service = PhotoSemanticService(adapter, cast(Any, provider))
        assert await service.sync_epoch() == 8
        assert await service.ensure_current(
            "local", "ayachi_nene", photo, provider.describe(), service.route_generation
        )
        assert not provider.embed_calls
    finally:
        await db.close()
