"""Parse supported English requests without evaluating user or issue text."""
import re
from typing import Literal

from pydantic import BaseModel

from app.embeddings.vectors import normalize


class Filters(BaseModel):
    status: Literal["open", "closed", "all"] = "open"
    category: str | None = None
    priority: str | None = None
    severity: str | None = None
    keywords: list[str]
    issue_numbers: list[int]


class Intent(BaseModel):
    intent: Literal["search_issues", "preview_close"]
    filters: Filters


_CATEGORIES = {"bugs": "bug", "bug": "bug", "features": "feature", "feature": "feature",
               "docs": "docs", "documentation": "docs", "questions": "question", "question": "question"}
_FILLER = set("all any me the a an for about regarding related to with of that are is in on and issues issue "
              "tickets ticket please containing matching marked as".split())
_PRIORITY = r"critical|high|medium|low"
_SEVERITY = r"critical|major|minor|trivial"


def unique(values: list[str], field: str) -> str | None:
    if len(set(values)) > 1:
        raise ValueError(f"Specify only one {field}.")
    return values[0] if values else None


def parse(command: str) -> Intent:
    text = normalize(command).casefold().rstrip(".?!")
    if re.search(r"\b(not|except|without|exclude|excluding|or|unless|never|don't|reopen|delete|assign|merge|label)\b|[;|]", text):
        raise ValueError("Use one positive search or close request without exclusions.")
    verb = re.match(r"^(?:please )?(find|show|list|search|display|resolve|close)\b", text)
    closing = bool(verb and verb[1] in ("close", "resolve"))
    if verb:
        text = text[verb.end():].strip()
    if re.search(r"\b(close|resolve)\b", text):
        raise ValueError("Start a separate request with close or resolve.")
    if re.search(r"#\d+\s*[-?]\s*#?\d+", text):
        raise ValueError("List each issue number individually.")
    ids = list(dict.fromkeys(int(n) for n in re.findall(r"(?<!\w)#([0-9]+)\b", text)))
    text = re.sub(r"(?<!\w)#[0-9]+\b", " ", text)
    if "#" in text or any(n <= 0 or n > 2**63 - 1 for n in ids):
        raise ValueError("Use positive issue numbers like #12.")
    text = re.sub(r"\bfeature[ -]+requests?\b", "feature", text)
    text = re.sub(r"\b(?:sign[ -]?in|log[ -]in)\b", "login", text)
    statuses = re.findall(r"\b(open|closed|resolved)\b", text)
    status = unique(["closed" if s == "resolved" else s for s in statuses], "status")
    both = bool(re.search(r"\b(?:any status|all states|all statuses)\b", text))
    if both and status:
        raise ValueError("Specify only one status.")
    if closing and (both or status == "closed"):
        raise ValueError("Only open issues can be previewed for closing.")
    text = re.sub(r"\b(?:open|closed|resolved|any status|all states|all statuses)\b", " ", text)
    fields: dict[str, str | None] = {}
    for field, options in (("priority", _PRIORITY), ("severity", _SEVERITY)):
        pattern = rf"\b(?:({options})[ -]+{field}|{field}[ :=-]+({options}))\b"
        fields[field] = unique([a or b for a, b in re.findall(pattern, text)], field)
        text = re.sub(pattern, " ", text)
    if re.search(r"\b(priority|severity)\b", text):
        raise ValueError("Specify a supported priority or severity.")
    words = re.findall(r"\w+", text)
    category = unique([_CATEGORIES[w] for w in words if w in _CATEGORIES], "category")
    keywords = list(dict.fromkeys(w for w in words if w not in _CATEGORIES and w not in _FILLER))
    if not (keywords or ids or category or any(fields.values())):
        if closing or not re.search(r"\b(issues?|tickets?)\b", text):
            raise ValueError("Specify an issue number, topic or classification filter.")
    filters = Filters(status="all" if both else "closed" if status == "closed" else "open",
                      category=category, priority=fields["priority"], severity=fields["severity"],
                      keywords=keywords, issue_numbers=ids)
    return Intent(intent="preview_close" if closing else "search_issues", filters=filters)


def topic_words(text: str) -> set[str]:
    normalized = re.sub(r"\b(?:sign[ -]?in|log[ -]in)\b", "login", normalize(text).casefold())
    return {re.sub(r"^crash(?:es|ing|ed)$", "crash", w) for w in re.findall(r"\w+", normalized)}
