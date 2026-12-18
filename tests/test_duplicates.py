"""Offline evaluation using the project duplicate pairs."""
import json
import unittest
from pathlib import Path

from app.duplicate_detection.detector import detect
from app.embeddings.index import Document, Snapshot
from app.embeddings.vectors import normalize, terms

DATA = Path(__file__).resolve().parents[1] / "research"


def document(number: int, text: str) -> Document:
    return Document(number, number, text.splitlines()[0], "open", "", text, "")


def snapshot(docs: list[Document]) -> Snapshot:
    return Snapshot(docs, {d.id: terms(d.text) for d in docs})


def evaluate() -> dict[str, int]:
    rows = json.loads((DATA / "sample_issues.json").read_text(encoding="utf-8"))
    pairs = json.loads((DATA / "duplicate_cases.json").read_text(encoding="utf-8"))
    docs = {r["issue_number"]: document(r["issue_number"], "\n\n".join(
        normalize(t) for t in [r["title"], r["body"], *r["comments"]] if t)) for r in rows}
    data = snapshot(list(docs.values()))
    counts = {"tp": 0, "fp": 0, "tn": 0, "fn": 0}
    for pair in pairs:
        matches = detect(data, docs[pair["left"]], lexical=True, threshold=0.30, state="all", limit=5)
        found = any(c.issue_number == pair["right"] for c in matches)
        counts[("t" if found == pair["expected_duplicate"] else "f") + ("p" if found else "n")] += 1
    return counts


class DuplicateTests(unittest.TestCase):
    def test_labeled_pairs(self):
        counts = evaluate()
        self.assertEqual(counts["fp"], 0)
        self.assertGreaterEqual(counts["tp"], 3)

    def test_identical_and_vague(self):
        for text, expected in [("Crash while opening editor", [2]), ("fix a problem", [])]:
            docs = [document(n, text) for n in [1, 3, 2]]
            matches = detect(snapshot(docs), docs[0], lexical=True, threshold=1, state="all", limit=1)
            self.assertEqual([c.issue_number for c in matches], expected)
            if matches:
                self.assertEqual(matches[0].evidence, "identical_text")


if __name__ == "__main__":
    print(evaluate())
