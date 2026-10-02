"""契约 §12 错误分类与用户动作。

分类表是"自动重试与否"的唯一权威，页面动作文案也从这里取，避免各处自行判断。
"""
import pytest

from app.services.job_errors import (
    ALL_CODES,
    RETRY_POLICY,
    RetryDecision,
    classify,
    is_retryable,
)

CONTRACT_TABLE = {
    # code: (auto_retry, ui_action 关键词)
    "SOURCE_BUSY": (True, "倒计时"),
    "NETWORK_TIMEOUT": (True, "倒计时"),
    "SOURCE_UNAVAILABLE": (False, "登录"),
    "AUTH_REQUIRED": (False, "登录"),
    "ACCESS_LIMITED": (False, "暂停来源"),
    "SCHEMA_MISMATCH": (False, "诊断"),
    "SCHEMA_CHANGED": (False, "诊断"),
    "UNKNOWN_EMPTY": (False, "空结果"),
    "PRODUCT_RETRACTED": (False, "选品"),
    "PRODUCT_NOT_APPROVED": (False, "选品"),
    "FACT_UNVERIFIED": (False, "事实"),
    "STALE_INPUT": (False, "批准"),
    "ASSET_IDENTITY_UNKNOWN": (False, "身份"),
    "MISSING_REQUIRED_SHOT": (False, "补拍"),
    "MODEL_OUTPUT_INVALID": (True, "结构修复"),
    "DISK_LOW": (False, "缓存"),
    "MEDIA_MISSING": (False, "文件"),
    "QUALITY_FAILED": (False, "重新生成"),
    "METRIC_MAPPING_AMBIGUOUS": (False, "映射"),
    "METRIC_DEFINITION_CONFLICT": (False, "口径"),
    "EXTERNAL_RESULT_UNKNOWN": (False, "核对"),
}


def test_every_contract_code_is_covered():
    assert set(CONTRACT_TABLE) <= set(ALL_CODES)
    assert set(ALL_CODES) == set(RETRY_POLICY)


@pytest.mark.parametrize("code,expected", CONTRACT_TABLE.items())
def test_retry_flag_matches_contract(code, expected):
    auto_retry, _ = expected
    assert is_retryable(code) is auto_retry, f"{code} 的自动重试判定与契约不符"


@pytest.mark.parametrize("code,expected", CONTRACT_TABLE.items())
def test_ui_action_mentions_contract_keyword(code, expected):
    _, keyword = expected
    assert keyword in classify(code).ui_action, f"{code} 的界面动作未覆盖「{keyword}」"


def test_unknown_code_is_treated_as_needs_human():
    """未登记的错误不得被当作可重试，避免无限重试外部副作用。"""
    decision = classify("SOMETHING_NEW")
    assert decision.auto_retry is False
    assert decision.code == "SOMETHING_NEW"


def test_model_output_invalid_has_single_structural_repair_budget():
    assert RETRY_POLICY["MODEL_OUTPUT_INVALID"].max_attempts == 1


def test_transient_errors_have_three_retries_with_contract_backoff():
    for code in ("SOURCE_BUSY", "NETWORK_TIMEOUT"):
        policy = RETRY_POLICY[code]
        assert policy.max_attempts == 3
        assert policy.backoff_seconds == (2, 5, 15)


def test_retry_decision_delay_by_attempt():
    for attempt, expected in ((1, 2), (2, 5), (3, 15)):
        assert RETRY_POLICY["NETWORK_TIMEOUT"].delay_for(attempt) == expected
    assert RETRY_POLICY["NETWORK_TIMEOUT"].delay_for(4) is None


def test_exhausted_budget_yields_no_delay():
    policy = RETRY_POLICY["MODEL_OUTPUT_INVALID"]
    assert policy.delay_for(1) == 5
    assert policy.delay_for(2) is None


def test_decision_is_immutable_snapshot():
    decision = classify("NETWORK_TIMEOUT")
    assert isinstance(decision, RetryDecision)
    with pytest.raises(Exception):
        decision.code = "OTHER"
