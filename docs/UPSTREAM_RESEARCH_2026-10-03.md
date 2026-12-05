# Upstream research — 2026-10-03

## Envelope field semantics
Current public TikTok LIVE protocol definitions describe `WebcastEnvelopeMessage` with
`EnvelopeInfo.diamondCount` at field 5 and `EnvelopeInfo.peopleCount` at field 6.
Therefore Collector v3.11 treats field 5 as the treasure monetary amount and field 6 only
as headcount. They must never be added.

Reference:
- https://github.com/jwdeveloper/TikTokLiveJava/blob/master/API/src/main/proto/webcast.proto
- https://github.com/zerodytrash/TikTok-Live-Connector

## GiftPanelUpdate
Current TikTokLive 7.x documentation describes `GiftPanelUpdateEvent` as a gift panel
content update. It is not an Envelope/treasure event. v3.11 excludes it from treasure
promotion but keeps method counts as diagnostic evidence.

Reference:
- https://github.com/isaackogan/TikTokLive

## Why v3.11 keeps patched TikTokLive 6.6.6
Current upstream TikTokLive 7.x exposes a broader v3 proto event surface and uses a newer
TikTokLiveProto. The Collector's vendored 6.6.6 wheel, however, contains a field-proven
pre-parse raw websocket evidence hook. Replacing it in a production treasure-fix release
would risk losing the exact bytes needed to diagnose missing Envelope creation frames.

v3.11 therefore keeps the patched transport and moves treasure decoding into an independent
schema-light forensic layer. A future 7.x migration should first port and verify the raw
pre-parse evidence hook, then replay the existing 9/27 and 9/30 fixtures before field use.

## Field evidence
The 9/27 field bundle contains one session with a Portal Envelope cleanup for a known box
but no positive `diamondCount` creation frame in the captured websocket stream. The 9/30
bundle repeats the pattern: its short session has no Envelope; its main session contains one
Portal cleanup and zero positive amount frames. These samples establish that parser fixes alone cannot guarantee amount
recovery when the upstream lifecycle head is not delivered; the correct behavior is to
preserve exact evidence and report an upstream gap rather than synthesize a number.
