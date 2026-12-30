"""Errors about a workspace's rows in the database. A leaf module: it imports nothing else here."""

from __future__ import annotations


class IncompleteWorkspaceSnapshot(ValueError):
    """The stored mirror has lost one or more parts of its snapshot."""


class ChangeHistoryExpired(RuntimeError):
    """The caller needs events that have already left the retention window.

    A manual reader may resume after earliest_sequence - 1. A named consumer
    must explicitly recover its cursor before delivery can resume.
    """

    def __init__(
        self, *, workspace_id: int, tenant_id: str, consumer: str | None,
        after: int, earliest_sequence: int, latest_sequence: int, latest_event_id: str,
    ):
        super().__init__(
            f"workspace {workspace_id} change history after sequence {after} has expired. "
            f"Retained sequences are {earliest_sequence} through {latest_sequence}"
        )
        self.workspace_id = workspace_id
        self.tenant_id = tenant_id
        self.consumer = consumer
        self.after = after
        self.earliest_sequence = earliest_sequence
        self.latest_sequence = latest_sequence
        self.latest_event_id = latest_event_id


class WorkspaceDurabilityError(RuntimeError):
    """A durable operation could not confirm its SQL or mirror state.

    committed is False before COMMIT, None if its outcome is unknown and
    True if the database committed but publication or result preparation failed.
    """

    def __init__(self, message: str, *, committed: bool | None = False):
        super().__init__(message)
        self.committed = committed


class WorkspaceNotCommittedError(RuntimeError):
    """The workspace row is not in the database as another connection sees it.

    Setting a workspace up writes and commits on a connection of the library's own, so that
    whatever a mirror was built from is in the database for good. That connection cannot
    see a row the caller has added but not committed.
    """


class WorkspaceRowsMissing(RuntimeError):
    """A live mirror has no rows behind it in the database.

    A mirror is only published after its rows are committed, so this means they were removed
    afterwards: the host deleted the workspace's rows, or the database lost them (a restore
    from backup, a failover to a replica that was behind). Nothing can be saved, and it must
    not look saved: updating a row that is not there changes nothing and reports no error.
    """
