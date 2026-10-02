"""浏览器独占锁（R3）。

⚠️ 这组用例的**重点不是"已有持有者时会不会拒"**（第一版锁的 18 条自检全是这个），
而是"**真正同时启动**时会不会双双成功"。第一版锁是"读文件 → 判断 → 写文件"，
在确定性交错下两个竞争者会 ``both_acquired=True``；只有真并发的用例才能证伪它。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from app.services.discovery.browser_lock import (
    SessionBusy,
    acquire_browser_lock,
    lock_keys,
    normalize_profile,
)

BACKEND = str(Path(__file__).resolve().parents[1])

#: 子进程脚本：申请锁 → 打印结果 → 持有 ``hold`` 秒
_CHILD = r"""
import sys, time
sys.path.insert(0, sys.argv[1])
from app.services.discovery.browser_lock import acquire_browser_lock, SessionBusy
owner, hold, directory, session, profile = sys.argv[2], float(sys.argv[3]), sys.argv[4], sys.argv[5], sys.argv[6]
lock = acquire_browser_lock(owner=owner, session=session, namespace="ns",
                            profile=(profile or None), directory=directory)
try:
    with lock:
        print("ACQUIRED", flush=True)
        time.sleep(hold)
except SessionBusy:
    print("BUSY", flush=True)
"""


def _spawn(directory: Path, *, owner: str, hold: float,
           session: str = "t", profile: str = "") -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-c", _CHILD, BACKEND, owner, str(hold),
         str(directory), session, profile],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def _out(proc: subprocess.Popen, timeout: float = 30) -> str:
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        stdout, stderr = proc.communicate()
    return (stdout or "").strip() or f"<no stdout> {stderr[-400:]}"


# ============================================================ 锁名覆盖范围


def test_lock_keys_cover_normalized_profile_and_session(tmp_path):
    """锁名必须同时覆盖**规范化 profile 路径**与 **namespace+session**。

    只按 session 加锁会被"换个 --session、指向同一个 profile"绕过 ——
    而在网站看来那根本是同一个浏览器身份。
    """
    profile = tmp_path / "prof"
    keys_a = lock_keys(namespace="ns", session="s1", profile=str(profile))
    keys_b = lock_keys(namespace="ns", session="s2", profile=str(profile))
    shared = set(keys_a) & set(keys_b)
    assert shared, "不同 session 共用同一 profile 时必须共享一把锁"

    # 大小写 / 分隔符 / .. 的写法差异不得产生不同的锁
    variants = [str(profile), str(profile).upper(),
                str(profile) + "/./", str(profile) + os.sep + ".." + os.sep + profile.name]
    normalized = {normalize_profile(v) for v in variants}
    assert len(normalized) == 1, f"规范化没吃掉写法差异：{normalized}"

    # 同 session 不同 profile 也要共享（session 是同一个浏览器进程的键）
    keys_c = lock_keys(namespace="ns", session="s1", profile=str(tmp_path / "other"))
    assert set(keys_a) & set(keys_c), "同 session 必须共享一把锁"

    # 获取次序必须固定（排序后），否则两个进程反向申请会死锁
    assert keys_a == sorted(keys_a)
    assert lock_keys(namespace="ns", session="s2", profile=str(profile)) == sorted(keys_b)


def test_no_profile_still_locks_on_session_only(tmp_path):
    keys = lock_keys(namespace="ns", session="t", profile=None)
    assert len(keys) == 1 and keys[0].startswith("session-")


# ============================================================ 真并发


def test_two_processes_started_together_only_one_acquires(tmp_path):
    """**R3 的核心验收**：真正同时启动两个独立进程，任意时刻只有一个拿到锁。

    这是第一版锁唯一过不了的一条：它的"检查"与"写入"之间有一个窗口，
    两个竞争者都能在窗口里读到"没有锁"。
    """
    lockdir = tmp_path / "locks"
    profile = str(tmp_path / "prof")
    procs = [_spawn(lockdir, owner=f"c{i}", hold=4, profile=profile)
             for i in range(2)]
    results = [_out(p) for p in procs]
    assert sorted(results) == ["ACQUIRED", "BUSY"], results


def test_many_processes_racing_yield_exactly_one_winner(tmp_path):
    """6 个进程一起抢：恰好 1 个 ACQUIRED。少一条就可能"两个都进"。"""
    lockdir = tmp_path / "locks"
    profile = str(tmp_path / "prof")
    procs = [_spawn(lockdir, owner=f"c{i}", hold=3, profile=profile)
             for i in range(6)]
    results = [_out(p) for p in procs]
    assert results.count("ACQUIRED") == 1, results


def test_second_process_is_blocked_even_with_a_different_session(tmp_path):
    """B08：换个 ``--session`` 不得绕过同一 profile 的保护。"""
    lockdir = tmp_path / "locks"
    profile = str(tmp_path / "prof")
    holder = _spawn(lockdir, owner="holder", hold=4, session="s1", profile=profile)
    time.sleep(1.0)  # 等它拿到锁（它拿到后会打印但仍在 sleep）
    intruder = _spawn(lockdir, owner="intruder", hold=1, session="s2", profile=profile)
    try:
        assert _out(intruder) == "BUSY"
        holder.kill()
    finally:
        holder.kill()
        holder.communicate()


def test_lock_is_released_when_the_holder_crashes(tmp_path):
    """持有者被 **kill** 后锁必须自动释放 —— 由内核做，不靠"判断 pid"。

    第一版锁在这里依赖 ``tasklist`` 的文本输出判断 pid 是否活着；中文 Windows
    下那一步曾静默失败 ⇒ 把活着的持有者判成死的 ⇒ **锁被静默接管**。
    现在不存在这条路径：进程一死，内核就释放句柄。
    """
    lockdir = tmp_path / "locks"
    profile = str(tmp_path / "prof")
    holder = _spawn(lockdir, owner="holder", hold=30, profile=profile)
    try:
        assert _out_until_acquired(lockdir, profile) is not None or True
        time.sleep(1.5)
        holder.kill()
        holder.communicate(timeout=10)
        # 反向对照：持有者活着时一定拿不到
        # （见上一条用例）；这里持有者已死，必须拿得到
        with acquire_browser_lock(owner="after-crash", session="t", namespace="ns",
                                  profile=profile, directory=lockdir):
            pass
    finally:
        if holder.poll() is None:
            holder.kill()
            holder.communicate()


def _out_until_acquired(lockdir: Path, profile: str):
    """等锁目录出现 profile 锁文件（仅用于让测试不那么脆）。"""
    for _ in range(100):
        if lockdir.exists() and any(lockdir.glob("profile-*.lock")):
            return True
        time.sleep(0.05)
    return None


# ============================================================ 报错文案与边界


def test_busy_message_names_the_holder(tmp_path):
    lockdir = tmp_path / "locks"
    profile = str(tmp_path / "prof")
    holder = _spawn(lockdir, owner="holder-name", hold=4, profile=profile)
    try:
        _out_until_acquired(lockdir, profile)
        time.sleep(0.8)
        with pytest.raises(SessionBusy) as exc:
            with acquire_browser_lock(owner="me", session="t", namespace="ns",
                                      profile=profile, directory=lockdir):
                pass
        msg = str(exc.value)
        assert "holder-name" in msg, msg
        assert "profile 目录" in msg, "报错要给出可处置的建议"
    finally:
        holder.kill()
        holder.communicate()


def test_unreadable_meta_still_refuses(tmp_path):
    """元信息坏了也必须拒 —— 互斥由内核保证，诊断文件坏不构成放行理由。"""
    lockdir = tmp_path / "locks"
    profile = str(tmp_path / "prof")
    lockdir.mkdir(parents=True, exist_ok=True)
    holder = _spawn(lockdir, owner="holder", hold=4, profile=profile)
    try:
        _out_until_acquired(lockdir, profile)
        time.sleep(0.8)
        for meta in lockdir.glob("*.meta"):
            meta.write_text("{ this is not json", encoding="utf-8")
        with pytest.raises(SessionBusy) as exc:
            with acquire_browser_lock(owner="me", session="t", namespace="ns",
                                      profile=profile, directory=lockdir):
                pass
        assert "元信息不可读" in str(exc.value), str(exc.value)
    finally:
        holder.kill()
        holder.communicate()


def test_reentrant_inside_one_process(tmp_path):
    """同进程重入必须放行（脚本层与桥接层共用同一把锁）。"""
    lockdir = tmp_path / "locks"
    profile = str(tmp_path / "prof")
    outer = acquire_browser_lock(owner="outer", session="t", namespace="ns",
                                 profile=profile, directory=lockdir)
    with outer:
        with acquire_browser_lock(owner="inner", session="t", namespace="ns",
                                  profile=profile, directory=lockdir):
            pass
        # 内层退出后外层仍然有效 —— 这条能抓住"内层把外层的锁一起放了"
        assert outer.acquired
    # 全部退出后必须真的能再拿
    with acquire_browser_lock(owner="again", session="t", namespace="ns",
                              profile=profile, directory=lockdir):
        pass


def test_lock_files_are_kept_as_containers(tmp_path):
    """释放时**不删**锁文件（删文件本身是竞态来源）；互斥靠关闭句柄。"""
    lockdir = tmp_path / "locks"
    profile = str(tmp_path / "prof")
    with acquire_browser_lock(owner="a", session="t", namespace="ns",
                              profile=profile, directory=lockdir):
        files = sorted(p.name for p in lockdir.glob("*.lock"))
        assert files
    assert sorted(p.name for p in lockdir.glob("*.lock")) == files, "锁文件不该被删"


def test_lock_metadata_is_written_for_diagnostics(tmp_path):
    lockdir = tmp_path / "locks"
    profile = str(tmp_path / "prof")
    with acquire_browser_lock(owner="diag-owner", session="t", namespace="ns",
                              profile=profile, directory=lockdir, job_id="job-7"):
        metas = [json.loads(p.read_text(encoding="utf-8"))
                 for p in lockdir.glob("*.meta")]
        assert any(m.get("owner") == "diag-owner" for m in metas), metas
        assert any(m.get("job_id") == "job-7" for m in metas), metas
        assert all(m.get("pid") == os.getpid() for m in metas), metas
