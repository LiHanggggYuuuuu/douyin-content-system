# 第二轮修改报告

> 对应审查报告：`code-review-report-round2.md`（2026-08-14）
> 修复范围：2 个应修复项（P1/P2）+ 8 个 Nit，全部修复
> 验证：后端语法 + import 通过、前端 TS 严格 0 错误、P1 混用场景端到端实测通过

---

## 一、应修复项（2/2 全部修复）

### P1. 成片音频参数不统一（混用段会失败）✅ 已修复 + 实测验证
- **文件**：`backend/app/services/editing.py`（转码命令）
- **修复**：
  - 所有段音频统一 `-ar 44100 -ac 2`（强制采样率 44.1kHz / 立体声）
  - 无音频段的 `anullsrc` 由 `mono:sample_rate=44100` 改为 `channel_layout=stereo:sample_rate=44100`
  - 保证有/无音频段音频参数完全一致，`concat -c copy` 不再因参数不一致失败
- **验证**：构造「有音频(48kHz stereo)段 + 无音频段」混用成片，实测 `compose ok=True`，最终成片音频流 `audio,44100,2`（修复前会 concat 报错或音画不同步）

### P2. 单条录入投流标记被静默丢弃 ✅ 已修复（三处补齐）
- **后端** `api/publish.py`：
  1. `MetricsPayload` 增加 `is_invested: bool = False`
  2. `_metric_dict` 增加 `is_invested` 字段返回
- **前端**：
  3. `api.ts` `MetricRow` 增加 `is_invested: boolean`
  4. `DataCenter.tsx` metrics state 类型补齐 + 指标明细表增加「投流」列（是/—）
- **效果**：单条录入的投流标记不再被 Pydantic 静默丢弃；CSV 与单条录入的投流标记在前端明细表均可见

---

## 二、Nit（8/8 全部修复）

| # | 问题 | 修复方式 |
|---|---|---|
| 1 | `_decay` 时区不一致 | 新增 `_now_utc()`（`datetime.now(timezone.utc).replace(tzinfo=None)`），与 `func.now()` 一致，消除东八区 ~8h 偏差 |
| 2 | `n=min_n` 语义模糊 | `settle_knowledge` 的 `n` 改传 `total_n`（所有组样本总和） |
| 3 | `samples.N_A` 只记第一组 | 改为 `N_total`（总样本）+ `N_by_template`（各组分布）+ `excluded` |
| 4 | 访问私有常量 | `attribution.py` 暴露公共 `CONFIDENCE_GATE = 5`，`api/attribution.py` 改用公共常量 |
| 5 | `transcribe` 无 try/except | 整个转写流程包 try/except，异常返回 `[]`（成片不中断） |
| 6 | 语义结果缺 `thumb_url` | `semantic_search` SELECT 补 `thumb_path`，Python 拼 `thumb_url=/thumbs/{id}.jpg` |
| 7 | `viral.py` S5 去重不一致 | 先统一计算 `name`，`exists` 查询与落库用同一 `name`（name 为空时去重一致） |
| 8 | 未使用 import | 清理 `editing.py` 的 `retrieval`、`knowledge.py` 的 `Template` |

---

## 三、验证结果

| 验证项 | 结果 |
|---|---|
| 后端 8 个修改文件语法检查（ast.parse） | ✅ 全通过 |
| 后端完整 import（14 条路由） | ✅ |
| 前端 TS 严格检查（tsc -b） | ✅ 0 错误 |
| **P1 混用段成片**（有音频 48k + 无音频混合） | ✅ compose 成功，成片音频 `audio,44100,2` |

---

## 四、结论

第一轮遗留的 2 个应修复项（P1/P2）与 8 个 Nit 已全部修复并验证。至此，两轮审查发现的**所有确定性 bug、防自催眠机制缺口、前后端契约不一致**均已落地。

**架构级遗留**（维持一轮结论，建议单独立项）：
- S6 任务队列（Celery/RQ）—— 规模化议题
- S7 capcut-mate 真集成 —— 建议先用剪映客户端实测一份草稿的格式兼容性
- S10 AI 建议独立存储 —— 需新增表 + 前后端联动

---

## 五、涉及文件清单

**后端（7 个文件）**
- `app/services/editing.py`（P1、Nit8）
- `app/api/publish.py`（P2）
- `app/services/attribution.py`（Nit4）
- `app/api/attribution.py`（Nit2/3/4）
- `app/services/knowledge.py`（Nit1/8）
- `app/services/subtitle.py`（Nit5）
- `app/api/assets.py`（Nit6）
- `app/api/viral.py`（Nit7）

**前端（2 个文件）**
- `api.ts`（P2 MetricRow）
- `pages/DataCenter.tsx`（P2 明细表投流列）
