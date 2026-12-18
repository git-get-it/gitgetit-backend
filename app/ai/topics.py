"""Deterministic, local issue grouping. Each issue has a single primary topic."""
from collections import Counter, defaultdict
import re
from typing import NamedTuple

from app.duplicate_detection.detector import terms
from app.embeddings.vectors import normalize


class TopicInput(NamedTuple):
    number: int
    title: str
    body: str
    labels: tuple[str, ...]


# Keep synonymous names together. Project-specific topics use repeated title terms.
TOPICS = {
    "Login": r"log[ -]?(?:in|on)|logging in|sign[ -]?in|signin|signed in|auth(?:entication)?|oauth2?|sso|2fa|passwords?",
    "Registration": r"sign[ -]?up|register|registration",
    "Logout": r"log[ -]?out|sign[ -]?out",
    "Caching": r"cach(?:e|es|ing|ed)|redis",
    "Search": r"search(?:ing)?|filters?|indexing",
    "Permissions": r"permissions?|access control|authorization|roles?",
    "Notifications": r"notifications?|alerts?|emails?",
    "Installation": r"install(?:ation|ing|er)?|setup",
    "Sync": r"sync(?:hronization|ing|ed)?|webhooks?",
    "Database": r"database|sqlite|postgres(?:ql)?|sql|migrations?",
    "Payments": r"billing|payments?|checkout|invoices?",
    "Files": r"files?|uploads?|downloads?|attachments?",
    "Performance": r"performance|slow|memory|latency|cpu",
    "Settings": r"settings|preferences|configuration",
    "Interface": r"layout|sidebar|themes?|buttons?|ui|css|dark mode",
    "API": r"api|endpoints?|graphql|rest",
    "Testing": r"tests?|testing|ci|workflow",
    "Documentation": r"docs?|documentation|readme",
}
PATTERNS = [(topic, re.compile(r"\b(?:" + pattern + r")\b")) for topic, pattern in TOPICS.items()]
SKIP = set("""add update improve remove change fixed fixes crashes crash cannot fails fail failed failing
new show shows missing support make use using allow implement request feature enhancement question
after before during while only also able want possible more than help wanted good first triage
errors page screen fails doesn unexpected getting get user users from should issues version
windows macos linux incorrect wrong issue refactor don't steps reproduce expected behavior""".split())


def normalize_title(value: str) -> str:
    return normalize(value).casefold().replace("_", " ")


def known(value: str) -> str | None:
    for topic, pattern in PATTERNS:
        if pattern.search(value):
            return topic
    return None


def group(rows: list[TopicInput]) -> list[dict]:
    prepared = []
    counts = Counter()
    for row in rows:
        title = normalize_title(row.title)
        # Area labels carry project-specific names, unlike priority or issue kind.
        area = next((re.split(r"[:/]", item, 1)[1].strip() for item in row.labels
                     if re.match(r"^(area|component|topic|module)\s*[:/]", item, re.I)), "")
        topic = known(title) or known(normalize_title(area)) or area.capitalize()
        words = terms(title) - SKIP
        tokens = list(dict.fromkeys(w for w in re.findall(r"\w+", title)
                                     if w in words and len(w) >= 3 and w.isalpha()))
        if not topic:
            counts.update(tokens)
        prepared.append((row, topic, tokens))
    buckets = defaultdict(list)
    for row, topic, tokens in prepared:
        if not topic:
            shared = max(tokens, key=counts.get, default=None)
            if shared and counts[shared] >= 2:
                topic = shared.capitalize()
            else:
                topic = known(normalize_title(' '.join(row.labels))) or known(normalize_title(row.body[:800]))
        buckets[topic or "Other"].append(row.number)
    order = sorted(buckets, key=lambda k: (k == "Other", -len(buckets[k]), k.casefold()))
    return [{"name": name, "numbers": sorted(buckets[name], reverse=True)} for name in order]
