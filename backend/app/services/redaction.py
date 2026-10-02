"""凭证脱敏（V4）。

为什么需要
----------
方案 A 让适配器持有页面上下文，于是 ``uifid`` 与 Cookie 进入运行时。DC-01 §9.2
把 V4 的判定标准定成硬约束：

    **``uifid`` / Cookie 不入日志、不入报告、不入 git。**

仅仅"小心别打印"是不够的 —— 一次 ``logger.info("... %s", resp)`` 就会把整条
cookie 头写进 ``backend/logs/app.log``，而日志是会被复制、上传、贴进工单的。
所以脱敏必须是**代码里的机制**，不是纪律。

三层防线
--------
1. **键名模式**（静态）：``cookie=...`` / ``uifid: ...`` 一类 ``key=value`` 形态
   一律替换成 ``<REDACTED>``。
2. **字面量登记**（动态）：``register_secret(value)`` 把**真实值**登记进来，
   此后任何文本里出现该值（哪怕脱离了键名、被塞进 URL query、被 repr 进异常栈）
   都会被替换。这是最关键的一层：它不依赖"猜对字段名"。
3. **日志过滤器**：``RedactingFilter`` 挂在 handler 上，对**每一条**日志记录
   先脱敏再落盘。即便调用方写错了也不会泄漏。

设计取舍
--------
- 只替换、不删除：脱敏后的日志仍可读，便于排查（``uifid=<REDACTED>``）。
- 过短的值不登记（默认 < 8 字符）：否则会把正常文本误伤成一片 ``<REDACTED>``。
- ``redact()`` 对 dict/list 递归，便于在 API 响应与证据文件落盘前统一调用。
"""
from __future__ import annotations

import logging
import re

PLACEHOLDER = "<REDACTED>"

# 键名模式：命中即替换其值。覆盖抖音侧与本工程可能出现的凭证名。
SENSITIVE_KEYS = (
    "cookie", "set-cookie",
    "sessionid", "sessionid_ss", "sid_guard", "sid_tt", "uid_tt", "uid_tt_ss",
    "odin_tt", "passport_csrf_token", "passport_auth_status", "passport_mfa_token",
    "ttwid", "mstoken", "ms_token",
    "a_bogus", "x-bogus", "x-argus", "x-gorgon", "x-khronos", "x-ladon",
    "uifid", "uifid_temp", "x-web-secsdk-uid", "__ac_nonce", "__ac_signature",
    "s_v_web_id", "webid",
    "authorization", "api_key", "apikey", "access_token", "refresh_token",
    "password", "secret", "client_secret", "database_url", "pgpassword",
)

_KEY_ALT = "|".join(re.escape(k) for k in SENSITIVE_KEYS)

# 形态一：key=value / key: value / "key": "value" / key="value"
_KV = re.compile(
    rf"(?P<key>[\"']?(?:{_KEY_ALT})[\"']?)\s*[:=]\s*(?P<val>\"[^\"]{{0,2048}}\"|'[^']{{0,2048}}'|[^\s,;&}}\]]+)",
    re.IGNORECASE,
)
# 形态二：Cookie 头整体（避免逐条 key 名不全时漏网）
_COOKIE_HEADER = re.compile(r"(?i)\bcookie\s*[:=]\s*[^\r\n]{8,}")
# 形态三：scheme + 凭证（``Authorization: Bearer <token>``）。
# 必须单独处理：通用 kv 规则的值以空白为界，会把 ``Bearer`` 脱敏、把 token 留下 ——
# 这是实测发现的漏网形态。
_SCHEME_VALUE = re.compile(
    r"(?i)\b(Bearer|Basic|Token)\s+([A-Za-z0-9._~+/=\-]{8,})")

# 进程级登记表：真实值 → 命中即替换
_SECRETS: set[str] = set()
MIN_SECRET_LEN = 8


def register_secret(value: str | None) -> bool:
    """登记一个真实凭证值。短于 ``MIN_SECRET_LEN`` 的值会被忽略（避免误伤）。"""
    if not value or not isinstance(value, str):
        return False
    if len(value) < MIN_SECRET_LEN:
        return False
    _SECRETS.add(value)
    return True


def forget_secrets() -> None:
    """清空登记表（测试与进程收尾用）。"""
    _SECRETS.clear()


def registered_count() -> int:
    return len(_SECRETS)


def redact_text(text: str | None) -> str:
    """对单段文本脱敏。顺序：先按真实值替换，再按键名模式替换。"""
    if not text:
        return text or ""
    out = str(text)
    # 1) 真实值（最长优先，避免短值先替换破坏长值）
    for secret in sorted(_SECRETS, key=len, reverse=True):
        if secret in out:
            out = out.replace(secret, PLACEHOLDER)
    # 2) Cookie 头整体
    out = _COOKIE_HEADER.sub(f"cookie={PLACEHOLDER}", out)
    # 3) scheme + 凭证（Bearer/Basic/Token）
    out = _SCHEME_VALUE.sub(lambda m: f"{m.group(1)} {PLACEHOLDER}", out)
    # 4) key = value
    out = _KV.sub(lambda m: f"{m.group('key')}={PLACEHOLDER}", out)
    return out


def redact(value, *, _depth: int = 0):
    """递归脱敏：str / dict / list / tuple 原样返回脱敏副本，其它类型原样返回。"""
    if _depth > 12:
        return PLACEHOLDER
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if isinstance(k, str) and _looks_sensitive_key(k):
                out[k] = PLACEHOLDER
            else:
                out[k] = redact(v, _depth=_depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [redact(v, _depth=_depth + 1) for v in value]
    return value


def _looks_sensitive_key(name: str) -> bool:
    low = name.strip().strip("\"'").lower()
    return any(low == k or low.endswith("_" + k) or low.startswith(k + "_")
               for k in SENSITIVE_KEYS)


class RedactingFilter(logging.Filter):
    """日志过滤器：任何记录在落盘前先脱敏。

    刻意**不吞异常**（``filter`` 永远返回 True）——脱敏失败不应该让日志消失，
    那会让人误以为"没打日志"，反而是更危险的静默。
    """

    def filter(self, record: logging.LogRecord) -> bool:  # noqa: A003
        try:
            raw = record.getMessage()
            scrubbed = redact_text(raw)
            if scrubbed != raw:
                record.msg = scrubbed
                record.args = ()
        except Exception:  # noqa: BLE001 - 脱敏不得阻断日志
            pass
        return True


def install_filter(logger: logging.Logger | None = None) -> int:
    """把脱敏过滤器挂到指定 logger 的每个 handler（默认根 logger）。返回挂载数。"""
    target = logger or logging.getLogger()
    installed = 0
    for handler in list(target.handlers):
        if any(isinstance(f, RedactingFilter) for f in handler.filters):
            continue
        handler.addFilter(RedactingFilter())
        installed += 1
    return installed


__all__ = [
    "MIN_SECRET_LEN",
    "PLACEHOLDER",
    "SENSITIVE_KEYS",
    "RedactingFilter",
    "forget_secrets",
    "install_filter",
    "redact",
    "redact_text",
    "register_secret",
    "registered_count",
]
