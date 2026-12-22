"""Passive chat identity and activity evidence for supported coding CLIs.

This module is deliberately smaller than a CLI process manager.  A terminal
close operation needs two different kinds of evidence:

* the iTerm session and the process that is running in it must already be
  bound to one another; and
* an interrupted coding CLI must have a chat identifier that belongs to that
  process.

The first item is supplied by the closing backend.  ``CliRecoveryAdapter``
keeps an optional, exact iTerm-session binding and adds the few passive
discovery paths that are safe enough to use without writing to a running
terminal.  It never sends slash commands, reads terminal contents, chooses a
session by cwd/mtime, or returns a saved-session list as proof of the current
process.

The adapter is intentionally conservative.  Claude Code and Codex identify a
current session only from a process-opened transcript/rollout (or a verified
registration), while preserving safe ``--settings <path.json>`` gateway wrapper
files in Claude recovery specs.  Grok CLI (``grok``) identifies an active local
session only from a process-opened lock/stream/metadata file under
``.grok/sessions/<encoded-cwd>/<uuid>/`` (ignoring ``subagents/`` handles and
``session_search.sqlite``), while argv ``--resume``/``--session-id`` stays
``startup_only``, ``--fork-session`` does not bind the parent ``--resume`` ID,
``--no-persist`` skips local storage binding, and non-chat subcommands stay
unverified.  Kiro V3 identifies an active ``sess_<uuid>``
session from a ``~/.kiro/session-leases/<sess_id>.lease`` file bound to the
live Kiro process tree; unleased Kiro runs and ``--list-sessions`` candidates
stay unverified.  Cursor Agent accepts a conversation id only from a log file
opened by the supplied PID, refusing conflicting startup UUIDs.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
import datetime as _datetime
import json
import os
from pathlib import Path
import re
import shlex
import signal
import shutil
import subprocess
import time
from typing import Any, Literal
import uuid


SUPPORTED_CLIS = frozenset({"agy", "claude", "codex", "cursor", "dsh", "dsh-tui", "grok", "kiro"})
_DSH_CLIS = frozenset({"dsh", "dsh-tui"})
_GROK_NON_CHAT_MODES = frozenset(
    {
        "agent",
        "completions",
        "dashboard",
        "export",
        "help",
        "import",
        "inspect",
        "login",
        "logout",
        "mcp",
        "models",
        "plugin",
        "plugins",
        "sessions",
        "update",
        "version",
        "worktree",
    }
)
_GROK_NON_CHAT_FLAGS = frozenset({"-h", "--help", "--version"})
_GROK_RESUME_FLAGS = frozenset({"--resume", "-r"})
_GROK_SESSION_ID_FLAGS = frozenset({"--session-id", "-s"})
_GROK_PRINT_FLAGS = frozenset({"-p", "--print", "--prompt", "--single"})
_GROK_VALUE_FLAGS = frozenset(
    {
        "--add-dir",
        "--allow",
        "--api-key",
        "--append-system-prompt",
        "--config",
        "-d",
        "--cwd",
        "--deny",
        "--effort",
        "-m",
        "--max-turns",
        "--model",
        "--output-format",
        "-p",
        "--permission-mode",
        "--print",
        "--prompt",
        "--reasoning-effort",
        "--ref",
        "--sandbox",
        "--settings",
        "--single",
        "--system-prompt",
    }
)
_GROK_LOCK_FILENAMES = frozenset({"session.lock", "updates.jsonl.lock", ".lock", ".lock.json"})
_GROK_STREAM_FILENAMES = frozenset(
    {"updates.jsonl", "chat_history.jsonl", "hunk_records.jsonl", "rewind_points.jsonl"}
)
_GROK_META_FILENAMES = frozenset({"summary.json", "signals.json", "plan.json"})
_AGY_NON_CHAT_MODES = frozenset(
    {
        "acp",
        "agent",
        "agents",
        "changelog",
        "help",
        "install",
        "mcp",
        "mic-serve",
        "models",
        "plugin",
        "plugins",
        "remote-control",
        "update",
    }
)
_AGY_NON_CHAT_FLAGS = frozenset({"--bg-updater", "-h", "--help", "-v", "--version"})
_AGY_CONVERSATION_FLAGS = frozenset({"--conversation", "--resume", "-r"})
_AGY_PRINT_FLAGS = frozenset({"-p", "--print", "--prompt"})
_AGY_PROMPT_INTERACTIVE_FLAGS = frozenset({"-i", "--prompt-interactive"})
_AGY_VALUE_FLAGS = frozenset(
    {
        "--add-dir",
        "--agent",
        "--app-data-dir",
        "--app_data_dir",
        "--cli_dir_name",
        "--cli_log_file",
        "--cloud_code_endpoint",
        "--conversation",
        "--effort",
        "--gemini-dir",
        "--gemini_dir",
        "-i",
        "--ide-mcp-port",
        "--ide_mcp_port",
        "--input-format",
        "--json-schema",
        "--log-file",
        "--mode",
        "--model",
        "--output-format",
        "--override_user_agent_name",
        "-p",
        "--print",
        "--print-timeout",
        "--project",
        "--prompt",
        "--prompt-interactive",
        "-r",
        "--resume",
        "--settings",
    }
)
_DSH_NON_CHAT_MODES = frozenset({"web", "sdk", "sdk-minimal", "plugin", "setup"})
_KIRO_NON_CHAT_MODES = frozenset(
    {
        "agent",
        "crew",
        "diagnostic",
        "help",
        "integrations",
        "issue",
        "login",
        "logout",
        "mcp",
        "powers",
        "profile",
        "settings",
        "update",
        "whoami",
    }
)
_KIRO_NON_CHAT_FLAGS = frozenset(
    {
        "-d",
        "--delete-session",
        "-h",
        "--help",
        "-l",
        "--list-models",
        "--list-sessions",
        "--sessions",
        "--version",
    }
)
_KIRO_VALUE_FLAGS = frozenset(
    {
        "--agent",
        "--agent-engine",
        "-d",
        "--delete-session",
        "--effort",
        "-f",
        "--format",
        "--mode",
        "--model",
        "--output-format",
        "--repo",
        "--resume-id",
        "--session-source",
        "--trust-tools",
        "-w",
        "--wrap",
    }
)
_CLAUDE_ID_FLAGS = frozenset({"--session-id", "--resume", "-r"})
_DSH_VALUE_FLAGS = frozenset(
    {
        "--add-dir",
        "--append-system-prompt",
        "--approval-policy",
        "--backend",
        "--cwd",
        "--dsh-bin",
        "--env",
        "--format",
        "--from-default-profile",
        "--max-turns",
        "--model",
        "--output-format",
        "--patch",
        "--permission-mode",
        "--profile",
        "--provider",
        "--resume",
        "--root",
        "--session",
        "--session-id",
        "--system-prompt",
        "--timeout",
        "--workspace",
    }
)
_NODE_STOP_FLAGS = frozenset(
    {
        "-c",
        "--check",
        "-e",
        "--eval",
        "-h",
        "--help",
        "-i",
        "--interactive",
        "-p",
        "--print",
        "-v",
        "--version",
    }
)
_NODE_VALUE_FLAGS = frozenset(
    {
        "-C",
        "--conditions",
        "--diagnostic-dir",
        "--env-file",
        "--env-file-if-exists",
        "--experimental-loader",
        "--heapsnapshot-signal",
        "--import",
        "--input-type",
        "--inspect",
        "--inspect-brk",
        "--inspect-port",
        "--loader",
        "--max-old-space-size",
        "-r",
        "--redirect-warnings",
        "--require",
        "--run",
        "--test-name-pattern",
        "--test-reporter",
        "--test-reporter-destination",
        "--test-shard",
        "--title",
        "--watch-path",
    }
)
Activity = Literal["idle", "busy", "waiting", "unknown", "exited"]

# These values are intentionally about the *quality of an observation*, not
# about a CLI's chat content.  A chat UUID can be useful for diagnostics while
# still being unsafe to use for interruption when its process binding is only
# a startup claim or a caller supplied registration.
IdentityStatus = Literal["verified", "startup_only", "unverified"]

_IDENTITY_BLOCK_CODES = frozenset(
    {
        "CLI_IDENTITY_AMBIGUOUS",
        "CLI_IDENTITY_MISSING",
        "CLI_IDENTITY_STARTUP_ONLY",
        "CLI_IDENTITY_UNVERIFIED",
        "CLI_IDENTITY_EXPIRED",
        "PROCESS_IDENTITY_MISSING",
        "PROCESS_IDENTITY_CHANGED",
        "PROCESS_IDENTITY_UNVERIFIED",
        "CLI_UNSUPPORTED",
    }
)

# Cursor's process log is not a transcript API.  Keep reads bounded and retain
# only the conversationId from a classification-init line.  In particular,
# do not parse arbitrary JSON log fields, which may contain prompts or tokens.
DEFAULT_CURSOR_LOG_BYTES = 256 * 1024
DEFAULT_CURSOR_LOG_LINES = 4096
DEFAULT_KIRO_OUTPUT_BYTES = 512 * 1024
DEFAULT_KIRO_RECORDS = 2048
DEFAULT_KIRO_LEASE_BYTES = 16 * 1024
DEFAULT_KIRO_SESSION_META_BYTES = 64 * 1024
DEFAULT_GROK_SUMMARY_BYTES = 64 * 1024
DEFAULT_DSH_HEADER_BYTES = 16 * 1024
DEFAULT_PROCESS_ARG_BYTES = 64 * 1024

_UUID_RE = re.compile(
    rb"\"conversationId\"\s*:\s*\"([0-9a-fA-F]{8}-"
    rb"[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    rb"[0-9a-fA-F]{12})\""
)
_GENERIC_ID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_DSH_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")
_DSH_LOG_NAME_RE = re.compile(r"^session(?:\.v(\d+))?\.jsonl(?:\.zstd)?$")
_DSH_HEX_ESCAPE_RE = re.compile(r"~([0-9A-Fa-f]{4})")
_UUID_BYTES_RE = re.compile(
    rb"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    rb"[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"
)


class ExitOutcomeUnknown(RuntimeError):
    """The exit signal was delivered but its completion proof failed."""

    side_effect_status = "unknown"


class _PreExitRefusalError(RuntimeError):
    """The CLI exit preconditions failed before any signal was delivered."""

    side_effect_status = "not_attempted"


def normalize_cli(value: Any) -> str | None:
    """Map executable/context names to the supported CLI names."""

    if not isinstance(value, str):
        return None
    name = Path(value).name.casefold()
    if name in {"agy", "agy.exe", "antigravity-cli", "antigravity-cli.exe"}:
        return "agy"
    if name in {"claude", "claude.exe"}:
        return "claude"
    if name in {"codex", "codex.exe", "codex-cli"}:
        return "codex"
    if name in {"cursor", "cursor.exe", "cursor-agent", "cursor-agent.exe", "agent"}:
        return "cursor"
    if name in {
        "dsh",
        "dsh.exe",
        "dsh.cmd",
        "dsh.ps1",
        "dsh-headless",
        "dsh-headless.exe",
    }:
        return "dsh"
    if name in {
        "dsh-tui",
        "dsh-tui.exe",
        "dsh-tui.cmd",
        "dsh-tui.ps1",
        "dst",
        "dst.exe",
        "dst.cmd",
    }:
        return "dsh-tui"
    if name in {"grok", "grok.exe", "grok-cli", "grok-cli.exe"}:
        return "grok"
    if name in {"kiro", "kiro.exe", "kiro-cli", "kiro-cli.exe"}:
        return "kiro"
    return None


def _valid_uuid(value: Any) -> str | None:
    if not isinstance(value, str) or not _GENERIC_ID_RE.fullmatch(value):
        return None
    try:
        return str(uuid.UUID(value))
    except (ValueError, AttributeError):
        return None


def _valid_chat_id(value: Any, cli: str | None = None) -> str | None:
    """Validate a CLI chat identifier.

    Claude, Codex, Cursor, Agy, and Grok strictly require canonical UUIDs.  Kiro
    accepts canonical UUIDs (V1/V2) and ``sess_<uuid>`` identifiers (V3).
    ``dsh`` and ``dsh-tui`` also allow ``session-<uuid>`` and bounded
    filesystem-safe custom session IDs.
    """

    canonical_uuid = _valid_uuid(value)
    if canonical_uuid is not None:
        return canonical_uuid
    normalized_cli = normalize_cli(cli)
    if not isinstance(value, str) or not value:
        return None
    if normalized_cli == "kiro":
        if len(value) == 41 and value[:5].lower() == "sess_":
            inner = _valid_uuid(value[5:])
            if inner is not None:
                return f"sess_{inner}"
        return None
    if normalized_cli not in _DSH_CLIS:
        return None
    if len(value) > 96 or ".." in value:
        return None
    if value[:8].lower() == "session-":
        inner = _valid_uuid(value[8:])
        if inner is not None:
            return f"session-{inner}"
    if _DSH_SAFE_ID_RE.fullmatch(value):
        return value
    return None


def _safe_cwd(value: Any) -> str | None:
    if not isinstance(value, str) or not value or "\x00" in value:
        return None
    return value


def _process_identity(pid: int | None, process_start: str | None) -> dict[str, Any] | None:
    if pid is None or type(pid) is not int or pid <= 0:
        return None
    result: dict[str, Any] = {"pid": pid}
    if isinstance(process_start, str) and process_start:
        result["process_start"] = process_start
        # ClosingBackend's stable identity normalizer accepts the shared
        # start/start_time spellings.  Keep process_start as an explicit
        # provenance alias while exposing both compatibility keys.
        result["start"] = process_start
        result["start_time"] = process_start
    return result


def _with_process_identity(
    observation: "Observation", pid: int, process_start: str | None
) -> "Observation":
    identity = dict(observation.identity or {})
    identity.update(_process_identity(pid, process_start) or {})
    return replace(observation, identity=identity)


def _require_process_start(
    observation: "Observation", process_start: str | None
) -> "Observation":
    if observation.cli_sessions and (
        not isinstance(process_start, str) or not process_start
    ):
        return replace(
            observation,
            reason="chat UUID found but current process start token is unavailable",
            blocked_code=observation.blocked_code or "PROCESS_IDENTITY_MISSING",
        )
    return observation


@dataclass(frozen=True, slots=True)
class ChatEvidence:
    """A chat id that can be written to a recovery receipt.

    ``identity_source`` describes how the id was tied to the current process;
    it is not a claim that the CLI has durable history.  ``persistence_status``
    is deliberately an opaque, small value supplied by an adapter.  The
    separate ``identity_status`` field prevents a caller-supplied registration
    from looking equivalent to a UUID found in a file currently opened by the
    observed PID.
    """

    cli: str
    chat_uuid: str
    cwd: str | None = None
    identity_source: str = "registered_process"
    persistence_status: str | None = None
    resume_executable: str | None = None
    resume_argv: tuple[str, ...] = ()
    identity_status: IdentityStatus = "unverified"

    def __post_init__(self) -> None:
        cli = normalize_cli(self.cli)
        if cli is None:
            raise ValueError("unsupported CLI")
        chat_uuid = _valid_chat_id(self.chat_uuid, cli)
        if chat_uuid is None:
            if cli in _DSH_CLIS:
                raise ValueError("chat_uuid must be a valid DSH session id")
            if cli == "kiro":
                raise ValueError("chat_uuid must be a UUID or Kiro sess_<uuid> id")
            raise ValueError("chat_uuid must be a UUID")
        object.__setattr__(self, "cli", cli)
        object.__setattr__(self, "chat_uuid", chat_uuid)
        if self.cwd is not None and _safe_cwd(self.cwd) is None:
            raise ValueError("cwd must be a non-empty path")
        if not isinstance(self.identity_source, str) or not self.identity_source:
            raise ValueError("identity_source must be non-empty")
        if self.persistence_status is not None and not isinstance(
            self.persistence_status, str
        ):
            raise ValueError("persistence_status must be a string or null")
        if self.identity_status not in {"verified", "startup_only", "unverified"}:
            raise ValueError("invalid identity_status")
        if self.resume_executable is None:
            object.__setattr__(self, "resume_executable", self.cli)
        if not isinstance(self.resume_executable, str) or not self.resume_executable:
            raise ValueError("resume_executable must be non-empty")
        if not isinstance(self.resume_argv, tuple) or not all(
            isinstance(item, str) for item in self.resume_argv
        ):
            raise ValueError("resume_argv must contain strings")

    def as_record(self) -> dict[str, Any]:
        """Return the metadata shape consumed by the closing service."""

        return {
            "cli": self.cli,
            "chat_uuid": self.chat_uuid,
            "cwd": self.cwd,
            "identity_source": self.identity_source,
            "identity_status": self.identity_status,
            "persistence_status": self.persistence_status,
            "resume": {
                "executable": self.resume_executable,
                "argv": list(self.resume_argv),
            },
        }


@dataclass(frozen=True, slots=True)
class ProcessBinding:
    """An exact process/chat binding registered by the caller.

    The key is the iTerm session id held by the closing backend.  A binding is
    never looked up by cwd, title, or the newest file in a directory.
    """

    session_id: str
    cli: str
    pid: int
    chat: ChatEvidence | None = None
    cwd: str | None = None
    process_start: str | None = None
    activity: Activity = "unknown"
    activity_reason: str = "no passive lifecycle signal"
    # A binding is a caller hint until observe() proves the PID/start pair
    # and, for a chat id, a current process-opened artifact.  These fields are
    # deliberately not accepted as an override by register().
    identity_verified: bool = False
    activity_claimed: bool = False

    def __post_init__(self) -> None:
        cli = normalize_cli(self.cli)
        if cli is None:
            raise ValueError("unsupported CLI")
        if not isinstance(self.session_id, str) or not self.session_id:
            raise ValueError("session_id must be non-empty")
        if type(self.pid) is not int or self.pid <= 0:
            raise ValueError("pid must be a positive integer")
        if self.cwd is not None and _safe_cwd(self.cwd) is None:
            raise ValueError("cwd must be a non-empty path")
        if self.process_start is not None and (
            not isinstance(self.process_start, str) or not self.process_start
        ):
            raise ValueError("process_start must be a non-empty opaque token")
        if self.chat is not None and self.process_start is None:
            raise ValueError("chat binding requires a stable process_start")
        if self.activity not in {"idle", "busy", "waiting", "unknown", "exited"}:
            raise ValueError("invalid activity state")
        if type(self.identity_verified) is not bool:
            raise ValueError("identity_verified must be boolean")
        if type(self.activity_claimed) is not bool:
            raise ValueError("activity_claimed must be boolean")
        # A registration API does not carry a live prompt/event proof.  Keep
        # any claimed state out of the effective binding so idle cannot be
        # manufactured from a stale caller value.
        if self.activity != "unknown" and not self.activity_claimed:
            raise ValueError("non-unknown activity requires an evidence claim")
        object.__setattr__(self, "cli", cli)


@dataclass(frozen=True, slots=True)
class Observation:
    """Passive evidence returned by :meth:`CliRecoveryAdapter.observe`."""

    state: Activity
    reason: str
    identity: Mapping[str, Any] | None
    cli_sessions: tuple[ChatEvidence, ...] = ()
    blocked_code: str | None = None
    source: str | None = None
    # Identity and activity are intentionally reported independently.  A
    # process-opened transcript can prove a chat UUID while no passive source
    # proves whether the CLI is waiting, busy, or safe to close.
    evidence_gap: str | None = None
    activity_source: str | None = None
    activity_gap: str | None = None

    def as_probe(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "state": self.state,
            "reason": self.reason,
            "identity": dict(self.identity) if self.identity is not None else None,
            "cli_sessions": [item.as_record() for item in self.cli_sessions],
        }
        if self.blocked_code:
            result["blocked_code"] = self.blocked_code
        if self.source:
            result["identity_source"] = self.source
        if self.evidence_gap:
            result["evidence_gap"] = self.evidence_gap
        if self.activity_source:
            result["activity_source"] = self.activity_source
        if self.activity_gap:
            result["activity_evidence_gap"] = self.activity_gap
        return result


class _Runner:
    """Tiny subprocess seam used by Kiro listing and Cursor lsof lookup."""

    def __call__(
        self,
        argv: Sequence[str],
        *,
        cwd: str | None = None,
        timeout: float = 1.5,
    ) -> bytes:
        raise NotImplementedError


def _default_runner(
    argv: Sequence[str], *, cwd: str | None = None, timeout: float = 1.5
) -> bytes:
    """Run a fixed argv without a shell and return bounded stdout only."""

    try:
        completed = subprocess.run(
            list(argv),
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=timeout,
            shell=False,
        )
    except (OSError, subprocess.SubprocessError):
        return b""
    return completed.stdout[:DEFAULT_KIRO_OUTPUT_BYTES]


def _pid_alive(pid: int) -> bool:
    """Return liveness without reading command lines or process environments."""

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # A process can be alive while this user cannot signal it.  Keep the
        # result conservative; callers must not treat this as an exit proof.
        return True
    except OSError:
        return False
    return True


def _process_start_and_state(
    pid: int, runner: Callable[..., bytes]
) -> tuple[str | None, str | None]:
    """Read only ``pid/lstart/state`` for one PID, never command arguments."""

    executable = shutil.which("ps") or "/bin/ps"
    try:
        raw = runner(
            (executable, "-p", str(pid), "-o", "pid=,lstart=,state="),
            timeout=1.0,
        )[:4096]
    except Exception:
        return None, None
    try:
        line = raw.decode("utf-8", errors="strict").strip()
    except UnicodeDecodeError:
        return None, None
    parts = line.split()
    if len(parts) < 7:
        return None, None
    try:
        if int(parts[0]) != pid:
            return None, None
    except ValueError:
        return None, None
    # macOS lstart is five tokens after the PID; the final token is state.
    return " ".join(parts[1:6]), parts[6]


def _process_command_name(pid: int, runner: Callable[..., bytes]) -> str | None:
    """Read only the executable name for an optional same-PID exec check."""

    executable = shutil.which("ps") or "/bin/ps"
    try:
        raw = runner((executable, "-p", str(pid), "-o", "comm="), timeout=1.0)[:1024]
    except Exception:
        return None
    try:
        value = raw.decode("utf-8", errors="strict").strip().split(None, 1)[0]
    except (UnicodeDecodeError, IndexError):
        return None
    return Path(value).name or None


def _live_process_status(
    pid: int,
    expected_start: str | None,
    runner: Callable[..., bytes],
    expected_cli: str | None = None,
) -> Literal["verified", "changed", "exited", "unavailable"]:
    """Check one PID/start pair without treating missing ``ps`` as success.

    A process start token supplied by a caller is useful only when it can be
    compared with a fresh process observation.  ``unavailable`` is kept
    distinct from ``changed`` because a transient ``ps`` failure is an
    evidence gap, not proof that a process was reused.  Registration paths
    fail closed for both values; ordinary probes can still use the process
    provider's already allowlisted identity and expose the gap separately.
    """

    if type(pid) is not int or pid <= 0 or not isinstance(expected_start, str) or not expected_start:
        return "unavailable"
    current_start, state = _process_start_and_state(pid, runner)
    if current_start is None:
        return "exited" if not _pid_alive(pid) else "unavailable"
    if current_start != expected_start:
        return "changed"
    if state and state[0].upper() in {"Z", "X"}:
        return "exited"
    if expected_cli is not None:
        current_cli = normalize_cli(_process_command_name(pid, runner))
        if current_cli is not None and current_cli != normalize_cli(expected_cli):
            return "changed"
    return "verified"


def _self_and_ancestors(runner: Callable[..., bytes]) -> frozenset[int]:
    """Return local process ancestors without consulting command lines."""

    result: set[int] = set()
    current = os.getpid()
    while current > 0 and current not in result:
        result.add(current)
        try:
            executable = shutil.which("ps") or "/bin/ps"
            raw = runner((executable, "-p", str(current), "-o", "ppid="), timeout=1.0)
            parent = int(raw.decode("ascii", errors="strict").strip().split()[0])
        except (OSError, TypeError, ValueError, UnicodeError):
            break
        current = parent if parent != current else 0
    return frozenset(result)


def _wait_process_exit(
    pid: int,
    expected_start: str,
    runner: Callable[..., bytes],
    timeout: float,
) -> bool:
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        start, state = _process_start_and_state(pid, runner)
        if start is None:
            # ``ps`` can race process reaping.  A direct liveness check is
            # only a fallback; it never turns a changed PID into success.
            if not _pid_alive(pid):
                return True
        elif start != expected_start:
            return True
        elif state and state[0].upper() in {"Z", "X"}:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def _process_exit_verified(
    pid: int, expected_start: str, runner: Callable[..., bytes]
) -> bool:
    """Distinguish a gone process from a changed/reused PID after a wait."""

    start, state = _process_start_and_state(pid, runner)
    if start is None:
        return not _pid_alive(pid)
    if start != expected_start:
        return False
    return bool(state and state[0].upper() in {"Z", "X"})


def _stable_process_pair(value: Any) -> tuple[int, str] | None:
    """Extract one stable ``(pid, start)`` pair from allowlisted process data."""

    if not isinstance(value, Mapping):
        return None
    nested = value.get("identity")
    candidate = nested if isinstance(nested, Mapping) else value
    raw_pid = candidate.get("pid")
    if isinstance(raw_pid, bool):
        return None
    try:
        pid = int(raw_pid)
    except (TypeError, ValueError):
        return None
    if pid <= 0:
        return None
    raw_start = candidate.get(
        "start_time",
        candidate.get(
            "start",
            candidate.get("starttime", candidate.get("startTime", candidate.get("process_start"))),
        ),
    )
    if raw_start in (None, "") or not isinstance(raw_start, (str, int)):
        return None
    start = str(raw_start)
    return (pid, start) if start else None


def _probe_process_scope(
    probe: Mapping[str, Any],
) -> tuple[tuple[int, str], ...] | None:
    """Return the pre-signal process identity set carried by a probe.

    The process provider's ``process.processes`` list and its active/stopped
    lists are combined (duplicates are removed).  A present but malformed
    entry makes the scope unavailable rather than allowing a main-PID-only
    exit that could strand a reparented child.
    """

    main = _stable_process_pair(probe.get("identity"))
    if main is None:
        return None
    process = probe.get("process")
    if not isinstance(process, Mapping):
        return (main,)
    entries: list[Any] = []
    for key in ("process_identities", "processes", "active_jobs", "stopped_jobs"):
        value = process.get(key)
        if value is None:
            continue
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
            entries.extend(value)
        else:
            return None
    pairs: list[tuple[int, str]] = [main]
    for entry in entries:
        pair = _stable_process_pair(entry)
        if pair is None:
            return None
        if pair not in pairs:
            pairs.append(pair)
    return tuple(pairs)


def _process_scope_current(
    scope: Sequence[tuple[int, str]], runner: Callable[..., bytes]
) -> bool:
    """Reject PID reuse or missing evidence before delivering SIGINT."""

    for pair in scope:
        start, state = _process_start_and_state(pair[0], runner)
        if start is None:
            # A process that disappeared before the signal is harmless; an
            # alive PID with unavailable identity is unsafe to classify.
            if _pid_alive(pair[0]):
                return False
            continue
        if start != pair[1]:
            return False
        if state and state[0].upper() in {"Z", "X"}:
            continue
    return True


def _process_scope_exit_verified(
    scope: Sequence[tuple[int, str]], runner: Callable[..., bytes]
) -> bool:
    return all(_process_exit_verified(pid, start, runner) for pid, start in scope)


def _wait_process_scope_exit(
    scope: Sequence[tuple[int, str]],
    runner: Callable[..., bytes],
    timeout: float,
) -> bool:
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        if _process_scope_exit_verified(scope, runner):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def _opened_paths(pid: int, runner: Callable[..., bytes]) -> tuple[Path, ...]:
    """Return paths currently opened by exactly ``pid``.

    ``lsof`` is queried in field mode and only name fields are consumed.  No
    command-line or environment field is requested.  Callers still filter
    the result to their CLI's known storage roots before using a path.
    """

    if type(pid) is not int or pid <= 0:
        return ()
    executable = shutil.which("lsof") or "/usr/sbin/lsof"
    try:
        output = runner((executable, "-a", "-p", str(pid), "-Fn"), timeout=1.0)
    except Exception:
        return ()
    paths: list[Path] = []
    for raw in output.splitlines():
        if not raw.startswith(b"n"):
            continue
        try:
            candidate = Path(os.fsdecode(raw[1:]))
        except (OSError, ValueError):
            continue
        paths.append(candidate)
    return tuple(dict.fromkeys(paths))


def _cursor_log_paths(pid: int, runner: Callable[..., bytes]) -> tuple[Path, ...]:
    """Find Cursor log files currently opened by exactly ``pid``."""

    return tuple(
        candidate
        for candidate in _opened_paths(pid, runner)
        if candidate.name.startswith("session-")
        and candidate.name.endswith(".log")
        # Cursor uses a temporary directory for these logs.  Reject arbitrary
        # user files even if they happen to have the same basename.
        and "cursor-agent-logs-" in str(candidate.parent)
    )


@dataclass(frozen=True, slots=True)
class _AgyCommandContext:
    explicit_id: str | None = None
    ambiguous_id: bool = False
    non_chat_mode: bool = False
    print_mode: bool = False
    uses_local_storage: bool = True


def _normalize_agy_flag(flag: str) -> str:
    lower = flag.casefold()
    if lower.startswith("-") and not lower.startswith("--") and len(lower) > 2:
        return "-" + lower
    return lower


def _parse_agy_command_context(raw: bytes | None) -> _AgyCommandContext:
    if not raw:
        return _AgyCommandContext()
    text = raw[:DEFAULT_PROCESS_ARG_BYTES].decode("utf-8", errors="replace").strip()
    if not text:
        return _AgyCommandContext()
    tokens = text.split()
    args = tokens[1:]

    explicit_ids: list[str] = []
    non_chat_mode = False
    print_mode = False
    seen_prompt_flag = False
    uses_local_storage = True
    seen_positional = False

    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--":
            break
        if tok.startswith("-"):
            flag, sep, val = tok.partition("=")
            lower_flag = _normalize_agy_flag(flag)
            if lower_flag in _AGY_NON_CHAT_FLAGS:
                non_chat_mode = True
            elif lower_flag in _AGY_CONVERSATION_FLAGS:
                candidate = val if sep else (args[i + 1] if i + 1 < len(args) else None)
                if not sep and candidate is not None:
                    i += 1
                cid = _valid_uuid(candidate)
                if cid is not None and cid not in explicit_ids:
                    explicit_ids.append(cid)
            elif lower_flag == "--remote-agent":
                if not sep or val.casefold() not in {"false", "0"}:
                    uses_local_storage = False
            elif lower_flag in _AGY_PRINT_FLAGS:
                print_mode = True
                seen_prompt_flag = True
                if not sep and i + 1 < len(args):
                    i += 1
            elif lower_flag in _AGY_PROMPT_INTERACTIVE_FLAGS:
                seen_prompt_flag = True
                if not sep and i + 1 < len(args):
                    i += 1
            elif not sep and lower_flag in _AGY_VALUE_FLAGS:
                i += 1
            i += 1
            continue

        if not seen_positional and not seen_prompt_flag:
            seen_positional = True
            if tok.casefold() in _AGY_NON_CHAT_MODES:
                non_chat_mode = True
        i += 1

    return _AgyCommandContext(
        explicit_id=explicit_ids[0] if len(explicit_ids) == 1 else None,
        ambiguous_id=len(explicit_ids) > 1,
        non_chat_mode=non_chat_mode,
        print_mode=print_mode,
        uses_local_storage=uses_local_storage,
    )


def _agy_command_context(
    pid: int,
    runner: Callable[..., bytes],
) -> _AgyCommandContext:
    return _parse_agy_command_context(_process_command_raw(pid, runner))


@dataclass(frozen=True, slots=True)
class _DshCommandContext:
    mode: str | None = None
    profile: str | None = None
    explicit_id: str | None = None
    ambiguous_id: bool = False
    non_chat_mode: bool = False
    uses_dsh_storage: bool = True


def _process_command_raw(pid: int, runner: Callable[..., bytes]) -> bytes | None:
    executable = shutil.which("ps") or "/bin/ps"
    try:
        return runner(
            (executable, "-p", str(pid), "-o", "command="),
            timeout=1.0,
        )[:DEFAULT_PROCESS_ARG_BYTES]
    except Exception:
        return None


def _skip_dsh_entrypoint(tokens: list[str]) -> int:
    if not tokens:
        return 0
    first = Path(tokens[0].lstrip("-").replace("\\", "/")).name.casefold()
    if first not in {"node", "nodejs"}:
        return 1
    idx = 1
    while idx < len(tokens):
        token = tokens[idx]
        if token == "--":
            idx += 1
            break
        if not token.startswith("-"):
            break
        flag = token.split("=", 1)[0]
        if flag in _NODE_STOP_FLAGS:
            return len(tokens)
        if "=" not in token and token in _NODE_VALUE_FLAGS:
            idx += 2
            continue
        idx += 1
    return idx + 1 if idx < len(tokens) else len(tokens)


def _parse_dsh_command_context(raw: bytes | None, cli: str) -> _DshCommandContext:
    if not raw:
        return _DshCommandContext()
    text = raw[:DEFAULT_PROCESS_ARG_BYTES].decode("utf-8", errors="replace").strip()
    if not text:
        return _DshCommandContext()
    tokens = text.split()
    arg_start = _skip_dsh_entrypoint(tokens)
    args = tokens[arg_start:]

    id_flags = {"--session-id", "--resume"}
    if cli == "dsh-tui":
        id_flags.add("--session")

    profile: str | None = None
    backend: str | None = None
    subcommand: str | None = None
    print_mode = False
    seen_positional = False
    ids: list[str] = []

    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--":
            break
        if tok.startswith("-"):
            flag, sep, val = tok.partition("=")
            lower_flag = flag.casefold()
            if lower_flag in id_flags:
                candidate = val if sep else (args[i + 1] if i + 1 < len(args) else None)
                if not sep and candidate is not None:
                    i += 1
                cid = _valid_chat_id(candidate, cli)
                if cid is not None and cid not in ids:
                    ids.append(cid)
            elif lower_flag == "--profile":
                prof = val if sep else (args[i + 1] if i + 1 < len(args) else None)
                if not sep and prof is not None:
                    i += 1
                if prof:
                    profile = prof.casefold()
            elif lower_flag == "--backend":
                be = val if sep else (args[i + 1] if i + 1 < len(args) else None)
                if not sep and be is not None:
                    i += 1
                if be:
                    backend = be.casefold()
            elif cli == "dsh-tui" and lower_flag in {"-p", "--print"}:
                print_mode = True
            elif not sep and lower_flag in _DSH_VALUE_FLAGS:
                i += 1
            i += 1
            continue

        if not seen_positional:
            seen_positional = True
            lower_tok = tok.casefold()
            if cli == "dsh" and lower_tok in {
                "headless",
                "tui",
                "dsh-tui",
                "web",
                "sdk",
                "sdk-minimal",
                "plugin",
                "setup",
                "acp",
                "desktop",
                "agent",
            }:
                subcommand = lower_tok
            elif cli == "dsh-tui" and lower_tok == "run":
                subcommand = "run"
        i += 1

    effective_mode = profile or subcommand
    non_chat_mode = effective_mode in _DSH_NON_CHAT_MODES
    resolved_profile: str | None = None
    if cli == "dsh":
        if effective_mode in {"tui", "dsh-tui"}:
            mode: str | None = "tui"
            resolved_profile = effective_mode
        else:
            mode = effective_mode
    else:
        mode = "run" if (subcommand == "run" or print_mode) else None
    uses_dsh_storage = True if backend is None else backend in {"dsh", "deepseek-harness"}
    return _DshCommandContext(
        mode=mode,
        profile=resolved_profile,
        explicit_id=ids[0] if len(ids) == 1 else None,
        ambiguous_id=len(ids) > 1,
        non_chat_mode=non_chat_mode,
        uses_dsh_storage=uses_dsh_storage,
    )


def _dsh_command_context(
    pid: int,
    cli: str,
    runner: Callable[..., bytes],
) -> _DshCommandContext:
    normalized = normalize_cli(cli)
    if normalized not in _DSH_CLIS:
        return _DshCommandContext()
    return _parse_dsh_command_context(_process_command_raw(pid, runner), normalized)


@dataclass(frozen=True, slots=True)
class _ClaudeCommandContext:
    explicit_id: str | None = None
    ambiguous_id: bool = False
    settings_paths: tuple[str, ...] = ()


def _safe_claude_settings_path(value: Any) -> str | None:
    """Accept only bounded absolute ``.json`` file paths, never inline JSON."""

    if not isinstance(value, str):
        return None
    candidate = value.strip()
    if (
        not candidate
        or len(candidate) > 512
        or not candidate.startswith("/")
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in candidate)
        or any(ch in candidate for ch in ("{", "}", "[", "]", '"', "'", ";", "$", "`"))
    ):
        return None
    path_obj = Path(candidate)
    if path_obj.suffix.casefold() != ".json" or ".." in path_obj.parts:
        return None
    return candidate


def _split_command_tokens(text: str) -> list[str]:
    try:
        return shlex.split(text)
    except ValueError:
        return text.split()


def _parse_claude_command_context(raw: bytes | None) -> _ClaudeCommandContext:
    if not raw:
        return _ClaudeCommandContext()
    text = raw[:DEFAULT_PROCESS_ARG_BYTES].decode("utf-8", errors="replace").strip()
    if not text:
        return _ClaudeCommandContext()
    tokens = _split_command_tokens(text)
    args = tokens[1:]

    explicit_ids: list[str] = []
    settings_paths: list[str] = []

    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--":
            break
        if tok.startswith("-"):
            flag, sep, val = tok.partition("=")
            lower_flag = flag.casefold()
            if lower_flag in _CLAUDE_ID_FLAGS:
                candidate = val if sep else (args[i + 1] if i + 1 < len(args) else None)
                cid = _valid_uuid(candidate)
                if not sep and cid is not None:
                    i += 1
                if cid is not None and cid not in explicit_ids:
                    explicit_ids.append(cid)
            elif lower_flag == "--settings":
                candidate = val if sep else (args[i + 1] if i + 1 < len(args) else None)
                consumed = 0
                if not sep and candidate is not None and not candidate.startswith("-"):
                    consumed = 1
                    # ``ps -o command=`` strips shell quotes, so an unquoted
                    # absolute path containing spaces (such as
                    # ``/Users/.../Application Support/.../gateway.json``) can
                    # span adjacent non-flag tokens.  Rejoin up to 4 tokens
                    # only when the resulting file exists on disk.
                    if (
                        candidate.startswith("/")
                        and not candidate.casefold().endswith(".json")
                    ):
                        parts = [candidate]
                        for extra in range(1, 5):
                            nxt_idx = i + 1 + extra
                            if nxt_idx >= len(args) or args[nxt_idx].startswith("-"):
                                break
                            parts.append(args[nxt_idx])
                            joined = " ".join(parts)
                            if joined.casefold().endswith(".json"):
                                if os.path.isfile(joined):
                                    candidate = joined
                                    consumed = 1 + extra
                                break
                i += consumed
                safe_path = _safe_claude_settings_path(candidate)
                if safe_path is not None and safe_path not in settings_paths:
                    settings_paths.append(safe_path)
        i += 1

    return _ClaudeCommandContext(
        explicit_id=explicit_ids[0] if len(explicit_ids) == 1 else None,
        ambiguous_id=len(explicit_ids) > 1,
        settings_paths=tuple(settings_paths),
    )


def _claude_command_context(
    pid: int,
    runner: Callable[..., bytes],
) -> _ClaudeCommandContext:
    return _parse_claude_command_context(_process_command_raw(pid, runner))


@dataclass(frozen=True, slots=True)
class _KiroCommandContext:
    explicit_id: str | None = None
    ambiguous_id: bool = False
    non_chat_mode: bool = False
    uses_local_storage: bool = True


def _parse_kiro_command_context(raw: bytes | None) -> _KiroCommandContext:
    if not raw:
        return _KiroCommandContext()
    text = raw[:DEFAULT_PROCESS_ARG_BYTES].decode("utf-8", errors="replace").strip()
    if not text:
        return _KiroCommandContext()
    tokens = text.split()
    args = tokens[1:]

    explicit_ids: list[str] = []
    non_chat_mode = False
    uses_local_storage = True
    seen_positional = False

    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--":
            break
        if tok.startswith("-"):
            flag, sep, val = tok.partition("=")
            lower_flag = flag.casefold()
            # Note: ``-v`` on kiro-cli is ``--verbose`` while ``-V`` is ``--version``.
            if flag == "-V" or lower_flag in _KIRO_NON_CHAT_FLAGS:
                non_chat_mode = True
                if not sep and lower_flag in _KIRO_VALUE_FLAGS and i + 1 < len(args):
                    i += 1
            elif lower_flag == "--resume-id":
                candidate = val if sep else (args[i + 1] if i + 1 < len(args) else None)
                if not sep and candidate is not None:
                    i += 1
                cid = _valid_chat_id(candidate, "kiro")
                if cid is not None and cid not in explicit_ids:
                    explicit_ids.append(cid)
            elif lower_flag == "--cloud":
                if not sep or val.casefold() not in {"false", "0"}:
                    uses_local_storage = False
            elif not sep and lower_flag in _KIRO_VALUE_FLAGS:
                i += 1
            i += 1
            continue

        if not seen_positional:
            seen_positional = True
            if tok.casefold() in _KIRO_NON_CHAT_MODES:
                non_chat_mode = True
        i += 1

    return _KiroCommandContext(
        explicit_id=explicit_ids[0] if len(explicit_ids) == 1 else None,
        ambiguous_id=len(explicit_ids) > 1,
        non_chat_mode=non_chat_mode,
        uses_local_storage=uses_local_storage,
    )


def _kiro_command_context(
    pid: int,
    runner: Callable[..., bytes],
) -> _KiroCommandContext:
    return _parse_kiro_command_context(_process_command_raw(pid, runner))


@dataclass(frozen=True, slots=True)
class _GrokCommandContext:
    explicit_id: str | None = None
    ambiguous_id: bool = False
    non_chat_mode: bool = False
    print_mode: bool = False
    fork_session: bool = False
    uses_local_storage: bool = True


def _parse_grok_command_context(raw: bytes | None) -> _GrokCommandContext:
    if not raw:
        return _GrokCommandContext()
    text = raw[:DEFAULT_PROCESS_ARG_BYTES].decode("utf-8", errors="replace").strip()
    if not text:
        return _GrokCommandContext()
    tokens = _split_command_tokens(text)
    args = tokens[1:]

    resume_ids: list[str] = []
    session_ids: list[str] = []
    non_chat_mode = False
    print_mode = False
    seen_prompt_flag = False
    fork_session = False
    uses_local_storage = True
    seen_positional = False

    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--":
            break
        if tok.startswith("-"):
            flag, sep, val = tok.partition("=")
            lower_flag = flag.casefold()
            # Match clap conventions: ``-V`` is ``--version`` while ``-v`` may be verbose.
            if flag == "-V" or lower_flag in _GROK_NON_CHAT_FLAGS:
                non_chat_mode = True
            elif lower_flag in _GROK_RESUME_FLAGS:
                candidate = val if sep else None
                if not sep and i + 1 < len(args) and not args[i + 1].startswith("-"):
                    candidate = args[i + 1]
                    i += 1
                cid = _valid_uuid(candidate)
                if cid is not None and cid not in resume_ids:
                    resume_ids.append(cid)
            elif lower_flag in _GROK_SESSION_ID_FLAGS:
                candidate = val if sep else None
                if not sep and i + 1 < len(args) and not args[i + 1].startswith("-"):
                    candidate = args[i + 1]
                    i += 1
                cid = _valid_uuid(candidate)
                if cid is not None and cid not in session_ids:
                    session_ids.append(cid)
            elif lower_flag == "--fork-session":
                if not sep or val.casefold() not in {"false", "0"}:
                    fork_session = True
            elif lower_flag == "--no-persist":
                if not sep or val.casefold() not in {"false", "0"}:
                    uses_local_storage = False
            elif lower_flag in _GROK_PRINT_FLAGS:
                print_mode = True
                seen_prompt_flag = True
                if not sep and i + 1 < len(args) and not args[i + 1].startswith("-"):
                    i += 1
            elif lower_flag in {"-w", "--worktree"}:
                if not sep and i + 1 < len(args) and not args[i + 1].startswith("-"):
                    i += 1
            elif not sep and lower_flag in _GROK_VALUE_FLAGS:
                if i + 1 < len(args):
                    i += 1
            i += 1
            continue

        if not seen_positional and not seen_prompt_flag:
            seen_positional = True
            if tok.casefold() in _GROK_NON_CHAT_MODES:
                non_chat_mode = True
        i += 1

    effective_ids = list(session_ids) if fork_session else list(dict.fromkeys([*session_ids, *resume_ids]))
    return _GrokCommandContext(
        explicit_id=effective_ids[0] if len(effective_ids) == 1 else None,
        ambiguous_id=len(effective_ids) > 1,
        non_chat_mode=non_chat_mode,
        print_mode=print_mode,
        fork_session=fork_session,
        uses_local_storage=uses_local_storage,
    )


def _grok_command_context(
    pid: int,
    runner: Callable[..., bytes],
) -> _GrokCommandContext:
    return _parse_grok_command_context(_process_command_raw(pid, runner))


def _process_command_uuid(
    pid: int,
    cli: str,
    runner: Callable[..., bytes],
) -> str | None:
    """Extract one explicit UUID flag from a process command line.

    The command line is read into a bounded local buffer solely to match the
    documented UUID-bearing flags.  The raw command is never returned,
    logged, or included in an error.  A missing or ambiguous flag returns
    ``None`` so the caller can try a process-opened metadata path.
    """

    raw = _process_command_raw(pid, runner)
    if raw is None:
        return None
    normalized = normalize_cli(cli)
    if normalized == "agy":
        ctx = _parse_agy_command_context(raw)
        return None if (ctx.ambiguous_id or ctx.non_chat_mode) else ctx.explicit_id
    if normalized in _DSH_CLIS:
        ctx = _parse_dsh_command_context(raw, normalized)
        return None if ctx.ambiguous_id else ctx.explicit_id
    if normalized == "claude":
        ctx = _parse_claude_command_context(raw)
        return None if ctx.ambiguous_id else ctx.explicit_id
    if normalized == "grok":
        ctx = _parse_grok_command_context(raw)
        return None if (ctx.ambiguous_id or ctx.non_chat_mode) else ctx.explicit_id
    if normalized == "kiro":
        ctx = _parse_kiro_command_context(raw)
        return None if (ctx.ambiguous_id or ctx.non_chat_mode) else ctx.explicit_id
    if normalized == "codex":
        flags = (b"resume", b"--session-id")
    elif normalized == "cursor":
        flags = (b"--resume",)
    else:
        return None

    matches: list[str] = []
    for flag in flags:
        # A UUID may be supplied as ``--flag UUID`` or ``--flag=UUID``.  The
        # token boundaries avoid matching a UUID embedded in a credential.
        pattern = re.compile(
            rb"(?:^|[\x00\t\n\r ])" + re.escape(flag) + rb"(?:=|[\t ]+)" + _UUID_BYTES_RE.pattern
        )
        for match in pattern.finditer(raw):
            try:
                candidate = match.group(1).decode("ascii")
            except UnicodeDecodeError:
                continue
            value = _valid_uuid(candidate)
            if value is not None and value not in matches:
                matches.append(value)
    return matches[0] if len(matches) == 1 else None


def _decode_dsh_segment(segment: str) -> str:
    return _DSH_HEX_ESCAPE_RE.sub(lambda match: chr(int(match.group(1), 16)), segment)


def _is_dsh_session_path(path: Path) -> bool:
    name = path.name
    if name != "session.lock" and _DSH_LOG_NAME_RE.fullmatch(name) is None:
        return False
    session_dir = path.parent
    project_dir = session_dir.parent
    sessions_dir = project_dir.parent
    if sessions_dir.name != "sessions":
        return False
    if sessions_dir.parent.name == ".dsh":
        return True
    proj_name = project_dir.name
    return proj_name == "_no-cwd" or (
        len(proj_name) > 4 and proj_name.startswith("--") and proj_name.endswith("--")
    )


def _dsh_zstd_executable() -> str | None:
    found = shutil.which("zstd")
    if found:
        return found
    for candidate in ("/opt/homebrew/bin/zstd", "/usr/local/bin/zstd", "/usr/bin/zstd"):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def _best_dsh_log_in_dir(session_dir: Path) -> Path | None:
    candidates: list[tuple[int, int, Path]] = []
    try:
        entries = list(session_dir.iterdir())
    except OSError:
        return None
    for entry in entries:
        match = _DSH_LOG_NAME_RE.fullmatch(entry.name)
        if match is None:
            continue
        try:
            if not entry.is_file() or entry.stat().st_size <= 0:
                continue
        except OSError:
            continue
        version = int(match.group(1) or 0)
        is_zstd = 1 if entry.name.endswith(".zstd") else 0
        candidates.append((version, is_zstd, entry))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return candidates[0][2]


def _read_dsh_session_origin(log_path: Path) -> str | None:
    """Read only the first JSONL session-header record to identify subagents.

    Never reads transcript message records or returns raw header fields.
    """

    raw_line = b""
    if log_path.name.endswith(".zstd"):
        zstd_exe = _dsh_zstd_executable()
        if zstd_exe is None:
            return None
        try:
            proc = subprocess.Popen(
                (zstd_exe, "-dcq", "--", str(log_path)),
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            return None
        try:
            if proc.stdout is not None:
                raw_line = proc.stdout.readline(DEFAULT_DSH_HEADER_BYTES + 1)
        except OSError:
            return None
        finally:
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except OSError:
                    pass
            if proc.poll() is None:
                proc.terminate()
            try:
                proc.wait(timeout=0.5)
            except (OSError, subprocess.TimeoutExpired):
                proc.kill()
                try:
                    proc.wait(timeout=0.5)
                except (OSError, subprocess.TimeoutExpired):
                    pass
    else:
        try:
            with log_path.open("rb") as stream:
                raw_line = stream.readline(DEFAULT_DSH_HEADER_BYTES + 1)
        except OSError:
            return None
    if not raw_line or len(raw_line) > DEFAULT_DSH_HEADER_BYTES:
        return None
    try:
        payload = json.loads(raw_line.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, Mapping) or payload.get("type") != "session":
        return None
    origin = payload.get("origin")
    return origin if isinstance(origin, str) and origin else None


def _opened_dsh_sessions(
    pid: int,
    runner: Callable[..., bytes],
) -> tuple[tuple[tuple[str, str], ...], bool]:
    """Extract DSH root session ids from open ``session.lock`` / JSONL files."""

    by_dir: dict[Path, str] = {}
    for candidate in _opened_paths(pid, runner):
        if not _is_dsh_session_path(candidate):
            continue
        session_dir = candidate.parent
        if session_dir in by_dir:
            continue
        session_id = _valid_chat_id(_decode_dsh_segment(session_dir.name), "dsh")
        if session_id is None:
            continue
        by_dir[session_dir] = session_id

    if not by_dir:
        return (), False

    persisted: dict[str, str] = {}
    for session_dir, session_id in by_dir.items():
        if session_dir.is_dir():
            best_log = _best_dsh_log_in_dir(session_dir)
            if best_log is not None:
                if _read_dsh_session_origin(best_log) == "subagent":
                    continue
                persistence = "saved"
            else:
                persistence = "empty"
        else:
            persistence = "saved"
        existing = persisted.get(session_id)
        if existing != "saved":
            persisted[session_id] = persistence

    if len(persisted) > 1:
        return (), True
    return tuple(persisted.items()), False


def _opened_uuid_paths(
    pid: int,
    cli: str,
    runner: Callable[..., bytes],
) -> tuple[str, ...]:
    """Extract UUIDs from process-opened CLI metadata paths only."""

    normalized = normalize_cli(cli)
    if normalized not in {"claude", "codex"}:
        return ()
    values: list[str] = []
    for candidate in _opened_paths(pid, runner):
        if normalized == "claude":
            # Claude transcript filenames are UUID.jsonl beneath
            # ~/.claude/projects.  We use the open path as the process
            # binding and never read the JSONL body.
            if ".claude" not in candidate.parts or candidate.suffix != ".jsonl":
                continue
            if not any(part == "projects" for part in candidate.parts):
                continue
            value = _valid_uuid(candidate.stem)
        else:
            # Codex rollout files are named rollout-<uuid>.jsonl.zst beneath
            # ~/.codex/sessions.  A live process may have no rollout yet.
            if ".codex" not in candidate.parts or "sessions" not in candidate.parts:
                continue
            if not candidate.name.startswith("rollout-"):
                continue
            stem = candidate.name.removeprefix("rollout-")
            if stem.endswith(".jsonl.zst"):
                stem = stem[: -len(".jsonl.zst")]
            elif stem.endswith(".jsonl"):
                stem = stem[: -len(".jsonl")]
            else:
                continue
            value = _valid_uuid(stem)
        if value is not None and value not in values:
            values.append(value)
    return tuple(values)


def _is_agy_storage_root(app_dir: Path) -> bool:
    return app_dir.name == "antigravity-cli" or ".gemini" in app_dir.parts


def _agy_presence_uuid(path: Path) -> tuple[str, Path] | None:
    if path.parent.name != "presence" or path.suffix != ".lock":
        return None
    app_dir = path.parent.parent
    if not _is_agy_storage_root(app_dir):
        return None
    chat_uuid = _valid_uuid(path.stem)
    if chat_uuid is None:
        return None
    return chat_uuid, app_dir


def _agy_conversation_uuid(path: Path) -> tuple[str, Path] | None:
    if path.parent.name != "conversations":
        return None
    app_dir = path.parent.parent
    if not _is_agy_storage_root(app_dir):
        return None
    name = path.name
    if name.endswith(".db-wal"):
        stem = name[: -len(".db-wal")]
    elif name.endswith(".db-shm"):
        stem = name[: -len(".db-shm")]
    elif name.endswith(".db"):
        stem = name[: -len(".db")]
    else:
        return None
    chat_uuid = _valid_uuid(stem)
    if chat_uuid is None:
        return None
    return chat_uuid, app_dir


def _agy_db_persistence(app_dir: Path, chat_uuid: str, *, db_opened: bool) -> str:
    db_path = app_dir / "conversations" / f"{chat_uuid}.db"
    try:
        if db_path.is_file():
            return "saved" if db_path.stat().st_size > 0 else "empty"
        if app_dir.is_dir():
            return "saved" if db_opened else "empty"
    except OSError:
        return "saved" if db_opened else "unknown"
    return "saved"


def _opened_agy_sessions(
    pid: int,
    runner: Callable[..., bytes],
) -> tuple[tuple[tuple[str, str], ...], bool]:
    """Extract Antigravity CLI conversation UUIDs from process-opened files.

    Prefers ``presence/<uuid>.lock`` (the active foreground conversation lock)
    when held by the PID, and falls back to ``conversations/<uuid>.db`` (plus
    SQLite ``-wal``/``-shm`` sidecars) for non-TUI modes such as ``agy -p``.
    Never reads SQLite database contents.
    """

    presence: dict[str, Path] = {}
    conversations: dict[str, Path] = {}
    for candidate in _opened_paths(pid, runner):
        found_presence = _agy_presence_uuid(candidate)
        if found_presence is not None:
            chat_uuid, app_dir = found_presence
            presence.setdefault(chat_uuid, app_dir)
            continue
        found_conv = _agy_conversation_uuid(candidate)
        if found_conv is not None:
            chat_uuid, app_dir = found_conv
            conversations.setdefault(chat_uuid, app_dir)

    if presence:
        if len(presence) > 1:
            return (), True
        chat_uuid, app_dir = next(iter(presence.items()))
        persistence = _agy_db_persistence(
            app_dir, chat_uuid, db_opened=chat_uuid in conversations
        )
        return ((chat_uuid, persistence),), False

    if conversations:
        if len(conversations) > 1:
            return (), True
        chat_uuid, app_dir = next(iter(conversations.items()))
        persistence = _agy_db_persistence(app_dir, chat_uuid, db_opened=True)
        return ((chat_uuid, persistence),), False

    return (), False


def _classify_grok_session_path(path: Path) -> tuple[str, str, Path] | None:
    """Classify a process-opened file inside ``.grok/sessions/<proj>/<uuid>/``."""

    name = path.name
    if name in _GROK_LOCK_FILENAMES or name.endswith(".lock"):
        tier = "lock"
    elif name in _GROK_STREAM_FILENAMES:
        tier = "stream"
    elif name in _GROK_META_FILENAMES:
        tier = "meta"
    else:
        return None

    session_dir = path.parent
    project_dir = session_dir.parent
    sessions_dir = project_dir.parent
    if sessions_dir.name != "sessions":
        return None
    session_uuid = _valid_uuid(session_dir.name)
    if session_uuid is None:
        return None
    if (
        ".grok" not in sessions_dir.parts
        and sessions_dir.parent.name.casefold() not in {".grok", "grok"}
        and not project_dir.name.casefold().startswith("%2f")
    ):
        return None
    return tier, session_uuid, session_dir


def _grok_summary_is_subagent(session_dir: Path) -> bool:
    """Read only safe subagent-classification flags from ``summary.json``."""

    summary_path = session_dir / "summary.json"
    try:
        if summary_path.is_symlink() or not summary_path.is_file():
            return False
        if summary_path.stat().st_size > DEFAULT_GROK_SUMMARY_BYTES:
            return False
        payload = json.loads(summary_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError):
        return False
    if not isinstance(payload, Mapping):
        return False
    if payload.get("isSubagent") is True or payload.get("is_subagent") is True:
        return True
    for key in ("origin", "kind", "role"):
        value = payload.get(key)
        if isinstance(value, str) and value.casefold() == "subagent":
            return True
    return False


def _grok_session_persistence(session_dir: Path) -> str:
    """Check Grok session transcript presence by file size without reading bodies."""

    try:
        if session_dir.is_symlink():
            return "unknown"
        if not session_dir.is_dir():
            return "saved"
        for filename in ("updates.jsonl", "chat_history.jsonl"):
            candidate = session_dir / filename
            if not candidate.is_symlink() and candidate.is_file() and candidate.stat().st_size > 0:
                return "saved"
        return "empty"
    except OSError:
        return "unknown"


def _opened_grok_sessions(
    pid: int,
    runner: Callable[..., bytes],
) -> tuple[tuple[tuple[str, str], ...], bool]:
    """Extract Grok CLI session UUIDs from process-opened session files.

    Prefers open session lock files, then active JSONL transcript streams
    (``updates.jsonl`` / ``chat_history.jsonl``), then session metadata files
    (``summary.json`` / ``signals.json`` / ``plan.json``).  Automatically
    ignores ``session_search.sqlite``, ``subagents/`` child paths, and
    subagent-tagged sessions while failing closed on multiple root sessions.
    """

    tiers: dict[str, dict[str, Path]] = {"lock": {}, "stream": {}, "meta": {}}
    for candidate in _opened_paths(pid, runner):
        found = _classify_grok_session_path(candidate)
        if found is None:
            continue
        tier, session_uuid, session_dir = found
        tiers[tier].setdefault(session_uuid, session_dir)

    for tier_name in ("lock", "stream", "meta"):
        bucket = tiers[tier_name]
        if not bucket:
            continue
        filtered = {
            cid: sdir
            for cid, sdir in bucket.items()
            if not _grok_summary_is_subagent(sdir)
        }
        if not filtered:
            continue
        if len(filtered) > 1:
            return (), True
        cid, sdir = next(iter(filtered.items()))
        return ((cid, _grok_session_persistence(sdir)),), False

    return (), False


def _resume_spec(cli: str, chat_uuid: str) -> tuple[str, tuple[str, ...]]:
    return {
        "agy": ("agy", ("--conversation", chat_uuid)),
        "claude": ("claude", ("--resume", chat_uuid)),
        "codex": ("codex", ("resume", chat_uuid)),
        "cursor": ("cursor-agent", ("--resume", chat_uuid)),
        "dsh": ("dsh", ("headless", "--session-id", chat_uuid)),
        "dsh-tui": ("dsh-tui", ("--resume", chat_uuid)),
        "grok": ("grok", ("--resume", chat_uuid)),
        "kiro": ("kiro-cli", ("chat", "--resume-id", chat_uuid)),
    }[cli]


def _claude_resume_spec(
    chat_uuid: str,
    context: _ClaudeCommandContext | None = None,
) -> tuple[str, tuple[str, ...]]:
    prefix: list[str] = []
    if context is not None:
        for settings_path in context.settings_paths:
            prefix.extend(("--settings", settings_path))
    return ("claude", tuple([*prefix, "--resume", chat_uuid]))


def _dsh_resume_spec(
    cli: str,
    chat_id: str,
    context: _DshCommandContext | None = None,
) -> tuple[str, tuple[str, ...]]:
    if cli == "dsh" and context is not None and context.mode == "tui":
        return ("dsh", ("--profile", context.profile or "dsh-tui", "--resume", chat_id))
    if cli == "dsh-tui" and context is not None and context.mode == "run":
        return ("dsh-tui", ("run", "--session-id", chat_id))
    return _resume_spec(cli, chat_id)


def _parse_ps_tree_rows(
    raw: bytes,
) -> dict[int, tuple[int | None, str, str]]:
    """Parse ``ps -o pid=,ppid=,lstart=,state=`` output without command text."""

    try:
        text = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return {}
    rows: dict[int, tuple[int | None, str, str]] = {}
    for line in text.splitlines():
        parts = line.strip().split()
        if len(parts) >= 8:
            raw_pid, raw_ppid = parts[0], parts[1]
            lstart = " ".join(parts[2:7])
            state = parts[7]
        elif len(parts) == 4:
            raw_pid, raw_ppid, lstart, state = parts
        else:
            continue
        try:
            row_pid = int(raw_pid)
            row_ppid = int(raw_ppid)
        except ValueError:
            continue
        if row_pid <= 0 or not lstart or not state:
            continue
        rows[row_pid] = (row_ppid if row_ppid > 0 else None, lstart, state)
    return rows


def _kiro_process_tree(
    pid: int,
    runner: Callable[..., bytes],
) -> dict[int, tuple[int | None, str]]:
    """Return live ``{member_pid: (ppid, lstart)}`` for ``pid`` and descendants.

    Kiro V3 launches ``kiro-cli`` (host) -> ``bun`` -> ``node`` (agent worker),
    and the ``node`` worker writes ``~/.kiro/session-leases/<sess_id>.lease``
    recording its own ``pid`` and ``parentPid``.  Requiring a fresh ``ps``
    tree observation prevents matching stale lease files left by dead processes.
    """

    if type(pid) is not int or pid <= 0:
        return {}
    executable = shutil.which("ps") or "/bin/ps"
    rows: dict[int, tuple[int | None, str, str]] = {}
    try:
        raw_all = runner(
            (executable, "-ax", "-o", "pid=,ppid=,lstart=,state="),
            timeout=1.0,
        )[:DEFAULT_KIRO_OUTPUT_BYTES]
    except Exception:
        raw_all = b""
    if raw_all:
        rows = _parse_ps_tree_rows(raw_all)

    if pid not in rows:
        start, state = _process_start_and_state(pid, runner)
        if start is None or (state and state[0].upper() in {"Z", "X"}):
            return {}
        return {pid: (None, start)}

    children_by_ppid: dict[int, list[int]] = {}
    for row_pid, (row_ppid, _lstart, state) in rows.items():
        if state[0].upper() in {"Z", "X"}:
            continue
        if row_ppid is not None:
            children_by_ppid.setdefault(row_ppid, []).append(row_pid)

    root_ppid, root_lstart, root_state = rows[pid]
    if root_state[0].upper() in {"Z", "X"}:
        return {}
    tree: dict[int, tuple[int | None, str]] = {pid: (root_ppid, root_lstart)}
    stack = list(children_by_ppid.get(pid, ()))
    while stack:
        current = stack.pop()
        if current in tree or current not in rows:
            continue
        cur_ppid, cur_lstart, cur_state = rows[current]
        if cur_state[0].upper() in {"Z", "X"}:
            continue
        tree[current] = (cur_ppid, cur_lstart)
        stack.extend(children_by_ppid.get(current, ()))
    return tree


def _lease_acquired_after_lstart(acquired_at: str, lstart: str) -> bool:
    """Check ``acquiredAt`` is valid ISO-8601 and not older than ``lstart``."""

    try:
        acq_dt = _datetime.datetime.fromisoformat(acquired_at.replace("Z", "+00:00"))
    except ValueError:
        return False
    if acq_dt.tzinfo is None:
        return False
    try:
        local_tz = _datetime.datetime.now().astimezone().tzinfo
        lstart_dt = _datetime.datetime.strptime(
            lstart, "%a %b %d %H:%M:%S %Y"
        ).replace(tzinfo=local_tz)
    except ValueError:
        # Synthetic unit-test start tokens (e.g. ``start-1``) are not calendar
        # timestamps; PID/PPID liveness was already verified above.
        return True
    return (acq_dt - lstart_dt).total_seconds() >= -60.0


def _kiro_session_meta(
    session_id: str,
    cwd: str | None,
    home: Path,
) -> tuple[str | None, str]:
    """Inspect Kiro V3 session directory metadata without reading transcripts."""

    sessions_root = home / ".kiro" / "sessions"
    try:
        if sessions_root.is_symlink() or not sessions_root.is_dir():
            return cwd, "unknown"
        buckets = tuple(entry for entry in sessions_root.iterdir() if entry.is_dir() and not entry.is_symlink())
    except OSError:
        return cwd, "unknown"

    fallback: tuple[str | None, str] | None = None
    for bucket in buckets:
        session_dir = bucket / session_id
        try:
            if session_dir.is_symlink() or not session_dir.is_dir():
                continue
        except OSError:
            continue

        meta_cwd: str | None = None
        meta_path = session_dir / "session.json"
        has_meta = False
        try:
            if not meta_path.is_symlink() and meta_path.is_file():
                has_meta = True
                if meta_path.stat().st_size <= DEFAULT_KIRO_SESSION_META_BYTES:
                    raw_meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    if isinstance(raw_meta, Mapping):
                        for key in ("workspacePaths", "rootPaths"):
                            paths_val = raw_meta.get(key)
                            if isinstance(paths_val, list) and paths_val:
                                candidate_cwd = _safe_cwd(paths_val[0])
                                if candidate_cwd is not None:
                                    meta_cwd = candidate_cwd
                                    break
        except (OSError, UnicodeError, ValueError, json.JSONDecodeError):
            pass

        messages_path = session_dir / "messages.jsonl"
        try:
            if not messages_path.is_symlink() and messages_path.is_file() and messages_path.stat().st_size > 0:
                persistence = "saved"
            elif has_meta:
                persistence = "empty"
            else:
                persistence = "unknown"
        except OSError:
            persistence = "unknown"

        if cwd is not None and meta_cwd is not None:
            try:
                if Path(meta_cwd).resolve() != Path(cwd).resolve():
                    if fallback is None:
                        fallback = (cwd, persistence)
                    continue
            except OSError:
                if meta_cwd != cwd:
                    if fallback is None:
                        fallback = (cwd, persistence)
                    continue
        return meta_cwd or cwd, persistence

    return fallback if fallback is not None else (cwd, "unknown")


def _active_kiro_leases(
    pid: int,
    home: Path,
    runner: Callable[..., bytes],
) -> tuple[tuple[tuple[str, str | None, str], ...], bool]:
    """Find active Kiro V3 ``sess_<uuid>`` leases bound to ``pid``'s tree.

    Only ``pid``, ``parentPid``, and ``acquiredAt`` are inspected; lease tokens
    and transcript bodies are never retained.
    """

    lease_dir = home / ".kiro" / "session-leases"
    try:
        if lease_dir.is_symlink() or not lease_dir.is_dir():
            return (), False
        entries = sorted(lease_dir.iterdir(), key=lambda item: item.name)
    except OSError:
        return (), False
    if not entries:
        return (), False

    tree = _kiro_process_tree(pid, runner)
    if not tree:
        return (), False

    matched_ids: list[str] = []
    for entry in entries:
        if entry.suffix != ".lease":
            continue
        session_id = _valid_chat_id(entry.stem, "kiro")
        if session_id is None or not session_id.startswith("sess_"):
            continue
        try:
            if entry.is_symlink() or not entry.is_file():
                continue
            size = entry.stat().st_size
            if size <= 0 or size > DEFAULT_KIRO_LEASE_BYTES:
                continue
            payload = json.loads(entry.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError, json.JSONDecodeError):
            continue
        if not isinstance(payload, Mapping):
            continue
        lease_pid = payload.get("pid")
        if isinstance(lease_pid, bool) or not isinstance(lease_pid, int) or lease_pid not in tree:
            continue
        obs_ppid, obs_lstart = tree[lease_pid]
        lease_ppid = payload.get("parentPid")
        if lease_ppid is not None:
            if isinstance(lease_ppid, bool) or not isinstance(lease_ppid, int) or lease_ppid <= 0:
                continue
            if obs_ppid is not None and obs_ppid != lease_ppid:
                continue
            if lease_pid != pid and obs_ppid is not None and obs_ppid not in tree:
                continue
        elif lease_pid != pid and obs_ppid not in tree:
            continue
        acquired_at = payload.get("acquiredAt")
        if acquired_at is not None:
            if not isinstance(acquired_at, str) or not _lease_acquired_after_lstart(acquired_at, obs_lstart):
                continue
        if session_id not in matched_ids:
            matched_ids.append(session_id)

    if len(matched_ids) > 1:
        return (), True
    if not matched_ids:
        return (), False
    session_id = matched_ids[0]
    resolved_cwd, persistence = _kiro_session_meta(session_id, None, home)
    return ((session_id, resolved_cwd, persistence),), False


def _passive_process_chat(
    *,
    cli: str,
    pid: int,
    cwd: str | None,
    runner: Callable[..., bytes],
    home: Path | None = None,
) -> tuple[ChatEvidence | None, str | None]:
    """Find one UUID from current process metadata.

    An argv UUID identifies how the process started, but interactive CLIs can
    switch conversations in the same process.  A process-opened transcript or
    rollout is stronger current-session evidence.  argv-only therefore returns
    a chat record with ``CLI_IDENTITY_STARTUP_ONLY`` so callers can report the
    startup UUID without permitting interruption.
    """

    normalized = normalize_cli(cli)
    if normalized is None:
        return None, None
    if normalized == "agy":
        ctx = _agy_command_context(pid, runner)
        if ctx.non_chat_mode:
            return None, "CLI_IDENTITY_MISSING"
        if ctx.ambiguous_id:
            return None, "CLI_IDENTITY_AMBIGUOUS"
        if not ctx.uses_local_storage:
            if ctx.explicit_id is None:
                return None, None
            executable, argv = _resume_spec(normalized, ctx.explicit_id)
            return (
                ChatEvidence(
                    normalized,
                    ctx.explicit_id,
                    cwd=cwd,
                    identity_source="process_argv_startup",
                    persistence_status="unknown",
                    resume_executable=executable,
                    resume_argv=argv,
                    identity_status="startup_only",
                ),
                "CLI_IDENTITY_STARTUP_ONLY",
            )
        opened_agy, ambiguous_open = _opened_agy_sessions(pid, runner)
        if ambiguous_open:
            return None, "CLI_IDENTITY_AMBIGUOUS"
        opened_id, opened_persistence = opened_agy[0] if opened_agy else (None, None)
        if ctx.explicit_id is not None and opened_id is not None and ctx.explicit_id != opened_id:
            return None, "CLI_IDENTITY_AMBIGUOUS"
        value = opened_id or ctx.explicit_id
        if value is None:
            return None, None
        executable, argv = _resume_spec(normalized, value)
        is_opened = opened_id is not None
        return (
            ChatEvidence(
                normalized,
                value,
                cwd=cwd,
                identity_source="process_open_file" if is_opened else "process_argv_startup",
                persistence_status=opened_persistence if is_opened else "unknown",
                resume_executable=executable,
                resume_argv=argv,
                identity_status="verified" if is_opened else "startup_only",
            ),
            None if is_opened else "CLI_IDENTITY_STARTUP_ONLY",
        )
    if normalized in _DSH_CLIS:
        ctx = _dsh_command_context(pid, normalized, runner)
        if ctx.ambiguous_id:
            return None, "CLI_IDENTITY_AMBIGUOUS"
        if not ctx.uses_dsh_storage:
            if ctx.explicit_id is None:
                return None, None
            executable, argv = _dsh_resume_spec(normalized, ctx.explicit_id, ctx)
            return (
                ChatEvidence(
                    normalized,
                    ctx.explicit_id,
                    cwd=cwd,
                    identity_source="process_argv_startup",
                    persistence_status="unknown",
                    resume_executable=executable,
                    resume_argv=argv,
                    identity_status="startup_only",
                ),
                "CLI_IDENTITY_STARTUP_ONLY",
            )
        opened_dsh, ambiguous_open = _opened_dsh_sessions(pid, runner)
        if ambiguous_open:
            return None, "CLI_IDENTITY_AMBIGUOUS"
        if ctx.non_chat_mode:
            return None, "CLI_IDENTITY_MISSING"
        opened_id, opened_persistence = opened_dsh[0] if opened_dsh else (None, None)
        if ctx.explicit_id is not None and opened_id is not None and ctx.explicit_id != opened_id:
            return None, "CLI_IDENTITY_AMBIGUOUS"
        value = opened_id or ctx.explicit_id
        if value is None:
            return None, None
        executable, argv = _dsh_resume_spec(normalized, value, ctx)
        is_opened = opened_id is not None
        return (
            ChatEvidence(
                normalized,
                value,
                cwd=cwd,
                identity_source="process_open_file" if is_opened else "process_argv_startup",
                persistence_status=opened_persistence if is_opened else "unknown",
                resume_executable=executable,
                resume_argv=argv,
                identity_status="verified" if is_opened else "startup_only",
            ),
            None if is_opened else "CLI_IDENTITY_STARTUP_ONLY",
        )

    if normalized == "claude":
        ctx = _claude_command_context(pid, runner)
        if ctx.ambiguous_id:
            return None, "CLI_IDENTITY_AMBIGUOUS"
        opened = _opened_uuid_paths(pid, normalized, runner)
        if len(opened) > 1:
            return None, "CLI_IDENTITY_AMBIGUOUS"
        opened_id = opened[0] if opened else None
        if ctx.explicit_id is not None and opened_id is not None and ctx.explicit_id != opened_id:
            return None, "CLI_IDENTITY_AMBIGUOUS"
        value = opened_id or ctx.explicit_id
        if value is None:
            return None, None
        is_opened = opened_id is not None
        executable, argv = _claude_resume_spec(value, ctx)
        return (
            ChatEvidence(
                normalized,
                value,
                cwd=cwd,
                identity_source="process_open_file" if is_opened else "process_argv_startup",
                persistence_status="saved" if is_opened else "unknown",
                resume_executable=executable,
                resume_argv=argv,
                identity_status="verified" if is_opened else "startup_only",
            ),
            None if is_opened else "CLI_IDENTITY_STARTUP_ONLY",
        )
    if normalized == "grok":
        ctx = _grok_command_context(pid, runner)
        if ctx.non_chat_mode:
            return None, "CLI_IDENTITY_MISSING"
        if ctx.ambiguous_id:
            return None, "CLI_IDENTITY_AMBIGUOUS"
        if not ctx.uses_local_storage:
            if ctx.explicit_id is None:
                return None, "CLI_IDENTITY_MISSING"
            executable, argv = _resume_spec(normalized, ctx.explicit_id)
            return (
                ChatEvidence(
                    normalized,
                    ctx.explicit_id,
                    cwd=cwd,
                    identity_source="process_argv_startup",
                    persistence_status="unknown",
                    resume_executable=executable,
                    resume_argv=argv,
                    identity_status="startup_only",
                ),
                "CLI_IDENTITY_STARTUP_ONLY",
            )
        opened_grok, ambiguous_open = _opened_grok_sessions(pid, runner)
        if ambiguous_open:
            return None, "CLI_IDENTITY_AMBIGUOUS"
        opened_id, opened_persistence = opened_grok[0] if opened_grok else (None, None)
        if ctx.explicit_id is not None and opened_id is not None and ctx.explicit_id != opened_id:
            return None, "CLI_IDENTITY_AMBIGUOUS"
        value = opened_id or ctx.explicit_id
        if value is None:
            return None, None
        executable, argv = _resume_spec(normalized, value)
        is_opened = opened_id is not None
        return (
            ChatEvidence(
                normalized,
                value,
                cwd=cwd,
                identity_source="process_open_file" if is_opened else "process_argv_startup",
                persistence_status=opened_persistence if is_opened else "unknown",
                resume_executable=executable,
                resume_argv=argv,
                identity_status="verified" if is_opened else "startup_only",
            ),
            None if is_opened else "CLI_IDENTITY_STARTUP_ONLY",
        )
    if normalized == "kiro":
        ctx = _kiro_command_context(pid, runner)
        if ctx.non_chat_mode:
            return None, "CLI_IDENTITY_MISSING"
        if ctx.ambiguous_id:
            return None, "CLI_IDENTITY_AMBIGUOUS"
        if not ctx.uses_local_storage:
            if ctx.explicit_id is None:
                return None, "CLI_IDENTITY_MISSING"
            executable, argv = _resume_spec(normalized, ctx.explicit_id)
            return (
                ChatEvidence(
                    normalized,
                    ctx.explicit_id,
                    cwd=cwd,
                    identity_source="process_argv_startup",
                    persistence_status="unknown",
                    resume_executable=executable,
                    resume_argv=argv,
                    identity_status="startup_only",
                ),
                "CLI_IDENTITY_STARTUP_ONLY",
            )
        effective_home = home if home is not None else Path.home()
        leased_kiro, ambiguous_lease = _active_kiro_leases(pid, effective_home, runner)
        if ambiguous_lease:
            return None, "CLI_IDENTITY_AMBIGUOUS"
        leased_id, leased_cwd, leased_persistence = (
            leased_kiro[0] if leased_kiro else (None, None, None)
        )
        if ctx.explicit_id is not None and leased_id is not None and ctx.explicit_id != leased_id:
            return None, "CLI_IDENTITY_AMBIGUOUS"
        value = leased_id or ctx.explicit_id
        if value is None:
            return None, None
        is_leased = leased_id is not None
        resolved_cwd = cwd
        persistence = "unknown"
        if is_leased:
            meta_cwd, meta_persistence = _kiro_session_meta(value, cwd, effective_home)
            resolved_cwd = cwd or meta_cwd or leased_cwd
            persistence = meta_persistence if meta_persistence != "unknown" else (leased_persistence or "unknown")
        executable, argv = _resume_spec(normalized, value)
        return (
            ChatEvidence(
                normalized,
                value,
                cwd=resolved_cwd,
                identity_source="kiro_session_lease" if is_leased else "process_argv_startup",
                persistence_status=persistence,
                resume_executable=executable,
                resume_argv=argv,
                identity_status="verified" if is_leased else "startup_only",
            ),
            None if is_leased else "CLI_IDENTITY_STARTUP_ONLY",
        )

    candidates: list[tuple[str, str]] = []
    explicit = _process_command_uuid(pid, normalized, runner)
    opened = _opened_uuid_paths(pid, normalized, runner)
    if explicit is not None:
        candidates.append((explicit, "process_argv"))
    candidates.extend((value, "process_open_file") for value in opened)
    unique = {value for value, _source in candidates}
    if len(unique) > 1:
        return None, "CLI_IDENTITY_AMBIGUOUS"
    if not unique:
        return None, None
    value = next(iter(unique))
    # A matching open file upgrades argv evidence to current-session evidence.
    source = "process_open_file" if opened else "process_argv_startup"
    executable, argv = _resume_spec(normalized, value)
    persistence = "saved" if opened else "unknown"
    blocked_code = None if opened else "CLI_IDENTITY_STARTUP_ONLY"
    return (
        ChatEvidence(
            normalized,
            value,
            cwd=cwd,
            identity_source=source,
            persistence_status=persistence,
            resume_executable=executable,
            resume_argv=argv,
            identity_status="verified" if opened else "startup_only",
        ),
        blocked_code,
    )


def _conversation_id_from_cursor_log(
    path: Path,
    *,
    max_bytes: int = DEFAULT_CURSOR_LOG_BYTES,
    max_lines: int = DEFAULT_CURSOR_LOG_LINES,
) -> str | None:
    """Extract only a UUID from Cursor's classification-init event.

    The scan is bounded and line-oriented.  Nonmatching lines are discarded
    immediately; no transcript or arbitrary JSON value is returned to callers.
    """

    if max_bytes <= 0 or max_lines <= 0:
        return None
    values = _conversation_ids_from_cursor_log(
        path, max_bytes=max_bytes, max_lines=max_lines
    )
    return values[0] if len(values) == 1 else None


def _conversation_ids_from_cursor_log(
    path: Path,
    *,
    max_bytes: int = DEFAULT_CURSOR_LOG_BYTES,
    max_lines: int = DEFAULT_CURSOR_LOG_LINES,
) -> tuple[str, ...]:
    """Return all distinct classification-init UUIDs in one Cursor log."""

    if max_bytes <= 0 or max_lines <= 0:
        return ()
    values: list[str] = []
    try:
        with path.open("rb") as stream:
            consumed = 0
            for _ in range(max_lines):
                line = stream.readline(min(16 * 1024, max_bytes - consumed + 1))
                if not line:
                    break
                consumed += len(line)
                if consumed > max_bytes:
                    break
                if b"conversationClassification.init" not in line:
                    continue
                match = _UUID_RE.search(line)
                if match is None:
                    continue
                try:
                    candidate = match.group(1).decode("ascii")
                except UnicodeDecodeError:
                    continue
                value = _valid_uuid(candidate)
                if value is not None and value not in values:
                    values.append(value)
    except (OSError, ValueError):
        return ()
    return tuple(values)


def _cursor_meta(uuid_value: str, cwd: str | None, home: Path) -> tuple[str | None, str | None]:
    """Read only whitelisted Cursor metadata for an already found UUID."""

    roots = [home / ".cursor" / "acp-sessions"]
    old_root = home / ".cursor" / "chats"
    try:
        old_parents = tuple(path for path in old_root.iterdir() if path.is_dir())
    except OSError:
        old_parents = ()
    roots.extend(old_parent for old_parent in old_parents)

    for root in roots:
        path = root / uuid_value / "meta.json"
        try:
            if path.is_symlink() or not path.is_file():
                continue
            # Cursor metadata is small; refusing oversized files prevents a
            # future format change from turning this into transcript access.
            if path.stat().st_size > 64 * 1024:
                continue
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError, json.JSONDecodeError):
            continue
        if not isinstance(raw, Mapping):
            continue
        meta_cwd = _safe_cwd(raw.get("cwd"))
        if cwd is not None and meta_cwd is not None:
            try:
                if Path(meta_cwd).resolve() != Path(cwd).resolve():
                    continue
            except OSError:
                if meta_cwd != cwd:
                    continue
        has_conversation = raw.get("hasConversation")
        if has_conversation is True:
            persistence = "saved"
        elif has_conversation is False:
            persistence = "empty"
        else:
            persistence = "unknown"
        return meta_cwd or cwd, persistence
    return cwd, None


def _cursor_observation(
    *,
    pid: int,
    cwd: str | None,
    home: Path,
    runner: Callable[..., bytes],
    supplied_chat: ChatEvidence | None = None,
    expected_chat_uuid: str | None = None,
    activity: Activity = "unknown",
    activity_reason: str | None = None,
) -> Observation:
    if not _pid_alive(pid):
        return Observation(
            "exited", "the bound Cursor process is no longer alive", {"pid": pid}, (), source="pid"
        )

    chat = supplied_chat
    source = "registered_process" if chat is not None else None
    found_values: list[tuple[str, Path]] = []
    for candidate in _cursor_log_paths(pid, runner):
        for found in _conversation_ids_from_cursor_log(candidate):
            if all(found != value for value, _ in found_values):
                found_values.append((found, candidate))
    if len(found_values) > 1:
        return Observation(
            activity,
            "Cursor process log contains multiple conversation UUIDs",
            {"pid": pid},
            (),
            blocked_code="CLI_IDENTITY_AMBIGUOUS",
            source="cursor_pid_log",
        )
    if found_values:
        found, _ = found_values[0]
        if (
            expected_chat_uuid is not None
            and found != expected_chat_uuid
        ) or (
            chat is not None
            and chat.chat_uuid != found
        ):
            return Observation(
                activity,
                "Cursor registered/startup UUID conflicts with the current process log UUID",
                {"pid": pid},
                (),
                blocked_code="CLI_IDENTITY_AMBIGUOUS",
                source="cursor_pid_log",
            )
        if chat is None or chat.chat_uuid == found:
            meta_cwd, persistence = _cursor_meta(found, cwd, home)
            # A caller registration is only a candidate.  Once the supplied
            # PID's current log agrees, replace it with the process-bound
            # evidence so the distinction survives into receipts and exit
            # checks.
            chat = ChatEvidence(
                "cursor",
                found,
                cwd=meta_cwd,
                identity_source="cursor_pid_log",
                persistence_status=persistence,
                resume_executable="cursor-agent",
                resume_argv=("--resume", found),
                identity_status="verified",
            )
            source = "cursor_pid_log"

    if chat is None:
        return Observation(
            activity,
            activity_reason or "Cursor process is recognized but no process-bound chat UUID was found",
            {"pid": pid},
            (),
            blocked_code="CLI_IDENTITY_MISSING",
            source="cursor_pid",
        )
    reason = activity_reason or "Cursor process identity is bound; task activity is not passively exposed"
    # File age/size is intentionally not used as a current-session or idle
    # signal.  The only identity claim above comes from the log being opened
    # by this PID and containing one unambiguous classification event.
    return Observation(activity, reason, {"pid": pid}, (chat,), source=source)


def _parse_kiro_sessions(raw: bytes, *, cwd: str | None) -> tuple[dict[str, Any], ...]:
    """Parse only id/status/cwd fields from Kiro's JSON session listing."""

    if not raw or len(raw) > DEFAULT_KIRO_OUTPUT_BYTES:
        return ()
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, json.JSONDecodeError):
        return ()
    records: list[tuple[Mapping[str, Any], str | None]] = []
    if isinstance(value, list):
        for entry in value:
            if not isinstance(entry, Mapping):
                continue
            nested = entry.get("sessions")
            if isinstance(nested, list):
                env_cwd = _safe_cwd(entry.get("cwd") or entry.get("working_directory"))
                for sub in nested:
                    if isinstance(sub, Mapping):
                        records.append((sub, env_cwd))
            else:
                records.append((entry, None))
    elif isinstance(value, Mapping):
        candidate = value.get("sessions")
        env_cwd = _safe_cwd(value.get("cwd") or value.get("working_directory"))
        if isinstance(candidate, list):
            for sub in candidate:
                if isinstance(sub, Mapping):
                    records.append((sub, env_cwd))
        else:
            records.append((value, None))
    else:
        return ()
    result: list[dict[str, Any]] = []
    for item, env_cwd in records[:DEFAULT_KIRO_RECORDS]:
        chat_id = _valid_chat_id(
            item.get("session_id") or item.get("sessionId") or item.get("id") or item.get("uuid"),
            "kiro",
        )
        if chat_id is None:
            continue
        item_cwd = _safe_cwd(item.get("cwd") or item.get("working_directory")) or env_cwd
        if cwd is not None and item_cwd is not None:
            try:
                if Path(cwd).resolve() != Path(item_cwd).resolve():
                    continue
            except OSError:
                if cwd != item_cwd:
                    continue
        status = item.get("status")
        if not isinstance(status, str):
            status = None
        result.append({"chat_uuid": chat_id, "cwd": item_cwd or cwd, "status": status})
    return tuple(result)


def _kiro_observation(
    *,
    pid: int,
    cwd: str | None,
    runner: Callable[..., bytes],
    executable: str = "kiro-cli",
    supplied_chat: ChatEvidence | None = None,
    activity: Activity = "unknown",
    activity_reason: str | None = None,
) -> Observation:
    if not _pid_alive(pid):
        return Observation("exited", "the bound Kiro process is no longer alive", {"pid": pid}, (), source="pid")
    if supplied_chat is not None:
        default_reason = (
            "Kiro process identity is bound; task activity is not passively exposed"
            if supplied_chat.identity_source == "kiro_session_lease"
            else "Kiro process identity is registered; task activity is not passively exposed"
        )
        return Observation(
            activity,
            activity_reason or default_reason,
            {"pid": pid},
            (supplied_chat,),
            source=supplied_chat.identity_source,
        )
    # This command is read-only, but its result is only a candidate list.  We
    # deliberately do not bind a candidate to the PID without a registration.
    try:
        output = runner(
            (executable, "chat", "--list-sessions", "--format", "json"),
            cwd=cwd,
            timeout=1.5,
        )
    except Exception:
        output = b""
    candidates = _parse_kiro_sessions(output, cwd=cwd)
    busy = [item for item in candidates if item.get("status") == "in_progress"]
    reason = activity_reason or "Kiro exposes saved-session status but no process-bound foreground UUID"
    if busy:
        reason = f"{reason}; {len(busy)} saved session(s) report in_progress"
    return Observation(
        activity,
        reason,
        {"pid": pid},
        (),
        blocked_code="CLI_IDENTITY_MISSING",
        source="kiro_session_list" if candidates else "kiro_pid",
    )


class CliRecoveryAdapter:
    """Exact-session registry plus conservative passive CLI observations."""

    def __init__(
        self,
        *,
        home: str | os.PathLike[str] | None = None,
        runner: Callable[..., bytes] | None = None,
        monotonic: Callable[[], float] | None = None,
    ) -> None:
        self.home = Path(home).expanduser() if home is not None else Path.home()
        self.runner = runner or _default_runner
        self.monotonic = monotonic or time.monotonic
        self._bindings: dict[str, ProcessBinding] = {}

    def register(
        self,
        session_id: str,
        *,
        cli: str,
        pid: int,
        chat_uuid: str | None = None,
        cwd: str | None = None,
        process_start: str | None = None,
        activity: Activity = "unknown",
        activity_reason: str = "registered process has no task activity signal",
        persistence_status: str | None = None,
        identity_source: str = "registered_process",
    ) -> ProcessBinding:
        """Register exact launch/resume evidence for one iTerm session.

        Callers should invoke this when they launch/resume a CLI or when a
        trusted integration returns its chat id.  It is safe to call again
        with a new process; the old binding is replaced atomically in memory.
        """

        normalized = normalize_cli(cli)
        if normalized is None:
            raise ValueError("unsupported CLI")
        chat: ChatEvidence | None = None
        if chat_uuid is not None:
            resume = _resume_spec(normalized, chat_uuid)
            chat = ChatEvidence(
                normalized,
                chat_uuid,
                cwd=cwd,
                identity_source=identity_source,
                persistence_status=persistence_status,
                resume_executable=resume[0],
                resume_argv=resume[1],
                identity_status="unverified",
            )
        if activity not in {"idle", "busy", "waiting", "unknown", "exited"}:
            raise ValueError("invalid activity state")
        activity_claimed = activity != "unknown"
        if activity_claimed:
            # Keep the caller's claim visible only as a gap.  It must not be
            # used as an effective idle/busy state by observe().
            activity = "unknown"
            activity_reason = (
                "registration supplied an activity claim without a live prompt/event proof"
            )
        binding = ProcessBinding(
            session_id=session_id,
            cli=normalized,
            pid=pid,
            chat=chat,
            cwd=cwd,
            process_start=process_start,
            activity=activity,
            activity_reason=activity_reason,
            identity_verified=False,
            activity_claimed=activity_claimed,
        )
        self._bindings[session_id] = binding
        return binding

    def register_chat(
        self,
        session_id: str,
        *,
        chat_uuid: str,
        persistence_status: str | None = None,
        identity_source: str = "registered_process",
    ) -> ProcessBinding:
        """Add an id to an existing exact process binding."""

        binding = self._bindings.get(session_id)
        if binding is None:
            raise KeyError(session_id)
        normalized = normalize_cli(binding.cli)
        assert normalized is not None
        resume = _resume_spec(normalized, chat_uuid)
        chat = ChatEvidence(
            normalized,
            chat_uuid,
            cwd=binding.cwd,
            identity_source=identity_source,
            persistence_status=persistence_status,
            resume_executable=resume[0],
            resume_argv=resume[1],
            identity_status="unverified",
        )
        replacement = replace(binding, chat=chat, identity_verified=False)
        self._bindings[session_id] = replacement
        return replacement

    def unregister(self, session_id: str) -> None:
        self._bindings.pop(session_id, None)

    def binding(self, session_id: str) -> ProcessBinding | None:
        return self._bindings.get(session_id)

    def _binding_identity_gap(
        self, binding: ProcessBinding
    ) -> tuple[str, str] | None:
        """Return a diagnostic when a caller registration is not current.

        ``register`` is intentionally a hinting API.  It may remember a UUID
        for reporting, but it must not turn arbitrary PID/UUID input into an
        interrupt-capable identity.  A fresh PID/start comparison is required
        before a registered chat is considered verified.  The check is only
        applied to registered bindings; the closing backend's process
        provider already supplies the allowlisted identity for an unregistered
        passive observation.
        """

        if binding.chat is None:
            return None
        if not isinstance(binding.process_start, str) or not binding.process_start:
            return (
                "PROCESS_IDENTITY_MISSING",
                "registered chat has no stable process start token",
            )
        status = _live_process_status(
            binding.pid,
            binding.process_start,
            self.runner,
            expected_cli=binding.cli,
        )
        if status == "verified":
            return None
        if status == "changed":
            return (
                "PROCESS_IDENTITY_CHANGED",
                "registered PID is no longer the same process instance",
            )
        if status == "exited":
            return ("CLI_IDENTITY_EXPIRED", "registered process instance has exited")
        return (
            "PROCESS_IDENTITY_UNVERIFIED",
            "current process start token could not be verified",
        )

    @staticmethod
    def _registration_activity_gap(binding: ProcessBinding) -> tuple[str, str] | None:
        """Describe an activity claim that has no live prompt/event proof."""

        if not binding.activity_claimed:
            return None
        return (
            "ACTIVITY_EVIDENCE_UNVERIFIED",
            "registration does not provide a current prompt or lifecycle event",
        )

    @staticmethod
    def _context_value(row: Mapping[str, Any], name: str) -> Any:
        context = row.get("context")
        if not isinstance(context, Mapping):
            return None
        value = context.get(name)
        if isinstance(value, Mapping):
            return value.get("value")
        return value

    @staticmethod
    def _process_candidates(process: Any) -> list[tuple[str, int, str | None]]:
        """Reduce process-provider facts to executable/pid/start triples."""

        if not isinstance(process, Mapping):
            return []
        values: list[Any] = []
        for key in ("active_jobs", "stopped_jobs"):
            candidate = process.get(key)
            if isinstance(candidate, Sequence) and not isinstance(candidate, (str, bytes)):
                values.extend(candidate)
        values.append(process)
        result: list[tuple[str, int, str | None]] = []
        for value in values:
            if not isinstance(value, Mapping):
                continue
            executable = value.get("executable") or value.get("program")
            cli = normalize_cli(executable)
            if cli is None:
                continue
            identity = value.get("identity")
            identity = identity if isinstance(identity, Mapping) else value
            raw_pid = identity.get("pid", value.get("pid")) if isinstance(identity, Mapping) else None
            try:
                pid = int(raw_pid)
            except (TypeError, ValueError):
                continue
            if pid <= 0:
                continue
            start = identity.get("start_time", identity.get("start")) if isinstance(identity, Mapping) else None
            start = str(start) if isinstance(start, (str, int)) and str(start) else None
            candidate = (cli, pid, start)
            if candidate not in result:
                result.append(candidate)
        return result

    def _collapse_dsh_wrapper_candidates(
        self,
        candidates: list[tuple[str, int, str | None]],
        process: Any,
    ) -> list[tuple[str, int, str | None]]:
        """Collapse a linear parent-child ``dsh-tui``/``dsh`` wrapper chain."""

        if len(candidates) <= 1 or not all(cli in _DSH_CLIS for cli, _pid, _start in candidates):
            return candidates

        by_pid = {pid: item for item in candidates for _cli, pid, _start in [item]}
        if len(by_pid) != len(candidates):
            return candidates

        ppid_by_pid: dict[int, int] = {}
        if isinstance(process, Mapping):
            entries: list[Any] = [process]
            for key in ("active_jobs", "stopped_jobs"):
                seq = process.get(key)
                if isinstance(seq, Sequence) and not isinstance(seq, (str, bytes)):
                    entries.extend(seq)
            for entry in entries:
                if not isinstance(entry, Mapping):
                    continue
                ident = entry.get("identity")
                ident_map = ident if isinstance(ident, Mapping) else entry
                raw_pid = ident_map.get("pid", entry.get("pid"))
                raw_ppid = entry.get("ppid", ident_map.get("ppid"))
                try:
                    ep = int(raw_pid)
                    epp = int(raw_ppid)
                except (TypeError, ValueError):
                    continue
                if ep in by_pid and epp > 0:
                    ppid_by_pid[ep] = epp

        ps_exe = shutil.which("ps") or "/bin/ps"
        for pid in by_pid:
            if pid in ppid_by_pid:
                continue
            try:
                raw = self.runner((ps_exe, "-p", str(pid), "-o", "ppid="), timeout=1.0)
                parsed = int(raw.decode("ascii", errors="strict").strip().split()[0])
                if parsed > 0:
                    ppid_by_pid[pid] = parsed
            except (OSError, TypeError, ValueError, UnicodeError, IndexError):
                pass

        children_in_set: dict[int, list[int]] = {pid: [] for pid in by_pid}
        parent_in_set: dict[int, int] = {}
        for pid in by_pid:
            parent = ppid_by_pid.get(pid)
            if parent in by_pid and parent != pid:
                parent_in_set[pid] = parent
                children_in_set[parent].append(pid)

        roots = [pid for pid in by_pid if pid not in parent_in_set]
        leaves = [pid for pid in by_pid if not children_in_set[pid]]
        if (
            len(roots) != 1
            or len(leaves) != 1
            or any(len(children_in_set[pid]) > 1 for pid in by_pid)
        ):
            return candidates

        chain: list[tuple[str, int, str | None]] = []
        cursor_pid: int | None = roots[0]
        seen_pids: set[int] = set()
        while cursor_pid is not None and cursor_pid not in seen_pids:
            seen_pids.add(cursor_pid)
            chain.append(by_pid[cursor_pid])
            kids = children_in_set[cursor_pid]
            cursor_pid = kids[0] if kids else None
        if len(chain) != len(by_pid):
            return candidates

        open_owners: list[tuple[tuple[str, int, str | None], str]] = []
        for item in chain:
            _cli, cpid, _start = item
            opened, ambiguous_open = _opened_dsh_sessions(cpid, self.runner)
            if ambiguous_open:
                return candidates
            if opened:
                open_owners.append((item, opened[0][0]))
        if open_owners:
            if len({cid for _item, cid in open_owners}) > 1:
                return candidates
            return [open_owners[-1][0]]

        explicit_owners: list[tuple[tuple[str, int, str | None], str]] = []
        for item in chain:
            ccli, cpid, _start = item
            ctx = _dsh_command_context(cpid, ccli, self.runner)
            if ctx.ambiguous_id:
                return candidates
            if ctx.explicit_id is not None:
                explicit_owners.append((item, ctx.explicit_id))
        if explicit_owners:
            if len({cid for _item, cid in explicit_owners}) > 1:
                return candidates
            return [explicit_owners[-1][0]]

        return [chain[-1]]

    def probe(self, row: Mapping[str, Any], process: Any = None) -> Observation:
        """Adapt closing-backend process facts to a passive CLI observation.

        The process provider may report the shell plus active descendants.  A
        supported CLI is selected only when exactly one executable in that
        process set matches; this avoids signalling a sibling or a shared
        daemon.  The iTerm row remains the exact registry key.
        """

        session_id = row.get("session_id") if isinstance(row, Mapping) else None
        if not isinstance(session_id, str) or not session_id:
            return Observation("unknown", "session identity is unavailable", None, (), "PROCESS_IDENTITY_MISSING", "row")
        candidates = self._process_candidates(process)
        context_program = self._context_value(row, "program")
        context_cli = normalize_cli(context_program)
        context_cwd = _safe_cwd(self._context_value(row, "cwd"))
        if not candidates and context_cli is not None:
            process_map = process if isinstance(process, Mapping) else {}
            identity = process_map.get("identity") if isinstance(process_map, Mapping) else None
            identity = identity if isinstance(identity, Mapping) else process_map
            raw_pid = identity.get("pid") if isinstance(identity, Mapping) else None
            try:
                pid = int(raw_pid)
            except (TypeError, ValueError):
                pid = 0
            start = identity.get("start_time", identity.get("start")) if isinstance(identity, Mapping) else None
            start = str(start) if isinstance(start, (str, int)) and str(start) else None
            if pid > 0:
                candidates = [(context_cli, pid, start)]
        candidates = self._collapse_dsh_wrapper_candidates(candidates, process)
        if len(candidates) > 1:
            return Observation(
                "unknown",
                "multiple supported CLI processes share the target process tree",
                _process_identity(candidates[0][1], candidates[0][2]),
                (),
                "CLI_IDENTITY_AMBIGUOUS",
                "process_tree",
            )
        if not candidates:
            # The caller may still have supplied an exact binding with no
            # process-provider child record; observe() will use that binding.
            return self.observe(session_id, cli=context_cli, cwd=context_cwd)
        cli, pid, process_start = candidates[0]
        return self.observe(
            session_id,
            cli=cli,
            pid=pid,
            cwd=context_cwd,
            process_start=process_start,
        )

    def _current_identity(self, pid: int, expected_start: str) -> bool:
        current_start, state = _process_start_and_state(pid, self.runner)
        return current_start == expected_start and not (
            state and state[0].upper() in {"Z", "X"}
        )

    def exit_session(
        self,
        row: Mapping[str, Any],
        probe: Mapping[str, Any],
        force: bool = False,
    ) -> dict[str, Any]:
        """Gracefully stop exactly the CLI PID proved by ``probe``.

        The sequence is bounded ``SIGINT`` then ``SIGTERM``.  It never uses
        SIGKILL, process groups, shell commands, or a PID without a matching
        start token.  Any process identities carried by the pre-signal probe
        are checked too, so an observed child that survives or is reused
        yields an exception and the caller retains the terminal.
        """

        if not isinstance(probe, Mapping):
            raise _PreExitRefusalError("CLI identity evidence is unavailable")
        blocked_code = probe.get("blocked_code")
        if isinstance(blocked_code, str) and blocked_code in _IDENTITY_BLOCK_CODES:
            raise _PreExitRefusalError(f"CLI identity evidence is blocked: {blocked_code}")
        cli_sessions = probe.get("cli_sessions")
        if not isinstance(cli_sessions, Sequence) or isinstance(cli_sessions, (str, bytes)) or not cli_sessions:
            raise _PreExitRefusalError("CLI identity is required before exit")
        session_id = row.get("session_id") if isinstance(row, Mapping) else None
        binding = self._bindings.get(session_id) if isinstance(session_id, str) else None
        if binding is not None and binding.chat is not None:
            verified_probe_chat = any(
                isinstance(item, Mapping) and item.get("identity_status") == "verified"
                for item in cli_sessions
            )
            if not verified_probe_chat:
                # The public closing normalizer intentionally keeps only the
                # safe chat fields and may drop ``identity_status``.  Re-read
                # the current process-bound artifact rather than trusting the
                # normalized UUID or a cached registration.
                refreshed = self.observe(
                    session_id,
                    cli=binding.cli,
                    pid=binding.pid,
                    cwd=binding.cwd,
                    process_start=binding.process_start,
                )
                refreshed_verified = any(
                    chat.identity_status == "verified"
                    for chat in refreshed.cli_sessions
                )
                refreshed_ids = {
                    chat.chat_uuid for chat in refreshed.cli_sessions
                }
                probe_ids = {
                    item.get("chat_uuid")
                    for item in cli_sessions
                    if isinstance(item, Mapping) and isinstance(item.get("chat_uuid"), str)
                }
                if (
                    refreshed.blocked_code
                    or not refreshed_verified
                    or not probe_ids
                    or refreshed_ids != probe_ids
                ):
                    raise _PreExitRefusalError(
                        "registered CLI identity was not verified by current process evidence"
                    )
        identity = probe.get("identity") if isinstance(probe, Mapping) else None
        if not isinstance(identity, Mapping):
            raise _PreExitRefusalError("stable process identity is required before exit")
        try:
            pid = int(identity.get("pid"))
        except (TypeError, ValueError):
            raise _PreExitRefusalError("stable process identity is required before exit") from None
        expected_start = identity.get("start_time", identity.get("start"))
        if pid <= 0 or not isinstance(expected_start, str) or not expected_start:
            raise _PreExitRefusalError("stable process identity is required before exit")
        if pid in _self_and_ancestors(self.runner):
            raise _PreExitRefusalError("target process is an MCP process ancestor")
        if not self._current_identity(pid, expected_start):
            raise _PreExitRefusalError("target process identity changed before CLI exit")
        scope = _probe_process_scope(probe)
        if scope is None:
            raise _PreExitRefusalError("pre-signal process identity scope is unavailable")
        if not _process_scope_current(scope, self.runner):
            raise _PreExitRefusalError("a scoped CLI process identity changed before exit")
        verified_processes = [
            {"pid": scoped_pid, "start": scoped_start, "start_time": scoped_start}
            for scoped_pid, scoped_start in scope
        ]
        state = str(probe.get("state") or "unknown").casefold()
        if not force and state != "idle":
            raise _PreExitRefusalError("CLI activity is not idle")

        def exit_result() -> dict[str, Any]:
            return {
                "cli_exit_status": "exited",
                "task_interrupted": bool(force and state != "idle"),
                "verified": True,
                "verified_processes": verified_processes,
            }
        try:
            os.kill(pid, signal.SIGINT)
        except ProcessLookupError:
            if _process_scope_exit_verified(scope, self.runner):
                return exit_result()
            raise RuntimeError("CLI descendants remained after SIGINT") from None
        except (PermissionError, OSError) as exc:
            raise RuntimeError("SIGINT could not be delivered to the CLI process") from exc
        try:
            if _wait_process_scope_exit(scope, self.runner, 1.5):
                if _process_scope_exit_verified(scope, self.runner):
                    return exit_result()
                raise RuntimeError("CLI process identity changed during graceful shutdown")
            if not self._current_identity(pid, expected_start):
                if _process_scope_exit_verified(scope, self.runner):
                    return exit_result()
                if _process_exit_verified(pid, expected_start, self.runner):
                    raise RuntimeError("CLI descendant remained after SIGINT")
                raise RuntimeError("CLI process identity changed during graceful shutdown")
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                if _process_scope_exit_verified(scope, self.runner):
                    return exit_result()
                raise RuntimeError("CLI descendants remained after SIGTERM") from None
            except (PermissionError, OSError) as exc:
                raise RuntimeError("SIGTERM could not be delivered to the CLI process") from exc
            if not _wait_process_scope_exit(scope, self.runner, 1.5):
                raise RuntimeError("CLI process or descendant did not exit within the bounded graceful shutdown")
            if not _process_scope_exit_verified(scope, self.runner):
                raise RuntimeError("CLI process identity changed during graceful shutdown")
            return exit_result()
        except ExitOutcomeUnknown:
            raise
        except Exception as exc:
            # SIGINT was delivered.  Any later timeout, process-identity
            # change, or surviving descendant leaves the side effect
            # uncertain and must not be reported as not_attempted.
            raise ExitOutcomeUnknown(str(exc) or "CLI exit outcome is unknown") from exc

    def observe(
        self,
        session_id: str,
        *,
        cli: str | None = None,
        pid: int | None = None,
        cwd: str | None = None,
        process_start: str | None = None,
        recognized_cli: bool = False,
        activity: Activity | None = None,
        activity_reason: str | None = None,
    ) -> Observation:
        """Observe one current process without terminal input.

        ``session_id`` is mandatory and is the only registry key.  If caller
        supplied PID/CLI values disagree with a registered binding, the
        observation is blocked instead of trying another process.  Set
        ``recognized_cli`` when the caller has identified an agent executable
        that this adapter does not support; ordinary shell/job programs may
        leave it false and remain an ordinary observation.
        """

        binding = self._bindings.get(session_id)
        binding_identity_gap = self._binding_identity_gap(binding) if binding is not None else None
        binding_activity_gap = (
            self._registration_activity_gap(binding) if binding is not None else None
        )
        normalized_cli = normalize_cli(cli) if cli is not None else None
        if binding is not None:
            if (pid is not None and pid != binding.pid) or (
                normalized_cli is not None and normalized_cli != binding.cli
            ) or (
                binding.process_start is not None
                and process_start != binding.process_start
            ):
                return Observation(
                    "unknown",
                    "registered process binding changed or lacks its start token",
                    {"pid": binding.pid, "process_start": binding.process_start},
                    (),
                    blocked_code="PROCESS_IDENTITY_CHANGED",
                    source="registry",
                )
            cli = binding.cli
            pid = binding.pid
            cwd = cwd or binding.cwd
            process_start = process_start or binding.process_start
            supplied_chat = binding.chat
            bound_activity = binding.activity
            bound_reason = binding.activity_reason
        else:
            supplied_chat = None
            bound_activity = "unknown"
            bound_reason = "recognized CLI has no registered process binding"
        if normalized_cli is None:
            normalized_cli = normalize_cli(cli)
        if normalized_cli not in SUPPORTED_CLIS:
            # A missing CLI program is a normal shell/job observation.  The
            # closing backend may add process identity separately.  If the
            # caller has positively identified an agent executable that this
            # adapter does not support, keep it blocked instead of silently
            # treating it as an ordinary shell.
            if pid is not None and not _pid_alive(pid):
                return Observation("exited", "bound process is no longer alive", _process_identity(pid, process_start), ())
            if recognized_cli:
                return Observation(
                    "unknown",
                    "an identified coding CLI is outside the supported adapter set",
                    _process_identity(pid, process_start),
                    (),
                    blocked_code="CLI_UNSUPPORTED",
                    source="unsupported_cli",
                )
            return Observation(
                "unknown",
                "no supported coding CLI was identified",
                _process_identity(pid, process_start),
                (),
                source="unrecognized",
            )
        if pid is None or type(pid) is not int or pid <= 0:
            return Observation(
                "unknown",
                "recognized CLI has no current process id",
                None,
                (),
                blocked_code="PROCESS_IDENTITY_MISSING",
                source="cli_context",
            )
        activity_gap = binding_activity_gap
        if activity is not None and activity not in {
            "idle",
            "busy",
            "waiting",
            "unknown",
            "exited",
        }:
            raise ValueError("invalid activity state")
        selected_activity = activity if activity is not None else bound_activity
        selected_reason = activity_reason or bound_reason
        if activity is not None and activity != "unknown":
            # A direct state argument is a claim, not a live lifecycle
            # observation.  Keep it out of the effective state until a prompt
            # reader or CLI hook supplies evidence.
            selected_activity = "unknown"
            selected_reason = "caller activity claim has no live prompt/event evidence"
            activity_gap = (
                "ACTIVITY_EVIDENCE_UNVERIFIED",
                "observe() was given an activity claim without a live evidence source",
            )
        registered_chat = supplied_chat

        def finish(observation: Observation) -> Observation:
            """Attach registration/activity gaps without hiding stronger ones."""

            blocked = observation.blocked_code
            gap = observation.evidence_gap
            if binding_identity_gap is not None and blocked is None:
                blocked, reason = binding_identity_gap
                gap = gap or reason
            observed_verified_chat = any(
                chat.identity_status == "verified" for chat in observation.cli_sessions
            )
            if (
                supplied_chat is not None
                and supplied_chat.identity_status != "verified"
                and not observed_verified_chat
            ):
                if blocked is None:
                    blocked = "CLI_IDENTITY_UNVERIFIED"
                gap = gap or "registered UUID has not been matched to current process metadata"
            if activity_gap is not None:
                if blocked is None:
                    blocked = activity_gap[0]
                gap = gap or activity_gap[1]
            activity_reason_value = (
                activity_gap[1] if activity_gap is not None else observation.activity_gap
            )
            activity_source_value = (
                "caller_claim"
                if activity_gap is not None
                else observation.activity_source
            )
            if activity_source_value is None and observation.state != "exited":
                activity_source_value = "unavailable"
                if activity_reason_value is None and observation.state == "unknown":
                    activity_reason_value = (
                        "CLI provider exposes no current task lifecycle evidence"
                    )
            if (
                blocked == observation.blocked_code
                and gap == observation.evidence_gap
                and activity_reason_value == observation.activity_gap
                and activity_source_value == observation.activity_source
            ):
                return observation
            return replace(
                observation,
                blocked_code=blocked,
                evidence_gap=gap,
                activity_source=activity_source_value,
                activity_gap=activity_reason_value,
            )
        passive_chat, passive_error = _passive_process_chat(
            cli=normalized_cli,
            pid=pid,
            cwd=cwd,
            runner=self.runner,
            home=self.home,
        )
        if supplied_chat is not None:
            if passive_error == "CLI_IDENTITY_AMBIGUOUS" or (
                passive_chat is not None
                and passive_chat.chat_uuid != supplied_chat.chat_uuid
            ):
                return finish(_require_process_start(
                    _with_process_identity(
                        Observation(
                            selected_activity,
                            "current process metadata conflicts with the registered chat UUID",
                            _process_identity(pid, process_start),
                            (supplied_chat,),
                            blocked_code="CLI_IDENTITY_AMBIGUOUS",
                            source="process_metadata",
                            evidence_gap="current process metadata disagrees with the registered UUID",
                        ),
                        pid,
                        process_start,
                    ),
                    process_start,
                ))
            if passive_chat is not None and passive_chat.chat_uuid == supplied_chat.chat_uuid:
                # Replace a caller registration with the stronger current
                # process-opened proof.  This also handles a chat switch back
                # to the registered UUID without retaining startup-only
                # provenance.
                supplied_chat = passive_chat
                registered_chat = passive_chat
                # Do not cache this as a verified binding.  File-open/log
                # evidence is a point-in-time observation; a later session
                # switch in the same PID must not inherit the old UUID.
        elif passive_chat is not None:
            supplied_chat = passive_chat
        if normalized_cli in {"agy", "claude", "codex", "dsh", "dsh-tui", "grok", "kiro"} and passive_error is not None:
            if passive_error == "CLI_IDENTITY_AMBIGUOUS":
                passive_reason = "multiple process-bound chat UUIDs were observed"
                passive_gap = "multiple process-bound chat UUIDs were observed"
                passive_source = "process_metadata"
            elif passive_error == "CLI_IDENTITY_MISSING":
                passive_reason = f"{normalized_cli} has no single recoverable foreground chat session"
                passive_gap = f"{normalized_cli} exposes no process-bound foreground chat-id API"
                passive_source = f"{normalized_cli}_pid"
            else:
                passive_reason = "argv identifies only the CLI startup session; current session evidence is unavailable"
                passive_gap = "startup UUID lacks a current process-opened session artifact"
                passive_source = "process_metadata"
            return finish(_require_process_start(
                _with_process_identity(
                    Observation(
                        selected_activity,
                        passive_reason,
                        _process_identity(pid, process_start),
                        (supplied_chat,) if (supplied_chat is not None and passive_error != "CLI_IDENTITY_MISSING") else (),
                        blocked_code=passive_error,
                        source=passive_source,
                        evidence_gap=passive_gap,
                    ),
                    pid,
                    process_start,
                ),
                process_start,
            ))
        if normalized_cli == "cursor":
            current = _cursor_observation(
                pid=pid,
                cwd=cwd,
                home=self.home,
                runner=self.runner,
                supplied_chat=registered_chat,
                expected_chat_uuid=passive_chat.chat_uuid if passive_chat is not None else None,
                activity=selected_activity,
                activity_reason=selected_reason,
            )
            if current.cli_sessions:
                return finish(_require_process_start(
                    _with_process_identity(current, pid, process_start), process_start
                ))
            if (
                passive_chat is not None
                and passive_error == "CLI_IDENTITY_STARTUP_ONLY"
                and current.state != "exited"
                and current.blocked_code in {None, "CLI_IDENTITY_MISSING"}
            ):
                current = Observation(
                    selected_activity,
                    "argv identifies only the Cursor startup session; current log evidence is unavailable",
                    _process_identity(pid, process_start),
                    (passive_chat,),
                    blocked_code=passive_error,
                    source="process_argv_startup",
                    evidence_gap="startup UUID lacks a current Cursor log artifact",
                )
            elif passive_error is not None and current.blocked_code is None:
                current = replace(
                    current,
                    blocked_code=passive_error,
                    evidence_gap="current Cursor log evidence is unavailable",
                )
            return finish(_require_process_start(
                _with_process_identity(current, pid, process_start), process_start
            ))
        if normalized_cli == "kiro":
            return finish(_require_process_start(
                _with_process_identity(
                    _kiro_observation(
                        pid=pid,
                        cwd=cwd,
                        runner=self.runner,
                        supplied_chat=supplied_chat,
                        activity=selected_activity,
                        activity_reason=selected_reason,
                    ),
                    pid,
                    process_start,
                ),
                process_start,
            ))
        identity = _process_identity(pid, process_start)
        if not _pid_alive(pid):
            return finish(Observation("exited", "the bound CLI process is no longer alive", identity, (), source="pid"))
        if supplied_chat is None:
            return finish(Observation(
                selected_activity,
                selected_reason or f"{normalized_cli} has no passive foreground chat-id API",
                identity,
                (),
                blocked_code="CLI_IDENTITY_MISSING",
                source=f"{normalized_cli}_pid",
                evidence_gap=f"{normalized_cli} exposes no process-bound foreground chat-id API",
            ))
        return finish(_require_process_start(
            Observation(
                selected_activity,
                selected_reason,
                identity,
                (supplied_chat,),
                source=supplied_chat.identity_source,
            ),
            process_start,
        ))


__all__ = [
    "Activity",
    "ChatEvidence",
    "CliRecoveryAdapter",
    "ExitOutcomeUnknown",
    "IdentityStatus",
    "Observation",
    "ProcessBinding",
    "SUPPORTED_CLIS",
    "normalize_cli",
]
