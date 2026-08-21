"""核心路径单元测试（P3-1）。

覆盖规划文档要求的核心逻辑（纯函数 + 轻量 mock，不依赖数据库/外部服务）：
- 知识时间衰减计算
- CSV 解析（百分号/投流标记）
- 成片时间轴分配 / 节拍量化 / 段落时长解析
- 归因：投流排除、置信门控拦截、单视频诊断判定
- 聚合置信度校准
"""
from types import SimpleNamespace
from datetime import datetime, timedelta

import pytest

from app.services import knowledge
from app.services import attribution
from app.services import editing
from app.services import aggregate
from app.api import publish


# ---------------------------------------------------------------- 知识时间衰减
def test_decay_half_life():
    """30 天半衰期：30 天后值减半。"""
    updated = datetime(2026, 1, 1)
    now = datetime(2026, 1, 31)  # 30 天
    assert knowledge._decay(1.0, updated, 30, now) == pytest.approx(0.5)


def test_decay_no_elapsed():
    """未经过时间不衰减。"""
    now = datetime(2026, 1, 1)
    assert knowledge._decay(1.0, now, 30, now) == 1.0


def test_decay_updated_at_none():
    """无更新时间返回原值。"""
    assert knowledge._decay(1.0, None, 30) == 1.0


# ---------------------------------------------------------------- CSV 解析
def test_parse_rate_percent():
    assert publish.parse_rate("35%") == pytest.approx(0.35)


def test_parse_rate_decimal():
    assert publish.parse_rate("0.35") == pytest.approx(0.35)


def test_parse_rate_empty():
    assert publish.parse_rate("") is None
    assert publish.parse_rate(None) is None


def test_parse_bool_true_variants():
    assert publish.parse_bool("1") is True
    assert publish.parse_bool("true") is True
    assert publish.parse_bool("是") is True
    assert publish.parse_bool("yes") is True


def test_parse_bool_false_variants():
    assert publish.parse_bool("0") is False
    assert publish.parse_bool("") is False
    assert publish.parse_bool(None) is False


# ---------------------------------------------------------------- 成片时间轴
def test_parse_segment_range():
    assert editing._parse_segment_range("0-3s") == pytest.approx(3.0)
    assert editing._parse_segment_range("3-8s") == pytest.approx(5.0)
    assert editing._parse_segment_range("垃圾输入") == pytest.approx(3.0)  # 默认 3s


def test_allocate_timeline_proportional():
    """按时长占比分配 target_duration。"""
    structure = [
        {"start": "0-3s", "segment": "钩子", "content": ""},
        {"start": "3-7s", "segment": "产品展示", "content": ""},
    ]
    tl = editing.allocate_timeline(structure, target_duration=10.0)
    # 3:4 占比 → 4.29 : 5.71（四舍五入后约 4.29 + 5.71 = 10）
    assert sum(t["duration"] for t in tl) == pytest.approx(10.0, abs=0.1)
    assert tl[0]["segment"] == "钩子"


def test_snap_timeline_to_beat():
    """节拍量化到 BPM 周期倍数。"""
    tl = [{"segment": "a", "duration": 1.1}, {"segment": "b", "duration": 1.9}]
    snapped = editing._snap_timeline_to_beat(tl, bpm=120)  # beat = 0.5s
    for t in snapped:
        assert t["duration"] % 0.5 == pytest.approx(0, abs=1e-6)


def test_snap_timeline_no_bpm():
    tl = [{"segment": "a", "duration": 1.1}]
    assert editing._snap_timeline_to_beat(tl, 0) == tl


# ---------------------------------------------------------------- 归因
def _mk_metrics(vid, play, like, invested=False):
    return SimpleNamespace(video_out_id=vid, play=play, like=like,
                           comment=0, share=0, is_invested=invested,
                           completion_rate=None)


def _mk_out(vid, template_id, asset_ids=None):
    return SimpleNamespace(id=vid, template_id=template_id, asset_ids=asset_ids or [],
                           publish_time=None)


def test_collect_grouped_excludes_invested():
    """投流样本被排除，不污染赞播比。"""
    outs = [_mk_out(1, 10)]
    mm = {1: [
        _mk_metrics(1, 10000, 100),      # 正常
        _mk_metrics(1, 1000000, 10, invested=True),  # 投流：高播放低赞，若混入会拉低赞播比
    ]}
    groups = attribution.collect_grouped(outs, mm)
    assert groups[0]["n"] == 1  # 只有 1 条正常样本
    assert groups[0]["excluded"] == 1
    assert groups[0]["like_play_ratio"] == pytest.approx(0.01)


def test_collect_grouped_empty_play():
    """播放为 0 的样本计入样本量，但不参与赞播比（rates 空 → 0）。"""
    outs = [_mk_out(1, 10)]
    mm = {1: [_mk_metrics(1, 0, 0)]}
    groups = attribution.collect_grouped(outs, mm)
    assert groups[0]["n"] == 1  # 样本仍计入
    assert groups[0]["like_play_ratio"] == 0  # 无有效播放，赞播比 0


def test_run_attribution_gate(monkeypatch):
    """置信门控：最少组 < 5 时拦截，不调用 AI。"""
    groups = [{"template_id": 1, "n": 3, "like_play_ratio": 0.05}]
    import app.services.attribution as attr_mod
    called = []

    def fake_chat(*a, **k):
        called.append(1)
        return {}
    monkeypatch.setattr(attr_mod.ai, "deepseek_chat", fake_chat)
    result = attribution.run_attribution(groups, {1: "模板A"})
    assert result["confidence"] == "低"
    assert "样本不足" in result["conclusion"]
    assert called == []  # AI 未被调用


def test_video_diagnostics_verdict():
    """单视频诊断：高于/低于模板均值判定。"""
    outs = [_mk_out(1, 10), _mk_out(2, 10)]
    mm = {
        1: [_mk_metrics(1, 1000, 100)],  # 赞播比 0.1
        2: [_mk_metrics(2, 1000, 10)],   # 赞播比 0.01
    }
    tpl_avg = {10: 0.05}
    diag = attribution.collect_video_diagnostics(outs, mm, tpl_avg)
    by_id = {d["video_out_id"]: d for d in diag}
    assert by_id[1]["verdict"] == "高于模板均值"  # 0.1 / 0.05 = 2 > 1.5
    assert by_id[2]["verdict"] == "低于模板均值"  # 0.01 / 0.05 = 0.2 < 0.5


# ---------------------------------------------------------------- 聚合置信度
def test_confidence_calibrate():
    c = aggregate._confidence_calibrate(0.8, 10)
    assert c == pytest.approx(0.8)  # 10 条不惩罚
    c2 = aggregate._confidence_calibrate(0.8, 20)
    assert c2 == pytest.approx(0.9)  # 20 条 +0.1
    c3 = aggregate._confidence_calibrate(0.99, 30)
    assert c3 <= 0.97  # 封顶 0.97
