"""Public Office provenance and native late-launcher ownership regressions."""

from __future__ import annotations

import hashlib
import io
import zipfile

import pytest

from egp_document_classifier import artifact_validation as module

from artifact_fixtures import valid_office
from test_ownership_repair import host


MAIN_PARTS = {
    "docx": "word/document.xml",
    "xlsx": "xl/workbook.xml",
    "pptx": "ppt/presentation.xml",
}


def replace_reference(kind: str, attribute: str, reference: str) -> bytes:
    """Change exactly one decisive URI attribute in a genuine ZIP package."""
    main = MAIN_PARTS[kind]
    entry = "_rels/.rels" if attribute == "Target" else "[Content_Types].xml"
    original = main if attribute == "Target" else f"/{main}"
    old = f'{attribute}="{original}"'.encode()
    new = f'{attribute}="{reference}"'.encode()
    result = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(valid_office(kind))) as source:
        assert f"missing/{main}" not in source.namelist()
        with zipfile.ZipFile(result, "w") as target:
            for name in source.namelist():
                value = source.read(name)
                if name == entry:
                    assert value.count(old) == 1
                    value = value.replace(old, new)
                    assert value.count(new) == 1
                target.writestr(name, value)
    return result.getvalue()


@pytest.mark.parametrize("kind", MAIN_PARTS)
@pytest.mark.parametrize("attribute", ["Target", "PartName"])
@pytest.mark.parametrize(
    "shape",
    [
        "parent-after-empty",
        "interior-empty",
        "trailing-empty",
        "terminal-dot",
        "terminal-parent",
    ],
)
def test_office_empty_path_segment_cannot_retarget_main_part(
    kind: str, attribute: str, shape: str
) -> None:
    main = MAIN_PARTS[kind]
    references = {
        "parent-after-empty": f"missing//../{main}",
        "interior-empty": main.replace("/", "//", 1),
        "trailing-empty": f"{main}/",
        "terminal-dot": f"{main}/.",
        "terminal-parent": f"{main}/unused/..",
    }
    reference = references[shape]
    if attribute == "PartName":
        reference = f"/{reference}"
    original = valid_office(kind)
    assert module.validate_artifact(original, file_name=f"notice.{kind}").format == kind
    crafted = replace_reference(kind, attribute, reference)
    with pytest.raises(
        module.ArtifactValidationError, match="^invalid_office_package$"
    ):
        module.validate_artifact(crafted, file_name=f"notice.{kind}")


@pytest.mark.parametrize("kind", MAIN_PARTS)
@pytest.mark.parametrize("attribute", ["Target", "PartName"])
@pytest.mark.parametrize("prefix", ["", "/", "./"])
def test_canonical_office_reference_preserves_actual_byte_identity(
    kind: str, attribute: str, prefix: str
) -> None:
    data = replace_reference(kind, attribute, prefix + MAIN_PARTS[kind])
    result = module.validate_artifact(data, file_name=f"notice.{kind}")
    assert result.format == kind
    assert result.sha256 == hashlib.sha256(data).hexdigest()
    assert result.size_bytes == len(data)


@pytest.mark.parametrize("kind", MAIN_PARTS)
@pytest.mark.parametrize("role", ["main", "relationship-metadata"])
def test_office_requires_exact_physical_zip_part_name(kind: str, role: str) -> None:
    original = valid_office(kind)
    canonical = MAIN_PARTS[kind] if role == "main" else "_rels/.rels"
    physical_alias = canonical.replace("/", "\\")
    result = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(original)) as source:
        with zipfile.ZipFile(result, "w") as target:
            for name in source.namelist():
                target.writestr(
                    physical_alias if name == canonical else name, source.read(name)
                )
    data = result.getvalue()
    with zipfile.ZipFile(io.BytesIO(data)) as check:
        assert canonical not in check.namelist()
        assert physical_alias in check.namelist()
        with pytest.raises(KeyError):
            check.read(canonical)
        assert check.read(physical_alias)
        with zipfile.ZipFile(io.BytesIO(original)) as source:
            for name in source.namelist():
                assert check.read(
                    physical_alias if name == canonical else name
                ) == source.read(name)
    assert module.validate_artifact(original, file_name=f"notice.{kind}").format == kind
    with pytest.raises(
        module.ArtifactValidationError, match="^invalid_office_package$"
    ):
        module.validate_artifact(data, file_name=f"notice.{kind}")


def test_plain_zip_keeps_existing_backslash_member_policy() -> None:
    for member_name in ("folder\\notice.txt", "_rels\\.rels"):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as archive:
            archive.writestr(member_name, b"ordinary archive content")
        assert (
            module.validate_artifact(stream.getvalue(), file_name="notice.zip").format
            == "zip"
        )


@pytest.mark.parametrize("kind", MAIN_PARTS)
@pytest.mark.parametrize("hostile_xml", [False, True])
@pytest.mark.parametrize("extension_kind", ["office", "zip", "none"])
def test_office_relationship_alias_cannot_fall_back_to_zip(
    kind: str, hostile_xml: bool, extension_kind: str
) -> None:
    original = valid_office(kind, hostile_xml=hostile_xml)
    result = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(original)) as source:
        with zipfile.ZipFile(result, "w") as target:
            for name in source.namelist():
                target.writestr(
                    "_rels\\.rels" if name == "_rels/.rels" else name,
                    source.read(name),
                )
    aliased = result.getvalue()
    file_name = {
        "office": f"notice.{kind}",
        "zip": "notice.zip",
        "none": "notice",
    }[extension_kind]
    if not hostile_xml:
        if extension_kind == "zip":
            with pytest.raises(
                module.ArtifactValidationError, match="^extension_mismatch$"
            ):
                module.validate_artifact(original, file_name=file_name)
        else:
            assert (
                module.validate_artifact(original, file_name=file_name).format == kind
            )
    with pytest.raises(
        module.ArtifactValidationError, match="^invalid_office_package$"
    ):
        module.validate_artifact(aliased, file_name=file_name)


@pytest.mark.parametrize("kind", MAIN_PARTS)
@pytest.mark.parametrize("hostile_xml", [False, True])
@pytest.mark.parametrize(
    "target_entry,alias_name",
    [
        ("_rels/.rels", "./_rels/.rels"),
        ("_rels/.rels", "_rels/./.rels"),
        ("_rels/.rels", ".\\_rels\\.rels"),
        ("_rels/.rels", "_RELS/.rels"),
        ("[Content_Types].xml", "./[Content_Types].xml"),
        ("[Content_Types].xml", "[content_types].xml"),
    ],
)
def test_office_marker_dot_and_case_aliases_cannot_fall_back_to_zip(
    kind: str, hostile_xml: bool, target_entry: str, alias_name: str
) -> None:
    original = valid_office(kind, hostile_xml=hostile_xml)
    result = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(original)) as source:
        with zipfile.ZipFile(result, "w") as target:
            for name in source.namelist():
                target.writestr(
                    alias_name if name == target_entry else name,
                    source.read(name),
                )
    aliased = result.getvalue()
    for file_name in (f"notice.{kind}", "notice.zip", "notice"):
        with pytest.raises(
            module.ArtifactValidationError, match="^invalid_office_package$"
        ):
            module.validate_artifact(aliased, file_name=file_name)


def test_zip_dot_segment_cannot_shadow_member_or_bypass_macro_check() -> None:
    # Plain ZIP duplicate via ./ alias must fail as malformed_zip.
    dup_zip = io.BytesIO()
    with zipfile.ZipFile(dup_zip, "w") as archive:
        archive.writestr("notice.txt", b"first")
        archive.writestr("./notice.txt", b"shadow")
    with pytest.raises(module.ArtifactValidationError, match="^malformed_zip$"):
        module.validate_artifact(dup_zip.getvalue(), file_name="notice.zip")

    # Regular file ending with '.' must fail as malformed_zip.
    dot_file_zip = io.BytesIO()
    with zipfile.ZipFile(dot_file_zip, "w") as archive:
        archive.writestr("dir/.", b"not a directory")
    with pytest.raises(module.ArtifactValidationError, match="^malformed_zip$"):
        module.validate_artifact(dot_file_zip.getvalue(), file_name="notice.zip")

    # DOCX shadowing main part with ./word/document.xml must fail as malformed_zip.
    raw_docx = valid_office("docx")
    shadow_docx = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(raw_docx)) as src,
        zipfile.ZipFile(shadow_docx, "w") as dst,
    ):
        for name in src.namelist():
            dst.writestr(name, src.read(name))
        dst.writestr("./word/document.xml", b"<!DOCTYPE x><x/>")
    with pytest.raises(module.ArtifactValidationError, match="^malformed_zip$"):
        module.validate_artifact(shadow_docx.getvalue(), file_name="notice.docx")

    # DOCX containing ./word/vbaProject.bin must still trip unsupported_legacy_format.
    macro_docx = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(raw_docx)) as src,
        zipfile.ZipFile(macro_docx, "w") as dst,
    ):
        for name in src.namelist():
            dst.writestr(name, src.read(name))
        dst.writestr("./word/vbaProject.bin", b"macro bytes")
    with pytest.raises(
        module.ArtifactValidationError, match="^unsupported_legacy_format$"
    ):
        module.validate_artifact(macro_docx.getvalue(), file_name="notice.docx")


def _with_extra_override(kind: str, part_name: str, *, position: str) -> bytes:
    """Insert an extra Override before or after the valid main Override."""
    original = valid_office(kind)
    extra = f'<Override PartName="{part_name}" ContentType="application/xml"/>'.encode()
    result = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(original)) as source:
        with zipfile.ZipFile(result, "w") as target:
            for name in source.namelist():
                value = source.read(name)
                if name == "[Content_Types].xml":
                    if position == "before":
                        assert b"<Override " in value
                        value = value.replace(b"<Override ", extra + b"<Override ", 1)
                    else:
                        assert b"</Types>" in value
                        value = value.replace(b"</Types>", extra + b"</Types>", 1)
                    assert value.count(extra) == 1
                target.writestr(name, value)
    return result.getvalue()


@pytest.mark.parametrize("kind", MAIN_PARTS)
@pytest.mark.parametrize("position", ["before", "after"])
@pytest.mark.parametrize(
    "unrelated_part",
    [
        "/unrelated//part.xml",
        "/unrelated/part.xml/",
        "/unrelated/part.xml/.",
        "/unrelated/part.xml/unused/..",
    ],
)
def test_unrelated_override_preserves_prior_acceptance_in_both_orders(
    kind: str, position: str, unrelated_part: str
) -> None:
    crafted = _with_extra_override(kind, unrelated_part, position=position)
    assert module.validate_artifact(crafted, file_name=f"notice.{kind}").format == kind


@pytest.mark.parametrize("kind", MAIN_PARTS)
def test_override_fragment_and_conflicting_main_aliases_keep_strict_rejection(
    kind: str,
) -> None:
    main = MAIN_PARTS[kind]
    # Historical fragment rejection before main and post-main ignore remain intact.
    before_fragment = _with_extra_override(
        kind, "/unrelated#other.xml", position="before"
    )
    with pytest.raises(
        module.ArtifactValidationError, match="^invalid_office_package$"
    ):
        module.validate_artifact(before_fragment, file_name=f"notice.{kind}")
    after_fragment = _with_extra_override(
        kind, "/unrelated#other.xml", position="after"
    )
    assert (
        module.validate_artifact(after_fragment, file_name=f"notice.{kind}").format
        == kind
    )

    # Canonical, relative, and ambiguous aliases colliding with main reject in both orders.
    conflicting = [
        f"/{main}",
        f"/./{main}",
        f"/a/../{main}",
        f"/missing//../{main}",
        f"/a//../../{main}",
        f"/{main.replace('/', '//', 1)}",
        f"/{main}/",
        f"/{main}/.",
        f"/{main}/unused/..",
    ]
    for position in ("before", "after"):
        for part_name in conflicting:
            crafted = _with_extra_override(kind, part_name, position=position)
            with pytest.raises(
                module.ArtifactValidationError, match="^invalid_office_package$"
            ):
                module.validate_artifact(crafted, file_name=f"notice.{kind}")


LATE_LAUNCHER = r"""
native_condition_wait = threading.Condition.wait
original_dispose = m._dispose_abandoned
paused = threading.Event()
resume = threading.Event()
selected = []
launcher_ids = []
dispose_calls = []
observer_ids = []
release_calls = []
submit_calls = []
consuming_waits = []
original_launcher_run = m._WorkerLauncher._run
original_observer_run = m._DeferredReaper._run
original_release = m._WorkerSlots.release
original_submit = m._DeferredReaper.submit

def launcher_run(self):
    launcher_ids.append(threading.get_ident())
    return original_launcher_run(self)

def observer_run(self):
    observer_ids.append(threading.get_ident())
    return original_observer_run(self)

def release(self, ticket):
    if selected and ticket is selected[0].ticket:
        release_calls.append(threading.get_ident())
    return original_release(self, ticket)

def submit(self, ticket):
    submit_calls.append((ticket, threading.get_ident()))
    return original_submit(self, ticket)

def exact_wait(pid, options):
    wait_events.append((pid, options, threading.get_ident(), time.monotonic()))
    result = native_wait(pid, options)
    if result[0] == pid:
        consuming_waits.append((pid, result[1], threading.get_ident()))
    return result

def held_wake(condition, timeout=None):
    launcher = m._LAUNCHER
    hold = (threading.get_ident() in launcher_ids
            and launcher is not None and condition is launcher._condition
            and launcher._active is not None
            and launcher._active.phase == 'PUBLISHED' and not selected)
    if hold:
        selected.append(launcher._active)
    result = native_condition_wait(condition, timeout)
    if hold:
        condition.release()
        try:
            paused.set()
            assert resume.wait(7), 'independent launcher resume barrier expired'
        finally:
            condition.acquire()
    return result

def observe_dispose(request):
    dispose_calls.append((request, threading.get_ident()))
    return original_dispose(request)

subprocess.Popen = capture
os.killpg = record_signal
threading.Condition.wait = held_wake
m._dispose_abandoned = observe_dispose
m._WorkerLauncher._run = launcher_run
m._DeferredReaper._run = observer_run
m._WorkerSlots.release = release
m._DeferredReaper.submit = submit
"""


@pytest.mark.parametrize("exit_code", [0, 7])
def test_delayed_launcher_does_not_dispose_caller_completed_child(
    exit_code: int,
) -> None:
    host(
        LATE_LAUNCHER
        + f"\nEXIT_CODE = {exit_code}\n"
        + r"""
try:
    os.wait4 = exact_wait
    command = [sys.executable, '-c', "import sys;sys.stdout.write('ok');sys.exit(%d)" % EXIT_CODE]
    if EXIT_CODE:
        try:
            m._run_bounded_worker(command, b'', m.DEFAULT_POLICY)
            raise AssertionError('nonzero child accepted')
        except m.ArtifactValidationError as error:
            assert error.reason == 'worker_failure'
    else:
        assert m._run_bounded_worker(command, b'', m.DEFAULT_POLICY) == b'ok'
    assert paused.wait(3) and len(children) == 1
    request, = selected
    process, = children
    assert request.phase == 'DONE' and process.returncode == EXIT_CODE
    assert process.stdin.closed and process.stdout.closed and spare_slots() == 4
    assert release_calls == [main_id] and not submit_calls
    assert len(consuming_waits) == 1 and consuming_waits[0][0] == process.pid
    assert consuming_waits[0][2] == main_id
    assert os.waitstatus_to_exitcode(consuming_waits[0][1]) == EXIT_CODE
    assert sorted(identity for identity, _ in close_events) == sorted([id(process.stdin), id(process.stdout)])
    close_before = list(close_events)
    wait_before = list(wait_events)
    signal_before = list(signal_events)
    resume.set()
    until(lambda: m._LAUNCHER._active is None)
    assert not dispose_calls, 'launcher disposed caller-completed child'
    assert process.returncode == EXIT_CODE, 'exact recorded child status changed'
    assert close_events == close_before and wait_events == wait_before
    assert signal_events == signal_before
    assert release_calls == [main_id] and not submit_calls and len(consuming_waits) == 1
    assert m._run_bounded_worker([sys.executable, '-c', "print('next',end='')"], b'', m.DEFAULT_POLICY) == b'next'
    assert spare_slots() == 4
finally:
    resume.set()
    threading.Condition.wait = native_condition_wait
    finalize()
"""
    )


def test_delayed_launcher_does_not_reclaim_deferred_caller_child() -> None:
    host(
        LATE_LAUNCHER
        + r"""
permit_observer = threading.Event()
recorded_submit = m._DeferredReaper.submit
transfers = []
successful_reaps = []

def deferred_submit(self, ticket):
    transfers.append((ticket, threading.get_ident()))
    return recorded_submit(self, ticket)

def controlled_wait(pid, options):
    wait_events.append((pid, options, threading.get_ident(), time.monotonic()))
    if not permit_observer.is_set() and (threading.get_ident() == main_id or threading.get_ident() in observer_ids):
        return 0, 0, None
    result = native_wait(pid, options)
    if result[0] == pid:
        successful_reaps.append((pid, threading.get_ident()))
        consuming_waits.append((pid, result[1], threading.get_ident()))
    return result

m._DeferredReaper.submit = deferred_submit
os.wait4 = controlled_wait
try:
    try:
        m._run_bounded_worker([sys.executable, '-c', "import os,time;os.write(1,b'x'*4097);time.sleep(20)"], b'', m.DEFAULT_POLICY)
        raise AssertionError('overflow accepted')
    except m.ArtifactValidationError as error:
        assert error.reason == 'resource_unavailable'
    assert paused.wait(3) and len(children) == 1 and len(transfers) == 1
    request, = selected
    process, = children
    ticket = request.ticket
    assert request.phase == 'DONE' and transfers[0][0] is ticket
    assert process.returncode is None and not ticket.completed and spare_slots() == 3
    assert process.stdin.closed and process.stdout.closed
    assert sorted(identity for identity, _ in close_events) == sorted([id(process.stdin), id(process.stdout)])
    assert not release_calls and len(submit_calls) == 1
    assert m._child_exited_unreaped(process.pid), 'real terminal child identity not held'
    close_before = list(close_events)
    signal_before = list(signal_events)
    resume.set()
    until(lambda: m._LAUNCHER._active is None)
    assert not dispose_calls, 'launcher reclaimed observer-owned child'
    assert not [event for event in wait_events if event[2] in launcher_ids]
    assert signal_events == signal_before and close_events == close_before
    assert len(transfers) == 1 and process.returncode is None and spare_slots() == 3
    assert not release_calls and len(submit_calls) == 1
    permit_observer.set()
    until(lambda: ticket.completed)
    assert process.returncode == -signal.SIGKILL and spare_slots() == 4
    assert len(successful_reaps) == 1
    assert successful_reaps[0][0] == process.pid
    assert successful_reaps[0][1] != main_id
    assert successful_reaps[0][1] not in launcher_ids
    assert release_calls == [successful_reaps[0][1]]
    assert len(consuming_waits) == 1
    assert len(observer_ids) == 1
    assert consuming_waits == [(process.pid, consuming_waits[0][1], observer_ids[0])]
    assert os.waitstatus_to_exitcode(consuming_waits[0][1]) == -signal.SIGKILL
    assert release_calls == observer_ids
    assert submit_calls == [(ticket, main_id)]
    assert transfers == [(ticket, main_id)]
finally:
    resume.set()
    permit_observer.set()
    threading.Condition.wait = native_condition_wait
    # Allow the independent recovery gate to reach its real observer before the
    # harness finalizer competes for this exact child's status (Darwin EPERM).
    recovery_deadline = time.monotonic() + 3
    while any(p.returncode is None for p in children) and time.monotonic() < recovery_deadline:
        time.sleep(.005)
    finalize()
"""
    )
