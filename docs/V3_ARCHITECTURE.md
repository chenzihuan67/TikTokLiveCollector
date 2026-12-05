# TikTok LIVE Collector v3 architecture

## Goals

v3 separates capture, source observations, canonical business facts, lifecycle entities, health/incidents, and presentation. A failure in the GUI or canonical pipeline must not stop the proven TikTok receive/capture path.

### Data levels

0. **Evidence** – source-specific wire/RAW evidence. Never interpreted as business truth.
1. **Source event** – one authenticated/anonymous observation with immutable provenance.
2. **Canonical event** – deterministic correlation of source observations. Money events require strong identity.
3. **Entity state** – lifecycle projection such as one treasure box spanning create/result/cleanup events.
4. **Analytics/UI** – rankings, timers, history, exports.

## Sources

Production v3.2 keeps the field-tested TikTokLive 6.6.6 AUTH/ANON routes and adds an independent permissive open-source direct-WSS oracle:

- `authenticated`: TikTokLive 6.6.6 monitor-account WebSocket
- `anonymous`: isolated TikTokLive 6.6.6 anonymous evidence source
- `direct`: PirateTok live-py 0.2.0, complete 0BSD upstream package in an isolated import root

Every source runs in an independent process/runtime state. PirateTok is installed under `_runtime/piratetok_site` rather than the main site-packages because it depends on `betterproto`, while the production TikTokLive stack uses `betterproto2`. DIRECT retains every decoded upstream event in its own raw JSONL, while only treasure/envelope observations are currently promoted to Canonical business data.

## Canonical correlation

- Primary strong identity: `room_id + normalized kind + TikTok msg_id`.
- Treasure entity identity: `room_id + envelope_id`; lifecycle stays event-level.
- Gift fallback may use event-level order/log IDs. `group_id` alone is not treated as one event; streak position is included.
- Money events without a strong identity are never fuzzy-deduplicated across sources. Only the configured accounting source is projected; every observation remains in `source_events`.
- Non-money semantic fallback is deliberately conservative.
- Conflicting fields are preserved in `field_conflicts`; one source does not silently overwrite the other.

## Persistence

Each v3 session adds `session.db`:

- SQLite WAL, synchronous=NORMAL, foreign_keys=ON, busy timeout
- STRICT core tables
- one application writer
- receive-cycle batch transactions rather than one commit per event
- persistent incidents remain after recovery
- canonical revisions are stored in place with monotonically increasing revision numbers, while source evidence is immutable/replayable

The existing source CLEAN/RAW/wire files remain independently durable so `session.db` can be rebuilt by replay.

## Health semantics

`Availability` and `Integrity` are deliberately separate.

Full health requires every expected source to be healthy and no active pipeline/storage/accounting incident. A recovered incident stays visible for the entire session.

Cross-source coverage is measured only after both routes are connected, so asymmetric startup does not poison the session metric. Symmetric strong-ID coverage is:

`common_strong / max(auth_strong, anon_strong)`

Per-source coverage is also retained. Severe source skew and low coverage become incidents even when both sockets still claim to be connected.

The database-side gift accounting invariant is compared with the emitted live projection. A mismatch is a red incident rather than a silently wrong total.

## Treasure amount semantics

Treasure capture is considered business-complete only when a positive amount is observed. Receiving a cleanup-only Envelope shell is diagnostic evidence, not successful amount capture.

- Treasure entity identity: `room_id + envelope_id`.
- Lifecycle events may remain separate canonical events (for example DIRECT create and AUTH cleanup).
- Entity projection combines non-conflicting facts across those lifecycle events.
- `diamond_count`/treasure-pool amount is the operator-facing amount. Absent numeric fields remain unknown, never synthetic zero.
- `amount_source` records provenance such as `piratetok-live-py`.
- A terminal lifecycle without amount raises `TREASURE_AMOUNT_MISSING:<id>` and makes full health false even if all sockets remain connected.

## Security

- authenticated and anonymous credentials are isolated
- sessionid is never exported to session data
- localhost mutating APIs require a per-process random control token in addition to existing page-specific display/history tokens
- QR monitor-account workflow remains the normal path

## Compatibility policy

TikTokLive 7.x remains a candidate for later replay-gated transport migration. v3.4.1 does not replace the field-tested 6.6.6 AUTH/ANON transport; it adds PirateTok DIRECT alongside it so the next real treasure can be compared across independent connector families before any production transport replacement.

## Non-goals

v3 does not use an LLM to decide protocol facts, gift amount, treasure identity, or deduplication. AI may be added later only as a diagnostic/summary consumer of deterministic canonical data.

## Replay and release acceptance

`replay_v3.py` is a first-class recovery and regression tool. It rebuilds v3 canonical state from source CLEAN evidence into a new directory without modifying the original session. This is the compatibility gate for future transport/decoder upgrades.

Every runtime build also executes `self_check_v3.py` after dependencies are installed. The offline self-check covers:

- authenticated + anonymous strong-ID correlation
- money-event dedupe/accounting invariants
- treasure entity lifecycle aggregation and amount-known/amount-missing state
- PirateTok DIRECT amount enrichment (`diamondCount=600`) over cleanup-only AUTH/ANON evidence
- red `TREASURE_AMOUNT_MISSING:<id>` incident for terminal treasure entities with no amount
- recovered-incident persistence
- idempotent second replay
- SQLite `quick_check`
- canonical JSONL/CSV/XLSX export
- Unicode business content independent of console code page

The first real dual-source field capture from 2026-09-19 is part of release acceptance. Its replay produced 746 common strong IDs from 746 AUTH / 747 ANON strong observations (99.866% symmetric coverage), exact 13/4784 gift accounting on both sources, zero accounting divergence, and preserved the real anonymous `UnicodeEncodeError` as an integrity incident.

## Fault semantics

A route being usable does not make the session fully healthy. v3 distinguishes:

- **current health**: whether all required components are currently ready
- **session integrity**: whether the session has ever had a relevant incident
- **availability**: whether at least the selected business projection can continue

A recovered problem remains visible as degraded session integrity until the session ends. Normal terminal states such as `live_ended` and explicit manual stop are not faults.

## Conflict semantics

Cross-source conflicts are evidence, not something to hide with arbitrary source priority.

- descriptive/enrichment differences (for example a gift metadata source label) are recorded in `field_conflicts`
- critical money/count fields are never silently reconciled; a conflict raises `CRITICAL_FIELD_CONFLICT` and makes integrity non-healthy
- weak money identities are source-isolated and never fuzzy-deduplicated across routes

## Diagnostic bundle

`diagnostic_bundle_v3.py <session_dir>` creates a bounded support ZIP containing health/status/database/log metadata while excluding authentication/runtime browser profile material. `--include-raw` must be explicitly requested because raw/wire evidence can be large and contains viewer-generated content.

## v3.3 multi-source storage model

Multi-source reliability must not imply N permanent copies of the same evidence.
Capture remains source-local during LIVE for isolation and failure containment. After
all workers stop, exact wire payloads are content-addressed by SHA-256 and stored once
in `evidence/wire_payloads.jsonl.gz`; source observations point to those payload hashes
in `evidence/wire_observations.jsonl.gz`.

This is exact dedupe only. Source-specific payload variants remain distinct. WebSocket
pre-parse frames are consolidated with explicit source provenance but are not fuzzy
merged. SQLite `source_events` is an index rather than a second full CLEAN archive, and
`canonical_revisions` contains only superseded historical states; the current state
lives in `canonical_events`.

Compaction is post-session and transactional at the file level: originals are not
removed until shared archives are completely written and payload hashes have been
verified. Replay/import folders outside the live output tree are treated as read-only.
