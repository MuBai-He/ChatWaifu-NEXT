# ADR 0090. Keep source versions, approvals and model projections independent

Proposed for review with the Runtime 56 and Android 0.6.17 changes.

## Context

A phone upload, an extraction receipt, a human decision, a vector and an alarm
acknowledgement have different lifetimes. Replaying one as proof of another can
duplicate work or reintroduce revoked evidence. A user may want to synchronize a
private archive while all background providers are offline.

## Decision

Keep SQLite authoritative. Retain the source identity and version across the
phone, Runtime and graph worker. Synchronization, extraction ownership, review,
index jobs and delivery each track their own progress. Runtime migrations 53–56
extend the existing contract. The two processes must run the same release.

- Owner-only archive reads are distinct from data passed to a model or channel.
  Local-only mode prevents inbox extraction and remote background projections.
  Owner-channel lookup requires a separate grant. A broker read grant cannot
  override these restrictions.
- Treat withdrawal as revocation. Replace the live record with a tombstone,
  fence older work and scrub derived copies in one transaction. Retain historical
  source bytes in the private version store until explicit forgetting. A
  self-contained policy quote can survive only on independently verified
  remaining evidence. Preserve manual review as a distinct decision.
- Large messages use versioned page checkpoints. A checkpoint records coverage
  and contains no text. Only a fully processed source version receives a receipt.
  A failed input, an unavailable model and an empty valid response are distinct.
- Maintain a second FTS5 projection for confirmed objects. The full archive is
  still searchable by its owner. Authorship, quoted subject, event time and
  consent each require separate checks. Proposed graph edges stay reviewable.
  The answer generator receives only confirmed edges with selected evidence.
- Keep reusable embeddings partitioned by their input contract and provider
  route. Raw vector distances never cross spaces. Content or policy changes
  invalidate derived data. The graph has a separate single active fingerprint
  and requires a guarded rebuild on an incompatible change.

## Consequences

The extra indexes increase database size and migration time. A local snapshot
and a coordinated restore of Runtime, worker and storage are required for a
downgrade. Offline cleanup of a disconnected external index is deferred. Source
checks block access immediately once the revocation reaches Runtime. Disabling
providers cannot recall bytes already sent.

Reprocessing history, adding a model, switching graph spaces and enabling
external actions remain independent operator decisions. See the
[operations guide](../operations/personal-knowledge-map.md).
