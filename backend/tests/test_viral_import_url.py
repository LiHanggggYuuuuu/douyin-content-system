"""P5 批次 10（真实抖音下载通路）：取数路线与**判据的区分力**。

背景（2026-10-03 实测，物证见 `工程升级/p5/evidence/_poc_dl/`）：
  * 旧后备取 `document.querySelector('video').src` → 抖音网页播放器走 **MSE**，
    `src` 为空串、`currentSrc` 是 `blob:` ⇒ curl 无对象可取（**该前提已被证伪**）；
  * Python 侧直连 `/aweme/v1/web/aweme/detail/` → HTTP 403（uifid 门禁，毫秒级被 WAF 拒）；
  * ✅ 改在**页面上下文**里 fetch 该接口（cookie/uifid 由页面会话自带）→ 取
    `aweme_detail.video.play_addr.url_list` → 实测拿到 h264 1080x1920、150.97s 真视频。

⚠️ 本文件最要紧的不是"能下到"，而是**判据有没有牙**：
   旧判据是"文件 > 10KB"，实测把一张 **11KB 的 JPEG 头像**判成了"下载成功"
   （假 PASS；物证隔离为 `NOT_A_VIDEO_L2pp_*.bin`）。
   ⇒ 判据换成"ffprobe 必须有 video 流且时长 > 5s"，并用**注入**证明它确实会红。
   ——"200 / 有文件 / 够大"都不等于"拿到视频"。

不打桩的部分：`_verify_video_file` 与下载落地后的登记，都走**本机真 ffprobe**。
只有"网络边界"（curl 取字节）与"浏览器边界"（agent-browser 子进程）才打桩。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import config
from app.api import viral as viral_api
from app.main import app
from app.models import ViralVideo

from p22_fixtures import _ensure_schema, db_session  # noqa: F401  pytest 夹具需在本命名空间


# ------------------------------------------------------------------ 夹具
@pytest.fixture(autouse=True)
def clean_viral():
    from app.database import engine
    config.VIRAL_DIR.mkdir(parents=True, exist_ok=True)

    def wipe():
        with engine.begin() as conn:
            conn.exec_driver_sql('DELETE FROM "viral_videos"')
        for item in config.VIRAL_DIR.glob("*"):
            if item.is_file():
                item.unlink()

    wipe()
    yield
    wipe()


def _make_clip(dest: Path, seconds: float) -> Path:
    """本机 ffmpeg 造一条**真视频**（不打桩）。"""
    subprocess.run(
        [config.FFMPEG_BIN, "-y", "-loglevel", "error",
         "-f", "lavfi", "-i", f"testsrc2=s=128x128:d={seconds}:r=15",
         "-pix_fmt", "yuv420p", str(dest)],
        check=True, capture_output=True, timeout=120,
    )
    return dest


def _make_fake_media(dest: Path, size: int = 20_000) -> Path:
    """造一个**够大但不是视频**的文件（旧判据会放它过去）。"""
    dest.write_bytes(b"\xff\xd8\xff\xe0" + bytes(range(256)) * (size // 256))
    return dest


# ------------------------------------------------- 1. 判据的区分力（核心）
def test_gate_rejects_large_non_video(tmp_path):
    """★ 回归守卫：体积够大的 JPEG 必须被拒 —— 这正是旧判据漏掉的那一类。

    ⚠️ 实测到的第二个坑：ffprobe 会把**单帧图片**也报成 `codec_type=video`
    （只是 `duration=0`）⇒ 单靠"有 video 流"判不出来，必须同时卡时长。
    所以这里不锁死具体措辞，只要求"被拒"，理由落在两坑之一。
    """
    fake = _make_fake_media(tmp_path / "avatar.mp4", size=20_000)
    assert fake.stat().st_size > 10_000           # 旧判据"<=10KB 拒绝"会放它过去
    ok, why = viral_api._verify_video_file(fake)
    assert ok is False
    assert ("不是视频" in why) or ("时长异常" in why), why


def test_gate_accepts_real_clip(tmp_path):
    clip = _make_clip(tmp_path / "real.mp4", 6)
    ok, why = viral_api._verify_video_file(clip)
    assert ok is True, why


def test_gate_rejects_too_short_clip(tmp_path):
    clip = _make_clip(tmp_path / "short.mp4", 1)
    ok, why = viral_api._verify_video_file(clip)
    assert ok is False
    assert "时长异常" in why


# ------------------------------------------------- 2. 页面取值路线的行为
class _FakeRun:
    """把 `subprocess.run` 换成可编程的假实现，只覆盖**进程边界**。

    ⚠️ 必须尊重真实的 ``stdout=``/``stderr=`` 入参：生产代码已改为**文件重定向**
    （不再用 ``capture_output=True``，原因见 ``_run_captured`` 的文档）。
    假实现若不往传入的文件句柄里写，读回的就是空串 —— 测试会红，
    但红的原因是"假实现没跟上契约"，不是产品行为。
    """

    def __init__(self, outputs: dict[str, str]):
        self.outputs = outputs
        self.calls: list[list[str]] = []
        self.kwargs: list[dict] = []

    def __call__(self, cmd, *a, **kw):
        self.calls.append(list(cmd))
        self.kwargs.append(dict(kw))
        joined = " ".join(str(x) for x in cmd)
        out = ""
        for key, val in self.outputs.items():
            if key in joined:
                out = val
                break
        for name, payload in (("stdout", out), ("stderr", "")):
            fh = kw.get(name)
            if hasattr(fh, "write"):
                fh.write(payload.encode("utf-8"))
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

    @property
    def eval_cmds(self):
        return [c for c in self.calls if "eval" in c]

    @property
    def close_cmds(self):
        return [c for c in self.calls if c and c[-1] == "close"]


def test_page_route_parses_play_addr(monkeypatch):
    payload = {"ready": True, "desc": "测评", "urls": ["https://v11-weba.douyinvod.com/a.mp4"]}
    fake = _FakeRun({"eval": json.dumps(json.dumps(payload))})
    monkeypatch.setattr(viral_api.subprocess, "run", fake)

    urls, note = viral_api._resolve_play_addr_via_page("https://www.douyin.com/video/123")
    assert urls == ["https://v11-weba.douyinvod.com/a.mp4"]
    assert "ok" in note


def test_page_route_always_scopes_session_and_never_close_all(monkeypatch):
    """★ 会话纪律：每条命令都要带 `--session`，close 绝不许 `--all`。"""
    payload = {"ready": True, "urls": ["https://x.invalid/a.mp4"]}
    fake = _FakeRun({"eval": json.dumps(json.dumps(payload))})
    monkeypatch.setattr(viral_api.subprocess, "run", fake)

    viral_api._resolve_play_addr_via_page("https://www.douyin.com/video/123")

    assert fake.calls, "必须真的起过命令"
    for c in fake.calls:
        assert "--session" in c and viral_api._VIRAL_SESSION in c
    assert fake.close_cmds, "必须显式关窗"
    for c in fake.close_cmds:
        assert "--all" not in c
    assert len(fake.eval_cmds) == 2, "两段式：发出 + 读回"


def test_page_route_without_browser_reports_missing(monkeypatch):
    monkeypatch.setattr(viral_api.config, "AGENT_BROWSER_JS", "")
    urls, note = viral_api._resolve_play_addr_via_page("https://www.douyin.com/video/123")
    assert urls == []
    assert "未找到" in note


# --------------------------- 2b. ★ 子进程收集方式：timeout 到底挡不挡得住（2026-10-04 新增）
#
# 背景：2026-10-03 的 E2E 停在 POST 之后**不再前进**，而这条路径上每一步都写了
# `timeout=120`。根因是 agent-browser 的**守护进程继承了 stdout 写端**，而 CPython 的
# `subprocess.run` 在超时后会**再调一次 `communicate()` 去收尸** ——
# **那一次调用没有超时保护**，管道被占着就永久阻塞。`timeout=` 形同虚设。
# 修法：把 stdout/stderr 重定向到**文件**，父进程就只等直接子进程。

_HELPER_SRC = """
import subprocess, sys
# 起一个"孙子进程"并让它继承本进程的 stdout/stderr —— 精确模拟
# agent-browser 守护进程的形态（它 detached，但继承了客户端的 stdout）。
subprocess.Popen([sys.executable, "-c", "import time; time.sleep(%(hold)s)"])
print("direct-child-done", flush=True)
"""


def _run_helper(tmp_path: Path, hold: float) -> Path:
    p = tmp_path / "helper.py"
    p.write_text(_HELPER_SRC % {"hold": hold}, encoding="utf-8")
    return p


def test_piped_capture_timeout_does_not_bound_wall_clock(tmp_path):
    """★ 先证明**缺陷真实存在**：管道 + timeout 挡不住"孙子进程占着写端"。

    这是一个**合成复现**（孙子进程会在 ``hold`` 秒后自己退出，所以这里是"跑满 hold"
    而不是"永久"）。真实的守护进程不退出 ⇒ 真实后果是**永久挂死**，
    物证在 `p5/evidence/_poc_dl/dl_poc/logs/prove_timeout_hang.json`。

    没有这一条，下面那条"改成文件重定向后有界"就没有对照 ——
    无法区分"我的修法起作用了"与"这个场景本来就不会挂"。
    """
    import time

    helper = _run_helper(tmp_path, hold=3)
    t0 = time.time()
    with pytest.raises(subprocess.TimeoutExpired):
        subprocess.run([sys.executable, str(helper)],
                       capture_output=True, text=True, timeout=0.5)
    wall = time.time() - t0
    assert wall > 1.5, (
        f"预期 timeout=0.5s 挡不住（实测 {wall:.2f}s）；"
        "若这里变绿说明复现失效，需要重新确认 `_run_captured` 的必要性")


def test_run_captured_is_bounded_when_grandchild_holds_pipe(tmp_path):
    """★ 修法有界：**同一场景**下 `_run_captured` 只等直接子进程，立刻返回。"""
    import time

    helper = _run_helper(tmp_path, hold=3)
    t0 = time.time()
    rc, text, why = viral_api._run_captured(
        [sys.executable, str(helper)], timeout=10, env=dict(os.environ), tag="t_bounded")
    wall = time.time() - t0

    assert wall < 1.5, f"被孙子进程拖住了：{wall:.2f}s"
    assert rc == 0, why
    assert "direct-child-done" in text, f"没读回子进程输出：{text!r}"
    assert why == "ok"


def test_run_captured_reports_timeout_instead_of_hanging(monkeypatch):
    """超时必须是**有界的返回值**，不是异常、更不是挂死。"""
    def boom(cmd, *a, **kw):
        raise subprocess.TimeoutExpired(cmd, kw.get("timeout"))

    monkeypatch.setattr(viral_api.subprocess, "run", boom)
    rc, text, why = viral_api._run_captured(
        ["node", "x"], timeout=7, env={}, tag="t_timeout")
    assert rc is None and text == ""
    assert "超时" in why and "7" in why


def test_browser_commands_never_capture_through_pipes():
    """★ 源码级守卫：agent-browser 那条路上不许再出现管道式收集。

    行为级证明在上面两条；这一条是**防回归的锚**——防止日后有人图省事
    把 `_run_captured` 换回 `capture_output=True`（那会重新引入同一个永久挂死，
    而它在合成复现里只是"慢"，很容易被当成抖动放过去）。

    ⚠️ 必须用 **AST 判代码**，不能拿源码文本做子串匹配：
    第一版就是这么写的，结果被 `_run_captured` **自己的 docstring**
    （里面为了说明来由写着 ``capture_output=True``）判红 ——
    **注释里的字同样是断言的对象**，一不小心就会测到自己的说明文字。
    """
    import ast
    import inspect
    import textwrap

    def calls_to_run(fn) -> list[ast.Call]:
        tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
        out = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                    and node.func.attr == "run" \
                    and isinstance(node.func.value, ast.Name) \
                    and node.func.value.id == "subprocess":
                out.append(node)
        return out

    body_calls = calls_to_run(viral_api._resolve_play_addr_via_page)
    assert body_calls == [], (
        "页面取值路线必须经 `_run_captured`，不得直接调 subprocess.run"
        f"（发现 {len(body_calls)} 处）")

    helper_calls = calls_to_run(viral_api._run_captured)
    assert len(helper_calls) == 1, "`_run_captured` 应当只有一处 subprocess.run"
    kw_names = {k.arg for k in helper_calls[0].keywords}
    assert "capture_output" not in kw_names, (
        "`_run_captured` 不许用管道式收集（守护进程占住写端 ⇒ timeout 失效 ⇒ 永久挂死）")
    assert {"stdout", "stderr"} <= kw_names, "必须把 stdout/stderr 重定向到文件"


# ------------------------------------------------- 3. 接线级：走真实路由
@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def _stub_network(monkeypatch, tmp_path, *, as_video: bool):
    """把工具通道判失败、页面通道给一条假直链，curl 边界落到本机文件。"""
    monkeypatch.setattr(viral_api, "_download_via_tool", lambda url: (None, "工具未启动"))
    monkeypatch.setattr(
        viral_api, "_resolve_play_addr_via_page",
        lambda url: (["https://v11-weba.douyinvod.com/demo.mp4"], "ok（1 条候选）"))

    if as_video:
        src = _make_clip(tmp_path / "src.mp4", 6)
    else:
        src = _make_fake_media(tmp_path / "src.bin", size=20_000)

    real_run = subprocess.run

    def fake_run(cmd, *a, **kw):
        if cmd and cmd[0] == "curl":
            out = cmd[cmd.index("-o") + 1]
            Path(out).write_bytes(src.read_bytes())
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return real_run(cmd, *a, **kw)

    monkeypatch.setattr(viral_api.subprocess, "run", fake_run)


def test_import_url_registers_real_video(client, db_session, tmp_path, monkeypatch):
    _stub_network(monkeypatch, tmp_path, as_video=True)

    resp = client.post("/api/viral/import-url",
                       json={"url": "https://www.douyin.com/video/7669743042136322033"})

    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["duration"] == pytest.approx(6, abs=1.5)
    assert Path(data["id"] and db_session.get(ViralVideo, data["id"]).local_path).exists()
    assert db_session.query(ViralVideo).count() == 1


def test_import_url_rejects_non_video_download(client, db_session, tmp_path, monkeypatch):
    """★ 注入：把"下载到的字节"换成非视频 ⇒ 必须 502 且**不落库、不留文件**。

    这条就是"判据有牙"的证明：没有 `_verify_video_file` 这道闸，
    20KB 的 JPEG 会一路过到 `_register_viral`（旧判据下确实会）。
    """
    _stub_network(monkeypatch, tmp_path, as_video=False)

    resp = client.post("/api/viral/import-url",
                       json={"url": "https://www.douyin.com/video/7669743042136322033"})

    assert resp.status_code == 502, resp.text
    assert db_session.query(ViralVideo).count() == 0
    assert list(config.VIRAL_DIR.glob("*.mp4")) == []


def test_import_url_reports_unresolvable(client, monkeypatch, tmp_path):
    monkeypatch.setattr(viral_api, "_download_via_tool", lambda url: (None, "工具未启动"))
    monkeypatch.setattr(viral_api, "_resolve_play_addr_via_page",
                        lambda url: ([], "页面内未取到 play_addr（keys=[]）"))

    resp = client.post("/api/viral/import-url",
                       json={"url": "https://www.douyin.com/video/7669743042136322033"})

    assert resp.status_code == 422
    assert "未解析到视频地址" in resp.json()["detail"]
