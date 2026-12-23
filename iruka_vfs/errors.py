"""Errors about a workspace's rows in the database. A leaf module: it imports nothing else here."""

from __future__ import annotations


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
