"""SQLite projection adapter for structured memory records."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from datetime import datetime
from typing import cast
from uuid import UUID

import aiosqlite
from chatwaifu_protocol.memory import (
    MemoryChannelAttribution,
    MemoryProposal,
    MemoryRecord,
    MemorySource,
)

from chatwaifu_runtime.memory.repository import (
    MemoryEventEvidence,
    MemoryRepository,
    MemorySearchHit,
    PrecedingAssistantEvidence,
    PresentedAssistantEventType,
    ProjectionOutcome,
)
from chatwaifu_runtime.persistence.database import Database
from chatwaifu_runtime.sessions.identity import TrustedConversationIdentity

_RECORD_SELECT = (
    "\nSELECT record.*,\n       COALESCE(\n           (SELECT "
    "json_group_array(source_event_id)\n            FROM memory_sources WHERE memory_id = "
    "record.memory_id),\n           '[]'\n       ) AS source_event_ids_json\nFROM "
    "memory_records AS record\n"
)
_ASCII_WORD = re.compile(r"[a-z0-9_]{2,}")
_CJK_RUN = re.compile(r"[\u3400-\u9fff]+")
_MAX_SHARED_JOKE_EVIDENCE_AGE_SECONDS = 1800.0
_MAX_PRESENTED_ASSISTANT_CHARS = 2_000
_OWNER_PRINCIPAL_SCOPE = "local"


class SQLiteMemoryRepository(MemoryRepository):
    def __init__(self, database: Database) -> None:
        self._database = database

    async def record_scope_reset(
        self, character_id: str, reset_at: datetime, user_scope: str = "local"
    ) -> None:
        async with self._database.transaction() as connection:
            await connection.execute(
                """
                INSERT INTO memory_scope_resets(character_id, user_scope, reset_at)
                VALUES (?, ?, ?)
                ON CONFLICT(character_id, user_scope) DO UPDATE SET reset_at = excluded.reset_at
                """,
                (character_id, user_scope, reset_at.isoformat()),
            )

    async def enqueue_projection(
        self, source_event_id: UUID, session_id: UUID, turn_id: UUID, *, deferred: bool
    ) -> bool:
        async with self._database.transaction() as connection:
            async with connection.execute(
                """
                INSERT OR IGNORE INTO memory_turn_projections(source_event_id, deferred)
                SELECT event_id, ? FROM events
                WHERE event_id = ? AND event_type = 'user.turn_committed'
                AND session_id=? AND json_extract(envelope_json, '$.turn_id')=?
                """,
                (int(deferred), str(source_event_id), str(session_id), str(turn_id)),
            ) as cursor:
                return cursor.rowcount == 1

    async def recover_projections(self) -> bool:
        # Never replay an interrupted provider call or a source with a prior write.
        async with self._database.transaction() as connection:
            await connection.execute(
                """
                UPDATE memory_turn_projections AS p SET state='failed', error_code='interrupted'
                WHERE state='running'
                """
            )
            await connection.execute(
                """
                UPDATE memory_turn_projections AS p
                SET state='skipped', error_code='already_applied'
                WHERE state='pending' AND EXISTS (
                    SELECT 1 FROM memory_sources m WHERE m.source_event_id=p.source_event_id
                )
                """
            )
            async with connection.execute(
                "SELECT 1 FROM memory_turn_projections WHERE state='pending' LIMIT 1"
            ) as cursor:
                return await cursor.fetchone() is not None

    async def claim_projection(self) -> UUID | None:
        async with self._database.transaction() as connection:
            async with connection.execute(
                """
                UPDATE memory_turn_projections SET state='running'
                WHERE rowid=(SELECT rowid FROM memory_turn_projections
                             WHERE state='pending' ORDER BY rowid LIMIT 1)
                RETURNING source_event_id
                """
            ) as cursor:
                row = await cursor.fetchone()
                return UUID(str(row[0])) if row else None

    async def finish_projection(
        self, source_event_id: UUID, outcome: ProjectionOutcome, error_code: str | None = None
    ) -> None:
        await self._execute_write(
            "UPDATE memory_turn_projections SET state=?, error_code=? "
            "WHERE source_event_id=? AND state='running'",
            (outcome, error_code, str(source_event_id)),
        )

    async def session_scope(self, session_id: UUID) -> tuple[str, str]:
        row = await self._database.fetchone(
            "SELECT character_id, user_scope FROM sessions WHERE session_id = ?", (str(session_id),)
        )
        if row is None:
            raise KeyError("unknown memory session")
        return str(row["character_id"]), str(row["user_scope"])

    async def event_exists(self, event_id: UUID) -> bool:
        return (
            await self._database.fetchone(
                "SELECT 1 FROM events WHERE event_id = ?", (str(event_id),)
            )
            is not None
        )

    async def event_evidence(self, event_id: UUID) -> MemoryEventEvidence | None:
        row = await self._database.fetchone(
            """
            SELECT e.event_id, e.event_type, e.session_id, e.occurred_at, e.payload_json,
                   json_extract(e.envelope_json, '$.turn_id') AS turn_id, t.source_context_json,
                   s.participant_id, s.scene_id, s.audience_json, s.user_scope, s.state_scope
            FROM events e JOIN sessions s ON s.session_id=e.session_id
            LEFT JOIN turns t ON t.session_id=e.session_id
                AND t.turn_id=json_extract(e.envelope_json, '$.turn_id')
            WHERE e.event_id=? AND NOT EXISTS (
                SELECT 1 FROM memory_scope_resets r
                WHERE e.occurred_at<=r.reset_at AND (r.character_id='__all__'
                    OR (r.character_id=s.character_id AND r.user_scope=s.user_scope))
            )
            """,
            (str(event_id),),
        )
        if row is None:
            return None
        payload = cast(dict[str, object], json.loads(str(row["payload_json"])))
        turn_id = row["turn_id"] or payload.get("turn_id")
        occurred_at = datetime.fromisoformat(str(row["occurred_at"]))
        source_context = row["source_context_json"]
        if row["event_type"] == "agent.group_evidence":
            source_context = json.dumps(payload.get("source_context"))
        source_text = payload.get(
            "spoken_text" if row["event_type"] == "assistant.spoken_text_committed" else "text"
        )
        return MemoryEventEvidence(
            event_id=UUID(str(row["event_id"])),
            session_id=UUID(str(row["session_id"])),
            turn_id=UUID(str(turn_id)) if turn_id else None,
            occurred_at=occurred_at,
            event_type=str(row["event_type"]),
            channel_attribution=_channel_attribution_from_source_context(
                source_context, fallback_received_at=occurred_at
            ),
            identity=TrustedConversationIdentity(
                participant_id=str(row["participant_id"]),
                scene_id=str(row["scene_id"]) if row["scene_id"] is not None else None,
                audience_ids=tuple(json.loads(str(row["audience_json"]))),
                memory_scope=str(row["user_scope"]),
                state_scope=str(row["state_scope"]),
            ),
            source_text=source_text if isinstance(source_text, str) else None,
        )

    async def get_preceding_presented_assistant(
        self, user_turn_event_id: UUID
    ) -> PrecedingAssistantEvidence | None:
        user_row = await self._database.fetchone(
            (
                "\n            SELECT event.session_id, event.sequence, event.occurred_at, "
                "event.event_type,\n                   turn.source_context_json AS "
                "turn_source_context_json\n            FROM events AS event\n            "
                "LEFT JOIN turns AS turn\n              ON turn.session_id = "
                "event.session_id\n             AND turn.turn_id = "
                "json_extract(event.envelope_json, '$.turn_id')\n            WHERE "
                "event.event_id = ?\n            "
            ),
            (str(user_turn_event_id),),
        )
        if user_row is None or str(user_row["event_type"]) != "user.turn_committed":
            return None
        session_id = str(user_row["session_id"])
        user_seq = int(user_row["sequence"])
        user_occurred_at = datetime.fromisoformat(str(user_row["occurred_at"]))

        asst_row = await self._database.fetchone(
            (
                "\n            SELECT\n                asst.event_id,\n                "
                "asst.session_id,\n                asst.event_type,\n                "
                "asst.sequence,\n                asst.occurred_at,\n                "
                "asst.payload_json,\n                asst.envelope_json,\n                "
                "CASE WHEN NOT EXISTS (SELECT 1 FROM weixin_knowledge_replies "
                "WHERE generation_id=gen.generation_id) THEN gen.output_text END "
                "AS generation_output_text,\n                gen.state AS "
                "generation_state,\n                turn.source_context_json AS "
                "turn_source_context_json\n            FROM events AS asst\n            LEFT "
                "JOIN generations AS gen\n              ON gen.generation_id = "
                "json_extract(asst.envelope_json, '$.generation_id')\n            LEFT JOIN "
                "turns AS turn\n              ON turn.session_id = asst.session_id\n         "
                "    AND turn.turn_id = json_extract(asst.envelope_json, '$.turn_id')\n      "
                "      WHERE asst.session_id = ?\n              AND asst.sequence < ?\n      "
                "        AND asst.event_type IN (\n                  "
                "'assistant.spoken_text_committed',\n                  "
                "'channel.delivery_plan_completed'\n              )\n              AND NOT "
                "EXISTS (\n                  SELECT 1 FROM events AS interv\n                "
                "  WHERE interv.session_id = asst.session_id\n                    AND "
                "interv.sequence > asst.sequence\n                    AND interv.sequence < "
                "?\n                    AND interv.event_type = 'user.turn_committed'\n      "
                "        )\n            ORDER BY asst.sequence DESC\n            LIMIT 1\n   "
                "         "
            ),
            (session_id, user_seq, user_seq),
        )
        if asst_row is None:
            return None

        event_type = cast(PresentedAssistantEventType, str(asst_row["event_type"]))
        asst_occurred_at = datetime.fromisoformat(str(asst_row["occurred_at"]))
        age_seconds = (user_occurred_at - asst_occurred_at).total_seconds()
        if age_seconds < 0.0 or age_seconds > _MAX_SHARED_JOKE_EVIDENCE_AGE_SECONDS:
            return None

        envelope = cast(dict[str, object], json.loads(str(asst_row["envelope_json"])))
        turn_id = envelope.get("turn_id")
        generation_id = envelope.get("generation_id")
        user_channel_attribution = _channel_attribution_from_source_context(
            user_row["turn_source_context_json"], fallback_received_at=user_occurred_at
        )

        if event_type == "assistant.spoken_text_committed":
            payload = cast(dict[str, object], json.loads(str(asst_row["payload_json"])))
            presented_text = str(payload.get("spoken_text") or "").strip()[
                :_MAX_PRESENTED_ASSISTANT_CHARS
            ]
            if not presented_text:
                return None
            channel_attribution = _channel_attribution_from_source_context(
                asst_row["turn_source_context_json"], fallback_received_at=asst_occurred_at
            )
            if channel_attribution is None:
                if user_channel_attribution is not None:
                    return None
            elif user_channel_attribution is None or not _same_channel_route(
                channel_attribution, user_channel_attribution
            ):
                return None
        elif event_type == "channel.delivery_plan_completed":
            if str(asst_row["generation_state"] or "") != "completed":
                return None
            output_text = asst_row["generation_output_text"]
            if not output_text:
                return None
            presented_text = str(output_text).strip()[:_MAX_PRESENTED_ASSISTANT_CHARS]
            if not presented_text:
                return None
            channel_attribution = _channel_attribution_from_source_context(
                asst_row["turn_source_context_json"], fallback_received_at=asst_occurred_at
            )
            if (
                channel_attribution is None
                or user_channel_attribution is None
                or channel_attribution.chat_type != "direct"
                or channel_attribution.principal_scope != _OWNER_PRINCIPAL_SCOPE
                or not _same_channel_route(channel_attribution, user_channel_attribution)
            ):
                return None
        else:
            return None

        return PrecedingAssistantEvidence(
            event_id=UUID(str(asst_row["event_id"])),
            session_id=UUID(str(asst_row["session_id"])),
            turn_id=UUID(str(turn_id)) if turn_id else None,
            generation_id=UUID(str(generation_id)) if generation_id else None,
            event_type=event_type,
            presented_text=presented_text,
            occurred_at=asst_occurred_at,
            channel_attribution=channel_attribution,
        )

    async def find_exact(
        self, namespace: str, normalized_text: str, *, subject_id: str | None = "user"
    ) -> MemoryRecord | None:
        row = await self._database.fetchone(
            _RECORD_SELECT + " WHERE record.namespace = ? AND record.normalized_text = ? "
            "AND record.subject_id IS ? AND record.state = 'active' "
            "ORDER BY record.created_at DESC LIMIT 1",
            (namespace, normalized_text, subject_id),
        )
        return _record_from_row(dict(row)) if row is not None else None

    async def find_tombstone(
        self, namespace: str, normalized_text: str, *, subject_id: str | None = "user"
    ) -> MemoryRecord | None:
        row = await self._database.fetchone(
            _RECORD_SELECT + " WHERE record.namespace = ? AND record.normalized_text = ? "
            "AND record.subject_id IS ? AND record.state = 'tombstoned' "
            "ORDER BY record.tombstoned_at DESC LIMIT 1",
            (namespace, normalized_text, subject_id),
        )
        return _record_from_row(dict(row)) if row is not None else None

    async def find_identity(
        self, namespace: str, subject_id: str, predicate: str
    ) -> list[MemoryRecord]:
        rows = await self._database.fetchall(
            _RECORD_SELECT + " WHERE record.namespace = ? AND record.subject_id = ? "
            "AND record.predicate = ? AND record.state = 'active' "
            "ORDER BY record.created_at DESC",
            (namespace, subject_id, predicate),
        )
        return [_record_from_row(dict(row)) for row in rows]

    async def find_tombstoned_identity(
        self, namespace: str, subject_id: str, predicate: str
    ) -> list[MemoryRecord]:
        rows = await self._database.fetchall(
            _RECORD_SELECT + " WHERE record.namespace = ? AND record.subject_id = ? "
            "AND record.predicate = ? AND record.state = 'tombstoned' "
            "ORDER BY record.tombstoned_at DESC",
            (namespace, subject_id, predicate),
        )
        return [_record_from_row(dict(row)) for row in rows]

    async def get(self, memory_id: UUID) -> MemoryRecord | None:
        row = await self._database.fetchone(
            _RECORD_SELECT + " WHERE record.memory_id = ?", (str(memory_id),)
        )
        return _record_from_row(dict(row)) if row is not None else None

    async def get_many(self, memory_ids: Sequence[UUID]) -> list[MemoryRecord]:
        if not memory_ids:
            return []
        placeholders = ", ".join("?" for _ in memory_ids)
        rows = await self._database.fetchall(
            _RECORD_SELECT + f" WHERE record.memory_id IN ({placeholders})",
            tuple(str(item) for item in memory_ids),
        )
        by_id = {
            record.memory_id: record for record in (_record_from_row(dict(row)) for row in rows)
        }
        return [by_id[memory_id] for memory_id in memory_ids if memory_id in by_id]

    async def create_record(
        self,
        record: MemoryRecord,
        sources: Sequence[MemorySource],
        *,
        supersede_target: UUID | None = None,
    ) -> None:
        if not sources:
            raise ValueError("memory records require at least one source")
        async with self._database.transaction() as connection:
            if supersede_target is not None:
                await connection.execute(
                    (
                        "\n                    UPDATE memory_records SET state = "
                        "'superseded', updated_at = ?\n                    WHERE memory_id = "
                        "? AND state = 'active'\n                    "
                    ),
                    (record.created_at.isoformat(), str(supersede_target)),
                )
            await connection.execute(
                (
                    "\n                INSERT INTO memory_records(\n                    "
                    "memory_id, namespace, kind, subject_id, predicate, value_json,\n        "
                    "            text, normalized_text, search_terms, observed_at, "
                    "valid_from,\n                    valid_to, confidence, importance, "
                    "sensitivity, state,\n                    supersedes, pinned, "
                    "created_at, updated_at, origin_proposal_id\n                ) VALUES "
                    "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)\n       "
                    "         "
                ),
                (
                    str(record.memory_id),
                    record.namespace,
                    record.kind,
                    record.subject_id,
                    record.predicate,
                    json.dumps(record.value, ensure_ascii=False),
                    record.text,
                    _normalize(record.text),
                    _search_terms(record.text),
                    record.observed_at.isoformat(),
                    record.valid_from.isoformat() if record.valid_from else None,
                    record.valid_to.isoformat() if record.valid_to else None,
                    record.confidence,
                    record.importance,
                    record.sensitivity.value,
                    record.state,
                    str(record.supersedes) if record.supersedes else None,
                    int(record.pinned),
                    record.created_at.isoformat(),
                    record.updated_at.isoformat(),
                    str(record.origin_proposal_id) if record.origin_proposal_id else None,
                ),
            )
            for source in sources:
                await connection.execute(
                    (
                        "\n                    INSERT INTO memory_sources(\n                 "
                        "       source_id, memory_id, source_event_id, session_id,\n         "
                        "               turn_id, source_kind, created_at, "
                        "channel_attribution_json\n                    ) VALUES (?, ?, ?, ?, "
                        "?, ?, ?, ?)\n                    "
                    ),
                    (
                        str(source.source_id),
                        str(source.memory_id),
                        str(source.source_event_id),
                        str(source.session_id),
                        str(source.turn_id) if source.turn_id else None,
                        source.source_kind,
                        source.created_at.isoformat(),
                        (
                            source.channel_attribution.model_dump_json()
                            if source.channel_attribution is not None
                            else None
                        ),
                    ),
                )

    @staticmethod
    async def _assert_current_events(
        connection: aiosqlite.Connection, source_ids: Sequence[UUID]
    ) -> None:
        for source_id in source_ids:
            async with connection.execute(
                """
                SELECT 1 FROM events e JOIN sessions s ON s.session_id=e.session_id
                WHERE e.event_id=? AND NOT EXISTS (
                    SELECT 1 FROM memory_scope_resets r
                    WHERE e.occurred_at<=r.reset_at AND (r.character_id='__all__'
                        OR (r.character_id=s.character_id AND r.user_scope=s.user_scope))
                )
                """,
                (str(source_id),),
            ) as cursor:
                if await cursor.fetchone() is None:
                    raise ValueError("memory evidence missing or predates scope reset")

    @staticmethod
    async def _supersede_active(
        connection: aiosqlite.Connection,
        target: UUID,
        changed_at: datetime,
        expected_pin: bool | None,
    ) -> None:
        async with connection.execute(
            "UPDATE memory_records SET state='superseded', updated_at=? "
            "WHERE memory_id=? AND state='active' AND (? IS NULL OR pinned=?)",
            (changed_at.isoformat(), str(target), expected_pin, expected_pin),
        ) as cursor:
            if cursor.rowcount != 1:
                raise RuntimeError("memory target changed; refresh before correcting it")

    async def save_proposal_and_record_atomically(
        self,
        *,
        proposal: MemoryProposal,
        record: MemoryRecord,
        sources: Sequence[MemorySource],
        supersede_target: UUID | None = None,
        expected_target_pin: bool | None = None,
    ) -> None:
        if not sources:
            raise ValueError("memory records require at least one source")
        async with self._database.transaction() as connection:
            await self._assert_current_events(connection, [s.source_event_id for s in sources])
            await connection.execute(
                (
                    "\n                INSERT OR IGNORE INTO memory_proposals(\n             "
                    "       proposal_id, operation, candidate_json, target_memory_id,\n      "
                    "              evidence_event_ids_json, confidence, rationale, status,\n "
                    "                   created_at, decided_at, "
                    "decision_basis,policy_version\n                ) VALUES (?, ?, ?, ?, ?, "
                    "?, ?, ?, ?, ?, ?, ?)\n                "
                ),
                (
                    str(proposal.proposal_id),
                    proposal.operation,
                    proposal.candidate.model_dump_json() if proposal.candidate else None,
                    str(proposal.target_memory_id) if proposal.target_memory_id else None,
                    json.dumps([str(item) for item in proposal.evidence_event_ids]),
                    proposal.confidence,
                    proposal.rationale,
                    proposal.status,
                    proposal.created_at.isoformat(),
                    proposal.decided_at.isoformat() if proposal.decided_at else None,
                    proposal.decision_basis,
                    proposal.policy_version,
                ),
            )
            rec_cur = await connection.execute(
                "SELECT 1 FROM memory_records WHERE memory_id = ?",
                (str(record.memory_id),),
            )
            rec_exists = await rec_cur.fetchone() is not None
            await rec_cur.close()

            if not rec_exists:
                if supersede_target is not None:
                    await self._supersede_active(
                        connection, supersede_target, record.created_at, expected_target_pin
                    )
                await connection.execute(
                    (
                        "\n                    INSERT INTO memory_records(\n                 "
                        "       memory_id, namespace, kind, subject_id, predicate, "
                        "value_json,\n                        text, normalized_text, "
                        "search_terms, observed_at, valid_from,\n                        "
                        "valid_to, confidence, importance, sensitivity, state,\n             "
                        "           supersedes, pinned, created_at, updated_at, "
                        "origin_proposal_id\n                    ) VALUES (?, ?, ?, ?, ?, ?, "
                        "?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)\n                    "
                    ),
                    (
                        str(record.memory_id),
                        record.namespace,
                        record.kind,
                        record.subject_id,
                        record.predicate,
                        json.dumps(record.value, ensure_ascii=False),
                        record.text,
                        _normalize(record.text),
                        _search_terms(record.text),
                        record.observed_at.isoformat(),
                        record.valid_from.isoformat() if record.valid_from else None,
                        record.valid_to.isoformat() if record.valid_to else None,
                        record.confidence,
                        record.importance,
                        record.sensitivity.value,
                        record.state,
                        str(record.supersedes) if record.supersedes else None,
                        int(record.pinned),
                        record.created_at.isoformat(),
                        record.updated_at.isoformat(),
                        str(record.origin_proposal_id) if record.origin_proposal_id else None,
                    ),
                )
                for source in sources:
                    await connection.execute(
                        (
                            "\n                        INSERT OR IGNORE INTO "
                            "memory_sources(\n                            source_id, "
                            "memory_id, source_event_id, session_id,\n                       "
                            "     turn_id, source_kind, created_at, "
                            "channel_attribution_json\n                        ) VALUES (?, "
                            "?, ?, ?, ?, ?, ?, ?)\n                        "
                        ),
                        (
                            str(source.source_id),
                            str(source.memory_id),
                            str(source.source_event_id),
                            str(source.session_id),
                            str(source.turn_id) if source.turn_id else None,
                            source.source_kind,
                            source.created_at.isoformat(),
                            (
                                source.channel_attribution.model_dump_json()
                                if source.channel_attribution is not None
                                else None
                            ),
                        ),
                    )

    async def tombstone(self, memory_id: UUID, changed_at: datetime) -> bool:
        async with self._database.transaction() as connection:
            cursor = await connection.execute(
                (
                    "\n                UPDATE memory_records\n                SET state = "
                    "'tombstoned', updated_at = ?, tombstoned_at = ?\n                WHERE "
                    "memory_id = ? AND state = 'active'\n                "
                ),
                (changed_at.isoformat(), changed_at.isoformat(), str(memory_id)),
            )
            changed = cursor.rowcount > 0
            await cursor.close()
        return changed

    async def set_pinned(
        self, memory_id: UUID, pinned: bool, changed_at: datetime
    ) -> MemoryRecord | None:
        async with self._database.transaction() as connection:
            async with connection.execute(
                "UPDATE memory_records SET pinned=?, updated_at=? "
                "WHERE memory_id=? AND state='active'",
                (int(pinned), changed_at.isoformat(), str(memory_id)),
            ) as cursor:
                if cursor.rowcount != 1:
                    return None
        return await self.get(memory_id)

    async def save_proposal(
        self, proposal: MemoryProposal, *, corroborating_source: MemorySource | None = None
    ) -> None:
        async with self._database.transaction() as connection:
            await self._assert_current_events(connection, proposal.evidence_event_ids)
            if source := corroborating_source:
                if (
                    proposal.operation != "ignore"
                    or source.memory_id != proposal.target_memory_id
                    or source.source_event_id not in proposal.evidence_event_ids
                ):
                    raise ValueError("invalid corroborating memory source")
                await connection.execute(
                    """
                    INSERT INTO memory_sources(
                        source_id, memory_id, source_event_id, session_id, turn_id,
                        source_kind, created_at, channel_attribution_json
                    )
                    SELECT ?, memory_id, ?, ?, ?, ?, ?, ?
                    FROM memory_records WHERE memory_id=? AND state='active'
                    ON CONFLICT(memory_id,source_event_id) DO NOTHING
                    """,
                    (
                        str(source.source_id),
                        str(source.source_event_id),
                        str(source.session_id),
                        str(source.turn_id) if source.turn_id else None,
                        source.source_kind,
                        source.created_at.isoformat(),
                        source.channel_attribution.model_dump_json()
                        if source.channel_attribution
                        else None,
                        str(source.memory_id),
                    ),
                )
            await connection.execute(
                (
                    "\n            INSERT OR IGNORE INTO memory_proposals(\n                "
                    "proposal_id, operation, candidate_json, target_memory_id,\n                "
                    "evidence_event_ids_json, confidence, rationale, status,\n                "
                    "created_at, decided_at, decision_basis,policy_version\n            ) VALUES "
                    "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)\n            "
                ),
                (
                    str(proposal.proposal_id),
                    proposal.operation,
                    proposal.candidate.model_dump_json() if proposal.candidate else None,
                    str(proposal.target_memory_id) if proposal.target_memory_id else None,
                    json.dumps([str(item) for item in proposal.evidence_event_ids]),
                    proposal.confidence,
                    proposal.rationale,
                    proposal.status,
                    proposal.created_at.isoformat(),
                    proposal.decided_at.isoformat() if proposal.decided_at else None,
                    proposal.decision_basis,
                    proposal.policy_version,
                ),
            )

    async def get_proposal(self, proposal_id: UUID) -> MemoryProposal | None:
        row = await self._database.fetchone(
            "SELECT * FROM memory_proposals WHERE proposal_id = ?", (str(proposal_id),)
        )
        return _proposal_from_row(dict(row)) if row is not None else None

    async def decide_proposal(self, proposal_id: UUID, status: str, decided_at: datetime) -> bool:
        async with self._database.transaction() as connection:
            cursor = await connection.execute(
                (
                    "\n                UPDATE memory_proposals SET status = ?"
                    ", decided_at = ?,decision_basis='human',policy_version="
                    "NULL\n                WHERE proposal_id = ? AND status ="
                    " 'pending'\n                "
                ),
                (status, decided_at.isoformat(), str(proposal_id)),
            )
            updated = cursor.rowcount > 0
            await cursor.close()
            return updated

    async def accept_proposal_atomically(
        self,
        *,
        proposal_id: UUID,
        record: MemoryRecord,
        sources: Sequence[MemorySource],
        supersede_target: UUID | None = None,
        expected_target_pin: bool | None = None,
        decided_at: datetime,
    ) -> bool:
        if not sources:
            raise ValueError("memory records require at least one source")
        async with self._database.transaction() as connection:
            await self._assert_current_events(connection, [s.source_event_id for s in sources])
            cursor = await connection.execute(
                (
                    "\n                UPDATE memory_proposals SET status = '"
                    "accepted', decided_at = ?,decision_basis='human',policy"
                    "_version=NULL\n                WHERE proposal_id = ? AND"
                    " status = 'pending'\n                "
                ),
                (decided_at.isoformat(), str(proposal_id)),
            )
            updated = cursor.rowcount > 0
            await cursor.close()
            if not updated:
                return False
            if supersede_target is not None:
                await self._supersede_active(
                    connection, supersede_target, record.created_at, expected_target_pin
                )
            await connection.execute(
                (
                    "\n                INSERT INTO memory_records(\n                    "
                    "memory_id, namespace, kind, subject_id, predicate, value_json,\n        "
                    "            text, normalized_text, search_terms, observed_at, "
                    "valid_from,\n                    valid_to, confidence, importance, "
                    "sensitivity, state,\n                    supersedes, pinned, "
                    "created_at, updated_at, origin_proposal_id\n                ) VALUES "
                    "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)\n       "
                    "         "
                ),
                (
                    str(record.memory_id),
                    record.namespace,
                    record.kind,
                    record.subject_id,
                    record.predicate,
                    json.dumps(record.value, ensure_ascii=False),
                    record.text,
                    _normalize(record.text),
                    _search_terms(record.text),
                    record.observed_at.isoformat(),
                    record.valid_from.isoformat() if record.valid_from else None,
                    record.valid_to.isoformat() if record.valid_to else None,
                    record.confidence,
                    record.importance,
                    record.sensitivity.value,
                    record.state,
                    str(record.supersedes) if record.supersedes else None,
                    int(record.pinned),
                    record.created_at.isoformat(),
                    record.updated_at.isoformat(),
                    str(record.origin_proposal_id or proposal_id),
                ),
            )
            for source in sources:
                await connection.execute(
                    (
                        "\n                    INSERT INTO memory_sources(\n                 "
                        "       source_id, memory_id, source_event_id, session_id,\n         "
                        "               turn_id, source_kind, created_at, "
                        "channel_attribution_json\n                    ) VALUES (?, ?, ?, ?, "
                        "?, ?, ?, ?)\n                    "
                    ),
                    (
                        str(source.source_id),
                        str(source.memory_id),
                        str(source.source_event_id),
                        str(source.session_id),
                        str(source.turn_id) if source.turn_id else None,
                        source.source_kind,
                        source.created_at.isoformat(),
                        (
                            source.channel_attribution.model_dump_json()
                            if source.channel_attribution is not None
                            else None
                        ),
                    ),
                )
            return True

    async def list_proposals(
        self,
        *,
        status: str | None = None,
        limit: int = 100,
        namespaces: Sequence[str] | None = None,
    ) -> list[MemoryProposal]:
        clauses = ["status = ?"] if status else []
        parameters: list[object] = [status] if status else []
        if namespaces is not None:
            if not namespaces:
                return []
            clauses.append(
                "json_extract(candidate_json, '$.namespace') IN ("
                + ",".join("?" for _ in namespaces)
                + ")"
            )
            parameters.extend(namespaces)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        parameters.append(min(max(limit, 1), 200))
        rows = await self._database.fetchall(
            f"SELECT * FROM memory_proposals{where} ORDER BY created_at DESC LIMIT ?",
            tuple(parameters),
        )
        return [_proposal_from_row(dict(row)) for row in rows]

    async def list_records(
        self,
        *,
        include_tombstoned: bool = False,
        namespace: str | None = None,
        kind: str | None = None,
        sensitivity: str | None = None,
        limit: int = 200,
        namespaces: Sequence[str] | None = None,
    ) -> list[MemoryRecord]:
        clauses = [] if include_tombstoned else ["record.state = 'active'"]
        parameters: list[object] = []
        for column, value in (
            ("record.namespace", namespace),
            ("record.kind", kind),
            ("record.sensitivity", sensitivity),
        ):
            if value is not None:
                clauses.append(f"{column} = ?")
                parameters.append(value)
        if namespaces is not None:
            if not namespaces:
                return []
            clauses.append("record.namespace IN (" + ",".join("?" for _ in namespaces) + ")")
            parameters.extend(namespaces)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        parameters.append(min(max(limit, 1), 500))
        rows = await self._database.fetchall(
            _RECORD_SELECT + where + " ORDER BY record.pinned DESC, record.created_at DESC LIMIT ?",
            tuple(parameters),
        )
        return [_record_from_row(dict(row)) for row in rows]

    async def list_rebuild_page(
        self, *, after_id: str = "", limit: int = 200
    ) -> list[MemoryRecord]:
        """Stable bounded cursor traversal; no management-page truncation during rebuild."""
        rows = await self._database.fetchall(
            _RECORD_SELECT + " WHERE record.state = 'active' AND record.memory_id > ?"
            " ORDER BY record.memory_id LIMIT ?",
            (after_id, min(max(limit, 1), 200)),
        )
        return [_record_from_row(dict(row)) for row in rows]

    async def list_sources(self, memory_id: UUID) -> list[MemorySource]:
        return (await self.list_sources_many((memory_id,))).get(memory_id, [])

    async def list_sources_many(self, memory_ids: Sequence[UUID]) -> dict[UUID, list[MemorySource]]:
        if not memory_ids:
            return {}
        placeholders = ", ".join("?" for _ in memory_ids)
        rows = await self._database.fetchall(
            f"""
            SELECT * FROM memory_sources
            WHERE memory_id IN ({placeholders})
            ORDER BY created_at, source_id
            """,
            tuple(str(memory_id) for memory_id in memory_ids),
        )
        grouped = {memory_id: list[MemorySource]() for memory_id in memory_ids}
        for row in rows:
            source = _source_from_row(dict(row))
            grouped.setdefault(source.memory_id, []).append(source)
        return grouped

    async def search_fts(
        self, query: str, namespaces: Sequence[str], limit: int, *, subject_id: str | None = None
    ) -> list[MemorySearchHit]:
        if not namespaces:
            return []
        terms = _query_terms(query)
        placeholders = ", ".join("?" for _ in namespaces)
        by_id: dict[UUID, MemorySearchHit] = {}
        if terms:
            match = " OR ".join(f'"{term.replace(chr(34), chr(34) * 2)}"' for term in terms)
            rows = await self._database.fetchall(
                f"""
                SELECT memory_records_fts.memory_id, bm25(memory_records_fts) AS rank
                FROM memory_records_fts JOIN memory_records AS record
                    ON record.memory_id=memory_records_fts.memory_id
                WHERE memory_records_fts MATCH ?
                    AND record.namespace IN ({placeholders}) AND record.state='active'
                    AND (? IS NULL OR record.subject_id=?)
                ORDER BY rank LIMIT ?
                """,
                (match, *namespaces, subject_id, subject_id, min(max(limit * 3, 1), 100)),
            )
            ids = [UUID(str(row["memory_id"])) for row in rows]
            records = await self.get_many(ids)
            for index, record in enumerate(records):
                if record.namespace in namespaces and record.state == "active":
                    by_id[record.memory_id] = MemorySearchHit(record, max(0.2, 1.0 - index * 0.08))

        normalized = _normalize(query)
        like_rows = await self._database.fetchall(
            _RECORD_SELECT
            + f" WHERE record.state = 'active' AND record.namespace IN ({placeholders}) "
            "AND (? IS NULL OR record.subject_id=?) "
            "AND (record.normalized_text LIKE ? OR ? LIKE '%' || record.normalized_text || '%') "
            "ORDER BY record.pinned DESC, record.importance DESC LIMIT ?",
            (
                *namespaces,
                subject_id,
                subject_id,
                f"%{normalized}%",
                normalized,
                min(max(limit * 2, 1), 100),
            ),
        )
        for row in like_rows:
            record = _record_from_row(dict(row))
            by_id.setdefault(record.memory_id, MemorySearchHit(record, 0.9))
        return sorted(by_id.values(), key=lambda item: item.lexical_score, reverse=True)[:limit]

    async def list_pinned(self, namespaces: Sequence[str], limit: int) -> list[MemoryRecord]:
        return await self._list_active_namespaces(namespaces, limit, pinned=True)

    async def list_recent(self, namespaces: Sequence[str], limit: int) -> list[MemoryRecord]:
        return await self._list_active_namespaces(namespaces, limit, pinned=None)

    async def clear_scope(self, namespace: str) -> list[UUID]:
        """Delete one character/user namespace without touching unrelated memory."""

        async with self._database.transaction() as connection:
            await connection.execute(
                (
                    "\n                DELETE FROM memory_proposals\n                WHERE "
                    "target_memory_id IN (\n                    SELECT memory_id FROM "
                    "memory_records WHERE namespace = ?\n                ) OR "
                    "json_extract(candidate_json, '$.namespace') = ?\n                "
                ),
                (namespace, namespace),
            )
            cursor = await connection.execute(
                "DELETE FROM memory_records WHERE namespace = ? RETURNING memory_id",
                (namespace,),
            )
            removed = [UUID(str(row[0])) for row in await cursor.fetchall()]
            await cursor.close()
        return removed

    async def clear_all(self) -> int:
        async with self._database.transaction() as connection:
            cursor = await connection.execute("DELETE FROM memory_records")
            removed = max(cursor.rowcount, 0)
            await cursor.close()
            await connection.execute("DELETE FROM memory_proposals")
            await connection.execute("DELETE FROM memory_items")
        return removed

    async def _list_active_namespaces(
        self, namespaces: Sequence[str], limit: int, *, pinned: bool | None
    ) -> list[MemoryRecord]:
        if not namespaces:
            return []
        placeholders = ", ".join("?" for _ in namespaces)
        pinned_clause = " AND record.pinned = 1" if pinned else ""
        rows = await self._database.fetchall(
            _RECORD_SELECT
            + f" WHERE record.state = 'active' AND record.namespace IN ({placeholders})"
            + pinned_clause
            + " ORDER BY record.pinned DESC, record.importance DESC, "
            "record.created_at DESC LIMIT ?",
            (*namespaces, min(max(limit, 1), 100)),
        )
        return [_record_from_row(dict(row)) for row in rows]

    async def _execute_write(self, query: str, parameters: Sequence[object]) -> None:
        async with self._database.transaction() as connection:
            await connection.execute(query, parameters)


def _record_from_row(row: dict[str, object]) -> MemoryRecord:
    source_ids = cast(list[str], json.loads(str(row["source_event_ids_json"])))
    return MemoryRecord.model_validate(
        {
            "memory_id": row["memory_id"],
            "namespace": row["namespace"],
            "kind": row["kind"],
            "subject_id": row.get("subject_id"),
            "predicate": row.get("predicate"),
            "value": json.loads(str(row["value_json"])) if row.get("value_json") else None,
            "text": row["text"],
            "source_event_ids": source_ids,
            "observed_at": row["observed_at"],
            "valid_from": row.get("valid_from"),
            "valid_to": row.get("valid_to"),
            "confidence": row["confidence"],
            "importance": row["importance"],
            "sensitivity": row["sensitivity"],
            "state": row["state"],
            "supersedes": row.get("supersedes"),
            "pinned": bool(row["pinned"]),
            "origin_proposal_id": (
                UUID(str(row["origin_proposal_id"])) if row.get("origin_proposal_id") else None
            ),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
    )


def _proposal_from_row(row: dict[str, object]) -> MemoryProposal:
    candidate = json.loads(str(row["candidate_json"])) if row.get("candidate_json") else None
    return MemoryProposal.model_validate(
        {
            "proposal_id": row["proposal_id"],
            "operation": row["operation"],
            "candidate": candidate,
            "target_memory_id": row.get("target_memory_id"),
            "evidence_event_ids": json.loads(str(row["evidence_event_ids_json"])),
            "confidence": row["confidence"],
            "rationale": row["rationale"],
            "decision_basis": row.get("decision_basis"),
            "policy_version": row.get("policy_version"),
            "status": row["status"],
            "created_at": row["created_at"],
            "decided_at": row.get("decided_at"),
        }
    )


def _source_from_row(row: dict[str, object]) -> MemorySource:
    attribution_json = row.get("channel_attribution_json")
    return MemorySource.model_validate(
        {
            **row,
            "channel_attribution": (
                json.loads(str(attribution_json)) if attribution_json is not None else None
            ),
        }
    )


def _channel_attribution_from_source_context(
    raw: object, *, fallback_received_at: datetime
) -> MemoryChannelAttribution | None:
    if raw is None:
        return None
    try:
        payload = cast(dict[str, object], json.loads(str(raw)))
        return MemoryChannelAttribution.model_validate(
            {
                "schema_version": "1.0",
                "provider_id": payload["provider_id"],
                "connection_id": payload["connection_id"],
                "account_key": payload.get("account_key"),
                "principal_scope": payload.get("principal_scope", "local"),
                "chat_type": payload["chat_type"],
                "conversation_key": payload["conversation_key"],
                "sender_key": payload["sender_key"],
                "received_at": payload.get("received_at") or fallback_received_at,
                "conversation_label": payload.get("conversation_label"),
                "sender_display_name": payload.get("sender_display_name"),
            }
        )
    except (json.JSONDecodeError, KeyError, TypeError, ValueError) as error:
        raise ValueError("persisted channel source context is invalid") from error


def _same_channel_route(
    assistant: MemoryChannelAttribution, user: MemoryChannelAttribution
) -> bool:
    """Compare stable route identity without trusting display labels or timestamps."""
    return (
        assistant.provider_id,
        assistant.connection_id,
        assistant.account_key,
        assistant.principal_scope,
        assistant.chat_type,
        assistant.conversation_key,
        assistant.sender_key,
    ) == (
        user.provider_id,
        user.connection_id,
        user.account_key,
        user.principal_scope,
        user.chat_type,
        user.conversation_key,
        user.sender_key,
    )


def _normalize(text: str) -> str:
    return " ".join(text.casefold().split())


def _query_terms(text: str) -> list[str]:
    normalized = _normalize(text)
    terms = list(_ASCII_WORD.findall(normalized))
    for run in _CJK_RUN.findall(normalized):
        if len(run) == 1:
            terms.append(run)
        else:
            terms.extend(run[index : index + 2] for index in range(len(run) - 1))
    return list(dict.fromkeys(terms))[:32]


def _search_terms(text: str) -> str:
    return " ".join(_query_terms(text))
