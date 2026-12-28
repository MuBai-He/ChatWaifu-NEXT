"""Runtime-persisted, role-scoped model configuration and provider routing."""

from __future__ import annotations

import hashlib
import json
import math
import os
import time
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, cast
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx2
from chatwaifu_protocol.character import ModelContextBudget, NonsecretModelRoute
from pydantic import BaseModel, ConfigDict, Field, model_validator

from chatwaifu_runtime.config.settings import Settings
from chatwaifu_runtime.embedding_vectors import parse_embedding_vector
from chatwaifu_runtime.persistence.database import Database
from chatwaifu_runtime.photo_memory.ports import (
    EmbeddingDescriptor,
    EmbeddingModality,
    PhotoEmbeddingInput,
)
from chatwaifu_runtime.providers.admission import ModelAdmission, check_model_send, work_class
from chatwaifu_runtime.providers.context_budget import resolve_context_budget
from chatwaifu_runtime.providers.contracts import (
    BehaviorDecisionProvider,
    LlmProvider,
    LlmRequest,
    LlmResponseCompleted,
    LlmStreamEvent,
    LlmTextDelta,
)
from chatwaifu_runtime.providers.demo_llm import DemoLlmProvider
from chatwaifu_runtime.providers.failures import (
    ModelInputTooLarge,
    ModelRouteFailure,
    RoutePause,
    extraction_error,
    model_failure_code,
)
from chatwaifu_runtime.providers.input_estimation import estimate_reference_input_tokens
from chatwaifu_runtime.providers.metering import ModelMeter, ModelTrace, UsageSink, model_scope
from chatwaifu_runtime.providers.openai_compatible import (
    OpenAiCompatibleLlmProvider,
    openai_compatible_endpoint,
    parse_reported_usage,
)
from chatwaifu_runtime.providers.typesafe import TypeSafeBehaviorProvider


class ExtractionRateLimited(ModelRouteFailure):
    """Only pass a bounded delay across the adapter boundary, never a provider response."""

    def __init__(self, retry_after: str) -> None:
        seconds = int(retry_after) if retry_after.isdecimal() and len(retry_after) <= 9 else 300
        super().__init__("http_429", min(3600, max(60, seconds)))


class UnsupportedEmbeddingModalityError(ValueError):
    """Raised when an embedding input requests an unsupported modality."""


type ModelRole = Literal[
    "chat", "behavior_decision", "memory_extraction", "memory_summary", "embedding"
]
type ModelProviderKind = Literal[
    "demo", "openai_compatible", "local_hash", "disabled", "inherit_chat", "typesafe"
]

MODEL_ROLES: tuple[ModelRole, ...] = (
    "chat",
    "behavior_decision",
    "memory_extraction",
    "memory_summary",
    "embedding",
)


class ModelRoleConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    role: ModelRole
    provider: ModelProviderKind
    model: str = Field(min_length=1, max_length=256)
    base_url: str = Field(default="", max_length=2048)
    timeout_seconds: float = Field(default=60, gt=0, le=600)
    context_window: int = Field(default=8192, ge=1024, le=2_000_000)
    budget: ModelContextBudget = Field(default_factory=ModelContextBudget)
    enabled: bool = True
    api_key_configured: bool = False
    updated_at: datetime

    @model_validator(mode="after")
    def validate_role_provider(self) -> ModelRoleConfig:
        if self.provider == "inherit_chat" and self.role != "behavior_decision":
            raise ValueError("inherit_chat is only valid for behavior_decision")
        if self.provider == "typesafe" and self.role != "behavior_decision":
            raise ValueError("typesafe is only valid for behavior_decision")
        if self.role == "behavior_decision":
            if not self.enabled or self.provider not in {
                "inherit_chat",
                "openai_compatible",
                "typesafe",
            }:
                raise ValueError(
                    "behavior_decision requires inherit_chat, openai_compatible or typesafe"
                )
            if self.timeout_seconds > 30:
                raise ValueError("behavior_decision timeout cannot exceed 30 seconds")
        if self.role != "embedding":
            resolve_context_budget(self.context_window, self.budget)
        if self.role == "embedding" and self.provider == "demo":
            raise ValueError("embedding role uses local_hash instead of demo")
        if self.role != "embedding" and self.provider == "local_hash":
            raise ValueError("local_hash is only valid for the embedding role")
        if self.provider in {"openai_compatible", "typesafe"} and not self.base_url:
            raise ValueError("remote provider requires base_url")
        if self.provider in {"openai_compatible", "typesafe"} and not self.base_url.startswith(
            ("http://", "https://")
        ):
            raise ValueError("remote base_url must use http or https")
        return self


class LocalModelSecretStore:
    """Write-only-through-HTTP local secret storage; never returned to the browser."""

    def __init__(self, path: Path) -> None:
        self._path = path

    def get(self, role: ModelRole) -> str | None:
        value = self._read().get(role)
        return value if isinstance(value, str) and value else None

    def set(self, role: ModelRole, value: str | None) -> None:
        secrets = self._read()
        if value:
            secrets[role] = value
        else:
            secrets.pop(role, None)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self._path.with_name(f".{self._path.name}.tmp")
        payload = json.dumps(secrets, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as secret_file:
                secret_file.write(payload)
                secret_file.flush()
                os.fsync(secret_file.fileno())
            os.replace(temporary, self._path)
            os.chmod(self._path, 0o600)
        finally:
            if temporary.exists():
                temporary.unlink()

    def _read(self) -> dict[str, str]:
        if not self._path.exists():
            return {}
        try:
            value: object = json.loads(self._path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {}
        if not isinstance(value, dict):
            return {}
        return {
            str(key): item
            for key, item in cast(dict[object, object], value).items()
            if isinstance(item, str)
        }


class ModelConfigurationService:
    def __init__(self, database: Database, settings: Settings) -> None:
        self._database = database
        self._settings = settings
        self.admission = ModelAdmission()
        self.usage_observer: UsageSink | None = None
        self._secrets = LocalModelSecretStore(settings.config_dir / "model-secrets.json")
        self._configs: dict[ModelRole, ModelRoleConfig] = {}
        self._extraction_pause: RoutePause | None = None
        self.chat = ConfigurableChatModel(self)

    async def start(self) -> None:
        now = datetime.now(UTC)
        defaults = self._defaults(now)
        async with self._database.transaction() as connection:
            for role, config in defaults.items():
                await connection.execute(
                    (
                        "\n                    INSERT OR IGNORE INTO model_role_configs(\n   "
                        "                     role, provider, model, base_url, "
                        "timeout_seconds,\n                        context_window, enabled, "
                        "updated_at, budget_json\n                    ) VALUES (?, ?, ?, ?, "
                        "?, ?, ?, ?, ?)\n                    "
                    ),
                    (
                        role,
                        config.provider,
                        config.model,
                        config.base_url,
                        config.timeout_seconds,
                        config.context_window,
                        int(config.enabled),
                        now.isoformat(),
                        config.budget.model_dump_json(),
                    ),
                )
        await self.reload()

    async def reload(self) -> None:
        rows = await self._database.fetchall(
            "\n            SELECT role, provider, model, base_url, timeout_seconds,\n    "
            "               context_window, enabled, updated_at, budget_json\n           "
            " FROM model_role_configs ORDER BY role\n            "
        )
        configs: dict[ModelRole, ModelRoleConfig] = {}
        for row in rows:
            role = cast(ModelRole, str(row["role"]))
            config = ModelRoleConfig.model_validate(
                {
                    "role": role,
                    "provider": str(row["provider"]),
                    "model": str(row["model"]),
                    "base_url": str(row["base_url"]),
                    "timeout_seconds": float(row["timeout_seconds"]),
                    "context_window": int(row["context_window"]),
                    "budget": json.loads(str(row["budget_json"])),
                    "enabled": bool(row["enabled"]),
                    "api_key_configured": self._secrets.get(role) is not None,
                    "updated_at": datetime.fromisoformat(str(row["updated_at"])),
                }
            )
            configs[config.role] = config
        # An embedding-only client can reload before any default roles are seeded.
        route = configs.get("memory_extraction")
        paused = (
            await self._database.fetchone(
                "SELECT reason,retry_at FROM model_route_pauses WHERE role=? AND route_revision=?",
                (route.role, route.updated_at.isoformat()),
            )
            if route
            else None
        )
        self._configs = configs
        self._extraction_pause = RoutePause(str(paused[0]), paused[1]) if paused else None

    def extraction_pause(self) -> RoutePause | None:
        pause = self._extraction_pause
        return pause if pause and pause.remaining else None

    async def note_extraction_output(self, route: ModelRoleConfig, batch: UUID, valid: bool) -> int:
        """One final verdict per batch. Neither an HTTP retry nor a replay counts twice."""
        if self._configs.get("memory_extraction") != route:
            return 0
        revision = route.updated_at.isoformat()
        if valid:
            await self._database.execute(
                "DELETE FROM model_invalid_batches WHERE role=? AND route_revision=?",
                (route.role, revision),
            )
            return 0
        now = int(time.time())
        async with self._database.transaction() as c:
            previous = await c.execute_fetchall(
                "SELECT batch_id FROM model_invalid_batches WHERE role=? "
                "AND route_revision=? AND failed_at>?",
                (route.role, revision, now - 300),
            )
            await c.execute(
                "INSERT OR REPLACE INTO model_invalid_batches "
                "SELECT role,updated_at,?,? FROM model_role_configs WHERE role=? AND updated_at=?",
                (str(batch), now, route.role, revision),
            )
        if any(row[0] != str(batch) for row in previous):
            await self._hold_extraction(route, ModelRouteFailure("invalid_output", 300))
            return 300
        return 0

    async def _check_extraction_route(self, route: ModelRoleConfig) -> None:
        """Also observe a pause or configuration change made by a sibling worker."""
        row = await self._database.fetchone(
            "SELECT p.reason,p.retry_at FROM model_role_configs m "
            "LEFT JOIN model_route_pauses p ON p.role=m.role AND p.route_revision=m.updated_at "
            "WHERE m.role=? AND m.updated_at=?",
            (route.role, route.updated_at.isoformat()),
        )
        if not row or self.get("memory_extraction") != route:
            raise ModelRouteFailure("route_paused", 60)
        if row[0]:
            pause = RoutePause(str(row[0]), row[1])
            if pause.remaining:
                self._extraction_pause = pause
                raise ModelRouteFailure("route_paused", pause.remaining)

    async def _hold_extraction(self, route: ModelRoleConfig, error: ModelRouteFailure) -> None:
        if self._configs.get("memory_extraction") != route:
            return
        until = math.ceil(time.time()) + error.retry_seconds if error.retry_seconds else None
        prior = self.extraction_pause()
        if prior and (prior.manual or (until and prior.retry_at and prior.retry_at >= until)):
            return
        self._extraction_pause = RoutePause(error.code, until)
        # A late failure must never overwrite a replacement route's hold. Share
        # the pause with the graph process without storing the URL or response.
        await self._database.execute(
            "INSERT INTO model_route_pauses (role,route_revision,reason,retry_at) "
            "SELECT role,updated_at,?,? FROM model_role_configs WHERE role=? AND updated_at=? "
            "ON CONFLICT(role) DO UPDATE SET route_revision=excluded.route_revision, "
            "reason=excluded.reason,retry_at=excluded.retry_at "
            "WHERE route_revision<>excluded.route_revision OR (retry_at IS NOT NULL "
            "AND (excluded.retry_at IS NULL OR excluded.retry_at>retry_at))",
            (error.code, until, route.role, route.updated_at.isoformat()),
        )

    @property
    def started(self) -> bool:
        return bool(self._configs)

    def get(self, role: ModelRole) -> ModelRoleConfig:
        return self._configs[role]

    def list(self) -> list[ModelRoleConfig]:
        return [self._configs[role] for role in MODEL_ROLES]

    async def update(
        self,
        config: ModelRoleConfig,
        *,
        api_key: str | None = None,
        clear_api_key: bool = False,
    ) -> ModelRoleConfig:
        # model_copy(update=...) can bypass validation in internal callers.
        config = ModelRoleConfig.model_validate(config.model_dump())
        now = datetime.now(UTC)
        async with self._database.transaction() as connection:
            await connection.execute(
                (
                    "\n                INSERT INTO model_role_configs(\n                    "
                    "role, provider, model, base_url, timeout_seconds,\n                    "
                    "context_window, enabled, updated_at, budget_json\n                ) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)\n                ON CONFLICT(role) "
                    "DO UPDATE SET\n                    provider = excluded.provider,\n      "
                    "              model = excluded.model,\n                    base_url = "
                    "excluded.base_url,\n                    timeout_seconds = "
                    "excluded.timeout_seconds,\n                    context_window = "
                    "excluded.context_window,\n                    budget_json = "
                    "excluded.budget_json,\n                    enabled = excluded.enabled,\n"
                    "                    updated_at = excluded.updated_at\n                "
                ),
                (
                    config.role,
                    config.provider,
                    config.model,
                    config.base_url.rstrip("/"),
                    config.timeout_seconds,
                    config.context_window,
                    int(config.enabled),
                    now.isoformat(),
                    config.budget.model_dump_json(),
                ),
            )
        if clear_api_key:
            self._secrets.set(config.role, None)
        elif api_key is not None and api_key.strip():
            self._secrets.set(config.role, api_key.strip())
        await self.reload()
        return self.get(config.role)

    async def complete(
        self,
        role: Literal["memory_extraction", "memory_summary"],
        system: str,
        user: str,
        *,
        config: ModelRoleConfig | None = None,
    ) -> str:
        effective = config if config is not None else self.get(role)
        if not self._background_enabled(effective):
            return ""
        if role == "memory_extraction" and (pause := self.extraction_pause()):
            raise ModelRouteFailure(pause.code, pause.remaining)
        async with ModelMeter(
            self.usage_observer, role, effective.model, synthetic=effective.provider == "demo"
        ) as meter:
            try:
                return await self._complete(role, system, user, config=effective, meter=meter)
            except ModelRouteFailure as failure:
                if role == "memory_extraction" and failure.code != "route_paused":
                    await self._hold_extraction(effective, failure)
                raise
            except (httpx2.TransportError, TimeoutError) as error:
                if role != "memory_extraction":
                    raise
                failure = ModelRouteFailure(model_failure_code(error), 60)
                await self._hold_extraction(effective, failure)
                raise failure from None

    async def _complete(
        self,
        role: Literal["memory_extraction", "memory_summary"],
        system: str,
        user: str,
        *,
        config: ModelRoleConfig | None = None,
        meter: ModelMeter | None = None,
    ) -> str:
        effective_config = config if config is not None else self.get(role)
        if not effective_config.enabled or effective_config.provider == "disabled":
            return ""
        if effective_config.provider == "demo":
            if role == "memory_extraction":
                return '{"memories": []}'
            compact = " ".join(user.split())
            return compact[-1200:]
        if effective_config.provider != "openai_compatible":
            raise RuntimeError(
                f"unsupported completion provider for {role}: {effective_config.provider}"
            )
        request = LlmRequest(
            generation_id=uuid4(),
            user_text=user,
            system_prompt=system,
            max_output_tokens=effective_config.budget.max_output_tokens,
        )
        input_limit = resolve_context_budget(
            effective_config.context_window, effective_config.budget
        ).input_tokens
        if estimate_reference_input_tokens(request) > input_limit:
            # No silent truncation of extraction evidence or summary source text.
            raise ModelInputTooLarge(
                f"{role} mandatory input exceeds its configured reference budget"
            )
        # Reasoning tokens and visible output share one completion budget on Luna.
        luna = (
            role == "memory_extraction"
            and effective_config.base_url.rstrip("/") == "https://api.openai.com/v1"
            and effective_config.model == "gpt-6-luna"
        )
        options: dict[str, object] = (
            {"reasoning_effort": "low", "store": False} if luna else {"temperature": 0}
        )
        if effective_config.budget.max_output_tokens is not None:
            options["max_completion_tokens" if luna else "max_tokens"] = (
                effective_config.budget.max_output_tokens
            )
        headers = {"Content-Type": "application/json"}
        if key := self._secrets.get(role):
            headers["Authorization"] = f"Bearer {key}"
        admitted_route = self.get(role)
        async with (
            self.admission.enter(
                effective_config.base_url + "/" + effective_config.model,
                "historical" if work_class.get() == "historical" else "background",
            ),
            httpx2.AsyncClient(timeout=effective_config.timeout_seconds) as client,
        ):
            if role == "memory_extraction":
                await self._check_extraction_route(admitted_route)
            await check_model_send()
            if role == "memory_extraction" and (
                self.extraction_pause() is not None or self.get(role) != admitted_route
            ):
                raise ModelRouteFailure("route_paused", 60)
            if meter is not None:
                meter.http_attempts += 1
            response = await client.post(
                openai_compatible_endpoint(effective_config.base_url, "chat/completions"),
                headers=headers,
                json={
                    "model": effective_config.model,
                    "messages": [
                        {"role": "system", "content": system},
                        {"role": "user", "content": user},
                    ],
                    "stream": False,
                    **options,
                },
            )
            if role == "memory_extraction":
                if self.get(role) != admitted_route:
                    raise ModelRouteFailure("route_paused", 60)
                if response.status_code >= 400:
                    raise extraction_error(response)
            response.raise_for_status()
            try:
                payload = cast(object, response.json())
            except ValueError:
                if role == "memory_extraction":
                    raise ModelRouteFailure("invalid_output", 300) from None
                raise
        if meter is not None and isinstance(payload, dict):
            usage = cast(dict[str, object], payload).get("usage")
            if isinstance(usage, dict):
                meter.usage = parse_reported_usage(cast(dict[str, object], usage))
        choices: list[object] = []
        if isinstance(payload, dict):
            raw_choices = cast(dict[str, object], payload).get("choices")
            if isinstance(raw_choices, list):
                choices = cast(list[object], raw_choices)

        def invalid_response(reason: str) -> RuntimeError:
            if role == "memory_extraction":
                return ModelRouteFailure("invalid_output", 300)
            return RuntimeError(f"{role} model returned {reason}")

        if not choices:
            raise invalid_response("no choices")
        first = choices[0]
        if not isinstance(first, dict):
            raise invalid_response("invalid choice")
        message = cast(dict[str, object], first).get("message")
        if not isinstance(message, dict):
            raise invalid_response("invalid message")
        content = cast(dict[str, object], message).get("content")
        if not isinstance(content, str):
            raise invalid_response("invalid content")
        return content

    def _background_enabled(self, config: ModelRoleConfig) -> bool:
        # The local inbox switch also fences background projections initiated by
        # chat, summaries, pictures and rebuilds, even with a saved remote route.
        return (
            config.enabled
            and config.provider != "disabled"
            and (
                not self._settings.knowledge.local_only or config.provider in {"local_hash", "demo"}
            )
        )

    def describe(self) -> EmbeddingDescriptor:
        config = self.get("embedding")
        if not self._background_enabled(config):
            return EmbeddingDescriptor(
                supported_modalities=frozenset(),
                vector_space_id="disabled",
                semantic_capability=False,
                enabled=False,
                opaque_fingerprint="disabled",
            )
        if config.provider == "local_hash":
            return EmbeddingDescriptor(
                supported_modalities=frozenset([EmbeddingModality.TEXT]),
                vector_space_id="local_hash:v1",
                semantic_capability=False,
                enabled=True,
                opaque_fingerprint=f"local_hash:{config.model}",
            )
        if config.provider == "openai_compatible":
            endpoint = openai_compatible_endpoint(config.base_url, "embeddings")
            raw = f"openai_compatible:{config.model}:{endpoint}"
            digest = hashlib.sha256(raw.encode()).hexdigest()[:16]
            return EmbeddingDescriptor(
                supported_modalities=frozenset([EmbeddingModality.TEXT]),
                vector_space_id=f"text-v1:{digest}",
                semantic_capability=True,
                enabled=True,
                opaque_fingerprint=f"oai_{digest}",
                route_revision=config.updated_at.isoformat(),
            )
        raw = f"{config.provider}:{config.model}"
        digest = hashlib.sha256(raw.encode()).hexdigest()[:16]
        return EmbeddingDescriptor(
            supported_modalities=frozenset([EmbeddingModality.TEXT]),
            vector_space_id=f"{config.provider}:{config.model}",
            semantic_capability=True,
            enabled=True,
            opaque_fingerprint=f"other_{digest}",
        )

    async def embed(self, inputs: Sequence[str | PhotoEmbeddingInput]) -> list[list[float]]:
        text_inputs: list[str] = []
        for inp in inputs:
            if isinstance(inp, PhotoEmbeddingInput):
                if inp.modality != EmbeddingModality.TEXT:
                    raise UnsupportedEmbeddingModalityError(
                        f"Unsupported embedding modality: {inp.modality}. "
                        "Current adapter only supports text."
                    )
                if inp.text is None:
                    raise ValueError("PhotoEmbeddingInput with modality TEXT must provide text")
                text_inputs.append(inp.text)
            else:
                text_inputs.append(inp)

        config = self.get("embedding")
        if not self._background_enabled(config):
            return []
        if config.provider == "local_hash":
            return [_hash_embedding(text) for text in text_inputs]
        if config.provider != "openai_compatible":
            raise RuntimeError(f"unsupported embedding provider: {config.provider}")
        if not text_inputs:
            return []
        async with self.admission.enter(config.base_url + "/" + config.model):
            if self.get("embedding") != config:
                raise RuntimeError("embedding_route_changed")
            async with ModelMeter(self.usage_observer, "embedding", config.model) as meter:
                vectors = await self._embed_remote(text_inputs, config, meter)
            if self.get("embedding") != config:
                raise RuntimeError("embedding_route_changed")
            return vectors

    async def _embed_remote(
        self, text_inputs: Sequence[str], config: ModelRoleConfig, meter: ModelMeter
    ) -> list[list[float]]:
        headers = {"Content-Type": "application/json"}
        if key := self._secrets.get("embedding"):
            headers["Authorization"] = f"Bearer {key}"
        async with httpx2.AsyncClient(timeout=config.timeout_seconds) as client:
            await check_model_send()
            meter.http_attempts += 1
            response = await client.post(
                openai_compatible_endpoint(config.base_url, "embeddings"),
                headers=headers,
                json={"model": config.model, "input": list(text_inputs)},
            )
            response.raise_for_status()
            payload = cast(object, response.json())
        if isinstance(payload, dict):
            usage = cast(dict[str, object], payload).get("usage")
            if isinstance(usage, dict):
                meter.usage = parse_reported_usage(cast(dict[str, object], usage))
        raw_data: list[object] = []
        if isinstance(payload, dict):
            value = cast(dict[str, object], payload).get("data")
            if isinstance(value, list):
                raw_data = cast(list[object], value)
        if len(raw_data) != len(text_inputs):
            raise RuntimeError(
                f"embedding provider returned invalid vector count: "
                f"expected {len(text_inputs)}, got {len(raw_data)}"
            )
        # Never infer input position from response order or coerce an index.
        parsed_vectors: dict[int, list[float]] = {}
        dimension: int | None = None
        for item in raw_data:
            if not isinstance(item, dict):
                raise RuntimeError("embedding provider returned invalid entry")
            entry = cast(dict[str, object], item)
            index = entry.get("index")
            if (
                type(index) is not int
                or not 0 <= index < len(text_inputs)
                or index in parsed_vectors
            ):
                raise RuntimeError("embedding provider returned invalid index")
            raw_vec = entry.get("embedding")
            if not isinstance(raw_vec, list):
                raise RuntimeError("embedding provider returned non-list vector")
            parsed = parse_embedding_vector(cast(list[object], raw_vec), dimension)
            if parsed is None:
                raise RuntimeError("embedding provider returned invalid vector or dimension")
            dimension = len(parsed)
            parsed_vectors[index] = parsed
        return [parsed_vectors[i] for i in range(len(text_inputs))]

    def embedding_fingerprint(self) -> str:
        return self.describe().opaque_fingerprint

    async def probe(self, role: ModelRole) -> dict[str, object]:
        with model_scope(ModelTrace(owner="", purpose="probe")):
            return await self._probe(role)

    async def _probe(self, role: ModelRole) -> dict[str, object]:
        if role == "behavior_decision":
            raise ValueError("behavior decisions must be probed through BehaviorDecisionService")
        if role == "embedding":
            vectors = await self.embed(["ChatWaifu model configuration probe"])
            if not vectors:
                return {"status": "disabled", "dimensions": 0}
            return {"status": "ok", "dimensions": len(vectors[0])}
        if role == "memory_extraction" or role == "memory_summary":
            result = await self.complete(
                role,
                "Return a compact valid response for a connectivity probe.",
                "probe",
            )
            return {"status": "ok" if result else "disabled", "characters": len(result)}
        provider = self.chat_provider()
        chunks: list[str] = []
        async for event in provider.stream(
            LlmRequest(
                generation_id=uuid4(),
                user_text="Reply with OK.",
                system_prompt="This is a connectivity probe.",
            )
        ):
            if not isinstance(event, LlmTextDelta):
                continue
            chunks.append(event.text)
            if sum(len(item) for item in chunks) >= 256:
                break
        return {"status": "ok", "characters": sum(len(item) for item in chunks)}

    def create_chat_provider(self, config: ModelRoleConfig) -> LlmProvider:
        if config.provider == "typesafe":
            raise ValueError("typesafe judgments require the native decision adapter")
        if config.provider == "inherit_chat":
            return self.chat_provider()
        if not config.enabled or config.provider in {"disabled", "local_hash"}:
            return DemoLlmProvider(self._settings.llm.demo_chunk_delay_ms)
        if config.provider == "demo":
            return DemoLlmProvider(self._settings.llm.demo_chunk_delay_ms)
        return _AdmittedProvider(
            self.admission,
            config.base_url + "/" + config.model,
            OpenAiCompatibleLlmProvider(
                base_url=config.base_url,
                model=config.model,
                api_key=lambda: self._secrets.get(config.role),
                timeout_seconds=config.timeout_seconds,
            ),
            role=config.role,
            model=config.model,
            sink=self.usage_observer,
        )

    def voice_ack_provider(self, chat: ModelRoleConfig) -> LlmProvider | None:
        """Use the selected chat gateway and credential for the short voice opening."""
        model = self._settings.home_assistant.voice_ack_model
        if model == "auto":
            model = "gemini-3.5-flash-lite" if chat.model == "gemini-4-hydrogen-xhigh" else None
        if (
            model in {None, "local"}
            or not chat.enabled
            or chat.provider != "openai_compatible"
            or model == chat.model
        ):
            return None
        return self.create_chat_provider(chat.model_copy(update={"model": model}))

    def chat_provider(self) -> LlmProvider:
        return self.create_chat_provider(self.get("chat"))

    def behavior_provider(self) -> LlmProvider:
        """Resolve each decision independently; only explicit inheritance uses chat."""
        config = self.get("behavior_decision")
        if config.provider == "inherit_chat":
            return self.chat_provider()
        return self.create_chat_provider(config)

    def native_behavior_provider(self) -> BehaviorDecisionProvider | None:
        config = self.get("behavior_decision")
        if config.provider != "typesafe":
            return None
        return TypeSafeBehaviorProvider(
            base_url=config.base_url,
            model=config.model,
            api_key=lambda: self._secrets.get("behavior_decision"),
            timeout_seconds=config.timeout_seconds,
            usage_observer=self.usage_observer,
        )

    def _defaults(self, now: datetime) -> dict[ModelRole, ModelRoleConfig]:
        llm = self._settings.llm
        chat_provider: ModelProviderKind = (
            "openai_compatible" if llm.provider == "openai_compatible" else "demo"
        )
        if llm.api_key and self._secrets.get("chat") is None:
            self._secrets.set("chat", llm.api_key.get_secret_value())
        return {
            "chat": ModelRoleConfig(
                role="chat",
                provider=chat_provider,
                model=llm.model,
                base_url=llm.base_url,
                api_key_configured=self._secrets.get("chat") is not None,
                timeout_seconds=llm.timeout_seconds,
                context_window=8192,
                updated_at=now,
            ),
            "behavior_decision": ModelRoleConfig(
                role="behavior_decision",
                provider="inherit_chat",
                model="inherit-chat",
                timeout_seconds=30,
                updated_at=now,
            ),
            "memory_extraction": ModelRoleConfig(
                role="memory_extraction",
                provider="demo",
                model="deterministic-memory-v1",
                base_url="",
                timeout_seconds=llm.timeout_seconds,
                context_window=8192,
                updated_at=now,
            ),
            "memory_summary": ModelRoleConfig(
                role="memory_summary",
                provider="demo",
                model="deterministic-summary-v1",
                base_url="",
                timeout_seconds=llm.timeout_seconds,
                context_window=8192,
                updated_at=now,
            ),
            "embedding": ModelRoleConfig(
                role="embedding",
                provider="local_hash",
                model="local-hash-64-v1",
                base_url="",
                timeout_seconds=30,
                context_window=8192,
                updated_at=now,
            ),
        }


class _AdmittedProvider:
    def __init__(
        self,
        admission: ModelAdmission,
        route: str,
        provider: OpenAiCompatibleLlmProvider,
        *,
        role: str,
        model: str,
        sink: UsageSink | None = None,
    ) -> None:
        self._admission, self._route, self._provider = admission, route, provider
        self._role, self._model, self._sink = role, model, sink

    @property
    def kind(self) -> str:
        return self._provider.kind

    @property
    def supports_tool_calling(self) -> bool:
        return self._provider.supports_tool_calling

    async def stream(self, request: LlmRequest) -> AsyncIterator[LlmStreamEvent]:
        async with (
            ModelMeter(self._sink, self._role, self._model) as meter,
            self._admission.enter(self._route),
        ):
            async for event in self._provider.stream(request, meter=meter):
                if isinstance(event, LlmResponseCompleted):
                    meter.usage = event.usage
                yield event


class ConfigurableChatModel:
    def __init__(self, configurations: ModelConfigurationService) -> None:
        self._configurations = configurations

    @property
    def kind(self) -> str:
        if not self._configurations.started:
            return "configurable"
        return self._configurations.get("chat").provider

    @property
    def supports_tool_calling(self) -> bool:
        if not self._configurations.started:
            return False
        return self._configurations.get("chat").provider == "openai_compatible"

    def stream(self, request: LlmRequest) -> AsyncIterator[LlmStreamEvent]:
        return self._configurations.chat_provider().stream(request)


def _hash_embedding(text: str, dimensions: int = 64) -> list[float]:
    vector = [0.0] * dimensions
    normalized = "".join(character.casefold() for character in text if not character.isspace())
    tokens = [normalized[index : index + 2] for index in range(max(1, len(normalized) - 1))]
    for token in tokens:
        digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
        slot = int.from_bytes(digest[:4], "big") % dimensions
        vector[slot] += -1.0 if digest[4] & 1 else 1.0
    norm = math.sqrt(sum(value * value for value in vector)) or 1.0
    return [value / norm for value in vector]


def extract_nonsecret_route(config: ModelRoleConfig) -> NonsecretModelRoute:
    endpoint_digest: str | None = None
    if config.base_url:
        split = urlsplit(config.base_url)
        if split.hostname:
            try:
                port = split.port
            except ValueError:
                port = None
            route_identity = (
                f"{split.scheme}://{split.hostname.lower()}:{port or ''}{split.path.rstrip('/')}"
            )
            endpoint_digest = hashlib.sha256(route_identity.encode("utf-8")).hexdigest()
    return NonsecretModelRoute(
        role=config.role,
        provider=config.provider,
        model=config.model,
        endpoint_digest=endpoint_digest,
        context_window=config.context_window,
        budget=config.budget,
    )
