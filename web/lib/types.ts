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

/** POST /companies/{ticker}/analyze (JWT; override_budget needs the admin group). */
export interface TriggerAnalysisRequest {
  accession?: string;
  force?: boolean;
  effort?: AnalystEffort;
  /** Pass the monthly AI hard stop for this one run (admins only, 403 otherwise). */
  override_budget?: boolean;
}

/** 202 Accepted: the Step Functions execution started (never its ARN). */
export interface TriggerAnalysisResponse {
  execution_name: string;
  status: "RUNNING";
  ticker: string;
  accession: string | null;
  effort: AnalystEffort | null;
  force: boolean;
  override_budget: boolean;
}

/** Guardrail skip reasons of a SKIPPED run (`global_daily_limit` / `company_daily_limit` are retired). */
export type SkipReason =
  | "already_analyzed"
  | "not_found"
  | "monthly_ai_budget_reached"
  | "daily_safety_limit"
  | "global_daily_limit"
  | "company_daily_limit";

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

/** "filing" (10-K / 10-Q memo), "transcript" (earnings call review) or "triage" (incident triage). */
export type AnalysisKind = "filing" | "transcript" | "triage";

/** service.run_view: one AI agent run (90-day history). */
export interface AgentRun {
  run_id: string;
  status: AgentRunStatus | string | null;
  /** "filing", "transcript" or "triage" (runs logged before transcripts existed are "filing"). */
  kind: AnalysisKind;
  ticker: string | null;
  form: string | null;
  /** Fiscal quarter (YYYYQn) of a transcript run; null for filing runs. */
  quarter: string | null;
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
  /** Guardrail reason of SKIPPED runs, e.g. "already_analyzed" (see SkipReason). */
  reason: SkipReason | string | null;
  /** Human-readable guardrail detail (e.g. the month-to-date spend vs. the hard stop). */
  detail?: string | null;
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

/** api/transcripts.transcript_status: earnings call transcript ingestion. */
export interface TranscriptIngestionStatus {
  enabled: boolean;
  available: boolean;
  /** UTC day of the request counter. */
  day: string;
  daily_cap: number;
  requests_today: number;
  /** Alpha Vantage answered with Information / Note today: no more requests until tomorrow. */
  rate_limited_today: boolean;
  last_plan_at: string | null;
  last_plan_enqueued: number | null;
  last_fetch_at: string | null;
  last_fetch_outcome: string | null;
  counts: Record<"stored" | "queued" | "pending" | "not_available" | "error" | "unavailable", number>;
  analyzed: number;
  queue: QueueDepth;
}

/* --- GET /status/slo (api/slo.py) --- */

export type SloId = "api-availability" | "api-latency" | "ingestion-freshness";
export type SloState = "ok" | "burning" | "exhausted" | "no_data";
export type BurnWindow = "5m" | "30m" | "1h" | "6h";

/** One SLO over the rolling window (percentages are 0..100; null without data). */
export interface SloView {
  id: SloId;
  title: string;
  objective: string;
  target_pct: number;
  sli_pct: number | null;
  /** Clamped to 0..100. */
  error_budget_remaining_pct: number | null;
  /** Unclamped: above 100 once the budget is overspent. */
  error_budget_consumed_pct: number | null;
  /** (bad / total over the window) / (1 - target); null without data in that window. */
  burn_rates: Record<BurnWindow, number | null>;
  state: SloState;
  /** CloudWatch alarms that page on this SLO (empty for ingestion freshness). */
  alarms: string[];
  unit: "requests" | "hours";
  good: number;
  total: number;
  /** Freshness only. */
  last_success_at?: string | null;
  fresh?: boolean;
}

export interface SloStatusResponse {
  window_days: number;
  available: boolean;
  source: "live" | "cache" | "unavailable";
  cached_at: string | null;
  thresholds: {
    fast_burn_rate: number;
    fast_windows: BurnWindow[];
    slow_burn_rate: number;
    slow_windows: BurnWindow[];
    /** Latency burn alarm: above this rate in every minute for latency_alarm_minutes. */
    latency_burn_rate?: number;
    latency_alarm_minutes?: number;
  };
  /** Region-only console links (never an account id); null when the region is unknown. */
  links: { dashboard: string | null; xray_traces: string | null };
  slos: SloView[];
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
  ai_budget: AiBudgetStatus;
  transcripts: TranscriptIngestionStatus;
}

export type AiBudgetState = "ok" | "warning" | "hard_stop";

/** ai_spend.budget_view: month-to-date AI spend vs. the runtime-config thresholds. */
export interface AiBudget {
  /** UTC calendar month, YYYY-MM. */
  month: string;
  month_to_date_usd: number;
  warning_usd: number;
  hard_stop_usd: number;
  state: AiBudgetState;
  /** True at the hard stop: automatic analyses are skipped until next month. */
  automatic_analyses_paused: boolean;
  /** Anti-runaway cap on analyses per UTC day (all kinds). */
  daily_safety_limit: number;
}

/** GET /status ai_budget (public: amounts only). */
export type AiBudgetStatus =
  | (AiBudget & { analyses_today: number; available: true })
  | { month: string; state: "unavailable"; available: false };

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
  /** Soft warning (admin, /status, one SNS alert per month), USD per UTC month. */
  monthly_ai_warning_usd: number;
  /** Automatic analyses are skipped at or above it (admin "Analyze now" can override). */
  monthly_ai_hard_stop_usd: number;
  /** Anti-runaway cap on analyses per UTC day; nothing overrides it. */
  daily_analysis_safety_limit: number;
  /** Incident triage runs (kind triage) per UTC day: a separate counter (default 10). */
  max_triage_runs_per_day: number;
  /** Remediation agent model: one of the ENABLED catalog.REMEDIATION_MODELS (default Claude Haiku 4.5). */
  remediation_model_id: string;
  /** Remediation runs per UTC month (1..50, default 5); the runner reserves one slot per run. */
  max_remediations_per_month: number;
  /** Extended-thinking budget of the remediation agent (low = off, medium = 4,000, high = 10,000 tokens). */
  remediation_effort: RemediationEffort;
  /** Claude Agent SDK max_turns per remediation run (5..50, default 25). */
  remediation_max_turns: number;
  /** Input + output tokens per remediation run (20,000..400,000, default 120,000). */
  remediation_max_tokens: number;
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

export type CostFieldName =
  | "monthly_ai_warning_usd"
  | "monthly_ai_hard_stop_usd"
  | "daily_analysis_safety_limit"
  | "max_triage_runs_per_day";

/** Integer guardrails of the remediation agent (runtime_config.BOUNDS). */
export type RemediationCapName = "max_remediations_per_month" | "remediation_max_turns" | "remediation_max_tokens";

export type ConfigBounds = Record<CapName | CostFieldName, { min: number; max: number }> &
  Partial<Record<RemediationCapName, { min: number; max: number }>>;

/* ------------------------------------------------------------------------ */
/* Remediation agent catalog (catalog.REMEDIATION_MODELS, Claude Agent SDK)  */
/* ------------------------------------------------------------------------ */

export type RemediationEffort = "low" | "medium" | "high";

/** catalog.RemediationModelInfo.as_dict */
export interface RemediationModel {
  model_id: string;
  name: string;
  foundation_model_id: string;
  input_per_million_usd: number;
  output_per_million_usd: number;
  /** Disabled entries are listed (greyed out) but rejected everywhere. */
  enabled: boolean;
  /** E.g. "not enabled on this account" (null when enabled). */
  disabled_reason: string | null;
  /** The built-in default (Claude Haiku 4.5). */
  default: boolean;
  /** Pricier than the default model. */
  budget_warning: boolean;
  /** Cost of a typical remediation run per effort (catalog.REMEDIATION_TYPICAL_TOKENS). */
  estimated_run_cost_usd_by_effort: Record<RemediationEffort, number>;
}

/** catalog.remediation_catalog_view */
export interface RemediationCatalog {
  default_model_id: string;
  default_effort: RemediationEffort;
  efforts: RemediationEffort[];
  /** Effort -> MAX_THINKING_TOKENS (0 = extended thinking off). */
  thinking_budgets: Record<RemediationEffort, number>;
  typical_run_tokens_by_effort: Record<RemediationEffort, { input: number; output: number }>;
  models: RemediationModel[];
}

/** catalog.catalog_remediation_options: top-level keys of /admin/ai/config and /admin/remediations. */
export interface RemediationOptions {
  remediation_models: RemediationModel[];
  remediation_efforts: RemediationEffort[];
  remediation_thinking_budgets: Record<RemediationEffort, number>;
}

export interface AdminLimits {
  prompt_max_chars: number;
  note_max_chars: number;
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

/** admin.ai_spend: the month-to-date AI spend ledger (seeded from the run log once). */
export interface AiSpend extends AiBudget {
  /** The account-wide AWS Budget (all services), for reference. */
  budget_limit_usd: number;
  recent_runs_cost_usd: number;
  recent_run_count: number;
  /** Charged attempts + runs seeded from the run log. */
  run_count_mtd: number;
  charged_usd: number;
  /** Spend already in the run log when the month's ledger started. */
  seed_usd: number;
  seeded_at: string | null;
  truncated: boolean;
  warning_alert_sent_at: string | null;
  hard_stop_alert_sent_at: string | null;
  analyses_today: number;
  source: "ledger";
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

/** graph_spec.graph_structure / transcript_graph_structure / triage_graph_structure */
export interface GraphStructure {
  kind: AnalysisKind;
  nodes: GraphNode[];
  edges: GraphEdge[];
  start: string;
  end: string;
  /** Tool loop of the filing analyst / triage graph; null for the transcript graph (no tools). */
  tool_loop: { node: string; tools: string[]; label: string } | null;
  core_nodes: string[];
  optional_nodes: string[];
  llm_nodes: string[];
  mermaid: string;
}

/** GET /admin/ai/config */
export interface AdminConfigResponse extends Partial<RemediationOptions> {
  config: RuntimeAIConfig;
  /** "dynamodb" (saved), "builtin" (never saved) or "fallback" (stored item invalid). */
  source: "dynamodb" | "builtin" | "fallback";
  builtin_default: RuntimeAIConfig;
  catalog: ModelCatalog;
  /** The remediation agent's separate catalog (never part of the analyst allowlist). */
  remediation_catalog?: RemediationCatalog;
  bounds: ConfigBounds;
  limits: AdminLimits;
  versions: ConfigVersion[];
  audit: AuditEntry[];
  spend: AiSpend;
  recent_runs: AdminRun[];
  graph: GraphStructure;
  /** Sibling earnings call graph: same runtime config (its LLM nodes are overridable). */
  transcript_graph: GraphStructure;
  /** Incident triage graph (4 nodes, built-in prompts: not editable from the panel). */
  triage_graph?: GraphStructure;
  /** Every graph: filing, transcript and triage (in that order). */
  graphs?: GraphStructure[];
  dry_run_available: boolean;
  transcript_analysis_available: boolean;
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

/* ------------------------------------------------------------------------ */
/* Earnings call transcripts (api/transcripts.py): AI analysis + short quotes */
/* only, never the transcript itself.                                         */
/* ------------------------------------------------------------------------ */

export type TranscriptStatus = "QUEUED" | "STORED" | "PENDING" | "NOT_AVAILABLE" | "ERROR" | "UNAVAILABLE";
export type CallTone = "positive" | "cautiously_positive" | "neutral" | "mixed" | "cautious" | "negative";
export type GuidanceDirection =
  | "raised"
  | "maintained"
  | "lowered"
  | "initiated"
  | "withdrawn"
  | "not_provided"
  | "unclear";
export type ConsistencyAssessment = "consistent" | "mostly_consistent" | "mixed" | "inconsistent" | "not_assessable";
export type DirectionVsPrior = "raised" | "maintained" | "lowered" | "initiated" | "withdrawn" | "unknown";
export type GuidancePeriodType = "next_quarter" | "fiscal_year" | "other";

/** api/transcripts.guidance_item_view: one structured guidance item (value exactly as stated). */
export interface GuidanceItem {
  /** Normalized metric (revenue, eps, gross_margin, capex, units, ...). */
  metric: string;
  metric_as_stated: string;
  period_type: GuidancePeriodType;
  period_label: string;
  /** Comparable period ("2026Q1", "FY2026", "other:..."), computed in Python. */
  period_key: string | null;
  /** The value or range exactly as stated; empty when no number was given. */
  value_text: string;
  qualifier: string;
  kind: "numeric" | "qualitative";
  direction_vs_prior: DirectionVsPrior;
  /** computed = compared in Python with the prior call; stated = said on the call. */
  direction_source: "computed" | "stated" | "none";
  prior_value_text: string | null;
  speaker: string | null;
  speaker_title: string | null;
  /** false when a number of value_text was not found in the transcript. */
  verified: boolean;
  /** Short verbatim quote (at most 40 words); absent in the history view. */
  quote?: string | null;
}

export interface OutlookStatement {
  text: string;
  speaker: string | null;
  speaker_title: string | null;
  quote?: string | null;
}

/** api/transcripts.guidance_view (formal_guidance_given is null for older analyses). */
export interface CallGuidance {
  formal_guidance_given: boolean | null;
  /** "No formal guidance given" when formal_guidance_given is false. */
  notice: string | null;
  summary: string;
  direction: GuidanceDirection | null;
  items: GuidanceItem[];
  qualitative_outlook: OutlookStatement[];
}

export interface QuarterGuidance extends CallGuidance {
  quarter: string;
  /** "Q4 FY2026" */
  label: string;
  generated_at: string | null;
  prior_quarter: string | null;
  confidence: Confidence | null;
}

/** GET /companies/{ticker}/guidance: latest call (with quotes) + history, newest first. */
export interface CompanyGuidanceResponse {
  ticker: string;
  latest: QuarterGuidance | null;
  history: QuarterGuidance[];
}

/** Deterministic averages of the provider's per-turn sentiment (-1 to 1). */
export interface CallSentiment {
  overall_avg: number | null;
  management_avg: number | null;
  analyst_avg: number | null;
  management_minus_analyst: number | null;
  management_turns_scored: number | null;
  analyst_turns_scored: number | null;
  scored_turns: number | null;
}

export interface CallSpeaker {
  name: string;
  title: string;
  role: "management" | "analyst" | "operator" | "other" | string;
  turns: number;
  words: number;
  avg_sentiment: number | null;
}

/** api/transcripts.analysis_summary */
export interface CallAnalysisSummary {
  summary: string;
  tone: CallTone | null;
  guidance_direction: GuidanceDirection | null;
  formal_guidance_given: boolean | null;
  guidance_count: number;
  guidance_summary: string;
  consistency: ConsistencyAssessment | null;
  confidence: Confidence | null;
  generated_at: string | null;
  model_id: string | null;
  estimated_cost_usd: number | null;
}

/** api/transcripts.meta_view: one call (quarter = fiscal YYYYQn; Q4 = the annual call). */
export interface EarningsCall {
  quarter: string;
  label: string;
  status: TranscriptStatus | string;
  fiscal_year: number | null;
  fiscal_period: string | null;
  form: string | null;
  accession: string | null;
  filing_date: string | null;
  report_date: string | null;
  fetched_at: string | null;
  turn_count: number | null;
  word_count: number | null;
  speaker_count: number | null;
  attempts: number | null;
  next_attempt_on: string | null;
  sentiment: CallSentiment;
  speakers: CallSpeaker[];
}

/** GET /companies/{ticker}/transcripts */
export interface CompanyTranscriptsResponse {
  ticker: string;
  transcripts: (EarningsCall & { analysis: CallAnalysisSummary | null })[];
  latest_analyzed_quarter: string | null;
  stored_count: number;
}

/** At most 3 per call, each at most 40 words (enforced by the API). */
export interface CallQuote {
  speaker: string;
  title: string | null;
  text: string;
}

export interface CallReview {
  summary: string;
  management_tone: { label: CallTone | null; rationale: string };
  guidance: CallGuidance;
  key_themes: { theme: string; detail: string }[];
  analyst_concerns: { topic: string; detail: string }[];
  changes_vs_prior: string[];
  consistency: { assessment: ConsistencyAssessment | null; notes: string[] };
  confidence: Confidence | null;
  confidence_rationale: string;
}

/** api/transcripts.analysis_view */
export interface CallAnalysis {
  run_id: string;
  generated_at: string;
  model_id: string;
  effort: AnalystEffort | null;
  llm_calls: number | null;
  input_tokens: number;
  output_tokens: number;
  estimated_cost_usd: number;
  config_version: number | null;
  chunk_count: number | null;
  chunks_analyzed: number | null;
  partial: boolean | null;
  confidence: Confidence | null;
  tone: CallTone | null;
  guidance_direction: GuidanceDirection | null;
  formal_guidance_given: boolean | null;
  guidance_count: number | null;
  consistency: ConsistencyAssessment | null;
  prior_quarter: string | null;
  source_sentiment: CallSentiment;
  /** Computed in Python from the SEC filing of the same fiscal period. */
  reported_figures: {
    available: boolean;
    period: string | null;
    basis: "annual" | "quarterly" | null;
    figures: Record<string, string>;
    note: string | null;
  };
  number_checks: { text: string; source: "reported_figures" | "transcript" | null }[];
  unverified_numbers: string[];
  analysis: CallReview;
  quotes: CallQuote[];
}

/** GET /companies/{ticker}/transcripts/{quarter} */
export interface CompanyTranscriptResponse {
  ticker: string;
  company_name: string | null;
  quarter: string;
  transcript: EarningsCall;
  analysis: CallAnalysis | null;
}

/** POST /admin/ai/transcripts/analyze (admin group) */
export interface AnalyzeTranscriptRequest {
  ticker: string;
  quarter: string;
  force?: boolean;
  /** Pass the monthly AI hard stop for this one run (same contract as filings). */
  override_budget?: boolean;
}

export interface AnalyzeTranscriptResponse {
  execution_name: string;
  status: "RUNNING";
  kind: "transcript";
  ticker: string;
  quarter: string;
  force: boolean;
  override_budget: boolean;
}

/* ------------------------------------------------------------------------ */
/* Incident triage (api/incidents.py) and the admin fault-injection switch   */
/* (faults.py). No ARNs or account ids ever reach these responses.           */
/* ------------------------------------------------------------------------ */

export type IncidentStatus = "OPEN" | "RESOLVED" | "CLOSED" | "SUPERSEDED";
export type IncidentSeverity = "critical" | "high" | "medium" | "low";
/** incidents.COMPONENT_TITLES keys ("pipeline" is the fallback). */
export type IncidentComponent = "api" | "ingest" | "scheduler" | "agent" | "filings-dlq" | "transcripts-dlq" | "pipeline";

/** incidents.public_incident_view: explicit allow-list, redacted. */
export interface PublicIncidentSummary {
  incident_id: string;
  /** Public title by alarm (e.g. "API errors"), never a resource name. */
  title: string;
  status: IncidentStatus;
  severity: IncidentSeverity | null;
  /** Public-safe summary (at most 300 chars). */
  summary: string;
  affected_component: IncidentComponent | string;
  component_title: string;
  opened_at: string | null;
  resolved_at: string | null;
  duration_seconds: number | null;
  /**
   * The ONLY remediation detail public visitors get (store.public_status):
   * PENDING / RUNNING -> "pending", PR_OPENED -> "pr_opened", anything else null.
   * Never the PR, branch, errors, cost or trace.
   */
  remediation_status?: PublicRemediationStatus | null;
}

export type PublicRemediationStatus = "pending" | "pr_opened";

/** GET /incidents (newest first, `limit` 1..50, default 20). */
export interface PublicIncidentsResponse {
  incidents: PublicIncidentSummary[];
}

/** incidents._evidence_view: one evidence item (console link only for *.console.aws.amazon.com). */
export interface IncidentEvidence {
  source: string;
  quote: string;
  resource_label: string;
  /** Empty string when there is no safe console link. */
  aws_console_url: string;
}

/** incidents.admin_incident_view: the full report (still redacted). */
export interface AdminIncident {
  incident_id: string;
  title: string;
  status: IncidentStatus | string;
  severity: IncidentSeverity | string | null;
  summary: string | null;
  probable_root_cause: string | null;
  affected_component: IncidentComponent | string | null;
  suggested_next_steps: string[];
  looks_like_code_bug: boolean | null;
  code_bug_rationale: string | null;
  deploy_correlation: string | null;
  evidence: IncidentEvidence[];
  /** Full alarm name (project prefix included). */
  alarm_name: string | null;
  /** Alarm name without the project prefix (e.g. "api-errors"). */
  alarm_label: string;
  alarm_reason: string | null;
  state_value: string | null;
  previous_state: string | null;
  state_timestamp: string | null;
  /** "eventbridge" (alarm state change) or "admin" (manual triage). */
  source: string | null;
  started_at: string | null;
  opened_at: string | null;
  resolved_at: string | null;
  duration_seconds: number | null;
  superseded_by: string | null;
  /** How the report was produced ("structured", "fallback", ...). */
  report_source: string | null;
  /** Fault-injection mode active when the incident was triaged (demo faults). */
  fault_mode: FaultMode | string | null;
  run_id: string | null;
  model_id: string | null;
  llm_calls: number | null;
  input_tokens: number | null;
  output_tokens: number | null;
  cost_usd: number | null;
  tool_calls: string[];
  /** The incident's remediation (newest run, else the compact map on the incident); null when none. */
  remediation?: IncidentRemediation | null;
}

/** store.STATUSES */
export type RemediationStatus = "PENDING" | "RUNNING" | "PR_OPENED" | "NO_FIX" | "FAILED" | "SKIPPED";
export type RemediationTrigger = "auto" | "admin";

/** incidents._admin_remediation_view (store.summary_view): pr_url only when https://github.com/... */
export interface IncidentRemediation {
  remediation_id: string;
  status: RemediationStatus | string;
  pr_number: number | null;
  pr_url: string | null;
  branch: string | null;
  cost_usd: number | null;
  updated_at: string | null;
}

/** incidents.triage_today: triage runs used today (UTC) vs. max_triage_runs_per_day. */
export interface TriageToday {
  day: string;
  count: number;
  cap: number;
}

/** GET /admin/incidents */
export interface AdminIncidentsResponse {
  incidents: AdminIncident[];
  triage_today: TriageToday;
  /** False when the analyst state machine is not configured (manual triage disabled). */
  triage_available: boolean;
}

/** GET /admin/incidents/{incident_id}: the incident + its run and per-node trace. */
export interface AdminIncidentDetailResponse {
  incident: AdminIncident;
  run: AdminRun | null;
  trace: TraceEntry[];
}

/** POST /admin/incidents/triage body (no alarm_name = first project alarm in ALARM, else a manual health check). */
export interface TriggerTriageRequest {
  alarm_name?: string;
  /** Pass the monthly AI hard stop for this one run (the daily triage cap still applies). */
  override_budget?: boolean;
}

/** 202 Accepted (never the execution ARN). */
export interface TriggerTriageResponse {
  run_id: string;
  execution_name: string;
  status: "RUNNING";
  kind: "triage";
  alarm_name: string;
  force: true;
  override_budget: boolean;
}

/* ------------------------------------------------------------------------ */
/* Remediation agent (api/incidents.py, remediation/store.py)               */
/* ------------------------------------------------------------------------ */

/** POST /admin/incidents/{incident_id}/remediate body. */
export interface RequestRemediationRequest {
  /** Pass the monthly AI hard stop for this one run (the monthly remediation cap still applies). */
  override_budget?: boolean;
  /** An ENABLED remediation model; default: the runtime config's remediation_model_id. */
  model_id?: string;
}

/** 202 Accepted: the queued PENDING run (409 when the incident already has one). */
export interface RequestRemediationResponse {
  remediation_id: string;
  incident_id: string;
  status: "PENDING";
  trigger: RemediationTrigger;
  model_id: string;
  override_budget: boolean;
  branch: string;
}

/** runner.AgentOutcome.trace_summary */
export interface RemediationTraceSummary {
  turns: number;
  tools_used: Record<string, number>;
  tool_calls: number;
  final_summary: string;
  is_error: boolean;
  timed_out: boolean;
  total_tokens: number;
  token_budget_exceeded: boolean;
  budget_stopped: boolean;
  /** The SDK hit max_turns (the usage is still recorded; a passing change may still open a PR). */
  reached_max_turns?: boolean;
}

/** One deterministic safety-gate check (ruff / pytest). */
export interface RemediationCheck {
  name: string;
  command: string;
  passed: boolean;
}

/** incidents.remediation_run_view (store.run_view): the admin view of one run. */
export interface RemediationRun {
  remediation_id: string;
  incident_id: string;
  incident_sk?: string;
  status: RemediationStatus | string;
  trigger: RemediationTrigger | string;
  requested_by: string | null;
  override_budget: boolean;
  model_id: string;
  branch: string | null;
  ci_dispatched: boolean;
  input_tokens: number;
  output_tokens: number;
  cache_read_tokens: number;
  cache_write_tokens: number;
  cost_usd: number;
  created_at: string;
  updated_at: string;
  started_at?: string | null;
  finished_at?: string | null;
  pr_number?: number | null;
  /** Only https://github.com/... links (else null). */
  pr_url: string | null;
  summary?: string | null;
  trace_summary?: RemediationTraceSummary | null;
  error?: string | null;
  changed_files?: string[];
  checks?: RemediationCheck[];
  email_sent?: boolean;
  /** Run limits enforced at run time (runtime config). */
  effort?: RemediationEffort | string | null;
  max_turns?: number | null;
  max_tokens?: number | null;
  token_budget_exceeded?: boolean;
}

/** incidents.remediation_usage: this month's runs vs the cap + the active run limits. */
export interface RemediationUsage {
  /** UTC month, "YYYY-MM". */
  month: string;
  count: number;
  cap: number;
  allowed_models: string[];
  default_model_id: string;
  effort: RemediationEffort;
  max_turns: number;
  max_tokens: number;
  estimated_run_cost_usd: number;
}

/** GET /admin/remediations (newest first, `limit` 1..50, default 20). */
export interface AdminRemediationsResponse extends RemediationOptions {
  remediations: RemediationRun[];
  usage: RemediationUsage;
}

/** GET /admin/remediations/{remediation_id} */
export interface AdminRemediationResponse {
  remediation: RemediationRun;
}

/** GET /demo/probe while code_bug_demo is off (while it is on, the real bug makes it fail with 500). */
export type DemoProbeResponse =
  | { status: "idle"; message: string }
  | {
      status: "evaluated";
      snapshot: { ticker: string; revenue: number; operating_income: number; operating_margin: number };
    };

export type FaultMode = "off" | "api_error" | "api_latency" | "ingest_error" | "code_bug_demo";

/** faults.fault_view: active only while mode != off and not expired. */
export interface FaultState {
  active: boolean;
  mode: FaultMode;
  expires_at: string | null;
  remaining_seconds: number;
  duration_minutes: number | null;
  note: string | null;
  updated_at: string | null;
  updated_by: string | null;
}

/** GET /admin/faults */
export interface FaultStateResponse extends FaultState {
  modes: FaultMode[];
  duration_bounds: { min: number; max: number; default: number };
  /** False when the filings DLQ is not configured (DLQ demo disabled). */
  dlq_available: boolean;
}

/** PUT /admin/faults body (duration 1..30 minutes, default 10; mode "off" clears). */
export interface SetFaultRequest {
  mode: FaultMode;
  duration_minutes?: number;
  note?: string;
}

/** PUT /admin/faults response: the new switch state. */
export type SetFaultResponse = FaultState;

/** faults.poison_body */
export interface DlqPoisonMessage {
  injected_fault: true;
  kind: "demo_poison";
  created_at: string;
  reason: string;
}

/** POST /admin/faults/dlq-poison */
export interface DlqPoisonResponse {
  sent: true;
  message: DlqPoisonMessage;
}

/** POST /admin/faults/dlq-clear: only injected_fault messages are deleted. */
export interface DlqClearResponse {
  deleted: number;
  kept_real_messages: number;
  failed: number;
}
