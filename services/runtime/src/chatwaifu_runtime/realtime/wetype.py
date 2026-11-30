"""Streaming WeType adapter for a local wxtype relay."""

import asyncio
import json
from collections.abc import AsyncIterator
from typing import cast
from urllib.parse import urlencode

from websockets.asyncio.client import ClientConnection, connect

from chatwaifu_runtime.realtime.contracts import SttResult


class WeTypeStream:
    """A single utterance with an intentionally bounded pre-connect queue."""

    def __init__(self, port: int, max_seconds: int, token: str | None = None) -> None:
        query = f"?{urlencode({'token': token})}" if token else ""
        self._url = f"ws://127.0.0.1:{port}/{query}"
        self._queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=512)
        self._input_ended = False
        self._remaining = max_seconds * 32_000
        self._deadline = max_seconds + 7
        self._task = asyncio.create_task(self._run(), name="wetype-stream")

    def feed(self, data: bytes) -> None:
        if not data or self._task.done():
            return
        if len(data) > self._remaining:
            self._task.cancel()
            return
        self._remaining -= len(data)
        try:
            self._queue.put_nowait(data)
        except asyncio.QueueFull:
            self._task.cancel()

    async def finish(self) -> SttResult | None:
        if not self._task.done():
            try:
                self._queue.put_nowait(None)
            except asyncio.QueueFull:
                self._task.cancel()
        if self._task.cancelling() or self._task.cancelled():
            raise RuntimeError("WeType input overflow")
        return await self._task

    async def close(self) -> None:
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)

    @staticmethod
    async def _events(socket: ClientConnection) -> AsyncIterator[dict[str, object]]:
        async for raw in socket:
            event = json.loads(raw)
            if not isinstance(event, dict):
                raise ValueError("Invalid WeType frame")
            event = cast(dict[str, object], event)
            if event.get("type") == "error":
                raise RuntimeError("WeType relay returned an error")
            yield event

    async def _send(self, socket: ClientConnection) -> None:
        while (frame := await self._queue.get()) is not None:
            await socket.send(frame)
        self._input_ended = True
        await socket.send('{"type":"end"}')

    async def _run(self) -> SttResult | None:
        async with asyncio.timeout(self._deadline):
            async with connect(
                self._url,
                proxy=None,
                open_timeout=4,
                close_timeout=1,
                max_size=8192,
            ) as socket:
                events = self._events(socket)
                async with asyncio.timeout(4):
                    if (await anext(events)).get("type") != "ready":
                        raise RuntimeError("WeType session did not become ready")
                sender = asyncio.create_task(self._send(socket), name="wetype-input")
                try:
                    async for event in events:
                        if event.get("type") == "final":
                            if not self._input_ended:
                                raise RuntimeError("WeType returned a final before end of input")
                            await sender
                            text = event.get("text")
                            if not isinstance(text, str) or len(text) > 2000:
                                raise ValueError("Invalid WeType final text")
                            return SttResult(text=text, language="zh", provider="wetype")
                    raise RuntimeError("WeType closed before the final transcript")
                finally:
                    sender.cancel()
                    await asyncio.gather(sender, return_exceptions=True)
