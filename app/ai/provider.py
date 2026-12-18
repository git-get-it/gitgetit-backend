from typing import TypedDict


class IssueContent(TypedDict):
    title: str
    body: str | None
    comments: list[str | None]


class ProviderError(Exception):
    """Safe for callers to report without exposing provider payloads."""


class ProviderLimitError(ProviderError):
    """The provider rejected the request due to a usage or rate limit."""
