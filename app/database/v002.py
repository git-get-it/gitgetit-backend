"""Latest successful classification for each issue and provider/model pair."""

STATEMENTS = (
    """CREATE TABLE classifications (
        issue_id INTEGER NOT NULL,
        provider VARCHAR NOT NULL,
        model VARCHAR NOT NULL,
        input_hash VARCHAR NOT NULL,
        classified_at DATETIME NOT NULL,
        result_json VARCHAR NOT NULL,
        account_id INTEGER NOT NULL,
        repository_id INTEGER NOT NULL,
        PRIMARY KEY (issue_id, provider, model, account_id, repository_id),
        FOREIGN KEY (account_id, repository_id, issue_id)
            REFERENCES issues (account_id, repository_id, id) ON DELETE CASCADE
    )""",
    """CREATE INDEX ix_classifications_scope
       ON classifications (account_id, repository_id, issue_id)""",
)
