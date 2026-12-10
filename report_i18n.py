"""Report Center and workbook text. Data/identities are never translated."""
SHEETS={
'zh':['直播总览','粉丝查询','粉丝排行','粉丝送礼明细','礼物排行','礼物送礼人','礼物数量矩阵','礼物金币矩阵','送礼事件','数据说明','场次明细'],
'ja':['配信概要','送信者検索','送信者ランキング','送信者別ギフト','ギフトランキング','ギフト別送信者','個数マトリクス','コインマトリクス','ギフト記録','データ定義・品質','配信別集計'],
'en':['Overview','Sender Lookup','Sender Ranking','Gifts by Sender','Gift Ranking','Senders by Gift','Quantity Matrix','Coin Matrix','Gift Events','Data Notes','Session Breakdown']}
# zh | ja | en. Common labels also used by UI. Explicit language fallback is EN.
WORDS='''报告中心|レポートセンター|Report Center
直播礼物分析报告|LIVEギフト分析レポート|Live Gift Analytics Report
礼物总价值（金币）|ギフト総額（コイン）|Gift value (coins)
已识别送礼人数|識別済み送信者数|Identified senders
收到礼物总个数|受取ギフト総個数|Gift units received
已识别礼物种类|識別済みギフト種類数|Identified gift types
排名|順位|Rank
昵称|ニックネーム|Nickname
账号|アカウント|Account
金币|コイン|Coins
金币占比|コイン構成比|Coin share
礼物个数|ギフト個数|Gift units
礼物种类|ギフト種類|Gift types
累计金币占比|累積コイン構成比|Cumulative coin share
采集记录数|取得記録数|Captured records
首次送礼 JST|初回送信 JST|First gift JST
最后送礼 JST|最終送信 JST|Last gift JST
用户ID|ユーザーID|User ID
活跃5分钟区间数|送信のある5分区間数|Observed 5-minute bins
礼物|ギフト|Gift
单价（金币）|単価（コイン）|Unit price (coins)
个数|個数|Units
个人金币占比|個人コイン構成比|Share of sender coins
礼物ID|ギフトID|Gift ID
英文源名|英語ソース名|Source English name
名称来源|名称の出典|Name provenance
送礼人数|送信者数|Identified senders
日文源名状态|日本語ソース名の状態|Source Japanese name status
该礼物金币占比|当該ギフトのコイン構成比|Share of gift coins
平台事件时间 JST|プラットフォーム時刻 JST|Platform event time JST
采集时间 JST|取得時刻 JST|Capture time JST
消息ID|メッセージID|Message ID
日文源名|日本語ソース名|Source Japanese name
房间ID|ルームID|Room ID
采集场次ID|収集セッションID|Collector session ID
平台事件时间 UTC|プラットフォーム時刻 UTC|Platform event time UTC
原始事件时间戳|元イベント時刻|Raw event timestamp
原始采集时间（文本）|元取得時刻（テキスト）|Raw capture time (text)
统计时间 JST|集計時刻 JST|Accounting time JST
时间来源|時刻の出典|Time source
平台事件|プラットフォームイベント|Platform event
采集回退|取得時刻への代替|Capture fallback
来源|データソース|Source
行号|行番号|Source row
合计|合計|Total
已采集快照；不代表完整直播结算。金币不等于实际收入。|取得済みのスナップショット。配信全体の確定値や実収入ではありません。|Captured snapshot only; not a complete live settlement or actual revenue.
固定快照。可筛选、排序、查询；不要编辑数据，重新生成可更新。|固定スナップショット。絞り込み・並べ替え・検索が可能。データは編集せず再出力してください。|Fixed snapshot. Filter, sort and look up; regenerate instead of editing data.
贡献集中度／三个维度|貢献集中度／3つの視点|Concentration / three dimensions
前10位送礼者|上位10人の送信者|Top 10 senders
单价1,000金币及以上|単価1,000コイン以上|Unit price ≥ 1,000 coins
最高相邻10分钟区间|最大の連続10分区間|Peak adjacent 10-minute window
峰值仅基于已取得记录，非连续覆盖不能验证。|ピークは取得記録のみ。連続した取得範囲は未確認です。|Peak uses observed records only; continuous coverage is unverified.
送礼者 TOP 5 · 金币排序|送信者 TOP 5・コイン順|Top 5 senders · coins
礼物 TOP 5 · 金币排序|ギフト TOP 5・コイン順|Top 5 gifts · coins
平均金币／已识别送礼者|識別済み送信者の平均コイン|Mean coins / identified sender
金币中位数／已识别送礼者|識別済み送信者の中央値|Median coins / identified sender
前3位送礼者金币占比|上位3人のコイン構成比|Top 3 sender coin share
累计贡献曲线|累積貢献曲線|Cumulative contribution
礼物数量与金币构成|ギフト個数とコイン構成|Gift units and coin composition
单价区间|単価区分|Unit price band
数量占比|個数構成比|Unit share
时间趋势（已采集记录）|時系列（取得済み記録）|Trend (captured records)
区间开始 JST|区間開始 JST|Bin start JST
无有效礼物记录|有効なギフト記録なし|No eligible gift records
不适用|対象外|N/A
选择送礼者|送信者を選択|Select sender
选择昵称和账号，查看该用户实际送出的礼物。|ニックネームとアカウントを選ぶと送信ギフトを表示します。|Choose a nickname and account to view that sender's gifts.
未选择或未找到|未選択・該当なし|Not selected / not found
个人金币|個人コイン|Sender coins
返回总览|概要へ戻る|Back to overview
每行是一位送礼者；按金币降序，等额并列。|1行1人。コイン降順、同額は同順位。|One row per sender; coins descending, ties share rank.
每行是一位送礼者的一种礼物。|1行は送信者とギフトの組み合わせ。|One row per sender and gift.
每行一种礼物；各礼物去重人数不能直接相加。|1行1ギフト。ギフト別送信者数は単純加算できません。|One row per gift; distinct sender counts are not additive.
筛选礼物即可反查送礼者。|ギフトで絞り込むと送信者を確認できます。|Filter by gift to find senders.
空白或短横线表示没有已采集记录，不代表平台没有活动。|空欄・ダッシュは取得記録なし。配信活動ゼロとは限りません。|Blank/dash means no captured record, not necessarily no platform activity.
每行一条已计入礼物事件；记录数不等于点击次数。|1行は集計対象のギフト記録。記録数はクリック回数ではありません。|One included gift record per row; record count is not click count.
元数据|メタデータ|Metadata
统计范围|集計範囲|Scope
主播|配信者|Streamer
模式|モード|Mode
冻结时间 JST|スナップショット時刻 JST|Snapshot time JST
请求开始 JST|指定開始 JST|Requested start JST
请求结束 JST（不含）|指定終了 JST（含まない）|Requested end JST (exclusive)
报告版本|レポート版|Report version
软件版本|ソフトウェア版|Software version
质量检查|品質確認|Quality checks
数据字典|データ辞書|Data dictionary
警告与限制|警告と制約|Warnings and limits
来源场次|対象セッション|Source sessions
状态|状態|Status
起始 JST|開始 JST|Start JST
结束 JST|終了 JST|End JST
有效|有効|Valid
缺失|欠落|Missing
异常|異常|Invalid
参考译名|参考訳|Reference translation
英文回退|英語代替|English fallback
源名称|ソース名|Source name
本地目录|ローカルカタログ|Local catalog
未知用户（未归并）|不明ユーザー（未統合）|Unknown sender (not merged)
未知礼物（未归并）|不明ギフト（未統合）|Unknown gift (not merged)
指定场次|配信指定|Single session
指定时间|配信内の期間指定|Session time range
跨场次时间范围|複数配信の期間指定|Cross-session time range
多场次选择|配信を複数選択|Selected sessions
读取完成|読込完了|Read
部分数据|一部データ|Partial
不可用|利用不可|Unavailable
正在采集|収集中|Live
已完成 canonical|完了 canonical|Finalized canonical
旧版 CLEAN 回退|旧版 CLEAN 代替|Legacy CLEAN fallback
数量核对差额|個数照合差|Quantity reconciliation delta
金币核对差额|コイン照合差|Coin reconciliation delta
无法验证采集完整性|取得完全性は未確認|Capture completeness unverified
重复记录（已排除）|重複記録（除外済み）|Duplicate records excluded
冲突记录（已隔离）|競合記録（隔離済み）|Conflicting records excluded
无效记录（已排除）|無効記録（除外済み）|Invalid records excluded
缺失用户ID|ユーザーID欠落|Missing user ID
缺失礼物ID|ギフトID欠落|Missing gift ID
时间回退记录|時刻代替記録|Time fallback records
日文源名缺失或异常|日本語名欠落・異常|Missing/invalid Japanese source name
身份无法确认|識別未確認|Unverified event identity
不可读来源|読込不可ソース|Unreadable sources
不可将各场次送礼人数相加；合并时按稳定用户ID重新去重。|配信別送信者数は加算不可。統合時はユーザーIDで再集計します。|Session sender counts are not additive; combined counts deduplicate stable user IDs.
礼物金币 = 事件实际单价 × 数量；变价显示范围。|コイン＝記録単価×個数。価格変動時は範囲表示。|Coins = historical event unit price × quantity; price changes show a range.
排名按金币降序并列；累计占比基于固定排序。|コイン降順、同額同順位。累積比率は固定順序。|Rank by coins with ties; cumulative shares use fixed ordering.
仅统计已采集礼物，宝箱、点赞、积分与实际收入不计入。|取得済みギフトのみ。宝箱・いいね・ポイント・実収入は含みません。|Only captured gifts; excludes treasure boxes, likes, points and actual revenue.
开始含、结束不含；无记录不等于无活动。|開始を含み終了を含まない。記録なしは活動なしを意味しません。|Start inclusive, end exclusive; no records does not imply no activity.
未识别用户与礼物分别保留，不按昵称或翻译合并。|未識別のユーザー・ギフトは別々に保持し、名称では統合しません。|Unknown users/gifts remain separate; names are not identity keys.
中文名称为参考译名，不代表官方确认。|中国語名は参考訳であり公式確認済みではありません。|Chinese names are reference translations, not verified official names.
报告为固定快照；源文件及历史数据库保持只读。|固定スナップショット。元ファイルと履歴DBは読み取り専用です。|Fixed snapshot; source archives and history DB remain read-only.
源名称状态|ソース名の状態|Source name status
打开完整明细|全明細を開く|Open full detail
返回 Collector|Collector に戻る|Back to Collector
刷新场次|配信一覧を更新|Refresh sessions
搜索场次|配信を検索|Search sessions
全选筛选结果|絞り込み結果を全選択|Select filtered results
清除选择|選択を解除|Clear selection
选择报告语言|レポート言語|Report language
三语全部|3言語すべて|All three languages
同时生成各场次独立报告|配信別レポートも出力|Also export separate session reports
预览并冻结范围|範囲を確認・固定|Preview and freeze range
生成报告|レポート生成|Generate report
取消／释放|キャンセル・解放|Cancel / release
下载|ダウンロード|Download
可选时间裁剪|任意の期間絞り込み|Optional time clipping
时间使用 JST，开始含、结束不含。|時刻はJST、開始を含み終了を含まない。|JST; start inclusive, end exclusive.
报告只读取已有数据，不改变采集设置。|既存データのみを読み、収集設定は変更しません。|Read existing data only; collection settings are unchanged.
加载中|読込中|Loading
准备完成|準備完了|Ready
失败|失敗|Failed
生成中|生成中|Generating
读取中|読込中|Reading
已选场次|選択済み配信|Selected sessions
今日|今日|Today
昨日|昨日|Yesterday
本周|今週|This week
本月|今月|This month
已采集阶段数据|取得済み途中データ|Partial captured snapshot
全部可用时间|利用可能な全期間|All available time
自动适配粒度|集計粒度の自動調整|Adaptive chart interval
历史数据库快照|履歴DBスナップショット|History DB snapshot
已计入首条记录 JST|集計対象の初回記録 JST|First included record JST
已计入末条记录 JST|集計対象の最終記録 JST|Last included record JST
查询快照有效期5分钟，过期需重新预览。|確認済みスナップショットは5分間有効です。期限後は再確認してください。|Preview snapshots expire after five minutes; preview again if needed.
内容大小|表示倍率|Display scale
无法生成：超出单次报告资源限制，请缩小范围或使用原有CSV导出。|1回のレポートの資源上限を超えました。範囲を狭めるか既存のCSV出力を使用してください。|Report resource limit exceeded; narrow the scope or use the existing CSV export.
请选择正确的时间范围。|正しい期間を指定してください。|Select a valid time range.
请选择场次。|配信を選択してください。|Select a session.
没有符合条件的场次。|該当する配信がありません。|No matching sessions.
没有可读取的来源。|読込可能なソースがありません。|No readable sources.
任务已过期，请重新预览。|タスクの期限切れです。再確認してください。|Task expired; preview again.
已有报告任务，请完成或取消后重试。|別のレポート処理中です。完了またはキャンセル後に再試行してください。|A report job is already running. Finish or cancel it, then retry.
来源已变化，请刷新并重新预览。|ソースが変化しました。更新して再確認してください。|Source changed; refresh and preview again.
文件数量过多，请缩小范围。|ファイル数が多すぎます。範囲を狭めてください。|Too many report files; narrow the scope.
取消成功|キャンセル済み|Cancelled
开始日期筛选|開始日で絞り込み|Filter from date
结束日期筛选|終了日で絞り込み|Filter through date
最新场次优先|新しい配信から|Newest first
最早场次优先|古い配信から|Oldest first
人员贡献分布|送信者の貢献分布|Sender contribution distribution
分组|区分|Group
前3位|上位3人|Top 3
第4–10位|4～10位|Ranks 4–10
其他|その他|Others
未识别|未識別|Unidentified
金币区间|コイン区間|Coin range
已识别人数|識別済み人数|Identified count
累计金币|累積コイン|Cumulative coins
区间状态|区間状態|Interval status
有记录・覆盖未验证|記録あり・範囲未確認|Records observed; coverage unverified
未观察到记录|取得記録なし|No observed records
首尾区间可能不完整|先頭・末尾区間は不完全な可能性|Edge interval may be incomplete
已识别人数按稳定用户ID去重；未识别记录单独列出。|識別済み人数はユーザーIDで重複除外。未識別記録は別集計。|Identified counts use stable user IDs; unidentified records are separate.
跨场次记录的峰值为观察值，连续覆盖未核实。|配信横断ピークは観測値。連続取得は未確認。|Cross-session peak is observed only; continuous coverage unverified.

报告时区|レポートのタイムゾーン|Report time zone
跟随程序默认时区|プログラムの既定時刻に従う|Follow program default
日本时间|日本標準時|Japan Standard Time
中国时间|中国標準時|China Standard Time
协调世界时|協定世界時|Coordinated Universal Time
时区无效，请重新选择。|タイムゾーンが無効です。選び直してください。|Invalid time zone; choose again.
此时间在夏令时切换时重复或不存在，请改选无歧义的时间。|夏時間切替により指定時刻が重複または存在しません。別の時刻を指定してください。|This local time is ambiguous or nonexistent due to a clock change; select an unambiguous time.
请求范围|指定範囲|Requested range
实际礼物记录范围|ギフト記録の実際の範囲|Observed gift-record range
纳入采集会话|対象取得セッション|Included capture sessions
有礼物记录的会话|ギフト記録のある取得セッション|Sessions with gift records
已识别平台直播间|識別済み配信ルーム|Identified platform rooms
采集完整性|取得完全性|Capture integrity
源档案标记不完整|元データは不完全と記録|Source marked incomplete
源档案标记完整|元データは完全と記録|Source marked complete
在播快照|配信中のスナップショット|In-progress snapshot
未验证|未確認|Unverified
已记录近期异常|記録された直近の異常|Recorded recent incidents
采集异常|取得異常|Capture incident
采集完整性异常会话|取得完全性に異常があるセッション|Sessions marked incomplete
采集完整性未验证会话|取得完全性が未確認のセッション|Sessions with unverified integrity
重复事件时间不一致|重複イベントの時刻不一致|Duplicate timestamp disagreements
权威时间位于请求范围外|確定優先時刻が指定範囲外|Authoritative timestamps outside requested range
时间冲突优先有效平台时刻，再按来源优先级。|時刻の競合は有効なプラットフォーム時刻、次にソース優先順位で解決。|Resolve time conflicts by valid platform timestamps, then source precedence.
范围内有效候选事件指纹 SHA-256|範囲内の有効な候補イベント SHA-256|SHA-256 of valid in-scope candidate events
历史数据库时间为观察范围，不是官方开播及结束时间。|履歴DBの時刻は観測範囲であり、公式の配信開始・終了時刻ではありません。|History DB bounds describe observations, not official broadcast times.
分表小计|分割表の小計|Part subtotal
全部礼物合计|全ギフト合計|All-gift total
前一分表|前の分割表|Previous part
后一分表|次の分割表|Next part
时间明细|時間別明細|Time detail
按日期|日別|By date
按月|月別|By month
按小时|時間別|Hourly
5分钟|5分|5 minutes
自然日|暦日|Calendar day
自然月|暦月|Calendar month
细粒度统计保留在时间明细页。|詳細な集計は時間別明細シートに保持しています。|Fine-grained statistics remain in Time detail.
按选定时区的自然日／月分组。|選択したタイムゾーンの暦日・暦月で集計。|Grouped by calendar day/month in the selected time zone.
多会话回访送礼者|複数取得セッションで送信した人|Senders in multiple capture sessions
多会话回访比例|複数取得セッションでの送信率|Multi-session sender share
独立数据对账|独立データ照合|Independent reconciliation
对账结果|照合結果|Reconciliation result
通过|一致|Pass
事件数量|イベント件数|Event count
事件金币|イベントコイン|Event coins
事件个数|イベント個数|Event units
用户汇总|送信者集計|Sender aggregation
礼物汇总|ギフト集計|Gift aggregation
用户礼物组合|送信者・ギフト組合せ|Sender–gift pairs
双向明细|双方向明細|Bidirectional detail
数量矩阵|個数マトリクス|Quantity matrix
金币矩阵|コインマトリクス|Coin matrix
时间分组|時間区分|Time groups
场次汇总|セッション集計|Session aggregation
源事件身份|元イベント識別|Source event identity
实际单价|実際の単価|Actual unit price
已识别用户人数|識別済み送信者数|Identified senders
已识别礼物数量|識別済みギフト種類数|Identified gift types
查询索引|検索インデックス|Lookup index
选定范围|指定範囲|Selected scope
源标记完整也不代表平台数据绝对完整。|元データの完全性表示はプラットフォーム上の全件取得を保証しません。|A complete source flag does not prove all platform events were captured.
各会话独立去重，场次独立报告之和可能大于合并报告。|各取得セッション内で独立して重複を除外します。個別レポートの合計は統合版を上回る場合があります。|Separate reports deduplicate within each session; their sum may exceed the combined report.
采集会话不等于平台直播间。|取得セッションとプラットフォームの配信ルームは異なります。|Capture sessions are not the same as platform live rooms.
时区偏移|UTCオフセット|UTC offset
平台事件时间 UTC|プラットフォーム時刻 UTC|Platform event time UTC
原始追溯字段可展开查看。|元データ追跡用の列は展開して確認できます。|Expand hidden raw trace columns when needed.
礼物ID区分同名礼物|同名ギフトはIDで区別|Same-name gifts are distinguished by ID

'''
TRANS={}
for row in WORDS.strip().splitlines():
    if not row.strip():continue
    a,b,c=row.split('|');TRANS[a]=(a,b,c)
# Legacy translation keys retain their identifiers; visible labels follow the report zone.
for key in list(TRANS):
    if ' JST' in key:TRANS[key]=tuple(x.replace(' JST','') for x in TRANS[key])
TRANS['时间使用 JST，开始含、结束不含。']=('时间使用选定时区，开始含、结束不含。','指定タイムゾーンを使用し、開始を含み終了を含みません。','Selected time zone; start inclusive, end exclusive.')

TRANS['独立场次报告使用同一冻结数据在场内去重；各场合计可能重叠。']=('独立场次报告使用同一冻结数据在场内去重；各场合计可能重叠。','各セッション内で同じ固定データを重複排除します。セッション間の合計は重複する場合があります。','Each session is deduplicated independently from the frozen inputs; session totals may overlap.')

def tr(lang,key):
    return TRANS.get(key,(key,key,key))[{'zh':0,'ja':1,'en':2}.get(lang,2)]

def sheet_names(lang):return [f'{i:02d} {n}' for i,n in enumerate(SHEETS[lang],1)]
# Reviewed reference vocabulary, independent from historical workbook data; unknown gifts use source name.
ZH_GIFTS={'FEST World':'FEST 世界','FEST Showtime!':'FEST 表演时刻','FEST Dancer':'FEST 舞者','FEST Energy':'FEST 能量','FEST Explorer':'FEST 探险家','Heart Me':'爱心','Love Letter':'情书','Ice Cream':'冰淇淋','Love You':'非常爱你','Cat Paw':'猫爪','Rose':'玫瑰','Finger Heart':'手指爱心','Ice Cream Cone':'冰淇淋','Love you so much':'非常爱你','Glow Stick':'荧光棒','Mark of Love':'爱的印记','Cat Paws':'猫爪','Nice to meet U':'很高兴认识你','I Like What I See':'我喜欢','Popular Vote':'人气投票','Shining Starlight':'璀璨星光'}
QUALITY={'duplicates':'重复记录（已排除）','conflicts':'冲突记录（已隔离）','invalid':'无效记录（已排除）','missing_uid':'缺失用户ID','missing_gid':'缺失礼物ID','time_fallback':'时间回退记录','ja_missing_or_invalid':'日文源名缺失或异常','unverified_identity':'身份无法确认','unavailable_sources':'不可读来源','incomplete_sources':'采集完整性异常会话','unverified_sources':'采集完整性未验证会话','duplicate_time_conflicts':'重复事件时间不一致','outside_authoritative':'权威时间位于请求范围外'}
MODE={'single':'指定场次','time':'指定时间','cross':'跨场次时间范围','multi':'多场次选择'}
STATUS={'read':'读取完成','partial':'部分数据','unavailable':'不可用','live':'正在采集','canonical':'已完成 canonical','clean-fallback':'旧版 CLEAN 回退','database':'历史数据库快照'}

# Reference translations only; official/source names always retained in detail.
ZH_GIFTS.update({
 'BFF Necklace':'挚友项链','Baseball':'棒球','Beach Crab':'沙滩螃蟹','Berry Hood':'莓果兜帽','Blooming Ribbons':'绽放彩带','Bravo!':'太棒了！','Budding Heart':'萌芽爱心','Bunny DJ':'兔子DJ','Butterfly for You':'送你的蝴蝶','Cake Slice':'蛋糕切片','Candy Cane':'拐杖糖','Cap':'帽子','Championship':'冠军','Charmer Bow':'迷人蝴蝶结','Choco Strawberries':'巧克力草莓','Coconut Juice':'椰子汁','Confetti Bear':'彩纸熊','Coral':'珊瑚','Corgi':'柯基','Corgi Lifeguard':'柯基救生员','Cozy Xmas Set':'温馨圣诞套装','Diva Feathers':'华丽羽毛','Doughnut':'甜甜圈','Dreamy Penguin':'梦幻企鹅','Electro Vibes':'电子音乐氛围','Embrace destiny':'拥抱命运','FEST Musician':'FEST 音乐家','Fan':'扇子','Feather Flock':'羽群','Fluffy Swing':'毛绒秋千','Future Encounter':'未来邂逅','Galaxy':'星系','Genius':'天才','Gift Rain':'礼物雨','Glowing Jellyfish':'发光水母','Hammer':'锤子','Hand Heart':'双手比心','Happy Holidays':'节日快乐','Hearts':'爱心群','Huh?':'咦？','Ice Lolly':'冰棒','KFC Xmas Tree':'KFC 圣诞树','Key Master':'钥匙大师','Keyboard Tune':'键盘旋律','Kitten Kneading':'小猫踩奶','Lights On':'点亮灯光','Lost in Your Music':'沉浸在你的音乐中','Love Glasses':'爱心眼镜','Love Painting':'爱的画作','Love ball':'爱心球','Love in Scent':'爱的香气','Love in Sunset':'落日之爱','Lyric Mail':'歌词信笺','Magic Bubble':'魔法泡泡','Marvelous Confetti':'绚丽彩纸','Match Master':'配对大师','Mate Melody':'伙伴旋律','Meteor Shower':'流星雨','Money Gun':'钞票枪','Music Bubble':'音乐泡泡','Name shoutout':'点名欢呼','No Comment':'无可奉告','Oldies':'怀旧金曲','Panda Snap':'熊猫快照','Party Blossom':'派对绽放','Party On&On':'派对不停','Pearl Chime':'珍珠风铃','Perfume':'香水','Punk Mohawk':'朋克莫西干发型','Rainy Pup':'雨中小狗','Ramune':'弹珠汽水','Robot Crown':'机器人王冠','Rocket Game':'火箭游戏','Rocking Shroom':'摇滚蘑菇','Rose Hand':'手捧玫瑰','Santa Heart':'圣诞爱心','Sing Sushi':'唱歌寿司','Singing Mic':'歌唱麦克风','Singing Mushroom':'歌唱蘑菇','Spin Seal':'旋转海豹','Spring Serenade':'春日小夜曲','Stroke Me':'摸摸我','Sundae Bowl':'圣代碗','Support':'支持','Suprised Fish':'惊讶的鱼','Surfing Penguin':'冲浪企鹅','Sweaty Teddy':'出汗泰迪熊','Team Cheers':'团队欢呼','Train':'火车','Under Control':'尽在掌握','Wanted Stars':'通缉星星','Whale diving':'鲸鱼潜水','Wink wink':'眨眨眼','Wooly Hat':'毛线帽','Xmas Tree':'圣诞树','Xmas Tree Hat':'圣诞树帽',"You're Amazing":'你太棒了',"You're awesome":'你真棒','santa town':'圣诞小镇'
})

# V3.5.2 additions, independent report-language vocabulary.
for _row in """设为默认报告时区|既定のレポートタイムゾーンに設定|Set default report time zone
默认报告时区已保存|既定のレポートタイムゾーンを保存しました|Default report time zone saved
源档案标记降级|元データの品質低下|Source marked degraded
所选场次的全部时间|選択セッションの全期間|All times in selected sessions
跨直播间重复送礼者|複数ルームへの送信者|Senders across live rooms
跨日期重复送礼者|複数日への送信者|Senders across calendar days
跨采集会话送礼者|複数取得セッションへの送信者|Senders across capture sessions
重复送礼人数及比例|複数区分への送信者数・割合|Repeat senders and share
已知房间ID的送礼者为直播间指标分母；其余指标按已识别用户计算。|ルーム指標の分母はルームIDが確認できる送信者です。他は識別済み送信者です。|Room metrics use senders with known room IDs; other metrics use identified senders.
直播间对比|ルーム別比較|Live Room Comparison
平台直播间|配信ルーム|Live room
未识别直播间|ルーム不明|Unknown room
贡献占比|コイン構成比|Coin share
数据质量摘要|データ品質の概要|Data quality summary
分类异常记录（源档案）|分類別の異常記録（元データ）|Classified source incidents
连接覆盖风险|接続・取得範囲のリスク|Connection coverage risk
宝箱相关异常|宝箱関連の異常|Treasure-related issues
礼物相关异常|ギフト関連の異常|Gift-related issues
处理或存储异常|処理・保存の異常|Processing or storage issues
其他或未分类异常|その他・未分類の異常|Other or unclassified issues
宝箱金额未取得|宝箱金額を取得できない|Treasure amount missing
采集连接中断|取得接続の中断|Capture connection interrupted
数据来源健康异常|取得元の状態異常|Source health issue
异常未分类|未分類の異常|Unclassified incident
宝箱异常不直接代表礼物金额遗漏。|宝箱の異常はギフト金額の欠落を直接示しません。|Treasure issues do not directly establish missing gift value.
源档案近期及活动异常，不代表完整异常历史；可能超出所选时间。|元データの最近・継続中の異常のみ。全履歴ではなく、選択期間外を含む場合があります。|Recent and active source incidents only; history may be incomplete or outside the selected time range.
原始异常代码|元の異常コード|Raw incident code
已知异常时间范围|確認できた異常期間|Known incident time range
矩阵索引|マトリクス索引|Matrix index
礼物金额按已取得事件统计；连接或处理异常可能影响覆盖，无法验证平台完整性。|取得済みギフトのみ集計。接続や処理の異常は取得範囲に影響する可能性があり、プラットフォーム全体の完全性は確認できません。|Gift totals cover observed events; connection or processing issues may affect coverage. Platform completeness cannot be verified.
两个固定5分钟区间之和|固定5分区間2つの合計|Sum of two fixed 5-minute bins
查看采集质量|取得品質を確認|View capture quality
""".strip().splitlines():
    _a,_b,_c=_row.split('|');TRANS[_a]=(_a,_b,_c)

for _row in """源档案读取失败，技术详情可展开查看。|元データを読み込めません。技術情報を展開して確認できます。|Source read failed; expand technical details for more information.
来源警告，技术详情可展开查看。|取得元の警告。技術情報を展開して確認できます。|Source warning; expand technical details for more information.
技术追溯信息|技術情報|Technical trace details
直播间 TOP 10 · 金币排序|ルーム TOP 10・コイン順|Top 10 live rooms by coins
""".strip().splitlines():
    _a,_b,_c=_row.split('|');TRANS[_a]=(_a,_b,_c)
TRANS['跟随程序默认时区']=('跟随程序默认报告时区','プログラムの既定レポートタイムゾーン','Use program default report time zone')

for _row in """未记录恢复时间|復旧時刻の記録なし|Recovery time not recorded
已知连接异常|確認済み接続異常|Logged connection issue
其他已采集金币|その他の取得コイン|Other observed coins
已知连接异常区间金币|接続異常区間の取得コイン|Observed coins in flagged bins
琥珀色表示存在已记录连接异常的区间，不代表确认遗漏礼物。|琥珀色は接続異常の記録がある区間です。ギフトの欠落が確認されたことを示しません。|Amber marks bins with logged connection issues; it does not establish missing gifts.
手动指定名称|手動設定名|Manual name
地区目录名称|地域カタログ名|Regional catalog name
实时学习名称|学習済み名称|Learned name
""".strip().splitlines():
    _a,_b,_c=_row.split('|');TRANS[_a]=(_a,_b,_c)
TRANS['采集完整性异常会话']=('采集质量异常会话','取得品質に異常があるセッション','Sessions marked incomplete or degraded')

for _row in """宝箱已知开发遗留限制|宝箱機能の既知の開発上の制約|Known treasure feature limitation
宝箱功能的已知开发遗留限制；不单独作为礼物采集质量降级依据。原始整体质量状态仍保留。|宝箱機能の既知の開発上の制約です。これだけでギフト取得品質を低く評価しません。元データの全体品質状態は保持します。|Known limitation of the treasure feature; not by itself grounds to downgrade gift capture quality. Original overall source status is retained.
宝箱遗留限制不等于礼物遗漏。|宝箱機能の制約はギフトの欠落を意味しません。|Treasure limitations do not establish missing gifts.
礼物相关风险会话|ギフト関連リスクのある取得セッション|Sessions with gift-relevant logged risks
仅记录宝箱异常的会话|宝箱関連の異常のみが記録されたセッション|Sessions with only treasure issues logged
未分类风险会话|未分類リスクのあるセッション|Sessions with unclassified risks
源档案整体质量|元データの全体品質|Overall source quality
""".strip().splitlines():
    _a,_b,_c=_row.split('|');TRANS[_a]=(_a,_b,_c)
