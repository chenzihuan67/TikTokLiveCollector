# v3.25.7 RC3 — development status / 开发状态 / 開発状況

2026-12-18. This is a status announcement, not a GitHub release. The public source remains v3.25.2 RC until the newer source has been reviewed for public distribution and synchronized.

## Changes in the offline candidate
- Improved live control feedback, duplicate-command prevention, and separation of connection and refresh status.
- Scope-aware historical views and report generation; same-origin user detail embedding.
- Automatic legacy configuration discovery, consistent database snapshots, compatibility checks, and fail-closed migration. Existing historical facts and reconciliation rules are preserved.
- Local service security hardening, bounded moderation cache, opt-in external comment services, dependency integrity improvements.
- Existing Chinese, Japanese and English workflows are retained.

## Validation
The RC3 offline acceptance record reports 1,031 unittest passes, 2 skips, no failures; 11 independent Python checks and 16 Node scripts passed. The RC2 migration exercise covered three million synthetic historical observations; RC3 inherited that migration implementation and added targeted compatibility tests. No claim is made that an actual operator database has already been migrated.

## Outstanding acceptance
Windows installation and dependency setup, real TikTok live collection, OBS, Excel, browser visual interaction and sustained multi-instance workloads remain to be verified. Large report resource limits remain explicit. RC3 is not a certified stable release.

## Distribution
The public repository ZIP is not RC3. No private logs, credentials, viewer records or operational databases should be published. A future source release must preserve licenses, third-party source notices and reproducible integrity manifests.

中文：RC3 改善直播操作、历史查询、报告交互、安全及自动无损升级。离线验收已完成，真实 Windows、直播、OBS、Excel 和长时间运行仍待验收。本仓库当前不是 RC3 下载渠道。

日本語：RC3 は配信操作、履歴照会、レポート操作、安全性、自動移行を改善しました。オフライン試験は完了していますが、Windows 実機、実配信、OBS、Excel、長時間運用は未検証です。このリポジトリは現時点では RC3 の配布先ではありません。
