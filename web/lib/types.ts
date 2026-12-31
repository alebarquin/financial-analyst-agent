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

export type AgentRunStatus = "SUCCEEDED" | "FAILED" | "SKIPPED" | "DRY_RUN" | "DRY_RUN_FAILED";

/** service.trace_view: one LangGraph node execution ("ok" | "skipped" | "error"). */
export interface TraceEntry {
  node: string;
  status: "ok" | "skipped" | "error" | "running" | string;
  duration_ms: number | null;
  input_tokens: number | null;
  output_tokens: number | null;
  estimated_cost_usd: number | null;
  model_id: string | null;
  effort: AnalystEffort | null;
  tool_calls: string[];
  /** Redacted human-readable detail (e.g. why the node was skipped). */
  detail: string | null;
}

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
  llm_calls?: number | null;
  /** Runtime AI config version the run used (0 = built-in default). */
  config_version?: number | null;
  /** Per-node LangGraph execution trace. */
  trace?: TraceEntry[];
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
  /** Field-level validation messages (PUT /admin/ai/config). */
  details?: string[];
}

/* ------------------------------------------------------------------------ */
/* Admin panel (/admin/ai/*, Cognito "admin" group): api/admin.py            */
/* ------------------------------------------------------------------------ */

/** catalog.ModelInfo.as_dict: one of the six allowlisted Bedrock models. */
export interface CatalogModel {
  model_id: string;
  name: string;
  provider: "amazon" | "anthropic";
  input_per_million_usd: number;
  output_per_million_usd: number;
  /** Claude 5.x: adaptive thinking with low / medium / high effort. */
  supports_effort: boolean;
  /** Anthropic models need the one-time Bedrock use-case form per account. */
  requires_use_case_form: boolean;
  /** Noticeably pricier than the default: the UI shows a budget warning. */
  budget_warning: boolean;
  foundation_model_id: string;
  /** Cost of a typical analysis (catalog.TYPICAL_RUN_*_TOKENS). */
  typical_run_cost_usd: number;
}

/** catalog.catalog_view */
export interface ModelCatalog {
  default_model_id: string;
  efforts: AnalystEffort[];
  typical_run_tokens: { input: number; output: number };
  models: CatalogModel[];
}

/** runtime_config.NodeConfigOverride (null = inherit the default). */
export interface NodeOverride {
  model_id: string | null;
  effort: AnalystEffort | null;
  system_prompt: string | null;
}

/** The editable part of the runtime config (runtime_config.editable_dict). */
export interface EditableAIConfig {
  default_model_id: string;
  default_effort: AnalystEffort;
  max_output_tokens: number;
  max_total_tokens: number;
  max_tool_iterations: number;
  /** Optional nodes only (read_filing_text, red_flag_check). */
  enabled_nodes: Record<string, boolean>;
  /** LLM nodes only; empty overrides are omitted. */
  node_overrides: Record<string, NodeOverride>;
}

/** runtime_config.RuntimeAIConfig.as_dict (version 0 = built-in default). */
export interface RuntimeAIConfig extends EditableAIConfig {
  version: number;
  updated_at: string | null;
  updated_by: string | null;
  note: string | null;
}

export type CapName = "max_output_tokens" | "max_total_tokens" | "max_tool_iterations";

export type ConfigBounds = Record<CapName, { min: number; max: number }>;

export interface AdminLimits {
  prompt_max_chars: number;
  note_max_chars: number;
  max_analyses_per_day: number;
  max_analyses_per_company_per_day: number;
}

/** RuntimeConfigStore.list_versions: newest first (up to 15). */
export interface ConfigVersion {
  version: number;
  updated_at: string | null;
  updated_by: string | null;
  note: string | null;
  action: "save" | "rollback" | string;
  config: RuntimeAIConfig;
}

export interface ConfigChange {
  /** Flattened field, e.g. "node_overrides.llm_analysis.system_prompt". */
  field: string;
  old: string | number | boolean | null;
  new: string | number | boolean | null;
}

/** runtime_config.audit_view: newest first (up to 15). Long prompts are previews. */
export interface AuditEntry {
  version: number | null;
  actor: string | null;
  changed_at: string | null;
  action: "save" | "rollback" | string | null;
  summary: string | null;
  note: string | null;
  rollback_of: number | null;
  changes: ConfigChange[];
}

/** admin.ai_spend: measured from the stored token counts of every billable run. */
export interface AiSpend {
  month: string;
  month_to_date_usd: number;
  budget_limit_usd: number;
  recent_runs_cost_usd: number;
  recent_run_count: number;
  run_count_mtd: number;
  truncated: boolean;
  source: "agent_runs";
}

/** admin.admin_run_view */
export interface AdminRun extends AgentRun {
  dry_run: boolean;
  dry_run_id: string | null;
  trace: TraceEntry[];
}

export type GraphNodeKind = "data" | "deterministic" | "llm" | "persistence";

/** graph_spec.node_view */
export interface GraphNode {
  id: string;
  label: string;
  kind: GraphNodeKind | string;
  optional: boolean;
  editable_prompt: boolean;
  default_prompt: string;
  description: string;
}

export interface GraphEdge {
  source: string;
  target: string;
  conditional: boolean;
  /** Route key of a conditional edge (e.g. "skip_text", "dry_run"). */
  label: string | null;
}

/** graph_spec.graph_structure */
export interface GraphStructure {
  nodes: GraphNode[];
  edges: GraphEdge[];
  start: string;
  end: string;
  tool_loop: { node: string; tools: string[]; label: string };
  core_nodes: string[];
  optional_nodes: string[];
  llm_nodes: string[];
  mermaid: string;
}

/** GET /admin/ai/config */
export interface AdminConfigResponse {
  config: RuntimeAIConfig;
  /** "dynamodb" (saved), "builtin" (never saved) or "fallback" (stored item invalid). */
  source: "dynamodb" | "builtin" | "fallback";
  builtin_default: RuntimeAIConfig;
  catalog: ModelCatalog;
  bounds: ConfigBounds;
  limits: AdminLimits;
  versions: ConfigVersion[];
  audit: AuditEntry[];
  spend: AiSpend;
  recent_runs: AdminRun[];
  graph: GraphStructure;
  dry_run_available: boolean;
}

/** PUT /admin/ai/config */
export interface SaveConfigRequest {
  config: EditableAIConfig;
  /** The version the draft was based on (409 if it changed meanwhile). */
  expected_version?: number;
  note?: string | null;
}

/** PUT /admin/ai/config and POST /admin/ai/config/rollback */
export interface SaveConfigResponse {
  config: RuntimeAIConfig;
  version: number;
  audit: AuditEntry;
}

export interface RollbackRequest {
  version: number;
}

/** POST /admin/ai/test-model */
export interface TestModelRequest {
  model_id: string;
  effort?: AnalystEffort | null;
}

export type ModelAccessStatus = "accessible" | "access_not_enabled" | "not_available_for_account" | "error";

export interface TestModelResponse {
  model_id: string;
  effort: AnalystEffort | null;
  requires_use_case_form: boolean;
  ok: boolean;
  status: ModelAccessStatus;
  message?: string;
  latency_ms?: number;
  input_tokens?: number;
  output_tokens?: number;
  estimated_cost_usd?: number;
  reply?: string;
}

/** POST /admin/ai/dry-run (202) */
export interface DryRunRequest {
  ticker: string;
  /** The draft to try; omitted = the active config. */
  config?: EditableAIConfig;
}

export interface DryRunStartResponse {
  dry_run_id: string;
  status: "RUNNING";
  ticker: string;
}

/** handler._dry_run_result */
export interface DryRunResult {
  ticker: string | null;
  company_name: string | null;
  accession: string | null;
  form: string | null;
  filing_date: string | null;
  filing_url: string | null;
  analysis: AnalystMemo | null;
  evidence_checks: unknown[];
  unverified_numbers: unknown[];
}

/** GET /admin/ai/dry-run/{dry_run_id} */
export interface DryRunView {
  dry_run_id: string;
  status: "RUNNING" | "COMPLETED" | "FAILED" | string;
  ticker: string | null;
  actor: string | null;
  started_at: string | null;
  finished_at: string | null;
  result: DryRunResult | null;
  trace: TraceEntry[];
  tokens: { input: number; output: number; total: number };
  estimated_cost_usd: number | null;
  model_id: string | null;
  effort: AnalystEffort | null;
  llm_calls: number | null;
  reason: string | null;
  error: string | null;
}

/** GET /admin/ai/runs/{run_id} */
export interface AdminRunResponse {
  run: AdminRun;
}
