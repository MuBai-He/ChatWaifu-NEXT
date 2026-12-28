"""Owner-turn commands for the authenticated RK music service."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable

import httpx
from chatwaifu_protocol.base import JsonObject
from pydantic import TypeAdapter, ValidationError

from chatwaifu_runtime.config.rk_device import RkDeviceConfig
from chatwaifu_runtime.runtime_skills.adapters import GenerationSkillContext
from chatwaifu_runtime.runtime_skills.errors import SkillExecutionError

_DEVICE_REPLY: TypeAdapter[JsonObject] = TypeAdapter(JsonObject)


def playback_state(body: JsonObject) -> JsonObject:
    current = body.get("current")
    state = current.get("state") if isinstance(current, dict) else None
    return state if isinstance(state, dict) else {}


def _inactive_reply(state: JsonObject) -> str | None:
    phase = state.get("phase")
    if not state or phase in ("idle", "ended"):
        return "现在没有在放歌。"
    session = state.get("sessionId")
    if phase not in ("playing", "paused") or not isinstance(session, str) or not session.strip():
        return "暂时无法确认播放器状态，请稍后再试。"
    return None


def music_request(text: str) -> JsonObject | None:
    speech = text.strip().rstrip("。？！.!?").strip()
    speech = re.sub(r"^(?:你好)?宁宁[，,、\s]*", "", speech)
    speech = re.sub(r"^(?:请|帮我|麻烦你)[\s，,]*", "", speech)
    speech = re.sub(r"(?:吧|一下)$", "", speech).strip()
    if re.fullmatch(r"(?:现在|当前)(?:是)?几点(?:钟)?(?:了)?", speech):
        return {"action": "clock"}
    if re.fullmatch(r"(?:现在)?(?:正在|在)?(?:放|播)(?:的)?(?:是)?(?:什么|哪一|哪)首?歌", speech):
        return {"action": "status"}
    if re.fullmatch(
        r"(?:(?:本地|你的|CW2)曲库|(?:本地|你的)歌单)(?:里)?(?:有什么歌|有什么|列表)", speech
    ):
        return {"action": "list"}
    commands = {
        "暂停音乐": "pause",
        "暂停播放": "pause",
        "暂停一下音乐": "pause",
        "继续音乐": "resume",
        "继续听歌": "resume",
        "继续播放": "resume",
        "下一首": "next",
        "上一首": "previous",
    }
    if speech in commands:
        return {"action": commands[speech]}
    if re.fullmatch(
        r"(?:换成|切到|切换到|用)(?:你的歌单|本地曲库|CW2曲库)(?:放首歌|放歌|播放)?", speech
    ):
        return {"action": "play_local", "switch": True}
    if re.fullmatch(r"(?:你来放歌|你自己放歌|从本地曲库放歌|你来放一首歌)", speech):
        return {"action": "play_local", "switch": False}
    if speech in {"播放音乐", "放首歌", "放一首歌", "放音乐"}:
        return {"action": "play_local", "switch": False}
    match = re.fullmatch(r"(?:播放(?:一首|首)?|放(?:一首|首))(.{1,120})", speech)
    if match:
        return {"action": "play_local", "query": match[1].strip('《》“” "'), "switch": False}
    return None


class RkMusic:
    def __init__(
        self,
        config: RkDeviceConfig | None,
        read_turn: Callable[[GenerationSkillContext], Awaitable[str | None]],
    ) -> None:
        self._read_turn = read_turn
        self._config = config

    @property
    def configured(self) -> bool:
        return self._config is not None

    async def authorize(self, context: GenerationSkillContext) -> bool:
        return (
            self.configured
            and context.origin == "agent"
            and context.task_id is None
            and context.turn_id is not None
            and context.generation_id is not None
            and music_request(await self._read_turn(context) or "") is not None
        )

    async def __call__(self, context: GenerationSkillContext, arguments: JsonObject) -> JsonObject:
        request = music_request(await self._read_turn(context) or "")
        if not self._config or request is None:
            raise SkillExecutionError("music_not_authorized", "请在当前对话明确说明要做的音乐操作")
        headers = self._config.headers()
        endpoint = f"{self._config.base_url}/action"
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(4.5, connect=1.8), trust_env=False, follow_redirects=False
            ) as client:
                if request["action"] not in {"status", "list", "clock"}:
                    first = await client.post(endpoint, headers=headers, json={"action": "status"})
                    first.raise_for_status()
                    status = _DEVICE_REPLY.validate_json(first.content)
                    if status.get("status") != "ok" or "current" not in status:
                        return {"reply": "暂时无法确认播放器状态，请稍后再试。"}
                    if music_request(await self._read_turn(context) or "") != request:
                        raise SkillExecutionError("stale_music_turn", "这轮音乐指令已经结束")
                    if status["current"] is not None or request["action"] != "play_local":
                        state = playback_state(status)
                        if reply := _inactive_reply(state):
                            return {"reply": reply}
                        request["sessionId"] = state["sessionId"]
                result = await client.post(endpoint, headers=headers, json=request)
                if result.status_code not in {200, 409, 502}:
                    result.raise_for_status()
                body = _DEVICE_REPLY.validate_json(result.content)
        except (httpx.HTTPError, ValidationError) as error:
            raise SkillExecutionError(
                "music_device_unavailable", "鲁班猫播放控制暂时不可达", retryable=True
            ) from error
        if body.get("status") != "ok":
            return {"reply": str(body.get("message") or "播放器还没有确认操作")[:200]}
        if request["action"] == "clock":
            hour, minute = body.get("hour"), body.get("minute")
            if (
                isinstance(hour, int)
                and isinstance(minute, int)
                and 0 <= hour < 24
                and 0 <= minute < 60
            ):
                return {"reply": f"现在是{hour}点{minute}分。"}
            return {"reply": "鲁班猫没有返回有效的时间。"}
        if request["action"] == "list":
            entries = body.get("tracks")
            tracks = (
                [x for x in entries[:6] if isinstance(x, str)] if isinstance(entries, list) else []
            )
            return {
                "reply": "本地曲库有 " + "、".join(tracks) if tracks else "本地曲库还没有歌曲。"
            }
        state = playback_state(body)
        if reply := _inactive_reply(state):
            return {"reply": reply}
        track = state.get("track")
        title = str(track.get("title") or "这首歌")[:128] if isinstance(track, dict) else "这首歌"
        verb = "已暂停" if state.get("phase") == "paused" else "正在播放"
        return {"reply": f"{verb}《{title}》。"}
