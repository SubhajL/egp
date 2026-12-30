"""PR-4C-1 tests: build-once OCI candidate inspection, release manifest, web smoke, quarantine."""

from __future__ import annotations

import copy
import gzip
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import threading
from typing import Any

import pytest
import yaml

from tests.operations.test_release_provenance import assert_publish_workflow_quarantined

REPO_ROOT = Path(__file__).resolve().parents[2]
VALID_SHA = "5402402b8eb95007990c96f9a1b4b99f8c5ddc5b"
ALT_SHA = "f1e8182cdabb07b8c890b5a2ad2d8f1672e0125a"
WEB_API_URL = "https://api.egp.example.com"
WEB_SITE_URL = "https://app.egp.example.com"
PROD_API_URL = "https://api.egp-prod.th"
PROD_SITE_URL = "https://app.egp-prod.th"

ADVERSARIAL_URLS: tuple[str, ...] = (
    "",
    "   ",
    "http://api.example.com",
    "ftp://api.example.com",
    "https://localhost",
    "https://localhost:3000",
    "https://localhost.",
    "https://localhost..",
    "https://sub.localhost",
    "https://api:8000",
    "https://127.0.0.1",
    "https://127.0.0.1:8010",
    "https://127.255.255.254",
    "https://127.1",
    "https://2130706433",
    "https://0x7f000001",
    "https://0177.0.0.1",
    "https://0.0.0.0",
    "https://169.254.169.254",
    "https://[::1]",
    "https://[::1]:3000",
    "https://[0:0:0:0:0:0:0:1]",
    "https://[::]",
    "https://[0:0:0:0:0:0:0:0]",
    "https://[::ffff:127.0.0.1]",
    "https://[::ffff:7f00:1]",
    "https://[::ffff:0.0.0.0]",
    "https://[::ffff:169.254.169.254]",
    "https://[fe80::1]",
    "https://[fe90::1]",
    "https://%6cocalhost",
    "https://user:pass@api.example.com",
    "https://api.example.com\\@evil.com",
    "https://api.example.com\n",
    "https://api.example.com\t",
    "https://api.example.com/a\x85b",
    "https://api.example.com/a\ufeffb",
    "https://xn--a.example.com",
    "https://api.xn--aa",
    "https://xn--lsa.example.com",
    "https://api.example.com:0",
    "https://api.example.com:70000",
)

VALID_PUBLIC_URLS: tuple[str, ...] = (
    "https://api.example.com",
    "https://api.example.com/",
    "HTTPS://API.EXAMPLE.COM/",
    "https://01.api.example.com",
    "https://0x1.example.com",
    "https://app.egp-prod.th:8443/prefix",
    "https://xn--bcher-kva.example",
    "https://xn--fa-hia.de",
    "https://93.184.216.34",
    "https://[2606:2800:220:1:248:1893:25c8:1946]",
)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_executable(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _add_tar_bytes(tf: tarfile.TarFile, name: str, data: bytes) -> None:
    info = tarfile.TarInfo(name=name)
    info.size = len(data)
    info.mode = 0o644
    tf.addfile(info, io.BytesIO(data))


def _build_oci_archive(
    dest: Path,
    *,
    role: str,
    git_sha: str = VALID_SHA,
    user: str | None = None,
    labels: dict[str, str] | None = None,
    env: list[str] | None = None,
    entrypoint: list[str] | None = None,
    cmd: list[str] | None = None,
    os_name: str = "linux",
    arch: str = "amd64",
    nested_index: bool = False,
    extra_runnable_manifest: bool = False,
    tamper_layer: bool = False,
    tamper_config: bool = False,
    tamper_manifest: bool = False,
    substitute_layer_keep_config: bool = False,
    duplicate_member: bool = False,
    include_symlink: bool = False,
    compress_outer_tar: bool = False,
    layer_seed: bytes | None = None,
) -> dict[str, str]:
    """Create a real OCI layout tar archive matching Buildx --output type=oci."""

    if role == "api":
        default_user = "10001:10001"
        default_entrypoint: list[str] = []
        default_cmd = [
            "uvicorn",
            "egp_api.main:create_app",
            "--factory",
            "--host",
            "0.0.0.0",
            "--port",
            "8000",
        ]
        default_env = [
            "PATH=/app/.venv/bin:/usr/bin:/bin",
            f"EGP_RELEASE_SHA={git_sha}",
        ]
        default_labels = {"org.opencontainers.image.revision": git_sha}
    elif role == "worker":
        default_user = "10001:10001"
        default_entrypoint = []
        default_cmd = ["python", "-m", "egp_worker.main"]
        default_env = [
            "PATH=/app/.venv/bin:/usr/bin:/bin",
            "PLAYWRIGHT_BROWSERS_PATH=/ms-playwright",
            f"EGP_RELEASE_SHA={git_sha}",
        ]
        default_labels = {"org.opencontainers.image.revision": git_sha}
    elif role == "web":
        default_user = "nextjs"
        default_entrypoint = ["docker-entrypoint.sh"]
        default_cmd = ["node", "server.js"]
        default_env = [
            "NODE_ENV=production",
            "PORT=3000",
            f"EGP_RELEASE_SHA={git_sha}",
        ]
        default_labels = {
            "org.opencontainers.image.revision": git_sha,
            "com.egp.web.api_base_url": WEB_API_URL,
            "com.egp.web.site_url": WEB_SITE_URL,
        }
    else:
        raise ValueError(f"unsupported role {role!r}")

    resolved_user = default_user if user is None else user
    resolved_entrypoint = default_entrypoint if entrypoint is None else entrypoint
    resolved_cmd = default_cmd if cmd is None else cmd
    resolved_env = default_env if env is None else env
    resolved_labels = default_labels if labels is None else labels

    raw_tar_buf = io.BytesIO()
    with tarfile.open(fileobj=raw_tar_buf, mode="w") as ltf:
        _add_tar_bytes(
            ltf,
            f"egp-{role}.txt",
            layer_seed or f"egp-layer-{role}-{git_sha}".encode(),
        )
    uncompressed_layer = raw_tar_buf.getvalue()
    diff_id = f"sha256:{_sha256_bytes(uncompressed_layer)}"
    compressed_layer = gzip.compress(uncompressed_layer, mtime=0)

    if substitute_layer_keep_config:
        alt_buf = io.BytesIO()
        with tarfile.open(fileobj=alt_buf, mode="w") as ltf:
            _add_tar_bytes(ltf, f"egp-{role}.txt", b"substituted-layer-payload")
        layer_bytes = gzip.compress(alt_buf.getvalue(), mtime=0)
    else:
        layer_bytes = compressed_layer
    layer_digest = f"sha256:{_sha256_bytes(layer_bytes)}"

    config_inner: dict[str, Any] = {
        "User": resolved_user,
        "Env": resolved_env,
        "Cmd": resolved_cmd,
        "Labels": resolved_labels,
    }
    if resolved_entrypoint:
        config_inner["Entrypoint"] = resolved_entrypoint

    config_doc: dict[str, Any] = {
        "architecture": arch,
        "os": os_name,
        "config": config_inner,
        "rootfs": {
            "type": "layers",
            "diff_ids": [diff_id],
        },
    }
    config_bytes = json.dumps(config_doc, sort_keys=True).encode("utf-8")
    config_digest = f"sha256:{_sha256_bytes(config_bytes)}"

    manifest_doc: dict[str, Any] = {
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "config": {
            "mediaType": "application/vnd.oci.image.config.v1+json",
            "digest": config_digest,
            "size": len(config_bytes),
        },
        "layers": [
            {
                "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
                "digest": layer_digest,
                "size": len(layer_bytes),
            }
        ],
    }
    manifest_bytes = json.dumps(manifest_doc, sort_keys=True).encode("utf-8")
    manifest_digest = f"sha256:{_sha256_bytes(manifest_bytes)}"

    manifest_desc: dict[str, Any] = {
        "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "digest": manifest_digest,
        "size": len(manifest_bytes),
        "platform": {"os": os_name, "architecture": arch},
    }

    blobs: dict[str, bytes] = {
        f"blobs/sha256/{layer_digest.split(':', 1)[1]}": (
            layer_bytes[:-1] + b"X" if tamper_layer else layer_bytes
        ),
        f"blobs/sha256/{config_digest.split(':', 1)[1]}": (
            config_bytes[:-1] + b" " if tamper_config else config_bytes
        ),
        f"blobs/sha256/{manifest_digest.split(':', 1)[1]}": (
            manifest_bytes[:-1] + b" " if tamper_manifest else manifest_bytes
        ),
    }

    if nested_index:
        inner_manifests = [manifest_desc]
        if extra_runnable_manifest:
            inner_manifests.append(copy.deepcopy(manifest_desc))
        inner_index_bytes = json.dumps(
            {
                "schemaVersion": 2,
                "mediaType": "application/vnd.oci.image.index.v1+json",
                "manifests": inner_manifests,
            },
            sort_keys=True,
        ).encode("utf-8")
        inner_index_digest = f"sha256:{_sha256_bytes(inner_index_bytes)}"
        blobs[f"blobs/sha256/{inner_index_digest.split(':', 1)[1]}"] = inner_index_bytes
        top_manifests = [
            {
                "mediaType": "application/vnd.oci.image.index.v1+json",
                "digest": inner_index_digest,
                "size": len(inner_index_bytes),
            }
        ]
    else:
        top_manifests = [manifest_desc]
        if extra_runnable_manifest:
            top_manifests.append(copy.deepcopy(manifest_desc))

    index_bytes = json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.index.v1+json",
            "manifests": top_manifests,
        },
        sort_keys=True,
    ).encode("utf-8")
    oci_layout_bytes = json.dumps({"imageLayoutVersion": "1.0.0"}).encode("utf-8")

    dest.parent.mkdir(parents=True, exist_ok=True)
    tar_mode = "w:gz" if compress_outer_tar else "w"
    with tarfile.open(dest, mode=tar_mode) as tf:
        _add_tar_bytes(tf, "oci-layout", oci_layout_bytes)
        _add_tar_bytes(tf, "index.json", index_bytes)
        for blob_path, blob_bytes in sorted(blobs.items()):
            _add_tar_bytes(tf, blob_path, blob_bytes)
        if duplicate_member:
            _add_tar_bytes(tf, "oci-layout", oci_layout_bytes)
        if include_symlink:
            sym = tarfile.TarInfo(name="blobs/sha256/evil-link")
            sym.type = tarfile.SYMTYPE
            sym.linkname = "/etc/passwd"
            tf.addfile(sym)

    return {
        "manifest_digest": manifest_digest,
        "config_digest": config_digest,
        "layer_digest": layer_digest,
    }


def _build_bundle(
    bundle_dir: Path,
    *,
    git_sha: str = VALID_SHA,
    nested_index: bool = False,
    web_api_url: str = WEB_API_URL,
    web_site_url: str = WEB_SITE_URL,
) -> dict[str, dict[str, str]]:
    api_info = _build_oci_archive(
        bundle_dir / "egp-api.oci.tar",
        role="api",
        git_sha=git_sha,
        nested_index=nested_index,
    )
    worker_info = _build_oci_archive(
        bundle_dir / "egp-worker.oci.tar",
        role="worker",
        git_sha=git_sha,
        nested_index=nested_index,
    )
    web_info = _build_oci_archive(
        bundle_dir / "egp-web.oci.tar",
        role="web",
        git_sha=git_sha,
        nested_index=nested_index,
        labels={
            "org.opencontainers.image.revision": git_sha,
            "com.egp.web.api_base_url": web_api_url,
            "com.egp.web.site_url": web_site_url,
        },
    )
    return {"api": api_info, "worker": worker_info, "web": web_info}


def _clone_minimal_repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    for rel in (
        "packages/db/src/migrations",
        "apps/web/src/lib/generated/openapi.json",
        "apps/web/src/lib/generated/api-types.ts",
        "apps/web/vercel.json",
        "apps/web/package-lock.json",
        "apps/web/next.config.mjs",
        "packages/domain/src/egp_domain/capture_completion.py",
        "apps/api/src/egp_api/executors/capture_completion_reconcile.py",
        "deploy/db-security-policy.json",
    ):
        src = REPO_ROOT / rel
        dst = root / rel
        if src.is_dir():
            shutil.copytree(src, dst)
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
    return root


def _extract_web_dockerfile_node_validator() -> str:
    dockerfile = (REPO_ROOT / "apps/web/Dockerfile").read_text(encoding="utf-8")
    match = re.search(
        r"RUN node -e '(?P<script>.*?)'\n",
        dockerfile,
        flags=re.DOTALL,
    )
    assert match is not None, (
        "apps/web/Dockerfile must contain an executable Node validator"
    )
    # Mirror Dockerfile line-continuation parsing (`\<newline>` stripped).
    return re.sub(r"\\\n", "", match.group("script"))


def _run_web_dockerfile_validator(
    *,
    release_sha: str,
    api_base_url: str,
    site_url: str,
) -> subprocess.CompletedProcess[str]:
    script = _extract_web_dockerfile_node_validator()
    env = {
        **os.environ,
        "EGP_RELEASE_SHA": release_sha,
        "NEXT_PUBLIC_EGP_API_BASE_URL": api_base_url,
        "NEXT_PUBLIC_SITE_URL": site_url,
    }
    return subprocess.run(
        ["node", "-e", script],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )


# ---------------------------------------------------------------------------
# T1-T6, T11-T18, T20-T24: scripts/release_manifest.py
# ---------------------------------------------------------------------------


def test_t1_generate_release_manifest_full_contract(tmp_path: Path) -> None:
    from scripts.release_manifest import (
        generate_release_manifest,
        validate_release_manifest_structure,
    )

    bundle_dir = tmp_path / "bundle"
    info = _build_bundle(
        bundle_dir,
        web_api_url=PROD_API_URL,
        web_site_url=PROD_SITE_URL,
    )
    manifest = generate_release_manifest(
        repo_root=REPO_ROOT,
        git_sha=VALID_SHA,
        bundle_dir=bundle_dir,
        api_archive="egp-api.oci.tar",
        worker_archive="egp-worker.oci.tar",
        web_archive="egp-web.oci.tar",
        web_api_base_url=PROD_API_URL,
        web_site_url=PROD_SITE_URL,
        expected_image_ids={
            "api": info["api"]["config_digest"],
            "worker": info["worker"]["config_digest"],
            "web": info["web"]["config_digest"],
        },
    )

    validate_release_manifest_structure(manifest)
    assert manifest["schema_version"] == 1
    assert manifest["git_sha"] == VALID_SHA
    assert manifest["candidate_bundle_name"] == f"release-candidates-{VALID_SHA}"
    assert set(manifest["images"].keys()) == {"api", "worker", "web"}
    assert set(manifest["roles"].keys()) == {
        "migrate",
        "api",
        "webhook-executor",
        "crawler-agent-inbox-executor",
        "discovery-executor",
        "web",
    }
    assert manifest["roles"]["migrate"]["image_key"] == "api"
    assert manifest["roles"]["discovery-executor"]["image_key"] == "worker"
    assert manifest["roles"]["web"]["image_key"] == "web"
    assert manifest["capture_completion"]["protocol_version"] == 1
    assert (
        manifest["capture_completion"]["required_migration"]
        == "041_capture_completion_receipts.sql"
    )
    assert (
        manifest["capture_completion"]["serving_enforcement_env"]
        == "EGP_VERIFIED_ARTIFACT_SERVING_ENFORCED"
    )
    assert manifest["capture_completion"]["default_serving_enforced"] is True
    assert (
        manifest["capture_completion"]["backout_contract"]["schema_backout_mode"]
        == "pause_and_fix_forward"
    )
    assert (
        manifest["capture_completion"]["backout_contract"][
            "pre_041_app_rollback_compatible"
        ]
        is False
    )
    assert manifest["web_artifact"]["deployment_target"] == "vercel"
    assert manifest["web_artifact"]["required_node_major_version"] == 22
    assert manifest["web_artifact"]["deployment_evidence_status"] == "unverified_in_ci"
    assert manifest["web_artifact"]["allow_loopback_urls"] is False
    assert manifest["web_artifact"]["uses_placeholder_domains"] is False
    assert (
        manifest["web_artifact"]["single_host_container"] == manifest["images"]["web"]
    )
    assert manifest["db_security_policy"]["policy_version"] == "v0"
    assert manifest["db_security_policy"]["status"] == "baseline"
    assert manifest["db_security_policy"]["enforced"] is False


def test_t2_manifest_determinism_and_strict_json_loader(tmp_path: Path) -> None:
    from scripts.release_manifest import (
        ReleaseManifestError,
        generate_release_manifest,
        load_release_manifest_json,
        serialize_manifest,
        validate_release_manifest_structure,
        write_manifest_atomic,
    )

    bundle_dir = tmp_path / "bundle"
    _build_bundle(bundle_dir)

    first = generate_release_manifest(
        repo_root=REPO_ROOT,
        git_sha=VALID_SHA,
        bundle_dir=bundle_dir,
        api_archive="egp-api.oci.tar",
        worker_archive="egp-worker.oci.tar",
        web_archive="egp-web.oci.tar",
        web_api_base_url=WEB_API_URL,
        web_site_url=WEB_SITE_URL,
    )
    second = generate_release_manifest(
        repo_root=REPO_ROOT,
        git_sha=VALID_SHA,
        bundle_dir=bundle_dir,
        api_archive="egp-api.oci.tar",
        worker_archive="egp-worker.oci.tar",
        web_archive="egp-web.oci.tar",
        web_api_base_url=WEB_API_URL,
        web_site_url=WEB_SITE_URL,
    )
    assert first["web_artifact"]["uses_placeholder_domains"] is True
    assert serialize_manifest(first) == serialize_manifest(second)

    out_path = tmp_path / "release-manifest.json"
    write_manifest_atomic(first, out_path)
    loaded = load_release_manifest_json(out_path)
    validate_release_manifest_structure(loaded)
    assert loaded == first

    dup_path = tmp_path / "dup.json"
    dup_path.write_text(
        '{"schema_version": 1, "schema_version": 1}\n', encoding="utf-8"
    )
    with pytest.raises(ReleaseManifestError, match="duplicate"):
        load_release_manifest_json(dup_path)

    nan_path = tmp_path / "nan.json"
    nan_path.write_text('{"schema_version": NaN}\n', encoding="utf-8")
    with pytest.raises(ReleaseManifestError, match="non-finite"):
        load_release_manifest_json(nan_path)


def test_t3_rejects_loopback_non_https_and_baked_web_env(tmp_path: Path) -> None:
    from scripts.release_manifest import ReleaseManifestError, generate_release_manifest

    bundle_dir = tmp_path / "bundle"
    _build_bundle(bundle_dir)

    with pytest.raises(ReleaseManifestError, match="loopback"):
        generate_release_manifest(
            repo_root=REPO_ROOT,
            git_sha=VALID_SHA,
            bundle_dir=bundle_dir,
            api_archive="egp-api.oci.tar",
            worker_archive="egp-worker.oci.tar",
            web_archive="egp-web.oci.tar",
            web_api_base_url=WEB_API_URL,
            web_site_url=WEB_SITE_URL,
            allow_loopback_urls=True,
        )

    with pytest.raises(ReleaseManifestError):
        generate_release_manifest(
            repo_root=REPO_ROOT,
            git_sha=VALID_SHA,
            bundle_dir=bundle_dir,
            api_archive="egp-api.oci.tar",
            worker_archive="egp-worker.oci.tar",
            web_archive="egp-web.oci.tar",
            web_api_base_url="http://127.0.0.1:8010",
            web_site_url=WEB_SITE_URL,
        )

    _build_oci_archive(
        bundle_dir / "egp-web.oci.tar",
        role="web",
        env=[
            "NODE_ENV=production",
            f"EGP_RELEASE_SHA={VALID_SHA}",
            "NEXT_PUBLIC_SITE_URL",
        ],
    )
    with pytest.raises(ReleaseManifestError, match="bare"):
        generate_release_manifest(
            repo_root=REPO_ROOT,
            git_sha=VALID_SHA,
            bundle_dir=bundle_dir,
            api_archive="egp-api.oci.tar",
            worker_archive="egp-worker.oci.tar",
            web_archive="egp-web.oci.tar",
            web_api_base_url=WEB_API_URL,
            web_site_url=WEB_SITE_URL,
        )

    _build_oci_archive(
        bundle_dir / "egp-web.oci.tar",
        role="web",
        env=[
            "NODE_ENV=production",
            f"EGP_RELEASE_SHA={VALID_SHA}",
            "NEXT_PUBLIC_EGP_API_BASE_URL=http://127.0.0.1:8010",
            f"NEXT_PUBLIC_EGP_API_BASE_URL={WEB_API_URL}",
        ],
    )
    with pytest.raises(ReleaseManifestError, match="NEXT_PUBLIC_"):
        generate_release_manifest(
            repo_root=REPO_ROOT,
            git_sha=VALID_SHA,
            bundle_dir=bundle_dir,
            api_archive="egp-api.oci.tar",
            worker_archive="egp-worker.oci.tar",
            web_archive="egp-web.oci.tar",
            web_api_base_url=WEB_API_URL,
            web_site_url=WEB_SITE_URL,
        )


def test_t4_rejects_bad_sha_root_user_tampered_blobs_and_traversal(
    tmp_path: Path,
) -> None:
    from scripts.release_manifest import (
        ReleaseManifestError,
        inspect_oci_archive,
        validate_release_sha,
    )

    for bad_sha in ("localdev", "", VALID_SHA.upper(), VALID_SHA[:-1], f"{VALID_SHA}a"):
        with pytest.raises(ReleaseManifestError):
            validate_release_sha(bad_sha)

    bundle_dir = tmp_path / "bundle"
    bundle_dir.mkdir()

    # Mixed SHA revision
    mixed = bundle_dir / "mixed.oci.tar"
    _build_oci_archive(mixed, role="api", git_sha=ALT_SHA)
    with pytest.raises(ReleaseManifestError, match="revision"):
        inspect_oci_archive(
            mixed, bundle_dir=bundle_dir, expected_git_sha=VALID_SHA, image_key="api"
        )

    # Missing or duplicate EGP_RELEASE_SHA env
    no_env = bundle_dir / "no-env.oci.tar"
    _build_oci_archive(no_env, role="api", env=["PATH=/usr/bin"])
    with pytest.raises(ReleaseManifestError, match="EGP_RELEASE_SHA"):
        inspect_oci_archive(
            no_env, bundle_dir=bundle_dir, expected_git_sha=VALID_SHA, image_key="api"
        )

    dup_env = bundle_dir / "dup-env.oci.tar"
    _build_oci_archive(
        dup_env,
        role="api",
        env=[f"EGP_RELEASE_SHA={VALID_SHA}", f"EGP_RELEASE_SHA={ALT_SHA}"],
    )
    with pytest.raises(ReleaseManifestError, match="EGP_RELEASE_SHA"):
        inspect_oci_archive(
            dup_env, bundle_dir=bundle_dir, expected_git_sha=VALID_SHA, image_key="api"
        )

    # Root users (including zero-padded / signed UID 0)
    for root_user in ("", "0", "0:0", "00", "00:1001", "+0", "root", "root:root"):
        root_tar = (
            bundle_dir
            / f"root-{root_user.replace(':', '_').replace('+', 'p') or 'empty'}.oci.tar"
        )
        _build_oci_archive(root_tar, role="api", user=root_user)
        with pytest.raises(ReleaseManifestError, match="non-root"):
            inspect_oci_archive(
                root_tar,
                bundle_dir=bundle_dir,
                expected_git_sha=VALID_SHA,
                image_key="api",
            )

    # Tampered layer, config, manifest blobs
    for flag in ("tamper_layer", "tamper_config", "tamper_manifest"):
        bad_tar = bundle_dir / f"{flag}.oci.tar"
        _build_oci_archive(bad_tar, role="api", **{flag: True})
        with pytest.raises(ReleaseManifestError, match="digest"):
            inspect_oci_archive(
                bad_tar,
                bundle_dir=bundle_dir,
                expected_git_sha=VALID_SHA,
                image_key="api",
            )

    # Path traversal outside bundle_dir
    outside = tmp_path / "outside.oci.tar"
    _build_oci_archive(outside, role="api")
    with pytest.raises(ReleaseManifestError, match="bundle"):
        inspect_oci_archive(
            bundle_dir / "../outside.oci.tar",
            bundle_dir=bundle_dir,
            expected_git_sha=VALID_SHA,
            image_key="api",
        )

    # Relative bundle_dir + absolute archive_path succeeds even with unrelated cwd symlink
    rel_work = tmp_path / "relwork"
    rel_bundle = rel_work / "dist"
    rel_archive = rel_bundle / "egp-api.oci.tar"
    _build_oci_archive(rel_archive, role="api")
    (rel_work / "egp-api.oci.tar").symlink_to(outside)
    prev_cwd = Path.cwd()
    os.chdir(rel_work)
    try:
        meta_rel = inspect_oci_archive(
            rel_archive.resolve(),
            bundle_dir=Path("dist"),
            expected_git_sha=VALID_SHA,
            image_key="api",
        )
        assert meta_rel.archive_path == "egp-api.oci.tar"
    finally:
        os.chdir(prev_cwd)


def test_t5_dynamic_migration_evolution_and_tamper_detection(tmp_path: Path) -> None:
    from scripts.check_migration_manifest import render_manifest
    from scripts.release_manifest import (
        ReleaseManifestError,
        collect_migration_identity,
    )

    repo_copy = _clone_minimal_repo(tmp_path)
    baseline = collect_migration_identity(repo_copy)

    migrations_dir = repo_copy / "packages/db/src/migrations"
    prefixes = [
        int(path.name.split("_", 1)[0])
        for path in migrations_dir.glob("*.sql")
        if path.name.split("_", 1)[0].isdigit()
    ]
    next_prefix = max(prefixes) + 1
    synthetic_name = f"{next_prefix:03d}_synthetic_future_migration.sql"
    (migrations_dir / synthetic_name).write_text("SELECT 1;\n", encoding="utf-8")
    (migrations_dir / "manifest.sha256").write_text(
        render_manifest(migrations_dir), encoding="utf-8"
    )

    evolved = collect_migration_identity(repo_copy)
    assert evolved["migration_count"] == baseline["migration_count"] + 1
    assert evolved["latest_migration"] == synthetic_name
    assert (
        evolved["required_entries"]["041_capture_completion_receipts.sql"]
        == baseline["required_entries"]["041_capture_completion_receipts.sql"]
    )
    assert evolved["manifest_sha256"] != baseline["manifest_sha256"]

    # Tamper SQL without updating manifest.sha256 -> fails closed
    (migrations_dir / synthetic_name).write_text("SELECT 2;\n", encoding="utf-8")
    with pytest.raises(ReleaseManifestError, match="manifest"):
        collect_migration_identity(repo_copy)


def test_t6_missing_openapi_vercel_and_malformed_db_security_policy(
    tmp_path: Path,
) -> None:
    from scripts.release_manifest import (
        ReleaseManifestError,
        collect_db_security_policy_identity,
        collect_openapi_identity,
        generate_release_manifest,
    )

    repo_copy = _clone_minimal_repo(tmp_path)

    # Corrupt OpenAPI
    (repo_copy / "apps/web/src/lib/generated/openapi.json").write_text(
        "{not-json", encoding="utf-8"
    )
    with pytest.raises(ReleaseManifestError):
        collect_openapi_identity(repo_copy)

    # Missing Vercel file fails generate
    repo_copy2 = _clone_minimal_repo(tmp_path / "r2")
    (repo_copy2 / "apps/web/vercel.json").unlink()
    bundle_dir = tmp_path / "bundle"
    _build_bundle(bundle_dir)
    with pytest.raises(ReleaseManifestError, match="vercel.json"):
        generate_release_manifest(
            repo_root=repo_copy2,
            git_sha=VALID_SHA,
            bundle_dir=bundle_dir,
            api_archive="egp-api.oci.tar",
            worker_archive="egp-worker.oci.tar",
            web_archive="egp-web.oci.tar",
            web_api_base_url=WEB_API_URL,
            web_site_url=WEB_SITE_URL,
        )

    # Contradictory/malformed db-security-policy.json cases
    policy_path = repo_copy / "deploy/db-security-policy.json"
    valid_policy = json.loads(policy_path.read_text(encoding="utf-8"))

    bad_policies = [
        {**valid_policy, "schema_version": 2},
        {**valid_policy, "schema_version": True},
        {**valid_policy, "policy_version": "baseline"},
        {**valid_policy, "status": "baseline", "enforced": True},
        {**valid_policy, "status": "enforced", "enforced": False},
        {
            **valid_policy,
            "grants": {"enforced": True, "mode": "contradictory"},
        },
        {
            **valid_policy,
            "roles": {k: v for k, v in valid_policy["roles"].items() if k != "auditor"},
        },
    ]
    for mutated in bad_policies:
        policy_path.write_text(json.dumps(mutated), encoding="utf-8")
        with pytest.raises(ReleaseManifestError):
            collect_db_security_policy_identity(repo_copy)


def test_t11_supports_both_direct_manifest_and_nested_oci_index(
    tmp_path: Path,
) -> None:
    from scripts.release_manifest import inspect_oci_archive

    bundle_dir = tmp_path / "bundle"
    direct_info = _build_bundle(bundle_dir / "direct", nested_index=False)
    nested_info = _build_bundle(bundle_dir / "nested", nested_index=True)

    direct_meta = inspect_oci_archive(
        bundle_dir / "direct/egp-api.oci.tar",
        bundle_dir=bundle_dir / "direct",
        expected_git_sha=VALID_SHA,
        image_key="api",
        expected_image_id=direct_info["api"]["config_digest"],
    )
    nested_meta = inspect_oci_archive(
        bundle_dir / "nested/egp-api.oci.tar",
        bundle_dir=bundle_dir / "nested",
        expected_git_sha=VALID_SHA,
        image_key="api",
        expected_image_id=nested_info["api"]["manifest_digest"],
    )
    assert direct_meta.platform == "linux/amd64"
    assert nested_meta.platform == "linux/amd64"


def test_t12_rejects_api_worker_swap_duplicate_archives_and_id_mismatch(
    tmp_path: Path,
) -> None:
    from scripts.release_manifest import ReleaseManifestError, generate_release_manifest

    bundle_dir = tmp_path / "bundle"
    info = _build_bundle(bundle_dir)

    # Swapped API & worker archives
    with pytest.raises(ReleaseManifestError):
        generate_release_manifest(
            repo_root=REPO_ROOT,
            git_sha=VALID_SHA,
            bundle_dir=bundle_dir,
            api_archive="egp-worker.oci.tar",
            worker_archive="egp-api.oci.tar",
            web_archive="egp-web.oci.tar",
            web_api_base_url=WEB_API_URL,
            web_site_url=WEB_SITE_URL,
        )

    # Reused archive across two keys
    with pytest.raises(ReleaseManifestError):
        generate_release_manifest(
            repo_root=REPO_ROOT,
            git_sha=VALID_SHA,
            bundle_dir=bundle_dir,
            api_archive="egp-api.oci.tar",
            worker_archive="egp-api.oci.tar",
            web_archive="egp-web.oci.tar",
            web_api_base_url=WEB_API_URL,
            web_site_url=WEB_SITE_URL,
        )

    # Mismatched expected image ID
    with pytest.raises(ReleaseManifestError, match="image id"):
        generate_release_manifest(
            repo_root=REPO_ROOT,
            git_sha=VALID_SHA,
            bundle_dir=bundle_dir,
            api_archive="egp-api.oci.tar",
            worker_archive="egp-worker.oci.tar",
            web_archive="egp-web.oci.tar",
            web_api_base_url=WEB_API_URL,
            web_site_url=WEB_SITE_URL,
            expected_image_ids={
                "api": info["worker"]["config_digest"],
                "worker": info["worker"]["config_digest"],
                "web": info["web"]["config_digest"],
            },
        )


def test_t13_t14_web_url_label_parity_and_presence(tmp_path: Path) -> None:
    from scripts.release_manifest import ReleaseManifestError, generate_release_manifest

    bundle_dir = tmp_path / "bundle"
    _build_bundle(
        bundle_dir,
        web_api_url="https://api-a.example.com",
        web_site_url="https://app-a.example.com",
    )

    # T13: valid HTTPS URL A in archive rejected when generator receives valid HTTPS URL B
    with pytest.raises(ReleaseManifestError, match="com.egp.web.api_base_url"):
        generate_release_manifest(
            repo_root=REPO_ROOT,
            git_sha=VALID_SHA,
            bundle_dir=bundle_dir,
            api_archive="egp-api.oci.tar",
            worker_archive="egp-worker.oci.tar",
            web_archive="egp-web.oci.tar",
            web_api_base_url="https://api-b.example.com",
            web_site_url="https://app-a.example.com",
        )

    # T14: missing web URL labels rejected
    _build_oci_archive(
        bundle_dir / "egp-web.oci.tar",
        role="web",
        labels={"org.opencontainers.image.revision": VALID_SHA},
    )
    with pytest.raises(ReleaseManifestError, match="com.egp.web"):
        generate_release_manifest(
            repo_root=REPO_ROOT,
            git_sha=VALID_SHA,
            bundle_dir=bundle_dir,
            api_archive="egp-api.oci.tar",
            worker_archive="egp-worker.oci.tar",
            web_archive="egp-web.oci.tar",
            web_api_base_url=WEB_API_URL,
            web_site_url=WEB_SITE_URL,
        )


def test_t15_shared_adversarial_url_parity_between_python_and_dockerfile_node() -> None:
    from scripts.release_manifest import ReleaseManifestError, validate_public_web_url

    for bad_url in ADVERSARIAL_URLS:
        with pytest.raises(ReleaseManifestError):
            validate_public_web_url(bad_url, field_name="NEXT_PUBLIC_EGP_API_BASE_URL")
        node_result = _run_web_dockerfile_validator(
            release_sha=VALID_SHA,
            api_base_url=bad_url,
            site_url=WEB_SITE_URL,
        )
        assert node_result.returncode != 0, (
            f"Dockerfile Node validator unexpectedly accepted adversarial URL {bad_url!r}"
        )

    for good_url in VALID_PUBLIC_URLS:
        normalized = validate_public_web_url(
            good_url, field_name="NEXT_PUBLIC_EGP_API_BASE_URL"
        )
        assert normalized.startswith("https://")
        assert not normalized.endswith("/")
        node_result = _run_web_dockerfile_validator(
            release_sha=VALID_SHA,
            api_base_url=good_url,
            site_url=WEB_SITE_URL,
        )
        assert node_result.returncode == 0, (
            f"Dockerfile Node validator rejected valid URL {good_url!r}: {node_result.stderr}"
        )


def test_t16_rejects_missing_041_even_when_manifest_sha256_is_self_consistent(
    tmp_path: Path,
) -> None:
    from scripts.check_migration_manifest import render_manifest
    from scripts.release_manifest import (
        ReleaseManifestError,
        collect_migration_identity,
    )

    repo_copy = _clone_minimal_repo(tmp_path)
    migrations_dir = repo_copy / "packages/db/src/migrations"
    (migrations_dir / "041_capture_completion_receipts.sql").unlink()
    (migrations_dir / "manifest.sha256").write_text(
        render_manifest(migrations_dir), encoding="utf-8"
    )

    with pytest.raises(
        ReleaseManifestError, match="041_capture_completion_receipts.sql"
    ):
        collect_migration_identity(repo_copy)


def test_t17_validate_release_manifest_structure_invariants(tmp_path: Path) -> None:
    from scripts.release_manifest import (
        ReleaseManifestError,
        generate_release_manifest,
        validate_release_manifest_structure,
    )

    bundle_dir = tmp_path / "bundle"
    _build_bundle(bundle_dir)
    base = generate_release_manifest(
        repo_root=REPO_ROOT,
        git_sha=VALID_SHA,
        bundle_dir=bundle_dir,
        api_archive="egp-api.oci.tar",
        worker_archive="egp-worker.oci.tar",
        web_archive="egp-web.oci.tar",
        web_api_base_url=WEB_API_URL,
        web_site_url=WEB_SITE_URL,
    )

    def _mutate(fn: Any) -> dict[str, Any]:
        clone = copy.deepcopy(base)
        fn(clone)
        return clone

    mutations = [
        _mutate(lambda m: m.__setitem__("schema_version", True)),
        _mutate(lambda m: m.__setitem__("schema_version", 2)),
        _mutate(lambda m: m["roles"]["migrate"].__setitem__("image_key", "worker")),
        _mutate(
            lambda m: m["web_artifact"]["single_host_container"].__setitem__(
                "manifest_digest", "sha256:" + "0" * 64
            )
        ),
        _mutate(lambda m: m["capture_completion"].__setitem__("protocol_version", 2)),
        _mutate(
            lambda m: m["capture_completion"].__setitem__(
                "default_serving_enforced", False
            )
        ),
        _mutate(
            lambda m: m["capture_completion"].__setitem__(
                "serving_enforcement_env", "WRONG_ENV"
            )
        ),
        _mutate(
            lambda m: m["capture_completion"]["backout_contract"].__setitem__(
                "pre_041_app_rollback_compatible", True
            )
        ),
        _mutate(
            lambda m: m["web_artifact"].__setitem__("required_node_major_version", 20)
        ),
        _mutate(lambda m: m["web_artifact"].__setitem__("allow_loopback_urls", True)),
        _mutate(
            lambda m: m["images"]["worker"].__setitem__(
                "manifest_digest", m["images"]["api"]["manifest_digest"]
            )
        ),
        _mutate(
            lambda m: m["web_artifact"].__setitem__("uses_placeholder_domains", False)
        ),
        _mutate(lambda m: m["db_security_policy"].__setitem__("enforced", True)),
        _mutate(
            lambda m: m["images"]["api"].__setitem__(
                "archive_path", "/abs/egp-api.oci.tar"
            )
        ),
        _mutate(
            lambda m: m["images"]["api"].__setitem__(
                "media_type", "application/octet-stream"
            )
        ),
        _mutate(
            lambda m: m["web_artifact"]["build_args"].__setitem__(
                "NEXT_PUBLIC_EGP_API_BASE_URL", f"{WEB_API_URL}/"
            )
        ),
        _mutate(lambda m: m.__setitem__("git_sha", int("1" * 40))),
        _mutate(
            lambda m: m["migrations"].__setitem__("latest_migration", "../outside.sql")
        ),
        _mutate(
            lambda m: m["migrations"].__setitem__(
                "latest_migration", "001_initial_schema.sql"
            )
        ),
        _mutate(
            lambda m: m["migrations"]["required_entries"].__setitem__(
                "../bad.sql", "a" * 64
            )
        ),
        _mutate(
            lambda m: m["migrations"]["required_entries"].__setitem__(
                "040_exact_canary_failure_codes.sql", "not-a-digest"
            )
        ),
    ]
    for mutated in mutations:
        with pytest.raises(ReleaseManifestError):
            validate_release_manifest_structure(mutated)

    # L-R3-2: Consistent numeric-looking SHA converted to int fails explicitly on string check
    numeric_sha = "1" * 40
    num_bundle = tmp_path / "num-bundle"
    _build_bundle(num_bundle, git_sha=numeric_sha)
    num_manifest = generate_release_manifest(
        repo_root=REPO_ROOT,
        git_sha=numeric_sha,
        bundle_dir=num_bundle,
        api_archive="egp-api.oci.tar",
        worker_archive="egp-worker.oci.tar",
        web_archive="egp-web.oci.tar",
        web_api_base_url=WEB_API_URL,
        web_site_url=WEB_SITE_URL,
    )
    num_manifest["git_sha"] = int(numeric_sha)
    with pytest.raises(ReleaseManifestError, match="40-character lowercase string"):
        validate_release_manifest_structure(num_manifest)


def test_t18_rejects_tar_duplicates_symlinks_wrong_arch_and_multi_manifest(
    tmp_path: Path,
) -> None:
    from scripts.release_manifest import ReleaseManifestError, inspect_oci_archive

    bundle_dir = tmp_path / "bundle"
    bundle_dir.mkdir()

    dup = bundle_dir / "dup.oci.tar"
    _build_oci_archive(dup, role="api", duplicate_member=True)
    with pytest.raises(ReleaseManifestError, match="duplicate"):
        inspect_oci_archive(
            dup, bundle_dir=bundle_dir, expected_git_sha=VALID_SHA, image_key="api"
        )

    sym_inside = bundle_dir / "sym-inside.oci.tar"
    _build_oci_archive(sym_inside, role="api", include_symlink=True)
    with pytest.raises(ReleaseManifestError, match="regular"):
        inspect_oci_archive(
            sym_inside,
            bundle_dir=bundle_dir,
            expected_git_sha=VALID_SHA,
            image_key="api",
        )

    real_archive = bundle_dir / "real.oci.tar"
    _build_oci_archive(real_archive, role="api")
    sym_archive = bundle_dir / "link.oci.tar"
    sym_archive.symlink_to(real_archive)
    with pytest.raises(ReleaseManifestError, match="symlink"):
        inspect_oci_archive(
            sym_archive,
            bundle_dir=bundle_dir,
            expected_git_sha=VALID_SHA,
            image_key="api",
        )

    arm64 = bundle_dir / "arm64.oci.tar"
    _build_oci_archive(arm64, role="api", arch="arm64")
    with pytest.raises(ReleaseManifestError, match="linux/amd64"):
        inspect_oci_archive(
            arm64, bundle_dir=bundle_dir, expected_git_sha=VALID_SHA, image_key="api"
        )

    multi = bundle_dir / "multi.oci.tar"
    _build_oci_archive(multi, role="api", extra_runnable_manifest=True)
    with pytest.raises(ReleaseManifestError, match="exactly one"):
        inspect_oci_archive(
            multi, bundle_dir=bundle_dir, expected_git_sha=VALID_SHA, image_key="api"
        )

    # M1: Substituted valid compressed layer keeping original config_digest fails diff_id check
    sub_layer = bundle_dir / "sub-layer.oci.tar"
    _build_oci_archive(sub_layer, role="api", substitute_layer_keep_config=True)
    with pytest.raises(ReleaseManifestError, match="diff_id"):
        inspect_oci_archive(
            sub_layer,
            bundle_dir=bundle_dir,
            expected_git_sha=VALID_SHA,
            image_key="api",
        )

    # T1-L2: Compressed outer tar archive rejected (mode="r:")
    gz_outer = bundle_dir / "compressed.oci.tar.gz"
    _build_oci_archive(gz_outer, role="api", compress_outer_tar=True)
    with pytest.raises(ReleaseManifestError):
        inspect_oci_archive(
            gz_outer,
            bundle_dir=bundle_dir,
            expected_git_sha=VALID_SHA,
            image_key="api",
        )

    # H-R3-1: Multi-member gzip layer whose first member exceeds STREAM_CHUNK_BYTES (65,536 B)
    mm_part1 = b"a" * 65_537
    mm_part2 = b"b" * 128
    mm_uncompressed = mm_part1 + mm_part2
    mm_diff_id = f"sha256:{_sha256_bytes(mm_uncompressed)}"
    mm_compressed = gzip.compress(mm_part1, mtime=0) + gzip.compress(mm_part2, mtime=0)
    mm_layer_digest = f"sha256:{_sha256_bytes(mm_compressed)}"
    mm_config_bytes = json.dumps(
        {
            "architecture": "amd64",
            "os": "linux",
            "config": {
                "User": "10001:10001",
                "Env": [f"EGP_RELEASE_SHA={VALID_SHA}"],
                "Cmd": [
                    "uvicorn",
                    "egp_api.main:create_app",
                    "--factory",
                    "--host",
                    "0.0.0.0",
                    "--port",
                    "8000",
                ],
                "Labels": {"org.opencontainers.image.revision": VALID_SHA},
            },
            "rootfs": {"type": "layers", "diff_ids": [mm_diff_id]},
        },
        sort_keys=True,
    ).encode("utf-8")
    mm_config_digest = f"sha256:{_sha256_bytes(mm_config_bytes)}"
    mm_manifest_bytes = json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "config": {
                "mediaType": "application/vnd.oci.image.config.v1+json",
                "digest": mm_config_digest,
                "size": len(mm_config_bytes),
            },
            "layers": [
                {
                    "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
                    "digest": mm_layer_digest,
                    "size": len(mm_compressed),
                }
            ],
        },
        sort_keys=True,
    ).encode("utf-8")
    mm_manifest_digest = f"sha256:{_sha256_bytes(mm_manifest_bytes)}"
    mm_index_bytes = json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.index.v1+json",
            "manifests": [
                {
                    "mediaType": "application/vnd.oci.image.manifest.v1+json",
                    "digest": mm_manifest_digest,
                    "size": len(mm_manifest_bytes),
                    "platform": {"os": "linux", "architecture": "amd64"},
                }
            ],
        },
        sort_keys=True,
    ).encode("utf-8")
    mm_tar = bundle_dir / "multimember-gzip.oci.tar"
    with tarfile.open(mm_tar, mode="w") as tf:
        _add_tar_bytes(tf, "oci-layout", b'{"imageLayoutVersion":"1.0.0"}')
        _add_tar_bytes(tf, "index.json", mm_index_bytes)
        _add_tar_bytes(
            tf, f"blobs/sha256/{mm_layer_digest.split(':', 1)[1]}", mm_compressed
        )
        _add_tar_bytes(
            tf, f"blobs/sha256/{mm_config_digest.split(':', 1)[1]}", mm_config_bytes
        )
        _add_tar_bytes(
            tf, f"blobs/sha256/{mm_manifest_digest.split(':', 1)[1]}", mm_manifest_bytes
        )
    mm_meta = inspect_oci_archive(
        mm_tar, bundle_dir=bundle_dir, expected_git_sha=VALID_SHA, image_key="api"
    )
    assert mm_meta.layer_digests == (mm_layer_digest,)

    # H2 & H-R3-2: Unrelated executable commands, wrappers, and non-serving flags rejected
    bad_commands: list[tuple[str, list[str], list[str]]] = [
        ("api", [], ["echo", "uvicorn", "egp_api.main:create_app", "--factory"]),
        ("api", ["echo"], ["uvicorn", "egp_api.main:create_app", "--factory"]),
        (
            "api",
            [],
            [
                "uvicorn",
                "egp_api.main:create_app",
                "--factory",
                "--host",
                "0.0.0.0",
                "--port",
                "8000",
                "--help",
            ],
        ),
        (
            "api",
            [],
            [
                "uvicorn",
                "egp_api.main:create_app",
                "--factory",
                "--host",
                "0.0.0.0",
                "--port",
                "8000",
                "--version",
            ],
        ),
        ("worker", [], ["echo", "egp_worker.main"]),
        ("worker", [], ["python", "-m", "egp_worker.main", "--extra"]),
        ("web", [], ["node", "other.js", "server.js"]),
        ("web", [], ["server.js", "node"]),
        ("web", ["echo"], ["node", "server.js"]),
    ]
    for idx, (role_name, ep, cm) in enumerate(bad_commands):
        bad_cmd_tar = bundle_dir / f"bad-cmd-{idx}.oci.tar"
        _build_oci_archive(bad_cmd_tar, role=role_name, entrypoint=ep, cmd=cm)
        with pytest.raises(ReleaseManifestError):
            inspect_oci_archive(
                bad_cmd_tar,
                bundle_dir=bundle_dir,
                expected_git_sha=VALID_SHA,
                image_key=role_name,  # type: ignore[arg-type]
            )


def test_t20_c1_ast_symbol_verification_fails_when_symbols_removed(
    tmp_path: Path,
) -> None:
    from scripts.release_manifest import (
        ReleaseManifestError,
        collect_capture_completion_contract,
        collect_migration_identity,
    )

    repo_copy = _clone_minimal_repo(tmp_path)
    migrations = collect_migration_identity(repo_copy)

    # Remove --once flag registration while leaving an unrelated "--once" constant (L1)
    reconciler = (
        repo_copy / "apps/api/src/egp_api/executors/capture_completion_reconcile.py"
    )
    reconciler.write_text(
        'UNUSED = "--once"\n'
        "def run_capture_completion_reconcile_once(): pass\n"
        'def main(): _x = "--once"; return 0\n',
        encoding="utf-8",
    )
    with pytest.raises(ReleaseManifestError, match="--once"):
        collect_capture_completion_contract(repo_copy, migration_identity=migrations)

    # Remove execute_capture from coordinator while file still exists
    repo_copy2 = _clone_minimal_repo(tmp_path / "r2")
    coordinator = repo_copy2 / "packages/domain/src/egp_domain/capture_completion.py"
    coordinator.write_text(
        "class CaptureCompletionCoordinator:\n"
        "    def reconcile_pending_operations(self): pass\n",
        encoding="utf-8",
    )
    with pytest.raises(ReleaseManifestError, match="execute_capture"):
        collect_capture_completion_contract(repo_copy2, migration_identity=migrations)


def test_t21_dynamic_openapi_and_db_policy_digests(tmp_path: Path) -> None:
    from scripts.release_manifest import (
        collect_db_security_policy_identity,
        collect_openapi_identity,
    )

    repo_copy = _clone_minimal_repo(tmp_path)
    openapi_before = collect_openapi_identity(repo_copy)
    policy_before = collect_db_security_policy_identity(repo_copy)

    (repo_copy / "apps/web/src/lib/generated/api-types.ts").write_text(
        "// updated generated types\nexport type Updated = true;\n",
        encoding="utf-8",
    )
    openapi_json = json.loads(
        (repo_copy / "apps/web/src/lib/generated/openapi.json").read_text(
            encoding="utf-8"
        )
    )
    openapi_json["info"]["title"] = "Updated EGP API"
    (repo_copy / "apps/web/src/lib/generated/openapi.json").write_text(
        json.dumps(openapi_json), encoding="utf-8"
    )

    policy_path = repo_copy / "deploy/db-security-policy.json"
    policy_data = json.loads(policy_path.read_text(encoding="utf-8"))
    policy_data["policy_version"] = "v1"
    policy_data["status"] = "enforced"
    policy_data["enforced"] = True
    policy_data["grants"]["enforced"] = True
    policy_data["row_level_security"]["enforced"] = True
    policy_path.write_text(json.dumps(policy_data), encoding="utf-8")

    openapi_after = collect_openapi_identity(repo_copy)
    policy_after = collect_db_security_policy_identity(repo_copy)

    assert openapi_after["openapi_json_sha256"] != openapi_before["openapi_json_sha256"]
    assert openapi_after["api_types_ts_sha256"] != openapi_before["api_types_ts_sha256"]
    assert policy_after["sha256"] != policy_before["sha256"]
    assert policy_after["policy_version"] == "v1"
    assert policy_after["enforced"] is True


def test_t22_quarantine_validator_catches_reintroduced_publish_bypass() -> None:
    safe_publish = yaml.safe_load(
        (REPO_ROOT / ".github/workflows/publish-images.yml").read_text(encoding="utf-8")
    )
    assert_publish_workflow_quarantined(safe_publish)

    # PyYAML parses unquoted `on:` as boolean True
    reintroduced_push = yaml.safe_load(
        """
name: Publish
on:
  push:
    branches: [main]
  workflow_dispatch:
permissions:
  contents: read
jobs:
  quarantined:
    runs-on: ubuntu-latest
    steps:
      - run: exit 1
"""
    )
    assert True in reintroduced_push
    with pytest.raises(AssertionError, match="workflow_dispatch"):
        assert_publish_workflow_quarantined(reintroduced_push)

    reintroduced_write = copy.deepcopy(safe_publish)
    reintroduced_write["permissions"] = {"contents": "read", "packages": "write"}
    with pytest.raises(AssertionError, match="read-only"):
        assert_publish_workflow_quarantined(reintroduced_write)

    missing_fail_gate = copy.deepcopy(safe_publish)
    for job in missing_fail_gate["jobs"].values():
        for step in job["steps"]:
            if "run" in step:
                step["run"] = "echo ok"
    with pytest.raises(AssertionError, match="exit 1"):
        assert_publish_workflow_quarantined(missing_fail_gate)

    second_non_failing_job = copy.deepcopy(safe_publish)
    second_non_failing_job["jobs"]["sneaky"] = {
        "runs-on": "ubuntu-latest",
        "steps": [{"run": "echo sneaky"}],
    }
    with pytest.raises(AssertionError, match="exit 1"):
        assert_publish_workflow_quarantined(second_non_failing_job)

    elevated_job_perms = copy.deepcopy(safe_publish)
    elevated_job_perms["jobs"]["quarantined"]["permissions"] = {"id-token": "write"}
    with pytest.raises(AssertionError, match="permissions"):
        assert_publish_workflow_quarantined(elevated_job_perms)

    # M3: Conditional step, job continue-on-error, echo 'exit 1', conditional shell exit, job uses
    cond_step = copy.deepcopy(safe_publish)
    cond_step["jobs"]["quarantined"]["steps"][0]["if"] = "${{ false }}"
    with pytest.raises(AssertionError, match="conditional"):
        assert_publish_workflow_quarantined(cond_step)

    job_continue = copy.deepcopy(safe_publish)
    job_continue["jobs"]["quarantined"]["continue-on-error"] = True
    with pytest.raises(AssertionError, match="continue-on-error"):
        assert_publish_workflow_quarantined(job_continue)

    echo_exit = copy.deepcopy(safe_publish)
    echo_exit["jobs"]["quarantined"]["steps"][0]["run"] = "echo 'exit 1'"
    with pytest.raises(AssertionError, match="exit 1"):
        assert_publish_workflow_quarantined(echo_exit)

    cond_shell_exit = copy.deepcopy(safe_publish)
    cond_shell_exit["jobs"]["quarantined"]["steps"][0]["run"] = (
        "if false; then exit 1; fi"
    )
    with pytest.raises(AssertionError, match="exit 1"):
        assert_publish_workflow_quarantined(cond_shell_exit)

    reusable_job = copy.deepcopy(safe_publish)
    reusable_job["jobs"]["quarantined"] = {
        "uses": "org/repo/.github/workflows/publish.yml@main"
    }
    with pytest.raises(AssertionError, match="reusable"):
        assert_publish_workflow_quarantined(reusable_job)

    # M-R3-1: Shell continuation neutralizing exit 1 and job-level `if`
    continuation_bypass = copy.deepcopy(safe_publish)
    continuation_bypass["jobs"]["quarantined"]["steps"][0]["run"] = (
        "echo ok \\\nexit 1\n"
    )
    with pytest.raises(AssertionError, match="exit 1"):
        assert_publish_workflow_quarantined(continuation_bypass)

    job_if_bypass = copy.deepcopy(safe_publish)
    job_if_bypass["jobs"]["quarantined"]["if"] = "${{ false }}"
    with pytest.raises(AssertionError, match="conditional"):
        assert_publish_workflow_quarantined(job_if_bypass)


def test_t23_cli_module_invocation_from_repo_root(tmp_path: Path) -> None:
    bundle_dir = tmp_path / "bundle"
    info = _build_bundle(bundle_dir)
    out_file = tmp_path / "release-manifest.json"

    cmd = [
        sys.executable,
        "-m",
        "scripts.release_manifest",
        "generate",
        "--git-sha",
        VALID_SHA,
        "--bundle-dir",
        str(bundle_dir),
        "--api-archive",
        "egp-api.oci.tar",
        "--worker-archive",
        "egp-worker.oci.tar",
        "--web-archive",
        "egp-web.oci.tar",
        "--expected-api-image-id",
        info["api"]["config_digest"],
        "--expected-worker-image-id",
        info["worker"]["config_digest"],
        "--expected-web-image-id",
        info["web"]["config_digest"],
        "--web-api-base-url",
        WEB_API_URL,
        "--web-site-url",
        WEB_SITE_URL,
        "--output",
        str(out_file),
    ]
    first = subprocess.run(
        cmd, cwd=REPO_ROOT, text=True, capture_output=True, check=False
    )
    assert first.returncode == 0, first.stderr
    first_bytes = out_file.read_bytes()

    second = subprocess.run(
        cmd, cwd=REPO_ROOT, text=True, capture_output=True, check=False
    )
    assert second.returncode == 0, second.stderr
    assert out_file.read_bytes() == first_bytes

    bad_usage = subprocess.run(
        [sys.executable, "-m", "scripts.release_manifest"],
        cwd=REPO_ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert bad_usage.returncode == 2

    direct_script_help = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts/release_manifest.py"),
            "generate",
            "--help",
        ],
        cwd=tmp_path,
        text=True,
        capture_output=True,
        check=False,
    )
    assert direct_script_help.returncode == 0, direct_script_help.stderr


def test_t24_failed_cli_generate_preserves_existing_output_atomically(
    tmp_path: Path,
) -> None:
    bundle_dir = tmp_path / "bundle"
    _build_bundle(bundle_dir)
    out_file = tmp_path / "release-manifest.json"
    sentinel = '{"sentinel": "must-not-be-corrupted"}\n'
    out_file.write_text(sentinel, encoding="utf-8")

    failed = subprocess.run(
        [
            sys.executable,
            "-m",
            "scripts.release_manifest",
            "generate",
            "--git-sha",
            "localdev",
            "--bundle-dir",
            str(bundle_dir),
            "--api-archive",
            "egp-api.oci.tar",
            "--worker-archive",
            "egp-worker.oci.tar",
            "--web-archive",
            "egp-web.oci.tar",
            "--web-api-base-url",
            WEB_API_URL,
            "--web-site-url",
            WEB_SITE_URL,
            "--output",
            str(out_file),
        ],
        cwd=REPO_ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert failed.returncode == 1
    assert "release manifest error:" in failed.stderr
    assert "git_sha" in failed.stderr
    assert out_file.read_text(encoding="utf-8") == sentinel


# ---------------------------------------------------------------------------
# T7, T8, T19: apps/web/Dockerfile & scripts/smoke_web_image.sh
# ---------------------------------------------------------------------------


def test_t8_web_dockerfile_hardening_and_live_node_validator() -> None:
    dockerfile = (REPO_ROOT / "apps/web/Dockerfile").read_text(encoding="utf-8")
    build_stage = dockerfile.split(" AS build", maxsplit=1)[1].split(
        " AS runtime", maxsplit=1
    )[0]
    runtime_stage = dockerfile.split(" AS runtime", maxsplit=1)[1]

    assert "127.0.0.1" not in dockerfile
    assert "ARG EGP_RELEASE_SHA" in build_stage
    assert "ARG NEXT_PUBLIC_EGP_API_BASE_URL" in build_stage
    assert "ARG NEXT_PUBLIC_SITE_URL" in build_stage
    assert (
        'LABEL org.opencontainers.image.revision="${EGP_RELEASE_SHA}"' in runtime_stage
    )
    assert 'com.egp.web.api_base_url="${NEXT_PUBLIC_EGP_API_BASE_URL}"' in runtime_stage
    assert 'com.egp.web.site_url="${NEXT_PUBLIC_SITE_URL}"' in runtime_stage
    assert 'ENV EGP_RELEASE_SHA="${EGP_RELEASE_SHA}"' in runtime_stage
    assert "ENV NEXT_PUBLIC_" not in runtime_stage

    # Valid release
    ok_release = _run_web_dockerfile_validator(
        release_sha=VALID_SHA,
        api_base_url=PROD_API_URL,
        site_url=PROD_SITE_URL,
    )
    assert ok_release.returncode == 0, ok_release.stderr

    # Valid localdev with loopback HTTP
    ok_localdev = _run_web_dockerfile_validator(
        release_sha="localdev",
        api_base_url="http://127.0.0.1:8010",
        site_url="http://127.0.0.1:3002",
    )
    assert ok_localdev.returncode == 0, ok_localdev.stderr

    # Invalid SHA
    bad_sha = _run_web_dockerfile_validator(
        release_sha="not-a-sha",
        api_base_url=PROD_API_URL,
        site_url=PROD_SITE_URL,
    )
    assert bad_sha.returncode != 0
    assert (
        "release revision must be localdev or an exact 40-character lowercase Git SHA"
        in bad_sha.stderr
    )


def _fake_docker_for_web_smoke(
    tmp_path: Path,
    *,
    user: str = "nextjs",
    revision: str = VALID_SHA,
    api_label: str = WEB_API_URL,
    site_label: str = WEB_SITE_URL,
    env_lines: tuple[str, ...] = (f"EGP_RELEASE_SHA={VALID_SHA}", "PORT=3000"),
    entrypoint_json: str = "null",
    cmd_json: str = '["node","server.js"]',
    size_bytes: int = 250_000_000,
    port: int = 39999,
    container_running: str = "true",
    exec_exit_code: int = 0,
) -> tuple[dict[str, str], Path]:
    fake_bin = tmp_path / "fake-bin"
    log_file = tmp_path / "docker.log"
    data_dir = tmp_path / "fixture-data"
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "user").write_text(f"{user}\n", encoding="utf-8")
    (data_dir / "revision").write_text(f"{revision}\n", encoding="utf-8")
    (data_dir / "api_label").write_text(f"{api_label}\n", encoding="utf-8")
    (data_dir / "site_label").write_text(f"{site_label}\n", encoding="utf-8")
    (data_dir / "env_json").write_text(json.dumps(list(env_lines)), encoding="utf-8")
    (data_dir / "entrypoint").write_text(f"{entrypoint_json}\n", encoding="utf-8")
    (data_dir / "cmd").write_text(f"{cmd_json}\n", encoding="utf-8")
    (data_dir / "size").write_text(f"{size_bytes}\n", encoding="utf-8")

    _write_executable(
        fake_bin / "docker",
        f"""#!/bin/sh
printf '%s\\n' "$*" >> "{log_file}"
case "$1" in
  image)
    case "$*" in
      *"{{{{.Config.User}}}}"*) cat "{data_dir / "user"}" ;;
      *'org.opencontainers.image.revision'*) cat "{data_dir / "revision"}" ;;
      *'com.egp.web.api_base_url'*) cat "{data_dir / "api_label"}" ;;
      *'com.egp.web.site_url'*) cat "{data_dir / "site_label"}" ;;
      *'{{{{json .Config.Env}}}}'*) cat "{data_dir / "env_json"}" ;;
      *'{{{{json .Config.Entrypoint}}}}'*) cat "{data_dir / "entrypoint"}" ;;
      *'{{{{json .Config.Cmd}}}}'*) cat "{data_dir / "cmd"}" ;;
      *'{{{{.Size}}}}'*) cat "{data_dir / "size"}" ;;
      *) exit 1 ;;
    esac
    ;;
  run)
    printf 'fake-web-container-123\\n'
    ;;
  port)
    printf '127.0.0.1:{port}\\n'
    ;;
  inspect)
    printf '%s\\n' '{container_running}'
    ;;
  exec)
    exit {exec_exit_code}
    ;;
  logs)
    printf 'fake server logs\\n'
    ;;
  rm)
    exit 0
    ;;
  *)
    exit 0
    ;;
esac
""",
    )
    env = {
        **os.environ,
        "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
        "EGP_SMOKE_PYTHON_BIN": sys.executable,
        "EGP_EXPECTED_RELEASE_SHA": VALID_SHA,
        "EGP_EXPECTED_WEB_API_BASE_URL": WEB_API_URL,
        "EGP_EXPECTED_WEB_SITE_URL": WEB_SITE_URL,
    }
    return env, log_file


def test_t7_smoke_web_image_negative_contracts(tmp_path: Path) -> None:
    script = REPO_ROOT / "scripts/smoke_web_image.sh"
    assert script.is_file()
    assert script.stat().st_mode & 0o111

    # Bad arg count
    bad_args = subprocess.run(
        [str(script)], text=True, capture_output=True, check=False
    )
    assert bad_args.returncode == 2

    # localdev / malformed expected SHA
    env, _ = _fake_docker_for_web_smoke(tmp_path / "sha")
    env["EGP_EXPECTED_RELEASE_SHA"] = "localdev"
    res = subprocess.run(
        [str(script), "egp-web:ci"],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert res.returncode != 0

    # Root users (including 0:1001, root:nodejs, 00) must fail BEFORE docker run
    for idx, bad_user in enumerate(("root", "0:1001", "root:nodejs", "00")):
        env, log_file = _fake_docker_for_web_smoke(
            tmp_path / f"root-{idx}", user=bad_user
        )
        res = subprocess.run(
            [str(script), "egp-web:ci"],
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        assert res.returncode != 0
        assert "run " not in log_file.read_text(encoding="utf-8")

    # Label revision mismatch
    env, _ = _fake_docker_for_web_smoke(tmp_path / "rev", revision=ALT_SHA)
    res = subprocess.run(
        [str(script), "egp-web:ci"],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert res.returncode != 0

    # Duplicate EGP_RELEASE_SHA env & M2 embedded-newline pseudo-entry / multiline URL
    for idx, bad_env_lines in enumerate(
        (
            (f"EGP_RELEASE_SHA={VALID_SHA}", f"EGP_RELEASE_SHA={ALT_SHA}"),
            (f"OTHER=value\nEGP_RELEASE_SHA={VALID_SHA}", "PORT=3000"),
            (
                f"EGP_RELEASE_SHA={VALID_SHA}",
                f"NEXT_PUBLIC_EGP_API_BASE_URL={WEB_API_URL}\nINJECTED=1",
            ),
            (
                f"EGP_RELEASE_SHA={VALID_SHA}",
                "NEXT_PUBLIC_SITE_URL",
            ),
        )
    ):
        env, log_file = _fake_docker_for_web_smoke(
            tmp_path / f"badenv-{idx}", env_lines=bad_env_lines
        )
        res = subprocess.run(
            [str(script), "egp-web:ci"],
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        assert res.returncode != 0
        assert "run " not in log_file.read_text(encoding="utf-8")

    # Unsafe NEXT_PUBLIC_* in Config.Env (including IMDS link-local)
    for idx, unsafe_env_url in enumerate(
        ("http://127.0.0.1:8010", "https://169.254.169.254", "https://[::ffff:7f00:1]")
    ):
        env, _ = _fake_docker_for_web_smoke(
            tmp_path / f"loopenv-{idx}",
            env_lines=(
                f"EGP_RELEASE_SHA={VALID_SHA}",
                f"NEXT_PUBLIC_EGP_API_BASE_URL={unsafe_env_url}",
            ),
        )
        res = subprocess.run(
            [str(script), "egp-web:ci"],
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        assert res.returncode != 0

    # Adversarial API labels (parity with B7)
    for idx, bad_label in enumerate(
        (
            "https://localhost:8010",
            "https://[0:0:0:0:0:0:0:1]",
            "https://[::ffff:169.254.169.254]",
            "https://[fe90::1]",
            "https://localhost..",
            "https://api:8000",
            "https://api.example.com:0",
        )
    ):
        env, _ = _fake_docker_for_web_smoke(
            tmp_path / f"badlabel-{idx}", api_label=bad_label
        )
        res = subprocess.run(
            [str(script), "egp-web:ci"],
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        assert res.returncode != 0

    # Expected web URL mismatch
    env, _ = _fake_docker_for_web_smoke(tmp_path / "exp-api")
    env["EGP_EXPECTED_WEB_API_BASE_URL"] = "https://other-api.example.com"
    res = subprocess.run(
        [str(script), "egp-web:ci"],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert res.returncode != 0

    env, _ = _fake_docker_for_web_smoke(tmp_path / "exp-site")
    env["EGP_EXPECTED_WEB_SITE_URL"] = "https://other-app.example.com"
    res = subprocess.run(
        [str(script), "egp-web:ci"],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert res.returncode != 0

    # Non-node server.js Cmd or unrelated Entrypoint (H2)
    for idx, (bad_ep, bad_cmd) in enumerate(
        (
            ("null", '["/bin/sh"]'),
            ("null", '["node","other.js","server.js"]'),
            ('["echo"]', '["node","server.js"]'),
            ("null", '["server.js","node"]'),
        )
    ):
        env, _ = _fake_docker_for_web_smoke(
            tmp_path / f"badcmd-{idx}", entrypoint_json=bad_ep, cmd_json=bad_cmd
        )
        res = subprocess.run(
            [str(script), "egp-web:ci"],
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        assert res.returncode != 0

    # Oversize image
    env, _ = _fake_docker_for_web_smoke(tmp_path / "big", size_bytes=700_000_000)
    res = subprocess.run(
        [str(script), "egp-web:ci"],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert res.returncode != 0

    # Premature container exit must fail and clean up
    env, log_exit = _fake_docker_for_web_smoke(
        tmp_path / "exited", container_running="false"
    )
    res = subprocess.run(
        [str(script), "egp-web:ci"],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert res.returncode != 0
    assert "rm -f fake-web-container-123" in log_exit.read_text(encoding="utf-8")


def test_t19_smoke_web_image_happy_path_and_cleanup_on_timeout(tmp_path: Path) -> None:
    script = REPO_ROOT / "scripts/smoke_web_image.sh"

    class _OkHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, format: str, *args: object) -> None:
            return None

    server = HTTPServer(("127.0.0.1", 0), _OkHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        # Also verify numeric-prefix valid domain & case-normalized expected URL
        env, log_file = _fake_docker_for_web_smoke(
            tmp_path / "ok",
            api_label="HTTPS://01.API.EXAMPLE.COM/",
            site_label="https://0x1.example.com",
            port=port,
        )
        env["EGP_EXPECTED_WEB_API_BASE_URL"] = "https://01.api.example.com"
        env["EGP_EXPECTED_WEB_SITE_URL"] = "https://0x1.example.com/"
        res = subprocess.run(
            [str(script), "egp-web:ci"],
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        assert res.returncode == 0, res.stderr
        assert "web image smoke passed" in res.stdout
        docker_calls = log_file.read_text(encoding="utf-8")
        assert "--read-only" in docker_calls
        assert "rm -f fake-web-container-123" in docker_calls

        # Non-zero docker exec (UID 0 or wrong Node major) fails closed and cleans up
        for code in (1, 2):
            env_exec, log_exec = _fake_docker_for_web_smoke(
                tmp_path / f"exec-{code}", port=port, exec_exit_code=code
            )
            res_exec = subprocess.run(
                [str(script), "egp-web:ci"],
                env=env_exec,
                text=True,
                capture_output=True,
                check=False,
            )
            assert res_exec.returncode != 0
            assert "rm -f fake-web-container-123" in log_exec.read_text(
                encoding="utf-8"
            )
    finally:
        server.shutdown()
        server.server_close()

    # Timeout path (closed port) must still clean up container via trap
    env_timeout, log_timeout = _fake_docker_for_web_smoke(
        tmp_path / "timeout", port=port
    )
    env_timeout["EGP_WEB_SMOKE_TIMEOUT_SECONDS"] = "2"
    res_timeout = subprocess.run(
        [str(script), "egp-web:ci"],
        env=env_timeout,
        text=True,
        capture_output=True,
        check=False,
    )
    assert res_timeout.returncode != 0
    assert "rm -f fake-web-container-123" in log_timeout.read_text(encoding="utf-8")
