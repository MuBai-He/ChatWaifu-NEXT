"""Shared restrictions for crossing the owner archive boundary."""

from typing import Literal

from chatwaifu_runtime.knowledge.contracts import Contract, Record
from chatwaifu_runtime.memory.extractor import contains_sensitive_text


def restricted(record: Record) -> bool:
    # Inspect the whole source even when just one page or quote was requested.
    return (
        record.origin.get("sensitivity") == "sensitive"
        or contains_sensitive_text(record.title)
        or contains_sensitive_text(record.text)
        or contains_sensitive_text(record.sender_name)
    )


class SourceSummary(Contract):
    """Authorship of the evidence does not prove the subject of a claim."""

    authors: Literal["owner", "others", "mixed", "unknown"]
    count: int
    earliest: int | None
    latest: int | None
    cross_room: bool
    restricted: bool
    needs_review: bool


def summarize_sources(record: Record, parents: list[Record]) -> SourceSummary:
    expected = {(ref.record_id, ref.revision) for ref in record.source_refs}
    current = {(item.record_id, item.revision) for item in parents}
    incomplete = expected != current
    authors: Literal["owner", "others", "mixed", "unknown"] = "unknown"
    if parents and not incomplete:
        authors = (
            "owner"
            if all(item.sent_by_owner for item in parents)
            else "mixed"
            if any(item.sent_by_owner for item in parents)
            else "others"
        )
    times = [item.occurred_at for item in parents]
    cross_room = len({item.room_id for item in parents}) > 1
    held = incomplete or restricted(record) or any(restricted(item) for item in parents)
    return SourceSummary(
        authors=authors,
        count=len(expected),
        earliest=min(times, default=None),
        latest=max(times, default=None),
        cross_room=cross_room,
        restricted=held,
        needs_review=held
        or cross_room
        or authors != "owner"
        or record.origin.get("subject_policy") not in ("owner_statement", "owner_confirmed"),
    )
