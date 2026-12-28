"""Structured memory projection, policy, retrieval, and extension-port tests."""

import asyncio
import threading
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, Protocol, cast
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from chatwaifu_protocol.base import PrivacyLevel
from chatwaifu_protocol.memory import MemoryChannelAttribution, MemoryRecord, MemorySource
from chatwaifu_runtime.memory.extractor import ExtractedMemoryCandidate
from chatwaifu_runtime.memory.inference import LlmMemoryCandidateExtractor
from chatwaifu_runtime.memory.policy import MemoryPolicy
from chatwaifu_runtime.memory.ports import ScoredMemoryReference
from chatwaifu_runtime.memory.repository import MemorySearchHit
from chatwaifu_runtime.memory.retrieval import MemoryRetriever
from chatwaifu_runtime.providers.model_config import ModelConfigurationService
from fastapi.testclient import TestClient
from httpx2 import Response

from services.runtime.tests.runtime_wait import wait_for_generation_terminal


class RuntimeHttpClient(Protocol):
    def get(self, url: str) -> Response: ...

    def post(self, url: str, *, json: object) -> Response: ...

    def put(self, url: str, *, json: object) -> Response: ...

    def patch(self, url: str, *, json: object) -> Response: ...

    def delete(self, url: str) -> Response: ...


class _ExtractionModels:
    def __init__(self) -> None:
        self.calls = 0
        self.last_input = ""

    def get(self, role: str) -> SimpleNamespace:
        assert role == "memory_extraction"
        return SimpleNamespace(enabled=True, provider="openai_compatible")

    async def complete(self, role: str, system: str, user: str) -> str:
        self.last_input = user
        assert role == "memory_extraction"
        self.calls += 1
        return (
            '\n        {\n          "memories": [{\n            "kind": '
            '"procedural.preference",\n            "subject_id": "user",\n            '
            '"predicate": "interaction.language",\n            "value": "zh",\n            '
            '"text": "用户希望以后使用中文聊天",\n            "confidence": 0.92,\n          '
            '  "importance": 0.78,\n            "sensitivity": "private",\n            '
            '"rationale": "长期交互偏好"\n          }]\n        }\n        '
        )


class _BlockingMemoryInference:
    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()

    async def extract(
        self,
        text: str,
        *,
        namespace: str,
        observed_at: datetime,
        related: list[MemoryRecord],
        preceding_assistant_text: str | None = None,
    ) -> list[ExtractedMemoryCandidate]:
        del text, namespace, observed_at, related, preceding_assistant_text
        self.started.set()
        await asyncio.to_thread(self.release.wait)
        return []


@pytest.mark.asyncio
async def test_model_extraction_is_schema_validated_and_skips_sensitive_egress() -> None:
    models = _ExtractionModels()
    extractor = LlmMemoryCandidateExtractor(cast(ModelConfigurationService, models))
    observed_at = datetime.now(UTC)
    sensitive = MemoryRecord(
        memory_id=uuid4(),
        namespace="character/default/user/local",
        kind="semantic.fact",
        text="不应被提取器看见的资料",
        source_event_ids=[uuid4()],
        observed_at=observed_at,
        confidence=1,
        importance=1,
        sensitivity=PrivacyLevel.SENSITIVE,
        created_at=observed_at,
        updated_at=observed_at,
    )

    candidates = await extractor.extract(
        "以后请用中文和我聊天",
        namespace="character/default/user/local",
        observed_at=observed_at,
        related=[sensitive],
    )

    assert sensitive.text not in models.last_input
    assert str(sensitive.memory_id) not in models.last_input
    assert len(candidates) == 1
    assert candidates[0].draft.kind == "procedural.preference"
    assert candidates[0].draft.predicate == "interaction.language"
    assert candidates[0].explicit is False
    await extractor.extract(
        "我的邮箱是 private@example.com",
        namespace="character/default/user/local",
        observed_at=observed_at,
        related=[],
    )
    assert models.calls == 1


def test_grounded_owner_preference_is_policy_accepted_and_preserves_sources(
    client: TestClient,
) -> None:
    http = cast(RuntimeHttpClient, client)
    session_id = _create_session(http)

    _submit_and_wait(http, session_id, "我喜欢蓝色")

    assert cast(dict[str, object], http.get("/v1/memory").json())["count"] == 1
    assert _proposals(http, "pending") == []
    accepted = _proposals(http, "accepted")
    assert len(accepted) == 1
    proposal = accepted[0]
    assert proposal["decision_basis"] == "policy"
    assert proposal["policy_version"] == "1.0"
    candidate = cast(dict[str, object], proposal["candidate"])
    assert candidate["kind"] == "semantic.preference"
    assert candidate["predicate"] == "preference.like.蓝色"

    active = _memory_items(http)
    assert len(active) == 1
    assert active[0]["text"] == "我喜欢蓝色"
    assert len(cast(list[str], active[0]["source_event_ids"])) == 1
    sources = cast(
        dict[str, object],
        http.get(f"/v1/memory/{active[0]['memory_id']}/sources").json(),
    )
    assert sources["count"] == 1
    assert cast(list[dict[str, object]], sources["items"])[0]["source_kind"] == "user_turn"

    _submit_and_wait(http, session_id, "我喜欢蓝色")
    assert len(_memory_items(http)) == 1
    assert _proposals(http, "ignored")[0]["rationale"] == "duplicate active memory"


def test_implicit_memory_projection_does_not_block_generation_and_reset_cancels_it(
    client: TestClient,
) -> None:
    http = cast(RuntimeHttpClient, client)
    blocking = _BlockingMemoryInference()
    container = cast(Any, client.app).state.container
    container.memory._inference = cast(LlmMemoryCandidateExtractor, blocking)
    session_id = _create_session(http)

    try:
        reply = _submit_and_wait(http, session_id, "最近在整理桌面上的文件")
        assert reply
        assert blocking.started.wait(timeout=1)
        assert not blocking.release.is_set()

        reset = http.post(f"/v1/sessions/{session_id}/reset", json={"confirm": True})
        assert reset.status_code == 200
        assert cast(dict[str, object], http.get("/v1/memory").json())["count"] == 0
        assert cast(dict[str, object], http.get("/v1/memory/proposals").json())["count"] == 0
    finally:
        blocking.release.set()


def test_user_selected_topic_becomes_an_episodic_memory_without_inferred_preference(
    client: TestClient,
) -> None:
    http = cast(RuntimeHttpClient, client)
    session_id = _create_session(http)

    _submit_and_wait(http, session_id, "好哦 今天我们聊聊python")

    pending = _proposals(http, "pending")
    assert len(pending) == 1
    proposal = pending[0]
    candidate = cast(dict[str, object], proposal["candidate"])
    assert candidate["kind"] == "episodic.shared_event"
    assert candidate["predicate"] is None
    assert candidate["value"] == {"topic": "python", "initiated_by": "user"}
    assert candidate["text"] == "用户主动选择过 python 作为聊天话题"
    assert proposal["rationale"] == "user-initiated conversation topic"

    accepted = http.post(
        f"/v1/sessions/{session_id}/memory/proposals/{proposal['proposal_id']}/decision",
        json={"decision": "accept"},
    )
    assert accepted.status_code == 200
    active = _memory_items(http)
    assert len(active) == 1
    assert active[0]["kind"] == "episodic.shared_event"
    assert active[0]["text"] == "用户主动选择过 python 作为聊天话题"

    _submit_and_wait(http, session_id, "那这次我们来聊一聊 python 吧")
    assert len(_memory_items(http)) == 1
    assert _proposals(http, "ignored")[0]["rationale"] == "duplicate active memory"


def test_preference_correction_supersedes_instead_of_accumulating(client: TestClient) -> None:
    http = cast(RuntimeHttpClient, client)
    session_id = _create_session(http)
    _submit_and_wait(http, session_id, "请记住我喜欢蓝色")
    original = _memory_items(http)[0]

    _submit_and_wait(http, session_id, "我不喜欢蓝色")
    proposal = _proposals(http, "pending")[0]
    assert proposal["operation"] == "supersede"
    assert proposal["target_memory_id"] == original["memory_id"]
    response = http.post(
        f"/v1/sessions/{session_id}/memory/proposals/{proposal['proposal_id']}/decision",
        json={"decision": "accept"},
    )
    assert response.status_code == 200

    active = _memory_items(http)
    assert [item["text"] for item in active] == ["我不喜欢蓝色"]
    history = _memory_items(http, include_history=True)
    assert {str(item["state"]) for item in history} == {"active", "superseded"}
    replacement = next(item for item in history if item["state"] == "active")
    assert replacement["supersedes"] == original["memory_id"]


def test_sensitive_memory_always_requires_confirmation_and_is_not_recalled(
    client: TestClient,
) -> None:
    http = cast(RuntimeHttpClient, client)
    session_id = _create_session(http)
    _submit_and_wait(http, session_id, "请记住我的手机号是13800138000")

    assert _memory_items(http) == []
    proposal = _proposals(http, "pending")[0]
    assert cast(dict[str, object], proposal["candidate"])["sensitivity"] == "sensitive"
    accepted = http.post(
        f"/v1/sessions/{session_id}/memory/proposals/{proposal['proposal_id']}/decision",
        json={"decision": "accept"},
    )
    assert accepted.status_code == 200
    assert _memory_items(http)[0]["sensitivity"] == "sensitive"

    reply = _submit_and_wait(http, session_id, "我的手机号是什么")
    assert "经过策略允许" not in reply


def test_memory_management_correct_pin_and_forget(client: TestClient) -> None:
    http = cast(RuntimeHttpClient, client)
    session_id = _create_session(http)
    _submit_and_wait(http, session_id, "请记住我叫木白")
    original = _memory_items(http)[0]

    pinned_original = http.put(
        f"/v1/sessions/{session_id}/memory/{original['memory_id']}/pinned",
        json={"pinned": True},
    )
    assert pinned_original.status_code == 200

    # A full page of pinned rows can hide the replacement from the management list.
    with patch(
        "chatwaifu_runtime.persistence.sqlite_memory_repository.SQLiteMemoryRepository.list_records",
        return_value=[],
    ):
        corrected = http.patch(
            f"/v1/sessions/{session_id}/memory/{original['memory_id']}",
            json={"text": "我叫小白"},
        )
    assert corrected.status_code == 200
    corrected_json = cast(dict[str, object], corrected.json())
    assert corrected_json["supersedes"] == original["memory_id"]
    assert corrected_json["pinned"] is True

    pinned = http.put(
        f"/v1/sessions/{session_id}/memory/{corrected_json['memory_id']}/pinned",
        json={"pinned": False},
    )
    assert pinned.status_code == 200
    assert cast(dict[str, object], pinned.json())["pinned"] is False
    repinned = http.put(
        f"/v1/sessions/{session_id}/memory/{corrected_json['memory_id']}/pinned",
        json={"pinned": True},
    )
    assert repinned.status_code == 200
    unrelated_reply = _submit_and_wait(http, session_id, "今天天气怎么样")
    assert "我叫小白" in unrelated_reply

    forgotten = http.delete(f"/v1/sessions/{session_id}/memory/{corrected_json['memory_id']}")
    assert forgotten.status_code == 200
    assert _memory_items(http) == []


@pytest.mark.asyncio
async def test_semantic_and_temporal_ports_contribute_without_owning_records() -> None:
    record = MemoryRecord(
        memory_id=uuid4(),
        namespace="character/default/user/local",
        kind="semantic.fact",
        subject_id="user",
        predicate="profile.pet",
        value="猫",
        text="用户养了一只猫",
        source_event_ids=[uuid4()],
        observed_at=datetime.now(UTC),
        valid_from=datetime.now(UTC),
        confidence=0.9,
        importance=0.7,
        sensitivity=PrivacyLevel.PRIVATE,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    repository = _PortRepository(record)
    semantic = _SemanticPort(record.memory_id)
    temporal = _TemporalPort(record.memory_id)
    retriever = MemoryRetriever(repository, MemoryPolicy(), semantic, temporal)  # type: ignore[arg-type]

    packet = await retriever.retrieve_context("宠物", [record.namespace], token_budget=100, limit=5)

    excerpt = packet.relevant_memories[0]
    assert excerpt.memory_id == record.memory_id
    assert excerpt.semantic_relevance == 0.8
    assert excerpt.temporal_relevance == 0.6
    assert excerpt.retrieval_sources == ["semantic", "temporal"]
    assert excerpt.channel_attributions[0].provider_id == "weixin_ilink"
    assert excerpt.channel_attributions[0].conversation_key == "wechat-direct-owner"

    # Both extension ports return the same private ID even on a scene lookup.
    shared = await retriever.retrieve_context("宠物", ["character/default/user/scene:other"])
    assert not shared.relevant_memories and not shared.provenance_ids
    restricted = await retriever.retrieve_context("请忘记我的住址", [record.namespace])
    assert not restricted.relevant_memories and not restricted.provenance_ids


class _PortRepository:
    def __init__(self, record: MemoryRecord) -> None:
        self.record = record
        self.source = MemorySource(
            source_id=uuid4(),
            memory_id=record.memory_id,
            source_event_id=record.source_event_ids[0],
            session_id=uuid4(),
            turn_id=uuid4(),
            source_kind="user_turn",
            created_at=datetime.now(UTC),
            channel_attribution=MemoryChannelAttribution(
                provider_id="weixin_ilink",
                connection_id=uuid4(),
                account_key="wechat-owner-account",
                principal_scope="local",
                chat_type="direct",
                conversation_key="wechat-direct-owner",
                sender_key="wechat-owner-sender",
                received_at=datetime.now(UTC),
            ),
        )

    async def list_pinned(self, namespaces: list[str], limit: int) -> list[MemoryRecord]:
        del namespaces, limit
        return []

    async def search_fts(
        self, query: str, namespaces: list[str], limit: int
    ) -> list[MemorySearchHit]:
        del query, namespaces, limit
        return []

    async def get_many(self, memory_ids: list[UUID]) -> list[MemoryRecord]:
        return [self.record] if self.record.memory_id in memory_ids else []

    async def list_recent(self, namespaces: list[str], limit: int) -> list[MemoryRecord]:
        del namespaces, limit
        return []

    async def list_sources_many(self, memory_ids: list[UUID]) -> dict[UUID, list[MemorySource]]:
        return {self.record.memory_id: [self.source]} if self.record.memory_id in memory_ids else {}


class _SemanticPort:
    def __init__(self, memory_id: UUID) -> None:
        self.memory_id = memory_id

    async def search(
        self, query: str, namespaces: list[str], limit: int
    ) -> list[ScoredMemoryReference]:
        del query, namespaces, limit
        return [ScoredMemoryReference(self.memory_id, 0.8)]


class _TemporalPort:
    def __init__(self, memory_id: UUID) -> None:
        self.memory_id = memory_id

    async def search(
        self,
        query: str,
        namespaces: list[str],
        observed_at: datetime,
        limit: int,
    ) -> list[ScoredMemoryReference]:
        del query, namespaces, observed_at, limit
        return [ScoredMemoryReference(self.memory_id, 0.6)]


def _create_session(http: RuntimeHttpClient) -> str:
    response = http.post("/v1/sessions", json={})
    assert response.status_code == 201
    return str(cast(dict[str, object], response.json())["session_id"])


def _submit_and_wait(http: RuntimeHttpClient, session_id: str, text: str) -> str:
    response = http.post(f"/v1/sessions/{session_id}/turns", json={"text": text})
    assert response.status_code == 202
    generation_id = UUID(str(cast(dict[str, object], response.json())["generation_id"]))
    generation = wait_for_generation_terminal(cast(TestClient, http), generation_id)
    assert generation.state.value == "completed", (
        f"generation {generation_id} ended as {generation.state.value}: {generation.error_code}"
    )
    assert generation.output_text is not None
    return generation.output_text


def _memory_items(
    http: RuntimeHttpClient, *, include_history: bool = False
) -> list[dict[str, object]]:
    suffix = "?include_tombstoned=true" if include_history else ""
    return cast(
        list[dict[str, object]],
        cast(dict[str, object], http.get(f"/v1/memory{suffix}").json())["items"],
    )


def _proposals(http: RuntimeHttpClient, status: str) -> list[dict[str, object]]:
    return cast(
        list[dict[str, object]],
        cast(dict[str, object], http.get(f"/v1/memory/proposals?status={status}").json())["items"],
    )


def test_participant_scene_memory_and_management_isolation(client: TestClient) -> None:
    http = cast(RuntimeHttpClient, client)
    owner = _create_session(http)
    alice = client.post("/v1/participants", json={"display_name": "Alice"}).json()["participant_id"]
    bob = client.post("/v1/participants", json={"display_name": "Bob"}).json()["participant_id"]
    private_a = client.post("/v1/sessions", json={"participant_id": alice}).json()["session_id"]
    private_b = client.post("/v1/sessions", json={"participant_id": bob}).json()["session_id"]
    scene = client.post(
        "/v1/scenes", json={"display_name": "朋友聚会", "participant_ids": [alice, bob]}
    ).json()["scene_id"]
    shared_a = client.post(
        "/v1/sessions", json={"participant_id": alice, "scene_id": scene}
    ).json()["session_id"]
    shared_b = client.post("/v1/sessions", json={"participant_id": bob, "scene_id": scene}).json()[
        "session_id"
    ]
    assert client.post("/v1/sessions", json={"scene_id": scene}).status_code == 422
    assert (
        client.post(
            "/v1/sessions", json={"participant_id": alice, "user_scope": "local"}
        ).status_code
        == 422
    )
    for session, text in [
        (owner, "请记住:我喜欢咖啡"),
        (private_a, "请记住:我喜欢蓝色"),
        (shared_a, "请记住:我喜欢爬山"),
    ]:
        _submit_and_wait(http, session, text)

    def memories(session: str) -> list[dict[str, Any]]:
        return client.get(f"/v1/memory?session_id={session}").json()["items"]

    a_memory = memories(private_a)[0]
    assert memories(private_b) == []
    assert all(
        "蓝色" not in item["text"] and "咖啡" not in item["text"] for item in memories(shared_b)
    )
    assert memories(shared_a) == memories(shared_b)
    continued_a = client.post("/v1/sessions", json={"participant_id": alice}).json()["session_id"]
    assert memories(continued_a) == memories(private_a)
    assert (
        client.get("/v1/memory").json()["items"][0]["namespace"] == "character/default/user/local"
    )
    for method, suffix, body in [
        ("patch", "", {"text": "changed"}),
        ("put", "/pinned", {"pinned": True}),
    ]:
        assert (
            getattr(client, method)(
                f"/v1/sessions/{private_b}/memory/{a_memory['memory_id']}{suffix}", json=body
            ).status_code
            == 404
        )
    assert (
        client.delete(f"/v1/sessions/{private_b}/memory/{a_memory['memory_id']}").status_code == 404
    )
    assert (
        client.get(f"/v1/memory/{a_memory['memory_id']}/sources?session_id={shared_b}").status_code
        == 404
    )
    _submit_and_wait(http, private_a, "我喜欢紫色")
    proposals = client.get(f"/v1/memory/proposals?session_id={private_a}&status=pending").json()[
        "items"
    ]
    assert proposals
    assert (
        client.post(
            f"/v1/sessions/{private_b}/memory/proposals/{proposals[0]['proposal_id']}/decision",
            json={"decision": "reject"},
        ).status_code
        == 404
    )
    assert (
        client.put(
            "/v1/photo-memory/settings", json={"retention_enabled": True, "expected_revision": 0}
        ).status_code
        == 200
    )
    photo_settings = client.get(f"/v1/photo-memory?session_id={private_a}").json()["settings"]
    assert photo_settings["retention_enabled"] is False
    a_state = client.get(f"/v1/sessions/{private_a}/character-state").json()
    b_state = client.get(f"/v1/sessions/{private_b}/character-state").json()
    assert a_state["user_scope"] != b_state["user_scope"]
    assert a_state["revision"] > b_state["revision"]
    assert (
        client.post(f"/v1/sessions/{continued_a}/reset", json={"confirm": True}).status_code == 200
    )
    assert memories(private_a) == []
    assert memories(owner) and memories(shared_b)
    assert client.get(f"/v1/sessions/{private_a}/recovery").json()["messages"] == []
