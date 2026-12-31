"""Shared domain service layer for document ingestion and retrieval."""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass
import inspect
import logging
import os
from typing import TYPE_CHECKING, Protocol
from uuid import uuid4

from egp_db.repositories.audit_repo import SqlAuditRepository
from egp_db.repositories.capture_completion_repo import SqlCaptureCompletionRepository
from egp_db.repositories.document_capture_attempt_repo import (
    DocumentCaptureAttemptRecord,
    SqlDocumentCaptureAttemptRepository,
)
from egp_db.repositories.document_models import DocumentRecord
from egp_db.repositories.document_repo import (
    DocumentContentResult,
    DocumentContentStream,
    DocumentDiffRecord,
    DocumentReviewDetail,
    DocumentReviewPage,
    SqlDocumentRepository,
    StoreDocumentResult,
)
from egp_document_classifier.artifact_validation import (
    ArtifactValidationError,
    DEFAULT_POLICY,
)
from egp_shared_types.enums import (
    DocumentReviewAction,
    DocumentReviewEventType,
    DocumentReviewStatus,
    DocumentType,
    NotificationType,
)

if TYPE_CHECKING:
    from egp_db.repositories.project_repo import SqlProjectRepository
    from egp_notifications.dispatcher import NotificationDispatcher

logger = logging.getLogger(__name__)

EXTERNAL_DIRECT_DOWNLOAD_PREFIXES = ("google_drive:", "onedrive:")
_MAX_BASE64_INPUT_CHARS = ((DEFAULT_POLICY.max_input_bytes + 2) // 3) * 4


def _resolve_verified_serving_enforced(override: bool | None) -> bool:
    if override is not None:
        return override
    raw = os.getenv("EGP_VERIFIED_ARTIFACT_SERVING_ENFORCED", "true").strip().lower()
    if not raw or raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    raise RuntimeError(
        "EGP_VERIFIED_ARTIFACT_SERVING_ENFORCED must be a boolean (true/false)"
    )


class CapabilityEntitlementService(Protocol):
    def require_capability(self, *, tenant_id: str, capability: str) -> None:
        """Raise when the tenant lacks the requested capability."""


class DocumentAccessPolicy(Protocol):
    def require_customer_read_access(
        self, *, tenant_id: str, actor_email: str | None = None
    ) -> None:
        """Raise when customer document reads/downloads are not permitted."""

    def require_customer_write_access(
        self, *, tenant_id: str, actor_email: str | None = None
    ) -> None:
        """Raise when customer document mutations/diffs/reviews are not permitted."""


@dataclass(frozen=True)
class DocumentDownloadLink:
    """Resolved download link for a document.

    ``url`` is set when the underlying artifact store can produce a
    browser-usable HTTP(S) URL (e.g. a Supabase signed URL). When the artifact
    store can only return a local filesystem path or otherwise non-HTTP value,
    ``url`` is ``None`` and callers should fall back to the proxied download
    endpoint.
    """

    url: str | None
    filename: str
    size_bytes: int
    sha256: str


@dataclass(frozen=True)
class DocumentCaptureStatusSnapshot:
    status: str
    reason: str | None
    doc_count: int
    attempted_at: str


@dataclass(frozen=True)
class DocumentListResult:
    documents: list[object]
    capture_status: DocumentCaptureStatusSnapshot | None


def _capture_status_snapshot(
    attempt: DocumentCaptureAttemptRecord | None,
) -> DocumentCaptureStatusSnapshot | None:
    if attempt is None:
        return None
    return DocumentCaptureStatusSnapshot(
        status=attempt.status.value,
        reason=attempt.reason,
        doc_count=attempt.doc_count,
        attempted_at=attempt.attempted_at,
    )


class DocumentIngestService:
    def __init__(
        self,
        repository: SqlDocumentRepository,
        *,
        entitlement_service: CapabilityEntitlementService | None = None,
        project_repository: SqlProjectRepository | None = None,
        capture_attempt_repository: SqlDocumentCaptureAttemptRepository | None = None,
        capture_completion_repository: SqlCaptureCompletionRepository | None = None,
        notification_dispatcher: NotificationDispatcher | None = None,
        audit_repository: SqlAuditRepository | None = None,
        verified_artifact_serving_enforced: bool | None = None,
        download_access_policy: DocumentAccessPolicy | None = None,
    ) -> None:
        self._repository = repository
        self._entitlement_service = entitlement_service
        self._project_repository = project_repository
        self._capture_attempt_repository = capture_attempt_repository
        self._capture_completion_repository = capture_completion_repository
        self._notification_dispatcher = notification_dispatcher
        self._audit_repository = audit_repository
        self._verified_artifact_serving_enforced = verified_artifact_serving_enforced
        self._download_access_policy = download_access_policy

    @property
    def verified_artifact_serving_enforced(self) -> bool:
        return _resolve_verified_serving_enforced(
            self._verified_artifact_serving_enforced
        )

    def _resolve_project_context(
        self,
        *,
        tenant_id: str,
        project_id: str,
        source_status_text: str,
        project_state: str | None = None,
    ) -> tuple[str, str | None, bool]:
        if self._project_repository is None:
            return (source_status_text, project_state, False)
        project = self._project_repository.get_project(
            tenant_id=tenant_id, project_id=project_id
        )
        if project is None:
            return (source_status_text, project_state, False)
        resolved_status_text = source_status_text or (project.source_status_text or "")
        resolved_project_state = project_state or project.project_state.value
        return (resolved_status_text, resolved_project_state, True)

    def ingest_document_bytes(
        self,
        *,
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
        actor_subject: str | None = None,
    ) -> StoreDocumentResult:
        resolved_actor_subject = actor_subject or "system:api"
        resolved_status_text, resolved_project_state, project_exists = (
            self._resolve_project_context(
                tenant_id=tenant_id,
                project_id=project_id,
                source_status_text=source_status_text,
                project_state=project_state,
            )
        )
        logger.info(
            "Canonical document ingest started for %s",
            file_name,
            extra={
                "egp_event": "document_ingest_canonical_started",
                "tenant_id": tenant_id,
                "project_id": project_id,
                "file_name": file_name,
                "source_label": source_label,
                "source_status_present": bool(resolved_status_text),
                "source_page_text_present": bool(source_page_text),
                "project_state": resolved_project_state,
                "actor_subject": resolved_actor_subject,
            },
        )
        use_capture_operation = self._capture_completion_repository is not None and (
            project_exists or self._project_repository is None
        )
        if use_capture_operation:
            from egp_domain.capture_completion import CaptureCompletionCoordinator

            origin = (
                "worker_cli"
                if resolved_actor_subject == "system:worker"
                else "manual_api"
            )
            coordinator = CaptureCompletionCoordinator(
                document_repository=self._repository,
                capture_completion_repository=self._capture_completion_repository,
                project_repository=self._project_repository,
                audit_repository=self._audit_repository,
            )
            execution = coordinator.execute_capture(
                tenant_id=tenant_id,
                project_id=project_id,
                operation_key=f"{origin}:{uuid4()}",
                origin=origin,
                downloaded_documents=[
                    {
                        "file_name": file_name,
                        "file_bytes": file_bytes,
                        "source_label": source_label,
                        "source_status_text": resolved_status_text,
                        "source_page_text": source_page_text,
                        "project_state": resolved_project_state,
                        "parent_section_label": parent_section_label,
                        "source_target_key": source_target_key,
                        "observed_phase_context": observed_phase_context,
                        "original_file_name": original_file_name,
                    }
                ],
                source_status_text=resolved_status_text,
                source_page_text=source_page_text,
                project_state=resolved_project_state,
                actor_subject=resolved_actor_subject,
                allow_promotion=False,
                require_audit=self._audit_repository is not None,
            )
            if not execution.stored_documents:
                raise ArtifactValidationError(
                    execution.operation.failure_reason or "invalid_input"
                )
            result = execution.stored_documents[0]
        else:

            def _record_audit_in_connection(
                connection: object,
                stored_doc: DocumentRecord,
                created: bool,
            ) -> None:
                if self._audit_repository is not None and created:
                    self._audit_repository.record_event_in_connection(
                        connection,
                        tenant_id=tenant_id,
                        source="document",
                        entity_type="document",
                        entity_id=stored_doc.id,
                        project_id=project_id,
                        document_id=stored_doc.id,
                        actor_subject=resolved_actor_subject,
                        event_type="document.created",
                        summary=f"Stored document {stored_doc.file_name}",
                        metadata_json={
                            "document_type": stored_doc.document_type.value,
                            "document_phase": stored_doc.document_phase.value,
                            "file_name": stored_doc.file_name,
                        },
                    )

            store_kwargs: dict[str, object] = {
                "tenant_id": tenant_id,
                "project_id": project_id,
                "file_name": file_name,
                "file_bytes": file_bytes,
                "source_label": source_label,
                "source_status_text": resolved_status_text,
                "source_page_text": source_page_text,
                "project_state": resolved_project_state,
                "on_persisted_in_connection": (
                    _record_audit_in_connection
                    if self._audit_repository is not None
                    else None
                ),
            }
            try:
                sig = inspect.signature(self._repository.store_document)
                accepts_provenance = "parent_section_label" in sig.parameters or any(
                    param.kind is inspect.Parameter.VAR_KEYWORD
                    for param in sig.parameters.values()
                )
            except (TypeError, ValueError):
                accepts_provenance = True
            if accepts_provenance:
                store_kwargs.update(
                    {
                        "parent_section_label": parent_section_label,
                        "source_target_key": source_target_key,
                        "observed_phase_context": observed_phase_context,
                        "original_file_name": original_file_name,
                    }
                )
            result = self._repository.store_document(**store_kwargs)  # type: ignore[arg-type]
        logger.info(
            "Canonical document ingest succeeded for %s",
            file_name,
            extra={
                "egp_event": "document_ingest_canonical_succeeded",
                "tenant_id": tenant_id,
                "project_id": project_id,
                "file_name": file_name,
                "document_id": result.document.id,
                "document_sha256": result.document.sha256,
                "document_type": result.document.document_type.value,
                "document_phase": result.document.document_phase.value,
                "document_created": result.created,
                "diff_record_count": len(result.diff_records),
                "actor_subject": resolved_actor_subject,
            },
        )
        return result

    def ingest_document(
        self,
        *,
        tenant_id: str,
        project_id: str,
        file_name: str,
        content_base64: str,
        source_label: str,
        source_status_text: str,
        source_page_text: str = "",
        parent_section_label: str = "",
        source_target_key: str = "",
        observed_phase_context: str = "unknown",
        original_file_name: str = "",
        actor_subject: str | None = None,
        actor_email: str | None = None,
    ) -> StoreDocumentResult:
        if self._download_access_policy is not None:
            self._download_access_policy.require_customer_write_access(
                tenant_id=tenant_id,
                actor_email=actor_email,
            )
        # Cap raw string length BEFORE whitespace splitting or decoding (handles line-wrapped MIME base64 up to ~5% overhead)
        max_raw_chars = _MAX_BASE64_INPUT_CHARS + (_MAX_BASE64_INPUT_CHARS // 32) + 64
        if len(content_base64) > max_raw_chars:
            raise ArtifactValidationError("input_too_large")
        compact_base64 = "".join(content_base64.split())
        if len(compact_base64) > _MAX_BASE64_INPUT_CHARS:
            raise ArtifactValidationError("input_too_large")
        try:
            file_bytes = base64.b64decode(compact_base64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("content_base64 must be valid base64") from exc
        if len(file_bytes) > DEFAULT_POLICY.max_input_bytes:
            raise ArtifactValidationError("input_too_large")

        return self.ingest_document_bytes(
            tenant_id=tenant_id,
            project_id=project_id,
            file_name=file_name,
            file_bytes=file_bytes,
            source_label=source_label,
            source_status_text=source_status_text,
            source_page_text=source_page_text,
            parent_section_label=parent_section_label,
            source_target_key=source_target_key,
            observed_phase_context=observed_phase_context,
            original_file_name=original_file_name,
            actor_subject=actor_subject,
        )

    def list_documents(
        self,
        *,
        tenant_id: str,
        project_id: str,
        actor_email: str | None = None,
    ) -> list[DocumentRecord]:
        if self._download_access_policy is not None:
            self._download_access_policy.require_customer_read_access(
                tenant_id=tenant_id,
                actor_email=actor_email,
            )
        return self._repository.list_documents(tenant_id, project_id)

    def list_documents_with_capture_status(
        self,
        *,
        tenant_id: str,
        project_id: str,
        actor_email: str | None = None,
    ) -> DocumentListResult:
        if self._download_access_policy is not None:
            self._download_access_policy.require_customer_read_access(
                tenant_id=tenant_id,
                actor_email=actor_email,
            )
        documents = list(
            self.list_documents(
                tenant_id=tenant_id,
                project_id=project_id,
                actor_email=actor_email,
            )
        )
        attempt = (
            self._capture_attempt_repository.get_latest_attempt_for_project(
                tenant_id=tenant_id,
                project_id=project_id,
            )
            if self._capture_attempt_repository is not None
            else None
        )
        return DocumentListResult(
            documents=documents,
            capture_status=_capture_status_snapshot(attempt),
        )

    def list_document_diffs(
        self,
        *,
        tenant_id: str,
        project_id: str,
        actor_email: str | None = None,
    ) -> list[DocumentDiffRecord]:
        if self._download_access_policy is not None:
            self._download_access_policy.require_customer_write_access(
                tenant_id=tenant_id,
                actor_email=actor_email,
            )
        return self._repository.list_document_diffs(
            tenant_id=tenant_id,
            project_id=project_id,
        )

    def get_document_diff(
        self,
        *,
        tenant_id: str,
        document_id: str,
        other_document_id: str,
        actor_email: str | None = None,
    ) -> DocumentDiffRecord | None:
        if self._download_access_policy is not None:
            self._download_access_policy.require_customer_write_access(
                tenant_id=tenant_id,
                actor_email=actor_email,
            )
        return self._repository.get_document_diff(
            tenant_id=tenant_id,
            document_id=document_id,
            other_document_id=other_document_id,
        )

    def list_document_reviews(
        self,
        *,
        tenant_id: str,
        project_id: str,
        status: DocumentReviewStatus | str | None = None,
        limit: int = 50,
        offset: int = 0,
        actor_email: str | None = None,
    ) -> DocumentReviewPage:
        if self._download_access_policy is not None:
            self._download_access_policy.require_customer_write_access(
                tenant_id=tenant_id,
                actor_email=actor_email,
            )
        return self._repository.list_document_reviews(
            tenant_id=tenant_id,
            project_id=project_id,
            status=status,
            limit=limit,
            offset=offset,
        )

    def apply_document_review_action(
        self,
        *,
        tenant_id: str,
        review_id: str,
        action: DocumentReviewAction | str,
        actor_subject: str | None = None,
        note: str | None = None,
        actor_email: str | None = None,
    ) -> DocumentReviewDetail:
        if self._download_access_policy is not None:
            self._download_access_policy.require_customer_write_access(
                tenant_id=tenant_id,
                actor_email=actor_email,
            )
        detail = self._repository.apply_document_review_action(
            tenant_id=tenant_id,
            review_id=review_id,
            action=action,
            actor_subject=actor_subject,
            note=note,
        )
        approved_event_count = sum(
            1
            for event in detail.events
            if event.event_type is DocumentReviewEventType.APPROVED
        )
        if (
            approved_event_count == 1
            and detail.status is DocumentReviewStatus.APPROVED
            and self._notification_dispatcher is not None
            and self._project_repository is not None
        ):
            new_document = self._repository.get_document(
                tenant_id=tenant_id,
                document_id=detail.diff.new_document_id,
            )
            if (
                new_document is not None
                and new_document.document_type is DocumentType.TOR
            ):
                project = self._project_repository.get_project(
                    tenant_id=tenant_id,
                    project_id=detail.project_id,
                )
                if project is not None:
                    self._notification_dispatcher.dispatch(
                        tenant_id=tenant_id,
                        notification_type=NotificationType.TOR_CHANGED,
                        project_id=detail.project_id,
                        template_vars={
                            "project_name": project.project_name,
                            "organization": project.organization_name or "",
                        },
                    )
        return detail

    def get_download_url(
        self,
        *,
        tenant_id: str,
        document_id: str,
        expires_in: int = 300,
        actor_email: str | None = None,
    ) -> str:
        if self._download_access_policy is not None:
            self._download_access_policy.require_customer_read_access(
                tenant_id=tenant_id,
                actor_email=actor_email,
            )
        if self._entitlement_service is not None:
            self._entitlement_service.require_capability(
                tenant_id=tenant_id,
                capability="document_downloads",
            )
        return self._repository.get_download_url(
            tenant_id=tenant_id,
            document_id=document_id,
            expires_in=expires_in,
            enforce_verified=self.verified_artifact_serving_enforced,
        )

    def download_document(
        self,
        *,
        tenant_id: str,
        document_id: str,
        actor_email: str | None = None,
    ) -> DocumentContentResult:
        if self._download_access_policy is not None:
            self._download_access_policy.require_customer_read_access(
                tenant_id=tenant_id,
                actor_email=actor_email,
            )
        if self._entitlement_service is not None:
            self._entitlement_service.require_capability(
                tenant_id=tenant_id,
                capability="document_downloads",
            )
        if self.verified_artifact_serving_enforced:
            return self._repository.get_verified_document_content(
                tenant_id=tenant_id,
                document_id=document_id,
                enforce_verified=True,
            )
        return self._repository.get_document_content(
            tenant_id=tenant_id,
            document_id=document_id,
        )

    def iter_document_bytes(
        self,
        *,
        tenant_id: str,
        document_id: str,
        chunk_size: int | None = None,
        actor_email: str | None = None,
    ) -> DocumentContentStream:
        """Streaming variant of :meth:`download_document`.

        Performs the entitlement check and returns a chunk iterator over the
        document bytes plus the metadata needed to set response headers.
        ``chunk_size`` defaults to the artifact store layer's default.
        """
        if self._download_access_policy is not None:
            self._download_access_policy.require_customer_read_access(
                tenant_id=tenant_id,
                actor_email=actor_email,
            )
        if self._entitlement_service is not None:
            self._entitlement_service.require_capability(
                tenant_id=tenant_id,
                capability="document_downloads",
            )
        if self.verified_artifact_serving_enforced:
            verified = self._repository.get_verified_document_content(
                tenant_id=tenant_id,
                document_id=document_id,
                enforce_verified=True,
            )
            step = chunk_size if chunk_size is not None and chunk_size > 0 else 65_536

            def _verified_chunks():
                data = verified.file_bytes
                for offset in range(0, len(data), step):
                    yield data[offset : offset + step]

            return DocumentContentStream(
                document=verified.document,
                chunks=_verified_chunks(),
                content_type=verified.content_type,
            )
        if chunk_size is None:
            return self._repository.iter_document_bytes(
                tenant_id=tenant_id,
                document_id=document_id,
            )
        return self._repository.iter_document_bytes(
            tenant_id=tenant_id,
            document_id=document_id,
            chunk_size=chunk_size,
        )

    def get_document_metadata(
        self,
        *,
        tenant_id: str,
        document_id: str,
        actor_email: str | None = None,
    ) -> DocumentRecord:
        """Return document metadata after the entitlement check.

        Used by the download route to short-circuit ``If-None-Match`` requests
        without ever fetching the artifact bytes when serving enforcement is
        explicitly disabled via rollback.
        """
        if self._download_access_policy is not None:
            self._download_access_policy.require_customer_read_access(
                tenant_id=tenant_id,
                actor_email=actor_email,
            )
        if self._entitlement_service is not None:
            self._entitlement_service.require_capability(
                tenant_id=tenant_id,
                capability="document_downloads",
            )
        document = self._repository.get_document(
            tenant_id=tenant_id, document_id=document_id
        )
        if document is None:
            raise KeyError(document_id)
        return document

    def get_document_download_link(
        self,
        *,
        tenant_id: str,
        document_id: str,
        expires_in: int = 300,
        actor_email: str | None = None,
    ) -> DocumentDownloadLink:
        """Resolve a browser-usable download link for ``document_id``.

        While ``EGP_VERIFIED_ARTIFACT_SERVING_ENFORCED`` is enabled, verifies
        the document status and stored bytes and always returns a proxied link
        (``url=None``) so external direct links cannot bypass verification.
        When rolled back (``false``), restores legacy direct external URLs.
        """
        if self._download_access_policy is not None:
            self._download_access_policy.require_customer_read_access(
                tenant_id=tenant_id,
                actor_email=actor_email,
            )
        if self._entitlement_service is not None:
            self._entitlement_service.require_capability(
                tenant_id=tenant_id,
                capability="document_downloads",
            )
        if self.verified_artifact_serving_enforced:
            verified = self._repository.get_verified_document_content(
                tenant_id=tenant_id,
                document_id=document_id,
                enforce_verified=True,
            )
            document = verified.document
            return DocumentDownloadLink(
                url=None,
                filename=document.file_name,
                size_bytes=document.size_bytes
                if document.size_bytes is not None
                else len(verified.file_bytes),
                sha256=document.sha256,
            )

        document = self._repository.get_document(
            tenant_id=tenant_id, document_id=document_id
        )
        if document is None:
            raise KeyError(document_id)

        signed_url: str | None = None
        if document.storage_key.startswith(EXTERNAL_DIRECT_DOWNLOAD_PREFIXES):
            try:
                candidate = self._repository.get_download_url(
                    tenant_id=tenant_id,
                    document_id=document_id,
                    expires_in=expires_in,
                    enforce_verified=False,
                )
            except Exception:  # noqa: BLE001 - fall back to proxy on any resolver error
                signed_url = None
            else:
                signed_url = (
                    candidate
                    if isinstance(candidate, str)
                    and (
                        candidate.startswith("https://")
                        or candidate.startswith("http://")
                    )
                    else None
                )

        return DocumentDownloadLink(
            url=signed_url,
            filename=document.file_name,
            size_bytes=document.size_bytes or 0,
            sha256=document.sha256,
        )
