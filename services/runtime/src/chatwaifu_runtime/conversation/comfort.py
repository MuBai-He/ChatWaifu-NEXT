"""A bounded, fact-free spoken opening while a foreground room query runs."""

import asyncio
import logging
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from uuid import UUID

from chatwaifu_runtime.conversation.models import ComfortFeeling
from chatwaifu_runtime.conversation.text_segmenter import StreamingTextSegmenter
from chatwaifu_runtime.providers.contracts import LlmProvider, LlmRequest, LlmTextDelta

logger = logging.getLogger(__name__)

_OPENINGS: dict[ComfortFeeling, tuple[str, str, str]] = {
    "热": ("有点热呀。", "嗯，热着确实不舒服。", "嗯，我听着呢。"),
    "冷": ("有点冷呀。", "冷着确实不好受呢。", "嗯，我听着呢。"),
    "闷": ("有点闷呀。", "嗯，闷着是不太舒服。", "嗯，我听着呢。"),
}
_ACK_TIMEOUT_SECONDS = 2.2
_FACT_GRACE_SECONDS = 1.5


async def spoken_opening(
    provider: LlmProvider | None,
    generation_id: UUID,
    character: str,
    tone: str,
    feeling: ComfortFeeling,
) -> str:
    options = _OPENINGS[feeling]
    if provider is not None:
        request = LlmRequest(
            generation_id=generation_id,
            character_name=character,
            system_prompt="为当前角色挑一句自然的口语回应，只输出选项字母 A、B 或 C。",
            user_text=(
                f"角色 {character}，语气 {tone}，主人觉得{feeling}。"
                f"A {options[0]} B {options[1]} C {options[2]}"
            ),
            max_output_tokens=16,
        )
        answer = ""
        try:
            async with asyncio.timeout(_ACK_TIMEOUT_SECONDS):
                stream = provider.stream(request)
                try:
                    async for event in stream:
                        if isinstance(event, LlmTextDelta):
                            answer += event.text
                            if len(answer) > 8:
                                break
                finally:
                    if isinstance(stream, AsyncGenerator):
                        await stream.aclose()
            code = answer.strip().upper()
            if code in {"A", "B", "C"}:
                return options[ord(code) - ord("A")]
        except Exception as error:
            logger.debug("Comfort voice opening unavailable: %s", type(error).__name__)
    return options[1] if tone == "concerned" else options[0]


async def grounded_continuation(
    source: AsyncIterator[str],
    fallback: str,
    opening: asyncio.Task[str],
    on_receipt: Callable[[], None],
) -> AsyncIterator[str]:
    """Give the primary model until shortly after the opening to produce speakable text."""
    started = False
    waiting = True
    segmenter = StreamingTextSegmenter()
    buffered = ""
    loop = asyncio.get_running_loop()
    try:
        async with asyncio.timeout(None) as deadline:

            def allow_grace(_: asyncio.Task[str]) -> None:
                if waiting and not started:
                    deadline.reschedule(loop.time() + _FACT_GRACE_SECONDS)

            if opening.done():
                allow_grace(opening)
            else:
                opening.add_done_callback(allow_grace)
            try:
                async for delta in source:
                    if not started:
                        if not buffered and not delta.strip():
                            continue
                        buffered += delta
                        if not segmenter.feed(delta):
                            continue
                        started = True
                        deadline.reschedule(None)
                        yield buffered
                        buffered = ""
                    else:
                        yield delta
                if not started and buffered.strip():
                    started = True
                    deadline.reschedule(None)
                    yield buffered
            finally:
                waiting = False
                opening.remove_done_callback(allow_grace)
                if isinstance(source, AsyncGenerator):
                    await source.aclose()
    except Exception as error:
        if started or not fallback or isinstance(error, PermissionError):
            raise
        logger.info("Using the room receipt after %s", type(error).__name__)
    if not started and fallback:
        on_receipt()
        yield fallback
