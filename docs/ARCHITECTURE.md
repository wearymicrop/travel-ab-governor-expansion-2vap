# 架构与核心设计 · travel_ab_governor — 航旅机酒推荐正交实验分流与流量互斥熔断引擎

- **运行栈**：Python 3.11 标准库（CLI + HTTP JSON API + SQLite WAL）
- **核心机制**：利用 SHA-256 加盐 Murmur 混淆哈希与 Hamilton 最大余额法分配 10000 守恒槽位，依托 SQLite WAL `AbEpochStore` 原子推进实验层周期并自动失效正交网格计划缓存，联合实验前协变量防穿越围栏、卡方 SRM 偏斜检测、Welford 单趟方差与机酒退改率飙升监控，自动执行优先级熔断回切并落盘分流裁决单。
- **业务场景**：商旅机酒推荐实验平台工程师与在线流量值班人，在处理高并发商旅订票分流、跨域互斥隔离与实验组退改飙升事故时，输出零污染分流裁决单与原子回切控制单。

## 子系统与模块边界

| 子系统 | 核心职责 | 核心源码 | 单元测试 |
| --- | --- | --- | --- |
| 加盐哈希分桶 (`trip_hash_assigner`) | 按 Hamilton 最大余额分配槽位并做确定性哈希分桶 | `src/travel_ab_governor/trip_hash_assigner/salted_hasher.py` `src/travel_ab_governor/trip_hash_assigner/contracts.py` `src/travel_ab_governor/trip_hash_assigner/service.py` | `tests/test_trip_hash_assigner.py` |
| 实验周期仓储 (`flight_epoch_store`) | 注册实验周期、校对 UTC 生效窗并 CAS 推进状态 | `src/travel_ab_governor/flight_epoch_store/epoch_catalog.py` `src/travel_ab_governor/flight_epoch_store/contracts.py` `src/travel_ab_governor/flight_epoch_store/service.py` | `tests/test_flight_epoch_store.py` |
| 正交分流网格 (`layer_ortho_grid`) | 仲裁域互斥、隔离实验前协变量并按摘要缓存计划 | `src/travel_ab_governor/layer_ortho_grid/ortho_router.py` `src/travel_ab_governor/layer_ortho_grid/contracts.py` `src/travel_ab_governor/layer_ortho_grid/service.py` | `tests/test_layer_ortho_grid.py` |
| 比例偏斜检验 (`ratio_srm_checker`) | 计算卡方 SRM p 值、Welford 方差与稳定 Softmax | `src/travel_ab_governor/ratio_srm_checker/srm_detector.py` `src/travel_ab_governor/ratio_srm_checker/contracts.py` `src/travel_ab_governor/ratio_srm_checker/service.py` | `tests/test_ratio_srm_checker.py` |
| 退改飙升监控 (`refund_spike_watch`) | 监控机酒退改率 Z-score 与稳定 Log-Odds 越限 | `src/travel_ab_governor/refund_spike_watch/spike_guard.py` `src/travel_ab_governor/refund_spike_watch/contracts.py` `src/travel_ab_governor/refund_spike_watch/service.py` | `tests/test_refund_spike_watch.py` |
| 熔断回切控制 (`circuit_revert_ctrl`) | 按优先级裁决熔断信号并 CAS 原子回切对照组 | `src/travel_ab_governor/circuit_revert_ctrl/breaker_fsm.py` `src/travel_ab_governor/circuit_revert_ctrl/contracts.py` `src/travel_ab_governor/circuit_revert_ctrl/service.py` | `tests/test_circuit_revert_ctrl.py` |
| 分流裁决台账 (`travel_ab_verdict`) | 签发零污染分流裁决单、驱动治理周期并落盘账本 | `src/travel_ab_governor/travel_ab_verdict/verdict_ledger.py` `src/travel_ab_governor/travel_ab_verdict/contracts.py` `src/travel_ab_governor/travel_ab_verdict/service.py` | `tests/test_travel_ab_verdict.py` |

## 关键工程约束与不变量

| 约束编号 | 边界场景与工程实现 | 实现位置 | 回归测试 |
| --- | --- | --- | --- |
| INV-01 | 三分之一等分流量 `0.3333/0.3333/0.3334` 槽位取整：Hamilton 最大余额法分配整数槽位并按 `arm_id` 确定性破平，总和严格等于 `10000` | `src/travel_ab_governor/trip_hash_assigner/salted_hasher.py:34` | `tests/test_trip_hash_assigner.py::TestTripHashAssigner::test_hamilton_largest_remainder_conserves_exact_total_slots` |
| INV-02 | 同实验层两个未结束周期 UTC 生效区间交叠：半开区间 `[effective_from, effective_to)` 交集检出 `EPOCH_WINDOW_OVERLAP` | `src/travel_ab_governor/flight_epoch_store/epoch_catalog.py:46` | `tests/test_flight_epoch_store.py::TestFlightEpochStore::test_overlapping_epoch_windows_rejected` |
| INV-03 | 并发推版或熔断回切携带过期 `lock_version`：WAL `BEGIN IMMEDIATE` 内校验 CAS `lock_version`，冲突返回 `STALE_EPOCH_LOCK` (409) | `src/travel_ab_governor/core/ab_epoch_db.py:212` | `tests/test_flight_epoch_store.py::TestFlightEpochStore::test_stale_lock_version_rejected_on_advance` |
| INV-04 | 极端对数几率 `±500` 或全零退改计算优势比：Max-shifted `stable_logsumexp`/`stable_softmax` 及 Haldane 截断优势比 | `src/travel_ab_governor/ratio_srm_checker/srm_detector.py:13` | `tests/test_ratio_srm_checker.py::TestRatioSrmChecker::test_extreme_logits_logsumexp_and_softmax_precision` |
| INV-05 | 高客单价 `100520+delta` 或常数金额臂方差归约：Welford 单趟方差归约并将 `eps` 置于 `sqrt(var + eps)` 内 | `src/travel_ab_governor/ratio_srm_checker/srm_detector.py:37` | `tests/test_ratio_srm_checker.py::TestRatioSrmChecker::test_welford_large_offset_gmv_avoids_cancellation` |
| INV-06 | 实验曝光后的订单或退改事件混入基线分层特征：协变量围栏严格限定 `event_ts < layer_effective_from` 过滤曝光后记录 | `src/travel_ab_governor/layer_ortho_grid/ortho_router.py:25` | `tests/test_layer_ortho_grid.py::TestLayerOrthoGrid::test_pre_experiment_covariate_fence_blocks_post_exposure_leakage` |
| INV-07 | 实验组零曝光或零成单 (`0/0`) 触发 SRM/退改计算：显式短路空窗口与零成单臂返回 `EMPTY_EXPOSURE_WINDOW` / `ZERO_BOOKING_ARM` | `src/travel_ab_governor/ratio_srm_checker/srm_detector.py:133` | `tests/test_ratio_srm_checker.py::TestRatioSrmChecker::test_empty_exposure_window_and_zero_arm_safe` |
| INV-08 | 实验层推版或熔断回切后继续命中旧分流缓存，或域图成环：域依赖 DAG 检环 + `SHA-256` 计划摘要绑定并在推进/回切 WAL 事务中原子失效 | `src/travel_ab_governor/layer_ortho_grid/ortho_router.py:79` | `tests/test_layer_ortho_grid.py::TestLayerOrthoGrid::test_cached_plan_hit_then_invalidated_on_epoch_advance` |
| INV-09 | 单纯扩量周期内原命中扩量臂的老客被新配额甩去他臂：纯扩量判定后按前驱哈希原位保留并落 `PURE_EXPANSION_STICKY` 与 `retained_from_epoch_id` | `src/travel_ab_governor/layer_ortho_grid/service.py` | `tests/test_sticky_expansion.py::TestStickyExpansionRetention::test_expanded_arm_users_never_flow_out_on_pure_expansion` |
| INV-10 | 跨臂迁移记录被误删改：追加写 `ab_cross_arm_migration_ledger` 并以 `BEFORE UPDATE/DELETE` 触发器拒绝改写 | `src/travel_ab_governor/core/ab_epoch_db.py` | `tests/test_sticky_expansion.py::TestStickyExpansionRetention::test_cross_arm_migration_records_are_immutable_and_complete` |
| INV-11 | 周期越界、推版或熔断回切后旧计划残留：越界回落 `control`、代码版本变化阻断挽留、推进/回切清针并留痕 | `src/travel_ab_governor/layer_ortho_grid/service.py` | `tests/test_sticky_expansion.py::TestInvalidationForcesStrictRecompute` |
| INV-12 | 合理留桶被误判为 SRM 失衡：存量按前驱配额、新增按后继配额分口径检验，仅新增分流失衡触发停机 | `src/travel_ab_governor/ratio_srm_checker/srm_detector.py` | `tests/test_split_srm_guardrail.py::TestSplitSrmGuardrail::test_legitimate_stock_skew_does_not_trigger_imbalance_stop` |
