STATEMENTS = (
    """CREATE TABLE repository_preferences (
        account_id INTEGER NOT NULL, repository_id INTEGER NOT NULL, name VARCHAR NOT NULL,
        value VARCHAR NOT NULL, PRIMARY KEY(account_id,repository_id,name),
        FOREIGN KEY(account_id,repository_id) REFERENCES repositories(account_id,id) ON DELETE CASCADE
    )""",
)
