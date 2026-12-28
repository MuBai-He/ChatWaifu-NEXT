"""Policy-governed structured memory projection and retrieval application service."""

from __future__ import annotations

import asyncio
import collections.abc
import json
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Literal, cast
from uuid import UUID, uuid4, uuid5

from chatwaifu_protocol.base import JsonObject, PrivacyLevel
from chatwaifu_protocol.events import GenericCoreEvent
from chatwaifu_protocol.harness import KnowledgeExcerpt
from chatwaifu_protocol.memory import (
    MemoryContextPacket,
    MemoryProposal,
    MemoryProposalStatus,
    MemoryRecord,
    MemoryRecordDraft,
    MemorySource,
)

from chatwaifu_runtime.eventing.publisher import EventPublisher
from chatwaifu_runtime.memory.extractor import (
    DeterministicMemoryExtractor,
    ExplicitMemoryCommand,
    ExtractedMemoryCandidate,
    contains_sensitive_text,
    is_first_person_statement,
    is_grounded_first_person,
    scene_statement_fragments,
)
from chatwaifu_runtime.memory.inference import LlmMemoryCandidateExtractor, extraction_failure_code
from chatwaifu_runtime.memory.policy import MemoryPolicy, MemoryWriteDecision
from chatwaifu_runtime.memory.ports import (
    NullSemanticMemoryIndex,
    NullTemporalMemoryGraph,
    SemanticMemoryIndex,
    SpokenMemoryRepository,
    TemporalMemoryGraph,
)
from chatwaifu_runtime.memory.repository import (
    MemoryEventEvidence,
    MemoryRepository,
    ProjectionOutcome,
)
from chatwaifu_runtime.memory.retrieval import MemoryRetriever
from chatwaifu_runtime.memory.shared_joke import (
    classify_uptake,
    extract_explicit_quoted_shared_joke,
    is_shared_joke_draft,
    validate_and_transform_shared_joke,
)
from chatwaifu_runtime.providers.model_config import ModelConfigurationService

type MemoryItem = MemoryRecord
logger = logging.getLogger(__name__)
_PROJECTION_QUEUE_SIZE = 128


def serialize_candidates(candidates: Sequence[ExtractedMemoryCandidate]) -> str:
    data = [
        {
            "draft": item.draft.model_dump(mode="json"),
            "explicit": item.explicit,
            "rationale": item.rationale,
            "evidence_event_ids": [str(eid) for eid in item.evidence_event_ids],
            "auto_commit": item.auto_commit,
            "requires_review": item.requires_review,
        }
        for item in candidates
    ]
    return json.dumps(data, ensure_ascii=False)


def deserialize_candidates(raw_json: str) -> list[ExtractedMemoryCandidate]:
    data = cast(list[dict[str, object]], json.loads(raw_json))
    result: list[ExtractedMemoryCandidate] = []
    for item in data:
        draft_dict = cast(dict[str, object], item["draft"])
        evidence_ids = tuple(
            UUID(str(eid)) for eid in cast(list[object], item.get("evidence_event_ids", []))
        )
        result.append(
            ExtractedMemoryCandidate(
                draft=MemoryRecordDraft.model_validate(draft_dict),
                explicit=bool(item.get("explicit", False)),
                rationale=str(item.get("rationale", "")),
                evidence_event_ids=evidence_ids,
                auto_commit=bool(item.get("auto_commit", False)),
                requires_review=bool(item.get("requires_review", False)),
            )
        )
    return result


@dataclass(frozen=True, slots=True)
class UserTurnMemoryObservation:
    session_id: UUID
    turn_id: UUID
    source_event_id: UUID
    character_id: str
    text: str
    user_scope: str = "local"


@dataclass(slots=True)
class _ActiveProjection:
    character_id: str
    user_scope: str
    task: asyncio.Task[list[MemoryProposal]]


class MemoryService:
    def __init__(
        self,
        repository: MemoryRepository,
        publisher: EventPublisher,
        *,
        semantic_index: SemanticMemoryIndex | None = None,
        temporal_graph: TemporalMemoryGraph | None = None,
        models: ModelConfigurationService | None = None,
        spoken_repository: SpokenMemoryRepository | None = None,
    ) -> None:
        self._repository = repository
        self._publisher = publisher
        self.knowledge_forget: (
            collections.abc.Callable[[UUID, UUID, str], collections.abc.Awaitable[int]] | None
        ) = None
        self.knowledge_conflict: (
            collections.abc.Callable[[UUID, MemoryRecordDraft], collections.abc.Awaitable[bool]]
            | None
        ) = None
        self.knowledge_supersede: (
            collections.abc.Callable[
                [UUID, UUID, MemoryRecordDraft], collections.abc.Awaitable[None]
            ]
            | None
        ) = None
        self.knowledge_epoch = 0
        self._own_knowledge_epochs: dict[UUID, tuple[int, int]] = {}
        self.knowledge_recall: (
            collections.abc.Callable[
                [UUID, str, int], collections.abc.Awaitable[list[KnowledgeExcerpt]]
            ]
            | None
        ) = None
        self._extractor = DeterministicMemoryExtractor()
        self._policy = MemoryPolicy()
        self._semantic_index = semantic_index or NullSemanticMemoryIndex()
        self._temporal_graph = temporal_graph or NullTemporalMemoryGraph()
        self._inference = LlmMemoryCandidateExtractor(models) if models else None
        self._spoken_repository = spoken_repository
        self._spoken_apply_lock = asyncio.Lock()
        self._retriever = MemoryRetriever(
            repository,
            self._policy,
            self._semantic_index,
            self._temporal_graph,
        )
        self._projection_queue: asyncio.Queue[None] = asyncio.Queue(maxsize=_PROJECTION_QUEUE_SIZE)
        self._projection_worker: asyncio.Task[None] | None = None
        self._active_projection: _ActiveProjection | None = None
        self._context_epoch = 0
        self._namespace_epochs: dict[str, int] = {}
        self._projection_stopping = False
        self._context_consumers: dict[
            UUID, tuple[frozenset[str], Callable[[], Awaitable[None]]]
        ] = {}

    def register_context_consumer(
        self, namespaces: Sequence[str], revoke: Callable[[], Awaitable[None]]
    ) -> Callable[[], None]:
        """Revoke retained provider context synchronously before destructive memory edits."""
        token = uuid4()
        self._context_consumers[token] = (frozenset(namespaces), revoke)

        def unregister() -> None:
            self._context_consumers.pop(token, None)

        return unregister

    def context_revision(self, namespaces: Sequence[str]) -> tuple[int, ...]:
        return (self._context_epoch, *(self._namespace_epochs.get(ns, 0) for ns in namespaces))

    def context_guard(self, character_id: str, user_scope: str) -> Callable[[], bool]:
        """Capture the session's memory revision before asynchronous retrieval."""
        namespaces = _namespaces(character_id, user_scope)
        revision = self.context_revision(namespaces)
        return lambda: self.context_revision(namespaces) == revision

    async def _revoke_context(self, namespaces: Sequence[str] | None = None) -> None:
        if namespaces is None:
            self._context_epoch += 1
        else:
            for namespace in namespaces:
                self._namespace_epochs[namespace] = self._namespace_epochs.get(namespace, 0) + 1
        for token, (owned, revoke) in tuple(self._context_consumers.items()):
            if namespaces is None or owned.intersection(namespaces):
                await revoke()
                self._context_consumers.pop(token, None)

    def set_spoken_repository(self, repository: SpokenMemoryRepository) -> None:
        self._spoken_repository = repository

    @property
    def projection_running(self) -> bool:
        worker = self._projection_worker
        return worker is not None and not worker.done()

    async def namespaces_for_session(
        self, session_id: UUID, character_id: str | None = None
    ) -> list[str]:
        actual_character, user_scope = await self._repository.session_scope(session_id)
        if character_id is not None and actual_character != character_id:
            raise ValueError("memory session character mismatch")
        return _namespaces(actual_character, user_scope)

    async def _assert_visible(self, session_id: UUID, namespace: str) -> None:
        if namespace not in await self.namespaces_for_session(session_id):
            raise KeyError("memory is outside the current conversation scope")

    async def start(self) -> None:
        if self._projection_worker is not None and not self._projection_worker.done():
            return
        self._projection_stopping = False
        if await self._repository.recover_projections():
            self._projection_queue.put_nowait(None)
        self._projection_worker = asyncio.create_task(
            self._run_projection_worker(), name="memory-projection-worker"
        )

    async def stop(self) -> None:
        self._projection_stopping = True
        worker = self._projection_worker
        if worker is not None and not worker.done():
            worker.cancel("runtime_stopping")
            await asyncio.gather(worker, return_exceptions=True)
        self._projection_worker = None
        self._active_projection = None
        while True:
            try:
                self._projection_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            else:
                self._projection_queue.task_done()

    async def enqueue_user_turn(self, observation: UserTurnMemoryObservation) -> bool:
        character_id, _ = await self._repository.session_scope(observation.session_id)
        if character_id != observation.character_id:
            raise ValueError("memory observation character mismatch")
        if not self.projection_running or self._projection_stopping:
            raise RuntimeError("memory projection worker is not running")
        # The durable FIFO owns work. The bounded queue only wakes its single consumer.
        deferred = self._projection_queue.full()
        if not await self._repository.enqueue_projection(
            observation.source_event_id,
            observation.session_id,
            observation.turn_id,
            deferred=deferred,
        ):
            return False
        if not self._projection_queue.full():
            self._projection_queue.put_nowait(None)
        if deferred:
            logger.warning(
                "memory projection deferred queue_full source=%s", observation.source_event_id
            )
        return not deferred

    def parse_explicit_command(self, text: str) -> ExplicitMemoryCommand | None:
        return self._extractor.parse_explicit_command(text)

    async def source_event_exists(self, event_id: UUID) -> bool:
        return await self._repository.event_exists(event_id)

    async def observe_user_turn(
        self,
        session_id: UUID,
        turn_id: UUID,
        source_event_id: UUID,
        character_id: str,
        text: str,
        *,
        background: bool = False,
    ) -> list[MemoryProposal]:
        namespaces = await self.namespaces_for_session(session_id, character_id)
        evidence = await self._repository.event_evidence(source_event_id)
        if evidence is None:
            raise ValueError("memory source event disappeared")
        if evidence.session_id != session_id:
            raise ValueError("memory source session mismatch")
        scene_subject = (
            f"participant:{evidence.identity.participant_id}"
            if evidence.identity is not None and evidence.identity.scene_id is not None
            else None
        )
        if evidence.event_type not in {"user.turn_committed", "agent.group_evidence"} or (
            evidence.turn_id is not None and evidence.turn_id != turn_id
        ):
            raise ValueError("memory source is not this committed user turn")
        text = evidence.source_text or ""
        command = self.parse_explicit_command(text)
        if command is not None and command.operation == "forget":
            await self.forget_matching(
                session_id,
                turn_id,
                source_event_id,
                command.content,
                namespaces,
                subject_id=scene_subject,
            )
            if background:
                await self._repository.finish_projection(source_event_id, "completed")
            return []
        content = command.content if command is not None else text
        explicit = command is not None and command.operation == "remember"
        fragments = scene_statement_fragments(content) if scene_subject is not None else (content,)
        candidates = [
            candidate
            for fragment in fragments
            if (
                candidate := self._extractor.extract(
                    fragment,
                    namespace=namespaces[0],
                    observed_at=evidence.occurred_at,
                    explicit=explicit,
                )
            )
            is not None
        ]
        preceding_assistant = None
        if not explicit:
            uptake_kind, _threshold = classify_uptake(text)
            preceding_assistant = (
                await self._repository.get_preceding_presented_assistant(source_event_id)
                if uptake_kind is not None
                else None
            )
            if preceding_assistant and not await self._repository.event_evidence(
                preceding_assistant.event_id
            ):
                preceding_assistant = None
            deterministic_shared_joke = extract_explicit_quoted_shared_joke(
                user_text=text,
                preceding_assistant=preceding_assistant,
                source_event_id=source_event_id,
                namespace=namespaces[0],
                observed_at=evidence.occurred_at,
            )
            if deterministic_shared_joke is not None:
                candidates.append(deterministic_shared_joke)
        error_code = None
        if self._inference is not None and not explicit:
            preceding_text = (
                preceding_assistant.presented_text if preceding_assistant is not None else None
            )
            related = await self._repository.search_fts(content, namespaces, limit=12)
            try:
                raw_inferred = await self._inference.extract(
                    content,
                    namespace=namespaces[0],
                    observed_at=evidence.occurred_at,
                    related=[item.record for item in related],
                    preceding_assistant_text=preceding_text,
                )
            except Exception as error:
                error_code = extraction_failure_code(error)
                logger.warning(
                    "memory extraction provider failed",
                    extra={"source_event_id": str(source_event_id), "error": error_code},
                )
                raw_inferred = []
            for item in raw_inferred:
                if is_shared_joke_draft(item.draft):
                    validated = validate_and_transform_shared_joke(
                        item,
                        user_text=text,
                        preceding_assistant=preceding_assistant,
                        source_event_id=source_event_id,
                    )
                    if validated is not None:
                        candidates.append(validated)
                else:
                    # Text equality cannot ground a model-selected value, polarity,
                    # predicate or subject. A rule-derived fact owns its source clause.
                    if any(
                        _normalize(c.draft.text) == _normalize(item.draft.text) for c in candidates
                    ):
                        continue
                    draft = item.draft
                    if scene_subject is None and (
                        draft.subject_id != "user"
                        or not is_grounded_first_person(draft.text, content)
                    ):
                        draft = draft.model_copy(update={"subject_id": None})
                    candidates.append(
                        replace(item, draft=draft, explicit=False, requires_review=True)
                    )
        unique: dict[tuple[str, str | None, str], ExtractedMemoryCandidate] = {}
        for item in candidates:
            unique.setdefault(
                (item.draft.kind, item.draft.predicate, _normalize(item.draft.text)), item
            )
        proposals = [
            await self._process_candidate(session_id, turn_id, source_event_id, item)
            for item in unique.values()
        ]
        outcome: ProjectionOutcome = (
            "failed" if error_code else "completed" if proposals else "no_facts"
        )
        if background:
            await self._repository.finish_projection(source_event_id, outcome, error_code)
        await self._emit(
            session_id,
            turn_id,
            "memory.extraction_completed",
            {
                "outcome": outcome,
                "error_code": error_code,
                "candidate_count": len(unique),
                "proposal_ids": [str(item.proposal_id) for item in proposals],
                "model_assisted": self._inference is not None and not explicit,
            },
            causation_id=source_event_id,
        )
        return proposals

    async def decide_proposal(
        self, session_id: UUID, proposal_id: UUID, decision: Literal["accept", "reject"]
    ) -> MemoryProposal:
        proposal = await self._repository.get_proposal(proposal_id)
        if proposal is None:
            raise KeyError(f"unknown memory proposal {proposal_id}")
        if proposal.candidate is None:
            raise KeyError("proposal has no visible candidate")
        await self._assert_visible(session_id, proposal.candidate.namespace)
        if proposal.status != "pending":
            raise RuntimeError(f"memory proposal is already {proposal.status}")
        now = datetime.now(UTC)
        if decision == "reject":
            decided = await self._repository.decide_proposal(proposal_id, "rejected", now)
            if not decided:
                raise RuntimeError("memory proposal was already decided concurrently")
            rejected_proposal = proposal.model_copy(
                update={
                    "status": "rejected",
                    "decided_at": now,
                    "decision_basis": "human",
                    "policy_version": None,
                }
            )
            await self._emit(
                session_id,
                None,
                "memory.proposed",
                {"proposal_id": str(proposal_id), "decision": "rejected"},
            )
            return rejected_proposal
        extracted = ExtractedMemoryCandidate(
            draft=proposal.candidate,
            explicit=True,
            rationale=proposal.rationale,
        )
        if self._policy.decide_write(extracted, confirmed=True) is not MemoryWriteDecision.COMMIT:
            raise RuntimeError("memory proposal is not permitted by policy")

        draft = proposal.candidate
        record, sources, target_pin = await self._prepare_record(session_id, proposal, draft, now)
        accepted_ok = await self._repository.accept_proposal_atomically(
            proposal_id=proposal_id,
            record=record,
            sources=sources,
            supersede_target=proposal.target_memory_id,
            expected_target_pin=target_pin,
            decided_at=now,
        )
        if not accepted_ok:
            raise RuntimeError("memory proposal was already decided concurrently")

        if self.knowledge_supersede is not None:
            await self.knowledge_supersede(session_id, proposal.proposal_id, draft)
        await self._publish_commit(session_id, record, sources[0])
        return proposal.model_copy(
            update={
                "status": "accepted",
                "decided_at": now,
                "decision_basis": "human",
                "policy_version": None,
            }
        )

    async def correct(self, session_id: UUID, memory_id: UUID, text: str) -> MemoryRecord:
        current = await self._repository.get(memory_id)
        if current is None or current.state != "active":
            raise KeyError(f"active memory not found: {memory_id}")
        await self._assert_visible(session_id, current.namespace)
        await self._revoke_context([current.namespace])
        management_event = await self._emit(
            session_id,
            None,
            "memory.proposed",
            {"operation": "correct", "target_memory_id": str(memory_id)},
        )
        extracted = self._extractor.extract(
            text,
            namespace=current.namespace,
            observed_at=management_event.occurred_at,
            explicit=True,
        )
        if extracted is None:
            raise ValueError("corrected memory text must not be blank")
        extracted = replace(
            extracted, draft=extracted.draft.model_copy(update={"subject_id": current.subject_id})
        )
        corrected_id = uuid4()
        proposal = await self._process_candidate(
            session_id,
            None,
            management_event.event_id,
            extracted,
            target_override=memory_id,
            memory_id_override=corrected_id,
        )
        if proposal.status != "accepted":
            raise RuntimeError("sensitive corrections require proposal confirmation")
        corrected = await self._repository.get(corrected_id)
        if corrected is None or corrected.state != "active":
            raise RuntimeError("corrected memory is no longer active")
        return corrected

    async def set_pinned(self, session_id: UUID, memory_id: UUID, pinned: bool) -> MemoryRecord:
        current = await self._repository.get(memory_id)
        if current is None:
            raise KeyError("memory not found")
        await self._assert_visible(session_id, current.namespace)
        record = await self._repository.set_pinned(memory_id, pinned, datetime.now(UTC))
        if record is None:
            raise KeyError(f"active memory not found: {memory_id}")
        await self._emit(
            session_id,
            None,
            "memory.committed",
            {"memory_id": str(memory_id), "pinned": pinned, "policy": "user_management"},
        )
        return record

    async def forget(
        self,
        session_id: UUID,
        memory_id: UUID,
        *,
        turn_id: UUID | None = None,
        causation_id: UUID | None = None,
    ) -> bool:
        record = await self._repository.get(memory_id)
        if record is None:
            return False
        await self._assert_visible(session_id, record.namespace)
        await self._revoke_context([record.namespace])
        changed = await self._repository.tombstone(memory_id, datetime.now(UTC))
        if changed:
            await self._semantic_index.delete(memory_id)
            await self._temporal_graph.delete(memory_id)
            await self._emit(
                session_id,
                turn_id,
                "memory.tombstoned",
                {"memory_id": str(memory_id), "policy": "explicit"},
                causation_id=causation_id,
            )
        return changed

    async def forget_matching(
        self,
        session_id: UUID,
        turn_id: UUID,
        source_event_id: UUID,
        query: str,
        namespaces: list[str],
        *,
        subject_id: str | None = None,
    ) -> int:
        evidence = await self._repository.event_evidence(source_event_id)
        if evidence is None or evidence.session_id != session_id:
            raise ValueError("memory source session mismatch")
        if evidence.identity is not None and evidence.identity.scene_id is not None:
            subject_id = f"participant:{evidence.identity.participant_id}"
        hits = await self._repository.search_fts(query, namespaces, limit=20, subject_id=subject_id)
        count = (
            await self.knowledge_forget(session_id, source_event_id, query)
            if self.knowledge_forget is not None and subject_id is None
            else 0
        )
        # Broad FTS overlap is useful for recall but cannot authorize deletion.
        needle = _normalize(query).rstrip("。.!！")
        for hit in hits:
            if (
                not needle
                or needle not in _normalize(hit.record.text)
                or hit.record.observed_at > evidence.occurred_at
            ):
                continue
            if subject_id is not None and hit.record.subject_id != subject_id:
                continue
            if await self.forget(
                session_id,
                hit.record.memory_id,
                turn_id=turn_id,
                causation_id=source_event_id,
            ):
                count += 1
        return count

    async def identify_external_fact(self, session_id: UUID, text: str) -> JsonObject | None:
        namespaces = await self.namespaces_for_session(session_id)
        candidate = self._extractor.extract(
            text, namespace=namespaces[0], observed_at=datetime.now(UTC)
        )
        if (
            candidate is None
            or not is_first_person_statement(text)
            or contains_sensitive_text(text)
            or candidate.draft.kind not in {"semantic.fact", "semantic.preference"}
            or candidate.draft.predicate is None
        ):
            return None
        return {"predicate": candidate.draft.predicate, "value": candidate.draft.value}

    async def grade_external_fact(self, session_id: UUID, text: str) -> JsonObject | None:
        namespaces = await self.namespaces_for_session(session_id)
        candidate = self._extractor.extract(
            text, namespace=namespaces[0], observed_at=datetime.now(UTC)
        )
        if (
            candidate is None
            or not is_first_person_statement(text)
            or contains_sensitive_text(text)
            or candidate.draft.kind not in {"semantic.fact", "semantic.preference"}
            or candidate.draft.predicate is None
        ):
            return None
        predicate = candidate.draft.predicate
        subject = candidate.draft.subject_id
        if subject is None:
            return None
        candidate = replace(candidate, grounded=True, auto_commit=True)
        if self._policy.decide_write(candidate) is not MemoryWriteDecision.COMMIT:
            return None
        for namespace in namespaces:
            existing = await self._repository.find_identity(namespace, subject, predicate)
            if any(record.value != candidate.draft.value for record in existing):
                return None
            if await self._repository.find_tombstoned_identity(namespace, subject, predicate):
                return None
        return {"predicate": candidate.draft.predicate, "value": candidate.draft.value}

    def invalidate_knowledge(self) -> None:
        self.knowledge_epoch += 1

    def accept_own_knowledge_update(self, generation: UUID, before: int, after: int) -> None:
        previous = self._own_knowledge_epochs.get(generation)
        self._own_knowledge_epochs[generation] = (
            previous[0] if previous and previous[1] == before else before,
            after,
        )
        while len(self._own_knowledge_epochs) > 128:
            self._own_knowledge_epochs.pop(next(iter(self._own_knowledge_epochs)))

    def release_generation_context(self, generation: UUID) -> None:
        self._own_knowledge_epochs.pop(generation, None)

    def ensure_context_current(
        self, packet: MemoryContextPacket, generation: UUID | None = None
    ) -> None:
        own = self._own_knowledge_epochs.get(generation) if generation else None
        accepted = own == (packet.knowledge_epoch, self.knowledge_epoch)
        if (
            packet.knowledge_evidence
            and packet.knowledge_epoch != self.knowledge_epoch
            and not accepted
        ):
            raise RuntimeError("knowledge_context_changed")

    async def retrieve_context(
        self,
        session_id: UUID,
        turn_id: UUID,
        character_id: str,
        query: str,
        *,
        token_budget: int = 700,
        limit: int = 12,
        include_knowledge: bool = True,
    ) -> MemoryContextPacket:
        packet = await self._retriever.retrieve_context(
            query,
            await self.namespaces_for_session(session_id, character_id),
            token_budget=token_budget,
            limit=limit,
        )
        excerpts = (
            packet.pinned_facts
            + packet.recent_episodes
            + packet.relevant_memories
            + packet.open_commitments
            + packet.relationship_context
        )
        if excerpts:
            await self._emit(
                session_id,
                turn_id,
                "memory.recalled",
                {
                    "memory_ids": [str(item.memory_id) for item in excerpts],
                    "scores": [round(item.relevance, 4) for item in excerpts],
                    "count": len(excerpts),
                    "token_budget_used": packet.token_budget_used,
                },
            )
        if include_knowledge and self.knowledge_recall is not None:
            epoch = self.knowledge_epoch
            try:
                async with asyncio.timeout(2):
                    # Retrieval is budgeted in characters. The prompt compiler
                    # independently accounts for the full serialized envelope.
                    remaining = max(0, token_budget - packet.token_budget_used)
                    evidence = await self.knowledge_recall(session_id, query, remaining)
                if epoch != self.knowledge_epoch:
                    evidence = []
                packet = packet.model_copy(
                    update={
                        "knowledge_evidence": evidence,
                        "token_budget_used": packet.token_budget_used
                        + sum(len(item.text) for item in evidence),
                        "knowledge_epoch": epoch,
                    }
                )
            except asyncio.CancelledError:
                raise
            except Exception as error:
                logger.info("memory.knowledge_recall_degraded type=%s", type(error).__name__)
        return packet

    async def extract_spoken_candidates(
        self,
        *,
        source_event_id: UUID,
        session_id: UUID,
        character_id: str,
        spoken_text: str,
    ) -> list[ExtractedMemoryCandidate]:
        if self._inference is None or not spoken_text.strip():
            return []
        evidence = await self._repository.event_evidence(source_event_id)
        if (
            evidence is None
            or evidence.event_type != "assistant.spoken_text_committed"
            or evidence.session_id != session_id
            or not evidence.source_text
        ):
            raise ValueError("shared memory requires spoken-text evidence")
        spoken_text = evidence.source_text
        namespaces = await self.namespaces_for_session(session_id, character_id)
        related = await self._repository.search_fts(spoken_text, namespaces, limit=12)
        candidates = await self._inference.extract(
            f"The user actually heard the character say: {spoken_text}",
            namespace=namespaces[0],
            observed_at=evidence.occurred_at,
            related=[item.record for item in related],
        )
        return [
            item
            for item in candidates
            if item.draft.kind in {"episodic.shared_event", "relationship.signal"}
            and not is_shared_joke_draft(item.draft)
        ]

    async def apply_spoken_candidates(
        self,
        *,
        session_id: UUID,
        turn_id: UUID,
        source_event_id: UUID,
        character_id: str,
        candidates: Sequence[ExtractedMemoryCandidate],
        start_index: int = 0,
        on_candidate_applied: Callable[[int], Awaitable[None]] | None = None,
    ) -> list[MemoryProposal]:
        async with self._spoken_apply_lock:
            evidence = await self._repository.event_evidence(source_event_id)
            if evidence is None:
                return []
            if self._spoken_repository is not None and await self._spoken_repository.is_scope_reset(
                character_id,
                evidence.occurred_at,
                (await self._repository.session_scope(session_id))[1],
            ):
                return []
            proposals: list[MemoryProposal] = []
            for c_idx in range(start_index, len(candidates)):
                item = candidates[c_idx]
                await self._assert_visible(session_id, item.draft.namespace)
                prop_id = uuid5(source_event_id, f"spoken:proposal:{c_idx}")
                mem_id = uuid5(source_event_id, f"spoken:memory:{c_idx}")
                src_id = uuid5(source_event_id, f"spoken:source:{c_idx}:{source_event_id}")
                proposal = await self._process_candidate(
                    session_id,
                    turn_id,
                    source_event_id,
                    item,
                    proposal_id_override=prop_id,
                    memory_id_override=mem_id,
                    source_id_override=src_id,
                )
                proposals.append(proposal)
                if on_candidate_applied is not None:
                    await on_candidate_applied(c_idx)
            return proposals

    async def observe_assistant_spoken(
        self,
        session_id: UUID,
        turn_id: UUID,
        source_event_id: UUID,
        character_id: str,
        spoken_text: str,
        *,
        raise_on_error: bool = False,
    ) -> list[MemoryProposal]:
        try:
            candidates = await self.extract_spoken_candidates(
                source_event_id=source_event_id,
                session_id=session_id,
                character_id=character_id,
                spoken_text=spoken_text,
            )
        except Exception as error:
            logger.warning(
                "shared memory extraction provider failed",
                extra={"source_event_id": str(source_event_id), "error": type(error).__name__},
            )
            if raise_on_error:
                raise
            return []

        return await self.apply_spoken_candidates(
            session_id=session_id,
            turn_id=turn_id,
            source_event_id=source_event_id,
            character_id=character_id,
            candidates=candidates,
        )

    async def list(
        self,
        *,
        include_tombstoned: bool = False,
        namespace: str | None = None,
        kind: str | None = None,
        sensitivity: str | None = None,
        session_id: UUID | None = None,
    ) -> list[MemoryRecord]:
        allowed = await self.namespaces_for_session(session_id) if session_id else None
        records = await self._repository.list_records(
            include_tombstoned=include_tombstoned,
            namespace=namespace,
            kind=kind,
            sensitivity=sensitivity,
            namespaces=allowed,
        )
        return [
            record
            for record in records
            if (
                record.namespace in allowed
                if allowed is not None
                else self._is_owner_namespace(record.namespace)
            )
        ]

    @staticmethod
    def _is_owner_namespace(namespace: str) -> bool:
        return namespace == "user/local/global" or namespace.endswith("/user/local")

    async def proposal_evidence(self, session_id: UUID, proposal_id: UUID) -> list[JsonObject]:
        proposal = await self._repository.get_proposal(proposal_id)
        if proposal is None or proposal.candidate is None:
            raise KeyError("proposal_not_found")
        await self._assert_visible(session_id, proposal.candidate.namespace)
        result: list[JsonObject] = []
        for identifier in proposal.evidence_event_ids:
            item = await self._repository.event_evidence(identifier)
            if item is not None:
                result.append(
                    {
                        "reference": str(identifier),
                        "text": item.source_text or "",
                        "occurred_at": item.occurred_at.isoformat(),
                        "event_type": item.event_type,
                    }
                )
        return result

    async def list_proposals(
        self, *, status: str | None = None, session_id: UUID | None = None
    ) -> list[MemoryProposal]:
        allowed = await self.namespaces_for_session(session_id) if session_id else None
        proposals = await self._repository.list_proposals(status=status, namespaces=allowed)
        return [
            p
            for p in proposals
            if p.candidate is not None
            and (
                p.candidate.namespace in allowed
                if allowed is not None
                else self._is_owner_namespace(p.candidate.namespace)
            )
        ]

    async def list_sources(
        self, memory_id: UUID, *, session_id: UUID | None = None
    ) -> list[MemorySource]:
        record = await self._repository.get(memory_id)
        if record is None:
            raise KeyError("memory not found")
        if session_id is not None:
            await self._assert_visible(session_id, record.namespace)
        elif not self._is_owner_namespace(record.namespace):
            raise KeyError("memory not found")
        return await self._repository.list_sources(memory_id)

    async def clear_all(self) -> int:
        await self._revoke_context()
        async with self._spoken_apply_lock:
            now = datetime.now(UTC)
            await self._repository.record_scope_reset("__all__", now)
            if self._spoken_repository is not None:
                await self._spoken_repository.clear_all_facts()
            await self._invalidate_all_projections()
            records = await self._repository.list_records(include_tombstoned=True, limit=500)
            removed = await self._repository.clear_all()
            for record in records:
                await self._semantic_index.delete(record.memory_id)
                await self._temporal_graph.delete(record.memory_id)
            return removed

    async def clear_scope(self, character_id: str, user_scope: str = "local") -> int:
        """Clear durable memory for one character/user pair and its pending projections."""

        namespace = await self.prepare_scope_reset(character_id, user_scope)
        removed = await self._repository.clear_scope(namespace)
        await self.finalize_scope_reset(removed)
        return len(removed)

    async def prepare_scope_reset(
        self, character_id: str, user_scope: str, *, persist_reset: bool = True
    ) -> str:
        """Fence stale background projections before an atomic reset transaction."""

        await self._revoke_context(_namespaces(character_id, user_scope))
        async with self._spoken_apply_lock:
            now = datetime.now(UTC)
            if persist_reset:
                await self._repository.record_scope_reset(character_id, now, user_scope)
                if self._spoken_repository is not None:
                    await self._spoken_repository.clear_scope_facts(character_id, user_scope)
            await self._invalidate_scope_projections(character_id, user_scope)
            return character_memory_namespace(character_id, user_scope)

    async def finalize_scope_reset(self, memory_ids: tuple[UUID, ...] | list[UUID]) -> None:
        """Remove replaceable indexes after the durable truth transaction commits."""

        for memory_id in memory_ids:
            try:
                await self._semantic_index.delete(memory_id)
                await self._temporal_graph.delete(memory_id)
            except Exception:
                logger.exception("failed to discard projection for reset memory %s", memory_id)

    async def _invalidate_all_projections(self) -> None:
        active = self._active_projection
        if active is not None and not active.task.done():
            active.task.cancel("all_memory_reset")
            await asyncio.gather(active.task, return_exceptions=True)

    async def _invalidate_scope_projections(self, character_id: str, user_scope: str) -> None:
        active = self._active_projection
        if (
            active is not None
            and not active.task.done()
            and active.character_id == character_id
            and active.user_scope == user_scope
        ):
            active.task.cancel("memory_scope_reset")
            await asyncio.gather(active.task, return_exceptions=True)

    async def _run_projection_worker(self) -> None:
        while not self._projection_stopping:
            await self._projection_queue.get()
            try:
                while (source_id := await self._repository.claim_projection()) is not None:
                    try:
                        await self._project_turn(source_id)
                    except Exception:
                        await self._repository.finish_projection(
                            source_id, "failed", "projection_error"
                        )
                        logger.error("background memory projection failed source=%s", source_id)
                    if self._projection_stopping or not self._projection_queue.empty():
                        break
            finally:
                self._projection_queue.task_done()

    async def _project_turn(self, source_id: UUID) -> None:
        event = await self._repository.event_evidence(source_id)
        if event is None or event.turn_id is None or event.event_type != "user.turn_committed":
            await self._repository.finish_projection(source_id, "skipped", "source_unavailable")
            return
        character_id, scope = await self._repository.session_scope(event.session_id)
        task = asyncio.create_task(
            self.observe_user_turn(
                event.session_id,
                event.turn_id,
                source_id,
                character_id,
                event.source_text or "",
                background=True,
            ),
            name=f"memory-projection-{event.turn_id}",
        )
        self._active_projection = _ActiveProjection(character_id, scope, task)
        try:
            await task
        except asyncio.CancelledError:
            worker = asyncio.current_task()
            if self._projection_stopping or (worker is not None and worker.cancelling()):
                raise
            await self._repository.finish_projection(source_id, "skipped", "cancelled")
        finally:
            self._active_projection = None

    async def _process_candidate(
        self,
        session_id: UUID,
        turn_id: UUID | None,
        source_event_id: UUID,
        extracted: ExtractedMemoryCandidate,
        *,
        target_override: UUID | None = None,
        proposal_id_override: UUID | None = None,
        memory_id_override: UUID | None = None,
        source_id_override: UUID | None = None,
    ) -> MemoryProposal:
        now = datetime.now(UTC)
        evidence = await self._repository.event_evidence(source_event_id)
        if evidence is None:
            raise ValueError("memory source event disappeared")
        if evidence.session_id != session_id:
            raise ValueError("memory source session mismatch")
        if (
            evidence.identity is not None
            and evidence.identity.scene_id is not None
            and evidence.event_type in {"user.turn_committed", "agent.group_evidence"}
        ):
            subject = f"participant:{evidence.identity.participant_id}"
            source_text = evidence.source_text or ""
            command = self.parse_explicit_command(source_text)
            content = command.content if command is not None else source_text
            first_person = is_grounded_first_person(extracted.draft.text, content)
            model_subject_allowed = extracted.draft.subject_id in {None, "user", subject}
            extracted = replace(
                extracted,
                draft=extracted.draft.model_copy(
                    update={
                        "subject_id": subject if first_person and model_subject_allowed else None
                    }
                ),
                requires_review=extracted.requires_review
                or not (first_person and model_subject_allowed),
            )
        elif (
            evidence.identity is not None
            and evidence.identity.scene_id is not None
            and evidence.event_type == "assistant.spoken_text_committed"
        ):
            # Spoken character output is not a member's first-person evidence.
            # A model-selected participant must never become a trusted subject.
            extracted = replace(
                extracted,
                draft=extracted.draft.model_copy(update={"subject_id": None}),
                requires_review=True,
            )
        draft = extracted.draft
        await self._assert_visible(session_id, draft.namespace)
        if target_override is not None:
            await self._assert_conversational_target(evidence, draft, target_override)
        evidence_ids = tuple(dict.fromkeys((source_event_id, *extracted.evidence_event_ids)))
        await self._validate_scene_evidence(evidence, evidence_ids)

        if proposal_id_override is not None:
            existing = await self._repository.get_proposal(proposal_id_override)
            if existing is not None:
                if existing.status == "accepted" and memory_id_override is not None:
                    rec = await self._repository.get(memory_id_override)
                    if rec is None:
                        await self._commit_proposal(
                            session_id,
                            existing,
                            trusted_source_event_id=source_event_id,
                            memory_id_override=memory_id_override,
                            source_id_override=source_id_override,
                        )
                return existing

        identities = (
            await self._repository.find_identity(draft.namespace, draft.subject_id, draft.predicate)
            if target_override is None and draft.subject_id and draft.predicate
            else []
        )
        exact = await self._repository.find_exact(
            draft.namespace, _normalize(draft.text), subject_id=draft.subject_id
        )
        active = identities[0] if identities else None
        stale = active is not None and draft.observed_at < active.observed_at
        match = exact or (active if active and _same_fact(active, draft) else None)
        if target_override is None and (match or stale):
            existing_fact = match or active
            assert existing_fact is not None
            proposal = MemoryProposal(
                proposal_id=proposal_id_override or uuid4(),
                operation="ignore",
                candidate=draft,
                target_memory_id=existing_fact.memory_id,
                evidence_event_ids=list(evidence_ids),
                confidence=extracted.draft.confidence,
                rationale="older than active memory" if stale else "duplicate active memory",
                status="ignored",
                created_at=now,
                decided_at=now,
            )
            source = None
            if (
                not stale
                and not extracted.requires_review
                and _same_fact(existing_fact, draft)
                and evidence.event_type in {"user.turn_committed", "agent.group_evidence"}
                and draft.sensitivity == existing_fact.sensitivity
                and self._policy.allow_retrieval(draft.sensitivity)
            ):
                source = _memory_source(existing_fact.memory_id, evidence, now)
            await self._repository.save_proposal(proposal, corroborating_source=source)
            return proposal

        tombstone = await self._repository.find_tombstone(
            draft.namespace, _normalize(draft.text), subject_id=draft.subject_id
        )
        if tombstone is not None and target_override is None:
            proposal = MemoryProposal(
                proposal_id=proposal_id_override or uuid4(),
                operation="ignore",
                candidate=draft,
                target_memory_id=tombstone.memory_id,
                evidence_event_ids=list(evidence_ids),
                confidence=extracted.draft.confidence,
                rationale="tombstoned memory; respecting forgetting fence",
                status="ignored",
                created_at=now,
                decided_at=now,
            )
            await self._repository.save_proposal(proposal)
            return proposal

        target = target_override
        if target is None and draft.subject_id and draft.predicate:
            if identities and draft.predicate.startswith("shared_joke."):
                proposal = MemoryProposal(
                    proposal_id=proposal_id_override or uuid4(),
                    operation="ignore",
                    candidate=draft,
                    target_memory_id=identities[0].memory_id,
                    evidence_event_ids=list(evidence_ids),
                    confidence=extracted.draft.confidence,
                    rationale="duplicate active shared joke",
                    status="ignored",
                    created_at=now,
                    decided_at=now,
                )
                await self._repository.save_proposal(proposal)
                return proposal
            if not identities:
                tombstoned_identities = await self._repository.find_tombstoned_identity(
                    draft.namespace, draft.subject_id, draft.predicate
                )
                if tombstoned_identities:
                    proposal = MemoryProposal(
                        proposal_id=proposal_id_override or uuid4(),
                        operation="ignore",
                        candidate=draft,
                        target_memory_id=tombstoned_identities[0].memory_id,
                        evidence_event_ids=list(evidence_ids),
                        confidence=extracted.draft.confidence,
                        rationale="tombstoned identity; respecting forgetting fence",
                        status="ignored",
                        created_at=now,
                        decided_at=now,
                    )
                    await self._repository.save_proposal(proposal)
                    return proposal
            target = identities[0].memory_id if identities else None

        operation: Literal["add", "supersede"] = "supersede" if target else "add"
        if (
            operation == "add"
            and evidence.event_type == "user.turn_committed"
            and evidence.source_text
            and evidence.identity is not None
            and evidence.identity.memory_scope == "local"
            and draft.text.strip() == evidence.source_text.strip()
            and is_first_person_statement(draft.text)
            and draft.subject_id == "user"
            and not extracted.requires_review
            and not contains_sensitive_text(draft.text)
        ):
            extracted = replace(extracted, grounded=True, auto_commit=True)
        if self.knowledge_conflict is not None and await self.knowledge_conflict(session_id, draft):
            extracted = replace(
                extracted,
                requires_review=True,
                auto_commit=False,
                rationale="与已确认的个人知识或人工决定冲突，需要主人核对。",
            )
        decision = self._policy.decide_write(extracted)
        status_by_decision: dict[MemoryWriteDecision, MemoryProposalStatus] = {
            MemoryWriteDecision.COMMIT: "accepted",
            MemoryWriteDecision.REVIEW: "pending",
            MemoryWriteDecision.REJECT: "ignored",
        }
        status = status_by_decision[decision]
        proposal_id = proposal_id_override or uuid4()
        proposal = MemoryProposal(
            proposal_id=proposal_id,
            operation=operation,
            candidate=draft,
            target_memory_id=target,
            evidence_event_ids=list(evidence_ids),
            confidence=draft.confidence,
            rationale=extracted.rationale,
            status=status,
            decision_basis="explicit_command"
            if extracted.explicit
            else "policy"
            if status == "accepted"
            else None,
            policy_version="1.0" if status == "accepted" and not extracted.explicit else None,
            created_at=now,
            decided_at=now if status != "pending" else None,
        )

        if decision is MemoryWriteDecision.COMMIT:
            await self._commit_proposal(
                session_id,
                proposal,
                trusted_source_event_id=source_event_id,
                memory_id_override=memory_id_override,
                source_id_override=source_id_override,
            )
        else:
            await self._repository.save_proposal(proposal)
        await self._emit(
            session_id,
            turn_id,
            "memory.proposed",
            {
                "proposal_id": str(proposal.proposal_id),
                "operation": proposal.operation,
                "status": proposal.status,
                "kind": draft.kind,
                "sensitivity": draft.sensitivity.value,
            },
            causation_id=source_event_id,
        )
        return proposal

    async def _assert_conversational_target(
        self, evidence: MemoryEventEvidence, draft: MemoryRecordDraft, target_id: UUID
    ) -> None:
        identity = evidence.identity
        if (
            identity is None
            or identity.scene_id is None
            or evidence.event_type
            not in {
                "user.turn_committed",
                "agent.group_evidence",
                "assistant.spoken_text_committed",
            }
        ):
            return
        target = await self._repository.get(target_id)
        subject = f"participant:{identity.participant_id}"
        if (
            target is None
            or target.namespace != draft.namespace
            or target.subject_id != subject
            or draft.subject_id != subject
        ):
            raise ValueError("scene conversational memory target subject mismatch")

    async def _validate_scene_evidence(
        self, primary: MemoryEventEvidence, evidence_ids: Sequence[UUID]
    ) -> None:
        identity = primary.identity
        if identity is None or identity.scene_id is None:
            return
        if len(evidence_ids) > 16:
            raise ValueError("scene memory evidence limit exceeded")
        for event_id in evidence_ids:
            item = (
                primary
                if event_id == primary.event_id
                else await self._repository.event_evidence(event_id)
            )
            if (
                item is None
                or item.identity is None
                or (
                    item.identity.participant_id != identity.participant_id
                    or item.identity.scene_id != identity.scene_id
                    or item.identity.memory_scope != identity.memory_scope
                )
            ):
                raise ValueError("scene memory evidence speaker mismatch")

    async def _commit_proposal(
        self,
        session_id: UUID,
        proposal: MemoryProposal,
        *,
        trusted_source_event_id: UUID,
        memory_id_override: UUID | None = None,
        source_id_override: UUID | None = None,
    ) -> MemoryRecord:
        draft = proposal.candidate
        if draft is None:
            raise ValueError("committed proposal requires a candidate")
        primary_evidence = await self._repository.event_evidence(trusted_source_event_id)
        if primary_evidence is None or primary_evidence.session_id != session_id:
            raise ValueError("memory source session mismatch")
        if trusted_source_event_id not in proposal.evidence_event_ids:
            raise ValueError("memory proposal omits its trusted source")
        await self._validate_scene_evidence(primary_evidence, proposal.evidence_event_ids)
        if primary_evidence.identity is not None and primary_evidence.identity.scene_id is not None:
            if primary_evidence.event_type in {"user.turn_committed", "agent.group_evidence"}:
                source_text = primary_evidence.source_text or ""
                command = self.parse_explicit_command(source_text)
                content = command.content if command is not None else source_text
                if (
                    draft.subject_id != f"participant:{primary_evidence.identity.participant_id}"
                    or not is_grounded_first_person(draft.text, content)
                ):
                    raise ValueError("scene memory candidate lacks grounded self evidence")
            elif primary_evidence.event_type == "assistant.spoken_text_committed":
                raise ValueError("scene spoken memory requires operator review")
        await self._assert_visible(session_id, draft.namespace)
        if proposal.target_memory_id is not None:
            await self._assert_conversational_target(
                primary_evidence, draft, proposal.target_memory_id
            )
        record, sources, target_pin = await self._prepare_record(
            session_id,
            proposal,
            draft,
            datetime.now(UTC),
            memory_id_override=memory_id_override,
            source_id_override=source_id_override,
        )
        await self._repository.save_proposal_and_record_atomically(
            proposal=proposal,
            record=record,
            sources=sources,
            supersede_target=proposal.target_memory_id,
            expected_target_pin=target_pin,
        )
        await self._publish_commit(session_id, record, sources[0])
        return record

    async def _prepare_record(
        self,
        session_id: UUID,
        proposal: MemoryProposal,
        draft: MemoryRecordDraft,
        now: datetime,
        *,
        memory_id_override: UUID | None = None,
        source_id_override: UUID | None = None,
    ) -> tuple[MemoryRecord, list[MemorySource], bool | None]:
        target = None
        if proposal.target_memory_id is not None:
            target = await self._repository.get(proposal.target_memory_id)
            if target is None:
                raise KeyError("memory target not found")
            await self._assert_visible(session_id, target.namespace)
            await self._revoke_context([target.namespace])
        evidence: list[MemoryEventEvidence] = []
        for event_id in proposal.evidence_event_ids:
            item = await self._repository.event_evidence(event_id)
            if item is None:
                raise ValueError(f"memory evidence event does not exist: {event_id}")
            await self._assert_visible(item.session_id, draft.namespace)
            evidence.append(item)
        target_pin = (
            target.pinned
            if target is not None and evidence[0].event_type == "memory.proposed"
            else None
        )
        record = MemoryRecord(
            **draft.model_dump(),
            memory_id=memory_id_override or uuid4(),
            source_event_ids=[item.event_id for item in evidence],
            origin_proposal_id=proposal.proposal_id,
            valid_from=draft.observed_at,
            state="active",
            supersedes=proposal.target_memory_id,
            pinned=draft.kind == "core" or target_pin is True,
            created_at=now,
            updated_at=now,
        )
        sources = [
            _memory_source(record.memory_id, item, now, source_id_override) for item in evidence
        ]
        return record, sources, target_pin

    async def _publish_commit(
        self, session_id: UUID, record: MemoryRecord, source: MemorySource
    ) -> None:
        allowed = self._policy.allow_context(record)
        try:
            if allowed:
                await self._semantic_index.upsert(record)
        except Exception as error:
            logger.warning(
                "memory semantic indexing failed",
                extra={"memory_id": str(record.memory_id), "error": type(error).__name__},
            )
        try:
            if allowed:
                await self._temporal_graph.upsert(record)
        except Exception as error:
            logger.warning(
                "memory temporal graph indexing failed",
                extra={"memory_id": str(record.memory_id), "error": type(error).__name__},
            )
        if record.supersedes:
            try:
                await self._semantic_index.delete(record.supersedes)
                await self._temporal_graph.delete(record.supersedes)
            except Exception as error:
                logger.warning(
                    "memory superseded index cleanup failed",
                    extra={"memory_id": str(record.supersedes), "error": type(error).__name__},
                )
            await self._emit(
                session_id,
                source.turn_id,
                "memory.superseded",
                {
                    "memory_id": str(record.supersedes),
                    "superseded_by": str(record.memory_id),
                },
                causation_id=source.source_event_id,
            )
        await self._emit(
            session_id,
            source.turn_id,
            "memory.committed",
            {
                "memory_id": str(record.memory_id),
                "kind": record.kind,
                "policy": "explicit",
            },
            causation_id=source.source_event_id,
        )

    async def _emit(
        self,
        session_id: UUID,
        turn_id: UUID | None,
        event_type: Literal[
            "memory.proposed",
            "memory.committed",
            "memory.superseded",
            "memory.tombstoned",
            "memory.recalled",
            "memory.extraction_completed",
        ],
        payload: dict[str, object],
        *,
        causation_id: UUID | None = None,
    ) -> GenericCoreEvent:
        return await self._publisher.emit(
            GenericCoreEvent.model_validate(
                {
                    "event_id": uuid4(),
                    "event_type": event_type,
                    "session_id": session_id,
                    "turn_id": turn_id,
                    "occurred_at": datetime.now(UTC),
                    "source": "runtime.memory",
                    "causation_id": causation_id,
                    "privacy": PrivacyLevel.PRIVATE,
                    "payload": payload,
                }
            )
        )


def _same_fact(record: MemoryRecord, draft: MemoryRecordDraft) -> bool:
    return (
        record.kind in {"semantic.fact", "semantic.preference"}
        and record.kind == draft.kind
        and record.subject_id is not None
        and record.subject_id == draft.subject_id
        and record.predicate is not None
        and record.predicate == draft.predicate
        and type(record.value) is type(draft.value)
        and record.value == draft.value
    )


def _memory_source(
    memory_id: UUID,
    item: MemoryEventEvidence,
    now: datetime,
    source_id_override: UUID | None = None,
) -> MemorySource:
    return MemorySource(
        source_id=(
            uuid5(source_id_override, str(item.event_id))
            if source_id_override is not None
            else uuid4()
        ),
        memory_id=memory_id,
        source_event_id=item.event_id,
        session_id=item.session_id,
        turn_id=item.turn_id,
        source_kind=(
            "assistant_spoken"
            if item.event_type == "assistant.spoken_text_committed"
            else "assistant_delivered"
            if item.event_type == "channel.delivery_plan_completed"
            else "user_turn"
            if item.event_type == "user.turn_committed"
            else "memory_management"
        ),
        created_at=now,
        channel_attribution=item.channel_attribution,
    )


def _normalize(content: str) -> str:
    return " ".join(content.casefold().split())


def _namespaces(character_id: str, user_scope: str = "local") -> list[str]:
    return [character_memory_namespace(character_id, user_scope), f"user/{user_scope}/global"]


def character_memory_namespace(character_id: str, user_scope: str) -> str:
    if not character_id or "/" in character_id:
        raise ValueError("character_id must be a non-empty namespace segment")
    if not user_scope or "/" in user_scope:
        raise ValueError("user_scope must be a non-empty namespace segment")
    return f"character/{character_id}/user/{user_scope}"
