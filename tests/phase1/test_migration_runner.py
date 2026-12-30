from __future__ import annotations

from datetime import UTC, datetime
import hashlib
import os
from pathlib import Path
from shutil import copy2
import sys
from uuid import UUID

from psycopg import connect
from psycopg.errors import CheckViolation, UniqueViolation
import pytest

from egp_db.dev_postgres import TempPostgresCluster, postgres_binaries_available
from egp_shared_types.enums import DiscoveryFailureCode


def _write_manifest(migrations_dir: Path) -> None:
    lines = [
        f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}"
        for path in sorted(migrations_dir.glob("*.sql"))
    ]
    (migrations_dir / "manifest.sha256").write_text(
        "\n".join(lines) + "\n",
        encoding="utf-8",
    )


def test_ci_postgres_records_exact_migration_set(repo_root: Path) -> None:
    if os.environ.get("EGP_CI_POSTGRES_CONTRACT") != "1":
        pytest.skip("CI PostgreSQL contract is opt-in")

    from egp_db.migration_runner import list_migration_files

    database_url = os.environ["DATABASE_URL"]
    expected_versions = [
        path.name
        for path in list_migration_files(repo_root / "packages/db/src/migrations")
    ]
    with connect(database_url) as connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT version FROM schema_migrations ORDER BY version")
            applied_versions = [str(row[0]) for row in cursor.fetchall()]

    assert applied_versions == expected_versions


def test_migration_runner_applies_and_records_all_versions(repo_root: Path) -> None:
    if not postgres_binaries_available():
        return

    from egp_db.migration_runner import apply_migrations, list_migration_files

    migrations_dir = repo_root / "packages/db/src/migrations"
    expected_versions = [path.name for path in list_migration_files(migrations_dir)]

    with TempPostgresCluster() as cluster:
        cluster.create_database("egp_migration_runner_test")
        database_url = cluster.database_url("egp_migration_runner_test")

        first_run = apply_migrations(
            database_url=database_url, migrations_dir=migrations_dir
        )
        second_run = apply_migrations(
            database_url=database_url, migrations_dir=migrations_dir
        )

        with connect(database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT version, sha256 FROM schema_migrations ORDER BY version"
                )
                rows = [(str(row[0]), str(row[1])) for row in cursor.fetchall()]

        assert first_run.applied_versions == expected_versions
        assert first_run.pending_versions == []
        assert second_run.applied_versions == []
        assert second_run.pending_versions == []
        assert rows == [
            (path.name, hashlib.sha256(path.read_bytes()).hexdigest())
            for path in list_migration_files(migrations_dir)
        ]


def test_migration_runner_rejects_manifest_byte_drift(tmp_path: Path) -> None:
    if not postgres_binaries_available():
        pytest.skip("PostgreSQL binaries are required for migration integrity")

    from egp_db.migration_runner import MigrationManifestError, apply_migrations

    migrations_dir = tmp_path / "migrations"
    migrations_dir.mkdir()
    migration = migrations_dir / "001_create_example.sql"
    migration.write_text(
        "CREATE TABLE example (id INTEGER PRIMARY KEY);", encoding="utf-8"
    )
    _write_manifest(migrations_dir)

    with TempPostgresCluster() as cluster:
        cluster.create_database("egp_migration_manifest_drift_test")
        database_url = cluster.database_url("egp_migration_manifest_drift_test")
        apply_migrations(database_url=database_url, migrations_dir=migrations_dir)
        migration.write_text(
            "CREATE TABLE example (id INTEGER PRIMARY KEY); -- changed\n",
            encoding="utf-8",
        )

        with pytest.raises(MigrationManifestError, match="manifest"):
            apply_migrations(database_url=database_url, migrations_dir=migrations_dir)


def test_migration_runner_rejects_applied_ledger_digest_mismatch(
    tmp_path: Path,
) -> None:
    if not postgres_binaries_available():
        pytest.skip("PostgreSQL binaries are required for migration integrity")

    from egp_db.migration_runner import MigrationChecksumMismatchError, apply_migrations

    migrations_dir = tmp_path / "migrations"
    migrations_dir.mkdir()
    migration = migrations_dir / "001_create_example.sql"
    migration.write_text(
        "CREATE TABLE example (id INTEGER PRIMARY KEY);", encoding="utf-8"
    )
    _write_manifest(migrations_dir)

    with TempPostgresCluster() as cluster:
        cluster.create_database("egp_migration_ledger_drift_test")
        database_url = cluster.database_url("egp_migration_ledger_drift_test")
        apply_migrations(database_url=database_url, migrations_dir=migrations_dir)
        with connect(database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "UPDATE schema_migrations SET sha256 = %s WHERE version = %s",
                    ("0" * 64, migration.name),
                )
            connection.commit()

        with pytest.raises(MigrationChecksumMismatchError, match=migration.name):
            apply_migrations(database_url=database_url, migrations_dir=migrations_dir)


def test_migration_runner_backfills_legacy_ledger_digest_once(tmp_path: Path) -> None:
    if not postgres_binaries_available():
        pytest.skip("PostgreSQL binaries are required for migration integrity")

    from egp_db.migration_runner import apply_migrations

    migrations_dir = tmp_path / "migrations"
    migrations_dir.mkdir()
    migration = migrations_dir / "001_already_applied.sql"
    migration.write_text(
        "CREATE TABLE historical (id INTEGER PRIMARY KEY);", encoding="utf-8"
    )
    _write_manifest(migrations_dir)

    with TempPostgresCluster() as cluster:
        cluster.create_database("egp_migration_legacy_ledger_test")
        database_url = cluster.database_url("egp_migration_legacy_ledger_test")
        with connect(database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "CREATE TABLE schema_migrations ("
                    "version TEXT PRIMARY KEY, "
                    "applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()"
                    ")"
                )
                cursor.execute(
                    "INSERT INTO schema_migrations (version) VALUES (%s)",
                    (migration.name,),
                )
            connection.commit()

        result = apply_migrations(
            database_url=database_url,
            migrations_dir=migrations_dir,
        )
        with connect(database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT sha256 FROM schema_migrations WHERE version = %s",
                    (migration.name,),
                )
                stored_digest = cursor.fetchone()[0]

        assert result.applied_versions == []
        assert stored_digest == hashlib.sha256(migration.read_bytes()).hexdigest()


def test_migration_runner_can_require_manifest_for_release_cli(tmp_path: Path) -> None:
    if not postgres_binaries_available():
        pytest.skip("PostgreSQL binaries are required for migration integrity")

    from egp_db.migration_runner import MigrationManifestError, apply_migrations

    migrations_dir = tmp_path / "migrations"
    migrations_dir.mkdir()
    (migrations_dir / "001_create_example.sql").write_text(
        "CREATE TABLE example (id INTEGER PRIMARY KEY);",
        encoding="utf-8",
    )

    with TempPostgresCluster() as cluster:
        cluster.create_database("egp_migration_manifest_required_test")
        database_url = cluster.database_url("egp_migration_manifest_required_test")
        with pytest.raises(MigrationManifestError, match="manifest"):
            apply_migrations(
                database_url=database_url,
                migrations_dir=migrations_dir,
                require_manifest=True,
            )


def test_migration_runner_cli_always_requires_manifest(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from egp_db import migration_runner

    calls: list[bool] = []

    def fake_apply_migrations(
        *, database_url: str, migrations_dir: Path, require_manifest: bool
    ) -> migration_runner.MigrationRunResult:
        del database_url, migrations_dir
        calls.append(require_manifest)
        return migration_runner.MigrationRunResult(
            applied_versions=[],
            pending_versions=[],
        )

    monkeypatch.setattr(migration_runner, "apply_migrations", fake_apply_migrations)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "migration_runner",
            "--database-url",
            "postgresql://example.invalid/egp",
            "--migrations-dir",
            str(tmp_path),
        ],
    )

    assert migration_runner.main() == 0
    assert calls == [True]


def test_migration_runner_fails_closed_while_another_session_holds_lock(
    repo_root: Path,
) -> None:
    if not postgres_binaries_available():
        pytest.skip("PostgreSQL binaries are required for migration locking")

    from egp_db.migration_runner import (
        MIGRATION_ADVISORY_LOCK_KEY,
        MigrationLockUnavailableError,
        apply_migrations,
    )

    migrations_dir = repo_root / "packages/db/src/migrations"
    with TempPostgresCluster() as cluster:
        cluster.create_database("egp_migration_lock_test")
        database_url = cluster.database_url("egp_migration_lock_test")

        with connect(database_url, autocommit=True) as lock_owner:
            with lock_owner.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_advisory_lock(%s)",
                    (MIGRATION_ADVISORY_LOCK_KEY,),
                )

            with pytest.raises(
                MigrationLockUnavailableError,
                match="another migration runner holds the database lock",
            ):
                apply_migrations(
                    database_url=database_url,
                    migrations_dir=migrations_dir,
                )

            with lock_owner.cursor() as cursor:
                cursor.execute("SELECT to_regclass('public.schema_migrations')")
                assert cursor.fetchone() == (None,)
                cursor.execute(
                    "SELECT pg_advisory_unlock(%s)",
                    (MIGRATION_ADVISORY_LOCK_KEY,),
                )
                assert cursor.fetchone() == (True,)

        result = apply_migrations(
            database_url=database_url,
            migrations_dir=migrations_dir,
        )
        assert result.pending_versions == []
        assert result.applied_versions == [
            path.name for path in sorted(migrations_dir.glob("*.sql"))
        ]


def test_migration_runner_releases_lock_after_migration_failure(tmp_path: Path) -> None:
    if not postgres_binaries_available():
        pytest.skip("PostgreSQL binaries are required for migration locking")

    from egp_db.migration_runner import apply_migrations

    migrations_dir = tmp_path / "migrations"
    migrations_dir.mkdir()
    broken = migrations_dir / "001_broken.sql"
    broken.write_text("THIS IS NOT SQL;", encoding="utf-8")

    with TempPostgresCluster() as cluster:
        cluster.create_database("egp_migration_failure_unlock_test")
        database_url = cluster.database_url("egp_migration_failure_unlock_test")

        with pytest.raises(Exception, match="syntax error"):
            apply_migrations(
                database_url=database_url,
                migrations_dir=migrations_dir,
            )

        broken.write_text(
            "CREATE TABLE recovered (id INTEGER PRIMARY KEY);", encoding="utf-8"
        )
        result = apply_migrations(
            database_url=database_url,
            migrations_dir=migrations_dir,
        )

        assert result.applied_versions == [broken.name]
        with connect(database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT to_regclass('public.recovered')")
                assert cursor.fetchone() == ("recovered",)


def test_migrated_postgres_starts_without_repository_bootstrap(
    repo_root: Path,
    tmp_path: Path,
) -> None:
    if not postgres_binaries_available():
        return

    from fastapi.testclient import TestClient

    from egp_api.main import create_app
    from egp_db.migration_runner import apply_migrations

    migrations_dir = repo_root / "packages/db/src/migrations"
    with TempPostgresCluster() as cluster:
        cluster.create_database("egp_migrated_api_startup_test")
        database_url = cluster.database_url("egp_migrated_api_startup_test")
        apply_migrations(database_url=database_url, migrations_dir=migrations_dir)

        client = TestClient(
            create_app(
                artifact_root=tmp_path,
                database_url=database_url,
                auth_required=False,
                background_runtime_mode="external",
            )
        )

        assert client.get("/health").json() == {"status": "ok"}


def test_keyword_group_lifecycle_migration_backfills_intent_and_unique_names(
    repo_root: Path,
    tmp_path: Path,
) -> None:
    if not postgres_binaries_available():
        return

    from egp_db.migration_runner import apply_migrations, list_migration_files

    migrations_dir = repo_root / "packages/db/src/migrations"
    lifecycle_migration = migrations_dir / "028_keyword_group_lifecycle.sql"
    assert lifecycle_migration.exists()

    staged_migrations = tmp_path / "migrations"
    staged_migrations.mkdir()
    for migration in list_migration_files(migrations_dir):
        if migration.name != lifecycle_migration.name:
            copy2(migration, staged_migrations / migration.name)

    with TempPostgresCluster() as cluster:
        cluster.create_database("egp_keyword_group_migration_test")
        database_url = cluster.database_url("egp_keyword_group_migration_test")
        apply_migrations(database_url=database_url, migrations_dir=staged_migrations)

        with connect(database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO tenants (id, name, slug)
                    VALUES ('11111111-1111-1111-1111-111111111111', 'LLL', 'lll')
                    """
                )
                cursor.execute(
                    """
                    INSERT INTO crawl_profiles (
                        id, tenant_id, name, profile_type, is_active, created_at, updated_at
                    ) VALUES
                        (
                            'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa',
                            '11111111-1111-1111-1111-111111111111',
                            'คำค้นหลัก', 'custom', FALSE,
                            '2026-07-01T00:00:00+00:00', '2026-07-01T00:00:00+00:00'
                        ),
                        (
                            'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb',
                            '11111111-1111-1111-1111-111111111111',
                            ' คำค้นหลัก ', 'custom', FALSE,
                            '2026-07-02T00:00:00+00:00', '2026-07-02T00:00:00+00:00'
                        ),
                        (
                            'cccccccc-cccc-cccc-cccc-cccccccccccc',
                            '11111111-1111-1111-1111-111111111111',
                            'Empty paused group', 'custom', FALSE,
                            '2026-07-03T00:00:00+00:00', '2026-07-03T00:00:00+00:00'
                        )
                    """
                )
                cursor.execute(
                    """
                    INSERT INTO crawl_profile_keywords (id, profile_id, keyword, position)
                    VALUES
                        (
                            'dddddddd-dddd-dddd-dddd-dddddddddddd',
                            'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa',
                            'analytics', 1
                        ),
                        (
                            'eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee',
                            'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb',
                            'platform', 1
                        )
                    """
                )
            connection.commit()

        copy2(lifecycle_migration, staged_migrations / lifecycle_migration.name)
        migration_result = apply_migrations(
            database_url=database_url,
            migrations_dir=staged_migrations,
        )

        with connect(database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT name, enabled_by_user, is_active
                    FROM crawl_profiles
                    ORDER BY created_at, id
                    """
                )
                profiles = cursor.fetchall()
                cursor.execute("SELECT count(*) FROM crawl_profile_keywords")
                keyword_count = cursor.fetchone()[0]

        assert migration_result.applied_versions == [lifecycle_migration.name]
        assert profiles == [
            ("คำค้นหลัก", True, True),
            ("คำค้นหลัก (2)", True, True),
            ("Empty paused group", False, False),
        ]
        assert keyword_count == 2

        with connect(database_url) as connection:
            with pytest.raises(UniqueViolation):
                with connection.cursor() as cursor:
                    cursor.execute(
                        """
                        INSERT INTO crawl_profiles (tenant_id, name)
                        VALUES (
                            '11111111-1111-1111-1111-111111111111',
                            '  คำค้นหลัก  '
                        )
                        """
                    )


def test_recrawl_request_correlation_migration_upgrades_existing_rows(
    repo_root: Path,
    tmp_path: Path,
) -> None:
    if not postgres_binaries_available():
        return

    from egp_db.migration_runner import apply_migrations, list_migration_files

    migrations_dir = repo_root / "packages/db/src/migrations"
    correlation_migration = migrations_dir / "029_recrawl_request_correlation.sql"
    assert correlation_migration.exists()
    staged_migrations = tmp_path / "recrawl-migrations"
    staged_migrations.mkdir()
    for migration in list_migration_files(migrations_dir):
        if migration.name < correlation_migration.name:
            copy2(migration, staged_migrations / migration.name)

    with TempPostgresCluster() as cluster:
        cluster.create_database("egp_recrawl_correlation_migration_test")
        database_url = cluster.database_url("egp_recrawl_correlation_migration_test")
        apply_migrations(database_url=database_url, migrations_dir=staged_migrations)

        with connect(database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO tenants (id, name, slug)
                    VALUES ('11111111-1111-1111-1111-111111111111', 'LLL', 'lll')
                    """
                )
                cursor.execute(
                    """
                    INSERT INTO crawl_profiles (id, tenant_id, name, profile_type)
                    VALUES (
                        '22222222-2222-2222-2222-222222222222',
                        '11111111-1111-1111-1111-111111111111',
                        'Status batch',
                        'custom'
                    )
                    """
                )
                cursor.execute(
                    """
                    INSERT INTO discovery_jobs (
                        id, tenant_id, profile_id, profile_type, keyword,
                        trigger_type, live, job_status, attempt_count,
                        next_attempt_at
                    ) VALUES (
                        '33333333-3333-3333-3333-333333333333',
                        '11111111-1111-1111-1111-111111111111',
                        '22222222-2222-2222-2222-222222222222',
                        'custom', 'analytics', 'manual', TRUE, 'pending', 0, NOW()
                    )
                    """
                )
                cursor.execute(
                    """
                    INSERT INTO crawl_runs (
                        id, tenant_id, profile_id, trigger_type, status
                    ) VALUES (
                        '44444444-4444-4444-4444-444444444444',
                        '11111111-1111-1111-1111-111111111111',
                        '22222222-2222-2222-2222-222222222222',
                        'manual', 'queued'
                    )
                    """
                )
            connection.commit()

        copy2(correlation_migration, staged_migrations / correlation_migration.name)
        result = apply_migrations(
            database_url=database_url, migrations_dir=staged_migrations
        )

        with connect(database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT recrawl_request_id
                    FROM discovery_jobs
                    WHERE id = '33333333-3333-3333-3333-333333333333'
                    """
                )
                assert cursor.fetchone() == (None,)
                cursor.execute(
                    """
                    SELECT discovery_job_id, recrawl_request_id
                    FROM crawl_runs
                    WHERE id = '44444444-4444-4444-4444-444444444444'
                    """
                )
                assert cursor.fetchone() == (None, None)
                cursor.execute(
                    """
                    INSERT INTO recrawl_requests (
                        id, tenant_id, requested_keyword_count
                    ) VALUES (
                        '55555555-5555-5555-5555-555555555555',
                        '11111111-1111-1111-1111-111111111111',
                        1
                    )
                    """
                )
                cursor.execute(
                    """
                    UPDATE discovery_jobs
                    SET recrawl_request_id = '55555555-5555-5555-5555-555555555555'
                    WHERE id = '33333333-3333-3333-3333-333333333333'
                    """
                )
                cursor.execute(
                    """
                    UPDATE crawl_runs
                    SET discovery_job_id = '33333333-3333-3333-3333-333333333333',
                        recrawl_request_id = '55555555-5555-5555-5555-555555555555'
                    WHERE id = '44444444-4444-4444-4444-444444444444'
                    """
                )
            connection.commit()

        assert result.applied_versions == [correlation_migration.name]


def test_crawler_runtime_migration_has_no_tenant_or_customer_payload(
    repo_root: Path,
) -> None:
    runtime_migration = (
        repo_root / "packages/db/src/migrations/033_crawler_runtime_heartbeats.sql"
    )

    assert runtime_migration.exists()
    runtime_sql = runtime_migration.read_text(encoding="utf-8")
    assert "CREATE TABLE crawler_runtime_heartbeats" in runtime_sql
    assert "tenant_id" not in runtime_sql
    assert "customer_id" not in runtime_sql


def test_operator_recovery_request_migration_is_additive_and_idempotent(
    repo_root: Path,
    tmp_path: Path,
) -> None:
    if not postgres_binaries_available():
        return

    from egp_db.migration_runner import apply_migrations, list_migration_files

    migrations_dir = repo_root / "packages/db/src/migrations"
    recovery_migration = migrations_dir / "030_operator_recovery_requests.sql"
    assert recovery_migration.exists()
    staged_migrations = tmp_path / "operator-recovery-migrations"
    staged_migrations.mkdir()
    for migration in list_migration_files(migrations_dir):
        if migration.name < recovery_migration.name:
            copy2(migration, staged_migrations / migration.name)

    with TempPostgresCluster() as cluster:
        cluster.create_database("egp_operator_recovery_migration_test")
        database_url = cluster.database_url("egp_operator_recovery_migration_test")
        apply_migrations(database_url=database_url, migrations_dir=staged_migrations)

        with connect(database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO tenants (id, name, slug)
                    VALUES ('11111111-1111-1111-1111-111111111111', 'LLL', 'lll')
                    """
                )
                cursor.execute(
                    """
                    INSERT INTO recrawl_requests (
                        id, tenant_id, requested_keyword_count
                    ) VALUES (
                        '22222222-2222-2222-2222-222222222222',
                        '11111111-1111-1111-1111-111111111111',
                        1
                    )
                    """
                )
            connection.commit()

        copy2(recovery_migration, staged_migrations / recovery_migration.name)
        result = apply_migrations(
            database_url=database_url, migrations_dir=staged_migrations
        )

        with connect(database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT source, idempotency_key
                    FROM recrawl_requests
                    WHERE id = '22222222-2222-2222-2222-222222222222'
                    """
                )
                assert cursor.fetchone() == ("manual", None)
                cursor.execute(
                    """
                    INSERT INTO recrawl_requests (
                        id, tenant_id, source, idempotency_key,
                        requested_keyword_count
                    ) VALUES (
                        '33333333-3333-3333-3333-333333333333',
                        '11111111-1111-1111-1111-111111111111',
                        'operator_recovery', 'incident-manifest', 1
                    )
                    """
                )
            connection.commit()

        with connect(database_url) as connection:
            with pytest.raises(UniqueViolation):
                with connection.cursor() as cursor:
                    cursor.execute(
                        """
                        INSERT INTO recrawl_requests (
                            id, tenant_id, source, idempotency_key,
                            requested_keyword_count
                        ) VALUES (
                            '44444444-4444-4444-4444-444444444444',
                            '11111111-1111-1111-1111-111111111111',
                            'operator_recovery', 'incident-manifest', 1
                        )
                        """
                    )

        assert result.applied_versions == [recovery_migration.name]


def test_crawl_run_activity_migration_uses_next_unique_prefix(repo_root: Path) -> None:
    migrations_dir = repo_root / "packages/db/src/migrations"
    activity_migration = migrations_dir / "031_crawl_run_last_activity.sql"

    assert activity_migration.exists()
    assert [path.name for path in migrations_dir.glob("031_*.sql")] == [
        activity_migration.name
    ]


def test_crawl_run_activity_migration_backfills_existing_rows(
    repo_root: Path,
    tmp_path: Path,
) -> None:
    if not postgres_binaries_available():
        return

    from egp_db.migration_runner import apply_migrations, list_migration_files

    migrations_dir = repo_root / "packages/db/src/migrations"
    activity_migration = migrations_dir / "031_crawl_run_last_activity.sql"
    staged_migrations = tmp_path / "crawl-run-activity-migrations"
    staged_migrations.mkdir()
    for migration in list_migration_files(migrations_dir):
        if migration.name < activity_migration.name:
            copy2(migration, staged_migrations / migration.name)

    with TempPostgresCluster() as cluster:
        cluster.create_database("egp_crawl_run_activity_migration_test")
        database_url = cluster.database_url("egp_crawl_run_activity_migration_test")
        apply_migrations(database_url=database_url, migrations_dir=staged_migrations)
        with connect(database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO tenants (id, name, slug)
                    VALUES ('11111111-1111-1111-1111-111111111111', 'LLL', 'lll')
                    """
                )
                cursor.execute(
                    """
                    INSERT INTO crawl_runs (
                        id, tenant_id, trigger_type, status, started_at, created_at
                    ) VALUES (
                        '22222222-2222-2222-2222-222222222222',
                        '11111111-1111-1111-1111-111111111111',
                        'manual', 'running',
                        '2026-07-23T01:00:00+00:00',
                        '2026-07-23T00:59:00+00:00'
                    )
                    """
                )
            connection.commit()

        copy2(activity_migration, staged_migrations / activity_migration.name)
        result = apply_migrations(
            database_url=database_url, migrations_dir=staged_migrations
        )

        with connect(database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT last_activity_at, is_nullable
                    FROM crawl_runs
                    JOIN information_schema.columns
                      ON table_name = 'crawl_runs'
                     AND column_name = 'last_activity_at'
                    WHERE id = '22222222-2222-2222-2222-222222222222'
                    """
                )
                last_activity_at, is_nullable = cursor.fetchone()

        assert result.applied_versions == [activity_migration.name]
        assert (
            last_activity_at.astimezone(UTC).isoformat() == "2026-07-23T01:00:00+00:00"
        )
        assert is_nullable == "NO"


def test_discovery_failure_codes_are_present_in_constraint_migrations(
    repo_root: Path,
) -> None:
    migrations_dir = repo_root / "packages/db/src/migrations"
    lease_migration = migrations_dir / "032_discovery_job_leases.sql"
    exact_canary_migration = migrations_dir / "040_exact_canary_failure_codes.sql"

    assert lease_migration.exists()
    assert exact_canary_migration.exists()
    assert [path.name for path in migrations_dir.glob("032_*.sql")] == [
        lease_migration.name
    ]
    migration_sql = "\n".join(
        (
            lease_migration.read_text(encoding="utf-8"),
            exact_canary_migration.read_text(encoding="utf-8"),
        )
    )
    for failure_code in DiscoveryFailureCode:
        assert f"'{failure_code.value}'" in migration_sql


def test_discovery_job_lease_migration_guards_inflight_and_preserves_unstarted_jobs(
    repo_root: Path,
    tmp_path: Path,
) -> None:
    if not postgres_binaries_available():
        return

    from egp_db.migration_runner import apply_migrations, list_migration_files

    migrations_dir = repo_root / "packages/db/src/migrations"
    lease_migration = migrations_dir / "032_discovery_job_leases.sql"
    staged_migrations = tmp_path / "discovery-job-lease-migrations"
    staged_migrations.mkdir()
    for migration in list_migration_files(migrations_dir):
        if migration.name < lease_migration.name:
            copy2(migration, staged_migrations / migration.name)

    with TempPostgresCluster() as cluster:
        cluster.create_database("egp_discovery_job_lease_migration_test")
        database_url = cluster.database_url("egp_discovery_job_lease_migration_test")
        apply_migrations(database_url=database_url, migrations_dir=staged_migrations)
        with connect(database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO tenants (id, name, slug)
                    VALUES ('11111111-1111-1111-1111-111111111111', 'Lease', 'lease')
                    """
                )
                cursor.execute(
                    """
                    INSERT INTO crawl_profiles (
                        id, tenant_id, name, profile_type, is_active,
                        max_pages_per_keyword, close_consulting_after_days,
                        close_stale_after_days
                    ) VALUES (
                        '22222222-2222-2222-2222-222222222222',
                        '11111111-1111-1111-1111-111111111111',
                        'Lease Profile', 'custom', TRUE, 15, 30, 45
                    )
                    """
                )
                cursor.execute(
                    """
                    INSERT INTO discovery_jobs (
                        id, tenant_id, profile_id, profile_type, keyword,
                        trigger_type, live, job_status, attempt_count,
                        next_attempt_at, processing_started_at
                    ) VALUES
                    (
                        '33333333-3333-3333-3333-333333333333',
                        '11111111-1111-1111-1111-111111111111',
                        '22222222-2222-2222-2222-222222222222',
                        'custom', 'lease', 'manual', TRUE, 'pending', 0,
                        '2026-07-23T01:00:00+00:00',
                        '2026-07-23T01:01:00+00:00'
                    ),
                    (
                        '44444444-4444-4444-4444-444444444444',
                        '11111111-1111-1111-1111-111111111111',
                        '22222222-2222-2222-2222-222222222222',
                        'custom', 'unstarted', 'manual', TRUE, 'pending', 0,
                        '2026-07-23T01:00:00+00:00',
                        NULL
                    )
                    """
                )
            connection.commit()

        copy2(lease_migration, staged_migrations / lease_migration.name)
        result = apply_migrations(
            database_url=database_url, migrations_dir=staged_migrations
        )

        with connect(database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT claim_token, lease_expires_at, lease_heartbeat_at, last_error_code
                    FROM discovery_jobs
                    ORDER BY id
                    """
                )
                lease_fields = cursor.fetchall()

        assert result.applied_versions == [lease_migration.name]
        assert lease_fields == [
            (
                UUID("00000000-0000-0000-0000-000000000000"),
                datetime.fromisoformat("2026-07-23T04:01:00+00:00"),
                datetime.fromisoformat("2026-07-23T01:01:00+00:00"),
                None,
            ),
            (None, None, None, None),
        ]

        with connect(database_url) as connection:
            with pytest.raises(CheckViolation):
                with connection.cursor() as cursor:
                    cursor.execute(
                        """
                        UPDATE discovery_jobs
                        SET last_error_code = 'not-a-real-code'
                        WHERE id = '44444444-4444-4444-4444-444444444444'
                        """
                    )


def test_load_verified_migration_digests_returns_exact_sha256_map(
    repo_root: Path,
) -> None:
    from egp_db.migration_runner import load_verified_migration_digests

    migrations_dir = repo_root / "packages/db/src/migrations"
    expected = {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(migrations_dir.glob("*.sql"))
    }

    actual = load_verified_migration_digests(migrations_dir, require_manifest=True)

    assert actual == expected
    assert len(actual) > 0


def test_load_verified_migration_digests_adversarial_manifest_matrix(
    tmp_path: Path,
) -> None:
    from egp_db.migration_runner import (
        MigrationManifestError,
        MigrationManifestUnavailableError,
        load_verified_migration_digests,
    )

    missing_dir = tmp_path / "does-not-exist"
    with pytest.raises(MigrationManifestUnavailableError) as missing_exc:
        load_verified_migration_digests(missing_dir, require_manifest=True)
    assert str(tmp_path) not in str(missing_exc.value)

    empty_dir = tmp_path / "empty-dir"
    empty_dir.mkdir()
    with pytest.raises(MigrationManifestUnavailableError) as empty_exc:
        load_verified_migration_digests(empty_dir, require_manifest=True)
    assert str(tmp_path) not in str(empty_exc.value)

    def _make_dir(name: str) -> Path:
        target = tmp_path / name
        target.mkdir()
        (target / "001_first.sql").write_text("SELECT 1;\n", encoding="utf-8")
        (target / "002_second.sql").write_text("SELECT 2;\n", encoding="utf-8")
        return target

    def _assert_invalid_manifest(target: Path, **kwargs: object) -> None:
        with pytest.raises(MigrationManifestError) as exc_info:
            load_verified_migration_digests(target, require_manifest=True, **kwargs)  # type: ignore[arg-type]
        assert not isinstance(exc_info.value, MigrationManifestUnavailableError)
        assert str(tmp_path) not in str(exc_info.value)

    # Missing manifest when .sql files exist -> invalid (not unavailable)
    no_manifest = _make_dir("no-manifest")
    _assert_invalid_manifest(no_manifest)

    # 0-byte manifest
    zero_byte = _make_dir("zero-byte")
    (zero_byte / "manifest.sha256").write_bytes(b"")
    _assert_invalid_manifest(zero_byte)

    # Blank-only manifest
    blank_manifest = _make_dir("blank-manifest")
    (blank_manifest / "manifest.sha256").write_text("   \n\n", encoding="utf-8")
    _assert_invalid_manifest(blank_manifest)

    # Invalid UTF-8 manifest
    bad_utf8 = _make_dir("bad-utf8")
    (bad_utf8 / "manifest.sha256").write_bytes(b"\xff\xfe\xfd")
    _assert_invalid_manifest(bad_utf8)

    # Malformed line
    malformed = _make_dir("malformed")
    (malformed / "manifest.sha256").write_text(
        "not-a-digest  001_first.sql\n", encoding="utf-8"
    )
    _assert_invalid_manifest(malformed)

    # Embedded blank line
    d1 = hashlib.sha256(b"SELECT 1;\n").hexdigest()
    d2 = hashlib.sha256(b"SELECT 2;\n").hexdigest()
    embedded_blank = _make_dir("embedded-blank")
    (embedded_blank / "manifest.sha256").write_text(
        f"{d1}  001_first.sql\n\n{d2}  002_second.sql\n", encoding="utf-8"
    )
    _assert_invalid_manifest(embedded_blank)

    # Missing trailing newline (canonical parity with check_migration_manifest.py)
    no_trailing_nl = _make_dir("no-trailing-nl")
    (no_trailing_nl / "manifest.sha256").write_text(
        f"{d1}  001_first.sql\n{d2}  002_second.sql", encoding="utf-8"
    )
    _assert_invalid_manifest(no_trailing_nl)

    # CRLF line endings
    crlf_dir = _make_dir("crlf")
    (crlf_dir / "manifest.sha256").write_bytes(
        f"{d1}  001_first.sql\r\n{d2}  002_second.sql\r\n".encode("utf-8")
    )
    _assert_invalid_manifest(crlf_dir)

    # Reordered entries (non-canonical order)
    reordered = _make_dir("reordered")
    (reordered / "manifest.sha256").write_text(
        f"{d2}  002_second.sql\n{d1}  001_first.sql\n", encoding="utf-8"
    )
    _assert_invalid_manifest(reordered)

    # Duplicate name
    duplicate = _make_dir("duplicate")
    (duplicate / "manifest.sha256").write_text(
        f"{d1}  001_first.sql\n{d1}  001_first.sql\n{d2}  002_second.sql\n",
        encoding="utf-8",
    )
    _assert_invalid_manifest(duplicate)

    # Unsafe name
    unsafe = _make_dir("unsafe")
    (unsafe / "manifest.sha256").write_text(
        f"{d1}  ../001_first.sql\n{d2}  002_second.sql\n", encoding="utf-8"
    )
    _assert_invalid_manifest(unsafe)

    # Uppercase hex digest
    uppercase = _make_dir("uppercase")
    (uppercase / "manifest.sha256").write_text(
        f"{d1.upper()}  001_first.sql\n{d2}  002_second.sql\n", encoding="utf-8"
    )
    _assert_invalid_manifest(uppercase)

    # Extra entry
    extra = _make_dir("extra")
    (extra / "manifest.sha256").write_text(
        f"{d1}  001_first.sql\n{d2}  002_second.sql\n{'a' * 64}  003_extra.sql\n",
        encoding="utf-8",
    )
    _assert_invalid_manifest(extra)

    # Missing entry
    missing_entry = _make_dir("missing-entry")
    (missing_entry / "manifest.sha256").write_text(
        f"{d1}  001_first.sql\n", encoding="utf-8"
    )
    _assert_invalid_manifest(missing_entry)

    # Changed .sql bytes
    drifted = _make_dir("drifted")
    _write_manifest(drifted)
    (drifted / "002_second.sql").write_text("SELECT 999;\n", encoding="utf-8")
    _assert_invalid_manifest(drifted)

    # Symlinked .sql file
    external_sql = tmp_path / "outside.sql"
    external_sql.write_text("SELECT 1;\n", encoding="utf-8")
    symlink_sql_dir = tmp_path / "symlink-sql"
    symlink_sql_dir.mkdir()
    (symlink_sql_dir / "001_link.sql").symlink_to(external_sql)
    (symlink_sql_dir / "manifest.sha256").write_text(
        f"{d1}  001_link.sql\n", encoding="utf-8"
    )
    _assert_invalid_manifest(symlink_sql_dir)

    # Symlinked manifest.sha256
    external_manifest = tmp_path / "outside.sha256"
    external_manifest.write_text(
        f"{d1}  001_first.sql\n{d2}  002_second.sql\n", encoding="utf-8"
    )
    symlink_manifest_dir = _make_dir("symlink-manifest")
    (symlink_manifest_dir / "manifest.sha256").symlink_to(external_manifest)
    _assert_invalid_manifest(symlink_manifest_dir)

    # Named pipe (FIFO) at manifest.sha256 and at .sql entry must fail immediately
    if hasattr(os, "mkfifo"):
        fifo_manifest_dir = _make_dir("fifo-manifest")
        os.mkfifo(fifo_manifest_dir / "manifest.sha256")
        _assert_invalid_manifest(fifo_manifest_dir)

        fifo_sql_dir = tmp_path / "fifo-sql"
        fifo_sql_dir.mkdir()
        os.mkfifo(fifo_sql_dir / "001_pipe.sql")
        (fifo_sql_dir / "manifest.sha256").write_text(
            f"{d1}  001_pipe.sql\n", encoding="utf-8"
        )
        _assert_invalid_manifest(fifo_sql_dir)

    # Resource bounds: file count, total bytes, and non-int rejection
    bounded_dir = _make_dir("bounded")
    _write_manifest(bounded_dir)
    _assert_invalid_manifest(bounded_dir, max_files=1)
    _assert_invalid_manifest(bounded_dir, max_total_bytes=5)
    with pytest.raises(ValueError):
        load_verified_migration_digests(
            bounded_dir,
            require_manifest=True,
            max_files=1.5,  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError):
        load_verified_migration_digests(
            bounded_dir,
            require_manifest=True,
            max_total_bytes=float("inf"),  # type: ignore[arg-type]
        )


def test_load_verified_migration_digests_handles_lstat_permission_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from egp_db.migration_runner import (
        MigrationManifestError,
        MigrationManifestUnavailableError,
        load_verified_migration_digests,
    )

    target = tmp_path / "perm-dir"
    target.mkdir()
    (target / "001_init.sql").write_text("SELECT 1;\n", encoding="utf-8")
    _write_manifest(target)

    original_lstat = Path.lstat

    def _deny_manifest(self: Path) -> os.stat_result:
        if self.name == "manifest.sha256":
            raise PermissionError(13, "Permission denied", str(self))
        return original_lstat(self)

    monkeypatch.setattr(Path, "lstat", _deny_manifest)
    with pytest.raises(MigrationManifestError) as exc_info:
        load_verified_migration_digests(target, require_manifest=True)
    assert not isinstance(exc_info.value, MigrationManifestUnavailableError)
    assert str(tmp_path) not in str(exc_info.value)
