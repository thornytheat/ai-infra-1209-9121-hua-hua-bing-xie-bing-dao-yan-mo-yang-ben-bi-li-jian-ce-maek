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
