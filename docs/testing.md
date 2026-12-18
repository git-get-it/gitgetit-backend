# Testing the backend

Activate `.venv` and run these commands from the backend directory.
The classification checks use Python unittest and the same Pydantic contract as
the application. No separate pytest installation is needed for these checks.

```sh
python -m unittest -v tests.test_triage tests.test_persistence tests.test_search
python -m unittest discover -s tests -p test_classification.py -v
python -m unittest discover -s tests -p test_validation.py -v
python -m unittest discover -s tests -p test_github.py -v
python -m unittest discover -s tests -p test_ollama.py -v
python -m unittest discover -s tests -p test_claude.py -v
python -m unittest discover -s tests -p test_gemini.py -v
python -m unittest discover -s tests -p test_openrouter.py -v
```

For an isolated test environment without a GitHub App, set the process environment
variable `GITHUB_CLIENT_ID` to a dummy value such as `offline-tests` before importing
the FastAPI app. Remove it before live use. Tests use synthetic credentials,
temporary databases and simulated provider responses.

## Reference data

- `research/sample_issues.json` contains 50 synthetic issues numbered 101 through 150.
- `research/classification_cases.json` pairs each issue with expected fields, a confidence interval and a reference explanation.
- `research/duplicate_cases.json` contains six likely matches and six distinct or insufficiently supported pairs.

Validation checks nonempty collections, one-to-one IDs, field types, unique labels,
confidence bounds, the production output schema and coverage of each enum.
Regression tests exercise missing keys, invalid types and empty inputs. Pair tests
verify references and uniqueness. A valid pair file does not measure a detector.
The prompt consistency test checks the runtime instructions against section 2
of `research/ai_prompts.md`. Update both together.

## Score actual predictions

To run a local evaluation, start Ollama and replace the placeholder with a local
model tag. This runs 50 sequential classifications using only synthetic titles,
descriptions and comments. The model never receives reference answers.

```sh
python -m app.ai.evaluate --ollama installed-model:tag
```

Alternatively, score an existing UTF-8 JSON file.

```sh
python -m app.ai.evaluate --predictions predictions.json
```

Supply an array with exactly one entry for each issue. Here is one example entry.

```json
{
  "issue_number": 145,
  "result": {
    "category": "unknown",
    "priority": "unknown",
    "severity": "unknown",
    "labels": [],
    "confidence": 0.2,
    "reason": "No affected component or symptom is described."
  }
}
```

The report shows separate match fractions and mismatched issue numbers for
category, priority, severity, exact label sets (order ignored), and inclusion
in the expected confidence range. Explanations must be nonempty. Review their
meaning manually. Confidence range agreement does not establish calibration.
Record the model tag, prompt revision and dataset revision with any reported score.

The examples are a small synthetic regression set, with intentionally similar
issues. Do not report checks against the reference answers themselves as model
accuracy. Use independently reviewed held-out examples for generalization claims.

## Search checks

`tests.test_search` exercises real TF-IDF ranking, temporary SQLite databases
and a simulated Ollama HTTP server. It needs no model downloads. To check a
real embedding model, use a synced repository with several issues. Run the
embeddings endpoint twice with the same installed embedding tag. The second
run should show zero generated vectors. Search by issue number and verify
that the source is absent. Edit one body or comment, sync again and expect
one changed vector on refresh. Compare a paraphrased query against keyword
search to evaluate relevance separately from cache correctness.

### Duplicate detection

From the backend directory, run `python -m tests.test_duplicates` to compare
the top five offline suggestions per source against the labeled pairs.
The six positive and six negative pairs are a development set used to
adjust matching. Unlabeled candidates do not count toward these results.
The current offline baseline finds three positive pairs and rejects all
six negatives. Missed pairs include paraphrases such as #101 and #110.
Evaluate new models on separate labeled issues before choosing a threshold.

Run `python -m unittest tests.test_duplicates tests.test_search` for endpoint,
ranking, cache, access and mocked embedding tests.

### Command previews

Run `python -m unittest tests.test_commands` for the research prompt and
flowchart examples, stale classification handling, local ranking, status
and number filters, account isolation and rejection of unscoped close requests.
The tests use a temporary database and make no GitHub changes.

## Workspace regression checks

Run `python -m unittest tests.test_workspace tests.test_actions` from backend.
The tests use temporary storage and mocked external calls. For a read-only
smoke test, sync a test repository and compare POST /filter, /analytics and
/export/json using the same state filter. Preview reopening closed issues and
check the returned numbers against the filter. Stop before confirmation to
avoid changing GitHub. Schedules default to disabled.

Scheduled rule tests in tests.test_actions mock the sync and GitHub clients.
They check explicit opt-in, persisted last-run times, stale issue rejection,
and at-most-once attempts across schedule replacements. tests.test_workspace
checks provider, model and confidence filtering with local saved results.
