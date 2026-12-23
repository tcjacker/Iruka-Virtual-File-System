from __future__ import annotations

import unittest
import warnings
from dataclasses import dataclass, field

from iruka_vfs.service_ops.access_mode import (
    assert_workspace_access_mode,
    assert_workspace_readable,
    workspace_access_mode_for_runtime,
)
from iruka_vfs.service_ops.bootstrap import workspace_access_mode_from_metadata


@dataclass
class DummyWorkspace:
    id: int
    tenant_id: str
    metadata_json: dict = field(default_factory=dict)


class AccessModeIsGoneTest(unittest.TestCase):
    """The old helpers still answer, and no stored mode changes the answer."""

    def test_a_stored_mode_is_ignored(self) -> None:
        workspace = DummyWorkspace(id=7, tenant_id="tenant-a", metadata_json={"virtual_access_mode": "agent"})
        self.assertEqual(workspace_access_mode_for_runtime(workspace, 7, "tenant-a"), "host")
        self.assertEqual(assert_workspace_access_mode(workspace, tenant_key="tenant-a", required_mode="host"), "host")
        self.assertEqual(assert_workspace_access_mode(workspace, tenant_key="tenant-a", required_mode="agent"), "agent")
        self.assertEqual(assert_workspace_readable(workspace, tenant_key="tenant-a"), "host")

    def test_metadata_helper_still_reads_the_old_key(self) -> None:
        self.assertEqual(workspace_access_mode_from_metadata(None), "host")
        self.assertEqual(workspace_access_mode_from_metadata({"virtual_access_mode": "invalid"}), "host")

    def test_importing_the_helpers_does_not_warn(self) -> None:
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            import importlib

            importlib.reload(importlib.import_module("iruka_vfs.service_ops.access_mode"))


if __name__ == "__main__":
    unittest.main()
