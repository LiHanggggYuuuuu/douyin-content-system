# 第三轮代码审查报告（收尾）

> 审查对象：`modification-report-round2.md` 声称的第二轮修复（2 应修复项 + 8 Nit）
> 审查方式：逐项重读修改后的源码，并 grep 校验无残留引用
> 审查日期：2026-08-14

---

## 一、总结论

**第二轮修复全部正确落地，第三轮未发现任何新的确定性 bug。三轮审查已收敛。**

P1/P2 两个应修复项与 8 个 Nit 均核实通过，且修复干净——无残留的旧符号引用（`grep _CONFIDENCE_GATE / _template_score` 均无匹配），改名、删码彻底。

---

## 二、逐项验证结论

| 项 | 验证结果 |
|---|---|
| **P1** 音频参数统一 | ✅ `-ar 44100 -ac 2` + `anullsrc stereo/44100`，有/无音频段参数完全一致，`concat -c copy` 不再失败 |
| **P2** 投流标记链路 | ✅ 后端 `MetricsPayload.is_invested` + `_metric_dict.is_invested`；前端 `MetricRow` + metrics state + 明细表「投流」列，全链路补齐 |
| **Nit1** `_decay` 时区 | ✅ `_now_utc()` 返回 naive UTC，与 SQLite `func.now()` 对齐，消除 8h 偏差 |
| **Nit2** `n=min_n` 语义 | ✅ 改传 `total_n`（所有组样本总和） |
| **Nit3** `samples.N_A` | ✅ 改为 `N_total` + `N_by_template` + `excluded` |
| **Nit4** 私有常量 | ✅ 暴露公共 `CONFIDENCE_GATE`，service 内部引用同步改名，无 NameError |
| **Nit5** `transcribe` 异常 | ✅ 整流程 try/except，异常返回 `[]`，成片不中断 |
| **Nit6** 语义结果缩略图 | ✅ SELECT 补 `thumb_path`，Python 拼 `thumb_url` |
| **Nit7** 去重一致 | ✅ 先统一算 `name`，`exists` 查询与落库同源 |
| **Nit8** 未使用 import | ✅ `editing.py` 的 `retrieval`、`knowledge.py` 的 `Template` 已清理 |

---

## 三、💭 两个极小的可选项（不阻塞，供参考）

1. **PG 切换后的时区**：`_now_utc()` 假设 DB 存的是 naive UTC。当前 SQLite（`CURRENT_TIMESTAMP` = UTC）下正确；若未来切 PostgreSQL，`func.now()` 写入 `DateTime`（timestamp without time zone）列时会按服务器时区转换，可能再次引入偏差。届时建议统一用 `DateTime(timezone=True)` 或一律存 UTC 字符串。
2. **`-shortest` 边界**：有音频段若素材音频流短于视频流（罕见），`-shortest` 会截短视频。对一般素材无影响，遇到时可改 `-t` 与 `-shortest` 二选一。

---

## 四、架构级遗留（三轮一致，维持单独立项）

| 项 | 说明 |
|---|---|
| **S6 任务队列** | 上传/拆解/成片同步执行，规模化后需 Celery/RQ 或轻量「后台线程+状态轮询」 |
| **S7 capcut-mate 真集成** | 手写 `draft_content.json` 未经剪映客户端实测格式兼容性，建议先用剪映打开一份草稿验证 |
| **S10 AI 建议独立存储** | C 层建议的置信度/reason 未持久化，需新增 `tag_suggestions` 表 + 前后端联动 |

---

## 五、最终状态

经过三轮审查与两轮修复，本项目**所有确定性 bug、防自催眠机制缺口、前后端契约不一致均已落地**。核心的「防自催眠四约束」（置信门控 N≥5、时间衰减 30 天半衰期、投流排除、人工锁定/回滚）已从"字段/注释在、逻辑空转"变成**真正生效的可追溯闭环**。

剩余 3 项为架构级议题，与代码正确性无关，建议按产品节奏单独立项评估。
