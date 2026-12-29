"""Event-emitting close-check workflow extraction."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from egp_crawler_core.closure_rules import check_winner_closure
from egp_crawler_core.document_collection import DocumentCollectionResult
from egp_crawler_core.invitation_rules import is_preliminary_pricing_status
from egp_db.google_drive import GoogleDriveOAuthConfig
from egp_db.onedrive import OneDriveOAuthConfig
from egp_db.repositories.project_repo import ProjectRecord, SqlProjectRepository
from egp_db.repositories.run_repo import CrawlRunDetail, SqlRunRepository, create_run_repository
from egp_shared_types.enums import ProjectState
from egp_shared_types.project_events import CloseCheckProjectEvent, ProjectStatusUpdateEvent
from egp_worker.browser_downloads import ingest_downloaded_documents
from egp_worker.browser_close_check import crawl_live_close_check
from egp_worker.json_safety import make_json_safe
from egp_worker.project_event_sink import (
    ProjectEventSink,
    create_project_event_sink,
    create_service_backed_project_event_sink_from_repository,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from egp_notifications.dispatcher import NotificationDispatcher


@dataclass(frozen=True, slots=True)
class CloseCheckWorkflowResult:
    run: CrawlRunDetail
    updated_projects: list[ProjectRecord]


REVISITABLE_PROJECT_STATES = [
    ProjectState.DISCOVERED,
    ProjectState.OPEN_INVITATION,
    ProjectState.OPEN_CONSULTING,
    ProjectState.OPEN_PUBLIC_HEARING,
    ProjectState.TOR_DOWNLOADED,
    ProjectState.PRELIM_PRICING_SEEN,
]


def _task_safe_payload(observation: dict[str, object]) -> dict[str, object]:
    safe_payload = make_json_safe(observation)
    if isinstance(safe_payload, dict):
        return safe_payload
    return {"value": safe_payload}


def run_close_check_workflow(
    *,
    tenant_id: str,
    observations: list[dict[str, object]],
    trigger_type: str = "manual",
    database_url: str | None = None,
    run_repository: SqlRunRepository | None = None,
    project_repository: SqlProjectRepository | None = None,
    project_event_sink: ProjectEventSink | None = None,
    notification_dispatcher: NotificationDispatcher | None = None,
    live: bool = False,
    live_projects: list[dict[str, object]] | None = None,
    live_observation_sweep: Callable[[list[dict[str, object]]], list[dict[str, object]]]
    | None = None,
    live_include_documents: bool = True,
    artifact_root: Path | str = Path("artifacts"),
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
) -> CloseCheckWorkflowResult:
    if run_repository is None:
        if database_url is None:
            raise ValueError("database_url is required when repositories are not provided")
        run_repository = create_run_repository(database_url=database_url)
    if project_event_sink is None:
        if project_repository is not None:
            project_event_sink = create_service_backed_project_event_sink_from_repository(
                repository=project_repository,
                notification_dispatcher=notification_dispatcher,
            )
        elif database_url is None:
            raise ValueError("database_url is required when project_event_sink is not provided")
        else:
            project_event_sink = create_project_event_sink(
                database_url=database_url,
                notification_dispatcher=notification_dispatcher,
            )

    resolved_live_projects = list(live_projects or [])
    if live and not resolved_live_projects:
        if project_repository is None:
            if database_url is None:
                raise ValueError("database_url is required when live close-check loads projects")
            project_repository = SqlProjectRepository(
                database_url=database_url,
                bootstrap_schema=False,
            )
        resolved_live_projects = [
            {
                "project_id": project.id,
                "project_name": project.project_name,
                "project_number": project.project_number,
                "organization_name": project.organization_name,
                "project_state": project.project_state.value,
            }
            for project in project_repository.list_projects(
                tenant_id=tenant_id,
                project_states=REVISITABLE_PROJECT_STATES,
                has_invitation_stage_documents=True,
                limit=200,
            ).items
        ]

    resolved_observations = list(observations)
    if not resolved_observations and live and live_observation_sweep is None:
        resolved_observations = list(
            crawl_live_close_check(
                projects=resolved_live_projects,
                include_documents=live_include_documents,
            )
        )
    elif live_observation_sweep is not None and not resolved_observations:
        resolved_observations = list(live_observation_sweep(resolved_live_projects))

    run = run_repository.create_run(tenant_id=tenant_id, trigger_type=trigger_type)
    run_repository.mark_run_started(run.id)
    updated_projects: list[ProjectRecord] = []
    error_count = 0
    run_level_error: str | None = None

    try:
        for observation in resolved_observations:
            safe_observation = _task_safe_payload(observation)
            task = None
            try:
                task = run_repository.create_task(
                    run_id=run.id,
                    task_type="close_check",
                    project_id=str(observation["project_id"]),
                    payload=safe_observation,
                )
                run_repository.mark_task_started(task.id)
                raw_downloaded = observation.get("downloaded_documents")
                downloaded_documents = (
                    raw_downloaded
                    if isinstance(raw_downloaded, DocumentCollectionResult)
                    else list(raw_downloaded or [])
                )
                capture_execution_sink: list[object] = []
                should_ingest_docs = bool(downloaded_documents) or (
                    isinstance(downloaded_documents, DocumentCollectionResult)
                    and downloaded_documents.status in {"failed", "timeout"}
                )
                capture_doc_count: int | None = None
                capture_failed = False
                capture_failure_reason: str | None = None
                capture_promoted = False
                if should_ingest_docs:
                    ingest_downloaded_documents(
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
                        project_id=str(observation["project_id"]),
                        downloaded_documents=downloaded_documents,
                        run_id=run.id,
                        task_id=task.id,
                        origin="close_check",
                        source_status_text=str(observation.get("source_status_text") or ""),
                        raw_snapshot=safe_observation,
                        allow_promotion=True,
                        execution_result_sink=capture_execution_sink,
                    )
                    if capture_execution_sink:
                        execution = capture_execution_sink[-1]
                        capture_doc_count = execution.operation.distinct_stored_document_count
                        capture_promoted = bool(execution.promoted)
                        if execution.operation.status.value == "failed":
                            capture_failed = True
                            capture_failure_reason = (
                                execution.operation.failure_reason or "capture_completion_failed"
                            )
                effective_doc_count = (
                    capture_doc_count
                    if capture_doc_count is not None
                    else len(downloaded_documents)
                )
                source_status_text = str(observation.get("source_status_text") or "")
                if is_preliminary_pricing_status(source_status_text):
                    project = project_event_sink.record_status_update(
                        ProjectStatusUpdateEvent(
                            tenant_id=tenant_id,
                            project_id=str(observation["project_id"]),
                            project_state=ProjectState.PRELIM_PRICING_SEEN,
                            source_status_text=source_status_text,
                            run_id=run.id,
                            raw_snapshot=safe_observation,
                        )
                    )
                    result_json: dict[str, object] = {
                        "project_id": project.id,
                        "next_state": project.project_state.value,
                    }
                    if effective_doc_count:
                        result_json["document_count"] = effective_doc_count
                    if capture_failed:
                        error_count += 1
                        result_json["capture_error"] = capture_failure_reason
                        run_repository.mark_task_finished(
                            task.id, status="failed", result_json=result_json
                        )
                    else:
                        run_repository.mark_task_finished(
                            task.id, status="succeeded", result_json=result_json
                        )
                    updated_projects.append(project)
                    continue
                closed_reason = check_winner_closure(source_status_text)
                if closed_reason is None:
                    if capture_failed:
                        error_count += 1
                        result_json = {
                            "matched": False,
                            "error": capture_failure_reason,
                        }
                        if effective_doc_count:
                            result_json["document_count"] = effective_doc_count
                        run_repository.mark_task_finished(
                            task.id, status="failed", result_json=result_json
                        )
                        continue
                    if capture_promoted and (
                        project_repository is not None or database_url is not None
                    ):
                        refreshed_repo = (
                            project_repository
                            if project_repository is not None
                            else SqlProjectRepository(
                                database_url=str(database_url),
                                bootstrap_schema=False,
                            )
                        )
                        promoted_project = refreshed_repo.get_project(
                            tenant_id=tenant_id,
                            project_id=str(observation["project_id"]),
                        )
                        result_json = {
                            "project_id": str(observation["project_id"]),
                            "next_state": ProjectState.TOR_DOWNLOADED.value,
                            "promoted": True,
                        }
                        if effective_doc_count:
                            result_json["document_count"] = effective_doc_count
                        run_repository.mark_task_finished(
                            task.id, status="succeeded", result_json=result_json
                        )
                        if promoted_project is not None:
                            updated_projects.append(promoted_project)
                        continue
                    result_json = {"matched": False}
                    if effective_doc_count:
                        result_json["document_count"] = effective_doc_count
                    run_repository.mark_task_finished(
                        task.id, status="skipped", result_json=result_json
                    )
                    continue
                project = project_event_sink.record_close_check(
                    CloseCheckProjectEvent(
                        tenant_id=tenant_id,
                        project_id=str(observation["project_id"]),
                        closed_reason=closed_reason,
                        source_status_text=source_status_text,
                        run_id=run.id,
                        raw_snapshot=safe_observation,
                    )
                )
                close_result_json: dict[str, object] = {
                    "project_id": project.id,
                    "next_state": project.project_state.value,
                    **({"document_count": effective_doc_count} if effective_doc_count else {}),
                }
                if capture_failed:
                    error_count += 1
                    close_result_json["capture_error"] = capture_failure_reason
                    run_repository.mark_task_finished(
                        task.id,
                        status="failed",
                        result_json=close_result_json,
                    )
                else:
                    run_repository.mark_task_finished(
                        task.id,
                        status="succeeded",
                        result_json=close_result_json,
                    )
                updated_projects.append(project)
            except Exception as exc:
                error_count += 1
                if task is not None:
                    run_repository.mark_task_finished(
                        task.id,
                        status="failed",
                        result_json={"error": str(exc)},
                    )
                else:
                    run_level_error = str(exc)
    except Exception as exc:
        run_level_error = str(exc)
        run_repository.mark_run_finished(
            run.id,
            status="failed",
            summary_json={
                "updated_projects": len(updated_projects),
                "error": run_level_error,
            },
            error_count=max(1, error_count),
        )
        raise

    summary_json: dict[str, object] = {"updated_projects": len(updated_projects)}
    if run_level_error is not None:
        summary_json["error"] = run_level_error

    run_repository.mark_run_finished(
        run.id,
        status="partial"
        if error_count and updated_projects
        else ("failed" if error_count else "succeeded"),
        summary_json=summary_json,
        error_count=error_count,
    )
    detail = run_repository.get_run_detail(tenant_id=tenant_id, run_id=run.id)
    if detail is None:
        raise KeyError(run.id)
    return CloseCheckWorkflowResult(run=detail, updated_projects=updated_projects)
