"""Deterministic persistence and retrieval policy for memory proposals."""

from datetime import UTC, datetime
from enum import StrEnum

from chatwaifu_protocol.base import PrivacyLevel
from chatwaifu_protocol.memory import MemoryRecord

from chatwaifu_runtime.memory.extractor import ExtractedMemoryCandidate, contains_sensitive_text


class MemoryWriteDecision(StrEnum):
    COMMIT = "commit"
    REVIEW = "review"
    REJECT = "reject"


class MemoryPolicy:
    def decide_write(
        self, candidate: ExtractedMemoryCandidate, *, confirmed: bool = False
    ) -> MemoryWriteDecision:
        if candidate.draft.confidence < 0.75:
            return MemoryWriteDecision.REJECT
        if not candidate.draft.namespace.startswith(("character/", "user/", "skill/")):
            return MemoryWriteDecision.REJECT
        if candidate.draft.sensitivity is PrivacyLevel.SENSITIVE and not confirmed:
            return MemoryWriteDecision.REVIEW
        if candidate.requires_review and not confirmed:
            return MemoryWriteDecision.REVIEW
        trusted_shared_joke = (
            candidate.auto_commit
            and candidate.draft.kind == "episodic.shared_event"
            and candidate.draft.predicate is not None
            and candidate.draft.predicate.startswith("shared_joke.")
        )
        grounded_fact = (
            candidate.grounded
            and candidate.auto_commit
            and candidate.draft.kind in {"semantic.fact", "semantic.preference"}
            and candidate.draft.confidence >= 0.85
        )
        if candidate.explicit or trusted_shared_joke or grounded_fact or confirmed:
            return MemoryWriteDecision.COMMIT
        return MemoryWriteDecision.REVIEW

    @staticmethod
    def allow_retrieval(sensitivity: PrivacyLevel) -> bool:
        return sensitivity is not PrivacyLevel.SENSITIVE

    @classmethod
    def allow_context(cls, record: MemoryRecord) -> bool:
        now = datetime.now(UTC)
        return (
            record.state == "active"
            and cls.allow_retrieval(record.sensitivity)
            and (record.valid_from is None or record.valid_from <= now)
            and (record.valid_to is None or now < record.valid_to)
            and not contains_sensitive_text(record.text)
        )
