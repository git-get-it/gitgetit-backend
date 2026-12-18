"""Preview and explicitly approve GitHub issue mutations."""
import asyncio
import re
import secrets

import httpx
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal, Self
from urllib.parse import quote

from fastapi import APIRouter, Body, HTTPException, Path, Query, Request
from pydantic import BaseModel, RootModel, Field, TypeAdapter, ValidationError, model_validator
from sqlalchemy import Engine, delete, select
from sqlalchemy.orm import Session

from app.api.cache import Database, RepositoryScope, Scope
from app.api.classification import Consent
from app.auth.github import current_session, verified_profile
from app.database.models import Issue, IssueAction, IssueLabel, Label, Repository
from app.database.session import transaction
from app.github.client import github_get, github_request, github_pages
from app.github.issues import Issue as RemoteIssue, Label as RemoteLabel
from app.github.repositories import accessible_repositories
from app.github.sync import active_syncs
from app.github.issues import Author, Metadata, Milestone, Comment as RemoteComment
from app.database.models import Comment

router = APIRouter(prefix="/repositories/{repository_id}/actions")
TTL = timedelta(minutes=10)
Number = Annotated[int, Field(strict=True, gt=0, le=2**63-1)]
Numbers = Annotated[list[Number], Field(max_length=100)]


LABEL_ACTIONS = {"create_label", "edit_label", "delete_label"}
REPO_ACTIONS = LABEL_ACTIONS | {"create", "create_milestone", "edit_milestone", "delete_milestone"}
LINKS = {"add_related", "remove_related", "reorder_child", "add_sub_issue", "remove_sub_issue", "add_blocker", "remove_blocker"}


class Selection(BaseModel, extra="forbid"):
    action: Literal["create_label", "edit_label", "delete_label", "set_type", "add_related", "remove_related",
                    "reorder_child", "react", "remove_reaction", "pin_comment", "unpin_comment", "transfer",
                    "subscribe", "unsubscribe", "delete_issue", "add_to_project", "remove_from_project", "close", "reopen", "add_labels", "remove_label", "assign", "comment", "edit",
                    "create", "unassign", "edit_comment", "delete_comment", "lock", "unlock", "pin", "unpin",
                    "set_status", "set_milestone", "clear_milestone", "add_sub_issue", "remove_sub_issue",
                    "add_blocker", "remove_blocker", "create_milestone", "edit_milestone", "delete_milestone"]
    label_name: str | None = Field(None, min_length=1, max_length=50)
    new_name: str | None = Field(None, min_length=1, max_length=50)
    color: str | None = Field(None, pattern="^[a-fA-F0-9]{6}$")
    description: str | None = Field(None, max_length=100)
    issue_type: str | None = Field(None, min_length=1, max_length=100)
    reaction: Literal["+1","-1","laugh","confused","heart","hooray","rocket","eyes"] | None = None
    reaction_id: Number | None = None
    other_repository_id: Number | None = None
    before_number: Number | None = None
    project_id: str | None = Field(None, min_length=1, max_length=200)
    project_item_id: str | None = Field(None, min_length=1, max_length=200)
    issue_numbers: Numbers = Field(default_factory=list)
    status: Literal["Draft", "Backlog", "Todo", "In progress", "In review", "Done", "Not planned", "Duplicate"] | None = None
    reason: Literal["completed", "not_planned", "duplicate"] | None = None
    related_number: Number | None = None
    comment_id: Number | None = None
    milestone_number: Number | None = None
    milestone_state: Literal["open", "closed"] | None = None
    labels: list[str] = Field(default_factory=list, max_length=50)

    assignees: list[Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,100}$")]] = Field(default_factory=list, max_length=10)
    title: str | None = Field(default=None, max_length=256)
    body: str | None = Field(default=None, max_length=65536)

    @model_validator(mode="after")
    def validate_selection(self) -> Self:
        action = self.action
        for value, needed, field in (
            (self.label_name, action in LABEL_ACTIONS, "label_name"),
            (self.issue_type, action == "set_type", "issue_type"),
            (self.reaction, action == "react", "reaction"),
            (self.reaction_id, action == "remove_reaction", "reaction_id"),
            (self.before_number, action == "reorder_child", "before_number"),
            (self.project_id, action in ("add_to_project","remove_from_project"), "project_id"),
            (self.project_item_id, action == "remove_from_project", "project_item_id"),
        ):
            if (value is not None) != needed:
                raise ValueError(f"Incorrect field for {action} ({field}).")
        if self.label_name in (".", "..") or (self.label_name and not self.label_name.strip()):
            raise ValueError("Invalid label name.")
        if self.new_name and action != "edit_label":
            raise ValueError("Only edit_label accepts new_name.")
        if action not in ("create_label","edit_label") and (self.description is not None or self.color):
            raise ValueError("Unexpected label options.")
        if action == "edit_label" and not (self.new_name or self.color or self.description is not None):
            raise ValueError("Provide a label change.")
        if self.other_repository_id and action not in LINKS | {"transfer"}:
            raise ValueError("Unexpected destination.")
        if action == "transfer" and not self.other_repository_id:
            raise ValueError("Select a destination repository.")
        if action in ("transfer","delete_issue","remove_reaction","remove_from_project","reorder_child") and len(self.issue_numbers)!=1:
            raise ValueError("Select a single issue.")
        if bool(self.issue_numbers) == (action in REPO_ACTIONS):
            raise ValueError("Select issues only for issue-specific actions.")
        if (self.status is not None) != (action == "set_status"):
            raise ValueError("Use status with set_status.")
        if self.reason and action != "close":
            raise ValueError("A closing reason requires close.")
        related = action in LINKS or self.status == "Duplicate" or self.reason == "duplicate"
        if related != bool(self.related_number) or (not self.other_repository_id and self.related_number in self.issue_numbers):
            raise ValueError("Select a distinct related issue for links or duplicates.")
        if bool(self.comment_id) != (action in ("edit_comment", "delete_comment", "pin_comment", "unpin_comment")) or (
                self.comment_id and len(self.issue_numbers) != 1):
            raise ValueError("Select one issue and a comment ID for comment changes.")
        if bool(self.milestone_number) != (action in ("set_milestone", "edit_milestone", "delete_milestone")):
            raise ValueError("Specify a milestone number for assignment, editing or deletion.")
        if self.milestone_state and action != "edit_milestone":
            raise ValueError("Use milestone_state with edit_milestone.")
        if action in ("create", "create_milestone") and not self.title:
            raise ValueError("Title required.")
        if action == "edit_milestone" and not (self.title or self.body is not None or self.milestone_state):
            raise ValueError("Specify a milestone change.")
        if len(set(self.issue_numbers)) != len(self.issue_numbers):
            raise ValueError("Duplicate issue number.")
        if self.action == "remove_label" and (len(self.labels) != 1 or self.labels[0] in (".", "..")):
            raise ValueError("Select one label to remove.")
        if bool(self.assignees) != (self.action in ("assign", "unassign")) or len(set(map(str.lower, self.assignees))) != len(self.assignees):
            raise ValueError("Provide distinct GitHub logins for assign or unassign.")
        if self.action in ("comment", "edit_comment") and not (self.body or "").strip():
            raise ValueError("Enter a comment.")
        if self.action == "edit" and (len(self.issue_numbers) != 1 or (self.title is None and self.body is None)):
            raise ValueError("Edit one issue and provide a title or body.")
        if self.title is not None and (action not in ("edit", "create", "create_milestone", "edit_milestone") or not self.title.strip()):
            raise ValueError("Provide a nonempty title for create or edit.")
        if self.body is not None and action not in ("edit", "comment", "edit_comment", "create", "create_milestone", "edit_milestone"):
            raise ValueError("This action does not accept body text.")
        if bool(self.labels) != (self.action in ("add_labels", "remove_label")):
            raise ValueError("Provide labels for add_labels or remove_label.")
        if any(not s.strip() for s in self.labels) or len(set(self.labels)) != len(self.labels):
            raise ValueError("Provide distinct, nonempty label names.")
        return self


class Confirmation(Selection):
    preview_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    confirm: Consent


class Item(BaseModel):
    id: int
    number: int
    title: str
    state: str
    updated_at: datetime


class Plan(BaseModel):
    preview_id: str
    repository: str
    selection: Selection
    issues: list[Item]
    expires_at: datetime
    destination: str | None = None
    before: Item | None = None
    label_snapshot: RemoteLabel | None = None
    related: Item | None = None
    comment: RemoteComment | None = None
    milestone: Milestone | None = None
    resulting_state: str | None = None


class Outcome(BaseModel):
    number: int | None
    status: Literal["pending", "succeeded", "failed", "unknown", "skipped"]
    detail: str = ""
    undo: Selection | None = None
    label_result: RemoteLabel | None = None
    http_status: int | None = None


class History(BaseModel):
    preview: Plan
    confirmed_at: datetime
    results: list[Outcome]


outcomes = TypeAdapter(list[Outcome])
label_list = TypeAdapter(list[RemoteLabel])


def prepare(db: Session, scope: RepositoryScope, body: Selection, key: str, expiry: datetime) -> Plan:
    repo = db.get(Repository, (scope["account_id"], scope["repository_id"]))
    if not repo or repo.archived or not repo.has_issues:
        raise HTTPException(409, "Repository unavailable for issue changes.")
    rows = db.scalars(select(Issue).filter_by(**scope).where(Issue.number.in_(body.issue_numbers)))
    items = {r.number: Item.model_validate(r, from_attributes=True) for r in rows}
    if len(items) != len(body.issue_numbers):
        raise HTTPException(404, "Issue missing from cache. Sync first.")
    if body.action == "close" and any(i.state != "open" for i in items.values()):
        raise HTTPException(409, "Select only open issues.")
    if body.action == "reopen" and any(i.state != "closed" for i in items.values()):
        raise HTTPException(409, "Select only closed issues.")
    if body.action == "remove_label":
        label = db.scalar(select(Label.id).filter_by(**scope, name=body.labels[0]))
        assigned = set(db.scalars(select(IssueLabel.issue_id).filter_by(**scope, label_id=label)))
        for item in items.values():
            if item.id not in assigned:
                raise HTTPException(409, f"Issue #{item.number} does not have this label.")
    if body.labels and not set(body.labels) <= set(db.scalars(select(Label.name).filter_by(**scope))):
        raise HTTPException(422, "Choose existing repository labels using their exact names.")
    destination = None
    before = None
    label_snapshot = None
    if body.action in ("delete_label","edit_label"):
        label_row = db.scalar(select(Label).filter_by(**scope, name=body.label_name))
        if not label_row:
            raise HTTPException(404, "Sync and select an existing label.")
        label_snapshot = RemoteLabel.model_validate(label_row, from_attributes=True)
    if body.other_repository_id:
        dest = db.get(Repository, (scope["account_id"], body.other_repository_id))
        if not dest or dest.id == repo.id or body.action == "reorder_child":
            raise HTTPException(422, "Select another synced repository for transfer or linking.")
        destination = dest.full_name
    if body.before_number:
        anchor = db.scalar(select(Issue).filter_by(**scope, number=body.before_number))
        if not anchor or anchor.number in [body.related_number, *body.issue_numbers]:
            raise HTTPException(422, "Select a distinct sibling.")
        before = Item.model_validate(anchor, from_attributes=True)
    related = None
    if body.related_number:
        other = db.scalar(select(Issue).filter_by(account_id=scope["account_id"], repository_id=body.other_repository_id or scope["repository_id"], number=body.related_number))
        if not other:
            raise HTTPException(404, "Related issue missing from cache.")
        related = Item.model_validate(other, from_attributes=True)
    comment = None
    if body.comment_id:
        existing = db.scalar(select(Comment).filter_by(**scope, id=body.comment_id,
                             issue_id=items[body.issue_numbers[0]].id))
        if existing is None:
            raise HTTPException(404, "Comment missing on this issue.")
        from app.api.cache import content
        comment = RemoteComment(**content(existing))
    state = None
    if body.status:
        state = "closed" if body.status in ("Done", "Not planned", "Duplicate") else "open"
    return Plan(preview_id=key, repository=repo.full_name, selection=body,
                destination=destination, before=before, label_snapshot=label_snapshot, related=related, comment=comment, resulting_state=state,
                issues=[items[n] for n in body.issue_numbers], expires_at=expiry)


EXAMPLES: dict[str, dict[str, object]] = {
    "create_label":{"issue_numbers":[],"label_name":"needs review","color":"336699"},
    "edit_label":{"issue_numbers":[],"label_name":"bug","new_name":"defect"},
    "delete_label":{"issue_numbers":[],"label_name":"obsolete"},
    "transfer":{"other_repository_id":42}, "set_type":{"issue_type":"Bug"},
    "react":{"reaction":"heart"}, "remove_reaction":{"reaction_id":123},
    "pin_comment":{"comment_id":123}, "unpin_comment":{"comment_id":123},
    "subscribe":{}, "unsubscribe":{}, "delete_issue":{},
    "add_to_project":{"project_id":"PROJECT_NODE_ID"},
    "remove_from_project":{"project_id":"PROJECT_NODE_ID","project_item_id":"ITEM_NODE_ID"},
    "set_status": {"status": "In progress"}, "create": {"issue_numbers": [], "title": "New issue"},
    "unassign": {"assignees": ["octocat"]}, "edit_comment": {"comment_id": 123, "body": "Updated text"},
    "delete_comment": {"comment_id": 123}, "lock": {}, "unlock": {}, "pin": {}, "unpin": {},
    "set_milestone": {"milestone_number": 1}, "clear_milestone": {},
    "create_milestone": {"issue_numbers": [], "title": "Version 1"},
    "edit_milestone": {"issue_numbers": [], "milestone_number": 1, "milestone_state": "closed"},
    "delete_milestone": {"issue_numbers": [], "milestone_number": 1},
    **{name: {"related_number": 2} for name in sorted(LINKS)},
    "reorder_child":{"related_number":2,"before_number":3},
    "reopen": {}, "remove_label": {"labels": ["bug"]}, "assign": {"assignees": ["octocat"]},
    "comment": {"body": "Can you share the steps to reproduce this?"},
    "edit": {"title": "Login crashes on Windows", "body": "Steps to reproduce..."},
    "add_labels": {"labels": ["bug"]}, "close": {"reason": "completed"},
}


async def authorize(scope: RepositoryScope, repository: str, *, write: bool = False) -> str:
    _, token = await current_session()
    if not token:
        raise HTTPException(401, "Sign in to GitHub.")
    profile = await verified_profile(token)
    if profile.id != scope["account_id"]:
        raise HTTPException(401, "Restore the original GitHub account.")
    repos = await accessible_repositories(token)
    repo = next((r for r in repos if r.id == scope["repository_id"]), None)
    if not repo or repo.archived or not repo.has_issues:
        raise HTTPException(403, "Repository unavailable through the GitHub App.")
    if write and getattr(repo, "app_issues_permission", None) in ("none", "read"):
        raise HTTPException(403, "Grant the GitHub App Issues read and write access.")
    if repo.full_name != repository:
        raise HTTPException(409, "Repository renamed. Sync and preview again.")
    if not re.fullmatch(r"[a-zA-Z0-9_-]+/[a-zA-Z0-9_.-]+", repo.full_name) or repo.full_name.split("/")[1] in (".", ".."):
        raise HTTPException(409, "Invalid repository path.")
    return token


async def read_milestone(token: str, repo: str, number: int) -> Milestone:
    response = await github_get(token, f"repos/{repo}/milestones/{number}")
    try:
        return Milestone.model_validate_json(response.content)
    except ValidationError:
        raise HTTPException(502, "Invalid milestone response.") from None


@router.get("/milestones")
async def milestones(scope: Scope, session: Database) -> list[Milestone]:
    repo = session.get_one(Repository, (scope["account_id"], scope["repository_id"])).full_name
    session.close()
    token = await authorize(scope, repo)
    result: list[Milestone] = []
    async for batch in github_pages(token, f"repos/{repo}/milestones", RootModel[list[Milestone]], state="all"):
        result.extend(batch.root)
    return result


@router.get("/relationships/{issue_number}")
async def relationships(issue_number: Annotated[int, Path(gt=0)], scope: Scope, session: Database,
                        kind: Literal["sub_issues", "blocked_by", "blocking", "relates_to"] = "sub_issues") -> list[Item]:
    """List live relationships. Linked issues may belong to another repository."""
    repo = session.get_one(Repository, (scope["account_id"], scope["repository_id"])).full_name
    session.close()
    token = await authorize(scope, repo)
    suffix = kind if kind in ("sub_issues","relates_to") else f"dependencies/{kind}"
    path = f"repos/{repo}/issues/{issue_number}/{suffix}"
    result: list[Item] = []
    async for batch in github_pages(token, path, RootModel[list[Item]]):
        result.extend(batch.root)
    return result


@router.post("/preview")
async def preview(body: Annotated[Selection, Body(openapi_examples={
    name: {"value": {"action": name, "issue_numbers": [1], **options}}
    for name, options in EXAMPLES.items()
})], scope: Scope, session: Database, request: Request) -> Plan:
    repo = session.get_one(Repository, (scope["account_id"], scope["repository_id"])).full_name
    session.close()
    milestone = None
    if body.milestone_number:
        milestone = await read_milestone(await authorize(scope, repo), repo, body.milestone_number)
    return await asyncio.to_thread(store_plan, request.app.state.db_engine, scope, body, milestone, repo)


def store_plan(engine: Engine, scope: RepositoryScope, body: Selection,
               milestone: Milestone | None, repo: str) -> Plan:
    with transaction(engine) as db:
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        now = datetime.now(UTC)
        db.execute(delete(IssueAction).where(IssueAction.confirmed_at.is_(None),
                                             IssueAction.created_at <= now - TTL))
        plan = prepare(db, scope, body, secrets.token_hex(16), now + TTL)
        if plan.repository != repo:
            raise HTTPException(409, "Repository changed. Preview again.")
        plan.milestone = milestone
        db.add(IssueAction(**scope, id=plan.preview_id, created_at=now,
                           plan=plan.model_dump_json(), outcomes="[]"))
        return plan


def checked(db: Session, scope: RepositoryScope, body: Confirmation) -> tuple[IssueAction, Plan]:
    row = db.scalar(select(IssueAction).filter_by(**scope, id=body.preview_id))
    if not row or row.confirmed_at or row.created_at + TTL <= datetime.now(UTC):
        raise HTTPException(409, "Preview expired, missing or already used.")
    plan = Plan.model_validate_json(row.plan)
    if plan.selection.model_dump() != body.model_dump(exclude={"confirm", "preview_id"}):
        raise HTTPException(409, "Selection changed. Preview again.")
    if prepare(db, scope, plan.selection, row.id, plan.expires_at) != plan.model_copy(update={"milestone": None}):
        raise HTTPException(409, "Cached issues changed. Preview again.")
    return row, plan


def claim(engine: Engine, scope: RepositoryScope, body: Confirmation) -> History:
    with transaction(engine) as db:
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        row, plan = checked(db, scope, body)
        now = datetime.now(UTC)
        row.confirmed_at = now
        results = [Outcome(number=i.number, status="pending") for i in plan.issues] or [Outcome(number=None, status="pending")]
        row.outcomes = outcomes.dump_json(results).decode()
        return History(preview=plan, confirmed_at=now, results=results)


class LiveIssue(RemoteIssue):
    pull_request: object | None = None
    node_id: str | None = None
    added_comment: RemoteComment | None = Field(default=None, exclude=True)


async def apply_repository(token: str, plan: Plan, result: Outcome) -> LiveIssue | None:
    selection = plan.selection
    path = f"repos/{plan.repository}"
    try:
        if (await current_session())[1] != token:
            raise HTTPException(401, "GitHub session changed.")
        live = None
        if selection.action in LABEL_ACTIONS and selection.label_name:
            path += "/labels"
            fields = {"color":selection.color, "description":selection.description, "new_name":selection.new_name}
            if selection.action == "create_label":
                fields["name"] = selection.label_name
            else:
                path += "/" + quote(selection.label_name, safe="")
                if RemoteLabel.model_validate_json((await github_get(token,path)).content) != plan.label_snapshot:
                    raise HTTPException(409, "Label changed. Sync and preview again.")
            if selection.action == "delete_label":
                response = await github_request(token,path,"DELETE")
            else:
                response = await github_request(token,path,"POST" if selection.action=="create_label" else "PATCH",
                                                payload={k:v for k,v in fields.items() if v is not None})
                result.label_result = RemoteLabel.model_validate_json(response.content)
                result.number = result.label_result.id
        elif selection.action == "create":
            response = await github_request(token, path + "/issues", "POST",
                payload={"title": selection.title, "body": selection.body or ""})
            live = LiveIssue.model_validate_json(response.content)
            result.number = live.number
        else:
            path += "/milestones"
            if selection.milestone_number:
                path += f"/{selection.milestone_number}"
            if selection.action == "delete_milestone":
                response = await github_request(token, path, "DELETE")
                result.number = selection.milestone_number
            else:
                fields = {"title": selection.title, "description": selection.body, "state": selection.milestone_state}
                response = await github_request(token, path, "PATCH" if selection.milestone_number else "POST",
                    payload={k:v for k,v in fields.items() if v is not None})
                result.number = Milestone.model_validate_json(response.content).number
        result.status, result.http_status = "succeeded", response.status_code
        return live
    except HTTPException as exc:
        result.status = "unknown" if exc.status_code >= 500 else "failed"
        result.detail, result.http_status = str(exc.detail), exc.status_code
    except ValueError:
        result.status, result.detail = "unknown", "Verify the result on GitHub before retrying."
    return None


GRAPH_ACTIONS = {"transfer", "delete_issue", "subscribe", "unsubscribe", "pin_comment", "unpin_comment",
                 "add_to_project", "remove_from_project"}


async def graph_action(token: str, plan: Plan, live: LiveIssue, comment_node: str | None) -> httpx.Response:
    opts = plan.selection
    action = opts.action
    if not live.node_id:
        raise HTTPException(409, "Missing GitHub issue node ID.")
    fields: dict[str, object] = {"clientMutationId": plan.preview_id}
    if action == "transfer":
        destination = (await github_get(token, f"repos/{plan.destination}")).json()
        if destination["id"] != opts.other_repository_id:
            raise HTTPException(409, "Destination changed.")
        operation = "transferIssue"
        fields.update(issueId=live.node_id, repositoryId=destination["node_id"])
    elif action == "delete_issue":
        operation = "deleteIssue"
        fields.update(issueId=live.node_id)
    elif action in ("subscribe","unsubscribe"):
        operation = "updateSubscription"
        fields.update(subscribableId=live.node_id, state="SUBSCRIBED" if action=="subscribe" else "UNSUBSCRIBED")
    elif action in ("pin_comment","unpin_comment"):
        if not comment_node:
            raise HTTPException(409,"Missing comment node ID.")
        operation = "pinIssueComment" if action=="pin_comment" else "unpinIssueComment"
        fields.update(issueCommentId=comment_node)
    elif action == "add_to_project":
        operation = "addProjectV2ItemById"
        fields.update(projectId=opts.project_id, contentId=live.node_id)
    else:
        query = "query($id:ID!){node(id:$id){... on ProjectV2Item {project{id} content{... on Issue{id}}}}}"
        check = await github_request(token,"graphql","POST",payload={"query":query,"variables":{"id":opts.project_item_id}})
        node = check.json()["data"]["node"]
        if node["project"]["id"] != opts.project_id or node["content"]["id"] != live.node_id:
            raise HTTPException(409,"Project item does not match this issue.")
        operation = "deleteProjectV2Item"
        fields.update(projectId=opts.project_id, itemId=opts.project_item_id)
    input_type = operation[0].upper() + operation[1:] + "Input"
    query = "mutation($input:"+input_type+"!){"+operation+"(input:$input){clientMutationId}}"
    response = await github_request(token,"graphql","POST",payload={"query":query,"variables":{"input":fields}})
    result = response.json()
    if result.get("errors") or result["data"][operation]["clientMutationId"] != plan.preview_id:
        raise ValueError()
    return response


async def apply_one(token: str, plan: Plan, item: Item, result: Outcome) -> LiveIssue | None:
    path = f"repos/{plan.repository}/issues/{item.number}"
    sent = False
    try:
        live = LiveIssue.model_validate_json((await github_get(token, path)).content)
        if "pull_request" in live.model_fields_set or Item.model_validate(live, from_attributes=True) != item:
            raise HTTPException(409, "Issue changed. Sync and preview again.")
        selection = plan.selection
        action = selection.action
        original = live
        if action == "remove_label" and selection.labels[0] not in {
            label if isinstance(label, str) else label.name for label in live.labels
        }:
            raise HTTPException(409, f"Issue #{item.number} does not have this label.")
        base = f"repos/{plan.repository}/issues"
        if plan.related:
            other = LiveIssue.model_validate_json((await github_get(token, f"repos/{plan.destination or plan.repository}/issues/{plan.related.number}")).content)
            if other.id != plan.related.id or other.title != plan.related.title or "pull_request" in other.model_fields_set:
                raise HTTPException(409, "Related issue changed. Preview again.")
        if plan.before:
            anchor = LiveIssue.model_validate_json((await github_get(token,f"{base}/{plan.before.number}")).content)
            if anchor.id != plan.before.id:
                raise HTTPException(409,"Sibling changed.")
        comment_node = None
        if plan.comment:
            comment_path = f"{base}/comments/{plan.comment.id}"
            comment_response = await github_get(token, comment_path)
            current = RemoteComment.model_validate_json(comment_response.content)
            comment_node = comment_response.json().get("node_id")
            if current != plan.comment:
                raise HTTPException(409, "Comment changed. Sync and preview again.")
        if (await current_session())[1] != token:
            raise HTTPException(401, "GitHub session changed.")
        sent = True
        if action in GRAPH_ACTIONS:
            response = await graph_action(token, plan, live, comment_node)
        elif action == "react":
            response = await github_request(token,path+"/reactions","POST",payload={"content":selection.reaction})
        elif action == "remove_reaction":
            response = await github_request(token,path+f"/reactions/{selection.reaction_id}","DELETE")
        elif action == "set_type":
            response = await github_request(token,path,"PATCH",payload={"type":selection.issue_type})
            live = LiveIssue.model_validate_json(response.content)
            if not live.type or live.type.name != selection.issue_type:
                raise ValueError()
        elif action in ("edit_comment", "delete_comment"):
            target = f"{base}/comments/{selection.comment_id}"
            if action == "delete_comment":
                response = await github_request(token, target, "DELETE")
            else:
                response = await github_request(token, target, "PATCH", payload={"body":selection.body})
                live.added_comment = RemoteComment.model_validate_json(response.content)
                if live.added_comment.id != selection.comment_id or live.added_comment.body != selection.body:
                    raise ValueError()
        elif action in ("pin", "unpin"):
            if not live.node_id:
                raise HTTPException(409, "Missing GitHub node ID.")
            operation = action + "Issue"
            query = "mutation($id:ID!){" + operation + "(input:{issueId:$id}){issue{id}}}"
            response = await github_request(token, "graphql", "POST",
                payload={"query":query, "variables":{"id":live.node_id}})
            data = response.json()
            if data.get("errors") or data["data"][operation]["issue"]["id"] != live.node_id:
                raise ValueError()
        elif action in ("lock", "unlock"):
            response = await github_request(token, path + "/lock", "PUT" if action == "lock" else "DELETE")
            live.locked = action == "lock"
        elif action in LINKS and plan.related:
            related_id = plan.related.id
            if action == "add_related":
                response = await github_request(token,path+"/relates_to","POST",payload={"issue_id":related_id})
            elif action == "remove_related":
                response = await github_request(token,path+f"/relates_to/{related_id}","DELETE")
            elif action == "reorder_child" and plan.before:
                response = await github_request(token,path+"/sub_issues/priority","PATCH",
                                                payload={"sub_issue_id":related_id,"before_id":plan.before.id})
            elif action == "add_blocker":
                response = await github_request(token, path+"/dependencies/blocked_by", "POST",
                                                payload={"issue_id": related_id})
            elif action == "remove_blocker":
                response = await github_request(token, path+f"/dependencies/blocked_by/{related_id}", "DELETE")
            else:
                add = action == "add_sub_issue"
                response = await github_request(token, path+("/sub_issues" if add else "/sub_issue"),
                                                "POST" if add else "DELETE", payload={"sub_issue_id":related_id})
        elif action in ("close", "reopen", "edit", "set_status", "set_milestone", "clear_milestone"):
            payload: dict[str, object] = {}
            if action == "set_status":
                payload["status"] = selection.status
            elif action in ("set_milestone", "clear_milestone"):
                payload["milestone"] = selection.milestone_number
            elif action == "edit":
                if selection.title is not None:
                    payload["title"] = selection.title
                if selection.body is not None:
                    payload["body"] = selection.body
            else:
                payload["state"] = "closed" if action == "close" else "open"
            if selection.reason:
                payload["state_reason"] = selection.reason
            if plan.related:
                payload["duplicate_issue_id"] = plan.related.id
            response = await github_request(token, path, "PATCH", payload=payload)
            live = LiveIssue.model_validate_json(response.content)
            if action == "set_status" and (live.status != selection.status or live.state != plan.resulting_state):
                result.detail = "GitHub did not confirm this status. Check repository support and sync."
                result.status = "unknown"
                return None
            if "milestone" in payload and (live.milestone.number if live.milestone else None) != selection.milestone_number:
                raise ValueError()
            if any((getattr(live, k) or "") != v for k, v in payload.items() if k not in ("milestone", "duplicate_issue_id")):
                raise ValueError()
        elif action in ("assign", "unassign"):
            response = await github_request(token, path + "/assignees", "POST" if action == "assign" else "DELETE",
                                            payload={"assignees": selection.assignees})
            live = LiveIssue.model_validate_json(response.content)
            users = {a.login.casefold() for a in live.assignees}
            if any((login.casefold() in users) != (action == "assign") for login in selection.assignees):
                raise ValueError()
        elif action == "comment":
            response = await github_request(token, path + "/comments", "POST", payload={"body": selection.body})
            live.added_comment = RemoteComment.model_validate_json(response.content)
            if live.added_comment.body != selection.body:
                raise ValueError()
        else:
            if action == "remove_label":
                name = quote(selection.labels[0], safe="")
                response = await github_request(token, path + "/labels/" + name, "DELETE")
            else:
                response = await github_request(token, path + "/labels", "POST",
                                                payload={"labels": selection.labels})
            names = {label.name for label in label_list.validate_json(response.content)}
            if (set(selection.labels) <= names) != (action == "add_labels"):
                raise ValueError()
        if live.id != item.id or live.number != item.number or "pull_request" in live.model_fields_set:
            raise ValueError()
        result.undo = inverse(selection, original)
        result.status = "succeeded"
        result.http_status = response.status_code
        return live
    except HTTPException as exc:
        result.status = "unknown" if sent and exc.status_code >= 500 else "failed"
        result.detail = str(exc.detail)
        result.http_status = exc.status_code
    except (ValueError, TypeError, KeyError, AttributeError):
        result.status = "unknown" if sent else "failed"
        result.detail = "Could not verify GitHub response. Sync before retrying."
    return None


def record(engine: Engine, scope: RepositoryScope, history: History,
           live: LiveIssue | None = None) -> None:
    with transaction(engine) as db:
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        row = db.get_one(IssueAction, history.preview.preview_id)
        row.outcomes = outcomes.dump_json(history.results).decode()
        if live is None:
            selection = history.preview.selection
            outcome = history.results[0]
            if selection.action in LABEL_ACTIONS and outcome.status == "succeeded":
                if outcome.label_result:
                    db.merge(Label(**scope, **outcome.label_result.model_dump()))
                elif history.preview.label_snapshot:
                    db.execute(delete(Label).filter_by(**scope,id=history.preview.label_snapshot.id))
            if selection.action in ("edit_milestone", "delete_milestone") and history.results[0].status == "succeeded":
                for cached in db.scalars(select(Issue).filter_by(**scope)):
                    data = Metadata.model_validate_json(cached.metadata_json)
                    if data.milestone and data.milestone.number == selection.milestone_number:
                        if selection.action == "delete_milestone":
                            data.milestone = None
                        else:
                            if selection.title:
                                data.milestone.title = selection.title
                            if selection.body is not None:
                                data.milestone.description = selection.body
                            if selection.milestone_state:
                                data.milestone.state = selection.milestone_state
                        cached.metadata_json = data.model_dump_json()
            return
        issue = db.scalar(select(Issue).filter_by(**scope, id=live.id))
        action = history.preview.selection.action
        metadata = live.model_dump_json(include=set(Metadata.model_fields))
        if issue is None and action == "create":
            db.add(Issue(**scope, id=live.id, number=live.number, title=live.title, body=live.body,
                         state=live.state, closed_at=live.closed_at, created_at=live.created_at,
                         updated_at=live.updated_at, author_login=live.user.login if live.user else None,
                         html_url=live.html_url, comment_count=live.comments, metadata_json=metadata))
            return
        if issue is None or issue.updated_at > live.updated_at:
            return
        if action in ("transfer","delete_issue"):
            db.delete(issue)
            return
        issue.metadata_json = metadata
        if action in ("close", "reopen", "edit", "assign", "unassign", "set_status", "set_milestone", "clear_milestone"):
            issue.state, issue.closed_at, issue.updated_at = live.state, live.closed_at, live.updated_at
            issue.title, issue.body = live.title, live.body
        elif action == "delete_comment":
            db.execute(delete(Comment).filter_by(**scope, issue_id=live.id, id=history.preview.selection.comment_id))
            issue.comment_count = max(0, live.comments - 1)
        elif action in ("comment", "edit_comment") and live.added_comment is not None:
            comment = live.added_comment
            db.merge(Comment(**scope, issue_id=live.id, id=comment.id, html_url=comment.html_url,
                             author_login=comment.user.login if comment.user else None,
                             body=comment.body, created_at=comment.created_at, updated_at=comment.updated_at))
            if action == "comment":
                issue.comment_count = live.comments + 1
        elif action in ("remove_label", "add_labels"):
            labels = select(Label.id).filter_by(**scope).where(Label.name.in_(history.preview.selection.labels))
            for label_id in db.scalars(labels):
                if action == "remove_label":
                    db.execute(delete(IssueLabel).filter_by(**scope, issue_id=live.id, label_id=label_id))
                else:
                    db.merge(IssueLabel(**scope, issue_id=live.id, label_id=label_id))


@router.post("/confirm")
async def confirm(body: Annotated[Confirmation, Body(openapi_examples={
    name: {"value": {"action": name, "issue_numbers": [1], **options,
                     "preview_id": "replace_with_preview_id", "confirm": True}}
    for name, options in EXAMPLES.items()
})], scope: Scope, session: Database, request: Request) -> History:
    """Consume one reviewed preview. Check every result for partial failures."""
    return await execute_confirmation(body, scope, session, request.app.state.db_engine)


async def execute_confirmation(body: Confirmation, scope: RepositoryScope, session: Session,
                               engine: Engine) -> History:
    _, plan = checked(session, scope, body)
    session.close()
    token = await authorize(scope, plan.repository, write=True)
    if plan.destination and body.other_repository_id:
        await authorize(RepositoryScope(account_id=scope["account_id"],repository_id=body.other_repository_id), plan.destination, write=True)
    if plan.milestone and await read_milestone(token, plan.repository, plan.milestone.number) != plan.milestone:
        raise HTTPException(409, "Milestone changed. Preview again.")
    key = (scope["account_id"], scope["repository_id"])
    if key in active_syncs:
        raise HTTPException(409, "Repository busy. Retry after the current operation.")
    active_syncs.add(key)
    try:
        history = await asyncio.to_thread(claim, engine, scope, body)
        for i, result in enumerate(history.results):
            if i:
                await asyncio.sleep(1)
            result.status = "unknown"
            await asyncio.to_thread(record, engine, scope, history)
            if plan.issues:
                live = await apply_one(token, plan, plan.issues[i], result)
            else:
                live = await apply_repository(token, plan, result)
            if result.status != "succeeded":
                for remaining in history.results[i+1:]:
                    remaining.status = "skipped"
                    remaining.detail = "Stopped after earlier failure."
            await asyncio.to_thread(record, engine, scope, history, live)
            if result.status != "succeeded":
                break
        return history
    finally:
        active_syncs.discard(key)


@router.get("/history")
def history(scope: Scope, session: Database, limit: Annotated[int, Query(ge=1, le=100)] = 25,
            offset: Annotated[int, Query(ge=0)] = 0) -> list[History]:
    query = (select(IssueAction).filter_by(**scope).where(IssueAction.confirmed_at.is_not(None))
             .order_by(IssueAction.confirmed_at.desc(), IssueAction.id).limit(limit).offset(offset))
    return [History(preview=Plan.model_validate_json(r.plan), confirmed_at=r.confirmed_at,
                    results=outcomes.validate_json(r.outcomes))
            for r in session.scalars(query) if r.confirmed_at is not None]

@router.get("/catalog/{kind}")
async def catalog(kind: Literal["assignees","rate_limit","templates","projects","types"],
                  scope: Scope, session: Database) -> object:
    repo = session.get_one(Repository,(scope["account_id"],scope["repository_id"])).full_name
    session.close()
    token = await authorize(scope,repo)
    if kind == "rate_limit":
        return (await github_get(token,"rate_limit")).json()
    if kind == "assignees":
        users: list[str] = []
        async for page in github_pages(token,f"repos/{repo}/assignees", RootModel[list[Author]]):
            users.extend(user.login for user in page.root)
        return users
    fields = {"templates":"issueTemplates{name title body about}", "projects":"projectsV2(first:100){nodes{id number title}}",
              "types":"issueTypes(first:100){nodes{id name description}}"}[kind]
    owner,name = repo.split("/")
    query = "query($owner:String!,$name:String!){repository(owner:$owner,name:$name){"+fields+"}}"
    data = (await github_request(token,"graphql","POST",payload={"query":query,"variables":{"owner":owner,"name":name}})).json()
    if data.get("errors"):
        raise HTTPException(403,"Check repository support and app permissions for this catalog.")
    return data["data"]["repository"]


@router.get("/issues/{number}/{kind}")
async def activity(number: int, kind: Literal["timeline","reactions","projects"], scope: Scope,
                   session: Database, page: Annotated[int, Query(ge=1)] = 1) -> object:
    repo = session.get_one(Repository,(scope["account_id"],scope["repository_id"])).full_name
    session.close()
    token = await authorize(scope,repo)
    if kind == "projects":
        query = """query($owner:String!,$name:String!,$number:Int!){
          repository(owner:$owner,name:$name){issue(number:$number){
          projectItems(first:100){nodes{id project{id title}}}}}}"""
        owner,name = repo.split("/")
        data = (await github_request(token,"graphql","POST",payload={"query":query,
            "variables":{"owner":owner,"name":name,"number":number}})).json()
        if data.get("errors"):
            raise HTTPException(403,"Cannot read project items.")
        return data["data"]["repository"]
    return (await github_get(token,f"repos/{repo}/issues/{number}/{kind}",per_page=100,page=page)).json()

def inverse(selection: Selection, original: LiveIssue) -> Selection | None:
    numbers = [original.number]
    action = selection.action
    if action == "close":
        return Selection(action="reopen",issue_numbers=numbers)
    if action == "reopen" and original.state_reason in ("completed","not_planned"):
        return Selection(action="close",issue_numbers=numbers,reason=original.state_reason)
    if action == "edit":
        return Selection(action="edit",issue_numbers=numbers,
                         title=original.title if selection.title is not None else None,
                         body=(original.body or "") if selection.body is not None else None)
    if action == "remove_label":
        return Selection(action="add_labels",issue_numbers=numbers,labels=selection.labels)
    if action == "add_labels":
        existing = {x.casefold() if isinstance(x,str) else x.name.casefold() for x in original.labels}
        added = [n for n in selection.labels if n.casefold() not in existing]
        if len(added)==1:
            return Selection(action="remove_label",issue_numbers=numbers,labels=added)
    if action in ("assign","unassign"):
        previous = {u.login.casefold() for u in original.assignees}
        changed = [u for u in selection.assignees if (u.casefold() in previous)==(action=="unassign")]
        if changed:
            return Selection(action="assign" if action=="unassign" else "unassign",
                             issue_numbers=numbers,assignees=changed)
    if action in ("set_milestone","clear_milestone"):
        if original.milestone:
            return Selection(action="set_milestone",issue_numbers=numbers,milestone_number=original.milestone.number)
        return Selection(action="clear_milestone",issue_numbers=numbers)
    return None


@router.post("/history/{preview_id}/undo/{number}")
async def undo(preview_id: str, number: int, scope: Scope, session: Database, request: Request) -> Plan:
    """Prepare a new inverse action for review. Confirmation is still required."""
    row = session.scalar(select(IssueAction).filter_by(**scope,id=preview_id))
    if not row or not row.confirmed_at:
        raise HTTPException(404,"Action missing.")
    outcome = next((o for o in outcomes.validate_json(row.outcomes) if o.number==number),None)
    if not outcome or outcome.status!="succeeded" or not outcome.undo:
        raise HTTPException(409,"No reversible change recorded for this issue.")
    source = Plan.model_validate_json(row.plan)
    current = session.scalar(select(Issue).filter_by(**scope,number=number))
    if current is None or not any(i.id==current.id for i in source.issues):
        raise HTTPException(409,"Issue identity changed.")
    return await preview(outcome.undo,scope,session,request)
