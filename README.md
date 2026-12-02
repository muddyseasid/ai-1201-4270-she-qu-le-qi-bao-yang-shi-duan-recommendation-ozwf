> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 社区乐器保养时段推荐

社区乐器保养接待员用它处理管乐返保档期申请，输出兼容合作站数据后的可预约时段。合作站字段变更，保持可预约时段并给出降级原因。

## 终端演示

```sh
PYTHONPATH=src python3 -m reedservice demo
python3 -m unittest -v
PYTHONPATH=src python3 -m reedservice seed
PYTHONPATH=src python3 -m reedservice book-bench sample_data/request.json
PYTHONPATH=src python3 -m reedservice status
```

`demo` 在临时库跑完初始发布、增量、降级、回滚和复查。`seed`、`publish`、`book-bench` 与 `status` 则共享 `--db` 所指的 SQLite 台账，进程重启可继续使用。首次样本发布的预期版本为 0；同一个导入命令可以重复执行。

## 返修表现排序试验（改期 + 补档 + 到店对账）

```sh
PYTHONPATH=src python3 -m reedservice repair-trial
PYTHONPATH=src python3 -m reedservice --db state/repair-trial.sqlite3 trial-readback
```

`repair-trial` 复用 `sample_data/reed_bench_availability.json` 的基线台账与查询，按 `sample_data/repair_trial.json` 跑一轮完整试跑：

1. 发布基线（版本 1）与 `repair_trial` 策略（版本 2：新排序只接纳 `observed_repairs>=10` 且 `closed_repairs>=1` 的档期，目标 2 档）。
2. 四个工单首次预约：`WO-TRIAL-CTL-1`、`WO-TRIAL-001`、`WO-TRIAL-003` 确定性分到旧排序组（`control`，其中 `WO-TRIAL-003` 曝光后不到店，作为率值分母），`WO-TRIAL-NEW-1` 分到返修新排序组（`treatment`）。
3. 处理组中 `replacement-b`（观察 10/闭合 7/退回率 0.41，返修分 0.656）够格原生排序；`replacement-a`（观察 8）记录不足被挡在新排序外，系统按旧排序顺序借它补第二档，标记 `legacy_borrowed` 与 `repair_records_below_floor`——接待始终有两个可约备选。
4. `WO-TRIAL-NEW-1` 用 `at=20010`、`appointment_at=20024` 改期再查：分组仍为 `treatment`（`assignment_reused=true`），产生第二次曝光。
5. 提交 6 笔回报（含同一回报重试、未展示的 `replacement-c`、未知工单、同号不同内容冲突），台账逐档对账并幂等入账。

报告写入 `state/repair-trial-report.json`，内置 62 项核对全部通过；从预约台账回读的两组数字为：

| 试验组（按工单 sticky） | 曝光行数 | 曝光工单 | 到店回报 | 到店工单 | 工单到店率 | 档口到店率 |
|---|---:|---:|---:|---:|---:|---:|
| control（旧排序） | 6 | 3 | 2 | 2 | 66.7%（2/3） | 33.3%（2/6 档对） |
| treatment（返修新排序） | 4 | 1 | 2 | 1 | 100%（1/1） | 100%（2/2 档对） |

处理组按档期来源再拆：`repair_native`（b，两次曝光）到店 1；`legacy_borrowed`（借用旧排序的 a，两次曝光）到店 1。借档到店计入该工单所在处理组的到店率，同时在 `ranking_sources.legacy_borrowed` 单独归桶，不冒充新排序原生成绩。拒收留痕 2 笔（`replacement-c` 从未展示、`WO-TRIAL-NEVER-SEEN` 无分配）；`ARR-TRIAL-001/003` 重试各返回 `replayed:true`，`arrival_reports` 仅 6 行、`accepted` 4 行。

HTTP 侧同样可用：服务启动后 `POST /api/outcomes` 提交回报（路由见 `GET /routes`），字段与 CLI `arrival` 一致。业务规则与回归索引见 [规则和回归索引](docs/DEPTH.md) 的 M8 与 TRAP-61～65，契约见 [接口与数据契约](docs/SPEC.md)。

## 本机 API

```sh
docker compose up -d --build --wait
docker compose exec -T app python3 -m reedservice seed
curl -s http://127.0.0.1:18369/healthz
curl -s http://127.0.0.1:18369/routes
curl -s http://127.0.0.1:18369/api/book-bench \
  -H 'Content-Type: application/json' \
  -H 'Authorization: Bearer reedservice-replay-local' \
  --data-binary @sample_data/request.json
docker compose down
```

如需更换本机监听端口，启动 Compose 时设置 `HTTP_PORT`。CLI 可用 `--db` 指定台账位置。

到店回报走同一鉴权与台账：

```sh
curl -s http://127.0.0.1:18369/api/outcomes \
  -H 'Content-Type: application/json' \
  -H 'Authorization: Bearer reedservice-replay-local' \
  --data-binary @sample_data/arrival-report.json
```

回报按 `report_id` 幂等，并与该工单实际展示过的档期对账；重试同一文件只返回 `replayed` 回执。

`sample_data/reed_bench_availability.json` 保存可重放的台账变更和查询请求，`sample_data/repair_trial.json` 保存返修排序试验的事件脚本。服务应答包含发布版本、各模块所用配置、结果和降级原因。业务字段见 [接口与数据契约](docs/SPEC.md)，业务规则与单独的回归测试见 [规则和回归索引](docs/DEPTH.md)。
