"""PR-4C-2 promotion gate tests: CI qualification, safe ZIP extraction, skopeo promotion."""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
import stat
import sys
from typing import Any
import zipfile

import pytest

from tests.operations.test_release_manifest import (
    ALT_SHA,
    PROD_API_URL,
    PROD_SITE_URL,
    VALID_SHA,
    WEB_API_URL,
    WEB_SITE_URL,
    _build_bundle,
    _clone_minimal_repo,
)

REQUIRED_CI_JOBS: tuple[str, ...] = (
    "Python Lint & Format",
    "Frontend Lint & Typecheck",
    "Database Migrations",
    "Python Tests",
    "Frontend Build",
    "Critical Playwright Smoke",
    "Build Docker Images",
)


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_ci_qualification(
    *,
    git_sha: str = VALID_SHA,
    repository: str = "SubhajL/egp",
    workflow_name: str = "CI Pipeline",
    workflow_path: str = ".github/workflows/ci.yml",
    workflow_id: Any = 12345,
    event: str = "push",
    head_branch: str = "main",
    status: str = "completed",
    conclusion: str = "success",
    run_id: Any = 987654321,
    run_attempt: Any = 1,
    artifact_id: Any = 555666777,
    artifact_created_at: str = "2026-12-31T01:12:30Z",
    artifact_expired: bool = False,
    artifact_size: int = 102400,
    artifact_digest: str | None = None,
    job_names: tuple[str, ...] = REQUIRED_CI_JOBS,
    extra_jobs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    jobs: list[dict[str, Any]] = []
    for idx, name in enumerate(job_names, start=1):
        jobs.append(
            {
                "id": 1000 + idx,
                "run_id": run_id,
                "run_attempt": run_attempt,
                "head_sha": git_sha,
                "name": name,
                "status": "completed",
                "conclusion": "success",
                "started_at": "2026-12-31T01:10:00Z",
                "completed_at": "2026-12-31T01:15:00Z",
            }
        )
    if extra_jobs:
        jobs.extend(extra_jobs)

    artifact: dict[str, Any] = {
        "id": artifact_id,
        "name": f"release-candidates-{git_sha}",
        "size_in_bytes": artifact_size,
        "expired": artifact_expired,
        "created_at": artifact_created_at,
        "workflow_run": {
            "id": run_id,
            "head_sha": git_sha,
            "head_branch": head_branch,
        },
    }
    if artifact_digest is not None:
        artifact["digest"] = artifact_digest

    return {
        "repository": repository,
        "run": {
            "id": run_id,
            "run_attempt": run_attempt,
            "workflow_id": workflow_id,
            "name": workflow_name,
            "path": workflow_path,
            "event": event,
            "head_branch": head_branch,
            "head_sha": git_sha,
            "status": status,
            "conclusion": conclusion,
            "repository": {"full_name": repository},
        },
        "jobs": jobs,
        "jobs_total_count": len(jobs),
        "artifacts": [artifact],
        "artifacts_total_count": 1,
    }


def _make_promotion_run(
    *,
    environment: str = "production-image-promotion",
    run_id: int = 7770001,
    run_attempt: int = 1,
) -> dict[str, Any]:
    return {
        "repository": "SubhajL/egp",
        "workflow_path": ".github/workflows/publish-images.yml",
        "ref": "refs/heads/main",
        "run_id": run_id,
        "run_attempt": run_attempt,
        "environment": environment,
    }


def _write_fake_skopeo(
    tmp_path: Path,
    *,
    registry_root: Path,
    log_file: Path,
    fail_on_copy_index: int | None = None,
    rewrite_digest_on_copy_index: int | None = None,
    tamper_inspect_raw_for_tag: str | None = None,
    inspect_error_on_tag: tuple[str, str] | None = None,
    realistic_missing_stderr: bool = False,
) -> Path:
    """Create a real-tar-reading fake `skopeo` backed by a local registry directory."""

    fake_skopeo = tmp_path / "fake-skopeo"
    script = f"""#!{sys.executable}
import hashlib
import json
import os
from pathlib import Path
import sys
import tarfile

REGISTRY_ROOT = Path({str(registry_root)!r})
LOG_FILE = Path({str(log_file)!r})
FAIL_ON_COPY_INDEX = {fail_on_copy_index!r}
REWRITE_DIGEST_ON_COPY_INDEX = {rewrite_digest_on_copy_index!r}
TAMPER_INSPECT_RAW_FOR_TAG = {tamper_inspect_raw_for_tag!r}
INSPECT_ERROR_ON_TAG = {inspect_error_on_tag!r}
REALISTIC_MISSING_STDERR = {realistic_missing_stderr!r}

OCI_INDEX_TYPES = {{
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
}}

def _repo_dir(ref: str) -> tuple[Path, str, str]:
    assert ref.startswith("docker://"), f"unexpected ref {{ref}}"
    rest = ref[len("docker://"):]
    if "@" in rest:
        repo, ref_id = rest.split("@", 1)
        return REGISTRY_ROOT / repo, "digest", ref_id
    repo, tag = rest.rsplit(":", 1)
    return REGISTRY_ROOT / repo, "tag", tag

def _read_oci_archive_manifest(tar_path: Path) -> tuple[str, bytes]:
    with tarfile.open(tar_path, "r:") as tf:
        index_doc = json.loads(tf.extractfile("index.json").read().decode("utf-8"))
        desc = index_doc["manifests"][0]
        if desc["mediaType"] in OCI_INDEX_TYPES:
            nested_hex = desc["digest"].split(":", 1)[1]
            nested_doc = json.loads(
                tf.extractfile(f"blobs/sha256/{{nested_hex}}").read().decode("utf-8")
            )
            desc = nested_doc["manifests"][0]
        manifest_hex = desc["digest"].split(":", 1)[1]
        raw = tf.extractfile(f"blobs/sha256/{{manifest_hex}}").read()
        digest = f"sha256:{{hashlib.sha256(raw).hexdigest()}}"
        return digest, raw

args = sys.argv[1:]
LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
with LOG_FILE.open("a", encoding="utf-8") as handle:
    handle.write(json.dumps(args) + "\\n")

# Parse optional global skopeo flags before subcommand (--override-os, --override-arch)
cmd_idx = 0
while cmd_idx < len(args) and args[cmd_idx].startswith("--"):
    if args[cmd_idx] in ("--override-os", "--override-arch"):
        cmd_idx += 2
    else:
        cmd_idx += 1
cmd = args[cmd_idx] if cmd_idx < len(args) else ""
sub_args = args[cmd_idx + 1:]

if cmd == "copy":
    count_file = REGISTRY_ROOT / ".copy_count"
    REGISTRY_ROOT.mkdir(parents=True, exist_ok=True)
    copy_idx = int(count_file.read_text()) + 1 if count_file.exists() else 1
    count_file.write_text(str(copy_idx))

    digestfile = None
    positionals = []
    i = 0
    while i < len(sub_args):
        if sub_args[i] == "--digestfile":
            digestfile = Path(sub_args[i + 1])
            i += 2
        elif sub_args[i] in ("--override-os", "--override-arch", "--dest-creds", "--src-creds"):
            i += 2
        elif sub_args[i].startswith("--"):
            i += 1
        else:
            positionals.append(sub_args[i])
            i += 1
    src, dst = positionals[0], positionals[1]
    if FAIL_ON_COPY_INDEX is not None and copy_idx == FAIL_ON_COPY_INDEX:
        print(f"simulated skopeo copy failure on copy #{{copy_idx}}", file=sys.stderr)
        sys.exit(1)

    if src.startswith("oci-archive:"):
        digest, raw = _read_oci_archive_manifest(Path(src[len("oci-archive:"):]))
    elif src.startswith("docker://"):
        src_repo, kind, ref_id = _repo_dir(src)
        if kind == "digest":
            raw = (src_repo / "manifests" / ref_id.replace(":", "_")).read_bytes()
        else:
            target_digest = (src_repo / "tags" / ref_id).read_text().strip()
            raw = (src_repo / "manifests" / target_digest.replace(":", "_")).read_bytes()
        digest = f"sha256:{{hashlib.sha256(raw).hexdigest()}}"
    else:
        sys.exit(2)

    if REWRITE_DIGEST_ON_COPY_INDEX is not None and copy_idx == REWRITE_DIGEST_ON_COPY_INDEX:
        raw = raw + b"\\n"
        digest = f"sha256:{{hashlib.sha256(raw).hexdigest()}}"

    dst_repo, dst_kind, dst_ref = _repo_dir(dst)
    (dst_repo / "manifests").mkdir(parents=True, exist_ok=True)
    (dst_repo / "tags").mkdir(parents=True, exist_ok=True)
    (dst_repo / "manifests" / digest.replace(":", "_")).write_bytes(raw)
    if dst_kind == "tag":
        (dst_repo / "tags" / dst_ref).write_text(digest, encoding="utf-8")
    if digestfile is not None:
        digestfile.write_text(digest + "\\n", encoding="utf-8")
    sys.exit(0)

if cmd == "inspect":
    raw_mode = "--raw" in sub_args
    ref = [a for a in sub_args if a.startswith("docker://")][0]
    repo_dir, kind, ref_id = _repo_dir(ref)
    if kind == "tag":
        if INSPECT_ERROR_ON_TAG is not None and ref_id == INSPECT_ERROR_ON_TAG[0]:
            print(INSPECT_ERROR_ON_TAG[1], file=sys.stderr)
            sys.exit(1)
        tag_path = repo_dir / "tags" / ref_id
        if not tag_path.exists():
            if REALISTIC_MISSING_STDERR:
                repo_str = ref[len("docker://"):].rsplit(":", 1)[0]
                print(
                    f'time="2026-12-31T00:00:00Z" level=fatal msg="Error parsing image name \\"{{ref}}\\": '
                    f'reading manifest {{ref_id}} in {{repo_str}}: manifest unknown"',
                    file=sys.stderr,
                )
            else:
                print("manifest unknown", file=sys.stderr)
            sys.exit(1)
        target_digest = tag_path.read_text().strip()
        raw = (repo_dir / "manifests" / target_digest.replace(":", "_")).read_bytes()
        if TAMPER_INSPECT_RAW_FOR_TAG and ref_id == TAMPER_INSPECT_RAW_FOR_TAG:
            raw = raw + b" "
    else:
        manifest_path = repo_dir / "manifests" / ref_id.replace(":", "_")
        if not manifest_path.exists():
            print("manifest unknown", file=sys.stderr)
            sys.exit(1)
        raw = manifest_path.read_bytes()
    if raw_mode:
        sys.stdout.buffer.write(raw)
        sys.exit(0)
    print(json.dumps({{"Digest": f"sha256:{{hashlib.sha256(raw).hexdigest()}}"}}))
    sys.exit(0)

sys.exit(2)
"""
    fake_skopeo.parent.mkdir(parents=True, exist_ok=True)
    fake_skopeo.write_text(script, encoding="utf-8")
    fake_skopeo.chmod(fake_skopeo.stat().st_mode | stat.S_IXUSR)
    return fake_skopeo


def _make_bundle_zip(bundle_dir: Path, zip_path: Path) -> str:
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name in (
            "egp-api.oci.tar",
            "egp-worker.oci.tar",
            "egp-web.oci.tar",
            "release-manifest.json",
        ):
            zf.write(bundle_dir / name, arcname=name)
    return _sha256_file(zip_path)


# ---------------------------------------------------------------------------
# T16: CI Qualification & Multi-Page Pagination / Attempt Binding Matrix
# ---------------------------------------------------------------------------


def test_t16_ci_qualification_accepts_passing_run_and_multipage_json() -> None:
    from scripts.release_manifest import (
        parse_paginated_github_api_json,
        verify_ci_qualification,
    )

    qual = _make_ci_qualification()
    # Multi-page GitHub API concatenated JSON stream (`gh api --paginate`)
    page1 = json.dumps({"total_count": 7, "jobs": qual["jobs"][:4]})
    page2 = json.dumps({"total_count": 7, "jobs": qual["jobs"][4:]})
    merged_jobs = parse_paginated_github_api_json(
        f"{page1}\n{page2}\n", list_key="jobs"
    )
    assert len(merged_jobs) == 7

    qual["jobs"] = merged_jobs
    summary = verify_ci_qualification(qual, expected_git_sha=VALID_SHA)
    assert summary["repository"] == "SubhajL/egp"
    assert summary["run_id"] == 987654321
    assert summary["run_attempt"] == 1
    assert summary["artifact_id"] == 555666777
    assert summary["artifact_name"] == f"release-candidates-{VALID_SHA}"
    assert summary["required_jobs"] == list(REQUIRED_CI_JOBS)


def test_t16_pagination_rejects_truncation_and_duplicate_jobs_across_pages() -> None:
    from scripts.release_manifest import (
        ReleaseManifestError,
        parse_paginated_github_api_json,
        verify_ci_qualification,
    )

    qual = _make_ci_qualification()
    # Truncated pagination: total_count says 8, only 7 returned
    truncated = json.dumps({"total_count": 8, "jobs": qual["jobs"]})
    with pytest.raises(ReleaseManifestError, match="total_count"):
        parse_paginated_github_api_json(truncated, list_key="jobs")

    # Duplicate required job on page 2
    dup_job = copy.deepcopy(qual["jobs"][0])
    dup_job["id"] = 9999
    page1 = json.dumps({"total_count": 8, "jobs": qual["jobs"][:4]})
    page2 = json.dumps({"total_count": 8, "jobs": [*qual["jobs"][4:], dup_job]})
    merged = parse_paginated_github_api_json(f"{page1}{page2}", list_key="jobs")
    qual_dup = copy.deepcopy(qual)
    qual_dup["jobs"] = merged
    qual_dup["jobs_total_count"] = 8
    with pytest.raises(ReleaseManifestError, match="duplicate"):
        verify_ci_qualification(qual_dup, expected_git_sha=VALID_SHA)

    # L1: Numeric exponent overflow (1e999 -> inf) rejected in strict GitHub API JSON
    overflow = '{"total_count": 1, "jobs": [{"id": 1, "duration": 1e999}]}'
    with pytest.raises(ReleaseManifestError, match="non-finite"):
        parse_paginated_github_api_json(overflow, list_key="jobs")

    # M3 / Tier 1 #6: Missing run.repository or foreign expected_repository rejected
    qual_no_repo = copy.deepcopy(qual)
    qual_no_repo["run"].pop("repository")
    with pytest.raises(ReleaseManifestError, match="repository"):
        verify_ci_qualification(qual_no_repo, expected_git_sha=VALID_SHA)

    qual_foreign = _make_ci_qualification(repository="other/egp")
    with pytest.raises(ReleaseManifestError, match="repository"):
        verify_ci_qualification(
            qual_foreign, expected_git_sha=VALID_SHA, expected_repository="other/egp"
        )


@pytest.mark.parametrize(
    ("mutator_name", "mutator", "expected_match"),
    [
        (
            "wrong_repo",
            lambda q: q.update(
                {
                    "repository": "evil/egp",
                    "run": {**q["run"], "repository": {"full_name": "evil/egp"}},
                }
            ),
            "repository",
        ),
        (
            "wrong_workflow_name",
            lambda q: q["run"].update({"name": "Other Workflow"}),
            "workflow",
        ),
        (
            "wrong_workflow_path",
            lambda q: q["run"].update({"path": ".github/workflows/other.yml"}),
            "workflow",
        ),
        (
            "pr_event",
            lambda q: q["run"].update({"event": "pull_request"}),
            "push",
        ),
        (
            "non_main_branch",
            lambda q: q["run"].update({"head_branch": "feature/foo"}),
            "main",
        ),
        (
            "wrong_head_sha",
            lambda q: q["run"].update({"head_sha": ALT_SHA}),
            "head_sha",
        ),
        (
            "failed_run",
            lambda q: q["run"].update({"conclusion": "failure"}),
            "success",
        ),
        (
            "in_progress_run",
            lambda q: q["run"].update({"status": "in_progress"}),
            "completed",
        ),
        (
            "bool_run_id",
            lambda q: q["run"].update({"id": True}),
            "run_id",
        ),
        (
            "bool_artifact_id",
            lambda q: q["artifacts"][0].update({"id": True}),
            "artifact",
        ),
        (
            "missing_required_job",
            lambda q: (
                q["jobs"].pop(0),
                q.update({"jobs_total_count": len(q["jobs"])}),
            ),
            "required",
        ),
        (
            "failed_required_job",
            lambda q: q["jobs"][2].update({"conclusion": "failure"}),
            "success",
        ),
        (
            "skipped_extra_job",
            lambda q: (
                q["jobs"].append(
                    {
                        "id": 2001,
                        "run_id": q["run"]["id"],
                        "run_attempt": q["run"]["run_attempt"],
                        "head_sha": VALID_SHA,
                        "name": "Extra Job",
                        "status": "completed",
                        "conclusion": "skipped",
                        "started_at": "2026-12-31T01:10:00Z",
                        "completed_at": "2026-12-31T01:11:00Z",
                    }
                ),
                q.update({"jobs_total_count": len(q["jobs"])}),
            ),
            "success",
        ),
        (
            "wrong_attempt_job",
            lambda q: q["jobs"][0].update({"run_attempt": 2}),
            "run_attempt",
        ),
        (
            "partial_rerun_reused_earlier_artifact",
            lambda q: q["artifacts"][0].update({"created_at": "2026-12-31T01:05:00Z"}),
            "attempt",
        ),
        (
            "expired_artifact",
            lambda q: q["artifacts"][0].update({"expired": True}),
            "expired",
        ),
        (
            "missing_artifact",
            lambda q: (q["artifacts"].clear(), q.update({"artifacts_total_count": 0})),
            "artifact",
        ),
        (
            "duplicate_artifact",
            lambda q: (
                q["artifacts"].append(copy.deepcopy(q["artifacts"][0])),
                q.update({"artifacts_total_count": 2}),
            ),
            "artifact",
        ),
        (
            "artifact_wrong_run_id",
            lambda q: q["artifacts"][0]["workflow_run"].update({"id": 111}),
            "workflow_run.id",
        ),
    ],
)
def test_t16_ci_qualification_negative_matrix(
    mutator_name: str,
    mutator: Any,
    expected_match: str,
) -> None:
    from scripts.release_manifest import ReleaseManifestError, verify_ci_qualification

    qual = _make_ci_qualification()
    mutator(qual)
    with pytest.raises(ReleaseManifestError, match=expected_match):
        verify_ci_qualification(qual, expected_git_sha=VALID_SHA)


# ---------------------------------------------------------------------------
# T17: End-to-End Safe ZIP Extraction + Promotion Verification
# ---------------------------------------------------------------------------


def test_t17_extract_and_verify_promotion_rejects_tampered_zip_or_archive(
    tmp_path: Path,
) -> None:
    from scripts.release_manifest import (
        ReleaseManifestError,
        extract_candidate_bundle_zip,
        generate_release_manifest,
        verify_release_bundle,
        write_manifest_atomic,
    )

    repo = _clone_minimal_repo(tmp_path / "repo")
    bundle_dir = tmp_path / "src-bundle"
    _build_bundle(bundle_dir, web_api_url=PROD_API_URL, web_site_url=PROD_SITE_URL)
    manifest = generate_release_manifest(
        repo_root=repo,
        git_sha=VALID_SHA,
        bundle_dir=bundle_dir,
        api_archive="egp-api.oci.tar",
        worker_archive="egp-worker.oci.tar",
        web_archive="egp-web.oci.tar",
        web_api_base_url=PROD_API_URL,
        web_site_url=PROD_SITE_URL,
    )
    write_manifest_atomic(manifest, bundle_dir / "release-manifest.json")

    zip_path = tmp_path / "candidate.zip"
    zip_sha = _make_bundle_zip(bundle_dir, zip_path)

    # Wrong ZIP SHA-256 rejected before extraction
    with pytest.raises(ReleaseManifestError, match="sha256"):
        extract_candidate_bundle_zip(
            zip_path, tmp_path / "bad-sha", expected_zip_sha256="0" * 64
        )
    assert not (tmp_path / "bad-sha").exists()

    # Valid ZIP extracts cleanly and passes verify --purpose promotion
    extracted_dir = extract_candidate_bundle_zip(
        zip_path, tmp_path / "extracted", expected_zip_sha256=zip_sha
    )
    qual = _make_ci_qualification(artifact_digest=f"sha256:{zip_sha}")
    verified = verify_release_bundle(
        purpose="promotion",
        manifest_path=extracted_dir / "release-manifest.json",
        bundle_dir=extracted_dir,
        repo_root=repo,
        expected_git_sha=VALID_SHA,
        ci_qualification=qual,
        promotion_target="production",
    )
    assert verified["git_sha"] == VALID_SHA

    # Tampered archive inside extracted bundle fails promotion verification
    (extracted_dir / "egp-worker.oci.tar").write_bytes(
        (extracted_dir / "egp-worker.oci.tar").read_bytes() + b"\x00"
    )
    with pytest.raises(ReleaseManifestError):
        verify_release_bundle(
            purpose="promotion",
            manifest_path=extracted_dir / "release-manifest.json",
            bundle_dir=extracted_dir,
            repo_root=repo,
            expected_git_sha=VALID_SHA,
            ci_qualification=qual,
            promotion_target="production",
        )


# ---------------------------------------------------------------------------
# T18: Controlled Mock-Registry Skopeo Digest-Preserving Promotion
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("nested_index", [False, True])
def test_t18_promote_release_bundle_preserves_runnable_digest_and_stages_first(
    tmp_path: Path,
    nested_index: bool,
) -> None:
    from scripts.release_manifest import (
        generate_release_manifest,
        load_promotion_receipt_json,
        promote_release_bundle,
        write_manifest_atomic,
    )

    repo = _clone_minimal_repo(tmp_path / "repo")
    bundle_dir = tmp_path / "bundle"
    info = _build_bundle(
        bundle_dir,
        nested_index=nested_index,
        web_api_url=PROD_API_URL,
        web_site_url=PROD_SITE_URL,
    )
    manifest = generate_release_manifest(
        repo_root=repo,
        git_sha=VALID_SHA,
        bundle_dir=bundle_dir,
        api_archive="egp-api.oci.tar",
        worker_archive="egp-worker.oci.tar",
        web_archive="egp-web.oci.tar",
        web_api_base_url=PROD_API_URL,
        web_site_url=PROD_SITE_URL,
    )
    manifest_path = bundle_dir / "release-manifest.json"
    write_manifest_atomic(manifest, manifest_path)
    receipt_path = tmp_path / "out/promotion-receipt.json"
    registry_root = tmp_path / "registry"
    log_file = tmp_path / "skopeo.log"
    skopeo = _write_fake_skopeo(
        tmp_path, registry_root=registry_root, log_file=log_file
    )

    receipt = promote_release_bundle(
        manifest_path=manifest_path,
        bundle_dir=bundle_dir,
        repo_root=repo,
        ci_qualification=_make_ci_qualification(),
        output_receipt_path=receipt_path,
        promotion_target="production",
        expected_git_sha=VALID_SHA,
        production_promotion_enabled=True,
        acceptance_ref="ACCEPT-4C-2-PROD-001",
        promotion_run=_make_promotion_run(),
        skopeo_bin=str(skopeo),
    )

    loaded = load_promotion_receipt_json(
        receipt_path,
        manifest=manifest,
        manifest_sha256=_sha256_file(manifest_path),
        expected_promotion_target="production",
    )
    assert loaded == receipt
    for key in ("api", "worker", "web"):
        assert receipt["images"][key]["manifest_digest"] == info[key]["manifest_digest"]
        assert (
            receipt["images"][key]["image_ref"]
            == f"ghcr.io/subhajl/egp-{key}@{info[key]['manifest_digest']}"
        )
        assert receipt["images"][key]["tag"] == f"sha-{VALID_SHA}"

    # Verify ordering: all 3 staging copies AND their raw inspections happened BEFORE any sha-<sha> copy
    calls = [json.loads(line) for line in log_file.read_text().splitlines()]
    stage_copy_indices = [
        i for i, c in enumerate(calls) if "copy" in c and ":stage-" in c[-1]
    ]
    stage_inspect_indices = [
        i for i, c in enumerate(calls) if c[0] == "inspect" and ":stage-" in c[-1]
    ]
    sha_copy_indices = [
        i for i, c in enumerate(calls) if "copy" in c and f":sha-{VALID_SHA}" in c[-1]
    ]
    assert len(stage_copy_indices) == 3
    assert len(stage_inspect_indices) == 3
    assert len(sha_copy_indices) == 3
    assert max(stage_copy_indices) < min(sha_copy_indices)
    assert max(stage_inspect_indices) < min(sha_copy_indices)
    for idx in stage_copy_indices:
        assert calls[idx][:5] == [
            "--override-os",
            "linux",
            "--override-arch",
            "amd64",
            "copy",
        ]
        assert "--preserve-digests" in calls[idx]
        assert "--digestfile" in calls[idx]

    # Idempotent retry on identical existing sha-<sha> succeeds with ZERO repeated immutable copies (L2)
    pre_retry_count = len(calls)
    receipt_retry = promote_release_bundle(
        manifest_path=manifest_path,
        bundle_dir=bundle_dir,
        repo_root=repo,
        ci_qualification=_make_ci_qualification(),
        output_receipt_path=receipt_path,
        promotion_target="production",
        expected_git_sha=VALID_SHA,
        production_promotion_enabled=True,
        acceptance_ref="ACCEPT-4C-2-PROD-001",
        promotion_run=_make_promotion_run(),
        skopeo_bin=str(skopeo),
    )
    assert receipt_retry["images"] == receipt["images"]
    retry_calls = [
        json.loads(line) for line in log_file.read_text().splitlines()[pre_retry_count:]
    ]
    assert not [c for c in retry_calls if "copy" in c and f":sha-{VALID_SHA}" in c[-1]]


def test_t18_promote_fails_closed_on_stage_error_digest_rewrite_and_conflicting_sha_tag(
    tmp_path: Path,
) -> None:
    from scripts.release_manifest import (
        ReleaseManifestError,
        generate_release_manifest,
        promote_release_bundle,
        write_manifest_atomic,
    )

    repo = _clone_minimal_repo(tmp_path / "repo")
    bundle_dir = tmp_path / "bundle"
    _build_bundle(bundle_dir, web_api_url=PROD_API_URL, web_site_url=PROD_SITE_URL)
    manifest = generate_release_manifest(
        repo_root=repo,
        git_sha=VALID_SHA,
        bundle_dir=bundle_dir,
        api_archive="egp-api.oci.tar",
        worker_archive="egp-worker.oci.tar",
        web_archive="egp-web.oci.tar",
        web_api_base_url=PROD_API_URL,
        web_site_url=PROD_SITE_URL,
    )
    manifest_path = bundle_dir / "release-manifest.json"
    write_manifest_atomic(manifest, manifest_path)

    # 1. Stage copy #2 fails -> zero sha-<sha> tags created, existing sentinel preserved
    reg1 = tmp_path / "reg1"
    log1 = tmp_path / "log1.log"
    sentinel_receipt = tmp_path / "receipt1.json"
    sentinel_receipt.write_text('{"sentinel": true}\n', encoding="utf-8")
    skopeo1 = _write_fake_skopeo(
        tmp_path / "s1", registry_root=reg1, log_file=log1, fail_on_copy_index=2
    )
    with pytest.raises(ReleaseManifestError, match="skopeo"):
        promote_release_bundle(
            manifest_path=manifest_path,
            bundle_dir=bundle_dir,
            repo_root=repo,
            ci_qualification=_make_ci_qualification(),
            output_receipt_path=sentinel_receipt,
            promotion_target="production",
            expected_git_sha=VALID_SHA,
            production_promotion_enabled=True,
            acceptance_ref="ACCEPT-001",
            promotion_run=_make_promotion_run(),
            skopeo_bin=str(skopeo1),
        )
    assert sentinel_receipt.read_text(encoding="utf-8") == '{"sentinel": true}\n'
    assert not list(reg1.rglob(f"sha-{VALID_SHA}"))

    # 2. Registry rewrites digest on copy #1 -> fails closed before any sha-<sha>
    reg2 = tmp_path / "reg2"
    log2 = tmp_path / "log2.log"
    skopeo2 = _write_fake_skopeo(
        tmp_path / "s2",
        registry_root=reg2,
        log_file=log2,
        rewrite_digest_on_copy_index=1,
    )
    with pytest.raises(ReleaseManifestError, match="digest"):
        promote_release_bundle(
            manifest_path=manifest_path,
            bundle_dir=bundle_dir,
            repo_root=repo,
            ci_qualification=_make_ci_qualification(),
            output_receipt_path=tmp_path / "receipt2.json",
            promotion_target="production",
            expected_git_sha=VALID_SHA,
            production_promotion_enabled=True,
            acceptance_ref="ACCEPT-001",
            promotion_run=_make_promotion_run(),
            skopeo_bin=str(skopeo2),
        )
    assert not (tmp_path / "receipt2.json").exists()
    assert not list(reg2.rglob(f"sha-{VALID_SHA}"))

    # 3. Conflicting existing immutable sha-<sha> tag fails closed
    reg3 = tmp_path / "reg3"
    log3 = tmp_path / "log3.log"
    conflict_repo = reg3 / "ghcr.io/subhajl/egp-api"
    (conflict_repo / "tags").mkdir(parents=True)
    (conflict_repo / "manifests").mkdir(parents=True)
    fake_raw = (
        b'{"schemaVersion":2,"mediaType":"application/vnd.oci.image.manifest.v1+json","config":{"digest":"sha256:'
        + (b"0" * 64)
        + b'"},"layers":[]}'
    )
    fake_digest = f"sha256:{hashlib.sha256(fake_raw).hexdigest()}"
    (conflict_repo / "manifests" / fake_digest.replace(":", "_")).write_bytes(fake_raw)
    (conflict_repo / "tags" / f"sha-{VALID_SHA}").write_text(
        fake_digest, encoding="utf-8"
    )
    skopeo3 = _write_fake_skopeo(tmp_path / "s3", registry_root=reg3, log_file=log3)
    with pytest.raises(ReleaseManifestError, match="conflict"):
        promote_release_bundle(
            manifest_path=manifest_path,
            bundle_dir=bundle_dir,
            repo_root=repo,
            ci_qualification=_make_ci_qualification(),
            output_receipt_path=tmp_path / "receipt3.json",
            promotion_target="production",
            expected_git_sha=VALID_SHA,
            production_promotion_enabled=True,
            acceptance_ref="ACCEPT-001",
            promotion_run=_make_promotion_run(),
            skopeo_bin=str(skopeo3),
        )
    assert not (tmp_path / "receipt3.json").exists()

    # 4. H2 / H-R2-01: Transient 503 / unauthorized / timeout / bearer-token 404 / mixed errors
    # during Stage 2 inspect all fail closed with 0 Stage 3 immutable copies
    for err_idx, err_msg in enumerate(
        (
            "received unexpected HTTP status: 503 Service Unavailable",
            "unauthorized: authentication required",
            "context deadline exceeded (timeout)",
            "Error fetching bearer token: invalid status code 404 from auth server",
            "manifest unknown: HTTP 401",
            "manifest unknown: 503 Service Unavailable",
            "received unexpected HTTP status: status code 404",
        )
    ):
        reg_err = tmp_path / f"reg-err-{err_idx}"
        log_err = tmp_path / f"log-err-{err_idx}.log"
        skopeo_err = _write_fake_skopeo(
            tmp_path / f"s-err-{err_idx}",
            registry_root=reg_err,
            log_file=log_err,
            inspect_error_on_tag=(f"sha-{VALID_SHA}", err_msg),
        )
        with pytest.raises(ReleaseManifestError, match="skopeo inspect --raw"):
            promote_release_bundle(
                manifest_path=manifest_path,
                bundle_dir=bundle_dir,
                repo_root=repo,
                ci_qualification=_make_ci_qualification(),
                output_receipt_path=tmp_path / f"receipt-err-{err_idx}.json",
                promotion_target="production",
                expected_git_sha=VALID_SHA,
                production_promotion_enabled=True,
                acceptance_ref="ACCEPT-001",
                promotion_run=_make_promotion_run(),
                skopeo_bin=str(skopeo_err),
            )
        assert not (tmp_path / f"receipt-err-{err_idx}.json").exists()
        assert not list(reg_err.rglob(f"sha-{VALID_SHA}"))

    # 5. H-R2-01: Valid 40-hex SHA containing 503 & 500 on a :5000 rehearsal registry
    # with realistic skopeo stderr succeeds (ref tokens stripped before marker classification)
    sha_with_status_digits = "5035004290abcdef1234567890abcdef50450300"
    assert len(sha_with_status_digits) == 40
    rehearsal_bundle = tmp_path / "bundle-503"
    _build_bundle(
        rehearsal_bundle,
        git_sha=sha_with_status_digits,
        web_api_url=WEB_API_URL,
        web_site_url=WEB_SITE_URL,
    )
    manifest_503 = generate_release_manifest(
        repo_root=repo,
        git_sha=sha_with_status_digits,
        bundle_dir=rehearsal_bundle,
        api_archive="egp-api.oci.tar",
        worker_archive="egp-worker.oci.tar",
        web_archive="egp-web.oci.tar",
        web_api_base_url=WEB_API_URL,
        web_site_url=WEB_SITE_URL,
    )
    manifest_503_path = rehearsal_bundle / "release-manifest.json"
    write_manifest_atomic(manifest_503, manifest_503_path)
    reg_503 = tmp_path / "reg-503"
    log_503 = tmp_path / "log-503.log"
    skopeo_503 = _write_fake_skopeo(
        tmp_path / "s-503",
        registry_root=reg_503,
        log_file=log_503,
        realistic_missing_stderr=True,
    )
    receipt_503 = promote_release_bundle(
        manifest_path=manifest_503_path,
        bundle_dir=rehearsal_bundle,
        repo_root=repo,
        ci_qualification=_make_ci_qualification(git_sha=sha_with_status_digits),
        output_receipt_path=tmp_path / "receipt-503.json",
        promotion_target="rehearsal",
        expected_git_sha=sha_with_status_digits,
        registry="127.0.0.1:5000",
        repository_prefix="127.0.0.1:5000/egp-rehearsal",
        allow_placeholder_web_domains=True,
        promotion_run=_make_promotion_run(environment="rehearsal-image-promotion"),
        skopeo_bin=str(skopeo_503),
        dest_tls_verify=False,
    )
    assert receipt_503["git_sha"] == sha_with_status_digits
    assert receipt_503["images"]["api"]["tag"] == f"sha-{sha_with_status_digits}"


# ---------------------------------------------------------------------------
# T19: Zero Skopeo Calls on Precheck Failure & Isolated Rehearsal Prefix
# ---------------------------------------------------------------------------


def test_t19_failed_prechecks_make_zero_skopeo_calls_and_rehearsal_is_isolated(
    tmp_path: Path,
) -> None:
    from scripts.release_manifest import (
        REHEARSAL_REPO_PREFIX,
        TRUSTED_PRODUCTION_REPO_PREFIX,
        ReleaseManifestError,
        generate_release_manifest,
        promote_release_bundle,
        write_manifest_atomic,
    )

    repo = _clone_minimal_repo(tmp_path / "repo")

    # Build a placeholder-domain candidate bundle
    ph_bundle = tmp_path / "ph-bundle"
    _build_bundle(ph_bundle, web_api_url=WEB_API_URL, web_site_url=WEB_SITE_URL)
    ph_manifest = generate_release_manifest(
        repo_root=repo,
        git_sha=VALID_SHA,
        bundle_dir=ph_bundle,
        api_archive="egp-api.oci.tar",
        worker_archive="egp-worker.oci.tar",
        web_archive="egp-web.oci.tar",
        web_api_base_url=WEB_API_URL,
        web_site_url=WEB_SITE_URL,
    )
    ph_manifest_path = ph_bundle / "release-manifest.json"
    write_manifest_atomic(ph_manifest, ph_manifest_path)

    # Build a non-placeholder production candidate bundle
    prod_bundle = tmp_path / "prod-bundle"
    _build_bundle(prod_bundle, web_api_url=PROD_API_URL, web_site_url=PROD_SITE_URL)
    prod_manifest = generate_release_manifest(
        repo_root=repo,
        git_sha=VALID_SHA,
        bundle_dir=prod_bundle,
        api_archive="egp-api.oci.tar",
        worker_archive="egp-worker.oci.tar",
        web_archive="egp-web.oci.tar",
        web_api_base_url=PROD_API_URL,
        web_site_url=PROD_SITE_URL,
    )
    prod_manifest_path = prod_bundle / "release-manifest.json"
    write_manifest_atomic(prod_manifest, prod_manifest_path)

    reg = tmp_path / "registry"
    log_file = tmp_path / "skopeo.log"
    skopeo = _write_fake_skopeo(tmp_path, registry_root=reg, log_file=log_file)

    # 1. Production with admin flag disabled -> 0 skopeo calls
    with pytest.raises(ReleaseManifestError, match="production"):
        promote_release_bundle(
            manifest_path=prod_manifest_path,
            bundle_dir=prod_bundle,
            repo_root=repo,
            ci_qualification=_make_ci_qualification(),
            output_receipt_path=tmp_path / "r1.json",
            promotion_target="production",
            production_promotion_enabled=False,
            acceptance_ref="ACCEPT-001",
            promotion_run=_make_promotion_run(),
            skopeo_bin=str(skopeo),
        )

    # 2. Production with missing acceptance_ref -> 0 skopeo calls
    with pytest.raises(ReleaseManifestError, match="acceptance"):
        promote_release_bundle(
            manifest_path=prod_manifest_path,
            bundle_dir=prod_bundle,
            repo_root=repo,
            ci_qualification=_make_ci_qualification(),
            output_receipt_path=tmp_path / "r2.json",
            promotion_target="production",
            production_promotion_enabled=True,
            acceptance_ref="   ",
            promotion_run=_make_promotion_run(),
            skopeo_bin=str(skopeo),
        )

    # 3. Placeholder web domains in production -> 0 skopeo calls
    with pytest.raises(ReleaseManifestError, match="placeholder"):
        promote_release_bundle(
            manifest_path=ph_manifest_path,
            bundle_dir=ph_bundle,
            repo_root=repo,
            ci_qualification=_make_ci_qualification(),
            output_receipt_path=tmp_path / "r3.json",
            promotion_target="production",
            production_promotion_enabled=True,
            acceptance_ref="ACCEPT-001",
            promotion_run=_make_promotion_run(),
            skopeo_bin=str(skopeo),
        )

    # 4. Failed CI job -> 0 skopeo calls
    bad_ci = _make_ci_qualification()
    bad_ci["jobs"][0]["conclusion"] = "failure"
    with pytest.raises(ReleaseManifestError):
        promote_release_bundle(
            manifest_path=prod_manifest_path,
            bundle_dir=prod_bundle,
            repo_root=repo,
            ci_qualification=bad_ci,
            output_receipt_path=tmp_path / "r4.json",
            promotion_target="production",
            production_promotion_enabled=True,
            acceptance_ref="ACCEPT-001",
            promotion_run=_make_promotion_run(),
            skopeo_bin=str(skopeo),
        )

    # 5. Rehearsal targeting production prefix or registry aliases (M2 / Tier 1 #1) -> 0 skopeo calls
    for bad_reg, bad_prefix in (
        ("ghcr.io", TRUSTED_PRODUCTION_REPO_PREFIX),
        ("ghcr.io:443", "ghcr.io:443/subhajl/egp"),
        ("ghcr.io.", "ghcr.io./subhajl/egp"),
        ("ghcr.io.:443", "ghcr.io.:443/subhajl/egp"),
    ):
        with pytest.raises(ReleaseManifestError):
            promote_release_bundle(
                manifest_path=ph_manifest_path,
                bundle_dir=ph_bundle,
                repo_root=repo,
                ci_qualification=_make_ci_qualification(),
                output_receipt_path=tmp_path / "r5.json",
                promotion_target="rehearsal",
                registry=bad_reg,
                repository_prefix=bad_prefix,
                allow_placeholder_web_domains=True,
                promotion_run=_make_promotion_run(
                    environment="rehearsal-image-promotion"
                ),
                skopeo_bin=str(skopeo),
            )

    assert not log_file.exists(), "failed prechecks must invoke zero skopeo calls"
    for name in ("r1.json", "r2.json", "r3.json", "r4.json", "r5.json"):
        assert not (tmp_path / name).exists()

    # 6. Controlled rehearsal with isolated non-prod prefix + explicit placeholder opt-in succeeds
    rehearsal_receipt = promote_release_bundle(
        manifest_path=ph_manifest_path,
        bundle_dir=ph_bundle,
        repo_root=repo,
        ci_qualification=_make_ci_qualification(),
        output_receipt_path=tmp_path / "rehearsal-receipt.json",
        promotion_target="rehearsal",
        repository_prefix=REHEARSAL_REPO_PREFIX,
        allow_placeholder_web_domains=True,
        promotion_run=_make_promotion_run(environment="rehearsal-image-promotion"),
        skopeo_bin=str(skopeo),
    )
    assert rehearsal_receipt["promotion_target"] == "rehearsal"
    assert rehearsal_receipt["repository_prefix"] == REHEARSAL_REPO_PREFIX
    assert rehearsal_receipt["uses_placeholder_web_domains"] is True
    assert rehearsal_receipt["images"]["api"]["image_ref"].startswith(
        f"{REHEARSAL_REPO_PREFIX}-api@sha256:"
    )


def test_m_r2_01_cli_verify_qualification_ci_json_uses_regular_file_reader(
    tmp_path: Path,
) -> None:
    import subprocess

    from scripts.release_manifest import REPO_ROOT

    qual_file = tmp_path / "ci-qualification.json"
    qual_file.write_text(json.dumps(_make_ci_qualification()), encoding="utf-8")

    # Regular file accepted
    res_ok = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(REPO_ROOT / "scripts/release_manifest.py"),
            "verify-qualification",
            "--expected-git-sha",
            VALID_SHA,
            "--ci-qualification-json",
            str(qual_file),
        ],
        cwd=REPO_ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert res_ok.returncode == 0, res_ok.stderr

    # Symlink rejected
    qual_link = tmp_path / "ci-qualification-link.json"
    qual_link.symlink_to(qual_file)
    res_sym = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(REPO_ROOT / "scripts/release_manifest.py"),
            "verify-qualification",
            "--expected-git-sha",
            VALID_SHA,
            "--ci-qualification-json",
            str(qual_link),
        ],
        cwd=REPO_ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert res_sym.returncode != 0
    assert "symlink" in res_sym.stderr.lower()

    # Non-regular file (directory) rejected via _read_regular_file_bytes
    qual_dir = tmp_path / "ci-qualification-dir"
    qual_dir.mkdir()
    res_dir = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(REPO_ROOT / "scripts/release_manifest.py"),
            "verify-qualification",
            "--expected-git-sha",
            VALID_SHA,
            "--ci-qualification-json",
            str(qual_dir),
        ],
        cwd=REPO_ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert res_dir.returncode != 0
    assert "regular file" in res_dir.stderr.lower()
