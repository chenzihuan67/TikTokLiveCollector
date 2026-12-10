# TikTok LIVE Collector v3.25.2 RC

This is a source release candidate, not a certified Windows binary.

## Changes since v3.24.0
- v3.24.1: incremental live-list updates and scroll-position handling.
- v3.25.0: independent Report Center; single session, clipped session, cross-session range and arbitrary session selection; Excel reports in Chinese, Japanese and English.
- v3.25.1: human-readable times, selectable report time zone, calendar-day aggregation, historical scope filtering, data-quality flags, matrix navigation and formula/chart caches.
- v3.25.2: separate repeat-sender statistics by platform room, local date and collection session; room comparison, classified collection-quality information and resource bounds.

Existing capture, history and export functions remain available. Reports are generated locally without an AI service. Select a report scope, freeze a preview, then generate the desired language(s); separate session reports are optional. The default report time zone can be saved and overridden; legacy screens have not all migrated.

Known treasure-protocol limitations remain separate from gift-data risks. Reported coins reflect observed records and do not establish platform coverage or actual payout. Historical sources remain read-only. Large reports may exceed explicit resource limits; use smaller ranges or the original CSV export.

The private RC recorded 243 passing automated tests, two skipped and zero failures. Windows installation, live-load and Excel/browser end-to-end acceptance remain outstanding. Public-source packaging must be verified separately. Keep runtime data, credentials and viewer records local.

