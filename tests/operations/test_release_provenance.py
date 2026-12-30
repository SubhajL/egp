from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import stat
import subprocess

import pytest
import yaml


REPO_ROOT = Path(__file__).resolve().parents[2]
TARGET_SHA = "f1e8182cdabb07b8c890b5a2ad2d8f1672e0125a"
RELEASE_COMPOSE_PATH = REPO_ROOT / "docker-compose.release.yml"
API_IMAGE_SERVICES = (
    "migrate",
    "api",
    "webhook-executor",
    "crawler-agent-inbox-executor",
)
WORKER_IMAGE_SERVICES = ("discovery-executor",)


def _compose(path: Path) -> dict[str, object]:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _workflow_triggers(workflow: dict[object, object]) -> dict[str, object]:
    """Return workflow triggers safely even when PyYAML parses `on:` as True."""

    raw = workflow.get("on") if "on" in workflow else workflow.get(True)
    if isinstance(raw, dict):
        return {str(key): value for key, value in raw.items()}
    if isinstance(raw, str):
        return {raw: None}
    if isinstance(raw, list):
        return {str(item): None for item in raw}
    return {}


def assert_publish_workflow_quarantined(workflow: dict[object, object]) -> None:
    """Assert publish-images.yml is strictly quarantined pending PR-4C-2."""

    triggers = _workflow_triggers(workflow)
    assert set(triggers.keys()) == {"workflow_dispatch"}, (
        f"publish-images.yml must only allow workflow_dispatch, got {sorted(triggers)}"
    )
    assert workflow.get("permissions") == {"contents": "read"}, (
        f"publish-images.yml permissions must be read-only, got {workflow.get('permissions')!r}"
    )

    jobs = workflow.get("jobs")
    assert isinstance(jobs, dict) and jobs, (
        "publish-images.yml must define a quarantine job"
    )
    serialized = yaml.safe_dump(workflow, sort_keys=True)
    forbidden_tokens = (
        "actions/checkout",
        "docker/login-action",
        "docker/build-push-action",
        "docker build",
        "docker push",
        ":latest",
        "packages: write",
    )
    for token in forbidden_tokens:
        assert token not in serialized, (
            f"quarantined publish-images.yml must not contain {token!r}"
        )

    for job_name, job in jobs.items():
        assert isinstance(job, dict)
        assert "uses" not in job, (
            f"quarantined job {job_name!r} must not call reusable workflows: {job.get('uses')!r}"
        )
        assert not job.get("continue-on-error", False), (
            f"quarantined job {job_name!r} must not set continue-on-error"
        )
        assert "if" not in job, (
            f"quarantined job {job_name!r} must not be conditional: {job.get('if')!r}"
        )
        job_perms = job.get("permissions")
        assert job_perms is None or job_perms == {"contents": "read"}, (
            f"quarantined job {job_name!r} must not elevate permissions: {job_perms!r}"
        )
        steps = job.get("steps")
        assert isinstance(steps, list) and steps, (
            f"quarantined job {job_name!r} must define fail-closed steps"
        )
        has_unconditional_exit = False
        for step in steps:
            assert isinstance(step, dict)
            assert "uses" not in step, (
                f"quarantined job {job_name!r} must not execute external actions: {step.get('uses')!r}"
            )
            assert not step.get("continue-on-error", False), (
                f"quarantined job {job_name!r} step must not set continue-on-error"
            )
            assert "if" not in step, (
                f"quarantined job {job_name!r} step must not be conditional: {step.get('if')!r}"
            )
            run_script = step.get("run")
            if isinstance(run_script, str):
                executable_lines = [
                    line.strip()
                    for line in run_script.splitlines()
                    if line.strip() and not line.strip().startswith("#")
                ]

                def _is_safe_diagnostic_echo(line: str) -> bool:
                    return (
                        re.fullmatch(
                            r'echo\s+"[^"\\`$]*"(?:\s+>&2)?',
                            line,
                        )
                        is not None
                    )

                if (
                    executable_lines
                    and executable_lines[-1] == "exit 1"
                    and all(
                        _is_safe_diagnostic_echo(line) for line in executable_lines[:-1]
                    )
                ):
                    has_unconditional_exit = True
        assert has_unconditional_exit, (
            f"quarantined job {job_name!r} must fail closed with an unconditional standalone exit 1 step"
        )


@pytest.mark.parametrize(
    "dockerfile_name",
    ["apps/api/Dockerfile", "apps/worker/Dockerfile", "apps/web/Dockerfile"],
)
def test_runtime_images_embed_release_revision(dockerfile_name: str) -> None:
    dockerfile = (REPO_ROOT / dockerfile_name).read_text(encoding="utf-8")

    runtime = dockerfile.split(" AS runtime", maxsplit=1)[1]
    assert "ARG EGP_RELEASE_SHA" in runtime
    assert "ARG EGP_RELEASE_SHA=unknown" not in runtime
    assert (
        "release revision must be localdev or an exact 40-character lowercase Git SHA"
        in runtime
    )
    assert 'org.opencontainers.image.revision="${EGP_RELEASE_SHA}"' in runtime
    assert 'EGP_RELEASE_SHA="${EGP_RELEASE_SHA}"' in runtime


def test_compose_builds_every_python_image_with_release_sha() -> None:
    production = _compose(REPO_ROOT / "docker-compose.yml")["services"]
    release = _compose(RELEASE_COMPOSE_PATH)["services"]
    localdev = _compose(REPO_ROOT / "docker-compose-localdev.yml")["services"]

    for service_name in (*API_IMAGE_SERVICES, *WORKER_IMAGE_SERVICES):
        production_args = production[service_name]["build"].get("args", {})
        release_arg = release[service_name]["build"]["args"]["EGP_RELEASE_SHA"]
        localdev_arg = localdev[service_name]["build"]["args"]["EGP_RELEASE_SHA"]
        assert "EGP_RELEASE_SHA" not in production_args
        assert release_arg.startswith("${EGP_RELEASE_SHA:?")
        assert "scripts/release_compose.sh" in release_arg
        assert localdev_arg == "localdev"
        expected_dockerfile = (
            "apps/worker/Dockerfile"
            if service_name in WORKER_IMAGE_SERVICES
            else "apps/api/Dockerfile"
        )
        assert release[service_name]["build"]["context"] == "."
        assert release[service_name]["build"]["dockerfile"] == expected_dockerfile
        assert release[service_name]["environment"]["EGP_RELEASE_SHA"] == release_arg
        assert "EGP_RELEASE_SHA" not in production[service_name].get("environment", {})
        assert "EGP_RELEASE_SHA" not in localdev[service_name].get("environment", {})

    assert localdev["web"]["build"]["args"]["EGP_RELEASE_SHA"] == "localdev"


def test_pg_tunnel_overlay_header_uses_governed_release_wrapper() -> None:
    header = (
        (REPO_ROOT / "docker-compose.pg-tunnel.yml")
        .read_text(encoding="utf-8")
        .split("services:", maxsplit=1)[0]
    )

    assert "./scripts/release_compose.sh --with-pg-tunnel" in header
    assert "docker compose" not in header
    assert "--scale discovery-executor=0" not in header
    assert "-f docker-compose" not in header


def test_ci_builds_once_stamps_exact_commit_sha_and_quarantines_direct_publish() -> (
    None
):
    ci = yaml.safe_load((REPO_ROOT / ".github/workflows/ci.yml").read_text())
    build_job = ci["jobs"]["build"]
    steps = {step.get("name"): step for step in build_job["steps"]}

    for step_name, archive_name, tag in (
        ("Validate API Docker image", "egp-api.oci.tar", "egp-api:ci"),
        ("Validate Worker Docker image", "egp-worker.oci.tar", "egp-worker:ci"),
        ("Validate Frontend Docker image", "egp-web.oci.tar", "egp-web:ci"),
    ):
        run_text = steps[step_name]["run"]
        assert "--build-arg EGP_RELEASE_SHA=${GITHUB_SHA}" in run_text
        assert "docker buildx build" in run_text
        assert "--platform linux/amd64" in run_text
        assert "--provenance=false" in run_text
        assert "--sbom=false" in run_text
        assert f"type=oci,dest=dist/release-candidates/{archive_name}" in run_text
        assert (
            f"skopeo copy oci-archive:dist/release-candidates/{archive_name} "
            f"docker-daemon:{tag}"
        ) in run_text

    assert steps["Smoke runtime images"]["env"]["EGP_EXPECTED_RELEASE_SHA"] == (
        "${{ github.sha }}"
    )
    assert (
        "capture_completion_reconcile --help"
        in (steps["Probe capture-completion reconciler CLI"]["run"])
    )
    smoke_web = steps["Smoke Frontend Docker image"]
    assert smoke_web["env"]["EGP_EXPECTED_RELEASE_SHA"] == "${{ github.sha }}"
    assert smoke_web["run"] == "./scripts/smoke_web_image.sh egp-web:ci"

    web_build_run = steps["Validate Frontend Docker image"]["run"]
    assert '"NEXT_PUBLIC_EGP_API_BASE_URL=${WEB_API_BASE_URL}"' in web_build_run
    assert '"NEXT_PUBLIC_SITE_URL=${WEB_SITE_URL}"' in web_build_run

    manifest_step = steps["Generate release manifest"]["run"]
    assert "skopeo inspect --raw docker-daemon:egp-api:ci" in manifest_step
    assert "skopeo inspect --raw docker-daemon:egp-worker:ci" in manifest_step
    assert "skopeo inspect --raw docker-daemon:egp-web:ci" in manifest_step
    assert "python3 -m scripts.release_manifest generate" in manifest_step
    assert "--expected-api-image-id" in manifest_step
    assert "--expected-worker-image-id" in manifest_step
    assert "--expected-web-image-id" in manifest_step

    upload_step = steps["Upload release candidate bundle"]
    assert upload_step["uses"] == "actions/upload-artifact@v4"
    assert upload_step["with"]["name"] == "release-candidates-${{ github.sha }}"
    assert upload_step["with"]["if-no-files-found"] == "error"
    assert upload_step["with"]["overwrite"] is False

    publish = yaml.safe_load(
        (REPO_ROOT / ".github/workflows/publish-images.yml").read_text()
    )
    assert_publish_workflow_quarantined(publish)


def test_runtime_image_smoke_rejects_release_mismatch() -> None:
    script = (REPO_ROOT / "scripts/smoke_runtime_images.sh").read_text(encoding="utf-8")

    assert "EGP_EXPECTED_RELEASE_SHA" in script
    assert "org.opencontainers.image.revision" in script
    assert ".Config.Env" in script
    assert "release revision" in script


def _write_executable(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _minimal_release_services() -> str:
    names = (*API_IMAGE_SERVICES, *WORKER_IMAGE_SERVICES)
    return "services:\n" + "".join(f"  {name}: {{}}\n" for name in names)


def _release_compose_fixture(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    root = tmp_path / "checkout"
    script = root / "scripts/release_compose.sh"
    script.parent.mkdir(parents=True)
    shutil.copy2(REPO_ROOT / "scripts/release_compose.sh", script)
    (root / "docker-compose.yml").write_text(
        _minimal_release_services(), encoding="utf-8"
    )
    shutil.copy2(RELEASE_COMPOSE_PATH, root / "docker-compose.release.yml")
    (root / "docker-compose.pg-tunnel.yml").write_text(
        "services:\n  postgres:\n    ports:\n      - '127.0.0.1:15432:5432'\n",
        encoding="utf-8",
    )
    (root / "docker-compose.override.yml").write_text(
        "services: {}\n", encoding="utf-8"
    )

    fake_bin = tmp_path / "bin"
    _write_executable(
        fake_bin / "git",
        f"""#!/bin/sh
case "$*" in
  *"rev-parse --verify HEAD"*) printf '%s\n' "${{FAKE_GIT_SHA:-{TARGET_SHA}}}" ;;
  *"diff --cached --quiet -- docker-compose.pg-tunnel.yml"*) [ "${{FAKE_DRIVER_OVERLAY_DIRTY:-}}" != staged ] ;;
  *"diff --quiet -- docker-compose.pg-tunnel.yml"*) [ "${{FAKE_DRIVER_OVERLAY_DIRTY:-}}" != unstaged ] ;;
  *"ls-files --error-unmatch -- docker-compose.pg-tunnel.yml"*) [ "${{FAKE_DRIVER_OVERLAY_TRACKED:-1}}" = 1 ] ;;
  *"diff --cached --quiet -- docker-compose.release.yml"*) [ "${{FAKE_DRIVER_RELEASE_DIRTY:-}}" != staged ] ;;
  *"diff --quiet -- docker-compose.release.yml"*) [ "${{FAKE_DRIVER_RELEASE_DIRTY:-}}" != unstaged ] ;;
  *"ls-files --error-unmatch -- docker-compose.release.yml"*) [ "${{FAKE_DRIVER_RELEASE_TRACKED:-1}}" = 1 ] ;;
  *"diff --cached --quiet --"*) [ "${{FAKE_GIT_DIRTY:-}}" != staged ] ;;
  *"diff --quiet --"*) [ "${{FAKE_GIT_DIRTY:-}}" != unstaged ] ;;
  *"ls-files --others --ignored"*)
    [ -z "${{FAKE_IGNORED_RUNTIME:-}}" ] || printf '%s\n' 'apps/api/src/__pycache__/ignored.pyc'
    ;;
  *"ls-files --others"*)
    [ -z "${{FAKE_UNTRACKED_RUNTIME:-}}" ] || printf '%s\n' 'apps/api/src/untracked.py'
    ;;
  *) exit 0 ;;
esac
""",
    )
    _write_executable(
        fake_bin / "docker",
        """#!/bin/sh
printf 'release=%s\n' "$EGP_RELEASE_SHA"
printf 'args=%s\n' "$*"
printf 'cwd=%s\n' "$PWD"
""",
    )
    env = {
        "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
        "EGP_RELEASE_SHA": "caller-supplied-stale-value",
    }
    return script, env


def test_release_compose_derives_checkout_sha_and_overrides_caller(
    tmp_path: Path,
) -> None:
    script, env = _release_compose_fixture(tmp_path)

    result = subprocess.run(
        [str(script), "--env-file", "/etc/egp/egp.env", "up", "-d", "--build"],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert f"release={TARGET_SHA}" in result.stdout
    assert "compose" in result.stdout
    assert "docker-compose.yml" in result.stdout
    assert "docker-compose.release.yml" in result.stdout
    assert "docker-compose.pg-tunnel.yml" not in result.stdout
    assert "docker-compose.override.yml" not in result.stdout
    assert "--env-file /etc/egp/egp.env up -d --build" in result.stdout
    assert f"cwd={script.parents[1]}" in result.stdout
    args = result.stdout.split("args=", maxsplit=1)[1].splitlines()[0]
    assert args.index("docker-compose.yml") < args.index("docker-compose.release.yml")


def test_release_compose_adds_only_tracked_pg_tunnel_overlay_when_requested(
    tmp_path: Path,
) -> None:
    script, env = _release_compose_fixture(tmp_path)
    rollback_root = tmp_path / "rollback-source"
    rollback_root.mkdir()
    (rollback_root / "docker-compose.yml").write_text(
        _minimal_release_services(), encoding="utf-8"
    )

    result = subprocess.run(
        [
            str(script),
            "--source-root",
            str(rollback_root),
            "--with-pg-tunnel",
            "--env-file",
            "/etc/egp/egp.env",
            "run",
            "--rm",
            "migrate",
        ],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "docker-compose.override.yml" not in result.stdout
    args = result.stdout.split("args=", maxsplit=1)[1].splitlines()[0]
    base_index = args.index("docker-compose.yml")
    release_index = args.index("docker-compose.release.yml")
    tunnel_index = args.index("docker-compose.pg-tunnel.yml")
    assert base_index < release_index < tunnel_index
    assert "--env-file /etc/egp/egp.env run --rm migrate" in args


@pytest.mark.parametrize("dirty_state", ["staged", "unstaged"])
def test_release_compose_rejects_dirty_driver_pg_tunnel_overlay_with_source_root(
    tmp_path: Path,
    dirty_state: str,
) -> None:
    script, env = _release_compose_fixture(tmp_path)
    rollback_root = tmp_path / "rollback-source"
    rollback_root.mkdir()
    (rollback_root / "docker-compose.yml").write_text(
        _minimal_release_services(), encoding="utf-8"
    )
    env["FAKE_DRIVER_OVERLAY_DIRTY"] = dirty_state

    result = subprocess.run(
        [
            str(script),
            "--source-root",
            str(rollback_root),
            "--with-pg-tunnel",
            "config",
        ],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode != 0
    assert "trusted PostgreSQL tunnel overlay is dirty" in result.stderr
    assert "release=" not in result.stdout


@pytest.mark.parametrize("overlay_state", ["missing", "untracked"])
def test_release_compose_rejects_unavailable_driver_pg_tunnel_overlay(
    tmp_path: Path,
    overlay_state: str,
) -> None:
    script, env = _release_compose_fixture(tmp_path)
    rollback_root = tmp_path / "rollback-source"
    rollback_root.mkdir()
    (rollback_root / "docker-compose.yml").write_text(
        _minimal_release_services(), encoding="utf-8"
    )
    if overlay_state == "missing":
        (script.parents[1] / "docker-compose.pg-tunnel.yml").unlink()
    else:
        env["FAKE_DRIVER_OVERLAY_TRACKED"] = "0"

    result = subprocess.run(
        [
            str(script),
            "--source-root",
            str(rollback_root),
            "--with-pg-tunnel",
            "config",
        ],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode != 0
    assert "trusted PostgreSQL tunnel overlay is unavailable" in result.stderr
    assert "release=" not in result.stdout


@pytest.mark.parametrize(
    "overlay_state", ["missing", "untracked", "staged", "unstaged"]
)
def test_release_compose_rejects_untrusted_driver_release_overlay_with_source_root(
    tmp_path: Path,
    overlay_state: str,
) -> None:
    script, env = _release_compose_fixture(tmp_path)
    rollback_root = tmp_path / "rollback-source"
    rollback_root.mkdir()
    (rollback_root / "docker-compose.yml").write_text(
        _minimal_release_services(), encoding="utf-8"
    )
    release_overlay = script.parents[1] / "docker-compose.release.yml"
    if overlay_state == "missing":
        release_overlay.unlink()
    elif overlay_state == "untracked":
        env["FAKE_DRIVER_RELEASE_TRACKED"] = "0"
    else:
        env["FAKE_DRIVER_RELEASE_DIRTY"] = overlay_state

    result = subprocess.run(
        [str(script), "--source-root", str(rollback_root), "config"],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode != 0
    expected = (
        "trusted release Compose overlay is unavailable"
        if overlay_state in {"missing", "untracked"}
        else "trusted release Compose overlay is dirty"
    )
    assert expected in result.stderr
    assert "release=" not in result.stdout


@pytest.mark.parametrize(
    "project_directory_args",
    [
        ["--project-directory", "/tmp/untrusted-compose-root"],
        ["--project-directory=/tmp/untrusted-compose-root"],
    ],
)
def test_release_compose_rejects_caller_project_directory_override(
    tmp_path: Path,
    project_directory_args: list[str],
) -> None:
    script, env = _release_compose_fixture(tmp_path)

    result = subprocess.run(
        [str(script), *project_directory_args, "build", "api"],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode != 0
    assert "project directory override" in result.stderr
    assert "release=" not in result.stdout


def test_release_compose_can_target_clean_rollback_worktree(tmp_path: Path) -> None:
    script, env = _release_compose_fixture(tmp_path)
    rollback_root = tmp_path / "rollback-source"
    rollback_root.mkdir()
    (rollback_root / "docker-compose.yml").write_text(
        _minimal_release_services(), encoding="utf-8"
    )

    result = subprocess.run(
        [
            str(script),
            "--source-root",
            str(rollback_root),
            "--project-name",
            "egp",
            "build",
        ],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert f"cwd={rollback_root}" in result.stdout
    assert str(rollback_root / "docker-compose.yml") in result.stdout
    assert str(script.parents[1] / "docker-compose.release.yml") in result.stdout


def test_release_compose_refuses_incompatible_rollback_topology(tmp_path: Path) -> None:
    script, env = _release_compose_fixture(tmp_path)
    rollback_root = tmp_path / "pre_u7c_source"
    rollback_root.mkdir()
    (rollback_root / "docker-compose.yml").write_text(
        "services:\n  api: {}\n  discovery-executor: {}\n", encoding="utf-8"
    )

    result = subprocess.run(
        [str(script), "--source-root", str(rollback_root), "build"],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode != 0
    assert "incompatible release topology" in result.stderr
    assert "release=" not in result.stdout


@pytest.mark.parametrize("dirty_state", ["staged", "unstaged"])
def test_release_compose_refuses_tracked_source_drift(
    tmp_path: Path, dirty_state: str
) -> None:
    script, env = _release_compose_fixture(tmp_path)
    env["FAKE_GIT_DIRTY"] = dirty_state

    result = subprocess.run(
        [str(script), "build", "api"],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode != 0
    assert "tracked source is dirty" in result.stderr
    assert "release=" not in result.stdout


def test_release_compose_refuses_non_commit_revision(tmp_path: Path) -> None:
    script, env = _release_compose_fixture(tmp_path)
    env["FAKE_GIT_SHA"] = "not-a-commit"

    result = subprocess.run(
        [str(script), "build", "api"],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode != 0
    assert "exact release revision" in result.stderr
    assert "release=" not in result.stdout


def test_release_compose_refuses_untracked_runtime_source(tmp_path: Path) -> None:
    script, env = _release_compose_fixture(tmp_path)
    env["FAKE_UNTRACKED_RUNTIME"] = "1"

    result = subprocess.run(
        [str(script), "build", "api"],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode != 0
    assert "untracked runtime source" in result.stderr
    assert "release=" not in result.stdout


def test_release_compose_refuses_ignored_runtime_source(tmp_path: Path) -> None:
    script, env = _release_compose_fixture(tmp_path)
    env["FAKE_IGNORED_RUNTIME"] = "1"

    result = subprocess.run(
        [str(script), "build", "api"],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode != 0
    assert "ignored runtime source" in result.stderr
    assert "release=" not in result.stdout


def test_release_compose_ignores_implicit_override(tmp_path: Path) -> None:
    script, env = _release_compose_fixture(tmp_path)
    (script.parents[1] / "docker-compose.override.yml").write_text(
        "services:\n  api:\n    command: ['untrusted']\n    volumes:\n      - ./apps:/app\n",
        encoding="utf-8",
    )

    result = subprocess.run(
        [str(script), "build", "api"],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert f"release={TARGET_SHA}" in result.stdout
    assert "docker-compose.override.yml" not in result.stdout


@pytest.mark.parametrize(
    "file_args",
    [
        ["-f", "untrusted.yml"],
        ["-funtrusted.yml"],
        ["-f=untrusted.yml"],
        ["--file", "untrusted.yml"],
        ["--file=untrusted.yml"],
    ],
)
def test_release_compose_rejects_caller_compose_file_override(
    tmp_path: Path,
    file_args: list[str],
) -> None:
    script, env = _release_compose_fixture(tmp_path)
    (script.parents[1] / "untrusted.yml").write_text(
        "services:\n  api:\n    command: ['untrusted']\n", encoding="utf-8"
    )

    result = subprocess.run(
        [str(script), *file_args, "build", "api"],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode != 0
    assert "compose file override" in result.stderr
    assert "release=" not in result.stdout


def test_runtime_image_smoke_rejects_malformed_expected_revision(
    tmp_path: Path,
) -> None:
    fake_bin = tmp_path / "bin"
    _write_executable(fake_bin / "docker", "#!/bin/sh\nexit 99\n")
    env = {
        **os.environ,
        "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
        "EGP_EXPECTED_RELEASE_SHA": "unknown",
    }

    result = subprocess.run(
        [str(REPO_ROOT / "scripts/smoke_runtime_images.sh"), "api:test", "worker:test"],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode != 0
    assert "exact 40-character lowercase Git SHA" in result.stderr


def _remote_runner_fixture(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    root = tmp_path / "checkout"
    script = root / "scripts/run_remote_crawl.sh"
    script.parent.mkdir(parents=True)
    shutil.copy2(REPO_ROOT / "scripts/run_remote_crawl.sh", script)
    (root / ".env.remotecrawl").write_text("SAFE=1\n", encoding="utf-8")

    _write_executable(
        root / ".venv/bin/python",
        """#!/bin/sh
case "$*" in
  *"remote_crawl_guard.py check"*) exit 0 ;;
  *"remote_crawl_guard.py print-env"*) printf 'EGP_RELEASE_SHA=stale\\0' ;;
  -m*) printf '%s' "$EGP_RELEASE_SHA" ;;
  *) exit 0 ;;
esac
""",
    )
    fake_bin = tmp_path / "bin"
    _write_executable(
        fake_bin / "git",
        f"""#!/bin/sh
case "$*" in
  *"rev-parse --verify HEAD"*) printf '%s\\n' '{TARGET_SHA}' ;;
  *"diff --quiet"*) [ "${{FAKE_GIT_DIRTY:-0}}" = 0 ] ;;
  *"ls-files --others --ignored"*)
    [ -z "${{FAKE_IGNORED_RUNTIME:-}}" ] || printf '%s\n' 'apps/worker/src/__pycache__/ignored.pyc'
    ;;
  *"ls-files --others"*)
    [ -z "${{FAKE_UNTRACKED_RUNTIME:-}}" ] || printf '%s\n' 'apps/worker/src/untracked.py'
    ;;
  *) exit 0 ;;
esac
""",
    )
    env = {
        "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
        "EGP_REMOTECRAWL_ENV_FILE": str(root / ".env.remotecrawl"),
    }
    return script, env


def test_remote_runner_stamps_checkout_sha_before_runtime(tmp_path: Path) -> None:
    script, env = _remote_runner_fixture(tmp_path)

    result = subprocess.run(
        [str(script), "doctor"],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == TARGET_SHA


def test_remote_runner_refuses_tracked_source_drift(tmp_path: Path) -> None:
    script, env = _remote_runner_fixture(tmp_path)
    env["FAKE_GIT_DIRTY"] = "1"

    result = subprocess.run(
        [str(script), "doctor"],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode != 0
    assert "tracked source is dirty" in result.stderr
    assert TARGET_SHA not in result.stdout


def test_remote_runner_refuses_untracked_runtime_source(tmp_path: Path) -> None:
    script, env = _remote_runner_fixture(tmp_path)
    env["FAKE_UNTRACKED_RUNTIME"] = "1"

    result = subprocess.run(
        [str(script), "doctor"],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode != 0
    assert "untracked runtime source" in result.stderr
    assert TARGET_SHA not in result.stdout


def test_remote_runner_refuses_ignored_runtime_source(tmp_path: Path) -> None:
    script, env = _remote_runner_fixture(tmp_path)
    env["FAKE_IGNORED_RUNTIME"] = "1"

    result = subprocess.run(
        [str(script), "doctor"],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode != 0
    assert "ignored runtime source" in result.stderr
    assert TARGET_SHA not in result.stdout
