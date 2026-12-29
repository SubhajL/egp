"""Bounded, actual-byte validation for document artifacts.

The public validator deliberately keeps parsing in a short-lived worker.  The
parent owns identity and resource supervision; the worker owns format parsing.
"""

from __future__ import annotations

import _thread
from collections import deque
import ctypes
from dataclasses import asdict, dataclass, field
import errno
import json
import math
import os
import selectors
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Final, Sequence


SUPPORTED_FORMATS: Final[frozenset[str]] = frozenset(
    {"pdf", "zip", "docx", "xlsx", "pptx", "txt"}
)

FORMAT_REASONS: Final[frozenset[str]] = frozenset(
    {
        "empty",
        "input_too_large",
        "invalid_input",
        "error_payload",
        "malformed_pdf",
        "empty_pdf",
        "encrypted_pdf",
        "pdf_page_limit",
        "malformed_zip",
        "empty_archive",
        "encrypted_archive",
        "unsupported_compression",
        "crc_mismatch",
        "entry_limit",
        "member_limit",
        "expansion_limit",
        "compression_ratio",
        "invalid_office_package",
        "invalid_xml",
        "invalid_text",
        "empty_text",
        "extension_mismatch",
        "unsupported_format",
        "unsupported_legacy_format",
    }
)

INFRASTRUCTURE_REASONS: Final[frozenset[str]] = frozenset(
    {
        "dependency_missing",
        "resource_limit",
        "resource_unavailable",
        "timeout",
        "worker_protocol",
        "worker_failure",
        "validation_failed",
    }
)

ALLOWED_REASONS: Final[frozenset[str]] = FORMAT_REASONS | INFRASTRUCTURE_REASONS

_MAX_WORKER_OUTPUT: Final[int] = 4096
_MAX_BASENAME_BYTES: Final[int] = 255
_POLL_SECONDS: Final[float] = 0.01
_CLEANUP_SECONDS: Final[float] = 0.5


@dataclass(frozen=True, slots=True)
class ArtifactValidationPolicy:
    """Resource and structural limits for one artifact validation."""

    max_input_bytes: int = 32 * 1024 * 1024
    max_entries: int = 1024
    max_member_bytes: int = 32 * 1024 * 1024
    max_expanded_bytes: int = 128 * 1024 * 1024
    max_compression_ratio: float = 200.0
    wall_seconds: float = 5.0
    cpu_seconds: int = 3
    max_memory_bytes: int = 384 * 1024 * 1024
    max_pdf_pages: int = 2000

    def __post_init__(self) -> None:
        integer_fields = (
            self.max_input_bytes,
            self.max_entries,
            self.max_member_bytes,
            self.max_expanded_bytes,
            self.cpu_seconds,
            self.max_memory_bytes,
            self.max_pdf_pages,
        )
        if any(type(value) is not int or value <= 0 for value in integer_fields):
            raise ValueError("invalid_policy")

        finite_fields = (self.max_compression_ratio, self.wall_seconds)
        if any(
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(float(value))
            or float(value) <= 0
            for value in finite_fields
        ):
            raise ValueError("invalid_policy")


@dataclass(frozen=True, slots=True)
class ValidatedArtifact:
    """The identity and format established from the original artifact bytes."""

    sha256: str
    size_bytes: int
    format: str


class ArtifactValidationError(ValueError):
    """A bounded validation or worker failure."""

    def __init__(self, reason: object) -> None:
        normalized = (
            reason
            if isinstance(reason, str) and reason in ALLOWED_REASONS
            else "validation_failed"
        )
        self.reason = normalized
        super().__init__(normalized)


DEFAULT_POLICY = ArtifactValidationPolicy()


def validate_artifact(
    file_bytes: bytes,
    *,
    file_name: str,
    policy: ArtifactValidationPolicy = DEFAULT_POLICY,
) -> ValidatedArtifact:
    """Validate an artifact in a bounded worker and return its actual identity.

    The host must give this validator exclusive wait ownership of the child it
    creates. Other waiters must not collect that child, including wait-all calls.
    """

    _validate_policy(policy)
    safe_name = _safe_basename(file_name)
    if type(file_bytes) is not bytes:
        raise ArtifactValidationError("invalid_input")
    if not file_bytes:
        raise ArtifactValidationError("empty")
    if len(file_bytes) > policy.max_input_bytes:
        raise ArtifactValidationError("input_too_large")

    command = [
        sys.executable,
        "-I",
        "-B",
        "-m",
        "egp_document_classifier._artifact_validation_worker",
        "--file-name",
        safe_name,
        "--policy",
        json.dumps(
            asdict(policy), separators=(",", ":"), allow_nan=False, sort_keys=True
        ),
    ]
    worker_output = _run_bounded_worker(command, file_bytes, policy)
    result = _decode_worker_result(worker_output)
    if result[0] is False:
        raise ArtifactValidationError(result[1])

    import hashlib

    return ValidatedArtifact(
        sha256=hashlib.sha256(file_bytes).hexdigest(),
        size_bytes=len(file_bytes),
        format=result[1],
    )


def _validate_policy(policy: object) -> None:
    if not isinstance(policy, ArtifactValidationPolicy):
        raise ValueError("invalid_policy")
    try:
        policy.__post_init__()
    except (TypeError, ValueError, OverflowError):
        raise ValueError("invalid_policy") from None


def _safe_basename(file_name: object) -> str:
    if not isinstance(file_name, str) or not file_name or "\x00" in file_name:
        raise ArtifactValidationError("invalid_input")
    basename = file_name.replace("\\", "/").rsplit("/", 1)[-1]
    if not basename or basename in {".", ".."}:
        raise ArtifactValidationError("invalid_input")
    try:
        basename_bytes = basename.encode("utf-8")
    except UnicodeEncodeError:
        raise ArtifactValidationError("invalid_input") from None
    if len(basename_bytes) > _MAX_BASENAME_BYTES:
        raise ArtifactValidationError("invalid_input")
    if any(ord(character) < 32 or ord(character) == 127 for character in basename):
        raise ArtifactValidationError("invalid_input")
    return basename


def _decode_worker_result(payload: bytes) -> tuple[bool, str]:
    if type(payload) is not bytes or len(payload) > _MAX_WORKER_OUTPUT:
        raise ArtifactValidationError("worker_protocol")
    try:
        decoded = payload.decode("utf-8")
        value = json.loads(decoded, object_pairs_hook=_reject_duplicate_keys)
    except (
        UnicodeDecodeError,
        json.JSONDecodeError,
        ValueError,
        TypeError,
        RecursionError,
    ):
        raise ArtifactValidationError("worker_protocol") from None

    if not isinstance(value, dict) or set(value) not in (
        {"ok", "format"},
        {"ok", "reason"},
    ):
        raise ArtifactValidationError("worker_protocol")
    if type(value.get("ok")) is not bool:
        raise ArtifactValidationError("worker_protocol")
    if value["ok"] is True:
        format_name = value.get("format")
        if type(format_name) is not str or format_name not in SUPPORTED_FORMATS:
            raise ArtifactValidationError("worker_protocol")
        return True, format_name

    reason = value.get("reason")
    if type(reason) is not str or reason not in ALLOWED_REASONS:
        raise ArtifactValidationError("worker_protocol")
    return False, reason


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate worker field")
        result[key] = value
    return result


class _DarwinSiginfo(ctypes.Structure):
    # Darwin's 64-bit siginfo_t from sys/signal.h.
    _fields_ = [
        ("signo", ctypes.c_int),
        ("error", ctypes.c_int),
        ("code", ctypes.c_int),
        ("pid", ctypes.c_int),
        ("uid", ctypes.c_uint),
        ("status", ctypes.c_int),
        ("address", ctypes.c_void_p),
        ("value", ctypes.c_void_p),
        ("band", ctypes.c_long),
        ("reserved", ctypes.c_ulong * 7),
    ]


def _child_exited_unreaped(pid: int) -> bool:
    """Observe the direct child without consuming its status or releasing its PID."""

    if sys.platform.startswith("linux"):
        status = os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
        if status is None:
            return False
        if status.si_pid != pid:
            raise OSError("unexpected child status")
        return True

    if sys.platform == "darwin":
        if (
            ctypes.sizeof(ctypes.c_void_p) != 8
            or ctypes.sizeof(_DarwinSiginfo) != 104
            or _DarwinSiginfo.pid.offset != 12
        ):
            raise OSError("unsupported waitid ABI")
        try:
            libc = ctypes.CDLL(None, use_errno=True)
            waitid = libc.waitid
            waitid.argtypes = [
                ctypes.c_int,
                ctypes.c_uint,
                ctypes.POINTER(_DarwinSiginfo),
                ctypes.c_int,
            ]
            waitid.restype = ctypes.c_int
            info = _DarwinSiginfo()
            result = waitid(1, pid, ctypes.byref(info), 0x04 | os.WNOHANG | 0x20)
        except (AttributeError, TypeError) as error:
            raise OSError("waitid unavailable") from error
        if result != 0:
            error_number = ctypes.get_errno()
            raise OSError(error_number, "waitid failed")
        if info.pid not in (0, pid):
            raise OSError("unexpected child status")
        return info.pid == pid

    raise OSError("child observation unavailable")


def _darwin_terminal_leader_is_only_group_member(pid: int) -> bool:
    """Prove the still-waitable terminal child is alone in its process group."""

    if (
        sys.platform != "darwin"
        or ctypes.sizeof(ctypes.c_void_p) != 8
        or ctypes.sizeof(ctypes.c_int) != 4
    ):
        return False
    try:
        if not _child_exited_unreaped(pid):
            return False
        libproc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
        list_group = libproc.proc_listpgrppids
        list_group.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
        list_group.restype = ctypes.c_int
        capacity = 256
        members = (ctypes.c_int * capacity)()
        ctypes.set_errno(0)
        count = list_group(pid, members, ctypes.sizeof(members))
        error_number = ctypes.get_errno()
        if error_number != 0 or count != 1 or count >= capacity or members[0] != pid:
            return False
        return _child_exited_unreaped(pid)
    except (AttributeError, OSError, TypeError, ValueError):
        return False


def _owned_group_stopped(pid: int, deadline: float) -> bool:
    """Prove the original group has no live tasks while its child is waitable."""

    if sys.platform == "darwin":
        return _darwin_terminal_leader_is_only_group_member(pid)
    if not sys.platform.startswith("linux") or not _child_exited_unreaped(pid):
        raise OSError("group observation unavailable")

    # All traversal and reads, including the second identity check, share one
    # budget. An inaccessible or changing task view is never an absence proof.
    observations = 0
    bytes_read = 0
    terminal_states = (b"Z", b"X", b"x")
    states = {b"R", b"S", b"D", b"Z", b"T", b"t", b"X", b"x", b"K", b"W", b"P", b"I"}

    def check_budget() -> None:
        if time.monotonic() >= deadline:
            raise TimeoutError("group observation deadline")

    def count() -> None:
        nonlocal observations
        check_budget()
        observations += 1
        if observations > 65536:
            raise OSError("group observation incomplete")

    def read_stat(path: str, expected_id: int) -> tuple[bytes, int, int, int, int]:
        nonlocal bytes_read
        count()
        with open(path, "rb") as status_file:
            data = status_file.read(65537)
        bytes_read += len(data)
        if bytes_read > 64 * 1024 * 1024:
            raise OSError("group observation incomplete")
        opening = data.find(b"(")
        closing = data.rfind(b")")
        if (
            len(data) > 65536
            or not data.endswith(b"\n")
            or opening < 1
            or closing <= opening
            or data[:opening].strip() != str(expected_id).encode("ascii")
        ):
            raise OSError("invalid process group observation")
        fields = data[closing + 1 :].split()
        if (
            len(fields) < 50
            or fields[0] not in states
            or any(not fields[index].isdigit() for index in (2, 3, 17, 19))
        ):
            raise OSError("invalid process group observation")
        group, session, threads, started = (
            int(fields[index]) for index in (2, 3, 17, 19)
        )
        if threads <= 0:
            raise OSError("invalid process group observation")
        return fields[0], group, session, threads, started

    def task_ids(process_pid: int) -> set[int]:
        result: set[int] = set()
        with os.scandir(f"/proc/{process_pid}/task") as tasks:
            for entry in tasks:
                count()
                if not entry.name.isdecimal() or int(entry.name) <= 0:
                    raise OSError("invalid task observation")
                result.add(int(entry.name))
        if not result or process_pid not in result:
            raise OSError("task observation incomplete")
        return result

    def tasks_terminal(
        process_pid: int, leader: tuple[bytes, int, int, int, int]
    ) -> bool:
        ids = task_ids(process_pid)
        if len(ids) != leader[3]:
            raise OSError("task observation incomplete")
        observed: dict[int, tuple[bytes, int, int, int, int]] = {}
        for tid in ids:
            task = read_stat(f"/proc/{process_pid}/task/{tid}/stat", tid)
            if task[1:4] != leader[1:4] or (
                tid == process_pid and task[4] != leader[4]
            ):
                raise OSError("task identity changed")
            if task[0] not in terminal_states:
                return False
            observed[tid] = task
        if read_stat(f"/proc/{process_pid}/stat", process_pid) != leader:
            raise OSError("process identity changed")
        if task_ids(process_pid) != ids:
            raise OSError("task observation changed")
        for tid, previous in observed.items():
            if read_stat(f"/proc/{process_pid}/task/{tid}/stat", tid) != previous:
                raise OSError("task identity changed")
        if read_stat(f"/proc/{process_pid}/stat", process_pid) != leader:
            raise OSError("process identity changed")
        return True

    anchor = read_stat(f"/proc/{pid}/stat", pid)
    if anchor[0] not in terminal_states or anchor[1:3] != (pid, pid):
        raise OSError("owned leader observation unavailable")
    leader_seen = False
    with os.scandir("/proc") as processes:
        for entry in processes:
            count()
            if not entry.name.isdecimal():
                continue
            process_pid = int(entry.name)
            try:
                process = read_stat(f"/proc/{process_pid}/stat", process_pid)
            except (FileNotFoundError, ProcessLookupError):
                if process_pid == pid:
                    raise OSError("owned leader observation unavailable") from None
                continue
            if process_pid == pid:
                if process != anchor:
                    raise OSError("owned leader observation changed")
                leader_seen = True
            if process[1] != pid:
                continue
            if process[2] != pid:
                raise OSError("owned session observation unavailable")
            if process[0] not in terminal_states:
                return False
            if not tasks_terminal(process_pid, process):
                return False

    check_budget()
    if (
        not leader_seen
        or read_stat(f"/proc/{pid}/stat", pid) != anchor
        or not _child_exited_unreaped(pid)
    ):
        raise OSError("owned leader observation unavailable")
    check_budget()
    return True


@dataclass(eq=False, slots=True)
class _ReaperTicket:
    """One admission slot and, when unresolved, its owned child."""

    process: subprocess.Popen[bytes] | None = None
    completed: bool = False


class _WorkerSlots:
    """Track admitted invocations by identity so release is idempotent."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._admitted: set[_ReaperTicket] = set()

    def reserve(self, ticket: _ReaperTicket) -> bool:
        with self._lock:
            if ticket in self._admitted or len(self._admitted) >= 4:
                return False
            self._admitted.add(ticket)
            return True

    def release(self, ticket: _ReaperTicket) -> None:
        with self._lock:
            self._admitted.discard(ticket)


_WORKER_SLOTS = _WorkerSlots()
_REAPER_LOCK = threading.Lock()
_REAPER: _DeferredReaper | None = None
_LAUNCHER_LOCK = threading.Lock()
_LAUNCHER: _WorkerLauncher | None = None


class _Actor:
    """An inert, durable record with bounded native-start contenders."""

    def __init__(self) -> None:
        self._startup_condition = threading.Condition()
        self._startup_attempts = 0
        self._elected = False

    def _enter(self) -> None:
        with self._startup_condition:
            if self._elected:
                return
            self._elected = True
            self._startup_condition.notify_all()
        self._run()

    def _run(self) -> None:
        raise NotImplementedError


def _start_actor(actor: _Actor) -> None:
    with actor._startup_condition:
        if actor._elected or actor._startup_attempts >= 2:
            return
        # A cancellation between this increment and native return is uncertain:
        # keep this record and count the attempt even if no entrant appears yet.
        actor._startup_attempts += 1
    _thread.start_new_thread(actor._enter, ())


def _await_actor(actor: _Actor, deadline: float) -> None:
    while True:
        with actor._startup_condition:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ArtifactValidationError("timeout")
            if actor._elected:
                return
            actor._startup_condition.wait(min(_POLL_SECONDS, remaining))
            if actor._elected:
                continue
        _start_actor(actor)


class _DeferredReaper(_Actor):
    """Observe committed child objects without closing pipes or signalling."""

    def __init__(self) -> None:
        super().__init__()
        self._condition = threading.Condition()
        self._pending: list[_ReaperTicket] = []

    def submit(self, ticket: _ReaperTicket) -> None:
        with self._condition:
            if not ticket.completed:
                if ticket not in self._pending:
                    self._pending.append(ticket)
                self._condition.notify()

    def _run(self) -> None:
        while True:
            with self._condition:
                while not self._pending:
                    self._condition.wait()
                pending = list(self._pending)
            for ticket in pending:
                process = ticket.process
                if process is None:
                    continue
                try:
                    if not _child_exited_unreaped(process.pid):
                        continue
                    if not _owned_group_stopped(
                        process.pid, time.monotonic() + _CLEANUP_SECONDS
                    ):
                        continue
                    waited_pid, status, _usage = os.wait4(process.pid, os.WNOHANG)
                except ChildProcessError:
                    # Ownership is gone. Never signal or reuse this identity.
                    process.returncode = 255
                except (OSError, ValueError):
                    continue
                else:
                    if waited_pid != process.pid:
                        continue
                    process.returncode = os.waitstatus_to_exitcode(status)
                _WORKER_SLOTS.release(ticket)
                with self._condition:
                    ticket.completed = True
                    self._pending.remove(ticket)
            with self._condition:
                if self._pending:
                    self._condition.wait(_POLL_SECONDS)


@dataclass(eq=False, slots=True)
class _LaunchRequest:
    command: tuple[str, ...]
    wall_deadline: float
    launcher: _WorkerLauncher
    reaper: _DeferredReaper
    ticket: _ReaperTicket = field(default_factory=_ReaperTicket)
    phase: str = "NEW"
    failure: str | None = None
    cleanup_deadline: float | None = None

    @property
    def condition(self) -> threading.Condition:
        return self.launcher._condition


def _dispose_abandoned(request: _LaunchRequest) -> None:
    """Close and signal an unclaimed child before any observer transfer."""

    process = request.ticket.process
    if process is None:
        return
    if request.cleanup_deadline is None:
        request.cleanup_deadline = time.monotonic() + _CLEANUP_SECONDS
    deadline = request.cleanup_deadline
    for stream in (process.stdin, process.stdout):
        if stream is not None and not stream.closed:
            try:
                stream.close()
            except (OSError, ValueError):
                pass

    lost_status = False
    if process.pid != os.getpgrp():
        try:
            _child_exited_unreaped(process.pid)
        except ChildProcessError:
            process.returncode = 255
            lost_status = True
        except OSError:
            pass
        else:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except OSError:
                pass

    while not lost_status and time.monotonic() < deadline:
        try:
            terminal = _child_exited_unreaped(process.pid)
            if terminal and _owned_group_stopped(process.pid, deadline):
                # A census may complete late; only the observer may wait then.
                if time.monotonic() >= deadline:
                    break
                waited, status, _usage = os.wait4(process.pid, os.WNOHANG)
                if waited == process.pid:
                    process.returncode = os.waitstatus_to_exitcode(status)
                    lost_status = True
                    break
                if waited != 0:
                    raise OSError("unexpected child status")
        except ChildProcessError:
            process.returncode = 255
            lost_status = True
            break
        except (OSError, ValueError):
            pass
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(0.005, remaining))
    if lost_status:
        _WORKER_SLOTS.release(request.ticket)
        request.ticket.completed = True
    else:
        request.reaper.submit(request.ticket)


class _WorkerLauncher(_Actor):
    """Serialize constructors while retaining each unclaimed child identity."""

    def __init__(self) -> None:
        super().__init__()
        self._condition = threading.Condition()
        self._queue: deque[_LaunchRequest] = deque()
        self._active: _LaunchRequest | None = None

    def submit(self, request: _LaunchRequest) -> None:
        with self._condition:
            request.phase = "QUEUED"
            self._queue.append(request)
            self._condition.notify_all()

    def _run(self) -> None:
        while True:
            with self._condition:
                while not self._queue:
                    self._condition.wait()
                request = self._queue.popleft()
                if request.phase != "QUEUED":
                    continue
                if time.monotonic() >= request.wall_deadline:
                    request.failure = "timeout"
                    _WORKER_SLOTS.release(request.ticket)
                    request.phase = "DONE"
                    self._condition.notify_all()
                    continue
                request.phase = "STARTING"
                self._active = request
            try:
                process = subprocess.Popen(
                    list(request.command),
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                    close_fds=True,
                    bufsize=0,
                )
            except (OSError, ValueError):
                # Ordinary Popen failed-exec handling owns its own cleanup.
                with self._condition:
                    request.failure = "worker_failure"
                    _WORKER_SLOTS.release(request.ticket)
                    request.phase = "DONE"
                    self._active = None
                    self._condition.notify_all()
                continue
            except BaseException:
                # An unsupported constructor failure may have made an unknown
                # child. Keep its admission and stop this launcher permanently.
                with self._condition:
                    request.failure = "resource_unavailable"
                    request.phase = "UNCERTAIN"
                    self._condition.notify_all()
                return

            with self._condition:
                request.ticket.process = process
                if request.phase == "STARTING":
                    request.phase = "PUBLISHED"
                self._condition.notify_all()
                while request.phase == "PUBLISHED":
                    remaining = request.wall_deadline - time.monotonic()
                    if remaining <= 0:
                        request.phase = "ABANDONED"
                        break
                    self._condition.wait(min(_POLL_SECONDS, remaining))
                # The caller can reach DONE (even after observer transfer)
                # before the launcher wakes. Only abandonment leaves us ownership.
                if request.phase != "ABANDONED":
                    self._active = None
                    continue
            _dispose_abandoned(request)
            with self._condition:
                request.phase = "DONE"
                self._active = None
                self._condition.notify_all()


def _get_deferred_reaper() -> _DeferredReaper:
    global _REAPER
    with _REAPER_LOCK:
        if _REAPER is None:
            _REAPER = _DeferredReaper()
        reaper = _REAPER
    _start_actor(reaper)
    return reaper


def _get_worker_launcher(deadline: float) -> _WorkerLauncher:
    global _LAUNCHER
    with _LAUNCHER_LOCK:
        if _LAUNCHER is None:
            _LAUNCHER = _WorkerLauncher()
        launcher = _LAUNCHER
    _start_actor(launcher)
    _await_actor(launcher, deadline)
    return launcher


def _claim_or_abandon(request: _LaunchRequest) -> subprocess.Popen[bytes]:
    with request.condition:
        while True:
            if request.phase in ("DONE", "UNCERTAIN"):
                raise ArtifactValidationError(request.failure or "timeout")
            remaining = request.wall_deadline - time.monotonic()
            if remaining <= 0:
                raise ArtifactValidationError("timeout")
            if request.phase == "PUBLISHED":
                process = request.ticket.process
                if process is None:
                    raise ArtifactValidationError("resource_unavailable")
                request.phase = "CLAIMED"
                request.condition.notify_all()
                return process
            request.condition.wait(remaining)


def _recover_launch(request: _LaunchRequest) -> subprocess.Popen[bytes] | None:
    """Resolve cancellation at any point, including after claim commits."""

    with request.condition:
        if request.phase == "CLAIMED":
            return request.ticket.process
        if request.phase in ("NEW", "QUEUED"):
            try:
                request.launcher._queue.remove(request)
            except ValueError:
                pass
            _WORKER_SLOTS.release(request.ticket)
            request.phase = "DONE"
        elif request.phase in ("STARTING", "PUBLISHED"):
            request.phase = "ABANDONED"
        request.condition.notify_all()
        return None


def _reset_supervision_after_fork() -> None:
    """Give a forked host independent actor, lock and admission state."""

    global _WORKER_SLOTS, _REAPER_LOCK, _REAPER, _LAUNCHER_LOCK, _LAUNCHER
    _WORKER_SLOTS = _WorkerSlots()
    _REAPER_LOCK = threading.Lock()
    _REAPER = None
    _LAUNCHER_LOCK = threading.Lock()
    _LAUNCHER = None


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_supervision_after_fork)


def _run_bounded_worker(
    command: Sequence[str], input_bytes: bytes, policy: ArtifactValidationPolicy
) -> bytes:
    """Run one child with owned pipes, a wall deadline, and a single reaper."""

    _validate_policy(policy)
    if type(input_bytes) is not bytes:
        raise ArtifactValidationError("invalid_input")
    started = time.monotonic()
    wall_deadline = started + policy.wall_seconds
    try:
        if signal.getsignal(signal.SIGCHLD) != signal.SIG_DFL:
            raise OSError("incompatible child reaper")
        reaper = _get_deferred_reaper()
        _await_actor(reaper, wall_deadline)
        launcher = _get_worker_launcher(wall_deadline)
    except (OSError, RuntimeError):
        raise ArtifactValidationError("resource_unavailable") from None
    request = _LaunchRequest(tuple(command), wall_deadline, launcher, reaper)
    ticket = request.ticket

    process: subprocess.Popen[bytes] | None = None
    selector: selectors.BaseSelector | None = None
    reaped = False
    lost_status = False
    group_signal_attempted = False
    cleanup_failed = False
    wall_census_late = False
    transferred = False
    input_offset = 0
    positive_memory_sample = False
    memory_startup_deadline = 0.0
    missing_rss_deadline: float | None = None
    output = bytearray()
    status: int | None = None
    usage: Any = None
    failure: BaseException | None = None
    result: bytes | None = None

    def close_pipe(name: str) -> None:
        nonlocal cleanup_failed
        if process is None:
            return
        stream = getattr(process, name)
        if stream is None or stream.closed:
            return
        if selector is not None:
            try:
                selector.unregister(stream.fileno())
            except KeyError:
                pass
            except (OSError, ValueError):
                cleanup_failed = True
        try:
            stream.close()
        except OSError:
            cleanup_failed = True

    def signal_group() -> None:
        nonlocal group_signal_attempted, cleanup_failed, lost_status
        if process is None or reaped or lost_status or group_signal_attempted:
            return
        if process.pid == os.getpgrp():
            cleanup_failed = True
            return
        try:
            _child_exited_unreaped(process.pid)
        except ChildProcessError:
            lost_status = True
            process.returncode = 255
            return
        except OSError:
            cleanup_failed = True
            return
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            group_signal_attempted = True
        except PermissionError as error:
            group_signal_attempted = True
            if error.errno != errno.EPERM or not (
                _darwin_terminal_leader_is_only_group_member(process.pid)
            ):
                cleanup_failed = True
        except OSError:
            group_signal_attempted = True
            cleanup_failed = True
        else:
            group_signal_attempted = True

    def reap_once() -> bool:
        nonlocal reaped, lost_status, status, usage
        if process is None or reaped or lost_status:
            return reaped
        try:
            waited_pid, status_value, usage_value = os.wait4(process.pid, os.WNOHANG)
        except ChildProcessError:
            lost_status = True
            process.returncode = 255
            return False
        if waited_pid == 0:
            return False
        if waited_pid != process.pid:
            raise OSError("unexpected child status")
        status = status_value
        usage = usage_value
        process.returncode = os.waitstatus_to_exitcode(status_value)
        reaped = True
        return True

    try:
        if time.monotonic() >= wall_deadline:
            raise ArtifactValidationError("timeout")
        if not _WORKER_SLOTS.reserve(ticket):
            raise ArtifactValidationError("resource_unavailable")
        launcher.submit(request)
        process = _claim_or_abandon(request)
        memory_startup_deadline = time.monotonic() + 0.1

        if process.stdin is None or process.stdout is None:
            raise ArtifactValidationError("resource_unavailable")
        try:
            selector = selectors.DefaultSelector()
            os.set_blocking(process.stdin.fileno(), False)
            os.set_blocking(process.stdout.fileno(), False)
            selector.register(process.stdout, selectors.EVENT_READ, "stdout")
            if input_bytes:
                selector.register(process.stdin, selectors.EVENT_WRITE, "stdin")
            else:
                close_pipe("stdin")
        except (OSError, ValueError):
            raise ArtifactValidationError("resource_unavailable") from None

        while True:
            remaining = policy.wall_seconds - (time.monotonic() - started)
            if remaining <= 0:
                raise ArtifactValidationError("timeout")

            try:
                exited = _child_exited_unreaped(process.pid)
            except ChildProcessError:
                lost_status = True
                process.returncode = 255
                raise ArtifactValidationError("resource_unavailable") from None
            except OSError:
                raise ArtifactValidationError("resource_unavailable") from None

            if exited:
                signal_group()
                if cleanup_failed or lost_status:
                    raise ArtifactValidationError("resource_unavailable")
                close_pipe("stdin")
                if process.stdout.closed:
                    try:
                        group_stopped = _owned_group_stopped(
                            process.pid, started + policy.wall_seconds
                        )
                    except TimeoutError:
                        raise ArtifactValidationError("timeout") from None
                    except OSError:
                        raise ArtifactValidationError("resource_unavailable") from None
                    if time.monotonic() >= started + policy.wall_seconds:
                        wall_census_late = group_stopped
                        raise ArtifactValidationError("timeout")
                    if not group_stopped:
                        census_remaining = (
                            started + policy.wall_seconds - time.monotonic()
                        )
                        time.sleep(min(_POLL_SECONDS, max(0.0, census_remaining)))
                        continue
                    if reap_once():
                        if time.monotonic() >= started + policy.wall_seconds:
                            raise ArtifactValidationError("timeout")
                        break
                    if lost_status:
                        raise ArtifactValidationError("resource_unavailable")
            else:
                try:
                    memory_bytes = _process_memory_bytes(process.pid)
                    if not sys.platform.startswith("linux") and memory_bytes <= 0:
                        raise OSError("memory observation unavailable")
                except _TransientMissingRss:
                    if not sys.platform.startswith("linux"):
                        raise ArtifactValidationError("resource_unavailable") from None
                    memory_bytes = None
                except (OSError, ValueError, RuntimeError):
                    try:
                        if _child_exited_unreaped(process.pid):
                            continue
                    except ChildProcessError:
                        lost_status = True
                        process.returncode = 255
                    except OSError:
                        pass
                    raise ArtifactValidationError("resource_unavailable") from None

                if sys.platform.startswith("linux") and (
                    memory_bytes is None or memory_bytes == 0
                ):
                    now = time.monotonic()
                    wall_remaining = policy.wall_seconds - (now - started)
                    if wall_remaining <= 0:
                        raise ArtifactValidationError("timeout")
                    if positive_memory_sample:
                        if missing_rss_deadline is None:
                            missing_rss_deadline = now + 0.1
                        gap_remaining = missing_rss_deadline - now
                    else:
                        gap_remaining = memory_startup_deadline - now
                    if gap_remaining <= 0:
                        raise ArtifactValidationError("resource_unavailable")
                    time.sleep(min(_POLL_SECONDS, wall_remaining, gap_remaining))
                    continue
                if memory_bytes < 0:
                    raise ArtifactValidationError("resource_unavailable")
                positive_memory_sample = True
                missing_rss_deadline = None
                if memory_bytes > policy.max_memory_bytes:
                    raise ArtifactValidationError("resource_limit")

            if cleanup_failed:
                raise ArtifactValidationError("resource_unavailable")
            try:
                if selector.get_map():
                    events = selector.select(min(_POLL_SECONDS, remaining))
                else:
                    time.sleep(min(_POLL_SECONDS, remaining))
                    events = []
            except (OSError, ValueError):
                raise ArtifactValidationError("resource_unavailable") from None

            for key, mask in events:
                if key.data == "stdin" and mask & selectors.EVENT_WRITE:
                    try:
                        written = os.write(
                            process.stdin.fileno(),
                            memoryview(input_bytes)[
                                input_offset : input_offset + 65536
                            ],
                        )
                    except BlockingIOError:
                        continue
                    except BrokenPipeError:
                        close_pipe("stdin")
                    except OSError:
                        raise ArtifactValidationError("worker_failure") from None
                    else:
                        input_offset += written
                        if input_offset == len(input_bytes):
                            close_pipe("stdin")
                elif key.data == "stdout" and mask & selectors.EVENT_READ:
                    try:
                        chunk = os.read(
                            process.stdout.fileno(),
                            _MAX_WORKER_OUTPUT - len(output) + 1,
                        )
                    except BlockingIOError:
                        continue
                    except OSError:
                        raise ArtifactValidationError("worker_failure") from None
                    if not chunk:
                        close_pipe("stdout")
                    else:
                        output.extend(chunk)
                        if len(output) > _MAX_WORKER_OUTPUT:
                            raise ArtifactValidationError("worker_protocol")

        if status is None or usage is None or process.returncode is None:
            raise ArtifactValidationError("resource_unavailable")
        try:
            peak_rss = int(usage.ru_maxrss)
            user_cpu = float(usage.ru_utime)
            system_cpu = float(usage.ru_stime)
        except (AttributeError, TypeError, ValueError, OverflowError):
            raise ArtifactValidationError("resource_unavailable") from None
        valid_peak = peak_rss > 0
        cpu_seconds = user_cpu + system_cpu
        valid_cpu = (
            math.isfinite(user_cpu)
            and user_cpu >= 0
            and math.isfinite(system_cpu)
            and system_cpu >= 0
            and math.isfinite(cpu_seconds)
        )
        peak_bytes = peak_rss * (1024 if sys.platform.startswith("linux") else 1)
        if (valid_peak and peak_bytes > policy.max_memory_bytes) or (
            valid_cpu and cpu_seconds > policy.cpu_seconds
        ):
            raise ArtifactValidationError("resource_limit")
        if process.returncode in (75, -signal.SIGXCPU, -signal.SIGKILL):
            raise ArtifactValidationError("resource_limit")
        if process.returncode != 0:
            raise ArtifactValidationError("worker_failure")
        if not valid_peak or not valid_cpu:
            raise ArtifactValidationError("resource_unavailable")
        result = bytes(output)
        if input_offset != len(input_bytes):
            try:
                valid, _reason = _decode_worker_result(result)
            except ArtifactValidationError:
                raise ArtifactValidationError("worker_failure") from None
            if valid:
                raise ArtifactValidationError("worker_failure")
    except BaseException as error:
        failure = error
    finally:

        def record_cleanup_error(error: BaseException) -> None:
            nonlocal failure, cleanup_failed
            if not isinstance(error, Exception):
                if failure is None or isinstance(failure, Exception):
                    failure = error
            else:
                cleanup_failed = True

        while True:
            try:
                process = _recover_launch(request)
                break
            except BaseException as error:
                record_cleanup_error(error)
                if isinstance(error, Exception):
                    raise

        cleanup_deadline: float | None = None
        cleanup_census_late = False

        def dispose() -> None:
            nonlocal cleanup_deadline, cleanup_failed, cleanup_census_late, lost_status
            if process is None:
                return
            if cleanup_deadline is None:
                cleanup_deadline = time.monotonic() + _CLEANUP_SECONDS
            close_pipe("stdin")
            close_pipe("stdout")
            if selector is not None:
                try:
                    selector.close()
                except OSError:
                    cleanup_failed = True

            if reaped or lost_status:
                return
            if not group_signal_attempted and time.monotonic() < cleanup_deadline:
                signal_group()

            while (
                not reaped and not lost_status and time.monotonic() < cleanup_deadline
            ):
                try:
                    terminal = _child_exited_unreaped(process.pid)
                    if terminal and _owned_group_stopped(process.pid, cleanup_deadline):
                        # Never initiate a foreground wait after a late census.
                        if time.monotonic() >= cleanup_deadline:
                            cleanup_census_late = True
                            break
                        if reap_once():
                            break
                except ChildProcessError:
                    lost_status = True
                    process.returncode = 255
                except OSError:
                    cleanup_failed = True
                time.sleep(0.005)
            if not reaped and not lost_status:
                # A late positive success census already established timeout.
                # Preserve it when only the follow-up census ran out of time;
                # the exact child remains admitted with the observer.
                if not (wall_census_late and cleanup_census_late):
                    cleanup_failed = True

        try:
            while True:
                try:
                    dispose()
                    break
                except BaseException as error:
                    record_cleanup_error(error)
                    if isinstance(error, Exception):
                        break
        finally:
            while not transferred:
                try:
                    if process is not None:
                        if not reaped and not lost_status:
                            reaper.submit(ticket)
                        else:
                            _WORKER_SLOTS.release(ticket)
                        with request.condition:
                            request.phase = "DONE"
                            request.condition.notify_all()
                    transferred = True
                except BaseException as error:
                    record_cleanup_error(error)
                    if isinstance(error, Exception):
                        raise

    if cleanup_failed or lost_status:
        if failure is None or isinstance(failure, Exception):
            raise ArtifactValidationError("resource_unavailable")
    if failure is not None:
        if isinstance(failure, MemoryError):
            raise ArtifactValidationError("resource_limit") from None
        if isinstance(
            failure, (ArtifactValidationError, KeyboardInterrupt, SystemExit)
        ):
            raise failure
        if not isinstance(failure, Exception):
            raise failure
        raise ArtifactValidationError("resource_unavailable") from None
    if result is None:
        raise ArtifactValidationError("resource_unavailable")
    return result


class _TransientMissingRss(OSError):
    """A valid owned Linux status currently lacks resident-memory accounting."""


def _process_memory_bytes(pid: int) -> int:
    """Return resident memory for one process without spawning an observer."""

    if sys.platform.startswith("linux"):
        with open(f"/proc/{pid}/status", "rb") as status_file:
            contents = status_file.read(64 * 1024 + 1)
        if len(contents) > 64 * 1024 or not contents.endswith(b"\n"):
            raise OSError("invalid process status")

        status_pid: int | None = None
        state_seen = False
        resident_bytes: int | None = None
        for line in contents.splitlines():
            key, separator, value = line.partition(b":")
            if not separator:
                raise OSError("invalid process status")
            if key == b"Pid":
                fields = value.split()
                if (
                    status_pid is not None
                    or len(fields) != 1
                    or not fields[0].isdigit()
                ):
                    raise OSError("invalid process status")
                status_pid = int(fields[0])
            elif key == b"State":
                fields = value.split(maxsplit=1)
                if (
                    state_seen
                    or not fields
                    or fields[0]
                    not in {
                        b"R",
                        b"S",
                        b"D",
                        b"Z",
                        b"T",
                        b"t",
                        b"X",
                        b"x",
                        b"K",
                        b"W",
                        b"P",
                        b"I",
                    }
                    or (
                        len(fields) == 2
                        and not (
                            fields[1].startswith(b"(") and fields[1].endswith(b")")
                        )
                    )
                ):
                    raise OSError("invalid process status")
                state_seen = True
            elif key == b"VmRSS":
                fields = value.split()
                if (
                    resident_bytes is not None
                    or len(fields) != 2
                    or not fields[0].isdigit()
                    or fields[1] != b"kB"
                ):
                    raise OSError("invalid process status")
                resident_bytes = int(fields[0]) * 1024

        if status_pid != pid or not state_seen:
            raise OSError("invalid process status")
        if resident_bytes is None:
            raise _TransientMissingRss("resident memory temporarily absent")
        return resident_bytes

    if sys.platform == "darwin":
        return _darwin_process_memory_bytes(pid)
    raise OSError("memory observer unavailable")


class _DarwinRusageInfoV0(ctypes.Structure):
    _fields_ = [
        ("ri_uuid", ctypes.c_ubyte * 16),
        ("ri_values", ctypes.c_uint64 * 10),
    ]


def _darwin_process_memory_bytes(pid: int) -> int:
    if ctypes.sizeof(_DarwinRusageInfoV0) != 96:
        raise OSError("libproc ABI unavailable")
    try:
        libproc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
        proc_pid_rusage = libproc.proc_pid_rusage
        proc_pid_rusage.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
        proc_pid_rusage.restype = ctypes.c_int
        usage = _DarwinRusageInfoV0()
        result = proc_pid_rusage(pid, 0, ctypes.byref(usage))
    except (AttributeError, OSError, TypeError):
        raise OSError("libproc observer unavailable") from None
    if result != 0:
        raise OSError("libproc observer unavailable")
    resident_size = int(usage.ri_values[6])
    physical_footprint = int(usage.ri_values[7])
    return max(resident_size, physical_footprint)
