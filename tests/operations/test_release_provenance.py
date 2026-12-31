from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys

import pytest
import yaml


REPO_ROOT = Path(__file__).resolve().parents[2]
TARGET_SHA = "f1e8182cdabb07b8c890b5a2ad2d8f1672e0125a"
RELEASE_COMPOSE_PATH = REPO_ROOT / "docker-compose.release.yml"
PROMOTED_COMPOSE_PATH = REPO_ROOT / "docker-compose.promoted.yml"
API_IMAGE_SERVICES = (
    "migrate",
    "api",
    "webhook-executor",
    "crawler-agent-inbox-executor",
)
WORKER_IMAGE_SERVICES = ("discovery-executor",)


class _ComposeYamlLoader(yaml.SafeLoader):
    """YAML SafeLoader supporting Compose `!reset` tag."""


_ComposeYamlLoader.add_constructor(
    "!reset",
    lambda loader, node: (
        loader.construct_scalar(node) if isinstance(node, yaml.ScalarNode) else None
    ),
)


def _compose(path: Path) -> dict[str, object]:
    return yaml.load(path.read_text(encoding="utf-8"), Loader=_ComposeYamlLoader)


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


def assert_publish_workflow_gated_promotion_dag(workflow: dict[object, object]) -> None:
    """Assert publish-images.yml enforces the privilege-separated PR-4C-2 promotion DAG."""

    triggers = _workflow_triggers(workflow)
    assert set(triggers.keys()) == {"workflow_dispatch"}, (
        f"publish-images.yml must only allow workflow_dispatch, got {sorted(triggers)}"
    )
    dispatch_cfg = triggers["workflow_dispatch"]
    assert isinstance(dispatch_cfg, dict) and isinstance(
        dispatch_cfg.get("inputs"), dict
    ), "publish-images.yml workflow_dispatch must declare inputs"
    inputs = dispatch_cfg["inputs"]
    for required_input in (
        "git_sha",
        "ci_run_id",
        "promotion_target",
        "allow_placeholder_web_domains",
        "acceptance_ref",
    ):
        assert required_input in inputs, (
            f"missing workflow_dispatch input {required_input!r}"
        )
    assert inputs["promotion_target"].get("default") == "rehearsal"
    assert inputs["allow_placeholder_web_domains"].get("default") is False

    concurrency = workflow.get("concurrency")
    assert isinstance(concurrency, dict), (
        "publish-images.yml must serialize concurrency"
    )
    assert "inputs.promotion_target" in str(concurrency.get("group", "")), (
        "concurrency group must serialize by promotion_target"
    )
    assert concurrency.get("cancel-in-progress") is False

    assert workflow.get("permissions") == {"contents": "read"}, (
        f"publish-images.yml top-level permissions must be read-only, got {workflow.get('permissions')!r}"
    )

    serialized = yaml.safe_dump(workflow, sort_keys=True)
    for forbidden in (
        "docker/build-push-action",
        "docker build",
        "docker push",
        ":latest",
    ):
        assert forbidden not in serialized, (
            f"publish-images.yml must not contain {forbidden!r}"
        )

    jobs = workflow.get("jobs")
    assert isinstance(jobs, dict) and set(jobs.keys()) == {
        "verify-candidate",
        "promote-images",
    }, (
        f"publish-images.yml must define exact jobs verify-candidate and promote-images, got {jobs!r}"
    )

    verify_job = jobs["verify-candidate"]
    promote_job = jobs["promote-images"]
    assert isinstance(verify_job, dict) and isinstance(promote_job, dict)
    assert verify_job.get("permissions") == {"contents": "read", "actions": "read"}
    assert promote_job.get("permissions") == {
        "contents": "read",
        "actions": "read",
        "packages": "write",
    }
    needs = promote_job.get("needs")
    assert needs in ("verify-candidate", ["verify-candidate"]), (
        f"promote-images must depend on verify-candidate, got {needs!r}"
    )
    assert promote_job.get("environment"), (
        "promote-images must require a GitHub environment gate"
    )

    for job_name, job in (
        ("verify-candidate", verify_job),
        ("promote-images", promote_job),
    ):
        assert "uses" not in job
        assert not job.get("continue-on-error", False)
        steps = job.get("steps")
        assert isinstance(steps, list) and steps
        for step in steps:
            assert isinstance(step, dict)
            assert not step.get("continue-on-error", False)
            run_text = step.get("run")
            if isinstance(run_text, str):
                assert "${{ inputs." not in run_text, (
                    f"{job_name} step {step.get('name')!r} must pass inputs via env:, not raw interpolation"
                )
                assert "${{ github.event.inputs." not in run_text

    verify_runs = "\n".join(
        str(s.get("run", "")) for s in verify_job["steps"] if isinstance(s, dict)
    )
    assert "refs/heads/main" in verify_runs
    assert "verify-qualification" in verify_runs
    assert "extract-bundle" in verify_runs
    assert "--expected-zip-sha256" in verify_runs
    assert "verify --purpose promotion" in verify_runs
    assert "python3 -I -B" in verify_runs

    # M4 / L2: Both jobs must pin checkout to immutable dispatch ${{ github.sha }}
    for job_name, job in (
        ("verify-candidate", verify_job),
        ("promote-images", promote_job),
    ):
        checkout_steps = [
            s
            for s in job["steps"]
            if isinstance(s, dict) and s.get("uses") == "actions/checkout@v4"
        ]
        assert len(checkout_steps) == 1, f"{job_name} must have exact 1 checkout step"
        assert checkout_steps[0].get("with", {}).get("ref") == "${{ github.sha }}", (
            f"{job_name} checkout must pin immutable ref: ${{{{ github.sha }}}}"
        )

    verify_outputs = verify_job.get("outputs")
    assert isinstance(verify_outputs, dict)
    for out_key in (
        "ci_run_attempt",
        "artifact_id",
        "artifact_digest",
        "manifest_sha256",
    ):
        assert out_key in verify_outputs, f"verify-candidate missing output {out_key!r}"

    promote_runs = "\n".join(
        str(s.get("run", "")) for s in promote_job["steps"] if isinstance(s, dict)
    )
    assert "EGP_PRODUCTION_IMAGE_PROMOTION_ENABLED" in promote_runs
    assert "VERIFIED_CI_RUN_ATTEMPT" in promote_runs
    assert "VERIFIED_ARTIFACT_ID" in promote_runs
    assert "VERIFIED_ARTIFACT_DIGEST" in promote_runs
    assert "VERIFIED_MANIFEST_SHA256" in promote_runs
    assert "skopeo login" in promote_runs
    assert "release_manifest" in promote_runs and "promote" in promote_runs
    upload_steps = [
        s
        for s in promote_job["steps"]
        if isinstance(s, dict) and s.get("uses") == "actions/upload-artifact@v4"
    ]
    assert len(upload_steps) == 1
    upload_with = upload_steps[0]["with"]
    assert upload_with.get("retention-days") == 90
    assert upload_with.get("overwrite") is False
    assert (
        upload_with.get("name")
        == "promotion-receipt-${{ inputs.promotion_target }}-${{ inputs.git_sha }}"
    )
    upload_path_str = str(upload_with.get("path", ""))
    assert "promotion-receipt.json" in upload_path_str
    assert "release-manifest.json" in upload_path_str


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
    assert release["web"]["profiles"] == ["single-host"]
    assert release["web"]["build"]["args"]["EGP_RELEASE_SHA"].startswith(
        "${EGP_RELEASE_SHA:?"
    )
    assert release["web"]["environment"]["EGP_RELEASE_SHA"].startswith(
        "${EGP_RELEASE_SHA:?"
    )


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

    verify_step = steps["Verify release candidate bundle"]
    assert "python3 -I -B scripts/release_manifest.py verify" in verify_step["run"]
    assert "--purpose candidate" in verify_step["run"]
    step_names = [step.get("name") for step in build_job["steps"]]
    assert (
        step_names.index("Generate release manifest")
        < step_names.index("Verify release candidate bundle")
        < step_names.index("Upload release candidate bundle")
    )

    upload_step = steps["Upload release candidate bundle"]
    assert upload_step["uses"] == "actions/upload-artifact@v4"
    assert upload_step["with"]["name"] == "release-candidates-${{ github.sha }}"
    assert upload_step["with"]["if-no-files-found"] == "error"
    assert upload_step["with"]["overwrite"] is False

    publish = yaml.safe_load(
        (REPO_ROOT / ".github/workflows/publish-images.yml").read_text()
    )
    assert_publish_workflow_gated_promotion_dag(publish)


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
        [
            str(script),
            "--allow-legacy-source-build",
            "--env-file",
            "/etc/egp/egp.env",
            "up",
            "-d",
            "--build",
        ],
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
            "--allow-legacy-source-build",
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
            "--allow-legacy-source-build",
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
            "--allow-legacy-source-build",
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
        [
            str(script),
            "--allow-legacy-source-build",
            "--source-root",
            str(rollback_root),
            "config",
        ],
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
        [
            str(script),
            "--allow-legacy-source-build",
            *project_directory_args,
            "build",
            "api",
        ],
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
            "--allow-legacy-source-build",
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
        [
            str(script),
            "--allow-legacy-source-build",
            "--source-root",
            str(rollback_root),
            "build",
        ],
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
        [str(script), "--allow-legacy-source-build", "build", "api"],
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
        [str(script), "--allow-legacy-source-build", "build", "api"],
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
        [str(script), "--allow-legacy-source-build", "build", "api"],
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
        [str(script), "--allow-legacy-source-build", "build", "api"],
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
        [str(script), "--allow-legacy-source-build", "build", "api"],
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
        [str(script), "--allow-legacy-source-build", *file_args, "build", "api"],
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


# ---------------------------------------------------------------------------
# PR-4C-2 T11-T14: Fail-closed promoted release_compose.sh & real Compose rendering
# ---------------------------------------------------------------------------


def _init_real_git_checkout(dest: Path) -> str:
    """Create a real clean Git repository copy with release files & minimal repo identity."""

    dest.mkdir(parents=True, exist_ok=True)
    for rel in (
        "docker-compose.yml",
        "docker-compose.promoted.yml",
        "docker-compose.release.yml",
        "docker-compose.pg-tunnel.yml",
        "scripts/release_compose.sh",
        "scripts/__init__.py",
        "scripts/release_manifest.py",
        "scripts/check_migration_manifest.py",
        "deploy/.env.production.example",
        "deploy/db-security-policy.json",
        "packages/db/src/migrations",
        "apps/web/src/lib/generated/openapi.json",
        "apps/web/src/lib/generated/api-types.ts",
        "apps/web/vercel.json",
        "apps/web/package-lock.json",
        "apps/web/next.config.mjs",
        "packages/domain/src/egp_domain/capture_completion.py",
        "apps/api/src/egp_api/executors/capture_completion_reconcile.py",
    ):
        src = REPO_ROOT / rel
        dst = dest / rel
        if src.is_dir():
            shutil.copytree(src, dst)
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)

    subprocess.run(["git", "init", "-q"], cwd=dest, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"], cwd=dest, check=True
    )
    subprocess.run(["git", "config", "user.name", "Test"], cwd=dest, check=True)
    subprocess.run(["git", "add", "."], cwd=dest, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=dest, check=True)
    return subprocess.run(
        ["git", "rev-parse", "--verify", "HEAD"],
        cwd=dest,
        text=True,
        capture_output=True,
        check=True,
    ).stdout.strip()


def _prepare_promoted_evidence(
    repo_dir: Path,
    evidence_dir: Path,
    *,
    git_sha: str,
    promotion_target: str = "production",
    web_api_url: str = "https://api.egp-prod.th",
    web_site_url: str = "https://app.egp-prod.th",
) -> tuple[Path, Path, Path, dict[str, object]]:
    import hashlib

    from scripts.release_manifest import (
        generate_release_manifest,
        write_manifest_atomic,
    )
    from tests.operations.test_release_manifest import (
        _build_bundle,
        _make_valid_authority_bundle,
        _make_valid_promotion_receipt,
    )

    bundle_dir = evidence_dir / "bundle"
    _build_bundle(
        bundle_dir,
        git_sha=git_sha,
        web_api_url=web_api_url,
        web_site_url=web_site_url,
    )
    manifest = generate_release_manifest(
        repo_root=repo_dir,
        git_sha=git_sha,
        bundle_dir=bundle_dir,
        api_archive="egp-api.oci.tar",
        worker_archive="egp-worker.oci.tar",
        web_archive="egp-web.oci.tar",
        web_api_base_url=web_api_url,
        web_site_url=web_site_url,
    )
    manifest_path = evidence_dir / "release-manifest.json"
    write_manifest_atomic(manifest, manifest_path)
    manifest_sha = hashlib.sha256(manifest_path.read_bytes()).hexdigest()

    repo_prefix = (
        "ghcr.io/subhajl/egp"
        if promotion_target == "production"
        else "ghcr.io/subhajl/egp-rehearsal"
    )
    receipt = _make_valid_promotion_receipt(
        manifest,
        manifest_sha256=manifest_sha,
        promotion_target=promotion_target,
        repository_prefix=repo_prefix,
    )
    receipt_path = evidence_dir / "promotion-receipt.json"
    receipt_bytes = (json.dumps(receipt, indent=2, sort_keys=True) + "\n").encode(
        "utf-8"
    )
    receipt_path.write_bytes(receipt_bytes)
    receipt_sha = hashlib.sha256(receipt_bytes).hexdigest()

    authority = _make_valid_authority_bundle(receipt, receipt_bytes_sha256=receipt_sha)
    authority_path = evidence_dir / "promotion-authority.json"
    authority_path.write_text(json.dumps(authority, indent=2), encoding="utf-8")
    return manifest_path, receipt_path, authority_path, receipt


def test_pr4c2_t11_promoted_compose_renders_exact_digests_and_strips_build_keys(
    tmp_path: Path,
) -> None:
    if shutil.which("docker") is None:
        pytest.fail("docker CLI is required for PR-4C-2 real Compose verification")

    repo_dir = tmp_path / "repo"
    git_sha = _init_real_git_checkout(repo_dir)
    manifest_path, receipt_path, authority_path, receipt = _prepare_promoted_evidence(
        repo_dir, tmp_path / "evidence", git_sha=git_sha
    )

    env_file = tmp_path / "prod.env"
    env_text = (REPO_ROOT / "deploy/.env.production.example").read_text(
        encoding="utf-8"
    )
    env_lines: list[str] = []
    for line in env_text.splitlines():
        if line.startswith("NEXT_PUBLIC_EGP_API_BASE_URL="):
            env_lines.append("NEXT_PUBLIC_EGP_API_BASE_URL=https://api.egp-prod.th")
        elif line.startswith("NEXT_PUBLIC_SITE_URL="):
            env_lines.append("NEXT_PUBLIC_SITE_URL=https://app.egp-prod.th")
        else:
            env_lines.append(line)
    env_file.write_text("\n".join(env_lines) + "\n", encoding="utf-8")

    # Default profile (5 Python services) AND --profile single-host (all 6 services including web)
    for extra_args, expected_services in (
        (
            ["--env-file", str(env_file), "config", "--format", "json"],
            (*API_IMAGE_SERVICES, *WORKER_IMAGE_SERVICES),
        ),
        (
            [
                "--env-file",
                str(env_file),
                "--profile",
                "single-host",
                "config",
                "--format",
                "json",
            ],
            (*API_IMAGE_SERVICES, *WORKER_IMAGE_SERVICES, "web"),
        ),
    ):
        res = subprocess.run(
            [
                str(repo_dir / "scripts/release_compose.sh"),
                "--release-manifest",
                str(manifest_path),
                "--promotion-receipt",
                str(receipt_path),
                "--promotion-authority",
                str(authority_path),
                *extra_args,
            ],
            cwd=tmp_path,
            env={
                "PATH": os.environ.get("PATH", ""),
                "EGP_PYTHON_BIN": sys.executable,
                "COMPOSE_FILE": "/tmp/should-be-sanitized.yml",
            },
            text=True,
            capture_output=True,
            check=False,
        )
        assert res.returncode == 0, res.stderr
        rendered = json.loads(res.stdout)
        services = rendered["services"]
        for svc_name in expected_services:
            svc = services[svc_name]
            assert "build" not in svc, f"{svc_name} still has build key: {svc}"
            assert svc["pull_policy"] == "always"
            assert svc["environment"]["EGP_RELEASE_SHA"] == git_sha
            expected_image = receipt["roles"][svc_name]["image_ref"]
            assert svc["image"] == expected_image
            assert "@sha256:" in svc["image"]


def test_pr4c2_t12_release_compose_fails_closed_on_default_and_negative_paths(
    tmp_path: Path,
) -> None:
    repo_dir = tmp_path / "repo"
    git_sha = _init_real_git_checkout(repo_dir)
    manifest_path, receipt_path, authority_path, _ = _prepare_promoted_evidence(
        repo_dir, tmp_path / "evidence", git_sha=git_sha
    )
    fake_bin = tmp_path / "fake-bin"
    docker_log = tmp_path / "docker.log"
    _write_executable(
        fake_bin / "docker",
        f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{docker_log}"\nexit 0\n',
    )
    base_env = {
        "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
        "EGP_PYTHON_BIN": sys.executable,
    }
    script = str(repo_dir / "scripts/release_compose.sh")

    # 1. B3: Omitted promoted flags without --allow-legacy-source-build fails closed (exit 2, 0 docker calls)
    r_default = subprocess.run(
        [script, "config"], cwd=tmp_path, env=base_env, text=True, capture_output=True
    )
    assert r_default.returncode == 2
    assert not docker_log.exists()

    # 2. Mutually exclusive --allow-legacy-source-build + --release-manifest rejected
    r_mutex = subprocess.run(
        [
            script,
            "--allow-legacy-source-build",
            "--release-manifest",
            str(manifest_path),
            "config",
        ],
        cwd=tmp_path,
        env=base_env,
        text=True,
        capture_output=True,
    )
    assert r_mutex.returncode == 2
    assert not docker_log.exists()

    # 3. Missing --promotion-authority in production fails closed
    r_no_auth = subprocess.run(
        [
            script,
            "--release-manifest",
            str(manifest_path),
            "--promotion-receipt",
            str(receipt_path),
            "config",
        ],
        cwd=tmp_path,
        env=base_env,
        text=True,
        capture_output=True,
    )
    assert r_no_auth.returncode != 0
    assert not docker_log.exists()

    # 4. H3 / H-R2-02 / Tier 1 #3: build / --build / all -e provenance & web URL spellings /
    # value-taking & unknown options / misplaced flags rejected
    for bad_compose_args in (
        ["build"],
        ["up", "-d", "--build"],
        ["run", "-e", "EGP_RELEASE_SHA=0000", "api"],
        ["run", "-e=EGP_RELEASE_SHA=0000", "api"],
        ["run", "--cap-drop", "ALL", "-e", "EGP_RELEASE_SHA=test", "api"],
        ["run", "--cap-drop", "ALL", "-e", "EGP_RELEASE_SHA_EXTRA=test", "api"],
        ["run", "--cap-add", "SYS_NICE", "--env-from-file", "example.env", "api"],
        ["run", "-Tu", "root", "-e", "EGP_RELEASE_SHA=test", "api"],
        ["run", "--unknown-opt", "val", "-e", "EGP_RELEASE_SHA=test", "api"],
        ["exec", "-TeEGP_RELEASE_SHA=0000", "api", "true"],
        ["run", "--env-from-file", "/tmp/evil.env", "api"],
        ["run", "-e", "NEXT_PUBLIC_SITE_URL=https://wrong.example.com", "web"],
        ["config", "--release-manifest", str(manifest_path)],
    ):
        res = subprocess.run(
            [
                script,
                "--release-manifest",
                str(manifest_path),
                "--promotion-receipt",
                str(receipt_path),
                "--promotion-authority",
                str(authority_path),
                *bad_compose_args,
            ],
            cwd=tmp_path,
            env=base_env,
            text=True,
            capture_output=True,
        )
        assert res.returncode != 0, f"expected failure for {bad_compose_args}"
    assert not docker_log.exists()

    # 5. B11 / H4: single-host with mismatched NEXT_PUBLIC_* URL fails closed (both env-file & shell precedence)
    bad_env_file = tmp_path / "bad-web.env"
    bad_env_file.write_text(
        "NEXT_PUBLIC_EGP_API_BASE_URL=https://wrong-api.example.com\n"
        "NEXT_PUBLIC_SITE_URL=https://app.egp-prod.th\n",
        encoding="utf-8",
    )
    r_web_mismatch = subprocess.run(
        [
            script,
            "--release-manifest",
            str(manifest_path),
            "--promotion-receipt",
            str(receipt_path),
            "--promotion-authority",
            str(authority_path),
            "--env-file",
            str(bad_env_file),
            "--profile",
            "single-host",
            "config",
        ],
        cwd=tmp_path,
        env=base_env,
        text=True,
        capture_output=True,
    )
    assert r_web_mismatch.returncode != 0
    assert not docker_log.exists()

    # H4: Matching --env-file overridden by conflicting shell NEXT_PUBLIC_SITE_URL fails closed
    good_env_file = tmp_path / "good-web.env"
    good_env_file.write_text(
        "NEXT_PUBLIC_EGP_API_BASE_URL=https://api.egp-prod.th\n"
        "NEXT_PUBLIC_SITE_URL=https://app.egp-prod.th\n",
        encoding="utf-8",
    )
    r_shell_override = subprocess.run(
        [
            script,
            "--release-manifest",
            str(manifest_path),
            "--promotion-receipt",
            str(receipt_path),
            "--promotion-authority",
            str(authority_path),
            "--env-file",
            str(good_env_file),
            "--profile",
            "*",
            "config",
        ],
        cwd=tmp_path,
        env={**base_env, "NEXT_PUBLIC_SITE_URL": "https://spoofed.example.com"},
        text=True,
        capture_output=True,
    )
    assert r_shell_override.returncode != 0
    assert not docker_log.exists()

    # H-R2-02: `run --cap-drop ALL web` with mismatched NEXT_PUBLIC_* fails closed (0 docker calls)
    r_cap_drop_web = subprocess.run(
        [
            script,
            "--release-manifest",
            str(manifest_path),
            "--promotion-receipt",
            str(receipt_path),
            "--promotion-authority",
            str(authority_path),
            "--env-file",
            str(bad_env_file),
            "run",
            "--cap-drop",
            "ALL",
            "web",
        ],
        cwd=tmp_path,
        env=base_env,
        text=True,
        capture_output=True,
    )
    assert r_cap_drop_web.returncode != 0
    assert not docker_log.exists()

    # L-R2-01: Untracked tab-containing .py and ignored newline-containing .pyc under driver scripts/ fail closed
    tab_py = repo_dir / "scripts/evil\tmod.py"
    tab_py.write_text("print('evil')\n", encoding="utf-8")
    r_tab_py = subprocess.run(
        [
            script,
            "--release-manifest",
            str(manifest_path),
            "--promotion-receipt",
            str(receipt_path),
            "--promotion-authority",
            str(authority_path),
            "config",
        ],
        cwd=tmp_path,
        env=base_env,
        text=True,
        capture_output=True,
    )
    assert r_tab_py.returncode != 0
    assert not docker_log.exists()
    tab_py.unlink()

    gitignore_path = repo_dir / ".gitignore"
    gitignore_existed = gitignore_path.exists()
    gitignore_orig = (
        gitignore_path.read_text(encoding="utf-8") if gitignore_existed else ""
    )
    gitignore_path.write_text(gitignore_orig + "*.pyc\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(repo_dir), "add", ".gitignore"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(repo_dir), "commit", "-m", "ignore pyc for test"],
        check=True,
        capture_output=True,
    )
    git_sha_after_ignore = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
        check=True,
        text=True,
        capture_output=True,
    ).stdout.strip()
    manifest_ign, receipt_ign, auth_ign, _ = _prepare_promoted_evidence(
        repo_dir, tmp_path / "evidence-ign", git_sha=git_sha_after_ignore
    )
    newline_pyc = repo_dir / "scripts/evil\nmod.pyc"
    newline_pyc.write_bytes(b"\x00\x00\x00\x00")
    r_newline_pyc = subprocess.run(
        [
            script,
            "--release-manifest",
            str(manifest_ign),
            "--promotion-receipt",
            str(receipt_ign),
            "--promotion-authority",
            str(auth_ign),
            "config",
        ],
        cwd=tmp_path,
        env=base_env,
        text=True,
        capture_output=True,
    )
    assert r_newline_pyc.returncode != 0
    assert not docker_log.exists()
    newline_pyc.unlink()
    manifest_path, receipt_path, authority_path = manifest_ign, receipt_ign, auth_ign

    # 6. H6: Dirty driver scripts/__init__.py fails closed
    init_path = repo_dir / "scripts/__init__.py"
    init_orig = init_path.read_text(encoding="utf-8")
    init_path.write_text(init_orig + "# dirty\n", encoding="utf-8")
    r_dirty_init = subprocess.run(
        [
            script,
            "--release-manifest",
            str(manifest_path),
            "--promotion-receipt",
            str(receipt_path),
            "--promotion-authority",
            str(authority_path),
            "config",
        ],
        cwd=tmp_path,
        env=base_env,
        text=True,
        capture_output=True,
    )
    assert r_dirty_init.returncode != 0
    assert not docker_log.exists()
    init_path.write_text(init_orig, encoding="utf-8")

    # 7. B13: Dirty driver scripts/release_manifest.py fails closed
    (repo_dir / "scripts/release_manifest.py").write_text(
        (repo_dir / "scripts/release_manifest.py").read_text(encoding="utf-8") + "\n",
        encoding="utf-8",
    )
    r_dirty_driver = subprocess.run(
        [
            script,
            "--release-manifest",
            str(manifest_path),
            "--promotion-receipt",
            str(receipt_path),
            "--promotion-authority",
            str(authority_path),
            "config",
        ],
        cwd=tmp_path,
        env=base_env,
        text=True,
        capture_output=True,
    )
    assert r_dirty_driver.returncode != 0
    assert not docker_log.exists()


def test_pr4c2_t13_promoted_source_root_relative_paths_no_pyc_and_no_build_injection(
    tmp_path: Path,
) -> None:
    driver_dir = tmp_path / "driver"
    target_dir = tmp_path / "rollback-target"
    _init_real_git_checkout(driver_dir)
    target_sha = _init_real_git_checkout(target_dir)

    rel_evidence = tmp_path / "caller-cwd/rel-ev"
    manifest_path, receipt_path, authority_path, receipt = _prepare_promoted_evidence(
        target_dir, rel_evidence, git_sha=target_sha
    )

    fake_bin = tmp_path / "fake-bin"
    docker_log = tmp_path / "docker.log"
    rendered_json = json.dumps(
        {
            "services": {
                svc: {
                    "image": receipt["roles"][svc]["image_ref"],
                    "pull_policy": "always",
                    "environment": {"EGP_RELEASE_SHA": target_sha},
                }
                for svc in (*API_IMAGE_SERVICES, *WORKER_IMAGE_SERVICES)
            }
        }
    )
    _write_executable(
        fake_bin / "docker",
        f"""#!/bin/sh
printf '%s\\n' "$*" >> "{docker_log}"
case "$*" in
  *"config --format json"*)
    printf '%s\\n' '{rendered_json}'
    exit 0
    ;;
esac
exit 0
""",
    )

    res = subprocess.run(
        [
            str(driver_dir / "scripts/release_compose.sh"),
            "--with-pg-tunnel",
            "--promotion-authority",
            "rel-ev/promotion-authority.json",
            "--source-root",
            str(target_dir),
            "--release-manifest",
            "rel-ev/release-manifest.json",
            "--promotion-receipt",
            "rel-ev/promotion-receipt.json",
            "up",
            "-d",
            "api",
        ],
        cwd=tmp_path / "caller-cwd",
        env={
            "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
            "EGP_PYTHON_BIN": sys.executable,
        },
        text=True,
        capture_output=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    calls = docker_log.read_text(encoding="utf-8").splitlines()
    assert len(calls) == 2
    assert "config --format json" in calls[0]
    assert "docker-compose.promoted.yml" in calls[1]
    assert "docker-compose.pg-tunnel.yml" in calls[1]
    assert "up --no-build -d api" in calls[1]
    # Zero .pyc written in driver or target checkouts thanks to python -I -B
    assert not list(driver_dir.rglob("*.pyc"))
    assert not list(target_dir.rglob("*.pyc"))

    # Tier 1 #4: `exec api echo web` does NOT falsely trigger single_host_active
    docker_log.unlink()
    res_exec_web_arg = subprocess.run(
        [
            str(driver_dir / "scripts/release_compose.sh"),
            "--source-root",
            str(target_dir),
            "--release-manifest",
            "rel-ev/release-manifest.json",
            "--promotion-receipt",
            "rel-ev/promotion-receipt.json",
            "--promotion-authority",
            "rel-ev/promotion-authority.json",
            "exec",
            "api",
            "echo",
            "web",
        ],
        cwd=tmp_path / "caller-cwd",
        env={
            "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
            "EGP_PYTHON_BIN": sys.executable,
        },
        text=True,
        capture_output=True,
        check=False,
    )
    assert res_exec_web_arg.returncode == 0, res_exec_web_arg.stderr
