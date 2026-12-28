"""Synthetic SQLite-to-summary probes. No devices, providers or personal sources."""

import gzip
import hashlib
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from chatwaifu_runtime.persistence.knowledge_migration import KNOWLEDGE_MIGRATION

from tools.agent.audit_memory_pilot import audit, main


def _sha3(value: str, bits: int) -> bytes:
    assert bits == 256
    return hashlib.sha3_256(value.encode()).digest()


def _snapshot(path: Path, *, blocked: bool = False) -> list[str]:
    """Exercise the actual scope SQL, including a split long message."""
    with closing(sqlite3.connect(":memory:")) as phone, closing(sqlite3.connect(path)) as db:
        db.executescript(KNOWLEDGE_MIGRATION)
        db.execute("INSERT INTO knowledge_owners(owner,policy_epoch) VALUES('local',7)")
        phone.create_function("sha3", 2, _sha3)
        phone.executescript("""
            ATTACH ':memory:' AS appstate;
            CREATE TABLE messages(account_id,msg_id,talker,created_at,content,type,is_send);
            CREATE TABLE appstate.knowledge_meta(space,key,value);
            INSERT INTO appstate.knowledge_meta VALUES('s','cursor',1),('s','epoch',7);
            CREATE TABLE appstate.conversation_exclusions(account_id,talker);
            CREATE TABLE appstate.source_snapshots(
                account_id,msg_id,talker,content,base_ref,revision);
            CREATE TABLE appstate.queued_sources(
                ref,base_ref,revision,segment,source_json,state,created_at);
            CREATE TABLE appstate.knowledge_sources(
                space,account_id,msg_id,content,source_json,ids);
            CREATE TABLE appstate.knowledge_rooms(
                space,room_id,account_id,talker,remote_excluded,desired,operation);
            CREATE TABLE appstate.knowledge_shadow(space,id,revision,payload,conflict_id);
            CREATE TABLE appstate.knowledge_outbox(space,id);
        """)
        for i in range(1000):
            key, room = f"source:{i}", f"room:{i % 20}"
            talker = room + ("@chatroom" if i % 2 else "")
            text = "SYNTHETIC_ONLY" + ("长" * 3000 if i == 0 else "")
            sent = i % 3 == 0
            payload = json.dumps(
                dict(
                    record_id=key,
                    room_id=room,
                    revision=1,
                    state="active",
                    deleted=False,
                    kind="source",
                    occurred_at=10,
                    text=text,
                    sent_by_owner=sent,
                    source_refs=[],
                    origin={"source_type": "wechat_root"},
                )
            )
            db.execute(
                "INSERT INTO knowledge_records VALUES('local',?,'source',?,1,0,0,?,10)",
                (key, room, payload),
            )
            db.execute("INSERT INTO knowledge_versions VALUES('local',?,1,?,10)", (key, payload))
            source = dict(talker=talker, is_send=int(sent), created_at=10)
            phone.execute("INSERT INTO messages VALUES('a',?,?,10,?,1,?)", (i, talker, text, sent))
            if i < 20:
                phone.execute(
                    "INSERT INTO knowledge_rooms VALUES('s',?,'a',?,0,NULL,NULL)", (room, talker)
                )
            phone.execute(
                "INSERT INTO knowledge_sources VALUES('s','a',?,?,?,?)",
                (i, text, json.dumps(source), json.dumps([key])),
            )
            phone.execute("INSERT INTO knowledge_shadow VALUES('s',?,1,?,NULL)", (key, payload))
            if i >= 800:
                continue
            phone.execute(
                "INSERT INTO source_snapshots VALUES('a',?,?,?,?,1)", (i, talker, text, key)
            )
            for part, start in enumerate(range(0, len(text), 3000)):
                data = json.dumps(dict(source, content=text[start : start + 3000]))
                status = "done" if i < 200 else "pending" if i < 600 else "failed"
                phone.execute(
                    "INSERT INTO queued_sources VALUES(?,?,1,?,?,?,10)",
                    (f"{key}:{part}", key, part, data, status),
                )
        if blocked:
            phone.execute("UPDATE queued_sources SET state='leased' WHERE base_ref='source:7'")
            phone.execute("UPDATE messages SET type=10000 WHERE msg_id=9")
        db.commit()
        phone.commit()
        sql = (Path(__file__).parents[1] / "agent/memory_pilot_scope.sql").read_text()
        return ["|".join(map(str, row)) for stmt in sql.split(";") for row in phone.execute(stmt)]


def test_reproducible_private_split(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    database = tmp_path / "synthetic.db"
    rows = _snapshot(database)
    assert len(rows) == 1001 and rows[-1].startswith("meta|")
    scope = tmp_path / "scope.gz"
    with gzip.open(scope, "wt") as file:
        file.write("\n".join(rows))
    before = database.read_bytes()
    monkeypatch.setattr(
        sys, "argv", ["pilot", "--database", str(database), "--phone-scope", str(scope)]
    )
    assert main() == 0
    output = capsys.readouterr().out
    assert not any(
        x in output for x in ["SYNTHETIC_ONLY", "source:", "room:", rows[0].split("|")[0]]
    )
    report = json.loads(output)
    assert report == audit(database, [*reversed(rows[:-1]), rows[-1]], 20261228)
    assert report["selected"]["strata"] == {"d": 200, "p": 400, "f": 200, "u": 200}
    assert report["selected"]["group"] == 500
    assert report["selected"]["sent_by_owner"] == 334
    assert report["selected"]["long_over_3000_chars"] == 1
    assert report["development"]["count"] == 700 and report["blind"]["count"] == 300
    assert report["development"]["rooms"] + report["blind"]["rooms"] == 20
    assert database.read_bytes() == before and set(tmp_path.iterdir()) == {database, scope}


def test_exclusions_duplicates_version_and_epoch_gaps(tmp_path: Path) -> None:
    path = tmp_path / "synthetic.db"
    rows = _snapshot(path, blocked=True)
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            INSERT INTO knowledge_policies VALUES('local','room:0',1,1,'');
            UPDATE knowledge_records SET deleted=1 WHERE record_id='source:1';
            INSERT INTO knowledge_conflicts VALUES('x','local','source:2','{}',1,'open',0);
            DELETE FROM knowledge_versions WHERE record_id='source:3';
        """)
    lookup = {line.split("|")[0]: line for line in rows}

    def pick(i: int) -> str:
        return lookup[hashlib.sha3_256(f"source:{i}".encode()).hexdigest()[:24]]

    assert hashlib.sha3_256(b"source:9").hexdigest()[:24] not in lookup
    lines = [pick(i) for i in range(5)] + [
        pick(4),
        pick(5).replace("|1|1", "|2|1"),
        "|".join(pick(6).split("|")[:4]),
        pick(7),
        pick(8),
        rows[-1],
    ]
    report: dict[str, Any] = audit(path, lines, 42)
    assert report["complete"] is False
    assert report["selected"]["count"] == 1 and report["blind"]["count"] == 0
    assert report["shortfalls"] == {"d": 199, "p": 400, "f": 200, "u": 200}
    for gap in (
        "excluded",
        "withdrawn_or_deleted",
        "conflict",
        "invalid_source",
        "duplicate_rows",
        "unverified_version",
        "phone_blocked",
        "version_mismatch",
    ):
        assert report["gaps"][gap] == 1
    for meta in ("meta|100|1|1|0|1|0", "meta|100|1|1|0|1|0|5"):
        blocked: dict[str, Any] = audit(path, [pick(8), meta], 42)
        assert blocked["gaps"]["unverified_policy"] == 1 and not blocked["complete"]
    with pytest.raises(ValueError):
        audit(path, lines[:-1], 42)
