"""Lightweight SQL migration runner for numbered Postgres migrations."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import stat

from psycopg import connect


MIGRATION_ADVISORY_LOCK_KEY = 0x4547504D494752
DEFAULT_MAX_MIGRATION_FILES = 1_000
DEFAULT_MAX_MIGRATION_TOTAL_BYTES = 64 * 1024 * 1024
DEFAULT_MAX_MANIFEST_BYTES = 1 * 1024 * 1024


class MigrationLockUnavailableError(RuntimeError):
    """Raised when another migration runner owns the session advisory lock."""


class MigrationManifestError(RuntimeError):
    """Raised when the migration manifest is missing or does not attest the files."""


class MigrationManifestUnavailableError(MigrationManifestError):
    """Raised when the migration directory is missing, unreadable, or empty."""


class MigrationChecksumMismatchError(RuntimeError):
    """Raised when applied migration history does not match the current migration files."""


@dataclass(frozen=True)
class MigrationRunResult:
    applied_versions: list[str]
    pending_versions: list[str]


def _psycopg_database_url(database_url: str) -> str:
    if database_url.startswith("postgresql+psycopg://"):
        return database_url.replace("postgresql+psycopg://", "postgresql://", 1)
    return database_url


def list_migration_files(migrations_dir: Path) -> list[Path]:
    return sorted(
        path
        for path in Path(migrations_dir).iterdir()
        if path.is_file() and path.suffix == ".sql"
    )


_MANIFEST_ENTRY_RE = re.compile(
    r"(?P<digest>[0-9a-f]{64})  (?P<name>[^\s/\\\x00-\x1f\x7f]+\.sql)"
)


def _read_regular_file_bytes(
    path: Path,
    *,
    max_bytes: int,
    label: str,
    size_error_message: str,
) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as error:
        raise MigrationManifestError(f"could not read {label}") from error

    try:
        file_stat = os.fstat(fd)
        if not stat.S_ISREG(file_stat.st_mode):
            raise MigrationManifestError(
                f"migration entry is not a regular file: {label}"
            )
        if file_stat.st_size > max_bytes:
            raise MigrationManifestError(size_error_message)
        if hasattr(os, "set_blocking"):
            os.set_blocking(fd, True)
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            data = handle.read(max_bytes + 1)
    except MigrationManifestError:
        raise
    except OSError as error:
        raise MigrationManifestError(f"could not read {label}") from error
    finally:
        if fd >= 0:
            os.close(fd)

    if len(data) > max_bytes:
        raise MigrationManifestError(size_error_message)
    return data


def _validate_manifest_bytes(
    *,
    manifest_bytes: bytes,
    migration_digests: dict[str, str],
) -> None:
    try:
        manifest_text = manifest_bytes.decode("utf-8")
    except UnicodeDecodeError as error:
        raise MigrationManifestError(
            "could not read migration manifest: manifest.sha256"
        ) from error

    if not manifest_text or "\r" in manifest_text or not manifest_text.endswith("\n"):
        raise MigrationManifestError(
            "invalid migration manifest format: manifest.sha256"
        )

    lines = manifest_text[:-1].split("\n")

    manifest_digests: dict[str, str] = {}
    ordered_names: list[str] = []
    for line_number, line in enumerate(lines, start=1):
        if not line:
            raise MigrationManifestError(
                f"invalid migration manifest entry at line {line_number}: "
                "blank lines are not allowed"
            )
        match = _MANIFEST_ENTRY_RE.fullmatch(line)
        if match is None:
            raise MigrationManifestError(
                f"invalid migration manifest entry at line {line_number}: "
                "expected digest, two spaces, and a safe .sql name"
            )
        name = match.group("name")
        if Path(name).name != name or name in (".", ".."):
            raise MigrationManifestError(
                f"migration manifest contains an unsafe name: {name}"
            )
        if name in manifest_digests:
            raise MigrationManifestError(
                f"duplicate migration name in manifest: {name}"
            )
        ordered_names.append(name)
        manifest_digests[name] = match.group("digest")

    if not manifest_digests:
        raise MigrationManifestError("migration manifest is empty: manifest.sha256")

    if ordered_names != sorted(ordered_names):
        raise MigrationManifestError(
            "migration manifest entries must be in canonical sorted order"
        )

    migration_names = set(migration_digests)
    manifest_names = set(manifest_digests)
    extra_names = sorted(manifest_names - migration_names)
    if extra_names:
        raise MigrationManifestError(
            f"migration manifest contains unknown name: {extra_names[0]}"
        )
    missing_names = sorted(migration_names - manifest_names)
    if missing_names:
        raise MigrationManifestError(
            f"migration manifest is missing name: {missing_names[0]}"
        )

    for name, expected_digest in manifest_digests.items():
        if migration_digests[name] != expected_digest:
            raise MigrationManifestError(
                f"migration manifest digest mismatch for name: {name}"
            )


def _load_migration_snapshot(
    migrations_dir: Path,
    *,
    require_manifest: bool,
    max_files: int = DEFAULT_MAX_MIGRATION_FILES,
    max_total_bytes: int = DEFAULT_MAX_MIGRATION_TOTAL_BYTES,
) -> tuple[list[Path], dict[str, bytes], dict[str, str]]:
    if isinstance(max_files, bool) or not isinstance(max_files, int) or max_files <= 0:
        raise ValueError("max_files must be a positive integer")
    if (
        isinstance(max_total_bytes, bool)
        or not isinstance(max_total_bytes, int)
        or max_total_bytes <= 0
    ):
        raise ValueError("max_total_bytes must be a positive integer")

    migrations_dir = Path(migrations_dir)
    try:
        entries = list(migrations_dir.iterdir())
    except OSError as error:
        raise MigrationManifestUnavailableError(
            "migration directory is unavailable"
        ) from error

    manifest_entry: Path | None = None
    migration_files: list[Path] = []
    for entry in entries:
        if entry.name == "manifest.sha256":
            try:
                entry_stat = entry.lstat()
            except OSError as error:
                raise MigrationManifestError(
                    "could not inspect migration manifest: manifest.sha256"
                ) from error
            if stat.S_ISLNK(entry_stat.st_mode):
                raise MigrationManifestError(
                    "migration manifest must not be a symlink: manifest.sha256"
                )
            if not stat.S_ISREG(entry_stat.st_mode):
                raise MigrationManifestError(
                    "migration manifest is not a regular file: manifest.sha256"
                )
            manifest_entry = entry
        elif entry.suffix == ".sql":
            try:
                entry_stat = entry.lstat()
            except OSError as error:
                raise MigrationManifestError(
                    f"could not inspect migration file: {entry.name}"
                ) from error
            if stat.S_ISLNK(entry_stat.st_mode):
                raise MigrationManifestError(
                    f"migration file must not be a symlink: {entry.name}"
                )
            if not stat.S_ISREG(entry_stat.st_mode):
                raise MigrationManifestError(
                    f"migration file is not a regular file: {entry.name}"
                )
            migration_files.append(entry)

    migration_files.sort(key=lambda path: path.name)

    if not migration_files and manifest_entry is None:
        raise MigrationManifestUnavailableError(
            "migration directory contains no migration files or manifest"
        )

    if len(migration_files) > max_files:
        raise MigrationManifestError(
            f"migration file count exceeds limit ({max_files})"
        )

    migration_payloads: dict[str, bytes] = {}
    remaining_bytes = max_total_bytes
    for migration_file in migration_files:
        payload = _read_regular_file_bytes(
            migration_file,
            max_bytes=remaining_bytes,
            label=migration_file.name,
            size_error_message="migration payload size exceeds limit",
        )
        remaining_bytes -= len(payload)
        migration_payloads[migration_file.name] = payload

    migration_digests = {
        name: hashlib.sha256(payload).hexdigest()
        for name, payload in migration_payloads.items()
    }

    if manifest_entry is None:
        if require_manifest:
            raise MigrationManifestError(
                "migration manifest is required but missing: manifest.sha256"
            )
        return migration_files, migration_payloads, migration_digests

    manifest_bytes = _read_regular_file_bytes(
        manifest_entry,
        max_bytes=DEFAULT_MAX_MANIFEST_BYTES,
        label=manifest_entry.name,
        size_error_message="migration manifest size exceeds limit",
    )
    _validate_manifest_bytes(
        manifest_bytes=manifest_bytes,
        migration_digests=migration_digests,
    )
    return migration_files, migration_payloads, migration_digests


def _load_migration_payloads(
    migrations_dir: Path,
    migration_files: list[Path],
    *,
    require_manifest: bool,
) -> tuple[dict[str, bytes], dict[str, str]]:
    del migration_files
    _, migration_payloads, migration_digests = _load_migration_snapshot(
        migrations_dir,
        require_manifest=require_manifest,
    )
    return migration_payloads, migration_digests


def load_verified_migration_digests(
    migrations_dir: Path,
    *,
    require_manifest: bool = True,
    max_files: int = DEFAULT_MAX_MIGRATION_FILES,
    max_total_bytes: int = DEFAULT_MAX_MIGRATION_TOTAL_BYTES,
) -> dict[str, str]:
    """Return verified filename -> SHA-256 digests using a single directory snapshot."""

    _, _, migration_digests = _load_migration_snapshot(
        Path(migrations_dir),
        require_manifest=require_manifest,
        max_files=max_files,
        max_total_bytes=max_total_bytes,
    )
    return migration_digests


def apply_migrations(
    *,
    database_url: str,
    migrations_dir: Path,
    require_manifest: bool = False,
) -> MigrationRunResult:
    database_url = _psycopg_database_url(database_url)
    migrations_dir = Path(migrations_dir)
    migration_files, migration_payloads, migration_digests = _load_migration_snapshot(
        migrations_dir,
        require_manifest=require_manifest,
    )

    lock_acquired = False
    primary_exception: BaseException | None = None
    with connect(database_url) as connection:
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_try_advisory_lock(%s)",
                    (MIGRATION_ADVISORY_LOCK_KEY,),
                )
                lock_acquired = bool(cursor.fetchone()[0])
            if not lock_acquired:
                raise MigrationLockUnavailableError(
                    "another migration runner holds the database lock"
                )

            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS schema_migrations (
                        version TEXT PRIMARY KEY,
                        applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        sha256 TEXT
                    )
                    """
                )
                cursor.execute(
                    "ALTER TABLE schema_migrations ADD COLUMN IF NOT EXISTS sha256 TEXT"
                )
            connection.commit()

            with connection.cursor() as cursor:
                cursor.execute("SELECT version, sha256 FROM schema_migrations")
                applied_rows = [(str(row[0]), row[1]) for row in cursor.fetchall()]

            migration_names = set(migration_digests)
            missing_migration_names = sorted(
                {version for version, _ in applied_rows} - migration_names
            )
            if missing_migration_names:
                raise MigrationChecksumMismatchError(
                    "applied migration is missing from the current manifest: "
                    + missing_migration_names[0]
                )

            legacy_versions: list[str] = []
            for version, stored_digest in applied_rows:
                expected_digest = migration_digests[version]
                if stored_digest is None:
                    legacy_versions.append(version)
                elif stored_digest != expected_digest:
                    raise MigrationChecksumMismatchError(
                        f"applied migration checksum mismatch for version: {version}"
                    )

            if legacy_versions:
                with connection.cursor() as cursor:
                    for version in legacy_versions:
                        cursor.execute(
                            "UPDATE schema_migrations SET sha256 = %s WHERE version = %s",
                            (migration_digests[version], version),
                        )
                connection.commit()

            pending_files = [
                path
                for path in migration_files
                if path.name not in {version for version, _ in applied_rows}
            ]
            pending_versions = [path.name for path in pending_files]

            for migration_file in pending_files:
                with connection.cursor() as cursor:
                    cursor.execute(
                        migration_payloads[migration_file.name].decode("utf-8")
                    )
                    cursor.execute(
                        "INSERT INTO schema_migrations (version, sha256) VALUES (%s, %s)",
                        (migration_file.name, migration_digests[migration_file.name]),
                    )
                connection.commit()
        except BaseException as error:
            primary_exception = error
            raise
        finally:
            if lock_acquired:
                try:
                    connection.rollback()
                    with connection.cursor() as cursor:
                        cursor.execute(
                            "SELECT pg_advisory_unlock(%s)",
                            (MIGRATION_ADVISORY_LOCK_KEY,),
                        )
                        lock_released = bool(cursor.fetchone()[0])
                    if not lock_released:
                        raise RuntimeError("migration advisory lock was not held")
                except BaseException:
                    if primary_exception is None:
                        raise

    return MigrationRunResult(
        applied_versions=pending_versions,
        pending_versions=[],
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database-url", required=True)
    parser.add_argument("--migrations-dir", required=True, type=Path)
    return parser


def main() -> int:
    args = _build_parser().parse_args()
    result = apply_migrations(
        database_url=args.database_url,
        migrations_dir=args.migrations_dir,
        require_manifest=True,
    )
    print(
        f"Applied {len(result.applied_versions)} migration(s): "
        + (", ".join(result.applied_versions) if result.applied_versions else "none")
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
