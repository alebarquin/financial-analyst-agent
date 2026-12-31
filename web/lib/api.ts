import { API_URL } from "./config";
import type {
  AnalyzeTranscriptRequest,
  AnalyzeTranscriptResponse,
  CompanyGuidanceResponse,
  CompanyTranscriptResponse,
  CompanyTranscriptsResponse,
  AddCompanyRequest,
  AdminConfigResponse,
  AdminRunResponse,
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

async function request<T>(path: string, options: RequestOptions = {}): Promise<T> {
  if (!API_URL) {
    throw new ApiRequestError("The API URL is not configured (NEXT_PUBLIC_API_URL).", 0);
  }
  const headers: Record<string, string> = { Accept: "application/json" };
  if (options.body !== undefined) headers["Content-Type"] = "application/json";
  if (options.token) headers.Authorization = `Bearer ${options.token}`;

  let response: Response;
  try {
    response = await fetch(`${API_URL}${path}`, {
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
};
