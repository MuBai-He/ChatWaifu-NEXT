"""Owner admission and durable sync semantics through actual Runtime HTTP/SQLite."""

from typing import Any, Protocol, cast
from uuid import UUID, uuid4

import pytest
from chatwaifu_protocol.base import JsonObject
from chatwaifu_runtime.bootstrap.container import RuntimeContainer
from chatwaifu_runtime.config.settings import Settings
from chatwaifu_runtime.main import create_app
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx2 import Response


class Push(Protocol):
    def __call__(
        self,
        *mutations: dict[str, Any],
        policies: list[dict[str, Any]] | None = None,
        epoch: int = 0,
    ) -> Response: ...


type SyncFixture = tuple[TestClient, str, str, Push]


@pytest.fixture
def sync(client: TestClient) -> SyncFixture:
    session = client.post("/v1/sessions", json={}).json()["session_id"]
    device = str(uuid4())

    def push(
        *mutations: dict[str, Any], policies: list[dict[str, Any]] | None = None, epoch: int = 0
    ) -> Response:
        return client.post(
            "/v1/personal-information/sync/push",
            json={
                "session_id": session,
                "device_id": device,
                "policy_epoch": epoch,
                "mutations": list(mutations),
                "policies": policies or [],
            },
        )

    return client, session, device, push


def mutation(key: str = "source:one", revision: int = 0, **updates: Any) -> dict[str, Any]:
    return {
        "operation_id": str(uuid4()),
        "expected_revision": revision,
        "record": {
            "record_id": key,
            "kind": "source",
            "room_id": "room:one",
            "text": "周四开会",
            "occurred_at": 1791800000000,
            **updates,
        },
    }


def test_local_only_keeps_phone_archive_searchable_without_model_calls(
    runtime_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chatwaifu_runtime.agent.harness_skills import HarnessSkills
    from chatwaifu_runtime.runtime_skills.errors import SkillExecutionError

    knowledge = runtime_settings.knowledge.model_copy(update={"enabled": True, "local_only": True})
    app = create_app(runtime_settings.model_copy(update={"knowledge": knowledge}))
    runtime = app.state.container
    calls: list[str] = []

    async def forbidden(*args: object, **kwargs: object) -> str:
        calls.append("model")
        raise AssertionError("unexpected provider request")

    monkeypatch.setattr(runtime.model_configurations, "complete", forbidden)
    monkeypatch.setattr(runtime.model_configurations, "embed", forbidden)
    with TestClient(app, headers={"Authorization": f"Bearer {runtime.capability_token}"}) as c:
        sid = c.post("/v1/sessions", json={}).json()["session_id"]
        device = str(uuid4())
        status = c.get("/v1/personal-information/status").json()
        assert status["local_only"] and not status["model_ready"]
        assert not status["runtime_processing_supported"]
        assert runtime.knowledge.index is None

        async def unexpected_claim() -> None:
            raise AssertionError("local mode must not lease a pending observation")

        monkeypatch.setattr(runtime.harness.repository, "claim", unexpected_claim)
        assert c.portal is not None
        assert c.portal.call(runtime.harness.run_once) is False
        monkeypatch.setattr(runtime.harness.repository, "pending_owner_reviews", forbidden)
        monkeypatch.setattr(runtime.harness.repository, "next_recheck", forbidden)
        c.portal.call(runtime.harness._continue_owner_reviews)
        c.portal.call(runtime.harness._recheck_intents)
        origin = {"source_type": "wechat_root"}
        batch = [mutation("source:exact", text="请提交报告" + "补充资料" * 150, origin=origin)]
        batch.extend(mutation(f"source:partial{i}", text="报告", origin=origin) for i in range(98))
        batch.append(
            mutation(
                "memory:derived",
                kind="memory",
                text="派生笔记",
                title="整理结果",
                confirmed=True,
                origin=origin,
            )
        )
        pushed = c.post(
            "/v1/personal-information/sync/push",
            json={"session_id": sid, "device_id": device, "policy_epoch": 0, "mutations": batch},
        )
        assert pushed.status_code == 200, pushed.text
        handoff = c.post(
            "/v1/personal-information/processing",
            json={
                "session_id": sid,
                "device_id": device,
                "room_ids": ["room:one"],
                "action": "prepare",
            },
        )
        assert handoff.status_code == 403
        status = c.get("/v1/knowledge/status", params={"session_id": sid}).json()
        assert status["local_only"] and status["index_retry_limit"] == 20
        assert c.post("/v1/knowledge/index/retry", json={"session_id": sid}).status_code == 403
        result = c.post("/v1/knowledge/query", json={"session_id": sid, "question": "提交报告"})
        assert result.status_code == 200, result.text
        data = result.json()
        assert data["sources"][0]["record_id"] == "source:exact"
        assert data["claims"] == [] and "本地" in data["limitations"]
        assert c.portal is not None
        archived = c.portal.call(
            runtime.knowledge.repository.weixin_archive_candidates,
            "local",
            ("提交", "交报", "报告"),
        )
        assert archived[0].record_id == "source:exact"
        assert not c.portal.call(
            runtime.knowledge.repository.weixin_archive_candidates,
            "local",
            ("派生", "生笔", "笔记"),
        )
        # A grant to read an assistant tool is not permission for the next
        # model round to see inbox data (also present in sync conflict reviews).
        tools = HarnessSkills(runtime.harness, runtime.harness_review)
        tools.review_query = runtime.harness_review.list
        monkeypatch.setattr(runtime.harness, "resources", forbidden)
        args: JsonObject = {}
        assert c.portal.call(tools.query, sid, args) == {
            "available": False,
            "reason": "knowledge_local_only",
        }
        with pytest.raises(SkillExecutionError, match="本地"):
            args["action"] = "review"
            c.portal.call(tools.manage, sid, args)
        assert calls == []


def test_sensitive_archive_stays_readable_without_tool_summary_or_graph_export(
    sync: SyncFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chatwaifu_runtime.knowledge.indexer import GraphIndex, KnowledgeIndexer
    from chatwaifu_runtime.knowledge.skill import KnowledgeSearchSkill
    from chatwaifu_runtime.runtime_skills.errors import SkillExecutionError

    c, session, _, push = sync
    assert c.portal
    runtime = cast(RuntimeContainer, cast(FastAPI, c.app).state.container)
    runtime.knowledge.enabled = True
    marker = "海风小屋的密码是合成标记"
    assert push(mutation("source:protected", text=marker)).status_code == 200
    calls: list[str] = []

    class Index:
        async def index(self, *args: object) -> None:
            calls.append("index")

    async def complete(role: str, system: str, user: str) -> str:
        calls.append(role)
        return '{"claims":[]}'

    monkeypatch.setattr(runtime.model_configurations, "complete", complete)
    response = c.post("/v1/knowledge/query", json={"session_id": session, "question": "海风小屋"})
    assert response.status_code == 200 and marker in response.text
    assert not response.json()["claims"] and "本地" in response.json()["limitations"]
    skill = KnowledgeSearchSkill(runtime.knowledge)
    for arguments in ({"question": "海风小屋"}, {"reference": "source:protected", "revision": 1}):
        with pytest.raises(SkillExecutionError, match="本地"):
            c.portal.call(skill.__call__, session, cast(JsonObject, arguments))
    indexer = KnowledgeIndexer(runtime.knowledge_graph, cast(GraphIndex, Index()))
    assert not c.portal.call(indexer.run_once)
    assert not calls
    state = c.portal.call(
        runtime.database.fetchone,
        "SELECT state,attempts FROM knowledge_jobs WHERE record_id='source:protected'",
    )
    assert state is not None and tuple(state) == ("held", 0)
    # A neutral title does not declassify a summary of a protected source.
    assert (
        push(
            mutation(
                "source:other",
                text="下周再讨论",
                sent_by_owner=True,
                room_id="room:two",
                occurred_at=1791800000000 + 86400000,
            )
        ).status_code
        == 200
    )
    assert (
        push(
            mutation(
                "memo:mixed",
                kind="memory",
                title="屋顶规划",
                text="提议维修",
                confirmed=True,
                source_refs=[
                    {"record_id": key, "revision": 1}
                    for key in ("source:protected", "source:other")
                ],
            )
        ).status_code
        == 200
    )
    info = c.get("/v1/knowledge/records/memo:mixed", params={"session_id": session}).json()
    assert info["source_summary"] == {
        "authors": "mixed",
        "count": 2,
        "cross_room": True,
        "restricted": True,
        "earliest": 1791800000000,
        "latest": 1791886400000,
        "needs_review": True,
    }
    packet = c.portal.call(
        runtime.memory.retrieve_context, UUID(session), uuid4(), "default", "屋顶规划"
    )
    assert not packet.knowledge_evidence
    with pytest.raises(SkillExecutionError, match="本地"):
        query_params: JsonObject = {"reference": "memo:mixed", "revision": 1}
        c.portal.call(skill.__call__, session, query_params)
    assert not calls


def test_local_only_fences_saved_background_routes(
    runtime_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chatwaifu_runtime.providers.model_config import ModelRole, ModelRoleConfig

    knowledge = runtime_settings.knowledge.model_copy(update={"enabled": True, "local_only": True})
    app = create_app(runtime_settings.model_copy(update={"knowledge": knowledge}))
    service = app.state.container
    with TestClient(app) as c:
        assert c.portal is not None
        models = service.model_configurations
        saved = models.get

        def remote(role: ModelRole) -> ModelRoleConfig:
            return saved(role).model_copy(
                update={
                    "enabled": True,
                    "provider": "openai_compatible",
                    "base_url": "https://fixture.invalid/v1",
                }
            )

        async def unexpected(*args: object, **kwargs: object) -> None:
            pytest.fail("background provider invoked while local-only")

        monkeypatch.setattr(models, "get", remote)
        monkeypatch.setattr(models, "_embed_remote", unexpected)
        monkeypatch.setattr(models, "_complete", unexpected)
        assert c.portal.call(models.embed, ["marker"]) == []
        assert not models.describe().semantic_capability
        assert c.portal.call(models.complete, "memory_extraction", "extract", "marker") == ""
        assert c.portal.call(models.complete, "memory_summary", "summarize", "marker") == ""


def test_viewer_credential_is_session_bound_and_cannot_escape_knowledge(sync: SyncFixture) -> None:
    c, s, d, _push = sync
    other = c.post("/v1/sessions", json={}).json()["session_id"]
    viewer = c.post("/v1/knowledge/viewer-session", json={"session_id": s, "device_id": d})
    assert viewer.status_code == 200, viewer.text
    assert "HttpOnly" in viewer.headers["set-cookie"]
    cookie = viewer.json()["cookie"].split(";", 1)[0]
    scoped = {"Authorization": "", "Cookie": cookie}
    assert (
        c.get("/v1/knowledge/status", params={"session_id": s}, headers=scoped).status_code == 200
    )
    assert (
        c.get("/v1/knowledge/status", params={"session_id": other}, headers=scoped).status_code
        == 403
    )
    for path in ("/v1/sessions", "/v1/personal-information/status", "/v1/model-configs"):
        assert c.get(path, headers=scoped).status_code == 401
    assert (
        c.post(
            "/v1/knowledge/viewer-session", json={"session_id": s, "device_id": d}, headers=scoped
        ).status_code
        == 401
    )
    assert (
        c.post(
            "/v1/knowledge/query", json={"session_id": other, "question": "test"}, headers=scoped
        ).status_code
        == 403
    )
    # A newly opened native viewer revokes that device's previous credential.
    assert (
        c.post("/v1/knowledge/viewer-session", json={"session_id": s, "device_id": d}).status_code
        == 200
    )
    assert (
        c.get("/v1/knowledge/status", params={"session_id": s}, headers=scoped).status_code == 401
    )


def test_conversation_recall_filters_raw_sources_before_ranking_and_packing(
    sync: SyncFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collections.abc import AsyncIterator

    from chatwaifu_runtime.providers.contracts import (
        LlmRequest,
        LlmResponseCompleted,
        LlmStreamEvent,
        LlmTextDelta,
    )
    from chatwaifu_runtime.providers.demo_llm import DemoLlmProvider

    c, session, _, push = sync
    runtime = cast(RuntimeContainer, cast(FastAPI, c.app).state.container)
    runtime.knowledge.enabled = True
    calls: list[LlmRequest] = []

    async def stream(self: DemoLlmProvider, request: LlmRequest) -> AsyncIterator[LlmStreamEvent]:
        calls.append(request)
        yield LlmTextDelta("模拟答复")
        yield LlmResponseCompleted("stop")

    monkeypatch.setattr(DemoLlmProvider, "stream", stream)
    title = "海岬排练室"
    keep = mutation(
        "memo:target",
        kind="memory",
        title=title,
        text="地点在北门蓝房间。" + "合成说明" * 65,
        confirmed=True,
    )
    secret = mutation(
        "memo:secret", kind="memory", title=title, text="密码是虚构标记", confirmed=True
    )
    assert push(keep, secret).status_code == 200
    assert (
        push(*(mutation(f"raw:{i}", text=title + "原文噪声") for i in range(24))).status_code == 200
    )
    # The owner archive mixes raw messages and confirmed objects. Exact titles
    # must survive its shortlist even when newer messages repeat the full title.
    result = c.post(
        "/v1/knowledge/query", json={"session_id": session, "question": title, "answer": False}
    )
    assert result.status_code == 200
    assert {item["record_id"] for item in result.json()["sources"][:2]} == {
        "memo:target",
        "memo:secret",
    }
    assert c.portal
    packet = c.portal.call(
        runtime.memory.retrieve_context, UUID(session), uuid4(), "default", title
    )
    assert [r.evidence.reference for r in packet.knowledge_evidence] == ["memo:target"]
    assert packet.knowledge_evidence[0].subject == "reported_legacy"
    reply = c.post(f"/v1/sessions/{session}/turns", json={"text": "请回忆一下海岬排练室的情况"})
    assert reply.status_code == 202
    from runtime_wait import wait_for_generation_terminal

    wait_for_generation_terminal(c, UUID(reply.json()["generation_id"]))
    assert any("北门蓝房间" in repr(call.context) for call in calls)
    assert all("北门蓝房间" not in repr(call.history) for call in calls)
    assert all("虚构标记" not in repr(call) and "原文噪声" not in repr(call) for call in calls)
    unrelated = c.portal.call(
        runtime.memory.retrieve_context, UUID(session), uuid4(), "default", "未收录的石墨台灯"
    )
    assert not unrelated.knowledge_evidence


def test_derived_record_is_not_retrievable_after_source_exclusion(sync: SyncFixture) -> None:
    c, s, _d, push = sync
    assert push(mutation()).status_code == 200
    assert (
        push(
            mutation(
                "memory:one",
                kind="memory",
                room_id="manual",
                title="项目事实",
                confirmed=True,
                source_refs=[{"record_id": "source:one", "revision": 1}],
            )
        ).status_code
        == 200
    )
    path = "/v1/knowledge/records/memory:one"
    assert c.get(path, params={"session_id": s}).status_code == 200
    assert (
        push(
            policies=[
                {
                    "operation_id": str(uuid4()),
                    "room_id": "room:one",
                    "expected_revision": 0,
                    "excluded": True,
                }
            ]
        ).status_code
        == 200
    )
    assert c.get(path, params={"session_id": s}).status_code == 403
    assert c.get("/v1/knowledge/records", params={"session_id": s}).json()["items"] == []


def test_conflict_resolution_is_version_checked_and_has_device_change(sync: SyncFixture) -> None:
    c, s, d, push = sync
    push(mutation())
    push(mutation(revision=1, text="网页周五"))
    receipt = push(mutation(revision=1, text="手机周六")).json()["receipts"][0]
    path = "/v1/knowledge/conflicts/" + receipt["conflict_id"] + "/resolve"
    body = {
        "session_id": s,
        "keep_local": False,
        "expected_revision": 1,
        "operation_id": str(uuid4()),
    }
    assert c.post(path, json=body).status_code == 409
    body["expected_revision"] = 2
    assert c.post(path, json=body).status_code == 200
    changes = c.get(
        "/v1/personal-information/sync/pull", params={"session_id": s, "device_id": d}
    ).json()["changes"]
    assert changes[-1]["kind"] == "conflict_resolved"
    assert changes[-1]["value"]["record"]["text"] == "网页周五"


def test_push_pull_retry_and_device_ack(sync: SyncFixture) -> None:
    c, s, d, push = sync
    change = mutation()
    first = push(change)
    assert first.status_code == 200, first.text
    again = push(change)
    assert again.json() == first.json()
    batch = c.get(
        "/v1/personal-information/sync/pull", params={"session_id": s, "device_id": d}
    ).json()
    assert len(batch["changes"]) == 1
    assert batch["changes"][0]["value"]["revision"] == 1
    assert (
        c.post(
            "/v1/personal-information/sync/ack",
            json={"session_id": s, "device_id": d, "cursor": batch["cursor"]},
        ).status_code
        == 200
    )
    status = c.get("/v1/knowledge/status", params={"session_id": s}).json()
    assert status["records"] == 1 and status["devices"][0]["acknowledged"] == batch["cursor"]


def test_cursor_receipt_does_not_claim_phone_applied_a_record(sync: SyncFixture) -> None:
    c, s, d, push = sync
    push(mutation())
    ack: dict[str, Any] = {"session_id": s, "device_id": d, "cursor": 1}
    assert c.post("/v1/personal-information/sync/ack", json=ack).status_code == 200
    path = "/v1/knowledge/records/source:one"
    assert c.get(path, params={"session_id": s}).json()["sync"]["applied_devices"] == 0
    ack["applied"] = [{"record_id": "source:one", "revision": 1}]
    assert c.post("/v1/personal-information/sync/ack", json=ack).status_code == 200
    assert c.get(path, params={"session_id": s}).json()["sync"]["applied_devices"] == 1
    push(mutation(revision=1, text="网页又改期"))
    assert c.get(path, params={"session_id": s}).json()["sync"]["applied_devices"] == 0


def test_forgetting_scrubs_old_sync_versions_and_retry_receipts(sync: SyncFixture) -> None:
    c, s, d, push = sync
    first = mutation(text="这段合成私密文字应被遗忘")
    push(first)
    forget = mutation(revision=1)
    forget["action"] = "forget"
    push(forget)
    versions = c.get("/v1/personal-information/sync/pull", params={"session_id": s, "device_id": d})
    assert "合成私密文字" not in versions.text
    assert "合成私密文字" not in push(first).text
    assert (
        c.get(
            "/v1/knowledge/records/source:one", params={"session_id": s, "revision": 1}
        ).status_code
        == 404
    )


def test_withdrawal_hides_evidence_and_derivatives_but_preserves_private_archive(
    sync: SyncFixture,
) -> None:
    c, session, device, push = sync
    origin = {"source_type": "wechat_root"}
    source = mutation(text="合成海崖标记", origin=origin)
    child = mutation(
        "memory:summary",
        kind="memory",
        title="合成派生结果",
        confirmed=True,
        source_refs=[{"record_id": "source:one", "revision": 1}],
    )
    assert push(source, child).status_code == 200
    withdrawal = {**mutation(text="", origin=origin), "action": "withdraw"}
    stale = push(withdrawal)
    assert stale.status_code == 200, stale.text
    assert stale.json()["receipts"][0]["status"] == "conflict"
    assert stale.json()["receipts"][0]["revision"] == 1
    assert "合成海崖" not in stale.text
    withdrawal.update(expected_revision=1, operation_id=str(uuid4()))
    reply = push(withdrawal)
    assert reply.status_code == 200, reply.text
    epoch = reply.json()["policy_epoch"]
    ack = reply.json()["receipts"][0]
    assert ack["status"] == "accepted" and ack["record"]["deleted"]
    assert ack["revision"] == 2 and ack["record"]["text"] == ""
    assert push(withdrawal).json()["receipts"][0] == ack
    assert (
        push({**withdrawal, "operation_id": str(uuid4())}, epoch=epoch).json()["receipts"][0][
            "revision"
        ]
        == 2
    )
    for key in ("source:one", "memory:summary"):
        for rev in ({}, {"revision": 1}):
            assert (
                c.get(
                    f"/v1/knowledge/records/{key}", params={"session_id": session, **rev}
                ).status_code
                == 404
            )
    history = c.get(
        "/v1/personal-information/sync/pull", params={"session_id": session, "device_id": device}
    )
    assert "合成海崖" not in history.text and "合成派生" not in history.text
    assert "合成海崖" not in push(source).text
    assert "合成派生" not in push(child).text
    assert c.get("/v1/personal-information/status").json()["supports_source_withdrawal"]
    assert c.portal
    db = cast(RuntimeContainer, cast(FastAPI, c.app).state.container).database
    row = c.portal.call(
        db.fetchone,
        "SELECT json_extract(payload,'$.text') FROM knowledge_versions "
        "WHERE owner='local' AND record_id='source:one' AND revision=1",
    )
    assert row is not None and row[0] == "合成海崖标记"
    assert not c.portal.call(
        db.fetchall,
        "SELECT record_id FROM knowledge_fts WHERE record_id IN ('source:one','memory:summary')",
    )
    assert not c.portal.call(
        db.fetchall,
        "SELECT 1 FROM knowledge_confirmed_fts WHERE record_id IN ('source:one','memory:summary')",
    )
    assert push({**mutation(revision=2), "action": "forget"}, epoch=epoch).status_code == 200
    assert not c.portal.call(
        db.fetchall, "SELECT 1 FROM knowledge_versions WHERE payload LIKE '%合成海崖%'"
    )


def test_withdrawal_can_precede_upload_without_overwriting_other_objects(sync: SyncFixture) -> None:
    _, _, _, push = sync
    tombstone: dict[str, Any] = {
        **mutation(text="", origin={"source_type": "wechat_root"}),
        "action": "withdraw",
    }
    invalid = {**tombstone, "record": {**tombstone["record"], "text": "不得携带正文"}}
    assert push(invalid).status_code == 422
    result = push(tombstone).json()
    assert result["receipts"][0]["record"]["deleted"]
    assert (
        push(mutation(), epoch=result["policy_epoch"]).json()["receipts"][0]["discarded"]
        == "forgotten_source"
    )
    mismatched = {
        **tombstone,
        "operation_id": str(uuid4()),
        "record": {**tombstone["record"], "room_id": "room:other"},
    }
    assert (
        push(mismatched, epoch=result["policy_epoch"]).json()["receipts"][0]["status"] == "blocked"
    )


def test_concurrent_edit_retains_both_values(sync: SyncFixture) -> None:
    c, s, d, push = sync
    assert push(mutation()).status_code == 200
    assert push(mutation(revision=1, text="改周五")).json()["receipts"][0]["status"] == "accepted"
    result = push(mutation(revision=1, text="手机离线改周六")).json()["receipts"][0]
    assert result["status"] == "conflict" and result["current"]["text"] == "改周五"
    conflicts = c.get("/v1/knowledge/conflicts", params={"session_id": s}).json()["items"]
    assert conflicts[0]["proposed"]["record"]["text"] == "手机离线改周六"
    batch = c.get(
        "/v1/personal-information/sync/pull", params={"session_id": s, "device_id": d}
    ).json()
    assert [x["value"]["text"] for x in batch["changes"]] == ["周四开会", "改周五"]


def test_policy_retry_and_exclusion_fence(sync: SyncFixture) -> None:
    c, s, _d, push = sync
    policy = {
        "operation_id": str(uuid4()),
        "room_id": "room:one",
        "expected_revision": 0,
        "excluded": True,
    }
    first = push(policies=[policy])
    assert first.status_code == 200
    assert push(policies=[policy]).status_code == 200
    assert c.get("/v1/knowledge/status", params={"session_id": s}).json()["policy_epoch"] == 1
    assert push(mutation()).status_code == 409
    response = push(mutation(), epoch=1).json()["receipts"][0]
    assert response["status"] == "blocked" and response["reason"] == "conversation_excluded"
    restore = {**policy, "operation_id": str(uuid4()), "expected_revision": 1, "excluded": False}
    assert push(policies=[restore], epoch=1).status_code == 200
    assert push(mutation(), epoch=2).json()["receipts"][0]["status"] == "accepted"


def test_forgetting_cannot_be_undone_by_delayed_upload(sync: SyncFixture) -> None:
    c, s, _d, push = sync
    push(mutation())
    delete = mutation(revision=1)
    delete["action"] = "forget"
    assert push(delete).json()["receipts"][0]["record"]["deleted"]
    assert push(mutation(revision=2), epoch=1).json()["receipts"][0]["status"] == "conflict"
    assert c.get("/v1/knowledge/status", params={"session_id": s}).json()["records"] == 0


def test_changed_operation_payload_is_rejected(sync: SyncFixture) -> None:
    _c, _s, _d, push = sync
    op = mutation()
    push(op)
    op["record"]["text"] = "changed under reused id"
    assert push(op).status_code == 409


def test_private_owner_only_and_redacted_validation(sync: SyncFixture) -> None:
    c, s, d, _push = sync
    body = {
        "session_id": str(uuid4()),
        "device_id": d,
        "policy_epoch": 0,
        "mutations": [mutation()],
    }
    assert c.post("/v1/personal-information/sync/push", json=body).status_code == 403
    body["session_id"] = s
    body["secret_marker"] = "private-secret-canary"
    result = c.post("/v1/personal-information/sync/push", json=body)
    assert result.status_code == 422 and "private-secret-canary" not in result.text
    assert (
        c.get(
            "/v1/knowledge/status",
            params={"session_id": s},
            headers={"Authorization": "Bearer invalid"},
        ).status_code
        == 401
    )


def test_source_references_must_exist_at_exact_revision(sync: SyncFixture) -> None:
    _c, _s, _d, push = sync
    push(mutation())
    wrong = mutation(
        "memory:one",
        kind="memory",
        title="开会约定",
        confirmed=True,
        source_refs=[{"record_id": "source:one", "revision": 99}],
    )
    assert push(wrong).status_code == 409
    wrong["record"]["source_refs"][0]["revision"] = 1
    assert push(wrong).json()["receipts"][0]["status"] == "accepted"


def test_pull_cursor_paginates_without_skipping(sync: SyncFixture) -> None:
    c, s, d, push = sync
    push(*(mutation(f"source:{i}") for i in range(4)))
    params = {"session_id": s, "device_id": d, "limit": 2}
    first = c.get("/v1/personal-information/sync/pull", params=params).json()
    second = c.get(
        "/v1/personal-information/sync/pull", params={**params, "after": first["cursor"]}
    ).json()
    assert first["more"] and not second["more"]
    assert len({x["id"] for x in first["changes"] + second["changes"]}) == 4


def test_clients_cannot_forge_formal_memory_origin(sync: SyncFixture) -> None:
    c, session, _device, push = sync
    candidate = mutation(
        "formal:" + str(uuid4()),
        kind="memory",
        title="伪造命名空间",
        confirmed=True,
        origin={
            "source_type": "formal_memory",
            "memory_id": str(uuid4()),
            "namespace": "user/local/global",
        },
    )
    assert push(candidate).status_code == 403
    assert c.get("/v1/knowledge/status", params={"session_id": session}).json()["records"] == 0


def test_collection_filters_before_paging_and_cursor_is_scope_bound(sync: SyncFixture) -> None:
    c, session, _device, push = sync
    # Memories are older than more than a page of source records.
    for i in range(3):
        assert (
            push(
                mutation(f"memory:{i}", kind="memory", title=f"确认资料 {i}", confirmed=True)
            ).status_code
            == 200
        )
    for start in (0, 100):
        assert (
            push(*(mutation(f"source:{i}") for i in range(start, start + 100))).status_code == 200
        )
    params = {"session_id": session, "collection": True, "limit": 2}
    first = c.get("/v1/knowledge/records", params=params).json()
    assert len(first["items"]) == 2
    assert all(item["kind"] == "memory" for item in first["items"])
    assert first["next_cursor"]
    second = c.get(
        "/v1/knowledge/records", params={**params, "cursor": first["next_cursor"]}
    ).json()
    assert len(second["items"]) == 1 and second["next_cursor"] is None
    assert len({item["record_id"] for item in first["items"] + second["items"]}) == 3
    assert (
        c.get(
            "/v1/knowledge/records",
            params={**params, "kind": "todo", "cursor": first["next_cursor"]},
        ).status_code
        == 400
    )
    assert (
        push(
            policies=[
                {
                    "operation_id": str(uuid4()),
                    "room_id": "room:one",
                    "expected_revision": 0,
                    "excluded": True,
                }
            ]
        ).status_code
        == 200
    )
    assert (
        c.get(
            "/v1/knowledge/records", params={**params, "cursor": first["next_cursor"]}
        ).status_code
        == 409
    )
    assert c.get("/v1/knowledge/records", params=params).json()["items"] == []


def test_pdf_body_is_indexed_with_page_and_fenced_by_original(
    runtime_settings: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    from base64 import b64encode
    from io import BytesIO
    from pathlib import Path

    from chatwaifu_runtime.config.settings import KnowledgeConfig
    from chatwaifu_runtime.main import create_app
    from pypdf import PdfWriter
    from pypdf.generic import (
        DecodedStreamObject,
        DictionaryObject,
        NameObject,
    )

    # The material worker is a real subprocess. Include the source checkout on its import path.
    runtime_src = str(Path(__file__).resolve().parents[1] / "src")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join((runtime_src, os.getenv("PYTHONPATH", ""))))
    app = create_app(
        runtime_settings.model_copy(update={"knowledge": KnowledgeConfig(enabled=True)})
    )
    writer = PdfWriter()
    writer.add_blank_page(width=300, height=300)
    blank = BytesIO()
    writer.write(blank)
    page = writer.add_blank_page(width=300, height=300)
    fonts = DictionaryObject()
    fonts[NameObject("/F1")] = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): fonts})
    content = DecodedStreamObject()
    content.set_data(b"BT /F1 14 Tf 30 220 Td (Check in at East Window Two) Tj ET")
    page[NameObject("/Contents")] = writer._add_object(content)  # pyright: ignore[reportPrivateUsage]
    pdf = BytesIO()
    writer.write(pdf)

    with TestClient(
        app, headers={"Authorization": f"Bearer {app.state.container.capability_token}"}
    ) as client:
        session = client.post("/v1/sessions", json={}).json()["session_id"]
        device = str(uuid4())
        sync_path = "/v1/personal-information/sync/"
        common = {"session_id": session, "device_id": device, "policy_epoch": 0}
        original = mutation(
            "source:pdf",
            text="微信 PDF 附件 Meeting.pdf",
            sender_name="小英",
            origin={"source_type": "wechat_pdf_message", "pdf_name": "Meeting.pdf"},
        )
        assert (
            client.post(sync_path + "push", json={**common, "mutations": [original]}).status_code
            == 200
        )
        upload = {
            "session_id": session,
            "original": {"record_id": "source:pdf", "revision": 1},
            "name": "Meeting.pdf",
            "data": b64encode(pdf.getvalue()).decode(),
        }
        endpoint = sync_path + "attachment/pdf"
        member = client.post("/v1/participants", json={"display_name": "测试成员"}).json()
        scene = client.post(
            "/v1/scenes",
            json={"display_name": "测试群", "participant_ids": ["local", member["participant_id"]]},
        ).json()
        shared = client.post("/v1/sessions", json={"scene_id": scene["scene_id"]}).json()
        shared_id = shared["session_id"]
        assert client.post(endpoint, json={**upload, "session_id": shared_id}).status_code == 403
        invalid = client.post(endpoint, json={**upload, "data": "fixture-not-base64"})
        assert invalid.status_code == 422 and "fixture-not-base64" not in invalid.text
        scan = client.post(endpoint, json={**upload, "data": b64encode(blank.getvalue()).decode()})
        assert scan.status_code == 422 and scan.json()["detail"] == "pdf_text_unavailable"
        assert client.post(endpoint, json={**upload, "name": "other.pdf"}).status_code == 409
        response = client.post(endpoint, json=upload)
        assert response.status_code == 200, response.text
        assert response.json() == {"status": "searchable", "pages": 1}
        assert client.post(sync_path + "attachment/pdf", json=upload).json()["pages"] == 1
        params = {"session_id": session, "q": "East Window"}
        results = client.get("/v1/knowledge/records", params=params).json()["items"]
        assert len(results) == 1
        assert results[0]["origin"]["pdf_page"] == 2
        assert results[0]["source_refs"] == [upload["original"]]
        assert results[0]["sender_name"] == "小英"
        query = {"session_id": session, "question": "East Window", "answer": False}
        source = client.post("/v1/knowledge/query", json=query).json()["sources"][0]
        assert source["pdf_page"] == 2 and source["original"] == upload["original"]
        assert (
            client.get(
                "/v1/knowledge/records", params={**params, "session_id": shared_id}
            ).status_code
            == 403
        )
        assert (
            client.post(
                sync_path + "push",
                json={**common, "mutations": [mutation(results[0]["record_id"])]},
            ).status_code
            == 403
        )
        assert (
            client.post(
                sync_path + "push",
                json={
                    **common,
                    "policies": [
                        {
                            "operation_id": str(uuid4()),
                            "room_id": "room:one",
                            "expected_revision": 0,
                            "excluded": True,
                        }
                    ],
                },
            ).status_code
            == 200
        )
        assert client.get("/v1/knowledge/records", params=params).json()["items"] == []
        assert client.post("/v1/knowledge/query", json=query).json()["sources"] == []
        assert client.post(sync_path + "attachment/pdf", json=upload).status_code == 409
        forget = {**mutation("source:pdf", revision=1), "action": "forget"}
        forgotten = client.post(
            sync_path + "push", json={**common, "policy_epoch": 1, "mutations": [forget]}
        )
        assert forgotten.json()["receipts"][0]["status"] == "accepted"
        page_path = "/v1/knowledge/records/" + results[0]["record_id"]
        assert client.get(page_path, params={"session_id": session}).status_code == 404
        assert client.post(endpoint, json=upload).status_code == 409
