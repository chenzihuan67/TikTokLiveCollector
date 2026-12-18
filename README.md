# TikTok LIVE Collector

> **Development update — 2026-12-18:** v3.25.7 RC3 is the current offline-tested field-test candidate, not yet published on GitHub. This branch and its Download ZIP still contain v3.25.2 RC. See the [RC3 development status](docs/DEVELOPMENT_STATUS_v3.25.7_RC3.md) for changes and outstanding acceptance gates. Do not treat this repository ZIP as RC3.

Windows portable live-event collection and historical analytics tool.

## Project background and customization

I came up with the idea for this project after joining the live-streaming industry as a live-stream operator. It began as a spontaneous idea inspired by practical needs encountered on the job, rather than as a general-purpose commercial product.

Every live-streaming team has different workflows and requirements. If you have specific needs of your own, feel free to adapt, extend or modify the source code to suit them, subject to the applicable open-source licenses. Contributions and ideas are welcome.

## Features
- Live event collection and local historical storage
- Cross-session audience analytics and member notification overlays
- MCA Excel report import and evidence-based reconciliation
- Local configurable storage and optional source integrations
- Deterministic multilingual Excel gift reports across sessions and time ranges

## Installation and first run (Windows)

1. Open the [repository](https://github.com/chenzihuan67/TikTokLiveCollector), choose **Code → Download ZIP**, and extract the entire ZIP into a new writable folder. Do not run files from inside the ZIP or copy only the Python files.
2. Double-click `RUN_ME.cmd`. On first launch the bootstrap checks the release files and prepares portable Python 3.12.10 and dependencies in `_runtime/`. Internet access is required for initial downloads; no separate system Python, Node.js or SQLite installation is needed for the core application.
3. Wait for the local browser dashboard to open. It uses a loopback address and a dynamically assigned port. Choose Chinese, English or Japanese in the top bar.
4. Under **Instance management → Data paths**, confirm the archive destination. Use **History database** to choose the history database file and archive scan folders independently. A new installation can use the portable defaults.
5. Enter the target broadcaster's `@username` or TikTok LIVE URL in the top bar and click **Start collection**. For a first test, use an authorized live room and check the status and incoming events before relying on the statistics.

## Typical live workflow

| Task | What to do |
| --- | --- |
| Before a stream | Check available disk space, target account, storage paths and connection status. Anonymous collection is available by default; configure an authorized monitoring account under Instance management only if you need the authenticated route. |
| During a stream | Use Overview and the individual event pages for comments, gifts, joins, likes, shares, follows, treasure boxes and other observed events. Open status details to see each route's health; use Integrity to inspect collection evidence. |
| End a stream | Click Stop and save. Choose a complete stop if you are finished, or save this session and wait for the next LIVE to monitor the next distinct room. Allow finalization to finish before moving files or exiting. |
| Review a stream | Open History to browse archived sessions; use Audience overview for cross-session analysis after historical data has been imported. |

The target broadcaster and the optional monitoring/login account are separate settings. Optional routes can be enabled under **Instance management → Optional sources**; save changes for the next session. Node-based routes require running `PREPARE_NODE_SOURCES.ps1` separately. They are not required for normal collection. Availability depends on platform/network conditions, and a disconnected optional route does not necessarily mean the core collector has failed.

## Historical analysis and viewer lookup

- Open **History database**, select the SQLite file and one or more archive roots, then start a scan. Existing archives are read without being rewritten. The first scan can take time; subsequent scans skip unchanged files. Large imports are best tested outside a live production session.
- Use **Audience overview** to browse cross-session rankings and open an individual viewer's history (User 360). Inspect events and source evidence rather than assuming all visits were captured. Filter and paginate when reviewing large histories.
- Records are linked by stable TikTok UID where supported; nicknames and handles can change. “First observed” means first in the imported dataset, not necessarily first-ever attendance. An unknown price or unobserved event is not zero.
- Use **Gift catalog → Update now** to refresh gift information. If the request fails, check the network and existing cache; coverage and localized names are not guaranteed.

## Member notification overlay

1. Open **Member display** in the sidebar. Set the minimum level, visit categories (unrecorded, returning, frequent, long absence), lookback window, repeat-entry rules and enabled event triggers. The default trigger is a genuine join; other events are opt-in.
2. Import the relevant historical archives first. The overlay queries history before presenting a card; by default, a failed history lookup suppresses the notification instead of inventing a visit classification.
3. Configure language, text, colors, background opacity, window dimensions and content scale. Click **Open transparent member display** and move the native window to the desired monitor. Enable the positioning frame when resizing transparent edges.
4. Run the built-in single-viewer and six-viewer simulation before a stream; adjust duration, scrolling and layout. Simulated events do not enter live statistics or the historical database. Test actual Windows multi-monitor/DPI and OBS capture locally before production use.

## Optional MCA Excel report reconciliation

Open **MCA history ledger**, enter your own report root folder and select Scan and update. Review the report coverage, account rankings, original report rows and unresolved issues. MCA report scanning may pause while LIVE collection is active.

Collector observations and MCA reports are different evidence sources. In v3.24.0, unconfirmed @account amounts remain separate from UID-attributed amounts. Only supported same-room/session observations or valid manually documented links are used for attribution. Do not link accounts solely because nicknames match, and do not simply add overlapping totals. The ledger reports evidence-supported contribution floors rather than guaranteed lifetime totals.

## Updating, backup and disk usage

- Stop collection and close the old instance before upgrading. Extract a complete new copy into a different folder; keep the old copy until the new version works.
- Back up the old `config/`, original archives and history/MCA databases while they are not being written. If migrating settings, copy the old config into the new folder and verify the configured data path, history database path and archive roots in the dashboard before importing. Do not delete old data simply because a new version starts.
- The default history file is `data/history/collector_history.sqlite3`; an explicitly configured location takes precedence. The MCA database is adjacent to the history database. Runtime and viewer data are local and should not be uploaded to the repository.
- After a session is finalized, the default storage policy trims general full raw captures while retaining session SQLite, canonical/CLEAN events, targeted treasure/protocol evidence and CSV/Excel output. For authorized diagnostic sessions that require full raw preservation, set `TLC_KEEP_FULL_RAW=1` before launch and plan for extra disk usage.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| Startup reports missing file or SHA256 mismatch | Re-download and fully extract the matching source version; do not bypass the integrity check or mix versions. |
| First-time setup fails | Check network access, available storage and folder permissions. Read `install_error.log` and `build_error.log` in the application folder. |
| Offline self-check fails | Inspect `self_check_last.log`; keep the complete release tree and report the error with the version. |
| No live events | Check that the target is correct and currently live, inspect status details and route failures, and verify your network. Not all rooms or event types are guaranteed to be observable. |
| History or ranking is empty | Check the database path, archive roots, import completion, target account and date filters; allow the ranking snapshot to finish. |
| Overlay is empty or misplaced | Use simulation, verify the level/trigger/history settings, enable the positioning frame and inspect `logs/member_native_startup_error.log` if the native window fails to start. |
| MCA totals differ | Check coverage, duplicate or overlapping reports, source evidence and confirmed UID links in the ledger. |

For bug reports, open a [GitHub issue](https://github.com/chenzihuan67/TikTokLiveCollector/issues) with the version, Windows version, reproducible steps and sanitized error messages. Never attach credentials, cookies, real viewer records or private reports. For historical release notes, see [README_FIRST.txt](README_FIRST.txt) and the [v3.25.2 changelog](CHANGELOG_v3.25.2.txt).

## How the local databases work

| Storage | What it records |
| --- | --- |
| Per-session `session.db` | Each collector route can observe the same interaction. `source_events` keeps the route-level observations, `canonical_events` holds the merged events, and `canonical_sources` links each merged event back to its evidence. A gift seen on two routes can therefore appear once in the event timeline. |
| Cross-session `collector_history.sqlite3` | A background importer reads session archives without changing them. It records the file in `source_files`, the import version in `revisions`, and each source line plus its parsed fields in `observations`. An unchanged file is skipped on a normal scan. A changed file becomes active only after its new revision finishes importing. The database path and archive folders are configurable. |
| Audience history and rankings | Reports group observations by TikTok UID and retain observed handles and nicknames as aliases. Analytics prefers canonical events and falls back to eligible clean events for older sessions. Rankings use a published snapshot per target account. A rebuild becomes visible as a unit. First and last seen refer to the imported history. |
| Optional MCA Excel reports | A sibling `*.mca.sqlite3` database keeps report hashes, worksheet rows and account-link evidence. Reconciliation accounts for overlapping gift evidence and reports a supported contribution floor. |

The archive browser also builds a temporary SQLite index for filtering and paging. Real databases and captures stay on the operator’s machine. Implementation details are in [session storage](v3_store.py), [history import](history_database.py), [audience analysis](audience_analytics.py) and [MCA reconciliation](mca_history.py).

## Privacy and licensing
Do not commit runtime data, account credentials or viewer records. Use only data and access methods you are authorized to use. This project is not affiliated with TikTok. The bundled modified TikTokLive wheel retains its original AGPL-3.0 license and additional permissions. Its editable Python source and rebuild script are included in `vendor/`; see `vendor/SOURCE_NOTICE.md`. Original Collector code is licensed under AGPL-3.0-only. Third-party components retain their respective licenses. See `THIRD_PARTY_NOTICES.txt`.

**Release status:** Public source release candidate v3.25.2 RC. Windows live acceptance and complete dependency compliance review are not yet verified. This is a source distribution with a Windows bootstrap, not a prebuilt offline executable.

[日本語](README.ja.md) · [中文](README.zh-CN.md)

## Report Center (v3.25.2 RC)

Open **Report Center** from the main navigation. Select the broadcaster and one session, a clipped session, a cross-session time range, or arbitrary sessions with optional time clipping. Preview to freeze the data, then generate a combined Excel workbook in Chinese, Japanese, English, or all three; individual session workbooks are optional. The V3.5.2 report provides an overview, sender lookup, rankings, two-way gift details, paginated quantity and coin matrices, source evidence, room/session comparisons, time trends and quality checks. Existing exports remain available.

The default report time zone can be saved and overridden; local calendar-day aggregation and human-readable times follow the selected zone. Original timestamps are preserved for audit. Legacy screens retain their original time convention. Repeat senders across platform rooms, local dates and collection sessions are distinct metrics. Known treasure-protocol limitations are classified separately from gift-data risks. Observed coins are not guaranteed platform coverage or actual payout. Large jobs have explicit resource limits; narrow the scope or use the original CSV export. Prefer generating large reports after a stream.

See [Report Center guide](docs/REPORT_CENTER_v3.25.2.md), [release notes](docs/RELEASE_v3.25.2.md) and [v3.25.2 changelog](CHANGELOG_v3.25.2.txt). Windows installation, real Excel/browser interaction and sustained live-load acceptance remain outstanding.
