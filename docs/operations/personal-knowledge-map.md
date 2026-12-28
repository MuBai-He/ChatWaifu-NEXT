# Personal knowledge map operations

The canonical store is Runtime SQLite, introduced in migration 48 and extended through 56.
Graphiti 0.30.2 / Neo4j Community is a
rebuildable index, never the authority for user edits, exclusions or forgotten records.
The Android 0.6.17 client uses schema 10. See [ADR 0090](../adr/0090-memory-source-lifecycle.md).

## Private archive first

Set these values explicitly in the shared server configuration before starting
either process for an offline archive. Inspect environment overrides as well.

```toml
[knowledge]
enabled = true
local_only = true
allow_owner_channel_lookup = false
```

The phone may still synchronize allowed records with its configured Runtime.
The owner can search the archive locally. Background extraction, remote
embedding, model summaries, inbox tool export and graph processing stay paused.
Foreground chat has its own route. This switch does not disconnect the machine.
Explicit owner lookup on a paired direct channel is separately configurable.
Keep it off unless the channel itself is approved for receiving excerpts.

On startup verify `GET /v1/personal-information/status` reports `local_only`,
no model readiness and `supports_source_withdrawal`. A missing capability must
leave withdrawal operations on the phone. An excluded room is fenced locally
before sync. A withdrawal revokes the current source and its dependent lookup
paths while retaining the historical private source version. Explicit forget
also scrubs the archived text in Runtime. Neither operation edits WeChat.

## Entry points

- Web: `/knowledge`, also linked from Settings → Memory. Existing Runtime authentication applies.
- Android: Settings → Personal knowledge map → enable synchronization / open map.
- The native viewer reuses the saved backend connection, then obtains a 15-minute HttpOnly cookie
  scoped to `/v1/knowledge`. It has no Root or general Runtime bridge and cannot mint another cookie.
- `/knowledge-assets/` serves the compiled map shell from `knowledge.web_dir`. Build using
  `pnpm --filter @chatwaifu/web build:knowledge`; the normal Web build remains `build`.
- The Runtime Skill `knowledge.search` is read-only, interruptible, permission-broker controlled and
  bound to the trusted private owner session. It does not accept a caller-supplied identity.

## Worker and limits

Install the pinned optional adapter with
`uv sync --all-packages --extra knowledge --locked`. The default Runtime can keep
the feature disabled without loading Graphiti; the graph worker needs this extra
and an operator-configured Neo4j service.

Run the independent worker from the same release and state configuration as Runtime:

```sh
.venv/bin/python tools/knowledge_worker.py --config /path/to/runtime.toml --env /path/to/server.env
```

Use a separate user service with `UMask=0077`, `Nice=10`, one CPU and a memory limit. The worker
holds an exclusive lock beside the configuration file and claims durable leased jobs. It never
starts chat, voice, channel delivery or a reminder scheduler. New/recent records precede old
history. Historical indexing defaults to 100 bounded source episodes per day, Asia/Shanghai;
`knowledge.history_daily_limit` adjusts the limit and `knowledge.history_enabled=false` pauses
historical indexing while new records and deletion cleanup continue. Restart the worker after
configuration changes. Android's history switch separately pauses uploads of older raw history.
Historical bulk upload uses Wi-Fi; recent data, confirmed objects and pending edits use the saved
connection. Android's 30-second intake window and 15-minute compensation job are OS-scheduled.

`GET /v1/knowledge/status` separates synchronized records, indexed records, pending/failed jobs and
received cursors. Record responses include per-object phone application receipts. A received cursor
alone does not assert that a changed reminder was applied. The phone acknowledges after committing
local changes and reconciling OS alarms. Offline conflicts retain both versions.

Use one worker with one slot initially. Only an explicit `--concurrency 2` or
`--concurrency 3` enables parallel work across rooms. A legacy
`CW2_KNOWLEDGE_CONCURRENCY` other than 1 stops normal processing until it is
removed or overridden explicitly. Local-only mode exits before claiming jobs.
Only a single worker can rebuild. `--rebuild --reuse-vectors` opts into exact
compatible reuse. A route change requires a worker restart.

Failed jobs are retried with bounded backoff. The map retries up to 20 failed
jobs per action, prioritizing removals. Sensitive jobs stay held outside that
queue. Exclusion
and forgetting immediately fence queries once committed to Runtime; mobile changes await network
synchronization. Local exclusion fences uploads immediately and requests prompt policy sync.
Confirmed records and raw local WeChat text have separate lifecycles. Knowledge forgetting does
not delete the independent Root archive.

## Rebuild and recovery

Stop the normal worker, keep its lock exclusive, and run:

```sh
.venv/bin/python tools/knowledge_worker.py --config /path/to/runtime.toml --env /path/to/server.env --rebuild
```

Rebuild copies canonical relations, labels, review states and exact evidence versions into Neo4j;
it does not ask a model to rewrite previously reviewed facts. Excluded/forgotten evidence is omitted.
Edits during rebuild invalidate it; retry after synchronizing/pausing incoming edits. While rebuilding,
semantic graph lookup degrades to canonical lexical evidence. An embedding-model change also blocks
mixed vector-space reads until rebuild succeeds. Interrupted rebuilds keep this guard active.

Before a deployment, stop Runtime/worker briefly and make a SQLite backup plus protected copies of
`runtime.toml` and `server.env`. Preserve model-secret files, channel routes and prior release links.
An older Runtime cannot open a newer schema. Restore the matching pre-migration database
and both binaries together. Never log bearer tokens, model keys, source bodies or
Neo4j credentials. Pin the Neo4j image digest and opt out of automatic image replacement.

## Upgrade checks and rollback

1. Stop both consumers and pause device sync. Record the commit, dependency lock
   hashes, APK version and signer, database schema, policy epochs, ownership,
   outstanding operations and device cursors. Preserve the prior APK and a
   consistent device backup. Use SQLite backup or an equivalent coherent
   snapshot including committed WAL writes. Keep secrets and backups private.
2. Rehearse on an isolated copy with dispatch and network access disabled.
   Run the migrations twice. Check `PRAGMA quick_check` and
   `PRAGMA foreign_key_check`, compare source versions, review queues, FTS
   counts, pending withdrawals and applied receipts. Allow additional disk for
   SQLite indexes and WAL. Upgrade Runtime first, then the matching worker
   binary. Leave the graph service stopped in local-only mode.
3. Install the matching signed APK only after confirming capabilities. Check a
   fixed cutoff twice across lock, charging and reconnection. Compare allowed
   text with unselected, staged and confirmed versions separately. Verify an
   interrupted acknowledgement, exclusion, withdrawal and lost receipt. A
   zero-length outbox alone cannot establish complete coverage.
4. To audit the pilot, attach a read-only inbox snapshot as `appstate` to the
   matching collector snapshot. Run `tools/agent/memory_pilot_scope.sql` in
   SQLite list mode and pipe it directly to
   `python tools/agent/audit_memory_pilot.py --database COPY.db --phone-scope -`.
   Only aggregates and digests are emitted. A complete room-disjoint sample
   establishes metadata coverage. Human labels and an isolated approved model
   are still required to assess extraction quality.
5. For any later authorized model trial, start with synthetic fixtures. Run
   `python tools/evaluate_memory_retrieval.py --check` with and without
   `--local-hash`. This is a wiring control. Measure semantic quality and
   latency separately. Keep external delivery disabled. Compare one room,
   several rooms and a bounded batch before expanding. Reconcile outcomes
   by source version, keep deferred or failed rows visible and stop on any
   unauthorized disclosure, duplicate action or unexplained receipt.
6. On failure stop writers, preserve the new state separately and restore the
   earlier matched version in isolation. Reconcile post-backup edits,
   exclusions, withdrawals, ownership and pending actions before reconnecting
   a client. Never use a cursor reset to replay historical actions. Keep the
   old phone offline if it cannot represent outstanding withdrawals.

## Prior acceptance evidence

- Real Chinese structured extraction and Voyage multilingual semantic ordering passed on isolated
  server fixtures. Production message data was not used for those probes.
- Source → durable queue → Graphiti → cited answer → canonical rebuild → cancellation update →
  exclusion was exercised with actual configured models and Neo4j. Fixtures were cleaned up.
- Runtime regression suite covers auth, lifecycle, sync CAS, replay, source versions, source-policy
  fences, forgetting, viewer scoping and per-object receipts.
- Android JVM/native SQLite tests cover process reopen, source revision retries, offline conflict
  resolution, remote reschedule/cancel, exclusion and schema 4 → 5 preservation.
- Browser tests use clearly synthetic fixtures at desktop and phone widths, including a build with
  no Runtime credential, so the native viewer cannot accidentally fall into the connection chooser.
- Physical installation, preserved user data, actual HTTPS browsing, Root intake and OS reminder
  reconciliation are separate gates recorded in the delivery ledger. Do not infer them from builds.

Formal CW2 memory enters through `TemporalMemoryGraph` with its own provenance and namespace.
Imported inbox sources do not impersonate user chat turns. Existing formal memories remain managed
by the original memory controls; inbox-confirmed memories/work/events are editable through sync.
