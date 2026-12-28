"""Select grounded, confirmed items for a bounded conversational context."""

import json
import re
import unicodedata

from chatwaifu_protocol.harness import EvidenceRef, KnowledgeExcerpt

from chatwaifu_runtime.knowledge.contracts import Record
from chatwaifu_runtime.memory.extractor import contains_sensitive_text

_TERMS = re.compile(r"[a-z0-9_]+|[\u3400-\u9fff]+")
_FILLER = frozenset("能否 一下 请问 之前 现在 以前 告诉 诉我 记得 还记 什么 是什 情况 我的".split())


def _text(value: str) -> str:
    return unicodedata.normalize("NFKC", value).casefold().strip()


def _terms(value: str) -> set[str]:
    words: set[str] = set()
    for term in _TERMS.findall(value):
        if term.isascii():
            words.add(term)
        else:
            words.update(term[i : i + 2] for i in range(len(term) - 1))
    return words - _FILLER


def rank_confirmed(query: str, rows: list[Record]) -> list[Record]:
    """Full-text matches are a shortlist, not evidence of topical relevance."""
    needle = _text(query)
    if not needle or contains_sensitive_text(needle):
        return []
    terms = _terms(needle)
    preferences = any(t in needle for t in ("偏好", "喜好", "preference"))
    ranked: list[tuple[float, Record]] = []
    for row in rows:
        if (
            row.deleted
            or not row.confirmed
            or row.kind == "source"
            or row.origin.get("source_type") == "formal_memory"
            or contains_sensitive_text(row.title)
            or contains_sensitive_text(row.text)
        ):
            continue
        title = _text(row.title)
        text = _text(row.text)
        if title == needle:
            score = 5.0
        elif len(needle) >= 2 and (needle in title or (len(title) >= 3 and title in needle)):
            score = 4.0
        elif len(needle) >= 2 and needle in text:
            score = 3.0
        elif (
            preferences
            and row.origin.get("subject_policy") in ("owner_statement", "owner_confirmed")
            and row.kind == "memory"
            and any(t in text for t in ("喜欢", "偏好", "喜好", "prefer"))
        ):
            score = 2.0
        else:
            overlap = terms & (_terms(title) | _terms(text[:2400]))
            if len(overlap) < 2 or len(overlap) * 2 < len(terms):
                continue
            score = (len(overlap) + len(terms & _terms(title))) / len(terms)
        ranked.append((score, row))
    return [row for _, row in sorted(ranked, key=lambda pair: pair[0], reverse=True)[:12]]


def excerpt(row: Record, budget: int) -> KnowledgeExcerpt | None:
    # Subject and timestamp are carried by the outer envelope. Never send
    # arbitrary origin metadata, and never truncate a negation or due date.
    data: dict[str, object] = {"kind": row.kind, "title": row.title}
    if row.text and row.text != row.title:
        data["text"] = row.text
    if row.kind in ("todo", "event"):
        data.update(
            state=row.state,
            timezone=row.timezone,
            starts_at=row.starts_at,
            ends_at=row.ends_at,
            due_date=row.due_date.isoformat() if row.due_date else None,
            due_at=row.due_at,
        )
    subject = row.origin.get("subject_policy")
    text = json.dumps(
        {key: value for key, value in data.items() if value is not None},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    if len(text) > min(budget, 2400):
        return None
    return KnowledgeExcerpt(
        evidence=EvidenceRef(kind="knowledge", reference=row.record_id, revision=row.revision),
        confirmed=row.confirmed,
        text=text,
        subject=str(subject)
        if subject in ("owner_statement", "owner_confirmed", "reported")
        else "reported_legacy",
        occurred_at=row.occurred_at,
    )
