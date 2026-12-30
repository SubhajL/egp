"""Executable behavioral RED and unit/contract tests for PR-C2 event-first download acquisition."""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

import pytest

from egp_document_classifier.artifact_validation import ArtifactValidationError
from egp_worker import browser_downloads as downloads
from tests.support.artifact_fixtures import valid_pdf, valid_zip

_VALID_ZIP_BYTES = valid_zip(b"pricing-schedule-v1", name="pricing.txt")
_VALID_ZIP_ALT_BYTES = valid_zip(
    b"pricing-schedule-v2-different", name="pricing_v2.txt"
)
_VALID_PDF_BYTES = valid_pdf("egp-c2-contract-doc")
_VALID_PDF_ALT_BYTES = valid_pdf("egp-c2-contract-doc-alt")


class _EventFakeDownload:
    """Minimal Playwright-like Download fake with failure(), path(), save_as(), cancel()."""

    def __init__(
        self,
        *,
        suggested_filename: str,
        payload: bytes = _VALID_ZIP_BYTES,
        url: str = "https://process5.gprocurement.go.th/download/pricing.zip",
        page: object | None = None,
        failure_error: str | None = None,
        failure_exc: Exception | None = None,
        path_file: Path | None = None,
        path_exc: Exception | None = None,
        save_as_exc: Exception | None = None,
    ) -> None:
        self.suggested_filename = suggested_filename
        self.url = url
        self.page = page
        self._payload = payload
        self._failure_error = failure_error
        self._failure_exc = failure_exc
        self._path_file = path_file
        self._path_exc = path_exc
        self._save_as_exc = save_as_exc
        self.path_calls = 0
        self.save_as_calls = 0
        self.cancel_calls = 0
        self.delete_calls = 0

    def failure(self) -> str | None:
        if self._failure_exc is not None:
            raise self._failure_exc
        return self._failure_error

    def path(self) -> str | None:
        self.path_calls += 1
        if self._path_exc is not None:
            raise self._path_exc
        return str(self._path_file) if self._path_file is not None else None

    def save_as(self, target_path: str) -> None:
        self.save_as_calls += 1
        if self._save_as_exc is not None:
            raise self._save_as_exc
        Path(target_path).write_bytes(self._payload)

    def cancel(self) -> None:
        self.cancel_calls += 1

    def delete(self) -> None:
        self.delete_calls += 1


class _EventFakeContext:
    def __init__(self, pages: list[object]) -> None:
        self.pages = pages
        self._listeners: dict[str, list[object]] = {}

    def on(self, event: str, handler) -> None:
        self._listeners.setdefault(event, []).append(handler)

    def remove_listener(self, event: str, handler) -> None:
        handlers = self._listeners.get(event, [])
        if handler in handlers:
            handlers.remove(handler)

    def emit(self, event: str, payload) -> None:
        for handler in list(self._listeners.get(event, [])):
            handler(payload)

    def listener_count(self, event: str) -> int:
        return len(self._listeners.get(event, []))


class _EventFakePage:
    def __init__(
        self,
        *,
        url: str = "https://process5.gprocurement.go.th/egp2procmainWeb/detail",
        context: _EventFakeContext | None = None,
        opener_page: object | None = None,
    ) -> None:
        self.url = url
        self._opener = opener_page
        self.context = context if context is not None else _EventFakeContext([self])
        if self not in self.context.pages:
            self.context.pages.append(self)
        self._listeners: dict[str, list[object]] = {}
        self.closed = False
        self._tables: list[object] = []
        self._modal = None

    def opener(self):
        return self._opener

    def on(self, event: str, handler) -> None:
        self._listeners.setdefault(event, []).append(handler)

    def remove_listener(self, event: str, handler) -> None:
        handlers = self._listeners.get(event, [])
        if handler in handlers:
            handlers.remove(handler)

    def emit(self, event: str, payload) -> None:
        for handler in list(self._listeners.get(event, [])):
            handler(payload)

    def listener_count(self, event: str) -> int:
        return len(self._listeners.get(event, []))

    def query_selector_all(self, selector: str):
        if ".modal" in selector:
            return [self._modal] if self._modal is not None else []
        if selector == "table":
            return self._tables
        return []

    def evaluate(self, script: str, arg=None):
        if arg is not None and hasattr(arg, "click"):
            arg.click()
        return None

    def close(self) -> None:
        self.closed = True
        if self in self.context.pages:
            self.context.pages.remove(self)


class _EventFakeClickable:
    def __init__(self, metadata: dict[str, object], on_click) -> None:
        self._metadata = metadata
        self._on_click = on_click
        self.click_calls = 0

    def click(self, timeout=None) -> None:
        self.click_calls += 1
        self._on_click()

    def evaluate(self, _script: str):
        return dict(self._metadata)


def test_behavioral_red_modal_marked_anchor_captures_native_zip_on_first_click(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """R1/R2 RED: data-toggle=modal anchor emitting native ZIP before click returns."""
    zip_path = tmp_path / "pricing.zip"
    zip_path.write_bytes(_VALID_ZIP_BYTES)
    page = _EventFakePage()
    dl = _EventFakeDownload(
        suggested_filename="pricing.zip",
        payload=_VALID_ZIP_BYTES,
        page=page,
        path_file=zip_path,
    )
    clickable = _EventFakeClickable(
        {
            "href": "#",
            "onclick": None,
            "tag": "a",
            "dataToggle": "modal",
            "className": "btn btn-light btn-icon",
            "textContent": "description",
        },
        on_click=lambda: page.emit("download", dl),
    )

    monkeypatch.setattr(downloads, "dismiss_modal", lambda _p: None)
    monkeypatch.setattr(downloads, "clear_site_error_toast", lambda _p: False)
    monkeypatch.setattr(downloads, "_click_back_or_exit", lambda _p: None)
    monkeypatch.setattr(downloads, "_sleep", lambda _s: None)

    result = downloads._handle_direct_or_page_download(
        page, clickable, "ประกาศราคากลาง"
    )

    assert clickable.click_calls == 1
    assert result is not None and len(result) == 1
    assert result[0]["file_bytes"] == _VALID_ZIP_BYTES
    assert page.listener_count("download") == 0


def test_behavioral_red_native_download_failure_checked_before_path_read(
    tmp_path: Path,
) -> None:
    """R9 RED: download.failure() returning an error must fail without reading path()."""
    zip_path = tmp_path / "should-not-read.zip"
    zip_path.write_bytes(_VALID_ZIP_BYTES)
    dl = _EventFakeDownload(
        suggested_filename="pricing.zip",
        payload=_VALID_ZIP_BYTES,
        failure_error="net::ERR_CONNECTION_RESET",
        path_file=zip_path,
    )

    with pytest.raises(ArtifactValidationError) as exc_info:
        downloads._download_to_document(dl, source_label="ประกาศราคากลาง")

    assert exc_info.value.reason == "download_failed"
    assert dl.path_calls == 0
    assert dl.save_as_calls == 0


def test_behavioral_red_expired_path_exception_recovers_via_save_as() -> None:
    """R9 RED: download.path() raising RuntimeError must recover via save_as()."""
    dl = _EventFakeDownload(
        suggested_filename="pricing.zip",
        payload=_VALID_ZIP_BYTES,
        path_exc=RuntimeError("Download artifact expired"),
    )

    doc = downloads._download_to_document(dl, source_label="ประกาศราคากลาง")

    assert doc["file_bytes"] == _VALID_ZIP_BYTES
    assert dl.save_as_calls == 1


def test_behavioral_red_disallowed_response_redirect_never_reads_body() -> None:
    """R12 RED: response redirected through disallowed host must reject before body()."""
    body_reads = 0

    class _FakeReq:
        def __init__(self, url: str, redirected_from=None) -> None:
            self.url = url
            self.redirected_from = redirected_from

    class _DisallowedRedirectResponse:
        status = 200
        ok = True
        url = "https://process5.gprocurement.go.th/final.pdf"
        headers = {"content-type": "application/pdf"}
        request = _FakeReq(
            "https://process5.gprocurement.go.th/final.pdf",
            redirected_from=_FakeReq(
                "https://evil.example.test/bounce.pdf",
                redirected_from=_FakeReq(
                    "https://process5.gprocurement.go.th/start.pdf"
                ),
            ),
        )

        def body(self) -> bytes:
            nonlocal body_reads
            body_reads += 1
            return _VALID_PDF_BYTES

    doc = downloads._document_from_response(
        _DisallowedRedirectResponse(), "เอกสารประกวดราคา"
    )

    assert doc is None
    assert body_reads == 0


def test_behavioral_red_unrelated_tab_opened_during_click_is_never_closed_or_consumed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B1/R8/R11 RED: unrelated pre-existing tab opening a new tab must stay open and unbound."""
    primary_page = _EventFakePage(url="https://process5.gprocurement.go.th/detail/1")
    unrelated_existing = _EventFakePage(
        url="https://process5.gprocurement.go.th/other-tab",
        context=primary_page.context,
    )
    unrelated_child = _EventFakePage(
        url="https://process5.gprocurement.go.th/unrelated-doc.pdf",
        context=primary_page.context,
        opener_page=unrelated_existing,
    )
    # Remove unrelated_child before click; simulate unrelated_existing opening it during click
    primary_page.context.pages.remove(unrelated_child)

    def _on_click() -> None:
        primary_page.context.pages.append(unrelated_child)
        primary_page.context.emit("page", unrelated_child)

    clickable = _EventFakeClickable(
        {
            "href": None,
            "onclick": None,
            "tag": "a",
            "dataToggle": "modal",
            "className": "btn",
            "textContent": "description",
        },
        on_click=_on_click,
    )

    monkeypatch.setattr(downloads, "dismiss_modal", lambda _p: None)
    monkeypatch.setattr(downloads, "clear_site_error_toast", lambda _p: False)
    monkeypatch.setattr(downloads, "_click_back_or_exit", lambda _p: None)
    monkeypatch.setattr(downloads, "_sleep", lambda _s: None)
    monkeypatch.setattr(
        downloads,
        "_save_from_new_tab",
        lambda *_a, **_kw: [
            {
                "file_name": "wrong.pdf",
                "file_bytes": _VALID_PDF_BYTES,
                "source_label": "ประกาศราคากลาง",
            }
        ],
    )

    result = downloads._handle_direct_or_page_download(
        primary_page, clickable, "ประกาศราคากลาง"
    )

    assert not result
    assert unrelated_existing.closed is False
    assert unrelated_child.closed is False


def test_behavioral_red_sanitized_logs_omit_session_urls_and_raw_exceptions(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """R13 RED: acquisition logs and stdout progress must never echo session URLs or raw exceptions."""
    secret_url = (
        "https://process5.gprocurement.go.th/detail;jsessionid=SECRET_JSESS"
        "?token=TOPSECRET_QUERY_999&projectId=123"
    )
    page = _EventFakePage(url=secret_url)

    monkeypatch.setattr(downloads, "dismiss_modal", lambda _p: None)
    monkeypatch.setattr(
        downloads, "_ensure_project_detail_page", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        downloads,
        "_download_one_document",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            RuntimeError("RAW_EXCEPTION_SECRET_XYZ from https://host/?token=LEAKED")
        ),
    )
    monkeypatch.setattr(
        downloads,
        "_collect_detail_page_link_documents",
        lambda *_a, **_kw: [],
    )
    caplog.set_level(logging.INFO, logger="egp_worker.browser_downloads")

    result = downloads.collect_downloaded_documents(page)
    captured_out = capsys.readouterr()

    assert result.status == "failed"
    leaked_tokens = (
        "SECRET_JSESS",
        "TOPSECRET_QUERY_999",
        "RAW_EXCEPTION_SECRET_XYZ",
        "LEAKED",
    )
    for token in leaked_tokens:
        assert token not in captured_out.out
        assert token not in captured_out.err
        for record in caplog.records:
            assert token not in record.getMessage()
            assert token not in str(record.__dict__)


def _make_captured_artifact(
    payload: bytes,
    *,
    file_name: str,
    source_label: str = "ประกาศราคากลาง",
):
    from egp_crawler_core.document_collection import CapturedArtifact
    from egp_document_classifier.artifact_validation import validate_artifact

    validated = validate_artifact(payload, file_name=file_name)
    return CapturedArtifact(
        file_name=file_name,
        file_bytes=payload,
        source_label=source_label,
        source_status_text="",
        source_page_text="",
        project_state=None,
        sha256=validated.sha256,
        size_bytes=validated.size_bytes,
        verified_format=validated.format,
    )


def test_resolution_conflict_table_all_rows_and_permutation_invariance() -> None:
    """T1 + B-T23: verify all 5 conflict-table rows and order independence."""
    import itertools

    from egp_crawler_core.download_observation import (
        AttemptIdentity,
        ChannelObservation,
        resolve_attempt_observations,
    )

    attempt = AttemptIdentity(
        obligation_key="target:1",
        target_key="ประกาศราคากลาง",
        attempt_id="target:1:a1",
        attempt_number=1,
    )
    zip_art_native = _make_captured_artifact(_VALID_ZIP_BYTES, file_name="pricing.zip")
    zip_art_response = _make_captured_artifact(
        _VALID_ZIP_BYTES, file_name="download.zip"
    )
    pdf_art = _make_captured_artifact(_VALID_PDF_BYTES, file_name="other.pdf")
    pdf_alt_art = _make_captured_artifact(_VALID_PDF_ALT_BYTES, file_name="other2.pdf")

    # Row 1: Two attributable valid channels, same digest -> 1 binding, both channels kept
    obs_native = ChannelObservation(
        obligation_key=attempt.obligation_key,
        attempt_id=attempt.attempt_id,
        channel="native_download",
        attribution="attributable",
        valid=True,
        sha256=zip_art_native.sha256,
        size_bytes=zip_art_native.size_bytes,
        file_name=zip_art_native.file_name,
        artifact=zip_art_native,
    )
    obs_resp = ChannelObservation(
        obligation_key=attempt.obligation_key,
        attempt_id=attempt.attempt_id,
        channel="response",
        attribution="attributable",
        valid=True,
        sha256=zip_art_response.sha256,
        size_bytes=zip_art_response.size_bytes,
        file_name=zip_art_response.file_name,
        artifact=zip_art_response,
    )
    res_forward = resolve_attempt_observations(attempt, [obs_native, obs_resp])
    res_reverse = resolve_attempt_observations(attempt, [obs_resp, obs_native])
    assert res_forward == res_reverse
    assert res_forward.status == "valid"
    assert len(res_forward.artifacts) == 1
    assert res_forward.artifacts[0].file_name == "pricing.zip"
    assert {ch.channel for ch in res_forward.evidence.channels} == {
        "native_download",
        "response",
    }

    # Row 2: Valid channel + invalid alternative -> valid settles, invalid retained
    obs_invalid = ChannelObservation(
        obligation_key=attempt.obligation_key,
        attempt_id=attempt.attempt_id,
        channel="response",
        attribution="attributable",
        valid=False,
        failure_reason="html_body",
    )
    res_r2_a = resolve_attempt_observations(attempt, [obs_invalid, obs_native])
    res_r2_b = resolve_attempt_observations(attempt, [obs_native, obs_invalid])
    assert res_r2_a == res_r2_b
    assert res_r2_a.status == "valid"
    assert len(res_r2_a.artifacts) == 1
    assert any(ch.failure_reason == "html_body" for ch in res_r2_a.evidence.channels)

    # Row 4: Two attributable valid channels, DIFFERENT digests -> ambiguous quarantine
    obs_pdf = ChannelObservation(
        obligation_key=attempt.obligation_key,
        attempt_id=attempt.attempt_id,
        channel="response",
        attribution="attributable",
        valid=True,
        sha256=pdf_art.sha256,
        size_bytes=pdf_art.size_bytes,
        file_name=pdf_art.file_name,
        artifact=pdf_art,
    )
    res_amb_a = resolve_attempt_observations(attempt, [obs_native, obs_pdf])
    res_amb_b = resolve_attempt_observations(attempt, [obs_pdf, obs_native])
    assert res_amb_a == res_amb_b
    assert res_amb_a.status == "failed"
    assert res_amb_a.reason == "ambiguous_channel_conflict"
    assert res_amb_a.artifacts == ()
    assert set(res_amb_a.quarantined_digests) == {
        zip_art_native.sha256.casefold(),
        pdf_art.sha256.casefold(),
    }

    # Row 5: Unattributable background / late cancelled events -> ignored/quarantined
    obs_bg = ChannelObservation(
        obligation_key=attempt.obligation_key,
        attempt_id=attempt.attempt_id,
        channel="native_download",
        attribution="unattributable_background",
        valid=True,
        sha256=pdf_art.sha256,
        size_bytes=pdf_art.size_bytes,
        file_name=pdf_art.file_name,
        artifact=pdf_art,
    )
    obs_late = ChannelObservation(
        obligation_key=attempt.obligation_key,
        attempt_id="target:1:a0",
        channel="native_download",
        attribution="late_cancelled_attempt",
        valid=True,
        sha256=pdf_alt_art.sha256,
        size_bytes=pdf_alt_art.size_bytes,
        file_name=pdf_alt_art.file_name,
        artifact=pdf_alt_art,
    )
    res_unbound = resolve_attempt_observations(attempt, [obs_bg, obs_late])
    assert res_unbound.status == "no_signal"
    assert res_unbound.artifacts == ()
    assert len(res_unbound.evidence.unbound_channels) == 2

    # Row 3 + B-T23: Declared children (Child A valid, Child B corrupt, Child C ambiguous)
    child_a_valid = ChannelObservation(
        obligation_key=attempt.obligation_key,
        attempt_id=attempt.attempt_id,
        channel="native_download",
        attribution="attributable",
        valid=True,
        sha256=zip_art_native.sha256,
        size_bytes=zip_art_native.size_bytes,
        file_name="a.zip",
        child_obligation_key="target:1:child:0",
        artifact=zip_art_native,
    )
    child_b_corrupt = ChannelObservation(
        obligation_key=attempt.obligation_key,
        attempt_id=attempt.attempt_id,
        channel="native_download",
        attribution="attributable",
        valid=False,
        failure_reason="crc_mismatch",
        child_obligation_key="target:1:child:1",
    )
    child_c_pdf1 = ChannelObservation(
        obligation_key=attempt.obligation_key,
        attempt_id=attempt.attempt_id,
        channel="native_download",
        attribution="attributable",
        valid=True,
        sha256=pdf_art.sha256,
        size_bytes=pdf_art.size_bytes,
        file_name="c.pdf",
        child_obligation_key="target:1:child:2",
        artifact=pdf_art,
    )
    child_c_pdf2 = ChannelObservation(
        obligation_key=attempt.obligation_key,
        attempt_id=attempt.attempt_id,
        channel="response",
        attribution="attributable",
        valid=True,
        sha256=pdf_alt_art.sha256,
        size_bytes=pdf_alt_art.size_bytes,
        file_name="c.pdf",
        child_obligation_key="target:1:child:2",
        artifact=pdf_alt_art,
    )
    all_child_obs = [child_a_valid, child_b_corrupt, child_c_pdf1, child_c_pdf2]
    declared = ("target:1:child:0", "target:1:child:1", "target:1:child:2")
    baseline = resolve_attempt_observations(
        attempt, all_child_obs, declared_children=declared
    )
    for perm in itertools.permutations(all_child_obs):
        assert (
            resolve_attempt_observations(attempt, perm, declared_children=declared)
            == baseline
        )
    assert baseline.status == "failed"
    assert [c.status for c in baseline.resolved_children] == [
        "valid",
        "invalid",
        "failed",
    ]
    assert baseline.resolved_children[0].artifact == zip_art_native
    assert baseline.resolved_children[1].reason == "crc_mismatch"
    assert baseline.resolved_children[2].reason == "ambiguous_channel_conflict"
    assert len(baseline.artifacts) == 1

    # Unmapped competing valid candidate alongside valid declared child quarantines conflict
    unmapped_res = resolve_attempt_observations(
        attempt,
        [child_a_valid, obs_pdf],
        declared_children=("target:1:child:0",),
    )
    assert unmapped_res.status == "failed"
    assert unmapped_res.reason == "ambiguous_channel_conflict"
    assert unmapped_res.resolved_children[0].status == "valid"
    assert pdf_art.sha256.casefold() in unmapped_res.quarantined_digests


def test_budget_independent_parent_child_deadline_and_cancellation() -> None:
    """T2: independent parent/child attempt budgets, shared deadline, cooperative cancellation."""
    import threading

    from egp_crawler_core.download_observation import (
        AcquisitionBudget,
        AcquisitionCancelledError,
        AcquisitionDeadlineExceededError,
        AttemptBudgetExhaustedError,
    )

    now = [100.0]
    cancel = threading.Event()
    budget = AcquisitionBudget(
        deadline_monotonic=110.0,
        max_attempts=3,
        cancellation_event=cancel,
        clock=lambda: now[0],
    )

    a1 = budget.start_attempt("target:3:open", target_key="ร่างเอกสารประกวดราคา")
    a2 = budget.start_attempt("target:3:open", target_key="ร่างเอกสารประกวดราคา")
    assert (a1.attempt_number, a2.attempt_number) == (1, 2)
    # Child budget is completely independent of parent attempts
    assert budget.attempts_used("target:3:child:0") == 0
    c1 = budget.start_attempt("target:3:child:0", target_key="ร่างเอกสารประกวดราคา")
    c2 = budget.start_attempt("target:3:child:0", target_key="ร่างเอกสารประกวดราคา")
    c3 = budget.start_attempt("target:3:child:0", target_key="ร่างเอกสารประกวดราคา")
    assert (c1.attempt_number, c2.attempt_number, c3.attempt_number) == (1, 2, 3)
    assert budget.can_start_attempt("target:3:child:0") is False
    with pytest.raises(AttemptBudgetExhaustedError):
        budget.start_attempt("target:3:child:0", target_key="ร่างเอกสารประกวดราคา")
    # Sibling child still has full budget
    assert budget.can_start_attempt("target:3:child:1") is True

    # Shared deadline caps requested timeout and rejects on expiry
    now[0] = 109.5
    assert budget.bounded_timeout_seconds(15.0) == pytest.approx(0.5)
    now[0] = 110.1
    with pytest.raises(AcquisitionDeadlineExceededError):
        budget.start_attempt("target:3:child:1", target_key="ร่างเอกสารประกวดราคา")

    # Cooperative cancellation takes precedence as lease_lost
    now[0] = 101.0
    cancel.set()
    with pytest.raises(AcquisitionCancelledError):
        budget.start_attempt("target:3:child:1", target_key="ร่างเอกสารประกวดราคา")


def test_sanitize_evidence_and_document_collection_deep_immutability() -> None:
    """B-T32: allowlisted evidence rejects disallowed keys and resists nested mutation."""
    from egp_crawler_core.document_collection import (
        DocumentCollectionResult,
        DocumentTargetOutcome,
    )
    from egp_crawler_core.download_observation import (
        sanitize_evidence_text,
        sanitize_url_for_log,
        typed_failure_reason,
    )

    assert (
        sanitize_url_for_log(
            "https://user:pass@process5.gprocurement.go.th/a;jsessionid=SECRET/b?token=123#frag"
        )
        == "https://process5.gprocurement.go.th/a/b"
    )
    assert "SECRET" not in sanitize_evidence_text(
        "bad https://host.example/x?token=SECRET\nline2"
    )
    assert (
        typed_failure_reason(RuntimeError("secret details")) == "document_target_failed"
    )

    zip_art = _make_captured_artifact(_VALID_ZIP_BYTES, file_name="pricing.zip")
    evidence_input = [
        {
            "obligation_key": "target:1",
            "attempt_id": "target:1:a1",
            "attempt_number": 1,
            "target_key": "ประกาศราคากลาง",
            "status": "valid",
            "failure_reason": None,
            "channels": [
                {
                    "obligation_key": "target:1",
                    "attempt_id": "target:1:a1",
                    "channel": "native_download",
                    "attribution": "attributable",
                    "valid": True,
                    "sha256": zip_art.sha256,
                    "size_bytes": zip_art.size_bytes,
                    "file_name": "pricing.zip",
                    "child_obligation_key": None,
                    "failure_reason": None,
                }
            ],
            "unbound_channels": [],
            "quarantined_digests": [],
        }
    ]
    result = DocumentCollectionResult(
        [zip_art],
        target_outcomes=[
            DocumentTargetOutcome(
                obligation_key="target:1",
                target_key="ประกาศราคากลาง",
                status="valid",
                required=True,
                artifact_index=0,
            )
        ],
        acquisition_evidence=evidence_input,
    )
    # Mutating original input or returned nested dicts cannot mutate result
    evidence_input[0]["channels"][0]["channel"] = "mutated"  # type: ignore[index]
    first_read = result.acquisition_evidence
    first_read[0]["channels"][0]["channel"] = "mutated_again"  # type: ignore[index]
    assert result.acquisition_evidence[0]["channels"][0]["channel"] == "native_download"  # type: ignore[index]
    assert result.acquisition_evidence[0]["unbound_channels"] == []

    # Disallowed URL/secret fields are rejected at construction
    with pytest.raises(ValueError, match="disallowed_acquisition_evidence_field"):
        DocumentCollectionResult(
            [zip_art],
            acquisition_evidence=[
                {"obligation_key": "target:1", "raw_url": "https://secret"}
            ],
        )


def test_native_download_six_extraction_cases_and_safe_temp_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B15 / T3-T6: all 6 native download extraction paths + safe temp dir cleanup."""
    from egp_crawler_core.download_observation import DownloadAcquisitionError

    # (a) path() succeeds
    ok_file = tmp_path / "ok.zip"
    ok_file.write_bytes(_VALID_ZIP_BYTES)
    dl_ok = _EventFakeDownload(suggested_filename="pricing.zip", path_file=ok_file)
    doc_ok = downloads._download_to_document(dl_ok, source_label="ประกาศราคากลาง")
    assert doc_ok["file_bytes"] == _VALID_ZIP_BYTES
    assert dl_ok.path_calls == 1
    assert dl_ok.save_as_calls == 0

    # (b) path() raises -> recovers via save_as() into fixed artifact.bin and cleans up temp dir
    saved_paths: list[Path] = []

    class _RecordingSaveAsDownload(_EventFakeDownload):
        def save_as(self, dest: str) -> None:
            saved_paths.append(Path(dest))
            super().save_as(dest)

    dl_recover = _RecordingSaveAsDownload(
        suggested_filename="../../evil.zip",
        payload=_VALID_ZIP_BYTES,
        path_exc=RuntimeError("artifact expired"),
    )
    doc_rec = downloads._download_to_document(dl_recover, source_label="ประกาศราคากลาง")
    assert doc_rec["file_bytes"] == _VALID_ZIP_BYTES
    assert len(saved_paths) == 1
    assert saved_paths[0].name == "artifact.bin"
    assert not saved_paths[0].exists()
    assert not saved_paths[0].parent.exists()

    # (c) path() raises AND save_as() raises -> DownloadAcquisitionError("save_as_failed")
    dl_both_fail = _EventFakeDownload(
        suggested_filename="pricing.zip",
        path_exc=RuntimeError("expired"),
        save_as_exc=OSError("disk full"),
    )
    with pytest.raises(DownloadAcquisitionError) as exc_both:
        downloads._download_to_document(dl_both_fail, source_label="ประกาศราคากลาง")
    assert exc_both.value.reason == "save_as_failed"

    # (d) failure() returns non-empty error -> download_failed with 0 path() / save_as() reads
    dl_fail_str = _EventFakeDownload(
        suggested_filename="pricing.zip",
        failure_error="net::ERR_ABORTED",
        path_file=ok_file,
    )
    with pytest.raises(DownloadAcquisitionError) as exc_fail_str:
        downloads._download_to_document(dl_fail_str, source_label="ประกาศราคากลาง")
    assert exc_fail_str.value.reason == "download_failed"
    assert dl_fail_str.path_calls == 0
    assert dl_fail_str.save_as_calls == 0

    # (e) failure() raises -> download_failed with 0 path() / save_as() reads
    dl_fail_exc = _EventFakeDownload(
        suggested_filename="pricing.zip",
        failure_exc=RuntimeError("browser crashed"),
        path_file=ok_file,
    )
    with pytest.raises(DownloadAcquisitionError) as exc_fail_exc:
        downloads._download_to_document(dl_fail_exc, source_label="ประกาศราคากลาง")
    assert exc_fail_exc.value.reason == "download_failed"
    assert dl_fail_exc.path_calls == 0
    assert dl_fail_exc.save_as_calls == 0

    # (f) oversized path() fails immediately with input_too_large WITHOUT re-reading via save_as()
    oversized = tmp_path / "oversized.zip"
    oversized.write_bytes(b"A" * 128)
    small_policy = downloads.ArtifactValidationPolicy(max_input_bytes=64)
    monkeypatch.setattr(downloads, "DEFAULT_POLICY", small_policy)
    dl_big = _EventFakeDownload(
        suggested_filename="big.zip",
        payload=b"A" * 128,
        path_file=oversized,
    )
    with pytest.raises(ArtifactValidationError) as exc_big:
        downloads._download_to_document(dl_big, source_label="ประกาศราคากลาง")
    assert exc_big.value.reason == "input_too_large"
    assert dl_big.path_calls == 1
    assert dl_big.save_as_calls == 0


def test_validation_triggered_retry_empty_then_valid_and_attempts_exhausted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R10 / T3-T6: empty->valid retry succeeds on attempt 2; persistent invalid hits attempts_exhausted."""
    monkeypatch.setattr(downloads, "dismiss_modal", lambda _p: None)
    monkeypatch.setattr(downloads, "clear_site_error_toast", lambda _p: False)
    monkeypatch.setattr(downloads, "_click_back_or_exit", lambda _p: None)
    monkeypatch.setattr(downloads, "_sleep", lambda _s: None)

    page = _EventFakePage()
    attempt_payloads = [b"", _VALID_ZIP_BYTES]

    def _on_click() -> None:
        payload = attempt_payloads.pop(0)
        page.emit(
            "download",
            _EventFakeDownload(suggested_filename="pricing.zip", payload=payload),
        )

    btn = _EventFakeClickable(
        metadata={"tag": "a", "dataToggle": "modal", "textContent": "download"},
        on_click=_on_click,
    )
    res = downloads._handle_direct_or_page_download(page, btn, "ประกาศราคากลาง")
    assert btn.click_calls == 2
    assert res is not None and len(res) == 1
    assert res[0]["file_bytes"] == _VALID_ZIP_BYTES
    assert page.listener_count("download") == 0

    # Persistent corrupt payload exhausts bounded attempt budget
    page2 = _EventFakePage()

    def _always_corrupt() -> None:
        page2.emit(
            "download",
            _EventFakeDownload(suggested_filename="bad.zip", payload=b"not-a-zip"),
        )

    btn2 = _EventFakeClickable(metadata={"tag": "a"}, on_click=_always_corrupt)
    res2 = downloads._handle_direct_or_page_download(page2, btn2, "ประกาศราคากลาง")
    assert btn2.click_calls == downloads.MAX_ACQUISITION_ATTEMPTS
    assert res2 == []
    assert getattr(res2, "outcome_status", None) == "invalid"
    assert getattr(res2, "outcome_reason", None) == "attempts_exhausted"


def test_production_dispatcher_rate_limiter_budget_and_circuit_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B8 / B19 / B-T26 / B-T27: unified dispatcher uses bounded rate limiter, non-retryable CircuitOpenError, and cancellation."""
    from egp_crawler_core.download_observation import AcquisitionBudget
    from egp_crawler_core.rate_limiter import CircuitOpenError

    monkeypatch.setattr(downloads, "_sleep", lambda _s: None)

    class _SpyLimiter:
        def __init__(self, *, mode: str = "ok") -> None:
            self.mode = mode
            self.acquire_calls: list[float | None] = []
            self.outcomes: list[str] = []

        def acquire(self, *, max_wait_seconds: float | None = None) -> float:
            self.acquire_calls.append(max_wait_seconds)
            if self.mode == "timeout":
                raise TimeoutError("rate limit wait exceeded budget")
            if self.mode == "circuit":
                raise CircuitOpenError(reset_in_seconds=60.0)
            return 0.01

        def record_outcome(self, outcome: str) -> None:
            self.outcomes.append(outcome)

    # 1. Normal path acquires bounded wait and records success
    limiter_ok = _SpyLimiter(mode="ok")
    monkeypatch.setattr(downloads, "get_default_rate_limiter", lambda: limiter_ok)
    page = _EventFakePage()
    btn = _EventFakeClickable(
        metadata={"tag": "a"},
        on_click=lambda: page.emit(
            "download",
            _EventFakeDownload(suggested_filename="ok.pdf", payload=_VALID_PDF_BYTES),
        ),
    )
    with downloads._AcquisitionSession(
        page,
        budget=AcquisitionBudget(deadline_monotonic=time.monotonic() + 10.0),
    ) as session:
        obs, status, reason = downloads._execute_obligation_with_retries(
            session,
            obligation_key="target:0",
            target_key="ประกาศเชิญชวน",
            doc_name="ประกาศเชิญชวน",
            click_context="top_level_document_row",
            source_doc_label="ประกาศเชิญชวน",
            resolve_control=lambda: btn,
            document_context={},
            observe_timeout_s=0.5,
            allow_modal_discovery=True,
            visited_modal_signatures=set(),
        )
    assert status == "valid" and reason is None and obs is not None
    assert len(limiter_ok.acquire_calls) == 1
    assert (
        limiter_ok.acquire_calls[0] is not None
        and 0.0 < limiter_ok.acquire_calls[0] <= 10.0
    )
    assert limiter_ok.outcomes == ["success"]

    # 2. TimeoutError during rate-limiter wait dispatches 0 clicks
    limiter_to = _SpyLimiter(mode="timeout")
    monkeypatch.setattr(downloads, "get_default_rate_limiter", lambda: limiter_to)
    btn_to = _EventFakeClickable(metadata={"tag": "a"}, on_click=lambda: None)
    with downloads._AcquisitionSession(
        page,
        budget=AcquisitionBudget(deadline_monotonic=time.monotonic() + 2.0),
    ) as session:
        _, status_to, reason_to = downloads._execute_obligation_with_retries(
            session,
            obligation_key="target:1",
            target_key="ประกาศเชิญชวน",
            doc_name="ประกาศเชิญชวน",
            click_context="top_level_document_row",
            source_doc_label="ประกาศเชิญชวน",
            resolve_control=lambda: btn_to,
            document_context={},
            observe_timeout_s=0.5,
            allow_modal_discovery=True,
            visited_modal_signatures=set(),
        )
    assert btn_to.click_calls == 0
    assert (status_to, reason_to) == ("timeout", "timeout")

    # 3. CircuitOpenError is non-retryable and dispatches 0 clicks
    limiter_cb = _SpyLimiter(mode="circuit")
    monkeypatch.setattr(downloads, "get_default_rate_limiter", lambda: limiter_cb)
    btn_cb = _EventFakeClickable(metadata={"tag": "a"}, on_click=lambda: None)
    with downloads._AcquisitionSession(
        page,
        budget=AcquisitionBudget(
            deadline_monotonic=time.monotonic() + 10.0, max_attempts=3
        ),
    ) as session:
        _, status_cb, reason_cb = downloads._execute_obligation_with_retries(
            session,
            obligation_key="target:2",
            target_key="ประกาศเชิญชวน",
            doc_name="ประกาศเชิญชวน",
            click_context="top_level_document_row",
            source_doc_label="ประกาศเชิญชวน",
            resolve_control=lambda: btn_cb,
            document_context={},
            observe_timeout_s=0.5,
            allow_modal_discovery=True,
            visited_modal_signatures=set(),
        )
    assert btn_cb.click_calls == 0
    assert len(limiter_cb.acquire_calls) == 1
    assert (status_cb, reason_cb) == ("failed", "circuit_open")

    # 4. Cooperative cancellation prevents dispatch and reports lease_lost
    cancel_evt = threading.Event()
    cancel_evt.set()
    monkeypatch.setattr(
        downloads, "get_default_rate_limiter", lambda: _SpyLimiter(mode="ok")
    )
    btn_cancel = _EventFakeClickable(metadata={"tag": "a"}, on_click=lambda: None)
    with downloads._AcquisitionSession(
        page,
        budget=AcquisitionBudget(
            deadline_monotonic=time.monotonic() + 10.0,
            cancellation_event=cancel_evt,
        ),
    ) as session:
        _, status_c, reason_c = downloads._execute_obligation_with_retries(
            session,
            obligation_key="target:3",
            target_key="ประกาศเชิญชวน",
            doc_name="ประกาศเชิญชวน",
            click_context="top_level_document_row",
            source_doc_label="ประกาศเชิญชวน",
            resolve_control=lambda: btn_cancel,
            document_context={},
            observe_timeout_s=0.5,
            allow_modal_discovery=True,
            visited_modal_signatures=set(),
        )
    assert btn_cancel.click_calls == 0
    assert (status_c, reason_c) == ("timeout", "lease_lost")


def test_quiescence_unproven_blocks_overlapping_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B3 / B-T21: unproven in-flight quiescence after failed attempt 1 blocks attempt 2."""
    from egp_crawler_core.download_observation import AcquisitionBudget

    monkeypatch.setattr(downloads, "_sleep", lambda _s: None)
    monkeypatch.setattr(downloads, "QUIESCENCE_POLL_TIMEOUT_S", 0.02)
    page = _EventFakePage()

    class _HangingRequest:
        url = "https://process5.gprocurement.go.th/download/file.zip"
        resource_type = "document"
        redirected_from = None

    def _emit_empty_plus_hanging_request() -> None:
        # Emit an unsettled in-flight request AND a retryable empty download
        page.emit("request", _HangingRequest())
        page.emit(
            "download", _EventFakeDownload(suggested_filename="bad.zip", payload=b"")
        )

    btn = _EventFakeClickable(
        metadata={"tag": "a"}, on_click=_emit_empty_plus_hanging_request
    )
    with downloads._AcquisitionSession(
        page,
        budget=AcquisitionBudget(
            deadline_monotonic=time.monotonic() + 10.0, max_attempts=3
        ),
    ) as session:
        _, status, reason = downloads._execute_obligation_with_retries(
            session,
            obligation_key="target:quiesce",
            target_key="ประกาศราคากลาง",
            doc_name="ประกาศราคากลาง",
            click_context="top_level_document_row",
            source_doc_label="ประกาศราคากลาง",
            resolve_control=lambda: btn,
            document_context={},
            observe_timeout_s=0.2,
            allow_modal_discovery=False,
            visited_modal_signatures=set(),
        )

    assert btn.click_calls == 1
    assert status == "failed"
    assert reason == "quiescence_unproven"


def test_cleanup_stack_lifo_baseline_listeners_and_cdp_detach() -> None:
    """B16 / B-T28: LIFO cleanup survives errors, preserves baseline listeners, and detaches CDP."""
    order: list[str] = []
    stack = downloads._CleanupStack()
    stack.push(lambda: order.append("first"))
    stack.push(lambda: (_ for _ in ()).throw(RuntimeError("cleanup boom")))
    stack.push(lambda: order.append("third"))
    stack.close_all()
    assert order == ["third", "first"]

    # Baseline page listeners survive session exit
    from egp_crawler_core.download_observation import AcquisitionBudget

    page = _EventFakePage()
    baseline_handler = lambda _ev: None  # noqa: E731
    page.on("download", baseline_handler)
    with downloads._AcquisitionSession(
        page, budget=AcquisitionBudget(deadline_monotonic=time.monotonic() + 10.0)
    ):
        assert page.listener_count("download") >= 2
    assert page.listener_count("download") == 1

    # ShowHTMLFile detaches CDP session even when printToPDF raises
    detached = {"called": False}

    class _FakeCDP:
        def send(self, method: str, _params=None):
            if method == "Page.printToPDF":
                raise RuntimeError("print failed")
            return {}

        def detach(self) -> None:
            detached["called"] = True

    class _ShowHtmlPage:
        url = "https://process5.gprocurement.go.th/egp2procmainWeb/procsearch.sch?proc_id=ShowHTMLFile"

        def __init__(self) -> None:
            self.context = type(
                "Ctx", (), {"new_cdp_session": lambda _s, _p: _FakeCDP()}
            )()

        def content(self) -> str:
            return "<html><body>ok</body></html>"

    doc = downloads.save_show_htmlfile_as_file(
        _ShowHtmlPage(), "ประกาศเชิญชวน", prefer_pdf=True
    )
    assert detached["called"] is True
    assert doc is not None and doc["file_name"].endswith(".html")


def test_redirect_hop_by_hop_and_url_policy_guards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B9 / B10 / B-T29 / B-T30: manual redirect chain, browser fetch manual redirect, blob/ShowHTMLFile/viewer URL guards."""
    # 1. _save_via_request rejects allowed -> evil -> allowed redirect before reading body
    body_reads = 0

    class _HopResp:
        def __init__(
            self, status: int, headers: dict[str, str], body_bytes: bytes = b""
        ) -> None:
            self.status = status
            self.ok = 200 <= status < 300
            self.headers = headers
            self._body = body_bytes

        def body(self) -> bytes:
            nonlocal body_reads
            body_reads += 1
            return self._body

    class _ReqPage:
        url = "https://process5.gprocurement.go.th/detail"

    hop_calls: list[tuple[str, int | None]] = []

    def _fake_get(
        _p, url: str, *, timeout: int = 0, max_redirects: int | None = None, budget=None
    ):
        hop_calls.append((url, max_redirects))
        if "hop1" in url:
            return _HopResp(302, {"Location": "https://evil.example.test/bounce"})
        return _HopResp(200, {"content-type": "application/pdf"}, _VALID_PDF_BYTES)

    monkeypatch.setattr(downloads, "_rate_limited_request_get", _fake_get)
    monkeypatch.setattr(
        downloads,
        "_infer_document_url_from_page",
        lambda _p, exclude_urls=frozenset(): (
            "https://process5.gprocurement.go.th/hop1.pdf"
        ),
    )
    assert downloads._save_via_request(_ReqPage(), "doc") is None
    assert hop_calls == [("https://process5.gprocurement.go.th/hop1.pdf", 0)]
    assert body_reads == 0

    # 2. _document_from_browser_fetch fails closed on opaqueredirect
    class _RedirectFetchPage:
        def evaluate(self, _script: str, _arg):
            return {
                "ok": True,
                "status": 302,
                "type": "opaqueredirect",
                "redirected": True,
            }

    assert (
        downloads._document_from_browser_fetch(
            _RedirectFetchPage(),
            "https://process5.gprocurement.go.th/file.pdf",
            "doc.pdf",
        )
        is None
    )

    # 3. Disallowed blob origin rejected before evaluate()
    class _EvilBlobPage:
        url = "blob:https://evil.example.test/1111"

        def evaluate(self, _script: str):
            raise AssertionError("must not evaluate disallowed blob origin")

    assert downloads._save_blob_url_from_page(_EvilBlobPage(), "doc.pdf") is None

    # 4. Disallowed ShowHTMLFile host rejected
    class _EvilShowHtmlPage:
        url = "https://evil.example.test/ShowHTMLFile?id=1"

    assert downloads.save_show_htmlfile_as_file(_EvilShowHtmlPage(), "doc") is None

    # 5. Disallowed outer viewer embedding allowed inner file URL is rejected
    monkeypatch.undo()

    class _EvilOuterViewer:
        url = "https://evil.example.test/viewer?file=https%3A%2F%2Fprocess5.gprocurement.go.th%2Fdoc.pdf"

        def evaluate(self, _script: str):
            return None

    assert downloads._infer_document_url_from_page(_EvilOuterViewer()) is None

    # 6. Pre-existing inline link in pre_click_urls is not treated as post-click inline view
    class _PreExistingViewer:
        url = "https://process5.gprocurement.go.th/detail"

        def evaluate(self, script: str):
            if "embed[src]" in script and "a[href]" not in script:
                return "https://process5.gprocurement.go.th/existing.pdf"
            return []

    assert (
        downloads._page_has_inline_document_view(
            _PreExistingViewer(),
            url_before_click="https://process5.gprocurement.go.th/detail",
            pre_click_urls=frozenset(
                {"https://process5.gprocurement.go.th/existing.pdf"}
            ),
        )
        is False
    )


def test_frozen_child_inventory_dom_replacement_full_modal_signature_and_depth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B12 / B-T24 / B-T25: frozen child keys, DOM replacement re-resolution, full modal signature, depth cap."""
    monkeypatch.setattr(downloads, "_sleep", lambda _s: None)
    monkeypatch.setattr(downloads, "_click_back_or_exit", lambda _p: None)
    monkeypatch.setattr(downloads, "_find_modal_with_downloads", lambda _p: None)

    class _Cell:
        def __init__(self, text_val: str, btn=None) -> None:
            self._text = text_val
            self._btn = btn

        def inner_text(self) -> str:
            return self._text

        def query_selector(self, _sel: str):
            return self._btn

    class _Row:
        def __init__(self, label: str, btn=None) -> None:
            self._cells = [_Cell(label), _Cell("download", btn)]

        def query_selector_all(self, _sel: str):
            return self._cells

        def query_selector(self, _sel: str):
            return None

    page = _EventFakePage()
    stale_btn_2 = _EventFakeClickable(metadata={"tag": "a"}, on_click=lambda: None)
    fresh_btn_2 = _EventFakeClickable(
        metadata={"tag": "a"},
        on_click=lambda: page.emit(
            "download",
            _EventFakeDownload(suggested_filename="row2.pdf", payload=_VALID_PDF_BYTES),
        ),
    )

    def _on_row0_click() -> None:
        page.emit(
            "download",
            _EventFakeDownload(suggested_filename="row0.zip", payload=_VALID_ZIP_BYTES),
        )
        # Simulate DOM replacement detaching row 2's initial handle and swapping in a fresh one
        stale_btn_2.detached = True
        page._rows[2] = _Row("ไฟล์ที่ 2", fresh_btn_2)

    btn_0 = _EventFakeClickable(metadata={"tag": "a"}, on_click=_on_row0_click)
    page._rows = [
        _Row("ไฟล์ที่ 0", btn_0),
        _Row("ไฟล์ที่ 1", None),  # Missing download control
        _Row("ไฟล์ที่ 2", stale_btn_2),
    ]
    page.wait_for_selector = lambda *_a, **_kw: None  # type: ignore[attr-defined]
    page.query_selector_all = lambda sel: page._rows if "tr" in sel else []  # type: ignore[attr-defined]

    res = downloads._download_documents_from_current_view(
        page,
        include_label=lambda _lbl: True,
        source_doc_label="เอกสารประกวดราคา",
        parent_obligation_key="tor",
    )
    assert len(res) == 2
    assert stale_btn_2.click_calls == 0
    assert fresh_btn_2.click_calls == 1
    assert getattr(res, "child_failures", None) == [
        ("unavailable", "missing_download_control")
    ]
    failure_keys = getattr(res, "child_failure_keys", [])
    assert len(failure_keys) == 1
    assert ":row:1:" in failure_keys[0][0]

    # Full modal signature distinguishes modals differing only on row 6 (index 5)
    def _make_modal(row6_name: str):
        rows = [_Row(f"row-{i}") for i in range(5)] + [_Row(row6_name)]
        return type("M", (), {"query_selector_all": lambda _s, _sel: rows})()

    assert downloads._download_modal_signature(_make_modal("file-A.pdf")) != (
        downloads._download_modal_signature(_make_modal("file-B.pdf"))
    )

    # Modal depth > MAX_MODAL_NESTING_DEPTH fails cleanly
    deep_res = downloads._download_documents_from_current_view(
        page,
        include_label=lambda _lbl: True,
        modal_depth=downloads.MAX_MODAL_NESTING_DEPTH + 1,
    )
    assert deep_res == []
    assert getattr(deep_res, "outcome_reason", None) == "modal_depth_exceeded"


def test_c1_coordinator_integration_valid_tor_plus_ambiguous_sibling_and_same_digest_targets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B14 / B-T32 / B-T33: real C1 CaptureCompletionCoordinator persists valid binding, fails on ambiguous sibling, and keeps same-digest distinct targets."""
    from egp_db.repositories.project_repo import (
        build_project_upsert_record,
        create_project_repository,
    )
    from egp_shared_types.enums import (
        CaptureCompletionStatus,
        ProcurementType,
        ProjectState,
    )
    from egp_worker.workflows.document_ingest import execute_captured_documents

    tenant_id = "11111111-1111-4111-8111-111111111111"
    db_url = f"sqlite+pysqlite:///{tmp_path / 'c2-coord.sqlite3'}"
    artifact_root = tmp_path / "artifacts"

    project_repo = create_project_repository(database_url=db_url, bootstrap_schema=True)
    project = project_repo.upsert_project(
        build_project_upsert_record(
            tenant_id=tenant_id,
            project_number="69109052888",
            search_name="Test Project C2",
            detail_name="Test Project C2",
            project_name="Test Project C2",
            organization_name="Test Agency",
            proposal_submission_date="2026-05-01",
            budget_amount="1000000.00",
            procurement_type=ProcurementType.SERVICES,
            project_state=ProjectState.OPEN_INVITATION,
        ),
        source_status_text="ประกาศเชิญชวน",
    )
    project_id = project.id

    monkeypatch.setattr(downloads, "dismiss_modal", lambda _p: None)
    monkeypatch.setattr(downloads, "clear_site_error_toast", lambda _p: False)
    monkeypatch.setattr(downloads, "_click_back_or_exit", lambda _p: None)
    monkeypatch.setattr(downloads, "_sleep", lambda _s: None)
    monkeypatch.setattr(
        downloads, "_ensure_project_detail_page", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        downloads, "_collect_detail_page_link_documents", lambda *_a, **_kw: []
    )
    monkeypatch.setattr(
        downloads, "DOCS_TO_DOWNLOAD", ["ประกาศราคากลาง", "เอกสารประกวดราคา"]
    )

    # 1. Valid TOR + ambiguous pricing sibling -> valid TOR persisted & bound, operation failed, promotion=False
    page = _EventFakePage()

    def _pricing_conflict_click() -> None:
        page.emit(
            "download",
            _EventFakeDownload(suggested_filename="a.zip", payload=_VALID_ZIP_BYTES),
        )
        page.emit(
            "download",
            _EventFakeDownload(
                suggested_filename="b.zip", payload=_VALID_ZIP_ALT_BYTES
            ),
        )

    def _tor_valid_click() -> None:
        page.emit(
            "download",
            _EventFakeDownload(suggested_filename="tor.pdf", payload=_VALID_PDF_BYTES),
        )

    btn_price = _EventFakeClickable(
        metadata={"tag": "a"}, on_click=_pricing_conflict_click
    )
    btn_tor = _EventFakeClickable(metadata={"tag": "a"}, on_click=_tor_valid_click)

    class _Cell:
        def __init__(self, txt: str, btn=None) -> None:
            self._txt = txt
            self._btn = btn

        def inner_text(self) -> str:
            return self._txt

        def query_selector(self, _sel: str):
            return self._btn

    class _Row:
        def __init__(self, label: str, btn) -> None:
            self._cells = [
                _Cell("1"),
                _Cell(label),
                _Cell("15/06/2569"),
                _Cell("", btn),
            ]

        def query_selector_all(self, _sel: str):
            return self._cells

        def query_selector(self, _sel: str):
            return self._cells[-1]._btn

    monkeypatch.setattr(
        downloads,
        "_wait_for_downloadable_detail_rows",
        lambda _p: [
            _Row("ประกาศราคากลาง", btn_price),
            _Row("เอกสารประกวดราคา", btn_tor),
        ],
    )
    collection = downloads.collect_downloaded_documents(page)
    assert len(collection) == 1
    assert collection.status == "failed"
    assert collection.is_complete is False
    assert any(
        o.reason == "ambiguous_channel_conflict" for o in collection.target_outcomes
    )
    assert len(collection.acquisition_evidence) >= 2

    execution = execute_captured_documents(
        artifact_root=artifact_root,
        database_url=db_url,
        tenant_id=tenant_id,
        project_id=project_id,
        downloaded_documents=collection,
        origin="worker",
        operation_key="c2-op-conflict",
        allow_promotion=True,
    )
    assert len(execution.stored_documents) == 1
    assert (
        execution.stored_documents[0].document.artifact_verification_status
        == "verified"
    )
    assert execution.verified_count == 0
    assert execution.operation.status == CaptureCompletionStatus.FAILED
    assert execution.promoted is False
    refreshed_project = project_repo.get_project(
        tenant_id=tenant_id, project_id=project_id
    )
    assert refreshed_project is not None
    assert refreshed_project.project_state != ProjectState.TOR_DOWNLOADED

    # 2. Same digest across two distinct targets -> 2 logical valid targets, 1 physical digest
    page_same = _EventFakePage()
    btn_p_same = _EventFakeClickable(
        metadata={"tag": "a"},
        on_click=lambda: page_same.emit(
            "download",
            _EventFakeDownload(
                suggested_filename="shared.zip", payload=_VALID_ZIP_BYTES
            ),
        ),
    )
    btn_t_same = _EventFakeClickable(
        metadata={"tag": "a"},
        on_click=lambda: page_same.emit(
            "download",
            _EventFakeDownload(
                suggested_filename="shared.zip", payload=_VALID_ZIP_BYTES
            ),
        ),
    )
    monkeypatch.setattr(
        downloads,
        "_wait_for_downloadable_detail_rows",
        lambda _p: [
            _Row("ประกาศราคากลาง", btn_p_same),
            _Row("เอกสารประกวดราคา", btn_t_same),
        ],
    )
    same_collection = downloads.collect_downloaded_documents(page_same)
    assert same_collection.is_complete is True
    assert same_collection.status == "succeeded"
    assert len(same_collection) == 2
    assert {art.sha256 for art in same_collection.artifacts} == {
        same_collection.artifacts[0].sha256
    }
    assert {art.source_label for art in same_collection.artifacts} == {
        "ประกาศราคากลาง",
        "เอกสารประกวดราคา",
    }


# ---------------------------------------------------------------------------
# R1 QCHECK Regression Suite (G1–G12)
# ---------------------------------------------------------------------------


def _r1_make_artifact(file_name: str, file_bytes: bytes):
    from egp_crawler_core.document_collection import CapturedArtifact
    from egp_document_classifier.artifact_validation import validate_artifact

    validated = validate_artifact(file_bytes, file_name=file_name)
    return CapturedArtifact(
        file_name=file_name,
        file_bytes=file_bytes,
        source_label=file_name,
        source_status_text="",
        source_page_text="",
        project_state=None,
        sha256=validated.sha256,
        size_bytes=validated.size_bytes,
        verified_format=validated.format,
    )


def test_r1_url_policy_outer_viewer_predispatch_redirect_cap_and_dom_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """G1 / G2 / M2 / L1: outer viewer validation, pre-dispatch rejection, >32 hop fail-closed, DOM guard."""
    from egp_crawler_core import download_observation as obs_mod
    from egp_crawler_core.download_observation import (
        AcquisitionBudget,
        AttemptIdentity,
        ChannelObservation,
        resolve_attempt_observations,
    )

    assert "DownloadAcquisitionError" in obs_mod.__all__

    # 1. resolve_http_url must NOT unwrap an allowed file= parameter from a disallowed outer host.
    evil_viewer = (
        "https://evil.example.test/viewer?"
        "file=https%3A%2F%2Fprocess5.gprocurement.go.th%2Fplan.pdf"
    )
    resolved_evil = downloads.resolve_http_url(evil_viewer)
    assert resolved_evil == evil_viewer
    assert downloads.is_allowed_download_url(resolved_evil) is False

    # Allowed outer viewer STILL unwraps allowed inner document URL.
    allowed_viewer = (
        "https://process5.gprocurement.go.th/viewer?"
        "file=https%3A%2F%2Fprocess5.gprocurement.go.th%2Fplan.pdf"
    )
    assert (
        downloads.resolve_http_url(allowed_viewer)
        == "https://process5.gprocurement.go.th/plan.pdf"
    )

    # 2. _infer_document_url_from_page must NOT evaluate DOM on a disallowed page.url.
    class _EvilDomPage:
        url = "https://evil.example.test/viewer.html"

        def evaluate(self, *_a, **_kw):
            raise AssertionError("DOM must not be evaluated on a disallowed origin")

    assert downloads._infer_document_url_from_page(_EvilDomPage()) is None

    # 3. _save_from_content_page / _save_from_new_tab reject disallowed URLs without Ctrl+S.
    class _DisallowedCtrlSPage:
        url = "https://evil.example.test/inline.pdf"

        def expect_download(self, **_kw):
            raise AssertionError("Control+s must never run on a disallowed origin")

        def go_back(self, **_kw):
            return None

        def wait_for_load_state(self, *_a, **_kw):
            return None

    with pytest.raises(obs_mod.DownloadAcquisitionError) as exc_cp:
        downloads._save_from_content_page(_DisallowedCtrlSPage(), "เอกสารประกวดราคา")
    assert exc_cp.value.reason == "disallowed_download_url"

    with pytest.raises(obs_mod.DownloadAcquisitionError) as exc_tab:
        downloads._save_from_new_tab(_DisallowedCtrlSPage(), "เอกสารประกวดราคา")
    assert exc_tab.value.reason == "disallowed_download_url"

    # 4. Pre-dispatch disallowed href rejected with 0 clicks and 0 rate-limiter calls.
    limiter_calls: list[str] = []

    class _SpyLimiter:
        def acquire(self, *, max_wait_seconds: float | None = None) -> float:
            limiter_calls.append("acquire")
            return 0.0

        def record_outcome(self, outcome: str) -> None:
            limiter_calls.append(outcome)

    monkeypatch.setattr(downloads, "get_default_rate_limiter", lambda: _SpyLimiter())
    page = _EventFakePage()
    evil_btn = _EventFakeClickable(
        metadata={"tag": "a", "href": "https://evil.example.test/steal.pdf"},
        on_click=lambda: (_ for _ in ()).throw(
            AssertionError("must not click disallowed href")
        ),
    )
    with downloads._AcquisitionSession(
        page,
        budget=AcquisitionBudget(deadline_monotonic=time.monotonic() + 10.0),
    ) as session:
        _, status, reason = downloads._execute_obligation_with_retries(
            session,
            obligation_key="target:evil",
            target_key="ประกาศราคากลาง",
            doc_name="ประกาศราคากลาง",
            click_context="top_level_document_row",
            source_doc_label="ประกาศราคากลาง",
            resolve_control=lambda: evil_btn,
            document_context={},
            observe_timeout_s=0.5,
            allow_modal_discovery=True,
            visited_modal_signatures=set(),
        )
    assert evil_btn.click_calls == 0
    assert limiter_calls == []
    assert (status, reason) == ("failed", "disallowed_download_url")

    # 5. _response_chain_allowed fails closed on >32 redirect hops AND cyclic redirect chains.
    class _Hop:
        def __init__(self, url: str, parent=None) -> None:
            self.url = url
            self.redirected_from = parent

    deep = None
    for i in range(36):
        deep = _Hop(f"https://process5.gprocurement.go.th/hop/{i}", deep)

    class _FakeResp:
        def __init__(self, url: str, req) -> None:
            self.url = url
            self.request = req
            self.status = 302
            self.ok = False

    assert (
        downloads._response_chain_allowed(
            _FakeResp("https://process5.gprocurement.go.th/final.pdf", deep),
            require_url=True,
        )
        is False
    )
    c1 = _Hop("https://process5.gprocurement.go.th/a")
    c2 = _Hop("https://process5.gprocurement.go.th/b", c1)
    c1.redirected_from = c2
    assert (
        downloads._response_chain_allowed(
            _FakeResp("https://process5.gprocurement.go.th/a", c1),
            require_url=True,
        )
        is False
    )

    # 6. _classify_egp_response treats 302 redirect hop as "success", not "error".
    assert (
        downloads._classify_egp_response(
            _FakeResp("https://process5.gprocurement.go.th/r", None)
        )
        == "success"
    )

    # 7. _resolve_bucket refuses to settle valid when attributable disallowed_download_url exists.
    attempt = AttemptIdentity(
        obligation_key="target:0",
        target_key="ประกาศราคากลาง",
        attempt_id="target:0#1",
        attempt_number=1,
    )
    valid_art = _r1_make_artifact("pricing.zip", _VALID_ZIP_BYTES)
    res_block = resolve_attempt_observations(
        attempt,
        [
            ChannelObservation(
                obligation_key="target:0",
                attempt_id="target:0#1",
                channel="native_download",
                attribution="attributable",
                valid=True,
                sha256=valid_art.sha256,
                size_bytes=valid_art.size_bytes,
                file_name=valid_art.file_name,
                artifact=valid_art,
            ),
            ChannelObservation(
                obligation_key="target:0",
                attempt_id="target:0#1",
                channel="response",
                attribution="attributable",
                valid=False,
                failure_reason="disallowed_download_url",
            ),
        ],
    )
    assert res_block.status == "failed"
    assert res_block.reason == "disallowed_download_url"
    assert res_block.retryable is False
    assert res_block.artifacts == ()
    assert res_block.quarantined_digests == (valid_art.sha256,)


def test_r1_evidence_boundary_declared_child_precedence_and_non_retryable_ranking(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """G4 / G12b / G12c / G12e: DocumentCollectionResult rejects raw URLs, declared-child precedence, safe temp dir."""
    from egp_crawler_core.document_collection import DocumentCollectionResult
    from egp_crawler_core.download_observation import (
        AttemptIdentity,
        ChannelObservation,
        resolve_attempt_observations,
    )

    # 1. DocumentCollectionResult rejects raw URLs / query strings / session params in acquisition_evidence.
    for bad_val in (
        "https://process5.gprocurement.go.th/dl?token=SECRET",
        "path/file.pdf;jsessionid=TOPSECRET",
        "doc.pdf?auth=1",
    ):
        with pytest.raises(ValueError, match="disallowed_acquisition_evidence_value"):
            DocumentCollectionResult(
                (),
                acquisition_evidence=[
                    {"obligation_key": "target:0", "file_name": bad_val}
                ],
            )

    # 2. Declared-children resolution honors lease_lost / disallowed_download_url over ambiguous conflict.
    attempt = AttemptIdentity(
        obligation_key="target:4",
        target_key="เอกสารประกวดราคา",
        attempt_id="target:4#1",
        attempt_number=1,
    )
    art_a = _r1_make_artifact("a.pdf", _VALID_PDF_BYTES)
    res = resolve_attempt_observations(
        attempt,
        [
            ChannelObservation(
                obligation_key="target:4",
                attempt_id="target:4#1",
                channel="native_download",
                attribution="attributable",
                valid=False,
                child_obligation_key="child:0",
                failure_reason="lease_lost",
            ),
            ChannelObservation(
                obligation_key="target:4",
                attempt_id="target:4#1",
                channel="response",
                attribution="attributable",
                valid=True,
                sha256=art_a.sha256,
                size_bytes=art_a.size_bytes,
                file_name=art_a.file_name,
                artifact=art_a,
            ),
        ],
        declared_children=("child:0",),
    )
    assert res.reason == "lease_lost"
    assert res.retryable is False

    # 3. Deterministic non-retryable format error beats transient empty/response_body_unavailable.
    res_fmt = resolve_attempt_observations(
        attempt,
        [
            ChannelObservation(
                obligation_key="target:4",
                attempt_id="target:4#1",
                channel="response",
                attribution="attributable",
                valid=False,
                failure_reason="empty",
            ),
            ChannelObservation(
                obligation_key="target:4",
                attempt_id="target:4#1",
                channel="native_download",
                attribution="attributable",
                valid=False,
                failure_reason="encrypted_pdf",
            ),
        ],
    )
    assert res_fmt.status == "invalid"
    assert res_fmt.reason == "encrypted_pdf"
    assert res_fmt.retryable is False

    # 4. _safe_download_temp_dir avoids repo-local TMPDIR.
    repo_root = downloads._REPO_ROOT_DIR
    assert repo_root is not None
    repo_tmp = repo_root / ".pytest_cache"
    monkeypatch.setattr(downloads.tempfile, "gettempdir", lambda: str(repo_tmp))
    with downloads._safe_download_temp_dir() as td:
        td_path = Path(td).resolve()
        with pytest.raises(ValueError):
            td_path.relative_to(repo_root)


def test_r1_inferred_onclick_url_captures_native_download_and_preserves_conflicts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """G6 (H2): inferred onclick creates scope before new_page(), attaches listeners, and preserves failures."""
    from egp_crawler_core.rate_limiter import CircuitOpenError

    monkeypatch.setattr(downloads, "dismiss_modal", lambda _p: None)
    monkeypatch.setattr(downloads, "clear_site_error_toast", lambda _p: False)
    monkeypatch.setattr(downloads, "_click_back_or_exit", lambda _p: None)
    monkeypatch.setattr(downloads, "_sleep", lambda _s: None)

    page = _EventFakePage()
    helper_pages_created: list[_EventFakePage] = []

    def _new_page():
        hp = _EventFakePage(url="about:blank", opener_page=page)
        hp.context = page.context
        page.context.pages.append(hp)
        helper_pages_created.append(hp)
        return hp

    page.context.new_page = _new_page  # type: ignore[attr-defined]

    # 1. Helper page receives download listener and captures native download during goto(inferred).
    def _goto_emit_download(hp, url, **_kw):
        hp.url = url
        hp.emit(
            "download",
            _EventFakeDownload(
                suggested_filename="inferred.pdf", payload=_VALID_PDF_BYTES
            ),
        )

    monkeypatch.setattr(downloads, "_rate_limited_page_goto", _goto_emit_download)
    btn = _EventFakeClickable(
        metadata={
            "tag": "a",
            "onclick": "window.open('https://process5.gprocurement.go.th/inferred.pdf')",
        },
        on_click=lambda: None,
    )
    res = downloads._handle_direct_or_page_download(page, btn, "ประกาศราคากลาง")
    assert res is not None and len(res) == 1
    assert res[0]["file_bytes"] == _VALID_PDF_BYTES
    assert helper_pages_created and helper_pages_created[-1].closed is True

    # 2. CircuitOpenError in inferred path is mapped cleanly (never swallowed into None).
    monkeypatch.setattr(
        downloads,
        "_rate_limited_page_goto",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            CircuitOpenError(reset_in_seconds=30.0)
        ),
    )
    res_cb = downloads._handle_direct_or_page_download(page, btn, "ประกาศราคากลาง")
    assert res_cb == []
    assert getattr(res_cb, "outcome_status", None) == "failed"
    assert getattr(res_cb, "outcome_reason", None) == "circuit_open"


def test_r1_dead_invitation_no_reclick_no_sibling_steal_and_stable_child_obligation_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """G7 (H3 / B-T34) & G9 (H5 / C2-R1-04): no post-dispatch re-click/sibling steal & stable child obligation keys."""
    monkeypatch.setattr(downloads, "dismiss_modal", lambda _p: None)
    monkeypatch.setattr(downloads, "clear_site_error_toast", lambda _p: False)
    monkeypatch.setattr(downloads, "_click_back_or_exit", lambda _p: None)
    monkeypatch.setattr(downloads, "_sleep", lambda _s: None)
    monkeypatch.setattr(
        downloads, "_ensure_project_detail_page", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        downloads, "DOCS_TO_DOWNLOAD", ["ประกาศเชิญชวน", "เอกสารประกวดราคา"]
    )

    class _Cell:
        def __init__(self, txt: str, btn=None) -> None:
            self._txt = txt
            self._btn = btn

        def inner_text(self) -> str:
            return self._txt

        def query_selector(self, _sel: str):
            return self._btn

    class _Row:
        def __init__(self, idx: str, label: str, btn) -> None:
            self._cells = [
                _Cell(idx),
                _Cell(label),
                _Cell("15/06/2569"),
                _Cell("", btn),
            ]

        def query_selector_all(self, _sel: str):
            return self._cells

        def query_selector(self, _sel: str):
            return self._cells[-1]._btn

    # 1. Dead invitation row must NOT re-click or steal sibling TOR row!
    page = _EventFakePage()
    dead_inv_btn = _EventFakeClickable(
        metadata={"tag": "a", "textContent": "ดาวน์โหลด"}, on_click=lambda: None
    )
    tor_btn = _EventFakeClickable(
        metadata={"tag": "a", "textContent": "ดาวน์โหลด"},
        on_click=lambda: page.emit(
            "download",
            _EventFakeDownload(suggested_filename="tor.pdf", payload=_VALID_PDF_BYTES),
        ),
    )
    monkeypatch.setattr(
        downloads,
        "_wait_for_downloadable_detail_rows",
        lambda _p: [
            _Row("1", "ประกาศเชิญชวน", dead_inv_btn),
            _Row("2", "เอกสารประกวดราคา", tor_btn),
        ],
    )
    monkeypatch.setattr(
        downloads, "_collect_detail_page_link_documents", lambda *_a, **_kw: []
    )
    coll = downloads.collect_downloaded_documents(page)
    assert dead_inv_btn.click_calls == 1
    assert tor_btn.click_calls == 1
    assert len(coll) == 1
    assert coll.is_complete is False

    # 2. Stable pre-dispatch child obligation keys across Run 1 (Row 1 fails) vs Run 2 (Row 1 succeeds).
    class _Modal:
        def __init__(self, rows) -> None:
            self._rows = rows

        def is_visible(self) -> bool:
            return True

        def query_selector_all(self, sel: str):
            if sel == "th":
                return [_Cell("ลำดับ"), _Cell("ชื่อเอกสาร"), _Cell("ดาวน์โหลด")]
            return self._rows

    def _run_3row_modal(*, fail_row1: bool):
        p = _EventFakePage()
        b0 = _EventFakeClickable(
            metadata={"tag": "a"},
            on_click=lambda: p.emit(
                "download",
                _EventFakeDownload(
                    suggested_filename="r0.pdf", payload=_VALID_PDF_BYTES
                ),
            ),
        )
        b1 = (
            None
            if fail_row1
            else _EventFakeClickable(
                metadata={"tag": "a"},
                on_click=lambda: p.emit(
                    "download",
                    _EventFakeDownload(
                        suggested_filename="r1.zip", payload=_VALID_ZIP_BYTES
                    ),
                ),
            )
        )
        b2 = _EventFakeClickable(
            metadata={"tag": "a"},
            on_click=lambda: p.emit(
                "download",
                _EventFakeDownload(
                    suggested_filename="r2.zip", payload=_VALID_ZIP_ALT_BYTES
                ),
            ),
        )
        modal = _Modal(
            [
                _Row("1", "file0.pdf", b0),
                _Row("2", "file1.zip", b1),
                _Row("3", "file2.zip", b2),
            ]
        )
        open_btn = _EventFakeClickable(
            metadata={"tag": "button", "dataToggle": "modal"},
            on_click=lambda: setattr(p, "_active_modal", modal),
        )
        p._active_modal = None  # type: ignore[attr-defined]
        p.query_selector_all = lambda sel: (  # type: ignore[assignment]
            [p._active_modal]
            if ("modal" in sel and getattr(p, "_active_modal", None) is not None)
            else []
        )
        monkeypatch.setattr(downloads, "DOCS_TO_DOWNLOAD", ["เอกสารประกวดราคา"])
        monkeypatch.setattr(
            downloads,
            "_wait_for_downloadable_detail_rows",
            lambda _p: [_Row("1", "เอกสารประกวดราคา", open_btn)],
        )
        return downloads.collect_downloaded_documents(p)

    run1 = _run_3row_modal(fail_row1=True)
    run2 = _run_3row_modal(fail_row1=False)
    keys1 = {o.obligation_key: o.status for o in run1.target_outcomes}
    keys2 = {o.obligation_key: o.status for o in run2.target_outcomes}
    row0_key = next(k for k in keys1 if ":row:0:" in k)
    row1_key = next(k for k in keys1 if ":row:1:" in k)
    row2_key = next(k for k in keys1 if ":row:2:" in k)
    assert keys1[row0_key] == "valid"
    assert keys1[row1_key] == "unavailable"
    assert keys1[row2_key] == "valid"
    # Identical stable obligation keys on Run 2 (zero index shift)!
    assert keys2[row0_key] == "valid"
    assert keys2[row1_key] == "valid"
    assert keys2[row2_key] == "valid"
    ev_keys = {str(ev.get("obligation_key")) for ev in run2.acquisition_evidence}
    assert row0_key in ev_keys and row2_key in ev_keys


def test_r1_unsettled_response_headers_block_retry_quiescence_and_preserve_timeout_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """G10 (C2-R1-06) & G12e: response headers alone do NOT settle inflight request; 3 timeouts preserve reason=timeout."""
    from egp_crawler_core.download_observation import AcquisitionBudget

    monkeypatch.setattr(downloads, "_sleep", lambda _s: None)
    monkeypatch.setattr(downloads, "clear_site_error_toast", lambda _p: False)

    # 1. Request + response headers (no requestfinished) + empty download -> quiescence_unproven (1 click).
    class _UnsettledReq:
        def __init__(self, url: str) -> None:
            self.url = url
            self.resource_type = "fetch"
            self.redirected_from = None

    class _UnsettledResp:
        def __init__(self, url: str, req: object) -> None:
            self.url = url
            self.status = 200
            self.headers = {"content-type": "application/zip"}
            self.request = req

        def body(self) -> bytes:
            return b""

    page = _EventFakePage()
    unsettled_req = _UnsettledReq(
        "https://process5.gprocurement.go.th/download/stream.zip"
    )
    unsettled_resp = _UnsettledResp(
        "https://process5.gprocurement.go.th/download/stream.zip", unsettled_req
    )

    def _on_click() -> None:
        page.emit("request", unsettled_req)
        page.emit("response", unsettled_resp)

    btn = _EventFakeClickable(metadata={"tag": "a"}, on_click=_on_click)
    with downloads._AcquisitionSession(
        page,
        budget=AcquisitionBudget(
            deadline_monotonic=time.monotonic() + 10.0, max_attempts=3
        ),
    ) as session:
        _, status, reason = downloads._execute_obligation_with_retries(
            session,
            obligation_key="target:stream",
            target_key="ประกาศราคากลาง",
            doc_name="ประกาศราคากลาง",
            click_context="top_level_document_row",
            source_doc_label="ประกาศราคากลาง",
            resolve_control=lambda: btn,
            document_context={},
            observe_timeout_s=0.1,
            allow_modal_discovery=False,
            visited_modal_signatures=set(),
        )
    assert btn.click_calls == 1
    assert (status, reason) == ("failed", "quiescence_unproven")

    # 2. 3 consecutive per-attempt timeouts preserve reason="timeout" (not attempts_exhausted).
    page_to = _EventFakePage()
    btn_to = _EventFakeClickable(metadata={"tag": "a"}, on_click=lambda: None)
    with downloads._AcquisitionSession(
        page_to,
        budget=AcquisitionBudget(
            deadline_monotonic=time.monotonic() + 10.0, max_attempts=3
        ),
    ) as session:
        _, status_to, reason_to = downloads._execute_obligation_with_retries(
            session,
            obligation_key="target:timeout3",
            target_key="ประกาศราคากลาง",
            doc_name="ประกาศราคากลาง",
            click_context="top_level_document_row",
            source_doc_label="ประกาศราคากลาง",
            resolve_control=lambda: btn_to,
            document_context={},
            observe_timeout_s=0.05,
            allow_modal_discovery=False,
            visited_modal_signatures=set(),
            treat_no_signal_as_timeout=True,
        )
    assert btn_to.click_calls == 3
    assert (status_to, reason_to) == ("timeout", "timeout")


def test_r2_h4_control_fingerprint_does_not_skip_fallback_generic_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2-H4: generic Angular/JS buttons on distinct rows never collide in _control_fingerprint."""
    monkeypatch.setattr(downloads, "dismiss_modal", lambda _p: None)
    monkeypatch.setattr(downloads, "clear_site_error_toast", lambda _p: False)
    monkeypatch.setattr(downloads, "_click_back_or_exit", lambda _p: None)
    monkeypatch.setattr(downloads, "_sleep", lambda _s: None)
    monkeypatch.setattr(
        downloads, "_ensure_project_detail_page", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(downloads, "DOCS_TO_DOWNLOAD", ["ประกาศเชิญชวน"])

    class _Cell:
        def __init__(self, txt: str, btn=None) -> None:
            self._txt = txt
            self._btn = btn

        def inner_text(self) -> str:
            return self._txt

        def query_selector(self, _sel: str):
            return self._btn

    class _Row:
        def __init__(self, idx: str, label: str, btn) -> None:
            self._cells = [
                _Cell(idx),
                _Cell(label),
                _Cell("15/06/2569"),
                _Cell("", btn),
            ]

        def query_selector_all(self, _sel: str):
            return self._cells

        def query_selector(self, _sel: str):
            return self._cells[-1]._btn

    # Case 1: Identical bare generic metadata ("javascript:void(0)", "", "ดาวน์โหลด") without rowSignature.
    page = _EventFakePage()
    failed_primary_btn = _EventFakeClickable(
        metadata={
            "tag": "a",
            "href": "javascript:void(0)",
            "rawHref": "javascript:void(0)",
            "onclick": "",
            "textContent": "ดาวน์โหลด",
        },
        on_click=lambda: None,
    )
    fallback_plan_btn = _EventFakeClickable(
        metadata={
            "tag": "a",
            "href": "javascript:void(0)",
            "rawHref": "javascript:void(0)",
            "onclick": "",
            "textContent": "ดาวน์โหลด",
        },
        on_click=lambda: page.emit(
            "download",
            _EventFakeDownload(
                suggested_filename="procurement-plan.pdf", payload=_VALID_PDF_BYTES
            ),
        ),
    )
    monkeypatch.setattr(
        downloads,
        "_wait_for_downloadable_detail_rows",
        lambda _p: [_Row("1", "ประกาศเชิญชวน", failed_primary_btn)],
    )
    monkeypatch.setattr(
        downloads,
        "_iter_detail_page_fallback_candidates",
        lambda _p: [
            ("ประกาศเชิญชวน", failed_primary_btn),
            ("แผนการจัดซื้อจัดจ้าง", fallback_plan_btn),
        ],
    )
    coll = downloads.collect_downloaded_documents(page)
    assert failed_primary_btn.click_calls == 1  # Same object skipped in fallback!
    assert fallback_plan_btn.click_calls == 1  # Distinct fallback row NOT skipped!
    assert len(coll) == 1
    assert coll.artifacts[0].file_bytes == _VALID_PDF_BYTES

    # Case 2: Distinct rowSignature differentiates generic controls; identical rowSignature deduplicates.
    from egp_crawler_core.download_observation import AcquisitionBudget

    with downloads._AcquisitionSession(
        _EventFakePage(),
        budget=AcquisitionBudget(deadline_monotonic=time.monotonic() + 10.0),
    ) as session:
        primary_meta = {
            "href": "javascript:void(0)",
            "rawHref": "javascript:void(0)",
            "onclick": "",
            "textContent": "ดาวน์โหลด",
            "rowSignature": "1 | ประกาศเชิญชวน | 15/06/2569 | ดาวน์โหลด",
        }
        fallback_meta = {
            "href": "javascript:void(0)",
            "rawHref": "javascript:void(0)",
            "onclick": "",
            "textContent": "ดาวน์โหลด",
            "rowSignature": "2 | แผนการจัดซื้อจัดจ้าง | 15/06/2569 | ดาวน์โหลด",
        }
        session.record_dispatched_control(primary_meta)
        assert session.has_dispatched_control(dict(primary_meta)) is True
        assert session.has_dispatched_control(fallback_meta) is False


def test_r2_m1_download_acquisition_error_precedes_artifact_validation_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2-M1: DownloadAcquisitionError maps to status='failed' with child_failure_keys in both paths."""
    from egp_crawler_core.download_observation import DownloadAcquisitionError

    # 1. _collect_detail_page_link_documents catches DownloadAcquisitionError before ArtifactValidationError.
    page = _EventFakePage()
    fallback_btn = _EventFakeClickable(
        metadata={
            "tag": "a",
            "href": "https://process5.gprocurement.go.th/download/plan.pdf",
            "textContent": "แผนการจัดซื้อจัดจ้าง",
        },
        on_click=lambda: None,
    )
    monkeypatch.setattr(
        downloads,
        "_iter_detail_page_fallback_candidates",
        lambda _p: [("แผนการจัดซื้อจัดจ้าง", fallback_btn)],
    )
    monkeypatch.setattr(
        downloads,
        "_handle_direct_or_page_download",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            DownloadAcquisitionError("download_failed")
        ),
    )
    fallback_res = downloads._collect_detail_page_link_documents(
        page, detail_url=page.url
    )
    assert fallback_res == []
    assert getattr(fallback_res, "child_failures", None) == [
        ("failed", "download_failed")
    ]
    failure_keys = getattr(fallback_res, "child_failure_keys", None)
    assert isinstance(failure_keys, list) and len(failure_keys) == 1
    assert failure_keys[0][1:] == ("failed", "download_failed")

    # 2. _handle_direct_or_page_download inferred onclick path catches DownloadAcquisitionError before ArtifactValidationError.
    monkeypatch.undo()
    monkeypatch.setattr(downloads, "_sleep", lambda _s: None)
    monkeypatch.setattr(downloads, "clear_site_error_toast", lambda _p: False)
    page2 = _EventFakePage()

    class _HelperPage(_EventFakePage):
        def __init__(self) -> None:
            super().__init__(url="about:blank")

    page2.context.new_page = lambda: _HelperPage()  # type: ignore[method-assign]
    monkeypatch.setattr(
        downloads,
        "_rate_limited_page_goto",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            DownloadAcquisitionError("save_as_failed")
        ),
    )
    btn_inferred = _EventFakeClickable(
        metadata={
            "tag": "a",
            "onclick": "window.open('https://process5.gprocurement.go.th/download/plan.pdf')",
        },
        on_click=lambda: None,
    )
    inferred_res = downloads._handle_direct_or_page_download(
        page2,
        btn_inferred,
        "ประกาศราคากลาง",
        parent_obligation_key="target:pricing",
    )
    assert inferred_res == []
    assert getattr(inferred_res, "outcome_status", None) == "failed"
    assert getattr(inferred_res, "outcome_reason", None) == "save_as_failed"
    assert getattr(inferred_res, "child_failure_keys", None) == [
        ("target:pricing", "failed", "save_as_failed")
    ]


def test_r2_m2_inferred_and_followup_use_positive_signals_before_viewer_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2-M2: HTML viewers matching /download reach _save_from_new_tab; failed_response_events only used if empty."""
    monkeypatch.setattr(downloads, "_sleep", lambda _s: None)
    monkeypatch.setattr(downloads, "clear_site_error_toast", lambda _p: False)

    class _ViewerReq:
        url = "https://process5.gprocurement.go.th/download/viewer?id=1"
        resource_type = "document"
        redirected_from = None

    class _ViewerHtmlResp:
        url = "https://process5.gprocurement.go.th/download/viewer?id=1"
        status = 200
        headers = {"content-type": "text/html; charset=utf-8"}
        request = _ViewerReq()

        def body(self) -> bytes:
            return b"<html><body><embed src='/files/real.pdf'></body></html>"

    class _ViewerHelperPage(_EventFakePage):
        def __init__(self) -> None:
            super().__init__(url="about:blank")

    page = _EventFakePage()
    page.context.new_page = lambda: _ViewerHelperPage()  # type: ignore[method-assign]

    def _goto_emit_html_viewer(
        helper, url: str, *, wait_until: str, timeout: int, budget=None, **_kw
    ):
        helper.url = url
        helper.emit("request", _ViewerReq())
        helper.emit("response", _ViewerHtmlResp())
        helper.emit("requestfinished", _ViewerReq())

    monkeypatch.setattr(downloads, "_rate_limited_page_goto", _goto_emit_html_viewer)
    new_tab_calls = {"count": 0}

    def _fake_save_from_new_tab(*_a, **_kw):
        new_tab_calls["count"] += 1
        return [
            {
                "file_name": "viewer.pdf",
                "file_bytes": _VALID_PDF_BYTES,
                "source_label": "ประกาศราคากลาง",
            }
        ]

    monkeypatch.setattr(downloads, "_save_from_new_tab", _fake_save_from_new_tab)
    btn = _EventFakeClickable(
        metadata={
            "tag": "a",
            "onclick": "window.open('https://process5.gprocurement.go.th/download/viewer?id=1')",
        },
        on_click=lambda: None,
    )
    res_ok = downloads._handle_direct_or_page_download(page, btn, "ประกาศราคากลาง")
    assert new_tab_calls["count"] == 1
    assert res_ok is not None and len(res_ok) == 1
    assert res_ok[0]["file_bytes"] == _VALID_PDF_BYTES

    # When _save_from_new_tab yields nothing, fallback to failed_response_events reports invalid/error_payload.
    monkeypatch.setattr(downloads, "_save_from_new_tab", lambda *_a, **_kw: [])
    res_empty = downloads._handle_direct_or_page_download(page, btn, "ประกาศราคากลาง")
    assert res_empty == []
    assert getattr(res_empty, "outcome_status", None) == "invalid"
    assert getattr(res_empty, "outcome_reason", None) == "error_payload"


def test_r2_m3_declared_children_partial_valid_plus_source_missing_is_failed() -> None:
    """R2-M3: declared_children partial valid + source_missing resolves to 'failed', not 'unavailable'."""
    from egp_crawler_core.download_observation import (
        AttemptIdentity,
        ChannelObservation,
        resolve_attempt_observations,
    )

    attempt = AttemptIdentity(
        obligation_key="modal:tor",
        attempt_number=1,
        attempt_id="att-partial",
        target_key="เอกสารประกวดราคา",
    )
    art_ok = _make_captured_artifact(_VALID_PDF_BYTES, file_name="ok.pdf")

    # Partial valid + source_missing -> status == "failed" (NOT "unavailable").
    res_partial = resolve_attempt_observations(
        attempt,
        [
            ChannelObservation(
                obligation_key=attempt.obligation_key,
                attempt_id=attempt.attempt_id,
                channel="native_download",
                attribution="attributable",
                valid=True,
                sha256=art_ok.sha256,
                size_bytes=art_ok.size_bytes,
                file_name=art_ok.file_name,
                child_obligation_key="c1",
                artifact=art_ok,
            ),
            ChannelObservation(
                obligation_key=attempt.obligation_key,
                attempt_id=attempt.attempt_id,
                channel="missing_file_modal",
                attribution="attributable",
                valid=False,
                failure_reason="source_missing",
                child_obligation_key="c2",
            ),
        ],
        declared_children=("c1", "c2"),
    )
    assert res_partial.status == "failed"
    assert res_partial.reason == "source_missing"
    assert res_partial.retryable is False

    # Partial valid + timeout -> status == "timeout".
    res_timeout = resolve_attempt_observations(
        attempt,
        [
            ChannelObservation(
                obligation_key=attempt.obligation_key,
                attempt_id=attempt.attempt_id,
                channel="native_download",
                attribution="attributable",
                valid=True,
                sha256=art_ok.sha256,
                size_bytes=art_ok.size_bytes,
                file_name=art_ok.file_name,
                child_obligation_key="c1",
                artifact=art_ok,
            ),
            ChannelObservation(
                obligation_key=attempt.obligation_key,
                attempt_id=attempt.attempt_id,
                channel="response",
                attribution="attributable",
                valid=False,
                failure_reason="timeout",
                child_obligation_key="c2",
            ),
        ],
        declared_children=("c1", "c2"),
    )
    assert res_timeout.status == "timeout"
    assert res_timeout.reason == "timeout"

    # All declared children source_missing -> status == "unavailable".
    res_all_missing = resolve_attempt_observations(
        attempt,
        [
            ChannelObservation(
                obligation_key=attempt.obligation_key,
                attempt_id=attempt.attempt_id,
                channel="missing_file_modal",
                attribution="attributable",
                valid=False,
                failure_reason="source_missing",
                child_obligation_key="c1",
            ),
            ChannelObservation(
                obligation_key=attempt.obligation_key,
                attempt_id=attempt.attempt_id,
                channel="missing_file_modal",
                attribution="attributable",
                valid=False,
                failure_reason="source_missing",
                child_obligation_key="c2",
            ),
        ],
        declared_children=("c1", "c2"),
    )
    assert res_all_missing.status == "unavailable"
    assert res_all_missing.reason == "source_missing"


def test_r2_l2_and_l3_child_key_clamped_and_missing_modal_retains_failed_responses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2-L2 & R2-L3: child_key clamped <= 110 chars; Branch #2 missing_file_modal retains failed_response_events."""
    from egp_crawler_core.download_observation import (
        AcquisitionBudget,
        AttemptIdentity,
    )

    monkeypatch.setattr(downloads, "_sleep", lambda _s: None)
    monkeypatch.setattr(downloads, "clear_site_error_toast", lambda _p: False)
    monkeypatch.setattr(downloads, "_click_back_or_exit", lambda _p: None)

    # 1. R2-L2: long parent_obligation_key + long file_label clamped to <= 110 chars.
    class _Cell:
        def __init__(self, txt: str, btn=None) -> None:
            self._txt = txt
            self._btn = btn

        def inner_text(self) -> str:
            return self._txt

        def query_selector(self, _sel: str):
            return self._btn

    class _Row:
        def __init__(self, label: str, btn) -> None:
            self._cells = [_Cell("1"), _Cell(label), _Cell("", btn)]

        def query_selector_all(self, _sel: str):
            return self._cells

        def query_selector(self, _sel: str):
            return self._cells[-1]._btn

    class _Modal:
        def __init__(self, rows) -> None:
            self._rows = rows

        def is_visible(self) -> bool:
            return True

        def query_selector_all(self, sel: str):
            if sel == "th":
                return [_Cell("ลำดับ"), _Cell("รายการ"), _Cell("ดาวน์โหลด")]
            return self._rows

    page = _EventFakePage()
    dl_btn = _EventFakeClickable(
        metadata={"tag": "a"},
        on_click=lambda: page.emit(
            "download",
            _EventFakeDownload(suggested_filename="long.pdf", payload=_VALID_PDF_BYTES),
        ),
    )
    long_label = "very_long_procurement_specification_document_title_" * 3 + ".pdf"
    long_parent = "parent_obligation_prefix_" * 4
    modal = _Modal([_Row(long_label, dl_btn)])
    monkeypatch.setattr(downloads, "_find_modal_with_downloads", lambda _p: modal)
    res_view = downloads._download_documents_from_current_view(
        page,
        include_label=lambda _lbl: True,
        source_doc_label=long_label,
        parent_obligation_key=long_parent,
    )
    ok_keys = getattr(res_view, "child_obligation_keys", [])
    assert len(ok_keys) == 1
    assert 0 < len(ok_keys[0]) <= 110

    # 2. R2-L3: Branch #2 missing_file_modal retains materialized failed_response_events (404 JSON).
    page2 = _EventFakePage()
    attempt = AttemptIdentity(
        obligation_key="target:missing404",
        attempt_number=1,
        attempt_id="att-404",
        target_key="ประกาศเชิญชวน",
    )

    class _Req404:
        url = "https://process5.gprocurement.go.th/downloadFile?id=404"
        resource_type = "fetch"
        redirected_from = None

    class _Resp404:
        url = "https://process5.gprocurement.go.th/downloadFile?id=404"
        status = 404
        headers = {"content-type": "application/json"}
        request = _Req404()

        def body(self) -> bytes:
            return b'{"code":"E4514"}'

    monkeypatch.setattr(
        downloads, "_skip_known_missing_file_modal", lambda *_a, **_kw: True
    )
    with downloads._AcquisitionSession(
        page2,
        budget=AcquisitionBudget(deadline_monotonic=time.monotonic() + 10.0),
    ) as session:
        with downloads._ClickObservationScope(session, attempt=attempt) as scope:
            scope.mark_click_dispatched()
            page2.emit("request", _Req404())
            page2.emit("response", _Resp404())
            page2.emit("requestfinished", _Req404())
            observed = downloads._observe_click_outcome(
                scope,
                doc_name="ประกาศเชิญชวน",
                click_context="top_level_document_row",
                source_doc_label="ประกาศเชิญชวน",
                document_context={},
                observe_timeout_s=0.2,
                allow_modal_discovery=False,
                visited_modal_signatures=set(),
            )
    assert observed.kind == "resolved" and observed.resolution is not None
    assert observed.resolution.status == "unavailable"
    assert observed.resolution.reason == "source_missing"
    assert observed.resolution.retryable is False
    ev_channels = observed.resolution.evidence.to_sanitized_dict()["channels"]
    assert any(
        ch["channel"] == "response" and ch["failure_reason"] == "error_payload"
        for ch in ev_channels  # type: ignore[union-attr]
    )
    assert any(
        ch["channel"] == "missing_file_modal"
        and ch["failure_reason"] == "source_missing"
        for ch in ev_channels  # type: ignore[union-attr]
    )


def test_r3_m1_and_l1_inferred_abort_failed_response_chrome_error_and_child_hop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R3-M1 & R3-L1/L2: inferred abort on 429/chrome-error records limiter error without duplicate fetch; child 3-hop rejected."""
    from egp_crawler_core.download_observation import AcquisitionBudget

    monkeypatch.setattr(downloads, "_sleep", lambda _s: None)
    monkeypatch.setattr(downloads, "clear_site_error_toast", lambda _p: False)

    recorded_outcomes: list[str] = []

    class _SpyLimiter:
        def acquire(self, max_wait_seconds=None):
            return 0.0

        def record_outcome(self, outcome: str) -> None:
            recorded_outcomes.append(outcome)

    monkeypatch.setattr(downloads, "get_default_rate_limiter", lambda: _SpyLimiter())

    # 1. Inferred goto aborts with 429 failed_response_event on about:blank -> records "429", skips _save_from_new_tab.
    class _Req429:
        url = "https://process5.gprocurement.go.th/download/throttled.pdf"
        resource_type = "document"
        redirected_from = None

    class _Resp429:
        url = "https://process5.gprocurement.go.th/download/throttled.pdf"
        status = 429
        ok = False
        headers = {"content-type": "text/html; charset=utf-8"}
        request = _Req429()

        def body(self) -> bytes:
            return b"<html>Too Many Requests</html>"

    class _AbortHelperPage(_EventFakePage):
        def __init__(self, initial_url: str = "about:blank") -> None:
            super().__init__(url=initial_url)

    page = _EventFakePage()
    page.context.new_page = lambda: _AbortHelperPage("about:blank")  # type: ignore[method-assign]

    def _goto_abort_with_429(
        helper, url: str, *, wait_until: str, timeout: int, budget=None, **_kw
    ):
        helper.emit("request", _Req429())
        helper.emit("response", _Resp429())
        helper.emit("requestfinished", _Req429())
        raise downloads._DownloadNavigationAbortError(RuntimeError("net::ERR_ABORTED"))

    new_tab_called = {"count": 0}
    monkeypatch.setattr(downloads, "_rate_limited_page_goto", _goto_abort_with_429)
    monkeypatch.setattr(
        downloads,
        "_save_from_new_tab",
        lambda *_a, **_kw: (
            new_tab_called.__setitem__("count", new_tab_called["count"] + 1) or []
        ),
    )
    btn = _EventFakeClickable(
        metadata={
            "tag": "a",
            "onclick": "window.open('https://process5.gprocurement.go.th/download/throttled.pdf')",
        },
        on_click=lambda: None,
    )
    res_429 = downloads._handle_direct_or_page_download(page, btn, "ประกาศราคากลาง")
    assert res_429 == []
    assert new_tab_called["count"] == 0
    assert "429" in recorded_outcomes
    assert getattr(res_429, "outcome_status", None) == "invalid"
    assert getattr(res_429, "outcome_reason", None) == "error_payload"

    # 2. Inferred goto aborts with zero signals on chrome-error://chromewebdata/ -> records "error", not disallowed_download_url.
    recorded_outcomes.clear()
    page2 = _EventFakePage()
    page2.context.new_page = lambda: _AbortHelperPage("about:blank")  # type: ignore[method-assign]

    def _goto_abort_chrome_error(
        helper, url: str, *, wait_until: str, timeout: int, budget=None, **_kw
    ):
        helper.url = "chrome-error://chromewebdata/"
        raise downloads._DownloadNavigationAbortError(RuntimeError("net::ERR_ABORTED"))

    monkeypatch.setattr(downloads, "_rate_limited_page_goto", _goto_abort_chrome_error)
    res_err = downloads._handle_direct_or_page_download(page2, btn, "ประกาศราคากลาง")
    assert res_err == []
    assert new_tab_called["count"] == 0
    assert "error" in recorded_outcomes
    assert getattr(res_err, "outcome_status", None) == "failed"
    assert getattr(res_err, "outcome_reason", None) != "disallowed_download_url"

    # 3. R3-L1: child-frame 3-hop chain evil -> allowed -> evil marks attempt disallowed.
    class _ParentFrame:
        parent_frame = None

    class _ChildFrame:
        parent_frame = _ParentFrame()

    class _HopReq:
        def __init__(self, url: str, redirected_from=None) -> None:
            self.url = url
            self.resource_type = "document"
            self.frame = _ChildFrame()
            self.redirected_from = redirected_from

    hop1 = _HopReq("https://evil.example.test/start")
    hop2 = _HopReq("https://process5.gprocurement.go.th/bounce", redirected_from=hop1)
    hop3 = _HopReq("https://evil.example.test/end", redirected_from=hop2)
    page3 = _EventFakePage()
    with downloads._AcquisitionSession(
        page3, budget=AcquisitionBudget(deadline_monotonic=time.monotonic() + 10.0)
    ) as session:
        att = session.budget.start_attempt(
            "target:childhop", target_key="ประกาศราคากลาง"
        )
        with downloads._ClickObservationScope(session, attempt=att) as scope:
            scope.mark_click_dispatched()
            session.register_request(hop3, source_page=page3)
            assert session.attempt_has_disallowed_request(att.attempt_id) is True
