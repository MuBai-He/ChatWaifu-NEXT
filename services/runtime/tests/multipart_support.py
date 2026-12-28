"""Deterministic delivery plans and WeChat transport for multipart delivery tests."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from uuid import UUID

from chatwaifu_protocol.channels import (
    ChannelConnectionConfiguration,
    ChannelDeliveryPartDraft,
    ChannelDeliveryPartKind,
    ChannelPresentationPolicy,
    ChannelTextDeliveryPartPayload,
)
from chatwaifu_runtime.external_channels.adapters.weixin_ilink.models import (
    WeixinAuthorizationPoll,
    WeixinAuthorizationStart,
    WeixinAuthorizationState,
    WeixinCredentials,
    WeixinInboundImage,
    WeixinUpdates,
)


class ThreePartsPlanFactory:
    def create_parts(
        self,
        reply_text: str,
        policy: ChannelPresentationPolicy | None = None,
    ) -> tuple[ChannelDeliveryPartDraft, ...]:
        texts = (f"[Part 1/3] {reply_text}", "[Part 2/3] Second bubble", "[Part 3/3] Third bubble")
        return tuple(
            ChannelDeliveryPartDraft(
                ordinal=index,
                kind=ChannelDeliveryPartKind.TEXT,
                payload=ChannelTextDeliveryPartPayload(
                    kind=ChannelDeliveryPartKind.TEXT, text=text
                ),
                required=True,
                delay_after_ms=0,
                not_before_at=None,
            )
            for index, text in enumerate(texts)
        )


class FakeWeixin:
    def __init__(self) -> None:
        self.updates: asyncio.Queue[WeixinUpdates] = asyncio.Queue()
        self.sent_messages: list[dict[str, str]] = []
        self.sent = asyncio.Event()

    async def close(self) -> None:
        pass

    async def start_authorization(self) -> WeixinAuthorizationStart:
        return WeixinAuthorizationStart(qrcode="opaque-qr", qr_code_content="qr-content")

    async def poll_authorization(
        self,
        *,
        qrcode: str,
        poll_base_url: str,
        verification_code: str | None = None,
    ) -> WeixinAuthorizationPoll:
        del qrcode, poll_base_url, verification_code
        return WeixinAuthorizationPoll(state=WeixinAuthorizationState.CONFIRMED)

    async def notify_start(self, credentials: WeixinCredentials) -> None:
        del credentials

    async def notify_stop(self, credentials: WeixinCredentials) -> None:
        del credentials

    async def get_updates(self, credentials: WeixinCredentials, cursor: str) -> WeixinUpdates:
        del credentials, cursor
        return await self.updates.get()

    async def get_typing_ticket(
        self, credentials: WeixinCredentials, *, recipient_user_id: str, context_token: str
    ) -> str | None:
        return None

    async def send_typing(
        self,
        credentials: WeixinCredentials,
        *,
        recipient_user_id: str,
        typing_ticket: str,
        active: bool,
    ) -> None:
        pass

    async def send_text(
        self,
        credentials: WeixinCredentials,
        *,
        recipient_user_id: str,
        context_token: str,
        client_id: str,
        text: str,
    ) -> str:
        del credentials
        self.sent_messages.append(
            {
                "recipient_user_id": recipient_user_id,
                "context_token": context_token,
                "client_id": client_id,
                "text": text,
            }
        )
        self.sent.set()
        return f"prov-msg-{client_id}"

    async def send_image(
        self,
        credentials: WeixinCredentials,
        *,
        recipient_user_id: str,
        context_token: str,
        client_id: str,
        image_bytes: bytes,
        mime_type: str,
    ) -> str | None:
        del credentials, recipient_user_id, context_token, image_bytes, mime_type
        return f"prov-img-{client_id}"

    async def download_image(
        self,
        image: WeixinInboundImage,
    ) -> tuple[bytes, str]:
        del image
        return b"", "image/png"

    async def download_images(
        self,
        images: Sequence[WeixinInboundImage],
    ) -> Sequence[tuple[bytes, str]]:
        return [await self.download_image(img) for img in images]


def weixin_configuration(connection_id: UUID) -> ChannelConnectionConfiguration:
    return ChannelConnectionConfiguration(
        connection_id=connection_id,
        provider_id="weixin_ilink",
        name="我的微信",
        character_id="default",
        principal_scope="local",
        account_key="bot-owner",
        allowed_sender_keys=["sender-user-1"],
        enabled=True,
    )
