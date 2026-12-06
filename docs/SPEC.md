# 规格契约 · `travel_ab_governor`

## 1. 模块输入输出与 DAG 依赖边界

1. `trip_hash_assigner` → 无业务子包依赖。输入 `ArmWeightSpec` 与 `corp_user_id`，输出严格守恒 `10000` 槽位的 `LayerAllocationPlan` 与 `UnitBucketHit`。
2. `flight_epoch_store` → 依赖 `core.ab_epoch_db` 与 `trip_hash_assigner.contracts`。维护实验层周期状态 `DRAFT -> STAGED -> ACTIVE -> REVERTED/RETIRED` 与 UTC `[effective_from, effective_to)` 互斥校验。
3. `layer_ortho_grid` → 依赖 `core.ab_epoch_db`、M1/M2 的 `contracts` 与 `service`。执行域互斥选择、实验前协变量围栏、纯扩量留桶挽留与跨臂迁移审计及 `SHA-256` 分流计划缓存。
4. `ratio_srm_checker` → 依赖 `trip_hash_assigner.contracts`。输出 `SrmCheckReport` 与 `WelfordMetricSummary`。
5. `refund_spike_watch` → 依赖 `flight_epoch_store.contracts` 与 `ratio_srm_checker`。监控各组机酒退改率飙升并输出 `RefundSpikeReport`。
6. `circuit_revert_ctrl` → 依赖 `flight_epoch_store`、`ratio_srm_checker.contracts`、`refund_spike_watch.contracts`。执行优先级裁决并通过 WAL CAS 原子回切至对照组。
7. `travel_ab_verdict` → 依赖 `core.ab_epoch_db` 与 M1–M6 公开门面。生成并落盘 `TrafficSplitVerdict` 与 `GovernanceCycleSummary`。

## 2. 核心数学与数值容限

- **Hamilton 最大余额分配**：整数槽位 $s_k = \lfloor w_k T / \sum w \rfloor$，将余数 $T - \sum s_k$ 按小数余数降序补 1，严格保证 $\sum s_k = 10000$。
- **卡方 SRM p 值**：$\chi^2 = \sum_k \frac{(O_k - E_k)^2}{E_k}$，通过标准库正则化不完全伽马函数 $Q(df/2, \chi^2/2)$ 计算精确上尾 p 值，低于 $\alpha = 0.001$ 触发 `SRM_RATIO_MISMATCH_BREACH`。
- **Max-shifted LogSumExp / Softmax 与截断 Log-Odds**：对极端分值 `±500` 平移最大值防溢出，相对高精度参考误差 `< 1e-6`。
- **Welford 单趟方差**：对大偏置金额（如 `100520.0 + delta`）及全常数臂保持非负方差且 `std = sqrt(var + eps)` 不除零。
- **实验前协变量围栏**：严格过滤 `event_ts < layer_effective_from` 的历史订单，完全隔离实验曝光后订单与退改行为。
- **留桶挽留规则**：仅当后继周期相对前驱是「纯扩量」（同层/同域/同盐、生效窗相邻无越界、代码版本未变、未移除臂、至少一个继承臂槽位扩大）时，原命中扩量臂的用户按其前驱哈希原地保留，不因新配额重算流向他臂。
- **比例护栏双口径**：存量（留桶）曝光按其原始周期配额做卡方检验，新增分流按新配额做卡方检验；`SRM_BREACH` 仅由新增分流失衡触发，存量自身偏离记为 `STOCK_EXPOSURE_IMBALANCE` 单独告警而不单独停机。

## 3. 退化原因码表

| 原因码 | 触发场景 |
|---|---|
| `EPOCH_WINDOW_OVERLAP` | 同实验层两个未结束周期半开 UTC 区间相交 |
| `STALE_EPOCH_LOCK` | CAS `expected_lock` 与 WAL 当前 `lock_version` 不一致 |
| `EMPTY_EXPOSURE_WINDOW` | SRM 检测窗口曝光总量为 0 |
| `ZERO_EXPOSURE_ARM` / `ZERO_BOOKING_ARM` | 某实验组曝光或成单数为 0，防止 `0/0` 异常 |
| `SRM_RATIO_MISMATCH_BREACH` | 卡方 SRM p 值低于置信阈值触发熔断 |
| `REFUND_SPIKE_BREACH` | 机酒退改率 Z-score 或绝对上限超标触发自动回切 |
| `ORTHO_DOMAIN_DAG_CYCLE` | 实验域依赖图存在有向环 |
| `PURE_EXPANSION_STICKY` | 单纯扩量周期内原命中扩量臂的用户被原位保留（未流出） |
| `RETENTION_DENIED_MIGRATE` | 原臂在新周期已不存在或转为对照组，保留被拒并记录跨臂迁移 |
| `PIN_INVALIDATED_STRICT` | 周期越界 / 推版 / 非纯扩量推进使旧留桶计划失效，强制严格重算 |
| `REVERTED_CONTROL` | 熔断回切后原留桶用户回落对照组并留痕 |
| `STOCK_EXPOSURE_IMBALANCE` | 存量（留桶）曝光占比相对原周期偏离，单独标记但不单独停机 |
| `NEW_SPLIT_IMBALANCE` | 新增分流相对新配额失衡，触发 SRM 停机 |
