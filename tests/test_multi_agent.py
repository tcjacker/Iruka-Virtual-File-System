from __future__ import annotations

import threading
import unittest

from iruka_vfs import build_workspace_seed, create_workspace
from iruka_vfs.sqlalchemy_models import VFSWorkspace
from tests import test_ephemeral_redis_flow as _redis_harness
from tests import test_workspace_converged_api as _converged
from tests.support import without_background_checkpoints

FILES = {
    "/workspace/alpha/notes.md": "alpha\n",
    "/workspace/beta/notes.md": "beta\n",
    "/workspace/shared.log": "",
}


class AgentsShareAWorkspaceTest(_converged.ConvergedApiTestBase):
    """Several named agents on one workspace: one tree, a working directory each."""

    def test_each_agent_has_its_own_working_directory(self) -> None:
        handle = self._handle(2001, FILES)
        with self.SessionLocal() as db:
            self.assertEqual(handle.run(db, "cd alpha && pwd", agent="a")["stdout"], "/workspace/alpha")
            self.assertEqual(handle.run(db, "cd beta && pwd", agent="b")["cwd"], "/workspace/beta")
            first = handle.run(db, "cat notes.md && echo from-a > made.md", agent="a")
            self.assertEqual((first["agent"], first["cwd"], first["stdout"]), ("a", "/workspace/alpha", "alpha\n"))
            self.assertEqual(handle.run(db, "cat notes.md", agent="b")["stdout"], "beta\n")
            # The caller without a name is a third party with its own place.
            plain = handle.run(db, "pwd")
            self.assertEqual((plain["stdout"], "agent" in plain), ("/workspace", False))
            self.assertEqual(handle.read_file(db, "/workspace/alpha/made.md"), "from-a\n")
            # One tree: what one agent writes the other reads.
            self.assertEqual(handle.run(db, "cat ../alpha/made.md", agent="b")["stdout"], "from-a\n")

    def test_a_session_keeps_its_agent_and_two_sessions_may_be_open(self) -> None:
        handle = self._handle(2002, FILES)
        with self.SessionLocal() as db:
            with handle.agent_session(db, agent="a") as first, handle.agent_session(db, agent="b") as second:
                first.run("cd alpha")
                second.run("cd beta")
                handle.write(db, "/workspace/alpha/host.md", "host")
                self.assertEqual(first.run("ls")["stdout"], "host.md\nnotes.md")
                self.assertEqual(second.run("ls")["stdout"], "notes.md")
            # The directory is the agent's, not the session's: a later session finds it again.
            with handle.agent_session(db, agent="a") as again:
                self.assertEqual(again.run("pwd")["stdout"], "/workspace/alpha")
            self.assertEqual(handle.bash(db, "pwd", agent="b")["stdout"], "/workspace/beta")

    def test_a_directory_moved_or_removed_by_another_agent(self) -> None:
        handle = self._handle(2003, FILES)
        with self.SessionLocal() as db:
            handle.run(db, "cd alpha", agent="a")
            self.assertEqual(handle.run(db, "mv /workspace/alpha /workspace/gamma", agent="b")["exit_code"], 0)
            self.assertEqual(handle.run(db, "pwd && cat notes.md", agent="a")["stdout"], "/workspace/gamma\nalpha\n")
            self.assertEqual(handle.run(db, "rm -r /workspace/gamma", agent="b")["exit_code"], 0)
            # Its directory is gone: the agent is back at the start, not on a dead id.
            self.assertEqual(handle.run(db, "pwd", agent="a")["stdout"], "/workspace")
            self.assertEqual(handle.run(db, "ls", agent="a")["stdout"], "beta/\nshared.log")

    def test_a_new_directory_stays_the_working_directory_after_a_save(self) -> None:
        handle = self._handle(2004, FILES)
        stack = without_background_checkpoints(self.SessionLocal)
        self.addCleanup(stack.close)
        with self.SessionLocal() as db:
            # bash does not save: the directory has a temporary id until flush gives it a real one.
            handle.bash(db, "mkdir -p fresh/inner && cd fresh/inner && echo x > f.txt", agent="a")
            self.assertTrue(handle.flush(db))
            self.assertEqual(handle.bash(db, "pwd && cat f.txt", agent="a")["stdout"], "/workspace/fresh/inner\nx\n")

    def test_task_guidance_is_kept_per_agent(self) -> None:
        from iruka_vfs.service_ops.state import get_workspace_state_store

        handle = self._handle(2005, FILES)
        with self.SessionLocal() as db:
            handle.run(db, "echo draft > /workspace/alpha/draft.md", agent="a")
            handle.run(db, "cat /workspace/beta/notes.md", agent="b")
            mirror = get_workspace_state_store().get_workspace_mirror(2005, tenant_key="test-tenant")
            self.assertEqual(set(mirror.agents), {"a", "b"})
            self.assertNotEqual(mirror.agents["a"].get("guidance"), mirror.agents["b"].get("guidance"))
            # Agents are not written into the host's workspace metadata.
            self.assertNotIn("agents", handle.workspace.metadata_json)

    def test_agent_names_are_checked(self) -> None:
        handle = self._handle(2006, FILES)
        with self.SessionLocal() as db:
            for name in ("", "has space", "../x", "x" * 65, "-lead"):
                with self.subTest(name=name), self.assertRaisesRegex(ValueError, "invalid agent name"):
                    handle.run(db, "pwd", agent=name)
            for name in ("a", "agent-1", "team:reviewer", "user@host", "A.b_c"):
                self.assertEqual(handle.run(db, "pwd", agent=name)["agent"], name)

    def test_agents_and_the_host_work_at_the_same_time(self) -> None:
        handle = self._handle(2007, FILES)
        agents, rounds = 6, 25
        errors: list[BaseException] = []
        start = threading.Barrier(agents + 1)

        def agent_turn(index: int) -> None:
            name = f"agent-{index}"
            try:
                with self.SessionLocal() as db:
                    start.wait(timeout=10)
                    with handle.agent_session(db, agent=name) as shell:
                        shell.run(f"mkdir -p /workspace/work/{name} && cd /workspace/work/{name}")
                        for step in range(rounds):
                            # Relative paths: a working directory that leaked from another agent
                            # would put the line in the wrong file.
                            result = shell.run(f"echo {name}:{step} >> own.log && echo {name}:{step} >> /workspace/shared.log")
                            if result["exit_code"] != 0 or result["cwd"] != f"/workspace/work/{name}":
                                raise AssertionError(f"{name} step {step}: {result['cwd']} {result['stderr']}")
            except BaseException as exc:  # noqa: BLE001 - reported by the main thread
                errors.append(exc)

        def host_turn() -> None:
            try:
                with self.SessionLocal() as db:
                    start.wait(timeout=10)
                    for step in range(rounds):
                        handle.append(db, "/workspace/shared.log", f"host:{step}\n")
                        handle.write(db, f"/workspace/host/{step}.md", f"note {step}")
                        handle.edit(db, f"/workspace/host/{step}.md", "note", "edited")
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=agent_turn, args=(index,)) for index in range(agents)]
        threads.append(threading.Thread(target=host_turn))
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        self.assertFalse([thread for thread in threads if thread.is_alive()], "a thread is stuck")
        self.assertEqual(errors, [])

        with self.SessionLocal() as db:
            shared = handle.read_file(db, "/workspace/shared.log").splitlines()
            self.assertEqual(len(shared), (agents + 1) * rounds)
            self.assertEqual(len(set(shared)), len(shared))
            for index in range(agents):
                name = f"agent-{index}"
                own = handle.read_file(db, f"/workspace/work/{name}/own.log").splitlines()
                # Each agent's lines arrive in its own order, whatever the others did meanwhile.
                self.assertEqual(own, [f"{name}:{step}" for step in range(rounds)])
                self.assertEqual([line for line in shared if line.startswith(f"{name}:")], own)
            self.assertEqual(handle.read_file(db, f"/workspace/host/{rounds - 1}.md"), f"edited {rounds - 1}")
            self.assertTrue(handle.flush(db))


class AgentsOnRedisTest(unittest.TestCase):
    """The same with the mirror in Redis, where every command starts from a stored copy."""

    def setUp(self) -> None:
        _redis_harness.EphemeralRedisFlowTest.setUp(self)

    def tearDown(self) -> None:
        _redis_harness.EphemeralRedisFlowTest.tearDown(self)

    def _handle(self, workspace_id: int):
        key = f"runtime:agents-{workspace_id}"
        row = VFSWorkspace(id=workspace_id, tenant_id="test-tenant", runtime_key=key, metadata_json={})
        seed = build_workspace_seed(runtime_key=key, tenant_id="test-tenant", workspace_files=FILES)
        return create_workspace(workspace=row, tenant_id="test-tenant", workspace_seed=seed)

    def test_working_directories_survive_the_round_trip_through_the_store(self) -> None:
        handle = self._handle(2101)
        with self.SessionLocal() as db:
            handle.run(db, "cd alpha", agent="a")
            handle.run(db, "mkdir -p beta/deep && cd beta/deep", agent="b")
            handle.run(db, "cd /workspace/beta")
            self.assertEqual(handle.run(db, "pwd", agent="a", guidance="compact")["stdout"], "/workspace/alpha")
            self.assertEqual(handle.run(db, "pwd", agent="b", guidance="compact")["stdout"], "/workspace/beta/deep")
            self.assertEqual(handle.run(db, "pwd", guidance="compact")["stdout"], "/workspace/beta")
            handle.close(db)

    def test_agents_in_threads(self) -> None:
        handle = self._handle(2102)
        agents, rounds = 4, 10
        errors: list[BaseException] = []
        with self.SessionLocal() as db:
            handle.ensure(db, include_tree=False)

        def agent_turn(index: int) -> None:
            name = f"agent-{index}"
            try:
                with self.SessionLocal() as db:
                    handle.bash(db, f"mkdir -p /workspace/work/{name} && cd /workspace/work/{name}", agent=name, guidance="compact")
                    for step in range(rounds):
                        result = handle.bash(
                            db, f"echo {name}:{step} >> own.log && echo {name}:{step} >> /workspace/shared.log", agent=name, guidance="compact"
                        )
                        if result["exit_code"] != 0:
                            raise AssertionError(result["stderr"])
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=agent_turn, args=(index,)) for index in range(agents)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        self.assertEqual(errors, [])
        with self.SessionLocal() as db:
            shared = handle.read_file(db, "/workspace/shared.log").splitlines()
            self.assertEqual(sorted(shared), sorted(f"agent-{index}:{step}" for index in range(agents) for step in range(rounds)))
            for index in range(agents):
                own = handle.read_file(db, f"/workspace/work/agent-{index}/own.log").splitlines()
                self.assertEqual(own, [f"agent-{index}:{step}" for step in range(rounds)])
            handle.close(db)


if __name__ == "__main__":
    unittest.main()
