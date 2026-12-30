"""The V1 crawler-agent runtime (contained — fails closed until V2).

V1 crawler-agent primary execution is disabled across ``main()`` and
``_build_browser_executor()`` while V2 extraction-only authority is built.
The isolated ``_LeaseRenewer``, ``run_once()``, and ``run_loop()`` state-machine
helpers remain unit-testable with injected test doubles.
"""

from __future__ import annotations

import argparse
from datetime import UTC, datetime
import logging
import sys
import threading
import time
from typing import Any


logger = logging.getLogger(__name__)

DEFAULT_LEASE_SECONDS = 300.0
DEFAULT_RENEW_INTERVAL_SECONDS = 90.0
DEFAULT_IDLE_SLEEP_SECONDS = 15.0
DEFAULT_ERROR_SLEEP_SECONDS = 30.0


class AgentRuntimeContainedError(RuntimeError):
    """V1 crawler-agent primary execution is contained until V2."""


def _close_evidence_writer_safely(*, writer: Any, run_repository: Any, run_id: str) -> None:
    """Contain close failures so completed work is not retried as a crawl failure."""

    try:
        writer.close()
    except Exception as exc:  # noqa: BLE001 - cleanup must not mask the crawl result
        logger.exception("Failed to close agent evidence writer")
        try:
            run_repository.update_run_summary(
                run_id,
                summary_json={"evidence_close_error_type": type(exc).__name__},
            )
        except Exception:  # noqa: BLE001 - the original result still owns outcome
            logger.exception("Failed to persist evidence close failure")


class _LeaseRenewer:
    """Renew a claim on a timer while the crawl runs.

    Exposes `lost` so the caller can tell an expired/superseded claim from a
    transient renewal error: the first means abandon the work, the second means
    keep going and try again.
    """

    def __init__(
        self,
        *,
        client: Any,
        claim: Any,
        interval_seconds: float,
        lease_seconds: float,
    ) -> None:
        self._client = client
        self._claim = claim
        # Floor only guards against a zero/negative interval spinning the thread;
        # it is deliberately not a "sensible minimum". Production passes ~90s, and
        # imposing a 1s floor here would only stop tests driving the loop quickly.
        self._interval = max(0.01, float(interval_seconds))
        self._lease_seconds = lease_seconds
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.lost = False
        self._cancellation = threading.Event()
        self._lease_deadline = self._deadline_from_claim(claim)

    def __enter__(self) -> _LeaseRenewer:
        if self._lease_deadline is None or self._lease_deadline <= time.monotonic():
            self._mark_lost()
            return self
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc_info) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            if self._thread.is_alive():
                logger.warning(
                    "agent lease renewal thread did not finish before shutdown "
                    "for job %s; marking lease lost",
                    self._claim.job_id,
                )
                self._mark_lost()

    def _run(self) -> None:
        from egp_worker.agent_client import (
            AgentAuthError,
            AgentClaimRejectedError,
            AgentClientError,
            AgentProtocolDisabledError,
        )

        assert self._lease_deadline is not None
        while True:
            remaining = self._lease_deadline - time.monotonic()
            if remaining <= 0:
                logger.warning("agent lease expired for job %s", self._claim.job_id)
                self._mark_lost()
                return
            if self._stop.wait(min(self._interval, remaining)):
                return
            try:
                self._claim = self._client.renew(
                    claim=self._claim, lease_seconds=self._lease_seconds
                )
            except (
                AgentClaimRejectedError,
                AgentProtocolDisabledError,
                AgentAuthError,
            ):
                # Terminal lease/protocol/auth rejection: cancel immediately so we
                # neither keep crawling nor retry a non-retryable rejection.
                logger.warning("agent lease lost for job %s", self._claim.job_id)
                self._mark_lost()
                return
            except AgentClientError:
                logger.warning("agent lease renewal failed; will retry", exc_info=True)
                continue
            renewed_deadline = self._deadline_from_claim(self._claim)
            if renewed_deadline is None:
                logger.warning("agent lease renewal returned no valid expiry")
                self._mark_lost()
                return
            self._lease_deadline = renewed_deadline

    @property
    def cancellation_event(self) -> threading.Event:
        return self._cancellation

    def _mark_lost(self) -> None:
        self.lost = True
        self._cancellation.set()
        self._stop.set()

    @staticmethod
    def _deadline_from_claim(claim: Any) -> float | None:
        raw_expiry = str(getattr(claim, "lease_expires_at", "") or "").strip()
        if not raw_expiry:
            return None
        try:
            expiry = datetime.fromisoformat(raw_expiry)
        except ValueError:
            return None
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=UTC)
        else:
            expiry = expiry.astimezone(UTC)
        remaining = max(0.0, (expiry - datetime.now(UTC)).total_seconds())
        return time.monotonic() + remaining


def run_once(
    *,
    client: Any,
    executor: Any,
    agent_id: str,
    lease_seconds: float = DEFAULT_LEASE_SECONDS,
    renew_interval_seconds: float = DEFAULT_RENEW_INTERVAL_SECONDS,
) -> str:
    """Claim, crawl, submit. Returns a bounded outcome word for the caller/log.

    `executor(claim) -> envelope` performs the actual crawl. It is injected so the
    loop can be tested without a browser, and so the browser stack is imported only
    where it is really used.
    """

    from egp_worker.agent_client import AgentClaimRejectedError

    claim = client.claim(agent_id=agent_id, lease_seconds=lease_seconds)
    if claim is None:
        return "idle"

    with _LeaseRenewer(
        client=client,
        claim=claim,
        interval_seconds=renew_interval_seconds,
        lease_seconds=lease_seconds,
    ) as renewer:
        if renewer.lost:
            return "lease_lost"
        try:
            cancellable = getattr(executor, "execute_cancellable", None)
            if callable(cancellable):
                envelope = cancellable(
                    claim,
                    cancellation_event=renewer.cancellation_event,
                )
            else:
                envelope = executor(claim)
        except Exception:  # noqa: BLE001 - a failed crawl submits nothing
            # Deliberately no result: the lease expires and the job becomes
            # claimable again, which is the existing at-least-once behaviour.
            if renewer.lost:
                return "lease_lost"
            logger.warning("agent crawl failed for job %s", claim.job_id, exc_info=True)
            return "crawl_failed"
        if renewer.lost:
            return "lease_lost"

    if renewer.lost:
        return "lease_lost"

    try:
        client.submit_result(
            claim=claim,
            # Stable per claim attempt: a retried delivery is a replay, not a
            # second result.
            idempotency_key=f"agent:{claim.job_id}:{claim.claim_token}",
            envelope=envelope,
        )
    except AgentClaimRejectedError:
        logger.warning("agent result refused as stale for job %s", claim.job_id)
        return "lease_lost"
    return "applied"


def run_loop(
    *,
    client: Any,
    executor: Any,
    agent_id: str,
    max_iterations: int | None = None,
    idle_sleep_seconds: float = DEFAULT_IDLE_SLEEP_SECONDS,
    error_sleep_seconds: float = DEFAULT_ERROR_SLEEP_SECONDS,
    sleeper=time.sleep,
    lease_seconds: float = DEFAULT_LEASE_SECONDS,
) -> dict[str, int]:
    """Drain agent-backed work until stopped. Returns outcome counts."""

    from egp_worker.agent_client import (
        AgentAuthError,
        AgentProtocolDisabledError,
        AgentTransportError,
    )

    counts: dict[str, int] = {}
    iterations = 0
    while max_iterations is None or iterations < max_iterations:
        iterations += 1
        try:
            outcome = run_once(
                client=client,
                executor=executor,
                agent_id=agent_id,
                lease_seconds=lease_seconds,
            )
        except (AgentAuthError, AgentProtocolDisabledError) as exc:
            # Neither is retryable. Stopping is the correct response: retrying a
            # rejected token or a disabled protocol is pure noise against the
            # control plane.
            logger.error("agent runtime stopping: %s", exc)
            counts["stopped"] = counts.get("stopped", 0) + 1
            return counts
        except AgentTransportError:
            logger.warning("agent runtime transport error; backing off", exc_info=True)
            counts["transport_error"] = counts.get("transport_error", 0) + 1
            sleeper(error_sleep_seconds)
            continue
        counts[outcome] = counts.get(outcome, 0) + 1
        if outcome == "idle":
            sleeper(idle_sleep_seconds)
    return counts


def _build_browser_executor():  # pragma: no cover - contained until V2
    """Fail closed: V1 agent browser execution is contained until V2."""

    raise AgentRuntimeContainedError(
        "V1 crawler-agent browser execution is contained until V2; use the legacy worker path"
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "V1 crawler-agent runtime (contained: fails closed until V2 "
            "extraction-only authority is implemented)."
        )
    )
    parser.add_argument(
        "--agent-id",
        default=None,
        help="Identity reported when claiming. Defaults to EGP_CRAWLER_AGENT_ID.",
    )
    parser.add_argument("--once", action="store_true", help="Process one job and exit.")
    parser.add_argument("--lease-seconds", type=float, default=DEFAULT_LEASE_SECONDS)
    parser.add_argument("--idle-sleep-seconds", type=float, default=DEFAULT_IDLE_SLEEP_SECONDS)
    parser.add_argument(
        "--allow-insecure-transport",
        action="store_true",
        help=(
            "Permit a plain-HTTP control plane. For loopback development only — the "
            "worker token has authority over every tenant's queue."
        ),
    )
    return parser


def main(argv: list[str] | None = None, *, client=None, executor=None) -> int:
    del client, executor
    _build_parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    message = (
        "V1 crawler-agent runtime is contained and disabled until V2; "
        "refusing to claim or execute jobs"
    )
    logger.error(message)
    print(message, file=sys.stderr)
    return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
