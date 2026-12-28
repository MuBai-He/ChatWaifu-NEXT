"""Reproduce a 1,000-source pilot from offline, same-cutoff snapshots.

    python tools/agent/audit_memory_pilot.py --database snapshot.db --phone-scope scope.gz

Feed memory_pilot_scope.sql output as plain text, a .gz file or stdin (-).
Legacy four-column rows support gap accounting only: a digest alone proves no
revision. Only the aggregate JSON leaves this process. Return 1 for an incomplete
sample, 2 for invalid input. Never opens a Runtime, model client or write connection.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import heapq
import json
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path

QUOTAS = {"d": 200, "p": 400, "f": 200, "u": 200}
_DIGEST = re.compile(r"[0-9a-f]{24}")
# Only identifiers cross the SQLite hash function. Text stays inside SQLite.
_SOURCES = """
WITH conflicts AS (
    SELECT DISTINCT record_id FROM knowledge_conflicts WHERE owner='local' AND state='open'
)
SELECT digest(r.record_id),digest(r.room_id),r.revision,length(json_extract(r.payload,'$.text')),
    json_extract(r.payload,'$.sent_by_owner'),json_extract(r.payload,'$.occurred_at'),
    CASE WHEN r.deleted<>0 OR json_extract(r.payload,'$.deleted') IS NOT 0
           OR json_extract(r.payload,'$.origin.withdrawn') IS 1 THEN 'withdrawn_or_deleted'
         WHEN p.excluded=1 THEN 'excluded'
         WHEN c.record_id IS NOT NULL THEN 'conflict'
         WHEN r.updated_at>=:cutoff OR json_extract(r.payload,'$.occurred_at')>=:cutoff
              THEN 'after_cutoff'
         WHEN v.payload IS NOT r.payload OR r.revision<1
           OR json_extract(r.payload,'$.revision') IS NOT r.revision
           OR json_extract(r.payload,'$.record_id') IS NOT r.record_id
           OR json_extract(r.payload,'$.room_id') IS NOT r.room_id
           OR json_extract(r.payload,'$.kind') IS NOT 'source'
           OR json_extract(r.payload,'$.state') IS NOT 'active'
           OR json_extract(r.payload,'$.origin.source_type') IS NOT 'wechat_root'
           OR json_array_length(r.payload,'$.source_refs') IS NOT 0
           OR json_type(r.payload,'$.text') IS NOT 'text' THEN 'invalid_source' END
FROM knowledge_records r
LEFT JOIN knowledge_versions v ON v.owner=r.owner AND v.record_id=r.record_id
                                AND v.revision=r.revision
LEFT JOIN knowledge_policies p ON p.owner=r.owner AND p.room_id=r.room_id
LEFT JOIN conflicts c ON c.record_id=r.record_id
WHERE r.owner='local' AND r.kind='source'
"""


@dataclass(frozen=True, slots=True)
class Source:
    key: str
    room: str
    revision: int
    state: str
    chars: int
    group: bool
    sent_by_owner: bool = False
    utc_day: int = 0


def _digest(value: str) -> str:
    return hashlib.sha3_256(value.encode()).hexdigest()[:24]


def _phone(lines: Iterable[str], gaps: Counter[str]) -> tuple[dict[str, Source], int, int | None]:
    index: dict[str, Source | str] = {}
    cutoff = epoch = None
    for line in lines:
        if cutoff is not None or len(line) > 256:
            raise ValueError("unexpected scope row")
        fields = line.rstrip("\r\n").split("|")
        if fields[0] == "meta" and len(fields) in (7, 8):
            cutoff = int(fields[1])
            epoch = int(fields[7]) if len(fields) == 8 and fields[7] else None
            continue
        if len(fields) not in (4, 6):
            raise ValueError("invalid scope format")
        key, state, chars, room, *version = fields
        if key == "-":
            gaps["unsynced"] += 1
        elif not _DIGEST.fullmatch(key) or state not in (*QUOTAS, "x"):
            raise ValueError("invalid source metadata")
        elif key in index:
            gaps["duplicate_rows"] += 1
            index[key] = "ambiguous_source"
        elif state == "x":
            index[key] = "phone_blocked"
        elif not version or int(version[0]) < 1:
            index[key] = "unverified_version"
        elif not _DIGEST.fullmatch(room) or version[1] not in ("0", "1"):
            index[key] = "unverified_room"
        else:
            index[key] = Source(key, room, int(version[0]), state, int(chars), version[1] == "1")
    if not cutoff or cutoff < 0:
        raise ValueError("missing cutoff")
    gaps.update(x for x in index.values() if isinstance(x, str))
    return {k: v for k, v in index.items() if isinstance(v, Source)}, cutoff, epoch


def _split(sample: list[Source], seed: int) -> tuple[list[Source], list[Source]]:
    # Solve the nearest whole-room subset to 30%. At most 1,001 attainable sizes.
    rooms = Counter(s.room for s in sample)
    paths: dict[int, tuple[int, str]] = {0: (0, "")}
    for room in sorted(rooms, key=lambda r: _digest(f"{seed}:{r}")):
        for total in list(paths):
            paths.setdefault(total + rooms[room], (total, room))
    options = [n for n in paths if 0 < n < len(sample)]
    size = min(options, key=lambda n: abs(10 * n - 3 * len(sample)), default=0)
    blind: set[str] = set()
    while size:
        size, room = paths[size]
        blind.add(room)
    return [s for s in sample if s.room not in blind], [s for s in sample if s.room in blind]


def _summary(rows: list[Source]) -> dict[str, object]:
    manifest = hashlib.sha256()
    for s in sorted(rows, key=lambda item: item.key):
        manifest.update(f"{s.key}:{s.room}:{s.revision}:{s.state}\n".encode())
    return {
        "count": len(rows),
        "rooms": len({s.room for s in rows}),
        "strata": Counter(s.state for s in rows),
        "group": sum(s.group for s in rows),
        "sent_by_owner": sum(s.sent_by_owner for s in rows),
        "utc_days": len({s.utc_day for s in rows}),
        "long_over_3000_chars": sum(s.chars > 3000 for s in rows),
        "manifest_sha256": manifest.hexdigest(),
    }


def audit(database: Path, lines: Iterable[str], seed: int) -> dict[str, object]:
    gaps: Counter[str] = Counter()
    phone, cutoff, epoch = _phone(lines, gaps)
    pools: dict[str, list[Source]] = defaultdict(list)
    path = database.resolve(strict=True)
    if not path.is_file():
        raise ValueError("expected a local database")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("BEGIN")
        db.create_function("digest", 1, _digest, deterministic=True)
        owner = db.execute(
            "SELECT policy_epoch FROM knowledge_owners WHERE owner='local'"
        ).fetchone()
        if not owner or epoch is None or epoch < 0 or epoch != owner[0]:
            gaps["unverified_policy"] += len(phone)
        else:
            for key, room, revision, chars, sent, occurred, reason in db.execute(
                _SOURCES, {"cutoff": (cutoff + 1) * 1000}
            ):
                source = phone.pop(key, None)
                if source is None:
                    continue
                if reason:
                    gaps[reason] += 1
                elif (room, revision, chars) != (source.room, source.revision, source.chars):
                    gaps["version_mismatch"] += 1
                elif (
                    not 0 < chars <= 64_000
                    or sent not in (0, 1)
                    or not isinstance(occurred, int)
                    or occurred < 0
                ):
                    gaps["invalid_metadata"] += 1
                else:
                    pools[source.state].append(
                        replace(source, sent_by_owner=bool(sent), utc_day=occurred // 86_400_000)
                    )
            gaps["missing_runtime"] += len(phone)
    sample: list[Source] = []
    for state, n in QUOTAS.items():
        sample.extend(
            heapq.nsmallest(
                n, pools[state], key=lambda s: (_digest(f"{seed}:{s.key}:{s.revision}"), s.key)
            )
        )
    development, blind = _split(sample, seed)
    return {
        "schema_version": 1,
        "script_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "seed": seed,
        "cutoff_unix_s": cutoff,
        "policy_epoch": epoch,
        "quota": QUOTAS,
        "population": {k: len(pools[k]) for k in QUOTAS},
        "shortfalls": {k: max(0, n - len(pools[k])) for k, n in QUOTAS.items()},
        "gaps": gaps,
        "selected": _summary(sample),
        "development": _summary(development),
        "blind": _summary(blind),
        "complete": len(sample) == sum(QUOTAS.values()) and bool(blind),
    }


def _read(path: str) -> Iterator[str]:
    if path == "-":
        yield from sys.stdin
        return
    with (
        gzip.open(path, "rt", encoding="ascii")
        if path.endswith(".gz")
        else open(path, encoding="ascii") as lines
    ):
        yield from lines


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--phone-scope", required=True)
    parser.add_argument("--seed", type=int, default=20261228)
    args = parser.parse_args()
    try:
        result = audit(args.database, _read(args.phone_scope), args.seed)
    except (sqlite3.Error, OSError, EOFError, ValueError, OverflowError):
        print('{"error":"invalid_snapshot_or_metadata"}', file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0 if result["complete"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
