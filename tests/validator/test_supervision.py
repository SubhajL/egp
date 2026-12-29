"""C1-V1 real process/pipe/resource acceptance; no thread-only timeout or ps."""

from __future__ import annotations

from dataclasses import asdict, replace
import importlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from types import ModuleType

import pytest

from artifact_fixtures import valid_pdf


def validator() -> ModuleType:
    name = "egp_document_classifier.artifact_validation"
    assert importlib.util.find_spec(name) is not None, (
        "required validator is absent at baseline"
    )
    return importlib.import_module(name)


def command(program: str) -> list[str]:
    return [sys.executable, "-B", "-c", program]


def test_real_platform_observer_reads_own_process_without_ps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = validator()

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("memory observation must not launch a command")

    monkeypatch.setattr(subprocess, "Popen", forbidden)
    assert module._process_memory_bytes(os.getpid()) > 0


def test_real_wait4_records_fast_memory_peak() -> None:
    """Platform precondition: a short peak must remain measurable after exit."""
    process = subprocess.Popen(command("data=bytearray(96*1024*1024); del data"))
    try:
        pid, status, usage = os.wait4(process.pid, 0)
        process.returncode = os.waitstatus_to_exitcode(status)
        peak = usage.ru_maxrss * (1024 if sys.platform.startswith("linux") else 1)
        assert pid == process.pid and process.returncode == 0
        assert peak > 64 * 1024 * 1024
    finally:
        if process.returncode is None:
            process.kill()
            process.wait(timeout=1)


def test_bounded_pipe_transport_works_above_pipe_capacity() -> None:
    module = validator()
    data = b"x" * (1024 * 1024)
    result = module._run_bounded_worker(
        command(
            "import sys; data=sys.stdin.buffer.read(); sys.stdout.buffer.write(str(len(data)).encode())"
        ),
        data,
        module.DEFAULT_POLICY,
    )
    assert result == str(len(data)).encode()


@pytest.mark.parametrize(
    "program", ["import time; time.sleep(30)", "import time; time.sleep(30); input()"]
)
def test_wall_deadline_covers_blocked_input_pipe(program: str) -> None:
    module = validator()
    started = time.monotonic()
    with pytest.raises(module.ArtifactValidationError) as caught:
        module._run_bounded_worker(
            command(program),
            b"x" * (1024 * 1024),
            replace(module.DEFAULT_POLICY, wall_seconds=0.2),
        )
    assert caught.value.reason == "timeout"
    assert time.monotonic() - started < 2


def test_child_is_reaped_after_timeout(tmp_path: Path) -> None:
    module = validator()
    marker = tmp_path / "pid"
    program = f"import os,time; from pathlib import Path; Path({str(marker)!r}).write_text(str(os.getpid())); time.sleep(30)"
    with pytest.raises(module.ArtifactValidationError) as caught:
        module._run_bounded_worker(
            command(program), b"", replace(module.DEFAULT_POLICY, wall_seconds=0.5)
        )
    assert caught.value.reason == "timeout"
    assert marker.exists()
    with pytest.raises(ProcessLookupError):
        os.kill(int(marker.read_text()), 0)


def test_oversized_worker_output_is_not_accumulated() -> None:
    module = validator()
    with pytest.raises(module.ArtifactValidationError) as caught:
        module._run_bounded_worker(
            command(
                "import sys; sys.stdout.buffer.write(b'x'*100_000); sys.stdout.buffer.flush()"
            ),
            b"",
            module.DEFAULT_POLICY,
        )
    assert caught.value.reason == "worker_protocol"


def test_nonzero_worker_exit_cannot_return_success() -> None:
    module = validator()
    with pytest.raises(module.ArtifactValidationError) as caught:
        module._run_bounded_worker(
            command("import sys; print('{}'); sys.exit(7)"), b"", module.DEFAULT_POLICY
        )
    assert caught.value.reason == "worker_failure"


def test_missing_worker_executable_is_bounded_failure() -> None:
    module = validator()
    with pytest.raises(module.ArtifactValidationError) as caught:
        module._run_bounded_worker(
            ["/nonexistent/egp-validator"], b"", module.DEFAULT_POLICY
        )
    assert caught.value.reason == "worker_failure"


def test_observer_failure_cannot_silently_disable_memory_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = validator()

    def unavailable(pid: int) -> int:
        raise OSError("synthetic monitor failure")

    monkeypatch.setattr(module, "_process_memory_bytes", unavailable)
    with pytest.raises(module.ArtifactValidationError) as caught:
        module._run_bounded_worker(
            command("import time; time.sleep(30)"), b"", module.DEFAULT_POLICY
        )
    assert caught.value.reason == "resource_unavailable"
    assert "synthetic" not in str(caught.value)


def test_short_lived_memory_peak_is_rejected_even_if_polling_misses_it() -> None:
    module = validator()
    with pytest.raises(module.ArtifactValidationError) as caught:
        module._run_bounded_worker(
            command("data=bytearray(96*1024*1024); del data; print('{}')"),
            b"",
            replace(module.DEFAULT_POLICY, max_memory_bytes=64 * 1024 * 1024),
        )
    assert caught.value.reason == "resource_limit"


def test_cpu_limit_is_actually_installed_and_enforced() -> None:
    module = validator()
    policy = replace(module.DEFAULT_POLICY, cpu_seconds=1, wall_seconds=5)
    config = json.dumps(asdict(policy))
    program = f"import json; from egp_document_classifier._artifact_validation_worker import _install_resource_limits; _install_resource_limits(json.loads({config!r})); exec('while True: pass')"
    with pytest.raises(module.ArtifactValidationError) as caught:
        module._run_bounded_worker(command(program), b"", policy)
    assert caught.value.reason == "resource_limit"


def test_actual_validator_uses_no_temporary_directory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = validator()
    import tempfile

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("validator must use bounded pipes, not filesystem scratch")

    monkeypatch.setattr(tempfile, "TemporaryDirectory", forbidden)
    assert module.validate_artifact(valid_pdf(), file_name="ok.pdf").format == "pdf"


def test_cancellation_kills_and_reaps_owned_child(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    module = validator()
    marker = tmp_path / "cancel-pid"
    original = module._process_memory_bytes

    def cancel(pid: int) -> int:
        if marker.exists():
            raise KeyboardInterrupt
        return original(pid)

    monkeypatch.setattr(module, "_process_memory_bytes", cancel)
    program = f"import os,time; from pathlib import Path; Path({str(marker)!r}).write_text(str(os.getpid())); time.sleep(30)"
    with pytest.raises(KeyboardInterrupt):
        module._run_bounded_worker(command(program), b"", module.DEFAULT_POLICY)
    with pytest.raises(ProcessLookupError):
        os.kill(int(marker.read_text()), 0)


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="Linux /proc startup accounting"
)
def test_linux_initial_zero_rss_gets_bounded_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = validator()
    real_observation = module._process_memory_bytes
    seen_initial_zero = 0

    def observe(pid: int) -> int:
        nonlocal seen_initial_zero
        if seen_initial_zero < 2:
            seen_initial_zero += 1
            return 0
        return real_observation(pid)

    monkeypatch.setattr(module, "_process_memory_bytes", observe)
    result = module._run_bounded_worker(
        command(
            "import sys; assert sys.stdin.buffer.read() == b'data'; print('ok', end='')"
        ),
        b"data",
        module.DEFAULT_POLICY,
    )
    assert result == b"ok"
    assert seen_initial_zero == 2


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="Linux /proc startup accounting"
)
def test_persistent_zero_rss_still_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = validator()
    monkeypatch.setattr(module, "_process_memory_bytes", lambda pid: 0)

    started = time.monotonic()
    with pytest.raises(module.ArtifactValidationError) as caught:
        module._run_bounded_worker(
            command("import sys,time; sys.stdin.buffer.read(); time.sleep(10)"),
            b"data",
            replace(module.DEFAULT_POLICY, wall_seconds=2),
        )
    assert caught.value.reason == "resource_unavailable"
    assert time.monotonic() - started < 1.5


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="Linux /proc exit accounting"
)
def test_linux_missing_rss_allows_definitive_exit_accounting(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import builtins
    from io import BytesIO

    module = validator()
    ready = tmp_path / "ready"
    observed_missing = False
    read_file = builtins.open

    def read_status(path: object, *args: object, **kwargs: object):
        nonlocal observed_missing
        name = str(path)
        if name.startswith("/proc/") and name.endswith("/status") and ready.exists():
            pid = name.split("/")[2]
            observed_missing = True
            return BytesIO(f"Name:\tpython\nState:\tS\nPid:\t{pid}\n".encode("ascii"))
        return read_file(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", read_status)
    program = (
        "from pathlib import Path; import time; "
        f"Path({str(ready)!r}).touch(); "
        "print('ok', end='', flush=True); time.sleep(0.03)"
    )
    assert (
        module._run_bounded_worker(command(program), b"", module.DEFAULT_POLICY)
        == b"ok"
    )
    assert observed_missing


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="Linux /proc exit accounting"
)
def test_linux_persistent_missing_rss_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import builtins
    from io import BytesIO

    module = validator()
    read_file = builtins.open

    def read_status(path: object, *args: object, **kwargs: object):
        name = str(path)
        if name.startswith("/proc/") and name.endswith("/status"):
            pid = name.split("/")[2]
            return BytesIO(f"Name:\tpython\nState:\tS\nPid:\t{pid}\n".encode("ascii"))
        return read_file(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", read_status)
    started = time.monotonic()
    with pytest.raises(module.ArtifactValidationError) as caught:
        module._run_bounded_worker(
            command("import sys,time; sys.stdin.buffer.read(); time.sleep(10)"),
            b"data",
            replace(module.DEFAULT_POLICY, wall_seconds=2),
        )
    assert caught.value.reason == "resource_unavailable"
    assert time.monotonic() - started < 1.5


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="Linux /proc exit accounting"
)
def test_linux_zero_rss_after_positive_allows_definitive_exit_accounting(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    module = validator()
    ready = tmp_path / "ready"
    positive_observed = False
    transition_observed = False

    def observe(pid: int) -> int:
        nonlocal positive_observed, transition_observed
        if ready.exists() and positive_observed:
            transition_observed = True
            return 0
        positive_observed = True
        return 8 * 1024 * 1024

    monkeypatch.setattr(module, "_process_memory_bytes", observe)
    program = (
        "from pathlib import Path; import sys,time; "
        "assert sys.stdin.buffer.read()==b'data'; "
        f"Path({str(ready)!r}).touch(); "
        "print('ok', end='', flush=True); time.sleep(0.035)"
    )
    output = module._run_bounded_worker(
        command(program), b"data", module.DEFAULT_POLICY
    )
    assert output == b"ok" and transition_observed
