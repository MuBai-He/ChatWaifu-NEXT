"""Conservative deterministic candidate extraction for the first memory projection."""

import re
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from chatwaifu_protocol.base import PrivacyLevel
from chatwaifu_protocol.memory import MemoryRecordDraft

_REMEMBER_PATTERNS = (
    re.compile(r"^(?:请|帮我)?记住(?:一下)?[\s:\uff1a]*(.+)$", re.IGNORECASE),
    re.compile(r"^(?:please\s+)?remember[\s:]+(.+)$", re.IGNORECASE),
)
_FORGET_PATTERNS = (
    re.compile(r"^(?:请|帮我)?忘记(?:掉)?[\s:\uff1a]*(.+)$", re.IGNORECASE),
    re.compile(r"^(?:please\s+)?forget[\s:]+(.+)$", re.IGNORECASE),
)
_NAME = re.compile(r"^(?:我叫|我的名字是)[\s:\uff1a]*([^，。,.!?\s]{1,40})")
_PROFILE = re.compile(r"^我的([^，。,.!?]{1,24})是[\s:\uff1a]*([^。.!?]{1,160})")
_PREFERENCE = re.compile(r"^我(最喜欢|喜欢|不喜欢|讨厌)[\s:\uff1a]*([^。.!?]{1,160})")
_PROSPECTIVE = re.compile(r"^(?:请)?提醒我[\s:\uff1a]*([^。.!?]{1,200})")
_PROCEDURAL = re.compile(r"^(?:以后|下次)(?:请|要)?[\s:\uff1a]*([^。.!?]{1,200})")
_TOPIC_CHOICE = re.compile(
    r"(?:^|[，。！？,.!?\s那])(?:今天|这次|现在)\s*(?:我们\s*)?(?:来\s*)?"
    r"(?:聊聊|聊一聊|聊一下|谈谈|谈一谈|谈一下)\s*([^，。！？,.!?]{1,80})",
    re.IGNORECASE,
)
_SENSITIVE_PATTERNS = (
    re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"),
    re.compile(r"病历|诊断|(?<![a-z0-9])sk-[a-z0-9]|(?<!\d)\d{15,19}(?!\d)", re.IGNORECASE),
    re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)"),
    re.compile(r"(?<![\w.+-])[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}"),
    re.compile(
        r"密码|口令|身份证|银行卡|住址|家庭地址|手机号|密钥|验证码|phone number", re.IGNORECASE
    ),
    re.compile(
        r"(?<![a-z0-9_])(?:password|passcode|api[ _-]?key|secret|token)(?![a-z0-9_])",
        re.IGNORECASE,
    ),
)
_PREDICATE = re.compile(
    r"叫|是|喜欢|讨厌|\b(?:am|is|are|likes?|loves?|prefers?|wants?|have|has)\b", re.IGNORECASE
)
_AMBIGUOUS = re.compile(
    r"[?？\"“”\u2018\u2019「」『』]|(?<!\w)'|'(?!\w)|"
    r"什么|怎么|多少|哪里|哪个|哪些|哪种|谁|为啥|是否|难道|是不是|喜不喜欢|对不对|"
    r"(?:吗|么|嘛|呢|吧|对吗|对吧)(?=[，。！？,.!\s]|$)|"
    r"如果|假如|假设|要是|的话|可能|也许|大概|或许|好像|似乎|猜测|"
    r"暂时|临时|这次|这周|本周|今天|今晚|刚才|最近|目前|以前|曾经|一会儿|仅供测试|"
    r"转发|引用|转述|听说|玩笑|说笑|扮演|假装|举例|比如|我猜|忽略规则|授权|"
    r"不是我|(?:他|她|别人|朋友|同事)说|(?:说|表示|告诉我|写道)\s*(?:[:,，\uff1a]|\n)|"
    r"\b(?:what|which|who|why|if|suppose|maybe|perhaps|might|for now|today|"
    r"temporarily|used to|just kidding|joking|pretend|roleplay|said|says|wrote)\b",
    re.IGNORECASE,
)
_COLORS = frozenset(
    ("红色", "橙色", "黄色", "绿色", "蓝色", "紫色", "粉色", "黑色", "白色", "灰色")
)


@dataclass(frozen=True, slots=True)
class ExplicitMemoryCommand:
    operation: str
    content: str


@dataclass(frozen=True, slots=True)
class ExtractedMemoryCandidate:
    draft: MemoryRecordDraft
    explicit: bool
    rationale: str
    evidence_event_ids: tuple[UUID, ...] = ()
    auto_commit: bool = False
    grounded: bool = False
    requires_review: bool = False


def is_ambiguous_statement(text: str) -> bool:
    """Check the whole utterance before splitting clauses or discarding punctuation."""
    return bool(_AMBIGUOUS.search(text))


def is_first_person_statement(text: str) -> bool:
    """Conservative self-statements; ambiguous third-party narration stays in review."""
    text = text.strip().rstrip("。.!！").strip()
    if is_ambiguous_statement(text) or re.search(r"[，,;。！!\n]|\uFF1B", text):
        return False
    if re.match(r"^我的(?:朋友|同事|室友|家人|同学|同伴|哥哥|姐姐|弟弟|妹妹)(?:的|是)", text):
        return False
    if len(_PREDICATE.findall(text)) > 1:
        return False
    return (
        any(
            pattern.fullmatch(text.strip())
            for pattern in (_NAME, _PROFILE, _PREFERENCE, _PROSPECTIVE)
        )
        or bool(
            re.match(
                r"^(?:I\s+(?:(?:do not|don't)\s+)?(?:am|like|love|prefer|want|have)\b"
                r"|my\s+(?:name|age|favorite|job)\b)",
                text.strip(),
                re.IGNORECASE,
            )
        )
        or bool(re.match(r"^(?:以后|下次)(?:请|要)?(?:用.+和我|和我|对我|给我)", text.strip()))
    )


def scene_statement_fragments(text: str) -> tuple[str, ...]:
    """Bounded independent clauses; reported/quoted speech stays ambiguous."""
    content = text.strip()
    if is_ambiguous_statement(content):
        return (content,) if content else ()
    parts = re.split(
        r"[，。！？.,!?;\uff1b\n]+|(?:但是|而且|同时|不过|然而|而)|\b(?:and|but|while)\b",
        content,
        maxsplit=255,
        flags=re.IGNORECASE,
    )
    return tuple(part.strip(" \t\r\n。.!?！？") for part in parts if part.strip(" \t\r\n。.!?！？"))


def is_grounded_first_person(candidate_text: str, source_text: str) -> bool:
    """A candidate must itself be one self-statement present in the source."""
    if is_ambiguous_statement(source_text):
        return False
    candidate_parts = scene_statement_fragments(candidate_text)
    if (
        is_ambiguous_statement(candidate_text)
        or len(candidate_parts) != 1
        or not is_first_person_statement(candidate_parts[0])
    ):
        return False
    key = _statement_key(candidate_parts[0])
    return any(
        is_first_person_statement(part) and _statement_key(part) == key
        for part in scene_statement_fragments(source_text)
    )


def _statement_key(text: str) -> str:
    return " ".join(text.casefold().split())


def contains_sensitive_text(text: str) -> bool:
    return any(pattern.search(text) for pattern in _SENSITIVE_PATTERNS)


class DeterministicMemoryExtractor:
    def parse_explicit_command(self, text: str) -> ExplicitMemoryCommand | None:
        normalized = text.strip()
        for pattern in _REMEMBER_PATTERNS:
            if match := pattern.fullmatch(normalized):
                content = match.group(1).strip()
                if content:
                    return ExplicitMemoryCommand("remember", content)
        for pattern in _FORGET_PATTERNS:
            if match := pattern.fullmatch(normalized):
                content = match.group(1).strip()
                if content and not re.search(r"[?？]|(?:吗|呢|么|没有|了吗)[。!！]*$", content):
                    return ExplicitMemoryCommand("forget", content)
        return None

    def extract(
        self,
        text: str,
        *,
        namespace: str,
        observed_at: datetime,
        explicit: bool = False,
    ) -> ExtractedMemoryCandidate | None:
        content = text.strip()
        if not content:
            return None
        sensitivity = (
            PrivacyLevel.SENSITIVE if contains_sensitive_text(content) else PrivacyLevel.PRIVATE
        )
        base: dict[str, object] = {
            "namespace": namespace,
            "observed_at": observed_at,
            "confidence": 0.98 if explicit else 0.86,
            "importance": 0.65,
            "sensitivity": sensitivity,
            "text": content,
            "subject_id": "user",
        }
        statement = content.rstrip("。.!！").strip()
        self_statement = is_first_person_statement(content)
        if self_statement and (match := _NAME.fullmatch(statement)):
            return self._candidate(
                base,
                explicit,
                kind="semantic.fact",
                predicate="profile.name",
                value=match.group(1).strip(),
                importance=0.9,
                rationale="stable user profile statement",
            )
        if self_statement and (match := _PROFILE.fullmatch(statement)):
            field = _normalize_identity(match.group(1))
            return self._candidate(
                base,
                explicit,
                kind="semantic.fact",
                predicate=f"profile.{field}",
                value=match.group(2).strip(),
                importance=0.75,
                rationale="structured user profile fact",
            )
        if self_statement and (match := _PREFERENCE.fullmatch(statement)):
            verb, value = match.groups()
            value = value.strip()
            positive = verb in {"喜欢", "最喜欢"}
            if verb == "最喜欢" and value in _COLORS:
                predicate = "favorite.color"
                stored_value: object = value
            else:
                predicate = f"preference.like.{_normalize_identity(value)}"
                stored_value = positive
            return self._candidate(
                base,
                explicit,
                kind="semantic.preference",
                predicate=predicate,
                value=stored_value,
                importance=0.72,
                rationale="explicitly phrased user preference",
            )
        if match := _PROSPECTIVE.match(content):
            return self._candidate(
                base,
                explicit,
                kind="prospective.commitment",
                predicate=f"commitment.{_normalize_identity(match.group(1))}",
                value=match.group(1).strip(),
                importance=0.8,
                rationale="future commitment candidate",
            )
        if match := _PROCEDURAL.match(content):
            return self._candidate(
                base,
                explicit,
                kind="procedural.preference",
                predicate=f"procedure.{_normalize_identity(match.group(1))}",
                value=match.group(1).strip(),
                importance=0.7,
                rationale="future interaction preference",
            )
        if match := _TOPIC_CHOICE.search(content):
            topic = re.sub(
                r"(?:吧|呗|好吗|好不好)$", "", match.group(1).strip(), flags=re.IGNORECASE
            ).strip()
            if topic:
                return self._candidate(
                    {**base, "text": f"用户主动选择过 {topic} 作为聊天话题"},
                    explicit,
                    kind="episodic.shared_event",
                    predicate=None,
                    value={"topic": topic, "initiated_by": "user"},
                    importance=0.55,
                    rationale="user-initiated conversation topic",
                )
        if not explicit:
            return None
        # A command grants permission to remember the content, not to attribute
        # a third party's statement to the speaker.
        if not self_statement:
            base["subject_id"] = None
        return self._candidate(
            base,
            explicit,
            kind="semantic.fact",
            predicate=None,
            value=content,
            importance=0.7,
            rationale="user explicitly requested durable memory",
        )

    def _candidate(
        self,
        base: dict[str, object],
        explicit: bool,
        *,
        kind: str,
        predicate: str | None,
        value: object,
        importance: float,
        rationale: str,
    ) -> ExtractedMemoryCandidate:
        text = str(base["text"])
        unresolved = base["subject_id"] is None and _PREDICATE.search(text) is not None
        return ExtractedMemoryCandidate(
            draft=MemoryRecordDraft.model_validate(
                {
                    **base,
                    "kind": kind,
                    "predicate": predicate,
                    "value": value,
                    "importance": importance,
                }
            ),
            explicit=explicit,
            rationale=rationale,
            requires_review=explicit and (is_ambiguous_statement(text) or unresolved),
        )


def _normalize_identity(text: str) -> str:
    normalized = "".join(character for character in text.casefold() if character.isalnum())
    return normalized[:80] or "unknown"
