"""P4 时间线编排：把媒体层 / 转写层 / 视觉层合成 `segments[]` 与 `evidence_items`。

契约 §6：**任何角色判断、钩子归类或卖点陈述都能回到 `evidence_ids`；
空证据只能作为 hypothesis，不计共性。**

本模块只做三件事，且都是"搬数据 + 记账"，不算数（算数在 ``contracts`` 纯函数里）：

1. **切时间**：以场景切点为骨架、语音边界为补充，切出结构段；
2. **归证据**：每一段的口播 / 屏上文字 / 画面 / 商品 / 转场各自落成一条 `evidence_items`，
   段里只放它们的 id；
3. **记"没看清"**：遮挡、未取得观测、口播与画面冲突 —— 全部进 `unresolved[]`，
   并按 `kind` 分类，好让验收能按种类断言（而不是 match 中文长句）。

⚠️ 三条刻意的设计：
- **角色是规则推导**（不是观测）：`producer_versions.role_basis = "rule"`，
  让人能一眼分出"哪些是看到的、哪些是推的"（T16 关卡原文）。
- **卖点是参考视频的主张**：`claimed_benefits` 只从**文本**（口播 / 屏上文字）里提，
  且必定挂着对应的文本证据；它**不是**本店商品事实（T18），也**不得**从画面推断
  （本项目的色彩度量试验已证明银/金在像素统计上不可分离）。
- **没取得的观测绝不静默**：`visions.status` 不是 OK/PARTIAL 时，
  每一段都会带一条 `VISION_UNAVAILABLE`；一段"没有画面描述"永远不会看起来像
  "画面里什么都没有"。
"""
from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from . import asr, contracts, media, vision

#: 结构段最小长度（去重用，见 `contracts.merge_boundaries`）。
DEFAULT_MIN_SEGMENT_MS = 1200

#: 转场证据的上下浮动窗口（±400ms），供人工点开时看到"突变前后"。
TRANSITION_WINDOW_MS = 400


@dataclass(frozen=True)
class Breakdown:
    """一次拆解的内存结果（落库由 ``store`` 负责）。"""

    reference_id: str
    duration_ms: int
    status: str                                   # DONE / PARTIAL / FAILED
    transcript_status: str
    transcript_error: str | None
    vision_status: str
    vision_error: str | None
    segments: tuple[contracts.Segment, ...]
    unresolved: tuple[contracts.Issue, ...]
    evidence: tuple[contracts.Evidence, ...]
    producer_versions: dict
    input_hash: str
    model_version: str | None
    prompt_version: str
    notes: tuple[str, ...] = field(default_factory=tuple)

    @property
    def evidence_ids(self) -> tuple[str, ...]:
        return tuple(e.evidence_id for e in self.evidence)

    def to_dict(self) -> dict:
        return {
            "reference_id": self.reference_id, "duration_ms": self.duration_ms,
            "status": self.status,
            "transcript_status": self.transcript_status,
            "transcript_error": self.transcript_error,
            "vision_status": self.vision_status, "vision_error": self.vision_error,
            "input_hash": self.input_hash, "model_version": self.model_version,
            "prompt_version": self.prompt_version,
            "segments": [s.to_dict() for s in self.segments],
            "unresolved": [u.to_dict() for u in self.unresolved],
            "evidence": [
                {"id": e.evidence_id, "kind": e.kind, "start_ms": e.start_ms,
                 "end_ms": e.end_ms, "artifact_id": e.artifact_id, "text": e.text,
                 "producer_version": e.producer_version, "note": e.note}
                for e in self.evidence
            ],
            "producer_versions": self.producer_versions,
            "notes": list(self.notes),
        }


class _EvidenceFactory:
    """证据 id 工厂：**确定性 id** ⇒ 同一条参考视频重复拆解时 id 稳定。

    内部保留一本**账簿**（``_ledger``）：边合成边登记，顺序稳定。
    这样 `segments[].evidence_ids` 与 `breakdown.evidence` 天然一致，
    不需要在最后"反查补齐"——那种写法一旦漏一条就会静默丢掉证据。
    """

    def __init__(self, reference_id: str) -> None:
        self._prefix = f"ev-{reference_id[:8]}"
        self._count: Counter = Counter()
        self._ledger: list[contracts.Evidence] = []

    def add(self, kind: str, start_ms: int, end_ms: int, artifact_id: str,
            text: str | None, producer: str | None,
            note: str | None = None) -> contracts.Evidence:
        self._count[kind] += 1
        eid = f"{self._prefix}-{kind.lower().replace('_', '')}-{self._count[kind]:03d}"
        ev = contracts.Evidence(kind=kind, start_ms=int(start_ms), end_ms=int(end_ms),
                                artifact_id=str(artifact_id), text=text,
                                producer_version=producer, evidence_id=eid, note=note)
        self._ledger.append(ev)
        return ev

    def all(self) -> tuple[contracts.Evidence, ...]:
        return tuple(self._ledger)


def input_hash_for(*, media_sha256: str, input_version: int,
                   with_vision: bool = True) -> str:
    """预测一次构建将产生的 `input_hash`。

    用途：`POST /references/{id}/breakdown` 在**提交异步任务之前**回答
    "这一版是否已经拆过" —— 命中就直接复用已有版本，不白占一次跑。

    ⚠️ 预测与真跑的唯一可能差别来自"视觉模型这次是否真的可用"
    （`use_vlm and QWEN_API_KEY`）；配置在同一进程内是稳定的，所以正常情况下一致。
    **即使预测失准，代价也只是多跑一次** —— 落库那层的
    `unique(reference_id, input_hash)` 仍然会挡住第二个版本。
    这正是"预测失败不能导致错误结论"的写法。
    """
    from ... import config
    from . import vision
    usable = bool(with_vision and getattr(config, "QWEN_API_KEY", None))
    return contracts.compute_input_hash(
        media_sha256=media_sha256, input_version=int(input_version),
        model_version=(config.QWEN_VIDEO_MODEL if usable else None),
        # `VisionResult.prompt_version` 的默认值就是它（观测不可用时也不变）
        prompt_version=vision.PROMPT_VERSION)


def build_breakdown(*, reference_id: str, media_path: str | Path, media_sha256: str,
                    input_version: int = 1, with_vision: bool = True, vlm_fn=None,
                    frames_dir: str | Path | None = None,
                    spoken_overrides: dict[int, str] | None = None,
                    scene_threshold: float = media.DEFAULT_SCENE_THRESHOLD,
                    min_segment_ms: int = DEFAULT_MIN_SEGMENT_MS) -> Breakdown:
    """跑完整条链路：ffprobe → 场景切分 → 转写 → 视觉观测 → 合成时间线。

    ``spoken_overrides`` 是**人工修正**（T16："人工修正一处口播识别"）：
    按 ASR 段序号覆盖文本。它只影响这一次构建的产物；
    "旧值不丢"由 ``store.correct_transcript`` 把原值写进 `corrected_from` 来保证。
    """
    path = Path(media_path)
    factory = _EvidenceFactory(reference_id)
    notes: list[str] = []

    # ---------------------------------------------------------- 1. 媒体层
    info = media.probe_streams(path)
    duration = int(info["duration_ms"])
    scenes = media.detect_scenes(path, threshold=scene_threshold)
    cuts = [c["at_ms"] for c in scenes.get("cuts", [])]
    if scenes.get("relaxed"):
        notes.append(
            f"场景切分退化：阈值 {scene_threshold} 下未找到切点，已放宽到 "
            f"{scenes.get('threshold')} 才切出 {len(cuts)} 个（attempts="
            f"{scenes.get('attempts')}）—— 放宽这件事**如实上报**，不静默换参")
    if not scenes.get("ok"):
        notes.append(f"场景切分失败：{scenes.get('error')}")

    # ---------------------------------------------------------- 2. 转写层
    tr = asr.transcribe(path)
    spoken = [{"start_ms": s.start_ms, "end_ms": s.end_ms, "text": s.text}
              for s in tr.segments]
    if spoken_overrides:
        for idx, text in spoken_overrides.items():
            if 0 <= idx < len(spoken):
                spoken[idx]["text"] = text
                spoken[idx]["corrected"] = True
        notes.append(f"本次构建应用了 {len(spoken_overrides)} 处人工口播修正（input_version={input_version}）")

    # ---------------------------------------------------------- 3. 切时间
    spans = contracts.merge_boundaries(
        duration_ms=duration, cuts_ms=cuts,
        speech_spans=[(s["start_ms"], s["end_ms"]) for s in spoken],
        min_segment_ms=min_segment_ms)

    # ---------------------------------------------------------- 4. 视觉观测
    frames_dir = Path(frames_dir) if frames_dir else (path.parent / "_p4_frames" / reference_id)
    vis = vision.observe_segments(path, spans, frames_dir=frames_dir, vlm_fn=vlm_fn,
                                  use_vlm=with_vision)
    obs_by_index = {o.index: o for o in vis.observations}

    # ---------------------------------------------------------- 5. 证据
    meta_text = json.dumps({
        "duration_ms": duration, "width": info["width"], "height": info["height"],
        "fps": info["fps"], "video_codec": info["video_codec"],
        "has_audio": info["has_audio"], "audio_codec": info["audio_codec"],
    }, ensure_ascii=False)
    ev_meta = factory.add("METADATA", 0, duration, str(path), meta_text, "ffprobe")

    # 转场：每个切点一条（并注明"转场类型未经确认"）
    for c in cuts:
        score = next((x.get("score") for x in scenes.get("cuts", []) if x["at_ms"] == c), None)
        factory.add(
            "TRANSITION", max(0, c - TRANSITION_WINDOW_MS), min(duration, c + TRANSITION_WINDOW_MS),
            str(path),
            f"检测到画面突变（scdet score={score}）；转场类型未经人工确认",
            "ffmpeg:scdet")
    del ev_meta  # 只用于登记（账簿负责保管），避免误以为下面还要手工拼装

    # 口播：每段一条；把每段按**中点**归到某个结构段
    spoken_by_span: dict[int, list[tuple[int, contracts.Evidence]]] = {}
    for si, s in enumerate(spoken):
        mid = (s["start_ms"] + s["end_ms"]) // 2
        span_i = next((i for i, (a, b) in enumerate(spans) if a <= mid < b), None)
        if span_i is None:
            span_i = len(spans) - 1
        producer = tr.producer_version or "faster-whisper:small"
        # note 里带上 ASR 段序号：人工修正（`spoken_overrides`）是按**ASR 段序号**索引的，
        # 不把序号落进证据里，事后就只能靠"猜第几条"去做修订 —— 那是个追溯断点。
        note = f"asr_index={si}" + ("；人工修正=是" if s.get("corrected") else "")
        ev = factory.add("SPOKEN", s["start_ms"], s["end_ms"], str(path),
                         s["text"], producer, note)
        spoken_by_span.setdefault(span_i, []).append((si, ev))

    # ---------------------------------------------------------- 6. 合成 segments
    segments: list[contracts.Segment] = []
    unresolved: list[contracts.Issue] = []
    claims_seen = False
    for i, (start, end) in enumerate(spans):
        seg_id = f"seg-{i + 1:02d}"
        obs = obs_by_index.get(i)
        sp = spoken_by_span.get(i, [])
        spoken_text = "".join(t for _si, e in sp for t in [e.text or ""])
        ev_ids: list[str] = []
        issues: list[contracts.Issue] = []
        uncertainties: list[str] = []

        scene_ev = factory.add("SCENE", start, end, str(path),
                               f"结构段 {i + 1}/{len(spans)}（{end - start}ms）", "rule:scene-merge")
        ev_ids.append(scene_ev.evidence_id)
        ev_ids += [e.evidence_id for _si, e in sp]

        onscreen_text = ""
        visual_desc = ""
        product_present = False
        if obs is not None and obs.observed:
            if obs.onscreen_text:
                onscreen_text = obs.onscreen_text
                ev_ids.append(factory.add(
                    "ONSCREEN_TEXT", start, end, obs.measures[0].path if obs.measures else str(path),
                    obs.onscreen_text, vis.producer_version,
                    note=("模型判为不易读" if obs.onscreen_text_legible is False else None)
                ).evidence_id)
            if obs.visual_description:
                visual_desc = obs.visual_description
                art = obs.measures[0].path if obs.measures else str(path)
                ev_ids.append(factory.add("VISUAL", start, end, art,
                                          obs.visual_description, vis.producer_version).evidence_id)
            if obs.product_present:
                product_present = True
                art = obs.measures[0].path if obs.measures else str(path)
                ev_ids.append(factory.add("PRODUCT", start, end, art,
                                          obs.material_guess or "画面内出现商品主体",
                                          vis.producer_version).evidence_id)
            if obs.uncertainty:
                uncertainties.append(obs.uncertainty)
        else:
            err = (obs.error if obs else vis.error) or "未取得画面观测"
            uncertainties.append(f"本段未取得画面观测（{err}）")
            issues.append(contracts.Issue(
                "VISION_UNAVAILABLE", f"第 {i + 1} 段未取得画面观测：{err}", seg_id))

        # 遮挡：**独立于模型**的判据。看不清 ⇒ 材质/细节不作事实判断。
        if obs is not None and obs.occluded is None:
            uncertainties.append("遮挡判定不可用（未取得画面度量）——细节是否可判读未知")
        elif obs is not None and obs.occluded:
            ratio = obs.dark_ratio or 0.0
            uncertainties.append(
                f"细节区近黑占比 {ratio:.3f} ≥ {contracts.OCCLUSION_DARK_RATIO}："
                "该段商品细节/材质**不作事实判断**")
            if obs.material_guess:
                uncertainties.append(
                    f"遮挡下画面材质描述（{obs.material_guess}）不可作为判断依据，需人工复核")
            issues.append(contracts.Issue(
                "OCCLUDED",
                f"第 {i + 1} 段细节区被大面积遮挡（近黑 {ratio:.3f}）⇒ 材质/细节不作判断",
                seg_id))

        # 口播主张 vs 画面观测：不一致 ⇒ 不作事实判断（T16 / T18）
        #
        # ⚠️ 比对用的是模型的 **`product_material_guess`**（"这件商品的材质看起来是什么"），
        # 而不是整段自由描述。实测教训（本批第一轮跑出来的）：A1 口播说"925 纯银"、
        # 画面也是银链，却因为**描述里提到了别的暖色物体（木地板/靠垫）**被判成"口播与画面冲突"
        # —— 假阳性会把冲突标记本身变成噪音，真冲突也就没人信了。
        # 另一条：**遮挡段不参与材质比对**。看不清还去判"冲突"，等于从一团黑里读出了结论。
        visual_material = None
        if obs is not None and obs.observed and obs.occluded is not True:
            visual_material = obs.material_guess
        conflict = contracts.material_conflict(spoken_text, visual_material)
        if conflict:
            uncertainties.append(conflict["detail"])
            issues.append(contracts.Issue("MATERIAL_CONFLICT", conflict["detail"], seg_id))

        benefits = contracts.claimed_benefits(spoken_text, onscreen_text)
        if benefits:
            claims_seen = True

        role = contracts.assign_role(
            index=i, total=len(spans), spoken_text=spoken_text,
            onscreen_text=onscreen_text, product_seen=product_present,
            has_evidence=bool(ev_ids))

        segments.append(contracts.Segment(
            segment_id=seg_id, start_ms=start, end_ms=end, spoken_text=spoken_text,
            onscreen_text=onscreen_text, visual_description=visual_desc, role=role,
            claimed_benefits=benefits, evidence_ids=tuple(ev_ids),
            uncertainties=tuple(uncertainties), issues=tuple(issues)))
        unresolved.extend(issues)

    # ---------------------------------------------------------- 7. 汇总未决事项
    if cuts:
        unresolved.append(contracts.Issue(
            "TRANSITION_TYPE_UNCONFIRMED",
            f"{len(cuts)} 个画面突变点只判定了'有切换'，未判定转场类型"
            f"（切点：{cuts[:8]}{'…' if len(cuts) > 8 else ''}），需人工确认"))
    if claims_seen:
        unresolved.append(contracts.Issue(
            "CLAIMS_ARE_REFERENCE_ONLY",
            "口播/屏上文字里的卖点是**参考视频的主张**，不得并入本店商品事实（T18）"))
    if tr.status == "NO_SPEECH":
        unresolved.append(contracts.Issue(
            "NO_SPEECH", "该片音轨存在但无可用人声（这是**成功**，不是转写失败）"))
    elif tr.status == "NO_AUDIO_TRACK":
        unresolved.append(contracts.Issue("NO_AUDIO_TRACK", "该片没有音频流"))
    elif tr.status == "FAILED":
        unresolved.append(contracts.Issue(
            "TRANSCRIPT_FAILED", f"转写器报错：{tr.error}（这是失败，不是'没人声'）"))
    if not vis.usable:
        unresolved.append(contracts.Issue(
            "VISION_UNAVAILABLE",
            f"画面观测整体状态 = {vis.status}（{vis.error or ''}）；"
            "画面侧证据为空，不得读作'画面里没有东西'"))

    for nt in list(tr.notes) + list(vis.notes):
        notes.append(nt)

    # ---------------------------------------------------------- 8. 状态与指纹
    if tr.succeeded and vis.usable:
        status = "DONE"
    elif (not tr.succeeded) and (not vis.usable):
        status = "FAILED"
    else:
        status = "PARTIAL"

    model_version = vis.producer_version
    input_hash = contracts.compute_input_hash(
        media_sha256=media_sha256, input_version=input_version,
        model_version=model_version, prompt_version=vis.prompt_version)
    producer_versions = {
        "asr": tr.producer_version, "vision": vis.producer_version,
        "prompt_version": vis.prompt_version, "scene_detector": "ffmpeg:scdet",
        "scene_threshold": scenes.get("threshold"),
        "scene_relaxed": bool(scenes.get("relaxed")),
        "scene_attempts": scenes.get("attempts"),
        "cuts": len(cuts),
        "role_basis": "rule", "role_rule": "p4-role-v1",
        "human_overrides": len(spoken_overrides or {}),
        "input_version": input_version,
    }

    evidence = factory.all()
    # 账本自校验：segments 引用的每个 id 都必须在账本里（漏一条即证据链断）
    known = {e.evidence_id for e in evidence}
    for seg in segments:
        missing = [eid for eid in seg.evidence_ids if eid not in known]
        if missing:
            raise AssertionError(f"{seg.segment_id} 引用了账本里不存在的证据：{missing}")

    return Breakdown(reference_id=reference_id, duration_ms=duration, status=status,
                     transcript_status=tr.status, transcript_error=tr.error,
                     vision_status=vis.status, vision_error=vis.error,
                     segments=tuple(segments), unresolved=tuple(unresolved),
                     evidence=evidence, producer_versions=producer_versions,
                     input_hash=input_hash, model_version=model_version,
                     prompt_version=vis.prompt_version, notes=tuple(notes))
