"""Persistence port owned by the memory domain."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol
from uuid import UUID

from chatwaifu_protocol.memory import (
    MemoryChannelAttribution,
    MemoryProposal,
    MemoryRecord,
    MemorySource,
)

from chatwaifu_runtime.sessions.identity import TrustedConversationIdentity


class MemorySearchHit:
    __slots__ = ("lexical_score", "record")

    def __init__(self, record: MemoryRecord, lexical_score: float) -> None:
        self.record = record
        self.lexical_score = lexical_score


class MemoryEventEvidence:
    __slots__ = (
        "channel_attribution",
        "event_id",
        "event_type",
        "identity",
        "occurred_at",
        "session_id",
        "source_text",
        "turn_id",
    )

    def __init__(
        self,
        event_id: UUID,
        session_id: UUID,
        turn_id: UUID | None,
        occurred_at: datetime,
        event_type: str = "user.turn_committed",
        channel_attribution: MemoryChannelAttribution | None = None,
        identity: TrustedConversationIdentity | None = None,
        source_text: str | None = None,
    ) -> None:
        self.event_id = event_id
        self.session_id = session_id
        self.turn_id = turn_id
        self.occurred_at = occurred_at
        self.event_type = event_type
        self.channel_attribution = channel_attribution
        self.identity = identity
        self.source_text = source_text


type PresentedAssistantEventType = Literal[
    "assistant.spoken_text_committed", "channel.delivery_plan_completed"
]


@dataclass(frozen=True, slots=True)
class PrecedingAssistantEvidence:
    event_id: UUID
    session_id: UUID
    turn_id: UUID | None
    generation_id: UUID | None
    event_type: PresentedAssistantEventType
    presented_text: str
    occurred_at: datetime
    channel_attribution: MemoryChannelAttribution | None = None


type ProjectionOutcome = Literal["completed", "no_facts", "failed", "skipped"]


class MemoryRepository(Protocol):
    async def record_scope_reset(
        self, character_id: str, reset_at: datetime, user_scope: str = "local"
    ) -> None: ...

    async def enqueue_projection(
        self, source_event_id: UUID, session_id: UUID, turn_id: UUID, *, deferred: bool
    ) -> bool: ...

    async def recover_projections(self) -> bool: ...

    async def claim_projection(self) -> UUID | None: ...

    async def finish_projection(
        self, source_event_id: UUID, outcome: ProjectionOutcome, error_code: str | None = None
    ) -> None: ...

    async def session_scope(self, session_id: UUID) -> tuple[str, str]: ...

    async def event_exists(self, event_id: UUID) -> bool: ...

    async def event_evidence(self, event_id: UUID) -> MemoryEventEvidence | None: ...

    async def get_preceding_presented_assistant(
        self, user_turn_event_id: UUID
    ) -> PrecedingAssistantEvidence | None: ...

    async def find_exact(
        self, namespace: str, normalized_text: str, *, subject_id: str | None = "user"
    ) -> MemoryRecord | None: ...

    async def find_tombstone(
        self, namespace: str, normalized_text: str, *, subject_id: str | None = "user"
    ) -> MemoryRecord | None: ...

    async def find_identity(
        self, namespace: str, subject_id: str, predicate: str
    ) -> list[MemoryRecord]: ...

    async def find_tombstoned_identity(
        self, namespace: str, subject_id: str, predicate: str
    ) -> list[MemoryRecord]: ...

    async def get(self, memory_id: UUID) -> MemoryRecord | None: ...

    async def get_many(self, memory_ids: Sequence[UUID]) -> list[MemoryRecord]: ...

    async def create_record(
        self,
        record: MemoryRecord,
        sources: Sequence[MemorySource],
        *,
        supersede_target: UUID | None = None,
    ) -> None: ...

    async def save_proposal_and_record_atomically(
        self,
        *,
        proposal: MemoryProposal,
        record: MemoryRecord,
        sources: Sequence[MemorySource],
        supersede_target: UUID | None = None,
        expected_target_pin: bool | None = None,
    ) -> None: ...

    async def tombstone(self, memory_id: UUID, changed_at: datetime) -> bool: ...

    async def set_pinned(
        self, memory_id: UUID, pinned: bool, changed_at: datetime
    ) -> MemoryRecord | None: ...

    async def save_proposal(
        self, proposal: MemoryProposal, *, corroborating_source: MemorySource | None = None
    ) -> None: ...

    async def get_proposal(self, proposal_id: UUID) -> MemoryProposal | None: ...

    async def decide_proposal(
        self, proposal_id: UUID, status: str, decided_at: datetime
    ) -> bool: ...

    async def accept_proposal_atomically(
        self,
        *,
        proposal_id: UUID,
        record: MemoryRecord,
        sources: Sequence[MemorySource],
        supersede_target: UUID | None = None,
        expected_target_pin: bool | None = None,
        decided_at: datetime,
    ) -> bool: ...

    async def list_proposals(
        self,
        *,
        status: str | None = None,
        limit: int = 100,
        namespaces: Sequence[str] | None = None,
    ) -> list[MemoryProposal]: ...

    async def list_records(
        self,
        *,
        include_tombstoned: bool = False,
        namespace: str | None = None,
        kind: str | None = None,
        sensitivity: str | None = None,
        limit: int = 200,
        namespaces: Sequence[str] | None = None,
    ) -> list[MemoryRecord]: ...

    async def list_sources(self, memory_id: UUID) -> list[MemorySource]: ...

    async def list_sources_many(
        self, memory_ids: Sequence[UUID]
    ) -> dict[UUID, list[MemorySource]]: ...

    async def search_fts(
        self, query: str, namespaces: Sequence[str], limit: int, *, subject_id: str | None = None
    ) -> list[MemorySearchHit]: ...

    async def list_pinned(self, namespaces: Sequence[str], limit: int) -> list[MemoryRecord]: ...

    async def list_recent(self, namespaces: Sequence[str], limit: int) -> list[MemoryRecord]: ...

    async def clear_scope(self, namespace: str) -> list[UUID]: ...

    async def clear_all(self) -> int: ...
