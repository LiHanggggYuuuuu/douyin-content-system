# 第四轮代码审查报告 · 大工程改进验收

> 审查对象：`modification-report-round3.md`（成片引擎重构 + P2/P3 收尾）+ `P0-伪闭环打通报告.md`
> 审查方式：逐项重读改动源码，验证 P0-P3 是否真实落地、是否引入新问题
> 审查日期：2026-08-15

---

## 一、总结论

**这轮是三轮修复之后的一次实质性飞跃，改造质量很高。** P0 两个伪闭环（方法论 skill 死文档、知识→选材反馈断裂）**真正打通了**，成片引擎从「FFmpeg 硬切 + 烧字幕」升级为「pyJianYingDraft 完整剪辑配方（转场/滤镜/动画/BGM/特效）」——这是从"能出片"到"出 90% 成品"的关键一步。

未发现 Blocker。发现 **2 个 🟡 应修项**（其中 1 个是实质功能不一致）+ 若干 💭 nit。

---

## 二、逐项验证结论

| 项 | 声称 | 二轮验证 | 结论 |
|---|---|---|---|
| **P0-1** skill 运行时加载 | ✅ | `skills.py`（缓存+mtime 失效+fallback）；breakdown/aggregate/attribution 均 `load_skill` | ✅ 真打通 |
| **P0-2** 知识→选材闭环 | ✅ | `collect_material_tags` + `settle_knowledge` 产"素材偏好"（good/bad 成对，n≥5 门控）+ `_knowledge_bonus_tags` 兼容 list | ✅ 真打通 |
| **P1-4** BGM 混音 | ✅ | `bgm.py`（情绪匹配 + `amix` -20dB + `-stream_loop` 循环） | ✅ |
| **P1-3** 全段字幕 | ✅ | compose 逐段转写 + cursor 偏移累加，全局时间轴 | ✅ |
| **P1-5** 文案辅助 | ✅ | `copywriting.py`（标题/话题/首评，合规约束） | ✅ |
| **P2-1** 归因四维度 | ✅ | 模板 + 素材(`collect_material_tags`) + 时间(`collect_time_grouped`) + 单视频(`collect_video_diagnostics`) | ✅ 齐全 |
| **P2-2** 知识三类型 | ✅ | 素材偏好/模板偏好/全局策略（发布时段） | ✅ 齐全 |
| **P2-3** CSV 标题匹配 | ✅ | `_resolve_video_out`（video_out_id 精确 + title 模糊）+ `publish_title` 字段 | ✅ |
| **P2-4** 自动淘汰 | ✅ | `_expire_surpassed`（被反超）+ `auto_expire`（半衰期衰减） | ✅ |
| **P3-1** 测试 | ✅ | 17 例纯函数测试，覆盖衰减/CSV/门控/诊断 | ✅ |
| **P3-2** Alembic | ✅ | `env.py` 复用 DATABASE_URL + `include_object` 过滤 embedding | ✅ |
| **P3-3** 日志 | ✅ | `logging_config.py`（控制台+滚动文件+降噪）+ 关键路径埋点 | ✅ |
| **P3-4** 任务队列 | ✅ | `task_queue.py`（ThreadPool + Task 表 + 前端轮询），compose/breakdown 异步 | ✅ |
| 上游库 bug 修复 | ✅ | `video_segment.py` 第 14 行已从 `audio_segment` 导入 `AudioFade` | ✅ 属实 |

---

## 三、🟡 应修项

### R4-1 精华段裁剪在「剪映草稿」路径缺失（两条产出路径不一致）

- **位置**：`services/editing.py` 第 185-189 行 + 第 286 行；`services/draft_builder.py` 第 151 行
- **问题**：
  1. `compose` 用 `_detect_lead_start`（黑屏/静音检测）算出 `start_ts`，FFmpeg 转码时 `-ss start_ts` 跳过了开头低质量段——**这条只在 FFmpeg mp4 路径生效**。
  2. 但落库时 `segments` 只保留 `("segment","asset_id","file","duration","content")` 五键，**`start_ts` 被丢弃**。
  3. `build_draft` 生成剪映草稿时 `VideoSegment(material, Timerange(cursor, dur_us))` **未传 `source_timerange`**，每段从素材 0 秒开始。
- **影响**：同一成片，mp4 预览跳过了黑屏/静音，剪映草稿却包含开头黑屏/静音——用户打开剪映会看到和预览不一致的画面开头。而 pyJianYingDraft 的 `VideoSegment` 明明支持 `source_timerange` 参数（第 362 行），是能修的。
- **建议**：① 落库 `segments` 时保留 `start_ts`；② `build_draft` 传 `source_timerange=Timerange(start_ts_us, dur_us)`。

### R4-2 `settle_knowledge` 返回类型注解与实际不符

- **位置**：`services/knowledge.py` 第 65 行签名 `-> list[Knowledge]`，但第 151 行实际 `return {"created":..., "surpassed_ids":...}`。
- **影响**：类型注解误导 IDE/类型检查器，且与调用方（`api/attribution.py` 用 `settled["created"]`）语义脱节。
- **建议**：改为 `-> dict` 或定义一个 TypedDict。

---

## 四、💭 Nit

1. **`auto_expire` 在 `list_knowledge`（GET）里触发写操作**：读接口内做淘汰 `commit`，违反 REST 语义（GET 应幂等只读）。建议改为定时任务或独立接口触发。
2. **测试 monkeypatch 未恢复**：`test_run_attribution_gate` 直接 `attr_mod.ai.deepseek_chat = fake_chat`，未用 pytest `monkeypatch` fixture，存在测试间状态泄漏隐患。
3. **任务进度回调并发写 DB**：`task_queue` 进度回调用独立 session 写 Task 行，与主任务 session 并发，SQLite 下存在潜在锁竞争（实测通过，但脆弱）。
4. **`get_task` API 注入了 `db` 依赖却未使用**（`api/tasks.py` 第 17 行），冗余。
5. **第三方库维护风险**（报告已自曝）：pyJianYingDraft 拷贝进项目失去上游同步，2 处 bug 修复在升级上游时可能被覆盖——建议记录在 `requirements` 或 README 的「vendor 库」清单里，标注版本与 patch 说明。
6. **前端发布表单是否录入标题未确认**：`publish_title` 链路依赖 `mark_published` 收到 title，需确认 `DataCenter.tsx` 发布表单有标题输入框，否则 CSV 标题匹配仍退化为仅 video_out_id 匹配。

---

## 五、结论与建议

- ✅ **本轮改造值得肯定**：P0 两个伪闭环是真打通（非表面），成片引擎升级是产品级跃迁，P2/P3 收尾扎实、测试/迁移/日志/任务队列均落地。
- 🔧 **建议本轮后补 2 项**：R4-1（精华段裁剪一致性，1 处字段保留 + 1 处传参）成本极低但影响用户体验一致性；R4-2（类型注解）顺手改。
- 📌 **长期关注**：第三方库 vendor 化后的维护策略（升级同步 + patch 追踪）应尽快固化成流程。

**总评**：经过四轮审查与三轮修复，项目已从「代码正确但设计空转」走到「闭环真实生效 + 核心路径具备成品级能力」，剩余问题均为局部打磨。
