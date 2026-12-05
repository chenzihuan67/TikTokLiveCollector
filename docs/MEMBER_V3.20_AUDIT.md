# v3.20.0 成员入场提醒系统审计与实现记录

基线是本次上传的完整 v3.19.7 ZIP；先完整阅读交接文档，再检查 README、v3.19.0–7 变更、安装脚本、成员模块、GUI 接口和测试。旧版本日志是沿革，不当作已验证事实。原包基线回归：109 项，107 通过，2 项因 Windows msvcrt 不可用而跳过。

## 实际调用路径

1. 原采集器与 canonical 处理不变；GUI 的 `CollectorController.member_feed` 提供已解析的轻量事件。
2. `member_native_runtime` 在独立线程分批读取；按稳定 uid 合并用户状态、平台消息 ID 去重。默认只由 join 创建提醒，其余活动可预取历史或更新已有卡。
3. 有界历史调度器先处理有待提醒事件的用户，再处理首次观察的后台预取。最多两个实际运行/待执行查询，超时但仍在运行的任务继续占预算。
4. `history_database.member_visit_profile` 使用 SQLite URI `mode=ro`；按用户索引读取历史，并通过 SQLite progress handler 给执行时间设预算。历史缺失与查询失败分开处理。
5. 同一用户只有一张 queued/visible 卡片；同一运行时锁保护事件、预览、可见卡片和队列。窗口尺寸、字体、内容共用生产排版计算。
6. `member_projection` 发布有界 JSON 快照；原生子进程在 localhost 读取。写请求通过私有子进程环境携带现有控制令牌，不出现在命令行参数。
7. Pillow 缓存卡片像素，Win32 消息线程处理位移与绘制，通过预乘 BGRA + UpdateLayeredWindow 合成。原生进程仅绘图，无采集或归档职责。

## 查实问题与处理

| v3.19.7 源码问题 | v3.20.0 处理 |
|---|---|
| viewport POST 无控制令牌，被主接口 403 拒绝 | 子进程继承私有令牌，尺寸回报及尺寸保存带验证头；HTTP 正反例测试 |
| member_theme 未列入快照白名单 | 三主题均通过桥接；预览数量上限从 2 修为 7 |
| 固定 200px 估算卡片容量，与实际昵称/历史排版不符 | 运行时和绘制端共用 `_layout`；隐藏卡片回队列、暂停计时 |
| 新卡按到期时间排序，长时长旧卡可压住新入场 | 按最近入场/有效刷新顺序置顶；等级仍控制各自到期时间 |
| 同用户后续更新保留旧 base_lines，隐藏互动行时反而覆盖历史首行 | 维护新的历史底稿、尊重显示项；实时等级可刷新现有标签 |
| 空触发列表被 `or ['join']` 改回入场 | 空列表保持禁用，不擅自启用 |
| 队列满载后未提交查询的用户依赖另一次事件才重试 | 每轮继续调度待处理用户，不等待第二个事件 |
| 超时 Future 被丢弃，但线程仍运行，后续不断提交 | 超时工作继续占两个名额；SQLite 执行中有进度中断预算 |
| 切场未清理旧查询，旧结果可命中新场同 uid | 查询带 generation；切场隔离旧结果并取消未开始任务 |
| 活跃卡片被高频点赞永久续命 | 活动最多每 2 秒续期一次，本轮最多两倍等级时长；真实再次入场可重新计时 |
| 事件处理与 clear/stop 在不同锁范围修改状态 | 单一状态锁；生命周期锁串行化 start/stop；旧循环结束后才清理 |
| 主题不可见、TEST 标签与长昵称争用标题区、等级徽章尺寸未随缩放预留 | 主题真正生效、TEST 移到说明行、按字号预留徽章宽度 |
| 动画从整个窗口底部/顶部飞入，重排时文字也从透明淡入 | 32px 短距离进入、轻微回弹；既有卡片移动保持不透明 |
| 每帧重复字体绘制 | 最多 12 个卡片栅格缓存，动画仅合成和位移；空闲不持续重画 |
| GDI 绘制异常时清理分支不完整、绘制失败可反复日志刷屏 | finally 释放 bitmap/DC；绘制失败退出并让启动/状态诊断显示错误 |
| 尺寸变化在网络线程调用 Win32 UI 方法 | 投递消息，由窗口线程执行 SetWindowPos |
| 手动位置/尺寸未实际持久化 | 拖动结束后后台保存本地位置；按原“记住尺寸”开关保存宽高 |
| 部分 cmap format 4 零字形被误判有字符覆盖 | 检查实际 glyph ID；按字素选择 fallback，不改原昵称 |
| 名称在桥接层按 codepoint 截断 | 改用已有字素簇截断；组合 emoji 不被切半 |

## 视觉选择与参考研究

默认选 studio 深色中性底（94%），低饱和薄荷强调，白色昵称、清晰等级徽章、较轻的回访状态和历史行。卡片之外仍为 alpha 0。卡片背景设为 0 时仍可使用独立文字衬底。旧用户已保存的颜色、透明度和显示项不重置；现有“清晰紧凑”预设可一次应用新推荐外观。

三种实际 780×480 PNG 及动画回放在 `validation_v3.20.0/`；不是 HTML 概念稿，均调用生产 Pillow 绘制函数。Linux Noto 字体与 Windows 系统字体不相同，不能据此保证 Windows 彩色 emoji 一致。

参考与采用范围：

- [Sonner](https://github.com/emilkowalski/sonner) 与 [Releases](https://github.com/emilkowalski/sonner/releases)：MIT；检查到 v2.0.8 发布页面。参考紧凑层级、稳定身份、堆叠与短过渡；不引入 React，不复制源码。单个 CSS 源文件的在线读取失败，因此不声称逐行审过其动画实现。
- [HiDeoo/stream-messages](https://github.com/HiDeoo/stream-messages)：MIT；用于直播文字提醒的参考。未确认活跃维护频率，不作为新增依赖。
- [Transparent Twitch Chat Overlay](https://github.com/baffler/Transparent-Twitch-Chat-Overlay)：GPL-3.0，桌面透明窗口交互参考。查看了项目主页和许可证标示，不复制 GPL 实现、不引入 WPF/第二个应用。
- [Microsoft UpdateLayeredWindow](https://learn.microsoft.com/en-us/windows/win32/api/winuser/nf-winuser-updatelayeredwindow)：保留原生逐像素 alpha，避免整窗透明冒充背景透明；窗口整帧更新应限制面积。
- [Microsoft premultiplied alpha](https://learn.microsoft.com/en-us/windows/apps/develop/win2d/premultiplied-alpha)：核对预乘颜色；保留 Pillow BGRa 输出。
- [SetLayeredWindowAttributes](https://learn.microsoft.com/en-us/windows/win32/api/winuser/nf-winuser-setlayeredwindowattributes)：避免与 UpdateLayeredWindow 混用。旧浏览器兼容函数仍保留，但原生成员窗口不调用它。
- [DPI awareness](https://learn.microsoft.com/en-us/windows/win32/api/winuser/nf-winuser-setprocessdpiawarenesscontext)：在原生子进程创建窗口前尝试 Per-monitor V2；不改系统 DPI 设置。Windows 多屏效果尚待实测。
- [DirectWrite color fonts](https://learn.microsoft.com/en-us/windows/win32/directwrite/color-fonts)：评估过 DirectWrite，但本轮没有未经 Windows 验证就更换渲染栈。
- [Pillow ImageDraw](https://pillow.readthedocs.io/en/stable/reference/ImageDraw.html)：字体测量、颜色 emoji、透明像素；应用依赖保持 11.3.0，最终测试使用该版本。

没有新增需要用户手工安装的第三方包，也没有把上述参考项目代码复制进程序。

## 约束、取舍和未闭合事项

- “新卡必在顶部”和“所有卡严格按到期时间排序”在等级停留时间不同时会冲突。本版以新入场/有效刷新置顶为主，旧卡下移，各自到期后淡出；不会为了排序改变等级时长。
- 不做无限队列：提醒队列 300、历史缓存 350 高水位降至 250、用户缓存 3000 高水位降至 2000。超限会释放旧项并给操作员提示；不是无限峰值零丢提醒承诺。采集归档不因此删除。
- 极小窗口容不下一张完整卡时等待在队列，并提示调整窗口/字号；不自动压缩或删掉文字。
- Windows 位置保存、尺寸保存、多屏、真实 alpha、DPI、系统 emoji、句柄长期增长、空白机首次安装仍需实际 Windows 验证。这里没有 Windows。
- 浏览器操作自动化因本地 Chromium socket 被环境拒绝、云浏览器无法连到该 localhost 而未完成。HTTP 联调通过不等于完整浏览器实测。
- 真实 TikTok 联网和用户约 12GB 历史归档未测试；数据库测试使用合成归档，不能外推磁盘与直播负载。
- 卡片排版缓存、SQL 预算和线程数量已有限制，但不能承诺任何硬件下都不影响 OBS；需要 Windows 同机负载验证。

## 保留范围

保留原完整目录及历史变更记录。collector.py 仅更改 VERSION；collector_direct/shadow/tikfinity、v3_pipeline、v3_store、v3_merge、treasure、礼物目录及 Node 采集源码按基线字节保留。历史库 schema、扫描、幂等导入及存储路径逻辑不更改；仅成员摘要查询增加只读连接和执行预算。
