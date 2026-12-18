"""Sparse TF-IDF and dense vector math. All ranking uses cosine similarity."""
import json
import math
import re
import struct
import unicodedata
from collections import Counter

from pydantic import TypeAdapter, ValidationError


class VectorError(ValueError):
    """An unusable model response or incompatible stored vector."""


def normalize(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).split())


# Store term frequencies, so every query can use current repository-wide IDF
# without re-tokenizing unchanged issues when other documents change.
_counts = TypeAdapter(dict[str, int])
_stop = frozenset("a an and are as at be by for from i in is it of on or that the this to when with".split())


def terms(text: str) -> bytes:
    tokens = re.findall(r"\w+(?:[.-]\w+)*", normalize(text).casefold())
    counts = Counter(token for token in tokens if token not in _stop)
    return json.dumps(counts, ensure_ascii=False, separators=(",", ":")).encode()


def sparse_scores(vectors: list[bytes], query: bytes) -> list[float]:
    try:
        documents = [_counts.validate_json(blob, strict=True) for blob in vectors]
    except ValidationError:
        raise VectorError("Invalid stored term counts. Force a rebuild.") from None
    frequencies: Counter[str] = Counter()
    for document in documents:
        frequencies.update(document.keys())

    def weigh(counts: dict[str, int]) -> dict[str, float]:
        if any(count <= 0 for count in counts.values()):
            raise VectorError("Invalid stored term counts. Force a rebuild.")
        weights = {
            term: (1 + math.log(count)) * (1 + math.log((1 + len(documents)) / (1 + frequencies[term])))
            for term, count in counts.items()
        }
        norm = math.sqrt(sum(value * value for value in weights.values()))
        return {term: value / norm for term, value in weights.items()}

    target = weigh(_counts.validate_json(query, strict=True))
    return [sum(value * target.get(term, 0.0) for term, value in weigh(doc).items())
            for doc in documents]


def unit(values: list[float]) -> list[float]:
    if not 1 <= len(values) <= 16384:
        raise VectorError("Invalid embedding size.")
    norm = math.hypot(*values)
    if not math.isfinite(norm) or norm == 0:
        raise VectorError("Invalid embedding values.")
    return [v / norm for v in values]


def pack(values: list[float]) -> bytes:
    return struct.pack(f"<{len(values)}f", *unit(values))


def dense_scores(vectors: list[bytes], query: bytes) -> list[float]:
    if not query or len(query) % 4 or len(query) > 65536:
        raise VectorError("Invalid stored embedding.")
    layout = struct.Struct(f"<{len(query) // 4}f")
    target = unit(list(layout.unpack(query)))
    scores: list[float] = []
    for vector in vectors:
        if len(vector) != len(query):
            raise VectorError("Embedding dimensions changed. Force a rebuild.")
        values = unit(list(layout.unpack(vector)))
        score = math.sumprod(target, values)
        scores.append(max(-1.0, min(1.0, score)))
    return scores
