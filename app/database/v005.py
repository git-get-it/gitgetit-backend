"""One reusable embedding per account, repository, issue and selected model."""

STATEMENTS = (
    """CREATE TABLE issue_embeddings (
        issue_id INTEGER NOT NULL,
        provider VARCHAR NOT NULL,
        model VARCHAR NOT NULL,
        account_id INTEGER NOT NULL,
        repository_id INTEGER NOT NULL,
        revision VARCHAR NOT NULL,
        input_hash VARCHAR NOT NULL,
        vector BLOB NOT NULL,
        embedded_at DATETIME NOT NULL,
        PRIMARY KEY (issue_id, provider, model, account_id, repository_id),
        FOREIGN KEY (account_id, repository_id, issue_id)
            REFERENCES issues (account_id, repository_id, id) ON DELETE CASCADE
    )""",
    """CREATE INDEX ix_embeddings_scope
       ON issue_embeddings (account_id, repository_id, provider, model)""",
)
