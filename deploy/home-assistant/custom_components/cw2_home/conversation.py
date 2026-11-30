"""Expose CW2 as an Assist conversation agent for one authenticated HA owner."""

from collections import OrderedDict

from aiohttp import ClientError, ClientTimeout
from homeassistant.components import conversation
from homeassistant.helpers import intent
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity_platform import AddEntitiesCallback


async def async_setup_entry(hass, entry, async_add_entities: AddEntitiesCallback):
    async_add_entities([Cw2Conversation(entry)])


class Cw2Conversation(conversation.ConversationEntity):
    _attr_name = "ChatWaifu NEXT"
    _attr_supported_features = conversation.ConversationEntityFeature.CONTROL

    def __init__(self, entry):
        self._attr_unique_id = entry.entry_id
        self._config = entry.data
        self._sessions = OrderedDict()

    @property
    def supported_languages(self):
        return ["zh", "zh-CN", "zh-TW", "en", "en-US"]

    async def _async_handle_message(self, user_input, chat_log):
        conversation_id = chat_log.conversation_id
        response = intent.IntentResponse(language=user_input.language)
        if user_input.context.user_id != self._config["assist_owner"]:
            response.async_set_error(
                intent.IntentResponseErrorCode.NO_INTENT_MATCH,
                "此入口仅供已绑定的主人使用。",
            )
            return conversation.ConversationResult(response, conversation_id)
        result = await self._forward(user_input.text, self._sessions.get(conversation_id))
        if result is None:
            response.async_set_error(
                intent.IntentResponseErrorCode.FAILED_TO_HANDLE,
                "CW2 暂时没有回应。如果发出了设备指令，请先查状态。",
            )
            return conversation.ConversationResult(response, conversation_id)
        self._sessions[conversation_id] = result["conversation_id"]
        self._sessions.move_to_end(conversation_id)
        if len(self._sessions) > 64:
            self._sessions.popitem(last=False)
        chat_log.async_add_assistant_content_without_tools(
            conversation.AssistantContent(agent_id=user_input.agent_id, content=result["text"])
        )
        response.async_set_speech(result["text"])
        return conversation.ConversationResult(
            response=response,
            conversation_id=conversation_id,
            continue_conversation=result.get("continue_conversation") is True,
        )

    async def _forward(self, text, conversation_id):
        session = async_get_clientsession(self.hass)
        try:
            async with session.post(
                self._config["assist_url"].rstrip("/") + "/v1/home-assistant/assist",
                headers={"X-CW2-Assist-Key": self._config["assist_key"]},
                json={"text": text, "conversation_id": conversation_id},
                allow_redirects=False,
                timeout=ClientTimeout(total=27),
            ) as reply:
                if reply.status != 200:
                    return None
                result = await reply.json()
        except (TimeoutError, ClientError, ValueError):
            return None
        if not isinstance(result, dict) or not all(
            isinstance(result.get(field), str) for field in ("text", "conversation_id")
        ):
            return None
        return result
