"""Shared domain failures for the CLI, parsers and persistence."""

from __future__ import annotations


class DomainError(RuntimeError):
    def __init__(self, message: str, hint: str | None = None):
        super().__init__(message)
        self.hint = hint


class InputError(DomainError):
    pass


class TaskNotFoundError(DomainError):
    pass


class AmbiguousTaskError(DomainError):
    def __init__(self, query: str, candidates: list[dict]):
        super().__init__(f"匹配多条任务: {query}")
        self.candidates = candidates


class SnapshotConsistencyError(DomainError):
    pass


class MutationRejectedError(DomainError):
    pass


class WriteOutcomeUnknownError(DomainError):
    pass


class WriteVerificationError(DomainError):
    pass


class ConflictError(DomainError):
    pass
