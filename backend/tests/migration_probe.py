# -*- coding: utf-8 -*-
"""跨层一致性探针：**真跑一遍迁移的 ``upgrade()``**，捕获它交给 ``op.create_table``
的参数。

为什么需要这个（P8 批 2 的实测教训，长期有效）：

* 测试库走 **alembic** 建表 ⇒ 库里的 ``CHECK``/``UNIQUE`` 来自**迁移字面量**；
* ``models.py`` 的 ``__table_args__`` 只在 ``create_all`` 路径生效；
* ⇒「只改模型、不改迁移」这个漂移方向，**任何撞库的用例都看不见**（库里还是旧约束，
  照样拦得住，用例全绿）。

两条实现纪律（各踩过一次）：

1. **不能拿迁移源码做字符串比对** —— 迁移里的 SQL 常由 ``_in_list()`` 在**运行时**
   拼出来，源码里根本没有那句 SQL（批 2：比对恒真）。
2. **不能用一个"什么都拦"的假 ``sa``** —— 迁移里还要用 ``sa.Column`` / ``sa.JSON`` /
   ``sa.UniqueConstraint``，全拦掉 ``upgrade()`` 直接崩（"因为我拦坏了所以没报错"）。
   所以用 **proxy**：只替换 ``inspect``（让它以为表不存在），其余转发真模块。
3. ⚠️ ``op.create_table(name, Column(...), CheckConstraint(...))`` 的
   ``CheckConstraint`` 是**位置参数**，不在 ``**kw`` 里 —— 从 ``kw["args"]`` 找会永远
   得到空集，两个空集相等即**假绿**。
"""
from __future__ import annotations

import importlib.util
from pathlib import Path


def capture_create_table(module_file: Path) -> list[tuple[str, tuple, dict]]:
    """跑一遍该迁移的 ``upgrade()``，返回 ``[(table_name, positional_args, kwargs)]``。"""
    spec = importlib.util.spec_from_file_location(
        f"_mig_{module_file.stem}", module_file)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]

    captured: list[tuple[str, tuple, dict]] = []

    class _Op:
        @staticmethod
        def get_bind():
            class _B:
                @staticmethod
                def execute(*a, **k):
                    return None
            return _B()

        @staticmethod
        def create_table(name, *cols, **kw):
            captured.append((name, cols, kw))

        @staticmethod
        def create_index(*a, **k):
            return None

        @staticmethod
        def drop_index(*a, **k):
            return None

        @staticmethod
        def drop_table(*a, **k):
            return None

    class _SAProxy:
        """只替换 ``inspect``，其余属性转发真 sqlalchemy。"""

        @staticmethod
        def inspect(bind):
            class _I:
                @staticmethod
                def has_table(name):
                    return False
            return _I()

        def __getattr__(self, name):
            import sqlalchemy as _real
            return getattr(_real, name)

    orig_op, orig_sa = mod.op, mod.sa
    mod.op, mod.sa = _Op, _SAProxy()
    try:
        mod.upgrade()
    finally:
        mod.op, mod.sa = orig_op, orig_sa
    return captured


def check_constraints(items) -> list:
    """从 ``op.create_table`` 的**位置参数**里挑出 ``CheckConstraint``。"""
    return [i for i in items if type(i).__name__ == "CheckConstraint"]
