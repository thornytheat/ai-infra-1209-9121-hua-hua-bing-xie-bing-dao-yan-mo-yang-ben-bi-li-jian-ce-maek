# 技术规格契约 (`skate_blade_ab`)

## 1. 数据契约与精度约定

### 1.1 时间区间与时区约定
- 所有实验窗口均采用 UTC 半开区间 `[exp_start_utc, exp_end_utc)`。
- 输入时间字符串支持 `Z` 后缀或显式时区偏移（如 `+08:00`），解析后统一归一化为 UTC；不带时区信息的裸时间字符串按配置拒绝或显式标记。
- 当同一 `layer_id` 内的两个活动窗口满足 `max(s1, s2) < min(e1, e2)` 且槽位区间存在交集时，路由契约标记 `WINDOW_OVERLAP_CONFLICT` 冲突并保留完整冲突对信息。

### 1.2 分流槽位与互斥仲裁公式
- 槽位映射：
  `slot = int.from_bytes(sha256(f"{routing_salt}:{layer_id}:{unit_key}").digest()[:8], "big") % 10000`
- 仲裁排序键（降序优先）：
  `(-priority_rank, -specificity_score, mutex_domain, exp_key, arm_id)`
- 同 `mutex_domain` 仅允许排名最高的一个激活实验生效，其余同域命中进入 `suppressed_arms` 列表；不同 `mutex_domain` 之间正交共存。

### 1.3 数值稳定性与误差容限
- **平移 LogSumExp / Softmax**：
  - 设输入向量为 $z \in \mathbb{R}^K$，温度参数 $T > 0$，缩放后 $s_i = z_i / T$，$m = \max_j s_j$。
  - $\mathrm{LSE}(s) = m + \ln \sum_{j=1}^K \exp(s_j - m)$，$p_i = \exp(s_i - \mathrm{LSE}(s))$。
  - 数值容限：在 $[-500, +500]$ 极端 Logits 范围内，与 50 位精度 `decimal.Decimal` 参考结果的最大绝对误差 `atol < 1e-6`，且 $\sum_i p_i$ 与 `1.0` 误差 `< 1e-12`。
- **Welford 单趟方差**：
  - $\mu_n = \mu_{n-1} + \frac{x_n - \mu_{n-1}}{n}$，$M_{2,n} = M_{2,n-1} + (x_n - \mu_{n-1})(x_n - \mu_n)$。
  - 样本方差 $s^2 = M_{2,n} / (n - 1)$，Z-score 归一化使用 $\sqrt{\max(s^2, 0) + \epsilon}$（$\epsilon = 10^{-9}$）。
- **CUPED 减方差估计**：
  - $\theta = \frac{\mathrm{Cov}(Y, X)}{\mathrm{Var}(X) + \epsilon}$，当 $\mathrm{Var}(X) < \epsilon$ 时令 $\theta = 0$。
  - 调整后指标 $Y_{\mathrm{cuped}} = Y - \theta (X - \bar{X})$。
- **Helmholtz 自由能 OOD 检测**：
  - $F(z) = -T \cdot \mathrm{LSE}(z / T)$。
  - 当 $F(z) > \tau_{\mathrm{energy}}$ 时判定为分布外请求，返回 `OOD_REJECTED`。

## 2. 退化与异常原因码清单

| 原因码 | 触发条件 | 所属模块 |
|---|---|---|
| `WINDOW_OVERLAP_CONFLICT` | 同层多个实验生效时间窗与槽位存在交集 | `rink_req_router` |
| `INVALID_TIMESTAMP_TZ` | 请求或实验时间戳缺失时区或格式非法 | `rink_req_router` |
| `MUTEX_DOMAIN_PREEMPTED` | 同互斥域内低优先级实验被高优先级实验抢占 | `hollow_mutex_matrix` |
| `SRM_DETECTED` | 流量分配卡方检验 `p_value < srm_alpha` | `rocker_srm_probe` |
| `ZERO_VARIANCE_DEGENERATE` | 刃差序列所有观测值相等，方差为 0 | `rocker_srm_probe` |
| `DIRTY_METRIC_QUARANTINED` | 出现负数计数、返工数大于总单数或非有限浮点值 | `edgebite_breaker_gate` |
| `TRIP_ROLLBACK` | 啃冰返工率或刃差指标触发熔断阈值并自动回切 | `edgebite_breaker_gate` |
| `STALE_VERSION_CONFLICT` | 提交的 `expected_version` 与当前存储版本不一致 | `skate_exp_registry` |
| `TAMPER_HASH_MISMATCH` | 台账重算哈希与存储 `entry_hash` 不一致 | `blade_ab_ledger` |
| `OOD_REJECTED` | Helmholtz 自由能高于允许阈值 | `rink_guard_eval` |
| `EMPTY_ARM` / `ZERO_POSITIVE_LABELS` | 评测分桶无样本或正样本数为 0 | `rink_guard_eval` |
| `STALE_CALIBRATION_CONFLICT` | 校准单绑定的 `config_hash` 与当前活动配置不一致（并发换版后旧校准回切） | `blade_calibration_sheet` / `edgebite_breaker_gate` |
| `MEASUREMENT_WITHDRAWN` | 失准量测被撤回，依赖它的停磨决定被置空并触发重新裁定 | `blade_calibration_sheet` / `edgebite_breaker_gate` |

## 3. 赛前校准单与每鞋停磨裁定契约

### 3.1 校准单归一化（单位/零点不变性）
- 校准单 `CalibrationSheet` 密封时绑定 `exp_key` 与 `config_hash`，记录源单位（`mm`/`inch`）与仪表零点偏移 `gauge_zero_offset`。
- 归一化统一在熔断判定之前执行：
  - 毫米：`normalized_mm = raw - gauge_zero_offset`
  - 英寸：先按 `1 inch = 25.4 mm` 精确换算，`normalized_mm = raw * 25.4 - gauge_zero_offset * 25.4`
- 不变式：同一物理批次无论以毫米、英寸还是带大常数光学零点上报，归一化序列与停磨结论必须一致（测试以 `assertAlmostEqual(places=9)` 约束）。

### 3.2 陈旧校准拒签
- 并发换版使全局 `config_hash` 轮换后，密封于旧版本的校准单状态置为 `SUPERSEDED`。
- 熔断评估在签发任何回切凭证前调用 `require_current_sheet`；不匹配即抛 `STALE_CALIBRATION_CONFLICT`，HTTP 返回 `409`，旧校准不得签发回切。
- 回切凭证 `TripRollbackCertificate` 额外携带 `calibration_sheet_id` 与 `calibration_fingerprint` 以备审计。

### 3.3 量测撤回与重新裁定
- 撤回量测将其状态置为 `WITHDRAWN` 并从活动序列剔除；所有依赖该量测的已签发决定按血缘（`decision_lineage`）被置空（`DECISION_VACATED`）。
- 受影响鞋以当前证据重新裁定：仍确证啃冰则 `DECISION_REAFFIRMED` 维持停磨，否则 `DECISION_REVISED` 放行；撤回与重裁事件均写入哈希链台账。

### 3.4 混批每鞋停磨范围
- 每鞋输出 `HALT_GRIND` / `RELEASE_TO_COMPETE` / `INCONCLUSIVE_WATCH` / `MEASUREMENT_WITHDRAWN`。
- 仅确证啃冰（达材料化比率、强证据计数或刃差超阈）触发停磨；高弧跳刀在零确证啃冰时显式放行（`THIN_ROCKER_JUMP_EVIDENCE_RELEASED`），样本不足只给 `INCONCLUSIVE_WATCH`，绝不误停。

### 3.5 十万双性能预算
- 流式单趟路径 `adjudicate_batch_streaming` 不物化输入、逐单位内联判定、仅保留停磨键，峰值分配与批量大小解耦。
- 验收预算：相对朴素全量基线，耗时比 `<= 0.80`（降两成以上），峰值内存比 `<= 1.5`；由 `scripts/bench_stop_grind.py` 与 `test_stop_grind_perf.py` 强制。
