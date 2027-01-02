"use client";

import { Bot, Boxes, Cpu, ExternalLink, GitBranch, LockKeyhole, Workflow } from "lucide-react";
import { useState } from "react";
import { REPO_URL } from "@/lib/config";
import { useReducedMotion } from "@/lib/hooks";
import { GitHubIcon } from "./BrandMark";
import { Collapsible } from "./primitives";

type NodeId =
  | "eventbridge"
  | "scheduler"
  | "sqs"
  | "dlq"
  | "ingest"
  | "sec"
  | "storage"
  | "api"
  | "cognito"
  | "web"
  | "agent";

interface ArchNode {
  id: NodeId;
  title: string;
  subtitle: string;
  x: number;
  y: number;
  w?: number;
  h?: number;
  accent: string;
  future?: boolean;
  /** Small status pill in the detail card, e.g. "Phase 4 · Live". */
  badge?: string;
  service: string;
  config: string;
  cost: string;
  role: string;
}

const NODE_W = 170;
const NODE_H = 64;

const NODES: ArchNode[] = [
  {
    id: "eventbridge",
    title: "EventBridge",
    subtitle: "Daily schedule",
    x: 30,
    y: 60,
    accent: "#e879f9",
    service: "EventBridge Scheduler",
    config: "cron 06:30 America/New_York, flexible window off",
    cost: "Free tier (one invocation a day)",
    role: "Kicks off the daily check for new 10-K / 10-Q filings.",
  },
  {
    id: "scheduler",
    title: "Scheduler λ",
    subtitle: "Finds new filings",
    x: 260,
    y: 60,
    accent: "#2ec2f5",
    service: "AWS Lambda",
    config: "Python 3.13 · arm64 · 256 MB · 300 s",
    cost: "≈ $0: seconds per day",
    role: "Reads each watchlist company's SEC submissions and enqueues one message per unseen filing, then plans the day's earnings call transcripts (at most 20 Alpha Vantage requests, newest quarter first).",
  },
  {
    id: "sqs",
    title: "SQS queue",
    subtitle: "One msg per filing",
    x: 490,
    y: 60,
    accent: "#2ec2f5",
    service: "Amazon SQS (SSE-SQS)",
    config: "Visibility 6× ingest timeout · 4-day retention · redrive after 5 receives",
    cost: "Free tier (1M requests / month)",
    role: "Buffers work so SEC rate limits and retries never block the scheduler.",
  },
  {
    id: "dlq",
    title: "Dead-letter queue",
    subtitle: "Alarmed",
    x: 490,
    y: 190,
    h: 52,
    accent: "#fb7185",
    service: "Amazon SQS + CloudWatch alarm",
    config: "14-day retention · SNS e-mail alarm on any message",
    cost: "≈ $0",
    role: "Holds filings that failed 5 times, for inspection and redrive.",
  },
  {
    id: "ingest",
    title: "Ingest λ",
    subtitle: "XBRL → metrics",
    x: 720,
    y: 60,
    accent: "#6f35ff",
    service: "AWS Lambda (SQS event source)",
    config: "Python 3.13 · arm64 · 1536 MB · 180 s · batch 3 · max concurrency 2 · second queue: transcripts (batch 5)",
    cost: "≈ $0: a few seconds per filing",
    role: "Fetches companyfacts, normalizes ~25 line items per period, never turns a missing value into 0. Also fetches earnings call transcripts (API key from Secrets Manager, atomic daily request budget).",
  },
  {
    id: "sec",
    title: "SEC EDGAR",
    subtitle: "Submissions + XBRL",
    x: 980,
    y: 60,
    w: 190,
    accent: "#fbbf24",
    service: "data.sec.gov public APIs",
    config: "Declared User-Agent · ≤ 5 req/s ingest + 1 req/s API (SEC limit 10)",
    cost: "Free",
    role: "Source of truth: filing index, company facts and the official documents linked in the UI.",
  },
  {
    id: "storage",
    title: "S3 + DynamoDB",
    subtitle: "Raw + single table",
    x: 720,
    y: 330,
    accent: "#34d399",
    service: "Amazon S3 + DynamoDB (on-demand, PITR)",
    config: "Raw XBRL in S3 (SSE-S3) · watchlist, filings, financial rows in one table",
    cost: "Cents per month",
    role: "Keeps every row as reported; the API deduplicates per period at read time.",
  },
  {
    id: "api",
    title: "HTTP API",
    subtitle: "API Gateway + λ",
    x: 490,
    y: 330,
    accent: "#2458d8",
    service: "API Gateway HTTP API + Lambda",
    config: "Python 3.12 · arm64 · 512 MB · 29 s · CORS allow-list · JWT on writes",
    cost: "$1 per million requests",
    role: "Public reads for the dashboard; POST / DELETE watchlist routes need a Cognito token.",
  },
  {
    id: "cognito",
    title: "Cognito",
    subtitle: "Admin JWT",
    x: 375,
    y: 440,
    h: 52,
    accent: "#a85cff",
    service: "Amazon Cognito user pool",
    config: "Admin-created users only · 12+ char policy · optional TOTP MFA · token revocation",
    cost: "Free tier",
    role: "Issues the ID token the browser sends as a Bearer token on write routes.",
  },
  {
    id: "web",
    title: "Next.js",
    subtitle: "Vercel",
    x: 260,
    y: 330,
    accent: "#e8eaf6",
    service: "Next.js 15 on Vercel",
    config: "React 19 · TypeScript · Recharts · pure-fetch Cognito client",
    cost: "≈ $0 at portfolio traffic",
    role: "This dashboard: watchlist, company deep-dives with AI analyst memos and earnings call reviews, system status.",
  },
  {
    id: "agent",
    title: "AI analyst",
    subtitle: "Step Functions → Bedrock",
    x: 30,
    y: 330,
    accent: "#a85cff",
    badge: "Phase 4 · Live",
    service: "Step Functions (Standard) + Lambda container (ECR) + Amazon Bedrock",
    config:
      "Amazon Nova Micro by default (us. inference profile) · 6 allowlisted models switchable in /admin · LangGraph · arm64 · 1024 MB · 300 s · X-Ray",
    cost: "Cents per month: ~$0.0005-0.001 per memo on Nova Micro, 4,000 free Step Functions transitions",
    role: "New 10-K / 10-Q filings and new earnings calls (EventBridge) or an admin's Analyze now start a guarded workflow: deterministic metrics, filing text or a chunked call transcript, bounded Bedrock calls and an evidence check produce a cited memo or call review.",
  },
];

interface Edge {
  from: NodeId;
  to: NodeId;
  d: string;
  future?: boolean;
  dur?: number;
}

const EDGES: Edge[] = [
  { from: "eventbridge", to: "scheduler", d: "M200,92 L260,92" },
  { from: "scheduler", to: "sec", d: "M345,60 C345,14 1075,14 1075,60", dur: 4.2 },
  { from: "scheduler", to: "sqs", d: "M430,92 L490,92" },
  { from: "sqs", to: "ingest", d: "M660,92 L720,92" },
  { from: "sqs", to: "dlq", d: "M575,124 L575,190", dur: 2.6 },
  { from: "ingest", to: "sec", d: "M890,82 L980,82" },
  { from: "sec", to: "ingest", d: "M980,104 L890,104" },
  { from: "ingest", to: "storage", d: "M805,124 L805,330", dur: 2.4 },
  { from: "storage", to: "api", d: "M720,362 L660,362" },
  { from: "api", to: "web", d: "M490,362 L430,362" },
  { from: "web", to: "cognito", d: "M345,394 C345,466 360,466 375,466" },
  { from: "cognito", to: "api", d: "M545,466 C575,466 575,430 575,394" },
  // FilingIngested (custom EventBridge bus) -> Step Functions.
  { from: "ingest", to: "agent", d: "M770,124 L770,272 Q770,280 762,280 L123,280 Q115,280 115,288 L115,330", dur: 3.6 },
  // Analyses and the run log land in the same table / bucket.
  { from: "agent", to: "storage", d: "M185,330 L185,304 Q185,296 193,296 L837,296 Q845,296 845,304 L845,330", dur: 3.6 },
  // POST /companies/{ticker}/analyze (admin JWT) starts an execution.
  { from: "api", to: "agent", d: "M520,394 L520,410 Q520,418 512,418 L123,418 Q115,418 115,410 L115,394", dur: 3 },
];

function nodeCenter(n: ArchNode) {
  return { cx: n.x + (n.w ?? NODE_W) / 2, cy: n.y + (n.h ?? NODE_H) / 2 };
}

const STACK = [
  {
    icon: Boxes,
    title: "Infrastructure",
    chips: ["Terraform", "S3 state", "Pay-per-request", "AWS Budgets", "CloudWatch"],
    items: [
      "Terraform modules, S3 remote state with lockfile",
      "Pay-per-request only: no NAT, VPC or provisioned capacity",
      "AWS Budgets + CloudWatch alarms to e-mail",
    ],
  },
  {
    icon: Workflow,
    title: "Ingestion",
    chips: ["EventBridge", "Lambda", "SQS", "XBRL", "DLQ"],
    items: [
      "EventBridge → Lambda → SQS → Lambda fan-out",
      "SEC XBRL companyfacts normalized to ~25 line items",
      "Idempotent filing index, DLQ with redrive",
    ],
  },
  {
    icon: LockKeyhole,
    title: "API & Auth",
    chips: ["API Gateway", "Lambda", "Cognito JWT", "24h caches"],
    items: [
      "API Gateway HTTP API + single Python Lambda",
      "Cognito JWT authorizer on watchlist writes",
      "24h caches for SEC tickers and Cost Explorer",
    ],
  },
  {
    icon: Bot,
    title: "AI analyst",
    chips: ["Step Functions", "LangGraph", "Bedrock", "Claude Agent SDK"],
    items: [
      "Step Functions Standard: retries, catch paths, free tier",
      "LangGraph (analyst, earnings calls, triage) on Bedrock + Claude Agent SDK remediation; runtime config in /admin",
      "Deterministic metrics; evidence-checked red flags",
    ],
  },
  {
    icon: Cpu,
    title: "Frontend",
    chips: ["Next.js 15", "React 19", "TypeScript", "Recharts"],
    items: [
      "Next.js 15 App Router, React 19, TypeScript",
      "Recharts, single-axis charts, tabular numerals",
      "Persistent sign-in: localStorage, silent refresh, no cookies",
    ],
  },
  {
    icon: GitBranch,
    title: "CI/CD & Security",
    chips: ["GitHub Actions", "OIDC", "gitleaks"],
    items: [
      "GitHub Actions with pinned SHAs, OIDC to AWS",
      "Read-only plan role on PRs, gitleaks on full history",
      "No account ids or e-mails ever committed",
    ],
  },
];

export function ArchitectureView() {
  const [active, setActive] = useState<NodeId>("ingest");
  const reduced = useReducedMotion();
  const selected = NODES.find((n) => n.id === active) ?? NODES[0]!;
  const byId = new Map(NODES.map((n) => [n.id, n]));

  return (
    <>
      <div className="page-head">
        <div>
          <h1 className="page-title">Architecture</h1>
          <p className="page-sub">Serverless from SEC filing to chart. Click any service.</p>
        </div>
        <a href={REPO_URL} target="_blank" rel="noopener noreferrer" className="btn">
          <GitHubIcon size={16} /> View source <ExternalLink size={13} />
        </a>
      </div>

      <div className="arch-layout">
        <div className="arch-main">
          <section className="glass arch-canvas">
            <svg viewBox="0 0 1200 520" role="group" aria-label="Pipeline diagram">
              <defs>
                <filter id="arch-glow" x="-30%" y="-30%" width="160%" height="160%">
                  <feGaussianBlur stdDeviation="10" />
                </filter>
                <marker id="arch-arrow" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
                  <path d="M0,0 L8,4 L0,8 z" fill="rgba(139,147,179,0.6)" />
                </marker>
                <marker id="arch-arrow-hot" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
                  <path d="M0,0 L8,4 L0,8 z" fill="#2ec2f5" />
                </marker>
              </defs>

              <text x="30" y="40" fill="#5b6283" fontSize="11" letterSpacing="2" fontFamily="var(--font-mono)">
                INGESTION · DAILY
              </text>
              <text x="230" y="318" fill="#5b6283" fontSize="11" letterSpacing="2" fontFamily="var(--font-mono)">
                SERVING · ON DEMAND
              </text>

              {EDGES.map((e) => {
                const hot = e.from === active || e.to === active;
                return (
                  <path
                    key={`${e.from}-${e.to}`}
                    d={e.d}
                    className={`arch-edge${hot ? " hot" : ""}${e.future ? " future" : ""}`}
                    markerEnd={hot ? "url(#arch-arrow-hot)" : "url(#arch-arrow)"}
                  />
                );
              })}

              {!reduced &&
                EDGES.filter((e) => !e.future).map((e, i) => {
                  const hot = e.from === active || e.to === active;
                  return (
                    <circle key={`p-${e.from}-${e.to}`} r={hot ? 4 : 3} fill={hot ? "#2ec2f5" : "#a85cff"} opacity={hot ? 1 : 0.75}>
                      <animateMotion dur={`${e.dur ?? 1.8}s`} begin={`${(i * 0.37) % 2}s`} repeatCount="indefinite" path={e.d} />
                    </circle>
                  );
                })}

              {NODES.map((n) => {
                const w = n.w ?? NODE_W;
                const h = n.h ?? NODE_H;
                const isActive = n.id === active;
                const { cx } = nodeCenter(n);
                return (
                  <g
                    key={n.id}
                    className={`arch-node${isActive ? " active" : ""}${n.future ? " future" : ""}`}
                    role="button"
                    tabIndex={0}
                    aria-pressed={isActive}
                    aria-label={`${n.title}: ${n.subtitle}`}
                    onClick={() => setActive(n.id)}
                    onKeyDown={(ev) => {
                      if (ev.key === "Enter" || ev.key === " ") {
                        ev.preventDefault();
                        setActive(n.id);
                      }
                    }}
                  >
                    <rect className="glow" x={n.x} y={n.y} width={w} height={h} rx="12" fill={n.accent} opacity="0.35" filter="url(#arch-glow)" />
                    <rect className="box" x={n.x} y={n.y} width={w} height={h} rx="12" />
                    <rect x={n.x + 12} y={n.y + h / 2 - 12} width="3" height="24" rx="1.5" fill={n.accent} />
                    <text x={cx + 6} y={n.y + h / 2 - 3} textAnchor="middle" fill="#e8eaf6" fontSize="14" fontWeight="600" fontFamily="var(--font-headline)">
                      {n.title}
                    </text>
                    <text x={cx + 6} y={n.y + h / 2 + 14} textAnchor="middle" fill="#8b93b3" fontSize="11" fontFamily="var(--font-body)">
                      {n.subtitle}
                    </text>
                  </g>
                );
              })}
            </svg>
          </section>
          <div className="chips" role="group" aria-label="Select a service">
            {NODES.map((n) => (
              <button key={n.id} type="button" className="pill chip" aria-pressed={n.id === active} onClick={() => setActive(n.id)}>
                {byId.get(n.id)?.title}
              </button>
            ))}
          </div>
        </div>

        <section className="card arch-detail" aria-live="polite">
          <div>
            <div className="row wrap" style={{ marginBottom: "0.4rem" }}>
              <span className="dot" style={{ background: selected.accent, boxShadow: `0 0 10px ${selected.accent}` }} />
              <strong style={{ fontSize: "1.05rem" }}>{selected.title}</strong>
              {selected.badge && <span className="pill pill-ok">{selected.badge}</span>}
              {selected.future && <span className="pill pill-violet">Coming soon</span>}
            </div>
            <p className="muted" style={{ margin: 0, fontSize: "0.88rem" }}>
              {selected.role}
            </p>
          </div>
          <dl>
            <dt>AWS service</dt>
            <dd>{selected.service}</dd>
          </dl>
          <dl>
            <dt>Runtime / config</dt>
            <dd className="mono" style={{ fontSize: "0.8rem" }}>
              {selected.config}
            </dd>
          </dl>
          <dl>
            <dt>Cost impact</dt>
            <dd>{selected.cost}</dd>
          </dl>
        </section>
      </div>

      <div className="stack-grid">
        {STACK.map(({ icon: Icon, title, chips, items }) => (
          <section key={title} className="card stack-card">
            <h2 className="panel-title" style={{ fontSize: "0.98rem" }}>
              <Icon size={17} /> {title}
            </h2>
            <div className="tech-chips">
              {chips.map((c) => (
                <span key={c} className="pill">
                  {c}
                </span>
              ))}
            </div>
            <Collapsible size="sm" title="Details">
              <ul>
                {items.map((item) => (
                  <li key={item}>{item}</li>
                ))}
              </ul>
            </Collapsible>
          </section>
        ))}
        <a href={REPO_URL} target="_blank" rel="noopener noreferrer" className="card stack-card stack-link" title="Open source on GitHub">
          <GitHubIcon size={18} />
          <span style={{ fontWeight: 600 }}>financial-analyst-agent</span>
          <ExternalLink size={14} className="muted" />
        </a>
      </div>
    </>
  );
}
