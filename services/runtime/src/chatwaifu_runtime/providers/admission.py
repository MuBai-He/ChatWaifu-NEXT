"""Per-route bounded model admission with a reserved foreground slot."""

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from typing import Literal

work_class: ContextVar[Literal["interactive", "background", "historical"]] = ContextVar(
    "model_work_class", default="interactive"
)
SendGuard = Callable[[], Awaitable[None]]
_send_guard: ContextVar[SendGuard | None] = ContextVar("model_send_guard", default=None)


@contextmanager
def guard_model_send(check: SendGuard | None) -> Generator[None]:
    """Carry an input authorization across time spent waiting for a model slot."""
    token = _send_guard.set(check)
    try:
        yield
    finally:
        _send_guard.reset(token)


async def check_model_send() -> None:
    if check := _send_guard.get():
        await check()


class ModelAdmission:
    def __init__(self, *, background_slots: int = 3) -> None:
        if not 1 <= background_slots <= 3:
            raise ValueError("invalid background slot count")
        self._background_slots = background_slots
        self._condition = asyncio.Condition()
        self._routes: dict[str, list[int]] = {}

    @asynccontextmanager
    async def enter(
        self, route: str, kind: Literal["interactive", "background", "historical"] | None = None
    ) -> AsyncGenerator[None]:
        mode = kind or work_class.get()
        background = mode != "interactive"
        historical = mode == "historical"
        async with self._condition:
            counts = self._routes.setdefault(route, [0, 0, 0, 0])
            counts[3] += int(not background)
            try:
                await self._condition.wait_for(
                    lambda: (
                        counts[0] < self._background_slots + 1
                        and (not background or counts[1] < self._background_slots)
                        and (not historical or counts[2] < 1)
                        and (not background or counts[3] == 0)
                    )
                )
            finally:
                counts[3] -= int(not background)
                self._condition.notify_all()
            counts[0] += 1
            counts[1] += int(background)
            counts[2] += int(historical)
        try:
            yield
        finally:
            async with self._condition:
                counts[0] -= 1
                counts[1] -= int(background)
                counts[2] -= int(historical)
                self._condition.notify_all()
