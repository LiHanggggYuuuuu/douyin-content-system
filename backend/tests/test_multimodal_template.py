"""P4 批次 3 单测：模板分组、分母算术与门槛（T17 全句）。

T17 原文（`04-验收用例与追踪矩阵.md`）:

> **准备：** 10 条独立视频、作者分布 4/3/3。特征甲 10 条可观察、7 条支持；
> 乙 5 条可观察、5 条支持；丙 10 条可观察、6 条支持。
>
> **预期：** 甲可列强特征（70% 支持、100% 覆盖）；乙虽支持率 100%，覆盖仅 50%，
> 不能列强特征；丙为弱特征。改为 9 条、2 作者或 5/3/2 分布时只能观察/试用。
> 改模板产生新版本，旧 EditPlan 仍能解析原版本。

T17 的"准备"给的是**数字**，所以这里直接按这些数字造矩阵 —— 这就是规格输入，
不是"编数据"。真实素材侧的分母算术由 `p4/scripts/p4_4_template_denominator.py` 跑。
"""
from __future__ import annotations

import pytest

from app.services.multimodal import contracts as C, template as T

# ==================================================================== 规格矩阵工具

SPEC_ABC = tuple(
    T.FeatureSpec(name, name, ("VISUAL",), lambda s: (False, False))
    for name in ("甲", "乙", "丙")
)


def matrix_from_counts(counts: dict[str, tuple[int, int, int]], *, total: int = 10
                       ) -> dict[str, dict[str, tuple[bool, bool]]]:
    """`{特征: (总数, 可观察, 支持)}` → 逐样本矩阵（前 N 条可观察、前 M 条支持）。"""
    out: dict[str, dict[str, tuple[bool, bool]]] = {}
    for i in range(total):
        row: dict[str, tuple[bool, bool]] = {}
        for feat, (tot, obs, sup) in counts.items():
            o = i < obs
            row[feat] = (o, o and i < sup)
        out[f"v{i + 1:02d}"] = row
    return out


T17_COUNTS = {"甲": (10, 10, 7), "乙": (10, 5, 5), "丙": (10, 10, 6)}


def _levels(counts=T17_COUNTS, total=10):
    stats = T.aggregate(matrix_from_counts(counts, total=total), SPEC_ABC)
    return {s.feature: s for s in stats}


# ==================================================================== T17 主体

def test_t17_jia_is_strong():
    """甲：10 条可观察 / 7 条支持 ⇒ 70% 支持、100% 覆盖 ⇒ **强特征**。"""
    st = _levels()["甲"]
    assert (st.total, st.observable, st.support) == (10, 10, 7)
    assert st.support_rate == pytest.approx(0.70)
    assert st.coverage == pytest.approx(1.00)
    assert st.level == C.FEATURE_STRONG


def test_t17_yi_cannot_be_strong_despite_perfect_support_rate():
    """乙：支持率 100% 但覆盖仅 50% ⇒ **不能列强特征**（T17 最容易写错的一条）。"""
    st = _levels()["乙"]
    assert st.support_rate == pytest.approx(1.00)
    assert st.coverage == pytest.approx(0.50)
    assert st.level == C.FEATURE_WEAK


def test_t17_bing_is_weak():
    st = _levels()["丙"]
    assert st.support_rate == pytest.approx(0.60)
    assert st.level == C.FEATURE_WEAK


def test_t17_gate_passes_with_10_videos_3_authors_4_3_3():
    g = C.template_gate(unique_videos=10, authors=3, max_author_share=4 / 10)
    assert g.status == "CANDIDATE" and g.passed


def test_t17_nine_videos_only_observation():
    g = C.template_gate(unique_videos=9, authors=3, max_author_share=3 / 9)
    assert g.status == "OBSERVATION"
    assert any("独立视频 9 < 10" in r for r in g.reasons)


def test_t17_two_authors_only_observation():
    g = C.template_gate(unique_videos=10, authors=2, max_author_share=5 / 10)
    assert g.status == "OBSERVATION"
    assert any("作者 2 < 3" in r for r in g.reasons)


def test_t17_5_3_2_distribution_only_observation():
    """5/3/2 ⇒ 单作者占比 50% > 40% ⇒ 只能观察/试用。"""
    g = C.template_gate(unique_videos=10, authors=3, max_author_share=5 / 10)
    assert g.status == "OBSERVATION"
    assert any("单作者占比" in r for r in g.reasons)


def test_exactly_40_percent_author_share_passes():
    """4/10 恰好 40% ⇒ **应当通过**（浮点比较要留容差，否则"刚好达标"被判超标）。"""
    g = C.template_gate(unique_videos=10, authors=3, max_author_share=0.4)
    assert g.status == "CANDIDATE"


def test_observable_zero_is_insufficient_not_weak():
    """可观察 0 条 ⇒ **不作判断**，不是"弱"。"""
    st = T.aggregate(matrix_from_counts({"甲": (10, 0, 0)}), SPEC_ABC)[0]
    assert st.level == C.FEATURE_INSUFFICIENT


# ==================================================================== 样本与分组

def _ev(eid, kind, text, start=0, end=1000):
    return C.Evidence(kind=kind, start_ms=start, end_ms=end, artifact_id="art.mp4",
                      text=text, producer_version="test", evidence_id=eid)


def _sample(sid: str, author: str, *, onscreen="同款链接在评论区",
            visual="银色金属项链特写", role="HOOK", spoken="链身是 925 纯银",
            with_evidence=True, is_synthetic=False) -> T.TemplateSample:
    vis = _ev(f"{sid}-vis", "VISUAL", visual)
    txt = _ev(f"{sid}-txt", "ONSCREEN_TEXT", onscreen)
    spk = _ev(f"{sid}-spk", "SPOKEN", spoken)
    ids = (vis.evidence_id, txt.evidence_id, spk.evidence_id) if with_evidence else ()
    seg = C.Segment(segment_id="seg-01", start_ms=0, end_ms=1000, spoken_text=spoken,
                    onscreen_text=onscreen, visual_description=visual, role=role,
                    evidence_ids=ids)
    return T.TemplateSample(sample_id=sid, author_id=author, breakdown_id=f"bd-{sid}",
                            segments=(seg,), evidence=(vis, txt, spk),
                            is_synthetic=is_synthetic)


def test_hypothesis_segment_does_not_count_as_feature_support():
    """契约 §6：**空证据只能作 hypothesis，不计共性**。

    首段有"钩子话术"但没有任何证据 ⇒ 不能算作"有开场钩子"。
    """
    s = _sample("v1", "a", with_evidence=False)
    row = T.evaluate_sample(s)
    assert row["opening_hook"] == (False, False)


def test_watermark_is_not_counted_as_author_onscreen_text():
    """水印（"视频由AI生成"）不是创作者用的屏上文字 —— 否则该特征 4/4 恒真、零区分度。"""
    assert C.author_onscreen_texts("项链细节展示 / 视频由AI生成") == ("项链细节展示",)
    assert C.author_onscreen_texts("视频由AI生成") == ()
    assert C.author_onscreen_texts("") == ()


def test_feature_author_onscreen_text_only_true_for_real_text():
    only_wm = _sample("w1", "a", onscreen="视频由AI生成")
    real = _sample("w2", "a", onscreen="便宜又百搭 闭眼入 / 视频由AI生成")
    assert T.evaluate_sample(only_wm)["author_onscreen_text"] == (True, False)
    assert T.evaluate_sample(real)["author_onscreen_text"] == (True, True)


def test_occlusion_like_unobservable_feature_is_not_counted_as_unsupported():
    """看不见（没有任何画面证据）⇒ **不可观察**，不是"不支持"。

    这条要是写反，遮挡样本一多，模板就会自动长出"这些片子都不爱拍细节"的假结论。
    """
    s = _sample("v1", "a", visual="x", with_evidence=False)
    assert T.evaluate_sample(s)["detail_shot"] == (False, False)


# ==================================================================== 规格「甲」

def _multi_sample(sid: str, author: str,
                  segs: list[tuple[int, str, str]]) -> T.TemplateSample:
    """多段样本：`segs` = `[(start_ms, 画面描述, 角色), …]`，每段各带一条 VISUAL 证据。"""
    evidence, segments = [], []
    for i, (start, visual, role) in enumerate(segs, start=1):
        eid = f"{sid}-vis{i}"
        evidence.append(_ev(eid, "VISUAL", visual, start=start, end=start + 1000))
        segments.append(C.Segment(segment_id=f"{sid}-s{i}", start_ms=start,
                                  end_ms=start + 1000, spoken_text="", onscreen_text="",
                                  visual_description=visual, role=role,
                                  evidence_ids=(eid,)))
    return T.TemplateSample(sample_id=sid, author_id=author, breakdown_id=f"bd-{sid}",
                            segments=tuple(segments), evidence=tuple(evidence))


def test_new_specs_are_wired_into_the_default_table():
    """新特征必须真的进了默认表 —— 否则它只在自己的单测里成立，报告里根本看不见。"""
    assert T.FEATURE_BY_KEY["product_closeup_opening"].label == "开场前 3 秒出现商品特写"
    assert T.FEATURE_BY_KEY["micro_detail"].label == "有超近距细节（可辨表面纹理/刻字）"
    keys = [f.key for f in T.FEATURE_SPECS]
    assert keys.count("product_closeup_opening") == 1        # 不许重名（重名会让报告错位）
    assert keys.count("micro_detail") == 1
    # ⚠️ 这里刻意**不写死条数**：写死就会在下次加特征时变成一条"忘了改"的坏断言
    # （本项目已经栽过一次：UI 探针里写死的 `rows === 7` 在加「甲」时漏改）。
    # 改成"条数 == 去重后的键数"，这条才等于"表里没有重键"。
    assert len(T.FEATURE_SPECS) == len(set(keys))


def test_opening_closeup_is_supported():
    """规格「甲」：首段（起点 0）就是特写 ⇒ 支持。"""
    s = _multi_sample("jia", "a", [(0, "银色项链链节特写", "HOOK")])
    assert T.evaluate_sample(s)["product_closeup_opening"] == (True, True)


def test_closeup_at_the_end_is_detail_shot_but_NOT_opening_closeup():
    """⭐ 这条特征存在的**全部理由**：特写放在片尾 ⇒ `detail_shot` 支持、它不支持。

    若这条不成立，新特征就只是 `detail_shot` 的副本 —— 加了等于没加。
    """
    s = _multi_sample("late", "a", [
        (0, "模特戴着银色项链在街头走动", "WEAR"),
        (30000, "链节与扣头特写", "DETAIL"),
    ])
    row = T.evaluate_sample(s)
    assert row["detail_shot"] == (True, True)
    assert row["product_closeup_opening"] == (True, False)


def test_opening_window_boundary_is_exclusive_at_3000ms():
    """窗口是 ``start_ms < 3000``：2999 算开场、3000 **不算**（开区间）。"""
    assert T.evaluate_sample(
        _multi_sample("w2999", "a", [(2999, "项链特写", "DETAIL")])
    )["product_closeup_opening"] == (True, True)
    # 唯一的画面段从 3000ms 起 ⇒ 窗口内没有**被观测到的**画面 ⇒ 不可观察（不是"不支持"）
    assert T.evaluate_sample(
        _multi_sample("w3000", "a", [(3000, "项链特写", "DETAIL")])
    )["product_closeup_opening"] == (False, False)


def test_opening_blind_spot_is_unobservable_not_unsupported():
    """前 3 秒没有画面观测（遮挡 / 没拆开头）⇒ 不可观察、**不占分母**。"""
    s = _sample("blind", "a", with_evidence=False)
    assert T.evaluate_sample(s)["product_closeup_opening"] == (False, False)


def test_opening_without_closeup_is_observable_but_unsupported():
    """开场有画面、但只是远景/上身 ⇒ **可观察、不支持**（要占分母）。"""
    s = _multi_sample("wide", "a", [(0, "模特戴着项链站在门口", "WEAR")])
    assert T.evaluate_sample(s)["product_closeup_opening"] == (True, False)


def test_removing_the_opening_window_would_make_it_a_copy_of_detail_shot(monkeypatch):
    """⭐ 反向对照（照 `e2e-injection-discipline`）：**不写位置条件，这条特征就白加**。

    先证"原样下两条特征**不同**"，再把时间窗放大到覆盖全片，证"注入后两条**恒同**"。
    差异全部由 `start_ms` 这一个条件产生 —— 这就是它的判别力所在。
    （若有人把 `start_ms` 那半句删掉，本用例会红，而其他用例可能照样绿。）
    """
    s = _multi_sample("late2", "a", [
        (0, "模特戴着项链走动", "WEAR"),
        (30000, "扣头特写", "DETAIL"),
    ])
    before = T.evaluate_sample(s)
    assert before["product_closeup_opening"] != before["detail_shot"], "原样下两者必须不同"

    monkeypatch.setattr(T, "OPENING_WINDOW_MS", 10 ** 9)   # 去掉时间窗
    after = T.evaluate_sample(s)
    assert after["product_closeup_opening"] == after["detail_shot"], \
        "注入后两者恒同 ⇒ 这条特征的判别力全部来自『位置』"


# ==================================================================== 规格「乙」

def _micro_battery() -> list[T.TemplateSample]:
    """一组角色都不是 `DETAIL/MATERIAL` 的样本。

    ⚠️ 为什么要在意角色：`detail_shot` = "角色 ∈ {DETAIL, MATERIAL} **或** 命中特写措辞"。
    真实链路上 `assign_role` 产不出 `DETAIL/MATERIAL`（见 `template._is_detail_shot` 的实测说明），
    但单测里角色是我自己造的 —— 若电池里混进一个 `DETAIL` 段，
    "注入后两特征恒同"就会被角色那半句破坏，红得莫名其妙。这里统一避开 `DETAIL/MATERIAL`。
    """
    return [
        # 纯商品微距（规则：支持）
        _multi_sample("b1", "a", [(38000, "吊坠正面布满密集凸起的颗粒状纹理", "PRODUCT_DISPLAY")]),
        # C3 形态：人 + 商品摆件 + 纹理 ⇒ 按 §2.2 的 S5 口径是**不可观察**（C3 在 §2.3 里就是 ❌不可观察）
        _multi_sample("b2", "a", [
            (8000, "一位黑发女性坐在白色桌前，桌上放有一条银色链式项链，表面有细密珠状纹理",
             "PRODUCT_DISPLAY")]),
        # 中景特写词、但没贴到表面 ⇒ 同样不可观察（这条片子没有"能看清表面"的那一镜）
        _multi_sample("b3", "a", [(0, "项链链节与扣头清晰可见", "HOOK")]),
        # 无画面观测（遮挡片形态）
        _sample("b4", "a", with_evidence=False),
    ]


def test_micro_detail_supported_on_a_product_only_macro_shot():
    """规格「乙」：纯商品微距镜（画面里没有人、看得清表面）⇒ 可观察 + 支持。"""
    s = _multi_sample("s5", "a", [
        (38000, "银色金属圆盘吊坠悬挂在链式项链上，吊坠正面布满密集凸起的颗粒状纹理",
         "PRODUCT_DISPLAY")])
    assert T.evaluate_sample(s)["micro_detail"] == (True, True)


def test_micro_detail_person_frame_is_unobservable_not_a_false_positive():
    """⭐ C3 形态：画面主体是人、商品只是摆件 ⇒ **不可观察**（§2.3 里 C3 的「乙」正是 ❌不可观察）。

    这条同时钉住与 `detail_shot` 的**差异侧**：同一段上两条特征必须给出不同判定，
    否则「乙」就只是 `detail_shot` 的副本（加了等于没加）。

    ⚠️ 注意这里不是"可观察但不支持"：§2.2 把「乙」的可观察性绑在 **S5 在不在**上，
    而 S5 是"镜头极近、扫过吊坠表面"——没有这一镜，就是**看不清**，不占分母。
    """
    s = _multi_sample("c3", "a", [
        (8000, "一位黑发女性身穿米白色针织毛衣，坐在白色桌前；桌上放有一条银色链式项链，"
               "表面有细密珠状纹理", "PRODUCT_DISPLAY")])
    row = T.evaluate_sample(s)
    assert row["micro_detail"] == (False, False)
    assert row["detail_shot"] == (True, True), "两者必须不同 —— 否则「乙」是 detail_shot 的副本"


def test_micro_detail_only_reads_the_picture_not_the_claim():
    """口播/屏上文字说"能看清纹理"是**主张**，不是"真的拍了微距" ⇒ 不可观察。

    观测与主张的界线是 T18 的另一面：把口播当画面证据，等于让创作者自己给自己打分。
    """
    s = _sample("claim", "a", visual="模特戴着项链站在门口",
                onscreen="表面纹理清晰可见", spoken="凑近看能看清表面纹理")
    assert T.evaluate_sample(s)["micro_detail"] == (False, False)


def test_micro_detail_blind_spot_is_unobservable_not_unsupported():
    """没有画面观测（遮挡 / 没拆出画面）⇒ 不可观察、**不占分母**，不是"不支持"。"""
    assert T.evaluate_sample(_sample("blind", "a", with_evidence=False))["micro_detail"] \
        == (False, False)


def test_micro_detail_never_reports_observable_but_unsupported():
    """「乙」的结构形状：**永不**返回 `(True, False)`（见 `_feat_micro_detail` 第 3 条）。

    这不是造型洁癖，而是一条会被误读的事实的落点：它意味着「乙」的支持率
    **结构性恒为 100%**，判别力全部落在**覆盖率**上 —— T17 说的
    "支持率 100% 但覆盖仅 50% ⇒ 不能列强特征"就是这么来的。
    哪天有人把可观察性改成"有画面即可观察"，本用例会红。
    """
    cases = _micro_battery() + [_multi_sample("wear", "a", [(0, "模特戴着项链走动", "WEAR")])]
    for s in cases:
        obs, sup = T.evaluate_sample(s)["micro_detail"]
        assert not (obs and not sup), f"{s.sample_id}: 出现了『可观察但不支持』"


def test_widening_micro_words_alone_is_not_enough(monkeypatch):
    """只放宽词表、仍保留人物排除 ⇒ 人+商品那条依然不算「乙」。"""
    s = _micro_battery()[1]
    monkeypatch.setattr(T, "MICRO_WORDS", T.DETAIL_WORDS)
    row = T.evaluate_sample(s)
    assert row["detail_shot"] == (True, True)
    assert row["micro_detail"] == (False, False)


def test_removing_person_exclusion_alone_is_not_enough(monkeypatch):
    """只取消人物排除、仍用窄词表 ⇒ 中景的"链节/扣头"不该被算成"超近微距"。"""
    s = _micro_battery()[2]
    monkeypatch.setattr(T, "_PERSON_WORDS", ())
    row = T.evaluate_sample(s)
    assert row["detail_shot"] == (True, True)
    assert row["micro_detail"] == (False, False)


def test_micro_detail_observability_differs_from_detail_shot():
    """⭐ 第三处分野（**注入实验才揪出来的**）：可观察性口径不同。

    这与词表、人物两条无关 —— 一段画面里只要**没有任何**特写类措辞：
    `detail_shot` 仍因"这条片子有画面"记**可观察（不支持）**，而「乙」记**不可观察**。
    真实素材上的实例就是 `C2`（有画面、没有特写段）：把前两条条件都摘掉后，
    两条特征在 10 条夹具上**仍差这一条**。
    """
    s = _multi_sample("wide-only", "a", [(0, "银色项链平放在浅色亚麻布上", "PRODUCT_DISPLAY")])
    row = T.evaluate_sample(s)
    assert row["detail_shot"] == (True, False)
    assert row["micro_detail"] == (False, False)


def test_dropping_both_micro_conditions_makes_it_a_copy_of_detail_shot(monkeypatch):
    """⭐ 反向对照：把①②两条区分条件**一起**摘掉 ⇒ 「乙」必须退化成 `detail_shot` 的副本。

    判别力来自**合取**：词表收窄 **且** 排除人物在场。缺任何一条它都还与 `detail_shot` 不同
    （上面两条用例各自钉住这一点）；两条全摘掉就必须**恒同** ——
    否则说明还有差异没写进文档，那这条特征的"为什么与邻居不同"就说不清了。

    ⚠️ 适用域：本用例的电池里**每个样本都满足"有画面就必有特写措辞"**，
    也就是第三处分野（可观察性口径）在这个域里不产生差异。
    真实素材上它会产生差异（C2）—— 那条由
    `test_micro_detail_observability_differs_from_detail_shot` 单独钉住。
    把这条域的边界写出来，是因为"注入后恒同"这句话**有前提**，
    不写清楚就会在下一个人手里被当成普遍成立的结论。
    """
    battery = _micro_battery()
    before = [T.evaluate_sample(s) for s in battery]
    assert any(r["micro_detail"] != r["detail_shot"] for r in before), "原样下两者必须不同"

    monkeypatch.setattr(T, "MICRO_WORDS", T.DETAIL_WORDS)
    monkeypatch.setattr(T, "_PERSON_WORDS", ())
    after = [T.evaluate_sample(s) for s in battery]
    assert all(r["micro_detail"] == r["detail_shot"] for r in after), \
        "两条条件都摘掉后仍与 detail_shot 不同 ⇒ 还有第三条差异没被说明"


def test_grouping_is_by_content_key_not_by_name():
    """先按内容结构分组：同组同一族，不同组分开聚合。"""
    a = _sample("a1", "u1")
    b = _sample("b1", "u2")
    groups = T.group_samples(
        [a, b],
        {"a1": {"category": "配饰", "mechanism": "佩戴体验", "presentation": "口播+特写"},
         "b1": {"category": "配饰", "mechanism": "开箱", "presentation": "口播+特写"}})
    assert len(groups) == 2
    assert ("配饰", "佩戴体验", "口播+特写") in groups


# ==================================================================== 门槛与草案

def _ten_samples(authors=("a", "a", "a", "a", "b", "b", "b", "c", "c", "c")):
    return [_sample(f"v{i + 1:02d}", authors[i]) for i in range(10)]


def test_draft_with_real_material_shape_is_observation():
    """4 条样本 / 2 作者 / 单作者 75% ⇒ **三条门槛全不过 ⇒ 只能观察**。"""
    samples = [_sample("A1", "authorA")] + [
        _sample(f"SYN-{i}", "SYN-boundary") for i in range(3)]
    draft = T.build_draft(
        group=T.group_key(category="配饰", mechanism="佩戴体验", presentation="口播+特写"),
        samples=samples)
    assert draft.status == "OBSERVATION"
    assert draft.unique_videos == 4
    assert draft.diversity["authors"] == 2
    assert draft.diversity["max_author_share"] == pytest.approx(0.75)
    assert len(draft.gate.reasons) == 3
    assert not draft.body["required"], "门槛不过时不得产出 required 强特征"


def test_duplicate_sample_id_is_rejected_not_silently_overwritten():
    """同一条视频（同 `sample_id`）在一份草案里出现两次 ⇒ 必须**报错**，不许静默处理。

    为什么这条关键：草案的特征矩阵是 ``{sample_id: 判定}``，
    重复键会**静默覆盖** —— `total` 仍是 1、`unique_videos` 仍是 1、
    `sample_ids` 却记着 2 条。也就是说**任何聚合结果看不出来异常**，
    只有把"重复"这件事本身当成错误才拦得住。
    （本项目的对照教训：静默去重会让人以为"我给了 10 条"。）
    """
    dup = [_sample("A1", "authorA"), _sample("A1", "authorA")]
    with pytest.raises(ValueError, match="重复 sample_id"):
        T.build_draft(
            group=T.group_key(category="配饰", mechanism="佩戴体验",
                              presentation="口播+特写"),
            samples=dup)


def test_duplicate_sample_id_would_have_hidden_a_degraded_version():
    """把"静默覆盖"的后果也钉住：**后传入的那一条会顶掉前一条**。

    这里模拟"带画面观测的版本 + 没拿到观测的重拆版本"同时进来：
    两次的顺序不同，聚合出的结果就不同 —— 也就是
    "我到底算的是哪一版"取决于**参数顺序**，而报告里完全看不出来
    （`total`/`unique_videos` 都一样）。
    这正是 `_assert_unique_samples` 要挡的形态；挡的方式是**报错**，
    不是替调用方挑一个。
    """
    good = _sample("A1", "authorA")                                  # 有画面描述
    degraded = _sample("A1", "authorA", visual="", onscreen="")      # 没拿到观测/屏上文字
    assert T.evaluate_sample(good) != T.evaluate_sample(degraded), "两条样本本身就应当不同"

    # 直接照抄 build_draft 里那句矩阵构造，展示"顺序决定结果"
    m_good_first = {s.sample_id: T.evaluate_sample(s) for s in (good, degraded)}
    m_bad_first = {s.sample_id: T.evaluate_sample(s) for s in (degraded, good)}
    assert m_good_first != m_bad_first, "顺序反了结果就反了 ⇒ 不许靠顺序决定用哪一版"


def test_draft_meeting_all_gates_is_candidate():
    draft = T.build_draft(
        group=T.group_key(category="配饰", mechanism="佩戴体验", presentation="口播+特写"),
        samples=_ten_samples())
    assert draft.status == "CANDIDATE"
    assert draft.diversity["distribution"] == {"a": 4, "b": 3, "c": 3}


def test_synthetic_samples_are_declared_as_limitation():
    draft = T.build_draft(
        group=T.group_key(category="配饰", mechanism="佩戴体验", presentation="口播+特写"),
        samples=[_sample(f"v{i:02d}", "a", is_synthetic=True) for i in range(10)])
    assert any("合成夹具" in x for x in draft.limitations)


def test_insufficient_feature_is_not_written_into_required():
    """可观察 0 条的特征只能进 `observable_only`，**不得进 required**。"""
    samples = [_sample(f"v{i:02d}", "a", with_evidence=False) for i in range(10)]
    draft = T.build_draft(
        group=T.group_key(category="x", mechanism="y", presentation="z"),
        samples=samples)
    assert all(r["feature"] not in {s.feature for s in draft.feature_support
                                    if s.level == C.FEATURE_INSUFFICIENT}
               for r in draft.body["required"])
    assert draft.body["observable_only"]


def test_duration_range_is_a_planning_range_not_a_hard_cut():
    draft = T.build_draft(
        group=T.group_key(category="x", mechanism="y", presentation="z"),
        samples=_ten_samples(), duration_range_ms=(30000, 90000))
    assert draft.body["duration_range_ms"] == [30000, 90000]
    assert "非硬切" in draft.body["duration_policy"]


# ==================================================================== EditPlan 版本

def _draft_v1():
    return T.build_draft(
        group=T.group_key(category="配饰", mechanism="佩戴体验", presentation="口播+特写"),
        samples=_ten_samples())


def test_old_editplan_still_parses_against_its_own_version():
    """T17："改模板产生新版本，旧 EditPlan 仍能解析原版本"。"""
    v1 = _draft_v1()
    plan = T.make_plan("tv-1", v1, note="旧作品引用")
    # v2 换了样本集 → 强特征可能变少
    v2 = T.build_draft(
        group=v1.group_key,
        samples=[_sample(f"v{i:02d}", "a", visual="只有一段描述") for i in range(10)])
    # 计划仍按 v1 的 body 解析，且**不被静默升级到 v2**
    resolved = T.parse_plan(plan, v1.body, version_id="tv-1", rule_version=v1.rule_version)
    assert resolved["template_version_id"] == "tv-1"
    assert set(resolved["required"]) == {r["feature"] for r in v1.body["required"]}
    if v2.body["required"] != v1.body["required"]:
        assert set(plan["required"]) != {r["feature"] for r in v2.body["required"]}
    with pytest.raises(ValueError):
        T.parse_plan(plan, v2.body, version_id="tv-2", rule_version=v2.rule_version)


def test_plan_rejects_mismatched_rule_version():
    v1 = _draft_v1()
    plan = T.make_plan("tv-1", v1)
    with pytest.raises(ValueError):
        T.parse_plan(plan, v1.body, version_id="tv-1", rule_version="p4-template-v99")


def test_plan_required_must_exist_in_the_version_body():
    v1 = _draft_v1()
    plan = T.make_plan("tv-1", v1)
    plan["required"] = list(plan["required"]) + ["并不存在的特征"]
    with pytest.raises(ValueError):
        T.parse_plan(plan, v1.body, version_id="tv-1", rule_version=v1.rule_version)


def test_sample_hash_is_order_insensitive():
    """样本集合相同、顺序不同 ⇒ 同一份输入（否则会凭空多出一个版本）。"""
    a, b = _sample("v01", "a"), _sample("v02", "b")
    d1 = T.build_draft(group=T.group_key(category="x", mechanism="y", presentation="z"),
                       samples=[a, b])
    d2 = T.build_draft(group=T.group_key(category="x", mechanism="y", presentation="z"),
                       samples=[b, a])
    assert d1.sample_hash == d2.sample_hash
