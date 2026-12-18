"""Opt-in scheduled issue actions. Each rule name runs at most once per issue."""
import asyncio
from datetime import UTC, datetime
from typing import Literal, Self

from fastapi import HTTPException
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from app.api import actions
from app.api.cache import RepositoryScope, active_account_id
from app.api.workspace import View, filtered
from app.database.models import RepositoryPreference
from app.database.session import transaction


class Rule(BaseModel, extra="forbid"):
    name: str = Field(pattern=r"^[A-Za-z0-9_-]{1,48}$")
    filters: View
    action: Literal["close", "reopen", "add_labels", "remove_label", "assign", "unassign", "comment"]
    labels: list[str] = Field(default_factory=list)
    assignees: list[str] = Field(default_factory=list)
    body: str | None = None
    reason: Literal["completed", "not_planned", "duplicate"] | None = None
    related_number: int | None = None

    def selection(self, number: int) -> actions.Selection:
        return actions.Selection.model_validate({
            **self.model_dump(exclude={"name", "filters"}), "issue_numbers": [number]
        })

    @model_validator(mode="after")
    def validate_rule(self) -> Self:
        self.selection(2 if self.related_number == 1 else 1)
        view = self.filters
        if not any((view.label, view.author, view.assignee, view.milestone, view.status,
                    view.issue_type, view.category, view.priority, view.severity,
                    view.text, view.stale_days, view.created_since, view.created_before)):
            raise ValueError("Provide a filter beyond issue state.")
        if self.action in ("close", "reopen"):
            if view.state != ("open" if self.action == "close" else "closed"):
                raise ValueError("Close open issues or reopen closed issues.")
            if not (view.label or view.stale_days):
                raise ValueError("State changes require a trigger label or inactivity period.")
        if self.reason == "duplicate" and not view.label:
            raise ValueError("Duplicate closure requires a trigger label and original issue.")
        return self


class Match(BaseModel):
    rule: str
    updated_at: datetime
    issue_id: int
    selection: actions.Selection

    @property
    def key(self) -> str:
        return f"attempt:{self.rule}:{self.issue_id}"


def matches(db: Session, scope: RepositoryScope, rules: list[Rule], limit: int) -> list[Match]:
    seen = set(db.scalars(select(RepositoryPreference.name).filter_by(**scope).where(
        RepositoryPreference.name.startswith("attempt:"))))
    result: list[Match] = []
    selected: set[int] = set()
    for rule in rules:
        for issue in filtered(scope, db, rule.filters):
            if issue.id in selected or issue.number == rule.related_number:
                continue
            match = Match(rule=rule.name, updated_at=issue.updated_at, issue_id=issue.id, selection=rule.selection(issue.number))
            if match.key in seen:
                continue
            labels = {x if isinstance(x, str) else x.name for x in issue.labels}
            users = {u.login.casefold() for u in issue.assignees}
            targets = {u.casefold() for u in rule.assignees}
            if ((rule.action == "add_labels" and set(rule.labels) <= labels)
                or (rule.action == "remove_label" and not labels.intersection(rule.labels))
                or (rule.action == "assign" and targets <= users)
                or (rule.action == "unassign" and not targets.intersection(users))):
                continue
            result.append(match)
            selected.add(issue.id)
            if len(result) == limit:
                return result
    return result


class Attempt(BaseModel):
    rule: str
    issue_number: int
    preview_id: str
    started_at: datetime
    status: str = "unknown"


async def apply_rules(engine: Engine, scope: RepositoryScope, repo: str, raw: str,
                      rules: list[Rule], limit: int) -> None:
    # Recurring consent cannot approve future issue state transitions.
    rules = [rule for rule in rules if rule.action not in ("close", "reopen")]
    if not rules:
        return
    def candidates() -> list[Match]:
        with Session(engine) as db:
            db.connection().exec_driver_sql("BEGIN")
            return matches(db, scope, rules, limit)

    for index, match in enumerate(await asyncio.to_thread(candidates)):
        if index:
            await asyncio.sleep(1)
        if await active_account_id() != scope["account_id"]:
            raise HTTPException(409, "Account changed during automation.")
        plan = await asyncio.to_thread(actions.store_plan, engine, scope, match.selection, None, repo)
        attempt = Attempt(rule=match.rule, issue_number=plan.issues[0].number,
                          preview_id=plan.preview_id, started_at=datetime.now(UTC))
        key = {**scope, "name": match.key}
        with transaction(engine) as db:
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            schedule = db.get(RepositoryPreference, {**scope, "name": "automation"})
            if not schedule or schedule.value != raw:
                return
            if db.get(RepositoryPreference, key) or plan.issues[0].id != match.issue_id:
                continue
            if match not in matches(db, scope, rules, limit):
                continue
            # Reserve before sending. Never replay an ambiguous network outcome.
            db.add(RepositoryPreference(**key, value=attempt.model_dump_json()))
        confirmation = actions.Confirmation(**match.selection.model_dump(),
                                            preview_id=plan.preview_id, confirm=True)
        with Session(engine) as db:
            history = await actions.execute_confirmation(confirmation, scope, db, engine)
        attempt.status = history.results[0].status
        with transaction(engine) as db:
            db.get_one(RepositoryPreference, key).value = attempt.model_dump_json()
        if attempt.status != "succeeded":
            raise HTTPException(409, "Rule stopped. Review automation attempts and action history.")

