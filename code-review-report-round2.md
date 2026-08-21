# 第二轮代码审查报告

> 审查对象：`modification-report.md` 声称的第一轮修复（5 Blocker + 7 Suggestion + 8 Nit）
> 审查方式：逐项重读修改后的源码，验证修复是否真实落地、是否引入新问题
> 审查日期：2026-08-14

---

## 一、总览

第一轮修复**总体质量很高**：5 个 Blocker 全部真实落地（非表面修复），尤其 **B3 防自催眠门控** 与 **B4 投流排除** 这两个 PRD 最高优先级机制已经真正生效，值得肯定。

但二轮审查发现 **1 个修复不彻底的隐患**（B1 音频保留在混用段场景会失败）和 **1 个前后端契约不一致的新 bug**（单条录入的投流标记被静默丢弃），另有约 6 处 nit。

---

## 二、逐项验证结论

| 项 | 声称修复 | 二轮验证 | 结论 |
|---|---|---|---|
| B1 成片音频丢失 | ✅ | ⚠️ 基本修复，但**混用有/无音频段时会失败**（见 P1） | 部分通过 |
| B2 预览 URL | ✅ | `quote(Path(file_path).name)` 正确 | ✅ 通过 |
| B3 防自催眠门控 | ✅ | `min_n >= gate` 才沉淀，否则只归档，返回 `gated` | ✅ 通过 |
| B4 投流排除 | ✅ | `collect_grouped` 内 `is_invested → excluded++/continue` | ✅ 通过 |
| B5 密码硬编码 | ✅ | `os.getenv("DATABASE_URL")` + `load_dotenv` | ✅ 通过 |
| S1 证据链 | ✅ | `settle_knowledge` 收 `analysis_id/n`，`evidence` 记真实值 | ✅ 通过 |
| S2 字幕时间轴 | ✅ | 转写改用 `seg_i.mp4`，段内时间戳 | ✅ 通过 |
| S3 时间衰减 | ✅ | `_decay()` 半衰期贬值，更新前先衰减旧值 | ✅ 通过（时区 nit） |
| S4 向量绑定 | ✅ | `CAST(:vec AS vector)` | ✅ 通过 |
| S5 NameError | ✅ | `f"模板候选{len(breakdowns)}"` | ✅ 通过（去重 nit） |
| S8 字幕单例 | ✅ | 模块级单例 + 双检锁 | ✅ 通过 |
| S9 CSV 百分号/投流 | ⚠️ | CSV 导入 OK，但**单条录入投流标记丢失**（见 P2） | 部分通过 |
| N1~N11 | ✅ | 逐项核实，均正确落地 | ✅ 通过 |

---

## 三、🔴/🟡 二轮新发现问题

### P1（🟡 应修复）：B1 音频保留修复在「混用有/无音频段」时会失败

**文件**：`services/editing.py` 第 165-184 行

**问题**：转码时：
- 有音频段：`-map 0:a:0 -c:a aac -b:a 128k`，但**未统一 `-ar`（采样率）/`-ac`（声道数）**，直接用素材原生参数（手机口播常为 48kHz/stereo）。
- 无音频段：`anullsrc=channel_layout=mono:sample_rate=44100`（mono / 44.1kHz）。

当一条成片**同时包含有音频段（stereo/48k）和无音频段（mono/44.1k）**时，第 190 行的 `concat -c copy` 会因音频流参数不一致而**报错或音画不同步**。

**为什么实测没暴露**：修改报告的实测（`ffprobe` 显示 `h264 + aac`）只验证了「单段或全有音频」的场景，没有覆盖「口播段 + 纯展示段」混合的常见成片。

**建议**：所有段的音频统一 `-ar 44100 -ac 2`（`anullsrc` 也改成 `stereo:sample_rate=44100`），确保 `concat -c copy` 参数一致。

---

### P2（🟡 应修复）：单条指标录入的投流标记被静默丢弃（前后端契约不一致）

**文件**：`api/publish.py` `MetricsPayload`（第 51-59 行）+ `_metric_dict`（第 19-26 行）

**问题链**：
1. 前端 `DataCenter.tsx` 表单有「投流」复选框，`addMetrics` 传了 `is_invested`（第 78 行）。
2. 但后端 `MetricsPayload` **没有 `is_invested` 字段**，Pydantic v2 默认 `extra='ignore'`，该字段被**静默丢弃**，`model_dump()` 不含它 → 落库恒为默认 `False`。
3. 同时 `_metric_dict` / `api.ts` 的 `MetricRow` / 前端 metrics 明细表**均不含 `is_invested`**，即使用户通过 CSV 正确导入了投流标记，前端也**看不到**。

**影响**：B4 投流排除虽然服务端已生效，但用户「单条录入」无法标记投流，且 UI 全程无投流标记反馈——投流排除能力的可用性打折。

**建议**（三处一起补）：
1. `MetricsPayload` 加 `is_invested: bool = False`
2. `_metric_dict` 加 `is_invested` 字段
3. 前端 `MetricRow` + metrics state + 明细表加「投流」列

---

## 四、💭 Nit（可选）

1. **`_decay` 时区不一致**（`knowledge.py`）：`datetime.now()`（本地）与 `func.now()`（SQLite UTC）相减，东八区会偏大 ~8h。对 30 天半衰期影响 <1%，但严格说是 bug。
2. **`n=min_n` 语义模糊**（`api/attribution.py` 第 57 行）：传的是「最少组的样本数」而非总样本，`evidence.n` 含义可读性差。
3. **`samples.N_A` 仍只记第一组**（`api/attribution.py` 第 36 行）：未记录所有组的样本分布。
4. **访问私有常量**（`api/attribution.py` 第 50 行）：`attribution._CONFIDENCE_GATE` 跨模块访问下划线私有变量，建议暴露公共常量。
5. **`subtitle.transcribe` 仍无 try/except**：注释承诺「失败返回空段」，但 `model.transcribe()` 抛异常会中断成片。建议包一层返回 `[]`。
6. **语义结果仍缺 `thumb_url`**（`api/assets.py`）：N8 补齐了 width/height/fps，但缩略图字段仍缺，语义搜索卡片缩略图空白。
7. **`viral.py` S5 去重不一致**：`exists` 查询用 `r.get("name","")`，落库用 `or f"模板候选{len}"`，name 为空时去重失效可能产生重复模板。
8. **未使用 import**：`editing.py` 的 `retrieval`、`knowledge.py` 的 `Template`。

---

## 五、结论与建议

- ✅ **第一轮修复可信度高**：核心防自催眠机制（B3/B4/S1/S3）已从"字段/注释在、逻辑空转"变成"真正生效"，这是最重要的成果。
- 🔧 **建议二轮再修 2 项**：P1（音频参数统一，1 行改动）、P2（投流标记链路补齐，3 处小改），均为低成本高价值。
- 📋 **架构级遗留**（S6 任务队列 / S7 capcut-mate / S10 AI 建议独立存储）与一轮结论一致，维持单独立项，二轮不重复评估。
