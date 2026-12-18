"""Reference data, malformed input regressions and scoring checks."""
import json
import unittest
from unittest.mock import patch

from app.ai.evaluate import ROOT, load, predict, score, validate
from app.ai.classification import Classification, INSTRUCTIONS


class DatasetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.samples, cls.cases = load()

    def test_coverage(self):
        self.assertGreaterEqual(len(self.samples), 50)
        for name in ("category", "priority", "severity"):
            values = {getattr(c, "expected_" + name) for c in self.cases.values()}
            self.assertEqual(values, set(Classification.model_json_schema()["properties"][name]["enum"]))
        for field in ("labels", "comments"):
            self.assertTrue(any(getattr(row, field) for row in self.samples.values()))
        self.assertTrue(any(row.body is None for row in self.samples.values()))

    def test_invalid_records(self):
        sample = self.samples[101].model_dump()
        case = self.cases[101].model_dump()
        for field, invalid in dict(title=" ", body={}, comments=123, labels=[None],
                                   issue_number=True).items():
            with self.subTest(field=field), self.assertRaises(ValueError):
                validate([sample | {field: invalid}], [case])
        for field, invalid in dict(expected_category="typo", expected_priority="important",
                                   expected_severity="severe", expected_reason=" ",
                                   expected_labels=["Bug", "bug"]).items():
            with self.subTest(field=field), self.assertRaises(ValueError):
                validate([sample], [case | {field: invalid}])
        for lo, hi in [(False, True), (0, True), (1, 0), (-1, 1), (0, 2), (0, float("nan"))]:
            with self.subTest(lo=lo, hi=hi), self.assertRaises(ValueError):
                validate([sample], [case | {"expected_confidence": {"min": lo, "max": hi}}])
        for field in case.keys() - {"notes"}:
            with self.subTest(missing=field), self.assertRaises(ValueError):
                validate([sample], [{k: v for k, v in case.items() if k != field}])
        for field in sample:
            with self.subTest(missing=field), self.assertRaises(ValueError):
                validate([{k: v for k, v in sample.items() if k != field}], [case])

    def test_invalid_collections(self):
        a, b = self.samples[101].model_dump(), self.cases[101].model_dump()
        for inputs, refs in [([], []), ([a, a], [b]), ([a], [b, b]),
                             ([a], [b | {"issue_number": 2}])]:
            with self.assertRaises(ValueError):
                validate(inputs, refs)

    def test_pairs(self):
        data = json.loads((ROOT / "duplicate_cases.json").read_text(encoding="utf-8"))
        seen = set()
        self.assertEqual({row["expected_duplicate"] for row in data}, {True, False})
        for row in data:
            pair = frozenset([row["left"], row["right"]])
            self.assertEqual(len(pair), 2)
            self.assertLessEqual(pair, self.samples.keys())
            self.assertNotIn(pair, seen)
            self.assertIs(type(row["expected_duplicate"]), bool)
            self.assertTrue(row["reason"].strip())
            seen.add(pair)

    def test_prediction_metrics(self):
        cases = {101: self.cases[101]}
        result = dict(category="feature", priority="high", severity="major",
                      confidence=0.2, labels=["high-priority", "bug"], reason="Example")
        row = {"issue_number": 101, "result": result}
        metrics = score(cases, [row])
        self.assertEqual(metrics["match_fraction"], dict(category=0, priority=1,
                         severity=1, labels=1, confidence=0))
        for rows in ([], [row, row], [row | {"issue_number": 2}]):
            with self.assertRaises(ValueError):
                score(cases, rows)

    def test_prompt_matches_runtime(self):
        prompt = (ROOT / "ai_prompts.md").read_text(encoding="utf-8")
        self.assertIn(INSTRUCTIONS.strip(), prompt)


class EvaluationTests(unittest.IsolatedAsyncioTestCase):
    async def test_no_expected_data_in_model_input(self):
        samples, _ = load()
        with patch("app.ai.ollama_provider.classify") as call:
            call.return_value = Classification(category="unknown", priority="unknown",
                severity="unknown", labels=[], confidence=0.2, reason="Missing details")
            rows = await predict({145: samples[145]}, "test")
            self.assertEqual(rows[0]["issue_number"], 145)
            self.assertEqual(call.await_args.args[1], dict(title="fix a problem", body=None, comments=[]))
