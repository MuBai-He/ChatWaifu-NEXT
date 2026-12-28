"""Policy-filtered FTS retrieval with reserved semantic and temporal contributors."""

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import UUID

from chatwaifu_protocol.memory import (
    MemoryChannelAttribution,
    MemoryContextPacket,
    MemoryExcerpt,
    MemoryRecord,
    MemoryRetrievalSource,
)

from chatwaifu_runtime.memory.extractor import contains_sensitive_text
from chatwaifu_runtime.memory.policy import MemoryPolicy
from chatwaifu_runtime.memory.ports import (
    ScoredMemoryReference,
    SemanticMemoryIndex,
    TemporalMemoryGraph,
)
from chatwaifu_runtime.memory.repository import MemoryRepository
from chatwaifu_runtime.memory.subjects import subject_text


@dataclass(slots=True)
class _Candidate:
    record: MemoryRecord
    sources: set[MemoryRetrievalSource] = field(
        default_factory=lambda: set[MemoryRetrievalSource]()
    )
    lexical: float = 0
    semantic: float = 0
    temporal: float = 0
    pinned: bool = False

    @property
    def score(self) -> float:
        if self.pinned:
            return 1.0
        return min(
            1.0,
            0.55 * self.lexical
            + 0.2 * self.semantic
            + 0.1 * self.temporal
            + 0.1 * self.record.importance
            + (0.05 if "recent" in self.sources else 0),
        )


class MemoryRetriever:
    def __init__(
        self,
        repository: MemoryRepository,
        policy: MemoryPolicy,
        semantic_index: SemanticMemoryIndex,
        temporal_graph: TemporalMemoryGraph,
    ) -> None:
        self._repository = repository
        self._policy = policy
        self._semantic_index = semantic_index
        self._temporal_graph = temporal_graph

    async def retrieve_context(
        self,
        query: str,
        namespaces: list[str],
        *,
        token_budget: int = 700,
        limit: int = 12,
    ) -> MemoryContextPacket:
        if not namespaces or limit <= 0 or token_budget <= 0:
            return MemoryContextPacket(token_budget_used=0)
        semantic: list[ScoredMemoryReference] = []
        temporal: list[ScoredMemoryReference] = []
        if not contains_sensitive_text(query):
            try:
                semantic = await self._semantic_index.search(query, namespaces, limit)
            except Exception:
                semantic = []
            try:
                temporal = await self._temporal_graph.search(
                    query, namespaces, datetime.now(UTC), limit
                )
            except Exception:
                temporal = []

        # A correction or deletion can commit while an index is answering. Read
        # canonical facts only after those lookups, including pinned and FTS hits.
        candidates: dict[UUID, _Candidate] = {}
        for record in await self._repository.list_pinned(namespaces, limit=8):
            candidates[record.memory_id] = _Candidate(record, {"pinned"}, pinned=True)
        for hit in await self._repository.search_fts(query, namespaces, limit=limit):
            item = candidates.setdefault(hit.record.memory_id, _Candidate(hit.record))
            item.sources.add("fts")
            item.lexical = max(item.lexical, hit.lexical_score)

        missing_ids = [
            reference.memory_id
            for reference in (*semantic, *temporal)
            if reference.memory_id not in candidates and reference.score > 0
        ]
        for record in await self._repository.get_many(missing_ids):
            if record.namespace in namespaces and record.state == "active":
                candidates[record.memory_id] = _Candidate(record)
        for reference in semantic:
            if item := candidates.get(reference.memory_id):
                item.sources.add("semantic")
                item.semantic = max(item.semantic, reference.score)
        for reference in temporal:
            if item := candidates.get(reference.memory_id):
                item.sources.add("temporal")
                item.temporal = max(item.temporal, reference.score)

        if len(candidates) < 3 and _requests_memory_recall(query):
            for record in await self._repository.list_recent(namespaces, limit=3):
                item = candidates.setdefault(record.memory_id, _Candidate(record))
                item.sources.add("recent")

        ranked = sorted(candidates.values(), key=lambda item: item.score, reverse=True)
        selected: list[_Candidate] = []
        budget_used = 0
        for item in ranked:
            record = item.record
            if record.namespace not in namespaces or not self._policy.allow_context(record):
                continue
            estimated_tokens = max(1, len(subject_text(record.subject_id, record.text)))
            if budget_used + estimated_tokens > token_budget:
                continue
            budget_used += estimated_tokens
            selected.append(item)
            if len(selected) >= limit:
                break

        sources_by_memory = await self._repository.list_sources_many(
            [item.record.memory_id for item in selected]
        )
        excerpts: list[tuple[MemoryRecord, MemoryExcerpt]] = []
        for item in selected:
            record = item.record
            attributions: list[MemoryChannelAttribution] = []
            seen_attributions: set[str] = set()
            for source in sources_by_memory.get(record.memory_id, []):
                attribution = source.channel_attribution
                if attribution is None:
                    continue
                fingerprint = attribution.model_dump_json()
                if fingerprint in seen_attributions:
                    continue
                seen_attributions.add(fingerprint)
                attributions.append(attribution)
            excerpts.append(
                (
                    record,
                    MemoryExcerpt(
                        memory_id=record.memory_id,
                        subject_id=record.subject_id,
                        text=record.text,
                        source_event_ids=record.source_event_ids,
                        relevance=item.score,
                        lexical_relevance=item.lexical,
                        semantic_relevance=item.semantic,
                        temporal_relevance=item.temporal,
                        retrieval_sources=sorted(item.sources),
                        channel_attributions=attributions,
                    ),
                )
            )

        return MemoryContextPacket(
            pinned_facts=[excerpt for record, excerpt in excerpts if record.pinned],
            recent_episodes=[
                excerpt
                for record, excerpt in excerpts
                if not record.pinned and record.kind == "episodic.shared_event"
            ],
            relevant_memories=[
                excerpt
                for record, excerpt in excerpts
                if not record.pinned
                and record.kind
                not in {
                    "episodic.shared_event",
                    "prospective.commitment",
                    "relationship.signal",
                }
            ],
            open_commitments=[
                excerpt
                for record, excerpt in excerpts
                if not record.pinned and record.kind == "prospective.commitment"
            ],
            relationship_context=[
                excerpt
                for record, excerpt in excerpts
                if not record.pinned and record.kind == "relationship.signal"
            ],
            provenance_ids=list(
                dict.fromkeys(
                    source_id
                    for _record, excerpt in excerpts
                    for source_id in excerpt.source_event_ids
                )
            ),
            token_budget_used=budget_used,
        )


# Only complete, unqualified memory-inventory requests permit recent-only padding.
# Finite patterns deliberately decline unsupported wording; topical retrieval still
# uses the genuine FTS/semantic/temporal contributors above.
_EDGE_PUNCTUATION = "?!.,;:~！？。，；：～…"  # noqa: RUF001
_BROAD_INVENTORY_PATTERNS = tuple(
    re.compile(pattern)
    for pattern in (
        r"(?:你|您)?(?:还|都|到底|总共)?(?:记得|记住|记了|存了|知道)(?:了)?"
        r"(?:我|关于我|关于我的|我的)"
        r"(?:什么|哪些|哪些信息|哪些事情|哪些细节|所有信息|全部信息)(?:呢|吗|呀|吧|啊)?",
        r"(?:关于我|对我)(?:你|您)?(?:还|都|到底)?(?:记得|记住|记了|知道)(?:了)?"
        r"(?:什么|哪些|哪些信息|哪些事情|所有信息|全部信息)(?:呢|吗|呀|吧|啊)?",
        r"(?:说说|告诉我|列出|查看|看一下|展示)(?:你|您)?(?:还|都)?"
        r"(?:(?:记得|记住)(?:了)?)?(?:我|关于我|关于我的|我的)"
        r"(?:什么|哪些|哪些信息|喜好|偏好|习惯|信息|资料|记忆)(?:呢|呀|吧|啊)?",
        r"(?:关于我的|我的)(?:喜好|偏好|个人喜好|习惯|信息|基本信息|个人信息|记忆)"
        r"(?:呢|呀|吧|啊)?",
        r"(?:你|您)?(?:还|都)?记得我的(?:喜好|偏好)(?:吗|呢|么)?",
        r"(?:你|您)?(?:对我|关于我)"
        r"(?:(?:有什么|有哪些)(?:记忆|了解)|(?:了解|知道)(?:了)?(?:什么|哪些))"
        r"(?:呢|吗|呀|吧|啊)?",
        r"(?:你|您)(?:还|都|到底)?(?:记得|记住|记了)(?:了)?"
        r"(?:什么|哪些|全部|所有)(?:呢|吗|呀|吧|啊)?",
        r"what (?:do|can) you remember(?: about me)?",
        r"what (?:do|can) you know about me",
        r"tell me what you (?:know about me|remember(?: about me)?)",
        r"what memories do you have(?: (?:of|about) me)?",
        r"(?:list|show|recall|tell) (?:all )?(?:my )?memories",
        r"my (?:memories|preferences|profile)",
    )
)


def is_broad_inventory_query(query: str) -> bool:
    """Recognize supported whole-query inventory requests without stripping quotes."""
    normalized = " ".join(query.casefold().split()).strip(_EDGE_PUNCTUATION).strip()
    chinese = "".join(normalized.split())
    return any(
        pattern.fullmatch(normalized) or pattern.fullmatch(chinese)
        for pattern in _BROAD_INVENTORY_PATTERNS
    )


def _requests_memory_recall(query: str) -> bool:
    return is_broad_inventory_query(query)
