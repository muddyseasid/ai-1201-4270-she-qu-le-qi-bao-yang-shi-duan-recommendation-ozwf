# 社区乐器保养时段推荐运行手册

## 重放和核对

初次投入时运行 `seed`，随后查看 `status`。运行 `demo` 会自动重复这两个环节并另外处理一次更新。
如果需要按步骤交接，将样本事件文件中 `seed`、`change`、`restore` 分别提取为 JSON，供 `publish` 使用。
依次核对第一次检索、`change.rejected`、第二次检索、回滚版本和复查结果。完整样本位于 `sample_data/reed_bench_availability.json`。

## 值守动作

在 `status` 确认待回退版本，再用单独的发布请求写入 `restore` 及当前 `expected`。命令失败时先读回状态，确认原因码，再决定重试原请求或登记一条新的发布。
文件库使用 WAL。拷贝正在运行的数据库时使用 SQLite 的备份接口，备份内带发布记录、撤回状态与曝光回执。
`docker compose down` 会保留数据卷，下次启动可继续查询；临时重放库由 `demo` 管理。

## 返修排序试验核对

1. 运行 `PYTHONPATH=src python3 -m reedservice repair-trial`（默认重建 `state/repair-trial.sqlite3` 并写 `state/repair-trial-report.json`）。该命令内置 62 项核对，任一不过会以 `trial_reconciliation_failed` 退出码 2 结束；报告里的 `checks` 逐条列出期望值与实际值。
2. 用 `PYTHONPATH=src python3 -m reedservice --db state/repair-trial.sqlite3 trial-readback` 回读：先看 `assigned_work_orders` 与 `assignment_details`（工单→组 sticky、`first_lookup`），再看 `groups.<arm>` 的曝光行/曝光工单/到店回报/到店工单和两个到店率，最后看 `ranking_sources` 中 `repair_native` 与 `legacy_borrowed` 的拆分。
3. 直接对账 SQL：`slot_exposures` 是“实际展示过的档期”明细；`arrival_reports` 中 `status='accepted'` 才计入到店，`rejected_undisplayed`/`rejected_unknown_work_order` 只留痕；`arrival_reports` 主键即 `report_id`，重试不产生新行，同号异内容报 `report_conflict`（HTTP 409）。
4. 线上值守时若处理组 `fallback_used=true`，说明返修记录低于策略门槛，接待侧已交付借档备选；向业务解释到店归组时引用回读的 `grouping_rule`：工单组口径 sticky，借档到店同时在 `legacy_borrowed` 来源桶可见。
