> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 花滑冰鞋冰刀研磨技师推荐互斥分流与啃冰返工熔断引擎 (`skate_blade_ab`)

面向冰场装备部主管的花滑冰刀研磨技师推荐在线实验分流与质量护栏后端引擎，采用 **Python 3.11 纯标准库** 实现，提供结构化 CLI 与 `ThreadingHTTPServer` JSON API，零第三方运行时依赖。

## 核心能力

1. **确定性加盐分流与半开时间窗**：基于 SHA-256（`0..9999` 槽位）执行可重现分桶，强制采用 UTC 半开区间 `[exp_start_utc, exp_end_utc)` 并检出同层重叠窗口冲突。
2. **互斥域与正交层顺序无关仲裁**：在 ROH 凹槽半径层（`roh_hollow_layer`）与刀弧滚圆保护层（`rocker_profile_layer`）之间按优先级与互斥域执行顺序无关裁决，按 `config_hash` 缓存。
3. **SRM 卡方检验与 Welford 方差监控**：对冰刀左右刃水平差与流量配比进行卡方 SRM 检验和单趟在线 Welford 均值/方差估计，抗大常数偏置与零方差退化。
4. **啃冰返工自动熔断回切**：监控治疗组相对对照组的啃冰/刃弧偏斜返工率与 Wilson 置信上界，超阈值即自动触发熔断并生成回切凭证。
5. **数值稳定评分与 CUPED 增益评估**：采用平移 LogSumExp/Softmax（相对 50 位 `Decimal` 基线误差 `< 1e-6`）与 CUPED 协方差减方差估计量评估技师匹配增益。
6. **乐观锁实验注册与配置指纹广播**：基于 SQLite WAL `BEGIN IMMEDIATE` 与 `expected_version` 校验阻止陈旧覆盖，并将 `config_hash` 失效事件广播至互斥矩阵、熔断闸门与哈希台账。
7. **SHA-256 哈希链审计台账**：串联每次分流决策、配置轮换与熔断回切事件，支持全链防篡改核验与临时文件替换式原子 JSON 导出。
8. **Helmholtz 自由能 OOD 拒判与空桶安全评测**：利用自由能门限拦截分布外冰刀请求，并在零正样本或空分流桶条件下安全输出诊断指标。
9. **赛前校准单与单位/零点不变归一化**：熔断评估回读密封校准单，将英寸与带光学零点偏移的刃槽量测统一归一化为无偏移毫米；同批冰刀在任何量测约定下停磨结论一致。
10. **陈旧校准拒签与量测撤回重裁**：校准单绑定 `config_hash`，并发换版后旧校准触发 `STALE_CALIBRATION_CONFLICT`（HTTP 409）不得签发回切；撤回失准量测后按血缘置空并重裁已签发的停磨决定，全程写入哈希链。
11. **混批每鞋停磨范围裁定**：仅对确证啃冰鞋签发 `HALT_GRIND`，证据稀薄的高弧跳刀显式 `RELEASE_TO_COMPETE`，样本不足给 `INCONCLUSIVE_WATCH`，不误伤无辜。
12. **十万双流式性能预算**：单趟流式评估将峰值内存与批量解耦，相对朴素全量基线耗时降两成以上、峰值内存不超过 1.5 倍（`bench` 子命令可复现）。

## 快速运行

```bash
# 运行全部单元测试
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 运行端到端演示（正常链路 + 退化/熔断链路）
PYTHONPATH=src python3 -m skate_blade_ab.cli demo
PYTHONPATH=src python3 -m skate_blade_ab.cli degraded

# 启动 HTTP JSON API（默认监听 8000，Docker Compose 映射 22121:8000）
PYTHONPATH=src python3 -m skate_blade_ab.server --host 0.0.0.0 --port 8000

# 密封赛前校准单 → 校准驱动熔断评估（陈旧校准返回 409）
PYTHONPATH=src python3 -m skate_blade_ab.cli calibrate --input sample_data/calibration_sheet.json

# 混批每鞋停磨裁定（确证啃冰停磨 / 稀薄跳刀放行），加 --streaming 走流式低内存路径
PYTHONPATH=src python3 -m skate_blade_ab.cli adjudicate --input sample_data/mixed_batch_adjudication.json

# 十万双性能基准：耗时比 ≤0.8、峰值内存比 ≤1.5
PYTHONPATH=src python3 -m skate_blade_ab.cli bench --size 100000 --runs 3
```

## 目录结构

- `src/skate_blade_ab/rink_req_router/`：SHA-256 加盐分桶与 UTC 半开实验窗路由
- `src/skate_blade_ab/hollow_mutex_matrix/`：互斥域与正交实验层优先级仲裁
- `src/skate_blade_ab/rocker_srm_probe/`：卡方 SRM 探测与 Welford 刃差监控
- `src/skate_blade_ab/edgebite_breaker_gate/`：啃冰/刃弧返工护栏与自动熔断回切
- `src/skate_blade_ab/blade_uplift_eval/`：平移 Softmax/LogSumExp 与 CUPED 增益估计
- `src/skate_blade_ab/skate_exp_registry/`：SQLite WAL 乐观锁实验发布与 `config_hash` 广播
- `src/skate_blade_ab/blade_ab_ledger/`：SHA-256 哈希链审计台账与原子快照导出
- `src/skate_blade_ab/rink_guard_eval/`：Helmholtz 自由能 OOD 拒判与空桶安全评测
- `src/skate_blade_ab/blade_calibration_sheet/`：赛前校准单密封、英寸/零点归一化与量测撤回血缘
- `src/skate_blade_ab/benchmark.py` 与 `scripts/bench_stop_grind.py`：十万双停磨裁定耗时/内存基准
- `configs/`：护栏策略与实验层种子配置
- `sample_data/`：分流请求、脏数据熔断、校准单、混批裁定与模型评估样例
- `tests/`：模块单元测试、校准/撤回端到端测试、性能门禁与端到端集成测试
