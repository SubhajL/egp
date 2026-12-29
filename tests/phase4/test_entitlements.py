from __future__ import annotations

import base64
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import text

from tests.support.app_factory import create_test_app as create_app
from egp_db.repositories.project_repo import build_project_upsert_record
from egp_shared_types.enums import ProcurementType, ProjectState, UserRole

TENANT_ID = "11111111-1111-1111-1111-111111111111"


def _create_client(tmp_path, *, email_sender=None) -> TestClient:
    database_url = f"sqlite+pysqlite:///{tmp_path / 'phase4-entitlements.sqlite3'}"
    return TestClient(
        create_app(
            artifact_root=tmp_path,
            database_url=database_url,
            auth_required=False,
            notification_email_sender=email_sender,
        )
    )


def _seed_subscription(
    client: TestClient,
    *,
    tenant_id: str = TENANT_ID,
    plan_code: str,
    keyword_limit: int | None,
    billing_period_start: date,
    billing_period_end: date,
    status: str = "active",
) -> None:
    record_id = str(uuid4())
    now = datetime.now(UTC).isoformat()
    with client.app.state.db_engine.begin() as connection:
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
                    :id,
                    :tenant_id,
                    :record_number,
                    :plan_code,
                    'paid',
                    :billing_period_start,
                    :billing_period_end,
                    'THB',
                    '1500.00',
                    :created_at,
                    :updated_at
                )
                """
            ),
            {
                "id": record_id,
                "tenant_id": tenant_id,
                "record_number": f"INV-{record_id[:8]}",
                "plan_code": plan_code,
                "billing_period_start": billing_period_start.isoformat(),
                "billing_period_end": billing_period_end.isoformat(),
                "created_at": now,
                "updated_at": now,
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
                    :id,
                    :tenant_id,
                    :billing_record_id,
                    :plan_code,
                    :status,
                    :billing_period_start,
                    :billing_period_end,
                    :keyword_limit,
                    :activated_at,
                    :created_at,
                    :updated_at
                )
                """
            ),
            {
                "id": str(uuid4()),
                "tenant_id": tenant_id,
                "billing_record_id": record_id,
                "plan_code": plan_code,
                "status": status,
                "billing_period_start": billing_period_start.isoformat(),
                "billing_period_end": billing_period_end.isoformat(),
                "keyword_limit": keyword_limit,
                "activated_at": now,
                "created_at": now,
                "updated_at": now,
            },
        )


def _seed_profile(
    client: TestClient,
    *,
    profile_id: str,
    name: str,
    is_active: bool,
    keywords: list[str],
    tenant_id: str = TENANT_ID,
    enabled_by_user: bool | None = None,
) -> None:
    resolved_enabled_by_user = is_active if enabled_by_user is None else enabled_by_user
    with client.app.state.db_engine.begin() as connection:
        connection.execute(
            text(
                """
                INSERT INTO crawl_profiles (
                    id,
                    tenant_id,
                    name,
                    profile_type,
                    enabled_by_user,
                    is_active,
                    max_pages_per_keyword,
                    close_consulting_after_days,
                    close_stale_after_days,
                    created_at,
                    updated_at
                ) VALUES (
                    :id,
                    :tenant_id,
                    :name,
                    'tor',
                    :enabled_by_user,
                    :is_active,
                    15,
                    30,
                    45,
                    :created_at,
                    :updated_at
                )
                """
            ),
            {
                "id": profile_id,
                "tenant_id": tenant_id,
                "name": name,
                "enabled_by_user": resolved_enabled_by_user,
                "is_active": is_active,
                "created_at": "2026-04-05T00:00:00+00:00",
                "updated_at": "2026-04-05T00:00:00+00:00",
            },
        )
        for position, keyword in enumerate(keywords, start=1):
            connection.execute(
                text(
                    """
                    INSERT INTO crawl_profile_keywords (
                        id,
                        profile_id,
                        keyword,
                        position,
                        created_at
                    ) VALUES (
                        :id,
                        :profile_id,
                        :keyword,
                        :position,
                        :created_at
                    )
                    """
                ),
                {
                    "id": str(uuid4()),
                    "profile_id": profile_id,
                    "keyword": keyword,
                    "position": position,
                    "created_at": "2026-04-05T00:00:00+00:00",
                },
            )


def _seed_project(client: TestClient, *, tenant_id: str = TENANT_ID):
    return client.app.state.project_repository.upsert_project(
        build_project_upsert_record(
            tenant_id=tenant_id,
            project_number=f"EGP-2026-{uuid4().hex[:6]}",
            search_name="ระบบข้อมูลกลาง",
            detail_name="ระบบข้อมูลกลาง",
            project_name="ระบบข้อมูลกลาง",
            organization_name="กรมตัวอย่าง",
            proposal_submission_date="2026-05-01",
            budget_amount="1500000.00",
            procurement_type=ProcurementType.SERVICES,
            project_state=ProjectState.OPEN_INVITATION,
        ),
        source_status_text="ประกาศเชิญชวน",
    )


def _ingest_document(
    client: TestClient,
    *,
    project_id: str,
    content: bytes,
    file_name: str = "tor.pdf",
) -> dict[str, object]:
    from tests.support.artifact_fixtures import valid_pdf

    payload = (
        valid_pdf(content.decode("utf-8", errors="replace"))
        if file_name.lower().endswith(".pdf") and not content.startswith(b"%PDF-")
        else content
    )
    response = client.post(
        "/v1/documents/ingest",
        json={
            "tenant_id": TENANT_ID,
            "project_id": project_id,
            "file_name": file_name,
            "content_base64": base64.b64encode(payload).decode("ascii"),
            "source_label": "เอกสารประกวดราคา",
            "source_status_text": "ประกาศเชิญชวน",
        },
    )
    assert response.status_code in {200, 201}
    return response.json()


def test_rules_snapshot_includes_subscription_and_keyword_usage(tmp_path) -> None:
    client = _create_client(tmp_path)
    today = date.today()
    _seed_subscription(
        client,
        plan_code="monthly_membership",
        keyword_limit=5,
        billing_period_start=today - timedelta(days=1),
        billing_period_end=today + timedelta(days=29),
    )
    _seed_profile(
        client,
        profile_id="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
        name="TOR",
        is_active=True,
        keywords=[
            "ระบบข้อมูล",
            "สุขภาพ",
            "analytics",
            "cloud",
            "procurement",
            "erp",
        ],
    )
    _seed_profile(
        client,
        profile_id="bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
        name="Inactive",
        is_active=False,
        keywords=["ไม่ควรถูกนับ"],
    )

    response = client.get("/v1/rules", params={"tenant_id": TENANT_ID})

    assert response.status_code == 200
    body = response.json()
    assert body["entitlements"]["plan_code"] == "monthly_membership"
    assert body["entitlements"]["subscription_status"] == "active"
    assert body["entitlements"]["has_active_subscription"] is True
    assert body["entitlements"]["keyword_limit"] is None
    assert body["entitlements"]["active_keyword_count"] == 6
    assert body["entitlements"]["remaining_keyword_slots"] is None
    assert body["entitlements"]["over_keyword_limit"] is False
    assert body["entitlements"]["active_keywords"] == [
        "ระบบข้อมูล",
        "สุขภาพ",
        "analytics",
        "cloud",
        "procurement",
        "erp",
    ]
    assert body["entitlements"]["runs_allowed"] is True
    assert body["entitlements"]["exports_allowed"] is True
    assert body["entitlements"]["document_download_allowed"] is True
    assert body["entitlements"]["notifications_allowed"] is True


def test_monthly_reinstatement_makes_historical_groups_runnable(tmp_path) -> None:
    client = _create_client(tmp_path)
    today = date.today()
    _seed_subscription(
        client,
        plan_code="monthly_membership",
        keyword_limit=None,
        billing_period_start=today - timedelta(days=1),
        billing_period_end=today + timedelta(days=29),
    )
    _seed_profile(
        client,
        profile_id="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
        name="Historical group",
        is_active=True,
        enabled_by_user=True,
        keywords=["analytics"],
    )

    response = client.get("/v1/rules", params={"tenant_id": TENANT_ID})

    assert response.status_code == 200
    body = response.json()
    assert body["entitlements"]["saved_keyword_count"] == 1
    assert body["entitlements"]["enabled_keyword_count"] == 1
    assert body["entitlements"]["runnable_keyword_count"] == 1
    assert body["entitlements"]["runnable_keywords"] == ["analytics"]
    assert body["profiles"][0]["effective_status"] == "running"
    assert body["profiles"][0]["status_reason"] is None


def test_user_paused_group_stays_paused_after_reinstatement(tmp_path) -> None:
    client = _create_client(tmp_path)
    today = date.today()
    _seed_subscription(
        client,
        plan_code="monthly_membership",
        keyword_limit=None,
        billing_period_start=today - timedelta(days=1),
        billing_period_end=today + timedelta(days=29),
    )
    _seed_profile(
        client,
        profile_id="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
        name="User paused",
        is_active=False,
        enabled_by_user=False,
        keywords=["analytics"],
    )

    response = client.get("/v1/rules", params={"tenant_id": TENANT_ID})

    assert response.status_code == 200
    body = response.json()
    assert body["entitlements"]["saved_keyword_count"] == 1
    assert body["entitlements"]["enabled_keyword_count"] == 0
    assert body["entitlements"]["runnable_keyword_count"] == 0
    assert body["profiles"][0]["enabled_by_user"] is False
    assert body["profiles"][0]["effective_status"] == "paused_by_user"
    assert body["profiles"][0]["status_reason"] is None


def test_free_trial_snapshot_limits_exports_downloads_and_notifications(
    tmp_path,
) -> None:
    client = _create_client(tmp_path)
    today = date.today()
    _seed_subscription(
        client,
        plan_code="free_trial",
        keyword_limit=1,
        billing_period_start=today - timedelta(days=1),
        billing_period_end=today + timedelta(days=5),
    )
    _seed_profile(
        client,
        profile_id="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
        name="TOR",
        is_active=True,
        keywords=["ระบบข้อมูล"],
    )

    response = client.get("/v1/rules", params={"tenant_id": TENANT_ID})

    assert response.status_code == 200
    body = response.json()
    assert body["entitlements"]["plan_code"] == "free_trial"
    assert body["entitlements"]["plan_label"] == "Free Trial"
    assert body["entitlements"]["keyword_limit"] == 1
    assert body["entitlements"]["runs_allowed"] is True
    assert body["entitlements"]["exports_allowed"] is False
    assert body["entitlements"]["document_download_allowed"] is False
    assert body["entitlements"]["notifications_allowed"] is False


def test_one_time_cycle_excludes_old_groups_without_mutation(tmp_path) -> None:
    client = _create_client(tmp_path)
    today = date.today()
    _seed_subscription(
        client,
        plan_code="one_time_search_pack",
        keyword_limit=1,
        billing_period_start=today - timedelta(days=7),
        billing_period_end=today - timedelta(days=5),
        status="expired",
    )
    _seed_subscription(
        client,
        plan_code="one_time_search_pack",
        keyword_limit=1,
        billing_period_start=today - timedelta(days=1),
        billing_period_end=today + timedelta(days=1),
    )
    _seed_profile(
        client,
        profile_id="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
        name="Previous one-time cycle",
        is_active=True,
        keywords=["ระบบสารสนเทศ"],
    )

    response = client.get("/v1/rules", params={"tenant_id": TENANT_ID})

    assert response.status_code == 200
    body = response.json()
    assert body["entitlements"]["plan_code"] == "one_time_search_pack"
    assert body["entitlements"]["active_keyword_count"] == 0
    assert body["entitlements"]["remaining_keyword_slots"] == 1
    assert body["entitlements"]["active_keywords"] == []
    assert body["profiles"][0]["enabled_by_user"] is True
    assert body["profiles"][0]["is_active"] is True
    assert body["profiles"][0]["effective_status"] == "paused_by_plan"
    assert body["profiles"][0]["status_reason"] == "outside_current_plan_cycle"
    with client.app.state.db_engine.connect() as connection:
        stored_state = connection.execute(
            text(
                """
                SELECT enabled_by_user, is_active
                FROM crawl_profiles
                WHERE id = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
                """
            )
        ).one()
    assert tuple(stored_state) == (True, True)


def test_future_one_time_renewal_does_not_retire_current_cycle_profile(
    tmp_path,
) -> None:
    client = _create_client(tmp_path)
    today = date.today()
    _seed_subscription(
        client,
        plan_code="one_time_search_pack",
        keyword_limit=1,
        billing_period_start=today - timedelta(days=1),
        billing_period_end=today + timedelta(days=1),
    )
    _seed_subscription(
        client,
        plan_code="one_time_search_pack",
        keyword_limit=1,
        billing_period_start=today + timedelta(days=2),
        billing_period_end=today + timedelta(days=4),
        status="pending_activation",
    )
    _seed_profile(
        client,
        profile_id="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
        name="Current one-time cycle",
        is_active=True,
        keywords=["ระบบสารสนเทศ"],
    )

    response = client.get("/v1/rules", params={"tenant_id": TENANT_ID})

    assert response.status_code == 200
    body = response.json()
    assert body["entitlements"]["plan_code"] == "one_time_search_pack"
    assert body["entitlements"]["active_keyword_count"] == 1
    assert body["entitlements"]["remaining_keyword_slots"] == 0
    assert body["entitlements"]["active_keywords"] == ["ระบบสารสนเทศ"]
    assert body["profiles"][0]["is_active"] is True


def test_expired_monthly_membership_falls_back_to_free_trial_with_archive_access(
    tmp_path,
) -> None:
    client = _create_client(tmp_path)
    today = date.today()
    _seed_subscription(
        client,
        plan_code="monthly_membership",
        keyword_limit=5,
        billing_period_start=today - timedelta(days=35),
        billing_period_end=today - timedelta(days=6),
        status="expired",
    )
    _seed_profile(
        client,
        profile_id="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
        name="Expired monthly profile",
        is_active=True,
        keywords=["ระบบข้อมูล", "สุขภาพ"],
    )
    project = _seed_project(client)
    created = _ingest_document(client, project_id=project.id, content=b"tor-v1")
    document_id = created["document"]["id"]

    rules_response = client.get("/v1/rules", params={"tenant_id": TENANT_ID})
    export_response = client.get("/v1/exports/excel", params={"tenant_id": TENANT_ID})
    download_response = client.get(
        f"/v1/documents/{document_id}/download",
        params={"tenant_id": TENANT_ID},
    )

    assert rules_response.status_code == 200
    body = rules_response.json()
    assert body["entitlements"]["plan_code"] == "free_trial"
    assert body["entitlements"]["plan_label"] == "Free Trial"
    assert body["entitlements"]["subscription_status"] == "active"
    assert body["entitlements"]["has_active_subscription"] is True
    assert body["entitlements"]["keyword_limit"] == 1
    assert body["entitlements"]["active_keyword_count"] == 0
    assert body["entitlements"]["remaining_keyword_slots"] == 1
    assert body["entitlements"]["active_keywords"] == []
    assert body["entitlements"]["runs_allowed"] is True
    assert body["entitlements"]["exports_allowed"] is True
    assert body["entitlements"]["document_download_allowed"] is True
    assert body["entitlements"]["notifications_allowed"] is False
    assert body["profiles"][0]["enabled_by_user"] is True
    assert body["profiles"][0]["is_active"] is True
    assert body["profiles"][0]["effective_status"] == "paused_by_plan"
    assert body["profiles"][0]["status_reason"] == "outside_current_plan_cycle"
    assert export_response.status_code == 200
    assert download_response.status_code == 200


def test_expired_one_time_pack_falls_back_to_free_trial_with_archive_access(
    tmp_path,
) -> None:
    client = _create_client(tmp_path)
    today = date.today()
    _seed_subscription(
        client,
        plan_code="one_time_search_pack",
        keyword_limit=1,
        billing_period_start=today - timedelta(days=8),
        billing_period_end=today - timedelta(days=6),
        status="expired",
    )
    _seed_profile(
        client,
        profile_id="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
        name="Expired one-time profile",
        is_active=True,
        keywords=["ระบบสารสนเทศ"],
    )

    response = client.get("/v1/rules", params={"tenant_id": TENANT_ID})

    assert response.status_code == 200
    body = response.json()
    assert body["entitlements"]["plan_code"] == "free_trial"
    assert body["entitlements"]["plan_label"] == "Free Trial"
    assert body["entitlements"]["subscription_status"] == "active"
    assert body["entitlements"]["has_active_subscription"] is True
    assert body["entitlements"]["keyword_limit"] == 1
    assert body["entitlements"]["active_keyword_count"] == 0
    assert body["entitlements"]["remaining_keyword_slots"] == 1
    assert body["entitlements"]["active_keywords"] == []
    assert body["entitlements"]["runs_allowed"] is True
    assert body["entitlements"]["exports_allowed"] is True
    assert body["entitlements"]["document_download_allowed"] is True
    assert body["entitlements"]["notifications_allowed"] is False
    assert body["profiles"][0]["enabled_by_user"] is True
    assert body["profiles"][0]["is_active"] is True
    assert body["profiles"][0]["effective_status"] == "paused_by_plan"
    assert body["profiles"][0]["status_reason"] == "outside_current_plan_cycle"


def test_cancelled_replaced_subscription_does_not_win_entitlement_selection(
    tmp_path,
) -> None:
    client = _create_client(tmp_path)
    today = date.today()
    _seed_subscription(
        client,
        plan_code="one_time_search_pack",
        keyword_limit=1,
        billing_period_start=today,
        billing_period_end=today + timedelta(days=2),
        status="cancelled",
    )
    _seed_subscription(
        client,
        plan_code="monthly_membership",
        keyword_limit=None,
        billing_period_start=today,
        billing_period_end=today + timedelta(days=29),
        status="active",
    )

    response = client.get("/v1/rules", params={"tenant_id": TENANT_ID})

    assert response.status_code == 200
    body = response.json()
    assert body["entitlements"]["plan_code"] == "monthly_membership"
    assert body["entitlements"]["keyword_limit"] is None


def test_run_creation_requires_active_subscription(tmp_path) -> None:
    client = _create_client(tmp_path)

    response = client.post(
        "/v1/runs",
        json={"tenant_id": TENANT_ID, "trigger_type": "manual"},
    )

    assert response.status_code == 403
    assert response.json()["detail"] == "active subscription required for runs"


def test_run_creation_requires_keyword_in_current_cycle(tmp_path) -> None:
    client = _create_client(tmp_path)
    today = date.today()
    _seed_subscription(
        client,
        plan_code="one_time_search_pack",
        keyword_limit=1,
        billing_period_start=today - timedelta(days=1),
        billing_period_end=today + timedelta(days=1),
    )

    response = client.post(
        "/v1/runs",
        json={"tenant_id": TENANT_ID, "trigger_type": "manual"},
    )

    assert response.status_code == 403
    assert (
        response.json()["detail"] == "at least one active keyword is required for runs"
    )


def test_discover_task_keyword_must_be_entitled(tmp_path) -> None:
    client = _create_client(tmp_path)
    today = date.today()
    _seed_subscription(
        client,
        plan_code="monthly_membership",
        keyword_limit=None,
        billing_period_start=today - timedelta(days=1),
        billing_period_end=today + timedelta(days=29),
    )
    _seed_profile(
        client,
        profile_id="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
        name="TOR",
        is_active=True,
        keywords=["โรงพยาบาล"],
    )

    created = client.post(
        "/v1/runs",
        json={"tenant_id": TENANT_ID, "trigger_type": "manual"},
    )
    assert created.status_code == 201
    run_id = created.json()["run"]["id"]

    allowed = client.post(
        f"/v1/runs/{run_id}/tasks",
        params={"tenant_id": TENANT_ID},
        json={"task_type": "discover", "keyword": "โรงพยาบาล", "payload": {"page": 1}},
    )
    denied = client.post(
        f"/v1/runs/{run_id}/tasks",
        params={"tenant_id": TENANT_ID},
        json={"task_type": "discover", "keyword": "รถดับเพลิง", "payload": {"page": 1}},
    )

    assert allowed.status_code == 201
    assert denied.status_code == 403
    assert denied.json()["detail"] == "discover keyword is not entitled for tenant"


def test_over_limit_profiles_block_new_discover_tasks(tmp_path) -> None:
    client = _create_client(tmp_path)
    today = date.today()
    _seed_subscription(
        client,
        plan_code="free_trial",
        keyword_limit=1,
        billing_period_start=today - timedelta(days=1),
        billing_period_end=today + timedelta(days=29),
    )
    _seed_profile(
        client,
        profile_id="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
        name="TOR-A",
        is_active=True,
        keywords=["kw1", "kw2", "kw3"],
    )
    _seed_profile(
        client,
        profile_id="bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
        name="TOR-B",
        is_active=True,
        keywords=["kw4", "kw5", "kw6"],
    )

    rules = client.get("/v1/rules", params={"tenant_id": TENANT_ID})
    assert rules.status_code == 200
    rules_body = rules.json()
    assert rules_body["entitlements"]["saved_keyword_count"] == 6
    assert rules_body["entitlements"]["enabled_keyword_count"] == 6
    assert rules_body["entitlements"]["runnable_keyword_count"] == 0
    assert rules_body["entitlements"]["runnable_keywords"] == []
    assert {profile["effective_status"] for profile in rules_body["profiles"]} == {
        "blocked_quota"
    }
    assert {profile["status_reason"] for profile in rules_body["profiles"]} == {
        "keyword_limit_exceeded"
    }

    created = client.post(
        "/v1/runs",
        json={"tenant_id": TENANT_ID, "trigger_type": "manual"},
    )
    assert created.status_code == 403
    assert created.json()["detail"] == "active keyword configuration exceeds plan limit"


def test_save_group_without_subscription_queues_no_jobs(tmp_path) -> None:
    client = _create_client(tmp_path)

    response = client.post(
        "/v1/rules/profiles",
        json={
            "tenant_id": TENANT_ID,
            "name": "Keyword Watchlist",
            "profile_type": "custom",
            "is_active": True,
            "keywords": ["analytics"],
        },
    )

    assert response.status_code == 201
    assert response.json()["enabled_by_user"] is True
    assert response.json()["effective_status"] == "paused_by_plan"
    assert response.json()["status_reason"] == "subscription_inactive"
    with client.app.state.db_engine.connect() as connection:
        job_count = connection.execute(
            text("SELECT count(*) FROM discovery_jobs")
        ).scalar_one()
    assert job_count == 0


def test_inactive_profile_creation_is_allowed_without_subscription(tmp_path) -> None:
    client = _create_client(tmp_path)

    response = client.post(
        "/v1/rules/profiles",
        json={
            "tenant_id": TENANT_ID,
            "name": "Draft Watchlist",
            "profile_type": "custom",
            "is_active": False,
            "keywords": ["analytics"],
        },
    )

    assert response.status_code == 201
    assert response.json()["is_active"] is False
    assert response.json()["keywords"] == ["analytics"]


def test_active_profile_creation_with_pending_activation_is_saved_for_later(
    tmp_path,
) -> None:
    client = _create_client(tmp_path)
    future_start = date.today() + timedelta(days=3)
    _seed_subscription(
        client,
        plan_code="one_time_search_pack",
        keyword_limit=1,
        billing_period_start=future_start,
        billing_period_end=future_start + timedelta(days=2),
        status="active",
    )

    response = client.post(
        "/v1/rules/profiles",
        json={
            "tenant_id": TENANT_ID,
            "name": "Future Watchlist",
            "profile_type": "custom",
            "is_active": True,
            "keywords": ["analytics"],
        },
    )

    assert response.status_code == 201
    assert response.json()["enabled_by_user"] is True
    assert response.json()["effective_status"] == "paused_by_plan"
    assert response.json()["status_reason"] == "subscription_inactive"


def test_export_requires_active_subscription(tmp_path) -> None:
    client = _create_client(tmp_path)
    _seed_project(client)

    response = client.get("/v1/exports/excel", params={"tenant_id": TENANT_ID})

    assert response.status_code == 403
    assert response.json()["detail"] == "active subscription required for exports"


def test_free_trial_export_is_denied_by_exports_capability(tmp_path) -> None:
    client = _create_client(tmp_path)
    today = date.today()
    _seed_subscription(
        client,
        plan_code="free_trial",
        keyword_limit=1,
        billing_period_start=today - timedelta(days=1),
        billing_period_end=today + timedelta(days=5),
    )
    _seed_project(client)

    response = client.get("/v1/exports/excel", params={"tenant_id": TENANT_ID})

    assert response.status_code == 403
    assert (
        response.json()["detail"]
        == "exports capability is not included in current plan"
    )


def test_document_download_requires_active_subscription(tmp_path) -> None:
    client = _create_client(tmp_path)
    project = _seed_project(client)
    created = _ingest_document(client, project_id=project.id, content=b"tor-v1")
    document_id = created["document"]["id"]

    response = client.get(
        f"/v1/documents/{document_id}/download",
        params={"tenant_id": TENANT_ID},
    )

    assert response.status_code == 403
    assert (
        response.json()["detail"]
        == "active subscription required for document downloads"
    )


def test_free_trial_document_download_is_denied_by_download_capability(
    tmp_path,
) -> None:
    client = _create_client(tmp_path)
    today = date.today()
    _seed_subscription(
        client,
        plan_code="free_trial",
        keyword_limit=1,
        billing_period_start=today - timedelta(days=1),
        billing_period_end=today + timedelta(days=5),
    )
    project = _seed_project(client)
    created = _ingest_document(client, project_id=project.id, content=b"tor-v1")
    document_id = created["document"]["id"]

    response = client.get(
        f"/v1/documents/{document_id}/download",
        params={"tenant_id": TENANT_ID},
    )

    assert response.status_code == 403
    assert (
        response.json()["detail"]
        == "document downloads capability is not included in current plan"
    )


def test_free_trial_document_download_link_is_denied_by_download_capability(
    tmp_path,
) -> None:
    client = _create_client(tmp_path)
    today = date.today()
    _seed_subscription(
        client,
        plan_code="free_trial",
        keyword_limit=1,
        billing_period_start=today - timedelta(days=1),
        billing_period_end=today + timedelta(days=5),
    )
    project = _seed_project(client)
    created = _ingest_document(client, project_id=project.id, content=b"tor-v1")
    document_id = created["document"]["id"]

    response = client.get(
        f"/v1/documents/{document_id}/download-link",
        params={"tenant_id": TENANT_ID},
    )

    assert response.status_code == 403
    assert (
        response.json()["detail"]
        == "document downloads capability is not included in current plan"
    )


def test_notifications_are_suppressed_when_entitlement_inactive(tmp_path) -> None:
    sent: list[str] = []
    client = _create_client(
        tmp_path, email_sender=lambda *, to, subject, body: sent.append(to)
    )
    client.app.state.notification_repository.create_user(
        tenant_id=TENANT_ID,
        email="ops@example.com",
        role=UserRole.OWNER,
    )
    project = _seed_project(client)

    first = _ingest_document(
        client, project_id=project.id, content=b"tor-v1", file_name="tor-v1.pdf"
    )
    second = _ingest_document(
        client, project_id=project.id, content=b"tor-v2", file_name="tor-v2.pdf"
    )

    notifications = client.app.state.notification_repository.list_for_tenant(TENANT_ID)

    assert first["created"] is True
    assert second["created"] is True
    assert notifications == []
    assert sent == []


def test_free_trial_notifications_are_suppressed_by_notifications_capability(
    tmp_path,
) -> None:
    sent: list[str] = []
    client = _create_client(
        tmp_path, email_sender=lambda *, to, subject, body: sent.append(to)
    )
    today = date.today()
    _seed_subscription(
        client,
        plan_code="free_trial",
        keyword_limit=1,
        billing_period_start=today - timedelta(days=1),
        billing_period_end=today + timedelta(days=5),
    )
    client.app.state.notification_repository.create_user(
        tenant_id=TENANT_ID,
        email="ops@example.com",
        role=UserRole.OWNER,
    )
    project = _seed_project(client)

    first = _ingest_document(
        client, project_id=project.id, content=b"tor-v1", file_name="tor-v1.pdf"
    )
    second = _ingest_document(
        client, project_id=project.id, content=b"tor-v2", file_name="tor-v2.pdf"
    )

    notifications = client.app.state.notification_repository.list_for_tenant(TENANT_ID)

    assert first["created"] is True
    assert second["created"] is True
    assert notifications == []
    assert sent == []
