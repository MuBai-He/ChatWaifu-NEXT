"""Occurrence identities and receipts, shared by Runtime projections and native sync."""

import hashlib
import json
from datetime import UTC, datetime
from uuid import NAMESPACE_URL, UUID, uuid5

import aiosqlite
from chatwaifu_protocol.base import JsonObject
from chatwaifu_protocol.harness import ReminderOccurrence, WorkItem

_TERMINAL = {"dismissed", "snoozed", "completed", "cancelled"}


async def _rows(c: aiosqlite.Connection, sql: str, args: tuple[object, ...]) -> list[aiosqlite.Row]:
    return list(await c.execute_fetchall(sql, args))


async def _save(c: aiosqlite.Connection, item: ReminderOccurrence) -> None:
    await c.execute(
        (
            "INSERT INTO harness_reminders VALUES(?,?,?,?,?,?) ON CONFLIC"
            "T(occurrence_id) DO UPDATE SET state=excluded.state,payload="
            "excluded.payload"
        ),
        (
            str(item.occurrence_id),
            item.owner,
            item.work_item_id,
            int(item.scheduled_at.timestamp() * 1000),
            item.state,
            item.model_dump_json(),
        ),
    )


async def project_reminder_in(c: aiosqlite.Connection, work: WorkItem) -> JsonObject | None:
    now = datetime.now(UTC)
    rows = await _rows(
        c,
        "SELECT payload FROM harness_reminders WHERE owner=? AND work_item_id=?",
        (work.owner, work.work_item_id),
    )
    current = [ReminderOccurrence.model_validate_json(row[0]) for row in rows]
    active = (
        work.target_id is None
        and work.reminder_policy != "none"
        and work.remind_at is not None
        and work.state
        not in {
            "completed",
            "cancelled",
            "rejected",
            "proposed",
        }
    )
    identifier = (
        uuid5(
            NAMESPACE_URL,
            (
                f"reminder:{work.owner}:{work.work_item_id}:"
                f"{int(work.remind_at.timestamp() * 1000)}:{work.primary_device_id}"
            ),
        )
        if active and work.remind_at
        else None
    )
    for old in current:
        if old.occurrence_id != identifier and old.state not in _TERMINAL:
            await _save(
                c,
                old.model_copy(
                    update={
                        "state": "completed" if work.state == "completed" else "cancelled",
                        "updated_at": now,
                    }
                ),
            )
    if identifier is None or work.remind_at is None:
        return None
    old = next((value for value in current if value.occurrence_id == identifier), None)
    fingerprint = hashlib.sha256(
        json.dumps(
            work.model_dump(
                mode="json",
                include={
                    "title",
                    "details",
                    "starts_at",
                    "ends_at",
                    "due_at",
                    "due_date",
                    "remind_at",
                    "primary_device_id",
                },
            ),
            sort_keys=True,
        ).encode()
    ).hexdigest()
    item = (
        old.model_copy(
            update={
                "work_revision": old.work_revision
                if old.content_fingerprint == fingerprint
                else work.revision,
                "content_fingerprint": fingerprint,
                "updated_at": now,
            }
        )
        if old
        else ReminderOccurrence(
            occurrence_id=identifier,
            owner=work.owner,
            work_item_id=work.work_item_id,
            work_revision=work.revision,
            content_fingerprint=fingerprint,
            scheduled_at=work.remind_at,
            primary_device_id=work.primary_device_id,
            state="scheduled" if work.primary_device_id else "waiting_device",
            updated_at=now,
        )
    )
    await _save(c, item)
    return json.loads(item.model_dump_json())


async def _current_plan(
    c: aiosqlite.Connection, owner: str, device: str, record_id: str, revision: int
) -> ReminderOccurrence | None:
    # Use the committed projection, never origin fields supplied by a client. A raw
    # source with copied reminder metadata cannot acknowledge another work item.
    rows = await _rows(
        c,
        """
        SELECT r.payload, h.payload
        FROM knowledge_records r
        JOIN harness_projections p ON p.owner=r.owner AND p.record_id=r.record_id
                                  AND p.record_revision=r.revision
        JOIN harness_reminders h ON h.owner=p.owner AND h.work_item_id=p.work_item_id
          AND h.occurrence_id=json_extract(r.payload,'$.origin.reminder_occurrence.occurrence_id')
        WHERE r.owner=? AND r.record_id=? AND r.revision=? AND r.deleted=0
          AND r.kind IN ('todo','event') AND r.confirmed=1
        """,
        (owner, record_id, revision),
    )
    if not rows:
        return None
    origin = json.loads(rows[0][0])["origin"]
    plan = origin["reminder_occurrence"]
    item = ReminderOccurrence.model_validate_json(rows[0][1])
    if (
        origin.get("source_type") != "agent_harness"
        or origin.get("work_item_id") != item.work_item_id
        or plan.get("primary_device_id") != device
        or str(item.primary_device_id) != device
        or type(plan.get("work_revision")) is not int
        or plan["work_revision"] != item.work_revision
    ):
        return None
    return item


async def native_receipt_in(
    c: aiosqlite.Connection,
    owner: str,
    device: UUID,
    receipt: JsonObject,
    *,
    record_id: str,
    revision: int,
) -> None:
    item = await _current_plan(c, owner, str(device), record_id, revision)
    identifier = receipt.get("occurrence_id")
    if item is None or identifier != str(item.occurrence_id):
        return
    state = receipt.get("state")
    if state not in {
        "accepted",
        "presented",
        "dismissed",
        "snoozed",
        "completed",
        "blocked",
        "outcome_unknown",
    }:
        return
    observed = receipt.get("observed_at")
    when = (
        datetime.fromtimestamp(float(observed) / 1000, UTC)
        if isinstance(observed, (int, float))
        and 0 <= observed <= datetime.now(UTC).timestamp() * 1000 + 300000
        else datetime.now(UTC)
    )
    inserted = await c.execute(
        "INSERT OR IGNORE INTO harness_reminder_receipts VALUES(?,?,?,?,?)",
        (identifier, str(device), str(state), when.isoformat(), datetime.now(UTC).isoformat()),
    )
    # Preserve the receipt ledger without letting an offline retry undo a
    # presentation or a terminal decision for the same occurrence.
    if not inserted.rowcount or (item.presented_at is not None and state not in _TERMINAL):
        return
    if state == "accepted" and item.state not in {"scheduled", "waiting_device"}:
        return
    updates: dict[str, object] = {"updated_at": datetime.now(UTC)}
    if state == "presented":
        updates["presented_at"] = when
    if state in {"dismissed", "snoozed", "completed"}:
        updates["acknowledged_at"] = when
    # Late delivery is recorded as a fact without reviving an invalid occurrence.
    if item.state not in _TERMINAL:
        updates["state"] = state
    await _save(c, item.model_copy(update=updates))


async def accept_download_in(
    c: aiosqlite.Connection, owner: str, device: str, record_id: str, revision: int
) -> None:
    item = await _current_plan(c, owner, device, record_id, revision)
    if (
        item is None
        or item.state == "cancelled"
        or item.accepted_work_revision >= item.work_revision
    ):
        return
    now = datetime.now(UTC)
    item = item.model_copy(
        update={
            "accepted_work_revision": item.work_revision,
            "accepted_at": now,
            "state": "accepted" if item.state in {"scheduled", "waiting_device"} else item.state,
            "updated_at": now,
        }
    )
    await _save(c, item)
