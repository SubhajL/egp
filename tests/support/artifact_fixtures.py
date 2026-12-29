"""Reusable structurally valid and hostile artifact fixtures for C1 tests."""

from __future__ import annotations

import io
import zipfile

from tests.validator.artifact_fixtures import (
    valid_docx,
    valid_office,
    valid_pdf,
    valid_zip,
)


def valid_txt(text: str = "procurement specification fixture\n") -> bytes:
    return text.encode("utf-8")


def html_error_bytes(message: str = "Service Unavailable") -> bytes:
    return f"<!doctype html><html><body><h1>{message}</h1></body></html>".encode(
        "utf-8"
    )


def corrupt_zip_crc() -> bytes:
    raw = bytearray(valid_zip(b"expected payload bytes", name="spec.txt"))
    marker = b"expected payload bytes"
    offset = raw.find(marker)
    assert offset > 0
    raw[offset] ^= 0xFF
    return bytes(raw)


def zip_with_entries(entries: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return buffer.getvalue()


__all__ = [
    "corrupt_zip_crc",
    "html_error_bytes",
    "valid_docx",
    "valid_office",
    "valid_pdf",
    "valid_txt",
    "valid_zip",
    "zip_with_entries",
]
