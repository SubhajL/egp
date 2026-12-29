"""Controlled C1 review edge cases for the actual public and native paths."""

import io
import os
import struct
import subprocess
import sys
from types import SimpleNamespace
import zipfile
import zlib

import pytest

from egp_document_classifier import artifact_validation as module

from artifact_fixtures import valid_office


def test_protocol_failure_observes_owned_group_stop_before_reaping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_census = module._owned_group_stopped
    original_wait = os.wait4
    confirmed = False
    observed_reaps = []

    def observe_census(pid: int, deadline: float) -> bool:
        nonlocal confirmed
        stopped = original_census(pid, deadline)
        confirmed = confirmed or stopped
        return stopped

    def observe_wait(pid: int, options: int) -> tuple[int, int, object]:
        result = original_wait(pid, options)
        if result[0] == pid:
            observed_reaps.append(confirmed)
        return result

    monkeypatch.setattr(module, "_owned_group_stopped", observe_census)
    monkeypatch.setattr(os, "wait4", observe_wait)
    with pytest.raises(module.ArtifactValidationError) as caught:
        module._run_bounded_worker(
            [sys.executable, "-c", "import os; os.write(1,b'x'*5000)"],
            b"",
            module.DEFAULT_POLICY,
        )
    assert caught.value.reason == "worker_protocol"
    assert observed_reaps == [True]


def test_selector_setup_failure_closes_both_owned_streams(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_popen = subprocess.Popen
    owned: list[subprocess.Popen[bytes]] = []

    def remember_child(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
        process = original_popen(*args, **kwargs)
        owned.append(process)
        return process

    def fail_selector() -> None:
        raise OSError("fixture selector unavailable")

    monkeypatch.setattr(subprocess, "Popen", remember_child)
    monkeypatch.setattr(module.selectors, "DefaultSelector", fail_selector)
    with pytest.raises(module.ArtifactValidationError, match="^resource_unavailable$"):
        module._run_bounded_worker(
            [sys.executable, "-c", "import time; time.sleep(5)"],
            b"",
            module.DEFAULT_POLICY,
        )
    (process,) = owned
    assert process.stdin is not None and process.stdin.closed
    assert process.stdout is not None and process.stdout.closed
    assert process.returncode == -module.signal.SIGKILL


def test_cancel_after_admission_before_spawn_preserves_capacity() -> None:
    program = """
from egp_document_classifier import artifact_validation as module
original = module.time.monotonic
def interrupt_initial_clock():
    module.time.monotonic = original
    raise KeyboardInterrupt()
for _ in range(4):
    module.time.monotonic = interrupt_initial_clock
    try:
        module.validate_artifact(b'fixture', file_name='notice.txt')
    except KeyboardInterrupt:
        pass
    else:
        raise AssertionError('fixture did not interrupt before spawn')
assert module.validate_artifact(b'fixture', file_name='notice.txt').format == 'txt'
"""
    subprocess.run([sys.executable, "-I", "-B", "-c", program], timeout=8, check=True)


@pytest.mark.parametrize("usage_patch", [{"ru_maxrss": 0}, {"ru_utime": float("nan")}])
def test_owned_exit_with_unusable_resource_accounting_is_rejected(
    monkeypatch: pytest.MonkeyPatch, usage_patch: dict[str, int | float]
) -> None:
    original = os.wait4

    def overwrite_usage(pid: int, options: int) -> tuple[int, int, object]:
        waited, status, usage = original(pid, options)
        if not waited:
            return waited, status, usage
        fields = {
            key: getattr(usage, key) for key in ("ru_maxrss", "ru_utime", "ru_stime")
        }
        return waited, status, SimpleNamespace(**(fields | usage_patch))

    monkeypatch.setattr(os, "wait4", overwrite_usage)
    with pytest.raises(module.ArtifactValidationError, match="^resource_unavailable$"):
        module._run_bounded_worker(
            [sys.executable, "-c", "print('ok',end='')"],
            b"",
            module.DEFAULT_POLICY,
        )


def test_office_requires_unique_main_content_type_override() -> None:
    original = io.BytesIO(valid_office("docx"))
    malformed = io.BytesIO()
    with zipfile.ZipFile(original) as source, zipfile.ZipFile(malformed, "w") as target:
        for name in source.namelist():
            data = source.read(name)
            if name == "[Content_Types].xml":
                data = data.replace(
                    b"</Types>",
                    b'<Override PartName="/word/document.xml" ContentType="application/xml"/></Types>',
                )
            target.writestr(name, data)
    with pytest.raises(
        module.ArtifactValidationError, match="^invalid_office_package$"
    ):
        module.validate_artifact(malformed.getvalue(), file_name="notice.docx")


def synthetic_deflated_zip(
    entry_name: str = "notice.txt",
) -> tuple[bytearray, int, int]:
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(entry_name, b"synthetic test notice content")
        if entry_name.endswith("/"):
            archive.writestr("notice.txt", b"valid sibling notice")
    data = bytearray(stream.getvalue())
    central = data.index(b"PK\x01\x02")
    name_length, extra_length = struct.unpack_from("<HH", data, 26)
    return data, central, 30 + name_length + extra_length


@pytest.mark.parametrize(
    "entry_name,first", [("notice.txt", b"synthetic"), ("folder/", b"")]
)
def test_deflate_must_end_at_declared_uncompressed_size(
    entry_name: str, first: bytes
) -> None:
    data, central, _ = synthetic_deflated_zip(entry_name)
    checksum = zlib.crc32(first)
    for offset in (14, central + 16):
        struct.pack_into("<I", data, offset, checksum)
        struct.pack_into("<I", data, offset + 8, len(first))
    with pytest.raises(module.ArtifactValidationError, match="^malformed_zip$"):
        module.validate_artifact(bytes(data), file_name="notice.zip")


def test_invalid_deflate_stream_reports_malformed_zip() -> None:
    data, _, offset = synthetic_deflated_zip()
    data[offset] = 0x07
    with pytest.raises(module.ArtifactValidationError, match="^malformed_zip$"):
        module.validate_artifact(bytes(data), file_name="notice.zip")


@pytest.mark.parametrize(
    "target_name, valid",
    [
        ("https://fixture.invalid/../../word/document.xml", False),
        ("file:./../word/document.xml", False),
        ("/word/document.xml", True),
        ("./word/document.xml", True),
    ],
)
def test_office_relationship_target_is_an_internal_package_path(
    target_name: str, valid: bool
) -> None:
    original = io.BytesIO(valid_office("docx"))
    changed = io.BytesIO()
    with zipfile.ZipFile(original) as source, zipfile.ZipFile(changed, "w") as target:
        for name in source.namelist():
            data = source.read(name)
            if name == "_rels/.rels":
                data = data.replace(
                    b'Target="word/document.xml"',
                    f'Target="{target_name}"'.encode(),
                )
            target.writestr(name, data)
    if valid:
        assert (
            module.validate_artifact(changed.getvalue(), file_name="notice.docx").format
            == "docx"
        )
    else:
        with pytest.raises(
            module.ArtifactValidationError, match="^invalid_office_package$"
        ):
            module.validate_artifact(changed.getvalue(), file_name="notice.docx")


def test_nul_in_original_member_name_cannot_supply_an_office_part() -> None:
    original = io.BytesIO(valid_office("docx"))
    archive_with_suffix = io.BytesIO()
    with (
        zipfile.ZipFile(original) as source,
        zipfile.ZipFile(archive_with_suffix, "w") as target,
    ):
        for name in source.namelist():
            target.writestr(
                name + "!suffix" if name == "word/document.xml" else name,
                source.read(name),
            )
    first_name = b"word/document.xml!suffix"
    data = archive_with_suffix.getvalue()
    assert data.count(first_name) == 2
    malformed = data.replace(first_name, b"word/document.xml\x00suffix")
    with pytest.raises(module.ArtifactValidationError, match="^malformed_zip$"):
        module.validate_artifact(malformed, file_name="notice.docx")


@pytest.mark.parametrize(
    "field_offset,value", [(6, 1), (8, zipfile.ZIP_STORED)], ids=["encrypted", "method"]
)
def test_local_and_central_member_encoding_declarations_agree(
    field_offset: int, value: int
) -> None:
    data, _, _ = synthetic_deflated_zip()
    assert struct.unpack_from("<H", data, field_offset)[0] != value
    struct.pack_into("<H", data, field_offset, value)
    with pytest.raises(module.ArtifactValidationError, match="^malformed_zip$"):
        module.validate_artifact(bytes(data), file_name="notice.zip")


def test_large_json_number_is_classified_without_materializing_it() -> None:
    payload = b'{"value":' + b"1" * 5000 + b"}"
    with pytest.raises(module.ArtifactValidationError, match="^error_payload$"):
        module.validate_artifact(payload, file_name="notice.txt")


def test_json_sniff_nesting_exhaustion_receives_a_bounded_verdict() -> None:
    payload = b"[" * 10000 + b"0" + b"]" * 10000
    with pytest.raises(module.ArtifactValidationError, match="^resource_limit$"):
        module.validate_artifact(payload, file_name="notice.txt")
    ordinary = b"[Procurement document]"
    assert module.validate_artifact(ordinary, file_name="notice.txt").format == "txt"
