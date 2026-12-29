"""C1-V1 bounded worker protocol and fail-closed boundary checks."""

from __future__ import annotations

import importlib
import importlib.util
from types import ModuleType

import pytest

from artifact_fixtures import valid_pdf


def validator() -> ModuleType:
    name = "egp_document_classifier.artifact_validation"
    assert importlib.util.find_spec(name) is not None, (
        "required validator is absent at baseline"
    )
    return importlib.import_module(name)


@pytest.mark.parametrize(
    "payload",
    [
        b"",
        b"not-json",
        b"[]",
        b"{}",
        b'{"ok":1,"format":"pdf"}',
        b'{"ok":true,"format":"executable"}',
        b'{"ok":true}',
        b'{"ok":false,"reason":"secret/path"}',
        b'{"ok":true,"format":"pdf","sha256":"forged"}',
        b"[" * 1400 + b"0" + b"]" * 1400,
        b'{"ok":true,"ok":true,"format":"pdf"}',
    ],
)
def test_invalid_worker_protocol_cannot_be_evidence(
    monkeypatch: pytest.MonkeyPatch, payload: bytes
) -> None:
    module = validator()
    monkeypatch.setattr(module, "_run_bounded_worker", lambda *args: payload)
    with pytest.raises(module.ArtifactValidationError) as caught:
        module.validate_artifact(valid_pdf(), file_name="ok.pdf")
    assert caught.value.reason == "worker_protocol"


def test_worker_result_never_supplies_authoritative_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = validator()
    calls = []

    def worker(command: list[str], data: bytes, policy: object) -> bytes:
        calls.append((command, data))
        return b'{"ok":true,"format":"pdf"}'

    monkeypatch.setattr(module, "_run_bounded_worker", worker)
    result = module.validate_artifact(valid_pdf(), file_name="ok.pdf")
    import hashlib

    assert result.sha256 == hashlib.sha256(valid_pdf()).hexdigest()
    assert calls[0][1] == valid_pdf()
    assert "egp_document_classifier._artifact_validation_worker" in calls[0][0]
