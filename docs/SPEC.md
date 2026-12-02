# 社区乐器保养时段推荐接口与数据契约

保养档期索引 → 合作站特征迁移 → 周转分和可约时窗 → 保养备选档期。同一查询固定读一个 SQLite 版本。配置表不变时，发布复用之前的模块版本；倒排只复制原有效切片并替换受影响的键。

## 业务请求

- `POST /api/book-bench` 接受 `query`、`scope`、`limit`、`facts` 及可选 `thread`、`work_order`。`query` 最长 480 个字符，结果量上限 20。样本业务字段为 `report_at`, `certification`, `appointment_at`, `turnover_bias`, `min_service_experience`, `max_missing_fields`, `expected_bore`。
- 请求带 `work_order` 时进入返修表现排序试验 `repair-ranking-v1`：工单首次查询按 `sha256(experiment|work_order) mod 100` 与策略 `arm_ratio` 确定性分到 `control`（旧排序）或 `treatment`（返修表现新排序），分组写入 `trial_assignments`；同一工单之后的改期查询（不同 `at`/`appointment_at`）复用原分组，不翻组。不带 `work_order` 的查询与旧行为完全一致，不写试验台账。
- 处理组在 M1–M7 交付的可约档期上按返修表现重排：仅接纳同时具备 `observed_repairs`、`closed_repairs`、`return_ratio` 且记录数达到策略下限（样本策略 `min_observed=10`、`min_closed=1`）的档期，评分 `(closure_weight*closed/observed + return_weight*(1-return_ratio)) / (closure_weight+return_weight)`。原生新排序档标 `ranking_role=repair_native`；够不齐 `target_choices` 时，按旧排序交付顺序从其余已验证可约档期补位，补位档标 `ranking_role=legacy_borrowed` 并附 `borrow_reason=repair_records_below_floor`，应答 `context.repair_trial` 给出 `fallback_used`、`shortfall` 与 `borrowed_refs`；旧路径本就无档期时不虚构备选，仍输出 `no_action`。
- 每个试验查询在 `slot_exposures` 落逐档曝光（lookup、工单、组、位置、角色、返修分），这是到店对账的唯一“实际展示过的档期”依据；`lookups` 行同时记录 `experiment/arm/outcome_epoch`。
- `POST /api/outcomes` 接受到店回报 `report_id`、`work_order`、`slot_ref`、`arrived_at`（及网关确定的 `actor`）。`report_id` 为主键幂等键：同一回报重试返回原回执并带 `replayed:true`，不新增到店；同一 `report_id` 提交不同内容返回 409 `report_conflict`。回报的 `(work_order, slot_ref)` 在该工单任意一次曝光中出现过才入账为 `accepted`，并快照当时的 `arm` 与 `ranking_role`（取最近一次展示）；档期从未展示返回 `rejected_undisplayed`，工单从未经过预约接口返回 `rejected_unknown_work_order`，两类都登记但不计入到店数。
- 归组口径：试验组到店率按工单首次分配的 `arm` 汇总（意向性），借用旧排序补位档的到店仍计入该工单所在组；同时 `trial-readback` 的 `ranking_sources` 按 `ranking_role` 单独给出 `repair_native` 与 `legacy_borrowed` 的曝光/到店，借档到店不记作新排序原生成绩。
- `POST /api/releases` 接受 `command`、`expected`、`reason`、按模块传递的 `operations`、`withdrawals` 或独立 `restore`。每项变更全量替换同键记录，`{"ref":"物料标识","delete":true}` 删除原记录。相同命令重试返回原回执；以同一标识提交不同内容返回 409。`repair_trial` 是可发布配置阶段（字段 `experiment`、`arm_ratio`、`min_observed`、`min_closed`、`closure_weight`、`return_weight`、`target_choices`、`starts/ends`），但不在 M1–M7 主排序流水线内，由查询末尾的试验层驱动。
- `GET /api/status` 返回已提交的版本号、当前模块摘要和最近 15 次发布。每条查询也记录版本、请求者和结果数量。有效期及窗口为 `[starts, ends)`，时间字段按 UTC 秒处理，样本用独立重放时钟。
- CLI 试验入口：`python3 -m reedservice repair-trial [--scenario sample_data/repair_trial.json] [--trial-db state/repair-trial.sqlite3] [--report state/repair-trial-report.json]` 会用 `sample_data/reed_bench_availability.json` 的 seed/demand 跑发布、三个对照工单（含一个曝光未到店）、一个处理组工单的首查补档与改期、全部回报与冲突重试，输出并写入含 62 项核对的报告；`python3 -m reedservice --db <台账> trial-readback` 回读两组曝光与到店率；`python3 -m reedservice --db <台账> arrival <回报.json>`（`feedback` 为同义命令）提交单笔到店回报。
- 结果信用度与候选筛选属于业务规则。主要文本通道以标题、别名和原文的命中权重结合当前可见集合的逆文档频率打分；另一条按业务字段独立召回。秩融合对每路第 r 位累加 `权重 / (常数 + r)`，同分按记录号。窗口、权限、禁用和版本条件仍能淘汰命中项。

## 发布表字段

| 模块表 | 职责 | 字段 |
|---|---|---|
| `instrument_terms` | 组合词条按业务域和有效期解析，再沿别名展开。 | `form`, `expansions`, `scope`, `priority` |
| `bench_slots` | 维护倒排索引，并把业务域的独立召回与词语召回做秩融合。 | `label`, `group`, `field`, `keywords`, `location_code`, `quality`, `turnover_report`, `certificates`, `return_ratio`, `booking_from`, `booking_until`, `bench_experience`, `bookings_wait`, `reachable_minutes`, `legacy_missing`, `station_clock_bias`, `observed_repairs`, `quality_band`, `reed_certs`, `valve_bore`, `pad_power`, `licensed_tenure`, `return_queue`, `closed_repairs`, `measured_ratio`, `turnaround_p75`, `sterilizers`, `unpack_time`, `standby_minutes`, `last_call_slack` |
| `booking_feature_map` | 将合作维修台分钟级周转兼容到现用小时值 | `canonical`, `legacy`, `factor`, `max_age`, `fallback`, `maximum` |
| `repair_skillband` | 不同管体和簧片维修证书限制预约台 | `offers`, `requires`, `unknown` |
| `bench_turnover` | 按闭合返修率与忙碌度校准推荐顺序 | `field`, `neutral`, `temperature`, `ceiling` |
| `capacity_calendar` | 剩余机台窗口须覆盖消毒及验收时长 | `start_field`, `end_field`, `span`, `cutoff` |
| `appointment_options` | 按交付门槛生成业务动作，附参考数据和诊断。 | `group_cap`, `min_score` |
| `repair_trial` | 工单分桶与返修表现重排策略；记录不足时借旧排序补位。 | `experiment`, `arm_ratio`, `min_observed`, `min_closed`, `closure_weight`, `return_weight`, `target_choices` |

试验台账另有三张表：`trial_assignments`（工单→试验组 sticky 分配）、`slot_exposures`（逐档曝光与 `ranking_role`）、`arrival_reports`（幂等到店回报与对账状态）。

## 异常与恢复

单行时间区间倒置、重复业务键、已删除记录重复删或同一作用域内规则重叠时，发布回执登记原因码，保留同批其他有效变更。
通过 `restore` 指向已提交版本，系统提交一个新的发布号。撤回登记及当前的权限或禁用表继续生效，可由发布者单独调整。
查询降级统一由相同业务路径输出。无匹配时 `result` 为空，`context.decision` 返回带 `no_action` 的结论。
