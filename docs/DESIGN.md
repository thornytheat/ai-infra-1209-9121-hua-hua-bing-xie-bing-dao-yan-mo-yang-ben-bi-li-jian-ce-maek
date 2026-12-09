# 花滑冰鞋冰刀研磨技师推荐互斥分流与啃冰返工熔断引擎 设计文档

## 1. 项目定位与核心目标
- 应用领域：AI/ML - 搜索与推荐（在线实验分流与质量熔断护栏）
- 工程定位：面向冰场装备部的纯标准库后端引擎，将确定性加盐分流、互斥层仲裁、SRM 偏移监测、啃冰返工自动熔断、SQLite WAL 乐观锁配置发布与哈希链审计台账联动为一体。
- 目标场景：冰场装备部主管管理花滑冰刀研磨技师推荐实验时，确保高危几何参数实验互不干扰，并在刃弧偏斜或啃冰返工率异常飙升时自动回切至对照组并留下可核验凭证。

## 2. 系统模块划分与调用入口
| 子系统模块 | 核心职责 | 对外入口 | 核心实现 | 测试套件 |
|---|---|---|---|---|
| `rink_req_router` | SHA-256 加盐槽位路由与 UTC 半开时间窗过滤 | `CLI assign` / `POST /api/assign` | `src/skate_blade_ab/rink_req_router/service.py` | `tests/test_rink_req_router.py` |
| `hollow_mutex_matrix` | 互斥域与正交层顺序无关优先级仲裁 | `CLI assign` / `POST /api/assign` | `src/skate_blade_ab/hollow_mutex_matrix/service.py` | `tests/test_hollow_mutex_matrix.py` |
| `rocker_srm_probe` | 卡方 SRM 偏移检测与 Welford 在线刃差方差统计 | `POST /api/srm/probe` | `src/skate_blade_ab/rocker_srm_probe/service.py` | `tests/test_rocker_srm_probe.py` |
| `edgebite_breaker_gate` | 啃冰与刃弧偏斜返工护栏判定及自动熔断 | `CLI breaker` / `POST /api/breaker/evaluate` | `src/skate_blade_ab/edgebite_breaker_gate/service.py` | `tests/test_edgebite_breaker_gate.py` |
| `blade_uplift_eval` | 平移 LogSumExp/Softmax 匹配打分与 CUPED 增益估计 | `CLI uplift` / `POST /api/eval/uplift` | `src/skate_blade_ab/blade_uplift_eval/service.py` | `tests/test_blade_uplift_eval.py` |
| `skate_exp_registry` | SQLite WAL 乐观锁实验发布/回滚与 `config_hash` 广播 | `CLI registry` / `POST /api/experiments/publish` | `src/skate_blade_ab/skate_exp_registry/service.py` | `tests/test_skate_exp_registry.py` |
| `blade_ab_ledger` | SHA-256 哈希链分流与熔断台账及原子 JSON 导出 | `CLI ledger` / `GET /api/ledger/verify` | `src/skate_blade_ab/blade_ab_ledger/service.py` | `tests/test_blade_ab_ledger.py` |
| `rink_guard_eval` | Helmholtz 自由能 OOD 拒判与空桶/零正样本安全评测 | `CLI uplift` / `POST /api/eval/uplift` | `src/skate_blade_ab/rink_guard_eval/service.py` | `tests/test_rink_guard_eval.py` |
| `blade_calibration_sheet` | 赛前校准单密封、英寸/零点归一化、量测血缘与撤回、陈旧校准守卫 | `CLI calibrate` / `POST /api/calibration/seal` | `src/skate_blade_ab/blade_calibration_sheet/service.py` | `tests/test_blade_calibration_sheet.py` |
| 每鞋停磨裁定（熔断扩展） | 混批 per-unit 停磨范围、撤回重裁、十万双流式评估 | `CLI adjudicate`/`withdraw`/`bench` / `POST /api/breaker/adjudicate` | `src/skate_blade_ab/edgebite_breaker_gate/service.py` | `tests/test_unit_stop_grind.py`、`tests/test_calibration_e2e.py`、`tests/test_stop_grind_perf.py` |

## 3. 关键边界条件与防错设计
| 边界场景 | 潜在风险 | 本项目设计策略 | 代码实现 | 验证测试 |
|---|---|---|---|---|
| 同一实验同层时间窗重叠 | 同一请求同时命中两版实验导致流量污染 | 统一转换 UTC 半开区间 `[start, end)` 并检测时间与槽位交集，显式标记冲突 | `src/skate_blade_ab/rink_req_router/service.py` | `tests/test_rink_req_router.py::TestRinkReqRouter::test_overlapping_windows_flagged` |
| 多互斥规则输入顺序变化 | 按遍历顺序覆盖导致分流结果随配置顺序抖动 | 按显式复合键排序仲裁（优先级、特异度、互斥域、实验键）输出确定性胜出者与冲突审计 | `src/skate_blade_ab/hollow_mutex_matrix/service.py` | `tests/test_hollow_mutex_matrix.py::TestHollowMutexMatrix::test_order_invariant_arbitration` |
| 光学刃差仪大偏置或零方差 | 传统平方差公式出现负方差 `NaN` 或零方差除零 | 单趟 Welford 算法计算增量均值与 `M2`，并在 `sqrt(var + eps)` 内加稳定项 | `src/skate_blade_ab/rocker_srm_probe/service.py` | `tests/test_rocker_srm_probe.py::TestRockerSrmProbe::test_welford_large_offset_and_zero_variance` |
| 并发发版与陈旧提交竞争 | 旧版本号提交静默覆盖最新熔断回滚状态 | SQLite `BEGIN IMMEDIATE` 事务内校验 `expected_version` 并拒绝过期写入 | `src/skate_blade_ab/skate_exp_registry/service.py` | `tests/test_skate_exp_registry.py::TestSkateExpRegistry::test_stale_version_rejected` |
| 实验发版或熔断后旧缓存复用 | 互斥矩阵或熔断阈值继续使用过期配置 | 注册中心更新时计算新 `config_hash` 并广播失效矩阵、熔断器与台账缓存 | `src/skate_blade_ab/skate_exp_registry/service.py` | `tests/test_end_to_end.py::TestEndToEnd::test_breaker_trip_invalidates_caches_and_rolls_back` |
| 极端 Logits 与 OOD 冰刀请求 | `exp(x)` 溢出产生 `NaN` 或对异常冰刀给高置信误判 | 平移 LogSumExp 对齐高精度 `Decimal` 基线，并用 Helmholtz 自由能阈值拒识 OOD | `src/skate_blade_ab/blade_uplift_eval/service.py` | `tests/test_blade_uplift_eval.py::TestBladeUpliftEval::test_extreme_logits_decimal_parity` |
| 空分流桶或全负样本评测 | 计算 Precision/Recall/F1/NDCG 时发生 `0/0` 异常 | 显式区分空桶、零正样本与全负样本状态码，安全返回 0 并累计跳过计数 | `src/skate_blade_ab/rink_guard_eval/service.py` | `tests/test_rink_guard_eval.py::TestRinkGuardEval::test_empty_arm_and_zero_positives_safe` |
| 持久化路径不可写 | 服务启动或落盘阶段直接崩溃 | WAL 存储初始化失败时降级到内存存储并保留降级原因标记 | `src/skate_blade_ab/rink_wal_store.py` | `tests/test_end_to_end.py::TestEndToEnd::test_unwritable_db_path_graceful_fallback` |
| 刃槽量测以英寸上报或带仪表零点偏移 | 单位/零点差异使同批冰刀停磨结论抖动 | 熔断评估前经校准单统一归一化为无偏移毫米，保证单位/零点不变性 | `src/skate_blade_ab/blade_calibration_sheet/service.py` | `tests/test_blade_calibration_sheet.py::TestBladeCalibrationSheet::test_mm_and_inch_normalize_to_identical_mm_series`、`tests/test_calibration_e2e.py::test_unit_and_zero_point_invariance_same_verdict` |
| 并发换版后旧校准仍尝试签发回切 | 过期校准单静默签发错误回滚 | 校准单绑定 `config_hash`，回切前强制 `require_current_sheet`，不匹配抛 `STALE_CALIBRATION_CONFLICT`（HTTP 409） | `src/skate_blade_ab/edgebite_breaker_gate/service.py` | `tests/test_unit_stop_grind.py::TestStaleCalibrationGuard::test_stale_calibration_cannot_sign_rollback` |
| 失准量测撤回后旧停磨决定残留 | 已停磨鞋无法恢复、无辜跳刀错过比赛 | 按决定血缘置空旧裁定并用当前证据重新裁定，维持/改判状态留痕入哈希链 | `src/skate_blade_ab/edgebite_breaker_gate/service.py` | `tests/test_calibration_e2e.py::test_withdrawal_re_adjudicates_issued_halt_and_releases_innocent` |
| 混批确证啃冰与证据稀薄高弧跳刀并存 | 一刀切停磨误伤或全量放行漏拦 | per-unit 分级：仅确证啃冰停磨，零确证的高弧跳刀显式放行，样本不足给观察态 | `src/skate_blade_ab/edgebite_breaker_gate/service.py` | `tests/test_unit_stop_grind.py::TestPerUnitAdjudication::test_mixed_batch_scopes_halts_to_risky_skates_only` |
| 十万双批量评估耗时与内存失控 | 全量物化导致延迟与峰值内存随批量膨胀 | 单趟流式内联判定、仅保留停磨键；基准强制耗时比 ≤0.8、内存比 ≤1.5 | `src/skate_blade_ab/benchmark.py`、`scripts/bench_stop_grind.py` | `tests/test_stop_grind_perf.py` |

## 4. 核心一致性与工程不变式
- **版本单调与配置传播一致性**：每次实验发布、熔断或回滚都会使 `version` 严格递增 1 并生成新的 `config_hash`，随后同步写入失效事件表并清理下游缓存，杜绝跨版本配置混用。
- **哈希链不可篡改与原子导出**：台账每条记录通过 `seq_no`、`config_hash` 与 `prev_hash` 计算 SHA-256 摘要；快照导出先写入同目录临时文件再 `os.replace` 替换。
- **幂等与确定性重放**：相同 `routing_salt`、请求特征与 `config_hash` 在任意打乱候选规则顺序下产生完全一致的分流组与仲裁路径。

## 5. 当前范围与运行边界
- 纯 Python 3.11 标准库离线自足运行，不依赖第三方包、外网服务或专用硬件加速器。
- 已知非目标范围：不包含硬件研磨机 PLC 串口直连驱动与多节点分布式 Raft 共识同步。
