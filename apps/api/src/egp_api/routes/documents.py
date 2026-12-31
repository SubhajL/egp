"""Document routes for the minimal Phase 1 API slice."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from egp_api.auth import (
    require_authenticated_role,
    require_run_operator_role,
    resolve_request_tenant_id,
)
from egp_api.config import (
    canonicalize_forwarded_host,
    get_canonical_api_base_url,
    get_trusted_forwarded_hosts,
)
from egp_api.services.entitlement_service import EntitlementError
from egp_db.repositories.document_models import DocumentArtifactUnverifiedError
from egp_db.repositories.document_persistence import ProjectNotFoundError
from egp_db.repositories.document_repo import (
    DocumentArtifactReadError,
    DocumentDiffRecord,
    DocumentRecord,
    DocumentReviewDetail,
    DocumentReviewEventRecord,
    DocumentReviewPage,
    StoreDocumentResult,
)
from egp_document_classifier.artifact_validation import (
    ArtifactValidationError,
    DEFAULT_POLICY,
)
from egp_domain.document_ingest import (
    DocumentCaptureStatusSnapshot,
    DocumentDownloadLink,
    DocumentIngestService,
)
from egp_shared_types.enums import DocumentReviewAction, DocumentReviewStatus

_DOWNLOAD_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; sandbox",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
}


router = APIRouter(prefix="/v1/documents", tags=["documents"])


_MAX_BASE64_REQUEST_CHARS = (
    ((DEFAULT_POLICY.max_input_bytes + 2) // 3) * 4
    + ((((DEFAULT_POLICY.max_input_bytes + 2) // 3) * 4) // 32)
    + 64
)


class DocumentIngestRequest(BaseModel):
    tenant_id: str | None = None
    project_id: str = Field(min_length=1)
    file_name: str = Field(min_length=1)
    content_base64: str = Field(min_length=1, max_length=_MAX_BASE64_REQUEST_CHARS)
    source_label: str = ""
    source_status_text: str = ""
    source_page_text: str = ""


class DocumentResponse(BaseModel):
    id: str
    project_id: str
    file_name: str
    sha256: str
    storage_key: str
    document_type: str
    document_phase: str
    source_label: str
    source_status_text: str
    size_bytes: int
    is_current: bool
    supersedes_document_id: str | None
    created_at: str


class DocumentDiffResponse(BaseModel):
    id: str
    project_id: str
    old_document_id: str
    new_document_id: str
    diff_type: str
    summary_json: dict[str, object] | None
    created_at: str


class StoreDocumentResponse(BaseModel):
    created: bool
    document: DocumentResponse
    diff_records: list[DocumentDiffResponse]


class DocumentCaptureStatusResponse(BaseModel):
    status: str
    reason: str | None
    doc_count: int
    attempted_at: str


class ListDocumentsResponse(BaseModel):
    documents: list[DocumentResponse]
    capture_status: DocumentCaptureStatusResponse | None = None


class ListDocumentDiffsResponse(BaseModel):
    diffs: list[DocumentDiffResponse]


class DocumentDiffDetailResponse(BaseModel):
    diff: DocumentDiffResponse


class DocumentReviewEventResponse(BaseModel):
    id: str
    review_id: str
    document_diff_id: str
    event_type: str
    actor_subject: str | None
    note: str | None
    from_status: str | None
    to_status: str | None
    created_at: str


class DocumentReviewResponse(BaseModel):
    id: str
    project_id: str
    document_diff_id: str
    status: str
    resolved_at: str | None
    created_at: str
    updated_at: str
    diff: DocumentDiffResponse
    events: list[DocumentReviewEventResponse]


class ListDocumentReviewsResponse(BaseModel):
    reviews: list[DocumentReviewResponse]
    total: int
    limit: int
    offset: int


class ApplyDocumentReviewActionRequest(BaseModel):
    tenant_id: str | None = None
    action: DocumentReviewAction
    note: str | None = None


class DocumentDownloadLinkResponse(BaseModel):
    url: str
    filename: str
    direct: bool
    size_bytes: int
    sha256: str


class DocumentReviewActionResponse(BaseModel):
    review: DocumentReviewResponse


def _service_from_request(request: Request) -> DocumentIngestService:
    return request.app.state.document_ingest_service


def _actor_subject_from_request(request: Request) -> str:
    auth_context = getattr(request.state, "auth_context", None)
    if auth_context is not None and getattr(auth_context, "subject", None):
        return str(auth_context.subject)
    return "manual-operator"


def _actor_email_from_request(request: Request) -> str | None:
    auth_context = getattr(request.state, "auth_context", None)
    if auth_context is not None and getattr(auth_context, "email", None):
        return str(auth_context.email)
    return None


def _serialize_document(document: DocumentRecord) -> DocumentResponse:
    return DocumentResponse(
        id=document.id,
        project_id=document.project_id,
        file_name=document.file_name,
        sha256=document.sha256,
        storage_key=document.storage_key,
        document_type=document.document_type.value,
        document_phase=document.document_phase.value,
        source_label=document.source_label,
        source_status_text=document.source_status_text,
        size_bytes=document.size_bytes,
        is_current=document.is_current,
        supersedes_document_id=document.supersedes_document_id,
        created_at=document.created_at,
    )


def _serialize_diff(diff_record: DocumentDiffRecord) -> DocumentDiffResponse:
    return DocumentDiffResponse(
        id=diff_record.id,
        project_id=diff_record.project_id,
        old_document_id=diff_record.old_document_id,
        new_document_id=diff_record.new_document_id,
        diff_type=diff_record.diff_type,
        summary_json=diff_record.summary_json,
        created_at=diff_record.created_at,
    )


def _serialize_store_result(result: StoreDocumentResult) -> StoreDocumentResponse:
    return StoreDocumentResponse(
        created=result.created,
        document=_serialize_document(result.document),
        diff_records=[_serialize_diff(diff_record) for diff_record in result.diff_records],
    )


def _serialize_capture_status(
    snapshot: DocumentCaptureStatusSnapshot | None,
) -> DocumentCaptureStatusResponse | None:
    if snapshot is None:
        return None
    return DocumentCaptureStatusResponse(
        status=snapshot.status,
        reason=snapshot.reason,
        doc_count=snapshot.doc_count,
        attempted_at=snapshot.attempted_at,
    )


def _serialize_review_event(event: DocumentReviewEventRecord) -> DocumentReviewEventResponse:
    return DocumentReviewEventResponse(
        id=event.id,
        review_id=event.review_id,
        document_diff_id=event.document_diff_id,
        event_type=event.event_type.value,
        actor_subject=event.actor_subject,
        note=event.note,
        from_status=event.from_status.value if event.from_status is not None else None,
        to_status=event.to_status.value if event.to_status is not None else None,
        created_at=event.created_at,
    )


def _serialize_review(review: DocumentReviewDetail) -> DocumentReviewResponse:
    return DocumentReviewResponse(
        id=review.id,
        project_id=review.project_id,
        document_diff_id=review.document_diff_id,
        status=review.status.value,
        resolved_at=review.resolved_at,
        created_at=review.created_at,
        updated_at=review.updated_at,
        diff=_serialize_diff(review.diff),
        events=[_serialize_review_event(event) for event in review.events],
    )


def _serialize_review_page(page: DocumentReviewPage) -> ListDocumentReviewsResponse:
    return ListDocumentReviewsResponse(
        reviews=[_serialize_review(review) for review in page.reviews],
        total=page.total,
        limit=page.limit,
        offset=page.offset,
    )


def _build_content_disposition(file_name: str) -> str:
    raw = str(file_name or "")
    cleaned = "".join(
        ch for ch in raw if ord(ch) >= 0x20 and ord(ch) != 0x7F and not (0x80 <= ord(ch) <= 0x9F)
    )
    normalized_file_name = Path(cleaned.replace("\\", "/")).name.strip() if cleaned.strip() else ""
    if not normalized_file_name or normalized_file_name in {".", ".."}:
        normalized_file_name = "document.bin"
    safe_ascii = normalized_file_name.encode("ascii", errors="ignore").decode("ascii").strip()
    safe_ascii = safe_ascii.replace("\\", "_").replace('"', "_").replace("/", "_")
    safe_ascii = " ".join(safe_ascii.split()).strip().rstrip(".")
    if not safe_ascii or safe_ascii.startswith("."):
        suffix = "".join(Path(normalized_file_name).suffixes)
        safe_suffix = suffix.encode("ascii", errors="ignore").decode("ascii").strip()
        safe_suffix = safe_suffix.replace("\\", "_").replace('"', "_").replace("/", "_")
        if safe_suffix and not safe_suffix.startswith("."):
            safe_suffix = f".{safe_suffix}"
        safe_ascii = f"document{safe_suffix or '.bin'}"
    return f"attachment; filename=\"{safe_ascii}\"; filename*=UTF-8''{quote(normalized_file_name)}"


def _single_unambiguous_header_value(values: list[str]) -> tuple[bool, str | None]:
    """Return ``(ok, value)`` for a header that must be absent or a single unambiguous value."""

    if not values:
        return True, None
    if len(values) > 1:
        return False, None
    raw = values[0].strip()
    if not raw or "," in raw:
        return False, None
    return True, raw


def _host_matches_trusted_allowlist(
    canonical_host: str,
    *,
    scheme: str,
    trusted_hosts: frozenset[str],
) -> bool:
    for allowed_entry in trusted_hosts:
        normalized_entry = canonicalize_forwarded_host(allowed_entry, scheme=scheme)
        if normalized_entry == canonical_host:
            return True
    return False


def _resolve_trusted_forwarded_authority(
    request: Request,
    *,
    trusted_hosts: frozenset[str],
    canonical_scheme: str | None,
) -> tuple[str, str] | None:
    """Resolve an indivisible ``(scheme, host)`` override from forwarded headers.

    Returns ``None`` whenever the allowlist is empty, forwarding metadata is
    absent or partial (missing either ``X-Forwarded-Host`` or
    ``X-Forwarded-Proto``), any header is malformed/duplicate/comma-chained,
    the forwarded scheme downgrades a configured HTTPS canonical base URL, or
    the forwarded host is not explicitly allowlisted for that scheme.
    """

    fwd_host_values = request.headers.getlist("x-forwarded-host")
    fwd_proto_values = request.headers.getlist("x-forwarded-proto")
    if not fwd_host_values and not fwd_proto_values:
        return None
    if not trusted_hosts:
        return None
    if not fwd_host_values or not fwd_proto_values:
        return None

    host_ok, raw_fwd_host = _single_unambiguous_header_value(fwd_host_values)
    proto_ok, raw_fwd_proto = _single_unambiguous_header_value(fwd_proto_values)
    if not host_ok or not proto_ok or raw_fwd_host is None or raw_fwd_proto is None:
        return None

    normalized_proto = raw_fwd_proto.lower()
    if normalized_proto not in {"http", "https"}:
        return None
    if canonical_scheme == "https" and normalized_proto != "https":
        return None

    canonical_host = canonicalize_forwarded_host(raw_fwd_host, scheme=normalized_proto)
    if canonical_host is None or not _host_matches_trusted_allowlist(
        canonical_host,
        scheme=normalized_proto,
        trusted_hosts=trusted_hosts,
    ):
        return None
    return normalized_proto, canonical_host


def _build_proxy_download_url(request: Request, *, document_id: str) -> str:
    generated = str(request.url_for("download_document", document_id=document_id))
    parsed = urlsplit(generated)

    raw_trusted = getattr(request.app.state, "trusted_forwarded_hosts", None)
    trusted_hosts = frozenset(get_trusted_forwarded_hosts() if raw_trusted is None else raw_trusted)
    canonical_api_base = getattr(request.app.state, "canonical_api_base_url", None)
    if canonical_api_base is None:
        canonical_api_base = get_canonical_api_base_url()

    canonical_parsed = urlsplit(canonical_api_base) if canonical_api_base else None
    has_forwarding_headers = bool(
        request.headers.getlist("x-forwarded-host") or request.headers.getlist("x-forwarded-proto")
    )
    forwarded = _resolve_trusted_forwarded_authority(
        request,
        trusted_hosts=trusted_hosts,
        canonical_scheme=canonical_parsed.scheme if canonical_parsed is not None else None,
    )
    if forwarded is not None:
        scheme, host = forwarded
        return urlunsplit((scheme, host, parsed.path, parsed.query, parsed.fragment))

    if canonical_parsed is not None:
        return urlunsplit(
            (
                canonical_parsed.scheme,
                canonical_parsed.netloc,
                parsed.path,
                parsed.query,
                parsed.fragment,
            )
        )

    if has_forwarding_headers:
        return urlunsplit(("", "", parsed.path, parsed.query, parsed.fragment))

    validated_request_host = canonicalize_forwarded_host(parsed.netloc, scheme=parsed.scheme)
    if (
        trusted_hosts
        and validated_request_host is not None
        and _host_matches_trusted_allowlist(
            validated_request_host,
            scheme=parsed.scheme,
            trusted_hosts=trusted_hosts,
        )
    ):
        return urlunsplit(
            (parsed.scheme, validated_request_host, parsed.path, parsed.query, parsed.fragment)
        )
    return urlunsplit(("", "", parsed.path, parsed.query, parsed.fragment))


@router.post(
    "/ingest",
    response_model=StoreDocumentResponse,
    dependencies=[Depends(require_run_operator_role)],
)
def ingest_document(payload: DocumentIngestRequest, request: Request, response: Response):
    service = _service_from_request(request)
    resolved_tenant_id = resolve_request_tenant_id(request, payload.tenant_id)
    try:
        auth_context = getattr(request.state, "auth_context", None)
        if auth_context is not None:
            project = request.app.state.project_repository.get_project(
                tenant_id=resolved_tenant_id,
                project_id=payload.project_id,
            )
            if project is None:
                raise HTTPException(status_code=404, detail="project not found")
        result = service.ingest_document(
            tenant_id=resolved_tenant_id,
            project_id=payload.project_id,
            file_name=payload.file_name,
            content_base64=payload.content_base64,
            source_label=payload.source_label,
            source_status_text=payload.source_status_text,
            source_page_text=payload.source_page_text,
            actor_subject=_actor_subject_from_request(request),
            actor_email=_actor_email_from_request(request),
        )
    except ProjectNotFoundError as exc:
        raise HTTPException(status_code=404, detail="project not found") from exc
    except (ArtifactValidationError, DocumentArtifactUnverifiedError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    response.status_code = status.HTTP_201_CREATED if result.created else status.HTTP_200_OK
    return _serialize_store_result(result)


@router.get(
    "/projects/{project_id}",
    response_model=ListDocumentsResponse,
    dependencies=[Depends(require_authenticated_role)],
)
def list_documents(
    project_id: str, request: Request, tenant_id: str | None = None
) -> ListDocumentsResponse:
    service = _service_from_request(request)
    resolved_tenant_id = resolve_request_tenant_id(request, tenant_id)
    result = service.list_documents_with_capture_status(
        tenant_id=resolved_tenant_id,
        project_id=project_id,
        actor_email=_actor_email_from_request(request),
    )
    return ListDocumentsResponse(
        documents=[_serialize_document(document) for document in result.documents],
        capture_status=_serialize_capture_status(result.capture_status),
    )


@router.get(
    "/projects/{project_id}/diffs",
    response_model=ListDocumentDiffsResponse,
    dependencies=[Depends(require_authenticated_role)],
)
def list_document_diffs(
    project_id: str, request: Request, tenant_id: str | None = None
) -> ListDocumentDiffsResponse:
    service = _service_from_request(request)
    resolved_tenant_id = resolve_request_tenant_id(request, tenant_id)
    diffs = service.list_document_diffs(
        tenant_id=resolved_tenant_id,
        project_id=project_id,
        actor_email=_actor_email_from_request(request),
    )
    return ListDocumentDiffsResponse(diffs=[_serialize_diff(diff_record) for diff_record in diffs])


@router.get(
    "/{document_id}/diff/{other_document_id}",
    response_model=DocumentDiffDetailResponse,
    dependencies=[Depends(require_authenticated_role)],
)
def get_document_diff(
    document_id: str,
    other_document_id: str,
    request: Request,
    tenant_id: str | None = None,
) -> DocumentDiffDetailResponse:
    service = _service_from_request(request)
    resolved_tenant_id = resolve_request_tenant_id(request, tenant_id)
    diff = service.get_document_diff(
        tenant_id=resolved_tenant_id,
        document_id=document_id,
        other_document_id=other_document_id,
        actor_email=_actor_email_from_request(request),
    )
    if diff is None:
        raise HTTPException(status_code=404, detail="document diff not found")
    return DocumentDiffDetailResponse(diff=_serialize_diff(diff))


@router.get(
    "/projects/{project_id}/reviews",
    response_model=ListDocumentReviewsResponse,
    dependencies=[Depends(require_authenticated_role)],
)
def list_document_reviews(
    project_id: str,
    request: Request,
    tenant_id: str | None = None,
    status_filter: DocumentReviewStatus | None = Query(default=None, alias="status"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> ListDocumentReviewsResponse:
    service = _service_from_request(request)
    resolved_tenant_id = resolve_request_tenant_id(request, tenant_id)
    try:
        page = service.list_document_reviews(
            tenant_id=resolved_tenant_id,
            project_id=project_id,
            status=status_filter,
            limit=limit,
            offset=offset,
            actor_email=_actor_email_from_request(request),
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _serialize_review_page(page)


@router.post(
    "/reviews/{review_id}/actions",
    response_model=DocumentReviewActionResponse,
    dependencies=[Depends(require_run_operator_role)],
)
def apply_document_review_action(
    review_id: str,
    payload: ApplyDocumentReviewActionRequest,
    request: Request,
) -> DocumentReviewActionResponse:
    service = _service_from_request(request)
    resolved_tenant_id = resolve_request_tenant_id(request, payload.tenant_id)
    try:
        review = service.apply_document_review_action(
            tenant_id=resolved_tenant_id,
            review_id=review_id,
            action=payload.action,
            actor_subject=_actor_subject_from_request(request),
            note=payload.note,
            actor_email=_actor_email_from_request(request),
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="document review not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return DocumentReviewActionResponse(review=_serialize_review(review))


def _matches_etag(if_none_match: str | None, sha256: str) -> bool:
    """Return True when an ``If-None-Match`` header matches our document ETag.

    Tolerates the weak validator prefix (``W/"..."``), bare hashes, and the
    multi-tag form (``"a", "b", *``). Comparison is case-sensitive on the hash
    body itself but tolerant of surrounding quotes/whitespace.
    """
    if not if_none_match or not sha256:
        return False
    target = sha256.strip()
    for raw in if_none_match.split(","):
        candidate = raw.strip()
        if not candidate:
            continue
        if candidate == "*":
            return True
        if candidate.startswith("W/"):
            candidate = candidate[2:].strip()
        if candidate.startswith('"') and candidate.endswith('"') and len(candidate) >= 2:
            candidate = candidate[1:-1]
        if candidate == target:
            return True
    return False


@router.get(
    "/{document_id}/download",
    dependencies=[Depends(require_authenticated_role)],
)
async def download_document(
    document_id: str,
    request: Request,
    tenant_id: str | None = None,
    expires_in: int = 300,
) -> Response:
    del expires_in
    service = _service_from_request(request)
    resolved_tenant_id = resolve_request_tenant_id(request, tenant_id)

    cache_control = "private, max-age=0, must-revalidate"
    if_none_match = request.headers.get("if-none-match")

    if service.verified_artifact_serving_enforced:
        # C1-E (B22, B24): verify stored artifact status and exact bytes ONCE
        # before honoring If-None-Match 304 or sending the verified buffer.
        try:
            content = await run_in_threadpool(
                service.download_document,
                tenant_id=resolved_tenant_id,
                document_id=document_id,
                actor_email=_actor_email_from_request(request),
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="document not found") from exc
        except EntitlementError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except (
            DocumentArtifactUnverifiedError,
            DocumentArtifactReadError,
            ArtifactValidationError,
            ValueError,
        ) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        etag_value = f'"{content.document.sha256}"'
        if _matches_etag(if_none_match, content.document.sha256):
            return Response(
                status_code=status.HTTP_304_NOT_MODIFIED,
                headers={
                    "ETag": etag_value,
                    "Cache-Control": cache_control,
                    **_DOWNLOAD_SECURITY_HEADERS,
                },
            )
        headers = {
            "Content-Disposition": _build_content_disposition(content.document.file_name),
            "Content-Length": str(len(content.file_bytes)),
            "Cache-Control": cache_control,
            "ETag": etag_value,
            **_DOWNLOAD_SECURITY_HEADERS,
        }
        return Response(
            content=content.file_bytes,
            media_type=content.content_type,
            headers=headers,
        )

    # Legacy rollback path (EGP_VERIFIED_ARTIFACT_SERVING_ENFORCED=false):
    # cheap metadata-only lookup so If-None-Match short-circuits before read.
    try:
        document = await run_in_threadpool(
            service.get_document_metadata,
            tenant_id=resolved_tenant_id,
            document_id=document_id,
            actor_email=_actor_email_from_request(request),
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="document not found") from exc
    except EntitlementError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    etag_value = f'"{document.sha256}"'
    if _matches_etag(if_none_match, document.sha256):
        return Response(
            status_code=status.HTTP_304_NOT_MODIFIED,
            headers={
                "ETag": etag_value,
                "Cache-Control": cache_control,
                **_DOWNLOAD_SECURITY_HEADERS,
            },
        )

    try:
        stream = await run_in_threadpool(
            service.iter_document_bytes,
            tenant_id=resolved_tenant_id,
            document_id=document_id,
            actor_email=_actor_email_from_request(request),
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="document not found") from exc
    except EntitlementError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except (DocumentArtifactUnverifiedError, DocumentArtifactReadError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    headers = {
        "Content-Disposition": _build_content_disposition(stream.document.file_name),
        "Cache-Control": cache_control,
        "ETag": etag_value,
        **_DOWNLOAD_SECURITY_HEADERS,
    }
    if stream.document.size_bytes and stream.document.size_bytes > 0:
        headers["Content-Length"] = str(stream.document.size_bytes)
    return StreamingResponse(
        stream.chunks,
        media_type=stream.content_type,
        headers=headers,
    )


@router.get(
    "/{document_id}/download-link",
    response_model=DocumentDownloadLinkResponse,
    dependencies=[Depends(require_authenticated_role)],
)
def get_document_download_link(
    document_id: str,
    request: Request,
    tenant_id: str | None = None,
    expires_in: int = Query(300, ge=30, le=3600),
) -> DocumentDownloadLinkResponse:
    """Resolve the URL the browser should hit to download a document.

    Managed stores (local, Supabase, S3/R2) fall back to the API's own
    ``/download`` route so missing artifacts surface as structured API errors
    instead of raw object-store XML. Prefixed external tenant providers may
    still return direct, time-limited URLs when the repository can mint them.

    The response shape lets the frontend always do the same thing: navigate
    to ``url`` (e.g. via ``<a href={url} download>``) and let the browser
    handle streaming + native progress UI, instead of buffering the entire
    file in JavaScript.
    """
    service = _service_from_request(request)
    resolved_tenant_id = resolve_request_tenant_id(request, tenant_id)
    try:
        link: DocumentDownloadLink = service.get_document_download_link(
            tenant_id=resolved_tenant_id,
            document_id=document_id,
            expires_in=expires_in,
            actor_email=_actor_email_from_request(request),
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="document not found") from exc
    except EntitlementError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except (
        DocumentArtifactUnverifiedError,
        DocumentArtifactReadError,
        ArtifactValidationError,
        ValueError,
    ) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    if link.url is not None:
        return DocumentDownloadLinkResponse(
            url=link.url,
            filename=link.filename,
            direct=True,
            size_bytes=link.size_bytes,
            sha256=link.sha256,
        )
    proxy_url = _build_proxy_download_url(request, document_id=document_id)
    return DocumentDownloadLinkResponse(
        url=proxy_url,
        filename=link.filename,
        direct=False,
        size_bytes=link.size_bytes,
        sha256=link.sha256,
    )
