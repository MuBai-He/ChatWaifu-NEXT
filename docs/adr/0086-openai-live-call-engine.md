# ADR 0086. OpenAI Live as a call engine

- Status: Accepted for implementation
- Date: 2026-11-29

## Decision

A conversation and its media connection have different lifetimes. Keep the Runtime session, participant and scene across a call-engine replacement. The active media owner uses the existing WebRTC offer with an optional engine and replaced peer ID. The Runtime serializes replacement and joins old media cleanup before starting the new path. A call's selected engine stays with client reconnection, and hanging up restores the persistent default on the next call.

OpenAI Live uses an independent profile in Realtime configuration and reuses the write-only OpenAI credential. The profile has separate consent for continuous microphone capture and scoped conversation context. Existing Cascade and OpenAI Realtime settings retain their engine mappings. New calls use the current configuration snapshot.

## Media and conversation

Runtime owns the upstream Live primary WebSocket and its server-side sideband. Input PCM goes through the primary socket. Sideband reflection provides timestamped output PCM and transcript fragments on one session timeline. The bridge uses this reflected audio for client playback. For a bounded span of continuous audio, it stages only transcript fragments within that span. Runtime commits spoken text only when the existing WebRTC playback receipt confirms the segment. A gap in reflected samples invalidates transcript commitment for that segment. A pause closes a local playback segment and carries no claim about the model's full semantic response.

Live and Cascade share Runtime conversation, memory, skill, confirmation and task records. Live typing uses the active peer ID and a per-connection message ID. Provider tool delegation remains independent of a completed playback segment. Responses selects functions, and Runtime revalidates available tools against the current registry, invokes them through the existing Skill service, and audits outbound tool results. A connection replacement releases its pending tool waiter while Runtime retains admitted confirmation and task records. A late result may update its authorized Runtime record but cannot send audio through the old connection.

The provider does not expose a reliable mid-stream speech cancellation command on its primary WebSocket. Explicit interrupt closes the provider connection and fences its output. WebRTC recovery opens a new session from authorized, playback-confirmed history. Live sessions request `store: false`.

## Storage upgrade

The integrated branch records the GPT-Live columns as migration 52. The early
November 30 production release used migration 50 for the same SQL. Before
upgrading that release, stop the Runtime, take a consistent SQLite backup, and
run `tools/reconcile_live_migration.py` on the database. The tool recognizes
the exact early checksum and verifies the Live columns before moving its ledger
entry. The Runtime can then apply the mainline Harness migrations, including
calendar push at 50, without recreating the Live columns.

## Verification

Run the existing realtime, settings and playback suites and the Live loopback in `test_openai_realtime_integration.py`. The loopback covers model startup, continuous PCM, reflected audio, typed input deduplication and excluding a transcript fragment outside the playout range. For real provider acceptance, check sideband reflection on a primary WebSocket session, accurate calibration of the playout boundary, natural Chinese overlap, reconnect, and tool confirmation across engines on Web and the native desktop pet.

[OpenAI primary WebSocket](https://developers.openai.com/api/reference/resources/live/primary-websocket) · [OpenAI sideband WebSocket](https://developers.openai.com/api/reference/resources/live/sideband-websocket) · [Delegation and tools](https://developers.openai.com/api/docs/guides/live-delegation)
