# -*- coding: utf-8 -*-
"""依赖声明守卫：源码用到的第三方包，必须和两个 requirements 文件严格对应。

背景（2026-10-26）
------------------
`backend/requirements.txt` 原来只有 10 行，而 `app/` + `alembic/` 实际 import 了
13 个第三方包。缺的 5 个里有两个（alembic、pymediainfo）是**模块级 import**，
意味着照旧文件装完，`import app.main` 直接 ImportError —— 服务根本起不来。

更麻烦的是这件事在仓库里完全查不到：这台机器能跑，是因为历史上谁手动装过，
不是文件保证的。换机器、换解释器、重建虚拟环境，全部会踩。

四条断言钉的是「声明 ⇄ 实现」双向一致，加一条分层的：

1. 两个声明文件都在；
2. **源码 import 了的第三方 → 必须被声明**（防「又加了个依赖没写下来」）；
3. **声明的包 → 要么源码真用到，要么在白名单里写明为什么搜不到**
   （防「声明了没用的东西」或拼错包名）；
4. **模块级 import 的包 → 必须在 requirements.txt，不许躲进 optional**
   （防「把启动必需项当可选装」，那样报错点会离真因很远）。

第 4 条是这份守卫里最值钱的一条：它把「必需 / 可选」的分界交给代码判，
而不是交给写注释的人的记忆。
"""
from __future__ import annotations

import ast
import os
import sys
import unittest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REQ = os.path.join(BASE, "requirements.txt")
REQ_OPT = os.path.join(BASE, "requirements-optional.txt")

#: 参与扫描的源码根（相对 BASE）。`tools/` 是独立的 sidecar，自带依赖，不在此列。
SCAN_ROOTS = ("app", "alembic")
#: BASE 下额外要扫的顶层 .py（run.py 里 import uvicorn）
SCAN_TOP_LEVEL = ("run.py",)

#: import 名 ≠ PyPI 包名的情况，必须显式映射，否则守卫会误报
IMPORT_TO_PYPI = {
    "cv2": "opencv-python-headless",
    "dotenv": "python-dotenv",
    "faster_whisper": "faster-whisper",
}

#: 源码里搜不到 import、但运行时确实需要的「框架隐式依赖」。
#: 值 = (是否必装, 为什么 AST 扫不到 / 缺了什么后果)。写不出理由的就不该在这里。
#: 标记为必装的，断言 4 会额外核对它确实写在 requirements.txt 而不是 optional。
FRAMEWORK_IMPLICIT = {
    "psycopg": (True,
        "DATABASE_URL 是 postgresql+psycopg://，SQLAlchemy 按 URL scheme 动态导入驱动，"
        "源码里没有 import psycopg；缺它 create_engine 即抛 No module named 'psycopg'"),
    "python-multipart": (True,
        "FastAPI 的 UploadFile / File / Form（app/api/assets.py）由 starlette "
        "内部 import，源码里没有 import multipart；缺它 FastAPI 启动即报错"),
    "aiofiles": (False,
        "starlette 文件响应的异步读写加速。⚠️ 2026-10-26 未在本仓找到使用点，"
        "保留待评估；若要清理，先确认没有 FileResponse/StaticFiles 依赖它"),
    "pydantic-settings": (False,
        "⚠️ app/config.py 实测是纯 os.environ 读法，未继承 BaseSettings。"
        "保留待评估；注意 pydantic 本身是直接依赖，已单独声明"),
}


def declared(path: str) -> set[str]:
    """解析一个 requirements 文件里的包名（小写，去掉版本与 extra）。"""
    names: set[str] = set()
    if not os.path.isfile(path):
        return names
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.split("#", 1)[0].strip()
            if not line or line.startswith("-"):
                continue
            for sep in ("==", ">=", "<=", "~=", "!=", ">", "<", "[", ";"):
                line = line.split(sep, 1)[0]
            line = line.strip()
            if line:
                names.add(line.lower())
    return names


def _py_files() -> list[str]:
    files: list[str] = []
    for root_name in SCAN_ROOTS:
        root_dir = os.path.join(BASE, root_name)
        if not os.path.isdir(root_dir):
            continue
        for root, dirs, names in os.walk(root_dir):
            dirs[:] = [d for d in dirs if d != "__pycache__"]
            files.extend(os.path.join(root, n) for n in names if n.endswith(".py"))
    for name in SCAN_TOP_LEVEL:
        p = os.path.join(BASE, name)
        if os.path.isfile(p):
            files.append(p)
    return files


def _local_names() -> set[str]:
    """项目自己的模块名，避免把内部包误判成第三方。

    ``alembic`` 这里有坑：BASE 下真有一个 ``alembic/`` 目录（迁移脚本），
    但它同时是第三方包名。如果按「目录名即本地模块」判，`from alembic import
    command` 会被当成内部导入而漏掉 —— 这恰好就是本轮要抓的那条。
    所以目录名只从 ``app/`` 下取，迁移目录本身不进本地集合。
    """
    names = {os.path.basename(p)[:-3] for p in _py_files()}
    # 只放包根与迁移子目录，**绝不放 "alembic"**：它是真第三方包名，
    # 放进本地集合会让 `from alembic import command` 被当成内部导入漏掉
    # （本守卫第一版就栽在这里，被打包后的断言 3 抓了出来）。
    names |= {"app", "versions"}
    app_dir = os.path.join(BASE, "app")
    if os.path.isdir(app_dir):
        names |= {d for d in os.listdir(app_dir)
                  if os.path.isdir(os.path.join(app_dir, d))}
    return names


def imported() -> dict[str, tuple[str, bool]]:
    """import 名 → (首次出现位置, 是否存在模块级导入)。

    「模块级」= 在任何函数体之外（含模块级 if/try/with 内部），
    因为那些代码在 `import` 该模块时就会执行。
    函数体内的延迟导入不算 —— 那是「用到才崩」。
    """
    std = set(sys.stdlib_module_names)
    local = _local_names()
    found: dict[str, tuple[str, bool]] = {}

    class Visitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self.module_level = True

        def visit_FunctionDef(self, node):        # noqa: N802
            outer, self.module_level = self.module_level, False
            self.generic_visit(node)
            self.module_level = outer

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_Lambda(self, node):             # noqa: N802
            outer, self.module_level = self.module_level, False
            self.generic_visit(node)
            self.module_level = outer

        def visit_Import(self, node):             # noqa: N802
            for alias in node.names:
                _record(alias.name.split(".")[0], self.module_level)

        def visit_ImportFrom(self, node):         # noqa: N802
            if node.level == 0 and node.module:
                _record(node.module.split(".")[0], self.module_level)

    def _record(mod: str, module_level: bool) -> None:
        if mod in std or mod in local:
            return
        prev = found.get(mod)
        if prev is None:
            found[mod] = (rel, module_level)
        elif module_level and not prev[1]:
            found[mod] = (prev[0], True)

    for path in _py_files():
        rel = os.path.relpath(path, BASE)
        try:
            with open(path, encoding="utf-8") as fh:
                tree = ast.parse(fh.read())
        except (OSError, SyntaxError, UnicodeDecodeError):
            continue
        Visitor().visit(tree)
    return found


def pypi_name(module: str) -> str:
    return IMPORT_TO_PYPI.get(module, module).lower()


class DeclaredDependencies(unittest.TestCase):
    def test_两个声明文件都在(self):
        self.assertTrue(os.path.isfile(REQ), "缺少 requirements.txt")
        self.assertTrue(os.path.isfile(REQ_OPT), "缺少 requirements-optional.txt")

    def test_源码用到的第三方都声明了(self):
        used = imported()
        self.assertTrue(used, "一个第三方 import 都没扫到，守卫本身可能失效")
        all_declared = declared(REQ) | declared(REQ_OPT)
        missing = {m: where for m, (where, _lvl) in used.items()
                   if pypi_name(m) not in all_declared}
        self.assertEqual(missing, {}, f"这些第三方被 import 但没声明：{missing}")

    def test_声明的包确实被用到或已说明原因(self):
        used = {pypi_name(m) for m in imported()}
        all_declared = declared(REQ) | declared(REQ_OPT)
        unused = {n for n in all_declared if n not in used} - set(FRAMEWORK_IMPLICIT)
        self.assertEqual(unused, set(), f"声明了但源码没 import、也没写原因：{unused}")

    def test_模块级导入的包必须在必装清单(self):
        must = {pypi_name(m) for m, (_w, lvl) in imported().items() if lvl}
        # 隐式依赖里标了「必装」的，同样必须在 requirements.txt
        must |= {n for n, (required, _why) in FRAMEWORK_IMPLICIT.items() if required}
        opt_only = must - declared(REQ)
        self.assertEqual(
            opt_only, set(),
            f"这些包在 import 时就会用到（或启动必需），"
            f"必须写进 requirements.txt，不能只放 optional：{opt_only}")


if __name__ == "__main__":
    unittest.main()
