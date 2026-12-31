/**
 * TypeScript mirror of the dashboard HTTP API (src/financial_analyst/api/service.py).
 *
 * Conventions from the backend:
 * - A line item that is not reported is `null`, never 0. Ratios and growth rates
 *   are `null` whenever an input is missing or a denominator is zero.
 * - Ratios (margins, YoY, D/E) are plain fractions: 0.253 means 25.3%.
 * - Timestamps are ISO-8601 UTC strings ("2026-12-30T19:00:00Z"); period dates
 *   are ISO dates ("2026-09-27").
 */

export type CompanyStatus = "ready" | "ingesting" | "empty";
export type PeriodType = "ANNUAL" | "QUARTERLY";

/** GET /health (500 with status "error" when FORCE_HEALTH_FAIL is set). */
export interface HealthResponse {
  status: "ok" | "error";
  service: string;
  version: string;
  release: string;
  reason?: string;
}

/** service.LATEST_FIELDS: headline snapshot of the latest headline-series row. */
export interface LatestSnapshot {
  fiscal_year: number | null;
  fiscal_period: string | null;
  period_end: string | null;
  /** ANNUAL, or QUARTERLY when the company has no annual row yet (e.g. XOM). */
  period_type: PeriodType | null;
  form: string | null;
  revenue: number | null;
  net_income: number | null;
  gross_profit: number | null;
  operating_income: number | null;
  free_cash_flow: number | null;
  gross_margin: number | null;
  operating_margin: number | null;
  net_margin: number | null;
  revenue_yoy: number | null;
  net_income_yoy: number | null;
  net_interest_income: number | null;
  total_deposits: number | null;
  is_bank: boolean;
}

/** service.sparkline: last 5 rows of the headline series, ascending. */
export interface SparklinePoint {
  period_end: string | null;
  fiscal_year: number | null;
  revenue: number | null;
  net_income: number | null;
}

/** service._company_meta */
export interface CompanyMeta {
  cik: string;
  ticker: string | null;
  name: string | null;
  sector: string;
  added_by: string | null;
  added_at: string | null;
  last_checked_at: string | null;
  filing_count: number;
  status: CompanyStatus;
}

export interface CompanySummary extends CompanyMeta {
  is_bank: boolean;
  latest_fy: LatestSnapshot | null;
  sparkline: SparklinePoint[];
}

/** GET /companies */
export interface CompaniesResponse {
  companies: CompanySummary[];
  summary: {
    total_companies: number;
    ready_count: number;
    ingesting_count: number;
    sectors: string[];
  };
}

/** Stored line items (ingest/xbrl.py STORED_METRICS). */
export interface StoredMetrics {
  revenue: number | null;
  cost_of_revenue: number | null;
  gross_profit: number | null;
  operating_income: number | null;
  net_income: number | null;
  eps_basic: number | null;
  eps_diluted: number | null;
  net_interest_income: number | null;
  noninterest_income: number | null;
  provision_for_credit_losses: number | null;
  operating_cash_flow: number | null;
  capex: number | null;
  shares_diluted_weighted: number | null;
  shares_basic_weighted: number | null;
  total_assets: number | null;
  total_liabilities: number | null;
  total_equity: number | null;
  cash: number | null;
  short_term_debt: number | null;
  long_term_debt: number | null;
  total_deposits: number | null;
  loans_net: number | null;
  shares_outstanding: number | null;
  total_debt: number | null;
  free_cash_flow: number | null;
}

/** service.computed_metrics */
export interface ComputedMetrics {
  gross_margin: number | null;
  operating_margin: number | null;
  net_margin: number | null;
  fcf_margin: number | null;
  debt_to_equity: number | null;
  revenue_yoy: number | null;
  net_income_yoy: number | null;
  is_bank: boolean;
}

/** service.ROW_META_FIELDS */
export interface RowMeta {
  period_type: PeriodType;
  period_start: string | null;
  period_end: string;
  duration_days: number | null;
  fiscal_year: number | null;
  fiscal_period: string | null;
  form: string | null;
  filed: string | null;
  accession: string | null;
  is_primary_period: boolean | null;
  reported_metric_count: number | null;
}

/** One deduplicated period of service.enriched_series (ascending by period_end). */
export type FinancialRow = RowMeta & StoredMetrics & ComputedMetrics;

export type MetricKey = keyof StoredMetrics | Exclude<keyof ComputedMetrics, "is_bank">;

/** service._filing_view. Status: QUEUED, PROCESSING, INGESTED, NO_FINANCIAL_FACTS, ... */
export interface Filing {
  form: string | null;
  filing_date: string | null;
  report_date: string | null;
  fiscal_year: number | null;
  fiscal_period: string | null;
  accession: string;
  status: string | null;
  primary_document: string | null;
  row_count: number | null;
  ingested_at: string | null;
  sec_url: string | null;
}

export type Severity = "high" | "medium" | "low";
export type Confidence = "high" | "medium" | "low";
export type AnalystEffort = "low" | "medium" | "high";

/** One red flag; `evidence` quotes a deterministic metric or the filing text. */
export interface RedFlag {
  title: string;
  severity: Severity;
  detail: string;
  evidence: string;
  /** "metrics", "mda" or "risk_factors". */
  filing_section: string | null;
  filing_url: string | null;
}

/** The analyst memo (agent/schemas.py AnalysisOutput, after the grounding check). */
export interface AnalystMemo {
  summary: string;
  strengths: string[];
  risks: string[];
  red_flags: RedFlag[];
  outlook: string;
  confidence: Confidence;
  confidence_rationale: string;
}

/** service.analysis_view: one completed analysis (no S3 keys or ARNs). */
export interface AiAnalysis {
  run_id: string;
  status: "SUCCEEDED";
  ticker: string;
  company_name: string | null;
  accession: string;
  form: string | null;
  filing_date: string | null;
  period_end: string | null;
  fiscal_year: number | null;
  fiscal_period: string | null;
  filing_url: string | null;
  generated_at: string;
  model_id: string;
  /** Adaptive-thinking effort (Claude 5.x); null for models without it. */
  effort: AnalystEffort | null;
  llm_calls: number | null;
  input_tokens: number;
  output_tokens: number;
  estimated_cost_usd: number;
  confidence: Confidence;
  red_flag_count: number;
  high_red_flag_count: number;
  analysis: AnalystMemo;
}

/** GET /companies/{ticker}/analyses: up to 10, newest filing first. */
export interface CompanyAnalysesResponse {
  ticker: string;
  latest: AiAnalysis | null;
  analyses: AiAnalysis[];
}

/** POST /companies/{ticker}/analyze (admin JWT). */
export interface TriggerAnalysisRequest {
  accession?: string;
  force?: boolean;
  effort?: AnalystEffort;
}

/** 202 Accepted: the Step Functions execution started (never its ARN). */
export interface TriggerAnalysisResponse {
  execution_name: string;
  status: "RUNNING";
  ticker: string;
  accession: string | null;
  effort: AnalystEffort | null;
  force: boolean;
}

export type AgentRunStatus = "SUCCEEDED" | "FAILED" | "SKIPPED";

/** service.run_view: one AI agent run (90-day history). */
export interface AgentRun {
  run_id: string;
  status: AgentRunStatus | string | null;
  ticker: string | null;
  form: string | null;
  accession: string | null;
  model_id: string | null;
  effort: AnalystEffort | null;
  input_tokens: number | null;
  output_tokens: number | null;
  estimated_cost_usd: number | null;
  started_at: string | null;
  completed_at: string | null;
  /** Redacted failure reason (FAILED runs). */
  error: string | null;
  /** Guardrail reason of SKIPPED runs, e.g. "already_analyzed". */
  reason: string | null;
}

/** GET /agent/runs: up to 20, newest first. */
export interface AgentRunsResponse {
  runs: AgentRun[];
}

/** GET /companies/{ticker} */
export interface CompanyDetailResponse {
  company: CompanyMeta & {
    initialized_at: string | null;
    backfill_years: number | null;
    is_bank: boolean;
  };
  latest_fy: LatestSnapshot | null;
  annual: FinancialRow[];
  quarterly: FinancialRow[];
  filings: Filing[];
  /** Latest completed analysis; null until the agent has analyzed a filing. */
  ai_analysis: AiAnalysis | null;
}

/** GET /search/tickers?q= */
export interface TickerSearchResult {
  ticker: string;
  cik: string;
  name: string;
  in_watchlist: boolean;
}

export interface TickerSearchResponse {
  results: TickerSearchResult[];
}

/** POST /companies (202) */
export interface AddCompanyRequest {
  ticker: string;
  sector?: string;
}

export interface AddCompanyResponse {
  ticker: string;
  cik: string;
  name: string;
  sector: string;
  enqueued: number;
  watchlist_status: "added" | "already_in_watchlist" | "reenabled" | "disabled" | string;
  status: "ingesting";
}

/** DELETE /companies/{ticker} */
export interface RemoveCompanyResponse {
  ticker: string | null;
  cik: string;
  removed: true;
}

export type AlarmState = "OK" | "ALARM" | "INSUFFICIENT_DATA";

export interface AlarmView {
  name: string | null;
  state: AlarmState | null;
  reason: string | null;
  updated_at: string | null;
}

export interface QueueDepth {
  visible: number | null;
  in_flight: number | null;
  dlq: number | null;
}

export interface CostMtd {
  amount_usd: number | null;
  currency: string;
  period_start: string | null;
  period_end: string | null;
  cached_at: string | null;
  source: "cache" | "live" | "unavailable";
}

/** GET /status */
export interface StatusResponse {
  watchlist_count: number;
  ready_companies: number;
  ingesting_companies: number;
  total_filings: number;
  last_scheduler_run: string | null;
  queue: QueueDepth;
  alarms: AlarmView[];
  alarms_available: boolean;
  cost_mtd: CostMtd;
}

export type DeploymentService = "api" | "ingest" | "scheduler" | "agent";

/** CodeDeploy deployment status (Lambda compute platform). */
export type DeploymentStatus =
  | "Created"
  | "Queued"
  | "InProgress"
  | "Baking"
  | "Ready"
  | "Succeeded"
  | "Failed"
  | "Stopped";

/** service.deployment_view: one blue/green deployment of a live alias. No ARNs or ids beyond d-... */
export interface DeploymentView {
  id: string | null;
  service: DeploymentService | string | null;
  status: DeploymentStatus | string | null;
  /** Target Lambda version (null when the AppSpec is unavailable). */
  version: string | null;
  previous_version: string | null;
  started_at: string | null;
  ended_at: string | null;
  rolled_back: boolean;
  rollback_reason: string | null;
  /** True for the rollback deployment CodeDeploy creates itself. */
  is_rollback: boolean;
}

/** GET /deployments: up to 15 most recent, newest first. */
export interface DeploymentsResponse {
  deployments: DeploymentView[];
  available: boolean;
}

/** Error body for every non-2xx response. */
export interface ApiErrorBody {
  error: string;
}
