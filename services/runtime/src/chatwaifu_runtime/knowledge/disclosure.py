"""Shared restrictions for crossing the owner archive boundary."""

from chatwaifu_runtime.knowledge.contracts import Record
from chatwaifu_runtime.memory.extractor import contains_sensitive_text


def restricted(record: Record) -> bool:
    # Inspect the whole source even when just one page or quote was requested.
    return (
        record.origin.get("sensitivity") == "sensitive"
        or contains_sensitive_text(record.title)
        or contains_sensitive_text(record.text)
        or contains_sensitive_text(record.sender_name)
    )
