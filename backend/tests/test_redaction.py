"""V4 —— 凭证脱敏：键名模式、字面量登记、日志过滤器。

V4 判定标准（DC-01 §9.2）：``uifid`` / Cookie **不入日志、不入报告、不入 git**。
「不入 git」由 V4 验证脚本按仓库事实核对（gitignore + 追踪清单）；
本模块负责把「不入日志/报告」这一半做成**可执行断言**。

刻意覆盖的失败场景
------------------
- 有人把整个 cookie 字典丢进日志；
- 有人把 cookie 头塞进异常消息；
- ``uifid`` 脱离了键名（比如拼进 URL query）出现在日志里；
- 某条日志因为脱敏而"消失"（这比泄漏更危险：排查时以为没打日志）。
"""
from __future__ import annotations

import io
import json
import logging

import pytest

from app.services.redaction import (
    MIN_SECRET_LEN,
    PLACEHOLDER,
    RedactingFilter,
    forget_secrets,
    install_filter,
    redact,
    redact_text,
    register_secret,
    registered_count,
)


@pytest.fixture(autouse=True)
def _clean_registry():
    forget_secrets()
    yield
    forget_secrets()


@pytest.fixture
def _restore_root_logging():
    """setup_logging 会往根 logger 加 handler；测完必须还原，避免污染其它用例。"""
    from app import logging_config

    root = logging.getLogger()
    saved_handlers = list(root.handlers)
    saved_level = root.level
    saved_configured = logging_config._configured
    yield
    for handler in list(root.handlers):
        if handler not in saved_handlers:
            root.removeHandler(handler)
            try:
                handler.close()
            except Exception:  # noqa: BLE001
                pass
    logging_config._configured = saved_configured
    root.setLevel(saved_level)


# --------------------------------------------------------------- 键名模式

@pytest.mark.parametrize("text,leaked", [
    ("cookie=sessionid%3Dabc123", "abc123"),
    ("Cookie: sessionid=abc123; uid_tt=def456", "def456"),
    ('{"uifid": "uifid-value-9x8y7z"}', "9x8y7z"),
    ("uifid: uifid-value-9x8y7z", "9x8y7z"),
    ("msToken=abcdefghijklmn", "abcdefghijklmn"),
    ("X-Bogus=DFSzswVLQDc", "DFSzswVLQDc"),
    ("sessionid_ss=deadbeefdeadbeef", "deadbeefdeadbeef"),
    ("s_v_web_id=verify_lk1abc", "verify_lk1abc"),
    ("__ac_nonce=0660f1a2b3c4d5e6f7001", "0660f1a2b3c4d5e6f7001"),
    ("authorization=Bearer sk-abcdefghijkl", "sk-abcdefghijkl"),
    ("DATABASE_URL=postgresql://u:p@h/db", "postgresql://u:p@h/db"),
])
def test_sensitive_values_are_scrubbed_by_key_pattern(text, leaked):
    out = redact_text(text)
    assert leaked not in out, f"未脱敏：{out!r}"
    assert PLACEHOLDER in out


def test_cookie_header_whole_line_is_scrubbed():
    line = ("Cookie: sessionid=aaa; uid_tt=bbb; odin_tt=ccc; ttwid=ddd")
    out = redact_text(line)
    for secret in ("aaa", "bbb", "ccc", "ddd"):
        assert secret not in out
    assert PLACEHOLDER in out


def test_benign_text_is_untouched():
    """脱敏不得误伤正常日志 —— 否则日志就废了。"""
    line = "选品同步完成：records_read=1156 records_written=1156 status=SUCCESS"
    assert redact_text(line) == line


# ----------------------------------------------------------- 字面量登记

def test_registered_value_is_scrubbed_even_without_key_name():
    """最难防的一类：值脱离了键名（拼进 URL、被 repr 进异常栈）。"""
    secret = "S3cretValueFromCookieJar0123456789"
    assert register_secret(secret)
    text = f"request failed: /api?x=1&blob={secret}&y=2"
    out = redact_text(text)
    assert secret not in out
    assert PLACEHOLDER in out


def test_registration_rejects_short_values():
    """过短的值登记会把正常文本误伤成一片占位符，必须拒绝。"""
    assert register_secret("abc") is False
    assert register_secret("a" * (MIN_SECRET_LEN - 1)) is False
    assert register_secret("a" * MIN_SECRET_LEN) is True
    assert registered_count() == 1


def test_registration_ignores_empty_and_none():
    assert register_secret("") is False
    assert register_secret(None) is False
    assert registered_count() == 0


def test_longest_secret_wins_when_nested():
    """一长一短互相包含时，先替换长的，避免短值先动手把长值切碎。"""
    long_secret = "abcdefghijklmnop"
    short_secret = "abcdefgh"
    register_secret(long_secret)
    register_secret(short_secret)
    out = redact_text(f"value={long_secret}")
    assert "abcdefghijklmnop" not in out
    assert "abcdefgh" not in out


# ------------------------------------------------------------- 递归脱敏

def test_redact_walks_nested_structures():
    payload = {
        "ok": True,
        "headers": {"Cookie": "sessionid=abc123def456", "Accept": "*/*"},
        "items": [{"uifid": "uifid-value-here"}, {"note": "正常内容"}],
        "count": 3,
    }
    out = redact(payload)
    assert out["headers"]["Cookie"] == PLACEHOLDER
    assert out["headers"]["Accept"] == "*/*"
    assert out["items"][0]["uifid"] == PLACEHOLDER
    assert out["items"][1]["note"] == "正常内容"
    assert out["ok"] is True
    assert out["count"] == 3
    # 原对象不被就地修改
    assert payload["headers"]["Cookie"] != PLACEHOLDER


def test_redact_is_idempotent():
    once = redact_text("cookie=sessionid=abc123def456")
    assert redact_text(once) == once


def test_redact_serializes_cleanly():
    """脱敏结果必须仍可 JSON 序列化 —— 它会被写进证据文件。"""
    out = redact({"uifid": "x" * 40, "items": ["cookie=a", 1, None]})
    assert json.loads(json.dumps(out, ensure_ascii=False))["uifid"] == PLACEHOLDER


# ------------------------------------------------------------- 日志过滤器

def _capture(logger_name: str, message: str, *args, with_filter=True) -> str:
    logger = logging.getLogger(logger_name)
    logger.handlers.clear()
    logger.propagate = False
    logger.setLevel(logging.DEBUG)
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(message)s"))
    if with_filter:
        handler.addFilter(RedactingFilter())
    logger.addHandler(handler)
    logger.info(message, *args)
    handler.flush()
    return stream.getvalue()


def test_filter_scrubs_secret_from_log_output():
    secret = "V3ryL0ngSessionIdValue000111222"
    register_secret(secret)
    out = _capture("dcc.test.redact.1", "同步失败 cookie=%s", secret)
    assert secret not in out
    assert PLACEHOLDER in out


def test_filter_scrubs_lazy_args():
    """惰性格式化（%s + args）也必须拦住 —— 这是最容易被忽略的形态。"""
    register_secret("LazyFormattedSecretValue0001")
    out = _capture("dcc.test.redact.2", "resp=%s",
                   "LazyFormattedSecretValue0001")
    assert "LazyFormattedSecretValue0001" not in out


def test_filter_never_swallows_records():
    """脱敏只改内容，不吞记录。日志消失比泄漏更难查。"""
    logger = logging.getLogger("dcc.test.redact.3")
    logger.handlers.clear()
    logger.propagate = False
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.addFilter(RedactingFilter())
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.info("uifid=%s", "somevalue123")
    assert stream.getvalue().strip() != ""


def test_filter_survives_unserializable_records():
    """异常对象/自定义对象进日志时，过滤器不得抛错。"""

    class Weird:
        def __str__(self):
            return "uifid=weird-value-123456"

    filter_ = RedactingFilter()
    record = logging.LogRecord("x", logging.INFO, __file__, 1,
                               "obj=%s", (Weird(),), None)
    assert filter_.filter(record) is True
    assert "weird-value-123456" not in record.getMessage()


def test_install_filter_attaches_to_every_handler(tmp_path):
    logger = logging.getLogger("dcc.test.redact.4")
    logger.handlers.clear()
    for name in ("a.log", "b.log"):
        handler = logging.FileHandler(tmp_path / name, encoding="utf-8")
        logger.addHandler(handler)
    assert install_filter(logger) == 2
    # 幂等：再挂一次不重复
    assert install_filter(logger) == 0
    for handler in logger.handlers:
        assert any(isinstance(f, RedactingFilter) for f in handler.filters)
    logger.handlers.clear()


def test_setup_logging_installs_filter(tmp_path, _restore_root_logging):
    """实装验证：真实启动路径（setup_logging）必须带上脱敏。"""
    import importlib

    from app import logging_config

    importlib.reload(logging_config)
    logging_config.setup_logging(log_dir=tmp_path)
    root = logging.getLogger()
    assert root.handlers, "setup_logging 应至少挂一个 handler"
    for handler in root.handlers:
        assert any(isinstance(f, RedactingFilter) for f in handler.filters), \
            "有 handler 未挂脱敏过滤器"


def test_end_to_end_log_file_contains_no_secret(tmp_path, _restore_root_logging):
    """最终把关：往真实文件 handler 写一条含密钥的日志，文件里必须找不到。"""
    import importlib

    from app import logging_config

    secret = "EndToEndSecretValueShouldNeverAppear"
    register_secret(secret)

    importlib.reload(logging_config)
    logging_config.setup_logging(log_dir=tmp_path)
    logging.getLogger("dcc.test.e2e").info("cookie dump: %s", secret)
    for handler in logging.getLogger().handlers:
        handler.flush()

    blob = (tmp_path / "app.log").read_text(encoding="utf-8")
    assert secret not in blob
    assert PLACEHOLDER in blob
