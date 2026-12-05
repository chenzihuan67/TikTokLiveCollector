# 内置全部历史设计

一个Collector程序、一个HTTP服务、一个历史入口；后台线程流式读归档，临时SQLite统一查询。
以新结构优先，旧格式尽量适配；无法转换的记录/损坏session显示未计入提示。
没有独立启动器、独立HTTP端口或第二个程序。历史路由不操作CTRL。

参考：
- [Elastic Discover](https://www.elastic.co/docs/explore-analyze/discover/discover-get-started)：统一筛选、数据表与逐事件详情。
- [Elastic Filtering](https://www.elastic.co/docs/explore-analyze/query-filter/filtering)：时间范围与组合筛选。
- [Python sqlite3](https://docs.python.org/3/library/sqlite3.html)：参数绑定、只读URI查询连接。
- [SQLite Row Values](https://www.sqlite.org/rowvalue.html)：深分页成本参考；本次仍使用稳定排序的LIMIT/OFFSET。

同进程历史计算仍共享CPU、GIL和磁盘；以增量导入、批次让出、分页显示减少负担，不宣称零影响。
