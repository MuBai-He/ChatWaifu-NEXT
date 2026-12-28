"""SQLite-backed semantic projection using a separately routed embedding model."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime
from uuid import UUID

from chatwaifu_protocol.memory import MemoryRecord

from chatwaifu_runtime.embedding_vectors import (
    cosine_similarity,
    parse_embedding_vector,
    validate_embedding_vector,
)
from chatwaifu_runtime.memory.ports import ScoredMemoryReference, SemanticMemoryIndex
from chatwaifu_runtime.persistence.database import Database
from chatwaifu_runtime.photo_memory.ports import EmbeddingDescriptor
from chatwaifu_runtime.providers.model_config import ModelConfigurationService


class SQLiteSemanticMemoryIndex(SemanticMemoryIndex):
    def __init__(self, database: Database, models: ModelConfigurationService) -> None:
        self._database = database
        self._models = models

    async def upsert(self, record: MemoryRecord) -> None:
        await self.ensure_current(record, self._models.describe())

    async def ensure_current(self, record: MemoryRecord, descriptor: EmbeddingDescriptor) -> bool:
        """Check eligibility before encoding and again inside the committing transaction."""
        if not descriptor.enabled or record.state != "active" or record.sensitivity == "sensitive":
            return False
        row = await self._database.fetchone(
            """
            SELECT e.vector_json FROM memory_records m
            LEFT JOIN memory_embeddings e
              ON e.memory_id = m.memory_id AND e.model_fingerprint = ?
            WHERE m.memory_id = ? AND m.namespace = ? AND m.text = ?
              AND m.state = 'active' AND m.sensitivity != 'sensitive'
            """,
            (descriptor.opaque_fingerprint, str(record.memory_id), record.namespace, record.text),
        )
        if row is None or self._models.describe() != descriptor:
            return False
        # Content mutations invalidate all spaces atomically. Metadata-only edits may reuse.
        if row["vector_json"] is not None and _decode_vector(row["vector_json"]) is not None:
            return True
        vectors = await self._models.embed([record.text])
        if len(vectors) != 1 or not validate_embedding_vector(vectors[0]):
            raise ValueError("invalid_memory_embedding")
        return await self.upsert_active_record(record, vectors[0], descriptor=descriptor)

    async def delete(self, memory_id: UUID) -> None:
        async with self._database.transaction() as connection:
            await connection.execute(
                "DELETE FROM memory_embeddings WHERE memory_id = ?", (str(memory_id),)
            )

    async def upsert_active_record(
        self,
        record: MemoryRecord,
        vector: list[float],
        *,
        expected_fingerprint: str | None = None,
        descriptor: EmbeddingDescriptor | None = None,
    ) -> bool:
        descriptor = descriptor or self._models.describe()
        if not descriptor.enabled or (
            expected_fingerprint is not None
            and descriptor.opaque_fingerprint != expected_fingerprint
        ):
            return False
        now = datetime.now(UTC).isoformat()
        async with self._database.transaction() as connection:
            if self._models.describe() != descriptor:
                return False
            cursor = await connection.execute(
                """
                INSERT INTO memory_embeddings(memory_id, model_fingerprint, vector_json, updated_at)
                SELECT m.memory_id, ?, ?, ?
                FROM memory_records m
                WHERE m.memory_id = ? AND m.state = 'active' AND m.text = ?
                  AND m.namespace = ? AND m.sensitivity != 'sensitive'
                ON CONFLICT(memory_id, model_fingerprint) DO UPDATE SET
                    vector_json=excluded.vector_json, updated_at=excluded.updated_at
                """,
                (
                    descriptor.opaque_fingerprint,
                    json.dumps(vector, separators=(",", ":")),
                    now,
                    str(record.memory_id),
                    record.text,
                    record.namespace,
                ),
            )
            inserted = cursor.rowcount > 0
            await cursor.close()
            return inserted

    async def search(
        self, query: str, namespaces: Sequence[str], limit: int
    ) -> list[ScoredMemoryReference]:
        # The offline hash projection has no semantic distance guarantee.
        descriptor = self._models.describe()
        if not namespaces or not descriptor.enabled or not descriptor.semantic_capability:
            return []
        placeholders = ",".join("?" for _ in namespaces)
        eligible = f"""
            FROM memory_embeddings AS e
            JOIN memory_records AS m ON m.memory_id = e.memory_id
            WHERE e.model_fingerprint = ? AND m.state = 'active'
              AND m.sensitivity != 'sensitive'
              AND m.namespace IN ({placeholders})
        """
        params = (descriptor.opaque_fingerprint, *namespaces)
        # A cold space has no candidates. Do not send a query or backfill on a miss.
        if await self._database.fetchone("SELECT 1 " + eligible + " LIMIT 1", params) is None:
            return []
        if self._models.describe() != descriptor:
            return []
        vectors = await self._models.embed([query])
        if (
            len(vectors) != 1
            or self._models.describe() != descriptor
            or not validate_embedding_vector(vectors[0])
        ):
            return []
        query_vector = vectors[0]
        rows = await self._database.fetchall(
            "SELECT e.memory_id, e.vector_json " + eligible, params
        )
        if self._models.describe() != descriptor:
            return []

        # The projection key is (memory_id, model_fingerprint). A different
        # model with the same dimension need not use the same coordinates.
        scored: list[ScoredMemoryReference] = []
        for row in rows:
            parsed = _decode_vector(row["vector_json"], len(query_vector))
            if parsed is None:
                continue
            sim = cosine_similarity(query_vector, parsed)
            if sim <= 0:
                continue
            scored.append(
                ScoredMemoryReference(
                    memory_id=UUID(str(row["memory_id"])),
                    score=min(1.0, sim),
                )
            )
        return sorted(scored, key=lambda item: item.score, reverse=True)[:limit]


def _decode_vector(raw: str, dimension: int | None = None) -> list[float] | None:
    try:
        value: object = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return parse_embedding_vector(value, dimension)
