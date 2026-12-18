"""Batch long documents and combine normalized chunk vectors by length."""
from collections.abc import Awaitable, Callable, Iterator
from itertools import batched

from pydantic import TypeAdapter, ValidationError

from app.embeddings.vectors import VectorError, pack, unit

_BATCH = 16
_CHARS = 1400
_vectors = TypeAdapter(list[list[float]])


def chunks(text: str) -> Iterator[str]:
    start = 0
    while start < len(text):
        end = min(start + _CHARS, len(text))
        if end < len(text):
            split = text.rfind(" ", start + _CHARS // 2, end)
            if split != -1:
                end = split + 1
        yield text[start:end]
        start = end


async def pooled(texts: list[str], fetch: Callable[[list[str]], Awaitable[object]]) -> list[bytes]:
    parts = ((i, chunk) for i, text in enumerate(texts) for chunk in chunks(text))
    sums: list[list[float]] = [[] for _ in texts]
    size = None
    for batch in batched(parts, _BATCH):
        data = await fetch([text for _, text in batch])
        try:
            rows = _vectors.validate_python(data, strict=True)
        except ValidationError:
            raise VectorError("Malformed embedding response.") from None
        if len(rows) != len(batch):
            raise VectorError("Provider returned the wrong number of embeddings.")
        for (index, text), row in zip(batch, rows, strict=True):
            if size is None:
                size = len(row)
            if len(row) != size:
                raise VectorError("Inconsistent embedding dimensions.")
            values = unit(row)
            if not sums[index]:
                sums[index] = [0.0] * size
            for j, value in enumerate(values):
                sums[index][j] += len(text) * value
    return [pack(values) for values in sums]
