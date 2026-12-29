from __future__ import annotations

from datetime import date, timedelta
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
from egp_db.repositories.billing_repo import create_billing_repository
from egp_db.repositories.document_capture_attempt_repo import (
    SqlDocumentCaptureAttemptRepository,
)
from egp_db.repositories.profile_repo import create_profile_repository
from egp_db.repositories.project_repo import (
    SqlProjectRepository,
    build_project_upsert_record,
)
from sqlalchemy import text

from egp_shared_types.enums import (
    DiscoveryFailureCode,
    DocumentCaptureAttemptStatus,
    ProcurementType,
    ProjectState,
)
from egp_shared_types.exact_canary import ExactIngestionCanaryTarget
from tests.support.artifact_fixtures import valid_pdf as _valid_pdf_bytes
from egp_worker.browser_discovery import (
    BrowserDiscoverySettings,
    LiveDiscoveryPartialError,
    SearchPageStateError,
)
from egp_worker.main import main as worker_main
from egp_worker.main import run_worker_job
from egp_worker.scheduler import build_scheduled_discovery_jobs, run_scheduled_discovery
from egp_worker.workflows.discover import run_discover_workflow
from egp_worker.workflows.close_check import run_close_check_workflow

TENANT_ID = "11111111-1111-1111-1111-111111111111"


class FakeRunRepository:
    def __init__(self) -> None:
        self.tasks: list[dict[str, object]] = []
        self.started_run_id: str | None = None
        self.created_profile_id: str | None = None
        self.created_run_id: str | None = None
        self.finished_status: str | None = None
        self.finished_summary: dict[str, object] | None = None
        self.finished_error_count: int | None = None
        self.summary_updates: list[dict[str, object] | None] = []
        self._runs: dict[str, SimpleNamespace] = {}

    def create_run(
        self,
        *,
        tenant_id: str,
        trigger_type: str,
        profile_id: str | None = None,
        run_id: str | None = None,
    ):
        self.created_profile_id = profile_id
        created_run = SimpleNamespace(
            id=run_id or "run-1",
            tenant_id=tenant_id,
            trigger_type=trigger_type,
            profile_id=profile_id,
        )
        self.created_run_id = created_run.id
        self._runs[created_run.id] = created_run
        return created_run

    def mark_run_started(self, run_id: str):
        self.started_run_id = run_id
        return self._runs.get(run_id) or SimpleNamespace(
            id=run_id,
            tenant_id=TENANT_ID,
            trigger_type="manual",
            profile_id=self.created_profile_id,
        )

    def update_run_summary(self, run_id: str, summary_json: dict[str, object]) -> None:
        self.summary_updates.append(summary_json)

    def create_task(
        self,
        *,
        run_id: str,
        task_type: str,
        keyword: str | None = None,
        project_id: str | None = None,
        payload: dict[str, object],
    ):
        task = SimpleNamespace(id=f"task-{len(self.tasks) + 1}", run_id=run_id)
        self.tasks.append(
            {
                "id": task.id,
                "task_type": task_type,
                "keyword": keyword,
                "project_id": project_id,
                "payload": payload,
                "status": "created",
            }
        )
        return task

    def mark_task_started(self, task_id: str) -> None:
        for task in self.tasks:
            if task["id"] == task_id:
                task["status"] = "started"
                return
        raise KeyError(task_id)

    def mark_task_finished(
        self, task_id: str, *, status: str, result_json: dict[str, object]
    ) -> None:
        for task in self.tasks:
            if task["id"] == task_id:
                task["status"] = status
                task["result_json"] = result_json
                return
        raise KeyError(task_id)

    def mark_run_finished(
        self,
        run_id: str,
        *,
        status: str,
        summary_json: dict[str, object],
        error_count: int,
    ) -> None:
        self.finished_status = status
        self.finished_summary = summary_json
        self.finished_error_count = error_count

    def get_run_detail(self, *, tenant_id: str, run_id: str):
        return SimpleNamespace(
            run=SimpleNamespace(
                id=run_id, tenant_id=tenant_id, status=self.finished_status
            ),
            tasks=[
                SimpleNamespace(
                    task_type=str(task["task_type"]),
                    keyword=str(task["keyword"]),
                    status=str(task["status"]),
                    result_json=task.get("result_json") or {},
                )
                for task in self.tasks
            ],
        )


class FakeProjectEventSink:
    def __init__(self) -> None:
        self.discovery_events: list[object] = []

    def record_discovery(self, event):
        self.discovery_events.append(event)
        return SimpleNamespace(
            id=f"project-{len(self.discovery_events)}",
            project_state=event.project_state,
        )


class FakeCloseProjectRepository:
    def __init__(self) -> None:
        self.requested_project_states = None
        self.requested_has_invitation_stage_documents = None

    def list_projects(
        self,
        *,
        tenant_id: str,
        project_states=None,
        has_invitation_stage_documents=None,
        **kwargs,
    ):
        self.requested_project_states = project_states
        self.requested_has_invitation_stage_documents = has_invitation_stage_documents
        return SimpleNamespace(
            items=[
                SimpleNamespace(
                    id="project-1",
                    project_name="ประกวดราคาจัดซื้อระบบเครือข่าย",
                    project_number="EGP-2026-4001",
                    organization_name="กรมตัวอย่าง",
                    project_state=ProjectState.OPEN_INVITATION,
                )
            ]
        )


class FakeAdminRepository:
    def list_active_tenants(self):
        return [SimpleNamespace(id=TENANT_ID)]

    def get_tenant_settings(self, *, tenant_id: str):
        return SimpleNamespace(crawl_interval_hours=24)


class FakeProfileRepository:
    def __init__(self) -> None:
        self.active_keyword_calls = 0
        self.profile_list_calls = 0

    def list_profiles_with_keywords(self, *, tenant_id: str):
        self.profile_list_calls += 1
        return [
            SimpleNamespace(
                profile=SimpleNamespace(
                    id="profile-1",
                    profile_type="tor",
                    enabled_by_user=True,
                    is_active=True,
                    created_at="2026-04-01T00:00:00+00:00",
                ),
                keywords=[
                    SimpleNamespace(keyword="analytics"),
                    SimpleNamespace(keyword="cloud"),
                ],
            )
        ]

    def list_active_keywords(self, *, tenant_id: str):
        self.active_keyword_calls += 1
        return ["analytics", "cloud"]


class FakeScheduledRunRepository:
    def list_runs(self, *, tenant_id: str, limit: int = 50, offset: int = 0):
        return SimpleNamespace(items=[])


class FakeBillingRepository:
    def __init__(self, subscriptions_by_tenant: dict[str, list[object]]) -> None:
        self._subscriptions_by_tenant = subscriptions_by_tenant
        self.subscription_calls = 0

    def list_subscriptions_for_tenant(self, *, tenant_id: str):
        self.subscription_calls += 1
        return list(self._subscriptions_by_tenant.get(tenant_id, []))


def _seed_subscription(
    *,
    database_url: str,
    plan_code: str,
    keyword_limit: int,
    billing_period_start: date,
    billing_period_end: date,
) -> None:
    repository = create_billing_repository(
        database_url=database_url, bootstrap_schema=True
    )
    now = "2026-04-08T00:00:00+00:00"
    with repository._engine.begin() as connection:
        connection.execute(
            text(
                """
                INSERT INTO billing_records (
                    id,
                    tenant_id,
                    record_number,
                    plan_code,
                    status,
                    billing_period_start,
                    billing_period_end,
                    currency,
                    amount_due,
                    created_at,
                    updated_at
                ) VALUES (
                    'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa',
                    :tenant_id,
                    'INV-WORKER',
                    :plan_code,
                    'paid',
                    :billing_period_start,
                    :billing_period_end,
                    'THB',
                    '0.00',
                    :now,
                    :now
                )
                """
            ),
            {
                "tenant_id": TENANT_ID,
                "plan_code": plan_code,
                "billing_period_start": billing_period_start.isoformat(),
                "billing_period_end": billing_period_end.isoformat(),
                "now": now,
            },
        )
        connection.execute(
            text(
                """
                INSERT INTO billing_subscriptions (
                    id,
                    tenant_id,
                    billing_record_id,
                    plan_code,
                    status,
                    billing_period_start,
                    billing_period_end,
                    keyword_limit,
                    activated_at,
                    created_at,
                    updated_at
                ) VALUES (
                    'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb',
                    :tenant_id,
                    'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa',
                    :plan_code,
                    'active',
                    :billing_period_start,
                    :billing_period_end,
                    :keyword_limit,
                    :now,
                    :now,
                    :now
                )
                """
            ),
            {
                "tenant_id": TENANT_ID,
                "plan_code": plan_code,
                "billing_period_start": billing_period_start.isoformat(),
                "billing_period_end": billing_period_end.isoformat(),
                "keyword_limit": keyword_limit,
                "now": now,
            },
        )


def _seed_profile(
    *,
    database_url: str,
    keywords: list[str],
    is_active: bool = True,
    enabled_by_user: bool | None = None,
    name: str = "Watchlist",
) -> str:
    repository = create_profile_repository(
        database_url=database_url, bootstrap_schema=True
    )
    detail = repository.create_profile(
        tenant_id=TENANT_ID,
        name=name,
        profile_type="custom",
        is_active=is_active,
        enabled_by_user=enabled_by_user,
        max_pages_per_keyword=15,
        close_consulting_after_days=30,
        close_stale_after_days=45,
        keywords=keywords,
    )
    return detail.profile.id


def _seed_backfill_project(
    *,
    database_url: str,
    project_number: str,
) -> None:
    repository = SqlProjectRepository(database_url=database_url, bootstrap_schema=True)
    repository.upsert_project(
        build_project_upsert_record(
            tenant_id=TENANT_ID,
            project_number=project_number,
            search_name=f"search {project_number}",
            detail_name=f"detail {project_number}",
            project_name=f"project {project_number}",
            organization_name="กรมตัวอย่าง",
            proposal_submission_date="2026-06-08",
            budget_amount="1500000.00",
            procurement_type=ProcurementType.SERVICES,
            project_state=ProjectState.OPEN_INVITATION,
        ),
        source_status_text="หนังสือเชิญชวน/ประกาศเชิญชวน",
    )


def test_run_discover_workflow_denies_without_active_subscription(tmp_path) -> None:
    database_url = f"sqlite+pysqlite:///{tmp_path / 'worker-denied.sqlite3'}"
    run_repository = FakeRunRepository()
    sink = FakeProjectEventSink()
    _seed_profile(database_url=database_url, keywords=["analytics"])

    with pytest.raises(PermissionError, match="active subscription required for runs"):
        run_discover_workflow(
            database_url=database_url,
            tenant_id=TENANT_ID,
            keyword="analytics",
            discovered_projects=[],
            run_repository=run_repository,
            project_event_sink=sink,
        )

    assert run_repository.tasks == []
    assert run_repository.finished_status is None
    assert sink.discovery_events == []


def test_run_worker_job_discover_denies_when_keyword_not_entitled(tmp_path) -> None:
    database_url = f"sqlite+pysqlite:///{tmp_path / 'worker-not-entitled.sqlite3'}"
    today = date.today()
    _seed_subscription(
        database_url=database_url,
        plan_code="monthly_membership",
        keyword_limit=5,
        billing_period_start=today - timedelta(days=1),
        billing_period_end=today + timedelta(days=29),
    )
    _seed_profile(database_url=database_url, keywords=["analytics"])

    with pytest.raises(
        PermissionError, match="discover keyword is not entitled for tenant"
    ):
        run_worker_job(
            {
                "command": "discover",
                "database_url": database_url,
                "tenant_id": TENANT_ID,
                "keyword": "cloud",
                "discovered_projects": [],
            }
        )


def test_live_discovery_rejects_stale_paused_profile_job(tmp_path) -> None:
    database_url = f"sqlite+pysqlite:///{tmp_path / 'worker-paused-profile.sqlite3'}"
    today = date.today()
    _seed_subscription(
        database_url=database_url,
        plan_code="monthly_membership",
        keyword_limit=5,
        billing_period_start=today - timedelta(days=1),
        billing_period_end=today + timedelta(days=29),
    )
    _seed_profile(
        database_url=database_url,
        name="Running group",
        keywords=["analytics"],
        enabled_by_user=True,
    )
    paused_profile_id = _seed_profile(
        database_url=database_url,
        name="Paused group",
        keywords=["analytics"],
        is_active=False,
        enabled_by_user=False,
    )

    with pytest.raises(
        PermissionError,
        match="discover profile keyword is not entitled for tenant",
    ):
        run_worker_job(
            {
                "command": "discover",
                "database_url": database_url,
                "tenant_id": TENANT_ID,
                "profile_id": paused_profile_id,
                "profile": "custom",
                "keyword": "analytics",
                "discovered_projects": [],
            }
        )


def test_run_worker_job_backfill_allows_existing_project_number_and_records_no_documents(
    tmp_path,
) -> None:
    database_url = f"sqlite+pysqlite:///{tmp_path / 'worker-backfill-no-docs.sqlite3'}"
    project_number = "69049163846"
    today = date.today()
    _seed_subscription(
        database_url=database_url,
        plan_code="monthly_membership",
        keyword_limit=5,
        billing_period_start=today - timedelta(days=1),
        billing_period_end=today + timedelta(days=29),
    )
    _seed_profile(database_url=database_url, keywords=["analytics"])
    _seed_backfill_project(database_url=database_url, project_number=project_number)
    capture_repository = SqlDocumentCaptureAttemptRepository(
        database_url=database_url,
        bootstrap_schema=True,
    )

    result = run_worker_job(
        {
            "command": "discover",
            "database_url": database_url,
            "artifact_root": str(tmp_path / "artifacts"),
            "tenant_id": TENANT_ID,
            "keyword": project_number,
            "trigger_type": "backfill",
            "discovered_projects": [
                {
                    "project_number": project_number,
                    "search_name": "ระบบข้อมูลกลาง",
                    "detail_name": "โครงการระบบข้อมูลกลาง",
                    "project_name": "โครงการระบบข้อมูลกลาง",
                    "organization_name": "กรมตัวอย่าง",
                    "proposal_submission_date": "2026-06-08",
                    "budget_amount": "1500000.00",
                    "project_state": ProjectState.OPEN_INVITATION.value,
                    "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
                    "downloaded_documents": [],
                    "document_collection_status": "no_documents",
                    "document_collection_reason": "document_collection_empty",
                }
            ],
        }
    )

    latest_attempt = capture_repository.get_latest_attempt_for_project(
        tenant_id=TENANT_ID,
        project_number=project_number,
    )
    assert result["run_status"] == "succeeded"
    assert latest_attempt is not None
    assert latest_attempt.status is DocumentCaptureAttemptStatus.NO_DOCUMENTS
    assert latest_attempt.doc_count == 0
    assert latest_attempt.run_id == result["run_id"]


def test_run_worker_job_backfill_records_success_doc_count(tmp_path) -> None:
    database_url = f"sqlite+pysqlite:///{tmp_path / 'worker-backfill-success.sqlite3'}"
    project_number = "69049163847"
    today = date.today()
    _seed_subscription(
        database_url=database_url,
        plan_code="monthly_membership",
        keyword_limit=5,
        billing_period_start=today - timedelta(days=1),
        billing_period_end=today + timedelta(days=29),
    )
    _seed_profile(database_url=database_url, keywords=["analytics"])
    _seed_backfill_project(database_url=database_url, project_number=project_number)
    capture_repository = SqlDocumentCaptureAttemptRepository(
        database_url=database_url,
        bootstrap_schema=True,
    )

    result = run_worker_job(
        {
            "command": "discover",
            "database_url": database_url,
            "artifact_root": str(tmp_path / "artifacts"),
            "tenant_id": TENANT_ID,
            "keyword": project_number,
            "trigger_type": "backfill",
            "discovered_projects": [
                {
                    "project_number": project_number,
                    "search_name": "ระบบข้อมูลกลาง",
                    "detail_name": "โครงการระบบข้อมูลกลาง",
                    "project_name": "โครงการระบบข้อมูลกลาง",
                    "organization_name": "กรมตัวอย่าง",
                    "proposal_submission_date": "2026-06-08",
                    "budget_amount": "1500000.00",
                    "project_state": ProjectState.OPEN_INVITATION.value,
                    "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
                    "downloaded_documents": [
                        {
                            "file_name": "invite.pdf",
                            "file_bytes": _valid_pdf_bytes("invite"),
                            "source_label": "ประกาศเชิญชวน",
                            "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
                            "source_page_text": "",
                            "project_state": ProjectState.OPEN_INVITATION.value,
                        }
                    ],
                    "document_collection_status": "succeeded",
                }
            ],
        }
    )

    latest_attempt = capture_repository.get_latest_attempt_for_project(
        tenant_id=TENANT_ID,
        project_number=project_number,
    )
    assert result["run_status"] == "succeeded"
    assert latest_attempt is not None
    assert latest_attempt.status is DocumentCaptureAttemptStatus.SUCCEEDED
    assert latest_attempt.doc_count == 1


def test_exact_canary_records_run_linked_successful_document_capture(tmp_path) -> None:
    database_url = f"sqlite+pysqlite:///{tmp_path / 'exact-canary-capture.sqlite3'}"
    keyword = "analytics"
    project_number = "69049163848"
    today = date.today()
    _seed_subscription(
        database_url=database_url,
        plan_code="monthly_membership",
        keyword_limit=5,
        billing_period_start=today - timedelta(days=1),
        billing_period_end=today + timedelta(days=29),
    )
    profile_id = _seed_profile(database_url=database_url, keywords=[keyword])
    target = ExactIngestionCanaryTarget.from_mapping(
        {
            "contract_version": 1,
            "kind": "exact_ingestion_canary",
            "tenant_id": TENANT_ID,
            "job_id": "22222222-2222-2222-2222-222222222222",
            "profile_id": profile_id,
            "keyword": keyword,
            "live": True,
            "execution_backend": "legacy",
            "browser_required": True,
            "max_pages_per_keyword": 15,
        }
    )

    result = run_discover_workflow(
        tenant_id=TENANT_ID,
        profile_id=profile_id,
        keyword=keyword,
        discovered_projects=[],
        trigger_type="manual",
        database_url=database_url,
        live=True,
        exact_canary_target=target,
        live_discovery=lambda _keyword: [
            {
                "keyword": keyword,
                "page_number": 2,
                "project_number": project_number,
                "search_name": "ระบบข้อมูลกลาง",
                "detail_name": "โครงการระบบข้อมูลกลาง",
                "project_name": "โครงการระบบข้อมูลกลาง",
                "organization_name": "กรมตัวอย่าง",
                "proposal_submission_date": "2026-06-08",
                "budget_amount": "1500000.00",
                "project_state": ProjectState.OPEN_INVITATION.value,
                "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
                "downloaded_documents": [
                    {
                        "file_name": "invite.pdf",
                        "file_bytes": _valid_pdf_bytes("invite"),
                        "source_label": "ประกาศเชิญชวน",
                        "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
                        "source_page_text": "",
                        "project_state": ProjectState.OPEN_INVITATION.value,
                    }
                ],
                "document_collection_status": "succeeded",
            }
        ],
        artifact_root=tmp_path / "artifacts",
    )
    capture_repository = SqlDocumentCaptureAttemptRepository(
        database_url=database_url,
        bootstrap_schema=False,
    )

    latest_attempt = capture_repository.get_latest_attempt_for_project(
        tenant_id=TENANT_ID,
        project_number=project_number,
    )
    assert latest_attempt is not None
    assert latest_attempt.status is DocumentCaptureAttemptStatus.SUCCEEDED
    assert latest_attempt.doc_count == 1
    assert latest_attempt.run_id == result.run.run.id
    with capture_repository._engine.connect() as connection:
        correlated = (
            connection.execute(
                text(
                    """
                    SELECT
                        a.candidate_key,
                        a.project_id,
                        a.page_number,
                        d.id AS document_id,
                        d.storage_key,
                        d.sha256,
                        d.size_bytes
                    FROM discovery_candidate_attempts AS a
                    JOIN documents AS d
                      ON d.tenant_id = a.tenant_id
                     AND d.project_id = a.project_id
                    WHERE a.tenant_id = :tenant_id
                      AND a.run_id = :run_id
                      AND a.candidate_status = 'persisted'
                      AND a.page_number >= 2
                    """
                ),
                {"tenant_id": TENANT_ID, "run_id": result.run.run.id},
            )
            .mappings()
            .one()
        )

    evidence = result.run.run.summary_json["canary_ingestion_evidence"]
    assert set(evidence) == {
        "contract_version",
        "candidate_key",
        "project_id",
        "page_number",
        "capture_attempt_id",
        "artifacts",
    }
    assert evidence == {
        "contract_version": 1,
        "candidate_key": correlated["candidate_key"],
        "project_id": correlated["project_id"],
        "page_number": 2,
        "capture_attempt_id": latest_attempt.id,
        "artifacts": [
            {
                "document_id": correlated["document_id"],
                "storage_key": correlated["storage_key"],
                "sha256": correlated["sha256"],
                "size_bytes": correlated["size_bytes"],
            }
        ],
    }


def test_exact_canary_fails_closed_without_ingestion_custody(
    monkeypatch, tmp_path
) -> None:
    database_url = f"sqlite+pysqlite:///{tmp_path / 'exact-canary-no-custody.sqlite3'}"
    keyword = "analytics"
    today = date.today()
    _seed_subscription(
        database_url=database_url,
        plan_code="monthly_membership",
        keyword_limit=5,
        billing_period_start=today - timedelta(days=1),
        billing_period_end=today + timedelta(days=29),
    )
    profile_id = _seed_profile(database_url=database_url, keywords=[keyword])
    target = ExactIngestionCanaryTarget.from_mapping(
        {
            "contract_version": 1,
            "kind": "exact_ingestion_canary",
            "tenant_id": TENANT_ID,
            "job_id": "23232323-2323-2323-2323-232323232323",
            "profile_id": profile_id,
            "keyword": keyword,
            "live": True,
            "execution_backend": "legacy",
            "browser_required": True,
            "max_pages_per_keyword": 15,
        }
    )

    def fake_crawl_live_discovery(**kwargs) -> list[object]:
        progress_callback = kwargs["progress_callback"]
        candidate_callback = kwargs["candidate_callback"]
        project_callback = kwargs["project_callback"]
        progress_callback({"stage": "browser_session_started"})
        for page_number in range(1, 6):
            progress_callback(
                {
                    "stage": "page_scan_finished",
                    "keyword": keyword,
                    "page_num": page_number,
                    "max_pages_per_keyword": 15,
                }
            )
            if page_number == 2:
                candidate_key = candidate_callback(
                    {
                        "keyword": keyword,
                        "page_number": page_number,
                        "eligible_ordinal": 0,
                        "project_number": "69049163849",
                        "project_name": "ระบบข้อมูลกลางไม่มีเอกสาร",
                        "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
                        "row_marker": {
                            "organization_name": "กรมตัวอย่าง",
                            "budget_text": "1,500,000.00",
                            "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
                        },
                    }
                )
                project_callback(
                    {
                        "candidate_key": candidate_key,
                        "keyword": keyword,
                        "page_number": page_number,
                        "project_number": "69049163849",
                        "search_name": "ระบบข้อมูลกลางไม่มีเอกสาร",
                        "detail_name": "โครงการระบบข้อมูลกลางไม่มีเอกสาร",
                        "project_name": "โครงการระบบข้อมูลกลางไม่มีเอกสาร",
                        "organization_name": "กรมตัวอย่าง",
                        "proposal_submission_date": "2026-06-08",
                        "budget_amount": "1500000.00",
                        "project_state": ProjectState.OPEN_INVITATION.value,
                        "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
                        "downloaded_documents": [],
                        "document_collection_status": "no_documents",
                    }
                )
        progress_callback(
            {
                "stage": "pagination_terminal",
                "keyword": keyword,
                "page_num": 5,
                "max_pages_per_keyword": 15,
                "pagination_outcome": "next_control_absent",
            }
        )
        return []

    monkeypatch.setattr(
        "egp_worker.workflows.discover.crawl_live_discovery",
        fake_crawl_live_discovery,
    )

    result = run_discover_workflow(
        tenant_id=TENANT_ID,
        profile_id=profile_id,
        keyword=keyword,
        discovered_projects=[],
        trigger_type="manual",
        database_url=database_url,
        live=True,
        exact_canary_target=target,
        live_include_documents=True,
        artifact_root=tmp_path / "artifacts",
    )

    summary = result.run.run.summary_json
    assert summary["canary_proof"]["later_page_persisted"] is True
    assert "canary_ingestion_evidence" not in summary
    assert result.run.run.status == "failed"
    assert summary["failure_code"] == DiscoveryFailureCode.CANARY_PROOF_INVALID
    assert summary["error"] == "canary_ingestion_evidence_missing"
    assert result.run.run.error_count == 1


def test_run_worker_job_discover_allows_active_free_trial_entitled_keyword(
    tmp_path,
) -> None:
    database_url = f"sqlite+pysqlite:///{tmp_path / 'worker-trial.sqlite3'}"
    today = date.today()
    _seed_subscription(
        database_url=database_url,
        plan_code="free_trial",
        keyword_limit=1,
        billing_period_start=today - timedelta(days=1),
        billing_period_end=today + timedelta(days=5),
    )
    _seed_profile(database_url=database_url, keywords=["analytics"])

    result = run_worker_job(
        {
            "command": "discover",
            "database_url": database_url,
            "tenant_id": TENANT_ID,
            "keyword": "analytics",
            "discovered_projects": [
                {
                    "project_number": "EGP-2026-5010",
                    "search_name": "ระบบข้อมูลกลาง",
                    "detail_name": "โครงการระบบข้อมูลกลาง",
                    "project_name": "โครงการระบบข้อมูลกลาง",
                    "organization_name": "กรมตัวอย่าง",
                    "proposal_submission_date": "2026-05-01",
                    "budget_amount": "1500000.00",
                    "project_state": ProjectState.OPEN_INVITATION.value,
                    "source_status_text": "ประกาศเชิญชวน",
                }
            ],
        }
    )

    assert result["command"] == "discover"
    assert result["run_status"] == "succeeded"
    assert result["project_count"] == 1


def test_run_discover_workflow_reuses_authorization_snapshot_for_discovered_projects(
    monkeypatch,
) -> None:
    billing_repository = FakeBillingRepository(
        {
            TENANT_ID: [
                SimpleNamespace(
                    subscription_status=SimpleNamespace(value="active"),
                    keyword_limit=5,
                )
            ]
        }
    )
    profile_repository = FakeProfileRepository()

    monkeypatch.setattr(
        "egp_worker.workflows.discover.create_billing_repository",
        lambda **kwargs: billing_repository,
    )
    monkeypatch.setattr(
        "egp_worker.workflows.discover.create_profile_repository",
        lambda **kwargs: profile_repository,
    )

    run_discover_workflow(
        database_url="sqlite+pysqlite:///unused.sqlite3",
        tenant_id=TENANT_ID,
        keyword="analytics",
        discovered_projects=[
            {
                "project_number": "EGP-2026-5010",
                "project_name": "โครงการระบบข้อมูลกลาง A",
                "organization_name": "กรมตัวอย่าง",
            },
            {
                "project_number": "EGP-2026-5011",
                "project_name": "โครงการระบบข้อมูลกลาง B",
                "organization_name": "กรมตัวอย่าง",
            },
        ],
        run_repository=FakeRunRepository(),
        project_event_sink=FakeProjectEventSink(),
    )

    assert billing_repository.subscription_calls == 1
    assert profile_repository.profile_list_calls == 1
    assert profile_repository.active_keyword_calls == 0


def test_run_discover_workflow_denies_per_project_keyword_outside_entitlement(
    tmp_path,
) -> None:
    database_url = (
        f"sqlite+pysqlite:///{tmp_path / 'worker-per-project-keyword.sqlite3'}"
    )
    today = date.today()
    _seed_subscription(
        database_url=database_url,
        plan_code="free_trial",
        keyword_limit=1,
        billing_period_start=today - timedelta(days=1),
        billing_period_end=today + timedelta(days=5),
    )
    _seed_profile(database_url=database_url, keywords=["analytics"])

    with pytest.raises(
        PermissionError, match="discover keyword is not entitled for tenant"
    ):
        run_discover_workflow(
            database_url=database_url,
            tenant_id=TENANT_ID,
            keyword="analytics",
            discovered_projects=[
                {
                    "keyword": "cloud",
                    "project_number": "EGP-2026-5011",
                    "search_name": "ระบบข้อมูลกลาง",
                    "detail_name": "โครงการระบบข้อมูลกลาง",
                    "project_name": "โครงการระบบข้อมูลกลาง",
                    "organization_name": "กรมตัวอย่าง",
                    "proposal_submission_date": "2026-05-01",
                    "budget_amount": "1500000.00",
                    "project_state": ProjectState.OPEN_INVITATION.value,
                    "source_status_text": "ประกาศเชิญชวน",
                }
            ],
        )


def test_run_discover_workflow_uses_live_discovery_source_when_projects_missing() -> (
    None
):
    run_repository = FakeRunRepository()
    sink = FakeProjectEventSink()
    crawled_keywords: list[str] = []

    def crawl(keyword: str) -> list[dict[str, object]]:
        crawled_keywords.append(keyword)
        return [
            {
                "keyword": keyword,
                "project_name": f"ประกวดราคา {keyword}",
                "organization_name": "กรมตัวอย่าง",
                "search_name": f"ค้นหา {keyword}",
                "detail_name": f"รายละเอียด {keyword}",
                "project_number": f"EGP-{keyword}",
                "proposal_submission_date": "2026-05-01",
                "budget_amount": "1000000.00",
                "project_state": ProjectState.OPEN_INVITATION.value,
                "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
                "raw_snapshot": {"keyword": keyword},
            }
        ]

    result = run_discover_workflow(
        tenant_id=TENANT_ID,
        keyword="โรงพยาบาล",
        discovered_projects=[],
        run_repository=run_repository,
        project_event_sink=sink,
        live_discovery=crawl,
    )

    assert crawled_keywords == ["โรงพยาบาล"]
    assert run_repository.finished_status == "succeeded"
    assert run_repository.finished_summary == {"projects_seen": 1}
    assert len(sink.discovery_events) == 1
    assert sink.discovery_events[0].project_name == "ประกวดราคา โรงพยาบาล"
    assert sink.discovery_events[0].project_state == ProjectState.OPEN_INVITATION.value
    assert sink.discovery_events[0].keyword == "โรงพยาบาล"
    assert run_repository.tasks[0]["keyword"] == "โรงพยาบาล"
    assert result.projects[0].id == "project-1"


def test_run_discover_workflow_persists_live_progress(monkeypatch) -> None:
    import egp_worker.workflows.discover as discover_module

    run_repository = FakeRunRepository()
    sink = FakeProjectEventSink()

    def fake_crawl_live_discovery(**kwargs):
        progress_callback = kwargs["progress_callback"]
        progress_callback(
            {
                "stage": "page_scan_finished",
                "keyword": "แพลตฟอร์ม",
                "page_num": 2,
                "eligible_count": 3,
            }
        )
        return []

    monkeypatch.setattr(
        discover_module,
        "crawl_live_discovery",
        fake_crawl_live_discovery,
    )

    result = run_discover_workflow(
        tenant_id=TENANT_ID,
        keyword="แพลตฟอร์ม",
        discovered_projects=[],
        run_repository=run_repository,
        project_event_sink=sink,
        live=True,
    )

    assert result.run.run.status == "succeeded"
    latest_update = run_repository.summary_updates[-1]
    assert latest_update is not None
    assert latest_update["projects_seen"] == 0
    assert latest_update["live_progress"] == {
        **{
            "stage": "page_scan_finished",
            "keyword": "แพลตฟอร์ม",
            "page_num": 2,
            "eligible_count": 3,
        },
        "updated_at": latest_update["live_progress"]["updated_at"],
    }
    assert isinstance(latest_update["live_progress"]["updated_at"], str)
    assert run_repository.finished_summary == {
        "projects_seen": 0,
        "live_progress": {
            "stage": "page_scan_finished",
            "keyword": "แพลตฟอร์ม",
            "page_num": 2,
            "eligible_count": 3,
            "updated_at": latest_update["live_progress"]["updated_at"],
        },
    }


def test_run_discover_workflow_accepts_legitimate_live_keyword_no_results(
    monkeypatch,
) -> None:
    run_repository = FakeRunRepository()
    sink = FakeProjectEventSink()

    def fake_crawl_live_discovery(**kwargs):
        kwargs["progress_callback"](
            {
                "stage": "keyword_no_results",
                "keyword": "แพลตฟอร์ม",
                "keyword_index": 1,
                "keyword_count": 1,
            }
        )
        return []

    monkeypatch.setattr(
        "egp_worker.workflows.discover.crawl_live_discovery",
        fake_crawl_live_discovery,
    )

    result = run_discover_workflow(
        tenant_id=TENANT_ID,
        keyword="แพลตฟอร์ม",
        discovered_projects=[],
        run_repository=run_repository,
        project_event_sink=sink,
        live=True,
    )

    assert result.run.run.status == "succeeded"
    assert run_repository.finished_status == "succeeded"
    assert run_repository.finished_error_count == 0
    assert run_repository.finished_summary == {
        "projects_seen": 0,
        "live_progress": {
            "stage": "keyword_no_results",
            "keyword": "แพลตฟอร์ม",
            "keyword_index": 1,
            "keyword_count": 1,
            "updated_at": run_repository.finished_summary["live_progress"][
                "updated_at"
            ],
        },
    }
    assert run_repository.tasks == [
        {
            "id": "task-1",
            "task_type": "discover",
            "keyword": "แพลตฟอร์ม",
            "project_id": None,
            "payload": {
                "keyword": "แพลตฟอร์ม",
                "source": "keyword_run",
            },
            "status": "succeeded",
            "result_json": {"projects_seen": 0},
        }
    ]
    assert sink.discovery_events == []


def test_run_discover_workflow_marks_invalid_live_detail_as_failed(
    monkeypatch,
) -> None:
    run_repository = FakeRunRepository()
    sink = FakeProjectEventSink()

    def fake_crawl_live_discovery(**kwargs):
        progress_callback = kwargs["progress_callback"]
        progress_callback(
            {
                "stage": "page_scan_finished",
                "keyword": "แพลตฟอร์ม",
                "page_num": 1,
                "row_count": 1,
                "eligible_count": 1,
            }
        )
        progress_callback(
            {
                "stage": "project_detail_invalid",
                "keyword": "แพลตฟอร์ม",
                "project_name": "",
                "organization_name": "",
                "project_number": "",
                "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
            }
        )
        return []

    monkeypatch.setattr(
        "egp_worker.workflows.discover.crawl_live_discovery",
        fake_crawl_live_discovery,
    )

    result = run_discover_workflow(
        tenant_id=TENANT_ID,
        keyword="แพลตฟอร์ม",
        discovered_projects=[],
        run_repository=run_repository,
        project_event_sink=sink,
        live=True,
    )

    assert result.run.run.status == "failed"
    assert run_repository.finished_status == "failed"
    assert run_repository.finished_error_count == 1
    assert run_repository.finished_summary == {
        "projects_seen": 0,
        "live_progress": {
            "stage": "project_detail_invalid",
            "keyword": "แพลตฟอร์ม",
            "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
            "updated_at": run_repository.finished_summary["live_progress"][
                "updated_at"
            ],
        },
        "live_crawl_anomaly_count": 1,
        "live_crawl_latest_anomaly": {
            "stage": "project_detail_invalid",
            "keyword": "แพลตฟอร์ม",
            "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
        },
        "error": "live crawl anomaly: project_detail_invalid",
        "failure_code": DiscoveryFailureCode.PROJECT_DETAIL_INVALID,
    }
    assert sink.discovery_events == []


def _emit_keyword_scan(progress_callback, scan_event: dict[str, object]) -> None:
    progress_callback(
        {
            "stage": "page_scan_finished",
            "keyword": scan_event["keyword"],
            "page_num": 1,
            "row_count": scan_event.get("rows_scanned", 0),
            "eligible_count": scan_event.get("eligible", 0),
        }
    )
    progress_callback({"stage": "keyword_scan_summary", **scan_event})
    # crawl_live_discovery emits keyword_finished AFTER the scan summary, so the
    # canary must be detected at event arrival, not from the final live_progress.
    progress_callback(
        {
            "stage": "keyword_finished",
            "keyword": scan_event["keyword"],
            "keyword_index": 1,
            "keyword_count": 1,
            "keyword_project_count": scan_event.get("eligible", 0),
            "total_project_count": scan_event.get("eligible", 0),
        }
    )


def test_run_discover_workflow_marks_no_eligible_canary_as_failed(monkeypatch) -> None:
    run_repository = FakeRunRepository()
    sink = FakeProjectEventSink()

    def fake_crawl_live_discovery(**kwargs):
        _emit_keyword_scan(
            kwargs["progress_callback"],
            {
                "keyword": "แพลตฟอร์ม",
                "rows_scanned": 2,
                "eligible": 0,
                "rejected_by_status": 2,
                "reason_code": "no_eligible_rows",
                "outcome": "anomaly",
                "header_signature_drift": False,
                "status_buckets": {"จัดทำสัญญา/บริหารสัญญา": 2},
            },
        )
        return []

    monkeypatch.setattr(
        "egp_worker.workflows.discover.crawl_live_discovery",
        fake_crawl_live_discovery,
    )

    result = run_discover_workflow(
        tenant_id=TENANT_ID,
        keyword="แพลตฟอร์ม",
        discovered_projects=[],
        run_repository=run_repository,
        project_event_sink=sink,
        live=True,
    )

    assert result.run.run.status == "failed"
    assert run_repository.finished_error_count == 1
    summary = run_repository.finished_summary
    assert summary["live_crawl_anomaly_count"] == 1
    scans = summary["keyword_scans"]
    assert scans["แพลตฟอร์ม"]["reason_code"] == "no_eligible_rows"
    assert scans["แพลตฟอร์ม"]["rows_scanned"] == 2
    assert scans["แพลตฟอร์ม"]["status_buckets"] == {"จัดทำสัญญา/บริหารสัญญา": 2}
    assert "no_eligible_rows" in str(summary["error"])
    assert summary["failure_code"] == DiscoveryFailureCode.NO_ELIGIBLE_ROWS
    assert sink.discovery_events == []


def test_run_discover_workflow_persists_ok_keyword_scan_summary(monkeypatch) -> None:
    run_repository = FakeRunRepository()
    sink = FakeProjectEventSink()

    def fake_crawl_live_discovery(**kwargs):
        _emit_keyword_scan(
            kwargs["progress_callback"],
            {
                "keyword": "แพลตฟอร์ม",
                "rows_scanned": 3,
                "eligible": 2,
                "rejected_by_status": 1,
                "reason_code": "ok",
                "outcome": "ok",
                "header_signature_drift": False,
            },
        )
        return []

    monkeypatch.setattr(
        "egp_worker.workflows.discover.crawl_live_discovery",
        fake_crawl_live_discovery,
    )

    result = run_discover_workflow(
        tenant_id=TENANT_ID,
        keyword="แพลตฟอร์ม",
        discovered_projects=[],
        run_repository=run_repository,
        project_event_sink=sink,
        live=True,
    )

    assert result.run.run.status == "succeeded"
    summary = run_repository.finished_summary
    assert summary["keyword_scans"]["แพลตฟอร์ม"]["eligible"] == 2
    assert summary["keyword_scans"]["แพลตฟอร์ม"]["reason_code"] == "ok"
    assert "live_crawl_anomaly_count" not in summary


def test_run_discover_workflow_records_header_drift_without_failing(
    monkeypatch,
) -> None:
    run_repository = FakeRunRepository()
    sink = FakeProjectEventSink()

    def fake_crawl_live_discovery(**kwargs):
        _emit_keyword_scan(
            kwargs["progress_callback"],
            {
                "keyword": "แพลตฟอร์ม",
                "rows_scanned": 1,
                "eligible": 1,
                "reason_code": "ok",
                "outcome": "anomaly",
                "header_signature": "a | b | c",
                "header_signature_drift": True,
            },
        )
        return []

    monkeypatch.setattr(
        "egp_worker.workflows.discover.crawl_live_discovery",
        fake_crawl_live_discovery,
    )

    result = run_discover_workflow(
        tenant_id=TENANT_ID,
        keyword="แพลตฟอร์ม",
        discovered_projects=[],
        run_repository=run_repository,
        project_event_sink=sink,
        live=True,
    )

    # Header drift is informational only — WS1 made columns header-derived, so a
    # drift no longer breaks discovery; it must not fail the run on its own.
    assert result.run.run.status == "succeeded"
    summary = run_repository.finished_summary
    assert summary["keyword_scans"]["แพลตฟอร์ม"]["header_signature_drift"] is True
    assert "live_crawl_anomaly_count" not in summary


def test_run_discover_workflow_marks_run_started_before_live_discovery_begins() -> None:
    run_repository = FakeRunRepository()
    sink = FakeProjectEventSink()

    def crawl(keyword: str) -> list[dict[str, object]]:
        assert keyword == "แพลตฟอร์ม"
        assert run_repository.started_run_id == "run-1"
        return []

    result = run_discover_workflow(
        tenant_id=TENANT_ID,
        keyword="แพลตฟอร์ม",
        discovered_projects=[],
        run_repository=run_repository,
        project_event_sink=sink,
        live_discovery=crawl,
    )

    assert result.run.run.id == "run-1"
    assert run_repository.created_profile_id is None
    assert run_repository.finished_status == "succeeded"
    assert run_repository.finished_summary == {"projects_seen": 0}
    assert run_repository.tasks == [
        {
            "id": "task-1",
            "task_type": "discover",
            "keyword": "แพลตฟอร์ม",
            "project_id": None,
            "payload": {
                "keyword": "แพลตฟอร์ม",
                "source": "keyword_run",
            },
            "status": "succeeded",
            "result_json": {"projects_seen": 0},
        }
    ]


def test_run_discover_workflow_persists_profile_id_on_run() -> None:
    run_repository = FakeRunRepository()
    sink = FakeProjectEventSink()

    result = run_discover_workflow(
        tenant_id=TENANT_ID,
        profile_id="profile-123",
        keyword="analytics",
        discovered_projects=[],
        run_repository=run_repository,
        project_event_sink=sink,
    )

    assert result.run.run.id == "run-1"
    assert run_repository.created_profile_id == "profile-123"


def test_run_discover_workflow_uses_reserved_run_id_without_creating_another_run() -> (
    None
):
    run_repository = FakeRunRepository()
    sink = FakeProjectEventSink()
    run_repository.create_run(
        tenant_id=TENANT_ID,
        trigger_type="manual",
        profile_id="profile-123",
        run_id="run-reserved",
    )

    result = run_discover_workflow(
        tenant_id=TENANT_ID,
        run_id="run-reserved",
        profile_id="profile-123",
        keyword="analytics",
        discovered_projects=[],
        run_repository=run_repository,
        project_event_sink=sink,
    )

    assert result.run.run.id == "run-reserved"
    assert run_repository.created_run_id == "run-reserved"
    assert run_repository.started_run_id == "run-reserved"


def test_run_discover_workflow_marks_run_failed_when_live_discovery_crashes() -> None:
    run_repository = FakeRunRepository()
    sink = FakeProjectEventSink()

    def crawl(keyword: str) -> list[dict[str, object]]:
        raise RuntimeError(f"crawl blew up for {keyword}")

    with pytest.raises(RuntimeError, match="crawl blew up for analytics"):
        run_discover_workflow(
            tenant_id=TENANT_ID,
            keyword="analytics",
            discovered_projects=[],
            run_repository=run_repository,
            project_event_sink=sink,
            live_discovery=crawl,
        )

    assert run_repository.started_run_id == "run-1"
    assert run_repository.finished_status == "failed"
    assert run_repository.finished_summary == {
        "projects_seen": 0,
        "error": "crawl blew up for analytics",
        "failure_code": DiscoveryFailureCode.WORKER_REPORTED_FAILURE,
    }
    assert run_repository.finished_error_count == 1


def test_direct_workflow_exception_reconciles_open_candidates(tmp_path: Path) -> None:
    from egp_db.repositories.candidate_attempt_repo import (
        SqlCandidateAttemptRepository,
    )
    from egp_db.repositories.run_repo import SqlRunRepository
    from egp_shared_types.enums import CrawlRunStatus

    database_url = f"sqlite+pysqlite:///{tmp_path / 'direct.sqlite3'}"
    run_repository = SqlRunRepository(
        database_url=database_url,
        bootstrap_schema=True,
    )
    candidate_repository = SqlCandidateAttemptRepository(
        database_url=database_url,
        bootstrap_schema=False,
    )
    run = run_repository.create_run(
        tenant_id=TENANT_ID,
        trigger_type="manual",
        run_id="22222222-2222-2222-2222-222222222222",
    )
    candidate_repository.record_accepted(
        tenant_id=TENANT_ID,
        run_id=run.id,
        candidate_key="direct-crash-candidate",
        keyword="analytics",
    )

    def crawl(_keyword: str) -> list[dict[str, object]]:
        raise RuntimeError("direct workflow crash")

    with pytest.raises(RuntimeError, match="direct workflow crash"):
        run_discover_workflow(
            tenant_id=TENANT_ID,
            run_id=run.id,
            keyword="analytics",
            discovered_projects=[],
            run_repository=run_repository,
            project_event_sink=FakeProjectEventSink(),
            candidate_attempt_repo=candidate_repository,
            live_discovery=crawl,
        )

    current = run_repository.find_run_by_id_for_tenant(
        tenant_id=TENANT_ID,
        run_id=run.id,
    )
    assert current is not None
    assert current.status is CrawlRunStatus.FAILED
    summary = candidate_repository.get_run_candidate_summary(TENANT_ID, run.id)
    assert summary.accepted == 0
    assert summary.unknown == 1


def test_run_discover_workflow_uses_document_collecting_browser_discovery_for_live_runs(
    monkeypatch,
) -> None:
    run_repository = FakeRunRepository()
    sink = FakeProjectEventSink()
    captured: dict[str, object] = {}

    def fake_crawl_live_discovery(**kwargs) -> list[dict[str, object]]:
        captured.update(kwargs)
        payload = {
            "keyword": "แพลตฟอร์ม",
            "project_name": "ประกวดราคาแพลตฟอร์ม",
            "organization_name": "กรมตัวอย่าง",
            "search_name": "ประกวดราคาแพลตฟอร์ม",
            "detail_name": "ประกวดราคาแพลตฟอร์ม",
            "project_number": "EGP-PLATFORM",
            "proposal_submission_date": "2026-05-02",
            "budget_amount": "200000.00",
            "project_state": ProjectState.OPEN_INVITATION.value,
            "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
            "downloaded_documents": [],
        }
        kwargs["project_callback"](payload)
        return [payload]

    monkeypatch.setattr(
        "egp_worker.workflows.discover.crawl_live_discovery",
        fake_crawl_live_discovery,
    )

    result = run_discover_workflow(
        tenant_id=TENANT_ID,
        keyword="แพลตฟอร์ม",
        profile="tor",
        discovered_projects=[],
        run_repository=run_repository,
        project_event_sink=sink,
        live=True,
    )

    assert captured["keyword"] == "แพลตฟอร์ม"
    assert captured["profile"] == "tor"
    assert captured["include_documents"] is True
    assert callable(captured["project_callback"])
    assert result.projects[0].id == "project-1"
    assert run_repository.finished_status == "succeeded"


def test_run_discover_workflow_downloads_live_browser_documents_by_default(
    monkeypatch,
) -> None:
    run_repository = FakeRunRepository()
    sink = FakeProjectEventSink()

    def fake_crawl_live_discovery(**kwargs) -> list[dict[str, object]]:
        payload = {
            "keyword": "แพลตฟอร์ม",
            "project_name": "ประกวดราคาแพลตฟอร์ม",
            "organization_name": "กรมตัวอย่าง",
            "search_name": "ประกวดราคาแพลตฟอร์ม",
            "detail_name": "ประกวดราคาแพลตฟอร์ม",
            "project_number": "EGP-PLATFORM",
            "proposal_submission_date": "2026-05-02",
            "budget_amount": "200000.00",
            "project_state": ProjectState.OPEN_INVITATION.value,
            "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
            "downloaded_documents": [],
        }
        kwargs["project_callback"](payload)
        return [payload]

    monkeypatch.setattr(
        "egp_worker.workflows.discover.crawl_live_discovery",
        fake_crawl_live_discovery,
    )

    run_discover_workflow(
        tenant_id=TENANT_ID,
        keyword="แพลตฟอร์ม",
        discovered_projects=[],
        run_repository=run_repository,
        project_event_sink=sink,
        live=True,
    )

    assert "document_collection_status" not in run_repository.tasks[0]["payload"]
    assert "document_collection_status" not in sink.discovery_events[0].raw_snapshot


def test_run_discover_workflow_can_opt_into_live_browser_document_downloads(
    monkeypatch,
    tmp_path,
) -> None:
    run_repository = FakeRunRepository()
    sink = FakeProjectEventSink()
    captured_crawl: dict[str, object] = {}
    captured_ingest: dict[str, object] = {}

    def fake_crawl_live_discovery(**kwargs) -> list[dict[str, object]]:
        captured_crawl.update(kwargs)
        payload = {
            "keyword": "แพลตฟอร์ม",
            "project_name": "ประกวดราคาแพลตฟอร์ม",
            "organization_name": "กรมตัวอย่าง",
            "search_name": "ประกวดราคาแพลตฟอร์ม",
            "detail_name": "ประกวดราคาแพลตฟอร์ม",
            "project_number": "EGP-PLATFORM",
            "proposal_submission_date": "2026-05-02",
            "budget_amount": "200000.00",
            "project_state": ProjectState.OPEN_INVITATION.value,
            "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
            "downloaded_documents": [
                {
                    "file_name": "tor.pdf",
                    "file_bytes": b"tor-v1",
                    "source_label": "ร่างเอกสารประกวดราคา",
                    "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
                }
            ],
        }
        kwargs["project_callback"](payload)
        return [payload]

    def fake_ingest_downloaded_documents(**kwargs):
        captured_ingest.update(kwargs)
        return [SimpleNamespace(created=True)]

    monkeypatch.setattr(
        "egp_worker.workflows.discover.crawl_live_discovery",
        fake_crawl_live_discovery,
    )
    monkeypatch.setattr(
        "egp_worker.workflows.discover.ingest_downloaded_documents",
        fake_ingest_downloaded_documents,
    )

    run_discover_workflow(
        tenant_id=TENANT_ID,
        keyword="แพลตฟอร์ม",
        discovered_projects=[],
        run_repository=run_repository,
        project_event_sink=sink,
        live=True,
        live_include_documents=True,
        artifact_root=tmp_path / "artifacts",
        artifact_storage_backend="s3",
        artifact_bucket="egp-documents",
        artifact_prefix="prod",
    )

    assert captured_crawl["include_documents"] is True
    assert captured_ingest["artifact_storage_backend"] == "s3"
    assert captured_ingest["artifact_bucket"] == "egp-documents"
    assert captured_ingest["artifact_prefix"] == "prod"
    assert "document_collection_status" not in run_repository.tasks[0]["payload"]
    assert run_repository.tasks[0]["payload"]["downloaded_documents"] == [
        {
            "file_name": "tor.pdf",
            "source_label": "ร่างเอกสารประกวดราคา",
            "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
            "source_page_text": "",
            "project_state": None,
        }
    ]
    assert captured_ingest["artifact_root"] == tmp_path / "artifacts"
    assert captured_ingest["project_id"] == "project-1"
    assert captured_ingest["downloaded_documents"][0]["file_bytes"] == b"tor-v1"


def test_run_discover_workflow_ignores_projects_first_seen_after_invitation_stage() -> (
    None
):
    run_repository = FakeRunRepository()
    sink = FakeProjectEventSink()

    run_discover_workflow(
        tenant_id=TENANT_ID,
        keyword="แพลตฟอร์ม",
        discovered_projects=[
            {
                "keyword": "แพลตฟอร์ม",
                "project_name": "ประกวดราคาแพลตฟอร์ม",
                "organization_name": "กรมตัวอย่าง",
                "search_name": "ประกวดราคาแพลตฟอร์ม",
                "detail_name": "ประกวดราคาแพลตฟอร์ม",
                "project_number": "EGP-LATE",
                "proposal_submission_date": "2026-05-02",
                "budget_amount": "200000.00",
                "project_state": ProjectState.PRELIM_PRICING_SEEN.value,
                "source_status_text": "สรุปข้อมูลการเสนอราคาเบื้องต้น",
            }
        ],
        run_repository=run_repository,
        project_event_sink=sink,
    )

    assert sink.discovery_events == []
    assert run_repository.tasks == [
        {
            "id": "task-1",
            "task_type": "discover",
            "keyword": "แพลตฟอร์ม",
            "project_id": None,
            "payload": {
                "keyword": "แพลตฟอร์ม",
                "source": "keyword_run",
            },
            "status": "succeeded",
            "result_json": {"projects_seen": 0},
        }
    ]
    assert run_repository.finished_summary == {
        "projects_seen": 0,
        "ignored_late_stage_projects": 1,
    }


def test_run_discover_workflow_streams_live_browser_projects_before_later_crawl_error(
    monkeypatch,
) -> None:
    run_repository = FakeRunRepository()
    sink = FakeProjectEventSink()

    def project_payload(project_number: str) -> dict[str, object]:
        return {
            "keyword": "แพลตฟอร์ม",
            "project_name": f"ประกวดราคาแพลตฟอร์ม {project_number}",
            "organization_name": "กรมตัวอย่าง",
            "search_name": f"ประกวดราคาแพลตฟอร์ม {project_number}",
            "detail_name": f"ประกวดราคาแพลตฟอร์ม {project_number}",
            "project_number": project_number,
            "proposal_submission_date": "2026-05-02",
            "budget_amount": "200000.00",
            "project_state": ProjectState.OPEN_INVITATION.value,
            "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
            "downloaded_documents": [],
        }

    def fake_crawl_live_discovery(**kwargs) -> list[dict[str, object]]:
        project_callback = kwargs["project_callback"]
        project_callback(project_payload("EGP-1"))
        project_callback(project_payload("EGP-2"))
        raise RuntimeError("page state drift after streamed projects")

    monkeypatch.setattr(
        "egp_worker.workflows.discover.crawl_live_discovery",
        fake_crawl_live_discovery,
    )

    with pytest.raises(RuntimeError, match="page state drift"):
        run_discover_workflow(
            tenant_id=TENANT_ID,
            keyword="แพลตฟอร์ม",
            discovered_projects=[],
            run_repository=run_repository,
            project_event_sink=sink,
            live=True,
        )

    assert [event.project_number for event in sink.discovery_events] == [
        "EGP-1",
        "EGP-2",
    ]
    assert [task["status"] for task in run_repository.tasks] == [
        "succeeded",
        "succeeded",
    ]
    assert run_repository.finished_status == "failed"
    assert run_repository.finished_summary == {
        "projects_seen": 2,
        "error": "page state drift after streamed projects",
        "failure_code": DiscoveryFailureCode.WORKER_REPORTED_FAILURE,
    }


def test_run_discover_workflow_marks_partial_for_live_pagination_site_error(
    monkeypatch,
) -> None:
    run_repository = FakeRunRepository()
    sink = FakeProjectEventSink()

    def fake_crawl_live_discovery(**kwargs) -> list[dict[str, object]]:
        kwargs["project_callback"](
            {
                "keyword": "แพลตฟอร์ม",
                "project_name": "ประกวดราคาแพลตฟอร์ม",
                "organization_name": "กรมตัวอย่าง",
                "search_name": "ประกวดราคาแพลตฟอร์ม",
                "detail_name": "ประกวดราคาแพลตฟอร์ม",
                "project_number": "EGP-PARTIAL",
                "proposal_submission_date": "2026-05-02",
                "budget_amount": "200000.00",
                "project_state": ProjectState.OPEN_INVITATION.value,
                "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
                "downloaded_documents": [],
            }
        )
        raise LiveDiscoveryPartialError("pagination site error at page 6")

    monkeypatch.setattr(
        "egp_worker.workflows.discover.crawl_live_discovery",
        fake_crawl_live_discovery,
    )

    result = run_discover_workflow(
        tenant_id=TENANT_ID,
        keyword="แพลตฟอร์ม",
        discovered_projects=[],
        run_repository=run_repository,
        project_event_sink=sink,
        live=True,
    )

    assert result.run.run.status == "partial"
    assert run_repository.finished_status == "partial"
    assert run_repository.finished_error_count == 1
    assert run_repository.finished_summary == {
        "projects_seen": 1,
        "error": "pagination site error at page 6",
        "failure_code": DiscoveryFailureCode.LIVE_DISCOVERY_PARTIAL,
    }


def test_run_discover_workflow_marks_partial_for_live_search_page_state_error(
    monkeypatch,
) -> None:
    run_repository = FakeRunRepository()
    sink = FakeProjectEventSink()

    def fake_crawl_live_discovery(**kwargs) -> list[dict[str, object]]:
        kwargs["project_callback"](
            {
                "keyword": "แพลตฟอร์ม",
                "project_name": "ประกวดราคาแพลตฟอร์ม",
                "organization_name": "กรมตัวอย่าง",
                "search_name": "ประกวดราคาแพลตฟอร์ม",
                "detail_name": "ประกวดราคาแพลตฟอร์ม",
                "project_number": "EGP-STATE",
                "proposal_submission_date": "2026-05-02",
                "budget_amount": "200000.00",
                "project_state": ProjectState.OPEN_INVITATION.value,
                "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
                "downloaded_documents": [],
            }
        )
        raise SearchPageStateError("e-GP site error after search results load")

    monkeypatch.setattr(
        "egp_worker.workflows.discover.crawl_live_discovery",
        fake_crawl_live_discovery,
    )

    result = run_discover_workflow(
        tenant_id=TENANT_ID,
        keyword="แพลตฟอร์ม",
        discovered_projects=[],
        run_repository=run_repository,
        project_event_sink=sink,
        live=True,
    )

    assert result.run.run.status == "partial"
    assert run_repository.finished_status == "partial"
    assert run_repository.finished_error_count == 1
    assert run_repository.finished_summary == {
        "projects_seen": 1,
        "error": "e-GP site error after search results load",
        "failure_code": DiscoveryFailureCode.SEARCH_PAGE_STATE_ERROR,
    }


def test_run_worker_job_dispatches_live_discover_command(monkeypatch, tmp_path) -> None:
    captured: dict[str, object] = {}

    def fake_run_discover_workflow(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            run=SimpleNamespace(run=SimpleNamespace(id="run-live", status="succeeded")),
            projects=[SimpleNamespace(id="project-1"), SimpleNamespace(id="project-2")],
        )

    monkeypatch.setattr(
        "egp_worker.main.run_discover_workflow", fake_run_discover_workflow
    )

    result = run_worker_job(
        {
            "command": "discover",
            "database_url": f"sqlite+pysqlite:///{tmp_path / 'worker-live.sqlite3'}",
            "tenant_id": TENANT_ID,
            "keyword": "analytics",
            "profile": "tor",
            "live": True,
            "trigger_type": "schedule",
        }
    )

    assert result == {
        "command": "discover",
        "run_id": "run-live",
        "run_status": "succeeded",
        "project_count": 2,
        "project_ids": ["project-1", "project-2"],
    }
    assert captured["tenant_id"] == TENANT_ID
    assert captured["keyword"] == "analytics"
    assert captured["trigger_type"] == "schedule"
    assert captured["live"] is True
    assert captured["profile"] == "tor"


def test_run_worker_job_forwards_browser_settings_to_discover_workflow(
    monkeypatch, tmp_path
) -> None:
    captured: dict[str, object] = {}

    def fake_run_discover_workflow(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            run=SimpleNamespace(run=SimpleNamespace(id="run-live", status="succeeded")),
            projects=[],
        )

    monkeypatch.setattr(
        "egp_worker.main.run_discover_workflow", fake_run_discover_workflow
    )

    result = run_worker_job(
        {
            "command": "discover",
            "database_url": f"sqlite+pysqlite:///{tmp_path / 'worker-live.sqlite3'}",
            "tenant_id": TENANT_ID,
            "keyword": "แพลตฟอร์ม",
            "live": True,
            "browser_settings": {
                "browser_cdp_port": 9333,
                "browser_profile_dir": str(tmp_path / "browser-profile"),
            },
        }
    )

    assert result["run_id"] == "run-live"
    assert isinstance(captured["browser_settings"], BrowserDiscoverySettings)
    assert captured["browser_settings"].cdp_port == 9333
    assert (
        captured["browser_settings"].browser_profile_dir == tmp_path / "browser-profile"
    )


def test_run_worker_job_forwards_live_include_documents_to_discover_workflow(
    monkeypatch, tmp_path
) -> None:
    captured: dict[str, object] = {}

    def fake_run_discover_workflow(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            run=SimpleNamespace(run=SimpleNamespace(id="run-live", status="succeeded")),
            projects=[],
        )

    monkeypatch.setattr(
        "egp_worker.main.run_discover_workflow", fake_run_discover_workflow
    )

    result = run_worker_job(
        {
            "command": "discover",
            "database_url": f"sqlite+pysqlite:///{tmp_path / 'worker-live.sqlite3'}",
            "tenant_id": TENANT_ID,
            "keyword": "แพลตฟอร์ม",
            "live": True,
            "live_include_documents": True,
        }
    )

    assert result["run_id"] == "run-live"
    assert captured["live_include_documents"] is True


def test_run_worker_job_defaults_live_include_documents_to_true_for_discover(
    monkeypatch, tmp_path
) -> None:
    captured: dict[str, object] = {}

    def fake_run_discover_workflow(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            run=SimpleNamespace(run=SimpleNamespace(id="run-live", status="succeeded")),
            projects=[],
        )

    monkeypatch.setattr(
        "egp_worker.main.run_discover_workflow", fake_run_discover_workflow
    )

    run_worker_job(
        {
            "command": "discover",
            "database_url": f"sqlite+pysqlite:///{tmp_path / 'worker-live.sqlite3'}",
            "tenant_id": TENANT_ID,
            "keyword": "แพลตฟอร์ม",
            "live": True,
        }
    )

    assert captured["live_include_documents"] is True


def test_run_worker_job_forwards_profile_id_to_discover_workflow(
    monkeypatch, tmp_path
) -> None:
    captured: dict[str, object] = {}

    def fake_run_discover_workflow(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            run=SimpleNamespace(
                run=SimpleNamespace(id="run-profile", status="succeeded")
            ),
            projects=[],
        )

    monkeypatch.setattr(
        "egp_worker.main.run_discover_workflow", fake_run_discover_workflow
    )

    result = run_worker_job(
        {
            "command": "discover",
            "database_url": f"sqlite+pysqlite:///{tmp_path / 'worker-profile.sqlite3'}",
            "tenant_id": TENANT_ID,
            "profile_id": "profile-123",
            "keyword": "analytics",
        }
    )

    assert result["run_id"] == "run-profile"
    assert captured["profile_id"] == "profile-123"


def test_run_worker_job_forwards_run_id_and_artifact_root_to_discover_workflow(
    monkeypatch, tmp_path
) -> None:
    captured: dict[str, object] = {}

    def fake_run_discover_workflow(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            run=SimpleNamespace(
                run=SimpleNamespace(id="run-reserved", status="succeeded")
            ),
            projects=[],
        )

    monkeypatch.setattr(
        "egp_worker.main.run_discover_workflow", fake_run_discover_workflow
    )

    result = run_worker_job(
        {
            "command": "discover",
            "database_url": f"sqlite+pysqlite:///{tmp_path / 'worker-reserved.sqlite3'}",
            "tenant_id": TENANT_ID,
            "run_id": "run-reserved",
            "keyword": "analytics",
            "artifact_root": str(tmp_path / "reserved-artifacts"),
        }
    )

    assert result["run_id"] == "run-reserved"
    assert captured["run_id"] == "run-reserved"
    assert captured["artifact_root"] == tmp_path / "reserved-artifacts"


def test_run_worker_job_forwards_artifact_storage_config_to_discover_workflow(
    monkeypatch, tmp_path
) -> None:
    captured: dict[str, object] = {}

    def fake_run_discover_workflow(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            run=SimpleNamespace(
                run=SimpleNamespace(id="run-storage", status="succeeded")
            ),
            projects=[],
        )

    monkeypatch.setattr(
        "egp_worker.main.run_discover_workflow", fake_run_discover_workflow
    )

    result = run_worker_job(
        {
            "command": "discover",
            "database_url": f"sqlite+pysqlite:///{tmp_path / 'worker-storage.sqlite3'}",
            "tenant_id": TENANT_ID,
            "keyword": "analytics",
            "artifact_storage_backend": "s3",
            "artifact_bucket": "egp-documents",
            "artifact_prefix": "prod",
        }
    )

    assert result["run_id"] == "run-storage"
    assert captured["artifact_storage_backend"] == "s3"
    assert captured["artifact_bucket"] == "egp-documents"
    assert captured["artifact_prefix"] == "prod"


def test_run_discover_workflow_uses_per_project_keyword_when_live_source_returns_it() -> (
    None
):
    run_repository = FakeRunRepository()
    sink = FakeProjectEventSink()

    def crawl(keyword: str) -> list[dict[str, object]]:
        return [
            {
                "keyword": "smart tv",
                "project_name": "จัดซื้อ Smart TV",
                "organization_name": "กรมตัวอย่าง",
                "search_name": "จัดซื้อ Smart TV",
                "detail_name": "จัดซื้อ Smart TV",
                "project_number": "EGP-SMART-TV",
                "proposal_submission_date": "2026-05-02",
                "budget_amount": "200000.00",
                "project_state": ProjectState.OPEN_INVITATION.value,
                "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
                "raw_snapshot": {"keyword": "smart tv"},
            }
        ]

    result = run_discover_workflow(
        tenant_id=TENANT_ID,
        keyword="",
        discovered_projects=[],
        run_repository=run_repository,
        project_event_sink=sink,
        live_discovery=crawl,
    )

    assert result.projects[0].id == "project-1"
    assert run_repository.finished_status == "succeeded"
    assert run_repository.finished_summary == {"projects_seen": 1}
    assert run_repository.tasks[0]["keyword"] == "smart tv"
    assert sink.discovery_events[0].keyword == "smart tv"


def test_run_discover_workflow_ingests_live_downloaded_documents_after_persist(
    monkeypatch, tmp_path
) -> None:
    database_url = f"sqlite+pysqlite:///{tmp_path / 'discover.sqlite3'}"
    run_repository = FakeRunRepository()
    sink = FakeProjectEventSink()
    captured: dict[str, object] = {}
    today = date.today()

    _seed_subscription(
        database_url=database_url,
        plan_code="free_trial",
        keyword_limit=1,
        billing_period_start=today - timedelta(days=1),
        billing_period_end=today + timedelta(days=5),
    )
    _seed_profile(database_url=database_url, keywords=["analytics"])

    def fake_ingest_downloaded_documents(**kwargs):
        captured.update(kwargs)
        return [SimpleNamespace(created=True)]

    monkeypatch.setattr(
        "egp_worker.workflows.discover.ingest_downloaded_documents",
        fake_ingest_downloaded_documents,
    )

    result = run_discover_workflow(
        tenant_id=TENANT_ID,
        keyword="analytics",
        discovered_projects=[
            {
                "keyword": "analytics",
                "project_name": "ระบบวิเคราะห์ข้อมูล",
                "organization_name": "กรมตัวอย่าง",
                "search_name": "ระบบวิเคราะห์ข้อมูล",
                "detail_name": "ระบบวิเคราะห์ข้อมูล",
                "project_number": "EGP-ANALYTICS",
                "proposal_submission_date": "2026-05-02",
                "budget_amount": "200000.00",
                "project_state": ProjectState.OPEN_INVITATION.value,
                "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
                "downloaded_documents": [
                    {
                        "file_name": "tor.pdf",
                        "file_bytes": b"tor-v1",
                        "source_label": "ร่างขอบเขตของงาน",
                        "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
                    }
                ],
            }
        ],
        run_repository=run_repository,
        project_event_sink=sink,
        database_url=database_url,
        artifact_root=tmp_path / "artifacts",
    )

    assert result.projects[0].id == "project-1"
    assert captured["tenant_id"] == TENANT_ID
    assert captured["project_id"] == "project-1"
    assert captured["downloaded_documents"] == [
        {
            "file_name": "tor.pdf",
            "file_bytes": b"tor-v1",
            "source_label": "ร่างขอบเขตของงาน",
            "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
        }
    ]


def test_run_discover_workflow_sanitizes_raw_snapshot_before_project_ingest(
    monkeypatch,
) -> None:
    run_repository = FakeRunRepository()
    sink = FakeProjectEventSink()

    monkeypatch.setattr(
        "egp_worker.workflows.discover.ingest_downloaded_documents",
        lambda **kwargs: [],
    )

    result = run_discover_workflow(
        tenant_id=TENANT_ID,
        keyword="analytics",
        discovered_projects=[
            {
                "keyword": "analytics",
                "project_name": "ระบบวิเคราะห์ข้อมูล",
                "organization_name": "กรมตัวอย่าง",
                "search_name": "ระบบวิเคราะห์ข้อมูล",
                "detail_name": "ระบบวิเคราะห์ข้อมูล",
                "project_number": "EGP-ANALYTICS",
                "proposal_submission_date": "2026-05-02",
                "budget_amount": "200000.00",
                "project_state": ProjectState.OPEN_INVITATION.value,
                "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
                "downloaded_documents": [
                    {
                        "file_name": "tor.pdf",
                        "file_bytes": b"tor-v1",
                        "source_label": "ร่างขอบเขตของงาน",
                        "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
                    }
                ],
            }
        ],
        run_repository=run_repository,
        project_event_sink=sink,
    )

    assert result.projects[0].id == "project-1"
    raw_snapshot = sink.discovery_events[0].raw_snapshot
    assert raw_snapshot is not None
    assert raw_snapshot["downloaded_documents"] == [
        {
            "file_name": "tor.pdf",
            "source_label": "ร่างขอบเขตของงาน",
            "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
            "source_page_text": "",
            "project_state": None,
        }
    ]


def test_run_discover_workflow_recursively_sanitizes_nested_bytes_before_project_ingest(
    monkeypatch,
) -> None:
    run_repository = FakeRunRepository()
    sink = FakeProjectEventSink()

    monkeypatch.setattr(
        "egp_worker.workflows.discover.ingest_downloaded_documents",
        lambda **kwargs: [],
    )

    run_discover_workflow(
        tenant_id=TENANT_ID,
        keyword="analytics",
        discovered_projects=[
            {
                "keyword": "analytics",
                "project_name": "ระบบวิเคราะห์ข้อมูล",
                "organization_name": "กรมตัวอย่าง",
                "search_name": "ระบบวิเคราะห์ข้อมูล",
                "detail_name": "ระบบวิเคราะห์ข้อมูล",
                "project_number": "EGP-ANALYTICS",
                "proposal_submission_date": "2026-05-02",
                "budget_amount": "200000.00",
                "project_state": ProjectState.OPEN_INVITATION.value,
                "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
                "raw_snapshot": {
                    "html_bytes": b"<html></html>",
                    "nested": {"pdf_bytes": b"pdf-v1"},
                    "items": [b"chunk-1", {"doc_bytes": b"chunk-2"}],
                },
                "downloaded_documents": [
                    {
                        "file_name": "tor.pdf",
                        "file_bytes": b"tor-v1",
                        "source_label": "ร่างขอบเขตของงาน",
                        "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
                    }
                ],
            }
        ],
        run_repository=run_repository,
        project_event_sink=sink,
    )

    raw_snapshot = sink.discovery_events[0].raw_snapshot
    assert raw_snapshot is not None
    assert raw_snapshot["raw_snapshot"] == {
        "html_bytes": "<bytes:13>",
        "nested": {"pdf_bytes": "<bytes:6>"},
        "items": ["<bytes:7>", {"doc_bytes": "<bytes:7>"}],
    }


def test_run_discover_workflow_records_run_error_when_task_creation_fails() -> None:
    class CreateTaskFailsRunRepository(FakeRunRepository):
        def create_task(self, **kwargs):
            raise TypeError("Object of type bytes is not JSON serializable")

    run_repository = CreateTaskFailsRunRepository()
    sink = FakeProjectEventSink()

    result = run_discover_workflow(
        tenant_id=TENANT_ID,
        keyword="analytics",
        discovered_projects=[
            {
                "keyword": "analytics",
                "project_name": "ระบบวิเคราะห์ข้อมูล",
                "organization_name": "กรมตัวอย่าง",
                "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
            }
        ],
        run_repository=run_repository,
        project_event_sink=sink,
    )

    assert result.run.run.status == "failed"
    assert run_repository.tasks == []
    assert run_repository.finished_summary == {
        "projects_seen": 0,
        "error": "Object of type bytes is not JSON serializable",
        "failure_code": DiscoveryFailureCode.WORKER_REPORTED_FAILURE,
    }
    assert run_repository.finished_error_count == 1


def test_run_discover_workflow_keeps_run_summary_clean_when_task_row_has_error() -> (
    None
):
    run_repository = FakeRunRepository()

    class ExplodingSink:
        def record_discovery(self, event):
            raise RuntimeError("project ingest exploded")

    result = run_discover_workflow(
        tenant_id=TENANT_ID,
        keyword="analytics",
        discovered_projects=[
            {
                "keyword": "analytics",
                "project_name": "ระบบวิเคราะห์ข้อมูล",
                "organization_name": "กรมตัวอย่าง",
                "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
            }
        ],
        run_repository=run_repository,
        project_event_sink=ExplodingSink(),
    )

    assert result.run.run.status == "failed"
    assert run_repository.finished_summary == {"projects_seen": 0}
    assert run_repository.tasks[0]["status"] == "failed"
    assert run_repository.tasks[0]["result_json"] == {
        "artifact_root": "artifacts",
        "error": "project ingest exploded",
        "error_type": "RuntimeError",
        "project_key": "ระบบวิเคราะห์ข้อมูล",
        "run_id": "run-1",
        "task_keyword": "analytics",
    }


def test_run_discover_workflow_logs_document_ingest_failure_context(
    monkeypatch, caplog
) -> None:
    run_repository = FakeRunRepository()
    sink = FakeProjectEventSink()
    caplog.set_level(logging.INFO, logger="egp_worker.workflows.discover")

    def fake_ingest_downloaded_documents(**kwargs):
        raise RuntimeError("document ingest exploded")

    monkeypatch.setattr(
        "egp_worker.workflows.discover.ingest_downloaded_documents",
        fake_ingest_downloaded_documents,
    )

    result = run_discover_workflow(
        tenant_id=TENANT_ID,
        keyword="analytics",
        discovered_projects=[
            {
                "keyword": "analytics",
                "project_name": "ระบบวิเคราะห์ข้อมูล",
                "organization_name": "กรมตัวอย่าง",
                "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
                "downloaded_documents": [
                    {
                        "file_name": "tor.pdf",
                        "file_bytes": b"tor-v1",
                        "source_label": "ร่างขอบเขตของงาน",
                        "source_status_text": "เปิดรับฟังคำวิจารณ์",
                    }
                ],
            }
        ],
        run_repository=run_repository,
        project_event_sink=sink,
        artifact_root="artifacts",
    )

    failure_event = next(
        record
        for record in caplog.records
        if getattr(record, "egp_event", "") == "project_document_ingest_failed"
    )
    assert failure_event.keyword == "analytics"
    assert failure_event.document_count == 1
    assert failure_event.task_id == "task-1"
    assert result.run.run.status == "failed"
    assert run_repository.tasks[0]["result_json"] == {
        "artifact_root": "artifacts",
        "error": "document ingest exploded",
        "error_type": "RuntimeError",
        "project_key": "ระบบวิเคราะห์ข้อมูล",
        "run_id": "run-1",
        "task_keyword": "analytics",
    }


def test_worker_main_initializes_info_logging(monkeypatch, capsys) -> None:
    captured: dict[str, object] = {}

    def fake_basic_config(**kwargs):
        captured.update(kwargs)

    monkeypatch.setattr("egp_worker.main.logging.basicConfig", fake_basic_config)

    worker_main('{"command":"noop"}')

    assert captured == {"level": logging.INFO}
    assert '"status": "idle"' in capsys.readouterr().out


def test_run_close_check_workflow_uses_live_observation_source_when_observations_missing() -> (
    None
):
    run_repository = FakeRunRepository()
    close_events: list[object] = []

    class CloseSink:
        def record_close_check(self, event):
            close_events.append(event)
            return SimpleNamespace(
                id=event.project_id, project_state=ProjectState.WINNER_ANNOUNCED
            )

    observed_project_ids: list[str] = []

    def sweep(projects: list[dict[str, object]]) -> list[dict[str, object]]:
        observed_project_ids.extend(
            [str(project["project_id"]) for project in projects]
        )
        return [
            {
                "project_id": projects[0]["project_id"],
                "source_status_text": "ผู้ชนะการเสนอราคา",
            }
        ]

    result = run_close_check_workflow(
        tenant_id=TENANT_ID,
        observations=[],
        run_repository=run_repository,
        project_event_sink=CloseSink(),
        live_projects=[{"project_id": "project-1", "project_name": "Test"}],
        live_observation_sweep=sweep,
    )

    assert observed_project_ids == ["project-1"]
    assert result.updated_projects[0].id == "project-1"
    assert run_repository.finished_status == "succeeded"
    assert run_repository.finished_summary == {"updated_projects": 1}
    assert close_events[0].project_id == "project-1"


def test_run_close_check_workflow_records_run_error_when_task_creation_fails() -> None:
    class CreateTaskFailsRunRepository(FakeRunRepository):
        def create_task(self, **kwargs):
            raise TypeError("Object of type bytes is not JSON serializable")

    run_repository = CreateTaskFailsRunRepository()

    class CloseSink:
        def record_close_check(self, event):
            raise AssertionError("task creation failure should stop before sink call")

    result = run_close_check_workflow(
        tenant_id=TENANT_ID,
        observations=[
            {
                "project_id": "project-1",
                "source_status_text": "ผู้ชนะการเสนอราคา",
            }
        ],
        run_repository=run_repository,
        project_event_sink=CloseSink(),
    )

    assert result.run.run.status == "failed"
    assert run_repository.tasks == []
    assert run_repository.finished_summary == {
        "updated_projects": 0,
        "error": "Object of type bytes is not JSON serializable",
    }
    assert run_repository.finished_error_count == 1


def test_run_close_check_workflow_keeps_run_summary_clean_when_task_row_has_error() -> (
    None
):
    run_repository = FakeRunRepository()

    class CloseSink:
        def record_close_check(self, event):
            raise RuntimeError("close-check ingest exploded")

    result = run_close_check_workflow(
        tenant_id=TENANT_ID,
        observations=[
            {
                "project_id": "project-1",
                "source_status_text": "ผู้ชนะการเสนอราคา",
            }
        ],
        run_repository=run_repository,
        project_event_sink=CloseSink(),
    )

    assert result.run.run.status == "failed"
    assert run_repository.finished_summary == {"updated_projects": 0}
    assert run_repository.tasks[0]["status"] == "failed"
    assert run_repository.tasks[0]["result_json"] == {
        "error": "close-check ingest exploded"
    }


def test_run_close_check_workflow_loads_open_projects_for_live_sweep_when_needed() -> (
    None
):
    run_repository = FakeRunRepository()
    project_repository = FakeCloseProjectRepository()
    observed_projects: list[dict[str, object]] = []
    close_events: list[object] = []

    class CloseSink:
        def record_close_check(self, event):
            close_events.append(event)
            return SimpleNamespace(
                id=event.project_id, project_state=ProjectState.WINNER_ANNOUNCED
            )

    def sweep(projects: list[dict[str, object]]) -> list[dict[str, object]]:
        observed_projects.extend(projects)
        return [
            {
                "project_id": projects[0]["project_id"],
                "source_status_text": "ประกาศผู้ชนะการเสนอราคา",
            }
        ]

    result = run_close_check_workflow(
        tenant_id=TENANT_ID,
        observations=[],
        run_repository=run_repository,
        project_repository=project_repository,
        project_event_sink=CloseSink(),
        live=True,
        live_observation_sweep=sweep,
    )

    assert observed_projects == [
        {
            "project_id": "project-1",
            "project_name": "ประกวดราคาจัดซื้อระบบเครือข่าย",
            "project_number": "EGP-2026-4001",
            "organization_name": "กรมตัวอย่าง",
            "project_state": ProjectState.OPEN_INVITATION.value,
        }
    ]
    assert project_repository.requested_project_states == [
        ProjectState.DISCOVERED,
        ProjectState.OPEN_INVITATION,
        ProjectState.OPEN_CONSULTING,
        ProjectState.OPEN_PUBLIC_HEARING,
        ProjectState.TOR_DOWNLOADED,
        ProjectState.PRELIM_PRICING_SEEN,
    ]
    assert project_repository.requested_has_invitation_stage_documents is True
    assert result.updated_projects[0].id == "project-1"
    assert close_events[0].project_id == "project-1"


def test_run_close_check_workflow_requests_live_document_revisit(monkeypatch) -> None:
    run_repository = FakeRunRepository()
    captured: dict[str, object] = {}

    class CloseSink:
        def record_close_check(self, event):
            raise AssertionError("non-closing revisit should not emit close events")

    def fake_crawl_live_close_check(**kwargs):
        captured.update(kwargs)
        return [
            {
                "project_id": "project-1",
                "source_status_text": "สรุปข้อมูลการเสนอราคาเบื้องต้น",
            }
        ]

    monkeypatch.setattr(
        "egp_worker.workflows.close_check.crawl_live_close_check",
        fake_crawl_live_close_check,
    )

    run_close_check_workflow(
        tenant_id=TENANT_ID,
        observations=[],
        run_repository=run_repository,
        project_event_sink=CloseSink(),
        live=True,
        live_projects=[{"project_id": "project-1", "project_name": "Test"}],
    )

    assert captured["include_documents"] is True


def test_run_close_check_workflow_forwards_artifact_storage_to_document_ingest(
    monkeypatch, tmp_path
) -> None:
    run_repository = FakeRunRepository()
    captured_ingest: dict[str, object] = {}

    class CloseSink:
        def record_close_check(self, event):
            raise AssertionError("non-closing revisit should not emit close events")

    def fake_ingest_downloaded_documents(**kwargs):
        captured_ingest.update(kwargs)
        return [SimpleNamespace(created=True)]

    monkeypatch.setattr(
        "egp_worker.workflows.close_check.ingest_downloaded_documents",
        fake_ingest_downloaded_documents,
    )

    run_close_check_workflow(
        tenant_id=TENANT_ID,
        observations=[
            {
                "project_id": "project-1",
                "source_status_text": "สรุปข้อมูลการเสนอราคาเบื้องต้น",
                "downloaded_documents": [
                    {
                        "file_name": "tor.pdf",
                        "file_bytes": b"tor-v1",
                        "source_label": "ร่างเอกสารประกวดราคา",
                        "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
                    }
                ],
            }
        ],
        run_repository=run_repository,
        project_event_sink=CloseSink(),
        artifact_root=tmp_path / "artifacts",
        artifact_storage_backend="s3",
        artifact_bucket="egp-documents",
        artifact_prefix="prod",
    )

    assert captured_ingest["artifact_storage_backend"] == "s3"
    assert captured_ingest["artifact_bucket"] == "egp-documents"
    assert captured_ingest["artifact_prefix"] == "prod"


def test_build_scheduled_discovery_jobs_returns_due_active_profile_keywords() -> None:
    jobs = build_scheduled_discovery_jobs(
        tenants=[
            {
                "tenant_id": TENANT_ID,
                "crawl_interval_hours": 24,
                "last_scheduled_run_at": None,
                "profiles": [
                    {
                        "profile_id": "profile-1",
                        "profile_type": "tor",
                        "is_active": True,
                        "keywords": ["analytics", "cloud"],
                    },
                    {
                        "profile_id": "profile-2",
                        "profile_type": "toe",
                        "is_active": False,
                        "keywords": ["smart tv"],
                    },
                    {
                        "profile_id": "profile-3",
                        "profile_type": "custom",
                        "is_active": True,
                        "keywords": ["  ANALYTICS  "],
                    },
                ],
            }
        ]
    )

    assert jobs == [
        {
            "tenant_id": TENANT_ID,
            "profile_id": "profile-1",
            "profile": "tor",
            "keyword": "analytics",
            "trigger_type": "schedule",
            "live": True,
        },
        {
            "tenant_id": TENANT_ID,
            "profile_id": "profile-1",
            "profile": "tor",
            "keyword": "cloud",
            "trigger_type": "schedule",
            "live": True,
        },
    ]


def test_run_scheduled_discovery_executes_due_jobs_from_repository_state() -> None:
    executed_jobs: list[dict[str, object]] = []

    def job_runner(job: dict[str, object]) -> dict[str, object]:
        executed_jobs.append(job)
        return {"run_id": f"run-{job['keyword']}", "project_count": 0}

    result = run_scheduled_discovery(
        database_url="sqlite+pysqlite:///unused.sqlite3",
        admin_repository=FakeAdminRepository(),
        billing_repository=FakeBillingRepository(
            {
                TENANT_ID: [
                    SimpleNamespace(
                        subscription_status=SimpleNamespace(value="active"),
                        keyword_limit=5,
                    )
                ]
            }
        ),
        profile_repository=FakeProfileRepository(),
        run_repository=FakeScheduledRunRepository(),
        job_runner=job_runner,
    )

    assert result["due_job_count"] == 2
    assert executed_jobs == [
        {
            "tenant_id": TENANT_ID,
            "profile_id": "profile-1",
            "profile": "tor",
            "keyword": "analytics",
            "trigger_type": "schedule",
            "live": True,
        },
        {
            "tenant_id": TENANT_ID,
            "profile_id": "profile-1",
            "profile": "tor",
            "keyword": "cloud",
            "trigger_type": "schedule",
            "live": True,
        },
    ]


def test_run_scheduled_discovery_reuses_authorization_snapshot_per_tenant_batch() -> (
    None
):
    executed_jobs: list[dict[str, object]] = []
    billing_repository = FakeBillingRepository(
        {
            TENANT_ID: [
                SimpleNamespace(
                    subscription_status=SimpleNamespace(value="active"),
                    keyword_limit=5,
                )
            ]
        }
    )
    profile_repository = FakeProfileRepository()

    result = run_scheduled_discovery(
        database_url="sqlite+pysqlite:///unused.sqlite3",
        admin_repository=FakeAdminRepository(),
        billing_repository=billing_repository,
        profile_repository=profile_repository,
        run_repository=FakeScheduledRunRepository(),
        job_runner=lambda job: executed_jobs.append(job) or {"run_id": "run-1"},
    )

    assert result["due_job_count"] == 2
    assert result["executed_job_count"] == 2
    assert billing_repository.subscription_calls == 1
    assert profile_repository.profile_list_calls == 1
    assert profile_repository.active_keyword_calls == 0


def test_run_scheduled_discovery_skips_expired_subscription_profiles() -> None:
    executed_jobs: list[dict[str, object]] = []

    result = run_scheduled_discovery(
        database_url="sqlite+pysqlite:///unused.sqlite3",
        admin_repository=FakeAdminRepository(),
        billing_repository=FakeBillingRepository(
            {
                TENANT_ID: [
                    SimpleNamespace(
                        subscription_status=SimpleNamespace(value="expired"),
                        keyword_limit=5,
                    )
                ]
            }
        ),
        profile_repository=FakeProfileRepository(),
        run_repository=FakeScheduledRunRepository(),
        job_runner=lambda job: executed_jobs.append(job) or {"run_id": "run-1"},
    )

    assert result["due_job_count"] == 0
    assert result["executed_job_count"] == 0
    assert executed_jobs == []


def test_run_scheduled_discovery_skips_pending_activation_profiles() -> None:
    executed_jobs: list[dict[str, object]] = []

    result = run_scheduled_discovery(
        database_url="sqlite+pysqlite:///unused.sqlite3",
        admin_repository=FakeAdminRepository(),
        billing_repository=FakeBillingRepository(
            {
                TENANT_ID: [
                    SimpleNamespace(
                        subscription_status=SimpleNamespace(value="pending_activation"),
                        keyword_limit=5,
                    )
                ]
            }
        ),
        profile_repository=FakeProfileRepository(),
        run_repository=FakeScheduledRunRepository(),
        job_runner=lambda job: executed_jobs.append(job) or {"run_id": "run-1"},
    )

    assert result["due_job_count"] == 0
    assert result["executed_job_count"] == 0
    assert executed_jobs == []


def test_run_scheduled_discovery_skips_keywords_outside_entitlement() -> None:
    executed_jobs: list[dict[str, object]] = []

    result = run_scheduled_discovery(
        database_url="sqlite+pysqlite:///unused.sqlite3",
        admin_repository=FakeAdminRepository(),
        billing_repository=FakeBillingRepository(
            {
                TENANT_ID: [
                    SimpleNamespace(
                        subscription_status=SimpleNamespace(value="active"),
                        keyword_limit=1,
                    )
                ]
            }
        ),
        profile_repository=FakeProfileRepository(),
        run_repository=FakeScheduledRunRepository(),
        job_runner=lambda job: executed_jobs.append(job) or {"run_id": "run-1"},
    )

    assert result["due_job_count"] == 0
    assert result["executed_job_count"] == 0
    assert executed_jobs == []


def test_monthly_reinstatement_schedules_historical_enabled_groups() -> None:
    class HistoricalProfileRepository(FakeProfileRepository):
        def list_profiles_with_keywords(self, *, tenant_id: str):
            self.profile_list_calls += 1
            return [
                SimpleNamespace(
                    profile=SimpleNamespace(
                        id="historical-profile",
                        profile_type="custom",
                        enabled_by_user=True,
                        is_active=False,
                        created_at="2026-04-01T00:00:00+00:00",
                    ),
                    keywords=[SimpleNamespace(keyword="analytics")],
                )
            ]

        def deactivate_active_profiles_created_before(self, **kwargs):
            raise AssertionError("scheduled discovery must not mutate saved groups")

    today = date.today()
    executed_jobs: list[dict[str, object]] = []
    result = run_scheduled_discovery(
        database_url="sqlite+pysqlite:///unused.sqlite3",
        admin_repository=FakeAdminRepository(),
        billing_repository=FakeBillingRepository(
            {
                TENANT_ID: [
                    SimpleNamespace(
                        id="monthly-subscription",
                        plan_code="monthly_membership",
                        subscription_status=SimpleNamespace(value="active"),
                        keyword_limit=None,
                        billing_period_start=(today - timedelta(days=1)).isoformat(),
                        billing_period_end=(today + timedelta(days=29)).isoformat(),
                        activated_at=f"{today.isoformat()}T00:00:00+00:00",
                        created_at=f"{today.isoformat()}T00:00:00+00:00",
                    )
                ]
            }
        ),
        profile_repository=HistoricalProfileRepository(),
        run_repository=FakeScheduledRunRepository(),
        job_runner=lambda job: executed_jobs.append(job) or {"run_id": "run-1"},
    )

    assert result["due_job_count"] == 1
    assert executed_jobs == [
        {
            "tenant_id": TENANT_ID,
            "profile_id": "historical-profile",
            "profile": "custom",
            "keyword": "analytics",
            "trigger_type": "schedule",
            "live": True,
        }
    ]


def test_scheduler_skips_paused_group_without_writing_profile() -> None:
    class PausedProfileRepository(FakeProfileRepository):
        def list_profiles_with_keywords(self, *, tenant_id: str):
            self.profile_list_calls += 1
            return [
                SimpleNamespace(
                    profile=SimpleNamespace(
                        id="paused-profile",
                        profile_type="custom",
                        enabled_by_user=False,
                        is_active=False,
                        created_at="2026-04-01T00:00:00+00:00",
                    ),
                    keywords=[SimpleNamespace(keyword="analytics")],
                )
            ]

        def deactivate_active_profiles_created_before(self, **kwargs):
            raise AssertionError("scheduled discovery must not mutate saved groups")

    result = run_scheduled_discovery(
        database_url="sqlite+pysqlite:///unused.sqlite3",
        admin_repository=FakeAdminRepository(),
        billing_repository=FakeBillingRepository(
            {
                TENANT_ID: [
                    SimpleNamespace(
                        subscription_status=SimpleNamespace(value="active"),
                        keyword_limit=5,
                    )
                ]
            }
        ),
        profile_repository=PausedProfileRepository(),
        run_repository=FakeScheduledRunRepository(),
    )

    assert result["due_job_count"] == 0
    assert result["executed_job_count"] == 0


def test_run_worker_job_executes_scheduled_discovery_jobs_through_worker_runner(
    monkeypatch,
) -> None:
    captured_job_runner: dict[str, object] = {}

    def fake_run_scheduled_discovery(**kwargs):
        captured_job_runner.update(kwargs)
        kwargs["job_runner"](
            {
                "tenant_id": TENANT_ID,
                "profile_id": "profile-1",
                "profile": "tor",
                "keyword": "analytics",
                "trigger_type": "schedule",
                "live": True,
            }
        )
        return {"due_job_count": 1, "executed_job_count": 1}

    executed_payloads: list[dict[str, object]] = []

    def fake_run_worker_job(payload: dict[str, object]) -> dict[str, object]:
        executed_payloads.append(payload)
        return {"command": payload["command"], "run_id": "run-1"}

    monkeypatch.setattr(
        "egp_worker.main.run_scheduled_discovery", fake_run_scheduled_discovery
    )
    monkeypatch.setattr("egp_worker.main._run_discovery_job", fake_run_worker_job)

    result = run_worker_job(
        {
            "command": "run_scheduled_discovery",
            "database_url": "sqlite+pysqlite:///worker-schedule.sqlite3",
        }
    )

    assert result == {
        "command": "run_scheduled_discovery",
        "due_job_count": 1,
        "executed_job_count": 1,
    }
    assert callable(captured_job_runner["job_runner"])
    assert executed_payloads == [
        {
            "command": "discover",
            "database_url": "sqlite+pysqlite:///worker-schedule.sqlite3",
            "tenant_id": TENANT_ID,
            "profile_id": "profile-1",
            "profile": "tor",
            "keyword": "analytics",
            "trigger_type": "schedule",
            "live": True,
        }
    ]


def test_run_discover_workflow_keeps_task_payload_json_safe_for_downloaded_documents(
    monkeypatch, tmp_path
) -> None:
    database_url = f"sqlite+pysqlite:///{tmp_path / 'discover-safe.sqlite3'}"
    run_repository = FakeRunRepository()
    sink = FakeProjectEventSink()
    today = date.today()

    _seed_subscription(
        database_url=database_url,
        plan_code="free_trial",
        keyword_limit=1,
        billing_period_start=today - timedelta(days=1),
        billing_period_end=today + timedelta(days=5),
    )
    _seed_profile(database_url=database_url, keywords=["analytics"])

    monkeypatch.setattr(
        "egp_worker.workflows.discover.ingest_downloaded_documents",
        lambda **kwargs: [SimpleNamespace(created=True)],
    )

    run_discover_workflow(
        tenant_id=TENANT_ID,
        keyword="analytics",
        discovered_projects=[
            {
                "keyword": "analytics",
                "project_name": "ระบบวิเคราะห์ข้อมูล",
                "organization_name": "กรมตัวอย่าง",
                "search_name": "ระบบวิเคราะห์ข้อมูล",
                "detail_name": "ระบบวิเคราะห์ข้อมูล",
                "project_number": "EGP-ANALYTICS",
                "proposal_submission_date": "2026-05-02",
                "budget_amount": "200000.00",
                "project_state": ProjectState.OPEN_INVITATION.value,
                "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
                "downloaded_documents": [
                    {
                        "file_name": "tor.pdf",
                        "file_bytes": b"tor-v1",
                        "source_label": "ร่างขอบเขตของงาน",
                        "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
                    }
                ],
            }
        ],
        run_repository=run_repository,
        project_event_sink=sink,
        database_url=database_url,
        artifact_root=tmp_path / "artifacts",
    )

    assert run_repository.tasks[0]["payload"]["downloaded_documents"] == [
        {
            "file_name": "tor.pdf",
            "source_label": "ร่างขอบเขตของงาน",
            "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
            "source_page_text": "",
            "project_state": None,
        }
    ]


def test_run_worker_job_dispatches_live_close_check_command(
    monkeypatch, tmp_path
) -> None:
    captured: dict[str, object] = {}

    def fake_run_close_check_workflow(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            run=SimpleNamespace(
                run=SimpleNamespace(id="run-close", status="succeeded")
            ),
            updated_projects=[SimpleNamespace(id="project-1")],
        )

    monkeypatch.setattr(
        "egp_worker.main.run_close_check_workflow", fake_run_close_check_workflow
    )

    result = run_worker_job(
        {
            "command": "close_check",
            "database_url": f"sqlite+pysqlite:///{tmp_path / 'worker-close.sqlite3'}",
            "tenant_id": TENANT_ID,
            "live": True,
            "trigger_type": "schedule",
        }
    )

    assert result == {
        "command": "close_check",
        "run_id": "run-close",
        "run_status": "succeeded",
        "updated_project_count": 1,
        "updated_project_ids": ["project-1"],
    }
    assert captured["live"] is True
    assert captured["trigger_type"] == "schedule"


def test_run_worker_job_forwards_artifact_storage_config_to_close_check_workflow(
    monkeypatch, tmp_path
) -> None:
    captured: dict[str, object] = {}

    def fake_run_close_check_workflow(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            run=SimpleNamespace(
                run=SimpleNamespace(id="run-close-storage", status="succeeded")
            ),
            updated_projects=[],
        )

    monkeypatch.setattr(
        "egp_worker.main.run_close_check_workflow", fake_run_close_check_workflow
    )

    result = run_worker_job(
        {
            "command": "close_check",
            "database_url": f"sqlite+pysqlite:///{tmp_path / 'worker-close.sqlite3'}",
            "tenant_id": TENANT_ID,
            "artifact_storage_backend": "s3",
            "artifact_bucket": "egp-documents",
            "artifact_prefix": "prod",
        }
    )

    assert result["run_id"] == "run-close-storage"
    assert captured["artifact_storage_backend"] == "s3"
    assert captured["artifact_bucket"] == "egp-documents"
    assert captured["artifact_prefix"] == "prod"


def test_run_worker_job_dispatches_scheduled_discovery_command(monkeypatch) -> None:
    captured: dict[str, object] = {}

    def fake_run_scheduled_discovery(**kwargs):
        captured.update(kwargs)
        return {"due_job_count": 2, "executed_job_count": 2}

    monkeypatch.setattr(
        "egp_worker.main.run_scheduled_discovery", fake_run_scheduled_discovery
    )

    result = run_worker_job(
        {
            "command": "run_scheduled_discovery",
            "database_url": "sqlite+pysqlite:///worker-schedule.sqlite3",
        }
    )

    assert result == {
        "command": "run_scheduled_discovery",
        "due_job_count": 2,
        "executed_job_count": 2,
    }
    assert captured["database_url"] == "sqlite+pysqlite:///worker-schedule.sqlite3"


# --- PR-CANARY-03 F2: pre-detail candidate ledger write --------------------


def test_run_discover_workflow_durable_candidate_survives_post_acceptance_loss(
    monkeypatch, tmp_path
) -> None:
    # F2/R2 + R5: run_discover_workflow passes a callable candidate_callback into
    # crawl_live_discovery; invoking it (pre-detail) records a durable `accepted`
    # row that survives a timeout/browser-death AFTER acceptance until F4's
    # authority gate terminalizes it and forbids success.
    from egp_db.repositories.candidate_attempt_repo import SqlCandidateAttemptRepository

    run_id = "44444444-4444-4444-4444-444444444444"
    repo = SqlCandidateAttemptRepository(
        database_url=f"sqlite+pysqlite:///{tmp_path / 'f2-t4.sqlite3'}",
        bootstrap_schema=True,
    )
    run_repository = FakeRunRepository()
    sink = FakeProjectEventSink()

    def fake_crawl_live_discovery(**kwargs):
        cb = kwargs.get("candidate_callback")
        assert callable(cb), (
            "workflow must pass candidate_callback to crawl_live_discovery"
        )
        cb(
            {
                "keyword": "k",
                "page_number": 1,
                "eligible_ordinal": 0,
                "row_marker": {"project_name": "P"},
                "project_name": "P",
                "project_number": "EGP-1",
                "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
            }
        )
        # simulate a timeout / browser death AFTER acceptance: never persist.
        return []

    monkeypatch.setattr(
        "egp_worker.workflows.discover.crawl_live_discovery",
        fake_crawl_live_discovery,
    )

    run_discover_workflow(
        tenant_id=TENANT_ID,
        run_id=run_id,
        keyword="k",
        discovered_projects=[],
        run_repository=run_repository,
        project_event_sink=sink,
        candidate_attempt_repo=repo,
        live=True,
    )

    summary = repo.get_run_candidate_summary(tenant_id=TENANT_ID, run_id=run_id)
    assert summary.total == 1
    assert summary.accepted == 0
    assert summary.persisted == 0
    assert summary.unknown == 1
    assert run_repository.finished_status == "failed"
    assert run_repository.finished_summary is not None
    ledger = run_repository.finished_summary["candidate_ledger"]
    assert ledger["authority"] == "reconciled_incomplete"
    assert ledger["accepted_before_reconciliation"] == 1
    assert run_repository.finished_summary["failure_code"] == (
        DiscoveryFailureCode.WORKER_REPORTED_FAILURE
    )
    assert run_repository.finished_error_count == 1
    assert run_repository.tasks[0]["status"] == "failed"


def test_run_discover_workflow_finalizes_threaded_key_and_hides_it_from_product_state(
    monkeypatch, tmp_path
) -> None:
    # F2/R4 (e2e) + R6: the threaded key finalizes the SAME row (no orphan) even
    # when the detail name differs from the search-row name, and the accounting
    # key never leaks into product state (task payload / event raw_snapshot).
    from egp_db.repositories.candidate_attempt_repo import SqlCandidateAttemptRepository

    run_id = "55555555-5555-5555-5555-555555555555"
    project_uuid = "66666666-6666-6666-6666-666666666666"
    repo = SqlCandidateAttemptRepository(
        database_url=f"sqlite+pysqlite:///{tmp_path / 'f2-t5.sqlite3'}",
        bootstrap_schema=True,
    )
    run_repository = FakeRunRepository()

    class UuidProjectSink:
        def __init__(self) -> None:
            self.discovery_events: list[object] = []

        def record_discovery(self, event):
            self.discovery_events.append(event)
            return SimpleNamespace(id=project_uuid, project_state=event.project_state)

    sink = UuidProjectSink()

    def fake_crawl_live_discovery(**kwargs):
        cb = kwargs.get("candidate_callback")
        assert callable(cb)
        key = cb(
            {
                "keyword": "k",
                "page_number": 1,
                "eligible_ordinal": 0,
                "row_marker": {"project_name": "SEARCH-NAME"},
                "project_name": "SEARCH-NAME",  # search-row name
                "project_number": "EGP-1",
                "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
            }
        )
        kwargs["project_callback"](
            {
                "project_name": "DETAIL-NAME",  # deliberately DIFFERENT from the search row
                "organization_name": "องค์กร",
                "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
                "candidate_key": key,
                "project_state": "discovered",
            }
        )
        return []

    monkeypatch.setattr(
        "egp_worker.workflows.discover.crawl_live_discovery",
        fake_crawl_live_discovery,
    )

    run_discover_workflow(
        tenant_id=TENANT_ID,
        run_id=run_id,
        keyword="k",
        discovered_projects=[],
        run_repository=run_repository,
        project_event_sink=sink,
        candidate_attempt_repo=repo,
        live=True,
        live_include_documents=False,
    )

    summary = repo.get_run_candidate_summary(tenant_id=TENANT_ID, run_id=run_id)
    assert summary.total == 1  # threaded key finalized the SAME row (no orphan)
    assert summary.persisted == 1
    assert summary.accepted == 0
    # R6: the accounting key must NOT leak into product state.
    assert run_repository.tasks, "a discover task should have been created"
    assert "candidate_key" not in run_repository.tasks[0]["payload"]
    assert "candidate_key" not in (sink.discovery_events[0].raw_snapshot or {})


def test_direct_path_ignores_untrusted_candidate_key_field(
    monkeypatch, tmp_path
) -> None:
    # F2 (Tier-2 MEDIUM): a direct / materialized payload must NOT be able to spoof
    # acceptance by supplying a candidate_key field. The internal key has provenance
    # (it arrives only via the live callback path), so the direct path records a
    # fresh accepted row and finalizes it rather than trusting the field.
    from egp_db.repositories.candidate_attempt_repo import SqlCandidateAttemptRepository

    run_id = "77777777-7777-7777-7777-777777777777"
    project_uuid = "88888888-8888-8888-8888-888888888888"
    repo = SqlCandidateAttemptRepository(
        database_url=f"sqlite+pysqlite:///{tmp_path / 'f2-t7.sqlite3'}",
        bootstrap_schema=True,
    )
    run_repository = FakeRunRepository()

    class UuidProjectSink:
        def __init__(self) -> None:
            self.discovery_events: list[object] = []

        def record_discovery(self, event):
            self.discovery_events.append(event)
            return SimpleNamespace(id=project_uuid, project_state=event.project_state)

    run_discover_workflow(
        tenant_id=TENANT_ID,
        run_id=run_id,
        keyword="k",
        discovered_projects=[
            {
                "project_name": "P",
                "organization_name": "องค์กร",
                "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
                "candidate_key": "SPOOFED-KEY",  # must be ignored, never trusted
                "project_state": "discovered",
            }
        ],
        run_repository=run_repository,
        project_event_sink=UuidProjectSink(),
        candidate_attempt_repo=repo,
    )

    summary = repo.get_run_candidate_summary(tenant_id=TENANT_ID, run_id=run_id)
    # A real (fresh-key) accepted row was recorded and finalized — the spoofed key
    # did NOT skip record_accepted (which would leave total == 0).
    assert summary.total == 1
    assert summary.persisted == 1


def _expected_content_key(
    keyword: str,
    project_name: str,
    project_number: str | None = None,
    organization_name: str = "",
    budget_text: str = "",
    source_status_text: str = "",
) -> str:
    """F6/R7 golden-vector oracle (v2), independent of compute_candidate_key."""
    import hashlib
    import json

    normalized_keyword = keyword.strip().casefold()
    if project_number:
        parts = ["num", project_number.casefold()]
    else:
        parts = [
            "name",
            project_name.casefold(),
            organization_name.casefold(),
            budget_text.casefold(),
            source_status_text.casefold(),
        ]
    payload = json.dumps(
        ["egp-candidate-key.v2", normalized_keyword, *parts],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _read_candidate_rows(repo, run_id: str) -> list[dict]:
    from sqlalchemy import select

    from egp_db.repositories.candidate_attempt_repo import (
        DISCOVERY_CANDIDATE_ATTEMPTS_TABLE as T,
    )

    with repo._engine.connect() as conn:
        rows = conn.execute(select(T).where(T.c.run_id == run_id)).mappings().all()
    return [dict(row) for row in rows]


def test_live_candidate_callback_persists_content_provenance(
    monkeypatch, tmp_path
) -> None:
    # F6/T14 (R7+R8, workflow half): the live acceptance path stores
    # project_number + row_marker JSON and keys candidates by CONTENT identity
    # (golden-vector recomputed here, never via the production helper).
    import json

    from egp_db.repositories.candidate_attempt_repo import SqlCandidateAttemptRepository

    run_id = "99999999-9999-9999-9999-999999999999"
    repo = SqlCandidateAttemptRepository(
        database_url=f"sqlite+pysqlite:///{tmp_path / 'f6-t14.sqlite3'}",
        bootstrap_schema=True,
    )
    run_repository = FakeRunRepository()
    sink = FakeProjectEventSink()

    marker_with_number = {
        "project_name": "P-NUM",
        "project_number": "EGP-77",
        "organization_name": "Org A",
        "budget_text": "1,000",
        "source_status_text": "s",
        "visible_signature": "sig-1",
    }
    marker_without_number = {
        "project_name": "P-NAME",
        "project_number": "",
        "organization_name": "Org B",
        "budget_text": "2,000",
        "source_status_text": "s",
        "visible_signature": "sig-2",
    }

    def fake_crawl_live_discovery(**kwargs):
        cb = kwargs.get("candidate_callback")
        assert callable(cb)
        cb(
            {
                "keyword": "k",
                "page_number": 1,
                "eligible_ordinal": 0,
                "row_marker": marker_with_number,
                "project_name": "P-NUM",
                "project_number": "EGP-77",
                "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
            }
        )
        cb(
            {
                "keyword": "k",
                "page_number": 2,
                "eligible_ordinal": 1,
                "row_marker": marker_without_number,
                "project_name": "P-NAME",
                "project_number": None,
                "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
            }
        )
        return []

    monkeypatch.setattr(
        "egp_worker.workflows.discover.crawl_live_discovery",
        fake_crawl_live_discovery,
    )

    run_discover_workflow(
        tenant_id=TENANT_ID,
        run_id=run_id,
        keyword="k",
        discovered_projects=[],
        run_repository=run_repository,
        project_event_sink=sink,
        candidate_attempt_repo=repo,
        live=True,
    )

    rows = {row["project_number"]: row for row in _read_candidate_rows(repo, run_id)}
    assert set(rows) == {"EGP-77", None}

    with_number = rows["EGP-77"]
    assert with_number["candidate_key"] == _expected_content_key(
        "k", "P-NUM", project_number="EGP-77", organization_name="Org A"
    )
    assert with_number["row_marker"] == json.dumps(
        marker_with_number, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    assert with_number["page_number"] == 1
    assert with_number["row_ordinal"] == 0

    without_number = rows[None]
    # Identity falls back to the VISIBLE ROW SIGNATURE from the marker:
    # name + org + budget + status (R7 v2).
    assert without_number["candidate_key"] == _expected_content_key(
        "k",
        "P-NAME",
        organization_name="Org B",
        budget_text="2,000",
        source_status_text="s",
    )
    assert without_number["row_marker"] == json.dumps(
        marker_without_number, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


def test_direct_path_key_is_content_based_no_fabricated_coordinates(tmp_path) -> None:
    # F6/T16 (R7+R8, direct path): materialized payloads key by content and
    # store NULL coordinates — never fabricated 0,0 — plus the project_number.
    from egp_db.repositories.candidate_attempt_repo import SqlCandidateAttemptRepository

    run_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    project_uuid = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    repo = SqlCandidateAttemptRepository(
        database_url=f"sqlite+pysqlite:///{tmp_path / 'f6-t16.sqlite3'}",
        bootstrap_schema=True,
    )
    run_repository = FakeRunRepository()

    class UuidProjectSink:
        def __init__(self) -> None:
            self.discovery_events: list[object] = []

        def record_discovery(self, event):
            self.discovery_events.append(event)
            return SimpleNamespace(id=project_uuid, project_state=event.project_state)

    run_discover_workflow(
        tenant_id=TENANT_ID,
        run_id=run_id,
        keyword="k",
        discovered_projects=[
            {
                "project_name": "Direct Project",
                "project_number": "EGP-DIRECT-1",
                "organization_name": "Direct Org",
                "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
                "project_state": "discovered",
            }
        ],
        run_repository=run_repository,
        project_event_sink=UuidProjectSink(),
        candidate_attempt_repo=repo,
    )

    rows = _read_candidate_rows(repo, run_id)
    assert len(rows) == 1
    row = rows[0]
    assert row["candidate_key"] == _expected_content_key(
        "k",
        "Direct Project",
        project_number="EGP-DIRECT-1",
        organization_name="Direct Org",
    )
    assert row["page_number"] is None, "no fabricated 0 coordinate"
    assert row["row_ordinal"] is None, "no fabricated 0 coordinate"
    assert row["project_number"] == "EGP-DIRECT-1"
    assert row["candidate_status"] == "persisted"


def test_direct_path_no_number_identity_uses_org_and_status(tmp_path) -> None:
    # F6 (QCHECK Tier-2 finding 7): the direct path must forward organization
    # and status into the no-number fallback identity — removing either from
    # the call site must fail this golden-vector comparison.
    from egp_db.repositories.candidate_attempt_repo import SqlCandidateAttemptRepository

    run_id = "abababab-abab-abab-abab-abababababab"
    project_uuid = "cdcdcdcd-cdcd-cdcd-cdcd-cdcdcdcdcdcd"
    repo = SqlCandidateAttemptRepository(
        database_url=f"sqlite+pysqlite:///{tmp_path / 'f6-t16b.sqlite3'}",
        bootstrap_schema=True,
    )
    run_repository = FakeRunRepository()

    class UuidProjectSink:
        def __init__(self) -> None:
            self.discovery_events: list[object] = []

        def record_discovery(self, event):
            self.discovery_events.append(event)
            return SimpleNamespace(id=project_uuid, project_state=event.project_state)

    run_discover_workflow(
        tenant_id=TENANT_ID,
        run_id=run_id,
        keyword="k",
        discovered_projects=[
            {
                "project_name": "Numberless Project",
                "organization_name": "Org X",
                "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
                "project_state": "discovered",
            }
        ],
        run_repository=run_repository,
        project_event_sink=UuidProjectSink(),
        candidate_attempt_repo=repo,
    )

    rows = _read_candidate_rows(repo, run_id)
    assert len(rows) == 1
    assert rows[0]["candidate_key"] == _expected_content_key(
        "k",
        "Numberless Project",
        organization_name="Org X",
        source_status_text="หนังสือเชิญชวน/ประกาศเชิญชวน",
    )
    assert rows[0]["project_number"] is None


def test_workflow_persist_failure_writes_typed_reason(tmp_path) -> None:
    # F6/T17 (R5, workflow half): the REAL _persist_discovered_project failure
    # handler stores the typed persist_error reason + truncated detail — never
    # the raw exception string as the reason.
    from egp_db.repositories.candidate_attempt_repo import SqlCandidateAttemptRepository

    run_id = "cccccccc-cccc-cccc-cccc-cccccccccccc"
    repo = SqlCandidateAttemptRepository(
        database_url=f"sqlite+pysqlite:///{tmp_path / 'f6-t17.sqlite3'}",
        bootstrap_schema=True,
    )
    run_repository = FakeRunRepository()

    class ExplodingSink:
        def record_discovery(self, event):
            raise RuntimeError("sink exploded: connection reset by peer | " + "x" * 600)

    run_discover_workflow(
        tenant_id=TENANT_ID,
        run_id=run_id,
        keyword="k",
        discovered_projects=[
            {
                "project_name": "Doomed Project",
                "project_number": "EGP-DOOM-1",
                "organization_name": "Org",
                "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
                "project_state": "discovered",
            }
        ],
        run_repository=run_repository,
        project_event_sink=ExplodingSink(),
        candidate_attempt_repo=repo,
    )

    rows = _read_candidate_rows(repo, run_id)
    assert len(rows) == 1
    row = rows[0]
    assert row["candidate_status"] == "failed"
    assert row["terminal_reason"] == "persist_error"
    assert "sink exploded" in (row["terminal_detail"] or "")
    assert len(row["terminal_detail"]) == 500, "detail must be truncated to 500"


def test_workflow_logs_distinct_event_on_terminal_conflict(tmp_path, caplog) -> None:
    # F6/T19 (R11): a contradictory finalize at the production call site is
    # DISTINCTLY visible (structured candidate_terminal_conflict event), and
    # F4 escalates the conflict into a failed run publication.
    from egp_db.repositories.candidate_attempt_repo import SqlCandidateAttemptRepository

    run_id = "dddddddd-dddd-dddd-dddd-dddddddddddd"
    project_uuid = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"
    repo = SqlCandidateAttemptRepository(
        database_url=f"sqlite+pysqlite:///{tmp_path / 'f6-t19.sqlite3'}",
        bootstrap_schema=True,
    )
    run_repository = FakeRunRepository()

    class UuidProjectSink:
        def __init__(self) -> None:
            self.discovery_events: list[object] = []

        def record_discovery(self, event):
            self.discovery_events.append(event)
            return SimpleNamespace(id=project_uuid, project_state=event.project_state)

    # Pre-finalize the SAME content key as failed, so the workflow's
    # finalize_persisted contradicts the terminal state.
    conflicting_key = _expected_content_key(
        "k",
        "Conflicted Project",
        project_number="EGP-CONFLICT-1",
        organization_name="Org",
    )
    repo.record_accepted(
        tenant_id=TENANT_ID,
        run_id=run_id,
        candidate_key=conflicting_key,
        keyword="k",
    )
    repo.finalize_failed(
        tenant_id=TENANT_ID,
        run_id=run_id,
        candidate_key=conflicting_key,
        terminal_reason="worker_lost",
    )

    with caplog.at_level(logging.ERROR, logger="egp_worker.workflows.discover"):
        run_discover_workflow(
            tenant_id=TENANT_ID,
            run_id=run_id,
            keyword="k",
            discovered_projects=[
                {
                    "project_name": "Conflicted Project",
                    "project_number": "EGP-CONFLICT-1",
                    "organization_name": "Org",
                    "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
                    "project_state": "discovered",
                }
            ],
            run_repository=run_repository,
            project_event_sink=UuidProjectSink(),
            candidate_attempt_repo=repo,
        )

    conflict_records = [
        record
        for record in caplog.records
        if getattr(record, "egp_event", None) == "candidate_terminal_conflict"
    ]
    assert conflict_records, (
        "a contradictory finalize must emit the distinct "
        "candidate_terminal_conflict event, not a generic warning"
    )
    record = conflict_records[0]
    assert record.levelno == logging.ERROR
    assert getattr(record, "candidate_key", None) == conflicting_key
    assert getattr(record, "existing_status", None) == "failed"
    assert getattr(record, "requested_status", None) == "persisted"
    # Product persistence can complete, but the contradictory ledger state is authoritative.
    assert run_repository.tasks
    assert run_repository.finished_status == "failed"
    assert run_repository.finished_summary is not None
    assert run_repository.finished_summary["candidate_ledger"]["conflict_count"] == 1
    assert run_repository.finished_summary["failure_code"] == (
        DiscoveryFailureCode.WORKER_REPORTED_FAILURE
    )
    assert run_repository.finished_error_count == 1


def test_workflow_failure_path_logs_distinct_event_on_terminal_conflict(
    tmp_path, caplog
) -> None:
    # F6/R11 (QCHECK Tier-2 finding 6): the FAILURE-path finalize (except
    # branch at the finalize_failed call site) must also catch the typed
    # conflict distinctly, and the event must carry BOTH full triples.
    from egp_db.repositories.candidate_attempt_repo import SqlCandidateAttemptRepository

    run_id = "efefefef-efef-efef-efef-efefefefefef"
    pre_project = "12121212-1212-1212-1212-121212121212"
    repo = SqlCandidateAttemptRepository(
        database_url=f"sqlite+pysqlite:///{tmp_path / 'f6-t19b.sqlite3'}",
        bootstrap_schema=True,
    )
    run_repository = FakeRunRepository()

    class ExplodingSink:
        def record_discovery(self, event):
            raise RuntimeError("persist boom")

    conflicting_key = _expected_content_key(
        "k", "Conflicted Project B", project_number="EGP-CONFLICT-2"
    )
    repo.record_accepted(
        tenant_id=TENANT_ID, run_id=run_id, candidate_key=conflicting_key, keyword="k"
    )
    repo.finalize_persisted(
        tenant_id=TENANT_ID,
        run_id=run_id,
        candidate_key=conflicting_key,
        project_id=pre_project,
    )

    with caplog.at_level(logging.ERROR, logger="egp_worker.workflows.discover"):
        run_discover_workflow(
            tenant_id=TENANT_ID,
            run_id=run_id,
            keyword="k",
            discovered_projects=[
                {
                    "project_name": "Conflicted Project B",
                    "project_number": "EGP-CONFLICT-2",
                    "organization_name": "Org",
                    "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
                    "project_state": "discovered",
                }
            ],
            run_repository=run_repository,
            project_event_sink=ExplodingSink(),
            candidate_attempt_repo=repo,
        )

    conflict_records = [
        record
        for record in caplog.records
        if getattr(record, "egp_event", None) == "candidate_terminal_conflict"
    ]
    assert conflict_records, "failure-path finalize must emit the distinct event"
    record = conflict_records[0]
    assert getattr(record, "candidate_key", None) == conflicting_key
    assert getattr(record, "existing_status", None) == "persisted"
    assert getattr(record, "existing_reason", None) is None
    assert getattr(record, "existing_project_id", None) == pre_project
    assert getattr(record, "requested_status", None) == "failed"
    assert getattr(record, "requested_reason", None) == "persist_error"
    assert getattr(record, "requested_project_id", None) is None
    # The original persisted terminal state is preserved, but the run fails closed.
    summary = repo.get_run_candidate_summary(tenant_id=TENANT_ID, run_id=run_id)
    assert summary.persisted == 1
    assert run_repository.finished_status == "failed"
    assert run_repository.finished_summary is not None
    assert run_repository.finished_summary["candidate_ledger"]["conflict_count"] == 1


def test_run_discover_workflow_recovery_and_diagnostic_events_are_not_anomalies(
    monkeypatch,
) -> None:
    # F3: the new `keyword_no_results_recovery` and `browser_diagnostic` progress
    # stages are evidence, NOT terminal anomalies — a run carrying them succeeds.
    run_repository = FakeRunRepository()
    sink = FakeProjectEventSink()

    def fake_crawl_live_discovery(**kwargs):
        progress_callback = kwargs["progress_callback"]
        progress_callback(
            {
                "stage": "page_scan_finished",
                "keyword": "แพลตฟอร์ม",
                "page_num": 1,
                "eligible_count": 1,
            }
        )
        progress_callback(
            {
                "stage": "keyword_no_results_recovery",
                "keyword": "แพลตฟอร์ม",
                "attempt": 1,
                "budget": 1,
            }
        )
        progress_callback(
            {
                "stage": "browser_diagnostic",
                "keyword": "แพลตฟอร์ม",
                "reason": "navigation_failure",
                "diagnostic": "captured",
            }
        )
        return []

    monkeypatch.setattr(
        "egp_worker.workflows.discover.crawl_live_discovery", fake_crawl_live_discovery
    )
    result = run_discover_workflow(
        tenant_id=TENANT_ID,
        keyword="แพลตฟอร์ม",
        discovered_projects=[],
        run_repository=run_repository,
        project_event_sink=sink,
        live=True,
    )
    assert result.run.run.status == "succeeded"
    assert run_repository.finished_error_count == 0
    assert "live_crawl_anomaly_count" not in run_repository.finished_summary
