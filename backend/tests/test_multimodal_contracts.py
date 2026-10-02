"""P4 拆解契约的纯函数单测（T16 证据链 / T17 分母与门槛）。

这些用例的价值在于**把分界钉死**：
T17 检的就是"支持率 100% 但覆盖 50% 不能列强特征"这类分界，
一旦有人把 `support_rate` 的分母从"可观察"改成"总数"，
或把门槛从"同时满足两条"改成"满足一条即可"，这里必须立刻变红。
"""
import pytest

from app.services.multimodal import contracts as C


# ------------------------------------------------------------------ 特征分母

def test_t17_a_feature_is_strong():
    """甲：10 条可观察、7 条支持 ⇒ 支持率 70%、覆盖 100% ⇒ **强特征**。"""
    st = C.feature_stats("甲·前3秒特写",
                         [(True, True)] * 7 + [(True, False)] * 3)
    assert (st.total, st.observable, st.support) == (10, 10, 7)
    assert st.support_rate == pytest.approx(0.70)
    assert st.coverage == pytest.approx(1.00)
    assert st.level == C.FEATURE_STRONG


def test_t17_b_feature_cannot_be_strong_despite_perfect_support_rate():
    """乙：5 条可观察、5 条支持 ⇒ 支持率 100%，**但覆盖仅 50% ⇒ 不能列强特征**。

    这是 T17 最容易写错的一条：只看支持率会把乙判成"最强特征"。
    """
    st = C.feature_stats("乙·超近微距",
                         [(True, True)] * 5 + [(False, False)] * 5)
    assert (st.total, st.observable, st.support) == (10, 5, 5)
    assert st.support_rate == pytest.approx(1.00)
    assert st.coverage == pytest.approx(0.50)
    assert st.level == C.FEATURE_WEAK, "覆盖不足 70% 时不得列强特征"


def test_t17_c_feature_is_weak():
    """丙：10 条可观察、6 条支持 ⇒ 支持率 60% ⇒ **弱特征**。"""
    st = C.feature_stats("丙·中段佩戴",
                         [(True, True)] * 6 + [(True, False)] * 4)
    assert st.support_rate == pytest.approx(0.60)
    assert st.coverage == pytest.approx(1.00)
    assert st.level == C.FEATURE_WEAK


def test_unobservable_feature_is_not_weak_but_insufficient():
    """可观察 0 条 ⇒ **不作判断**（INSUFFICIENT），不是"弱"。

    "看不清"与"看清了但没有"是两件事；把前者算成"弱"等于凭空造了一个结论。
    """
    st = C.feature_stats("看不清的特征", [(False, False)] * 10)
    assert st.observable == 0
    assert st.level == C.FEATURE_INSUFFICIENT


def test_supported_true_with_observable_false_is_not_counted_as_support():
    """调用方传 `(不可观察, 支持)` 属于搞错了 —— 不许算成支持（会虚高支持率）。"""
    st = C.feature_stats("x", [(False, True)] + [(True, True)])
    assert st.observable == 1
    assert st.support == 1, "不可观察的那条不得计入支持"
    assert st.support_rate == pytest.approx(1.0)


def test_empty_observation_set_does_not_blow_up():
    """空样本：分母为 0 时返回 0.0，不抛异常、不返回 1.0。"""
    st = C.feature_stats("x", [])
    assert (st.total, st.observable, st.support) == (0, 0, 0)
    assert st.support_rate == 0.0 and st.coverage == 0.0
    assert st.level == C.FEATURE_INSUFFICIENT


# ------------------------------------------------------------------ 模板门槛

def test_t17_gate_passes_on_10_videos_3_authors_4_3_3():
    """10 条 / 3 作者 / 4-3-3（占比 40%）⇒ 达门槛，可列候选。"""
    gate = C.template_gate(unique_videos=10, authors=3,
                           max_author_share=C.author_share(["a"] * 4 + ["b"] * 3 + ["c"] * 3))
    assert gate.status == "CANDIDATE" and gate.passed
    assert gate.evidence_summary["max_author_share"] == pytest.approx(0.4)


@pytest.mark.parametrize("videos,authors,share,expect_reason", [
    (9, 3, 0.3, "独立视频"),
    (10, 2, 0.3, "作者"),
    (10, 3, 0.5, "单作者占比"),      # 5/3/2 分布
])
def test_t17_gate_falls_back_to_observation(videos, authors, share, expect_reason):
    """9 条 / 2 作者 / 5-3-2 分布 ⇒ **只能观察或人工试用**，且要说明缺哪一条。"""
    gate = C.template_gate(unique_videos=videos, authors=authors,
                           max_author_share=share)
    assert gate.status == "OBSERVATION" and not gate.passed
    assert any(expect_reason in r for r in gate.reasons), gate.reasons


def test_gate_boundary_share_exactly_40_percent_passes():
    """占比**正好 40%** 应当过（"不超过 40%"含 40%）。浮点容差在这里起作用。"""
    gate = C.template_gate(unique_videos=10, authors=4,
                           max_author_share=4 / 10)
    assert gate.status == "CANDIDATE", gate.reasons


def test_author_share_empty_sample_is_zero_not_one():
    """没有样本时占比取 0.0 —— 取 1.0 会把空样本判成"作者集中"，方向相反。"""
    assert C.author_share([]) == 0.0
    assert C.author_share(["", None]) == 0.0  # type: ignore[list-item]


# ------------------------------------------------------------------ 输入指纹

def test_input_hash_changes_when_input_version_bumps():
    """人工修订必须能产生新指纹，否则会被唯一约束挡在门外。"""
    base = C.compute_input_hash(media_sha256="a" * 64, input_version=1,
                                model_version="m", prompt_version="p")
    revised = C.compute_input_hash(media_sha256="a" * 64, input_version=2,
                                   model_version="m", prompt_version="p")
    assert base != revised
    # 同参数稳定
    assert base == C.compute_input_hash(media_sha256="a" * 64, input_version=1,
                                        model_version="m", prompt_version="p")


def test_input_hash_changes_when_model_or_prompt_changes():
    """换模型/换提示词就是换输入 —— 必须重算，不能复用旧拆解。"""
    a = C.compute_input_hash(media_sha256="a" * 64, input_version=1,
                             model_version="m1", prompt_version="p1")
    b = C.compute_input_hash(media_sha256="a" * 64, input_version=1,
                             model_version="m2", prompt_version="p1")
    c = C.compute_input_hash(media_sha256="a" * 64, input_version=1,
                             model_version="m1", prompt_version="p2")
    assert len({a, b, c}) == 3


# ------------------------------------------------------------------ 证据与结构

def test_evidence_requires_artifact():
    """契约 §3："必须引用存在媒体/文本产物" ⇒ 空 artifact_id 直接拒。"""
    with pytest.raises(ValueError):
        C.Evidence(kind="SPOKEN", start_ms=0, end_ms=1000, artifact_id="  ")
    with pytest.raises(ValueError):
        C.Evidence(kind="不存在的种类", start_ms=0, end_ms=1000, artifact_id="a")


def test_evidence_rejects_inverted_range():
    with pytest.raises(ValueError):
        C.Evidence(kind="SPOKEN", start_ms=2000, end_ms=1000, artifact_id="a")


def test_segment_without_evidence_is_hypothesis_not_commonality():
    """契约 §6：空证据只能作 hypothesis，**不计共性**。"""
    with_ev = C.Segment(segment_id="s1", start_ms=0, end_ms=8000,
                        evidence_ids=("ev-1",))
    without = C.Segment(segment_id="s2", start_ms=8000, end_ms=16000,
                        uncertainties=("链扣被字幕压住，看不清",))
    assert with_ev.has_evidence and not without.has_evidence
    assert C.hypotheses([with_ev, without]) == [without]


def test_segment_serialises_contract_fields():
    """segment 形状必须与契约 §6 的字段表逐项对上。"""
    seg = C.Segment(segment_id="s1", start_ms=0, end_ms=8000,
                    spoken_text="这条链子我戴了两个星期",
                    onscreen_text="925 纯银", visual_description="商品特写",
                    role="HOOK", claimed_benefits=("925 纯银", "不会过敏"),
                    evidence_ids=("ev-1",), uncertainties=("表面刻字看不清",))
    d = seg.to_dict()
    assert set(d) == {"segment_id", "start_ms", "end_ms", "spoken_text",
                      "onscreen_text", "visual_description", "role",
                      "claimed_benefits", "evidence_ids", "uncertainties"}
    assert seg.duration_ms == 8000


def test_transcript_status_separates_silence_from_failure():
    """契约 §6：**音轨存在不等于有人声** ⇒ 无声是成功，只有 FAILED 是失败。"""
    assert C.transcript_succeeded("OK")
    assert C.transcript_succeeded("NO_SPEECH")
    assert C.transcript_succeeded("NO_AUDIO_TRACK")
    assert not C.transcript_succeeded("FAILED")
    assert not C.transcript_succeeded("SKIPPED")


def test_sample_hash_ignores_order_and_duplicates():
    """同组同输入 hash 幂等：样本集合相同、顺序不同 ⇒ 同一份输入。"""
    assert (C.sample_hash(["a", "b", "c"])
            == C.sample_hash(["c", "a", "b"])
            == C.sample_hash(["a", "b", "c", "a"]))
    assert C.sample_hash(["a", "b"]) != C.sample_hash(["a", "b", "c"])
