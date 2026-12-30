"""PR-0B-1: PostgreSQL 15 fixture target isolation, contender safety, and cleanup contracts."""

from __future__ import annotations

import os
from pathlib import Path
import socket
import stat
import subprocess
import time
from uuid import uuid4

import pytest
from psycopg import connect

from egp_db.dev_postgres import (
    REQUIRED_POSTGRES_MAJOR_VERSION,
    PostgresBinaryUnavailableError,
    PostgresStartupIsolationError,
    PostgresVersionMismatchError,
    TempPostgresCluster,
    _find_binary,
    postgres_binaries_available,
    probe_postgres_binary_major,
    require_postgres_target,
    resolve_postgres_binaries,
    verify_postgres_server_major,
)
from egp_db.migration_runner import apply_migrations


REPO_ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS_DIR = REPO_ROOT / "packages/db/src/migrations"


def _write_fake_pg_bin(bin_dir: Path, name: str, *, version_text: str) -> Path:
    script = bin_dir / name
    script.write_text(
        f"#!/bin/sh\necho '{version_text}'\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return script


def _require_pg15_or_skip() -> dict[str, Path]:
    binaries = require_postgres_target()
    if binaries is None:
        pytest.skip("PostgreSQL 15 binaries not available for optional local run")
    return binaries


def test_missing_wrong_major_and_mixed_path_binaries_diagnosed_distinctly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_dir = tmp_path / "empty-bin"
    empty_dir.mkdir()
    monkeypatch.setenv("PATH", str(empty_dir))
    monkeypatch.delenv("EGP_POSTGRES_BIN_DIR", raising=False)
    monkeypatch.delenv("EGP_REQUIRE_POSTGRES_TESTS", raising=False)

    assert _find_binary("postgres") is None
    assert postgres_binaries_available() is False
    assert require_postgres_target(required=False) is None

    with pytest.raises(PostgresBinaryUnavailableError, match="initdb"):
        resolve_postgres_binaries()
    with pytest.raises(PostgresBinaryUnavailableError):
        require_postgres_target(required=True)

    # Wrong major version (PG 14) must be rejected distinctly from missing binaries
    pg14_dir = tmp_path / "pg14-bin"
    pg14_dir.mkdir()
    for tool in ("initdb", "pg_ctl", "psql", "postgres", "pg_dump", "pg_restore"):
        _write_fake_pg_bin(
            pg14_dir,
            tool,
            version_text=f"{tool} (PostgreSQL) 14.15 (Homebrew)",
        )
    monkeypatch.setenv("PATH", str(pg14_dir))

    assert _find_binary("postgres") == pg14_dir / "postgres"
    assert probe_postgres_binary_major(pg14_dir / "postgres") == 14
    assert postgres_binaries_available() is False
    assert require_postgres_target(required=False) is None

    with pytest.raises(PostgresVersionMismatchError, match="14"):
        resolve_postgres_binaries()
    with pytest.raises(PostgresVersionMismatchError, match="15"):
        require_postgres_target(required=True)

    # Wrong major (PG 16) also rejected
    pg16_dir = tmp_path / "pg16-bin"
    pg16_dir.mkdir()
    for tool in ("initdb", "pg_ctl", "psql", "postgres"):
        _write_fake_pg_bin(
            pg16_dir,
            tool,
            version_text=f"{tool} (PostgreSQL) 16.4",
        )
    with pytest.raises(PostgresVersionMismatchError, match="16"):
        resolve_postgres_binaries(bin_dir=pg16_dir)

    # Explicit EGP_POSTGRES_BIN_DIR pointing to PG15 overrides PG14-first ambient PATH
    pg15_stub_dir = tmp_path / "pg15-bin"
    pg15_stub_dir.mkdir()
    for tool in ("initdb", "pg_ctl", "psql", "postgres", "pg_dump", "pg_restore"):
        _write_fake_pg_bin(
            pg15_stub_dir,
            tool,
            version_text=f"{tool} (PostgreSQL) 15.13 (Homebrew)",
        )
    monkeypatch.setenv("PATH", f"{pg14_dir}:{pg15_stub_dir}")
    monkeypatch.setenv("EGP_POSTGRES_BIN_DIR", str(pg15_stub_dir))

    resolved = resolve_postgres_binaries(include_backup=True)
    assert all(path.parent == pg15_stub_dir for path in resolved.values())
    assert postgres_binaries_available() is True


def test_mandatory_mode_makes_postgres_binaries_available_hard_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_dir = tmp_path / "no-pg"
    empty_dir.mkdir()
    monkeypatch.setenv("PATH", str(empty_dir))
    monkeypatch.delenv("EGP_POSTGRES_BIN_DIR", raising=False)
    monkeypatch.setenv("EGP_REQUIRE_POSTGRES_TESTS", "1")

    with pytest.raises(PostgresBinaryUnavailableError):
        postgres_binaries_available()
    assert postgres_binaries_available(strict=False) is False


def test_socket_mode_default_avoids_tcp_handles_hostile_pg_env_and_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _require_pg15_or_skip()
    caller_root = tmp_path / "caller-root"
    caller_root.mkdir()
    sentinel = caller_root / "keep-me.txt"
    sentinel.write_text("caller-owned", encoding="utf-8")

    # Hostile inherited PG* environment variables must never redirect cluster lifecycle
    monkeypatch.setenv("PGHOST", "192.0.2.1")
    monkeypatch.setenv("PGHOSTADDR", "192.0.2.1")
    monkeypatch.setenv("PGPORT", "65432")
    monkeypatch.setenv("PGSERVICE", "nonexistent_hostile_service")
    monkeypatch.setenv("PGOPTIONS", "-c invalid_option_should_not_apply=1")

    owned_dir: Path
    socket_dir: Path
    with TempPostgresCluster(root_dir=caller_root) as cluster:
        assert cluster.transport == "socket"
        assert cluster.port is None
        assert cluster.server_major_version == REQUIRED_POSTGRES_MAJOR_VERSION
        owned_dir = cluster.owned_cluster_dir
        socket_dir = cluster.socket_dir
        assert owned_dir.parent == caller_root
        assert socket_dir.exists()
        assert verify_postgres_server_major(cluster.postgres_url) == 15

        db_name = f"egp_sock_{uuid4().hex[:10]}"
        cluster.create_database(db_name)

        # Direct client URLs override PGHOST/PGHOSTADDR/PGPORT/PGOPTIONS directly
        monkeypatch.delenv("PGSERVICE", raising=False)
        with connect(cluster.postgres_url) as conn, conn.cursor() as cur:
            cur.execute("SHOW listen_addresses")
            assert cur.fetchone()[0] == ""
            cur.execute("SHOW cluster_name")
            assert cur.fetchone()[0] == cluster.cluster_id

        # Encoded system database name must not be double-encoded
        encoded_url = cluster.database_url("%70ostgres")
        assert "/%70ostgres?" in encoded_url

        db_url = cluster.database_url(db_name)
        apply_migrations(database_url=db_url, migrations_dir=MIGRATIONS_DIR)

        # Verify SQLAlchemy engine path works against socket URL under hostile PGHOST/PGPORT
        # (SQLAlchemy's URL parser strips blank query values like hostaddr=/options=).
        monkeypatch.delenv("PGHOSTADDR", raising=False)
        monkeypatch.delenv("PGOPTIONS", raising=False)
        from sqlalchemy import text
        from egp_db.connection import create_shared_engine

        engine = create_shared_engine(db_url)
        try:
            with engine.connect() as sa_conn:
                assert (
                    sa_conn.execute(text("SELECT current_database()")).scalar()
                    == db_name
                )
        finally:
            engine.dispose()

        # Verify psql CLI works with the socket URL
        psql_bin = resolve_postgres_binaries()["psql"]
        clean_env = {k: v for k, v in os.environ.items() if not k.startswith("PG")}
        completed = subprocess.run(
            [str(psql_bin), db_url, "-At", "-c", "SELECT 1"],
            check=True,
            capture_output=True,
            text=True,
            env=clean_env,
        )
        assert completed.stdout.strip() == "1"

        cluster.drop_database(db_name)

    # Owned dirs removed, caller root and sentinel preserved, repeated stop() is idempotent
    assert not owned_dir.exists()
    assert not socket_dir.exists()
    assert caller_root.exists()
    assert sentinel.read_text(encoding="utf-8") == "caller-owned"
    cluster.stop()


def test_port_contender_cannot_attach_fixture_to_foreign_cluster() -> None:
    _require_pg15_or_skip()

    # Hold a deterministic TCP listener on contended_port
    contender = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    contender.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    contender.bind(("127.0.0.1", 0))
    contender.listen(5)
    contended_port = int(contender.getsockname()[1])

    # Reserve and release a second port for recovery
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as free_sock:
        free_sock.bind(("127.0.0.1", 0))
        recovery_port = int(free_sock.getsockname()[1])

    try:
        # Case 1: bounded bind-conflict recovery succeeds on the next free port
        ports_recovery = iter([contended_port, recovery_port])
        with TempPostgresCluster(
            transport="tcp",
            max_bind_attempts=3,
            port_allocator=lambda: next(ports_recovery),
        ) as cluster:
            assert cluster.transport == "tcp"
            assert cluster.port == recovery_port
            assert cluster.port != contended_port
            assert cluster.server_major_version == 15
            with connect(cluster.postgres_url) as conn, conn.cursor() as cur:
                cur.execute("SHOW cluster_name")
                assert cur.fetchone()[0] == cluster.cluster_id

        # Case 2: exhausted retries fail diagnostically and clean up owned dirs & process
        cluster_exhausted = TempPostgresCluster(
            transport="tcp",
            max_bind_attempts=2,
            port_allocator=lambda: contended_port,
        )
        with pytest.raises(PostgresStartupIsolationError, match="bind|contend|attempt"):
            cluster_exhausted.start()
        assert (
            cluster_exhausted._process is None
            or cluster_exhausted._process.poll() is not None
        )
        assert not cluster_exhausted.owned_cluster_dir.exists()
        assert not cluster_exhausted.socket_dir.exists()
    finally:
        contender.close()


def test_foreign_pg15_cluster_remains_untouched_and_identity_mismatch_cleans_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _require_pg15_or_skip()

    # Start a genuine foreign PG15 TCP cluster with a sentinel database
    with TempPostgresCluster(transport="tcp") as foreign:
        foreign_port = foreign.port
        assert foreign_port is not None
        sentinel_db = f"foreign_sentinel_{uuid4().hex[:8]}"
        foreign.create_database(sentinel_db)

        # Attempting to start another TCP cluster on the foreign cluster's port must fail
        # without attaching to or disturbing the foreign PG15 cluster
        contending = TempPostgresCluster(
            transport="tcp",
            max_bind_attempts=2,
            port_allocator=lambda: foreign_port,
        )
        with pytest.raises(PostgresStartupIsolationError):
            contending.start()
        assert contending._process is None or contending._process.poll() is not None
        assert not contending.owned_cluster_dir.exists()

        # Bounded recovery when the first port is held by a live foreign PG15 server
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as free_sock:
            free_sock.bind(("127.0.0.1", 0))
            recovery_port = int(free_sock.getsockname()[1])
        recovery_ports = iter([foreign_port, recovery_port])
        with TempPostgresCluster(
            transport="tcp",
            max_bind_attempts=3,
            port_allocator=lambda: next(recovery_ports),
        ) as recovered:
            assert recovered.port == recovery_port
            assert recovered.port != foreign_port
            assert recovered.cluster_id != foreign.cluster_id
            with connect(recovered.postgres_url) as conn, conn.cursor() as cur:
                cur.execute("SHOW cluster_name")
                assert cur.fetchone()[0] == recovered.cluster_id

        # Verify the foreign PG15 cluster is completely healthy and untouched
        with connect(foreign.postgres_url) as conn, conn.cursor() as cur:
            cur.execute("SHOW cluster_name")
            assert cur.fetchone()[0] == foreign.cluster_id
            cur.execute(
                "SELECT 1 FROM pg_database WHERE datname = %s",
                (sentinel_db,),
            )
            assert cur.fetchone() is not None

        # Controlled post-start identity-verification failure must stop, reap, and clean up
        mismatch_cluster = TempPostgresCluster(transport="socket")
        real_verify = mismatch_cluster._verify_cluster_identity

        def _force_identity_mismatch() -> int:
            real_verify()
            raise PostgresStartupIsolationError(
                "simulated foreign cluster_name identity mismatch"
            )

        monkeypatch.setattr(
            mismatch_cluster,
            "_verify_cluster_identity",
            _force_identity_mismatch,
        )
        with pytest.raises(PostgresStartupIsolationError, match="identity mismatch"):
            mismatch_cluster.start()
        assert (
            mismatch_cluster._process is None
            or mismatch_cluster._process.poll() is not None
        )
        assert not mismatch_cluster.owned_cluster_dir.exists()
        assert not mismatch_cluster.socket_dir.exists()


def test_tcp_mode_ignores_hostile_pgsslmode_and_pg_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _require_pg15_or_skip()
    monkeypatch.setenv("PGSSLMODE", "require")
    monkeypatch.setenv("PGHOST", "192.0.2.1")
    monkeypatch.setenv("PGPORT", "65432")
    monkeypatch.setenv("PGSERVICE", "nonexistent_hostile_service")
    monkeypatch.setenv("PGOPTIONS", "-c invalid_option_should_not_apply=1")

    with TempPostgresCluster(transport="tcp") as cluster:
        assert cluster.port is not None
        assert "sslmode=disable" in cluster.postgres_url
        db_name = f"egp_tcp_ssl_{uuid4().hex[:8]}"
        cluster.create_database(db_name)
        monkeypatch.delenv("PGSERVICE", raising=False)
        with connect(cluster.database_url(db_name)) as conn, conn.cursor() as cur:
            cur.execute("SELECT current_database()")
            assert cur.fetchone() == (db_name,)
        cluster.drop_database(db_name)


def test_stop_uses_fast_shutdown_with_open_client_connection_and_no_shm_leak() -> None:
    """Stopping a cluster while a client connection is still open must trigger
    PostgreSQL Fast Shutdown (SIGINT) rather than blocking on Smart Shutdown
    (SIGTERM -> timeout -> SIGKILL) or leaking SysV shared memory segments."""
    _require_pg15_or_skip()

    def _detached_pg_shm_ids() -> set[str]:
        probe = subprocess.run(
            ["ipcs", "-m", "-a"],
            check=False,
            capture_output=True,
            text=True,
        )
        if probe.returncode != 0:
            probe = subprocess.run(
                ["ipcs", "-m"],
                check=False,
                capture_output=True,
                text=True,
            )
        if probe.returncode != 0:
            return set()
        ids: set[str] = set()
        for line in probe.stdout.splitlines():
            parts = line.split()
            # macOS ipcs -m -a: m <ID> <KEY> <MODE> <OWNER> <GROUP> <CREATOR> <CGROUP> <NATTCH> <SEGSZ> ...
            if (
                len(parts) >= 10
                and parts[0] == "m"
                and parts[8] == "0"
                and parts[9] == "56"
            ):
                ids.add(parts[1])
            # Linux ipcs -m: <KEY 0x...> <SHMID> <OWNER> <PERMS> <BYTES> <NATTCH> ...
            elif (
                len(parts) >= 6
                and parts[0].startswith("0x")
                and parts[4] == "56"
                and parts[5] == "0"
            ):
                ids.add(parts[1])
        return ids

    before_leaked = _detached_pg_shm_ids()
    cluster = TempPostgresCluster(transport="socket")
    cluster.start()
    conn = connect(cluster.postgres_url)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
            assert cur.fetchone() == (1,)

        started_stop = time.monotonic()
        cluster.stop()
        elapsed = time.monotonic() - started_stop
        # Fast Shutdown exits well under 5s (Smart Shutdown would hit the 5-10s timeout)
        assert elapsed < 4.0, (
            f"stop() took {elapsed:.2f}s; expected fast SIGINT shutdown"
        )
        assert not cluster.owned_cluster_dir.exists()
        assert not cluster.socket_dir.exists()
        assert _detached_pg_shm_ids() - before_leaked == set()
    finally:
        try:
            conn.close()
        except Exception:
            pass
        cluster.stop()
