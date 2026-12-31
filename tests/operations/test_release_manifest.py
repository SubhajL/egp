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

from tests.operations.test_release_provenance import (
    assert_publish_workflow_gated_promotion_dag,
)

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
    "https://xn--mi7c.de",
    "https://xn--ab-r13a.de",
    "https://xn--ab-yu3n.de",
    "https://xn--a--b-9k5y.de",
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
    "https://xn----ab-9k5y.de",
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


def test_t22_gated_promotion_dag_validator_catches_reintroduced_publish_bypass() -> (
    None
):
    safe_publish = yaml.safe_load(
        (REPO_ROOT / ".github/workflows/publish-images.yml").read_text(encoding="utf-8")
    )
    assert_publish_workflow_gated_promotion_dag(safe_publish)

    # PyYAML parses unquoted `on:` as boolean True
    reintroduced_push = copy.deepcopy(safe_publish)
    triggers = reintroduced_push.get("on", reintroduced_push.get(True))
    assert isinstance(triggers, dict)
    triggers["push"] = {"branches": ["main"]}
    with pytest.raises(AssertionError, match="workflow_dispatch"):
        assert_publish_workflow_gated_promotion_dag(reintroduced_push)

    reintroduced_top_write = copy.deepcopy(safe_publish)
    reintroduced_top_write["permissions"] = {"contents": "read", "packages": "write"}
    with pytest.raises(AssertionError, match="read-only"):
        assert_publish_workflow_gated_promotion_dag(reintroduced_top_write)

    removed_needs = copy.deepcopy(safe_publish)
    removed_needs["jobs"]["promote-images"].pop("needs", None)
    with pytest.raises(AssertionError, match="verify-candidate"):
        assert_publish_workflow_gated_promotion_dag(removed_needs)

    missing_env = copy.deepcopy(safe_publish)
    missing_env["jobs"]["promote-images"].pop("environment", None)
    with pytest.raises(AssertionError, match="environment"):
        assert_publish_workflow_gated_promotion_dag(missing_env)

    raw_input_interp = copy.deepcopy(safe_publish)
    raw_input_interp["jobs"]["verify-candidate"]["steps"][-1]["run"] += (
        "\necho ${{ inputs.git_sha }}\n"
    )
    with pytest.raises(AssertionError, match="inputs"):
        assert_publish_workflow_gated_promotion_dag(raw_input_interp)

    bad_concurrency = copy.deepcopy(safe_publish)
    bad_concurrency["concurrency"] = {
        "group": "promote-${{ inputs.git_sha }}",
        "cancel-in-progress": False,
    }
    with pytest.raises(AssertionError, match="promotion_target"):
        assert_publish_workflow_gated_promotion_dag(bad_concurrency)

    reintroduced_build_push = copy.deepcopy(safe_publish)
    reintroduced_build_push["jobs"]["promote-images"]["steps"].append(
        {"name": "Sneaky", "uses": "docker/build-push-action@v6"}
    )
    with pytest.raises(AssertionError, match="docker/build-push-action"):
        assert_publish_workflow_gated_promotion_dag(reintroduced_build_push)

    reintroduced_latest = copy.deepcopy(safe_publish)
    reintroduced_latest["jobs"]["promote-images"]["steps"][-1]["run"] = (
        "echo ghcr.io/subhajl/egp-api:latest"
    )
    with pytest.raises(AssertionError, match=":latest"):
        assert_publish_workflow_gated_promotion_dag(reintroduced_latest)

    dropped_admin_gate = copy.deepcopy(safe_publish)
    for step in dropped_admin_gate["jobs"]["promote-images"]["steps"]:
        if isinstance(step.get("run"), str):
            step["run"] = step["run"].replace(
                "EGP_PRODUCTION_IMAGE_PROMOTION_ENABLED", "DISABLED_CHECK"
            )
        if isinstance(step.get("env"), dict):
            step["env"].pop("EGP_PRODUCTION_IMAGE_PROMOTION_ENABLED", None)
    with pytest.raises(AssertionError, match="EGP_PRODUCTION_IMAGE_PROMOTION_ENABLED"):
        assert_publish_workflow_gated_promotion_dag(dropped_admin_gate)

    # L2 / M4: Moving checkout ref, removed admin-gate shell check, and altered upload path rejected
    moving_checkout = copy.deepcopy(safe_publish)
    for step in moving_checkout["jobs"]["promote-images"]["steps"]:
        if step.get("uses") == "actions/checkout@v4":
            step["with"]["ref"] = "refs/heads/main"
    with pytest.raises(AssertionError, match="github.sha"):
        assert_publish_workflow_gated_promotion_dag(moving_checkout)

    bad_upload_path = copy.deepcopy(safe_publish)
    for step in bad_upload_path["jobs"]["promote-images"]["steps"]:
        if step.get("uses") == "actions/upload-artifact@v4":
            step["with"]["path"] = "/tmp/wrong.json"
    with pytest.raises(AssertionError, match="promotion-receipt.json"):
        assert_publish_workflow_gated_promotion_dag(bad_upload_path)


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


# ---------------------------------------------------------------------------
# PR-4C-2 T1-T10: verify, extract-bundle, receipt/authority, launch_gate_oracles
# ---------------------------------------------------------------------------


def _make_valid_promotion_receipt(
    manifest: dict[str, Any],
    *,
    manifest_sha256: str,
    promotion_target: str = "production",
    repository_prefix: str = "ghcr.io/subhajl/egp",
    production_acceptance_ref: str | None = "ACCEPT-4C-2-001",
    run_id: int = 888001,
    run_attempt: int = 1,
) -> dict[str, Any]:
    git_sha = manifest["git_sha"]
    images_out: dict[str, Any] = {}
    for key in ("api", "worker", "web"):
        img = manifest["images"][key]
        repo_name = f"{repository_prefix}-{key}"
        images_out[key] = {
            "repository": repo_name,
            "tag": f"sha-{git_sha}",
            "image_ref": f"{repo_name}@{img['manifest_digest']}",
            "manifest_digest": img["manifest_digest"],
            "config_digest": img["config_digest"],
            "media_type": img["media_type"],
            "archive_path": img["archive_path"],
            "archive_sha256": img["archive_sha256"],
            "layer_digests": list(img["layer_digests"]),
        }
    roles_out: dict[str, Any] = {}
    for role_name, role_spec in manifest["roles"].items():
        key = role_spec["image_key"]
        roles_out[role_name] = {
            "image_key": key,
            "image_ref": images_out[key]["image_ref"],
            "manifest_digest": images_out[key]["manifest_digest"],
            "config_digest": images_out[key]["config_digest"],
        }
    return {
        "schema_type": "egp_promotion_receipt",
        "schema_version": 1,
        "promotion_target": promotion_target,
        "git_sha": git_sha,
        "manifest_sha256": manifest_sha256,
        "candidate_bundle_name": manifest["candidate_bundle_name"],
        "registry": "ghcr.io",
        "repository_prefix": repository_prefix,
        "uses_placeholder_web_domains": manifest["web_artifact"][
            "uses_placeholder_domains"
        ],
        "production_acceptance_ref": (
            production_acceptance_ref if promotion_target == "production" else None
        ),
        "source_ci": {
            "repository": "SubhajL/egp",
            "workflow_name": "CI Pipeline",
            "workflow_path": ".github/workflows/ci.yml",
            "workflow_id": 12345,
            "event": "push",
            "head_branch": "main",
            "head_sha": git_sha,
            "run_id": 987654321,
            "run_attempt": 1,
            "required_jobs": [
                "Python Lint & Format",
                "Frontend Lint & Typecheck",
                "Database Migrations",
                "Python Tests",
                "Frontend Build",
                "Critical Playwright Smoke",
                "Build Docker Images",
            ],
            "artifact_id": 555666777,
            "artifact_name": f"release-candidates-{git_sha}",
            "artifact_size_bytes": 102400,
            "artifact_digest": None,
            "artifact_created_at": "2026-12-31T01:12:30Z",
        },
        "promotion_run": {
            "repository": "SubhajL/egp",
            "workflow_path": ".github/workflows/publish-images.yml",
            "ref": "refs/heads/main",
            "run_id": run_id,
            "run_attempt": run_attempt,
            "environment": (
                "production-image-promotion"
                if promotion_target == "production"
                else "rehearsal-image-promotion"
            ),
        },
        "images": images_out,
        "roles": roles_out,
        "capture_completion": {
            "completion_protocol_version": "c1-v1",
            "required_migration": manifest["capture_completion"]["required_migration"],
            "required_migration_sha256": manifest["capture_completion"][
                "required_migration_sha256"
            ],
            "migrations_manifest_sha256": manifest["migrations"]["manifest_sha256"],
            "latest_migration": manifest["migrations"]["latest_migration"],
        },
    }


def _make_valid_authority_bundle(
    receipt: dict[str, Any],
    *,
    receipt_bytes_sha256: str,
    dispatcher_head_sha: str = VALID_SHA,
    artifact_digest: str | None = None,
) -> dict[str, Any]:
    run_id = receipt["promotion_run"]["run_id"]
    run_attempt = receipt["promotion_run"]["run_attempt"]
    target = receipt["promotion_target"]
    git_sha = receipt["git_sha"]
    resolved_art_digest = artifact_digest or f"sha256:{'d' * 64}"
    return {
        "repository": "SubhajL/egp",
        "run": {
            "id": run_id,
            "run_attempt": run_attempt,
            "path": ".github/workflows/publish-images.yml",
            "event": "workflow_dispatch",
            "head_branch": "main",
            "head_sha": dispatcher_head_sha,
            "status": "completed",
            "conclusion": "success",
            "repository": {"full_name": "SubhajL/egp"},
        },
        "jobs": [
            {
                "id": 9001,
                "run_id": run_id,
                "run_attempt": run_attempt,
                "head_sha": dispatcher_head_sha,
                "name": "verify-candidate",
                "status": "completed",
                "conclusion": "success",
                "started_at": "2026-12-31T02:00:00Z",
                "completed_at": "2026-12-31T02:02:00Z",
            },
            {
                "id": 9002,
                "run_id": run_id,
                "run_attempt": run_attempt,
                "head_sha": dispatcher_head_sha,
                "name": "promote-images",
                "status": "completed",
                "conclusion": "success",
                "started_at": "2026-12-31T02:02:10Z",
                "completed_at": "2026-12-31T02:05:00Z",
            },
        ],
        "jobs_total_count": 2,
        "artifacts": [
            {
                "id": 777888,
                "name": f"promotion-receipt-{target}-{git_sha}",
                "size_in_bytes": 4096,
                "expired": False,
                "digest": resolved_art_digest,
                "created_at": "2026-12-31T02:04:30Z",
                "workflow_run": {
                    "id": run_id,
                    "head_branch": "main",
                    "head_sha": dispatcher_head_sha,
                },
            }
        ],
        "artifacts_total_count": 1,
        "receipt_sha256": receipt_bytes_sha256,
        "production_acceptance_ref": receipt["production_acceptance_ref"],
    }


def test_pr4c2_t1_t2_t3_verify_candidate_and_deployment_substitution_and_drift(
    tmp_path: Path,
) -> None:
    from scripts.release_manifest import (
        ReleaseManifestError,
        generate_release_manifest,
        verify_release_bundle,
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

    # T1: CLI verify --purpose candidate succeeds
    cli_ok = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(REPO_ROOT / "scripts/release_manifest.py"),
            "verify",
            "--purpose",
            "candidate",
            "--manifest",
            str(manifest_path),
            "--bundle-dir",
            str(bundle_dir),
            "--repo-root",
            str(repo),
            "--expected-git-sha",
            VALID_SHA,
        ],
        cwd=REPO_ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert cli_ok.returncode == 0, cli_ok.stderr

    # T1: Symlinked manifest rejected
    sym_manifest = tmp_path / "sym-manifest.json"
    sym_manifest.symlink_to(manifest_path)
    with pytest.raises(ReleaseManifestError, match="symlink"):
        verify_release_bundle(
            purpose="candidate",
            manifest_path=sym_manifest,
            bundle_dir=bundle_dir,
            repo_root=repo,
            expected_git_sha=VALID_SHA,
        )

    # T2 (B14): Internally consistent forged OpenAPI/migration/extra-key fails closed
    forged_openapi = copy.deepcopy(manifest)
    forged_openapi["openapi"]["openapi_json_sha256"] = "a" * 64
    forged_path = tmp_path / "forged-openapi.json"
    forged_path.write_text(json.dumps(forged_openapi, indent=2), encoding="utf-8")
    with pytest.raises(ReleaseManifestError):
        verify_release_bundle(
            purpose="candidate",
            manifest_path=forged_path,
            bundle_dir=bundle_dir,
            repo_root=repo,
        )

    extra_key = copy.deepcopy(manifest)
    extra_key["unexpected_key"] = True
    extra_path = tmp_path / "extra-key.json"
    extra_path.write_text(json.dumps(extra_key, indent=2), encoding="utf-8")
    with pytest.raises(ReleaseManifestError, match="unexpected"):
        verify_release_bundle(
            purpose="candidate",
            manifest_path=extra_path,
            bundle_dir=bundle_dir,
            repo_root=repo,
        )

    # M5: Extra nested key in images.web.build_input_labels fails closed
    extra_web_label = copy.deepcopy(manifest)
    extra_web_label["images"]["web"]["build_input_labels"]["extra"] = "nope"
    extra_web_label["web_artifact"]["single_host_container"]["build_input_labels"][
        "extra"
    ] = "nope"
    extra_web_path = tmp_path / "extra-web-label.json"
    extra_web_path.write_text(json.dumps(extra_web_label, indent=2), encoding="utf-8")
    with pytest.raises(ReleaseManifestError, match="unexpected"):
        verify_release_bundle(
            purpose="candidate",
            manifest_path=extra_web_path,
            bundle_dir=bundle_dir,
            repo_root=repo,
        )

    # M1: Non-canonical raw JSON bytes (minified) rejected under candidate verification
    minified_path = tmp_path / "minified-manifest.json"
    minified_path.write_text(
        json.dumps(manifest, separators=(",", ":")), encoding="utf-8"
    )
    with pytest.raises(ReleaseManifestError, match="canonical"):
        verify_release_bundle(
            purpose="candidate",
            manifest_path=minified_path,
            bundle_dir=bundle_dir,
            repo_root=repo,
        )

    # T3: Live checkout drift (modifying db-security-policy.json) fails closed
    policy_path = repo / "deploy/db-security-policy.json"
    policy_orig = policy_path.read_text(encoding="utf-8")
    policy_path.write_text(policy_orig + "\n", encoding="utf-8")
    with pytest.raises(ReleaseManifestError):
        verify_release_bundle(
            purpose="candidate",
            manifest_path=manifest_path,
            bundle_dir=bundle_dir,
            repo_root=repo,
        )
    policy_path.write_text(policy_orig, encoding="utf-8")


def test_pr4c2_t4_t5_t6_t9_receipt_authority_and_emit_compose_env(
    tmp_path: Path,
) -> None:
    from scripts.release_manifest import (
        ReleaseManifestError,
        generate_release_manifest,
        load_promotion_receipt_json,
        validate_promotion_receipt_structure,
        verify_promotion_authority,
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
    manifest_sha = _sha256_bytes(manifest_path.read_bytes())

    receipt = _make_valid_promotion_receipt(manifest, manifest_sha256=manifest_sha)
    receipt_path = tmp_path / "promotion-receipt.json"
    receipt_bytes = (json.dumps(receipt, indent=2, sort_keys=True) + "\n").encode(
        "utf-8"
    )
    receipt_path.write_bytes(receipt_bytes)
    receipt_sha = _sha256_bytes(receipt_bytes)

    # T4: Valid receipt passes; negative mutations fail closed
    loaded = load_promotion_receipt_json(
        receipt_path,
        manifest=manifest,
        manifest_sha256=manifest_sha,
        expected_promotion_target="production",
    )
    assert loaded["git_sha"] == VALID_SHA

    bad_latest = copy.deepcopy(receipt)
    bad_latest["images"]["api"]["tag"] = "latest"
    with pytest.raises(ReleaseManifestError):
        validate_promotion_receipt_structure(bad_latest)

    bad_extra = copy.deepcopy(receipt)
    bad_extra["extra"] = 1
    with pytest.raises(ReleaseManifestError):
        validate_promotion_receipt_structure(bad_extra)

    bad_rehearsal_prefix = copy.deepcopy(receipt)
    bad_rehearsal_prefix["promotion_target"] = "rehearsal"
    bad_rehearsal_prefix["production_acceptance_ref"] = None
    with pytest.raises(ReleaseManifestError):
        validate_promotion_receipt_structure(bad_rehearsal_prefix)

    # T5: Promotion authority positive & negative
    authority = _make_valid_authority_bundle(receipt, receipt_bytes_sha256=receipt_sha)
    auth_path = tmp_path / "promotion-authority.json"
    auth_path.write_text(json.dumps(authority, indent=2), encoding="utf-8")
    verified_auth = verify_promotion_authority(
        receipt, receipt_bytes_sha256=receipt_sha, authority_bundle=authority
    )
    assert verified_auth["promotion_run_id"] == receipt["promotion_run"]["run_id"]

    bad_auth_sha = copy.deepcopy(authority)
    bad_auth_sha["receipt_sha256"] = "0" * 64
    with pytest.raises(ReleaseManifestError):
        verify_promotion_authority(
            receipt, receipt_bytes_sha256=receipt_sha, authority_bundle=bad_auth_sha
        )

    bad_auth_branch = copy.deepcopy(authority)
    bad_auth_branch["run"]["head_branch"] = "feature"
    with pytest.raises(ReleaseManifestError):
        verify_promotion_authority(
            receipt, receipt_bytes_sha256=receipt_sha, authority_bundle=bad_auth_branch
        )

    # C1 / M3: Missing run.repository, missing artifact digest, conflicting dispatcher head_sha,
    # and cryptographic promotion artifact ZIP binding
    bad_auth_no_repo = copy.deepcopy(authority)
    bad_auth_no_repo["run"].pop("repository")
    with pytest.raises(ReleaseManifestError, match="repository"):
        verify_promotion_authority(
            receipt, receipt_bytes_sha256=receipt_sha, authority_bundle=bad_auth_no_repo
        )

    bad_auth_no_digest = copy.deepcopy(authority)
    bad_auth_no_digest["artifacts"][0].pop("digest")
    with pytest.raises(ReleaseManifestError, match="digest"):
        verify_promotion_authority(
            receipt,
            receipt_bytes_sha256=receipt_sha,
            authority_bundle=bad_auth_no_digest,
        )

    bad_auth_head = copy.deepcopy(authority)
    bad_auth_head["jobs"][0]["head_sha"] = ALT_SHA
    with pytest.raises(ReleaseManifestError, match="head_sha"):
        verify_promotion_authority(
            receipt, receipt_bytes_sha256=receipt_sha, authority_bundle=bad_auth_head
        )

    import zipfile

    promo_zip = tmp_path / "promotion-receipt-artifact.zip"
    with zipfile.ZipFile(promo_zip, "w") as zf:
        zf.writestr("promotion-receipt.json", receipt_bytes)
        zf.writestr("release-manifest.json", manifest_path.read_bytes())
    promo_zip_sha = _sha256_bytes(promo_zip.read_bytes())
    auth_with_zip = _make_valid_authority_bundle(
        receipt,
        receipt_bytes_sha256=receipt_sha,
        artifact_digest=f"sha256:{promo_zip_sha}",
    )
    verify_promotion_authority(
        receipt,
        receipt_bytes_sha256=receipt_sha,
        authority_bundle=auth_with_zip,
        promotion_artifact_zip_path=promo_zip,
        receipt_bytes=receipt_bytes,
        manifest_bytes=manifest_path.read_bytes(),
    )
    with pytest.raises(ReleaseManifestError, match="sha256"):
        verify_promotion_authority(
            receipt,
            receipt_bytes_sha256=receipt_sha,
            authority_bundle=authority,  # mismatched artifact digest vs real ZIP
            promotion_artifact_zip_path=promo_zip,
            receipt_bytes=receipt_bytes,
            manifest_bytes=manifest_path.read_bytes(),
        )

    # M-R2-02: Promotion artifact ZIP with NUL-suffixed filename, FIFO mode, or unsupported
    # compression fails closed even when ZIP sha256 matches authority digest
    nul_promo_zip = tmp_path / "promo-nul.zip"
    with zipfile.ZipFile(nul_promo_zip, "w") as zf:
        zf.writestr("promotion-receipt.jsonX.evil", receipt_bytes)
        zf.writestr("release-manifest.json", manifest_path.read_bytes())
    raw_nul_zip = nul_promo_zip.read_bytes().replace(
        b"promotion-receipt.jsonX.evil", b"promotion-receipt.json\x00.evil"
    )
    assert b"promotion-receipt.json\x00.evil" in raw_nul_zip
    nul_promo_zip.write_bytes(raw_nul_zip)
    auth_nul_zip = _make_valid_authority_bundle(
        receipt,
        receipt_bytes_sha256=receipt_sha,
        artifact_digest=f"sha256:{_sha256_bytes(nul_promo_zip.read_bytes())}",
    )
    with pytest.raises(ReleaseManifestError, match="unsafe entry"):
        verify_promotion_authority(
            receipt,
            receipt_bytes_sha256=receipt_sha,
            authority_bundle=auth_nul_zip,
            promotion_artifact_zip_path=nul_promo_zip,
            receipt_bytes=receipt_bytes,
            manifest_bytes=manifest_path.read_bytes(),
        )

    fifo_promo_zip = tmp_path / "promo-fifo.zip"
    with zipfile.ZipFile(fifo_promo_zip, "w") as zf:
        fifo_info = zipfile.ZipInfo("promotion-receipt.json")
        fifo_info.create_system = 3
        fifo_info.external_attr = (stat.S_IFIFO | 0o644) << 16
        zf.writestr(fifo_info, receipt_bytes)
        zf.writestr("release-manifest.json", manifest_path.read_bytes())
    auth_fifo_zip = _make_valid_authority_bundle(
        receipt,
        receipt_bytes_sha256=receipt_sha,
        artifact_digest=f"sha256:{_sha256_bytes(fifo_promo_zip.read_bytes())}",
    )
    with pytest.raises(ReleaseManifestError, match="unsafe entry"):
        verify_promotion_authority(
            receipt,
            receipt_bytes_sha256=receipt_sha,
            authority_bundle=auth_fifo_zip,
            promotion_artifact_zip_path=fifo_promo_zip,
            receipt_bytes=receipt_bytes,
            manifest_bytes=manifest_path.read_bytes(),
        )

    bzip2_promo_zip = tmp_path / "promo-bzip2.zip"
    with zipfile.ZipFile(bzip2_promo_zip, "w") as zf:
        zf.writestr(
            "promotion-receipt.json", receipt_bytes, compress_type=zipfile.ZIP_BZIP2
        )
        zf.writestr("release-manifest.json", manifest_path.read_bytes())
    auth_bzip2_zip = _make_valid_authority_bundle(
        receipt,
        receipt_bytes_sha256=receipt_sha,
        artifact_digest=f"sha256:{_sha256_bytes(bzip2_promo_zip.read_bytes())}",
    )
    with pytest.raises(ReleaseManifestError, match="unsafe entry"):
        verify_promotion_authority(
            receipt,
            receipt_bytes_sha256=receipt_sha,
            authority_bundle=auth_bzip2_zip,
            promotion_artifact_zip_path=bzip2_promo_zip,
            receipt_bytes=receipt_bytes,
            manifest_bytes=manifest_path.read_bytes(),
        )

    # T6: verify --purpose deployment --emit-compose-env emits non-EGP_ PROMOTED_* keys
    cli_env = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(REPO_ROOT / "scripts/release_manifest.py"),
            "verify",
            "--purpose",
            "deployment",
            "--manifest",
            str(manifest_path),
            "--promotion-receipt",
            str(receipt_path),
            "--promotion-authority",
            str(auth_path),
            "--repo-root",
            str(repo),
            "--expected-git-sha",
            VALID_SHA,
            "--emit-compose-env",
        ],
        cwd=REPO_ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert cli_env.returncode == 0, cli_env.stderr
    lines = [line for line in cli_env.stdout.splitlines() if line.strip()]
    parsed_env = dict(line.split("=", 1) for line in lines)
    assert set(parsed_env.keys()) == {
        "PROMOTED_GIT_SHA",
        "PROMOTED_API_IMAGE",
        "PROMOTED_WORKER_IMAGE",
        "PROMOTED_WEB_IMAGE",
    }
    assert parsed_env["PROMOTED_GIT_SHA"] == VALID_SHA
    assert not any(k.startswith("EGP_") for k in parsed_env)

    # T6: --emit-compose-env rejected under candidate purpose
    cli_bad_emit = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(REPO_ROOT / "scripts/release_manifest.py"),
            "verify",
            "--purpose",
            "candidate",
            "--manifest",
            str(manifest_path),
            "--bundle-dir",
            str(bundle_dir),
            "--repo-root",
            str(repo),
            "--emit-compose-env",
        ],
        cwd=REPO_ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert cli_bad_emit.returncode != 0

    # T9: production deployment fails closed when --promotion-authority omitted (even with local opt-in)
    cli_no_auth = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(REPO_ROOT / "scripts/release_manifest.py"),
            "verify",
            "--purpose",
            "deployment",
            "--manifest",
            str(manifest_path),
            "--promotion-receipt",
            str(receipt_path),
            "--repo-root",
            str(repo),
            "--promotion-target",
            "production",
            "--allow-unauthenticated-local-receipt",
        ],
        cwd=REPO_ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert cli_no_auth.returncode != 0


def test_pr4c2_t7_extract_candidate_bundle_zip_security(tmp_path: Path) -> None:
    import zipfile

    from scripts.release_manifest import (
        ReleaseManifestError,
        extract_candidate_bundle_zip,
    )

    # 1. Valid 4-file ZIP extracts to 0o700 dir
    good_zip = tmp_path / "good.zip"
    with zipfile.ZipFile(good_zip, "w") as zf:
        zf.writestr("egp-api.oci.tar", b"api")
        zf.writestr("egp-worker.oci.tar", b"worker")
        zf.writestr("egp-web.oci.tar", b"web")
        zf.writestr("release-manifest.json", b"{}")
    dest = tmp_path / "out-good"
    extract_candidate_bundle_zip(
        good_zip, dest, expected_zip_sha256=_sha256_bytes(good_zip.read_bytes())
    )
    assert stat.S_IMODE(dest.stat().st_mode) == 0o700
    assert (dest / "egp-api.oci.tar").read_bytes() == b"api"

    # 2. Traversal entry rejected
    slip_zip = tmp_path / "slip.zip"
    with zipfile.ZipFile(slip_zip, "w") as zf:
        zf.writestr("../evil.txt", b"x")
        zf.writestr("egp-api.oci.tar", b"api")
        zf.writestr("egp-worker.oci.tar", b"worker")
        zf.writestr("egp-web.oci.tar", b"web")
        zf.writestr("release-manifest.json", b"{}")
    with pytest.raises(ReleaseManifestError):
        extract_candidate_bundle_zip(slip_zip, tmp_path / "out-slip")

    # 3. Symlink entry rejected
    sym_zip = tmp_path / "sym.zip"
    with zipfile.ZipFile(sym_zip, "w") as zf:
        info = zipfile.ZipInfo("egp-api.oci.tar")
        info.create_system = 3
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(info, "/etc/passwd")
        zf.writestr("egp-worker.oci.tar", b"worker")
        zf.writestr("egp-web.oci.tar", b"web")
        zf.writestr("release-manifest.json", b"{}")
    with pytest.raises(ReleaseManifestError, match="symlink"):
        extract_candidate_bundle_zip(sym_zip, tmp_path / "out-sym")

    # 4. Missing or extra file rejected
    extra_zip = tmp_path / "extra.zip"
    with zipfile.ZipFile(extra_zip, "w") as zf:
        zf.writestr("egp-api.oci.tar", b"api")
        zf.writestr("egp-worker.oci.tar", b"worker")
        zf.writestr("egp-web.oci.tar", b"web")
        zf.writestr("release-manifest.json", b"{}")
        zf.writestr("bonus.txt", b"nope")
    with pytest.raises(ReleaseManifestError):
        extract_candidate_bundle_zip(extra_zip, tmp_path / "out-extra")

    # Tier 1 #7: Corrupt deflate stream cleans up partial file and raises ReleaseManifestError
    corrupt_zip = tmp_path / "corrupt.zip"
    with zipfile.ZipFile(corrupt_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("egp-api.oci.tar", b"api" * 100)
        zf.writestr("egp-worker.oci.tar", b"worker" * 100)
        zf.writestr("egp-web.oci.tar", b"web" * 100)
        zf.writestr("release-manifest.json", b"{}" * 50)
    raw_zip = bytearray(corrupt_zip.read_bytes())
    # Corrupt compressed payload bytes near start of first member data
    raw_zip[50:60] = b"\xff" * 10
    corrupt_zip.write_bytes(bytes(raw_zip))
    corrupt_dest = tmp_path / "out-corrupt"
    with pytest.raises(ReleaseManifestError):
        extract_candidate_bundle_zip(corrupt_zip, corrupt_dest)
    assert not corrupt_dest.exists() or list(corrupt_dest.iterdir()) == []

    # M-R2-03: 4-file candidate ZIP whose 2nd member has an unsupported compression method
    # raises ReleaseManifestError and leaves dest_dir empty
    unsupported_zip = tmp_path / "unsupported-compression.zip"
    with zipfile.ZipFile(unsupported_zip, "w") as zf:
        zf.writestr("egp-api.oci.tar", b"api", compress_type=zipfile.ZIP_STORED)
        zf.writestr("egp-worker.oci.tar", b"worker", compress_type=zipfile.ZIP_BZIP2)
        zf.writestr("egp-web.oci.tar", b"web", compress_type=zipfile.ZIP_STORED)
        zf.writestr("release-manifest.json", b"{}", compress_type=zipfile.ZIP_STORED)
    unsupported_dest = tmp_path / "out-unsupported"
    unsupported_dest.mkdir()
    with pytest.raises(ReleaseManifestError, match="unsupported compression"):
        extract_candidate_bundle_zip(unsupported_zip, unsupported_dest)
    assert list(unsupported_dest.iterdir()) == []


def test_pr4c2_t10_launch_gate_oracles_canonical_manifest_and_role_digest_binding(
    tmp_path: Path,
) -> None:
    from datetime import UTC, datetime

    from scripts.launch_gate_oracles import verify_release_and_topology
    from scripts.release_manifest import (
        generate_release_manifest,
        write_manifest_atomic,
    )

    repo = _clone_minimal_repo(tmp_path / "repo")
    bundle_dir = tmp_path / "bundle"
    info = _build_bundle(
        bundle_dir, web_api_url=PROD_API_URL, web_site_url=PROD_SITE_URL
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
    manifest_path = tmp_path / "release-manifest.json"
    write_manifest_atomic(manifest, manifest_path)

    now = datetime(2026, 12, 31, 2, 0, tzinfo=UTC)
    role_revisions = {
        role: {
            "oci_revision": VALID_SHA,
            "baked_release_sha": VALID_SHA,
            "image_id": manifest["roles"][role]["config_digest"],
            "container_image_id": manifest["roles"][role]["config_digest"],
        }
        for role in (
            "migrate",
            "api",
            "webhook-executor",
            "crawler-agent-inbox-executor",
            "discovery-executor",
        )
    }
    evidence_path = tmp_path / "runtime-evidence.json"
    evidence_path.write_text(
        json.dumps(
            {
                "collected_at": now.isoformat(),
                "source_release_sha": VALID_SHA,
                "role_revisions": role_revisions,
                "crawler_agent_protocol": "primary",
                "profile_execution_backend": "agent",
                "discovery_executor_replicas": 1,
            }
        ),
        encoding="utf-8",
    )

    # Canonical manifest + matching role config_digest PASSES
    res_ok = verify_release_and_topology(
        profile="full-agent-beta",
        expected_release_sha=VALID_SHA,
        runtime_evidence_path=evidence_path,
        release_manifest_path=manifest_path,
        now=now,
    )
    assert res_ok.status == "PASS", res_ok.detail

    # B17: Legacy {"release_sha": VALID_SHA} stub rejected (no fallback downgrade)
    legacy_stub = tmp_path / "legacy-stub.json"
    legacy_stub.write_text(json.dumps({"release_sha": VALID_SHA}), encoding="utf-8")
    res_legacy = verify_release_and_topology(
        profile="full-agent-beta",
        expected_release_sha=VALID_SHA,
        runtime_evidence_path=evidence_path,
        release_manifest_path=legacy_stub,
        now=now,
    )
    assert res_legacy.status == "FAIL"

    # B18: Same-SHA rebuilt image with different digest rejected against manifest
    rebuilt_roles = copy.deepcopy(role_revisions)
    rebuilt_roles["api"]["image_id"] = f"sha256:{'9' * 64}"
    rebuilt_roles["api"]["container_image_id"] = f"sha256:{'9' * 64}"
    rebuilt_evidence = tmp_path / "rebuilt-evidence.json"
    rebuilt_evidence.write_text(
        json.dumps(
            {
                "collected_at": now.isoformat(),
                "source_release_sha": VALID_SHA,
                "role_revisions": rebuilt_roles,
                "crawler_agent_protocol": "primary",
                "profile_execution_backend": "agent",
                "discovery_executor_replicas": 1,
            }
        ),
        encoding="utf-8",
    )
    res_rebuilt = verify_release_and_topology(
        profile="full-agent-beta",
        expected_release_sha=VALID_SHA,
        runtime_evidence_path=rebuilt_evidence,
        release_manifest_path=manifest_path,
        now=now,
    )
    assert res_rebuilt.status == "FAIL"
    assert "api" in res_rebuilt.detail
    assert info["api"]["config_digest"] != rebuilt_roles["api"]["image_id"]

    # M6: Malformed non-string (list) image_id returns structured FAIL (no TypeError crash)
    malformed_roles = copy.deepcopy(role_revisions)
    malformed_roles["api"]["image_id"] = ["unhashable"]  # type: ignore[assignment]
    malformed_evidence = tmp_path / "malformed-evidence.json"
    malformed_evidence.write_text(
        json.dumps(
            {
                "collected_at": now.isoformat(),
                "source_release_sha": VALID_SHA,
                "role_revisions": malformed_roles,
                "crawler_agent_protocol": "primary",
                "profile_execution_backend": "agent",
                "discovery_executor_replicas": 1,
            }
        ),
        encoding="utf-8",
    )
    res_malformed = verify_release_and_topology(
        profile="full-agent-beta",
        expected_release_sha=VALID_SHA,
        runtime_evidence_path=malformed_evidence,
        release_manifest_path=manifest_path,
        now=now,
    )
    assert res_malformed.status == "FAIL"
    assert "role_api_manifest_digest_mismatch" in res_malformed.detail


def test_pr4c2_m_r2_04_promoted_runbook_appendix_authority_and_sequence() -> None:
    runbook = (REPO_ROOT / "docs/operations/PUBLIC_MVP_TRACK_BC_RUNBOOK.md").read_text(
        encoding="utf-8"
    )
    appendix = runbook.split(
        "## Promoted Digest-Pinned Release Path (PR-4C-2)", maxsplit=1
    )[1]

    for required_snippet in (
        "jobs_total_count",
        "artifacts_total_count",
        "receipt_sha256",
        "production_acceptance_ref",
        "--promotion-artifact-zip",
        'docker pull "$PROMOTED_API_IMAGE"',
        'docker pull "$PROMOTED_WORKER_IMAGE"',
        './scripts/smoke_runtime_images.sh "$PROMOTED_API_IMAGE" "$PROMOTED_WORKER_IMAGE"',
        "stop discovery-executor &&",
        "up -d --no-deps api webhook-executor crawler-agent-inbox-executor",
        "egp-promoted-migrate-identity",
        "egp-promoted-discovery-identity",
        "ps --status running --services discovery-executor",
    ):
        assert required_snippet in appendix, (
            f"missing runbook appendix snippet: {required_snippet}"
        )
