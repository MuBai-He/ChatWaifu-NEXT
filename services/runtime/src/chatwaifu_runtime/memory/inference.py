"""Schema-validated LLM candidate extraction layered behind memory policy."""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Literal

from chatwaifu_protocol.base import PrivacyLevel
from chatwaifu_protocol.memory import MemoryRecord, MemoryRecordDraft
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from chatwaifu_runtime.memory.extractor import ExtractedMemoryCandidate, contains_sensitive_text
from chatwaifu_runtime.memory.policy import MemoryPolicy
from chatwaifu_runtime.providers.failures import model_failure_code
from chatwaifu_runtime.providers.model_config import ModelConfigurationService


class InvalidMemoryResponse(ValueError):
    """No facts is a valid result only with an explicit, valid memories array."""


def extraction_failure_code(error: BaseException) -> str:
    if isinstance(error, InvalidMemoryResponse):
        return "invalid_response"
    return model_failure_code(error)


class _InferredMemory(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal[
        "semantic.fact",
        "semantic.preference",
        "episodic.shared_event",
        "procedural.preference",
        "relationship.signal",
        "prospective.commitment",
    ]
    subject_id: str | None = "user"
    predicate: str | None = None
    value: object = None
    text: str = Field(min_length=1, max_length=2_000)
    confidence: float = Field(ge=0, le=1)
    importance: float = Field(ge=0, le=1)
    sensitivity: PrivacyLevel = PrivacyLevel.PRIVATE
    rationale: str = Field(min_length=1, max_length=500)


class _InferenceEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    memories: list[_InferredMemory] = Field(max_length=8)


class LlmMemoryCandidateExtractor:
    def __init__(self, models: ModelConfigurationService) -> None:
        self._models = models

    async def extract(
        self,
        text: str,
        *,
        namespace: str,
        observed_at: datetime,
        related: list[MemoryRecord],
        preceding_assistant_text: str | None = None,
    ) -> list[ExtractedMemoryCandidate]:
        config = self._models.get("memory_extraction")
        if (
            not config.enabled
            or config.provider == "disabled"
            or contains_sensitive_text(text)
            or (preceding_assistant_text and contains_sensitive_text(preceding_assistant_text))
        ):
            return []
        related_payload = [
            {
                "memory_id": str(item.memory_id),
                "kind": item.kind,
                "subject_id": item.subject_id,
                "predicate": item.predicate,
                "text": item.text,
            }
            for item in related[:12]
            if MemoryPolicy.allow_context(item)
        ]
        user_payload: dict[str, object] = {
            "new_user_text": text,
            "related_existing_memories": related_payload,
        }
        if preceding_assistant_text:
            user_payload["preceding_presented_assistant_text"] = preceding_assistant_text[:2000]
        response = await self._models.complete(
            "memory_extraction",
            system=(
                "Extract only durable user facts, preferences, commitments, interaction "
                "preferences, relationship signals, or shared events. Do not store greetings, "
                "temporary requests, secrets, passwords, or character canon. Return strict JSON "
                'with shape {"memories":[{kind,subject_id,predicate,value,text,confidence,'
                "importance,sensitivity,rationale}]}. Allowed kinds: semantic.fact, "
                "semantic.preference, episodic.shared_event, procedural.preference, "
                "relationship.signal, prospective.commitment. "
                "Keep each candidate about one speaker and one fact. Preserve first-person "
                "wording from the exact user clause for self facts; never merge another "
                "speaker's clause or relabel a named third party as the user. "
                "For mutual shared jokes, running jokes, callbacks, or secret code words "
                "between user and character: use kind episodic.shared_event, predicate "
                "shared_joke.<cue>, value "
                '{"cue": "<grounded phrase 2-80 chars>", "context": "<concise callback context>", '
                '"kind": "shared_joke"}, and text stating factually that the phrase or exchange '
                "became a shared joke (never claim fictional events actually happened). "
                "The preceding presented assistant text, when present, is evidence only for "
                "a shared-joke candidate; never extract other memories from assistant text. "
                "Use an empty list when nothing is durable. Never instruct deletion."
            ),
            user=json.dumps(user_payload, ensure_ascii=False),
        )
        try:
            parsed = _InferenceEnvelope.model_validate_json(_json_body(response))
        except ValueError:
            raise InvalidMemoryResponse("invalid memory response") from None
        candidates: list[ExtractedMemoryCandidate] = []
        for item in parsed.memories:
            try:
                draft = MemoryRecordDraft.model_validate(
                    {
                        "namespace": namespace,
                        "kind": item.kind,
                        "subject_id": item.subject_id,
                        "predicate": item.predicate,
                        "value": item.value,
                        "text": item.text,
                        "observed_at": observed_at,
                        "confidence": item.confidence,
                        "importance": item.importance,
                        "sensitivity": PrivacyLevel.SENSITIVE
                        if contains_sensitive_text(item.model_dump_json())
                        else item.sensitivity,
                    }
                )
            except ValidationError:
                raise InvalidMemoryResponse("invalid memory draft") from None
            candidates.append(
                ExtractedMemoryCandidate(
                    draft=draft,
                    explicit=False,
                    requires_review=True,
                    rationale=f"model-assisted extraction: {item.rationale}",
                )
            )
        return candidates


def _json_body(value: str) -> str:
    stripped = value.strip()
    if stripped.startswith("```"):
        stripped = re.sub(r"^```(?:json)?\s*", "", stripped, flags=re.IGNORECASE)
        stripped = re.sub(r"\s*```$", "", stripped)
    return stripped
