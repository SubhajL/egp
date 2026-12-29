"""Native regressions for pipe ownership, exit observation, and group cleanup."""

from __future__ import annotations

from contextlib import suppress
from dataclasses import replace
import errno
import importlib
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import pytest


def test_eof_before_wait4_status_is_not_worker_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = importlib.import_module("egp_document_classifier.artifact_validation")
    eof_marker = tmp_path / "eof-observed"
    marker = tmp_path / "finished"
    owned_output: list[int] = []
    original_popen = subprocess.Popen
    original_read = os.read

    def observe_popen(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
        process = original_popen(*args, **kwargs)
        assert process.stdout is not None
        owned_output.append(process.stdout.fileno())
        return process

    def observe_eof(fd: int, size: int) -> bytes:
        data = original_read(fd, size)
        if not data and fd in owned_output:
            eof_marker.touch()
        return data

    monkeypatch.setattr(subprocess, "Popen", observe_popen)
    monkeypatch.setattr(os, "read", observe_eof)
    program = """
import os
from pathlib import Path
import sys
import time

assert sys.stdin.buffer.read() == b"input"
os.write(1, b"ok")
os.close(1)
while not Path(sys.argv[1]).exists():
    time.sleep(0.005)
Path(sys.argv[2]).touch()
"""
    result = module._run_bounded_worker(
        [sys.executable, "-c", program, str(eof_marker), str(marker)],
        b"input",
        module.DEFAULT_POLICY,
    )
    assert result == b"ok"
    assert eof_marker.exists() and marker.exists()


@pytest.mark.parametrize(
    ("program", "reason"),
    [
        ("import sys; sys.stdin.buffer.read(); print('ok', end='')", None),
        ("raise SystemExit(7)", "worker_failure"),
        ("import os,time; os.close(1); time.sleep(30)", "timeout"),
    ],
)
def test_pipe_wrapper_ownership_is_closed_on_every_return(
    monkeypatch: pytest.MonkeyPatch, program: str, reason: str | None
) -> None:
    module = importlib.import_module("egp_document_classifier.artifact_validation")
    original = subprocess.Popen
    owned: list[subprocess.Popen[bytes]] = []

    def capture(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
        process = original(*args, **kwargs)
        owned.append(process)
        return process

    monkeypatch.setattr(subprocess, "Popen", capture)
    policy = replace(
        module.DEFAULT_POLICY, wall_seconds=0.50 if reason == "timeout" else 3.0
    )
    try:
        if reason is None:
            assert (
                module._run_bounded_worker(
                    [sys.executable, "-c", program], b"input", policy
                )
                == b"ok"
            )
        else:
            with pytest.raises(module.ArtifactValidationError) as caught:
                module._run_bounded_worker([sys.executable, "-c", program], b"", policy)
            assert caught.value.reason == reason
        assert len(owned) == 1
        process = owned[0]
        assert process.stdin is not None and process.stdout is not None
        assert process.stdin.closed and process.stdout.closed
        assert process.returncode is not None
    finally:
        for process in owned:
            # The historical candidate closes the numeric fd. Avoid double
            # closing if the wrapper has retained that stale fd identity.
            for stream in (process.stdin, process.stdout):
                if stream is not None and not stream.closed:
                    with suppress(OSError):
                        os.fstat(stream.fileno())
                        stream.close()


def test_supervisor_kills_same_group_before_reap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = importlib.import_module("egp_document_classifier.artifact_validation")
    marker = tmp_path / "descendant"
    program = """
import os
from pathlib import Path
import sys
import time

assert not sys.stdin.buffer.read()
child = os.fork()
if child == 0:
    Path(sys.argv[1]).write_text(str(os.getpid()))
    time.sleep(30)
    os._exit(0)
while not Path(sys.argv[1]).exists():
    time.sleep(0.005)
os.write(1, b"ok")
os._exit(0)
"""
    launch = subprocess.Popen
    wait4 = os.wait4
    killpg = os.killpg
    leader = None
    events: list[str] = []

    def capture(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
        nonlocal leader
        process = launch(*args, **kwargs)
        leader = process.pid
        return process

    def observe_reap(pid: int, options: int) -> tuple[int, int, object]:
        assert pid == leader and options & os.WNOHANG
        observed = wait4(pid, options)
        if observed[0] == pid:
            events.append("reap")
        return observed

    def observe_signal(pgid: int, signum: int) -> None:
        assert pgid == leader and pgid != os.getpgrp()
        assert signum == signal.SIGKILL
        events.append("signal")
        killpg(pgid, signum)

    monkeypatch.setattr(subprocess, "Popen", capture)
    monkeypatch.setattr(os, "wait4", observe_reap)
    monkeypatch.setattr(os, "killpg", observe_signal)
    try:
        output = module._run_bounded_worker(
            [sys.executable, "-c", program, str(marker)],
            b"",
            replace(module.DEFAULT_POLICY, wall_seconds=2.0),
        )
        assert output == b"ok"
        assert events == ["signal", "reap"]
        assert marker.exists()
        pid = int(marker.read_text())
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            if sys.platform.startswith("linux"):
                try:
                    stat = Path(f"/proc/{pid}/stat").read_bytes()
                except FileNotFoundError:
                    return
                state = stat.rsplit(b")", 1)[1].split()[0]
                if state in (b"Z", b"X"):
                    return
            else:
                status = subprocess.run(
                    ["/bin/ps", "-o", "stat=", "-p", str(pid)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if status.returncode != 0 or status.stdout.lstrip().startswith("Z"):
                    return
            time.sleep(0.01)
        pytest.fail("owned descendant is still running")
    finally:
        if marker.exists() and leader is not None:
            pid = int(marker.read_text())
            with suppress(ProcessLookupError):
                if os.getpgid(pid) == leader:
                    os.kill(pid, signal.SIGKILL)


@pytest.mark.parametrize("size", [4096, 4097])
def test_worker_stdout_exact_bound_requires_eof(size: int) -> None:
    module = importlib.import_module("egp_document_classifier.artifact_validation")
    command = [sys.executable, "-c", f"import os; os.write(1, b'x' * {size})"]

    if size == 4096:
        assert (
            module._run_bounded_worker(command, b"", module.DEFAULT_POLICY)
            == b"x" * size
        )
    else:
        with pytest.raises(module.ArtifactValidationError) as caught:
            module._run_bounded_worker(command, b"", module.DEFAULT_POLICY)
        assert caught.value.reason == "worker_protocol"


def test_incomplete_input_cannot_authorize_success() -> None:
    module = importlib.import_module("egp_document_classifier.artifact_validation")
    command = [
        sys.executable,
        "-c",
        """import os; os.close(0); os.write(1, b'{"ok":true,"format":"pdf"}')""",
    ]

    with pytest.raises(module.ArtifactValidationError) as caught:
        module._run_bounded_worker(command, b"x" * (1024 * 1024), module.DEFAULT_POLICY)
    assert caught.value.reason == "worker_failure"


def test_early_rejection_retains_reason_without_complete_input() -> None:
    module = importlib.import_module("egp_document_classifier.artifact_validation")
    command = [
        sys.executable,
        "-c",
        """import os; os.close(0); os.write(1, b'{"ok":false,"reason":"resource_unavailable"}')""",
    ]
    reply = module._run_bounded_worker(
        command, b"x" * (1024 * 1024), module.DEFAULT_POLICY
    )
    assert module._decode_worker_result(reply) == (False, "resource_unavailable")


def test_success_waits_for_same_group_exit_after_stdout_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    module = importlib.import_module("egp_document_classifier.artifact_validation")
    marker = tmp_path / "owned-descendant"
    program = """
import os
from pathlib import Path
import sys
import time

assert not sys.stdin.buffer.read()
descendant = os.fork()
if descendant == 0:
    os.close(1)
    Path(sys.argv[1]).write_text(str(os.getpid()))
    time.sleep(30)
    os._exit(0)
while not Path(sys.argv[1]).exists():
    time.sleep(0.005)
os.write(1,b"ok")
os._exit(0)
"""
    signal_group = os.killpg
    isolated_group = None
    timers: list[threading.Timer] = []
    delivered = threading.Event()

    def delayed_group_signal(pgid: int, signum: int) -> None:
        nonlocal isolated_group
        assert pgid != os.getpgrp() and signum == signal.SIGKILL
        if isolated_group is not None:
            assert pgid == isolated_group
            return
        isolated_group = pgid

        def deliver() -> None:
            with suppress(ProcessLookupError):
                signal_group(pgid, signum)
            delivered.set()

        timer = threading.Timer(0.18, deliver)
        timers.append(timer)
        timer.start()

    monkeypatch.setattr(os, "killpg", delayed_group_signal)
    try:
        result = module._run_bounded_worker(
            [sys.executable, "-c", program, str(marker)], b"", module.DEFAULT_POLICY
        )
        assert result == b"ok"
        assert marker.exists()
        assert delivered.is_set(), (
            "success preceded even delivery of the termination signal"
        )
    finally:
        for timer in timers:
            timer.join(timeout=1)
        if marker.exists() and isolated_group is not None:
            pid = int(marker.read_text())
            with suppress(ProcessLookupError):
                if os.getpgid(pid) == isolated_group:
                    os.kill(pid, signal.SIGKILL)


def test_cancellation_during_cleanup_preserves_child_and_slot_ownership(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = importlib.import_module("egp_document_classifier.artifact_validation")
    original_wait4 = os.wait4
    pids: list[int] = []

    def interrupt_first_reap(pid: int, options: int) -> tuple[int, int, object]:
        if not pids:
            pids.append(pid)
            raise KeyboardInterrupt()
        return original_wait4(pid, options)

    monkeypatch.setattr(os, "wait4", interrupt_first_reap)
    with pytest.raises(KeyboardInterrupt):
        module._run_bounded_worker(
            [sys.executable, "-c", "import time; time.sleep(5)"],
            b"",
            replace(module.DEFAULT_POLICY, wall_seconds=0.5),
        )
    assert len(pids) == 1
    acquired = 0
    probes = [module._ReaperTicket() for _ in range(4)]
    deadline = time.monotonic() + 1.25
    try:
        while time.monotonic() < deadline and acquired < 4:
            if module._WORKER_SLOTS.reserve(probes[acquired]):
                acquired += 1
            else:
                time.sleep(0.01)
        assert acquired == 4, "interrupted cleanup leaked a supervisor slot"
        with pytest.raises(ProcessLookupError):
            os.kill(pids[0], 0)
    finally:
        for ticket in probes[:acquired]:
            module._WORKER_SLOTS.release(ticket)


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin native process census")
def test_group_census_cannot_authorize_success_after_wall_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = importlib.import_module("egp_document_classifier.artifact_validation")
    original_census = module._owned_group_stopped
    census_completed = False

    def late_clear(pid: int, deadline: float) -> bool:
        nonlocal census_completed
        result = original_census(pid, deadline)
        if result:
            time.sleep(max(0.0, deadline - time.monotonic()) + 0.025)
            census_completed = True
        return result

    monkeypatch.setattr(module, "_owned_group_stopped", late_clear)
    with pytest.raises(module.ArtifactValidationError) as caught:
        module._run_bounded_worker(
            [sys.executable, "-c", "print('ok',end='')"],
            b"",
            replace(module.DEFAULT_POLICY, wall_seconds=0.5),
        )
    assert census_completed
    assert caught.value.reason == "timeout"


def test_cancellation_before_group_signal_still_reaps_owned_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = importlib.import_module("egp_document_classifier.artifact_validation")
    original_signal = os.killpg
    original_popen = subprocess.Popen
    attempted: list[int] = []
    owned: list[subprocess.Popen[bytes]] = []

    def remember_child(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
        process = original_popen(*args, **kwargs)
        owned.append(process)
        return process

    def interrupt_first_group_signal(group: int, sig: int) -> None:
        attempted.append(group)
        if len(attempted) == 1:
            raise KeyboardInterrupt()
        original_signal(group, sig)

    monkeypatch.setattr(os, "killpg", interrupt_first_group_signal)
    monkeypatch.setattr(subprocess, "Popen", remember_child)
    try:
        with pytest.raises(KeyboardInterrupt):
            module._run_bounded_worker(
                [sys.executable, "-c", "import time; time.sleep(5)"],
                b"",
                replace(module.DEFAULT_POLICY, wall_seconds=0.5),
            )
        assert len(attempted) == 2 and attempted[0] == attempted[1]
        (process,) = owned
        assert process.stdin is not None and process.stdin.closed
        assert process.stdout is not None and process.stdout.closed
        with pytest.raises(ProcessLookupError):
            os.kill(attempted[0], 0)
    finally:
        if attempted and len(attempted) == 1:
            with suppress(ProcessLookupError):
                os.kill(attempted[0], signal.SIGKILL)


def test_released_group_identity_prevents_signal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = importlib.import_module("egp_document_classifier.artifact_validation")
    original_observe = module._child_exited_unreaped
    externally_reaped: list[int] = []
    signals: list[int] = []

    def interrupted_ownership(pid: int) -> bool:
        terminal = original_observe(pid)
        if terminal and not externally_reaped:
            reaped, _status, _usage = os.wait4(pid, os.WNOHANG)
            assert reaped == pid
            externally_reaped.append(pid)
        return terminal

    monkeypatch.setattr(module, "_child_exited_unreaped", interrupted_ownership)
    monkeypatch.setattr(os, "killpg", lambda group, _sig: signals.append(group))
    with pytest.raises(module.ArtifactValidationError) as caught:
        module._run_bounded_worker(
            [sys.executable, "-c", "print('ok',end='')"], b"", module.DEFAULT_POLICY
        )
    assert caught.value.reason == "resource_unavailable"
    assert len(externally_reaped) == 1
    assert signals == []


def test_group_access_denial_stays_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = importlib.import_module("egp_document_classifier.artifact_validation")

    def deny_group_signal(_group: int, _sig: int) -> None:
        raise PermissionError(errno.EACCES, "fixture signal denial")

    monkeypatch.setattr(os, "killpg", deny_group_signal)
    with pytest.raises(module.ArtifactValidationError) as caught:
        module._run_bounded_worker(
            [sys.executable, "-c", "print('ok',end='')"], b"", module.DEFAULT_POLICY
        )
    assert caught.value.reason == "resource_unavailable"


def test_definitive_result_does_not_wait_for_deferred_reaper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = importlib.import_module("egp_document_classifier.artifact_validation")
    monkeypatch.setattr(
        module._DeferredReaper,
        "wait",
        lambda _self, _ticket, _timeout: False,
        raising=False,
    )
    assert (
        module._run_bounded_worker(
            [sys.executable, "-c", "print('ok',end='')"], b"", module.DEFAULT_POLICY
        )
        == b"ok"
    )


def test_forked_host_reinitializes_admission_and_reaper() -> None:
    program = """
import os
from egp_document_classifier.artifact_validation import validate_artifact

assert validate_artifact(b'parent fixture', file_name='note.txt').format == 'txt'
child = os.fork()
if child == 0:
    try:
        result = validate_artifact(b'child fixture', file_name='note.txt')
    except Exception:
        os._exit(1)
    os._exit(0 if result.format == 'txt' else 2)
waited, status = os.waitpid(child, 0)
assert waited == child and os.waitstatus_to_exitcode(status) == 0
"""
    subprocess.run([sys.executable, "-I", "-B", "-c", program], timeout=10, check=True)


def test_unresolved_reap_is_bounded_and_holds_slot_until_exit_accounted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = importlib.import_module("egp_document_classifier.artifact_validation")
    original_popen = subprocess.Popen
    original_wait4 = os.wait4
    owned: list[subprocess.Popen[bytes]] = []
    proceed_with_reap = False
    slots = 0
    probes = [module._ReaperTicket() for _ in range(4)]

    def remember_child(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
        process = original_popen(*args, **kwargs)
        owned.append(process)
        return process

    def defer_owned_reap(pid: int, options: int) -> tuple[int, int, object]:
        if not proceed_with_reap and any(child.pid == pid for child in owned):
            assert options & os.WNOHANG
            return 0, 0, None
        return original_wait4(pid, options)

    monkeypatch.setattr(subprocess, "Popen", remember_child)
    monkeypatch.setattr(os, "wait4", defer_owned_reap)
    try:
        admission_deadline = time.monotonic() + 1.25
        while slots < 3 and time.monotonic() < admission_deadline:
            if module._WORKER_SLOTS.reserve(probes[slots]):
                slots += 1
            else:
                time.sleep(0.01)
        assert slots == 3

        started = time.monotonic()
        with pytest.raises(module.ArtifactValidationError) as caught:
            module._run_bounded_worker(
                [sys.executable, "-c", "import time; time.sleep(5)"],
                b"",
                replace(module.DEFAULT_POLICY, wall_seconds=0.5),
            )
        assert caught.value.reason == "resource_unavailable"
        assert time.monotonic() - started < 2.5
        assert len(owned) == 1 and owned[0].returncode is None
        with pytest.raises(module.ArtifactValidationError) as no_slot:
            module._run_bounded_worker(
                [sys.executable, "-c", "print('ok',end='')"], b"", module.DEFAULT_POLICY
            )
        assert no_slot.value.reason == "resource_unavailable"
        assert len(owned) == 1

        proceed_with_reap = True
        return_deadline = time.monotonic() + 1.25
        while time.monotonic() < return_deadline:
            if module._WORKER_SLOTS.reserve(probes[slots]):
                slots += 1
                break
            time.sleep(0.01)
        assert slots == 4
        assert owned[0].returncode == -signal.SIGKILL
    finally:
        proceed_with_reap = True
        for ticket in probes[:slots]:
            module._WORKER_SLOTS.release(ticket)
