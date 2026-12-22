"""Lifecycle invariants for passive CLI identity evidence.

These tests use only injected ``ps``/``lsof`` output.  They never launch a
CLI, attach to iTerm, or read a user's real transcript.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock
import signal

from goals_iterm_mcp.cli_recovery import CliRecoveryAdapter, _dsh_zstd_executable
from goals_iterm_mcp.closing import CloseService, RecoveryStore
from goals_iterm_mcp.closing_backend import ClosingBackend


PID = os.getpid()
START = "Mon Oct 20 10:00:00 2026"
CHAT = "12345678-1234-4234-8234-1234567890ab"
OTHER_CHAT = "87654321-4321-4321-8123-ba0987654321"


class ProcessEvidenceRunner:
    """Bounded fake for the allowlisted process metadata queries."""

    def __init__(
        self,
        *,
        opened: str | None = None,
        start: str = START,
        executable: str | None = None,
        command: str | None = None,
    ):
        self.opened = opened
        self.start = start
        self.executable = executable
        self.command = command

    def __call__(self, argv, **_kwargs):
        if "pid=,lstart=,state=" in argv:
            return f"{PID} {self.start} R".encode()
        if "comm=" in argv:
            return (self.executable or "").encode()
        if "command=" in argv:
            return (self.command or "").encode()
        if "-Fn" in argv:
            if self.opened is None:
                return b""
            return f"p{PID}\nn{self.opened}\n".encode()
        return b""


class CliRecoveryLifecycleTests(unittest.TestCase):
    def test_registered_pid_uuid_is_only_a_candidate_until_current_artifact(self):
        adapter = CliRecoveryAdapter(runner=ProcessEvidenceRunner())
        adapter.register(
            "s1",
            cli="claude",
            pid=PID,
            process_start=START,
            chat_uuid=CHAT,
        )

        probe = adapter.observe("s1", process_start=START).as_probe()

        self.assertEqual(probe["cli_sessions"][0]["identity_status"], "unverified")
        self.assertEqual(probe["blocked_code"], "CLI_IDENTITY_UNVERIFIED")
        with self.assertRaisesRegex(RuntimeError, "identity evidence is blocked"):
            adapter.exit_session({"session_id": "s1"}, probe, force=True)

    def test_registered_pid_start_reuse_is_reported_even_when_uuid_is_supplied(self):
        runner = ProcessEvidenceRunner(start="Tue Oct 21 10:00:00 2026")
        adapter = CliRecoveryAdapter(runner=runner)
        adapter.register(
            "s1",
            cli="claude",
            pid=PID,
            process_start=START,
            chat_uuid=CHAT,
        )

        probe = adapter.observe("s1", process_start=START).as_probe()

        self.assertEqual(probe["blocked_code"], "PROCESS_IDENTITY_CHANGED")
        self.assertIn("same process instance", probe["evidence_gap"])

    def test_same_pid_exec_to_another_supported_cli_is_not_reused(self):
        runner = ProcessEvidenceRunner(executable="codex")
        adapter = CliRecoveryAdapter(runner=runner)
        adapter.register(
            "s1",
            cli="claude",
            pid=PID,
            process_start=START,
            chat_uuid=CHAT,
        )

        probe = adapter.observe("s1", process_start=START).as_probe()

        self.assertEqual(probe["blocked_code"], "PROCESS_IDENTITY_CHANGED")

    def test_opened_chat_proof_is_not_cached_after_artifact_disappears(self):
        transcript = "/Users/example/.claude/projects/work/" + CHAT + ".jsonl"
        runner = ProcessEvidenceRunner(opened=transcript)
        adapter = CliRecoveryAdapter(runner=runner)
        adapter.register(
            "s1",
            cli="claude",
            pid=PID,
            process_start=START,
            chat_uuid=CHAT,
        )

        first = adapter.observe("s1", process_start=START).as_probe()
        self.assertNotIn("blocked_code", first)
        self.assertEqual(first["cli_sessions"][0]["identity_status"], "verified")

        runner.opened = None
        second = adapter.observe("s1", process_start=START).as_probe()

        self.assertEqual(second["blocked_code"], "CLI_IDENTITY_UNVERIFIED")
        self.assertEqual(second["cli_sessions"][0]["identity_status"], "unverified")

    def test_current_artifact_switch_conflicts_with_registered_chat(self):
        other = "/Users/example/.claude/projects/work/" + OTHER_CHAT + ".jsonl"
        adapter = CliRecoveryAdapter(runner=ProcessEvidenceRunner(opened=other))
        adapter.register(
            "s1",
            cli="claude",
            pid=PID,
            process_start=START,
            chat_uuid=CHAT,
        )

        probe = adapter.observe("s1", process_start=START).as_probe()

        self.assertEqual(probe["blocked_code"], "CLI_IDENTITY_AMBIGUOUS")
        self.assertIn("disagrees", probe["evidence_gap"])

    def test_activity_claim_never_becomes_idle_without_live_event(self):
        transcript = "/Users/example/.claude/projects/work/" + CHAT + ".jsonl"
        adapter = CliRecoveryAdapter(
            runner=ProcessEvidenceRunner(opened=transcript)
        )
        adapter.register(
            "s1",
            cli="claude",
            pid=PID,
            process_start=START,
            chat_uuid=CHAT,
            activity="idle",
        )

        probe = adapter.observe("s1", process_start=START).as_probe()

        self.assertEqual(probe["state"], "unknown")
        self.assertEqual(probe["blocked_code"], "ACTIVITY_EVIDENCE_UNVERIFIED")
        self.assertIn("prompt or lifecycle event", probe["activity_evidence_gap"])

    def test_cursor_current_log_upgrades_registration_without_stale_cache(self):
        with tempfile.TemporaryDirectory(prefix="cursor-agent-logs-") as log_dir:
            log_path = Path(log_dir) / "session-test.log"
            log_path.write_bytes(
                b'{"event":"conversationClassification.init",'
                b'"conversationId":"' + CHAT.encode("ascii") + b'"}\n'
            )
            adapter = CliRecoveryAdapter(
                runner=ProcessEvidenceRunner(opened=str(log_path))
            )
            adapter.register(
                "s1",
                cli="cursor-agent",
                pid=PID,
                process_start=START,
                chat_uuid=CHAT,
            )

            probe = adapter.observe("s1", process_start=START).as_probe()

        self.assertNotIn("blocked_code", probe)
        self.assertEqual(probe["cli_sessions"][0]["identity_status"], "verified")
        self.assertEqual(probe["cli_sessions"][0]["identity_source"], "cursor_pid_log")

    def test_cursor_log_switch_conflicts_with_registered_uuid(self):
        with tempfile.TemporaryDirectory(prefix="cursor-agent-logs-") as log_dir:
            log_path = Path(log_dir) / "session-test.log"
            log_path.write_bytes(
                b'{"event":"conversationClassification.init",'
                b'"conversationId":"' + OTHER_CHAT.encode("ascii") + b'"}\n'
            )
            adapter = CliRecoveryAdapter(
                runner=ProcessEvidenceRunner(opened=str(log_path))
            )
            adapter.register(
                "s1",
                cli="cursor-agent",
                pid=PID,
                process_start=START,
                chat_uuid=CHAT,
            )

            probe = adapter.observe("s1", process_start=START).as_probe()

        self.assertEqual(probe["blocked_code"], "CLI_IDENTITY_AMBIGUOUS")
        self.assertEqual(probe["cli_sessions"], [])

    def test_exit_rechecks_current_artifact_when_normalized_probe_drops_status(self):
        transcript = "/Users/example/.claude/projects/work/" + CHAT + ".jsonl"
        adapter = CliRecoveryAdapter(
            runner=ProcessEvidenceRunner(opened=transcript)
        )
        adapter.register(
            "s1",
            cli="claude",
            pid=PID,
            process_start=START,
            chat_uuid=CHAT,
        )
        probe = adapter.observe("s1", process_start=START).as_probe()
        # ``closing._normalize_probe`` keeps the UUID but may drop this
        # adapter-only evidence quality field.
        probe["cli_sessions"] = [
            {key: value for key, value in item.items() if key != "identity_status"}
            for item in probe["cli_sessions"]
        ]
        probe["state"] = "busy"

        with mock.patch(
            "goals_iterm_mcp.cli_recovery._self_and_ancestors",
            return_value=frozenset(),
        ), mock.patch(
            "goals_iterm_mcp.cli_recovery._wait_process_scope_exit",
            return_value=True,
        ), mock.patch(
            "goals_iterm_mcp.cli_recovery._process_scope_exit_verified",
            return_value=True,
        ), mock.patch("goals_iterm_mcp.cli_recovery.os.kill") as kill:
            result = adapter.exit_session({"session_id": "s1"}, probe, force=True)

        self.assertEqual(result["cli_exit_status"], "exited")
        self.assertEqual(kill.call_args.args[1], signal.SIGINT)

    def test_post_sigint_verification_failure_raises_exit_outcome_unknown(self):
        from goals_iterm_mcp.cli_recovery import ExitOutcomeUnknown

        transcript = "/Users/example/.claude/projects/work/" + CHAT + ".jsonl"
        adapter = CliRecoveryAdapter(
            runner=ProcessEvidenceRunner(opened=transcript)
        )
        adapter.register(
            "s1",
            cli="claude",
            pid=PID,
            process_start=START,
            chat_uuid=CHAT,
        )
        probe = adapter.observe("s1", process_start=START).as_probe()
        probe["state"] = "busy"

        with mock.patch(
            "goals_iterm_mcp.cli_recovery._self_and_ancestors",
            return_value=frozenset(),
        ), mock.patch(
            "goals_iterm_mcp.cli_recovery._wait_process_scope_exit",
            return_value=False,
        ), mock.patch("goals_iterm_mcp.cli_recovery.os.kill"):
            with self.assertRaises(ExitOutcomeUnknown) as ctx:
                adapter.exit_session({"session_id": "s1"}, probe, force=True)

        self.assertEqual(ctx.exception.side_effect_status, "unknown")

    def test_pre_sigint_refusal_marks_side_effect_not_attempted(self):
        adapter = CliRecoveryAdapter(runner=ProcessEvidenceRunner(opened=""))
        probe = {
            "state": "busy",
            "identity": None,
            "cli_sessions": [{"cli": "claude", "chat_uuid": CHAT, "identity_status": "verified"}],
        }
        with mock.patch("goals_iterm_mcp.cli_recovery.os.kill") as kill:
            with self.assertRaises(RuntimeError) as ctx:
                adapter.exit_session({"session_id": "s1"}, probe, force=True)

        kill.assert_not_called()
        self.assertEqual(getattr(ctx.exception, "side_effect_status", None), "not_attempted")

    def test_dsh_open_lock_with_active_subagent_filters_to_root(self):
        root_id = f"session-{CHAT}"
        sub_id = f"session-{OTHER_CHAT}"
        with tempfile.TemporaryDirectory() as tmp:
            sessions_root = Path(tmp) / ".dsh" / "sessions" / "--work--"
            root_dir = sessions_root / root_id
            sub_dir = sessions_root / sub_id
            root_dir.mkdir(parents=True)
            sub_dir.mkdir(parents=True)
            root_lock = root_dir / "session.lock"
            sub_lock = sub_dir / "session.lock"
            root_lock.write_text("", encoding="utf-8")
            sub_lock.write_text("", encoding="utf-8")

            root_header = json.dumps({"type": "session", "version": 4, "id": root_id}) + "\n"
            sub_header = (
                json.dumps(
                    {
                        "type": "session",
                        "version": 4,
                        "id": sub_id,
                        "origin": "subagent",
                        "parentSession": root_id,
                    }
                )
                + "\n"
            )
            zstd_exe = _dsh_zstd_executable()
            if zstd_exe is not None:
                root_zstd = root_dir / "session.v4.jsonl.zstd"
                sub_zstd = sub_dir / "session.v4.jsonl.zstd"
                subprocess.run(
                    [zstd_exe, "-q", "-f", "-", "-o", str(root_zstd)],
                    input=(root_header + '{"type":"message","text":"do not leak"}\n').encode(),
                    check=True,
                )
                subprocess.run(
                    [zstd_exe, "-q", "-f", "-", "-o", str(sub_zstd)],
                    input=sub_header.encode(),
                    check=True,
                )
            else:
                (root_dir / "session.v4.jsonl").write_text(root_header, encoding="utf-8")
                (sub_dir / "session.v4.jsonl").write_text(sub_header, encoding="utf-8")

            class MultiOpenRunner(ProcessEvidenceRunner):
                def __call__(self, argv, **kwargs):
                    if "-Fn" in argv:
                        return f"p{PID}\nn{root_lock}\nn{sub_lock}\n".encode()
                    return super().__call__(argv, **kwargs)

            adapter = CliRecoveryAdapter(home=tmp, runner=MultiOpenRunner())
            probe = adapter.observe(
                "s1", cli="dsh", pid=PID, process_start=START
            ).as_probe()

        self.assertIsNone(probe.get("blocked_code"))
        self.assertEqual(len(probe["cli_sessions"]), 1)
        self.assertEqual(probe["cli_sessions"][0]["chat_uuid"], root_id)
        self.assertEqual(probe["cli_sessions"][0]["identity_status"], "verified")
        self.assertEqual(probe["cli_sessions"][0]["persistence_status"], "saved")

    def test_dsh_two_non_subagent_open_locks_stay_ambiguous(self):
        root_a = f"session-{CHAT}"
        root_b = f"session-{OTHER_CHAT}"
        with tempfile.TemporaryDirectory() as tmp:
            sessions_root = Path(tmp) / ".dsh" / "sessions" / "--work--"
            dir_a = sessions_root / root_a
            dir_b = sessions_root / root_b
            dir_a.mkdir(parents=True)
            dir_b.mkdir(parents=True)
            lock_a = dir_a / "session.lock"
            lock_b = dir_b / "session.lock"
            lock_a.write_text("", encoding="utf-8")
            lock_b.write_text("", encoding="utf-8")
            (dir_a / "session.v4.jsonl").write_text(
                json.dumps({"type": "session", "version": 4, "id": root_a}) + "\n",
                encoding="utf-8",
            )
            (dir_b / "session.v4.jsonl").write_text(
                json.dumps({"type": "session", "version": 4, "id": root_b}) + "\n",
                encoding="utf-8",
            )

            class MultiRootRunner(ProcessEvidenceRunner):
                def __call__(self, argv, **kwargs):
                    if "-Fn" in argv:
                        return f"p{PID}\nn{lock_a}\nn{lock_b}\n".encode()
                    return super().__call__(argv, **kwargs)

            probe = CliRecoveryAdapter(home=tmp, runner=MultiRootRunner()).observe(
                "s1", cli="dsh", pid=PID, process_start=START
            ).as_probe()

        self.assertEqual(probe["blocked_code"], "CLI_IDENTITY_AMBIGUOUS")
        self.assertEqual(probe["cli_sessions"], [])

    def test_dsh_open_lock_without_log_has_empty_persistence(self):
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / ".dsh" / "sessions" / "_no-cwd" / CHAT
            session_dir.mkdir(parents=True)
            lock_path = session_dir / "session.lock"
            lock_path.write_text("", encoding="utf-8")

            probe = CliRecoveryAdapter(
                home=tmp, runner=ProcessEvidenceRunner(opened=str(lock_path))
            ).observe("s1", cli="dsh-tui", pid=PID, process_start=START).as_probe()

        self.assertIsNone(probe.get("blocked_code"))
        self.assertEqual(probe["cli_sessions"][0]["chat_uuid"], CHAT)
        self.assertEqual(probe["cli_sessions"][0]["persistence_status"], "empty")

    def test_dsh_tui_wrapper_chain_collapses_without_ambiguity(self):
        shell_pid = 100
        tui_pid = 101
        dsh_pid = 102
        tui_start = "Mon Oct 20 10:00:00 2026"
        dsh_start = "Mon Oct 20 10:00:01 2026"
        lock_path = f"/Users/example/.dsh/sessions/--work--/session-{CHAT}/session.lock"

        def runner(argv, **_kwargs):
            if "pid=,lstart=,state=" in argv:
                target_pid = int(argv[argv.index("-p") + 1])
                start = dsh_start if target_pid == dsh_pid else tui_start
                return f"{target_pid} {start} S".encode()
            if "command=" in argv:
                target_pid = int(argv[argv.index("-p") + 1])
                if target_pid == dsh_pid:
                    return b"node /opt/homebrew/bin/dsh --profile dsh-tui"
                return b"node /opt/homebrew/bin/dsh-tui"
            if "-Fn" in argv:
                target_pid = int(argv[argv.index("-p") + 1])
                if target_pid == dsh_pid:
                    return f"p{dsh_pid}\nn{lock_path}\n".encode()
                return b""
            return b""

        adapter = CliRecoveryAdapter(runner=runner)
        process = {
            "identity": {"pid": shell_pid, "start": "shell-start"},
            "active_jobs": [
                {
                    "pid": tui_pid,
                    "ppid": shell_pid,
                    "executable": "dsh-tui",
                    "identity": {"pid": tui_pid, "start": tui_start},
                },
                {
                    "pid": dsh_pid,
                    "ppid": tui_pid,
                    "executable": "dsh",
                    "identity": {"pid": dsh_pid, "start": dsh_start},
                },
            ],
        }
        with mock.patch("goals_iterm_mcp.cli_recovery._pid_alive", return_value=True):
            probe = adapter.probe({"session_id": "s1"}, process=process).as_probe()

        self.assertIsNone(probe.get("blocked_code"))
        self.assertEqual(probe["identity"]["pid"], dsh_pid)
        self.assertEqual(probe["identity"]["start"], dsh_start)
        self.assertEqual(probe["cli_sessions"][0]["chat_uuid"], f"session-{CHAT}")
        self.assertEqual(
            probe["cli_sessions"][0]["resume"],
            {"executable": "dsh", "argv": ["--profile", "dsh-tui", "--resume", f"session-{CHAT}"]},
        )

    def test_dsh_sibling_processes_remain_ambiguous(self):
        process = {
            "identity": {"pid": 100, "start": "shell-start"},
            "active_jobs": [
                {
                    "pid": 101,
                    "ppid": 100,
                    "executable": "dsh",
                    "identity": {"pid": 101, "start": "s-101"},
                },
                {
                    "pid": 102,
                    "ppid": 100,
                    "executable": "dsh",
                    "identity": {"pid": 102, "start": "s-102"},
                },
            ],
        }
        probe = CliRecoveryAdapter(runner=ProcessEvidenceRunner()).probe(
            {"session_id": "s1"}, process=process
        ).as_probe()

        self.assertEqual(probe["blocked_code"], "CLI_IDENTITY_AMBIGUOUS")
        self.assertEqual(probe["cli_sessions"], [])

    def test_dsh_exit_session_signals_verified_process(self):
        session_id = f"session-{CHAT}"
        lock_path = f"/Users/example/.dsh/sessions/--work--/{session_id}/session.lock"
        adapter = CliRecoveryAdapter(runner=ProcessEvidenceRunner(opened=lock_path))
        adapter.register(
            "s1",
            cli="dsh",
            pid=PID,
            process_start=START,
            chat_uuid=session_id,
        )
        probe = adapter.observe("s1", process_start=START).as_probe()
        probe["state"] = "busy"

        with (
            mock.patch("goals_iterm_mcp.cli_recovery._self_and_ancestors", return_value=frozenset()),
            mock.patch("goals_iterm_mcp.cli_recovery._wait_process_scope_exit", return_value=True),
            mock.patch("goals_iterm_mcp.cli_recovery._process_scope_exit_verified", return_value=True),
            mock.patch("goals_iterm_mcp.cli_recovery.os.kill") as kill,
        ):
            result = adapter.exit_session({"session_id": "s1"}, probe, force=True)

        self.assertEqual(result["cli_exit_status"], "exited")
        self.assertEqual(kill.call_args.args, (PID, signal.SIGINT))

    def test_agy_presence_lock_disambiguates_subagent_conversation_db(self):
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp) / ".gemini" / "antigravity-cli"
            presence_dir = app_dir / "presence"
            conv_dir = app_dir / "conversations"
            presence_dir.mkdir(parents=True)
            conv_dir.mkdir(parents=True)
            main_lock = presence_dir / f"{CHAT}.lock"
            main_db = conv_dir / f"{CHAT}.db"
            sub_db = conv_dir / f"{OTHER_CHAT}.db"
            main_lock.write_text("", encoding="utf-8")
            main_db.write_bytes(b"SQLite format 3\x00" + b"x" * 64)
            sub_db.write_bytes(b"SQLite format 3\x00" + b"y" * 64)

            class MultiOpenRunner(ProcessEvidenceRunner):
                def __call__(self, argv, **kwargs):
                    if "-Fn" in argv:
                        return f"p{PID}\nn{main_lock}\nn{main_db}\nn{sub_db}\n".encode()
                    return super().__call__(argv, **kwargs)

            probe = CliRecoveryAdapter(home=tmp, runner=MultiOpenRunner()).observe(
                "s1", cli="agy", pid=PID, process_start=START
            ).as_probe()

        self.assertIsNone(probe.get("blocked_code"))
        self.assertEqual(len(probe["cli_sessions"]), 1)
        self.assertEqual(probe["cli_sessions"][0]["chat_uuid"], CHAT)
        self.assertEqual(probe["cli_sessions"][0]["identity_status"], "verified")
        self.assertEqual(probe["cli_sessions"][0]["persistence_status"], "saved")

    def test_agy_two_open_presence_locks_or_two_dbs_without_presence_stay_ambiguous(self):
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp) / ".gemini" / "antigravity-cli"
            presence_dir = app_dir / "presence"
            conv_dir = app_dir / "conversations"
            presence_dir.mkdir(parents=True)
            conv_dir.mkdir(parents=True)
            lock_a = presence_dir / f"{CHAT}.lock"
            lock_b = presence_dir / f"{OTHER_CHAT}.lock"
            db_a = conv_dir / f"{CHAT}.db"
            db_b = conv_dir / f"{OTHER_CHAT}.db"
            for path in (lock_a, lock_b, db_a, db_b):
                path.write_bytes(b"data")

            class DualPresenceRunner(ProcessEvidenceRunner):
                def __call__(self, argv, **kwargs):
                    if "-Fn" in argv:
                        return f"p{PID}\nn{lock_a}\nn{lock_b}\n".encode()
                    return super().__call__(argv, **kwargs)

            probe_locks = CliRecoveryAdapter(home=tmp, runner=DualPresenceRunner()).observe(
                "s1", cli="agy", pid=PID, process_start=START
            ).as_probe()
            self.assertEqual(probe_locks["blocked_code"], "CLI_IDENTITY_AMBIGUOUS")
            self.assertEqual(probe_locks["cli_sessions"], [])

            class DualDbRunner(ProcessEvidenceRunner):
                def __call__(self, argv, **kwargs):
                    if "-Fn" in argv:
                        return f"p{PID}\nn{db_a}\nn{db_b}\n".encode()
                    return super().__call__(argv, **kwargs)

            probe_dbs = CliRecoveryAdapter(home=tmp, runner=DualDbRunner()).observe(
                "s1", cli="agy", pid=PID, process_start=START
            ).as_probe()
            self.assertEqual(probe_dbs["blocked_code"], "CLI_IDENTITY_AMBIGUOUS")
            self.assertEqual(probe_dbs["cli_sessions"], [])

    def test_agy_open_presence_without_db_has_empty_persistence(self):
        with tempfile.TemporaryDirectory() as tmp:
            presence_dir = Path(tmp) / ".gemini" / "antigravity-cli" / "presence"
            presence_dir.mkdir(parents=True)
            lock_path = presence_dir / f"{CHAT}.lock"
            lock_path.write_text("", encoding="utf-8")

            probe = CliRecoveryAdapter(
                home=tmp, runner=ProcessEvidenceRunner(opened=str(lock_path))
            ).observe("s1", cli="agy", pid=PID, process_start=START).as_probe()

        self.assertIsNone(probe.get("blocked_code"))
        self.assertEqual(probe["cli_sessions"][0]["chat_uuid"], CHAT)
        self.assertEqual(probe["cli_sessions"][0]["persistence_status"], "empty")

    def test_agy_exit_session_signals_verified_and_refuses_startup_only(self):
        lock_path = f"/Users/example/.gemini/antigravity-cli/presence/{CHAT}.lock"
        adapter = CliRecoveryAdapter(runner=ProcessEvidenceRunner(opened=lock_path))
        adapter.register(
            "s1",
            cli="agy",
            pid=PID,
            process_start=START,
            chat_uuid=CHAT,
        )
        probe = adapter.observe("s1", process_start=START).as_probe()
        probe["state"] = "busy"

        with (
            mock.patch("goals_iterm_mcp.cli_recovery._self_and_ancestors", return_value=frozenset()),
            mock.patch("goals_iterm_mcp.cli_recovery._wait_process_scope_exit", return_value=True),
            mock.patch("goals_iterm_mcp.cli_recovery._process_scope_exit_verified", return_value=True),
            mock.patch("goals_iterm_mcp.cli_recovery.os.kill") as kill,
        ):
            result = adapter.exit_session({"session_id": "s1"}, probe, force=True)

        self.assertEqual(result["cli_exit_status"], "exited")
        self.assertEqual(kill.call_args.args, (PID, signal.SIGINT))

        startup_adapter = CliRecoveryAdapter(
            runner=ProcessEvidenceRunner(command=f"agy --conversation {CHAT}")
        )
        startup_probe = startup_adapter.observe(
            "s2", cli="agy", pid=PID, process_start=START
        ).as_probe()
        startup_probe["state"] = "busy"
        with mock.patch("goals_iterm_mcp.cli_recovery.os.kill") as startup_kill:
            with self.assertRaises(RuntimeError):
                startup_adapter.exit_session({"session_id": "s2"}, startup_probe, force=True)
        startup_kill.assert_not_called()

    def test_agy_close_service_end_to_end_persists_receipt_and_fails_closed(self):
        class NativeSession:
            def __init__(self, owner):
                self.owner = owner

            async def async_close(self, *, force=False):
                self.owner.closed.append(("session", "s1", force))
                self.owner.rows.clear()

        class FakeIterm:
            def __init__(self):
                self.native = NativeSession(self)
                self.rows = [
                    {
                        "session_id": "s1",
                        "window_id": "w1",
                        "tab_id": "t1",
                        "name": "amber",
                        "target": {"session_id": "s1", "session_epoch": "e1", "broker_epoch": "b1"},
                        "_session": self.native,
                    }
                ]
                self.closed = []

            async def list_sessions(self):
                return [dict(item) for item in self.rows]

        shell_start = "Mon Oct 20 09:59:00 2026"
        process_snapshot = {
            "available": True,
            "identity": {"pid": 100, "start": shell_start, "tty": "ttys005"},
            "tty": "ttys005",
            "active_jobs": [
                {
                    "pid": PID,
                    "ppid": 100,
                    "executable": "agy",
                    "foreground": True,
                    "identity": {"pid": PID, "start": START, "tty": "ttys005"},
                }
            ],
            "stopped_jobs": [],
        }

        class FakeProcessProvider:
            def __init__(self):
                self.exited = False

            def __call__(self, _row):
                if self.exited:
                    return {
                        "available": True,
                        "identity": {"pid": 100, "start": shell_start, "tty": "ttys005"},
                        "tty": "ttys005",
                        "active_jobs": [],
                        "stopped_jobs": [],
                    }
                return dict(process_snapshot)

            def verify_interrupt(self, identity, row=None, probe=None):
                self.exited = True
                return {"verified": True, "complete": True}

        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp) / ".gemini" / "antigravity-cli"
            (app_dir / "presence").mkdir(parents=True)
            (app_dir / "conversations").mkdir(parents=True)
            lock_path = app_dir / "presence" / f"{CHAT}.lock"
            db_path = app_dir / "conversations" / f"{CHAT}.db"
            lock_path.write_text("", encoding="utf-8")
            db_path.write_bytes(b"SQLite format 3\x00" + b"z" * 32)

            class ScopedAgyRunner(ProcessEvidenceRunner):
                def __call__(self, argv, **kwargs):
                    if "pid=,lstart=,state=" in argv:
                        target_pid = int(argv[argv.index("-p") + 1])
                        if target_pid == 100:
                            return f"100 {shell_start} S".encode()
                    return super().__call__(argv, **kwargs)

            iterm = FakeIterm()
            adapter = CliRecoveryAdapter(
                home=tmp,
                runner=ScopedAgyRunner(opened=str(lock_path), executable="agy"),
            )
            fake_process = FakeProcessProvider()
            backend = ClosingBackend(
                iterm,
                prompt_reader=lambda _row: (
                    {
                        "available": True,
                        "state": "EDITING",
                        "command_range": ({"x": 0, "y": 0}, {"x": 0, "y": 0}),
                    }
                    if fake_process.exited
                    else {"available": False, "state": "unknown"}
                ),
                process_provider=fake_process,
                cli_adapter=adapter,
            )
            store = RecoveryStore(Path(tmp) / "recovery")
            with (
                mock.patch("goals_iterm_mcp.cli_recovery._self_and_ancestors", return_value=frozenset()),
                mock.patch("goals_iterm_mcp.cli_recovery._wait_process_scope_exit", return_value=True),
                mock.patch("goals_iterm_mcp.cli_recovery._process_scope_exit_verified", return_value=True),
                mock.patch("goals_iterm_mcp.cli_recovery.os.kill") as kill,
            ):
                result = asyncio.run(
                    CloseService(backend, store=store).run("session", session_id="s1", force=True)
                )

            self.assertEqual(result["status"], "closed")
            self.assertEqual(kill.call_args.args, (PID, signal.SIGINT))
            self.assertEqual(len(result["closed_sessions"]), 1)
            chat_rec = result["closed_sessions"][0]["cli_sessions"][0]
            self.assertEqual(chat_rec["cli"], "agy")
            self.assertEqual(chat_rec["chat_uuid"], CHAT)
            self.assertEqual(
                chat_rec["resume"],
                {"executable": "agy", "argv": ["--conversation", CHAT]},
            )
            receipt_path = Path(result["recovery_record_path"])
            self.assertTrue(receipt_path.is_file())
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            self.assertEqual(receipt["sessions"][0]["cli_sessions"][0]["chat_uuid"], CHAT)

            # Non-chat agy acp process must fail closed even with force=True.
            acp_iterm = FakeIterm()
            acp_adapter = CliRecoveryAdapter(
                home=tmp,
                runner=ProcessEvidenceRunner(
                    opened=str(lock_path), executable="agy", command="agy acp --stdio"
                ),
            )
            acp_backend = ClosingBackend(
                acp_iterm,
                prompt_reader=lambda _row: {"available": False, "state": "unknown"},
                process_provider=lambda _row: dict(process_snapshot),
                cli_adapter=acp_adapter,
            )
            with mock.patch("goals_iterm_mcp.cli_recovery.os.kill") as acp_kill:
                refused = asyncio.run(
                    CloseService(acp_backend, store=store).run("session", session_id="s1", force=True)
                )
            self.assertEqual(refused["status"], "refused")
            self.assertEqual(refused["code"], "CLI_IDENTITY_MISSING")
            acp_kill.assert_not_called()
            self.assertEqual(acp_iterm.closed, [])

    def test_kiro_v3_and_claude_wrapper_close_service_end_to_end_receipts(self):
        sess_id = f"sess_{CHAT}"
        bun_pid = PID + 200001
        node_pid = PID + 200002
        shell_start = "Mon Oct 20 09:59:00 2026"
        bun_start = "Mon Oct 20 10:00:01 2026"
        node_start = "Mon Oct 20 10:00:02 2026"

        class NativeSession:
            def __init__(self, owner):
                self.owner = owner

            async def async_close(self, *, force=False):
                self.owner.closed.append(("session", "s1", force))
                self.owner.rows.clear()

        class FakeIterm:
            def __init__(self):
                self.native = NativeSession(self)
                self.rows = [
                    {
                        "session_id": "s1",
                        "window_id": "w1",
                        "tab_id": "t1",
                        "name": "peach",
                        "target": {"session_id": "s1", "session_epoch": "e1", "broker_epoch": "b1"},
                        "_session": self.native,
                    }
                ]
                self.closed = []

            async def list_sessions(self):
                return [dict(item) for item in self.rows]

        kiro_snapshot = {
            "available": True,
            "identity": {"pid": 100, "start": shell_start, "tty": "ttys006"},
            "tty": "ttys006",
            "active_jobs": [
                {
                    "pid": PID,
                    "ppid": 100,
                    "executable": "kiro-cli",
                    "foreground": True,
                    "identity": {"pid": PID, "start": START, "tty": "ttys006"},
                },
                {
                    "pid": bun_pid,
                    "ppid": PID,
                    "executable": "bun",
                    "foreground": True,
                    "identity": {"pid": bun_pid, "start": bun_start, "tty": "ttys006"},
                },
                {
                    "pid": node_pid,
                    "ppid": bun_pid,
                    "executable": "node",
                    "foreground": True,
                    "identity": {"pid": node_pid, "start": node_start, "tty": "ttys006"},
                },
            ],
            "stopped_jobs": [],
        }

        class FakeProcessProvider:
            def __init__(self, snapshot):
                self.snapshot = snapshot
                self.exited = False

            def __call__(self, _row):
                if self.exited:
                    return {
                        "available": True,
                        "identity": {"pid": 100, "start": shell_start, "tty": "ttys006"},
                        "tty": "ttys006",
                        "active_jobs": [],
                        "stopped_jobs": [],
                    }
                return dict(self.snapshot)

            def verify_interrupt(self, identity, row=None, probe=None):
                self.exited = True
                return {"verified": True, "complete": True}

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            lease_dir = home / ".kiro" / "session-leases"
            lease_dir.mkdir(parents=True)
            sess_dir = home / ".kiro" / "sessions" / "bucket1" / sess_id
            sess_dir.mkdir(parents=True)
            (sess_dir / "session.json").write_text(
                json.dumps({"id": sess_id, "workspacePaths": ["/tmp/ola"]}),
                encoding="utf-8",
            )
            (sess_dir / "messages.jsonl").write_text('{"role":"user"}\n', encoding="utf-8")
            (lease_dir / f"{sess_id}.lease").write_text(
                json.dumps(
                    {
                        "v": 1,
                        "pid": node_pid,
                        "parentPid": bun_pid,
                        "acquiredAt": "2026-10-20T23:59:05.000Z",
                    }
                ),
                encoding="utf-8",
            )

            starts = {
                100: shell_start,
                PID: START,
                bun_pid: bun_start,
                node_pid: node_start,
            }
            ps_tree = (
                f"100 1 {shell_start} S\n"
                f"{PID} 100 {START} S\n"
                f"{bun_pid} {PID} {bun_start} S\n"
                f"{node_pid} {bun_pid} {node_start} S\n"
            ).encode()

            def kiro_runner(argv, **_kwargs):
                if "pid=,ppid=,lstart=,state=" in argv:
                    return ps_tree
                if "pid=,lstart=,state=" in argv:
                    target_pid = int(argv[argv.index("-p") + 1])
                    if target_pid in starts:
                        return f"{target_pid} {starts[target_pid]} S".encode()
                if "comm=" in argv:
                    return b"kiro-cli"
                if "command=" in argv:
                    return b"kiro-cli chat --model claude-sonnet-5.5 --effort high -a --trust-workspace"
                return b""

            iterm = FakeIterm()
            fake_proc = FakeProcessProvider(kiro_snapshot)
            backend = ClosingBackend(
                iterm,
                prompt_reader=lambda _row: (
                    {
                        "available": True,
                        "state": "EDITING",
                        "command_range": ({"x": 0, "y": 0}, {"x": 0, "y": 0}),
                    }
                    if fake_proc.exited
                    else {"available": False, "state": "unknown"}
                ),
                process_provider=fake_proc,
                cli_adapter=CliRecoveryAdapter(home=home, runner=kiro_runner),
            )
            store = RecoveryStore(home / "recovery")
            with (
                mock.patch("goals_iterm_mcp.cli_recovery._self_and_ancestors", return_value=frozenset()),
                mock.patch("goals_iterm_mcp.cli_recovery._wait_process_scope_exit", return_value=True),
                mock.patch("goals_iterm_mcp.cli_recovery._process_scope_exit_verified", return_value=True),
                mock.patch("goals_iterm_mcp.cli_recovery.os.kill") as kill,
            ):
                result = asyncio.run(
                    CloseService(backend, store=store).run("session", session_id="s1", force=True)
                )

            self.assertEqual(result["status"], "closed")
            self.assertEqual(kill.call_args.args, (PID, signal.SIGINT))
            chat_rec = result["closed_sessions"][0]["cli_sessions"][0]
            self.assertEqual(chat_rec["cli"], "kiro")
            self.assertEqual(chat_rec["chat_uuid"], sess_id)
            self.assertEqual(
                chat_rec["resume"],
                {"executable": "kiro-cli", "argv": ["chat", "--resume-id", sess_id]},
            )

            # Claude wrapper (ccds -> claude --settings /abs/gatewayds.json) receipt preserves --settings.
            settings_path = str(home / "gatewayds.json")
            Path(settings_path).write_text("{}", encoding="utf-8")
            transcript = str(home / ".claude" / "projects" / "ola" / f"{CHAT}.jsonl")
            Path(transcript).parent.mkdir(parents=True)
            Path(transcript).write_text('{"type":"user"}\n', encoding="utf-8")

            claude_snapshot = {
                "available": True,
                "identity": {"pid": 100, "start": shell_start, "tty": "ttys006"},
                "tty": "ttys006",
                "active_jobs": [
                    {
                        "pid": PID,
                        "ppid": 100,
                        "executable": "claude",
                        "foreground": True,
                        "identity": {"pid": PID, "start": START, "tty": "ttys006"},
                    }
                ],
                "stopped_jobs": [],
            }

            class ScopedClaudeRunner(ProcessEvidenceRunner):
                def __call__(self, argv, **kwargs):
                    if "pid=,lstart=,state=" in argv:
                        target_pid = int(argv[argv.index("-p") + 1])
                        if target_pid == 100:
                            return f"100 {shell_start} S".encode()
                    return super().__call__(argv, **kwargs)

            claude_iterm = FakeIterm()
            claude_proc = FakeProcessProvider(claude_snapshot)
            claude_backend = ClosingBackend(
                claude_iterm,
                prompt_reader=lambda _row: (
                    {
                        "available": True,
                        "state": "EDITING",
                        "command_range": ({"x": 0, "y": 0}, {"x": 0, "y": 0}),
                    }
                    if claude_proc.exited
                    else {"available": False, "state": "unknown"}
                ),
                process_provider=claude_proc,
                cli_adapter=CliRecoveryAdapter(
                    home=home,
                    runner=ScopedClaudeRunner(
                        opened=transcript,
                        executable="claude",
                        command=f"claude --settings {settings_path} --model deepseek-flash[1m] --effort max",
                    ),
                ),
            )
            with (
                mock.patch("goals_iterm_mcp.cli_recovery._self_and_ancestors", return_value=frozenset()),
                mock.patch("goals_iterm_mcp.cli_recovery._wait_process_scope_exit", return_value=True),
                mock.patch("goals_iterm_mcp.cli_recovery._process_scope_exit_verified", return_value=True),
                mock.patch("goals_iterm_mcp.cli_recovery.os.kill"),
            ):
                claude_res = asyncio.run(
                    CloseService(claude_backend, store=store).run("session", session_id="s1", force=True)
                )

            self.assertEqual(claude_res["status"], "closed")
            claude_rec = claude_res["closed_sessions"][0]["cli_sessions"][0]
            self.assertEqual(
                claude_rec["resume"],
                {
                    "executable": "claude",
                    "argv": ["--settings", settings_path, "--resume", CHAT],
                },
            )

    def test_grok_lock_disambiguates_and_multiple_root_sessions_stay_ambiguous(self):
        with tempfile.TemporaryDirectory() as tmp:
            project_dir = Path(tmp) / ".grok" / "sessions" / "%2Ftmp%2Fgrok-work"
            main_dir = project_dir / CHAT
            other_dir = project_dir / OTHER_CHAT
            sub_dir = main_dir / "subagents" / OTHER_CHAT
            main_dir.mkdir(parents=True)
            other_dir.mkdir(parents=True)
            sub_dir.mkdir(parents=True)
            main_lock = main_dir / "session.lock"
            main_updates = main_dir / "updates.jsonl"
            other_updates = other_dir / "updates.jsonl"
            other_lock = other_dir / "session.lock"
            sub_updates = sub_dir / "updates.jsonl"
            main_lock.write_text("", encoding="utf-8")
            main_updates.write_text('{"method":"session/update"}\n', encoding="utf-8")
            other_updates.write_text('{"method":"session/update"}\n', encoding="utf-8")
            other_lock.write_text("", encoding="utf-8")
            sub_updates.write_text('{"method":"session/update"}\n', encoding="utf-8")

            class LockOverStreamRunner(ProcessEvidenceRunner):
                def __call__(self, argv, **kwargs):
                    if "-Fn" in argv:
                        return f"p{PID}\nn{main_lock}\nn{main_updates}\nn{other_updates}\nn{sub_updates}\n".encode()
                    return super().__call__(argv, **kwargs)

            probe = CliRecoveryAdapter(home=tmp, runner=LockOverStreamRunner(executable="grok")).observe(
                "s1", cli="grok", pid=PID, process_start=START
            ).as_probe()
            self.assertIsNone(probe.get("blocked_code"))
            self.assertEqual(len(probe["cli_sessions"]), 1)
            self.assertEqual(probe["cli_sessions"][0]["chat_uuid"], CHAT)
            self.assertEqual(probe["cli_sessions"][0]["identity_status"], "verified")
            self.assertEqual(probe["cli_sessions"][0]["persistence_status"], "saved")

            class DualLockRunner(ProcessEvidenceRunner):
                def __call__(self, argv, **kwargs):
                    if "-Fn" in argv:
                        return f"p{PID}\nn{main_lock}\nn{other_lock}\n".encode()
                    return super().__call__(argv, **kwargs)

            probe_locks = CliRecoveryAdapter(home=tmp, runner=DualLockRunner(executable="grok")).observe(
                "s1", cli="grok", pid=PID, process_start=START
            ).as_probe()
            self.assertEqual(probe_locks["blocked_code"], "CLI_IDENTITY_AMBIGUOUS")
            self.assertEqual(probe_locks["cli_sessions"], [])

            class DualStreamRunner(ProcessEvidenceRunner):
                def __call__(self, argv, **kwargs):
                    if "-Fn" in argv:
                        return f"p{PID}\nn{main_updates}\nn{other_updates}\n".encode()
                    return super().__call__(argv, **kwargs)

            probe_streams = CliRecoveryAdapter(home=tmp, runner=DualStreamRunner(executable="grok")).observe(
                "s1", cli="grok", pid=PID, process_start=START
            ).as_probe()
            self.assertEqual(probe_streams["blocked_code"], "CLI_IDENTITY_AMBIGUOUS")
            self.assertEqual(probe_streams["cli_sessions"], [])

            # Marking the second session as a subagent in summary.json lets the root session resolve cleanly.
            (other_dir / "summary.json").write_text(
                json.dumps({"isSubagent": True}), encoding="utf-8"
            )
            probe_sub_filtered = CliRecoveryAdapter(home=tmp, runner=DualStreamRunner(executable="grok")).observe(
                "s1", cli="grok", pid=PID, process_start=START
            ).as_probe()
            self.assertIsNone(probe_sub_filtered.get("blocked_code"))
            self.assertEqual(probe_sub_filtered["cli_sessions"][0]["chat_uuid"], CHAT)

    def test_grok_open_lock_without_transcript_has_empty_persistence(self):
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / ".grok" / "sessions" / "%2Ftmp%2Fgrok-empty" / CHAT
            session_dir.mkdir(parents=True)
            lock_path = session_dir / "session.lock"
            lock_path.write_text("", encoding="utf-8")

            probe = CliRecoveryAdapter(
                home=tmp, runner=ProcessEvidenceRunner(opened=str(lock_path), executable="grok")
            ).observe("s1", cli="grok", pid=PID, process_start=START).as_probe()

        self.assertIsNone(probe.get("blocked_code"))
        self.assertEqual(probe["cli_sessions"][0]["chat_uuid"], CHAT)
        self.assertEqual(probe["cli_sessions"][0]["persistence_status"], "empty")

    def test_grok_exit_session_signals_verified_and_refuses_startup_only(self):
        updates_path = f"/Users/example/.grok/sessions/%2Ftmp%2Fwork/{CHAT}/updates.jsonl"
        adapter = CliRecoveryAdapter(
            runner=ProcessEvidenceRunner(opened=updates_path, executable="grok")
        )
        adapter.register(
            "s1",
            cli="grok",
            pid=PID,
            process_start=START,
            chat_uuid=CHAT,
        )
        probe = adapter.observe("s1", process_start=START).as_probe()
        probe["state"] = "busy"

        with (
            mock.patch("goals_iterm_mcp.cli_recovery._self_and_ancestors", return_value=frozenset()),
            mock.patch("goals_iterm_mcp.cli_recovery._wait_process_scope_exit", return_value=True),
            mock.patch("goals_iterm_mcp.cli_recovery._process_scope_exit_verified", return_value=True),
            mock.patch("goals_iterm_mcp.cli_recovery.os.kill") as kill,
        ):
            result = adapter.exit_session({"session_id": "s1"}, probe, force=True)

        self.assertEqual(result["cli_exit_status"], "exited")
        self.assertEqual(kill.call_args.args, (PID, signal.SIGINT))

        startup_adapter = CliRecoveryAdapter(
            runner=ProcessEvidenceRunner(executable="grok", command=f"grok --resume {CHAT}")
        )
        startup_probe = startup_adapter.observe(
            "s2", cli="grok", pid=PID, process_start=START
        ).as_probe()
        startup_probe["state"] = "busy"
        with mock.patch("goals_iterm_mcp.cli_recovery.os.kill") as startup_kill:
            with self.assertRaises(RuntimeError):
                startup_adapter.exit_session({"session_id": "s2"}, startup_probe, force=True)
        startup_kill.assert_not_called()

    def test_grok_close_service_end_to_end_persists_receipt_and_fails_closed(self):
        class NativeSession:
            def __init__(self, owner):
                self.owner = owner

            async def async_close(self, *, force=False):
                self.owner.closed.append(("session", "s1", force))
                self.owner.rows.clear()

        class FakeIterm:
            def __init__(self):
                self.native = NativeSession(self)
                self.rows = [
                    {
                        "session_id": "s1",
                        "window_id": "w1",
                        "tab_id": "t1",
                        "name": "comet",
                        "target": {"session_id": "s1", "session_epoch": "e1", "broker_epoch": "b1"},
                        "_session": self.native,
                    }
                ]
                self.closed = []

            async def list_sessions(self):
                return [dict(item) for item in self.rows]

        shell_start = "Mon Oct 20 09:59:00 2026"
        process_snapshot = {
            "available": True,
            "identity": {"pid": 100, "start": shell_start, "tty": "ttys009"},
            "tty": "ttys009",
            "active_jobs": [
                {
                    "pid": PID,
                    "ppid": 100,
                    "executable": "grok",
                    "foreground": True,
                    "identity": {"pid": PID, "start": START, "tty": "ttys009"},
                }
            ],
            "stopped_jobs": [],
        }

        class FakeProcessProvider:
            def __init__(self):
                self.exited = False

            def __call__(self, _row):
                if self.exited:
                    return {
                        "available": True,
                        "identity": {"pid": 100, "start": shell_start, "tty": "ttys009"},
                        "tty": "ttys009",
                        "active_jobs": [],
                        "stopped_jobs": [],
                    }
                return dict(process_snapshot)

            def verify_interrupt(self, identity, row=None, probe=None):
                self.exited = True
                return {"verified": True, "complete": True}

        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / ".grok" / "sessions" / "%2Ftmp%2Fgrok-e2e" / CHAT
            session_dir.mkdir(parents=True)
            updates_path = session_dir / "updates.jsonl"
            updates_path.write_text('{"method":"session/update"}\n', encoding="utf-8")

            class ScopedGrokRunner(ProcessEvidenceRunner):
                def __call__(self, argv, **kwargs):
                    if "pid=,lstart=,state=" in argv:
                        target_pid = int(argv[argv.index("-p") + 1])
                        if target_pid == 100:
                            return f"100 {shell_start} S".encode()
                    return super().__call__(argv, **kwargs)

            iterm = FakeIterm()
            adapter = CliRecoveryAdapter(
                home=tmp,
                runner=ScopedGrokRunner(
                    opened=str(updates_path),
                    executable="grok",
                    command="grok -m grok-4.6 --effort high --yolo",
                ),
            )
            fake_process = FakeProcessProvider()
            backend = ClosingBackend(
                iterm,
                prompt_reader=lambda _row: (
                    {
                        "available": True,
                        "state": "EDITING",
                        "command_range": ({"x": 0, "y": 0}, {"x": 0, "y": 0}),
                    }
                    if fake_process.exited
                    else {"available": False, "state": "unknown"}
                ),
                process_provider=fake_process,
                cli_adapter=adapter,
            )
            store = RecoveryStore(Path(tmp) / "recovery")
            with (
                mock.patch("goals_iterm_mcp.cli_recovery._self_and_ancestors", return_value=frozenset()),
                mock.patch("goals_iterm_mcp.cli_recovery._wait_process_scope_exit", return_value=True),
                mock.patch("goals_iterm_mcp.cli_recovery._process_scope_exit_verified", return_value=True),
                mock.patch("goals_iterm_mcp.cli_recovery.os.kill") as kill,
            ):
                result = asyncio.run(
                    CloseService(backend, store=store).run("session", session_id="s1", force=True)
                )

            self.assertEqual(result["status"], "closed")
            self.assertEqual(kill.call_args.args, (PID, signal.SIGINT))
            self.assertEqual(len(result["closed_sessions"]), 1)
            chat_rec = result["closed_sessions"][0]["cli_sessions"][0]
            self.assertEqual(chat_rec["cli"], "grok")
            self.assertEqual(chat_rec["chat_uuid"], CHAT)
            self.assertEqual(
                chat_rec["resume"],
                {"executable": "grok", "argv": ["--resume", CHAT]},
            )
            receipt_path = Path(result["recovery_record_path"])
            self.assertTrue(receipt_path.is_file())
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            self.assertEqual(receipt["sessions"][0]["cli_sessions"][0]["chat_uuid"], CHAT)

            # Non-chat grok agent stdio must fail closed even with force=True.
            acp_iterm = FakeIterm()
            acp_adapter = CliRecoveryAdapter(
                home=tmp,
                runner=ProcessEvidenceRunner(
                    opened=str(updates_path),
                    executable="grok",
                    command="grok agent stdio",
                ),
            )
            acp_backend = ClosingBackend(
                acp_iterm,
                prompt_reader=lambda _row: {"available": False, "state": "unknown"},
                process_provider=lambda _row: dict(process_snapshot),
                cli_adapter=acp_adapter,
            )
            with mock.patch("goals_iterm_mcp.cli_recovery.os.kill") as acp_kill:
                refused = asyncio.run(
                    CloseService(acp_backend, store=store).run("session", session_id="s1", force=True)
                )
            self.assertEqual(refused["status"], "refused")
            self.assertEqual(refused["code"], "CLI_IDENTITY_MISSING")
            acp_kill.assert_not_called()
            self.assertEqual(acp_iterm.closed, [])


if __name__ == "__main__":
    unittest.main()
