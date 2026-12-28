"""Real source lineage shared by photo recall and index rebuild tests."""

import io
import json
from datetime import UTC, datetime
from uuid import UUID, uuid4

from chatwaifu_protocol.photo_memory import SavedPhoto
from chatwaifu_runtime.persistence.database import Database
from chatwaifu_runtime.persistence.sqlite_photo_memory import SQLitePhotoMemoryRepository
from chatwaifu_runtime.photo_memory.models import PhotoSaveCandidate
from PIL import Image


def _png(color: tuple[int, int, int] | None) -> bytes:
    if color is None:
        u = uuid4().int
        color = (u % 256, (u >> 8) % 256, (u >> 16) % 256)
    img = Image.new("RGB", (1, 1), color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


async def seed_photo(
    db: Database,
    repo: SQLitePhotoMemoryRepository,
    *,
    title: str = "海边落日",
    description: str = "远处的红色灯塔，前景有两只蓝色小船",
    keywords: tuple[str, ...] = ("灯塔", "小船", "海边"),
    caption: str = "今天天气很好",
    color: tuple[int, int, int] | None = None,
) -> SavedPhoto:
    scope, character_id = "local", "ayachi_nene"
    conn_id = str(uuid4())
    gen_id = str(uuid4())
    session_id = str(uuid4())
    turn_id = str(uuid4())
    binding_id = str(uuid4())
    channel_turn_id = str(uuid4())
    now = datetime.now(UTC).isoformat()
    sc_json = json.dumps(
        {"connection_id": conn_id, "principal_scope": scope, "chat_type": "direct"}
    )

    async with db.transaction() as conn:
        await conn.execute(
            """
            INSERT INTO channel_connections (
                connection_id, provider_id, name, character_id, principal_scope,
                enabled, access_token_hash, created_at, updated_at
            ) VALUES (?, 'weixin_ilink', 'test-conn', ?, ?, 1, 'hash', ?, ?)
            """,
            (conn_id, character_id, scope, now, now),
        )
        await conn.execute(
            """
            INSERT INTO sessions (
                session_id, character_id, state,
                conversation_state, revision, next_sequence,
                created_at, updated_at
            ) VALUES (?, ?, 'ready', 'idle', 0, 1, ?, ?)
            """,
            (session_id, character_id, now, now),
        )
        await conn.execute(
            """
            INSERT INTO turns (
                turn_id, session_id, role, committed_text,
                created_at, generation_id, source_context_json
            ) VALUES (?, ?, 'user', ?, ?, ?, ?)
            """,
            (turn_id, session_id, caption, now, gen_id, sc_json),
        )
        await conn.execute(
            """
            INSERT INTO generations (
                generation_id, session_id, turn_id, state, backend_kind, started_at
            ) VALUES (?, ?, ?, 'completed', 'local', ?)
            """,
            (gen_id, session_id, turn_id, now),
        )
        await conn.execute(
            """
            INSERT INTO channel_bindings (
                binding_id, connection_id, conversation_key,
                sender_key, session_id, created_at, updated_at
            ) VALUES (?, ?, 'conv-key', 'sender-key', ?, ?, ?)
            """,
            (binding_id, conn_id, session_id, now, now),
        )
        await conn.execute(
            """
            INSERT INTO channel_turns (
                channel_turn_id, connection_id, binding_id, external_message_id,
                content_sha256, conversation_key, sender_key, principal_scope,
                session_id, turn_id, generation_id, status, accepted_at,
                created_at, updated_at
            ) VALUES (
                ?, ?, ?, 'ext-msg', 'hash', 'conv-key', 'sender-key',
                ?, ?, ?, ?, 'completed', ?, ?, ?
            )
            """,
            (
                channel_turn_id,
                conn_id,
                binding_id,
                scope,
                session_id,
                turn_id,
                gen_id,
                now,
                now,
                now,
            ),
        )

    settings = await repo.get_settings(scope, character_id)
    if not settings.retention_enabled:
        settings = await repo.update_settings(
            scope, character_id, retention_enabled=True, expected_revision=settings.revision
        )
    saved = await repo.save(
        scope,
        character_id,
        PhotoSaveCandidate(
            data=_png(color),
            mime_type="image/png",
            width=1,
            height=1,
            title=title,
            description=description,
            confidence=0.95,
            keywords=keywords,
            source_connection_id=UUID(conn_id),
            generation_id=UUID(gen_id),
        ),
        expected_revision=settings.revision,
    )
    assert saved is not None
    return saved
