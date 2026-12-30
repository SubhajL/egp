"""U8f acceptance tests: the executable agent runtime and the shadow producer.

Two things turn U8 from a library into a running system:

* `agent_runtime` — claim over HTTPS, crawl locally, renew while the browser
  works, submit the result. This is what makes `CrawlerAgentApiClient` an agent.
* `agent_shadow` — the dual-report producer, which had no implementation when the
  shadow *contract* landed.

The browser is injected in every test here. That is not a shortcut around
integration: the crawl itself is covered by the discovery workflow's own suite, and
what these tests pin is the loop's control flow — lease renewal, failure
classification, and the rule that an observation must never fail a real crawl.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest


class _FakeClaim:
    contract_version = "v1"
    job_id = "job-1"
    tenant_id = "11111111-1111-1111-1111-111111111111"
    profile_id = "profile-1"
    profile_type = "custom"
    keyword = "ครุภัณฑ์"
    trigger_type = "manual"
    live = True
    recrawl_request_id = None
    claim_token = "token-1"
    lease_expires_at = "2099-01-01T00:00:00+00:00"
    attempt_count = 0


class _FakeClient:
    def __init__(self, *, claims=None, renew_error=None, submit_error=None) -> None:
        self._claims = list(claims if claims is not None else [_FakeClaim()])
        self._renew_error = renew_error
        self._submit_error = submit_error
        self.submitted: list[dict] = []
        self.renewals = 0

    def claim(self, *, agent_id, lease_seconds=300.0):
        return self._claims.pop(0) if self._claims else None

    def renew(self, *, claim, lease_seconds=300.0):
        self.renewals += 1
        if self._renew_error is not None:
            raise self._renew_error
        return claim

    def submit_result(self, *, claim, idempotency_key, envelope):
        if self._submit_error is not None:
            raise self._submit_error
        self.submitted.append(
            {"claim": claim, "idempotency_key": idempotency_key, "envelope": envelope}
        )
        return None


def _envelope_executor(claim):
    return {"kind": "discovery", "payload": {"projects": []}}


# ----------------------------------------------------------------------
# the loop
# ----------------------------------------------------------------------


def test_the_runtime_claims_crawls_and_submits() -> None:
    from egp_worker.agent_runtime import run_once

    client = _FakeClient()
    assert (
        run_once(client=client, executor=_envelope_executor, agent_id="canary")
        == "applied"
    )
    assert len(client.submitted) == 1
    # Stable per claim attempt, so a retried delivery is a replay not a second result.
    assert client.submitted[0]["idempotency_key"] == "agent:job-1:token-1"


def test_the_runtime_reports_idle_when_nothing_is_due() -> None:
    """Control: a loop that always claimed would pass the test above and fail here."""

    from egp_worker.agent_runtime import run_once

    client = _FakeClient(claims=[])
    assert (
        run_once(client=client, executor=_envelope_executor, agent_id="canary")
        == "idle"
    )
    assert client.submitted == []


def test_a_failed_crawl_submits_no_result() -> None:
    """The job's lease then expires and it becomes claimable again — the existing
    at-least-once behaviour. Submitting anything here would record a result for a
    crawl that did not happen."""

    from egp_worker.agent_runtime import run_once

    def _explode(claim):
        raise RuntimeError("browser died")

    client = _FakeClient()
    assert (
        run_once(client=client, executor=_explode, agent_id="canary") == "crawl_failed"
    )
    assert client.submitted == []


def test_a_lost_lease_during_the_crawl_abandons_the_result() -> None:
    """A 409 during renewal means someone else owns the job. Continuing would burn
    e-GP traffic on a result the API will refuse."""

    from egp_worker.agent_client import AgentClaimRejectedError
    from egp_worker.agent_runtime import run_once

    client = _FakeClient(renew_error=AgentClaimRejectedError("stale"))

    def _slow(claim):
        import time

        time.sleep(0.25)
        return {"kind": "discovery", "payload": {"projects": []}}

    outcome = run_once(
        client=client,
        executor=_slow,
        agent_id="canary",
        renew_interval_seconds=0.05,
    )
    assert outcome == "lease_lost"
    assert client.submitted == []


def test_the_runtime_renews_the_lease_while_the_crawl_runs() -> None:
    """A discovery crawl outlasts a claim lease, so without renewal the job would
    be reclaimed mid-crawl."""

    from egp_worker.agent_runtime import run_once

    client = _FakeClient()

    def _slow(claim):
        import time

        time.sleep(0.3)
        return {"kind": "discovery", "payload": {"projects": []}}

    assert (
        run_once(
            client=client,
            executor=_slow,
            agent_id="canary",
            renew_interval_seconds=0.05,
        )
        == "applied"
    )
    assert client.renewals >= 2


def test_transient_renewal_failures_cancel_at_last_confirmed_expiry() -> None:
    from egp_worker.agent_client import AgentTransportError
    from egp_worker.agent_runtime import run_once

    class ExpiringClaim(_FakeClaim):
        lease_expires_at = (datetime.now(UTC) + timedelta(seconds=0.12)).isoformat()

    client = _FakeClient(
        claims=[ExpiringClaim()],
        renew_error=AgentTransportError("control plane unavailable"),
    )

    class CancellableExecutor:
        cancelled = False

        def execute_cancellable(self, claim, *, cancellation_event):
            del claim
            assert cancellation_event.wait(timeout=1)
            self.cancelled = True
            return {"kind": "discovery", "payload": {"projects": []}}

    executor = CancellableExecutor()
    outcome = run_once(
        client=client,
        executor=executor,
        agent_id="canary",
        renew_interval_seconds=0.02,
    )

    assert outcome == "lease_lost"
    assert executor.cancelled is True
    assert client.submitted == []


def test_expired_claim_never_starts_the_executor() -> None:
    from egp_worker.agent_runtime import run_once

    class ExpiredClaim(_FakeClaim):
        lease_expires_at = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()

    calls: list[object] = []

    def executor(claim):
        calls.append(claim)
        return {"kind": "discovery", "payload": {"projects": []}}

    outcome = run_once(
        client=_FakeClient(claims=[ExpiredClaim()]),
        executor=executor,
        agent_id="canary",
    )

    assert outcome == "lease_lost"
    assert calls == []


def test_agent_evidence_close_failure_does_not_mask_completed_work() -> None:
    from egp_worker.agent_runtime import _close_evidence_writer_safely

    class BrokenWriter:
        def close(self) -> None:
            raise OSError("disk disappeared")

    class RecordingRepository:
        updates: list[tuple[str, dict[str, object]]] = []

        def update_run_summary(self, run_id: str, *, summary_json) -> None:
            self.updates.append((run_id, summary_json))

    repository = RecordingRepository()
    _close_evidence_writer_safely(
        writer=BrokenWriter(),
        run_repository=repository,
        run_id="run-1",
    )

    assert repository.updates == [("run-1", {"evidence_close_error_type": "OSError"})]


def test_the_loop_stops_on_a_disabled_protocol_and_on_auth_failure() -> None:
    """Neither is retryable, and hammering a switched-off endpoint is exactly what
    the typed errors exist to prevent."""

    from egp_worker.agent_client import AgentAuthError, AgentProtocolDisabledError
    from egp_worker.agent_runtime import run_loop

    for error in (AgentProtocolDisabledError("off"), AgentAuthError("bad token")):

        class _Refuses:
            def claim(self, *, agent_id, lease_seconds=300.0):
                raise error

        counts = run_loop(
            client=_Refuses(),
            executor=_envelope_executor,
            agent_id="canary",
            max_iterations=10,
            sleeper=lambda _s: None,
        )
        assert counts == {"stopped": 1}


def test_the_loop_backs_off_and_continues_after_a_transport_error() -> None:
    """The control plane being briefly unwell must not stop the crawler — the
    opposite response to auth/disabled, which is the point of the distinction."""

    from egp_worker.agent_client import AgentTransportError
    from egp_worker.agent_runtime import run_loop

    class _FlakyThenIdle:
        def __init__(self) -> None:
            self.calls = 0

        def claim(self, *, agent_id, lease_seconds=300.0):
            self.calls += 1
            if self.calls == 1:
                raise AgentTransportError("connection reset")
            return None

    slept: list[float] = []
    counts = run_loop(
        client=_FlakyThenIdle(),
        executor=_envelope_executor,
        agent_id="canary",
        max_iterations=2,
        sleeper=slept.append,
    )
    assert counts["transport_error"] == 1
    assert counts["idle"] == 1
    assert slept, "a transport error must back off before retrying"


def test_agent_runtime_main_and_browser_executor_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """T13 (PR-1F): main() exits 2 before constructing/calling client or executor,
    and _build_browser_executor() raises AgentRuntimeContainedError directly."""

    from egp_worker import agent_client, agent_runtime

    claim_calls: list[str] = []
    exec_calls: list[object] = []

    class _TrackingClient(_FakeClient):
        def claim(self, *, agent_id, lease_seconds=300.0):
            claim_calls.append(agent_id)
            return super().claim(agent_id=agent_id, lease_seconds=lease_seconds)

    def _tracking_executor(claim):
        exec_calls.append(claim)
        return _envelope_executor(claim)

    def _must_not_build_client(*args, **kwargs):
        raise AssertionError(
            "main() must fail closed before build_agent_client_from_env"
        )

    def _must_not_build_executor(*args, **kwargs):
        raise AssertionError("main() must fail closed before _build_browser_executor")

    monkeypatch.setattr(
        agent_client, "build_agent_client_from_env", _must_not_build_client
    )
    monkeypatch.setattr(
        agent_runtime, "_build_browser_executor", _must_not_build_executor
    )

    for argv in (["--once"], []):
        rc = agent_runtime.main(
            argv, client=_TrackingClient(), executor=_tracking_executor
        )
        assert rc == 2
        err = capsys.readouterr().err.lower()
        assert "contained" in err or "disabled" in err

    assert agent_runtime.main(["--once"]) == 2
    assert claim_calls == []
    assert exec_calls == []

    # Restore real _build_browser_executor and verify it fails closed before DB touch.
    monkeypatch.undo()
    from egp_db.repositories import run_repo

    def _must_not_open_db(*args, **kwargs):
        raise AssertionError("_build_browser_executor must not open DB repositories")

    monkeypatch.setattr(run_repo, "create_run_repository", _must_not_open_db)
    with pytest.raises(agent_runtime.AgentRuntimeContainedError):
        agent_runtime._build_browser_executor()


def test_agent_runtime_loop_stops_cleanly_against_contained_api(
    tmp_path,
) -> None:
    """T14 (PR-1F): run_loop stops cleanly with {'stopped': 1} against real FastAPI
    + PG15 in both off and shadow modes, never invoking the executor."""

    from pathlib import Path
    from uuid import uuid4

    from fastapi.testclient import TestClient
    from psycopg import connect

    from egp_db.dev_postgres import TempPostgresCluster, postgres_binaries_available
    from egp_db.migration_runner import apply_migrations
    from egp_worker.agent_client import CrawlerAgentApiClient
    from egp_worker.agent_runtime import run_loop
    from tests.support.app_factory import create_test_app

    if not postgres_binaries_available():
        pytest.skip("PostgreSQL binaries are required for contained API loop test")

    repo_root = Path(__file__).resolve().parents[2]
    migrations_dir = repo_root / "packages/db/src/migrations"
    worker_token = "pr1f-runtime-loop-token"

    with TempPostgresCluster() as cluster:
        cluster.create_database("egp_pr1f_runtime_loop")
        database_url = cluster.database_url("egp_pr1f_runtime_loop")
        apply_migrations(database_url=database_url, migrations_dir=migrations_dir)

        tenant_id, profile_id, job_id = str(uuid4()), str(uuid4()), str(uuid4())
        with connect(database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "INSERT INTO tenants (id, name, slug) VALUES (%s, 'T14', %s)",
                    (tenant_id, f"t14-{tenant_id[:8]}"),
                )
                cursor.execute(
                    "INSERT INTO crawl_profiles (id, tenant_id, name, execution_backend) "
                    "VALUES (%s, %s, 'p', 'agent')",
                    (profile_id, tenant_id),
                )
                cursor.execute(
                    """
                    INSERT INTO discovery_jobs
                        (id, tenant_id, profile_id, profile_type, keyword,
                         next_attempt_at, execution_backend)
                    VALUES (%s, %s, %s, 'custom', 'ครุภัณฑ์',
                            NOW() - INTERVAL '1 minute', 'agent')
                    """,
                    (job_id, tenant_id, profile_id),
                )
            connection.commit()

        for protocol in ("off", "shadow"):
            executor_calls: list[object] = []

            def _never_run(claim):
                executor_calls.append(claim)
                raise AssertionError("executor must never run against contained API")

            app = create_test_app(
                artifact_root=tmp_path,
                database_url=database_url,
                auth_required=True,
                jwt_secret="t14-jwt",
                internal_worker_token=worker_token,
                background_runtime_mode="external",
                crawler_agent_protocol=protocol,
                bootstrap_schema=False,
            )
            with TestClient(app) as transport:
                client = CrawlerAgentApiClient(
                    base_url="http://testserver",
                    worker_token=worker_token,
                    client=transport,
                    require_https=False,
                )
                counts = run_loop(
                    client=client,
                    executor=_never_run,
                    agent_id="canary",
                    max_iterations=3,
                    sleeper=lambda _s: None,
                )
                assert counts == {"stopped": 1}
                assert executor_calls == []


def test_lease_renewer_cancels_immediately_on_disabled_or_auth_and_blocks_post_exit_submit() -> (
    None
):
    """T15 (PR-1F / B8): terminal renewal errors (disabled/auth) cancel on attempt 1,
    and a lease loss arriving during _LeaseRenewer.__exit__ blocks submit_result()."""

    import threading
    import time

    from egp_worker.agent_client import (
        AgentAuthError,
        AgentClaimRejectedError,
        AgentProtocolDisabledError,
    )
    from egp_worker.agent_runtime import run_once

    # (a) Immediate cancellation on protocol-disabled or auth errors (1 attempt only).
    for terminal_error in (
        AgentProtocolDisabledError("disabled"),
        AgentAuthError("forbidden"),
    ):
        client = _FakeClient(renew_error=terminal_error)

        class _CancellableExec:
            cancelled = False

            def execute_cancellable(self, claim, *, cancellation_event):
                del claim
                assert cancellation_event.wait(timeout=1.0)
                self.cancelled = True
                return {"kind": "discovery", "payload": {"projects": []}}

        executor = _CancellableExec()
        outcome = run_once(
            client=client,
            executor=executor,
            agent_id="canary",
            renew_interval_seconds=0.02,
        )
        assert outcome == "lease_lost"
        assert executor.cancelled is True
        assert client.renewals == 1
        assert client.submitted == []

    # (b) Rejection arriving during _LeaseRenewer.__exit__ must block submission.
    renew_entered = threading.Event()

    class _ExitRaceClient(_FakeClient):
        def renew(self, *, claim, lease_seconds=300.0):
            del claim, lease_seconds
            self.renewals += 1
            renew_entered.set()
            time.sleep(0.1)
            raise AgentClaimRejectedError("superseded during __exit__")

    race_client = _ExitRaceClient()

    def _finish_while_renew_in_flight(claim):
        del claim
        assert renew_entered.wait(timeout=2.0)
        return {"kind": "discovery", "payload": {"projects": []}}

    race_outcome = run_once(
        client=race_client,
        executor=_finish_while_renew_in_flight,
        agent_id="canary",
        renew_interval_seconds=0.01,
    )
    assert race_outcome == "lease_lost"
    assert race_client.submitted == []

    # (c) A renewal thread still alive after __exit__ join timeout marks lease
    #     lost so run_once refuses to submit an envelope with unknown lease state.
    from egp_worker.agent_runtime import _LeaseRenewer

    class _HungThread:
        def __init__(self) -> None:
            self.join_timeouts: list[float | None] = []

        def join(self, timeout: float | None = None) -> None:
            self.join_timeouts.append(timeout)

        def is_alive(self) -> bool:
            return True

    renewer = _LeaseRenewer(
        client=_FakeClient(),
        claim=_FakeClaim(),
        interval_seconds=10.0,
        lease_seconds=300.0,
    )
    hung = _HungThread()
    renewer._thread = hung  # type: ignore[assignment]
    renewer.__exit__(None, None, None)
    assert hung.join_timeouts == [5.0]
    assert renewer.lost is True
    assert renewer.cancellation_event.is_set() is True


# ----------------------------------------------------------------------
# the shadow producer
# ----------------------------------------------------------------------


class _Project:
    def __init__(self, name: str) -> None:
        self.project_number = None
        self.project_name = name
        self.organization_name = "กรมตัวอย่าง"
        self.proposal_submission_date = None
        self.budget_amount = None
        self.source_status_text = "ประกาศเชิญชวน"


def test_the_shadow_envelope_carries_the_run_id_on_every_entry() -> None:
    """`run_id` is what binds the envelope to the durable evidence the comparison
    reads. Without it the processor can only answer `unavailable`."""

    from egp_worker.agent_shadow import build_shadow_envelope

    envelope = build_shadow_envelope(
        run_id="run-1", keyword="ก", projects=[_Project("ก"), _Project("ข")]
    )
    assert envelope["kind"] == "discovery"
    entries = envelope["payload"]["projects"]
    assert len(entries) == 2
    assert {entry["run_id"] for entry in entries} == {"run-1"}
    assert {entry["project_name"] for entry in entries} == {"ก", "ข"}


def test_the_shadow_envelope_matches_what_the_comparison_expects() -> None:
    """End-to-end on the identity contract: the identities the processor derives
    from this envelope must equal those derived from the same projects. A field
    dropped here would silently produce permanent `mismatch` verdicts."""

    from egp_crawler_core.canonical_id import generate_canonical_id
    from egp_worker.agent_shadow import build_shadow_envelope

    projects = [_Project("ก"), _Project("ข")]
    envelope = build_shadow_envelope(run_id="run-1", keyword="ก", projects=projects)

    from_envelope = {
        generate_canonical_id(
            project_number=entry.get("project_number"),
            organization_name=entry.get("organization_name"),
            project_name=entry.get("project_name"),
            proposal_submission_date=entry.get("proposal_submission_date"),
            budget_amount=entry.get("budget_amount"),
        )
        for entry in envelope["payload"]["projects"]
    }
    from_projects = {
        generate_canonical_id(
            project_number=project.project_number,
            organization_name=project.organization_name,
            project_name=project.project_name,
            proposal_submission_date=project.proposal_submission_date,
            budget_amount=project.budget_amount,
        )
        for project in projects
    }
    assert from_envelope == from_projects


def test_a_shadow_report_failure_never_raises() -> None:
    """The crawl it observes has already succeeded. A parity probe that can fail a
    production crawl is worse than no parity probe."""

    from egp_worker.agent_shadow import report_shadow_result

    class _Broken:
        def submit_result(self, **kwargs):
            raise RuntimeError("control plane down")

    assert (
        report_shadow_result(
            job_id="job-1",
            tenant_id="t",
            claim_token="token-1",
            run_id="run-1",
            keyword="ก",
            projects=[_Project("ก")],
            client=_Broken(),
        )
        is False
    )


def test_a_shadow_report_uses_a_stable_idempotency_key() -> None:
    from egp_worker.agent_shadow import report_shadow_result

    class _Recording:
        def __init__(self) -> None:
            self.keys: list[str] = []

        def submit_result(self, *, claim, idempotency_key, envelope):
            self.keys.append(idempotency_key)

    client = _Recording()
    for _ in range(2):
        report_shadow_result(
            job_id="job-1",
            tenant_id="t",
            claim_token="token-1",
            run_id="run-1",
            keyword="ก",
            projects=[_Project("ก")],
            client=client,
        )
    assert client.keys == ["shadow:job-1:run-1"] * 2


# ----------------------------------------------------------------------
# the claim token actually reaches the child
# ----------------------------------------------------------------------


def test_the_dispatch_request_carries_the_claim_token() -> None:
    """The child cannot dual-report without it, and the parent cannot build the
    envelope at all (dispatch() returns None and the decoded result has no project
    bodies)."""

    from egp_api.services.discovery_dispatch import DiscoveryDispatchRequest

    request = DiscoveryDispatchRequest(
        tenant_id="t",
        profile_id="p",
        profile_type="custom",
        keyword="ก",
        claim_token="token-1",
    )
    assert request.claim_token == "token-1"


def test_shadow_reporting_is_off_unless_explicitly_enabled(monkeypatch) -> None:
    """Default-off: enabling shadow must be a deliberate operator action, not a
    side effect of deploying."""

    from egp_worker.main import _maybe_report_shadow_parity

    monkeypatch.delenv("EGP_CRAWLER_AGENT_SHADOW_REPORTING", raising=False)

    class _Boom:
        @property
        def run(self):  # pragma: no cover - must never be reached
            raise AssertionError("shadow reporting ran while disabled")

    # No exception: the guard returns before touching the result at all.
    _maybe_report_shadow_parity(
        {"agent_job_id": "job-1", "agent_claim_token": "token-1"}, _Boom()
    )


def test_shadow_reporting_is_skipped_without_claim_context(monkeypatch) -> None:
    """A job dispatched without agent context (e.g. an older parent) must not try
    to report — there is no claim to report under."""

    from egp_worker.main import _maybe_report_shadow_parity

    monkeypatch.setenv("EGP_CRAWLER_AGENT_SHADOW_REPORTING", "true")

    class _Boom:
        @property
        def run(self):  # pragma: no cover - must never be reached
            raise AssertionError("shadow reporting ran without a claim")

    _maybe_report_shadow_parity({}, _Boom())


@pytest.mark.parametrize("flag", ["1", "true", "yes", "on"])
def test_shadow_reporting_accepts_the_documented_truthy_flags(
    monkeypatch, flag: str
) -> None:
    from egp_worker.main import _maybe_report_shadow_parity

    monkeypatch.setenv("EGP_CRAWLER_AGENT_SHADOW_REPORTING", flag)
    calls: list[dict] = []
    monkeypatch.setattr(
        "egp_worker.agent_shadow.report_shadow_result",
        lambda **kwargs: calls.append(kwargs) or True,
    )

    class _Result:
        class run:
            class run:
                id = "run-1"

        projects: list = []

    _maybe_report_shadow_parity(
        {
            "agent_job_id": "job-1",
            "agent_claim_token": "token-1",
            "tenant_id": "t",
            "keyword": "ก",
        },
        _Result(),
    )
    assert len(calls) == 1
