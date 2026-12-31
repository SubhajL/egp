"""Worker entrypoint package."""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from egp_observability.logging import RESULT_FRAME_BEGIN, RESULT_FRAME_END
from egp_observability.metrics import record_worker_job
from egp_shared_types.enums import DiscoveryFailureCode
from egp_shared_types.exact_canary import ExactIngestionCanaryTarget

from egp_db.repositories.candidate_attempt_repo import create_candidate_attempt_repository

from .browser_discovery import BrowserDiscoverySettings
from .scheduler import run_scheduled_discovery
from .workflows.close_check import run_close_check_workflow
from .workflows.discover import run_discover_workflow
from .workflows.document_ingest import ingest_document_artifact
from .workflows.timeout_sweep import evaluate_timeout_transition


def _parse_optional_datetime(value: object) -> datetime | None:
    if value in (None, ""):
        return None
    return datetime.fromisoformat(str(value))


def _run_discovery_job(payload: dict[str, object]) -> dict[str, object]:
    return run_worker_job(payload)


def _build_browser_settings(payload: dict[str, object]) -> BrowserDiscoverySettings | None:
    raw_settings = payload.get("browser_settings")
    settings_payload = dict(raw_settings) if isinstance(raw_settings, dict) else {}
    flat_key_map = {
        "browser_cdp_port": "cdp_port",
        "browser_profile_dir": "browser_profile_dir",
        "browser_nav_timeout_ms": "nav_timeout_ms",
        "browser_cloudflare_timeout_ms": "cloudflare_timeout_ms",
        "browser_cloudflare_reload_retries": "cloudflare_reload_retries",
        "browser_cloudflare_operator_wait_timeout_ms": "cloudflare_operator_wait_timeout_ms",
        "browser_search_page_recovery_retries": "search_page_recovery_retries",
        "browser_max_pages_per_keyword": "max_pages_per_keyword",
        "browser_project_detail_timeout_s": "project_detail_timeout_s",
        "browser_chrome_path": "chrome_path",
        "browser_proxy_server": "proxy_server",
        "browser_use_xvfb": "use_xvfb",
        "browser_diagnostics_dir": "diagnostics_dir",
    }
    for payload_key, setting_key in flat_key_map.items():
        if settings_payload.get(payload_key) is not None:
            settings_payload[setting_key] = settings_payload[payload_key]
        if payload.get(payload_key) is not None:
            settings_payload[setting_key] = payload[payload_key]
    # F3: diagnostics_dir may be supplied by the job payload OR by the worker-host
    # `EGP_BROWSER_DIAGNOSTICS_DIR` env var (payload wins). The env path lets an
    # operator activate diagnostics on the residential worker without dispatcher
    # plumbing, so it must survive an otherwise-empty settings payload.
    diagnostics_raw = settings_payload.get("diagnostics_dir")
    if diagnostics_raw is not None:
        diagnostics_raw = str(diagnostics_raw).strip() or None
    if diagnostics_raw is None:
        diagnostics_raw = os.getenv("EGP_BROWSER_DIAGNOSTICS_DIR", "").strip() or None
    if not settings_payload and diagnostics_raw is None:
        return None

    updates: dict[str, object] = {}
    if diagnostics_raw is not None:
        updates["diagnostics_dir"] = Path(str(diagnostics_raw)).expanduser()
    int_fields = {
        "cdp_port",
        "nav_timeout_ms",
        "cloudflare_timeout_ms",
        "cloudflare_reload_retries",
        "cloudflare_operator_wait_timeout_ms",
        "search_page_recovery_retries",
        "max_pages_per_keyword",
    }
    for field in int_fields:
        if settings_payload.get(field) is not None:
            updates[field] = int(settings_payload[field])
    if settings_payload.get("project_detail_timeout_s") is not None:
        updates["project_detail_timeout_s"] = float(settings_payload["project_detail_timeout_s"])
    if settings_payload.get("browser_profile_dir") is not None:
        updates["browser_profile_dir"] = Path(str(settings_payload["browser_profile_dir"]))
    if settings_payload.get("chrome_path") is not None:
        updates["chrome_path"] = str(settings_payload["chrome_path"])
    if settings_payload.get("proxy_server") is not None:
        proxy_value = str(settings_payload["proxy_server"]).strip()
        updates["proxy_server"] = proxy_value or None
    if settings_payload.get("use_xvfb") is not None:
        raw_use_xvfb = settings_payload["use_xvfb"]
        if isinstance(raw_use_xvfb, bool):
            updates["use_xvfb"] = raw_use_xvfb
        else:
            updates["use_xvfb"] = str(raw_use_xvfb).strip().lower() in {"1", "true", "yes", "on"}
    return replace(BrowserDiscoverySettings(), **updates)


def _maybe_report_shadow_parity(payload: dict, result) -> None:
    """Dual-report this crawl as a shadow envelope, when shadow is switched on.

    Gated on `EGP_CRAWLER_AGENT_SHADOW_REPORTING` (default off) AND on the parent
    having supplied this job's claim context. Entirely fail-open: the crawl has
    already succeeded, and a parity observation must never be able to fail it.
    """

    import os

    if os.getenv("EGP_CRAWLER_AGENT_SHADOW_REPORTING", "").strip().lower() not in {
        "1",
        "true",
        "yes",
        "on",
    }:
        return
    job_id = str(payload.get("agent_job_id") or "").strip()
    claim_token = str(payload.get("agent_claim_token") or "").strip()
    if not job_id or not claim_token:
        return
    try:
        from egp_worker.agent_shadow import report_shadow_result

        report_shadow_result(
            job_id=job_id,
            tenant_id=str(payload.get("tenant_id") or ""),
            claim_token=claim_token,
            run_id=str(result.run.run.id),
            keyword=str(payload.get("keyword") or ""),
            projects=list(result.projects),
        )
    except Exception:  # noqa: BLE001 - an observation must never fail a real crawl
        pass


def _artifact_storage_kwargs(payload: dict[str, object]) -> dict[str, str | None]:
    return {
        "artifact_storage_backend": str(payload.get("artifact_storage_backend") or "local"),
        "artifact_bucket": (
            str(payload["artifact_bucket"]) if payload.get("artifact_bucket") is not None else None
        ),
        "artifact_prefix": str(payload.get("artifact_prefix") or ""),
        "supabase_url": (
            str(payload["supabase_url"]) if payload.get("supabase_url") is not None else None
        ),
        "supabase_service_role_key": (
            str(payload["supabase_service_role_key"])
            if payload.get("supabase_service_role_key") is not None
            else None
        ),
    }


def _validate_exact_canary_worker_payload(
    payload: dict[str, object],
    target: ExactIngestionCanaryTarget,
    *,
    browser_settings: BrowserDiscoverySettings | None,
) -> None:
    mismatches: list[str] = []
    if payload.get("tenant_id") != target.tenant_id:
        mismatches.append("tenant_id")
    if payload.get("profile_id") != target.profile_id:
        mismatches.append("profile_id")
    if payload.get("agent_job_id") != target.job_id:
        mismatches.append("agent_job_id")
    if payload.get("keyword") != target.keyword:
        mismatches.append("keyword")
    live = payload.get("live")
    if type(live) is not bool or live is not True:
        mismatches.append("live")
    if payload.get("execution_backend") != "legacy":
        mismatches.append("execution_backend")
    if type(target.live) is not bool or target.live is not True:
        mismatches.append("target_live")
    if target.execution_backend != "legacy":
        mismatches.append("target_execution_backend")
    if type(target.browser_required) is not bool or target.browser_required is not True:
        mismatches.append("browser_required")
    if type(target.max_pages_per_keyword) is not int or target.max_pages_per_keyword != 15:
        mismatches.append("target_max_pages_per_keyword")

    raw_browser_required = payload.get("browser_required")
    if raw_browser_required is not None and (
        type(raw_browser_required) is not bool or raw_browser_required is not True
    ):
        mismatches.append("browser_required")
    raw_browser_settings = payload.get("browser_settings")
    if isinstance(raw_browser_settings, dict):
        nested_browser_required = raw_browser_settings.get("browser_required")
        if nested_browser_required is not None and (
            type(nested_browser_required) is not bool or nested_browser_required is not True
        ):
            mismatches.append("browser_required")

    effective_settings = browser_settings or BrowserDiscoverySettings()
    if (
        type(effective_settings.max_pages_per_keyword) is not int
        or effective_settings.max_pages_per_keyword != target.max_pages_per_keyword
    ):
        mismatches.append("browser_max_pages_per_keyword")
    if (
        not isinstance(effective_settings.chrome_path, str)
        or not effective_settings.chrome_path.strip()
    ):
        mismatches.append("browser_path")
    if mismatches:
        raise ValueError("exact canary target mismatch: " + ", ".join(mismatches))


def run_worker_job(payload: dict[str, object]) -> dict[str, object]:
    command = str(payload.get("command") or "").strip()
    if command == "discover":
        db_url = str(payload["database_url"])
        raw_exact_target = payload.get("exact_canary_target")
        exact_canary_target = (
            ExactIngestionCanaryTarget.from_mapping(raw_exact_target)
            if "exact_canary_target" in payload
            else None
        )
        browser_settings = _build_browser_settings(payload)
        if exact_canary_target is not None:
            _validate_exact_canary_worker_payload(
                payload,
                exact_canary_target,
                browser_settings=browser_settings,
            )
        result = run_discover_workflow(
            database_url=db_url,
            tenant_id=str(payload["tenant_id"]),
            candidate_attempt_repo=create_candidate_attempt_repository(database_url=db_url),
            run_id=(str(payload["run_id"]) if payload.get("run_id") is not None else None),
            profile_id=(
                str(payload["profile_id"]) if payload.get("profile_id") is not None else None
            ),
            keyword=str(payload.get("keyword") or ""),
            discovered_projects=list(payload.get("discovered_projects") or []),
            trigger_type=str(payload.get("trigger_type") or "manual"),
            live=bool(payload.get("live", False)),
            exact_canary_target=exact_canary_target,
            profile=(str(payload["profile"]) if payload.get("profile") is not None else None),
            browser_settings=browser_settings,
            live_include_documents=bool(payload.get("live_include_documents", True)),
            artifact_root=Path(str(payload.get("artifact_root") or "artifacts")),
            **_artifact_storage_kwargs(payload),
            storage_credentials_secret=(
                str(payload["storage_credentials_secret"])
                if payload.get("storage_credentials_secret") is not None
                else None
            ),
        )
        _maybe_report_shadow_parity(payload, result)
        response = {
            "command": command,
            "run_id": result.run.run.id,
            "run_status": result.run.run.status,
            "project_count": len(result.projects),
            "project_ids": [project.id for project in result.projects],
        }
        summary = getattr(result.run.run, "summary_json", None)
        if isinstance(summary, dict):
            if exact_canary_target is not None and "canary_proof" in summary:
                response["canary_proof"] = summary["canary_proof"]
            error = str(summary.get("error") or "").strip()
            if error:
                response["error"] = error
            failure_code = str(summary.get("failure_code") or "").strip()
            if failure_code:
                response["failure_code"] = failure_code
        if str(response["run_status"]) == "failed" and "failure_code" not in response:
            response["failure_code"] = DiscoveryFailureCode.WORKER_REPORTED_FAILURE
        if payload.get("profile_id") is not None:
            response["profile_id"] = str(payload["profile_id"])
        return response
    if command == "close_check":
        result = run_close_check_workflow(
            database_url=str(payload["database_url"]),
            tenant_id=str(payload["tenant_id"]),
            observations=list(payload.get("observations") or []),
            trigger_type=str(payload.get("trigger_type") or "manual"),
            live=bool(payload.get("live", False)),
            live_include_documents=bool(payload.get("live_include_documents", True)),
            artifact_root=Path(str(payload.get("artifact_root") or "artifacts")),
            **_artifact_storage_kwargs(payload),
            storage_credentials_secret=(
                str(payload["storage_credentials_secret"])
                if payload.get("storage_credentials_secret") is not None
                else None
            ),
        )
        return {
            "command": command,
            "run_id": result.run.run.id,
            "run_status": result.run.run.status,
            "updated_project_count": len(result.updated_projects),
            "updated_project_ids": [project.id for project in result.updated_projects],
        }
    if command == "document_ingest":
        file_bytes = bytes.fromhex(str(payload["file_bytes_hex"]))
        result = ingest_document_artifact(
            artifact_root=str(payload["artifact_root"]),
            database_url=str(payload["database_url"]),
            **_artifact_storage_kwargs(payload),
            storage_credentials_secret=(
                str(payload["storage_credentials_secret"])
                if payload.get("storage_credentials_secret") is not None
                else None
            ),
            tenant_id=str(payload["tenant_id"]),
            project_id=str(payload["project_id"]),
            file_name=str(payload["file_name"]),
            file_bytes=file_bytes,
            source_label=str(payload.get("source_label") or ""),
            source_status_text=str(payload.get("source_status_text") or ""),
            source_page_text=str(payload.get("source_page_text") or ""),
            project_state=(
                str(payload["project_state"]) if payload.get("project_state") is not None else None
            ),
            parent_section_label=str(payload.get("parent_section_label") or ""),
            source_target_key=str(payload.get("source_target_key") or ""),
            observed_phase_context=str(payload.get("observed_phase_context") or "unknown"),
            original_file_name=str(payload.get("original_file_name") or ""),
        )
        return {
            "command": command,
            "created": result.created,
            "document_id": result.document.id,
            "document_type": result.document.document_type.value,
            "document_phase": result.document.document_phase.value,
            "diff_count": len(result.diff_records),
        }
    if command == "timeout_evaluate":
        transition = evaluate_timeout_transition(
            procurement_type=payload.get("procurement_type"),
            project_state=str(payload["project_state"]),
            last_changed_at=_parse_optional_datetime(payload.get("last_changed_at")),
            now=_parse_optional_datetime(payload.get("now")),
        )
        return {
            "command": command,
            "transition": (
                {
                    "project_state": transition["project_state"].value,
                    "closed_reason": transition["closed_reason"].value,
                }
                if transition is not None
                else None
            ),
        }
    if command == "run_scheduled_discovery":
        database_url = str(payload["database_url"])
        result = run_scheduled_discovery(
            database_url=database_url,
            job_runner=lambda job: _run_discovery_job(
                {
                    "command": "discover",
                    "database_url": database_url,
                    **job,
                }
            ),
        )
        return {
            "command": command,
            "due_job_count": int(result["due_job_count"]),
            "executed_job_count": int(result["executed_job_count"]),
        }
    raise ValueError(f"Unsupported worker command: {command}")


def _emit_framed_result(result: dict[str, object]) -> None:
    print(RESULT_FRAME_BEGIN)
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    print(RESULT_FRAME_END)


def main(stdin_text: str | None = None) -> None:
    logging.basicConfig(level=logging.INFO)
    raw_input = stdin_text if stdin_text is not None else sys.stdin.read()
    payload = json.loads(raw_input) if raw_input.strip() else {"command": "noop"}
    command = str(payload.get("command") or "noop").strip() or "noop"
    started_at = time.perf_counter()
    if payload.get("command") == "noop":
        record_worker_job(
            command=command,
            outcome="success",
            duration_seconds=time.perf_counter() - started_at,
        )
        print(json.dumps({"service": "worker", "status": "idle"}, sort_keys=True))
        return
    try:
        result = run_worker_job(payload)
    except PermissionError as exc:
        record_worker_job(
            command=command,
            outcome="entitlement_denied",
            duration_seconds=time.perf_counter() - started_at,
        )
        print(
            json.dumps(
                {"error_type": "entitlement_denied", "detail": str(exc)},
                ensure_ascii=False,
                sort_keys=True,
            ),
            file=sys.stderr,
        )
        raise SystemExit(1) from exc
    except Exception:
        record_worker_job(
            command=command,
            outcome="error",
            duration_seconds=time.perf_counter() - started_at,
        )
        raise
    if command == "discover" and str(result.get("run_status") or "") == "failed":
        record_worker_job(
            command=command,
            outcome="failed",
            duration_seconds=time.perf_counter() - started_at,
        )
        _emit_framed_result(result)
        raise SystemExit(1)
    record_worker_job(
        command=command,
        outcome="success",
        duration_seconds=time.perf_counter() - started_at,
    )
    if command == "discover":
        _emit_framed_result(result)
    else:
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
