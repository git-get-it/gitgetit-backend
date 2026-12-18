"""Rank possible duplicates within one account-scoped repository snapshot."""
import math
import re
from typing import Literal

from pydantic import BaseModel

from app.embeddings import index, vectors

_GENERIC = frozenset("""
a an and are as at be been but by can could do does for from had has have i if in into is it its
me my not of on or our should that the their then there these this to was we when will with would
app application bug broken error fix issue need needs nothing please problem properly something
things working works wrong just every time now any
""".split())


def terms(text: str) -> set[str]:
    return {word for word in re.findall(r"\w+", text.casefold())
            if len(word) > 1 and word not in _GENERIC}


def word_form(word: str) -> str:
    # Keep short identifiers intact while matching common English inflections.
    return re.sub(r"(?<=....)(?:s|ing|ed)$", "", word)


Evidence = Literal["identical_text", "term_similarity", "word_form_overlap", "semantic_similarity"]


class Candidate(BaseModel):
    issue_number: int
    title: str
    html_url: str
    state: str
    similarity: float
    evidence: Evidence
    shared_terms: list[str]


def detect(snapshot: index.Snapshot, source: index.Document, *, lexical: bool,
           threshold: float, state: str, limit: int) -> list[Candidate]:
    source_terms = terms(source.text)
    if not source_terms:
        return []
    source_forms = {word_form(w) for w in source_terms} if lexical else set[str]()
    score_fn = vectors.sparse_scores if lexical else vectors.dense_scores
    scores = score_fn([snapshot.vectors[d.id] for d in snapshot.documents], snapshot.vectors[source.id])
    candidates: list[Candidate] = []
    for doc, score in zip(snapshot.documents, scores, strict=True):
        if doc.id == source.id or (state != "all" and doc.state != state):
            continue
        identical = doc.text.casefold() == source.text.casefold()
        other = terms(doc.text)
        shared = source_terms & other
        if not other:
            continue
        evidence: Evidence
        if identical:
            score, evidence = 1.0, "identical_text"
        elif lexical:
            evidence = "term_similarity"
            forms = {word_form(w) for w in other}
            overlap = source_forms & forms
            if len(overlap) >= 3:
                similarity = len(overlap) / math.sqrt(len(forms) * len(source_forms))
                if similarity >= 0.35 and similarity > score:
                    score, evidence = similarity, "word_form_overlap"
                    shared = {w for w in source_terms if word_form(w) in overlap}
            if not shared:
                continue
        else:
            evidence = "semantic_similarity"
        if score <= 0 or score < threshold:
            continue
        candidates.append(Candidate(
            issue_number=doc.number, title=doc.title, html_url=doc.html_url,
            state=doc.state, similarity=round(score, 7),
            evidence=evidence,
            shared_terms=sorted(shared, key=lambda term: (-len(term), term))[:6],
        ))
    candidates.sort(key=lambda item: (-item.similarity, item.evidence != "identical_text", item.issue_number))
    return candidates[:limit]
