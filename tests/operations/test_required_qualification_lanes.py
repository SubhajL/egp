"""PR-0B-2: Required qualification lanes, toolchain pinning, and fail-loud DB preconditions."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
CI_WORKFLOW_PATH = REPO_ROOT / ".github/workflows/ci.yml"
WEB_TESTS_TSCONFIG_PATH = REPO_ROOT / "apps/web/tsconfig.tests.json"

REQUIRED_JOB_NAMES: dict[str, str] = {
    "lint-python": "Python Lint & Format",
    "lint-frontend": "Frontend Lint & Typecheck",
    "db-migrations": "Database Migrations",
    "test-python": "Python Tests",
    "test-frontend": "Frontend Build",
    "critical-playwright": "Critical Playwright Smoke",
    "build": "Build Docker Images",
}

REQUIRED_CI_POSTGRES_CONTRACTS: tuple[str, ...] = (
    "tests/phase1/test_migration_runner.py::test_ci_postgres_records_exact_migration_set",
    "tests/phase1/test_api_readiness.py::test_ci_postgres_readiness_accepts_exact_migration_set",
    "tests/operations/test_session_activity_postgres.py::test_ci_postgres_activity_touch_contract",
    "tests/operations/test_f7_terminalization_postgres.py::test_f7_ci_postgres_contract",
)


def _load_workflow() -> dict[str, object]:
    with CI_WORKFLOW_PATH.open(encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def _discover_tracked_python_tests(repo_root: Path) -> list[str]:
    completed = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )
    results: list[str] = []
    for rel in completed.stdout.splitlines():
        path = Path(rel)
        if path.suffix == ".py" and path.name.startswith("test_"):
            results.append(rel)
    return sorted(results)


def validate_qualification_workflow(
    workflow: dict[str, object],
    *,
    tracked_python_tests: list[str],
) -> list[str]:
    """Return a list of qualification policy violations for a CI workflow dict."""
    errors: list[str] = []
    env = workflow.get("env")
    if not isinstance(env, dict):
        return ["missing top-level env block"]
    if str(env.get("PYTHON_VERSION")) != "3.12":
        errors.append(
            f"PYTHON_VERSION must be '3.12', got {env.get('PYTHON_VERSION')!r}"
        )
    if str(env.get("NODE_VERSION")) != "22":
        errors.append(f"NODE_VERSION must be '22', got {env.get('NODE_VERSION')!r}")
    if str(env.get("UV_VERSION")) != "0.11.32":
        errors.append(f"UV_VERSION must be '0.11.32', got {env.get('UV_VERSION')!r}")
    if str(env.get("POSTGRES_MAJOR_VERSION")) != "15":
        errors.append(
            "POSTGRES_MAJOR_VERSION must be '15', "
            f"got {env.get('POSTGRES_MAJOR_VERSION')!r}"
        )

    jobs = workflow.get("jobs")
    if not isinstance(jobs, dict):
        return [*errors, "missing jobs mapping"]

    for job_id, display_name in REQUIRED_JOB_NAMES.items():
        if job_id not in jobs:
            errors.append(f"missing required job {job_id!r}")
            continue
        job = jobs[job_id]
        if not isinstance(job, dict) or job.get("name") != display_name:
            errors.append(f"job {job_id!r} display name must stay {display_name!r}")
        steps = job.get("steps")
        if not isinstance(steps, list):
            errors.append(f"job {job_id!r} missing steps list")
            continue
        for step in steps:
            if not isinstance(step, dict):
                continue
            if step.get("continue-on-error"):
                errors.append(
                    f"job {job_id!r} step {step.get('name')!r} sets continue-on-error"
                )
            if str(step.get("if", "")).strip().lower() == "false":
                errors.append(
                    f"job {job_id!r} step {step.get('name')!r} is disabled with if: false"
                )

    def _steps_of(job_id: str) -> list[dict[str, object]]:
        job = jobs.get(job_id)
        if not isinstance(job, dict):
            return []
        steps = job.get("steps")
        return (
            [s for s in steps if isinstance(s, dict)] if isinstance(steps, list) else []
        )

    def _all_runs(job_id: str) -> str:
        return "\n".join(str(step.get("run", "")) for step in _steps_of(job_id))

    # Python 3.12 runtime assertions in Python jobs
    for py_job in ("lint-python", "db-migrations", "test-python"):
        runs = _all_runs(py_job)
        if "sys.version_info[:2] == (3, 12)" not in runs:
            errors.append(
                f"job {py_job!r} lacks explicit Python 3.12 runtime assertion"
            )

    # Node 22 runtime assertions in frontend jobs
    for node_job in ("lint-frontend", "test-frontend", "critical-playwright"):
        runs = _all_runs(node_job)
        if "process.versions.node" not in runs or "22" not in runs:
            errors.append(f"job {node_job!r} lacks explicit Node 22 runtime assertion")

    # lint-python compileall check
    if "python -m compileall" not in _all_runs("lint-python"):
        errors.append("lint-python must run python -m compileall")

    # db-migrations: postgres:15-alpine, PG15 major verification, and all 4 contracts
    db_job = jobs.get("db-migrations")
    if isinstance(db_job, dict):
        pg_service = (db_job.get("services") or {}).get("postgres")  # type: ignore[union-attr]
        if not isinstance(pg_service, dict) or not str(
            pg_service.get("image", "")
        ).startswith("postgres:15"):
            errors.append("db-migrations postgres service must use postgres:15*")
        db_runs = _all_runs("db-migrations")
        if "verify_postgres_server_major" not in db_runs:
            errors.append("db-migrations must verify running PG15 server major version")
        if "egp_db.tenant_integrity_audit" not in db_runs:
            errors.append("db-migrations must run the read-only tenant integrity audit")
        contract_step = next(
            (
                s
                for s in _steps_of("db-migrations")
                if s.get("name") == "Run PostgreSQL API contracts"
            ),
            None,
        )
        if contract_step is None:
            errors.append("db-migrations missing 'Run PostgreSQL API contracts' step")
        else:
            step_env = contract_step.get("env") or {}
            if str(step_env.get("EGP_CI_POSTGRES_CONTRACT")) != "1":  # type: ignore[union-attr]
                errors.append(
                    "db-migrations contract step must set EGP_CI_POSTGRES_CONTRACT=1"
                )
            run_text = str(contract_step.get("run", ""))
            for node_id in REQUIRED_CI_POSTGRES_CONTRACTS:
                if node_id not in run_text:
                    errors.append(f"db-migrations missing CI contract {node_id}")

    # test-python: PG15 binaries installed & verified, EGP_REQUIRE_POSTGRES_TESTS=1,
    # and pytest covers every tracked Python test file (including root test_egp_crawler.py)
    test_py_job = jobs.get("test-python")
    if isinstance(test_py_job, dict):
        pg_service = (test_py_job.get("services") or {}).get("postgres")  # type: ignore[union-attr]
        if not isinstance(pg_service, dict) or not str(
            pg_service.get("image", "")
        ).startswith("postgres:15"):
            errors.append("test-python postgres service must use postgres:15*")
        py_runs = _all_runs("test-python")
        if (
            "postgresql-15" not in py_runs
            or "/usr/lib/postgresql/15/bin" not in py_runs
        ):
            errors.append(
                "test-python must provision native PostgreSQL 15 binaries on PATH"
            )
        if "verify_postgres_server_major" not in py_runs:
            errors.append("test-python must verify PG15 server major version")
        if "resolve_postgres_binaries" not in py_runs:
            errors.append("test-python must verify native PG15 binaries before pytest")
        pytest_step = next(
            (
                s
                for s in _steps_of("test-python")
                if s.get("name") == "Run Python tests"
            ),
            None,
        )
        if pytest_step is None:
            errors.append("test-python missing 'Run Python tests' step")
        else:
            step_env = pytest_step.get("env") or {}
            if str(step_env.get("EGP_REQUIRE_POSTGRES_TESTS")) != "1":  # type: ignore[union-attr]
                errors.append("test-python must set EGP_REQUIRE_POSTGRES_TESTS=1")
            run_text = str(pytest_step.get("run", ""))
            if "|| true" in run_text:
                errors.append(
                    "test-python pytest command must not mask failures with || true"
                )
            tokens = run_text.split()
            if "test_egp_crawler.py" not in tokens:
                errors.append(
                    "test-python pytest command omits root test_egp_crawler.py"
                )
            covered_prefixes = tuple(
                tok.rstrip("/")
                for tok in tokens
                if tok
                in {
                    "test_egp_crawler.py",
                    "tests/",
                    "tests",
                    "apps/",
                    "apps",
                    "packages/",
                    "packages",
                }
            )
            for test_rel in tracked_python_tests:
                if not any(
                    test_rel == prefix or test_rel.startswith(f"{prefix}/")
                    for prefix in covered_prefixes
                ):
                    errors.append(
                        f"tracked Python test {test_rel!r} is not covered by test-python pytest paths"
                    )

    # lint-frontend: runs both app typecheck and dedicated test tsconfig typecheck
    lint_fe_runs = _all_runs("lint-frontend")
    if "npm run typecheck" not in lint_fe_runs:
        errors.append("lint-frontend must run npm run typecheck")
    if "npx tsc -p tsconfig.tests.json --noEmit" not in lint_fe_runs:
        errors.append("lint-frontend must run npx tsc -p tsconfig.tests.json --noEmit")

    # critical-playwright: preserves exact critical step AND runs full mocked suite
    pw_steps = _steps_of("critical-playwright")
    crit_step = next(
        (s for s in pw_steps if s.get("name") == "Run critical Playwright smoke"), None
    )
    if crit_step is None or crit_step.get("run") != "npm run test:e2e:critical":
        errors.append(
            "critical-playwright must preserve 'Run critical Playwright smoke' exactly"
        )
    if not any(
        s.get("run") == "npm run test:e2e" and s.get("working-directory") == "apps/web"
        for s in pw_steps
    ):
        errors.append(
            "critical-playwright must also execute full mocked suite 'npm run test:e2e'"
        )

    return errors


def test_required_database_and_legacy_suites_cannot_silently_skip() -> None:
    workflow = _load_workflow()
    tracked_tests = _discover_tracked_python_tests(REPO_ROOT)
    assert "test_egp_crawler.py" in tracked_tests

    violations = validate_qualification_workflow(
        workflow,
        tracked_python_tests=tracked_tests,
    )
    assert violations == [], f"CI qualification violations: {violations}"


def test_negative_omitted_suite_wrong_toolchain_and_masking_fail_qualification() -> (
    None
):
    tracked_tests = _discover_tracked_python_tests(REPO_ROOT)

    # 1. Dropping root legacy crawler suite must fail loudly
    wf_no_legacy = _load_workflow()
    for step in wf_no_legacy["jobs"]["test-python"]["steps"]:  # type: ignore[index]
        if step.get("name") == "Run Python tests":
            step["run"] = (
                "uv run --frozen python -m pytest tests/ apps/ packages/ -v --tb=short"
            )
    violations = validate_qualification_workflow(
        wf_no_legacy, tracked_python_tests=tracked_tests
    )
    assert any("test_egp_crawler.py" in msg for msg in violations)

    # 2. Wrong Python / Node / PG version must fail loudly
    wf_bad_toolchain = _load_workflow()
    wf_bad_toolchain["env"]["PYTHON_VERSION"] = "3.11"  # type: ignore[index]
    wf_bad_toolchain["env"]["NODE_VERSION"] = "20"  # type: ignore[index]
    wf_bad_toolchain["env"]["POSTGRES_MAJOR_VERSION"] = "14"  # type: ignore[index]
    violations = validate_qualification_workflow(
        wf_bad_toolchain, tracked_python_tests=tracked_tests
    )
    assert any("PYTHON_VERSION" in msg for msg in violations)
    assert any("NODE_VERSION" in msg for msg in violations)
    assert any("POSTGRES_MAJOR_VERSION" in msg for msg in violations)

    # 3. Missing EGP_REQUIRE_POSTGRES_TESTS=1 or continue-on-error must fail loudly
    wf_soft_db = _load_workflow()
    for step in wf_soft_db["jobs"]["test-python"]["steps"]:  # type: ignore[index]
        if step.get("name") == "Run Python tests":
            step["env"] = {}
            step["continue-on-error"] = True
    violations = validate_qualification_workflow(
        wf_soft_db, tracked_python_tests=tracked_tests
    )
    assert any("EGP_REQUIRE_POSTGRES_TESTS" in msg for msg in violations)
    assert any("continue-on-error" in msg for msg in violations)


def test_web_tests_tsconfig_covers_all_web_tests_in_strict_non_incremental_mode() -> (
    None
):
    assert WEB_TESTS_TSCONFIG_PATH.is_file(), "apps/web/tsconfig.tests.json must exist"
    config = json.loads(WEB_TESTS_TSCONFIG_PATH.read_text(encoding="utf-8"))
    assert config["extends"] == "./tsconfig.typecheck.json"
    assert config["compilerOptions"]["incremental"] is False
    assert config["compilerOptions"]["noEmit"] is True
    includes = set(config["include"])
    assert {
        "next-env.d.ts",
        "src/**/*.ts",
        "src/**/*.tsx",
        "tests/**/*.ts",
        "tests/**/*.tsx",
        "vitest.config.ts",
        "playwright.config.ts",
    } <= includes


@pytest.mark.parametrize(
    "node_id",
    [
        "tests/phase1/test_dev_postgres.py::test_run_phase1_postgres_project_and_run_smoke_round_trips_repositories",
        "tests/phase1/test_migration_runner.py::test_migration_runner_applies_and_records_all_versions",
        "tests/phase1/test_api_readiness.py::test_ready_fails_when_migration_is_missing",
    ],
)
def test_mandatory_db_precondition_hard_fails_owned_and_protected_suites_when_pg15_absent(
    tmp_path: Path, node_id: str
) -> None:
    """When EGP_REQUIRE_POSTGRES_TESTS=1 and PG15 is absent/wrong-major, both owned and
    unchanged protected tests must fail loudly with the PostgreSQL diagnostic — never skip."""
    pg14_dir = tmp_path / "pg14-only"
    pg14_dir.mkdir()
    for tool in ("initdb", "pg_ctl", "psql", "postgres"):
        script = pg14_dir / tool
        script.write_text(
            f"#!/bin/sh\necho '{tool} (PostgreSQL) 14.15'\n", encoding="utf-8"
        )
        script.chmod(script.stat().st_mode | stat.S_IXUSR)

    env = dict(os.environ)
    env["PATH"] = str(pg14_dir)
    env["EGP_REQUIRE_POSTGRES_TESTS"] = "1"
    env.pop("EGP_POSTGRES_BIN_DIR", None)

    completed = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", node_id],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    combined = completed.stdout + completed.stderr
    assert completed.returncode != 0, f"expected hard failure, got exit 0:\n{combined}"
    assert "PostgresVersionMismatchError" in combined
    assert re.search(r"major version 14.*required PostgreSQL 15", combined)
