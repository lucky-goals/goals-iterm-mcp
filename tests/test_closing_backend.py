"""Focused tests for the iTerm lifecycle backend seams."""

from __future__ import annotations

import os
import signal
import unittest

from goals_iterm_mcp.closing_backend import ClosingBackend
from goals_iterm_mcp.errors import DomainError
from goals_iterm_mcp.process_inspection import MacOSProcessProvider, ProcessRecord, _executable_name


def make_row(session_id: str = "s1", *, tab: str = "t1", window: str = "w1"):
    return {
        "session_id": session_id,
        "window_id": window,
        "tab_id": tab,
        "title": "Shell",
        "target": {
            "session_id": session_id,
            "session_epoch": f"epoch-{session_id}",
            "broker_epoch": "broker",
        },
    }


class Point:
    def __init__(self, x: int, y: int):
        self.x = x
        self.y = y


class Prompt:
    state = "EDITING"
    command_range = (Point(4, 2), Point(4, 2))


class NativeSession:
    def __init__(self, owner):
        self.owner = owner
        self.close_calls = []

    async def async_close(self, *, force=False):
        self.close_calls.append(force)
        self.owner.rows.clear()


class VariableSession(NativeSession):
    def __init__(self, owner, variables):
        super().__init__(owner)
        self.variables = dict(variables)
        self.reads = []

    async def async_get_variable(self, name):
        self.reads.append(name)
        return self.variables.get(name)


class FakeBackend:
    def __init__(self, rows):
        self.rows = list(rows)
        self.native = NativeSession(self)
        for item in self.rows:
            item["_session"] = self.native
        self.snapshot_calls = 0

    async def list_sessions(self):
        self.snapshot_calls += 1
        return [dict(item) for item in self.rows]


class ProcessEvidence:
    def __init__(self, *, identity=None, active_jobs=None, foreground=False):
        self.identity = identity or {"pid": 123, "start": "start-a"}
        self.active_jobs = [] if active_jobs is None else active_jobs
        self.foreground = foreground

    def __call__(self, row):
        return {
            "available": True,
            "identity": self.identity,
            "active_jobs": list(self.active_jobs),
            "stopped_jobs": [],
            "foreground": self.foreground,
        }


class SequenceProcessEvidence:
    def __init__(self, values):
        self.values = list(values)
        self.calls = 0

    def __call__(self, row):
        index = min(self.calls, len(self.values) - 1)
        self.calls += 1
        return dict(self.values[index])

    def interrupt_foreground(self, identity, row=None, probe=None):
        return {"sent": "SIGINT", "pid": identity["pid"]}

    def verify_interrupt(self, identity, row=None, probe=None):
        return {"verified": True, "complete": True}


class ClosingBackendTests(unittest.IsolatedAsyncioTestCase):
    def _backend(self, rows=None, process=None, prompt=None):
        backend = FakeBackend(rows or [make_row()])
        adapter = ClosingBackend(
            backend,
            process_provider=process or ProcessEvidence(),
            prompt_reader=prompt or (lambda row: Prompt()),
        )
        return backend, adapter

    async def test_snapshot_normalizes_title_and_probe_requires_empty_prompt(self):
        backend, adapter = self._backend()
        rows = await adapter.snapshot()
        self.assertEqual(rows[0]["name"], "Shell")
        probe = await adapter.probe(rows[0])
        self.assertEqual(probe["state"], "idle")
        self.assertEqual(probe["identity"]["pid"], 123)

    async def test_running_and_finished_prompts_fail_closed(self):
        backend, adapter = self._backend()

        class Running(Prompt):
            state = "RUNNING"

        probe = await adapter.probe((await adapter.snapshot())[0])
        self.assertEqual(probe["state"], "idle")

        adapter.prompt_reader = lambda row: Running()
        probe = await adapter.probe((await adapter.snapshot())[0])
        self.assertEqual(probe["state"], "busy")

        class Finished(Prompt):
            state = "FINISHED"

        adapter.prompt_reader = lambda row: Finished()
        probe = await adapter.probe((await adapter.snapshot())[0])
        self.assertEqual(probe["state"], "unknown")

    async def test_active_child_makes_editing_prompt_busy(self):
        _, adapter = self._backend(process=ProcessEvidence(active_jobs=[{"pid": 99}]))
        probe = await adapter.probe((await adapter.snapshot())[0])
        self.assertEqual(probe["state"], "busy")
        self.assertEqual(probe["reason"], "active_job_on_tty")

    async def test_close_forwards_native_force_once_and_verifies_disappearance(self):
        backend, adapter = self._backend()
        row = (await adapter.snapshot())[0]
        probe = await adapter.probe(row)
        await adapter.exit_session(row, probe, force=False)
        await adapter.close_target("session", "s1", [row], force=True)
        self.assertEqual(backend.native.close_calls, [True])
        self.assertEqual(backend.rows, [])

    async def test_changed_membership_refuses_before_native_write(self):
        backend, adapter = self._backend()
        row = (await adapter.snapshot())[0]
        probe = await adapter.probe(row)
        await adapter.exit_session(row, probe)
        changed = make_row("s2")
        changed["_session"] = backend.native
        backend.rows[:] = [changed]
        with self.assertRaises(DomainError) as ctx:
            await adapter.close_target("session", "s1", [row])
        self.assertEqual(ctx.exception.code, "TARGET_GONE")
        self.assertEqual(backend.native.close_calls, [])

    async def test_new_process_after_exit_is_refused(self):
        process = ProcessEvidence(identity={"pid": 123, "start": "start-a"})
        backend, adapter = self._backend(process=process)
        row = (await adapter.snapshot())[0]
        probe = await adapter.probe(row)
        await adapter.exit_session(row, probe)
        process.identity = {"pid": 456, "start": "start-b"}
        with self.assertRaises(DomainError) as ctx:
            await adapter.close_target("session", "s1", [row])
        self.assertEqual(ctx.exception.code, "PROCESS_IDENTITY_CHANGED")
        self.assertEqual(backend.native.close_calls, [])

    async def test_missing_prompt_integration_is_unknown(self):
        _, adapter = self._backend(prompt=lambda row: None)
        probe = await adapter.probe((await adapter.snapshot())[0])
        self.assertEqual(probe["state"], "unknown")
        self.assertEqual(probe["reason"], "prompt_unavailable")
        self.assertFalse(probe["prompt"]["available"])

    async def test_unknown_prompt_with_active_process_is_busy(self):
        _, adapter = self._backend(
            process=ProcessEvidence(active_jobs=[{"pid": 99}]),
            prompt=lambda row: None,
        )
        probe = await adapter.probe((await adapter.snapshot())[0])
        self.assertEqual(probe["state"], "busy")
        self.assertEqual(probe["reason"], "active_job_on_tty")
        self.assertEqual(probe["prompt"]["reason"], "prompt_unavailable")

    async def test_process_provider_none_is_explicitly_unavailable(self):
        _, adapter = self._backend(process=lambda row: None)
        probe = await adapter.probe((await adapter.snapshot())[0])
        self.assertEqual(probe["state"], "unknown")
        self.assertEqual(probe["reason"], "process_inspection_unavailable")
        diagnostic = adapter.diagnostic((await adapter.snapshot())[0], probe)
        self.assertIs(diagnostic["process"]["available"], False)
        self.assertEqual(diagnostic["process"]["reason"], "process_inspection_unavailable")

    async def test_diagnostic_projection_omits_resume_argv_and_raw_reasons(self):
        backend = FakeBackend([make_row()])

        class CliAdapter:
            def probe(self, row, process):
                return {
                    "state": "busy",
                    "reason": "secret command and environment",
                    "identity": {"pid": 200, "start": "cli-start"},
                    "identity_source": "claude_pid",
                    "activity_evidence_gap": "CLI provider exposes no current task lifecycle evidence",
                    "blocked_code": "SECRET / raw adapter detail",
                    "cli_sessions": [
                        {
                            "cli": "codex",
                            "chat_uuid": "12345678-1234-4234-8234-123456789abc",
                            "identity_source": "process_open_file",
                            "persistence_status": "saved",
                            "resume": {"argv": ["--secret-token"]},
                        }
                    ],
                }

        adapter = ClosingBackend(
            backend,
            cli_adapter=CliAdapter(),
            process_provider=ProcessEvidence(),
            prompt_reader=lambda row: Prompt(),
        )
        row = (await adapter.snapshot())[0]
        probe = await adapter.probe(row)
        diagnostic = adapter.diagnostic(row, probe)
        self.assertEqual(diagnostic["cli"]["activity"]["state"], "busy")
        self.assertEqual(diagnostic["cli"]["identity_source"], "claude_pid")
        self.assertEqual(
            diagnostic["cli"]["activity"]["evidence_gap"],
            "ACTIVITY_EVIDENCE_UNAVAILABLE",
        )
        self.assertEqual(diagnostic["cli"]["blocked_code"], "PROBE_UNAVAILABLE")
        self.assertEqual(diagnostic["close_readiness"]["status"], "blocked")
        self.assertFalse(diagnostic["close_readiness"]["ready"])
        self.assertNotIn("SECRET", str(diagnostic))
        self.assertNotIn("resume", str(diagnostic))
        self.assertNotIn("secret", str(diagnostic))

    async def test_probe_reads_process_binding_variables_from_exact_session(self):
        row = make_row()
        backend = FakeBackend([row])
        variable_session = VariableSession(
            backend,
            {"jobPid": "321", "tty": "ttys004", "jobName": "zsh", "path": "/tmp/work"},
        )
        row["_session"] = variable_session
        seen = []

        def provider(evidence_row):
            seen.append(evidence_row)
            return {
                "available": True,
                "identity": {"pid": 321, "start": "shell-start"},
                "active_jobs": [],
                "stopped_jobs": [],
                "foreground": False,
            }

        adapter = ClosingBackend(
            backend,
            process_provider=provider,
            prompt_reader=lambda row: Prompt(),
        )
        probe = await adapter.probe((await adapter.snapshot())[0])
        self.assertEqual(probe["state"], "idle")
        self.assertEqual(seen[0]["job_pid"], "321")
        self.assertEqual(seen[0]["tty"], "ttys004")
        self.assertEqual(variable_session.reads, ["jobPid", "tty", "jobName", "path"])

    async def test_force_unknown_empty_shell_can_exit_and_close(self):
        backend, adapter = self._backend(prompt=lambda row: None)
        row = (await adapter.snapshot())[0]
        probe = await adapter.probe(row)
        self.assertEqual(probe["state"], "unknown")
        result = await adapter.exit_session(row, probe, force=True)
        self.assertFalse(result["task_interrupted"])
        await adapter.close_target("session", "s1", [row], force=True)
        self.assertEqual(backend.native.close_calls, [True])

    async def test_verified_exit_that_auto_removes_session_is_already_closed(self):
        backend, adapter = self._backend()
        row = (await adapter.snapshot())[0]
        probe = await adapter.probe(row)
        await adapter.exit_session(row, probe)
        backend.rows.clear()
        await adapter.close_target("session", "s1", [row], force=False)
        self.assertEqual(backend.native.close_calls, [])

    async def test_new_sibling_job_after_interrupt_is_refused(self):
        backend = FakeBackend([make_row()])
        process = SequenceProcessEvidence(
            [
                {
                    "available": True,
                    "identity": {"pid": 200, "start": "job-start"},
                    "active_jobs": [{"pid": 200, "identity": {"pid": 200, "start": "job-start"}}],
                    "stopped_jobs": [],
                    "foreground": True,
                },
                {
                    "available": True,
                    "identity": {"pid": 100, "start": "shell-start"},
                    "active_jobs": [],
                    "stopped_jobs": [],
                    "foreground": False,
                },
                {
                    "available": True,
                    "identity": {"pid": 100, "start": "shell-start"},
                    "active_jobs": [{"pid": 201, "identity": {"pid": 201, "start": "sibling-start"}}],
                    "stopped_jobs": [],
                    "foreground": True,
                },
            ]
        )
        adapter = ClosingBackend(
            backend,
            process_provider=process,
            prompt_reader=lambda row: Prompt(),
        )
        row = (await adapter.snapshot())[0]
        probe = await adapter.probe(row)
        await adapter.exit_session(row, probe, force=True)
        with self.assertRaises(DomainError) as ctx:
            await adapter.close_target("session", "s1", [row], force=True)
        self.assertEqual(ctx.exception.code, "ACTIVITY_CHANGED")
        self.assertEqual(backend.native.close_calls, [])

    async def test_verified_interrupt_accepts_iTerm_auto_removed_session(self):
        backend = FakeBackend([make_row()])

        class AutoRemovingProcessEvidence:
            def __call__(self, row):
                return {
                    "available": True,
                    "identity": {"pid": 200, "start": "job-start"},
                    "active_jobs": [
                        {"pid": 200, "identity": {"pid": 200, "start": "job-start"}}
                    ],
                    "stopped_jobs": [],
                    "foreground": True,
                }

            def interrupt_foreground(self, identity, row=None, probe=None):
                backend.rows.clear()
                return {"sent": "SIGINT", "pid": identity["pid"]}

            def verify_interrupt(self, identity, row=None, probe=None):
                return {"verified": True, "complete": True}

        adapter = ClosingBackend(
            backend,
            process_provider=AutoRemovingProcessEvidence(),
            prompt_reader=lambda row: Prompt(),
        )
        row = (await adapter.snapshot())[0]
        probe = await adapter.probe(row)
        result = await adapter.exit_session(row, probe, force=True)
        self.assertTrue(result["task_interrupted"])
        self.assertEqual(backend.rows, [])

    async def test_cli_child_identity_overrides_shell_identity(self):
        backend = FakeBackend([make_row()])
        class CliProcessEvidence(ProcessEvidence):
            def verify_interrupt(self, identity, row=None, probe=None):
                return {"verified": True, "complete": True}

        process = CliProcessEvidence(
            identity={"pid": 100, "start": "shell-start"},
            active_jobs=[
                {
                    "pid": 200,
                    "identity": {"pid": 200, "start": "cli-start"},
                    "executable": "claude",
                }
            ],
            foreground=True,
        )
        seen = {}

        class CliAdapter:
            class Binding:
                process_start = "cli-start"

            def binding(self, session_id):
                return self.Binding()

            def probe(self, row, process):
                return {
                    "state": "busy",
                    "reason": "cli busy",
                    "identity": {"pid": 200, "process_start": "cli-start"},
                    "cli_sessions": [{"chat_uuid": "12345678-1234-4234-8234-123456789abc"}],
                }

            def exit_session(self, row, probe, force=False):
                seen["probe"] = probe
                return {"cli_exit_status": "exited", "verified": True}

        adapter = ClosingBackend(
            backend,
            cli_adapter=CliAdapter(),
            process_provider=process,
            prompt_reader=lambda row: Prompt(),
        )
        row = (await adapter.snapshot())[0]
        probe = await adapter.probe(row)
        self.assertEqual(probe["identity"]["pid"], 200)
        self.assertEqual(probe["identity"]["start"], "cli-start")
        await adapter.exit_session(row, probe, force=True)
        self.assertEqual(seen["probe"]["identity"]["pid"], 200)

    async def test_diagnostic_projects_bounded_process_jobs_and_verified_ancestors(self):
        row = make_row()
        active_jobs = [
            {
                "identity": {"pid": 200 + index, "start": f"job-{index}", "tty": "ttys004"},
                "executable": "python",
                "foreground": index == 0,
                "command": "python --private-prompt",
                "argv": ["--private-prompt"],
                "environment": {"TOKEN": "private"},
            }
            for index in range(33)
        ]
        stopped_jobs = [
            {
                "identity": {"pid": 300, "start": "stopped-job", "tty": "ttys004"},
                "executable": "vim",
                "foreground": False,
                "command": "vim private.txt",
            },
            {"identity": {"pid": 301}, "executable": "python", "foreground": False},
        ]
        process = {
            "available": True,
            "identity": {"pid": 100, "start": "shell-start", "tty": "ttys004"},
            "tty": "ttys004",
            "active_jobs": active_jobs,
            "stopped_jobs": stopped_jobs,
            "ignored_ancestors": [
                {
                    "identity": {"pid": 50, "start": "login-start", "tty": "ttys004"},
                    "executable": "login",
                    "classification": "verified_login_ancestor",
                    "classification_reason": "stable_same_tty_direct_parent_of_shell",
                    "argv": ["--secret"],
                },
                {
                    "identity": {"pid": 51, "start": "unverified-start", "tty": "ttys004"},
                    "executable": "python",
                    "classification": "verified_login_ancestor",
                    "classification_reason": "stable_same_tty_direct_parent_of_shell",
                },
            ],
            "command": "raw command must not escape",
        }

        diagnostic = ClosingBackend.diagnostic(
            row,
            {"state": "busy", "reason": "active_job_on_tty", "process": process},
        )
        projected = diagnostic["process"]

        self.assertEqual(projected["active_job_count"], 33)
        self.assertEqual(len(projected["active_jobs"]), 32)
        self.assertTrue(projected["active_jobs_truncated"])
        self.assertEqual(
            projected["active_jobs"][0],
            {
                "identity": {"pid": 200, "start": "job-0", "tty": "ttys004"},
                "identity_status": "stable",
                "program": "python",
                "classification": "active_job",
                "foreground": True,
            },
        )
        self.assertEqual(projected["stopped_job_count"], 2)
        self.assertEqual(projected["stopped_jobs"][0]["classification"], "stopped_job")
        self.assertEqual(projected["stopped_jobs"][0]["identity_status"], "stable")
        self.assertEqual(projected["stopped_jobs"][1]["identity_status"], "unavailable")
        self.assertEqual(len(projected["ignored_ancestors"]), 1)
        self.assertEqual(projected["ignored_ancestors"][0]["executable"], "login")
        self.assertNotIn("private", str(diagnostic))
        self.assertNotIn("secret", str(diagnostic))

    async def test_force_signal_verification_failure_carries_unknown_side_effect(self):
        events = []
        backend = FakeBackend([make_row()])
        identity = {"pid": 200, "start": "job-start", "tty": "ttys001"}

        class FailingVerificationProcess:
            def __call__(self, row):
                return {
                    "available": True,
                    "identity": identity,
                    "active_jobs": [{"pid": 200, "identity": identity}],
                    "stopped_jobs": [],
                    "foreground": True,
                }

            def interrupt_foreground(self, identity, row=None, probe=None):
                events.append("signal")
                return {"sent": "SIGINT", "pid": identity["pid"]}

            def verify_interrupt(self, identity, row=None, probe=None):
                return False

        adapter = ClosingBackend(
            backend,
            process_provider=FailingVerificationProcess(),
            prompt_reader=lambda row: Prompt(),
        )
        row = (await adapter.snapshot())[0]
        probe = await adapter.probe(row)

        with self.assertRaises(DomainError) as ctx:
            await adapter.exit_session(row, probe, force=True)

        self.assertEqual(ctx.exception.code, "INTERRUPT_UNVERIFIED")
        self.assertEqual(ctx.exception.side_effect_status, "unknown")
        self.assertEqual(events, ["signal"])

    async def test_ended_session_pane_probes_exited_and_closes_without_force(self):
        raw_row = make_row("s1")
        backend = FakeBackend([raw_row])
        var_session = VariableSession(
            backend,
            {"jobPid": None, "pid": 555, "tty": "/dev/ttys009", "jobName": None, "path": "/tmp"},
        )
        backend.native = var_session
        backend.rows[0]["_session"] = var_session
        provider = MacOSProcessProvider(enabled=True, own_pid=900)
        provider.list_processes = lambda: [
            ProcessRecord(900, 1, 900, 900, "ttys000", "S", "mcp-start", "python"),
        ]
        adapter = ClosingBackend(
            backend,
            process_provider=provider,
            prompt_reader=lambda current: None,
        )

        rows = await adapter.snapshot()
        probe = await adapter.probe(rows[0])
        self.assertIn("pid", var_session.reads)
        self.assertEqual(probe["state"], "exited")
        self.assertTrue(probe.get("session_ended"))
        self.assertEqual(probe["reason"], "session_processes_exited")

        diag = adapter.diagnostic(rows[0], probe)
        self.assertEqual(diag["terminal_activity"]["state"], "exited")
        self.assertTrue(diag["close_readiness"]["ready"])
        self.assertEqual(diag["close_readiness"]["reason"], "session_already_exited")

        exit_result = await adapter.exit_session(rows[0], probe, force=False)
        self.assertEqual(exit_result["cli_exit_status"], "not_needed")
        self.assertFalse(exit_result["task_interrupted"])
        await adapter.close_target("session", "s1", rows, force=False)
        self.assertEqual(var_session.close_calls, [False])

    async def test_pre_signal_unknown_errors_mark_side_effect_not_attempted(self):
        backend, adapter = self._backend(
            process=lambda current: {
                "available": True,
                "identity": None,
                "active_jobs": [{"pid": 77}],
                "stopped_jobs": [],
                "foreground": True,
            },
            prompt=lambda current: None,
        )
        row = (await adapter.snapshot())[0]
        probe = await adapter.probe(row)

        with self.assertRaises(DomainError) as ctx:
            await adapter.exit_session(row, probe, force=True)

        self.assertEqual(ctx.exception.code, "PROCESS_IDENTITY_UNKNOWN")
        self.assertEqual(ctx.exception.side_effect_status, "not_attempted")

    async def test_close_target_polls_brief_delayed_disappearance(self):
        class DelayedNativeSession(NativeSession):
            async def async_close(self, *, force=False):
                self.close_calls.append(force)
                self.owner.remaining_polls = 1

        class DelayedBackend(FakeBackend):
            def __init__(self, rows):
                super().__init__(rows)
                self.remaining_polls = None
                self.native = DelayedNativeSession(self)
                for item in self.rows:
                    item["_session"] = self.native

            async def list_sessions(self):
                self.snapshot_calls += 1
                if self.remaining_polls is not None:
                    if self.remaining_polls > 0:
                        self.remaining_polls -= 1
                        return [dict(item) for item in self.rows]
                    self.rows.clear()
                return [dict(item) for item in self.rows]

        backend = DelayedBackend([make_row("s1")])
        adapter = ClosingBackend(
            backend,
            process_provider=ProcessEvidence(),
            prompt_reader=lambda current: Prompt(),
        )
        rows = await adapter.snapshot()
        probe = await adapter.probe(rows[0])
        await adapter.exit_session(rows[0], probe, force=False)
        await adapter.close_target("session", "s1", rows, force=False)
        self.assertEqual(backend.native.close_calls, [False])
        self.assertEqual(backend.rows, [])


class ProcessInspectionTests(unittest.TestCase):
    def test_ps_runner_uses_argv_and_redacts_command_arguments(self):
        calls = []

        class Completed:
            stdout = "  12  1  12  12 ttys001 S+ Mon Oct 20 10:00:00 2026 /bin/zsh --secret=value\n"

        def runner(argv, **kwargs):
            calls.append((argv, kwargs))
            return Completed()

        provider = MacOSProcessProvider(runner=runner, enabled=True, own_pid=900)
        record = provider.get(12)
        self.assertIsNotNone(record)
        self.assertEqual(record.executable, "zsh")
        self.assertNotIn("secret", record.as_dict())
        self.assertEqual(calls[0][0][0:2], ["ps", "-ww"])
        self.assertNotIn("--secret=value", calls[0][0])
        self.assertFalse(calls[0][1].get("shell", True))

    def test_foreground_leaf_job_is_seen_when_job_pid_is_not_shell(self):
        provider = MacOSProcessProvider(enabled=True, own_pid=900)
        provider.list_processes = lambda: [
            ProcessRecord(10, 1, 10, 20, "ttys001", "S", "shell", "zsh"),
            ProcessRecord(20, 10, 20, 20, "ttys001", "R", "job", "python"),
        ]
        evidence = provider.inspect({"job_pid": 20, "tty": "ttys001"})
        self.assertEqual(evidence["identity"]["pid"], 20)
        self.assertEqual([item["pid"] for item in evidence["active_jobs"]], [20])
        self.assertTrue(evidence["foreground"])

    def test_shell_job_pid_binds_foreground_child_for_interruption(self):
        provider = MacOSProcessProvider(enabled=True, own_pid=900)
        provider.list_processes = lambda: [
            ProcessRecord(10, 1, 10, 20, "ttys001", "S", "shell", "zsh"),
            ProcessRecord(20, 10, 20, 20, "ttys001", "R", "job", "python"),
        ]
        evidence = provider.inspect({"job_pid": 10, "tty": "ttys001"})
        self.assertEqual(evidence["identity"]["pid"], 20)
        self.assertTrue(evidence["foreground"])

    def test_detached_descendant_remains_in_scoped_job_census(self):
        provider = MacOSProcessProvider(enabled=True, own_pid=900)
        provider.list_processes = lambda: [
            ProcessRecord(10, 1, 10, 20, "ttys001", "S", "shell", "zsh"),
            ProcessRecord(20, 10, 20, 20, "ttys001", "R", "job", "python"),
            ProcessRecord(21, 20, 21, 21, None, "R", "child", "worker"),
        ]
        evidence = provider.inspect({"job_pid": 20, "tty": "ttys001"})
        self.assertEqual(
            {item["pid"] for item in evidence["active_jobs"]},
            {20, 21},
        )

    def test_stale_foreground_pid_does_not_count_idle_shell_as_job(self):
        provider = MacOSProcessProvider(enabled=True, own_pid=900)
        provider.list_processes = lambda: [
            ProcessRecord(10, 1, 10, 10, "ttys001", "S", "shell", "zsh"),
        ]
        evidence = provider.inspect({"job_pid": 20, "tty": "ttys001"})
        self.assertEqual(evidence["active_jobs"], [])
        self.assertIsNone(evidence["identity"])

    def test_stable_same_tty_login_direct_parent_is_benign(self):
        provider = MacOSProcessProvider(enabled=True, own_pid=900)
        provider.list_processes = lambda: [
            ProcessRecord(5, 1, 5, 5, "ttys001", "S", "login-start", "login"),
            ProcessRecord(10, 5, 10, 10, "ttys001", "S", "shell-start", "zsh"),
        ]

        evidence = provider.inspect({"job_pid": 10, "tty": "ttys001"})

        self.assertEqual(evidence["active_jobs"], [])
        self.assertEqual(evidence["processes"], [])
        self.assertEqual(
            evidence["ignored_ancestors"],
            [
                {
                    "identity": {
                        "pid": 5,
                        "start_time": "login-start",
                        "start": "login-start",
                        "starttime": "login-start",
                        "tty": "ttys001",
                    },
                    "executable": "login",
                    "classification": "verified_login_ancestor",
                    "classification_reason": "stable_same_tty_direct_parent_of_shell",
                }
            ],
        )

    def test_login_name_alone_does_not_make_same_tty_process_benign(self):
        provider = MacOSProcessProvider(enabled=True, own_pid=900)
        provider.list_processes = lambda: [
            ProcessRecord(5, 1, 5, 5, "ttys001", "S", "login-start", "login"),
            ProcessRecord(10, 1, 10, 10, "ttys001", "S", "shell-start", "zsh"),
        ]

        evidence = provider.inspect({"job_pid": 10, "tty": "ttys001"})

        self.assertEqual([item["pid"] for item in evidence["active_jobs"]], [5])
        self.assertEqual(evidence["ignored_ancestors"], [])

    def test_login_parent_without_stable_identity_remains_a_blocking_job(self):
        provider = MacOSProcessProvider(enabled=True, own_pid=900)
        provider.list_processes = lambda: [
            ProcessRecord(5, 1, 5, 5, "ttys001", "S", None, "login"),
            ProcessRecord(10, 5, 10, 10, "ttys001", "S", "shell-start", "zsh"),
        ]

        evidence = provider.inspect({"job_pid": 10, "tty": "ttys001"})

        self.assertEqual([item["pid"] for item in evidence["active_jobs"]], [5])
        self.assertEqual(evidence["ignored_ancestors"], [])

    def test_interrupt_signals_exact_verified_foreground_group(self):
        signals = []
        provider = MacOSProcessProvider(
            enabled=True,
            own_pid=900,
            signaler=lambda pid, value: signals.append((pid, value)),
        )
        provider.list_processes = lambda: [
            ProcessRecord(900, 1, 900, 900, "ttys000", "S", "mcp", "python"),
            ProcessRecord(10, 1, 10, 20, "ttys001", "S", "shell", "zsh"),
            ProcessRecord(20, 10, 20, 20, "ttys001", "R", "job", "python"),
        ]
        result = provider.interrupt_foreground(
            {"pid": 20, "start": "job", "tty": "ttys001"},
            {"job_pid": 20, "tty": "ttys001"},
            {},
        )
        self.assertEqual(result["pid"], 20)
        self.assertEqual(signals, [(-20, signal.SIGINT)])

    def test_empty_process_table_does_not_prove_interrupt_completion(self):
        provider = MacOSProcessProvider(enabled=True, own_pid=900)
        provider.list_processes = lambda: []
        result = provider.verify_interrupt(
            {"pid": os.getpid(), "start": "unavailable"},
            {},
            {},
        )
        self.assertFalse(result["verified"])

    def test_surviving_observed_child_blocks_interrupt_completion(self):
        provider = MacOSProcessProvider(enabled=True, own_pid=900, verify_timeout=0.05)
        provider.list_processes = lambda: [
            ProcessRecord(21, 1, 21, 21, "none", "R", "child", "python"),
        ]
        result = provider.verify_interrupt(
            {"pid": 20, "start": "job", "tty": "ttys001"},
            {},
            {
                "process": {
                    "active_jobs": [
                        {"identity": {"pid": 20, "start": "job", "tty": "ttys001"}},
                        {"identity": {"pid": 21, "start": "child", "tty": "ttys001"}},
                    ],
                    "stopped_jobs": [],
                }
            },
        )
        self.assertFalse(result["verified"])

    def test_executable_name_resolves_node_launched_dsh_and_dsh_tui_safely(self):
        self.assertEqual(
            _executable_name(
                '/opt/homebrew/bin/node /opt/homebrew/bin/dsh headless --session-id s-1 "secret token=xyz"'
            ),
            "dsh",
        )
        self.assertEqual(
            _executable_name(
                "node --max-old-space-size 4096 /Users/u/.nvm/versions/node/v22/bin/dst --resume abc"
            ),
            "dsh-tui",
        )
        self.assertEqual(
            _executable_name("node /tmp/node_modules/@deepseek-ai/dsh/lib/bin.js"),
            "dsh",
        )
        self.assertEqual(
            _executable_name(
                "node /tmp/node_modules/@deepseek-harness-tui/dsh-tui/lib/types/dsh-adapter/host-entry.js"
            ),
            "dsh-tui",
        )
        self.assertEqual(_executable_name("node -e \"console.log('dsh')\""), "node")
        self.assertEqual(_executable_name("node /tmp/other.js dsh --resume 123"), "node")

    def test_diagnostic_preserves_dsh_session_ids_and_wrapper_cli(self):
        row = make_row()
        chat_id = "session-12345678-1234-4234-8234-1234567890ab"
        probe = {
            "state": "busy",
            "reason": "active_job_on_tty",
            "identity": {"pid": 202, "start": "dsh-start", "tty": "ttys004"},
            "process": {
                "available": True,
                "identity": {"pid": 100, "start": "shell-start", "tty": "ttys004"},
                "tty": "ttys004",
                "active_jobs": [
                    {
                        "identity": {"pid": 201, "start": "tui-start", "tty": "ttys004"},
                        "executable": "dsh-tui",
                        "foreground": False,
                    },
                    {
                        "identity": {"pid": 202, "start": "dsh-start", "tty": "ttys004"},
                        "executable": "dsh",
                        "foreground": True,
                    },
                ],
                "stopped_jobs": [],
            },
            "cli_evidence": {
                "recognized": True,
                "cli": "dsh",
                "identity": {"pid": 202, "start": "dsh-start", "tty": "ttys004"},
                "activity": "busy",
                "source": "process_open_file",
                "reason": "active_job_on_tty",
            },
            "cli_sessions": [
                {
                    "cli": "dsh",
                    "chat_uuid": chat_id,
                    "identity_source": "process_open_file",
                    "identity_status": "verified",
                    "persistence_status": "saved",
                }
            ],
        }

        diag = ClosingBackend.diagnostic(row, probe)

        self.assertTrue(diag["cli"]["recognized"])
        self.assertEqual(diag["cli"]["name"], "dsh")
        self.assertEqual(diag["cli"]["sessions"][0]["chat_uuid"], chat_id)
        self.assertEqual(diag["cli"]["sessions"][0]["persistence_status"], "saved")
        self.assertEqual(diag["close_readiness"]["status"], "blocked")

        observed_wrapper_cli = ClosingBackend._observed_cli_name(
            row,
            probe["process"],
            {"reason": "dsh-tui has no passive foreground chat-id API"},
            (),
        )
        self.assertEqual(observed_wrapper_cli, "dsh-tui")

    def test_executable_name_and_diagnostic_preserve_agy_identity(self):
        self.assertEqual(
            _executable_name(
                "/Users/example/.local/bin/agy --model gemini-4-neon-high --conversation 12345678-1234-4234-8234-1234567890ab"
            ),
            "agy",
        )
        row = make_row()
        chat_id = "12345678-1234-4234-8234-1234567890ab"
        verified_probe = {
            "state": "busy",
            "reason": "active_job_on_tty",
            "identity": {"pid": 301, "start": "agy-start", "tty": "ttys005"},
            "process": {
                "available": True,
                "identity": {"pid": 100, "start": "shell-start", "tty": "ttys005"},
                "tty": "ttys005",
                "active_jobs": [
                    {
                        "identity": {"pid": 301, "start": "agy-start", "tty": "ttys005"},
                        "executable": "agy",
                        "foreground": True,
                    }
                ],
                "stopped_jobs": [],
            },
            "cli_evidence": {
                "recognized": True,
                "cli": "agy",
                "identity": {"pid": 301, "start": "agy-start", "tty": "ttys005"},
                "activity": "unknown",
                "source": "process_open_file",
                "reason": "recognized CLI has no registered process binding",
            },
            "cli_sessions": [
                {
                    "cli": "agy",
                    "chat_uuid": chat_id,
                    "identity_source": "process_open_file",
                    "identity_status": "verified",
                    "persistence_status": "saved",
                }
            ],
        }
        diag = ClosingBackend.diagnostic(row, verified_probe)
        self.assertTrue(diag["cli"]["recognized"])
        self.assertEqual(diag["cli"]["name"], "agy")
        self.assertEqual(diag["cli"]["sessions"][0]["chat_uuid"], chat_id)
        self.assertEqual(diag["cli"]["sessions"][0]["persistence_status"], "saved")
        self.assertEqual(diag["close_readiness"]["status"], "blocked")

        missing_probe = dict(
            verified_probe,
            blocked_code="CLI_IDENTITY_MISSING",
            cli_evidence={
                "recognized": True,
                "cli": "agy",
                "identity": {"pid": 301, "start": "agy-start", "tty": "ttys005"},
                "activity": "unknown",
                "source": "agy_pid",
                "reason": "agy has no single recoverable foreground chat session",
                "blocked_code": "CLI_IDENTITY_MISSING",
            },
            cli_sessions=[],
        )
        missing_diag = ClosingBackend.diagnostic(row, missing_probe)
        self.assertTrue(missing_diag["cli"]["recognized"])
        self.assertEqual(missing_diag["cli"]["name"], "agy")
        self.assertEqual(missing_diag["cli"]["identity_source"], "agy_pid")
        self.assertEqual(
            missing_diag["cli"]["activity"]["reason"],
            "agy has no single recoverable foreground chat session",
        )

    def test_diagnostic_preserves_kiro_v3_sess_id_and_lease_source(self):
        row = make_row()
        sess_id = "sess_12345678-1234-4234-8234-1234567890ab"
        probe = {
            "state": "busy",
            "reason": "active_job_on_tty",
            "identity": {"pid": 401, "start": "kiro-start", "tty": "ttys007"},
            "process": {
                "available": True,
                "identity": {"pid": 100, "start": "shell-start", "tty": "ttys007"},
                "tty": "ttys007",
                "active_jobs": [
                    {
                        "identity": {"pid": 401, "start": "kiro-start", "tty": "ttys007"},
                        "executable": "kiro-cli",
                        "foreground": True,
                    }
                ],
                "stopped_jobs": [],
            },
            "cli_evidence": {
                "recognized": True,
                "cli": "kiro",
                "identity": {"pid": 401, "start": "kiro-start", "tty": "ttys007"},
                "activity": "unknown",
                "source": "kiro_session_lease",
                "reason": "Kiro process identity is bound; task activity is not passively exposed",
            },
            "cli_sessions": [
                {
                    "cli": "kiro",
                    "chat_uuid": sess_id,
                    "identity_source": "kiro_session_lease",
                    "identity_status": "verified",
                    "persistence_status": "saved",
                }
            ],
        }
        diag = ClosingBackend.diagnostic(row, probe)
        self.assertTrue(diag["cli"]["recognized"])
        self.assertEqual(diag["cli"]["name"], "kiro")
        self.assertEqual(diag["cli"]["identity_source"], "kiro_session_lease")
        self.assertEqual(diag["cli"]["sessions"][0]["chat_uuid"], sess_id)
        self.assertEqual(diag["cli"]["sessions"][0]["identity_source"], "kiro_session_lease")
        self.assertEqual(diag["cli"]["sessions"][0]["persistence_status"], "saved")
        self.assertEqual(
            diag["cli"]["activity"]["reason"],
            "Kiro process identity is bound; task activity is not passively exposed",
        )

    def test_diagnostic_preserves_grok_session_and_missing_reason(self):
        row = make_row()
        chat_id = "01950a2c-7b4d-7e20-8a11-1234567890ab"
        verified_probe = {
            "state": "busy",
            "reason": "active_job_on_tty",
            "identity": {"pid": 501, "start": "grok-start", "tty": "ttys008"},
            "process": {
                "available": True,
                "identity": {"pid": 100, "start": "shell-start", "tty": "ttys008"},
                "tty": "ttys008",
                "active_jobs": [
                    {
                        "identity": {"pid": 501, "start": "grok-start", "tty": "ttys008"},
                        "executable": "grok",
                        "foreground": True,
                    }
                ],
                "stopped_jobs": [],
            },
            "cli_evidence": {
                "recognized": True,
                "cli": "grok",
                "identity": {"pid": 501, "start": "grok-start", "tty": "ttys008"},
                "activity": "unknown",
                "source": "process_open_file",
                "reason": "CLI provider exposes no current task lifecycle evidence",
            },
            "cli_sessions": [
                {
                    "cli": "grok",
                    "chat_uuid": chat_id,
                    "identity_source": "process_open_file",
                    "identity_status": "verified",
                    "persistence_status": "saved",
                }
            ],
        }
        diag = ClosingBackend.diagnostic(row, verified_probe)
        self.assertTrue(diag["cli"]["recognized"])
        self.assertEqual(diag["cli"]["name"], "grok")
        self.assertEqual(diag["cli"]["sessions"][0]["chat_uuid"], chat_id)
        self.assertEqual(diag["cli"]["sessions"][0]["persistence_status"], "saved")
        self.assertEqual(diag["close_readiness"]["status"], "blocked")

        missing_probe = dict(
            verified_probe,
            blocked_code="CLI_IDENTITY_MISSING",
            cli_evidence={
                "recognized": True,
                "cli": "grok",
                "identity": {"pid": 501, "start": "grok-start", "tty": "ttys008"},
                "activity": "unknown",
                "source": "grok_pid",
                "reason": "grok has no single recoverable foreground chat session",
                "blocked_code": "CLI_IDENTITY_MISSING",
            },
            cli_sessions=[],
        )
        missing_diag = ClosingBackend.diagnostic(row, missing_probe)
        self.assertTrue(missing_diag["cli"]["recognized"])
        self.assertEqual(missing_diag["cli"]["name"], "grok")
        self.assertEqual(missing_diag["cli"]["identity_source"], "grok_pid")
        self.assertEqual(
            missing_diag["cli"]["activity"]["reason"],
            "grok has no single recoverable foreground chat session",
        )


if __name__ == "__main__":
    unittest.main()
