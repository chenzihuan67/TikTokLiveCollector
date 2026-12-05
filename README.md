# TikTok LIVE Collector

Windows portable live-event collection and historical analytics tool.

## Project background and customization

I came up with the idea for this project after joining the live-streaming industry as a live-stream operator. It began as a spontaneous idea inspired by practical needs encountered on the job, rather than as a general-purpose commercial product.

Every live-streaming team has different workflows and requirements. If you have specific needs of your own, feel free to adapt, extend or modify the source code to suit them, subject to the applicable open-source licenses. Contributions and ideas are welcome.

## Features
- Live event collection and local historical storage
- Cross-session audience analytics and member notification overlays
- MCA Excel report import and evidence-based reconciliation
- Local configurable storage and optional source integrations

## Getting started
Extract the archive and run `RUN_ME.cmd` on Windows. Initial setup downloads dependencies into the package-local runtime. Enter your own LIVE account in the dashboard. For MCA import, choose your own report directory. See `README_FIRST.txt` for detailed instructions.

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

**Release status:** Public source release v3.24.0. Windows live acceptance and complete dependency compliance review are not yet verified. This is a source distribution with a Windows bootstrap, not a prebuilt offline executable.

[日本語](README.ja.md) · [中文](README.zh-CN.md)
