"""Worker-side artifact parsing and native resource-limit setup."""

from __future__ import annotations

import binascii
import io
import json
import math
import os
import posixpath
import re
import resource
import struct
import sys
import unicodedata
import urllib.parse
import zipfile
import zlib
from typing import Any, Final

from .artifact_validation import (
    ArtifactValidationError,
    SUPPORTED_FORMATS,
)


_ZIP_SIGNATURES: Final[tuple[bytes, ...]] = (
    b"PK\x03\x04",
    b"PK\x05\x06",
    b"PK\x07\x08",
)
_LEGACY_EXTENSIONS: Final[frozenset[str]] = frozenset(
    {
        "doc",
        "dot",
        "dotm",
        "docm",
        "xls",
        "xlt",
        "xltm",
        "xlsm",
        "ppt",
        "pot",
        "potm",
        "pptm",
        "pps",
        "ppsm",
        "rtf",
    }
)
_OFFICE_SPECS: Final[dict[str, dict[str, str]]] = {
    "docx": {
        "main": "word/document.xml",
        "root": "document",
        "namespace": "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
        "content_type": (
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"
        ),
    },
    "xlsx": {
        "main": "xl/workbook.xml",
        "root": "workbook",
        "namespace": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
        "content_type": (
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"
        ),
    },
    "pptx": {
        "main": "ppt/presentation.xml",
        "root": "presentation",
        "namespace": "http://schemas.openxmlformats.org/presentationml/2006/main",
        "content_type": (
            "application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"
        ),
    },
}
_OFFICE_RELATIONSHIP = (
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"
)
_OFFICE_RELATIONSHIP_ALIASES: Final[frozenset[str]] = frozenset(
    {
        _OFFICE_RELATIONSHIP,
        "http://purl.oclc.org/ooxml/officeDocument/relationships/officeDocument",
    }
)
_CONTENT_TYPES_NAMESPACE = (
    "http://schemas.openxmlformats.org/package/2006/content-types"
)
_RELATIONSHIPS_NAMESPACE = (
    "http://schemas.openxmlformats.org/package/2006/relationships"
)
_MAX_READ_CHUNK: Final[int] = 64 * 1024


def _install_resource_limits(policy: dict[str, object]) -> None:
    """Install stricter inherited CPU/memory/core limits before parsing."""

    if not isinstance(policy, dict):
        raise OSError("invalid worker policy")
    cpu_seconds = policy.get("cpu_seconds")
    max_memory_bytes = policy.get("max_memory_bytes")
    if (
        type(cpu_seconds) is not int
        or cpu_seconds <= 0
        or type(max_memory_bytes) is not int
        or max_memory_bytes <= 0
    ):
        raise OSError("invalid worker policy")
    if not sys.platform.startswith(("linux", "darwin")):
        raise OSError("resource limits unavailable")

    try:
        _set_stricter_limit(resource.RLIMIT_CPU, cpu_seconds, cpu_seconds + 1)
        _set_stricter_limit(resource.RLIMIT_CORE, 0, 0)
        if sys.platform.startswith("linux"):
            _set_stricter_limit(resource.RLIMIT_AS, max_memory_bytes, max_memory_bytes)
    except (OSError, ValueError, AttributeError):
        raise OSError("resource limits unavailable") from None


def _set_stricter_limit(limit: int, requested_soft: int, requested_hard: int) -> None:
    current_soft, current_hard = resource.getrlimit(limit)
    soft = _min_finite_limit(current_soft, requested_soft)
    hard = _min_finite_limit(current_hard, requested_hard)
    if soft > hard:
        soft = hard
    resource.setrlimit(limit, (soft, hard))


def _min_finite_limit(current: int, requested: int) -> int:
    if current == resource.RLIM_INFINITY or current < 0:
        return requested
    return min(int(current), requested)


def main() -> int:
    """Run the bounded stdin/stdout worker protocol."""

    try:
        file_name, policy = _read_worker_arguments(sys.argv[1:])
        _install_resource_limits(policy)
        input_limit = policy.get("max_input_bytes")
        if type(input_limit) is not int or input_limit <= 0:
            raise OSError("invalid worker policy")
        file_bytes = _read_bounded_stdin(input_limit)
        format_name = _validate_artifact_bytes(file_bytes, file_name, policy)
    except MemoryError:
        _emit_result({"ok": False, "reason": "resource_limit"})
        return 75
    except ImportError:
        _emit_result({"ok": False, "reason": "dependency_missing"})
        return 0
    except ArtifactValidationError as error:
        _emit_result({"ok": False, "reason": error.reason})
        return 0
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        _emit_result({"ok": False, "reason": "resource_unavailable"})
        return 0
    _emit_result({"ok": True, "format": format_name})
    return 0


def _read_worker_arguments(arguments: list[str]) -> tuple[str, dict[str, object]]:
    if (
        len(arguments) != 4
        or arguments[0] != "--file-name"
        or arguments[2] != "--policy"
    ):
        raise ValueError("worker arguments")
    file_name = arguments[1]
    if not isinstance(file_name, str) or not file_name or "\x00" in file_name:
        raise ValueError("worker file name")
    decoded = json.loads(arguments[3])
    if not isinstance(decoded, dict):
        raise ValueError("worker policy")
    return file_name, decoded


def _read_bounded_stdin(input_limit: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = sys.stdin.buffer.read(min(_MAX_READ_CHUNK, input_limit + 1 - total))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
        if total > input_limit:
            raise ArtifactValidationError("input_too_large")
    return b"".join(chunks)


def _emit_result(result: dict[str, object]) -> None:
    try:
        encoded = json.dumps(result, separators=(",", ":"), sort_keys=True).encode(
            "ascii"
        )
        if len(encoded) > 4096:
            os._exit(75)
        sys.stdout.buffer.write(encoded)
        sys.stdout.buffer.flush()
    except (BrokenPipeError, MemoryError, OSError):
        os._exit(75)


def _validate_artifact_bytes(
    file_bytes: bytes, file_name: str, policy: dict[str, object]
) -> str:
    if type(file_bytes) is not bytes or not isinstance(file_name, str) or not file_name:
        raise ArtifactValidationError("invalid_input")
    if not file_bytes:
        raise ArtifactValidationError("empty")
    max_input = policy.get("max_input_bytes")
    if type(max_input) is not int or len(file_bytes) > max_input:
        raise ArtifactValidationError("input_too_large")

    basename = file_name.replace("\\", "/").rsplit("/", 1)[-1]
    extension = _extension(basename)
    if extension in _LEGACY_EXTENSIONS or file_bytes.startswith(b"\xd0\xcf\x11\xe0"):
        raise ArtifactValidationError("unsupported_legacy_format")
    if _looks_like_error_payload(file_bytes):
        raise ArtifactValidationError("error_payload")

    if file_bytes.startswith(b"%PDF-"):
        actual_format = _validate_pdf(file_bytes, policy)
    elif _looks_like_zip(file_bytes):
        actual_format = _validate_zip_and_office(file_bytes, extension, policy)
    elif extension == "txt":
        _validate_text(file_bytes)
        actual_format = "txt"
    else:
        if extension == "pdf":
            raise ArtifactValidationError("malformed_pdf")
        if extension == "zip":
            raise ArtifactValidationError("malformed_zip")
        if extension in _OFFICE_SPECS:
            raise ArtifactValidationError("invalid_office_package")
        raise ArtifactValidationError("unsupported_format")

    if extension and extension not in SUPPORTED_FORMATS:
        raise ArtifactValidationError("extension_mismatch")
    if extension and extension != actual_format:
        raise ArtifactValidationError("extension_mismatch")
    return actual_format


def _extension(file_name: str) -> str:
    suffix = file_name.rsplit(".", 1)
    if len(suffix) != 2 or not suffix[0] or not suffix[1]:
        return ""
    return suffix[1].casefold()


def _looks_like_error_payload(file_bytes: bytes) -> bool:
    stripped = file_bytes.lstrip()
    prefix = stripped
    if prefix.startswith(b"\xef\xbb\xbf"):
        prefix = prefix[3:].lstrip()
    if (
        prefix[:16]
        .lower()
        .startswith((b"<html", b"<!doctype html", b"<head", b"<body"))
    ):
        return True
    if prefix.startswith((b"{", b"[")):
        try:
            parsed = json.loads(
                prefix.decode("utf-8"),
                parse_int=lambda _: None,
                parse_float=lambda _: None,
                parse_constant=lambda _: None,
            )
        except (UnicodeDecodeError, json.JSONDecodeError):
            return False
        except RecursionError:
            raise ArtifactValidationError("resource_limit") from None
        return isinstance(parsed, (dict, list))
    return False


def _validate_pdf(file_bytes: bytes, policy: dict[str, object]) -> str:
    try:
        from pypdf import PdfReader
    except ImportError:
        raise
    try:
        reader = PdfReader(io.BytesIO(file_bytes), strict=True)
        if reader.is_encrypted:
            raise ArtifactValidationError("encrypted_pdf")
        root = reader.trailer.get("/Root")
        if root is None or root.get("/Pages") is None:
            raise ArtifactValidationError("malformed_pdf")
        page_count = len(reader.pages)
        if page_count == 0:
            raise ArtifactValidationError("empty_pdf")
        max_pages = policy.get("max_pdf_pages")
        if type(max_pages) is not int or page_count > max_pages:
            raise ArtifactValidationError("pdf_page_limit")
        for page_index in range(page_count):
            if reader.pages[page_index] is None:
                raise ArtifactValidationError("malformed_pdf")
    except ArtifactValidationError:
        raise
    except MemoryError:
        raise
    except Exception:
        raise ArtifactValidationError("malformed_pdf") from None
    return "pdf"


def _looks_like_zip(file_bytes: bytes) -> bool:
    if file_bytes.startswith(_ZIP_SIGNATURES):
        return True
    try:
        return zipfile.is_zipfile(io.BytesIO(file_bytes))
    except (OSError, ValueError):
        return False


def _validate_zip_and_office(
    file_bytes: bytes, extension: str, policy: dict[str, object]
) -> str:
    try:
        with zipfile.ZipFile(io.BytesIO(file_bytes), "r") as archive:
            infos = archive.infolist()
            _validate_zip_directory(infos, policy, file_bytes)
            office_parts = _stream_zip_members(archive, infos, policy, file_bytes)
            if extension in _OFFICE_SPECS or _has_office_markers(infos):
                return _validate_office_package(infos, office_parts, extension)
            return "zip"
    except ArtifactValidationError:
        raise
    except MemoryError:
        raise
    except zipfile.BadZipFile:
        raise ArtifactValidationError("malformed_zip") from None
    except (OSError, RuntimeError, ValueError, EOFError):
        raise ArtifactValidationError("malformed_zip") from None


def _validate_zip_directory(
    infos: list[zipfile.ZipInfo], policy: dict[str, object], file_bytes: bytes
) -> None:
    names = [_safe_archive_name(info.orig_filename) for info in infos]
    max_entries = policy.get("max_entries")
    if type(max_entries) is not int or len(infos) > max_entries:
        raise ArtifactValidationError("entry_limit")
    seen: set[str] = set()
    for info, normalized in zip(infos, names):
        canonical = posixpath.normpath(normalized)
        if canonical in seen:
            raise ArtifactValidationError("malformed_zip")
        seen.add(canonical)
        header = info.header_offset
        if (
            header < 0
            or header + 30 > len(file_bytes)
            or file_bytes[header : header + 4] != b"PK\x03\x04"
        ):
            raise ArtifactValidationError("malformed_zip")
        local_flags, local_method = struct.unpack_from("<HH", file_bytes, header + 6)
        if (local_flags ^ info.flag_bits) & 0x1 or local_method != info.compress_type:
            raise ArtifactValidationError("malformed_zip")
        if info.flag_bits & 0x1:
            raise ArtifactValidationError("encrypted_archive")
        if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            raise ArtifactValidationError("unsupported_compression")
        max_member = policy.get("max_member_bytes")
        if type(max_member) is not int or info.file_size > max_member:
            raise ArtifactValidationError("member_limit")
        max_expanded = policy.get("max_expanded_bytes")
        if type(max_expanded) is not int:
            raise ArtifactValidationError("expansion_limit")
        if info.file_size + _declared_expansion(infos, info) > max_expanded:
            raise ArtifactValidationError("expansion_limit")
        max_ratio = policy.get("max_compression_ratio")
        if not isinstance(max_ratio, (int, float)) or isinstance(max_ratio, bool):
            raise ArtifactValidationError("compression_ratio")
        if info.compress_size == 0:
            ratio = math.inf if info.file_size else 1.0
        else:
            ratio = info.file_size / info.compress_size
        if ratio > float(max_ratio):
            raise ArtifactValidationError("compression_ratio")


def _declared_expansion(infos: list[zipfile.ZipInfo], current: zipfile.ZipInfo) -> int:
    total = 0
    for info in infos:
        total += info.file_size
        if info is current:
            break
    return total - current.file_size


def _stream_zip_members(
    archive: zipfile.ZipFile,
    infos: list[zipfile.ZipInfo],
    policy: dict[str, object],
    file_bytes: bytes,
) -> dict[str, bytes]:
    max_member = policy["max_member_bytes"]
    max_expanded = policy["max_expanded_bytes"]
    if type(max_member) is not int or type(max_expanded) is not int:
        raise ArtifactValidationError("invalid_input")
    total_expanded = 0
    captured: dict[str, bytes] = {}
    file_count = 0
    for info in infos:
        normalized = _safe_archive_name(info.orig_filename)
        is_directory = normalized.endswith("/")
        if is_directory:
            if info.file_size != 0 or info.CRC != 0:
                raise ArtifactValidationError("malformed_zip")
        else:
            file_count += 1
        # Safety checks normalize separators, but Office parts require exact names.
        should_capture = not is_directory and info.orig_filename in {
            "[Content_Types].xml",
            "_rels/.rels",
            "word/document.xml",
            "xl/workbook.xml",
            "ppt/presentation.xml",
        }
        chunks: list[bytes] = []
        actual_size = 0
        checksum = 0

        def consume(chunk: bytes) -> None:
            nonlocal actual_size, checksum, total_expanded
            if not chunk:
                return
            if is_directory:
                raise ArtifactValidationError("malformed_zip")
            actual_size += len(chunk)
            checksum = binascii.crc32(chunk, checksum)
            if actual_size > max_member:
                raise ArtifactValidationError("member_limit")
            total_expanded += len(chunk)
            if total_expanded > max_expanded:
                raise ArtifactValidationError("expansion_limit")
            if should_capture:
                chunks.append(chunk)

        try:
            # ZipFile.open verifies the local header, filename and overlap first.
            with archive.open(info, "r"):
                header = info.header_offset
                if header < 0 or header + 30 > len(file_bytes):
                    raise ArtifactValidationError("malformed_zip")
                name_size, extra_size = struct.unpack_from(
                    "<HH", file_bytes, header + 26
                )
                start = header + 30 + name_size + extra_size
                end = start + info.compress_size
                if start > len(file_bytes) or end < start or end > len(file_bytes):
                    raise ArtifactValidationError("malformed_zip")

                if info.compress_type == zipfile.ZIP_STORED:
                    for offset in range(start, end, _MAX_READ_CHUNK):
                        consume(file_bytes[offset : min(end, offset + _MAX_READ_CHUNK)])
                else:
                    decoder = zlib.decompressobj(-zlib.MAX_WBITS)
                    offset = start
                    while offset < end:
                        next_offset = min(end, offset + _MAX_READ_CHUNK)
                        compressed = file_bytes[offset:next_offset]
                        offset = next_offset
                        while compressed:
                            chunk = decoder.decompress(compressed, _MAX_READ_CHUNK)
                            consume(chunk)
                            if decoder.eof:
                                if (
                                    decoder.unused_data
                                    or decoder.unconsumed_tail
                                    or offset != end
                                ):
                                    raise ArtifactValidationError("malformed_zip")
                                break
                            remaining = decoder.unconsumed_tail
                            if len(remaining) == len(compressed) and not chunk:
                                raise ArtifactValidationError("malformed_zip")
                            compressed = remaining
                    while not decoder.eof:
                        chunk = decoder.decompress(b"", _MAX_READ_CHUNK)
                        consume(chunk)
                        if not chunk:
                            break
                    if (
                        not decoder.eof
                        or decoder.unused_data
                        or decoder.unconsumed_tail
                    ):
                        raise ArtifactValidationError("malformed_zip")
        except ArtifactValidationError:
            raise
        except RuntimeError as error:
            if (
                "password" in str(error).casefold()
                or "encrypted" in str(error).casefold()
            ):
                raise ArtifactValidationError("encrypted_archive") from None
            raise ArtifactValidationError("malformed_zip") from None
        except (zipfile.BadZipFile, zlib.error, struct.error):
            raise ArtifactValidationError("malformed_zip") from None
        if actual_size != info.file_size:
            raise ArtifactValidationError("malformed_zip")
        if (checksum & 0xFFFFFFFF) != info.CRC:
            raise ArtifactValidationError("crc_mismatch")
        if should_capture:
            captured[info.orig_filename] = b"".join(chunks)
    if file_count == 0 or total_expanded == 0:
        raise ArtifactValidationError("empty_archive")
    return captured


def _safe_archive_name(name: str) -> str:
    if not isinstance(name, str) or not name or "\x00" in name:
        raise ArtifactValidationError("malformed_zip")
    normalized = name.replace("\\", "/")
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:/", normalized):
        raise ArtifactValidationError("malformed_zip")
    parts = normalized.split("/")
    if any(part == ".." for part in parts):
        raise ArtifactValidationError("malformed_zip")
    if any(part == "" for part in parts[:-1]):
        raise ArtifactValidationError("malformed_zip")
    if parts[-1] == ".":
        raise ArtifactValidationError("malformed_zip")
    return "/".join(parts)


def _has_office_markers(infos: list[zipfile.ZipInfo]) -> bool:
    normalized_files = {
        posixpath.normpath(normalized).casefold()
        for info in infos
        if not (normalized := _safe_archive_name(info.orig_filename)).endswith("/")
    }
    return (
        "[content_types].xml" in normalized_files and "_rels/.rels" in normalized_files
    )


def _validate_office_package(
    infos: list[zipfile.ZipInfo],
    captured: dict[str, bytes],
    extension: str,
) -> str:
    if "[Content_Types].xml" not in captured or "_rels/.rels" not in captured:
        raise ArtifactValidationError("invalid_office_package")
    content_root = _parse_xml(captured["[Content_Types].xml"])
    relationship_root = _parse_xml(captured["_rels/.rels"])
    if (
        _local_name(content_root.tag) != "Types"
        or _namespace(content_root.tag) != _CONTENT_TYPES_NAMESPACE
    ):
        raise ArtifactValidationError("invalid_office_package")
    if (
        _local_name(relationship_root.tag) != "Relationships"
        or _namespace(relationship_root.tag) != _RELATIONSHIPS_NAMESPACE
    ):
        raise ArtifactValidationError("invalid_office_package")

    main_target: str | None = None
    for relationship in relationship_root:
        if _local_name(relationship.tag) != "Relationship":
            continue
        if relationship.attrib.get("Type") in _OFFICE_RELATIONSHIP_ALIASES:
            if _namespace(
                relationship.tag
            ) != _RELATIONSHIPS_NAMESPACE or relationship.attrib.get(
                "TargetMode"
            ) not in (None, "Internal"):
                raise ArtifactValidationError("invalid_office_package")
            if main_target is not None:
                raise ArtifactValidationError("invalid_office_package")
            target = relationship.attrib.get("Target")
            if not target:
                raise ArtifactValidationError("invalid_office_package")
            main_target = _normalize_office_target(target)
    if main_target is None:
        raise ArtifactValidationError("invalid_office_package")

    content_type: str | None = None
    found_main_override = False
    for override in content_root:
        if (
            _local_name(override.tag) != "Override"
            or _namespace(override.tag) != _CONTENT_TYPES_NAMESPACE
        ):
            continue
        part_name = override.attrib.get("PartName")
        if not part_name:
            continue
        try:
            legacy_target = _normalize_office_target_legacy(part_name)
        except ArtifactValidationError:
            # Previously declarations after the first main override were not read.
            if found_main_override:
                if (
                    _has_ambiguous_office_segments(part_name)
                    and not _has_forbidden_office_target_syntax(part_name)
                    and urllib.parse.urljoin(
                        "http://package.invalid/", part_name
                    ).removeprefix("http://package.invalid/")
                    == main_target
                ):
                    raise ArtifactValidationError("invalid_office_package") from None
                continue
            raise
        if _has_ambiguous_office_segments(part_name):
            if legacy_target == main_target:
                raise ArtifactValidationError("invalid_office_package")
            continue
        if legacy_target == main_target:
            if found_main_override:
                raise ArtifactValidationError("invalid_office_package")
            found_main_override = True
            content_type = override.attrib.get("ContentType")
    kind = _office_kind_from_content_type(content_type)
    if kind is None:
        raise ArtifactValidationError("invalid_office_package")
    if extension in _OFFICE_SPECS and extension != kind:
        raise ArtifactValidationError("extension_mismatch")
    if extension == "zip":
        raise ArtifactValidationError("extension_mismatch")
    if extension in _LEGACY_EXTENSIONS:
        raise ArtifactValidationError("unsupported_legacy_format")

    spec = _OFFICE_SPECS[kind]
    if main_target != spec["main"]:
        raise ArtifactValidationError("invalid_office_package")
    main_bytes = captured.get(main_target)
    if main_bytes is None:
        raise ArtifactValidationError("invalid_office_package")
    main_root = _parse_xml(main_bytes)
    if (
        _local_name(main_root.tag) != spec["root"]
        or _namespace(main_root.tag) != spec["namespace"]
    ):
        raise ArtifactValidationError("invalid_office_package")
    if any(
        posixpath.normpath(_safe_archive_name(info.orig_filename)).casefold()
        == "word/vbaproject.bin"
        for info in infos
    ):
        raise ArtifactValidationError("unsupported_legacy_format")
    return kind


def _has_forbidden_office_target_syntax(target: str) -> bool:
    return (
        target.startswith("//")
        or re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", target) is not None
        or any(character in target for character in ("\\", "?", "#"))
        or any(unicodedata.category(character) == "Cc" for character in target)
    )


def _normalize_office_target_legacy(target: str) -> str:
    if _has_forbidden_office_target_syntax(target):
        raise ArtifactValidationError("invalid_office_package")
    normalized = posixpath.normpath(target.removeprefix("/"))
    if normalized in {"", ".", ".."} or normalized.startswith("../"):
        raise ArtifactValidationError("invalid_office_package")
    return normalized


def _has_ambiguous_office_segments(target: str) -> bool:
    path = target.removeprefix("/")
    return "//" in path or path.endswith(("/", "/.", "/.."))


def _normalize_office_target(target: str) -> str:
    normalized = _normalize_office_target_legacy(target)
    # normpath would erase empty segments and terminal directory references.
    if _has_ambiguous_office_segments(target):
        raise ArtifactValidationError("invalid_office_package")
    return normalized


def _office_kind_from_content_type(content_type: str | None) -> str | None:
    if content_type is None:
        return None
    for kind, spec in _OFFICE_SPECS.items():
        if content_type == spec["content_type"]:
            return kind
    return None


def _parse_xml(value: bytes) -> Any:
    try:
        from defusedxml import ElementTree
    except ImportError:
        raise
    try:
        return ElementTree.fromstring(value)
    except MemoryError:
        raise
    except Exception:
        raise ArtifactValidationError("invalid_xml") from None


def _local_name(tag: object) -> str:
    if not isinstance(tag, str):
        return ""
    return tag.rsplit("}", 1)[-1]


def _namespace(tag: object) -> str:
    if not isinstance(tag, str) or not tag.startswith("{") or "}" not in tag:
        return ""
    return tag[1:].split("}", 1)[0]


def _validate_text(file_bytes: bytes) -> None:
    try:
        text = file_bytes.decode("utf-8")
    except UnicodeDecodeError:
        raise ArtifactValidationError("invalid_text") from None
    for character in text:
        category = unicodedata.category(character)
        if (category == "Cc" and character not in {"\t", "\n", "\r", "\f"}) or ord(
            character
        ) == 0x7F:
            raise ArtifactValidationError("invalid_text")
    if text.lstrip("\ufeff").strip() == "":
        raise ArtifactValidationError("empty_text")


if __name__ == "__main__":
    sys.exit(main())
