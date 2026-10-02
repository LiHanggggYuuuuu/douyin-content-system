"""跨运行的浏览器实例身份复核：``AgentBrowserBridge.check_instance_continuity``。

为什么单独立一个文件
--------------------
这条判据回答的是**跨运行**的问题：上一轮那个窗口，这一轮还是不是它、登录态还在不在。

2026-10-02 实测的事故正是这个缺口：14:29 的收尾记着「窗口与登录态仍在、可直接复用，
不必重新登录」；到 20:29 复核时，同一个 ``dcc-p3`` 会话（守护进程 pid 都没变）
已经被换成了一棵用**空临时配置**启动的新浏览器 —— 旧 profile 的调试端口拒绝连接、
``exit_type`` 变成 ``Crashed``、chrome 进程树 PID 全换。而既有的稳定性指标
（``browser_relaunches`` / ``launch_hashes_seen``）**只在一次运行内有效**，
跨运行一个字都看不见。于是"可以直接复用、不必重新登录"这句话在证据上**没有判据**。

离线验收的边界
--------------
用**注入的指纹文件 + 假运行时**验收：不启动浏览器、不读真实用户目录
（真实目录由 ``instance_state_dir`` 覆盖到 ``tmp_path``）。
``profile_cdp_alive`` 用**真的**本地监听/关闭套接字来验，所以"端口连不上"
这件事本身也是被证明过的，而不是靠打桩假装的。
"""
from __future__ import annotations

import json
import socket

from app.services.discovery import bridge as bridge_mod
from app.services.discovery.bridge import AgentBrowserBridge, profile_cdp_alive

#: 2026-10-02 现场实测到的两个 launchHash（换树前 / 换树后）
_HASH_BEFORE = 2344821939417719639
_HASH_AFTER = 17708193349526584638


# --------------------------------------------------------------------- 工具


def _free_port() -> int:
    """拿一个**当前没人监听**的端口（绑上再关掉）。"""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _write_port_file(profile, port: int) -> None:
    profile.mkdir(parents=True, exist_ok=True)
    (profile / "DevToolsActivePort").write_text(
        f"{port}\n/devtools/browser/0000-fake\n", encoding="utf-8")


def _state_path(tmp_path):
    return tmp_path / "state" / "t.dcc-instance.json"


def _seed_state(tmp_path, payload: dict) -> None:
    path = _state_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _bridge(tmp_path, monkeypatch, runtime, *, session_present=False, cdp_alive=None):
    """造一个桥接：运行时信息与"profile 里有没有登录态"都被注入，绝不起真浏览器。"""
    monkeypatch.setattr(bridge_mod, "profile_has_douyin_session",
                        lambda profile: session_present)
    if cdp_alive is not None:
        monkeypatch.setattr(bridge_mod, "profile_cdp_alive",
                            lambda profile, **kw: cdp_alive)
    b = AgentBrowserBridge(
        node_bin="node", agent_browser_js="ab.js", session="t", hold_lock=False,
        profile=str(tmp_path / "profile"),
        instance_state_dir=str(tmp_path / "state"),
    )
    b._session_runtime = lambda: dict(runtime)  # type: ignore[method-assign]
    return b


def _runtime(launch_hash=_HASH_BEFORE, daemon_pid=8436, target_host="www.douyin.com"):
    return {"session": "t", "daemon_pid": daemon_pid, "launch_hash": launch_hash,
            "target_host": target_host, "target_id": "AAAA"}


# ------------------------------------------------- 端口可连性（真套接字，不打桩）


def test_cdp_alive_true_when_port_really_listening(tmp_path):
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = int(srv.getsockname()[1])
    _write_port_file(tmp_path, port)
    try:
        assert profile_cdp_alive(tmp_path) is True
    finally:
        srv.close()


def test_cdp_alive_false_when_port_refused(tmp_path):
    # 绑上再关 ⇒ 该端口当前没有监听者；连过去会被积极拒绝。
    _write_port_file(tmp_path, _free_port())
    assert profile_cdp_alive(tmp_path) is False


def test_cdp_alive_none_means_unknown_not_dead(tmp_path):
    """端口文件读不到是**未知**，不是"死了" —— 别把未知写成 False。"""
    assert profile_cdp_alive(tmp_path) is None          # 目录里没有 DevToolsActivePort
    assert profile_cdp_alive(None) is None              # 压根没有 profile

    (tmp_path / "DevToolsActivePort").write_text("not-a-port\n", encoding="utf-8")
    assert profile_cdp_alive(tmp_path) is None          # 内容不是端口


# --------------------------------------------------------- 指纹：脱敏与完整性


def test_fingerprint_does_not_leak_absolute_profile_path(tmp_path, monkeypatch):
    """指纹要能进证据 ⇒ 只能留 profile 的**摘要**，不能留完整路径（含用户名）。"""
    b = _bridge(tmp_path, monkeypatch, _runtime())
    fp = b.instance_fingerprint()
    blob = json.dumps(fp, ensure_ascii=False)
    assert str(tmp_path) not in blob
    assert b.profile not in blob
    assert len(fp["profile_digest"]) == 12
    assert fp["daemon_pid"] == 8436
    assert fp["launch_hash"] == _HASH_BEFORE
    assert fp["target_host"] == "www.douyin.com"
    assert fp["profile_cdp_alive"] is None       # tmp profile 没有端口文件 ⇒ 未知
    assert fp["profile_session_present"] is False


# ----------------------------------------------------------- 第一轮 / 完全一致


def test_first_seen_then_same_and_state_written(tmp_path, monkeypatch):
    b = _bridge(tmp_path, monkeypatch, _runtime(), cdp_alive=True)

    first = b.check_instance_continuity()
    assert first["verdict"] == "first-seen"
    assert first["previous"] is None
    assert first["needs_relogin"] is False

    path = _state_path(tmp_path)
    assert path.exists(), "第一轮必须把指纹落盘，否则跨运行无从比对"
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["launch_hash"] == _HASH_BEFORE

    second = b.check_instance_continuity()
    assert second["verdict"] == "same"
    assert second["needs_relogin"] is False
    assert second["reasons"] == ["与上一轮完全一致"]


def test_negative_control_only_timestamp_differs_is_still_same(tmp_path, monkeypatch):
    """⚠️ 负对照：**只有 ``at`` 不同**时必须判 ``same``。

    这是本文件最重要的一条。若把每次都变的时间戳算进比较，判据会**恒为"变了"**
    —— 恒红的判据不会指出缺陷，只会训练人忽略红色。所以这里"只差时间戳"这个
    前提是被显式断言出来的：先证明两边的 ``at`` 确实不同，再要求结论仍是 ``same``。
    """
    b = _bridge(tmp_path, monkeypatch, _runtime(), cdp_alive=True)

    fp = b.instance_fingerprint()
    _seed_state(tmp_path, {**fp, "at": "2020-01-01T00:00:00+00:00"})

    res = b.check_instance_continuity()
    assert res["previous"]["at"] != res["current"]["at"]   # 前提：确实只差时间戳
    assert res["verdict"] == "same"
    assert res["reasons"] == ["与上一轮完全一致"]


# --------------------------------------------------------------- 换了实例的判定


def test_new_instance_requires_relogin_when_profile_has_no_session(tmp_path, monkeypatch):
    """2026-10-02 现场那一幕：换了进程树、且新 profile 里没有登录态。"""
    b = _bridge(tmp_path, monkeypatch, _runtime(), session_present=False, cdp_alive=True)
    b.check_instance_continuity()                       # 第一轮：旧实例

    b._session_runtime = lambda: dict(_runtime(launch_hash=_HASH_AFTER))
    res = b.check_instance_continuity()

    assert res["verdict"] == "new-instance"
    assert res["needs_relogin"] is True
    assert any("launch_hash" in r for r in res["reasons"]), res["reasons"]
    assert res["previous"]["launch_hash"] == _HASH_BEFORE
    assert res["current"]["launch_hash"] == _HASH_AFTER


def test_new_instance_but_profile_still_logged_in_needs_no_relogin(tmp_path, monkeypatch):
    """换了一批进程树、但登录态仍在固定 profile 里 ⇒ **不必重扫**。

    换树与"要重新登录"是两件事，不能混：这条就是在把它们分开。
    """
    b = _bridge(tmp_path, monkeypatch, _runtime(), session_present=True, cdp_alive=True)
    b.check_instance_continuity()

    b._session_runtime = lambda: dict(_runtime(launch_hash=_HASH_AFTER))
    res = b.check_instance_continuity()
    assert res["verdict"] == "new-instance"
    assert res["needs_relogin"] is False


def test_profile_switch_is_detected(tmp_path, monkeypatch):
    """profile 目录换了（例如被重建成临时目录）⇒ 必须被发现。

    这是 20:29 那次最要命的一半：浏览器不是换了一棵同样的树，而是换成了一棵
    **用空临时配置**的树 —— 登录态根本没被加载。
    """
    b = _bridge(tmp_path, monkeypatch, _runtime(), session_present=True, cdp_alive=True)
    b.check_instance_continuity()

    b.profile = str(tmp_path / "another-profile")
    res = b.check_instance_continuity()
    assert res["verdict"] == "new-instance"
    assert any("profile" in r for r in res["reasons"]), res["reasons"]


def test_daemon_change_alone_is_detected(tmp_path, monkeypatch):
    b = _bridge(tmp_path, monkeypatch, _runtime(), cdp_alive=True)
    b.check_instance_continuity()

    b._session_runtime = lambda: dict(_runtime(daemon_pid=9999))
    res = b.check_instance_continuity()
    assert res["verdict"] == "new-instance"
    assert any("守护进程" in r for r in res["reasons"]), res["reasons"]


def test_previous_alive_but_now_refused_is_detected(tmp_path, monkeypatch):
    """上一轮端口连得上、这一轮拒连 —— 这正是"实例已经不在"的现场判据。"""
    b = _bridge(tmp_path, monkeypatch, _runtime(), cdp_alive=True)
    b.check_instance_continuity()

    monkeypatch.setattr(bridge_mod, "profile_cdp_alive", lambda profile, **kw: False)
    res = b.check_instance_continuity()
    assert res["verdict"] == "new-instance"
    assert any("拒连" in r for r in res["reasons"]), res["reasons"]


# ------------------------------------------------------------- 状态文件坏掉时


def test_broken_state_file_is_unknown_and_does_not_raise(tmp_path, monkeypatch):
    """辅助文件损坏必须**如实记成未知**，而不是抛异常把整轮跑废。"""
    b = _bridge(tmp_path, monkeypatch, _runtime(), cdp_alive=True)
    path = _state_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{ 这不是 JSON", encoding="utf-8")

    res = b.check_instance_continuity()          # 不抛
    assert res["verdict"] == "unknown"
    assert res["needs_relogin"] is False         # 未知不等于"要重新登录"
    # 坏文件必须被本轮的正确指纹覆盖，否则下一轮还是 unknown
    assert json.loads(path.read_text(encoding="utf-8"))["launch_hash"] == _HASH_BEFORE


def test_state_file_that_is_not_an_object_is_unknown(tmp_path, monkeypatch):
    b = _bridge(tmp_path, monkeypatch, _runtime(), cdp_alive=True)
    _seed_state(tmp_path, [1, 2, 3])             # 合法 JSON，但不是对象
    res = b.check_instance_continuity()
    assert res["verdict"] == "unknown"
