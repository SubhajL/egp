"""Browser-driven document download extraction for worker workflows."""

from __future__ import annotations

import base64
import contextvars
import inspect
import logging
import re
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, unquote, urljoin, urlparse

from egp_crawler_core.document_collection import (
    CapturedArtifact,
    DocumentCollectionResult,
    DocumentTargetOutcome,
    _safe_truncate_at_token_boundary,
    sanitize_provenance_text,
)
from egp_crawler_core.download_observation import (
    MAX_ACQUISITION_ATTEMPTS,
    MAX_DOWNLOAD_REDIRECTS,
    MAX_MODAL_NESTING_DEPTH,
    AcquisitionBudget,
    AcquisitionCancelledError,
    AcquisitionDeadlineExceededError,
    AttemptIdentity,
    ChannelObservation,
    ChannelResolution,
    DownloadAcquisitionError,
    resolve_attempt_observations,
    sanitize_evidence_text,
    sanitize_url_for_log,
    typed_failure_reason,
)
from egp_crawler_core.rate_limiter import (
    CircuitOpenError,
    exponential_backoff_delay,
    get_default_rate_limiter,
)
from egp_document_classifier import (
    classify_document,
    has_draft_tor_markers,
    has_invitation_markers,
    has_mid_price_markers,
    has_public_hearing_markers,
    has_tor_markers,
)
from egp_document_classifier.artifact_validation import (
    DEFAULT_POLICY,
    ArtifactValidationError,
    ArtifactValidationPolicy,
    validate_artifact,
)
from egp_db.google_drive import GoogleDriveOAuthConfig
from egp_db.onedrive import OneDriveOAuthConfig
from egp_shared_types.enums import DocumentType, ProjectState

try:
    from playwright.sync_api import TimeoutError as PlaywrightTimeout
except (
    ModuleNotFoundError
):  # pragma: no cover - exercised in CI import environments without Playwright

    class PlaywrightTimeout(Exception):
        pass


from .browser_site_state import clear_site_error_toast
from .workflows.document_ingest import (
    execute_captured_documents,
    ingest_document_artifact,
)

_DEFAULT_INGEST_DOCUMENT_ARTIFACT = ingest_document_artifact

logger = logging.getLogger(__name__)

DOCS_TO_DOWNLOAD = [
    "ประกาศเชิญชวน",
    "ประกาศราคากลาง",
    "สรุปข้อมูลการเสนอราคา",
    "ร่างเอกสารประกวดราคา",
    "เอกสารประกวดราคา",
]
DETAIL_PAGE_LINK_FALLBACK_TERMS = (
    "แผนการจัดซื้อ",
    "procurement plan",
    "showhtmlfile",
)
TOR_DOC_MATCH_TERMS = [
    "ร่างขอบเขตของงาน",
    "ร่างเอกสารประกวดราคา",
    "เอกสารประกวดราคา",
    "terms of reference",
    "tor",
]
DRAFT_TOR_DOC_MATCH_TERMS = [
    "ร่างขอบเขตของงาน",
    "ร่างเอกสารประกวดราคา",
    "draft tor",
    "draft terms of reference",
]
ALLOWED_DOWNLOAD_HOST_SUFFIXES = ("gprocurement.go.th",)
DOWNLOAD_TIMEOUT = 30_000
SUBPAGE_DOWNLOAD_TIMEOUT = 90_000
DOWNLOAD_EVENT_TIMEOUT = 15_000
DOWNLOAD_CLICK_RETRIES = 2
TOAST_RECOVERY_RETRIES = 2
IMMEDIATE_MODAL_CHECK_TIMEOUT_S = 1.0
DEFAULT_COLLECTION_TIMEOUT_S = 180.0
CO_ARRIVAL_SETTLE_S = 0.25
MODAL_CO_ARRIVAL_SETTLE_S = 0.15
POPUP_DOWNLOAD_SETTLE_S = 0.5
EVENT_POLL_INTERVAL_S = 0.05
QUIESCENCE_POLL_TIMEOUT_S = 0.5
_MAX_BASE64_INPUT_CHARS = ((DEFAULT_POLICY.max_input_bytes + 2) // 3) * 4
NEW_PAGE_ACTIONABLE_TIMEOUT_S = 4.0
NEW_PAGE_ACTIONABLE_POLL_INTERVAL_S = 0.25
_REPO_ROOT_DIR = (
    Path(__file__).resolve().parents[4] if len(Path(__file__).resolve().parents) > 4 else None
)
_UNSAFE_TEMP_DIR_MARKERS = ("onedrive", "dropbox", "google drive", "icloud")
SYSTEM_MODAL_SELECTORS = ".modal.show, .modal.fade.show, .swal2-popup, [role='dialog']"
MISSING_FILE_MODAL_MARKERS = (
    "E4514",
    "ค้นหาไฟล์เอกสารไม่พบ",
    "ไม่พบไฟล์ในโครงการนี้",
)


class KnownMissingFileModal(Exception):
    """Raised when e-GP reports a deterministic missing source document."""


class _TargetDownloadResult(list[dict[str, object]]):
    """Internal helper carrying target presence, stable child outcomes, and per-child failures."""

    def __init__(
        self,
        documents=(),
        *,
        target_present: bool = False,
        outcome_status: str | None = None,
        outcome_reason: str | None = None,
        child_failures: list[tuple[str, str]] | None = None,
        child_failure_keys: list[tuple[str, str, str]] | None = None,
        child_obligation_keys: list[str] | None = None,
        dispatched: bool = False,
    ) -> None:
        super().__init__(documents)
        self.target_present = target_present
        self.outcome_status = outcome_status
        self.outcome_reason = outcome_reason
        self.child_failures: list[tuple[str, str]] = list(child_failures or [])
        self.child_failure_keys: list[tuple[str, str, str]] = list(child_failure_keys or [])
        self.child_obligation_keys: list[str] = list(child_obligation_keys or [])
        self.dispatched = dispatched


def _target_download_result(
    documents,
    *,
    target_present: bool,
    outcome_status: str | None = None,
    outcome_reason: str | None = None,
    child_failures: list[tuple[str, str]] | None = None,
    child_failure_keys: list[tuple[str, str, str]] | None = None,
    child_obligation_keys: list[str] | None = None,
    dispatched: bool = False,
) -> _TargetDownloadResult:
    if isinstance(documents, _TargetDownloadResult):
        merged_failures = list(documents.child_failures)
        if child_failures:
            merged_failures.extend(child_failures)
        merged_failure_keys = list(documents.child_failure_keys)
        if child_failure_keys:
            merged_failure_keys.extend(child_failure_keys)
        merged_obligation_keys = (
            list(child_obligation_keys)
            if child_obligation_keys is not None
            else list(documents.child_obligation_keys)
        )
        return _TargetDownloadResult(
            documents,
            target_present=target_present or documents.target_present,
            outcome_status=outcome_status or documents.outcome_status,
            outcome_reason=outcome_reason or documents.outcome_reason,
            child_failures=merged_failures,
            child_failure_keys=merged_failure_keys,
            child_obligation_keys=merged_obligation_keys,
            dispatched=dispatched or documents.dispatched,
        )
    return _TargetDownloadResult(
        documents,
        target_present=target_present,
        outcome_status=outcome_status,
        outcome_reason=outcome_reason,
        child_failures=child_failures,
        child_failure_keys=child_failure_keys,
        child_obligation_keys=child_obligation_keys,
        dispatched=dispatched,
    )


def _document_validation_reason(exc: BaseException) -> str:
    return typed_failure_reason(exc)


def _effective_validation_policy(
    budget: AcquisitionBudget | None = None,
) -> ArtifactValidationPolicy:
    if budget is None:
        return DEFAULT_POLICY
    remaining = budget.remaining_seconds()
    if remaining >= DEFAULT_POLICY.wall_seconds:
        return DEFAULT_POLICY
    bounded_wall = max(0.25, remaining)
    return ArtifactValidationPolicy(
        max_input_bytes=DEFAULT_POLICY.max_input_bytes,
        max_entries=DEFAULT_POLICY.max_entries,
        max_member_bytes=DEFAULT_POLICY.max_member_bytes,
        max_expanded_bytes=DEFAULT_POLICY.max_expanded_bytes,
        max_compression_ratio=DEFAULT_POLICY.max_compression_ratio,
        wall_seconds=bounded_wall,
        cpu_seconds=DEFAULT_POLICY.cpu_seconds,
        max_memory_bytes=DEFAULT_POLICY.max_memory_bytes,
        max_pdf_pages=DEFAULT_POLICY.max_pdf_pages,
    )


def _semantic_type_markers_for_scope(text: str) -> frozenset[str]:
    types: set[str] = set()
    if has_tor_markers(text):
        types.add("tor")
    if has_mid_price_markers(text):
        types.add("mid_price")
    if has_invitation_markers(text):
        types.add("invitation")
    return frozenset(types)


_CANONICAL_SCOPE_MARKERS: tuple[tuple[str, str], ...] = (
    ("tor", "เอกสารประกวดราคา"),
    ("mid_price", "ประกาศราคากลาง"),
    ("invitation", "ประกาศเชิญชวน"),
)


def _missing_scope_markers(
    text: str,
    *,
    required_types: frozenset[str],
    require_draft_signal: bool,
) -> list[str]:
    present_types = _semantic_type_markers_for_scope(text)
    present_draft = has_draft_tor_markers(text) or has_public_hearing_markers(text)
    missing_tokens: list[str] = []
    for type_key, marker in _CANONICAL_SCOPE_MARKERS:
        if type_key in required_types and type_key not in present_types:
            if type_key == "tor" and require_draft_signal and not present_draft:
                missing_tokens.append("ร่างเอกสารประกวดราคา")
                present_draft = True
            else:
                missing_tokens.append(marker)
    if require_draft_signal and not present_draft:
        missing_tokens.append("รับฟังความคิดเห็น")
    return missing_tokens


def _preserve_scope_markers_within_limit(
    base: str,
    *,
    required_types: frozenset[str],
    require_draft_signal: bool,
    maximum: int,
) -> str:
    candidate = _safe_truncate_at_token_boundary(base, maximum)
    missing_tokens = _missing_scope_markers(
        candidate,
        required_types=required_types,
        require_draft_signal=require_draft_signal,
    )
    if not missing_tokens and _semantic_type_markers_for_scope(candidate) <= required_types:
        return candidate
    for _ in range(3):
        suffix = " / ".join(missing_tokens)
        if len(suffix) >= maximum:
            return _safe_truncate_at_token_boundary(suffix, maximum)
        prefix_budget = maximum - len(suffix) - (3 if suffix else 0)
        if prefix_budget <= 0:
            return suffix
        prefix = _safe_truncate_at_token_boundary(candidate, prefix_budget).rstrip(" /")
        assembled = f"{prefix} / {suffix}" if (prefix and suffix) else (suffix or prefix)
        still_missing = _missing_scope_markers(
            assembled,
            required_types=required_types,
            require_draft_signal=require_draft_signal,
        )
        if not still_missing and _semantic_type_markers_for_scope(assembled) <= required_types:
            return assembled[:maximum]
        if not still_missing:
            return suffix[:maximum] if suffix else ""
        missing_tokens = list(dict.fromkeys((*missing_tokens, *still_missing)))
    all_markers = _missing_scope_markers(
        "",
        required_types=required_types,
        require_draft_signal=require_draft_signal,
    )
    suffix = " / ".join(all_markers)
    prefix_budget = maximum - len(suffix) - (3 if suffix else 0)
    if prefix_budget <= 0:
        return _safe_truncate_at_token_boundary(suffix, maximum)
    prefix = _safe_truncate_at_token_boundary(candidate, prefix_budget).rstrip(" /")
    if prefix and not (_semantic_type_markers_for_scope(prefix) <= required_types):
        prefix = ""
    return (f"{prefix} / {suffix}" if (prefix and suffix) else (suffix or prefix))[:maximum]


def _merge_parent_section_label(existing: str, candidate: str, *, maximum: int = 256) -> str:
    full_existing = sanitize_provenance_text(existing, maximum=None)
    full_candidate = sanitize_provenance_text(candidate, maximum=None)
    if not full_existing and not full_candidate:
        return ""
    existing_types = _semantic_type_markers_for_scope(full_existing)
    candidate_types = _semantic_type_markers_for_scope(full_candidate)
    existing_draft = has_draft_tor_markers(full_existing) or has_public_hearing_markers(
        full_existing
    )
    candidate_draft = has_draft_tor_markers(full_candidate) or has_public_hearing_markers(
        full_candidate
    )
    cleaned_existing = (
        full_existing
        if len(full_existing) <= maximum
        else _preserve_scope_markers_within_limit(
            full_existing,
            required_types=existing_types,
            require_draft_signal=existing_draft,
            maximum=maximum,
        )
    )
    cleaned_candidate = (
        full_candidate
        if len(full_candidate) <= maximum
        else _preserve_scope_markers_within_limit(
            full_candidate,
            required_types=candidate_types,
            require_draft_signal=candidate_draft,
            maximum=maximum,
        )
    )
    if not cleaned_existing:
        return cleaned_candidate
    if not cleaned_candidate:
        return cleaned_existing
    if cleaned_candidate.casefold() in cleaned_existing.casefold() and (
        candidate_types.issubset(existing_types) and (not candidate_draft or existing_draft)
    ):
        return cleaned_existing
    if not existing_types and candidate_types and not existing_draft:
        return cleaned_candidate
    if (candidate_types and candidate_types != existing_types) or (
        candidate_draft and not existing_draft
    ):
        combined = f"{cleaned_existing} / {cleaned_candidate}"
        if len(combined) <= maximum:
            return combined
        half = max(16, (maximum - 3) // 2)
        truncated = (
            f"{_safe_truncate_at_token_boundary(cleaned_existing, half).rstrip(' /')} / "
            f"{_safe_truncate_at_token_boundary(cleaned_candidate, half).rstrip(' /')}"
        )
        return _preserve_scope_markers_within_limit(
            truncated,
            required_types=existing_types | candidate_types,
            require_draft_signal=existing_draft or candidate_draft,
            maximum=maximum,
        )
    return cleaned_existing


def _derive_observed_phase_context(text: str | None, *, inherited: str = "unknown") -> str:
    base = str(inherited or "unknown").strip().casefold()
    if base not in {"draft", "final", "unknown", "conflicting"}:
        base = "unknown"
    if base == "conflicting":
        return "conflicting"
    candidate = str(text or "").strip()
    if not candidate:
        return base
    if has_draft_tor_markers(candidate) or has_public_hearing_markers(candidate):
        local = "draft"
    elif has_tor_markers(candidate):
        local = "final"
    else:
        local = "unknown"
    if local == "unknown":
        return base
    if base == "unknown":
        return local
    if base != local:
        return "conflicting"
    return base


def _with_scoped_provenance(
    document_context: dict[str, object] | None,
    *,
    parent_section_label: str | None = None,
    source_target_key: str | None = None,
    observed_phase_context: str | None = None,
    original_file_name: str | None = None,
) -> dict[str, object]:
    scoped = dict(document_context or {})
    if parent_section_label is not None:
        cleaned_parent = sanitize_provenance_text(parent_section_label, maximum=256)
        if cleaned_parent:
            scoped["parent_section_label"] = cleaned_parent
    if source_target_key is not None:
        cleaned_target = sanitize_provenance_text(source_target_key, maximum=128)
        if cleaned_target:
            scoped["source_target_key"] = cleaned_target
    if observed_phase_context is not None:
        normalized_phase = str(observed_phase_context).strip().casefold()
        if normalized_phase in {"draft", "final", "unknown", "conflicting"}:
            existing_phase = (
                str(scoped.get("observed_phase_context") or "unknown").strip().casefold()
            )
            if existing_phase == "conflicting" or normalized_phase == "conflicting":
                scoped["observed_phase_context"] = "conflicting"
            elif (
                existing_phase in {"draft", "final"}
                and normalized_phase in {"draft", "final"}
                and existing_phase != normalized_phase
            ):
                scoped["observed_phase_context"] = "conflicting"
            elif normalized_phase != "unknown" or "observed_phase_context" not in scoped:
                scoped["observed_phase_context"] = normalized_phase
    if original_file_name is not None:
        cleaned_orig = sanitize_provenance_text(original_file_name, maximum=256)
        if cleaned_orig:
            scoped["original_file_name"] = cleaned_orig
    return scoped


def _read_modal_title(modal: object | None) -> str:
    if modal is None:
        return ""
    query_fn = getattr(modal, "query_selector", None)
    if callable(query_fn):
        for selector in (".modal-title", ".modal-header h4", ".modal-header h5", "h4", "h5"):
            try:
                title_el = query_fn(selector)
            except Exception:
                title_el = None
            if title_el is not None:
                text = _normalize_modal_text(_read_element_text(title_el))
                if text:
                    return text
    return ""


def _validate_downloaded_document(
    document: object,
    document_context: dict[str, object],
    *,
    budget: AcquisitionBudget | None = None,
) -> tuple[CapturedArtifact | None, str | None]:
    if not isinstance(document, dict):
        return None, "invalid_input"
    resolved_document = _apply_document_context(dict(document), document_context)
    file_name = resolved_document.get("file_name")
    file_bytes = resolved_document.get("file_bytes")
    if not isinstance(file_name, str) or not isinstance(file_bytes, bytes):
        return None, "invalid_input"
    try:
        validated = validate_artifact(
            file_bytes,
            file_name=file_name,
            policy=_effective_validation_policy(budget),
        )
    except ArtifactValidationError as exc:
        return None, exc.reason
    except (TypeError, ValueError):
        return None, "invalid_input"
    raw_project_state = resolved_document.get("project_state")
    raw_phase = str(resolved_document.get("observed_phase_context") or "unknown").strip().casefold()
    observed_phase = (
        raw_phase if raw_phase in {"draft", "final", "unknown", "conflicting"} else "unknown"
    )
    try:
        captured = CapturedArtifact(
            file_name=file_name,
            file_bytes=file_bytes,
            source_label=str(resolved_document.get("source_label") or ""),
            source_status_text=str(resolved_document.get("source_status_text") or ""),
            source_page_text=str(resolved_document.get("source_page_text") or ""),
            project_state=(str(raw_project_state) if raw_project_state is not None else None),
            sha256=validated.sha256,
            size_bytes=validated.size_bytes,
            verified_format=validated.format,
            parent_section_label=sanitize_provenance_text(
                resolved_document.get("parent_section_label"), maximum=256
            ),
            source_target_key=sanitize_provenance_text(
                resolved_document.get("source_target_key"), maximum=128
            ),
            original_file_name=sanitize_provenance_text(
                resolved_document.get("original_file_name"), maximum=256
            ),
            observed_phase_context=observed_phase,
            acquisition_outcome="valid",
        )
    except (TypeError, ValueError):
        return None, "invalid_input"
    return captured, None


def _trace_document_progress(stage: str, **fields: object) -> None:
    parts = [f"stage={sanitize_evidence_text(stage, maximum=64)}"]
    for key, value in fields.items():
        if value is None:
            continue
        if key in {"url", "detail_url", "href", "project_detail_url"}:
            rendered = sanitize_url_for_log(str(value))
        else:
            rendered = sanitize_evidence_text(value, maximum=128)
        if rendered:
            parts.append(f"{key}={rendered}")
    print(f"DOCUMENT_PROGRESS {' | '.join(parts)}", flush=True)


class _CleanupStack:
    """Transactional LIFO cleanup stack resilient to partial enter or handler failures."""

    def __init__(self) -> None:
        self._callbacks: list[Callable[[], None]] = []

    def push(self, callback: Callable[[], None]) -> None:
        self._callbacks.append(callback)

    def close_all(self) -> None:
        while self._callbacks:
            callback = self._callbacks.pop()
            try:
                callback()
            except Exception:
                continue


def _attach_listener(target: object, event: str, handler: Callable[..., None]) -> bool:
    if not hasattr(target, "on") or not callable(getattr(target, "on", None)):
        return False
    target.on(event, handler)
    return True


def _detach_listener(target: object, event: str, handler: Callable[..., None]) -> None:
    for method_name in ("remove_listener", "off"):
        method = getattr(target, method_name, None)
        if callable(method):
            try:
                method(event, handler)
                return
            except Exception:
                continue


def _safe_page_opener(candidate_page: object) -> object | None:
    opener_fn = getattr(candidate_page, "opener", None)
    if not callable(opener_fn):
        return None
    try:
        return opener_fn()
    except Exception:
        return None


def _page_supports_strict_ownership(candidate_page: object) -> bool:
    return callable(getattr(candidate_page, "opener", None))


def _root_request(request: object) -> object:
    current = request
    seen: set[int] = set()
    for _ in range(32):
        if current is None or id(current) in seen:
            break
        seen.add(id(current))
        parent = getattr(current, "redirected_from", None)
        if parent is None:
            break
        current = parent
    return current


def _pump_events(page: object, seconds: float) -> None:
    bounded_s = max(0.0, float(seconds))
    wait_fn = getattr(page, "wait_for_timeout", None)
    if callable(wait_fn):
        if bounded_s <= 0.0:
            return
        try:
            wait_fn(max(1, int(round(bounded_s * 1000))))
            return
        except Exception:
            pass
    if bounded_s > 0.0:
        _sleep(bounded_s)


def _page_is_real_playwright(page: object) -> bool:
    return callable(getattr(page, "wait_for_timeout", None))


def _bounded_playwright_timeout_ms(
    requested_ms: int,
    budget: AcquisitionBudget | None,
) -> int:
    if budget is None:
        return max(1, int(requested_ms))
    remaining_ms = int(budget.bounded_timeout_seconds(requested_ms / 1000.0) * 1000)
    return max(1, min(int(requested_ms), remaining_ms))


def _safe_download_temp_dir() -> tempfile.TemporaryDirectory[str]:
    default_tmp = Path(tempfile.gettempdir()).resolve()
    lowered = str(default_tmp).casefold()
    in_repo = False
    if _REPO_ROOT_DIR is not None:
        try:
            default_tmp.relative_to(_REPO_ROOT_DIR)
            in_repo = True
        except ValueError:
            in_repo = False
    base_dir: str | None = None
    if in_repo or any(marker in lowered for marker in _UNSAFE_TEMP_DIR_MARKERS):
        fallback = Path("/tmp").resolve()
        if fallback.is_dir():
            base_dir = str(fallback)
    return tempfile.TemporaryDirectory(prefix="egp-download-", dir=base_dir)


def _is_allowed_blob_or_document_origin(
    url: str | None,
    *,
    page_url: str | None = None,
) -> bool:
    raw = str(url or "").strip()
    if not raw:
        return False
    lowered = raw.lower()
    if lowered.startswith(("http://", "https://")):
        return is_allowed_download_url(raw)
    if lowered.startswith("blob:"):
        inner = raw[5:]
        if not is_allowed_download_url(inner):
            return False
        if page_url and str(page_url).lower().startswith(("http://", "https://")):
            return is_allowed_download_url(str(page_url))
        return True
    if lowered.startswith("data:"):
        return bool(page_url and is_allowed_download_url(str(page_url)))
    return False


def _request_chain_allowed(request: object | None, *, page_url: str | None = None) -> bool:
    if request is None:
        return True
    current = request
    seen: set[int] = set()
    hops = 0
    while current is not None and id(current) not in seen and hops <= 32:
        seen.add(id(current))
        req_url = str(getattr(current, "url", "") or "").strip()
        if req_url and not _is_allowed_blob_or_document_origin(req_url, page_url=page_url):
            return False
        current = getattr(current, "redirected_from", None)
        hops += 1
    if current is not None:
        return False
    return True


def _response_chain_allowed(response: object, *, require_url: bool = False) -> bool:
    resp_url = str(getattr(response, "url", "") or "").strip()
    if resp_url:
        if not _is_allowed_blob_or_document_origin(resp_url):
            return False
    elif require_url:
        return False

    request = getattr(response, "request", None)
    if not _request_chain_allowed(request):
        return False
    return True


def _callable_accepts_kwarg(func: object, kwarg: str) -> bool:
    if not callable(func):
        return False
    try:
        sig = inspect.signature(func)
    except (TypeError, ValueError):
        return True
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD or (
            param.name == kwarg
            and param.kind
            in {
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.KEYWORD_ONLY,
            }
        ):
            return True
    return False


def _acquire_limiter_for_budget(
    limiter: object,
    budget: AcquisitionBudget | None,
) -> float:
    acquire_fn = getattr(limiter, "acquire")
    if budget is not None:
        budget.check_active()
        remaining = budget.remaining_seconds()
        try:
            if _callable_accepts_kwarg(acquire_fn, "max_wait_seconds"):
                waited = acquire_fn(max_wait_seconds=remaining)
            else:
                waited = acquire_fn()
        except TimeoutError as exc:
            raise AcquisitionDeadlineExceededError("timeout") from exc
        budget.check_active()
        return float(waited)
    return float(acquire_fn())


class _DownloadNavigationAbortError(RuntimeError):
    """Internal wrapper for Playwright goto aborts triggered when a native download starts."""

    def __init__(self, original: Exception) -> None:
        super().__init__(str(original))
        self.original = original


def _is_download_navigation_abort(exc: Exception) -> bool:
    message = str(exc).casefold()
    return "download is starting" in message or "err_aborted" in message


def _strip_url_fragment(url: str | None) -> str:
    return str(url or "").split("#", 1)[0]


def _is_noop_fragment_href(raw_href: str | None, *, base_url: str = "") -> bool:
    cleaned = str(raw_href or "").strip()
    if not cleaned:
        return True
    if cleaned.startswith("#") or cleaned.lower().startswith("javascript:"):
        return True
    if "#" in cleaned and base_url:
        resolved = resolve_http_url(cleaned, base_url=base_url)
        if resolved and _strip_url_fragment(resolved) == _strip_url_fragment(base_url):
            return True
    return False


def _rate_limited_page_goto(
    page,
    url: str,
    *,
    wait_until: str,
    timeout: int,
    budget: AcquisitionBudget | None = None,
    allow_download_abort: bool = False,
):
    bounded_timeout = _bounded_playwright_timeout_ms(timeout, budget)
    if not allow_download_abort:
        return _run_egp_limited_action(
            lambda: page.goto(url, wait_until=wait_until, timeout=bounded_timeout),
            budget=budget,
        )
    limiter = get_default_rate_limiter()
    try:
        waited_seconds = _acquire_limiter_for_budget(limiter, budget)
    except CircuitOpenError:
        _record_egp_request_metric("circuit_open")
        raise
    _observe_rate_limiter_wait_metric(waited_seconds)
    try:
        result = page.goto(url, wait_until=wait_until, timeout=bounded_timeout)
    except Exception as exc:
        if _is_download_navigation_abort(exc):
            raise _DownloadNavigationAbortError(exc) from exc
        outcome = _classify_egp_exception(exc)
        limiter.record_outcome(outcome)
        _record_egp_request_metric(outcome)
        raise
    limiter.record_outcome("success")
    _record_egp_request_metric("success")
    return result


def _rate_limited_request_get(
    page,
    url: str,
    *,
    timeout: int,
    max_redirects: int | None = None,
    budget: AcquisitionBudget | None = None,
):
    limiter = get_default_rate_limiter()
    try:
        waited_seconds = _acquire_limiter_for_budget(limiter, budget)
    except CircuitOpenError:
        _record_egp_request_metric("circuit_open")
        raise
    _observe_rate_limiter_wait_metric(waited_seconds)
    bounded_timeout = _bounded_playwright_timeout_ms(timeout, budget)
    try:
        if max_redirects is not None and _callable_accepts_kwarg(
            getattr(page.request, "get", None), "max_redirects"
        ):
            response = page.request.get(
                url,
                timeout=bounded_timeout,
                max_redirects=max_redirects,
            )
        else:
            response = page.request.get(url, timeout=bounded_timeout)
    except Exception as exc:
        outcome = _classify_egp_exception(exc)
        limiter.record_outcome(outcome)
        _record_egp_request_metric(outcome)
        raise
    outcome = _classify_egp_response(response)
    limiter.record_outcome(outcome)
    _record_egp_request_metric(outcome)
    return response


def _run_egp_limited_action(action, *, budget: AcquisitionBudget | None = None):
    limiter = get_default_rate_limiter()
    try:
        waited_seconds = _acquire_limiter_for_budget(limiter, budget)
    except CircuitOpenError:
        _record_egp_request_metric("circuit_open")
        raise
    _observe_rate_limiter_wait_metric(waited_seconds)
    try:
        result = action()
    except Exception as exc:
        outcome = _classify_egp_exception(exc)
        limiter.record_outcome(outcome)
        _record_egp_request_metric(outcome)
        raise
    limiter.record_outcome("success")
    _record_egp_request_metric("success")
    return result


def _classify_egp_response(response) -> str:
    status = getattr(response, "status", None)
    try:
        status_code = int(status)
    except (TypeError, ValueError):
        status_code = 0
    if status_code == 429:
        return "429"
    if 300 <= status_code < 400 or bool(getattr(response, "ok", False)):
        return "success"
    return "error"


def _classify_egp_exception(exc: Exception) -> str:
    if isinstance(exc, CircuitOpenError):
        return "circuit_open"
    message = str(exc).casefold()
    if "429" in message or "too many requests" in message:
        return "429"
    return "error"


def _record_egp_request_metric(outcome: str) -> None:
    try:
        from egp_observability import record_egp_request

        record_egp_request(outcome=outcome)
    except Exception:
        return


def _observe_rate_limiter_wait_metric(duration_seconds: float) -> None:
    try:
        from egp_observability import observe_rate_limiter_wait

        observe_rate_limiter_wait(duration_seconds=duration_seconds)
    except Exception:
        return


_ACTIVE_ACQUISITION_SESSION: contextvars.ContextVar[_AcquisitionSession | None] = (
    contextvars.ContextVar("egp_active_acquisition_session", default=None)
)


@dataclass
class _CapturedDownloadEvent:
    download: object
    source_page: object
    channel: str
    attribution: str
    arrived_at: float


@dataclass
class _CapturedResponseEvent:
    response: object
    source_page: object
    channel: str
    attribution: str
    arrived_at: float


@dataclass(frozen=True, slots=True)
class _ObservedClickResult:
    kind: str  # "resolved" | "modal" | "subpage_table"
    resolution: ChannelResolution | None = None
    modal: object | None = None
    modal_signature: tuple[str, ...] | None = None


def _is_document_like_resource_type(request: object) -> bool:
    resource_type = str(getattr(request, "resource_type", "") or "").strip().casefold()
    return resource_type in {"", "document", "fetch", "xhr", "other"}


def _url_looks_like_document_endpoint(url: str) -> bool:
    lowered = str(url or "").lower()
    return bool(
        re.search(r"\.(?:zip|pdf|docx?|xlsx?)(?:[?#]|$)", lowered, flags=re.IGNORECASE)
        or "downloadfile" in lowered
        or "/download" in lowered
    )


def _is_child_frame_request(request: object | None) -> bool:
    if request is None:
        return False
    try:
        frame = getattr(request, "frame", None)
        if frame is None:
            return False
        return getattr(frame, "parent_frame", None) is not None
    except Exception:
        return False


def _request_redirected_from_allowed_origin(
    request: object | None, *, page_url: str | None = None
) -> bool:
    if request is None:
        return False
    current = getattr(request, "redirected_from", None)
    seen: set[int] = set()
    hops = 0
    while current is not None and id(current) not in seen and hops <= 32:
        seen.add(id(current))
        hop_url = str(getattr(current, "url", "") or "").strip()
        if hop_url and _is_allowed_blob_or_document_origin(hop_url, page_url=page_url):
            return True
        current = getattr(current, "redirected_from", None)
        hops += 1
    return False


def _request_is_transfer_candidate(request: object | None, *, page_url: str | None = None) -> bool:
    if request is None:
        return True
    if not _is_document_like_resource_type(request):
        return False
    if _is_child_frame_request(request):
        req_url = str(getattr(request, "url", "") or "").strip()
        return _request_redirected_from_allowed_origin(
            request, page_url=page_url
        ) or _url_looks_like_document_endpoint(req_url)
    return True


def _response_looks_like_document_endpoint(response: object) -> bool:
    headers = getattr(response, "headers", {}) or {}
    content_disposition = str(headers.get("content-disposition") or "").lower()
    url = str(getattr(response, "url", "") or "")
    return "attachment" in content_disposition or _url_looks_like_document_endpoint(url)


def _response_has_disallowed_hop(response: object) -> bool:
    resp_url = str(getattr(response, "url", "") or "").strip()
    if resp_url and not _response_chain_allowed(response, require_url=False):
        return True
    try:
        status = int(getattr(response, "status", 0) or 0)
    except Exception:
        status = 0
    if status in {301, 302, 303, 307, 308}:
        headers = getattr(response, "headers", {}) or {}
        location = str(headers.get("location") or "").strip()
        if location:
            resolved = resolve_http_url(location, base_url=resp_url or None)
            if resolved and not is_allowed_download_url(resolved):
                return True
    return False


def _response_is_failed_document_candidate(response: object) -> bool:
    if _response_has_disallowed_hop(response):
        return True
    try:
        status = int(getattr(response, "status", 0) or 0)
    except Exception:
        status = 0
    if status in {301, 302, 303, 307, 308}:
        return False
    headers = getattr(response, "headers", {}) or {}
    content_type = str(headers.get("content-type") or "").lower()
    content_disposition = str(headers.get("content-disposition") or "").lower()
    url = str(getattr(response, "url", "") or "").lower()
    looks_like_doc_endpoint = bool(
        "attachment" in content_disposition
        or re.search(r"\.(?:zip|pdf|docx?|xlsx?)(?:[?#]|$)", url, flags=re.IGNORECASE)
        or "downloadfile" in url
        or "/download" in url
    )
    if not looks_like_doc_endpoint:
        return False
    if status and not (200 <= status < 300):
        return True
    if "text/html" in content_type or "application/json" in content_type:
        return True
    return False


def _snapshot_page_viewer_urls(page: object) -> frozenset[str]:
    urls: set[str] = set()
    try:
        inferred = _infer_document_url_from_page(page)
        if inferred:
            urls.add(inferred)
    except Exception:
        pass
    try:
        raw_urls = page.evaluate(  # type: ignore[attr-defined]
            """() => {
                const out = [];
                const add = (value) => {
                    if (!value) return;
                    try {
                        out.push(new URL(value, window.location.href).toString());
                    } catch (error) {}
                };
                document.querySelectorAll('a[href]').forEach((anchor) => {
                    add(anchor.getAttribute('href'));
                });
                document.querySelectorAll('embed[src], iframe[src], object[data]').forEach((el) => {
                    add(el.getAttribute('src') || el.getAttribute('data'));
                });
                return out.slice(0, 200);
            }"""
        )
        for item in raw_urls or []:
            if isinstance(item, str) and item:
                urls.add(item)
                extracted = extract_document_url_from_viewer_url(item)
                if extracted:
                    urls.add(extracted)
    except Exception:
        pass
    return frozenset(urls)


def _expected_click_target_path(
    click_meta: dict[str, object] | None,
    *,
    base_url: str,
) -> str | None:
    if not click_meta:
        return None
    raw_href_val = click_meta.get("rawHref")
    raw_href = str(
        raw_href_val if raw_href_val is not None else click_meta.get("href") or ""
    ).strip()
    if raw_href and not _is_noop_fragment_href(raw_href, base_url=base_url):
        resolved = resolve_http_url(raw_href, base_url=base_url)
        if resolved and is_allowed_download_url(resolved):
            return urlparse(resolved).path or "/"
    raw_onclick = click_meta.get("onclick")
    if isinstance(raw_onclick, str) and raw_onclick.strip():
        inferred = extract_url_from_onclick(raw_onclick, base_url=base_url)
        if inferred and is_allowed_download_url(inferred):
            return urlparse(inferred).path or "/"
    return None


class _AcquisitionSession:
    """Operation-wide observation session tracking ownership, request lineage, and evidence."""

    def __init__(
        self,
        page: object,
        *,
        budget: AcquisitionBudget,
    ) -> None:
        self.page = page
        self.budget = budget
        self.cleanup = _CleanupStack()
        self.evidence: list[dict[str, object]] = []
        self.active_scope: _ClickObservationScope | None = None
        self.closed_attempt_ids: set[str] = set()
        self._request_owners: dict[int, tuple[object, str]] = {}
        self._inflight_by_attempt: dict[str, dict[int, object]] = {}
        self._disallowed_attempts: set[str] = set()
        self._session_owned_popups: list[object] = []
        self._dispatched_control_keys: set[tuple[str, str, str, str, str]] = set()
        self._dispatched_controls: list[object] = []
        self._seen_downloads: list[object] = []
        self._late_unbound_channels: list[ChannelObservation] = []
        self._token: contextvars.Token[_AcquisitionSession | None] | None = None
        try:
            self.baseline_pages: list[object] = list(getattr(page.context, "pages", []))  # type: ignore[attr-defined]
        except Exception:
            self.baseline_pages = []
        if page not in self.baseline_pages:
            self.baseline_pages.append(page)

    def __enter__(self) -> _AcquisitionSession:
        try:
            self._token = _ACTIVE_ACQUISITION_SESSION.set(self)
            token = self._token
            self.cleanup.push(lambda: _ACTIVE_ACQUISITION_SESSION.reset(token))
            self._register_session_listeners()
        except BaseException:
            self.cleanup.close_all()
            raise
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self.active_scope is not None:
            self.active_scope.seal()
            self.active_scope = None
        self.cleanup.close_all()

    def _register_session_listeners(self) -> None:
        def _bind(target: object, event: str, handler: Callable[..., None]) -> None:
            if _attach_listener(target, event, handler):
                self.cleanup.push(lambda t=target, e=event, h=handler: _detach_listener(t, e, h))

        _bind(self.page, "request", self._on_primary_request)
        _bind(self.page, "requestfinished", self._on_request_settled)
        _bind(self.page, "requestfailed", self._on_request_settled)
        _bind(self.page, "download", self._on_primary_download)
        _bind(self.page, "response", self._on_primary_response)
        _bind(self.page, "popup", self._on_primary_popup)
        context = getattr(self.page, "context", None)
        if context is not None:
            _bind(context, "page", self._on_context_page)

    def register_request(self, request: object, *, source_page: object) -> str:
        root = _root_request(request)
        root_id = id(root)
        existing = self._request_owners.get(root_id)
        if existing is not None and existing[0] is root:
            owner = existing[1]
        else:
            scope = self.active_scope
            if (
                scope is not None
                and scope.is_open
                and scope.click_dispatched
                and scope.owns_page(source_page)
            ):
                owner = scope.attempt.attempt_id
            else:
                owner = "background"
            self._request_owners[root_id] = (root, owner)
        if owner != "background":
            page_url = _safe_page_url(source_page)
            if _request_is_transfer_candidate(request, page_url=page_url):
                if not _request_chain_allowed(request, page_url=page_url):
                    self._disallowed_attempts.add(owner)
                self._inflight_by_attempt.setdefault(owner, {})[id(request)] = request
        return owner

    def attempt_has_disallowed_request(self, attempt_id: str) -> bool:
        return attempt_id in self._disallowed_attempts

    def mark_attempt_disallowed(self, attempt_id: str) -> None:
        self._disallowed_attempts.add(attempt_id)

    def record_session_owned_popup(self, popup_page: object) -> None:
        if not any(existing is popup_page for existing in self._session_owned_popups):
            self._session_owned_popups.append(popup_page)

    def is_session_owned_page(self, candidate: object | None) -> bool:
        if candidate is None:
            return False
        if candidate is self.page:
            return True
        return any(existing is candidate for existing in self._session_owned_popups)

    def _control_fingerprint(
        self,
        click_meta: dict[str, object] | None,
        *,
        row_signature: str = "",
    ) -> tuple[str, str, str, str, str] | None:
        meta = click_meta or {}
        base_url = _safe_page_url(self.page)
        raw_href_val = meta.get("rawHref")
        raw_href = str(raw_href_val if raw_href_val is not None else meta.get("href") or "").strip()
        onclick = str(meta.get("onclick") or "").strip()
        text = str(meta.get("textContent") or "").strip().casefold()
        element_id = str(meta.get("elementId") or "").strip()
        row_sig = re.sub(
            r"\s+",
            " ",
            str(meta.get("rowSignature") or row_signature or "").strip(),
        ).casefold()
        concrete_url = ""
        if raw_href and not _is_noop_fragment_href(raw_href, base_url=base_url):
            concrete_url = resolve_http_url(raw_href, base_url=base_url) or raw_href
        elif onclick:
            concrete_url = extract_url_from_onclick(onclick, base_url=base_url) or ""
        if not (concrete_url or element_id or row_sig):
            return None
        return (concrete_url, element_id, row_sig, onclick, text)

    def record_dispatched_control(
        self,
        click_meta: dict[str, object] | None,
        *,
        control: object | None = None,
        row_signature: str = "",
    ) -> None:
        if control is not None and not any(
            existing is control for existing in self._dispatched_controls
        ):
            self._dispatched_controls.append(control)
        fp = self._control_fingerprint(click_meta, row_signature=row_signature)
        if fp is not None:
            self._dispatched_control_keys.add(fp)

    def has_dispatched_control(
        self,
        click_meta: dict[str, object] | None,
        *,
        control: object | None = None,
        row_signature: str = "",
    ) -> bool:
        if control is not None and any(
            existing is control for existing in self._dispatched_controls
        ):
            return True
        fp = self._control_fingerprint(click_meta, row_signature=row_signature)
        return fp is not None and fp in self._dispatched_control_keys

    def mark_request_settled(self, request: object) -> None:
        req_id = id(request)
        for inflight in self._inflight_by_attempt.values():
            inflight.pop(req_id, None)

    def request_owner(self, request: object | None) -> str | None:
        if request is None:
            return None
        root = _root_request(request)
        existing = self._request_owners.get(id(root))
        if existing is not None and existing[0] is root:
            return existing[1]
        return None

    def inflight_count(self, attempt_id: str) -> int:
        return len(self._inflight_by_attempt.get(attempt_id, {}))

    def has_seen_download(self, download: object) -> bool:
        return any(existing is download for existing in self._seen_downloads)

    def mark_download_seen(self, download: object) -> None:
        if not self.has_seen_download(download):
            self._seen_downloads.append(download)

    def _on_primary_request(self, request: object) -> None:
        self.register_request(request, source_page=self.page)

    def _on_request_settled(self, request: object) -> None:
        self.mark_request_settled(request)

    def _on_primary_download(self, download: object) -> None:
        source_page = getattr(download, "page", self.page) or self.page
        scope = self.active_scope
        if scope is not None and scope.is_open:
            scope.record_download(download, source_page=source_page, channel="native_download")
            return
        self.mark_download_seen(download)
        self._cancel_unowned_download(download)
        self._late_unbound_channels.append(
            ChannelObservation(
                obligation_key="session",
                attempt_id="late",
                channel="native_download",
                attribution="late_cancelled_attempt",
                valid=False,
                file_name=sanitize_evidence_text(
                    getattr(download, "suggested_filename", None), maximum=100
                )
                or None,
                failure_reason="late_cancelled_attempt",
            )
        )

    def _on_primary_response(self, response: object) -> None:
        scope = self.active_scope
        if scope is not None and scope.is_open:
            scope.record_response(response, source_page=self.page, channel="response")

    def _on_primary_popup(self, popup_page: object) -> None:
        scope = self.active_scope
        if scope is not None and scope.is_open and scope.click_dispatched:
            scope.register_owned_popup(popup_page, verified=True)
            return
        # Late popup opened by our own page after attempt closed: close only if confirmed ours.
        if _safe_page_opener(popup_page) is self.page and popup_page not in self.baseline_pages:
            try:
                popup_page.close()  # type: ignore[attr-defined]
            except Exception:
                pass

    def _on_context_page(self, new_page: object) -> None:
        if new_page is self.page or new_page in self.baseline_pages:
            return
        scope = self.active_scope
        if scope is None or not scope.is_open or not scope.click_dispatched:
            # Close late nested popups spawned during cleanup by our own owned pages (B16).
            if _page_supports_strict_ownership(new_page):
                opener = _safe_page_opener(new_page)
                if self.is_session_owned_page(opener):
                    try:
                        new_page.close()  # type: ignore[attr-defined]
                    except Exception:
                        pass
            return
        if scope.owns_page(new_page):
            return
        if _page_supports_strict_ownership(new_page):
            opener = _safe_page_opener(new_page)
            if opener is self.page or scope.owns_page(opener):
                scope.register_owned_popup(new_page, verified=True)
            return
        # Legacy unit-test fake without opener(): only attach if not in baseline pages.
        scope.register_owned_popup(new_page, verified=False)

    def _cancel_unowned_download(self, download: object) -> None:
        cancel_fn = getattr(download, "cancel", None)
        if callable(cancel_fn):
            try:
                cancel_fn()
            except Exception:
                pass

    def record_attempt_evidence(self, resolution: ChannelResolution) -> None:
        self.evidence.append(resolution.evidence.to_sanitized_dict())

    def sanitized_evidence(self) -> tuple[dict[str, object], ...]:
        records = list(self.evidence)
        if self._late_unbound_channels:
            records.append(
                {
                    "obligation_key": "session:unbound",
                    "target_key": "session",
                    "attempt_id": "session:unbound",
                    "attempt_number": 1,
                    "status": "no_signal",
                    "failure_reason": None,
                    "channels": [],
                    "unbound_channels": [
                        obs.to_sanitized_dict() for obs in self._late_unbound_channels
                    ],
                    "quarantined_digests": [],
                }
            )
        return tuple(records)


def _get_or_create_session(
    page: object,
    *,
    timeout_s: float | None = None,
    deadline_monotonic: float | None = None,
    cancellation_event: threading.Event | None = None,
    max_attempts: int = MAX_ACQUISITION_ATTEMPTS,
) -> tuple[_AcquisitionSession, bool]:
    existing = _ACTIVE_ACQUISITION_SESSION.get()
    if existing is not None and existing.page is page:
        return existing, False
    resolved_deadline = (
        float(deadline_monotonic)
        if deadline_monotonic is not None
        else time.monotonic() + max(0.05, float(timeout_s or DEFAULT_COLLECTION_TIMEOUT_S))
    )
    budget = AcquisitionBudget(
        deadline_monotonic=resolved_deadline,
        max_attempts=max_attempts,
        cancellation_event=cancellation_event,
    )
    return _AcquisitionSession(page, budget=budget), True


class _ClickObservationScope:
    """Single-attempt observation scope armed BEFORE dispatch with LIFO cleanup."""

    def __init__(
        self,
        session: _AcquisitionSession,
        *,
        attempt: AttemptIdentity,
        click_meta: dict[str, object] | None = None,
    ) -> None:
        self.session = session
        self.page = session.page
        self.attempt = attempt
        self.click_meta = click_meta
        self.cleanup = _CleanupStack()
        self.is_open = False
        self.click_dispatched = False
        self.url_before = _safe_page_url(self.page)
        self.expected_target_path = _expected_click_target_path(
            click_meta, base_url=self.url_before
        )
        self.pre_click_viewer_urls = _snapshot_page_viewer_urls(self.page)
        self.pre_click_table_signature = _snapshot_download_table_signature(self.page)
        try:
            self.pages_before: list[object] = list(
                getattr(self.page.context, "pages", [])  # type: ignore[attr-defined]
            )
        except Exception:
            self.pages_before = []
        self.owned_popups: list[object] = []
        self.download_events: list[_CapturedDownloadEvent] = []
        self.response_events: list[_CapturedResponseEvent] = []
        self.failed_response_events: list[_CapturedResponseEvent] = []
        self.unbound_observations: list[ChannelObservation] = []
        self._consumed_downloads: list[object] = []
        self.last_signal_at: float | None = None

    def __enter__(self) -> _ClickObservationScope:
        try:
            self.is_open = True
            prev_scope = self.session.active_scope
            self.session.active_scope = self

            def _restore_scope() -> None:
                self.seal()
                if self.session.active_scope is self:
                    self.session.active_scope = prev_scope

            self.cleanup.push(_restore_scope)
        except BaseException:
            self.cleanup.close_all()
            raise
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.seal()
        self._cancel_unconsumed_downloads()
        self.cleanup.close_all()

    def seal(self) -> None:
        if self.is_open:
            self.is_open = False
            self.session.closed_attempt_ids.add(self.attempt.attempt_id)

    def mark_click_dispatched(self) -> None:
        self.click_dispatched = True

    def owns_page(self, candidate_page: object | None) -> bool:
        if candidate_page is None:
            return False
        if candidate_page is self.page:
            return True
        return any(owned is candidate_page for owned in self.owned_popups)

    def register_owned_popup(self, popup_page: object, *, verified: bool) -> None:
        if popup_page is self.page or self.owns_page(popup_page):
            return
        if any(existing is popup_page for existing in self.session.baseline_pages):
            return
        if any(existing is popup_page for existing in self.pages_before):
            return
        if not verified and _page_supports_strict_ownership(popup_page):
            opener = _safe_page_opener(popup_page)
            if opener is not self.page and not self.owns_page(opener):
                return
        self.owned_popups.append(popup_page)
        self.session.record_session_owned_popup(popup_page)
        self.last_signal_at = time.monotonic()

        def _on_popup_request(req: object) -> None:
            self.session.register_request(req, source_page=popup_page)

        def _on_popup_request_done(req: object) -> None:
            self.session.mark_request_settled(req)

        def _on_popup_download(dl: object) -> None:
            self.record_download(dl, source_page=popup_page, channel="popup_download")

        def _on_popup_response(resp: object) -> None:
            self.record_response(resp, source_page=popup_page, channel="popup_response")

        def _on_nested_popup(child_popup: object) -> None:
            if self.is_open and self.click_dispatched:
                self.register_owned_popup(child_popup, verified=True)

        # Register close FIRST so LIFO unwinds listeners BEFORE closing the popup!
        self.cleanup.push(lambda p=popup_page: self._close_owned_page(p))
        for event_name, handler in (
            ("request", _on_popup_request),
            ("requestfinished", _on_popup_request_done),
            ("requestfailed", _on_popup_request_done),
            ("download", _on_popup_download),
            ("response", _on_popup_response),
            ("popup", _on_nested_popup),
        ):
            if _attach_listener(popup_page, event_name, handler):
                self.cleanup.push(
                    lambda p=popup_page, e=event_name, h=handler: _detach_listener(p, e, h)
                )

    def _close_owned_page(self, popup_page: object) -> None:
        if popup_page is self.page or any(p is popup_page for p in self.session.baseline_pages):
            return
        close_fn = getattr(popup_page, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                pass

    def _cancel_unconsumed_downloads(self) -> None:
        for evt in self.download_events:
            if any(c is evt.download for c in self._consumed_downloads):
                continue
            cancel_fn = getattr(evt.download, "cancel", None)
            if callable(cancel_fn):
                try:
                    cancel_fn()
                except Exception:
                    pass

    def mark_download_consumed(self, download: object) -> None:
        if not any(c is download for c in self._consumed_downloads):
            self._consumed_downloads.append(download)

    def _discover_legacy_fake_popups(self) -> None:
        """On legacy unit-test fakes lacking real Playwright popup dispatch, detect newly appended pages."""
        if _page_is_real_playwright(self.page):
            return
        try:
            current_pages = list(getattr(self.page.context, "pages", []))  # type: ignore[attr-defined]
        except Exception:
            return
        for candidate in current_pages:
            if candidate is self.page or self.owns_page(candidate):
                continue
            if any(existing is candidate for existing in self.pages_before):
                continue
            if any(existing is candidate for existing in self.session.baseline_pages):
                continue
            if _page_supports_strict_ownership(candidate):
                opener = _safe_page_opener(candidate)
                if opener is not self.page and not self.owns_page(opener):
                    continue
            self.register_owned_popup(candidate, verified=False)

    def record_download(
        self,
        download: object,
        *,
        source_page: object,
        channel: str,
    ) -> None:
        if self.session.has_seen_download(download):
            self.unbound_observations.append(
                ChannelObservation(
                    obligation_key=self.attempt.obligation_key,
                    attempt_id=self.attempt.attempt_id,
                    channel=channel,
                    attribution="late_cancelled_attempt",
                    valid=False,
                    failure_reason="late_cancelled_attempt",
                )
            )
            return
        self.session.mark_download_seen(download)
        now = time.monotonic()
        if not self.is_open:
            attribution = "late_cancelled_attempt"
        elif not self.click_dispatched or not self.owns_page(source_page):
            attribution = "unattributable_background"
        else:
            attribution = "attributable"
        if attribution != "attributable":
            self.session._cancel_unowned_download(download)
            self.unbound_observations.append(
                ChannelObservation(
                    obligation_key=self.attempt.obligation_key,
                    attempt_id=self.attempt.attempt_id,
                    channel=channel,
                    attribution=attribution,
                    valid=False,
                    file_name=sanitize_evidence_text(
                        getattr(download, "suggested_filename", None), maximum=100
                    )
                    or None,
                    failure_reason=attribution,
                )
            )
            return
        self.download_events.append(
            _CapturedDownloadEvent(
                download=download,
                source_page=source_page,
                channel=channel,
                attribution="attributable",
                arrived_at=now,
            )
        )
        # Navigation requests handed off to Chromium's DownloadManager may not fire requestfinished.
        inflight = self.session._inflight_by_attempt.get(self.attempt.attempt_id, {})
        for req_id, req in list(inflight.items()):
            is_nav_fn = getattr(req, "is_navigation_request", None)
            if callable(is_nav_fn):
                try:
                    if is_nav_fn():
                        inflight.pop(req_id, None)
                except Exception:
                    continue
        self.last_signal_at = now

    def record_response(
        self,
        response: object,
        *,
        source_page: object,
        channel: str,
    ) -> None:
        req = getattr(response, "request", None)
        if req is not None and not _is_document_like_resource_type(req):
            return
        is_positive_doc = _response_looks_like_document(response)
        is_transfer_req = _request_is_transfer_candidate(req, page_url=_safe_page_url(source_page))
        is_doc_endpoint = _response_looks_like_document_endpoint(response)
        if not (is_transfer_req or is_positive_doc or is_doc_endpoint):
            return
        has_disallowed = _response_has_disallowed_hop(response)
        is_failed_doc = _response_is_failed_document_candidate(response)
        if not (has_disallowed or is_positive_doc or is_failed_doc):
            return
        now = time.monotonic()
        if not self.is_open:
            attribution = "late_cancelled_attempt"
        elif not self.click_dispatched or not self.owns_page(source_page):
            attribution = "unattributable_background"
        else:
            owner = self.session.request_owner(req)
            if owner is not None and owner != self.attempt.attempt_id:
                attribution = (
                    "late_cancelled_attempt"
                    if owner in self.session.closed_attempt_ids
                    else "unattributable_background"
                )
            elif not has_disallowed and self._is_unrelated_background_fetch(
                response, req, is_failed_doc=is_failed_doc
            ):
                attribution = "unattributable_background"
            else:
                attribution = "attributable"
        if attribution != "attributable":
            self.unbound_observations.append(
                ChannelObservation(
                    obligation_key=self.attempt.obligation_key,
                    attempt_id=self.attempt.attempt_id,
                    channel=channel,
                    attribution=attribution,
                    valid=False,
                    failure_reason=attribution,
                )
            )
            return
        if has_disallowed:
            self.session.mark_attempt_disallowed(self.attempt.attempt_id)
        captured_evt = _CapturedResponseEvent(
            response=response,
            source_page=source_page,
            channel=channel,
            attribution="attributable",
            arrived_at=now,
        )
        if has_disallowed or is_positive_doc:
            self.response_events.append(captured_evt)
        else:
            self.failed_response_events.append(captured_evt)
        self.last_signal_at = now

    def _is_unrelated_background_fetch(
        self,
        response: object,
        request: object | None,
        *,
        is_failed_doc: bool = False,
    ) -> bool:
        """Filter out same-page background XHR/fetch requests unrelated to the clicked target."""
        resource_type = str(getattr(request, "resource_type", "") or "").strip().casefold()
        if resource_type not in {"fetch", "xhr"}:
            return False
        resp_url = str(getattr(response, "url", "") or "").strip()
        if not resp_url:
            return False
        headers = getattr(response, "headers", {}) or {}
        content_disposition = str(headers.get("content-disposition") or "").lower()
        if "attachment" in content_disposition:
            return False
        resp_path = urlparse(resp_url).path or "/"
        root_url = str(getattr(_root_request(request), "url", "") or "").strip() if request else ""
        root_path = urlparse(root_url).path if root_url else ""
        if self.expected_target_path:
            if resp_path == self.expected_target_path or root_path == self.expected_target_path:
                return False
            # Keep attributable failed document-endpoint fetches (e.g. 500 HTML /api/broken.zip)
            # initiated synchronously by this click so Row 2 invalid evidence is retained (M1).
            if is_failed_doc and self.session.request_owner(request) == self.attempt.attempt_id:
                return False
            return True
        # When expected_target_path is unknown (e.g., <button>/<a href="#">) and a native download
        # arrived with a concrete URL, treat non-attachment fetch/xhr to a different path as background (B2).
        if not is_failed_doc and self.download_events:
            dl_paths = {
                urlparse(str(getattr(ev.download, "url", "") or "")).path or "/"
                for ev in self.download_events
                if str(getattr(ev.download, "url", "") or "").strip()
            }
            if dl_paths and resp_path not in dl_paths and root_path not in dl_paths:
                return True
        return False

    def has_positive_transfer_signals(self) -> bool:
        return bool(self.download_events or self.response_events)

    def has_transfer_signals(self) -> bool:
        return bool(self.download_events or self.response_events or self.failed_response_events)

    def has_pending_inflight(self) -> bool:
        return self.session.inflight_count(self.attempt.attempt_id) > 0


def _extract_and_validate_native_download(
    event: _CapturedDownloadEvent,
    *,
    source_label: str,
    file_name: str | None,
    document_context: dict[str, object] | None,
    attempt: AttemptIdentity,
    budget: AcquisitionBudget,
    session: _AcquisitionSession | None = None,
) -> ChannelObservation:
    download = event.download
    dl_url = str(getattr(download, "url", "") or "").strip()
    origin_page_url = _safe_page_url(event.source_page)
    active_session = session or _ACTIVE_ACQUISITION_SESSION.get()
    attempt_disallowed = bool(
        active_session is not None
        and active_session.attempt_has_disallowed_request(attempt.attempt_id)
    )
    url_disallowed = (
        attempt_disallowed
        or (
            bool(dl_url)
            and not _is_allowed_blob_or_document_origin(dl_url, page_url=origin_page_url)
        )
        or (not dl_url and _page_is_real_playwright(event.source_page))
    )
    if url_disallowed:
        cancel_fn = getattr(download, "cancel", None)
        if callable(cancel_fn):
            try:
                cancel_fn()
            except Exception:
                pass
        _best_effort_delete_download(download)
        return ChannelObservation(
            obligation_key=attempt.obligation_key,
            attempt_id=attempt.attempt_id,
            channel=event.channel,
            attribution=event.attribution,
            valid=False,
            failure_reason="disallowed_download_url",
        )

    try:
        budget.check_active()
    except (AcquisitionCancelledError, AcquisitionDeadlineExceededError) as exc:
        cancel_fn = getattr(download, "cancel", None)
        if callable(cancel_fn):
            try:
                cancel_fn()
            except Exception:
                pass
        return ChannelObservation(
            obligation_key=attempt.obligation_key,
            attempt_id=attempt.attempt_id,
            channel=event.channel,
            attribution=event.attribution,
            valid=False,
            failure_reason=typed_failure_reason(exc),
        )

    suggested = str(getattr(download, "suggested_filename", "") or "").strip()
    resolved_file_name = str(file_name or suggested or build_safe_filename(source_label, ".pdf"))
    native_context = _with_scoped_provenance(
        document_context,
        original_file_name=suggested or None,
    )
    try:
        document = _download_to_document(
            download,
            source_label=source_label,
            file_name=resolved_file_name,
            document_context=native_context,
            budget=budget,
            delete_after_read=True,
        )
    except ArtifactValidationError as exc:
        return ChannelObservation(
            obligation_key=attempt.obligation_key,
            attempt_id=attempt.attempt_id,
            channel=event.channel,
            attribution=event.attribution,
            valid=False,
            file_name=resolved_file_name,
            failure_reason=exc.reason,
        )
    except Exception as exc:
        return ChannelObservation(
            obligation_key=attempt.obligation_key,
            attempt_id=attempt.attempt_id,
            channel=event.channel,
            attribution=event.attribution,
            valid=False,
            file_name=resolved_file_name,
            failure_reason=typed_failure_reason(exc),
        )

    # Reuse the C1 validate_artifact proof produced inside _download_to_document when intact;
    # fall back to _validate_downloaded_document if a monkeypatched test helper returned a raw dict.
    if (
        isinstance(document, dict)
        and isinstance(document.get("file_name"), str)
        and isinstance(document.get("file_bytes"), bytes)
        and isinstance(document.get("sha256"), str)
        and len(str(document["sha256"])) == 64
        and isinstance(document.get("format"), str)
        and document.get("size_bytes") == len(document["file_bytes"])
    ):
        resolved_doc = _apply_document_context(dict(document), native_context)
        raw_project_state = resolved_doc.get("project_state")
        raw_phase = str(resolved_doc.get("observed_phase_context") or "unknown").strip().casefold()
        observed_phase = (
            raw_phase if raw_phase in {"draft", "final", "unknown", "conflicting"} else "unknown"
        )
        try:
            captured: CapturedArtifact | None = CapturedArtifact(
                file_name=str(resolved_doc["file_name"]),
                file_bytes=resolved_doc["file_bytes"],  # type: ignore[arg-type]
                source_label=str(resolved_doc.get("source_label") or ""),
                source_status_text=str(resolved_doc.get("source_status_text") or ""),
                source_page_text=str(resolved_doc.get("source_page_text") or ""),
                project_state=(str(raw_project_state) if raw_project_state is not None else None),
                sha256=str(resolved_doc["sha256"]),
                size_bytes=int(resolved_doc["size_bytes"]),  # type: ignore[arg-type]
                verified_format=str(resolved_doc["format"]),
                parent_section_label=sanitize_provenance_text(
                    resolved_doc.get("parent_section_label"), maximum=256
                ),
                source_target_key=sanitize_provenance_text(
                    resolved_doc.get("source_target_key"), maximum=128
                ),
                original_file_name=sanitize_provenance_text(
                    resolved_doc.get("original_file_name") or suggested, maximum=256
                ),
                observed_phase_context=observed_phase,
                acquisition_outcome="valid",
            )
            invalid_reason: str | None = None
        except (TypeError, ValueError):
            captured = None
            invalid_reason = "invalid_input"
    else:
        captured, invalid_reason = _validate_downloaded_document(
            document,
            native_context,
            budget=budget,
        )
    if captured is None:
        return ChannelObservation(
            obligation_key=attempt.obligation_key,
            attempt_id=attempt.attempt_id,
            channel=event.channel,
            attribution=event.attribution,
            valid=False,
            file_name=resolved_file_name,
            failure_reason=invalid_reason or "invalid_input",
        )
    return ChannelObservation(
        obligation_key=attempt.obligation_key,
        attempt_id=attempt.attempt_id,
        channel=event.channel,
        attribution=event.attribution,
        valid=True,
        sha256=captured.sha256,
        size_bytes=captured.size_bytes,
        file_name=captured.file_name,
        artifact=captured,
    )


def _extract_and_validate_response(
    event: _CapturedResponseEvent,
    *,
    file_label: str,
    document_context: dict[str, object] | None,
    attempt: AttemptIdentity,
    budget: AcquisitionBudget,
    has_native_downloads: bool = False,
) -> ChannelObservation:
    response = event.response
    if _response_has_disallowed_hop(response) or not _response_chain_allowed(
        response, require_url=True
    ):
        return ChannelObservation(
            obligation_key=attempt.obligation_key,
            attempt_id=attempt.attempt_id,
            channel=event.channel,
            attribution=event.attribution,
            valid=False,
            failure_reason="disallowed_download_url",
        )
    try:
        budget.check_active()
    except (AcquisitionCancelledError, AcquisitionDeadlineExceededError) as exc:
        return ChannelObservation(
            obligation_key=attempt.obligation_key,
            attempt_id=attempt.attempt_id,
            channel=event.channel,
            attribution=event.attribution,
            valid=False,
            failure_reason=typed_failure_reason(exc),
        )
    try:
        status = int(getattr(response, "status", 0) or 0)
    except Exception:
        status = 0
    if status and not (200 <= status < 300):
        return ChannelObservation(
            obligation_key=attempt.obligation_key,
            attempt_id=attempt.attempt_id,
            channel=event.channel,
            attribution=event.attribution,
            valid=False,
            failure_reason="error_payload",
        )
    headers = getattr(response, "headers", {}) or {}
    raw_content_length = headers.get("content-length")
    if raw_content_length is not None:
        try:
            if int(str(raw_content_length).strip()) > DEFAULT_POLICY.max_input_bytes:
                return ChannelObservation(
                    obligation_key=attempt.obligation_key,
                    attempt_id=attempt.attempt_id,
                    channel=event.channel,
                    attribution=event.attribution,
                    valid=False,
                    failure_reason="input_too_large",
                )
        except ValueError:
            pass
    try:
        raw_body = response.body()  # type: ignore[attr-defined]
    except Exception:
        content_disposition = str(headers.get("content-disposition") or "").lower()
        reason = (
            "response_body_unavailable"
            if (has_native_downloads or "attachment" in content_disposition)
            else "empty"
        )
        return ChannelObservation(
            obligation_key=attempt.obligation_key,
            attempt_id=attempt.attempt_id,
            channel=event.channel,
            attribution=event.attribution,
            valid=False,
            failure_reason=reason,
        )
    if isinstance(raw_body, bytes) and len(raw_body) > DEFAULT_POLICY.max_input_bytes:
        return ChannelObservation(
            obligation_key=attempt.obligation_key,
            attempt_id=attempt.attempt_id,
            channel=event.channel,
            attribution=event.attribution,
            valid=False,
            failure_reason="input_too_large",
        )
    if not raw_body:
        content_type = str(headers.get("content-type") or "").lower()
        reason = (
            "error_payload" if ("text/html" in content_type or "json" in content_type) else "empty"
        )
        return ChannelObservation(
            obligation_key=attempt.obligation_key,
            attempt_id=attempt.attempt_id,
            channel=event.channel,
            attribution=event.attribution,
            valid=False,
            failure_reason=reason,
        )
    content_type = headers.get("content-type")
    if looks_like_html_bytes(raw_body) or (content_type and "text/html" in content_type.lower()):
        return ChannelObservation(
            obligation_key=attempt.obligation_key,
            attempt_id=attempt.attempt_id,
            channel=event.channel,
            attribution=event.attribution,
            valid=False,
            failure_reason="error_payload",
        )
    guessed = filename_from_content_disposition(headers.get("content-disposition"))
    sniffed_ext = sniff_extension_from_bytes(raw_body)
    ext = (
        sniffed_ext
        or guess_extension_from_content_type(content_type)
        or (Path(file_label).suffix or None)
        or (Path(urlparse(str(getattr(response, "url", "") or "")).path).suffix or None)
    )
    filename = _resolve_downloaded_filename(
        guessed=guessed,
        file_label=file_label,
        sniffed_ext=sniffed_ext,
        fallback_ext=ext,
    )
    response_context = _with_scoped_provenance(
        document_context,
        original_file_name=guessed or None,
    )
    document = _apply_document_context(
        {
            "file_name": filename,
            "file_bytes": raw_body,
            "source_label": file_label,
            "source_status_text": "",
            "source_page_text": "",
            **(
                {"original_file_name": sanitize_provenance_text(guessed, maximum=256)}
                if guessed
                else {}
            ),
        },
        response_context,
    )
    captured, invalid_reason = _validate_downloaded_document(
        document,
        response_context,
        budget=budget,
    )
    if captured is None:
        return ChannelObservation(
            obligation_key=attempt.obligation_key,
            attempt_id=attempt.attempt_id,
            channel=event.channel,
            attribution=event.attribution,
            valid=False,
            file_name=str(document.get("file_name") or ""),
            failure_reason=invalid_reason or "invalid_input",
        )
    return ChannelObservation(
        obligation_key=attempt.obligation_key,
        attempt_id=attempt.attempt_id,
        channel=event.channel,
        attribution=event.attribution,
        valid=True,
        sha256=captured.sha256,
        size_bytes=captured.size_bytes,
        file_name=captured.file_name,
        artifact=captured,
    )


def _query_visible_download_modal(page: object):
    """Non-blocking immediate check for an already-visible download modal."""
    try:
        modals = page.query_selector_all(".modal.show, .modal.fade.show")  # type: ignore[attr-defined]
    except Exception:
        return None
    for modal in modals or []:
        if modal is None:
            continue
        try:
            if hasattr(modal, "is_visible") and not modal.is_visible():
                continue
            headers = modal.query_selector_all("th")
            header_text = " ".join(str(title.inner_text() or "").strip() for title in headers)
            if "ดาวน์โหลด" not in header_text:
                continue
            rows = modal.query_selector_all("table tbody tr")
            if rows:
                return modal
        except Exception:
            continue
    return None


def _snapshot_download_table_signature(page: object) -> tuple[str, ...]:
    """Snapshot visible download-table row signatures before click so subpage checks don't false-match."""
    try:
        tables = page.query_selector_all("table")  # type: ignore[attr-defined]
    except Exception:
        return ()
    rows_sig: list[str] = []
    for table in tables or []:
        if table is None:
            continue
        try:
            headers = table.query_selector_all("th")
            header_text = " ".join(str(title.inner_text() or "").strip() for title in headers)
            if "ดาวน์โหลด" not in header_text:
                continue
            for row in table.query_selector_all("tbody tr") or []:
                cells = row.query_selector_all("td")
                parts = [str(cell.inner_text() or "").strip() for cell in cells]
                rows_sig.append(" | ".join(part for part in parts if part))
        except Exception:
            continue
    return tuple(rows_sig)


def _has_visible_subpage_download_table(page: object) -> bool:
    """Non-blocking immediate check for a subpage download table."""
    return bool(_snapshot_download_table_signature(page))


def _materialize_failed_response_observations(
    scope: _ClickObservationScope,
    *,
    doc_name: str,
    document_context: dict[str, object] | None,
) -> list[ChannelObservation]:
    has_native = bool(scope.download_events)
    return [
        _extract_and_validate_response(
            resp_event,
            file_label=doc_name,
            document_context=document_context,
            attempt=scope.attempt,
            budget=scope.session.budget,
            has_native_downloads=has_native,
        )
        for resp_event in list(scope.failed_response_events)
    ]


def _materialize_scope_transfers(
    scope: _ClickObservationScope,
    *,
    doc_name: str,
    use_suggested_filename: bool,
    document_context: dict[str, object] | None,
) -> ChannelResolution:
    observations: list[ChannelObservation] = list(scope.unbound_observations)
    has_native = bool(scope.download_events)
    for dl_event in list(scope.download_events):
        scope.mark_download_consumed(dl_event.download)
        suggested = str(getattr(dl_event.download, "suggested_filename", "") or "").strip()
        if use_suggested_filename and suggested:
            resolved_name = suggested
        else:
            ext = Path(suggested).suffix or ".pdf"
            resolved_name = build_safe_filename(doc_name, ext)
        observations.append(
            _extract_and_validate_native_download(
                dl_event,
                source_label=doc_name,
                file_name=resolved_name,
                document_context=document_context,
                attempt=scope.attempt,
                budget=scope.session.budget,
                session=scope.session,
            )
        )
    for resp_event in list(scope.response_events):
        resp_obj = resp_event.response
        resp_req = getattr(resp_obj, "request", None)
        if not _response_has_disallowed_hop(resp_obj) and scope._is_unrelated_background_fetch(
            resp_obj,
            resp_req,
            is_failed_doc=False,
        ):
            observations.append(
                ChannelObservation(
                    obligation_key=scope.attempt.obligation_key,
                    attempt_id=scope.attempt.attempt_id,
                    channel=resp_event.channel,
                    attribution="unattributable_background",
                    valid=False,
                    failure_reason="unattributable_background",
                )
            )
            continue
        observations.append(
            _extract_and_validate_response(
                resp_event,
                file_label=doc_name,
                document_context=document_context,
                attempt=scope.attempt,
                budget=scope.session.budget,
                has_native_downloads=has_native,
            )
        )
    observations.extend(
        _materialize_failed_response_observations(
            scope,
            doc_name=doc_name,
            document_context=document_context,
        )
    )
    return resolve_attempt_observations(scope.attempt, observations)


def _documents_to_observations(
    documents: Sequence[dict[str, object]],
    *,
    attempt: AttemptIdentity,
    channel: str,
    document_context: dict[str, object] | None,
    budget: AcquisitionBudget,
    empty_reason: str,
) -> list[ChannelObservation]:
    if not documents:
        return [
            ChannelObservation(
                obligation_key=attempt.obligation_key,
                attempt_id=attempt.attempt_id,
                channel=channel,
                attribution="attributable",
                valid=False,
                failure_reason=empty_reason,
            )
        ]
    out: list[ChannelObservation] = []
    for doc in documents:
        captured, invalid_reason = _validate_downloaded_document(
            doc,
            document_context or {},
            budget=budget,
        )
        if captured is None:
            out.append(
                ChannelObservation(
                    obligation_key=attempt.obligation_key,
                    attempt_id=attempt.attempt_id,
                    channel=channel,
                    attribution="attributable",
                    valid=False,
                    file_name=str(doc.get("file_name") or "") if isinstance(doc, dict) else None,
                    failure_reason=invalid_reason or "invalid_input",
                )
            )
        else:
            out.append(
                ChannelObservation(
                    obligation_key=attempt.obligation_key,
                    attempt_id=attempt.attempt_id,
                    channel=channel,
                    attribution="attributable",
                    valid=True,
                    sha256=captured.sha256,
                    size_bytes=captured.size_bytes,
                    file_name=captured.file_name,
                    artifact=captured,
                )
            )
    return out


def _popup_may_trigger_download(popup_page: object) -> bool:
    url = _safe_page_url(popup_page).lower()
    if not url or _is_placeholder_browser_page(url):
        return True
    if url.startswith("blob:") or is_show_htmlfile_url(url):
        return False
    if re.search(r"\.(?:pdf|zip|docx?|xlsx?)(?:[?#]|$)", url):
        return False
    return True


def _observe_click_outcome(
    scope: _ClickObservationScope,
    *,
    doc_name: str,
    click_context: str,
    source_doc_label: str,
    document_context: dict[str, object] | None,
    observe_timeout_s: float,
    allow_modal_discovery: bool,
    visited_modal_signatures: set[tuple[str, ...]],
    fallback_url: str | None = None,
    use_suggested_filename: bool = False,
    treat_no_signal_as_timeout: bool = False,
    allow_content_page_capture: bool = True,
    allow_subpage_table_discovery: bool = False,
) -> _ObservedClickResult:
    page = scope.page
    budget = scope.session.budget
    is_real_browser = _page_is_real_playwright(page)
    tick_s = EVENT_POLL_INTERVAL_S if is_real_browser else NEW_PAGE_ACTIONABLE_POLL_INTERVAL_S
    co_arrival_s = CO_ARRIVAL_SETTLE_S if is_real_browser else 0.0
    modal_settle_s = MODAL_CO_ARRIVAL_SETTLE_S if is_real_browser else 0.0
    popup_dl_settle_s = POPUP_DOWNLOAD_SETTLE_S if is_real_browser else 0.0

    start_mono = time.monotonic()
    attempt_deadline = min(budget.deadline_monotonic, start_mono + max(0.05, observe_timeout_s))
    simulated_elapsed = 0.0
    placeholder_deadline_extended = False

    while True:
        budget.check_active()
        scope._discover_legacy_fake_popups()

        # 1. Positive transfer signals (native download, popup download, valid-candidate response,
        # or disallowed-host hop). Failed document-endpoint HTML/JSON responses do NOT preempt UI
        # branches (modals, subpages, ShowHTMLFile, popups, E4514) — they are retained as fallback
        # and attached alongside positive/UI observations.
        if scope.has_positive_transfer_signals():
            if is_real_browser:
                settle_deadline = min(
                    budget.deadline_monotonic,
                    max(attempt_deadline, time.monotonic() + co_arrival_s),
                )
                while True:
                    budget.check_active()
                    now = time.monotonic()
                    quiet_since = now - (scope.last_signal_at or now)
                    if not scope.has_pending_inflight() and quiet_since >= co_arrival_s:
                        break
                    if now >= settle_deadline:
                        if scope.has_pending_inflight():
                            timeout_obs = [
                                *scope.unbound_observations,
                                ChannelObservation(
                                    obligation_key=scope.attempt.obligation_key,
                                    attempt_id=scope.attempt.attempt_id,
                                    channel="response",
                                    attribution="attributable",
                                    valid=False,
                                    failure_reason="timeout",
                                ),
                            ]
                            return _ObservedClickResult(
                                kind="resolved",
                                resolution=resolve_attempt_observations(scope.attempt, timeout_obs),
                            )
                        break
                    _pump_events(page, min(tick_s, max(0.01, settle_deadline - now)))
            resolution = _materialize_scope_transfers(
                scope,
                doc_name=doc_name,
                use_suggested_filename=use_suggested_filename,
                document_context=document_context,
            )
            return _ObservedClickResult(kind="resolved", resolution=resolution)

        # 2. Deterministic missing-file modal (prompt detection, zero retries).
        if _skip_known_missing_file_modal(
            page,
            file_label=doc_name,
            click_context=click_context,
            source_doc_label=source_doc_label,
        ):
            missing_obs = [
                *scope.unbound_observations,
                *_materialize_failed_response_observations(
                    scope,
                    doc_name=doc_name,
                    document_context=document_context,
                ),
                ChannelObservation(
                    obligation_key=scope.attempt.obligation_key,
                    attempt_id=scope.attempt.attempt_id,
                    channel="missing_file_modal",
                    attribution="attributable",
                    valid=False,
                    failure_reason="source_missing",
                ),
            ]
            return _ObservedClickResult(
                kind="resolved",
                resolution=resolve_attempt_observations(scope.attempt, missing_obs),
            )

        # 3. Prompt visible download modal detection (full signature, cycle-safe).
        if allow_modal_discovery:
            modal = _query_visible_download_modal(page)
            if modal is not None:
                sig = _download_modal_signature(modal)
                if sig is not None and sig not in visited_modal_signatures:
                    if modal_settle_s > 0.0:
                        _pump_events(page, min(modal_settle_s, budget.remaining_seconds()))
                        if scope.has_positive_transfer_signals():
                            continue
                    return _ObservedClickResult(kind="modal", modal=modal, modal_signature=sig)

        # 3b. Subpage download table discovery (requires table change whenever pre-click
        # table signature is non-empty, strips #fragment, and verifies allowed origin).
        if allow_subpage_table_discovery:
            current_url_sub = _safe_page_url(page)
            current_table_sig = _snapshot_download_table_signature(page)
            url_sub_base = _strip_url_fragment(current_url_sub)
            url_before_base = _strip_url_fragment(scope.url_before)
            if scope.pre_click_table_signature:
                table_changed = bool(
                    current_table_sig and current_table_sig != scope.pre_click_table_signature
                )
            else:
                table_changed = bool(
                    current_table_sig
                    and ((url_sub_base and url_sub_base != url_before_base) or not is_real_browser)
                )
            if table_changed:
                if modal_settle_s > 0.0:
                    _pump_events(page, min(modal_settle_s, budget.remaining_seconds()))
                    if scope.has_positive_transfer_signals():
                        continue
                current_url_sub = _safe_page_url(page)
                if scope.session.attempt_has_disallowed_request(scope.attempt.attempt_id) or (
                    current_url_sub
                    and not _is_allowed_blob_or_document_origin(
                        current_url_sub, page_url=scope.url_before
                    )
                ):
                    try:
                        page.go_back()  # type: ignore[attr-defined]
                    except Exception:
                        pass
                    obs = [
                        *scope.unbound_observations,
                        *_materialize_failed_response_observations(
                            scope,
                            doc_name=doc_name,
                            document_context=document_context,
                        ),
                        ChannelObservation(
                            obligation_key=scope.attempt.obligation_key,
                            attempt_id=scope.attempt.attempt_id,
                            channel="content_page",
                            attribution="attributable",
                            valid=False,
                            failure_reason="disallowed_download_url",
                        ),
                    ]
                    return _ObservedClickResult(
                        kind="resolved",
                        resolution=resolve_attempt_observations(scope.attempt, obs),
                    )
                return _ObservedClickResult(kind="subpage_table")

        # 4. Same-page navigation or NEW inline document view (diffed vs pre-click snapshot).
        if allow_content_page_capture:
            current_url = _safe_page_url(page)
            navigated = bool(
                _strip_url_fragment(current_url)
                and _strip_url_fragment(current_url) != _strip_url_fragment(scope.url_before)
            )
            has_new_inline = _page_has_inline_document_view(
                page,
                url_before_click=scope.url_before,
                pre_click_urls=scope.pre_click_viewer_urls,
            )
            if navigated or has_new_inline:
                if modal_settle_s > 0.0:
                    _pump_events(page, min(modal_settle_s, budget.remaining_seconds()))
                    if scope.has_positive_transfer_signals():
                        continue
                if scope.session.attempt_has_disallowed_request(scope.attempt.attempt_id) or (
                    current_url
                    and not _is_allowed_blob_or_document_origin(
                        current_url, page_url=scope.url_before
                    )
                ):
                    try:
                        page.go_back()  # type: ignore[attr-defined]
                    except Exception:
                        pass
                    obs = [
                        *scope.unbound_observations,
                        *_materialize_failed_response_observations(
                            scope,
                            doc_name=doc_name,
                            document_context=document_context,
                        ),
                        ChannelObservation(
                            obligation_key=scope.attempt.obligation_key,
                            attempt_id=scope.attempt.attempt_id,
                            channel="content_page",
                            attribution="attributable",
                            valid=False,
                            failure_reason="disallowed_download_url",
                        ),
                    ]
                    return _ObservedClickResult(
                        kind="resolved",
                        resolution=resolve_attempt_observations(scope.attempt, obs),
                    )
                try:
                    content_docs = _save_from_content_page(
                        page,
                        doc_name,
                        document_context=document_context,
                    )
                except (ArtifactValidationError, DownloadAcquisitionError) as exc:
                    obs = [
                        *scope.unbound_observations,
                        *_materialize_failed_response_observations(
                            scope,
                            doc_name=doc_name,
                            document_context=document_context,
                        ),
                        ChannelObservation(
                            obligation_key=scope.attempt.obligation_key,
                            attempt_id=scope.attempt.attempt_id,
                            channel="content_page",
                            attribution="attributable",
                            valid=False,
                            failure_reason=exc.reason,
                        ),
                    ]
                else:
                    obs = [
                        *scope.unbound_observations,
                        *_materialize_failed_response_observations(
                            scope,
                            doc_name=doc_name,
                            document_context=document_context,
                        ),
                        *_documents_to_observations(
                            content_docs,
                            attempt=scope.attempt,
                            channel="content_page",
                            document_context=document_context,
                            budget=budget,
                            empty_reason="content_page_empty",
                        ),
                    ]
                return _ObservedClickResult(
                    kind="resolved",
                    resolution=resolve_attempt_observations(scope.attempt, obs),
                )

        # 5. Verified owned popups (delayed actionable URL + popup-then-download).
        if scope.owned_popups:
            actionable_popups = [
                popup
                for popup in scope.owned_popups
                if not _is_placeholder_browser_page(_safe_page_url(popup))
            ]
            if actionable_popups:
                if popup_dl_settle_s > 0.0 and any(
                    _popup_may_trigger_download(p) for p in actionable_popups
                ):
                    popup_wait_end = min(
                        budget.deadline_monotonic,
                        time.monotonic() + popup_dl_settle_s,
                    )
                    while time.monotonic() < popup_wait_end:
                        budget.check_active()
                        if scope.has_positive_transfer_signals():
                            break
                        _pump_events(
                            page, min(tick_s, max(0.01, popup_wait_end - time.monotonic()))
                        )
                    if scope.has_positive_transfer_signals():
                        continue
                elif modal_settle_s > 0.0:
                    _pump_events(page, min(modal_settle_s, budget.remaining_seconds()))
                    if scope.has_positive_transfer_signals():
                        continue

                observations: list[ChannelObservation] = [
                    *scope.unbound_observations,
                    *_materialize_failed_response_observations(
                        scope,
                        doc_name=doc_name,
                        document_context=document_context,
                    ),
                ]
                for popup_page in actionable_popups:
                    popup_url = _safe_page_url(popup_page)
                    if scope.session.attempt_has_disallowed_request(scope.attempt.attempt_id) or (
                        popup_url
                        and not _is_allowed_blob_or_document_origin(
                            popup_url, page_url=scope.url_before
                        )
                    ):
                        observations.append(
                            ChannelObservation(
                                obligation_key=scope.attempt.obligation_key,
                                attempt_id=scope.attempt.attempt_id,
                                channel="popup_viewer",
                                attribution="attributable",
                                valid=False,
                                failure_reason="disallowed_download_url",
                            )
                        )
                        continue
                    try:
                        tab_docs = _save_from_new_tab(
                            popup_page,
                            doc_name,
                            fallback_url=fallback_url,
                            document_context=document_context,
                        )
                    except (ArtifactValidationError, DownloadAcquisitionError) as exc:
                        observations.append(
                            ChannelObservation(
                                obligation_key=scope.attempt.obligation_key,
                                attempt_id=scope.attempt.attempt_id,
                                channel="popup_viewer",
                                attribution="attributable",
                                valid=False,
                                failure_reason=exc.reason,
                            )
                        )
                    else:
                        observations.extend(
                            _documents_to_observations(
                                tab_docs,
                                attempt=scope.attempt,
                                channel="popup_viewer",
                                document_context=document_context,
                                budget=budget,
                                empty_reason="new_tab_empty",
                            )
                        )
                return _ObservedClickResult(
                    kind="resolved",
                    resolution=resolve_attempt_observations(scope.attempt, observations),
                )
            elif not placeholder_deadline_extended:
                placeholder_deadline_extended = True
                attempt_deadline = min(
                    budget.deadline_monotonic,
                    max(attempt_deadline, time.monotonic() + NEW_PAGE_ACTIONABLE_TIMEOUT_S),
                )

        # 6. Check deadline (wall time or simulated fake-clock elapsed).
        now = time.monotonic()
        if now >= attempt_deadline or (
            not is_real_browser and simulated_elapsed >= max(0.05, observe_timeout_s)
        ):
            if scope.failed_response_events:
                resolution = _materialize_scope_transfers(
                    scope,
                    doc_name=doc_name,
                    use_suggested_filename=use_suggested_filename,
                    document_context=document_context,
                )
                return _ObservedClickResult(kind="resolved", resolution=resolution)
            if scope.has_pending_inflight() or treat_no_signal_as_timeout:
                timeout_obs = [
                    *scope.unbound_observations,
                    ChannelObservation(
                        obligation_key=scope.attempt.obligation_key,
                        attempt_id=scope.attempt.attempt_id,
                        channel="native_download",
                        attribution="attributable",
                        valid=False,
                        failure_reason="timeout",
                    ),
                ]
                return _ObservedClickResult(
                    kind="resolved",
                    resolution=resolve_attempt_observations(scope.attempt, timeout_obs),
                )
            return _ObservedClickResult(
                kind="resolved",
                resolution=resolve_attempt_observations(scope.attempt, scope.unbound_observations),
            )

        wait_slice = min(tick_s, max(0.005, attempt_deadline - now))
        _pump_events(page, wait_slice)
        simulated_elapsed += tick_s


def _quiesce_attempt_before_retry(
    session: _AcquisitionSession,
    attempt: AttemptIdentity,
) -> bool:
    """Verify prior attempt transfers are terminal or cancelled before retrying."""
    budget = session.budget
    clear_site_error_toast(session.page)
    is_real_browser = _page_is_real_playwright(session.page)
    backoff_s = (
        exponential_backoff_delay(
            attempt=max(0, attempt.attempt_number - 1),
            base_seconds=0.15,
            max_seconds=1.0,
        )
        if is_real_browser
        else 0.0
    )
    quiesce_wait = min(
        max(
            backoff_s,
            QUIESCENCE_POLL_TIMEOUT_S if session.inflight_count(attempt.attempt_id) else 0.0,
        ),
        budget.remaining_seconds(),
    )
    if quiesce_wait > 0.0:
        deadline = min(budget.deadline_monotonic, time.monotonic() + quiesce_wait)
        while time.monotonic() < deadline:
            budget.check_active()
            if session.inflight_count(attempt.attempt_id) == 0 and time.monotonic() >= (
                deadline - max(0.0, quiesce_wait - backoff_s)
            ):
                break
            _pump_events(
                session.page, min(EVENT_POLL_INTERVAL_S, max(0.01, deadline - time.monotonic()))
            )
    return session.inflight_count(attempt.attempt_id) == 0


def _dispatch_single_click(page: object, btn: object, *, prefer_native_click: bool) -> None:
    if prefer_native_click:
        click_fn = getattr(btn, "click", None)
        if callable(click_fn):
            try:
                click_fn(timeout=5_000)
                return
            except TypeError:
                click_fn()
                return
    page.evaluate("(el) => el.click()", btn)  # type: ignore[attr-defined]


def _click_meta_has_disallowed_target_url(
    click_meta: dict[str, object] | None,
    *,
    base_url: str,
) -> bool:
    if not click_meta:
        return False
    raw_href_val = click_meta.get("rawHref")
    raw_href = str(
        raw_href_val if raw_href_val is not None else click_meta.get("href") or ""
    ).strip()
    if raw_href and not _is_noop_fragment_href(raw_href, base_url=base_url):
        resolved_href = resolve_http_url(raw_href, base_url=base_url)
        if resolved_href and not is_allowed_download_url(resolved_href):
            return True
    raw_onclick = str(click_meta.get("onclick") or "").strip()
    if raw_onclick:
        resolved_onclick = extract_url_from_onclick(raw_onclick, base_url=base_url)
        if resolved_onclick and not is_allowed_download_url(resolved_onclick):
            return True
    return False


def _execute_obligation_with_retries(
    session: _AcquisitionSession,
    *,
    obligation_key: str,
    target_key: str,
    doc_name: str,
    click_context: str,
    source_doc_label: str,
    resolve_control: Callable[[], object | None],
    document_context: dict[str, object] | None,
    observe_timeout_s: float,
    allow_modal_discovery: bool,
    visited_modal_signatures: set[tuple[str, ...]],
    fallback_url: str | None = None,
    use_suggested_filename: bool = False,
    treat_no_signal_as_timeout: bool = False,
    prefer_native_click: bool = False,
    allow_content_page_capture: bool = True,
    allow_subpage_table_discovery: bool = False,
) -> tuple[_ObservedClickResult | None, str | None, str | None]:
    """Exclusive owner of initiating clicks and bounded validation-triggered retries."""
    budget = session.budget
    last_resolution: ChannelResolution | None = None
    last_status: str | None = None
    last_reason: str | None = None
    attempts_run = 0

    while budget.can_start_attempt(obligation_key):
        control = resolve_control()
        if control is None:
            return None, "unavailable", "missing_download_control"
        click_meta = _extract_click_metadata(control)
        if _click_meta_has_disallowed_target_url(click_meta, base_url=_safe_page_url(session.page)):
            attempt = budget.start_attempt(obligation_key, target_key=target_key)
            disallowed_res = resolve_attempt_observations(
                attempt,
                [
                    ChannelObservation(
                        obligation_key=attempt.obligation_key,
                        attempt_id=attempt.attempt_id,
                        channel="native_download",
                        attribution="attributable",
                        valid=False,
                        failure_reason="disallowed_download_url",
                    )
                ],
            )
            session.record_attempt_evidence(disallowed_res)
            return (
                _ObservedClickResult(kind="resolved", resolution=disallowed_res),
                "failed",
                "disallowed_download_url",
            )
        attempt = budget.start_attempt(obligation_key, target_key=target_key)
        attempts_run += 1

        try:
            with _ClickObservationScope(session, attempt=attempt, click_meta=click_meta) as scope:
                # Acquire rate-limiter BEFORE marking click dispatched (B8).
                limiter = get_default_rate_limiter()
                try:
                    waited_seconds = _acquire_limiter_for_budget(limiter, budget)
                except CircuitOpenError:
                    _record_egp_request_metric("circuit_open")
                    return None, "failed", "circuit_open"
                _observe_rate_limiter_wait_metric(waited_seconds)

                scope.mark_click_dispatched()
                session.record_dispatched_control(click_meta, control=control)
                try:
                    _dispatch_single_click(
                        session.page,
                        control,
                        prefer_native_click=prefer_native_click
                        or _looks_like_modal_open_action(click_meta),
                    )
                except Exception as exc:
                    outcome = _classify_egp_exception(exc)
                    limiter.record_outcome(outcome)
                    _record_egp_request_metric(outcome)
                    raise
                limiter.record_outcome("success")
                _record_egp_request_metric("success")

                observed = _observe_click_outcome(
                    scope,
                    doc_name=doc_name,
                    click_context=click_context,
                    source_doc_label=source_doc_label,
                    document_context=document_context,
                    observe_timeout_s=observe_timeout_s,
                    allow_modal_discovery=allow_modal_discovery,
                    visited_modal_signatures=visited_modal_signatures,
                    fallback_url=fallback_url,
                    use_suggested_filename=use_suggested_filename,
                    treat_no_signal_as_timeout=treat_no_signal_as_timeout,
                    allow_content_page_capture=allow_content_page_capture,
                    allow_subpage_table_discovery=allow_subpage_table_discovery,
                )
        except AcquisitionCancelledError:
            return None, "timeout", "lease_lost"
        except AcquisitionDeadlineExceededError:
            return None, "timeout", "timeout"
        except Exception as exc:
            reason = typed_failure_reason(exc)
            last_status = "timeout" if reason in {"timeout", "lease_lost"} else "failed"
            last_reason = reason
            if not budget.can_start_attempt(obligation_key):
                break
            if not _quiesce_attempt_before_retry(session, attempt):
                return None, "failed", "quiescence_unproven"
            continue

        if observed.kind in {"modal", "subpage_table"}:
            return observed, None, None

        resolution = observed.resolution
        assert resolution is not None
        session.record_attempt_evidence(resolution)
        last_resolution = resolution
        last_status = resolution.status
        last_reason = resolution.reason

        if resolution.status == "valid":
            return observed, "valid", None
        if resolution.status == "unavailable":
            return observed, "unavailable", resolution.reason or "source_missing"
        if resolution.status == "no_signal":
            return observed, None, None
        if not resolution.retryable or not budget.can_start_attempt(obligation_key):
            break
        if not _quiesce_attempt_before_retry(session, attempt):
            return None, "failed", "quiescence_unproven"

    if budget.is_cancelled():
        return None, "timeout", "lease_lost"
    if budget.is_expired():
        return None, "timeout", "timeout"
    if attempts_run >= budget.max_attempts and last_reason not in {
        "ambiguous_channel_conflict",
        "source_missing",
        "disallowed_download_url",
        "circuit_open",
        "quiescence_unproven",
        "lease_lost",
        "timeout",
    }:
        return (
            _ObservedClickResult(kind="resolved", resolution=last_resolution)
            if last_resolution is not None
            else None,
            last_status or "failed",
            "attempts_exhausted",
        )
    return (
        _ObservedClickResult(kind="resolved", resolution=last_resolution)
        if last_resolution is not None
        else None,
        last_status or "failed",
        last_reason or "document_target_failed",
    )


def collect_downloaded_documents(
    page,
    *,
    source_status_text: str = "",
    source_page_text: str = "",
    project_state: str | None = None,
    timeout_s: float | None = None,
    deadline_monotonic: float | None = None,
    cancellation_event: threading.Event | None = None,
    max_attempts: int = MAX_ACQUISITION_ATTEMPTS,
) -> DocumentCollectionResult:
    session, owns_session = _get_or_create_session(
        page,
        timeout_s=timeout_s,
        deadline_monotonic=deadline_monotonic,
        cancellation_event=cancellation_event,
        max_attempts=max_attempts,
    )
    if owns_session:
        with session:
            return _collect_downloaded_documents_in_session(
                session,
                source_status_text=source_status_text,
                source_page_text=source_page_text,
                project_state=project_state,
            )
    return _collect_downloaded_documents_in_session(
        session,
        source_status_text=source_status_text,
        source_page_text=source_page_text,
        project_state=project_state,
    )


def _collect_downloaded_documents_in_session(
    session: _AcquisitionSession,
    *,
    source_status_text: str = "",
    source_page_text: str = "",
    project_state: str | None = None,
) -> DocumentCollectionResult:
    page = session.page
    budget = session.budget
    downloaded_documents: list[CapturedArtifact] = []
    seen_files: dict[tuple[str, str, str, str, str, str], int] = {}
    seen_obligation_keys: set[str] = set()
    target_outcomes: list[DocumentTargetOutcome] = []
    target_collection_failed = False
    detail_url = _get_page_url(page)
    safe_detail_url = sanitize_url_for_log(detail_url)
    document_context = _build_document_context(
        source_status_text=source_status_text,
        source_page_text=source_page_text,
        project_state=project_state,
    )

    def _unique_obligation_key(proposed: str) -> str:
        candidate = sanitize_evidence_text(proposed, maximum=120) or "obligation"
        if candidate not in seen_obligation_keys:
            seen_obligation_keys.add(candidate)
            return candidate
        suffix = 1
        while f"{candidate}:{suffix}" in seen_obligation_keys:
            suffix += 1
        resolved = f"{candidate}:{suffix}"
        seen_obligation_keys.add(resolved)
        return resolved

    dismiss_modal(page)
    for target_index, target_doc in enumerate(DOCS_TO_DOWNLOAD):
        if budget.is_expired():
            target_collection_failed = True
            expired_reason = "lease_lost" if budget.is_cancelled() else "timeout"
            target_outcomes.append(
                DocumentTargetOutcome(
                    obligation_key=_unique_obligation_key(f"target:{target_index}"),
                    target_key=str(target_doc),
                    status="timeout",
                    required=True,
                    reason=expired_reason,
                )
            )
            break

        started_at = time.monotonic()
        _trace_document_progress(
            "target_start",
            target_doc=target_doc,
            project_state=project_state or "",
            source_status_text=source_status_text,
        )
        child_failures: list[tuple[str, str]] = []
        child_failure_keys: list[tuple[str, str, str]] = []
        target_status: str | None = None
        target_reason: str | None = None
        target_present = False
        try:
            if _callable_accepts_kwarg(_download_one_document, "parent_obligation_key"):
                target_documents = _download_one_document(
                    page,
                    target_doc,
                    document_context=document_context,
                    parent_obligation_key=f"target:{target_index}",
                )
            else:
                target_documents = _download_one_document(
                    page, target_doc, document_context=document_context
                )
            target_present = bool(
                getattr(target_documents, "target_present", bool(target_documents))
            )
            target_status = getattr(target_documents, "outcome_status", None)
            target_reason = getattr(target_documents, "outcome_reason", None)
            raw_failure_keys = getattr(target_documents, "child_failure_keys", None)
            if isinstance(raw_failure_keys, list) and raw_failure_keys:
                child_failure_keys.extend(raw_failure_keys)
            else:
                raw_failures = getattr(target_documents, "child_failures", None)
                if isinstance(raw_failures, list):
                    child_failures.extend(raw_failures)
        except Exception as exc:
            target_collection_failed = True
            target_present = True
            reason = _document_validation_reason(exc)
            if isinstance(exc, KnownMissingFileModal):
                target_status = "unavailable"
            elif isinstance(
                exc,
                (
                    TimeoutError,
                    PlaywrightTimeout,
                    AcquisitionCancelledError,
                    AcquisitionDeadlineExceededError,
                ),
            ) or (isinstance(exc, ArtifactValidationError) and exc.reason == "timeout"):
                target_status = "timeout"
            elif isinstance(exc, DownloadAcquisitionError):
                target_status = "failed"
            elif isinstance(exc, ArtifactValidationError):
                target_status = "invalid"
            else:
                target_status = "failed"
            target_reason = reason
            child_failures.append((target_status, reason))
            logger.warning(
                "e-GP document target collection failed; continuing",
                extra={
                    "egp_event": "document_target_failed",
                    "target_doc": target_doc,
                    "project_detail_url": safe_detail_url,
                    "failure_reason": reason,
                },
            )
            _trace_document_progress(
                "target_failed",
                target_doc=target_doc,
                elapsed_ms=int((time.monotonic() - started_at) * 1000),
                failure_reason=reason,
            )
            target_documents = []

        try:
            target_document_items = list(target_documents)
        except TypeError:
            target_document_items = []
            target_present = True
            child_failures.append(("failed", "document_target_failed"))

        raw_child_obligation_keys = getattr(target_documents, "child_obligation_keys", None)
        valid_child_count = 0
        for child_index, document in enumerate(target_document_items):
            declared_key = ""
            if (
                isinstance(raw_child_obligation_keys, list)
                and child_index < len(raw_child_obligation_keys)
                and raw_child_obligation_keys[child_index]
            ):
                declared_key = str(raw_child_obligation_keys[child_index]).strip()
            elif isinstance(document, dict) and document.get("_obligation_key"):
                declared_key = str(document.get("_obligation_key") or "").strip()
            if declared_key and not declared_key.startswith(f"target:{target_index}"):
                declared_key = f"target:{target_index}:{declared_key}"
            child_key = _unique_obligation_key(
                declared_key or f"target:{target_index}:child:{child_index}"
            )
            captured, invalid_reason = _validate_downloaded_document(
                document, document_context, budget=budget
            )
            if captured is None:
                target_collection_failed = True
                fail_status = "timeout" if invalid_reason == "timeout" else "invalid"
                target_outcomes.append(
                    DocumentTargetOutcome(
                        obligation_key=child_key,
                        target_key=str(target_doc),
                        status=fail_status,
                        required=True,
                        reason=invalid_reason or "invalid_input",
                    )
                )
                continue
            valid_child_count += 1
            dedupe_key = (
                captured.parent_section_label.casefold(),
                captured.source_target_key.casefold(),
                captured.observed_phase_context.casefold(),
                captured.source_label.casefold(),
                captured.file_name.casefold(),
                captured.sha256.casefold(),
            )
            if dedupe_key in seen_files:
                artifact_idx = seen_files[dedupe_key]
            else:
                artifact_idx = len(downloaded_documents)
                seen_files[dedupe_key] = artifact_idx
                downloaded_documents.append(captured)
            target_outcomes.append(
                DocumentTargetOutcome(
                    obligation_key=child_key,
                    target_key=str(target_doc),
                    status="valid",
                    required=True,
                    artifact_index=artifact_idx,
                )
            )

        for failure_key, fail_status, fail_reason in child_failure_keys:
            target_collection_failed = True
            target_outcomes.append(
                DocumentTargetOutcome(
                    obligation_key=_unique_obligation_key(
                        f"target:{target_index}:{failure_key}"
                        if not failure_key.startswith(f"target:{target_index}")
                        else failure_key
                    ),
                    target_key=str(target_doc),
                    status=fail_status,
                    required=True,
                    reason=fail_reason,
                )
            )

        for failure_index, (fail_status, fail_reason) in enumerate(child_failures):
            target_collection_failed = True
            target_outcomes.append(
                DocumentTargetOutcome(
                    obligation_key=_unique_obligation_key(
                        f"target:{target_index}:failure:{failure_index}"
                    ),
                    target_key=str(target_doc),
                    status=fail_status,
                    required=True,
                    reason=fail_reason,
                )
            )

        has_any_child_failure = bool(child_failures or child_failure_keys)
        if valid_child_count == 0 and not has_any_child_failure:
            if target_status in {"invalid", "unavailable", "timeout", "failed"}:
                target_collection_failed = True
                fallback_reason = target_reason or (
                    "source_missing"
                    if target_status == "unavailable"
                    else ("timeout" if target_status == "timeout" else "document_target_failed")
                )
                target_outcomes.append(
                    DocumentTargetOutcome(
                        obligation_key=_unique_obligation_key(f"target:{target_index}"),
                        target_key=str(target_doc),
                        status=target_status,
                        required=True,
                        reason=fallback_reason,
                    )
                )
            elif target_present:
                target_collection_failed = True
                target_outcomes.append(
                    DocumentTargetOutcome(
                        obligation_key=_unique_obligation_key(f"target:{target_index}"),
                        target_key=str(target_doc),
                        status="failed",
                        required=True,
                        reason=target_reason or "document_target_failed",
                    )
                )
            else:
                target_outcomes.append(
                    DocumentTargetOutcome(
                        obligation_key=_unique_obligation_key(f"target:{target_index}"),
                        target_key=str(target_doc),
                        status="absent",
                        required=False,
                    )
                )
        elif (
            target_status in {"invalid", "unavailable", "timeout", "failed"}
            and not has_any_child_failure
        ):
            target_collection_failed = True
            target_outcomes.append(
                DocumentTargetOutcome(
                    obligation_key=_unique_obligation_key(f"target:{target_index}:status"),
                    target_key=str(target_doc),
                    status=target_status,
                    required=True,
                    reason=target_reason
                    or ("source_missing" if target_status == "unavailable" else target_status),
                )
            )

        _trace_document_progress(
            "target_finished",
            target_doc=target_doc,
            document_count=len(downloaded_documents),
            elapsed_ms=int((time.monotonic() - started_at) * 1000),
        )
        if not budget.is_expired():
            _ensure_project_detail_page(page, detail_url=detail_url)

    if budget.is_expired() or (downloaded_documents and not target_collection_failed):
        if downloaded_documents and not target_collection_failed:
            _trace_document_progress(
                "fallback_skipped",
                reason="targeted_downloads_succeeded",
                document_count=len(downloaded_documents),
            )
        return DocumentCollectionResult(
            downloaded_documents,
            target_outcomes=tuple(target_outcomes),
            acquisition_evidence=session.sanitized_evidence(),
        )

    fallback_started_at = time.monotonic()
    _trace_document_progress("fallback_start", detail_url=safe_detail_url)
    try:
        fallback_documents = _collect_detail_page_link_documents(
            page,
            detail_url=detail_url,
            document_context=document_context,
        )
    except Exception as exc:
        fallback_status = (
            "timeout"
            if isinstance(
                exc,
                (
                    TimeoutError,
                    PlaywrightTimeout,
                    AcquisitionCancelledError,
                    AcquisitionDeadlineExceededError,
                ),
            )
            else "failed"
        )
        target_outcomes.append(
            DocumentTargetOutcome(
                obligation_key=_unique_obligation_key("fallback:detail_page"),
                target_key="detail_page",
                status=fallback_status,
                required=True,
                reason=_document_validation_reason(exc),
            )
        )
        fallback_documents = []
    fallback_child_keys = getattr(fallback_documents, "child_obligation_keys", None)
    for index, document in enumerate(fallback_documents):
        proposed_fb_key = (
            str(fallback_child_keys[index]).strip()
            if isinstance(fallback_child_keys, list)
            and index < len(fallback_child_keys)
            and fallback_child_keys[index]
            else f"fallback:{index}"
        )
        fb_key = _unique_obligation_key(proposed_fb_key)
        captured, invalid_reason = _validate_downloaded_document(
            document, document_context, budget=budget
        )
        if captured is None:
            target_outcomes.append(
                DocumentTargetOutcome(
                    obligation_key=fb_key,
                    target_key="detail_page",
                    status="timeout" if invalid_reason == "timeout" else "invalid",
                    required=True,
                    reason=invalid_reason or "invalid_input",
                )
            )
            continue
        dedupe_key = (
            captured.parent_section_label.casefold(),
            captured.source_target_key.casefold(),
            captured.observed_phase_context.casefold(),
            captured.source_label.casefold(),
            captured.file_name.casefold(),
            captured.sha256.casefold(),
        )
        if dedupe_key in seen_files:
            artifact_idx = seen_files[dedupe_key]
        else:
            artifact_idx = len(downloaded_documents)
            seen_files[dedupe_key] = artifact_idx
            downloaded_documents.append(captured)
        target_outcomes.append(
            DocumentTargetOutcome(
                obligation_key=fb_key,
                target_key="detail_page",
                status="valid",
                required=True,
                artifact_index=artifact_idx,
            )
        )
    fallback_failure_keys = getattr(fallback_documents, "child_failure_keys", None)
    if isinstance(fallback_failure_keys, list) and fallback_failure_keys:
        for failure_key, failure_status, failure_reason in fallback_failure_keys:
            target_outcomes.append(
                DocumentTargetOutcome(
                    obligation_key=_unique_obligation_key(failure_key),
                    target_key="detail_page",
                    status=failure_status,
                    required=True,
                    reason=failure_reason,
                )
            )
    else:
        fallback_child_failures = getattr(fallback_documents, "child_failures", None)
        if isinstance(fallback_child_failures, list):
            for failure_index, (failure_status, failure_reason) in enumerate(
                fallback_child_failures
            ):
                target_outcomes.append(
                    DocumentTargetOutcome(
                        obligation_key=_unique_obligation_key(f"fallback:failure:{failure_index}"),
                        target_key="detail_page",
                        status=failure_status,
                        required=True,
                        reason=failure_reason,
                    )
                )
    _trace_document_progress(
        "fallback_finished",
        document_count=len(downloaded_documents),
        elapsed_ms=int((time.monotonic() - fallback_started_at) * 1000),
    )
    return DocumentCollectionResult(
        downloaded_documents,
        target_outcomes=tuple(target_outcomes),
        acquisition_evidence=session.sanitized_evidence(),
    )


def ingest_downloaded_documents(
    *,
    artifact_root: Path | str,
    database_url: str | None,
    tenant_id: str,
    project_id: str,
    downloaded_documents: DocumentCollectionResult | Sequence[dict[str, object]],
    artifact_storage_backend: str = "local",
    artifact_bucket: str | None = None,
    artifact_prefix: str = "",
    supabase_url: str | None = None,
    supabase_service_role_key: str | None = None,
    storage_credentials_secret: str | None = None,
    google_drive_oauth_config: GoogleDriveOAuthConfig | None = None,
    google_drive_client: object | None = None,
    onedrive_oauth_config: OneDriveOAuthConfig | None = None,
    onedrive_client: object | None = None,
    run_id: str | None = None,
    task_id: str | None = None,
    origin: str = "worker",
    operation_key: str | None = None,
    source_status_text: str = "",
    raw_snapshot: dict[str, object] | None = None,
    allow_promotion: bool = True,
    execution_result_sink: list[object] | None = None,
) -> list:
    use_coordinator = (
        database_url is not None
        and ingest_document_artifact is _DEFAULT_INGEST_DOCUMENT_ARTIFACT
        and (
            run_id is not None
            or operation_key is not None
            or isinstance(downloaded_documents, DocumentCollectionResult)
        )
    )
    if use_coordinator:
        execution = execute_captured_documents(
            artifact_root=artifact_root,
            database_url=database_url,
            artifact_storage_backend=artifact_storage_backend,
            artifact_bucket=artifact_bucket,
            artifact_prefix=artifact_prefix,
            supabase_url=supabase_url,
            supabase_service_role_key=supabase_service_role_key,
            storage_credentials_secret=storage_credentials_secret,
            google_drive_oauth_config=google_drive_oauth_config,
            google_drive_client=google_drive_client,
            onedrive_oauth_config=onedrive_oauth_config,
            onedrive_client=onedrive_client,
            tenant_id=tenant_id,
            project_id=project_id,
            downloaded_documents=downloaded_documents,
            origin=origin,
            run_id=run_id,
            task_id=task_id,
            operation_key=operation_key,
            source_status_text=source_status_text,
            raw_snapshot=raw_snapshot,
            allow_promotion=allow_promotion,
        )
        if execution_result_sink is not None:
            execution_result_sink.append(execution)
        return list(execution.stored_documents)

    results = []
    document_count = len(downloaded_documents)
    for index, document in enumerate(downloaded_documents, start=1):
        file_name = str(document["file_name"])
        source_label = str(document.get("source_label") or "")
        source_status_text = str(document.get("source_status_text") or "")
        source_page_text = str(document.get("source_page_text") or "")
        project_state = (
            str(document["project_state"]) if document.get("project_state") is not None else None
        )
        logger.info(
            "Document ingest started for %s",
            file_name,
            extra={
                "egp_event": "document_ingest_started",
                "tenant_id": tenant_id,
                "project_id": project_id,
                "file_name": file_name,
                "source_label": source_label,
                "source_status_text": source_status_text,
                "document_index": index,
                "document_count": document_count,
            },
        )
        try:
            result = ingest_document_artifact(
                artifact_root=artifact_root,
                database_url=database_url,
                artifact_storage_backend=artifact_storage_backend,
                artifact_bucket=artifact_bucket,
                artifact_prefix=artifact_prefix,
                supabase_url=supabase_url,
                supabase_service_role_key=supabase_service_role_key,
                storage_credentials_secret=storage_credentials_secret,
                google_drive_oauth_config=google_drive_oauth_config,
                google_drive_client=google_drive_client,
                onedrive_oauth_config=onedrive_oauth_config,
                onedrive_client=onedrive_client,
                tenant_id=tenant_id,
                project_id=project_id,
                file_name=file_name,
                file_bytes=bytes(document["file_bytes"]),
                source_label=source_label,
                source_status_text=source_status_text,
                source_page_text=source_page_text,
                project_state=project_state,
                parent_section_label=str(document.get("parent_section_label") or ""),
                source_target_key=str(document.get("source_target_key") or ""),
                observed_phase_context=str(document.get("observed_phase_context") or "unknown"),
                original_file_name=str(document.get("original_file_name") or ""),
            )
        except Exception:
            logger.exception(
                "Document ingest failed for %s",
                file_name,
                extra={
                    "egp_event": "document_ingest_failed",
                    "tenant_id": tenant_id,
                    "project_id": project_id,
                    "file_name": file_name,
                    "source_label": source_label,
                    "source_status_text": source_status_text,
                    "document_index": index,
                    "document_count": document_count,
                },
            )
            raise
        logger.info(
            "Document ingest succeeded for %s",
            file_name,
            extra={
                "egp_event": "document_ingest_succeeded",
                "tenant_id": tenant_id,
                "project_id": project_id,
                "file_name": file_name,
                "source_label": source_label,
                "source_status_text": source_status_text,
                "document_index": index,
                "document_count": document_count,
                "document_created": result.created,
                "document_id": result.document.id,
                "document_sha256": result.document.sha256,
                "document_type": result.document.document_type.value,
                "document_phase": result.document.document_phase.value,
                "storage_key": result.document.storage_key,
                "managed_backup_storage_key": result.document.managed_backup_storage_key,
            },
        )
        results.append(result)
    return results


def _download_one_document(
    page,
    target_doc: str,
    *,
    document_context: dict[str, object] | None = None,
    parent_obligation_key: str = "",
) -> list[dict[str, object]]:
    target_present = False
    _trace_document_progress("target_prepare_start", target_doc=target_doc)
    dismiss_modal(page)
    _trace_document_progress("target_prepare_finished", target_doc=target_doc)
    is_final_tor_target = target_doc == "เอกสารประกวดราคา"
    _trace_document_progress("table_scan_start", target_doc=target_doc)
    downloadable_rows = _wait_for_downloadable_detail_rows(page)
    _trace_document_progress(
        "table_scan_finished",
        target_doc=target_doc,
        row_count=len(downloadable_rows),
    )

    for row in downloadable_rows:
        cells = row.query_selector_all("td")
        if len(cells) < 2:
            continue
        doc_name = ""
        for cell in cells:
            text = cell.inner_text().strip()
            if _matches_target_document_label(target_doc, text):
                doc_name = text
                break
        if not doc_name:
            continue
        target_present = True
        _trace_document_progress("row_matched", target_doc=target_doc, doc_name=doc_name)
        clickable = _row_download_clickable(row, cells) or cells[-1]
        _trace_document_progress("clickable_selected", target_doc=target_doc, doc_name=doc_name)
        scoped_context = _with_scoped_provenance(
            document_context,
            parent_section_label=doc_name,
            source_target_key=target_doc,
            observed_phase_context=_derive_observed_phase_context(doc_name),
        )
        if is_draft_tor_doc_label(doc_name):
            dismiss_modal(page)
            if _callable_accepts_kwarg(_handle_subpage_download, "parent_obligation_key"):
                subpage_docs = _handle_subpage_download(
                    page,
                    clickable,
                    include_label=lambda label: is_tor_file(label),
                    source_doc_label=doc_name,
                    document_context=scoped_context,
                    parent_obligation_key=parent_obligation_key,
                )
            else:
                subpage_docs = _handle_subpage_download(
                    page,
                    clickable,
                    include_label=lambda label: is_tor_file(label),
                    source_doc_label=doc_name,
                    document_context=scoped_context,
                )
            return _target_download_result(
                subpage_docs,
                target_present=True,
                dispatched=True,
            )
        if _callable_accepts_kwarg(_handle_direct_or_page_download, "parent_obligation_key"):
            downloaded = _handle_direct_or_page_download(
                page,
                clickable,
                doc_name,
                document_context=scoped_context,
                parent_obligation_key=parent_obligation_key,
            )
        else:
            downloaded = _handle_direct_or_page_download(
                page,
                clickable,
                doc_name,
                document_context=scoped_context,
            )
        if downloaded is not None:
            if is_final_tor_target:
                orig_keys = getattr(downloaded, "child_obligation_keys", None)
                filtered: list[dict[str, object]] = []
                filtered_keys: list[str] = []
                for idx, document in enumerate(downloaded):
                    if _downloaded_document_matches_target(
                        target_doc,
                        document,
                        fallback_label=doc_name,
                    ):
                        filtered.append(document)
                        if isinstance(orig_keys, list) and idx < len(orig_keys):
                            filtered_keys.append(orig_keys[idx])
                return _target_download_result(
                    filtered,
                    target_present=True,
                    outcome_status=getattr(downloaded, "outcome_status", None),
                    outcome_reason=getattr(downloaded, "outcome_reason", None),
                    child_failures=getattr(downloaded, "child_failures", None),
                    child_failure_keys=getattr(downloaded, "child_failure_keys", None),
                    child_obligation_keys=filtered_keys if filtered_keys else None,
                    dispatched=True,
                )
            return _target_download_result(downloaded, target_present=True, dispatched=True)
        if target_doc == "ประกาศเชิญชวน":
            return _target_download_result(
                _call_download_documents_from_current_view(
                    page,
                    include_label=lambda label: "ประกาศเชิญชวน" in label,
                    source_doc_label=doc_name,
                    document_context=scoped_context,
                    parent_obligation_key=parent_obligation_key,
                ),
                target_present=True,
            )
        if is_final_tor_target:
            return _target_download_result(
                _call_download_documents_from_current_view(
                    page,
                    include_label=lambda label: (
                        is_tor_file(label) and not is_draft_tor_doc_label(label)
                    ),
                    source_doc_label=doc_name,
                    document_context=scoped_context,
                    parent_obligation_key=parent_obligation_key,
                ),
                target_present=True,
            )
    return _target_download_result([], target_present=target_present)


def _wait_for_downloadable_detail_rows(page, *, attempts: int = 8) -> list[object]:
    session = _ACTIVE_ACQUISITION_SESSION.get()
    budget = session.budget if session is not None else None
    for attempt in range(attempts):
        if budget is not None and budget.is_expired():
            return []
        rows = _iter_downloadable_detail_rows(page)
        if rows or attempt == attempts - 1:
            return rows
        sleep_s = 0.25 if budget is None else min(0.25, budget.remaining_seconds())
        if sleep_s <= 0.0:
            return []
        _sleep(sleep_s)
    return []


def _iter_downloadable_detail_rows(page) -> list[object]:
    try:
        tables = page.query_selector_all("table")
    except Exception:
        return []
    downloadable_rows: list[object] = []
    for table in tables:
        rows = _detail_page_table_rows(table)
        if _table_has_download_table_header(table):
            downloadable_rows.extend(rows)
            continue
        downloadable_rows.extend(
            row for row in rows if _row_download_clickable(row, row.query_selector_all("td"))
        )
    return downloadable_rows


def _table_has_download_table_header(table) -> bool:
    header_combined = " ".join(
        header.inner_text().strip() for header in table.query_selector_all("th")
    )
    return "ดูข้อมูล" in header_combined or "ดาวน์โหลด" in header_combined


def _table_has_downloadable_document_rows(table, rows: list[object]) -> bool:
    if _table_has_download_table_header(table):
        return True
    return any(
        _row_download_clickable(row, row.query_selector_all("td")) is not None for row in rows
    )


def _row_download_clickable(row, cells: list[object]) -> object | None:
    for cell in reversed(cells):
        clickable = cell.query_selector(
            "a[href], a[onclick], button:not([disabled]), [role='button'], [onclick]"
        ) or cell.query_selector("a, button, [role='button'], [onclick]")
        if clickable is not None:
            return clickable
    try:
        return row.query_selector(
            "a[href], a[onclick], button:not([disabled]), [role='button'], [onclick]"
        ) or row.query_selector("a, button, [role='button'], [onclick]")
    except Exception:
        return None


def _downloaded_document_matches_target(
    target_doc: str,
    document: dict[str, object],
    *,
    fallback_label: str,
) -> bool:
    if target_doc != "เอกสารประกวดราคา":
        return True
    parent_section = str(document.get("parent_section_label") or "")
    # Retain validated children acquired under an explicit final-TOR parent so downstream
    # canonical classification can surface draft/type conflicts instead of dropping evidence.
    if is_final_tor_doc_label(parent_section) or is_final_tor_doc_label(fallback_label):
        return True
    child_candidates = (
        str(document.get("source_label") or ""),
        str(document.get("file_name") or ""),
        str(document.get("original_file_name") or ""),
    )
    if any(has_draft_tor_markers(candidate) for candidate in child_candidates):
        return False
    return any(is_final_tor_doc_label(candidate) for candidate in child_candidates)


def _should_probe_invitation_modal(
    doc_name: str,
    click_meta: dict[str, object] | None,
) -> bool:
    if "เชิญชวน" not in str(doc_name or ""):
        return False
    href = str((click_meta or {}).get("href") or "").strip()
    if href:
        return False
    tag = str((click_meta or {}).get("tag") or "").strip().casefold()
    text_content = str((click_meta or {}).get("textContent") or "").strip()
    return tag in {"", "td", "tr", "span", "div", "i"} or "เชิญชวน" in text_content


def _handle_invitation_modal_download(
    page,
    btn,
    doc_name: str,
    *,
    document_context: dict[str, object] | None = None,
) -> list[dict[str, object]] | None:
    click_meta = _extract_click_metadata(btn)
    if not _should_probe_invitation_modal(doc_name, click_meta):
        return None

    clear_site_error_toast(page)
    session, owns_session = _get_or_create_session(page)

    def _run() -> list[dict[str, object]]:
        scoped_context = _with_scoped_provenance(
            document_context,
            parent_section_label=doc_name or None,
            source_target_key=doc_name or None,
            observed_phase_context=_derive_observed_phase_context(
                doc_name,
                inherited=str((document_context or {}).get("observed_phase_context") or "unknown"),
            ),
        )
        _trace_document_progress("invitation_modal_click_start", source_label=doc_name)
        observed, status, reason = _execute_obligation_with_retries(
            session,
            obligation_key=f"invitation:{sanitize_evidence_text(doc_name, maximum=80) or 'open'}",
            target_key=doc_name,
            doc_name=doc_name,
            click_context="invitation_modal_probe",
            source_doc_label=doc_name,
            resolve_control=lambda: btn,
            document_context=scoped_context,
            observe_timeout_s=_followup_timeout_for_document(
                doc_name, click_meta, document_context=scoped_context
            ),
            allow_modal_discovery=True,
            visited_modal_signatures=set(),
            fallback_url=None,
            use_suggested_filename=False,
            treat_no_signal_as_timeout=False,
            prefer_native_click=False,
        )
        _trace_document_progress("invitation_modal_click_finished", source_label=doc_name)
        if observed is not None and observed.kind == "modal":
            _trace_document_progress("invitation_modal_found", source_label=doc_name)
            return _call_download_documents_from_current_view(
                page,
                include_label=lambda label: True,
                source_doc_label=doc_name,
                document_context=scoped_context,
                current_modal_signature=observed.modal_signature,
                parent_obligation_key="invitation",
            )
        if observed is not None and observed.resolution is not None and status == "valid":
            return _TargetDownloadResult(
                [art.to_dict() for art in observed.resolution.artifacts],
                target_present=True,
                dispatched=True,
            )
        if status in {"unavailable", "invalid", "timeout", "failed"}:
            fail_reason = reason or (
                "source_missing" if status == "unavailable" else "document_target_failed"
            )
            return _TargetDownloadResult(
                [],
                target_present=True,
                outcome_status=status,
                outcome_reason=fail_reason,
                child_failures=[(status, fail_reason)],
                dispatched=True,
            )
        # Dispatched click yielded no_signal: never fall through to a second implicit click (B11).
        return _TargetDownloadResult(
            [],
            target_present=True,
            outcome_status="failed",
            outcome_reason="invitation_no_signal",
            child_failures=[("failed", "invitation_no_signal")],
            dispatched=True,
        )

    if owns_session:
        with session:
            return _run()
    return _run()


def _collect_detail_page_link_documents(
    page,
    *,
    detail_url: str,
    document_context: dict[str, object] | None = None,
) -> list[dict[str, object]]:
    session = _ACTIVE_ACQUISITION_SESSION.get()
    downloaded_documents: list[dict[str, object]] = []
    child_obligation_keys: list[str] = []
    child_failures: list[tuple[str, str]] = []
    child_failure_keys: list[tuple[str, str, str]] = []
    candidate_count = 0
    for candidate_idx, (label, download_button) in enumerate(
        _iter_detail_page_fallback_candidates(page)
    ):
        click_meta = _extract_click_metadata(download_button)
        if session is not None and session.has_dispatched_control(
            click_meta, control=download_button
        ):
            continue
        candidate_count += 1
        label_slug = sanitize_evidence_text(label, maximum=48) or f"doc_{candidate_idx}"
        cand_key = f"fallback:candidate:{candidate_idx}:{label_slug}"
        cand_context = _with_scoped_provenance(
            document_context,
            parent_section_label=label or None,
            source_target_key="detail_page",
            observed_phase_context=_derive_observed_phase_context(label),
        )
        try:
            if _callable_accepts_kwarg(_handle_direct_or_page_download, "parent_obligation_key"):
                downloaded = _handle_direct_or_page_download(
                    page,
                    download_button,
                    label,
                    document_context=cand_context,
                    parent_obligation_key=cand_key,
                )
            else:
                downloaded = _handle_direct_or_page_download(
                    page,
                    download_button,
                    label,
                    document_context=cand_context,
                )
        except DownloadAcquisitionError as exc:
            child_failures.append(("failed", exc.reason))
            child_failure_keys.append((cand_key, "failed", exc.reason))
            downloaded = None
        except ArtifactValidationError as exc:
            status = "timeout" if exc.reason == "timeout" else "invalid"
            child_failures.append((status, exc.reason))
            child_failure_keys.append((cand_key, status, exc.reason))
            downloaded = None
        except KnownMissingFileModal:
            child_failures.append(("unavailable", "source_missing"))
            child_failure_keys.append((cand_key, "unavailable", "source_missing"))
            downloaded = None
        except (
            TimeoutError,
            PlaywrightTimeout,
            AcquisitionCancelledError,
            AcquisitionDeadlineExceededError,
        ) as exc:
            reason = typed_failure_reason(exc)
            child_failures.append(("timeout", reason))
            child_failure_keys.append((cand_key, "timeout", reason))
            downloaded = None
        except Exception as exc:
            reason = _document_validation_reason(exc)
            child_failures.append(("failed", reason))
            child_failure_keys.append((cand_key, "failed", reason))
            downloaded = None
        else:
            nested_failures = getattr(downloaded, "child_failures", None)
            nested_failure_keys = getattr(downloaded, "child_failure_keys", None)
            nested_ok_keys = getattr(downloaded, "child_obligation_keys", None)
            if downloaded:
                for doc_idx, doc in enumerate(downloaded):
                    downloaded_documents.append(doc)
                    if (
                        isinstance(nested_ok_keys, list)
                        and doc_idx < len(nested_ok_keys)
                        and nested_ok_keys[doc_idx]
                    ):
                        child_obligation_keys.append(nested_ok_keys[doc_idx])
                    else:
                        child_obligation_keys.append(
                            cand_key if len(downloaded) == 1 else f"{cand_key}:{doc_idx}"
                        )
                if isinstance(nested_failure_keys, list) and nested_failure_keys:
                    child_failure_keys.extend(nested_failure_keys)
                if isinstance(nested_failures, list) and nested_failures:
                    child_failures.extend(nested_failures)
            elif isinstance(nested_failure_keys, list) and nested_failure_keys:
                child_failure_keys.extend(nested_failure_keys)
                if isinstance(nested_failures, list) and nested_failures:
                    child_failures.extend(nested_failures)
            elif isinstance(nested_failures, list) and nested_failures:
                child_failures.extend(nested_failures)
                for f_idx, (f_st, f_rs) in enumerate(nested_failures):
                    child_failure_keys.append(
                        (cand_key if f_idx == 0 else f"{cand_key}:{f_idx}", f_st, f_rs)
                    )
            else:
                outcome_status = getattr(downloaded, "outcome_status", None)
                outcome_reason = getattr(downloaded, "outcome_reason", None)
                if outcome_status in {"invalid", "unavailable", "timeout", "failed"}:
                    resolved_reason = outcome_reason or (
                        "source_missing" if outcome_status == "unavailable" else outcome_status
                    )
                    child_failures.append((outcome_status, resolved_reason))
                    child_failure_keys.append((cand_key, outcome_status, resolved_reason))
                else:
                    child_failures.append(("failed", "fallback_link_failed"))
                    child_failure_keys.append((cand_key, "failed", "fallback_link_failed"))
        _ensure_project_detail_page(page, detail_url=detail_url)
    return _TargetDownloadResult(
        downloaded_documents,
        target_present=bool(candidate_count),
        outcome_status=(
            child_failures[0][0] if child_failures and not downloaded_documents else None
        ),
        outcome_reason=(
            child_failures[0][1] if child_failures and not downloaded_documents else None
        ),
        child_failures=child_failures,
        child_failure_keys=child_failure_keys,
        child_obligation_keys=child_obligation_keys,
    )


def _iter_detail_page_fallback_candidates(page) -> list[tuple[str, object]]:
    candidates: list[tuple[str, object]] = []
    seen_candidate_keys: set[tuple[str, str, str, str, str, str]] = set()

    def _append_candidate(label: str, download_button) -> None:
        click_meta = _extract_click_metadata(download_button)
        candidate_key = (
            label.casefold(),
            str(click_meta.get("href") or "").strip(),
            str(click_meta.get("onclick") or "").strip(),
            str(click_meta.get("textContent") or "").strip().casefold(),
            str(click_meta.get("elementId") or "").strip(),
            str(click_meta.get("rowSignature") or "").strip().casefold(),
        )
        if candidate_key in seen_candidate_keys:
            return
        seen_candidate_keys.add(candidate_key)
        candidates.append((label, download_button))

    try:
        tables = page.query_selector_all("table")
    except Exception:
        tables = []
    for table in tables:
        header_combined = " ".join(
            header.inner_text().strip() for header in table.query_selector_all("th")
        )
        if "ดูข้อมูล" in header_combined or "ดาวน์โหลด" in header_combined:
            continue
        for row in _detail_page_table_rows(table):
            cells = row.query_selector_all("td")
            if len(cells) < 2:
                continue
            cell_texts = [cell.inner_text().strip() for cell in cells]
            if any(
                _matches_target_document_label(target_doc, text)
                for target_doc in DOCS_TO_DOWNLOAD
                for text in cell_texts
            ):
                continue
            if not _is_detail_page_fallback_row(cell_texts):
                continue
            download_button = None
            for cell in reversed(cells):
                download_button = cell.query_selector(
                    "a[href], a[onclick], button:not([disabled]), [role='button'], [onclick]"
                ) or cell.query_selector("a, button, [role='button'], [onclick]")
                if download_button is not None:
                    break
            if download_button is None:
                continue
            _append_candidate(_select_detail_page_fallback_label(cell_texts), download_button)

    try:
        anchors = page.query_selector_all("a[href], a[onclick], a")
    except Exception:
        anchors = []
    for anchor in anchors:
        click_meta = _extract_click_metadata(anchor)
        label = _select_detail_page_anchor_fallback_label(click_meta)
        if not _is_detail_page_fallback_anchor(
            click_meta,
            label=label,
            base_url=_get_page_url(page),
        ):
            continue
        _append_candidate(label, anchor)

    return candidates


def _detail_page_table_rows(table) -> list[object]:
    rows = table.query_selector_all("tbody tr")
    if rows:
        return rows
    return table.query_selector_all("tr")


def _is_detail_page_fallback_row(cell_texts: list[str]) -> bool:
    combined = " ".join(text for text in cell_texts if text).strip().casefold()
    if not combined:
        return False
    if any(term in combined for term in DETAIL_PAGE_LINK_FALLBACK_TERMS):
        return True
    return any(
        re.search(r"\.(?:zip|pdf|docx?|xlsx?)\b", text, flags=re.IGNORECASE) for text in cell_texts
    )


def _select_detail_page_fallback_label(cell_texts: list[str]) -> str:
    for text in reversed(cell_texts):
        cleaned = str(text or "").strip()
        if cleaned:
            return cleaned
    return "document"


def _select_detail_page_anchor_fallback_label(click_meta: dict[str, object] | None) -> str:
    text_content = str((click_meta or {}).get("textContent") or "").strip()
    if text_content:
        return text_content
    resolved_url = resolve_http_url(str((click_meta or {}).get("href") or "").strip())
    if resolved_url:
        file_name = Path(urlparse(resolved_url).path).name.strip()
        if file_name:
            return file_name
    inferred_url = extract_url_from_onclick(str((click_meta or {}).get("onclick") or "").strip())
    if inferred_url:
        file_name = Path(urlparse(inferred_url).path).name.strip()
        if file_name:
            return file_name
    return "document"


def _is_detail_page_fallback_anchor(
    click_meta: dict[str, object] | None,
    *,
    label: str,
    base_url: str,
) -> bool:
    if not click_meta or click_meta.get("insideTable"):
        return False
    if _looks_like_modal_open_action(click_meta):
        return False
    href = resolve_http_url(str(click_meta.get("href") or "").strip(), base_url=base_url)
    onclick_url = extract_url_from_onclick(
        str(click_meta.get("onclick") or "").strip(),
        base_url=base_url,
    )
    if href and not is_allowed_download_url(href):
        return False
    if onclick_url and not is_allowed_download_url(onclick_url):
        return False
    combined = " ".join(
        part
        for part in (
            label,
            str(click_meta.get("textContent") or "").strip(),
            href or "",
            onclick_url or "",
        )
        if part
    ).casefold()
    if not combined:
        return False
    if any(term in combined for term in DETAIL_PAGE_LINK_FALLBACK_TERMS):
        return True
    return any(
        re.search(r"\.(?:zip|pdf|docx?|xlsx?)\b", value, flags=re.IGNORECASE)
        for value in (label, href or "", onclick_url or "")
    )


def _handle_direct_or_page_download(
    page,
    btn,
    doc_name: str,
    *,
    document_context: dict[str, object] | None = None,
    parent_obligation_key: str = "",
) -> list[dict[str, object]] | None:
    _trace_document_progress("direct_handler_start", source_label=doc_name)
    dismiss_modal(page)
    _trace_document_progress("direct_handler_dismissed", source_label=doc_name)
    clear_site_error_toast(page)
    _trace_document_progress("direct_handler_toast_cleared", source_label=doc_name)
    click_meta = _extract_click_metadata(btn)
    _trace_document_progress(
        "direct_handler_metadata",
        source_label=doc_name,
        tag=str((click_meta or {}).get("tag") or ""),
        href=str((click_meta or {}).get("href") or ""),
        data_toggle=str((click_meta or {}).get("dataToggle") or ""),
        text=str((click_meta or {}).get("textContent") or ""),
    )
    clicked_href = (click_meta or {}).get("href")
    clicked_onclick = (click_meta or {}).get("onclick")
    is_modal_action = _looks_like_modal_open_action(click_meta)
    follow_up_timeout_s = _followup_timeout_for_document(
        doc_name,
        click_meta,
        document_context=document_context,
    )
    is_real_browser = _page_is_real_playwright(page)
    if is_modal_action:
        observe_timeout_s = max(follow_up_timeout_s, 3.0) if is_real_browser else 0.5
    elif _should_prefer_followup_capture(doc_name, click_meta, document_context=document_context):
        observe_timeout_s = follow_up_timeout_s
    else:
        observe_timeout_s = (
            DOWNLOAD_EVENT_TIMEOUT / 1000.0 if is_real_browser else follow_up_timeout_s
        )

    session, owns_session = _get_or_create_session(page)

    def _run() -> list[dict[str, object]] | None:
        scoped_context = _with_scoped_provenance(
            document_context,
            parent_section_label=(
                str((document_context or {}).get("parent_section_label") or "") or doc_name or None
            ),
            source_target_key=(
                str((document_context or {}).get("source_target_key") or "") or doc_name or None
            ),
            observed_phase_context=_derive_observed_phase_context(
                doc_name,
                inherited=str((document_context or {}).get("observed_phase_context") or "unknown"),
            ),
        )
        obligation_key = (
            sanitize_evidence_text(parent_obligation_key, maximum=80)
            if parent_obligation_key
            else f"direct:{sanitize_evidence_text(doc_name, maximum=80) or 'doc'}"
        )
        clicked_raw_href_val = (click_meta or {}).get("rawHref")
        clicked_raw_href = str(
            clicked_raw_href_val if clicked_raw_href_val is not None else (clicked_href or "")
        ).strip()
        fallback_href = (
            str(clicked_href)
            if isinstance(clicked_href, str)
            and not _is_noop_fragment_href(clicked_raw_href, base_url=_safe_page_url(page))
            else None
        )
        observed, status, reason = _execute_obligation_with_retries(
            session,
            obligation_key=obligation_key,
            target_key=doc_name,
            doc_name=doc_name,
            click_context="top_level_modal_button" if is_modal_action else "top_level_document_row",
            source_doc_label=doc_name,
            resolve_control=lambda: btn,
            document_context=scoped_context,
            observe_timeout_s=observe_timeout_s,
            allow_modal_discovery=True,
            visited_modal_signatures=set(),
            fallback_url=fallback_href,
            use_suggested_filename=False,
            treat_no_signal_as_timeout=False,
            prefer_native_click=is_modal_action,
            allow_subpage_table_discovery=True,
        )
        if observed is not None and observed.kind in {"modal", "subpage_table"}:
            _trace_document_progress("direct_handler_modal_opened", source_label=doc_name)
            view_include_label = (
                has_invitation_markers
                if observed.kind == "subpage_table" and has_invitation_markers(doc_name)
                else (lambda label: True)
            )
            return _call_download_documents_from_current_view(
                page,
                include_label=view_include_label,
                source_doc_label=doc_name,
                document_context=scoped_context,
                current_modal_signature=observed.modal_signature,
                parent_obligation_key=obligation_key,
            )
        if observed is not None and observed.resolution is not None and status == "valid":
            artifacts = [art.to_dict() for art in observed.resolution.artifacts]
            ok_keys = [
                obligation_key if idx == 0 else f"{obligation_key}:{idx}"
                for idx in range(len(artifacts))
            ]
            return _TargetDownloadResult(
                artifacts,
                target_present=True,
                child_obligation_keys=ok_keys,
                dispatched=True,
            )
        if status in {"unavailable", "invalid", "timeout", "failed"}:
            fail_reason = reason or (
                "source_missing" if status == "unavailable" else "document_target_failed"
            )
            return _TargetDownloadResult(
                [],
                target_present=True,
                outcome_status=status,
                outcome_reason=fail_reason,
                child_failures=[(status, fail_reason)],
                child_failure_keys=[(obligation_key, status, fail_reason)],
                dispatched=True,
            )

        inferred = extract_url_from_onclick(
            str(clicked_onclick) if clicked_onclick is not None else None,
            base_url=_safe_page_url(page),
        )
        if inferred and is_allowed_download_url(inferred) and not session.budget.is_expired():
            helper_page = None
            try:
                attempt = session.budget.start_attempt(
                    f"{obligation_key}:inferred", target_key=doc_name
                )
                # Enter observation scope BEFORE creating helper_page so helper_page is NOT in
                # scope.pages_before and receives full listeners + LIFO cleanup (H2).
                with _ClickObservationScope(
                    session, attempt=attempt, click_meta=click_meta
                ) as scope:
                    helper_page = page.context.new_page()
                    scope.mark_click_dispatched()
                    scope.register_owned_popup(helper_page, verified=True)
                    goto_abort_exc: Exception | None = None
                    goto_kwargs: dict[str, object] = {
                        "wait_until": "domcontentloaded",
                        "timeout": DOWNLOAD_TIMEOUT,
                        "budget": session.budget,
                    }
                    if _callable_accepts_kwarg(_rate_limited_page_goto, "allow_download_abort"):
                        goto_kwargs["allow_download_abort"] = True
                    try:
                        _rate_limited_page_goto(helper_page, inferred, **goto_kwargs)
                    except _DownloadNavigationAbortError as abort_err:
                        goto_abort_exc = abort_err.original
                    except Exception as exc:
                        if _is_download_navigation_abort(exc):
                            goto_abort_exc = exc
                        else:
                            raise

                    helper_is_real = _page_is_real_playwright(helper_page)
                    if goto_abort_exc is not None and helper_is_real:
                        is_download_starting = (
                            "download is starting" in str(goto_abort_exc).casefold()
                        )
                        wait_cap_s = (
                            max(1.0, DOWNLOAD_EVENT_TIMEOUT / 1000.0)
                            if (is_download_starting or scope.has_pending_inflight())
                            else CO_ARRIVAL_SETTLE_S
                        )
                        signal_deadline = min(
                            session.budget.deadline_monotonic,
                            time.monotonic() + wait_cap_s,
                        )
                        while not scope.has_positive_transfer_signals():
                            session.budget.check_active()
                            if scope.failed_response_events and not scope.has_pending_inflight():
                                break
                            now = time.monotonic()
                            if now >= signal_deadline:
                                break
                            _pump_events(
                                helper_page,
                                min(EVENT_POLL_INTERVAL_S, max(0.01, signal_deadline - now)),
                            )

                    _trace_document_progress(
                        "inferred_viewer_url",
                        source_label=doc_name,
                        url=inferred,
                    )

                    if scope.has_positive_transfer_signals():
                        if goto_abort_exc is not None:
                            limiter = get_default_rate_limiter()
                            limiter.record_outcome("success")
                            _record_egp_request_metric("success")
                        if helper_is_real:
                            settle_deadline = min(
                                session.budget.deadline_monotonic,
                                time.monotonic()
                                + max(CO_ARRIVAL_SETTLE_S, DOWNLOAD_EVENT_TIMEOUT / 1000.0),
                            )
                            while True:
                                session.budget.check_active()
                                now = time.monotonic()
                                quiet_since = now - (scope.last_signal_at or now)
                                if (
                                    not scope.has_pending_inflight()
                                    and quiet_since >= CO_ARRIVAL_SETTLE_S
                                ):
                                    break
                                if now >= settle_deadline:
                                    if scope.has_pending_inflight():
                                        timeout_obs = [
                                            *scope.unbound_observations,
                                            ChannelObservation(
                                                obligation_key=scope.attempt.obligation_key,
                                                attempt_id=scope.attempt.attempt_id,
                                                channel="response",
                                                attribution="attributable",
                                                valid=False,
                                                failure_reason="timeout",
                                            ),
                                        ]
                                        timeout_res = resolve_attempt_observations(
                                            scope.attempt, timeout_obs
                                        )
                                        session.record_attempt_evidence(timeout_res)
                                        return _TargetDownloadResult(
                                            [],
                                            target_present=True,
                                            outcome_status="timeout",
                                            outcome_reason="timeout",
                                            child_failures=[("timeout", "timeout")],
                                            child_failure_keys=[
                                                (obligation_key, "timeout", "timeout")
                                            ],
                                            dispatched=True,
                                        )
                                    break
                                _pump_events(
                                    helper_page,
                                    min(EVENT_POLL_INTERVAL_S, max(0.01, settle_deadline - now)),
                                )
                        res = _materialize_scope_transfers(
                            scope,
                            doc_name=doc_name,
                            use_suggested_filename=False,
                            document_context=scoped_context,
                        )
                        session.record_attempt_evidence(res)
                        if res.status == "valid":
                            artifacts = [art.to_dict() for art in res.artifacts]
                            ok_keys = [
                                obligation_key if idx == 0 else f"{obligation_key}:{idx}"
                                for idx in range(len(artifacts))
                            ]
                            return _TargetDownloadResult(
                                artifacts,
                                target_present=True,
                                child_obligation_keys=ok_keys,
                                dispatched=True,
                            )
                        fail_status = (
                            res.status
                            if res.status in {"unavailable", "invalid", "timeout", "failed"}
                            else "failed"
                        )
                        fail_reason = res.reason or "document_target_failed"
                        return _TargetDownloadResult(
                            [],
                            target_present=True,
                            outcome_status=fail_status,
                            outcome_reason=fail_reason,
                            child_failures=[(fail_status, fail_reason)],
                            child_failure_keys=[(obligation_key, fail_status, fail_reason)],
                            dispatched=True,
                        )

                    helper_url_after_goto = _safe_page_url(helper_page)
                    if goto_abort_exc is not None and _is_placeholder_or_error_browser_page(
                        helper_url_after_goto
                    ):
                        limiter = get_default_rate_limiter()
                        if scope.failed_response_events:
                            failed_outcomes = [
                                _classify_egp_response(evt.response)
                                for evt in scope.failed_response_events
                            ]
                            outcome = "429" if "429" in failed_outcomes else "error"
                            limiter.record_outcome(outcome)
                            _record_egp_request_metric(outcome)
                            res = _materialize_scope_transfers(
                                scope,
                                doc_name=doc_name,
                                use_suggested_filename=False,
                                document_context=scoped_context,
                            )
                            session.record_attempt_evidence(res)
                            fail_status = (
                                res.status
                                if res.status in {"unavailable", "invalid", "timeout", "failed"}
                                else "failed"
                            )
                            fail_reason = res.reason or "document_target_failed"
                            return _TargetDownloadResult(
                                [],
                                target_present=True,
                                outcome_status=fail_status,
                                outcome_reason=fail_reason,
                                child_failures=[(fail_status, fail_reason)],
                                child_failure_keys=[(obligation_key, fail_status, fail_reason)],
                                dispatched=True,
                            )
                        outcome = _classify_egp_exception(goto_abort_exc)
                        limiter.record_outcome(outcome)
                        _record_egp_request_metric(outcome)
                        raise goto_abort_exc

                    if goto_abort_exc is not None:
                        limiter = get_default_rate_limiter()
                        limiter.record_outcome("success")
                        _record_egp_request_metric("success")

                    tab_docs = _save_from_new_tab(
                        helper_page,
                        doc_name,
                        fallback_url=inferred,
                        document_context=scoped_context,
                    )
                    if tab_docs:
                        ok_keys = [
                            obligation_key if idx == 0 else f"{obligation_key}:{idx}"
                            for idx in range(len(tab_docs))
                        ]
                        return _TargetDownloadResult(
                            tab_docs,
                            target_present=True,
                            child_obligation_keys=ok_keys,
                            dispatched=True,
                        )
                    if scope.failed_response_events:
                        res = _materialize_scope_transfers(
                            scope,
                            doc_name=doc_name,
                            use_suggested_filename=False,
                            document_context=scoped_context,
                        )
                        session.record_attempt_evidence(res)
                        fail_status = (
                            res.status
                            if res.status in {"unavailable", "invalid", "timeout", "failed"}
                            else "failed"
                        )
                        fail_reason = res.reason or "document_target_failed"
                        return _TargetDownloadResult(
                            [],
                            target_present=True,
                            outcome_status=fail_status,
                            outcome_reason=fail_reason,
                            child_failures=[(fail_status, fail_reason)],
                            child_failure_keys=[(obligation_key, fail_status, fail_reason)],
                            dispatched=True,
                        )
            except DownloadAcquisitionError as exc:
                return _TargetDownloadResult(
                    [],
                    target_present=True,
                    outcome_status="failed",
                    outcome_reason=exc.reason,
                    child_failures=[("failed", exc.reason)],
                    child_failure_keys=[(obligation_key, "failed", exc.reason)],
                    dispatched=True,
                )
            except (ArtifactValidationError,):
                raise
            except (AcquisitionCancelledError, AcquisitionDeadlineExceededError) as exc:
                reason_code = typed_failure_reason(exc)
                return _TargetDownloadResult(
                    [],
                    target_present=True,
                    outcome_status="timeout",
                    outcome_reason=reason_code,
                    child_failures=[("timeout", reason_code)],
                    child_failure_keys=[(obligation_key, "timeout", reason_code)],
                    dispatched=True,
                )
            except CircuitOpenError:
                return _TargetDownloadResult(
                    [],
                    target_present=True,
                    outcome_status="failed",
                    outcome_reason="circuit_open",
                    child_failures=[("failed", "circuit_open")],
                    child_failure_keys=[(obligation_key, "failed", "circuit_open")],
                    dispatched=True,
                )
            except Exception as exc:
                fail_reason = typed_failure_reason(exc)
                return _TargetDownloadResult(
                    [],
                    target_present=True,
                    outcome_status="failed",
                    outcome_reason=fail_reason,
                    child_failures=[("failed", fail_reason)],
                    child_failure_keys=[(obligation_key, "failed", fail_reason)],
                    dispatched=True,
                )
            finally:
                if helper_page is not None:
                    try:
                        helper_page.close()
                    except Exception:
                        pass

        # Dispatched click yielded no_signal: return a dispatched failure result instead of None
        # so _download_one_document never falls through to re-click the unchanged detail page (H3 / B11).
        return _TargetDownloadResult(
            [],
            target_present=True,
            outcome_status="failed",
            outcome_reason="no_signal",
            child_failures=[("failed", "no_signal")],
            child_failure_keys=[(obligation_key, "failed", "no_signal")],
            dispatched=True,
        )

    if owns_session:
        with session:
            return _run()
    return _run()


def _save_from_content_page(
    page,
    doc_name: str,
    *,
    document_context: dict[str, object] | None = None,
) -> list[dict[str, object]]:
    session = _ACTIVE_ACQUISITION_SESSION.get()
    budget = session.budget if session is not None else None
    entry_url = _safe_page_url(page)
    if entry_url and not _is_placeholder_browser_page(entry_url):
        if not _is_allowed_blob_or_document_origin(entry_url):
            try:
                page.go_back()
            except Exception:
                pass
            raise DownloadAcquisitionError("disallowed_download_url")
    document = None
    try:
        if is_show_htmlfile_url(page.url):
            document = save_show_htmlfile_as_file(
                page,
                doc_name,
                prefer_pdf=True,
                document_context=document_context,
            )
    except (AcquisitionCancelledError, AcquisitionDeadlineExceededError, ArtifactValidationError):
        raise
    except Exception:
        document = None

    if document is None:
        current_url = _safe_page_url(page)
        if current_url.startswith("blob:"):
            try:
                document = _save_blob_url_from_page(
                    page,
                    doc_name,
                    document_context=document_context,
                )
            except (
                AcquisitionCancelledError,
                AcquisitionDeadlineExceededError,
                ArtifactValidationError,
            ):
                raise
            except Exception:
                document = None
        if current_url.startswith("blob:") or _infer_document_url_from_page(page) is not None:
            try:
                if document is None:
                    document = _save_via_request(
                        page,
                        doc_name,
                        document_context=document_context,
                    )
            except (
                AcquisitionCancelledError,
                AcquisitionDeadlineExceededError,
                ArtifactValidationError,
            ):
                raise
            except Exception:
                document = None

    if document is None and hasattr(page, "expect_download"):
        ctrl_page_url = _safe_page_url(page)
        if ctrl_page_url and not _is_placeholder_browser_page(ctrl_page_url):
            if not _is_allowed_blob_or_document_origin(ctrl_page_url):
                try:
                    page.go_back()
                except Exception:
                    pass
                raise DownloadAcquisitionError("disallowed_download_url")
        try:

            def _save_with_ctrl_s():
                if budget is not None:
                    budget.check_active()
                bounded_ms = _bounded_playwright_timeout_ms(DOWNLOAD_TIMEOUT, budget)
                with page.expect_download(timeout=bounded_ms) as download_info:
                    page.keyboard.press("Control+s")
                return download_info.value

            download = run_with_toast_recovery(
                page,
                _save_with_ctrl_s,
                "Content save (Ctrl+S)",
                retries=0 if budget is not None else TOAST_RECOVERY_RETRIES,
            )
            dl_url = str(getattr(download, "url", "") or "").strip()
            if dl_url and not _is_allowed_blob_or_document_origin(dl_url, page_url=ctrl_page_url):
                cancel_fn = getattr(download, "cancel", None)
                if callable(cancel_fn):
                    try:
                        cancel_fn()
                    except Exception:
                        pass
                _best_effort_delete_download(download)
                raise DownloadAcquisitionError("disallowed_download_url")
            ext = Path(download.suggested_filename).suffix or ".pdf"
            document = _download_to_document(
                download,
                source_label=doc_name,
                file_name=build_safe_filename(doc_name, ext),
                document_context=document_context,
                budget=budget,
                delete_after_read=True,
            )
        except (
            AcquisitionCancelledError,
            AcquisitionDeadlineExceededError,
            ArtifactValidationError,
            DownloadAcquisitionError,
        ):
            raise
        except PlaywrightTimeout:
            document = None

    if document is None:
        try:
            document = _save_via_request(
                page,
                doc_name,
                document_context=document_context,
            )
        except (
            AcquisitionCancelledError,
            AcquisitionDeadlineExceededError,
            ArtifactValidationError,
        ):
            raise
        except Exception:
            document = None

    try:
        page.go_back()
    except Exception:
        try:
            page.go_back(
                wait_until="domcontentloaded",
                timeout=_bounded_playwright_timeout_ms(DOWNLOAD_TIMEOUT, budget),
            )
        except Exception:
            pass
    _sleep(
        2
        if not _page_is_real_playwright(page)
        else min(1.0, budget.remaining_seconds() if budget else 1.0)
    )
    return [document] if document is not None else []


def _save_from_new_tab(
    new_page,
    doc_name: str,
    fallback_url: str | None = None,
    *,
    document_context: dict[str, object] | None = None,
) -> list[dict[str, object]]:
    session = _ACTIVE_ACQUISITION_SESSION.get()
    budget = session.budget if session is not None else None
    try:
        new_page.wait_for_load_state(
            "domcontentloaded",
            timeout=_bounded_playwright_timeout_ms(10_000, budget),
        )
    except Exception:
        pass
    for _ in range(10):
        if budget is not None:
            budget.check_active()
        current_url = _safe_page_url(new_page)
        if current_url and not _is_placeholder_browser_page(current_url):
            break
        _pump_events(new_page, 0.25 if _page_is_real_playwright(new_page) else 0.5)

    tab_url = _safe_page_url(new_page)
    if tab_url and not _is_placeholder_browser_page(tab_url):
        if not _is_allowed_blob_or_document_origin(tab_url):
            raise DownloadAcquisitionError("disallowed_download_url")

    try:
        if is_show_htmlfile_url(tab_url):
            document = save_show_htmlfile_as_file(
                new_page,
                doc_name,
                prefer_pdf=True,
                document_context=document_context,
            )
            return [document] if document is not None else []
    except (AcquisitionCancelledError, AcquisitionDeadlineExceededError, ArtifactValidationError):
        raise
    except Exception:
        pass

    current_url = _safe_page_url(new_page)
    if current_url.startswith("blob:") and _infer_document_url_from_page(new_page) is None:
        try:
            document = _save_blob_url_from_page(
                new_page,
                doc_name,
                document_context=document_context,
            )
            if document is not None:
                return [document]
        except (
            AcquisitionCancelledError,
            AcquisitionDeadlineExceededError,
            ArtifactValidationError,
        ):
            raise
        except Exception:
            pass

    try:
        document = _save_via_request(
            new_page,
            doc_name,
            fallback_url=fallback_url,
            document_context=document_context,
        )
        if document is not None:
            return [document]
    except (AcquisitionCancelledError, AcquisitionDeadlineExceededError, ArtifactValidationError):
        raise
    except Exception:
        pass

    if hasattr(new_page, "expect_download"):
        ctrl_tab_url = _safe_page_url(new_page)
        if ctrl_tab_url and not _is_placeholder_browser_page(ctrl_tab_url):
            if not _is_allowed_blob_or_document_origin(ctrl_tab_url):
                raise DownloadAcquisitionError("disallowed_download_url")
        try:

            def _save_from_tab():
                if budget is not None:
                    budget.check_active()
                bounded_ms = _bounded_playwright_timeout_ms(DOWNLOAD_TIMEOUT, budget)
                with new_page.expect_download(timeout=bounded_ms) as download_info:
                    new_page.keyboard.press("Control+s")
                return download_info.value

            download = run_with_toast_recovery(
                new_page,
                _save_from_tab,
                "New-tab save",
                retries=0 if budget is not None else TOAST_RECOVERY_RETRIES,
            )
            dl_url = str(getattr(download, "url", "") or "").strip()
            if dl_url and not _is_allowed_blob_or_document_origin(dl_url, page_url=ctrl_tab_url):
                cancel_fn = getattr(download, "cancel", None)
                if callable(cancel_fn):
                    try:
                        cancel_fn()
                    except Exception:
                        pass
                _best_effort_delete_download(download)
                raise DownloadAcquisitionError("disallowed_download_url")
            ext = Path(download.suggested_filename).suffix or ".pdf"
            return [
                _download_to_document(
                    download,
                    source_label=doc_name,
                    file_name=build_safe_filename(doc_name, ext),
                    document_context=document_context,
                    budget=budget,
                    delete_after_read=True,
                )
            ]
        except (
            AcquisitionCancelledError,
            AcquisitionDeadlineExceededError,
            ArtifactValidationError,
            DownloadAcquisitionError,
        ):
            raise
        except (PlaywrightTimeout, Exception):
            _cancel_pending_downloads(new_page)
            document = _save_via_request(
                new_page,
                doc_name,
                fallback_url=fallback_url,
                document_context=document_context,
            )
            return [document] if document is not None else []
    return []


def _handle_subpage_download(
    page,
    btn,
    include_label,
    *,
    source_doc_label: str = "",
    document_context: dict[str, object] | None = None,
    parent_obligation_key: str = "",
) -> list[dict[str, object]]:
    clear_site_error_toast(page)
    session, owns_session = _get_or_create_session(page)

    def _run() -> list[dict[str, object]]:
        doc_label = source_doc_label
        scoped_context = _with_scoped_provenance(
            document_context,
            parent_section_label=doc_label or None,
            source_target_key=doc_label or None,
            observed_phase_context=_derive_observed_phase_context(
                doc_label,
                inherited=str((document_context or {}).get("observed_phase_context") or "unknown"),
            ),
        )
        obligation_key = (
            sanitize_evidence_text(parent_obligation_key, maximum=80)
            if parent_obligation_key
            else f"subpage:{sanitize_evidence_text(doc_label, maximum=80) or 'document'}"
        )
        url_before = _safe_page_url(page)
        observe_timeout_s = 2.0 if _page_is_real_playwright(page) else 0.25
        observed, status, reason = _execute_obligation_with_retries(
            session,
            obligation_key=obligation_key,
            target_key=doc_label or "document",
            doc_name=doc_label,
            click_context="subpage_entry_button",
            source_doc_label=doc_label,
            resolve_control=lambda: btn,
            document_context=scoped_context,
            observe_timeout_s=observe_timeout_s,
            allow_modal_discovery=True,
            visited_modal_signatures=set(),
            use_suggested_filename=True,
            treat_no_signal_as_timeout=False,
            allow_content_page_capture=False,
            allow_subpage_table_discovery=True,
        )
        if observed is not None and observed.kind == "resolved" and status == "valid":
            assert observed.resolution is not None
            artifacts = [art.to_dict() for art in observed.resolution.artifacts]
            ok_keys = [
                obligation_key if idx == 0 else f"{obligation_key}:{idx}"
                for idx in range(len(artifacts))
            ]
            return _TargetDownloadResult(
                artifacts,
                target_present=True,
                child_obligation_keys=ok_keys,
                dispatched=True,
            )
        if status in {"unavailable", "invalid", "timeout", "failed"}:
            fail_reason = reason or (
                "source_missing" if status == "unavailable" else "document_target_failed"
            )
            return _TargetDownloadResult(
                [],
                target_present=True,
                outcome_status=status,
                outcome_reason=fail_reason,
                child_failures=[(status, fail_reason)],
                child_failure_keys=[(obligation_key, status, fail_reason)],
                dispatched=True,
            )
        current_subpage_url = _safe_page_url(page)
        can_enter_view = (
            (observed is not None and observed.kind in {"modal", "subpage_table"})
            or not _page_is_real_playwright(page)
            or (
                bool(_strip_url_fragment(current_subpage_url))
                and _strip_url_fragment(current_subpage_url) != _strip_url_fragment(url_before)
                and _is_allowed_blob_or_document_origin(current_subpage_url, page_url=url_before)
            )
        )
        if not can_enter_view:
            return _TargetDownloadResult(
                [],
                target_present=True,
                outcome_status="failed",
                outcome_reason="no_signal",
                child_failures=[("failed", "no_signal")],
                child_failure_keys=[(obligation_key, "failed", "no_signal")],
                dispatched=True,
            )
        modal_sig = observed.modal_signature if observed is not None else None
        return _call_download_documents_from_current_view(
            page,
            include_label=include_label,
            source_doc_label=source_doc_label,
            document_context=scoped_context,
            current_modal_signature=modal_sig,
            parent_obligation_key=obligation_key,
        )

    if owns_session:
        with session:
            return _run()
    return _run()


def _select_row_download_control(row, cells):
    last_cell = cells[-1]
    return (
        last_cell.query_selector("a[href], a[onclick], button:not([disabled]), [role='button']")
        or last_cell.query_selector("a, button, [role='button']")
        or row.query_selector("a[href], a[onclick], button:not([disabled]), [role='button']")
        or row.query_selector("a, button, [role='button']")
    )


def _query_current_view_rows(page) -> tuple[object | None, list[object]]:
    modal = _query_visible_download_modal(page)
    download_table = None
    if modal is None:
        try:
            tables = page.query_selector_all("table")
        except Exception:
            tables = []
        for table in tables or []:
            try:
                header = " ".join(
                    header.inner_text().strip() for header in table.query_selector_all("th")
                )
            except Exception:
                header = ""
            if "ดาวน์โหลด" in header:
                download_table = table
                break
    try:
        rows = (
            modal.query_selector_all("table tbody tr")
            if modal is not None
            else download_table.query_selector_all("tbody tr")
            if download_table is not None
            else page.query_selector_all("table tbody tr")
        )
    except Exception:
        rows = []
    return modal, list(rows or [])


def _is_control_connected(page: object, control: object) -> bool:
    if control is None:
        return False
    if getattr(control, "detached", False) or getattr(control, "is_connected", True) is False:
        return False
    if _page_is_real_playwright(page):
        eval_fn = getattr(control, "evaluate", None)
        if callable(eval_fn):
            try:
                return bool(eval_fn("(el) => Boolean(el && el.isConnected)"))
            except Exception:
                return False
    return True


def _resolve_child_row_control(
    page: object,
    *,
    row_index: int,
    file_label: str,
    row_signature: str,
    initial_button: object | None,
    attempt_state: list[int],
) -> object | None:
    attempt_idx = attempt_state[0]
    attempt_state[0] = attempt_idx + 1
    if attempt_idx == 0 and _is_control_connected(page, initial_button):
        return initial_button
    _, current_rows = _query_current_view_rows(page)
    exact_matches: list[object] = []
    label_matches: list[object] = []
    index_match: object | None = None
    for idx, row in enumerate(current_rows):
        try:
            cells = row.query_selector_all("td")
        except Exception:
            continue
        if len(cells) < 2:
            continue
        cell_texts = [str(cell.inner_text() or "").strip() for cell in cells]
        current_label = extract_file_label_from_cell_texts(cell_texts)
        current_sig = " | ".join(part for part in cell_texts if part)
        button = _select_row_download_control(row, cells)
        if button is None:
            continue
        if current_sig == row_signature and current_label == file_label:
            exact_matches.append(button)
        if file_label and current_label == file_label:
            label_matches.append(button)
        if idx == row_index and (
            (row_signature and current_sig == row_signature)
            or (file_label and current_label == file_label)
        ):
            index_match = button
    if len(exact_matches) == 1:
        return exact_matches[0]
    if len(exact_matches) > 1:
        return None
    if len(label_matches) == 1:
        return label_matches[0]
    if len(label_matches) > 1:
        return None
    if index_match is not None:
        return index_match
    if _is_control_connected(page, initial_button):
        return initial_button
    return None


def _call_download_documents_from_current_view(
    page,
    *,
    include_label,
    source_doc_label: str = "",
    document_context: dict[str, object] | None = None,
    current_modal_signature: tuple[str, ...] | None = None,
    parent_obligation_key: str = "",
    visited_modal_signatures: frozenset[tuple[str, ...]] | None = None,
    modal_depth: int = 0,
) -> list[dict[str, object]]:
    try:
        return _download_documents_from_current_view(
            page,
            include_label=include_label,
            source_doc_label=source_doc_label,
            document_context=document_context,
            current_modal_signature=current_modal_signature,
            parent_obligation_key=parent_obligation_key,
            visited_modal_signatures=visited_modal_signatures,
            modal_depth=modal_depth,
        )
    except TypeError:
        try:
            return _download_documents_from_current_view(
                page,
                include_label=include_label,
                source_doc_label=source_doc_label,
                document_context=document_context,
                current_modal_signature=current_modal_signature,
            )
        except TypeError:
            return _download_documents_from_current_view(
                page,
                include_label=include_label,
                source_doc_label=source_doc_label,
                document_context=document_context,
            )


def _download_documents_from_current_view(
    page,
    include_label,
    *,
    source_doc_label: str = "",
    document_context: dict[str, object] | None = None,
    current_modal_signature: tuple[str, ...] | None = None,
    parent_obligation_key: str = "",
    visited_modal_signatures: frozenset[tuple[str, ...]] | None = None,
    modal_depth: int = 0,
) -> list[dict[str, object]]:
    if modal_depth > MAX_MODAL_NESTING_DEPTH:
        return _TargetDownloadResult(
            [],
            target_present=True,
            outcome_status="failed",
            outcome_reason="modal_depth_exceeded",
            child_failures=[("failed", "modal_depth_exceeded")],
            dispatched=True,
        )

    session, owns_session = _get_or_create_session(page)

    def _run() -> list[dict[str, object]]:
        budget = session.budget
        modal = _find_modal_with_downloads(page)
        download_table = None
        resolved_modal_signature = current_modal_signature
        if resolved_modal_signature is None:
            resolved_modal_signature = _download_modal_signature(modal)
        active_visited: set[tuple[str, ...]] = set(visited_modal_signatures or ())
        if resolved_modal_signature is not None:
            active_visited.add(resolved_modal_signature)

        if modal is None:
            try:
                page.wait_for_selector(
                    "table",
                    timeout=_bounded_playwright_timeout_ms(15_000, budget),
                )
            except PlaywrightTimeout:
                _click_back_or_exit(page)
                return []
            for table in page.query_selector_all("table"):
                header = " ".join(
                    header.inner_text().strip() for header in table.query_selector_all("th")
                )
                if "ดาวน์โหลด" in header:
                    download_table = table
                    break

        rows = (
            modal.query_selector_all("table tbody tr")
            if modal is not None
            else download_table.query_selector_all("tbody tr")
            if download_table is not None
            else page.query_selector_all("table tbody tr")
        )

        modal_title = _read_modal_title(modal)
        inherited_phase = str((document_context or {}).get("observed_phase_context") or "unknown")
        view_phase = _derive_observed_phase_context(source_doc_label, inherited=inherited_phase)
        if modal_title:
            view_phase = _derive_observed_phase_context(modal_title, inherited=view_phase)
        existing_parent = str((document_context or {}).get("parent_section_label") or "")
        view_parent_section = _merge_parent_section_label(existing_parent, source_doc_label)
        if modal_title:
            view_parent_section = _merge_parent_section_label(view_parent_section, modal_title)
        existing_target_key = str((document_context or {}).get("source_target_key") or "")
        view_target_key = existing_target_key or source_doc_label
        view_context = _with_scoped_provenance(
            document_context,
            parent_section_label=view_parent_section or None,
            source_target_key=view_target_key or None,
            observed_phase_context=view_phase,
        )

        # Freeze the pre-dispatch child row inventory before clicking any row so missing
        # controls or DOM replacements never shift sibling obligation keys.
        prefix = (
            sanitize_evidence_text(parent_obligation_key or source_doc_label, maximum=64) or "view"
        )
        frozen_inventory: list[tuple[int, str, str, object | None, str]] = []
        for row_index, row in enumerate(rows):
            cells = row.query_selector_all("td")
            if len(cells) < 2:
                continue
            cell_texts = [str(cell.inner_text() or "").strip() for cell in cells]
            file_label = extract_file_label_from_cell_texts(cell_texts)
            if not include_label(file_label):
                continue
            row_signature = " | ".join(part for part in cell_texts if part)
            initial_button = _select_row_download_control(row, cells)
            label_slug = sanitize_evidence_text(file_label, maximum=48) or f"file_{row_index}"
            child_key = (
                sanitize_evidence_text(f"{prefix}:row:{row_index}:{label_slug}", maximum=110)
                or f"view:row:{row_index}"
            )
            frozen_inventory.append(
                (row_index, file_label, row_signature, initial_button, child_key)
            )

        downloaded_documents: list[dict[str, object]] = []
        child_obligation_keys: list[str] = []
        child_failures: list[tuple[str, str]] = []
        child_failure_keys: list[tuple[str, str, str]] = []
        is_real_browser = _page_is_real_playwright(page)
        row_observe_timeout_s = DOWNLOAD_EVENT_TIMEOUT / 1000.0 if is_real_browser else 0.5

        for row_index, file_label, row_signature, initial_button, child_key in frozen_inventory:
            if budget.is_cancelled():
                child_failures.append(("timeout", "lease_lost"))
                child_failure_keys.append((child_key, "timeout", "lease_lost"))
                break
            if budget.is_expired():
                child_failures.append(("timeout", "timeout"))
                child_failure_keys.append((child_key, "timeout", "timeout"))
                break
            if initial_button is None:
                child_failures.append(("unavailable", "missing_download_control"))
                child_failure_keys.append((child_key, "unavailable", "missing_download_control"))
                continue

            attempt_state = [0]
            observed, status, reason = _execute_obligation_with_retries(
                session,
                obligation_key=child_key,
                target_key=source_doc_label or file_label or f"file_{row_index}",
                doc_name=file_label,
                click_context="nested_file_row",
                source_doc_label=source_doc_label,
                resolve_control=lambda _idx=row_index, _lbl=file_label, _sig=row_signature, _btn=initial_button, _st=attempt_state: (
                    _resolve_child_row_control(
                        page,
                        row_index=_idx,
                        file_label=_lbl,
                        row_signature=_sig,
                        initial_button=_btn,
                        attempt_state=_st,
                    )
                ),
                document_context=view_context,
                observe_timeout_s=row_observe_timeout_s,
                allow_modal_discovery=True,
                visited_modal_signatures=active_visited,
                use_suggested_filename=True,
                treat_no_signal_as_timeout=True,
            )

            if observed is not None and observed.kind == "modal":
                if modal_depth + 1 > MAX_MODAL_NESTING_DEPTH:
                    child_failures.append(("failed", "modal_depth_exceeded"))
                    child_failure_keys.append((child_key, "failed", "modal_depth_exceeded"))
                    continue
                next_visited = frozenset(
                    (
                        *active_visited,
                        *(
                            (observed.modal_signature,)
                            if observed.modal_signature is not None
                            else ()
                        ),
                    )
                )
                child_modal_phase = _derive_observed_phase_context(file_label, inherited=view_phase)
                child_modal_title = _read_modal_title(observed.modal)
                if child_modal_title:
                    child_modal_phase = _derive_observed_phase_context(
                        child_modal_title, inherited=child_modal_phase
                    )
                child_parent_section = _merge_parent_section_label(view_parent_section, file_label)
                if child_modal_title:
                    child_parent_section = _merge_parent_section_label(
                        child_parent_section, child_modal_title
                    )
                child_modal_context = _with_scoped_provenance(
                    view_context,
                    parent_section_label=child_parent_section or None,
                    observed_phase_context=child_modal_phase,
                )
                follow_up_documents = _download_documents_from_current_view(
                    page,
                    include_label=lambda label: True,
                    source_doc_label=source_doc_label or file_label,
                    document_context=child_modal_context,
                    current_modal_signature=observed.modal_signature,
                    parent_obligation_key=child_key,
                    visited_modal_signatures=next_visited,
                    modal_depth=modal_depth + 1,
                )
                nested_ok_keys = getattr(follow_up_documents, "child_obligation_keys", None)
                for n_idx, doc in enumerate(follow_up_documents):
                    downloaded_documents.append(doc)
                    if (
                        isinstance(nested_ok_keys, list)
                        and n_idx < len(nested_ok_keys)
                        and nested_ok_keys[n_idx]
                    ):
                        child_obligation_keys.append(nested_ok_keys[n_idx])
                    else:
                        child_obligation_keys.append(
                            child_key if len(follow_up_documents) == 1 else f"{child_key}:{n_idx}"
                        )
                nested_failures = getattr(follow_up_documents, "child_failures", None)
                nested_failure_keys = getattr(follow_up_documents, "child_failure_keys", None)
                if isinstance(nested_failure_keys, list) and nested_failure_keys:
                    child_failure_keys.extend(nested_failure_keys)
                if isinstance(nested_failures, list) and nested_failures:
                    child_failures.extend(nested_failures)
                elif not follow_up_documents:
                    child_failures.append(("failed", "modal_download_empty"))
                    child_failure_keys.append((child_key, "failed", "modal_download_empty"))
                continue

            if observed is not None and observed.resolution is not None and status == "valid":
                valid_arts = observed.resolution.artifacts
                for a_idx, art in enumerate(valid_arts):
                    downloaded_documents.append(art.to_dict())
                    child_obligation_keys.append(
                        child_key if len(valid_arts) == 1 else f"{child_key}:{a_idx}"
                    )
                for child_outcome in observed.resolution.resolved_children:
                    if child_outcome.status != "valid":
                        fail_reason = child_outcome.reason or "document_target_failed"
                        child_failures.append((child_outcome.status, fail_reason))
                        child_failure_keys.append(
                            (child_outcome.obligation_key, child_outcome.status, fail_reason)
                        )
                continue

            fail_status = status or "timeout"
            fail_reason = reason or (
                "source_missing" if fail_status == "unavailable" else fail_status
            )
            child_failures.append((fail_status, fail_reason))
            child_failure_keys.append((child_key, fail_status, fail_reason))

        _click_back_or_exit(page)
        return _TargetDownloadResult(
            downloaded_documents,
            target_present=bool(frozen_inventory or rows),
            outcome_status=(
                child_failures[0][0] if child_failures and not downloaded_documents else None
            ),
            outcome_reason=(
                child_failures[0][1] if child_failures and not downloaded_documents else None
            ),
            child_failures=child_failures,
            child_failure_keys=child_failure_keys,
            child_obligation_keys=child_obligation_keys,
            dispatched=bool(frozen_inventory),
        )

    if owns_session:
        with session:
            return _run()
    return _run()


def _label_looks_like_download_file(file_label: str) -> bool:
    return bool(re.search(r"\.(?:zip|pdf|docx?|xlsx?)\b", str(file_label or ""), re.IGNORECASE))


def _response_looks_like_document(response) -> bool:
    try:
        status = int(getattr(response, "status", 0) or 0)
    except Exception:
        status = 0
    if status and not (200 <= status < 300):
        return False
    headers = getattr(response, "headers", {}) or {}
    content_type = str(headers.get("content-type") or "").lower()
    content_disposition = str(headers.get("content-disposition") or "").lower()
    url = str(getattr(response, "url", "") or "").lower()
    if "text/html" in content_type or "application/json" in content_type:
        return False
    if any(
        marker in content_type
        for marker in (
            "application/zip",
            "application/pdf",
            "application/octet-stream",
            "application/vnd.openxmlformats",
            "application/msword",
            "application/vnd.ms-excel",
        )
    ):
        return True
    if "attachment" in content_disposition:
        return True
    return bool(
        re.search(r"\.(?:zip|pdf|docx?|xlsx?)(?:[?#]|$)", url, flags=re.IGNORECASE)
        or "downloadfile" in url
    )


def _document_from_response(
    response,
    file_label: str,
    *,
    document_context: dict[str, object] | None = None,
) -> dict[str, object] | None:
    if response is None or not _response_chain_allowed(response, require_url=False):
        return None
    try:
        data = response.body()
    except Exception:
        return None
    if not data or len(data) > DEFAULT_POLICY.max_input_bytes:
        return None
    headers = getattr(response, "headers", {}) or {}
    content_type = headers.get("content-type")
    if looks_like_html_bytes(data) or (content_type and "text/html" in content_type.lower()):
        return None
    guessed = filename_from_content_disposition(headers.get("content-disposition"))
    sniffed_ext = sniff_extension_from_bytes(data)
    ext = (
        sniffed_ext
        or guess_extension_from_content_type(content_type)
        or (Path(file_label).suffix or None)
        or (Path(urlparse(str(getattr(response, "url", "") or "")).path).suffix or None)
    )
    filename = _resolve_downloaded_filename(
        guessed=guessed,
        file_label=file_label,
        sniffed_ext=sniffed_ext,
        fallback_ext=ext,
    )
    return _apply_document_context(
        {
            "file_name": filename,
            "file_bytes": data,
            "source_label": file_label,
            "source_status_text": "",
            "source_page_text": "",
            **(
                {"original_file_name": sanitize_provenance_text(guessed, maximum=256)}
                if guessed
                else {}
            ),
        },
        document_context,
    )


def _document_from_browser_fetch(
    page,
    url: str,
    file_label: str,
    *,
    document_context: dict[str, object] | None = None,
) -> dict[str, object] | None:
    if not url or not is_allowed_download_url(url):
        return None
    session = _ACTIVE_ACQUISITION_SESSION.get()
    budget = session.budget if session is not None else None
    if budget is not None:
        budget.check_active()
    timeout_ms = _bounded_playwright_timeout_ms(DOWNLOAD_EVENT_TIMEOUT, budget)
    fetch_arg: object = (
        {
            "url": url,
            "timeoutMs": timeout_ms,
            "maxBytes": DEFAULT_POLICY.max_input_bytes,
        }
        if _page_is_real_playwright(page)
        else url
    )
    try:
        payload = page.evaluate(
            """async (arg) => {
                const targetUrl = typeof arg === 'string' ? arg : arg.url;
                const timeoutMs = typeof arg === 'string' ? 15000 : (arg.timeoutMs || 15000);
                const maxBytes = typeof arg === 'string' ? 52428800 : (arg.maxBytes || 52428800);
                const controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
                const timer = controller ? setTimeout(() => controller.abort(), timeoutMs) : null;
                try {
                    const response = await fetch(targetUrl, {
                        credentials: 'include',
                        redirect: 'manual',
                        signal: controller ? controller.signal : undefined,
                    });
                    if (
                        response.type === 'opaqueredirect' ||
                        response.redirected ||
                        (response.status >= 300 && response.status < 400)
                    ) {
                        return {
                            ok: false,
                            status: response.status,
                            type: response.type,
                            redirected: true,
                            url: response.url || targetUrl,
                        };
                    }
                    const contentLengthRaw = response.headers.get('content-length');
                    if (contentLengthRaw && Number(contentLengthRaw) > maxBytes) {
                        return { ok: false, status: response.status, tooLarge: true };
                    }
                    const buffer = await response.arrayBuffer();
                    if (buffer.byteLength > maxBytes) {
                        return { ok: false, status: response.status, tooLarge: true };
                    }
                    let binary = '';
                    const bytes = new Uint8Array(buffer);
                    const chunkSize = 0x8000;
                    for (let i = 0; i < bytes.length; i += chunkSize) {
                        binary += String.fromCharCode(...bytes.slice(i, i + chunkSize));
                    }
                    return {
                        ok: response.ok,
                        status: response.status,
                        type: response.type,
                        redirected: Boolean(response.redirected),
                        url: response.url || targetUrl,
                        contentType: response.headers.get('content-type'),
                        contentDisposition: response.headers.get('content-disposition'),
                        base64: btoa(binary),
                    };
                } finally {
                    if (timer !== null) clearTimeout(timer);
                }
            }""",
            fetch_arg,
        )
    except Exception:
        return None
    if not isinstance(payload, dict) or not payload.get("ok"):
        return None
    if payload.get("tooLarge") or payload.get("redirected"):
        return None
    if str(payload.get("type") or "").strip().lower() == "opaqueredirect":
        return None
    try:
        status_code = int(payload.get("status") or 0)
    except (TypeError, ValueError):
        status_code = 0
    if 300 <= status_code < 400:
        return None
    final_url = str(payload.get("url") or "").strip()
    if final_url and not is_allowed_download_url(final_url):
        return None
    raw_base64 = str(payload.get("base64") or "")
    if not raw_base64 or len(raw_base64) > _MAX_BASE64_INPUT_CHARS:
        return None
    try:
        data = base64.b64decode(raw_base64, validate=True)
    except Exception:
        return None
    if not data or len(data) > DEFAULT_POLICY.max_input_bytes:
        return None
    content_type = str(payload.get("contentType") or "")
    if looks_like_html_bytes(data) or "text/html" in content_type.lower():
        return None
    guessed = filename_from_content_disposition(str(payload.get("contentDisposition") or ""))
    sniffed_ext = sniff_extension_from_bytes(data)
    ext = (
        sniffed_ext
        or guess_extension_from_content_type(content_type)
        or (Path(file_label).suffix or None)
    )
    filename = _resolve_downloaded_filename(
        guessed=guessed,
        file_label=file_label,
        sniffed_ext=sniffed_ext,
        fallback_ext=ext,
    )
    return _apply_document_context(
        {
            "file_name": filename,
            "file_bytes": data,
            "source_label": file_label,
            "source_status_text": "",
            "source_page_text": "",
            **(
                {"original_file_name": sanitize_provenance_text(guessed, maximum=256)}
                if guessed
                else {}
            ),
        },
        document_context,
    )


def _has_label_filename_suffix(name: str) -> bool:
    suffix = Path(str(name or "")).suffix
    return bool(suffix and re.fullmatch(r"\.(?=.*[A-Za-z])[A-Za-z0-9]{1,10}", suffix))


def _filename_from_label_and_ext(file_label: str, ext: str | None) -> str:
    sanitized = sanitize_filename_preserve_suffix(str(file_label or ""), max_len=100)
    if _has_label_filename_suffix(sanitized):
        return sanitized
    return build_safe_filename(file_label, ext, max_len=100)


def _resolve_downloaded_filename(
    *,
    guessed: str | None,
    file_label: str,
    sniffed_ext: str | None,
    fallback_ext: str | None,
) -> str:
    if guessed:
        filename = sanitize_filename_preserve_suffix(guessed, max_len=100)
        if filename:
            # Preserve any explicitly declared Content-Disposition suffix (including unsupported
            # or invisible-character suffixes) so validate_artifact enforces mismatch policy.
            # Append sniffed_ext ONLY when the explicit header filename is genuinely extensionless.
            if not Path(filename).suffix and sniffed_ext:
                filename = build_safe_filename(filename, sniffed_ext, max_len=100)
            return filename
    return _filename_from_label_and_ext(file_label, fallback_ext)


def _click_and_capture_response_document(
    page,
    click_action,
    *,
    file_label: str,
    document_context: dict[str, object] | None = None,
) -> dict[str, object] | None:
    if not hasattr(page, "expect_response"):
        return None
    try:
        with page.expect_response(
            _response_looks_like_document,
            timeout=DOWNLOAD_EVENT_TIMEOUT,
        ) as response_info:
            _run_egp_limited_action(click_action)
    except Exception:
        return None
    response = getattr(response_info, "value", None)
    document = _document_from_response(response, file_label, document_context=document_context)
    if document is not None:
        return document
    return _document_from_browser_fetch(
        page,
        str(getattr(response, "url", "") or ""),
        file_label,
        document_context=document_context,
    )


def _handle_modal_download_action(
    page,
    download_button,
    *,
    file_label: str,
    url_before_click: str,
    pages_before_click: int,
    source_doc_label: str = "",
    document_context: dict[str, object] | None = None,
    current_modal_signature: tuple[str, ...] | None = None,
    visited_modal_signatures: frozenset[tuple[str, ...]] | None = None,
    modal_depth: int = 0,
) -> list[dict[str, object]] | None:
    session, owns_session = _get_or_create_session(page)

    def _run() -> list[dict[str, object]] | None:
        click_meta = _extract_click_metadata(download_button)
        obligation_key = f"modal:{sanitize_evidence_text(file_label, maximum=80) or 'doc'}"
        attempt = session.budget.start_attempt(obligation_key, target_key=file_label)
        with _ClickObservationScope(session, attempt=attempt, click_meta=click_meta) as scope:

            def _click_after_limiter() -> None:
                scope.mark_click_dispatched()
                _dispatch_single_click(page, download_button, prefer_native_click=True)

            _run_egp_limited_action(
                _click_after_limiter,
                budget=session.budget,
            )
            if scope.has_positive_transfer_signals():
                resolution = _materialize_scope_transfers(
                    scope,
                    doc_name=file_label,
                    use_suggested_filename=True,
                    document_context=document_context,
                )
                session.record_attempt_evidence(resolution)
                if resolution.status == "valid":
                    return _TargetDownloadResult(
                        [art.to_dict() for art in resolution.artifacts],
                        target_present=True,
                        dispatched=True,
                    )
                if resolution.status in {"unavailable", "invalid", "timeout", "failed"}:
                    fail_reason = resolution.reason or "document_target_failed"
                    return _TargetDownloadResult(
                        [],
                        target_present=True,
                        outcome_status=resolution.status,
                        outcome_reason=fail_reason,
                        child_failures=[(resolution.status, fail_reason)],
                        dispatched=True,
                    )
            return _capture_followup_after_click(
                page,
                file_label=file_label,
                url_before_click=url_before_click,
                pages_before_click=pages_before_click,
                source_doc_label=source_doc_label,
                document_context=document_context,
                current_modal_signature=current_modal_signature,
                scope=scope,
                visited_modal_signatures=visited_modal_signatures,
                modal_depth=modal_depth,
            )

    if owns_session:
        with session:
            return _run()
    return _run()


def _capture_followup_after_click(
    page,
    *,
    file_label: str,
    url_before_click: str,
    pages_before_click: int,
    source_doc_label: str = "",
    document_context: dict[str, object] | None = None,
    timeout_s: float = 8.0,
    current_modal_signature: tuple[str, ...] | None = None,
    scope: _ClickObservationScope | None = None,
    visited_modal_signatures: frozenset[tuple[str, ...]] | None = None,
    modal_depth: int = 0,
) -> list[dict[str, object]] | None:
    session = scope.session if scope is not None else _ACTIVE_ACQUISITION_SESSION.get()
    budget = session.budget if session is not None else None
    active_visited: set[tuple[str, ...]] = set(visited_modal_signatures or ())
    if current_modal_signature is not None:
        active_visited.add(current_modal_signature)
    pre_click_urls = scope.pre_click_viewer_urls if scope is not None else frozenset()
    deadline = time.monotonic() + max(0.2, timeout_s)
    if budget is not None:
        deadline = min(deadline, budget.deadline_monotonic)

    while time.monotonic() < deadline:
        if budget is not None:
            budget.check_active()
        if scope is not None and scope.has_positive_transfer_signals():
            resolution = _materialize_scope_transfers(
                scope,
                doc_name=file_label,
                use_suggested_filename=True,
                document_context=document_context,
            )
            scope.session.record_attempt_evidence(resolution)
            if resolution.status == "valid":
                return _TargetDownloadResult(
                    [art.to_dict() for art in resolution.artifacts],
                    target_present=True,
                    dispatched=True,
                )
            fail_reason = resolution.reason or "document_target_failed"
            return _TargetDownloadResult(
                [],
                target_present=True,
                outcome_status=resolution.status,
                outcome_reason=fail_reason,
                child_failures=[(resolution.status, fail_reason)],
                dispatched=True,
            )
        if _skip_known_missing_file_modal(
            page,
            file_label=file_label,
            click_context="nested_modal_followup",
            source_doc_label=source_doc_label,
        ):
            return _TargetDownloadResult(
                [],
                target_present=True,
                outcome_status="unavailable",
                outcome_reason="source_missing",
                child_failures=[("unavailable", "source_missing")],
            )
        if _page_has_inline_document_view(
            page,
            url_before_click=url_before_click,
            pre_click_urls=pre_click_urls,
        ):
            return _save_from_content_page(
                page,
                file_label,
                document_context=document_context,
            )
        if _strip_url_fragment(_safe_page_url(page)) != _strip_url_fragment(url_before_click):
            return _save_from_content_page(
                page,
                file_label,
                document_context=document_context,
            )
        if scope is not None:
            scope._discover_legacy_fake_popups()
            actionable_popups = [
                popup
                for popup in scope.owned_popups
                if not _is_placeholder_browser_page(_safe_page_url(popup))
            ]
            if actionable_popups:
                observations: list[ChannelObservation] = list(scope.unbound_observations)
                for popup_page in actionable_popups:
                    try:
                        tab_docs = _save_from_new_tab(
                            popup_page,
                            file_label,
                            document_context=document_context,
                        )
                    except ArtifactValidationError as exc:
                        observations.append(
                            ChannelObservation(
                                obligation_key=scope.attempt.obligation_key,
                                attempt_id=scope.attempt.attempt_id,
                                channel="popup_viewer",
                                attribution="attributable",
                                valid=False,
                                failure_reason=exc.reason,
                            )
                        )
                    else:
                        observations.extend(
                            _documents_to_observations(
                                tab_docs,
                                attempt=scope.attempt,
                                channel="popup_viewer",
                                document_context=document_context,
                                budget=budget,
                                empty_reason="new_tab_empty",
                            )
                        )
                resolution = resolve_attempt_observations(scope.attempt, observations)
                scope.session.record_attempt_evidence(resolution)
                if resolution.status == "valid":
                    return _TargetDownloadResult(
                        [art.to_dict() for art in resolution.artifacts],
                        target_present=True,
                        dispatched=True,
                    )
                fail_reason = resolution.reason or "new_tab_empty"
                return _TargetDownloadResult(
                    [],
                    target_present=True,
                    outcome_status=resolution.status,
                    outcome_reason=fail_reason,
                    child_failures=[(resolution.status, fail_reason)],
                    dispatched=True,
                )
        else:
            new_pages = _actionable_new_pages(
                page,
                pages_before_count=pages_before_click,
                close_placeholders=False,
            )
            owned_pages = [
                candidate
                for candidate in new_pages
                if not _page_supports_strict_ownership(candidate)
                or _safe_page_opener(candidate) is page
            ]
            if owned_pages:
                if len(owned_pages) == 1:
                    new_page = owned_pages[0]
                    try:
                        return _save_from_new_tab(
                            new_page,
                            file_label,
                            document_context=document_context,
                        )
                    finally:
                        try:
                            new_page.close()
                        except Exception:
                            pass
                attempt = AttemptIdentity(
                    obligation_key=f"followup:{sanitize_evidence_text(file_label, maximum=64) or 'doc'}",
                    attempt_number=1,
                    attempt_id=f"followup:{id(page)}",
                    target_key=file_label,
                )
                observations = []
                for popup_page in owned_pages:
                    try:
                        tab_docs = _save_from_new_tab(
                            popup_page,
                            file_label,
                            document_context=document_context,
                        )
                    except ArtifactValidationError as exc:
                        observations.append(
                            ChannelObservation(
                                obligation_key=attempt.obligation_key,
                                attempt_id=attempt.attempt_id,
                                channel="popup_viewer",
                                attribution="attributable",
                                valid=False,
                                failure_reason=exc.reason,
                            )
                        )
                    else:
                        observations.extend(
                            _documents_to_observations(
                                tab_docs,
                                attempt=attempt,
                                channel="popup_viewer",
                                document_context=document_context,
                                budget=budget,
                                empty_reason="new_tab_empty",
                            )
                        )
                    finally:
                        try:
                            popup_page.close()
                        except Exception:
                            pass
                resolution = resolve_attempt_observations(attempt, observations)
                if resolution.status == "valid":
                    return _TargetDownloadResult(
                        [art.to_dict() for art in resolution.artifacts],
                        target_present=True,
                        dispatched=True,
                    )
                fail_reason = resolution.reason or "new_tab_empty"
                return _TargetDownloadResult(
                    [],
                    target_present=True,
                    outcome_status=resolution.status,
                    outcome_reason=fail_reason,
                    child_failures=[(resolution.status, fail_reason)],
                    dispatched=True,
                )

        modal = (
            _query_visible_download_modal(page)
            if _page_is_real_playwright(page)
            else _find_modal_with_downloads(page)
        )
        if modal is not None:
            followup_modal_signature = _download_modal_signature(modal)
            if followup_modal_signature in active_visited:
                _pump_events(page, NEW_PAGE_ACTIONABLE_POLL_INTERVAL_S)
                continue
            if modal_depth + 1 > MAX_MODAL_NESTING_DEPTH:
                return _TargetDownloadResult(
                    [],
                    target_present=True,
                    outcome_status="failed",
                    outcome_reason="modal_depth_exceeded",
                    child_failures=[("failed", "modal_depth_exceeded")],
                )
            if scope is None:
                _close_placeholder_new_pages(page, pages_before_count=pages_before_click)
            next_visited = frozenset(
                (
                    *active_visited,
                    *((followup_modal_signature,) if followup_modal_signature is not None else ()),
                )
            )
            inherited_phase = str(
                (document_context or {}).get("observed_phase_context") or "unknown"
            )
            followup_phase = _derive_observed_phase_context(file_label, inherited=inherited_phase)
            followup_title = _read_modal_title(modal)
            if followup_title:
                followup_phase = _derive_observed_phase_context(
                    followup_title, inherited=followup_phase
                )
            followup_parent = _merge_parent_section_label(
                str((document_context or {}).get("parent_section_label") or "") or source_doc_label,
                file_label,
            )
            if followup_title:
                followup_parent = _merge_parent_section_label(followup_parent, followup_title)
            followup_context = _with_scoped_provenance(
                document_context,
                parent_section_label=followup_parent or None,
                source_target_key=(
                    str((document_context or {}).get("source_target_key") or "")
                    or source_doc_label
                    or None
                ),
                observed_phase_context=followup_phase,
            )
            return _call_download_documents_from_current_view(
                page,
                include_label=lambda label: True,
                source_doc_label=source_doc_label or file_label,
                document_context=followup_context,
                current_modal_signature=followup_modal_signature,
                visited_modal_signatures=next_visited,
                modal_depth=modal_depth + 1,
            )
        _pump_events(page, NEW_PAGE_ACTIONABLE_POLL_INTERVAL_S)
    if scope is not None and scope.failed_response_events:
        resolution = _materialize_scope_transfers(
            scope,
            doc_name=file_label,
            use_suggested_filename=True,
            document_context=document_context,
        )
        scope.session.record_attempt_evidence(resolution)
        fail_reason = resolution.reason or "document_target_failed"
        return _TargetDownloadResult(
            [],
            target_present=True,
            outcome_status=resolution.status
            if resolution.status in {"unavailable", "invalid", "timeout", "failed"}
            else "failed",
            outcome_reason=fail_reason,
            child_failures=[
                (
                    resolution.status
                    if resolution.status in {"unavailable", "invalid", "timeout", "failed"}
                    else "failed",
                    fail_reason,
                )
            ],
            dispatched=True,
        )
    if scope is None:
        _close_placeholder_new_pages(page, pages_before_count=pages_before_click)
    return None


def _download_modal_signature(modal) -> tuple[str, ...] | None:
    if modal is None:
        return None
    try:
        rows = modal.query_selector_all("table tbody tr")
    except Exception:
        rows = []
    row_signatures: list[str] = []
    for row in rows:
        try:
            cells = row.query_selector_all("td")
        except Exception:
            cells = []
        parts = [str(cell.inner_text() or "").strip() for cell in cells]
        row_signatures.append(" | ".join(part for part in parts if part))
    return tuple(row_signatures)


def _actionable_new_pages(
    page,
    *,
    pages_before: list[object] | None = None,
    pages_before_count: int | None = None,
    close_placeholders: bool = True,
) -> list[object]:
    try:
        current_pages = list(page.context.pages)
    except Exception:
        return []
    if pages_before is not None:
        new_pages = [
            current_page for current_page in current_pages if current_page not in pages_before
        ]
    elif pages_before_count is not None:
        new_pages = current_pages[max(0, int(pages_before_count)) :]
    else:
        new_pages = current_pages
    actionable_pages: list[object] = []
    for new_page in new_pages:
        page_url = _safe_page_url(new_page)
        if _is_placeholder_browser_page(page_url):
            if close_placeholders:
                try:
                    new_page.close()
                except Exception:
                    pass
            continue
        actionable_pages.append(new_page)
    return actionable_pages


def _latest_actionable_new_page(
    page,
    *,
    pages_before: list[object] | None = None,
    pages_before_count: int | None = None,
    close_placeholders: bool = True,
):
    new_pages = _actionable_new_pages(
        page,
        pages_before=pages_before,
        pages_before_count=pages_before_count,
        close_placeholders=close_placeholders,
    )
    if not new_pages:
        return None
    latest_page = new_pages[-1]
    for surplus_page in new_pages[:-1]:
        try:
            surplus_page.close()
        except Exception:
            pass
    return latest_page


def _wait_for_actionable_new_page(
    page,
    *,
    pages_before: list[object] | None = None,
    pages_before_count: int | None = None,
    timeout_s: float = NEW_PAGE_ACTIONABLE_TIMEOUT_S,
):
    deadline = time.monotonic() + max(0.0, timeout_s)
    while True:
        new_page = _latest_actionable_new_page(
            page,
            pages_before=pages_before,
            pages_before_count=pages_before_count,
            close_placeholders=False,
        )
        if new_page is not None:
            return new_page
        if time.monotonic() >= deadline:
            _close_placeholder_new_pages(
                page,
                pages_before=pages_before,
                pages_before_count=pages_before_count,
            )
            return None
        _sleep(NEW_PAGE_ACTIONABLE_POLL_INTERVAL_S)


def _close_placeholder_new_pages(
    page,
    *,
    pages_before: list[object] | None = None,
    pages_before_count: int | None = None,
) -> None:
    _actionable_new_pages(
        page,
        pages_before=pages_before,
        pages_before_count=pages_before_count,
        close_placeholders=True,
    )


def _safe_page_url(page) -> str:
    try:
        return str(getattr(page, "url", "") or "")
    except Exception:
        return ""


def _is_placeholder_browser_page(url: str | None) -> bool:
    lowered = str(url or "").strip().lower()
    return lowered.startswith(("about:blank", "chrome://new-tab-page"))


def _is_placeholder_or_error_browser_page(url: str | None) -> bool:
    lowered = str(url or "").strip().lower()
    return not lowered or lowered.startswith(
        ("about:blank", "chrome://new-tab-page", "chrome-error://")
    )


def _page_has_inline_document_view(
    page,
    *,
    url_before_click: str,
    pre_click_urls: frozenset[str] = frozenset(),
) -> bool:
    current_url = _safe_page_url(page)
    if (
        _strip_url_fragment(current_url)
        and _strip_url_fragment(current_url) != _strip_url_fragment(url_before_click)
        and is_show_htmlfile_url(current_url)
        and is_allowed_download_url(current_url)
    ):
        return True
    if current_url.startswith("blob:") and _is_allowed_blob_or_document_origin(current_url):
        return True
    if pre_click_urls:
        try:
            inferred_url = _infer_document_url_from_page(page, exclude_urls=pre_click_urls)
        except TypeError:
            inferred_url = _infer_document_url_from_page(page)
    else:
        inferred_url = _infer_document_url_from_page(page)
    return bool(inferred_url and is_allowed_download_url(inferred_url))


def _is_consulting_document_context(document_context: dict[str, object] | None) -> bool:
    project_state = str((document_context or {}).get("project_state") or "").strip().casefold()
    return project_state == ProjectState.OPEN_CONSULTING.value


def _should_prefer_followup_capture(
    doc_name: str,
    click_meta: dict[str, object] | None,
    *,
    document_context: dict[str, object] | None = None,
) -> bool:
    document_type, _ = classify_document(label=doc_name)
    lowered_name = str(doc_name or "").strip().casefold()
    href = str((click_meta or {}).get("href") or "").strip()
    tag = str((click_meta or {}).get("tag") or "").strip().casefold()
    class_name = str((click_meta or {}).get("className") or "").strip().casefold()
    text_content = str((click_meta or {}).get("textContent") or "").strip().casefold()
    if "แผนการจัดซื้อ" in lowered_name or "procurement plan" in lowered_name:
        return True
    if tag in {"td", "tr"}:
        return True
    if (
        not href
        and tag == "a"
        and "btn" not in class_name
        and text_content not in {"download", "ดาวน์โหลด"}
    ):
        return True
    if document_type is DocumentType.INVITATION and _is_consulting_document_context(
        document_context
    ):
        return True
    return False


def _should_probe_before_expect_download(
    doc_name: str,
    click_meta: dict[str, object] | None,
    *,
    document_context: dict[str, object] | None = None,
) -> bool:
    return _should_prefer_followup_capture(
        doc_name,
        click_meta,
        document_context=document_context,
    )


def _followup_timeout_for_document(
    doc_name: str,
    click_meta: dict[str, object] | None,
    *,
    document_context: dict[str, object] | None = None,
) -> float:
    document_type, _ = classify_document(label=doc_name)
    lowered_name = str(doc_name or "").strip().casefold()
    href = str((click_meta or {}).get("href") or "").strip()
    tag = str((click_meta or {}).get("tag") or "").strip().casefold()
    if document_type is DocumentType.INVITATION and _is_consulting_document_context(
        document_context
    ):
        return 4.0
    if "แผนการจัดซื้อ" in lowered_name or "procurement plan" in lowered_name:
        return 4.0
    if not href and tag == "a" and _is_consulting_document_context(document_context):
        return 4.0
    return 2.0


def _click_and_capture_immediate_download_or_missing_modal(
    page,
    click_action,
    *,
    file_label: str,
    click_context: str,
    source_doc_label: str = "",
    timeout_s: float = IMMEDIATE_MODAL_CHECK_TIMEOUT_S,
):
    downloads = []

    def _record_download(download) -> None:
        downloads.append(download)

    listener_registered = _register_download_listener(page, _record_download)
    try:
        _run_egp_limited_action(click_action)
        deadline = time.monotonic() + max(0.1, timeout_s)
        while time.monotonic() < deadline:
            if downloads:
                return downloads[-1]
            if _skip_known_missing_file_modal(
                page,
                file_label=file_label,
                click_context=click_context,
                source_doc_label=source_doc_label,
            ):
                raise KnownMissingFileModal from None
            _sleep(0.1)
        if downloads:
            return downloads[-1]
        if _skip_known_missing_file_modal(
            page,
            file_label=file_label,
            click_context=click_context,
            source_doc_label=source_doc_label,
        ):
            raise KnownMissingFileModal from None
        return None
    finally:
        if listener_registered:
            _remove_download_listener(page, _record_download)


def _register_download_listener(page, handler) -> bool:
    try:
        page.on("download", handler)
        return True
    except Exception:
        return False


def _remove_download_listener(page, handler) -> None:
    for method_name in ("remove_listener", "off"):
        try:
            method = getattr(page, method_name)
        except Exception:
            continue
        try:
            method("download", handler)
            return
        except Exception:
            continue


def _find_modal_with_downloads(page):
    immediate = _query_visible_download_modal(page)
    if immediate is not None:
        return immediate
    if _has_visible_subpage_download_table(page):
        return None
    session = _ACTIVE_ACQUISITION_SESSION.get()
    budget = session.budget if session is not None else None
    if budget is not None and budget.is_expired():
        return None
    try:
        page.wait_for_selector(
            ".modal.show table tbody tr, .modal.fade.show table tbody tr",
            timeout=_bounded_playwright_timeout_ms(8_000, budget),
        )
    except (PlaywrightTimeout, AcquisitionCancelledError, AcquisitionDeadlineExceededError):
        return None
    return _query_visible_download_modal(page)


def _get_page_url(page) -> str:
    try:
        return str(getattr(page, "url", "") or "")
    except Exception:
        return ""


def _is_project_detail_page(page, *, detail_url: str) -> bool:
    current_url = _strip_url_fragment(_get_page_url(page))
    if detail_url:
        return current_url.rstrip("/") == _strip_url_fragment(detail_url).rstrip("/")
    return "/procurement/" in current_url


def _ensure_project_detail_page(page, *, detail_url: str) -> None:
    if not detail_url:
        return
    if _is_project_detail_page(page, detail_url=detail_url):
        return
    session = _ACTIVE_ACQUISITION_SESSION.get()
    budget = session.budget if session is not None else None
    for _ in range(3):
        if budget is not None and budget.is_expired():
            return
        _click_back_or_exit(page)
        if _is_project_detail_page(page, detail_url=detail_url):
            return
    if budget is not None and budget.is_expired():
        return
    try:
        _rate_limited_page_goto(
            page,
            detail_url,
            wait_until="domcontentloaded",
            timeout=DOWNLOAD_TIMEOUT,
            budget=budget,
        )
    except Exception:
        return
    sleep_s = 1.0 if budget is None else min(1.0, budget.remaining_seconds())
    if sleep_s > 0.0:
        _sleep(sleep_s)


def dismiss_modal(page) -> None:
    clear_site_error_toast(page)
    page.evaluate(
        """() => {
            document.querySelectorAll('.modal.show, .modal.fade.show').forEach(modal => {
                modal.classList.remove('show');
                modal.style.display = 'none';
                modal.setAttribute('aria-hidden', 'true');
            });
            document.querySelectorAll('.modal-backdrop').forEach(backdrop => backdrop.remove());
            document.body.classList.remove('modal-open');
            document.body.style.removeProperty('overflow');
            document.body.style.removeProperty('padding-right');
        }"""
    )
    _sleep(0.5)


def _compact_modal_text(value: str) -> str:
    return re.sub(r"\s+", "", str(value or ""))


def _normalize_modal_text(value: str) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _matches_target_document_label(target_doc: str, label_text: str) -> bool:
    normalized_label = str(label_text or "").strip()
    if not normalized_label:
        return False
    if target_doc == "ร่างเอกสารประกวดราคา":
        return is_draft_tor_doc_label(normalized_label)
    if target_doc == "เอกสารประกวดราคา":
        return is_final_tor_doc_label(normalized_label)
    return target_doc in normalized_label


def _read_element_text(element) -> str:
    try:
        return str(element.inner_text() or "")
    except Exception:
        try:
            return str(element.text_content() or "")
        except Exception:
            return ""


def _find_known_missing_file_modal(page) -> dict[str, object] | None:
    try:
        candidates = page.query_selector_all(SYSTEM_MODAL_SELECTORS)
    except Exception:
        return None
    for modal in candidates:
        try:
            if hasattr(modal, "is_visible") and not modal.is_visible():
                continue
        except Exception:
            continue
        text = _normalize_modal_text(_read_element_text(modal))
        compact_text = _compact_modal_text(text)
        if not any(
            _compact_modal_text(marker) in compact_text for marker in MISSING_FILE_MODAL_MARKERS
        ):
            continue
        code_match = re.search(r"\bE\d{4,}\b", text)
        return {
            "modal": modal,
            "text": text,
            "code": code_match.group(0) if code_match else "",
        }
    return None


def _dismiss_known_system_modal(page, modal) -> None:
    clicked = False
    try:
        button = modal.query_selector(
            ".swal2-confirm, button, [role='button'], input[type='button'], input[type='submit']"
        )
        if button is not None:
            button.click()
            clicked = True
    except Exception:
        clicked = False
    if not clicked:
        try:
            page.keyboard.press("Escape")
            clicked = True
        except Exception:
            clicked = False
    if not clicked:
        try:
            page.evaluate(
                """() => {
                    const visible = (el) => {
                        const style = window.getComputedStyle(el);
                        return style.display !== 'none' && style.visibility !== 'hidden';
                    };
                    const markers = ['E4514', 'ค้นหาไฟล์เอกสารไม่พบ', 'ไม่พบไฟล์ในโครงการนี้'];
                    const dialogs = Array.from(
                        document.querySelectorAll(
                            '.modal.show, .modal.fade.show, .swal2-popup, [role="dialog"]'
                        )
                    ).filter(visible);
                    const dialog = dialogs.find((candidate) => {
                        const text = (candidate.textContent || '').replace(/\\s+/g, '');
                        return markers.some((marker) => text.includes(marker.replace(/\\s+/g, '')));
                    });
                    if (!dialog) return false;
                    const buttons = Array.from(
                        dialog.querySelectorAll(
                            '.swal2-confirm, button, [role="button"], input[type="button"], input[type="submit"]'
                        )
                    ).filter(visible);
                    const preferred = buttons.find((button) => {
                        const text = (button.textContent || button.value || '').trim();
                        return ['ตกลง', 'OK', 'Ok', 'ปิด', 'Close'].some((label) => text.includes(label));
                    }) || buttons[0];
                    if (preferred) {
                        preferred.click();
                        return true;
                    }
                    dialog.classList.remove('show');
                    dialog.style.display = 'none';
                    return true;
                }"""
            )
        except Exception:
            pass
    _sleep(0.3)


def _skip_known_missing_file_modal(
    page,
    *,
    file_label: str,
    click_context: str,
    source_doc_label: str = "",
) -> bool:
    modal_info = _find_known_missing_file_modal(page)
    if modal_info is None:
        return False
    modal_text = sanitize_evidence_text(str(modal_info.get("text") or ""), maximum=200)
    modal_code = sanitize_evidence_text(str(modal_info.get("code") or ""), maximum=32)
    logger.info(
        "e-GP source document is unavailable",
        extra={
            "egp_event": "document_unavailable_on_source",
            "project_detail_url": sanitize_url_for_log(_get_page_url(page)),
            "source_label": sanitize_evidence_text(file_label, maximum=128),
            "source_doc_label": sanitize_evidence_text(source_doc_label, maximum=128),
            "inner_file_label": (
                sanitize_evidence_text(file_label, maximum=128) if source_doc_label else ""
            ),
            "download_click_context": sanitize_evidence_text(click_context, maximum=64),
            "modal_code": modal_code,
            "modal_text": modal_text,
            "unavailable_reason": "known_missing_file_modal",
        },
    )
    _dismiss_known_system_modal(page, modal_info.get("modal"))
    return True


def run_with_toast_recovery(
    page,
    action,
    label: str,
    retries: int = TOAST_RECOVERY_RETRIES,
    missing_file_context: dict[str, str] | None = None,
):
    clear_site_error_toast(page)
    for attempt in range(retries + 1):
        try:
            return action()
        except PlaywrightTimeout:
            had_toast = clear_site_error_toast(page)
            _cancel_pending_downloads(page)
            if missing_file_context and _skip_known_missing_file_modal(
                page,
                file_label=str(missing_file_context.get("file_label") or label),
                click_context=str(missing_file_context.get("click_context") or label),
                source_doc_label=str(missing_file_context.get("source_doc_label") or ""),
            ):
                raise KnownMissingFileModal from None
            if attempt < retries:
                if had_toast:
                    _sleep(
                        exponential_backoff_delay(
                            attempt=attempt,
                            base_seconds=0.8,
                            max_seconds=5.0,
                        )
                    )
                continue
            raise


def _cancel_pending_downloads(page) -> None:
    try:
        page.evaluate(
            """() => {
                window.stop();
            }"""
        )
    except Exception:
        pass


def _click_local_modal_exit(page) -> bool:
    try:
        clicked = page.evaluate(
            """() => {
                const labels = ['ออก', 'กลับ', 'ปิด', 'Close'];
                const normalize = (value) => String(value || '').trim();
                const isVisible = (el) => {
                    if (!el) return false;
                    const style = window.getComputedStyle(el);
                    return style.display !== 'none'
                        && style.visibility !== 'hidden'
                        && style.opacity !== '0'
                        && (el.offsetParent !== null || style.position === 'fixed');
                };
                const closestDialogs = Array.from(
                    document.querySelectorAll(
                        '.modal.show, .modal.fade.show, .swal2-popup, [role="dialog"]'
                    )
                ).filter(isVisible);
                for (let index = closestDialogs.length - 1; index >= 0; index -= 1) {
                    const dialog = closestDialogs[index];
                    const candidates = Array.from(
                        dialog.querySelectorAll(
                            '[data-dismiss="modal"], .btn-close, .close, button, [role="button"], input[type="button"], input[type="submit"]'
                        )
                    ).filter(isVisible);
                    const preferred = candidates.find((button) => {
                        const text = normalize(button.textContent || button.value || '');
                        const aria = normalize(
                            (button.getAttribute && (
                                button.getAttribute('aria-label') ||
                                button.getAttribute('title')
                            )) || ''
                        );
                        if (text && labels.some((label) => text.includes(label))) {
                            return true;
                        }
                        return ['close', 'dismiss', 'ปิด'].some((label) =>
                            aria.toLowerCase().includes(label)
                        );
                    });
                    if (preferred) {
                        preferred.click();
                        return true;
                    }
                }
                return false;
            }"""
        )
    except Exception:
        return False
    if clicked:
        _sleep(1)
    return bool(clicked)


def _click_back_or_exit(page) -> None:
    for _ in range(3):
        clear_site_error_toast(page)
        if _click_local_modal_exit(page):
            return
        dismiss_modal(page)
        clear_site_error_toast(page)
        _sleep(0.5)
        clicked = page.evaluate(
            """() => {
                const labels = ['ออก', 'กลับ', 'ปิด', 'Close'];
                for (const label of labels) {
                    const buttons = document.querySelectorAll('button');
                    for (const button of buttons) {
                        if (button.textContent.trim().includes(label) && button.offsetParent !== null) {
                            button.click();
                            return true;
                        }
                    }
                }
                return false;
            }"""
        )
        if clicked:
            _sleep(1)
            return
    page.keyboard.press("Escape")
    _sleep(1)


def _extract_click_metadata(btn) -> dict[str, object]:
    try:
        return btn.evaluate(
            """(el) => {
                if (!el) {
                    return {
                        href: null,
                        rawHref: null,
                        onclick: null,
                        tag: null,
                        dataToggle: null,
                        className: null,
                        textContent: null,
                        insideTable: null,
                        elementId: null,
                        rowSignature: null,
                    };
                }
                const a = el.closest && el.closest('a[href]') ? el.closest('a[href]') : null;
                const rawHref = (a && a.hasAttribute && a.hasAttribute('href'))
                    ? a.getAttribute('href')
                    : ((el.hasAttribute && el.hasAttribute('href')) ? el.getAttribute('href') : null);
                const href = (a && a.href) || el.href || rawHref || null;
                const onclick = el.getAttribute ? el.getAttribute('onclick') : null;
                const tag = el.tagName ? String(el.tagName).toLowerCase() : null;
                const dataToggle = el.getAttribute ? el.getAttribute('data-toggle') : null;
                const className = el.className ? String(el.className) : null;
                const textContent = el.textContent ? String(el.textContent).trim() : null;
                const insideTable = Boolean(el.closest && el.closest('table'));
                const elementId = (el.getAttribute && el.getAttribute('id')) || (a && a.getAttribute && a.getAttribute('id')) || null;
                const tr = el.closest ? el.closest('tr') : null;
                let rowSignature = null;
                if (tr) {
                    const cells = Array.from(tr.querySelectorAll('td, th'))
                        .map((cell) => String(cell.textContent || '').replace(/\\s+/g, ' ').trim())
                        .filter(Boolean);
                    rowSignature = cells.length
                        ? cells.join(' | ')
                        : (String(tr.textContent || '').replace(/\\s+/g, ' ').trim() || null);
                }
                return {
                    href,
                    rawHref,
                    onclick,
                    tag,
                    dataToggle,
                    className,
                    textContent,
                    insideTable,
                    elementId,
                    rowSignature,
                };
            }"""
        )
    except Exception:
        return {
            "href": None,
            "rawHref": None,
            "onclick": None,
            "tag": None,
            "dataToggle": None,
            "className": None,
            "textContent": None,
            "insideTable": None,
            "elementId": None,
            "rowSignature": None,
        }


def _looks_like_modal_open_action(click_meta: dict[str, object] | None) -> bool:
    if not click_meta:
        return False
    data_toggle = str(click_meta.get("dataToggle") or "").strip().casefold()
    onclick = str(click_meta.get("onclick") or "").strip().casefold()
    class_name = str(click_meta.get("className") or "").strip().casefold()
    text_content = str(click_meta.get("textContent") or "").strip().casefold()
    href = str(click_meta.get("href") or "").strip()
    if data_toggle == "modal":
        return True
    if "modal" in onclick or "modal" in class_name:
        return True
    if not href and text_content == "description":
        return True
    return False


def _download_to_document(
    download,
    *,
    source_label: str,
    file_name: str | None = None,
    document_context: dict[str, object] | None = None,
    budget: AcquisitionBudget | None = None,
    delete_after_read: bool = False,
) -> dict[str, object]:
    suggested = str(getattr(download, "suggested_filename", "") or "").strip()
    resolved_file_name = str(file_name or suggested)
    file_bytes = _read_download_bytes(
        download,
        resolved_file_name,
        delete_after_read=delete_after_read,
    )
    validated = validate_artifact(
        file_bytes,
        file_name=resolved_file_name,
        policy=_effective_validation_policy(budget),
    )
    payload: dict[str, object] = {
        "file_name": resolved_file_name,
        "file_bytes": file_bytes,
        "source_label": source_label,
        "source_status_text": "",
        "source_page_text": "",
        "sha256": validated.sha256,
        "size_bytes": validated.size_bytes,
        "format": validated.format,
    }
    if suggested:
        payload["original_file_name"] = sanitize_provenance_text(suggested, maximum=256)
    return _apply_document_context(payload, document_context)


def _read_bounded_download_file(path: Path) -> bytes:
    with path.open("rb") as file_handle:
        data = file_handle.read(DEFAULT_POLICY.max_input_bytes + 1)
    if len(data) > DEFAULT_POLICY.max_input_bytes:
        raise ArtifactValidationError("input_too_large")
    return data


def _best_effort_delete_download(download: object) -> None:
    delete_fn = getattr(download, "delete", None)
    if callable(delete_fn):
        try:
            delete_fn()
        except Exception:
            pass


def _read_download_bytes(
    download,
    file_name: str,
    *,
    delete_after_read: bool = False,
) -> bytes:
    failure_fn = getattr(download, "failure", None)
    if callable(failure_fn):
        try:
            failure_reason = failure_fn()
        except Exception as exc:
            if delete_after_read:
                _best_effort_delete_download(download)
            raise DownloadAcquisitionError("download_failed") from exc
        if failure_reason:
            if delete_after_read:
                _best_effort_delete_download(download)
            raise DownloadAcquisitionError("download_failed")

    path_failed = False
    path_value: object | None = None
    path_fn = getattr(download, "path", None)
    if callable(path_fn):
        try:
            path_value = path_fn()
        except Exception:
            path_failed = True
            path_value = None

    if path_value:
        try:
            data = _read_bounded_download_file(Path(str(path_value)))
            if delete_after_read:
                _best_effort_delete_download(download)
            return data
        except ArtifactValidationError:
            if delete_after_read:
                _best_effort_delete_download(download)
            raise
        except OSError:
            path_failed = True

    save_as_fn = getattr(download, "save_as", None)
    if not callable(save_as_fn):
        if delete_after_read:
            _best_effort_delete_download(download)
        if path_failed:
            raise DownloadAcquisitionError("save_as_failed")
        return b""

    with _safe_download_temp_dir() as tmp_dir:
        saved_path = Path(tmp_dir) / "artifact.bin"
        try:
            save_as_fn(str(saved_path))
            data = _read_bounded_download_file(saved_path)
        except ArtifactValidationError:
            if delete_after_read:
                _best_effort_delete_download(download)
            raise
        except Exception as exc:
            if delete_after_read:
                _best_effort_delete_download(download)
            raise DownloadAcquisitionError("save_as_failed") from exc
    if delete_after_read:
        _best_effort_delete_download(download)
    return data


def _build_document_context(
    *,
    source_status_text: str = "",
    source_page_text: str = "",
    project_state: str | None = None,
) -> dict[str, object]:
    return {
        "source_status_text": source_status_text,
        "source_page_text": source_page_text,
        "project_state": project_state,
    }


def _apply_document_context(
    document: dict[str, object],
    document_context: dict[str, object] | None,
) -> dict[str, object]:
    if not document_context:
        return document
    resolved = dict(document)
    if not resolved.get("source_status_text"):
        resolved["source_status_text"] = str(document_context.get("source_status_text") or "")
    if not resolved.get("source_page_text"):
        resolved["source_page_text"] = str(document_context.get("source_page_text") or "")
    if resolved.get("project_state") is None and document_context.get("project_state") is not None:
        resolved["project_state"] = str(document_context["project_state"])
    for key, max_len in (
        ("parent_section_label", 256),
        ("source_target_key", 128),
        ("original_file_name", 256),
    ):
        if not resolved.get(key) and document_context.get(key):
            cleaned = sanitize_provenance_text(document_context.get(key), maximum=max_len)
            if cleaned:
                resolved[key] = cleaned
    ctx_phase = str(document_context.get("observed_phase_context") or "").strip().casefold()
    doc_phase = str(resolved.get("observed_phase_context") or "").strip().casefold()
    if ctx_phase in {"draft", "final", "unknown", "conflicting"}:
        if not doc_phase or doc_phase == "unknown":
            resolved["observed_phase_context"] = ctx_phase
        elif doc_phase == "conflicting" or ctx_phase == "conflicting":
            resolved["observed_phase_context"] = "conflicting"
        elif doc_phase != ctx_phase and ctx_phase in {"draft", "final"}:
            resolved["observed_phase_context"] = "conflicting"
    return resolved


def _save_via_request(
    page,
    doc_name: str,
    fallback_url: str | None = None,
    *,
    document_context: dict[str, object] | None = None,
) -> dict[str, object] | None:
    session = _ACTIVE_ACQUISITION_SESSION.get()
    budget = session.budget if session is not None else None
    url = _infer_document_url_from_page(page) or resolve_http_url(
        fallback_url, base_url=getattr(page, "url", None)
    )
    if not url or not is_allowed_download_url(url):
        return None

    current_url = url
    visited_urls: set[str] = set()
    response = None
    for _ in range(MAX_DOWNLOAD_REDIRECTS + 1):
        if budget is not None:
            budget.check_active()
        if current_url in visited_urls or not is_allowed_download_url(current_url):
            return None
        visited_urls.add(current_url)
        try:
            response = _rate_limited_request_get(
                page,
                current_url,
                timeout=SUBPAGE_DOWNLOAD_TIMEOUT,
                max_redirects=0,
                budget=budget,
            )
        except TypeError:
            response = _rate_limited_request_get(
                page,
                current_url,
                timeout=SUBPAGE_DOWNLOAD_TIMEOUT,
            )
        if not _response_chain_allowed(response, require_url=False):
            return None
        headers = response.headers if hasattr(response, "headers") else {}
        headers_lower = (
            {str(k).lower(): v for k, v in headers.items()} if isinstance(headers, dict) else {}
        )
        try:
            status_code = int(
                getattr(response, "status", 200 if getattr(response, "ok", False) else 0) or 0
            )
        except (TypeError, ValueError):
            status_code = 0
        if status_code in {301, 302, 303, 307, 308}:
            location = str(headers_lower.get("location") or "").strip()
            if not location:
                return None
            next_url = urljoin(current_url, location)
            if not is_allowed_download_url(next_url):
                return None
            current_url = next_url
            continue
        break
    else:
        return None

    if response is None or not getattr(response, "ok", False):
        return None
    if not _response_chain_allowed(response, require_url=False):
        return None
    headers = response.headers if hasattr(response, "headers") else {}
    headers_lower = (
        {str(k).lower(): v for k, v in headers.items()} if isinstance(headers, dict) else {}
    )
    content_length_raw = headers_lower.get("content-length")
    if content_length_raw is not None:
        try:
            if int(str(content_length_raw).strip()) > DEFAULT_POLICY.max_input_bytes:
                return None
        except ValueError:
            pass
    data = response.body()
    if not data or len(data) > DEFAULT_POLICY.max_input_bytes:
        return None
    content_type = headers_lower.get("content-type")
    if looks_like_html_bytes(data) or (content_type and "text/html" in str(content_type).lower()):
        return None
    guessed = filename_from_content_disposition(
        str(headers_lower.get("content-disposition"))
        if headers_lower.get("content-disposition") is not None
        else None
    )
    sniffed_ext = sniff_extension_from_bytes(data)
    ext = (
        sniffed_ext
        or guess_extension_from_content_type(
            str(content_type) if content_type is not None else None
        )
        or (Path(urlparse(current_url).path).suffix or None)
    )
    filename = _resolve_downloaded_filename(
        guessed=guessed,
        file_label=doc_name,
        sniffed_ext=sniffed_ext,
        fallback_ext=ext,
    )
    return _apply_document_context(
        {
            "file_name": filename,
            "file_bytes": data,
            "source_label": doc_name,
            "source_status_text": "",
            "source_page_text": "",
            **(
                {"original_file_name": sanitize_provenance_text(guessed, maximum=256)}
                if guessed
                else {}
            ),
        },
        document_context,
    )


def _save_blob_url_from_page(
    page,
    doc_name: str,
    *,
    document_context: dict[str, object] | None = None,
) -> dict[str, object] | None:
    current_url = str(getattr(page, "url", "") or "")
    if not current_url.startswith("blob:"):
        return None
    if not _is_allowed_blob_or_document_origin(current_url):
        return None
    session = _ACTIVE_ACQUISITION_SESSION.get()
    if session is not None:
        session.budget.check_active()
    payload = page.evaluate(
        """async () => {
            try {
                const response = await fetch(window.location.href);
                const blob = await response.blob();
                const buffer = await blob.arrayBuffer();
                const bytes = new Uint8Array(buffer);
                const chunkSize = 0x8000;
                let binary = '';
                for (let index = 0; index < bytes.length; index += chunkSize) {
                    binary += String.fromCharCode(...bytes.slice(index, index + chunkSize));
                }
                return {
                    base64: btoa(binary),
                    mimeType: blob.type || null,
                };
            } catch (error) {
                return null;
            }
        }"""
    )
    if not payload or not payload.get("base64"):
        return None
    raw_base64 = str(payload["base64"])
    if len(raw_base64) > _MAX_BASE64_INPUT_CHARS:
        return None
    try:
        data = base64.b64decode(raw_base64, validate=True)
    except Exception:
        return None
    if not data or len(data) > DEFAULT_POLICY.max_input_bytes:
        return None
    mime_type = str(payload.get("mimeType") or "").strip() or None
    sniffed_ext = sniff_extension_from_bytes(data)
    ext = sniffed_ext or guess_extension_from_content_type(mime_type)
    filename = _resolve_downloaded_filename(
        guessed=None,
        file_label=doc_name,
        sniffed_ext=sniffed_ext,
        fallback_ext=ext,
    )
    return _apply_document_context(
        {
            "file_name": filename,
            "file_bytes": data,
            "source_label": doc_name,
            "source_status_text": "",
            "source_page_text": "",
        },
        document_context,
    )


def _infer_document_url_from_page(
    page,
    *,
    exclude_urls: frozenset[str] = frozenset(),
) -> str | None:
    try:
        viewer_url = str(page.url or "")
    except Exception:
        viewer_url = ""
    viewer_url_allowed = bool(viewer_url and is_allowed_download_url(viewer_url))
    if viewer_url.lower().startswith(("http://", "https://")) and not viewer_url_allowed:
        return None
    candidate = extract_document_url_from_viewer_url(viewer_url)
    if candidate:
        if (
            viewer_url_allowed
            and is_allowed_download_url(candidate)
            and candidate not in exclude_urls
        ):
            return candidate
    if viewer_url_allowed and viewer_url not in exclude_urls:
        lowered = viewer_url.lower()
        if any(marker in lowered for marker in (".pdf", ".zip", "download", "dl=")):
            return viewer_url
    try:
        src = page.evaluate(
            """() => {
                const el = document.querySelector('embed[src], iframe[src], object[data]');
                if (!el) return null;
                return el.getAttribute('src') || el.getAttribute('data');
            }"""
        )
        if src:
            raw_src = resolve_http_url(str(src), base_url=viewer_url or None) or str(src)
            extracted = extract_document_url_from_viewer_url(str(src))
            resolved = extracted or raw_src
            if (
                resolved.startswith(("http://", "https://"))
                and is_allowed_download_url(resolved)
                and (
                    not raw_src.startswith(("http://", "https://"))
                    or is_allowed_download_url(raw_src)
                )
                and resolved not in exclude_urls
            ):
                return resolved
    except Exception:
        pass
    try:
        urls = page.evaluate(
            """() => {
                const out = [];
                const add = (value) => {
                    if (!value) return;
                    try {
                        out.push(new URL(value, window.location.href).toString());
                    } catch (error) {}
                };
                document.querySelectorAll('a[href]').forEach((anchor) => {
                    add(anchor.getAttribute('href'));
                });
                document.querySelectorAll('embed[src], iframe[src], object[data]').forEach((el) => {
                    add(el.getAttribute('src') || el.getAttribute('data'));
                });
                return out.slice(0, 200);
            }"""
        )
        base_url = viewer_url or None
        for raw_url in urls or []:
            raw_str = str(raw_url)
            extracted = extract_document_url_from_viewer_url(raw_str)
            resolved = extracted or resolve_http_url(raw_str, base_url=base_url)
            if not resolved or not is_allowed_download_url(resolved):
                continue
            if (
                extracted
                and raw_str.startswith(("http://", "https://"))
                and not is_allowed_download_url(raw_str)
            ):
                continue
            if resolved in exclude_urls:
                continue
            lowered = resolved.lower()
            if any(marker in lowered for marker in (".pdf", ".zip", "download", "file=", "dl=")):
                return resolved
    except Exception:
        pass
    return None


def is_tor_file(filename: str) -> bool:
    lowered = filename.lower()
    if lowered.startswith("pricebuild"):
        return False
    return re.match(r"^(?:p)?b\d+\.pdf$", lowered) is None


def is_tor_doc_label(label: str) -> bool:
    return has_tor_markers(label)


def is_draft_tor_doc_label(label: str) -> bool:
    return has_draft_tor_markers(label)


def is_final_tor_doc_label(label: str) -> bool:
    return has_tor_markers(label) and not has_draft_tor_markers(label)


def extract_file_label_from_cell_texts(texts: list[str]) -> str:
    cleaned = [str(text or "").strip() for text in texts or []]
    cleaned = [text for text in cleaned if text]
    if not cleaned:
        return ""
    for text in cleaned:
        if re.search(r"\.(?:zip|pdf|docx?|xlsx?)\b", text, flags=re.IGNORECASE):
            return text
    if len(cleaned) >= 2 and cleaned[0].isdigit():
        return cleaned[1]
    return cleaned[0]


def sanitize_filename(name: str) -> str:
    cleaned = re.sub(r'[\\/*?:"<>|]', "", name)
    cleaned = cleaned.replace("\n", " ").replace("\r", " ").strip()
    return re.sub(r"\s+", " ", cleaned)


def sanitize_filename_preserve_suffix(name: str, max_len: int = 100) -> str:
    cleaned = sanitize_filename(name)
    if len(cleaned) <= max_len:
        return cleaned
    suffixes = Path(cleaned).suffixes
    ext = "".join(suffixes)
    stem = cleaned[: -len(ext)] if ext and cleaned.endswith(ext) else cleaned
    if not ext:
        return cleaned[:max_len]
    max_stem_len = max_len - len(ext)
    if max_stem_len < 1:
        return ext[-max_len:]
    stem = stem.strip()[:max_stem_len].rstrip() or "file"[:max_stem_len]
    return f"{stem}{ext}"


def build_safe_filename(stem: str, ext: str | None, max_len: int = 100) -> str:
    safe_stem = sanitize_filename(stem) or "file"
    safe_ext = (ext or "").strip()
    if safe_ext and not safe_ext.startswith("."):
        safe_ext = f".{safe_ext}"
    if not safe_ext:
        return safe_stem[:max_len]
    max_stem_len = max_len - len(safe_ext)
    if max_stem_len < 1:
        return safe_ext[-max_len:]
    return f"{safe_stem[:max_stem_len]}{safe_ext}"


def extract_document_url_from_viewer_url(url: str) -> str | None:
    if not url:
        return None
    try:
        parsed = urlparse(url)
        qs = parse_qs(parsed.query)
        candidates = (qs.get("file") or []) + (qs.get("url") or [])
        for raw in candidates:
            decoded = unquote(raw)
            if decoded.startswith(("http://", "https://")):
                return decoded
        for values in qs.values():
            for raw in values:
                decoded = unquote(raw)
                if decoded.startswith(("http://", "https://")):
                    return decoded
    except Exception:
        return None
    return None


def filename_from_content_disposition(header_value: str | None) -> str | None:
    if not header_value:
        return None
    header = header_value.strip()
    match = re.search(r"""filename\*\s*=\s*([^']*)''([^;]+)""", header, flags=re.IGNORECASE)
    if match:
        raw = match.group(2).strip().strip('"')
        try:
            return unquote(raw)
        except Exception:
            return raw
    match = re.search(r"""filename\s*=\s*\"?([^\";]+)\"?""", header, flags=re.IGNORECASE)
    if match:
        return match.group(1).strip()
    return None


def guess_extension_from_content_type(content_type: str | None) -> str | None:
    lowered = (content_type or "").lower()
    if "application/pdf" in lowered:
        return ".pdf"
    if "application/zip" in lowered or "application/x-zip-compressed" in lowered:
        return ".zip"
    return None


def sniff_extension_from_bytes(data: bytes) -> str | None:
    stripped = data.lstrip()
    if stripped.startswith(b"%PDF-"):
        return ".pdf"
    if data.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
        return ".zip"
    return None


def looks_like_html_bytes(data: bytes) -> bool:
    prefix = data.lstrip()[:2048].lower()
    return (
        prefix.startswith(b"<!doctype html")
        or prefix.startswith(b"<html")
        or b"<html" in prefix
        or b"<head" in prefix
        or b"<title" in prefix
    )


def is_allowed_download_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except Exception:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").strip().lower()
    if not host or re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", host) or host == "localhost":
        return False
    return any(
        host == suffix or host.endswith(f".{suffix}") for suffix in ALLOWED_DOWNLOAD_HOST_SUFFIXES
    )


def resolve_http_url(candidate: str | None, base_url: str | None = None) -> str | None:
    if not candidate:
        return None
    raw = candidate.strip()
    if not raw:
        return None
    outer: str | None = None
    if raw.startswith(("http://", "https://")):
        outer = raw
    elif base_url and not raw.lower().startswith(
        ("javascript:", "data:", "blob:", "chrome:", "about:")
    ):
        try:
            resolved = urljoin(base_url, raw)
        except Exception:
            resolved = None
        if resolved and resolved.startswith(("http://", "https://")):
            outer = resolved
    if outer is not None:
        if is_allowed_download_url(outer):
            extracted = extract_document_url_from_viewer_url(outer)
            if extracted:
                return extracted
        return outer
    return None


def is_show_htmlfile_url(url: str | None) -> bool:
    if not url:
        return False
    try:
        parsed = urlparse(url)
    except Exception:
        return "showhtmlfile" in url.lower()
    if "showhtmlfile" in (parsed.path or "").lower():
        return True
    qs = parse_qs(parsed.query)
    proc_id = (qs.get("proc_id") or qs.get("procId") or qs.get("procID") or [""])[0]
    return str(proc_id).lower() == "showhtmlfile"


def extract_url_from_onclick(onclick: str | None, base_url: str | None = None) -> str | None:
    if not onclick:
        return None
    text = str(onclick)
    match = re.search(r"""https?://[^\s'")\\]+""", text, flags=re.IGNORECASE)
    if match:
        return resolve_http_url(match.group(0), base_url=base_url)
    match = re.search(r"""['"](/[^'"]+)['"]""", text)
    if match:
        return resolve_http_url(match.group(1), base_url=base_url)
    match = re.search(
        r"""['"]([^'"]*(?:procsearch\.sch|ShowHTMLFile)[^'"]*)['"]""",
        text,
        flags=re.IGNORECASE,
    )
    if match:
        return resolve_http_url(match.group(1), base_url=base_url)
    return None


def save_show_htmlfile_as_file(
    page,
    doc_name: str,
    prefer_pdf: bool = True,
    document_context: dict[str, object] | None = None,
) -> dict[str, object] | None:
    try:
        url = str(page.url or "")
    except Exception:
        url = ""
    if not is_show_htmlfile_url(url) or not is_allowed_download_url(url):
        return None
    if prefer_pdf:
        cdp = None
        try:
            cdp = page.context.new_cdp_session(page)
            try:
                cdp.send("Page.enable")
            except Exception:
                pass
            result = cdp.send(
                "Page.printToPDF",
                {"printBackground": True, "preferCSSPageSize": True},
            )
            data_b64 = (result or {}).get("data")
            if data_b64:
                return _apply_document_context(
                    {
                        "file_name": build_safe_filename(doc_name, ".pdf"),
                        "file_bytes": base64.b64decode(data_b64),
                        "source_label": doc_name,
                        "source_status_text": "",
                        "source_page_text": "",
                    },
                    document_context,
                )
        except Exception:
            pass
        finally:
            if cdp is not None:
                detach_fn = getattr(cdp, "detach", None)
                if callable(detach_fn):
                    try:
                        detach_fn()
                    except Exception:
                        pass
    try:
        html = page.content()
    except Exception:
        return None
    document = {
        "file_name": build_safe_filename(doc_name, ".html"),
        "file_bytes": html.encode("utf-8"),
        "source_label": doc_name,
        "source_status_text": "",
        "source_page_text": "",
    }
    return _apply_document_context(document, document_context)


def _sleep(seconds: float) -> None:
    time.sleep(seconds)
