"""P4 批次 6 单测：转写层的四种状态（T16 后半 —— "ASR 错误不能吞掉变空数组"）。

为什么单独开一个文件，且**绝不在 `asr.transcribe` 上打桩**
--------------------------------------------------------
`test_multimodal_vision_timeline.py` 的 `_fake_asr()` 干的是
`monkeypatch.setattr(asr, "transcribe", ...)` —— **整段替换**。
于是那里那句 `assert b.transcript_status == "FAILED"`，
实际含义是"桩自己声明了 FAILED，再断言它等于 FAILED"：

- `asr.transcribe()` 的真实函数体（判定链三步：音轨 → 电平 → 转写）**一次都没被执行过**；
- 把 `except TranscribeUnavailable` 那段改成吞异常回 `NO_SPEECH`，
  现有全部用例**照绿**。

也就是说，T16 点名要防的那件事（"转写器炸了"被读成"没人说话"），
在真实代码路径上原先**零覆盖**。本文件的桩**下沉一层**：

- 只替换 `subtitle.transcribe_strict`（真正的转写器边界，故障注入打这里）；
- 只替换 `media.probe_streams` / `media.audio_level`（ffprobe / volumedetect，取证工具，不是被测对象）；

`asr.transcribe()` 自己跑完整判定链。

断言口径
--------
每条只钉 T16 / 契约 §6 / `asr.py` docstring 里**写明过**的那句话；
不把"实现顺序"（先探音轨还是先跑模型）之类没写进规格的东西写成断言。
"""
from __future__ import annotations

from app.services import subtitle
from app.services.multimodal import asr, media

# ==================================================================== 桩

def _stub_media(monkeypatch, *, has_audio=True, mean_db=-25.1, level_error=None):
    """替换两件取证工具，返回**电平探针的调用参数列表**（用于证明"显式关掉就不会去跑"）。"""
    monkeypatch.setattr(media, "probe_streams", lambda p: {
        "duration_ms": 40000, "width": 1080, "height": 1920, "fps": 24.0,
        "video_codec": "h264",
        "has_audio": has_audio,
        "audio_codec": "aac" if has_audio else None,
    })

    calls: list[int] = []

    def _audio_level(path, seconds: int = 15):
        calls.append(seconds)
        if level_error is not None:
            raise media.MediaError(level_error)
        return {"ok": True, "mean_volume_db": mean_db, "max_volume_db": mean_db + 6.0}

    monkeypatch.setattr(media, "audio_level", _audio_level)
    return calls


def _stub_transcriber(monkeypatch, *, segments=None, error=None):
    """**故障注入点**：只换"转写器"这一步，`asr.transcribe` 自己跑。

    ``error`` 非空 ⇒ 模拟转写器抛 ``TranscribeUnavailable``（模型加载失败 / 解码失败）。
    """
    calls: list[tuple[str, str]] = []

    def _strict(path, language="zh"):
        calls.append((path, language))
        if error is not None:
            raise error
        return list(segments or [])

    monkeypatch.setattr(subtitle, "transcribe_strict", _strict)
    return calls


# ============================================== 1. 没有音轨：这是事实，不是失败

def test_no_audio_track_is_a_fact_not_a_failure(monkeypatch):
    """ffprobe 没发现音频流 ⇒ `NO_AUDIO_TRACK`（`asr.py` 第 1 步）。"""
    _stub_media(monkeypatch, has_audio=False)
    # 故意给一个"能转出东西"的转写器：音轨缺失这个事实不该被它推翻
    _stub_transcriber(monkeypatch, segments=[{"start": 0.6, "end": 4.2, "text": "不该出现的文本"}])

    r = asr.transcribe("x.mp4")

    assert r.status == "NO_AUDIO_TRACK"
    assert r.succeeded is True, "没有音轨是事实，不是失败（契约 §6）"
    assert r.segments == ()
    assert r.error is None, "这不是出错，不该留下 error"


# ============================ 2. ⭐ T16 正题：转写器报错必须记成失败

def test_transcriber_failure_is_a_failure_not_an_empty_speech_list(monkeypatch):
    """T16 原文："**ASR 错误不能吞掉变空数组后宣布完整成功**。"

    故障注入：转写器抛 `TranscribeUnavailable`。音轨**有**能量。
    """
    _stub_media(monkeypatch, mean_db=-25.1)
    _stub_transcriber(monkeypatch, error=subtitle.TranscribeUnavailable(
        "转写模型不可用：OSError: 缺 cublas64_12.dll"))

    r = asr.transcribe("x.mp4")

    assert r.status == "FAILED", "转写器炸了就是 FAILED"
    assert r.status != "NO_SPEECH", "转写器炸了 ≠ 没人说话 —— 这两件事必须分开"
    assert r.succeeded is False, "失败不能被读成成功"
    assert r.segments == ()
    assert r.error and "cublas64_12.dll" in r.error, "错因要留档，不能只留一个空数组"


# ==================== 3. ⭐⭐ 电平像静音时，仍然不能把失败洗成"没人声"

def test_transcriber_failure_is_not_masked_by_a_silent_looking_level(monkeypatch):
    """电平 −53 dB（看着就是静音）+ 转写器抛异常 ⇒ 仍必须是 `FAILED`。

    这是最容易被"合理推断"骗过去的一格。`asr.py` docstring 记的反例：
    缺 `cublas64_12.dll` 时 CUDA 后端**实例化成功、一 encode 就炸**；
    而 VAD 过滤后没有语音段时**根本不会 encode** ——
    于是"转写器坏了"在无声片上表现得和"没人声、转写成功"一模一样。
    所以电平佐证**只在转写器跑得起来时**才算数。
    """
    _stub_media(monkeypatch, mean_db=-53.0)
    _stub_transcriber(monkeypatch, error=subtitle.TranscribeUnavailable("boom"))

    r = asr.transcribe("x.mp4")

    assert r.status == "FAILED"
    assert r.succeeded is False
    assert r.silence_corroborated is True, "电平确实指向静音 —— 但结论仍必须是失败"


# ================== 4. 电平探针自己失败：只少一条佐证，不该拖垮这一步

def test_level_probe_failure_costs_a_corroboration_not_the_step(monkeypatch):
    """volumedetect 挂了 ⇒ 如实记下它挂了，转写照跑（`asr.py` 第 2 步的 try）。"""
    _stub_media(monkeypatch, level_error="volumedetect 退出码 1")
    _stub_transcriber(monkeypatch, segments=[{"start": 0.6, "end": 4.2, "text": "这条链子我戴了两周"}])

    r = asr.transcribe("x.mp4")

    assert r.status == "OK", "少一条佐证 ≠ 这一步失败"
    assert r.audio_level["ok"] is False
    assert "退出码 1" in r.audio_level["error"]
    assert r.audio_level["mean_volume_db"] is None, "拿不到就记 null，不记 0"
    assert r.succeeded is True


# ====================== 5. 零语音段 + 电平佐证 ⇒ NO_SPEECH（成功）

def test_zero_segments_with_a_silent_level_is_no_speech_and_says_why(monkeypatch):
    _stub_media(monkeypatch, mean_db=-53.0)
    _stub_transcriber(monkeypatch, segments=[])

    r = asr.transcribe("x.mp4")

    assert r.status == "NO_SPEECH"
    assert r.succeeded is True, "契约 §6：无声是**成功**，不该拖累整体状态"
    assert r.error is None
    assert r.silence_corroborated is True
    assert any("电平佐证" in n for n in r.notes), "结论要带独立佐证，不能只说'没转出来'"


# ================= 6. 零语音段但音轨有能量 ⇒ 提请人工复核，不许默认静音

def test_zero_segments_over_a_loud_track_is_flagged_not_silently_accepted(monkeypatch):
    """音轨有能量、转写器却没给出语音段 ⇒ 可能是纯 BGM，也可能是漏识别。"""
    _stub_media(monkeypatch, mean_db=-20.0)
    _stub_transcriber(monkeypatch, segments=[])

    r = asr.transcribe("x.mp4")

    assert r.status == "NO_SPEECH", "没转出语音段仍是这个状态（不是 FAILED）"
    assert r.silence_corroborated is False, "电平**不支持**'没人声'这个结论"
    assert any("人工复核" in n for n in r.notes), "拿不准要明说，不能默认按静音处理"


# ================================== 7. OK：秒 → 毫秒的映射与文本原样

def test_segments_are_mapped_to_milliseconds(monkeypatch):
    _stub_media(monkeypatch)
    _stub_transcriber(monkeypatch, segments=[
        {"start": 0.6, "end": 4.2, "text": "第一条"},
        {"start": 12.345, "end": 15.0, "text": "第二条"},
    ])

    r = asr.transcribe("x.mp4")

    assert r.status == "OK"
    assert [(s.start_ms, s.end_ms, s.text) for s in r.segments] == [
        (600, 4200, "第一条"), (12345, 15000, "第二条")]
    assert r.error is None


# ============ 8. 显式关掉电平探针：没有电平就**不能**声称被佐证

def test_skipping_the_level_probe_does_not_fake_a_corroboration(monkeypatch):
    calls = _stub_media(monkeypatch, mean_db=-53.0)
    _stub_transcriber(monkeypatch, segments=[])

    r = asr.transcribe("x.mp4", probe_levels=False)

    assert calls == [], "显式关掉就不该去跑 volumedetect"
    assert r.audio_level is None
    assert r.status == "NO_SPEECH"
    assert r.silence_corroborated is False, "没跑电平就**不能**说'已被独立佐证'"
