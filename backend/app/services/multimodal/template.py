"""P4 模板形成（P4.2 / T17）：先分组，再算分母，最后由门槛决定档位。

手册 §8 P4.2 原文（四句，逐句对应下面的实现）：

1. "**先按内容表达问题/结构分组，再聚合；模板名不是唯一键。**"
   ⇒ 分组键是 `(category, mechanism, presentation)` 三元组（`contracts`/`models` 同口径），
   名字只挂在族上、可改 —— 改名字不得产生第二个族。
2. "**计算每个特征的观察分母、支持率、覆盖率、作者多样性。**"
   ⇒ 每个特征一个 `FeatureStats(total/observable/support)`；
   **分母是"能看清这条特征"的样本数，不是样本总数**（看不清不该拖低支持率，见 `contracts.feature_stats`）。
3. "**未达到 10 条独立视频、3 作者、单作者不超过 40% 时只生成观察/人工试用版。**"
   ⇒ `status` 由 `contracts.template_gate` 写入，**调用方不得自选**。
4. "**编辑产生新版本，保留来源样本、提示词/模型版本和旧作品引用。**"
   ⇒ `TemplateVersion` 记 `sample_ids` / `breakdown_ids` / `sample_hash` / `rule_version`，
   版本**只增不改**；旧 EditPlan 通过引用**具体版本 id** 继续解析（`parse_plan`）。

⚠️ 本模块最容易写错、也最值得强调的两件事：

- **"看不清"不是"没做"**：遮挡片里"是否有商品细节特写"是**不可观察**，
  不能算成"不支持" —— 否则遮挡一多，模板会自动长出"这些片子都不爱拍细节"的假结论。
- **水印不是屏上文字**：视觉模型会读出画面里烧着的"视频由AI生成"水印，
  若计入"创作者使用了屏上文字"这个特征，该特征在 4 条合成夹具上**恒真**
  （实测：不剔水印时 4/4 支持 ⇒ 支持率 100%、覆盖率 100% ⇒ 直接够强特征门槛；
  **剔掉之后真实基线是 1/4** —— 只有真的放了正文的那条才算）。
  恒真的特征进模板就是一条永远成立的空条款（`contracts.author_onscreen_texts`）。
"""
from __future__ import annotations

from collections import Counter, OrderedDict
from dataclasses import dataclass
from typing import Callable, Mapping, Sequence

from . import contracts
from .contracts import Evidence, FeatureStats, Issue, Segment, TemplateGate

#: 规则版本。**改特征定义/判据必须抬这个号** —— 它进 `template_versions.rule_version`，
#: 否则"同一份样本同一份模板"会把两套判据混成一份。
#:
#: v1 → v2（2026-10-02）：把验收规格里的「甲」（**前 3 秒出现商品特写**）落成第 8 条结构特征
#: （`product_closeup_opening`）。这是**特征定义变了**、不是 bugfix ——
#: 同一个 `sample_hash` 在 v1 下算 7 条特征、在 v2 下算 8 条；
#: 不抬号就会让两份构成不同的模板共用 `p4-template-v1` 这个名字。
#:
#: v2 → v3（2026-10-02）：把验收规格里的「乙」（**超近微距，能看清表面刻字/纹理**）落成
#: 第 9 条（`micro_detail`）。同理 —— v2 算 8 条、v3 算 9 条，
#: 而且 v3 的「乙」与 v2 的「有细节特写镜」在真实素材上判定**不同**（5/10 vs 9/10），
#: 所以这不是"给已有特征换个名字"，是又一条独立判据。
#:
#: 抬号的历史用途：报告里"这一版是用哪套判据算的"必须能一眼对上，
#: 否则同一份 `sample_hash` 今天算 9 条、明天算 8 条而名字不变，账就烂了。
RULE_VERSION = "p4-template-v3"

#: 所需的证据种类分组（决定"这条特征可不可观察"）。
TEXT_KINDS = ("SPOKEN", "ONSCREEN_TEXT")
_VISUAL_KINDS = ("VISUAL",)
_SPOKEN_KINDS = ("SPOKEN",)

#: 佩戴/上身展示的措辞（画面描述侧）。
WEAR_WORDS: tuple[str, ...] = (
    "佩戴", "戴着", "试戴", "颈间", "颈部", "锁骨", "上身", "出镜", "绕在", "垂在",
)
#: 细节/特写镜的措辞（画面描述侧）。
DETAIL_WORDS: tuple[str, ...] = (
    "特写", "近景", "微距", "细节", "链节", "扣头", "局部", "放大", "纹理",
)
#: 规格「甲」的时间窗：**开场前 3 秒**（验收矩阵里"前 3 秒出现商品特写"的口径）。
#: 边界取**开区间**（``start_ms < OPENING_WINDOW_MS``）—— "第 3000ms 那一刻"属于下一段。
OPENING_WINDOW_MS = 3000

#: 规格「乙 = 超近微距（能看清表面刻字/纹理）」的措辞。
#: **只收"贴到能看清表面"级别的词** —— 这是它与 `detail_shot` 的 `DETAIL_WORDS` 的第一处分野，
#: 后者连"细节 / 链节 / 扣头"这类中景词也收。
#: ⚠️ 后四个词（微距/超近/极近/刻字/铭刻）是**规格自己的用词**，但在本批 10 条夹具上
#: VLM 一次都没用过（0/5）；实测唯一有区分力的是"纹理"。留着它们是因为
#: 判据该按规格写、不该按某个模型的措辞习惯剪裁 —— 换个模型/换批素材它们就会用上。
MICRO_WORDS: tuple[str, ...] = ("纹理", "微距", "超近", "极近", "刻字", "铭刻")

#: 规格「乙」的第二处分野：**画面主体是人**时不算"商品超近微距"。
#:
#: 依据是规格自己的镜次分工：`S5`（乙的判据来源）写的是"镜头极近，缓慢扫过吊坠表面"，
#: 是**纯商品镜**；真人出镜的 `S1b/S3/S7` 在规格里分别归「甲」和「丙」，不归「乙」。
#:
#: 实测（10 条常规夹具）：VLM 唯一用到的乙类措辞是"纹理"，5 条 S5 在场片全写
#: "吊坠正面布满…纹理"（画面里没有人）；唯一误报是 `C3`——
#: "一位黑发女性…桌上放有一条银色链式项链，表面有细密珠状纹理"（主体是人、商品只是摆件）。
#: 不排人物 ⇒ 可观察 6/10；排掉 ⇒ 5/10，正好等于 §2.3 的期望。
#:
#: ⚠️ 这条是**用措辞近似"画面主体"**：它依赖 VLM"人物在场就会写女性/模特"的习惯。
#: 在本批夹具上它是被实测校准过的；**换一批真实素材必须重新验证这条辅助条件**。
_PERSON_WORDS: tuple[str, ...] = ("女性", "男子", "男人", "人物", "模特", "她", "他")


# ==================================================================== 样本视图

@dataclass(frozen=True)
class TemplateSample:
    """一个聚合样本（= 一条参考视频的一次拆解）。

    ⚠️ `segments` 里**空证据的条目只是 hypothesis**（契约 §6），
    求值器一律不得把它当作"这条特征成立/不成立"的依据。
    """

    sample_id: str
    author_id: str | None
    breakdown_id: str
    segments: tuple[Segment, ...] = ()
    evidence: tuple[Evidence, ...] = ()
    is_synthetic: bool = False

    def evidence_map(self) -> dict[str, Evidence]:
        return {e.evidence_id: e for e in self.evidence}

    def kinds_of(self, seg: Segment) -> set[str]:
        m = self.evidence_map()
        return {m[i].kind for i in seg.evidence_ids if i in m}

    def texts_of(self, seg: Segment, kinds: Sequence[str]) -> str:
        m = self.evidence_map()
        return "".join(m[i].text or "" for i in seg.evidence_ids
                       if i in m and m[i].kind in kinds)

    def has_any(self, kinds: Sequence[str]) -> bool:
        """这条样本里是否存在带指定证据种类的**有证据**结构段。"""
        return any(bool(self.kinds_of(s) & set(kinds)) for s in self.segments)

    def segments_with(self, kinds: Sequence[str]) -> tuple[Segment, ...]:
        return tuple(s for s in self.segments if self.kinds_of(s) & set(kinds))

    @property
    def usable_segments(self) -> tuple[Segment, ...]:
        """排除 hypothesis（空证据）后的结构段。"""
        return tuple(s for s in self.segments if not contracts.is_hypothesis(s))


# ==================================================================== 特征定义

@dataclass(frozen=True)
class FeatureSpec:
    key: str
    label: str
    needs: tuple[str, ...]
    fn: Callable[[TemplateSample], tuple[bool, bool]]
    note: str = ""

    def evaluate(self, sample: TemplateSample) -> tuple[bool, bool]:
        """返回 `(observable, supported)`。

        ⚠️ 实现约定：**不可观察时必须返回 ``(False, False)``** ——
        看不清却报"支持"会把支持率虚高（`contracts.feature_stats` 也会挡，
        但两者都要挡，别只靠一层）。
        """
        obs, sup = self.fn(sample)
        if not obs:
            return False, False
        return True, bool(sup)


def _has_text(s: TemplateSample) -> bool:
    return s.has_any(TEXT_KINDS)


def _feat_opening_hook(s: TemplateSample) -> tuple[bool, bool]:
    obs = _has_text(s)
    if not obs or not s.segments:
        return obs, False
    first = s.segments[0]
    return True, (first.role == "HOOK"
                  or bool(s.texts_of(first, TEXT_KINDS).strip()))


def _feat_wear_demo(s: TemplateSample) -> tuple[bool, bool]:
    obs = s.has_any(_VISUAL_KINDS)
    if not obs:
        return False, False
    for seg in s.segments_with(_VISUAL_KINDS):
        blob = f"{seg.visual_description}{seg.onscreen_text}{s.texts_of(seg, TEXT_KINDS)}"
        if seg.role == "WEAR" or any(w in blob for w in WEAR_WORDS):
            return True, True
    return True, False


def _is_detail_shot(seg: Segment) -> bool:
    """这一段是不是"细节/特写"镜（角色判定与措辞判定取或）。

    抽出来是给两条特征共用：`detail_shot`（整条片里**有没有**）与
    `product_closeup_opening`（有没有**放在开场 3 秒里**）。
    两者共用同一条镜别判据、只差一个位置条件 —— 这样"区别"才是可解释的。

    ⚠️ **实测**：在真实链路上，本函数实际上**只由措辞那半句驱动**。
    `contracts.SEGMENT_ROLES` 有 9 个角色，但唯一生产者 `contracts.assign_role`
    只可能返回 `CTA / HOOK / PRODUCT_DISPLAY / CLOSING / UNKNOWN` ——
    `DETAIL` 与 `MATERIAL` 一个都产不出来（10 条常规夹具实测角色分布：
    `HOOK 10 / PRODUCT_DISPLAY 78 / UNKNOWN 25`）。
    角色那半句留着是**为上游角色判定升级后自动生效**，不是当前的判别力所在；
    写报告时不要说成"靠镜别角色判出来的"。同一条也适用于 `_feat_wear_demo` 里的
    `seg.role == "WEAR"`。
    """
    return seg.role in ("DETAIL", "MATERIAL") or any(
        w in seg.visual_description for w in DETAIL_WORDS)


def _feat_detail_shot(s: TemplateSample) -> tuple[bool, bool]:
    obs = s.has_any(_VISUAL_KINDS)
    if not obs:
        return False, False
    for seg in s.segments_with(_VISUAL_KINDS):
        if _is_detail_shot(seg):
            return True, True
    return True, False


def _feat_product_closeup_opening(s: TemplateSample) -> tuple[bool, bool]:
    """规格「甲」：**开场前 3 秒内**出现商品特写。

    与 `detail_shot` 的唯一区别、也是这条特征存在的全部理由：
    `detail_shot` 问"整条片里有没有特写"，这条问"**特写是不是被放在开头**"。
    同一条片子完全可以 `detail_shot=True` 而这条不成立 ——
    把特写放在 30 秒处的片子，与开场 3 秒即给特写的片子，是两种不同的内容结构。

    ⚠️ 两件容易写错的事：

    1. **不许拿 `product_present` 顶替**。视觉观测里的 `product_present` 问的是
       "商品在不在画面里"，**不是**"是不是特写"。直接拿它当「甲」等于把规格改成
       实现碰巧提供的样子（本项目明令禁止）。特写是**镜别**问题，只能用镜别措辞判。
    2. **可观察性绑在"窗口内真的有被观测到的画面段"上**，不是绑在"整条片有画面"上。
       前 3 秒压根没拆出画面观测时，"开场有没有特写"就是**看不清**（遮挡片正是这种形态），
       按契约记不可观察、**不占分母**。若反过来把"整条片有画面"当可观察，
       每来一条没拆开头的片子都会往分母里塞一个"不支持"，支持率被被动压低 ——
       这正是模块开头"看不清不是没做"那条铁律的同一个坑。
    """
    window = [seg for seg in s.segments_with(_VISUAL_KINDS)
              if seg.start_ms < OPENING_WINDOW_MS]
    if not window:
        return False, False
    for seg in window:
        if _is_detail_shot(seg):
            return True, True
    return True, False


def _feat_micro_detail(s: TemplateSample) -> tuple[bool, bool]:
    """规格「乙」：有**超近距**细节镜（能看清表面刻字/纹理），且画面主体是商品而非人。

    与 `detail_shot` 的关系（这两条最容易被当成同一条，其实差在**三处**）：
    `detail_shot` 问"整条片里**有没有**细节/特写镜"（收"细节 / 链节 / 扣头"这类中景词）；
    这条问"有没有**贴到能看清表面**的镜"。三处分野：

    ① **词表窄**：只认 `MICRO_WORDS`（纹理/微距/超近/极近/刻字/铭刻），不认"细节/链节/扣头"；
    ② **排除人物在场**：那一镜必须是在拍商品（`_PERSON_WORDS`）；
    ③ **可观察性口径不同**：`detail_shot` 是"有画面即可观察"，这条是"**有没有那一镜**"。
    ③ 是注入实验里才被揪出来的 —— 把 ①② 都摘掉后，两者在 10 条夹具上**仍差 1 条**
    （C2：有画面但没有一个段命中特写词 ⇒ `detail_shot` 记"可观察不支持"，
    这条记"不可观察"）。所以"摘掉区分条件就恒同"的反向对照，
    只在 ③ 不产生差异的样本域里成立（单测的电池正是这种域，见
    `test_dropping_both_micro_conditions_makes_it_a_copy_of_detail_shot`）。

    在 10 条常规夹具上两者判定**不同**（基线：这条 5 可观察/5 支持，`detail_shot` 10 可观察/
    9 支持，逐条比下去有 **5 条片子**给出不同判定）。两个注入实测：
    只摘 ② ⇒ 6 可观察（C3 被误报）；把词表放宽成 `detail_shot` 的 ⇒ 9 可观察，
    且"与 `detail_shot` 判定不同的片子"从 5 条缩到 1 条（几乎成了副本）。
    所以这不是"给 detail_shot 换个名字"。

    ⚠️ 四件容易写错的事：

    1. **只看画面观测**（`visual_description`）。口播或屏上文字说"能看清表面纹理"是**主张**，
       不是"真的拍了微距"—— 拿它当证据就是把主张当观测（T18 的另一面）。
    2. **可观察性的口径与 `product_closeup_opening` 不同，别照抄。**
       规格 §2.2 给「乙」写的规则是"**S5 在不在**：有 = 可观察；跳过 S5 = **不可观察**" ——
       这问的是"**这条片子有没有拍到那一镜**"，不是"有没有画面"。
       一条全是中景/人像的片子，对"表面刻字/纹理"这个提问就是**不可观察**
       （不是"拍到了但没拍清"）。实测：10 条夹具上按此口径得 **5 可观察 / 5 支持**，
       与 §2.3、T17 的准备数逐条对上；若照抄"有画面即可观察"的写法会得 10/10，
       把那 5 条**根本没拍微距**的片子错记成"拍了但不支持"。
    3. ⚠️ 因此**本特征不返回 `(True, False)`**：规格 §2.3 对「乙」只给二态
       （可观察 / 不可观察），"能看清表面"这件事与"有没有那一镜"在规格里是同一件事。
       直接后果：它的**支持率在结构上恒为 100%**，判别力全部落在**覆盖率**上 ——
       这正是 T17 拿它演示"覆盖率门槛不可省"的原因（覆盖 50% < 门槛 70% ⇒ 弱特征）。
       写报告时不要说成"乙的支持率恰好 100%"，那会把它说成一个统计数据。
    4. **"画面主体是人"这一条不能省**，但它**只是近似**（见 `_PERSON_WORDS` 的说明）：
       省掉它，把项链当摆件摆在人面前的中景也会被算成"拍到超近微距"
       （10 条夹具上 6/10 ← 5/10，多出来的那条正是 C3）。
    """
    for seg in s.segments_with(_VISUAL_KINDS):
        desc = seg.visual_description
        if any(w in desc for w in MICRO_WORDS) and not any(p in desc for p in _PERSON_WORDS):
            return True, True
    return False, False


def _feat_product_visible(s: TemplateSample) -> tuple[bool, bool]:
    obs = s.has_any(_VISUAL_KINDS)
    if not obs:
        return False, False
    return True, s.has_any(("PRODUCT",))


def _feat_material_claim(s: TemplateSample) -> tuple[bool, bool]:
    """口播里有没有点名材质（**参考视频的主张**，T18 口径不变）。"""
    obs = s.has_any(_SPOKEN_KINDS)
    if not obs:
        return False, False
    for seg in s.segments_with(_SPOKEN_KINDS):
        spoken = s.texts_of(seg, _SPOKEN_KINDS)
        if contracts.material_families(spoken):
            return True, True
    return True, False


def _feat_cta_guide(s: TemplateSample) -> tuple[bool, bool]:
    obs = _has_text(s)
    if not obs:
        return False, False
    return True, any(seg.role == "CTA" for seg in s.usable_segments)


def _feat_author_onscreen_text(s: TemplateSample) -> tuple[bool, bool]:
    """创作者是否真的用了屏上文字（**水印不算**）。"""
    obs = s.has_any(_VISUAL_KINDS)
    if not obs:
        return False, False
    for ev in s.evidence:
        if ev.kind == "ONSCREEN_TEXT" and contracts.author_onscreen_texts(ev.text):
            return True, True
    return True, False


#: 结构特征表（顺序即报告顺序）。
FEATURE_SPECS: tuple[FeatureSpec, ...] = (
    FeatureSpec("opening_hook", "开场即给出钩子", TEXT_KINDS, _feat_opening_hook,
                "首段有口播或屏上文字"),
    FeatureSpec("wear_demo", "中段有佩戴/上身展示", _VISUAL_KINDS, _feat_wear_demo,
                "画面描述或角色命中佩戴"),
    FeatureSpec("detail_shot", "有细节特写镜", _VISUAL_KINDS, _feat_detail_shot,
                "特写/近景/链节/扣头等"),
    FeatureSpec("product_closeup_opening", "开场前 3 秒出现商品特写", _VISUAL_KINDS,
                _feat_product_closeup_opening,
                "首段起于 3000ms 内且镜别为特写（与 detail_shot 只差**位置**，不是它的副本）"),
    FeatureSpec("micro_detail", "有超近距细节（可辨表面纹理/刻字）", _VISUAL_KINDS,
                _feat_micro_detail,
                "与 detail_shot 的三处分野：词表窄 + 排除人物在场 + 可观察性口径"
                "（『有没有那一镜』，§2.2 的 S5 口径）⇒ 故不返回 (True, False)"),
    FeatureSpec("product_visible", "画面里明确出现商品", _VISUAL_KINDS, _feat_product_visible,
                "存在 PRODUCT 证据"),
    FeatureSpec("material_claim", "口播点名材质", _SPOKEN_KINDS, _feat_material_claim,
                "参考视频的主张，非本店商品事实"),
    FeatureSpec("cta_guide", "结尾有转化引导", TEXT_KINDS, _feat_cta_guide,
                "角色判定为 CTA"),
    FeatureSpec("author_onscreen_text", "创作者使用屏上文字", _VISUAL_KINDS,
                _feat_author_onscreen_text, "**已剔平台水印**"),
)

FEATURE_BY_KEY: dict[str, FeatureSpec] = {f.key: f for f in FEATURE_SPECS}


# ==================================================================== 分组 / 聚合

def group_key(*, category: str, mechanism: str,
              presentation: str) -> dict[str, str]:
    """内容分组键（**模板名不是唯一键**，手册 §8 P4.2 原文）。"""
    return {"category": category.strip(), "mechanism": mechanism.strip(),
            "presentation": presentation.strip()}


def group_samples(samples: Sequence[TemplateSample],
                  group_of: Mapping[str, dict] | Callable[[TemplateSample], dict]
                  ) -> dict[tuple[str, str, str], list[TemplateSample]]:
    """先按内容表达问题/结构分组，再聚合（**不能跨组求共性**）。

    ``group_of`` 可以是 `sample_id -> {category, mechanism, presentation}` 的映射，
    也可以是一个把样本映射成分组键的函数。
    """
    out: "OrderedDict[tuple[str, str, str], list[TemplateSample]]" = OrderedDict()
    for s in samples:
        g = group_of(s) if callable(group_of) else group_of[s.sample_id]
        key = (g["category"], g["mechanism"], g["presentation"])
        out.setdefault(key, []).append(s)
    return dict(out)


def evaluate_sample(sample: TemplateSample,
                    specs: Sequence[FeatureSpec] = FEATURE_SPECS
                    ) -> dict[str, tuple[bool, bool]]:
    """对一条样本求每个特征的 `(observable, supported)`。"""
    return {spec.key: spec.evaluate(sample) for spec in specs}


def aggregate(matrix: Mapping[str, Mapping[str, tuple[bool, bool]]],
              specs: Sequence[FeatureSpec] = FEATURE_SPECS) -> list[FeatureStats]:
    """把"每条样本 × 每条特征"的矩阵折成每个特征的分母。

    ``matrix`` 的形状就是 T17 的"准备"（10 条视频各自可观察/支持）——
    真实链路里由 `evaluate_sample` 产出，规格验证里直接给数。
    """
    out: list[FeatureStats] = []
    for spec in specs:
        obs = [(matrix[sid][spec.key][0] if spec.key in matrix[sid] else False,
                matrix[sid][spec.key][1] if spec.key in matrix[sid] else False)
               for sid in matrix]
        out.append(contracts.feature_stats(spec.label, obs))
    return out


def author_diversity(author_ids: Sequence[str]) -> dict:
    """作者多样性（T17 第三个门槛看的就是它）。"""
    ids = [a for a in author_ids if a]
    counts: dict[str, int] = {}
    for a in ids:
        counts[a] = counts.get(a, 0) + 1
    return {"authors": len(counts), "max_author_share": contracts.author_share(ids),
            "distribution": dict(sorted(counts.items(), key=lambda kv: -kv[1]))}


# ==================================================================== 草案 / 门槛

@dataclass(frozen=True)
class TemplateDraft:
    """模板草案（落库前）。``status`` **由门槛判定写入**，调用方不得自选。"""

    group_key: dict
    sample_ids: tuple[str, ...]
    breakdown_ids: tuple[str, ...]
    author_ids: tuple[str, ...]
    sample_hash: str
    feature_support: tuple[FeatureStats, ...]
    gate: TemplateGate
    body: dict
    limitations: tuple[str, ...] = ()
    rule_version: str = RULE_VERSION
    issues: tuple[Issue, ...] = ()

    @property
    def status(self) -> str:
        return self.gate.status

    @property
    def unique_videos(self) -> int:
        return len(set(self.sample_ids))

    @property
    def diversity(self) -> dict:
        return author_diversity(self.author_ids)

    def strong_features(self) -> tuple[str, ...]:
        return tuple(s.feature for s in self.feature_support
                     if s.level == contracts.FEATURE_STRONG)

    def to_dict(self) -> dict:
        return {
            "group_key": dict(self.group_key), "status": self.status,
            "sample_ids": list(self.sample_ids),
            "breakdown_ids": list(self.breakdown_ids),
            "author_ids": list(self.author_ids),
            "sample_hash": self.sample_hash,
            "unique_videos": self.unique_videos,
            "diversity": self.diversity,
            "gate": self.gate.to_dict(),
            "feature_support": [s.to_dict() for s in self.feature_support],
            "strong_features": list(self.strong_features()),
            #: `strong_features` 是"**特征本身**达标"；`required_features` 才是"**这一版**敢当硬要求"。
            #: 门槛未过时后者为空、前者可能非空 —— 这个差额就是要给业主看的东西。
            "required_features": [r["feature"] for r in self.body["required"]],
            "body": self.body, "limitations": list(self.limitations),
            "rule_version": self.rule_version,
            "issues": [i.to_dict() for i in self.issues],
        }


def _required_from(feature_support: Sequence[FeatureStats]) -> list[dict]:
    """`required` 段：**只在强特征里挑**。

    契约 §6："模板的 required 段**不得在匹配时静默删除**" ——
    所以这里只把达到强特征门槛的写进 required；弱/不可判的一律进 `observable_only`，
    匹配时**允许缺席**，且会被明确标成"观察项"。

    ⚠️ 调用方必须再叠一层"样本门槛过了没有"（见 `build_draft`）：
    **特征本身达标 ≠ 这个特征可以当硬要求**。
    """
    out = []
    for st in feature_support:
        if st.level == contracts.FEATURE_STRONG:
            out.append({"feature": st.feature, "support_rate": round(st.support_rate, 4),
                        "coverage": round(st.coverage, 4), "required": True})
    return out


def _observable_only(feature_support: Sequence[FeatureStats], *,
                     gate_passed: bool = True) -> list[dict]:
    """非 required 的特征（弱 / 不可判 / **以及门槛未过时的强特征**）。

    门槛未过时，强特征也要落在这里 —— 它是"这个特征在样本里够硬，但样本本身不够",
    依然只是一条**观察项**，不是"必须做"。
    """
    out = []
    for st in feature_support:
        if gate_passed and st.level == contracts.FEATURE_STRONG:
            continue
        if not gate_passed and st.level == contracts.FEATURE_STRONG:
            reason = "样本门槛未过 ⇒ 本版只是观察版，不得作为必做项（T17：只能观察/试用）"
        elif st.level == contracts.FEATURE_INSUFFICIENT:
            reason = "可观察 0 条 ⇒ 不作判断"
        else:
            reason = "未同时达到支持率与覆盖率门槛 ⇒ 只作观察项"
        out.append({"feature": st.feature, "level": st.level,
                    "support_rate": round(st.support_rate, 4),
                    "coverage": round(st.coverage, 4), "required": False,
                    "reason": reason})
    return out


def _assert_unique_samples(samples: Sequence[TemplateSample]) -> None:
    """同一条视频（同一 `sample_id`）**不许在一份草案里出现两次**。

    ⚠️ 这不是锦上添花。下面的矩阵是 ``{sample_id: …}``，重复键会**静默覆盖**：
    后一条顶掉前一条，`total` 仍是 1，而版本里照样记着"2 条样本"。
    报告看起来完全正常，实际只用到了 1 条 —— 而且被顶掉的那一条
    可能是信息更全的那一版（例如带画面观测的那一版被无观测的重拆版顶掉）。

    **静默覆盖比静默重复计数更危险**：它连"多了一条"这个痕迹都不留，
    事后从 `feature_support` 里也看不出来（不像分母变大那样能对上账）。

    上游 `sampling.load_samples` 已按 reference 去重；这里是第二道 ——
    因为 `build_draft` 是公开入口，任何调用方都可能绕过第一道。
    """
    counts = Counter(s.sample_id for s in samples)
    dup = sorted(sid for sid, n in counts.items() if n > 1)
    if dup:
        raise ValueError(
            f"样本里出现重复 sample_id：{dup} —— 矩阵按 sample_id 建键，重复会**静默覆盖**"
            f"（后一条顶掉前一条），而版本里仍会记成 {len(samples)} 条样本。"
            f"同一条参考视频的不同拆解版本只能取其一。")


def build_draft(*, group: dict, samples: Sequence[TemplateSample],
                specs: Sequence[FeatureSpec] = FEATURE_SPECS,
                rule_version: str = RULE_VERSION,
                duration_range_ms: tuple[int, int] | None = None,
                min_unique_videos: int = 10, min_authors: int = 3,
                max_share: float = 0.40) -> TemplateDraft:
    """聚合一组样本，产出一份模板草案（含门槛判定与限制说明）。

    ⚠️ 三条门槛的数值**只从这里进**，且 `status` 只由 `contracts.template_gate` 决定 ——
    任何"样本不够但先标 CANDIDATE 以后再说"的写法都是自催眠（models.py 的同一条铁律）。
    """
    if not samples:
        raise ValueError("模板草案至少需要一条样本")
    _assert_unique_samples(samples)
    matrix = {s.sample_id: evaluate_sample(s, specs) for s in samples}
    feature_support = aggregate(matrix, specs)
    sample_ids = tuple(s.sample_id for s in samples)
    breakdown_ids = tuple(s.breakdown_id for s in samples)
    authors = tuple(s.author_id for s in samples)
    div = author_diversity(authors)
    gate = contracts.template_gate(
        unique_videos=len(set(sample_ids)), authors=div["authors"],
        max_author_share=div["max_author_share"],
        min_unique_videos=min_unique_videos, min_authors=min_authors, max_share=max_share)

    limitations: list[str] = list(gate.reasons)
    issues: list[Issue] = []
    #: 样本门槛过不过，决定 `required` 能不能写。
    #: ⚠️ 这一步不做，观察版就会带着 required 去支配下游 EditPlan ——
    #: 那时"只能观察/试用"（T17 原文）就成了一句没有落点的空话。
    gate_passed = gate.status == "CANDIDATE"
    if not gate_passed:
        limitations.append(
            "样本门槛未过 ⇒ 本版是**观察版**：`required` 刻意留空，任何特征都不得作为必做项；"
            "补齐独立视频/作者后重新编辑产生新版本")
    if any(s.is_synthetic for s in samples):
        limitations.append(
            "样本含合成夹具（is_synthetic=true）：只用于验证链路与分母算术，"
            "**不得当作真实创作者分布结论**")
    if div["authors"] < min_authors:
        limitations.append(
            f"作者仅 {div['authors']} 位（分布 {div['distribution']}）—— 作者多样性不足，"
            "共性可能只是某个人的习惯")
    for st in feature_support:
        if st.level == contracts.FEATURE_INSUFFICIENT:
            limitations.append(f"特征『{st.feature}』可观察 0 条 ⇒ 不作判断（不是'弱'）")
        elif st.level == contracts.FEATURE_WEAK and st.coverage < contracts.FEATURE_STRONG_MIN_COVERAGE:
            limitations.append(
                f"特征『{st.feature}』支持率 {st.support_rate:.0%} 但覆盖率仅 "
                f"{st.coverage:.0%} ⇒ 不能列强特征（看不清的不占分母）")

    body = {
        "rule_version": rule_version,
        "group": dict(group),
        "required": _required_from(feature_support) if gate_passed else [],
        "observable_only": _observable_only(feature_support, gate_passed=gate_passed),
        # 契约 §6：duration_range 是**规划范围**，不是切断口播的硬时长
        "duration_range_ms": list(duration_range_ms) if duration_range_ms else None,
        "duration_policy": "规划范围（非硬切）；匹配时不得据此裁断口播",
        "claims_policy": "口播/文字中的卖点是参考视频的主张，不得并入本店商品事实（T18）",
        "watermark_policy": "平台/模型水印不计入『创作者使用屏上文字』特征",
        "thresholds": {"min_unique_videos": min_unique_videos, "min_authors": min_authors,
                       "max_author_share": max_share,
                       "strong_min_support_rate": contracts.FEATURE_STRONG_MIN_SUPPORT_RATE,
                       "strong_min_coverage": contracts.FEATURE_STRONG_MIN_COVERAGE},
    }
    return TemplateDraft(
        group_key=dict(group), sample_ids=sample_ids, breakdown_ids=breakdown_ids,
        author_ids=authors, sample_hash=contracts.sample_hash(breakdown_ids),
        feature_support=tuple(feature_support), gate=gate, body=body,
        limitations=tuple(dict.fromkeys(limitations)), rule_version=rule_version,
        issues=tuple(issues))


# ==================================================================== EditPlan 版本

def make_plan(template_version_id: str, draft: TemplateDraft, *,
              note: str | None = None) -> dict:
    """生成一份引用**具体模板版本 id** 的编辑计划（EditPlan）。

    契约 §6：**编辑产生新版本，旧作品引用仍要能解析** —— 引用版本 id（而不是"当前版本"）
    是让这句话成立的前提。
    """
    return {
        "template_version_id": template_version_id,
        "rule_version": draft.rule_version,
        "group": dict(draft.group_key),
        "required": [r["feature"] for r in draft.body["required"]],
        "note": note,
    }


def parse_plan(plan: dict, version_body: dict, *, version_id: str,
               rule_version: str) -> dict:
    """按**计划引用的那一版**解析 EditPlan。

    版本对不上就显式报错，**绝不静默改用最新版** ——
    静默升级会让"旧作品引用仍可解析"变成"旧作品被悄悄改写"。
    """
    if plan.get("template_version_id") != version_id:
        raise ValueError(
            f"EditPlan 引用的是 {plan.get('template_version_id')}，"
            f"不能用版本 {version_id} 解析")
    if plan.get("rule_version") != rule_version:
        raise ValueError(
            f"规则版本不一致：计划 {plan.get('rule_version')} / 版本 {rule_version}")
    required = {r["feature"] for r in (version_body or {}).get("required", [])}
    planned = set(plan.get("required") or [])
    if not planned <= required:
        raise ValueError(f"计划里的 required 段在该版本中不存在：{sorted(planned - required)}")
    return {"template_version_id": version_id, "rule_version": rule_version,
            "group": dict(version_body.get("group") or {}),
            "required": sorted(required), "note": plan.get("note"),
            "resolved_from_body": True}
