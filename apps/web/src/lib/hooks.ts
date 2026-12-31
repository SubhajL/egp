"use client";

import { useQuery } from "@tanstack/react-query";
import {
  ApiError,
  fetchAuditLog,
  fetchAdminSnapshot,
  fetchAuthPublicConfig,
  fetchBillingPlans,
  fetchBillingRecords,
  fetchPaymentConfig,
  fetchPaymentSlips,
  fetchDashboardSummary,
  fetchProjectCrawlEvidence,
  fetchProjectDetail,
  fetchProjects,
  fetchRecrawlRequestStatus,
  fetchDocuments,
  fetchMe,
  fetchRules,
  fetchRunLog,
  fetchRuns,
  fetchTenantStorageSettings,
  fetchSupportSummary,
  fetchSupportTenants,
  fetchWebhooks,
  type BillingListResponse,
  type FetchAdminSnapshotParams,
  type FetchAuditLogParams,
  type FetchBillingParams,
  type FetchDashboardSummaryParams,
  type FetchProjectsParams,
  type FetchRunsParams,
  type FetchTenantStorageSettingsParams,
  type FetchSupportSummaryParams,
  type FetchSupportTenantsParams,
  type FetchWebhooksParams,
  type CurrentSessionResponse,
} from "./api";
import { clearStoredCurrentSession, writeStoredCurrentSession } from "./auth";
import { isUsablePendingPaymentRequest } from "./billing-payment-requests";

function shouldAutoRefreshBilling(snapshot: BillingListResponse | undefined): boolean {
  if (!snapshot) {
    return false;
  }
  return snapshot.records.some((detail) => {
    if (detail.record.is_stale_unpaid) {
      return false;
    }
    const isPayableRecord = ["issued", "awaiting_payment", "overdue", "payment_detected"].includes(
      detail.record.status,
    );
    if (!isPayableRecord) {
      return false;
    }
    return detail.payment_requests.some((request) => isUsablePendingPaymentRequest(request));
  });
}

export function useProjects(params: FetchProjectsParams = {}) {
  return useQuery({
    queryKey: ["projects", params],
    queryFn: () => fetchProjects(params),
  });
}

export function useDashboardSummary(params: FetchDashboardSummaryParams = {}) {
  return useQuery({
    queryKey: ["dashboard-summary", params],
    queryFn: () => fetchDashboardSummary(params),
  });
}

export function useProjectDetail(projectId: string) {
  return useQuery({
    queryKey: ["project", projectId],
    queryFn: () => fetchProjectDetail(projectId),
    enabled: !!projectId,
  });
}

export function useDocuments(projectId: string) {
  return useQuery({
    queryKey: ["documents", projectId],
    queryFn: () => fetchDocuments(projectId),
    enabled: !!projectId,
  });
}

export function useProjectCrawlEvidence(projectId: string) {
  return useQuery({
    queryKey: ["project-crawl-evidence", projectId],
    queryFn: () => fetchProjectCrawlEvidence(projectId),
    enabled: !!projectId,
  });
}

export function useRuns(params: FetchRunsParams = {}) {
  return useQuery({
    queryKey: ["runs", params],
    queryFn: () => fetchRuns(params),
  });
}

type RecrawlPollingState = {
  is_terminal: boolean;
  recovery_decision?: {
    action: string;
  };
};

export function shouldPollRecrawlRequest(
  status: RecrawlPollingState | undefined,
): boolean {
  return !status?.is_terminal && status?.recovery_decision?.action !== "stop";
}

export function useRecrawlRequestStatus(requestId: string | null) {
  return useQuery({
    queryKey: ["recrawl-request", requestId],
    queryFn: () => fetchRecrawlRequestStatus(requestId ?? ""),
    enabled: !!requestId,
    refetchInterval: (query) =>
      shouldPollRecrawlRequest(query.state.data) ? 5000 : false,
  });
}

export function useRunLog(runId: string) {
  return useQuery({
    queryKey: ["run-log", runId],
    queryFn: () => fetchRunLog(runId),
    enabled: !!runId,
  });
}

export function useRules() {
  return useQuery({
    queryKey: ["rules"],
    queryFn: () => fetchRules(),
  });
}

export async function fetchCurrentSession(): Promise<CurrentSessionResponse> {
  try {
    const session = await fetchMe();
    writeStoredCurrentSession(session);
    return session;
  } catch (error) {
    if (error instanceof ApiError && (error.status === 401 || error.status === 403)) {
      clearStoredCurrentSession();
    }
    throw error;
  }
}

export function shouldRetryCurrentSession(failureCount: number, error: unknown): boolean {
  if (error instanceof ApiError && (error.status === 401 || error.status === 403)) {
    return false;
  }
  return failureCount < 2;
}

export function useAuthPublicConfig() {
  return useQuery({
    queryKey: ["auth-public-config"],
    queryFn: () => fetchAuthPublicConfig(),
    retry: false,
    staleTime: 60_000,
  });
}

export function useMe() {
  return useQuery({
    queryKey: ["me"],
    queryFn: fetchCurrentSession,
    retry: shouldRetryCurrentSession,
  });
}

export function useBillingRecords(params: FetchBillingParams = {}) {
  return useQuery({
    queryKey: ["billing-records", params],
    queryFn: () => fetchBillingRecords(params),
    refetchInterval: (query) => {
      const snapshot = query.state.data as BillingListResponse | undefined;
      return shouldAutoRefreshBilling(snapshot) ? 5_000 : false;
    },
    refetchIntervalInBackground: true,
  });
}

export function useBillingPlans() {
  return useQuery({
    queryKey: ["billing-plans"],
    queryFn: () => fetchBillingPlans(),
  });
}

export function usePaymentConfig() {
  return useQuery({
    queryKey: ["payment-config"],
    queryFn: () => fetchPaymentConfig(),
    staleTime: 5 * 60_000,
  });
}

export function usePaymentSlips(status?: string) {
  return useQuery({
    queryKey: ["payment-slips", status ?? "all"],
    queryFn: () => fetchPaymentSlips(status),
    refetchInterval: 15_000,
  });
}

export function useAdminSnapshot(params: FetchAdminSnapshotParams = {}) {
  return useQuery({
    queryKey: ["admin-snapshot", params],
    queryFn: () => fetchAdminSnapshot(params),
  });
}

export function useTenantStorageSettings(
  params: FetchTenantStorageSettingsParams = {},
) {
  return useQuery({
    queryKey: ["tenant-storage-settings", params],
    queryFn: () => fetchTenantStorageSettings(params),
  });
}

export function useWebhooks(params: FetchWebhooksParams = {}) {
  return useQuery({
    queryKey: ["webhooks", params],
    queryFn: () => fetchWebhooks(params),
  });
}

export function useAuditLog(params: FetchAuditLogParams = {}) {
  return useQuery({
    queryKey: ["audit-log", params],
    queryFn: () => fetchAuditLog(params),
  });
}

export function useSupportTenants(params: FetchSupportTenantsParams) {
  const normalizedQuery = params.query.trim();
  return useQuery({
    queryKey: ["support-tenants", normalizedQuery, params.limit ?? 20],
    queryFn: () => fetchSupportTenants({ ...params, query: normalizedQuery }),
    enabled: normalizedQuery.length > 0,
  });
}

export function useSupportSummary(params: FetchSupportSummaryParams | null) {
  return useQuery({
    queryKey: ["support-summary", params],
    queryFn: () =>
      fetchSupportSummary(
        params ?? {
          tenant_id: "",
        },
      ),
    enabled: !!params?.tenant_id,
  });
}
