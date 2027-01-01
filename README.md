# financial-analyst-agent

A serverless **financial analyst agent** on AWS. Every day it checks **SEC EDGAR** for new
10-K / 10-Q filings of a watchlist, stores the XBRL financial data and the filing document,
and then an LLM agent (LangGraph + Amazon Bedrock, orchestrated by Step Functions) computes
ratios, compares periods, flags red flags, reads MD&A / risk factors and emails a report.
It also fetches **earnings call transcripts** (Alpha Vantage) within a hard daily request
budget and reviews each call **guidance first** (structured guidance per metric and period,
verified against the call and compared with the prior call in Python), then tone, themes,
analyst concerns, changes vs the prior call and consistency with the reported numbers.

This is a public DevOps / platform-engineering portfolio project. It is built
**Terraform-first** and costs close to **$0/month**. It covers Lambda, API Gateway,
Step Functions, EventBridge, SQS/SNS, SES, DynamoDB, S3, CloudWatch, CodeDeploy, Bedrock,
GitHub Actions with OIDC, and LangGraph / LangChain.

> **Status:** Phase 1 (foundation), Phase 2 (ingestion), the dashboard (API + web),
> automatic CD with CodeDeploy blue/green / canary and automatic rollback, and the
> **Phase 4 AI analyst agent** (Step Functions + LangGraph on Bedrock, Amazon Nova Micro by
> default) with its **admin panel** (`/admin`: runtime model / prompt / node config with
> versions, audit log, rollback and dry runs), the **earnings call transcripts** pipeline
> (ingestion, AI review, dashboard; see [Earnings call transcripts](#earnings-call-transcripts))
> and the **incident triage agent** (CloudWatch alarm → read-only LangGraph triage →
> `/incidents`, auto-resolve on `OK`; see [Incident Triage Agent](#incident-triage-agent))
> and the **remediation agent** (code-bug incidents → Claude Agent SDK in GitHub Actions →
> safety-gated fix PR for human review; see
> [Remediation Agent (Claude Agent SDK)](#remediation-agent-claude-agent-sdk)) are implemented. Everything else is **planned**.

## Architecture

Everything shown is implemented. The agent's internals are in
[Phase 4: AI Analyst Agent](#phase-4-ai-analyst-agent).

```mermaid
flowchart LR
    subgraph GitHub
        GH["GitHub Actions<br/>(OIDC, no static keys)"]
    end

    SEC[("SEC EDGAR<br/>data.sec.gov / www.sec.gov")]
    AV[("Alpha Vantage<br/>EARNINGS_CALL_TRANSCRIPT<br/>≤ 20 req/day")]

    subgraph AWS["AWS account (us-east-1)"]
        EB["EventBridge Scheduler<br/>daily 06:30 ET"]
        SCH["Lambda: scheduler<br/>(run / add_company /<br/>reingest_company)"]
        Q["SQS: filings"]
        DLQ["SQS: filings-dlq"]
        TQ["SQS: transcripts<br/>(+ transcripts-dlq)"]
        SM[("Secrets Manager<br/>Alpha Vantage key")]
        ING["Lambda: ingest<br/>(max concurrency 2,<br/>partial batch failures)"]
        DDB[("DynamoDB (single table)<br/>watchlist, cursor,<br/>filing index, financials")]
        S3[("S3 data bucket<br/>raw filings, companyfacts,<br/>normalized JSON")]
        CW["CloudWatch<br/>logs (14 d) + alarms"]
        SNS["SNS: alerts<br/>(e-mail)"]
        TF[("S3<br/>Terraform state")]

        BUS["EventBridge bus<br/>FilingIngested /<br/>TranscriptIngested"]
        SFN["Step Functions Standard<br/>analyst workflow"]
        AGT["Lambda: agent<br/>(container, LangGraph)"]
        BR["Bedrock<br/>Nova Micro (default)<br/>+ 5 allowlisted models"]
        API["API Gateway + Lambda<br/>dashboard API"]
        SES["SES report<br/>(opt-in)"]
    end

    EB -- "invoke (scoped role)" --> SCH
    SCH -- "watchlist + cursor" --> DDB
    SCH -- "submissions (≤1 req/s)" --> SEC
    SCH -- "1 message per new filing" --> Q
    Q -- "ESM, batch 3" --> ING
    Q -- "after 5 receives" --> DLQ
    ING -- "companyfacts + primary doc<br/>(≤2 req/s per process)" --> SEC
    ING --> S3
    ING --> DDB
    DLQ -- "visible > 0" --> CW
    SCH -- "wanted calls (≤ budget)" --> TQ
    TQ -- "2nd ESM, batch 5" --> ING
    SM -- "GetSecretValue (ingest only)" --> ING
    ING -- "1 req/s, budget first" --> AV
    TQ -. "DLQ visible > 0" .-> CW
    CW --> SNS
    GH -- "terraform plan" --> TF

    API -- "add_company" --> SCH
    ING -- "new 10-K / 10-Q,<br/>new latest call" --> BUS
    BUS --> SFN
    API -- "POST /analyze (JWT)" --> SFN
    API -- "admin: dry run (async)" --> AGT
    SFN -- "agent:live" --> AGT
    AGT --> BR
    AGT --> DDB
    AGT --> S3
    AGT --> SES
```

## Phases

| Phase | Scope | Status |
|---|---|---|
| 1 | Repo layout, remote state bucket (S3 native locking), AWS Budget, GitHub OIDC deploy + plan roles, CI (fmt / validate / plan / ruff / pytest) | **Done** |
| 2 | Ingest: EventBridge Scheduler → scheduler Lambda → SQS (+ DLQ) → ingest Lambda → SEC EDGAR `submissions` + `companyfacts` + primary document → S3 / DynamoDB; XBRL normalization; `add_company`; alarms → SNS | **Done** |
| 3 | Agent: Step Functions + LangGraph on Bedrock: ratios, period comparison, red flags, MD&A / risk factors, SES report | **Done** (see [Phase 4: AI Analyst Agent](#phase-4-ai-analyst-agent)) |
| 4 | Quality and supply chain: wider pytest coverage, Trivy (IaC + dependencies), packaging of Lambda artifacts | **In progress**: Trivy gate on the agent container image |
| 5 | Delivery: CodeDeploy canary / blue-green for Lambda aliases with CloudWatch-alarm rollback, gated apply from GitHub Actions | **Done** (see [CI/CD](#cicd-githubworkflows)) |
| 6 | Observability and secrets: OpenTelemetry → CloudWatch / X-Ray, dashboards and alarms, Secrets Manager / SSM | **Done**: [OpenTelemetry tracing on every Lambda + CloudWatch dashboard](#observability-opentelemetry-tracing-and-the-cloudwatch-dashboard), [SLOs, error budgets and burn-rate alarms](#slos-error-budgets-and-burn-rate-alarms); Secrets Manager holds the Alpha Vantage key |
| 7 | AI operations: on-call triage agent, plus a Claude Agent SDK remediation agent that opens PRs | **Done**: [incident triage agent](#incident-triage-agent) and [remediation agent](#remediation-agent-claude-agent-sdk) |

## Repository layout

```
infra/
  bootstrap/            # Terraform: S3 remote-state bucket (applied once, by an admin)
  envs/dev/             # Main Terraform root for the dev account (planned by CI)
  modules/
    budget/             # Account-wide monthly cost budget + email alerts
    github-oidc-roles/  # GitHub OIDC deploy / plan roles, workload permissions boundary
    data-store/         # S3 data bucket + DynamoDB single table
    alerts/             # SNS alert topic + e-mail subscription
    ingestion/          # SQS + DLQ (filings, transcripts), scheduler / ingest Lambdas, Alpha Vantage
                        #   secret (container only), IAM, schedule, alarms
    api/                # Dashboard HTTP API: Cognito, API Gateway (HTTP API), API Lambda
    codedeploy/         # CodeDeploy app + deployment groups, pre-traffic hook Lambda, service role
    ecr/                # Private ECR repository (scan on push, lifecycle: 5 tagged, untagged 1 day)
    agent/              # AI analyst: container Lambda, Step Functions, EventBridge bus/rule, SES, IAM
    observability/      # CloudWatch dashboard financial-analyst-agent-observability
src/financial_analyst/
  config.py             # SEC endpoints, User-Agent, defaults
  tracing.py            # OpenTelemetry tracing: provider, sampler, propagation, botocore spans
  xray_exporter.py      # span -> X-Ray segment document, UDP to the Lambda X-Ray daemon
  ingest/               # sec_client, filings, xbrl (normalization), store, scheduler, worker;
                        #   transcripts (quarter mapping, parsing, planning), alphavantage (client +
                        #   Secrets Manager key), transcript_store (claims, daily budget), transcript_worker
  api/                  # dashboard API: service (views, ratios, caches), admin (/admin/ai/*), handler (routing),
                        #   transcripts (earnings call views: AI analysis + short quotes, /status block)
  deploy/hook.py        # CodeDeploy BeforeAllowTraffic smoke-test hook
  redact.py             # strips account ids / ARN prefixes / e-mails from user-facing text
  agent/                # AI analyst: metrics, filing text, LangGraph/Bedrock graph, guardrails, handler,
                        #   catalog (model allowlist), graph_spec (topology), runtime_config (versioned config),
                        #   transcript_graph (earnings call map-reduce graph)
scripts/
  resolve_ciks.py       # ticker -> CIK from SEC company_tickers.json (watchlist seed)
  inspect_ingestion.py  # read-only end-to-end check (DynamoDB / S3 / SQS)
  deploy_lambdas.py     # CD: shift the live aliases through CodeDeploy, wait, report
  redact_tf_output.py   # CI/CD: redact Terraform output for public logs / PR comments
  build_lambda_deps.py  # vendor requirements-lambda.txt (OpenTelemetry) for the Lambda zip
tests/                  # pytest + moto, no network (fake Bedrock model for the agent)
Dockerfile.agent        # agent Lambda container image (linux/arm64)
requirements-agent.txt  # pinned agent runtime libraries (also installed for tests)
requirements-lambda.txt # hash-pinned third-party packages of the zip Lambdas (OpenTelemetry only)
web/                    # Next.js dashboard (Vercel, incl. the /admin panel); vercel.json = ignored build step
.github/workflows/
  ci.yml                # PR / push checks with path filters, PR plan comment
  cd.yml                # push to main: checks -> agent image -> apply -> CodeDeploy -> smoke test
```

## Phase 1 details

### Terraform remote state (`infra/bootstrap`)

* Bucket `financial-analyst-agent-tfstate-<account-id>`: versioning, SSE-S3 (AES256, no KMS
  cost), all public access blocked, `BucketOwnerEnforced`, a bucket policy that denies
  non-TLS requests and TLS < 1.2, old versions expire after 90 days, and
  `prevent_destroy = true`.
* Locking uses **S3 native locking** (`use_lockfile = true`, Terraform ≥ 1.10). There is no
  DynamoDB lock table.
* State keys: `envs/dev/terraform.tfstate` (CI can access this) and
  `bootstrap/terraform.tfstate` (admin only; CI is explicitly denied writes to it).

### Budget (`infra/modules/budget`)

An **account-wide** monthly cost budget of **$10**. It emails alerts when **actual** spend
passes **80%** and when **forecasted** spend passes **100%**. There is deliberately no
`Project` tag filter: cost allocation tags may not be activated in this dev account, and a
tag filter would then silently report $0.

### GitHub OIDC (`infra/modules/github-oidc-roles`)

* The account's existing OIDC provider
  (`token.actions.githubusercontent.com`, shared with other projects) is **only looked up**
  with a data source. It is never imported, managed or tagged here.
* The repo uses GitHub's **immutable subject claims**
  (`repo:alebarquin@34867456/financial-analyst-agent@1518727079`). The legacy name-based
  subjects are trusted as well (toggle: `include_legacy_oidc_subjects`). Every match is an
  exact `StringEquals` with no wildcards, and `aud = sts.amazonaws.com`.

| Role | Trusted subjects | Permissions | Used by |
|---|---|---|---|
| `financial-analyst-agent-github-deploy` | `…:ref:refs/heads/main`, `…:environment:dev` | read + manage `financial-analyst-agent-*` resources + state read/write + CodeDeploy deployments, with guardrails | CI plan on pushes to `main`; the CD `deploy` job (GitHub Environment `dev`, restricted to `main`) |
| `financial-analyst-agent-github-plan` | `…:pull_request` | **read-only** metadata + read of `envs/` state | pull requests |

**Why two roles:** the repository is public. Workflows triggered by a PR run whatever code is
on the PR branch, so PRs get only a read-only role. The deploy role trusts only `main` and the `dev`
environment, which only `main` may deploy to. Fork
PRs never receive an OIDC token, so CI skips their plan job.

#### Least privilege and escalation guardrails

* Write access is scoped to the **`financial-analyst-agent-*` name prefix** for S3, Lambda,
  Step Functions, EventBridge (+ Scheduler), SQS, SNS, DynamoDB, CloudWatch Logs and alarms,
  CodeDeploy, Secrets Manager, SSM Parameter Store and Budgets.
* **No `iam:*`.** The deploy role can only create or modify roles named
  `financial-analyst-agent-*`, and **only if they carry the permissions boundary**
  `financial-analyst-agent-workload-boundary`. It can only attach project policies or AWS
  `service-role/*` policies (plus `AWSXrayWriteOnlyAccess`). It can pass project roles only to
  specific services (Lambda, Step Functions, EventBridge, Scheduler, CodeDeploy,
  API Gateway, SNS).
* The boundary limits every workload role to project-prefixed resources, plus Bedrock
  invoke, X-Ray / `PutMetricData`, and vended-log delivery. It grants no IAM and denies
  access to the state bucket.
* Explicit **denies** on the deploy role: it cannot modify the two CI roles, their
  `financial-analyst-agent-ci-*` policies or the boundary; cannot remove a permissions
  boundary; cannot `sts:AssumeRole` (role chaining); cannot change the state bucket's
  configuration or delete object versions; and cannot write `bootstrap/*` state.
* The plan role reads metadata only. It has no `s3:GetObject` outside `envs/` state, no
  `secretsmanager:GetSecretValue`, no DynamoDB item reads except `GetItem` on the
  `WATCHLIST` partition (public tickers/CIKs, needed to refresh the seeded items; added in
  phase 2), and no `lambda:GetFunction` outside the project prefix.

#### Broad permissions (stated honestly)

* **API Gateway:** `apigateway:GET/POST/PUT/PATCH/DELETE` on `arn:aws:apigateway:us-east-1::/*`.
  API Gateway resources are addressed by generated IDs, so they cannot be scoped by name.
  This applies **region-wide**, in both the deploy role and the boundary.
* **SES identities:** `ses:*` on `identity/*`. Identities are e-mail addresses or domains and
  cannot carry the project prefix, so this covers every SES identity in the account and
  region.
* **Lambda event source mappings:** these have UUID ARNs. Create/update/delete are limited by
  the `lambda:FunctionArn` condition, but tagging (`TagResource` / `UntagResource`) is
  allowed on every event source mapping.
* **Read-only metadata** (`Describe*` / `List*` for CloudWatch, CodeDeploy, DynamoDB,
  EventBridge, Logs, SES, SNS, SQS, Step Functions list calls, `ssm:DescribeParameters`,
  `secretsmanager:DescribeSecret`, `apigateway:GET`) applies account-wide. Terraform refresh
  needs it, and it can reveal resource names and configuration of other projects in the
  account, but not their data.
* **Workload roles:** the deploy role can set a workload role's trust policy to any principal.
  The boundary still caps that role to project resources, but project data could then be
  shared with an external principal. Pull-request review on `main` is the control here.
* **Boundary extras:** Bedrock invoke (any foundation model or inference profile),
  `cloudwatch:PutMetricData`, X-Ray writes and vended-log delivery actions apply to `*`,
  because AWS offers no meaningful resource-level scoping for them.
* **Self-management:** the CI roles cannot change themselves. Any change to the
  `github-oidc-roles` module must be applied by an administrator from a workstation (see
  below). This is intentional.

## Phase 2 details: ingestion

### How ingestion works

1. **EventBridge Scheduler** (`financial-analyst-agent-daily-ingest`, 06:30 America/New_York,
   in the dedicated schedule group `financial-analyst-agent-schedules`) invokes the
   **scheduler** Lambda with `{"action": "run"}`. The schedule's execution role may only
   `lambda:InvokeFunction` on that one function. Its trust policy requires
   `aws:SourceAccount` = this account and `aws:SourceArn` = the project's **schedule group**
   ARN (confused-deputy protection). Scheduler always presents the group ARN, never the
   schedule ARN, and AWS documents that a schedule-level `aws:SourceArn` makes the role
   unassumable (`CreateSchedule` fails with "must allow AWS EventBridge Scheduler to assume
   the role"). The account's `default` group is shared with other projects, so this project
   uses its own group.
2. The scheduler reads the watchlist (`PK = WATCHLIST`). For each company it fetches
   `https://data.sec.gov/submissions/CIK##########.json` and compares it with the company's
   **cursor** (`COMPANY#<cik>` / `STATE`, the acceptance time of the newest 10-K/10-Q seen).
   * **First run** (no cursor): only 10-K/10-Q filed in the last `backfill_years` (default
     **5**, a Terraform variable) are enqueued, about 20 filings per company. The cursor then
     jumps to the newest filing, so the older history counts as *seen* without writing an
     item per historical filing. The submissions `files` pagination is fetched only when
     `filings.recent` does not reach back to the window start.
   * **Later runs:** filings accepted after `cursor - 3 days`. The overlap tolerates EDGAR
     dissemination lag; duplicates are removed by the next step.
   * Every candidate is **claimed** with a conditional put of its filing-index item
     (`status = QUEUED`) and then sent to SQS. If the send fails, the claim is released and
     the cursor is not advanced, so the next run retries it. Re-runs, overlaps and concurrent
     calls therefore never enqueue a filing twice.
   * If one company fails, the others are still processed and the invocation then fails
     (Lambda `Errors` alarm). Async retries: 1 (Lambda) + 2 (Scheduler); the run is idempotent.
3. **SQS** `financial-analyst-agent-filings` holds one self-contained message per filing:
   the CIK, ticker, accession, form, dates, primary document and the raw submissions entry.
   The visibility timeout is **1080 s** (6 × the 180 s ingest timeout), messages are kept
   for 4 days, and after **5** receives a message moves to the DLQ
   `financial-analyst-agent-filings-dlq` (kept for 14 days).
4. The **ingest** Lambda (SQS event source, batch size 3, `maximum_concurrency = 2`,
   `ReportBatchItemFailures`) runs these steps for each message:
   1. It loads **companyfacts** (`https://data.sec.gov/api/xbrl/companyfacts/CIK##########.json`)
      from memory, else from today's S3 snapshot, else from the SEC (then it writes the
      snapshot with an S3 conditional write). The snapshot is a cache shared by all
      containers, so the large companyfacts document is downloaded about **once per company
      per day**, not once per filing. If the filing's accession is missing from a cached copy,
      it refreshes once from the SEC.
   2. It normalizes the filing's periods (see below) and stores the raw submissions entry, the
      companyfacts subset for this accession, the **primary document**
      (`https://www.sec.gov/Archives/edgar/data/{cik}/{accession_no_dashes}/{primaryDocument}`)
      and the normalized JSON in S3.
   3. It writes one DynamoDB row per period, then sets the filing-index item to `INGESTED`.
      That status update is the commit marker.
   * Re-ingesting a filing overwrites the same keys, so ingestion is idempotent.
   * An XBRL 10-K/10-Q with **no facts** in companyfacts yet raises an error, so it is retried
     and eventually lands in the DLQ. An amendment (`10-K/A`, `10-Q/A`) without financial
     facts (e.g. Part III only) is recorded as `NO_FINANCIAL_FACTS` and does not fail.
   * The handler returns `{"batchItemFailures": [{"itemIdentifier": "<messageId>"}]}` with
     only the failed messages. **Malformed messages** (not JSON, wrong version, bad
     CIK/accession/date format) are reported as failures, never dropped. They reach the DLQ
     after 5 receives and trigger the alarm. A record without a `messageId` fails the whole
     batch. When less than ~45 s of the invocation remains, the remaining messages are
     returned as failures so they are retried rather than cut off by the timeout.

### SEC fair access and rate limiting

* Every request sends the descriptive `User-Agent` built in
  `src/financial_analyst/config.py` (`sec_user_agent()`: project name + the contact e-mail
  from the `SEC_CONTACT_EMAIL` environment variable). Terraform sets that variable on both
  Lambdas from `sec_contact_email` in `terraform.tfvars`. If it is missing or invalid the
  code fails with `MissingSecContactError` before any request is sent. It also sends `Accept-Encoding: gzip`, and
  it only goes to `https://data.sec.gov` / `https://www.sec.gov`.
* **Throttle:** a process-wide limiter spaces requests (scheduler 1 req/s, each ingest
  process 2 req/s). Cross-process concurrency is capped by the SQS event source
  `maximum_concurrency = 2`, so the worst case is 1 + 2 × 2 = **5 req/s**, half the SEC
  limit of 10. A Terraform precondition fails the plan if the variables would exceed the
  5 req/s budget. (Reserved concurrency is not an option: this account's Lambda
  concurrency limit is 10, and AWS requires 10 to stay unreserved.)
* **Retries:** on 429, 500, 502, 503, 504, timeouts and connection errors, up to 5 attempts
  with exponential backoff and full jitter (`uniform(0, min(20 s, 0.5 s × 2^n))`).
  `Retry-After` (seconds or HTTP-date) is honoured, capped at 60 s. 403/404/other 4xx are not
  retried.
* Standard library (`urllib`) + boto3 from the runtime only; there are no third-party HTTP
  libraries. A test fails if anything else is imported.

### Normalization and the tag-equivalence table

`src/financial_analyst/ingest/xbrl.py`:

* **Fact selection:** companyfacts mixes facts from every filing (a 10-K repeats prior years
  as comparatives). Only facts whose `accn` equals the filing's accession number are used.
  Only the metric's expected unit is used (`USD`, `USD/shares`, `shares`); other units
  (e.g. foreign currencies) are ignored.
* **Period classification:** duration facts are classified by `end - start`: **ANNUAL**
  350–380 days (52/53-week years included), **QUARTERLY** 80–100 days, **YTD** 170–195
  (6 months) or 260–285 days (9 months). Anything else (e.g. transition periods) is
  skipped. 10-K filings produce ANNUAL rows (usually 3 years comparative); 10-Q filings
  produce QUARTERLY and YTD rows. Amendments follow their base form. **Instant** facts
  (balance sheet) are attached to the rows of the same filing that end on the same date.
  A prior-year-end balance sheet in a 10-Q has no matching row and is not used; the 10-K
  provides it.
* **Fiscal labels:** companyfacts `fy`/`fp` describe the *filing*, not each fact. The
  primary period (ending on the filing's `reportDate`) gets them directly, and comparatives
  are offset by whole years.
* **Tag equivalence:** each metric has an ordered list of us-gaap tags. For every period the
  **first tag with a value wins**, and the tag actually used is stored in `tags.<metric>`.
  Revenue lists the total line `Revenues` first, because contract-revenue tags can be
  subtotals that exclude leasing, interest or other revenue for some filers.
* **Null, never zero:** every row contains every metric. A line item that is not reported
  is stored as **NULL** (`None`), with `tags.<metric> = null`. A reported zero stays `0`.
  Derived values are only computed when all inputs exist. For example, JPMorgan (a bank) has
  no COGS, gross profit or operating income, so those are NULL. `reported_metric_count` says
  how many metrics have a value.

| Metric | Kind | Unit | Candidates, in order of preference (first with a value wins) |
|---|---|---|---|
| `revenue` | duration | USD | `Revenues` → `RevenueFromContractWithCustomerExcludingAssessedTax` → `RevenueFromContractWithCustomerIncludingAssessedTax` → `RevenuesNetOfInterestExpense` → `SalesRevenueNet` → `SalesRevenueGoodsNet` |
| `cost_of_revenue` | duration | USD | `CostOfGoodsAndServicesSold` → `CostOfRevenue` → `CostOfGoodsSold` → `CostOfServices` |
| `gross_profit` | duration | USD | `GrossProfit` |
| `operating_income` | duration | USD | `OperatingIncomeLoss` |
| `net_income` | duration | USD | `NetIncomeLoss` → `NetIncomeLossAvailableToCommonStockholdersBasic` → `ProfitLoss` |
| `eps_basic` | duration | USD/shares | `EarningsPerShareBasic` → `EarningsPerShareBasicAndDiluted` |
| `eps_diluted` | duration | USD/shares | `EarningsPerShareDiluted` → `EarningsPerShareBasicAndDiluted` |
| `net_interest_income` | duration | USD | `InterestIncomeExpenseNet` → `InterestIncomeExpenseAfterProvisionForLoanLoss` |
| `noninterest_income` | duration | USD | `NoninterestIncome` |
| `provision_for_credit_losses` | duration | USD | `ProvisionForLoanLeaseAndOtherLosses` → `ProvisionForLoanAndLeaseLosses` → `CreditLossExpenseReversal` |
| `operating_cash_flow` | duration | USD | `NetCashProvidedByUsedInOperatingActivities` → `NetCashProvidedByUsedInOperatingActivitiesContinuingOperations` |
| `capex` | duration | USD | `PaymentsToAcquirePropertyPlantAndEquipment` → `PaymentsToAcquireProductiveAssets` → `PaymentsToAcquireOtherPropertyPlantAndEquipment` |
| `shares_diluted_weighted` | duration | shares | `WeightedAverageNumberOfDilutedSharesOutstanding` |
| `shares_basic_weighted` | duration | shares | `WeightedAverageNumberOfSharesOutstandingBasic` |
| `total_assets` | instant | USD | `Assets` |
| `total_liabilities` | instant | USD | `Liabilities` |
| `total_equity` | instant | USD | `StockholdersEquity` → `StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest` |
| `cash` | instant | USD | `CashAndCashEquivalentsAtCarryingValue` → `CashAndDueFromBanks` → `CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents` → `Cash` |
| `short_term_debt` | instant | USD | `DebtCurrent` → sum of (`LongTermDebtCurrent` + `ShortTermBorrowings` \| `CommercialPaper`) |
| `long_term_debt` | instant | USD | `LongTermDebtNoncurrent` → `LongTermDebtAndCapitalLeaseObligations` → combined fallback (see below) |
| `total_deposits` | instant | USD | `Deposits` |
| `loans_net` | instant | USD | `LoansAndLeasesReceivableNetReportedAmount` → `FinancingReceivableExcludingAccruedInterestAfterAllowanceForCreditLoss` |
| `shares_outstanding` | instant | shares | `CommonStockSharesOutstanding` |

All tags are `us-gaap` unless noted. Fallbacks and derived values (the tag is recorded as
`derived:<formula>`):

| Metric | Rule |
|---|---|
| `gross_profit` | `revenue - cost_of_revenue` when `GrossProfit` is absent and both inputs exist |
| `total_liabilities` | `LiabilitiesAndStockholdersEquity - StockholdersEquity(incl. NCI)` when `Liabilities` is absent |
| `long_term_debt` | Filers without a noncurrent split (e.g. banks) report only a **combined** long-term debt that includes current maturities: `LongTermDebt` → `LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities` (JPMorgan). It is used as-is when `short_term_debt` holds no current maturities (e.g. it is `ShortTermBorrowings`). Otherwise the combined tag's **own** current portion is subtracted (`LongTermDebtCurrent` or `LongTermDebtAndCapitalLeaseObligationsCurrent`, respectively). Current maturities are never double counted. |
| `total_debt` | `short_term_debt + long_term_debt` (the parts that are reported). It is **null** when a combined long-term debt exists but cannot be split, because `short_term_debt` already includes current maturities and no matching current-portion fact exists (e.g. Tesla). A total built from the short-term part alone would be badly understated. |
| `free_cash_flow` | `operating_cash_flow - capex` |
| `shares_outstanding` | primary period only: cover-page `dei:EntityCommonStockSharesOutstanding` when `CommonStockSharesOutstanding` is absent (tag `dei:…@<as-of date>`) |

Known gaps (nulls that are correct for the source data):

* XBRL facts with dimensions (segments, share classes) are not in companyfacts. Visa
  reports EPS and share counts per share class, so those are NULL. Caterpillar tags its
  10-Q debt only per segment, so quarterly debt is NULL (its 10-Ks are complete).
* Company-specific extension tags are not in companyfacts (e.g. NVIDIA's FY2022/FY2023
  capex line).
* Some line items are not reported at all: operating income for JPMorgan, Eli Lilly and
  ExxonMobil, COGS / gross profit for JPMorgan, Visa and ExxonMobil, capex for JPMorgan, and
  diluted weighted shares for ExxonMobil. Pre-tax income is **not** substituted for
  operating income.
* 10-Qs report the cash-flow statement year-to-date. Operating cash flow and capex are
  therefore on the YTD rows; QUARTERLY rows only have them for Q1.
* Tesla tags its **noncurrent** debt with `LongTermDebt`, which by definition includes
  current maturities. Its `long_term_debt` and `total_debt` stay null rather than relying
  on a company-specific interpretation; `short_term_debt` (`DebtCurrent`) is filled.
* Q4 is not derived (FY − 9M YTD); phase 3 can compute it from the stored rows.

### Data model

**DynamoDB:** a single on-demand table, `financial-analyst-agent-data`, with keys `PK` / `SK`
(both strings):

| Item | PK | SK | Written by |
|---|---|---|---|
| Watchlist entry | `WATCHLIST` | `CIK#<cik10>` | Terraform (seed) / `add_company` / dashboard API |
| Scheduler cursor | `COMPANY#<cik10>` | `STATE` | scheduler |
| Filing index | `COMPANY#<cik10>` | `FILING#<filingDate>#<accession>` | scheduler (`QUEUED`), ingest (`INGESTED` / `NO_FINANCIAL_FACTS`, row counts, S3 prefix) |
| Normalized financials | `COMPANY#<cik10>` | `FIN#<ANNUAL\|QUARTERLY\|YTD>#<periodEnd>#<accession>` | ingest |
| API cache (month-to-date cost) | `SYSTEM` | `COST_MTD` | dashboard API |
| Earnings call transcript (metadata, status) | `COMPANY#<cik10>` | `TRANSCRIPT#<YYYYQn>` | scheduler (claim), ingest (fetch outcome, metadata) |
| Earnings call analysis | `COMPANY#<cik10>` | `TRANSCRIPT_ANALYSIS#<YYYYQn>` | agent |
| Alpha Vantage daily request counter | `SYSTEM` | `AV_BUDGET#<YYYY-MM-DD>` | ingest (30-day TTL) |
| Transcript planning / fetch status | `SYSTEM` | `TRANSCRIPTS#STATUS` | scheduler, ingest |
| Month-to-date AI spend (total + one marker per charged attempt) | `SPEND#AI#<YYYY-MM>` | `TOTAL` / `CHARGE#<run_id>#<attempt>` | agent, dashboard API (seed, model tests) |
| Daily anti-runaway counter | `GUARDRAIL#DAILY#<YYYY-MM-DD>` | `GLOBAL` | agent (7-day TTL) |

Financial rows are stored **as reported**: one row per (filing, period). A period that appears
in several filings (original + comparatives, restatements) has several rows. Readers
resolve them with "latest filing wins" (`store.latest_by_period`). Query
`begins_with(SK, "FIN#ANNUAL#")` in descending order to get the newest periods first.

**Why a single table:** every access pattern is either "the watchlist" or "everything about
one company" (cursor, filings in date order, periods in date order). All of these are a
`Query` on one partition key, with no scans and no GSIs. One table means one set of
capacity, PITR and alarms. IAM is still separated per partition with
`dynamodb:LeadingKeys`: only the scheduler can touch `WATCHLIST`; the ingest Lambda can only
write `COMPANY#*`; the CI plan role can only read `WATCHLIST` items. Several tables would only
add resources without simplifying IAM or queries.

**S3:** `financial-analyst-agent-data-<account-id>` uses SSE-S3, blocks all public access,
has `BucketOwnerEnforced` ownership, denies non-TLS / TLS < 1.2 requests and has versioning
enabled. Keys use Hive-style partitions (ready for Athena later):

```
raw/filings/cik=<cik10>/accession=<acc>/submission.json            # raw submissions entry
raw/filings/cik=<cik10>/accession=<acc>/companyfacts-filing.json   # facts with accn == acc
raw/filings/cik=<cik10>/accession=<acc>/primary/<primaryDocument>  # e.g. aapl-20240928.htm
raw/companyfacts/cik=<cik10>/<YYYY-MM-DD>.json.gz                  # full daily snapshot (cache)
normalized/cik=<cik10>/accession=<acc>/financials.json             # the normalized rows
raw/transcripts/cik=<cik10>/quarter=<YYYYQn>/transcript.json       # raw Alpha Vantage body (private)
```

Lifecycle rules: noncurrent versions expire after 30 days, expired delete markers and
incomplete multipart uploads (after 1 day) are cleaned up, `raw/filings/` moves to
STANDARD_IA after 30 days (S3 skips objects < 128 KB), and `raw/companyfacts/` snapshots
expire after 90 days. The expected total for 11 companies × 5 years is roughly 100–300 MB,
i.e. cents per month.

### Watchlist (seed)

Seeded by Terraform (`aws_dynamodb_table_item`, `var.watchlist` in
`infra/envs/dev/variables.tf`). The CIKs are **pinned** in code, so plans are reproducible and
reviewable. They were resolved from `https://www.sec.gov/files/company_tickers.json` with
`scripts/resolve_ciks.py` (re-run it to verify or to add tickers):

| Ticker | CIK | Company | Sector |
|---|---|---|---|
| AAPL | 0000320193 | Apple Inc. | Information Technology |
| MSFT | 0000789019 | Microsoft Corp | Information Technology |
| NVDA | 0001045810 | NVIDIA Corp | Information Technology |
| AMZN | 0001018724 | Amazon.com Inc | Consumer Discretionary |
| TSLA | 0001318605 | Tesla, Inc. | Automobiles |
| V | 0001403161 | Visa Inc. | Payments |
| JPM | 0000019617 | JPMorgan Chase & Co | Banks |
| LLY | 0000059478 | Eli Lilly & Co | Health Care |
| XOM | 0002115436 | ExxonMobil Holdings Corp | Energy |
| WMT | 0000104169 | Walmart Inc. | Consumer Staples |
| CAT | 0000018230 | Caterpillar Inc | Industrials |

**XOM caveat:** in July 2026 Exxon Mobil reorganized into a holding company (8-K12B).
`company_tickers.json` now maps XOM to the new holding company, CIK **0002115436**. So far it
has only two 10-Qs (Q2 and Q3 2026) and **no 10-K**. Its backfill is therefore 2 filings with
QUARTERLY/YTD rows, and "latest fiscal-year revenue" is **null** until the FY2026 10-K
(expected around February 2027). The 2021–2026 history lives under the predecessor
**Exxon Mobil Corp, CIK 0000034088**. To include it, add a separate watchlist entry with
that CIK (for example via the `watchlist` variable with a distinct key).

Companies added with `add_company` are not managed by Terraform. Terraform only owns the
seeded items, so it never reverts or deletes dashboard additions.

### Adding a company (future dashboard path)

`financial_analyst.ingest.scheduler.add_company(deps, ticker)` is the reusable code path. A
future API Lambda can call it directly, or call the scheduler Lambda with:

```json
{"action": "add_company", "ticker": "XYZ"}
```

1. It validates the ticker (`^[A-Z][A-Z0-9-]{0,9}$` after upper-casing; `.` → `-`, e.g.
   `BRK.B` → `BRK-B`) and resolves it to a CIK via `company_tickers.json`.
2. It creates the watchlist item with a conditional put (`attribute_not_exists`), so an
   existing item is **never modified**.
3. It immediately runs the per-company check, which on the first run backfills the window.

| Situation | Result `status` | Effect |
|---|---|---|
| New company | `added` | Item created; backfill window enqueued (`backfill.enqueued`) |
| Already in the watchlist (same CIK, also e.g. `GOOG` vs `GOOGL`) | `already_in_watchlist` | Item untouched; only filings that are not in the filing index yet are enqueued (normally 0) |
| Entry exists but `enabled = false` | `disabled` | Nothing changed or enqueued (default) |
| Entry exists but `enabled = false`, called with `reenable=True` (dashboard API) | `reenabled` | Entry enabled again; re-checked like an existing company |
| Invalid / unknown ticker | `error` (`ok: false`) | Nothing written; clear `error` message |

```bash
aws lambda invoke --profile dev --region us-east-1 \
  --function-name financial-analyst-agent-scheduler \
  --cli-binary-format raw-in-base64-out \
  --payload '{"action":"add_company","ticker":"KO"}' /dev/stdout
```

The scheduler role may `PutItem` on the `WATCHLIST` partition for this. A dashboard API
Lambda in phase 3+ gets the same narrow grant.

### Running and re-running

Every command pins the dev account (`--profile dev --region us-east-1` / `AWS_PROFILE=dev`).

| Goal | How |
|---|---|
| Run now (all companies) | `aws lambda invoke --profile dev --region us-east-1 --function-name financial-analyst-agent-scheduler --cli-binary-format raw-in-base64-out --payload '{"action":"run"}' /dev/stdout` |
| Re-run | Same command. It is idempotent and only enqueues filings that are not in the filing index |
| Re-ingest a company (e.g. after changing the tag table) | `aws lambda invoke --profile dev --region us-east-1 --function-name financial-analyst-agent-scheduler --cli-binary-format raw-in-base64-out --payload '{"action":"reingest_company","ticker":"AAPL"}' /dev/stdout` re-enqueues every 10-K/10-Q in the backfill window, even if already ingested (rows are overwritten in place) |
| Pause the daily run | `AWS_PROFILE=dev terraform -chdir=infra/envs/dev apply -var schedule_enabled=false` |
| Change the backfill window | `AWS_PROFILE=dev terraform -chdir=infra/envs/dev apply -var backfill_years=N` (applies to companies without a cursor and to `reingest_company`) |
| Inspect results | `AWS_PROFILE=dev .venv/bin/python scripts/inspect_ingestion.py` (or `--json`) |

`scripts/inspect_ingestion.py` is read-only. It refuses to run outside the dev account
(read from `EXPECTED_AWS_ACCOUNT_ID` or `account_id` in `infra/envs/dev/terraform.tfvars`).
Per company it prints the latest fiscal year's revenue and net income ("latest filing
wins"; `null` = not reported), ANNUAL/QUARTERLY/YTD row counts, filing statuses and S3
object counts, plus queue and DLQ depth. The equivalent AWS CLI queries:

```bash
# Latest annual rows of Apple (newest period first)
aws dynamodb query --profile dev --region us-east-1 --table-name financial-analyst-agent-data \
  --key-condition-expression "PK = :pk AND begins_with(SK, :sk)" \
  --expression-attribute-values '{":pk":{"S":"COMPANY#0000320193"},":sk":{"S":"FIN#ANNUAL#"}}' \
  --no-scan-index-forward --max-items 3 \
  --projection-expression "period_end, fiscal_year, revenue, net_income, accession, filed"

# Count of QUARTERLY rows for JPMorgan
aws dynamodb query --profile dev --region us-east-1 --table-name financial-analyst-agent-data \
  --key-condition-expression "PK = :pk AND begins_with(SK, :sk)" \
  --expression-attribute-values '{":pk":{"S":"COMPANY#0000019617"},":sk":{"S":"FIN#QUARTERLY#"}}' \
  --select COUNT

# Filing index (status per filing) of Tesla
aws dynamodb query --profile dev --region us-east-1 --table-name financial-analyst-agent-data \
  --key-condition-expression "PK = :pk AND begins_with(SK, :sk)" \
  --expression-attribute-values '{":pk":{"S":"COMPANY#0001318605"},":sk":{"S":"FILING#"}}' \
  --projection-expression "accession, form, filing_date, #s, row_count" \
  --expression-attribute-names '{"#s":"status"}'

# S3 objects
aws s3 ls --profile dev --region us-east-1 s3://financial-analyst-agent-data-<account-id>/raw/filings/ --recursive --summarize | tail -2
```

### DLQ handling

* The alarm `financial-analyst-agent-filings-dlq-not-empty` (DLQ
  `ApproximateNumberOfMessagesVisible` > 0, 5-minute maximum) notifies the SNS topic
  `financial-analyst-agent-alerts`. The topic e-mails the subscribed address, which **must
  confirm the subscription** first. The alarms `financial-analyst-agent-scheduler-errors`
  and `financial-analyst-agent-ingest-errors` cover failed invocations. Note that SQS stops
  publishing metrics for queues that have been inactive for 6 hours, which is why missing
  data is "not breaching". The first message arriving in the DLQ reactivates the metric.
* **Inspect:** `aws sqs receive-message --profile dev --region us-east-1 --queue-url <filings_dlq_url> --max-number-of-messages 10 --visibility-timeout 0`
  and the ingest logs (`/aws/lambda/financial-analyst-agent-ingest`, JSON, 14 days; search
  for `message failed` and the `message_id`).
* **Fix, then redrive** to the main queue (allowed by the DLQ's redrive-allow policy):
  `aws sqs start-message-move-task --profile dev --region us-east-1 --source-arn <dlq_arn> --destination-arn <queue_arn>`.
  A malformed message will fail again; delete it instead
  (`aws sqs delete-message --profile dev --region us-east-1 --queue-url <filings_dlq_url> --receipt-handle <handle>`).
* An XBRL filing whose facts are not in companyfacts yet also ends up in the DLQ. Redrive it
  a few hours later.

### IAM (least privilege)

All three roles carry the permissions boundary `financial-analyst-agent-workload-boundary`.
They only have inline policies, with no managed policies.

| Role | Can do |
|---|---|
| `financial-analyst-agent-scheduler-lambda` | Logs to its own log group. `Query`/`GetItem`/`PutItem` on the `WATCHLIST` partition. `GetItem`/`PutItem`/`DeleteItem` on `COMPANY#*`. `sqs:SendMessage` on the filings queue. |
| `financial-analyst-agent-ingest-lambda` | Logs to its own log group. Receive/delete/change visibility/get attributes on the filings queue. `PutItem`/`UpdateItem`/`BatchWriteItem` on `COMPANY#*`. `s3:PutObject` on `raw/*` and `normalized/*`. `s3:GetObject` on `raw/companyfacts/*`. `s3:ListBucket` on the data bucket (so a missing snapshot returns 404 instead of 403). |
| `financial-analyst-agent-daily-ingest-invoke` | `lambda:InvokeFunction` on the scheduler function only; trusted only by `scheduler.amazonaws.com` from this account and the `financial-analyst-agent-schedules` schedule group |

The existing boundary already allowed everything these roles need (all project-prefixed
SQS, DynamoDB, S3, Logs, Lambda), so it was not changed. The deploy role already
manages every Phase 2 resource type under the project prefix (S3, DynamoDB, SQS, SNS,
Lambda + event source mappings, Logs, CloudWatch alarms, Scheduler, `iam:PassRole` to
`lambda` / `scheduler`), so its policies were not changed either.

**Single CI change:** the read-only plan role (`ci-read` policy) gets `dynamodb:GetItem` on
project tables, limited to the `WATCHLIST` partition (`dynamodb:LeadingKeys`). Without it,
`terraform plan` on PRs cannot refresh the seeded `aws_dynamodb_table_item` resources.
Watchlist items only contain public tickers and CIKs; financial rows, the filing index and
the scheduler state stay unreadable. CI cannot modify its own policies, so an administrator
applies this change locally.

### Packaging

The Lambda zip is built by Terraform at **plan time** (`data "archive_file"` in
`infra/envs/dev/ingestion.tf`). It contains `src/financial_analyst/**/*.py` (about 25 KB, no
`__pycache__`, no tests; boto3 comes from the runtime) plus the **vendored OpenTelemetry
packages** of `requirements-lambda.txt` (about 1.75 MB unzipped, about 0.5 MB zipped, pure
Python), which `scripts/build_lambda_deps.py` installs into the git-ignored
`infra/envs/dev/.build/lambda-deps/` **before** `plan` / `apply` (CI and CD run it; a
precondition fails the plan when the directory is missing or older than the requirements
file). See [Observability](#observability-opentelemetry-tracing-and-the-cloudwatch-dashboard).
The build is reproducible: a fixed file mode (`0644`), zeroed timestamps, sorted inputs and
vendored files without install-time metadata give the same SHA-256 on every machine. Both functions share the package (`python3.13`, `arm64`). The handlers are
`financial_analyst.ingest.scheduler.handler` and `financial_analyst.ingest.worker.handler`.
The output goes to `infra/envs/dev/.build/`, which is git-ignored.

## Dashboard v1: API (`infra/modules/api`, `src/financial_analyst/api`)

An HTTP API (API Gateway v2, payload format 2.0) in front of one Lambda
(`financial-analyst-agent-api`, `python3.12`, `arm64`, 512 MB, 29 s) that reuses the
ingestion zip. Reads are public, because the data is public SEC filings. Watchlist changes
need a Cognito JWT. The user pool only allows admin-created users (no self sign-up) and
uses e-mail usernames and a 12+ character password policy. Users can opt in to TOTP MFA.

| Route | Auth | Returns |
|---|---|---|
| `GET /health` | public | `{"status": "ok", "service": "financial-analyst-agent-api", "version": "0.1.0", "release": "1"}`; HTTP 500 `{"status": "error", "reason": "forced_failure", ...}` when `FORCE_HEALTH_FAIL=true` (Terraform `api_force_health_fail`, rollback demo only) |
| `GET /companies` | public | Enabled watchlist sorted by ticker: status (`ready` / `ingesting` / `empty`), `latest_fy` headline metrics, 5-point sparkline, summary counts and sectors |
| `GET /companies/{ticker}` | public | Company + state, deduplicated `annual` / `quarterly` series with ratios and YoY, filings with SEC links, `ai_analysis` (latest completed analysis, or `null`) |
| `GET /search/tickers?q=` | public | Up to 15 matches from SEC `company_tickers.json`: exact ticker, then ticker prefix, then name substring (from 2 characters) |
| `GET /status` | public | Watchlist counts, filings, last check, queue / DLQ depth, project alarms, month-to-date cost, `transcripts` (requests used today / cap, rate-limited flag, last plan / fetch, counts per status, analyzed calls, transcripts queue / DLQ depth) |
| `GET /status/slo` | public | The 3 SLOs: target, SLI, error budget remaining / consumed, burn rates (5m, 30m, 1h, 6h), state (`ok` / `burning` / `exhausted` / `no_data`), alarms, plus region-only dashboard and X-Ray links. One `GetMetricData` call, cached 5 min in DynamoDB (see [SLOs](#slos-error-budgets-and-burn-rate-alarms)) |
| `GET /deployments` | public | Up to 15 most recent CodeDeploy deployments of the `api` / `ingest` / `scheduler` / `agent` groups, newest first: `id`, `service`, `status`, `version`, `previous_version`, `started_at`, `ended_at`, `rolled_back`, `rollback_reason` (redacted), `is_rollback`, plus `available`. Cached 30 s in memory; no ARNs, account ids or URLs |
| `POST /companies` `{"ticker", "sector"?}` | JWT | `202`: resolves the ticker, calls `add_company` (re-enables a disabled entry) and returns the number of filings enqueued |
| `DELETE /companies/{ticker}` | JWT | Deletes the watchlist entry; Terraform-seeded entries are only disabled. Company data is kept, so re-adding enqueues nothing new |
| `GET /companies/{ticker}/analyses` | public | `{"ticker", "latest", "analyses"}`: up to 10 completed AI analyses, newest filing first (memo, red flags with evidence and SEC links, `model_id`, `effort`, tokens, `estimated_cost_usd`, `generated_at`). Explicit field allow-list: no S3 keys or ARNs |
| `GET /agent/runs` | public | `{"runs": [...]}`: the 20 most recent agent runs (`SUCCEEDED` / `FAILED` / `SKIPPED`): `run_id`, `kind` (`filing` / `transcript`), `ticker`, `form`, `quarter`, `accession`, `status`, `model_id`, `effort`, tokens, `estimated_cost_usd`, `started_at`, `completed_at`, redacted `error`, guardrail `reason` and `detail` |
| `GET /companies/{ticker}/transcripts` | public | `{"ticker", "transcripts", "latest_analyzed_quarter", "stored_count"}`: every planned / stored earnings call, newest fiscal quarter first: `quarter`, `label`, `status` (`QUEUED` / `STORED` / `PENDING` / `NOT_AVAILABLE` / `ERROR` / `UNAVAILABLE`), linked filing, turn / word counts, source sentiment averages, top speakers, `analysis` summary or `null`. Never the transcript or an S3 key |
| `GET /companies/{ticker}/guidance` | public | `{"ticker", "latest", "history"}`: structured guidance per analyzed quarter, newest first (up to 12): `quarter`, `label`, `formal_guidance_given` (`null` for older analyses), `notice` ("No formal guidance given"), `summary`, `direction`, `items` (`metric`, `metric_as_stated`, `period_type`, `period_label`, `period_key`, `value_text` as stated, `qualifier`, `kind`, `direction_vs_prior`, `direction_source`, `prior_value_text`, `speaker`, `speaker_title`, `verified`) and `qualitative_outlook`. Only `latest` carries short quotes (≤ 40 words); explicit allow-list, never transcript text or S3 keys |
| `GET /companies/{ticker}/transcripts/{quarter}` | public | One call: metadata + the AI review (structured guidance first, then tone, themes, Q&A concerns, changes vs prior call, consistency with the reported figures, number checks, model, tokens, cost) + **at most 3 quotes of at most 40 words** (enforced server-side) |
| `POST /companies/{ticker}/analyze` `{"accession"?, "force"?, "effort"?, "override_budget"?}` | JWT (`override_budget`: `admin` group, 403 otherwise) | `202`: starts the analyst state machine and returns `{"execution_name", "status": "RUNNING", "ticker", "accession", "effort", "force", "override_budget"}`. Never the execution ARN (it contains the account id). Guardrails run inside the workflow; `override_budget` lets this one run pass the [monthly AI hard stop](#monthly-ai-spend-guard) |
| `GET /admin/ai/config` | JWT + `admin` group | Active runtime config + `source`, built-in default, model catalog, bounds / limits, versions, audit log, month-to-date AI spend (ledger, thresholds, state, alerts sent, analyses today), recent runs with traces, graph JSON |
| `PUT /admin/ai/config` `{"config", "expected_version"?, "note"?}` | JWT + `admin` group | Validates and saves a new version (snapshot + `CURRENT` + audit entry in one transaction); 400 with `details` on invalid fields, 409 on a concurrent save |
| `POST /admin/ai/config/rollback` `{"version"}` | JWT + `admin` group | Restores version N as a new version |
| `POST /admin/ai/test-model` `{"model_id", "effort"?}` | JWT + `admin` group | 16-token Converse call: `status` = `accessible` (+ `latency_ms`, tokens, cost) / `access_not_enabled` / `not_available_for_account` / `error` |
| `POST /admin/ai/dry-run` `{"ticker", "config"?}` | JWT + `admin` group | `202 {"dry_run_id", "status": "RUNNING", "ticker"}`: async invoke of `agent:live` with the draft config |
| `GET /admin/ai/dry-run/{dry_run_id}` | JWT + `admin` group | Dry-run status, result preview (memo, red flags), trace, tokens, cost |
| `GET /admin/ai/runs/{run_id}` | JWT + `admin` group | One run of the 90-day log with its per-node trace |
| `POST /admin/ai/transcripts/analyze` `{"ticker", "quarter", "force"?, "override_budget"?}` | JWT + `admin` group | `202`: starts the analyst state machine with `kind = transcript` on a **stored** call (404 otherwise); same `override_budget` contract as filings |

**Views.** As-reported rows are deduplicated per (period type, period end). The order of
preference is the filing's own primary period, then the latest filing date, then the
latest accession. Ratios and YoY growth are `null` when an input is missing or a
denominator is zero; a missing value is never treated as 0. YoY compares with the period
ending about one year earlier (340–390 days), so quarters are compared with the same
quarter of the prior year. `gross_margin` uses `gross_profit`, or `revenue −
cost_of_revenue` when both are reported. It is `null` for banks (`is_bank`: sector
`Banks`, or net interest income / deposits reported without a cost of revenue). The
headline series falls back to QUARTERLY when there is no ANNUAL row yet (XOM, see above).

**Caches.** `company_tickers.json` is kept in process memory and in
`s3://<data-bucket>/cache/sec/company_tickers.json` for 24 h. A stale copy is served if the
SEC is down. The month-to-date cost (Cost Explorer `UnblendedCost`, account-wide; every
request is billed at $0.01) is cached for 24 h in `SYSTEM` / `COST_MTD`. `/status` never
fails because of Cost Explorer, CloudWatch or SQS errors.

**IAM.** `financial-analyst-agent-api-lambda` (boundary-capped, inline policy only) can:
`GetItem`/`Query` the table; write `WATCHLIST` (`PutItem`/`UpdateItem`/`DeleteItem`),
`COMPANY#*` (`PutItem`/`DeleteItem`: state and filing claims for the backfill) and `SYSTEM`
(`PutItem`); `sqs:SendMessage` on the filings queue; `GetQueueAttributes` on the queue and
the DLQ; `s3:GetObject`/`PutObject` on `cache/sec/*`; `cloudwatch:DescribeAlarms`; and
`ce:GetCostAndUsage`. The last two cannot be name-scoped, so they apply to `*`. For
`GET /deployments` it can `codedeploy:ListDeployments` / `BatchGetDeployments` on
`deploymentgroup:financial-analyst-agent-lambdas/*` only (both actions support only the
deployment-group resource type). For this, the
boundary gains `cloudwatch:DescribeAlarms` and `ce:GetCostAndUsage` (read-only), and
`project_resources` gains `cognito-idp:*` on `userpool/*`. User pools have generated ids, so
this is account- and region-wide, in both the deploy role and the boundary. The deploy role
also gets `cognito-idp:CreateUserPool` on `*`, which has no resource-level scoping, and
`ci-read` gets Cognito `Describe*`/`List*` metadata reads. CI cannot change its own policies,
so an administrator must apply the `github-oidc-roles` change locally first.

**Terraform-seeded companies.** Removing a seeded company sets `enabled = false` on its
`aws_dynamodb_table_item`. The next `terraform plan` shows that as drift, and an apply
re-enables it. To drop a seeded company permanently, remove it from `var.watchlist`. The API
never changes the `name` / `sector` of seeded items.

**SEC rate.** The API process is limited to `SEC_MAX_RPS = 1`. It only calls the SEC on a
ticker-list cache miss and for `POST /companies`, which are rare and need a JWT. Even so, its
worst case comes on top of the ingestion budget (5 req/s), and the sum stays under the
SEC's limit of 10.

**First user** (admin, dev account only):

```bash
POOL_ID=$(AWS_PROFILE=dev terraform -chdir=infra/envs/dev output -raw cognito_user_pool_id)
aws cognito-idp admin-create-user --profile dev --region us-east-1 \
  --user-pool-id "$POOL_ID" --username "<your-email>" \
  --user-attributes Name=email,Value="<your-email>" Name=email_verified,Value=true
# Admin panel (/admin): add the user to the Terraform-managed "admin" group. The next
# silent token refresh (within the hour) or a new sign-in adds it to cognito:groups.
aws cognito-idp admin-add-user-to-group --profile dev --region us-east-1 \
  --user-pool-id "$POOL_ID" --username "<your-email>" --group-name admin
```

**Sessions (persistent sign-in).** Sign in once per browser and stay signed in. The app
client issues 60-minute ID / access tokens and a refresh token valid for 3650 days (the
Cognito maximum; no rotation, token revocation on). The dashboard keeps the session in
`localStorage` and renews the tokens silently: shortly before they expire, when the tab
becomes visible, regains focus or comes back online, and after a 401 from the API (the
request is then retried once). The session is only dropped on sign-out or when Cognito
definitively rejects the refresh token (revoked, expired, user disabled / deleted /
password reset); offline, throttling or 5xx errors keep it and retry later. *Sign out*
revokes this browser's refresh token; *Sign out everywhere* in `/admin` calls Cognito
`GlobalSignOut` and revokes every device (ID tokens already issued stay valid at the API
for at most 60 minutes). The session stays on that browser until you sign out, so don't
sign in on a shared computer. Existing users (older 30-day, tab-only sessions) need to sign
in once more to get a 10-year refresh token.

## Phase 4: AI Analyst Agent

The agent turns the ingested data of one filing into a short, cited analyst memo. It
runs **automatically** for every new 10-K / 10-Q, or **on demand** when a signed-in admin
clicks *Analyze now* on a company page. Code: `src/financial_analyst/agent`; infrastructure:
`infra/modules/agent` (wired in `infra/envs/dev/agent.tf`).

### Agent architecture

```mermaid
flowchart LR
    subgraph SFN["Step Functions STANDARD: financial-analyst-agent-analyst (X-Ray on)"]
        direction TB
        CG["CheckGuardrails"] --> CH{"ShouldRun"}
        CH -- "skip" --> SK(["Skipped"])
        CH -- "run" --> RA["RunAnalysis<br/>retry transient x2, backoff 2.0"]
        RA --> SR["SendReport"]
        SR --> OK(["Completed"])
        SR -. "catch" .-> EW(["CompletedWithEmailWarning"])
        CG -. "catch" .-> RF["RecordFailure"]
        RA -. "catch" .-> RF
        RF --> AF(["AnalysisFailed"])
    end

    ING["Lambda: ingest<br/>new 10-K / 10-Q stored"] -- "PutEvents FilingIngested" --> BUS["EventBridge custom bus<br/>financial-analyst-agent-events"]
    BUS -- "rule: source ingest,<br/>detail.form 10-K / 10-Q" --> SFN
    WEB["Dashboard<br/>Analyze now (admin)"] -- "POST /companies/:ticker/analyze<br/>Cognito JWT" --> API["HTTP API + Lambda: api"]
    API -- "states:StartExecution" --> SFN
    ADM["Dashboard /admin<br/>(Cognito admin group)"] -- "/admin/ai/*" --> API
    API -- "dry run: async invoke agent:live" --> AG

    SFN -- "invoke agent:live" --> AG["Lambda: agent<br/>container image on ECR<br/>arm64, 1024 MB, 300 s"]
    AG -- "Converse + tools" --> BR["Amazon Bedrock<br/>us.amazon.nova-micro-v1:0 (default)<br/>or an allowlisted model"]
    AG -- "GetItem CONFIG#AI / CURRENT<br/>(runtime config, per run)" --> DDB
    AG <-->|"rows, filing index,<br/>analyses, run log, counters"| DDB[("DynamoDB")]
    AG <-->|"filing HTML in,<br/>analysis JSON out"| S3[("S3")]
    AG -- "opt-in" --> SES["SES e-mail report"]
    AG -- "traces / EMF metrics" --> OBS["X-Ray + CloudWatch<br/>alarm agent-errors"]
```

### LangGraph state graph

The topology lives in `agent/graph_spec.py`; `graph.py` builds the compiled graph from it
and a unit test asserts that both match node for node and edge for edge (and that the
Mermaid source equals LangGraph's `draw_mermaid()`). Dashed edges are conditional routes.

```mermaid
flowchart TD
    START(("Start")) --> LC["load_context<br/>company, filing, rows"]
    LC --> CM["compute_metrics<br/>(pure Python)"]
    CM -. "read_text" .-> FT["read_filing_text (optional)<br/>MD&A + Risk Factors"]
    CM -. "skip_text" .-> LLM
    FT --> LLM["llm_analysis<br/>Bedrock tool loop"]
    LLM -- "tool calls (max_tool_iterations)" --> TOOLS["get_metrics<br/>get_period_comparison<br/>get_filing_section"]
    TOOLS -- "exact numbers / text" --> LLM
    LLM -- "draft" --> SO["structured_output<br/>AnalysisOutput (Pydantic)"]
    SO -. "check" .-> RC["red_flag_check (optional)<br/>evidence grounding + skeptic review"]
    SO -. "save" .-> PS
    RC -. "save" .-> PS["persist<br/>S3 + DynamoDB + EMF"]
    SO -. "dry_run" .-> DONE
    RC -. "dry_run" .-> DONE
    PS --> DONE(("End"))
```

`red_flag_check` runs **after** `structured_output` because it reconciles the model's
structured red flags with the deterministic pre-screen (and downgrades the confidence when
the narrative cites a number that cannot be matched). The two optional nodes can be turned
off at runtime from the admin panel (the conditional edges route around them); dry runs end
before `persist`, so nothing is stored.

### Why Step Functions **Standard** (not Express)

| | Standard | Express |
|---|---|---|
| Pricing | $0.025 per 1,000 state transitions, **4,000 transitions free every month, forever** | $1.00 per million requests **plus** duration (GB-seconds), no free tier |
| This project | ~5 transitions per run × 20–100 runs/month = 100–500 transitions = **$0.00** | a few cents, but never zero (and every run waits minutes on Bedrock: billed duration) |
| History | Full visual execution history (90 days) in the console | CloudWatch Logs only |
| Semantics | Exactly-once, up to 1 year | At-least-once, max 5 minutes (too close to the 300 s agent Lambda) |

Every task invokes the **`live` alias** of the agent, so the workflow always runs the
version CodeDeploy approved. Retries: Lambda service errors (all tasks) and, for
`RunAnalysis`, `TransientAgentError` (Bedrock throttling / timeouts, raised by the handler)
with 2 retries, 10 s interval and backoff 2.0. Deterministic failures are **not** retried
(they would spend the same tokens again); they go to `RecordFailure`, which writes the
`FAILED` run item once (conditional put) and ends in `AnalysisFailed`. A failed e-mail
(unverified identity, SES sandbox) ends in `CompletedWithEmailWarning`: the analysis is
already stored, so it **never fails the run**. Logs: `/aws/vendedlogs/states/...` at level
`ERROR` without execution data (14 days). X-Ray tracing is on for the state machine and the
Lambda (100,000 traces/month free).

### Model choice: Amazon Nova Micro by default, upgrades from `/admin`

* **Default `us.amazon.nova-micro-v1:0`** (Amazon Nova Micro through the regional `us.`
  cross-region inference profile; `BEDROCK_MODEL_ID`, Terraform `agent_bedrock_model_id`).
  It is the **cost-first** choice: **$0.035 / 1M input, $0.14 / 1M output**, i.e. about
  **$0.0005–0.001 per analysis** (a typical run is ~15K input + ~2K output tokens; 100
  analyses a month cost about $0.08). Amazon models need **no manual access form**, so a
  fresh account works out of the box. The analysis stays grounded because the model never
  does arithmetic: every number comes from the deterministic tools and is re-checked.
* **Instant upgrade path through the admin panel.** The default model (and a per-node
  override) can be switched at runtime to any of the six **allowlisted** models below,
  without a deploy. **Claude models require the one-time Anthropic use-case form** in the
  Bedrock console of the account; *Test model* in `/admin` shows whether a model is
  accessible before you save it.

| Model (inference profile) | $ / 1M in | $ / 1M out | ≈ per analysis | Effort | Access |
|---|---|---|---|---|---|
| Amazon Nova Micro `us.amazon.nova-micro-v1:0` (**default**) | 0.035 | 0.14 | $0.0008 | – | out of the box |
| Amazon Nova Lite `us.amazon.nova-lite-v1:0` | 0.06 | 0.24 | $0.0014 | – | out of the box |
| Amazon Nova Pro `us.amazon.nova-pro-v1:0` | 0.80 | 3.20 | $0.018 | – | out of the box |
| Claude Haiku 4.5 `us.anthropic.claude-haiku-4-5-20251001-v1:0` | 1.00 | 5.00 | $0.025 | – | use-case form |
| Claude Haiku 5.5 `us.anthropic.claude-haiku-5-5` | 0.11 | 0.55 | $0.0028 | low / medium / high | use-case form |
| Claude Sonnet 5.5 `us.anthropic.claude-sonnet-5-5` | 3.30 | 16.50 | $0.083 | low / medium / high | use-case form |

Prices are Bedrock on-demand (`agent/catalog.py` is the single source of truth for ids,
prices and capabilities; Claude Opus is excluded for budget). Nova Pro, Haiku 4.5 and
Sonnet 5.5 show a **budget warning** in the admin panel; the monthly AI hard stop and the
per-run token cap stay enforced whatever the model. Some accounts get `AccessDeniedException` "not available for this
account" (`agreementAvailability: NOT_AVAILABLE`) for the Claude 5.x models: that is an
account-level Bedrock restriction, reported by *Test model* as **Not available for this
account** (distinct from a missing use-case form), and the panel blocks saving a config
that uses such a model.
* **Scoped IAM, no wildcards.** The agent role (`bedrock:InvokeModel`,
  `InvokeModelWithResponseStream`) and the API role (`bedrock:InvokeModel`, for *Test
  model*) allow exactly the six inference-profile ARNs and their six foundation-model ARNs
  (`tests/test_admin_infra.py` checks the Terraform lists against `catalog.MODEL_IDS`).
  `ALLOWED_MODEL_IDS` can only narrow the allowlist, never extend it.
* **Adaptive thinking + configurable effort (Claude 5.x only).** For Haiku 5.5 / Sonnet 5.5
  the agent sends `additional_model_request_fields = {"thinking": {"type": "adaptive"},
  "output_config": {"effort": <effort>}}` and **no `temperature`** (Bedrock rejects it with
  thinking). The effort (`ANALYST_EFFORT`, Terraform `analyst_effort`, or the runtime
  config) is `low` (default), `medium` or `high`. Nova and Haiku 4.5 keep `temperature =
  0.1` and no thinking; the admin panel hides the effort selector for them.
* **Per-run overrides** for testing and comparisons: the Step Functions / handler input
  (and `POST /analyze` for `effort`) accepts `effort` and an allowlisted `model_id`;
  unknown values are rejected before a safety-limit slot is taken.
* **Structured output with thinking.** With thinking on, Bedrock allows only
  `tool_choice = auto`, so `structured_output` accepts the returned tool call, or JSON text,
  and falls back to one plain JSON request.
* Every record (S3, DynamoDB, API, run log) carries `model_id`, `effort`, `input_tokens`,
  `output_tokens`, `estimated_cost_usd`, `config_version` and `generated_at`; the run log
  also keeps a per-node `trace` (status, duration, tokens, cost, tool calls).

### Admin panel (`/admin`)

A dashboard page for members of the Cognito **`admin`** group (the *Admin* link only shows
for them; every `/admin/ai/*` route checks the JWT authorizer **and** `cognito:groups`, 403
otherwise). Code: `web/components/AdminPanel.tsx`, `web/components/LangGraphViewer.tsx`,
`src/financial_analyst/api/admin.py`.

* **Model & budget.** The six allowlisted models with price per 1M tokens and estimated
  cost per analysis; the effort selector (Claude 5.x only); a budget warning for the
  pricier models; the **month-to-date AI spend** (ledger: every run attempt, retries,
  dry runs and model tests) against the **warning** and **hard stop** thresholds, with a
  banner once either is reached, the analyses of the day vs. the safety limit and the
  measured cost of recent runs. **Cost controls** edit the warning, the hard stop and the
  daily safety limit (validated: positive, cents, warning below the hard stop) as part of
  the versioned config. *Test model* sends a 16-token Converse call and shows `Accessible · N ms`, `Access
  not enabled — Bedrock use-case form required` or `Not available for this account`.
* **LangGraph explorer & config editor.** The graph JSON (`GET /admin/ai/config`) rendered
  as a clickable SVG: nodes, plain and conditional edges and the tool loop. A **run trace**
  selector paints the executed path of a recent run (executed / skipped / error) with
  per-node duration, tokens, cost and tool calls. The **node inspector** toggles the
  optional nodes (`read_filing_text`, `red_flag_check`), edits the system prompt of each
  LLM node (character counter, reset to default) and sets a per-node model / effort
  override; the global caps (`max_tool_iterations`, `max_output_tokens`,
  `max_total_tokens`) have hard server-side bounds.
* **Diff, save and dry run.** A field-level diff of the draft against the active version,
  a change note and *Save new version* (optimistic concurrency: `expected_version`, 409 on
  a concurrent save). *Dry run on company* sends the **draft** to the agent asynchronously
  (`POST /admin/ai/dry-run`, 202; the panel polls `GET /admin/ai/dry-run/{id}`), then shows
  the summary, red flags, tokens and cost and highlights the dry-run trace on the graph.
  Dry runs persist nothing (no analysis, no e-mail), but they spend real tokens (charged to
  the month), take a slot of the daily safety limit and, being admin actions, are not
  stopped by the monthly hard stop (the panel warns when it is reached).
* **Versions & audit log.** Every save is an immutable version (`CONFIG#AI` /
  `VERSION#000001`, ...) written in **one** `TransactWriteItems` with the new `CURRENT` and
  an audit entry (`AUDIT#AI_CONFIG`: who, when, version, action, old → new per field).
  **One-click rollback** restores version N as a new version V+1, so history stays
  append-only.

### Runtime config vs GitOps (deliberate split)

| Live-editable in `/admin` (DynamoDB, versioned) | Only through Git → CI → CodeDeploy canary |
|---|---|
| Default model + effort (allowlisted only), per-node model / effort overrides | Graph topology: nodes, edges, routing functions (`graph_spec.py`) |
| System prompts of the three LLM nodes (≤ 4,000 characters each) | Tool implementations, schemas, grounding checks |
| On / off for the two optional nodes | The model allowlist itself and its IAM scope (`catalog.py` + Terraform) |
| Caps within hard bounds (1–6 tool rounds, 512–6,144 output tokens, 8,000–60,000 total) | Guardrail logic (dedupe, budget gate), IAM, infrastructure |
| Monthly AI warning / hard stop (USD, $0.01–1,000) and the daily safety limit (1–1,000) | The $10 AWS Budget, the Alpha Vantage request cap |

Prompts and knobs change often and are cheap to roll back, so they get a versioned,
audited, diffable runtime store with dry runs. Code and topology changes keep the full
review path: pull request, CI (ruff, pytest, Trivy, `terraform plan`), and the CodeDeploy
pre-traffic healthcheck. The browser never edits code, and no GitHub write token exists
anywhere in the stack. The agent reads `CONFIG#AI / CURRENT` once per run (a missing or
invalid item falls back to the built-in version 0 = the Terraform defaults), and each run
records the `config_version` it used.

### Deterministic metrics: no LLM arithmetic

`metrics.py` computes every number from the DynamoDB `FIN#...` rows: margins, ROE / ROA
(average balances), YoY growth and 3-year CAGR, FCF, FCF margin and conversion, capex /
revenue, net debt, D/E, diluted share change, and for banks (sector or bank line items)
NIM, efficiency-ratio and provision proxies. A rule-based pre-screen (profit with negative
FCF, revenue down > 5%, dilution > 3%, margin compression > 300 bps, rising leverage,
credit provisions, ...) produces red flags that are kept as facts. The model may only
**cite** numbers returned by the tools; `red_flags.py` checks every number in its output
against them (rounding tolerated). Model red flags with an invented number are dropped and
ungrounded narrative numbers downgrade the confidence to `low`. Each red flag carries the
SEC EDGAR URL of the filing. `filing_text.py` extracts MD&A (10-K Item 7 / 10-Q Item 2) and
Risk Factors (Item 1A) from the stored primary HTML, skipping the table of contents.

### Guardrails (cost and safety)

| Guardrail | Where | Default |
|---|---|---|
| De-duplication: an analysis of the same `(company, accession)` is skipped unless `force` | `guardrails.py` | on |
| **Monthly AI hard stop**: automatic analyses are skipped (`SKIPPED`, reason `monthly_ai_budget_reached`) once the month-to-date AI spend reaches it; only an admin `override_budget` passes | `ai_spend.py` ledger `SPEND#AI#<YYYY-MM>` (runtime config) | $5.00 / UTC month |
| **Monthly AI warning**: `/admin` and `/status` show it, one SNS alert per month | runtime config + alerts topic | $3.00 / UTC month |
| **Anti-runaway safety limit**: analyses per UTC day, all kinds; one conditional `UpdateItem` (concurrent runs cannot exceed it; a skip consumes nothing); nothing overrides it | DynamoDB `GUARDRAIL#DAILY#<day>` / `GLOBAL` (7-day TTL), runtime config | 200 / day |
| Token cap per call / per run (input + output, counted from every response) | `runtime_config.py` (editable within hard bounds) | 2,048 / 40,000 |
| Tool-iteration cap (then "tool budget exhausted") | `graph.py` (editable, 1–6) | 4 rounds |
| Automatic trigger only for **new** (first-time `INGESTED`), **recent** (filed ≤ 30 days ago) 10-K / 10-Q: backfills and re-ingests never start analyses | `ingest/worker.py` | `event_max_filing_age_days = 30` |
| Automatic earnings call review only for a **new** transcript of a company's **latest** stored quarter (backfilled older calls are analyzed on demand) | `ingest/transcript_worker.py` | on |
| Only the six allowlisted models are invocable | `catalog.py` validation + IAM `bedrock:InvokeModel*` on exactly 6 inference profiles + 6 foundation models | default `us.amazon.nova-micro-v1:0` |
| On-demand trigger; the budget override is admin-only | API Gateway JWT authorizer + handler check (`cognito:groups` for `override_budget`) | Cognito users / admin group |
| Admin panel writes (config, rollback, dry runs) | JWT authorizer + `cognito:groups` contains `admin` (403 otherwise), strict server-side validation | Cognito `admin` group |

The retired caps (20 analyses per day, 3 per company per day) are gone: what matters is the
total monthly spend. Older run records keep their `global_daily_limit` /
`company_daily_limit` reasons (labelled as retired caps in the dashboard).

### Monthly AI spend guard

Goal: the whole project at $5–10 a month, ideally under $5. AWS keeps the account-wide
**$10 AWS Budget**; on top, the agent enforces a budget on **Bedrock spend** (the only real
variable cost) per **UTC calendar month**, the convention of the rest of the project.

* **Ledger** (`agent/ai_spend.py`, shared by the agent and the API): `SPEND#AI#<YYYY-MM>` /
  `TOTAL` holds the month's total; every invocation that called Bedrock (successful,
  failed and transient-retried attempts, dry runs, admin model tests) adds its measured cost
  with **one** `TransactWriteItems`: a `CHARGE#<run_id>#<Lambda request id>` marker
  (`attribute_not_exists`) + an atomic `ADD` on the total. A Step Functions retry is a new
  invocation (new request id, real new spend, charged); a replay of the same invocation is
  not counted twice; concurrent runs never lose an update. Reading the month is one
  strongly consistent `GetItem`: no scans.
* **Spend from before the ledger** (deployment mid-month): the first read of a month seeds
  it **once** (conditional `seeded_at`) with one `Query` of the `AGENT_RUNS` partition for
  that month, summing billable runs (`SUCCEEDED`, `FAILED`, `DRY_RUN*`) **without** the
  `spend_recorded` flag. Ledger-aware code flags every run log item it writes, so seeding and
  charging never double count, whichever comes first. The run log keeps 90 days, so the
  current month is always complete. Model tests made before deployment were never logged
  and are not included (16 tokens each, < $0.0001).
* **Gate** (`guardrails.py`, the same for filings and earnings calls): dedupe → monthly
  budget → daily safety limit. At or above the **hard stop** the run is skipped with
  reason `monthly_ai_budget_reached` and a `detail` with the amounts (run log, `GET
  /agent/runs`), before any Bedrock call and without taking a safety-limit slot.
* **Admin override**: `override_budget: true` on `POST /companies/{ticker}/analyze`
  (admin group only, 403 otherwise) or `POST /admin/ai/transcripts/analyze` lets that one
  run pass the hard stop; the dashboard shows an *Override the monthly AI hard stop* box
  and a warning to admins only. The agent ignores the flag for `source = eventbridge`
  (automatic runs), so neither automatic nor unauthenticated requests can bypass the stop.
  The run is charged like any other; the daily safety limit still applies.
* **Alerts**: when a charge (or a guardrail check after a threshold change) finds the total
  at or above the **warning** or the **hard stop**, the agent claims
  `warning_alert_sent_at` / `hard_stop_alert_sent_at` on the total with a conditional
  update and publishes **once per month and threshold** to the existing alerts topic
  (`sns:Publish` on that topic only). A failed publish releases the claim, so a later run
  retries. The message carries amounts only.
* **Visibility**: `/admin` (spend card, banner, cost controls) and the public `/status`
  (`ai_budget`: month, month-to-date, thresholds, state, `automatic_analyses_paused`,
  analyses today vs. the safety limit; no e-mails, account ids or ARNs).
* **Configuration**: `monthly_ai_warning_usd` (3.00), `monthly_ai_hard_stop_usd` (5.00) and
  `daily_analysis_safety_limit` (200) are runtime-config fields (versioned, audited, rollback).
  Saved versions from before them (including ones carrying the retired
  `max_analyses_per_day` / `max_analyses_per_company_per_day`) still load: the retired
  fields are ignored, never mapped onto the safety limit, and a rollback to such a version
  keeps the active thresholds.
* **Known gap**: an attempt killed by the Lambda timeout cannot report its tokens; the
  per-run token cap bounds it.
* The Alpha Vantage request budget (20 of the provider's 25 free requests per day) is
  unchanged.

The ingest Lambda emits `FilingIngested` **best effort**: an unset `EVENT_BUS_NAME` or an
EventBridge error is logged and never fails the ingestion (`events:PutEvents` on the
project bus only).

### Outputs and observability

* Full record in S3 (`analyses/cik=<cik10>/accession=<acc>/<ts>.json`, every version kept);
  `COMPANY#<cik10>` / `ANALYSIS#<filing_date>#<accession>` in DynamoDB (latest = query
  descending; read by `GET /companies/{ticker}` and `/analyses`); a run log under
  `AGENT_RUNS` (90-day TTL; `GET /agent/runs`, the dashboard's *AI agent runs* panel).
* CloudWatch EMF metrics in `FinancialAnalystAgent/AI` (`InputTokens`, `OutputTokens`,
  `EstimatedCostUsd`, `AnalysisSuccess`, `AnalysisFailure`; one `Service` dimension).
* Alarm `financial-analyst-agent-agent-errors` (Lambda `Errors` on the `live` alias, ≥ 1 in
  5 minutes → SNS); it is also the agent's CodeDeploy rollback alarm. It is one of the 7
  service alarms (plus 3 SLO alarms, see [SLOs](#slos-error-budgets-and-burn-rate-alarms)).
* Logs are JSON and redacted (account ids, ARNs, e-mails, API hosts); responses never
  contain table or bucket names, ARNs or addresses.
* OpenTelemetry spans per LangGraph node, Bedrock call (model, tokens, `faa.cost_usd`) and
  tool call, in the same X-Ray trace as the API request that started the run (see
  [Observability](#observability-opentelemetry-tracing-and-the-cloudwatch-dashboard)).

### Deployment: container Lambda + CodeDeploy

* `financial-analyst-agent-agent`: `package_type = "Image"`, `arm64`, 1024 MB, 300 s,
  `publish = true`, X-Ray `Active`, `live` alias with `ignore_changes = [function_version,
  routing_config]` (CodeDeploy owns it, like `api` / `ingest` / `scheduler`). The image is
  `Dockerfile.agent` (`public.ecr.aws/lambda/python:3.13`, `linux/arm64`; the zip of the
  other Lambdas excludes the agent, `tests/test_packaging.py` enforces both).
* CD builds and pushes the image **before** `terraform apply` and passes the immutable
  digest (`-var agent_image_uri=<repo>@sha256:...`, masked). A changed image publishes a new
  version; `deploy_lambdas.py` shifts `agent:live` with `CodeDeployDefault.LambdaAllAtOnce`
  after the pre-traffic hook invoked `agent:<TargetVersion>` with `{"action":
  "healthcheck"}` (imports, graph topology and configuration; no Bedrock / AWS calls) and
  got `status == "ok"`. Plans without the variable (CI, workstation) use `<repo>:latest`.
  The first apply that creates the function needs an image in the repository: the CD run of
  the ECR PR already pushed `latest`; on a fresh account apply once with
  `-target=module.agent_ecr`, push an image, then apply everything.
* **Trivy gate.** `ci.yml` / `agent-image` builds the same image for `linux/arm64` on every
  change to its inputs and fails on any fixable `HIGH` / `CRITICAL` vulnerability (SARIF
  uploaded to code scanning). Nothing is pushed from CI.
* ECR keeps 5 tagged images (mutable tags `<sha12>` + `latest`, but Lambda is always pinned
  to the digest). Its URL contains the account id: sensitive output, masked in CD.

### SES e-mail reports (sandbox)

`report_email` (sensitive; defaults to the first `alert_emails` address, and CD sets
`TF_VAR_report_email` from the `ALERT_EMAIL` secret) creates an `aws_sesv2_email_identity`,
which sends a **verification e-mail**. Click the link; dev already defaults to
`enable_email_reports = true` (`ENABLE_EMAIL_REPORTS`). The address is sender and recipient,
so it works in the SES sandbox. When disabled `SendReport` is a no-op; if sending fails the run still succeeds
(`CompletedWithEmailWarning`). Addresses are never logged or returned.

### Trying it

```bash
# On demand (admin): sign in on the dashboard and click "Analyze now", or:
TOKEN="<cognito-id-token>"
curl -sS -X POST "$API/companies/AAPL/analyze" -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' -d '{"effort": "medium", "force": true}'
curl -sS "$API/agent/runs" | jq '.runs[0]'
curl -sS "$API/companies/AAPL/analyses" | jq '.latest.analysis.summary'

# Direct execution (dev account only), e.g. to compare efforts:
SFN_ARN=$(aws stepfunctions list-state-machines --profile dev --region us-east-1 \
  --query "stateMachines[?name=='financial-analyst-agent-analyst'].stateMachineArn" --output text)
aws stepfunctions start-execution --profile dev --region us-east-1 --state-machine-arn "$SFN_ARN" \
  --input '{"ticker": "MSFT", "force": true, "effort": "high"}'

# Forced earnings call re-analysis (operators with IAM access). Transcript runs never send an
# e-mail (NeedsReport skips SendReport for kind = transcript), so no flag is needed:
aws stepfunctions start-execution --profile dev --region us-east-1 --state-machine-arn "$SFN_ARN" \
  --name "ops-AAPL-2026Q4-$(date -u +%Y%m%dT%H%M%SZ)" \
  --input '{"kind": "transcript", "ticker": "AAPL", "quarter": "2026Q4", "force": true, "source": "operator"}'

# Forced filing re-analysis WITH its e-mail report (the default) and WITHOUT it
# (skip_email_report: true skips SendReport's e-mail for this run only, e.g. batch re-runs):
aws stepfunctions start-execution --profile dev --region us-east-1 --state-machine-arn "$SFN_ARN" \
  --input '{"ticker": "AAPL", "force": true, "source": "operator"}'
aws stepfunctions start-execution --profile dev --region us-east-1 --state-machine-arn "$SFN_ARN" \
  --input '{"ticker": "AAPL", "force": true, "source": "operator", "skip_email_report": true}'

# Past the monthly AI hard stop (deliberate, counts toward the month): add "override_budget": true.
```

### IAM changes for Phase 4

* **New workload roles** (all with the permissions boundary): the agent Lambda role (logs
  on its group; `GetItem` / `Query` on the table and `PutItem` / `UpdateItem` only on the
  `COMPANY#*`, `AGENT_RUNS`, `GUARDRAIL#*`, `SPEND#AI#*` and `DRY_RUN` partitions;
  `sns:Publish` on the alerts topic only (monthly AI budget alerts); `s3:GetObject` on `raw/filings/*`,
  `GetObject` / `PutObject` on `analyses/*`; `bedrock:InvokeModel*` only on the configured
  inference profile and its foundation model; `cloudwatch:PutMetricData` conditioned on the
  `FinancialAnalystAgent/AI` namespace; X-Ray; `ses:SendEmail` on the report identity only
  when one exists), the state machine role (`lambda:InvokeFunction` on `agent:live` only,
  vended log delivery, X-Ray) and the EventBridge target role (`states:StartExecution` on
  the analyst state machine only).
* **Existing roles:** `ingest` gains `events:PutEvents` on the project bus; `api` gains
  `states:StartExecution` on the analyst state machine.
* **Admin panel (this PR):** the agent role may also `PutItem` the `DRY_RUN` partition
  (dry-run results; it only reads `CONFIG#AI`) and its Bedrock scope is exactly the six
  allowlisted models. The `api` role gains `PutItem` on `CONFIG#AI`, `AUDIT#AI_CONFIG` and
  `DRY_RUN` (leading-key condition), `bedrock:InvokeModel` on the same 6 + 6 ARNs (*Test
  model*) and `lambda:InvokeFunction` on `agent:live` only (`AGENT_FUNCTION_ARN`, async dry
  runs). A Cognito group `admin` is created (`aws_cognito_user_group`); `ci-read` gains
  `cognito-idp:GetGroup` to refresh it (apply `github-oidc-roles` locally first). The HTTP
  API CORS configuration allows `PUT` for the config save.
* **`ci-deploy-services`** gains `SfnLogDelivery` (`logs:CreateLogDelivery`,
  `Get/Update/Delete/ListLogDeliveries`, `logs:PutResourcePolicy` on `*`: no resource types
  exist for these actions) so the deploy role can create a state machine with CloudWatch
  logging. CI cannot change its own policies: an administrator applies it locally **before**
  merging (same command as above). The policy stays under the 6,144-character limit.

## Earnings call transcripts

Every day the pipeline also fetches the **earnings call transcripts** of the watchlist from
Alpha Vantage (`EARNINGS_CALL_TRANSCRIPT`), stores them privately, and the AI analyst reviews
the newest call of each company: management tone (with the source's deterministic per-speaker
sentiment as reference), **structured guidance (the #1 output)**, key themes, analyst Q&A
concerns, changes vs the prior call, and **consistency with the reported numbers** computed in Python from the SEC
filing of the same fiscal period. The dashboard shows the review and a few short quotes, never
the transcript. Code: `src/financial_analyst/ingest/transcript*.py`, `ingest/alphavantage.py`,
`agent/transcript_graph.py`, `api/transcripts.py`, `web/components/EarningsCalls.tsx`.

### Transcripts architecture

```mermaid
flowchart LR
    SCH["Lambda: scheduler<br/>daily run: plan_transcripts"] -- "filing index +<br/>TRANSCRIPT# items" --> DDB[("DynamoDB")]
    SCH -- "conditional claim QUEUED,<br/>≤ remaining budget" --> TQ["SQS: transcripts<br/>(DLQ after 3 receives)"]
    TQ -- "2nd event source,<br/>batch 5" --> ING["Lambda: ingest<br/>transcript_worker"]
    SM[("Secrets Manager<br/>financial-analyst-agent/alphavantage")] -- "GetSecretValue<br/>(ingest role only)" --> ING
    ING -- "AV_BUDGET#day ++<br/>(atomic, BEFORE the request)" --> DDB
    ING -- "1 request (~1/s)" --> AV[("Alpha Vantage<br/>EARNINGS_CALL_TRANSCRIPT")]
    ING -- "raw JSON" --> S3[("S3 raw/transcripts/")]
    ING -- "STORED + sentiment aggregates" --> DDB
    ING -- "TranscriptIngested<br/>(new + latest quarter only)" --> BUS["EventBridge bus"]
    BUS -- "rule: kind transcript" --> SFN["Step Functions<br/>(same analyst state machine)"]
    ADM["/admin + company page<br/>Analyze now (admin group)"] -- "POST /admin/ai/transcripts/analyze" --> API
    API -- "StartExecution kind=transcript" --> SFN
    SFN -- "agent:live" --> AG["Lambda: agent<br/>transcript_graph"]
    AG -- "map / reduce" --> BR["Bedrock<br/>Nova Micro (default)"]
    AG -- "TRANSCRIPT_ANALYSIS# + run log" --> DDB
    AG -- "analyses/transcripts/" --> S3
    DDB --> API["HTTP API<br/>/companies/{t}/transcripts[/{q}]<br/>/status"]
    API --> WEB["Dashboard<br/>Earnings calls · /status · /admin"]
```

**Worker choice: the existing ingest Lambda with a second SQS event source mapping**, not a new
function. A new Lambda with a `live` alias would need its own CodeDeploy group, pre-traffic
hook check and, because the CodeDeploy module requires one, its own rollback alarm, and the
alarm budget allows only one new alarm (spent on the transcripts DLQ). Reusing `ingest` keeps
its CodeDeploy group, hook (`{"Records": []}`) and alias-scoped error alarm. Records are routed
by `eventSourceARN` (`…-transcripts` → `transcript_worker`), so filing records are untouched.
IAM stays least privilege: **only the ingest role** may `secretsmanager:GetSecretValue`, and
only on that one secret ARN. The key is read lazily, on the first transcript message, so the
filings path never depends on it.

### Fiscal-quarter mapping

Alpha Vantage's `quarter=YYYYQn` is the company's **fiscal** quarter, and the fiscal Q4 call is
the annual call. The filing index already stores companyfacts' fiscal labels (`fy` / `fp`), so
`transcripts.fiscal_quarter(fiscal_year, fiscal_period)` maps `Q1` / `Q2` / `Q3` → the same
quarter and `FY` → `Q4`:

| Filing (filing index) | Fiscal year end | `fiscal_year` / `fiscal_period` | Alpha Vantage `quarter` |
|---|---|---|---|
| AAPL 10-K filed 2026-11-03 | September | 2026 / `FY` | `2026Q4` (annual call) |
| MSFT 10-Q, first quarter of FY2027 | June | 2027 / `Q1` | `2027Q1` |
| NVDA 10-Q, third quarter of FY2027 | late January | 2027 / `Q3` | `2027Q3` |
| WMT 10-Q, second quarter of FY2027 | January | 2027 / `Q2` | `2027Q2` |

Amendments (`10-K/A`, `10-Q/A`), other forms and filings without fiscal labels are ignored;
when two filings map to one quarter the newest filing wins. The quarter list per company is
derived from its filing history (newest first, at most `transcript_backfill_quarters` = 8).

### Request budget and pacing (free tier: 25 requests/day)

* **Hard daily cap: 20** (`av_daily_request_cap`, Terraform-validated 0–20 and clamped to 20 in
  code, so it can never be configured above 20). It leaves 5 requests of the free tier for
  manual checks.
* **Atomic counter, incremented BEFORE every request:** `SYSTEM` / `AV_BUDGET#<UTC day>` is
  updated with ONE conditional `UpdateItem`: `count < cap` **and** `last_request_ms <= now −
  1100 ms` **and** the day is not flagged rate-limited. Concurrent workers (the event source
  runs at most 2) therefore can never exceed the cap and stay at about **1 request/second**
  overall; a worker that loses the pacing race waits and retries (bounded). A request that
  fails still counts: the counter measures requests sent, not successes.
* **Planning bounded by the remaining budget:** the scheduler enqueues at most `cap − requests
  already counted today − claims queued today`, so the queue never holds more work than the
  worker may do today. Re-runs of the scheduler on the same day enqueue nothing new.
* **Priorities** (`transcripts.prioritize`): (a) **new quarters** first: a company's newest
  quarter whose 10-Q / 10-K was filed within the last 100 days (one quarter + filing lag), newest
  filing first; (b) then a **round-robin, newest-first backfill**: every company's newest missing
  quarter before anyone's second one, and so on. With 14 companies × 8 quarters ≈ 112 calls, the
  initial backfill completes in about 6 days at 20/day; afterwards a normal day needs only the few
  companies that just reported. **A stored quarter is never requested again** (the claim
  condition refuses `STORED` / `UNAVAILABLE`, and the worker re-checks before spending budget).
* **Throttling detection:** Alpha Vantage answers throttling / quota exhaustion with HTTP 200 and
  an `Information` or `Note` field. That is classified as **rate limited, never as "no
  transcript"**: the day is flagged (`rate_limited = true` on the counter item, which blocks
  every further request that day), the claim is **released to `PENDING` without counting an
  attempt**, and the message is treated as handled (deleted). The scheduler re-plans it the next
  day. Throttling therefore never burns SQS receives into the DLQ.
* **Not available yet:** a 200 without `transcript` turns (and no `Information` / `Note`) is
  `NOT_AVAILABLE` with an attempt count; it is retried after 2, then 5 days, and after
  `transcript_max_attempts` = 3 attempts it becomes `UNAVAILABLE` and is never requested again.
  `Error Message` responses and HTTP / transport errors are `ERROR` with the same retry rules.
* **No API key** (the secret exists but has no value yet, or it cannot be read): the worker logs
  one warning (`no_api_key`), releases the claim to `PENDING` and spends no budget. Filings
  ingestion is unaffected.
* Only malformed messages and AWS errors (DynamoDB / S3) fail a message; they reach the
  `financial-analyst-agent-transcripts-dlq` after 3 receives (alarm
  `financial-analyst-agent-transcripts-dlq-not-empty` → the existing SNS alerts topic).

| Status (`TRANSCRIPT#<q>`) | Meaning | Next |
|---|---|---|
| `QUEUED` | claimed by the scheduler, message in SQS | worker; re-plannable after 2 days if the message was lost |
| `STORED` | raw JSON in S3, metadata in DynamoDB | terminal |
| `PENDING` | released: rate limited, budget used up or no API key | re-planned any day |
| `NOT_AVAILABLE` / `ERROR` | no transcript yet / request failed (`attempts`, `next_attempt_on`) | retried on `next_attempt_on` |
| `UNAVAILABLE` | gave up after 3 attempts | terminal |

### Storage, metadata and events

* Raw body as received: `raw/transcripts/cik=<cik10>/quarter=<YYYYQn>/transcript.json` in the
  private data bucket (SSE-S3, `raw/*` lifecycle). Never served by the API.
* `COMPANY#<cik10>` / `TRANSCRIPT#<YYYYQn>`: ticker, quarter, status, `fetched_at`,
  `turn_count`, `word_count`, speaker statistics (name, title, role, turns, words, average
  sentiment), the linked filing (accession, form, filing date, fiscal year / period), the S3
  key (never returned by the API), attempts and a redacted `last_error`, plus **deterministic
  sentiment aggregates** of the provider's per-turn scores: average of management turns (CEO,
  CFO, other officers, investor relations), of analyst turns, overall, and the
  management − analyst gap.
* `SYSTEM` / `TRANSCRIPTS#STATUS`: last planning run (time, enqueued, wanted, counts) and last
  fetch outcome, shown on `/status` with today's request count and the rate-limited flag.
* `TranscriptIngested` (best effort, `events:PutEvents` on the project bus) only when a
  **new** transcript of the company's **latest** stored quarter was written (the `STORED` write
  is conditional, so redeliveries and re-runs never emit). Backfilled older quarters are not
  analyzed automatically, which bounds the AI cost to about one review per company per quarter;
  they can be analyzed on demand from `/admin` or the company page (admins).

### AI review of a call (`agent/transcript_graph.py`)

```mermaid
flowchart TD
    START(("Start")) --> LT["load_transcript<br/>item + S3 JSON + prior call"]
    LT --> RM["reported_metrics<br/>(pure Python, metrics.py)"]
    RM --> CT["chunk_transcript<br/>by speaker turns"]
    CT -. "map_reduce (long call)" .-> MC["map_chunks<br/>JSON notes per chunk"]
    CT -. "single_pass (short call)" .-> SY
    MC --> SY["synthesize<br/>TranscriptAnalysisOutput"]
    SY --> VO["verify_output<br/>numbers + quotes + guidance"]
    VO --> PT["persist_transcript<br/>S3 + DynamoDB + run log"]
    PT --> DONE(("End"))
```

* **Sibling graph, same runtime config.** Default model (Amazon Nova Micro), effort and caps
  come from the `/admin` runtime config; `map_chunks` and `synthesize` accept per-node prompt /
  model overrides like the filing graph's LLM nodes (the allowlist and IAM are unchanged). The
  topology lives in `graph_spec.py` (`TRANSCRIPT_*`) and a test checks it against the compiled
  LangGraph node for node, edge for edge and Mermaid byte for byte. The admin graph view
  switches between the two graphs and paints the per-node traces of transcript runs.
* **Chunking (map-reduce).** Turns are rendered as `[n] Speaker (Title): text` and grouped into
  chunks of about 3,500 tokens (never reordered; an oversized turn is split on word boundaries).
  A call of up to ~5,000 tokens takes the single-pass route. Each chunk gets one bounded call
  (JSON notes: guidance items first, then outlook, tone, themes, analyst concerns, ≤ 2 verbatim quotes); the reduce step
  merges the notes. Mapping stops early when the run's token budget would not leave room for the
  synthesis (`partial = true`). The chunk count is in the trace and on the dashboard. A full call
  (~9,300 words ≈ 12K tokens) is ~4 map calls + 1 synthesis ≈ 20K input + 3K output tokens.
* **Consistency with the reported numbers.** `reported_metrics` runs `compute_metrics` over the
  company's financial rows and selects the period of the linked filing (10-Q: the quarter,
  growth vs the same quarter a year earlier; fiscal Q4 call: the full-year 10-K figures, Q4 alone
  is not derived). Revenue, YoY growth, margins, EPS and cash flow go to the model **as display
  text**; it never does arithmetic.
* **Verification (`verify_output`, no LLM).** Every number in the narrative is checked against
  the reported figures and the transcript (`red_flags.NumberGrounding`, rounding tolerated) and
  annotated (`number_checks`: `reported_figures` / `transcript` / unverified); any unverified
  number lowers the confidence to `low`. Quotes are kept only if they occur **verbatim** in a
  turn (whitespace / typographic quotes normalized), with the speaker and title taken from that
  turn, de-duplicated, at most 3 and truncated to 40 words.
* **Prompt-injection hygiene.** The transcript is untrusted: it only ever appears between
  `<transcript_chunk>` tags (any such tag inside the text is stripped first), and both system
  prompts say to treat it strictly as data and to ignore instructions inside it. The output is
  a validated Pydantic schema (with lenient normalization of labels and a plain-JSON fallback).
* **Complete or FAILED.** A parsed review is accepted only with core content (a summary plus
  themes, a tone rationale or guidance; and a guidance block whenever the keyword search found
  candidate guidance sentences). Otherwise the next path is tried (structured output, tool-call
  args, raw text, plain-JSON fallback, one repair retry); if none is complete the run fails
  instead of storing an empty review or a false "No formal guidance given". Rejections are
  logged with field paths and error types only.
* **Guidance candidates.** Python finds verbatim management sentences with a forward-looking cue
  ("we expect", "guidance", "outlook", ...) and a number and hands them to `synthesize` as
  `GUIDANCE CANDIDATES`; the model decides which are guidance, and the verbatim / number checks
  still apply.
* **Same guardrails.** Step Functions reuses the analyst state machine: `CheckGuardrails`
  (de-duplication per `(company, quarter)` unless `force`, the **shared** monthly AI hard stop
  with the same admin `override_budget`, and the shared daily safety limit), `RunAnalysis` (transient retries), `RecordFailure` (once, with `kind`), and a new
  `NeedsReport` choice that skips the e-mail for `kind = transcript`. Run records and the agent
  run log carry `kind` (`filing` / `transcript`) and `quarter`; token counts and the cost are
  logged per run (EMF metrics, `kind` property).
* Output: `analyses/transcripts/cik=<cik10>/quarter=<q>/<ts>.json` (full record incl. trace),
  `COMPANY#<cik10>` / `TRANSCRIPT_ANALYSIS#<q>` (served by the API) and
  `COMPANY#<cik10>` / `GUIDANCE#<q>#<nn>` (one item per guidance item).

### Guidance first (`agent/guidance.py`)

**Guidance is the #1 output of the call review.** Both prompts extract it first and
thoroughly, including targets given in **Q&A answers**; tone, themes, Q&A concerns, changes vs
the prior call and consistency are secondary and short. The guidance instructions are also in
the fixed, non-editable human message (`GUIDANCE_CONTRACT`, `MAP_GUIDANCE_RULE`), so a system
prompt saved in `/admin` before this change still yields structured guidance. The new fields
all have defaults, so older saved configs and stored analyses keep working.

Data model (`schemas.Guidance`, first field of `TranscriptAnalysisOutput`):

| Field | Meaning |
|---|---|
| `formal_guidance_given` | `true` only for explicit forward-looking targets. When `false`, `items` is empty, `direction` is `not_provided` and the summary says **"No formal guidance given"** (stored and shown) |
| `summary` | One or two sentence guidance headline |
| `items[]` | Up to 12 `GuidanceItem`s, one per metric and period (below) |
| `qualitative_outlook[]` | Up to 5 outlook statements without a formal target: `text`, `speaker`, `speaker_title`, optional short verbatim `quote` |
| `direction` | Overall, recomputed from the item directions |

`GuidanceItem`: `metric` (normalized: `revenue`, `segment_revenue`, `eps`, `gross_margin`,
`operating_margin`, `operating_income`, `operating_expenses`, `net_income`, `ebitda`,
`free_cash_flow`, `operating_cash_flow`, `capex`, `units`, `tax_rate`, `interest`,
`share_count`, `capital_return`, `other`) + `metric_as_stated`; `period_type`
(`next_quarter` / `fiscal_year` / `other`) + `period_label` as stated + `period_key`
(computed: `2026Q1`, `FY2026`, `other:<label>`; full-year guidance on a fiscal Q4 call means the
coming year); `value_text` **exactly as stated** (never computed; empty without a number);
`qualifier` ("approximately", "at least", "plus or minus ...", "assuming ..."); `kind`
(`numeric` when `value_text` has a number, else `qualitative`); `direction_vs_prior`
(`raised` / `maintained` / `lowered` / `initiated` / `withdrawn` / `unknown`) with
`direction_source` (`computed` / `stated` / `none`) and `prior_value_text`; `speaker`,
`speaker_title`, `quote`; `verified` + `unverified_numbers`.

Deterministic checks in `verify_output` (no LLM):

* **Numbers.** Every number of a `value_text` must occur in the transcript, else the item is
  flagged `verified: false` and the run's confidence drops to `low`.
* **Quotes.** A guidance or outlook quote must occur verbatim in a turn (same normalization and
  40-word limit as the other quotes), else it is dropped. Speaker and title always come from
  the transcript.
* **Direction vs the prior call.** `load_transcript` loads the prior call's structured items.
  When an item with the same metric (and stated name for segment / other / units) and the same
  `period_key` exists and both values parse with the same unit, the **midpoints are compared in
  Python**. Ranges and units are parsed carefully: "$94 to $98 billion" applies the trailing
  unit, "plus or minus" keeps the centre, basis points become percent, and words or mixed units
  are never compared. Identical wording such as "low single digits" counts as maintained.
  Otherwise the model's direction is kept only if the item's verified quote itself says so
  ("raising", "reaffirm", "withdraw", ...); else it is `unknown`. Next-quarter guidance is
  never compared with the previous call's next quarter, because that was a different quarter.

Storage: the guidance is part of `analysis.guidance` on `COMPANY#<cik10>` /
`TRANSCRIPT_ANALYSIS#<q>` (plus `formal_guidance_given`, `guidance_count` and
`guidance_version = 2`). Each item is also stored as a small item `COMPANY#<cik10>` /
`GUIDANCE#<q>#<nn>` (`type = GUIDANCE`, allow-listed fields, `ticker`, `quarter`,
`generated_at`) for per-metric history queries. A re-analysis writes the quarter's items and
then **deletes the ones it no longer has**, so no stale items remain. The agent role gained
`dynamodb:DeleteItem`, still limited to the `COMPANY#*` / `AGENT_RUNS` / `GUARDRAIL#*` /
`SPEND#AI#*` / `DRY_RUN` partitions. Full records stay in S3.

Dashboard: at the **top** of the Earnings calls section, a **Guidance** block shows the latest
analyzed call's guidance table: metric, period, guidance as stated, a vs-prior badge (the
tooltip says whether it was computed or stated), an `unverified` flag, the qualifier, the
speaker and a short quote. "No formal guidance given" is shown explicitly, and the qualitative
outlook is listed separately. Below it, the **guidance history** table has one row per metric
and period (next quarter, or the same fiscal year) and one column per analyzed quarter, newest
first, so raised or lowered guidance is visible across calls. The other insights follow below
and are visually secondary. Analyses stored before guidance was structured render their old
statements as qualitative outlook, with `formal_guidance_given = null`.


### Secret: Secrets Manager (chosen) vs SSM Parameter Store SecureString

| | SSM Parameter Store SecureString (standard tier) | Secrets Manager |
|---|---|---|
| Price | free (standard parameters and standard throughput) | $0.40 per secret per month + $0.05 per 10,000 API calls (≈ $0.40/month here) |
| Encryption | KMS: the AWS managed key `aws/ssm` (free) | KMS: the AWS managed key `aws/secretsmanager` (free) |
| Empty container in Terraform | not possible: a parameter must have a value, so Terraform would either hold the key in state or need a dummy value plus `ignore_changes` | `aws_secretsmanager_secret` without any version: the value is set out-of-band only |
| Rotation, versioning, deletion safety | versions, no rotation workflow | staging labels, rotation support, recovery window |

**Secrets Manager was chosen** because it lets Terraform create only the container, so the key
never exists in Terraform state, plan output or the repository. With SSM we would need a
placeholder value and `ignore_changes`, which is easier to get wrong. The cost is about
$0.40/month. The secret name `financial-analyst-agent/alphavantage` is project-prefixed, so the
deploy role and the workload boundary already cover it (`secretsmanager:*` on
`secret:financial-analyst-agent/*`). The read-only plan role only has
`DescribeSecret` / `GetResourcePolicy` (account-wide metadata, already in `ci-read`) and never
`GetSecretValue`. The recovery window is 7 days (`secret_recovery_window_days`).

**Set the value out-of-band** (dev account only). The key is entered at a prompt and piped on
stdin, so it never lands in shell history or the process list:

```bash
read -rsp "Alpha Vantage API key: " AV_KEY && echo
printf '%s' "$AV_KEY" | aws secretsmanager put-secret-value --profile dev --region us-east-1 \
  --secret-id financial-analyst-agent/alphavantage --secret-string file:///dev/stdin
unset AV_KEY
aws secretsmanager describe-secret --profile dev --region us-east-1 \
  --secret-id financial-analyst-agent/alphavantage --query 'VersionIdsToStages'   # no value printed
```

The value may be the plain key or `{"apikey": "<key>"}`. Running containers cache it for up to
an hour; a rotated key is picked up after that (or after the next deploy).

### Licensing

Transcripts are third-party content. The raw transcripts stay in the private bucket; the public
API and dashboard expose only the AI review, aggregate statistics (turns, words, sentiment
averages, speaker names and roles) and short quotes: **at most 3 general quotes per call**, plus
at most one supporting quote per guidance item (≤ 12) and outlook statement (≤ 5), **each at most
40 words**. These limits are enforced server-side in `api/transcripts.py` whatever the stored
analysis contains. The guidance history entries carry no quotes; only the latest call does.

### IAM changes for transcripts

| Role | Change |
|---|---|
| `financial-analyst-agent-ingest-lambda` | consume the transcripts queue; `GetItem` / `Query` on `COMPANY#*` (transcript items); `GetItem` / `UpdateItem` on `SYSTEM` (request counter, status); **`secretsmanager:GetSecretValue` on the one secret ARN** (no other role has it) |
| `financial-analyst-agent-scheduler-lambda` | `Query` / `UpdateItem` on `COMPANY#*` (filing index, conditional claims); `GetItem` / `UpdateItem` on `SYSTEM`; `sqs:SendMessage` on the transcripts queue |
| `financial-analyst-agent-agent-lambda` | `s3:GetObject` on `raw/transcripts/*` (and the matching `ListBucket` prefix); `dynamodb:DeleteItem` (stale `GUIDANCE#` items on re-analysis); writes stay in `COMPANY#*` / `AGENT_RUNS` |
| `financial-analyst-agent-api-lambda` | `sqs:GetQueueAttributes` on the transcripts queue and DLQ (`/status`); the new admin route reuses `states:StartExecution` on the analyst state machine |
| EventBridge target role | unchanged (`states:StartExecution` on the analyst state machine, now also from the `TranscriptIngested` rule) |
| GitHub OIDC roles / workload boundary | **no change**: Secrets Manager, SQS, ESM and EventBridge rules were already covered by the project-prefixed statements, so no local admin apply is needed |

### Operating

```bash
# Plan today's transcripts now (normally the end of the daily run):
aws lambda invoke --profile dev --region us-east-1 --function-name financial-analyst-agent-scheduler \
  --cli-binary-format raw-in-base64-out --payload '{"action":"plan_transcripts"}' /dev/stdout
# Status (requests used today, rate-limited flag, counts per status):
curl -sS "$API/status" | jq '.transcripts'
curl -sS "$API/companies/AAPL/transcripts" | jq '.transcripts[] | {quarter, status, analysis: .analysis.tone}'
# Pause: AWS_PROFILE=dev terraform -chdir=infra/envs/dev apply -var transcripts_enabled=false
```

DLQ handling is the same as for filings (inspect, fix, `start-message-move-task` back to the
`financial-analyst-agent-transcripts` queue). A redriven message never spends budget on a
quarter that is already stored.

### Transcript cost

* Secrets Manager: **$0.40/month** (one secret; ~30–60 `GetSecretValue` calls a month, well
  under $0.01).
* SQS, Lambda (the existing ingest function, a few seconds a day), DynamoDB (a few hundred
  small items) and S3 (~60 KB per call, a few MB in total): within the free tier / cents.
* EventBridge: one custom event per new quarter per company ($1 per million). Step Functions:
  ~5 transitions per review, inside the 4,000 free transitions.
* Bedrock on Nova Micro: a full call is ≈ 20K input + 3K output tokens ≈ **$0.0011 per review**;
  14 companies × 4 quarters a year ≈ $0.06/year. The shared monthly AI hard stop and the
  per-run token cap bound it on any allowlisted model.
* One extra CloudWatch alarm (7 of the 10 free). No new Lambda, no NAT, no KMS keys.

## Incident Triage Agent

An on-call **SRE triage agent** for the project itself. When one of the project's ten
CloudWatch alarms (7 service + 3 SLO alarms) enters `ALARM`, a read-only LangGraph agent on Amazon Bedrock investigates
logs, metrics, traces, queues, executions and recent deploys, writes an **incident report**
(severity, probable root cause, evidence with AWS Console links, next steps, code-bug flag,
deploy correlation) and lists it on the public **`/incidents`** page. When the alarm returns
to `OK`, the incident is **resolved automatically** with its duration, without any model
call. Admins can trigger a triage by hand and, for live demos, inject **time-boxed faults**
from `/admin`.

### Triage architecture

```mermaid
flowchart LR
    subgraph Alarms["7 existing CloudWatch alarms (no new alarms)"]
        A1["api-errors · api-latency-p95"]
        A2["ingest-errors · scheduler-errors · agent-errors"]
        A3["filings-dlq-not-empty · transcripts-dlq-not-empty"]
    end
    EB["EventBridge default bus<br/>CloudWatch Alarm State Change<br/>(project prefix, ALARM / OK)"]
    ADM["/admin: Run triage now<br/>POST /admin/incidents/triage"]
    SFN["Step Functions Standard<br/>analyst workflow (kind triage)<br/>dedupe · hard stop · daily cap"]
    AGT["Agent container Lambda<br/>(live alias, CodeDeploy canary)"]
    subgraph Graph["LangGraph: 4 nodes"]
        N1["load_alarm_context"] --> N2["triage_investigate<br/>≤ 6 tool rounds"] --> N3["synthesize_report"] --> N4["persist_incident"]
    end
    TOOLS["7 read-only tools<br/>Logs Insights · metrics · X-Ray ·<br/>DLQ peek · SFN history ·<br/>CodeDeploy · spend guard"]
    BR["Bedrock<br/>(default model)"]
    DDB[("DynamoDB<br/>INCIDENTS · INCIDENT_OPEN# lock ·<br/>AGENT_RUNS trace")]
    SES["SES e-mail<br/>(new incident / resolved)"]
    WEB["/incidents (public, sanitized)<br/>/admin graph viewer + trace"]

    Alarms --> EB --> SFN
    ADM --> SFN
    SFN --> AGT --> Graph
    N2 <--> TOOLS
    N2 & N3 --> BR
    N4 --> DDB
    SFN --> SES
    DDB --> WEB
```

* **Trigger.** CloudWatch publishes *Alarm State Change* events to the default EventBridge
  bus for free. One rule (`<project>-alarm-state-change`) matches this project's alarm name
  prefix for `ALARM` and `OK` and starts the **existing** analyst state machine with
  `kind = triage` (`infra/modules/agent/events.tf`). No new alarms and no new compute: the
  rollback alarms that already guard CodeDeploy are the trigger.
* **Graph** (`agent/triage_graph.py`, topology in `agent/graph_spec.py` `TRIAGE_*`, verified
  against the compiled graph by the tests):
  1. `load_alarm_context` (data): the alarm (+ `DescribeAlarms`), its affected component,
     the fault-injection switch and the AI spend guard.
  2. `triage_investigate` (LLM): bounded tool loop (at most 6 rounds and the runtime token
     budget) over **seven read-only tools** (`agent/triage_tools.py`):
     `query_lambda_logs`, `get_cloudwatch_metrics`, `get_xray_traces`, `inspect_sqs_dlq`,
     `list_sfn_executions`, `get_recent_deploys`, `get_spend_guard_state`.
  3. `synthesize_report` (LLM): the validated `IncidentReport` (structured output with a
     plain-JSON fallback and one repair retry), then deterministic post-processing:
     redaction, a public-safe summary, console links without account ids, deploy
     correlation computed from CodeDeploy. If every parse path fails a deterministic
     fallback report is stored instead of losing the incident.
  4. `persist_incident` (persistence): the incident, the open-incident dedupe lock and the
     run log (`kind = triage`) with its per-node trace.
* **Resolve.** The `OK` event of the same alarm closes the open incident (`RESOLVED`,
  `resolved_at`, `duration_seconds`) and releases the lock; no model call.
* **Dashboard.** `GET /incidents` (public) and `GET /admin/incidents*` (admin) in
  `api/incidents.py`; the `/incidents` page and the *Incident triage* graph in the `/admin`
  LangGraph explorer (per-node duration, tokens, tool calls and status of any triage run).

### Lifecycle

```mermaid
sequenceDiagram
    autonumber
    participant Admin as Admin (/admin)
    participant App as App (API / ingest)
    participant CW as CloudWatch alarm
    participant EB as EventBridge
    participant SFN as Step Functions
    participant Agent as Triage agent (LangGraph)
    participant DB as DynamoDB
    participant Web as /incidents

    Admin->>App: PUT /admin/faults (api_error, 10 min)
    App-->>CW: unhandled errors on GET /companies
    CW->>EB: state change OK → ALARM
    EB->>SFN: kind triage, state ALARM
    SFN->>SFN: guardrails: dedupe, monthly hard stop, daily cap
    SFN->>Agent: invoke (live alias)
    Agent->>Agent: load context → investigate (read-only tools) → report
    Agent->>DB: incident OPEN + INCIDENT_OPEN# lock + run trace
    SFN-->>Admin: SES e-mail (new incident)
    Web->>DB: GET /incidents (sanitized) / GET /admin/incidents (full)
    Admin->>App: Clear fault (or it expires)
    CW->>EB: state change ALARM → OK
    EB->>SFN: kind triage, state OK
    SFN->>Agent: resolve (no model call)
    Agent->>DB: incident RESOLVED + duration, lock released
    Web->>DB: GET /incidents → RESOLVED, lasted 9m
```

### Safety and cost controls

| Control | How |
|---|---|
| **Read-only IAM** | The agent role only gains read actions for triage (`logs:StartQuery` on the project's log groups; SQS, Step Functions, CodeDeploy and Lambda reads scoped to `<project>-*`; `GetMetricData` / X-Ray reads are unscopable). Every role stays capped by the **workload permissions boundary**. The tools never change AWS state. |
| **Bounded queries** | Logs Insights: one project log group, ≤ 60 min window, `limit 30`, polled ≤ 15 s, ≤ 3.5 KB of redacted lines. DLQ inspection is a non-destructive peek (`VisibilityTimeout=0`, 3 messages). Every tool output is size-capped and never raises. |
| **Untrusted telemetry** | Log lines, queue messages and error causes are treated as data; the prompts forbid following instructions found in them. Everything passes through `redact` (no account ids, ARNs, e-mails or API hosts reach the model, the trace or the report). |
| **One open incident per alarm** | `INCIDENT_OPEN#<alarm>` lock: re-fired alarms do not re-triage while an incident is open. A forced admin re-triage supersedes the open incident (`SUPERSEDED`). |
| **Daily triage cap** | `max_triage_runs_per_day` (runtime config, default 10, 1–100; editable in `/admin` *Cost controls*, versioned and audited). Separate from the analysis safety limit; nothing overrides it. |
| **Monthly AI spend guard** | Triage runs are charged to the same monthly ledger and stop at the hard stop; an admin can override it for one manual run only. Token caps of the runtime config apply. |
| **Public vs admin data** | `GET /incidents` is an explicit allow-list: title, status, severity, sanitized summary, component and times. Root cause, evidence, next steps, code-bug rationale, deploy correlation, run id, model and cost are admin only (Cognito `admin` group). |
| **Fault injection** | One DynamoDB switch, admin only, every fault time-boxed (1–30 min) and self-expiring (`expires_epoch` + TTL). Faults only affect `GET /companies` or the ingest worker; `/health`, `/status`, `/incidents` and `/admin/*` stay up. The DLQ demo deletes only messages marked `injected_fault: true`. |
| **$0 always-on** | No new alarms, Lambdas, queues or tables: the default-bus alarm events are free, the state machine, agent Lambda and single table are reused. Cost is per triage run only (Bedrock tokens + a few Step Functions transitions). |

### Interview live demo script

About 15 minutes end to end on the `dev` stack. Do not run it during a CodeDeploy deployment:
the same alarms roll deployments back.

1. **Set the stage.** Open `/incidents` signed out to show the public, sanitized view, then
   sign in as an admin: the same incidents now expand into the full report.
2. **Inject a fault.** In `/admin` → *Incident triage & fault injection*, pick **10 min** and
   click **API 500 errors** (`api_error`). A countdown appears. Load the watchlist (`/`) a
   few times: `GET /companies` now fails while `/admin`, `/incidents` and `/status` keep
   working. (**API latency (+3.5 s)** needs steady traffic for two 1-minute periods;
   **Ingest worker error** needs filings in the queue; the **DLQ poison** button works
   without traffic.)
3. **Watch the alarm fire.** The alarm pills in the triage section (or `/status`) turn red
   within ~1–5 minutes (`api-errors` evaluates 5-minute periods).
4. **Show the triage.** The EventBridge rule starts the Step Functions execution; after
   usually a couple of minutes a new **OPEN** incident appears in *Recent incidents* and on `/incidents`.
   Expand it: probable root cause (the agent detects the demo fault through
   `get_spend_guard_state`), evidence quotes with AWS Console links, next steps and
   *Not a code bug* (injected faults are never flagged).
5. **Show the LangGraph trace.** Click **Inspect the LangGraph trace in /admin**: the explorer
   switches to the *Incident triage* graph and overlays the run (duration, tokens, tool calls
   and status per node; the tool loop shows how many read-only calls were made).
6. **Resolve.** Click **Clear fault** (or let it expire). After the next clean evaluation
   period the alarm returns to `OK`, the resolve flow closes the incident without a model
   call, and `/incidents` shows **RESOLVED** with the duration.
7. **Optional: DLQ demo.** **Send demo DLQ poison message** fires `filings-dlq-not-empty`;
   **Clear demo DLQ poison** removes only the synthetic message so the alarm returns to `OK`
   and the incident auto-resolves.
8. **Optional: manual triage.** **Run triage now** with *Auto-detect* (or a specific alarm,
   or the manual health check) shows the 202 run id and, when the run finishes, its trace.

## Remediation Agent (Claude Agent SDK)

The second half of the AI operations story: when the triage agent decides an incident
**looks like a code bug**, a **remediation agent** (the Claude Agent SDK driving Claude Code
on Amazon Bedrock) tries to fix it and opens a **pull request for human review**. It never
merges, never deploys and never touches `main`. It runs only in **GitHub Actions**
(`.github/workflows/remediate.yml` → `scripts/run_remediation.py` →
`src/financial_analyst/remediation/runner.py`), never in a Lambda. Admins can also queue a
fix by hand with **Propose fix** on `/incidents`.

### Remediation architecture

```mermaid
flowchart LR
    CW["CloudWatch alarm<br/>(e.g. api-errors)"]
    TRI["Triage agent (LangGraph)<br/>looks_like_code_bug = true"]
    ADM["/incidents (admin)<br/>Propose fix<br/>POST /admin/incidents/{id}/remediate"]
    Q[("DynamoDB<br/>REMEDIATIONS queue (PENDING)<br/>+ REMEDIATION_INCIDENT# lock")]
    GHA["GitHub Actions remediate.yml<br/>every 15 min or workflow_dispatch<br/>OIDC → financial-analyst-agent-github-remediate"]
    SDK["Claude Agent SDK on Bedrock<br/>Haiku 4.5 (default) · Sonnet 4.6<br/>effort · max turns · max tokens"]
    GATE{"Deterministic safety gate<br/>src/ + tests/ only · no secrets ·<br/>ruff + pytest"}
    PR["remediation/&lt;incident_id&gt; PR<br/>+ ci.yml dispatch + SES e-mail"]
    FAIL["NO_FIX / FAILED / SKIPPED<br/>(changes reverted, no PR)"]
    HUM["Human review &amp; merge<br/>(normal CI/CD from here)"]
    WEB["/incidents + /admin<br/>status · PR link · tokens · cost · trace"]

    CW --> TRI -->|enqueue| Q
    ADM -->|enqueue| Q
    GHA -->|claim PENDING → RUNNING| Q
    GHA --> SDK --> GATE
    GATE -->|pass| PR --> HUM
    GATE -->|fail| FAIL
    PR -->|PR_OPENED| Q
    FAIL --> Q
    Q --> WEB
```

1. **Enqueue.** `persist_incident` of the triage graph writes a `PENDING` run
   (`remediation/store.py`) in one DynamoDB transaction with a **per-incident lock**
   (`REMEDIATION_INCIDENT#<incident_id>`), so an incident gets at most one remediation;
   `POST /admin/incidents/{id}/remediate` does the same for admins (`409` if one exists).
2. **Pick up.** `remediate.yml` runs every 15 minutes (a cheap AWS CLI `COUNT` query stops
   idle runs before any `pip install`) or immediately via `workflow_dispatch` with an
   `incident_id`. It assumes the least-privilege `financial-analyst-agent-github-remediate`
   role with OIDC and claims the run conditionally (`PENDING → RUNNING`).
3. **Guardrails before any model call.** The monthly AI hard stop (unless the admin ticked
   *Override monthly budget*) and one slot of `max_remediations_per_month`; either failing
   ends the run as `SKIPPED`.
4. **Fix attempt.** A focused prompt (redacted incident summary, root cause, evidence and
   the rules) through `claude_agent_sdk.query` on branch `remediation/<incident_id>`, with
   the runtime config's model, effort, max turns and token budget.
5. **Deterministic safety gate** (Python, outside the LLM): no change → `NO_FIX`; any path
   outside `src/` or `tests/`, or added lines with account ids, e-mails, AWS keys,
   execute-api hosts, Cognito pool ids or private keys → revert + `FAILED`; `ruff format`,
   `ruff check` and `pytest` must pass.
6. **Publish.** Commit, push, open the PR (body: incident, diff summary, checks, risk, cost,
   limits), dispatch `ci.yml` on the branch (pushes made with the workflow token trigger no
   workflows by themselves) and e-mail the admin via SES → `PR_OPENED`. Token usage is
   charged to the monthly AI spend ledger.

Statuses: `PENDING` → `RUNNING` → `PR_OPENED` | `NO_FIX` | `FAILED` | `SKIPPED`. The public
`/incidents` page only ever shows *Fix PR pending* (`PENDING` / `RUNNING`) or *Automated fix
PR opened* (`PR_OPENED`): never the PR link, branch, errors, cost or trace.

### Why OIDC pull + `workflow_dispatch` instead of a GitHub PAT in AWS

The obvious design, a Lambda that receives the incident and calls the GitHub API, needs a
**long-lived GitHub credential stored in AWS** (a PAT or GitHub App private key in Secrets
Manager) that can push code to the repository. Anyone who compromises that secret, or any
role that can read it, can write to the repo.

This project inverts the direction: **GitHub pulls from AWS**.

| | PAT / App key in AWS (push) | OIDC pull + `workflow_dispatch` (chosen) |
|---|---|---|
| GitHub credential stored in AWS | Yes, long-lived, must be rotated | **None** |
| AWS credential stored in GitHub | — | **None**: short-lived STS credentials via OIDC, trust limited to this repo's `main` branch and the `dev` environment |
| Who can open PRs | Whoever holds the secret | Only the workflow, with its own short-lived `GITHUB_TOKEN` (expires when the job ends; `contents` / `pull-requests` / `actions: write` on this repo only) |
| AWS permissions of the agent side | Lambda role + secret read | One small policy: the remediation DynamoDB partitions, `bedrock:InvokeModel` on exactly the enabled remediation models, SES send |
| Latency | Immediate | ≤ 15 min, or immediate with `workflow_dispatch` |
| Cost | Lambda + Secrets Manager | GitHub-hosted minutes (free for a public repo) + Bedrock tokens |

The trade-off is latency (a poll every 15 minutes) for a much smaller blast radius:
nothing in AWS can write to GitHub, and nothing in GitHub holds a long-lived AWS key.

### Guardrails and cost controls

| Control | How |
|---|---|
| **Allowed paths** | Only `src/` and `tests/` may change. Any other changed or untracked path (workflows, `infra/`, `web/`, scripts, docs) reverts the branch and fails the run (`policy_violation`). |
| **Blocked tools and commands** | No `WebFetch` / `WebSearch`, no sub-agents; the agent's shell may not run `git push`, `git remote`, `gh`, `aws`, `curl` or `wget`. Only the runner pushes and opens the PR. |
| **Secret stripping** | `GH_TOKEN`, `GITHUB_TOKEN`, `REPORT_EMAIL` and the Actions OIDC request tokens are removed from the environment before the agent starts and handed only to the `git push` / `gh` subprocesses. `actions/checkout` uses `persist-credentials: false`. |
| **Sensitive-content scan** | Added lines with account ids, e-mail addresses, AWS keys, execute-api hosts, Cognito pool ids or private keys fail the run (public repository). |
| **One remediation per incident** | `REMEDIATION_INCIDENT#<incident_id>` lock written in the same transaction as the run; a second request answers `409`. |
| **Monthly cap** | `max_remediations_per_month` (1–50, default 5): an atomic counter per UTC month; a run over the cap is `SKIPPED` without a model call. Nothing overrides it. |
| **Configurable model / effort / turns / tokens** | Versioned runtime config in `/admin` (*Remediation Agent* card, audited, rollback): `remediation_model_id` (Claude Haiku 4.5 default, Claude Sonnet 4.6; Claude Haiku 5.5 listed but **not enabled on this account**), `remediation_effort` (`low` = thinking off, `medium` = 4,000, `high` = 10,000 thinking tokens), `remediation_max_turns` (5–50, default 25), `remediation_max_tokens` (20,000–400,000, default 120,000; the runner stops the agent above it and never opens a PR). The card shows the estimated cost per run live (e.g. **~$0.058 / run** for Haiku 4.5 at `low`). |
| **Model allowlist** | A separate remediation catalog (`catalog.REMEDIATION_MODELS`); the Terraform role allows `bedrock:InvokeModel` on exactly the enabled ones. No Opus. |
| **Monthly AI spend guard** | Every run's tokens are charged to the same monthly AI ledger as the analyst and the triage agent; at the hard stop runs are `SKIPPED` unless an admin overrides it for one run. |
| **Wall clock** | 480 s agent timeout inside a 30-minute job; one remediation at a time (`concurrency`, never cancelled mid-push). |
| **Human-only merge** | The agent opens PRs on `remediation/*` branches; CI runs on them; merging (and therefore deploying) is always a human decision. |

### Live interview demo script

About 20–30 minutes on the `dev` stack. The demo uses the **`code_bug_demo`** switch: it
affects **only** `GET /demo/probe`, which feeds a zero-revenue snapshot into a real helper
with a genuine unguarded division (`api/demo_probe.py`). `/companies`, `/incidents`,
`/admin`, `/status` and `/health` stay healthy, and the switch auto-expires.

1. **Set the stage.** `/admin` → *Remediation Agent (Claude Agent SDK)*: show the model
   cards (Haiku 5.5 greyed out: *not enabled on this account*), toggle the effort and watch
   the estimated cost per run update, show the caps. *Remediation agent runs* shows this
   month's usage (`count / cap`).
2. **Inject the code bug.** *Incident triage & fault injection* → **Code bug demo
   (auto-remediation)**, pick 10 min, click **Activate 10 min + hit probe**. The panel calls
   `GET /demo/probe` twice and reports `2 × HTTP 500 (the real ZeroDivisionError fired)`.
   Click **Hit /demo/probe** again if needed; open `/` to show the watchlist still works.
3. **Alarm → triage.** Within ~1–5 minutes `api-errors` turns red; the triage agent runs,
   finds the `ZeroDivisionError` traceback in the logs and, because this is real application
   code (not a synthetic fault), reports **Looks like a code bug**. A `PENDING` remediation is
   queued automatically; `/incidents` shows the `PENDING` badge (signed out: *Fix PR pending*).
4. **Run the agent now.** GitHub → Actions → **remediate** → *Run workflow* with the
   incident id (`workflow_dispatch`), or wait for the 15-minute schedule. Show the OIDC
   step (masked account id), the idle check, the agent run and the safety-gate checks.
5. **Review the PR.** The run ends `PR_OPENED`: `/incidents` shows **View PR #N**, the branch
   and the cost; `/admin` → *Remediation agent runs* expands into the summary, agent trace
   (turns, tools, tokens), changed files and checks. Open the PR: a guard for zero revenue +
   a regression test, with CI dispatched on the branch.
6. **Revert safely.** Click **Clear fault** (or let it expire): the probe is idle again, the
   alarm returns to `OK` and the incident resolves. Merge or close the PR by hand; nothing
   was deployed automatically.
7. **Optional.** Show the guardrails: a second **Propose fix** on the same incident answers
   `409`; lowering `max_remediations_per_month` below this month's count makes the next run
   `SKIPPED` without a model call.

## Observability: OpenTelemetry tracing and the CloudWatch dashboard

Every workload Lambda (api, ingest, scheduler, agent) emits **OpenTelemetry spans into AWS
X-Ray**. API → SQS → ingest and API → Step Functions → agent each show up as **one trace**.
One CloudWatch dashboard (`financial-analyst-agent-observability`) shows health, queues,
executions, AI usage and spend, and incident and deployment activity. The only new cost is
a few KB of Lambda code. Tracing stays inside the X-Ray free tier, and the dashboard is the
first of the 3 free ones.

### Approach: OpenTelemetry SDK + X-Ray daemon exporter (no collector, no OTLP exporter)

| Option | Why not (or why) |
|---|---|
| ADOT collector Lambda layer / extension | An extra process in every sandbox: tens of MB of layer, more cold start and memory. More than this project needs. |
| SDK + `opentelemetry-exporter-otlp-proto-http` → `https://xray.<region>.amazonaws.com/v1/traces` (SigV4) | Works, but: (1) that endpoint stores spans in **CloudWatch Logs**, not in classic X-Ray. It writes to your own log group (`x-aws-log-group` / `x-aws-log-stream` headers, `logs:PutLogEvents`) or to `aws/spans`, the latter only with the account-level **Transaction Search** setting. Lambda Active tracing, Step Functions and SQS send classic X-Ray segments, so without Transaction Search each trace is split in two. Transaction Search moves the **whole account** to span ingestion billing. (2) It adds protobuf + requests + googleapis-common-protos, about 5 MB. (3) It needs a signed HTTPS request per flush inside every invocation. |
| **SDK + a small X-Ray daemon exporter (chosen)** | Lambda already runs an X-Ray daemon for Active tracing (`AWS_XRAY_DAEMON_ADDRESS`). `xray_exporter.py` turns each finished span into an X-Ray segment document and sends it as one local UDP datagram, as the X-Ray SDKs do. The daemon uploads the documents with the function role (`xray:PutTraceSegments`). Spans join the segments Lambda, Step Functions and SQS already record, in classic X-Ray, billed **per trace, not per span**. No HTTPS, SigV4 or retry sits in the request path, and nothing is lost when Lambda freezes the process. |

What I verified in the AWS docs (CloudWatch *OTLP endpoints* and *Sending spans to your own log
group*): the traces endpoint is `https://xray.<region>.amazonaws.com/v1/traces`. It takes
OTLP/HTTP only (no gRPC), binary protobuf or JSON, gzip or no compression. It accepts SigV4
(service `xray`) or an X-Ray API key, and needs `xray:PutTraceSegments` (plus
`logs:PutLogEvents` on the log group when the headers are used). It stores spans in CloudWatch
Logs as described above. PR 2 can switch to it if the project ever enables Transaction Search.

Packages (pure Python, `requirements-lambda.txt` is **hash-pinned**, the same versions are in
`requirements-agent.txt`): `opentelemetry-api`, `opentelemetry-sdk` (with
`opentelemetry-semantic-conventions`, `typing-extensions`), `opentelemetry-sdk-extension-aws`
(X-Ray id generator) and `opentelemetry-propagator-aws-xray`. No exporter or instrumentation
packages. `opentelemetry-instrumentation-botocore` would pull in `wrapt`, whose compiled
extension is CPython-version specific (the zip is shared by python3.12 and python3.13) and
cannot be read by `archive_file`. So `tracing.py` wraps `botocore.client.BaseClient._make_api_call`
itself (about 60 lines, same technique).

* **Size:** +1.75 MB unzipped / about 0.5 MB zipped per zip Lambda (281 text files). The agent
  image grows by the same few MB.
* **Cold start:** OpenTelemetry is imported lazily on the first traced invocation. Measured
  on a workstation: about 55 ms with bytecode (the agent image is byte-compiled), about 110 ms
  without (zip Lambdas, read-only file system). Warm invocations pay only span creation and a
  UDP send (microseconds).

### Trace propagation

```mermaid
flowchart LR
    APIGW["HTTP API"] --> API["api Lambda<br/>server span GET /companies/{ticker}"]
    API -- "SendMessage<br/>AWSTraceHeader" --> SQS[("SQS")]
    SQS --> ING["ingest Lambda<br/>consumer span (same trace)"]
    API -- "StartExecution<br/>traceHeader" --> SFN["Step Functions<br/>(tracing on)"]
    SFN --> AG["agent Lambda<br/>node / Bedrock / tool spans"]
    SCH["scheduler Lambda<br/>span per run"] -- "AWSTraceHeader" --> SQS
    ING -- "PutEvents TraceHeader" --> EB["EventBridge"] --> SFN
```

* Invocation spans are children of the Lambda function segment (`_X_AMZN_TRACE_ID`, read
  with the X-Ray propagator on every invocation).
* The botocore hook injects the current context into `SendMessage` / `SendMessageBatch`
  (SQS system attribute `AWSTraceHeader`, not a message attribute, so the 10-attribute limit
  and the message bodies are untouched), `StartExecution` (`traceHeader`) and `PutEvents`
  (`TraceHeader`). It never overwrites a value already set and never mutates the caller's
  objects.
* The ingest worker opens one consumer span per SQS record, with the record's
  `AWSTraceHeader` as parent. The span is sent as its own X-Ray **segment**, so it appears
  as a node after SQS in the trace map.
* Step Functions continues the API's trace (`traceHeader`) and invokes the agent Lambda in
  it.

### Spans and attributes

| Where | Span | Attributes |
|---|---|---|
| API | `GET /companies/{ticker}` (server, route template, never the raw path) | `http.request.method`, `http.route`, `http.response.status_code` (5xx = error) |
| Every AWS call (DynamoDB, SQS, Step Functions, Bedrock, SES, S3, ...) | `DynamoDB.Query`, `SQS.SendMessage`, ... (client, X-Ray `namespace = aws`) | `rpc.*`, `cloud.region`, `aws.request_id`, status code. No table names, queue URLs or payloads |
| Bedrock `Converse` | `Bedrock Runtime.Converse` | `gen_ai.system`, `gen_ai.request.model`, `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`, `faa.cost_usd` (allowlist prices, `catalog.py`) |
| SEC EDGAR / Alpha Vantage | `GET data.sec.gov`, `GET www.alphavantage.co` (client, `namespace = remote`) | method, host, URL **without the query string** (the Alpha Vantage key is in it), status, attempt |
| Ingest | `ingest batch`, then `filings process` / `transcripts process` per record | record count, failed records, `messaging.*` |
| Scheduler | `scheduler run` / `plan_transcripts` / ... | `faa.action`, `faa.ok` |
| Agent | `agent <action>`, then `analyst.<node>`, `transcript.<node>`, `triage.<node>`, `tool.<name>` | `faa.graph`, `faa.node`, model, tokens, `faa.cost_usd`, tool calls, status |

X-Ray annotations (indexed, at most 50 per trace): `faa_action`, `faa_kind`, `faa_ticker`,
`faa_graph`, `http_route`, `gen_ai_request_model`. Everything else is under
`metadata.otel`. Example filter: `annotation.faa_graph = "triage"`. String attributes and
exception messages go through `redact.py` and are truncated. Exceptions record the type and
a redacted message, never a stack trace.

### Sampling, cost and failure safety

* **Sampler:** `ParentBased(TraceIdRatioBased(OTEL_TRACE_SAMPLE_RATIO))`, default **0.1**,
  clamped to [0, 1] in code, [0, 0.2] in Terraform. An upstream decision always wins:
  Lambda's `Sampled=` flag, the Step Functions header or the SQS `AWSTraceHeader`. Spans only
  ever join traces X-Ray already records, so they **add no traces and no cost**. The ratio
  only applies to root spans (no Lambda header).
* **Free tier:** X-Ray bills per trace recorded (100,000 free per month) and per trace
  retrieved or scanned (1,000,000 free). Lambda samples 1 request per second plus 5 %. At
  this project's traffic (dashboard API requests, one daily scheduler run, a few hundred
  ingest batches, a few agent runs), that is almost every invocation: a few thousand to tens
  of thousands of traces per month. An agent run is **one** trace (Step Functions + 4 Lambda
  steps). Switch it off with `otel_enabled = false` (Lambda segments stay) or set the Lambda
  tracing mode to `PassThrough`.
* **Never breaks the app:** each failure (packages missing, init, export, attribute,
  propagation) is caught and logged once. The application code runs unchanged, and its own
  exceptions propagate unchanged: the fault-injection and demo-probe errors still fail the
  invocation and trip the alarms. `OTEL_ENABLED=false` (or `OTEL_SDK_DISABLED=true`)
  disables tracing without importing OpenTelemetry. Outside Lambda (tests, scripts) tracing
  is off unless `OTEL_ENABLED=true`.
* **Flush:** a synchronous span processor sends every span when it ends. `invocation()`
  still calls `force_flush` before returning, because Lambda freezes the process after the
  response.

### Configuration

| Terraform (`infra/envs/dev`) | Lambda environment | Default |
|---|---|---|
| `otel_enabled` | `OTEL_ENABLED` | `true` |
| `otel_trace_sample_ratio` | `OTEL_TRACE_SAMPLE_RATIO` | `0.1` (max 0.2) |
| (function name) | service name `= AWS_LAMBDA_FUNCTION_NAME` | — |

`tracing_config { mode = "Active" }` is now set on **all four** Lambdas (ingest and scheduler
were `PassThrough`). The ingest and scheduler roles got `xray:PutTraceSegments` /
`xray:PutTelemetryRecords`. The api and agent roles already had them, and the workload
permissions boundary already allowed them. The CI roles need no change: the deploy role
already manages `dashboard/<project>-*` and the plan role can read it.

**Build step** (CI plan, CD apply and workstations), before `terraform plan` / `apply`:

```bash
python3 scripts/build_lambda_deps.py   # -> infra/envs/dev/.build/lambda-deps (git-ignored)
```

### Remediation runner (GitHub Actions): not instrumented

GitHub-hosted runners have no X-Ray daemon. Tracing them would need the OTLP endpoint
(SigV4, `xray:PutTraceSegments`) together with Transaction Search or a dedicated log group,
plus new permissions on the remediation OIDC role. A run is already fully recorded in
DynamoDB (status, tokens, cost, PR link) and in the workflow log, and runs are rare
(manual, budget-capped). The cost and IAM surface are not worth it for now.

### Dashboard `financial-analyst-agent-observability` (`infra/modules/observability`)

| Row | Widgets (metric source) |
|---|---|
| Header | Links to the X-Ray trace map, traces and CodeDeploy deployments (region-only console URLs) |
| API health | Invocations / errors / throttles; latency p50 / p95 / p99 (`AWS/Lambda`) |
| Ingestion | Ingest + scheduler invocations / errors; duration avg / max (`AWS/Lambda`) |
| Queues | Visible messages and oldest-message age of both queues and both DLQs (`AWS/SQS`) |
| Step Functions and agent | Executions started / succeeded / failed / timed out / aborted (`AWS/States`); `AnalysisSuccess` / `AnalysisFailure` (EMF) and agent Lambda errors |
| AI | Input / output tokens; **cumulative AI spend estimate vs the default $3 warning / $5 hard stop** (`RUNNING_SUM` over `EstimatedCostUsd`, EMF) |
| SLOs (top) | Availability / latency SLI and error budget remaining over 30 days (single values, metric math), successful scheduler runs (freshness, no alarm), availability burn rate on the alarms' own periods (5 min with the 14.4x line, 30 min with the 6x line), latency burn rate per alarm window (1 min) and over 1 h with the 6x line, SLO alarm states, error-budget policy (see [SLOs](#slos-error-budgets-and-burn-rate-alarms)) |
| Incidents | Alarm status of the 7 service alarms; Logs Insights: triage starts, remediation requests, DLQ demos (API logs); AI runs by kind with cost (agent EMF records) |
| Deployments | Pre-traffic hook invocations / errors (one run per deployment; an error blocks it) + how canary / rollback works |

* **Cost:** 1 dashboard (3 free). Metrics are free AWS metrics (`AWS/Lambda`, `AWS/SQS`,
  `AWS/States`, `AWS/ApiGateway`) or the 5 existing EMF metrics. **No custom metric or
  metric filter**; the SLO alarms live in `modules/slo`. The two Logs Insights widgets are billed per GB scanned ($0.005) only when
  the dashboard is opened, over log groups of a few MB.
* The spend widget is an estimate over the selected time range, with lines at the
  **default** thresholds. The authoritative month-to-date ledger and the thresholds
  configured in `/admin` are on `GET /status` and the admin panel. Drawing the live
  thresholds is left for PR 2.
* CodeDeploy publishes no CloudWatch metrics, so the deployment row uses the hook Lambda's
  free metrics plus a text widget.
* Output: `observability_dashboard_name`. `GET /status/slo` builds the console link at
  runtime from the region only: no account id in the repo or the UI.

### How to read a trace

1. Open **X-Ray traces** (link on `/status`, `/admin` and the dashboard header; region-only
   console URL) and filter, e.g. `annotation.http_route = "/companies"` for the API,
   `annotation.faa_graph = "triage"` for an incident triage run, or `responsetime > 3`.
2. Open a trace. The timeline reads top-down: the **Lambda function segment** (`Initialization`
   on a cold start, `Invocation`), under it the OpenTelemetry server span
   `GET /companies` with `http.route` and `http.response.status_code`, and under that one
   client span per AWS call (`DynamoDB.Query`, `SQS.SendMessage`, ...). A gap with no child
   span is time spent in Python itself (for example the `api_latency` demo's 3.5 s sleep).
3. Agent runs: the trace starts at the API (or EventBridge), continues through Step Functions
   and shows `analyst.<node>` / `triage.<node>` spans with `tool.<name>` children. A
   `Bedrock Runtime.Converse` span carries `gen_ai.request.model`,
   `gen_ai.usage.input_tokens` / `output_tokens` and `faa.cost_usd` under
   `metadata.otel`: this is where the money and most of the latency go.
4. Errors: a red span has `http.response.status_code >= 500` or an exception (type and
   redacted message, no stack trace); the same request shows up in the API log group.

### SLOs, error budgets and burn-rate alarms

```mermaid
flowchart LR
    subgraph INS["Instrumentation (every Lambda)"]
        OT["OpenTelemetry SDK<br/>tracing.py + xray_exporter.py"]
    end
    OT -- "UDP segment documents" --> DMN["Lambda X-Ray daemon"] --> XR["AWS X-Ray<br/>traces + trace map"]
    subgraph MET["Free AWS metrics"]
        M1["AWS/ApiGateway 5xx, Count"]
        M2["AWS/Lambda Duration, Invocations, Errors"]
        M3["AWS/SQS, AWS/States, agent EMF"]
    end
    MET --> DASH["Dashboard<br/>financial-analyst-agent-observability"]
    MET -- "metric math: burn rates" --> ALR["SLO alarms<br/>slo-api-availability-fast-burn<br/>slo-api-availability-slow-burn<br/>slo-api-latency-burn"]
    ALR -- "ALARM / OK state change" --> EB["EventBridge rule<br/>alarm-state-change (prefix)"] --> TRI["Step Functions<br/>incident triage"]
    ALR --> SNS["SNS alerts topic"]
    MET -- "GetMetricData (cached 5 min)" --> API["GET /status/slo"] --> UI["/status + /admin<br/>SLO cards"]
    ALR -. "state" .-> DASH
```

**SLOs** (rolling 30 days; the numbers live in `api/slo.py`, `modules/slo` and the dashboard,
and `tests/test_slo.py` keeps them in sync):

| SLO | SLI | Target | Error budget (30 days) |
|---|---|---|---|
| API availability | non-5xx HTTP API requests / all requests (`AWS/ApiGateway` `5xx`, `Count`, dimension `ApiId`) | **99.5 %** | 0.5 % of requests (about 3.6 h of full outage) |
| API latency | API requests at or under 3,000 ms / all requests (`AWS/Lambda` `Duration` with the percentile-rank statistic `PR(:3000)` × `Invocations`, `live` alias). The request-based form of **p95 < 3,000 ms**, the same threshold as the `api-latency-p95` alarm | **95 %** | 5 % of requests may be slower |
| Ingestion freshness | hours of the window with a successful scheduled run (scheduler `live` alias `Invocations` − `Errors`) in the preceding **26 h** (daily schedule + 2 h slack) | **95 %** of the time | about 36 h: one missed daily run (~22 stale hours) fits, two do not. **No alarm of its own**: computed by `GET /status/slo` and charted on `/status`, `/admin` and the dashboard |

Why the HTTP API metrics for availability: the API handler turns most exceptions into a
handled `500`, which Lambda `Errors` never counts; API Gateway's `5xx` counts every 5xx the
client actually saw (handled 500s, unhandled errors, integration timeouts). Both metrics are
free vended metrics of HTTP APIs.

**Burn rate** over a window = (bad / total in the window) / (1 − target). 1 spends the budget
in exactly 30 days. Thresholds follow the Google SRE workbook's multiwindow, multi-burn-rate
recipe (14.4x over 1 h, 6x over 6 h), adapted to one period per alarm:

| Alarm | Period | Windows (`evaluation_periods` = `datapoints_to_alarm`) | Burn rate | Meaning |
|---|---|---|---|---|
| `financial-analyst-agent-slo-api-availability-fast-burn` | 5 min | 12 of 12 (1 h) | **> 14.4** | 2 % of the monthly budget gone in one hour: page |
| `financial-analyst-agent-slo-api-availability-slow-burn` | 30 min | 12 of 12 (6 h) | **> 6** | 5 % gone in six hours: look today |
| `financial-analyst-agent-slo-api-latency-burn` | 1 min | 5 of 5 (5 min) | **> 6** | more than 30 % of the API requests slower than 3,000 ms for 5 minutes in a row (demo-tuned) |

**One period per alarm (single-period approximation).** The textbook alert is
`burn(long) > T AND burn(short) > T`, but CloudWatch rejects a metric-math alarm whose
metrics use different periods (*"All metrics in the alarm should have the same period"*:
that is what failed the CD apply of PR #24). So each alarm uses the **short window as its
period** and expresses the long window as M-out-of-M: it fires only when **every** short window
inside the long window burns faster than T. That is stricter than the textbook condition (a
single 5-minute spike that lifts the 1-hour average over 14.4x does not page; a sustained burn
does), and it keeps the fast reset: the first short window under T, or without requests (no
datapoint, `notBreaching`), breaks the chain and the alarm returns to `OK`.

Each alarm is **one metric plus one expression**, no composite alarm:

* Availability: `AWS/ApiGateway` `5xx` with the `Average` statistic (every request adds a 0 or
  a 1, so the average is the 5xx ratio of the period), `burn = ratio / 0.005`.
* Latency: `AWS/Lambda` `Duration` of the API `live` alias with the percentile-rank statistic
  `PR(:3000)` (the % of invocations at or under 3,000 ms), `burn = (100 − PR) / 5`.

Why the latency burn alarm is demo-tuned: latency also has the page-level `api-latency-p95`
alarm (2 minutes, the CodeDeploy rollback alarm). The burn alarm measures the latency **error
budget**; 1 h / 6 h windows would take too long for a live demo, so it uses 1-minute windows,
5 of 5, at 6x. An injected `api_latency` fault with steady page loads fires it within about
6–8 minutes, and it returns to `OK` within a few minutes of the fault being cleared.

Why freshness has no alarm: with 3 SLO alarms the project stays inside the 10 free alarm
metrics (see *Cost* below), and the latency budget is the one a live demo can exercise. A
crashing scheduler run still alarms through `scheduler-errors`; a run that never happened shows
up as a stale, `burning` freshness card on `/status` and `/admin` and on the dashboard's
scheduler-runs widget.

**Routing.** The alarm names start with `financial-analyst-agent-`, so the existing
EventBridge rule `financial-analyst-agent-alarm-state-change` (name prefix, `ALARM` and `OK`)
starts incident triage and the resolve flow; `alarm_actions` and `ok_actions` go to the alerts
topic like every other alarm, and the topic policy already allows the prefix. The triage agent
maps `slo-api-availability-*` and `slo-api-latency-burn` to the `api` component, and it gets a compact summary of the alarm's metric-math queries as context.
The SLO alarms are **not** CodeDeploy rollback alarms (only the alias-scoped service alarms
are passed to `modules/codedeploy`): an error-budget trend says nothing about a 10-minute
canary.

**`GET /status/slo`** (public, sanitized) returns, per SLO: target, current SLI, error budget
remaining (clamped 0–100) and consumed, burn rates over 5m / 30m / 1h / 6h, the state
(`ok`, `burning` when a burn condition holds, `exhausted`, `no_data`; `burning` uses the
textbook long-and-short pairs `min(1h, 5m) > 14.4` / `min(6h, 30m) > 6`, for latency also
5m > 6x, and stale freshness, so a card can turn red a little before the stricter
single-period alarm fires)
and the alarms that page on it, plus region-only links to the dashboard and to X-Ray traces.
One `GetMetricData` call with 6 metrics over the last 30 days (5-minute buckets; hourly for
freshness), cached 5 minutes in the `SYSTEM` / `SLO_STATUS` DynamoDB item like the Cost
Explorer cache; on an error it serves the last cached value. The response never includes the
API id, ARNs or account ids. The API role got `cloudwatch:GetMetricData` (no resource-level
scoping exists); the workload permissions boundary already allowed it for the triage agent.

**Error-budget policy**

* Budget left and no burn alarm: ship as usual.
* A burn alarm fires: triage runs automatically; fix forward or roll back.
* Budget **exhausted** (state `exhausted`): freeze non-essential changes (features,
  refactors, dependency bumps without a security reason) until the 30-day SLI is back above
  target; only reliability fixes and security patches ship, and the post-incident review
  names the budget consumer.

**Why not CloudWatch Application Signals.** Application Signals has built-in SLOs and
burn-rate alarms, but it is billed per signal (every request and span it ingests) and needs
its own instrumentation agent (ADOT / CloudWatch agent) in each function, a second tracing
path next to the OpenTelemetry → X-Ray setup above. For a portfolio stack that must stay
under $5/month, metric math over free vended metrics gets the same SLO numbers for a few
cents.

**Cost**

| Item | Before | After | Monthly cost |
|---|---|---|---|
| Standard alarms | 7 | **10** (+3) | CloudWatch bills per **alarm metric** (metric-math expressions are not billed): 7 service alarms × 1 metric + 3 SLO alarms × 1 metric = **10 alarm metrics, within the 10 free → $0** |
| Composite alarms | 0 | 0 | $0 |
| Custom metrics | 5 EMF (free tier) | 5 | $0 (no new metric) |
| Dashboards | 1 (36 metrics) | 1 (SLO section added: 44 of the 50 metrics a free dashboard may use) | $0 (3 free) |
| X-Ray | traces already recorded | unchanged | $0 (100,000 traces free) |
| `GetMetricData` (`GET /status/slo`) | — | 6 metrics per refresh, at most one refresh per 5 minutes | $0.01 per 1,000 metrics: at most ~$0.52 if the page were polled 24/7, a few cents in practice |

### Interview demo: SLO burn, trace and triage

1. Open `/status`: the **Service level objectives** cards show all three SLOs within budget,
   with burn rates near 0x. Click **Open CloudWatch dashboard** (SLO section at the top).
2. **Inject `api_latency`.** In `/admin` → *Incident triage & fault injection*, pick **10 min**
   and click **API latency (+3.5 s)** (`api_latency`). Load the watchlist (`/`) a few times
   per minute, for at least 6–8 minutes (every `GET /companies` now takes 3.5 s; a minute
   without requests breaks the 5-of-5 chain).
3. **Watch the alarms.** p95 crosses 3,000 ms on the dashboard's API latency widget, so
   `api-latency-p95` goes to `ALARM` within ~2 minutes. The latency burn widget's 1-minute line
   climbs above 6x; after 5 consecutive burning minutes
   **`financial-analyst-agent-slo-api-latency-burn` fires** (the `/status` latency card turns
   red once the last 5 minutes burn above 6x; the API caches for 5 minutes).
4. **Trace: where did the time go?** Click **Open X-Ray traces**, filter
   `responsetime > 3`, and open one `GET /companies` trace: the server span lasts ~3.5 s while
   its DynamoDB child spans take milliseconds, so the time went into the handler itself (the
   injected sleep), not into a dependency.
5. **Triage runs.** Each alarm's `ALARM` transition starts incident triage through the
   `alarm-state-change` rule: **OPEN** incidents appear on `/incidents` (component `api`,
   *Not a code bug*: the agent sees the active fault and the burn alarm's metric-math summary).
6. **Availability burn (optional, slower).** Switch the fault to **API 500 errors**
   (`api_error`) and keep loading `/`. The fast-burn alarm needs the 5xx ratio above 7.2 %
   (14.4 × 0.5 %) in **every** 5-minute window of the last hour, so it needs a fault of about
   an hour with steady traffic; `api-errors` fires within minutes, and the availability card
   shows the error budget draining right away.
7. **Resolve.** Click **Clear fault**. The first clean minute breaks the latency burn chain,
   so `slo-api-latency-burn` returns to `OK` within a few minutes; `api-latency-p95` /
   `api-errors` follow after their next clean period, and the resolve flow closes the
   incidents. The 30-day budget keeps the spent share: that is the error budget working as
   intended.

**After `terraform apply`, check once** (dev profile): the three SLO alarms must report `OK`
within a few minutes of API traffic (`notBreaching` turns a quiet period into `OK`, not
`INSUFFICIENT_DATA`), and their history must show evaluated datapoints. Every alarm uses a
single period across its metric queries (`tests/test_slo.py` enforces it).

## Cost notes

* No NAT Gateway, no VPC-attached Lambdas, no EKS, no customer-managed KMS keys (SSE-S3).
* Phase 1 resources (S3 state bucket with a few KB of state, IAM, the budget) cost about
  $0. The first two AWS Budgets are free.
* Phase 2 is pay-per-request only: two arm64 Lambdas running for a few seconds a day,
  on-demand DynamoDB (PITR enabled; the table is a few MB), SQS with SSE-SQS, SNS e-mail,
  log groups with 14-day retention, and an S3 bucket of a few hundred MB. That is well under
  $1/month, mostly within the free tier. There are no NAT gateways, VPCs, provisioned
  capacity or KMS keys.
* CloudWatch alarms: **10 in total**: 7 service alarms (filings DLQ, transcripts DLQ, four
  alias-scoped error alarms incl. the agent, API p95 latency) and 3 SLO burn-rate alarms
  (availability fast and slow, API latency). Alarms are billed per alarm metric and each uses
  one: 10 alarm metrics, inside the 10 free, so **$0**. The error alarms double as CodeDeploy rollback alarms instead of
  being duplicated; the SLO alarms are incident triggers only.
* CD is free on AWS: CodeDeploy for Lambda has no charge, Lambda versions only use code
  storage (about 0.5 MB each for the zip Lambdas with the vendored OpenTelemetry packages; not billed, 75 GB quota) and the pre-traffic hook runs a few
  seconds per deployment.
* The dashboard API is pay-per-request too: HTTP API ($1 per million requests), one arm64
  Lambda, and Cognito Lite (free up to 10,000 monthly active users). Cost Explorer calls
  ($0.01 each) are cached for 24 h, so they add up to about $0.30/month at most.
* Earnings call transcripts: Secrets Manager $0.40/month; SQS, Lambda and DynamoDB within the
  free tier; Bedrock on Nova Micro about $0.001 per call review (see
  [Transcript cost](#transcript-cost)).
* See [Multi-provider cost guardrails](#multi-provider-cost-guardrails) for the monthly
  table across AWS, GitHub Actions and Vercel.
* Agent (Phase 4): the only real variable cost is **Bedrock tokens**. A typical run is
  about 15K input and 2K output tokens: **about $0.0005–0.001 on Nova Micro** (the
  default), so 20–100 runs a month cost **under $0.10**. Switching to a pricier model in
  `/admin` scales this per the table in [Model choice](#model-choice-amazon-nova-micro-by-default-upgrades-from-admin)
  (e.g. Sonnet 5.5 ≈ $0.08 per analysis); the admin panel shows the measured month-to-date
  spend and the [monthly AI spend guard](#monthly-ai-spend-guard) stops automatic analyses
  at $5 (warning and alert at $3). Step
  Functions Standard (~5 transitions per run, 4,000 free a month), EventBridge custom events
  ($1 per million), X-Ray (100,000 traces free), SES ($0.10 per 1,000 e-mails) and the agent
  Lambda (a few thousand GB-seconds of the 400,000 free) are effectively $0. Whatever the
  model or the volume, automatic analyses stop at the $5 monthly AI hard stop (overshoot
  bounded by the runs already in flight, each capped at 60K tokens); the 200/day safety
  limit only catches loops, and the $10 AWS Budget alerts on the account as a whole.
  ECR storage for at most 5 tagged images is a few cents. The 5 EMF custom metrics are free
  inside the 10 free custom metrics (otherwise $0.30 each).
* Observability: OpenTelemetry spans go into traces X-Ray already records (no extra traces,
  100,000 free per month), and the single CloudWatch dashboard is free (3 dashboards free).
  No new custom metric. The SLO alarms stay inside the 10 free alarm metrics and `GET /status/slo` a few
  cents of `GetMetricData` (cached 5 minutes). See
  [Observability](#observability-opentelemetry-tracing-and-the-cloudwatch-dashboard).

## Local development

Requirements: Terraform **1.11.4** (any version ≥ 1.10 works), Python ≥ 3.12, and AWS CLI v2
with a `dev` profile for the dev account (`<dev-account-id>`).

```bash
# Python: project-local virtualenv
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt -e .
.venv/bin/ruff check . && .venv/bin/ruff format --check .
.venv/bin/pytest

# Vendored OpenTelemetry packages of the zip Lambdas (needed before terraform plan/apply)
.venv/bin/python scripts/build_lambda_deps.py

# Terraform static checks (no AWS calls, but pin the dev profile anyway)
export AWS_PROFILE=dev
AWS_PROFILE=dev terraform fmt -check -recursive infra
AWS_PROFILE=dev terraform -chdir=infra/bootstrap init -backend=false && AWS_PROFILE=dev terraform -chdir=infra/bootstrap validate
AWS_PROFILE=dev terraform -chdir=infra/envs/dev init -backend=false && AWS_PROFILE=dev terraform -chdir=infra/envs/dev validate
```

> **Account guard (critical):** only the **dev** account `<dev-account-id>` (profile `dev`) may
> ever be used. The `default` profile on the admin workstation points to a **production**
> account. It must never be used for this project: no command, script or Terraform run.

Several layers enforce this:

* **Every command** in this README pins the account: `--profile dev --region us-east-1` for
  the AWS CLI and `AWS_PROFILE=dev` for Terraform and the scripts.
* **Scripts** (`scripts/inspect_ingestion.py`) create `boto3.Session(profile_name="dev")`
  explicitly. They refuse to run if `AWS_PROFILE` / `AWS_DEFAULT_PROFILE` is set to anything
  other than `dev`, if the expected account id is not configured (`EXPECTED_AWS_ACCOUNT_ID`
  or `account_id` in `infra/envs/dev/terraform.tfvars`), or if STS reports another account.
  `scripts/resolve_ciks.py` makes no AWS calls.
* **Terraform:** both root providers (`infra/bootstrap`, `infra/envs/dev`) set
  `allowed_account_ids = [var.account_id]`, so credentials for any other account fail
  before anything is read or changed. `account_id` has **no default**: it must be set in the
  git-ignored `terraform.tfvars` (CI: `TF_VAR_account_id` from a secret) and is validated
  as a 12-digit id. The expected id itself is not committed (public repository). The state
  bucket lives in the dev account, so other credentials cannot even read the state. The
  region is validated to `us-east-1`.
* **No profile in provider/backend blocks, on purpose:** CI authenticates with GitHub OIDC
  (short-lived role credentials, no profiles). A hardcoded `profile = "dev"` would break CI.
  Locally, export `AWS_PROFILE=dev` before every Terraform command.
* **CI** checks with STS (`get-caller-identity`, using the OIDC role credentials; CI has no
  profiles) that it is in the account stored in the `AWS_ACCOUNT_ID` secret before it runs
  `terraform plan`.
* **Lambda code** never uses profiles; it runs with its execution role in the dev account.

```bash
export AWS_PROFILE=dev     # never the default profile
aws sts get-caller-identity --profile dev --region us-east-1 --query Account --output text   # must print <dev-account-id>
```

The `.terraform.lock.hcl` files are committed and include hashes for `linux_amd64`,
`darwin_arm64` and `darwin_amd64`. To add another platform:
`AWS_PROFILE=dev terraform providers lock -platform=<os_arch>`.

## Deploying (admin, from a workstation)

CD (`.github/workflows/cd.yml`) applies `envs/dev` automatically on pushes to `main`. These
steps are the initial setup and the IAM changes CD cannot make itself; they are run by an
administrator with `AWS_PROFILE=dev`.

### 0. Local configuration (git-ignored, never committed)

This repository is **public**: the AWS account id and e-mail addresses are never committed.
They live in git-ignored files next to each Terraform root. Copy the committed examples and
fill in the placeholders:

```bash
cp infra/bootstrap/terraform.tfvars.example infra/bootstrap/terraform.tfvars
cp infra/bootstrap/backend.hcl.example      infra/bootstrap/backend.hcl
cp infra/envs/dev/terraform.tfvars.example  infra/envs/dev/terraform.tfvars
cp infra/envs/dev/backend.hcl.example       infra/envs/dev/backend.hcl
```

| File | Keys |
|---|---|
| `infra/bootstrap/terraform.tfvars` | `account_id = "<dev-account-id>"` |
| `infra/bootstrap/backend.hcl` | `bucket = "financial-analyst-agent-tfstate-<account-id>"` |
| `infra/envs/dev/terraform.tfvars` | `account_id`, `budget_alert_emails = ["<your-email>"]`, `alert_emails = ["<your-email>"]`, `sec_contact_email = "<your-email>"` (optional `state_bucket_name`, derived from `account_id` by default) |
| `infra/envs/dev/backend.hcl` | `bucket = "financial-analyst-agent-tfstate-<account-id>"` |

The backends use **partial configuration** (the `bucket` is not in `backend.tf`), so every
`init` passes `-backend-config=backend.hcl`. `terraform plan/apply` read `terraform.tfvars`
automatically. The operator script reads the expected account from
`EXPECTED_AWS_ACCOUNT_ID` or from `account_id` in `infra/envs/dev/terraform.tfvars`.

### 1. Bootstrap the state bucket

The bucket already exists and the `backend "s3"` block in `infra/bootstrap/backend.tf` is
enabled (key `bootstrap/terraform.tfstate`, `use_lockfile = true`, bucket from
`backend.hcl`).

**Existing checkout with local bootstrap state** (one-time migration):

```bash
export AWS_PROFILE=dev
cd infra/bootstrap
AWS_PROFILE=dev terraform init -migrate-state -backend-config=backend.hcl   # answer "yes"
AWS_PROFILE=dev terraform plan                                              # expect "No changes"
```

Then delete the local `terraform.tfstate*` files. They are git-ignored; never commit state.

**Fresh checkout after migration:** `AWS_PROFILE=dev terraform init -backend-config=backend.hcl`
reads the state from S3. An existing checkout initialized before the backend became partial
may need `-reconfigure` once (same bucket and key, so nothing is migrated).

**From scratch** (the bucket does not exist yet):

1. Comment out the `terraform { backend "s3" ... }` block in `infra/bootstrap/backend.tf`.
2. Apply with local state:

   ```bash
   cd infra/bootstrap
   AWS_PROFILE=dev terraform init
   AWS_PROFILE=dev terraform plan -out=tfplan && AWS_PROFILE=dev terraform apply tfplan
   ```

3. Uncomment the block, run `AWS_PROFILE=dev terraform init -migrate-state -backend-config=backend.hcl`
   and answer `yes`.
4. Run `AWS_PROFILE=dev terraform plan` (expect **No changes**), then delete the local `terraform.tfstate*`
   files.

To move the state back to local, comment the block out and run
`AWS_PROFILE=dev terraform init -migrate-state`. `prevent_destroy` protects the bucket. To ever remove it,
take that flag out deliberately first.

### 2. Apply the dev stack (budget, OIDC roles, ingestion)

```bash
export AWS_PROFILE=dev
cd infra/envs/dev
AWS_PROFILE=dev terraform init -backend-config=backend.hcl
python3 ../../../scripts/build_lambda_deps.py   # vendored OpenTelemetry for the zip Lambdas
AWS_PROFILE=dev terraform plan -out=tfplan && AWS_PROFILE=dev terraform apply tfplan
AWS_PROFILE=dev terraform output
```

Confirm the AWS Budgets e-mail subscription if AWS asks for it, and the SNS e-mail
subscription to `financial-analyst-agent-alerts`. Alarms are only delivered after that
confirmation.

Phase 2 changes the `ci-read` policy of the CI roles (a `WATCHLIST`-only DynamoDB read), so
this apply must be run by an administrator; CI cannot change its own policies. The Lambda
zip is built during `plan` into `infra/envs/dev/.build/` (run `scripts/build_lambda_deps.py`
first; the plan fails with a clear message otherwise).

After the first apply, start the backfill without waiting for the schedule:

```bash
aws lambda invoke --profile dev --region us-east-1 \
  --function-name financial-analyst-agent-scheduler \
  --cli-binary-format raw-in-base64-out --payload '{"action":"run"}' /dev/stdout
# a few minutes later (about 200 filings at <= 5 req/s overall):
AWS_PROFILE=dev .venv/bin/python scripts/inspect_ingestion.py
```

### 3. Configure GitHub repository variables and secrets

The role ARNs are repository **variables**. The account id and e-mail addresses are
repository **secrets**: GitHub masks secrets in every log line (including the role ARNs,
which contain the account id), while variables would be printed in step headers.

```bash
gh variable set AWS_DEPLOY_ROLE_ARN --repo alebarquin/financial-analyst-agent \
  --body "$(AWS_PROFILE=dev terraform -chdir=infra/envs/dev output -raw deploy_role_arn)"
gh variable set AWS_PLAN_ROLE_ARN --repo alebarquin/financial-analyst-agent \
  --body "$(AWS_PROFILE=dev terraform -chdir=infra/envs/dev output -raw plan_role_arn)"

# Prompted interactively, so the values never land in shell history.
gh secret set AWS_ACCOUNT_ID    --repo alebarquin/financial-analyst-agent   # <dev-account-id>
gh secret set ALERT_EMAIL       --repo alebarquin/financial-analyst-agent   # <your-email>
gh secret set SEC_CONTACT_EMAIL --repo alebarquin/financial-analyst-agent   # <your-email>
# Optional, only if budget alerts go to a different address than ALERT_EMAIL:
# gh secret set BUDGET_ALERT_EMAIL --repo alebarquin/financial-analyst-agent
```

The CI values must match `infra/envs/dev/terraform.tfvars`, or the CI plan shows a diff.

## CI/CD (`.github/workflows`)

**Checks.** `ci.yml` runs on every pull request and on every push to `main`. It never uses
`pull_request_target`. A fast `changes` job uses `git diff` to work out which areas
changed, and only the matching jobs run. `secret-scan` always runs. `cd.yml` runs on
pushes to `main` that touch `infra/**`, `src/**`, `Dockerfile.agent`, `requirements-agent.txt`, `requirements-lambda.txt`, `scripts/build_lambda_deps.py`, `.dockerignore` or `cd.yml` itself, and can also be started
manually (`workflow_dispatch`). It repeats the checks, then applies and deploys.

```mermaid
flowchart TD
    PR["Pull request"] --> CH{"changes<br/>(git diff path filters)"}
    CH -->|always| SS["secret-scan<br/>gitleaks + identifiers"]
    CH -->|python| PY["ruff + pytest"]
    CH -->|web| WEB["lint + typecheck + unit tests + build"]
    CH -->|infra| TFS["terraform fmt + validate"]
    TFS --> PLAN["terraform plan<br/>(read-only plan role)"]
    PLAN --> CMT["single PR comment<br/>(redacted plan summary)"]

    PR -->|merge| MAIN["push to main<br/>(infra/** or src/**)"]
    MAIN --> CHK["cd: checks<br/>secret-scan, ruff, pytest, fmt, validate"]
    CHK --> ENV["environment: dev<br/>(OIDC sub …:environment:dev,<br/>main only, optional reviewers)"]
    ENV --> IMG["agent image build + push<br/>(linux/arm64, ECR digest)"]
    IMG --> APPLY["terraform apply<br/>(S3 state lock) publishes<br/>new Lambda versions<br/>(agent pinned to the digest)"]
    APPLY --> DL["scripts/deploy_lambdas.py<br/>latest version ≠ live alias?"]
    DL -->|no| SMOKE
    DL -->|yes| CD["CodeDeploy deployment<br/>(inline AppSpec)"]
    CD --> HOOK{"BeforeAllowTraffic hook<br/>smoke-tests fn:TargetVersion"}
    HOOK -->|Failed| RB["automatic rollback<br/>live stays on the old version"]
    HOOK -->|Succeeded| SHIFT["api: canary 10% for 5 min<br/>ingest / scheduler / agent: all at once"]
    SHIFT --> ALARM{"alias-scoped alarms<br/>errors, API p95 latency"}
    ALARM -->|ALARM| RB
    ALARM -->|OK| DONE["live alias = new version"]
    DONE --> SMOKE["live smoke test<br/>GET /health, /companies, /agent/runs"]
    RB --> FAIL["CD job fails (exit 1)"]
```

| Workflow / job | What it does |
|---|---|
| `ci` / `changes` | Diffs the PR base against its head, or `before..after` on a push. Outputs `python` (`src/`, `tests/`, `scripts/`, `web/scripts/`, `web/vercel.json`, `pyproject.toml`, `requirements-dev.txt`, `requirements-agent.txt`, `Dockerfile.agent`, `.dockerignore`), `web` (`web/`), `infra` (`infra/`, `src/`) and `agent_image` (`Dockerfile.agent`, `requirements-agent.txt`, `.dockerignore`, `src/financial_analyst/`); every filter also matches `ci.yml`. If the range cannot be diffed (a new branch, a force push), every job runs. |
| `ci` / `secret-scan` | **Always runs**, forks included. `gitleaks` (pinned version, SHA-256 verified) scans the full git history. Then a check fails if any tracked file contains an account id in an ARN or bucket name (other than the fake `123456789012`) or the value of the `AWS_ACCOUNT_ID` / e-mail secrets. Fork PRs get no secrets, so only the pattern check runs there. |
| `ci` / `python` | `ruff check`, `ruff format --check`, `pytest` (moto for AWS, sockets blocked: no network). Only when `python` changed. |
| `ci` / `agent-image` | Only when `agent_image` changed. QEMU + Buildx build `Dockerfile.agent` for `linux/arm64` (GitHub Actions layer cache), then Trivy scans the image: a SARIF report is uploaded to code scanning (skipped gracefully on fork PRs), and the job fails on any **fixable** `HIGH` / `CRITICAL` vulnerability. Nothing is pushed from CI. |
| `ci` / `web` | `npm ci`, `lint`, `typecheck`, `build` with placeholder public config. Only when `web` changed. |
| `ci` / `terraform-static` | `terraform fmt -check -recursive`, then `init -backend=false` + `validate` for `bootstrap` and `envs/dev`. Only when `infra` changed. |
| `ci` / `terraform-plan` | Only when `infra` changed. Refuses any role ARN outside the dev account, assumes the role through OIDC (`AWS_DEPLOY_ROLE_ARN` on `main`, `AWS_PLAN_ROLE_ARN` on PRs), checks with STS that the credentials are in that account, then runs `terraform plan -lock=false`. Raw output never reaches the log. `scripts/redact_tf_output.py` removes the account id, e-mails, execute-api hosts, Cognito ids, and every id / ARN / URL / endpoint attribute value. On a same-repo PR it **creates or updates one comment**, found by a `<!-- terraform-plan:envs/dev -->` marker, with the resource summary and the redacted plan. `pull-requests: write` is granted to this job only. Skipped for fork and Dependabot PRs. |
| `cd` / `checks` | One runner: gitleaks + identifier check, ruff, pytest, terraform fmt + validate. |
| `cd` / `deploy` | Runs in `environment: dev` with `contents: read` and `id-token: write`. Checks the role ARN and the STS account against the `AWS_ACCOUNT_ID` secret, runs `terraform init` (bucket from the secret). If `agent_ecr_repository_url` exists in the state, it masks the registry, logs in to ECR (token via stdin) and builds + pushes the agent image (`linux/arm64`, tags `<sha12>` and `latest`, no attestations so Lambda accepts the manifest), then masks `<repo>@sha256:<digest>`; only the tag and a short digest are printed. Then `terraform apply -auto-approve -var agent_image_uri=<digest URI>` (with `TF_VAR_report_email` from the `ALERT_EMAIL` secret). The apply holds the S3 native state lock (`-lock-timeout=5m`, never `-lock=false`) and its output is redacted before it reaches the log and the job summary. Next it runs `scripts/deploy_lambdas.py` and a live smoke test. The smoke test reads `api_endpoint`, masks it with `::add-mask::` straight away, and calls `GET /health` (expects 200 and `status: ok`), `GET /companies` (expects 200 and a `companies` list) and `GET /agent/runs` (expects 200 and a `runs` list). The URL is never printed. |

**Lean by design.** All jobs use standard `ubuntu-latest` runners with short `timeout-minutes`:
5 for `changes`, 10 for checks and plans, 15 for the agent image, 30 for deploy (CodeDeploy plus an arm64 image build). Jobs use pip and npm caches.
Concurrency cancels superseded PR runs (`ci`), and there is no cron. `cd` uses
`concurrency: cd-dev` with `cancel-in-progress: false`: deploys never overlap, and an apply
or a traffic shift is never cancelled halfway. GitHub keeps at most one run pending; a newer
push replaces it, which deploys the newer `main`. Skipped path-filtered jobs report
"skipped", which satisfies required status checks. Actions are pinned to commit SHAs. The
default token is `contents: read`.

### Blue/green and canary with CodeDeploy (`infra/modules/codedeploy`)

* **Versions and aliases.** All four Lambdas (`api`, `ingest`, `scheduler`, `agent`) have
  `publish = true`. Every code or configuration change publishes an immutable version. Each
  function has a `live` alias, and every trigger points at that alias, never `$LATEST`:
  the HTTP API integration (`lambda:InvokeFunction` permission with `qualifier = live`), the
  SQS event source mapping, and the EventBridge Scheduler target (its role may invoke only
  the alias ARN). The scheduler's async retry config is also set on the alias.
* **Who owns the alias.** Terraform creates each alias once, pointing at the version
  published then, with `lifecycle { ignore_changes = [function_version, routing_config] }`.
  After that **CodeDeploy owns the traffic**. `terraform apply` publishes new versions but
  never moves an alias, so Terraform can never undo a canary or a rollback. The first apply
  of this change creates the aliases on the newly published versions, so no CodeDeploy
  deployment is needed for it.
* **Deployments.** `scripts/deploy_lambdas.py` compares each function's latest published
  version with its `live` alias. If they differ, it creates a CodeDeploy deployment in
  application `financial-analyst-agent-lambdas` (deployment group = service). The deployment
  uses an inline AppSpec (`CurrentVersion` → `TargetVersion`, hook `BeforeAllowTraffic:
  financial-analyst-agent-deploy-hook`). The script polls every deployment until it ends,
  and waits for the rollback too if there is one. It prints deployment ids, services,
  versions, statuses and redacted reasons, never ARNs or account ids, and exits 1 if
  anything failed, was stopped, rolled back or timed out. In CI it uses the OIDC
  credentials. Locally it needs `--profile dev` or `AWS_PROFILE=dev`, refuses every other
  profile, and always checks the STS account against `EXPECTED_AWS_ACCOUNT_ID` /
  `terraform.tfvars`. Use `--dry-run` to only compare versions.
* **Strategies.**

  | Group | Deployment config | Why |
  |---|---|---|
  | `api` | `CodeDeployDefault.LambdaCanary10Percent5Minutes` | 10% of real HTTP traffic for 5 minutes, watched by the error and p95 latency alarms, then 100% |
  | `ingest` | `CodeDeployDefault.LambdaAllAtOnce` | Asynchronous SQS worker with no user-facing latency. A canary would only split queue batches between versions. The pre-traffic hook already proves the new version starts and handles a batch, and the alias-scoped error alarm rolls it back, so deploys stay fast with no mixed-version window |
  | `scheduler` | `CodeDeployDefault.LambdaAllAtOnce` | Runs once a day, so a canary would see no traffic. The hook's `healthcheck` invocation is the real test |
  | `agent` | `CodeDeployDefault.LambdaAllAtOnce` | A few Step Functions runs a month, so a canary would see no traffic. The hook's `healthcheck` (container imports, graph topology, configuration) gates it; `agent-errors` rolls it back |

  Every group uses `BLUE_GREEN` + `WITH_TRAFFIC_CONTROL`, with automatic rollback on
  `DEPLOYMENT_FAILURE` and `DEPLOYMENT_STOP_ON_ALARM`.
* **Automatic rollback, layer 1: the pre-traffic hook.** `src/financial_analyst/deploy/hook.py`
  (Python 3.13, arm64, 128 MB, 14-day logs) reads the AppSpec with
  `codedeploy:GetDeployment`. It then invokes `Name:TargetVersion` directly while the alias
  still serves the old version, so users never see the new one. For `api`, it sends
  synthetic HTTP API v2.0 events: `GET /health` must return 200 with `status == "ok"`, and
  `GET /companies` must return 200 with a `companies` list. For `ingest`, it sends an empty
  SQS batch `{"Records": []}`, which must return `{"batchItemFailures": []}`. For
  `scheduler`, it sends `{"action": "healthcheck"}`, which validates the configuration
  without SEC, SQS or DynamoDB calls. For `agent`, it sends `{"action": "healthcheck"}` to
  the container image and requires `status == "ok"` (no Bedrock or AWS calls). The hook always reports `Succeeded` or `Failed` with
  `PutLifecycleEventHookExecutionStatus`, `Failed` on any exception, so CodeDeploy never
  waits for a timeout.
* **Automatic rollback, layer 2: CloudWatch alarms.** The error alarms (api, ingest, scheduler and, since Phase 4, agent) are
  scoped to the alias (`FunctionName` + `Resource = "<function>:live"`), so they double as
  rollback alarms instead of being duplicated. One new alarm,
  `financial-analyst-agent-api-latency-p95`, watches `Duration` p95 on the API alias (more
  than 3000 ms for 2 × 60 s, missing data = not breaching). The API group watches errors +
  p95; ingest and scheduler watch their error alarms. A firing alarm stops the deployment
  and shifts the alias back. Invocations of `$LATEST` or of a specific version (such as the
  hook's smoke tests) are no longer counted by these alarms.
* **Demos.** Bump `app_release` (e.g. `-var app_release=2` or in `terraform.tfvars`/CI) to
  publish a harmless new API version and watch the canary. Set `api_force_health_fail = true`
  to make the new version's `GET /health` return 500. The hook fails, CodeDeploy rolls back,
  `live` stays on the old version and the CD job fails. Set it back to `false` afterwards.
  The dashboard's **System status → Deployments** panel (`GET /deployments`) shows each
  deployment's status, version change, start and end times and whether it was rolled back.

### GitHub Environment `dev` (required for CD)

The deploy job runs in the GitHub Environment `dev`. Its OIDC subject is
`repo:<owner>@<owner-id>/<repo>@<repo-id>:environment:dev` (plus the legacy
`repo:<owner>/<repo>:environment:dev`), and the deploy role trusts exactly that, plus
`:ref:refs/heads/main` for the CI plan on `main`. Create the environment and allow only
`main` to deploy to it:

```bash
gh api -X PUT repos/alebarquin/financial-analyst-agent/environments/dev \
  -F "deployment_branch_policy[protected_branches]=false" \
  -F "deployment_branch_policy[custom_branch_policies]=true"
gh api -X POST repos/alebarquin/financial-analyst-agent/environments/dev/deployment-branch-policies \
  -f name=main -f type=branch
```

**Required reviewers (optional manual gate):** in *Settings → Environments → dev*, tick
*Required reviewers* and add up to six people or teams. With the API:

```bash
gh api -X PUT repos/alebarquin/financial-analyst-agent/environments/dev \
  -F "deployment_branch_policy[protected_branches]=false" \
  -F "deployment_branch_policy[custom_branch_policies]=true" \
  -F "reviewers[][type]=User" -F "reviewers[][id]=<github-user-id>"
```

Each `cd` run then waits for approval before the deploy job gets OIDC credentials. A wait
does not use runner minutes. Environment secrets are not needed: the job uses the existing
repository variable `AWS_DEPLOY_ROLE_ARN` and the repository secrets.

### IAM changes for CD (local admin apply required)

CI cannot change its own roles, policies or the boundary (explicit deny), so an
administrator applies these from a workstation **before** merging the CD change:

* **Deploy role trust** (`infra/envs/dev/main.tf`): `deploy_subjects` now also trusts
  `…:environment:dev`, with both the immutable and the legacy prefixes.
* **`ci-deploy-services`** gains explicit CodeDeploy statements:
  `CreateDeployment` / `GetDeployment` / `RegisterApplicationRevision` /
  `GetApplicationRevision` on project application and deployment group ARNs (already
  covered by `codedeploy:*` on project ARNs), `GetDeploymentConfig` on
  `deploymentconfig:CodeDeployDefault.*` (the predefined configs are not project-prefixed),
  and `StopDeployment` on `*`. The Service Authorization Reference lists no resource type
  for `StopDeployment`, and it is part of the `CreateDeployment` authorization. This is
  account-wide.
* **Workload boundary** gains `codedeploy:PutLifecycleEventHookExecutionStatus` on `*`.
  The action has no resource types, so it cannot be scoped. Only the hook role has it in its
  identity policy. `GetDeployment` (deployment group ARNs) and `lambda:InvokeFunction`
  (project functions, including `:<version>` qualifiers) were already allowed by the
  project-scoped boundary statements.
* **New workload roles**, created by Terraform with the boundary:
  `financial-analyst-agent-codedeploy` (trusts `codedeploy.amazonaws.com` for this account
  only, uses `AWSCodeDeployRoleForLambda`, and has an inline grant to invoke only the hook)
  and `financial-analyst-agent-deploy-hook-lambda` (logs, `GetDeployment` on the three
  groups, the hook status call, and `lambda:InvokeFunction` on the three functions and their
  versions).

```bash
export AWS_PROFILE=dev
cd infra/envs/dev
AWS_PROFILE=dev terraform plan -out=tfplan && AWS_PROFILE=dev terraform apply tfplan
```

After that, every later `cd` apply finds the IAM in sync. `api_endpoint`,
`cognito_user_pool_id` and `cognito_client_id` are **sensitive outputs** now, so plan and
apply logs never print them. Read them with `terraform output -raw <name>`.

### IAM changes for the agent image (local admin apply required)

As before, CI cannot change its own policies, so an administrator applies this **before**
merging (otherwise the plan role cannot refresh the ECR repository and CD cannot push):

* `project_arns.ecr` = `repository/financial-analyst-agent-*`: the deploy role and the
  workload boundary get `ecr:*` on project repositories only (via `project_resources`).
* **`ci-read`** gains `ecr:DescribeRepositories`, `ecr:GetLifecyclePolicy` and
  `ecr:ListTagsForResource` on project repositories (all three support resource scoping).
* **`ci-deploy-services`** gains `ecr:GetAuthorizationToken` on `*`. The action has no
  resource types (Service Authorization Reference), so it is **account-wide**; the token
  alone grants nothing, every push is still authorized per repository.
* The workload boundary already allows CloudWatch Logs vended delivery
  (`logs:CreateLogDelivery`, ... `logs:DescribeLogGroups`) for Step Functions logging.

```bash
cd infra/envs/dev
AWS_PROFILE=dev terraform plan -out=tfplan && AWS_PROFILE=dev terraform apply tfplan
```

### Multi-provider cost guardrails

| Provider | Guardrail |
|---|---|
| **AWS** | $10 account budget (alerts at 80% actual and 100% forecast). Everything is pay-per-request: no NAT, VPC, provisioned capacity or KMS keys. 10 alarms (7 service + 3 SLO), one metric each: inside the free 10. CodeDeploy for Lambda is free. Cost Explorer calls are cached for 24 h. Agent: dedupe, monthly AI spend guard ($3 warning + one alert, $5 hard stop for automatic runs, admin override), 200/day anti-runaway limit, token and tool-round caps, automatic runs only for new recent filings, Step Functions Standard inside its free tier |
| **GitHub Actions** | Public repository on standard `ubuntu-latest` runners (free). Path filters, pip/npm caches, short timeouts, PR concurrency cancellation, no cron. CD only runs for `infra/**` / `src/**` / agent image changes. The agent image job only runs when its files change and reuses the Buildx layer cache |
| **Vercel** | Hobby plan. `web/vercel.json` sets `ignoreCommand: sh scripts/vercel-ignore-build.sh`. The build is skipped (exit 0) only when `git diff` proves nothing under `web/` changed since the last deployment (`VERCEL_GIT_PREVIOUS_SHA`) or the parent commit. A missing `HEAD^` (shallow clone or first commit) or an unknown SHA always builds |

| Item (dev, typical month) | Estimate |
|---|---|
| Lambda (5 arm64 functions incl. the deploy hook and the agent container), API Gateway HTTP API, SQS, SNS, Cognito Lite, CodeDeploy | $0 (free tier / free) |
| DynamoDB on-demand + PITR, S3 (a few hundred MB), CloudWatch Logs (14 days) | about $0.05–0.30 |
| CloudWatch alarms (7 service + 3 SLO, 10 alarm metrics) | $0 (10 free) |
| Secrets Manager (1 secret: Alpha Vantage key; ~30 reads/month) | $0.40 |
| ECR (≤ 5 tagged images, untagged expire after 1 day; basic scan free) | about $0.02–0.05 |
| Agent: Bedrock tokens (Amazon Nova Micro default, 20–100 runs) | about $0.02–0.10 |
| Agent: Step Functions Standard (≤ 4,000 transitions), EventBridge, X-Ray, SES | $0 (free tier) |
| Agent: 5 EMF custom metrics | $0 inside the 10 free custom metrics (else $1.50) |
| Cost Explorer API (cached 24 h) | at most about $0.30 |
| **AWS total** | **about $0.60–1.70** typical, ≤ $5 even with heavy use (hard cap: $10 budget) |
| GitHub Actions (public repo, standard runners) | $0 |
| Vercel (Hobby, ignored build step) | $0 |

## Data source

All filing data comes from SEC EDGAR (`data.sec.gov` `submissions` and `companyfacts` APIs,
and filing documents from `www.sec.gov/Archives`). Earnings call transcripts come from Alpha
Vantage (`EARNINGS_CALL_TRANSCRIPT`); the public site shows only the AI review and short
quotes, never the transcripts.
The SEC's fair-access policy applies: send a descriptive `User-Agent` with a contact e-mail
and stay at or below 10 requests per second.
