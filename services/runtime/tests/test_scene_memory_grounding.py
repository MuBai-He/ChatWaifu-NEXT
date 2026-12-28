"""Scene memory grounding probes use real SQLite and a schema-valid fake LLM."""

# pyright: reportPrivateUsage=false
import asyncio
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import cast
from uuid import UUID, uuid4

import pytest
from chatwaifu_protocol.events import (
    AssistantSpokenTextCommittedEvent,
    AssistantSpokenTextCommittedPayload,
)
from chatwaifu_protocol.memory import MemoryProposal, MemoryRecordDraft
from chatwaifu_runtime.bootstrap.container import RuntimeContainer
from chatwaifu_runtime.config.settings import Settings
from chatwaifu_runtime.memory.extractor import ExtractedMemoryCandidate
from chatwaifu_runtime.memory.inference import LlmMemoryCandidateExtractor
from chatwaifu_runtime.memory.service import (
    UserTurnMemoryObservation,
    deserialize_candidates,
    serialize_candidates,
)
from chatwaifu_runtime.providers.failures import ModelRouteFailure
from chatwaifu_runtime.providers.model_config import ModelConfigurationService

from services.runtime.tests.test_scene_memory_subjects import _members, _observe, _source


@pytest.fixture
async def runtime(runtime_settings: Settings) -> AsyncIterator[RuntimeContainer]:
    container = RuntimeContainer(runtime_settings)
    await container.start()
    try:
        yield container
    finally:
        await container.stop()


class Models:
    def __init__(self, memories: list[dict[str, object]]) -> None:
        self.memories = memories
        self.calls = 0

    def get(self, role: str) -> SimpleNamespace:
        assert role == "memory_extraction"
        return SimpleNamespace(enabled=True, provider="openai_compatible")

    async def complete(self, role: str, system: str, user: str) -> str:
        assert role == "memory_extraction"
        self.calls += 1
        return json.dumps({"memories": self.memories})


def _candidate(text: str, *, predicate: str | None = None) -> dict[str, object]:
    return {
        "kind": "semantic.fact",
        "subject_id": "user",
        "predicate": predicate,
        "value": text,
        "text": text,
        "confidence": 0.95,
        "importance": 0.8,
        "sensitivity": "private",
        "rationale": "fake LLM extracted fact",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source,first",
    [
        ("我喜欢蓝色，Bob喜欢红色", "我喜欢蓝色"),
        ("我叫Alice。Bob喜欢红色", "我叫Alice"),
    ],
)
async def test_mixed_source_does_not_lend_first_person_subject_to_other_candidate(
    runtime: RuntimeContainer,
    source: str,
    first: str,
) -> None:
    alice, bob = await _members(runtime)
    models = Models([_candidate(first), _candidate("Bob喜欢红色")])
    runtime.memory._inference = LlmMemoryCandidateExtractor(cast(ModelConfigurationService, models))
    await _observe(runtime, alice, source)
    assert models.calls == 1
    proposals = await runtime.memory.list_proposals(status="pending", session_id=alice.session_id)
    foreign = next(
        item
        for item in proposals
        if item.candidate is not None and item.candidate.text == "Bob喜欢红色"
    )
    assert foreign.candidate is not None and foreign.candidate.subject_id is None
    own = next(
        item for item in proposals if item.candidate is not None and item.candidate.text == first
    )
    assert own.candidate is not None
    assert own.candidate.subject_id == f"participant:{alice.participant_id}"
    assert await runtime.memory.list(session_id=bob.session_id) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source,own_texts,foreign_text",
    [
        ("请记住我喜欢蓝色，Bob喜欢红色", {"我喜欢蓝色"}, "Bob喜欢红色"),
        ("请记住我叫Alice。我喜欢蓝色。Bob喜欢红色", {"我叫Alice", "我喜欢蓝色"}, "Bob喜欢红色"),
        (
            "please remember I am Alice. I like blue. Bob likes red",
            {"I am Alice", "I like blue"},
            "Bob likes red",
        ),
    ],
)
async def test_explicit_mixed_source_preserves_only_grounded_self_fragment(
    runtime: RuntimeContainer,
    source: str,
    own_texts: set[str],
    foreign_text: str,
) -> None:
    alice, _bob = await _members(runtime)
    await _observe(runtime, alice, source)
    active = await runtime.memory.list(session_id=alice.session_id)
    assert {item.text for item in active} == own_texts
    assert all(item.subject_id == f"participant:{alice.participant_id}" for item in active)
    pending = await runtime.memory.list_proposals(status="pending", session_id=alice.session_id)
    assert len(pending) == 1 and pending[0].candidate is not None
    assert pending[0].candidate.text == foreign_text
    assert pending[0].candidate.subject_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["请记住我喜欢蓝色", "please remember I like blue"])
async def test_simple_chinese_and_english_self_fact_remains_automatic(
    runtime: RuntimeContainer,
    text: str,
) -> None:
    alice, _bob = await _members(runtime)
    await _observe(runtime, alice, text)
    active = await runtime.memory.list(session_id=alice.session_id)
    assert len(active) == 1 and active[0].subject_id == f"participant:{alice.participant_id}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source,claim",
    [
        ("我喜欢蓝色，Bob说\uff1a我喜欢红色", "我喜欢红色"),
        ("我喜欢蓝色，Bob说\n我喜欢红色", "我喜欢红色"),
        ("我叫Alice。Bob说\u2018我喜欢红色\u2019", "我喜欢红色"),
        ("I am Alice. Bob likes red.", "Bob likes red"),
        ("我喜欢蓝色，Bob喜欢红色", "我喜欢红色"),
        ("我喜欢蓝色 Bob喜欢红色", "我喜欢蓝色 Bob喜欢红色"),
        ("I am Alice Bob likes red", "I am Alice Bob likes red"),
    ],
)
async def test_reported_or_invented_self_wording_cannot_borrow_another_clause(
    runtime: RuntimeContainer,
    source: str,
    claim: str,
) -> None:
    alice, _bob = await _members(runtime)
    models = Models([_candidate(claim)])
    runtime.memory._inference = LlmMemoryCandidateExtractor(cast(ModelConfigurationService, models))
    await _observe(runtime, alice, source)
    proposals = await runtime.memory.list_proposals(status="pending", session_id=alice.session_id)
    candidate = next(
        item.candidate
        for item in proposals
        if item.candidate is not None and item.candidate.text == claim
    )
    assert candidate.subject_id is None


@pytest.mark.asyncio
async def test_scene_projection_uses_command_from_the_actual_source_event(
    runtime: RuntimeContainer,
) -> None:
    alice, _bob = await _members(runtime)
    event = await _source(runtime, alice, "我喜欢蓝色")
    assert event.turn_id is not None
    await runtime.memory.observe_user_turn(
        alice.session_id,
        event.turn_id,
        event.event_id,
        "default",
        "请记住我喜欢蓝色",
    )
    assert await runtime.memory.list(session_id=alice.session_id) == []
    proposal = (await runtime.memory.list_proposals(status="pending", session_id=alice.session_id))[
        0
    ]
    assert proposal.candidate is not None
    assert proposal.candidate.subject_id == f"participant:{alice.participant_id}"


def _draft(namespace: str, text: str = "我喜欢蓝色", subject: str = "user") -> MemoryRecordDraft:
    return MemoryRecordDraft(
        namespace=namespace,
        kind="semantic.preference",
        subject_id=subject,
        predicate="preference.like.蓝色",
        value=True,
        text=text,
        observed_at=datetime.now(UTC),
        confidence=0.95,
        importance=0.8,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("foreign_first", [False, True])
async def test_cross_member_auxiliary_evidence_cannot_select_primary_speaker(
    runtime: RuntimeContainer,
    foreign_first: bool,
) -> None:
    alice, bob = await _members(runtime)
    own = await _source(runtime, alice, "请记住我喜欢蓝色")
    other = await _source(runtime, bob, "请记住我喜欢红色")
    assert own.turn_id is not None
    ids = (other.event_id, own.event_id) if foreign_first else (own.event_id, other.event_id)
    staged = ExtractedMemoryCandidate(
        _draft(f"character/default/user/{alice.user_scope}"),
        explicit=True,
        rationale="untrusted auxiliary evidence",
        evidence_event_ids=ids,
    )
    replay = deserialize_candidates(serialize_candidates([staged]))[0]
    with pytest.raises(ValueError, match="evidence speaker mismatch"):
        await runtime.memory._process_candidate(alice.session_id, own.turn_id, own.event_id, replay)
    assert await runtime.memory.list(session_id=alice.session_id) == []
    assert await runtime.memory.list_proposals(session_id=alice.session_id) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad", ["missing_primary", "foreign_auxiliary", "wrong_subject", "foreign_text"]
)
async def test_durable_accepted_retry_rechecks_actual_primary_and_member_evidence(
    runtime: RuntimeContainer,
    bad: str,
) -> None:
    alice, bob = await _members(runtime)
    own = await _source(runtime, alice, "请记住我喜欢蓝色")
    other = await _source(runtime, bob, "请记住我喜欢红色")
    assert own.turn_id is not None
    namespace = f"character/default/user/{alice.user_scope}"
    subject = f"participant:{alice.participant_id}"
    draft = _draft(namespace, subject=subject)
    ids: list[UUID] = [own.event_id]
    if bad == "missing_primary":
        ids = [other.event_id]
    elif bad == "foreign_auxiliary":
        ids = [other.event_id, own.event_id]
    elif bad == "wrong_subject":
        draft = draft.model_copy(update={"subject_id": f"participant:{bob.participant_id}"})
    else:
        draft = draft.model_copy(update={"text": "Bob喜欢红色"})
    proposal = MemoryProposal(
        proposal_id=uuid4(),
        operation="add",
        candidate=draft,
        evidence_event_ids=ids,
        confidence=0.95,
        rationale="staged before crash",
        status="accepted",
        created_at=datetime.now(UTC),
        decided_at=datetime.now(UTC),
    )
    await runtime.memory_repository.save_proposal(proposal)
    memory_id = uuid4()
    legitimate = ExtractedMemoryCandidate(
        _draft(namespace),
        explicit=True,
        rationale="current own source",
    )
    with pytest.raises(ValueError, match=r"trusted source|evidence speaker|grounded self"):
        await runtime.memory._process_candidate(
            alice.session_id,
            own.turn_id,
            own.event_id,
            legitimate,
            proposal_id_override=proposal.proposal_id,
            memory_id_override=memory_id,
        )
    assert await runtime.memory_repository.get(memory_id) is None
    assert await runtime.memory.list(session_id=bob.session_id) == []


@pytest.mark.asyncio
async def test_durable_valid_retry_keeps_grounded_self_subject_and_is_idempotent(
    runtime: RuntimeContainer,
) -> None:
    alice, _bob = await _members(runtime)
    event = await _source(runtime, alice, "请记住我喜欢蓝色")
    assert event.turn_id is not None
    namespace = f"character/default/user/{alice.user_scope}"
    proposal = MemoryProposal(
        proposal_id=uuid4(),
        operation="add",
        candidate=_draft(namespace, subject=f"participant:{alice.participant_id}"),
        evidence_event_ids=[event.event_id],
        confidence=0.95,
        rationale="staged before crash",
        status="accepted",
        created_at=datetime.now(UTC),
        decided_at=datetime.now(UTC),
    )
    await runtime.memory_repository.save_proposal(proposal)
    memory_id = uuid4()
    staged = ExtractedMemoryCandidate(_draft(namespace), explicit=True, rationale="own self fact")
    for _attempt in range(2):
        replay = deserialize_candidates(serialize_candidates([staged]))[0]
        result = await runtime.memory._process_candidate(
            alice.session_id,
            event.turn_id,
            event.event_id,
            replay,
            proposal_id_override=proposal.proposal_id,
            memory_id_override=memory_id,
        )
        assert result.status == "accepted"
    active = await runtime.memory.list(session_id=alice.session_id)
    assert len(active) == 1 and active[0].memory_id == memory_id
    assert active[0].subject_id == f"participant:{alice.participant_id}"
    assert active[0].source_event_ids == [event.event_id]


async def test_owner_projection_requires_grounded_assertion_even_with_confident_model(
    runtime: RuntimeContainer,
) -> None:
    owner = await runtime.sessions.create_session("default")
    models = Models([])
    runtime.memory._inference = LlmMemoryCandidateExtractor(cast(ModelConfigurationService, models))
    for text in (
        "我喜欢什么颜色？",
        "我不喜欢跑步吗",
        "我叫什么名字?",
        "我的专业是什么",
        "我喜欢这周暂时用蓝色",
        "如果我喜欢蓝色，就选它",
        "我喜欢蓝色，开玩笑的",
        "小明说，“我喜欢蓝色”",
        "假装我喜欢蓝色",
        "I like blue?",
    ):
        models.memories = [_candidate(text), _candidate("我喜欢蓝色")]
        await _observe(runtime, owner, text)
        assert await runtime.memory.grade_external_fact(owner.session_id, text) is None
    await _observe(runtime, owner, "请记住小明喜欢蓝色")
    assert all(
        p.candidate and p.candidate.subject_id is None
        for p in await runtime.memory.list_proposals(session_id=owner.session_id)
    )
    assert await runtime.memory.list(session_id=owner.session_id) == []

    models.memories = [_candidate("我不喜欢咖啡", predicate="profile.name")]
    await _observe(runtime, owner, "我不喜欢咖啡")
    own = [r for r in await runtime.memory.list() if r.subject_id == "user"]
    assert len(own) == 1 and own[0].predicate == "preference.like.咖啡" and own[0].value is False


async def test_matching_facts_keep_distinct_sources_and_respect_later_corrections(
    runtime: RuntimeContainer,
) -> None:
    owner = await runtime.sessions.create_session("default")
    await _observe(runtime, owner, "我叫甲")
    duplicate = await _source(runtime, owner, "我的名字是甲。")
    assert duplicate.turn_id
    for _ in range(2):
        await runtime.memory.observe_user_turn(
            owner.session_id, duplicate.turn_id, duplicate.event_id, "default", "请记住我叫乙"
        )
    [record] = await runtime.memory.list()
    assert len(set(record.source_event_ids)) == 2
    assert len(await runtime.memory.list_sources(record.memory_id)) == 2
    delayed = await _source(runtime, owner, "请记住我叫乙")
    assert delayed.turn_id
    current = await runtime.memory.correct(owner.session_id, record.memory_id, "我叫丙")
    await runtime.memory.observe_user_turn(
        owner.session_id, delayed.turn_id, delayed.event_id, "default", delayed.payload.text
    )
    assert await runtime.memory.list() == [current]
    await _observe(runtime, owner, "忘记我叫丙")
    await _observe(runtime, owner, "我的名字是丙")
    assert await runtime.memory.list() == []
    await _observe(runtime, owner, "我喜欢蓝色")
    await _observe(runtime, owner, "我喜欢红色")
    await _observe(runtime, owner, "忘记我喜欢蓝色")
    assert [r.text for r in await runtime.memory.list()] == ["我喜欢红色"]


async def test_projection_overflow_restart_and_reset_keep_only_eligible_work(
    runtime: RuntimeContainer,
) -> None:
    owner = await runtime.sessions.create_session("default")
    alice, _ = await _members(runtime)
    started = asyncio.Event()
    calls: list[str] = []

    class Responses(Models):
        async def complete(self, role: str, system: str, user: str) -> str:
            text = json.loads(user)["new_user_text"]
            calls.append(text)
            if text == "进行中":
                started.set()
                await asyncio.Event().wait()
            return "{}" if text == "无效格式" else '{"memories":[]}'

    async def queue(text: str, *, other: bool = False) -> bool:
        session = alice if other else owner
        e = await _source(runtime, session, text)
        assert e.turn_id
        return await runtime.memory.enqueue_user_turn(
            UserTurnMemoryObservation(session.session_id, e.turn_id, e.event_id, "default", text)
        )

    memory = runtime.memory
    await memory.stop()
    memory._projection_queue = asyncio.Queue(maxsize=1)
    memory._inference = LlmMemoryCandidateExtractor(cast(ModelConfigurationService, Responses([])))
    await memory.start()
    assert await queue("进行中")
    await asyncio.wait_for(started.wait(), 2)
    assert await queue("无效格式")
    assert not await queue("没有事实")
    assert not await queue("我喜欢蓝色", other=True)
    await memory.stop()
    await memory.clear_scope("default", alice.user_scope)
    await memory.start()
    await asyncio.wait_for(memory._projection_queue.join(), 2)
    assert calls == ["进行中", "无效格式", "没有事实"]
    rows = await runtime.database.fetchall(
        "SELECT state,error_code,deferred FROM memory_turn_projections ORDER BY rowid"
    )
    assert [tuple(row) for row in rows] == [
        ("failed", "interrupted", 0),
        ("failed", "invalid_response", 0),
        ("no_facts", None, 1),
        ("skipped", "source_unavailable", 1),
    ]


async def test_permanent_spoken_failure_is_not_replayed_after_restart_or_reset(
    runtime: RuntimeContainer,
) -> None:
    class BadRequest(Models):
        async def complete(self, role: str, system: str, user: str) -> str:
            self.calls += 1
            raise ModelRouteFailure("http_400")

    models = BadRequest([])
    runtime.memory._inference = LlmMemoryCandidateExtractor(cast(ModelConfigurationService, models))
    observer = runtime.spoken_memory_observer
    await observer.stop()
    owner = await runtime.sessions.create_session("default")
    user = await _source(runtime, owner, "你好")
    assert user.turn_id
    spoken = await runtime.event_store.append(
        AssistantSpokenTextCommittedEvent(
            event_id=uuid4(),
            session_id=owner.session_id,
            turn_id=user.turn_id,
            occurred_at=datetime.now(UTC),
            source="test",
            generation_id=uuid4(),
            payload=AssistantSpokenTextCommittedPayload(
                spoken_text="合成播报",
                text="合成播报",
                stream_id=uuid4(),
                segment_id=uuid4(),
            ),
        )
    )
    for _ in range(2):
        await observer.start()
        await asyncio.wait_for(observer.wait_until_idle(), 2)
        await observer.stop()
    repo = runtime.spoken_memory_repository
    fact = await repo.get_fact(spoken.event_id)
    assert fact and fact.state == "failed" and fact.last_error == "http_400"
    assert models.calls == fact.retry_count == 1
    await runtime.memory.clear_scope("default")
    assert not await repo.record_fact_if_new(
        source_event_id=spoken.event_id,
        session_id=owner.session_id,
        turn_id=user.turn_id,
        spoken_text="迟到的播报",
    )
    assert await repo.get_fact(spoken.event_id) is None
