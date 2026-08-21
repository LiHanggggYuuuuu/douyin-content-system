# 第五轮代码审查报告 · G-1~G-12 功能缺失修复验收

> 审查对象：`修复交付报告-20260821.md`（G-1~G-12 十二项修复 + 路径迁移修复）
> 审查方式：逐项重读改动源码 + 数据落库核验 + 边界用例实测 + 端到端冒烟
> 审查日期：2026-08-21

---

## 一、总结论

**本轮修复质量高，12 项功能缺失全部真实落地（非表面），未发现 Blocker。** 前端 tsc 严格检查、生产构建、后端编译、TestClient 冒烟、真实数据落库核验均通过。发现 **5 项 🟡 应修项**（其中 2 项是本轮新引入逻辑的边界缺陷）与若干 💭 nit。

本轮与第四轮的区别在于：前几轮修的是「核心链路正确性」，本轮补齐的是「PRD 定版但缺失的产品能力」——降级报告、四维看板、辅助指标、备份重试、模板编辑、文件夹等，全部是**用户可直接感知的完整功能**，不是补丁式修洞。

---

## 二、逐项验证结论

| 编号 | 声称 | 源码验证 | 实测 | 结论 |
|---|---|---|---|---|
| **G-1** 成片降级报告 | compose 收集缺段/降级/建议 → `degrade_report` | `editing.py` 190-227 行收集，321-324 行落库；segments 含 start_ts | 成片#7 degrade_report 3/3 缺段 0，segments 首段 keys 含 `start_ts` ✅ | ✅ 真落地 |
| **G-2** 四维看板 | 模板/素材/时段/单视频 四卡 | `DataCenter.tsx` AnalyzeTab 342-422 行四卡齐全，数据源 `run_attribution` 已含 | 接口返回 groups/material_tags/time_stats/diagnostics 四维 | ✅ 真落地 |
| **G-3** 北极星指标 | `GET /api/attribution/overview` + 常驻条 | `attribution.py` 133-190 行：复用率/模板使用率/播放中位数 | 实测 200 返回真实数据（复用率/使用率 100%、中位 770） | ✅ |
| **G-4** 备份+重试 | `scripts/backup.py` + `POST /tasks/{id}/retry` | 备份全表 dump + 文件清单；retry 仅限失败任务，compose 用参数快照重建 | 备份脚本 11 表+清单；retry 404/422 分支正确 | ✅（retry 语义见 S2） |
| **G-5** 单模板上限 | compose 前校验 20 条 | `api/editing.py` 52-56 行，统计「待微调/已发布」 | 模板#1 已成片 7 < 20，门控分支逻辑正确 | ✅ |
| **G-6** 模板人工编辑 | `PATCH /templates/{id}` + 前端弹层 | 后端 305-316 行（仅更新提供字段）；前端 JSON 校验 | 接口注册 + 弹层可用 | ✅（后端无校验见 S4） |
| **G-7** 元数据回填 | 拆解 prompt 加 engagement → 回填 | `breakdown.py` 41/46/73-81 行；`viral.py` 151-158 行 | 爆款 5 条 likes=0（画面无证据保持不编造） | ✅ 合规 |
| **G-8** E 层质量加权 | S/A/B/C → +3/+2/+1/0，不可用排除 | `editing.py` 66-87 行 | 实测质量排序 S>A 正确（top2=[S,A]）；**不可用排除有缺口见 S1** | ⚠️ 基本✅ |
| **G-9** 上传时间筛选 | `min/max_upload_time` 透传 | `retrieval.py` 42-45 行 + `assets.py` 76/85 行 | 前端日期控件 → 参数透传 | ✅ |
| **G-10** 实验模板可成片 | 门控放宽「定型/实验」 | `api/editing.py` 49 行；前端同步过滤 | 模板下拉含实验模板 | ✅ |
| **G-11** 模板时间衰减 | 候选 >30 天自动淘汰 | `viral.py` 278-289 行，状态流转时触发 | 逻辑正确（naive datetime 无时区坑） | ✅（触发点见 S5） |
| **G-12** 文件夹管理 | Folder 表 + CRUD + 归属 + 筛选 | `assets.py` 294-354 行 + `models.py` 84-90 行 | 端到端实测：创建/重复名 400/删除/素材置空 | ✅ |
| 额外 | fix_paths.py 路径修复 | 前缀替换 + 存在性校验，幂等 | 实测素材缺失 0 条 | ✅（viral 未覆盖见 N5） |

**历史遗留确认**：R4-1（`draft_builder.py` 152-158 行传 `source_timerange` ✅）、R4-2（`settle_knowledge -> dict` ✅）、R4 nit #2/#4 均已修。

---

## 三、🟡 应修项（建议下轮处理）

### S1（G-8）`select_material` 的「不可用」排除被 fallback 绕过
- **位置**：`services/editing.py` 86-92 行
- **问题**：所有素材都被排除后走兜底 `return ready_assets[:limit]`，**把 E 层「不可用」素材又选了回来**。实测：全「不可用」池返回了全部不可用素材。
- **Why**：confirm 门控（`assets.py` 222-223 行）拦住了「不可用→就绪」，正常流程不会触发；但代码层承诺「不可用直接排除」与 fallback 自相矛盾，未来若人工把已 ready 素材改标「不可用」而未撤 ready，成片会混入废素材。
- **建议**：先剔除不可用素材再选材/兜底：
  ```python
  pool = [a for a in ready_assets if "不可用" not in (a.tags or {}).get("E", [])]
  # scored 为空时 fallback pool[:limit]（可为空）
  ```

### S2（G-4）breakdown-all 重试语义名不副实
- **位置**：`api/tasks.py` 48-50 行 + `api/viral.py` 169 行
- **问题**：重试仅重跑 `parse_status == "待拆解"` 的视频。若上次批量拆解中途失败（部分成功、部分「拆解失败」），重试会**跳过失败项**（它们是「拆解失败」不是「待拆解」），用户会误以为重试覆盖了失败项。
- **建议**：retry 前把该批「拆解失败」的视频重置为「待拆解」，或在响应里明确提示「仅重跑剩余待拆解」。

### S3（G-4）任务进度回调写库无异常保护
- **位置**：`services/task_queue.py` 88-98 行
- **问题**：`_update_progress` 开独立 session 写 Task 行，与 `_run` 的 session 并发。SQLite 锁竞争（2 线程并发时）若抛异常，会冒泡进任务函数内部（如 `compose` 里的 `progress_cb(10, ...)`），**把成片任务整个搞失败**。
- **建议**：`_update_progress` 内 try/except 吞掉写失败（进度更新失败不应中断任务），参考 `_run` 失败分支的处理。

### S4（G-6）模板编辑后端无结构校验
- **位置**：`api/viral.py` 305-316 行
- **问题**：PATCH 接受任意 `structure`/`params`，前端只有 JSON.parse 语法校验。若人工（或后续 API 调用）传入 `structure=[{"segment": 123}]` 或非 list，`allocate_timeline`/`compose` 会在成片时崩或产出错误时间轴。
- **建议**：后端加最小校验——`structure` 必须是 list，每项含 `segment`（str）与 `start`（str），非法则 400；`target_duration` 必须 > 0。

### S5（G-11）时间衰减触发点过窄，实际可能永不执行
- **位置**：`api/viral.py` 278-289 行（仅 `set_template_status` 调用）
- **问题**：「候选超 30 天自动淘汰」只挂在**人工状态流转**时触发。用户若从不点状态按钮（只浏览列表），淘汰逻辑永远不会运行——名为「时间衰减」实为「碰巧触发」。
- **建议**：在 `list_templates`（GET）或 `compose` 门控等用户高频路径触发（注意 GET 写库违背幂等——可接受为「写接口内触发」，如 `compose` 提交前调用一次），或注册一个后台定时任务。

---

## 四、💭 Nit（顺手项）

1. **OverviewBar 对比逻辑**（`DataCenter.tsx` 44-46 行）：`tplMed < nonMed` 时 `cmp` 为空字符串，模板劣于非模板时不显示任何对比。应显示「非模板更优」。
2. **模板对比表无模板名**（`DataCenter.tsx` 359 行）：只显示 `#id`，用户不知道是哪个模板。后端 `run_attribution` 有 `template_names` 但未传回前端。
3. **G-7 前端无展示入口**：likes/comments/shares 已入库，但爆款列表/详情 UI 均未展示。
4. **`editing.list_outs` 未返回 segments**：成片历史预览的段名退化为「素材N」（`EditingCenter.tsx` 192 行），非真实段名；返回 segments 后可修复。
5. **`fix_paths.py` 未覆盖 `viral_videos.local_path`**：若爆款文件也在旧路径（本次实测 5 条病毒库未触发），拆解会报文件缺失。
6. **`Asset.folder_id` 无 ForeignKey 约束**：业务层已校验，DB 层无引用完整性。
7. **retry 对参数快照缺失无防御**：`args.get("template_id")` 为 None 时 `db.get(Template, None)` 行为未定义（正常提交必有快照，仅手工改库可触发）。
8. **ViralVideo likes 默认 0**：无法区分「未采集」与「真为 0」，建议用 None 语义（低优先级）。
9. **`AssetLibrary.tsx` 264 行 `selected` 属性冗余**：React 受控 select 由 `value` 控制，无副作用。

---

## 五、验证记录（本审查独立复验）

| 检查项 | 结果 |
|---|---|
| 后端 `py_compile` 全部改动文件（api/services/models/scripts） | ✅ |
| 应用导入 + OpenAPI 路由注册（45 路径，含新增 6 接口） | ✅ |
| TestClient 冒烟：health / overview / folders CRUD / 重名 400 / retry 404 / compose 404 | ✅ |
| 数据落库核验：成片#7 degrade_report + segments.start_ts | ✅ |
| select_material 边界实测：质量加权排序 ✅ / 全不可用 fallback 缺口 ❌（S1） | ⚠️ |
| 前端 `tsc -b` 严格检查 | ✅ |
| 前端 `vite build` 生产构建（临时目录） | ✅ |

---

## 六、结论与建议

- ✅ **十二项功能全部真实落地**，且都带上了人工可解释/可校准的钩子（报告、编辑、看板），符合「模板=统计共性、人工负责校准」的核心理念。
- 🔧 **建议下轮优先修 2 项**：S1（选材不可用缺口，1 行改动、防废素材入片）与 S3（进度回调异常保护，避免偶发任务失败）。S2/S4/S5 属语义补强，可排期。
- 📌 **长期关注**：G-11 的「定时触发」与 G-4 的「自动重试」本质上都需要调度器——当前是「写接口内触发」的轻量方案，数据量上来后建议收敛为统一的后台调度（APScheduler 或系统任务），避免衰减/淘汰逻辑散落在各 API 里。

**总评**：五轮迭代后，系统从「闭环打通」走到「能力完备 + 可解释 + 合规约束齐全」。本轮无新增架构风险，剩余问题均为边界加固与体验打磨。
