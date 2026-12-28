"""Evaluation consumes real permissioned tools and preserves actual call evidence."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

import httpx2
import pytest
from chatwaifu_protocol.base import JsonObject
from chatwaifu_runtime.bootstrap.container import RuntimeContainer
from chatwaifu_runtime.config.settings import PublicWebConfig, Settings
from chatwaifu_runtime.conversation.source_context import SourceContextPacket
from chatwaifu_runtime.providers.contracts import (
    LlmInputBudget,
    LlmRequest,
    LlmResponseCompleted,
    LlmStreamEvent,
    LlmTextDelta,
    LlmToolCall,
    LlmToolCallingUnavailableError,
    LlmToolCallRequested,
    LlmUsage,
)
from chatwaifu_runtime.runtime_skills.agent_router import RuntimeSkillRouter
from chatwaifu_runtime.runtime_skills.errors import SkillExecutionError
from chatwaifu_runtime.runtime_skills.public_web_providers import (
    ProviderSearchResponse,
    ProviderSearchResult,
)
from chatwaifu_runtime.runtime_skills.transports import ValidatedMcpEndpoint

from tools.runtime_source_evaluation import (
    ProviderRequestLimit,
    RuntimeMissingTerminal,
    RuntimeSourceEvaluation,
)
from tools.source_decision_evaluation import DECISION_NAME


@pytest.mark.parametrize("configured", ["system", "cloudflare"])
@pytest.mark.parametrize("requested", [None, "system", "cloudflare"])
@pytest.mark.parametrize("allow_once", [True, False])
async def test_source_resolver_configuration_controls_actual_permissioned_read(
    runtime_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    configured: Literal["system", "cloudflare"],
    requested: str | None,
    allow_once: bool,
) -> None:
    actual: list[JsonObject] = []

    class RequestedResolver(_Provider):
        async def stream(self, request: LlmRequest) -> AsyncIterator[LlmStreamEvent]:
            self.requests.append(request)
            if not request.tool_exchanges:
                tool = next(t for t in request.tools if t.input_schema.get("required") == ["url"])
                arguments: JsonObject = {"url": "https://source.example/"}
                if requested is not None:
                    arguments["dns_resolver"] = requested
                yield LlmToolCallRequested(LlmToolCall("read-source", tool.name, arguments))
                yield LlmResponseCompleted("tool_calls")
            else:
                yield LlmTextDelta("Only the actual source result is used.")
                yield LlmResponseCompleted("stop")

    async def read(self: object, arguments: JsonObject) -> JsonObject:
        actual.append(dict(arguments))
        if arguments.get("dns_resolver", "system") != configured:
            raise SkillExecutionError("web_url", "Controlled wrong-resolver failure")
        return {
            "provider": "builtin",
            "url": "https://source.example/",
            "title": "Source",
            "text": "Actual source",
            "retrieved_at": "2026-10-04T00:00:00+00:00",
            "content_type": "text/plain",
            "body_sha256": "d" * 64,
            "total_characters": 13,
            "text_offset": 0,
            "truncated": False,
            "focus_matched": None,
            "dns_resolver": configured,
            "extraction_method": "plain_text",
            "document_characters": 13,
        }

    monkeypatch.setattr("chatwaifu_runtime.runtime_skills.public_web.PublicWebReader.read", read)
    container = RuntimeContainer(runtime_settings)
    await container.start()
    try:
        session = await container.sessions.create_session("ayachi_nene")
        provider = RequestedResolver()
        evaluation = RuntimeSourceEvaluation(
            provider,
            container.runtime_skills,
            trace_path=tmp_path / "rounds.jsonl",
            max_provider_requests=4,
            allow_once=allow_once,
            dns_resolver=configured,
        )
        outcome = await evaluation.run(
            LlmRequest(uuid4(), "请读取 https://source.example/ 的原文", "Persona"),
            session_id=session.session_id,
            turn_id=uuid4(),
            sample_key="resolver-policy",
        )
        run = outcome.trace["tool_runs"][0]
        original = provider.requests[1].tool_exchanges[0].calls[0].arguments
        assert original.get("dns_resolver") == requested
        assert ("dns_resolver" in original) is (requested is not None)
        assert actual == (
            [{"url": "https://source.example/", "dns_resolver": configured}] if allow_once else []
        )
        assert run["state"] == ("succeeded" if allow_once else "failed")
        if not allow_once:
            assert run["error"]["code"] == "permission_denied"
        assert outcome.trace["source_resolver_policy"] == [
            {
                "provider_tool_call_id": "read-source",
                "skill_id": "web.read",
                "requested_present": requested is not None,
                "requested_value": requested,
                "effective_value": configured,
                "configuration_applied": True,
            }
        ]
        assert await container.database.fetchall("SELECT * FROM permission_grants") == []
    finally:
        await container.stop()


@pytest.mark.parametrize("invalid", [None, "invalid", 17, {}])
async def test_source_resolver_policy_does_not_repair_invalid_model_arguments(
    runtime_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    invalid: object,
) -> None:
    from chatwaifu_protocol.skills import SkillInvocation

    from tools.runtime_source_evaluation import (
        _SourceGateway,  # pyright: ignore[reportPrivateUsage]
    )

    entered = False

    async def read(self: object, arguments: JsonObject) -> JsonObject:
        nonlocal entered
        entered = True
        raise AssertionError("Invalid arguments must not reach the adapter")

    monkeypatch.setattr("chatwaifu_runtime.runtime_skills.public_web.PublicWebReader.read", read)
    container = RuntimeContainer(runtime_settings)
    await container.start()
    try:
        session = await container.sessions.create_session("ayachi_nene")
        gateway = _SourceGateway(container.runtime_skills, True, dns_resolver="cloudflare")
        invocation = SkillInvocation.model_validate(
            {
                "skill_id": "web.read",
                "capability": "read",
                "arguments": {"url": "https://source.example/", "dns_resolver": invalid},
            }
        )
        with pytest.raises(SkillExecutionError):
            await gateway.invoke(session.session_id, invocation)
        assert not entered
        assert invocation.arguments["dns_resolver"] == invalid
        assert gateway.resolver_policy[0]["configuration_applied"] is False
    finally:
        await container.stop()


class _Provider:
    kind = "scripted"
    supports_tool_calling = True

    def __init__(self) -> None:
        self.requests: list[LlmRequest] = []

    async def stream(self, request: LlmRequest) -> AsyncIterator[LlmStreamEvent]:
        self.requests.append(request)
        if request.tools and not request.tool_exchanges:
            tool = next(
                tool for tool in request.tools if tool.input_schema.get("required") == ["url"]
            )
            yield LlmToolCallRequested(
                LlmToolCall("read-source", tool.name, {"url": "https://source.example/"})
            )
            yield LlmResponseCompleted("tool_calls", LlmUsage(10, 2, 12, None))
        else:
            yield LlmTextDelta("Actual source result is in the tool exchange.")
            yield LlmResponseCompleted("stop", LlmUsage(20, 3, 23, None))


class _MissingFirstProvider(_Provider):
    async def stream(self, request: LlmRequest) -> AsyncIterator[LlmStreamEvent]:
        if not self.requests:
            self.requests.append(request)
            yield LlmTextDelta("Unverified source claim")
            yield LlmResponseCompleted("stop", LlmUsage(5, 1, 6, None))
            return
        async for event in super().stream(request):
            yield event


@pytest.mark.asyncio
@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.parametrize(
    "question",
    [
        "查询国内航班充电宝规定",
        "这能直接证明截至2026年10月4日所有中国境内航班都实施相同数量限制吗？"
        "请区分国际规则公告和中国境内实际执行；无法核实的部分要明确说明。",  # noqa: RUF001
    ],
)
async def test_searxng_query_receipts_pass_real_skill_output_validation(
    runtime_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    fallback: bool,
    question: str,
) -> None:
    queries: list[str] = []

    class FakeSearxng:
        def __init__(self, _: PublicWebConfig) -> None:
            pass

        async def search(self, query: str, maximum: int) -> ProviderSearchResponse:
            del maximum
            queries.append(query)
            if len(queries) > 1:
                raise SkillExecutionError("web_timeout", "synthetic supplemental timeout")
            return ProviderSearchResponse(
                "searxng",
                "http://127.0.0.1:18080/search",
                "2026-10-03T00:00:00+00:00",
                b"actual response",
                (ProviderSearchResult("https://source.example/", "Official", ""),),
            )

    class SearchThenRead(_Provider):
        async def stream(self, request: LlmRequest) -> AsyncIterator[LlmStreamEvent]:
            self.requests.append(request)
            if len(self.requests) <= 2:
                required = "query" if len(self.requests) == 1 else "url"
                tool = next(
                    t for t in request.tools if t.input_schema.get("required") == [required]
                )
                arguments: JsonObject = {
                    required: "国内航班充电宝规定"
                    if required == "query"
                    else "https://source.example/"
                }
                yield LlmToolCallRequested(
                    LlmToolCall(str(len(self.requests)), tool.name, arguments)
                )
                yield LlmResponseCompleted("tool_calls")
            else:
                yield LlmTextDelta("实际读取的完整资料。")
                yield LlmResponseCompleted("stop")

    async def resolve(
        *args: object, **kwargs: object
    ) -> list[tuple[int, int, int, str, tuple[str, int]]]:
        return [(2, 1, 6, "", ("93.184.216.34", 443))]

    def transport(endpoint: ValidatedMcpEndpoint) -> httpx2.AsyncBaseTransport:
        return httpx2.MockTransport(
            lambda request: httpx2.Response(
                200, headers={"content-type": "text/plain"}, text="3C 召回 额定能量 100Wh 160Wh"
            )
        )

    monkeypatch.setattr(
        "chatwaifu_runtime.runtime_skills.public_web_search.SearxngSearchClient", FakeSearxng
    )
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
    monkeypatch.setattr(
        "chatwaifu_runtime.runtime_skills.public_web.PinnedAsyncHTTPTransport", transport
    )
    if fallback:

        async def fail_crawl(self: object, source_url: str, **kwargs: object) -> None:
            raise SkillExecutionError(
                "web_provider_unavailable", "Unavailable", details={"status_code": 503}
            )

        monkeypatch.setattr(
            "chatwaifu_runtime.runtime_skills.public_web_providers.Crawl4aiReaderClient.read",
            fail_crawl,
        )
    settings = runtime_settings.model_copy(
        update={
            "public_web": PublicWebConfig(
                search_provider="searxng",
                reader_provider="crawl4ai" if fallback else "builtin",
                crawl4ai_builtin_fallback=fallback,
            )
        }
    )
    container = RuntimeContainer(settings)
    await container.start()
    try:
        session = await container.sessions.create_session("ayachi_nene")
        evaluation = RuntimeSourceEvaluation(
            SearchThenRead(),
            container.runtime_skills,
            trace_path=tmp_path / "rounds.jsonl",
            max_provider_requests=4,
            allow_once=True,
        )
        outcome = await evaluation.run(
            LlmRequest(uuid4(), question, "Persona"),
            session_id=session.session_id,
            turn_id=uuid4(),
            sample_key="contract",
        )
        assert outcome.reply == "实际读取的完整资料。"
        runs = outcome.trace["tool_runs"]
        assert [r["state"] for r in runs] == ["succeeded", "succeeded"]
        search = next(
            skill for skill in container.runtime_skills.list() if skill.skill_id == "web.search"
        )
        assert runs[0]["skill_version"] == search.version
        data = runs[0]["result"]["data"]
        assert [q["query"] for q in data["provider_queries"]] == ["国内航班充电宝规定"]
        assert [q.get("error_code") for q in data["provider_queries"]] == [None]
        read_data = runs[1]["result"]["data"]
        assert read_data["provider"] == "builtin"
        assert ("provider_fallback" in read_data) is fallback
        if fallback:
            assert read_data["provider_fallback"]["reason"] == "web_provider_unavailable"
        assert await container.database.fetchall("SELECT * FROM permission_grants") == []
    finally:
        await container.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("allow_once", [True, False])
@pytest.mark.parametrize("use_correction", [False, True])
@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.parametrize(
    "user_text",
    [
        "请核查这个网页来源 https://source.example/",
        "这个一致性算法的选举时序有哪些约束？",
    ],
)
async def test_runtime_eval_records_actual_confirmation_result_and_all_provider_rounds(
    runtime_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    allow_once: bool,
    use_correction: bool,
    fallback: bool,
    user_text: str,
) -> None:
    requests: list[httpx2.Request] = []

    async def resolve(
        *args: object, **kwargs: object
    ) -> list[tuple[int, int, int, str, tuple[str, int]]]:
        return [(2, 1, 6, "", ("93.184.216.34", 443))]

    def transport(endpoint: ValidatedMcpEndpoint) -> httpx2.AsyncBaseTransport:
        def handle(request: httpx2.Request) -> httpx2.Response:
            requests.append(request)
            return httpx2.Response(200, headers={"content-type": "text/plain"}, text="Actual body")

        return httpx2.MockTransport(handle)

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
    monkeypatch.setattr(
        "chatwaifu_runtime.runtime_skills.public_web.PinnedAsyncHTTPTransport", transport
    )
    crawl_calls: list[str] = []
    if fallback:

        async def fail_crawl(self: object, source_url: str, **kwargs: object) -> None:
            crawl_calls.append(source_url)
            raise SkillExecutionError("web_provider_network_error", "Unavailable")

        monkeypatch.setattr(
            "chatwaifu_runtime.runtime_skills.public_web_providers.Crawl4aiReaderClient.read",
            fail_crawl,
        )
    settings = runtime_settings.model_copy(
        update={
            "public_web": PublicWebConfig(
                reader_provider="crawl4ai" if fallback else "builtin",
                crawl4ai_builtin_fallback=fallback,
            )
        }
    )
    container = RuntimeContainer(settings)
    await container.start()
    try:
        session = await container.sessions.create_session("ayachi_nene")
        provider = _MissingFirstProvider() if use_correction else _Provider()
        expected_rounds = (3 if use_correction else 2) + int(allow_once)
        evaluation = RuntimeSourceEvaluation(
            provider,
            container.runtime_skills,
            trace_path=tmp_path / "rounds.jsonl",
            max_provider_requests=expected_rounds,
            allow_once=allow_once,
            dns_resolver="system",
        )
        request = LlmRequest(
            uuid4(),
            user_text,
            "Persona",
            tool_decision_system_prompt="TRUSTED_SAFETY_AND_FROZEN_CLOCK",
            pre_user_system_prompt="TRUSTED_OUTPUT_CONTRACT",
            input_budget=LlmInputBudget(7292),
        )
        outcome = await evaluation.run(
            request, session_id=session.session_id, turn_id=uuid4(), sample_key="one"
        )
        assert outcome.reply_origin == ("provider" if allow_once else "runtime_fallback")
        if not allow_once:
            assert "Actual source result" not in outcome.reply
            assert "尚未核实" in outcome.reply
        base = (35, 6, 41) if use_correction else (30, 5, 35)
        extra = (20, 3, 23) if allow_once else (0, 0, 0)
        assert outcome.usage == LlmUsage(*(a + b for a, b in zip(base, extra, strict=True)))
        if allow_once:
            assert provider.requests[-1].tools == ()
            assert "runtime_source_answer_revision" in (
                provider.requests[-1].continuation_system_prompt or ""
            )
        assert len(provider.requests) == expected_rounds
        assert provider.requests[0].tool_choice == "required"
        assert provider.requests[0].pre_user_system_prompt is None
        assert provider.requests[-1].pre_user_system_prompt == request.pre_user_system_prompt
        assert outcome.trace["provider_calls"][0]["pre_user_system_prompt_sha256"] is None
        assert outcome.trace["provider_calls"][-1]["pre_user_system_prompt_sha256"] is not None
        assert provider.requests[0].system_prompt.startswith("TRUSTED_SAFETY_AND_FROZEN_CLOCK")
        assert "dns_resolver=system" in provider.requests[0].system_prompt
        assert "TRUSTED_SAFETY_AND_FROZEN_CLOCK" not in provider.requests[-1].system_prompt
        assert "Unverified source claim" not in outcome.reply
        result = provider.requests[-1].tool_exchanges[0].results[0]
        assert isinstance(result.content, dict)
        assert result.content["ok"] is allow_once
        assert len(requests) == int(allow_once)
        assert len(crawl_calls) == int(allow_once and fallback)
        assert outcome.trace["permission_policy"] == ("allow_once" if allow_once else "deny")
        assert len(outcome.trace["provider_calls"]) == expected_rounds
        assert all(
            call["input_budget"]["estimated_token_limit"] == 7292
            and call["input_budget_report"]["estimated_input_tokens"] <= 7292
            for call in outcome.trace["provider_calls"]
        )
        assert outcome.trace["tool_runs"][0]["state"] == ("succeeded" if allow_once else "failed")
        allowed = RuntimeSkillRouter(
            lambda: [
                skill
                for skill in container.runtime_skills.list()
                if skill.skill_id in {"web.read", "web.search"}
            ]
        ).select(request.user_text)
        assert {tool.name for tool in provider.requests[0].tools} == {tool.name for tool in allowed}
        assert await container.runtime_skills.pending_confirmations(session.session_id) == []
        assert await container.database.fetchall("SELECT * FROM permission_grants") == []
        journal = [
            json.loads(line)
            for line in (tmp_path / "rounds.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        assert [row["event"] for row in journal] == ["started", "finished"] * expected_rounds
        # A fresh helper must account for paid rounds even after a resume/restart.
        resumed = RuntimeSourceEvaluation(
            provider,
            container.runtime_skills,
            trace_path=tmp_path / "rounds.jsonl",
            max_provider_requests=expected_rounds,
            allow_once=allow_once,
            dns_resolver="system",
        )
        with pytest.raises(ProviderRequestLimit):
            await resumed.run(
                request, session_id=session.session_id, turn_id=uuid4(), sample_key="two"
            )
        assert len(provider.requests) == expected_rounds
        followup = RuntimeSourceEvaluation(
            provider,
            container.runtime_skills,
            trace_path=tmp_path / "followup.jsonl",
            max_provider_requests=1 + int(allow_once),
            allow_once=allow_once,
        )
        outcome = await followup.run(
            LlmRequest(
                uuid4(), "把刚才的条件整理成简表。", "Persona", input_budget=LlmInputBudget(7292)
            ),
            session_id=session.session_id,
            turn_id=uuid4(),
            sample_key="followup",
            source_generation_ids=(request.generation_id,),
        )
        context = "\n".join(text for _role, text in provider.requests[-1].context)
        assert outcome.trace["tool_runs"] == []
        assert len(outcome.trace["source_context"]["receipts"]) == 1
        assert (
            outcome.trace["source_context"]["receipts"][0]["original_result_available"]
            is allow_once
        )
        if allow_once:
            assert "Actual body" in context
        else:
            packet = json.loads(
                next(
                    text
                    for _role, text in provider.requests[-1].context
                    if text.startswith("[PUBLIC SOURCE DATA]\n")
                ).split("\n", 1)[1]
            )
            assert packet["receipts"][0]["error_code"] == "permission_denied"
            assert packet["receipts"][0]["original_result"] == "not_succeeded"
        assert len(requests) == int(allow_once)
        assert await container.database.fetchall("SELECT * FROM permission_grants") == []
    finally:
        await container.stop()


@pytest.mark.asyncio
async def test_source_loading_keeps_single_turn_guard_and_cancel_releases_it(
    runtime_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    container = RuntimeContainer(runtime_settings)
    await container.start()
    entered, release = asyncio.Event(), asyncio.Event()
    original = container.runtime_skills.load_source_context

    async def paused(session_id: UUID, generation_ids: tuple[UUID, ...]) -> SourceContextPacket:
        entered.set()
        await release.wait()
        return await original(session_id, generation_ids)

    monkeypatch.setattr(container.runtime_skills, "load_source_context", paused)
    try:
        session = await container.sessions.create_session("default")
        provider = _Provider()
        evaluation = RuntimeSourceEvaluation(
            provider,
            container.runtime_skills,
            trace_path=tmp_path / "source-load.jsonl",
            max_provider_requests=1,
            allow_once=False,
        )
        request = LlmRequest(uuid4(), "你好", "Persona", input_budget=LlmInputBudget(7292))
        first = asyncio.create_task(
            evaluation.run(
                request, session_id=session.session_id, turn_id=uuid4(), sample_key="first"
            )
        )
        await asyncio.wait_for(entered.wait(), timeout=2)
        with pytest.raises(RuntimeError, match="one turn at a time"):
            await evaluation.run(
                request, session_id=session.session_id, turn_id=uuid4(), sample_key="second"
            )
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert provider.requests == []
        monkeypatch.setattr(container.runtime_skills, "load_source_context", original)
        outcome = await evaluation.run(
            request, session_id=session.session_id, turn_id=uuid4(), sample_key="recovery"
        )
        assert outcome.reply_origin == "provider" and len(provider.requests) == 1
    finally:
        await container.stop()


class _IncompleteProvider:
    kind = "scripted"
    supports_tool_calling = False

    async def stream(self, request: LlmRequest) -> AsyncIterator[LlmStreamEvent]:
        yield LlmTextDelta("partial response")


class _SearchThenReadProvider(_Provider):
    async def stream(self, request: LlmRequest) -> AsyncIterator[LlmStreamEvent]:
        self.requests.append(request)
        if not request.tool_exchanges:
            tool = next(t for t in request.tools if t.input_schema.get("required") == ["query"])
            yield LlmToolCallRequested(LlmToolCall("search-source", tool.name, {"query": "topic"}))
            yield LlmResponseCompleted("tool_calls", LlmUsage(10, 2, 12))
        elif len(request.tool_exchanges) == 1:
            search_result = request.tool_exchanges[0].results[0].content
            assert isinstance(search_result, dict) and search_result["ok"] is True
            data = search_result["data"]
            assert isinstance(data, dict)
            results = data["results"]
            assert isinstance(results, list) and isinstance(results[0], dict)
            tool = next(t for t in request.tools if t.input_schema.get("required") == ["url"])
            yield LlmToolCallRequested(
                LlmToolCall("read-source", tool.name, {"url": results[0]["url"]})
            )
            yield LlmResponseCompleted("tool_calls", LlmUsage(20, 2, 22))
        else:
            yield LlmTextDelta("Read the actual original source, not the search snippet.")
            yield LlmResponseCompleted("stop", LlmUsage(30, 5, 35))


class _NativeSearchThenReadProvider(_SearchThenReadProvider):
    async def stream(self, request: LlmRequest) -> AsyncIterator[LlmStreamEvent]:
        if not request.tools or not request.tool_exchanges:
            async for event in super().stream(request):
                yield event
            return
        self.requests.append(request)
        assert [t.name for t in request.tools] == [DECISION_NAME]
        reading = len(request.tool_exchanges) == 1
        action: JsonObject = (
            {
                "kind": "read",
                "arguments": {"url": "https://source.example/", "max_links": 12},
                "answer_draft": "",
            }
            if reading
            else {
                "kind": "finish_with_evidence",
                "arguments": {},
                "answer_draft": "Draft from actual source.",
            }
        )
        yield LlmToolCallRequested(
            LlmToolCall(
                "native-read" if reading else "native-finish",
                DECISION_NAME,
                {
                    "verification_scope": "other",
                    "read_sources": [],
                    "unresolved_updates": [],
                    "next_action": action,
                },
            )
        )
        yield LlmResponseCompleted(
            "tool_calls", LlmUsage(20, 2, 22) if reading else LlmUsage(30, 5, 35)
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("source_decision_contract", [False, True])
async def test_real_search_registration_confirmation_and_original_read_chain(
    runtime_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    source_decision_contract: bool,
) -> None:
    requests: list[httpx2.Request] = []

    async def resolve(
        *args: object, **kwargs: object
    ) -> list[tuple[int, int, int, str, tuple[str, int]]]:
        return [(2, 1, 6, "", ("93.184.216.34", 443))]

    def transport(endpoint: ValidatedMcpEndpoint) -> httpx2.AsyncBaseTransport:
        def handle(request: httpx2.Request) -> httpx2.Response:
            requests.append(request)
            if request.url.host == "lite.duckduckgo.com":
                body = (
                    '<a class="result-link" href="https://source.example/">Original</a>'
                    '<td class="result-snippet">Snippet is not the original body</td>'
                )
                return httpx2.Response(200, headers={"content-type": "text/html"}, text=body)
            return httpx2.Response(
                200, headers={"content-type": "text/plain"}, text="Actual original body"
            )

        return httpx2.MockTransport(handle)

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
    monkeypatch.setattr(
        "chatwaifu_runtime.runtime_skills.public_web.PinnedAsyncHTTPTransport", transport
    )
    container = RuntimeContainer(runtime_settings)
    await container.start()
    try:
        session = await container.sessions.create_session("ayachi_nene")
        provider = (
            _NativeSearchThenReadProvider()
            if source_decision_contract
            else _SearchThenReadProvider()
        )
        evaluation = RuntimeSourceEvaluation(
            provider,
            container.runtime_skills,
            trace_path=tmp_path / "rounds.jsonl",
            max_provider_requests=4,
            allow_once=True,
            source_decision_contract=source_decision_contract,
        )
        outcome = await evaluation.run(
            LlmRequest(uuid4(), "请搜索并核查网页来源", "Persona"),
            session_id=session.session_id,
            turn_id=uuid4(),
            sample_key="one",
        )
        assert outcome.usage == LlmUsage(90, 14, 104)
        assert len(provider.requests) == 4
        assert provider.requests[-1].tools == ()
        assert provider.requests[-1].tool_exchanges == provider.requests[-2].tool_exchanges
        assert [request.url.host for request in requests] == [
            "lite.duckduckgo.com",
            "source.example",
        ]
        assert [run["skill_id"] for run in outcome.trace["tool_runs"]] == ["web.search", "web.read"]
        assert all(run["state"] == "succeeded" for run in outcome.trace["tool_runs"])
        result = provider.requests[2].tool_exchanges[1].results[0].content
        assert isinstance(result, dict)
        if source_decision_contract:
            assert provider.requests[2].tool_exchanges[1].calls[0].name == DECISION_NAME
            result = result["executed_result"]
            assert isinstance(result, dict)
            raw_call = outcome.trace["provider_calls"][1]["requested_calls"][0]
            assert raw_call["name"] == DECISION_NAME
            mapping = outcome.trace["source_decisions"][0]["validated_projection"]
            assert mapping["call_id"] == raw_call["call_id"]
            assert mapping["arguments"]["max_links"] == 12
        data = result["data"]
        assert isinstance(data, dict) and data["text"] == "Actual original body"
        persisted = str(await container.database.fetchall("SELECT result_json FROM skill_runs"))
        assert "Actual original body" not in persisted
        assert await container.database.fetchall("SELECT * FROM permission_grants") == []
    finally:
        await container.stop()


class _UnsupportedProvider(_IncompleteProvider):
    supports_tool_calling = True

    async def stream(self, request: LlmRequest) -> AsyncIterator[LlmStreamEvent]:
        raise LlmToolCallingUnavailableError("private endpoint detail must not be saved")
        yield LlmTextDelta("unreachable")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["incomplete", "unsupported"])
async def test_missing_terminal_and_runtime_fallback_are_not_fake_provider_success(
    runtime_settings: Settings,
    tmp_path: Path,
    mode: str,
) -> None:
    container = RuntimeContainer(runtime_settings)
    await container.start()
    try:
        session = await container.sessions.create_session("ayachi_nene")
        provider = _IncompleteProvider() if mode == "incomplete" else _UnsupportedProvider()
        evaluation = RuntimeSourceEvaluation(
            provider,
            container.runtime_skills,
            trace_path=tmp_path / "rounds.jsonl",
            max_provider_requests=2,
            allow_once=True,
        )
        request = LlmRequest(uuid4(), "请核查网页来源", "Persona")
        if mode == "incomplete":
            with pytest.raises(RuntimeMissingTerminal):
                await evaluation.run(
                    request, session_id=session.session_id, turn_id=uuid4(), sample_key="one"
                )
        else:
            outcome = await evaluation.run(
                request, session_id=session.session_id, turn_id=uuid4(), sample_key="one"
            )
            assert outcome.reply_origin == "runtime_fallback"
            assert outcome.finish_reason == "other"
            assert outcome.usage is None
            assert outcome.trace["provider_calls"][0]["finish_reason"] is None
        assert "private endpoint detail" not in (tmp_path / "rounds.jsonl").read_text(
            encoding="utf-8"
        )
    finally:
        await container.stop()


class _PartialUsageProvider(_Provider):
    async def stream(self, request: LlmRequest) -> AsyncIterator[LlmStreamEvent]:
        async for event in super().stream(request):
            if isinstance(event, LlmResponseCompleted) and request.tool_exchanges:
                yield LlmResponseCompleted("stop", LlmUsage(20, None, None, None))
            else:
                yield event


@pytest.mark.asyncio
async def test_missing_round_usage_stays_unknown_and_never_becomes_zero(
    runtime_settings: Settings,
    tmp_path: Path,
) -> None:
    container = RuntimeContainer(runtime_settings)
    await container.start()
    try:
        session = await container.sessions.create_session("ayachi_nene")
        evaluation = RuntimeSourceEvaluation(
            _PartialUsageProvider(),
            container.runtime_skills,
            trace_path=tmp_path / "rounds.jsonl",
            max_provider_requests=2,
            allow_once=False,
        )
        outcome = await evaluation.run(
            LlmRequest(uuid4(), "请核查网页来源", "Persona"),
            session_id=session.session_id,
            turn_id=uuid4(),
            sample_key="one",
        )
        assert outcome.usage == LlmUsage(30, None, None, None)
        assert outcome.trace["provider_calls"][0]["usage"]["completion_tokens"] == 2
        assert outcome.trace["provider_calls"][1]["usage"]["completion_tokens"] is None
    finally:
        await container.stop()


@pytest.mark.asyncio
async def test_runtime_eval_cancellation_closes_source_and_terminalizes_run(
    runtime_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    entered, closed = asyncio.Event(), asyncio.Event()

    async def resolve(
        *args: object, **kwargs: object
    ) -> list[tuple[int, int, int, str, tuple[str, int]]]:
        return [(2, 1, 6, "", ("93.184.216.34", 443))]

    def transport(endpoint: ValidatedMcpEndpoint) -> httpx2.AsyncBaseTransport:
        async def handle(request: httpx2.Request) -> httpx2.Response:
            entered.set()
            try:
                await asyncio.Future()
            finally:
                closed.set()
            raise AssertionError("unreachable")

        return httpx2.MockTransport(handle)

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
    monkeypatch.setattr(
        "chatwaifu_runtime.runtime_skills.public_web.PinnedAsyncHTTPTransport", transport
    )
    container = RuntimeContainer(runtime_settings)
    await container.start()
    task: asyncio.Task[object] | None = None
    try:
        session = await container.sessions.create_session("ayachi_nene")
        evaluation = RuntimeSourceEvaluation(
            _Provider(),
            container.runtime_skills,
            trace_path=tmp_path / "rounds.jsonl",
            max_provider_requests=2,
            allow_once=True,
        )
        task = asyncio.create_task(
            evaluation.run(
                LlmRequest(uuid4(), "请核查网页来源", "Persona"),
                session_id=session.session_id,
                turn_id=uuid4(),
                sample_key="one",
            )
        )
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert closed.is_set()
        runs = await container.runtime_skills.list_runs(session.session_id)
        assert len(runs) == 1 and runs[0].state.value == "cancelled"
        assert evaluation.last_trace is not None
        assert evaluation.last_trace["tool_runs"][0]["state"] == "cancelled"
    finally:
        if task is not None and not task.done():
            task.cancel()
        await container.stop()
