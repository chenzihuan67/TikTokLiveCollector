TikTok LIVE Collector v3.25.2

完整解压到新目录，停播后双击 RUN_ME.cmd。首次构建需要联网。沿用旧历史库时，核对历史数据库路径。MCA 在首次写入时重建身份统计，仅在同房同场账号观测或人工凭证覆盖的场报内归入 UID。未确认的金额保留在 @账号账本。详见 CHANGELOG_v3.24.0.txt。

新增报告中心：从主界面历史与用户导航打开。选择主播、场次或时间范围，预览并冻结，然后选择语言生成及下载 Excel。原有导出仍可用。默认跟随程序现有日本时间，可单独选择报告时区。全表使用易读日期，原始时间保留于追溯字段。采集完整性异常会明确标示。详见 docs/REPORT_CENTER_v3.25.2.md。

历史说明
TikTok LIVE Collector v3.22.1

此版本是在完整 v3.22.0 之上的增量更新，保留现有历史导入和用户统计。
新功能：同一 UID 的当前头像统一用于实时事件、榜单、User 360、历史总页与原生成员投屏；不记录头像变更历史。头像 CDN 低频按需下载，不延迟直播事件。修复第三屏幕成员投屏尺寸被旧 2560×1920 上限锁住：允许最大 4096×4096、整体显示比例最大 400%，保留仅拖动外框模式。

安装：必须在本场结束后，完整解压 ZIP 到新文件夹，再运行 RUN_ME.cmd。要继续旧设置，请在程序已退出时备份并复制原 config，同时在「历史数据库」核对旧库和归档目录；不要删除旧版本或原始库。
头像缓存保存在本版 config/ 内。已有历史事件不会自动补所有头像；用户之后出现有效头像事件即可渐进更新。第三显示器上的最终效果仍需在 Windows/OBS 现场验收；请看 CHANGELOG_v3.22.1.txt 和 TESTING_v3.22.1.md。

以下为旧版说明（仍适用）：

TikTok LIVE Collector v3.22.0
完整解压至新目录，双击 RUN_ME.cmd。旧版使用自定义配置时先复制 config，并在「历史数据库」确认原数据库和归档路径；旧目录和归档请保留。
直播中可扫描历史、查询用户和生成统计。扫描跳过本实例正在写入的目录，结束扫描时读取本场 session.db 已提交的 canonical 事件。统计以已导入的数据为准，导入修订后重新核对。投屏来访记录沿用 CLEAN 来源。
默认启动匿名、已配置的登录线路和 Python 直连。可选线路需要手动启用；无需下载 TikFinity。在「实例管理 → 可选线路」勾选后保存，下一场生效。Node 线路需另运行 PREPARE_NODE_SOURCES.ps1。

以下为原有版本说明：

TikTok LIVE Collector v3.20.9 — 来访频率与成员卡片信息

解压到新目录，双击 RUN_ME.cmd。沿用旧配置时在旧程序退出后复制 config，保留原数据路径。进入「成员投屏 → 卡片显示什么」，勾选「来访频率」或「近 N 天有评论、有送礼的场数」即可在文案示例查看。详细统计口径见 CHANGELOG_v3.20.9.txt。

TikTok LIVE Collector v3.20.8 — 成员速读与原窗预览

完整解压到新目录，双击 RUN_ME.cmd。旧版用户需要迁移设置时，退出旧程序后复制旧目录 config，保留原 data 路径。
成员投屏 → 卡片文字与排版 → 成员速读。旧配置继续使用详细模式，全新安装默认速读。此处可固定一张长昵称样卡，观察实际投屏位置，再切换为六人连续入场。详见 CHANGELOG_v3.20.8.txt。

以下为历史版本说明。

TikTok LIVE Collector v3.20.7 — 成员投屏与竖屏布局

完整解压到新文件夹，双击 RUN_ME.cmd。首次安装需要联网。已有设置的迁移请在旧版退出后复制旧目录的 config 到新目录；如已有外部 data 路径，保留原路径。
进入「成员投屏」即可找到窗口大小与缩放、卡片文字与排版、入场条件与滚动。展开「投屏提醒历史」可以搜索真实提醒。测试图和复现步骤见 CHANGELOG_v3.20.7.txt。
以下为历史版本说明。

TikTok LIVE Collector v3.20.6 — 跨显示器拖动不再改乱原有缩放 / 完整一键安装包

解压到新文件夹，双击 RUN_ME.cmd；不要只覆盖旧版源码。
本版以 v3.20.5 完整程序为基础，只修复原生窗口的跨屏 DPI 处理与尺寸保存。
- 仅移动窗口（包括移到竖屏或不同 DPI 显示器）：保留原像素宽高、字号、内容比例及缩放模式。
- 只有拖动边缘/四角主动调整窗口大小时，才提交新的尺寸；等比例模式才更新 display_scale。
- 不会强制替换你的横屏布局，不会自动应用竖屏模板，不会修改采集链路或历史数据库。
- 旧版本已经保存的错误宽高无法自动推断回滚：可以在成员投屏页手动恢复原宽、高、缩放。
- 真正的 Windows 双屏 DPI 事件及 OBS 画面尚未经过实机验证；详见 CHANGELOG_v3.20.6.txt。

以下是历史版本功能说明，继续适用。

TikTok LIVE Collector v3.20.3 — 修复 v3.20.2 启动完整性校验 / 完整便携包

新增：在成员页直接调整昵称、身份、正文字号/颜色/风格，自动保存并更新已有卡片；无需重新读取。
新增：本页真实提醒历史，最近 1000 条、搜索、重启保留，同一卡片后续互动合并。
历史从本版开始积累，测试卡片不记入；更新/搬迁请保留 config 文件夹。
使用原有一键入口；首次运行仍需联网下载便携运行时。
测试边界见 docs/MEMBER_V3.20.1_TESTING.md。

以下为上一版基础功能说明（继续适用）：
TikTok LIVE Collector v3.20.0 — 成员入场提醒优化 / 完整便携包

使用：完整解压后双击 RUN_ME.cmd。首次需要联网下载便携 Python 3.12.10 和依赖；均放在本程序文件夹。
这是原 Collector 的完整新版，原 Chrome 主界面、采集、宝箱、礼物目录、跨场历史库均保留。

成员投屏：进入原主界面的「成员投屏」，可先点「清晰紧凑 780×300（推荐）」应用新的清晰样式，
再点「打开透明成员投屏」。新安装默认深色卡片（94% 卡片背景），卡片外仍完全透明。
旧设置不会自动被覆盖；卡片背景仍可手动设 0%，文字 100%。
推荐预设会精简可选历史统计，只突出昵称、等级、回访状态和上次记录。

本版修复：尺寸通信缺少令牌、主题未传到窗口、旧场查询污染、查询满载漏调度、
高频互动无限延时、隐藏卡片提前到期、TEST 标签压住昵称；动画改为短距离滑入/平滑位移。
单人多事件更新同一卡片；默认仅真实入场新建提醒。普通活动每 2 秒最多续期一次，
本轮活动续期上限为该等级时长的两倍；再次真实入场可重置。仅显示已有历史证据。
窗口太小则排队并在主界面提示，不缩小字号或删减卡片文字硬塞。

本包 docs/MEMBER_V3.20_AUDIT.md 包含源码审计、参考资料、变更范围和取舍。
docs/validation_v3.20.0/ 包含真实 Pillow 渲染 PNG、动画 WebP、测试日志及验证结果。
预览用 Linux 的 Noto 字体，Windows 使用系统 Segoe/CJK 字体，字形可能不同。

验证边界（请务必区分）：
- 已完成 Linux 自动化回归、实际 localhost HTTP 接口联调、生产绘制函数的透明像素和动画回放。
- 未完成真实 Windows 桌面透明/拖动/多屏 DPI/彩色 emoji、全新 Windows 一键安装、实际直播及 12GB 历史库压测。
- 本地 Chromium 被运行环境拒绝启动，云浏览器无法访问该 localhost，完整浏览器 UI 操作未验收。
- 安装脚本保持便携方式并做静态校验，不等于已在 Windows 成功安装。

首次试用请在非直播时打开投屏并运行单人/六人/同人多事件模拟。模拟不进入直播统计或历史库。
旧数据可在原设置页选择原扫描目录和 SQLite 文件，勿在采集中覆盖正在写入的数据库。
详细 Windows 验收步骤见 docs/MEMBER_V3.20_TESTING.md。

---------------- 以下为原包历史说明，版本信息仅作沿革参考 ----------------

TikTok LIVE Collector v3.19.2 — 完整一键安装 / Windows 原生透明成员投屏

解压整个 ZIP，双击 RUN_ME.cmd。仍然是一个完整 Collector 程序。首次在程序文件夹内准备运行环境，可能需要联网。

新「成员投屏」：点击「打开透明成员投屏」会打开真正的 Windows 透明小窗口，不再打开 Chrome 弹窗。默认只有名字、等级和提醒文字，窗口背景透明。主 Chrome 页面仅用于设置和发送已筛选、已查询历史的信息。

模拟测试：「模拟6位大哥连续入场，观看滚动」；不会写入直播统计或数据库。修改「有提醒时：卡片背景可见度」为 0%，「名字与文字可见度」为 100%，应真正透出后方桌面画面。

拖动：在显示有卡片时拖动卡片可移动位置；拖动边缘可调整尺寸，也可在原设置页输入宽、高后应用。关闭可点击「关闭投屏窗口」。

注意：Win32 透明窗口尚未在真实 Windows 桌面实机验证。本包通过 Linux 上的渲染、单元、静态与哈希检查，但不能将这些测试误称为 Windows 实测。如窗口启动失败，查看 logs/member_native_startup_error.log。直播时请先用模拟测试确认透明及滚动。

------------------ 历史版本说明 ------------------

TikTok LIVE Collector v3.18.9 - INTEGRATED ONE-CLICK FULL PACKAGE

1. Extract the entire ZIP, then double-click RUN_ME.cmd. There is no second database tool, no standalone member-display install, and no separate popup program.
2. The existing Chrome GUI has a 成员投屏 page. Open the member popup on that page. The new six opacity controls are separated by idle vs notification: whole-window (Windows alpha), page background (CSS), content (CSS). Values 0-100; all default to 100 for backward compatibility. The popup automatically switches state when a notification appears/expires, and can be resized independently.
3. The original browser-only simulation controls remain on the SAME member page. Run a fake returning/frequent/long-absent VIP preview without waiting for actual viewers. Simulation data NEVER enters Collector counts, archives or SQLite. Use the hold switch for visual tuning.
4. Windows desktop transparency: whole-window opacity is applied through a Windows layered-window call to the uniquely titled Chrome/Edge member popup. It includes browser borders and text. CSS background/content transparency are separate visual controls, but a normal Chrome page cannot guarantee true per-pixel independent translucency of the desktop behind the background. The native call has not been verified on the user's Windows machine; do not claim otherwise.
5. New install default DATA root: prefer C:\TikTokLiveSettingFile\TikTokLiveCollector\data only when that directory ALREADY exists. Otherwise preserve the prior portable fallback. Explicit existing user-configured paths are never overwritten. The independent historical DB storage and archive scan directories remain editable and browsable.
6. Current member display still defaults to actual JOIN triggers, repeated genuine VIP entries, explicit history lookup before the card, and user-configurable visit categories; optional other event triggers are available. History is read-only in the popup and not re-archived.
7. Initial portable runtime download may need internet. This is a Windows application and its native opacity / real live feed have NOT been tested on a Windows desktop here. Test in a fresh folder before applying to a live production workflow.

------------- PREVIOUS RELEASE NOTES -------------

TikTok LIVE Collector v3.18.6 — COMPLETE ONE-CLICK PACKAGE

1. Extract the entire ZIP to one folder; double-click RUN_ME.cmd. No separate database program, overlay app, Python/Node installation or second GUI.
2. Historical database and original Collector use one Chrome UI. Storage path and historical archive scanning paths are independently selectable and editable by pasting Windows paths.
3. Member display: from the original GUI's 成员投屏 page, configure your own level gate, language, popup width/height/scale, history classifications and thresholds. Open the independent resizable popup on the same page.
4. Default notification source is a genuine JOIN event; repeated real entries by the same VIP can be announced, while duplicated broadcasts are merged conservatively. Optional other activity triggers are user-selectable.
5. VIP historical lookup must complete before the member card is shown. If history is unavailable, the default is to suppress the card rather than manufacture a first-time visit. It is configurable. History is read-only and NEVER copied into a new live archive.
6. Japanese gift aliases: TikTok Japan-localized request by ID + price, FANATOMY Japanese gift references by unique English name + price, and a small reviewed offline seed; preserve higher-confidence manual aliases. Do not expect 797 Japanese names until live site and price matches confirm them.
7. Previously failed BetterTok Japan page is no longer required for the baseline. Missing Japanese aliases and prices remain explicitly unknown. The community names are not guaranteed to be TikTok's official Japanese display spelling.
8. Requires an online first-time portable runtime download if _runtime is not prepared. This install is kept within the extracted folder; no separate DB install. Read detailed notes after this header.

VALIDATION: local Python and browser JavaScript regression; checksums of every static file. No real Windows blank machine/12GB end-to-end/live network certification is claimed.

----------- PREVIOUS RELEASE NOTES ------------

TikTok LIVE Collector v3.18.5 — 完整一键版 / 重点用户重复入场监控

1. 整个 ZIP 解压后双击 RUN_ME.cmd：原 Collector + 历史库 + 独立成员投屏，始终是一个程序和一个 HTTP 后端。
2. 「成员投屏」默认只有入场事件可触发；同一大哥本场再次进房【默认再次提醒】，不限于本场第一次。
3. 为避免重复收包造成刷屏，具有相同平台消息 ID 的入场广播合并；没有消息 ID 时默认合并短时间（2秒）内的重复观察，可在设置里调整或关闭。
4. 同用户真实重复入场不受普通评论、礼物、点赞事件的重复提醒冷却时间限制。其他类型是否触发、是否重复投屏仍有各自开关。
5. 投屏卡片显示本场第几次入场，重复出现时刷新显示时间与历史摘要；上次历史场次不被当成今天的重复进入。
6. 投屏宽高和内容缩放独立调节；投屏语言独立；不复制历史到本场，也不要求第二个数据库安装包。
7. 未在真实 Windows 直播和用户 12GB 归档上进行现场性能验证；本版为回归测试通过的预览版。

----------------- 历史版本说明 -----------------

TikTok LIVE Collector v3.18.4 — 完整一键版 / 成员投屏独立大小与事件触发

1. 解压整个 ZIP，双击 RUN_ME.cmd。只有一套 Collector、一个主 Chrome UI 和同一个 HTTP 后端。
2. 左侧「成员投屏」页面：设置投屏窗口宽度、高度、内容缩放；可拖动窗口边缘改变大小，并可记住手动调整的尺寸。
3. 【默认仅入场显示】。可单独勾选评论、表情、礼物、点赞、分享、关注、宝箱事件作为额外投屏触发条件。
4. 没勾选的用户活动不引起新弹窗，但可以延长已展示的卡片并维持其历史缓存；同场默认只提示一次，可选择启用重复提示及冷却间隔。
5. 投屏语言单独设定为日本語/中文/English，操作员 Chrome UI 的语言和缩放不受影响。
6. 「历史数据库」继续允许直接粘贴数据库路径及多个扫描文件夹路径；原归档只读、历史不会被复制到当天。
7. 本版在 Linux 环境完成代码与离线测试；Windows 原生安装/投屏窗口调整与真实直播仍需实机验证。首次依赖下载需要网络。

----------------- 历史版本说明 -----------------

TikTok LIVE Collector v3.18.3 — 全功能完整一键包 / 成员投屏与目录选择改进

1. 把整个 ZIP 解压到一个文件夹。双击 RUN_ME.cmd，仍然是原有 Collector 一个程序。
2. Chrome 原界面左侧新加「成员投屏」，在这一页设置独立语言与用户等级条件，然后点「打开成员投屏窗口」拖到成员屏幕。
3. 原「历史数据库」允许粘贴数据库文件完整路径及多个历史扫描文件夹路径；「浏览…」启用 Windows Explorer 风格的现代文件夹选择器（若环境不支持则自动降级）。
4. 历史记录需先导入数据库；投屏只查询现有历史，绝不会将旧记录再次复制到本场归档。
5. 当前为测试版：Windows 原生对话框 / 空白机器安装 / 真实 12GB 直播压力测试仍需要实机验证。

----------------- 历史版本说明 -----------------

TikTok LIVE Collector v3.18.3 — 完整一键版 / 跨历史用户活动修复

一键使用：解压全部文件，双击 RUN_ME.cmd；原有采集与 Chrome 页面保持在同一程序内。
本版修复「查看用户全部活动」仅筛本场的问题：点击用户后可查看跨历史事件、筛选类型/场次、分页及原始内容；保留「仅查看本场」。
本场第一次捕获某位用户的可确认平台 ID 时，后台自动查询最近历史摘要；没有进房而先评论/送礼也会触发。详细事件在点击时分页读取，避免直播时一次加载海量数据。
必须先在「历史数据库」选择历史扫描路径和数据库位置，完成历史数据导入，才能看到往期活动。未导入、未知、未观察到必须明确区分。
限制：12GB 真机压测及 Windows 空白机一键启动尚未完成；详情见 CHANGELOG_v3.18.3.txt。

----------------- 之前版本说明 -----------------

TikTok LIVE Collector v3.18.1 — 完整一键版（礼物目录恢复 / 历史 DB 整合）

【本次修复】
- v3.18.0 的礼物目录依赖 BetterTok 旧日本区网页；该地址已返回 HTTP 410 Gone。
- v3.18.1 基础礼物 ID/价格/图片改为通过随包 TikTokLive 客户端请求 TikTok webcast/gift/list；日本语名称继续使用已确认缓存/人工覆盖，不猜译。
- 网络请求失败时使用上次保存的完整目录，拒绝用少量异常响应覆盖完整缓存。初次没有有效缓存且网络请求失败则明确报错。
- 未提供的礼物单价显示“—（未知）”，不再显示 0。

【安装】
1. 整包解压到任意可写目录；双击 RUN_ME.cmd。整个 Collector 与数据库模块仍在同一程序和同一个 Chrome UI 中。
2. 首次自动准备便携 Python 和依赖（需联网；不要求系统预装 Python/Node）。
3. 打开「礼物目录」点「立即更新」。礼物 ID / 单价 / 图片的回填无需等直播开始；不能联网时会优先保留已缓存数据。
4. 用户历史与 DB 文件位置仍在「历史数据库」界面单独选择；不需要额外软件。
5. 旧配置迁移：从旧版目录的 config/、data/ 搬入相应目录，或在新 GUI 中重新选择历史扫描目录及 DB 位置；不要在直播中复制正在写入的数据库文件。

【限制】未在你的实际 Windows 网络/直播环境完成 TikTok 礼物源连通验收；不同地域可能返回不同目录或暂时拒绝连接。礼物日本名覆盖率不保证等于 TikTok 礼物列表覆盖率。现有 12GB 历史压测仍待实测。不能把缓存失效、未识别宝箱或未知价格解释成 0。

详细修复说明见 CHANGELOG_v3.18.1.txt。

------- v3.18.0 原说明 -------

TikTok LIVE Collector v3.18.0 — 同一个程序新增跨场次历史 DB（测试版）

【一键使用】
1. 把整个 ZIP 解压到任意可写文件夹（不能只在压缩包预览里双击）。
2. 双击 RUN_ME.cmd。无需预装 Python、Node、SQLite 或配置 PATH。
3. 首次启动自动在解压文件夹的 _runtime/ 中安装便携运行环境和所有必要依赖，需要能访问网络；以后无需重复下载。
4. 原 Chrome 页面照常使用采集功能。新增的“历史数据库”按钮可选择历史扫描路径、DB 存储路径、启动首次全量导入、查询用户历史，并试用等级进房提醒。
5. 建议首次导入 12GB 历史时不进行直播；扫描时若开始直播，后台导入自动暂停。后续未更改文件自动跳过。

【重要】数据库是同一 Collector 进程中的功能模块，不是另外一个服务或程序。原有直播功能保持 v3.17.1 的逻辑。历史原始文件只读。
【更新】将完整新版本解压至新目录；旧数据不会自动删除。可在新版本 GUI 中指向原历史目录与现有 SQLite DB。
【限制】首版的跨源事件合并、补全未带等级的进房提醒、12GB 历史真实压力测试仍待验证；不能把未知宝箱金额解释成 0。
【验证】在本次构建环境完成 Python 语法、原生命周期/宝箱回归、SQLite 增量/异常事件/迁移测试；尚未完成 Windows 初装与 LIVE 实战测试。

详细变更见 CHANGELOG_v3.18.0.txt。

---------------- 以下是 v3.17.1 保留说明 ----------------

TikTok LIVE Collector v3.17.1 — Post-Session Trim

本版继承 v3.17.0 的生命周期/宝箱/重连修复，并新增默认的“直播中全量抓、结束后自动瘦身”策略。

【直播结束后的数据保留策略】
- LIVE 进行中：仍保留 full wire / WebSocket preparse / sidecar raw，尽量不给宝箱取证提前断路。
- 场次 finalized 后：自动删除通用 full wire、full preparse、events_raw、PirateTok/Node/TikFinity/Browser 全量 raw。
- 永久保留：session.db、canonical/CLEAN、CSV/Excel、treasure_wire_watch、PirateTok treasure-only forensics、protocol_watch、状态与审计元数据。
- 如确实要做一次永久全量取证，可在启动前设置环境变量 TLC_KEEP_FULL_RAW=1；默认不保留。

【对 2026-10-09 真实包的瘦身回放】
- 原始解压目录约 298.6 MB。
- 自动丢弃无长期价值的 full raw 约 204.7 MB。
- direct_treasure_forensics 从约 638 KB gzip 到约 13 KB。
- 最终目录约 90 MB，其中约 64 MB 是仍可查询的 session.db；重新 ZIP 后约 22 MB。
- 宝箱 targeted evidence、canonical、CLEAN、SQLite、CSV/Excel 均保留。

详细验证见 VALIDATION_v3.17.1.json、AUDIT_v3.17.1.txt、CHANGELOG_v3.17.1.txt。

---------------- v3.17.0 历史说明（保留） ----------------

TikTok LIVE Collector v3.17.0 — Lifecycle Hardening / Next-LIVE Handoff

本版是在 v3.16.0 多线路宝箱观察基础上做的稳定性大迭代。重点不是新增一条“猜测路线”，而是把 2026-10-09 实战暴露出的生命周期、宝箱实体、Windows 写文件竞争和无意义重连问题系统收口。

【结束采集现在有两种明确模式】
1. 彻底停止
   - 保存当前场
   - 停掉主线路、匿名、PirateTok Python/JS、Node、TikFinity 和 watchdog/reconnect
   - 不再检查主播是否开播
   - 只有再次手动“开始采集”才会启动

2. 结束本场并等待下一场
   - 当前场立即保存并关闭所有重型采集连接
   - 进入 WAITING_NEXT_LIVE，只用低频 HTTP probe 检查是否出现新 RoomID
   - 原 RoomID 不会被当成“下一场”
   - 检测到新 RoomID 后创建全新 session，再启动全套采集
   - 即使 TikTok 已先自然结束直播，仍可随后选择“等待下一场”

【2026-10-09 实战问题修复】
- PirateTok/旁路线不再在真实 room_id 尚未取得时提前启动。
- 宝箱实体身份改为 envelope_id 主导；同一 Envelope 的空 room_id / 实 room_id 观察合并为一只宝箱。
- session manifest/status 改为唯一临时文件 + os.replace 有界重试，降低 Windows WinError 5 / sharing violation。
- manifest 写入失败只计诊断，不再冒充业务事件 handler failure。
- live_ended 是终态；匿名 watchdog 不会在主播下播后 UserOffline → 拉起 → UserOffline 无限循环。
- Node Business plan required、PirateTok JS 已知 bootstrap/blocked 类错误按本场 UNAVAILABLE 熔断，不再无限 AUTO。
- TikFinity 本地服务未启动时短探测后熔断，不再几百次握手重试。
- Node “长时间无 decoded event”重连阈值由 120 秒放宽到 600 秒，减少安静直播间误重连。
- 1000 forensic 改成 high/context/low 分层；priorityScore=1000、duration=1000、普通礼物 diamondCount=1000 不再冒充 1000 宝箱高置信候选。

【对昨天真实数据的离线回放】
- v3.16 DB：9 条 treasure entity
- 实际唯一 EnvelopeID：5 个
- v3.17 回放：准确合并为 5 条 treasure entity
- 已知 20 金额的 Envelope 保留 create/sent/cleanup 生命周期和金额 20
- 其余 4 个 cleanup-only 宝箱仍保持 unknown；本版不会编造金额
- 昨天 1334 条 exact-1000 旧候选重分类：0 high / 4 context / 1330 low；low 只采样少量，其余抑制

【回归原则】
AUTH/ANON 主礼物采集语义保持 v3.16.0 不变。昨天两条主线路礼物数据一致，因此本版尽量不动已经稳定的主收包/礼物逻辑，只修外围生命周期和证据合并。

详细验证见 VALIDATION_v3.17.0.json、AUDIT_v3.17.0.txt、CHANGELOG_v3.17.0.txt。

---------------- v3.16.0 历史说明（保留） ----------------

TikTok LIVE Collector v3.16.0 — Parallel Treasure / One-Stream Replay

这不是“想到一个猜测就让你直播试一次”的版本。
v3.16.0 的目标是：一次真实直播同时跑尽可能多的独立宝箱观察路径，并把可重放的原始证据留下来，后续 parser/关联算法优先离线迭代。

【本版最重要的历史回归修复】
旧版 v2.21～v3.10 对 business_type=4 的 Portal 宝箱存在一条兼容算法：
  field #5 = 600
  field #6 = 400
  旧版显示总额 = 600 + 400 = 1000
这条行为已从 bk.zip 中的原版 v2.24.9 / v3.10 源码和原版回归测试核实；v3.11 起主动取消。

v3.16.0 不再二选一，而是并行保存：
- protocol_amount_coins：协议保守解释，正数 field #5（例：600）
- legacy_portal_total_coins：仅 business_type=4 时保留旧版兼容 field5+field6（例：1000）
旧版兼容值带明确 provenance/confidence，不冒充已经证明的当前协议金额。
普通宝箱 business_type!=4 不执行相加；10/3 真实 20/16 样本离线 replay 仍只恢复金额 20，不会变成 36。

【同一场并行观察】
- TikTokLive 6.6.6 AUTH
- TikTokLive 6.6.6 ANON
- PirateTok live-py DIRECT
- PirateTok live-js
- TikTok-Live-Connector anonymous
- TikTok-Live-Connector authenticated（仅监控账号已登录时）
- TikFinity localhost（可用时）
- raw WebcastEnvelopeMessage wire fallback
- Browser DOM / Edge：默认关闭，历史上未成功，不自动弹 Edge

【一次直播留下可重放语料】
Node Connector 的 ControlEvent.RAW_DATA 现在对所有 protobuf webcast message 落盘，不只 Envelope：
  _aux_*/events_node_wire.jsonl
每条保存 message_type、payload_size、SHA-256、payload_b64、时间和 source。
因此后续如果发现“金额其实在另一种 message / 新 parser / 新关联规则”，优先对这一场 raw corpus 离线 replay，而不是再让你第二天换版本。

treasure_replay.py 同时读取：
- 主线路 wire evidence
- content-addressed wire observations/payloads
- Node events_node_wire.jsonl raw corpus
并分别报告 confirmed mapped amount 与 legacy Portal compatibility total。

【已修正的 Node 登录态问题】
v3.15.1 的 authenticated Node cookie 参数格式不符合 tiktok-live-connector 2.5.0 接口。
v3.16.0 继承 v3.15.2 修复：sessionId + ttTargetIdc 结构化 bundle；同时保留 raw Envelope 最小 protobuf decoder。

【健康/失败隔离】
旁路全部为 optional。任一路安装失败、签名服务受限或断线，不阻塞 AUTH/ANON/PirateTok Python 主采集。
cleanup 的 0/缺字段不能覆盖同一 EnvelopeID 已观察到的正数金额或兼容证据。

【使用】
1. 解压到新目录，不覆盖旧版本。
2. 双击 RUN_ME.cmd。
3. 首次运行准备固定 Python 3.12.10 运行时和依赖。
4. 如已登录监控账号，AUTH 与 authenticated Node 同时启用；否则对应登录路线自动不选。
5. Browser DOM/Edge 默认关闭。

【验证边界】
能离线证明的部分已经在本包自检/回归中验证；真实 TikTok 服务端在当前房间、账号、地区究竟下发哪类宝箱帧，仍只有真实 LIVE 能提供。
但这次真实 LIVE 的用途是“一次采集足够多的证据并形成 replay corpus”，不是一天只试一个猜测。

详细验证见 VALIDATION_v3.16.0.json、AUDIT_v3.16.0.txt、CHANGELOG_v3.16.0.txt。

v3.18.9: 成员投屏支持真正的自动滚动动画、分等级停留秒数、6人连续模拟，均在原设置页调整。


v3.19.2：修复成员投屏仅出现定位提示、模拟/正式提醒不显示的问题。成员提醒现在由 Collector 后端直接处理，移除隐藏浏览器 iframe；支持实时流、历史优先查询与等级筛选、连续模拟六人、真正透明窗口。浏览界面的 UTC ISO 时间统一按日本时间显示，不修改数据库原始时间。Windows 桌面实机尚未验证。


v3.20.3 安装修复：更新完整文件清单与哈希；启动器/构建器按 VERSION.json 读取真实版本；单文件缺失与哈希不符明确显示文件名。保留 v3.20.2 的拖动缩放、卡片高度及多行设置。解压到全新文件夹后只运行 RUN_ME.cmd。Windows 实机透明窗口和联网安装尚未验证。


v3.20.4：优化原生成员投屏窗口拖动：加宽边框命中区；窗口拖动期间轻量临时预览，松开鼠标再完整清晰重排；按比例模式的角点按连续数学投影处理，避免横纵轴判断抖动；阻止后台旧尺寸在拖动期间覆盖鼠标尺寸。切换模式立即生效于下一次拖动，无需重新打开；若 Windows 仍有问题请提供 member_native_window_errors.log。原采集和历史库未改。Windows 物理运行尚未验证。

投屏窗口拖动：请开启“显示定位框”，此时四周有可靠的 16 像素拖拽命中区，四角为 28 像素。关闭定位框时空白区域是真正的逐像素透明，会让鼠标事件穿透，因此请拖动可见卡片以移动窗口，需调整边框请先开启定位框。


v3.20.5：修正“只勾入场却出现刚刚点赞/评论/送礼”的显示错误。非勾选事件仍可按“后续活动延长显示时间”延长当前卡，但绝不改写触发行为、卡片排序或历史记录中的行为标签；勾选后才允许成为卡片事件。历史查询排队中也适用。更新已显示卡片的事件勾选后，原始入场触发可恢复显示。此前版本已经记录的错误历史条目不自动伪造修正。原采集、数据库和透明窗口拖拽代码保持不变。Windows 实机尚未验证。

3.24.1 修复直播事件列表自动跟随和宝箱列表滚动。详见 CHANGELOG_v3.24.1.txt。
