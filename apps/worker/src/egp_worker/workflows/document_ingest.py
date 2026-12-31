"""Worker-side document ingestion helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import os
from pathlib import Path
import re

from egp_crawler_core.document_collection import (
    CapturedArtifact,
    DocumentCollectionResult,
    DocumentTargetOutcome,
    sanitize_failure_reason,
    sanitize_provenance_text,
)
from egp_worker.json_safety import make_json_safe
from egp_db.google_drive import (
    GoogleDriveClient,
    GoogleDriveOAuthConfig,
    normalize_google_drive_scopes,
)
from egp_domain.capture_completion import (
    CaptureCompletionCoordinator,
    CaptureExecutionResult,
)
from egp_domain.document_ingest import DocumentIngestService
from egp_db.onedrive import (
    OneDriveClient,
    OneDriveOAuthConfig,
    normalize_onedrive_scopes,
)
from egp_db.repositories.admin_repo import create_admin_repository
from egp_db.repositories.audit_repo import create_audit_repository
from egp_db.repositories.capture_completion_repo import (
    create_capture_completion_repository,
)
from egp_db.repositories.document_repo import (
    SqlDocumentRepository,
    StoreDocumentResult,
    create_artifact_store,
    create_document_repository,
)
from egp_db.repositories.project_repo import create_project_repository
from egp_db.storage_credentials import StorageCredentialCipher
from egp_db.tenant_storage_resolver import TenantArtifactStoreResolver


def _google_drive_config_from_env() -> GoogleDriveOAuthConfig | None:
    client_id = os.getenv("EGP_GOOGLE_DRIVE_CLIENT_ID", "").strip()
    client_secret = os.getenv("EGP_GOOGLE_DRIVE_CLIENT_SECRET", "").strip()
    redirect_uri = os.getenv("EGP_GOOGLE_DRIVE_REDIRECT_URI", "").strip()
    if not client_id or not client_secret or not redirect_uri:
        return None
    raw_scopes = os.getenv("EGP_GOOGLE_DRIVE_SCOPES", "").strip()
    scopes = tuple(scope.strip() for scope in raw_scopes.split(",") if scope.strip())
    return GoogleDriveOAuthConfig(
        client_id=client_id,
        client_secret=client_secret,
        redirect_uri=redirect_uri,
        scopes=normalize_google_drive_scopes(scopes),
    )


def _onedrive_config_from_env() -> OneDriveOAuthConfig | None:
    client_id = os.getenv("EGP_ONEDRIVE_CLIENT_ID", "").strip()
    client_secret = os.getenv("EGP_ONEDRIVE_CLIENT_SECRET", "").strip()
    redirect_uri = os.getenv("EGP_ONEDRIVE_REDIRECT_URI", "").strip()
    if not client_id or not client_secret or not redirect_uri:
        return None
    raw_scopes = os.getenv("EGP_ONEDRIVE_SCOPES", "").strip()
    scopes = tuple(scope.strip() for scope in raw_scopes.split(",") if scope.strip())
    return OneDriveOAuthConfig(
        client_id=client_id,
        client_secret=client_secret,
        redirect_uri=redirect_uri,
        scopes=normalize_onedrive_scopes(scopes),
    )


def _resolve_worker_document_repository(
    *,
    resolved_artifact_root: Path,
    resolved_database_url: str,
    artifact_storage_backend: str = "local",
    artifact_bucket: str | None = None,
    artifact_prefix: str = "",
    s3_client=None,
    supabase_url: str | None = None,
    supabase_service_role_key: str | None = None,
    supabase_client=None,
    storage_credentials_secret: str | None = None,
    google_drive_oauth_config: GoogleDriveOAuthConfig | None = None,
    google_drive_client=None,
    onedrive_oauth_config: OneDriveOAuthConfig | None = None,
    onedrive_client=None,
) -> SqlDocumentRepository:
    managed_artifact_store = create_artifact_store(
        storage_backend=artifact_storage_backend,
        artifact_root=resolved_artifact_root,
        s3_bucket=artifact_bucket,
        s3_prefix=artifact_prefix,
        s3_client=s3_client,
        supabase_url=supabase_url,
        supabase_service_role_key=supabase_service_role_key,
        supabase_client=supabase_client,
    )
    resolved_storage_credentials_secret = (
        storage_credentials_secret
        if storage_credentials_secret is not None
        else os.getenv("EGP_STORAGE_CREDENTIALS_SECRET", "").strip() or None
    )
    credential_cipher = (
        StorageCredentialCipher(resolved_storage_credentials_secret)
        if resolved_storage_credentials_secret is not None
        else None
    )
    admin_repository = create_admin_repository(database_url=resolved_database_url)
    tenant_artifact_store_resolver = TenantArtifactStoreResolver(
        admin_repository=admin_repository,
        managed_artifact_store=managed_artifact_store,
        credential_cipher=credential_cipher,
        google_drive_oauth_config=google_drive_oauth_config or _google_drive_config_from_env(),
        google_drive_client=google_drive_client or GoogleDriveClient(),
        onedrive_oauth_config=onedrive_oauth_config or _onedrive_config_from_env(),
        onedrive_client=onedrive_client or OneDriveClient(),
    )
    return create_document_repository(
        database_url=resolved_database_url,
        storage_backend=artifact_storage_backend,
        artifact_root=resolved_artifact_root,
        s3_bucket=artifact_bucket,
        s3_prefix=artifact_prefix,
        s3_client=s3_client,
        supabase_url=supabase_url,
        supabase_service_role_key=supabase_service_role_key,
        supabase_client=supabase_client,
        artifact_store_resolver=tenant_artifact_store_resolver,
    )


_FAILURE_TARGET_STATUSES = frozenset({"invalid", "unavailable", "timeout", "failed"})
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_FORMAT_RE = re.compile(r"^[a-z0-9_-]{1,24}$")
_ALLOWED_OBSERVED_PHASES = frozenset({"draft", "final", "unknown", "conflicting"})


def sanitize_verification_metadata(document: Mapping[str, object]) -> dict[str, object]:
    """Allowlist and normalize sha256, size_bytes, and format across snapshot projections."""
    metadata: dict[str, object] = {}
    raw_sha = document.get("sha256")
    if isinstance(raw_sha, str) and _SHA256_HEX_RE.fullmatch(raw_sha.strip().casefold()):
        metadata["sha256"] = raw_sha.strip().casefold()
    raw_size = document.get("size_bytes")
    if type(raw_size) is int and raw_size >= 0:
        metadata["size_bytes"] = raw_size
    raw_fmt = document.get("format")
    if isinstance(raw_fmt, str) and _SAFE_FORMAT_RE.fullmatch(raw_fmt.strip().casefold()):
        metadata["format"] = raw_fmt.strip().casefold()
    return metadata


def _sanitize_document_snapshot_entry(document: object) -> dict[str, object] | None:
    if isinstance(document, CapturedArtifact):
        document = document.to_dict()
    if not isinstance(document, Mapping):
        return None
    entry: dict[str, object] = {
        "file_name": sanitize_provenance_text(document.get("file_name"), maximum=256),
        "source_label": sanitize_provenance_text(document.get("source_label"), maximum=256),
        "source_status_text": sanitize_provenance_text(
            document.get("source_status_text"), maximum=256
        ),
        "source_page_text": sanitize_provenance_text(
            document.get("source_page_text"), maximum=4096
        ),
        "project_state": (
            sanitize_provenance_text(document["project_state"], maximum=64)
            if document.get("project_state") is not None
            else None
        ),
    }
    entry.update(sanitize_verification_metadata(document))
    for prov_key, max_len in (
        ("parent_section_label", 256),
        ("source_target_key", 128),
        ("original_file_name", 256),
    ):
        if prov_key in document and document.get(prov_key) is not None:
            entry[prov_key] = sanitize_provenance_text(document.get(prov_key), maximum=max_len)
    if "observed_phase_context" in document and document.get("observed_phase_context") is not None:
        raw_phase = sanitize_provenance_text(
            document.get("observed_phase_context"), maximum=32
        ).casefold()
        entry["observed_phase_context"] = (
            raw_phase if raw_phase in _ALLOWED_OBSERVED_PHASES else "unknown"
        )
    if "acquisition_outcome" in document and document.get("acquisition_outcome") is not None:
        entry["acquisition_outcome"] = sanitize_provenance_text(
            document.get("acquisition_outcome"), maximum=32
        )
    return entry


def _sanitize_artifact_evidence(raw_evidence: object) -> object:
    if not isinstance(raw_evidence, Mapping):
        return raw_evidence
    cleaned: dict[str, object] = {}
    for key, value in raw_evidence.items():
        if key in {"completeness_reasons", "unknown_reasons", "conflict_reasons"}:
            if isinstance(value, Sequence) and not isinstance(value, str | bytes):
                reasons = [
                    safe for item in value if (safe := sanitize_failure_reason(item, maximum=256))
                ]
                cleaned[key] = list(dict.fromkeys(reasons))
            else:
                cleaned[key] = []
        elif key in {"artifact_bucket", "collection_status"}:
            cleaned[key] = (
                sanitize_provenance_text(value, maximum=64) if value is not None else None
            )
        elif isinstance(value, str):
            cleaned[key] = sanitize_provenance_text(value, maximum=256)
        else:
            cleaned[key] = value
    return cleaned


def _sanitize_target_summaries(raw_targets: object) -> list[dict[str, object]]:
    if not isinstance(raw_targets, Sequence) or isinstance(raw_targets, str | bytes):
        return []
    sanitized: list[dict[str, object]] = []
    for entry in raw_targets:
        if not isinstance(entry, Mapping):
            continue
        item: dict[str, object] = {}
        for key, max_len in (
            ("obligation_key", 128),
            ("target_key", 128),
            ("status", 32),
            ("reason", 256),
        ):
            if key in entry:
                value = entry.get(key)
                if value is None:
                    item[key] = None
                elif key == "reason":
                    item[key] = sanitize_failure_reason(value, maximum=max_len)
                else:
                    item[key] = sanitize_provenance_text(value, maximum=max_len)
        if "required" in entry:
            item["required"] = bool(entry.get("required"))
        if "artifact_index" in entry:
            art_idx = entry.get("artifact_index")
            item["artifact_index"] = art_idx if type(art_idx) is int and art_idx >= 0 else None
        sanitized.append(item)
    return sanitized


def sanitize_task_payload(payload: Mapping[str, object]) -> dict[str, object]:
    """Return a JSON-safe, secret-redacted task/snapshot payload shared by discover and close_check."""
    safe_payload = make_json_safe(payload)
    if not isinstance(safe_payload, dict):
        return {"value": safe_payload}

    raw_docs = payload.get("downloaded_documents")
    if isinstance(raw_docs, Sequence) and not isinstance(raw_docs, str | bytes) and raw_docs:
        safe_payload["downloaded_documents"] = [
            sanitized
            for item in raw_docs
            if (sanitized := _sanitize_document_snapshot_entry(item)) is not None
        ]

    for err_key in ("document_collection_error", "document_collection_reason"):
        if err_key in safe_payload and safe_payload.get(err_key) is not None:
            safe_payload[err_key] = sanitize_failure_reason(safe_payload.get(err_key), maximum=256)
    if "document_collection_targets" in safe_payload:
        safe_payload["document_collection_targets"] = _sanitize_target_summaries(
            safe_payload.get("document_collection_targets")
        )
    if "artifact_evidence" in safe_payload:
        safe_payload["artifact_evidence"] = _sanitize_artifact_evidence(
            safe_payload.get("artifact_evidence")
        )

    raw_snapshot = safe_payload.get("raw_snapshot")
    if isinstance(raw_snapshot, dict):
        cleaned_snapshot = dict(raw_snapshot)
        snap_docs = cleaned_snapshot.get("downloaded_documents")
        if isinstance(snap_docs, Sequence) and not isinstance(snap_docs, str | bytes) and snap_docs:
            cleaned_snapshot["downloaded_documents"] = [
                sanitized
                for item in snap_docs
                if (sanitized := _sanitize_document_snapshot_entry(item)) is not None
            ]
        for err_key in ("document_collection_error", "document_collection_reason"):
            if err_key in cleaned_snapshot and cleaned_snapshot.get(err_key) is not None:
                cleaned_snapshot[err_key] = sanitize_failure_reason(
                    cleaned_snapshot.get(err_key), maximum=256
                )
        if "document_collection_targets" in cleaned_snapshot:
            cleaned_snapshot["document_collection_targets"] = _sanitize_target_summaries(
                cleaned_snapshot.get("document_collection_targets")
            )
        if "artifact_evidence" in cleaned_snapshot:
            cleaned_snapshot["artifact_evidence"] = _sanitize_artifact_evidence(
                cleaned_snapshot.get("artifact_evidence")
            )
        safe_payload["raw_snapshot"] = cleaned_snapshot
    return safe_payload


def _allocate_unique_key(proposed: str, seen_keys: set[str], *, maximum: int = 128) -> str:
    base = sanitize_provenance_text(proposed, maximum=maximum) or "replay:target"
    candidate = base
    suffix = 1
    while candidate in seen_keys:
        tail = f":{suffix}"
        candidate = f"{base[: maximum - len(tail)]}{tail}"
        suffix += 1
    seen_keys.add(candidate)
    return candidate


def _extract_envelope_collection_metadata(
    payload: Mapping[str, object],
) -> tuple[str, str | None, list[object]]:
    raw_snapshot = payload.get("raw_snapshot")
    snapshot_map = raw_snapshot if isinstance(raw_snapshot, Mapping) else {}
    top_status = str(payload.get("document_collection_status") or "").strip().lower()
    snap_status = str(snapshot_map.get("document_collection_status") or "").strip().lower()
    if top_status in {"failed", "timeout"}:
        resolved_status = top_status
    elif snap_status in {"failed", "timeout"}:
        resolved_status = snap_status
    else:
        resolved_status = top_status or snap_status
    resolved_reason = (
        str(payload.get("document_collection_reason") or "").strip()
        or str(snapshot_map.get("document_collection_reason") or "").strip()
        or None
    )
    target_sources: list[object] = []
    top_targets = payload.get("document_collection_targets")
    if isinstance(top_targets, Sequence) and not isinstance(top_targets, str | bytes):
        target_sources.extend(top_targets)
    snap_targets = snapshot_map.get("document_collection_targets")
    if isinstance(snap_targets, Sequence) and not isinstance(snap_targets, str | bytes):
        target_sources.extend(snap_targets)
    return resolved_status, resolved_reason, target_sources


def _outcome_signature(outcome: DocumentTargetOutcome) -> tuple[object, ...]:
    return (
        outcome.obligation_key,
        outcome.resolved_target_key,
        outcome.status,
        outcome.required,
        outcome.artifact_index,
        (sanitize_failure_reason(outcome.reason, maximum=256) or None) if outcome.reason else None,
    )


def _normalize_raw_target_entry(
    entry: object,
    *,
    idx: int,
    artifact_count: int,
    index_remap: Mapping[int, int] | None = None,
) -> tuple[str, str, str, bool, str | None, int | None]:
    if not isinstance(entry, Mapping):
        key = f"replay:invalid_target:{idx}"
        return key, key, "invalid", True, "invalid_target_outcome", None
    status = str(entry.get("status") or "").strip().lower()
    if status not in {
        "valid",
        "absent",
        "invalid",
        "unavailable",
        "timeout",
        "failed",
    }:
        status = "failed"
    required = bool(entry.get("required", True))
    raw_reason = (
        sanitize_failure_reason(entry.get("reason"), maximum=256)
        if entry.get("reason") is not None
        else ""
    )
    if status == "absent" and required:
        status = "failed"
        raw_reason = raw_reason or "invalid_absent_required_outcome"
    proposed_key = (
        sanitize_provenance_text(entry.get("obligation_key"), maximum=128) or f"replay:target:{idx}"
    )
    target_key = sanitize_provenance_text(entry.get("target_key"), maximum=128) or proposed_key
    artifact_index: int | None = None
    if status == "valid":
        raw_art_idx = entry.get("artifact_index")
        if type(raw_art_idx) is int and raw_art_idx >= 0:
            mapped_idx = index_remap.get(raw_art_idx) if index_remap is not None else raw_art_idx
            if mapped_idx is not None and 0 <= mapped_idx < artifact_count:
                artifact_index = mapped_idx
            else:
                status = "invalid"
                raw_reason = raw_reason or "invalid_artifact_index"
                artifact_index = None
        else:
            status = "invalid"
            raw_reason = raw_reason or "invalid_artifact_index"
            artifact_index = None
    return proposed_key, target_key, status, required, (raw_reason or None), artifact_index


def _is_same_or_disambiguated_key(existing_key: str, proposed_key: str) -> bool:
    if existing_key == proposed_key:
        return True
    if (
        existing_key.startswith(f"{proposed_key}:")
        and existing_key[len(proposed_key) + 1 :].isdigit()
    ):
        return True
    if len(existing_key) == 128 and ":" in existing_key:
        prefix, suffix = existing_key.rsplit(":", 1)
        if suffix.isdigit() and proposed_key.startswith(prefix):
            return True
    return False


def _parse_replay_target_outcomes(
    raw_targets: Sequence[object],
    *,
    artifact_count: int,
    seen_keys: set[str],
    existing_signatures: set[tuple[object, ...]],
    existing_outcomes: Sequence[DocumentTargetOutcome] = (),
    index_remap: Mapping[int, int] | None = None,
) -> list[DocumentTargetOutcome]:
    existing_payload_records: list[tuple[str, str, str, bool, int | None, str | None]] = [
        (
            outcome.obligation_key,
            outcome.resolved_target_key,
            outcome.status,
            outcome.required,
            outcome.artifact_index,
            (sanitize_failure_reason(outcome.reason, maximum=256) or None)
            if outcome.reason
            else None,
        )
        for outcome in existing_outcomes
    ]
    normalized_entries: list[tuple[str, str, str, bool, str | None, int | None]] = [
        _normalize_raw_target_entry(
            entry,
            idx=idx,
            artifact_count=artifact_count,
            index_remap=index_remap,
        )
        for idx, entry in enumerate(raw_targets)
    ]
    # Sort deterministically before allocating disambiguation suffixes (:1, :2, ...) so
    # competing bindings sharing the same proposed obligation_key produce identical
    # canonical manifests regardless of envelope ordering.
    normalized_entries.sort(
        key=lambda item: (
            item[0],
            item[1],
            item[2],
            0 if item[3] else 1,
            item[5] if item[5] is not None else -1,
            item[4] or "",
        )
    )
    existing_exact_keys: set[str] = {outcome.obligation_key for outcome in existing_outcomes}
    parsed: list[DocumentTargetOutcome] = []
    for proposed_key, target_key, status, required, reason, artifact_index in normalized_entries:
        candidate_sig = (
            proposed_key,
            target_key,
            status,
            required,
            artifact_index,
            reason,
        )
        # Only collapse a numeric-suffix sibling (e.g. k:1) when proposed_key itself already
        # collided in existing_outcomes; an explicit sibling k:1 without k stays distinct.
        already_disambiguated = proposed_key in existing_exact_keys and any(
            _is_same_or_disambiguated_key(ex_key, proposed_key)
            and (ex_target, ex_status, ex_req, ex_idx, ex_reason)
            == (target_key, status, required, artifact_index, reason)
            for ex_key, ex_target, ex_status, ex_req, ex_idx, ex_reason in existing_payload_records
        )
        if candidate_sig in existing_signatures or already_disambiguated:
            continue
        existing_signatures.add(candidate_sig)
        key = _allocate_unique_key(proposed_key, seen_keys)
        outcome = DocumentTargetOutcome(
            obligation_key=key,
            target_key=target_key,
            status=status,
            required=required,
            reason=reason,
            artifact_index=artifact_index,
        )
        existing_signatures.add(_outcome_signature(outcome))
        existing_exact_keys.add(key)
        existing_payload_records.append((key, target_key, status, required, artifact_index, reason))
        parsed.append(outcome)
    return parsed


def _synthesize_uncovered_outcomes(
    items: Sequence[CapturedArtifact | Mapping[str, object]],
    *,
    outcomes: list[DocumentTargetOutcome],
    seen_keys: set[str],
) -> bool:
    covered_indices = {
        outcome.artifact_index
        for outcome in outcomes
        if outcome.status == "valid" and outcome.artifact_index is not None
    }
    added = False
    for idx, item in enumerate(items):
        if idx in covered_indices:
            continue
        item_key = _allocate_unique_key(f"replay:item:{idx}", seen_keys)
        if isinstance(item, CapturedArtifact):
            raw_target = item.source_target_key or item.parent_section_label or item.source_label
        else:
            raw_target = (
                item.get("source_target_key")
                or item.get("parent_section_label")
                or item.get("source_label")
            )
        outcomes.append(
            DocumentTargetOutcome(
                obligation_key=item_key,
                target_key=sanitize_provenance_text(raw_target, maximum=128) or item_key,
                status="valid",
                required=True,
                artifact_index=idx,
            )
        )
        added = True
    return added


def reconstruct_collection_for_ingest(
    payload: Mapping[str, object],
) -> DocumentCollectionResult | list[dict[str, object]]:
    """Reconstruct typed failure/target/metadata-only boundaries for workflow replays."""
    raw_downloaded = payload.get("downloaded_documents")
    raw_status, raw_reason, raw_targets = _extract_envelope_collection_metadata(payload)

    if isinstance(raw_downloaded, DocumentCollectionResult):
        existing_outcomes = list(raw_downloaded.target_outcomes)
        seen_keys = {outcome.obligation_key for outcome in existing_outcomes}
        existing_signatures = {_outcome_signature(outcome) for outcome in existing_outcomes}
        extra_outcomes = _parse_replay_target_outcomes(
            raw_targets,
            artifact_count=len(raw_downloaded.artifacts),
            seen_keys=seen_keys,
            existing_signatures=existing_signatures,
            existing_outcomes=existing_outcomes,
        )
        existing_covered_indices = {
            outcome.artifact_index
            for outcome in existing_outcomes
            if outcome.status == "valid" and outcome.artifact_index is not None
        }
        relevant_extras: list[DocumentTargetOutcome] = []
        for outcome in extra_outcomes:
            if outcome.required and outcome.status in _FAILURE_TARGET_STATUSES:
                relevant_extras.append(outcome)
            elif outcome.status == "valid" and outcome.artifact_index is not None:
                relevant_extras.append(outcome)
                existing_covered_indices.add(outcome.artifact_index)

        needs_status_failure = raw_status in {
            "failed",
            "timeout",
        } and raw_downloaded.status not in {
            "failed",
            "timeout",
        }
        has_partial_uncovered = bool(existing_outcomes) and any(
            idx not in existing_covered_indices for idx in range(len(raw_downloaded.artifacts))
        )
        has_unmaterialized_invalid = bool(raw_downloaded.invalid_reasons)
        if (
            not relevant_extras
            and not needs_status_failure
            and not has_partial_uncovered
            and not has_unmaterialized_invalid
        ):
            return raw_downloaded

        combined_outcomes = list(existing_outcomes)
        combined_outcomes.extend(relevant_extras)
        _synthesize_uncovered_outcomes(
            raw_downloaded.artifacts,
            outcomes=combined_outcomes,
            seen_keys=seen_keys,
        )
        for idx, invalid_reason in enumerate(raw_downloaded.invalid_reasons):
            invalid_key = _allocate_unique_key(f"replay:invalid:{idx}", seen_keys)
            combined_outcomes.append(
                DocumentTargetOutcome(
                    obligation_key=invalid_key,
                    target_key="invalid",
                    status="invalid",
                    required=True,
                    reason=sanitize_failure_reason(invalid_reason, maximum=256) or "invalid_input",
                )
            )
        has_required_failure = any(
            outcome.required and outcome.status in _FAILURE_TARGET_STATUSES
            for outcome in combined_outcomes
        )
        if needs_status_failure and not has_required_failure:
            status_key = _allocate_unique_key("replay:status", seen_keys)
            failure_reason = (
                sanitize_failure_reason(raw_reason, maximum=256)
                or f"document_collection_{raw_status}"
            )
            combined_outcomes.append(
                DocumentTargetOutcome(
                    obligation_key=status_key,
                    target_key="collection",
                    status=raw_status,
                    required=True,
                    reason=failure_reason,
                )
            )
        return DocumentCollectionResult(
            raw_downloaded.artifacts,
            target_outcomes=tuple(combined_outcomes),
            acquisition_evidence=raw_downloaded.acquisition_evidence,
        )

    items = list(raw_downloaded or [])
    surviving_items: list[CapturedArtifact | Mapping[str, object]] = []
    orig_to_surviving: dict[int, int] = {}
    metadata_only_failures: list[DocumentTargetOutcome] = []
    seen_keys: set[str] = set()
    existing_signatures: set[tuple[object, ...]] = set()
    for idx, item in enumerate(items):
        if isinstance(item, CapturedArtifact) or (
            isinstance(item, Mapping) and isinstance(item.get("file_bytes"), bytes)
        ):
            orig_to_surviving[idx] = len(surviving_items)
            surviving_items.append(item)
        else:
            key = _allocate_unique_key(f"replay:metadata_only:{idx}", seen_keys)
            failure = DocumentTargetOutcome(
                obligation_key=key,
                target_key="collection",
                status="invalid",
                required=True,
                reason="missing_file_bytes",
            )
            existing_signatures.add(_outcome_signature(failure))
            metadata_only_failures.append(failure)

    parsed_outcomes = _parse_replay_target_outcomes(
        raw_targets,
        artifact_count=len(surviving_items),
        seen_keys=seen_keys,
        existing_signatures=existing_signatures,
        index_remap=orig_to_surviving,
    )
    outcomes = [*parsed_outcomes, *metadata_only_failures]
    has_failed_targets = any(
        outcome.required and outcome.status in _FAILURE_TARGET_STATUSES for outcome in outcomes
    )
    if raw_status in {"failed", "timeout"} or outcomes:
        _synthesize_uncovered_outcomes(
            surviving_items,
            outcomes=outcomes,
            seen_keys=seen_keys,
        )
        if raw_status in {"failed", "timeout"} and not has_failed_targets:
            status_key = _allocate_unique_key("replay:status", seen_keys)
            failure_reason = (
                sanitize_failure_reason(raw_reason, maximum=256)
                or f"document_collection_{raw_status}"
            )
            outcomes.append(
                DocumentTargetOutcome(
                    obligation_key=status_key,
                    target_key="collection",
                    status=raw_status,
                    required=True,
                    reason=failure_reason,
                )
            )
        return DocumentCollectionResult(surviving_items, target_outcomes=tuple(outcomes))

    if any(isinstance(item, CapturedArtifact) for item in surviving_items):
        return DocumentCollectionResult(surviving_items)
    return surviving_items


def execute_captured_documents(
    *,
    artifact_root: Path | str,
    database_url: str | None = None,
    artifact_storage_backend: str = "local",
    artifact_bucket: str | None = None,
    artifact_prefix: str = "",
    s3_client=None,
    supabase_url: str | None = None,
    supabase_service_role_key: str | None = None,
    supabase_client=None,
    storage_credentials_secret: str | None = None,
    google_drive_oauth_config: GoogleDriveOAuthConfig | None = None,
    google_drive_client=None,
    onedrive_oauth_config: OneDriveOAuthConfig | None = None,
    onedrive_client=None,
    repository: SqlDocumentRepository | None = None,
    tenant_id: str,
    project_id: str,
    downloaded_documents: DocumentCollectionResult | Sequence[Mapping[str, object]],
    origin: str = "worker",
    run_id: str | None = None,
    task_id: str | None = None,
    operation_key: str | None = None,
    source_status_text: str = "",
    source_page_text: str = "",
    project_state: str | None = None,
    raw_snapshot: dict[str, object] | None = None,
    allow_promotion: bool = True,
    actor_subject: str = "system:worker",
) -> CaptureExecutionResult:
    resolved_artifact_root = Path(artifact_root)
    resolved_database_url = (
        database_url or f"sqlite+pysqlite:///{resolved_artifact_root / 'document_metadata.sqlite3'}"
    )
    if repository is None:
        repository = _resolve_worker_document_repository(
            resolved_artifact_root=resolved_artifact_root,
            resolved_database_url=resolved_database_url,
            artifact_storage_backend=artifact_storage_backend,
            artifact_bucket=artifact_bucket,
            artifact_prefix=artifact_prefix,
            s3_client=s3_client,
            supabase_url=supabase_url,
            supabase_service_role_key=supabase_service_role_key,
            supabase_client=supabase_client,
            storage_credentials_secret=storage_credentials_secret,
            google_drive_oauth_config=google_drive_oauth_config,
            google_drive_client=google_drive_client,
            onedrive_oauth_config=onedrive_oauth_config,
            onedrive_client=onedrive_client,
        )
    project_repository = create_project_repository(
        database_url=resolved_database_url,
        bootstrap_schema=False,
    )
    audit_repository = create_audit_repository(
        database_url=resolved_database_url,
        bootstrap_schema=False,
    )
    capture_completion_repository = create_capture_completion_repository(
        database_url=resolved_database_url,
        bootstrap_schema=False,
    )
    coordinator = CaptureCompletionCoordinator(
        document_repository=repository,
        capture_completion_repository=capture_completion_repository,
        project_repository=project_repository,
        audit_repository=audit_repository,
    )
    return coordinator.execute_capture(
        tenant_id=tenant_id,
        project_id=project_id,
        operation_key=(operation_key or None),
        origin=origin,
        downloaded_documents=downloaded_documents,
        source_status_text=source_status_text,
        source_page_text=source_page_text,
        project_state=project_state,
        run_id=run_id,
        task_id=task_id,
        raw_snapshot=raw_snapshot,
        actor_subject=actor_subject,
        allow_promotion=allow_promotion,
        require_audit=True,
    )


def ingest_document_artifact(
    *,
    artifact_root: Path | str,
    database_url: str | None = None,
    artifact_storage_backend: str = "local",
    artifact_bucket: str | None = None,
    artifact_prefix: str = "",
    s3_client=None,
    supabase_url: str | None = None,
    supabase_service_role_key: str | None = None,
    supabase_client=None,
    storage_credentials_secret: str | None = None,
    google_drive_oauth_config: GoogleDriveOAuthConfig | None = None,
    google_drive_client=None,
    onedrive_oauth_config: OneDriveOAuthConfig | None = None,
    onedrive_client=None,
    repository: SqlDocumentRepository | None = None,
    tenant_id: str,
    project_id: str,
    file_name: str,
    file_bytes: bytes,
    source_label: str,
    source_status_text: str,
    source_page_text: str = "",
    project_state: str | None = None,
    parent_section_label: str = "",
    source_target_key: str = "",
    observed_phase_context: str = "unknown",
    original_file_name: str = "",
) -> StoreDocumentResult:
    resolved_artifact_root = Path(artifact_root)
    resolved_database_url = (
        database_url or f"sqlite+pysqlite:///{resolved_artifact_root / 'document_metadata.sqlite3'}"
    )
    if repository is None:
        repository = _resolve_worker_document_repository(
            resolved_artifact_root=resolved_artifact_root,
            resolved_database_url=resolved_database_url,
            artifact_storage_backend=artifact_storage_backend,
            artifact_bucket=artifact_bucket,
            artifact_prefix=artifact_prefix,
            s3_client=s3_client,
            supabase_url=supabase_url,
            supabase_service_role_key=supabase_service_role_key,
            supabase_client=supabase_client,
            storage_credentials_secret=storage_credentials_secret,
            google_drive_oauth_config=google_drive_oauth_config,
            google_drive_client=google_drive_client,
            onedrive_oauth_config=onedrive_oauth_config,
            onedrive_client=onedrive_client,
        )
    document_ingest_service = DocumentIngestService(
        repository,
        project_repository=create_project_repository(
            database_url=resolved_database_url,
            bootstrap_schema=False,
        ),
        capture_completion_repository=create_capture_completion_repository(
            database_url=resolved_database_url,
            bootstrap_schema=False,
        ),
        audit_repository=create_audit_repository(database_url=resolved_database_url),
    )
    ingest_kwargs: dict[str, object] = {
        "tenant_id": tenant_id,
        "project_id": project_id,
        "file_name": file_name,
        "file_bytes": file_bytes,
        "source_label": source_label,
        "source_status_text": source_status_text,
        "source_page_text": source_page_text,
        "project_state": project_state,
        "actor_subject": "system:worker",
    }
    if (
        parent_section_label
        or source_target_key
        or original_file_name
        or (observed_phase_context and observed_phase_context != "unknown")
    ):
        ingest_kwargs.update(
            {
                "parent_section_label": parent_section_label,
                "source_target_key": source_target_key,
                "observed_phase_context": observed_phase_context,
                "original_file_name": original_file_name,
            }
        )
    return document_ingest_service.ingest_document_bytes(**ingest_kwargs)  # type: ignore[arg-type]
