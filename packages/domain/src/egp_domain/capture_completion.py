"""Durable capture-completion coordinator and fenced crash-recovery reconciler."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import inspect
import json
import logging
from typing import TYPE_CHECKING
from uuid import uuid4

from egp_crawler_core.document_collection import (
    CapturedArtifact,
    DocumentCollectionResult,
    sanitize_failure_reason,
    sanitize_provenance_text,
)
from egp_db.repositories.audit_repo import SqlAuditRepository
from egp_db.repositories.capture_completion_repo import (
    CaptureCompletionFenceError,
    CaptureCompletionOperationRecord,
    CaptureObligationInput,
    SqlCaptureCompletionRepository,
    VerifiedBindingSnapshot,
)
from egp_db.repositories.document_models import (
    DocumentArtifactUnverifiedError,
    DocumentRecord,
    StoreDocumentResult,
)
from egp_db.repositories.document_repo import SqlDocumentRepository
from egp_document_classifier import (
    classify_document,
    derive_artifact_bucket,
    normalize_acquisition_outcome,
    normalize_observed_phase_context,
)
from egp_document_classifier.artifact_validation import (
    ArtifactValidationError,
    validate_artifact,
)
from egp_shared_types.enums import (
    ArtifactBucket,
    ArtifactVerificationStatus,
    CaptureBindingStatus,
    CaptureCompletionStatus,
    DocumentPhase,
    DocumentType,
    ProjectState,
)

if TYPE_CHECKING:
    from egp_db.repositories.project_repo import SqlProjectRepository

logger = logging.getLogger(__name__)

FaultHook = Callable[[str, CaptureCompletionOperationRecord], None]


@dataclass(frozen=True, slots=True)
class _PreparedArtifact:
    obligation: CaptureObligationInput
    file_name: str
    file_bytes: bytes
    source_label: str
    source_status_text: str
    source_page_text: str
    project_state: str | None
    document_type: DocumentType
    document_phase: DocumentPhase
    parent_section_label: str = ""
    source_target_key: str = ""
    observed_phase_context: str = "unknown"
    original_file_name: str = ""


@dataclass(frozen=True, slots=True)
class CaptureExecutionResult:
    operation: CaptureCompletionOperationRecord
    stored_documents: tuple[StoreDocumentResult, ...]
    promoted: bool
    verified_count: int
    replayed: bool


@dataclass(frozen=True, slots=True)
class ReconcileResult:
    scanned: int
    completed: int
    failed: int
    deferred: int
    skipped_locked: int
    promoted: int


def build_deterministic_operation_key(
    *,
    origin: str,
    tenant_id: str,
    project_id: str,
    run_id: str | None = None,
    task_id: str | None = None,
    fingerprint_parts: Sequence[object] = (),
) -> str:
    payload = {
        "origin": origin,
        "tenant_id": tenant_id,
        "project_id": project_id,
        "run_id": run_id,
        "task_id": task_id,
        "parts": list(fingerprint_parts),
    }
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode(
            "utf-8"
        )
    ).hexdigest()
    return f"{origin}:{digest[:40]}"


def build_canonical_operation_key(
    *,
    origin: str,
    tenant_id: str,
    project_id: str,
    obligations: Sequence[CaptureObligationInput],
    collection_complete: bool,
    promotion_eligible: bool,
    requires_audit: bool,
    run_id: str | None = None,
    task_id: str | None = None,
) -> str:
    """Derive a deterministic operation key from exact canonical manifest inputs."""
    has_required_failure = any(
        item.required
        and item.target_status in {"invalid", "unavailable", "timeout", "failed"}
        for item in obligations
    )
    effective_complete = bool(collection_complete and not has_required_failure)
    effective_promotion_eligible = bool(promotion_eligible and effective_complete)
    normalized_obligations = sorted(
        obligations,
        key=lambda entry: entry.obligation_key,
    )
    manifest_obligations = [
        {
            "obligation_key": entry.obligation_key,
            "target_key": entry.target_key,
            "required": bool(entry.required),
            "target_status": entry.target_status,
            "expected_sha256": entry.expected_sha256,
            "expected_size_bytes": entry.expected_size_bytes,
            "expected_format": entry.expected_format,
            "expected_file_name": entry.expected_file_name,
            "expected_document_type": (
                DocumentType(str(entry.expected_document_type)).value
                if entry.expected_document_type is not None
                else None
            ),
            "expected_document_phase": (
                DocumentPhase(str(entry.expected_document_phase)).value
                if entry.expected_document_phase is not None
                else None
            ),
            "failure_reason": entry.failure_reason,
        }
        for entry in normalized_obligations
    ]
    return build_deterministic_operation_key(
        origin=origin,
        tenant_id=str(tenant_id).strip().lower(),
        project_id=str(project_id).strip().lower(),
        run_id=(
            str(run_id).strip().lower() if run_id and str(run_id).strip() else None
        ),
        task_id=(
            str(task_id).strip().lower() if task_id and str(task_id).strip() else None
        ),
        fingerprint_parts=(
            {
                "version": 1,
                "collection_complete": effective_complete,
                "promotion_eligible": effective_promotion_eligible,
                "requires_audit": bool(requires_audit),
                "obligations": manifest_obligations,
            },
        ),
    )


def _prepare_artifact_obligation(
    *,
    obligation_key: str,
    target_key: str,
    required: bool,
    artifact: CapturedArtifact | Mapping[str, object],
    default_source_status_text: str,
    default_source_page_text: str,
    default_project_state: str | None,
) -> _PreparedArtifact:
    if isinstance(artifact, CapturedArtifact):
        file_name = artifact.file_name
        file_bytes = artifact.file_bytes
        source_label = artifact.source_label
        source_status_text = artifact.source_status_text or default_source_status_text
        source_page_text = artifact.source_page_text or default_source_page_text
        project_state = artifact.project_state or default_project_state
        parent_section_label = sanitize_provenance_text(
            artifact.parent_section_label, maximum=256
        )
        source_target_key = sanitize_provenance_text(
            artifact.source_target_key or target_key, maximum=128
        )
        original_file_name = sanitize_provenance_text(
            artifact.original_file_name, maximum=256
        )
        observed_phase_context = artifact.observed_phase_context or "unknown"
    else:
        raw_name = artifact.get("file_name")
        raw_bytes = artifact.get("file_bytes")
        if not isinstance(raw_name, str) or not isinstance(raw_bytes, bytes):
            raise ArtifactValidationError("invalid_input")
        file_name = raw_name
        file_bytes = raw_bytes
        source_label = str(artifact.get("source_label") or "")
        source_status_text = str(
            artifact.get("source_status_text") or default_source_status_text
        )
        source_page_text = str(
            artifact.get("source_page_text") or default_source_page_text
        )
        raw_state = artifact.get("project_state")
        project_state = (
            str(raw_state) if raw_state is not None else default_project_state
        )
        try:
            if "acquisition_outcome" in artifact:
                normalize_acquisition_outcome(
                    artifact["acquisition_outcome"], allow_none=False
                )
            observed_phase_context = (
                normalize_observed_phase_context(
                    artifact["observed_phase_context"], allow_none=False
                )
                if "observed_phase_context" in artifact
                else "unknown"
            )
        except ValueError as exc:
            raise ArtifactValidationError("invalid_input") from exc
        parent_section_label = sanitize_provenance_text(
            artifact.get("parent_section_label"), maximum=256
        )
        source_target_key = sanitize_provenance_text(
            artifact.get("source_target_key") or target_key, maximum=128
        )
        original_file_name = sanitize_provenance_text(
            artifact.get("original_file_name"), maximum=256
        )

    validated = validate_artifact(file_bytes, file_name=file_name)
    document_type, document_phase = classify_document(
        label=source_label,
        source_status_text=source_status_text,
        source_page_text=source_page_text,
        project_state=project_state,
        file_name=file_name,
        parent_section_label=parent_section_label,
        source_target_key=source_target_key,
        observed_phase_context=observed_phase_context,
        original_file_name=original_file_name,
    )
    obligation = CaptureObligationInput(
        obligation_key=obligation_key,
        target_key=target_key,
        required=required,
        target_status="valid",
        expected_sha256=validated.sha256,
        expected_size_bytes=validated.size_bytes,
        expected_format=validated.format,
        expected_file_name=file_name,
        expected_document_type=document_type,
        expected_document_phase=document_phase,
    )
    return _PreparedArtifact(
        obligation=obligation,
        file_name=file_name,
        file_bytes=file_bytes,
        source_label=source_label,
        source_status_text=source_status_text,
        source_page_text=source_page_text,
        project_state=project_state,
        document_type=document_type,
        document_phase=document_phase,
        parent_section_label=parent_section_label,
        source_target_key=source_target_key,
        observed_phase_context=observed_phase_context,
        original_file_name=original_file_name,
    )


class CaptureCompletionCoordinator:
    """Authoritative coordinator for C1-C completion binding and C1-D recovery."""

    def __init__(
        self,
        *,
        document_repository: SqlDocumentRepository,
        capture_completion_repository: SqlCaptureCompletionRepository,
        project_repository: SqlProjectRepository | None = None,
        audit_repository: SqlAuditRepository | None = None,
    ) -> None:
        self._document_repository = document_repository
        self._capture_completion_repository = capture_completion_repository
        self._project_repository = project_repository
        self._audit_repository = audit_repository

    def _resolve_project_context(
        self,
        *,
        tenant_id: str,
        project_id: str,
        source_status_text: str,
        project_state: str | None,
    ) -> tuple[str, str | None]:
        if self._project_repository is None:
            return (source_status_text, project_state)
        project = self._project_repository.get_project(
            tenant_id=tenant_id,
            project_id=project_id,
        )
        if project is None:
            return (source_status_text, project_state)
        resolved_status = source_status_text or (project.source_status_text or "")
        resolved_state = project_state or project.project_state.value
        return (resolved_status, resolved_state)

    def _prepare_batch(
        self,
        *,
        downloaded_documents: DocumentCollectionResult | Sequence[Mapping[str, object]],
        source_status_text: str,
        source_page_text: str,
        project_state: str | None,
        raise_on_invalid_raw: bool = False,
    ) -> tuple[
        list[CaptureObligationInput],
        dict[str, _PreparedArtifact],
        bool,
        str | None,
    ]:
        obligations: list[CaptureObligationInput] = []
        prepared_by_key: dict[str, _PreparedArtifact] = {}
        first_failure_reason: str | None = None

        if isinstance(downloaded_documents, DocumentCollectionResult):
            collection_complete = downloaded_documents.is_complete
            if not collection_complete:
                first_failure_reason = (
                    sanitize_failure_reason(downloaded_documents.reason, maximum=256)
                    or "incomplete_collection"
                )
            if downloaded_documents.target_outcomes:
                for outcome in downloaded_documents.target_outcomes:
                    if outcome.status == "valid" and outcome.artifact_index is not None:
                        artifact = downloaded_documents.artifacts[
                            outcome.artifact_index
                        ]
                        try:
                            prepared = _prepare_artifact_obligation(
                                obligation_key=outcome.obligation_key,
                                target_key=outcome.resolved_target_key,
                                required=outcome.required,
                                artifact=artifact,
                                default_source_status_text=source_status_text,
                                default_source_page_text=source_page_text,
                                default_project_state=project_state,
                            )
                        except ArtifactValidationError as exc:
                            safe_exc_reason = (
                                sanitize_failure_reason(exc.reason, maximum=256)
                                or "invalid_input"
                            )
                            collection_complete = False
                            first_failure_reason = (
                                first_failure_reason or safe_exc_reason
                            )
                            obligations.append(
                                CaptureObligationInput(
                                    obligation_key=outcome.obligation_key,
                                    target_key=outcome.resolved_target_key,
                                    required=outcome.required,
                                    target_status="invalid",
                                    failure_reason=safe_exc_reason,
                                )
                            )
                        else:
                            obligations.append(prepared.obligation)
                            prepared_by_key[outcome.obligation_key] = prepared
                    else:
                        safe_outcome_reason = (
                            (
                                sanitize_failure_reason(outcome.reason, maximum=256)
                                or None
                            )
                            if outcome.reason is not None
                            else None
                        )
                        obligations.append(
                            CaptureObligationInput(
                                obligation_key=outcome.obligation_key,
                                target_key=outcome.resolved_target_key,
                                required=outcome.required,
                                target_status=outcome.status,
                                failure_reason=safe_outcome_reason,
                            )
                        )
            else:
                for index, artifact in enumerate(downloaded_documents.artifacts):
                    obligation_key = f"artifact:{index}"
                    try:
                        prepared = _prepare_artifact_obligation(
                            obligation_key=obligation_key,
                            target_key=artifact.source_label or obligation_key,
                            required=True,
                            artifact=artifact,
                            default_source_status_text=source_status_text,
                            default_source_page_text=source_page_text,
                            default_project_state=project_state,
                        )
                    except ArtifactValidationError as exc:
                        safe_exc_reason = (
                            sanitize_failure_reason(exc.reason, maximum=256)
                            or "invalid_input"
                        )
                        collection_complete = False
                        first_failure_reason = first_failure_reason or safe_exc_reason
                        obligations.append(
                            CaptureObligationInput(
                                obligation_key=obligation_key,
                                target_key=obligation_key,
                                required=True,
                                target_status="invalid",
                                failure_reason=safe_exc_reason,
                            )
                        )
                    else:
                        obligations.append(prepared.obligation)
                        prepared_by_key[obligation_key] = prepared
                if downloaded_documents.invalid_reasons:
                    for idx, reason in enumerate(downloaded_documents.invalid_reasons):
                        safe_reason = (
                            sanitize_failure_reason(reason, maximum=256)
                            or "invalid_input"
                        )
                        collection_complete = False
                        first_failure_reason = first_failure_reason or safe_reason
                        obligations.append(
                            CaptureObligationInput(
                                obligation_key=f"invalid:{idx}",
                                target_key="invalid",
                                required=True,
                                target_status="invalid",
                                failure_reason=safe_reason,
                            )
                        )
            return (
                obligations,
                prepared_by_key,
                collection_complete,
                first_failure_reason,
            )

        collection_complete = bool(downloaded_documents)
        if not downloaded_documents:
            first_failure_reason = "document_collection_empty"
        for index, raw_item in enumerate(downloaded_documents):
            obligation_key = f"item:{index}"
            if not isinstance(raw_item, (Mapping, CapturedArtifact)):
                if raise_on_invalid_raw:
                    raise ArtifactValidationError("invalid_input")
                collection_complete = False
                first_failure_reason = first_failure_reason or "invalid_input"
                obligations.append(
                    CaptureObligationInput(
                        obligation_key=obligation_key,
                        target_key=obligation_key,
                        required=True,
                        target_status="invalid",
                        failure_reason="invalid_input",
                    )
                )
                continue
            if isinstance(raw_item, CapturedArtifact):
                target_key = str(
                    raw_item.source_target_key
                    or raw_item.source_label
                    or obligation_key
                )[:128]
            else:
                target_key = str(raw_item.get("source_label") or obligation_key)[:128]
            try:
                prepared = _prepare_artifact_obligation(
                    obligation_key=obligation_key,
                    target_key=target_key,
                    required=True,
                    artifact=raw_item,
                    default_source_status_text=source_status_text,
                    default_source_page_text=source_page_text,
                    default_project_state=project_state,
                )
            except ArtifactValidationError as exc:
                if raise_on_invalid_raw:
                    raise
                safe_exc_reason = (
                    sanitize_failure_reason(exc.reason, maximum=256) or "invalid_input"
                )
                collection_complete = False
                first_failure_reason = first_failure_reason or safe_exc_reason
                obligations.append(
                    CaptureObligationInput(
                        obligation_key=obligation_key,
                        target_key=target_key,
                        required=True,
                        target_status="invalid",
                        failure_reason=safe_exc_reason,
                    )
                )
            else:
                obligations.append(prepared.obligation)
                prepared_by_key[obligation_key] = prepared
        return obligations, prepared_by_key, collection_complete, first_failure_reason

    def _compute_promotion_eligible(
        self,
        *,
        allow_promotion: bool,
        collection_complete: bool,
        prepared_by_key: Mapping[str, _PreparedArtifact],
    ) -> bool:
        if not allow_promotion or not collection_complete or not prepared_by_key:
            return False
        bucket = derive_artifact_bucket(
            documents=[
                {
                    "document_type": item.document_type.value,
                    "document_phase": item.document_phase.value,
                }
                for item in prepared_by_key.values()
            ],
        )
        return bucket is ArtifactBucket.FINAL_TOR_DOWNLOADED

    def _verify_stored_bindings(
        self,
        *,
        operation: CaptureCompletionOperationRecord,
        actor_subject: str,
    ) -> dict[str, VerifiedBindingSnapshot]:
        snapshots: dict[str, VerifiedBindingSnapshot] = {}
        for binding in operation.bindings:
            if not binding.required or binding.target_status != "valid":
                continue
            if (
                binding.binding_status
                not in {CaptureBindingStatus.STORED, CaptureBindingStatus.VERIFIED}
                or binding.document_id is None
            ):
                raise ValueError(
                    f"missing_stored_document_binding:{binding.obligation_key}"
                )
            content = self._document_repository.get_verified_document_content(
                tenant_id=operation.tenant_id,
                document_id=binding.document_id,
                enforce_verified=False,
            )
            doc = content.document
            if doc.project_id != operation.project_id:
                raise DocumentArtifactUnverifiedError(
                    "document_project_mismatch", document_id=doc.id
                )
            if (
                doc.artifact_verification_status
                == ArtifactVerificationStatus.QUARANTINED.value
            ):
                raise DocumentArtifactUnverifiedError(
                    "document_quarantined", document_id=doc.id
                )
            validated = validate_artifact(
                content.file_bytes,
                file_name=doc.file_name,
            )
            if (
                validated.sha256 != binding.expected_sha256
                or validated.sha256 != doc.sha256
                or validated.sha256 != binding.bound_sha256
            ):
                raise DocumentArtifactUnverifiedError(
                    "sha256_mismatch", document_id=doc.id
                )
            if (
                validated.size_bytes != binding.expected_size_bytes
                or validated.size_bytes != doc.size_bytes
            ):
                raise DocumentArtifactUnverifiedError(
                    "size_mismatch", document_id=doc.id
                )
            if validated.format != binding.expected_format:
                raise DocumentArtifactUnverifiedError(
                    "format_mismatch", document_id=doc.id
                )
            snapshots[binding.obligation_key] = VerifiedBindingSnapshot(
                obligation_key=binding.obligation_key,
                document_id=doc.id,
                sha256=validated.sha256,
                size_bytes=validated.size_bytes,
                verified_format=validated.format,
                storage_key=doc.storage_key,
            )
        return snapshots

    def _store_binding_atomically(
        self,
        *,
        operation: CaptureCompletionOperationRecord,
        obligation_key: str,
        prepared: _PreparedArtifact,
        claim_token: str,
        fence_version: int,
        actor_subject: str,
        now: datetime | None = None,
    ) -> StoreDocumentResult:
        def _on_persisted(
            connection: object, stored_doc: DocumentRecord, created: bool
        ) -> None:
            if self._audit_repository is not None and (
                created
                or (
                    operation.requires_audit
                    and not self._audit_repository.has_document_created_audit(
                        connection,
                        tenant_id=operation.tenant_id,
                        project_id=operation.project_id,
                        document_id=stored_doc.id,
                    )
                )
            ):
                self._audit_repository.record_event_in_connection(
                    connection,
                    tenant_id=operation.tenant_id,
                    source="document",
                    entity_type="document",
                    entity_id=stored_doc.id,
                    project_id=operation.project_id,
                    document_id=stored_doc.id,
                    actor_subject=actor_subject,
                    event_type="document.created",
                    summary=f"Stored document {stored_doc.file_name}",
                    metadata_json={
                        "document_type": stored_doc.document_type.value,
                        "document_phase": stored_doc.document_phase.value,
                        "file_name": stored_doc.file_name,
                    },
                )
            self._capture_completion_repository.record_stored_document_in_connection(
                connection,
                tenant_id=operation.tenant_id,
                project_id=operation.project_id,
                operation_id=operation.id,
                obligation_key=obligation_key,
                document_id=stored_doc.id,
                bound_sha256=stored_doc.sha256,
                document_type=stored_doc.document_type,
                document_phase=stored_doc.document_phase,
                claim_token=claim_token,
                fence_version=fence_version,
                now=now,
            )

        store_kwargs: dict[str, object] = {
            "tenant_id": operation.tenant_id,
            "project_id": operation.project_id,
            "file_name": prepared.file_name,
            "file_bytes": prepared.file_bytes,
            "source_label": prepared.source_label,
            "source_status_text": prepared.source_status_text,
            "source_page_text": prepared.source_page_text,
            "project_state": prepared.project_state,
            "on_persisted_in_connection": _on_persisted,
        }
        try:
            sig = inspect.signature(self._document_repository.store_document)
            accepts_provenance = "parent_section_label" in sig.parameters or any(
                param.kind is inspect.Parameter.VAR_KEYWORD
                for param in sig.parameters.values()
            )
        except (TypeError, ValueError):
            accepts_provenance = True
        if accepts_provenance:
            store_kwargs.update(
                {
                    "parent_section_label": prepared.parent_section_label,
                    "source_target_key": prepared.source_target_key,
                    "observed_phase_context": prepared.observed_phase_context,
                    "original_file_name": prepared.original_file_name,
                }
            )
        return self._document_repository.store_document(**store_kwargs)  # type: ignore[arg-type]

    def execute_capture(
        self,
        *,
        tenant_id: str,
        project_id: str,
        operation_key: str | None,
        origin: str,
        downloaded_documents: DocumentCollectionResult | Sequence[Mapping[str, object]],
        source_status_text: str = "",
        source_page_text: str = "",
        project_state: str | None = None,
        run_id: str | None = None,
        task_id: str | None = None,
        raw_snapshot: dict[str, object] | None = None,
        actor_subject: str = "system:worker",
        allow_promotion: bool = True,
        require_audit: bool = True,
        claim_owner: str | None = None,
        lease_seconds: float = 60.0,
        allow_backoff_bypass: bool = False,
        now: datetime | None = None,
        fault_hook: FaultHook | None = None,
    ) -> CaptureExecutionResult:
        resolved_status_text, resolved_project_state = self._resolve_project_context(
            tenant_id=tenant_id,
            project_id=project_id,
            source_status_text=source_status_text,
            project_state=project_state,
        )
        obligations, prepared_by_key, collection_complete, first_failure_reason = (
            self._prepare_batch(
                downloaded_documents=downloaded_documents,
                source_status_text=resolved_status_text,
                source_page_text=source_page_text,
                project_state=resolved_project_state,
                raise_on_invalid_raw=(origin == "manual_api"),
            )
        )
        promotion_eligible = self._compute_promotion_eligible(
            allow_promotion=allow_promotion,
            collection_complete=collection_complete,
            prepared_by_key=prepared_by_key,
        )
        effective_requires_audit = bool(
            require_audit and self._audit_repository is not None
        )
        resolved_operation_key = (
            build_canonical_operation_key(
                origin=origin,
                tenant_id=tenant_id,
                project_id=project_id,
                obligations=obligations,
                collection_complete=collection_complete,
                promotion_eligible=promotion_eligible,
                requires_audit=effective_requires_audit,
                run_id=run_id,
                task_id=task_id,
            )
            if operation_key is None
            else operation_key
        )
        explicit_owner = str(claim_owner).strip() if claim_owner is not None else ""
        resolved_owner = explicit_owner or f"{origin}:{uuid4().hex[:12]}"
        operation, created = self._capture_completion_repository.reserve_operation(
            tenant_id=tenant_id,
            project_id=project_id,
            operation_key=resolved_operation_key,
            obligations=obligations,
            origin=origin,
            run_id=run_id,
            task_id=task_id,
            collection_complete=collection_complete,
            promotion_eligible=promotion_eligible,
            requires_audit=effective_requires_audit,
            claim_owner=resolved_owner,
            lease_seconds=lease_seconds,
            now=now,
        )
        if operation.status is CaptureCompletionStatus.COMPLETED:
            return CaptureExecutionResult(
                operation=operation,
                stored_documents=(),
                promoted=False,
                verified_count=operation.distinct_stored_document_count,
                replayed=True,
            )
        if operation.status is CaptureCompletionStatus.FAILED:
            return CaptureExecutionResult(
                operation=operation,
                stored_documents=(),
                promoted=False,
                verified_count=0,
                replayed=True,
            )
        if not created:
            can_bypass_backoff = bool(
                allow_backoff_bypass
                and explicit_owner
                and operation.claim_owner == explicit_owner
            )
            claimed = self._capture_completion_repository.claim_operation(
                tenant_id=operation.tenant_id,
                operation_id=operation.id,
                claim_owner=resolved_owner,
                lease_seconds=lease_seconds,
                respect_backoff=not can_bypass_backoff,
                now=now,
            )
            if claimed is None:
                latest = (
                    self._capture_completion_repository.get_operation(
                        tenant_id=operation.tenant_id,
                        operation_id=operation.id,
                    )
                    or operation
                )
                latest_can_bypass = bool(
                    allow_backoff_bypass
                    and explicit_owner
                    and latest.claim_owner == explicit_owner
                )
                if not latest_can_bypass and latest.next_attempt_at is not None:
                    check_now = now if now is not None else datetime.now(UTC)
                    if check_now.tzinfo is None:
                        check_now = check_now.replace(tzinfo=UTC)
                    next_dt = datetime.fromisoformat(latest.next_attempt_at)
                    if next_dt.tzinfo is None:
                        next_dt = next_dt.replace(tzinfo=UTC)
                    lease_active = False
                    if latest.claim_expires_at is not None:
                        lease_dt = datetime.fromisoformat(latest.claim_expires_at)
                        if lease_dt.tzinfo is None:
                            lease_dt = lease_dt.replace(tzinfo=UTC)
                        lease_active = lease_dt > check_now
                    if not lease_active and next_dt > check_now:
                        raise CaptureCompletionFenceError("operation_in_backoff")
                raise CaptureCompletionFenceError("operation_actively_leased")
            operation = claimed
        if operation.claim_token is None:
            raise CaptureCompletionFenceError("missing_claim_token")
        active_claim_token = operation.claim_token
        active_fence_version = operation.fence_version

        if fault_hook is not None:
            fault_hook("after_reserve", operation)

        stored_results: list[StoreDocumentResult] = []
        stored_any = False
        for binding in operation.bindings:
            if binding.target_status != "valid":
                continue
            if binding.binding_status in {
                CaptureBindingStatus.STORED,
                CaptureBindingStatus.VERIFIED,
            }:
                continue
            prepared = prepared_by_key.get(binding.obligation_key)
            if prepared is None:
                continue
            result = self._store_binding_atomically(
                operation=operation,
                obligation_key=binding.obligation_key,
                prepared=prepared,
                claim_token=active_claim_token,
                fence_version=active_fence_version,
                actor_subject=actor_subject,
                now=now,
            )
            stored_results.append(result)
            if not stored_any:
                stored_any = True
                if fault_hook is not None:
                    refreshed = self._capture_completion_repository.get_operation(
                        tenant_id=operation.tenant_id,
                        operation_id=operation.id,
                    )
                    fault_hook("after_first_store", refreshed or operation)

        refreshed = self._capture_completion_repository.get_operation(
            tenant_id=operation.tenant_id,
            operation_id=operation.id,
        )
        if refreshed is not None:
            operation = refreshed

        if fault_hook is not None:
            fault_hook("after_all_stored", operation)

        if not operation.collection_complete:
            failed_op = self._capture_completion_repository.fail_operation(
                tenant_id=operation.tenant_id,
                operation_id=operation.id,
                claim_token=active_claim_token,
                fence_version=active_fence_version,
                failure_reason=(
                    sanitize_failure_reason(first_failure_reason, maximum=256)
                    or "incomplete_collection"
                ),
                now=now,
            )
            return CaptureExecutionResult(
                operation=failed_op,
                stored_documents=tuple(stored_results),
                promoted=False,
                verified_count=0,
                replayed=False,
            )

        snapshots = self._verify_stored_bindings(
            operation=operation,
            actor_subject=actor_subject,
        )
        if fault_hook is not None:
            fault_hook("before_finalize", operation)

        completed_op = self._capture_completion_repository.finalize_verified_operation(
            tenant_id=operation.tenant_id,
            project_id=operation.project_id,
            operation_id=operation.id,
            claim_token=active_claim_token,
            fence_version=active_fence_version,
            verified_snapshots=snapshots,
            source_status_text=resolved_status_text or None,
            raw_snapshot=raw_snapshot,
            audit_actor_subject=actor_subject,
            now=now,
        )
        return CaptureExecutionResult(
            operation=completed_op,
            stored_documents=tuple(stored_results),
            promoted=(
                completed_op.promoted_project_state == ProjectState.TOR_DOWNLOADED.value
            ),
            verified_count=len(snapshots),
            replayed=False,
        )

    def reconcile_pending_operations(
        self,
        *,
        limit: int = 50,
        tenant_id: str | None = None,
        claim_owner: str = "reconciler",
        lease_seconds: float = 60.0,
        base_backoff_seconds: float = 30.0,
        max_backoff_seconds: float = 900.0,
        actor_subject: str = "system:capture-reconciler",
        now: datetime | None = None,
    ) -> ReconcileResult:
        due_operations = self._capture_completion_repository.list_due_operations(
            limit=limit,
            tenant_id=tenant_id,
            now=now,
        )
        scanned = len(due_operations)
        completed = 0
        failed = 0
        deferred = 0
        skipped_locked = 0
        promoted = 0

        for candidate in due_operations:
            claimed = self._capture_completion_repository.claim_operation(
                tenant_id=candidate.tenant_id,
                operation_id=candidate.id,
                claim_owner=claim_owner,
                lease_seconds=lease_seconds,
                now=now,
            )
            if claimed is None or claimed.claim_token is None:
                skipped_locked += 1
                continue
            claim_token = claimed.claim_token
            fence_version = claimed.fence_version

            if not claimed.collection_complete:
                try:
                    self._capture_completion_repository.fail_operation(
                        tenant_id=claimed.tenant_id,
                        operation_id=claimed.id,
                        claim_token=claim_token,
                        fence_version=fence_version,
                        failure_reason="incomplete_collection",
                        now=now,
                    )
                    failed += 1
                except CaptureCompletionFenceError:
                    skipped_locked += 1
                continue

            missing_binding = next(
                (
                    binding
                    for binding in claimed.bindings
                    if binding.required
                    and binding.target_status == "valid"
                    and (
                        binding.binding_status
                        not in {
                            CaptureBindingStatus.STORED,
                            CaptureBindingStatus.VERIFIED,
                        }
                        or binding.document_id is None
                    )
                ),
                None,
            )
            if missing_binding is not None:
                try:
                    self._capture_completion_repository.fail_operation(
                        tenant_id=claimed.tenant_id,
                        operation_id=claimed.id,
                        claim_token=claim_token,
                        fence_version=fence_version,
                        failure_reason="missing_stored_document_binding",
                        now=now,
                    )
                    failed += 1
                except CaptureCompletionFenceError:
                    skipped_locked += 1
                continue

            try:
                snapshots = self._verify_stored_bindings(
                    operation=claimed,
                    actor_subject=actor_subject,
                )
            except (
                ArtifactValidationError,
                DocumentArtifactUnverifiedError,
                KeyError,
                ValueError,
            ) as exc:
                reason = (
                    sanitize_failure_reason(
                        getattr(exc, "reason", None) or str(exc), maximum=200
                    )
                    or "verification_failed"
                )
                try:
                    self._capture_completion_repository.fail_operation(
                        tenant_id=claimed.tenant_id,
                        operation_id=claimed.id,
                        claim_token=claim_token,
                        fence_version=fence_version,
                        failure_reason=reason,
                        now=now,
                    )
                    failed += 1
                except CaptureCompletionFenceError:
                    skipped_locked += 1
                continue
            except Exception as exc:  # noqa: BLE001 - transient storage/IO errors defer with backoff
                backoff = min(
                    float(max_backoff_seconds),
                    float(base_backoff_seconds)
                    * (2 ** max(0, int(claimed.attempt_count))),
                )
                try:
                    self._capture_completion_repository.defer_operation(
                        tenant_id=claimed.tenant_id,
                        operation_id=claimed.id,
                        claim_token=claim_token,
                        fence_version=fence_version,
                        failure_reason=f"transient_verify_error:{type(exc).__name__}",
                        backoff_seconds=backoff,
                        now=now,
                    )
                    deferred += 1
                except CaptureCompletionFenceError:
                    skipped_locked += 1
                continue

            try:
                completed_op = (
                    self._capture_completion_repository.finalize_verified_operation(
                        tenant_id=claimed.tenant_id,
                        project_id=claimed.project_id,
                        operation_id=claimed.id,
                        claim_token=claim_token,
                        fence_version=fence_version,
                        verified_snapshots=snapshots,
                        audit_actor_subject=actor_subject,
                        now=now,
                    )
                )
            except CaptureCompletionFenceError:
                skipped_locked += 1
                continue
            except ValueError as exc:
                try:
                    self._capture_completion_repository.fail_operation(
                        tenant_id=claimed.tenant_id,
                        operation_id=claimed.id,
                        claim_token=claim_token,
                        fence_version=fence_version,
                        failure_reason=(
                            sanitize_failure_reason(str(exc), maximum=200)
                            or "finalize_failed"
                        ),
                        now=now,
                    )
                    failed += 1
                except CaptureCompletionFenceError:
                    skipped_locked += 1
                continue
            completed += 1
            if completed_op.promoted_project_state == ProjectState.TOR_DOWNLOADED.value:
                promoted += 1

        return ReconcileResult(
            scanned=scanned,
            completed=completed,
            failed=failed,
            deferred=deferred,
            skipped_locked=skipped_locked,
            promoted=promoted,
        )


__all__ = [
    "CaptureCompletionCoordinator",
    "CaptureExecutionResult",
    "FaultHook",
    "ReconcileResult",
    "build_canonical_operation_key",
    "build_deterministic_operation_key",
]
