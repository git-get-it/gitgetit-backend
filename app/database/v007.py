"""One single-use action preview with durable per-issue outcomes."""
STATEMENTS = (
    """CREATE TABLE issue_actions (
        id VARCHAR PRIMARY KEY NOT NULL,
        account_id INTEGER NOT NULL,
        repository_id INTEGER NOT NULL,
        created_at DATETIME NOT NULL,
        confirmed_at DATETIME,
        plan VARCHAR NOT NULL,
        outcomes VARCHAR NOT NULL,
        FOREIGN KEY (account_id, repository_id) REFERENCES repositories(account_id, id) ON DELETE CASCADE
    )""",
    "CREATE INDEX ix_actions_scope ON issue_actions(account_id, repository_id, confirmed_at)",
)
