"""Before v004, every batch ran on Ollama."""

STATEMENTS = (
    "ALTER TABLE triage_jobs ADD COLUMN provider VARCHAR NOT NULL DEFAULT 'ollama'",
)
