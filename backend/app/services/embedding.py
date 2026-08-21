"""语义向量：ollama BGE-M3 本地嵌入（PRD 6.2.1，1024 维）。

仅本地推理，数据不出本机。检索在 PostgreSQL 侧用 pgvector 余弦距离。
"""
import json
import urllib.request

from .. import config


def embed_texts(texts: list[str]) -> list[list[float]] | None:
    """批量文本嵌入。返回 N×1024 向量；ollama 不可用时返回 None。"""
    if not texts:
        return []
    body = json.dumps({"model": config.OLLAMA_EMBED_MODEL, "input": texts}).encode("utf-8")
    req = urllib.request.Request(
        config.OLLAMA_BASE + "/api/embed", data=body,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return data.get("embeddings") or []
    except Exception:
        return None


def embed_text(text: str) -> list[float] | None:
    res = embed_texts([text])
    return res[0] if res else None


def asset_to_text(tags: dict, filename: str = "") -> str:
    """素材的语义描述（标签组合 + 文件名），用于向量检索索引。"""
    parts = []
    if filename:
        parts.append(filename)
    for layer in ("A", "B", "C", "D", "E"):
        layer_tags = (tags or {}).get(layer, [])
        if layer_tags:
            parts.append("、".join(layer_tags))
    return " ".join(parts)
