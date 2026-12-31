"""Repository exports."""

from egp_db.pilot_admission import (
    DiscoveryAdmissionActor,
    DiscoveryAdmissionPolicy,
    PilotAdmissionDeniedError,
    resolve_discovery_admission_policy_from_env,
)
from .audit_repo import AuditLogEventRecord, AuditLogPage, create_audit_repository
from .candidate_attempt_repo import (
    CandidateAttemptRecord,
    CandidateRunSummary,
    CandidateTerminalConflictError,
    SqlCandidateAttemptRepository,
    create_candidate_attempt_repository,
)
from .capture_completion_repo import (
    CaptureCompletionBindingRecord,
    CaptureCompletionConflictError,
    CaptureCompletionFenceError,
    CaptureCompletionOperationRecord,
    CaptureObligationInput,
    SqlCaptureCompletionRepository,
    VerifiedBindingSnapshot,
    create_capture_completion_repository,
)
from .crawler_agent_repo import (
    SqlCrawlerAgentRepository,
    create_crawler_agent_repository,
)
from .auth_repo import (
    LoginUserRecord,
    SqlAuthRepository,
    create_auth_repository,
    hash_password,
    verify_password,
)
from .billing_repo import (
    BillingEventRecord,
    BillingPage,
    BillingPaymentRecord,
    BillingRecordDetail,
    BillingRecordRecord,
    BillingSubscriptionRecord,
    BillingSummary,
    create_billing_repository,
)
from .discovery_job_repo import (
    DiscoveryJobRecord,
    SqlDiscoveryJobRepository,
    create_discovery_job_repository,
)
from .document_capture_attempt_repo import (
    DocumentCaptureAttemptRecord,
    DocumentCaptureBackfillCandidate,
    SqlDocumentCaptureAttemptRepository,
    create_document_capture_attempt_repository,
)
from .document_repo import (
    DocumentDiffRecord,
    DocumentRecord,
    FilesystemDocumentRepository,
    SqlDocumentRepository,
    StoreDocumentResult,
    build_document_record,
    create_document_repository,
)
from .operator_authority_repo import (
    OperatorAuditEventRecord,
    OperatorAuthorityError,
    OperatorPrincipalRecord,
    ProvisionedOperatorResult,
    SqlOperatorAuthorityRepository,
    create_operator_authority_repository,
)
from .project_repo import ProjectUpsertRecord, build_project_upsert_record
from .recrawl_request_repo import (
    RecrawlJobInput,
    RecrawlRequestCreateResult,
    RecrawlRequestStatus,
    SqlRecrawlRequestRepository,
    create_recrawl_request_repository,
)

__all__ = [
    "CandidateAttemptRecord",
    "CandidateTerminalConflictError",
    "CandidateRunSummary",
    "SqlCandidateAttemptRepository",
    "create_candidate_attempt_repository",
    "CaptureCompletionBindingRecord",
    "CaptureCompletionConflictError",
    "CaptureCompletionFenceError",
    "CaptureCompletionOperationRecord",
    "CaptureObligationInput",
    "SqlCaptureCompletionRepository",
    "VerifiedBindingSnapshot",
    "create_capture_completion_repository",
    "SqlCrawlerAgentRepository",
    "create_crawler_agent_repository",
    "AuditLogEventRecord",
    "AuditLogPage",
    "LoginUserRecord",
    "BillingEventRecord",
    "BillingPage",
    "BillingPaymentRecord",
    "BillingRecordDetail",
    "BillingRecordRecord",
    "BillingSubscriptionRecord",
    "BillingSummary",
    "DiscoveryAdmissionActor",
    "DiscoveryAdmissionPolicy",
    "PilotAdmissionDeniedError",
    "resolve_discovery_admission_policy_from_env",
    "OperatorAuditEventRecord",
    "OperatorAuthorityError",
    "OperatorPrincipalRecord",
    "ProvisionedOperatorResult",
    "SqlOperatorAuthorityRepository",
    "create_operator_authority_repository",
    "DiscoveryJobRecord",
    "DocumentCaptureAttemptRecord",
    "DocumentCaptureBackfillCandidate",
    "DocumentDiffRecord",
    "DocumentRecord",
    "FilesystemDocumentRepository",
    "ProjectUpsertRecord",
    "RecrawlJobInput",
    "RecrawlRequestCreateResult",
    "RecrawlRequestStatus",
    "SqlAuthRepository",
    "SqlDiscoveryJobRepository",
    "SqlDocumentCaptureAttemptRepository",
    "SqlDocumentRepository",
    "SqlRecrawlRequestRepository",
    "StoreDocumentResult",
    "build_document_record",
    "build_project_upsert_record",
    "create_audit_repository",
    "create_auth_repository",
    "create_billing_repository",
    "create_discovery_job_repository",
    "create_document_capture_attempt_repository",
    "create_document_repository",
    "create_recrawl_request_repository",
    "hash_password",
    "verify_password",
]
