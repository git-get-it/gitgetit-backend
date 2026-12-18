"""Validate reference data and score classification predictions without reading live issues."""
import argparse
import asyncio
import json
from pathlib import Path
from typing import Annotated, TypedDict

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter, model_validator

from app.ai.classification import Classification, INSTRUCTIONS
from app.ai.provider import IssueContent

ROOT = Path(__file__).resolve().parents[2] / "research"
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Number = Annotated[int, Field(gt=0)]
Score = Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]


class Record(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class Sample(Record):
    issue_number: Number
    title: Text
    body: str | None
    comments: list[Text | None]
    labels: list[Text]


class Bounds(Record):
    min: Score
    max: Score

    @model_validator(mode="after")
    def ordered(self):
        if self.min > self.max:
            raise ValueError("Inverted confidence range")
        return self


class Case(Record):
    issue_number: Number
    expected_category: Text
    expected_priority: Text
    expected_severity: Text
    expected_labels: list[Text]
    expected_reason: Text
    expected_confidence: Bounds
    notes: Text | None = None

    @model_validator(mode="after")
    def contract(self):
        check_unique(self.expected_labels)
        Classification.model_validate({
            name: self.expected_confidence.min if name == "confidence" else getattr(self, "expected_" + name)
            for name in Classification.model_fields
        }, strict=True)
        return self


def check_unique(labels: list[str]) -> None:
    if len({s.casefold() for s in labels}) != len(labels):
        raise ValueError("Repeated label")


class Prediction(Record):
    issue_number: Number
    result: Classification


class Metrics(TypedDict):
    count: int
    match_fraction: dict[str, float]
    mismatched_issues: dict[str, list[int]]


class PredictionRow(TypedDict):
    issue_number: int
    result: dict[str, object]


Dataset = tuple[dict[int, Sample], dict[int, Case]]


def indexed[T: Sample | Case | Prediction](
    adapter: TypeAdapter[list[T]], data: object
) -> dict[int, T]:
    rows = adapter.validate_python(data, strict=True)
    result = {row.issue_number: row for row in rows}
    if not rows or len(rows) != len(result):
        raise ValueError("Expected nonempty data with unique issue numbers")
    return result


def validate(samples: object, cases: object) -> Dataset:
    inputs = indexed(TypeAdapter(list[Sample]), samples)
    references = indexed(TypeAdapter(list[Case]), cases)
    if inputs.keys() != references.keys():
        raise ValueError("Sample and expected issue IDs differ")
    for sample in inputs.values():
        check_unique(sample.labels)
    return inputs, references


def load() -> Dataset:
    return validate(*(json.loads((ROOT / name).read_text(encoding="utf-8"))
                      for name in ("sample_issues.json", "classification_cases.json")))


def score(cases: dict[int, Case], predictions: object) -> Metrics:
    results = indexed(TypeAdapter(list[Prediction]), predictions)
    if results.keys() != cases.keys():
        raise ValueError("Supply one prediction for every reference issue")
    fields = ("category", "priority", "severity", "labels", "confidence")
    failures: dict[str, list[int]] = {name: [] for name in fields}
    for number, case in cases.items():
        result = results[number].result
        for field in ("category", "priority", "severity"):
            if getattr(result, field) != getattr(case, "expected_" + field):
                failures[field].append(number)
        if set(result.labels) != set(case.expected_labels):
            failures["labels"].append(number)
        if not case.expected_confidence.min <= result.confidence <= case.expected_confidence.max:
            failures["confidence"].append(number)
    return {"count": len(cases), "match_fraction": {
        name: 1 - len(ids) / len(cases) for name, ids in failures.items()
    }, "mismatched_issues": failures}


async def predict(samples: dict[int, Sample], model: str, provider: str = "ollama") -> list[PredictionRow]:
    if provider == "ollama":
        from app.ai.ollama_provider import classify
        call = lambda issue: classify(model, issue)
    else:
        from app.ai import claude_provider, gemini_provider, openai_provider, openrouter_provider
        from app.auth.credentials import load

        providers = {
            "openai": openai_provider,
            "gemini": gemini_provider,
            "claude": claude_provider,
            "openrouter": openrouter_provider,
        }
        adapter = providers[provider]
        record = load()
        account_id = record.get("account_id") if record else None
        if not account_id:
            raise RuntimeError("Verify your GitHub account with GET /auth/github/me first.")
        key = adapter.load_key(account_id)
        call = lambda issue: adapter.classify(
            key=key, model=model, instructions=INSTRUCTIONS, issue=issue, schema=Classification
        )

    rows: list[PredictionRow] = []
    for number, sample in samples.items():
        issue = IssueContent(title=sample.title, body=sample.body, comments=sample.comments.copy())
        result = await call(issue)
        rows.append({"issue_number": number, "result": result.model_dump()})
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--predictions", type=Path)
    source.add_argument("--ollama", metavar="INSTALLED_MODEL")
    source.add_argument("--model", metavar="MODEL_ID")
    parser.add_argument("--provider", choices=("ollama", "openai", "gemini", "claude", "openrouter"), default="ollama")
    args = parser.parse_args()
    samples, cases = load()
    if args.predictions:
        rows = json.loads(args.predictions.read_text(encoding="utf-8"))
    elif args.ollama:
        rows = asyncio.run(predict(samples, args.ollama, "ollama"))
    else:
        rows = asyncio.run(predict(samples, args.model, args.provider))
    print(json.dumps(score(cases, rows), indent=2))


if __name__ == "__main__":
    main()
