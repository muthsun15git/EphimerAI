"""In-memory hybrid index for one user: dense vectors plus BM25, fused with RRF.

Dense search finds paraphrases ("revenue" vs "turnover"); BM25 finds exact terms
(part numbers, names, error codes) that embeddings blur. Reciprocal Rank Fusion
combines the two rankings without needing comparable scores. The index lives in
memory, so it works on any database; a personal corpus of ~100k chunks is
roughly 200 MB.
"""

import math
import re
from collections import Counter
from dataclasses import dataclass

import numpy as np

_TOKEN = re.compile(r"[a-z0-9]+(?:[._-][a-z0-9]+)*")
_STOP = frozenset(
    "a an and are as at be but by for from has have in is it its of on or that the this to was were will with "
    "you your we our they their not no do does did can could should would".split()
)
RRF_K = 60


def tokenize(text: str) -> list[str]:
    toks = []
    for t in _TOKEN.findall(text.lower()):
        parts = [t] + (re.split(r"[._-]", t) if re.search(r"[._-]", t) else [])  # "inv-2041" matches "inv" and "2041" too
        for p in parts:
            if p and p not in _STOP:
                toks.append(p[:-1] if len(p) > 3 and p.endswith("s") and not p.endswith("ss") else p)
    return toks


@dataclass
class Entry:
    chunk_id: int
    doc_id: str
    text: str  # what BM25 sees: context + text
    vector: np.ndarray  # normalised float32


class HybridIndex:
    K1, B = 1.2, 0.75

    def __init__(self, entries: list[Entry]):
        self.entries = entries
        self.matrix = np.vstack([e.vector for e in entries]).astype(np.float32) if entries else np.zeros((0, 1), np.float32)
        self._tf = [Counter(tokenize(e.text)) for e in entries]
        self._len = np.array([sum(c.values()) for c in self._tf], dtype=np.float32)
        self._avg = float(self._len.mean()) if len(entries) else 1.0
        df: Counter[str] = Counter()
        for c in self._tf:
            df.update(c.keys())
        n = len(entries)
        self._idf = {t: math.log(1 + (n - d + 0.5) / (d + 0.5)) for t, d in df.items()}
        self._postings: dict[str, list[int]] = {}
        for i, c in enumerate(self._tf):
            for t in c:
                self._postings.setdefault(t, []).append(i)

    def __len__(self) -> int:
        return len(self.entries)

    def dense(self, qvec: np.ndarray, k: int, allowed: np.ndarray | None = None) -> list[int]:
        if not len(self):
            return []
        scores = self.matrix @ qvec.astype(np.float32)
        if allowed is not None:
            scores = np.where(allowed, scores, -np.inf)
        top = np.argsort(-scores)[:k]
        return [int(i) for i in top if np.isfinite(scores[i])]

    def bm25(self, query: str, k: int, allowed: np.ndarray | None = None) -> list[int]:
        scores: dict[int, float] = {}
        for term in set(tokenize(query)):
            idf = self._idf.get(term)
            if idf is None:
                continue
            for i in self._postings[term]:
                if allowed is not None and not allowed[i]:
                    continue
                tf = self._tf[i][term]
                denom = tf + self.K1 * (1 - self.B + self.B * self._len[i] / self._avg)
                scores[i] = scores.get(i, 0.0) + idf * tf * (self.K1 + 1) / denom
        return [i for i, _ in sorted(scores.items(), key=lambda kv: -kv[1])[:k]]

    def mask(self, doc_ids: set[str] | None) -> np.ndarray | None:
        if doc_ids is None:
            return None
        return np.array([e.doc_id in doc_ids for e in self.entries], dtype=bool)


def rrf(rankings: list[tuple[list[int], float]]) -> list[tuple[int, float]]:
    """Reciprocal Rank Fusion over (ranking, weight) pairs; returns (index, score) best first."""
    fused: dict[int, float] = {}
    for ranking, weight in rankings:
        for rank, idx in enumerate(ranking):
            fused[idx] = fused.get(idx, 0.0) + weight / (RRF_K + rank + 1)
    return sorted(fused.items(), key=lambda kv: -kv[1])
