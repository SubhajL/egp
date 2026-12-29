"""Frozen C1-V1 actual-format contract; resource/setup failures cannot pass negatives."""

from __future__ import annotations

from dataclasses import FrozenInstanceError, replace
import hashlib
import importlib
import importlib.util
import io
from types import ModuleType
import zipfile

import pytest

from artifact_fixtures import valid_office, valid_pdf, valid_zip


def validator() -> ModuleType:
    name = "egp_document_classifier.artifact_validation"
    assert importlib.util.find_spec(name) is not None, (
        "required validator is absent at baseline"
    )
    return importlib.import_module(name)


def rejected(
    module: ModuleType, data: bytes, name: str, reason: str, **kwargs: object
) -> None:
    with pytest.raises(module.ArtifactValidationError) as caught:
        module.validate_artifact(data, file_name=name, **kwargs)
    assert caught.value.reason == reason
    assert str(caught.value) == reason


@pytest.mark.parametrize(
    "name,data,kind",
    [
        ("a.pdf", valid_pdf(), "pdf"),
        ("a.zip", valid_zip(), "zip"),
        ("a.docx", valid_office("docx"), "docx"),
        ("a.xlsx", valid_office("xlsx"), "xlsx"),
        ("a.pptx", valid_office("pptx"), "pptx"),
        ("a.txt", "เอกสาร procurement\n".encode(), "txt"),
        ("no-extension", valid_pdf(), "pdf"),
        ("no-extension", valid_zip(), "zip"),
        ("folder\\UPPER.PDF", valid_pdf(), "pdf"),
    ],
    ids=[
        "pdf",
        "zip",
        "docx",
        "xlsx",
        "pptx",
        "utf8",
        "pdf-bytes",
        "zip-bytes",
        "basename",
    ],
)
def test_valid_structure_returns_actual_immutable_identity(
    name: str, data: bytes, kind: str
) -> None:
    result = validator().validate_artifact(data, file_name=name)
    assert result.sha256 == hashlib.sha256(data).hexdigest()
    assert result.size_bytes == len(data)
    assert result.format == kind
    with pytest.raises((FrozenInstanceError, AttributeError)):
        result.sha256 = "0" * 64


@pytest.mark.parametrize(
    "name,data,reason",
    [
        ("a.zip", b"", "empty"),
        ("a.pdf", b"%PDF-1.7\n%%EOF", "malformed_pdf"),
        ("a.zip", b"PK\x03\x04", "malformed_zip"),
        ("a.docx", valid_zip(), "invalid_office_package"),
        ("a.xlsx", valid_zip(), "invalid_office_package"),
        ("a.pptx", valid_zip(), "invalid_office_package"),
        ("a.pdf", valid_zip(), "extension_mismatch"),
        ("a.zip", valid_pdf(), "extension_mismatch"),
        ("a.txt", valid_pdf(), "extension_mismatch"),
        ("a.txt", b'{"error":"failed"}', "error_payload"),
        ("a.txt", b'\xef\xbb\xbf \r\n{"error":"failed"}', "error_payload"),
        ("a.pdf", b"<html>denied</html>", "error_payload"),
        ("a.txt", b" \n ", "empty_text"),
        ("a.txt", b"binary\x00control", "invalid_text"),
        ("a.txt", b"\xff", "invalid_text"),
        ("a.doc", b"\xd0\xcf\x11\xe0", "unsupported_legacy_format"),
        ("a.bin", b"unknown bytes", "unsupported_format"),
        ("a.docx", valid_office("docx", hostile_xml=True), "invalid_xml"),
    ],
    ids=[
        "empty",
        "pdf-structure",
        "zip-directory",
        "docx-parts",
        "xlsx-parts",
        "pptx-parts",
        "zip-as-pdf",
        "pdf-as-zip",
        "pdf-as-text",
        "json",
        "json-bom",
        "html",
        "blank",
        "nul",
        "encoding",
        "legacy",
        "unknown",
        "xml-entities",
    ],
)
def test_invalid_structure_has_exact_reason(
    name: str, data: bytes, reason: str
) -> None:
    rejected(validator(), data, name, reason)


def test_encrypted_pdf_is_rejected_explicitly() -> None:
    module = validator()
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    writer.encrypt("test-only-password")
    stream = io.BytesIO()
    writer.write(stream)
    rejected(module, stream.getvalue(), "encrypted.pdf", "encrypted_pdf")


def test_crc_is_checked_from_actual_stream() -> None:
    module = validator()
    data = valid_zip(b"CRC-fixture-marker")
    corrupt = data.replace(b"CRC-fixture-marker", b"BROKENture-marker!")
    assert len(data) == len(corrupt) and data != corrupt
    rejected(module, corrupt, "bad.zip", "crc_mismatch")


@pytest.mark.parametrize("directory_contents", [b"unexpected payload", b""])
def test_zip_directories_must_not_carry_file_payloads(
    directory_contents: bytes,
) -> None:
    fixture = io.BytesIO()
    with zipfile.ZipFile(fixture, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("documents/", directory_contents)
        archive.writestr("documents/notice.txt", b"procurement fixture")
    module = validator()
    if directory_contents:
        rejected(module, fixture.getvalue(), "notice.zip", "malformed_zip")
    else:
        assert (
            module.validate_artifact(fixture.getvalue(), file_name="notice.zip").format
            == "zip"
        )


@pytest.mark.parametrize("name", ["../escape.txt", "/absolute.txt", "C:/absolute.txt"])
def test_archive_unsafe_paths_are_rejected_without_extraction(name: str) -> None:
    rejected(validator(), valid_zip(name=name), "unsafe.zip", "malformed_zip")


def test_duplicate_archive_names_are_rejected() -> None:
    module = validator()
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("same.txt", b"one")
        with pytest.warns(UserWarning, match="Duplicate"):
            archive.writestr("same.txt", b"two")
    rejected(module, stream.getvalue(), "duplicate.zip", "malformed_zip")


def test_empty_archive_is_not_valid_evidence() -> None:
    module = validator()
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w"):
        pass
    rejected(module, stream.getvalue(), "empty.zip", "empty_archive")


def test_encrypted_archive_flag_is_rejected() -> None:
    module = validator()
    data = bytearray(valid_zip())
    for marker, flag_offset in [(b"PK\x03\x04", 6), (b"PK\x01\x02", 8)]:
        offset = data.index(marker) + flag_offset
        data[offset] |= 1
    rejected(module, bytes(data), "encrypted.zip", "encrypted_archive")


@pytest.mark.parametrize(
    "field,value,reason",
    [
        ("max_input_bytes", 8, "input_too_large"),
        ("max_member_bytes", 8, "member_limit"),
        ("max_expanded_bytes", 8, "expansion_limit"),
    ],
)
def test_size_limits_have_exact_reason(field: str, value: int, reason: str) -> None:
    module = validator()
    policy = replace(module.DEFAULT_POLICY, **{field: value})
    rejected(module, valid_zip(), "limited.zip", reason, policy=policy)


def test_entry_count_limit() -> None:
    module = validator()
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("one", b"1")
        archive.writestr("two", b"2")
    rejected(
        module,
        stream.getvalue(),
        "entries.zip",
        "entry_limit",
        policy=replace(module.DEFAULT_POLICY, max_entries=1),
    )


def test_compression_ratio_limit() -> None:
    module = validator()
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("zeros.txt", b"0" * 100_000)
    rejected(module, stream.getvalue(), "ratio.zip", "compression_ratio")


@pytest.mark.parametrize(
    "field",
    [
        "max_input_bytes",
        "max_entries",
        "max_member_bytes",
        "max_expanded_bytes",
        "cpu_seconds",
        "max_memory_bytes",
        "max_pdf_pages",
    ],
)
@pytest.mark.parametrize("value", [0, -1, True, 1.5])
def test_invalid_integer_policy_cannot_disable_bounds(
    field: str, value: object
) -> None:
    module = validator()
    with pytest.raises(ValueError, match="invalid_policy"):
        replace(module.DEFAULT_POLICY, **{field: value})


@pytest.mark.parametrize("field", ["wall_seconds", "max_compression_ratio"])
@pytest.mark.parametrize("value", [0, -1, True, float("nan"), float("inf")])
def test_invalid_finite_policy_cannot_disable_bounds(field: str, value: object) -> None:
    module = validator()
    with pytest.raises(ValueError, match="invalid_policy"):
        replace(module.DEFAULT_POLICY, **{field: value})


def test_invalid_input_is_typed_and_bounded() -> None:
    module = validator()
    rejected(module, bytearray(b"x"), "a.txt", "invalid_input")
    assert (
        str(module.ArtifactValidationError("secret/path/fixture"))
        == "validation_failed"
    )


@pytest.mark.parametrize(
    "payload",
    [
        b"<HTML><BODY>Download unavailable</BODY></HTML>",
        b" \r\n<!DOCTYPE HTML><html>Download unavailable</html>",
        b"\xef\xbb\xbf\r\n<Html>Download unavailable</Html>",
    ],
)
def test_utf8_text_artifact_rejects_html_error_payload_variants(payload: bytes) -> None:
    rejected(validator(), payload, "download.txt", "error_payload")


def test_utf8_text_artifact_accepts_normal_bom_text() -> None:
    data = b"\xef\xbb\xbfNormal procurement document text\n"
    assert validator().validate_artifact(data, file_name="download.txt").format == "txt"


@pytest.mark.parametrize("mutation", ["external", "foreign_namespace", "internal"])
def test_office_main_part_requires_internal_package_relationship(mutation: str) -> None:
    with zipfile.ZipFile(io.BytesIO(valid_office("docx"))) as source:
        original = {name: source.read(name) for name in source.namelist()}
    relationship = original["_rels/.rels"]
    if mutation == "foreign_namespace":
        relationship = relationship.replace(
            b"<Relationship Id=", b'<Relationship xmlns="urn:fixture:unrelated" Id='
        )
    else:
        mode = b"External" if mutation == "external" else b"Internal"
        relationship = relationship.replace(
            b"<Relationship Id=", b'<Relationship TargetMode="' + mode + b'" Id='
        )
    assert relationship != original["_rels/.rels"]
    original["_rels/.rels"] = relationship
    fixture = io.BytesIO()
    with zipfile.ZipFile(fixture, "w") as target:
        for name, contents in original.items():
            target.writestr(name, contents)
    if mutation == "internal":
        assert (
            validator()
            .validate_artifact(fixture.getvalue(), file_name="form.docx")
            .format
            == "docx"
        )
    else:
        rejected(validator(), fixture.getvalue(), "form.docx", "invalid_office_package")


@pytest.mark.parametrize("foreign_namespace", [True, False])
def test_office_main_part_requires_package_content_type_override(
    foreign_namespace: bool,
) -> None:
    fixture = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(valid_office("docx"))) as source,
        zipfile.ZipFile(fixture, "w") as target,
    ):
        for name in source.namelist():
            contents = source.read(name)
            if foreign_namespace and name == "[Content_Types].xml":
                modified = contents.replace(
                    b"<Override PartName=",
                    b'<Override xmlns="urn:fixture:unrelated" PartName=',
                )
                assert modified != contents
                contents = modified
            target.writestr(name, contents)

    data = fixture.getvalue()
    module = validator()
    if foreign_namespace:
        rejected(module, data, "form.docx", "invalid_office_package")
    else:
        assert module.validate_artifact(data, file_name="form.docx").format == "docx"
