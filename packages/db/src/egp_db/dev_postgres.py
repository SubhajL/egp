"""Local development helpers for running a temporary PostgreSQL cluster."""

from __future__ import annotations

import base64
from collections.abc import Callable, Iterator, Mapping
import contextlib
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
from typing import Any, Literal
from urllib.parse import quote
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg import Connection, connect, sql

from egp_api.main import create_app
from egp_db.migration_runner import apply_migrations
from egp_db.repositories.project_repo import (
    build_project_upsert_record,
    create_project_repository,
)
from egp_db.repositories.run_repo import create_run_repository
from egp_shared_types.enums import ProcurementType, ProjectState

DEFAULT_LOCAL_DEV_POSTGRES_HOST = "127.0.0.1"
DEFAULT_LOCAL_DEV_POSTGRES_PORT = 55_432
DEFAULT_LOCAL_DEV_POSTGRES_USER = "egp"
DEFAULT_LOCAL_DEV_POSTGRES_DATABASE = "egp"
LOCAL_PHASE1_SMOKE_PAYMENT_CALLBACK_SECRET = (
    "local-phase1-postgres-smoke-callback-secret"
)
REQUIRED_POSTGRES_MAJOR_VERSION = 15
POSTGRES_CORE_BINARIES: tuple[str, ...] = ("initdb", "pg_ctl", "psql", "postgres")
POSTGRES_BACKUP_BINARIES: tuple[str, ...] = ("pg_dump", "pg_restore")
DEFAULT_SOCKET_PORT = 5432
DEFAULT_TCP_BIND_ATTEMPTS = 5
DEFAULT_STARTUP_TIMEOUT_SECONDS = 15.0

_PG_VERSION_RE = re.compile(r"\(PostgreSQL\)\s+(\d+)(?:\.\d+)?")
_BIND_CONFLICT_PATTERNS: tuple[str, ...] = (
    "address already in use",
    "could not bind ipv4 address",
    "could not bind ipv6 address",
    "could not create any tcp/ip sockets",
    "is another postmaster already running",
)
_HOSTILE_PG_ENV_VARS: tuple[str, ...] = (
    "PGHOST",
    "PGHOSTADDR",
    "PGPORT",
    "PGUSER",
    "PGDATABASE",
    "PGDATA",
    "PGPASSWORD",
    "PGPASSFILE",
    "PGSERVICE",
    "PGSERVICEFILE",
    "PGOPTIONS",
    "PGSSLMODE",
)


class PostgresTargetError(RuntimeError):
    """Base error for unavailable, mismatched, or isolated PostgreSQL test targets."""


class PostgresBinaryUnavailableError(PostgresTargetError):
    """Raised when required PostgreSQL binaries are missing or not executable."""


class PostgresVersionMismatchError(PostgresTargetError):
    """Raised when a PostgreSQL binary or server does not match the required major version."""


class PostgresStartupIsolationError(PostgresTargetError):
    """Raised when a disposable cluster fails bind isolation, identity verification, or startup."""


_ENV_GUARD_LOCK = threading.Lock()
_LIBPQ_SERVICE_ENV_VARS: tuple[str, ...] = ("PGSERVICE", "PGSERVICEFILE")


@contextlib.contextmanager
def _without_pgservice_env() -> Iterator[None]:
    """Temporarily mask PGSERVICE/PGSERVICEFILE around libpq connect calls when set."""
    if not any(name in os.environ for name in _LIBPQ_SERVICE_ENV_VARS):
        yield
        return
    with _ENV_GUARD_LOCK:
        saved = {
            name: os.environ.pop(name)
            for name in _LIBPQ_SERVICE_ENV_VARS
            if name in os.environ
        }
        try:
            yield
        finally:
            os.environ.update(saved)


def _sanitized_pg_env(
    extra: Mapping[str, str] | None = None,
    *,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    source = os.environ if base_env is None else base_env
    cleaned = {k: v for k, v in source.items() if k not in _HOSTILE_PG_ENV_VARS}
    if extra:
        cleaned.update(extra)
    return cleaned


def _psycopg_url(database_url: str) -> str:
    if database_url.startswith("postgresql+psycopg://"):
        return database_url.replace("postgresql+psycopg://", "postgresql://", 1)
    return database_url


def _parse_postgres_major_version(version_output: str) -> int | None:
    match = _PG_VERSION_RE.search(version_output)
    if match is None:
        return None
    return int(match.group(1))


def _find_binary(name: str, *, bin_dir: Path | None = None) -> Path | None:
    explicit_dir = bin_dir
    if explicit_dir is None:
        env_bin_dir = os.environ.get("EGP_POSTGRES_BIN_DIR", "").strip()
        if env_bin_dir:
            explicit_dir = Path(env_bin_dir)
    if explicit_dir is not None:
        candidate = explicit_dir / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
        return None
    resolved = shutil.which(name)
    return Path(resolved) if resolved is not None else None


def probe_postgres_binary_major(
    binary_path: Path,
    *,
    timeout_seconds: float = 10.0,
) -> int:
    """Return the PostgreSQL major version reported by ``binary_path --version``."""
    candidate = Path(binary_path)
    if not candidate.is_file() or not os.access(candidate, os.X_OK):
        raise PostgresBinaryUnavailableError(
            f"PostgreSQL binary is missing or not executable: {candidate}"
        )
    try:
        completed = subprocess.run(
            [str(candidate), "--version"],
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            env=_sanitized_pg_env(),
        )
    except subprocess.TimeoutExpired as exc:
        raise PostgresBinaryUnavailableError(
            f"Timed out probing PostgreSQL binary version: {candidate}"
        ) from exc
    except OSError as exc:
        raise PostgresBinaryUnavailableError(
            f"Failed to execute PostgreSQL binary {candidate}: {exc}"
        ) from exc
    output = f"{completed.stdout}\n{completed.stderr}".strip()
    if completed.returncode != 0:
        raise PostgresBinaryUnavailableError(
            f"PostgreSQL binary {candidate} exited {completed.returncode} on --version: {output}"
        )
    major = _parse_postgres_major_version(output)
    if major is None:
        raise PostgresVersionMismatchError(
            f"Unable to parse PostgreSQL major version from {candidate} --version: {output!r}"
        )
    return major


def resolve_postgres_binaries(
    *,
    required_major: int = REQUIRED_POSTGRES_MAJOR_VERSION,
    include_backup: bool = False,
    bin_dir: Path | None = None,
) -> dict[str, Path]:
    """Resolve and version-verify a coherent PostgreSQL binary set."""
    required_names = (
        (*POSTGRES_CORE_BINARIES, *POSTGRES_BACKUP_BINARIES)
        if include_backup
        else POSTGRES_CORE_BINARIES
    )
    resolved: dict[str, Path] = {}
    missing: list[str] = []
    for name in required_names:
        found = _find_binary(name, bin_dir=bin_dir)
        if found is None:
            missing.append(name)
        else:
            resolved[name] = found
    if missing:
        hint = (
            f" in EGP_POSTGRES_BIN_DIR={bin_dir or os.environ.get('EGP_POSTGRES_BIN_DIR')}"
            if (
                bin_dir is not None
                or os.environ.get("EGP_POSTGRES_BIN_DIR", "").strip()
            )
            else " on PATH"
        )
        raise PostgresBinaryUnavailableError(
            f"Missing PostgreSQL {required_major} binaries ({', '.join(missing)}){hint}."
        )
    for name, binary_path in resolved.items():
        actual_major = probe_postgres_binary_major(binary_path)
        if actual_major != required_major:
            raise PostgresVersionMismatchError(
                f"PostgreSQL binary '{name}' at {binary_path} reports major version "
                f"{actual_major}; required PostgreSQL {required_major}."
            )
    return resolved


def is_postgres_tests_required(env: Mapping[str, str] | None = None) -> bool:
    """Return True when mandatory real-PostgreSQL qualification mode is active."""
    source = os.environ if env is None else env
    raw = source.get("EGP_REQUIRE_POSTGRES_TESTS", "").strip().lower()
    return raw in {"1", "true", "yes"}


def postgres_binaries_available(
    *,
    required_major: int = REQUIRED_POSTGRES_MAJOR_VERSION,
    strict: bool | None = None,
    bin_dir: Path | None = None,
) -> bool:
    """Check whether required PG15 server/client binaries are available.

    When mandatory mode (``EGP_REQUIRE_POSTGRES_TESTS=1`` or ``strict=True``) is
    active, unavailable or wrong-major binaries raise ``PostgresTargetError``
    rather than allowing tests to silently return or skip.
    """
    enforce = is_postgres_tests_required() if strict is None else strict
    try:
        resolve_postgres_binaries(
            required_major=required_major,
            include_backup=False,
            bin_dir=bin_dir,
        )
        return True
    except PostgresTargetError:
        if enforce:
            raise
        return False


def postgres_backup_binaries_available(
    *,
    required_major: int = REQUIRED_POSTGRES_MAJOR_VERSION,
    strict: bool | None = None,
    bin_dir: Path | None = None,
) -> bool:
    """Check whether required PG15 backup binaries (pg_dump/pg_restore) are available."""
    enforce = is_postgres_tests_required() if strict is None else strict
    try:
        missing: list[str] = []
        resolved: dict[str, Path] = {}
        for name in POSTGRES_BACKUP_BINARIES:
            found = _find_binary(name, bin_dir=bin_dir)
            if found is None:
                missing.append(name)
            else:
                resolved[name] = found
        if missing:
            raise PostgresBinaryUnavailableError(
                f"Missing PostgreSQL {required_major} backup binaries ({', '.join(missing)})."
            )
        for name, binary_path in resolved.items():
            actual_major = probe_postgres_binary_major(binary_path)
            if actual_major != required_major:
                raise PostgresVersionMismatchError(
                    f"PostgreSQL backup binary '{name}' at {binary_path} reports major "
                    f"version {actual_major}; required PostgreSQL {required_major}."
                )
        return True
    except PostgresTargetError:
        if enforce:
            raise
        return False


def require_postgres_target(
    *,
    required: bool | None = None,
    require_backup_binaries: bool = False,
    required_major: int = REQUIRED_POSTGRES_MAJOR_VERSION,
    bin_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Path] | None:
    """Resolve the explicit disposable PG15 binary target.

    Returns the resolved binary map when ready. When unavailable or wrong-major:
    raises ``PostgresTargetError`` if mandatory, or returns ``None`` for an
    honest local optional skip.
    """
    enforce = is_postgres_tests_required(env) if required is None else required
    try:
        return resolve_postgres_binaries(
            required_major=required_major,
            include_backup=require_backup_binaries,
            bin_dir=bin_dir,
        )
    except PostgresTargetError:
        if enforce:
            raise
        return None


def verify_postgres_server_major(
    database_url: str,
    *,
    required_major: int = REQUIRED_POSTGRES_MAJOR_VERSION,
) -> int:
    """Verify the actual running PostgreSQL server reports ``required_major``."""
    try:
        with (
            _without_pgservice_env(),
            connect(_psycopg_url(database_url), connect_timeout=5) as connection,
            connection.cursor() as cursor,
        ):
            cursor.execute("SHOW server_version_num")
            raw_num = str(cursor.fetchone()[0]).strip()
    except Exception as exc:
        raise PostgresTargetError(
            "Unable to verify running PostgreSQL server major version."
        ) from exc
    if not raw_num.isdigit():
        raise PostgresVersionMismatchError(
            f"Unexpected server_version_num from PostgreSQL server: {raw_num!r}"
        )
    actual_major = int(raw_num) // 10_000
    if actual_major != required_major:
        raise PostgresVersionMismatchError(
            f"Running PostgreSQL server reports major version {actual_major} "
            f"(server_version_num={raw_num}); required PostgreSQL {required_major}."
        )
    return actual_major


def resolve_ci_postgres_contract_url(
    *,
    required: bool | None = None,
    required_major: int = REQUIRED_POSTGRES_MAJOR_VERSION,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Resolve and verify the provisioned CI ``DATABASE_URL`` contract target.

    Returns ``None`` when ``EGP_CI_POSTGRES_CONTRACT`` is not enabled and
    ``required`` is not True (caller skips honestly). When enabled/required,
    validates that ``DATABASE_URL`` is present and serves PostgreSQL 15.
    """
    source = os.environ if env is None else env
    enabled = source.get("EGP_CI_POSTGRES_CONTRACT", "").strip() == "1"
    enforce = enabled if required is None else required
    if not enforce:
        return None
    database_url = source.get("DATABASE_URL", "").strip()
    if not database_url:
        raise PostgresTargetError(
            "DATABASE_URL is required when EGP_CI_POSTGRES_CONTRACT=1."
        )
    verify_postgres_server_major(database_url, required_major=required_major)
    return database_url


def _create_phase1_smoke_app(*, artifact_root: Path, database_url: str) -> FastAPI:
    return create_app(
        artifact_root=artifact_root,
        database_url=database_url,
        auth_required=False,
        payment_callback_secret=LOCAL_PHASE1_SMOKE_PAYMENT_CALLBACK_SECRET,
        background_runtime_mode="external",
    )


def _find_free_port() -> int:
    with contextlib.closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        return int(sock.getsockname()[1])


@dataclass(frozen=True, slots=True)
class LocalDevPostgresConfig:
    root_dir: Path
    host: str = DEFAULT_LOCAL_DEV_POSTGRES_HOST
    port: int = DEFAULT_LOCAL_DEV_POSTGRES_PORT
    user: str = DEFAULT_LOCAL_DEV_POSTGRES_USER
    database_name: str = DEFAULT_LOCAL_DEV_POSTGRES_DATABASE

    @property
    def data_dir(self) -> Path:
        return self.root_dir / "data"

    @property
    def log_path(self) -> Path:
        return self.root_dir / "postgres.log"

    @property
    def postgres_url(self) -> str:
        return f"postgresql://{self.user}@{self.host}:{self.port}/postgres"

    @property
    def database_url(self) -> str:
        return f"postgresql://{self.user}@{self.host}:{self.port}/{self.database_name}"


def build_local_dev_postgres_config(
    *,
    repo_root: Path,
    root_dir: Path | None = None,
    host: str = DEFAULT_LOCAL_DEV_POSTGRES_HOST,
    port: int = DEFAULT_LOCAL_DEV_POSTGRES_PORT,
    user: str = DEFAULT_LOCAL_DEV_POSTGRES_USER,
    database_name: str = DEFAULT_LOCAL_DEV_POSTGRES_DATABASE,
) -> LocalDevPostgresConfig:
    resolved_repo_root = Path(repo_root).resolve()
    resolved_root_dir = (
        Path(root_dir).resolve()
        if root_dir is not None
        else resolved_repo_root / ".data" / "local-postgres"
    )
    return LocalDevPostgresConfig(
        root_dir=resolved_root_dir,
        host=host,
        port=port,
        user=user,
        database_name=database_name,
    )


def _persistent_cluster_initialized(config: LocalDevPostgresConfig) -> bool:
    return (config.data_dir / "PG_VERSION").exists()


def _persistent_cluster_running(config: LocalDevPostgresConfig) -> bool:
    if not _persistent_cluster_initialized(config):
        return False
    pg_ctl = _find_binary("pg_ctl")
    if pg_ctl is None:
        return False
    result = subprocess.run(
        [str(pg_ctl), "-D", str(config.data_dir), "status"],
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    return result.returncode == 0


def get_local_dev_postgres_status(
    *,
    repo_root: Path,
    root_dir: Path | None = None,
    host: str = DEFAULT_LOCAL_DEV_POSTGRES_HOST,
    port: int = DEFAULT_LOCAL_DEV_POSTGRES_PORT,
    user: str = DEFAULT_LOCAL_DEV_POSTGRES_USER,
    database_name: str = DEFAULT_LOCAL_DEV_POSTGRES_DATABASE,
) -> dict[str, object]:
    config = build_local_dev_postgres_config(
        repo_root=repo_root,
        root_dir=root_dir,
        host=host,
        port=port,
        user=user,
        database_name=database_name,
    )
    return {
        "root_dir": str(config.root_dir),
        "data_dir": str(config.data_dir),
        "log_path": str(config.log_path),
        "host": config.host,
        "port": config.port,
        "user": config.user,
        "database_name": config.database_name,
        "postgres_url": config.postgres_url,
        "database_url": config.database_url,
        "initialized": _persistent_cluster_initialized(config),
        "running": _persistent_cluster_running(config),
    }


def _require_persistent_dev_binaries() -> None:
    missing = [
        name for name in ("initdb", "pg_ctl", "psql") if _find_binary(name) is None
    ]
    if missing:
        raise PostgresBinaryUnavailableError(
            "PostgreSQL binaries are required on PATH (expected initdb, pg_ctl, and psql; "
            f"missing: {', '.join(missing)})."
        )


def _require_postgres_binaries() -> None:
    _require_persistent_dev_binaries()


def _create_database_if_missing(config: LocalDevPostgresConfig) -> None:
    with connect(config.postgres_url) as connection:
        connection.autocommit = True
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT 1 FROM pg_database WHERE datname = %s",
                (config.database_name,),
            )
            if cursor.fetchone() is None:
                cursor.execute(f'CREATE DATABASE "{config.database_name}"')


def ensure_local_dev_postgres_ready(
    *,
    repo_root: Path,
    migrations_dir: Path,
    root_dir: Path | None = None,
    host: str = DEFAULT_LOCAL_DEV_POSTGRES_HOST,
    port: int = DEFAULT_LOCAL_DEV_POSTGRES_PORT,
    user: str = DEFAULT_LOCAL_DEV_POSTGRES_USER,
    database_name: str = DEFAULT_LOCAL_DEV_POSTGRES_DATABASE,
) -> dict[str, object]:
    _require_postgres_binaries()
    config = build_local_dev_postgres_config(
        repo_root=repo_root,
        root_dir=root_dir,
        host=host,
        port=port,
        user=user,
        database_name=database_name,
    )
    config.root_dir.mkdir(parents=True, exist_ok=True)
    if not _persistent_cluster_initialized(config):
        subprocess.run(
            [
                str(_find_binary("initdb")),
                "-D",
                str(config.data_dir),
                "-A",
                "trust",
                "-U",
                config.user,
                "--no-locale",
                "-E",
                "UTF8",
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    if not _persistent_cluster_running(config):
        subprocess.run(
            [
                str(_find_binary("pg_ctl")),
                "-D",
                str(config.data_dir),
                "-l",
                str(config.log_path),
                "-o",
                f"-F -p {config.port} -c listen_addresses={config.host}",
                "-w",
                "start",
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    _create_database_if_missing(config)
    apply_migrations(
        database_url=config.database_url, migrations_dir=Path(migrations_dir)
    )
    status = get_local_dev_postgres_status(
        repo_root=repo_root,
        root_dir=config.root_dir,
        host=config.host,
        port=config.port,
        user=config.user,
        database_name=config.database_name,
    )
    status["migrations_dir"] = str(Path(migrations_dir))
    return status


def stop_local_dev_postgres(
    *,
    repo_root: Path,
    root_dir: Path | None = None,
    host: str = DEFAULT_LOCAL_DEV_POSTGRES_HOST,
    port: int = DEFAULT_LOCAL_DEV_POSTGRES_PORT,
    user: str = DEFAULT_LOCAL_DEV_POSTGRES_USER,
    database_name: str = DEFAULT_LOCAL_DEV_POSTGRES_DATABASE,
) -> dict[str, object]:
    config = build_local_dev_postgres_config(
        repo_root=repo_root,
        root_dir=root_dir,
        host=host,
        port=port,
        user=user,
        database_name=database_name,
    )
    if _persistent_cluster_running(config):
        _require_postgres_binaries()
        subprocess.run(
            [
                str(_find_binary("pg_ctl")),
                "-D",
                str(config.data_dir),
                "-w",
                "stop",
                "-m",
                "fast",
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    return get_local_dev_postgres_status(
        repo_root=repo_root,
        root_dir=config.root_dir,
        host=config.host,
        port=config.port,
        user=config.user,
        database_name=config.database_name,
    )


@dataclass
class TempPostgresCluster:
    root_dir: Path | None = None
    user: str = "egp"
    transport: Literal["socket", "tcp"] | None = None
    required_major: int = REQUIRED_POSTGRES_MAJOR_VERSION
    max_bind_attempts: int = DEFAULT_TCP_BIND_ATTEMPTS
    port_allocator: Callable[[], int] = _find_free_port
    bin_dir: Path | None = None
    startup_timeout_seconds: float = DEFAULT_STARTUP_TIMEOUT_SECONDS
    _tempdir: tempfile.TemporaryDirectory[str] | None = field(
        default=None, init=False, repr=False
    )
    _owned_cluster_dir: Path = field(init=False, repr=False)
    _socket_dir: Path = field(init=False, repr=False)
    _cluster_id: str = field(init=False, repr=False)
    _data_dir: Path = field(init=False, repr=False)
    _log_path: Path = field(init=False, repr=False)
    _port: int | None = field(default=None, init=False, repr=False)
    _process: subprocess.Popen[str] | None = field(default=None, init=False, repr=False)
    _log_handle: object | None = field(default=None, init=False, repr=False)
    _binaries: dict[str, Path] | None = field(default=None, init=False, repr=False)
    _server_major_version: int | None = field(default=None, init=False, repr=False)
    _started: bool = field(default=False, init=False, repr=False)

    def __post_init__(self) -> None:
        raw_transport = (
            self.transport
            if self.transport is not None
            else os.environ.get("EGP_POSTGRES_TEST_TRANSPORT", "socket").strip().lower()
            or "socket"
        )
        if raw_transport not in {"socket", "tcp"}:
            raise ValueError(
                f"Unsupported TempPostgresCluster transport: {raw_transport!r} "
                "(expected 'socket' or 'tcp')."
            )
        self.transport = raw_transport  # type: ignore[assignment]
        if self.max_bind_attempts < 1:
            raise ValueError("max_bind_attempts must be >= 1")
        if self.startup_timeout_seconds <= 0:
            raise ValueError("startup_timeout_seconds must be > 0")

        self._cluster_id = f"egp-tmp-{uuid4().hex[:16]}"
        if self.root_dir is None:
            self._tempdir = tempfile.TemporaryDirectory(prefix="egp-postgres-")
            self._owned_cluster_dir = Path(self._tempdir.name).resolve()
            self.root_dir = self._owned_cluster_dir
        else:
            caller_root = Path(self.root_dir).resolve()
            caller_root.mkdir(parents=True, exist_ok=True)
            self._owned_cluster_dir = caller_root / f"cluster-{uuid4().hex[:12]}"
            self._owned_cluster_dir.mkdir(parents=True, exist_ok=True)

        # Keep socket dir short under /tmp so macOS 104-byte AF_UNIX limit is never hit.
        self._socket_dir = Path(
            tempfile.mkdtemp(prefix="egp-pgs-", dir="/tmp")
        ).resolve()
        os.chmod(self._socket_dir, 0o700)

        self._data_dir = self._owned_cluster_dir / "data"
        self._log_path = self._owned_cluster_dir / "postgres.log"

    @property
    def cluster_id(self) -> str:
        return self._cluster_id

    @property
    def owned_cluster_dir(self) -> Path:
        return self._owned_cluster_dir

    @property
    def socket_dir(self) -> Path:
        return self._socket_dir

    @property
    def server_major_version(self) -> int | None:
        return self._server_major_version

    @property
    def port(self) -> int | None:
        return self._port

    @property
    def postgres_url(self) -> str:
        return self.database_url("postgres")

    def database_url(self, database_name: str) -> str:
        if self.transport == "socket":
            encoded_socket = quote(str(self._socket_dir), safe="/")
            return (
                f"postgresql://{self.user}@/{database_name}"
                f"?host={encoded_socket}&port={DEFAULT_SOCKET_PORT}&hostaddr=&options="
            )
        if self._port is None:
            raise PostgresStartupIsolationError(
                "TCP TempPostgresCluster has no bound port yet; call start() first."
            )
        return (
            f"postgresql://{self.user}@127.0.0.1:{self._port}/{database_name}"
            "?hostaddr=127.0.0.1&sslmode=disable&options="
        )

    def _read_log_tail(self, max_chars: int = 1200) -> str:
        if not self._log_path.is_file():
            return ""
        content = self._log_path.read_text(encoding="utf-8", errors="replace")
        return content[-max_chars:].strip()

    @staticmethod
    def _is_bind_conflict_log(log_text: str) -> bool:
        lowered = log_text.lower()
        return any(pattern in lowered for pattern in _BIND_CONFLICT_PATTERNS)

    def _close_log_handle(self) -> None:
        if self._log_handle is not None:
            with contextlib.suppress(OSError):
                self._log_handle.close()  # type: ignore[attr-defined]
            self._log_handle = None

    def _terminate_child_process(self) -> bool:
        """Stop and reap the directly supervised postgres child.

        Returns True iff no child process remains alive.
        """
        proc = self._process
        if proc is None:
            self._close_log_handle()
            return True
        if proc.poll() is None:
            # SIGINT triggers PostgreSQL Fast Shutdown: disconnects active/pooled
            # client sessions immediately and cleanly releases the SysV shared-memory
            # control segment. (SIGTERM is Smart Shutdown and blocks on open pools,
            # forcing timeout -> SIGKILL which leaks SysV shm on macOS/SHMMNI=32.)
            with contextlib.suppress(ProcessLookupError, OSError):
                proc.send_signal(signal.SIGINT)
            try:
                proc.wait(timeout=10.0)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(ProcessLookupError, OSError):
                    proc.send_signal(signal.SIGQUIT)
                try:
                    proc.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    with contextlib.suppress(ProcessLookupError, OSError):
                        proc.kill()
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        proc.wait(timeout=5.0)
        exited = proc.poll() is not None
        if exited:
            self._process = None
        self._close_log_handle()
        return exited

    def _cleanup_owned_dirs(self) -> None:
        if self._tempdir is not None:
            self._tempdir.cleanup()
            self._tempdir = None
        elif self._owned_cluster_dir.exists():
            shutil.rmtree(self._owned_cluster_dir, ignore_errors=True)
        if self._socket_dir.exists():
            shutil.rmtree(self._socket_dir, ignore_errors=True)

    def _connect_isolated(self, database_name: str = "postgres") -> Connection[Any]:
        """Connect to this cluster without letting ambient PG* env vars interfere."""
        kwargs: dict[str, object] = {
            "user": self.user,
            "dbname": database_name,
            "connect_timeout": 2,
            "options": "",
        }
        if self.transport == "socket":
            kwargs["host"] = str(self._socket_dir)
            kwargs["hostaddr"] = ""
            kwargs["port"] = DEFAULT_SOCKET_PORT
        else:
            kwargs["host"] = "127.0.0.1"
            kwargs["hostaddr"] = "127.0.0.1"
            kwargs["port"] = self._port
            kwargs["sslmode"] = "disable"
        with _without_pgservice_env():
            return connect(**kwargs)

    def _verify_cluster_identity(self) -> int:
        with (
            self._connect_isolated("postgres") as connection,
            connection.cursor() as cursor,
        ):
            cursor.execute(
                "SELECT current_setting('cluster_name'), "
                "current_setting('data_directory'), "
                "current_setting('server_version_num')"
            )
            row = cursor.fetchone()
        if row is None:
            raise PostgresStartupIsolationError(
                "PostgreSQL identity verification query returned no row."
            )
        observed_cluster_name = str(row[0])
        observed_data_dir = Path(str(row[1])).resolve()
        raw_version_num = str(row[2]).strip()
        if observed_cluster_name != self._cluster_id:
            raise PostgresStartupIsolationError(
                f"Connected to foreign PostgreSQL cluster_name={observed_cluster_name!r}; "
                f"expected {self._cluster_id!r}."
            )
        if observed_data_dir != self._data_dir.resolve():
            raise PostgresStartupIsolationError(
                f"Connected to foreign PostgreSQL data_directory={observed_data_dir}; "
                f"expected {self._data_dir.resolve()}."
            )
        if not raw_version_num.isdigit():
            raise PostgresVersionMismatchError(
                f"Unexpected server_version_num={raw_version_num!r} from disposable cluster."
            )
        major = int(raw_version_num) // 10_000
        if major != self.required_major:
            raise PostgresVersionMismatchError(
                f"Disposable PostgreSQL server reported major version {major}; "
                f"required PostgreSQL {self.required_major}."
            )
        return major

    def _initdb_once(self, initdb_bin: Path) -> None:
        if (self._data_dir / "PG_VERSION").is_file():
            return
        self._owned_cluster_dir.mkdir(parents=True, exist_ok=True)
        result = subprocess.run(
            [
                str(initdb_bin),
                "-D",
                str(self._data_dir),
                "-A",
                "trust",
                "-U",
                self.user,
                "--no-locale",
                "-E",
                "UTF8",
            ],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=_sanitized_pg_env(),
        )
        if result.returncode != 0:
            raise PostgresStartupIsolationError(
                f"initdb failed with exit code {result.returncode}: "
                f"{(result.stderr or result.stdout).strip()}"
            )

    def _launch_and_verify_once(
        self,
        *,
        postgres_bin: Path,
        tcp_port: int | None,
    ) -> tuple[bool, str | None]:
        """Launch foreground postgres once and verify identity within timeout.

        Returns ``(True, None)`` on success, or ``(False, reason)`` on a
        retryable TCP bind conflict. Non-retryable errors raise immediately.
        """
        self._port = tcp_port
        args = [
            str(postgres_bin),
            "-D",
            str(self._data_dir),
            "-F",
            "-k",
            str(self._socket_dir),
            "-c",
            f"cluster_name={self._cluster_id}",
        ]
        if self.transport == "socket":
            args.extend(["-c", "listen_addresses=", "-p", str(DEFAULT_SOCKET_PORT)])
        else:
            assert tcp_port is not None
            args.extend(["-c", "listen_addresses=127.0.0.1", "-p", str(tcp_port)])

        log_handle = self._log_path.open("w", encoding="utf-8")
        self._log_handle = log_handle
        self._process = subprocess.Popen(
            args,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            text=True,
            env=_sanitized_pg_env(),
            start_new_session=True,
        )

        deadline = time.monotonic() + self.startup_timeout_seconds
        last_connect_error: Exception | None = None
        while time.monotonic() < deadline:
            exit_code = self._process.poll()
            if exit_code is not None:
                self._close_log_handle()
                log_tail = self._read_log_tail()
                self._process = None
                if self.transport == "tcp" and self._is_bind_conflict_log(log_tail):
                    return False, f"port {tcp_port} bind conflict: {log_tail}"
                raise PostgresStartupIsolationError(
                    f"Disposable postgres exited prematurely (code {exit_code}): {log_tail}"
                )
            try:
                major = self._verify_cluster_identity()
                self._server_major_version = major
                return True, None
            except PostgresVersionMismatchError:
                raise
            except PostgresStartupIsolationError as exc:
                if self.transport == "tcp":
                    self._terminate_child_process()
                    return (
                        False,
                        f"port {tcp_port} occupied by foreign PostgreSQL cluster: {exc}",
                    )
                raise
            except Exception as exc:
                last_connect_error = exc
                time.sleep(0.05)

        log_tail = self._read_log_tail()
        raise PostgresStartupIsolationError(
            f"Timed out waiting {self.startup_timeout_seconds:.1f}s for disposable "
            f"PostgreSQL cluster ({self.transport}): {last_connect_error}; log={log_tail}"
        )

    def start(self) -> "TempPostgresCluster":
        if self._started:
            return self
        try:
            self._binaries = resolve_postgres_binaries(
                required_major=self.required_major,
                include_backup=False,
                bin_dir=self.bin_dir,
            )
            self._initdb_once(self._binaries["initdb"])
            postgres_bin = self._binaries["postgres"]

            if self.transport == "socket":
                self._launch_and_verify_once(postgres_bin=postgres_bin, tcp_port=None)
            else:
                attempts = self.max_bind_attempts
                last_conflict = ""
                started = False
                for _attempt in range(1, attempts + 1):
                    candidate_port = int(self.port_allocator())
                    ok, conflict_reason = self._launch_and_verify_once(
                        postgres_bin=postgres_bin,
                        tcp_port=candidate_port,
                    )
                    if ok:
                        started = True
                        break
                    last_conflict = (
                        conflict_reason or f"port {candidate_port} contended"
                    )
                    self._terminate_child_process()
                if not started:
                    raise PostgresStartupIsolationError(
                        f"Failed to bind disposable PostgreSQL TCP cluster after "
                        f"{attempts} attempt(s): {last_conflict}"
                    )
            self._started = True
            return self
        except BaseException:
            self.stop()
            raise

    def stop(self) -> None:
        self._started = False
        exited = self._terminate_child_process()
        if exited:
            self._cleanup_owned_dirs()

    def create_database(self, database_name: str) -> None:
        with self._connect_isolated("postgres") as connection:
            connection.autocommit = True
            with connection.cursor() as cursor:
                cursor.execute(
                    sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database_name))
                )

    def drop_database(self, database_name: str) -> None:
        """Drop ``database_name``, forcibly disconnecting open sessions."""
        with self._connect_isolated("postgres") as connection:
            connection.autocommit = True
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT pg_terminate_backend(pid)
                    FROM pg_stat_activity
                    WHERE datname = %s AND pid <> pg_backend_pid()
                    """,
                    (database_name,),
                )
                cursor.execute(
                    sql.SQL("DROP DATABASE IF EXISTS {}").format(
                        sql.Identifier(database_name)
                    )
                )

    def apply_sql(self, sql_path: Path, *, database_name: str) -> None:
        psql_bin = (
            self._binaries["psql"]
            if self._binaries is not None
            else resolve_postgres_binaries(
                required_major=self.required_major, bin_dir=self.bin_dir
            )["psql"]
        )
        subprocess.run(
            [
                str(psql_bin),
                self.database_url(database_name),
                "-v",
                "ON_ERROR_STOP=1",
                "-f",
                str(sql_path),
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=_sanitized_pg_env(),
        )

    def __enter__(self) -> "TempPostgresCluster":
        return self.start()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()


def run_phase1_postgres_smoke(
    *,
    repo_root: Path,
    artifact_root: Path | str,
) -> dict[str, object]:
    repo_root = Path(repo_root)
    artifact_root = Path(artifact_root)
    migrations_dir = repo_root / "packages/db/src/migrations"
    database_name = "egp_smoke"

    with TempPostgresCluster() as cluster:
        cluster.create_database(database_name)
        database_url = cluster.database_url(database_name)
        apply_migrations(database_url=database_url, migrations_dir=migrations_dir)

        with connect(database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO tenants (name, slug, plan_code)
                    VALUES (%s, %s, %s)
                    RETURNING id
                    """,
                    ("Smoke Tenant", "smoke-tenant", "dev"),
                )
                tenant_id = str(cursor.fetchone()[0])
                cursor.execute(
                    """
                    INSERT INTO projects (
                        tenant_id,
                        canonical_project_id,
                        project_name,
                        organization_name,
                        procurement_type,
                        project_state
                    ) VALUES (%s, %s, %s, %s, %s, %s)
                    RETURNING id
                    """,
                    (
                        tenant_id,
                        "project-number:SMOKE-1",
                        "Smoke Project",
                        "Smoke Org",
                        "services",
                        "open_invitation",
                    ),
                )
                project_id = str(cursor.fetchone()[0])
                today = date.today()
                now = datetime.now(UTC)
                cursor.execute(
                    """
                    INSERT INTO billing_records (
                        id,
                        tenant_id,
                        record_number,
                        plan_code,
                        status,
                        billing_period_start,
                        billing_period_end,
                        currency,
                        amount_due,
                        created_at,
                        updated_at
                    ) VALUES (
                        gen_random_uuid(),
                        %s,
                        %s,
                        'monthly_membership',
                        'paid',
                        %s,
                        %s,
                        'THB',
                        '1500.00',
                        %s,
                        %s
                    )
                    RETURNING id
                    """,
                    (
                        tenant_id,
                        f"INV-SMOKE-{tenant_id[:8]}",
                        (today - timedelta(days=1)).isoformat(),
                        (today + timedelta(days=29)).isoformat(),
                        now,
                        now,
                    ),
                )
                billing_record_id = str(cursor.fetchone()[0])
                cursor.execute(
                    """
                    INSERT INTO billing_subscriptions (
                        id,
                        tenant_id,
                        billing_record_id,
                        plan_code,
                        status,
                        billing_period_start,
                        billing_period_end,
                        keyword_limit,
                        activated_at,
                        created_at,
                        updated_at
                    ) VALUES (
                        gen_random_uuid(),
                        %s,
                        %s,
                        'monthly_membership',
                        'active',
                        %s,
                        %s,
                        5,
                        %s,
                        %s,
                        %s
                    )
                    """,
                    (
                        tenant_id,
                        billing_record_id,
                        (today - timedelta(days=1)).isoformat(),
                        (today + timedelta(days=29)).isoformat(),
                        now,
                        now,
                        now,
                    ),
                )
            connection.commit()

        client = TestClient(
            _create_phase1_smoke_app(
                artifact_root=artifact_root,
                database_url=database_url,
            )
        )
        smoke_pdf_bytes = _build_smoke_pdf_bytes()
        ingest_response = client.post(
            "/v1/documents/ingest",
            json={
                "tenant_id": tenant_id,
                "project_id": project_id,
                "file_name": "tor.pdf",
                "content_base64": base64.b64encode(smoke_pdf_bytes).decode("ascii"),
                "source_label": "เอกสารประกวดราคา",
                "source_status_text": "ประกาศเชิญชวน",
            },
        )
        document_id = ingest_response.json()["document"]["id"]
        listed = client.get(
            f"/v1/documents/projects/{project_id}", params={"tenant_id": tenant_id}
        )
        download = client.get(
            f"/v1/documents/{document_id}/download", params={"tenant_id": tenant_id}
        )

        return {
            "status_code": ingest_response.status_code,
            "listed_documents": len(listed.json()["documents"]),
            "download_status_code": download.status_code,
            "download_content_type": download.headers.get("content-type"),
            "download_size": len(download.content),
            "tenant_id": tenant_id,
            "project_id": project_id,
            "database_url": database_url,
        }


def _build_smoke_pdf_bytes(text: str = "egp phase1 postgres smoke") -> bytes:
    escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    content = f"BT /F1 12 Tf 20 100 Td ({escaped}) Tj ET\n".encode("ascii")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] "
        b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
        b"<< /Length "
        + str(len(content)).encode("ascii")
        + b" >>\nstream\n"
        + content
        + b"endstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    result = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for index, obj in enumerate(objects, 1):
        offsets.append(len(result))
        result.extend(f"{index} 0 obj\n".encode("ascii") + obj + b"\nendobj\n")
    xref = len(result)
    result.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode("ascii"))
    for offset in offsets[1:]:
        result.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    result.extend(
        f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode(
            "ascii"
        )
    )
    return bytes(result)


def run_phase1_postgres_project_run_smoke(
    *,
    repo_root: Path,
) -> dict[str, object]:
    repo_root = Path(repo_root)
    migrations_dir = repo_root / "packages/db/src/migrations"
    database_name = "egp_phase1_repo_smoke"

    with TempPostgresCluster() as cluster:
        cluster.create_database(database_name)
        database_url = cluster.database_url(database_name)
        apply_migrations(database_url=database_url, migrations_dir=migrations_dir)

        with connect(database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO tenants (name, slug, plan_code)
                    VALUES (%s, %s, %s)
                    RETURNING id
                    """,
                    ("Phase 1 Repo Tenant", "phase1-repo-tenant", "dev"),
                )
                tenant_id = str(cursor.fetchone()[0])
            connection.commit()

        project_repository = create_project_repository(
            database_url=database_url,
            bootstrap_schema=False,
        )
        run_repository = create_run_repository(
            database_url=database_url,
            bootstrap_schema=False,
        )

        project = project_repository.upsert_project(
            build_project_upsert_record(
                tenant_id=tenant_id,
                project_number="EGP-POSTGRES-0001",
                search_name="Phase 1 Repo Smoke",
                detail_name="Phase 1 Repo Smoke",
                project_name="Phase 1 Repo Smoke",
                organization_name="Smoke Org",
                proposal_submission_date="2026-05-01",
                budget_amount="1000000.00",
                procurement_type=ProcurementType.SERVICES,
                project_state=ProjectState.OPEN_INVITATION,
            ),
            source_status_text="ประกาศเชิญชวน",
        )
        project_detail = project_repository.get_project_detail(
            tenant_id=tenant_id,
            project_id=project.id,
        )

        run = run_repository.create_run(tenant_id=tenant_id, trigger_type="manual")
        task = run_repository.create_task(
            run_id=run.id,
            task_type="discover",
            project_id=project.id,
            keyword="โรงพยาบาล",
            payload={"page": 1},
        )
        run_repository.mark_run_started(run.id)
        run_repository.mark_task_finished(
            task.id, status="succeeded", result_json={"count": 1}
        )
        finished = run_repository.mark_run_finished(
            run.id,
            status="succeeded",
            summary_json={"projects_seen": 1},
        )
        run_detail = run_repository.get_run_detail(tenant_id=tenant_id, run_id=run.id)

        return {
            "tenant_id": tenant_id,
            "database_url": database_url,
            "project_id": project.id,
            "alias_count": len(project_detail.aliases)
            if project_detail is not None
            else 0,
            "status_event_count": len(project_detail.status_events)
            if project_detail is not None
            else 0,
            "run_status": finished.status.value,
            "task_count": len(run_detail.tasks) if run_detail is not None else 0,
        }


def run_pg_backup_restore_smoke(
    *,
    repo_root: Path,
    backup_root: Path,
) -> dict[str, object]:
    """Round-trip a Postgres dump through pg_backup/pg_restore primitives.

    Seeds two tenants plus project, document, and billing rows for one tenant,
    dumps the database with ``pg_dump -Fc -Z0``, gzips and sha256-sidecars the
    archive, drops/recreates the target, restores via ``pg_restore``, and
    verifies restored tenant isolation, document identity, and billing state.
    """
    import gzip
    import hashlib

    from egp_db.backup_files import (
        build_backup_name,
        sha256_file,
        verify_sha256_sidecar,
        write_sha256_sidecar,
    )

    repo_root = Path(repo_root)
    backup_root = Path(backup_root)
    backup_root.mkdir(parents=True, exist_ok=True)
    migrations_dir = repo_root / "packages/db/src/migrations"
    database_name = "egp_backup_smoke"

    with TempPostgresCluster() as cluster:
        cluster.create_database(database_name)
        database_url = cluster.database_url(database_name)
        apply_migrations(database_url=database_url, migrations_dir=migrations_dir)

        document_digest = "a" * 64
        with connect(database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO tenants (name, slug, plan_code)
                    VALUES (%s, %s, %s)
                    RETURNING id
                    """,
                    ("Backup Smoke Tenant", "backup-smoke-tenant", "dev"),
                )
                primary_tenant_id = str(cursor.fetchone()[0])
                cursor.execute(
                    """
                    INSERT INTO tenants (name, slug, plan_code)
                    VALUES (%s, %s, %s)
                    RETURNING id
                    """,
                    ("Backup Other Tenant", "backup-other-tenant", "dev"),
                )
                other_tenant_id = str(cursor.fetchone()[0])
                cursor.execute(
                    """
                    INSERT INTO projects (
                        tenant_id,
                        canonical_project_id,
                        project_number,
                        project_name,
                        organization_name,
                        procurement_type,
                        budget_amount,
                        project_state
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING id
                    """,
                    (
                        primary_tenant_id,
                        "drill-project-primary",
                        "DRILL-69039416683",
                        "Restore drill project",
                        "Restore drill organization",
                        "goods",
                        "123456.78",
                        "tor_downloaded",
                    ),
                )
                project_id = str(cursor.fetchone()[0])
                cursor.execute(
                    """
                    INSERT INTO projects (
                        tenant_id,
                        canonical_project_id,
                        project_number,
                        project_name,
                        organization_name,
                        procurement_type,
                        budget_amount,
                        project_state
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        other_tenant_id,
                        "drill-project-other",
                        "DRILL-OTHER",
                        "Other tenant restore drill project",
                        "Other tenant organization",
                        "goods",
                        "1000.00",
                        "discovered",
                    ),
                )
                cursor.execute(
                    """
                    INSERT INTO documents (
                        tenant_id,
                        project_id,
                        document_type,
                        document_phase,
                        source_label,
                        file_name,
                        mime_type,
                        size_bytes,
                        sha256,
                        storage_key
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        primary_tenant_id,
                        project_id,
                        "tor",
                        "final",
                        "restore drill",
                        "restore-drill.pdf",
                        "application/pdf",
                        4096,
                        document_digest,
                        f"tenants/{primary_tenant_id}/restore-drill.pdf",
                    ),
                )
                cursor.execute(
                    """
                    INSERT INTO billing_records (
                        tenant_id,
                        record_number,
                        plan_code,
                        status,
                        billing_period_start,
                        billing_period_end,
                        amount_due,
                        notes
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        primary_tenant_id,
                        "DRILL-BILL-001",
                        "dev",
                        "awaiting_payment",
                        date(2026, 6, 1),
                        date(2026, 6, 30),
                        "1999.00",
                        "backup restore drill",
                    ),
                )
                cursor.execute("SELECT COUNT(*) FROM tenants")
                seeded_count = int(cursor.fetchone()[0])
            connection.commit()

        backup_binaries = resolve_postgres_binaries(include_backup=True)
        archive_name = build_backup_name(
            created_at=datetime.now(UTC), git_sha="abc1234"
        )
        archive_path = backup_root / archive_name
        raw = subprocess.run(
            [str(backup_binaries["pg_dump"]), "-Fc", "-Z0", database_url],
            check=True,
            capture_output=True,
            env=_sanitized_pg_env(),
        )
        with gzip.open(archive_path, "wb") as gz:
            gz.write(raw.stdout)
        digest = sha256_file(archive_path)
        sidecar_path = write_sha256_sidecar(archive_path, digest=digest)
        verify_sha256_sidecar(archive_path, sidecar_path)

        # Drop and recreate, then restore from the archive
        cluster.drop_database(database_name)
        cluster.create_database(database_name)
        restored_url = cluster.database_url(database_name)

        with gzip.open(archive_path, "rb") as gz:
            payload = gz.read()
        subprocess.run(
            [
                str(backup_binaries["pg_restore"]),
                "--no-owner",
                "--no-acl",
                "-d",
                restored_url,
            ],
            input=payload,
            check=True,
            capture_output=True,
            env=_sanitized_pg_env(),
        )

        with connect(restored_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT COUNT(*) FROM tenants")
                restored_count = int(cursor.fetchone()[0])
                cursor.execute(
                    "SELECT COUNT(*) FROM projects WHERE tenant_id = %s",
                    (primary_tenant_id,),
                )
                restored_project_count = int(cursor.fetchone()[0])
                cursor.execute(
                    "SELECT COUNT(*) FROM documents WHERE tenant_id = %s",
                    (primary_tenant_id,),
                )
                restored_document_count = int(cursor.fetchone()[0])
                cursor.execute(
                    "SELECT COUNT(*) FROM billing_records WHERE tenant_id = %s",
                    (primary_tenant_id,),
                )
                restored_billing_record_count = int(cursor.fetchone()[0])
                cursor.execute(
                    """
                    SELECT COUNT(*)
                    FROM projects p
                    JOIN documents d ON d.project_id = p.id
                    WHERE p.tenant_id <> d.tenant_id
                    """
                )
                cross_tenant_document_links = int(cursor.fetchone()[0])
                cursor.execute(
                    """
                    SELECT sha256 = %s
                    FROM documents
                    WHERE tenant_id = %s
                      AND project_id = %s
                      AND file_name = %s
                    """,
                    (
                        document_digest,
                        primary_tenant_id,
                        project_id,
                        "restore-drill.pdf",
                    ),
                )
                document_sha256_preserved = bool(cursor.fetchone()[0])
                cursor.execute(
                    """
                    SELECT status = %s
                    FROM billing_records
                    WHERE tenant_id = %s
                      AND record_number = %s
                    """,
                    (
                        "awaiting_payment",
                        primary_tenant_id,
                        "DRILL-BILL-001",
                    ),
                )
                billing_status_preserved = bool(cursor.fetchone()[0])

        # Sanity check digest of the raw bytes too
        archive_digest = hashlib.sha256(archive_path.read_bytes()).hexdigest()

        return {
            "seeded_tenant_count": seeded_count,
            "restored_tenant_count": restored_count,
            "restored_project_count": restored_project_count,
            "restored_document_count": restored_document_count,
            "restored_billing_record_count": restored_billing_record_count,
            "tenant_isolation_preserved": cross_tenant_document_links == 0,
            "document_sha256_preserved": document_sha256_preserved,
            "billing_status_preserved": billing_status_preserved,
            "sha256_verified": digest == archive_digest,
            "archive_path": str(archive_path),
            "sidecar_path": str(sidecar_path),
            "database_url": restored_url,
        }
