> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# travel_ab_governor — 航旅机酒推荐正交实验分流与流量互斥熔断引擎

面向商旅机酒推荐系统的纯 Python 3.11 标准库实验治理服务：基于 SHA-256 加盐 Murmur 混淆哈希与 Hamilton 最大余额槽位分配执行多实验层正交分桶与互斥域仲裁，通过 `AbEpochStore` SQLite WAL 事务与 CAS 乐观锁推进实验层版本并自动失效旧分流计划缓存，联合卡方 SRM 偏斜检测、Welford 在线方差与退改飙升监控实现自动熔断回切与零污染裁决落盘。

## 目录结构

- `src/travel_ab_governor/core/ab_epoch_db.py`：SQLite WAL 实验层状态表、CAS 乐观锁与裁决日志存储
- `src/travel_ab_governor/trip_hash_assigner/`：SHA-256 加盐 Murmur 64 位分桶、Hamilton 最大余额槽位分配与层间正交检验
- `src/travel_ab_governor/flight_epoch_store/`：实验层版本注册、半开 UTC 生效窗冲突检测与 WAL CAS 状态迁移
- `src/travel_ab_governor/layer_ortho_grid/`：正交多层分流、域互斥路由、实验前协变量防穿越围栏、纯扩量留桶挽留、跨臂迁移审计与摘要缓存
- `src/travel_ab_governor/ratio_srm_checker/`：卡方 SRM 偏斜 p 值检验（存量/新增双口径）、Welford 方差与稳定 LogSumExp/Softmax
- `src/travel_ab_governor/refund_spike_watch/`：机酒退改率飙升 Z-score、截断 Log-Odds 与零曝光护栏
- `src/travel_ab_governor/circuit_revert_ctrl/`：优先级确定性熔断状态机与原子回切控制单
- `src/travel_ab_governor/travel_ab_verdict/`：零污染分流裁决单、熔断工单编排与 WAL 账本落盘
- `src/travel_ab_governor/cli.py`：`demo`、`degraded`、`split`、`guardrail`、`expansion`、`migrations` 命令行子命令
- `src/travel_ab_governor/server.py`：`ThreadingHTTPServer` JSON API 服务（默认端口 `18416`）

## 快速运行

```bash
# 运行全部单元测试（Python 3.11 纯标准库）
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 运行标准演示与退化场景 CLI
PYTHONPATH=src python3 -m travel_ab_governor.cli demo
PYTHONPATH=src python3 -m travel_ab_governor.cli degraded
PYTHONPATH=src python3 -m travel_ab_governor.cli guardrail

# 演示纯扩量留桶挽留与跨臂迁移审计（老客不流出、迁移完整留痕）
PYTHONPATH=src python3 -m travel_ab_governor.cli expansion
PYTHONPATH=src python3 -m travel_ab_governor.cli migrations --layer-id flight_recall_expand_layer

# 启动 HTTP 服务
PYTHONPATH=src python3 -m travel_ab_governor.server --host 127.0.0.1 --port 18416
```
