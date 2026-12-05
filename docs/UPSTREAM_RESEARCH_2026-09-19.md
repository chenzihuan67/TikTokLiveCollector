# v3 upstream/reliability research baseline — 2026-09-19

This note records the external designs reviewed before the v3 architecture was frozen. It is not runtime truth; protocol behaviour must still be proven against stored captures and live field data.

## TikTok protocol implementations

### TikTokLive (Python)
- Production adapter retained in v3.4.1: pinned 6.6.6, because that exact route has field evidence in this Collector.
- 7.0.1 is the current upstream release candidate for a future adapter. Its v3 protobuf/event surface includes EnvelopeEvent plus newer access-control, notice, gift-panel and room-notification families.
- Upgrade policy: replay existing binary/wire fixtures first, shadow-live second, production cutover last.

### TikTok-Live-Connector (Node)
- v2.5.0 explicitly separates anonymous WebSocket cookies from authenticated session cookies.
- Its handling of authenticated WS failures and rate-limit response metadata is used as a design reference for source isolation and retry diagnostics.

### PirateTok
- Direct-WSS implementations are useful as an independent protocol oracle rather than an immediate production replacement.
- Its deterministic replay tests against binary WSS captures are directly reflected in `replay_v3.py` and v3's capture/replay compatibility policy.

## Data/reliability models

### SQLite WAL + STRICT
- WAL is used for concurrent local GUI/history readers with one application writer.
- STRICT tables are used for core canonical/incident state so invalid types fail loudly instead of silently changing representation.

### Idempotent/event-sourced processing
- Source evidence is immutable/replayable.
- Strong protocol/business identity is used for cross-source correlation.
- Money events without strong identity are not fuzzy merged.
- Replaying the same evidence must produce the same accounting/canonical state.

### Health semantics
- Availability and integrity are separate. A route that still works does not erase another route's failure.
- Recovered incidents remain visible for the full session.
- Connection liveness alone is insufficient; source coverage, stale heartbeat, canonical backlog, field conflict and accounting invariants can independently degrade health.

## Non-goals

- No LLM/AI output is allowed to decide gift amount, treasure identity, protocol decode or deduplication.
- No dependency is upgraded merely because it is newer; transport changes require replay/live evidence.

## v3.4.1 decision: integrate permissive DIRECT wheel instead of reimplementing it

PirateTok live-py 0.2.0 is 0BSD, requires Python >=3.11, and declares betterproto,
websockets and curl_cffi. Its public API is `TikTokLiveClient` + `EventType`, with
`await client.connect()` and builder controls such as timeout/max_retries/stale_timeout.
The upstream project describes direct TikTok WSS operation without a signing server,
API key or authentication and publishes 64 decoded event types plus replay testing.

Collector v3.4.1 therefore uses the complete upstream wheel in a dedicated import root
instead of copying selected internals into the TikTokLive process. This preserves an
independent oracle and avoids betterproto/betterproto2 module contamination. All decoded
DIRECT events are retained as evidence, while only treasure/envelope events are promoted
into Canonical until cross-source behavior is field-proven.
