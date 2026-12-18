"""Per-user preference, available before the first repository sync."""

STATEMENTS = (
    """CREATE TABLE embedding_preferences (
        account_id INTEGER PRIMARY KEY NOT NULL,
        provider VARCHAR NOT NULL,
        model VARCHAR NOT NULL
    )""",
)
