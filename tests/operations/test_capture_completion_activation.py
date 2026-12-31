"""PR-4C-2 tests: C1 capture-completion capability, compatible backout (041+042), GC-C1 binding."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest

from scripts.check_migration_manifest import render_manifest
from tests.operations.test_release_manifest import (
    ALT_SHA,
    PROD_API_URL,
    PROD_SITE_URL,
    REPO_ROOT,
    VALID_SHA,
    _build_bundle,
    _clone_minimal_repo,
)


def _generate_manifest_for_repo(
    repo_root: Path,
    bundle_dir: Path,
    *,
    git_sha: str = VALID_SHA,
) -> dict[str, Any]:
    from scripts.release_manifest import generate_release_manifest

    _build_bundle(
        bundle_dir,
        git_sha=git_sha,
        web_api_url=PROD_API_URL,
        web_site_url=PROD_SITE_URL,
    )
    return generate_release_manifest(
        repo_root=repo_root,
        git_sha=git_sha,
        bundle_dir=bundle_dir,
        api_archive="egp-api.oci.tar",
        worker_archive="egp-worker.oci.tar",
        web_archive="egp-web.oci.tar",
        web_api_base_url=PROD_API_URL,
        web_site_url=PROD_SITE_URL,
    )


def _make_gc_c1_receipt(
    manifest: dict[str, Any],
    *,
    backout_mode: str = "admissions_off",
    compatible_release_sha: str | None = None,
    compatibility_evidence_ref: str | None = None,
) -> dict[str, Any]:
    return {
        "schema_type": "egp_gc_c1_activation_receipt",
        "schema_version": 1,
        "gate": "GC-C1",
        "target_deployment": "production-lightsail",
        "profile": "supervised-legacy",
        "release_sha": manifest["git_sha"],
        "migration_manifest_sha256": manifest["migrations"]["manifest_sha256"],
        "completion_protocol_version": "c1-v1",
        "activation_state": "activated",
        "activation_evidence_ref": "ops-ticket-gc-c1-001",
        "activated_at": "2026-12-31T01:00:00Z",
        "issued_at": "2026-12-31T01:05:00Z",
        "old_promoter_fence": {
            "verified": True,
            "unknown_writers": 0,
            "bypass_permitted": False,
            "inventoried_roles": [
                "api",
                "webhook-executor",
                "crawler-agent-inbox-executor",
                "discovery-executor",
                "native-crawler",
            ],
        },
        "backout": {
            "mode": backout_mode,
            "bypass_guard_permitted": False,
            "compatible_release_sha": compatible_release_sha,
            "compatibility_evidence_ref": compatibility_evidence_ref,
        },
        "signoffs": {
            "release_ops": {
                "decision": "approved",
                "approver": "ops-lead",
                "signed_at": "2026-12-31T01:01:00Z",
            },
            "primary_data": {
                "decision": "approved",
                "approver": "data-lead",
                "signed_at": "2026-12-31T01:02:00Z",
            },
            "security": {
                "decision": "approved",
                "approver": "sec-lead",
                "signed_at": "2026-12-31T01:03:00Z",
            },
        },
    }


# ---------------------------------------------------------------------------
# T20: C1 Capability Verification (041 + 042 + dynamic 043+)
# ---------------------------------------------------------------------------


def test_t20_capture_completion_capability_passes_live_and_dynamic_future_migrations(
    tmp_path: Path,
) -> None:
    from scripts.release_manifest import verify_capture_completion_capability

    # Live repo (includes 041_capture_completion_receipts.sql and 042_serialize_current_document_versions.sql)
    live_manifest = _generate_manifest_for_repo(REPO_ROOT, tmp_path / "live-bundle")
    cap = verify_capture_completion_capability(live_manifest, repo_root=REPO_ROOT)
    assert cap["completion_protocol_version"] == "c1-v1"
    assert cap["required_migration"] == "041_capture_completion_receipts.sql"
    assert cap["latest_migration"] == "043_operator_authority_and_pilot_admission.sql"
    assert (
        cap["migrations_manifest_sha256"]
        == live_manifest["migrations"]["manifest_sha256"]
    )

    # Dynamic future migration 044+
    repo_044 = _clone_minimal_repo(tmp_path / "repo-044")
    mig_dir = repo_044 / "packages/db/src/migrations"
    (mig_dir / "044_future_additive.sql").write_text("SELECT 1;\n", encoding="utf-8")
    (mig_dir / "manifest.sha256").write_text(render_manifest(mig_dir), encoding="utf-8")
    future_manifest = _generate_manifest_for_repo(repo_044, tmp_path / "bundle-044")
    cap_044 = verify_capture_completion_capability(future_manifest, repo_root=repo_044)
    assert cap_044["latest_migration"] == "044_future_additive.sql"


def test_t20_capture_completion_capability_fails_closed_on_tampering(
    tmp_path: Path,
) -> None:
    from scripts.release_manifest import (
        ReleaseManifestError,
        verify_capture_completion_capability,
    )

    repo = _clone_minimal_repo(tmp_path / "repo")
    manifest = _generate_manifest_for_repo(repo, tmp_path / "bundle")

    # 1. protocol_version != 1
    bad_proto = copy.deepcopy(manifest)
    bad_proto["capture_completion"]["protocol_version"] = 2
    with pytest.raises(ReleaseManifestError):
        verify_capture_completion_capability(bad_proto)

    # 2. default_serving_enforced=False
    bad_serving = copy.deepcopy(manifest)
    bad_serving["capture_completion"]["default_serving_enforced"] = False
    with pytest.raises(ReleaseManifestError):
        verify_capture_completion_capability(bad_serving)

    # 3. weakened backout_contract
    bad_backout = copy.deepcopy(manifest)
    bad_backout["capture_completion"]["backout_contract"][
        "pre_041_app_rollback_compatible"
    ] = True
    with pytest.raises(ReleaseManifestError):
        verify_capture_completion_capability(bad_backout)

    # 4. tampered 041 migration digest
    bad_041 = copy.deepcopy(manifest)
    bad_041["capture_completion"]["required_migration_sha256"] = "0" * 64
    with pytest.raises(ReleaseManifestError):
        verify_capture_completion_capability(bad_041)

    # 5. altered reconciler on disk (removes --once)
    reconciler = repo / "apps/api/src/egp_api/executors/capture_completion_reconcile.py"
    reconciler.write_text(
        "def run_capture_completion_reconcile_once(): pass\ndef main(): return 0\n",
        encoding="utf-8",
    )
    with pytest.raises(ReleaseManifestError):
        verify_capture_completion_capability(manifest, repo_root=repo)


# ---------------------------------------------------------------------------
# T21: Compatible Backout Verification (B15: 041-only rejected vs 042-applied DB)
# ---------------------------------------------------------------------------


def test_t21_compatible_backout_admissions_off_and_c1_compatible_release(
    tmp_path: Path,
) -> None:
    from scripts.release_manifest import (
        ReleaseManifestError,
        verify_compatible_backout,
    )

    repo_042 = _clone_minimal_repo(tmp_path / "repo-042")
    current_manifest = _generate_manifest_for_repo(
        repo_042, tmp_path / "cur-bundle", git_sha=VALID_SHA
    )
    prev_compatible_manifest = _generate_manifest_for_repo(
        repo_042, tmp_path / "prev-bundle", git_sha=ALT_SHA
    )

    # 1. admissions_off succeeds without backout manifest
    adm = verify_compatible_backout(current_manifest, backout_mode="admissions_off")
    assert adm["mode"] == "admissions_off"
    assert adm["compatible"] is True
    assert adm["compatible_release_sha"] is None

    # 2. admissions_off rejects contradictory backout manifest
    with pytest.raises(ReleaseManifestError):
        verify_compatible_backout(
            current_manifest,
            backout_mode="admissions_off",
            backout_manifest=prev_compatible_manifest,
        )

    # 3. c1_compatible_release succeeds when distinct SHA matches 042 migration ledger
    compat = verify_compatible_backout(
        current_manifest,
        backout_mode="c1_compatible_release",
        backout_manifest=prev_compatible_manifest,
    )
    assert compat["mode"] == "c1_compatible_release"
    assert compat["compatible"] is True
    assert compat["compatible_release_sha"] == ALT_SHA

    # 4. Self-rollback (same SHA) fails closed
    with pytest.raises(ReleaseManifestError, match="distinct"):
        verify_compatible_backout(
            current_manifest,
            backout_mode="c1_compatible_release",
            backout_manifest=copy.deepcopy(current_manifest),
        )

    # 5. B15: 041-only release FAILS CLOSED against 042+-applied DB!
    repo_041_only = _clone_minimal_repo(tmp_path / "repo-041-only")
    mig_dir_041 = repo_041_only / "packages/db/src/migrations"
    for extra in sorted(mig_dir_041.glob("*.sql")):
        if extra.name > "041_capture_completion_receipts.sql":
            extra.unlink()
    (mig_dir_041 / "manifest.sha256").write_text(
        render_manifest(mig_dir_041), encoding="utf-8"
    )
    manifest_041_only = _generate_manifest_for_repo(
        repo_041_only, tmp_path / "bundle-041-only", git_sha=ALT_SHA
    )
    assert (
        manifest_041_only["migrations"]["latest_migration"]
        == "041_capture_completion_receipts.sql"
    )
    with pytest.raises(ReleaseManifestError, match="migration"):
        verify_compatible_backout(
            current_manifest,
            backout_mode="c1_compatible_release",
            backout_manifest=manifest_041_only,
        )

    # 6. Pre-041 backout manifest fails closed
    pre_041 = copy.deepcopy(prev_compatible_manifest)
    pre_041["migrations"]["latest_migration"] = "040_exact_canary_failure_codes.sql"
    with pytest.raises(ReleaseManifestError):
        verify_compatible_backout(
            current_manifest,
            backout_mode="c1_compatible_release",
            backout_manifest=pre_041,
        )


# ---------------------------------------------------------------------------
# T22: GC-C1 Activation Receipt Cross-Binding (B16)
# ---------------------------------------------------------------------------


def test_t22_capture_completion_activation_binding_accepts_and_rejects_mismatches(
    tmp_path: Path,
) -> None:
    from scripts.release_manifest import (
        ReleaseManifestError,
        verify_capture_completion_activation_binding,
    )

    repo = _clone_minimal_repo(tmp_path / "repo")
    current_manifest = _generate_manifest_for_repo(
        repo, tmp_path / "cur-bundle", git_sha=VALID_SHA
    )
    backout_manifest = _generate_manifest_for_repo(
        repo, tmp_path / "backout-bundle", git_sha=ALT_SHA
    )

    # Happy path: admissions_off
    receipt_adm = _make_gc_c1_receipt(current_manifest, backout_mode="admissions_off")
    bound_adm = verify_capture_completion_activation_binding(
        current_manifest, gc_c1_receipt=receipt_adm, repo_root=repo
    )
    assert bound_adm["release_sha"] == VALID_SHA
    assert bound_adm["completion_protocol_version"] == "c1-v1"
    assert bound_adm["backout_mode"] == "admissions_off"

    # Happy path: c1_compatible_release
    receipt_compat = _make_gc_c1_receipt(
        current_manifest,
        backout_mode="c1_compatible_release",
        compatible_release_sha=ALT_SHA,
        compatibility_evidence_ref="compat-receipt-001",
    )
    bound_compat = verify_capture_completion_activation_binding(
        current_manifest,
        gc_c1_receipt=receipt_compat,
        repo_root=repo,
        backout_manifest=backout_manifest,
    )
    assert bound_compat["compatible_release_sha"] == ALT_SHA

    # Negative cases
    # H5: c1_compatible_release without backout_manifest fails closed
    with pytest.raises(ReleaseManifestError, match="backout_manifest"):
        verify_capture_completion_activation_binding(
            current_manifest,
            gc_c1_receipt=receipt_compat,
            backout_manifest=None,
        )

    # Admissions_off with contradictory backout_manifest fails closed
    with pytest.raises(ReleaseManifestError):
        verify_capture_completion_activation_binding(
            current_manifest,
            gc_c1_receipt=receipt_adm,
            backout_manifest=backout_manifest,
        )

    # H5 / L2: launch_gate_oracles.verify_gc_c1_receipt cross-binds release_manifest_path
    from datetime import UTC, datetime
    import json

    from scripts.launch_gate_oracles import verify_gc_c1_receipt
    from scripts.release_manifest import write_manifest_atomic

    manifest_file = tmp_path / "release-manifest.json"
    write_manifest_atomic(current_manifest, manifest_file)
    gc_c1_file = tmp_path / "gc-c1-receipt.json"
    gc_c1_file.write_text(json.dumps(receipt_adm, indent=2), encoding="utf-8")
    now = datetime(2026, 12, 31, 1, 10, tzinfo=UTC)

    res_pass = verify_gc_c1_receipt(
        receipt_path=gc_c1_file,
        profile="supervised-legacy",
        expected_release_sha=VALID_SHA,
        target_deployment="production-lightsail",
        verified_manifest_sha256=current_manifest["migrations"]["manifest_sha256"],
        release_manifest_path=manifest_file,
        now=now,
    )
    assert res_pass.status == "PASS", res_pass.detail

    # Divergent migration ledger in release_manifest fails closed in verify_gc_c1_receipt
    divergent_manifest = copy.deepcopy(current_manifest)
    divergent_manifest["migrations"]["manifest_sha256"] = "0" * 64
    divergent_file = tmp_path / "divergent-manifest.json"
    write_manifest_atomic(divergent_manifest, divergent_file)
    res_div = verify_gc_c1_receipt(
        receipt_path=gc_c1_file,
        profile="supervised-legacy",
        expected_release_sha=VALID_SHA,
        target_deployment="production-lightsail",
        verified_manifest_sha256=current_manifest["migrations"]["manifest_sha256"],
        release_manifest_path=divergent_file,
        now=now,
    )
    assert res_div.status == "FAIL"
    assert "release_manifest_migration_ledger_conflict" in res_div.detail

    negatives = [
        lambda r: r.update({"release_sha": ALT_SHA}),
        lambda r: r.update({"migration_manifest_sha256": "0" * 64}),
        lambda r: r.update({"completion_protocol_version": "c1-v99"}),
        lambda r: r.update({"activation_state": "pending"}),
        lambda r: r["old_promoter_fence"].update({"verified": False}),
        lambda r: r["old_promoter_fence"].update({"bypass_permitted": True}),
        lambda r: r["backout"].update({"bypass_guard_permitted": True}),
        lambda r: r["backout"].update({"compatible_release_sha": VALID_SHA}),
    ]
    for mutate in negatives:
        bad = copy.deepcopy(receipt_compat)
        mutate(bad)
        with pytest.raises(ReleaseManifestError):
            verify_capture_completion_activation_binding(
                current_manifest,
                gc_c1_receipt=bad,
                backout_manifest=backout_manifest,
            )
