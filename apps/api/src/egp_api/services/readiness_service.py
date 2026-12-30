"""Database and migration readiness assessment."""

from __future__ import annotations

from dataclasses import dataclass
from math import ceil, isfinite
import os
from pathlib import Path
import re
import sqlite3
from typing import Literal
from urllib.parse import quote

from psycopg import connect
from sqlalchemy.engine import make_url

from egp_db.db_utils import is_sqlite_url, normalize_database_url
from egp_db.migration_runner import (
    MigrationManifestError,
    MigrationManifestUnavailableError,
    load_verified_migration_digests,
)

ReadinessStatus = Literal["ready", "not_ready"]
CheckStatus = Literal["ok", "error", "unknown"]

_SHA256_HEX_RE = re.compile(r"[0-9a-f]{64}")
_MIGRATION_VERSION_RE = re.compile(r"[^\s/\\\x00-\x1f\x7f]+\.sql")


class DatabaseUnavailableError(RuntimeError):
    """Raised when the readiness probe cannot reach the configured database."""


class MigrationLedgerUnavailableError(RuntimeError):
    """Raised when the database is reachable but its migration ledger is not."""


@dataclass(frozen=True, slots=True)
class ReadinessSnapshot:
    status: ReadinessStatus
    reason: str | None
    database_status: CheckStatus
    migration_status: CheckStatus
    pending_count: int | None
    unexpected_count: int | None

    @property
    def is_ready(self) -> bool:
        return self.status == "ready"

    def to_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "status": self.status,
            "checks": {
                "database": {"status": self.database_status},
                "migrations": {
                    "status": self.migration_status,
                    "pending_count": self.pending_count,
                    "unexpected_count": self.unexpected_count,
                },
            },
        }
        if self.reason is not None:
            payload["reason"] = self.reason
        return payload


class ReadinessService:
    """Build a bounded readiness snapshot without changing database state.

    Note: ``timeout_seconds`` bounds connection establishment, lock waits,
    statement execution, and SQLite busy waits individually rather than
    enforcing a single cross-phase wall-clock timer.
    """

    def __init__(
        self,
        *,
        database_url: str,
        migrations_dir: Path | None = None,
        timeout_seconds: float = 2.0,
    ) -> None:
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or not isfinite(timeout_seconds)
            or timeout_seconds <= 0
        ):
            raise ValueError("timeout_seconds must be a finite positive number")
        self._database_url = database_url
        self._migrations_dir = migrations_dir or _default_migrations_dir()
        self._timeout_seconds = float(timeout_seconds)

    def build_readiness_snapshot(self) -> ReadinessSnapshot:
        try:
            expected_digests = load_verified_migration_digests(
                self._migrations_dir,
                require_manifest=True,
            )
        except MigrationManifestUnavailableError:
            return ReadinessSnapshot(
                status="not_ready",
                reason="migration_manifest_unavailable",
                database_status="unknown",
                migration_status="error",
                pending_count=None,
                unexpected_count=None,
            )
        except MigrationManifestError:
            return ReadinessSnapshot(
                status="not_ready",
                reason="migration_manifest_invalid",
                database_status="unknown",
                migration_status="error",
                pending_count=None,
                unexpected_count=None,
            )

        try:
            applied_rows = self._read_applied_migrations()
            applied_digests = self._validate_applied_rows(applied_rows)
        except DatabaseUnavailableError:
            return ReadinessSnapshot(
                status="not_ready",
                reason="database_unreachable",
                database_status="error",
                migration_status="unknown",
                pending_count=None,
                unexpected_count=None,
            )
        except MigrationLedgerUnavailableError:
            return ReadinessSnapshot(
                status="not_ready",
                reason="migration_ledger_unavailable",
                database_status="ok",
                migration_status="error",
                pending_count=None,
                unexpected_count=None,
            )

        expected_versions = set(expected_digests)
        applied_versions = set(applied_digests)
        pending_versions = expected_versions - applied_versions
        unexpected_versions = applied_versions - expected_versions

        has_checksum_mismatch = False
        for version, stored_digest in applied_digests.items():
            if (
                not isinstance(stored_digest, str)
                or _SHA256_HEX_RE.fullmatch(stored_digest) is None
            ):
                has_checksum_mismatch = True
                break
            expected_digest = expected_digests.get(version)
            if expected_digest is not None and stored_digest != expected_digest:
                has_checksum_mismatch = True
                break

        if has_checksum_mismatch:
            return ReadinessSnapshot(
                status="not_ready",
                reason="migration_checksum_mismatch",
                database_status="ok",
                migration_status="error",
                pending_count=len(pending_versions),
                unexpected_count=len(unexpected_versions),
            )
        if pending_versions:
            return ReadinessSnapshot(
                status="not_ready",
                reason="migrations_pending",
                database_status="ok",
                migration_status="error",
                pending_count=len(pending_versions),
                unexpected_count=len(unexpected_versions),
            )
        if unexpected_versions:
            return ReadinessSnapshot(
                status="not_ready",
                reason="migration_history_mismatch",
                database_status="ok",
                migration_status="error",
                pending_count=0,
                unexpected_count=len(unexpected_versions),
            )
        return ReadinessSnapshot(
            status="ready",
            reason=None,
            database_status="ok",
            migration_status="ok",
            pending_count=0,
            unexpected_count=0,
        )

    def _validate_applied_rows(
        self,
        rows: list[tuple[object, object]],
    ) -> dict[str, object]:
        validated: dict[str, object] = {}
        for raw_version, raw_digest in rows:
            if not isinstance(raw_version, str):
                raise MigrationLedgerUnavailableError("migration ledger version must be a string")
            if (
                _MIGRATION_VERSION_RE.fullmatch(raw_version) is None
                or Path(raw_version).name != raw_version
                or raw_version in (".", "..")
            ):
                raise MigrationLedgerUnavailableError(
                    "migration ledger contains invalid version identifier"
                )
            if raw_version in validated:
                raise MigrationLedgerUnavailableError("migration ledger contains duplicate version")
            validated[raw_version] = raw_digest
        return validated

    def _read_applied_migrations(self) -> list[tuple[object, object]]:
        if is_sqlite_url(self._database_url):
            return self._read_sqlite_applied_migrations()
        return self._read_postgres_applied_migrations()

    def _read_sqlite_applied_migrations(self) -> list[tuple[object, object]]:
        try:
            parsed_url = make_url(self._database_url)
        except Exception as exc:
            raise DatabaseUnavailableError from exc

        database_name = parsed_url.database
        if (
            parsed_url.drivername not in ("sqlite", "sqlite+pysqlite")
            or parsed_url.host is not None
            or parsed_url.port is not None
            or parsed_url.username is not None
            or parsed_url.password is not None
            or not database_name
            or database_name == ":memory:"
            or database_name.startswith("file:")
            or bool(parsed_url.query)
            or "?" in self._database_url
        ):
            raise DatabaseUnavailableError("unsupported sqlite URL for read-only probe")

        db_path = Path(database_name)
        try:
            if not db_path.is_file():
                raise DatabaseUnavailableError("sqlite database file does not exist")
            resolved_path = db_path.resolve()
        except DatabaseUnavailableError:
            raise
        except (OSError, RuntimeError, ValueError) as exc:
            raise DatabaseUnavailableError("sqlite database path is inaccessible") from exc

        timeout_milliseconds = max(1, int(self._timeout_seconds * 1_000))
        uri = f"file:{quote(resolved_path.as_posix(), safe='/')}?mode=ro"
        connection: sqlite3.Connection | None = None
        try:
            connection = sqlite3.connect(
                uri,
                uri=True,
                timeout=self._timeout_seconds,
            )
            connection.execute("PRAGMA query_only = ON")
            connection.execute(f"PRAGMA busy_timeout = {timeout_milliseconds}")
            connection.execute("SELECT 1").fetchone()
        except Exception as exc:
            if connection is not None:
                try:
                    connection.close()
                except Exception:
                    pass
            raise DatabaseUnavailableError from exc

        try:
            rows = connection.execute("SELECT version, sha256 FROM schema_migrations").fetchall()
        except Exception as exc:
            raise MigrationLedgerUnavailableError from exc
        finally:
            try:
                connection.close()
            except Exception:
                pass

        return [(row[0], row[1]) for row in rows]

    def _read_postgres_applied_migrations(self) -> list[tuple[object, object]]:
        database_url = normalize_database_url(self._database_url).replace(
            "postgresql+psycopg://",
            "postgresql://",
            1,
        )
        timeout_milliseconds = max(1, int(self._timeout_seconds * 1_000))
        try:
            connection = connect(
                database_url,
                connect_timeout=max(1, ceil(self._timeout_seconds)),
                options=(
                    f"-c statement_timeout={timeout_milliseconds} "
                    f"-c lock_timeout={timeout_milliseconds}"
                ),
            )
        except Exception as exc:
            raise DatabaseUnavailableError from exc

        try:
            try:
                connection.read_only = True
                with connection.cursor() as cursor:
                    cursor.execute("SELECT 1")
                    cursor.fetchone()
            except Exception as exc:
                raise DatabaseUnavailableError from exc
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT version, sha256 FROM schema_migrations")
                    rows = cursor.fetchall()
            except Exception as exc:
                raise MigrationLedgerUnavailableError from exc
            return [(row[0], row[1]) for row in rows]
        finally:
            try:
                connection.rollback()
            except Exception:
                pass
            try:
                connection.close()
            except Exception:
                pass


_MIGRATIONS_SUFFIX = "packages/db/src/migrations"


def resolve_migrations_dir(*, module_file: Path | str | None = None) -> Path:
    """Locate the migrations directory without assuming a fixed module depth.

    The previous implementation was `parents[5] / "packages/db/src/migrations"`,
    which silently depends on where this module happens to sit relative to the
    repository root. That is true for a source checkout and FALSE once the package
    is installed — in the runtime images the module lives under
    `<root>/.venv/lib/pythonX/site-packages/egp_api/…`, so `parents[5]` landed on
    `<root>/.venv` and `/ready` returned a permanent
    `migration_manifest_unavailable` that had nothing to do with migrations.

    So: walk up from the module looking for the directory, which handles both
    layouts and any future one, then fall back to the working directory (the
    images set WORKDIR to the app root). `EGP_MIGRATIONS_DIR` overrides everything,
    as an operator escape hatch for a layout nobody anticipated — precisely the
    class of problem this replaced.
    """

    override = os.getenv("EGP_MIGRATIONS_DIR", "").strip()
    if override:
        return Path(override)

    start = Path(module_file if module_file is not None else __file__).resolve()
    for ancestor in start.parents:
        candidate = ancestor / _MIGRATIONS_SUFFIX
        if candidate.is_dir():
            return candidate

    cwd_candidate = Path.cwd() / _MIGRATIONS_SUFFIX
    if cwd_candidate.is_dir():
        return cwd_candidate

    # Nothing found. Return the historical guess so the caller still reports
    # `migration_manifest_unavailable` rather than raising during startup.
    return start.parents[min(5, len(start.parents) - 1)] / _MIGRATIONS_SUFFIX


def _default_migrations_dir() -> Path:
    return resolve_migrations_dir()
