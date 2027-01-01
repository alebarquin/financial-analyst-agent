import { AuthError, tokenAfterUnauthorized } from "./auth";
import { API_URL } from "./config";
import type {
  AnalyzeTranscriptRequest,
  AnalyzeTranscriptResponse,
  CompanyGuidanceResponse,
  CompanyTranscriptResponse,
  CompanyTranscriptsResponse,
  AddCompanyRequest,
  AdminConfigResponse,
  AdminIncidentDetailResponse,
  AdminIncidentsResponse,
  AdminRemediationResponse,
  AdminRemediationsResponse,
  AdminRunResponse,
  DemoProbeResponse,
  RequestRemediationRequest,
  RequestRemediationResponse,
  DlqClearResponse,
  DlqPoisonResponse,
  FaultStateResponse,
  PublicIncidentsResponse,
  SetFaultRequest,
  SetFaultResponse,
  TriggerTriageRequest,
  TriggerTriageResponse,
  DryRunRequest,
  DryRunStartResponse,
  DryRunView,
  RollbackRequest,
  SaveConfigRequest,
  SaveConfigResponse,
  TestModelRequest,
  TestModelResponse,
  AddCompanyResponse,
  AgentRunsResponse,
  CompaniesResponse,
  CompanyAnalysesResponse,
  CompanyDetailResponse,
  DeploymentsResponse,
  HealthResponse,
  RemoveCompanyResponse,
  SloStatusResponse,
  StatusResponse,
  TickerSearchResponse,
  TriggerAnalysisRequest,
  TriggerAnalysisResponse,
} from "./types";

export class ApiRequestError extends Error {
  constructor(
    message: string,
    readonly status: number,
    /** Field-level validation messages, when the API returns them. */
    readonly details: string[] = [],
  ) {
    super(message);
    this.name = "ApiRequestError";
  }
}

interface RequestOptions {
  method?: "GET" | "POST" | "PUT" | "DELETE";
  body?: unknown;
  token?: string | null;
  signal?: AbortSignal;
}

/**
 * Authenticated calls (with `token`) that get a 401 renew the session and are
 * retried exactly once. Retrying is safe for POST / PUT / DELETE too: the API
 * answers 401 before doing anything (the JWT authorizer or the handler's claim
 * check), so the first attempt had no effect.
 */
async function request<T>(path: string, options: RequestOptions = {}): Promise<T> {
  if (!API_URL) {
    throw new ApiRequestError("The API URL is not configured (NEXT_PUBLIC_API_URL).", 0);
  }
  let response = await send(path, options, options.token);
  if (response.status === 401 && options.token) {
    let retryToken: string | null;
    try {
      retryToken = await tokenAfterUnauthorized(options.token);
    } catch (err) {
      // Transient refresh failure: keep the session, report a retryable error.
      throw new ApiRequestError(err instanceof AuthError ? err.message : "Couldn't renew your session. Try again.", 0);
    }
    if (!retryToken) throw new ApiRequestError("Your session has ended. Please sign in again.", 401);
    response = await send(path, options, retryToken);
  }
  return parse<T>(response);
}

async function send(path: string, options: RequestOptions, token: string | null | undefined): Promise<Response> {
  const headers: Record<string, string> = { Accept: "application/json" };
  if (options.body !== undefined) headers["Content-Type"] = "application/json";
  if (token) headers.Authorization = `Bearer ${token}`;
  try {
    return await fetch(`${API_URL}${path}`, {
      method: options.method ?? "GET",
      headers,
      body: options.body === undefined ? undefined : JSON.stringify(options.body),
      signal: options.signal,
      cache: "no-store",
    });
  } catch (err) {
    if (err instanceof DOMException && err.name === "AbortError") throw err;
    throw new ApiRequestError("Can't reach the API. Check your connection and try again.", 0);
  }
}

async function parse<T>(response: Response): Promise<T> {
  const text = await response.text();
  let payload: unknown = null;
  if (text) {
    try {
      payload = JSON.parse(text);
    } catch {
      payload = null;
    }
  }
  if (!response.ok) {
    const message =
      payload && typeof payload === "object" && "error" in payload
        ? String((payload as { error: unknown }).error)
        : response.status === 401
          ? "Please sign in again."
          : `Request failed (${response.status}).`;
    const details =
      payload && typeof payload === "object" && "details" in payload && Array.isArray((payload as { details: unknown }).details)
        ? (payload as { details: unknown[] }).details.map(String)
        : [];
    throw new ApiRequestError(message, response.status, details);
  }
  return payload as T;
}

const enc = encodeURIComponent;

export const api = {
  health: (signal?: AbortSignal) => request<HealthResponse>("/health", { signal }),
  companies: (signal?: AbortSignal) => request<CompaniesResponse>("/companies", { signal }),
  company: (ticker: string, signal?: AbortSignal) =>
    request<CompanyDetailResponse>(`/companies/${enc(ticker)}`, { signal }),
  searchTickers: (q: string, signal?: AbortSignal) =>
    request<TickerSearchResponse>(`/search/tickers?q=${enc(q)}`, { signal }),
  status: (signal?: AbortSignal) => request<StatusResponse>("/status", { signal }),
  /** SLIs, error budgets and burn rates (public; cached 5 minutes server-side). */
  sloStatus: (signal?: AbortSignal) => request<SloStatusResponse>("/status/slo", { signal }),
  deployments: (signal?: AbortSignal) => request<DeploymentsResponse>("/deployments", { signal }),
  addCompany: (body: AddCompanyRequest, token: string) =>
    request<AddCompanyResponse>("/companies", { method: "POST", body, token }),
  removeCompany: (ticker: string, token: string) =>
    request<RemoveCompanyResponse>(`/companies/${enc(ticker)}`, { method: "DELETE", token }),
  companyAnalyses: (ticker: string, signal?: AbortSignal) =>
    request<CompanyAnalysesResponse>(`/companies/${enc(ticker)}/analyses`, { signal }),
  triggerAnalysis: (ticker: string, token: string, opts: TriggerAnalysisRequest = {}) =>
    request<TriggerAnalysisResponse>(`/companies/${enc(ticker)}/analyze`, {
      method: "POST",
      body: opts,
      token,
    }),
  agentRuns: (signal?: AbortSignal) => request<AgentRunsResponse>("/agent/runs", { signal }),
  companyTranscripts: (ticker: string, signal?: AbortSignal) =>
    request<CompanyTranscriptsResponse>(`/companies/${enc(ticker)}/transcripts`, { signal }),
  companyTranscript: (ticker: string, quarter: string, signal?: AbortSignal) =>
    request<CompanyTranscriptResponse>(`/companies/${enc(ticker)}/transcripts/${enc(quarter)}`, { signal }),
  companyGuidance: (ticker: string, signal?: AbortSignal) =>
    request<CompanyGuidanceResponse>(`/companies/${enc(ticker)}/guidance`, { signal }),
  /** Sanitized incident summaries (public), newest first. */
  incidents: (signal?: AbortSignal, limit?: number) =>
    request<PublicIncidentsResponse>(limit ? `/incidents?limit=${limit}` : "/incidents", { signal }),
  /**
   * The "inject code bug" demo route (anonymous). Idle (200) unless the admin
   * switched code_bug_demo on; then a genuine ZeroDivisionError makes it fail
   * with a 500 (ApiRequestError), which is what fires the api-errors alarm.
   */
  demoProbe: (signal?: AbortSignal) => request<DemoProbeResponse>("/demo/probe", { signal }),
};

/** Admin panel: every call needs an ID token of a Cognito "admin" group member. */
export const adminApi = {
  config: (token: string, signal?: AbortSignal) =>
    request<AdminConfigResponse>("/admin/ai/config", { token, signal }),
  saveConfig: (body: SaveConfigRequest, token: string) =>
    request<SaveConfigResponse>("/admin/ai/config", { method: "PUT", body, token }),
  rollback: (body: RollbackRequest, token: string) =>
    request<SaveConfigResponse>("/admin/ai/config/rollback", { method: "POST", body, token }),
  testModel: (body: TestModelRequest, token: string) =>
    request<TestModelResponse>("/admin/ai/test-model", { method: "POST", body, token }),
  startDryRun: (body: DryRunRequest, token: string) =>
    request<DryRunStartResponse>("/admin/ai/dry-run", { method: "POST", body, token }),
  dryRun: (dryRunId: string, token: string, signal?: AbortSignal) =>
    request<DryRunView>(`/admin/ai/dry-run/${enc(dryRunId)}`, { token, signal }),
  run: (runId: string, token: string, signal?: AbortSignal) =>
    request<AdminRunResponse>(`/admin/ai/runs/${enc(runId)}`, { token, signal }),
  analyzeTranscript: (body: AnalyzeTranscriptRequest, token: string) =>
    request<AnalyzeTranscriptResponse>("/admin/ai/transcripts/analyze", { method: "POST", body, token }),

  /* --- incident triage (api/incidents.py) --- */
  incidents: (token: string, signal?: AbortSignal, limit?: number) =>
    request<AdminIncidentsResponse>(limit ? `/admin/incidents?limit=${limit}` : "/admin/incidents", { token, signal }),
  incident: (incidentId: string, token: string, signal?: AbortSignal) =>
    request<AdminIncidentDetailResponse>(`/admin/incidents/${enc(incidentId)}`, { token, signal }),
  triggerTriage: (body: TriggerTriageRequest, token: string) =>
    request<TriggerTriageResponse>("/admin/incidents/triage", { method: "POST", body, token }),

  /* --- remediation agent (Claude Agent SDK in GitHub Actions, api/incidents.py) --- */
  requestRemediation: (incidentId: string, body: RequestRemediationRequest, token: string) =>
    request<RequestRemediationResponse>(`/admin/incidents/${enc(incidentId)}/remediate`, { method: "POST", body, token }),
  remediations: (token: string, signal?: AbortSignal, limit?: number) =>
    request<AdminRemediationsResponse>(limit ? `/admin/remediations?limit=${limit}` : "/admin/remediations", {
      token,
      signal,
    }),
  remediation: (remediationId: string, token: string, signal?: AbortSignal) =>
    request<AdminRemediationResponse>(`/admin/remediations/${enc(remediationId)}`, { token, signal }),

  /* --- fault injection (time-boxed dev demo switch, faults.py) --- */
  faults: (token: string, signal?: AbortSignal) => request<FaultStateResponse>("/admin/faults", { token, signal }),
  setFault: (body: SetFaultRequest, token: string) =>
    request<SetFaultResponse>("/admin/faults", { method: "PUT", body, token }),
  clearFault: (token: string) =>
    request<SetFaultResponse>("/admin/faults", { method: "PUT", body: { mode: "off" }, token }),
  dlqPoison: (token: string) =>
    request<DlqPoisonResponse>("/admin/faults/dlq-poison", { method: "POST", body: {}, token }),
  dlqClear: (token: string) => request<DlqClearResponse>("/admin/faults/dlq-clear", { method: "POST", body: {}, token }),
};
