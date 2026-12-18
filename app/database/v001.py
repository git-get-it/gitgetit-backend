"""Initial SQLite schema. Keep this snapshot immutable."""

STATEMENTS = (
    """CREATE TABLE accounts (
    id INTEGER NOT NULL,
    login VARCHAR NOT NULL,
    PRIMARY KEY (id)
)""",
    """CREATE TABLE repositories (
    account_id INTEGER NOT NULL,
    id INTEGER NOT NULL,
    full_name VARCHAR NOT NULL,
    html_url VARCHAR NOT NULL,
    private BOOLEAN NOT NULL,
    archived BOOLEAN NOT NULL,
    has_issues BOOLEAN NOT NULL,
    last_synced_at DATETIME,
    PRIMARY KEY (account_id, id),
    FOREIGN KEY(account_id) REFERENCES accounts (id) ON DELETE CASCADE
)""",
    """CREATE TABLE issues (
    id INTEGER NOT NULL,
    number INTEGER NOT NULL,
    title VARCHAR NOT NULL,
    body VARCHAR,
    author_login VARCHAR,
    html_url VARCHAR NOT NULL,
    state VARCHAR NOT NULL,
    comment_count INTEGER NOT NULL,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    closed_at DATETIME,
    account_id INTEGER NOT NULL,
    repository_id INTEGER NOT NULL,
    PRIMARY KEY (id, account_id, repository_id),
    FOREIGN KEY(account_id, repository_id) REFERENCES repositories (account_id, id) ON DELETE CASCADE,
    UNIQUE (account_id, repository_id, number),
    CHECK (state IN ('open', 'closed'))
)""",
    """CREATE INDEX ix_issues_state ON issues (account_id, repository_id, state, updated_at)""",
    """CREATE TABLE labels (
    id INTEGER NOT NULL,
    name VARCHAR NOT NULL,
    color VARCHAR NOT NULL,
    description VARCHAR,
    account_id INTEGER NOT NULL,
    repository_id INTEGER NOT NULL,
    PRIMARY KEY (id, account_id, repository_id),
    FOREIGN KEY(account_id, repository_id) REFERENCES repositories (account_id, id) ON DELETE CASCADE
)""",
    """CREATE TABLE comments (
    id INTEGER NOT NULL,
    issue_id INTEGER NOT NULL,
    author_login VARCHAR,
    body VARCHAR,
    html_url VARCHAR NOT NULL,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    account_id INTEGER NOT NULL,
    repository_id INTEGER NOT NULL,
    PRIMARY KEY (id, account_id, repository_id),
    FOREIGN KEY(account_id, repository_id, issue_id) REFERENCES issues (account_id, repository_id, id) ON DELETE CASCADE
)""",
    """CREATE INDEX ix_comments_issue ON comments (account_id, repository_id, issue_id)""",
    """CREATE TABLE issue_labels (
    issue_id INTEGER NOT NULL,
    label_id INTEGER NOT NULL,
    account_id INTEGER NOT NULL,
    repository_id INTEGER NOT NULL,
    PRIMARY KEY (issue_id, label_id, account_id, repository_id),
    FOREIGN KEY(account_id, repository_id, issue_id) REFERENCES issues (account_id, repository_id, id) ON DELETE CASCADE,
    FOREIGN KEY(account_id, repository_id, label_id) REFERENCES labels (account_id, repository_id, id) ON DELETE CASCADE
)""",
)
