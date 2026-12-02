# 规则和回归索引

## 功能模块

| 模块 | 使用者动作 | 入口 | 核心文件 | 回归测试 |
|---|---|---|---|---|
| M1 instrument_terms | 组合词条按业务域和有效期解析，再沿别名展开。 | `instrument_terms.service` | `src/reedservice/instrument_terms/rewrite.py` `src/reedservice/instrument_terms/contracts.py` | `tests/test_instrument_terms.py` |
| M2 bench_slots | 维护倒排索引，并把业务域的独立召回与词语召回做秩融合。 | `bench_slots.service` | `src/reedservice/bench_slots/retrieval.py` `src/reedservice/bench_slots/contracts.py` | `tests/test_bench_slots.py` |
| M3 booking_feature_map | 将合作维修台分钟级周转兼容到现用小时值 | `booking_feature_map.service` | `src/reedservice/booking_feature_map/decisions.py` `src/reedservice/booking_feature_map/contracts.py` | `tests/test_booking_feature_map.py` |
| M4 repair_skillband | 不同管体和簧片维修证书限制预约台 | `repair_skillband.service` | `src/reedservice/repair_skillband/decisions.py` `src/reedservice/repair_skillband/contracts.py` | `tests/test_repair_skillband.py` |
| M5 bench_turnover | 按闭合返修率与忙碌度校准推荐顺序 | `bench_turnover.service` | `src/reedservice/bench_turnover/decisions.py` `src/reedservice/bench_turnover/contracts.py` | `tests/test_bench_turnover.py` |
| M6 capacity_calendar | 剩余机台窗口须覆盖消毒及验收时长 | `capacity_calendar.service` | `src/reedservice/capacity_calendar/decisions.py` `src/reedservice/capacity_calendar/contracts.py` | `tests/test_capacity_calendar.py` |
| M7 appointment_options | 按交付门槛生成业务动作，附参考数据和诊断。 | `appointment_options.service` | `src/reedservice/appointment_options/publication.py` `src/reedservice/appointment_options/contracts.py` | `tests/test_appointment_options.py` |
| M8 repair_trial | 以工单为单位做返修表现重排试验；记录不足时借旧排序补位，并对曝光/到店逐档对账。 | `repair_trial.service` | `src/reedservice/repair_trial/ranking.py` `src/reedservice/repair_trial/contracts.py` `src/reedservice/repair_trial/scenario.py` `src/reedservice/repair_trial/readback.py` | `tests/test_repair_trial.py` |

## 边界回归

| 编号 | 业务边界 | 处理位置 | 测试 |
|---|---|---|---|
| TRAP-54 | 更新词条后下一次检索使用新展开。 | `src/reedservice/instrument_terms/rewrite.py` | `tests/test_instrument_terms.py::TestBusinessRules::test_replacement_drops_previous_expansion` |
| TRAP-50 | 两个召回通道用名次合并，重复候选未重复占位。 | `src/reedservice/bench_slots/retrieval.py` | `tests/test_bench_slots.py::TestBusinessRules::test_reciprocal_ranking` |
| TRAP-42 | 未来版本及撤回记录被排除。 | `src/reedservice/bench_slots/retrieval.py` | `tests/test_bench_slots.py::TestBusinessRules::test_visibility_clock` |
| TRAP-43 | 没有可交付候选时给出空动作和原因。 | `src/reedservice/appointment_options/publication.py` | `tests/test_appointment_options.py::TestBusinessRules::test_empty_decision` |
| TRAP-53 | 同条业务记录重放时其他写请求不会改写结果；重排在预期版本中确定。 | `src/reedservice/desk.py` | `tests/test_release_lifecycle.py::TestReleaseLifecycle::test_request_does_not_inherit_previous_candidates` |
| TRAP-26 | 两个调用方不能用同一旧版本各自推进发布。 | `src/reedservice/desk.py` | `tests/test_release_lifecycle.py::TestReleaseLifecycle::test_stale_revision_does_not_publish` |
| TRAP-14 | 同一批内重复业务键被一并隔离。 | `src/reedservice/instrument_terms/service.py` | `tests/test_instrument_terms.py::TestBusinessRules::test_reject_duplicate_references` |
| TRAP-44 | 未知主版本回落并输出来源，不用未映射的高置信字段。 | `src/reedservice/booking_feature_map/decisions.py` | `tests/test_booking_feature_map.py::TestBusinessRules::test_unmapped_reading_has_fallback` |
| TRAP-31 | 极端 logit 转换为有限的概率。 | `src/reedservice/bench_turnover/decisions.py` | `tests/test_bench_turnover.py::TestBusinessRules::test_extreme_logit` |
| TRAP-23 | 档期结束端点不能排入新任务。 | `src/reedservice/capacity_calendar/decisions.py` | `tests/test_capacity_calendar.py::TestBusinessRules::test_exclusive_end` |
| TRAP-61 | 同一工单改期只复用首次试验分组，不随新查询翻组。 | `src/reedservice/journal.py` `src/reedservice/repair_trial/contracts.py` | `tests/test_repair_trial.py::TestRepairTrialRules::test_reschedule_same_work_order_keeps_arm_and_records_new_exposure` |
| TRAP-62 | 返修记录凑不齐新排序档数时仍交付旧排序借档备选，并逐档标注来源与原因。 | `src/reedservice/repair_trial/ranking.py` | `tests/test_repair_trial.py::TestRepairTrialRules::test_treatment_reorders_and_borrows_legacy_slots_when_records_short` |
| TRAP-63 | 到店回报只对工单实际展示过的档期入账；没见过的档期与未知工单拒收留痕。 | `src/reedservice/desk.py` `src/reedservice/journal.py` | `tests/test_repair_trial.py::TestRepairTrialRules::test_arrival_reconciles_displayed_slots_and_is_idempotent` |
| TRAP-64 | 同一回报重试不重复计入到店；同号不同内容返回 `report_conflict`。 | `src/reedservice/desk.py` | `tests/test_repair_trial.py::TestRepairTrialRules::test_arrival_reconciles_displayed_slots_and_is_idempotent` |
| TRAP-65 | 样例改期与补档端到端跑通，台账两组曝光/到店数与 62 项核对一致。 | `src/reedservice/repair_trial/scenario.py` | `tests/test_repair_trial.py::TestRepairTrialScenarioRun::test_curated_scenario_reconciles_both_arms_from_ledger` |
