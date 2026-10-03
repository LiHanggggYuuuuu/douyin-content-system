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

判据分层（2026-10-03 补）
-------------------------
本文件原先只钉住"**变了就要报**"，结果把一个**旁证字段**供成了结论：
``launch_hash`` 单独变化就判 ``new-instance``，而现场实测那一次实例其实没换
（只读探针证明页面就在业务域）。所以这一版把判据**按能否证伪分两档**，
并新增 ``suspect-change`` 这个**如实**的中间结论：

* 只有 ``hard`` 判据（``profile_digest`` / ``daemon_pid`` / 端口可连性）成立
  才允许说"实例被换掉了"；
* 只有 ``soft`` 判据（``launch_hash``）变化 ⇒ 说 ``suspect-change``，
  并要求复用前先做只读探针。

⚠️ 边界：这一节的**正/反向对照**是在**离线注入**的输入上做的（现场那组数原样抄进来），
它证明的是**判据本身的判别力**，不是"下次真实运行一定会报对"。
真实环境里的跨轮判别力另见 P3 报告 §8.19（已验 ``same`` 方向）与 §8.20。

三态：取不到值 ≠ 变了（2026-10-03 真实环境实测）
------------------------------------------------
同一天的**只读跨轮审计**又暴露一条：`launch_hash` 只在**本进程 launch 过**之后才有值
（它来自 batch 结果）⇒ 任何"没开浏览器"的审计里它恒为 `None`；若把 `None` 当"变了"，
**每一次只读审计都会报变化** ⇒ `suspect-change` 成为恒真信号（恒真的判据只会训练人忽略红色）。
所以：任一侧取不到值的判据进 `uncomparable_items`、**不进** `changed_items`；
`same` 还额外要求"至少比过一条 hard 判据"，一条都没比过 ⇒ `unknown`。
`needs_relogin` 同理是三态（`None` = 登录态读不出来 ⇒ 无法判定）。
"""
from __future__ import annotations

import json
import socket

from app.services.discovery import bridge as bridge_mod
from app.services.discovery.bridge import AgentBrowserBridge, profile_cdp_alive

#: 2026-10-02 现场实测到的两个 launchHash（换树前 / 换树后）
_HASH_BEFORE = 2344821939417719639
_HASH_AFTER = 17708193349526584638

#: 2026-10-03 现场实测到的两个 launchHash —— ⚠️ 这一次**实例其实没换**：
#: 同一守护进程（10308）、同 profile、端口都连得上，只有它变了。
#: 与上面那一对**分开命名**，是为了让"真换了树"与"只是 hash 变了"在用例里不可能混淆。
_HASH_1003_FROM = 1724831907064833001
_HASH_1003_TO = 14778159747551229877
#: 2026-10-03 那次的守护进程 pid（两轮相同 —— 现场就是"pid 没变、树却在"）
_DAEMON_1003 = 10308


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


def _pin_previous(b, tmp_path, runtime) -> None:
    """把"上一轮"的指纹**种死**在状态文件里。

    为什么需要这个帮手：``check_instance_continuity(persist=True)`` **每调用一次就覆盖
    一次**状态文件 ⇒ 连着调用三次其实是**三轮**，不是"一轮内读了三次"。不把"上一轮"
    种死，第二次比较就会退化成"自己跟自己"（结论恒为 ``same``）—— 那种用例是**空断言**，
    而且它会**静默绿**。本文件里 2026-10-03 那两条对照就是这么被咬到第一次的。
    """
    b._session_runtime = lambda: dict(runtime)
    _seed_state(tmp_path, b.instance_fingerprint())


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
    # ⚠️ 不写死条数：判据表以后会变，写死就会"烂了还没信号"（断言改成从结论里读）
    assert second["reasons"][0].startswith("与上一轮完全一致")
    assert "可比硬判据" in second["reasons"][0]
    assert second["uncomparable_items"] == []      # 两侧都齐 ⇒ 没有"无法比较"项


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
    assert res["reasons"][0].startswith("与上一轮完全一致")


# --------------------------------------------------------------- 换了实例的判定


def test_new_instance_requires_relogin_when_profile_has_no_session(tmp_path, monkeypatch):
    """2026-10-02 现场那一幕：实例真被换掉、且新 profile 里没有登录态。

    ⚠️ 这条用例**原来是靠 ``launch_hash`` 单独变化触发的**，名字与 docstring 却写着
    "换了进程树 / 现场那一幕" —— 那是把故障写进了规格（本项目已犯两次）。
    现场（20:29）真正拿到手的是**硬判据**：profile 被换成空临时配置、旧调试端口拒连，
    而 ``daemon_pid`` **没变**。现在按现场输入重写。
    """
    b = _bridge(tmp_path, monkeypatch, _runtime(), session_present=False, cdp_alive=True)
    b.check_instance_continuity()                       # 第一轮：旧实例

    # 20:29 实测形态：守护进程 pid 没变（8436），进程树却被换了
    b._session_runtime = lambda: dict(_runtime(launch_hash=_HASH_AFTER,
                                               daemon_pid=8436))
    b.profile = str(tmp_path / "another-empty-profile")   # 空临时配置
    monkeypatch.setattr(bridge_mod, "profile_cdp_alive", lambda profile, **kw: False)

    res = b.check_instance_continuity()

    assert res["verdict"] == "new-instance"
    assert res["needs_relogin"] is True
    assert res["review_required"] is False
    assert {it["key"] for it in res["changed_items"]} >= {"profile_digest",
                                                          "profile_cdp_alive"}
    assert res["previous"]["daemon_pid"] == res["current"]["daemon_pid"]
    assert res["previous"]["launch_hash"] == _HASH_BEFORE
    assert res["current"]["launch_hash"] == _HASH_AFTER


def test_new_instance_but_profile_still_logged_in_needs_no_relogin(tmp_path, monkeypatch):
    """换了一批进程树、但登录态仍在固定 profile 里 ⇒ **不必重扫**。

    换树与"要重新登录"是两件事，不能混：这条就是在把它们分开。
    ⚠️ 触发它的是一个**硬判据**（守护进程换了 ⇒ 它拥有的那棵 Chrome 树随之终止），
    不再借用 ``launch_hash``。
    """
    b = _bridge(tmp_path, monkeypatch, _runtime(), session_present=True, cdp_alive=True)
    b.check_instance_continuity()

    b._session_runtime = lambda: dict(_runtime(daemon_pid=9999))
    res = b.check_instance_continuity()
    assert res["verdict"] == "new-instance"
    assert res["needs_relogin"] is False
    assert [it["key"] for it in res["changed_items"]] == ["daemon_pid"]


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


def test_half_written_state_file_is_unknown_not_new_instance(tmp_path, monkeypatch):
    """⚠️ **半截写入**的指纹也能解析成对象 ⇒ 必须判 ``unknown``，不许判 ``new-instance``。

    少字段时 ``prev.get(key)`` 全是 ``None``，逐项比下来会**凭空**凑出三条硬判据、
    把结论推到 ``new-instance`` —— 那是拿一个坏文件当"实例被换掉了"的证据。
    docstring 一直把"缺字段"归在 ``unknown``，这条钉住代码与 docstring 一致。
    """
    b = _bridge(tmp_path, monkeypatch, _runtime(), cdp_alive=True)
    _seed_state(tmp_path, {"daemon_pid": _DAEMON_1003})   # 只写了第一行就断了

    res = b.check_instance_continuity()

    assert res["verdict"] == "unknown", res["reasons"]
    assert res["verdict"] != "new-instance"
    assert res["changed_items"] == []          # 不能凭空造出"变化项"
    assert res["needs_relogin"] is False
    assert "缺字段" in res["reasons"][0]
    # 坏文件必须被本轮正确指纹覆盖，否则下一轮还是 unknown
    assert json.loads(_state_path(tmp_path).read_text(encoding="utf-8"))["launch_hash"]


# --------------------------------------------- 判据分层：哪些"变了"才算数
# 这一节全部来自 2026-10-03 实测到的**假阳性**：`launch_hash` 单独变化
# （daemon_pid / profile_digest / profile_cdp_alive / target_host 全一样）
# 被判成了"实例被换掉"，而只读探针证明页面就在业务域。
# 根因：`launch_hash` 是"每次 launch 调用的指纹"，**不是实例 ID**，两个方向都不成立。


def test_only_launch_hash_changed_is_not_new_instance(tmp_path, monkeypatch):
    """⚠️ **反向对照**：只差 ``launch_hash`` ⇒ 不得判 ``new-instance``。

    这条同时钉住三件事，缺一条都算没修好：

    1. 结论退到 ``suspect-change``（有信号、但不足以定论）；
    2. **事实不许被吞掉** —— ``changed_items`` 里必须带着"哪一项变了"；
    3. 不许顺手说"要重新登录"（没证实换实例，说了就是又一次过度归因）。
    """
    b = _bridge(tmp_path, monkeypatch,
                _runtime(launch_hash=_HASH_1003_FROM, daemon_pid=_DAEMON_1003),
                cdp_alive=True)
    b.check_instance_continuity()

    b._session_runtime = lambda: dict(
        _runtime(launch_hash=_HASH_1003_TO, daemon_pid=_DAEMON_1003))
    res = b.check_instance_continuity()

    # 前提：确实**只有** launch_hash 一项不同 —— 否则这条就是空断言
    assert res["previous"]["daemon_pid"] == res["current"]["daemon_pid"] == _DAEMON_1003
    assert res["previous"]["profile_digest"] == res["current"]["profile_digest"]
    assert res["previous"]["profile_cdp_alive"] is True
    assert res["current"]["profile_cdp_alive"] is True

    assert res["verdict"] == "suspect-change", res["reasons"]
    assert res["review_required"] is True
    assert res["needs_relogin"] is False
    assert [it["key"] for it in res["changed_items"]] == ["launch_hash"]
    assert res["changed_items"][0]["weight"] == "soft"
    assert any("launch_hash" in r for r in res["reasons"]), res["reasons"]


def test_suspect_escalates_to_new_instance_once_a_hard_item_joins(tmp_path, monkeypatch):
    """**正向对照**：只要再加一条**硬判据**（端口由可连转拒连）⇒ 立刻升级成 new-instance。

    没有这条，"把 launch_hash 降级"就可能被读成"守卫被削平了"。它证明分级不是放水，
    而是**把定论的门槛钉在可证伪的判据上**。
    """
    b = _bridge(tmp_path, monkeypatch, _runtime(), cdp_alive=True)

    # ① 只有 soft 判据变化 ⇒ 不足以定论
    _pin_previous(b, tmp_path, _runtime(launch_hash=_HASH_1003_FROM))
    b._session_runtime = lambda: dict(_runtime(launch_hash=_HASH_1003_TO))
    assert b.check_instance_continuity()["verdict"] == "suspect-change"

    # ② 同样只差 launch_hash，但**额外**让端口由可连转拒连（一条硬判据）⇒ 必须升级
    _pin_previous(b, tmp_path, _runtime(launch_hash=_HASH_1003_FROM))
    monkeypatch.setattr(bridge_mod, "profile_cdp_alive", lambda profile, **kw: False)
    b._session_runtime = lambda: dict(_runtime(launch_hash=_HASH_1003_TO))
    res = b.check_instance_continuity()

    assert res["verdict"] == "new-instance"
    assert res["review_required"] is False
    assert {it["key"] for it in res["changed_items"]} == {"launch_hash",
                                                          "profile_cdp_alive"}
    assert [it["weight"] for it in res["changed_items"]] == ["soft", "hard"]


def test_injection_flat_weighting_reproduces_the_false_positive(tmp_path, monkeypatch):
    """**故障注入**：把判据表改回**平权**（launch_hash 也算 hard）⇒ 假阳性必须复现。

    这是"改好了"的证明方式：光说新判词更对没有用，要能让**旧判法在同一组输入上真的红**。

    它还有一个副作用：反向锁住 ``_CONTINUITY_CHECKS`` 的权重**确实被生产代码读到**。
    若哪天代码改成硬编码、不再读这张表，本用例的对照 B 就不再复现 ⇒ **这条会自己红**，
    不会静默失效。
    """
    b = _bridge(tmp_path, monkeypatch, _runtime(), cdp_alive=True)
    keys = ("launch_hash", "profile_digest", "daemon_pid", "profile_cdp_alive")

    # 对照 A：当前（分层后）⇒ 不足以定论
    _pin_previous(b, tmp_path, _runtime(launch_hash=_HASH_1003_FROM))
    b._session_runtime = lambda: dict(_runtime(launch_hash=_HASH_1003_TO))
    control_a = b.check_instance_continuity()
    assert control_a["verdict"] == "suspect-change", control_a["reasons"]

    # 对照 B：**同一组输入**，只把判据表注入回旧语义（平权）⇒ 必须复现假阳性
    _pin_previous(b, tmp_path, _runtime(launch_hash=_HASH_1003_FROM))
    monkeypatch.setattr(bridge_mod, "_CONTINUITY_CHECKS", (
        ("launch_hash", "hard", "launch_hash 变了（浏览器换了一棵进程树）"),
        ("profile_digest", "hard", "profile 换了（登录态可能没被加载）"),
        ("daemon_pid", "hard", "守护进程换了"),
    ))
    b._session_runtime = lambda: dict(_runtime(launch_hash=_HASH_1003_TO))
    control_b = b.check_instance_continuity()

    assert control_b["verdict"] == "new-instance", control_b["reasons"]
    assert control_b["changed_items"][0]["weight"] == "hard"
    # 两组对照的**输入**必须逐字段相同（`at` 每次都变，故排除）——
    # 否则"结论不同"就可能来自输入不同，而不是来自被注入的判据表。
    for side in ("previous", "current"):
        assert {k: control_a[side][k] for k in keys} == \
               {k: control_b[side][k] for k in keys}, side


def test_first_seen_carries_no_fabricated_facts(tmp_path, monkeypatch):
    """没有可比对象时，``changed_items`` 必须为空 —— 不许凭空造出"变化项"。"""
    b = _bridge(tmp_path, monkeypatch, _runtime(), cdp_alive=True)
    res = b.check_instance_continuity()
    assert res["verdict"] == "first-seen"
    assert res["changed_items"] == []
    assert res["review_required"] is False


# ------------------------------- 三态：取不到值 ≠ 变了（2026-10-03 真实环境实测）
# 真实现场：实例**活着**（守护进程 10308 存活、`chrome.exe` 14 个进程、端口 61777 可连、
# profile 摘要与 target 主机全同），判定却是 `suspect-change` —— 唯一差异是
# `launch_hash: 14778159747551229877 → None`。而 `None` 的成因是**本进程没有 launch 过**
# （`launch_hash` 来自 batch 结果），与浏览器本身毫无关系。


def test_read_only_audit_does_not_treat_missing_launch_hash_as_change(tmp_path, monkeypatch):
    """⚠️ 只读审计形态：本轮 ``launch_hash`` 取不到 ⇒ **不得**折算成"变了"。

    这是"恒真信号"的负对照：若把 ``None`` 当变化，**每一次只读审计都会报变化**
    ⇒ ``suspect-change`` 变成恒真，而恒真的判据只会训练人忽略红色。
    同时证明事实**不许被吞掉**：它必须出现在 ``uncomparable_items`` 里。
    """
    b = _bridge(tmp_path, monkeypatch, _runtime(), cdp_alive=True)
    # 上一轮：有 launch_hash（那一轮真的 launch 过）
    _pin_previous(b, tmp_path, _runtime(launch_hash=_HASH_1003_FROM))
    # 本轮：**没有 launch**（只读审计）⇒ launch_hash 取不到
    b._session_runtime = lambda: dict(_runtime(launch_hash=None))

    res = b.check_instance_continuity()

    # 前提：确实只有 launch_hash 取不到，别的都一致
    assert res["current"]["launch_hash"] is None
    assert res["current"]["daemon_pid"] == res["previous"]["daemon_pid"]
    assert res["current"]["profile_digest"] == res["previous"]["profile_digest"]
    assert res["current"]["profile_cdp_alive"] is True

    assert res["verdict"] == "same", res["reasons"]
    assert res["changed_items"] == []
    assert [it["key"] for it in res["uncomparable_items"]] == ["launch_hash"]
    assert res["review_required"] is False


def test_same_requires_every_hard_criterion_to_be_compared(tmp_path, monkeypatch):
    """``same`` 要求**所有** hard 判据都真比过 —— 少一条 ⇒ ``unknown``。

    为什么不能"比过一条就算一致"：单条硬判据**单独成立也不够**。2026-10-02 20:29
    实测过 `daemon_pid` **没变**而进程树被换 ⇒ "`daemon_pid` 相同"代表不了"还是同一个"。

    ⚠️ 本条是被**注入对照 D** 逼出来的：原先写成"≥1 条硬判据可比"，于是
    "只有 `daemon_pid` 可比、另两条取不到"的输入给出了 ``same`` —— 门槛是我拍的、太松。
    """
    # ① 三条 hard 全取不到 ⇒ unknown
    b = _bridge(tmp_path, monkeypatch, _runtime(), cdp_alive=True)
    # 唯一能比的是 launch_hash，且**与当前一致**（否则它自己就构成一个 soft 变化）
    _seed_state(tmp_path, {"daemon_pid": None, "launch_hash": _HASH_BEFORE,
                           "profile_digest": None, "profile_cdp_alive": None})
    r1 = b.check_instance_continuity()
    assert r1["verdict"] == "unknown", r1["reasons"]
    assert r1["changed_items"] == []          # 不许把"没法比"折算成变化
    assert {it["key"] for it in r1["uncomparable_items"]} == {
        "daemon_pid", "profile_digest", "profile_cdp_alive"}

    # ② **只有** daemon_pid 可比且相同（另两条 hard 取不到）⇒ 仍然是 unknown
    b2 = _bridge(tmp_path, monkeypatch, _runtime(), cdp_alive=True)
    _seed_state(tmp_path, {"daemon_pid": 8436, "launch_hash": _HASH_BEFORE,
                           "profile_digest": None, "profile_cdp_alive": None})
    r2 = b2.check_instance_continuity()
    assert r2["verdict"] == "unknown", r2["reasons"]
    assert [it["key"] for it in r2["uncomparable_items"]] == [
        "profile_digest", "profile_cdp_alive"]
    assert any("没能比过" in r for r in r2["reasons"]), r2["reasons"]


def test_needs_relogin_is_three_state(tmp_path, monkeypatch):
    """``needs_relogin`` 三态：**登录态读不出来**时是 ``None``，不折算成 ``True``。

    原来写的是 ``is not True`` ⇒ 把"读不出来"（``None``）当成了"没有登录态"：
    既从**未知**里挑了一种，又与 ``profile_has_douyin_session()`` 自己的文档
    （"``None`` 一律按'有'处理"）**正好相反** —— 同一字段两处相反的 ``None`` 约定。
    """
    def _case(session_present):
        br = _bridge(tmp_path, monkeypatch, _runtime(),
                     session_present=session_present, cdp_alive=True)
        _pin_previous(br, tmp_path, _runtime())
        br._session_runtime = lambda: dict(_runtime(daemon_pid=9999))
        return br.check_instance_continuity()

    # ① 实例已换 + 登录态**确认为无** ⇒ True
    r1 = _case(False)
    assert r1["verdict"] == "new-instance"
    assert r1["needs_relogin"] is True
    assert "确认为无" in r1["needs_relogin_why"]

    # ② 实例已换 + 登录态**确认存在** ⇒ False（换树与"要重扫"是两件事）
    r2 = _case(True)
    assert r2["verdict"] == "new-instance"
    assert r2["needs_relogin"] is False
    assert "不必重扫" in r2["needs_relogin_why"]

    # ③ 实例已换 + 登录态**读不出来** ⇒ None（无法判定），理由必须写出来
    r3 = _case(None)
    assert r3["verdict"] == "new-instance"
    assert r3["needs_relogin"] is None, "读不出来不许折算成 True/False"
    assert "无法判定" in r3["needs_relogin_why"]
