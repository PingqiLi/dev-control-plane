"""External providers (GitHub REST/GraphQL)."""

from .github import (
    GitHubIssue,
    GitHubPRSnapshot,
    GitHubProvider,
    MergeOutcomeUnknown,
    parse_issue_task_metadata,
)

__all__ = [
    "GitHubIssue",
    "GitHubPRSnapshot",
    "GitHubProvider",
    "MergeOutcomeUnknown",
    "parse_issue_task_metadata",
]
