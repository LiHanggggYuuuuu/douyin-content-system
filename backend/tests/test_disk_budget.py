"""T06 磁盘预检（契约 §14 计算与资源边界补充）。

要点：按目标卷分别估算新增写入 E，保留余量 R=max(2GiB, 卷容量 5%)，
只有 free >= E+R 才允许开始；已存在文件不重复计入；无法估算时必须要求人工
确认空间预算，而不是静默放行。
"""
import errno

import pytest

from app.services.disk_budget import (
    GIB,
    DiskPlan,
    estimate_intermediate_bytes,
    estimate_output_bytes,
    is_no_space_error,
    plan_check,
    reserve_bytes,
)

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")


# --------------------------------------------------------------- 保留余量
def test_reserve_floor_is_two_gib_for_small_volume():
    assert reserve_bytes(10 * GIB) == 2 * GIB, "10GiB 的 5% 只有 0.5GiB，应取 2GiB 下限"


def test_reserve_uses_five_percent_for_large_volume():
    assert reserve_bytes(200 * GIB) == 10 * GIB


def test_reserve_is_exactly_max_of_the_two():
    assert reserve_bytes(40 * GIB) == 2 * GIB      # 5% = 2GiB，两者相等
    assert reserve_bytes(60 * GIB) == 3 * GIB      # 5% = 3GiB > 2GiB


# --------------------------------------------------------------- 估算
def test_compressed_output_estimate_adds_20_percent_margin():
    expected = int((6000 * 1000 * 100 / 8) * 1.2)
    assert estimate_output_bytes(bitrate_kbps=6000, duration_seconds=100) == expected


def test_output_estimate_scales_with_duration():
    one = estimate_output_bytes(bitrate_kbps=4000, duration_seconds=60)
    two = estimate_output_bytes(bitrate_kbps=4000, duration_seconds=120)
    assert two == pytest.approx(one * 2, rel=1e-6)


def test_intermediate_worst_case_is_larger_than_delivery_output():
    """未知过程按最坏中间格式估算，必须比成品估算保守。"""
    intermediate = estimate_intermediate_bytes(duration_seconds=60)
    delivery = estimate_output_bytes(bitrate_kbps=6000, duration_seconds=60)
    assert intermediate > delivery


# --------------------------------------------------------------- 计划聚合
def test_plan_excludes_already_existing_files(tmp_path):
    existing = tmp_path / "proxy.mp4"
    existing.write_bytes(b"x" * 16)

    plan = DiskPlan()
    plan.add("代理文件", 5 * GIB, path=existing)
    plan.add("下载原片", 1 * GIB)

    assert plan.new_write_bytes == 1 * GIB, "已存在文件不得重复计入新增写入"
    assert plan.skipped_existing == ("代理文件",)


def test_plan_counts_nonexistent_path():
    from pathlib import Path
    plan = DiskPlan()
    plan.add("输出成片", 2 * GIB, path=Path("D:/definitely/not/here/x.mp4"))
    assert plan.new_write_bytes == 2 * GIB


def test_plan_with_no_entries_requires_nothing():
    plan = DiskPlan()
    assert plan.new_write_bytes == 0
    assert plan.needs_manual_confirmation is False


# --------------------------------------------------------------- 判定
def test_check_passes_when_free_covers_requirement_and_reserve():
    plan = DiskPlan()
    plan.add("输出", 3 * GIB)

    decision = plan_check(free_bytes=10 * GIB, plan=plan, volume_capacity_bytes=100 * GIB)

    assert decision.ok is True
    assert decision.required_bytes == 3 * GIB
    assert decision.reserve_bytes == 5 * GIB
    assert decision.shortfall_bytes == 0


def test_check_refuses_when_free_below_required_plus_reserve():
    plan = DiskPlan()
    plan.add("输出", 3 * GIB)

    decision = plan_check(free_bytes=6 * GIB, plan=plan, volume_capacity_bytes=100 * GIB)

    assert decision.ok is False, "free(6) < E(3)+R(5) 必须拒绝开始"
    assert decision.shortfall_bytes == 2 * GIB


def test_check_reports_exact_boundary_as_ok():
    plan = DiskPlan()
    plan.add("输出", 3 * GIB)

    decision = plan_check(free_bytes=8 * GIB, plan=plan, volume_capacity_bytes=100 * GIB)

    assert decision.ok is True, "free == E+R 应恰好放行"
    assert decision.shortfall_bytes == 0


def test_unestimable_step_forces_manual_confirmation_even_with_free_space():
    plan = DiskPlan()
    plan.add("输出", 1 * GIB)
    plan.add_unestimable("第三方渲染中间态")

    decision = plan_check(free_bytes=100 * GIB, plan=plan, volume_capacity_bytes=200 * GIB)

    assert decision.ok is False
    assert decision.requires_manual_confirmation is True
    assert plan.needs_manual_confirmation is True


# --------------------------------------------------------------- 运行中写入失败
def test_no_space_error_is_recognised_as_disk_low():
    exc = OSError(errno.ENOSPC, "No space left on device")
    assert is_no_space_error(exc) is True


def test_quota_exceeded_is_treated_as_disk_low():
    exc = OSError(errno.EDQUOT, "Disk quota exceeded")
    assert is_no_space_error(exc) is True


def test_permission_error_is_not_disk_low():
    exc = OSError(errno.EACCES, "Permission denied")
    assert is_no_space_error(exc) is False


def test_wrapped_no_space_error_is_detected():
    try:
        raise OSError(errno.ENOSPC, "full")
    except OSError as inner:
        wrapped = RuntimeError("ffmpeg failed")
        wrapped.__cause__ = inner
    assert is_no_space_error(wrapped) is True


# --------------------------------------------------------------- 阈值可配置
def test_reserve_threshold_can_be_overridden_and_recorded():
    """阈值是首版本机默认，可在设置中调整 —— 调整后必须可被记录。"""
    assert reserve_bytes(10 * GIB, floor_bytes=1 * GIB, ratio=0.2) == 2 * GIB
    assert reserve_bytes(10 * GIB, floor_bytes=1 * GIB, ratio=0.05) == 1 * GIB
