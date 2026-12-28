"""Bounded archive access for a paired owner's private WeChat conversation."""

import re
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Protocol
from uuid import UUID
from zoneinfo import ZoneInfo

from chatwaifu_runtime.conversation.models import (
    ChannelKnowledgeReply,
    ConversationHistoryEntry,
    ConversationSourceContext,
)
from chatwaifu_runtime.knowledge.contracts import Citation, Record
from chatwaifu_runtime.knowledge.disclosure import restricted
from chatwaifu_runtime.knowledge.service import KnowledgeService

_LOOKUP = re.compile(
    r"查一下|查查|翻一下|翻翻|帮我(?:查|找|翻)|找一下|找找|找回|搜一下|以前.*说|之前.*说|"
    r"几点|什么时候|(?:哪天|哪儿|哪里|在哪|放哪|哪一页)|怎么说|什么时间"
)
_PROVENANCE = re.compile(
    r"(?:谁|哪位)(?:改|说|发|通知)|哪条消息|哪一句|(?:哪一?|第几)页|出处|原话|原文|来源"
)
_FOLLOW_UP = re.compile(
    r"(?:那[个就]?|然后|再)?(?:那条|这条)?(?:是谁|谁|哪位)(?:改|说|发|通知)"
    r"|^(?:那|这|再|然后)?(?:哪条消息|哪一句|在?(?:哪一?|第几)页|原文|原话|出处|来源)"
)
_CHANGE = re.compile(r"改到|改成|改为|提前|推迟|延到|挪到|调整到|变更为")
_ARCHIVE_REQUEST = re.compile(r"查|找|翻|搜|消息|聊天记录|原文|原话|出处|来源|PDF|附件|文件", re.I)
_RELATED = re.compile(r"准备|打算|安排|的事|要去|要做|计划|还得|记得|改期")
_QUESTION = re.compile(r"查|找|翻|搜|几点|什么时候|哪天|在哪|哪里|谁|原文|原话|出处")
_SUPPRESS = re.compile(r"先不聊|不想聊|换个话题|别提|只想聊|别查")
_TERMS_STOP = frozenset(
    "帮我 我想 查一 一下 查查 看看 告诉 诉我 最后 定在 是什 什么 时候 什么时 "
    "几点 几点交 有没 有没有 在哪 哪里 放哪 怎么 你能 能不 不能 记得 得吗 "
    "是谁 谁说 谁发 哪条 条消 消息 原文 原话 今天 明天 前天 昨天 的事 准备".split()
)


class WeixinCitationStore(Protocol):
    async def weixin_archive_candidates(
        self, owner: str, terms: tuple[str, ...]
    ) -> list[Record]: ...

    async def save_weixin_reply(
        self, generation_id: UUID, citations: tuple[Citation, ...]
    ) -> None: ...

    async def weixin_reply_citations(
        self, generation_id: UUID, *, delivered: bool = False
    ) -> tuple[Citation, ...]: ...

    async def weixin_reply_allowed(self, generation_id: UUID) -> bool: ...


class WeixinKnowledge:
    def __init__(
        self, knowledge: KnowledgeService, citations: WeixinCitationStore, *, enabled: bool = False
    ) -> None:
        self.knowledge = knowledge
        self.citations = citations
        self.enabled = enabled

    async def delivery_allowed(self, generation_id: UUID) -> bool:
        if not self.enabled or not self.knowledge.enabled:
            return not await self.citations.weixin_reply_citations(generation_id)
        return await self.citations.weixin_reply_allowed(generation_id)

    async def reply(
        self,
        origin: ConversationSourceContext,
        session_id: UUID,
        generation_id: UUID,
        text: str,
        history: tuple[ConversationHistoryEntry, ...],
    ) -> ChannelKnowledgeReply | None:
        if (
            not self.enabled
            or not self.knowledge.enabled
            or _SUPPRESS.search(text)
            or origin.provider_id != "weixin_ilink"
            or origin.principal_scope != "local"
            or origin.chat_type != "direct"
        ):
            return None
        owner = await self.knowledge.owner(session_id)
        terms = _terms(re.sub(r"^(?:帮我)?(?:查查?|找找?|搜搜?|翻翻?)(?:一下)?", "", text))
        if _PROVENANCE.search(text):
            previous = _same_route_assistant(origin, history)
            previous_refs = (
                await self.citations.weixin_reply_citations(previous, delivered=True)
                if previous is not None
                else ()
            )
            if previous_refs and _FOLLOW_UP.match(text):
                current = await self._current_records(owner, previous_refs)
                if len(current) != len(previous_refs):
                    return ChannelKnowledgeReply(
                        "这条资料的版本或使用范围已变，我现在无法核实原文。"
                    )
                work = current[0]
                if len(current) > 1 and work.kind == current[1].kind:
                    return ChannelKnowledgeReply("上条回复提到了两条资料，你想核对哪一条？")
                if work.kind in {"todo", "event"}:
                    sources = await self._current_records(owner, work.source_refs)
                    if not sources:
                        return ChannelKnowledgeReply(
                            "我能查到已确认的事项，但当前没有可核实的原文。"
                        )
                    if "谁改" in text:
                        sources = [item for item in sources if _CHANGE.search(item.text)]
                        if not sources:
                            return ChannelKnowledgeReply("这条事项的出处里没有可核实的改期原话。")
                    sources.sort(key=lambda item: item.occurred_at, reverse=True)
                    return await self._save(
                        generation_id,
                        "最近一条依据是" + _quote(sources[0], terms) + "。",
                        [work, sources[0]],
                    )
                if not _is_archive_text(work) and work.kind != "source":
                    return ChannelKnowledgeReply("上条回复引用的是整理结果，当前没有可核实的原文。")
                return await self._save(
                    generation_id, "上条回复的出处是" + _quote(work, terms) + "。", [work]
                )

        lookup = bool(_LOOKUP.search(text) or _PROVENANCE.search(text))
        if not terms or (not lookup and (len(terms) < 3 or not _RELATED.search(text))):
            return (
                ChannelKnowledgeReply("你想找哪件事或哪几个关键词？")
                if lookup and _ARCHIVE_REQUEST.search(text)
                else None
            )
        key_terms = tuple(sorted(terms, key=lambda word: (-len(word), word))[:30])
        candidates = await self.citations.weixin_archive_candidates(owner, key_terms)
        ranked = sorted(
            ((_relevance(item, terms), item) for item in candidates if not restricted(item)),
            key=lambda value: (value[0], value[1].occurred_at, value[1].updated_at),
            reverse=True,
        )
        minimum = 1 if lookup and len(terms) == 1 and _ARCHIVE_REQUEST.search(text) else 2
        ranked = [(score, item) for score, item in ranked if score >= minimum]
        work_items = [
            item
            for _, item in ranked
            if item.confirmed
            and item.kind in {"todo", "event"}
            and item.state not in {"cancelled", "completed"}
            and (
                (item.due_at if item.kind == "todo" else item.starts_at) is not None
                or item.due_date is not None
            )
        ]
        if lookup and work_items and not _PROVENANCE.search(text):
            work = work_items[0]
            if len(work_items) > 1 and _relevance(work_items[1], terms) == _relevance(work, terms):
                return await self._save(
                    generation_id,
                    f"我查到两条可能相关的已确认事项，「{work.title}」和"
                    f"「{work_items[1].title}」。你指哪一条？",
                    work_items[:2],
                )
            when = work.due_at if work.kind == "todo" else work.starts_at
            time = _time(when, work.timezone) if when is not None else str(work.due_date)
            return await self._save(
                generation_id, f"我这里最后同步的安排是「{work.title}」{time}。", [work]
            )

        sources = [(score, item) for score, item in ranked if _is_archive_text(item)]
        if lookup:
            if not sources:
                metadata = next(
                    (
                        item
                        for _, item in ranked
                        if item.kind == "source"
                        and item.origin.get("source_type") == "wechat_pdf_message"
                    ),
                    None,
                )
                if metadata is not None:
                    return await self._save(
                        generation_id,
                        "我只查到附件消息，目前没有可核实的 PDF 正文。"
                        + _quote(metadata, terms)
                        + "。",
                        [metadata],
                    )
                return ChannelKnowledgeReply("我在目前已同步、可用的微信资料里没查到。")
            score, best = sources[0]
            # Retain competing messages as attributed statements without inventing a resolution.
            other = next(
                (
                    item
                    for candidate_score, item in sources[1:]
                    if candidate_score == score
                    and item.text != best.text
                    and _message_key(item) != _message_key(best)
                ),
                None,
            )
            if other is not None:
                return await self._save(
                    generation_id,
                    "找到两条相关原话，手头没有确认结论。"
                    + _quote(best, terms)
                    + "。另有"
                    + _quote(other, terms)
                    + "。",
                    [best, other],
                )
            return await self._save(generation_id, "我找到" + _quote(best, terms) + "。", [best])

        now = datetime.now(UTC)
        since = int((now - timedelta(days=3)).timestamp() * 1000)
        until = int(now.timestamp() * 1000)
        recent = next(
            (
                item
                for _, item in sources
                if since <= item.occurred_at <= until and len(terms & _terms(item.text)) >= 2
            ),
            None,
        )
        if self.knowledge.local_only or recent is None or _QUESTION.search(text):
            return None
        return await self._save(generation_id, _quote(recent, terms), [recent], as_context=True)

    async def _current_records(
        self, owner: str, references: list[Citation] | tuple[Citation, ...]
    ) -> list[Record]:
        result: list[Record] = []
        for ref in references:
            item = await self.knowledge.read_current(owner, ref)
            if item is not None and not restricted(item):
                result.append(item)
        return result

    async def _save(
        self,
        generation_id: UUID,
        output: str,
        used: list[Record],
        *,
        as_context: bool = False,
    ) -> ChannelKnowledgeReply:
        await self.citations.save_weixin_reply(
            generation_id,
            tuple(Citation(record_id=item.record_id, revision=item.revision) for item in used),
        )
        return ChannelKnowledgeReply(
            output, as_context, partial(self.delivery_allowed, generation_id)
        )


def _is_archive_text(item: Record) -> bool:
    # A saved note or task may inherit wechat_root from its evidence.
    return (item.kind, item.origin.get("source_type")) in (
        ("source", "wechat_root"),
        ("reference", "wechat_pdf"),
    )


def _terms(text: str) -> frozenset[str]:
    words = re.findall(r"[a-zA-Z0-9_]+|[\u3400-\u9fff]+", text.casefold())
    result = {
        part
        for word in words
        for part in (
            [word[i : i + 2] for i in range(len(word) - 1)]
            if "\u3400" <= word[0] <= "\u9fff"
            else [word]
            if len(word) > 1
            else []
        )
    }
    return frozenset(result - _TERMS_STOP)


def _relevance(record: Record, terms: frozenset[str]) -> int:
    return 2 * len(terms & _terms(record.title)) + len(terms & _terms(record.text))


def _message_key(record: Record) -> object:
    return record.origin.get("message_ref") or record.record_id


def _same_route_assistant(
    origin: ConversationSourceContext, history: tuple[ConversationHistoryEntry, ...]
) -> UUID | None:
    for item in reversed(history):
        source = item.source_context
        if (
            source is not None
            and source.provider_id == origin.provider_id
            and source.account_key == origin.account_key
            and source.chat_type == origin.chat_type
            and source.principal_scope == origin.principal_scope
            and source.connection_id == origin.connection_id
            and source.conversation_key == origin.conversation_key
            and source.sender_key == origin.sender_key
        ):
            return item.generation_id if item.role == "assistant" else None
    return None


def _time(value: int, timezone: str) -> str:
    return datetime.fromtimestamp(value / 1000, ZoneInfo(timezone)).strftime("%Y年%m月%d日 %H:%M")


def _quote(record: Record, terms: frozenset[str]) -> str:
    message = " ".join(record.text.split())
    window = 200
    start = max(
        0,
        max(
            range(0, len(message), window // 2),
            key=lambda offset: len(terms & _terms(message[offset : offset + window])),
            default=0,
        ),
    )
    excerpt = ("…" if start else "") + message[start : start + window]
    if len(message) > start + window:
        excerpt += "…"
    author = record.sender_name or ("你" if record.sent_by_owner else "未标明发言人")
    location = f"《{record.title}》" if record.title else "微信消息"
    page = record.origin.get("pdf_page")
    if isinstance(page, int):
        location += f"第{page}页"
    return f"{author}在{_time(record.occurred_at, record.timezone)}的{location}里写的「{excerpt}」"
