"""本地确定性 embedding（N6 知识库入库用）

不依赖外部 embedding 服务：对文本做中文分词（按字符 n-gram 近似）+ 词哈希
映射到固定维度向量，做 L2 归一化。目的是在本地把知识入库、并保证入库一致性，
语义检索（M1 RAG）可后续复用该向量做余弦相似度；外部 embedding 接入后
只需替换 `_embed_raw` 即可，入库/检索口径不变。
"""
from __future__ import annotations

import hashlib
import re

_DIM = 64


def _tokens(text: str) -> list[str]:
    """极简中文/数字 token 化：去标点、小写、按字符与 2-gram 切分。"""
    text = (text or "").lower()
    text = re.sub(r"[\s\W]+", "", text)  # 去空白与标点
    if not text:
        return []
    toks = list(text)                       # 单字
    toks += [text[i:i + 2] for i in range(len(text) - 1)]  # 2-gram
    return toks


def embed(text: str) -> list[float]:
    """返回 L2 归一化的 _DIM 维向量（本地确定性）。"""
    vec = [0.0] * _DIM
    for tok in _tokens(text):
        h = hashlib.md5(tok.encode("utf-8")).digest()
        idx = int.from_bytes(h[:4], "big") % _DIM
        sign = 1.0 if (h[4] & 1) == 0 else -1.0
        vec[idx] += sign
    norm = sum(v * v for v in vec) ** 0.5
    if norm > 0:
        vec = [v / norm for v in vec]
    return vec


def cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(y * y for y in b) ** 0.5
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)
