"""浏览器独占锁：用**操作系统文件锁**做真正的原子互斥。

为什么必须重写（2026-10-01 事故，第二次修同一个模块）
----------------------------------------------------
第一版锁是"读文件 → 判断 → ``write_text``"三步。它**不是原子的**：

* 两个进程可以**同时**读到"没有锁"，然后**同时**写入 —— 双方都认为自己是
  独占持有者。离线复现（确定性交错）已验证：``both_acquired=True``。
* 更糟的是它的"接管"逻辑：判据是"锁里的 pid 是否活着"。而"判 pid 是否活着"
  依赖 ``tasklist`` 的**文本输出** —— 中文 Windows 下这一步曾因为编码问题
  静默失败，把**活着**的持有者判成死了 ⇒ 锁被**静默接管**。

症状与"来源不可用"完全一样：两个进程轮流戳同一个浏览器窗口，抖音就把
人机验证一直弹下去（实测 30 分钟戳了 68 次）。**守卫自身 fail-open，
比没有守卫更危险** —— 它让人以为有保护。

现在怎么做
----------
* 互斥由**内核**保证：Windows 用 ``msvcrt.locking(LK_NBLCK)`` 锁住打开句柄的
  第 1 个字节，POSIX 用 ``flock(LOCK_EX|LOCK_NB)``。获取要么成功要么失败，
  中间没有"先读后写"的窗口。
* **进程崩溃由操作系统释放锁** —— 不需要、也不允许再去"判断持有者是否活着"。
  这就从根本上删掉了 fail-open 的那条路径。
* 锁文件是**持久容器**，释放时**不删除**（删文件本身就是竞态来源）。诊断用的
  ``owner / pid / started_at`` 写在旁挂的 ``.meta`` 里，只影响报错文案，
  **不参与互斥**。读不到 meta 也照样拒绝。

锁名覆盖什么
------------
* **规范化后的绝对 profile 路径**（``normcase`` + ``abspath``）—— 挡"换 session
  绕过同一个配置目录"，因为两个不同 session 指向同一 profile 时，
  在网站看来就是**同一个浏览器身份**，照样互相打断；
* **namespace + session** —— 挡同名会话并发。

两个 key 一起申请，**按固定次序**（排序后）获取，避免死锁。
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

if os.name == "nt":  # pragma: no cover - 平台分支
    import msvcrt
else:  # pragma: no cover - 平台分支
    import fcntl

#: 锁目录。放在用户目录而不是任何一个仓库里：
#: ① 两个工程（内容工程 / 工程升级）都要用同一把锁，仓库内的路径做不到共享；
#: ② 它是运行时状态，不该进 Git。
LOCK_DIR_ENV = "DCC_BROWSER_LOCK_DIR"
DEFAULT_LOCK_DIR = Path.home() / ".workbuddy" / "browser-locks"


def lock_dir(override: str | os.PathLike[str] | None = None) -> Path:
    if override:
        return Path(override)
    env = os.environ.get(LOCK_DIR_ENV)
    return Path(env) if env else DEFAULT_LOCK_DIR


class SessionBusy(RuntimeError):
    """同一个浏览器（profile / session）已被另一个进程占用。"""


# ------------------------------------------------------------------ 规范化


def normalize_profile(profile: str | os.PathLike[str] | None) -> str:
    """规范化 profile 路径：``abspath`` 吃掉 ``..`` 与相对路径，``normcase``
    吃掉 Windows 的大小写与分隔符差异。

    为什么必须规范化：``D:\\a\\b`` 与 ``d:/a/./b`` 指向同一个配置目录，
    不规范化就会算出两个不同的锁 —— 于是"换一种写法"就绕过了互斥。
    """
    if not profile:
        return ""
    raw = str(profile)
    try:
        return os.path.normcase(os.path.abspath(raw))
    except (OSError, ValueError):
        return os.path.normcase(raw)


def lock_keys(
    *, namespace: str, session: str, profile: str | os.PathLike[str] | None,
) -> list[str]:
    """返回**已排序**的锁 key 列表（固定次序 ⇒ 不会死锁）。"""
    keys: list[str] = []
    prof = normalize_profile(profile)
    if prof:
        keys.append("profile-" + _digest(f"profile\x00{prof}"))
    keys.append("session-" + _digest(f"{namespace}\x00{session}"))
    # 排序只为固定获取次序。两条 key 前缀不同，排序结果稳定。
    return sorted(keys)


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]


# ------------------------------------------------------------------ OS 锁原语


def _ensure_byte(fd: int) -> None:
    """保证文件至少有 1 字节可锁（空文件锁 0 字节在部分平台语义含糊）。"""
    try:
        if os.fstat(fd).st_size == 0:
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, b"\0")
            os.fsync(fd)
    except OSError:
        pass


def _try_lock(fd: int) -> bool:
    """尝试**非阻塞**地拿到 OS 锁。成功 True，被占用 False。"""
    _ensure_byte(fd)
    try:
        if os.name == "nt":
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _open_lock_file(path: Path) -> int:
    """打开（必要时创建）锁文件句柄。

    ⚠️ 实测（2026-10-01 自检）：**多个进程同时首次创建同一个锁文件时**，
    Windows 会偶发 ``PermissionError: [Errno 13]`` —— 那是创建/共享的瞬时冲突，
    与"锁被占用"无关。它在原实现里表现为"两个进程同时启动时随机有一个直接崩"，
    而这条路径恰恰是并发验收最常走的那条。

    所以这里对**打开句柄**做有界重试；语义没有被削弱：
    互斥仍然完全由 :func:`_try_lock` 的内核锁决定，重试只影响"能不能拿到句柄"。
    """
    last: OSError | None = None
    for attempt in range(20):
        try:
            return os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600)
        except OSError as exc:   # noqa: PERF203
            last = exc
            time.sleep(0.02 * (attempt + 1))
    assert last is not None
    raise last


def _unlock(fd: int) -> None:
    """释放。**失败也要吞掉** —— 关闭句柄时 OS 同样会释放，不该在这里抛。"""
    try:
        if os.name == "nt":
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass


# ------------------------------------------------------------------ 同进程可重入

_HELD_LOCK = threading.Lock()
#: ``key -> 引用计数``。**同一个进程内允许重入**。
#:
#: ⚠️ 这条与第一版锁的立场相反，是刻意的：第一版禁止同进程重入，是因为
#: "先退出的那个会 ``unlink`` 锁文件"，重入会让锁**提前消失**。现在
#: ① 锁由内核句柄持有、② 释放时**不删文件**，所以重入既不提前释放也不会
#: 误删别人的锁。反过来，禁止重入会让共用同一把锁的两层（脚本层 + 桥接层）
#: 自锁死 —— 那是把可用性问题伪装成安全问题。
_HELD: dict[str, int] = {}


def _reenter(key: str) -> bool:
    with _HELD_LOCK:
        if key in _HELD:
            _HELD[key] += 1
            return True
        return False


def _release_reentry(key: str) -> bool:
    """返回 True 表示"本进程仍持有该 key，不要真的解锁"。"""
    with _HELD_LOCK:
        n = _HELD.get(key)
        if n is None:
            return False
        if n > 1:
            _HELD[key] = n - 1
            return True
        del _HELD[key]
        return False


def _register(key: str) -> None:
    with _HELD_LOCK:
        _HELD[key] = _HELD.get(key, 0) + 1


# ------------------------------------------------------------------ 锁对象


@dataclass
class BrowserLock:
    """``with BrowserLock(...):`` —— 独占一个浏览器身份。"""

    keys: Sequence[str]
    meta: dict[str, Any]
    directory: Path
    busy: dict[str, Any] | None = None
    acquired: bool = False
    _fds: list[int] = field(default_factory=list, repr=False)
    _reentered: list[str] = field(default_factory=list, repr=False)

    # -------------------------------------------------------------- 元信息

    def _meta_path(self, key: str) -> Path:
        return self.directory / f"{key}.meta"

    def _read_meta(self, key: str) -> dict[str, Any] | None:
        try:
            return json.loads(self._meta_path(key).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            # 读不到 ⇒ None。**不影响互斥判定**（互斥由内核保证），
            # 只影响报错文案 —— 文案里如实说"元信息不可读"而不是瞎猜。
            return None

    def _write_meta(self, key: str) -> None:
        payload = {**self.meta, "key": key,
                   "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        tmp = self._meta_path(key).with_suffix(".meta.tmp")
        try:
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1),
                           encoding="utf-8")
            os.replace(tmp, self._meta_path(key))
        except OSError:
            pass  # 元信息写不进去不影响互斥；只在报错时少一点上下文

    def _busy_message(self, key: str, holder: dict[str, Any] | None) -> str:
        if holder:
            who = (f"pid={holder.get('pid')}  owner={holder.get('owner')}  "
                   f"起始={holder.get('at')}")
        else:
            who = "（元信息不可读 —— 但内核锁确实被占用）"
        return (
            f"浏览器已被占用（锁 {key}）：\n  {who}\n"
            f"同一 profile / 同一会话**不得并发** —— 两个入口抢同一个窗口会让\n"
            f"抖音持续要求人机验证（2026-10-01 实测：30 分钟戳了 68 次）。\n"
            f"请等它结束，或换**另一个独立的 profile 目录**（不要只换 --session：\n"
            f"同一 profile 换 session 仍会被这把锁挡住，这是设计如此）。"
        )

    # -------------------------------------------------------------- 上下文

    def __enter__(self) -> "BrowserLock":
        self.directory.mkdir(parents=True, exist_ok=True)
        got: list[int] = []
        try:
            for key in self.keys:
                if _reenter(key):
                    self._reentered.append(key)
                    continue
                fd = _open_lock_file(self.directory / f"{key}.lock")
                if not _try_lock(fd):
                    os.close(fd)
                    holder = self._read_meta(key)
                    self.busy = {"key": key, "holder": holder}
                    raise SessionBusy(self._busy_message(key, holder))
                got.append(fd)
                _register(key)
        except BaseException:
            self._teardown(got, self._reentered)
            self._reentered = []
            raise
        self._fds = got
        for key in self.keys:
            self._write_meta(key)
        self.acquired = True
        return self

    def __exit__(self, *exc) -> None:
        if not self.acquired:
            return
        self._teardown(self._fds, self._reentered)
        self._fds = []
        self._reentered = []
        self.acquired = False

    @staticmethod
    def _teardown(fds: Sequence[int], reentered: Sequence[str]) -> None:
        # 先还"重入计数"，再解内核锁；次序无所谓，但两步都要做，
        # 否则进程内计数与实际持有的句柄会漂移。
        for key in reentered:
            _release_reentry(key)
        for fd in fds:
            _unlock(fd)
            try:
                os.close(fd)
            except OSError:
                pass

    def holder_snapshot(self) -> list[dict[str, Any]]:
        """本进程当前持有的 key 及其元信息（诊断/自证用）。"""
        out = []
        for key in self.keys:
            out.append({"key": key, "meta": self._read_meta(key) or {}})
        return out


def acquire_browser_lock(
    *,
    owner: str,
    session: str,
    namespace: str = "dcc-discovery",
    profile: str | os.PathLike[str] | None = None,
    directory: str | os.PathLike[str] | None = None,
    job_id: str | None = None,
) -> BrowserLock:
    """构造（**不获取**）一把浏览器锁；用 ``with`` 才真正申请。

    ``owner`` / ``job_id`` 只用于诊断，不是互斥机制本身。
    """
    meta: dict[str, Any] = {
        "pid": os.getpid(),
        "owner": owner,
        "session": session,
        "namespace": namespace,
        "profile_digest": _digest(normalize_profile(profile)) if profile else None,
    }
    if job_id:
        meta["job_id"] = job_id
    return BrowserLock(
        keys=lock_keys(namespace=namespace, session=session, profile=profile),
        meta=meta,
        directory=lock_dir(directory),
    )
