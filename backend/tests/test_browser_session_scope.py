"""结构性守卫：**任何** agent-browser 关窗都必须圈在它自己的会话里。

为什么需要一条"扫源码"的守卫（2026-10-01 事故）
------------------------------------------------
业主反馈："我手动打开抖音会自动给我关上。"

根因不是某次手误，而是**范围不由代码决定**：``viral.py`` 里备援解析的
``close`` 没有带 ``--session``，于是它关的是 agent-browser 的**默认会话** ——
到底关掉哪个浏览器，取决于"此刻还有谁在用默认会话"。而 agent-browser 的
守护进程**拥有**它启动的 Chrome 进程树，守护进程退出会连窗口一起终止
（官方文档 core:428 / core:1456），所以这句 close 会带走业主正在该窗口里
进行的登录/人机验证。

"我记得别这么写"防不住这件事（同一类教训在本工程已重复出现），所以把它变成
**会在 CI 里红掉的断言**：扫描 ``app/`` 下所有 ``subprocess.run/Popen``，
只要 argv 里出现 ``"close"`` 就必须同时出现 ``--session``（或一个名字里含
session 的星号展开变量）。

刻意**不**覆盖的两处（否则守卫会变成误报机器）：
- ``bridge.py`` 的 ``batch.append(["close"])``：它不是独立进程调用，而是**批次里
  的一条命令**，会话由 ``_argv()`` 统一带上 ``--session``；这里只扫直接调用
  子进程的地方，所以天然不覆盖它（另有 ``test_launch_argv_*`` 钉住 argv）。
- 非字面量 argv（如 ``subprocess.run(argv, ...)``）：无法静态判断，跳过而不是
  假装检查过 —— 守卫宁可少说话，也不要给出"检查过"的错觉。
"""

from __future__ import annotations

import ast
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "app"

_SUBPROCESS_FUNCS = {"run", "Popen", "check_output", "call", "check_call"}


def _unscoped_close_offenders(source: str, filename: str = "<src>") -> list[str]:
    """在给定源码里找"关窗但没限定会话"的子进程调用。"""
    offenders: list[str] = []
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        func = node.func
        # 形如 subprocess.run(...) / sp.Popen(...)
        if not (isinstance(func, ast.Attribute) and func.attr in _SUBPROCESS_FUNCS):
            continue
        argv = node.args[0]
        if not isinstance(argv, (ast.List, ast.Tuple)):
            continue  # 动态 argv：静态判断不了，跳过（不假装检查过）
        literals = [e.value for e in argv.elts
                    if isinstance(e, ast.Constant) and isinstance(e.value, str)]
        if "close" not in literals:
            continue
        if "--session" in literals:
            continue
        starred = [e.value for e in argv.elts if isinstance(e, ast.Starred)]
        if any(isinstance(v, ast.Name) and "session" in v.id.lower()
               for v in starred):
            continue
        offenders.append(f"{filename}:{node.lineno}")
    return offenders


def test_guard_detects_the_original_defect():
    """反向锚点：守卫必须能抓住**修复前**那句裸 close。

    不做这一步，守卫"全绿"分不清是"代码干净"还是"守卫本身不工作"。
    """
    buggy = (
        "import subprocess\n"
        "def f(node, abjs, url, env):\n"
        "    subprocess.run([node, abjs, 'open', url], timeout=5, env=env)\n"
        "    subprocess.run([node, abjs, 'close'], timeout=5, env=env)\n"
    )
    assert _unscoped_close_offenders(buggy) == ["<src>:4"], (
        "守卫没能标出裸 close ⇒ 它根本保护不了任何东西")

    fixed = buggy.replace(
        "'close'", "'--session', S, 'close'")
    assert _unscoped_close_offenders(fixed) == []


def test_every_agent_browser_close_is_scoped_to_its_own_session():
    """后端里所有 agent-browser 关窗都必须带 ``--session``。"""
    assert APP.is_dir(), APP
    offenders: list[str] = []
    for path in sorted(APP.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        offenders += _unscoped_close_offenders(
            text, path.relative_to(APP).as_posix())
    assert not offenders, (
        "以下位置用无 --session 的 close 关浏览器 —— 范围不由代码决定，"
        f"会关掉业主正在用的窗口：{offenders}")
