from __future__ import annotations

import hashlib
import logging
import os
from pathlib import Path
import sqlite3
from time import monotonic

from fastapi.testclient import TestClient
from psycopg import connect
import pytest

from egp_api.main import create_app
from egp_api.services.readiness_service import ReadinessService
from egp_db.dev_postgres import TempPostgresCluster, postgres_binaries_available
from egp_db.migration_runner import apply_migrations, list_migration_files
from tests.support.app_factory import create_test_app
from tests.support.jwt_factory import TEST_JWT_AUDIENCE, TEST_JWT_ISSUER


def _require_postgres_or_skip() -> None:
    if not postgres_binaries_available():
        if os.environ.get("EGP_REQUIRE_POSTGRES_TESTS") == "1":
            pytest.fail(
                "PostgreSQL binaries are required when EGP_REQUIRE_POSTGRES_TESTS=1"
            )
        pytest.skip("PostgreSQL binaries are unavailable")


def _independent_migration_digests(migrations_dir: Path) -> list[tuple[str, str]]:
    return [
        (path.name, hashlib.sha256(path.read_bytes()).hexdigest())
        for path in sorted(migrations_dir.glob("*.sql"))
    ]


def _write_test_manifest(migrations_dir: Path) -> None:
    lines = [
        f"{digest}  {name}"
        for name, digest in _independent_migration_digests(migrations_dir)
    ]
    (migrations_dir / "manifest.sha256").write_text(
        "\n".join(lines) + "\n", encoding="utf-8"
    )


def test_ci_postgres_readiness_accepts_exact_migration_set(repo_root: Path) -> None:
    if os.environ.get("EGP_CI_POSTGRES_CONTRACT") != "1":
        pytest.skip("CI PostgreSQL contract is opt-in")

    snapshot = ReadinessService(
        database_url=os.environ["DATABASE_URL"],
        migrations_dir=repo_root / "packages/db/src/migrations",
    ).build_readiness_snapshot()

    assert snapshot.is_ready
    assert snapshot.to_payload() == {
        "status": "ready",
        "checks": {
            "database": {"status": "ok"},
            "migrations": {
                "status": "ok",
                "pending_count": 0,
                "unexpected_count": 0,
            },
        },
    }


def test_live_and_health_are_public_database_independent_aliases(
    tmp_path: Path,
) -> None:
    app = create_test_app(
        artifact_root=tmp_path,
        database_url=f"sqlite+pysqlite:///{tmp_path / 'liveness.sqlite3'}",
        auth_required=True,
        jwt_secret="readiness-test-secret",
        payment_callback_secret="readiness-callback-secret",
    )
    client = TestClient(app)

    assert client.get("/live").json() == {"status": "ok"}
    assert client.get("/health").json() == {"status": "ok"}
    assert (
        app.openapi()["paths"]["/health"]["get"]["operationId"] == "health_health_get"
    )


def test_ready_fails_quickly_when_database_unreachable(tmp_path: Path) -> None:
    client = TestClient(
        create_app(
            artifact_root=tmp_path,
            database_url="postgresql://egp:egp@127.0.0.1:1/egp",
            auth_required=True,
            jwt_secret="readiness-test-secret",
            jwt_issuer=TEST_JWT_ISSUER,
            jwt_audience=TEST_JWT_AUDIENCE,
            payment_callback_secret="readiness-callback-secret",
            background_runtime_mode="external",
        )
    )

    started_at = monotonic()
    response = client.get("/ready")
    elapsed_seconds = monotonic() - started_at

    assert response.status_code == 503
    assert response.json() == {
        "status": "not_ready",
        "reason": "database_unreachable",
        "checks": {
            "database": {"status": "error"},
            "migrations": {
                "status": "unknown",
                "pending_count": None,
                "unexpected_count": None,
            },
        },
    }
    assert elapsed_seconds < 3.0


def test_ready_fails_when_migration_is_missing(
    repo_root: Path,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _require_postgres_or_skip()

    migrations_dir = repo_root / "packages/db/src/migrations"
    expected_entries = _independent_migration_digests(migrations_dir)
    with TempPostgresCluster() as cluster:
        cluster.create_database("egp_readiness_missing_migration_test")
        database_url = cluster.database_url("egp_readiness_missing_migration_test")
        with connect(database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    CREATE TABLE schema_migrations (
                        version TEXT PRIMARY KEY,
                        applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        sha256 TEXT
                    )
                    """
                )
                cursor.executemany(
                    "INSERT INTO schema_migrations (version, sha256) VALUES (%s, %s)",
                    expected_entries[:-1],
                )
            connection.commit()

        client = TestClient(
            create_app(
                artifact_root=tmp_path,
                database_url=database_url,
                auth_required=False,
                payment_callback_secret="readiness-callback-secret",
                background_runtime_mode="external",
            )
        )
        with caplog.at_level(logging.WARNING, logger="egp_api.bootstrap.middleware"):
            response = client.get("/ready")

    assert response.status_code == 503
    assert response.json() == {
        "status": "not_ready",
        "reason": "migrations_pending",
        "checks": {
            "database": {"status": "ok"},
            "migrations": {
                "status": "error",
                "pending_count": 1,
                "unexpected_count": 0,
            },
        },
    }
    readiness_record = next(
        record
        for record in caplog.records
        if record.message == "readiness check failed"
    )
    assert readiness_record.readiness_reason == "migrations_pending"
    assert readiness_record.pending_migration_count == 1


def test_ready_rejects_unexpected_migration_history(
    repo_root: Path,
    tmp_path: Path,
) -> None:
    database_path = tmp_path / "unexpected-migration.sqlite3"
    expected_entries = _independent_migration_digests(
        repo_root / "packages/db/src/migrations"
    )
    with sqlite3.connect(database_path) as connection:
        connection.execute(
            "CREATE TABLE schema_migrations (version TEXT PRIMARY KEY, sha256 TEXT)"
        )
        connection.executemany(
            "INSERT INTO schema_migrations (version, sha256) VALUES (?, ?)",
            [*expected_entries, ("999_unexpected.sql", "a" * 64)],
        )

    client = TestClient(
        create_test_app(
            artifact_root=tmp_path,
            database_url=f"sqlite+pysqlite:///{database_path}",
            auth_required=False,
            payment_callback_secret="readiness-callback-secret",
        )
    )

    response = client.get("/ready")

    assert response.status_code == 503
    assert response.json()["reason"] == "migration_history_mismatch"
    assert response.json()["checks"]["migrations"] == {
        "status": "error",
        "pending_count": 0,
        "unexpected_count": 1,
    }


def test_ready_fails_when_migration_ledger_is_absent(tmp_path: Path) -> None:
    client = TestClient(
        create_test_app(
            artifact_root=tmp_path,
            database_url=f"sqlite+pysqlite:///{tmp_path / 'no-ledger.sqlite3'}",
            auth_required=False,
            payment_callback_secret="readiness-callback-secret",
        )
    )

    response = client.get("/ready")

    assert response.status_code == 503
    assert response.json()["reason"] == "migration_ledger_unavailable"


def test_ready_accepts_exact_migrated_postgres(repo_root: Path, tmp_path: Path) -> None:
    _require_postgres_or_skip()

    migrations_dir = repo_root / "packages/db/src/migrations"
    with TempPostgresCluster() as cluster:
        cluster.create_database("egp_readiness_migrated_test")
        database_url = cluster.database_url("egp_readiness_migrated_test")
        apply_migrations(database_url=database_url, migrations_dir=migrations_dir)
        client = TestClient(
            create_app(
                artifact_root=tmp_path,
                database_url=database_url,
                auth_required=False,
                payment_callback_secret="readiness-callback-secret",
                background_runtime_mode="external",
            )
        )
        response = client.get("/ready")

    assert response.status_code == 200
    assert response.json() == {
        "status": "ready",
        "reason": None,
        "checks": {
            "database": {"status": "ok"},
            "migrations": {
                "status": "ok",
                "pending_count": 0,
                "unexpected_count": 0,
            },
        },
    }


@pytest.mark.parametrize(
    "bad_timeout",
    [0, -1, -0.1, float("nan"), float("inf"), float("-inf"), True],
)
def test_readiness_service_rejects_invalid_timeout(bad_timeout: object) -> None:
    with pytest.raises(ValueError):
        ReadinessService(
            database_url="postgresql://127.0.0.1:1/egp",
            timeout_seconds=bad_timeout,  # type: ignore[arg-type]
        )


def test_ready_accepts_exact_sqlite_migration_digests(
    repo_root: Path,
    tmp_path: Path,
) -> None:
    database_path = tmp_path / "exact-digests.sqlite3"
    expected_entries = _independent_migration_digests(
        repo_root / "packages/db/src/migrations"
    )
    with sqlite3.connect(database_path) as connection:
        connection.execute(
            "CREATE TABLE schema_migrations (version TEXT PRIMARY KEY, sha256 TEXT)"
        )
        connection.executemany(
            "INSERT INTO schema_migrations (version, sha256) VALUES (?, ?)",
            expected_entries,
        )

    snapshot = ReadinessService(
        database_url=f"sqlite+pysqlite:///{database_path}",
        migrations_dir=repo_root / "packages/db/src/migrations",
    ).build_readiness_snapshot()

    assert snapshot.is_ready
    assert snapshot.to_payload() == {
        "status": "ready",
        "checks": {
            "database": {"status": "ok"},
            "migrations": {
                "status": "ok",
                "pending_count": 0,
                "unexpected_count": 0,
            },
        },
    }


@pytest.mark.parametrize(
    "bad_digest",
    [
        "0" * 64,
        None,
        "A" * 64,
        f" {'a' * 64} ",
        "short-hex",
        12345,
    ],
)
def test_ready_rejects_corrupted_null_and_malformed_sqlite_digests(
    repo_root: Path,
    tmp_path: Path,
    bad_digest: object,
) -> None:
    database_path = tmp_path / "bad-digest.sqlite3"
    expected_entries = _independent_migration_digests(
        repo_root / "packages/db/src/migrations"
    )
    corrupted_entries: list[tuple[str, object]] = [
        (expected_entries[0][0], bad_digest),
        *expected_entries[1:],
    ]
    with sqlite3.connect(database_path) as connection:
        connection.execute(
            "CREATE TABLE schema_migrations (version TEXT PRIMARY KEY, sha256)"
        )
        connection.executemany(
            "INSERT INTO schema_migrations (version, sha256) VALUES (?, ?)",
            corrupted_entries,
        )

    snapshot = ReadinessService(
        database_url=f"sqlite+pysqlite:///{database_path}",
        migrations_dir=repo_root / "packages/db/src/migrations",
    ).build_readiness_snapshot()

    assert not snapshot.is_ready
    assert snapshot.reason == "migration_checksum_mismatch"
    assert snapshot.database_status == "ok"
    assert snapshot.migration_status == "error"
    assert snapshot.pending_count == 0
    assert snapshot.unexpected_count == 0


@pytest.mark.parametrize(
    "duplicate_mode",
    ["valid_then_corrupt", "corrupt_then_valid", "identical_duplicate"],
)
def test_ready_rejects_duplicate_ledger_rows_in_any_order(
    tmp_path: Path,
    duplicate_mode: str,
) -> None:
    migrations_dir = tmp_path / "migrations"
    migrations_dir.mkdir()
    (migrations_dir / "001_init.sql").write_text("SELECT 1;\n", encoding="utf-8")
    _write_test_manifest(migrations_dir)
    valid_digest = hashlib.sha256(b"SELECT 1;\n").hexdigest()

    database_path = tmp_path / f"dup-{duplicate_mode}.sqlite3"
    if duplicate_mode == "valid_then_corrupt":
        rows = [("001_init.sql", valid_digest), ("001_init.sql", "0" * 64)]
    elif duplicate_mode == "corrupt_then_valid":
        rows = [("001_init.sql", "0" * 64), ("001_init.sql", valid_digest)]
    else:
        rows = [("001_init.sql", valid_digest), ("001_init.sql", valid_digest)]

    with sqlite3.connect(database_path) as connection:
        connection.execute("CREATE TABLE schema_migrations (version TEXT, sha256 TEXT)")
        connection.executemany(
            "INSERT INTO schema_migrations (version, sha256) VALUES (?, ?)",
            rows,
        )

    snapshot = ReadinessService(
        database_url=f"sqlite+pysqlite:///{database_path}",
        migrations_dir=migrations_dir,
    ).build_readiness_snapshot()

    assert not snapshot.is_ready
    assert snapshot.reason == "migration_ledger_unavailable"
    assert snapshot.database_status == "ok"
    assert snapshot.migration_status == "error"
    assert snapshot.pending_count is None
    assert snapshot.unexpected_count is None


@pytest.mark.parametrize(
    "bad_version", [None, "", "   ", " 001_init.sql", "../001_init.sql"]
)
def test_ready_rejects_null_or_malformed_ledger_versions(
    tmp_path: Path,
    bad_version: object,
) -> None:
    migrations_dir = tmp_path / "migrations"
    migrations_dir.mkdir()
    (migrations_dir / "001_init.sql").write_text("SELECT 1;\n", encoding="utf-8")
    _write_test_manifest(migrations_dir)
    valid_digest = hashlib.sha256(b"SELECT 1;\n").hexdigest()

    database_path = tmp_path / "bad-version.sqlite3"
    with sqlite3.connect(database_path) as connection:
        connection.execute("CREATE TABLE schema_migrations (version, sha256 TEXT)")
        connection.execute(
            "INSERT INTO schema_migrations (version, sha256) VALUES (?, ?)",
            (bad_version, valid_digest),
        )

    snapshot = ReadinessService(
        database_url=f"sqlite+pysqlite:///{database_path}",
        migrations_dir=migrations_dir,
    ).build_readiness_snapshot()

    assert snapshot.reason == "migration_ledger_unavailable"
    assert snapshot.database_status == "ok"
    assert snapshot.migration_status == "error"


def test_ready_rejects_missing_sha256_column_without_altering_sqlite_table(
    tmp_path: Path,
) -> None:
    migrations_dir = tmp_path / "migrations"
    migrations_dir.mkdir()
    (migrations_dir / "001_init.sql").write_text("SELECT 1;\n", encoding="utf-8")
    _write_test_manifest(migrations_dir)

    database_path = tmp_path / "legacy-no-col.sqlite3"
    with sqlite3.connect(database_path) as connection:
        connection.execute("CREATE TABLE schema_migrations (version TEXT PRIMARY KEY)")
        connection.execute(
            "INSERT INTO schema_migrations (version) VALUES (?)",
            ("001_init.sql",),
        )

    snapshot = ReadinessService(
        database_url=f"sqlite+pysqlite:///{database_path}",
        migrations_dir=migrations_dir,
    ).build_readiness_snapshot()

    assert snapshot.reason == "migration_ledger_unavailable"
    assert snapshot.database_status == "ok"
    assert snapshot.migration_status == "error"

    with sqlite3.connect(database_path) as connection:
        columns = [
            row[1]
            for row in connection.execute(
                "PRAGMA table_info(schema_migrations)"
            ).fetchall()
        ]
    assert columns == ["version"]


def test_ready_sqlite_missing_nested_path_creates_no_files_or_dirs(
    repo_root: Path,
    tmp_path: Path,
) -> None:
    missing_parent = tmp_path / "never-created-dir"
    missing_file = missing_parent / "missing.sqlite3"

    snapshot = ReadinessService(
        database_url=f"sqlite+pysqlite:///{missing_file}",
        migrations_dir=repo_root / "packages/db/src/migrations",
    ).build_readiness_snapshot()

    assert snapshot.reason == "database_unreachable"
    assert snapshot.database_status == "error"
    assert snapshot.migration_status == "unknown"
    assert not missing_file.exists()
    assert not missing_parent.exists()


def test_ready_sqlite_rejects_uri_tricks_host_authority_and_oserror(
    repo_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    migrations_dir = repo_root / "packages/db/src/migrations"
    expected_entries = _independent_migration_digests(migrations_dir)
    existing_db = tmp_path / "existing.sqlite3"
    with sqlite3.connect(existing_db) as connection:
        connection.execute(
            "CREATE TABLE schema_migrations (version TEXT PRIMARY KEY, sha256 TEXT)"
        )
        connection.executemany(
            "INSERT INTO schema_migrations (version, sha256) VALUES (?, ?)",
            expected_entries,
        )

    missing_uri_target = tmp_path / "never-created-uri.sqlite3"
    monkeypatch.chdir(tmp_path)
    rejected_urls = [
        "sqlite+pysqlite://",
        "sqlite+pysqlite:///",
        "sqlite+pysqlite:///:memory:",
        f"sqlite+pysqlite:///file:{missing_uri_target}?mode=rwc",
        f"sqlite+pysqlite:///{existing_db}?mode=rwc",
        f"sqlite+pysqlite:///{existing_db}?uri",
        "sqlite://tmp/existing.sqlite3",
        f"sqlite+pysqlite:///{'a' * 5000}",
    ]
    for bad_url in rejected_urls:
        snapshot = ReadinessService(
            database_url=bad_url,
            migrations_dir=migrations_dir,
        ).build_readiness_snapshot()
        assert snapshot.reason == "database_unreachable", f"failed to reject {bad_url}"
        assert snapshot.database_status == "error"
        assert snapshot.migration_status == "unknown"
    assert not missing_uri_target.exists()

    # Guard against PermissionError from Path.is_file()
    original_is_file = Path.is_file

    def _deny_existing(self: Path) -> bool:
        if self == existing_db:
            raise PermissionError(13, "Permission denied", str(self))
        return original_is_file(self)

    monkeypatch.setattr(Path, "is_file", _deny_existing)
    perm_snapshot = ReadinessService(
        database_url=f"sqlite+pysqlite:///{existing_db}",
        migrations_dir=migrations_dir,
    ).build_readiness_snapshot()
    assert perm_snapshot.reason == "database_unreachable"
    assert perm_snapshot.database_status == "error"
    assert perm_snapshot.migration_status == "unknown"


def test_ready_enforces_locked_failure_precedence(tmp_path: Path) -> None:
    migrations_dir = tmp_path / "migrations"
    migrations_dir.mkdir()
    (migrations_dir / "001_first.sql").write_text("SELECT 1;\n", encoding="utf-8")
    (migrations_dir / "002_second.sql").write_text("SELECT 2;\n", encoding="utf-8")
    _write_test_manifest(migrations_dir)
    d1 = hashlib.sha256(b"SELECT 1;\n").hexdigest()

    # 1. Pending + checksum mismatch -> migration_checksum_mismatch with exact counts
    db_pending_mismatch = tmp_path / "pending-mismatch.sqlite3"
    with sqlite3.connect(db_pending_mismatch) as connection:
        connection.execute(
            "CREATE TABLE schema_migrations (version TEXT PRIMARY KEY, sha256 TEXT)"
        )
        connection.execute(
            "INSERT INTO schema_migrations (version, sha256) VALUES (?, ?)",
            ("001_first.sql", "0" * 64),
        )
    s1 = ReadinessService(
        database_url=f"sqlite+pysqlite:///{db_pending_mismatch}",
        migrations_dir=migrations_dir,
    ).build_readiness_snapshot()
    assert s1.reason == "migration_checksum_mismatch"
    assert s1.pending_count == 1
    assert s1.unexpected_count == 0

    # 2. Unexpected row with NULL digest + 1 pending -> migration_checksum_mismatch
    db_unexpected_null = tmp_path / "unexpected-null.sqlite3"
    with sqlite3.connect(db_unexpected_null) as connection:
        connection.execute(
            "CREATE TABLE schema_migrations (version TEXT PRIMARY KEY, sha256 TEXT)"
        )
        connection.executemany(
            "INSERT INTO schema_migrations (version, sha256) VALUES (?, ?)",
            [("001_first.sql", d1), ("999_extra.sql", None)],
        )
    s2 = ReadinessService(
        database_url=f"sqlite+pysqlite:///{db_unexpected_null}",
        migrations_dir=migrations_dir,
    ).build_readiness_snapshot()
    assert s2.reason == "migration_checksum_mismatch"
    assert s2.pending_count == 1
    assert s2.unexpected_count == 1

    # 3. Pending + unexpected (all valid digests) -> migrations_pending with exact counts
    db_pending_unexpected = tmp_path / "pending-unexpected.sqlite3"
    with sqlite3.connect(db_pending_unexpected) as connection:
        connection.execute(
            "CREATE TABLE schema_migrations (version TEXT PRIMARY KEY, sha256 TEXT)"
        )
        connection.executemany(
            "INSERT INTO schema_migrations (version, sha256) VALUES (?, ?)",
            [("001_first.sql", d1), ("999_extra.sql", "b" * 64)],
        )
    s3 = ReadinessService(
        database_url=f"sqlite+pysqlite:///{db_pending_unexpected}",
        migrations_dir=migrations_dir,
    ).build_readiness_snapshot()
    assert s3.reason == "migrations_pending"
    assert s3.pending_count == 1
    assert s3.unexpected_count == 1

    # 4. Invalid manifest + unreachable DB -> migration_manifest_invalid before DB connect
    bad_manifest_dir = tmp_path / "bad-manifest"
    bad_manifest_dir.mkdir()
    (bad_manifest_dir / "001_first.sql").write_text("SELECT 1;\n", encoding="utf-8")
    (bad_manifest_dir / "manifest.sha256").write_text("corrupt\n", encoding="utf-8")
    s4 = ReadinessService(
        database_url="postgresql://egp:secret-pw@127.0.0.1:1/egp",
        migrations_dir=bad_manifest_dir,
    ).build_readiness_snapshot()
    assert s4.reason == "migration_manifest_invalid"
    assert s4.database_status == "unknown"
    assert s4.migration_status == "error"
    assert s4.pending_count is None
    assert s4.unexpected_count is None

    # 5. Missing dir + unreachable DB -> migration_manifest_unavailable before DB connect
    s5 = ReadinessService(
        database_url="postgresql://egp:secret-pw@127.0.0.1:1/egp",
        migrations_dir=tmp_path / "missing-migrations-dir",
    ).build_readiness_snapshot()
    assert s5.reason == "migration_manifest_unavailable"
    assert s5.database_status == "unknown"


def test_ready_manifest_invalid_sanitizes_response_and_keeps_live_up(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    bad_dir = tmp_path / "drifted-migrations"
    bad_dir.mkdir()
    (bad_dir / "001_init.sql").write_text("SELECT 1;\n", encoding="utf-8")
    _write_test_manifest(bad_dir)
    (bad_dir / "001_init.sql").write_text("SELECT 2;\n", encoding="utf-8")
    monkeypatch.setenv("EGP_MIGRATIONS_DIR", str(bad_dir))

    client = TestClient(
        create_app(
            artifact_root=tmp_path,
            database_url="postgresql://egp:super-secret-db-pass@127.0.0.1:1/egp",
            auth_required=True,
            jwt_secret="readiness-test-secret",
            jwt_issuer=TEST_JWT_ISSUER,
            jwt_audience=TEST_JWT_AUDIENCE,
            payment_callback_secret="readiness-callback-secret",
            background_runtime_mode="external",
        )
    )

    assert client.get("/live").json() == {"status": "ok"}
    assert client.get("/health").json() == {"status": "ok"}

    with caplog.at_level(logging.WARNING):
        response = client.get("/ready")

    assert response.status_code == 503
    assert response.json() == {
        "status": "not_ready",
        "reason": "migration_manifest_invalid",
        "checks": {
            "database": {"status": "unknown"},
            "migrations": {
                "status": "error",
                "pending_count": None,
                "unexpected_count": None,
            },
        },
    }
    assert str(tmp_path) not in response.text
    assert "super-secret-db-pass" not in response.text
    for record in caplog.records:
        assert "super-secret-db-pass" not in record.getMessage()
        assert str(tmp_path) not in record.getMessage()


def test_ready_postgres_rejects_mutated_digest_without_modifying_ledger(
    repo_root: Path,
) -> None:
    _require_postgres_or_skip()

    migrations_dir = repo_root / "packages/db/src/migrations"
    first_migration = list_migration_files(migrations_dir)[0].name
    corrupted_digest = "0" * 64

    with TempPostgresCluster() as cluster:
        cluster.create_database("egp_readiness_pg_mutated_digest")
        database_url = cluster.database_url("egp_readiness_pg_mutated_digest")
        apply_migrations(database_url=database_url, migrations_dir=migrations_dir)
        with connect(database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "UPDATE schema_migrations SET sha256 = %s WHERE version = %s",
                    (corrupted_digest, first_migration),
                )
            connection.commit()

        snapshot = ReadinessService(
            database_url=database_url,
            migrations_dir=migrations_dir,
        ).build_readiness_snapshot()

        with connect(database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT sha256 FROM schema_migrations WHERE version = %s",
                    (first_migration,),
                )
                stored_after = cursor.fetchone()[0]

    assert not snapshot.is_ready
    assert snapshot.reason == "migration_checksum_mismatch"
    assert snapshot.pending_count == 0
    assert snapshot.unexpected_count == 0
    assert stored_after == corrupted_digest


def test_ready_postgres_rejects_legacy_null_digest_and_missing_column_read_only(
    repo_root: Path,
) -> None:
    _require_postgres_or_skip()

    migrations_dir = repo_root / "packages/db/src/migrations"
    expected_entries = _independent_migration_digests(migrations_dir)

    with TempPostgresCluster() as cluster:
        # Case A: NULL legacy digest -> migration_checksum_mismatch, zero backfill
        cluster.create_database("egp_readiness_pg_null_digest")
        null_db_url = cluster.database_url("egp_readiness_pg_null_digest")
        apply_migrations(database_url=null_db_url, migrations_dir=migrations_dir)
        with connect(null_db_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "UPDATE schema_migrations SET sha256 = NULL WHERE version = %s",
                    (expected_entries[0][0],),
                )
            connection.commit()

        null_snapshot = ReadinessService(
            database_url=null_db_url,
            migrations_dir=migrations_dir,
        ).build_readiness_snapshot()

        with connect(null_db_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT sha256 FROM schema_migrations WHERE version = %s",
                    (expected_entries[0][0],),
                )
                assert cursor.fetchone() == (None,)

        assert null_snapshot.reason == "migration_checksum_mismatch"
        assert null_snapshot.pending_count == 0
        assert null_snapshot.unexpected_count == 0

        # Case B: Absent sha256 column -> migration_ledger_unavailable, zero DDL
        cluster.create_database("egp_readiness_pg_no_sha256_col")
        no_col_db_url = cluster.database_url("egp_readiness_pg_no_sha256_col")
        with connect(no_col_db_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    CREATE TABLE schema_migrations (
                        version TEXT PRIMARY KEY,
                        applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                    """
                )
                cursor.executemany(
                    "INSERT INTO schema_migrations (version) VALUES (%s)",
                    [(version,) for version, _ in expected_entries],
                )
            connection.commit()

        no_col_snapshot = ReadinessService(
            database_url=no_col_db_url,
            migrations_dir=migrations_dir,
        ).build_readiness_snapshot()

        with connect(no_col_db_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT column_name
                    FROM information_schema.columns
                    WHERE table_schema = 'public'
                      AND table_name = 'schema_migrations'
                    ORDER BY ordinal_position
                    """
                )
                columns = [row[0] for row in cursor.fetchall()]

        assert no_col_snapshot.reason == "migration_ledger_unavailable"
        assert no_col_snapshot.database_status == "ok"
        assert no_col_snapshot.migration_status == "error"
        assert "sha256" not in columns


def test_ready_postgres_bounds_lock_contention_and_recovers(
    repo_root: Path,
) -> None:
    _require_postgres_or_skip()

    migrations_dir = repo_root / "packages/db/src/migrations"
    with TempPostgresCluster() as cluster:
        cluster.create_database("egp_readiness_pg_lock_contention")
        database_url = cluster.database_url("egp_readiness_pg_lock_contention")
        apply_migrations(database_url=database_url, migrations_dir=migrations_dir)

        service = ReadinessService(
            database_url=database_url,
            migrations_dir=migrations_dir,
            timeout_seconds=0.5,
        )

        with connect(database_url) as blocker:
            with blocker.cursor() as cursor:
                cursor.execute("LOCK TABLE schema_migrations IN ACCESS EXCLUSIVE MODE")

            started = monotonic()
            blocked_snapshot = service.build_readiness_snapshot()
            elapsed = monotonic() - started

            blocker.rollback()

        recovered_snapshot = service.build_readiness_snapshot()

    assert not blocked_snapshot.is_ready
    assert blocked_snapshot.reason == "migration_ledger_unavailable"
    assert blocked_snapshot.database_status == "ok"
    assert blocked_snapshot.migration_status == "error"
    assert elapsed < 2.5
    assert recovered_snapshot.is_ready


def test_ready_postgres_runs_in_read_only_transaction_and_rolls_back(
    repo_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _require_postgres_or_skip()

    import egp_api.services.readiness_service as readiness_module

    migrations_dir = repo_root / "packages/db/src/migrations"
    observed: dict[str, object] = {
        "read_only_before_first_query": None,
        "transaction_read_only": None,
        "rollback_called": False,
    }

    real_connect = readiness_module.connect

    class _ReadOnlyAuditConnection:
        def __init__(self, inner: object) -> None:
            self._inner = inner
            self._checked = False

        @property
        def read_only(self) -> object:
            return self._inner.read_only

        @read_only.setter
        def read_only(self, value: bool) -> None:
            self._inner.read_only = value

        def cursor(self) -> object:
            inner_cursor_ctx = self._inner.cursor()
            parent = self

            class _CursorProxy:
                def __enter__(self) -> _CursorProxy:
                    self._cur = inner_cursor_ctx.__enter__()
                    return self

                def __exit__(self, exc_type: object, exc: object, tb: object) -> object:
                    return inner_cursor_ctx.__exit__(exc_type, exc, tb)

                def execute(
                    self, query: str, *args: object, **kwargs: object
                ) -> object:
                    if not parent._checked:
                        observed["read_only_before_first_query"] = (
                            parent._inner.read_only
                        )
                        result = self._cur.execute(query, *args, **kwargs)
                        with parent._inner.cursor() as check_cur:
                            check_cur.execute("SHOW transaction_read_only")
                            observed["transaction_read_only"] = check_cur.fetchone()[0]
                        parent._checked = True
                        return result
                    return self._cur.execute(query, *args, **kwargs)

                def fetchone(self) -> object:
                    return self._cur.fetchone()

                def fetchall(self) -> object:
                    return self._cur.fetchall()

            return _CursorProxy()

        def rollback(self) -> None:
            observed["rollback_called"] = True
            self._inner.rollback()

        def close(self) -> None:
            self._inner.close()

    def _wrapped_connect(*args: object, **kwargs: object) -> _ReadOnlyAuditConnection:
        return _ReadOnlyAuditConnection(real_connect(*args, **kwargs))

    with TempPostgresCluster() as cluster:
        cluster.create_database("egp_readiness_pg_ro_check")
        database_url = cluster.database_url("egp_readiness_pg_ro_check")
        apply_migrations(database_url=database_url, migrations_dir=migrations_dir)

        monkeypatch.setattr(readiness_module, "connect", _wrapped_connect)
        snapshot = ReadinessService(
            database_url=database_url,
            migrations_dir=migrations_dir,
        ).build_readiness_snapshot()

    assert snapshot.is_ready
    assert observed["read_only_before_first_query"] is True
    assert observed["transaction_read_only"] == "on"
    assert observed["rollback_called"] is True
