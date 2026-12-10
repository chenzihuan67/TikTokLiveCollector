# Report Center / 报告中心 / レポートセンター — v3.25.0

## 中文
从旧版完整解压至新目录，停播退出旧程序后运行 RUN_ME.cmd；首次安装需联网下载既有依赖。备份旧 config、数据库及档案，在新版核对路径。不要删除旧版；回滚时退出新版并打开旧目录的启动器。无需迁移数据库。

主界面「历史与用户 → 报告中心」：选择主播，选择指定场次、单场精确时间、跨场次时间范围或自由多场次（可裁剪），预览并冻结，选择语言，生成，再下载。多选可附各场独立报告。开始含、结束不含，JST；冻结快照有效期5分钟。下载后可取消释放任务。部分来源不可读时要检查警告；不能把未观察到的数据当成零。报告金币不代表收入或积分。

仅报告中心采用新模块；实时采集、历史、旧导出、MCA、投屏等保持原入口。普通规模可按需导出；极大规模宜停播后导出。最多扫描250,000条有效礼物事件，预计渲染单元格超过1,200,000拒绝并提示缩小范围；长表每100,000行分表、矩阵每120种礼物分表。资源上限不默默截断。超限使用原有CSV或分范围导出。单实例同一时间一个任务；关闭/取消及超时释放。保护首页、查询、说明；查询输入可编辑，数据表可筛选排序。无 AI 或在线模型参与。

## 日本語
旧版を終了し、ZIPを新しいフォルダーに完全展開して RUN_ME.cmd を実行してください。初回セットアップは既存依存パッケージの取得にインターネットが必要です。config、履歴DB、アーカイブのバックアップを保存し、パスを確認してください。DBの移行は不要です。旧版は残しておき、戻す場合は新版を終了して旧版を起動してください。

履歴・ユーザーのナビゲーションから「レポートセンター」を開き、配信者と範囲（指定配信、配信内の時間、配信横断期間、任意の複数配信）を指定し、確認・固定、言語選択、生成、ダウンロードの順に操作します。時刻はJSTで開始を含み終了を含みません。固定スナップショットは5分間有効です。取得できなかったデータはゼロとみなしません。コインは実収入ではありません。従来の出力機能はそのままです。大量のデータは配信終了後の出力を推奨します。25万有効ギフトレコードまたは見積120万セルを超える場合は範囲を分割してください。長表は10万行、マトリクスは120種類単位で分割。AIや外部サービス不要。

## English
Stop the old Collector, extract the entire ZIP to a new folder and run RUN_ME.cmd. The first setup uses the existing online dependency installation. Back up config, history DB and archives; confirm configured paths. No DB migration is required. Keep the old folder for rollback.

Open Report Center from History & Users. Choose a broadcaster and one of four scope modes: single session, within-session time range, cross-session interval, or arbitrary selected sessions with optional time clipping. Preview and freeze, choose language, generate and download. Time boundaries are JST, start inclusive/end exclusive. The snapshot expires after five minutes. Observed gift coins are not actual revenue; unobserved intervals are not confirmed zero activity. Existing exports remain available. Large exports should run after a live stream. Requests above 250,000 valid scanned gift events or estimated 1,200,000 render cells fail explicitly; split the scope or use the existing CSV path. Long tables split at 100,000 rows, matrix columns at 120 gift types. No AI or extra online service.

Qualification: Linux offline regression and actual local HTTP API tested with a Windows Collector import stub. Physical Windows setup, live capture under load, browser interaction and Microsoft Excel interaction still require field testing. This is a complete source-distribution release candidate, not a prebuilt Windows executable.
