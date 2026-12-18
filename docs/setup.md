# Backend setup

Run all commands from the backend directory. The backend has been tested with Python 3.14.
Node.js is only needed for the separate frontend.

## Create the environment

On Windows PowerShell run

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

On macOS or Linux run

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
```

Use an interactive desktop session with Windows Credential Manager, macOS Keychain
or an unlocked Linux Secret Service. Login requires a working OS vault.

## Configure the GitHub App

Create or edit `app/.env`. Preserve existing settings when upgrading.

```dotenv
GITHUB_CLIENT_ID=replace_with_your_client_id
GITHUB_APP_SLUG=issue-auto-triage
```

Use the registered app's client ID and slug. Enable Device Flow. Enable expiring
user tokens for automatic rotation. Grant Metadata read access and Issues read
and write access for the planned maintainer actions. The current sync only reads
GitHub. This flow uses no client secret, private key or callback URL.

## Desktop backend

Run `python desktop_backend.py` for a single loopback server. For a native
build, install PyInstaller in the backend virtual environment and run
`python build_backend.py` from this folder on each target OS. Distribute the
whole `dist/issue-triage-api` directory. Launch `issue-triage-api` (.exe on
Windows) with GITHUB_CLIENT_ID in the process environment. The build does
not copy app/.env. Wait for GET /health on 127.0.0.1 port 8000 before using
the API. Desktop process management belongs to the Electron application.

## Setup checks

GET /github/repositories reports app_issues_permission and user_can_triage
for each repository. Null means GitHub omitted the required metadata.
Read-only grants block writes. GitHub makes the final decision for each action.

After saving the key, POST /ai/providers/check with the classification body,
for example `{"provider":"openai","model":"gpt-4o-mini","confirm_send_to_openai":true}`
or `{"provider":"ollama","model":"deepseek-r1:7b"}`. A successful classification
of a fixed example returns status ready. This uses no repository data and saves
no prediction. Cloud providers may charge for this request.

GitHub GET requests retry transient network errors and selected server errors
twice with backoff. A numeric Retry-After up to five seconds is honored inline.
Longer rate limits return 429 to the caller. Writes are never replayed automatically.

## Start FastAPI

```sh
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```

Use one worker. Open [Swagger UI](http://127.0.0.1:8000/docs) on the same origin.
Keep the service on loopback. The desktop API trusts local processes. Its host
and browser origin checks do not authenticate local programs. Use a trusted
desktop bridge for a separate frontend. Avoid publishing logs containing flow IDs.

1. Check `GET /health`. This checks startup, not GitHub connectivity.
2. Run `POST /auth/github/login`, open the GitHub verification URL and enter the displayed user code.
3. Poll `GET /auth/github/status/{flow_id}` at the returned interval until connected.
   The status request completes the token exchange. Restarting during login clears pending flows.
4. Run `GET /auth/github/me` to associate the session with the GitHub account.
5. Check `GET /github/installations`. If empty, install the app on a test repository
   using the returned install URL. Organization approval may be required.
6. Run `GET /github/repositories`, then `POST /github/repos/{owner}/{repo}/sync`.
   This manually refreshes open and closed issues, labels and comments.
7. Use `GET /cache/repositories` and `GET /cache/repositories/{repository_id}/issues`.
   Use the numeric repository ID. The comments route takes the issue number.

## Persistence and troubleshooting

FastAPI creates and migrates the SQLite database during startup. The default paths are

- Windows — `%LOCALAPPDATA%\IssueAutoTriage\cache.sqlite3`
- macOS — `~/Library/Application Support/IssueAutoTriage/cache.sqlite3`
- Linux — `$XDG_DATA_HOME/IssueAutoTriage/cache.sqlite3`, defaulting to `~/.local/share/IssueAutoTriage/cache.sqlite3`

The cache may contain private issue text. SQLite is not encrypted by the app.
Protect the OS account and backups. Logout clears the local GitHub login but
leaves cached data, separate provider keys and GitHub authorizations in place.
Cached reads require a locally valid session. If it expires, reconnect to the
network and call `GET /auth/github/session` to attempt refresh. If necessary,
repeat login. A 409 during sync can indicate changed or incomplete upstream data.
Retry after updates settle. A 503 during login can indicate a locked vault.

## Classification

Provider keys belong in the OS vault. Keep them out of source files, request
bodies and logs. For local inference, start Ollama and check `GET /ai/ollama/models`.
Use an installed local text model with structured output support. Send the following
body to `POST /ai/repositories/{repository_id}/issues/{issue_number}/classify`,
replacing the model placeholder.

```json
{"provider":"ollama","model":"installed-model:tag"}
```

Cloud classification sends the cached title, body and comment text to a third
party and can incur charges. Obtain permission before sharing private data.
Classification saves suggestions locally without changing GitHub. On startup,
migration v002 adds the classifications table to the existing SQLite cache.
Results can contain private details and remain after logout, like cached issues.

Use `GET /ai/repositories/{repository_id}/issues/{issue_number}/classifications`
to read the latest successful result for each provider and model, newest first.
An empty list means the cached issue has no saved results. The `stale` flag
compares the saved input with the last synced title, body, ordered comments,
prompt and schema. Sync first to pick up changes on GitHub.

Repeat the same POST to reuse a current result. The response header
`X-Classification-Cache` shows `HIT` for reuse or `MISS` for new inference.
Append `?force=true` to rerun, including after replacing a model under the same tag.
A failed rerun preserves the last success. A 409 for changed issue content means
the result was discarded during a concurrent sync. Retry on the updated issue.
Removing an issue from the cache also removes its saved results.

See [testing.md](testing.md) for offline checks and model evaluation.

## Background triage

Use one backend process per SQLite file. Sync the repository first. Jobs classify
cached issues and never edit GitHub. Migration v004 records the provider for
each job. Existing v003 jobs retain their original Ollama model and provider.

In Swagger, open `POST /ai/repositories/{repository_id}/triage/jobs`, enter the
numeric repository ID and select a request example. Each batch uses one
provider and model. A job never switches providers automatically.

- **Ollama** runs locally. Choose an installed model from `GET /ai/ollama/models`.
- **External providers** (`openai`, `gemini`, `claude`, `openrouter`) send the
  selected issues' titles, descriptions and comments to an external service and
  can incur charges per issue. The examples start with confirmation off. Only
  confirm if you have permission to share the content and approve the cost. The
  server requires the JSON boolean `confirm_send_to_<provider>` (`confirm_send_to_openai`,
  `confirm_send_to_gemini`, `confirm_send_to_claude`, or `confirm_send_to_openrouter`)
  to be `true` on each submission, including retries. Never put an API key in a
  job request. Missing credentials, quota limits and upstream errors stop the
  batch and leave unfinished issues pending.

Reuse requires the same account, repository, issue, provider, model and current
input fingerprint. A different provider gets its own saved results.

The optional query parameter `state` accepts `open` (default), `closed` or `all`.
The default `force=false` reuses current results from batch and single-issue runs.
Set `force=true` to rerun every selected issue. A 202 response includes the
`job_id`. Only one job may be active per account and repository. The worker
processes jobs in order, one issue at a time.

Use the following paths relative to `/ai/repositories/{repository_id}/triage/jobs`.

| Method | Suffix | Purpose |
| --- | --- | --- |
| GET | (none) | List recent jobs, newest first. The default limit is 20. |
| GET | `/{job_id}` | Read progress and failures by issue number. |
| POST | `/{job_id}/cancel` | Cancel a queued job immediately or stop after the current issue. |
| POST | `/{job_id}/retry` | Retry failed and pending items. Omit the body for Ollama or repeat the original confirmed body for external providers. |

Poll the job until `finished_at` is populated. The `pending` count includes any
issue in progress. The other counts are `classified`, `cached` and `failed`.
For each result, use the single-issue classifications GET route above.
A job with individual failures ends as `completed_with_errors`. An unavailable
model, stopped server or changed account can stop the batch early. Check
`error` and retry after the problem is resolved. A backend restart marks
unfinished jobs `interrupted`. Retry explicitly to continue. Completed results
survive cancellation and restarts.

Jobs track the issue IDs selected at submission and read their latest cached text
when processed. New issues need a new job. If a sync changes the text during
inference, the worker rejects that prediction and reports an issue failure.

## Classify a cached issue with Google Gemini

Sign in, verify the account with GET /auth/github/me and sync the repository.
From the backend directory, run this in an interactive terminal.

```powershell
.\.venv\Scripts\python.exe -m app.ai.configure_gemini
```

Enter the Gemini Developer API key at the hidden prompt. The OS credential vault
stores it separately for each GitHub account. Saving a key makes no API call.

POST /ai/repositories/{repository_id}/issues/{issue_number}/classify

Replace the model placeholder with a bare Gemini model ID that supports
[structured outputs](https://ai.google.dev/gemini-api/docs/structured-output).

```json
{
  "provider": "gemini",
  "model": "gemini-<model-id-suffix>",
  "confirm_send_to_gemini": true
}
```

Ask for confirmation before sending the cached title, body and all comment text
to Google, including for private repositories. Charges may apply. The endpoint
returns suggestions only. It never falls back to another provider. Existing
OpenAI requests still use confirm_send_to_openai and may omit provider.

A missing key returns 409, invalid input returns 422, quota or rate limits
return 429, and upstream failures or invalid results return 502.

## Classify a cached issue with OpenRouter

Sign in, verify the account with `GET /auth/github/me` and sync the repository.
From the backend directory, run this in an interactive terminal.

```powershell
.\.venv\Scripts\python.exe -m app.ai.configure_openrouter
```

Enter the OpenRouter API key at the hidden prompt. The OS credential vault
stores it separately for each GitHub account. Saving a key makes no API call.

`POST /ai/repositories/{repository_id}/issues/{issue_number}/classify`

Use an OpenRouter `provider/model` ID that supports structured outputs:

```json
{
  "provider": "openrouter",
  "model": "openai/gpt-4o-mini",
  "confirm_send_to_openrouter": true
}
```

## Issue search and embeddings

Sync the repository and use its numeric GitHub ID. No classification job is needed.
The search model is independent of the classification provider. Neither endpoint
modifies GitHub. OpenAI embeddings send data externally only with explicit per-request consent.

### Search the cached issues

Use `POST /ai/repositories/{repository_id}/search`. Until you save a preference, the backend runs
TF-IDF locally with no downloads, model server or API key. This ranks shared
keywords and identifiers. It can miss paraphrases with different vocabulary.

```json
{"query": "login crash", "limit": 5, "state": "open"}
```

To rank other issues against an existing one, replace `query` with the repository
issue number. The source issue is always excluded. A repository containing
only that issue returns an empty results list.

```json
{"issue_number": 1, "state": "all", "min_score": 0.1}
```

### Choose an embedding model

After verifying your GitHub account, use `GET /ai/embeddings/models` to list
offline TF-IDF and installed Ollama models that support embeddings. If
`ollama_status` is `partial`, some models could not be checked. If it is
`unavailable`, check that Ollama is running locally.

The response also lists supported cloud embedding IDs in `openai_models`,
`gemini_models` and `openrouter_models` (any OpenRouter `provider/model`
embedding ID is accepted). These static lists do not check account access or
contact external APIs.

**Follow the main model** by saving `{"use_main_model":true}` with
`PUT /ai/embeddings/settings`. Classification selects its model per request,
so the client must pass that current selection as `main_model` on each search
or index request. For example, replace the tag below with the exact installed
tag of a model that supports both completion and embedding.

```json
{"main_model":{"provider":"ollama","model":"your-model:latest"},"query":"login crash"}
```

Only dual-capability Ollama models support reuse here. Missing or incompatible
selections return 409. The server never guesses from classification history.

**Choose a separate model** by sending one entry from `models` or
`openai_models` to `PUT /ai/embeddings/settings`. For example,
if this exact tag appears in your list, send

```json
{"provider": "ollama", "model": "embeddinggemma:latest"}
```

Read the selection with `GET /ai/embeddings/settings`. Migration v006 stores
one choice per GitHub account on this device, shared across repositories.
Classification and triage keep their own model selections. To restore keyword
search, save `{"provider":"local","model":"tfidf-v1"}`.

For cloud embedding providers (`openai`, `gemini`, `openrouter`), save a
dedicated model such as `{"provider":"openai","model":"text-embedding-3-small"}`,
`{"provider":"gemini","model":"gemini-embedding-001"}`, or
`{"provider":"openrouter","model":"openai/text-embedding-3-small"}`. Search and
indexing require `"confirm_send_to_<provider>":true` (`confirm_send_to_openai`,
`confirm_send_to_gemini`, or `confirm_send_to_openrouter`) in each request, even
for saved choices. The backend uses the current account's existing provider key.
This can incur charges and send titles, bodies and comments from all uncached
issues in the repository, including closed issues, plus any text query. A
forced rebuild resends all issue content. HTTP 429 indicates a usage or rate limit.

Search and indexing use the saved choice when no override is supplied.
Supply either `main_model` or the separate provider and model to override it.
No models are downloaded automatically. If a saved model becomes unavailable,
the request fails until you restore it, change the setting or override it.
For a single search, include both fields in the request body.

```json
{"provider": "ollama", "model": "embeddinggemma:latest", "query": "cannot sign in"}
```

You can use `issue_number` instead of `query` with either provider. Search
returns an `index` summary and `results` sorted by descending cosine similarity,
then issue number. Scores are similarities in the range -1 to 1. They are not
probabilities or duplicate decisions. The default minimum score is 0.01.
Use `limit` from 1 to 100 (default 10) and `state` of open, closed or all
(default all). State filters the returned matches.

### Build or refresh the index separately

Use `POST /ai/repositories/{repository_id}/embeddings` with `{}` for the saved choice or
include both fields for a one-time override. Add `"force": true` to rebuild.
The report shows the total, generated and reused issue vectors. Search refreshes
the index automatically, so this step is optional. Indexing is synchronous from
the caller's perspective. The first request for a large repository can take time.

Migration v005 stores vectors in the local SQLite cache. Protect this file like
the original issues, since term counts and embeddings may reveal private text.
The index covers open and closed issues, including ordered comments. Content
changes are detected on the next index or search request after sync. Unchanged
vectors are reused per account, repository, provider, model and revision.
TF-IDF recomputes weights using the current corpus. Ollama embeds long texts in
chunks and combines them by length. Ranking scans the repository exactly.

A 404 means the repository or source issue is missing from the cache. For a
409, check the model tag and capability or retry after a concurrent sync.
A 422 indicates invalid input, a 502 indicates unusable vectors, and a 503
indicates an unavailable provider or credential. A failed refresh preserves the
previous index.

### Review possible duplicate issues

After syncing a repository, call
`POST /ai/repositories/{repository_id}/issues/{issue_number}/duplicates`.
Use `{}` to apply your saved embedding settings, or supply the same model
override and consent fields as search. To try offline detection, send

```json
{"provider":"local","model":"tfidf-v1","state":"all","limit":5,"threshold":0.30}
```

The endpoint refreshes the index and compares the source with other cached
issues in that repository. The first run may index the whole repository.
The state filter applies only to candidates. It accepts open, closed or all.
Use a limit from 1 to 100 and a threshold from 0 to 1. A missing cached
source returns 404. An empty candidate list is normal for a single issue.

Each candidate includes a title, link, state, similarity, evidence type and
up to six shared terms. Keep the response private because the terms can
come from comments. The score is a ranking signal, not a probability.
The default thresholds are starting points for manual review.

- Offline search uses TF-IDF cosine similarity with a 0.30 threshold. It also
  compares sets of English word forms when at least three forms overlap,
  using the higher score if word-form cosine similarity reaches 0.35.
  Shared terms for this signal use the source spelling.
- Dense embeddings use cosine similarity with a 0.80 threshold. Related
  issues may have no words in common. Scores vary by model.
- Identical normalized text with meaningful terms scores 1. Reports with
  only generic terms such as "fix a problem" produce no suggestions.

Review the linked issues before deciding. The endpoint never closes, labels
or comments on GitHub issues.

### Preview natural-language commands

Use `POST /ai/repositories/{repository_id}/commands/preview` after syncing.
Try the following body in Swagger.

```json
{"command":"Find all high-priority login-related bugs."}
```

The local English parser extracts a status, category, priority, severity,
issue numbers and keywords. The default is open issues. Use "closed" or
"any status" to expand a search. Specify issue numbers with #, as in
"Show #1 and #4 any status". Use explicit priority and severity phrases,
such as "high priority" or "major severity". Category, priority and severity
use the newest saved classification matching the current issue and comments.
GitHub labels alone do not establish these fields. Check
`skipped_unclassified` for otherwise matching issues with no current result.

```json
{"command":"Resolve login crash issues","limit":10}
```

Close and resolve requests only preview open issues. The response contains
the interpreted filters, total match count, issue numbers, links, titles and
match reasons. The default limit is 25 and the maximum is 100.
`requires_confirmation` indicates an action proposal. This endpoint cannot
execute it or accept confirmation. Broad requests such as "close all issues"
and conflicting filters return 422. Review the interpretation because this
rule-based parser supports a limited vocabulary.

By default, all topic words must appear across the title, description and
comments. To include similar issues as well, add `"search": {}` to use saved
embedding settings or put an indexing override inside `search`. The same
per-request consent rules apply as for indexing. This can send the topic
and uncached repository content to the selected provider. The similarity
search considers the top 100 results before classification and number filters.
The default `min_similarity` is 0.80 and does not exclude exact word matches.

### Confirm GitHub changes

The GitHub App needs Issues read and write access and the signed-in user
must be allowed to make the change. Sync first. Use the following routes
under `/github/repositories/{repository_id}/actions`.

1. Select specific issue numbers from the command preview or dashboard.
   POST to `/preview` with `{"action":"close","issue_numbers":[1]}` or
   `{"action":"add_labels","issue_numbers":[1],"labels":["bug"]}`.
   Use exact existing repository labels. Adding labels preserves other labels.
2. Display the returned repository, selection, titles and issue numbers.
   If the selection changes, request a new preview. Previews expire in ten minutes.
3. After explicit approval, POST to `/confirm` with the fields from
   `selection`, the returned `preview_id` and `"confirm":true` in one object.
   This sends real GitHub writes. Each preview can be consumed once.
4. Inspect each result even for HTTP 200. Batches stop on the first failure.
   Earlier successful changes remain in effect. GET `/history?limit=25&offset=0`
   returns confirmed operations for this account and repository. If interrupted,
   pending items may never have started and unknown writes may have succeeded.
   Sync before retrying and preview only remaining changes. Sync after labeling
   to refresh GitHub timestamps and any concurrent changes.

SQLite migration v007 stores reviewed titles, issue IDs, selections and outcomes
in the local cache. Deleting the cached repository also removes its action history.

### More issue actions

Choose an example from the Swagger preview dropdown and replace the example
values with your own. Use the same selection for confirmation. Sync first if
the issue changed on GitHub.

| Action | Example preview body |
| --- | --- |
| Reopen closed issues | `{"action":"reopen","issue_numbers":[1]}` |
| Remove one existing label per issue | `{"action":"remove_label","issue_numbers":[1],"labels":["bug"]}` |
| Add assignees by GitHub login | `{"action":"assign","issue_numbers":[1],"assignees":["octocat"]}` |
| Post a comment | `{"action":"comment","issue_numbers":[1],"body":"Can you share reproduction steps?"}` |
| Edit one issue | `{"action":"edit","issue_numbers":[1],"title":"New title","body":"New description"}` |

For edits, omit a field to keep its current value. An empty body clears the
description. Submitted text is retained in local action history. Assignments
are verified against GitHub's response and recorded in history. The cached issue list includes assignees after sync. Sync after comments or label changes
to refresh issue timestamps before another action.

### Status and issue management

Restart the backend to apply migration v008. Sync each repository to populate
assignees, status, state reason, milestone and lock information for existing issues.
The actions below use the same preview and confirmation endpoints as closing.
Swagger includes examples for each action. Review the returned selection and
repeat it exactly with the preview ID and explicit confirmation.

| Action | Fields in addition to action |
| --- | --- |
| create | title and optional body, omit issue_numbers |
| set_status | issue_numbers and status |
| close | issue_numbers and optional reason of completed, not_planned or duplicate |
| unassign | issue_numbers and assignees containing GitHub logins |
| edit_comment or delete_comment | one issue number in issue_numbers, comment_id and body for edits only |
| lock, unlock, pin or unpin | issue_numbers |
| set_milestone or clear_milestone | issue_numbers and milestone_number for setting only |
| create_milestone | title and optional body for its description |
| edit_milestone | milestone_number and any of title, body, milestone_state (open or closed) |
| delete_milestone | milestone_number |
| add_sub_issue or remove_sub_issue | issue_numbers for the parent and related_number for the child |
| add_blocker or remove_blocker | issue_numbers for blocked issues and related_number for the blocking issue |

For example, preview a status change with
`{"action":"set_status","issue_numbers":[1],"status":"In progress"}`.
GitHub's preview feature accepts Draft, Backlog, Todo, In progress, In review,
Done, Not planned and Duplicate where available. Review resulting_state before
confirming. Done, Not planned and Duplicate close issues. Open statuses may
reopen them. For Duplicate or a duplicate closing reason, include related_number
for the original issue. Links require a different synced issue in the same
repository. A Draft status is separate from an unpublished project draft item.

GET /github/repositories/{repository_id}/actions/milestones lists live milestones.
GET /github/repositories/{repository_id}/actions/relationships/{issue_number}
accepts kind=sub_issues, blocked_by or blocking. Pinning uses GitHub GraphQL.
Check the outcome for each item and sync after changes. An unknown outcome
requires checking GitHub before retrying, including when GitHub ignores status.

## Issue workspace

Restart the backend and sync a repository first. In /docs, open Issue Workspace.
The routes below start with /workspace/repositories/{repository_id}.

* POST /filter accepts a view such as {"state":"open","label":"bug","stale_days":30}.
  Use offset and limit for paging. Category, priority and severity require current classifications.
* PUT /views/old-bugs saves that body for the active account. GET /views returns
  the saved filters for reuse. DELETE /views/old-bugs removes the saved view.
* POST /analytics, /export/json and /export/csv accept the same filters.
  An empty object selects all cached issues, including closed issues.
* POST /bulk-preview accepts {"filters":{"state":"closed"},"action":"reopen"}.
  Review the entire selection of up to 100 issues before confirming.
* POST /issues/1/advice accepts any provider request (`ollama`, `openai`,
  `gemini`, `claude`, or `openrouter`, with `confirm_send_to_<provider>: true`
  for external providers). Suggestions and reply drafts are read-only.
* POST /issues/1/resolved and /duplicate-groups accept {} for the default search.
  Groups can include indirect matches. Check them before taking action.

## Scheduled refresh

PUT /workspace/repositories/{repository_id}/automation replaces the schedule.
Use {"enabled":true,"interval_minutes":15} for sync alone. Add
"classify" with any batch classification request (`ollama`, `openai`, `gemini`,
`claude`, or `openrouter`, including `confirm_send_to_<provider>: true` for
external providers) to queue triage after sync.
The state option controls classification and defaults to open. Sync includes both states.
GET the same URL to check errors and the latest job ID. PUT {} disables the schedule.
Run one backend worker. Polling runs while the backend is running with a verified
account. The first refresh, daily reconciliation and retries after errors use full sync.
Between these runs, changed issues are refreshed incrementally. Use manual sync for
immediate reconciliation of deletions, transfers and repository label changes.

## Additional issue actions

Under /github/repositories/{repository_id}/actions, use GET /catalog/{kind}
to inspect assignees, rate limits, templates, projects or types. GET /issues/{number}/{kind}
reads the timeline, reactions or project items. Availability depends on GitHub permissions.
Project membership is separate from project field editing.

POST /ai/repositories/{repository_id}/commands/action-preview accepts
{"command":"assign #1 to demo"}. For any preview, copy the returned selection
into the actions/confirm request and add preview_id and confirm set to true.
POST /history/{preview_id}/undo/{number} under the actions prefix prepares
a new preview for a reversible change. Inspect newer edits before confirming.
Deletion and transfer have no undo. Sync both repositories after a transfer.

## Automatic issue actions

Use POST /workspace/repositories/{repository_id}/automation/preview with this
example to see matches in the local snapshot. Preview never saves or sends changes.

```json
{
  "interval_minutes": 15,
  "max_actions": 5,
  "rules": [
    {
      "name": "label-bugs",
      "filters": {"state": "open", "category": "bug", "min_confidence": 0.9},
      "action": "add_labels",
      "labels": ["bug"]
    }
  ]
}
```

To authorize recurring GitHub changes, PUT the full schedule to
/workspace/repositories/{repository_id}/automation with both enabled and
confirm_automatic_writes set to true. This replaces all existing schedule
settings, including classify. PUT {} to disable. Already started requests may finish.
Only scheduled refreshes execute rules. Manual sync still only refreshes and queues triage.

Rules run in order after sync and before the next classification batch. The first
eligible rule per issue wins that run. A later run can apply another rule.
The default cap is five attempts per refresh, configurable from one to 25.
Filters accept classification_provider, classification_model and min_confidence.
Only current saved results qualify. New predictions are picked up next refresh.

Available actions include add_labels and remove_label with existing repository
labels, assign and unassign with assignees, and comment with a fixed body.
Close and reopen rules are review-only, including previously saved schedules.
GET /workspace/repositories/{repository_id}/automation/review lists current
matches for enabled schedules. Pass each desired selection to the GitHub
actions /preview endpoint, review the exact issues and use /confirm to apply.
To close, filter by open state and label or stale_days. To reopen, filter
by closed state and label. For duplicate closure use reason duplicate,
a label specific to the original and related_number set to the original issue.
The original issue is excluded. Similarity alone never triggers closure.

GET /workspace/repositories/{repository_id}/automation/attempts lists attempts.
Look up the preview ID in action history for details. Each rule name is reserved
once per issue and account within the repository, even on failure, restart or
reconfiguration. Review unknown outcomes on GitHub before retrying manually.
Changing the rule name makes previously processed issues eligible again.

## Real-time GitHub sync for a single desktop

Keep the normal API on 127.0.0.1:8000 with one worker. Set a random
GITHUB_WEBHOOK_SECRET in app/.env before starting it. Keep the secret private.
Start the isolated receiver in a second terminal from backend.

```powershell
.venv\Scripts\python.exe -m uvicorn app.webhook_relay:app --host 127.0.0.1 --port 8001
```

Expose only port 8001 through a trusted HTTPS tunnel or reverse proxy.
Never expose the desktop API on port 8000. The relay forwards signed requests
only to the fixed local webhook URL. Use a dedicated GitHub App for this
desktop. App webhook settings affect every installation and deliveries can
contain private issue content. Do not replace an existing shared webhook URL.

In GitHub App settings enable webhooks, use the public HTTPS URL ending in
/webhooks/github and enter the matching secret. Subscribe to Issues, Issue
comment, Label and Milestone. Sub-issues and issue dependencies are also
accepted as refresh signals. Ping returns 204. Valid issue deliveries return
202 before synchronization. Check GitHub Recent deliveries for failures.

Sync the repository once and keep the verified account signed in. GET
/workspace/repositories/{repository_id}/automation and copy its settings
object. Set enabled and realtime to true and PUT the object to the same URL.
For a new sync-only schedule use {"enabled":true,"realtime":true}.
PUT replaces all options. Existing opted-in rules and classification can
run more often with real-time sync, including potentially billable requests.

Edit a test issue on GitHub and check last_run, error and the cached issue.
Events are batched for one second. The worker fetches a full snapshot for
the matching enabled repository, then runs the ordinary automation pipeline.
Large repositories may take longer and consume more API quota. Events and
the last 2048 delivery identifiers are held in memory. Polling continues
as fallback during missed deliveries. Set realtime to false to return to polling.

## Unified issue triage

POST /ai/repositories/{repository_id}/issues/{issue_number}/triage accepts the
same JSON body and force query parameter as /classify. It returns classification,
issue_number, duplicate_method, threshold, duplicate_status, is_potential_duplicate
and candidates. Each candidate includes its issue number, URL, similarity and
evidence. The highest score is a suggestion for review. This endpoint never
closes or changes issues.

The automatic check compares the issue with other open and closed issues in
the synced repository. It uses local TF-IDF at 0.30 and returns up to five
matches. It does not send the repository to a remote embedding provider.
For a custom embedding model or threshold, use /duplicates separately.
A successful check with no matches yields an empty list. An unavailable
check yields null for both candidates and is_potential_duplicate.

POST /classify retains its existing response shape and adds X-Duplicate-Status
and, on success, X-Duplicate-Count. A classification cache hit still runs
duplicate detection on the current repository snapshot.

Batch and scheduled jobs share a comparison snapshot per job. Read their
historical reports with GET /ai/repositories/{repository_id}/triage/jobs/{job_id}/results
using offset and limit (default 50, maximum 100). This includes cached and newly
classified issues. See the job details for failures. Older jobs created before
schema version 10 have no reports. Run triage again to generate them.
