"""Regression tests for pytest environment and workspace hygiene."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_ambient_session_cookie_env_is_isolated_by_default() -> None:
    assert "EGP_SESSION_COOKIE_SECURE" not in os.environ
    assert "EGP_SESSION_COOKIE_SAMESITE" not in os.environ


def test_http_testserver_cookie_tests_ignore_ambient_secure_cookie_env() -> None:
    env = {
        **os.environ,
        "EGP_SESSION_COOKIE_SECURE": "true",
        "EGP_SESSION_COOKIE_SAMESITE": "none",
    }
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "tests/phase4/test_auth_api.py::test_login_sets_http_only_session_cookie_and_me_reads_session",
        ],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, (
        "Cookie-authenticated http://testserver test failed under ambient "
        "EGP_SESSION_COOKIE_SECURE=true / EGP_SESSION_COOKIE_SAMESITE=none:\n"
        f"STDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    )


def test_spawner_tests_do_not_hardcode_relative_test_sqlite3() -> None:
    for rel_path in (
        "tests/phase1/test_structured_logging.py",
        "tests/phase2/test_immediate_discover.py",
    ):
        text = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
        assert "sqlite+pysqlite:///test.sqlite3" not in text, (
            f"{rel_path} must not hardcode relative sqlite+pysqlite:///test.sqlite3"
        )
