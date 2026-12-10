# 报告中心 V3.5.1

从原有报告中心选择账号、单场/场内时间/跨场时间/自由多选（可附时间范围）。报告默认使用现有 Collector 日本时间，亦可选 IANA 时区。筛选开始包含、结束不包含；夏令时不存在或歧义的本地时间需另选明确边界。报告的自然日与月依据所选时区。生成后时区固定，不改写历史数据。预览、冻结、选择中日英、生成、下载操作与旧版一致。

首页记录请求范围、实际覆盖范围、采集会话及平台房间数量。报表标题区注明时区，普通字段使用 Excel 日期时间；原始事件时间及采集时间文本保留用于追溯。长期报告有自然日/月趋势及小时/5分钟明细。未观察区间不是零活动。矩阵按 40 种礼物分表，保留全局合计、分表小计和链接。同名不同ID的礼物区分。初始查询结果与图表有缓存，选择其他粉丝依靠 Excel 公式重算。

报告读取原有归档或只读历史库及在播快照。源档案完整性状态和记录的近期异常仅表示已知质量，不代表平台无遗漏。范围内归一化前有效输入的确定性指纹不是完整档案 SHA256；源数据不可用及缺失状态明确标示。独立场次报告在各场内去重，合并报告跨场去重，两者合计可能不相等。

日文占位符拒绝进入名称学习；已存在污染读取时过滤，旧字典及历史档案不破坏性改写。中文使用参考译名，非官方名称。保留英文源名。

Report timezone: follows the existing program's Japan time unless overridden. The report uses selected local time for filters and calendar bins. Source timestamps remain available for tracing. Known collection gaps and unverified coverage are explicitly reported. Large reports may be rejected by resource guards rather than silently truncated.

レポートのタイムゾーンは既定でプログラムの日本時間に従います。別のタイムゾーンも指定できます。集計期間と暦日は指定タイムゾーンに基づきます。元のイベント時刻を保持し、既知の収集欠落や未確認の状態を表示します。
