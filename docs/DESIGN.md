# 系统设计文档 · 航旅机酒推荐正交实验分流与互斥熔断（`travel_ab_governor`）

## 1. 系统定位与架构概览

- 领域：AI/ML - 搜索与推荐
- 核心机制：利用 SHA-256 加盐 Murmur 混淆哈希与 Hamilton 最大余额法分配 10000 守恒槽位，依托 SQLite WAL `AbEpochStore` 原子推进实验层周期并自动失效正交网格计划缓存，联合实验前协变量防穿越围栏、卡方 SRM 偏斜检测、Welford 单趟方差与机酒退改率飙升监控，自动执行优先级熔断回切并落盘分流裁决单。
- 使用者与场景：商旅机酒推荐实验平台工程师与在线流量值班人，在处理高并发商旅订票分流、跨域互斥隔离与实验组退改飙升事故时，输出零污染分流裁决单与原子回切控制单。
- **业务对象与输出**：对象：商旅订票页推荐流量请求与正交实验层分桶配置；结果：确定性零污染分流裁决单与退改飙升自动熔断回切单
- **运行与存储基线**：零第三方运行时依赖；持久化采用本地 SQLite WAL 事务与原子 JSON 快照写入，支持只读目录挂载下自动回退临时运行目录。

## 2. 子系统职责与模块边界

各功能子系统采用物理子包隔离，仅通过公开契约（`contracts.py` / `service.py` / `__init__.py`）交互，模块依赖保持严格有向无环图（DAG）。

| 子系统 | 核心职责 | 调用入口 | 关键源码 | 对应测试 |
| --- | --- | --- | --- | --- |
| 加盐哈希分桶 (`trip_hash_assigner`) | 按 Hamilton 最大余额分配槽位并做确定性哈希分桶 | `POST /api/split` | `src/travel_ab_governor/trip_hash_assigner/salted_hasher.py` `src/travel_ab_governor/trip_hash_assigner/contracts.py` `src/travel_ab_governor/trip_hash_assigner/service.py` | `tests/test_trip_hash_assigner.py` |
| 实验周期仓储 (`flight_epoch_store`) | 注册实验周期、校对 UTC 生效窗并 CAS 推进状态 | `POST /api/epochs/advance` | `src/travel_ab_governor/flight_epoch_store/epoch_catalog.py` `src/travel_ab_governor/flight_epoch_store/contracts.py` `src/travel_ab_governor/flight_epoch_store/service.py` | `tests/test_flight_epoch_store.py` |
| 正交分流网格 (`layer_ortho_grid`) | 仲裁域互斥、隔离实验前协变量并按摘要缓存计划 | `POST /api/split` | `src/travel_ab_governor/layer_ortho_grid/ortho_router.py` `src/travel_ab_governor/layer_ortho_grid/contracts.py` `src/travel_ab_governor/layer_ortho_grid/service.py` | `tests/test_layer_ortho_grid.py` |
| 比例偏斜检验 (`ratio_srm_checker`) | 计算卡方 SRM p 值、Welford 方差与稳定 Softmax | `POST /api/guardrail/evaluate` | `src/travel_ab_governor/ratio_srm_checker/srm_detector.py` `src/travel_ab_governor/ratio_srm_checker/contracts.py` `src/travel_ab_governor/ratio_srm_checker/service.py` | `tests/test_ratio_srm_checker.py` |
| 退改飙升监控 (`refund_spike_watch`) | 监控机酒退改率 Z-score 与稳定 Log-Odds 越限 | `POST /api/guardrail/evaluate` | `src/travel_ab_governor/refund_spike_watch/spike_guard.py` `src/travel_ab_governor/refund_spike_watch/contracts.py` `src/travel_ab_governor/refund_spike_watch/service.py` | `tests/test_refund_spike_watch.py` |
| 熔断回切控制 (`circuit_revert_ctrl`) | 按优先级裁决熔断信号并 CAS 原子回切对照组 | `POST /api/guardrail/evaluate` | `src/travel_ab_governor/circuit_revert_ctrl/breaker_fsm.py` `src/travel_ab_governor/circuit_revert_ctrl/contracts.py` `src/travel_ab_governor/circuit_revert_ctrl/service.py` | `tests/test_circuit_revert_ctrl.py` |
| 分流裁决台账 (`travel_ab_verdict`) | 签发零污染分流裁决单、驱动治理周期并落盘账本 | `GET /api/verdicts` | `src/travel_ab_governor/travel_ab_verdict/verdict_ledger.py` `src/travel_ab_governor/travel_ab_verdict/contracts.py` `src/travel_ab_governor/travel_ab_verdict/service.py` | `tests/test_travel_ab_verdict.py` |

## 3. 边界条件与可靠性设计

下表汇总系统在数值计算、时间窗口、并发版本、数据隔离及状态同步等关键边界上的工程保护策略：

| 边界场景 | 异常风险与背景 | 工程实现方案 | 代码位置 | 验证测试 |
| --- | --- | --- | --- | --- |
| 离散配额舍入守恒分配 | 三分之一等分流量 `0.3333/0.3333/0.3334` 槽位取整；直觉处理易导致：各自四舍五入后总槽位少于或多于 `10000` | Hamilton 最大余额法分配整数槽位并按 `arm_id` 确定性破平，总和严格等于 `10000` | `src/travel_ab_governor/trip_hash_assigner/salted_hasher.py:34` | `tests/test_trip_hash_assigner.py::TestTripHashAssigner::test_hamilton_largest_remainder_conserves_exact_total_slots` |
| 版本生效时间窗重叠控制 | 同实验层两个未结束周期 UTC 生效区间交叠；直觉处理易导致：按读取顺序随机路由到旧周期或新周期 | 半开区间 `[effective_from, effective_to)` 交集检出 `EPOCH_WINDOW_OVERLAP` | `src/travel_ab_governor/flight_epoch_store/epoch_catalog.py:46` | `tests/test_flight_epoch_store.py::TestFlightEpochStore::test_overlapping_epoch_windows_rejected` |
| 并发更新乐观锁冲突拦截 (并发推版或熔断回切携带过期 `lock_version`) | 后提交覆盖新生效周期造成状态回退 | WAL `BEGIN IMMEDIATE` 内校验 CAS `lock_version`，冲突返回 `STALE_EPOCH_LOCK` (409) | `src/travel_ab_governor/core/ab_epoch_db.py:212` | `tests/test_flight_epoch_store.py::TestFlightEpochStore::test_stale_lock_version_rejected_on_advance` |
| 极端得分数值溢出稳定性 | 极端对数几率 `±500` 或全零退改计算优势比；直觉处理易导致：`exp(500)` 上溢成 `inf`/`nan` 或 `log(0)` 报错 | Max-shifted `stable_logsumexp`/`stable_softmax` 及 Haldane 截断优势比 | `src/travel_ab_governor/ratio_srm_checker/srm_detector.py:13` | `tests/test_ratio_srm_checker.py::TestRatioSrmChecker::test_extreme_logits_logsumexp_and_softmax_precision` |
| 单趟方差归约与零方差保护 | 高客单价 `100520+delta` 或常数金额臂方差归约；直觉处理易导致：`E[x^2]-E[x]^2` 抵消出负方差或零方差除零 | Welford 单趟方差归约并将 `eps` 置于 `sqrt(var + eps)` 内 | `src/travel_ab_governor/ratio_srm_checker/srm_detector.py:37` | `tests/test_ratio_srm_checker.py::TestRatioSrmChecker::test_welford_large_offset_gmv_avoids_cancellation` |
| 时序防穿越与折外隔离 | 实验曝光后的订单或退改事件混入基线分层特征；直觉处理易导致：治疗组后果反向污染实验前协变量分层 | 协变量围栏严格限定 `event_ts < layer_effective_from` 过滤曝光后记录 | `src/travel_ab_governor/layer_ortho_grid/ortho_router.py:25` | `tests/test_layer_ortho_grid.py::TestLayerOrthoGrid::test_pre_experiment_covariate_fence_blocks_post_exposure_leakage` |
| 空集与零正样本安全评测 | 实验组零曝光或零成单 (`0/0`) 触发 SRM/退改计算；直觉处理易导致：直接除以成单数或期望曝光数抛 `ZeroDivisionError` | 显式短路空窗口与零成单臂返回 `EMPTY_EXPOSURE_WINDOW` / `ZERO_BOOKING_ARM` | `src/travel_ab_governor/ratio_srm_checker/srm_detector.py:133` | `tests/test_ratio_srm_checker.py::TestRatioSrmChecker::test_empty_exposure_window_and_zero_arm_safe` |
| 版本与参数变更缓存自动失效 | 实验层推版或熔断回切后继续命中旧分流缓存，或域图成环；直觉处理易导致：已回切实验组仍继续吸收线上曝光流量 | 域依赖 DAG 检环 + `SHA-256` 计划摘要绑定并在推进/回切 WAL 事务中原子失效 | `src/travel_ab_governor/layer_ortho_grid/ortho_router.py:79` | `tests/test_layer_ortho_grid.py::TestLayerOrthoGrid::test_cached_plan_hit_then_invalidated_on_epoch_advance` |
| 扩量老客被甩去他臂 | 扩量时按新配额重算槽位致原扩量臂用户跨臂流出，污染实验对照并损伤体验 | 纯扩量判定 + 前驱哈希原位保留 + 留桶针持久化，仅真实跨臂移动入账 | `src/travel_ab_governor/layer_ortho_grid/service.py` | `tests/test_sticky_expansion.py::TestStickyExpansionRetention::test_expanded_arm_users_never_flow_out_on_pure_expansion` |
| 跨臂迁移记录被误删改 | 迁移审计缺失或可被覆盖导致事后无法复盘与口径对账 | 追加写迁移台账 + SQLite `BEFORE UPDATE/DELETE` 触发器拒绝 | `src/travel_ab_governor/core/ab_epoch_db.py` | `tests/test_sticky_expansion.py::TestStickyExpansionRetention::test_cross_arm_migration_records_are_immutable_and_complete` |
| 周期越界/推版/回切后旧计划残留 | 旧留桶计划继续生效，回切后仍命中实验臂 | 越界回落 `control`、代码版本变化判定、推进/回切时递增计划摘要并清针留痕 | `src/travel_ab_governor/layer_ortho_grid/service.py` | `tests/test_sticky_expansion.py::TestInvalidationForcesStrictRecompute` |
| 存量留桶被误判为 SRM 失衡 | 合理留桶改变存量曝光占比，按新配额绝对值看比例会误停 | 存量按前驱配额、新增按后继配额分口径卡方检验，仅新增失衡触发停机 | `src/travel_ab_governor/ratio_srm_checker/srm_detector.py` | `tests/test_split_srm_guardrail.py::TestSplitSrmGuardrail::test_legitimate_stock_skew_does_not_trigger_imbalance_stop` |

## 4. 核心不变式与一致性约束

- 槽位守恒不变量：任意权重配比经过 Hamilton 分配后各臂槽位整数和严格等于 `10000`，区间 `[start_slot, end_slot)` 连续无重叠。
- 熔断接管不变量：任一实验层在 WAL 事务内回切为 `REVERTED` 后，所有后续分流请求立即失效旧缓存并 100% 路由至 `control` 臂。
- 协变量无穿越不变量：修改实验生效时刻之后的订单金额或退改状态，不得改变任何用户的 `pre_stratum_tag` 与 `pre_avg_amount_cny`。
- 扩量留桶不变量：当前驱周期与后继周期构成纯扩量时，任一在原扩量臂中的用户在后继周期内不得被新配额甩出到其他臂；其决策携带 `retention_kind=PURE_EXPANSION_STICKY` 与 `retained_from_epoch_id`。
- 迁移留痕不变量：任何跨臂迁移（保留被拒、计划失效、熔断回切）必须以追加写方式落入 `ab_cross_arm_migration_ledger`，表上 `UPDATE`/`DELETE` 由触发器拒绝。
- 失效重算不变量：周期越界、推版（代码版本变化）或熔断回切后，旧留桶计划与留桶针必须失效，后续请求严格重算或直接回落 `control`。

## 5. 运行边界与非目标范围

- 当前熔断状态机仅针对单批统计窗执行自动回切至对照组，跨多日灰度自动重新放量需人工复核后通过新周期发布接口推进。
