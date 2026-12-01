"""Focused passive CLI identity tests; no live terminal input is used."""

from __future__ import annotations

import json
import signal
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import uuid

from goals_iterm_mcp.cli_recovery import CliRecoveryAdapter, normalize_cli


PID = __import__("os").getpid()
CHAT = "12345678-1234-4234-8234-1234567890ab"
OTHER_CHAT = "87654321-4321-4321-8123-ba0987654321"


class CliRecoveryTests(unittest.TestCase):
    def test_registered_chat_has_cli_specific_resume_argv(self):
        adapter = CliRecoveryAdapter()
        adapter.register(
            "s1", cli="codex", pid=PID, process_start="start-1", chat_uuid=CHAT
        )

        probe = adapter.observe("s1", process_start="start-1").as_probe()

        self.assertEqual(probe["cli_sessions"][0]["cli"], "codex")
        self.assertEqual(
            probe["cli_sessions"][0]["resume"],
            {"executable": "codex", "argv": ["resume", CHAT]},
        )

    def test_unregistered_claude_is_blocked(self):
        adapter = CliRecoveryAdapter()

        probe = adapter.observe("s1", cli="claude", pid=PID).as_probe()

        self.assertEqual(probe["cli_sessions"], [])
        self.assertEqual(probe["blocked_code"], "CLI_IDENTITY_MISSING")

    def test_explicit_resume_uuid_is_read_from_current_process_only(self):
        def runner(argv, **_kwargs):
            if "command=" in argv:
                return f"claude --resume {CHAT}".encode()
            return b""

        adapter = CliRecoveryAdapter(runner=runner)
        probe = adapter.observe(
            "s1", cli="claude", pid=PID, process_start="start-1"
        ).as_probe()

        self.assertEqual(probe["cli_sessions"][0]["chat_uuid"], CHAT)
        self.assertEqual(probe["blocked_code"], "CLI_IDENTITY_STARTUP_ONLY")

    def test_passive_uuid_without_process_start_cannot_be_interrupted(self):
        def runner(argv, **_kwargs):
            if "command=" in argv:
                return f"claude --resume {CHAT}".encode()
            return b""

        adapter = CliRecoveryAdapter(runner=runner)
        probe = adapter.observe("s1", cli="claude", pid=PID).as_probe()

        self.assertEqual(probe["blocked_code"], "CLI_IDENTITY_STARTUP_ONLY")

    def test_argv_uuid_conflicting_with_open_claude_transcript_is_blocked(self):
        transcript = "/Users/example/.claude/projects/work/" + OTHER_CHAT + ".jsonl"

        def runner(argv, **_kwargs):
            if "command=" in argv:
                return f"claude --resume {CHAT}".encode()
            if "-Fn" in argv:
                return f"p{PID}\nn{transcript}\n".encode()
            return b""

        adapter = CliRecoveryAdapter(runner=runner)
        probe = adapter.observe(
            "s1", cli="claude", pid=PID, process_start="start-1"
        ).as_probe()

        self.assertEqual(probe["blocked_code"], "CLI_IDENTITY_AMBIGUOUS")
        self.assertEqual(probe["cli_sessions"], [])

    def test_opened_codex_rollout_is_process_bound(self):
        rollout = "/Users/example/.codex/sessions/2026/10/22/rollout-" + CHAT + ".jsonl"

        def runner(argv, **_kwargs):
            if "-Fn" in argv:
                return f"p{PID}\nn{rollout}\n".encode()
            return b""

        adapter = CliRecoveryAdapter(runner=runner)
        probe = adapter.observe(
            "s1", cli="codex", pid=PID, process_start="start-1"
        ).as_probe()

        self.assertEqual(probe["cli_sessions"][0]["chat_uuid"], CHAT)
        self.assertEqual(
            probe["cli_sessions"][0]["identity_source"], "process_open_file"
        )

    def test_cursor_argv_and_current_log_must_agree(self):
        with tempfile.TemporaryDirectory(prefix="cursor-agent-logs-") as log_dir:
            log_path = Path(log_dir) / "session-test.log"
            log_path.write_bytes(
                b'{"event":"conversationClassification.init",'
                b'"conversationId":"' + OTHER_CHAT.encode("ascii") + b'"}\n'
            )

            def runner(argv, **_kwargs):
                if "command=" in argv:
                    return f"cursor-agent --resume {CHAT}".encode()
                return f"p{PID}\nn{log_path}\n".encode()

            adapter = CliRecoveryAdapter(runner=runner)
            probe = adapter.observe(
                "s1", cli="cursor-agent", pid=PID, process_start="start-1"
            ).as_probe()

        self.assertEqual(probe["blocked_code"], "CLI_IDENTITY_AMBIGUOUS")
        self.assertEqual(probe["cli_sessions"], [])

    def test_cursor_matching_current_log_upgrades_startup_argv_evidence(self):
        with tempfile.TemporaryDirectory(prefix="cursor-agent-logs-") as log_dir:
            log_path = Path(log_dir) / "session-test.log"
            log_path.write_bytes(
                b'{"event":"conversationClassification.init",'
                b'"conversationId":"' + CHAT.encode("ascii") + b'"}\n'
            )

            def runner(argv, **_kwargs):
                if "command=" in argv:
                    return f"cursor-agent --resume {CHAT}".encode()
                return f"p{PID}\nn{log_path}\n".encode()

            adapter = CliRecoveryAdapter(runner=runner)
            probe = adapter.observe(
                "s1", cli="cursor-agent", pid=PID, process_start="start-1"
            ).as_probe()

        self.assertNotIn("blocked_code", probe)
        self.assertEqual(
            probe["cli_sessions"][0]["identity_source"], "cursor_pid_log"
        )

    def test_cursor_startup_argv_without_current_log_is_reported_but_blocked(self):
        def runner(argv, **_kwargs):
            if "command=" in argv:
                return f"cursor-agent --resume {CHAT}".encode()
            return b""

        adapter = CliRecoveryAdapter(runner=runner)
        probe = adapter.observe(
            "s1", cli="cursor-agent", pid=PID, process_start="start-1"
        ).as_probe()

        self.assertEqual(probe["cli_sessions"][0]["chat_uuid"], CHAT)
        self.assertEqual(probe["blocked_code"], "CLI_IDENTITY_STARTUP_ONLY")

    def test_registered_chat_requires_matching_process_start(self):
        adapter = CliRecoveryAdapter()
        adapter.register(
            "s1", cli="claude", pid=PID, process_start="start-1", chat_uuid=CHAT
        )

        probe = adapter.observe("s1", process_start="start-2").as_probe()

        self.assertEqual(probe["blocked_code"], "PROCESS_IDENTITY_CHANGED")

    def test_unknown_coding_cli_can_be_explicitly_blocked(self):
        adapter = CliRecoveryAdapter()

        probe = adapter.observe(
            "s1", cli="new-agent", pid=PID, recognized_cli=True
        ).as_probe()

        self.assertEqual(probe["blocked_code"], "CLI_UNSUPPORTED")

    def test_cursor_id_must_come_from_the_supplied_pid_log(self):
        with tempfile.TemporaryDirectory(prefix="cursor-agent-logs-") as log_dir:
            with tempfile.TemporaryDirectory() as home_dir:
                log_path = Path(log_dir) / "session-test.log"
                log_path.write_bytes(
                    b'{"event":"conversationClassification.init",'
                    b'"conversationId":"' + CHAT.encode("ascii") + b'"}\n'
                )
                meta_dir = Path(home_dir) / ".cursor" / "acp-sessions" / CHAT
                meta_dir.mkdir(parents=True)
                (meta_dir / "meta.json").write_text(
                    json.dumps({"schemaVersion": 1, "cwd": "/tmp/work", "title": "safe"}),
                    encoding="utf-8",
                )

                def runner(argv, **_kwargs):
                    self.assertEqual(argv[1:3], ("-a", "-p"))
                    return f"p{PID}\nn{log_path}\n".encode()

                adapter = CliRecoveryAdapter(home=home_dir, runner=runner)
                probe = adapter.observe(
                    "s1", cli="cursor-agent", pid=PID, cwd="/tmp/work", process_start="start-1"
                ).as_probe()

        self.assertEqual(probe["cli_sessions"][0]["chat_uuid"], CHAT)
        self.assertEqual(probe["cli_sessions"][0]["identity_source"], "cursor_pid_log")

    def test_kiro_listing_is_not_identity_binding(self):
        def runner(_argv, **_kwargs):
            return json.dumps(
                [{"session_id": str(uuid.uuid4()), "status": "in_progress"}]
            ).encode()

        adapter = CliRecoveryAdapter(runner=runner)
        probe = adapter.observe("s1", cli="kiro-cli", pid=PID).as_probe()

        self.assertEqual(probe["cli_sessions"], [])
        self.assertEqual(probe["blocked_code"], "CLI_IDENTITY_MISSING")

    def test_exit_verifies_observed_process_scope(self):
        main_pid = 12345
        child_pid = 12346
        main_start = "Mon Oct 20 10:00:00 2026"
        child_start = "Tue Oct 21 10:00:00 2026"
        signals = []

        def runner(argv, **_kwargs):
            if "ppid=" in argv:
                return b"0"
            if "pid=,lstart=,state=" in argv:
                pid = int(argv[argv.index("-p") + 1])
                state = "Z" if signals else "R"
                start = main_start if pid == main_pid else child_start
                return f"{pid} {start} {state}".encode()
            return b""

        def fake_kill(pid, value):
            signals.append((pid, value))

        adapter = CliRecoveryAdapter(runner=runner)
        probe = {
            "state": "busy",
            "identity": {"pid": main_pid, "start": main_start},
            "cli_sessions": [{"chat_uuid": CHAT}],
            "process": {
                "processes": [
                    {"identity": {"pid": main_pid, "start": main_start}},
                    {"identity": {"pid": child_pid, "start": child_start}},
                ]
            },
        }

        with mock.patch("goals_iterm_mcp.cli_recovery.os.kill", side_effect=fake_kill):
            result = adapter.exit_session({"session_id": "s1"}, probe, force=True)

        self.assertEqual(signals, [(main_pid, signal.SIGINT)])
        self.assertEqual(
            result["verified_processes"],
            [
                {"pid": main_pid, "start": main_start, "start_time": main_start},
                {"pid": child_pid, "start": child_start, "start_time": child_start},
            ],
        )

    def test_exit_refuses_when_observed_child_survives_main_cli(self):
        main_pid = 12345
        child_pid = 12346
        main_start = "Mon Oct 20 10:00:00 2026"
        child_start = "Tue Oct 21 10:00:00 2026"
        signals = []

        def runner(argv, **_kwargs):
            if "ppid=" in argv:
                return b"0"
            if "pid=,lstart=,state=" in argv:
                pid = int(argv[argv.index("-p") + 1])
                state = "Z" if pid == main_pid and signals else "R"
                start = main_start if pid == main_pid else child_start
                return f"{pid} {start} {state}".encode()
            return b""

        def fake_kill(pid, value):
            signals.append((pid, value))

        adapter = CliRecoveryAdapter(runner=runner)
        probe = {
            "state": "busy",
            "identity": {"pid": main_pid, "start": main_start},
            "cli_sessions": [{"chat_uuid": CHAT}],
            "process": {
                "processes": [
                    {"identity": {"pid": main_pid, "start": main_start}},
                    {"identity": {"pid": child_pid, "start": child_start}},
                ]
            },
        }

        with (
            mock.patch("goals_iterm_mcp.cli_recovery.os.kill", side_effect=fake_kill),
            mock.patch(
                "goals_iterm_mcp.cli_recovery._wait_process_scope_exit",
                return_value=False,
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "CLI descendant remained"):
                adapter.exit_session({"session_id": "s1"}, probe, force=True)

        self.assertEqual(signals, [(main_pid, signal.SIGINT)])

    def test_dsh_headless_explicit_session_id_and_resume_argv(self):
        session_id = f"session-{CHAT}"

        def runner(argv, **_kwargs):
            if "command=" in argv:
                return (
                    f"/opt/homebrew/bin/node /opt/homebrew/bin/dsh headless "
                    f"--session-id {session_id} --json secret-token"
                ).encode()
            return b""

        adapter = CliRecoveryAdapter(runner=runner)
        probe = adapter.observe(
            "s1", cli="dsh", pid=PID, process_start="start-1"
        ).as_probe()

        self.assertEqual(probe["blocked_code"], "CLI_IDENTITY_STARTUP_ONLY")
        self.assertEqual(probe["cli_sessions"][0]["cli"], "dsh")
        self.assertEqual(probe["cli_sessions"][0]["chat_uuid"], session_id)
        self.assertEqual(
            probe["cli_sessions"][0]["resume"],
            {"executable": "dsh", "argv": ["headless", "--session-id", session_id]},
        )
        self.assertNotIn("secret-token", json.dumps(probe))

    def test_dsh_tui_profile_binary_and_run_resume_argv(self):
        session_id = f"session-{CHAT}"

        def profile_runner(argv, **_kwargs):
            if "command=" in argv:
                return f"node /opt/homebrew/bin/dsh --profile dsh-tui --resume {CHAT}".encode()
            return b""

        adapter = CliRecoveryAdapter(runner=profile_runner)
        profile_probe = adapter.observe(
            "s1", cli="dsh", pid=PID, process_start="start-1"
        ).as_probe()
        self.assertEqual(
            profile_probe["cli_sessions"][0]["resume"],
            {"executable": "dsh", "argv": ["--profile", "dsh-tui", "--resume", CHAT]},
        )

        def tui_runner(argv, **_kwargs):
            if "command=" in argv:
                return f"node /opt/homebrew/bin/dst --resume {session_id}".encode()
            return b""

        tui_probe = CliRecoveryAdapter(runner=tui_runner).observe(
            "s2", cli="dst", pid=PID, process_start="start-1"
        ).as_probe()
        self.assertEqual(tui_probe["cli_sessions"][0]["cli"], "dsh-tui")
        self.assertEqual(
            tui_probe["cli_sessions"][0]["resume"],
            {"executable": "dsh-tui", "argv": ["--resume", session_id]},
        )

        def run_runner(argv, **_kwargs):
            if "command=" in argv:
                return f"node /opt/homebrew/bin/dsh-tui run --session-id {session_id}".encode()
            return b""

        run_probe = CliRecoveryAdapter(runner=run_runner).observe(
            "s3", cli="dsh-tui", pid=PID, process_start="start-1"
        ).as_probe()
        self.assertEqual(
            run_probe["cli_sessions"][0]["resume"],
            {"executable": "dsh-tui", "argv": ["run", "--session-id", session_id]},
        )

    def test_dsh_web_mode_refuses_single_session_claim(self):
        session_id = f"session-{CHAT}"

        def runner(argv, **_kwargs):
            if "command=" in argv:
                return b"node /opt/homebrew/bin/dsh web --port 3000"
            if "-Fn" in argv:
                return (
                    f"p{PID}\nn/Users/example/.dsh/sessions/--work--/{session_id}/session.lock\n".encode()
                )
            return b""

        probe = CliRecoveryAdapter(runner=runner).observe(
            "s1", cli="dsh", pid=PID, process_start="start-1"
        ).as_probe()

        self.assertEqual(probe["blocked_code"], "CLI_IDENTITY_MISSING")
        self.assertEqual(probe["cli_sessions"], [])

    def test_dsh_tui_non_dsh_backend_skips_dsh_storage(self):
        session_id = f"session-{CHAT}"

        def runner(argv, **_kwargs):
            if "command=" in argv:
                return b"node /opt/homebrew/bin/dsh-tui --backend claude"
            if "-Fn" in argv:
                return (
                    f"p{PID}\nn/Users/example/.dsh/sessions/--work--/{session_id}/session.lock\n".encode()
                )
            return b""

        probe = CliRecoveryAdapter(runner=runner).observe(
            "s1", cli="dsh-tui", pid=PID, process_start="start-1"
        ).as_probe()

        self.assertEqual(probe["blocked_code"], "CLI_IDENTITY_MISSING")
        self.assertEqual(probe["cli_sessions"], [])

    def test_agy_normalization_excludes_desktop_and_helper_binaries(self):
        for name in ("agy", "agy.exe", "/Users/example/.local/bin/agy", "antigravity-cli"):
            self.assertEqual(normalize_cli(name), "agy")
        for non_cli in (
            "antigravity",
            "Antigravity",
            "Antigravity Helper",
            "agy-desktop-helper",
            "agy-desktop-rtc",
            "agy-desktop-script",
            "language_server",
        ):
            self.assertIsNone(normalize_cli(non_cli))

    def test_unregistered_agy_without_open_files_is_blocked(self):
        adapter = CliRecoveryAdapter(runner=lambda _argv, **_kwargs: b"")

        probe = adapter.observe("s1", cli="agy", pid=PID, process_start="start-1").as_probe()

        self.assertEqual(probe["cli_sessions"], [])
        self.assertEqual(probe["blocked_code"], "CLI_IDENTITY_MISSING")
        self.assertEqual(probe["identity_source"], "agy_pid")

    def test_agy_explicit_conversation_argv_is_startup_only_and_redacted(self):
        for cmd in (
            f"/Users/example/.local/bin/agy --model gemini-4-neon-high --conversation {CHAT} --settings secret-token",
            f"agy --conversation={CHAT}",
            f"agy -conversation {CHAT}",
            f"agy --resume {CHAT}",
            f"agy --resume={CHAT}",
            f"agy -r {CHAT}",
        ):
            def runner(argv, _cmd=cmd, **_kwargs):
                if "command=" in argv:
                    return _cmd.encode()
                return b""

            probe = CliRecoveryAdapter(runner=runner).observe(
                "s1", cli="agy", pid=PID, process_start="start-1"
            ).as_probe()

            self.assertEqual(probe["blocked_code"], "CLI_IDENTITY_STARTUP_ONLY", msg=cmd)
            self.assertEqual(probe["cli_sessions"][0]["cli"], "agy", msg=cmd)
            self.assertEqual(probe["cli_sessions"][0]["chat_uuid"], CHAT, msg=cmd)
            self.assertEqual(
                probe["cli_sessions"][0]["resume"],
                {"executable": "agy", "argv": ["--conversation", CHAT]},
                msg=cmd,
            )
            self.assertNotIn("secret-token", json.dumps(probe))

    def test_agy_conflicting_conversation_argv_is_ambiguous(self):
        for cmd in (
            f"agy --conversation {CHAT} --conversation {OTHER_CHAT}",
            f"agy --conversation {CHAT} -r {OTHER_CHAT}",
            f"agy --resume {CHAT} --conversation={OTHER_CHAT}",
        ):
            def runner(argv, _cmd=cmd, **_kwargs):
                if "command=" in argv:
                    return _cmd.encode()
                return b""

            probe = CliRecoveryAdapter(runner=runner).observe(
                "s1", cli="agy", pid=PID, process_start="start-1"
            ).as_probe()

            self.assertEqual(probe["blocked_code"], "CLI_IDENTITY_AMBIGUOUS", msg=cmd)
            self.assertEqual(probe["cli_sessions"], [], msg=cmd)

    def test_agy_open_presence_and_conversation_db_binding(self):
        presence = f"/Users/example/.gemini/antigravity-cli/presence/{CHAT}.lock"
        db = f"/Users/example/.gemini/antigravity-cli/conversations/{CHAT}.db"

        def runner(argv, **_kwargs):
            if "command=" in argv:
                return f"agy --conversation {CHAT}".encode()
            if "-Fn" in argv:
                return f"p{PID}\nn{presence}\nn{db}\n".encode()
            return b""

        probe = CliRecoveryAdapter(runner=runner).observe(
            "s1", cli="agy", pid=PID, process_start="start-1"
        ).as_probe()

        self.assertNotIn("blocked_code", probe)
        self.assertEqual(probe["cli_sessions"][0]["chat_uuid"], CHAT)
        self.assertEqual(probe["cli_sessions"][0]["identity_source"], "process_open_file")
        self.assertEqual(probe["cli_sessions"][0]["identity_status"], "verified")
        self.assertEqual(probe["cli_sessions"][0]["persistence_status"], "saved")
        self.assertEqual(
            probe["cli_sessions"][0]["resume"],
            {"executable": "agy", "argv": ["--conversation", CHAT]},
        )

    def test_agy_argv_conflict_with_open_presence_is_ambiguous(self):
        presence = f"/Users/example/.gemini/antigravity-cli/presence/{OTHER_CHAT}.lock"

        def runner(argv, **_kwargs):
            if "command=" in argv:
                return f"agy --conversation {CHAT}".encode()
            if "-Fn" in argv:
                return f"p{PID}\nn{presence}\n".encode()
            return b""

        probe = CliRecoveryAdapter(runner=runner).observe(
            "s1", cli="agy", pid=PID, process_start="start-1"
        ).as_probe()

        self.assertEqual(probe["blocked_code"], "CLI_IDENTITY_AMBIGUOUS")
        self.assertEqual(probe["cli_sessions"], [])

    def test_agy_print_mode_uses_open_conversation_db_and_ignores_summaries_db(self):
        summaries = "/Users/example/.gemini/antigravity-cli/conversation_summaries.db"
        conv_wal = f"/Users/example/.gemini/antigravity-cli/conversations/{CHAT}.db-wal"

        def runner(argv, **_kwargs):
            if "command=" in argv:
                # "acp" inside the prompt argument must not trigger non-chat mode.
                return b"agy -p fix acp routing bug --output-format json"
            if "-Fn" in argv:
                return f"p{PID}\nn{summaries}\nn{conv_wal}\n".encode()
            return b""

        probe = CliRecoveryAdapter(runner=runner).observe(
            "s1", cli="agy", pid=PID, process_start="start-1"
        ).as_probe()

        self.assertNotIn("blocked_code", probe)
        self.assertEqual(probe["cli_sessions"][0]["chat_uuid"], CHAT)
        self.assertEqual(probe["cli_sessions"][0]["identity_source"], "process_open_file")
        self.assertEqual(probe["cli_sessions"][0]["identity_status"], "verified")

    def test_agy_non_chat_subcommands_and_bg_updater_refuse_single_session_claim(self):
        presence = f"/Users/example/.gemini/antigravity-cli/presence/{CHAT}.lock"
        for cmd in (
            "agy acp --stdio",
            "agy mcp list",
            "agy plugin list",
            "agy remote-control start",
            "/Users/example/.local/bin/agy --bg-updater --app_data_dir=antigravity-cli --gemini_dir=.gemini",
        ):
            def runner(argv, _cmd=cmd, **_kwargs):
                if "command=" in argv:
                    return _cmd.encode()
                if "-Fn" in argv:
                    return f"p{PID}\nn{presence}\n".encode()
                return b""

            probe = CliRecoveryAdapter(runner=runner).observe(
                "s1", cli="agy", pid=PID, process_start="start-1"
            ).as_probe()

            self.assertEqual(probe["blocked_code"], "CLI_IDENTITY_MISSING", msg=cmd)
            self.assertEqual(probe["cli_sessions"], [], msg=cmd)

    def test_agy_remote_agent_skips_local_storage(self):
        presence = f"/Users/example/.gemini/antigravity-cli/presence/{CHAT}.lock"

        def runner_no_id(argv, **_kwargs):
            if "command=" in argv:
                return b"agy --remote-agent --project my-remote"
            if "-Fn" in argv:
                return f"p{PID}\nn{presence}\n".encode()
            return b""

        probe = CliRecoveryAdapter(runner=runner_no_id).observe(
            "s1", cli="agy", pid=PID, process_start="start-1"
        ).as_probe()
        self.assertEqual(probe["blocked_code"], "CLI_IDENTITY_MISSING")
        self.assertEqual(probe["cli_sessions"], [])

        def runner_with_id(argv, **_kwargs):
            if "command=" in argv:
                return f"agy --remote-agent --conversation {CHAT}".encode()
            if "-Fn" in argv:
                return f"p{PID}\nn{presence}\n".encode()
            return b""

        probe_id = CliRecoveryAdapter(runner=runner_with_id).observe(
            "s1", cli="agy", pid=PID, process_start="start-1"
        ).as_probe()
        self.assertEqual(probe_id["blocked_code"], "CLI_IDENTITY_STARTUP_ONLY")
        self.assertEqual(probe_id["cli_sessions"][0]["chat_uuid"], CHAT)
        self.assertEqual(probe_id["cli_sessions"][0]["identity_status"], "startup_only")


if __name__ == "__main__":
    unittest.main()
