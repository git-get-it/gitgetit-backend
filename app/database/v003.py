"""Local triage job history. Items retain identifiers, never issue text."""

STATEMENTS = (
    """CREATE TABLE triage_jobs (
        id VARCHAR PRIMARY KEY NOT NULL,
        account_id INTEGER NOT NULL,
        repository_id INTEGER NOT NULL,
        model VARCHAR NOT NULL,
        issue_state VARCHAR NOT NULL,
        force BOOLEAN NOT NULL,
        status VARCHAR NOT NULL,
        created_at DATETIME NOT NULL,
        finished_at DATETIME,
        retry_of VARCHAR,
        error VARCHAR,
        FOREIGN KEY (account_id, repository_id)
            REFERENCES repositories (account_id, id) ON DELETE CASCADE
    )""",
    """CREATE INDEX ix_triage_repo ON triage_jobs (account_id, repository_id, created_at)""",
    """CREATE TABLE triage_items (
        job_id VARCHAR NOT NULL REFERENCES triage_jobs (id) ON DELETE CASCADE,
        number INTEGER NOT NULL,
        issue_id INTEGER NOT NULL,
        status VARCHAR NOT NULL,
        error VARCHAR,
        PRIMARY KEY (job_id, number)
    )""",
)
